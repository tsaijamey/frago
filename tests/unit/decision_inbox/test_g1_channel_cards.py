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


def test_register_channel_card_merges_allowed_operators_sender_and_outbound_passthrough(
    tmp_path: Path, caplog, monkeypatch
) -> None:
    import logging

    store = DecisionInboxStore(root_dir=tmp_path)
    svc = DecisionInboxService(store=store)

    # 1. @sender 解析（大小写不敏感）+ 去重保序 + 不原地 mutate 调用方 reply_context
    caller_rc = {
        "chat_id": "oc_group_lock",
        "chat_type": "group",
        "sender_id": "ou_sender_1",
    }
    caller_rc_snapshot = dict(caller_rc)
    card_with_sender = {
        "action_type": "single-choice",
        "question": "是否合入分支？",
        "options": [{"key": "A", "label": "合入", "effect": "合入 main"}],
        "allowed_operators": ["@SENDER", "ou_wangting", "ou_sender_1"],
        "allowed_operator_labels": ["发起人", "汪婷", "重复发起人"],
    }
    item = svc.register_channel_card(
        card=card_with_sender,
        conv_key="feishu:oc_group_lock",
        channel="feishu",
        turn_marker="turn-lock-1",
        reply_context=caller_rc,
    )
    assert caller_rc == caller_rc_snapshot, "register_channel_card must not mutate caller reply_context"
    rc = item["reply_context"]
    assert rc["allowed_operators"] == ["ou_sender_1", "ou_wangting"]
    assert rc["allowed_operator_labels"] == ["发起人", "汪婷"]

    outbound = build_outbound_decision_card(item, source_card=card_with_sender)
    assert outbound["allowed_operators"] == ["ou_sender_1", "ou_wangting"]
    assert outbound["allowed_operator_labels"] == ["发起人", "汪婷"]
    assert "指定决策人：发起人、汪婷" in outbound["fallback_text"]

    # 2. sender_id 与 open_id 皆空时安全跳过 @sender，打 debug 日志且不误锁死卡片
    caplog.set_level(logging.DEBUG, logger="frago.decision_inbox.service")
    card_unresolvable = {
        "action_type": "single-choice",
        "question": "是否继续？",
        "options": [{"key": "A", "label": "继续", "effect": "执行"}],
        "allowed_operators": ["@sender"],
        "allowed_operator_labels": ["发起人"],
    }
    item_open = svc.register_channel_card(
        card=card_unresolvable,
        conv_key="feishu:oc_group_no_sender",
        channel="feishu",
        turn_marker="turn-lock-2",
        reply_context={"chat_id": "oc_group_no_sender", "chat_type": "group"},
    )
    assert "allowed_operators" not in (item_open.get("reply_context") or {})
    assert "allowed_operator_labels" not in (item_open.get("reply_context") or {})
    assert any("@sender" in rec.message for rec in caplog.records)
    outbound_open = build_outbound_decision_card(item_open, source_card=card_unresolvable)
    assert "allowed_operators" not in outbound_open
    assert "allowed_operator_labels" not in outbound_open
    assert "指定决策人：" not in outbound_open["fallback_text"]

    # 3. 端到端 PrimaryAgentService.deliver -> TaskLifecycle.deliver -> bind_delivery_result
    #    必须完整保留 allowed_operators / allowed_operator_labels 不被原始 reply_context 覆盖
    monkeypatch.setattr(
        "frago.decision_inbox.service.get_decision_inbox_service",
        lambda root_dir=None: svc,
    )
    sent_payloads: list[dict[str, Any]] = []

    class _CardRunner:
        class _Reg:
            @staticmethod
            def find(_name: str):
                return SimpleNamespace(metadata=SimpleNamespace(inputs={"text": {}, "decision_card": {}}))

        registry = _Reg()

        def run(self, _name: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            sent_payloads.append(dict(params or {}))
            return {"success": True, "data": {"message_id": "om_group_lock_msg"}}

    monkeypatch.setattr("frago.recipes.runner.RecipeRunner", _CardRunner)
    monkeypatch.setattr(
        TaskLifecycle,
        "_resolve_notify_recipe",
        staticmethod(lambda _ch: "feishu_send_message"),
    )
    pa_svc = PrimaryAgentService()
    pa_svc._broadcast_pa_event = lambda *_a, **_k: asyncio.sleep(0)  # type: ignore[assignment]
    original_rc = {"chat_id": "oc_group_e2e", "chat_type": "group", "sender_id": "ou_alice"}
    asyncio.run(
        pa_svc.deliver(
            "",
            {
                "channel": "feishu",
                "conv_key": "feishu:oc_group_e2e",
                "turn_marker": "turn-e2e-lock",
                "reply_context": original_rc,
                "tool_decision_cards": [
                    {
                        "action_type": "single-choice",
                        "question": "是否执行群内审批？",
                        "options": [{"key": "A", "label": "批准", "effect": "通过"}],
                        "allowed_operators": ["ou_wangting"],
                        "allowed_operator_labels": ["汪婷"],
                    }
                ],
            },
        )
    )
    assert original_rc == {"chat_id": "oc_group_e2e", "chat_type": "group", "sender_id": "ou_alice"}
    assert len(sent_payloads) == 1
    out_card = sent_payloads[0]["decision_card"]
    assert out_card["allowed_operators"] == ["ou_wangting"]
    assert out_card["allowed_operator_labels"] == ["汪婷"]
    stored_after_bind = svc.get(out_card["proposal_id"])
    assert stored_after_bind["external_message_id"] == "om_group_lock_msg"
    assert stored_after_bind["reply_context"]["allowed_operators"] == ["ou_wangting"]
    assert stored_after_bind["reply_context"]["allowed_operator_labels"] == ["汪婷"]

    # 4. propose CLI 兼容 --assignee / --allowed-operator
    monkeypatch.setattr(
        "frago.cli.propose_commands.get_decision_inbox_service",
        lambda root_dir=None: svc,
    )
    runner = CliRunner()
    res_prop = runner.invoke(
        propose_group,
        [
            "single-choice",
            "--question",
            "定时巡检发现异常，是否重置？",
            "--option",
            "A|重置|清理异常状态",
            "--assignee",
            "ou_wangting|汪婷",
            "--allowed-operator",
            "ou_lead|王总",
        ],
    )
    assert res_prop.exit_code == 0, res_prop.output
    prop_data = json.loads(res_prop.output)
    assert prop_data["allowed_operators"] == ["ou_wangting", "ou_lead"]
    assert prop_data["allowed_operator_labels"] == ["汪婷", "王总"]
    prop_item = svc.get(prop_data["proposal_id"])
    assert prop_item["reply_context"]["allowed_operators"] == ["ou_wangting", "ou_lead"]
    assert prop_item["reply_context"]["allowed_operator_labels"] == ["汪婷", "王总"]


def test_register_channel_card_require_all_initial_progress_and_binding_preservation(
    tmp_path: Path,
) -> None:
    store = DecisionInboxStore(root_dir=tmp_path)
    svc = DecisionInboxService(store=store)

    card_spec = {
        "action_type": "choice-and-text",
        "title": "发布方案全员会签",
        "question": "确认采用方案 B 吗？",
        "why": "需要全员一致确认后再升级",
        "multi": True,
        "allow_note": True,
        "from": "teammate",
        "request": "请确认升级窗口",
        "changes": "升级飞书群卡片会签逻辑",
        "options": [
            {"key": "A", "label": "同意", "effect": "继续升级", "recommended": True},
            {"key": "B", "label": "暂缓", "effect": "稍后评估"},
        ],
        "allowed_operators": ["ou_wt", "ou_jhw", "ou_zs"],
        "allowed_operator_labels": ["汪婷", "纪宏伟", "张三"],
        "require_all": True,
    }
    item = svc.register_channel_card(
        card=card_spec,
        conv_key="feishu:oc_group_cs",
        channel="feishu",
        turn_marker="turn-cs-001",
        reply_context={"chat_id": "oc_group_cs", "chat_type": "group", "sender_id": "ou_sender"},
    )
    rc = item["reply_context"]
    assert rc["require_all"] is True
    assert rc["countersign_records"] == []
    assert rc["card_meta"] == {
        "multi": True,
        "allow_note": True,
        "from": "teammate",
        "request": "请确认升级窗口",
        "changes": "升级飞书群卡片会签逻辑",
        "title": "发布方案全员会签",
    }

    # 1. 不传 source_card 时也能从 card_meta 与 reply_context 装配初始 0/3 进度与原貌元数据
    outbound_initial = build_outbound_decision_card(item)
    assert outbound_initial["require_all"] is True
    assert outbound_initial["multi"] is True
    assert outbound_initial["allow_note"] is True
    assert outbound_initial["from"] == "teammate"
    assert outbound_initial["request"] == "请确认升级窗口"
    assert outbound_initial["changes"] == "升级飞书群卡片会签逻辑"
    assert outbound_initial["title"] == "发布方案全员会签"
    assert outbound_initial["countersign_progress"] == {
        "total": 3,
        "confirmed_count": 0,
        "pending_count": 3,
        "confirmed": [],
        "pending": [
            {"operator_id": "ou_wt", "label": "汪婷"},
            {"operator_id": "ou_jhw", "label": "纪宏伟"},
            {"operator_id": "ou_zs", "label": "张三"},
        ],
        "all_signed": False,
    }
    assert "会签模式：需全员逐人确认（汪婷、纪宏伟、张三）" in outbound_initial["fallback_text"]

    # 2. 记录 1 人已签后，update_delivery_binding / bind_delivery_result 必须完整保留会签字段与已签记录
    rec1 = store.record_countersign_submission(
        item["proposal_id"],
        operator_id="ou_wt",
        operator_label="汪婷",
        selected_keys=["A"],
        text="同意升级",
        idempotency_key="idem-cs-1",
    )
    assert rec1.outcome == "ok"
    assert rec1.already_signed is False
    assert rec1.all_signed is False
    assert rec1.progress is not None
    assert rec1.progress["confirmed_count"] == 1
    assert rec1.progress["pending_count"] == 2

    bound = svc.bind_delivery_result(
        item["proposal_id"],
        external_message_id="om_cs_bound_001",
        channel="feishu",
        conv_key="feishu:oc_group_cs",
        reply_context={
            "chat_id": "oc_group_cs",
            "chat_type": "group",
            "require_all": False,
            "countersign_records": [],
            "card_meta": {},
        },
    )
    assert bound is not None
    assert bound["external_message_id"] == "om_cs_bound_001"
    bound_rc = bound["reply_context"]
    assert bound_rc["require_all"] is True
    assert len(bound_rc["countersign_records"]) == 1
    assert bound_rc["countersign_records"][0]["operator_id"] == "ou_wt"
    assert bound_rc["card_meta"]["title"] == "发布方案全员会签"
    assert bound_rc["card_meta"]["multi"] is True

    # 3. 有效 allowed_operators 为空时（如无法解析 @sender），不启用 require_all 避免死锁
    item_unresolved = svc.register_channel_card(
        card={
            "action_type": "single-choice",
            "question": "无有效名单会签保护",
            "options": [{"key": "A", "label": "好", "effect": "继续"}],
            "allowed_operators": ["@sender"],
            "require_all": True,
        },
        conv_key="feishu:oc_group_cs_empty",
        channel="feishu",
        turn_marker="turn-cs-empty",
        reply_context={"chat_id": "oc_group_cs_empty", "chat_type": "group"},
    )
    assert "require_all" not in (item_unresolved.get("reply_context") or {})
    assert "require_all" not in build_outbound_decision_card(item_unresolved)
