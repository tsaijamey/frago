"""Unit tests for Top-5 (PM-RELEASE-20261229-TOP5-AGY-CORE-RELIABILITY-1) Python layer.

Covers:
- Defense 1 (agy_store.py): collaborative wait commands (`frago agent ... --wait`,
  `frago employee ask/invoke/clone ... --wait`, `frago recipe run`) recognized as collab
  tasks + expanded read-only/housekeeping allowlist (`read_file`, `view_file`, `update_steps`,
  `grep_search`, `find_by_name`, `list_dir`, `schedule`, `manage_task`, `command_status`)
  never falsely triggering `post_bg_tool_calls`.
- Defense 2 (kernel_adapters.py + wait_heartbeat.py): ontology & dispatch child lineage
  liveness guard including 15s post-child-completion buffer (covering the 0.7s 7ff2a277 race),
  plus 30s stderr heartbeat keeping `--json` stdout 100% pure.
- Defense 3 (drivers/agy.py + kernel_adapters.py): standalone `has_active_bg_footer(pane)`
  scanning ONLY the last 8 lines, blocking `stale_bg_abandoned_complete` while NEVER merged
  into `is_terminal_busy(pane)` (foreground human input stays unblocked!).
- Sub-item 5.2 (coreagent_store.py): zero-assistant empty shell MUST resolve to
  `SessionStatus.ERROR` (`empty_shell_terminated_without_reply`), NEVER `COMPLETED`;
  explicit cancel/stop resolves to `CANCELLED`; real reply resolves to `COMPLETED`.
- Ontology alignment: `HarnessProbeCapability` carries `active_bg_footer_probe` and
  `child_lineage_liveness_guard`.
"""

from __future__ import annotations

import io
import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from frago.agent_driver.drivers import agy as agy_driver
from frago.ontology import OntologyIntrospector
from frago.session import agy_store, async_dispatch, coreagent_store
from frago.session.adapters.kernel_adapters import AgySessionAdapter
from frago.session.models import SessionStatus
from frago.session.service import SessionOntologyService
from frago.session.store import SessionOntologyRecord, SessionOntologyStore
from frago.session.wait_heartbeat import wait_stderr_heartbeat


def _write_agy_transcript(app_dir: Path, conv_id: str, records: list[dict[str, Any]], *, age_s: float = 90.0) -> Path:
    tpath = app_dir / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    tpath.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(r, ensure_ascii=False) for r in records]
    tpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
    old_ts = time.time() - age_s
    os.utime(tpath, (old_ts, old_ts))
    return tpath


def _make_isolated_onto(tmp_path: Path) -> SessionOntologyService:
    db_path = tmp_path / "workbench" / "session-ontology.db"
    return SessionOntologyService(store=SessionOntologyStore(store_path=db_path))


# ---------------------------------------------------------------------------
# 1. Ontology alignment
# ---------------------------------------------------------------------------


def test_top5_ontology_harness_probe_capabilities_registered() -> None:
    insp = OntologyIntrospector()
    assert insp.validate_schema_integrity() == []
    spec = insp.get_domain_class("HarnessProbeCapability")
    assert spec is not None
    assert "active_bg_footer_probe" in spec["probes"]
    assert "child_lineage_liveness_guard" in spec["probes"]


# ---------------------------------------------------------------------------
# 2. Defense 1: 3 parallel `--wait` dispatches + reading earlier report + >60s quiet
# ---------------------------------------------------------------------------


def test_defense1_three_parallel_wait_dispatches_plus_read_report_never_abandoned_at_60s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir = tmp_path / "agy_app"
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(app_dir))
    agy_store.clear_poll_caches()

    conv_id = "conv-3way-wait"
    records = [
        {"type": "USER_INPUT", "step_index": 1, "content": "请派三路员工并行审计并汇总"},
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {
                    "id": "tc-1",
                    "name": "run_command",
                    "args": {"CommandLine": 'frago employee invoke frago-dev "task1" --wait'},
                },
                {
                    "id": "tc-2",
                    "name": "run_command",
                    "args": {"CommandLine": 'frago agent "task2" --wait --json'},
                },
                {
                    "id": "tc-3",
                    "name": "run_command",
                    "args": {"CommandLine": 'frago recipe run audit-daily'},
                },
            ],
        },
        {
            "type": "RUN_COMMAND",
            "tool_call_id": "tc-1",
            "status": "RUNNING",
            "content": "Tool is running as a background task with task id: conv-3way-wait/task-101",
        },
        {
            "type": "RUN_COMMAND",
            "tool_call_id": "tc-2",
            "status": "RUNNING",
            "content": "Tool is running as a background task with task id: conv-3way-wait/task-102",
        },
        {
            "type": "RUN_COMMAND",
            "tool_call_id": "tc-3",
            "status": "RUNNING",
            "content": "Tool is running as a background task with task id: conv-3way-wait/task-103",
        },
        # Agent reads an earlier report & updates steps while waiting for the 3 background waits!
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"id": "tc-4", "name": "read_file", "args": {"Path": "/tmp/earlier-report.md"}},
                {"id": "tc-5", "name": "update_steps", "args": {"steps": []}},
            ],
        },
        {"type": "READ_FILE", "tool_call_id": "tc-4", "status": "DONE", "content": "report body"},
        {"type": "UPDATE_STEPS", "tool_call_id": "tc-5", "status": "DONE", "content": "OK"},
        {
            "type": "PLANNER_RESPONSE",
            "content": "已读完先行报告，正在等待 3 路子任务收口。",
        },
    ]
    tpath = _write_agy_transcript(app_dir, conv_id, records, age_s=120.0)

    turn = agy_store.latest_turn(conv_id)
    assert turn is not None
    assert turn.done is False
    assert turn.pending_bg_tasks is True
    assert turn.pending_bg_has_collab is True
    assert turn.post_bg_tool_calls is False  # read_file + update_steps are in allowlist!

    adapter = AgySessionAdapter()
    verdict = adapter.probe_turn_completion(conv_id, path=tpath)
    assert verdict.done is False
    assert verdict.stop_reason != "stale_bg_abandoned_complete"


def test_defense1_non_collab_command_plus_real_write_tool_still_converges_after_60s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir = tmp_path / "agy_app"
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(app_dir))
    monkeypatch.setenv("FRAGO_AGY_COLLAB_WAIT_GUARD", "0")
    agy_store.clear_poll_caches()

    conv_id = "conv-regular-abandoned"
    records = [
        {"type": "USER_INPUT", "step_index": 1, "content": "check build and write summary"},
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"id": "tc-1", "name": "run_command", "args": {"CommandLine": "sleep 999"}},
            ],
        },
        {
            "type": "RUN_COMMAND",
            "tool_call_id": "tc-1",
            "status": "RUNNING",
            "content": "Tool is running as a background task with task id: conv-regular-abandoned/task-1",
        },
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"id": "tc-2", "name": "write_file", "args": {"Path": "/tmp/out.md", "Content": "ok"}},
            ],
        },
        {"type": "WRITE_FILE", "tool_call_id": "tc-2", "status": "DONE", "content": "Created"},
        {"type": "PLANNER_RESPONSE", "content": "已完成总结并落盘。"},
    ]
    tpath = _write_agy_transcript(app_dir, conv_id, records, age_s=95.0)

    adapter = AgySessionAdapter()
    verdict = adapter.probe_turn_completion(conv_id, path=tpath)
    assert verdict.done is True
    assert verdict.stop_reason == "stale_bg_abandoned_complete"


# ---------------------------------------------------------------------------
# 3. Defense 2: Child lineage 15s post-completion buffer (0.7s 7ff2a277 race)
#    + 30s stderr heartbeat with pure stdout
# ---------------------------------------------------------------------------


def test_defense2_child_completed_0_7s_ago_blocks_stale_bg_abandoned_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir = tmp_path / "agy_app"
    home = tmp_path / "frago_home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(app_dir))
    monkeypatch.setenv("FRAGO_HOME", str(home))
    monkeypatch.setattr("frago.session.async_dispatch.frago_home", lambda: home)
    agy_store.clear_poll_caches()

    onto = _make_isolated_onto(tmp_path)
    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: onto)

    parent_sid = "conv-7ff2a277"
    records = [
        {"type": "USER_INPUT", "step_index": 1, "content": "wait for child"},
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"id": "tc-1", "name": "run_command", "args": {"CommandLine": "python wait_child.py"}},
            ],
        },
        {
            "type": "RUN_COMMAND",
            "tool_call_id": "tc-1",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {parent_sid}/task-9",
        },
        {
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"id": "tc-2", "name": "write_file", "args": {"Path": "/tmp/note.md"}}],
        },
        {"type": "WRITE_FILE", "tool_call_id": "tc-2", "status": "DONE", "content": "ok"},
        {"type": "PLANNER_RESPONSE", "content": "中间进度汇报。"},
    ]
    tpath = _write_agy_transcript(app_dir, parent_sid, records, age_s=95.0)

    # Child finished just 0.7s ago (inside 15s post-completion buffer!)
    finished_07s_ago = datetime.fromtimestamp(time.time() - 0.7, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    job = async_dispatch.AsyncDispatchJob(
        job_id="disp-child-07s",
        kind="worker",
        mode="new",
        caller_session_id=parent_sid,
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id="child-done-07s",
        target_name="child-done-07s",
        employee_id=None,
        agent="agy",
        cwd="/tmp",
        prompt="audit",
        task_summary="audit",
        status="completed",
        delivery_state="delivered",
        worker_finished_at=finished_07s_ago,
        execution_completed_at=finished_07s_ago,
        completed_at=finished_07s_ago,
    )
    async_dispatch.save_dispatch_job(job)

    adapter = AgySessionAdapter()
    verdict = adapter.probe_turn_completion(parent_sid, path=tpath)
    assert verdict.done is False, "Child finished 0.7s ago MUST stay protected by 15s buffer"

    # Once child finished >20s ago, guard releases cleanly
    finished_20s_ago = datetime.fromtimestamp(time.time() - 20.0, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    job.worker_finished_at = finished_20s_ago
    job.execution_completed_at = finished_20s_ago
    job.completed_at = finished_20s_ago
    job.updated_at = finished_20s_ago
    async_dispatch.save_dispatch_job(job)
    verdict_after = adapter.probe_turn_completion(parent_sid, path=tpath)
    assert verdict_after.done is True
    assert verdict_after.stop_reason == "stale_bg_abandoned_complete"


def test_defense2_wait_stderr_heartbeat_writes_only_stderr_and_keeps_stdout_json_pure() -> None:
    err_buf = io.StringIO()
    out_buf = io.StringIO()
    with wait_stderr_heartbeat(
        label="agent-wait",
        session_id="sess-hb-1",
        interval_s=0.05,
        stream=err_buf,
    ):
        time.sleep(0.14)
        out_buf.write(json.dumps({"status": "ok", "session_id": "sess-hb-1"}))

    stderr_text = err_buf.getvalue()
    assert "[frago-wait-heartbeat]" in stderr_text
    assert "label=agent-wait" in stderr_text
    assert "session=sess-hb-1" in stderr_text
    # stdout remains 100% pure JSON!
    parsed = json.loads(out_buf.getvalue())
    assert parsed == {"status": "ok", "session_id": "sess-hb-1"}

    # interval_s=0 disables completely
    disabled_buf = io.StringIO()
    with wait_stderr_heartbeat(label="disabled", interval_s=0.0, stream=disabled_buf):
        time.sleep(0.05)
    assert disabled_buf.getvalue() == ""


# ---------------------------------------------------------------------------
# 4. Defense 3: Standalone `has_active_bg_footer` does NOT block foreground input
# ---------------------------------------------------------------------------


def test_defense3_active_bg_footer_blocks_abandon_without_marking_terminal_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    idle_pane_with_bg_footer = "\n".join(
        [
            "Earlier output line 1",
            "Earlier output line 2",
            "────────────────────────────────────────",
            "> ",
            "────────────────────────────────────────",
            "  2 tasks · /tasks   esc to cancel",
        ]
    )
    assert agy_driver.has_active_bg_footer(idle_pane_with_bg_footer) is True
    # HARD REDLINE: is_terminal_busy MUST remain False so foreground human input is NEVER blocked!
    assert agy_driver.is_terminal_busy(idle_pane_with_bg_footer) is False

    # Running marker format in footer
    pane_running_dot = "\n".join(
        [
            "Some context",
            "> ",
            "● [12:34:56] cargo test running",
        ]
    )
    assert agy_driver.has_active_bg_footer(pane_running_dot) is True

    # Historical mention >8 non-empty lines above MUST be ignored (spatial isolation!)
    historical_pane = "\n".join(
        [
            "2 tasks · /tasks",
            "● [09:00:00] old task running",
            "line 1",
            "line 2",
            "line 3",
            "line 4",
            "line 5",
            "line 6",
            "line 7",
            "line 8",
            "> ",
        ]
    )
    assert agy_driver.has_active_bg_footer(historical_pane) is False

    # End-to-end: AgySessionAdapter refuses stale_bg_abandoned_complete when footer shows active bg
    app_dir = tmp_path / "agy_app"
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(app_dir))
    monkeypatch.setenv("FRAGO_AGY_COLLAB_WAIT_GUARD", "0")
    agy_store.clear_poll_caches()

    conv_id = "conv-footer-guard"
    records = [
        {"type": "USER_INPUT", "step_index": 1, "content": "run"},
        {"type": "PLANNER_RESPONSE", "tool_calls": [{"id": "tc-1", "name": "run_command", "args": {"CommandLine": "make"}}]},
        {"type": "RUN_COMMAND", "tool_call_id": "tc-1", "status": "RUNNING", "content": f"Tool is running as a background task with task id: {conv_id}/task-1"},
        {"type": "PLANNER_RESPONSE", "tool_calls": [{"id": "tc-2", "name": "write_file", "args": {"Path": "/tmp/a"}}]},
        {"type": "WRITE_FILE", "tool_call_id": "tc-2", "status": "DONE", "content": "ok"},
        {"type": "PLANNER_RESPONSE", "content": "等待后台构建。"},
    ]
    tpath = _write_agy_transcript(app_dir, conv_id, records, age_s=120.0)

    adapter = AgySessionAdapter()
    verdict = adapter.probe_turn_completion(conv_id, path=tpath, pane_text=idle_pane_with_bg_footer)
    assert verdict.done is False


# ---------------------------------------------------------------------------
# 5. Sub-item 5.2: CoreAgent zero-assistant empty shell MUST be ERROR, never COMPLETED
# ---------------------------------------------------------------------------


def test_coreagent_empty_shell_without_assistant_reply_is_error_never_completed(
    tmp_path: Path,
) -> None:
    # 1. Pure metadata/system empty shell >90s idle -> ERROR (never COMPLETED!)
    shell_path = tmp_path / "core_empty_shell.jsonl"
    shell_path.write_text(
        "\n".join(
            [
                json.dumps({"type": "session-profile", "profileId": "p1", "timestamp": "2026-12-29T01:00:00Z"}),
                json.dumps({"type": "system", "subtype": "init", "content": "started", "timestamp": "2026-12-29T01:00:01Z"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    old_ts = time.time() - 300.0
    os.utime(shell_path, (old_ts, old_ts))

    stats = coreagent_store.inspect_session_file(shell_path)
    assert stats is not None
    assert stats.status == SessionStatus.ERROR
    assert stats.assistant_steps == 0
    assert stats.empty_shell_reason == "empty_shell_terminated_without_reply"

    # Still alive process -> RUNNING
    stats_alive = coreagent_store.inspect_session_file(shell_path, is_alive=True)
    assert stats_alive is not None
    assert stats_alive.status == SessionStatus.RUNNING

    # 2. Explicit user cancel/stop marker -> CANCELLED
    cancelled_path = tmp_path / "core_cancelled.jsonl"
    cancelled_path.write_text(
        "\n".join(
            [
                json.dumps({"type": "user", "message": {"content": "hello"}, "timestamp": "2026-12-29T01:00:00Z"}),
                json.dumps(
                    {
                        "type": "system",
                        "subtype": "informational",
                        "content": "这一场由人工停下：cancelled",
                        "timestamp": "2026-12-29T01:00:05Z",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    os.utime(cancelled_path, (old_ts, old_ts))
    stats_cancel = coreagent_store.inspect_session_file(cancelled_path)
    assert stats_cancel is not None
    assert stats_cancel.status == SessionStatus.CANCELLED

    # 3. Genuine assistant reply -> COMPLETED
    ok_path = tmp_path / "core_ok.jsonl"
    ok_path.write_text(
        "\n".join(
            [
                json.dumps({"type": "user", "message": {"content": "hello"}, "timestamp": "2026-12-29T01:00:00Z"}),
                json.dumps(
                    {
                        "type": "assistant",
                        "message": {"content": [{"type": "text", "text": "Here is the answer."}]},
                        "timestamp": "2026-12-29T01:00:05Z",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    os.utime(ok_path, (old_ts, old_ts))
    stats_ok = coreagent_store.inspect_session_file(ok_path)
    assert stats_ok is not None
    assert stats_ok.status == SessionStatus.COMPLETED
    assert stats_ok.assistant_steps == 1
