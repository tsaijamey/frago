"""Comprehensive isolated tests for PM-RELEASE-20261228-CHANNEL-RESTART-DELIVERY-1.

Covers all 5 architectural root causes and all 5 supplemental PM acceptance criteria:
1. End-to-end 8093 restart recovery with empty RAM caches (no manual _conv_route_cache seeding),
   including turn finishing during restart window & preheat seed_marker not swallowing it.
2. In-process and cross-process (>7-day window) CallbackInbox wakeups delivering replies
   even when PaTmuxRunner pool is empty after restart or idle eviction.
3. Legacy v3 -> v4 upgrade with `last_delivered_turn_marker IS NULL` anti-thundering-herd guard.
4. Ontology v1.8.0 integrity, projection whitelist isolation (no `outbound_reply_context_json`
   leak), and strict outbound reply_context credential sanitization.
5. Multi-bot Feishu + non-Feishu (Slack/Email) channel fidelity without guessing `chat_type`
   from `oc_` prefixes.
6. Authoritative `TurnCompletion.session_id` eliminating G1 -> G2 rollover double delivery.
7. Graceful shutdown detaching live tmux (`detach_live_tmux=True` on PrimaryAgentService.stop,
   default `False` on WarmSessionPool.shutdown) and non-destructive adopt of busy tmux sessions.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from frago.agent_driver.pool import WarmSessionPool
from frago.ontology import OntologyIntrospector
from frago.ontology.projectors import (
    CHANNEL_CONVERSATION_PUBLIC_FIELDS,
    project_channel_conversation_dict,
)
from frago.server.services import callback_inbox_dispatcher
from frago.server.services.pa_tmux_runner import PaTmuxRunner
from frago.server.services.primary import watcher as pa_watcher
from frago.server.services.primary_agent_service import PrimaryAgentService
from frago.session import store as session_store_mod
from frago.session.service import (
    SessionOntologyService,
    resolve_persisted_outbound_route,
    sanitize_outbound_reply_context,
)
from frago.session.store import SessionOntologyStore


class _EmptyRunner:
    """Minimal runner with zero in-pool sessions (simulates post-restart / post-evict state)."""

    def __init__(self, keys: list[str] | None = None) -> None:
        self._keys = list(keys or [])
        self.shutdown_calls: list[dict[str, Any]] = []

    def active_session_keys(self) -> list[str]:
        return list(self._keys)

    def shutdown(self, *, detach_live_tmux: bool = False) -> None:
        self.shutdown_calls.append({"detach_live_tmux": detach_live_tmux})


@pytest.fixture
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    frago_home = tmp_path / "frago_home"
    db_path = frago_home / "workbench" / "session-ontology.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRAGO_HOME", str(frago_home))
    monkeypatch.setenv("FRAGO_SESSION_DB_PATH", str(db_path))
    session_store_mod.reset_default_session_store_cache()

    svc = SessionOntologyService()
    store = svc.store
    yield {"db_path": db_path, "store": store, "session_svc": svc}
    store.close()
    session_store_mod.reset_default_session_store_cache()


def _tc(
    *,
    done: bool = True,
    marker: str | None = "agy:10",
    text: str = "reply",
    session_id: str | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        done=done,
        last_uuid=marker,
        final_text=text,
        session_id=session_id,
        tool_decision_cards=[],
    )


def test_ontology_v180_projection_isolation_and_credential_sanitization(
    isolated_db: dict[str, Any],
) -> None:
    """PM Condition 1 & 2: Ontology v1.8.0, public projection omits reply_context_json, secrets stripped."""
    insp = OntologyIntrospector()
    assert insp.schema["ontology_version"] == "1.11.0"
    assert insp.validate_schema_integrity() == []

    state_cls = insp.get_domain_class("ChannelConversationBindingState")
    assert state_cls is not None
    for f in ("outbound_channel", "outbound_reply_context_json", "outbound_employee_id"):
        assert f in state_cls["state_fields"]
    assert "outbound_reply_context_json" in state_cls["private_state_fields"]
    assert "outbound_reply_context_json" not in CHANNEL_CONVERSATION_PUBLIC_FIELDS

    dirty_ctx = {
        "chat_id": "oc_0b771f9b",
        "chat_type": "p2p",
        "secret_profile": "cli_aba5fc84cff8dbcd",
        "open_id": "ou_50163e43",
        "message_id": "om_123",
        "token": "ghp_super_secret_token",
        "app_secret": "feishu_raw_secret_123",
        "authorization": "Bearer eyJhbGciOi",
        "api_key": "sk-1234567890",
        "cookie": "sid=abc",
        "password": "hunter2",
        "chat_name": "Bearer should-be-dropped",
        "sender_name": "Alice",
    }
    sanitized = sanitize_outbound_reply_context(dirty_ctx)
    assert sanitized["chat_id"] == "oc_0b771f9b"
    assert sanitized["chat_type"] == "p2p"
    assert sanitized["secret_profile"] == "cli_aba5fc84cff8dbcd"
    assert sanitized["open_id"] == "ou_50163e43"
    assert sanitized["sender_name"] == "Alice"
    for forbidden in ("token", "app_secret", "authorization", "api_key", "cookie", "password", "chat_name"):
        assert forbidden not in sanitized

    s_svc: SessionOntologyService = isolated_db["session_svc"]
    conv_key = "feishu:cli_aba5fc84cff8dbcd:oc_0b771f9b"
    assert s_svc.upsert_channel_outbound_route(
        conv_key,
        channel="feishu:cli_aba5fc84cff8dbcd",
        reply_context=dirty_ctx,
        session_id="sess-1",
        employee_id="frago-developer",
    )
    row = s_svc.get_channel_conversation(conv_key)
    assert row is not None
    assert row["outbound_channel"] == "feishu:cli_aba5fc84cff8dbcd"
    assert row["outbound_employee_id"] == "frago-developer"
    raw_json = row["outbound_reply_context_json"]
    assert isinstance(raw_json, str)
    for leaked in ("ghp_", "feishu_raw_secret", "Bearer", "sk-123456", "hunter2", "sid=abc"):
        assert leaked not in raw_json

    proj = project_channel_conversation_dict(row)
    pub = proj.to_public_dict()
    assert "outbound_reply_context_json" not in pub


def test_v3_to_v4_migration_idempotent_and_preserves_outbound_on_upsert(
    tmp_path: Path,
) -> None:
    """SQLite schema v3 -> v4 adds 3 nullable columns + updated_at index idempotently."""
    db_path = tmp_path / "legacy-v3.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO store_meta VALUES ('schema_version', '3');
        INSERT INTO store_meta VALUES ('backfilled_channel_conversations_v2', '1');
        INSERT INTO store_meta VALUES ('relations_version', '0');
        CREATE TABLE sessions (
            session_id TEXT PRIMARY KEY, agent_kernel_id TEXT NOT NULL, origin TEXT NOT NULL,
            is_worker INTEGER NOT NULL DEFAULT 0, parent_session_id TEXT, relation_kind TEXT,
            clone_depth INTEGER NOT NULL DEFAULT 0, cwd TEXT NOT NULL DEFAULT '',
            transcript_uri TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '',
            employee_id TEXT, created_at INTEGER NOT NULL, extra_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE session_state (
            session_id TEXT PRIMARY KEY, lifecycle_state TEXT NOT NULL, updated_at INTEGER NOT NULL,
            step_count INTEGER NOT NULL DEFAULT 0, turn_seq INTEGER NOT NULL DEFAULT 0,
            abort_epoch INTEGER NOT NULL DEFAULT 0, queue_suspended INTEGER NOT NULL DEFAULT 0,
            suspended_reason TEXT, assistant_steps INTEGER NOT NULL DEFAULT 0,
            tool_calls INTEGER NOT NULL DEFAULT 0, context_tokens INTEGER NOT NULL DEFAULT 0,
            context_window INTEGER, watermark_updated_at INTEGER,
            state_extra_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE session_relations (
            child_session_id TEXT PRIMARY KEY, parent_session_id TEXT, relation_kind TEXT NOT NULL,
            anchor_id TEXT, note TEXT, closed INTEGER NOT NULL DEFAULT 0,
            closed_at INTEGER, closed_by TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        CREATE TABLE channel_conversations (
            conv_key TEXT PRIMARY KEY, channel_id TEXT NOT NULL, chat_id TEXT NOT NULL DEFAULT '',
            chat_type TEXT NOT NULL DEFAULT '', thread_id TEXT, state TEXT NOT NULL DEFAULT 'active',
            active_session_id TEXT, active_generation INTEGER NOT NULL DEFAULT 1, slot_key TEXT NOT NULL,
            rollover_reason TEXT, binding_fingerprint TEXT, last_delivered_session_id TEXT,
            last_delivered_turn_marker TEXT, last_user_activity_at INTEGER,
            inflight_progress_msg_id TEXT, inflight_progress_turn_marker TEXT,
            inflight_progress_updated_at INTEGER, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        CREATE TABLE channel_conversation_generations (
            conv_key TEXT NOT NULL, generation INTEGER NOT NULL, slot_key TEXT NOT NULL,
            session_id TEXT, agent_kernel TEXT, rollover_reason TEXT,
            carry_handoff_context INTEGER NOT NULL DEFAULT 1, superseded_by TEXT,
            handoff_id TEXT, handoff_artifact_json TEXT, assistant_steps INTEGER NOT NULL DEFAULT 0,
            tool_calls INTEGER NOT NULL DEFAULT 0, context_tokens INTEGER NOT NULL DEFAULT 0,
            context_window INTEGER, created_at INTEGER NOT NULL, retired_at INTEGER,
            PRIMARY KEY (conv_key, generation)
        );
        INSERT INTO channel_conversations(
            conv_key, channel_id, chat_id, chat_type, state, active_session_id,
            active_generation, slot_key, created_at, updated_at
        ) VALUES (
            'feishu:cli_legacy:oc_legacy_p2p', 'feishu', 'oc_legacy_p2p', '',
            'active', 'sid-legacy-1', 1, 'feishu:cli_legacy:oc_legacy_p2p', 1700000000, 1700000100
        );
        """
    )
    conn.commit()
    conn.close()

    store = SessionOntologyStore(db_path)
    try:
        assert store.schema_version() == "4"
        row = store.get_channel_conversation("feishu:cli_legacy:oc_legacy_p2p")
        assert row is not None
        assert row["outbound_channel"] is None
        assert row["outbound_reply_context_json"] is None
        assert row["outbound_employee_id"] is None

        # Legacy deterministic fallback MUST NOT guess chat_type="group" from oc_ prefix
        fallback = resolve_persisted_outbound_route(row)
        assert fallback is not None
        assert fallback["channel"] == "feishu:cli_legacy"
        assert fallback["reply_context"] == {
            "chat_id": "oc_legacy_p2p",
            "secret_profile": "cli_legacy",
        }
        assert "chat_type" not in fallback["reply_context"]

        # Persist outbound route, then upsert without outbound fields -> COALESCE preserves them
        svc = SessionOntologyService(store=store)
        svc.upsert_channel_outbound_route(
            "feishu:cli_legacy:oc_legacy_p2p",
            channel="feishu:cli_legacy",
            reply_context={"chat_id": "oc_legacy_p2p", "chat_type": "p2p", "secret_profile": "cli_legacy"},
            employee_id="frago-developer",
        )
        assert store.upsert_channel_conversation(
            {
                "conv_key": "feishu:cli_legacy:oc_legacy_p2p",
                "channel_id": "feishu",
                "chat_id": "oc_legacy_p2p",
                "chat_type": "p2p",
                "state": "active",
                "active_session_id": "sid-legacy-1",
                "active_generation": 1,
                "slot_key": "feishu:cli_legacy:oc_legacy_p2p",
            }
        )
        preserved = store.get_channel_conversation("feishu:cli_legacy:oc_legacy_p2p")
        assert preserved is not None
        assert preserved["outbound_channel"] == "feishu:cli_legacy"
        assert preserved["outbound_employee_id"] == "frago-developer"
        assert preserved["outbound_reply_context_json"] is not None
    finally:
        store.close()

    store2 = SessionOntologyStore(db_path)
    try:
        assert store2.schema_version() == "4"
    finally:
        store2.close()


def test_restart_delivers_inflight_turn_without_manual_route_cache_and_preheat_does_not_swallow(
    isolated_db: dict[str, Any],
) -> None:
    """Core regression: 8093 restarts mid-turn -> preheat runs -> turn finishes -> watch_tick delivers!"""
    s_svc: SessionOntologyService = isolated_db["session_svc"]
    conv_key = "feishu:cli_aba5fc84cff8dbcd:oc_0b771f9b"
    sid = "e03933c2-fc11-480a-99b4-6996413c4983"

    # Pre-restart server instance receives T1, persists outbound route, and confirms T1 delivery (m1)
    svc_before = PrimaryAgentService()
    asyncio.run(
        svc_before.enqueue_message(
            {
                "type": "user_message",
                "msg_id": "om_t1",
                "channel": "feishu:cli_aba5fc84cff8dbcd",
                "conv_key": conv_key,
                "session_id": sid,
                "employee_id": "frago-developer",
                "prompt": "重启 8093",
                "reply_context": {
                    "chat_id": "oc_0b771f9b",
                    "chat_type": "p2p",
                    "secret_profile": "cli_aba5fc84cff8dbcd",
                    "open_id": "ou_owner",
                    "message_id": "om_t1",
                },
            }
        )
    )
    s_svc.update_channel_delivery_receipt(conv_key, session_id=sid, turn_marker="agy:m1")

    # Simulate 8093 restart: brand-new PrimaryAgentService with completely empty RAM maps and empty runner pool
    svc_after = PrimaryAgentService()
    svc_after._pa_tmux_runner = _EmptyRunner([])
    assert svc_after._conv_route_cache == {}
    assert svc_after._reply_context_cache == {}

    # Turn T2 (which ran `frago server restart`) finishes during restart window with marker agy:m2
    t2_tc = _tc(done=True, marker="agy:m2", text="8093 已重启完成", session_id=sid)
    svc_after._eval_conv_transcript = lambda _ck: t2_tc  # type: ignore[method-assign]
    svc_after._watch_poll = lambda _ck, _since: (200.0, t2_tc)  # type: ignore[method-assign]

    # Startup hydration + preheat seed_marker MUST NOT swallow agy:m2
    hydrated = svc_after._hydrate_channel_routes_from_store()
    assert hydrated >= 1
    svc_after._seed_marker(conv_key)
    assert svc_after._last_delivered_marker[(conv_key, sid)] == "agy:m1"

    delivered: list[tuple[str, dict[str, Any]]] = []

    async def _fake_deliver(text: str, route: dict[str, Any]) -> dict[str, Any]:
        delivered.append((text, route))
        s_svc.update_channel_delivery_receipt(
            conv_key,
            session_id=route.get("session_id"),
            turn_marker=route.get("turn_marker"),
        )
        return {"status": "ok", "advance_marker": True}

    svc_after.deliver = _fake_deliver  # type: ignore[method-assign]

    # Even with empty PaTmuxRunner pool, watch_tick MUST deliver T2 once with full multi-bot route
    asyncio.run(svc_after._watch_tick())
    assert len(delivered) == 1
    assert delivered[0][0] == "8093 已重启完成"
    assert delivered[0][1]["channel"] == "feishu:cli_aba5fc84cff8dbcd"
    assert delivered[0][1]["reply_context"]["chat_id"] == "oc_0b771f9b"
    assert delivered[0][1]["reply_context"]["secret_profile"] == "cli_aba5fc84cff8dbcd"
    assert delivered[0][1]["reply_context"]["chat_type"] == "p2p"

    # Next tick with same marker -> zero duplicate delivery
    asyncio.run(svc_after._watch_tick())
    assert len(delivered) == 1


def test_legacy_null_marker_prevents_thundering_herd_on_upgrade_and_delivers_subsequent_turns(
    isolated_db: dict[str, Any],
) -> None:
    """PM Supplemental Test 1: v3 -> v4 legacy conv with NULL marker does not replay old history."""
    s_svc: SessionOntologyService = isolated_db["session_svc"]
    conv_key = "feishu:cli_bot:oc_legacy_hist"
    sid = "sess-legacy-hist"
    s_svc.upsert_channel_outbound_route(
        conv_key,
        channel="feishu:cli_bot",
        reply_context={"chat_id": "oc_legacy_hist", "chat_type": "group", "secret_profile": "cli_bot"},
        session_id=sid,
    )
    row = s_svc.get_channel_conversation(conv_key)
    assert row is not None and row["last_delivered_turn_marker"] is None

    svc = PrimaryAgentService()
    svc._pa_tmux_runner = _EmptyRunner([])
    old_tc = _tc(done=True, marker="agy:old-hist-99", text="三天前的老回复", session_id=sid)
    current_tc = {"tc": old_tc, "mtime": 100.0}
    svc._eval_conv_transcript = lambda _ck: current_tc["tc"]  # type: ignore[method-assign]
    svc._watch_poll = lambda _ck, since: (
        (current_tc["mtime"], None)
        if (since is not None and current_tc["mtime"] <= since)
        else (current_tc["mtime"], current_tc["tc"])
    )  # type: ignore[method-assign]

    delivered: list[str] = []

    async def _fake_deliver(text: str, _route: dict[str, Any]) -> dict[str, Any]:
        delivered.append(text)
        return {"status": "ok", "advance_marker": True}

    svc.deliver = _fake_deliver  # type: ignore[method-assign]

    svc._hydrate_channel_routes_from_store()
    svc._seed_marker(conv_key)
    asyncio.run(svc._watch_tick())
    assert delivered == []  # Zero thundering herd of old history

    # Subsequent brand-new turn IS delivered
    current_tc["tc"] = _tc(done=True, marker="agy:new-100", text="升级后的新回复", session_id=sid)
    current_tc["mtime"] = 200.0
    asyncio.run(svc._watch_tick())
    assert delivered == ["升级后的新回复"]


def test_callback_wakeup_in_process_and_cross_process_beyond_7d_window_both_deliver(
    isolated_db: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PM Supplemental Test 4: CallbackInbox wakeup works both in-process and cross-process (>7d old)."""
    s_svc: SessionOntologyService = isolated_db["session_svc"]
    store: SessionOntologyStore = isolated_db["store"]
    conv_old = "feishu:cli_bot:oc_old_10d"
    sid_old = "sess-old-10d"

    s_svc.upsert_channel_outbound_route(
        conv_old,
        channel="feishu:cli_bot",
        reply_context={"chat_id": "oc_old_10d", "chat_type": "p2p", "secret_profile": "cli_bot"},
        session_id=sid_old,
    )
    s_svc.update_channel_delivery_receipt(conv_old, session_id=sid_old, turn_marker="agy:m10")

    # Age the row back 10 days (> 7d startup window)
    ten_days_ago = int(time.time()) - 10 * 86400
    with store._borrow_conn() as conn, store._write_tx(conn):
        conn.execute(
            "UPDATE channel_conversations SET updated_at = ? WHERE conv_key = ?",
            (ten_days_ago, conv_old),
        )

    # Server restarts: conv_old is outside 7-day startup watch window
    svc = PrimaryAgentService()
    svc._pa_tmux_runner = _EmptyRunner([])
    svc._hydrate_channel_routes_from_store()
    svc._store_watch_sync_enabled = True
    assert conv_old not in svc._watched_channel_convs

    # Simulate CROSS-PROCESS CallbackInbox delivery (PrimaryAgentService._instance is None in worker process)
    monkeypatch.setattr(PrimaryAgentService, "_instance", None)
    woken = callback_inbox_dispatcher._notify_channel_callback_wakeup(sid_old)
    assert woken == conv_old

    # Callback turn finishes with new marker agy:m11
    cb_tc = _tc(done=True, marker="agy:m11", text="异步回传已完成，结果如下", session_id=sid_old)
    svc._watch_poll = lambda _ck, _since: (300.0, cb_tc)  # type: ignore[method-assign]
    delivered: list[str] = []

    async def _fake_deliver(text: str, _route: dict[str, Any]) -> dict[str, Any]:
        delivered.append(text)
        return {"status": "ok", "advance_marker": True}

    svc.deliver = _fake_deliver  # type: ignore[method-assign]

    # Force immediate sync interval so test doesn't sleep 3s
    svc._channel_watch_last_poll_mono = 0.0
    asyncio.run(svc._watch_tick())
    assert conv_old in svc._watched_channel_convs
    assert delivered == ["异步回传已完成，结果如下"]

    # Now verify IN-PROCESS wakeup path clears mtime immediately
    monkeypatch.setattr(PrimaryAgentService, "_instance", svc)
    svc._watch_mtime[conv_old] = 300.0
    woken2 = callback_inbox_dispatcher._notify_channel_callback_wakeup(sid_old)
    assert woken2 == conv_old
    assert conv_old not in svc._watch_mtime


def test_multibot_and_multichannel_fidelity_across_restart(
    isolated_db: dict[str, Any],
) -> None:
    """PM Supplemental Test 3: Two Feishu bots + Slack + Email stay isolated with zero crosstalk."""
    s_svc: SessionOntologyService = isolated_db["session_svc"]
    cases = [
        (
            "feishu:cli_bot_a:oc_shared",
            "feishu:cli_bot_a",
            {"chat_id": "oc_shared", "chat_type": "group", "secret_profile": "cli_bot_a"},
            "sid-a",
            "Bot A reply",
        ),
        (
            "feishu:cli_bot_b:oc_shared",
            "feishu:cli_bot_b",
            {"chat_id": "oc_shared", "chat_type": "group", "secret_profile": "cli_bot_b"},
            "sid-b",
            "Bot B reply",
        ),
        (
            "slack:C999888",
            "slack",
            {"channel_id": "C999888", "thread_ts": "1700.01"},
            "sid-slack",
            "Slack reply",
        ),
        (
            "email:alice@example.com",
            "email",
            {"sender_id": "alice@example.com", "subject": "Re: Status"},
            "sid-email",
            "Email reply",
        ),
    ]
    for ck, ch, rc, sid, _txt in cases:
        s_svc.upsert_channel_outbound_route(ck, channel=ch, reply_context=rc, session_id=sid)
        s_svc.update_channel_delivery_receipt(ck, session_id=sid, turn_marker="m0")

    svc = PrimaryAgentService()
    svc._pa_tmux_runner = _EmptyRunner([])
    svc._hydrate_channel_routes_from_store()

    tc_by_conv = {
        ck: _tc(done=True, marker="m1", text=txt, session_id=sid)
        for ck, _ch, _rc, sid, txt in cases
    }
    svc._watch_poll = lambda ck, _since: (500.0, tc_by_conv[ck])  # type: ignore[method-assign]

    delivered: dict[str, tuple[str, dict[str, Any]]] = {}

    async def _fake_deliver(text: str, route: dict[str, Any]) -> dict[str, Any]:
        delivered[route["conv_key"]] = (text, route)
        return {"status": "ok", "advance_marker": True}

    svc.deliver = _fake_deliver  # type: ignore[method-assign]
    asyncio.run(svc._watch_tick())

    assert len(delivered) == 4
    assert delivered["feishu:cli_bot_a:oc_shared"][1]["channel"] == "feishu:cli_bot_a"
    assert delivered["feishu:cli_bot_a:oc_shared"][1]["reply_context"]["secret_profile"] == "cli_bot_a"
    assert delivered["feishu:cli_bot_b:oc_shared"][1]["channel"] == "feishu:cli_bot_b"
    assert delivered["feishu:cli_bot_b:oc_shared"][1]["reply_context"]["secret_profile"] == "cli_bot_b"
    assert delivered["slack:C999888"][1]["channel"] == "slack"
    assert delivered["slack:C999888"][1]["reply_context"]["channel_id"] == "C999888"
    assert delivered["email:alice@example.com"][1]["channel"] == "email"
    assert delivered["email:alice@example.com"][1]["reply_context"]["sender_id"] == "alice@example.com"


def test_rollover_authoritative_tc_session_id_prevents_double_delivery(
    isolated_db: dict[str, Any],
) -> None:
    """Root Cause 4 regression: tc.session_id beats stale G1 route_cache session_id -> zero double send."""
    conv_key = "feishu:cli_bot:oc_roll"
    g1_sid = "e03933c2-old-gen"
    g2_sid = "9ee511df-new-gen"

    svc = PrimaryAgentService()
    svc._pa_tmux_runner = _EmptyRunner([conv_key])
    # Stale G1 session_id still sits in route cache while G2 already wrote its first final answer
    svc._conv_route_cache[conv_key] = {
        "channel": "feishu:cli_bot",
        "conv_key": conv_key,
        "session_id": g1_sid,
        "reply_context": {"chat_id": "oc_roll", "secret_profile": "cli_bot"},
    }
    g2_tc = _tc(done=True, marker="agy:1", text="已暂停两项任务。", session_id=g2_sid)
    svc._watch_poll = lambda _ck, _since: (600.0, g2_tc)  # type: ignore[method-assign]

    delivered: list[tuple[str, str | None]] = []

    async def _fake_deliver(text: str, route: dict[str, Any]) -> dict[str, Any]:
        delivered.append((text, route.get("session_id")))
        return {"status": "ok", "advance_marker": True}

    svc.deliver = _fake_deliver  # type: ignore[method-assign]

    # Tick 1 (pre-claim): uses authoritative tc.session_id == g2_sid
    asyncio.run(pa_watcher.flush_conv_delivery(svc, conv_key, bypass_mtime_cache=True))
    # Tick 2 (post-claim): route cache now updated to g2_sid -> MUST NOT double deliver
    svc._conv_route_cache[conv_key]["session_id"] = g2_sid
    asyncio.run(
        pa_watcher.flush_conv_delivery(
            svc,
            conv_key,
            turn_route={**svc._conv_route_cache[conv_key], "session_id": g2_sid},
            bypass_mtime_cache=True,
        )
    )
    assert delivered == [("已暂停两项任务。", g2_sid)]


def test_graceful_stop_detaches_live_tmux_and_adopt_preserves_busy_session() -> None:
    """PM Supplemental Test 5: stop() detaches tmux; default pool.shutdown() still closes; busy adopt sends 0 keys."""

    class _FakeSession:
        def __init__(self, *, busy: bool, ready: bool) -> None:
            self.tmux_name = "frago-agent-test"
            self.status = "idle"
            self.adopted = False
            self.last_active_at = None
            self.closed = False
            self.clear_calls = 0
            self.driver = SimpleNamespace(
                agent_type="agy",
                is_busy=lambda _pane: busy,
                ready_signal=SimpleNamespace(matches=lambda _pane: ready),
                clear_input=self._clear_input,
            )

        def _clear_input(self, _sess: Any) -> bool:
            self.clear_calls += 1
            return True

        def capture_pane(self) -> str:
            return "spinner working..." if self.driver.is_busy("") else "prompt >"

        def close(self) -> None:
            self.closed = True

    # 1. PrimaryAgentService.stop() -> PaTmuxRunner.shutdown(detach_live_tmux=True) preserves tmux
    pool1 = WarmSessionPool()
    live_sess = _FakeSession(busy=True, ready=False)
    pool1._sessions["conv-1"] = live_sess  # type: ignore[assignment]
    runner1 = PaTmuxRunner(pool=pool1)
    pa = PrimaryAgentService()
    pa._pa_tmux_runner = runner1
    asyncio.run(pa.stop())
    assert live_sess.closed is False
    assert pool1.active_ids() == []

    # 2. Default WarmSessionPool.shutdown() (detach_live_tmux=False) still closes sessions (no leak)
    pool2 = WarmSessionPool()
    normal_sess = _FakeSession(busy=False, ready=True)
    pool2._sessions["conv-2"] = normal_sess  # type: ignore[assignment]
    pool2.shutdown()
    assert normal_sess.closed is True

    # 3. WarmSessionPool._adopt() on busy tmux sends ZERO clear_input keys and keeps status="busy"
    busy_sess = _FakeSession(busy=True, ready=False)
    WarmSessionPool._adopt(busy_sess)  # type: ignore[arg-type]
    assert busy_sess.adopted is True
    assert busy_sess.status == "busy"
    assert busy_sess.clear_calls == 0

    # 4. WarmSessionPool._adopt() on idle dirty-input tmux still clears leftover draft
    dirty_idle_sess = _FakeSession(busy=False, ready=False)
    WarmSessionPool._adopt(dirty_idle_sess)  # type: ignore[arg-type]
    assert dirty_idle_sess.adopted is True
    assert dirty_idle_sess.status == "idle"
    assert dirty_idle_sess.clear_calls == 1


def test_startup_hydration_preserves_real_kernel_and_falls_through_when_kernel_missing(
    isolated_db: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Self-audit regression: hydrated meta without agent_kernel never forces default kernel over agy."""
    s_svc: SessionOntologyService = isolated_db["session_svc"]
    conv_key = "feishu:cli_aba5fc84cff8dbcd:oc_agy_kernel"
    sid = "agy-real-session-1"

    s_svc.store.save(
        session_store_mod.SessionOntologyRecord(
            session_id=sid,
            agent_kernel="agy",
            origin="channel",
            lifecycle_state="running",
            cwd="/tmp/agy-project",
            employee_id="frago-developer",
        )
    )
    s_svc.upsert_channel_outbound_route(
        conv_key,
        channel="feishu:cli_aba5fc84cff8dbcd",
        reply_context={"chat_id": "oc_agy_kernel", "chat_type": "p2p", "secret_profile": "cli_aba5fc84cff8dbcd"},
        session_id=sid,
        employee_id="frago-developer",
        agent_kernel="agy",
    )

    svc = PrimaryAgentService()
    svc._pa_tmux_runner = _EmptyRunner([])
    svc._hydrate_channel_routes_from_store()

    kernel, cwd = pa_watcher._resolve_conv_transcript_target(svc, conv_key)
    assert kernel == "agy"
    assert cwd == "/tmp/agy-project"

    # Even if meta lacks agent_kernel, resolver MUST fall through rather than defaulting blindly
    svc._conv_session_meta[conv_key].pop("agent_kernel", None)
    monkeypatch.setattr(
        "frago.server.services.routing.channel_route_resolver.get_channel_route_resolver",
        lambda: SimpleNamespace(
            resolve=lambda _ch, _ck, _rc: SimpleNamespace(
                matched_by="chat_binding",
                agent_kernel="codex",
                cwd="/tmp/codex-cwd",
            )
        ),
    )
    kernel2, cwd2 = pa_watcher._resolve_conv_transcript_target(svc, conv_key)
    assert kernel2 == "codex"
    assert cwd2 == "/tmp/codex-cwd"
