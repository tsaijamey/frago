"""Version check service for PyPI updates.

Provides background checking for new frago versions from PyPI
with WebSocket broadcast when updates are available, and triggers
silent background auto-update for eligible PyPI ``uv tool`` installs.
"""

import asyncio
import contextlib
import logging
import os
import random
import re
import threading
from datetime import datetime
from typing import Any, Optional

import requests

logger = logging.getLogger(__name__)

# Check interval in seconds (1 hour)
VERSION_CHECK_INTERVAL_SECONDS = 3600

# Staggered initial check delay range (seconds) after server startup
INITIAL_CHECK_DELAY_MIN_SECONDS = 30.0
INITIAL_CHECK_DELAY_MAX_SECONDS = 60.0

# PyPI API endpoint
PYPI_URL = "https://pypi.org/pypi/frago-cli/json"


_FALLBACK_STABLE_VERSION_RE = re.compile(r"^(\d+(?:\.\d+)*)(?:\.post(\d+))?$")


def _parse_stable_version_fallback(ver_str: str) -> tuple[tuple[int, ...], int] | None:
    """Fallback PEP-440 stable version parser when ``packaging`` is unavailable.

    Accepts pure numeric releases (with optional ``.postN``) and rejects
    prereleases, dev releases, local builds, and malformed strings.
    """
    m = _FALLBACK_STABLE_VERSION_RE.match(ver_str.strip())
    if not m:
        return None
    release = tuple(int(part) for part in m.group(1).split("."))
    post = int(m.group(2)) if m.group(2) is not None else -1
    return (release, post)


def _select_latest_stable_release(data: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """Select the latest non-prerelease version and its wheel metadata from PyPI JSON.

    Args:
        data: Parsed JSON payload from ``https://pypi.org/pypi/frago-cli/json``.

    Returns:
        Tuple of ``(latest_version, wheel_info)``. ``wheel_info`` may be ``None`` if
        no wheel artifact is listed for that release.
    """
    try:
        from packaging.version import InvalidVersion, Version

        def _parse_stable(ver_str: str) -> Any | None:
            try:
                parsed = Version(ver_str)
            except InvalidVersion:
                return None
            if parsed.is_prerelease or parsed.is_devrelease:
                return None
            return parsed

    except ImportError:
        _parse_stable = _parse_stable_version_fallback

    releases = data.get("releases") or {}
    candidates: list[tuple[Any, str, list[dict[str, Any]]]] = []

    for ver_str, files in releases.items():
        if not isinstance(files, list) or not files:
            continue
        parsed = _parse_stable(ver_str)
        if parsed is None:
            continue
        # Skip releases where every file is yanked
        non_yanked = [f for f in files if not f.get("yanked", False)]
        if not non_yanked:
            continue
        candidates.append((parsed, ver_str, non_yanked))

    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        _, best_ver, files = candidates[0]
        return best_ver, _extract_wheel_info(files)

    # Fallback to info.version if releases dict is absent (e.g. minimal mocks)
    info_ver = data.get("info", {}).get("version")
    if not info_ver:
        return None, None
    if _parse_stable(info_ver) is None:
        return None, None
    urls = data.get("urls") or []
    return info_ver, _extract_wheel_info(urls) if isinstance(urls, list) else None


def _extract_wheel_info(files: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Extract bdist_wheel download info (url, size, sha256, filename)."""
    for entry in files:
        if entry.get("packagetype") == "bdist_wheel" and entry.get("url"):
            digests = entry.get("digests") or {}
            return {
                "url": entry["url"],
                "size": int(entry.get("size") or 0),
                "sha256": digests.get("sha256") or "",
                "filename": entry.get("filename") or "",
            }
    return None


class VersionCheckService:
    """Service for checking PyPI version updates with periodic refresh."""

    _instance: Optional["VersionCheckService"] = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        """Initialize the service."""
        self._cache: dict[str, Any] | None = None
        self._last_check_error: str | None = None
        self._latest_wheel_info: dict[str, Any] | None = None
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._initial_delay_range: tuple[float, float] = (
            INITIAL_CHECK_DELAY_MIN_SECONDS,
            INITIAL_CHECK_DELAY_MAX_SECONDS,
        )

    @classmethod
    def get_instance(cls) -> "VersionCheckService":
        """Get singleton instance."""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def _get_current_version(self) -> str:
        """Get current installed frago version."""
        try:
            from frago import __version__

            return __version__
        except ImportError:
            return "0.0.0"

    def _get_install_eligibility(self, current_version: str) -> tuple[bool, str]:
        """Delegate to environment_service single source of truth."""
        try:
            from frago.server.services.environment_service import (
                is_auto_update_eligible,
            )

            return is_auto_update_eligible(current_version)
        except Exception:
            return False, "unknown"

    def prime(self) -> None:
        """Publish the installed version straight away, without asking PyPI."""
        if self._cache is not None:
            logger.debug("Version info already initialized")
            return

        current_version = self._get_current_version()
        eligible, reason = self._get_install_eligibility(current_version)
        self._cache = {
            "current_version": current_version,
            "latest_version": None,
            "update_available": False,
            "auto_update_eligible": eligible,
            "eligibility_reason": reason,
            "checked_at": None,
            "error": None,
        }

    async def start(self) -> None:
        """Start background check task."""
        if self._task is not None and not self._task.done():
            logger.warning("Version check service already running")
            return

        self._stop_event.clear()
        self._task = asyncio.create_task(self._check_loop())
        logger.info(
            "Version check service started (initial_delay=%.0f-%.0fs, interval=%ds)",
            self._initial_delay_range[0],
            self._initial_delay_range[1],
            VERSION_CHECK_INTERVAL_SECONDS,
        )

    async def stop(self) -> None:
        """Stop background check task."""
        if self._task is None or self._task.done():
            return

        self._stop_event.set()
        self._task.cancel()

        with contextlib.suppress(asyncio.CancelledError):
            await self._task

        self._task = None
        logger.info("Version check service stopped")

    async def _check_loop(self) -> None:
        """Background check loop with staggered initial check."""
        lo, hi = self._initial_delay_range
        initial_delay = random.uniform(lo, hi) if hi > 0 else 0.0
        if initial_delay > 0:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=initial_delay)
                return
            except TimeoutError:
                pass

        while not self._stop_event.is_set():
            try:
                await self._do_check()
            except Exception as e:
                logger.warning(f"Version check failed: {e}")
                self._last_check_error = str(e)

            # Wait for next check interval or stop event
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=VERSION_CHECK_INTERVAL_SECONDS,
                )
                break
            except TimeoutError:
                continue

    async def _do_check(self) -> None:
        """Perform version check, broadcast if changed, and trigger auto-update if eligible."""
        current_version = self._get_current_version()
        eligible, reason = self._get_install_eligibility(current_version)

        # +local / local builds never prompt or auto-update from PyPI
        if reason == "local_build":
            new_cache = {
                "current_version": current_version,
                "latest_version": None,
                "update_available": False,
                "auto_update_eligible": False,
                "eligibility_reason": reason,
                "checked_at": datetime.now().isoformat(),
                "error": None,
            }
            if new_cache != self._cache:
                self._cache = new_cache
                self._last_check_error = None
                await self._broadcast_update()
            return

        try:
            loop = asyncio.get_event_loop()
            latest_version, wheel_info = await loop.run_in_executor(
                None, self._fetch_latest_release
            )
        except Exception as e:
            logger.warning(f"Failed to fetch PyPI version: {e}")
            self._last_check_error = str(e)
            if self._cache is None:
                self._cache = {
                    "current_version": current_version,
                    "latest_version": None,
                    "update_available": False,
                    "auto_update_eligible": eligible,
                    "eligibility_reason": reason,
                }
            self._cache["checked_at"] = datetime.now().isoformat()
            self._cache["error"] = str(e)
            return

        self._latest_wheel_info = wheel_info
        update_available = (
            self._compare_versions(current_version, latest_version)
            if latest_version
            else False
        )

        new_cache = {
            "current_version": current_version,
            "latest_version": latest_version,
            "update_available": update_available,
            "auto_update_eligible": eligible,
            "eligibility_reason": reason,
            "checked_at": datetime.now().isoformat(),
            "error": None,
        }

        if new_cache != self._cache:
            self._cache = new_cache
            self._last_check_error = None
            await self._broadcast_update()
            logger.debug(
                f"Version info updated: {current_version} -> {latest_version}, "
                f"update_available={update_available}, eligible={eligible}"
            )

        if update_available and eligible and latest_version:
            await self._trigger_auto_update(latest_version, wheel_info)

    async def _trigger_auto_update(
        self, target_version: str, wheel_info: dict[str, Any] | None
    ) -> None:
        """Hand off newly discovered stable release to UpdateService."""
        try:
            from frago.server.services.update_service import UpdateService

            update_service = UpdateService.get_instance()
            await update_service.maybe_auto_update(
                target_version=target_version,
                wheel_info=wheel_info,
            )
        except Exception as e:
            logger.warning(f"Failed to trigger background auto-update: {e}")

    def _resolve_pypi_url(self) -> str:
        """Resolve metadata JSON URL, keeping standard PyPI JSON default."""
        custom = os.environ.get("FRAGO_PYPI_JSON_URL", "").strip()
        return custom or PYPI_URL

    def _fetch_latest_release(self) -> tuple[str | None, dict[str, Any] | None]:
        """Fetch latest stable version and wheel metadata from PyPI."""
        response = requests.get(
            self._resolve_pypi_url(),
            timeout=10,
            headers={"Accept": "application/json", "User-Agent": "frago-auto-update"},
        )
        response.raise_for_status()
        data = response.json()
        return _select_latest_stable_release(data)

    def _fetch_latest_version(self) -> str:
        """Fetch latest stable version string from PyPI (compat helper)."""
        ver, _ = self._fetch_latest_release()
        return ver or "0.0.0"

    def _compare_versions(self, current: str, latest: str) -> bool:
        """Compare version strings using the single source of truth rules.

        Returns False for ``+local`` builds, local installs, prereleases, or devreleases.
        """
        if not current or not latest:
            return False
        if "+local" in current:
            return False
        try:
            from frago.server.services.environment_service import frago_install_source

            if frago_install_source() == "local":
                return False
        except Exception:
            pass

        try:
            from packaging.version import Version

            latest_v = Version(latest)
            current_v = Version(current)
            if latest_v.is_prerelease or latest_v.is_devrelease:
                return False
            return latest_v > current_v
        except Exception:
            latest_fb = _parse_stable_version_fallback(latest)
            current_fb = _parse_stable_version_fallback(current)
            if latest_fb is not None and current_fb is not None:
                return latest_fb > current_fb
            return False

    async def _broadcast_update(self) -> None:
        """Broadcast version info update via WebSocket."""
        try:
            from frago.server.websocket import create_message, manager

            message = create_message(
                "data_version",
                {
                    "data": self._cache,
                    "error": self._last_check_error,
                },
            )
            await manager.broadcast(message)
            logger.debug(
                f"Broadcast version info to {manager.connection_count} clients"
            )
        except Exception as e:
            logger.warning(f"Failed to broadcast version info: {e}")

    async def get_version_info(self) -> dict[str, Any]:
        """Get cached version info."""
        if self._cache is None:
            await self._do_check()
        return self._cache or {
            "current_version": self._get_current_version(),
            "latest_version": None,
            "update_available": False,
            "auto_update_eligible": False,
            "eligibility_reason": "unknown",
            "checked_at": None,
            "error": "Not checked yet",
        }

    def get_latest_wheel_info(self) -> dict[str, Any] | None:
        """Return cached wheel metadata from the latest PyPI check."""
        return self._latest_wheel_info

    def get_last_error(self) -> str | None:
        """Get the last check error if any."""
        return self._last_check_error
