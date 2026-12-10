"""Regression tests for #145 (schedule timeout cleanup & watcher race) and #146 (delivery_state summary)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from frago.server.services import schedule_executor as ex
from frago.session import async_dispatch as ad
from frago.session.store import SessionOntologyRecord


def _make_job(tmp_path: Path, **overrides) -> ad.AsyncDispatchJob:
    defaults = {
        "job_id": "disp-race-001",
        "kind": "worker",
        "mode": "new",
        "agent": "agy",
        "caller_session_id": "sched-parent-1",
        "caller_cwd": str(tmp_path),
        "caller_employee_id": "emp-parent",
        "target_session_id": "child-sess-1",
        "target_name": "worker-1",
        "employee_id": None,
        "task_summary": "long task",
        "cwd": str(tmp_path),
        "prompt": "long task",
        "status": "running",
        "delivery_state": "queued",
    }
    defaults.update(overrides)
    return ad.AsyncDispatchJob(**defaults)


def test_cleanup_employee_timeout_marks_superseded_before_killing_child() -> None:
    """Issue #145: _cleanup_employee_timeout must persist superseded BEFORE stopping child session."""
    events: list[str] = []
    child_job = SimpleNamespace(
        job_id="disp-child-1",
        target_session_id="child-sid-1",
        status="running",
        delivery_state="queued",
    )

    onto_svc = MagicMock()
    onto_svc.terminate_agent_session.side_effect = lambda **kw: events.append(
        f"terminate:{kw['session_id']}"
    )

    with (
        patch("frago.agent_driver.driver.runs_on_kernel", return_value=True),
        patch(
            "frago.server.services.coreagent_runner.stop",
            side_effect=lambda sid, **kw: events.append(f"stop:{sid}"),
        ),
        patch(
            "frago.server.services.tmux_sessions_service.close_sessions",
            side_effect=lambda names: events.append(f"tmux:{','.join(names)}"),
        ),
        patch(
            "frago.session.async_dispatch._resolve_bound_session_id",
            return_value=("parent-sid-1", None),
        ),
        patch(
            "frago.session.async_dispatch.list_dispatch_jobs",
            return_value=[child_job],
        ),
        patch(
            "frago.session.async_dispatch._mark_job_superseded",
            side_effect=lambda job, **kw: events.append(f"superseded:{job.job_id}"),
        ),
    ):
        ex._cleanup_employee_timeout(
            "parent-sid-1",
            "agy",
            600,
            onto_svc,
            summary="员工定时任务超时（600s）",
        )

    assert "superseded:disp-child-1" in events
    assert "stop:child-sid-1" in events
    assert "tmux:frago-agent-child-sid-1" in events
    assert "terminate:child-sid-1" in events

    sup_idx = events.index("superseded:disp-child-1")
    assert sup_idx < events.index("stop:child-sid-1")
    assert sup_idx < events.index("tmux:frago-agent-child-sid-1")
    assert sup_idx < events.index("terminate:child-sid-1")


def test_watcher_does_not_overwrite_superseded_written_in_race_window(tmp_path: Path, monkeypatch) -> None:
    """Issue #145: watcher must re-read disk under lock and never overwrite superseded or deliver callback."""
    monkeypatch.setattr(ad, "dispatch_store_dir", lambda: tmp_path)
    job = _make_job(tmp_path)
    ad.save_dispatch_job(job)

    def _race_mark_superseded(j: ad.AsyncDispatchJob, out: str, baseline_seq=None) -> str:
        # Simulate schedule_timeout marking the job superseded AFTER pre-save check,
        # right before watcher tries to persist execution_completed_at.
        ad._mark_job_superseded(
            j,
            superseded_by="schedule_timeout:600s",
            close_stale_agy=False,
        )
        return out

    with (
        patch.object(ad, "_execute_worker_job", return_value=(1, "", "killed by timeout")),
        patch.object(ad, "wait_for_pending_child_dispatches", return_value=None),
        patch.object(ad, "_apply_task_interval_report", side_effect=_race_mark_superseded),
        patch.object(
            ad,
            "deliver_callback_to_session",
            side_effect=AssertionError("must not deliver callback for superseded job"),
        ),
    ):
        result = ad.execute_dispatch_job(tmp_path / f"{job.job_id}.json")

    assert result is not None
    assert result.status == "superseded"
    assert result.superseded_by == "schedule_timeout:600s"

    on_disk = ad.load_dispatch_job(job.job_id)
    assert on_disk is not None
    assert on_disk.status == "superseded"
    assert on_disk.superseded_by == "schedule_timeout:600s"
    assert on_disk.execution_completed_at is None


def test_watcher_exception_branch_does_not_overwrite_superseded(tmp_path: Path, monkeypatch) -> None:
    """Issue #145: watcher exception handler must also check disk superseded under lock."""
    monkeypatch.setattr(ad, "dispatch_store_dir", lambda: tmp_path)
    job = _make_job(tmp_path, job_id="disp-race-002")
    ad.save_dispatch_job(job)

    def _race_during_closeout(j: ad.AsyncDispatchJob, **kwargs) -> None:
        ad._mark_job_superseded(
            j,
            superseded_by="schedule_timeout:600s",
            close_stale_agy=False,
        )

    with (
        patch.object(ad, "_execute_worker_job", side_effect=RuntimeError("child killed")),
        patch.object(ad, "_closeout_dispatch_target", side_effect=_race_during_closeout),
        patch.object(
            ad,
            "deliver_callback_to_session",
            side_effect=AssertionError("must not deliver callback for superseded job"),
        ),
    ):
        result = ad.execute_dispatch_job(tmp_path / f"{job.job_id}.json")

    assert result is not None
    assert result.status == "superseded"
    assert result.superseded_by == "schedule_timeout:600s"

    on_disk = ad.load_dispatch_job(job.job_id)
    assert on_disk is not None
    assert on_disk.status == "superseded"
    assert on_disk.superseded_by == "schedule_timeout:600s"
    assert on_disk.execution_completed_at is None


def test_deliver_callback_skips_terminated_schedule_caller(tmp_path: Path, monkeypatch) -> None:
    """Issue #145: deliver_callback_to_session must refuse to wake a terminated schedule parent session."""
    monkeypatch.setattr(ad, "dispatch_store_dir", lambda: tmp_path)
    monkeypatch.setattr(ad, "_callback_sender_override", None)
    job = _make_job(tmp_path, job_id="disp-zombie-001")
    ad.save_dispatch_job(job)

    terminated_rec = SessionOntologyRecord(
        session_id="sched-parent-1",
        agent_kernel="agy",
        origin="schedule",
        lifecycle_state="error",
        summary="员工定时任务超时（600s）",
    )
    fake_onto = MagicMock()
    fake_onto.get_session.return_value = terminated_rec

    with (
        patch("frago.session.service.get_default_session_service", return_value=fake_onto),
        patch.object(
            ad,
            "_poke_server_callback_drain",
            side_effect=AssertionError("must not poke server for terminated schedule caller"),
        ),
        patch.object(
            ad,
            "register_active_callback_caller",
            side_effect=AssertionError("must not register terminated schedule caller"),
        ),
    ):
        delivered = ad.deliver_callback_to_session(
            "sched-parent-1",
            '<frago-async-callback job_id="disp-zombie-001">failed</frago-async-callback>',
            job_id="disp-zombie-001",
        )

    assert delivered is False


def test_employee_timeout_error_summary_uses_delivery_state(tmp_path: Path) -> None:
    """Issue #146: timeout error summary must read AsyncDispatchJob.delivery_state, not callback_delivery_status."""
    stuck_jobs = [
        _make_job(tmp_path, job_id="disp-q1", status="running", delivery_state="queued"),
        _make_job(tmp_path, job_id="disp-d1", status="delivering", delivery_state="delivering"),
        _make_job(tmp_path, job_id="disp-f1", status="failed", delivery_state="failed"),
    ]
    fake_post = SimpleNamespace(
        member_post_id="emp-test",
        title="Test Employee",
        kernel="agy",
        kernel_mode="pinned",
        cwd=str(tmp_path),
        skills=[],
        model=None,
        profile_id=None,
        role_type="execution",
    )
    fake_turn = SimpleNamespace(status="ok", text="dispatched")

    with (
        patch("frago.employee.store.get_post", return_value=fake_post),
        patch("frago.init.agent_core.role_kernel_decision", return_value=SimpleNamespace(kernel="agy")),
        patch("frago.init.agent_core.enforce_role_kernel", return_value=None),
        patch.object(ex, "_build_employee_schedule_prompt", return_value="prompt"),
        patch.object(ex, "_safe_session_service", return_value=None),
        patch.object(ex, "_set_session_title_safe", return_value=None),
        patch("frago.agent_driver.driver.runs_on_kernel", return_value=True),
        patch("frago.agent_driver.kernel_backend.new_session_id", return_value="real-sid-1"),
        patch("frago.agent_driver.kernel_backend.run_turn", return_value=fake_turn),
        patch.object(ex, "_wait_for_employee_children", return_value=(False, None)),
        patch("frago.session.async_dispatch.list_dispatch_jobs", return_value=stuck_jobs),
        patch.object(ex, "_cleanup_employee_timeout", return_value=None),
    ):
        outcome = ex.execute_employee(
            {"id": "sch-1", "name": "test", "employee_id": "emp-test", "prompt": "run"},
            timeout=600,
        )

    assert outcome.ok is False
    assert outcome.error is not None
    assert "disp-q1(status=running,delivery=queued)" in outcome.error
    assert "disp-d1(status=delivering,delivery=delivering)" in outcome.error
    assert "disp-f1(status=failed,delivery=failed)" in outcome.error
    assert "delivery=?" not in outcome.error
