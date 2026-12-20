"""Atomic on-disk storage, LKG recovery, monotonic revision tracking, and concurrency lock
for `~/.frago/model-ranking/`.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from frago.file_guard import (
    FileLockTimeoutError,
    atomic_write_text,
    backup_corrupted_file,
    lkg_path_for,
    locked_file,
)

logger = logging.getLogger(__name__)

HISTORY_RETENTION_DAYS = 30
SNAPSHOT_STALE_HOURS = 24
SCHEMA_VERSION = "1.0"

# Matches raw API keys (sk-..., ghp_..., AIza..., xoxb-..., etc.) — allows masked keys containing ****
_RAW_SECRET_RE = re.compile(
    r"(?:"
    r"sk-(?:ant-|proj-|or-v1-)?[A-Za-z0-9_-]{18,}"
    r"|AIza[0-9A-Za-z_-]{30,}"
    r"|gh[pousr]_[A-Za-z0-9]{25,}"
    r"|xox[baprs]-[A-Za-z0-9-]{20,}"
    r"|Bearer\s+[A-Za-z0-9._-]{24,}"
    r")"
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

# Process-local non-reentrant refresh mutex + monotonic watermark guard
_REFRESH_MUTEX = threading.Lock()
_REV_LOCK = threading.Lock()
_IN_MEMORY_PROBE_REV: int = 0
_IN_MEMORY_RANKING_REV: int = 0


def _frago_home_dir() -> Path:
    """Return `~/.frago` respecting `FRAGO_HOME`."""
    raw = os.environ.get("FRAGO_HOME", "").strip()
    return Path(raw).expanduser() if raw else (Path.home() / ".frago")


def ranking_dir() -> Path:
    """Return `~/.frago/model-ranking` respecting `FRAGO_HOME`."""
    return _frago_home_dir() / "model-ranking"


def profiles_file_path() -> Path:
    """Return `~/.frago/profiles.json` respecting `FRAGO_HOME`."""
    return _frago_home_dir() / "profiles.json"


def latest_snapshot_path() -> Path:
    return ranking_dir() / "latest.json"


def history_dir() -> Path:
    return ranking_dir() / "history"


def benchmarks_cache_path() -> Path:
    return ranking_dir() / "benchmarks_cache.json"


def refresh_lock_path() -> Path:
    return ranking_dir() / "refresh.lock"


def status_file_path() -> Path:
    return ranking_dir() / "refresh_status.json"


def mask_api_key(api_key: str | None) -> str | None:
    """Return a strictly masked representation (e.g. ``sk-c****3998``) or None."""
    raw = (api_key or "").strip()
    if not raw:
        return None
    if "****" in raw or "••••" in raw:
        return raw
    if len(raw) <= 8:
        return "****"
    return f"{raw[:4]}****{raw[-4:]}"


def sanitize_snapshot_secrets(obj: Any) -> Any:
    """Recursively scrub any accidental raw secrets or emails before disk write / API return."""
    if isinstance(obj, str):
        if "****" in obj and len(obj) <= 24:
            return obj
        cleaned = _RAW_SECRET_RE.sub("[REDACTED]", obj)
        cleaned = _EMAIL_RE.sub("[redacted-email]", cleaned)
        return cleaned
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            lk = str(k).lower()
            if lk in ("api_key", "decision_api_key", "access_token", "refresh_token", "authorization", "cookie"):
                continue
            out[k] = sanitize_snapshot_secrets(v)
        return out
    if isinstance(obj, list):
        return [sanitize_snapshot_secrets(item) for item in obj]
    return obj


def _validate_snapshot_structure(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("Model ranking snapshot root must be a JSON object")
    if "items" in data and not isinstance(data["items"], list):
        raise ValueError("Model ranking snapshot 'items' must be a list")
    if "unavailable_items" in data and not isinstance(data["unavailable_items"], list):
        raise ValueError("Model ranking snapshot 'unavailable_items' must be a list")
    return data


def load_latest_snapshot() -> dict[str, Any] | None:
    """Load `latest.json`, automatically recovering from `latest.json.lkg` if corrupted."""
    path = latest_snapshot_path()
    lkg = lkg_path_for(path)

    if not path.exists():
        if lkg.is_file():
            try:
                return _validate_snapshot_structure(
                    json.loads(lkg.read_text(encoding="utf-8"))
                )
            except Exception:
                return None
        return None

    try:
        raw = path.read_text(encoding="utf-8")
        data = _validate_snapshot_structure(json.loads(raw))
        return data
    except Exception as exc:
        logger.warning("model-ranking latest.json unreadable (%s); attempting LKG fallback", exc)
        if lkg.is_file():
            try:
                lkg_data = _validate_snapshot_structure(
                    json.loads(lkg.read_text(encoding="utf-8"))
                )
                backup_corrupted_file(path, reason="model_ranking_lkg")
                atomic_write_text(
                    path,
                    json.dumps(lkg_data, ensure_ascii=False, indent=2) + "\n",
                    save_lkg=False,
                )
                return lkg_data
            except Exception as lkg_exc:
                logger.warning("model-ranking LKG also unreadable: %s", lkg_exc)
        return None


def next_revisions(
    existing: Mapping[str, Any] | None,
    *,
    bump_probe: bool = False,
    bump_ranking: bool = False,
) -> tuple[int, int]:
    """Compute strictly monotonic ``(probe_rev, ranking_rev)`` across disk and memory."""
    global _IN_MEMORY_PROBE_REV, _IN_MEMORY_RANKING_REV
    disk_probe = int((existing or {}).get("probe_rev") or 0)
    disk_ranking = int((existing or {}).get("ranking_rev") or 0)
    with _REV_LOCK:
        cur_probe = max(_IN_MEMORY_PROBE_REV, disk_probe)
        cur_ranking = max(_IN_MEMORY_RANKING_REV, disk_ranking)
        if bump_probe:
            cur_probe += 1
        if bump_ranking:
            cur_ranking += 1
        _IN_MEMORY_PROBE_REV = cur_probe
        _IN_MEMORY_RANKING_REV = cur_ranking
        return cur_probe, cur_ranking


def reset_in_memory_revisions_for_test() -> None:
    """Test helper to clear process-local monotonic counters."""
    global _IN_MEMORY_PROBE_REV, _IN_MEMORY_RANKING_REV
    with _REV_LOCK:
        _IN_MEMORY_PROBE_REV = 0
        _IN_MEMORY_RANKING_REV = 0


def save_snapshot(
    snapshot: Mapping[str, Any],
    *,
    write_history: bool = True,
) -> dict[str, Any]:
    """Sanitize and atomically persist `latest.json` (+ `.lkg`) and daily history."""
    sanitized = sanitize_snapshot_secrets(dict(snapshot))
    _validate_snapshot_structure(sanitized)

    root = ranking_dir()
    root.mkdir(parents=True, exist_ok=True)
    path = latest_snapshot_path()
    payload_text = json.dumps(sanitized, ensure_ascii=False, indent=2) + "\n"

    # Double-check zero raw secret leaks in serialized text
    if _RAW_SECRET_RE.search(payload_text):
        raise ValueError("Refusing to persist model ranking snapshot containing unmasked secret")

    atomic_write_text(path, payload_text, save_lkg=True)

    snap_date = str(sanitized.get("snapshot_date") or "").strip()
    if write_history and snap_date:
        hdir = history_dir()
        hdir.mkdir(parents=True, exist_ok=True)
        hist_file = hdir / f"{snap_date}.json"
        atomic_write_text(hist_file, payload_text, save_lkg=False)
        prune_old_history(hdir, keep_days=HISTORY_RETENTION_DAYS)

    return sanitized


def prune_old_history(hdir: Path | None = None, *, keep_days: int = HISTORY_RETENTION_DAYS) -> int:
    """Remove history files older than ``keep_days`` days; return number removed."""
    target_dir = hdir if hdir is not None else history_dir()
    if not target_dir.is_dir():
        return 0
    cutoff = (datetime.now().date() - timedelta(days=keep_days))
    removed = 0
    for f in target_dir.glob("*.json"):
        try:
            file_date = datetime.strptime(f.stem, "%Y-%m-%d").date()
        except ValueError:
            continue
        if file_date < cutoff:
            with contextlib.suppress(OSError):
                f.unlink()
                removed += 1
    return removed


def is_snapshot_stale(
    snapshot: Mapping[str, Any] | None,
    *,
    max_age_hours: float = SNAPSHOT_STALE_HOURS,
    now_utc: datetime | None = None,
    profiles_path: Path | None = None,
) -> bool:
    """Return True if snapshot is missing, older than ``max_age_hours``,
    or if ``profiles.json`` (respecting ``FRAGO_HOME``) was modified after ``generated_at``.
    """
    if not snapshot:
        return True
    raw_ts = str(snapshot.get("generated_at") or "").strip()
    if not raw_ts:
        return True
    try:
        ts_norm = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
        dt = datetime.fromisoformat(ts_norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        dt_utc = dt.astimezone(UTC)
        ref = now_utc if now_utc is not None else datetime.now(UTC)
        if (ref - dt_utc) > timedelta(hours=max_age_hours):
            return True
    except ValueError:
        return True

    p_path = profiles_path if profiles_path is not None else profiles_file_path()
    try:
        if p_path.is_file():
            mtime_utc = datetime.fromtimestamp(p_path.stat().st_mtime, tz=UTC)
            if mtime_utc > dt_utc:
                return True
    except OSError:
        pass
    return False


def save_refresh_status(status: Mapping[str, Any]) -> None:
    """Persist lightweight refresh progress status (never touches `latest.json`)."""
    root = ranking_dir()
    root.mkdir(parents=True, exist_ok=True)
    clean = sanitize_snapshot_secrets(dict(status))
    with contextlib.suppress(OSError):
        atomic_write_text(
            status_file_path(),
            json.dumps(clean, ensure_ascii=False, indent=2) + "\n",
            save_lkg=False,
        )


def load_refresh_status() -> dict[str, Any]:
    path = status_file_path()
    if not path.is_file():
        return {
            "status": "idle",
            "run_id": None,
            "stage": None,
            "completed_steps": 0,
            "total_steps": 0,
            "started_at": None,
            "finished_at": None,
            "error": None,
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {
        "status": "idle",
        "run_id": None,
        "stage": None,
        "completed_steps": 0,
        "total_steps": 0,
        "started_at": None,
        "finished_at": None,
        "error": None,
    }


@contextlib.contextmanager
def try_acquire_refresh_lock(*, timeout_s: float = 0.05) -> Iterator[bool]:
    """Non-blocking in-process + cross-process mutual exclusion lock via `refresh.lock`."""
    if not _REFRESH_MUTEX.acquire(blocking=False):
        yield False
        return
    try:
        lock_file = refresh_lock_path()
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            with locked_file(lock_file, exclusive=True, timeout_s=timeout_s):
                yield True
        except (TimeoutError, FileLockTimeoutError):
            yield False
    finally:
        _REFRESH_MUTEX.release()
