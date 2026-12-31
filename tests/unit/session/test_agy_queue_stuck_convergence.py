"""PM-RELEASE-20261217-AGY-QUEUE-STUCK-1 改造 2 回归测试：
1. AgySessionAdapter 唯一真源双静默收敛（形态 A 60s / 形态 B 600s）；
2. 任务日志持续写入重置双静默，不误杀活跃后台构建/测试；
3. 子代理 (invoke_subagent) 与工作流 (run_workflow) 严格归入形态 B（600s），绝不走形态 A（60s）；
4. 实时窗格处于忙碌态时阻断收敛；高频只读调用不传 pane_text 时零 tmux 子进程；
5. 五方调用点（workbench_queue / storage / drivers.agy / async_dispatch / primary.watcher）口径完全一致。
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from frago.agent_driver.drivers import agy as agy_driver
from frago.server.services import workbench_queue
from frago.server.services.primary import watcher as primary_watcher
from frago.session import agy_store, async_dispatch, record_reader, storage
from frago.session.adapters.kernel_adapters import get_kernel_session_adapter
from frago.session.models import AgentType, MonitoredSession, SessionStatus

SID = "11111111-2222-4333-8444-555555555555"
READY_PANE = (
    " Verbosity is now medium by default, so tool calls and thoughts roll up into summaries.\n"
    "\n"
    ">\n"
    "\n"
    "? for shortcuts                                                                 Gemini 3.8 Flash · medium\n"
)
BUSY_PANE = (
    ">\n"
    "\n"
    ">\n"
    "\n"
    "⣻  Generating...\n"
    "\n"
    "esc to cancel                                                                  Gemini 3.8 Flash · medium\n"
)


def _write_transcript(app_dir: Path, sid: str, records: list[dict], *, mtime: float) -> Path:
    tdir = app_dir / "brain" / sid / ".system_generated" / "logs"
    tdir.mkdir(parents=True, exist_ok=True)
    tpath = tdir / "transcript.jsonl"
    tpath.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    os.utime(tpath, (mtime, mtime))
    agy_store.clear_poll_caches()
    return tpath


def _write_task_log(app_dir: Path, sid: str, short_tid: str, content: str, *, mtime: float) -> Path:
    log_dir = app_dir / "brain" / sid / ".system_generated" / "tasks"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{short_tid}.log"
    log_path.write_text(content, encoding="utf-8")
    os.utime(log_path, (mtime, mtime))
    return log_path


@pytest.fixture
def isolated_agy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    app_dir = tmp_path / "antigravity-cli"
    app_dir.mkdir(parents=True)
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(app_dir))
    monkeypatch.delenv("FRAGO_AGY_ABANDONED_BG_IDLE_TIMEOUT_S", raising=False)
    monkeypatch.delenv("FRAGO_AGY_PENDING_BG_IDLE_TIMEOUT_S", raising=False)
    agy_store.clear_poll_caches()
    yield app_dir
    agy_store.clear_poll_caches()


def _form_a_records(sid: str = SID, tid: str = "task-2198") -> list[dict]:
    """形态 A：普通 run_command 转后台 -> 模型继续完成其他工具调用 -> 输出面向用户的实质终答。"""
    return [
        {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>同步 UAT 配置</USER_REQUEST>"},
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"id": "c1", "name": "run_command", "args": {"CommandLine": "grep -rn foo /"}}],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {sid}/{tid}\n",
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"id": "c2", "name": "write_file", "args": {"Path": "/tmp/payload.json"}}],
        },
        {
            "step_index": 4,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "content": "SAVED payload bytes=387529",
        },
        {
            "step_index": 5,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "content": "请在 Chrome 完成 Lenovo SSO 登录后回复「好了」。",
        },
    ]


def _form_b_records(sid: str = SID, tid: str = "task-300") -> list[dict]:
    """形态 B：启动后台命令后未再执行其他工具，仅输出过渡等待播报。"""
    return [
        {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>跑全量回归</USER_REQUEST>"},
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"id": "c1", "name": "run_command", "args": {"CommandLine": "pytest -q"}}],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {sid}/{tid}\n",
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "content": "全量测试已在后台启动，完成后自动汇总结果。",
        },
    ]


def test_form_a_dual_quiet_60s_converges_and_task_log_resets_quiet(
    isolated_agy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0 = 10_000.0
    _write_transcript(isolated_agy, SID, _form_a_records(), mtime=t0)
    _write_task_log(isolated_agy, SID, "task-2198", "initial log\n", mtime=t0)
    adapter = get_kernel_session_adapter("agy")

    # 1) 静默 59s < 60s -> 不收敛
    monkeypatch.setattr(agy_store.time, "time", lambda: t0 + 59.0)
    v59 = adapter.probe_turn_completion(SID)
    assert v59.done is False
    assert v59.pending_bg_tasks is True
    assert v59.stale_bg_converged is False

    # 2) 主转录静默 90s，但任务日志 10s 前刚写入新字节 -> 双静默仅 10s < 60s -> 严禁收敛
    _write_task_log(isolated_agy, SID, "task-2198", "compiling...\n", mtime=t0 + 80.0)
    monkeypatch.setattr(agy_store.time, "time", lambda: t0 + 90.0)
    v_active_log = adapter.probe_turn_completion(SID)
    assert v_active_log.done is False
    assert v_active_log.pending_bg_tasks is True

    # 3) 主转录与任务日志双静默均满 60s（t0 + 140s），但若实时窗格仍在忙碌 -> 阻断收敛
    monkeypatch.setattr(agy_store.time, "time", lambda: t0 + 140.0)
    v_busy_pane = adapter.probe_turn_completion(SID, pane_text=BUSY_PANE)
    assert v_busy_pane.done is False

    # 4) 窗格空闲就绪（或无窗格只读调用）+ 双静默满 60s -> 形态 A 收敛放行
    v_ready = adapter.probe_turn_completion(SID, pane_text=READY_PANE)
    assert v_ready.done is True
    assert v_ready.stop_reason == "stale_bg_abandoned_complete"
    assert v_ready.stale_bg_converged is True
    assert "SSO" in v_ready.final_text

    v_readonly = adapter.probe_turn_completion(SID)
    assert v_readonly.done is True
    assert v_readonly.stop_reason == "stale_bg_abandoned_complete"


def test_subagent_and_workflow_never_use_form_a_60s(
    isolated_agy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """子代理 (invoke_subagent) 与工作流 (run_workflow) 严禁走形态 A 60s，必须守 600s 保守兜底。"""
    t0 = 20_000.0
    adapter = get_kernel_session_adapter("agy")

    for tool_name, tid in (("invoke_subagent", "subagent-1"), ("run_workflow", "task-404")):
        records = [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>run collab</USER_REQUEST>"},
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"id": "c1", "name": tool_name, "args": {}}],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {SID}/{tid}\n",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "tool_calls": [{"id": "c2", "name": "read_file", "args": {"Path": "/tmp/a.md"}}],
            },
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "content": "read ok",
            },
            {
                "step_index": 5,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "已安排子代理处理，等待回传。",
            },
        ]
        _write_transcript(isolated_agy, SID, records, mtime=t0)

        # 120s 远超形态 A 的 60s，仍必须保持运行态保护，不抢跑
        monkeypatch.setattr(agy_store.time, "time", lambda: t0 + 120.0)
        v120 = adapter.probe_turn_completion(SID, pane_text=READY_PANE)
        assert v120.done is False, f"{tool_name} must not converge at 120s"

        # 满 600s 双静默后才按形态 B 兜底收敛
        monkeypatch.setattr(agy_store.time, "time", lambda: t0 + 601.0)
        v601 = adapter.probe_turn_completion(SID, pane_text=READY_PANE)
        assert v601.done is True
        assert v601.stop_reason == "stale_bg_idle_complete"


def test_form_b_pure_transition_does_not_preempt_at_120s_or_300s_converges_at_600s(
    isolated_agy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """形态 B（纯过渡播报等待型）在 120s、300s 绝不抢跑，满 600s 双静默后才收敛。"""
    t0 = 30_000.0
    _write_transcript(isolated_agy, SID, _form_b_records(), mtime=t0)
    _write_task_log(isolated_agy, SID, "task-300", "running tests\n", mtime=t0)
    adapter = get_kernel_session_adapter("agy")

    for elapsed in (60.0, 120.0, 300.0, 599.0):
        monkeypatch.setattr(agy_store.time, "time", lambda e=elapsed: t0 + e)
        v = adapter.probe_turn_completion(SID, pane_text=READY_PANE)
        assert v.done is False, f"Form B must not converge at {elapsed}s"

    monkeypatch.setattr(agy_store.time, "time", lambda: t0 + 600.0)
    v600 = adapter.probe_turn_completion(SID, pane_text=READY_PANE)
    assert v600.done is True
    assert v600.stop_reason == "stale_bg_idle_complete"
    assert v600.stale_bg_converged is True


@pytest.mark.parametrize(
    "poll_tool",
    ["manage_task", "command_status", "schedule", "update_steps", "read_file"],
)
def test_poll_tool_generic_done_receipt_never_triggers_60s_form_a(
    isolated_agy: Path, monkeypatch: pytest.MonkeyPatch, poll_tool: str
) -> None:
    """5 个只读/查询类工具的同步回执（agy 一律落成 ``type=GENERIC, status=DONE``）
    不得把形态 B 误判成形态 A——否则 60s 就抢跑收敛、把还在等的轮次判死。
    """
    t0 = 50_000.0
    records = [
        {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>查后台任务状态</USER_REQUEST>"},
        {
            "step_index": 1,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"id": "c1", "name": "run_command", "args": {"CommandLine": "pytest -q"}}],
        },
        {
            "step_index": 2,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "RUNNING",
            "content": f"Tool is running as a background task with task id: {SID}/task-500\n",
        },
        {
            "step_index": 3,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"id": "c2", "name": poll_tool, "args": {}}],
        },
        {
            "step_index": 4,
            "source": "MODEL",
            "type": "GENERIC",
            "status": "DONE",
            "content": "tool result payload",
        },
        {
            "step_index": 5,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "content": "后台任务仍在跑，完成后我再汇总。",
        },
    ]
    _write_transcript(isolated_agy, SID, records, mtime=t0)
    _write_task_log(isolated_agy, SID, "task-500", "running\n", mtime=t0)
    adapter = get_kernel_session_adapter("agy")

    # 120s 远超形态 A 的 60s，仍旧不得收敛（只读回执不算推进）
    monkeypatch.setattr(agy_store.time, "time", lambda: t0 + 120.0)
    v120 = adapter.probe_turn_completion(SID, pane_text=READY_PANE)
    assert v120.done is False, f"{poll_tool} generic DONE receipt must not converge at 120s"
    assert v120.pending_bg_tasks is True

    # 满 600s 双静默后才按形态 B 兜底收敛
    monkeypatch.setattr(agy_store.time, "time", lambda: t0 + 601.0)
    v601 = adapter.probe_turn_completion(SID, pane_text=READY_PANE)
    assert v601.done is True
    assert v601.stop_reason == "stale_bg_idle_complete"


def test_five_callers_share_single_adapter_truth_without_tmux_subprocess(
    isolated_agy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """五方调用方（workbench_queue / storage / drivers.agy / async_dispatch / primary.watcher）
    在双静默 60s 节点前后口径完全一致，且高频无窗格调用零 tmux 子进程。"""
    import subprocess

    from frago.server.services import tmux_sessions_service as tsvc
    from frago.server.services import ui_session_runner as usr

    t0 = 40_000.0
    _write_transcript(isolated_agy, SID, _form_a_records(), mtime=t0)
    _write_task_log(isolated_agy, SID, "task-2198", "frozen\n", mtime=t0)

    # 禁止任何意外 subprocess.run（防高频列表路径偷偷拉起 tmux capture-pane）
    def forbid_subprocess(*args, **kwargs):
        raise AssertionError(f"Unexpected subprocess call: {args}")

    monkeypatch.setattr(subprocess, "run", forbid_subprocess)
    monkeypatch.setattr(record_reader, "detect_family", lambda _sid: "agy")
    monkeypatch.setattr(
        usr,
        "get_runner",
        lambda: SimpleNamespace(_pool=SimpleNamespace(peek=lambda _sid: None)),
    )
    monkeypatch.setattr(
        tsvc,
        "find_for_session",
        lambda _sid: SimpleNamespace(busy=False),
    )
    monkeypatch.setattr(
        workbench_queue, "_get_ontology_error_settled_ts", lambda _sid, **_kw: None
    )
    monkeypatch.setattr(agy_driver, "_bound_session_id", lambda _s: SID)
    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: SID)
    monkeypatch.setattr(
        async_dispatch,
        "extract_task_interval_report",
        lambda *_a, **_kw: SimpleNamespace(full_text=""),
    )

    class _ReadySess:
        session_id = SID
        cwd = "/tmp"
        native_session_id = True
        _poll_interval_s = 0.0

        def capture_pane(self) -> str:
            return READY_PANE

        def has_live_agent(self) -> bool:
            return True

    fake_svc = SimpleNamespace()
    monkeypatch.setattr(
        primary_watcher,
        "_resolve_conv_transcript_target",
        lambda _svc, _ck: ("agy", "/tmp"),
    )
    monkeypatch.setattr(
        "frago.server.services.routing.channel_route_resolver.session_id_for_conv_kernel",
        lambda _ck, _k: SID,
    )

    sess_model = MonitoredSession(
        session_id=SID,
        agent_type=AgentType.AGY,
        project_path="/tmp",
        title="test",
        status=SessionStatus.COMPLETED,
        started_at=datetime.fromtimestamp(t0, tz=UTC),
        last_activity=datetime.fromtimestamp(t0, tz=UTC),
        source_file=str(agy_store.transcript_path(SID)),
    )

    # Phase 1: 静默 30s < 60s -> 五方全部一致判未完成/运行中
    monkeypatch.setattr(agy_store.time, "time", lambda: t0 + 30.0)
    assert workbench_queue.is_session_busy(SID) is True
    assert agy_driver._completion_probe(_ReadySess()).done is False
    assert (
        async_dispatch._has_substantive_turn_reply(
            "agy", SID, baseline_seq=None, answer_text=""
        )
        is False
    )
    w30 = primary_watcher.eval_conv_transcript(fake_svc, "conv-1")
    assert w30 is not None and w30.done is False
    st30 = storage._reconcile_monitored_status(
        sess_model,
        now=datetime.fromtimestamp(t0 + 30.0, tz=UTC),
        onto_map={},
        live_tmux_ids={SID},
    )
    assert st30 == SessionStatus.RUNNING

    # Phase 2: 双静默满 65s >= 60s -> 五方同一秒一致收敛为完成/空闲
    monkeypatch.setattr(agy_store.time, "time", lambda: t0 + 65.0)
    assert workbench_queue.is_session_busy(SID) is False
    drv_v = agy_driver._completion_probe(_ReadySess())
    assert drv_v is not None and drv_v.done is True and drv_v.status == "ok"
    assert (
        async_dispatch._has_substantive_turn_reply(
            "agy", SID, baseline_seq=None, answer_text=""
        )
        is True
    )
    w65 = primary_watcher.eval_conv_transcript(fake_svc, "conv-1")
    assert w65 is not None and w65.done is True and w65.last_uuid == "agy:0"
    st = storage._reconcile_monitored_status(
        sess_model,
        now=datetime.fromtimestamp(t0 + 65.0, tz=UTC),
        onto_map={},
        live_tmux_ids={SID},
    )
    assert st != SessionStatus.RUNNING
