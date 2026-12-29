"""Proxy path compatibility advisory service (PM-RELEASE-20261229-TOP2-SECURITY-GATE-1).

Implements Contract 3 (`ProxyPathAdvisoryProjection`):
- Evaluates configured custom/local proxy connections against the 2027-01-05
  `/v1/messages/` + no `x-api-key` custom gateway change.
- Dynamically computes `days_remaining` from `cutoff_date = "2027-01-05"` (zero hardcoded days).
- Maintains a 5-minute TTL cache and single-flight recheck lock with monotonic `advisory_rev`.
- Fresh zero-config users (no affected custom proxy connections) get `status="ok"`, `severity="none"`.
"""

from __future__ import annotations

import json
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
_PROBE_STEP_A_TIMEOUT_S = 2.0
_PROBE_STEP_B_TIMEOUT_S = 1.5
_PROBE_HEALTH_TIMEOUT_S = 1.0
_PROBE_EMPTY_BODY = b"{}"
_PROBE_DEFAULT_TOKEN = "probe"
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


def _build_probe_urls(url: str) -> tuple[str, str, str]:
    """Derive ``(step_a_url, step_b_url, shallow_health_url)`` from a configured base URL."""
    raw = url.strip().rstrip("/")
    if not raw.startswith(("http://", "https://")):
        raw = f"http://{raw}"
    parsed = urllib.parse.urlsplit(raw)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    if path.endswith("/v1/messages"):
        messages_prefix = f"{origin}{path}"
    elif path.endswith("/v1"):
        messages_prefix = f"{origin}{path}/messages"
    else:
        messages_prefix = f"{origin}{path}/v1/messages"
    return (
        f"{messages_prefix}/",
        f"{messages_prefix}/_compat_probe",
        f"{origin}/health?shallow=1",
    )


def _resolve_probe_token(api_key: str | None) -> str:
    if isinstance(api_key, str):
        cleaned = api_key.strip()
        if cleaned and cleaned.lower() != "empty":
            return cleaned
    return _PROBE_DEFAULT_TOKEN


def _send_probe_request(
    req: urllib.request.Request,
    timeout_s: float,
) -> tuple[int, bytes] | None:
    """Execute a read-only probe request, bypassing ambient HTTP proxies for loopback hosts.

    Returns ``(status_code, body_bytes)`` for any HTTP response (including 4xx/5xx),
    or ``None`` on connection failure / DNS error / timeout.
    """
    parsed = urllib.parse.urlsplit(req.full_url)
    host = (parsed.hostname or "").strip().lower()
    try:
        if host in _LOCAL_PROXY_HOSTS:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            resp_ctx = opener.open(req, timeout=timeout_s)
        else:
            resp_ctx = urllib.request.urlopen(req, timeout=timeout_s)
        with resp_ctx as resp:
            code = int(getattr(resp, "status", 200))
            body = resp.read(16384)
            return code, body
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(4096)
        except Exception:
            body = b""
        return int(exc.code), body
    except Exception:
        return None


def _capabilities_confirm_2027_compat(
    payload: Any,
    cutoff_date: str = PROXY_PATH_CUTOFF_DATE,
) -> bool:
    """Validate auxiliary ``GET /health?shallow=1`` JSON capabilities against 2027-01-05 contract."""
    if not isinstance(payload, dict):
        return False
    caps = payload.get("capabilities")
    if not isinstance(caps, dict):
        return False
    compat_date_raw = caps.get("compatDate")
    if not isinstance(compat_date_raw, str):
        return False
    try:
        compat_day = date.fromisoformat(compat_date_raw.strip())
        cutoff_day = date.fromisoformat(cutoff_date)
    except ValueError:
        return False
    if compat_day < cutoff_day:
        return False
    if caps.get("messagesSubpathPrefix") is not True:
        return False
    if caps.get("bearerAuthWithoutXApiKey") is not True:
        return False
    if caps.get("messagesTrailingSlash") is False:
        return False
    return True


def _probe_shallow_health(
    health_url: str,
    *,
    cutoff_date: str = PROXY_PATH_CUTOFF_DATE,
) -> bool:
    """Auxiliary zero-upstream capability probe via ``GET /health?shallow=1``."""
    req = urllib.request.Request(
        health_url,
        method="GET",
        headers={"Accept": "application/json"},
    )
    res = _send_probe_request(req, _PROBE_HEALTH_TIMEOUT_S)
    if res is None:
        return False
    code, body = res
    if code != 200 or not body:
        return False
    try:
        payload = json.loads(body.decode("utf-8", errors="replace"))
    except (ValueError, UnicodeDecodeError):
        return False
    return _capabilities_confirm_2027_compat(payload, cutoff_date=cutoff_date)


def _probe_proxy_endpoint(url: str, *, api_key: str | None = None) -> str:
    """Two-layer zero-upstream read-only probe aligned with report-risk-top2-proxy.md §1.5.

    Returns ``"migrated_ok" | "legacy_path" | "unreachable"``.
    - Step A: ``POST /v1/messages/`` with ``Authorization: bearer <probe>`` (lowercase bearer,
      NO ``x-api-key``) and empty body ``{}`` (timeout 2.0s).
    - Step B: ``POST /v1/messages/_compat_probe`` with ``Authorization: Bearer <probe>``
      (NO ``x-api-key``) and empty body ``{}`` (timeout 1.5s).
    - Auxiliary probe: ``GET /health?shallow=1`` (timeout 1.0s) confirms ``migrated_ok`` ONLY
      when ``compatDate >= 2027-01-05`` AND ``messagesSubpathPrefix=true`` AND
      ``bearerAuthWithoutXApiKey=true``.
    - NEVER classifies HTTP 401 or HTTP 405 as ``migrated_ok``.
    """
    step_a_url, step_b_url, health_url = _build_probe_urls(url)
    token = _resolve_probe_token(api_key)

    # Step A: trailing-slash + lowercase Bearer without x-api-key
    req_a = urllib.request.Request(
        step_a_url,
        data=_PROBE_EMPTY_BODY,
        method="POST",
        headers={
            "Authorization": f"bearer {token}",
            "Content-Type": "application/json",
        },
    )
    res_a = _send_probe_request(req_a, _PROBE_STEP_A_TIMEOUT_S)
    if res_a is None:
        return "unreachable"
    code_a, _body_a = res_a
    if code_a >= 500:
        return "unreachable"
    if code_a == 401:
        # 401 may indicate a legacy proxy rejecting lowercase/bearer auth OR an upgraded proxy
        # enforcing an API_KEY different from the probe token. NEVER classify 401 as migrated_ok
        # unless shallow /health capabilities explicitly confirm 2027-01-05 readiness.
        return "migrated_ok" if _probe_shallow_health(health_url) else "legacy_path"
    if code_a != 400:
        # 404, 405, 403, or unexpected 2xx/3xx -> NEVER migrated_ok.
        return "legacy_path"

    # Step B: /v1/messages/* subpath prefix readiness + Bearer without x-api-key
    req_b = urllib.request.Request(
        step_b_url,
        data=_PROBE_EMPTY_BODY,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    res_b = _send_probe_request(req_b, _PROBE_STEP_B_TIMEOUT_S)
    if res_b is None:
        return "unreachable"
    code_b, _body_b = res_b
    if code_b >= 500:
        return "unreachable"
    if code_b == 400:
        return "migrated_ok"
    if code_b == 401:
        return "migrated_ok" if _probe_shallow_health(health_url) else "legacy_path"
    # Includes active legacy d956074 (404 on /v1/messages/_compat_probe) and 405/403/unexpected.
    return "legacy_path"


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
            check_status = _probe_proxy_endpoint(
                url,
                api_key=getattr(profile, "api_key", None),
            )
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
