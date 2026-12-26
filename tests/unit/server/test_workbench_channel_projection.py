"""Tests for `/api/workbench/sessions` 4-field read-only channel lineage projection (PM-SPEC-20261225 Item B).

Covers:
1. G1..G5 automatic channel rollover chain without `#N` title suffixes, verifying G1 has
   `rollover_kind=None`/`rollover_reason=None` and retired G2..G4 report their entry rollover
   reason from `session_relations.note` (never overwritten by their subsequent retirement reason).
2. Cross-24h window (`window_hours=24`) and missing-ancestor resilience: surviving generations
   still emit stable `channel_conv_key` and integer `channel_generation`.
3. Same employee across multiple external channel groups (`channel_label="飞书群"` for all):
   distinct `channel_conv_key` prevents cross-group collision.
4. Explicit channel `/handoff` (`manual_handoff`) and `/new` (`manual_new`) rollovers remain
   accurate even after subsequent automatic retirement overwrites `gen.rollover_reason`.
5. Non-channel sessions (human, web, terminal + manual UI handoff, worker, schedule, clone)
   strictly emit `None` for all 4 fields.
6. Legacy backfill rows (only in `channel_conversation_generations`, missing `extra_json.conv_key`)
   and extra-only rows (only in `sessions.extra_json`, absent from `generations`).
7. `SessionOntologyStore.save()` roundtrip preserves `handoff` `session_relations.note`.

Strictly isolated: every SQLite DB lives inside `tmp_path`; NEVER touches `~/.frago/`.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from frago.server.app import create_app
from frago.server.services import (
    coreagent_runner,
    tmux_sessions_service,
    workbench_groups,
    workbench_titles,
)
from frago.session import record_reader
from frago.session.record_reader import SessionCard
from frago.session.service import SessionOntologyService
from frago.session.store import SessionOntologyRecord, SessionOntologyStore


def _card(
    sid: str,
    *,
    title: str,
    created_ms: int,
    last_active_ms: int | None = None,
    origin: str = "human",
    employee_id: str | None = None,
    parent_session_id: str | None = None,
    relation: dict[str, Any] | None = None,
    family: str = "agy",
) -> SessionCard:
    act = last_active_ms if last_active_ms is not None else created_ms
    return SessionCard(
        session_id=sid,
        family=family,  # type: ignore[arg-type]
        title=title,
        directory="/tmp/workspace",
        created_at=created_ms,
        last_active_at=act,
        last_reply_at=act,
        origin=origin,  # type: ignore[arg-type]
        employee_id=employee_id,
        parent_session_id=parent_session_id,
        relation=relation,
    )


def _isolated_workbench_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    cards: list[SessionCard],
) -> tuple[TestClient, SessionOntologyService]:
    db_path = tmp_path / "workbench" / "session-ontology.db"
    store = SessionOntologyStore(db_path)
    svc = SessionOntologyService(store=store)

    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: svc)
    monkeypatch.setattr(record_reader, "list_sessions", lambda **_kw: list(cards))
    monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: set())
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(workbench_titles, "load", lambda: {})
    monkeypatch.setattr(workbench_groups, "local_ops_session_ids", lambda: set())
    monkeypatch.setattr("frago.server.routes.workbench.list_posts", lambda: [])
    monkeypatch.setattr("frago.session.async_dispatch.list_dispatch_jobs", lambda **_kw: [])
    monkeypatch.setattr(
        "frago.server.routes.workbench._observer_slots_state",
        lambda _sid, _fam: (False, False),
    )

    client = TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))
    return client, svc


def _seed_channel_g1(
    svc: SessionOntologyService,
    *,
    sid: str,
    conv_key: str,
    employee_id: str,
    kernel: str = "agy",
) -> None:
    svc.store.save(
        SessionOntologyRecord(
            session_id=sid,
            agent_kernel=kernel,
            origin="channel",
            lifecycle_state="completed",
            employee_id=employee_id,
            extra={"conv_key": conv_key, "generation": 1, "slot_key": conv_key},
        )
    )
    svc.ensure_channel_conversation(
        conv_key,
        channel_id=":".join(conv_key.split(":")[:-1]),
        chat_id=conv_key.split(":")[-1],
        chat_type="group",
        active_session_id=sid,
        agent_kernel=kernel,
    )


class TestWorkbenchChannelSessionProjection:
    """End-to-end tests for the 4 read-only channel projection fields on `/api/workbench/sessions`."""

    def test_g1_to_g5_auto_rollover_chain_and_cross_24h_grouping(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        now_ms = int(time.time() * 1000)
        old_30h_ms = now_ms - 30 * 3600 * 1000
        stock_conv = "feishu:cli_stock:oc_86963cea573a43709a98ccf8908d705e"
        sids = [
            "ee77abb4-e184-4446-8a8f-3941844c29d7",
            "3a61ff16-fe4b-4ea3-ad22-fca21ed7ce56",
            "c146fdcc-cf30-4876-871d-56f9fca7f991",
            "ac83f3ae-53a7-4b7c-add4-0986fc683df7",
            "f73cfb1a-066e-4244-94aa-9a139163c731",
        ]
        # Deliberately omit `#N` title suffixes; put G1..G2 outside 24h window.
        cards = [
            _card(sids[0], title="标普500盘中盯盘", created_ms=old_30h_ms, origin="channel", employee_id="stock"),
            _card(
                sids[1],
                title="盘后策略复盘",
                created_ms=old_30h_ms + 3600_000,
                origin="channel",
                employee_id="stock",
                parent_session_id=sids[0],
                relation={"kind": "handoff", "closed": False},
            ),
            _card(
                sids[2],
                title="模拟盘修补交付",
                created_ms=now_ms - 6 * 3600_000,
                origin="channel",
                employee_id="stock",
                parent_session_id=sids[1],
                relation={"kind": "handoff", "closed": False},
            ),
            _card(
                sids[3],
                title="双池38只六指标选股",
                created_ms=now_ms - 3 * 3600_000,
                origin="channel",
                employee_id="stock",
                parent_session_id=sids[2],
                relation={"kind": "handoff", "closed": False},
            ),
            _card(
                sids[4],
                title="默认池六指标选股复测",
                created_ms=now_ms - 1 * 3600_000,
                origin="channel",
                employee_id="stock",
                parent_session_id=sids[3],
                relation={"kind": "handoff", "closed": False},
            ),
        ]
        client, svc = _isolated_workbench_env(monkeypatch, tmp_path, cards)
        _seed_channel_g1(svc, sid=sids[0], conv_key=stock_conv, employee_id="stock")

        transitions = [
            (1, 2, sids[0], sids[1], "hard", "hard_steps"),
            (2, 3, sids[1], sids[2], "soft", "context_watermark"),
            (3, 4, sids[2], sids[3], "hard", "hard_context_tokens"),
            (4, 5, sids[3], sids[4], "soft", "context_watermark"),
        ]
        for from_g, to_g, from_sid, to_sid, tier, reason in transitions:
            svc.rollover_channel_session(
                conv_key=stock_conv,
                from_session_id=from_sid,
                from_generation=from_g,
                to_generation=to_g,
                slot_key=f"{stock_conv}#g{to_g}",
                carry_handoff_context=True,
                reason=reason,
                trigger_tier=tier,
                old_turn_drained=True,
                has_active_dispatches=False,
                has_pending_decisions=False,
                channel_id="feishu:cli_stock",
                chat_id="oc_86963cea573a43709a98ccf8908d705e",
                chat_type="group",
                agent_kernel="agy",
                employee_id="stock",
                to_session_id=to_sid,
            )

        resp = client.get("/api/workbench/sessions")
        assert resp.status_code == 200
        by_id = {r["session_id"]: r for r in resp.json()}

        # G1 root: rollover_kind & rollover_reason MUST stay None despite G1 row being retired by hard_steps
        assert by_id[sids[0]]["channel_conv_key"] == stock_conv
        assert by_id[sids[0]]["channel_generation"] == 1
        assert by_id[sids[0]]["channel_rollover_kind"] is None
        assert by_id[sids[0]]["channel_rollover_reason"] is None

        # G2..G5 each reflect their ENTRY reason (not their subsequent retirement reason)
        expected = [
            (sids[1], 2, "auto", "hard_steps"),
            (sids[2], 3, "auto", "context_watermark"),
            (sids[3], 4, "auto", "hard_context_tokens"),
            (sids[4], 5, "auto", "context_watermark"),
        ]
        for sid, gen, kind, reason in expected:
            row = by_id[sid]
            assert row["channel_conv_key"] == stock_conv
            assert row["channel_generation"] == gen
            assert row["channel_rollover_kind"] == kind
            assert row["channel_rollover_reason"] == reason

        # Cross-24h window resilience: even if G1..G3 are not returned as cards (e.g. purged/sliced),
        # G4 and G5 still emit identical channel_conv_key & exact integer generation 4 / 5.
        monkeypatch.setattr(record_reader, "list_sessions", lambda **_kw: list(cards[3:]))
        resp_24h = client.get("/api/workbench/sessions?window_hours=24")
        assert resp_24h.status_code == 200
        by_id_24h = {r["session_id"]: r for r in resp_24h.json()}
        assert set(by_id_24h) == {sids[3], sids[4]}
        assert by_id_24h[sids[3]]["channel_conv_key"] == stock_conv
        assert by_id_24h[sids[3]]["channel_generation"] == 4
        assert by_id_24h[sids[3]]["channel_rollover_kind"] == "auto"
        assert by_id_24h[sids[3]]["channel_rollover_reason"] == "hard_context_tokens"
        assert by_id_24h[sids[4]]["channel_conv_key"] == stock_conv
        assert by_id_24h[sids[4]]["channel_generation"] == 5
        assert by_id_24h[sids[4]]["channel_rollover_kind"] == "auto"
        assert by_id_24h[sids[4]]["channel_rollover_reason"] == "context_watermark"
        svc.store.close()

    def test_manual_handoff_manual_new_and_same_employee_multi_group_isolation(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        now_ms = int(time.time() * 1000)
        conv_a = "feishu:cli_pa:oc_group_alpha"
        conv_b = "feishu:cli_pa:oc_group_beta"
        s_a1 = "b7d505ab-fc46-412b-ad11-2bf2e4089637"
        s_a2 = "d8726d71-ba1f-401e-92cd-ddccea486df0"
        s_a3 = "11111111-2222-4333-8444-555555555555"
        s_a4 = "22222222-3333-4444-8555-666666666666"
        s_b1 = "52a8a9ba-7d1c-4d57-bbc3-b891470d67ca"

        cards = [
            _card(s_a1, title="群A首代", created_ms=now_ms - 5000, origin="channel", employee_id="personal-assistant"),
            _card(s_a2, title="群A手动交接", created_ms=now_ms - 4000, origin="channel", employee_id="personal-assistant", parent_session_id=s_a1, relation={"kind": "handoff", "closed": False}),
            _card(s_a3, title="群A新开对话", created_ms=now_ms - 3000, origin="channel", employee_id="personal-assistant", parent_session_id=s_a2, relation={"kind": "handoff", "closed": False}),
            _card(s_a4, title="群A自动接力", created_ms=now_ms - 2000, origin="channel", employee_id="personal-assistant", parent_session_id=s_a3, relation={"kind": "handoff", "closed": False}),
            _card(s_b1, title="群B独立对话", created_ms=now_ms - 1000, origin="channel", employee_id="personal-assistant"),
        ]
        client, svc = _isolated_workbench_env(monkeypatch, tmp_path, cards)
        _seed_channel_g1(svc, sid=s_a1, conv_key=conv_a, employee_id="personal-assistant")
        _seed_channel_g1(svc, sid=s_b1, conv_key=conv_b, employee_id="personal-assistant")

        # G1 -> G2 via /handoff (carry_handoff_context=True)
        svc.rollover_channel_session(
            conv_key=conv_a,
            from_session_id=s_a1,
            from_generation=1,
            to_generation=2,
            slot_key=f"{conv_a}#g2",
            carry_handoff_context=True,
            reason="manual_handoff",
            trigger_tier="manual",
            old_turn_drained=True,
            has_active_dispatches=False,
            has_pending_decisions=False,
            channel_id="feishu:cli_pa",
            chat_id="oc_group_alpha",
            chat_type="group",
            agent_kernel="agy",
            employee_id="personal-assistant",
            to_session_id=s_a2,
        )
        # G2 -> G3 via /new (carry_handoff_context=False)
        svc.rollover_channel_session(
            conv_key=conv_a,
            from_session_id=s_a2,
            from_generation=2,
            to_generation=3,
            slot_key=f"{conv_a}#g3",
            carry_handoff_context=False,
            reason="manual_new",
            trigger_tier="manual",
            old_turn_drained=True,
            has_active_dispatches=False,
            has_pending_decisions=False,
            channel_id="feishu:cli_pa",
            chat_id="oc_group_alpha",
            chat_type="group",
            agent_kernel="agy",
            employee_id="personal-assistant",
            to_session_id=s_a3,
        )
        # G3 -> G4 via auto hard_steps (retires G3 and overwrites G3's gen_row.rollover_reason!)
        svc.rollover_channel_session(
            conv_key=conv_a,
            from_session_id=s_a3,
            from_generation=3,
            to_generation=4,
            slot_key=f"{conv_a}#g4",
            carry_handoff_context=True,
            reason="hard_steps",
            trigger_tier="hard",
            old_turn_drained=True,
            has_active_dispatches=False,
            has_pending_decisions=False,
            channel_id="feishu:cli_pa",
            chat_id="oc_group_alpha",
            chat_type="group",
            agent_kernel="agy",
            employee_id="personal-assistant",
            to_session_id=s_a4,
        )

        by_id = {r["session_id"]: r for r in client.get("/api/workbench/sessions").json()}

        # Same employee, both display "飞书群", yet conv_key strictly separates the two groups.
        assert by_id[s_a1]["channel_label"] == "飞书群"
        assert by_id[s_b1]["channel_label"] == "飞书群"
        assert by_id[s_a1]["channel_conv_key"] == conv_a
        assert by_id[s_b1]["channel_conv_key"] == conv_b
        assert by_id[s_a1]["channel_conv_key"] != by_id[s_b1]["channel_conv_key"]
        assert by_id[s_b1]["channel_generation"] == 1
        assert by_id[s_b1]["channel_rollover_kind"] is None
        assert by_id[s_b1]["channel_rollover_reason"] is None

        # Verify /handoff (G2) & /new (G3) remain intact even after later retirement!
        assert by_id[s_a2]["channel_generation"] == 2
        assert by_id[s_a2]["channel_rollover_kind"] == "manual_handoff"
        assert by_id[s_a2]["channel_rollover_reason"] == "manual_handoff"

        assert by_id[s_a3]["channel_generation"] == 3
        assert by_id[s_a3]["channel_rollover_kind"] == "manual_new"
        assert by_id[s_a3]["channel_rollover_reason"] == "manual_new"

        assert by_id[s_a4]["channel_generation"] == 4
        assert by_id[s_a4]["channel_rollover_kind"] == "auto"
        assert by_id[s_a4]["channel_rollover_reason"] == "hard_steps"
        svc.store.close()

    def test_non_channel_sessions_all_null_and_legacy_fallbacks(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        now_ms = int(time.time() * 1000)
        s_human = "0a15ec8c-9524-409b-aec1-38c64436d850"
        s_web = "18378ff3-f3ac-4a77-8bc9-567838aca185"
        s_term_ho = "de53b093-1111-4222-8333-444444444444"
        s_worker = "core_11111111111111111111111111111111"
        s_sched = "core_22222222222222222222222222222222"
        s_clone = "33333333-4444-4555-8666-777777777777"
        s_legacy_gen_only = "6cfbaca2-44a5-4288-8093-ad314476f305"
        s_extra_only = "794e02fe-d436-4d76-8d51-a2a238c8668e"

        cards = [
            _card(s_human, title="普通人类会话", created_ms=now_ms - 8000, origin="human"),
            _card(s_web, title="WebUI会话", created_ms=now_ms - 7000, origin="human"),
            _card(s_term_ho, title="桌面手动交接 #2", created_ms=now_ms - 6000, origin="human", parent_session_id=s_web, relation={"kind": "handoff", "closed": False}),
            _card(s_worker, title="后台Worker", created_ms=now_ms - 5000, origin="worker", parent_session_id=s_web, family="coreagent"),
            _card(s_sched, title="定时巡检", created_ms=now_ms - 4000, origin="schedule", family="coreagent"),
            _card(s_clone, title="同岗分身", created_ms=now_ms - 3000, origin="human", employee_id="stock", parent_session_id=s_legacy_gen_only, relation={"kind": "clone", "closed": False}),
            _card(s_legacy_gen_only, title="历史回填渠道", created_ms=now_ms - 2000, origin="channel", employee_id="client-custom-assistant"),
            _card(s_extra_only, title="仅extra渠道", created_ms=now_ms - 1000, origin="channel", employee_id="client-custom-assistant"),
        ]
        client, svc = _isolated_workbench_env(monkeypatch, tmp_path, cards)

        # Register non-channel records in ontology DB
        svc.store.save(
            SessionOntologyRecord(
                session_id=s_web,
                agent_kernel="agy",
                origin="web",
                lifecycle_state="completed",
            )
        )
        svc.store.save(
            SessionOntologyRecord(
                session_id=s_term_ho,
                agent_kernel="agy",
                origin="terminal",
                lifecycle_state="completed",
                parent_session_id=s_web,
                relation_kind="handoff",
            )
        )
        svc.store.save(
            SessionOntologyRecord(
                session_id=s_worker,
                agent_kernel="coreagent",
                origin="worker",
                is_worker=True,
                lifecycle_state="completed",
                parent_session_id=s_web,
                relation_kind="dispatch",
            )
        )
        svc.store.save(
            SessionOntologyRecord(
                session_id=s_sched,
                agent_kernel="coreagent",
                origin="schedule",
                lifecycle_state="completed",
            )
        )
        svc.store.save(
            SessionOntologyRecord(
                session_id=s_clone,
                agent_kernel="agy",
                origin="channel",  # even if origin was inherited as channel, clone MUST stay non-channel
                lifecycle_state="completed",
                employee_id="stock",
                parent_session_id=s_legacy_gen_only,
                relation_kind="clone",
                clone_depth=1,
            )
        )

        # Legacy channel row whose sessions.extra_json lacks conv_key, but generations table has it.
        svc.store.save(
            SessionOntologyRecord(
                session_id=s_legacy_gen_only,
                agent_kernel="agy",
                origin="channel",
                lifecycle_state="completed",
                employee_id="client-custom-assistant",
                extra={"latest_step": {"step_count": 5}},
            )
        )
        svc.ensure_channel_conversation(
            "feishu:oc_0d2f21d4ffe0823895d929812d80cb9c",
            channel_id="feishu",
            chat_id="oc_0d2f21d4ffe0823895d929812d80cb9c",
            chat_type="group",
            active_session_id=s_legacy_gen_only,
            agent_kernel="agy",
        )

        # Extra-only channel row not in channel_conversation_generations.
        svc.store.save(
            SessionOntologyRecord(
                session_id=s_extra_only,
                agent_kernel="agy",
                origin="channel",
                lifecycle_state="completed",
                employee_id="client-custom-assistant",
                extra={"conv_key": "feishu:cli_aa86:oc_4054df6e"},
            )
        )

        by_id = {r["session_id"]: r for r in client.get("/api/workbench/sessions").json()}

        for non_ch_sid in (s_human, s_web, s_term_ho, s_worker, s_sched, s_clone):
            row = by_id[non_ch_sid]
            assert row["channel_conv_key"] is None, non_ch_sid
            assert row["channel_generation"] is None, non_ch_sid
            assert row["channel_rollover_kind"] is None, non_ch_sid
            assert row["channel_rollover_reason"] is None, non_ch_sid

        assert by_id[s_legacy_gen_only]["channel_conv_key"] == "feishu:oc_0d2f21d4ffe0823895d929812d80cb9c"
        assert by_id[s_legacy_gen_only]["channel_generation"] == 1
        assert by_id[s_legacy_gen_only]["channel_rollover_kind"] is None
        assert by_id[s_legacy_gen_only]["channel_rollover_reason"] is None

        assert by_id[s_extra_only]["channel_conv_key"] == "feishu:cli_aa86:oc_4054df6e"
        assert by_id[s_extra_only]["channel_generation"] is None
        assert by_id[s_extra_only]["channel_rollover_kind"] is None
        assert by_id[s_extra_only]["channel_rollover_reason"] is None
        svc.store.close()

    def test_store_save_roundtrip_preserves_handoff_relation_note(self, tmp_path: Path) -> None:
        """Reading a handoff record and saving an unrelated field MUST NOT wipe session_relations.note."""
        store = SessionOntologyStore(tmp_path / "workbench" / "session-ontology.db")
        svc = SessionOntologyService(store=store)
        conv = "feishu:cli_stock:oc_roundtrip"
        s1 = "aaaaaaaa-1111-4222-8333-111111111111"
        s2 = "bbbbbbbb-1111-4222-8333-222222222222"
        _seed_channel_g1(svc, sid=s1, conv_key=conv, employee_id="stock")
        svc.rollover_channel_session(
            conv_key=conv,
            from_session_id=s1,
            from_generation=1,
            to_generation=2,
            slot_key=f"{conv}#g2",
            carry_handoff_context=True,
            reason="hard_steps",
            trigger_tier="hard",
            old_turn_drained=True,
            has_active_dispatches=False,
            has_pending_decisions=False,
            channel_id="feishu:cli_stock",
            chat_id="oc_roundtrip",
            chat_type="group",
            agent_kernel="agy",
            employee_id="stock",
            to_session_id=s2,
        )
        rec = store.get(s2)
        assert rec is not None
        assert rec.extra.get("note") == "auto_rollover:hard_steps"

        # Save an unrelated update (e.g. summary) and verify note persists in session_relations
        rec.summary = "updated summary"
        store.save(rec)
        reloaded = store.get(s2)
        assert reloaded is not None
        assert reloaded.extra.get("note") == "auto_rollover:hard_steps"
        # And note MUST NOT leak into sessions.extra_json column
        raw_row = store._get_conn().execute(
            "SELECT extra_json FROM sessions WHERE session_id = ?", (s2,)
        ).fetchone()
        assert raw_row is not None
        assert '"note"' not in str(raw_row["extra_json"])
        store.close()
