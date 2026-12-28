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
        delivery_state="queued",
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


@pytest.mark.asyncio
async def test_manual_and_periodic_runs_do_not_overlap_between_instances(tmp_path, monkeypatch):
    """The CLI and server have separate service instances but share the schedule file."""
    first, second = SchedulerService(), SchedulerService()
    first._schedules_path = second._schedules_path = tmp_path / "schedules.json"
    schedule = first.add_schedule(command="synthetic", interval_seconds=60, notify={"on": "never"})
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def fake_run(schedule):
        calls.append(schedule["_triggered_at"])
        if len(calls) == 1:
            started.set()
            await release.wait()
        return ex.RunOutcome(ok=True, kind="command", digest="run")

    monkeypatch.setattr(ex, "run_scheduled", fake_run)
    running = asyncio.create_task(first.run_manual(schedule, triggered_at="2026-01-01T00:00:01"))
    await asyncio.wait_for(started.wait(), timeout=1)
    try:
        await asyncio.wait_for(second._execute(second.list_schedules()[0]), timeout=1)
        assert calls == ["2026-01-01T00:00:01"]
        with pytest.raises(RuntimeError, match="already running"):
            await second.run_manual(second.list_schedules()[0], triggered_at="2026-01-01T00:00:02")
    finally:
        release.set()
        await running

    await second.run_manual(second.list_schedules()[0], triggered_at="2026-01-01T00:00:03")
    assert calls == ["2026-01-01T00:00:01", "2026-01-01T00:00:03"]
    assert second.list_schedules()[0]["run_count"] == 0


@pytest.mark.asyncio
async def test_run_reservation_is_visible_to_another_process(tmp_path, monkeypatch):
    import sys

    first = SchedulerService()
    first._schedules_path = tmp_path / "schedules.json"
    schedule = first.add_schedule(command="synthetic", interval_seconds=60, notify={"on": "never"})
    started = asyncio.Event()
    release = asyncio.Event()

    async def fake_run(_schedule):
        started.set()
        await release.wait()
        return ex.RunOutcome(ok=True, kind="command", digest="parent")

    monkeypatch.setattr(ex, "run_scheduled", fake_run)
    code = """
import asyncio, sys
from pathlib import Path
from frago.server.services.scheduler_service import SchedulerService
from frago.server.services import schedule_executor as ex
svc = SchedulerService()
svc._schedules_path = Path(sys.argv[1])
async def fake_run(_schedule):
    print('executed', flush=True)
    return ex.RunOutcome(ok=True, kind='command', digest='child')
ex.run_scheduled = fake_run
try:
    asyncio.run(svc.run_manual(svc.list_schedules()[0], triggered_at='2026-01-01T00:00:02'))
except RuntimeError as exc:
    print(str(exc), flush=True)
    sys.exit(17)
"""

    async def child():
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", code, str(first._schedules_path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        return proc.returncode, stdout.decode(), stderr.decode()

    running = asyncio.create_task(first.run_manual(schedule, triggered_at="2026-01-01T00:00:01"))
    await asyncio.wait_for(started.wait(), timeout=1)
    try:
        status, stdout, stderr = await child()
        assert status == 17, (stdout, stderr)
        assert "already running" in stdout and "executed" not in stdout
    finally:
        release.set()
        await running

    status, stdout, stderr = await child()
    assert status == 0, (stdout, stderr)
    assert "executed" in stdout
    assert [row["manual"] for row in first.list_schedules()[0]["history"]] == [True, True]


@pytest.mark.asyncio
async def test_cancelled_manual_task_releases_reservation_before_execution(tmp_path, monkeypatch):
    svc = SchedulerService()
    svc._schedules_path = tmp_path / "schedules.json"
    schedule = svc.add_schedule(command="synthetic", interval_seconds=60, notify={"on": "never"})
    calls = []

    async def fake_run(schedule):
        calls.append(schedule["_triggered_at"])
        return ex.RunOutcome(ok=True, kind="command", digest="run")

    monkeypatch.setattr(ex, "run_scheduled", fake_run)
    task = await svc.start_manual(schedule, triggered_at="2026-01-01T00:00:01")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not calls
    await svc.run_manual(schedule, triggered_at="2026-01-01T00:00:02")
    assert calls == ["2026-01-01T00:00:02"]


@pytest.mark.asyncio
async def test_queued_periodic_run_waits_without_blocking_other_schedules(tmp_path, monkeypatch):
    from frago.server.services import scheduler_service as scheduler_module

    monkeypatch.setattr(scheduler_module, "TICK_INTERVAL", 0.01)
    first, second = SchedulerService(), SchedulerService()
    first._schedules_path = second._schedules_path = tmp_path / "schedules.json"
    schedule = first.add_schedule(command="first", interval_seconds=60, overlap="queue", notify={"on": "never"})
    other = first.add_schedule(command="other", interval_seconds=60, notify={"on": "never"})
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def fake_run(schedule):
        calls.append(schedule["id"])
        if len(calls) == 1:
            started.set()
            await release.wait()
        return ex.RunOutcome(ok=True, kind="command", digest="run")

    monkeypatch.setattr(ex, "run_scheduled", fake_run)
    running = await first.start_manual(schedule, triggered_at="2026-01-01T00:00:01")
    await asyncio.wait_for(started.wait(), timeout=1)
    queued = asyncio.create_task(second._execute(second.list_schedules()[0]))
    try:
        await asyncio.wait_for(second.run_manual(other, triggered_at="2026-01-01T00:00:02"), timeout=1)
        assert calls == [schedule["id"], other["id"]]
        assert not queued.done()
    finally:
        release.set()
        await running
        await asyncio.wait_for(queued, timeout=1)
    assert calls == [schedule["id"], other["id"], schedule["id"]]
    row = next(s for s in second.list_schedules() if s["id"] == schedule["id"])
    assert row["run_count"] == 1
    assert [r["manual"] for r in row["history"]] == [True, False]
