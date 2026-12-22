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


def quota_signals_path() -> Path:
    return ranking_dir() / "quota-signals.json"


QUOTA_SIGNAL_RATE_LIMIT_COOLDOWN_S: int = 30 * 60
QUOTA_SIGNAL_EXHAUSTED_COOLDOWN_S: int = 2 * 3600
QUOTA_SIGNAL_ESCALATE_WINDOW_S: int = 15 * 60
QUOTA_SIGNAL_WS_THROTTLE_S: float = 5.0

_QUOTA_SIGNAL_LOCK = threading.Lock()
_LAST_SIGNAL_BROADCAST: dict[tuple[str, str, str], float] = {}
_LAST_AGY_REFRESH_TRIGGER: float = 0.0

_QUOTA_EXHAUSTED_RE = re.compile(
    r"(?i:quota\s+exceeded|insufficient\s+(?:credit|balance|quota)"
    r"|you\s+have\s+reached\s+your\s+(?:usage\s+)?limit"
    r"|usage\s+limit\s+(?:reached|exceeded)"
    r"|credit\s+balance\s+is\s+too\s+low)"
)
_RATE_LIMIT_RE = re.compile(
    r"(?i:\b(?:http\s*)?429\b|rate[_\s-]*limit(?:ed|s)?|too\s+many\s+requests|resource_exhausted)"
)


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


def load_quota_signals(
    *,
    now_utc: datetime | None = None,
    prune_expired: bool = True,
) -> list[dict[str, Any]]:
    """Load active, non-expired `RuntimeQuotaSignal` records from `quota-signals.json`.

    Automatically filters out expired cooldowns and disabled harnesses (auto-healing).
    """
    from frago.init.profile_targets import DISPLAY_NAMES
    from frago.ontology.runtime import is_kernel_disabled

    path = quota_signals_path()
    if not path.is_file():
        return []

    ref = now_utc.astimezone(UTC) if now_utc is not None else datetime.now(UTC)
    try:
        raw_data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    entries = raw_data.get("signals") if isinstance(raw_data, dict) else (raw_data if isinstance(raw_data, list) else [])
    if not isinstance(entries, list):
        return []

    active: list[dict[str, Any]] = []
    dirty = False
    for item in entries:
        if not isinstance(item, Mapping):
            dirty = True
            continue
        harness = str(item.get("harness") or "").strip().lower()
        kind = str(item.get("kind") or "").strip().lower()
        if not harness or kind not in ("rate_limited", "quota_exhausted") or is_kernel_disabled(harness):
            dirty = True
            continue
        cd_dt = _parse_iso_utc(str(item.get("cooldown_until") or ""))
        if cd_dt is None or cd_dt <= ref:
            dirty = True
            continue
        remaining_s = max(0, int((cd_dt - ref).total_seconds()))
        model_group = str(item.get("model_group") or "default").strip().lower() or "default"
        sig_id = str(item.get("signal_id") or f"{harness}:{model_group}:{kind}").strip()
        active.append(
            {
                "signal_id": sig_id,
                "harness": harness,
                "display_name": DISPLAY_NAMES.get(harness, harness),
                "model_group": model_group,
                "kind": kind,
                "source": str(item.get("source") or "driver_pane"),
                "observed_at": str(item.get("observed_at") or ""),
                "cooldown_until": str(item.get("cooldown_until") or ""),
                "remaining_seconds": remaining_s,
                "hit_count": max(1, int(item.get("hit_count") or 1)),
                "summary": str(item.get("summary") or "")[:180],
            }
        )

    if dirty and prune_expired:
        with contextlib.suppress(Exception):
            with locked_file(path, exclusive=True, timeout_s=1.0):
                payload = {
                    "schema_version": SCHEMA_VERSION,
                    "updated_at": ref.isoformat(timespec="seconds"),
                    "signals": active,
                }
                atomic_write_text(
                    path,
                    json.dumps(sanitize_snapshot_secrets(payload), ensure_ascii=False, indent=2) + "\n",
                    save_lkg=False,
                )

    return active


def record_quota_signal(
    harness: str,
    *,
    kind: str = "rate_limited",
    model_group: str = "default",
    source: str = "driver_pane",
    summary: str | None = None,
    reset_at: str | None = None,
    now_utc: datetime | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Atomically record a sanitized runtime 429 / quota-exhausted signal.

    Returns ``(recorded_signal, should_broadcast)``. Deduplicates by
    ``(harness, model_group)`` and escalates 2 consecutive ``rate_limited`` hits
    within 15 minutes to ``quota_exhausted``.
    """
    import time as _time

    from frago.init.profile_targets import DISPLAY_NAMES
    from frago.ontology.runtime import active_agent_kernels, is_kernel_disabled, normalize_kernel_id

    norm_h = normalize_kernel_id(harness)
    norm_kind = str(kind or "rate_limited").strip().lower()
    norm_grp = str(model_group or "default").strip().lower() or "default"
    if not norm_h or is_kernel_disabled(norm_h) or norm_h not in active_agent_kernels():
        return None, False
    if norm_kind not in ("rate_limited", "quota_exhausted"):
        return None, False

    ref = now_utc.astimezone(UTC) if now_utc is not None else datetime.now(UTC)
    ref_local = ref.astimezone()
    path = quota_signals_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    with _QUOTA_SIGNAL_LOCK:
        with locked_file(path, exclusive=True, timeout_s=2.0):
            existing_active = load_quota_signals(now_utc=ref, prune_expired=False)
            remaining: list[dict[str, Any]] = []
            prev: dict[str, Any] | None = None
            for item in existing_active:
                if item["harness"] == norm_h and item["model_group"] == norm_grp:
                    prev = item
                else:
                    remaining.append(item)

            prev_kind = prev["kind"] if prev else None
            hit_count = int(prev["hit_count"]) + 1 if prev else 1
            effective_kind = norm_kind

            if prev is not None and prev_kind == "quota_exhausted":
                effective_kind = "quota_exhausted"
            elif prev is not None and prev_kind == "rate_limited" and norm_kind == "rate_limited":
                prev_obs = _parse_iso_utc(prev.get("observed_at"))
                if prev_obs is not None and (ref - prev_obs).total_seconds() <= QUOTA_SIGNAL_ESCALATE_WINDOW_S:
                    effective_kind = "quota_exhausted"

            # Compute cooldown_until
            reset_dt = _parse_iso_utc(reset_at)
            if effective_kind == "quota_exhausted":
                if reset_dt is not None and reset_dt > ref:
                    cd_dt = reset_dt
                else:
                    cd_dt = ref + timedelta(seconds=QUOTA_SIGNAL_EXHAUSTED_COOLDOWN_S)
            else:
                cd_dt = ref + timedelta(seconds=QUOTA_SIGNAL_RATE_LIMIT_COOLDOWN_S)

            default_summary = (
                "运行期捕获周期配额耗尽信号，已进入冷却与混合分流"
                if effective_kind == "quota_exhausted"
                else "运行期捕获 429 速率限制，已临时进入混合分流冷却"
            )
            clean_summary = str(sanitize_snapshot_secrets((summary or default_summary).strip()))[:180]
            sig_id = f"{norm_h}:{norm_grp}:{effective_kind}"
            record: dict[str, Any] = {
                "signal_id": sig_id,
                "harness": norm_h,
                "display_name": DISPLAY_NAMES.get(norm_h, norm_h),
                "model_group": norm_grp,
                "kind": effective_kind,
                "source": str(source or "driver_pane"),
                "observed_at": ref_local.isoformat(timespec="seconds"),
                "cooldown_until": cd_dt.astimezone().isoformat(timespec="seconds"),
                "remaining_seconds": max(0, int((cd_dt - ref).total_seconds())),
                "hit_count": hit_count,
                "summary": clean_summary,
            }
            remaining.append(record)

            payload = sanitize_snapshot_secrets(
                {
                    "schema_version": SCHEMA_VERSION,
                    "updated_at": ref_local.isoformat(timespec="seconds"),
                    "signals": remaining,
                }
            )
            atomic_write_text(
                path,
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                save_lkg=False,
            )

        # Broadcast on first record or escalation, with 5s throttle on repeated same-kind hits
        now_mono = _time.monotonic()
        bkey = (norm_h, norm_grp, effective_kind)
        is_new_or_escalated = prev is None or prev_kind != effective_kind
        last_sent = _LAST_SIGNAL_BROADCAST.get(bkey, 0.0)
        should_broadcast = is_new_or_escalated or (now_mono - last_sent) >= QUOTA_SIGNAL_WS_THROTTLE_S
        if should_broadcast:
            _LAST_SIGNAL_BROADCAST[bkey] = now_mono
            with contextlib.suppress(Exception):
                next_revisions(load_latest_snapshot(), bump_ranking=True)

    return record, should_broadcast


def clear_quota_signals(
    *,
    signal_id: str | None = None,
    harness: str | None = None,
    model_group: str | None = None,
    now_utc: datetime | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """Atomically clear matching active runtime quota signals (idempotent).

    Match priority: ``signal_id`` > ``harness`` (+ optional ``model_group``) > clear all.
    Returns ``(cleared_count, remaining_active_signals)``.
    """
    from frago.ontology.runtime import normalize_kernel_id

    ref = now_utc.astimezone(UTC) if now_utc is not None else datetime.now(UTC)
    path = quota_signals_path()
    clean_sig_id = (signal_id or "").strip()
    clean_harness = normalize_kernel_id(harness) if harness and harness.strip() else ""
    clean_group = (model_group or "").strip().lower()

    with _QUOTA_SIGNAL_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        with locked_file(path, exclusive=True, timeout_s=2.0):
            active = load_quota_signals(now_utc=ref, prune_expired=False)
            kept: list[dict[str, Any]] = []
            cleared = 0
            for item in active:
                matched = False
                if clean_sig_id:
                    matched = item.get("signal_id") == clean_sig_id
                elif clean_harness:
                    matched = item.get("harness") == clean_harness and (
                        not clean_group or item.get("model_group") == clean_group
                    )
                else:
                    matched = True
                if matched:
                    cleared += 1
                else:
                    kept.append(item)

            payload = sanitize_snapshot_secrets(
                {
                    "schema_version": SCHEMA_VERSION,
                    "updated_at": ref.astimezone().isoformat(timespec="seconds"),
                    "signals": kept,
                }
            )
            atomic_write_text(
                path,
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                save_lkg=False,
            )

        if cleared > 0:
            _LAST_SIGNAL_BROADCAST.clear()

    return cleared, kept


def observe_runtime_quota_text(
    harness: str,
    control_text: str,
    *,
    model_group: str = "default",
    source: str = "driver_pane",
    trigger_agy_refresh: bool = True,
) -> dict[str, Any] | None:
    """Classify an isolated driver control-area snippet and record a runtime quota signal if matched.

    MUST ONLY be called on isolated control-region / error-status lines (NEVER arbitrary assistant prose).
    """
    if not control_text or not control_text.strip():
        return None
    kind: str | None = None
    if _QUOTA_EXHAUSTED_RE.search(control_text):
        kind = "quota_exhausted"
    elif _RATE_LIMIT_RE.search(control_text):
        kind = "rate_limited"
    if kind is None:
        return None

    try:
        recorded, should_broadcast = record_quota_signal(
            harness,
            kind=kind,
            model_group=model_group,
            source=source,
        )
    except Exception:
        return None

    if (
        recorded is not None
        and should_broadcast
        and trigger_agy_refresh
        and recorded.get("harness") == "agy"
        and not os.environ.get("PYTEST_CURRENT_TEST")
    ):
        _maybe_trigger_agy_sub_refresh_async()
    return recorded


def _maybe_trigger_agy_sub_refresh_async() -> None:
    """On first live `agy` 429/quota hit, trigger one lightweight `agy`-only subscription probe."""
    global _LAST_AGY_REFRESH_TRIGGER
    import time as _time

    now = _time.monotonic()
    with _QUOTA_SIGNAL_LOCK:
        if (now - _LAST_AGY_REFRESH_TRIGGER) < 60.0:
            return
        _LAST_AGY_REFRESH_TRIGGER = now

    def _bg() -> None:
        with contextlib.suppress(Exception):
            from frago.ranking.engine import refresh_subscriptions_only

            refresh_subscriptions_only(harnesses=["agy"])

    threading.Thread(target=_bg, name="agy-quota-sub-refresh", daemon=True).start()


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
