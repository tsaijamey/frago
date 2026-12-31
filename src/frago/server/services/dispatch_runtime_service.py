"""Server-side single event-loop runtime for `async_dispatch` (Phase 2 baseline slimming).

Replaces per-dispatch independent Python watcher subprocesses (`python -m frago.session.async_dispatch`,
which previously consumed ~400 MiB phys_footprint each = 5.19 GiB across 13 dispatches)
with lightweight `asyncio.Task` coroutines hosted inside the single server event loop.

Key guarantees (PM-RELEASE-20261229-RESOURCE-BOUNDARY-P1P2-1):
1. Zero independent watcher subprocesses when the server runtime is active.
2. Full lifecycle in-loop: `queued -> running -> awaiting_callback_delivery -> callback_delivered`.
3. Never mutates global `os.environ` of the server process (thread-safe concurrent dispatches).
4. P1 completed callbacks are ALWAYS exempt from L1-L3 throttling and delivered with top priority.
5. Cross-restart recovery: on server startup, automatically resumes queued dispatches,
   salvages or monitors in-flight dispatches without double execution, and drains pending P1 callbacks
   idempotently (zero loss, zero duplicate delivery).
6. Preserves all `DispatchRunProcess` and `CallbackDeliveryProcess` ontological action contracts.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from frago.file_guard import locked_file
from frago.resource_boundary.admission import (
    PressureContext,
    select_and_dequeue_ready_dispatches,
)
from frago.session import async_dispatch

logger = logging.getLogger(__name__)

DEFAULT_SWEEP_INTERVAL_S = 2.0
DEFAULT_CASCADE_POLL_INTERVAL_S = 0.5
DEFAULT_RESTART_MONITOR_POLL_S = 1.0


class AsyncDispatchRuntimeService:
    """Single-process event-loop supervisor hosting all active `DispatchRunProcess` coroutines."""

    _instance: AsyncDispatchRuntimeService | None = None
    _lock = threading.Lock()

    def __init__(
        self,
        *,
        sweep_interval_s: float = DEFAULT_SWEEP_INTERVAL_S,
        turn_runner: Callable[[async_dispatch.AsyncDispatchJob], tuple[int, str, str]] | None = None,
        callback_deliverer: Callable[[async_dispatch.AsyncDispatchJob], bool] | None = None,
    ) -> None:
        self.sweep_interval_s = max(0.05, float(sweep_interval_s))
        self._turn_runner = turn_runner
        self._callback_deliverer = callback_deliverer
        self._loop: asyncio.AbstractEventLoop | None = None
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._drain_tasks: set[asyncio.Task[Any]] = set()
        self._sweep_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._server_pid = os.getpid()
        self._server_started_at = (
            async_dispatch._get_process_start_time(self._server_pid) or time.time()
        )
        self._running = False
        self._spawned_subprocess_count = 0

    @classmethod
    def get_instance(cls) -> AsyncDispatchRuntimeService:
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        with cls._lock:
            cls._instance = None

    @classmethod
    def is_active_runtime(cls) -> bool:
        inst = cls._instance
        return bool(inst is not None and inst._running and inst._loop is not None and not inst._loop.is_closed())

    @classmethod
    def is_job_hosted(cls, job_id: str) -> bool:
        inst = cls._instance
        if inst is None or not inst._running:
            return False
        t = inst._tasks.get(str(job_id or "").strip())
        return bool(t is not None and not t.done())

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def hosted_job_ids(self) -> list[str]:
        return sorted(jid for jid, t in self._tasks.items() if not t.done())

    @property
    def hosted_task_count(self) -> int:
        return sum(1 for t in self._tasks.values() if not t.done())

    @property
    def spawned_subprocess_count(self) -> int:
        return self._spawned_subprocess_count

    async def start(self) -> None:
        if self._running:
            return
        self._loop = asyncio.get_running_loop()
        self._stop_event.clear()
        self._running = True
        self._server_pid = os.getpid()
        self._server_started_at = (
            async_dispatch._get_process_start_time(self._server_pid) or time.time()
        )
        await self.recover_on_startup()
        self._sweep_task = asyncio.create_task(self._sweep_loop(), name="async-dispatch-runtime-sweep")
        logger.info(
            "AsyncDispatchRuntimeService started in server event loop (pid=%d, hosted=%d)",
            self._server_pid,
            self.hosted_task_count,
        )

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._stop_event.set()
        if self._sweep_task is not None and not self._sweep_task.done():
            self._sweep_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sweep_task
        self._sweep_task = None
        active = [t for t in self._tasks.values() if not t.done()]
        active.extend(t for t in self._drain_tasks if not t.done())
        for t in active:
            t.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        self._tasks.clear()
        self._drain_tasks.clear()
        logger.info("AsyncDispatchRuntimeService stopped")

    def submit_job(self, job_id: str) -> bool:
        """Schedule `job_id` onto the server event loop (thread-safe & idempotent)."""
        clean_id = str(job_id or "").strip()
        if not clean_id or not self._running or self._loop is None or self._loop.is_closed():
            return False

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is self._loop:
            return self._submit_job_on_loop(clean_id)

        self._loop.call_soon_threadsafe(self._submit_job_on_loop, clean_id)
        return True

    def _submit_job_on_loop(self, job_id: str) -> bool:
        if not self._running or self._loop is None or self._loop.is_closed():
            return False
        existing = self._tasks.get(job_id)
        if existing is not None and not existing.done():
            return True
        task = self._loop.create_task(
            self._run_job_coroutine(job_id),
            name=f"dispatch-run-{job_id}",
        )
        self._tasks[job_id] = task
        task.add_done_callback(lambda _t, jid=job_id: self._on_task_done(jid))
        return True

    def _on_task_done(self, job_id: str) -> None:
        self._tasks.pop(job_id, None)
        if self._running and self._loop is not None and not self._loop.is_closed():
            t = self._loop.create_task(self.drain_queued_dispatches())
            self._drain_tasks.add(t)
            t.add_done_callback(self._drain_tasks.discard)

    async def drain_queued_dispatches(
        self,
        *,
        pressure_ctx: PressureContext | None = None,
    ) -> list[str]:
        """Dequeue eligible `status == 'queued'` dispatches via `@ontological_action` and host in loop."""
        if not self._running:
            return []
        promoted = await asyncio.to_thread(
            select_and_dequeue_ready_dispatches,
            pressure_ctx=pressure_ctx,
        )
        launched: list[str] = []
        for job in promoted:
            if self.submit_job(job.job_id):
                launched.append(job.job_id)
        return launched

    async def recover_on_startup(self) -> dict[str, list[str]]:
        """Recover persistent dispatches across server restart without double execution or dropped callbacks."""
        summary: dict[str, list[str]] = {
            "salvaged_to_delivery": [],
            "resumed_monitoring": [],
            "resumed_execution": [],
            "triggered_delivery": [],
            "dequeued": [],
        }
        active_jobs = await asyncio.to_thread(
            async_dispatch.list_dispatch_jobs,
            active_only=True,
            _reconcile=False,
        )
        callers_needing_delivery: set[str] = set()

        for job in active_jobs:
            st = (job.status or "").strip().lower()
            ds = (getattr(job, "delivery_state", "queued") or "queued").strip().lower()
            if st in ("completed", "failed", "superseded", "cancelled") or ds == "delivered":
                continue
            if st == "queued":
                continue

            if st == "delivering" or getattr(job, "execution_completed_at", None):
                if job.caller_session_id:
                    callers_needing_delivery.add(job.caller_session_id)
                    summary["triggered_delivery"].append(job.job_id)
                continue

            if st in ("pending", "running"):
                # Already hosted by another still-alive subprocess watcher -> leave undisturbed
                if (
                    getattr(job, "watcher_mode", None) != "server_loop"
                    and job.watcher_pid
                    and job.watcher_pid != self._server_pid
                    and async_dispatch._is_watcher_alive(job)
                ):
                    continue

                # 1. If target already produced final output before restart, salvage directly to P1 delivery
                job_path = async_dispatch.dispatch_store_dir() / f"{job.job_id}.json"
                salvaged = await asyncio.to_thread(self._try_salvage_locked, job_path)
                if salvaged:
                    summary["salvaged_to_delivery"].append(job.job_id)
                    if job.caller_session_id:
                        callers_needing_delivery.add(job.caller_session_id)
                    continue

                # 2. If target session is still alive mid-turn across restart, monitor completion without re-running
                target_alive = await asyncio.to_thread(
                    async_dispatch._is_target_session_alive, job.target_session_id
                )
                if target_alive and getattr(job, "watcher_pid", None):
                    if self._loop is not None and not self._loop.is_closed():
                        t = self._loop.create_task(
                            self._monitor_existing_inflight_job(job.job_id),
                            name=f"dispatch-recover-{job.job_id}",
                        )
                        self._tasks[job.job_id] = t
                        t.add_done_callback(lambda _t, jid=job.job_id: self._on_task_done(jid))
                        summary["resumed_monitoring"].append(job.job_id)
                    continue

                # 3. Never started executing (no watcher_pid yet) -> host and execute in event loop
                if not getattr(job, "watcher_pid", None) and self.submit_job(job.job_id):
                    summary["resumed_execution"].append(job.job_id)

        # P1 priority closeout for all recovered pending callbacks (NEVER throttled by L1-L3)
        for caller_sid in sorted(callers_needing_delivery):
            await asyncio.to_thread(self._deliver_p1_callbacks_for_caller, caller_sid)

        # Also attempt to dequeue any queued jobs if current pressure permits
        summary["dequeued"] = await self.drain_queued_dispatches()
        return summary

    def _try_salvage_locked(self, job_path: Any) -> bool:
        with locked_file(job_path, timeout_s=1.0):
            disk_job = async_dispatch.load_dispatch_job(job_path)
            if disk_job is None or disk_job.status not in ("pending", "running"):
                return False
            return bool(async_dispatch._try_salvage_completed_orphan_target(disk_job))

    def _deliver_p1_callbacks_for_caller(self, caller_session_id: str) -> None:
        """Deliver completed P1 callbacks immediately (exempt from L1-L3 throttling)."""
        if self._callback_deliverer is not None:
            for job in async_dispatch.list_callback_inbox_jobs(
                caller_session_id,
                states=("queued", "delivering"),
            ):
                self._deliver_single_job_p1(job)
            return
        with contextlib.suppress(Exception):
            from frago.server.services import callback_inbox_dispatcher

            callback_inbox_dispatcher.try_deliver_callback_inbox(
                caller_session_id,
                debounce_ms=0,
            )

    def _deliver_single_job_p1(self, job: async_dispatch.AsyncDispatchJob) -> bool:
        """Deliver one completed job's P1 callback idempotently under ontological contracts."""
        job_disk_path = async_dispatch.dispatch_store_dir() / f"{job.job_id}.json"

        # Fast idempotency check: if already delivered on disk, never double-deliver
        cur = async_dispatch.load_dispatch_job(job_disk_path)
        if cur is not None and (
            cur.delivery_state == "delivered" or cur.status in ("completed", "superseded", "cancelled")
        ):
            return cur.delivery_state == "delivered"

        delivered = False
        delivery_err: str | None = None
        delivery_exc: BaseException | None = None
        try:
            if self._callback_deliverer is not None:
                delivered = bool(self._callback_deliverer(job))
            else:
                callback_prompt = async_dispatch.format_callback_prompt(job)
                delivered = async_dispatch.deliver_callback_to_session(
                    job.caller_session_id,
                    callback_prompt,
                    job_id=job.job_id,
                    cwd_hint=job.caller_cwd,
                )
        except Exception as exc:  # noqa: BLE001
            delivered = False
            delivery_exc = exc
            delivery_err = str(exc)

        with locked_file(job_disk_path):
            cur_job = async_dispatch.load_dispatch_job(job_disk_path) or job
            if cur_job.status == "superseded":
                return False
            if delivered or cur_job.delivery_state == "delivered":
                async_dispatch._converge_job_to_delivered_locked(
                    job.job_id,
                    exit_code=cur_job.exit_code,
                    allow_from_failed_reason="Confirmed delivered by server event-loop runtime",
                )
                async_dispatch._refresh_caller_callback_index(cur_job.caller_session_id)
                return True

            receipt = async_dispatch._read_caller_queue_receipt(cur_job.caller_session_id)
            delivered_jobs = {str(j) for j in (receipt.get("delivered_job_ids") or []) if j}
            if cur_job.job_id in delivered_jobs:
                async_dispatch._converge_job_to_delivered_locked(
                    job.job_id,
                    exit_code=cur_job.exit_code,
                    allow_from_failed_reason="Confirmed delivered in caller receipt",
                )
                async_dispatch._refresh_caller_callback_index(cur_job.caller_session_id)
                return True

            if (
                cur_job.delivery_state == "queued"
                and (delivery_exc is not None or delivery_err is not None)
                and async_dispatch._is_transient_delivery_error(delivery_exc, delivery_err)
            ):
                attempts = int(getattr(cur_job, "delivery_attempts", 0) or 0)
                retry_at = async_dispatch._compute_next_retry_at(attempts)
                async_dispatch.record_callback_delivery_outcome(
                    cur_job.job_id,
                    from_state="queued",
                    to_state="delivering",
                    prior_delivery_state=cur_job.delivery_state,
                )
                reloaded = async_dispatch.load_dispatch_job(job_disk_path) or cur_job
                if reloaded.delivery_state == "delivering":
                    async_dispatch.record_callback_delivery_outcome(
                        cur_job.job_id,
                        from_state="delivering",
                        to_state="queued",
                        reason=delivery_err or "Transient server-loop delivery failure",
                        prior_delivery_state=reloaded.delivery_state,
                        failure_kind="transient",
                        next_retry_at=retry_at,
                    )
            async_dispatch.register_active_callback_caller(cur_job.caller_session_id)
        return False

    async def _wait_for_pending_child_dispatches_async(
        self,
        job: async_dispatch.AsyncDispatchJob,
        *,
        poll_interval_s: float = DEFAULT_CASCADE_POLL_INTERVAL_S,
    ) -> str | None:
        """Pure-coroutine multi-hop barrier (zero threads, zero watcher subprocesses)."""
        target_sid = job.target_session_id
        bound_sid = async_dispatch._resolve_bound_session_id(target_sid)[0]
        if bound_sid:
            target_sid = bound_sid

        has_work = await asyncio.to_thread(async_dispatch.has_pending_async_work, target_sid)
        if not has_work:
            return None

        timeout_s = max(float(job.timeout or 1800.0), 10.0)
        deadline = time.monotonic() + timeout_s
        idle_streak = 0
        while time.monotonic() < deadline and not self._stop_event.is_set():
            sup, _ = await asyncio.to_thread(async_dispatch.is_job_superseded, job)
            if sup:
                return None
            pending_children = await asyncio.to_thread(async_dispatch.has_pending_async_work, target_sid)
            pending_inbox = await asyncio.to_thread(
                async_dispatch.list_callback_inbox_jobs,
                target_sid,
                states=("queued", "delivering"),
            )
            busy = False
            with contextlib.suppress(Exception):
                from frago.server.services import workbench_queue

                busy = await asyncio.to_thread(workbench_queue.is_session_busy, target_sid)
            if not pending_children and not pending_inbox and not busy:
                idle_streak += 1
                if idle_streak >= 2:
                    break
            else:
                idle_streak = 0
            await asyncio.sleep(poll_interval_s)

        return await asyncio.to_thread(async_dispatch._extract_latest_assistant_output, target_sid)

    async def _monitor_existing_inflight_job(self, job_id: str) -> None:
        """After server restart, asynchronously monitor an already-running target session until done."""
        job_path = async_dispatch.dispatch_store_dir() / f"{job_id}.json"
        while not self._stop_event.is_set():
            job = await asyncio.to_thread(async_dispatch.load_dispatch_job, job_path)
            if job is None or job.status in ("completed", "failed", "superseded", "cancelled"):
                return
            if job.status == "delivering" or getattr(job, "execution_completed_at", None):
                await asyncio.to_thread(self._deliver_single_job_p1, job)
                return
            if await asyncio.to_thread(self._try_salvage_locked, job_path):
                reloaded = await asyncio.to_thread(async_dispatch.load_dispatch_job, job_path)
                if reloaded is not None:
                    await asyncio.to_thread(self._deliver_single_job_p1, reloaded)
                return
            target_alive = await asyncio.to_thread(
                async_dispatch._is_target_session_alive, job.target_session_id
            )
            if not target_alive:
                return
            await asyncio.sleep(DEFAULT_RESTART_MONITOR_POLL_S)

    async def _run_job_coroutine(self, job_id: str) -> None:
        """Execute a single dispatch job end-to-end inside the server event loop."""
        job_disk_path = async_dispatch.dispatch_store_dir() / f"{job_id}.json"
        job = await asyncio.to_thread(async_dispatch.load_dispatch_job, job_disk_path)
        if job is None:
            return
        if job.status in ("queued", "completed", "failed", "superseded", "cancelled"):
            return

        superseded, sup_by = await asyncio.to_thread(async_dispatch.is_job_superseded, job)
        if superseded:
            await asyncio.to_thread(async_dispatch._mark_job_superseded, job, superseded_by=sup_by)
            return

        # Mark hosted by server event loop (never touches global os.environ)
        def _mark_hosted() -> async_dispatch.AsyncDispatchJob | None:
            with locked_file(job_disk_path):
                disk = async_dispatch.load_dispatch_job(job_disk_path)
                if disk is None or disk.status in ("queued", "completed", "failed", "superseded", "cancelled"):
                    return None
                disk.watcher_pid = self._server_pid
                disk.watcher_started_at = self._server_started_at
                disk.watcher_mode = "server_loop"
                disk.started_at = disk.started_at or time.time()
                disk.status = "running"
                async_dispatch.save_dispatch_job(disk)
                return disk

        hosted_job = await asyncio.to_thread(_mark_hosted)
        if hosted_job is None:
            return
        job = hosted_job

        if not getattr(job, "execution_completed_at", None):
            if job.kind == "worker" and job.mode == "new":
                baseline_seq: int | None = 0
            else:
                pre_sid = (
                    async_dispatch._resolve_bound_session_id(job.target_session_id)[0]
                    or job.target_session_id
                )
                baseline_seq = await asyncio.to_thread(async_dispatch.current_next_seq, pre_sid)

            try:
                if self._turn_runner is not None:
                    rc, out, err = await asyncio.to_thread(self._turn_runner, job)
                else:
                    rc, out, err = await asyncio.to_thread(
                        async_dispatch.execute_dispatch_turn_in_process, job
                    )

                superseded, sup_by = await asyncio.to_thread(async_dispatch.is_job_superseded, job)
                if superseded:
                    await asyncio.to_thread(
                        async_dispatch._mark_job_superseded, job, superseded_by=sup_by
                    )
                    return

                cascaded_out = await self._wait_for_pending_child_dispatches_async(job)
                if cascaded_out:
                    out = cascaded_out

                full_out = await asyncio.to_thread(
                    async_dispatch._apply_task_interval_report,
                    job,
                    out or "",
                    baseline_seq=baseline_seq,
                )
                decision_card = await asyncio.to_thread(
                    async_dispatch._detect_target_decision_card,
                    job.target_session_id,
                    output_text=full_out,
                )
                if decision_card is not None:
                    await asyncio.to_thread(
                        async_dispatch._mark_job_blocked_by_decision_card,
                        job,
                        decision_card,
                    )

                def _commit_execution_result() -> async_dispatch.AsyncDispatchJob | None:
                    with locked_file(job_disk_path):
                        disk_job = async_dispatch.load_dispatch_job(job_disk_path)
                        if async_dispatch._is_disk_job_superseded(disk_job):
                            return None
                        job.exit_code = int(rc)
                        job.output = full_out
                        job.error = err or ""
                        job.execution_completed_at = job.execution_completed_at or async_dispatch._utc_now()
                        job.worker_finished_at = job.worker_finished_at or async_dispatch._utc_now()
                        disk_ds = (
                            (getattr(disk_job, "delivery_state", None) or "").strip().lower()
                            if disk_job is not None
                            else ""
                        )
                        if disk_ds in ("delivering", "delivered"):
                            job.delivery_state = disk_ds
                            if disk_job is not None:
                                job.status = disk_job.status
                                job.delivered_at = disk_job.delivered_at or job.delivered_at
                                job.completed_at = disk_job.completed_at or job.completed_at
                        else:
                            job.status = "delivering"
                            job.delivery_state = "queued"
                        async_dispatch.save_dispatch_job(job)
                        return job

                committed = await asyncio.to_thread(_commit_execution_result)
                if committed is None:
                    return
                job = committed
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                err_msg = str(exc)
                superseded, sup_by = await asyncio.to_thread(async_dispatch.is_job_superseded, job)
                if superseded:
                    await asyncio.to_thread(
                        async_dispatch._mark_job_superseded, job, superseded_by=sup_by
                    )
                    return
                await asyncio.to_thread(
                    async_dispatch._closeout_dispatch_target,
                    job,
                    turn_status="error",
                    error_text=err_msg,
                )

                def _commit_error(error_message: str = err_msg) -> async_dispatch.AsyncDispatchJob | None:
                    with locked_file(job_disk_path):
                        disk_job = async_dispatch.load_dispatch_job(job_disk_path)
                        if async_dispatch._is_disk_job_superseded(disk_job):
                            return None
                        job.exit_code = 1
                        job.error = error_message
                        job.execution_completed_at = job.execution_completed_at or async_dispatch._utc_now()
                        job.worker_finished_at = job.worker_finished_at or async_dispatch._utc_now()
                        job.status = "delivering"
                        job.delivery_state = "queued"
                        async_dispatch.save_dispatch_job(job)
                        return job

                committed = await asyncio.to_thread(_commit_error)
                if committed is None:
                    return
                job = committed

        # Register caller & push WS notification, then run P1 priority callback delivery
        await asyncio.to_thread(async_dispatch.register_active_callback_caller, job.caller_session_id)
        await asyncio.to_thread(
            async_dispatch.notify_dispatch_updated,
            job.caller_session_id,
            job_id=job.job_id,
        )
        await asyncio.to_thread(self._deliver_single_job_p1, job)

    async def _sweep_loop(self) -> None:
        """Periodic safety net: adopts any disk-persisted unhosted dispatches and drains queues."""
        while not self._stop_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=self.sweep_interval_s)
                break
            try:
                await self.drain_queued_dispatches()
                # Adopt any newly persisted running/pending job whose notify POST missed
                jobs = await asyncio.to_thread(
                    async_dispatch.list_dispatch_jobs,
                    active_only=True,
                    _reconcile=False,
                )
                for j in jobs:
                    if (
                        j.status in ("pending", "running")
                        and not getattr(j, "execution_completed_at", None)
                        and not getattr(j, "watcher_pid", None)
                        and j.job_id not in self._tasks
                    ):
                        self.submit_job(j.job_id)
            except Exception:
                logger.debug("AsyncDispatchRuntimeService sweep tick failed", exc_info=True)
