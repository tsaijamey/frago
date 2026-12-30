"""PM-RELEASE-20261219-SEND-ERROR-CONTRACT-1 后端契约与驱动回归单测。

覆盖 4 项后端放行条件：
1. /send 与 /interrupt-send 双入口将 TmuxSendError(busy / view_drifted / submit_unconfirmed)
   拆分为 HTTP 409 + 顶层结构化字段 {detail, block_reason, error_kind}，other 维持 HTTP 500；
2. send_to_session 内部直调（如 routes/decisions.py）保持 HTTPException 异常冒泡，不返回 JSONResponse；
3. claude / codex / opencode 三家驱动的 submit_unconfirmed 与 opencode 的 busy 均透传 error_kind；
4. sanitize_user_facing_error 清洗前台生成忙态与冷启动首句投喂未落地，零驱动英文名与 session UUID 泄漏。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from frago.agent_driver.drivers import claude as claude_driver
from frago.agent_driver.drivers import codex as codex_driver
from frago.agent_driver.drivers import opencode as opencode_driver
from frago.agent_driver.tmux_session import TmuxSendError
from frago.ontology import OntologyIntrospector
from frago.server.app import create_app
from frago.server.routes import workbench as workbench_routes
from frago.server.services import session_send
from frago.session import service as session_service_mod

TEST_SID = "9f542db0-564f-4614-895d-75b95d2cccc6"


def _make_client() -> TestClient:
    return TestClient(
        create_app(),
        base_url="http://127.0.0.1:8093",
        client=("127.0.0.1", 50000),
    )


def _patch_onto_service_raising(monkeypatch, exc: Exception) -> None:
    fake_svc = SimpleNamespace(
        enqueue_or_dispatch_next_task=MagicMock(side_effect=exc),
        interrupt_and_restart_send=MagicMock(side_effect=exc),
    )
    monkeypatch.setattr(
        session_service_mod, "get_default_session_service", lambda: fake_svc
    )


class TestSendAndInterruptSendErrorContract:
    @pytest.mark.parametrize(
        "endpoint",
        [
            f"/api/workbench/sessions/{TEST_SID}/send",
            f"/api/workbench/sessions/{TEST_SID}/interrupt-send",
        ],
    )
    @pytest.mark.parametrize(
        ("error_kind", "raw_msg", "expected_status", "expected_block_reason"),
        [
            (
                "busy",
                f"agy 会话终端正在执行前台生成，暂不可输入（session={TEST_SID}）",
                409,
                "running",
            ),
            (
                "view_drifted",
                f"agy 会话终端已切入代理分栏视图（Agent View），已拦截投喂（session={TEST_SID}）",
                409,
                "submit_view_drifted",
            ),
            (
                "submit_unconfirmed",
                f"agy 冷启动首句投喂未落地：已尝试 3 次回车，未检测到会话建立或生成进展，已清理输入框（session={TEST_SID}）",
                409,
                None,
            ),
        ],
    )
    def test_both_routes_return_409_with_structured_top_level_fields(
        self,
        monkeypatch,
        endpoint: str,
        error_kind: str,
        raw_msg: str,
        expected_status: int,
        expected_block_reason: str | None,
    ):
        err = TmuxSendError(TEST_SID, raw_msg, error_kind=error_kind)
        _patch_onto_service_raising(monkeypatch, err)

        client = _make_client()
        resp = client.post(endpoint, json={"text": "测试消息"})

        assert resp.status_code == expected_status
        body = resp.json()
        assert body["error_kind"] == error_kind
        assert body["block_reason"] == expected_block_reason
        assert isinstance(body["detail"], str) and body["detail"].strip()
        assert "agy" not in body["detail"].lower()
        assert TEST_SID not in body["detail"]
        assert "session=" not in body["detail"].lower()

    @pytest.mark.parametrize(
        "endpoint",
        [
            f"/api/workbench/sessions/{TEST_SID}/send",
            f"/api/workbench/sessions/{TEST_SID}/interrupt-send",
        ],
    )
    def test_other_error_kind_stays_500_with_sanitized_detail(
        self, monkeypatch, endpoint: str
    ):
        err = TmuxSendError(
            TEST_SID,
            f"agy 进程在投喂期间已意外退出（session={TEST_SID}）",
            error_kind="other",
        )
        _patch_onto_service_raising(monkeypatch, err)

        client = _make_client()
        resp = client.post(endpoint, json={"text": "测试消息"})

        assert resp.status_code == 500
        body = resp.json()
        assert body["detail"].startswith("没发出去：")
        assert "agy" not in body["detail"].lower()
        assert TEST_SID not in body["detail"]

    def test_direct_send_to_session_call_raises_http_exception_for_decisions_safety(
        self, monkeypatch
    ):
        """保护 routes/decisions.py 直接 await send_to_session(...) 不把 409 当成功。"""
        err = TmuxSendError(
            TEST_SID,
            f"agy 会话终端正在执行前台生成，暂不可输入（session={TEST_SID}）",
            error_kind="busy",
        )
        _patch_onto_service_raising(monkeypatch, err)

        with pytest.raises(HTTPException) as exc_info:
            asyncio.run(
                workbench_routes.send_to_session(
                    TEST_SID,
                    workbench_routes.SendRequest(text="继续推进", wait=False),
                )
            )
        exc = exc_info.value
        assert exc.status_code == 409
        assert getattr(exc, "payload", None) == {
            "detail": session_send.sanitize_user_facing_error(str(err)),
            "block_reason": "running",
            "error_kind": "busy",
            "reason_code": "terminal_busy",
        }


class TestNonAgyDriversErrorKindPropagation:
    def test_claude_submit_unconfirmed_sets_error_kind(self, monkeypatch):
        sess = MagicMock()
        sess.session_id = "claude-sid-1"
        sess.tmux_name = "frago-agent-claude-sid-1"
        sess.capture_pane.return_value = ">\n? for shortcuts\n"
        sess._poll_interval_s = 0.0
        sess._sleep = lambda _s: None

        monkeypatch.setattr(claude_driver, "_transcript_size", lambda _s: 1024)
        monkeypatch.setattr(claude_driver, "_SUBMIT_VERIFY_POLLS", 1)
        monkeypatch.setattr(claude_driver, "_ENTER_RETRIES", 0)

        with pytest.raises(TmuxSendError) as exc_info:
            claude_driver._submit(sess, "hello claude")
        assert exc_info.value.error_kind == "submit_unconfirmed"

    def test_codex_submit_unconfirmed_sets_error_kind(self, monkeypatch):
        sess = MagicMock()
        sess.session_id = "codex-sid-1"
        sess.tmux_name = "frago-agent-codex-sid-1"
        sess.capture_pane.return_value = "› \n"
        sess._poll_interval_s = 0.0
        sess._sleep = lambda _s: None

        monkeypatch.setattr(codex_driver, "_claim_once", lambda _s: None)
        monkeypatch.setattr(codex_driver, "_rollout_size", lambda _s: 2048)
        monkeypatch.setattr(codex_driver, "_SUBMIT_VERIFY_POLLS", 1)
        monkeypatch.setattr(codex_driver, "_ENTER_RETRIES", 0)

        with pytest.raises(TmuxSendError) as exc_info:
            codex_driver._submit(sess, "hello codex")
        assert exc_info.value.error_kind == "submit_unconfirmed"

    def test_opencode_busy_sets_error_kind(self):
        sess = MagicMock()
        sess.session_id = "ses_opencode_1"
        sess.tmux_name = "frago-agent-ses_opencode_1"
        sess.capture_pane.return_value = "⠋ Working…\nesc interrupt\n"

        with pytest.raises(TmuxSendError) as exc_info:
            opencode_driver._submit(sess, "hello opencode")
        assert exc_info.value.error_kind == "busy"
        sess.send_text.assert_not_called()

    def test_opencode_submit_unconfirmed_sets_error_kind(self, monkeypatch):
        sess = MagicMock()
        sess.session_id = "ses_opencode_2"
        sess.tmux_name = "frago-agent-ses_opencode_2"
        sess.capture_pane.return_value = "hello opencode\n"
        sess._sleep = lambda _s: None

        monkeypatch.setattr(opencode_driver, "is_terminal_busy", lambda _p: False)
        monkeypatch.setattr(opencode_driver, "_bound_session_id", lambda _s: "ses_opencode_2")
        monkeypatch.setattr(opencode_driver.opencode_store, "latest_turn", lambda _sid: object())
        monkeypatch.setattr(opencode_driver, "_prompt_stuck_in_box", lambda _s, _t: True)
        monkeypatch.setattr(opencode_driver, "_claim_once", lambda _s: None)
        monkeypatch.setattr(opencode_driver, "_clear_input", lambda _s: None)
        monkeypatch.setattr(opencode_driver, "_ENTER_RETRIES", 0)

        with pytest.raises(TmuxSendError) as exc_info:
            opencode_driver._submit(sess, "hello opencode")
        assert exc_info.value.error_kind == "submit_unconfirmed"


class TestSanitizeAndOntologyContract:
    @pytest.mark.parametrize(
        "raw",
        [
            f"agy 会话终端正在执行前台生成，暂不可输入（session={TEST_SID}）",
            f"agy 会话终端正在初始化或执行前台生成，暂不可输入（session={TEST_SID}）",
            f"opencode 会话终端正在执行前台生成，暂不可输入（session={TEST_SID}）",
            "agy 冷启动首句投喂未落地：已尝试 3 次回车，未检测到会话建立或生成进展，已清理输入框",
            "claude 消息投喂未落地：已尝试 3 次回车，会话记录仍未增长（baseline=1024），已清理输入框",
        ],
    )
    def test_sanitize_removes_driver_names_and_session_ids(self, raw: str):
        cleaned = session_send.sanitize_user_facing_error(raw)
        for forbidden in ("agy", "opencode", "claude", "codex", "session=", TEST_SID):
            assert forbidden not in cleaned.lower()

    def test_ontology_unchanged_and_valid(self):
        assert OntologyIntrospector().validate_schema_integrity() == []
