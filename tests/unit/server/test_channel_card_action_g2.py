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

        # 1) 同 conv_key 收到普通文本消息 -> 挂起卡片置 superseded 并异步冻结飞书旧卡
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
                    "prompt": "算了，直接按 B 执行",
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
        assert get_decision_inbox_service().get(card1["proposal_id"])["status"] == "superseded"
        assert len(patched_calls) == 1
        assert patched_calls[0]["message_id"] == "om_old_1"
        assert patched_calls[0]["status"] == "superseded"

        # 2) WebUI resolve 批复带 external_message_id 的卡片 -> 触发 patch_card(status='answered') + 唤醒
        patched_calls.clear()
        card2 = _seed_channel_card(conv_key="feishu:p2p:ou_owner_1", external_message_id="om_card_2")

        class _FakePA:
            async def enqueue_message(self, msg: dict[str, Any]) -> None:
                enqueued.append(msg)

        from frago.server.routes import decisions as decisions_route
        from frago.server.services import primary_agent_service as pas_mod

        monkeypatch.setattr(pas_mod.PrimaryAgentService, "get_instance", classmethod(lambda cls: _FakePA()))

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
