"""WP-1 tests: Ontology v1.5.0, SQLite schema v2 migration/backfill, and 5-kernel watermark probe.

Strictly isolated: every SQLite DB, binding JSON, and transcript lives inside `tmp_path`.
NEVER touches host `~/.frago/` or `~/.frago/workbench/session-ontology.db`.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from frago.agent_driver.driver import load_driver
from frago.ontology import (
    DEFAULT_DOMAIN_REGISTRY,
    InvariantViolationError,
    OntologyIntrospector,
    PreconditionViolationError,
    ontological_action,
)
from frago.ontology.projectors import (
    CHANNEL_CONVERSATION_PUBLIC_FIELDS,
    CHANNEL_ROLLOVER_KINDS,
    CHANNEL_SESSION_WORKBENCH_PROJECTION_FIELDS,
    ProjectionValidationError,
    project_channel_conversation_dict,
    project_channel_session_workbench_fields,
)
from frago.ontology.runtime import (
    CHANNEL_ROLLOVER_POLICY_DEFAULTS,
    build_reply_to_inbound_channel_contract,
    build_rollover_channel_session_contract,
)
from frago.session import store as session_store_mod
from frago.session.adapters.kernel_adapters import (
    ContextWatermarkSnapshot,
    get_kernel_session_adapter,
    probe_context_watermark,
)
from frago.session.store import SessionOntologyRecord, SessionOntologyStore
from frago.session.usage_tick import (
    breakdown_from_agy_record,
    breakdown_from_claude_usage,
    breakdown_from_codex_usage,
    breakdown_from_opencode_tokens,
    build_tick,
    infer_context_window,
)


class TestOntologyV150SchemaAndContracts:
    """Gate 1 & Gate 3 checks for WP-1 ontology v1.5.0."""

    def test_schema_v150_classes_capabilities_events_and_audit_fields(self) -> None:
        insp = OntologyIntrospector()
        assert insp.schema["ontology_version"] == "1.10.0"
        assert insp.validate_schema_integrity() == []

        unit = insp.get_domain_class("ChannelConversationUnit")
        assert unit is not None and unit["rigidity"] == "+R"
        assert unit["hierarchy_path"] == "Continuant.IndependentContinuant.Resource"

        state = insp.get_domain_class("ChannelConversationBindingState")
        assert state is not None and state["rigidity"] == "~R"
        assert state["bearer_type"] == "ChannelConversationUnit"
        assert set(state["nullable_reserved_fields"]) == {
            "inflight_progress_msg_id",
            "inflight_progress_turn_marker",
            "inflight_progress_updated_at",
        }
        assert tuple(state["workbench_session_projection_fields"]) == (
            CHANNEL_SESSION_WORKBENCH_PROJECTION_FIELDS
        )
        assert tuple(state["rollover_kinds"]) == CHANNEL_ROLLOVER_KINDS

        policy = insp.get_domain_class("ChannelSessionRolloverPolicy")
        assert policy is not None and policy["rigidity"] == "+R"
        assert policy["hierarchy_path"] == "NormativeEntity.RulePolicy"
        assert policy["defaults"]["soft_assistant_steps"] == 60
        assert policy["defaults"]["hard_assistant_steps"] == 100
        assert policy["defaults"]["soft_context_ratio"] == 0.35
        assert policy["defaults"]["soft_context_tokens"] == 180000
        assert policy["defaults"]["hard_context_ratio"] == 0.65
        assert policy["defaults"]["hard_context_tokens"] == 320000
        assert policy["defaults"]["idle_rollover_seconds"] == 21600
        assert policy["defaults"]["cooldown_min_assistant_steps"] == 3
        assert policy["defaults"]["handoff_artifact_max_chars"] == 12000
        assert CHANNEL_ROLLOVER_POLICY_DEFAULTS["handoff_artifact_max_chars"] == 12000

        artifact = insp.get_domain_class("SessionHandoffArtifact")
        assert artifact is not None and artifact["rigidity"] == "+R"
        assert artifact["hierarchy_path"] == "InformationEntity"

        cap = insp.get_domain_class("ChannelRenderingCapability")
        assert cap is not None
        assert cap["channel_profiles"]["feishu"]["supports_card_patch"] is True
        assert cap["channel_profiles"]["default"]["supports_card_patch"] is False
        assert cap["channel_profiles"]["webui"]["supports_card_patch"] is False
        assert cap["channel_profiles"]["feishu"]["decision_card_auto_supersede_on_new_message"] is False
        assert cap["channel_profiles"]["default"]["decision_card_auto_supersede_on_new_message"] is False
        assert cap["channel_profiles"]["webui"]["decision_card_auto_supersede_on_new_message"] is True

        from frago.ontology import channel_auto_supersedes_decision_cards
        from frago.server.services.channel_policy import get_channel_policy

        assert channel_auto_supersedes_decision_cards("feishu") is False
        assert channel_auto_supersedes_decision_cards("feishu:cli_aba5fc84cff8dbcd") is False
        assert channel_auto_supersedes_decision_cards("slack") is False
        assert channel_auto_supersedes_decision_cards(None, conv_key="feishu:oc_grp1") is False
        assert channel_auto_supersedes_decision_cards(None, source="channel_card") is False
        assert channel_auto_supersedes_decision_cards("webui") is True
        assert channel_auto_supersedes_decision_cards(None, source="session") is True
        assert get_channel_policy("feishu").capability.decision_card_auto_supersede_on_new_message is False
        assert get_channel_policy("feishu:cli_xxx").capability.decision_card_auto_supersede_on_new_message is False
        assert get_channel_policy("webui").capability.decision_card_auto_supersede_on_new_message is True

        evt = insp.get_domain_class("ChannelMessageEvent")
        assert evt is not None
        assert "outbound_progress_updated" in evt["event_types"]

        sess = insp.get_domain_class("AgentSessionProcess")
        assert sess is not None
        assert sess["allowed_relation_kinds"] == ["dispatch", "branch", "handoff", "clone"]
        for field in (
            "step_count",
            "assistant_steps",
            "tool_calls",
            "context_tokens",
            "context_window",
            "conv_key",
            "generation",
            "superseded_by",
        ):
            assert field in sess["audit_fields"]

        contracts = {
            c["action_id"]: c for c in insp.schema["kinetic_action_contracts"]
        }
        assert contracts["reply_to_inbound_channel"]["lifecycle_status"] == "active"
        assert contracts["rollover_channel_session"]["lifecycle_status"] == "active"

    def test_rollover_channel_session_contract_guardrails(self) -> None:
        contract = build_rollover_channel_session_contract()

        @ontological_action(contract)
        def _rollover(
            *,
            initiator: Any,
            target: Any,
            conv_key: str,
            from_session_id: str,
            from_generation: int,
            to_generation: int,
            slot_key: str,
            carry_handoff_context: bool,
            reason: str,
            trigger_tier: str,
            old_turn_drained: bool,
            has_active_dispatches: bool,
            has_pending_decisions: bool,
            llm_calls: int = 0,
            handoff_artifact_chars: int = 1000,
        ) -> dict[str, Any]:
            return {
                "active_generation": to_generation,
                "slot_key": slot_key,
                "relation_kind": "handoff",
                "llm_calls": llm_calls,
                "handoff_artifact_chars": handoff_artifact_chars,
            }

        kernel = DEFAULT_DOMAIN_REGISTRY.create("AgentKernel", uid="agy")
        initiator = DEFAULT_DOMAIN_REGISTRY.create(
            "PrimarySchedulerRole",
            bearer_id=kernel.ontological_id(),
            context_id="feishu:cli_x:oc_1",
        )
        target = DEFAULT_DOMAIN_REGISTRY.create(
            "ChannelConversationUnit",
            uid="channel_conv:feishu:cli_x:oc_1",
        )
        base_kwargs: dict[str, Any] = {
            "initiator": initiator,
            "target": target,
            "conv_key": "feishu:cli_x:oc_1",
            "from_session_id": "sess-g1",
            "from_generation": 1,
            "to_generation": 2,
            "slot_key": "feishu:cli_x:oc_1#g2",
            "carry_handoff_context": True,
            "reason": "soft_assistant_steps",
            "trigger_tier": "soft",
            "old_turn_drained": True,
            "has_active_dispatches": False,
            "has_pending_decisions": False,
        }

        res = _rollover(**base_kwargs)
        assert res["active_generation"] == 2

        with pytest.raises(PreconditionViolationError):
            _rollover(**{**base_kwargs, "old_turn_drained": False})
        with pytest.raises(PreconditionViolationError):
            _rollover(**{**base_kwargs, "has_active_dispatches": True})
        with pytest.raises(PreconditionViolationError):
            _rollover(**{**base_kwargs, "has_pending_decisions": True})
        with pytest.raises(PreconditionViolationError):
            _rollover(**{**base_kwargs, "slot_key": "feishu:cli_x:oc_1#g9"})
        with pytest.raises(PreconditionViolationError):
            _rollover(**{**base_kwargs, "to_generation": 3, "slot_key": "feishu:cli_x:oc_1#g3"})
        with pytest.raises(InvariantViolationError):
            _rollover(**{**base_kwargs, "llm_calls": 1})
        with pytest.raises(InvariantViolationError):
            _rollover(**{**base_kwargs, "handoff_artifact_chars": 12001})

        # Hard tier allows rollover even with in-flight work (redirected via superseded_by in WP-2)
        hard_res = _rollover(
            **{
                **base_kwargs,
                "trigger_tier": "hard",
                "has_active_dispatches": True,
                "has_pending_decisions": True,
            }
        )
        assert hard_res["active_generation"] == 2

    def test_reply_to_inbound_channel_contract_guardrails(self) -> None:
        contract = build_reply_to_inbound_channel_contract()

        @ontological_action(contract)
        def _deliver(
            *,
            initiator: Any,
            target: Any,
            channel_id: str,
            inbound_message_id: str,
            reply_payload: str,
            source_channel_id: str | None = None,
            conv_key: str | None = None,
            attachments: list[dict[str, Any]] | None = None,
            supports_file_uri: bool | None = None,
        ) -> dict[str, Any]:
            return {"event_type": "outbound_reply_delivered", "ok": True}

        kernel = DEFAULT_DOMAIN_REGISTRY.create("AgentKernel", uid="agy")
        initiator = DEFAULT_DOMAIN_REGISTRY.create(
            "PrimarySchedulerRole",
            bearer_id=kernel.ontological_id(),
            context_id="feishu:cli_x:oc_1",
        )
        target = DEFAULT_DOMAIN_REGISTRY.create(
            "CommunicationChannel",
            uid="feishu:cli_x",
        )

        out = _deliver(
            initiator=initiator,
            target=target,
            channel_id="feishu:cli_x",
            source_channel_id="feishu:cli_x",
            inbound_message_id="om_123",
            reply_payload="已完成检查。",
            supports_file_uri=False,
        )
        assert out["event_type"] == "outbound_reply_delivered"

        with pytest.raises(PreconditionViolationError):
            _deliver(
                initiator=initiator,
                target=target,
                channel_id="feishu:cli_other",
                source_channel_id="feishu:cli_x",
                inbound_message_id="om_123",
                reply_payload="ok",
            )
        with pytest.raises(PreconditionViolationError):
            _deliver(
                initiator=initiator,
                target=target,
                channel_id="feishu:cli_x",
                inbound_message_id="om_123",
                reply_payload="attachment",
                conv_key="__fallback__",
                attachments=[{"path": "secret.pdf"}],
            )
        with pytest.raises(InvariantViolationError):
            _deliver(
                initiator=initiator,
                target=target,
                channel_id="feishu:cli_x",
                inbound_message_id="om_123",
                reply_payload="token=sk-ant-1234567890abcdef",
            )
        with pytest.raises(InvariantViolationError):
            _deliver(
                initiator=initiator,
                target=target,
                channel_id="feishu:cli_x",
                inbound_message_id="om_123",
                reply_payload="see file:///Users/alice/.frago/data/x.md",
                supports_file_uri=False,
            )

    def test_channel_conversation_projection_and_whitelist(self) -> None:
        proj = project_channel_conversation_dict(
            {
                "conv_key": "feishu:cli_bot:oc_group1",
                "channel_id": "feishu:cli_bot",
                "chat_id": "oc_group1",
                "chat_type": "group",
                "state": "rollover_pending",
                "active_session_id": "sess-g1",
                "active_generation": 1,
                "slot_key": "feishu:cli_bot:oc_group1",
                "inflight_progress_msg_id": "om_prog_1",
                "inflight_progress_turn_marker": "turn-42",
                "inflight_progress_updated_at": 1798000000,
                "api_key": "MUST-BE-DROPPED",
            }
        )
        pub = proj.to_public_dict()
        assert tuple(pub.keys()) == CHANNEL_CONVERSATION_PUBLIC_FIELDS
        assert "api_key" not in pub
        assert pub["inflight_progress_msg_id"] == "om_prog_1"
        assert pub["inflight_progress_turn_marker"] == "turn-42"
        assert pub["inflight_progress_updated_at"] == 1798000000
        assert proj.graph.query_targets(proj.unit.ontological_id(), "exhibits_state") == [
            proj.binding_state
        ]
        assert proj.policy is not None

        with pytest.raises(ProjectionValidationError):
            project_channel_conversation_dict(
                {
                    "conv_key": "feishu:cli_bot:oc_bad",
                    "channel_id": "feishu:cli_bot",
                    "state": "not_a_real_state",
                }
            )

    def test_channel_session_workbench_projection_pure_rules(self) -> None:
        # 1. Non-channel session ALWAYS projects 4 None fields even if extra/gen_row passed.
        non_ch = project_channel_session_workbench_fields(
            is_channel_session=False,
            gen_row={"conv_key": "feishu:cli_a:oc_1", "generation": 2, "rollover_reason": "hard_steps"},
            session_extra={"conv_key": "feishu:cli_a:oc_1", "generation": 2},
            relation_kind="handoff",
            relation_note="auto_rollover:hard_steps",
        )
        assert non_ch.to_dict() == {
            "channel_conv_key": None,
            "channel_generation": None,
            "channel_rollover_kind": None,
            "channel_rollover_reason": None,
        }

        # 2. G1 root never inherits retirement rollover_reason written onto G1 row.
        g1 = project_channel_session_workbench_fields(
            is_channel_session=True,
            gen_row={
                "conv_key": "feishu:cli_stock:oc_group",
                "generation": 1,
                "slot_key": "feishu:cli_stock:oc_group",
                "rollover_reason": "hard_steps",
                "carry_handoff_context": 1,
                "superseded_by": "sess-g2",
            },
            relation_kind=None,
            relation_note=None,
        )
        assert g1.to_dict() == {
            "channel_conv_key": "feishu:cli_stock:oc_group",
            "channel_generation": 1,
            "channel_rollover_kind": None,
            "channel_rollover_reason": None,
        }

        # 3. Retired G2 uses session_relations.note (entry reason), NOT gen_row.rollover_reason (retirement).
        g2 = project_channel_session_workbench_fields(
            is_channel_session=True,
            gen_row={
                "conv_key": "feishu:cli_stock:oc_group",
                "generation": 2,
                "slot_key": "feishu:cli_stock:oc_group#g2",
                "rollover_reason": "context_watermark",
                "carry_handoff_context": 1,
                "superseded_by": "sess-g3",
            },
            relation_kind="handoff",
            relation_note="auto_rollover:hard_steps",
        )
        assert g2.to_dict() == {
            "channel_conv_key": "feishu:cli_stock:oc_group",
            "channel_generation": 2,
            "channel_rollover_kind": "auto",
            "channel_rollover_reason": "hard_steps",
        }

        # 4. Manual /handoff vs /new differentiated cleanly by carry_handoff_context + note.
        m_ho = project_channel_session_workbench_fields(
            is_channel_session=True,
            gen_row={
                "conv_key": "feishu:cli_pa:oc_grp",
                "generation": 2,
                "carry_handoff_context": 1,
                "rollover_reason": "hard_steps",
                "superseded_by": "sess-g3",
            },
            relation_kind="handoff",
            relation_note="manual:manual_handoff",
        )
        assert m_ho.channel_rollover_kind == "manual_handoff"
        assert m_ho.channel_rollover_reason == "manual_handoff"

        m_new = project_channel_session_workbench_fields(
            is_channel_session=True,
            gen_row={
                "conv_key": "feishu:cli_pa:oc_grp",
                "generation": 3,
                "carry_handoff_context": 0,
                "rollover_reason": "context_watermark",
                "superseded_by": "sess-g4",
            },
            relation_kind="handoff",
            relation_note="manual:manual_new",
        )
        assert m_new.channel_rollover_kind == "manual_new"
        assert m_new.channel_rollover_reason == "manual_new"

        # 5. Structured reason code guard: non-ASCII UI prose is never emitted as channel_rollover_reason.
        prose = project_channel_session_workbench_fields(
            is_channel_session=True,
            gen_row={"conv_key": "feishu:cli_a:oc_1", "generation": 2, "carry_handoff_context": 1},
            relation_kind="handoff",
            relation_note="auto_rollover:中文悬停文案禁止下发",
        )
        assert prose.channel_rollover_kind == "auto"
        assert prose.channel_rollover_reason is None


class TestSqliteSchemaV2MigrationAndBackfill:
    """Gate 2 checks for SQLite schema v2 upgrade, idempotent backfill, and test isolation."""

    def test_v1_to_v2_upgrade_idempotency_backfill_and_nullable_slots(
        self, tmp_path: Path
    ) -> None:
        frago_home = tmp_path / "frago_home"
        wb_dir = frago_home / "workbench"
        wb_dir.mkdir(parents=True)
        db_path = wb_dir / "session-ontology.db"

        # Seed a realistic v1 database without v2 columns/tables
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            """
            CREATE TABLE store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO store_meta(key, value) VALUES ('schema_version', '1');
            INSERT INTO store_meta(key, value) VALUES ('migrated_from_json_v1', '1798000000');
            CREATE TABLE sessions (
                session_id TEXT PRIMARY KEY,
                agent_kernel_id TEXT NOT NULL,
                origin TEXT NOT NULL DEFAULT 'terminal',
                is_worker INTEGER NOT NULL DEFAULT 0,
                cwd TEXT NOT NULL DEFAULT '',
                employee_id TEXT,
                transcript_uri TEXT NOT NULL DEFAULT '',
                prompt_head TEXT NOT NULL DEFAULT '',
                clone_depth INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                extra_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE session_state (
                session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
                lifecycle_state TEXT NOT NULL DEFAULT 'running',
                turn_seq INTEGER NOT NULL DEFAULT 0,
                abort_epoch INTEGER NOT NULL DEFAULT 0,
                step_count INTEGER NOT NULL DEFAULT 0,
                queue_suspended INTEGER NOT NULL DEFAULT 0,
                block_reason TEXT,
                waiting_reason TEXT,
                summary TEXT,
                updated_at INTEGER NOT NULL,
                state_extra_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE session_relations (
                child_session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
                parent_session_id TEXT,
                relation_kind TEXT NOT NULL,
                anchor_id TEXT,
                note TEXT,
                closed INTEGER NOT NULL DEFAULT 0,
                closed_at INTEGER,
                closed_by TEXT,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO sessions VALUES (
                'core_11111111111111111111111111111111', 'coreagent', 'channel', 0,
                '/tmp', 'personal-assistant', '', 'hi', 0, 1798000100,
                '{"conv_key":"feishu:cli_core:oc_core1"}'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO session_state VALUES (
                'core_11111111111111111111111111111111', 'running', 2, 0, 5, 0,
                NULL, NULL, NULL, 1798000200, '{}'
            )
            """
        )
        conn.commit()
        conn.close()

        # Synthetic binding files (must skip webui-*, __fallback__, and #g2)
        (frago_home / "agy-sessions.json").write_text(
            json.dumps(
                {
                    "feishu:cli_bot:oc_agy1": {
                        "agy_conversation_id": "agy-uuid-1",
                        "bound_at": 1798000300,
                    },
                    "webui-ignore-me": {"agy_conversation_id": "agy-web-1"},
                    "__fallback__": {"agy_conversation_id": "agy-fb-1"},
                    "feishu:cli_bot:oc_agy1#g2": {"agy_conversation_id": "agy-uuid-2"},
                }
            ),
            encoding="utf-8",
        )
        (frago_home / "codex-sessions.json").write_text(
            json.dumps(
                {
                    "feishu:cli_bot:ou_codex1": {
                        "codex_session_id": "codex-uuid-1",
                        "bound_at": "2026-12-20T10:00:00Z",
                    }
                }
            ),
            encoding="utf-8",
        )
        (frago_home / "opencode-sessions.json").write_text(
            json.dumps(
                {
                    "slack:T123:C456": {
                        "opencode_session_id": "ses_opencode_1",
                        "bound_at": 1798000400000,
                    }
                }
            ),
            encoding="utf-8",
        )

        # 1st open triggers v1 -> v2 -> v3 -> v4 upgrade and lossless G1 backfill
        store = SessionOntologyStore(db_path)
        assert store.schema_version() == "4"

        convs = {c["conv_key"]: c for c in store.list_channel_conversations()}
        assert set(convs) == {
            "feishu:cli_core:oc_core1",
            "feishu:cli_bot:oc_agy1",
            "feishu:cli_bot:ou_codex1",
            "slack:T123:C456",
        }
        assert convs["feishu:cli_bot:oc_agy1"]["active_generation"] == 1
        assert convs["feishu:cli_bot:oc_agy1"]["slot_key"] == "feishu:cli_bot:oc_agy1"
        assert convs["feishu:cli_bot:oc_agy1"]["active_session_id"] == "agy-uuid-1"
        assert convs["feishu:cli_bot:oc_agy1"]["chat_type"] == "group"
        assert convs["feishu:cli_bot:ou_codex1"]["chat_type"] == "p2p"
        assert convs["feishu:cli_core:oc_core1"]["active_session_id"] == (
            "core_11111111111111111111111111111111"
        )
        # Reserved WP-2B columns default to NULL
        assert convs["feishu:cli_bot:oc_agy1"]["inflight_progress_msg_id"] is None
        assert convs["feishu:cli_bot:oc_agy1"]["inflight_progress_turn_marker"] is None
        assert convs["feishu:cli_bot:oc_agy1"]["inflight_progress_updated_at"] is None

        # Verify session_relations primary key remains child_session_id
        check_conn = store._get_conn()
        rel_pk = [
            row[1]
            for row in check_conn.execute("PRAGMA table_info(session_relations)").fetchall()
            if row[5] == 1
        ]
        assert rel_pk == ["child_session_id"]

        # Nullable WP-2B columns write/read roundtrip + G2 row preserved on repeated backfill
        updated = dict(convs["feishu:cli_bot:oc_agy1"])
        updated.update(
            {
                "active_generation": 2,
                "slot_key": "feishu:cli_bot:oc_agy1#g2",
                "active_session_id": "agy-uuid-2",
                "inflight_progress_msg_id": "om_card_9",
                "inflight_progress_turn_marker": "m-9",
                "inflight_progress_updated_at": 1798000999,
            }
        )
        assert store.upsert_channel_conversation(updated) is True
        assert store.backfill_channel_conversations() == 0
        after_rebackfill = store.get_channel_conversation("feishu:cli_bot:oc_agy1")
        assert after_rebackfill is not None
        assert after_rebackfill["active_generation"] == 2
        assert after_rebackfill["inflight_progress_msg_id"] == "om_card_9"
        assert after_rebackfill["inflight_progress_turn_marker"] == "m-9"
        assert after_rebackfill["inflight_progress_updated_at"] == 1798000999

        # Watermark update & preservation across ordinary save()
        wm_rec = store.update_session_watermark(
            "core_11111111111111111111111111111111",
            assistant_steps=18,
            tool_calls=12,
            context_tokens=95000,
            context_window=None,
            watermark_updated_at=1798001000,
        )
        assert wm_rec is not None
        assert wm_rec.assistant_steps == 18
        assert wm_rec.context_window is None
        store.save(
            SessionOntologyRecord(
                session_id="core_11111111111111111111111111111111",
                agent_kernel="coreagent",
                origin="channel",
                lifecycle_state="awaiting_input",
            )
        )
        reloaded = store.get("core_11111111111111111111111111111111")
        assert reloaded is not None
        assert reloaded.assistant_steps == 18
        assert reloaded.tool_calls == 12
        assert reloaded.context_tokens == 95000
        assert reloaded.context_window is None
        store.close()

        # Re-open idempotent
        store2 = SessionOntologyStore(db_path)
        assert store2.schema_version() == "4"
        assert len(store2.get_channel_conversation_generations("feishu:cli_bot:oc_agy1")) == 1
        store2.close()

    @pytest.mark.parametrize(
        ("kernel", "filename", "id_field"),
        [
            ("agy", "agy-sessions.json", "agy_conversation_id"),
            ("codex", "codex-sessions.json", "codex_session_id"),
            ("opencode", "opencode-sessions.json", "opencode_session_id"),
        ],
    )
    def test_g1_backfill_prefers_live_binding_and_repairs_on_reopen(
        self, tmp_path: Path, kernel: str, filename: str, id_field: str
    ) -> None:
        root = tmp_path / "frago_home"
        db_path = root / "workbench" / "session-ontology.db"
        conv_key = "feishu:cli_bot:oc_binding"
        store = SessionOntologyStore(db_path, bindings_root=root)
        conn = store._get_conn()
        with store._write_tx(conn):
            conn.execute("DELETE FROM store_meta WHERE key = 'backfilled_channel_conversations_v2'")
            conn.execute("UPDATE store_meta SET value = '1' WHERE key = 'schema_version'")
            conn.execute(
                "INSERT INTO sessions(session_id, agent_kernel_id, origin, is_worker, cwd, created_at, extra_json) "
                "VALUES (?, ?, 'channel', 0, '', 1, ?)",
                ("old-native", kernel, json.dumps({"conv_key": conv_key})),
            )
            conn.execute(
                "INSERT INTO session_state(session_id, lifecycle_state, updated_at, assistant_steps) "
                "VALUES ('old-native', 'completed', 1, 11)"
            )
        store.close()
        binding_file = root / filename
        binding_file.write_text(json.dumps({conv_key: {id_field: "live-native"}}))

        store = SessionOntologyStore(db_path, bindings_root=root)
        assert store.get_channel_conversation(conv_key)["active_session_id"] == "live-native"
        gen = store.get_channel_conversation_generations(conv_key)[0]
        assert (gen["session_id"], gen["agent_kernel"], gen["assistant_steps"]) == (
            "live-native", kernel, 0,
        )
        store.close()

        # A legacy server can rotate the binding after a new CLI wrote the migration marker.
        binding_file.write_text(json.dumps({conv_key: {id_field: "later-native"}}))
        store = SessionOntologyStore(db_path, bindings_root=root)
        assert store.get_channel_conversation(conv_key)["active_session_id"] == "later-native"
        assert store.get_channel_conversation_generations(conv_key)[0]["session_id"] == "later-native"
        # Explicit backfill is idempotent but can reconcile a later same-kernel binding.
        with store._write_tx(store._get_conn()):
            store._get_conn().execute(
                "INSERT INTO sessions(session_id, agent_kernel_id, origin, is_worker, cwd, created_at, extra_json) "
                "VALUES (?, ?, 'channel', 0, '', 2, ?)",
                ("new-native", kernel, json.dumps({"conv_key": conv_key})),
            )
            store._get_conn().execute(
                "INSERT INTO session_state(session_id, lifecycle_state, updated_at, assistant_steps) "
                "VALUES ('new-native', 'completed', 2, 7)"
            )
        binding_file.write_text(json.dumps({conv_key: {id_field: "new-native"}}))
        assert store.backfill_channel_conversations() == 0
        assert store.get_channel_conversation(conv_key)["active_session_id"] == "new-native"
        gen = store.get_channel_conversation_generations(conv_key)[0]
        assert (gen["session_id"], gen["assistant_steps"]) == ("new-native", 7)
        assert store.backfill_channel_conversations() == 0
        assert store.get_channel_conversation_generations(conv_key)[0] == gen

        # Never rewrite a retired G1 row or override an active G2 slot.
        row = store.get_channel_conversation(conv_key)
        row.update(active_generation=2, slot_key=f"{conv_key}#g2", active_session_id="generation-two")
        assert store.upsert_channel_conversation(row)
        store.close()
        binding_file.write_text(json.dumps({conv_key: {id_field: "stale-legacy"}}))
        store = SessionOntologyStore(db_path, bindings_root=root)
        assert store.get_channel_conversation(conv_key)["active_session_id"] == "generation-two"
        assert store.get_channel_conversation_generations(conv_key)[0]["session_id"] == "new-native"
        store.close()

    def test_g1_reconcile_does_not_switch_kernels_or_rewrite_inflight_handoff(self, tmp_path: Path) -> None:
        root = tmp_path / "frago_home"
        db_path = root / "workbench" / "session-ontology.db"
        root.mkdir()
        conv_key = "feishu:cli_bot:oc_binding"
        agy_binding = root / "agy-sessions.json"
        agy_binding.write_text(json.dumps({conv_key: {"agy_conversation_id": "agy-original"}}))
        store = SessionOntologyStore(db_path, bindings_root=root)
        store.schema_version()
        assert store.get_channel_conversation(conv_key)["active_session_id"] == "agy-original"
        store.close()
        (root / "codex-sessions.json").write_text(json.dumps({conv_key: {"codex_session_id": "codex-old"}}))
        agy_binding.write_text(json.dumps({conv_key: {"agy_conversation_id": "agy-current"}}))
        store = SessionOntologyStore(db_path, bindings_root=root)
        row = store.get_channel_conversation(conv_key)
        assert row["active_session_id"] == "agy-current"
        assert store.get_channel_conversation_generations(conv_key)[0]["agent_kernel"] == "agy"
        # Corrupt live JSON may fall back for initial import, never overwrite a valid G1.
        store.close()
        session_store_mod.lkg_path_for(agy_binding).write_text(
            json.dumps({conv_key: {"agy_conversation_id": "agy-original"}})
        )
        agy_binding.write_text("not-json")
        store = SessionOntologyStore(db_path, bindings_root=root)
        row = store.get_channel_conversation(conv_key)
        assert row["active_session_id"] == "agy-current"
        assert store.backfill_channel_conversations() == 0
        assert store.get_channel_conversation(conv_key)["active_session_id"] == "agy-current"
        row["state"] = "rolling_over"
        assert store.upsert_channel_conversation(row)
        store.close()
        agy_binding.write_text(json.dumps({conv_key: {"agy_conversation_id": "other-generation"}}))
        store = SessionOntologyStore(db_path, bindings_root=root)
        assert store.get_channel_conversation(conv_key)["active_session_id"] == "agy-current"
        assert store.get_channel_conversation_generations(conv_key)[0]["session_id"] == "agy-current"
        store.close()

    def test_isolation_guard_refuses_host_frago_home_scan(self) -> None:
        host_frago_home = Path(session_store_mod._REAL_HOST_FRAGO_HOME_STR)
        synthetic_non_default = host_frago_home / "workbench" / "isolated-unit-test.db"
        store = SessionOntologyStore(synthetic_non_default)
        assert store._resolve_bindings_root_for_backfill() is None


class TestFiveKernelWatermarkProbe:
    """Gate 2 checks: 0 error parity with usage_tick.py across all 5 kernels + degraded guards."""

    def test_claude_and_coreagent_exact_parity(self, tmp_path: Path) -> None:
        usage = {
            "input_tokens": 1200,
            "output_tokens": 350,
            "cache_creation_input_tokens": 400,
            "cache_read_input_tokens": 8000,
        }
        expected = build_tick(breakdown_from_claude_usage(usage), model="claude-sonnet-4-6")
        lines = [
            {
                "type": "user",
                "uuid": "u1",
                "timestamp": "2026-12-24T01:00:00.000Z",
                "message": {"role": "user", "content": "hi"},
            },
            {
                "type": "assistant",
                "uuid": "a1",
                "timestamp": "2026-12-24T01:00:02.000Z",
                "message": {
                    "id": "msg_1",
                    "role": "assistant",
                    "model": "claude-sonnet-4-6",
                    "content": [
                        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
                        {"type": "text", "text": "done"},
                    ],
                    "usage": usage,
                },
            },
        ]
        p = tmp_path / "claude.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in lines) + "\n", encoding="utf-8")

        for family in ("claude-code", "coreagent"):
            snap = probe_context_watermark(family, "sess-c1", path=p)
            assert isinstance(snap, ContextWatermarkSnapshot)
            assert snap.degraded is False
            assert snap.user_turns == 1
            assert snap.assistant_steps == 1
            assert snap.tool_calls == 1
            assert snap.context_tokens == expected["context_tokens"]
            assert snap.context_window == expected["context_window"]
            assert snap.context_ratio == pytest.approx(
                expected["context_tokens"] / expected["context_window"]
            )
            assert snap.transcript_bytes == p.stat().st_size

    def test_agy_exact_parity(self, tmp_path: Path) -> None:
        rec = {
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-24T01:00:05.000Z",
            "model": "gemini-4-helium",
            "input_tokens": 2500,
            "output_tokens": 400,
            "cache_read_tokens": 15000,
            "tool_calls": [{"name": "read_file", "args": {"Path": "/tmp/a"}}],
            "content": "checked",
        }
        bd = breakdown_from_agy_record(rec)
        assert bd is not None
        expected = build_tick(bd, model="gemini-4-helium")
        lines = [
            {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-24T01:00:01.000Z", "content": "<USER_REQUEST>go</USER_REQUEST>"},
            rec,
        ]
        p = tmp_path / "transcript.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in lines) + "\n", encoding="utf-8")

        snap = probe_context_watermark("agy", "agy-1", path=p)
        assert snap.degraded is False
        assert snap.user_turns == 1
        assert snap.assistant_steps == 1
        assert snap.tool_calls == 1
        assert snap.context_tokens == expected["context_tokens"]
        assert snap.context_window == expected["context_window"]
        assert snap.context_ratio == pytest.approx(
            expected["context_tokens"] / expected["context_window"]
        )

    def test_codex_exact_parity(self, tmp_path: Path) -> None:
        last_usage = {
            "input_tokens": 10000,
            "cached_input_tokens": 7000,
            "cache_write_input_tokens": 500,
            "output_tokens": 600,
            "total_tokens": 10600,
        }
        expected = build_tick(
            breakdown_from_codex_usage(last_usage),
            turn_tokens=10600,
            total_tokens=10600,
            context_tokens=10000,
            context_window=272000,
            model="gpt-5",
        )
        lines = [
            {"timestamp": "2026-12-24T01:00:00.000Z", "type": "session_meta", "payload": {"session_id": "cx-1", "cwd": "/tmp"}},
            {"timestamp": "2026-12-24T01:00:01.000Z", "type": "turn_context", "payload": {"model": "gpt-5"}},
            {"timestamp": "2026-12-24T01:00:02.000Z", "type": "event_msg", "payload": {"type": "user_message", "message": "hello"}},
            {
                "timestamp": "2026-12-24T01:00:03.000Z",
                "type": "response_item",
                "payload": {"type": "function_call", "name": "shell", "call_id": "c1", "arguments": "{}"},
            },
            {
                "timestamp": "2026-12-24T01:00:04.000Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "model_context_window": 272000,
                        "last_token_usage": last_usage,
                        "total_token_usage": last_usage,
                    },
                },
            },
        ]
        p = tmp_path / "rollout.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in lines) + "\n", encoding="utf-8")

        snap = probe_context_watermark("codex", "cx-1", path=p)
        assert snap.degraded is False
        assert snap.user_turns == 1
        assert snap.assistant_steps == 1
        assert snap.tool_calls == 1
        assert snap.context_tokens == expected["context_tokens"]
        assert snap.context_window == expected["context_window"]
        assert snap.context_ratio == pytest.approx(
            expected["context_tokens"] / expected["context_window"]
        )
        assert snap.model == "gpt-5"

    def test_opencode_exact_parity(self, tmp_path: Path) -> None:
        tokens = {
            "input": 1800,
            "output": 300,
            "reasoning": 120,
            "cache": {"read": 6000, "write": 200},
        }
        bd = breakdown_from_opencode_tokens(tokens)
        assert bd is not None
        expected = build_tick(bd, model="deepseek-v4.1-flash")

        db = tmp_path / "opencode.db"
        conn = sqlite3.connect(str(db))
        conn.executescript(
            """
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);
            """
        )
        conn.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?)",
            ("m_u1", "ses_1", 1000, json.dumps({"role": "user", "time": {"completed": 1000}})),
        )
        conn.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
            ("p_u1", "m_u1", "ses_1", 1001, 1001, json.dumps({"type": "text", "text": "check"})),
        )
        conn.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?)",
            (
                "m_a1",
                "ses_1",
                2000,
                json.dumps(
                    {
                        "role": "assistant",
                        "modelID": "deepseek-v4.1-flash",
                        "providerID": "custom",
                        "time": {"completed": 3000},
                    }
                ),
            ),
        )
        conn.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
            (
                "p_t1",
                "m_a1",
                "ses_1",
                2001,
                2002,
                json.dumps({"type": "tool", "callID": "tc1", "tool": "bash", "state": {"status": "completed", "input": {}, "output": "ok"}}),
            ),
        )
        conn.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?, ?)",
            ("p_f1", "m_a1", "ses_1", 2003, 2003, json.dumps({"type": "step-finish", "tokens": tokens})),
        )
        conn.commit()
        conn.close()

        snap = probe_context_watermark("opencode", "ses_1", path=db)
        assert snap.degraded is False
        assert snap.user_turns == 1
        assert snap.assistant_steps == 1
        assert snap.tool_calls == 1
        assert snap.context_tokens == expected["context_tokens"]
        assert snap.context_window == infer_context_window("deepseek-v4.1-flash")
        assert snap.context_ratio == pytest.approx(
            expected["context_tokens"] / expected["context_window"]
        )
        assert snap.transcript_bytes > 0

    def test_unknown_model_and_missing_usage_degrade_safely(self, tmp_path: Path) -> None:
        # 1. Unknown model with usage -> context_window=None, context_ratio=None, degraded=True
        unknown_model_path = tmp_path / "unknown_model.jsonl"
        unknown_model_path.write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "model": "mystery-model-xyz",
                    "input_tokens": 5000,
                    "output_tokens": 100,
                    "cache_read_tokens": 0,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        snap_unknown = probe_context_watermark("agy", "agy-unk", path=unknown_model_path)
        assert snap_unknown.context_tokens == 5000
        assert snap_unknown.context_window is None
        assert snap_unknown.context_ratio is None
        assert snap_unknown.degraded is True
        assert snap_unknown.model == "mystery-model-xyz"

        # 2. Missing usage records -> steps still counted, degraded=True, zero division impossible
        no_usage_path = tmp_path / "no_usage.jsonl"
        no_usage_path.write_text(
            "\n".join(
                [
                    json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>a</USER_REQUEST>"}),
                    json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "r1"}),
                    json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "content": "r2", "tool_calls": [{"name": "ls", "args": {}}]}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        snap_no_usage = probe_context_watermark("agy", "agy-nousage", path=no_usage_path)
        assert snap_no_usage.user_turns == 1
        assert snap_no_usage.assistant_steps == 2
        assert snap_no_usage.tool_calls == 1
        assert snap_no_usage.context_tokens == 0
        assert snap_no_usage.context_window is None
        assert snap_no_usage.context_ratio is None
        assert snap_no_usage.degraded is True

        # 3. Missing file -> degraded=True
        missing_snap = get_kernel_session_adapter("agy").probe_context_watermark(
            "missing", path=tmp_path / "does-not-exist.jsonl"
        )
        assert missing_snap.degraded is True
        assert missing_snap.context_ratio is None

    def test_driver_context_watermark_facet_wired(self, tmp_path: Path) -> None:
        p = tmp_path / "facet.jsonl"
        p.write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-helium",
                    "input_tokens": 1000,
                    "output_tokens": 50,
                    "cache_read_tokens": 2000,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        driver = load_driver("agy")
        facet = driver.get_facet("context_watermark")
        assert callable(facet.probe_watermark)
        snap = facet.probe_watermark("agy-facet", path=p)
        assert snap.context_tokens == 3000
        assert snap.context_window == 1_000_000
        assert snap.degraded is False
