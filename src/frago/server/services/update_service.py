"""Self-update service for frago.

Provides background PyPI auto-update with real byte-level download progress
(0%–75%), safe ``--find-links`` installation via ``uv`` (75%–100%), exponential
backoff silent retries on failure, and a mandatory ``ready_to_restart`` gate
that NEVER kills or restarts the server without explicit user confirmation.
"""

import asyncio
import contextlib
import hashlib
import logging
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

import requests

logger = logging.getLogger(__name__)

# Exponential backoff delays (seconds) for silent background retries:
# 10 min -> 30 min -> 2 hours
RETRY_BACKOFF_SECONDS: tuple[int, ...] = (600, 1800, 7200)

# Minimum interval (seconds) or percent delta between WebSocket progress pushes
PROGRESS_BROADCAST_MIN_INTERVAL = 0.3
PROGRESS_BROADCAST_MIN_DELTA = 1

# Download chunk size (64 KiB)
DOWNLOAD_CHUNK_BYTES = 65536


class UpdateStatus:
    """Update status constants."""

    IDLE = "idle"
    CHECKING = "checking"
    DOWNLOADING = "downloading"
    INSTALLING = "installing"
    READY_TO_RESTART = "ready_to_restart"
    RESTARTING = "restarting"
    # Legacy aliases preserved for backward compatibility
    UPDATING = "updating"
    COMPLETED = "completed"
    ERROR = "error"


class UpdateService:
    """Service for PyPI auto-updating frago up to ``ready_to_restart``."""

    _instance: Optional["UpdateService"] = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        """Initialize the service."""
        self._status = UpdateStatus.IDLE
        self._progress = 0
        self._message = ""
        self._error: str | None = None
        self._target_version: str | None = None
        self._installed_version: str | None = None
        self._installed_at: str | None = None
        self._downloaded_bytes: int = 0
        self._total_bytes: int = 0
        self._retry_count: int = 0
        self._next_retry_at: str | None = None
        self._silent_failure: bool = False
        self._last_wheel_info: dict[str, Any] | None = None
        self._update_task: asyncio.Task | None = None
        self._retry_task: asyncio.Task | None = None
        self._retry_backoff_seconds: tuple[int, ...] = RETRY_BACKOFF_SECONDS

    @classmethod
    def get_instance(cls) -> "UpdateService":
        """Get singleton instance."""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def _get_current_version(self) -> str:
        try:
            from frago import __version__

            return __version__
        except ImportError:
            return "0.0.0"

    def _get_eligibility(self) -> tuple[bool, str]:
        try:
            from frago.server.services.environment_service import (
                is_auto_update_eligible,
            )

            return is_auto_update_eligible(self._get_current_version())
        except Exception:
            return False, "unknown"

    def get_status(self) -> dict[str, Any]:
        """Get current update status dictionary."""
        eligible, reason = self._get_eligibility()
        return {
            "status": self._status,
            "progress": self._progress,
            "message": self._message,
            "error": self._error,
            "current_version": self._get_current_version(),
            "target_version": self._target_version,
            "installed_version": self._installed_version,
            "installed_at": self._installed_at,
            "downloaded_bytes": self._downloaded_bytes,
            "total_bytes": self._total_bytes,
            "auto_update_eligible": eligible,
            "eligibility_reason": reason,
            "retry_count": self._retry_count,
            "next_retry_at": self._next_retry_at,
            "silent_failure": self._silent_failure,
        }

    def is_updating(self) -> bool:
        """Check if an update or restart is currently in progress."""
        return self._status in (
            UpdateStatus.CHECKING,
            UpdateStatus.DOWNLOADING,
            UpdateStatus.INSTALLING,
            UpdateStatus.UPDATING,
            UpdateStatus.RESTARTING,
        )

    def _is_newer_version(self, candidate: str, baseline: str | None) -> bool:
        if not candidate:
            return False
        if not baseline:
            return True
        try:
            from packaging.version import Version

            return Version(candidate) > Version(baseline)
        except Exception:
            return candidate != baseline and candidate > baseline

    def _cancel_retry_task(self) -> None:
        if self._retry_task is not None and not self._retry_task.done():
            self._retry_task.cancel()
        self._retry_task = None
        self._next_retry_at = None

    async def maybe_auto_update(
        self,
        target_version: str,
        wheel_info: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Automatically start background update if eligible and version is newer.

        Handles consecutive releases while waiting for restart: if already in
        ``ready_to_restart`` for ``v1.5.125`` and PyPI publishes ``v1.5.126``,
        silently upgrades to ``v1.5.126`` and refreshes ``installed_version``.
        """
        eligible, reason = self._get_eligibility()
        if not eligible:
            logger.debug("Auto-update skipped (reason=%s)", reason)
            return {"status": "skipped", "reason": reason}

        if self.is_updating():
            return {"status": "skipped", "reason": "already_updating"}

        # Already installed this or a newer version awaiting restart
        if (
            self._status == UpdateStatus.READY_TO_RESTART
            and self._installed_version
            and not self._is_newer_version(target_version, self._installed_version)
        ):
            return {"status": "skipped", "reason": "already_ready"}

        # Already scheduled a backoff retry for the same version
        if (
            self._status == UpdateStatus.ERROR
            and self._target_version == target_version
            and self._retry_task is not None
            and not self._retry_task.done()
        ):
            return {"status": "skipped", "reason": "retry_scheduled"}

        return await self.start_update(
            target_version=target_version,
            wheel_info=wheel_info,
            auto=True,
        )

    async def start_update(
        self,
        target_version: str | None = None,
        wheel_info: dict[str, Any] | None = None,
        *,
        auto: bool = False,
    ) -> dict[str, Any]:
        """Start the two-stage download + install update process.

        Stops at ``ready_to_restart`` and never triggers an automatic restart.
        """
        eligible, reason = self._get_eligibility()
        if not eligible:
            return {
                "status": "error",
                "error": f"Auto-update disabled for this installation ({reason})",
            }

        if self.is_updating():
            return {
                "status": "error",
                "error": "Update already in progress",
            }

        self._cancel_retry_task()

        if not auto:
            self._retry_count = 0
            self._silent_failure = False

        # Resolve target version / wheel metadata from VersionCheckService if omitted
        if not target_version or wheel_info is None:
            try:
                from frago.server.services.version_service import VersionCheckService

                vs = VersionCheckService.get_instance()
                if not target_version:
                    info = await vs.get_version_info()
                    target_version = info.get("latest_version")
                if wheel_info is None:
                    wheel_info = vs.get_latest_wheel_info()
            except Exception:
                pass

        self._target_version = target_version
        self._last_wheel_info = wheel_info
        self._status = UpdateStatus.DOWNLOADING
        self._progress = 0
        self._downloaded_bytes = 0
        self._total_bytes = int((wheel_info or {}).get("size") or 0)
        self._message = (
            f"Downloading Frago v{target_version}..."
            if target_version
            else "Downloading update..."
        )
        self._error = None

        await self._broadcast_status()

        self._update_task = asyncio.create_task(
            self._do_update(target_version=target_version, wheel_info=wheel_info, auto=auto)
        )

        return {
            "status": "ok",
            "message": "Update started",
        }

    async def mark_restarting(self) -> None:
        """Transition status to ``restarting`` right before user-confirmed restart."""
        self._cancel_retry_task()
        self._status = UpdateStatus.RESTARTING
        self._progress = 100
        ver = self._installed_version or self._target_version
        self._message = (
            f"Restarting Frago service to v{ver}..."
            if ver
            else "Restarting Frago service..."
        )
        self._error = None
        await self._broadcast_status()

    async def _do_update(
        self,
        target_version: str | None,
        wheel_info: dict[str, Any] | None,
        *,
        auto: bool,
    ) -> None:
        """Execute two-stage update: stream wheel download (0-75%) + uv install (75-100%)."""
        tmp_dir: Path | None = None
        loop = asyncio.get_running_loop()
        last_push_time = 0.0
        last_push_pct = -1

        def on_download_progress(downloaded: int, total: int) -> None:
            nonlocal last_push_time, last_push_pct
            self._downloaded_bytes = downloaded
            if total > 0:
                self._total_bytes = total
                pct = min(75, max(1, int((downloaded * 75) / total)))
            else:
                pct = min(74, max(self._progress, 5))

            now = time.monotonic()
            should_push = (
                (pct - last_push_pct) >= PROGRESS_BROADCAST_MIN_DELTA
                and (now - last_push_time) >= PROGRESS_BROADCAST_MIN_INTERVAL
            ) or (total > 0 and downloaded >= total and pct != last_push_pct)

            self._progress = pct
            if should_push:
                last_push_time = now
                last_push_pct = pct
                asyncio.run_coroutine_threadsafe(self._broadcast_status(), loop)

        try:
            # Stage 1 (0% -> 75%): stream download wheel to isolated temp directory
            find_links_dir: Path | None = None
            if wheel_info and wheel_info.get("url"):
                tmp_dir = Path(tempfile.mkdtemp(prefix="frago-update-"))
                ok_dl, dl_result = await loop.run_in_executor(
                    None,
                    self._download_wheel,
                    wheel_info,
                    tmp_dir,
                    on_download_progress,
                )
                if not ok_dl:
                    await self._handle_failure(dl_result, auto=auto)
                    return
                find_links_dir = tmp_dir
                self._progress = 75
            else:
                # No wheel metadata (e.g. custom mirror): jump to install stage
                self._progress = 15

            # Stage 2 (75% -> 100%): install via `uv tool install --reinstall [--find-links <tmp_dir>]`
            self._status = UpdateStatus.INSTALLING
            self._message = (
                f"Installing Frago v{target_version}..."
                if target_version
                else "Installing update..."
            )
            await self._broadcast_status()

            success, output = await loop.run_in_executor(
                None,
                self._run_upgrade_command,
                target_version,
                find_links_dir,
            )

            if not success:
                await self._handle_failure(output, auto=auto)
                return

            # Stage 3: stop cleanly at READY_TO_RESTART — NEVER kill/restart process
            self._status = UpdateStatus.READY_TO_RESTART
            self._progress = 100
            self._installed_version = target_version or self._installed_version
            self._installed_at = datetime.now().isoformat()
            self._error = None
            self._retry_count = 0
            self._silent_failure = False
            self._next_retry_at = None
            self._message = (
                f"Frago v{self._installed_version} is ready. Restart to apply."
                if self._installed_version
                else "Update ready. Restart to apply."
            )
            await self._broadcast_status()
            logger.info(
                "Frago update installed and waiting for user restart (version=%s)",
                self._installed_version,
            )

        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("Update failed unexpectedly")
            await self._handle_failure(str(e), auto=auto)
        finally:
            if tmp_dir is not None and tmp_dir.exists():
                await asyncio.to_thread(shutil.rmtree, tmp_dir, ignore_errors=True)

    async def _handle_failure(self, error_msg: str, *, auto: bool) -> None:
        """Record failure and schedule exponential backoff silent retry when auto."""
        self._status = UpdateStatus.ERROR
        self._error = error_msg
        self._message = "Update failed"
        self._silent_failure = auto

        if auto and self._retry_count < len(self._retry_backoff_seconds):
            delay = self._retry_backoff_seconds[self._retry_count]
            self._retry_count += 1
            self._next_retry_at = (
                datetime.now() + timedelta(seconds=delay)
            ).isoformat()
            logger.warning(
                "Background auto-update failed (attempt %d/%d, retry in %ds): %s",
                self._retry_count,
                len(self._retry_backoff_seconds),
                delay,
                error_msg,
            )
            self._retry_task = asyncio.create_task(
                self._schedule_retry(delay, self._target_version, self._last_wheel_info)
            )
        else:
            self._next_retry_at = None
            logger.warning("Update failed without further immediate retry: %s", error_msg)

        await self._broadcast_status()

    async def _schedule_retry(
        self,
        delay_seconds: int,
        target_version: str | None,
        wheel_info: dict[str, Any] | None,
    ) -> None:
        try:
            await asyncio.sleep(delay_seconds)
            if self._status == UpdateStatus.ERROR and target_version:
                await self.start_update(
                    target_version=target_version,
                    wheel_info=wheel_info,
                    auto=True,
                )
        except asyncio.CancelledError:
            return

    def _download_wheel(
        self,
        wheel_info: dict[str, Any],
        dest_dir: Path,
        on_progress: Callable[[int, int], None],
    ) -> tuple[bool, str]:
        """Stream-download wheel into ``dest_dir`` as ``.part``, verify SHA256, then rename."""
        url = wheel_info.get("url", "")
        expected_sha256 = (wheel_info.get("sha256") or "").lower().strip()
        filename = wheel_info.get("filename") or Path(url).name or "frago_cli.whl"
        part_path = dest_dir / f"{filename}.part"
        final_path = dest_dir / filename

        try:
            with requests.get(
                url,
                stream=True,
                timeout=(15, 60),
                headers={"User-Agent": "frago-auto-update"},
            ) as resp:
                resp.raise_for_status()
                header_len = int(resp.headers.get("Content-Length") or 0)
                total = header_len or int(wheel_info.get("size") or 0)
                downloaded = 0
                hasher = hashlib.sha256()

                with part_path.open("wb") as fh:
                    for chunk in resp.iter_content(chunk_size=DOWNLOAD_CHUNK_BYTES):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        hasher.update(chunk)
                        downloaded += len(chunk)
                        on_progress(downloaded, total)

            if expected_sha256:
                actual = hasher.hexdigest().lower()
                if actual != expected_sha256:
                    with contextlib.suppress(OSError):
                        part_path.unlink()
                    return (
                        False,
                        f"SHA256 checksum mismatch (expected {expected_sha256[:12]}..., got {actual[:12]}...)",
                    )

            part_path.rename(final_path)
            return True, str(final_path)
        except Exception as e:
            with contextlib.suppress(OSError):
                if part_path.exists():
                    part_path.unlink()
            return False, f"Download failed: {e}"

    def _run_upgrade_command(
        self,
        target_version: str | None = None,
        find_links_dir: Path | None = None,
    ) -> tuple[bool, str]:
        """Install new version using ``uv`` with ``--find-links`` (never positional file path)."""
        try:
            uv_cmd = "uv"
            pkg_spec = f"frago-cli=={target_version}" if target_version else "frago-cli"
            cmd = [uv_cmd, "tool", "install", "--reinstall"]
            if find_links_dir is not None:
                cmd.extend(["--find-links", str(find_links_dir)])
            cmd.append(pkg_spec)

            logger.info("Running upgrade command: %s", " ".join(cmd))

            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )

            if result.returncode != 0:
                error_msg = result.stderr or result.stdout or "Unknown error"
                logger.error("Upgrade failed: %s", error_msg)
                return False, error_msg

            logger.info("Upgrade installed successfully: %s", pkg_spec)
            return True, result.stdout

        except subprocess.TimeoutExpired:
            return False, "Update timed out after 5 minutes"
        except FileNotFoundError:
            return False, "uv command not found. Please install uv first."
        except Exception as e:
            return False, str(e)

    async def _broadcast_status(self) -> None:
        """Broadcast update status via WebSocket."""
        try:
            from frago.server.websocket import create_message, manager

            message = create_message("data_update_status", self.get_status())
            await manager.broadcast(message)
            logger.debug(
                "Broadcast update status: %s (%d%%)", self._status, self._progress
            )
        except Exception as e:
            logger.warning(f"Failed to broadcast update status: {e}")

    def reset(self) -> None:
        """Reset service state to idle."""
        self._cancel_retry_task()
        self._status = UpdateStatus.IDLE
        self._progress = 0
        self._message = ""
        self._error = None
        self._target_version = None
        self._installed_version = None
        self._installed_at = None
        self._downloaded_bytes = 0
        self._total_bytes = 0
        self._retry_count = 0
        self._next_retry_at = None
        self._silent_failure = False
        self._last_wheel_info = None
        self._update_task = None
