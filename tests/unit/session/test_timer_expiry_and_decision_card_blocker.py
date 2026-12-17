"""Regression tests for #134: one-shot Timer expiry auto-reconciliation and decision-card blocker surfacing."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import frago.cli.employee_commands as emp_cli
from frago.agent_driver.drivers import agy as agy_driver
from frago.server.services import workbench_queue
from frago.session import agy_store, async_dispatch, record_reader, session_origin
from frago.session import service as session_service_mod
from frago.session.service import SessionOntologyService
from frago.session.store import SessionOntologyStore

CID = "13400000-aaaa-4bbb-8ccc-000000000134"
READY_PANE = "╭────────────────────────────╮\n> \n────────────────────────────\n? for shortcuts\n"


def _write_transcript(app_dir: Path, records: list[dict[str, Any]], cid: str = CID) -> Path:
    path = app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    return path


def test_one_shot_timer_auto_reconciles_after_expiry_plus_grace_and_invalidates_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One-shot Timer blocks before deadline+grace, then auto-reconciles immediately upon expiry
    (invalidating the poll cache without file writes) so the turn completes without a 10-minute wait."""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
    monkeypatch.setenv("FRAGO_AGY_TIMER_EXPIRY_GRACE_S", "30")
    agy_store.clear_poll_caches()

    start_epoch = 1_800_000_000.0
    created_iso = datetime.fromtimestamp(start_epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    now = [start_epoch + 20.0]
    monkeypatch.setattr(agy_store.time, "time", lambda: now[0])

    _write_transcript(
        tmp_path,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>check later</USER_REQUEST>"},
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": created_iso,
                "content": (
                    f"Tool is running as a background task with task id: {CID}/task-timer-1\n"
                    "Task Description: Timer: 45s, Prompt: Check progress.\n"
                ),
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "全部核查已完成，这是最终交付报告。",
            },
        ],
    )

    # At t = start + 20s (< 45 + 30 = 75s): timer still active -> done=False
    t_before = agy_store.latest_turn(CID)
    assert t_before is not None
    assert t_before.done is False
    assert t_before.pending_bg_tasks is True

    # At t = start + 70s (within grace window): still waiting
    now[0] = start_epoch + 70.0
    t_grace = agy_store.latest_turn(CID)
    assert t_grace is not None
    assert t_grace.done is False

    # At t = start + 76s (>= 45 + 30): cache auto-invalidates & timer auto-reconciles -> done=True!
    now[0] = start_epoch + 76.0
    t_after = agy_store.latest_turn(CID)
    assert t_after is not None
    assert t_after.done is True
    assert t_after.pending_bg_tasks is False
    assert "最终交付报告" in t_after.text

    # Verify agy _completion_probe immediately returns ok without waiting 600s
    monkeypatch.setattr(agy_driver, "_bound_session_id", lambda _s: CID)
    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: CID)

    class _ReadySession:
        session_id = CID
        cwd = str(tmp_path)
        native_session_id = True
        _poll_interval_s = 0.0

        def capture_pane(self) -> str:
            return READY_PANE

        def has_live_agent(self) -> bool:
            return True

    verdict = agy_driver._completion_probe(_ReadySession())
    assert verdict is not None
    assert verdict.done is True
    assert verdict.status == "ok"
    assert "最终交付报告" in (verdict.text or "")


def test_ordinary_bg_command_does_not_auto_expire_with_expired_timer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Expiring a one-shot Timer must NOT clear an unrelated ordinary background command."""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
    monkeypatch.setenv("FRAGO_AGY_TIMER_EXPIRY_GRACE_S", "10")
    agy_store.clear_poll_caches()

    start_epoch = 1_800_000_000.0
    created_iso = datetime.fromtimestamp(start_epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setattr(agy_store.time, "time", lambda: start_epoch + 500.0)

    cid2 = "13400000-aaaa-4bbb-8ccc-000000000135"
    _write_transcript(
        tmp_path,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>build</USER_REQUEST>"},
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "RUN_COMMAND",
                "status": "RUNNING",
                "created_at": created_iso,
                "content": f"Tool is running as a background task with task id: {cid2}/task-build\n",
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "RUNNING",
                "created_at": created_iso,
                "content": (
                    f"Tool is running as a background task with task id: {cid2}/task-timer\n"
                    "Task Description: Timer: 1m30s, Prompt: Check build.\n"
                ),
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "构建仍在后台运行。",
            },
        ],
        cid=cid2,
    )

    turn = agy_store.latest_turn(cid2)
    assert turn is not None
    assert turn.done is False
    assert turn.pending_bg_tasks is True


def test_async_dispatch_surfaces_decision_card_blocker_in_job_ontology_and_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a cross-employee async dispatch target ends on an unanswered human decision card,
    the watcher must mark blocked_reason='decision_card', wait_disposition='blocked_by_card',
    set target ontology to awaiting_input/pending_decision_card, and surface a clear blocker hint
    in the callback delivered to the caller."""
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

    spawned: list[Path] = []
    monkeypatch.setattr(async_dispatch, "_async_spawner_override", lambda p: spawned.append(p))

    delivered: list[tuple[str, str]] = []
    monkeypatch.setattr(
        async_dispatch,
        "_callback_sender_override",
        lambda sid, prompt, _cwd: (delivered.append((sid, prompt)) or True),
    )

    card_output = (
        "已梳理两套发布策略，请人类拍板：\n\n"
        "```answer-needed-by-human\n"
        "type: single-choice\n"
        "question: 是否批准将 Batch 2A 合并并发布 v1.5.156？\n"
        "options:\n"
        "  - key: A\n"
        "    label: 仅本地提交并独立验收\n"
        "    effect: 留在隔离仓待复核\n"
        "    recommended: true\n"
        "  - key: B\n"
        "    label: 推送并正式发版\n"
        "    effect: 立即发布到 PyPI\n"
        "```\n"
    )

    def _fake_emp_turn(
        agent_kernel: str,
        prompt: str,
        *,
        cwd: str,
        timeout_s: float = 0.0,
        session_id: str | None = None,
    ) -> tuple[str, str, str]:
        return (session_id or "target-emp-card-01", "ok", card_output)

    monkeypatch.setattr(emp_cli, "_run_agent_turn_for_employee", _fake_emp_turn)
    monkeypatch.setattr(record_reader, "read_records", lambda *_a, **_kw: [])

    async_dispatch.dispatch_employee_turn_async(
        mode="invoke",
        caller_session_id="caller-main-01",
        caller_cwd=str(tmp_path),
        employee_id="frago-pm",
        target_session_id="target-emp-card-01",
        agent="agy",
        cwd=str(tmp_path),
        prompt="请评估并决定发布节奏",
        task_summary="请评估并决定发布节奏",
        resume=None,
        model=None,
    )
    assert len(spawned) == 1

    done_job = async_dispatch.execute_dispatch_job(spawned[0])
    assert done_job is not None
    assert done_job.blocked_reason == "decision_card"
    assert done_job.blocked_hint is not None
    assert "是否批准将 Batch 2A 合并并发布 v1.5.156？" in done_job.blocked_hint
    assert "target-emp-card-01" in done_job.blocked_hint

    # Ontology reflects awaiting_input with pending_decision_card (not falsely completed)
    rec = svc.get_session("target-emp-card-01")
    assert rec is not None
    assert rec.lifecycle_state == "awaiting_input"
    assert rec.waiting_reason == "pending_decision_card"

    # Callback delivered to caller explicitly highlights the decision card blocker
    assert len(delivered) == 1
    cb_sid, cb_text = delivered[0]
    assert cb_sid == "caller-main-01"
    assert 'blocked="decision_card"' in cb_text
    assert "被决策卡阻塞（等待人类拍板）" in cb_text
    assert "是否批准将 Batch 2A 合并并发布 v1.5.156？" in cb_text


def test_cascade_wait_exits_early_and_marks_blocked_when_target_holds_decision_card(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wait_for_pending_child_dispatches must NOT spin forever when target session has queued items
    blocked by an unanswered human decision card; it exits immediately and marks the job blocked."""
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setenv("FRAGO_TEST_ALLOW_ASYNC_DISPATCH", "1")
    monkeypatch.setattr(async_dispatch, "_async_spawner_override", lambda _p: None)

    parent_job = async_dispatch.dispatch_employee_turn_async(
        mode="invoke",
        caller_session_id="caller-top",
        caller_cwd=str(tmp_path),
        employee_id="frago-developer",
        target_session_id="target-cascade-card",
        agent="agy",
        cwd=str(tmp_path),
        prompt="协调验证",
        task_summary="协调验证",
        resume=None,
        model=None,
    )
    # Create a completed child job so wait_for_pending_child_dispatches enters the loop
    child_job = async_dispatch.AsyncDispatchJob(
        job_id="disp-child-done",
        kind="worker",
        mode="new",
        caller_session_id="target-cascade-card",
        caller_employee_id="frago-developer",
        caller_cwd=str(tmp_path),
        target_session_id="worker-child-1",
        target_name="worker-child-1",
        employee_id=None,
        agent="agy",
        cwd=str(tmp_path),
        prompt="subtask",
        task_summary="subtask",
        status="completed",
        delivery_state="delivered",
        output="child done",
    )
    async_dispatch.save_dispatch_job(child_job)

    # Simulate queued callback stuck behind target's unanswered decision card
    monkeypatch.setattr(workbench_queue, "list_queue", lambda _sid: [{"id": "q-stuck"}])
    monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)
    monkeypatch.setattr(
        record_reader,
        "read_records",
        lambda *_a, **_kw: [
            SimpleNamespace(
                kind="agent.say",
                agent_path=[],
                payload={
                    "text": (
                        "请确认：\n```answer-needed-by-human\n"
                        "type: single-choice\n"
                        "question: 是否允许清理隔离目录？\n"
                        "options:\n  - key: A\n    label: 允许\n    effect: 移动至废纸篓\n```"
                    )
                },
            )
        ],
    )

    out = async_dispatch.wait_for_pending_child_dispatches(
        "target-cascade-card",
        timeout_s=60.0,
        poll_interval_s=0.01,
        job=parent_job,
    )
    assert out is not None
    reloaded = async_dispatch.load_dispatch_job(parent_job.job_id)
    assert reloaded is not None
    assert reloaded.blocked_reason == "decision_card"
    assert reloaded.wait_disposition == "blocked_by_card"
    assert "是否允许清理隔离目录？" in (reloaded.blocked_hint or "")
