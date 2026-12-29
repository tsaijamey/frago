"""P0-P4 admission control and persistent cross-session dispatch queue coordinator.

Rules (PM-RELEASE-20261229-RESOURCE-BOUNDARY-P1P2-1):
- P0 (Human direct session / channel ingress, including human chatting directly with an employee):
  ALWAYS EXEMPT — zero block, zero queue.
- P1 (Completed async callback delivery):
  ALWAYS EXEMPT — priority closeout so child sessions turn idle and release RAM.
- P2 (Interactive 1-hop fan-out: clone / employee invoke & ask / worker / drive_send, depth=1):
  Controlled admission — L0 cap `max(3, floor(total_gib / 4))` (16 GiB = 4),
  L1 halved (16 GiB = 2; reusing idle resident preferred over cold start),
  L2 queued (anti-starvation 1 serial slot when active == 0 & memory trending down),
  L3 queued (dequeue frozen).
- P3 (Multi-hop cascading fan-out, depth >= 2):
  Controlled admission — L0 shares cap, L1+ queued immediately to break exponential fan-out.
- P4 (Unattended scheduled tasks, `origin=schedule`):
  Earliest to queue (L1+ queued), auto-deduplicated per `schedule_id` in queue;
  lightweight system self-protection recipes run on explicit exemption whitelist.
- Queue wait duration NEVER counts toward execution timeout.
- Every admission decision and dequeue transition is guarded by `@ontological_action`.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from frago.ontology.contracts import ontological_action
from frago.ontology.registry import DEFAULT_DOMAIN_REGISTRY
from frago.ontology.runtime import (
    DISPATCH_ADMISSION_PRIORITIES,
    DISPATCH_CONTROLLED_PRIORITIES,
    DISPATCH_EXEMPT_PRIORITIES,
    HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS,
    HostResourcePressureLevel,
    build_admit_or_queue_dispatch_contract,
    build_dequeue_dispatch_run_contract,
    compute_l0_concurrency_limit,
    compute_l1_p2_concurrency_limit,
)
from frago.resource_boundary.memory_meter import sample_host_memory
from frago.resource_boundary.pressure_monitor import (
    HostResourceMonitorService,
    read_persisted_pressure_state,
)

logger = logging.getLogger(__name__)

#: Priority ordering rank for dequeue (`P2 > P3 > P4`).
PRIORITY_RANK: Mapping[str, int] = {
    "P0": 0,
    "P1": 1,
    "P2": 2,
    "P3": 3,
    "P4": 4,
}

#: Lightweight system self-protection recipes exempt from P4 schedule queueing.
SYSTEM_SELF_PROTECT_RECIPES: frozenset[str] = frozenset(
    {
        "macos_storage_memory_console",
        "model_ranking",
        "model_ranking_refresh",
        "system_health_check",
        "resource_guard",
        "disk_cleanup",
    }
)


@lru_cache(maxsize=1)
def _admit_contract() -> Any:
    return build_admit_or_queue_dispatch_contract()


@lru_cache(maxsize=1)
def _dequeue_contract() -> Any:
    return build_dequeue_dispatch_run_contract()


@lru_cache(maxsize=1)
def _scheduler_initiator() -> Any:
    return DEFAULT_DOMAIN_REGISTRY.create(
        "PrimarySchedulerRole",
        bearer_id="system:resource-boundary-admission",
        context_id="global:resource-boundary",
        role_kind="primary_scheduler",
    )


def _dispatch_target(job_id: str) -> Any:
    return DEFAULT_DOMAIN_REGISTRY.create(
        "DispatchRunProcess",
        process_uid=f"dispatch:{job_id or 'pending'}",
        process_kind="DispatchRunProcess",
    )


@dataclass(frozen=True)
class PressureContext:
    """Resolved pressure reading used for a single admission or dequeue check."""

    pressure_state: str
    self_memory_ratio: float
    total_memory_gib: float
    l0_concurrency_limit: int
    l1_p2_concurrency_limit: int
    host_pressure_warning: bool
    host_pressure_critical: bool
    memory_trending_down: bool
    source: str = "live"


@dataclass(frozen=True)
class AdmissionDecision:
    """Result of evaluating resource-boundary admission for an incoming task."""

    decision: str  # "admit" | "queue"
    priority: str  # "P0" | "P1" | "P2" | "P3" | "P4"
    pressure_state: str
    reason: str
    active_background_count: int
    concurrency_limit: int
    self_memory_ratio: float
    reuses_idle_resident: bool = False


def is_system_self_protect_schedule(schedule: Mapping[str, Any]) -> bool:
    """Return True if a scheduled task is a whitelisted lightweight self-protection recipe."""
    kind = str(schedule.get("kind") or "").strip().lower()
    if kind != "recipe":
        return False
    recipe_name = str(schedule.get("recipe") or schedule.get("recipe_name") or "").strip().lower()
    if recipe_name in SYSTEM_SELF_PROTECT_RECIPES:
        return True
    if bool(schedule.get("self_protect_whitelist")):
        return True
    # Daily zero-token model ranking schedule registered by server
    if str(schedule.get("id") or "").startswith("sch_model_ranking"):
        return True
    return False


def infer_caller_dispatch_depth(
    caller_session_id: str | None,
    *,
    env: Mapping[str, str] | None = None,
) -> int:
    """Determine how many async-dispatch hops deep `caller_session_id` already is.

    - `0`: root interactive human/channel session (its child fan-out will be 1-hop = P2).
    - `>= 1`: session itself was spawned by async dispatch / clone / worker
      (its child fan-out will be multi-hop >= 2 = P3).
    """
    eff_env = os.environ if env is None else env
    raw_clone_depth = str(eff_env.get("FRAGO_CLONE_DEPTH") or "").strip()
    if raw_clone_depth:
        with contextlib.suppress(ValueError):
            if int(raw_clone_depth) >= 1:
                return int(raw_clone_depth)
    if str(eff_env.get("FRAGO_ASYNC_DISPATCH_CHILD") or "").strip() == "1":
        return 1
    role = str(eff_env.get("FRAGO_AGENT_ROLE") or "").strip().lower()
    if role in ("worker", "employee_clone"):
        return 1

    cid = str(caller_session_id or "").strip()
    if not cid:
        return 0

    # Check authoritative ontology session store / dispatch ledger for parent lineage
    with contextlib.suppress(Exception):
        from frago.session.store import get_default_session_store

        rec = get_default_session_store().get_session(cid)
        if rec is not None:
            if int(getattr(rec, "clone_depth", 0) or 0) >= 1:
                return int(rec.clone_depth)
            rel_kind = str(getattr(rec, "relation_kind", "") or "").strip().lower()
            if rel_kind in ("dispatch", "clone") and getattr(rec, "parent_session_id", None):
                return 1
            if bool(getattr(rec, "is_worker", False)):
                return 1
    with contextlib.suppress(Exception):
        from frago.session.async_dispatch import latest_dispatch_parents_by_target

        parents = latest_dispatch_parents_by_target()
        if cid in parents:
            return 1
    return 0


def classify_admission_priority(
    *,
    origin: str | None = None,
    is_callback_delivery: bool = False,
    is_async_dispatch: bool = False,
    caller_session_id: str | None = None,
    caller_depth: int | None = None,
    unattended_schedule: bool = False,
    is_self_protect_whitelist: bool = False,
    env: Mapping[str, str] | None = None,
) -> str:
    """Classify an operation into canonical priority tier P0–P4 using existing session origin & lineage.

    Ironclad distinctions:
    - Human chatting directly with an employee (`origin in ('web', 'terminal', 'channel')`,
      `is_async_dispatch=False`, `unattended_schedule=False`) -> `P0`.
    - Completed async callback delivery -> `P1`.
    - Programmatic background call to employee / clone / worker (`is_async_dispatch=True`):
      - from unattended schedule -> `P4`
      - from depth >= 1 child session -> `P3`
      - from root interactive session (depth == 0) -> `P2`
    - Unattended scheduled task (`origin == 'schedule'` or `unattended_schedule=True`):
      - whitelisted lightweight self-protect recipe -> `P0` (exempt)
      - otherwise -> `P4`
    """
    if is_callback_delivery:
        return "P1"
    if is_self_protect_whitelist:
        return "P0"

    eff_env = os.environ if env is None else env
    norm_origin = str(origin or eff_env.get("FRAGO_SESSION_ORIGIN") or "").strip().lower()
    is_unattended = (
        bool(unattended_schedule)
        or norm_origin == "schedule"
        or str(eff_env.get("FRAGO_UNATTENDED") or "").strip() == "1"
    )

    if is_async_dispatch:
        if is_unattended:
            return "P4"
        depth = (
            int(caller_depth)
            if caller_depth is not None
            else infer_caller_dispatch_depth(caller_session_id, env=eff_env)
        )
        return "P3" if depth >= 1 else "P2"

    if is_unattended:
        return "P4"

    # Human interactive session (WebUI / terminal / channel, including direct human-to-employee chat)
    return "P0"


def resolve_current_pressure_context(
    *,
    machine_id: str = "local",
    store: Any | None = None,
    allow_live_sample: bool | None = None,
    monitor: HostResourceMonitorService | None = None,
) -> PressureContext:
    """Resolve current `HostResourcePressureState` (~R) from monitor -> ontology SQLite -> live probe.

    In pytest unit tests where the isolated store has no persisted pressure row (and
    `FRAGO_RESOURCE_ADMISSION_TEST_LIVE != "1"`), defaults cleanly to `L0_normal` using the
    host's real total RAM so unrelated unit tests are never polluted by live production processes.
    """
    # 1. Explicit or active in-process monitor service
    mon = monitor
    if mon is None:
        mon = HostResourceMonitorService._instance
    if mon is not None and mon.last_result is not None:
        res = mon.last_result
        snap = res.snapshot
        return PressureContext(
            pressure_state=res.pressure_state,
            self_memory_ratio=snap.frago_self_ratio,
            total_memory_gib=snap.total_memory_gib,
            l0_concurrency_limit=snap.l0_concurrency_limit,
            l1_p2_concurrency_limit=compute_l1_p2_concurrency_limit(snap.total_memory_gib),
            host_pressure_warning=snap.host_pressure_warning,
            host_pressure_critical=snap.host_pressure_critical,
            memory_trending_down=res.memory_trending_down,
            source="monitor_memory",
        )

    # 2. Persisted ontology SQLite state (zero sidecar files; shared across server & CLI)
    persisted = read_persisted_pressure_state(
        machine_id=machine_id,
        max_age_s=60.0,
        store=store,
    )
    if persisted is not None:
        total_bytes = int(persisted.get("total_memory_bytes") or 0)
        total_gib = total_bytes / float(1024**3) if total_bytes > 0 else 16.0
        l0_limit = int(persisted.get("l0_concurrency_limit") or compute_l0_concurrency_limit(total_gib))
        return PressureContext(
            pressure_state=str(persisted.get("pressure_state") or HostResourcePressureLevel.L0_NORMAL.value),
            self_memory_ratio=float(persisted.get("self_memory_ratio") or 0.0),
            total_memory_gib=total_gib,
            l0_concurrency_limit=l0_limit,
            l1_p2_concurrency_limit=compute_l1_p2_concurrency_limit(total_gib),
            host_pressure_warning=bool(persisted.get("host_pressure_warning", False)),
            host_pressure_critical=bool(persisted.get("host_pressure_critical", False)),
            memory_trending_down=bool(persisted.get("memory_trending_down", False)),
            source="ontology_store",
        )

    # 3. Pytest isolation safeguard vs live production/standalone CLI fallback
    in_pytest = "PYTEST_CURRENT_TEST" in os.environ
    live_allowed = (
        bool(allow_live_sample)
        if allow_live_sample is not None
        else (not in_pytest or os.environ.get("FRAGO_RESOURCE_ADMISSION_TEST_LIVE") == "1")
    )
    if not live_allowed:
        total_gib = 16.0
        with contextlib.suppress(Exception):
            import psutil

            total_gib = psutil.virtual_memory().total / float(1024**3)
        return PressureContext(
            pressure_state=HostResourcePressureLevel.L0_NORMAL.value,
            self_memory_ratio=0.0,
            total_memory_gib=total_gib,
            l0_concurrency_limit=compute_l0_concurrency_limit(total_gib),
            l1_p2_concurrency_limit=compute_l1_p2_concurrency_limit(total_gib),
            host_pressure_warning=False,
            host_pressure_critical=False,
            memory_trending_down=False,
            source="pytest_default_l0",
        )

    # 4. Real live fallback when CLI runs without an active server monitor
    snap = sample_host_memory(include_tmux_discovery=True)
    d = HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS
    ratio = snap.frago_self_ratio
    if ratio >= float(d.get("l3_enter_ratio", 0.75)) or snap.host_pressure_critical:
        p_state = HostResourcePressureLevel.L3_CRITICAL.value
    elif ratio >= float(d.get("l2_enter_ratio", 0.60)):
        p_state = HostResourcePressureLevel.L2_THROTTLE.value
    elif ratio >= float(d.get("l1_enter_ratio", 0.50)) or snap.host_pressure_warning:
        p_state = HostResourcePressureLevel.L1_WARNING.value
    else:
        p_state = HostResourcePressureLevel.L0_NORMAL.value
    return PressureContext(
        pressure_state=p_state,
        self_memory_ratio=ratio,
        total_memory_gib=snap.total_memory_gib,
        l0_concurrency_limit=snap.l0_concurrency_limit,
        l1_p2_concurrency_limit=compute_l1_p2_concurrency_limit(snap.total_memory_gib),
        host_pressure_warning=snap.host_pressure_warning,
        host_pressure_critical=snap.host_pressure_critical,
        memory_trending_down=False,
        source="live_probe",
    )


def count_active_background_runs(
    *,
    extra_active_schedules: int = 0,
) -> int:
    """Count currently executing (non-queued, execution not yet completed) background dispatches."""
    count = max(0, int(extra_active_schedules))
    with contextlib.suppress(Exception):
        from frago.session.async_dispatch import list_dispatch_jobs

        for job in list_dispatch_jobs(active_only=True, _reconcile=False):
            if job.status in ("pending", "running") and not getattr(job, "execution_completed_at", None):
                count += 1
    return count


def evaluate_dispatch_admission(
    *,
    priority: str,
    pressure_ctx: PressureContext,
    active_background_count: int,
    reuses_idle_resident: bool = False,
    job_id: str = "pending",
    force_queue: bool = False,
) -> AdmissionDecision:
    """Evaluate P0–P4 admission decision through `@ontological_action(admit_or_queue_dispatch)`."""
    contract = _admit_contract()
    l0_limit = max(1, int(pressure_ctx.l0_concurrency_limit))
    l1_p2_limit = max(1, int(pressure_ctx.l1_p2_concurrency_limit))

    @ontological_action(contract)
    def _exec(
        *,
        initiator: Any,
        target: Any,
        priority: str,
        pressure_state: str,
        active_background_count: int,
        concurrency_limit: int,
        reuses_idle_resident: bool,
        force_queue: bool = False,
    ) -> dict[str, Any]:
        _ = (initiator, target, force_queue)
        if priority in DISPATCH_EXEMPT_PRIORITIES:
            return {
                "decision": "admit",
                "reason": "exempt_p0_human_or_channel" if priority == "P0" else "exempt_p1_completed_callback",
                "effective_limit": concurrency_limit,
            }

        if pressure_state == HostResourcePressureLevel.L3_CRITICAL.value:
            return {
                "decision": "queue",
                "reason": "l3_critical_freeze_background",
                "effective_limit": 0,
            }

        if pressure_state == HostResourcePressureLevel.L2_THROTTLE.value:
            return {
                "decision": "queue",
                "reason": "l2_soft_boundary_throttle",
                "effective_limit": 0,
            }

        if pressure_state == HostResourcePressureLevel.L1_WARNING.value:
            if priority in ("P3", "P4"):
                return {
                    "decision": "queue",
                    "reason": f"l1_warning_queue_{priority.lower()}",
                    "effective_limit": l1_p2_limit,
                }
            # P2 under L1: reusing a live idle resident session avoids cold process memory growth
            if reuses_idle_resident:
                return {
                    "decision": "admit",
                    "reason": "l1_reuse_idle_resident_preferred",
                    "effective_limit": l1_p2_limit,
                }
            if active_background_count < l1_p2_limit:
                return {
                    "decision": "admit",
                    "reason": "l1_p2_within_halved_quota",
                    "effective_limit": l1_p2_limit,
                }
            return {
                "decision": "queue",
                "reason": "l1_p2_quota_reached",
                "effective_limit": l1_p2_limit,
            }

        # L0_normal: adaptive steady-state concurrency cap max(3, floor(total_gib / 4))
        if active_background_count < concurrency_limit:
            return {
                "decision": "admit",
                "reason": "l0_within_concurrency_cap",
                "effective_limit": concurrency_limit,
            }
        return {
            "decision": "queue",
            "reason": "l0_concurrency_cap_reached",
            "effective_limit": concurrency_limit,
        }

    raw = _exec(
        initiator=_scheduler_initiator(),
        target=_dispatch_target(job_id),
        priority=str(priority),
        pressure_state=str(pressure_ctx.pressure_state),
        active_background_count=max(0, int(active_background_count)),
        concurrency_limit=l0_limit,
        reuses_idle_resident=bool(reuses_idle_resident),
        force_queue=bool(force_queue),
    )
    return AdmissionDecision(
        decision=str(raw["decision"]),
        priority=str(priority),
        pressure_state=str(pressure_ctx.pressure_state),
        reason=str(raw["reason"]),
        active_background_count=max(0, int(active_background_count)),
        concurrency_limit=int(raw.get("effective_limit", l0_limit)),
        self_memory_ratio=float(pressure_ctx.self_memory_ratio),
        reuses_idle_resident=bool(reuses_idle_resident),
    )


def compute_queue_position_for_job(job_id: str) -> int:
    """Return 1-based queue position of `job_id` ordered by `P2 > P3 > P4` then `queued_at`."""
    from frago.session.async_dispatch import list_queued_dispatch_jobs

    queued = list_queued_dispatch_jobs()
    for idx, job in enumerate(queued, start=1):
        if job.job_id == job_id:
            return idx
    return len(queued) + 1


def dequeue_dispatch_job_contracted(
    *,
    job_id: str,
    priority: str,
    prior_state: str,
    pressure_state: str,
    active_background_count: int,
    transition_fn: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """Execute queued -> running state transition guarded by `@ontological_action(dequeue_dispatch_run)`."""
    contract = _dequeue_contract()

    @ontological_action(contract)
    def _exec(
        *,
        initiator: Any,
        target: Any,
        job_id: str,
        priority: str,
        prior_state: str,
        pressure_state: str,
        active_background_count: int,
    ) -> dict[str, Any]:
        _ = (initiator, target, job_id, priority, prior_state, pressure_state, active_background_count)
        return transition_fn()

    return _exec(
        initiator=_scheduler_initiator(),
        target=_dispatch_target(job_id),
        job_id=str(job_id),
        priority=str(priority),
        prior_state=str(prior_state),
        pressure_state=str(pressure_state),
        active_background_count=max(0, int(active_background_count)),
    )


def select_and_dequeue_ready_dispatches(
    *,
    pressure_ctx: PressureContext | None = None,
    active_background_count: int | None = None,
    extra_active_schedules: int = 0,
    max_dequeue: int = 8,
) -> list[Any]:
    """Select eligible `status == 'queued'` dispatch jobs in `P2 > P3 > P4` FIFO order and transition to `running`.

    Enforces:
    - L3_critical: 0 dequeued (frozen).
    - L2_throttle: anti-starvation floor — only when `active_background_count == 0` AND
      `memory_trending_down` (or self_memory_ratio < 0.70 with zero active background),
      dequeue at most 1 highest-priority job serially.
    - L1_warning: dequeue P2 only up to halved quota `l1_p2_concurrency_limit` (or idle-resident reuse).
    - L0_normal: dequeue `P2 > P3 > P4` up to `l0_concurrency_limit`.
    """
    from frago.file_guard import locked_file
    from frago.session.async_dispatch import (
        _utc_now,
        dispatch_store_dir,
        list_queued_dispatch_jobs,
        load_dispatch_job,
        notify_dispatch_updated,
        save_dispatch_job,
    )

    ctx = pressure_ctx if pressure_ctx is not None else resolve_current_pressure_context()
    state = ctx.pressure_state
    if state == HostResourcePressureLevel.L3_CRITICAL.value:
        return []

    queued_jobs = list_queued_dispatch_jobs()
    if not queued_jobs:
        return []

    active = (
        int(active_background_count)
        if active_background_count is not None
        else count_active_background_runs(extra_active_schedules=extra_active_schedules)
    )

    dequeued: list[Any] = []
    for cand in queued_jobs:
        if len(dequeued) >= max(1, int(max_dequeue)):
            break
        prio = str(getattr(cand, "admission_priority", None) or "P2").strip()
        if prio not in DISPATCH_CONTROLLED_PRIORITIES:
            prio = "P2"

        if state == HostResourcePressureLevel.L2_THROTTLE.value:
            # Anti-starvation floor: only when active == 0 AND memory is trending down
            if active > 0:
                break
            if not ctx.memory_trending_down:
                break
        elif state == HostResourcePressureLevel.L1_WARNING.value:
            if prio != "P2":
                continue
            if active >= ctx.l1_p2_concurrency_limit:
                break
        else:
            # L0_normal
            if active >= ctx.l0_concurrency_limit:
                break

        job_path = dispatch_store_dir() / f"{cand.job_id}.json"
        promoted_box: list[Any] = []
        with locked_file(job_path, timeout_s=2.0):
            disk_job = load_dispatch_job(job_path)
            if disk_job is None or disk_job.status != "queued":
                continue

            def _commit(j: Any = disk_job) -> dict[str, Any]:
                now_iso = _utc_now()
                j.status = "running"
                j.dequeued_at = now_iso
                j.started_at = time.time()
                j.queue_position = None
                save_dispatch_job(j)
                return {"state": "running", "job_id": j.job_id, "dequeued_at": now_iso}

            dequeue_dispatch_job_contracted(
                job_id=disk_job.job_id,
                priority=prio,
                prior_state=disk_job.status,
                pressure_state=state,
                active_background_count=active,
                transition_fn=_commit,
            )
            promoted_box.append(disk_job)

        if promoted_box:
            job = promoted_box[0]
            active += 1
            dequeued.append(job)
            with contextlib.suppress(Exception):
                notify_dispatch_updated(job.caller_session_id, job_id=job.job_id)
            if state == HostResourcePressureLevel.L2_THROTTLE.value:
                # Serial floor: never release more than 1 job in L2
                break

    return dequeued


def can_dequeue_schedule_item(
    *,
    pressure_ctx: PressureContext,
    active_background_count: int,
    has_higher_priority_queued_dispatches: bool = False,
) -> bool:
    """Return True if a queued P4 schedule item is eligible to dequeue right now."""
    state = pressure_ctx.pressure_state
    if state == HostResourcePressureLevel.L3_CRITICAL.value:
        return False
    if state == HostResourcePressureLevel.L1_WARNING.value:
        return False
    if has_higher_priority_queued_dispatches:
        return False
    if state == HostResourcePressureLevel.L2_THROTTLE.value:
        return active_background_count == 0 and pressure_ctx.memory_trending_down
    # L0_normal
    return active_background_count < pressure_ctx.l0_concurrency_limit
