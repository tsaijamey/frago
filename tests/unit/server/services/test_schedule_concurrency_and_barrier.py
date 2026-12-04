"""Regression tests for #116: concurrent schedule dispatch and employee barrier settlement."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from frago.server.services import schedule_executor as ex
from frago.server.services.scheduler_service import SchedulerService


@pytest.mark.asyncio
async def test_long_running_schedule_does_not_freeze_other_schedules(tmp_path: Path) -> None:
    """A slow schedule spawned by _spawn_due_execution must not block a fast schedule."""
    svc = SchedulerService()
    svc._schedules_path = tmp_path / "schedules.json"
    slow_sched = svc.add_schedule(command="echo slow", interval_seconds=60, name="slow")
    fast_sched = svc.add_schedule(command="echo fast", interval_seconds=60, name="fast")

    finished: list[str] = []
    slow_release = asyncio.Event()

    async def fake_execute(schedule: dict) -> None:
        sid = schedule["id"]
        if sid == slow_sched["id"]:
            await slow_release.wait()
        finished.append(sid)

    svc._execute = fake_execute  # type: ignore[method-assign]

    t_slow = svc._spawn_due_execution(slow_sched)
    t_fast = svc._spawn_due_execution(fast_sched)

    await asyncio.wait_for(t_fast, timeout=1.0)
    assert finished == [fast_sched["id"]]
    assert not t_slow.done()

    slow_release.set()
    await asyncio.wait_for(t_slow, timeout=1.0)
    assert finished == [fast_sched["id"], slow_sched["id"]]


def test_wait_for_employee_children_settles_with_child_output_when_callback_stuck() -> None:
    """When all child workers completed with output but callback stays pending, settle after grace."""
    fake_job = SimpleNamespace(
        job_id="disp-1",
        status="completed",
        output="完整调研报告已生成",
        callback_delivery_status="queued",
    )

    with (
        patch("frago.session.async_dispatch._resolve_bound_session_id", return_value=("sid-1", None)),
        patch("frago.session.async_dispatch.has_pending_async_work", return_value=True),
        patch("frago.session.async_dispatch.list_dispatch_jobs", return_value=[fake_job]),
        patch("frago.server.services.workbench_queue.list_queue", return_value=[]),
        patch("frago.server.services.workbench_queue.is_session_busy", return_value=False),
        patch("frago.server.services.callback_inbox_dispatcher.try_deliver_callback_inbox", return_value=None),
    ):
        settled, text = ex._wait_for_employee_children(
            "sid-1",
            deadline=time.monotonic() + 5.0,
            poll_interval_s=0.02,
            callback_settle_grace_s=0.05,
        )

    assert settled is True
    assert text == "完整调研报告已生成"
