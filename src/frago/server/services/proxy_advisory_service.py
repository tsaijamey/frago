"""Proxy path compatibility advisory service (PM-RELEASE-20261229-TOP2-SECURITY-GATE-1).

Implements Contract 3 (`ProxyPathAdvisoryProjection`):
- Evaluates configured custom/local proxy connections against the 2027-01-05
  `/v1/messages/` + no `x-api-key` custom gateway change.
- Dynamically computes `days_remaining` from `cutoff_date = "2027-01-05"` (zero hardcoded days).
- Maintains a 5-minute TTL cache and single-flight recheck lock with monotonic `advisory_rev`.
- Fresh zero-config users (no affected custom proxy connections) get `status="ok"`, `severity="none"`.
"""

from __future__ import annotations

import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime
from typing import Any

from frago.ontology.projectors import (
    PROXY_PATH_CUTOFF_DATE,
    mask_endpoint_host,
    project_proxy_path_advisory,
)
from frago.server.websocket import get_server_boot_id

logger = logging.getLogger(__name__)

_CACHE_TTL_S = 300.0
_PROBE_TIMEOUT_S = 1.5
_LOCAL_PROXY_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})

_state_lock = threading.Lock()
_recheck_lock = threading.Lock()
_advisory_rev = 0
_cached_snapshot: dict[str, Any] | None = None
_cached_at_mono: float = 0.0


def reset_proxy_advisory_cache() -> None:
    """Test helper: clear cached advisory snapshot and reset revision counter."""
    global _advisory_rev, _cached_snapshot, _cached_at_mono
    with _state_lock:
        _advisory_rev = 0
        _cached_snapshot = None
        _cached_at_mono = 0.0


def _is_proxy_gateway_candidate(url: str | None, endpoint_type: str | None) -> bool:
    """Return True if a profile URL points at a local/custom Anthropic-style proxy."""
    if not url or not isinstance(url, str):
        return False
    raw = url.strip()
    if not raw:
        return False
    try:
        parsed = urllib.parse.urlsplit(raw if "://" in raw else f"http://{raw}")
    except ValueError:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if host in _LOCAL_PROXY_HOSTS:
        return True
    # Custom gateways explicitly configured as custom endpoint_type on private/proxy paths
    if (endpoint_type or "").strip().lower() == "custom" and parsed.port is not None:
        return True
    return False


def _probe_proxy_endpoint(url: str) -> str:
    """Non-destructive read-only probe checking `/v1/messages/` path readiness.

    Returns ``"migrated_ok" | "legacy_path" | "unreachable"``.
    Never sends real API keys and never invokes upstream model completions.
    """
    base = url.strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = f"http://{base}"
    if base.endswith("/v1/messages"):
        target = base + "/"
    elif base.endswith("/v1"):
        target = base + "/messages/"
    else:
        target = base + "/v1/messages/"

    req = urllib.request.Request(target, method="OPTIONS")
    try:
        with urllib.request.urlopen(req, timeout=_PROBE_TIMEOUT_S) as resp:
            code = getattr(resp, "status", 200)
            return "legacy_path" if code == 404 else "migrated_ok"
    except urllib.error.HTTPError as exc:
        # 404 on `/v1/messages/` confirms trailing-slash route is not yet handled.
        # 401/403/405/400/200 indicate the route itself exists.
        if exc.code == 404:
            return "legacy_path"
        return "migrated_ok"
    except Exception:
        return "unreachable"


def _collect_bound_roles_by_profile() -> dict[str, list[str]]:
    """Map profile_id -> sorted list of bound roles / harness slots."""
    from frago.init.profile_manager import get_role_bindings, load_profiles

    roles_map: dict[str, set[str]] = {}
    try:
        for entry in get_role_bindings():
            pid = entry.get("profile_id")
            role = entry.get("role")
            if isinstance(pid, str) and pid and isinstance(role, str) and role:
                roles_map.setdefault(pid, set()).add(role)
    except Exception:
        pass

    try:
        store = load_profiles()
        for agent_type, hb in (getattr(store, "harness_bindings", None) or {}).items():
            for slot_name, pid in (
                (f"{agent_type}:main", getattr(hb, "main_profile_id", None)),
                (f"{agent_type}:worker", getattr(hb, "worker_profile_id", None)),
            ):
                if isinstance(pid, str) and pid:
                    roles_map.setdefault(pid, set()).add(slot_name)
    except Exception:
        pass

    return {pid: sorted(roles) for pid, roles in roles_map.items()}


def _discover_affected_connections(
    *,
    run_probe: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Inspect configured profiles and return ``(affected_connections, probe_degraded)``."""
    from frago.init.profile_manager import KIND_ENDPOINT, load_profiles

    try:
        store = load_profiles()
    except Exception:
        logger.debug("proxy_advisory: failed to load profiles", exc_info=True)
        return [], True

    roles_by_profile = _collect_bound_roles_by_profile()
    affected: list[dict[str, Any]] = []
    probe_degraded = False

    for profile in getattr(store, "profiles", []) or []:
        if getattr(profile, "kind", KIND_ENDPOINT) != KIND_ENDPOINT:
            continue
        url = getattr(profile, "url", None)
        endpoint_type = getattr(profile, "endpoint_type", None)
        if not _is_proxy_gateway_candidate(url, endpoint_type):
            continue

        if run_probe and isinstance(url, str) and url.strip():
            check_status = _probe_proxy_endpoint(url)
            if check_status == "unreachable":
                probe_degraded = True
        else:
            check_status = "legacy_path"

        affected.append(
            {
                "profile_id": str(profile.id),
                "profile_name": str(profile.name or profile.id),
                "host_masked": mask_endpoint_host(url),
                "bound_roles": roles_by_profile.get(str(profile.id), []),
                "check_status": check_status,
            }
        )

    return affected, probe_degraded


def get_proxy_advisory(
    *,
    today: date | None = None,
    cutoff_date: str = PROXY_PATH_CUTOFF_DATE,
    force_refresh: bool = False,
    run_probe: bool = False,
) -> dict[str, Any]:
    """Return cached or freshly projected ``ProxyPathAdvisoryProjection``."""
    global _advisory_rev, _cached_snapshot, _cached_at_mono

    now_mono = time.monotonic()
    with _state_lock:
        if (
            not force_refresh
            and today is None
            and cutoff_date == PROXY_PATH_CUTOFF_DATE
            and _cached_snapshot is not None
            and (now_mono - _cached_at_mono) < _CACHE_TTL_S
        ):
            return dict(_cached_snapshot)

    affected, probe_degraded = _discover_affected_connections(run_probe=run_probe)
    checked_at = datetime.now().astimezone().isoformat(timespec="seconds")

    with _state_lock:
        if force_refresh or _advisory_rev == 0:
            _advisory_rev += 1
        rev = _advisory_rev
        snapshot = project_proxy_path_advisory(
            server_boot_id=get_server_boot_id(),
            advisory_rev=rev,
            checked_at=checked_at,
            today=today,
            cutoff_date=cutoff_date,
            affected_connections=affected,
            probe_degraded=probe_degraded,
        )
        if today is None and cutoff_date == PROXY_PATH_CUTOFF_DATE:
            _cached_snapshot = dict(snapshot)
            _cached_at_mono = time.monotonic()
        return snapshot


def recheck_proxy_advisory(
    *,
    today: date | None = None,
    cutoff_date: str = PROXY_PATH_CUTOFF_DATE,
) -> dict[str, Any]:
    """Single-flight recheck: runs non-destructive endpoint probe and advances `advisory_rev`."""
    with _recheck_lock:
        return get_proxy_advisory(
            today=today,
            cutoff_date=cutoff_date,
            force_refresh=True,
            run_probe=True,
        )
