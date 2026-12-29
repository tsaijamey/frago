"""Host Resource Boundary Management (PM-RELEASE-20261229-RESOURCE-BOUNDARY-P1P2-1).

Provides:
1. Cross-platform memory accounting (`phys_footprint` on macOS, PSS+Swap on Linux,
   Private Working Set on Windows) with process-lineage attribution and external
   tool subtree truncation.
2. L0-L3 pressure state machine with hysteresis debounce (5s cadence, 2-sample
   escalation, 6-sample/30s de-escalation, 9-sample/45s L3 de-escalation) and
   host-wide pressure collaboration (Swap >= 80% or free <= 20% -> L1).
3. P0-P4 admission control, persistent cross-session dispatch queue (`[queued]`),
   and `@ontological_action` guarded admission/dequeue/sleep actions.
4. Managed `Chrome for Testing` idle sleep (L2 >= 3m, L3 immediate) while strictly
   excluding user daily browsers.
"""

from __future__ import annotations

from frago.resource_boundary.admission import (
    PRIORITY_RANK,
    SYSTEM_SELF_PROTECT_RECIPES,
    AdmissionDecision,
    PressureContext,
    can_dequeue_schedule_item,
    classify_admission_priority,
    compute_queue_position_for_job,
    count_active_background_runs,
    dequeue_dispatch_job_contracted,
    evaluate_dispatch_admission,
    infer_caller_dispatch_depth,
    is_system_self_protect_schedule,
    resolve_current_pressure_context,
    select_and_dequeue_ready_dispatches,
)
from frago.resource_boundary.browser_sleep import (
    ManagedBrowserProbe,
    ensure_managed_cft_awake,
    is_managed_cft_profile_dir,
    maybe_sleep_idle_managed_cft,
    probe_managed_cft_activity,
    sleep_idle_managed_cft,
    was_managed_cft_recently_slept,
)
from frago.resource_boundary.memory_meter import (
    HostMemorySnapshot,
    MemoryCategoryBreakdown,
    ProcessRecord,
    classify_process_snapshot,
    get_process_memory_bytes,
    sample_host_memory,
)
from frago.resource_boundary.pressure_monitor import (
    HostPressureStateMachine,
    HostResourceMonitorService,
    PressureTransitionResult,
    read_persisted_pressure_state,
)

__all__ = [
    "PRIORITY_RANK",
    "SYSTEM_SELF_PROTECT_RECIPES",
    "AdmissionDecision",
    "HostMemorySnapshot",
    "HostPressureStateMachine",
    "HostResourceMonitorService",
    "ManagedBrowserProbe",
    "MemoryCategoryBreakdown",
    "PressureContext",
    "PressureTransitionResult",
    "ProcessRecord",
    "can_dequeue_schedule_item",
    "classify_admission_priority",
    "classify_process_snapshot",
    "compute_queue_position_for_job",
    "count_active_background_runs",
    "dequeue_dispatch_job_contracted",
    "ensure_managed_cft_awake",
    "evaluate_dispatch_admission",
    "get_process_memory_bytes",
    "infer_caller_dispatch_depth",
    "is_managed_cft_profile_dir",
    "is_system_self_protect_schedule",
    "maybe_sleep_idle_managed_cft",
    "probe_managed_cft_activity",
    "read_persisted_pressure_state",
    "resolve_current_pressure_context",
    "sample_host_memory",
    "select_and_dequeue_ready_dispatches",
    "sleep_idle_managed_cft",
    "was_managed_cft_recently_slept",
]
