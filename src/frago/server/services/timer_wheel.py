"""Shared single-thread delayed timer wheel for server background debouncing/settling.

Replaces ad-hoc ``threading.Timer`` spawning (which created a brand-new OS thread
per debounce/settle cycle and caused unbounded ``Thread-N`` churn + per-thread
resource growth) with:
- One lazy daemon scheduler thread (``frago-timer-wheel``) sleeping on a
  ``threading.Condition`` min-heap; and
- A bounded callback executor (``max_workers=2``, ``frago-timer-exec``) so a
  slow callback never blocks subsequent timers while keeping thread count O(1).

Each scheduled entry returns a :class:`TimerHandle` that implements ``.cancel()``
and ``.is_alive()`` as a drop-in replacement for ``threading.Timer``.
"""

from __future__ import annotations

import contextlib
import heapq
import itertools
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_EXECUTOR_WORKERS = 2


class TimerHandle:
    """Cancellable handle returned by :meth:`SingleThreadTimerScheduler.schedule`."""

    __slots__ = ("_callback", "_args", "_kwargs", "_cancelled", "_done", "_lock")

    def __init__(
        self,
        callback: Callable[..., Any],
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
    ) -> None:
        self._callback = callback
        self._args = args
        self._kwargs = kwargs or {}
        self._cancelled = False
        self._done = False
        self._lock = threading.Lock()

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def cancel(self) -> None:
        """Prevent the callback from firing if it has not started yet."""
        with self._lock:
            self._cancelled = True
            self._done = True

    def is_alive(self) -> bool:
        """Return True while the timer is still pending (compat with ``threading.Timer``)."""
        with self._lock:
            return not self._done and not self._cancelled

    def _claim_for_run(self) -> bool:
        with self._lock:
            if self._cancelled or self._done:
                return False
            self._done = True
            return True

    def _invoke(self) -> None:
        try:
            self._callback(*self._args, **self._kwargs)
        except Exception:  # noqa: BLE001 — timer callback failure must never kill the worker
            logger.debug("TimerWheel callback raised an exception", exc_info=True)


class SingleThreadTimerScheduler:
    """Process-scoped delayed task scheduler backed by a single daemon wheel thread."""

    def __init__(
        self,
        *,
        name: str = "frago-timer-wheel",
        max_workers: int = _DEFAULT_EXECUTOR_WORKERS,
    ) -> None:
        self._name = name
        self._max_workers = max(1, int(max_workers))
        self._cond = threading.Condition(threading.Lock())
        self._heap: list[tuple[float, int, TimerHandle]] = []
        self._seq = itertools.count()
        self._thread: threading.Thread | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._stopped = False

    def _ensure_started_locked(self) -> None:
        if self._stopped:
            self._stopped = False
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self._max_workers,
                thread_name_prefix=f"{self._name}-exec",
            )
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._run_loop,
                name=self._name,
                daemon=True,
            )
            self._thread.start()

    def schedule(
        self,
        delay_s: float,
        callback: Callable[..., Any],
        *,
        args: tuple[Any, ...] = (),
        kwargs: dict[str, Any] | None = None,
    ) -> TimerHandle:
        """Schedule *callback* to run after *delay_s* seconds on the bounded executor."""
        handle = TimerHandle(callback, args=args, kwargs=kwargs)
        deadline = time.monotonic() + max(0.0, float(delay_s))
        with self._cond:
            self._ensure_started_locked()
            heapq.heappush(self._heap, (deadline, next(self._seq), handle))
            self._cond.notify()
        return handle

    def _run_loop(self) -> None:
        while True:
            due: list[TimerHandle] = []
            executor: ThreadPoolExecutor | None = None
            with self._cond:
                while True:
                    if self._stopped:
                        return
                    # Prune cancelled entries from the head of the heap.
                    while self._heap and self._heap[0][2].cancelled:
                        heapq.heappop(self._heap)
                    if not self._heap:
                        self._cond.wait()
                        continue
                    now = time.monotonic()
                    next_deadline = self._heap[0][0]
                    if next_deadline > now:
                        self._cond.wait(timeout=next_deadline - now)
                        continue
                    while self._heap and self._heap[0][0] <= now:
                        _, _, handle = heapq.heappop(self._heap)
                        if handle._claim_for_run():
                            due.append(handle)
                    executor = self._executor
                    break

            for handle in due:
                if executor is None:
                    break
                try:
                    executor.submit(handle._invoke)
                except RuntimeError:
                    # Executor was shut down concurrently during server teardown.
                    break

    def pending_count(self) -> int:
        """Return the number of non-cancelled pending timers (diagnostic/test helper)."""
        with self._cond:
            return sum(1 for _, _, h in self._heap if not h.cancelled)

    def shutdown(self, *, wait: bool = False) -> None:
        """Cancel all pending timers and stop the wheel thread + callback executor."""
        with self._cond:
            self._stopped = True
            for _, _, handle in self._heap:
                handle.cancel()
            self._heap.clear()
            thread = self._thread
            self._thread = None
            executor = self._executor
            self._executor = None
            self._cond.notify_all()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        if executor is not None:
            with contextlib.suppress(Exception):
                executor.shutdown(wait=wait, cancel_futures=True)


_DEFAULT_SCHEDULER_LOCK = threading.Lock()
_DEFAULT_SCHEDULER: SingleThreadTimerScheduler | None = None


def get_default_timer_scheduler() -> SingleThreadTimerScheduler:
    """Return the process-wide shared :class:`SingleThreadTimerScheduler`."""
    global _DEFAULT_SCHEDULER
    if _DEFAULT_SCHEDULER is None:
        with _DEFAULT_SCHEDULER_LOCK:
            if _DEFAULT_SCHEDULER is None:
                _DEFAULT_SCHEDULER = SingleThreadTimerScheduler()
    return _DEFAULT_SCHEDULER


def shutdown_default_timer_scheduler(*, wait: bool = False) -> None:
    """Shut down the process-wide timer wheel (invoked on FastAPI lifespan shutdown)."""
    global _DEFAULT_SCHEDULER
    with _DEFAULT_SCHEDULER_LOCK:
        sched = _DEFAULT_SCHEDULER
        _DEFAULT_SCHEDULER = None
    if sched is not None:
        sched.shutdown(wait=wait)
