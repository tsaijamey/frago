"""Regression tests for #161: cross-caller concurrent --resume mutual exclusion."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from frago.session import async_dispatch, session_origin
from frago.session import service as session_service_mod
from frago.session.service import SessionOntologyService
from frago.session.store import SessionOntologyStore


@pytest.fixture()
def isolated_mutex_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SessionOntologyService:
    """Isolate FRAGO_HOME, dispatch store, launches ledger, and SessionOntologyService."""
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
    monkeypatch.setenv("FRAGO_TEST_ALLOW_ASYNC_DISPATCH", "1")
    monkeypatch.setattr(session_origin, "LAUNCH_LEDGER", tmp_path / "sessions" / "launches.jsonl")
    monkeypatch.setattr(session_origin, "PARENT_SCAN_CACHE", tmp_path / "sessions" / "parent-scan.json")
    session_origin.clear_cache()

    store = SessionOntologyStore(
        tmp_path / "sessions" / "ontology.json",
        legacy_ledger_path=tmp_path / "sessions" / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)
    return svc


def test_cross_caller_resume_rejected_before_turn_seq_bump_and_preserves_closeout(
    isolated_mutex_env: SessionOntologyService,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Caller B trying to --resume an actively running target owned by Caller A must fail fast
    with TargetSessionBusyError BEFORE bumping turn_seq, so Caller A's completion event is never dropped."""
    svc = isolated_mutex_env
    target_sid = "agy-target-mutex-001"
    caller_a = "caller-session-A"
    caller_b = "caller-session-B"
    spawned: list[Path] = []
    monkeypatch.setattr(async_dispatch, "_async_spawner_override", lambda p: spawned.append(p))

    job_a = async_dispatch.dispatch_worker_turn_async(
        mode="resume",
        caller_session_id=caller_a,
        caller_cwd=str(tmp_path),
        target_session_id=target_sid,
        agent="agy",
        cwd=str(tmp_path),
        prompt="Caller A work",
        task_summary="Caller A work",
        resume=target_sid,
    )
    assert job_a.turn_seq == 1
    assert len(spawned) == 1
    rec_after_a = svc.get_session(target_sid)
    assert rec_after_a is not None
    assert rec_after_a.turn_seq == 1
    assert rec_after_a.lifecycle_state == "running"

    # Caller B attempts concurrent --resume on the same target_sid
    with pytest.raises(async_dispatch.TargetSessionBusyError) as exc_info:
        async_dispatch.dispatch_worker_turn_async(
            mode="resume",
            caller_session_id=caller_b,
            caller_cwd=str(tmp_path),
            target_session_id=target_sid,
            agent="agy",
            cwd=str(tmp_path),
            prompt="Caller B conflicting resume",
            task_summary="Caller B conflicting resume",
            resume=target_sid,
        )

    assert exc_info.value.target_session_id == target_sid
    assert exc_info.value.active_job_id == job_a.job_id
    assert exc_info.value.active_caller_session_id == caller_a
    assert exc_info.value.requested_caller_session_id == caller_b

    # Critical invariant (#161): ontology turn_seq MUST remain 1, and no second watcher was spawned
    rec_after_b = svc.get_session(target_sid)
    assert rec_after_b is not None
    assert rec_after_b.turn_seq == 1
    assert len(spawned) == 1
    assert len(async_dispatch.list_dispatch_jobs(target_session_id=target_sid, active_only=False)) == 1

    # Caller A's turn finishes normally -> closeout MUST succeed (not dropped as stale turn_seq!)
    async_dispatch._closeout_dispatch_target(job_a, turn_status="ok", answer_text="done")
    rec_done = svc.get_session(target_sid)
    assert rec_done is not None
    assert rec_done.lifecycle_state == "completed"
    assert rec_done.turn_seq == 1

    # Once job_a finishes execution, Caller B can legitimately resume and advance turn_seq to 2
    job_a.execution_completed_at = "2026-12-17T01:05:00Z"
    job_a.status = "completed"
    async_dispatch.save_dispatch_job(job_a)

    job_b = async_dispatch.dispatch_worker_turn_async(
        mode="resume",
        caller_session_id=caller_b,
        caller_cwd=str(tmp_path),
        target_session_id=target_sid,
        agent="agy",
        cwd=str(tmp_path),
        prompt="Caller B after A completed",
        task_summary="Caller B after A completed",
        resume=target_sid,
    )
    assert job_b.turn_seq == 2
    rec_b = svc.get_session(target_sid)
    assert rec_b is not None
    assert rec_b.turn_seq == 2
    assert rec_b.lifecycle_state == "running"


def test_cross_caller_concurrent_threads_exactly_one_wins(
    isolated_mutex_env: SessionOntologyService,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two threads representing different callers racing to --resume the same target_session_id:
    strictly one succeeds with turn_seq=1 and the other raises TargetSessionBusyError."""
    svc = isolated_mutex_env
    target_sid = "agy-race-target-002"
    monkeypatch.setattr(async_dispatch, "_async_spawner_override", lambda _p: None)

    barrier = threading.Barrier(2)
    wins: list[async_dispatch.AsyncDispatchJob] = []
    busy_errors: list[async_dispatch.TargetSessionBusyError] = []
    other_errors: list[BaseException] = []

    def _attempt(caller_sid: str) -> None:
        try:
            barrier.wait(timeout=5.0)
            job = async_dispatch.dispatch_worker_turn_async(
                mode="resume",
                caller_session_id=caller_sid,
                caller_cwd=str(tmp_path),
                target_session_id=target_sid,
                agent="agy",
                cwd=str(tmp_path),
                prompt=f"resume from {caller_sid}",
                task_summary=f"resume from {caller_sid}",
                resume=target_sid,
            )
            wins.append(job)
        except async_dispatch.TargetSessionBusyError as exc:
            busy_errors.append(exc)
        except BaseException as exc:  # pragma: no cover - diagnostics
            other_errors.append(exc)

    t1 = threading.Thread(target=_attempt, args=("caller-thread-1",))
    t2 = threading.Thread(target=_attempt, args=("caller-thread-2",))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert other_errors == []
    assert len(wins) == 1
    assert len(busy_errors) == 1
    assert wins[0].turn_seq == 1
    rec = svc.get_session(target_sid)
    assert rec is not None
    assert rec.turn_seq == 1


def test_dead_watcher_pid_does_not_permanently_block_cross_caller_resume(
    isolated_mutex_env: SessionOntologyService,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If an earlier job's watcher process crashed (dead PID), cross-caller resume is not deadlocked."""
    target_sid = "agy-stale-pid-003"
    monkeypatch.setattr(async_dispatch, "_async_spawner_override", lambda _p: None)

    job_a = async_dispatch.dispatch_worker_turn_async(
        mode="new",
        caller_session_id="caller-dead",
        caller_cwd=str(tmp_path),
        target_session_id=target_sid,
        agent="agy",
        cwd=str(tmp_path),
        prompt="initial",
        task_summary="initial",
    )
    job_a.watcher_pid = 999_999_991
    async_dispatch.save_dispatch_job(job_a)
    monkeypatch.setattr(async_dispatch, "_is_pid_alive", lambda pid: False)

    job_b = async_dispatch.dispatch_worker_turn_async(
        mode="resume",
        caller_session_id="caller-new",
        caller_cwd=str(tmp_path),
        target_session_id=target_sid,
        agent="agy",
        cwd=str(tmp_path),
        prompt="takeover",
        task_summary="takeover",
        resume=target_sid,
    )
    assert job_b.turn_seq == 2


def test_drive_send_and_same_caller_resume_mutex_semantics(
    isolated_mutex_env: SessionOntologyService,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cross-caller drive_send is rejected while target is busy; same-caller resume still supersedes."""
    target_sid = "agy-send-mutex-004"
    monkeypatch.setattr(async_dispatch, "_async_spawner_override", lambda _p: None)

    job_a = async_dispatch.dispatch_worker_turn_async(
        mode="new",
        caller_session_id="caller-owner",
        caller_cwd=str(tmp_path),
        target_session_id=target_sid,
        agent="agy",
        cwd=str(tmp_path),
        prompt="owner work",
        task_summary="owner work",
    )

    with pytest.raises(async_dispatch.TargetSessionBusyError):
        async_dispatch.dispatch_drive_send_async(
            caller_session_id="caller-intruder",
            caller_cwd=str(tmp_path),
            target_session_id=target_sid,
            target_name=target_sid,
            agent="agy",
            cwd=str(tmp_path),
            prompt="intruder send",
        )

    # Same-caller resume supersedes its own active job normally
    job_a2 = async_dispatch.dispatch_worker_turn_async(
        mode="resume",
        caller_session_id="caller-owner",
        caller_cwd=str(tmp_path),
        target_session_id=target_sid,
        agent="agy",
        cwd=str(tmp_path),
        prompt="owner follow-up",
        task_summary="owner follow-up",
        resume=target_sid,
    )
    assert job_a2.turn_seq == 2
    reloaded = async_dispatch.load_dispatch_job(job_a.job_id)
    assert reloaded is not None
    assert reloaded.status == "superseded"
    assert reloaded.superseded_by == job_a2.job_id
