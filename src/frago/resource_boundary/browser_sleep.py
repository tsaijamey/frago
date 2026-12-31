"""Managed `Chrome for Testing` idle activity probe, sleep controller, and on-demand wake.

Rules (PM-RELEASE-20261229-RESOURCE-BOUNDARY-P1P2-1):
- Frago-managed `Chrome for Testing` (`~/.frago/profiles/cft/extension`) IS included in
  Frago's 60% self-memory accounting.
- Under `L2_throttle`: auto-sleep managed CfT when `active_call_count == 0` AND
  `idle_secs >= 180s` (3 minutes).
- Under `L3_critical`: sleep immediately when `active_call_count == 0`.
- Attached user daily browsers (Chrome / Edge / Brave / Vivaldi / Safari / Arc using
  system user profiles) are STRICTLY excluded from self-memory AND NEVER slept.
- Every sleep execution passes through `@ontological_action(build_sleep_idle_managed_browser_contract())`.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from frago.browser.extension.native_host import SOCK_PATH, DaemonClient
from frago.browser.extension.transport import (
    is_pid_alive,
    probe_bridge_endpoint,
    read_profile_lock_pid,
)
from frago.ontology.contracts import ontological_action
from frago.ontology.registry import DEFAULT_DOMAIN_REGISTRY
from frago.ontology.runtime import (
    HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS,
    HostResourcePressureLevel,
    build_sleep_idle_managed_browser_contract,
)
from frago.resource_boundary.memory_meter import (
    ProcessRecord,
    _is_user_daily_browser_profile,
    get_process_memory_bytes,
    is_managed_cft_process,
)

logger = logging.getLogger(__name__)

# In-process record of last sleep event so extension backend can distinguish a
# deliberate resource-boundary sleep from a manual stop when auto-waking on demand.
_LAST_SLEEP_TS: float | None = None
_LAST_SLEPT_PROFILE: str | None = None


@lru_cache(maxsize=1)
def _sleep_browser_contract() -> Any:
    return build_sleep_idle_managed_browser_contract()


@lru_cache(maxsize=1)
def _scheduler_initiator() -> Any:
    return DEFAULT_DOMAIN_REGISTRY.create(
        "PrimarySchedulerRole",
        bearer_id="system:resource-boundary-browser-sleep",
        context_id="global:resource-boundary",
        role_kind="primary_scheduler",
    )


def _browser_target(profile_dir: str) -> Any:
    return DEFAULT_DOMAIN_REGISTRY.create(
        "BrowserTabGroup",
        uid=f"browser_profile:{profile_dir}",
        resource_kind="BrowserTabGroup",
    )


@dataclass(frozen=True)
class ManagedBrowserProbe:
    """Snapshot of the managed Chrome for Testing browser's liveness and activity."""

    profile_dir: str
    is_managed_cft: bool
    running: bool
    browser_pid: int | None
    active_call_count: int
    idle_secs: float
    memory_bytes: int
    reason: str = ""


def is_managed_cft_profile_dir(
    profile_dir: Path | str,
    *,
    cft_root_dir: Path | str | None = None,
) -> bool:
    """Verify `profile_dir` lies under Frago's dedicated CfT profile root (never a user daily profile)."""
    raw = str(profile_dir or "").strip()
    if not raw or _is_user_daily_browser_profile(raw):
        return False
    expected_root = (
        Path(cft_root_dir).expanduser()
        if cft_root_dir is not None
        else (Path.home() / ".frago" / "profiles" / "cft")
    )
    cand = os.path.normpath(os.path.expanduser(raw)).lower()
    root = os.path.normpath(str(expected_root)).lower()
    return cand == root or cand.startswith(root + os.sep)


def _collect_cft_tree_memory_bytes(root_pid: int) -> int:
    """Sum platform physical footprint across `root_pid` and all its Chromium helper children."""
    if root_pid <= 0:
        return 0
    try:
        import psutil

        root_proc = psutil.Process(root_pid)
        pids = [root_pid] + [c.pid for c in root_proc.children(recursive=True)]
    except Exception:
        pids = [root_pid]
    total = 0
    for pid in pids:
        mem = get_process_memory_bytes(pid)
        if mem:
            total += int(mem)
    return total


def _is_pid_non_zombie_alive(pid: int) -> bool:
    if pid <= 0 or not is_pid_alive(pid):
        return False
    try:
        import psutil

        status = psutil.Process(pid).status()
        if status == psutil.STATUS_ZOMBIE:
            return False
    except Exception:
        pass
    return True


def _terminate_pid_with_grace(pid: int, timeout: float = 10.0) -> tuple[bool, bool]:
    """Send SIGTERM -> wait for non-zombie exit -> escalate to SIGKILL."""
    import signal as _sig

    if not _is_pid_non_zombie_alive(pid):
        return True, False
    try:
        os.kill(pid, _sig.SIGTERM)
    except ProcessLookupError:
        return True, False
    except PermissionError:
        return False, False
    except OSError:
        return (not _is_pid_non_zombie_alive(pid)), False

    deadline = time.time() + max(0.2, float(timeout))
    while time.time() < deadline:
        if not _is_pid_non_zombie_alive(pid):
            return True, False
        time.sleep(0.05)

    sigkill = getattr(_sig, "SIGKILL", None)
    if sigkill is not None:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.kill(pid, sigkill)
        time.sleep(0.1)
    return (not _is_pid_non_zombie_alive(pid)), True


def _verify_pid_is_managed_cft(
    pid: int,
    *,
    profile_dir: Path,
    cft_root_dir: Path | str | None = None,
    cft_tools_root: Path | str | None = None,
) -> tuple[bool, float | None]:
    """Verify `pid` is live, belongs to Frago-managed CfT (not daily Chrome), and return create_time."""
    if pid <= 0 or not is_pid_alive(pid):
        return False, None
    try:
        import psutil

        proc = psutil.Process(pid)
        cmdline = tuple(proc.cmdline() or ())
        exe = proc.exe() or ""
        name = proc.name() or ""
        create_time = float(proc.create_time())
        rec = ProcessRecord(
            pid=pid,
            ppid=proc.ppid() or 0,
            name=name,
            cmdline=cmdline,
            exe=exe,
        )
        ok = is_managed_cft_process(
            rec,
            managed_cft_profile_dir=cft_root_dir or profile_dir.parent,
            cft_tools_root=cft_tools_root,
        )
        return ok, create_time
    except Exception:
        return False, None


def query_extension_daemon_activity(
    sock_path: Path = SOCK_PATH,
    *,
    timeout: float = 1.5,
) -> dict[str, Any] | None:
    """Query `system.activity` from the local extension daemon without touching Chrome tabs."""
    if not probe_bridge_endpoint(sock_path, timeout=0.3):
        return None
    client = DaemonClient(sock_path)
    try:
        resp = client.call("system.activity", {}, timeout=timeout)
    except Exception:
        return None
    finally:
        client.close()
    if isinstance(resp, dict) and isinstance(resp.get("result"), dict):
        return resp["result"]
    return None


def probe_managed_cft_activity(
    *,
    profile_dir: Path | None = None,
    cft_root_dir: Path | str | None = None,
    cft_tools_root: Path | str | None = None,
    sock_path: Path = SOCK_PATH,
    now_ts: float | None = None,
) -> ManagedBrowserProbe:
    """Inspect whether Frago-managed Chrome for Testing is running and how long it has been idle."""
    from frago.browser.backends.extension import extension_profile_dir

    profile = profile_dir if profile_dir is not None else extension_profile_dir("cft")
    profile_str = str(profile)
    is_managed = is_managed_cft_profile_dir(profile, cft_root_dir=cft_root_dir)
    if not is_managed:
        return ManagedBrowserProbe(
            profile_dir=profile_str,
            is_managed_cft=False,
            running=False,
            browser_pid=None,
            active_call_count=0,
            idle_secs=0.0,
            memory_bytes=0,
            reason="attached_user_daily_browser_excluded",
        )

    pid = read_profile_lock_pid(profile)
    if pid is None or not is_pid_alive(pid):
        return ManagedBrowserProbe(
            profile_dir=profile_str,
            is_managed_cft=True,
            running=False,
            browser_pid=None,
            active_call_count=0,
            idle_secs=0.0,
            memory_bytes=0,
            reason="not_running",
        )

    verified_cft, proc_create_ts = _verify_pid_is_managed_cft(
        pid,
        profile_dir=profile,
        cft_root_dir=cft_root_dir,
        cft_tools_root=cft_tools_root,
    )
    if not verified_cft:
        return ManagedBrowserProbe(
            profile_dir=profile_str,
            is_managed_cft=False,
            running=True,
            browser_pid=pid,
            active_call_count=0,
            idle_secs=0.0,
            memory_bytes=0,
            reason="pid_not_managed_cft",
        )

    now = float(now_ts) if now_ts is not None else time.time()
    activity = query_extension_daemon_activity(sock_path)
    if activity is not None:
        in_flight = max(0, int(activity.get("in_flight", 0)))
        raw_idle = activity.get("idle_secs")
        if isinstance(raw_idle, (int, float)) and raw_idle >= 0:
            idle_secs = float(raw_idle)
        else:
            last_act = float(activity.get("last_activity_at") or proc_create_ts or now)
            idle_secs = max(0.0, now - last_act)
    else:
        # Daemon unreachable: fall back to process age so a freshly launched CfT isn't slept early
        in_flight = 0
        idle_secs = max(0.0, now - proc_create_ts) if proc_create_ts is not None else 0.0

    mem_bytes = _collect_cft_tree_memory_bytes(pid)
    return ManagedBrowserProbe(
        profile_dir=profile_str,
        is_managed_cft=True,
        running=True,
        browser_pid=pid,
        active_call_count=in_flight,
        idle_secs=idle_secs,
        memory_bytes=mem_bytes,
        reason="running",
    )


def sleep_idle_managed_cft(
    *,
    profile_dir: str,
    is_managed_cft: bool,
    pressure_state: str,
    idle_secs: float,
    active_call_count: int,
    browser_pid: int | None = None,
    kill_fn: Callable[[int, float], tuple[bool, bool]] | None = None,
    grace_timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Sleep an idle Frago-managed CfT browser under `@ontological_action` contract enforcement.

    Raises `ActionContractError` if called on a user daily browser (`is_managed_cft=False`),
    while calls are in flight (`active_call_count > 0`), at `L0_normal`/`L1_warning`,
    or at `L2_throttle` with `idle_secs < 180s`.
    """
    global _LAST_SLEEP_TS, _LAST_SLEPT_PROFILE
    contract = _sleep_browser_contract()

    @ontological_action(contract)
    def _exec(
        *,
        initiator: Any,
        target: Any,
        profile_dir: str,
        is_managed_cft: bool,
        pressure_state: str,
        idle_secs: float,
        active_call_count: int,
    ) -> dict[str, Any]:
        _ = (initiator, target, is_managed_cft, active_call_count)
        profile_path = Path(profile_dir)
        pid = browser_pid if browser_pid is not None else read_profile_lock_pid(profile_path)
        if pid is None or not is_pid_alive(pid):
            return {
                "slept": False,
                "reason": "already_stopped",
                "profile_dir": profile_dir,
                "pressure_state": pressure_state,
                "browser_pid": None,
                "freed_bytes": 0,
            }

        before_bytes = _collect_cft_tree_memory_bytes(pid)
        if kill_fn is not None:
            stopped, force_killed = kill_fn(pid, grace_timeout_s)
        else:
            stopped, force_killed = _terminate_pid_with_grace(pid, timeout=grace_timeout_s)

        if stopped:
            for fname in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
                f = profile_path / fname
                with contextlib.suppress(OSError):
                    if f.exists() or f.is_symlink():
                        f.unlink()
            global _LAST_SLEEP_TS, _LAST_SLEPT_PROFILE
            _LAST_SLEEP_TS = time.time()
            _LAST_SLEPT_PROFILE = profile_dir
            logger.info(
                "[resource-boundary] Slept idle managed Chrome for Testing "
                "(pid=%d, pressure=%s, idle=%.1fs, freed=%.1f MiB)",
                pid,
                pressure_state,
                idle_secs,
                before_bytes / (1024.0 * 1024.0),
            )

        return {
            "slept": bool(stopped),
            "force_killed": bool(force_killed),
            "reason": "slept_idle_managed_cft" if stopped else "kill_failed",
            "profile_dir": profile_dir,
            "pressure_state": pressure_state,
            "browser_pid": pid,
            "idle_secs": round(float(idle_secs), 1),
            "freed_bytes": before_bytes if stopped else 0,
        }

    return _exec(
        initiator=_scheduler_initiator(),
        target=_browser_target(profile_dir),
        profile_dir=str(profile_dir),
        is_managed_cft=bool(is_managed_cft),
        pressure_state=str(pressure_state),
        idle_secs=float(idle_secs),
        active_call_count=int(active_call_count),
    )


def maybe_sleep_idle_managed_cft(
    *,
    pressure_state: str,
    profile_dir: Path | None = None,
    cft_root_dir: Path | str | None = None,
    cft_tools_root: Path | str | None = None,
    sock_path: Path = SOCK_PATH,
    now_ts: float | None = None,
    kill_fn: Callable[[int, float], tuple[bool, bool]] | None = None,
) -> dict[str, Any]:
    """Evaluate policy thresholds and sleep managed CfT only when eligible."""
    state = str(pressure_state or HostResourcePressureLevel.L0_NORMAL.value).strip()
    if state not in (
        HostResourcePressureLevel.L2_THROTTLE.value,
        HostResourcePressureLevel.L3_CRITICAL.value,
    ):
        return {"slept": False, "reason": "pressure_below_sleep_tier", "pressure_state": state}

    probe = probe_managed_cft_activity(
        profile_dir=profile_dir,
        cft_root_dir=cft_root_dir,
        cft_tools_root=cft_tools_root,
        sock_path=sock_path,
        now_ts=now_ts,
    )
    if not probe.is_managed_cft:
        return {
            "slept": False,
            "reason": probe.reason or "attached_user_daily_browser_excluded",
            "profile_dir": probe.profile_dir,
        }
    if not probe.running or probe.browser_pid is None:
        return {
            "slept": False,
            "reason": "not_running",
            "profile_dir": probe.profile_dir,
        }
    if probe.active_call_count > 0:
        return {
            "slept": False,
            "reason": "active_calls_in_flight",
            "active_call_count": probe.active_call_count,
            "profile_dir": probe.profile_dir,
        }

    l2_min_idle = float(HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS.get("cft_l2_idle_sleep_secs", 180.0))
    if state == HostResourcePressureLevel.L2_THROTTLE.value and probe.idle_secs < l2_min_idle:
        return {
            "slept": False,
            "reason": "idle_below_l2_threshold",
            "idle_secs": round(probe.idle_secs, 1),
            "threshold_secs": l2_min_idle,
            "profile_dir": probe.profile_dir,
        }

    return sleep_idle_managed_cft(
        profile_dir=probe.profile_dir,
        is_managed_cft=True,
        pressure_state=state,
        idle_secs=probe.idle_secs,
        active_call_count=0,
        browser_pid=probe.browser_pid,
        kill_fn=kill_fn,
    )


def was_managed_cft_recently_slept(profile_dir: str | None = None) -> bool:
    """Return True if resource-boundary controller slept managed CfT in this process."""
    if _LAST_SLEEP_TS is None:
        return False
    if profile_dir and _LAST_SLEPT_PROFILE:
        return os.path.normpath(profile_dir) == os.path.normpath(_LAST_SLEPT_PROFILE)
    return True


def ensure_managed_cft_awake(
    *,
    profile_dir: Path | None = None,
    bridge_timeout: float = 30.0,
) -> dict[str, Any]:
    """Smoothly relaunch managed Chrome for Testing on demand after an idle sleep."""
    from frago.browser.backends.extension import extension_profile_dir
    from frago.browser.extension.lifecycle import start_extension_bridge

    profile = profile_dir if profile_dir is not None else extension_profile_dir("cft")
    if not is_managed_cft_profile_dir(profile):
        return {"woken": False, "reason": "not_managed_cft_profile"}
    res = start_extension_bridge(
        profile_dir=profile,
        bridge_timeout=bridge_timeout,
    )
    return {
        "woken": True,
        "browser_pid": res.browser_pid,
        "profile_dir": res.profile_dir,
        "browser_brand": res.browser_brand,
    }
