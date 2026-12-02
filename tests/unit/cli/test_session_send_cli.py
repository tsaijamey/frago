"""``frago session send`` CLI 命令单测（阶段 1B）。

校验：
1. 默认模式（无 ``--interrupt``）：忙碌入列下一任务并返回排位，空闲直发；
2. 显式 ``--interrupt``：空闲直接发送（不无效重启），忙碌中断原地续接并保留既有 N 条排队；
3. ``--json`` 输出结构稳定；
4. 面向用户的正常与报错输出严禁泄漏内部工程黑话。
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from frago.cli import cli
from frago.server.services import session_send
from frago.session.service import get_default_session_service


SID = "00a02979-7eb4-5c70-94ae-867c8281e3f6"
FORBIDDEN_JARGON = (
    "Guard 2",
    "tmux",
    "abort_epoch",
    "block_reason",
    "transcript",
    "jsonl",
    "SubtaskWorkerRole",
    "end_turn",
)


class _StubService:
    def __init__(self, *, mode: str = "dispatched", preserved: int = 0) -> None:
        self.mode = mode
        self.preserved = preserved
        self.calls: list[tuple[str, dict]] = []

    def enqueue_or_dispatch_next_task(self, **kwargs):
        self.calls.append(("enqueue_or_dispatch_next_task", kwargs))
        if self.mode == "queued":
            return {
                "session_id": kwargs["session_id"],
                "status": "queued",
                "mode": "queued",
                "queue_position": 2,
                "items": [{"id": "q-1"}, {"id": "q-2"}],
                "queue_suspended": False,
                "block_reason": "running",
            }
        return {
            "session_id": kwargs["session_id"],
            "status": "activating",
            "mode": "dispatched",
            "queue_suspended": False,
            "block_reason": None,
        }

    def interrupt_and_restart_send(self, **kwargs):
        self.calls.append(("interrupt_and_restart_send", kwargs))
        if self.mode == "idle":
            return {
                "session_id": kwargs["session_id"],
                "status": "activating",
                "mode": "dispatched",
                "interrupted": False,
                "preserved_queue_count": 0,
                "queue_suspended": False,
            }
        return {
            "session_id": kwargs["session_id"],
            "status": "ok",
            "mode": "interrupted_and_dispatched",
            "interrupted": True,
            "preserved_queue_count": self.preserved,
            "queue_suspended": False,
        }


@pytest.fixture(autouse=True)
def _stub_hooks(monkeypatch):
    monkeypatch.setattr(session_send, "build_session_send_runtime_hooks", lambda **_kw: {})
    monkeypatch.setattr("frago.cli.session_commands._resolve_send_session_id", lambda s: s)


def test_session_send_default_busy_enqueues_without_interrupt(monkeypatch):
    svc = _StubService(mode="queued")
    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: svc)

    runner = CliRunner()
    res = runner.invoke(cli, ["session", "send", SID, "等当前任务做完跑这个"])
    assert res.exit_code == 0, res.output
    assert svc.calls[0][0] == "enqueue_or_dispatch_next_task"
    assert "排入下一任务队列（第 2 位）" in res.output
    assert "不会打断当前执行" in res.output
    for bad in FORBIDDEN_JARGON:
        assert bad not in res.output


def test_session_send_interrupt_preserves_queue_and_json_output(monkeypatch):
    svc = _StubService(mode="busy", preserved=3)
    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: svc)

    runner = CliRunner()
    res_text = runner.invoke(cli, ["session", "send", SID, "立刻改做这个", "--interrupt"])
    assert res_text.exit_code == 0, res_text.output
    assert svc.calls[0][0] == "interrupt_and_restart_send"
    assert "原有 3 条排队任务已完整保留" in res_text.output
    for bad in FORBIDDEN_JARGON:
        assert bad not in res_text.output

    res_json = runner.invoke(cli, ["session", "send", SID, "立刻改做这个", "--interrupt", "--json"])
    assert res_json.exit_code == 0, res_json.output
    data = json.loads(res_json.output)
    assert data["session_id"] == SID
    assert data["interrupted"] is True
    assert data["preserved_queue_count"] == 3
    assert data["queue_suspended"] is False


def test_session_send_interrupt_on_idle_skips_restart(monkeypatch):
    svc = _StubService(mode="idle")
    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: svc)

    runner = CliRunner()
    res = runner.invoke(cli, ["session", "send", SID, "直接发送", "--interrupt"])
    assert res.exit_code == 0, res.output
    assert "当前空闲，已直接发送指令" in res.output


def test_session_send_sanitizes_internal_jargon_in_errors(monkeypatch):
    class _FailingService:
        def interrupt_and_restart_send(self, **_kwargs):
            raise session_send.HarnessReclaimForbiddenError(
                "Guard 2 violation: borrowed tmux kill-session forbidden; abort_epoch=3"
            )

    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: _FailingService())
    runner = CliRunner()
    res = runner.invoke(cli, ["session", "send", SID, "触发失败提示", "--interrupt"])
    assert res.exit_code != 0
    for bad in FORBIDDEN_JARGON:
        assert bad not in res.output


def test_sanitize_cli_error_preserves_word_boundaries():
    from frago.cli.session_commands import _sanitize_cli_error

    cleaned = _sanitize_cli_error("desktop session stopped while claim by worker on tmux; please stop")
    assert "desktop" in cleaned
    assert "stopped" in cleaned
    assert "desk停下p" not in cleaned
    assert "停下ped" not in cleaned
    for bad in FORBIDDEN_JARGON:
        assert bad not in cleaned
