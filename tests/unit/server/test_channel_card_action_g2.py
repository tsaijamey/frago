"""G2 渠道交互决策卡回写、幂等锁、鉴权与跨端冻结旧卡单元测试。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from frago.decision_inbox import get_decision_inbox_service
from frago.server.app import create_app
from frago.server.services import channel_card_coordinator as coord
from frago.server.services.ingestion.scheduler import (
    ChannelConfig,
    IngestionScheduler,
    _ChannelIngestSink,
)


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    inbox_dir = tmp_path / "decision-inbox"
    token_file = tmp_path / "server-token"
    token_file.write_text("test-channel-token-xyz\n", encoding="utf-8")
    monkeypatch.setenv("FRAGO_DECISION_INBOX_DIR", str(inbox_dir))
    monkeypatch.setenv("FRAGO_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("FRAGO_BUS_TOKEN", "test-channel-token-xyz")
    return inbox_dir


def _seed_channel_card(
    *,
    action_type: str = "single-choice",
    conv_key: str = "feishu:p2p:ou_owner_1",
    external_message_id: str = "om_card_001",
    chat_type: str = "p2p",
    open_id: str = "ou_owner_1",
    ttl_hours: float = 24.0,
) -> dict[str, Any]:
    svc = get_decision_inbox_service()
    options = (
        [
            {"key": "A", "label": "立即发布", "effect": "触发正式上线", "recommended": True},
            {"key": "B", "label": "暂缓", "effect": "保持灰度观察", "recommended": False},
        ]
        if action_type != "text-answer"
        else []
    )
    card_dict = {
        "question": "是否立即推送生产版本？",
        "action_type": action_type,
        "options": options,
        "recommended": "A" if options else None,
        "why": "需要人工确认上线窗口",
    }
    item = svc.register_channel_card(
        card=card_dict,
        conv_key=conv_key,
        channel="feishu",
        reply_context={"chat_type": chat_type, "open_id": open_id, "chat_id": "oc_1"},
        turn_marker=f"turn:{external_message_id}",
        ttl_hours=ttl_hours,
    )
    if external_message_id:
        bound = svc.store.update_delivery_binding(
            item["proposal_id"],
            external_message_id=external_message_id,
            channel="feishu",
            conv_key=conv_key,
            reply_context={"chat_type": chat_type, "open_id": open_id, "chat_id": "oc_1"},
        )
        if bound is not None:
            return bound
    return item


class TestChannelCardActionG2:
    def test_auth_rejects_untrusted_and_accepts_bus_token(
        self, isolated_env: Path
    ) -> None:
        card = _seed_channel_card()
        app = create_app()

        # 非回环默认 TestClient("testclient") 且无 token -> 401
        unauth_client = TestClient(app)
        resp = unauth_client.post(
            "/api/channels/card-action",
            json={
                "channel": "feishu",
                "correlation_id": card["proposal_id"],
                "operator": {"external_user_id": "ou_owner_1"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert resp.status_code == 401

        # 伪造 X-Forwarded-For 即使源地址是 127.0.0.1 且无 token -> 401
        proxied_client = TestClient(app, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))
        resp_proxy = proxied_client.post(
            "/api/channels/card-action",
            headers={"X-Forwarded-For": "203.0.113.5"},
            json={
                "channel": "feishu",
                "correlation_id": card["proposal_id"],
                "operator": {"external_user_id": "ou_owner_1"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert resp_proxy.status_code == 401

        # 错 token 即使从回环也拒绝 -> 401
        resp_bad = proxied_client.post(
            "/api/channels/card-action",
            headers={"Authorization": "Bearer wrong-token"},
            json={
                "channel": "feishu",
                "correlation_id": card["proposal_id"],
                "operator": {"external_user_id": "ou_owner_1"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert resp_bad.status_code == 401

    def test_happy_path_wakeup_canonical_format_and_idempotent_replay(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        card = _seed_channel_card(action_type="choice-and-text")
        enqueued: list[dict[str, Any]] = []

        class _FakePA:
            async def enqueue_message(self, msg: dict[str, Any]) -> None:
                enqueued.append(msg)

        from frago.server.services import primary_agent_service as pas_mod

        monkeypatch.setattr(pas_mod.PrimaryAgentService, "get_instance", classmethod(lambda cls: _FakePA()))

        client = TestClient(create_app())
        payload = {
            "channel": "feishu",
            "correlation_id": card["proposal_id"],
            "idempotency_key": "feishu:evt:001",
            "operator": {"external_user_id": "ou_owner_1", "display_name": "张三"},
            "context": {"conv_key": "feishu:p2p:ou_owner_1", "external_message_id": "om_card_001"},
            "submission": {
                "action_kind": "submit_form",
                "selected_keys": ["A"],
                "text": "今晚 22:00 执行",
            },
        }
        headers = {"Authorization": "Bearer test-channel-token-xyz"}
        r1 = client.post("/api/channels/card-action", headers=headers, json=payload)
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["ok"] is True
        assert body1["status"] == "answered"
        assert body1["dispatched"] is True
        assert body1["canonical_answer"] == "【answer】A · 立即发布 —— 触发正式上线\n\n今晚 22:00 执行"
        assert len(enqueued) == 1
        assert enqueued[0]["type"] == "user_message"
        assert enqueued[0]["conv_key"] == "feishu:p2p:ou_owner_1"
        assert enqueued[0]["prompt"] == body1["canonical_answer"]
        assert enqueued[0]["decision_proposal_id"] == card["proposal_id"]

        # 相同 idempotency_key 重放 -> 200 IDEMPOTENT_REPLAY 且不再唤醒
        r2 = client.post("/api/channels/card-action", headers=headers, json=payload)
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["ok"] is True
        assert body2["error_code"] == "IDEMPOTENT_REPLAY"
        assert body2["dispatched"] is False
        assert len(enqueued) == 1

        # 不同提交再击同一张已决卡 -> 409 ALREADY_RESOLVED
        r3 = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                **payload,
                "idempotency_key": "feishu:evt:002",
                "submission": {"action_kind": "select", "selected_keys": ["B"]},
            },
        )
        assert r3.status_code == 409
        assert r3.json()["error_code"] == "ALREADY_RESOLVED"
        assert len(enqueued) == 1

    def test_forbidden_operator_expired_superseded_not_found_and_422(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        headers = {"Authorization": "Bearer test-channel-token-xyz"}
        client = TestClient(create_app())

        # 404 unknown
        r404 = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={"correlation_id": "dec_missing0001", "submission": {"selected_keys": ["A"]}},
        )
        assert r404.status_code == 404
        assert r404.json()["error_code"] == "CARD_NOT_FOUND"

        # 403 forbidden operator (p2p mismatch) 且卡仍保持 pending
        card = _seed_channel_card(open_id="ou_owner_1", chat_type="p2p")
        r403 = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "correlation_id": card["proposal_id"],
                "operator": {"external_user_id": "ou_intruder"},
                "submission": {"selected_keys": ["A"]},
            },
        )
        assert r403.status_code == 403
        assert r403.json()["error_code"] == "FORBIDDEN_OPERATOR"
        assert get_decision_inbox_service().get(card["proposal_id"])["status"] == "pending"

        # 422 invalid option key
        r422_key = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "correlation_id": card["proposal_id"],
                "operator": {"external_user_id": "ou_owner_1"},
                "submission": {"selected_keys": ["Z"]},
            },
        )
        assert r422_key.status_code == 422
        assert r422_key.json()["error_code"] == "INVALID_SUBMISSION"

        # 422 empty text-answer
        txt_card = _seed_channel_card(action_type="text-answer", external_message_id="om_txt_1")
        r422_txt = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "correlation_id": txt_card["proposal_id"],
                "operator": {"external_user_id": "ou_owner_1"},
                "submission": {"action_kind": "submit_text", "text": "   "},
            },
        )
        assert r422_txt.status_code == 422

        # 409 CARD_EXPIRED
        exp_card = _seed_channel_card(external_message_id="om_exp_1", ttl_hours=1.0)
        svc = get_decision_inbox_service()
        # 构造未来时间触发过期
        future_ts = time.time() + 7200
        status_code, body_exp = asyncio.run(
            coord.handle_card_action(
                {
                    "correlation_id": exp_card["proposal_id"],
                    "operator": {"external_user_id": "ou_owner_1"},
                    "submission": {"selected_keys": ["A"]},
                },
                svc=svc,
                now=future_ts,
            )
        )
        assert status_code == 409
        assert body_exp["error_code"] == "CARD_EXPIRED"

        # 409 CARD_SUPERSEDED + /api/bus/card-action 透传 HTTP 200 结构化错误体
        sup_card = _seed_channel_card(external_message_id="om_sup_1")
        svc.supersede(sup_card["proposal_id"], reason="被新卡替代")
        r_bus = client.post(
            "/api/bus/card-action",
            headers=headers,
            json={
                "correlation_id": sup_card["proposal_id"],
                "operator": {"external_user_id": "ou_owner_1"},
                "submission": {"selected_keys": ["A"]},
            },
        )
        assert r_bus.status_code == 200
        assert r_bus.json()["ok"] is False
        assert r_bus.json()["error_code"] == "CARD_SUPERSEDED"
        assert r_bus.json()["status"] == "superseded"

    def test_cross_end_supersede_and_patch_card_on_text_and_webui_resolve(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        patched_calls: list[dict[str, Any]] = []

        async def _fake_patch(item: dict[str, Any], *, status: str, summary_text: str) -> dict[str, Any]:
            patched_calls.append(
                {
                    "proposal_id": item["proposal_id"],
                    "message_id": item.get("external_message_id"),
                    "status": status,
                    "summary_text": summary_text,
                }
            )
            return {"success": True}

        monkeypatch.setattr(coord, "patch_card_for_item", _fake_patch)

        # 1) 飞书同 conv_key 收到普通文本消息 -> 挂起卡片保持 pending，绝不被新发言洗成失效或冻结
        card1 = _seed_channel_card(conv_key="feishu:oc_1", external_message_id="om_old_1")
        scheduler = IngestionScheduler([])
        enqueued: list[dict[str, Any]] = []

        async def _fake_enqueue(msg: dict[str, Any]) -> None:
            enqueued.append(msg)

        scheduler.set_pa_enqueue(_fake_enqueue)
        ch = ChannelConfig(
            name="feishu",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
        )

        async def _run_ingest() -> None:
            await scheduler.ingest_message(
                ch,
                {
                    "id": "om_text_new_1",
                    "prompt": "我先确认一个细节，回头再点上面那张卡",
                    "reply_context": {
                        "chat_type": "p2p",
                        "chat_id": "oc_1",
                        "open_id": "ou_owner_1",
                        "sender_id": "ou_owner_1",
                    },
                },
            )
            await asyncio.sleep(0.02)

        asyncio.run(_run_ingest())
        assert get_decision_inbox_service().get(card1["proposal_id"])["status"] == "pending"
        assert patched_calls == []

        # 收到文本消息后仍可正常点击原飞书卡提交决策
        class _FakePAForClick:
            async def enqueue_message(self, msg: dict[str, Any]) -> None:
                enqueued.append(msg)

        from frago.server.services import primary_agent_service as pas_mod

        monkeypatch.setattr(
            pas_mod.PrimaryAgentService,
            "get_instance",
            classmethod(lambda cls: _FakePAForClick()),
        )
        status_after_text, body_after_text = asyncio.run(
            coord.handle_card_action(
                {
                    "channel": "feishu",
                    "correlation_id": card1["proposal_id"],
                    "idempotency_key": "feishu:evt:after_text",
                    "operator": {"external_user_id": "ou_owner_1", "display_name": "张三"},
                    "submission": {"action_kind": "select", "selected_keys": ["A"]},
                }
            )
        )
        assert status_after_text == 200
        assert body_after_text["status"] == "answered"
        assert get_decision_inbox_service().get(card1["proposal_id"])["status"] == "resolved"

        # 2) WebUI resolve 批复带 external_message_id 的卡片 -> 仅冻结本卡(status='answered') + 唤醒，不误伤同会话另一张飞书卡
        patched_calls.clear()
        card2 = _seed_channel_card(conv_key="feishu:p2p:ou_owner_1", external_message_id="om_card_2")
        card2_sibling = _seed_channel_card(
            conv_key="feishu:p2p:ou_owner_1", external_message_id="om_card_2_sibling"
        )

        from frago.server.routes import decisions as decisions_route

        async def _empty_rows() -> list[dict[str, Any]]:
            return []

        monkeypatch.setattr(decisions_route, "collect_workbench_session_rows", _empty_rows)
        client = TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))
        r_web = client.post(
            f"/api/workbench/decisions/{card2['proposal_id']}/resolve",
            json={"choice": "B", "note": "WebUI 确认"},
        )
        assert r_web.status_code == 200
        assert r_web.json()["item"]["status"] == "resolved"
        assert any("【answer】B · 暂缓 —— 保持灰度观察" in m["prompt"] for m in enqueued)
        assert any(c["message_id"] == "om_card_2" and c["status"] == "answered" for c in patched_calls)
        assert get_decision_inbox_service().get(card2_sibling["proposal_id"])["status"] == "pending"
        assert not any(c["message_id"] == "om_card_2_sibling" for c in patched_calls)

    def test_stream_sink_accepts_card_action_and_cli_works(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.cli.main import cli

        enqueued: list[dict[str, Any]] = []

        class _FakePA:
            async def enqueue_message(self, msg: dict[str, Any]) -> None:
                enqueued.append(msg)

        from frago.server.services import primary_agent_service as pas_mod

        monkeypatch.setattr(pas_mod.PrimaryAgentService, "get_instance", classmethod(lambda cls: _FakePA()))

        # Stream sink routes type == "card_action"
        card_stream = _seed_channel_card(external_message_id="om_stream_1")
        scheduler = IngestionScheduler([])
        ch = ChannelConfig(
            name="feishu",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
        )
        sink = _ChannelIngestSink(scheduler, ch)
        line = json.dumps(
            {
                "type": "card_action",
                "correlation_id": card_stream["proposal_id"],
                "idempotency_key": "stream:evt:1",
                "operator": {"external_user_id": "ou_owner_1"},
                "submission": {"selected_keys": ["A"]},
            }
        ).encode("utf-8")
        asyncio.run(sink.on_stdout_line(line))
        assert get_decision_inbox_service().get(card_stream["proposal_id"])["status"] == "resolved"
        assert len(enqueued) == 1

        # CLI `frago channel card-action --payload-json ...`
        card_cli = _seed_channel_card(external_message_id="om_cli_1")
        runner = CliRunner()
        res = runner.invoke(
            cli,
            [
                "channel",
                "card-action",
                "--payload-json",
                json.dumps(
                    {
                        "channel": "feishu",
                        "correlation_id": card_cli["proposal_id"],
                        "operator": {"external_user_id": "ou_owner_1"},
                        "submission": {"selected_keys": ["B"]},
                    }
                ),
            ],
        )
        assert res.exit_code == 0, res.output
        out = json.loads(res.output)
        assert out["ok"] is True
        assert out["canonical_answer"] == "【answer】B · 暂缓 —— 保持灰度观察"

    def test_group_card_assignee_lock_allows_target_and_blocks_others_without_freezing(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = get_decision_inbox_service()
        enqueued: list[dict[str, Any]] = []

        class _FakePA:
            async def enqueue_message(self, msg: dict[str, Any]) -> None:
                enqueued.append(msg)

        from frago.server.services import primary_agent_service as pas_mod

        monkeypatch.setattr(pas_mod.PrimaryAgentService, "get_instance", classmethod(lambda cls: _FakePA()))

        headers = {"Authorization": "Bearer test-channel-token-xyz"}
        client = TestClient(create_app())

        # 1. 群聊指定决策人（带显示名）
        locked_item = svc.register_channel_card(
            card={
                "action_type": "single-choice",
                "question": "是否批准本周发布？",
                "options": [
                    {"key": "A", "label": "批准", "effect": "触发正式发布", "recommended": True},
                    {"key": "B", "label": "驳回", "effect": "取消发布"},
                ],
                "allowed_operators": ["ou_wangting", "on_union_lead"],
                "allowed_operator_labels": ["汪婷", "王总"],
            },
            conv_key="feishu:oc_group_release",
            channel="feishu",
            turn_marker="turn-grp-lock-1",
            reply_context={"chat_type": "group", "chat_id": "oc_group_release", "sender_id": "ou_requester"},
        )
        # 模拟发送完成回写外发消息 ID，确认原 reply_context 不会冲掉 allowed_operators
        svc.bind_delivery_result(
            locked_item["proposal_id"],
            external_message_id="om_grp_card_1",
            channel="feishu",
            reply_context={"chat_type": "group", "chat_id": "oc_group_release", "sender_id": "ou_requester"},
        )

        # 非指定群成员点击 -> /api/channels/card-action 返回 403 + 姓名 toast + 维持 pending
        r_forbid = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": locked_item["proposal_id"],
                "operator": {"open_id": "ou_bystander", "display_name": "路人甲"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert r_forbid.status_code == 403
        body_forbid = r_forbid.json()
        assert body_forbid["ok"] is False
        assert body_forbid["error_code"] == "FORBIDDEN_OPERATOR"
        assert body_forbid["status"] == "pending"
        assert body_forbid["toast"]["content"] == "仅限指定决策人（汪婷、王总）操作该决策卡"
        assert svc.get(locked_item["proposal_id"])["status"] == "pending"
        assert enqueued == []

        # 经 /api/bus/card-action 透传同样返回 HTTP 200 + ok=False + status=pending + 姓名 toast（飞书侧仅弹 toast 不冻结卡片）
        r_bus_forbid = client.post(
            "/api/bus/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": locked_item["proposal_id"],
                "operator": {"open_id": "ou_requester"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert r_bus_forbid.status_code == 200
        bus_body = r_bus_forbid.json()
        assert bus_body["ok"] is False
        assert bus_body["error_code"] == "FORBIDDEN_OPERATOR"
        assert bus_body["status"] == "pending"
        assert bus_body["toast"]["content"] == "仅限指定决策人（汪婷、王总）操作该决策卡"
        assert svc.get(locked_item["proposal_id"])["status"] == "pending"

        # 指定决策人点击（通过 union_id 命中同样放行） -> 200 answered 并唤醒会话
        r_allow = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": locked_item["proposal_id"],
                "operator": {"open_id": "ou_other", "union_id": "on_union_lead", "display_name": "王总"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert r_allow.status_code == 200
        assert r_allow.json()["ok"] is True
        assert r_allow.json()["status"] == "answered"
        assert svc.get(locked_item["proposal_id"])["status"] == "resolved"
        assert len(enqueued) == 1

        # 2. 群聊指定决策人但未传显示名 -> 保持原有默认拒绝提示文案
        locked_no_label = svc.register_channel_card(
            card={
                "action_type": "single-choice",
                "question": "确认清理缓存？",
                "options": [{"key": "A", "label": "清理", "effect": "释放空间"}],
                "allowed_operators": ["ou_wangting"],
            },
            conv_key="feishu:oc_group_release",
            channel="feishu",
            turn_marker="turn-grp-lock-2",
            reply_context={"chat_type": "group", "chat_id": "oc_group_release"},
        )
        r_no_label = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": locked_no_label["proposal_id"],
                "operator": {"open_id": "ou_bystander"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert r_no_label.status_code == 403
        assert r_no_label.json()["toast"]["content"] == "当前操作人不在允许决策名单内"
        assert svc.get(locked_no_label["proposal_id"])["status"] == "pending"

        # 3. 群聊未指定决策人 -> 保持兼容，任意群成员均可点击
        open_group_item = svc.register_channel_card(
            card={
                "action_type": "single-choice",
                "question": "午饭吃什么？",
                "options": [{"key": "A", "label": "拉面", "effect": "订拉面"}],
            },
            conv_key="feishu:oc_group_open",
            channel="feishu",
            turn_marker="turn-grp-open-1",
            reply_context={"chat_type": "group", "chat_id": "oc_group_open", "sender_id": "ou_sender"},
        )
        r_open = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": open_group_item["proposal_id"],
                "operator": {"open_id": "ou_any_member"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert r_open.status_code == 200
        assert r_open.json()["ok"] is True

        # 4. 私聊原锁定不回退
        p2p_card = _seed_channel_card(
            conv_key="feishu:p2p:ou_owner_p2p",
            external_message_id="om_p2p_lock",
            chat_type="p2p",
            open_id="ou_owner_p2p",
        )
        r_p2p_forbid = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": p2p_card["proposal_id"],
                "operator": {"open_id": "ou_stranger"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert r_p2p_forbid.status_code == 403
        assert r_p2p_forbid.json()["toast"]["content"] == "私聊决策卡仅限原对话发起人操作"

    def test_countersign_three_member_full_lifecycle(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = get_decision_inbox_service()
        enqueued: list[dict[str, Any]] = []
        patched_calls: list[dict[str, Any]] = []

        class _FakePA:
            async def enqueue_message(self, msg: dict[str, Any]) -> None:
                enqueued.append(msg)

        async def _fake_patch(item: dict[str, Any], *, status: str, summary_text: str) -> dict[str, Any]:
            patched_calls.append(
                {
                    "proposal_id": item["proposal_id"],
                    "message_id": item.get("external_message_id"),
                    "status": status,
                    "summary_text": summary_text,
                }
            )
            return {"success": True}

        from frago.server.services import primary_agent_service as pas_mod

        monkeypatch.setattr(pas_mod.PrimaryAgentService, "get_instance", classmethod(lambda cls: _FakePA()))
        monkeypatch.setattr(coord, "patch_card_for_item", _fake_patch)

        cs_item = svc.register_channel_card(
            card={
                "action_type": "choice-and-text",
                "title": "JP 升级方案全员会签",
                "question": "确认采用方案 B 开发全员会签卡后再升级吗？",
                "why": "需要三位负责人各自确认",
                "multi": True,
                "options": [
                    {"key": "A", "label": "同意", "effect": "按方案执行", "recommended": True},
                    {"key": "B", "label": "暂缓", "effect": "延迟评估"},
                ],
                "allowed_operators": ["ou_wt", "ou_jhw", "on_union_zs"],
                "allowed_operator_labels": ["汪婷", "纪宏伟", "张三"],
                "require_all": True,
            },
            conv_key="feishu:oc_group_cs_3",
            channel="feishu",
            turn_marker="turn-cs-3-1",
            reply_context={"chat_type": "group", "chat_id": "oc_group_cs_3", "sender_id": "ou_sender"},
        )
        svc.bind_delivery_result(
            cs_item["proposal_id"],
            external_message_id="om_cs_card_3",
            channel="feishu",
            conv_key="feishu:oc_group_cs_3",
            reply_context={"chat_type": "group", "chat_id": "oc_group_cs_3", "sender_id": "ou_sender"},
        )

        headers = {"Authorization": "Bearer test-channel-token-xyz"}
        client = TestClient(create_app())

        # Step 1: 第 1 人（汪婷）提交 -> pending + updated_card 含 1/3 且不唤醒
        r1 = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": cs_item["proposal_id"],
                "idempotency_key": "cs:evt:1",
                "operator": {"open_id": "ou_wt"},
                "submission": {"action_kind": "form", "selected_keys": ["A"], "text": ""},
            },
        )
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["ok"] is True
        assert b1["status"] == "pending"
        assert b1["dispatched"] is False
        assert b1["toast"] == {
            "type": "success",
            "content": "已记录你的确认（1/3），等待其余成员确认",
        }
        assert b1["countersign_progress"]["confirmed_count"] == 1
        assert b1["countersign_progress"]["total"] == 3
        assert b1["countersign_progress"]["all_signed"] is False
        assert b1["updated_card"]["schema"] == "2.0"
        assert b1["updated_card"]["header"]["title"]["content"] == "JP 升级方案全员会签"
        top_md_1 = b1["updated_card"]["body"]["elements"][0]["content"]
        assert "**全员会签（已确认 1/3）**" in top_md_1
        assert "✅ **已确认**：汪婷（A · 同意）" in top_md_1
        assert "⏳ **待确认**：纪宏伟、张三" in top_md_1
        # 活卡必须保留表单与多选控件
        form_els_1 = [e for e in b1["updated_card"]["body"]["elements"] if e.get("tag") == "form"]
        assert len(form_els_1) == 1
        assert form_els_1[0]["elements"][0]["tag"] == "multi_select_static"
        assert svc.get(cs_item["proposal_id"])["status"] == "pending"
        assert enqueued == []
        assert patched_calls == []

        # Step 2: 非指定第 4 人点击 -> 403 硬拦截且不污染进度
        r_forbid = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": cs_item["proposal_id"],
                "idempotency_key": "cs:evt:forbid",
                "operator": {"open_id": "ou_outsider", "display_name": "路人丁"},
                "submission": {"action_kind": "form", "selected_keys": ["B"]},
            },
        )
        assert r_forbid.status_code == 403
        assert r_forbid.json()["error_code"] == "FORBIDDEN_OPERATOR"
        assert r_forbid.json()["status"] == "pending"
        assert "汪婷、纪宏伟、张三" in r_forbid.json()["toast"]["content"]
        assert len(svc.get(cs_item["proposal_id"])["reply_context"]["countersign_records"]) == 1
        assert enqueued == []

        # Step 3: 第 1 人重复点击 -> ALREADY_SIGNED 不重复计数、不覆盖原选择、返回最新活卡
        r1_dup = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": cs_item["proposal_id"],
                "idempotency_key": "cs:evt:1-dup",
                "operator": {"open_id": "ou_wt"},
                "submission": {"action_kind": "form", "selected_keys": ["B"], "text": "试图改票"},
            },
        )
        assert r1_dup.status_code == 200
        b1_dup = r1_dup.json()
        assert b1_dup["ok"] is True
        assert b1_dup["error_code"] == "ALREADY_SIGNED"
        assert b1_dup["status"] == "pending"
        assert b1_dup["dispatched"] is False
        assert b1_dup["toast"] == {
            "type": "info",
            "content": "你已完成确认，正在等待其余成员（1/3）",
        }
        assert b1_dup["countersign_progress"]["confirmed_count"] == 1
        assert b1_dup["countersign_progress"]["confirmed"][0]["selected_keys"] == ["A"]
        assert isinstance(b1_dup["updated_card"], dict)
        assert enqueued == []

        # Step 4: 第 2 人（纪宏伟）提交带补充意见 -> 2/3 + 刷新 updated_card 且不唤醒
        r2 = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": cs_item["proposal_id"],
                "idempotency_key": "cs:evt:2",
                "operator": {"open_id": "ou_jhw"},
                "submission": {
                    "action_kind": "form",
                    "selected_keys": ["A"],
                    "text": "今晚 22:00 后升级",
                },
            },
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["ok"] is True
        assert b2["status"] == "pending"
        assert b2["dispatched"] is False
        assert b2["toast"]["content"] == "已记录你的确认（2/3），等待其余成员确认"
        assert b2["countersign_progress"]["confirmed_count"] == 2
        assert b2["countersign_progress"]["pending_count"] == 1
        top_md_2 = b2["updated_card"]["body"]["elements"][0]["content"]
        assert "**全员会签（已确认 2/3）**" in top_md_2
        assert "纪宏伟（A · 同意（补充：今晚 22:00 后升级））" in top_md_2
        assert "⏳ **待确认**：张三" in top_md_2
        assert svc.get(cs_item["proposal_id"])["status"] == "pending"
        assert enqueued == []

        # Step 5: 第 3 人（张三通过 union_id 命中）提交 -> answered + 汇总全员选择与备注 + 唤醒 1 次 + 跨端 patch_card
        r3 = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": cs_item["proposal_id"],
                "idempotency_key": "cs:evt:3",
                "operator": {"open_id": "ou_other_zs", "union_id": "on_union_zs"},
                "submission": {
                    "action_kind": "form",
                    "selected_keys": ["B"],
                    "text": "建议补充灰度监控",
                },
            },
        )
        assert r3.status_code == 200
        b3 = r3.json()
        assert b3["ok"] is True
        assert b3["status"] == "answered"
        assert b3["dispatched"] is True
        assert b3["toast"] == {
            "type": "success",
            "content": "全员已确认（3/3），决策已落盘",
        }
        assert b3["countersign_progress"]["confirmed_count"] == 3
        assert b3["countersign_progress"]["pending_count"] == 0
        assert b3["countersign_progress"]["all_signed"] is True

        expected_answer = (
            "【answer】全员会签完成（3/3）：\n"
            "- 汪婷：A · 同意\n"
            "- 纪宏伟：A · 同意（补充：今晚 22:00 后升级）\n"
            "- 张三：B · 暂缓（补充：建议补充灰度监控）"
        )
        assert b3["canonical_answer"] == expected_answer
        assert b3["resolved_summary"]["answer_text"] == expected_answer
        assert b3["resolved_summary"]["answered_by"] == "汪婷、纪宏伟、张三"

        final_item = svc.get(cs_item["proposal_id"])
        assert final_item["status"] == "resolved"
        assert final_item["resolution"]["mode"] == "countersign_all"
        assert len(final_item["resolution"]["participants"]) == 3
        assert len(enqueued) == 1
        assert enqueued[0]["prompt"] == expected_answer
        assert any(
            c["message_id"] == "om_cs_card_3" and c["status"] == "answered"
            for c in patched_calls
        )

        # 结案后同幂等键重放 -> 200 IDEMPOTENT_REPLAY 且不再唤醒
        r3_replay = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": cs_item["proposal_id"],
                "idempotency_key": "cs:evt:3",
                "operator": {"open_id": "ou_other_zs", "union_id": "on_union_zs"},
                "submission": {"action_kind": "form", "selected_keys": ["B"]},
            },
        )
        assert r3_replay.status_code == 200
        assert r3_replay.json()["error_code"] == "IDEMPOTENT_REPLAY"
        assert r3_replay.json()["dispatched"] is False
        assert len(enqueued) == 1

    def test_countersign_concurrent_threads_no_lost_votes(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import threading
        from concurrent.futures import ThreadPoolExecutor

        enqueued: list[dict[str, Any]] = []

        class _FakePA:
            async def enqueue_message(self, msg: dict[str, Any]) -> None:
                enqueued.append(msg)

        async def _noop_patch(item: dict[str, Any], *, status: str, summary_text: str) -> dict[str, Any]:
            return {"success": True}

        from frago.server.services import primary_agent_service as pas_mod

        monkeypatch.setattr(pas_mod.PrimaryAgentService, "get_instance", classmethod(lambda cls: _FakePA()))
        monkeypatch.setattr(coord, "patch_card_for_item", _noop_patch)

        svc = get_decision_inbox_service()

        # 场景 A：3 人会签中前 2 人双线程同时提交 -> 均成功、0 丢票、未提前结案
        card3 = svc.register_channel_card(
            card={
                "action_type": "single-choice",
                "question": "并发测试 3 人会签",
                "options": [
                    {"key": "A", "label": "同意", "effect": "通过"},
                    {"key": "B", "label": "反对", "effect": "拒绝"},
                ],
                "allowed_operators": ["ou_c1", "ou_c2", "ou_c3"],
                "allowed_operator_labels": ["甲", "乙", "丙"],
                "require_all": True,
            },
            conv_key="feishu:oc_concurrent_3",
            channel="feishu",
            turn_marker="turn-conc-3",
            reply_context={"chat_type": "group", "chat_id": "oc_concurrent_3"},
        )
        barrier_a = threading.Barrier(2)

        def _submit_one(op_id: str, key: str, idem: str) -> tuple[int, dict[str, Any]]:
            barrier_a.wait(timeout=5.0)
            return asyncio.run(
                coord.handle_card_action(
                    {
                        "channel": "feishu",
                        "correlation_id": card3["proposal_id"],
                        "idempotency_key": idem,
                        "operator": {"open_id": op_id},
                        "submission": {"action_kind": "select", "selected_keys": [key]},
                    }
                )
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_submit_one, "ou_c1", "A", "conc:a:1")
            f2 = pool.submit(_submit_one, "ou_c2", "B", "conc:a:2")
            res1 = f1.result(timeout=10.0)
            res2 = f2.result(timeout=10.0)

        assert res1[0] == 200 and res1[1]["status"] == "pending" and res1[1]["dispatched"] is False
        assert res2[0] == 200 and res2[1]["status"] == "pending" and res2[1]["dispatched"] is False
        after_a = get_decision_inbox_service().get(card3["proposal_id"])
        assert after_a["status"] == "pending"
        signed_ops = {r["operator_id"] for r in after_a["reply_context"]["countersign_records"]}
        assert signed_ops == {"ou_c1", "ou_c2"}
        assert enqueued == []

        # 场景 B：2 人会签中两人同时提交 -> 恰好 1 个 pending + 1 个 answered，汇总 2 人且仅唤醒 1 次
        card2 = svc.register_channel_card(
            card={
                "action_type": "single-choice",
                "question": "并发测试 2 人终态竞争",
                "options": [
                    {"key": "A", "label": "同意", "effect": "通过"},
                    {"key": "B", "label": "暂缓", "effect": "观望"},
                ],
                "allowed_operators": ["ou_d1", "ou_d2"],
                "allowed_operator_labels": ["大王", "小王"],
                "require_all": True,
            },
            conv_key="feishu:oc_concurrent_2",
            channel="feishu",
            turn_marker="turn-conc-2",
            reply_context={"chat_type": "group", "chat_id": "oc_concurrent_2"},
        )
        barrier_b = threading.Barrier(2)

        def _submit_two(op_id: str, key: str, idem: str) -> tuple[int, dict[str, Any]]:
            barrier_b.wait(timeout=5.0)
            return asyncio.run(
                coord.handle_card_action(
                    {
                        "channel": "feishu",
                        "correlation_id": card2["proposal_id"],
                        "idempotency_key": idem,
                        "operator": {"open_id": op_id},
                        "submission": {"action_kind": "select", "selected_keys": [key]},
                    }
                )
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            g1 = pool.submit(_submit_two, "ou_d1", "A", "conc:b:1")
            g2 = pool.submit(_submit_two, "ou_d2", "B", "conc:b:2")
            r_d1 = g1.result(timeout=10.0)
            r_d2 = g2.result(timeout=10.0)

        assert r_d1[0] == 200 and r_d2[0] == 200
        statuses = sorted([r_d1[1]["status"], r_d2[1]["status"]])
        assert statuses == ["answered", "pending"]
        dispatched_flags = sorted([bool(r_d1[1]["dispatched"]), bool(r_d2[1]["dispatched"])])
        assert dispatched_flags == [False, True]
        after_b = get_decision_inbox_service().get(card2["proposal_id"])
        assert after_b["status"] == "resolved"
        assert after_b["resolution"]["mode"] == "countersign_all"
        assert {p["operator_id"] for p in after_b["resolution"]["participants"]} == {"ou_d1", "ou_d2"}
        assert len(enqueued) == 1
        assert "大王：A · 同意" in enqueued[0]["prompt"]
        assert "小王：B · 暂缓" in enqueued[0]["prompt"]

    def test_multi_assignee_without_require_all_keeps_any_one_freezes_behavior(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = get_decision_inbox_service()
        enqueued: list[dict[str, Any]] = []

        class _FakePA:
            async def enqueue_message(self, msg: dict[str, Any]) -> None:
                enqueued.append(msg)

        from frago.server.services import primary_agent_service as pas_mod

        monkeypatch.setattr(pas_mod.PrimaryAgentService, "get_instance", classmethod(lambda cls: _FakePA()))

        item = svc.register_channel_card(
            card={
                "action_type": "single-choice",
                "question": "任一指定人确认即可冻结？",
                "options": [
                    {"key": "A", "label": "确认", "effect": "立即执行"},
                    {"key": "B", "label": "取消", "effect": "终止"},
                ],
                "allowed_operators": ["ou_wt", "ou_jhw"],
                "allowed_operator_labels": ["汪婷", "纪宏伟"],
            },
            conv_key="feishu:oc_group_anyone",
            channel="feishu",
            turn_marker="turn-anyone-1",
            reply_context={"chat_type": "group", "chat_id": "oc_group_anyone"},
        )
        headers = {"Authorization": "Bearer test-channel-token-xyz"}
        client = TestClient(create_app())

        # 第 1 位指定人点击后立即结案并冻结
        r1 = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": item["proposal_id"],
                "idempotency_key": "anyone:1",
                "operator": {"open_id": "ou_wt", "display_name": "汪婷"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert r1.status_code == 200
        assert r1.json()["status"] == "answered"
        assert r1.json()["dispatched"] is True
        assert "updated_card" not in r1.json()
        assert svc.get(item["proposal_id"])["status"] == "resolved"
        assert svc.get(item["proposal_id"])["resolution"]["mode"] == "human_approve"
        assert len(enqueued) == 1

        # 第 2 位指定人再点击 -> 409 ALREADY_RESOLVED
        r2 = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": item["proposal_id"],
                "idempotency_key": "anyone:2",
                "operator": {"open_id": "ou_jhw", "display_name": "纪宏伟"},
                "submission": {"action_kind": "select", "selected_keys": ["B"]},
            },
        )
        assert r2.status_code == 409
        assert r2.json()["error_code"] == "ALREADY_RESOLVED"
        assert len(enqueued) == 1

    def test_feishu_group_new_messages_and_sibling_resolutions_preserve_cards(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """大群多卡并发 + 他人新发言 + 单卡/会签结案：均不洗掉同群其余飞书交互卡，且唤醒携带卡题与提交人。"""
        from frago.server.services import primary_agent_service as pas_mod
        from frago.server.services.primary.rendering import format_queue_messages

        svc = get_decision_inbox_service()
        enqueued: list[dict[str, Any]] = []
        patched: list[dict[str, Any]] = []

        class _FakePA:
            async def enqueue_message(self, msg: dict[str, Any]) -> None:
                enqueued.append(msg)

        async def _fake_patch(item: dict[str, Any], *, status: str, summary_text: str) -> dict[str, Any]:
            patched.append(
                {
                    "proposal_id": item["proposal_id"],
                    "message_id": item.get("external_message_id"),
                    "status": status,
                }
            )
            return {"success": True}

        monkeypatch.setattr(pas_mod.PrimaryAgentService, "get_instance", classmethod(lambda cls: _FakePA()))
        monkeypatch.setattr(coord, "patch_card_for_item", _fake_patch)

        conv_key = "feishu:cli_bot1:oc_weichi_grp"
        channel = "feishu:cli_bot1"
        session_id = "sess_weichi_shared"

        # 卡 1：指定给汪婷的审批卡
        card_wt = svc.register_channel_card(
            card={
                "action_type": "single-choice",
                "question": "《春季新品小红书文案》是否通过终审？",
                "options": [
                    {"key": "A", "label": "通过", "effect": "进入发布排期"},
                    {"key": "B", "label": "修改", "effect": "退回重写"},
                ],
                "allowed_operators": ["ou_wt"],
                "allowed_operator_labels": ["汪婷"],
            },
            conv_key=conv_key,
            channel=channel,
            session_id=session_id,
            turn_marker="turn-wt-1",
            reply_context={"chat_type": "group", "chat_id": "oc_weichi_grp", "secret_profile": "cli_bot1"},
        )
        svc.bind_delivery_result(card_wt["proposal_id"], external_message_id="om_wt_1")

        # 卡 2：2 人全员会签卡（汪婷 + 纪宏伟）
        card_cs = svc.register_channel_card(
            card={
                "action_type": "single-choice",
                "question": "全员会签：明日上线清单确认",
                "options": [
                    {"key": "A", "label": "确认无误", "effect": "准时上线"},
                    {"key": "B", "label": "有意见", "effect": "暂缓调整"},
                ],
                "allowed_operators": ["ou_wt", "ou_jhw"],
                "allowed_operator_labels": ["汪婷", "纪宏伟"],
                "require_all": True,
            },
            conv_key=conv_key,
            channel=channel,
            session_id=session_id,
            turn_marker="turn-cs-1",
            reply_context={"chat_type": "group", "chat_id": "oc_weichi_grp", "secret_profile": "cli_bot1"},
        )
        svc.bind_delivery_result(card_cs["proposal_id"], external_message_id="om_cs_1")

        # 卡 3：定时任务推送到同群的提案卡（source='schedule'）
        card_sched = svc.propose(
            question="本周投放预算是否追加 5000 元？",
            action_type="single-choice",
            options=[
                {"key": "A", "label": "同意追加", "effect": "调高日预算"},
                {"key": "B", "label": "保持原预算", "effect": "不改动"},
            ],
            source="schedule",
            schedule_id="sch_budget_1",
            conv_key=conv_key,
            channel=channel,
            session_id=session_id,
            reply_context={"chat_type": "group", "chat_id": "oc_weichi_grp", "secret_profile": "cli_bot1"},
            external_message_id="om_sched_1",
            deliver_to_channel=False,
        )

        # 卡 4：同 session 的 WebUI 搁置影子（source='session', channel=None）—— 应被线性策略清理
        webui_shadow = svc.propose(
            question="WebUI 影子",
            source="session",
            dedup_key=f"session:{session_id}",
            session_id=session_id,
            deliver_to_channel=False,
        )

        headers = {"Authorization": "Bearer test-channel-token-xyz"}
        client = TestClient(create_app())

        # 1) 汪婷先在会签卡上签第 1 票（1/2）
        r_cs1 = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": channel,
                "correlation_id": card_cs["proposal_id"],
                "idempotency_key": "grp:cs:1",
                "operator": {"open_id": "ou_wt", "display_name": "汪婷"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert r_cs1.status_code == 200
        assert r_cs1.json()["status"] == "pending"
        assert r_cs1.json()["countersign_progress"]["confirmed_count"] == 1

        # 2) 李四在大群里发新文本消息问别的事 -> 全部 3 张飞书卡保持 pending，会签 1/2 进度完好，0 次 superseded 冻卡
        scheduler = IngestionScheduler([])
        scheduler.set_pa_enqueue(_FakePA().enqueue_message)
        ch = ChannelConfig(
            name=channel,
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            secret_profile="cli_bot1",
        )

        async def _ingest_lisi() -> None:
            await scheduler.ingest_message(
                ch,
                {
                    "id": "om_lisi_msg_1",
                    "prompt": "@机器人 帮我查下昨天的投放日报",
                    "reply_context": {
                        "chat_type": "group",
                        "chat_id": "oc_weichi_grp",
                        "sender_id": "ou_lisi",
                        "secret_profile": "cli_bot1",
                    },
                },
            )
            await asyncio.sleep(0.02)

        asyncio.run(_ingest_lisi())
        assert svc.get(card_wt["proposal_id"])["status"] == "pending"
        assert svc.get(card_cs["proposal_id"])["status"] == "pending"
        assert svc.get(card_sched["proposal_id"])["status"] == "pending"
        assert not any(p["status"] == "superseded" for p in patched)

        # 3) 汪婷点击卡 1 结案 -> 卡 1 变 resolved，卡 2（会签 1/2）与卡 3（定时卡）均保持 pending，不被洗掉！
        enqueued.clear()
        r_wt = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": channel,
                "correlation_id": card_wt["proposal_id"],
                "idempotency_key": "grp:wt:1",
                "operator": {"open_id": "ou_wt", "display_name": "汪婷"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert r_wt.status_code == 200
        assert r_wt.json()["status"] == "answered"
        assert svc.get(card_wt["proposal_id"])["status"] == "resolved"
        assert svc.get(card_cs["proposal_id"])["status"] == "pending"
        assert svc.get(card_sched["proposal_id"])["status"] == "pending"
        # WebUI 影子（source='session', channel=None）遵循 webui 线性策略正常被 superseded
        assert svc.get(webui_shadow["proposal_id"])["status"] == "superseded"
        assert not any(p["status"] == "superseded" for p in patched)

        # 验证唤醒消息携带卡题与提交人，rendering.py 渲染出清晰防混标识
        assert len(enqueued) == 1
        assert enqueued[0]["decision_proposal_id"] == card_wt["proposal_id"]
        assert enqueued[0]["decision_question"] == "《春季新品小红书文案》是否通过终审？"
        assert enqueued[0]["decision_operator"] == "汪婷"
        rendered = format_queue_messages(None, [enqueued[0]])
        assert f"[对应决策卡] 编号: {card_wt['proposal_id']} | 问题: 《春季新品小红书文案》是否通过终审？ | 提交人: 汪婷" in rendered
        assert "【answer】A · 通过 —— 进入发布排期" in rendered

        # 4) 纪宏伟随后补签会签卡第 2 票（2/2）-> 会签卡正常汇总结案，且不误伤卡 3（定时卡）
        enqueued.clear()
        r_cs2 = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": channel,
                "correlation_id": card_cs["proposal_id"],
                "idempotency_key": "grp:cs:2",
                "operator": {"open_id": "ou_jhw", "display_name": "纪宏伟"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert r_cs2.status_code == 200
        assert r_cs2.json()["status"] == "answered"
        assert svc.get(card_cs["proposal_id"])["status"] == "resolved"
        assert svc.get(card_sched["proposal_id"])["status"] == "pending"
        assert not any(p["status"] == "superseded" for p in patched)

        # 5) 显式按 proposal_id 替代仍可用（不破坏显式作废能力）
        svc.supersede(card_sched["proposal_id"], reason="人工主动撤销该提案")
        assert svc.get(card_sched["proposal_id"])["status"] == "superseded"

    def test_echo_frozen_card_never_exposes_raw_open_id_and_resolves_human_name(
        self, isolated_env: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """点卡回显冻结卡绝不露出 raw open_id 与 【answer】 协议头，优先展示真实姓名或干净时间栏。"""
        from frago.server.services import primary_agent_service as pas_mod

        enqueued: list[dict[str, Any]] = []

        class _FakePA:
            async def enqueue_message(self, msg: dict[str, Any]) -> None:
                enqueued.append(msg)

        monkeypatch.setattr(pas_mod.PrimaryAgentService, "get_instance", classmethod(lambda cls: _FakePA()))

        svc = get_decision_inbox_service()
        headers = {"Authorization": "Bearer test-channel-token-xyz"}
        client = TestClient(create_app())

        # Case A：无 display_name、无 sender_name、仅传飞书 open_id -> 绝不在冻结卡上露出 ou_xxx
        card_dm = _seed_channel_card(
            conv_key="feishu:p2p:ou_50163e43de5639cce221ece1d5fc9397",
            open_id="ou_50163e43de5639cce221ece1d5fc9397",
            external_message_id="om_dm_no_name",
        )
        r_dm = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": card_dm["proposal_id"],
                "idempotency_key": "echo:dm:1",
                "operator": {"open_id": "ou_50163e43de5639cce221ece1d5fc9397"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert r_dm.status_code == 200
        body_dm = r_dm.json()
        assert body_dm["resolved_summary"]["display_actor"] == ""
        assert body_dm["resolved_summary"]["answered_by"] == "human"
        frozen_dm = body_dm["frozen_card"]
        frozen_dm_json = json.dumps(frozen_dm, ensure_ascii=False)
        assert "ou_50163e43de5639cce221ece1d5fc9397" not in frozen_dm_json
        assert "【answer】" not in frozen_dm_json
        assert "确认人：" not in frozen_dm_json
        assert "提交时间：" in frozen_dm_json
        assert "**原问题**：是否立即推送生产版本？" in frozen_dm_json
        assert "**已选方案**：A · 立即发布" in frozen_dm_json
        assert frozen_dm["config"]["wide_screen_mode"] is True
        assert frozen_dm["config"]["width_mode"] == "fill"

        # Case B：有指定人标签（allowed_operator_labels）或 sender_name 时，即使回调只传 open_id 也能显示真实中文名
        card_grp = svc.register_channel_card(
            card={
                "action_type": "single-choice",
                "question": "确认小红书文案？",
                "options": [
                    {"key": "A", "label": "通过", "effect": "立即排期"},
                    {"key": "B", "label": "退回", "effect": "修改文案"},
                ],
                "allowed_operators": ["ou_wt_999"],
                "allowed_operator_labels": ["汪婷"],
            },
            conv_key="feishu:oc_grp_name",
            channel="feishu",
            turn_marker="turn-name-1",
            reply_context={"chat_type": "group", "chat_id": "oc_grp_name"},
        )
        r_grp = client.post(
            "/api/channels/card-action",
            headers=headers,
            json={
                "channel": "feishu",
                "correlation_id": card_grp["proposal_id"],
                "idempotency_key": "echo:grp:1",
                "operator": {"open_id": "ou_wt_999"},
                "submission": {"action_kind": "select", "selected_keys": ["A"]},
            },
        )
        assert r_grp.status_code == 200
        body_grp = r_grp.json()
        assert body_grp["resolved_summary"]["display_actor"] == "汪婷"
        assert body_grp["resolved_summary"]["answered_by"] == "汪婷"
        frozen_grp_json = json.dumps(body_grp["frozen_card"], ensure_ascii=False)
        assert "ou_wt_999" not in frozen_grp_json
        assert "确认人：汪婷 ｜ " in frozen_grp_json
