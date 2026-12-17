"""Regression tests for #150 (and cross-driver debounce base for #174).

1. agy._AgyNeedsInput: drop bare word match, keep explicit auth error phrases, skip wrapped
   multi-line thought/assistant/tool blocks even when header scrolls above tail window.
2. tmux_session: cross-driver multi-poll debounce & active transcript progress suppression.
3. schedule_executor: explicit handling for turn_status == "needs_input" (never EMPTY_OUTPUT).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from frago.agent_driver.driver import AgentDriver, CompletionVerdict, PaneMatcher
from frago.agent_driver.drivers import agy as agy_driver
from frago.agent_driver.tmux_session import TmuxAgentSession, TurnResult
from frago.agent_driver.transcript_source import JsonlTranscriptSource
from frago.server.services import schedule_executor as ex
from tests.agent_driver.test_tmux_session import FakeTmux, _no_sleep

READY_FOOTER = ">\n\n? for shortcuts                                          Gemini 4 Neon · high\n"
TRUST_PANE = (
    "Accessing workspace:\n"
    "\n"
    "/tmp/agy-spike-fresh-a\n"
    "\n"
    "Do you trust the contents of this project?\n"
    "\n"
    "Antigravity CLI requires permission to read, edit, and execute files here.\n"
    "\n"
    "> Yes, I trust this folder\n"
    "  No, exit\n"
)


# ── 1. agy._AgyNeedsInput ───────────────────────────────────────────────────
# T-01 · 裸词与代码符号零误杀
def test_t01_agy_needs_input_rejects_bare_word_and_code_identifiers() -> None:
    samples = [
        "http.StatusUnauthorized",
        "StatusUnauthorized",
        "ErrUnauthorized = errors.New('unauthorized')",
        "The endpoint returned unauthorized in the dry run.",
        "status=unauthorized\n" + READY_FOOTER,
        "return unauthorized\n",
    ]
    for pane in samples:
        assert agy_driver._NEEDS_INPUT.matches(pane) is False, f"unexpected match: {pane!r}"


# T-02 · Issue #150 原文折行思考块复现（非就绪与就绪双态）+ 含显式错误短语的折行思考块
def test_t02_agy_needs_input_issue_150_wrapped_thought_block() -> None:
    issue_pane = (
        "○ Thought for 4s · Checking safety policy to prevent any\n"
        "    unauthorized external action...\n"
        "───\n"
        ">\n"
        "───\n"
    )
    assert agy_driver._NEEDS_INPUT.matches(issue_pane) is False
    assert agy_driver._NEEDS_INPUT.matches(issue_pane + READY_FOOTER) is False

    wrapped_thought_with_explicit_phrases = (
        "○ Thought for 18s · I should inspect the auth handler test suite where\n"
        "Error: invalid api key or 401 Unauthorized and Please run /login\n"
        "Authentication failed might appear in fixtures before patching the regex.\n"
        "\n"
        + READY_FOOTER
    )
    assert agy_driver._NEEDS_INPUT.matches(wrapped_thought_with_explicit_phrases) is False


# T-03 · 超长折行思考块（>12 行，块头滚出窗口）
def test_t03_agy_needs_input_long_wrapped_thought_block_header_scrolled_out() -> None:
    long_thought_lines = (
        ["○ Thought for 42s · Reviewing every case in the auth test matrix:"]
        + [f"wrapped thought continuation line {i}" for i in range(15)]
        + [
            "Error: invalid api key in test fixture",
            "401 Unauthorized sample line",
            "Please run /login to reproduce",
        ]
    )
    base = "\n".join(long_thought_lines)
    assert agy_driver._NEEDS_INPUT.matches(base + "\n\n" + READY_FOOTER) is False
    assert agy_driver._NEEDS_INPUT.matches(base + "\n") is False


# T-04 · 折行助手正文（●/⏺）与工具输出（⎿）
def test_t04_agy_needs_input_wrapped_assistant_and_tool_blocks() -> None:
    wrapped_assistant_dot = (
        "● 排查结论如下：旧正则在下面这些示例行上发生误判\n"
        "Error: invalid api key\n"
        "401 Unauthorized\n"
        "\n"
        + READY_FOOTER
    )
    assert agy_driver._NEEDS_INPUT.matches(wrapped_assistant_dot) is False

    wrapped_assistant_tri = (
        "⏺ 检查日志里可能出现的鉴权错误样例\n"
        "Error: Authentication failed\n"
        "Please run /login to continue\n"
        "\n"
        + READY_FOOTER
    )
    assert agy_driver._NEEDS_INPUT.matches(wrapped_assistant_tri) is False

    wrapped_tool = (
        "⎿ read_file(tests/test_auth.py)\n"
        "  42 │ Error: Authentication failed\n"
        "Please run /login to continue\n"
        "\n"
        + READY_FOOTER
    )
    assert agy_driver._NEEDS_INPUT.matches(wrapped_tool) is False


# T-05 · 块结束后真实认证墙与信任弹窗零漏判
def test_t05_agy_needs_input_real_auth_wall_and_trust_after_block_end() -> None:
    real_errors_after_reply = (
        "● 上一轮已完成。\n"
        "\n"
        "Error: invalid api key provided\n"
        "\n"
        + READY_FOOTER
    )
    assert agy_driver._NEEDS_INPUT.matches(real_errors_after_reply) is True

    real_error_after_divider = (
        "○ Thought for 3s · finishing up\n"
        "────────────────────────────\n"
        "401 Unauthorized: session expired\n"
        + READY_FOOTER
    )
    assert agy_driver._NEEDS_INPUT.matches(real_error_after_divider) is True

    ready_prompts = [
        "Error: invalid api key provided",
        "API error (attempt 1): UNAUTHENTICATED (code 401)",
        "401 Unauthorized: check credentials",
        "Error: Authentication failed",
        "Please run /login to continue",
        "Quota exceeded for current plan",
    ]
    for prompt_line in ready_prompts:
        pane = f"{prompt_line}\n\n{READY_FOOTER}"
        assert agy_driver._NEEDS_INPUT.matches(pane) is True, prompt_line

    assert agy_driver._NEEDS_INPUT.matches(TRUST_PANE) is True

    non_ready_wall = (
        "Authentication failed\n"
        "Please run /login\n"
        "Error: invalid api key\n"
    )
    assert agy_driver._NEEDS_INPUT.matches(non_ready_wall) is True


# T-06 · 忙碌态无条件抑制
def test_t06_agy_needs_input_busy_state_always_suppressed() -> None:
    busy_spinner = (
        "Error: 401 Unauthorized\n"
        "⣻  Generating...\n"
        "esc to cancel                                          Gemini 4 Argon · high\n"
    )
    assert agy_driver._NEEDS_INPUT.matches(busy_spinner) is False
    assert agy_driver._NEEDS_INPUT.matches("Error: invalid api key\nesc to cancel\n") is False


# ── 2. tmux_session cross-driver debounce & transcript suppression ───────────
# T-07 · 单帧/双帧瞬态抓屏防抖
def test_t07_tmux_session_debounces_transient_single_frame_needs_input(monkeypatch) -> None:
    """Single-frame or 2-frame transient needs_input match must NOT abort a healthy turn."""
    monkeypatch.setenv("FRAGO_NEEDS_INPUT_CONFIRM_POLLS", "3")
    driver = AgentDriver(
        agent_type="mock-debounce",
        launch_command=lambda _ctx: "mock",
        ready_signal=PaneMatcher("ready", r"READY"),
        submit=lambda _s, _p: None,
        done_signal=PaneMatcher("done", r"^DONE$"),
        needs_input_signal=PaneMatcher("ni", r"NEED_HUMAN"),
        extract=lambda d: d.replace("DONE", "").strip(),
    )
    panes = [
        "READY",           # pre-snapshot
        "NEED_HUMAN",      # poll 1: streak=1 (<3)
        "NEED_HUMAN",      # poll 2: streak=2 (<3)
        "still working",   # poll 3: streak resets to 0
        "NEED_HUMAN",      # poll 4: streak=1 (<3)
        "all good\nDONE",  # poll 5: done!
        "all good\nDONE",  # full scrollback
    ]
    sess = TmuxAgentSession(
        "s-debounce",
        driver,
        cwd="/tmp",
        runner=FakeTmux(panes),
        sleep=_no_sleep,
    )
    res = sess.send("go", timeout_s=10)
    assert res.status == "ok"
    assert "all good" in res.text


# T-08 · 文件型转录推进期间跨源抑制
def test_t08_tmux_session_suppresses_needs_input_while_transcript_advances(
    tmp_path: Path, monkeypatch
) -> None:
    """While transcript file keeps growing (active tool calls/thinking), even persistent pane
    needs_input matches are suppressed until the turn completes normally."""
    monkeypatch.setenv("FRAGO_NEEDS_INPUT_CONFIRM_POLLS", "2")
    monkeypatch.setenv("FRAGO_NEEDS_INPUT_TRANSCRIPT_QUIET_S", "2.0")

    tfile = tmp_path / "transcript.jsonl"
    tfile.write_text('{"step":0}\n', encoding="utf-8")

    now = [0.0]

    def fake_clock() -> float:
        now[0] += 0.5
        return now[0]

    submitted = [False]
    poll_num = [0]

    def fake_submit(_sess: TmuxAgentSession, _prompt: str) -> None:
        submitted[0] = True

    def fake_probe(_sess: TmuxAgentSession) -> CompletionVerdict | None:
        if not submitted[0]:
            return CompletionVerdict(done=True, text="prev", marker="turn-0")
        poll_num[0] += 1
        # Simulate active transcript appends on polls 1..4
        if poll_num[0] <= 4:
            with tfile.open("a", encoding="utf-8") as fh:
                fh.write(f'{"step":{poll_num[0]}}\n')
            return CompletionVerdict(done=False, text=None, marker="turn-1")
        return CompletionVerdict(done=True, text="final verified answer", marker="turn-1")

    driver = AgentDriver(
        agent_type="mock-ts",
        launch_command=lambda _ctx: "mock",
        ready_signal=PaneMatcher("ready", r"READY"),
        submit=fake_submit,
        done_signal=PaneMatcher("done", r"^DONE$"),
        needs_input_signal=PaneMatcher("ni", r"NEED_HUMAN"),
        extract=lambda d: d,
        completion_probe=fake_probe,
        transcript_source=lambda _s: JsonlTranscriptSource("agy", lambda: tfile),
    )

    # Every single poll frame shows NEED_HUMAN, yet active transcript progress suppresses false kill.
    sess = TmuxAgentSession(
        "s-active-ts",
        driver,
        cwd=str(tmp_path),
        runner=FakeTmux(["READY", "NEED_HUMAN"]),
        sleep=_no_sleep,
        clock=fake_clock,
    )
    res = sess.send("run", timeout_s=30)
    assert res.status == "ok"
    assert res.text == "final verified answer"


# T-09 · 非文件型转录源（poll_once）跨源抑制
def test_t09_tmux_session_poll_based_transcript_source_also_suppresses_needs_input(
    monkeypatch,
) -> None:
    """Non-file TranscriptSource (e.g. SQLite-backed poll_once) also suppresses mid-turn false kill."""
    monkeypatch.setenv("FRAGO_NEEDS_INPUT_CONFIRM_POLLS", "2")
    monkeypatch.setenv("FRAGO_NEEDS_INPUT_TRANSCRIPT_QUIET_S", "2.0")

    class _FakePollSource:
        native_session_id = "ses-sqlite-1"

        def __init__(self) -> None:
            self._polls = 0

        def seek_to_end(self) -> None:
            pass

        def poll_once(self) -> list[object]:
            self._polls += 1
            return [object()] if self._polls <= 3 else []

    calls = [0]

    def fake_probe(_sess: TmuxAgentSession) -> CompletionVerdict | None:
        calls[0] += 1
        if calls[0] >= 4:
            return CompletionVerdict(done=True, text="sqlite done", marker="m2")
        return CompletionVerdict(done=False, text=None, marker="m1")

    now = [0.0]

    def fake_clock() -> float:
        now[0] += 0.4
        return now[0]

    driver = AgentDriver(
        agent_type="mock-sqlite",
        launch_command=lambda _ctx: "mock",
        ready_signal=PaneMatcher("ready", r"READY"),
        submit=lambda _s, _p: None,
        done_signal=PaneMatcher("done", r"^DONE$"),
        needs_input_signal=PaneMatcher("ni", r"NEED_HUMAN"),
        extract=lambda d: d,
        completion_probe=fake_probe,
        transcript_source=lambda _s: _FakePollSource(),
    )
    sess = TmuxAgentSession(
        "s-sqlite",
        driver,
        cwd="/tmp",
        runner=FakeTmux(["READY", "NEED_HUMAN"]),
        sleep=_no_sleep,
        clock=fake_clock,
    )
    res = sess.send("run", timeout_s=30)
    assert res.status == "ok"
    assert res.text == "sqlite done"


# T-10 · 转录静默超窗 + 连续 3 帧命中真实触发
def test_t10_tmux_session_fires_needs_input_after_transcript_quiet_and_confirm_polls(
    tmp_path: Path, monkeypatch
) -> None:
    """Once transcript stops advancing past the quiet window, persistent needs_input fires."""
    monkeypatch.setenv("FRAGO_NEEDS_INPUT_CONFIRM_POLLS", "3")
    monkeypatch.setenv("FRAGO_NEEDS_INPUT_TRANSCRIPT_QUIET_S", "1.0")

    tfile = tmp_path / "transcript.jsonl"
    tfile.write_text('{"step":0}\n', encoding="utf-8")

    now = [0.0]

    def fake_clock() -> float:
        now[0] += 0.6
        return now[0]

    submitted = [False]
    grew_once = [False]

    def fake_submit(_sess: TmuxAgentSession, _prompt: str) -> None:
        submitted[0] = True

    def fake_probe(_sess: TmuxAgentSession) -> CompletionVerdict | None:
        if not submitted[0]:
            return CompletionVerdict(done=True, text="prev", marker="turn-0")
        if not grew_once[0]:
            grew_once[0] = True
            with tfile.open("a", encoding="utf-8") as fh:
                fh.write('{"step":1}\n')
        return CompletionVerdict(done=False, text=None, marker="turn-1")

    driver = AgentDriver(
        agent_type="mock-ts-stop",
        launch_command=lambda _ctx: "mock",
        ready_signal=PaneMatcher("ready", r"READY"),
        submit=fake_submit,
        done_signal=PaneMatcher("done", r"^DONE$"),
        needs_input_signal=PaneMatcher("ni", r"NEED_HUMAN"),
        extract=lambda d: d,
        completion_probe=fake_probe,
        transcript_source=lambda _s: JsonlTranscriptSource("agy", lambda: tfile),
    )
    sess = TmuxAgentSession(
        "s-real-ni",
        driver,
        cwd=str(tmp_path),
        runner=FakeTmux(["READY", "NEED_HUMAN"]),
        sleep=_no_sleep,
        clock=fake_clock,
    )
    res = sess.send("run", timeout_s=30)
    assert res.status == "needs_input"


# ── 3. schedule_executor explicit needs_input branch ────────────────────────
def _patch_ontology_store(tmp_path: Path, monkeypatch) -> object:
    from frago.session import service as session_service_mod
    from frago.session import store as session_store_mod
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    store = SessionOntologyStore(
        tmp_path / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    svc = SessionOntologyService(store)
    monkeypatch.setattr(session_store_mod, "_DEFAULT_SESSION_STORE", store)
    monkeypatch.setattr(session_service_mod, "_DEFAULT_SESSION_SERVICE", svc)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)
    return store


# T-11 · agy 员工 needs_input 分支与脱敏
def test_t11_schedule_executor_handles_employee_needs_input_without_empty_output(
    tmp_path: Path, monkeypatch
) -> None:
    """turn_status == 'needs_input' must return EMPLOYEE_NEEDS_INPUT (exit_code=2), never EMPTY_OUTPUT."""
    from frago.agent_driver import SessionLauncher
    from frago.employee.store import EmployeePostRecord, save_post

    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
    emp_cwd = tmp_path / "emp-cwd"
    emp_cwd.mkdir(parents=True, exist_ok=True)
    save_post(
        EmployeePostRecord(
            member_post_id="agy-ni-emp",
            title="巡检专员",
            description="测试等待人工介入分支",
            agent_kernel="agy",
            kernel_mode="pinned",
            cwd=str(emp_cwd),
        )
    )

    store = _patch_ontology_store(tmp_path, monkeypatch)
    monkeypatch.setattr("frago.init.agent_core.enforce_role_kernel", lambda _d: "agy")

    secret = "sk-secret-ni-token-99999"
    monkeypatch.setattr(
        SessionLauncher,
        "run",
        lambda self, _p, **_kw: TurnResult(
            text="",
            raw_delta=f"Error: 401 Unauthorized api_key={secret}\nPlease run /login\n",
            status="needs_input",
            duration_ms=1500,
            canonical_session_id="agy-ni-sid-001",
            tmux_name="frago-agent-agy-ni-sid-001",
        ),
    )

    s = {
        "id": "sch_ni_1",
        "name": "早班巡检",
        "kind": "employee",
        "employee_id": "agy-ni-emp",
        "prompt": "跑巡检",
    }
    out = ex.execute_employee(s, timeout=60, triggered_at=datetime(2026, 12, 17, 9, 0, 0))
    assert out.ok is False
    assert out.exit_code == 2
    assert out.payload.get("error_code") == "EMPLOYEE_NEEDS_INPUT"
    assert out.payload.get("employee_id") == "agy-ni-emp"
    assert out.payload.get("status") == "needs_input"
    assert out.payload.get("session_id") == "agy-ni-sid-001"
    assert out.payload.get("reason")
    assert secret not in str(out.payload.get("reason"))
    assert "EMPTY_OUTPUT" not in out.error
    assert "等待人工介入" in out.error
    assert "session=agy-ni-sid-001" in out.error
    assert "status=" not in out.error
    assert "exit_code" not in out.error
    assert secret not in out.error
    rec = store.get("agy-ni-sid-001")
    assert rec is not None
    assert rec.lifecycle_state == "error"


# T-12 · coreagent 员工 needs_input 分支
def test_t12_schedule_executor_handles_coreagent_employee_needs_input(
    tmp_path: Path, monkeypatch
) -> None:
    """CoreAgent employee returning status='needs_input' also hits EMPLOYEE_NEEDS_INPUT branch."""
    from frago.agent_driver import driver as driver_mod
    from frago.agent_driver import kernel_backend as kb_mod
    from frago.employee.store import EmployeePostRecord, save_post

    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
    emp_cwd = tmp_path / "emp-cwd-core"
    emp_cwd.mkdir(parents=True, exist_ok=True)
    save_post(
        EmployeePostRecord(
            member_post_id="core-ni-emp",
            title="内核专员",
            description="测试内核等待介入",
            agent_kernel="coreagent",
            kernel_mode="pinned",
            cwd=str(emp_cwd),
        )
    )

    store = _patch_ontology_store(tmp_path, monkeypatch)
    monkeypatch.setattr("frago.init.agent_core.enforce_role_kernel", lambda _d: "coreagent")
    monkeypatch.setattr(driver_mod, "runs_on_kernel", lambda k: k == "coreagent")
    monkeypatch.setattr(kb_mod, "new_session_id", lambda: "core_ni_sid_002")
    monkeypatch.setattr(
        kb_mod,
        "run_turn",
        lambda _p, **_kw: SimpleNamespace(status="needs_input", text="Error: invalid api key"),
    )

    s = {
        "id": "sch_ni_2",
        "name": "内核巡检",
        "kind": "employee",
        "employee_id": "core-ni-emp",
        "prompt": "跑巡检",
    }
    out = ex.execute_employee(s, timeout=60, triggered_at=datetime(2026, 12, 17, 9, 0, 0))
    assert out.ok is False
    assert out.exit_code == 2
    assert out.payload.get("error_code") == "EMPLOYEE_NEEDS_INPUT"
    assert out.payload.get("status") == "needs_input"
    assert out.payload.get("session_id") == "core_ni_sid_002"
    assert "EMPTY_OUTPUT" not in out.error
    assert "core_ni_sid_002" in out.error
    assert "等待人工介入" in out.error
    rec = store.get("core_ni_sid_002")
    assert rec is not None
    assert rec.lifecycle_state == "error"


# T-13 · 静默冷却窗与无进展宽限环境变量非有限值防御（inf / nan / 负数）
def test_t13_needs_input_quiet_env_rejects_non_finite_values(monkeypatch) -> None:
    from frago.agent_driver import tmux_session as ts_mod

    for bad in ("inf", "-inf", "nan", "NaN", "-0.5", "not-a-number"):
        monkeypatch.setenv("FRAGO_NEEDS_INPUT_TRANSCRIPT_QUIET_S", bad)
        assert ts_mod._needs_input_transcript_quiet_s() == ts_mod.DEFAULT_NEEDS_INPUT_TRANSCRIPT_QUIET_S

    monkeypatch.setenv("FRAGO_NEEDS_INPUT_TRANSCRIPT_QUIET_S", "2.5")
    assert ts_mod._needs_input_transcript_quiet_s() == 2.5

    for bad in ("inf", "nan", "-1"):
        monkeypatch.setenv("FRAGO_TURN_NO_WORK_GRACE_S", bad)
        assert ts_mod._turn_no_work_grace_s() == ts_mod.DEFAULT_TURN_NO_WORK_GRACE_S


# T-14 · coreagent 员工 needs_input 空正文时回退 raw_delta 并脱敏
def test_t14_schedule_executor_coreagent_needs_input_falls_back_to_raw_delta(
    tmp_path: Path, monkeypatch
) -> None:
    from frago.agent_driver import driver as driver_mod
    from frago.agent_driver import kernel_backend as kb_mod
    from frago.employee.store import EmployeePostRecord, save_post

    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
    emp_cwd = tmp_path / "emp-cwd-core-delta"
    emp_cwd.mkdir(parents=True, exist_ok=True)
    save_post(
        EmployeePostRecord(
            member_post_id="core-ni-delta-emp",
            title="内核兜底专员",
            description="测试内核 raw_delta 兜底提取",
            agent_kernel="coreagent",
            kernel_mode="pinned",
            cwd=str(emp_cwd),
        )
    )

    _patch_ontology_store(tmp_path, monkeypatch)
    monkeypatch.setattr("frago.init.agent_core.enforce_role_kernel", lambda _d: "coreagent")
    monkeypatch.setattr(driver_mod, "runs_on_kernel", lambda k: k == "coreagent")
    monkeypatch.setattr(kb_mod, "new_session_id", lambda: "core_ni_delta_003")
    secret = "sk-core-delta-secret-55555"
    monkeypatch.setattr(
        kb_mod,
        "run_turn",
        lambda _p, **_kw: SimpleNamespace(
            status="needs_input",
            text="",
            raw_delta=f"Error: Authentication failed token={secret}\n",
        ),
    )

    s = {
        "id": "sch_ni_3",
        "name": "内核兜底巡检",
        "kind": "employee",
        "employee_id": "core-ni-delta-emp",
        "prompt": "跑巡检",
    }
    out = ex.execute_employee(s, timeout=60, triggered_at=datetime(2026, 12, 17, 9, 0, 0))
    assert out.ok is False
    assert out.exit_code == 2
    assert out.payload.get("error_code") == "EMPLOYEE_NEEDS_INPUT"
    assert out.payload.get("reason")
    assert secret not in str(out.payload.get("reason"))
    assert secret not in out.error
    assert "session=core_ni_delta_003" in out.error
    assert "status=" not in out.error
    assert "exit_code" not in out.error
