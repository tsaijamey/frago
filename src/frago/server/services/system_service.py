"""System status service.

Provides functionality for checking system status and server information.
"""

import contextlib
import logging
import os
import platform
import shutil
import subprocess
import threading
import time
from datetime import datetime
from typing import Any

import psutil

from frago.compat import get_windows_subprocess_kwargs

logger = logging.getLogger(__name__)

_BROWSER_STATUS_TTL_S = 5.0
_BROWSER_STATUS_LOCK = threading.Lock()
_BROWSER_STATUS_CACHE: tuple[float, bool, bool] | None = None
_OS_CMD_TIMEOUT_S = 10


def _reset_browser_status_cache() -> None:
    """Clear the cached browser availability/connection probe (for tests)."""
    global _BROWSER_STATUS_CACHE
    with _BROWSER_STATUS_LOCK:
        _BROWSER_STATUS_CACHE = None


def _probe_cft_available() -> bool:
    """Read-only check for Frago-managed Chrome for Testing binary (never downloads/launches)."""
    try:
        from frago.browser.backends.extension import cft_binary

        return cft_binary() is not None
    except Exception:
        return False


def _probe_extension_bridge_connected() -> bool:
    """Read-only probe of extension native-host daemon connectivity (never launches/wakes browser)."""
    try:
        from frago.browser.extension.native_host import SOCK_PATH, DaemonClient
        from frago.browser.extension.transport import probe_bridge_endpoint

        if not probe_bridge_endpoint(SOCK_PATH, timeout=0.3):
            return False
        client = DaemonClient(SOCK_PATH)
        try:
            resp = client.call("system.activity", {}, timeout=1.0)
        finally:
            client.close()
        result = resp.get("result") if isinstance(resp, dict) else None
        return bool(isinstance(result, dict) and result.get("extension_connected"))
    except Exception:
        return False


def _get_browser_status_cached() -> tuple[bool, bool]:
    """Return ``(browser_available, browser_connected)`` with a 5s TTL cache.

    Never launches Chrome; checks system CDP browser OR Frago-managed CfT for
    availability, and checks CDP OR extension bridge for connectivity at most
    once per ``_BROWSER_STATUS_TTL_S``.
    """
    global _BROWSER_STATUS_CACHE
    now = time.monotonic()
    with _BROWSER_STATUS_LOCK:
        if (
            _BROWSER_STATUS_CACHE is not None
            and (now - _BROWSER_STATUS_CACHE[0]) < _BROWSER_STATUS_TTL_S
        ):
            return _BROWSER_STATUS_CACHE[1], _BROWSER_STATUS_CACHE[2]

    browser_available = False
    browser_connected = False
    try:
        from frago.browser.cdp.launcher import ChromeLauncher

        launcher = ChromeLauncher()
        browser_available = launcher.chrome_path is not None
        status = launcher.get_status()
        browser_connected = bool(status.get("running", False))
    except Exception:
        pass

    if not browser_available:
        browser_available = _probe_cft_available()
    if not browser_connected:
        browser_connected = _probe_extension_bridge_connected()

    with _BROWSER_STATUS_LOCK:
        _BROWSER_STATUS_CACHE = (time.monotonic(), browser_available, browser_connected)
    return browser_available, browser_connected


def _count_sessions_by_liveness_tier() -> dict[str, int]:
    """Count sessions by Contract 1 `liveness_tier` using ontology index + in-memory live probes."""
    from frago.ontology.projectors import project_session_liveness

    counts = {
        "active_running": 0,
        "awaiting_decision": 0,
        "suspect_stalled": 0,
        "terminal": 0,
    }
    now_ms = int(time.time() * 1000)

    core_live: dict[str, bool] = {}
    with contextlib.suppress(Exception):
        from frago.server.services import coreagent_runner

        core_live = {str(k): bool(v) for k, v in (coreagent_runner.live_states() or {}).items()}

    live_ids: set[str] = {sid for sid, alive in core_live.items() if alive}
    with contextlib.suppress(Exception):
        from frago.session.service import collect_live_runtime_probes

        probes = collect_live_runtime_probes(core_alive=core_live, now_s=now_ms / 1000.0)
        live_ids.update(probes.live_tmux_ids)
        live_ids.update(probes.live_drive_pids)
        live_ids.update(probes.live_core_markers)
        live_ids.update(probes.live_dispatch_targets)

    seen: set[str] = set()
    try:
        from frago.session.service import _parse_iso_epoch, get_default_session_service

        svc = get_default_session_service()
        for rec in svc.list_sessions():
            sid = str(getattr(rec, "session_id", "") or "").strip()
            if not sid or sid in seen:
                continue
            seen.add(sid)
            lc = str(getattr(rec, "lifecycle_state", "") or "").strip().lower()
            extra = getattr(rec, "extra", None)
            raw_upd = getattr(rec, "updated_at", None) or getattr(rec, "created_at", None)
            if isinstance(raw_upd, (int, float)) and not isinstance(raw_upd, bool) and raw_upd > 0:
                upd_s: float | None = float(raw_upd)
            else:
                upd_s = _parse_iso_epoch(raw_upd)
            proj = project_session_liveness(
                session_id=sid,
                status=lc,
                lifecycle_state=lc,
                is_alive=(sid in live_ids),
                need_decision=(lc == "awaiting_input"),
                has_running_worker=False,
                last_active_ms=int(upd_s * 1000) if upd_s else None,
                now_ms=now_ms,
                extra=extra if isinstance(extra, dict) else None,
                step_count=int(getattr(rec, "step_count", 0) or 0),
                has_transcript=bool(getattr(rec, "transcript_uri", "") or getattr(rec, "step_count", 0)),
            )
            tier = proj["liveness_tier"]
            if tier == "active_running" and proj["is_placeholder_handle"]:
                counts["suspect_stalled"] += 1
            elif tier in counts:
                counts[tier] += 1
    except Exception as exc:
        logger.debug("Ontology liveness tier count skipped: %s", exc)

    # Count any busy in-memory coreagent not yet registered in ontology
    for sid, busy in core_live.items():
        if busy and sid not in seen:
            counts["active_running"] += 1

    return counts


def _count_running_tasks() -> int:
    """Count true active running sessions (excludes suspect_stalled and placeholder handles)."""
    return _count_sessions_by_liveness_tier()["active_running"]


class UnsupportedPlatformError(RuntimeError):
    """Raised when an OS-level action is requested on an unsupported platform."""


class SystemService:
    """Service for system status and information."""

    @staticmethod
    def get_status() -> dict[str, Any]:
        """Get system status.

        Returns:
            Dictionary with:
            - browser_available: Whether a CDP-capable browser is installed
            - browser_connected: Whether that browser is currently running
            - projects_count: Number of monitored projects
            - tasks_running: Number of running tasks
        """
        try:
            # Count sessions accurately by Contract 1 liveness tier (excludes suspect_stalled/placeholders)
            tier_counts = _count_sessions_by_liveness_tier()
            tasks_running = tier_counts["active_running"]

            session_index_sync: dict[str, Any] | None = None
            with contextlib.suppress(Exception):
                from frago.server.services.sync_service import SyncService

                session_index_sync = SyncService.get_instance().get_index_health_snapshot(
                    stalled_total_count=tier_counts["suspect_stalled"]
                )

            # Check browser status via CDP with a short TTL cache (never launches browser)
            browser_available, browser_connected = _get_browser_status_cached()

            # Get CPU and memory usage
            cpu_percent = psutil.cpu_percent(interval=None)
            memory = psutil.virtual_memory()
            memory_percent = memory.percent

            # Get tab count from TabManager
            tab_count = 0
            try:
                from frago.browser.cdp.tab_manager import TabManager
                tm = TabManager()
                tab_count = len(tm._state)
            except Exception:
                pass

            proxy_advisory: dict[str, Any] | None = None
            try:
                from frago.server.services.proxy_advisory_service import get_proxy_advisory

                proxy_advisory = get_proxy_advisory()
            except Exception:
                logger.debug("Failed to project proxy_advisory in status", exc_info=True)

            return {
                "cpu_percent": cpu_percent,
                "memory_percent": memory_percent,
                "browser_available": browser_available,
                "browser_connected": browser_connected,
                "projects_count": 0,  # TODO: implement project counting
                "tasks_running": tasks_running,
                "tasks_awaiting_decision": tier_counts["awaiting_decision"],
                "tasks_stalled_suspected": tier_counts["suspect_stalled"],
                "session_counts_by_tier": tier_counts,
                "session_index_sync": session_index_sync,
                "tab_count": tab_count,
                "proxy_advisory": proxy_advisory,
            }

        except Exception as e:
            logger.error("Failed to get system status: %s", e)
            return {
                "cpu_percent": 0.0,
                "memory_percent": 0.0,
                "browser_available": False,
                "browser_connected": False,
                "projects_count": 0,
                "tasks_running": 0,
                "tab_count": 0,
            }

    @staticmethod
    def get_directories() -> dict[str, Any]:
        """Get system default directories.

        Returns:
            Dictionary with:
            - home: User home directory path
            - cwd: Current working directory (if accessible)
        """
        from pathlib import Path

        home = str(Path.home())
        cwd = None
        with contextlib.suppress(Exception):
            cwd = str(Path.cwd())

        return {
            "home": home,
            "cwd": cwd,
        }

    @staticmethod
    def browse_directory(path: str = "", limit: int = 500) -> dict[str, Any]:
        """列出某一层下面有哪些子目录，供人一层一层点着挑工作目录。

        只报目录不报文件：这份清单唯一的用途是挑一个工作目录，文件摆进来只会把它撑满。
        隐藏目录（点开头的）也不报——挑工作目录的人要的是自己的项目，不是 ``.cache``。

        路径读不动（不存在、没权限、是个文件）一律退回家目录，而不是抛错。挑目录的人打错
        一个字就看到一句报错、清单整个消失，还不如把他放回一个一定走得通的地方。
        """
        from pathlib import Path

        base = Path(path).expanduser() if path else Path.home()
        with contextlib.suppress(Exception):
            base = base.resolve()
        if not base.is_dir():
            base = Path.home()

        entries: list[dict[str, str]] = []
        with contextlib.suppress(Exception):
            children = sorted(base.iterdir(), key=lambda c: c.name.lower())
            for child in children:
                if len(entries) >= limit:
                    break
                if child.name.startswith("."):
                    continue
                with contextlib.suppress(OSError):
                    if child.is_dir():
                        entries.append({"name": child.name, "path": str(child)})

        parent = str(base.parent) if base.parent != base else None
        return {"path": str(base), "parent": parent, "entries": entries}

    @staticmethod
    def get_info(
        host: str = "127.0.0.1",
        port: int = 8080,
        started_at: str = None,
    ) -> dict[str, Any]:
        """Get server information.

        Args:
            host: Server host address.
            port: Server port.
            started_at: Server start time ISO string.

        Returns:
            Dictionary with version, host, port, and started_at.
        """
        try:
            from frago import __version__
            version = __version__
        except ImportError:
            version = "0.0.0"

        if started_at is None:
            started_at = datetime.now().isoformat()

        return {
            "version": version,
            "host": host,
            "port": port,
            "started_at": started_at,
        }

    # ------------------------------------------------------------------
    # OS-level actions (moved out of routes/settings.py — routes 不做 subprocess)
    # ------------------------------------------------------------------

    @staticmethod
    def reveal_or_open(path: str, reveal: bool) -> None:
        """Open a path in the system file manager, optionally revealing it.

        Raises UnsupportedPlatformError on unsupported platforms and propagates
        subprocess.CalledProcessError on failure (callers map to API responses).
        """
        system = platform.system()

        if reveal:
            if system == "Darwin":
                subprocess.run(["open", "-R", path], check=True, timeout=_OS_CMD_TIMEOUT_S)
            elif system == "Linux":
                parent = os.path.dirname(path)
                subprocess.run(["xdg-open", parent], check=True, timeout=_OS_CMD_TIMEOUT_S)
            elif system == "Windows":
                subprocess.run(
                    ["explorer", "/select,", path],
                    check=True,
                    timeout=_OS_CMD_TIMEOUT_S,
                    **get_windows_subprocess_kwargs(),
                )
            else:
                raise UnsupportedPlatformError(f"Unsupported platform: {system}")
        else:
            if system == "Darwin":
                subprocess.run(["open", path], check=True, timeout=_OS_CMD_TIMEOUT_S)
            elif system == "Linux":
                subprocess.run(["xdg-open", path], check=True, timeout=_OS_CMD_TIMEOUT_S)
            elif system == "Windows":
                os.startfile(path)  # type: ignore
            else:
                raise UnsupportedPlatformError(f"Unsupported platform: {system}")

    @staticmethod
    def open_directory(directory: str) -> None:
        """Open a directory in the system file manager.

        Raises UnsupportedPlatformError on unsupported platforms and propagates
        subprocess.CalledProcessError on failure.
        """
        system = platform.system()
        if system == "Darwin":
            subprocess.run(["open", directory], check=True, timeout=_OS_CMD_TIMEOUT_S)
        elif system == "Linux":
            subprocess.run(["xdg-open", directory], check=True, timeout=_OS_CMD_TIMEOUT_S)
        elif system == "Windows":
            os.startfile(directory)  # type: ignore
        else:
            raise UnsupportedPlatformError(f"Unsupported platform: {system}")

    @staticmethod
    def find_vscode() -> str | None:
        """Find VSCode executable path.

        Returns the path to use for opening files, or None if not found.
        - macOS: checks PATH first, then /Applications/Visual Studio Code.app
        - Linux/Windows: checks PATH
        """
        code_path = shutil.which("code")
        if code_path:
            return code_path

        if platform.system() == "Darwin":
            vscode_app = "/Applications/Visual Studio Code.app"
            if os.path.exists(vscode_app):
                return vscode_app

        return None

    @staticmethod
    def open_in_vscode(vscode_path: str, settings_path: str) -> None:
        """Open a file in VSCode using a non-blocking Popen."""
        if vscode_path.endswith(".app"):
            subprocess.Popen(["open", "-a", vscode_path, settings_path])
        else:
            subprocess.Popen(
                [vscode_path, settings_path],
                **get_windows_subprocess_kwargs(),
            )
