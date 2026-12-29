"""Host resource pressure state machine (L0-L3) with hysteresis debounce & 5s monitor loop.

Rules (PM-RELEASE-20261229-RESOURCE-BOUNDARY-P1P2-1):
- 5-second sampling cadence (`sample_interval_s = 5.0`).
- Escalation hysteresis: 2 consecutive samples above threshold (10s).
- De-escalation hysteresis:
  - L1 -> L0: self < 45% AND host normal for 6 consecutive samples (30s).
  - L2 -> L1/L0: self < 52% for 6 consecutive samples (30s).
  - L3 -> L2/L1/L0: self < 60% AND host not critical for 9 consecutive samples (45s).
- Host-wide pressure collaboration (locked by user):
  Swap >= 80% OR free <= 20% promotes to at least L1_warning even when Frago self < 50%.
- Deduplicated L3 alert: emits at most once per L3 episode (respecting cooldown).
- Persistence: written directly to the single-source-of-truth ontology SQLite store
  (`session-ontology.db` table `host_resource_pressure_state`), NEVER a sidecar JSON file.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from frago.ontology.runtime import (
    HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS,
    HostResourcePressureLevel,
)
from frago.resource_boundary.memory_meter import HostMemorySnapshot, sample_host_memory

logger = logging.getLogger(__name__)

_LEVEL_RANK: dict[str, int] = {
    HostResourcePressureLevel.L0_NORMAL.value: 0,
    HostResourcePressureLevel.L1_WARNING.value: 1,
    HostResourcePressureLevel.L2_THROTTLE.value: 2,
    HostResourcePressureLevel.L3_CRITICAL.value: 3,
}


@dataclass(frozen=True)
class PressureTransitionResult:
    """Outcome of feeding one `HostMemorySnapshot` into `HostPressureStateMachine`."""

    pressure_state: str
    previous_state: str
    changed: bool
    raw_target_state: str
    escalation_streak: int
    deescalation_streak: int
    should_emit_l3_alert: bool
    memory_trending_down: bool
    snapshot: HostMemorySnapshot


class HostPressureStateMachine:
    """Deterministic L0-L3 pressure state machine with asymmetric hysteresis."""

    def __init__(
        self,
        *,
        initial_state: str = HostResourcePressureLevel.L0_NORMAL.value,
        l1_enter: float | None = None,
        l1_exit: float | None = None,
        l2_enter: float | None = None,
        l2_exit: float | None = None,
        l3_enter: float | None = None,
        l3_exit: float | None = None,
        escalation_samples: int | None = None,
        deescalation_samples: int | None = None,
        l3_deescalation_samples: int | None = None,
        l3_alert_cooldown_s: float = 1800.0,
    ) -> None:
        d = HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS
        self._state: str = (
            initial_state
            if initial_state in _LEVEL_RANK
            else HostResourcePressureLevel.L0_NORMAL.value
        )
        self.l1_enter = float(l1_enter if l1_enter is not None else d.get("l1_enter_ratio", 0.50))
        self.l1_exit = float(l1_exit if l1_exit is not None else d.get("l1_exit_ratio", 0.45))
        self.l2_enter = float(l2_enter if l2_enter is not None else d.get("l2_enter_ratio", 0.60))
        self.l2_exit = float(l2_exit if l2_exit is not None else d.get("l2_exit_ratio", 0.52))
        self.l3_enter = float(l3_enter if l3_enter is not None else d.get("l3_enter_ratio", 0.75))
        self.l3_exit = float(l3_exit if l3_exit is not None else d.get("l3_exit_ratio", 0.60))
        self.escalation_samples = max(
            1,
            int(
                escalation_samples
                if escalation_samples is not None
                else d.get("escalation_consecutive_samples", 2)
            ),
        )
        self.deescalation_samples = max(
            1,
            int(
                deescalation_samples
                if deescalation_samples is not None
                else d.get("deescalation_consecutive_samples", 6)
            ),
        )
        self.l3_deescalation_samples = max(
            1,
            int(
                l3_deescalation_samples
                if l3_deescalation_samples is not None
                else d.get("l3_deescalation_consecutive_samples", 9)
            ),
        )
        self.l3_alert_cooldown_s = float(l3_alert_cooldown_s)

        self._escalation_streak: int = 0
        self._escalation_min_rank: int | None = None
        self._deescalation_streak: int = 0
        self._prev_self_ratio: float | None = None
        self._last_l3_alert_ts: float | None = None
        self._l3_alerted_in_episode: bool = False
        self._last_snapshot: HostMemorySnapshot | None = None

    @property
    def state(self) -> str:
        return self._state

    @property
    def last_snapshot(self) -> HostMemorySnapshot | None:
        return self._last_snapshot

    @property
    def prev_self_ratio(self) -> float | None:
        return self._prev_self_ratio

    def classify_raw_target(self, snap: HostMemorySnapshot) -> str:
        ratio = snap.frago_self_ratio
        if ratio >= self.l3_enter or snap.host_pressure_critical:
            return HostResourcePressureLevel.L3_CRITICAL.value
        if ratio >= self.l2_enter:
            return HostResourcePressureLevel.L2_THROTTLE.value
        if ratio >= self.l1_enter or snap.host_pressure_warning:
            return HostResourcePressureLevel.L1_WARNING.value
        return HostResourcePressureLevel.L0_NORMAL.value

    def _recovery_satisfied(self, snap: HostMemorySnapshot) -> tuple[bool, int, str]:
        """Check whether `snap` satisfies the recovery line of current state.

        Returns `(satisfied, required_samples, target_lower_state)`.
        """
        ratio = snap.frago_self_ratio
        if self._state == HostResourcePressureLevel.L3_CRITICAL.value:
            if ratio < self.l3_exit and not snap.host_pressure_critical:
                if ratio >= self.l2_exit:
                    target = HostResourcePressureLevel.L2_THROTTLE.value
                elif ratio >= self.l1_exit or snap.host_pressure_warning:
                    target = HostResourcePressureLevel.L1_WARNING.value
                else:
                    target = HostResourcePressureLevel.L0_NORMAL.value
                return True, self.l3_deescalation_samples, target
            return False, self.l3_deescalation_samples, self._state

        if self._state == HostResourcePressureLevel.L2_THROTTLE.value:
            if ratio < self.l2_exit and not snap.host_pressure_critical:
                if ratio >= self.l1_exit or snap.host_pressure_warning:
                    target = HostResourcePressureLevel.L1_WARNING.value
                else:
                    target = HostResourcePressureLevel.L0_NORMAL.value
                return True, self.deescalation_samples, target
            return False, self.deescalation_samples, self._state

        if self._state == HostResourcePressureLevel.L1_WARNING.value:
            if ratio < self.l1_exit and not snap.host_pressure_warning and not snap.host_pressure_critical:
                return True, self.deescalation_samples, HostResourcePressureLevel.L0_NORMAL.value
            return False, self.deescalation_samples, self._state

        return False, self.deescalation_samples, HostResourcePressureLevel.L0_NORMAL.value

    def step(self, snap: HostMemorySnapshot) -> PressureTransitionResult:
        prev_state = self._state
        cur_rank = _LEVEL_RANK[self._state]
        raw_target = self.classify_raw_target(snap)
        raw_rank = _LEVEL_RANK[raw_target]

        memory_trending_down = (
            self._prev_self_ratio is not None and snap.frago_self_ratio < self._prev_self_ratio
        )

        if raw_rank > cur_rank:
            self._deescalation_streak = 0
            self._escalation_streak += 1
            if self._escalation_min_rank is None:
                self._escalation_min_rank = raw_rank
            else:
                self._escalation_min_rank = min(self._escalation_min_rank, raw_rank)
            if self._escalation_streak >= self.escalation_samples:
                new_rank = self._escalation_min_rank
                for lvl, r in _LEVEL_RANK.items():
                    if r == new_rank:
                        self._state = lvl
                        break
                self._escalation_streak = 0
                self._escalation_min_rank = None
        else:
            self._escalation_streak = 0
            self._escalation_min_rank = None
            satisfied, req_samples, lower_target = self._recovery_satisfied(snap)
            if satisfied and _LEVEL_RANK[lower_target] < cur_rank:
                self._deescalation_streak += 1
                if self._deescalation_streak >= req_samples:
                    self._state = lower_target
                    self._deescalation_streak = 0
            else:
                self._deescalation_streak = 0

        changed = self._state != prev_state
        should_emit_l3_alert = False
        if self._state == HostResourcePressureLevel.L3_CRITICAL.value:
            if not self._l3_alerted_in_episode:
                now = snap.sampled_at
                if (
                    self._last_l3_alert_ts is None
                    or (now - self._last_l3_alert_ts) >= self.l3_alert_cooldown_s
                ):
                    should_emit_l3_alert = True
                    self._last_l3_alert_ts = now
                    self._l3_alerted_in_episode = True
        else:
            self._l3_alerted_in_episode = False

        self._prev_self_ratio = snap.frago_self_ratio
        self._last_snapshot = snap
        return PressureTransitionResult(
            pressure_state=self._state,
            previous_state=prev_state,
            changed=changed,
            raw_target_state=raw_target,
            escalation_streak=self._escalation_streak,
            deescalation_streak=self._deescalation_streak,
            should_emit_l3_alert=should_emit_l3_alert,
            memory_trending_down=memory_trending_down,
            snapshot=snap,
        )


def _persist_pressure_state_to_ontology_store(
    res: PressureTransitionResult,
    *,
    machine_id: str = "local",
    store: Any | None = None,
) -> None:
    """Persist current `HostResourcePressureState` (~R) into the single ontology SQLite DB."""
    try:
        from frago.session.store import get_default_session_store

        st = store if store is not None else get_default_session_store()
        if hasattr(st, "upsert_host_resource_pressure_state"):
            snap = res.snapshot
            st.upsert_host_resource_pressure_state(
                machine_id=machine_id,
                pressure_state=res.pressure_state,
                self_memory_bytes=snap.frago_self_bytes,
                total_memory_bytes=snap.total_memory_bytes,
                self_memory_ratio=snap.frago_self_ratio,
                external_driven_bytes=snap.external_driven_bytes,
                host_free_ratio=snap.host_free_ratio,
                host_swap_used_ratio=snap.host_swap_used_ratio,
                host_pressure_warning=snap.host_pressure_warning,
                host_pressure_critical=snap.host_pressure_critical,
                l0_concurrency_limit=snap.l0_concurrency_limit,
                cft_browser_bytes=snap.cft_browser_bytes,
                memory_trending_down=res.memory_trending_down,
                breakdown=snap.to_dict(),
                updated_at_ms=int(snap.sampled_at * 1000),
            )
    except Exception:
        logger.debug("Failed persisting HostResourcePressureState to ontology store", exc_info=True)


def read_persisted_pressure_state(
    *,
    machine_id: str = "local",
    max_age_s: float = 30.0,
    store: Any | None = None,
) -> dict[str, Any] | None:
    """Read fresh `HostResourcePressureState` (~R) from ontology SQLite store (zero sidecar files)."""
    try:
        from frago.session.store import get_default_session_store

        st = store if store is not None else get_default_session_store()
        if not hasattr(st, "get_host_resource_pressure_state"):
            return None
        row = st.get_host_resource_pressure_state(machine_id=machine_id)
        if not row:
            return None
        updated_ms = int(row.get("updated_at_ms") or 0)
        if max_age_s > 0 and updated_ms > 0:
            age_s = (time.time() * 1000.0 - updated_ms) / 1000.0
            if age_s > max_age_s:
                return None
        return row
    except Exception:
        return None


class HostResourceMonitorService:
    """Server-side 5s sampling daemon governing pressure transitions, browser sleep, and queue wakeup."""

    _instance: HostResourceMonitorService | None = None
    _lock = threading.Lock()

    def __init__(
        self,
        *,
        sample_interval_s: float | None = None,
        machine_id: str = "local",
        sampler: Callable[[], HostMemorySnapshot] | None = None,
        store: Any | None = None,
        alert_fn: Callable[[str], None] | None = None,
    ) -> None:
        default_interval = float(
            HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS.get("sample_interval_s", 5.0)
        )
        env_interval = os.environ.get("FRAGO_RESOURCE_SAMPLE_INTERVAL_S", "").strip()
        if sample_interval_s is not None:
            self.sample_interval_s = max(0.05, float(sample_interval_s))
        elif env_interval:
            try:
                self.sample_interval_s = max(0.05, float(env_interval))
            except ValueError:
                self.sample_interval_s = default_interval
        else:
            self.sample_interval_s = default_interval

        self.machine_id = machine_id
        self._sampler = sampler or sample_host_memory
        self._store = store
        self._alert_fn = alert_fn
        self._sm = HostPressureStateMachine()
        self._last_result: PressureTransitionResult | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._on_tick_hooks: list[Callable[[PressureTransitionResult], Any]] = []

    @classmethod
    def get_instance(cls) -> HostResourceMonitorService:
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        with cls._lock:
            cls._instance = None

    @property
    def state_machine(self) -> HostPressureStateMachine:
        return self._sm

    @property
    def current_state(self) -> str:
        return self._sm.state

    @property
    def last_result(self) -> PressureTransitionResult | None:
        return self._last_result

    def register_tick_hook(self, hook: Callable[[PressureTransitionResult], Any]) -> None:
        if hook not in self._on_tick_hooks:
            self._on_tick_hooks.append(hook)

    def _emit_l3_alert(self, res: PressureTransitionResult) -> None:
        snap = res.snapshot
        text = (
            f"⚠️ Frago 资源边界进入 L3 临界自保\n"
            f"自身物理足迹：{snap.frago_self_gib:.2f} / {snap.total_memory_gib:.2f} GiB "
            f"（{snap.frago_self_ratio * 100:.1f}%，软上限 60%）；"
            f"整机可用：{snap.host_free_ratio * 100:.1f}%，交换区：{snap.host_swap_used_ratio * 100:.1f}%。\n"
            f"已冻结全部后台出队（人类会话与通道 P0 及已完工回执 P1 保持直通），"
            f"系统绝不强杀忙碌会话；如需快速降压请视情况收尾长跑任务。"
        )
        if self._alert_fn is not None:
            with contextlib.suppress(Exception):
                self._alert_fn(text)
            return
        with contextlib.suppress(Exception):
            from frago.server.services import session_watchdog

            session_watchdog._notify(text)

    def sample_once_sync(self) -> PressureTransitionResult:
        snap = self._sampler()
        res = self._sm.step(snap)
        self._last_result = res
        _persist_pressure_state_to_ontology_store(
            res,
            machine_id=self.machine_id,
            store=self._store,
        )
        if res.changed:
            logger.info(
                "[resource-boundary] HostResourcePressureState: %s -> %s "
                "(self=%.1f%% %.2f/%.2f GiB, free=%.1f%%, swap=%.1f%%)",
                res.previous_state,
                res.pressure_state,
                snap.frago_self_ratio * 100.0,
                snap.frago_self_gib,
                snap.total_memory_gib,
                snap.host_free_ratio * 100.0,
                snap.host_swap_used_ratio * 100.0,
            )
        if res.should_emit_l3_alert:
            self._emit_l3_alert(res)
        return res

    async def tick_once(self) -> PressureTransitionResult:
        res = await asyncio.to_thread(self.sample_once_sync)
        # Trigger managed CfT browser idle sleep under L2/L3
        if res.pressure_state in (
            HostResourcePressureLevel.L2_THROTTLE.value,
            HostResourcePressureLevel.L3_CRITICAL.value,
        ):
            try:
                from frago.resource_boundary.browser_sleep import maybe_sleep_idle_managed_cft

                await asyncio.to_thread(
                    maybe_sleep_idle_managed_cft,
                    pressure_state=res.pressure_state,
                )
            except Exception:
                logger.debug("Managed CfT idle sleep tick failed", exc_info=True)

        # Invoke registered hooks (e.g., queue wakeup & reclaim acceleration)
        for hook in list(self._on_tick_hooks):
            try:
                ret = hook(res)
                if asyncio.iscoroutine(ret):
                    await ret
            except Exception:
                logger.debug("Resource monitor tick hook failed", exc_info=True)
        return res

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        # Prime one initial reading immediately so admission has live state on boot
        with contextlib.suppress(Exception):
            await asyncio.to_thread(self.sample_once_sync)
        self._task = asyncio.create_task(self._loop(), name="host-resource-monitor")
        logger.info(
            "HostResourceMonitorService started (interval=%.1fs, state=%s)",
            self.sample_interval_s,
            self._sm.state,
        )

    async def stop(self) -> None:
        if self._task is None or self._task.done():
            self._task = None
            return
        self._stop_event.set()
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None
        logger.info("HostResourceMonitorService stopped")

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.sample_interval_s)
                break
            try:
                await self.tick_once()
            except Exception:
                logger.warning("HostResourceMonitorService tick failed", exc_info=True)
