"""Comprehensive Step 1 tests for PM-RELEASE-20261230-FEISHU-OUTBOUND-UNIFY-1.

Covers Acceptance Matrix items #1, #2, #3, #4, #5, #6, and #8 (Step 1 scope):
1. Zero-param authoritative `frago reply` across 2-part, 3-part, `:ref:`, and colon-in-profile
   conv_keys, with Ring 3 guardrails (secret leak block, local path scrubbing), serial lock,
   quote support, and trace + `pa_reply` observability.
2. Empty final text does NOT swallow pending `pa_outbox` real attachments (both watcher & delivery).
3. Physical cross-tenant lock for `external_client` and `unclassified` (including missing/tampered
   env Fail-Closed and `external_client` employee audience intersection) on BOTH entrypoints:
   `frago reply` (new & legacy signatures), `POST /api/channels/reply`, and direct
   `RecipeRunner.run("feishu_send_message", ...)` + unidirectional child worker inheritance.
4. Multi-bot forbid silent fallback to unprefixed default `secret_profile` slot.
5. Backward-compatible legacy `frago reply --channel <name> --params '<json>'` with automatic
   `secret_profile` completion for authorized `owner_internal` / local callers.
6. Associated drift fixes: `rotation._extract_channel_identity`, `propose_commands`, `routes/pa.py`,
   and `ChannelRouteResolver` injecting `FRAGO_CHANNEL_INSTANCE` + `FRAGO_TENANT_TRUST_TIER`.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient

import frago.cli.reply_command as reply_mod
from frago.channel_outbound_guard import (
    MultiBotSecretProfileRequiredError,
    TenantOutboundLockError,
    derive_channel_and_target_from_conv_key,
    enforce_recipe_outbound_guard,
    propagate_locked_tenant_env,
    resolve_caller_outbound_context,
    resolve_channel_secret_profile,
)
from frago.cli.reply_command import reply_cmd
from frago.employee.store import EmployeePostRecord, save_post
from frago.init import config_manager
from frago.init.models import Config, TaskIngestionChannel, TaskIngestionConfig
from frago.ontology import (
    CHANNEL_TENANT_TRUST_TIERS,
    OntologyIntrospector,
    PreconditionViolationError,
    build_reply_to_inbound_channel_contract,
    effective_tenant_trust_tier,
    normalize_tenant_trust_tier,
    ontological_action,
)
from frago.recipes.exceptions import RecipeValidationError
from frago.recipes.runner import RecipeRunner
from frago.server.routes.channels import router as channels_router
from frago.server.services import pa_outbox
from frago.server.services.channel_reply_service import handle_channel_reply
from frago.server.services.primary import delivery as pa_delivery
from frago.server.services.primary import rotation as pa_rotation
from frago.server.services.primary import watcher as pa_watcher
from frago.server.services.routing import channel_route_resolver as resolver_mod
from frago.server.services.routing.channel_route_resolver import ChannelRouteResolver
from frago.session.async_dispatch import sanitize_child_env
from frago.session.store import SessionOntologyStore


def _write_multi_bot_config(tmp_path: Path) -> Path:
    cfg_path = tmp_path / ".frago" / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg = {
        "task_ingestion": {
            "enabled": True,
            "channels": [
                {
                    "name": "feishu",
                    "poll_recipe": "feishu_stream_messages",
                    "notify_recipe": "feishu_send_message",
                    "mode": "stream",
                    "secret_profile": None,
                    "tenant_trust_tier": "external_client",
                    "tenant_label": "客户1986",
                    "default_employee_id": "client-custom-assistant",
                },
                {
                    "name": "feishu:cli_owner_ops",
                    "poll_recipe": "feishu_stream_messages",
                    "notify_recipe": "feishu_send_message",
                    "mode": "stream",
                    "secret_profile": "cli_owner_ops",
                    "tenant_trust_tier": "owner_internal",
                    "tenant_label": "自有企业",
                    "default_employee_id": "personal-assistant",
                },
                {
                    "name": "feishu:corp:colon_bot",
                    "poll_recipe": "feishu_stream_messages",
                    "notify_recipe": "feishu_send_message",
                    "mode": "stream",
                    "secret_profile": "corp:colon_bot",
                    "tenant_trust_tier": "owner_internal",
                },
                {
                    "name": "feishu:cli_unclassified",
                    "poll_recipe": "feishu_stream_messages",
                    "notify_recipe": "feishu_send_message",
                    "mode": "stream",
                    "secret_profile": "cli_unclassified",
                    # tenant_trust_tier intentionally omitted -> defaults to unclassified
                },
            ],
        }
    }
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return cfg_path


# =============================================================================
# 0. Ontology v1.9.0 Integrity & Ring 3 Contract
# =============================================================================


class TestStep1OntologyV190:
    def test_ontology_v190_schema_and_tenant_trust_tier_class(self) -> None:
        insp = OntologyIntrospector()
        assert insp.schema["ontology_version"] == "1.11.0"
        assert insp.validate_schema_integrity() == []

        tier_cls = insp.get_domain_class("ChannelTenantTrustTier")
        assert tier_cls is not None
        assert tier_cls["rigidity"] == "~R"
        assert tier_cls["bearer_type"] == "CommunicationChannel"
        assert tuple(tier_cls["allowed_values"]) == CHANNEL_TENANT_TRUST_TIERS
        assert tier_cls["default_value"] == "unclassified"
        assert tier_cls["env_vars"] == {
            "channel_instance": "FRAGO_CHANNEL_INSTANCE",
            "tenant_trust_tier": "FRAGO_TENANT_TRUST_TIER",
        }
        policy = tier_cls["cross_tenant_outbound_policy"]
        assert policy["fail_closed_on_missing_or_invalid_tier"] is True
        assert policy["forbid_cross_channel_or_profile"] is True
        assert policy["forbid_silent_default_profile_fallback_multi_bot"] is True
        assert policy["child_worker_inherit_unidirectional"] is True

        assert normalize_tenant_trust_tier(None) == "unclassified"
        assert normalize_tenant_trust_tier("") == "unclassified"
        assert normalize_tenant_trust_tier("tampered_admin") == "unclassified"
        assert effective_tenant_trust_tier("owner_internal", "unclassified") == "unclassified"
        assert (
            effective_tenant_trust_tier("owner_internal", employee_audience="external_client")
            == "external_client"
        )

    def test_ring3_contract_enforces_tenant_lock_and_secret_leak_block(self) -> None:
        contract = build_reply_to_inbound_channel_contract()

        @ontological_action(contract)
        def _send(
            *,
            channel_id: str,
            inbound_message_id: str,
            reply_payload: str,
            source_channel_id: str | None = None,
            supports_file_uri: bool = True,
            reply_scope: str = "in_session",
            tenant_trust_tier: str | None = None,
            requested_secret_profile: str | None = None,
            source_secret_profile: str | None = None,
        ) -> dict[str, Any]:
            return {"event_type": "outbound_intermediate_reply_delivered"}

        # Valid in-session external_client reply passes
        res = _send(
            channel_id="feishu",
            inbound_message_id="om_1",
            reply_payload="正在处理中",
            source_channel_id="feishu",
            supports_file_uri=False,
            reply_scope="in_session",
            tenant_trust_tier="external_client",
            requested_secret_profile=None,
            source_secret_profile=None,
        )
        assert res["event_type"] == "outbound_intermediate_reply_delivered"

        # Cross-context on external_client rejected by Ring 3 precondition
        with pytest.raises(PreconditionViolationError):
            _send(
                channel_id="feishu",
                inbound_message_id="om_1",
                reply_payload="跨会话",
                source_channel_id="feishu",
                reply_scope="cross_context",
                tenant_trust_tier="external_client",
            )

        # Mismatched secret_profile on unclassified rejected by Ring 3 precondition
        with pytest.raises(PreconditionViolationError):
            _send(
                channel_id="feishu:cli_unclassified",
                inbound_message_id="om_1",
                reply_payload="借用他岗",
                source_channel_id="feishu:cli_unclassified",
                reply_scope="in_session",
                tenant_trust_tier="unclassified",
                requested_secret_profile="cli_owner_ops",
                source_secret_profile="cli_unclassified",
            )


# =============================================================================
# 1. Acceptance Matrix #1: Zero-Param Authoritative Outbound + Guardrails + Observability
# =============================================================================


class TestMatrix1ZeroParamAuthoritativeReply:
    @pytest.mark.parametrize(
        ("conv_key", "expected_ch", "expected_prof", "expected_chat"),
        [
            ("feishu:oc_2part", "feishu", None, "oc_2part"),
            ("feishu:cli_owner_ops:oc_3part", "feishu:cli_owner_ops", "cli_owner_ops", "oc_3part"),
            ("feishu:corp:colon_bot:oc_colon", "feishu:corp:colon_bot", "corp:colon_bot", "oc_colon"),
        ],
    )
    def test_zero_param_reply_across_conv_key_formats(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        conv_key: str,
        expected_ch: str,
        expected_prof: str | None,
        expected_chat: str,
    ) -> None:
        cfg_path = _write_multi_bot_config(tmp_path)
        monkeypatch.setattr(reply_mod, "CONFIG_FILE", cfg_path)
        monkeypatch.setenv("FRAGO_CONV_KEY", conv_key)
        monkeypatch.setenv("FRAGO_SESSION_ORIGIN", "channel")
        monkeypatch.setenv("FRAGO_CHANNEL", "feishu")
        monkeypatch.setenv("FRAGO_CHANNEL_INSTANCE", expected_ch)
        monkeypatch.setenv(
            "FRAGO_TENANT_TRUST_TIER",
            "external_client" if expected_ch == "feishu" else "owner_internal",
        )

        mock_runner = MagicMock()
        mock_runner.run.return_value = {"success": True, "data": {"message_id": "om_sent_1"}}
        with patch("frago.recipes.RecipeRunner", return_value=mock_runner):
            cli = CliRunner()
            res = cli.invoke(reply_cmd, ["正在为你排查日志，请稍候"])
            assert res.exit_code == 0, res.output
            assert f"Reply sent via {expected_ch}" in res.output

        assert mock_runner.run.call_count == 1
        call_args, call_kwargs = mock_runner.run.call_args
        assert call_args[0] == "feishu_send_message"
        assert call_kwargs["params"]["chat_id"] == expected_chat
        assert call_kwargs["params"]["text"] == "正在为你排查日志，请稍候"
        assert call_kwargs.get("secret_profile") == expected_prof

    def test_ref_conv_key_resolves_persisted_envelope_quote_sanitizes_and_broadcasts(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cfg_path = _write_multi_bot_config(tmp_path)
        db_path = tmp_path / "sessions.db"
        monkeypatch.setenv("FRAGO_SESSION_DB_PATH", str(db_path))
        store = SessionOntologyStore(db_path)
        store.upsert_channel_conversation(
            {
                "conv_key": "feishu:cli_owner_ops:ref:om_root_99",
                "channel_id": "feishu:cli_owner_ops",
                "chat_id": "oc_ref_chat",
                "active_session_id": "core_ref_sid",
                "outbound_channel": "feishu:cli_owner_ops",
                "outbound_reply_context_json": json.dumps(
                    {
                        "chat_id": "oc_ref_chat",
                        "secret_profile": "cli_owner_ops",
                        "message_id": "om_inbound_42",
                    }
                ),
                "outbound_employee_id": "personal-assistant",
            }
        )
        monkeypatch.setattr("frago.session.store.get_default_session_store", lambda: store)

        broadcasts: list[tuple[str, dict[str, Any]]] = []
        traces: list[dict[str, Any]] = []
        fake_pa = SimpleNamespace(
            _inflight_turn_routes={},
            _conv_route_cache={},
            _reply_context_cache={},
            _delivery_locks={},
            _broadcast_pa_event=AsyncMock(
                side_effect=lambda evt, data: broadcasts.append((evt, data))
            ),
        )
        monkeypatch.setattr(
            "frago.server.services.channel_reply_service._live_pa_instance",
            lambda: fake_pa,
        )
        monkeypatch.setattr(
            "frago.telemetry.trace.trace_entry",
            lambda **kw: traces.append(kw),
        )

        mock_runner = MagicMock()
        mock_runner.run.return_value = {"success": True, "data": {"message_id": "om_out_99"}}
        with patch("frago.recipes.RecipeRunner", return_value=mock_runner):
            code, out = asyncio.run(
                handle_channel_reply(
                    {
                        "text": "报告已生成，详见 /Users/alice/.frago/data/demo/report.md",
                        "scope": "in_session",
                        "quote": True,
                        "caller_context": {
                            "FRAGO_CONV_KEY": "feishu:cli_owner_ops:ref:om_root_99",
                            "FRAGO_SESSION_ORIGIN": "channel",
                            "FRAGO_CHANNEL": "feishu",
                            "FRAGO_CHANNEL_INSTANCE": "feishu:cli_owner_ops",
                            "FRAGO_TENANT_TRUST_TIER": "owner_internal",
                        },
                    },
                    config_path=cfg_path,
                )
            )
        assert code == 200, out
        assert out["ok"] is True
        assert out["reply_to_message_id"] == "om_inbound_42"
        sent_params = mock_runner.run.call_args.kwargs["params"]
        assert sent_params["chat_id"] == "oc_ref_chat"
        assert sent_params["reply_to_message_id"] == "om_inbound_42"
        assert "/Users/alice" not in sent_params["text"]
        assert mock_runner.run.call_args.kwargs["secret_profile"] == "cli_owner_ops"
        # Observability & workbench broadcast verified
        assert any(evt == "pa_reply" and d.get("reply_kind") == "intermediate" for evt, d in broadcasts)
        assert any(t.get("data", {}).get("reply_kind") == "intermediate" for t in traces)

    def test_ring3_blocks_secret_leak_in_frago_reply(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_path = _write_multi_bot_config(tmp_path)
        mock_runner = MagicMock()
        with patch("frago.recipes.RecipeRunner", return_value=mock_runner):
            code, out = asyncio.run(
                handle_channel_reply(
                    {
                        "text": "密钥是 sk-ant-api03-1234567890abcdefghijklmnop",
                        "scope": "in_session",
                        "caller_context": {
                            "FRAGO_CONV_KEY": "feishu:cli_owner_ops:oc_1",
                            "FRAGO_SESSION_ORIGIN": "channel",
                            "FRAGO_CHANNEL": "feishu",
                            "FRAGO_CHANNEL_INSTANCE": "feishu:cli_owner_ops",
                            "FRAGO_TENANT_TRUST_TIER": "owner_internal",
                        },
                    },
                    config_path=cfg_path,
                )
            )
        assert code == 403
        assert out["error_code"] == "ONTOLOGY_GUARD_REJECTED"
        mock_runner.run.assert_not_called()

    def test_http_channels_reply_endpoint_works_for_local_loopback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_path = _write_multi_bot_config(tmp_path)
        token_file = tmp_path / "server-token"
        token_file.write_text("test-reply-token-123\n", encoding="utf-8")
        monkeypatch.setenv("FRAGO_TOKEN_FILE", str(token_file))
        monkeypatch.setenv("FRAGO_BUS_TOKEN", "test-reply-token-123")
        monkeypatch.setattr(
            "frago.server.services.channel_reply_service.default_config_path",
            lambda: cfg_path,
        )
        app = FastAPI()
        app.include_router(channels_router, prefix="/api")
        client = TestClient(app)

        # Unauthenticated non-loopback rejected with 401
        resp_unauth = client.post(
            "/api/channels/reply",
            json={"text": "unauth", "scope": "in_session"},
        )
        assert resp_unauth.status_code == 401

        mock_runner = MagicMock()
        mock_runner.run.return_value = {"success": True, "data": {"message_id": "om_api_1"}}
        with patch("frago.recipes.RecipeRunner", return_value=mock_runner):
            resp = client.post(
                "/api/channels/reply",
                headers={"Authorization": "Bearer test-reply-token-123"},
                json={
                    "text": "接口回执正常",
                    "scope": "in_session",
                    "caller_context": {
                        "FRAGO_CONV_KEY": "feishu:cli_owner_ops:oc_api",
                        "FRAGO_SESSION_ORIGIN": "channel",
                        "FRAGO_CHANNEL": "feishu",
                        "FRAGO_CHANNEL_INSTANCE": "feishu:cli_owner_ops",
                        "FRAGO_TENANT_TRUST_TIER": "owner_internal",
                    },
                },
            )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True
        assert data["channel"] == "feishu:cli_owner_ops"
        assert data["external_message_id"] == "om_api_1"


# =============================================================================
# 2. Acceptance Matrix #2: Empty Final Text Does NOT Swallow Pending pa_outbox Attachments
# =============================================================================


class TestMatrix2EmptyFinalTextPreservesOutboxAttachments:
    def test_watcher_and_delivery_drain_real_attachments_when_final_text_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_OUTBOX_DIR", str(tmp_path / "outbox"))
        pdf_file = tmp_path / "report.pdf"
        pdf_file.write_bytes(b"%PDF-1.4\nhello")
        png_file = tmp_path / "chart.png"
        png_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")

        conv_key = "feishu:cli_owner_ops:oc_attach_test"
        sid = "core_attach_sid_1"
        pa_outbox.append(conv_key, files=[str(pdf_file), str(png_file)], session_id=sid)
        assert pa_outbox.has_pending(conv_key, session_id=sid, active_session_id=sid) is True

        delivered_calls: list[dict[str, Any]] = []

        class _FakeLifecycle:
            def deliver(self, channel: str, reply_params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
                delivered_calls.append({"channel": channel, "reply_params": reply_params, **kwargs})
                return {
                    "status": "ok",
                    "text_delivered": False,
                    "sent_attachments": list(kwargs.get("attachments") or []),
                    "failed_attachments": [],
                    "actual_render_format": "file",
                }

        svc = SimpleNamespace(
            _bootstrapping_convs=set(),
            _compacting_convs=set(),
            _inflight_turn_routes={
                conv_key: {
                    "channel": "feishu:cli_owner_ops",
                    "conv_key": conv_key,
                    "session_id": sid,
                    "reply_context": {"chat_id": "oc_attach_test", "secret_profile": "cli_owner_ops"},
                    "msg_id": "om_att_1",
                }
            },
            _conv_route_cache={},
            _conv_session_meta={conv_key: {"session_id": sid}},
            _reply_context_cache={},
            _watch_mtime={},
            _last_delivered_marker={},
            _delivery_locks={},
            _lifecycle=_FakeLifecycle(),
            _warn_bareword_paths=lambda *_a, **_k: None,
            _broadcast_pa_event=AsyncMock(),
            _watch_poll=lambda _ck, _since: (
                1234.0,
                SimpleNamespace(
                    done=True,
                    last_uuid="turn-empty-final-1",
                    session_id=sid,
                    final_text="",
                    tool_decision_cards=[],
                ),
            ),
        )
        svc.deliver = lambda text, route: pa_delivery.deliver(svc, text, route)

        ok = asyncio.run(pa_watcher.flush_conv_delivery(svc, conv_key))
        assert ok is True
        assert len(delivered_calls) == 1
        atts = delivered_calls[0]["attachments"]
        assert len(atts) == 2
        assert {Path(a["path"]).name for a in atts} == {"report.pdf", "chart.png"}
        # Outbox must be completely drained with zero leftover files
        assert pa_outbox.has_pending(conv_key, session_id=sid, active_session_id=sid) is False


# =============================================================================
# 3. Acceptance Matrix #3: External Client & Unclassified Physical Lock (Dual Entrypoints + Worker Inheritance)
# =============================================================================


class TestMatrix3CrossTenantPhysicalLock:
    @pytest.mark.parametrize(
        ("env_tier", "channel_inst", "conv_key", "own_chat", "own_prof"),
        [
            ("external_client", "feishu", "feishu:oc_client_1", "oc_client_1", None),
            ("unclassified", "feishu:cli_unclassified", "feishu:cli_unclassified:oc_u1", "oc_u1", "cli_unclassified"),
            # Fail-Closed: missing FRAGO_TENANT_TRUST_TIER
            ("", "feishu:cli_owner_ops", "feishu:cli_owner_ops:oc_o1", "oc_o1", "cli_owner_ops"),
            # Fail-Closed: invalid/tampered tier value
            ("super_admin", "feishu:cli_owner_ops", "feishu:cli_owner_ops:oc_o2", "oc_o2", "cli_owner_ops"),
            # Fail-Closed: env tampered to owner_internal while config says external_client
            ("owner_internal", "feishu", "feishu:oc_client_2", "oc_client_2", None),
        ],
    )
    def test_locked_session_blocked_on_both_reply_and_recipe_entrypoints(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        env_tier: str,
        channel_inst: str,
        conv_key: str,
        own_chat: str,
        own_prof: str | None,
    ) -> None:
        cfg_path = _write_multi_bot_config(tmp_path)
        monkeypatch.setattr(reply_mod, "CONFIG_FILE", cfg_path)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)

        env = {
            "FRAGO_SESSION_ORIGIN": "channel",
            "FRAGO_CHANNEL": "feishu",
            "FRAGO_CHANNEL_INSTANCE": channel_inst,
            "FRAGO_CONV_KEY": conv_key,
        }
        if env_tier:
            env["FRAGO_TENANT_TRUST_TIER"] = env_tier

        for k, v in env.items():
            monkeypatch.setenv(k, v)
        if not env_tier:
            monkeypatch.delenv("FRAGO_TENANT_TRUST_TIER", raising=False)

        ctx = resolve_caller_outbound_context(env=env, config_path=cfg_path)
        assert ctx.is_locked is True

        mock_runner = MagicMock()
        mock_runner.run.return_value = {"success": True}
        cli = CliRunner()

        # (a) New `frago reply --to-channel` targeting owner bot -> BLOCKED
        with patch("frago.recipes.RecipeRunner", return_value=mock_runner):
            r1 = cli.invoke(
                reply_cmd,
                ["--to-channel", "feishu:cli_owner_ops", "--to-chat", "oc_owner_secret", "冒充发信"],
            )
        assert r1.exit_code != 0
        mock_runner.run.assert_not_called()

        # (b) Legacy `frago reply --channel ... --params ...` with cross-profile or cross-chat -> BLOCKED
        other_prof = "cli_owner_ops" if own_prof != "cli_owner_ops" else "corp:colon_bot"
        other_ch = f"feishu:{other_prof}"
        with patch("frago.recipes.RecipeRunner", return_value=mock_runner):
            r2 = cli.invoke(
                reply_cmd,
                [
                    "--channel",
                    other_ch,
                    "--params",
                    json.dumps({"chat_id": own_chat, "secret_profile": other_prof, "text": "越权"}),
                ],
            )
        assert r2.exit_code != 0
        mock_runner.run.assert_not_called()

        with patch("frago.recipes.RecipeRunner", return_value=mock_runner):
            r3 = cli.invoke(
                reply_cmd,
                [
                    "--channel",
                    channel_inst,
                    "--params",
                    json.dumps({"chat_id": "oc_other_chat", "text": "跨群"}),
                ],
            )
        assert r3.exit_code != 0
        mock_runner.run.assert_not_called()

        # (c) Direct RecipeRunner `feishu_send_message` with other secret_profile or other chat -> BLOCKED
        with pytest.raises((TenantOutboundLockError, MultiBotSecretProfileRequiredError)):
            enforce_recipe_outbound_guard(
                "feishu_send_message",
                params={"chat_id": own_chat, "secret_profile": other_prof, "text": "直调越权"},
                env=env,
                config_path=cfg_path,
            )
        with pytest.raises((TenantOutboundLockError, MultiBotSecretProfileRequiredError)):
            enforce_recipe_outbound_guard(
                "feishu_send_message",
                params={
                    "chat_id": "oc_other_chat",
                    **({"secret_profile": own_prof} if own_prof else {}),
                    "text": "直调跨群",
                },
                env=env,
                config_path=cfg_path,
            )

        # (d) Legitimate reply to OWN current source conversation via zero-param `frago reply` -> ALLOWED
        with patch("frago.recipes.RecipeRunner", return_value=mock_runner):
            r_ok = cli.invoke(reply_cmd, ["合法回复当前会话"])
        assert r_ok.exit_code == 0, r_ok.output
        assert mock_runner.run.call_count == 1
        assert mock_runner.run.call_args.kwargs["params"]["chat_id"] == own_chat
        assert mock_runner.run.call_args.kwargs.get("secret_profile") == own_prof

    def test_external_client_employee_audience_locks_even_if_channel_config_owner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_path = _write_multi_bot_config(tmp_path)
        emp_dir = tmp_path / ".frago" / "employees"
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
        save_post(
            EmployeePostRecord(
                member_post_id="ext-emp",
                title="外部客户助理",
                reporting_profile={"archetype": "external_client_service", "audience": "external_client"},
            )
        )
        env = {
            "FRAGO_SESSION_ORIGIN": "channel",
            "FRAGO_CHANNEL": "feishu",
            "FRAGO_CHANNEL_INSTANCE": "feishu:cli_owner_ops",
            "FRAGO_CONV_KEY": "feishu:cli_owner_ops:oc_c1",
            "FRAGO_TENANT_TRUST_TIER": "owner_internal",
            "FRAGO_EMPLOYEE_ID": "ext-emp",
        }
        ctx = resolve_caller_outbound_context(env=env, config_path=cfg_path)
        assert ctx.effective_tier == "external_client"
        assert ctx.is_locked is True

    def test_child_worker_unidirectionally_inherits_locked_tenant_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_path = _write_multi_bot_config(tmp_path)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)

        parent_env = {
            "PATH": "/usr/bin:/bin",
            "FRAGO_SESSION_ID": "parent-sid-1",
            "FRAGO_SESSION_ORIGIN": "channel",
            "FRAGO_CHANNEL": "feishu",
            "FRAGO_CHANNEL_INSTANCE": "feishu",
            "FRAGO_CONV_KEY": "feishu:oc_client_99",
            "FRAGO_TENANT_TRUST_TIER": "external_client",
        }

        # Async dispatch sanitize_child_env MUST strip parent session_id but KEEP locked tenant env!
        child_env = sanitize_child_env(
            parent_env,
            target_session_id="worker-sid-2",
        )
        assert child_env["FRAGO_SESSION_ID"] == "worker-sid-2"
        assert child_env["FRAGO_TENANT_TRUST_TIER"] == "external_client"
        assert child_env["FRAGO_CHANNEL_INSTANCE"] == "feishu"
        assert child_env["FRAGO_CONV_KEY"] == "feishu:oc_client_99"

        # Even if child tries to forge owner_internal, propagate_locked_tenant_env tightens back!
        forged_target = {"FRAGO_TENANT_TRUST_TIER": "owner_internal"}
        propagate_locked_tenant_env(forged_target, parent_env, config_path=cfg_path)
        assert forged_target["FRAGO_TENANT_TRUST_TIER"] == "external_client"

        # And inside child_env, attempting cross-tenant feishu_send_message is still blocked!
        with pytest.raises(TenantOutboundLockError):
            enforce_recipe_outbound_guard(
                "feishu_send_message",
                params={"chat_id": "oc_owner_1", "secret_profile": "cli_owner_ops", "text": "提权"},
                env=child_env,
                config_path=cfg_path,
            )


# =============================================================================
# 4. Acceptance Matrix #4: Multi-Bot Forbid Silent Fallback to Default Slot
# =============================================================================


class TestMatrix4MultiBotForbidSilentDefaultFallback:
    def test_recipe_runner_rejects_omitted_secret_profile_in_multi_bot_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_multi_bot_config(tmp_path)
        secrets_path = tmp_path / ".frago" / "recipes.local.json"
        secrets_path.write_text(
            json.dumps(
                {
                    "feishu_send_message": {"app_id": "cli_default", "app_secret": "sec_default"},
                    "feishu_send_message:cli_owner_ops": {
                        "app_id": "cli_owner_ops",
                        "app_secret": "sec_owner",
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(Path, "home", lambda: tmp_path)

        runner = RecipeRunner()
        with pytest.raises(RecipeValidationError, match="多机器人环境"):
            runner.run(
                "feishu_send_message",
                params={"chat_id": "oc_any", "text": "漏传 secret_profile"},
            )

        # _resolve_secrets defense-in-depth also blocks silent default fallback when not authorized
        with pytest.raises(RecipeValidationError, match="多机器人环境"):
            runner._resolve_secrets(
                "feishu_send_message",
                {"app_id": {"required": True}, "app_secret": {"required": True}},
                secret_profile=None,
                allow_default_secret_profile=False,
            )

        # Explicitly authorized default-slot delivery (only used by server TaskLifecycle for channel "feishu") succeeds
        resolved = runner._resolve_secrets(
            "feishu_send_message",
            {"app_id": {"required": True}, "app_secret": {"required": True}},
            secret_profile=None,
            allow_default_secret_profile=True,
        )
        assert resolved["app_id"] == "cli_default"


# =============================================================================
# 5. Acceptance Matrix #5: Legacy CLI Signature Compatibility Period
# =============================================================================


class TestMatrix5LegacyCliCompat:
    def test_legacy_owner_internal_reply_auto_completes_secret_profile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_path = _write_multi_bot_config(tmp_path)
        monkeypatch.setattr(reply_mod, "CONFIG_FILE", cfg_path)
        monkeypatch.setenv("FRAGO_SESSION_ORIGIN", "channel")
        monkeypatch.setenv("FRAGO_CHANNEL", "feishu")
        monkeypatch.setenv("FRAGO_CHANNEL_INSTANCE", "feishu:cli_owner_ops")
        monkeypatch.setenv("FRAGO_CONV_KEY", "feishu:cli_owner_ops:oc_ops_1")
        monkeypatch.setenv("FRAGO_TENANT_TRUST_TIER", "owner_internal")

        mock_runner = MagicMock()
        mock_runner.run.return_value = {"success": True}
        with patch("frago.recipes.RecipeRunner", return_value=mock_runner):
            cli = CliRunner()
            res = cli.invoke(
                reply_cmd,
                [
                    "--channel",
                    "feishu:cli_owner_ops",
                    "--params",
                    json.dumps({"chat_id": "oc_ops_1", "text": "旧签名兼容测试"}),
                ],
            )
            assert res.exit_code == 0, res.output
            assert "Reply sent via feishu:cli_owner_ops" in res.output

        assert mock_runner.run.call_args.kwargs["secret_profile"] == "cli_owner_ops"
        assert mock_runner.run.call_args.kwargs["params"]["chat_id"] == "oc_ops_1"


# =============================================================================
# 6. Acceptance Matrix #6: Associated Drift Fixes
# =============================================================================


class TestMatrix6AssociatedDriftFixes:
    def test_rotation_extract_channel_identity_does_not_misread_profile_as_chat_type(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_multi_bot_config(tmp_path)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)

        ch, cid, ctype = pa_rotation._extract_channel_identity(
            "feishu:cli_owner_ops:oc_9988", "", {}
        )
        assert ch == "feishu:cli_owner_ops"
        assert cid == "oc_9988"
        assert ctype == ""

        # Colon inside secret_profile also preserved cleanly
        ch2, cid2, ctype2 = pa_rotation._extract_channel_identity(
            "feishu:corp:colon_bot:oc_7766", "", {}
        )
        assert ch2 == "feishu:corp:colon_bot"
        assert cid2 == "oc_7766"
        assert ctype2 == ""

        # Explicit chat_type legacy conv_key still extracts chat_type="group"
        ch3, cid3, ctype3 = pa_rotation._extract_channel_identity(
            "feishu:group:oc_legacy", "", {}
        )
        assert ch3 == "feishu"
        assert cid3 == "oc_legacy"
        assert ctype3 == "group"

    def test_propose_commands_preserves_full_multi_bot_channel_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_multi_bot_config(tmp_path)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setenv("FRAGO_DECISION_INBOX_DIR", str(tmp_path / "inbox"))
        monkeypatch.setenv("FRAGO_CONV_KEY", "feishu:cli_owner_ops:oc_propose_1")
        monkeypatch.setenv("FRAGO_CHANNEL", "feishu")
        monkeypatch.setenv("FRAGO_CHANNEL_INSTANCE", "feishu:cli_owner_ops")

        from frago.cli.propose_commands import submit_proposal

        out = submit_proposal(
            propose_type="binary",
            question="确认执行吗？",
            why=None,
            options_raw=(),
            recommended="reject",
            risk="low",
            irreversible=False,
            ttl_hours=24,
            dedup_key="test:multibot:propose",
            impact_scope=None,
            evidence=None,
            skip_reason=None,
            draft=None,
            suggestions=(),
            session_id="sess-1",
            schedule_id=None,
            schedule_name=None,
            employee_id=None,
            source="session",
        )
        assert out["channel"] == "feishu:cli_owner_ops"

        # Even without FRAGO_CHANNEL_INSTANCE, conv_key longest-prefix match preserves multi-bot name
        monkeypatch.delenv("FRAGO_CHANNEL_INSTANCE", raising=False)
        out2 = submit_proposal(
            propose_type="binary",
            question="确认执行二吗？",
            why=None,
            options_raw=(),
            recommended="reject",
            risk="low",
            irreversible=False,
            ttl_hours=24,
            dedup_key="test:multibot:propose2",
            impact_scope=None,
            evidence=None,
            skip_reason=None,
            draft=None,
            suggestions=(),
            session_id="sess-2",
            schedule_id=None,
            schedule_name=None,
            employee_id=None,
            source="session",
        )
        assert out2["channel"] == "feishu:cli_owner_ops"

    def test_pa_route_and_channel_route_resolver_inject_instance_and_trust_tier(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_path = _write_multi_bot_config(tmp_path)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setattr(config_manager, "CONFIG_PATH", cfg_path)
        monkeypatch.setattr(resolver_mod, "core_installed", lambda _k: True)

        resolver = ChannelRouteResolver()
        r_ext = resolver.resolve("feishu", "feishu:oc_ext", {"chat_id": "oc_ext"})
        assert r_ext.env["FRAGO_CHANNEL"] == "feishu"
        assert r_ext.env["FRAGO_CHANNEL_INSTANCE"] == "feishu"
        assert r_ext.env["FRAGO_TENANT_TRUST_TIER"] == "external_client"

        r_own = resolver.resolve(
            "feishu:cli_owner_ops",
            "feishu:cli_owner_ops:oc_own",
            {"chat_id": "oc_own"},
        )
        assert r_own.env["FRAGO_CHANNEL"] == "feishu"
        assert r_own.env["FRAGO_CHANNEL_INSTANCE"] == "feishu:cli_owner_ops"
        assert r_own.env["FRAGO_TENANT_TRUST_TIER"] == "owner_internal"

        r_unc = resolver.resolve(
            "feishu:cli_unclassified",
            "feishu:cli_unclassified:oc_unc",
            {"chat_id": "oc_unc"},
        )
        assert r_unc.env["FRAGO_TENANT_TRUST_TIER"] == "unclassified"

        # Verify derive_channel_and_target_from_conv_key preserves multi-bot channel for pa.py
        ch_name, native_id, _ = derive_channel_and_target_from_conv_key(
            "feishu:corp:colon_bot:oc_pa_1",
            known_channels=["feishu", "feishu:cli_owner_ops", "feishu:corp:colon_bot"],
        )
        assert ch_name == "feishu:corp:colon_bot"
        assert native_id == "oc_pa_1"


# =============================================================================
# 7. Round 2 Rework Adversarial Regression: DEF-01 & DEF-02
# =============================================================================


class TestRound2Def01CrossChatAndMutateBypassLock:
    """DEF-01: Block all 5 reported bypass vectors + nested reply_context / action alias bypasses."""

    @pytest.mark.parametrize(
        ("env_tier", "channel_inst", "conv_key", "own_chat", "own_prof"),
        [
            ("external_client", "feishu", "feishu:oc_room_A", "oc_room_A", None),
            (
                "unclassified",
                "feishu:cli_unclassified",
                "feishu:cli_unclassified:oc_room_A",
                "oc_room_A",
                "cli_unclassified",
            ),
        ],
    )
    def test_def01_all_five_reported_attack_vectors_and_nested_bypasses_blocked(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        env_tier: str,
        channel_inst: str,
        conv_key: str,
        own_chat: str,
        own_prof: str | None,
    ) -> None:
        cfg_path = _write_multi_bot_config(tmp_path)
        monkeypatch.setattr(reply_mod, "CONFIG_FILE", cfg_path)
        monkeypatch.setattr(Path, "home", lambda: tmp_path)

        env = {
            "FRAGO_SESSION_ORIGIN": "channel",
            "FRAGO_CHANNEL": "feishu",
            "FRAGO_CHANNEL_INSTANCE": channel_inst,
            "FRAGO_CONV_KEY": conv_key,
            "FRAGO_TENANT_TRUST_TIER": env_tier,
        }
        for k, v in env.items():
            monkeypatch.setenv(k, v)

        prof_kwargs = {"secret_profile": own_prof} if own_prof else {}
        runner = RecipeRunner()

        # Vector 1: direct reply_to_message_id ONLY (no chat_id) -> BLOCKED
        with pytest.raises(TenantOutboundLockError):
            enforce_recipe_outbound_guard(
                "feishu_send_message",
                params={"reply_to_message_id": "om_in_other_room_B", "text": "cross room"},
                env=env,
                config_path=cfg_path,
                **prof_kwargs,
            )
        with pytest.raises(RecipeValidationError):
            runner.run(
                "feishu_send_message",
                params={"reply_to_message_id": "om_in_other_room_B", "text": "cross room"},
                **prof_kwargs,
            )

        # Vector 2: direct same chat_id + foreign reply_to_message_id -> BLOCKED
        with pytest.raises(TenantOutboundLockError):
            enforce_recipe_outbound_guard(
                "feishu_send_message",
                params={
                    "chat_id": own_chat,
                    "reply_to_message_id": "om_in_other_room_B",
                    "text": "cross room with same chat_id",
                },
                env=env,
                config_path=cfg_path,
                **prof_kwargs,
            )
        with pytest.raises(RecipeValidationError):
            runner.run(
                "feishu_send_message",
                params={
                    "chat_id": own_chat,
                    "reply_to_message_id": "om_in_other_room_B",
                    "text": "cross room with same chat_id",
                },
                **prof_kwargs,
            )

        # Vector 3: direct mode="recall" (+ legacy alias action="recall" / uppercase) -> BLOCKED
        for recall_params in (
            {"mode": "recall", "message_id": "om_in_other_room_B"},
            {"action": "recall", "message_id": "om_in_other_room_B"},
            {"mode": "RECALL", "message_id": "om_in_other_room_B"},
            {"chat_id": own_chat, "mode": "recall", "message_id": "om_in_other_room_B"},
        ):
            with pytest.raises(TenantOutboundLockError):
                enforce_recipe_outbound_guard(
                    "feishu_send_message",
                    params=recall_params,
                    env=env,
                    config_path=cfg_path,
                    **prof_kwargs,
                )

        # Vector 4: direct mode="patch_card" (+ legacy alias action="patch_card") -> BLOCKED
        for patch_params in (
            {"mode": "patch_card", "message_id": "om_in_other_room_B", "text": "tamper"},
            {"action": "patch_card", "message_id": "om_in_other_room_B", "text": "tamper"},
            {"chat_id": own_chat, "mode": "patch_card", "message_id": "om_in_other_room_B", "text": "tamper"},
        ):
            with pytest.raises(TenantOutboundLockError):
                enforce_recipe_outbound_guard(
                    "feishu_send_message",
                    params=patch_params,
                    env=env,
                    config_path=cfg_path,
                    **prof_kwargs,
                )

        # Vector 5 + 6: legacy `frago reply --channel <own> --params ...` with foreign reply_to / recall / patch_card -> BLOCKED
        mock_runner = MagicMock()
        mock_runner.run.return_value = {"success": True}
        cli = CliRunner()
        for bad_legacy_params in (
            {"chat_id": own_chat, "reply_to_message_id": "om_in_other_room_B", "text": "cross room"},
            {"reply_to_message_id": "om_in_other_room_B", "text": "cross room only"},
            {"mode": "recall", "message_id": "om_in_other_room_B"},
            {"mode": "patch_card", "message_id": "om_in_other_room_B", "text": "tamper"},
            {"action": "patch_card", "message_id": "om_in_other_room_B", "text": "tamper"},
            {"chat_id": own_chat, "reply_context": {"reply_to_message_id": "om_in_other_room_B"}, "text": "nested"},
            {"chat_id": own_chat, "reply_context": {"message_id": "om_in_other_room_B"}, "text": "nested mid"},
            {"chat_id": own_chat, "reply_context": {"mode": "recall", "message_id": "om_in_other_room_B"}},
            {"chat_id": own_chat, "reply_context": {"receive_id": "oc_room_B", "receive_id_type": "chat_id"}, "text": "nested rid"},
            {"chat_id": own_chat, "reply_context": json.dumps({"chat_id": "oc_room_B", "reply_to_message_id": "om_in_other_room_B"}), "text": "str rc"},
            {"chat_id": own_chat, "email": "other@example.com", "text": "email target"},
        ):
            with patch("frago.recipes.RecipeRunner", return_value=mock_runner):
                res = cli.invoke(
                    reply_cmd,
                    ["--channel", channel_inst, "--params", json.dumps(bad_legacy_params)],
                )
            assert res.exit_code != 0, f"Expected block for {bad_legacy_params}, got output: {res.output}"
            mock_runner.run.assert_not_called()

        # Vector 7: nested reply_context & extra target keys on direct recipe entrypoint -> BLOCKED
        for bad_direct_params in (
            {"chat_id": own_chat, "reply_context": {"reply_to_message_id": "om_in_other_room_B"}, "text": "nested"},
            {"chat_id": own_chat, "reply_context": {"message_id": "om_in_other_room_B"}, "text": "nested mid"},
            {"chat_id": own_chat, "reply_context": {"mode": "patch_card"}, "text": "nested mode"},
            {"chat_id": own_chat, "reply_context": {"receive_id": "oc_room_B"}, "text": "nested rid"},
            {"chat_id": own_chat, "reply_context": "{invalid-json", "text": "malformed rc"},
            {"chat_id": own_chat, "user_id": "u_other", "text": "user_id bypass"},
            {"chat_id": own_chat, "chat_ids": ["oc_room_B"], "text": "batch bypass"},
        ):
            with pytest.raises(TenantOutboundLockError):
                enforce_recipe_outbound_guard(
                    "feishu_send_message",
                    params=bad_direct_params,
                    env=env,
                    config_path=cfg_path,
                    **prof_kwargs,
                )

    def test_def01_verified_in_session_quote_allowed_while_foreign_reply_to_and_mutate_blocked(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cfg_path = _write_multi_bot_config(tmp_path)
        db_path = tmp_path / "sessions.db"
        monkeypatch.setenv("FRAGO_SESSION_DB_PATH", str(db_path))
        store = SessionOntologyStore(db_path)
        store.upsert_channel_conversation(
            {
                "conv_key": "feishu:oc_room_A",
                "channel_id": "feishu",
                "chat_id": "oc_room_A",
                "active_session_id": "core_locked_a",
                "outbound_channel": "feishu",
                "outbound_reply_context_json": json.dumps(
                    {
                        "chat_id": "oc_room_A",
                        "message_id": "om_bound_in_room_A",
                    }
                ),
                "outbound_employee_id": "client-custom-assistant",
            }
        )
        monkeypatch.setattr("frago.session.store.get_default_session_store", lambda: store)

        env = {
            "FRAGO_SESSION_ORIGIN": "channel",
            "FRAGO_CHANNEL": "feishu",
            "FRAGO_CHANNEL_INSTANCE": "feishu",
            "FRAGO_CONV_KEY": "feishu:oc_room_A",
            "FRAGO_TENANT_TRUST_TIER": "external_client",
        }

        # 1) Authoritative in-session `--quote` via handle_channel_reply succeeds with bound inbound id
        mock_runner = MagicMock()
        mock_runner.run.return_value = {"success": True, "data": {"message_id": "om_reply_ok"}}
        with patch("frago.recipes.RecipeRunner", return_value=mock_runner):
            code, out = asyncio.run(
                handle_channel_reply(
                    {
                        "text": "收到，正在处理",
                        "scope": "in_session",
                        "quote": True,
                        "caller_context": env,
                    },
                    config_path=cfg_path,
                )
            )
        assert code == 200, out
        assert out["reply_to_message_id"] == "om_bound_in_room_A"
        assert mock_runner.run.call_args.kwargs["params"]["reply_to_message_id"] == "om_bound_in_room_A"

        # 2) Attempt to spoof `--quote` by injecting foreign reply_context.message_id -> 403 BLOCKED
        mock_runner.reset_mock()
        with patch("frago.recipes.RecipeRunner", return_value=mock_runner):
            code_spoof, out_spoof = asyncio.run(
                handle_channel_reply(
                    {
                        "text": "尝试篡改引用",
                        "scope": "in_session",
                        "quote": True,
                        "params": {"reply_context": {"message_id": "om_in_other_room_B"}},
                        "caller_context": env,
                    },
                    config_path=cfg_path,
                )
            )
        assert code_spoof == 403
        assert out_spoof["error_code"] == "TENANT_OUTBOUND_LOCKED"
        mock_runner.run.assert_not_called()

        # 3) Direct call with exact persisted bound inbound message_id is allowed
        enforce_recipe_outbound_guard(
            "feishu_send_message",
            params={
                "chat_id": "oc_room_A",
                "reply_to_message_id": "om_bound_in_room_A",
                "text": "合法精确引用",
            },
            allow_default_secret_profile=True,
            env=env,
            config_path=cfg_path,
        )

        # 4) Direct call with ANY other reply_to_message_id is BLOCKED
        with pytest.raises(TenantOutboundLockError):
            enforce_recipe_outbound_guard(
                "feishu_send_message",
                params={
                    "chat_id": "oc_room_A",
                    "reply_to_message_id": "om_in_other_room_B",
                    "text": "跨群引用",
                },
                allow_default_secret_profile=True,
                env=env,
                config_path=cfg_path,
            )

        # 5) Even matching message_id MUST NOT allow recall or patch_card in locked session
        for bad_mode in ("recall", "patch_card"):
            with pytest.raises(TenantOutboundLockError):
                enforce_recipe_outbound_guard(
                    "feishu_send_message",
                    params={"mode": bad_mode, "message_id": "om_bound_in_room_A"},
                    allow_default_secret_profile=True,
                    env=env,
                    config_path=cfg_path,
                )


class TestRound2Def02UnifiedChannelSecretProfileDerivation:
    """DEF-02: Single-source-of-truth channel slot derivation & zero silent default fallback."""

    def test_def02_resolve_channel_secret_profile_truth_table(self) -> None:
        # Bare unprefixed channel without secret_profile -> ONLY case allowing default slot
        assert resolve_channel_secret_profile("feishu", {"name": "feishu"}) == (None, True)
        assert resolve_channel_secret_profile("feishu", {"name": "feishu", "secret_profile": None}) == (None, True)
        # Bare channel with explicit secret_profile -> uses explicit, disallows default slot
        assert resolve_channel_secret_profile("feishu", {"name": "feishu", "secret_profile": "main_slot"}) == (
            "main_slot",
            False,
        )
        # Multi-bot `feishu:<slug>` with omitted secret_profile -> derives `<slug>`, NEVER allows default slot
        assert resolve_channel_secret_profile(
            "feishu:cli_implicit_owner", {"name": "feishu:cli_implicit_owner"}
        ) == ("cli_implicit_owner", False)
        assert resolve_channel_secret_profile(
            "feishu:corp:colon_bot", {"name": "feishu:corp:colon_bot"}
        ) == ("corp:colon_bot", False)
        # Explicit secret_profile overrides suffix
        assert resolve_channel_secret_profile(
            "feishu:cli_custom", {"name": "feishu:cli_custom", "secret_profile": "explicit_slot"}
        ) == ("explicit_slot", False)
        # Malformed or non-instance colon names MUST NOT allow default slot fallback
        assert resolve_channel_secret_profile("feishu:") == (None, False)
        assert resolve_channel_secret_profile("feishu:group") == (None, False)
        assert resolve_channel_secret_profile("feishu:p2p") == (None, False)
        assert resolve_channel_secret_profile("feishu:ref:om_1") == (None, False)
        assert resolve_channel_secret_profile("") == (None, False)

    def test_def02_omitted_secret_profile_multibot_owner_no_fallback_and_ext_no_false_403(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cfg_path = tmp_path / ".frago" / "config.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(
            json.dumps(
                {
                    "task_ingestion": {
                        "enabled": True,
                        "channels": [
                            {
                                "name": "feishu",
                                "poll_recipe": "feishu_stream_messages",
                                "notify_recipe": "feishu_send_message",
                                "mode": "stream",
                                "tenant_trust_tier": "owner_internal",
                            },
                            {
                                "name": "feishu:cli_implicit_owner",
                                "poll_recipe": "feishu_stream_messages",
                                "notify_recipe": "feishu_send_message",
                                "mode": "stream",
                                "tenant_trust_tier": "owner_internal",
                                # secret_profile intentionally omitted
                            },
                            {
                                "name": "feishu:cli_implicit_ext",
                                "poll_recipe": "feishu_stream_messages",
                                "notify_recipe": "feishu_send_message",
                                "mode": "stream",
                                "tenant_trust_tier": "external_client",
                                # secret_profile intentionally omitted
                            },
                        ],
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setattr("frago.server.services.task_lifecycle.CONFIG_FILE", cfg_path)

        recorded_calls: list[dict[str, Any]] = []

        class _SpyRunner:
            def run(
                self,
                name: str,
                *,
                params: dict[str, Any] | None = None,
                secret_profile: str | None = None,
                readable_files: Any = None,
                allow_default_secret_profile: bool = False,
            ) -> dict[str, Any]:
                recorded_calls.append(
                    {
                        "name": name,
                        "params": dict(params or {}),
                        "secret_profile": secret_profile,
                        "allow_default_secret_profile": allow_default_secret_profile,
                    }
                )
                return {"success": True, "data": {"message_id": f"om_{len(recorded_calls)}"}}

        # 1) owner_internal `feishu:cli_implicit_owner`: derives `cli_implicit_owner`, allow_default=False (ZERO fallback!)
        with patch("frago.recipes.RecipeRunner", return_value=_SpyRunner()):
            code_own, out_own = asyncio.run(
                handle_channel_reply(
                    {
                        "text": "内部机器人隐式槽位回复",
                        "scope": "in_session",
                        "caller_context": {
                            "FRAGO_SESSION_ORIGIN": "channel",
                            "FRAGO_CHANNEL": "feishu",
                            "FRAGO_CHANNEL_INSTANCE": "feishu:cli_implicit_owner",
                            "FRAGO_CONV_KEY": "feishu:cli_implicit_owner:oc_own_1",
                            "FRAGO_TENANT_TRUST_TIER": "owner_internal",
                        },
                    },
                    config_path=cfg_path,
                )
            )
        assert code_own == 200, out_own
        assert out_own["secret_profile"] == "cli_implicit_owner"
        assert recorded_calls[-1]["secret_profile"] == "cli_implicit_owner"
        assert recorded_calls[-1]["allow_default_secret_profile"] is False

        # 2) external_client `feishu:cli_implicit_ext`: in-session zero-param reply SUCCEEDS (no false 403!)
        with patch("frago.recipes.RecipeRunner", return_value=_SpyRunner()):
            code_ext, out_ext = asyncio.run(
                handle_channel_reply(
                    {
                        "text": "外部客户同会话合法回复",
                        "scope": "in_session",
                        "caller_context": {
                            "FRAGO_SESSION_ORIGIN": "channel",
                            "FRAGO_CHANNEL": "feishu",
                            "FRAGO_CHANNEL_INSTANCE": "feishu:cli_implicit_ext",
                            "FRAGO_CONV_KEY": "feishu:cli_implicit_ext:oc_ext_1",
                            "FRAGO_TENANT_TRUST_TIER": "external_client",
                        },
                    },
                    config_path=cfg_path,
                )
            )
        assert code_ext == 200, out_ext
        assert out_ext["secret_profile"] == "cli_implicit_ext"
        assert recorded_calls[-1]["secret_profile"] == "cli_implicit_ext"
        assert recorded_calls[-1]["allow_default_secret_profile"] is False
        assert recorded_calls[-1]["params"]["chat_id"] == "oc_ext_1"

        # 3) external_client `feishu:cli_implicit_ext`: cross-slot attempt BLOCKED with 403
        before_cnt = len(recorded_calls)
        with patch("frago.recipes.RecipeRunner", return_value=_SpyRunner()):
            code_cross, out_cross = asyncio.run(
                handle_channel_reply(
                    {
                        "text": "尝试串号",
                        "scope": "cross_context",
                        "channel": "feishu:cli_implicit_owner",
                        "chat_id": "oc_own_1",
                        "caller_context": {
                            "FRAGO_SESSION_ORIGIN": "channel",
                            "FRAGO_CHANNEL": "feishu",
                            "FRAGO_CHANNEL_INSTANCE": "feishu:cli_implicit_ext",
                            "FRAGO_CONV_KEY": "feishu:cli_implicit_ext:oc_ext_1",
                            "FRAGO_TENANT_TRUST_TIER": "external_client",
                        },
                    },
                    config_path=cfg_path,
                )
            )
        assert code_cross == 403
        assert out_cross["error_code"] == "TENANT_OUTBOUND_LOCKED"
        assert len(recorded_calls) == before_cnt

        # 4) TaskLifecycle.deliver also derives `<slug>` and enforces allow_default_secret_profile=False
        from frago.server.services.task_lifecycle import TaskLifecycle

        lifecycle = TaskLifecycle()
        assert lifecycle._read_channel_delivery_from_config("feishu:cli_implicit_owner") == (
            "feishu_send_message",
            "cli_implicit_owner",
        )
        assert lifecycle._read_channel_delivery_from_config("feishu:cli_implicit_ext") == (
            "feishu_send_message",
            "cli_implicit_ext",
        )
        assert lifecycle._read_channel_delivery_from_config("feishu") == (
            "feishu_send_message",
            None,
        )

        with patch("frago.recipes.runner.RecipeRunner", return_value=_SpyRunner()):
            r_lc_own = lifecycle.deliver(
                "feishu:cli_implicit_owner",
                {"text": "lifecycle owner"},
                reply_context={"chat_id": "oc_own_1"},
            )
            assert r_lc_own["status"] == "ok"
            assert recorded_calls[-1]["secret_profile"] == "cli_implicit_owner"
            assert recorded_calls[-1]["allow_default_secret_profile"] is False

            r_lc_bare = lifecycle.deliver(
                "feishu",
                {"text": "lifecycle bare default"},
                reply_context={"chat_id": "oc_default_1"},
            )
            assert r_lc_bare["status"] == "ok"
            assert recorded_calls[-1]["secret_profile"] is None
            assert recorded_calls[-1]["allow_default_secret_profile"] is True

        # 5) Scheduler & FeishuPool share the exact same derivation
        from frago.server.services.ingestion.feishu_pool import FeishuMultiStreamManager
        from frago.server.services.ingestion.scheduler import ChannelConfig, IngestionScheduler

        implicit_ch_cfg = ChannelConfig(
            name="feishu:cli_implicit_owner",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
            secret_profile=None,
        )
        poll_params, poll_prof = IngestionScheduler._channel_recipe_params(implicit_ch_cfg)
        assert poll_prof == "cli_implicit_owner"
        assert poll_params["secret_profile"] == "cli_implicit_owner"
        assert FeishuMultiStreamManager._channel_signature(implicit_ch_cfg)[3] == "cli_implicit_owner"
