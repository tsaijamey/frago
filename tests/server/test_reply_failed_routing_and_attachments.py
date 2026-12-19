"""Tests for Track 2 Vulnerability 2 & Multi-Attachment Partial Failure (SEC-C02, SEC-E01, SEC-E02)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from frago.server.services import pa_outbox
from frago.server.services.primary import delivery as pa_delivery
from frago.server.services.primary import dispatcher as pa_dispatcher
from frago.server.services.primary import rendering as pa_rendering
from frago.server.services.primary_agent_service import PrimaryAgentService
from frago.server.services.task_lifecycle import TaskLifecycle


def _make_svc() -> PrimaryAgentService:
    svc = PrimaryAgentService.__new__(PrimaryAgentService)
    svc._reply_context_cache = {}
    svc._conv_route_cache = {}
    svc._reply_failed_depth = {}
    svc._message_queue = asyncio.Queue()
    svc._schedule_msg_map = {}
    svc._lifecycle = MagicMock()
    svc._broadcast_pa_event = AsyncMock()
    svc._warn_bareword_paths = MagicMock()
    return svc


# =============================================================================
# SEC-C02: 多附件部分失败精准追踪不重发
# =============================================================================


class TestMultiAttachmentPartialFailure:
    def test_sec_c02_five_attachments_partial_failure_no_resend(self, tmp_path, monkeypatch):
        """5 attachments: #1 & #2 succeed, #3 fails (rate limit), #4 missing, #5 succeeds.
        Result accurately lists sent & failed, never re-sends #1 or #2, and cleans up staging."""
        monkeypatch.setenv("FRAGO_OUTBOX_STAGING_DIR", str(tmp_path / "staging"))
        f1 = tmp_path / "1.pdf"
        f2 = tmp_path / "2.png"
        f3 = tmp_path / "3.html"
        f4_missing = tmp_path / "4_missing.md"
        d5 = tmp_path / "5_dir"
        f1.write_text("1", encoding="utf-8")
        f2.write_text("2", encoding="utf-8")
        f3.write_text("3", encoding="utf-8")
        d5.mkdir()
        (d5 / "inside.txt").write_text("5", encoding="utf-8")

        sent_calls: list[dict] = []

        class _PartialRunner:
            def run(self, recipe, params=None, secret_profile=None, readable_files=None):  # noqa: ARG002
                p = dict(params or {})
                sent_calls.append(p)
                if p.get("file_path") == str(f3.resolve()):
                    raise RuntimeError("Feishu rate limit 99991400")
                return {"status": "ok", "data": {"message_id": f"om_{len(sent_calls)}"}}

        import frago.recipes.runner as runner_mod

        monkeypatch.setattr(runner_mod, "RecipeRunner", _PartialRunner)
        monkeypatch.setattr(
            TaskLifecycle,
            "_resolve_channel_delivery",
            staticmethod(lambda _ch: ("feishu_send_message", None)),
        )

        res = TaskLifecycle().deliver(
            "feishu",
            {"text": "本次交付 5 个附件"},
            reply_context={"chat_id": "oc_group_a"},
            attachments=[
                {"kind": "file", "path": str(f1)},
                {"kind": "image", "path": str(f2)},
                {"kind": "file", "path": str(f3)},
                {"kind": "file", "path": str(f4_missing)},
                {"kind": "dir", "path": str(d5)},
            ],
        )

        assert res["status"] == "error"
        assert res["text_delivered"] is True
        assert res["partial_failure"] is True

        sent_paths = [a["path"] for a in res["sent_attachments"]]
        failed_paths = [a["path"] for a in res["failed_attachments"]]
        assert sent_paths == [str(f1), str(f2), str(d5)]
        assert failed_paths == [str(f3), str(f4_missing)]
        assert "rate limit" in res["failed_attachments"][0]["error"]
        assert "不存在" in res["failed_attachments"][1]["error"]

        # #1 and #2 were each sent strictly once (never retried/duplicated)
        assert sum(1 for c in sent_calls if c.get("file_path") == str(f1.resolve())) == 1
        assert sum(1 for c in sent_calls if c.get("image_path") == str(f2.resolve())) == 1
        # Staging directory for #5 is completely cleaned up
        staging_dir = tmp_path / "staging"
        assert not staging_dir.exists() or list(staging_dir.iterdir()) == []


# =============================================================================
# SEC-E01: reply_failed 精准回流原会话，不落入 __fallback__，兜底禁跨群代发
# =============================================================================


class TestReplyFailedRoutingAndFallbackBoundary:
    def test_sec_e01_reply_failed_routes_back_to_original_conv_not_fallback(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FRAGO_OUTBOX_DIR", str(tmp_path / "outbox"))
        svc = _make_svc()
        svc._lifecycle.deliver.return_value = {
            "status": "error",
            "error": "附件部分投递失败",
            "text_delivered": True,
            "sent_attachments": [{"kind": "file", "path": "/data/a.pdf"}],
            "failed_attachments": [{"kind": "file", "path": "/data/b.pdf", "error": "rate limit"}],
        }

        conv_key = "feishu:oc_group_a"
        reply_ctx = {"chat_id": "oc_group_a", "chat_name": "大助理"}
        route = {
            "channel": "feishu",
            "conv_key": conv_key,
            "reply_context": reply_ctx,
            "task_id": "t_1",
        }

        asyncio.run(pa_delivery.deliver(svc, "正文内容", route))

        assert svc._message_queue.qsize() == 1
        enqueued = svc._message_queue.get_nowait()
        assert enqueued["type"] == "reply_failed"
        assert enqueued["conv_key"] == conv_key
        assert enqueued["thread_id"] == conv_key
        assert enqueued["reply_context"] == reply_ctx
        assert enqueued["text_delivered"] is True
        assert enqueued["sent_attachments"] == [{"kind": "file", "path": "/data/a.pdf"}]
        assert enqueued["failed_attachments"] == [
            {"kind": "file", "path": "/data/b.pdf", "error": "rate limit"}
        ]
        assert enqueued["reply_failed_depth"] == 1

        # Dispatcher routes this reply_failed strictly to conv_key, NEVER None/__fallback__
        assert pa_dispatcher.resolve_thread_id(enqueued) == conv_key

        # Rendering clearly informs original session of delivered text, sent & failed items
        rendered = pa_rendering.format_queue_messages(svc, [enqueued])
        assert "正文状态: 已送达（切勿重复发送正文）" in rendered
        assert "已成功发送的附件（切勿重发）: /data/a.pdf" in rendered
        assert "/data/b.pdf: rate limit" in rendered

    def test_sec_e01_unattributed_failure_to_fallback_strips_business_attachments(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FRAGO_OUTBOX_DIR", str(tmp_path / "outbox"))
        svc = _make_svc()
        svc._lifecycle.deliver.return_value = {
            "status": "error",
            "error": "global send failed",
            "text_delivered": False,
            "sent_attachments": [],
            "failed_attachments": [{"kind": "file", "path": "/secret/biz.pdf", "error": "err"}],
        }

        # Route with NO conv_key (global system alert)
        asyncio.run(pa_delivery.deliver(svc, "全局系统告警", {"channel": "feishu"}))

        enqueued = svc._message_queue.get_nowait()
        assert enqueued["type"] == "reply_failed"
        assert "conv_key" not in enqueued
        assert "thread_id" not in enqueued
        assert enqueued["allow_cross_group_attachments"] is False
        assert "failed_attachments" not in enqueued
        assert pa_dispatcher.resolve_thread_id(enqueued) is None  # legitimate fallback

        rendered = pa_rendering.format_queue_messages(svc, [enqueued])
        assert "严禁跨群静默代发业务附件" in rendered
        assert "/secret/biz.pdf" not in rendered

    def test_sec_e01_fallback_cannot_attach_or_drain_outbox(self, tmp_path, monkeypatch):
        monkeypatch.setenv("FRAGO_OUTBOX_DIR", str(tmp_path / "outbox"))
        f = tmp_path / "biz.pdf"
        f.write_text("x", encoding="utf-8")

        from frago.recipes.attachment_security import AttachmentSecurityError

        with pytest.raises(AttachmentSecurityError) as exc_info:
            pa_outbox.append("__fallback__", files=[str(f)])
        assert exc_info.value.code == "FALLBACK_ATTACHMENT_BLOCKED"

        # Even if a stale outbox file somehow existed for __fallback__, deliver skips draining it
        svc = _make_svc()
        svc._lifecycle.deliver.return_value = {"status": "ok"}
        asyncio.run(
            pa_delivery.deliver(
                svc,
                "sys notice",
                {"channel": "feishu", "conv_key": "__fallback__"},
            )
        )
        assert svc._lifecycle.deliver.call_args.kwargs["attachments"] == []

    def test_busy_or_restarted_conv_preserves_route_cache_on_reply_failed(self):
        """When reply_failed arrives after restart (empty cache) or when existing
        cache has richer reply_context, route cache is restored/preserved accurately."""
        svc = _make_svc()
        conv_key = "feishu:oc_restart"
        reply_ctx = {"chat_id": "oc_restart", "chat_name": "项目群"}

        # Server restarted: cache empty -> enqueue reply_failed restores cache
        ok = asyncio.run(
            svc.enqueue_message({
                "type": "reply_failed",
                "channel": "feishu",
                "conv_key": conv_key,
                "thread_id": conv_key,
                "reply_context": reply_ctx,
                "error": "timeout",
                "original_text": "hello",
            })
        )
        assert ok is True
        assert svc._conv_route_cache[conv_key]["reply_context"] == reply_ctx
        assert svc._reply_context_cache[f"conv:{conv_key}"] == reply_ctx

        # Subsequent reply_failed with empty reply_context must NOT wipe existing reply_context
        asyncio.run(
            svc.enqueue_message({
                "type": "reply_failed",
                "channel": "feishu",
                "conv_key": conv_key,
                "thread_id": conv_key,
                "error": "timeout2",
                "original_text": "hello2",
            })
        )
        assert svc._conv_route_cache[conv_key]["reply_context"] == reply_ctx


# =============================================================================
# SEC-E02: 防死循环熔断（reply_failed -> 解释回复再次失败 -> 熔断停止）
# =============================================================================


class TestReplyFailedAntiLoopCircuitBreaker:
    def test_sec_e02_circuit_breaker_stops_infinite_loop_and_resets_on_recovery(self):
        svc = _make_svc()
        svc._lifecycle.deliver.return_value = {
            "status": "error",
            "error": "Feishu credentials expired",
            "text_delivered": False,
        }

        conv_key = "feishu:oc_loop"
        route = {
            "channel": "feishu",
            "conv_key": conv_key,
            "reply_context": {"chat_id": "oc_loop"},
        }

        # Failure #1: enqueues reply_failed (depth=1)
        asyncio.run(pa_delivery.deliver(svc, "原始回复", route))
        assert svc._message_queue.qsize() == 1
        first_alert = svc._message_queue.get_nowait()
        assert first_alert["reply_failed_depth"] == 1

        # Failure #2: original session tries to reply explaining the failure;
        # watcher delivers via _conv_route_cache (which doesn't carry depth),
        # so svc._reply_failed_depth catches it and CIRCUIT-BREAKS!
        asyncio.run(pa_delivery.deliver(svc, "抱歉，刚才发送失败了", route))
        assert svc._message_queue.qsize() == 0  # NO second reply_failed!

        # Failure #3: still circuit-broken
        asyncio.run(pa_delivery.deliver(svc, "再次尝试解释", route))
        assert svc._message_queue.qsize() == 0

        # A fresh user_message resets the circuit breaker
        asyncio.run(
            svc.enqueue_message({
                "type": "user_message",
                "msg_id": "om_new_1",
                "channel": "feishu",
                "conv_key": conv_key,
                "prompt": "再发一次",
                "reply_context": {"chat_id": "oc_loop"},
            })
        )
        _ = svc._message_queue.get_nowait()  # consume user_message
        asyncio.run(pa_delivery.deliver(svc, "新一轮回复", route))
        assert svc._message_queue.qsize() == 1  # allowed again after reset!
        _ = svc._message_queue.get_nowait()

        # A successful delivery ALSO resets the circuit breaker
        svc._lifecycle.deliver.return_value = {"status": "ok", "text_delivered": True}
        asyncio.run(pa_delivery.deliver(svc, "恢复正常", route))
        assert conv_key not in svc._reply_failed_depth

        svc._lifecycle.deliver.return_value = {"status": "error", "error": "transient"}
        asyncio.run(pa_delivery.deliver(svc, "之后偶发失败", route))
        assert svc._message_queue.qsize() == 1


# =============================================================================
# 全仓 enqueue_message 归属检查（PA chat / worker_done / schedule_notice）
# =============================================================================


class TestRepoWideEnqueueAttribution:
    def test_enqueue_worker_done_sets_thread_id(self):
        svc = _make_svc()
        asyncio.run(
            svc.enqueue_worker_done(
                conv_key="feishu:oc_w1",
                channel="feishu",
                result_summary="done",
            )
        )
        msg = svc._message_queue.get_nowait()
        assert msg["conv_key"] == "feishu:oc_w1"
        assert msg["thread_id"] == "feishu:oc_w1"
        assert pa_dispatcher.resolve_thread_id(msg) == "feishu:oc_w1"

    def test_pa_chat_endpoint_sets_cli_conv_key(self, monkeypatch):
        from frago.server.routes.pa import ChatRequest, pa_chat

        svc = _make_svc()
        # Pretend consumer task is alive
        fake_task = MagicMock()
        fake_task.done.return_value = False
        svc._queue_consumer_task = fake_task
        monkeypatch.setattr(PrimaryAgentService, "get_instance", classmethod(lambda cls: svc))

        res = asyncio.run(pa_chat(ChatRequest(prompt="hello", cli_session_id="sess_99")))
        assert res["status"] == "ok"
        msg = svc._message_queue.get_nowait()
        assert msg["conv_key"] == "cli:sess_99"
        assert msg["thread_id"] == "cli:sess_99"
