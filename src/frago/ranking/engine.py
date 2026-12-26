"""Daily model capability & efficiency-ratio ranking engine, scheduler registration,
and read-only query helpers.
"""

from __future__ import annotations

import asyncio
import logging
import math
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from frago.init.profile_manager import (
    KIND_ENDPOINT,
    KIND_WORKBUDDY,
    OFFICIAL_ID,
    APIProfile,
    ProfileStore,
    load_profiles,
    profile_channel,
)
from frago.init.profile_targets import (
    DISPLAY_NAMES,
    active_harness_targets,
    can_apply_to,
)
from frago.init.subscription_probe import (
    probe_all_harnesses,
    sanitize_diagnostic_note,
)
from frago.ontology.contracts import ontological_action
from frago.ontology.projectors import (
    QUOTA_EXHAUSTED_THRESHOLD_PCT,
    derive_harness_quota_status,
    derive_model_routing_mode,
    select_agy_authoritative_quota_group,
)
from frago.ontology.runtime import (
    DISABLED_AGENT_KERNELS,
    ROLE_MAIN,
    build_refresh_model_ranking_snapshot_contract,
    is_kernel_disabled,
)
from frago.ranking.benchmarks import (
    load_benchmark_table,
    resolve_model_benchmark,
)
from frago.ranking.store import (
    SCHEMA_VERSION,
    benchmarks_cache_path,
    is_snapshot_stale,
    load_latest_snapshot,
    load_quota_signals,
    load_refresh_status,
    mask_api_key,
    next_revisions,
    save_refresh_status,
    save_snapshot,
    try_acquire_refresh_lock,
)

logger = logging.getLogger(__name__)

MODEL_RANKING_SCHEDULE_ID = "sys-daily-model-ranking"
MODEL_RANKING_SCHEDULE_NAME = "系统每日模型能力排名与订阅探测"
MODEL_RANKING_CRON = "30 5 * * *"
MODEL_RANKING_COMMAND = "frago model-ranking refresh --scheduled"

_ASR_MODEL_KEYWORDS = ("whisper", "asr", "speech-to-text", "stt", "transcribe")
_DEFAULT_PROBE_MAX_TOKENS = 32
ENDPOINT_PROBE_TOTAL_BUDGET_S = 45.0
_AGY_LOW_QUOTA_THRESHOLD_PCT = 20
_AGY_LOW_QUOTA_PENALTY = 0.65


class RefreshAlreadyRunningError(RuntimeError):
    """Raised when another model-ranking refresh holds `refresh.lock`."""


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat()


def compute_next_scheduled_at(
    cron_expr: str = MODEL_RANKING_CRON,
    *,
    now: datetime | None = None,
) -> str:
    """Compute next scheduled run timestamp for daily 05:30 cron."""
    ref = now if now is not None else datetime.now().astimezone()
    try:
        from croniter import croniter  # type: ignore[import-untyped]

        it = croniter(cron_expr, ref)
        nxt = it.get_next(datetime)
        if nxt.tzinfo is None and ref.tzinfo is not None:
            nxt = nxt.replace(tzinfo=ref.tzinfo)
        return nxt.isoformat(timespec="seconds")
    except Exception:
        # Deterministic fallback for default "30 5 * * *"
        parts = cron_expr.split()
        minute = int(parts[0]) if len(parts) >= 2 and parts[0].isdigit() else 30
        hour = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 5
        candidate = ref.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= ref:
            candidate += timedelta(days=1)
        return candidate.isoformat(timespec="seconds")


def ensure_model_ranking_schedule(
    *,
    add_schedule: Callable[..., dict[str, Any]] | None = None,
    list_schedules: Callable[[], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Idempotently register the daily 05:30 zero-token command schedule via SchedulerService."""
    if list_schedules is not None:
        for existing in list_schedules():
            if (
                existing.get("id") == MODEL_RANKING_SCHEDULE_ID
                or existing.get("name") == MODEL_RANKING_SCHEDULE_NAME
                or str(existing.get("command") or "").strip() == MODEL_RANKING_COMMAND
            ):
                return {
                    "schedule_id": existing.get("id") or MODEL_RANKING_SCHEDULE_ID,
                    "created": False,
                    "name": existing.get("name") or MODEL_RANKING_SCHEDULE_NAME,
                    "cron": existing.get("cron") or MODEL_RANKING_CRON,
                }

    if add_schedule is None:
        return {
            "schedule_id": MODEL_RANKING_SCHEDULE_ID,
            "created": False,
            "name": MODEL_RANKING_SCHEDULE_NAME,
            "cron": MODEL_RANKING_CRON,
            "reason": "scheduler_not_wired",
        }

    created = add_schedule(
        name=MODEL_RANKING_SCHEDULE_NAME,
        cron=MODEL_RANKING_CRON,
        command=MODEL_RANKING_COMMAND,
        cwd=str(benchmarks_cache_path().parent),
        notify={"on": "never", "to": None, "context": {}},
    )
    return {
        "schedule_id": created.get("id") or MODEL_RANKING_SCHEDULE_ID,
        "created": True,
        "name": MODEL_RANKING_SCHEDULE_NAME,
        "cron": MODEL_RANKING_CRON,
    }


def _score_ttft(ttft_ms: float | int | None) -> float:
    if ttft_ms is None or ttft_ms <= 0:
        return 60.0
    ms = float(ttft_ms)
    if ms <= 500.0:
        return 100.0
    if ms >= 8000.0:
        return 10.0
    # Logarithmic decay from 100 at 500ms to 10 at 8000ms
    ratio = math.log(ms / 500.0) / math.log(8000.0 / 500.0)
    return max(10.0, min(100.0, 100.0 - 90.0 * ratio))


def _score_tps(tps: float | None) -> float:
    if tps is None or tps <= 0:
        return 60.0
    v = float(tps)
    if v >= 120.0:
        return 100.0
    if v <= 10.0:
        return 15.0
    return max(15.0, min(100.0, 15.0 + 85.0 * (v - 10.0) / 110.0))


def compute_speed_score(ttft_ms: float | int | None, tps: float | None) -> float:
    return round(
        max(0.0, min(100.0, 0.45 * _score_ttft(ttft_ms) + 0.55 * _score_tps(tps))), 1
    )


def compute_cost_score(
    cost_tier: str,
    *,
    quota_remaining_pct: int | None = None,
) -> float:
    """Compute cost efficiency score enforcing subscription-first hierarchy.

    Paid official subscription (abundant) scores strictly highest (100.0), above
    free channels (86.0) and low-cost APIs (84.0), so free/API channels never
    displace an abundant subscription in normal mode. When subscription quota
    drops below threshold, its cost score drops so hybrid overflow kicks in.
    """
    if cost_tier == "subscription":
        base = 100.0
        if quota_remaining_pct is not None:
            pct = int(quota_remaining_pct)
            if pct <= QUOTA_EXHAUSTED_THRESHOLD_PCT:
                return 20.0
            if pct < _AGY_LOW_QUOTA_THRESHOLD_PCT:
                return round(base * 0.55, 1)
        return base
    if cost_tier == "free":
        return 86.0
    if cost_tier == "low_cost_api":
        return 84.0
    if cost_tier == "premium_api":
        return 60.0
    return 75.0


def compute_efficiency_metrics(
    *,
    capability_score: float,
    speed_score: float,
    cost_score: float,
    ttft_ms: float | int | None,
    tps: float | None,
    health_status: str,
) -> tuple[float, float]:
    """Return ``(efficiency_score, cap_speed_ratio)``."""
    health_factor = {
        "verified": 1.0,
        "estimated": 1.0,
        "degraded": 0.5,
        "unreachable": 0.0,
    }.get(health_status, 0.0)

    eff = round(
        (0.50 * capability_score + 0.35 * speed_score + 0.15 * cost_score) * health_factor,
        1,
    )
    ttft_s = (float(ttft_ms) / 1000.0) if (ttft_ms and ttft_ms > 0) else 0.8
    eff_tps = float(tps) if (tps and tps > 0) else 60.0
    turn_s = max(ttft_s + 200.0 / max(eff_tps, 1.0), 0.5)
    cap_speed_ratio = round((capability_score / turn_s) * health_factor, 1)
    return eff, cap_speed_ratio


def _is_asr_profile(profile: APIProfile, store: ProfileStore) -> bool:
    if store.asr_profile_id and profile.id == store.asr_profile_id:
        return True
    name_low = (profile.name or "").lower()
    model_low = (profile.default_model or "").lower()
    if any(kw in model_low for kw in _ASR_MODEL_KEYWORDS):
        return True
    return bool(
        ("asr" in name_low or "whisper" in name_low or "语音转写" in name_low)
        and (not model_low or any(kw in model_low for kw in _ASR_MODEL_KEYWORDS))
    )


def _safe_endpoint_host(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}"
    except Exception:
        pass
    return None


def _compatible_harnesses_for_profile(profile: APIProfile) -> list[str]:
    compat: list[str] = []
    for h in active_harness_targets():
        try:
            if can_apply_to(profile, h):
                compat.append(h)
        except Exception:
            continue
    return compat


def _primary_harness_for_profile(compatible: Sequence[str]) -> str:
    for pref in ("coreagent", "codex", "opencode", "agy"):
        if pref in compatible and not is_kernel_disabled(pref):
            return pref
    for h in compatible:
        if not is_kernel_disabled(h):
            return h
    return "coreagent"


def _match_agy_quota_info(
    model_id: str,  # noqa: ARG001 - agy authoritative quota is always Gemini Models weekly
    quota_groups: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Return authoritative `agy` quota info strictly from ``Gemini Models`` weekly remaining pct.

    Hard rule: ``agy`` quota MUST read ``Gemini Models`` ``weekly_remaining_pct`` only.
    Never take ``min(...)`` across the 4 buckets (``Gemini Models`` vs ``Claude and GPT models``,
    or ``weekly_remaining_pct`` vs ``short_window_remaining_pct``).
    """
    empty: dict[str, Any] = {
        "group_name": None,
        "weekly_remaining_pct": None,
        "short_window_remaining_pct": None,
        "effective_remaining_pct": None,
        "reset_at": None,
    }
    if not quota_groups:
        return empty

    gemini_grp = select_agy_authoritative_quota_group(quota_groups)
    if not isinstance(gemini_grp, Mapping):
        return empty

    wp = gemini_grp.get("weekly_remaining_pct")
    wp_i = int(wp) if wp is not None else None
    reset_at = gemini_grp.get("weekly_reset_at") or gemini_grp.get("reset_at")
    return {
        "group_name": gemini_grp.get("group_name"),
        "weekly_remaining_pct": wp_i,
        "short_window_remaining_pct": None,
        "effective_remaining_pct": wp_i,
        "reset_at": str(reset_at) if reset_at else None,
    }


def _match_agy_quota_pct(
    model_id: str,
    quota_groups: Sequence[Mapping[str, Any]],
) -> int | None:
    """Return authoritative `agy` remaining percentage (``Gemini Models`` weekly only)."""
    return _match_agy_quota_info(model_id, quota_groups).get("effective_remaining_pct")


def _extract_profile_models(profile: APIProfile) -> list[tuple[str, str]]:
    """Return deduplicated list of ``(protocol, model_id)`` pairs for an endpoint profile."""
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(proto: str, model_id: str | None) -> None:
        m = (model_id or "").strip()
        if not m:
            return
        key = (proto, m)
        if key not in seen:
            seen.add(key)
            pairs.append(key)

    anth = profile_channel(profile, "anthropic")
    if anth is not None and anth.url:
        _add("anthropic", profile.default_model)
        _add("anthropic", profile.sonnet_model)
        _add("anthropic", profile.haiku_model)
    for ch in profile.channels or ():
        if not ch.url and not profile.url:
            continue
        if ch.models:
            for cm in ch.models:
                _add(ch.protocol, cm)
        elif profile.default_model:
            _add(ch.protocol, profile.default_model)
    if not pairs and profile.default_model:
        _add(profile.wire or "anthropic", profile.default_model)
    return pairs


def _build_clone_cli_example(item: Mapping[str, Any]) -> str:
    harness = str(item.get("primary_harness") or "coreagent")
    profile_id = str(item.get("profile_id") or OFFICIAL_ID)
    model_id = str(item.get("model_id") or "")
    return (
        f'frago employee clone --label "<task>" '
        f"--harness {harness} --profile {profile_id} --model {model_id} "
        f"--prompt-file <task.md>"
    )


def _assign_scene_ranks_and_recommendations(
    items: list[dict[str, Any]],
) -> dict[str, str | None]:
    """Compute `rank`, `scene_ranks`, `recommended_tiers`, and top recommendations."""
    if not items:
        return {
            "best_efficiency": None,
            "fastest_lookup": None,
            "strongest_reasoning": None,
            "long_context": None,
        }

    def _health_ord(it: Mapping[str, Any]) -> int:
        return 0 if it.get("health_status") != "unreachable" else 1

    def _eff_key(it: Mapping[str, Any]) -> tuple[Any, ...]:
        return (
            _health_ord(it),
            -float(it.get("efficiency_score") or 0.0),
            -float(it.get("capability_score") or 0.0),
            str(it.get("candidate_key") or ""),
        )

    def _fast_score(it: Mapping[str, Any]) -> float:
        if it.get("health_status") == "unreachable":
            return -1.0
        cap = float(it.get("capability_score") or 0.0)
        spd = float(it.get("speed_score") or 0.0)
        cst = float(it.get("cost_score") or 0.0)
        hf = 0.5 if it.get("health_status") == "degraded" else 1.0
        # Penalize candidates below capability 65 so weak models don't win fastest_lookup
        cap_gate = 1.0 if cap >= 65.0 else 0.4
        return (0.25 * cap + 0.55 * spd + 0.20 * cst) * hf * cap_gate

    def _reasoning_score(it: Mapping[str, Any]) -> float:
        if it.get("health_status") == "unreachable":
            return -1.0
        cap = float(it.get("capability_score") or 0.0)
        spd = float(it.get("speed_score") or 0.0)
        cst = float(it.get("cost_score") or 0.0)
        hf = 0.5 if it.get("health_status") == "degraded" else 1.0
        return (0.75 * cap + 0.15 * spd + 0.10 * cst) * hf

    def _long_ctx_key(it: Mapping[str, Any]) -> tuple[Any, ...]:
        ctx = int(it.get("context_window") or 0)
        meets_200k = 0 if ctx >= 200_000 else 1
        return (
            _health_ord(it),
            meets_200k,
            -float(it.get("efficiency_score") or 0.0),
            -ctx,
            str(it.get("candidate_key") or ""),
        )

    eff_sorted = sorted(items, key=_eff_key)
    fast_sorted = sorted(
        items, key=lambda x: (_health_ord(x), -_fast_score(x), str(x.get("candidate_key") or ""))
    )
    reason_sorted = sorted(
        items,
        key=lambda x: (_health_ord(x), -_reasoning_score(x), str(x.get("candidate_key") or "")),
    )
    long_sorted = sorted(items, key=_long_ctx_key)

    eff_rank_map = {it["candidate_key"]: idx + 1 for idx, it in enumerate(eff_sorted)}
    fast_rank_map = {it["candidate_key"]: idx + 1 for idx, it in enumerate(fast_sorted)}
    reason_rank_map = {it["candidate_key"]: idx + 1 for idx, it in enumerate(reason_sorted)}
    long_rank_map = {it["candidate_key"]: idx + 1 for idx, it in enumerate(long_sorted)}

    # Sort items in-place by efficiency rank
    items.sort(key=lambda it: eff_rank_map[it["candidate_key"]])

    for it in items:
        ck = it["candidate_key"]
        er = eff_rank_map[ck]
        fr = fast_rank_map[ck]
        rr = reason_rank_map[ck]
        lr = long_rank_map[ck]
        it["rank"] = er
        it["scene_ranks"] = {
            "efficiency": er,
            "fast": fr,
            "reasoning": rr,
            "long_context": lr,
        }
        tiers: list[str] = []
        if it.get("health_status") != "unreachable":
            if fr <= 3 and float(it.get("speed_score") or 0.0) >= 70.0:
                tiers.append("T1")
            if er <= 5:
                tiers.append("T2")
            if rr <= 3 and float(it.get("capability_score") or 0.0) >= 85.0:
                tiers.append("T3")
            if int(it.get("context_window") or 0) >= 200_000 and lr <= 5:
                tiers.append("T4")
            if not tiers:
                tiers.append("T2")
        it["recommended_tiers"] = tiers
        it["clone_cli_example"] = _build_clone_cli_example(it)

    def _first_healthy(seq: Sequence[Mapping[str, Any]]) -> str | None:
        for entry in seq:
            if entry.get("health_status") != "unreachable":
                return str(entry["candidate_key"])
        return None

    return {
        "best_efficiency": _first_healthy(eff_sorted),
        "fastest_lookup": _first_healthy(fast_sorted),
        "strongest_reasoning": _first_healthy(reason_sorted),
        "long_context": _first_healthy(long_sorted),
    }


async def _probe_profile_candidates(
    targets: Sequence[tuple[APIProfile, str, str]],
    *,
    max_tokens: int,
    endpoint_prober: Callable[..., Any] | None = None,
    total_timeout_s: float = ENDPOINT_PROBE_TOTAL_BUDGET_S,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Concurrently run lightweight streaming probes on endpoint profiles with per-target isolation
    and an outer total wall-clock budget cap (default 45s).

    Any target still unfinished when ``total_timeout_s`` elapses is cancelled cleanly and recorded
    as ``unreachable`` without losing already-completed probe results or failing the full refresh.
    """
    if not targets:
        return {}
    if endpoint_prober is None:
        from frago.server.services.profile_test_service import (
            probe_endpoint_streaming_latency,
        )

        prober = probe_endpoint_streaming_latency
    else:
        prober = endpoint_prober

    sem = asyncio.Semaphore(6)
    results: dict[tuple[str, str], dict[str, Any]] = {}

    async def _one(prof: APIProfile, proto: str, model_id: str) -> None:
        async with sem:
            ch = profile_channel(prof, proto)
            target_url = (ch.url if ch is not None and ch.url else prof.url)
            try:
                res = await prober(
                    endpoint_type=prof.endpoint_type,
                    api_key=prof.api_key,
                    url=target_url,
                    default_model=model_id,
                    max_tokens=max_tokens,
                )
            except Exception as exc:
                res = {
                    "health_status": "unreachable",
                    "ttft_ms": None,
                    "tps": None,
                    "error_code": "network_error",
                    "error_message": str(exc)[:180],
                }
            results[(prof.id, model_id)] = res

    tasks = [asyncio.create_task(_one(p, pr, m)) for p, pr, m in targets]
    budget = max(0.01, float(total_timeout_s))
    try:
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=budget)
    except TimeoutError:
        logger.warning(
            "Model ranking endpoint probes exceeded %.1fs total wall-clock budget; "
            "marking unfinished targets unreachable",
            budget,
        )
        pending = [t for t in tasks if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    for prof, _proto, model_id in targets:
        key = (prof.id, model_id)
        if key not in results:
            results[key] = {
                "health_status": "unreachable",
                "ttft_ms": None,
                "tps": None,
                "error_code": "probe_budget_exceeded",
                "error_message": f"Endpoint probe exceeded total wall-clock budget ({budget:.0f}s)",
            }
    return results


def _run_async_coro(coro: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # If already inside an event loop, run in a dedicated worker thread
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _assemble_candidates(
    *,
    store: ProfileStore,
    subscriptions: Sequence[Mapping[str, Any]],
    benchmark_table: dict[str, dict[str, Any]],
    probe_results: Mapping[tuple[str, str], Mapping[str, Any]],
    include_endpoint_probe: bool,
    probed_at: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Assemble ``(items, unavailable_items)`` strictly enforcing availability invariants."""
    items: list[dict[str, Any]] = []
    unavailable_items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    # 1. Process API Profiles
    for prof in store.profiles:
        masked_key = mask_api_key(prof.api_key)
        host_summary = _safe_endpoint_host(prof.url)

        if prof.kind == KIND_WORKBUDDY:
            unavailable_items.append(
                {
                    "candidate_key": f"profile:{prof.id}:{prof.default_model or 'retired'}",
                    "display_name": prof.name,
                    "model_id": prof.default_model or "",
                    "source_kind": "profile_api",
                    "source_label": "已退役连接",
                    "profile_id": prof.id,
                    "profile_name": prof.name,
                    "api_key_masked": masked_key,
                    "unavailable_reason_code": "retired",
                    "diagnostic_note": "WorkBuddy 连接方式已退役，不参与可用模型排名",
                }
            )
            continue

        if prof.kind != KIND_ENDPOINT:
            continue

        if _is_asr_profile(prof, store):
            unavailable_items.append(
                {
                    "candidate_key": f"profile:{prof.id}:{prof.default_model or 'asr'}",
                    "display_name": prof.name,
                    "model_id": prof.default_model or "",
                    "source_kind": "profile_api",
                    "source_label": "非对话专用通道 (ASR)",
                    "profile_id": prof.id,
                    "profile_name": prof.name,
                    "api_key_masked": masked_key,
                    "unavailable_reason_code": "asr_excluded",
                    "diagnostic_note": "语音转写 (ASR) 非对话通道，不计入通用对话模型排名",
                }
            )
            continue

        if not (prof.api_key or "").strip():
            unavailable_items.append(
                {
                    "candidate_key": f"profile:{prof.id}:{prof.default_model or 'no-key'}",
                    "display_name": prof.name,
                    "model_id": prof.default_model or "",
                    "source_kind": "profile_api",
                    "source_label": "API Profile",
                    "profile_id": prof.id,
                    "profile_name": prof.name,
                    "api_key_masked": None,
                    "unavailable_reason_code": "no_key",
                    "diagnostic_note": "该 Profile 缺少 API 密钥，不纳入可用主榜",
                }
            )
            continue

        compat_harnesses = _compatible_harnesses_for_profile(prof)
        primary_h = _primary_harness_for_profile(compat_harnesses)

        for proto, model_id in _extract_profile_models(prof):
            ck = f"profile:{prof.id}:{model_id}"
            if ck in seen_keys:
                continue
            seen_keys.add(ck)

            bm = resolve_model_benchmark(
                model_id,
                source_kind="profile_api",
                context_window_override=prof.context_window,
                agy_context_window=prof.agy_context_window,
                benchmark_table=benchmark_table,
            )

            probe_res = probe_results.get((prof.id, model_id))
            if include_endpoint_probe and probe_res is not None:
                health_status = str(probe_res.get("health_status") or "unreachable")
                ttft_ms = probe_res.get("ttft_ms")
                tps = probe_res.get("tps")
                latency_source = "live_probe"
                error_code = probe_res.get("error_code")
                error_msg = sanitize_diagnostic_note(probe_res.get("error_message"))
            else:
                health_status = "estimated" if bm["capability_source"] == "estimated" else "verified"
                ttft_ms = bm["prior_ttft_ms"]
                tps = bm["prior_tps"]
                latency_source = "prior"
                error_code = None
                error_msg = None

            speed_score = compute_speed_score(ttft_ms, tps)
            cost_score = compute_cost_score(bm["cost_tier"])
            eff_score, cap_speed_ratio = compute_efficiency_metrics(
                capability_score=bm["capability_score"],
                speed_score=speed_score,
                cost_score=cost_score,
                ttft_ms=ttft_ms,
                tps=tps,
                health_status=health_status,
            )

            items.append(
                {
                    "candidate_key": ck,
                    "rank": 0,
                    "scene_ranks": {},
                    "display_name": f"{prof.name} · {model_id}",
                    "model_id": model_id,
                    "model_family": bm["model_family"],
                    "source_kind": "profile_api",
                    "source_label": f"API Profile · {prof.name}",
                    "profile_id": prof.id,
                    "profile_name": prof.name,
                    "api_key_masked": masked_key,
                    "endpoint_host": host_summary,
                    "compatible_harnesses": compat_harnesses,
                    "primary_harness": primary_h,
                    "protocol": proto,
                    "health_status": health_status,
                    "supports_vision": bm["supports_vision"],
                    "capability_score": bm["capability_score"],
                    "capability_source": bm["capability_source"],
                    "capability_breakdown": bm["capability_breakdown"],
                    "speed_score": speed_score,
                    "ttft_ms": ttft_ms,
                    "tps": tps,
                    "latency_source": latency_source,
                    "cost_tier": bm["cost_tier"],
                    "cost_score": cost_score,
                    "quota_remaining_pct": None,
                    "efficiency_score": eff_score,
                    "cap_speed_ratio": cap_speed_ratio,
                    "context_window": bm["context_window"],
                    "recommended_tiers": [],
                    "error_code": error_code,
                    "error_message": error_msg,
                    "probed_at": probed_at,
                }
            )

    # 2. Process Harness official subscriptions (STRICT IRON RULE: only subscribed enters active items[])
    for sub in subscriptions:
        agent_type = str(sub.get("agent_type") or "").strip().lower()
        sub_status = str(sub.get("subscription_status") or "").strip().lower()
        display_h = str(sub.get("display_name") or DISPLAY_NAMES.get(agent_type, agent_type))
        quota_groups = sub.get("quota_groups") or []

        if sub_status == "subscribed" and sub.get("has_official_subscription") is True:
            proto = "gemini" if agent_type == "agy" else ("responses" if agent_type == "codex" else "anthropic")
            for m_entry in sub.get("official_models") or ():
                if isinstance(m_entry, Mapping):
                    mid = str(m_entry.get("id") or "").strip()
                    mlabel = str(m_entry.get("label") or mid).strip()
                else:
                    mid = str(m_entry).strip()
                    mlabel = mid
                if not mid:
                    continue
                ck = f"official:{agent_type}:{mid}"
                if ck in seen_keys:
                    continue
                seen_keys.add(ck)

                bm = resolve_model_benchmark(
                    mid,
                    source_kind="official_subscription",
                    benchmark_table=benchmark_table,
                )
                quota_info = (
                    _match_agy_quota_info(mid, quota_groups)
                    if agent_type == "agy"
                    else {}
                )
                quota_pct = quota_info.get("effective_remaining_pct") if agent_type == "agy" else None
                ttft_ms = bm["prior_ttft_ms"]
                tps = bm["prior_tps"]
                speed_score = compute_speed_score(ttft_ms, tps)
                cost_score = compute_cost_score(
                    "subscription", quota_remaining_pct=quota_pct
                )
                health_status = "verified"
                eff_score, cap_speed_ratio = compute_efficiency_metrics(
                    capability_score=bm["capability_score"],
                    speed_score=speed_score,
                    cost_score=cost_score,
                    ttft_ms=ttft_ms,
                    tps=tps,
                    health_status=health_status,
                )
                items.append(
                    {
                        "candidate_key": ck,
                        "rank": 0,
                        "scene_ranks": {},
                        "display_name": mlabel,
                        "model_id": mid,
                        "model_family": bm["model_family"],
                        "source_kind": "official_subscription",
                        "source_label": f"{display_h} 官方订阅",
                        "profile_id": OFFICIAL_ID,
                        "profile_name": "Official subscription",
                        "api_key_masked": None,
                        "endpoint_host": None,
                        "compatible_harnesses": [agent_type],
                        "primary_harness": agent_type,
                        "protocol": proto,
                        "health_status": health_status,
                        "supports_vision": bm["supports_vision"],
                        "capability_score": bm["capability_score"],
                        "capability_source": bm["capability_source"],
                        "capability_breakdown": bm["capability_breakdown"],
                        "speed_score": speed_score,
                        "ttft_ms": ttft_ms,
                        "tps": tps,
                        "latency_source": "prior",
                        "cost_tier": "subscription",
                        "cost_score": cost_score,
                        "quota_remaining_pct": quota_pct,
                        "efficiency_score": eff_score,
                        "cap_speed_ratio": cap_speed_ratio,
                        "context_window": bm["context_window"],
                        "recommended_tiers": [],
                        "error_code": None,
                        "error_message": None,
                        "probed_at": str(sub.get("probed_at") or probed_at),
                    }
                )
        else:
            # Non-subscribed external harness -> unavailable_items (NEVER active items[])
            if agent_type != "coreagent":
                unavailable_items.append(
                    {
                        "candidate_key": f"official:{agent_type}:unavailable",
                        "display_name": f"{display_h} 官方订阅",
                        "model_id": "",
                        "source_kind": "official_subscription",
                        "source_label": f"{display_h} 官方订阅",
                        "profile_id": OFFICIAL_ID,
                        "profile_name": "Official subscription",
                        "primary_harness": agent_type,
                        "compatible_harnesses": [agent_type],
                        "api_key_masked": None,
                        "unavailable_reason_code": sub_status or "unsubscribed",
                        "diagnostic_note": sub.get("diagnostic_note")
                        or sub.get("account_summary")
                        or "未查得官方订阅",
                    }
                )

        # OpenCode official free-tier models (distinct from paid subscription)
        if agent_type == "opencode" and sub.get("free_tier_models"):
            for fm in sub.get("free_tier_models") or ():
                mid = str(fm.get("id") if isinstance(fm, Mapping) else fm).strip()
                if not mid:
                    continue
                ck = f"official_free:opencode:{mid}"
                if ck in seen_keys:
                    continue
                seen_keys.add(ck)
                bm = resolve_model_benchmark(
                    mid,
                    source_kind="official_free",
                    benchmark_table=benchmark_table,
                )
                ttft_ms = bm["prior_ttft_ms"]
                tps = bm["prior_tps"]
                speed_score = compute_speed_score(ttft_ms, tps)
                cost_score = compute_cost_score("free")
                eff_score, cap_speed_ratio = compute_efficiency_metrics(
                    capability_score=bm["capability_score"],
                    speed_score=speed_score,
                    cost_score=cost_score,
                    ttft_ms=ttft_ms,
                    tps=tps,
                    health_status="verified",
                )
                items.append(
                    {
                        "candidate_key": ck,
                        "rank": 0,
                        "scene_ranks": {},
                        "display_name": mid,
                        "model_id": mid,
                        "model_family": bm["model_family"],
                        "source_kind": "official_free",
                        "source_label": "OpenCode 官方免费通道",
                        "profile_id": OFFICIAL_ID,
                        "profile_name": "OpenCode Free",
                        "api_key_masked": None,
                        "endpoint_host": None,
                        "compatible_harnesses": ["opencode"],
                        "primary_harness": "opencode",
                        "protocol": "anthropic",
                        "health_status": "verified",
                        "supports_vision": bm["supports_vision"],
                        "capability_score": bm["capability_score"],
                        "capability_source": bm["capability_source"],
                        "capability_breakdown": bm["capability_breakdown"],
                        "speed_score": speed_score,
                        "ttft_ms": ttft_ms,
                        "tps": tps,
                        "latency_source": "prior",
                        "cost_tier": "free",
                        "cost_score": cost_score,
                        "quota_remaining_pct": None,
                        "efficiency_score": eff_score,
                        "cap_speed_ratio": cap_speed_ratio,
                        "context_window": bm["context_window"],
                        "recommended_tiers": [],
                        "error_code": None,
                        "error_message": None,
                        "probed_at": str(sub.get("probed_at") or probed_at),
                    }
                )

    return items, unavailable_items


_REFRESH_RANKING_CONTRACT: Any | None = None
_COMMIT_RANKING_ACTION: Any | None = None


def _get_commit_ranking_action() -> Any:
    global _REFRESH_RANKING_CONTRACT, _COMMIT_RANKING_ACTION
    if _COMMIT_RANKING_ACTION is not None:
        return _COMMIT_RANKING_ACTION
    if _REFRESH_RANKING_CONTRACT is None:
        _REFRESH_RANKING_CONTRACT = build_refresh_model_ranking_snapshot_contract()

    @ontological_action(_REFRESH_RANKING_CONTRACT)
    def _impl(
        *,
        run_id: str,  # noqa: ARG001 - validated by @ontological_action contract
        trigger_source: str,  # noqa: ARG001 - validated by @ontological_action contract
        include_endpoint_probe: bool,  # noqa: ARG001 - validated by @ontological_action contract
        probe_budget_max_tokens: int,  # noqa: ARG001 - validated by @ontological_action contract
        active_run_exists: bool,  # noqa: ARG001 - validated by @ontological_action contract
        snapshot_payload: dict[str, Any],
    ) -> dict[str, Any]:
        return save_snapshot(snapshot_payload, write_history=True)

    _COMMIT_RANKING_ACTION = _impl
    return _COMMIT_RANKING_ACTION


def _commit_ranking_snapshot(
    *,
    run_id: str,
    trigger_source: str,
    include_endpoint_probe: bool,
    probe_budget_max_tokens: int,
    active_run_exists: bool,
    snapshot_payload: dict[str, Any],
) -> dict[str, Any]:
    """Persist a verified `ModelRankingSnapshot` under Gate 3 ontological contract."""
    return _get_commit_ranking_action()(
        run_id=run_id,
        trigger_source=trigger_source,
        include_endpoint_probe=include_endpoint_probe,
        probe_budget_max_tokens=probe_budget_max_tokens,
        active_run_exists=active_run_exists,
        snapshot_payload=snapshot_payload,
    )


def refresh_model_ranking(
    *,
    trigger_source: str = "manual_cli",
    include_endpoint_probe: bool = True,
    harnesses: Sequence[str] | None = None,
    probe_budget_max_tokens: int = _DEFAULT_PROBE_MAX_TOKENS,
    store: ProfileStore | None = None,
    subscription_prober: Callable[..., list[dict[str, Any]]] | None = None,
    endpoint_prober: Callable[..., Any] | None = None,
    endpoint_probe_total_timeout_s: float = ENDPOINT_PROBE_TOTAL_BUDGET_S,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Execute full subscription probe + endpoint streaming latency probe + scoring + atomic save.

    On failure, preserves any existing LKG `latest.json` snapshot intact.
    """
    rid = run_id or f"rank_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    started_at = _now_iso()

    with try_acquire_refresh_lock(timeout_s=0.05) as acquired:
        if not acquired:
            raise RefreshAlreadyRunningError(
                "Another model-ranking refresh is currently running (refresh.lock held)."
            )

        existing = load_latest_snapshot()
        prev_subs_by_agent: dict[str, Mapping[str, Any]] = {}
        if existing and isinstance(existing.get("harness_subscriptions"), list):
            for entry in existing["harness_subscriptions"]:
                if isinstance(entry, Mapping) and entry.get("agent_type"):
                    prev_subs_by_agent[str(entry["agent_type"]).lower()] = entry

        save_refresh_status(
            {
                "status": "running",
                "run_id": rid,
                "stage": "probing_subscriptions",
                "completed_steps": 0,
                "total_steps": 3,
                "started_at": started_at,
                "finished_at": None,
                "error": None,
            }
        )

        try:
            profile_store = store if store is not None else load_profiles()

            # Stage 1: Harness official subscription probe
            prober_fn = subscription_prober if subscription_prober is not None else probe_all_harnesses
            probed_subs = prober_fn(
                harnesses=harnesses,
                previous_by_agent=prev_subs_by_agent,
                store=profile_store,
            )
            # Merge with previous records when only a subset of harnesses was requested
            merged_by_agent: dict[str, dict[str, Any]] = {
                k: dict(v) for k, v in prev_subs_by_agent.items()
            }
            for s in probed_subs:
                merged_by_agent[str(s["agent_type"]).lower()] = dict(s)
            active_targets = active_harness_targets()
            ordered_subs = [
                merged_by_agent[h] for h in active_targets if h in merged_by_agent
            ]

            save_refresh_status(
                {
                    "status": "running",
                    "run_id": rid,
                    "stage": "probing_endpoints",
                    "completed_steps": 1,
                    "total_steps": 3,
                    "started_at": started_at,
                    "finished_at": None,
                    "error": None,
                }
            )

            # Stage 2: Endpoint streaming probes (isolated per endpoint)
            capped_budget = max(0, min(int(probe_budget_max_tokens), 64))
            probe_results: dict[tuple[str, str], dict[str, Any]] = {}
            if include_endpoint_probe:
                probe_targets: list[tuple[APIProfile, str, str]] = []
                for prof in profile_store.profiles:
                    if prof.kind != KIND_ENDPOINT:
                        continue
                    if _is_asr_profile(prof, profile_store):
                        continue
                    if not (prof.api_key or "").strip():
                        continue
                    models = _extract_profile_models(prof)
                    # Probe the primary model of each profile once to minimize cost;
                    # secondary aliases on the same endpoint inherit the endpoint's latency.
                    if models:
                        primary_proto, primary_model = models[0]
                        probe_targets.append((prof, primary_proto, primary_model))

                raw_probe_map = _run_async_coro(
                    _probe_profile_candidates(
                        probe_targets,
                        max_tokens=min(capped_budget, _DEFAULT_PROBE_MAX_TOKENS) or 16,
                        endpoint_prober=endpoint_prober,
                        total_timeout_s=endpoint_probe_total_timeout_s,
                    )
                )
                for prof in profile_store.profiles:
                    if prof.kind != KIND_ENDPOINT:
                        continue
                    models = _extract_profile_models(prof)
                    if not models:
                        continue
                    primary_res = raw_probe_map.get((prof.id, models[0][1]))
                    if primary_res is not None:
                        for _, mid in models:
                            probe_results[(prof.id, mid)] = primary_res

            save_refresh_status(
                {
                    "status": "running",
                    "run_id": rid,
                    "stage": "scoring",
                    "completed_steps": 2,
                    "total_steps": 3,
                    "started_at": started_at,
                    "finished_at": None,
                    "error": None,
                }
            )

            # Stage 3: Score, rank, assemble snapshot
            now_iso = _now_iso()
            snap_date = datetime.now().strftime("%Y-%m-%d")
            bm_table = load_benchmark_table(benchmarks_cache_path())
            items, unavailable_items = _assemble_candidates(
                store=profile_store,
                subscriptions=ordered_subs,
                benchmark_table=bm_table,
                probe_results=probe_results,
                include_endpoint_probe=include_endpoint_probe,
                probed_at=now_iso,
            )
            recommendations = _assign_scene_ranks_and_recommendations(items)

            verified_cnt = sum(1 for i in items if i.get("health_status") in ("verified", "estimated"))
            degraded_cnt = sum(1 for i in items if i.get("health_status") == "degraded")
            unreachable_cnt = sum(1 for i in items if i.get("health_status") == "unreachable")
            subscribed_harnesses = [
                str(s["agent_type"])
                for s in ordered_subs
                if s.get("subscription_status") == "subscribed"
            ]
            has_partial_issue = (
                degraded_cnt > 0
                or unreachable_cnt > 0
                or any(
                    s.get("subscription_status") in ("probe_timeout", "probe_error")
                    for s in ordered_subs
                )
            )
            overall_status = "partial" if has_partial_issue else "completed"

            probe_rev, ranking_rev = next_revisions(
                existing, bump_probe=True, bump_ranking=True
            )
            guidance = (
                "请先登录任一 CLI 工具或在设置中配置 API 连接"
                if not items
                else None
            )

            snapshot_payload: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "run_id": rid,
                "snapshot_date": snap_date,
                "generated_at": now_iso,
                "snapshot_at": now_iso,
                "trigger_source": trigger_source,
                "status": overall_status,
                "probe_rev": probe_rev,
                "ranking_rev": ranking_rev,
                "next_scheduled_at": compute_next_scheduled_at(),
                "schedule_id": MODEL_RANKING_SCHEDULE_ID,
                "guidance": guidance,
                "summary": {
                    "total_candidates": len(items),
                    "verified_count": verified_cnt,
                    "degraded_count": degraded_cnt,
                    "unreachable_count": unreachable_cnt,
                    "unavailable_count": len(unavailable_items),
                    "subscribed_harnesses": subscribed_harnesses,
                    "profile_count": sum(
                        1
                        for p in profile_store.profiles
                        if p.kind == KIND_ENDPOINT and not _is_asr_profile(p, profile_store)
                    ),
                },
                "recommendations": recommendations,
                "harness_subscriptions": ordered_subs,
                "items": items,
                "unavailable_items": unavailable_items,
            }

            saved = _commit_ranking_snapshot(
                run_id=rid,
                trigger_source=trigger_source,
                include_endpoint_probe=include_endpoint_probe,
                probe_budget_max_tokens=capped_budget,
                active_run_exists=False,
                snapshot_payload=snapshot_payload,
            )

            save_refresh_status(
                {
                    "status": overall_status,
                    "run_id": rid,
                    "stage": "done",
                    "completed_steps": 3,
                    "total_steps": 3,
                    "started_at": started_at,
                    "finished_at": now_iso,
                    "error": None,
                }
            )
            return saved
        except Exception as exc:
            logger.warning("Model ranking refresh failed (preserving LKG): %s", exc)
            save_refresh_status(
                {
                    "status": "failed",
                    "run_id": rid,
                    "stage": "failed",
                    "completed_steps": 0,
                    "total_steps": 3,
                    "started_at": started_at,
                    "finished_at": _now_iso(),
                    "error": sanitize_diagnostic_note(str(exc)),
                }
            )
            raise


def refresh_subscriptions_only(
    *,
    harnesses: Sequence[str] | None = None,
    store: ProfileStore | None = None,
    subscription_prober: Callable[..., list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Re-probe all or selected harnesses and update snapshot revisions & official-model visibility."""
    return refresh_model_ranking(
        trigger_source="manual_webui",
        include_endpoint_probe=False,
        harnesses=harnesses,
        probe_budget_max_tokens=0,
        store=store,
        subscription_prober=subscription_prober,
    )


def _sanitize_item_for_active_kernels(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """Read-exit anti-leak filter: strip disabled kernels from loaded historical snapshots."""
    primary = str(item.get("primary_harness") or "").strip().lower()
    source_kind = str(item.get("source_kind") or "").strip().lower()
    if primary and is_kernel_disabled(primary):
        if source_kind in ("official_subscription", "official_free"):
            return None
        compat_raw = [
            str(x).strip().lower()
            for x in (item.get("compatible_harnesses") or ())
            if str(x).strip() and not is_kernel_disabled(str(x).strip().lower())
        ]
        if not compat_raw:
            return None
        cleaned = dict(item)
        cleaned["compatible_harnesses"] = compat_raw
        cleaned["primary_harness"] = _primary_harness_for_profile(compat_raw)
        cleaned["clone_cli_example"] = _build_clone_cli_example(cleaned)
        return cleaned

    cleaned = dict(item)
    if "compatible_harnesses" in cleaned and isinstance(cleaned["compatible_harnesses"], list):
        cleaned["compatible_harnesses"] = [
            str(x).strip().lower()
            for x in cleaned["compatible_harnesses"]
            if str(x).strip() and not is_kernel_disabled(str(x).strip().lower())
        ]
    return cleaned


def _resolve_active_main_harness() -> str:
    try:
        from frago.init.agent_core import role_kernel_decision

        return role_kernel_decision(ROLE_MAIN).resolved_kernel
    except Exception:
        return "coreagent"


def _is_concrete_execution_model(item: Mapping[str, Any]) -> bool:
    mid = str(item.get("model_id") or "").lower()
    fam = str(item.get("model_family") or "").lower()
    return any(tok in mid or tok in fam for tok in ("helium", "hydrogen", "deepseek", "flash", "mini", "haiku"))


def build_routing_overview(
    snapshot: Mapping[str, Any] | None = None,
    *,
    main_harness: str | None = None,
    now_utc: datetime | None = None,
    quota_signals: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Single authoritative read-only routing overview (Gate 4: WebUI / WS / CLI / Employee).

    Computes ``main_harness``, ``disabled_harnesses``, ``routing_mode``,
    ``routing_reason_code``, ``routing_reason``, ``harness_quotas``, ``quota_signals``,
    and enhanced ``recommendations`` (preserving all 4 existing keys plus
    ``concrete_execution`` and ``hybrid_overflow_api``). Zero subprocesses.
    """
    snap = snapshot if snapshot is not None else load_latest_snapshot()
    eff_main = (main_harness or _resolve_active_main_harness()).strip().lower() or "coreagent"
    sub_map = get_harness_subscription_status_map(snap)
    signals = (
        [dict(s) for s in quota_signals]
        if quota_signals is not None
        else load_quota_signals(now_utc=now_utc)
    )
    signals_by_harness: dict[str, list[dict[str, Any]]] = {}
    for sig in signals:
        h = str(sig.get("harness") or "").strip().lower()
        if h and not is_kernel_disabled(h):
            signals_by_harness.setdefault(h, []).append(sig)

    harness_quotas: list[dict[str, Any]] = []
    quota_status_by_harness: dict[str, str] = {}
    for agent_type in active_harness_targets():
        sub = sub_map.get(agent_type)
        sub_status = (
            str(sub.get("subscription_status") or "").strip().lower()
            if sub
            else ("probe_unsupported" if agent_type == "coreagent" else "unsubscribed")
        )
        installed = bool(sub.get("installed")) if sub else (agent_type == "coreagent")
        h_signals = signals_by_harness.get(agent_type, [])

        raw_groups = (sub.get("quota_groups") or []) if sub else []
        norm_groups: list[dict[str, Any]] = []
        weekly_vals: list[int] = []
        short_vals: list[int] = []
        earliest_reset: str | None = None

        for grp in raw_groups:
            if not isinstance(grp, Mapping):
                continue
            wp = grp.get("weekly_remaining_pct")
            sp = grp.get("short_window_remaining_pct")
            wp_i = int(wp) if wp is not None else None
            sp_i = int(sp) if sp is not None else None
            if wp_i is not None:
                weekly_vals.append(wp_i)
            if sp_i is not None:
                short_vals.append(sp_i)
            gname = str(grp.get("group_name") or "").strip()
            g_low = gname.lower()
            g_signals = [
                s
                for s in h_signals
                if s.get("model_group") in ("default", g_low)
                or (s.get("model_group") == "gemini" and "gemini" in g_low)
                or (
                    s.get("model_group") in ("claude", "gpt", "3p")
                    and ("claude" in g_low or "gpt" in g_low or "3p" in g_low)
                )
            ]
            g_status, g_eff = derive_harness_quota_status(
                subscription_status=sub_status,
                weekly_remaining_pct=wp_i,
                short_window_remaining_pct=None if agent_type == "agy" else sp_i,
                active_signals=g_signals,
                agent_type=agent_type,
            )
            if agent_type == "agy":
                g_reset = grp.get("weekly_reset_at") or grp.get("reset_at")
            else:
                g_reset = (
                    grp.get("short_window_reset_at")
                    if (sp_i is not None and (wp_i is None or sp_i <= wp_i))
                    else None
                ) or grp.get("reset_at") or grp.get("weekly_reset_at")
            g_reset_str = str(g_reset) if g_reset else None
            if g_reset_str and earliest_reset is None:
                earliest_reset = g_reset_str
            norm_grp: dict[str, Any] = {
                "group_name": gname,
                "weekly_remaining_pct": wp_i,
                "short_window_remaining_pct": sp_i,
                "effective_remaining_pct": g_eff,
                "quota_status": g_status,
                "reset_at": g_reset_str,
            }
            if grp.get("weekly_reset_at"):
                norm_grp["weekly_reset_at"] = str(grp["weekly_reset_at"])
            if grp.get("short_window_reset_at"):
                norm_grp["short_window_reset_at"] = str(grp["short_window_reset_at"])
            norm_groups.append(norm_grp)

        if agent_type == "agy":
            # agy 唯一权威口径：严格只取 Gemini Models 分组的 weekly_remaining_pct，
            # short_window_remaining_pct 置 None，reset_at 取 Gemini Models weekly_reset_at，
            # 严禁跨分组或与 5h 短窗取最小值。
            gemini_raw = select_agy_authoritative_quota_group(raw_groups)
            summary_weekly = (
                int(gemini_raw["weekly_remaining_pct"])
                if isinstance(gemini_raw, Mapping)
                and gemini_raw.get("weekly_remaining_pct") is not None
                else None
            )
            summary_short = None
            raw_reset = (
                (gemini_raw.get("weekly_reset_at") or gemini_raw.get("reset_at"))
                if isinstance(gemini_raw, Mapping)
                else None
            )
            summary_reset = str(raw_reset) if raw_reset else None
            effective_signals = [
                s
                for s in h_signals
                if str(s.get("model_group") or "default").strip().lower()
                not in ("claude", "gpt", "3p")
            ]
        else:
            summary_weekly = min(weekly_vals) if weekly_vals else None
            summary_short = min(short_vals) if short_vals else None
            summary_reset = earliest_reset
            effective_signals = h_signals

        q_status, eff_pct = derive_harness_quota_status(
            subscription_status=sub_status,
            weekly_remaining_pct=summary_weekly,
            short_window_remaining_pct=summary_short,
            active_signals=effective_signals,
            agent_type=agent_type,
        )
        if effective_signals:
            q_source = "runtime_signal" if not norm_groups else "official_usage+runtime_signal"
        elif norm_groups and eff_pct is not None:
            q_source = "official_usage"
        else:
            q_source = "none"

        quota_status_by_harness[agent_type] = q_status
        harness_quotas.append(
            {
                "agent_type": agent_type,
                "display_name": DISPLAY_NAMES.get(agent_type, agent_type),
                "installed": installed,
                "subscription_status": sub_status,
                "quota_status": q_status,
                "effective_remaining_pct": eff_pct,
                "weekly_remaining_pct": summary_weekly,
                "short_window_remaining_pct": summary_short,
                "reset_at": summary_reset,
                "quota_source": q_source,
                "active_signal_count": len(effective_signals),
                "quota_groups": norm_groups,
            }
        )

    routing_mode, routing_reason_code, routing_reason = derive_model_routing_mode(
        main_harness=eff_main,
        harness_quotas=harness_quotas,
        has_snapshot=bool(snap),
    )

    # Compute enhanced recommendations (preserving 4 legacy keys + adding concrete_execution & hybrid_overflow_api)
    active_items = filter_ranking_items(snap, scene="efficiency")
    by_key = {str(it.get("candidate_key") or ""): it for it in active_items}
    raw_recs = dict((snap or {}).get("recommendations") or {})
    recs: dict[str, Any] = {
        "best_efficiency": raw_recs.get("best_efficiency") if raw_recs.get("best_efficiency") in by_key else None,
        "fastest_lookup": raw_recs.get("fastest_lookup") if raw_recs.get("fastest_lookup") in by_key else None,
        "strongest_reasoning": raw_recs.get("strongest_reasoning") if raw_recs.get("strongest_reasoning") in by_key else None,
        "long_context": raw_recs.get("long_context") if raw_recs.get("long_context") in by_key else None,
        "concrete_execution": None,
        "hybrid_overflow_api": None,
    }

    healthy_items = [it for it in active_items if it.get("health_status") != "unreachable"]
    if healthy_items:
        # Fill legacy slots if a disabled claude model previously held one
        if recs["best_efficiency"] is None:
            recs["best_efficiency"] = str(healthy_items[0]["candidate_key"])
        if recs["fastest_lookup"] is None:
            fast_list = filter_ranking_items(snap, scene="fast")
            recs["fastest_lookup"] = next(
                (str(x["candidate_key"]) for x in fast_list if x.get("health_status") != "unreachable"),
                None,
            )
        if recs["strongest_reasoning"] is None:
            reason_list = filter_ranking_items(snap, scene="reasoning")
            recs["strongest_reasoning"] = next(
                (str(x["candidate_key"]) for x in reason_list if x.get("health_status") != "unreachable"),
                None,
            )
        if recs["long_context"] is None:
            long_list = filter_ranking_items(snap, scene="long_context")
            recs["long_context"] = next(
                (str(x["candidate_key"]) for x in long_list if x.get("health_status") != "unreachable"),
                None,
            )

        # Pick low-cost healthy external API target (deepseek / low_cost_api first)
        api_healthy = [
            it for it in healthy_items if it.get("source_kind") == "profile_api"
        ]
        api_healthy.sort(
            key=lambda x: (
                0 if "deepseek" in str(x.get("model_id") or "").lower() else (1 if x.get("cost_tier") == "low_cost_api" else 2),
                -float(x.get("efficiency_score") or 0.0),
                str(x.get("candidate_key") or ""),
            )
        )
        top_api = api_healthy[0] if api_healthy else None

        # Pick subscription concrete execution target (helium / hydrogen / efficient subscription)
        sub_healthy = [
            it
            for it in healthy_items
            if it.get("source_kind") == "official_subscription"
            and quota_status_by_harness.get(str(it.get("primary_harness") or "").lower(), "abundant") != "exhausted"
        ]
        sub_concrete = sorted(
            sub_healthy,
            key=lambda x: (
                0 if str(x.get("primary_harness") or "").lower() == eff_main else 1,
                0 if _is_concrete_execution_model(x) else 1,
                -float(x.get("efficiency_score") or 0.0),
                str(x.get("candidate_key") or ""),
            ),
        )

        if routing_mode == "subscription_first":
            if sub_concrete:
                recs["concrete_execution"] = str(sub_concrete[0]["candidate_key"])
            elif top_api is not None:
                recs["concrete_execution"] = str(top_api["candidate_key"])
            recs["hybrid_overflow_api"] = None
        else:
            if top_api is not None:
                recs["hybrid_overflow_api"] = str(top_api["candidate_key"])
                recs["concrete_execution"] = str(top_api["candidate_key"])
            elif sub_concrete:
                recs["concrete_execution"] = str(sub_concrete[0]["candidate_key"])
            else:
                recs["concrete_execution"] = recs["best_efficiency"]

    from frago.ontology import runtime as _ont_runtime

    return {
        "main_harness": eff_main,
        "disabled_harnesses": sorted(_ont_runtime.DISABLED_AGENT_KERNELS),
        "routing_mode": routing_mode,
        "routing_reason_code": routing_reason_code,
        "routing_reason": routing_reason,
        "harness_quotas": harness_quotas,
        "quota_status_by_harness": quota_status_by_harness,
        "quota_signals": signals,
        "recommendations": recs,
    }


def filter_ranking_items(
    snapshot: Mapping[str, Any] | None,
    *,
    scene: str = "efficiency",
    harness: str | None = None,
    source: str = "all",
    vision_only: bool = False,
    top: int | None = None,
) -> list[dict[str, Any]]:
    """Pure read-only filter/sort over a loaded `ModelRankingSnapshot` (with disabled-kernel net filter)."""
    if not snapshot:
        return []
    raw_items = snapshot.get("items") or []
    scene_norm = (scene or "efficiency").strip().lower()
    if scene_norm not in ("efficiency", "fast", "reasoning", "long_context"):
        scene_norm = "efficiency"

    filtered: list[dict[str, Any]] = []
    h_norm = (harness or "").strip().lower()
    if h_norm and is_kernel_disabled(h_norm):
        return []
    src_norm = (source or "all").strip().lower()

    for it in raw_items:
        if not isinstance(it, Mapping):
            continue
        sanitized = _sanitize_item_for_active_kernels(it)
        if sanitized is None:
            continue
        if h_norm:
            compat = [str(x).lower() for x in (sanitized.get("compatible_harnesses") or ())]
            if h_norm not in compat and str(sanitized.get("primary_harness") or "").lower() != h_norm:
                continue
        if src_norm == "official" and sanitized.get("source_kind") not in (
            "official_subscription",
            "official_free",
        ):
            continue
        if src_norm == "profile" and sanitized.get("source_kind") != "profile_api":
            continue
        if vision_only and not bool(sanitized.get("supports_vision")):
            continue
        filtered.append(sanitized)

    filtered.sort(
        key=lambda x: (
            int((x.get("scene_ranks") or {}).get(scene_norm, x.get("rank") or 9999)),
            str(x.get("candidate_key") or ""),
        )
    )
    if top is not None and top > 0:
        return filtered[:top]
    return filtered


def recommend_for_tier(
    snapshot: Mapping[str, Any] | None,
    *,
    tier: str = "T2",
    harness: str | None = None,
    vision_only: bool = False,
    top: int = 3,
    routing_overview: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return top-N recommended `(harness, profile, model)` combinations for task tier T1..T4.

    Enforces two-stage routing:
    - ``subscription_first``: official subscription strictly first (preferring main harness on ties).
    - ``hybrid_overflow``: T3 reasoning & vision tasks preserve remaining subscription first;
      T1/T2 pure-text concrete tasks prefer low-cost healthy external API (e.g. deepseek) first,
      falling back to another non-exhausted subscription only if no healthy external API exists.
    - ``api_fallback``: prefers healthy external API / free channels and avoids exhausted subscriptions.
    """
    tier_norm = (tier or "T2").strip().upper()
    scene_map = {
        "T1": "fast",
        "T2": "efficiency",
        "T3": "reasoning",
        "T4": "long_context",
    }
    scene = scene_map.get(tier_norm, "efficiency")
    candidates = filter_ranking_items(
        snapshot,
        scene=scene,
        harness=harness,
        vision_only=vision_only,
    )
    healthy = [c for c in candidates if c.get("health_status") != "unreachable"]
    if not healthy:
        return []

    overview = (
        routing_overview
        if routing_overview is not None
        else build_routing_overview(snapshot)
    )
    mode = str(overview.get("routing_mode") or "subscription_first")
    main_h = str(overview.get("main_harness") or "").lower()
    q_by_h = overview.get("quota_status_by_harness") or {}

    def _bucket(it: Mapping[str, Any]) -> int:
        sk = str(it.get("source_kind") or "")
        ph = str(it.get("primary_harness") or "").lower()
        q_st = str(q_by_h.get(ph, "abundant"))
        is_low_api = sk == "profile_api" and (
            it.get("cost_tier") == "low_cost_api"
            or "deepseek" in str(it.get("model_id") or "").lower()
        )
        if mode == "subscription_first":
            if sk == "official_subscription" and q_st != "exhausted":
                return 0 if ph == main_h else 1
            if sk == "profile_api":
                return 2
            if sk == "official_free":
                return 3
            return 4
        if mode == "hybrid_overflow":
            if tier_norm == "T3" or vision_only:
                # Preserve precious subscription for complex reasoning & vision
                if sk == "official_subscription" and q_st != "exhausted":
                    return 0 if ph == main_h else 1
                if sk == "profile_api":
                    return 2
                return 3
            # T1/T2 pure-text concrete work -> low-cost healthy external API first
            if is_low_api:
                return 0
            if sk == "profile_api":
                return 1
            if sk == "official_free":
                return 2
            if sk == "official_subscription" and q_st != "exhausted":
                return 3
            return 4
        # api_fallback
        if is_low_api:
            return 0
        if sk == "profile_api":
            return 1
        if sk == "official_free":
            return 2
        if sk == "official_subscription" and q_st != "exhausted":
            return 3
        return 4

    healthy.sort(
        key=lambda x: (
            _bucket(x),
            int((x.get("scene_ranks") or {}).get(scene, x.get("rank") or 9999)),
            str(x.get("candidate_key") or ""),
        )
    )
    return healthy[: max(1, top)]


def get_harness_subscription_status_map(
    snapshot: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Return `{agent_type: subscription_record}` for active harnesses (excluding disabled kernels)."""
    snap = snapshot if snapshot is not None else load_latest_snapshot()
    if not snap:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for entry in snap.get("harness_subscriptions") or ():
        if isinstance(entry, Mapping) and entry.get("agent_type"):
            at = str(entry["agent_type"]).lower()
            if is_kernel_disabled(at):
                continue
            out[at] = dict(entry)
    return out


def get_snapshot_status_summary() -> dict[str, Any]:
    """Return read-only status summary combining `latest.json` and `refresh_status.json`."""
    snap = load_latest_snapshot()
    run_status = load_refresh_status()
    return {
        "has_snapshot": snap is not None,
        "snapshot_date": snap.get("snapshot_date") if snap else None,
        "generated_at": snap.get("generated_at") if snap else None,
        "stale": is_snapshot_stale(snap),
        "probe_rev": int((snap or {}).get("probe_rev") or 0),
        "ranking_rev": int((snap or {}).get("ranking_rev") or 0),
        "schedule_id": MODEL_RANKING_SCHEDULE_ID,
        "cron": MODEL_RANKING_CRON,
        "next_scheduled_at": (
            snap.get("next_scheduled_at") if snap else compute_next_scheduled_at()
        ),
        "summary": (snap or {}).get("summary") or {},
        "refresh": run_status,
    }
