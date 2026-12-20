"""WebUI 拍板卡发信前归属硬校验与幂等防重放回归测试。

覆盖 2026-12-17 10:26 事故根因：
- 63bc056f（filmmaker）的拍板卡回执被跨会话投递至 845e782b（macos-cleaner）并写入磁盘转录；
- 双会话同时存在不同拍板卡时，选项级语义校验阻断跨会话串发；
- 同会话同张拍板卡在冷启动窗口内重复提交触发幂等防重放，投喂真实失败时自动释放以便重试；
- 普通人类发言与合法拍板卡答复（含委托挂在同轮 stop agent.say 与自由文本答复）全量放行。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from frago.server.services import decision_send_guard, workbench_queue
from frago.session import agy_store, record_reader
from frago.session.unified_record import UnifiedRecord

FILMMAKER_SID = "63bc056f-1732-41bb-8fb8-0866f6cc1103"
CLEANER_SID = "845e782b-77e9-4f0c-a7c6-c29fb0872b01"

FILMMAKER_CARD_JSON = json.dumps(
    {
        "frago_ui_component": "decision-card",
        "component_type": "single-choice",
        "data": {
            "type": "single-choice",
            "question": "新版 SHOT-003 与 SHOT-004 验收后，下一步如何推进？",
            "options": [
                {
                    "key": "A",
                    "label": "验收通过，合入并重拼全片",
                    "effect": "将新版 SHOT-003、SHOT-004 合入重拼 76.9s 纯净版与审片版全片，并同步更新 18 镜总览图",
                    "reversible": True,
                    "recommended": True,
                },
                {
                    "key": "B",
                    "label": "暂不重拼，先微调这两镜细节",
                    "effect": "保持现有全片不变",
                    "reversible": True,
                    "recommended": False,
                },
            ],
        },
    },
    ensure_ascii=False,
)

CLEANER_CARD_JSON = json.dumps(
    {
        "frago_ui_component": "decision-card",
        "component_type": "single-choice",
        "data": {
            "type": "single-choice",
            "question": "是否立即清理本机缓存目录？",
            "options": [
                {
                    "key": "A",
                    "label": "清理浏览器与构建缓存",
                    "effect": "释放约 3.2 GiB 磁盘空间",
                    "reversible": True,
                    "recommended": True,
                },
                {
                    "key": "B",
                    "label": "暂不清理，仅保留诊断报告",
                    "effect": "不删除任何文件",
                    "reversible": True,
                    "recommended": False,
                },
            ],
        },
    },
    ensure_ascii=False,
)

FILMMAKER_ANSWER = (
    "【answer】A · 验收通过，合入并重拼全片 —— "
    "将新版 SHOT-003、SHOT-004 合入重拼 76.9s 纯净版与审片版全片，并同步更新 18 镜总览图"
)


def _rec(
    sid: str,
    rec_id: str,
    seq: int,
    kind: str,
    payload: dict,
    *,
    ts: int = 1_797_474_000_000,
) -> UnifiedRecord:
    return UnifiedRecord(
        id=rec_id,
        session_id=sid,
        group_id=None,
        seq=seq,
        ts=ts + seq * 1000,
        kind=kind,  # type: ignore[arg-type]
        agent_path=(),
        payload=payload,
        raw_available=True,
    )


class StubRunner:
    def __init__(self, *, fail_once: bool = False) -> None:
        self.calls: list[dict] = []
        self.fail_once = fail_once

    def send(self, session_id, text, *, agent_type=None, cwd=None, timeout_s=180.0):
        if self.fail_once:
            self.fail_once = False
            raise RuntimeError("simulated tmux transient error")
        from frago.server.services.ui_session_runner import SessionActivation

        self.calls.append({"sid": session_id, "text": text, "agent_type": agent_type, "cwd": cwd})
        return SessionActivation(session_id=session_id, status="activating", text="收到")


@pytest.fixture
def env(monkeypatch, tmp_path: Path):
    decision_send_guard.reset_decision_send_guard_state()
    workbench_queue.reset_runtime_state()
    monkeypatch.setattr(workbench_queue, "queue_dir", lambda sid: tmp_path / "queues" / sid)

    agy_app = tmp_path / "agy-app"
    agy_app.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(agy_app))
    brain = tmp_path / "agy-brain"
    for sid in (FILMMAKER_SID, CLEANER_SID):
        (brain / sid).mkdir(parents=True, exist_ok=True)
        (brain / sid / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(agy_store, "brain_root", lambda: brain)
    monkeypatch.setattr(agy_store, "transcript_path", lambda sid: brain / sid / "transcript.jsonl")
    monkeypatch.setattr(agy_store, "conversation_exists", lambda sid: sid in (FILMMAKER_SID, CLEANER_SID))
    monkeypatch.setattr(agy_store, "session_directory", lambda sid: str(tmp_path))

    records_by_sid: dict[str, list[UnifiedRecord]] = {
        FILMMAKER_SID: [
            _rec(FILMMAKER_SID, "ag988", 1920, "user.say", {"text": "重渲 SHOT-003 和 SHOT-004"}),
            _rec(
                FILMMAKER_SID,
                "ag989:call0",
                1921,
                "tool.call",
                {"tool_name": "run_command", "call_id": "c-ask", "args": {"CommandLine": "frago app ask single-choice"}},
            ),
            _rec(
                FILMMAKER_SID,
                "ag990",
                1922,
                "tool.result",
                {"tool_name": "run_command", "call_id": "c-ask", "body": FILMMAKER_CARD_JSON, "status": "ok"},
            ),
            _rec(FILMMAKER_SID, "ag991:say", 1923, "agent.say", {"text": "已完成两镜重渲，请在下方拍板。"}),
        ],
        CLEANER_SID: [
            _rec(CLEANER_SID, "ag260", 547, "user.say", {"text": "关闭 OrbStack 后再测一下内存"}),
            _rec(CLEANER_SID, "ag262:say", 548, "agent.say", {"text": "已实测 OrbStack 退出，可用空间回升至 9.0 GiB。"}),
        ],
    }

    monkeypatch.setattr(
        record_reader,
        "read_records",
        lambda sid, after=0, limit=200, tail=False: list(records_by_sid.get(sid, [])),
    )

    runner = StubRunner()
    monkeypatch.setattr("frago.server.services.ui_session_runner.get_runner", lambda: runner)

    from frago.server.app import create_app

    client = TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))
    yield client, runner, records_by_sid
    decision_send_guard.reset_decision_send_guard_state()
    workbench_queue.reset_runtime_state()


class TestDecisionSendGuard:
    def test_blocks_cross_session_answer_into_cleaner_session_with_or_without_card_meta(self, env):
        """复现 10:26 事故：将 63bc056f 的拍板回执发往无待决卡的 845e782b，一律 409 拦截且零投喂。"""
        client, runner, _ = env

        # 1. 带显式 card_session_id != sid -> card_session_mismatch
        r1 = client.post(
            f"/api/workbench/sessions/{CLEANER_SID}/send",
            json={
                "text": FILMMAKER_ANSWER,
                "card_record_id": "ag990",
                "card_session_id": FILMMAKER_SID,
                "client_intent_id": "dec-1",
            },
        )
        assert r1.status_code == 409
        assert r1.json()["block_reason"] == "card_session_mismatch"

        # 2. 即使旧客户端未传任何 card_* 元数据，后端仍因 845e782b 无未决拍板卡直接拦截
        r2 = client.post(
            f"/api/workbench/sessions/{CLEANER_SID}/send",
            json={"text": FILMMAKER_ANSWER},
        )
        assert r2.status_code == 409
        assert r2.json()["block_reason"] == "no_pending_decision_card"

        # 3. 经 /queue 与 /interrupt-send 同样拦截，绝不落盘或入队
        r3 = client.post(
            f"/api/workbench/sessions/{CLEANER_SID}/queue",
            json={"text": FILMMAKER_ANSWER},
        )
        assert r3.status_code == 409
        assert r3.json()["block_reason"] == "no_pending_decision_card"

        assert runner.calls == []
        assert workbench_queue.list_queue(CLEANER_SID) == []

    def test_blocks_option_mismatch_even_when_target_session_has_its_own_pending_card(self, env):
        """即使 845e782b 自己也有一张待拍板卡，选项文案不匹配的异源拍板回执依然被 409 拦截。"""
        client, runner, records_by_sid = env
        records_by_sid[CLEANER_SID].extend(
            [
                _rec(
                    CLEANER_SID,
                    "ag263:call0",
                    549,
                    "tool.call",
                    {"tool_name": "run_command", "call_id": "c-clean", "args": {"CommandLine": "frago app ask single-choice"}},
                ),
                _rec(
                    CLEANER_SID,
                    "ag264",
                    550,
                    "tool.result",
                    {"tool_name": "run_command", "call_id": "c-clean", "body": CLEANER_CARD_JSON, "status": "ok"},
                ),
            ]
        )

        # 未带 card_session_id / card_record_id，但选项是影视剪辑而非缓存清理 -> card_option_mismatch
        resp = client.post(
            f"/api/workbench/sessions/{CLEANER_SID}/send",
            json={"text": FILMMAKER_ANSWER},
        )
        assert resp.status_code == 409
        assert resp.json()["block_reason"] == "card_option_mismatch"
        assert runner.calls == []

    def test_valid_answer_succeeds_and_blocks_duplicate_replay_and_releases_on_error(self, env):
        """合法提交放行（支持委托在同轮 stop agent.say 的编号），重复重放 409 拦截，真实投喂失败释放以便重试。"""
        client, runner, records_by_sid = env

        # 1. 投喂首次遇到临时异常 -> 500 且释放幂等占位
        runner.fail_once = True
        failed = client.post(
            f"/api/workbench/sessions/{FILMMAKER_SID}/send",
            json={
                "text": FILMMAKER_ANSWER,
                "card_record_id": "ag991:say",
                "card_session_id": FILMMAKER_SID,
                "client_intent_id": "dec-retry-1",
            },
        )
        assert failed.status_code == 500

        # 2. 用户重试合法提交 -> 200 放行
        ok = client.post(
            f"/api/workbench/sessions/{FILMMAKER_SID}/send",
            json={
                "text": FILMMAKER_ANSWER,
                "card_record_id": "ag991:say",
                "card_session_id": FILMMAKER_SID,
                "client_intent_id": "dec-retry-2",
            },
        )
        assert ok.status_code == 200
        assert len(runner.calls) == 1
        assert runner.calls[0]["sid"] == FILMMAKER_SID

        # 3. 21 秒内再次重复提交同一张卡（即使换了新 client_intent_id）-> duplicate_card_answer
        dup = client.post(
            f"/api/workbench/sessions/{FILMMAKER_SID}/send",
            json={
                "text": FILMMAKER_ANSWER,
                "card_record_id": "ag990",
                "card_session_id": FILMMAKER_SID,
                "client_intent_id": "dec-dup-3",
            },
        )
        assert dup.status_code == 409
        assert dup.json()["block_reason"] == "duplicate_card_answer"
        assert len(runner.calls) == 1

        # 4. 已落盘回复后即便清空内存占位，再次回复旧卡仍被 card_already_answered 拦截
        decision_send_guard.reset_decision_send_guard_state()
        records_by_sid[FILMMAKER_SID].append(
            _rec(FILMMAKER_SID, "ag992", 1924, "user.say", {"text": FILMMAKER_ANSWER})
        )
        stale = client.post(
            f"/api/workbench/sessions/{FILMMAKER_SID}/send",
            json={
                "text": FILMMAKER_ANSWER,
                "card_record_id": "ag990",
                "card_session_id": FILMMAKER_SID,
            },
        )
        assert stale.status_code == 409
        assert stale.json()["block_reason"] == "card_already_answered"
        assert len(runner.calls) == 1

    def test_normal_chat_and_free_text_card_answer_pass_through(self, env):
        """普通聊天消息不受影响；有未决卡片时的自由文本【answer】合法放行。"""
        client, runner, _ = env

        # 普通聊天发往无待决卡的 845e782b 正常放行
        r_chat = client.post(
            f"/api/workbench/sessions/{CLEANER_SID}/send",
            json={"text": "再帮我查一下 Swap 占用情况"},
        )
        assert r_chat.status_code == 200

        # 63bc056f 有未决卡片，自由文本【answer】正常放行
        r_free = client.post(
            f"/api/workbench/sessions/{FILMMAKER_SID}/send",
            json={
                "text": "【answer】先只重拼纯净版，不用刷新 18 镜总览图",
                "card_record_id": "ag990",
                "card_session_id": FILMMAKER_SID,
            },
        )
        assert r_free.status_code == 200
        assert len(runner.calls) == 2
