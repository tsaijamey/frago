"""G1 出站决策卡解析、单真源登记、tool_result 捕获与降级透传测试。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from click.testing import CliRunner

from frago.cli.propose_commands import propose_group
from frago.decision_inbox.card_parser import (
    extract_decision_card_detail,
    render_decision_card_fallback_text,
    split_text_and_decision_card,
)
from frago.decision_inbox.service import DecisionInboxService, build_outbound_decision_card
from frago.decision_inbox.store import DecisionInboxStore
from frago.server.services.primary_agent_service import PrimaryAgentService
from frago.server.services.task_lifecycle import TaskLifecycle
from frago.session.transcript_completion import evaluate_records


def test_card_parser_all_types_and_split() -> None:
    yaml_choice_and_text = (
        "前置结论在这里。\n"
        "```answer-needed-by-human\n"
        "type: choice-and-text\n"
        "question: 本次发版策略如何走？\n"
        "why: 已有 2 项改动\n"
        "multi: true\n"
        "draft: 建议先发灰度\n"
        "suggestions:\n"
        "  - 灰度 10%\n"
        "  - 全量发布\n"
        "from: teammate\n"
        "request: 帮我看下发版\n"
        "changes: 修改了打包脚本\n"
        "options:\n"
        "  - key: A\n"
        "    label: 先灰度\n"
        "    effect: 仅推送 10% 用户\n"
        "    recommended: true\n"
        "  - key: B\n"
        "    label: 直接全量\n"
        "    effect: 不可撤回全量发布\n"
        "    reversible: false\n"
        "```\n"
    )
    clean_text, detail = split_text_and_decision_card(yaml_choice_and_text)
    assert clean_text == "前置结论在这里。"
    assert detail is not None
    assert detail["action_type"] == "choice-and-text"
    assert detail["multi"] is True
    assert detail["draft"] == "建议先发灰度"
    assert detail["suggestions"] == ["灰度 10%", "全量发布"]
    assert detail["from"] == "teammate"
    assert detail["request"] == "帮我看下发版"
    assert detail["changes"] == "修改了打包脚本"
    assert detail["recommended"] == "A"
    assert detail["options"][1]["reversible"] is False

    for t in ("single-choice", "multi-choice", "binary", "text-answer", "choice-and-text"):
        payload = {
            "frago_ui_component": "decision-card",
            "data": {
                "type": t,
                "question": f"问题 {t}",
                "options": (
                    []
                    if t == "text-answer"
                    else [{"key": "A", "label": "选A", "effect": "执行A"}]
                ),
                "draft": "草稿" if t in ("text-answer", "choice-and-text") else None,
                "suggestions": ["建议1"] if t == "text-answer" else [],
            },
        }
        wrapped = "先说明一下。\n```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"
        stripped, parsed = split_text_and_decision_card(wrapped)
        assert stripped == "先说明一下。"
        assert parsed is not None
        assert parsed["action_type"] == t
        direct = extract_decision_card_detail(wrapped)
        assert direct is not None and direct["action_type"] == t


def test_transcript_completion_extracts_tool_decision_cards_and_allows_empty_text() -> None:
    ask_json = json.dumps(
        {
            "frago_ui_component": "decision-card",
            "component_type": "choice-and-text",
            "data": {
                "type": "choice-and-text",
                "question": "确认合并分支吗？",
                "options": [
                    {"key": "A", "label": "合并", "effect": "合入 main", "recommended": True},
                    {"key": "B", "label": "暂缓", "effect": "保留现状"},
                ],
                "draft": "补充说明",
            },
        },
        ensure_ascii=False,
    )
    records = [
        {
            "type": "user",
            "message": {"role": "user", "content": "上一轮问题"},
        },
        {
            "type": "assistant",
            "requestId": "req-old",
            "uuid": "u-old",
            "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "上一轮完成"}]},
        },
        {
            "type": "user",
            "message": {"role": "user", "content": "帮我确认下发版"},
        },
        {
            "type": "assistant",
            "requestId": "req-1",
            "uuid": "u-1",
            "message": {
                "stop_reason": "tool_use",
                "content": [{"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {}}],
            },
        },
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu-1", "content": ask_json}],
            },
        },
        {
            "type": "assistant",
            "requestId": "req-2",
            "uuid": "u-2",
            "message": {"stop_reason": "end_turn", "content": []},
        },
    ]
    tc = evaluate_records(records)
    assert tc.done is True
    assert tc.is_error is False
    assert tc.final_text == ""
    assert len(tc.tool_decision_cards) == 1
    assert tc.tool_decision_cards[0]["action_type"] == "choice-and-text"
    assert tc.tool_decision_cards[0]["question"] == "确认合并分支吗？"


def test_watcher_delivers_when_text_empty_but_tool_card_present() -> None:
    svc = PrimaryAgentService()

    class _Runner:
        def active_session_keys(self) -> list[str]:
            return ["feishu:p2p:ou_1"]

    svc._pa_tmux_runner = _Runner()
    svc._conv_route_cache["feishu:p2p:ou_1"] = {
        "channel": "feishu",
        "conv_key": "feishu:p2p:ou_1",
        "reply_context": {"chat_id": "oc_1"},
    }
    captured: list[tuple[str, dict[str, Any]]] = []

    async def _fake_deliver(text: str, route: dict[str, Any]) -> None:
        captured.append((text, route))

    svc.deliver = _fake_deliver  # type: ignore[assignment]
    tc = SimpleNamespace(
        done=True,
        last_uuid="uuid-turn-9",
        final_text="",
        tool_decision_cards=[
            {
                "action_type": "single-choice",
                "question": "需要重启服务吗？",
                "options": [{"key": "A", "label": "重启", "effect": "立即重启"}],
            }
        ],
    )
    svc._watch_poll = lambda _ck, _since: (100.0, tc)  # type: ignore[assignment]
    asyncio.run(svc._watch_tick())

    assert len(captured) == 1
    assert captured[0][0] == ""
    assert captured[0][1]["turn_marker"] == "uuid-turn-9"
    assert len(captured[0][1]["tool_decision_cards"]) == 1


def test_legacy_sqlite_auto_migration_and_bind(tmp_path: Path) -> None:
    db_file = tmp_path / "inbox.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(
        """
        CREATE TABLE proposals (
            proposal_id TEXT PRIMARY KEY,
            dedup_key TEXT NOT NULL,
            source TEXT NOT NULL,
            source_label TEXT NOT NULL,
            action_type TEXT NOT NULL,
            risk TEXT NOT NULL,
            risk_label TEXT NOT NULL DEFAULT '',
            irreversible INTEGER NOT NULL,
            title TEXT NOT NULL,
            summary TEXT NOT NULL,
            why TEXT NOT NULL,
            skip_reason TEXT NOT NULL,
            impact_scope TEXT NOT NULL,
            evidence TEXT NOT NULL,
            options_json TEXT NOT NULL,
            recommended TEXT,
            selected_opt TEXT,
            draft TEXT,
            suggestion TEXT,
            session_id TEXT,
            schedule_id TEXT,
            schedule_name TEXT,
            employee_id TEXT,
            employee_name TEXT,
            employee_color TEXT,
            status TEXT NOT NULL,
            ttl_hours REAL NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            last_seen_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            occurrence_count INTEGER NOT NULL DEFAULT 1,
            last_reversible_from_state TEXT,
            resolution_json TEXT,
            schedule_notified_at REAL
        );
        CREATE TABLE decision_events (
            event_id TEXT PRIMARY KEY,
            proposal_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            actor TEXT NOT NULL,
            from_state TEXT,
            to_state TEXT,
            detail_json TEXT NOT NULL,
            created_at REAL NOT NULL
        );
        """
    )
    conn.close()

    store = DecisionInboxStore(root_dir=tmp_path)
    svc = DecisionInboxService(store=store)
    item = svc.register_channel_card(
        card={
            "action_type": "choice-and-text",
            "question": "确认清理旧表吗？",
            "options": [{"key": "A", "label": "确认", "effect": "清理历史数据"}],
            "recommended": "A",
        },
        conv_key="feishu:p2p:ou_legacy",
        channel="feishu",
        turn_marker="m1",
        reply_context={"chat_id": "oc_legacy"},
    )
    assert item["proposal_id"].startswith("dec_")
    assert item["conv_key"] == "feishu:p2p:ou_legacy"
    assert item["channel"] == "feishu"
    bound = svc.bind_delivery_result(
        item["proposal_id"],
        external_message_id="om_legacy_123",
    )
    assert bound is not None
    assert bound["external_message_id"] == "om_legacy_123"
    by_conv = svc.list_items(conv_key="feishu:p2p:ou_legacy")
    assert len(by_conv) == 1
    assert by_conv[0]["external_message_id"] == "om_legacy_123"


def test_delivery_and_task_lifecycle_empty_text_card_and_degrade(tmp_path: Path, monkeypatch) -> None:
    store = DecisionInboxStore(root_dir=tmp_path)
    inbox_svc = DecisionInboxService(store=store)
    monkeypatch.setattr(
        "frago.decision_inbox.service.get_decision_inbox_service",
        lambda root_dir=None: inbox_svc,
    )

    sent_calls: list[tuple[str, dict[str, Any]]] = []

    class _CardSupportedRunner:
        class _Reg:
            @staticmethod
            def find(_name: str):
                return SimpleNamespace(metadata=SimpleNamespace(inputs={"text": {}, "decision_card": {}}))

        registry = _Reg()

        def run(self, name: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            sent_calls.append((name, dict(params or {})))
            return {"success": True, "data": {"message_id": "om_card_001"}}

    monkeypatch.setattr("frago.recipes.runner.RecipeRunner", _CardSupportedRunner)
    monkeypatch.setattr(
        TaskLifecycle,
        "_resolve_notify_recipe",
        staticmethod(lambda _ch: "feishu_send_message"),
    )

    svc = PrimaryAgentService()
    svc._broadcast_pa_event = lambda *_a, **_k: asyncio.sleep(0)  # type: ignore[assignment]
    asyncio.run(
        svc.deliver(
            "",
            {
                "channel": "feishu",
                "conv_key": "feishu:p2p:ou_2",
                "turn_marker": "turn-10",
                "reply_context": {"chat_id": "oc_2"},
                "tool_decision_cards": [
                    {
                        "action_type": "choice-and-text",
                        "question": "是否推送日报？",
                        "options": [{"key": "A", "label": "推送", "effect": "发送到群里"}],
                    }
                ],
            },
        )
    )
    assert len(sent_calls) == 1
    _, sent_params = sent_calls[0]
    assert sent_params["text"] == ""
    assert sent_params["decision_card"]["type"] == "choice-and-text"
    pid = sent_params["decision_card"]["proposal_id"]
    assert pid.startswith("dec_")
    assert sent_params["decision_card"]["correlation_id"] == pid
    assert sent_params["decision_card"]["fallback_text"]
    stored = inbox_svc.get(pid)
    assert stored["external_message_id"] == "om_card_001"

    # 不支持 decision_card 的旧配方应自动降级为 fallback_text 且剔除 decision_card 字段
    sent_calls.clear()

    class _LegacyRunner:
        class _Reg:
            @staticmethod
            def find(_name: str):
                return SimpleNamespace(metadata=SimpleNamespace(inputs={"text": {}, "reply_context": {}}))

        registry = _Reg()

        def run(self, name: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            sent_calls.append((name, dict(params or {})))
            return {"success": True, "data": {"message_id": "om_text_002"}}

    monkeypatch.setattr("frago.recipes.runner.RecipeRunner", _LegacyRunner)
    card = build_outbound_decision_card(stored)
    res = TaskLifecycle().deliver(
        "legacy_im",
        {"text": "说明", "decision_card": card},
        reply_context={"chat_id": "c_legacy"},
    )
    assert res["status"] == "ok"
    assert len(sent_calls) == 1
    _, legacy_params = sent_calls[0]
    assert "decision_card" not in legacy_params
    assert "是否推送日报？" in legacy_params["text"]
    assert "A · 推送" in legacy_params["text"]


def test_propose_hook_and_cli_choice_and_text(tmp_path: Path, monkeypatch) -> None:
    store = DecisionInboxStore(root_dir=tmp_path)
    hook_calls: list[dict[str, Any]] = []

    def _hook(item: dict[str, Any]) -> dict[str, Any]:
        hook_calls.append(item)
        return {"status": "ok", "external_message_id": "om_hook_999"}

    svc = DecisionInboxService(store=store, channel_deliverer=_hook)
    monkeypatch.setattr(
        "frago.cli.propose_commands.get_decision_inbox_service",
        lambda root_dir=None: svc,
    )

    runner = CliRunner()
    res = runner.invoke(
        propose_group,
        [
            "choice-and-text",
            "--question",
            "是否清理临时索引？",
            "--option",
            "A|立即清理|释放空间",
            "--recommended",
            "A",
            "--conv-key",
            "feishu:p2p:ou_cli",
            "--channel",
            "feishu",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["frago_proposal"] is True
    assert data["action_type"] == "choice-and-text"
    assert data["conv_key"] == "feishu:p2p:ou_cli"
    assert data["channel"] == "feishu"
    assert data["external_message_id"] == "om_hook_999"
    assert len(hook_calls) == 1
    assert "A · 立即清理" in render_decision_card_fallback_text(
        build_outbound_decision_card(svc.get(data["proposal_id"]))
    )
