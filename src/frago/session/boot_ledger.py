"""Cross-platform host cold-reboot detection & post-reboot callback warmup ledger.

Provides:
- ``get_host_boot_time_epoch()`` across macOS (``sysctl -n kern.boottime``),
  Linux (``/proc/stat`` ``btime``), and Windows (``GetTickCount64``).
- Persistent boot ledger at ``~/.frago/workbench/server-boot-ledger.json`` guarded
  by ``locked_file`` + ``atomic_write_text``.
- Cold-reboot vs normal server-restart discrimination:
  * Host cold reboot (``host_boot_epoch`` changed by >5s OR host uptime < 300s) ->
    90s callback warmup window (``FRAGO_REBOOT_CALLBACK_WARMUP_S``, default 90.0)
    plus post-reboot stabilization window (warmup + 300s).
  * Normal server restart (same host boot epoch, uptime >= 300s) ->
    5s buffer (``FRAGO_RESTART_CALLBACK_WARMUP_S``, default 5.0).
- Cold-caller stagger pacing (1 cold caller wake per 5s, ``FRAGO_REBOOT_CALLBACK_STAGGER_S``).
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from frago.employee.store import frago_home
from frago.file_guard import atomic_write_text, locked_file

logger = logging.getLogger(__name__)

BOOT_LEDGER_FILENAME = "server-boot-ledger.json"
DEFAULT_REBOOT_CALLBACK_WARMUP_S = 90.0
DEFAULT_RESTART_CALLBACK_WARMUP_S = 5.0
DEFAULT_COLD_CALLER_STAGGER_S = 5.0
HOST_RECENT_BOOT_UPTIME_THRESHOLD_S = 300.0
POST_REBOOT_STABILIZATION_EXTRA_S = 300.0
_BOOT_EPOCH_DIFF_THRESHOLD_S = 5.0

_SYSCTL_SEC_RE = re.compile(r"\bsec\s*=\s*(\d+)")

_STATE_LOCK = threading.RLock()
_BOOT_STATE: dict[str, Any] = {
    "initialized": False,
    "is_cold_reboot": False,
    "host_boot_epoch": None,
    "previous_host_boot_epoch": None,
    "server_boot_id": None,
    "previous_server_boot_id": None,
    "recorded_at": 0.0,
    "warmup_seconds": 0.0,
    "warmup_until": 0.0,
    "stabilization_until": 0.0,
}

# Optional test override for deterministic host boot epoch injection
_host_boot_epoch_override: float | None = None


def set_host_boot_epoch_override(epoch: float | None) -> None:
    """Override host boot epoch (primarily for unit tests)."""
    global _host_boot_epoch_override
    with _STATE_LOCK:
        _host_boot_epoch_override = float(epoch) if epoch is not None else None


def reset_boot_state() -> None:
    """Reset in-memory boot ledger cache (for unit tests)."""
    with _STATE_LOCK:
        _BOOT_STATE.update(
            {
                "initialized": False,
                "is_cold_reboot": False,
                "host_boot_epoch": None,
                "previous_host_boot_epoch": None,
                "server_boot_id": None,
                "previous_server_boot_id": None,
                "recorded_at": 0.0,
                "warmup_seconds": 0.0,
                "warmup_until": 0.0,
                "stabilization_until": 0.0,
            }
        )


def boot_ledger_path(ledger_path: Path | None = None) -> Path:
    """Return the persisted server boot ledger file path."""
    if ledger_path is not None:
        return ledger_path
    return frago_home() / "workbench" / BOOT_LEDGER_FILENAME


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, float(raw))
    except ValueError:
        return default


def get_reboot_warmup_seconds() -> float:
    return _env_float("FRAGO_REBOOT_CALLBACK_WARMUP_S", DEFAULT_REBOOT_CALLBACK_WARMUP_S, minimum=0.0)


def get_restart_warmup_seconds() -> float:
    return _env_float("FRAGO_RESTART_CALLBACK_WARMUP_S", DEFAULT_RESTART_CALLBACK_WARMUP_S, minimum=0.0)


def get_cold_caller_stagger_seconds() -> float:
    return _env_float("FRAGO_REBOOT_CALLBACK_STAGGER_S", DEFAULT_COLD_CALLER_STAGGER_S, minimum=0.0)


def get_host_boot_time_epoch() -> float | None:
    """Return the host OS boot time as Unix epoch seconds (cross-platform)."""
    with _STATE_LOCK:
        if _host_boot_epoch_override is not None:
            return _host_boot_epoch_override

    plat = sys.platform
    if plat == "darwin":
        try:
            proc = subprocess.run(
                ["sysctl", "-n", "kern.boottime"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            match = _SYSCTL_SEC_RE.search(proc.stdout or "")
            if match:
                return float(int(match.group(1)))
        except Exception:
            logger.debug("Failed to read macOS kern.boottime", exc_info=True)
        return None

    if plat.startswith("linux"):
        try:
            with Path("/proc/stat").open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    if line.startswith("btime "):
                        parts = line.split()
                        if len(parts) >= 2:
                            return float(int(parts[1]))
        except OSError:
            logger.debug("Failed to read /proc/stat btime", exc_info=True)
        return None

    if plat == "win32":
        try:
            kernel32 = getattr(ctypes, "windll", None)
            if kernel32 is not None:
                get_tick = kernel32.kernel32.GetTickCount64
                get_tick.restype = ctypes.c_uint64
                uptime_s = float(get_tick()) / 1000.0
                # Quantize to nearest second to avoid minor jitter across consecutive probes
                return float(int(round(time.time() - uptime_s)))
        except Exception:
            logger.debug("Failed to read Windows GetTickCount64", exc_info=True)
        return None

    return None


def has_host_rebooted_since(
    recorded_boot_epoch: float | None,
    *,
    current_boot_epoch: float | None = None,
) -> bool:
    """Return True if host OS boot time changed significantly since ``recorded_boot_epoch``."""
    if recorded_boot_epoch is None:
        return False
    cur = current_boot_epoch if current_boot_epoch is not None else get_host_boot_time_epoch()
    if cur is None:
        return False
    try:
        return abs(float(cur) - float(recorded_boot_epoch)) > _BOOT_EPOCH_DIFF_THRESHOLD_S
    except (TypeError, ValueError):
        return False


def read_boot_ledger(ledger_path: Path | None = None) -> dict[str, Any]:
    """Read the persisted server boot ledger without creating files."""
    path = boot_ledger_path(ledger_path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def record_server_boot_and_detect_cold_reboot(
    *,
    server_boot_id: str | None = None,
    now_ts: float | None = None,
    boot_epoch: float | None = None,
    ledger_path: Path | None = None,
) -> dict[str, Any]:
    """Persist current boot metadata and classify whether this startup follows a host cold reboot."""
    now = float(now_ts) if now_ts is not None else time.time()
    cur_boot_epoch = boot_epoch if boot_epoch is not None else get_host_boot_time_epoch()
    eff_server_boot_id = (server_boot_id or "").strip() or None
    if eff_server_boot_id is None:
        with contextlib.suppress(Exception):
            from frago.server.websocket import get_server_boot_id

            eff_server_boot_id = get_server_boot_id()

    path = boot_ledger_path(ledger_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    prev_data: dict[str, Any] = {}
    with locked_file(path, timeout_s=5.0, exclusive=True):
        if path.is_file():
            with contextlib.suppress(OSError, ValueError):
                parsed = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    prev_data = parsed

        raw_prev_boot = prev_data.get("host_boot_epoch")
        prev_boot_epoch: float | None = (
            float(raw_prev_boot)
            if isinstance(raw_prev_boot, int | float) and not isinstance(raw_prev_boot, bool)
            else None
        )
        prev_server_boot_id = (
            str(prev_data.get("server_boot_id") or "").strip() or None
        )

        boot_epoch_changed = has_host_rebooted_since(
            prev_boot_epoch, current_boot_epoch=cur_boot_epoch
        )
        host_recently_booted = (
            cur_boot_epoch is not None
            and 0.0 <= (now - cur_boot_epoch) < HOST_RECENT_BOOT_UPTIME_THRESHOLD_S
        )
        is_cold_reboot = bool(boot_epoch_changed or host_recently_booted)

        warmup_s = (
            get_reboot_warmup_seconds() if is_cold_reboot else get_restart_warmup_seconds()
        )
        warmup_until = now + warmup_s
        stabilization_until = (
            warmup_until + POST_REBOOT_STABILIZATION_EXTRA_S if is_cold_reboot else warmup_until
        )

        persisted = {
            "version": 1,
            "host_boot_epoch": cur_boot_epoch,
            "previous_host_boot_epoch": prev_boot_epoch,
            "server_boot_id": eff_server_boot_id,
            "previous_server_boot_id": prev_server_boot_id,
            "is_cold_reboot": is_cold_reboot,
            "recorded_at": now,
            "last_cold_reboot_at": (
                now if is_cold_reboot else prev_data.get("last_cold_reboot_at")
            ),
            "warmup_seconds": warmup_s,
            "warmup_until": warmup_until,
        }
        atomic_write_text(
            path,
            json.dumps(persisted, ensure_ascii=False, indent=2) + "\n",
        )

    state_snapshot = {
        "initialized": True,
        "is_cold_reboot": is_cold_reboot,
        "boot_epoch_changed": boot_epoch_changed,
        "host_recently_booted": host_recently_booted,
        "host_boot_epoch": cur_boot_epoch,
        "previous_host_boot_epoch": prev_boot_epoch,
        "server_boot_id": eff_server_boot_id,
        "previous_server_boot_id": prev_server_boot_id,
        "recorded_at": now,
        "warmup_seconds": warmup_s,
        "warmup_until": warmup_until,
        "stabilization_until": stabilization_until,
    }
    with _STATE_LOCK:
        _BOOT_STATE.update(state_snapshot)

    logger.info(
        "Server boot ledger recorded (cold_reboot=%s, boot_epoch=%s, prev_boot=%s, warmup=%.1fs)",
        is_cold_reboot,
        cur_boot_epoch,
        prev_boot_epoch,
        warmup_s,
    )
    return dict(state_snapshot)


def get_boot_state() -> dict[str, Any]:
    """Return a copy of the current in-process server boot state."""
    with _STATE_LOCK:
        return dict(_BOOT_STATE)


def get_callback_warmup_remaining_s(*, now_ts: float | None = None) -> float:
    """Return remaining seconds of the post-boot callback warmup gate (0.0 when ready)."""
    now = float(now_ts) if now_ts is not None else time.time()
    with _STATE_LOCK:
        if not _BOOT_STATE.get("initialized"):
            return 0.0
        until = float(_BOOT_STATE.get("warmup_until") or 0.0)
    return max(0.0, until - now)


def is_in_post_reboot_recovery_window(*, now_ts: float | None = None) -> bool:
    """Return True while the host is inside the cold-reboot warmup + stabilization window."""
    now = float(now_ts) if now_ts is not None else time.time()
    with _STATE_LOCK:
        if not _BOOT_STATE.get("initialized") or not _BOOT_STATE.get("is_cold_reboot"):
            return False
        stab_until = float(_BOOT_STATE.get("stabilization_until") or 0.0)
    return now < stab_until


def current_server_boot_id() -> str | None:
    """Return the active server_boot_id if available."""
    with _STATE_LOCK:
        bid = _BOOT_STATE.get("server_boot_id")
        if isinstance(bid, str) and bid.strip():
            return bid.strip()
    with contextlib.suppress(Exception):
        from frago.server.websocket import get_server_boot_id

        return get_server_boot_id()
    return None
