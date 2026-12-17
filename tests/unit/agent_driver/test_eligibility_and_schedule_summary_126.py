"""Regression tests for #126:
1. agy driver fast-fails on upstream `⚠ Eligibility Check` / `Eligibility check failed`
   banner once retries are exhausted and pane returns to ready screen (eliminating 180s wait).
2. schedule_executor populates `last_run.error` 3 elements (status/exit_code, redacted detail,
   session_id) within 300 chars and clearly distinguishes `完全没起步(0步/0工具)` vs
   `有过程无总结(N步/M工具)` on both employee and prompt failure/empty-output paths.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path

from frago.agent_driver.driver import load_driver
from frago.agent_driver.drivers import agy as agy_driver
from frago.agent_driver.tmux_session import TmuxAgentSession, TurnResult
from frago.server.services import schedule_executor as ex
from frago.session import agy_store
from tests.agent_driver.test_tmux_session import FakeTmux, _no_sleep

READY_PANE = (
    "╭────────────────────────────╮\n"
    ">\n"
    "────────────────────────────\n"
    "? for shortcuts                                             Gemini 4 Neon · high\n"
)

ELIGIBILITY_READY_PANE = (
    "╭────────────────────────────╮\n"
    "⚠ Eligibility Check\n"
    "Eligibility check failed: upstream EOF\n"
    ">\n"
    "────────────────────────────\n"
    "? for shortcuts                                             Gemini 4 Neon · high\n"
)

ELIGIBILITY_RETRYING_PANE = (
    "⚠ Eligibility Check\n"
    "Eligibility check failed: upstream EOF (retrying in 2s...)\n"
    ">\n"
    "? for shortcuts\n"
)

ELIGIBILITY_BUSY_PANE = (
    "⚠ Eligibility Check\n"
    "Eligibility check failed: upstream EOF\n"
    "⣻  Generating...\n"
    "esc to cancel\n"
)


# ── 1. agy Eligibility Check fast-fail banner ───────────────────────────────


def test_agy_eligibility_banner_fast_fails_before_claim_without_180s_wait(
    tmp_path: Path, monkeypatch
) -> None:
    """Cold-start `⚠ Eligibility Check` / `Eligibility check failed` on ready screen must
    immediately fast-fail in TmuxAgentSession.send instead of waiting 180s grace."""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
    monkeypatch.setenv("FRAGO_TURN_NO_WORK_GRACE_S", "180")
    agy_store.clear_poll_caches()
    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: None)
    monkeypatch.setattr(agy_driver, "_bound_session_id", lambda _s: None)

    now = [0.0]

    def fake_clock() -> float:
        now[0] += 0.2
        return now[0]

    drv = load_driver("agy")
    no_submit_drv = drv.__class__(
        **{
            **drv.__dict__,
            "submit": lambda _s, _p: None,
        }
    )
    panes = [
        READY_PANE,              # pre_snapshot (clean ready)
        READY_PANE,              # pre-submit baseline completion_probe (clean ready)
        ELIGIBILITY_READY_PANE,  # poll 1: upstream EOF back at ready screen
    ]
    sess = TmuxAgentSession(
        "agy-elig-126",
        no_submit_drv,
        cwd=str(tmp_path),
        runner=FakeTmux(panes),
        sleep=_no_sleep,
        clock=fake_clock,
    )
    res = sess.send("hello", timeout_s=300)
    assert res.status == "error"
    assert "Eligibility Check" in res.text
    assert "upstream EOF" in res.text
    # Fast-failed immediately without waiting anywhere near 180s!
    assert res.duration_ms < 5000


def test_agy_eligibility_banner_waits_while_retrying_or_busy_and_ignores_thought_blocks() -> None:
    """Do NOT fast-fail while spinner/retrying is active or when mentioned inside thought/reply blocks."""
    assert agy_driver._extract_fatal_pane_banner(ELIGIBILITY_READY_PANE) is not None
    assert agy_driver._extract_fatal_pane_banner(ELIGIBILITY_RETRYING_PANE) is None
    assert agy_driver._extract_fatal_pane_banner(ELIGIBILITY_BUSY_PANE) is None

    thought_prose = (
        "○ Thought for 6s · Inspecting issue 126 where\n"
        "⚠ Eligibility Check\n"
        "Eligibility check failed: upstream EOF\n"
        "caused a 180s wait.\n\n"
        + READY_PANE
    )
    assert agy_driver._extract_fatal_pane_banner(thought_prose) is None


# ── 2. schedule_executor 3-element error & stage distinction ────────────────


def test_employee_empty_output_and_error_distinguish_not_started_vs_midway(
    tmp_path: Path, monkeypatch
) -> None:
    """Verify both `完全没起步(0步/0工具)` and `有过程无总结(N步/M工具)` with 3-element error <= 300 chars."""
    from frago.agent_driver import SessionLauncher
    from frago.employee.store import EmployeePostRecord, save_post
    from frago.session import service as session_service_mod
    from frago.session import store as session_store_mod
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path / "agy-app"))
    emp_cwd = tmp_path / "emp-cwd"
    emp_cwd.mkdir(parents=True, exist_ok=True)
    save_post(
        EmployeePostRecord(
            member_post_id="agy-emp-126",
            title="排程核查专员",
            description="测试 126 三要素与阶段区分",
            agent_kernel="agy",
            kernel_mode="pinned",
            cwd=str(emp_cwd),
        )
    )

    store = SessionOntologyStore(
        tmp_path / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    svc = SessionOntologyService(store)
    monkeypatch.setattr(session_store_mod, "_DEFAULT_SESSION_STORE", store)
    monkeypatch.setattr(session_service_mod, "_DEFAULT_SESSION_SERVICE", svc)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)
    monkeypatch.setattr("frago.init.agent_core.enforce_role_kernel", lambda _d: "agy")
    monkeypatch.setattr(
        "frago.session.async_dispatch.dispatch_store_dir_readonly",
        lambda: tmp_path / "dispatches",
    )
    monkeypatch.setattr(
        "frago.session.async_dispatch.dispatch_store_dir",
        lambda: tmp_path / "dispatches",
    )

    s = {
        "id": "sch_126_emp",
        "name": "每日核查",
        "kind": "employee",
        "employee_id": "agy-emp-126",
        "prompt": "跑核查",
    }

    # Case A: Not started (0 steps / 0 tools) + secret redaction + <= 300 chars
    secret = "sk-super-secret-126-value"
    sid_zero = "agy-126-zero-001"
    monkeypatch.setattr(
        SessionLauncher,
        "run",
        lambda self, _p, **_kw: TurnResult(
            text=f"Error: Eligibility check failed: upstream EOF; api_key={secret} " + ("x" * 350),
            raw_delta="",
            status="error",
            duration_ms=400,
            canonical_session_id=sid_zero,
            tmux_name=f"frago-agent-{sid_zero}",
        ),
    )
    out_zero = ex.execute_employee(s, timeout=60, triggered_at=datetime(2026, 12, 17, 9, 0, 0))
    assert out_zero.ok is False
    assert out_zero.exit_code == 1
    assert len(out_zero.error) <= 300
    assert "status=error" in out_zero.error
    assert "exit_code=1" in out_zero.error
    assert "完全没起步(0步/0工具)" in out_zero.error
    assert "Eligibility check failed" in out_zero.error
    assert f"[session={sid_zero}]" in out_zero.error
    assert secret not in out_zero.error
    assert out_zero.payload.get("failure_stage") == "not_started"
    assert out_zero.payload.get("steps") == 0
    assert out_zero.payload.get("tool_calls") == 0

    # Case B: Midway no summary (executed steps & tool calls in agy transcript, but empty final output)
    sid_mid = "agy-126-midway-002"
    tpath = agy_store.transcript_path(sid_mid)
    tpath.parent.mkdir(parents=True, exist_ok=True)
    tpath.write_text(
        "\n".join(
            json.dumps(r, ensure_ascii=False)
            for r in [
                {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>run</USER_REQUEST>"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [{"name": "read_file"}, {"name": "run_command"}],
                },
                {"step_index": 2, "type": "PLANNER_RESPONSE", "thinking": "analyzing results"},
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        SessionLauncher,
        "run",
        lambda self, _p, **_kw: TurnResult(
            text="",
            raw_delta="Error: connection reset by peer\n",
            status="ok",
            duration_ms=12000,
            canonical_session_id=sid_mid,
            tmux_name=f"frago-agent-{sid_mid}",
        ),
    )
    out_mid = ex.execute_employee(s, timeout=60, triggered_at=datetime(2026, 12, 17, 9, 5, 0))
    assert out_mid.ok is False
    assert out_mid.exit_code == 1
    assert out_mid.payload.get("error_code") == "EMPTY_OUTPUT"
    assert out_mid.payload.get("failure_stage") == "midway_no_summary"
    assert out_mid.payload.get("steps") == 2
    assert out_mid.payload.get("tool_calls") == 2
    assert len(out_mid.error) <= 300
    assert "status=empty_output" in out_mid.error
    assert "exit_code=1" in out_mid.error
    assert "有过程无总结(2步/2工具)" in out_mid.error
    assert "connection reset by peer" in out_mid.error
    assert f"[session={sid_mid}]" in out_mid.error


def test_prompt_schedule_failure_includes_three_elements_redaction_and_stage(
    tmp_path: Path, monkeypatch
) -> None:
    """execute_prompt failure & empty-output paths also include 3 elements, redaction, and stage."""
    from frago.session import service as session_service_mod
    from frago.session import store as session_store_mod
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    monkeypatch.setattr(ex, "FRAGO_HOME", tmp_path)
    binary = tmp_path / "frago-core"
    binary.write_text("")
    monkeypatch.setattr("frago.init.hook_binary.get_hook_deploy_dir", lambda: tmp_path)
    monkeypatch.setattr("frago.init.hook_binary.get_binary_name", lambda: "frago-core")

    store = SessionOntologyStore(
        tmp_path / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    svc = SessionOntologyService(store)
    monkeypatch.setattr(session_store_mod, "_DEFAULT_SESSION_STORE", store)
    monkeypatch.setattr(session_service_mod, "_DEFAULT_SESSION_SERVICE", svc)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)

    # Case 1: CoreAgent ran 0 steps -> 完全没起步(0步/0工具) + redact secret
    secret = "sk-prompt-secret-token-777"
    monkeypatch.setattr(
        ex.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd,
            2,
            stdout="",
            stderr=f"upstream failed; api_key={secret}",
        ),
    )
    out1 = ex.execute_prompt("巡检", 60, cwd=str(tmp_path))
    assert out1.ok is False
    assert out1.exit_code == 2
    assert len(out1.error) <= 300
    assert "status=no_final_output" in out1.error
    assert "exit_code=2" in out1.error
    assert "完全没起步(0步/0工具)" in out1.error
    assert f"[session={out1.session_id}]" in out1.error
    assert secret not in out1.error
    assert out1.payload.get("failure_stage") == "not_started"

    # Case 2: CoreAgent executed multiple steps/tools in its session JSONL, then hit empty output
    from frago.server.services import coreagent_runner

    sid_mid = "core_126_prompt_midway_00000001"
    monkeypatch.setattr(coreagent_runner, "start_local_ops", lambda _title: sid_mid)
    sess_file = tmp_path / "coreagent" / "sessions" / f"{sid_mid}.jsonl"
    sess_file.parent.mkdir(parents=True, exist_ok=True)
    sess_file.write_text(
        "\n".join(
            json.dumps(r, ensure_ascii=False)
            for r in [
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
                            {"type": "tool_use", "id": "t2", "name": "Bash", "input": {}},
                        ],
                    },
                },
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "tool_use", "id": "t3", "name": "Bash", "input": {}}],
                    },
                },
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        ex.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd,
            0,
            stdout='{"type":"final","ok":true,"text":"   "}\n',
            stderr="",
        ),
    )
    out2 = ex.execute_prompt("巡检", 60, cwd=str(tmp_path))
    assert out2.ok is False
    assert len(out2.error) <= 300
    assert "status=empty_output" in out2.error
    assert "exit_code=0" in out2.error
    assert "有过程无总结(2步/3工具)" in out2.error
    assert "答案是空的" in out2.error
    assert f"[session={sid_mid}]" in out2.error
    assert out2.payload.get("failure_stage") == "midway_no_summary"


def test_retrying_network_banner_suppressed_and_long_prefix_preserves_session_tail() -> None:
    """Verify O4 (retrying network banner does not early fast-fail) and O6 (tail session_id preserved)."""
    retrying_net_pane = (
        "Error: connection reset by peer (retrying in 3s...)\n"
        + READY_PANE
    )
    assert agy_driver._extract_fatal_pane_banner(retrying_net_pane) is None

    sid = "sess-preserve-tail-1234567890"
    long_prefix = "数字员工 @" + ("超长岗位名" * 70) + " 执行失败"
    formatted = ex._format_schedule_failure_error(
        prefix=long_prefix,
        status="error",
        exit_code=1,
        detail="some error detail",
        session_id=sid,
        stage_label="完全没起步(0步/0工具)",
    )
    assert len(formatted) <= 290
    assert formatted.endswith(f" [session={sid}]")
