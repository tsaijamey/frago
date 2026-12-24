"""Deterministic unit tests for WP-2 channel session rollover orchestration.

Covers AC-1 ~ AC-7 (PM-RELEASE-20261224-CHANNEL-ROLLOVER-1):
- Zero ``time.sleep``; strict temporary DB / dispatch / config isolation.
- Never touches host ``~/.frago/workbench/session-ontology.db``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from frago.agent_driver.tmux_session import TmuxStartupError, TurnResult
from frago.decision_inbox.service import DecisionInboxService
from frago.decision_inbox.store import DecisionInboxStore
from frago.init import config_manager
from frago.ontology.contracts import ActionContractError
from frago.server.services import (
    callback_inbox_dispatcher,
    pa_context_builder,
    pa_tmux_runner,
    workbench_handoff,
    workbench_queue,
)
from frago.server.services.primary import (
    delivery as pa_delivery,
)
from frago.server.services.primary import (
    lifecycle as pa_lifecycle,
)
from frago.server.services.primary import (
    rotation as pa_rotation,
)
from frago.server.services.primary import (
    watcher as pa_watcher,
)
from frago.server.services.primary_agent_service import PrimaryAgentService
from frago.server.services.routing import channel_route_resolver as resolver_mod
from frago.session import (
    agy_store,
    async_dispatch,
    codex_store,
    opencode_store,
)
from frago.session import (
    service as session_service_mod,
)
from frago.session import (
    store as session_store_mod,
)
from frago.session.adapters.kernel_adapters import ContextWatermarkSnapshot
from frago.session.unified_record import UnifiedRecord


@pytest.fixture()
def isolated_wp2_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Redirect session DB, async dispatch dir, config.json, and decision inbox to tmp_path."""
    frago_home = tmp_path / "frago_home"
    wb_dir = frago_home / "workbench"
    wb_dir.mkdir(parents=True, exist_ok=True)
    db_path = wb_dir / "session-ontology.db"
    cfg_path = frago_home / "config.json"
    cfg_path.write_text(json.dumps({"task_ingestion": {"enabled": True, "channels": []}}), encoding="utf-8")
    sessions_dir = frago_home / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    inbox_db = wb_dir / "decision-inbox.db"

    monkeypatch.setenv("FRAGO_HOME", str(frago_home))
    monkeypatch.setenv("FRAGO_SESSION_DB_PATH", str(db_path))
    monkeypatch.setenv("FRAGO_SESSION_DIR", str(sessions_dir))
    monkeypatch.setattr(config_manager, "CONFIG_PATH", cfg_path)
    session_store_mod.reset_default_session_store_cache()

    # Reset resolver cache so it reads tmp config.json
    resolver_mod._default_resolver = None

    # Isolate decision inbox singleton
    inbox_store = DecisionInboxStore(inbox_db)
    inbox_svc = DecisionInboxService(store=inbox_store)
    monkeypatch.setattr(
        "frago.decision_inbox.service.get_decision_inbox_service",
        lambda: inbox_svc,
    )

    # Isolate binding JSONs for claim-based kernels
    monkeypatch.setattr(agy_store, "get_app_data_dir", lambda: frago_home / "agy")
    monkeypatch.setattr(
        "frago.session.agy_store._binding_path",
        lambda: frago_home / "agy-sessions.json",
        raising=False,
    )

    # Isolate primary_agent_service CONFIG_FILE
    monkeypatch.setattr(
        "frago.server.services.primary_agent_service.CONFIG_FILE",
        cfg_path,
    )

    s_svc = session_service_mod.SessionOntologyService()
    yield {
        "tmp_path": tmp_path,
        "frago_home": frago_home,
        "db_path": db_path,
        "cfg_path": cfg_path,
        "sessions_dir": sessions_dir,
        "session_svc": s_svc,
        "inbox_svc": inbox_svc,
    }
    session_store_mod.reset_default_session_store_cache()
    resolver_mod._default_resolver = None


class _RecordingRunner:
    """Fake PaTmuxRunner supporting slot_key/generation and configurable failures."""

    def __init__(self, *, kernel: str = "coreagent") -> None:
        self.kernel = kernel
        self.runs: list[dict[str, Any]] = []
        self.evicted: list[str] = []
        self._coreagent_keys: set[str] = set()
        self._conv_active_slots: dict[str, str] = {}
        self._meta: dict[str, dict[str, Any]] = {}
        self.fail_next_exc: Exception | None = None
        self.next_result: TurnResult = TurnResult(text="ok", raw_delta="", status="ok", duration_ms=0)
        self.claimed_sid_on_run: str | None = None

    def active_slot_key(self, session_key: str | None) -> str:
        raw = str(session_key or "__fallback__")
        return self._conv_active_slots.get(raw, raw)

    def has_live_session(self, session_key: str | None, *, slot_key: str | None = None) -> bool:
        key = slot_key or self.active_slot_key(session_key)
        return key in self._meta

    def session(self, session_key: str | None) -> Any | None:
        _ = session_key
        return None

    def session_meta(self, session_key: str | None) -> dict[str, Any] | None:
        return self._meta.get(self.active_slot_key(session_key))

    def active_session_keys(self) -> list[str]:
        return list(self._conv_active_slots.keys())

    def evict(self, session_key: str | None, *, slot_key: str | None = None) -> bool:
        key = slot_key or self.active_slot_key(session_key)
        self.evicted.append(key)
        self._meta.pop(key, None)
        self._coreagent_keys.discard(key)
        if session_key and self._conv_active_slots.get(session_key) == key:
            self._conv_active_slots.pop(session_key, None)
        return True

    def run(
        self,
        session_key: str | None,
        prompt: str,
        *,
        bootstrap: str | None = None,
        on_ready: Any = None,
        agent_type: str | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        model: str | None = None,
        profile_id: str | None = None,
        employee_id: str | None = None,
        binding_fingerprint: str | None = None,
        slot_key: str | None = None,
        generation: int | None = None,
    ) -> TurnResult:
        logical = str(session_key or "__fallback__")
        eff_slot = slot_key or logical
        self.runs.append(
            {
                "conv_key": logical,
                "slot_key": eff_slot,
                "generation": generation,
                "prompt": prompt,
                "bootstrap": bootstrap,
                "agent_type": agent_type,
                "cwd": cwd,
                "env": env,
                "model": model,
                "profile_id": profile_id,
                "employee_id": employee_id,
                "binding_fingerprint": binding_fingerprint,
            }
        )
        if self.fail_next_exc is not None:
            exc = self.fail_next_exc
            self.fail_next_exc = None
            raise exc
        if on_ready is not None:
            on_ready(logical)
        eff_kernel = (agent_type or self.kernel).lower()
        sid = self.claimed_sid_on_run
        if not sid:
            if eff_kernel == "coreagent":
                sid = resolver_mod.core_session_id_for_conv(eff_slot)
            elif eff_kernel == "claude":
                from frago.agent_driver.drivers.claude import claude_session_uuid

                sid = claude_session_uuid(eff_slot)
        self._conv_active_slots[logical] = eff_slot
        self._meta[eff_slot] = {
            "conv_key": logical,
            "slot_key": eff_slot,
            "generation": generation or 1,
            "agent_kernel": eff_kernel,
            "session_id": sid,
            "core_sid": sid if eff_kernel == "coreagent" else None,
        }
        if eff_kernel == "coreagent":
            self._coreagent_keys.add(eff_slot)
        return self.next_result


def _make_svc(runner: _RecordingRunner) -> tuple[PrimaryAgentService, list[tuple[str, dict[str, Any]]]]:
    svc = PrimaryAgentService()
    svc._pa_tmux_runner = runner
    svc._build_bootstrap_prompt = lambda **kw: ("SYS_ENV", "route")  # type: ignore[method-assign]
    svc._record_warm_conv = lambda ck: None  # type: ignore[method-assign]
    delivered: list[tuple[str, dict[str, Any]]] = []

    async def _fake_deliver(text: str, route: dict[str, Any]) -> dict[str, Any]:
        delivered.append((text, dict(route)))
        return {"status": "ok", "advance_marker": True}

    async def _noop_idle(_key: str) -> None:
        return None

    async def _noop_flush(_key: str, **_kw: Any) -> bool:
        return False

    svc.deliver = _fake_deliver  # type: ignore[method-assign]
    svc._wait_until_truly_idle = _noop_idle  # type: ignore[method-assign]
    svc._flush_conv_delivery = _noop_flush  # type: ignore[method-assign]
    return svc, delivered


def _route_for(conv_key: str, kernel: str = "coreagent", *, model: str = "m1") -> resolver_mod.ResolvedChannelRoute:
    return resolver_mod.ResolvedChannelRoute(
        channel="feishu",
        conv_key=conv_key,
        employee_id="emp-a",
        agent_kernel=kernel,
        profile_id="p1",
        cwd="/tmp/repo",
        skills=[],
        env={"FRAGO_CONV_KEY": conv_key},
        model=model,
        kernel_profile_id="kp1",
        matched_by="conv_key",
        fingerprint="fp-1",
        business_context_block="",
    )


def _feishu_msg(
    conv_key: str,
    text: str,
    *,
    msg_id: str = "om_1",
    chat_type: str = "p2p",
    mentioned: bool = False,
) -> dict[str, Any]:
    return {
        "type": "user_message",
        "channel": "feishu",
        "conv_key": conv_key,
        "thread_id": conv_key,
        "msg_id": msg_id,
        "channel_message_id": msg_id,
        "prompt": text,
        "reply_context": {
            "channel": "feishu",
            "chat_id": conv_key.split(":")[-1],
            "chat_type": chat_type,
            "message_id": msg_id,
            "mentioned": mentioned,
        },
        "received_at": "2026-12-24 12:00:00",
    }


def _patch_route(monkeypatch: pytest.MonkeyPatch, conv_key: str, kernel: str = "coreagent") -> None:
    route = _route_for(conv_key, kernel)
    monkeypatch.setattr(
        resolver_mod,
        "get_channel_route_resolver",
        lambda: SimpleNamespace(resolve=lambda *_a, **_kw: route, reload=lambda *_a: None),
    )


def _seed_g1_session(s_svc: session_service_mod.SessionOntologyService, conv_key: str, *, kernel: str = "coreagent") -> str:
    sid = resolver_mod.core_session_id_for_conv(conv_key) if kernel == "coreagent" else f"{kernel}-g1-sid"
    s_svc.launch_agent_session(
        session_id=sid,
        agent_kernel_id=kernel,
        origin="channel",
        cwd="/tmp/repo",
        extra={"conv_key": conv_key, "slot_key": conv_key, "generation": 1},
    )
    s_svc.ensure_channel_conversation(
        conv_key,
        channel_id="feishu",
        chat_id=conv_key.split(":")[-1],
        chat_type="p2p",
        active_session_id=sid,
        agent_kernel=kernel,
    )
    return sid


def test_ac1_soft_steps_deferred_rollover_and_zero_llm_handoff(
    isolated_wp2_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-1: G1 越 soft_max_steps 无在途任务 -> 仅置 rollover_pending -> 下条消息前置切至 G2 并写入 handoff 关系。"""
    s_svc: session_service_mod.SessionOntologyService = isolated_wp2_env["session_svc"]
    conv_key = "feishu:p2p:ou_ac1"
    g1_sid = _seed_g1_session(s_svc, conv_key)
    _patch_route(monkeypatch, conv_key, "coreagent")

    # 模拟真实水位 probe 返回 assistant_steps=60
    monkeypatch.setattr(
        "frago.session.adapters.kernel_adapters.probe_context_watermark",
        lambda _fam, _sid, path=None: ContextWatermarkSnapshot(
            user_turns=12,
            assistant_steps=60,
            tool_calls=18,
            context_tokens=90_000,
            context_window=200_000,
            context_ratio=0.45,
            degraded=False,
        ),
    )

    runner = _RecordingRunner(kernel="coreagent")
    svc, _delivered = _make_svc(runner)

    # Round 1: G1 finishes and Phase A ONLY sets rollover_pending (does NOT spawn G2!)
    asyncio.run(svc._dispatch_group_tmux(conv_key, [_feishu_msg(conv_key, "第一轮", msg_id="om_1")]))
    assert len(runner.runs) == 1
    assert runner.runs[0]["slot_key"] == conv_key
    assert runner.runs[0]["generation"] == 1
    row_after_g1 = s_svc.get_channel_conversation(conv_key)
    assert row_after_g1 is not None
    assert row_after_g1["state"] == "rollover_pending"
    assert row_after_g1["active_generation"] == 1
    assert row_after_g1["slot_key"] == conv_key

    # Confirm watermark synced to session_state
    g1_rec = s_svc.get_session(g1_sid)
    assert g1_rec is not None
    assert g1_rec.assistant_steps == 60
    assert g1_rec.context_tokens == 90_000

    # Round 2: next inbound message executes Phase B rollover to G2#g2 with zero-LLM handoff in single turn
    monkeypatch.setattr(
        "frago.session.adapters.kernel_adapters.probe_context_watermark",
        lambda _fam, _sid, path=None: ContextWatermarkSnapshot(
            user_turns=1, assistant_steps=1, context_tokens=2_000, context_window=200_000, context_ratio=0.01
        ),
    )
    asyncio.run(svc._dispatch_group_tmux(conv_key, [_feishu_msg(conv_key, "继续刚才的", msg_id="om_2")]))
    assert len(runner.runs) == 2
    g2_run = runner.runs[1]
    assert g2_run["slot_key"] == f"{conv_key}#g2"
    assert g2_run["generation"] == 2
    assert g2_run["bootstrap"] is not None
    assert "前情衔接" in g2_run["bootstrap"]
    assert "已接手" not in g2_run["bootstrap"]
    assert "请停下" not in g2_run["bootstrap"]
    assert len(g2_run["bootstrap"]) <= 12_500

    row_after_g2 = s_svc.get_channel_conversation(conv_key)
    assert row_after_g2 is not None
    assert row_after_g2["state"] == "active"
    assert row_after_g2["active_generation"] == 2
    assert row_after_g2["slot_key"] == f"{conv_key}#g2"
    g2_sid = row_after_g2["active_session_id"]
    assert g2_sid and g2_sid != g1_sid

    rel = s_svc.store.get_relation(g2_sid)
    assert rel is not None
    assert rel["kind"] == "handoff"
    assert rel["parent"] == g1_sid
    raw_rel = s_svc.store._get_conn().execute(
        "SELECT note FROM session_relations WHERE child_session_id = ?",
        (g2_sid,),
    ).fetchone()
    assert raw_rel is not None and "auto_rollover" in str(raw_rel[0])

    gens = s_svc.get_channel_conversation_generations(conv_key)
    assert len(gens) == 2
    assert gens[0]["superseded_by"] == g2_sid
    assert gens[1]["handoff_id"] is not None
    art = json.loads(gens[1]["handoff_artifact_json"])
    assert art["llm_calls"] == 0
    assert art["char_count"] <= 12_000


def test_ac2_context_watermark_degraded_model_cooldown_and_idle_boundary() -> None:
    """AC-2: 8 轮但 context_tokens>=180k 触发水位切代；未知模型不除零；新代 <3 步冷却防震荡；6h 静默边界。"""
    # 8 turns, high token watermark
    ev = pa_rotation.evaluate_rollover_policy(
        watermark=ContextWatermarkSnapshot(
            user_turns=8,
            assistant_steps=8,
            context_tokens=185_000,
            context_window=1_000_000,
            context_ratio=0.185,
            degraded=False,
        ),
        now_ts=1_000_000.0,
    )
    assert ev.action == "pending"
    assert ev.tier == "soft"
    assert ev.reason == "context_watermark"

    # Unknown model (degraded=True, context_window=None, context_ratio=None) -> no division by zero
    ev_deg_ok = pa_rotation.evaluate_rollover_policy(
        watermark=ContextWatermarkSnapshot(
            user_turns=5,
            assistant_steps=10,
            context_tokens=50_000,
            context_window=None,
            context_ratio=None,
            degraded=True,
        ),
        now_ts=1_000_000.0,
    )
    assert ev_deg_ok.action == "none"

    ev_deg_steps = pa_rotation.evaluate_rollover_policy(
        watermark=ContextWatermarkSnapshot(
            user_turns=5,
            assistant_steps=62,
            context_tokens=0,
            context_window=None,
            context_ratio=None,
            degraded=True,
        ),
        now_ts=1_000_000.0,
    )
    assert ev_deg_steps.action == "pending"
    assert ev_deg_steps.reason == "soft_steps"

    # Anti-oscillation cooldown: assistant_steps=2 (<3) blocks soft watermark trigger
    ev_cool = pa_rotation.evaluate_rollover_policy(
        watermark=ContextWatermarkSnapshot(
            user_turns=30,
            assistant_steps=2,
            context_tokens=200_000,
            context_window=400_000,
            context_ratio=0.50,
            degraded=False,
        ),
        now_ts=1_000_000.0,
    )
    assert ev_cool.action == "none"
    assert ev_cool.reason == "cooldown"

    # Hard ceiling overrides cooldown and active tasks
    ev_hard = pa_rotation.evaluate_rollover_policy(
        watermark=ContextWatermarkSnapshot(
            user_turns=2,
            assistant_steps=2,
            context_tokens=330_000,
            context_window=400_000,
            context_ratio=0.825,
            degraded=False,
        ),
        has_active_dispatches=True,
        has_pending_decisions=True,
        now_ts=1_000_000.0,
    )
    assert ev_hard.action == "pending"
    assert ev_hard.tier == "hard"

    # Axis 3: long idle >= 6h (21,600s) with >=15 steps
    ev_idle = pa_rotation.evaluate_rollover_policy(
        watermark=ContextWatermarkSnapshot(
            user_turns=6,
            assistant_steps=16,
            context_tokens=20_000,
            context_window=None,
            context_ratio=None,
            degraded=True,
        ),
        last_user_activity_at=1_000_000.0 - 21_700.0,
        now_ts=1_000_000.0,
    )
    assert ev_idle.action == "pending"
    assert ev_idle.reason == "idle_boundary"


def test_ac3_soft_threshold_defers_on_active_dispatch_or_pending_decision(
    isolated_wp2_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-3: 越软阈值但有活跃 AsyncDispatchJob 或待决决策卡 -> 暂缓保持 active；收口后再置 rollover_pending。"""
    s_svc: session_service_mod.SessionOntologyService = isolated_wp2_env["session_svc"]
    inbox_svc: DecisionInboxService = isolated_wp2_env["inbox_svc"]
    conv_key = "feishu:p2p:ou_ac3"
    g1_sid = _seed_g1_session(s_svc, conv_key)

    wm_high = ContextWatermarkSnapshot(
        user_turns=15, assistant_steps=65, context_tokens=100_000, context_window=500_000, context_ratio=0.20
    )
    monkeypatch.setattr(
        "frago.session.adapters.kernel_adapters.probe_context_watermark",
        lambda _fam, _sid, path=None: wm_high,
    )

    # Save an active async dispatch job owned by g1_sid
    job = async_dispatch.AsyncDispatchJob(
        job_id="disp-ac3-active",
        kind="worker",
        mode="new",
        caller_session_id=g1_sid,
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id="worker-ac3",
        target_name="worker-ac3",
        employee_id=None,
        agent="coreagent",
        cwd="/tmp",
        prompt="work",
        task_summary="work",
        status="running",
        caller_conv_key=conv_key,
    )
    async_dispatch.save_dispatch_job(job)

    svc, _ = _make_svc(_RecordingRunner())
    ev1 = pa_rotation.evaluate_post_turn_rollover(
        svc, conv_key, session_id=g1_sid, slot_key=conv_key, agent_kernel="coreagent", channel="feishu"
    )
    assert ev1 is not None and ev1.action == "defer" and ev1.deferred_by == "active_dispatch"
    assert s_svc.get_channel_conversation(conv_key)["state"] == "active"

    # Mark dispatch finished, add pending decision card -> still deferred
    job.status = "completed"
    job.delivery_state = "delivered"
    async_dispatch.save_dispatch_job(job)

    inbox_item = inbox_svc.register_channel_card(
        card={
            "type": "single-choice",
            "question": "怎么处理？",
            "options": [
                {"key": "A", "label": "继续", "effect": "保持当前方案"},
                {"key": "B", "label": "回退", "effect": "恢复上一版本"},
            ],
        },
        conv_key=conv_key,
        channel="feishu",
        session_id=g1_sid,
    )
    ev2 = pa_rotation.evaluate_post_turn_rollover(
        svc, conv_key, session_id=g1_sid, slot_key=conv_key, agent_kernel="coreagent", channel="feishu"
    )
    assert ev2 is not None and ev2.action == "defer" and ev2.deferred_by == "pending_decision"
    assert s_svc.get_channel_conversation(conv_key)["state"] == "active"

    # Resolve decision card -> now transitions to rollover_pending
    inbox_svc.resolve(inbox_item["proposal_id"], choice="A", actor="human")
    ev3 = pa_rotation.evaluate_post_turn_rollover(
        svc, conv_key, session_id=g1_sid, slot_key=conv_key, agent_kernel="coreagent", channel="feishu"
    )
    assert ev3 is not None and ev3.action == "pending" and ev3.reason == "soft_steps"
    assert s_svc.get_channel_conversation(conv_key)["state"] == "rollover_pending"


def test_ac4_hard_rollover_callback_redirect_orphan_exempt_and_claim_backfill(
    isolated_wp2_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-4: 硬上限强切后旧代在途回调自动重定向至活跃继任代（含 redirected_from），孤儿回收器不误杀。"""
    s_svc: session_service_mod.SessionOntologyService = isolated_wp2_env["session_svc"]
    conv_key = "feishu:p2p:ou_ac4"
    g1_sid = _seed_g1_session(s_svc, conv_key, kernel="agy")

    # Simulate pending-claim G2 (claim-based kernel agy)
    g2_slot = f"{conv_key}#g2"
    s_svc.rollover_channel_session(
        conv_key=conv_key,
        from_session_id=g1_sid,
        from_generation=1,
        to_generation=2,
        slot_key=g2_slot,
        carry_handoff_context=True,
        reason="hard_steps",
        trigger_tier="hard",
        old_turn_drained=True,
        has_active_dispatches=True,
        has_pending_decisions=False,
        agent_kernel="agy",
        to_session_id=None,
    )
    pending_res = async_dispatch.resolve_effective_callback_target(g1_sid)
    assert pending_res["pending_claim"] is True
    assert pending_res["slot_key"] == g2_slot

    # Claim completes -> sync_claimed_target_session_id atomically backfills real G2 session_id
    g2_sid = "agy-real-g2-uuid"
    async_dispatch.sync_claimed_target_session_id(g2_slot, g2_sid, agent_type="agy", cwd="/tmp")
    res_g2 = async_dispatch.resolve_effective_callback_target(g1_sid)
    assert res_g2["pending_claim"] is False
    assert res_g2["target_session_id"] == g2_sid
    assert res_g2["redirected_from"] == g1_sid

    # Roll over G2 -> G3 to test multi-hop chain walk
    g3_slot = f"{conv_key}#g3"
    g3_sid = "agy-real-g3-uuid"
    s_svc.rollover_channel_session(
        conv_key=conv_key,
        from_session_id=g2_sid,
        from_generation=2,
        to_generation=3,
        slot_key=g3_slot,
        carry_handoff_context=True,
        reason="hard_steps",
        trigger_tier="hard",
        old_turn_drained=True,
        has_active_dispatches=True,
        has_pending_decisions=False,
        agent_kernel="agy",
        to_session_id=g3_sid,
    )
    res_g3 = async_dispatch.resolve_effective_callback_target(g1_sid)
    assert res_g3["target_session_id"] == g3_sid
    assert res_g3["redirected_from"] == g1_sid

    # Orphan reconciler sees stale delivering/queued job pointing at dead G1 -> redirects to G3, NEVER reaps!
    job = async_dispatch.AsyncDispatchJob(
        job_id="disp-ac4-orphan",
        kind="worker",
        mode="new",
        caller_session_id=g1_sid,
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id="worker-ac4",
        target_name="worker-ac4",
        employee_id=None,
        agent="coreagent",
        cwd="/tmp",
        prompt="work",
        task_summary="finish task",
        status="delivering",
        delivery_state="queued",
        wait_disposition="caller_unreachable",
        unreachable_since="2020-01-01T00:00:00Z",
        unreachable_scan_count=5,
        worker_finished_at="2020-01-01T00:00:00Z",
        output="done",
        caller_conv_key=conv_key,
    )
    async_dispatch.save_dispatch_job(job)

    monkeypatch.setattr(
        async_dispatch,
        "compute_caller_wait_disposition",
        lambda sid: ("session_busy", True, False) if sid == g3_sid else ("caller_unreachable", False, True),
    )
    reconcile_summary = async_dispatch.reconcile_callback_ledger_and_orphans(trigger="test")
    assert "disp-ac4-orphan" not in reconcile_summary["reaped_type_b"]
    assert "disp-ac4-orphan" in reconcile_summary.get("redirected", [])

    reloaded = async_dispatch.load_dispatch_job("disp-ac4-orphan")
    assert reloaded is not None
    assert reloaded.caller_session_id == g3_sid
    assert reloaded.redirected_from == g1_sid
    assert reloaded.status != "failed"
    envelope = async_dispatch.format_callback_prompt(reloaded)
    assert f'redirected_from="{g1_sid}"' in envelope

    # callback_inbox_dispatcher also redirects directly from G1 -> G3 and injects redirected_from
    job2 = async_dispatch.AsyncDispatchJob(
        job_id="disp-ac4-inbox",
        kind="worker",
        mode="new",
        caller_session_id=g1_sid,
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id="worker-ac4-2",
        target_name="worker-ac4-2",
        employee_id=None,
        agent="coreagent",
        cwd="/tmp",
        prompt="work2",
        task_summary="finish task 2",
        status="delivering",
        delivery_state="queued",
        worker_finished_at="2020-01-01T00:00:00Z",
        output="done2",
    )
    async_dispatch.save_dispatch_job(job2)
    sent_payloads: list[tuple[str, str]] = []
    monkeypatch.setattr(callback_inbox_dispatcher, "callback_inbox_blocked_reason", lambda *_a, **_kw: None)
    monkeypatch.setattr(workbench_queue, "list_queue", lambda _sid: [])
    monkeypatch.setattr(
        workbench_queue,
        "_send_prompt",
        lambda sid, prompt, _cwd: sent_payloads.append((sid, prompt)) or True,
    )
    outcome = callback_inbox_dispatcher.try_deliver_callback_inbox(g1_sid, debounce_ms=0)
    assert outcome["delivered"] is True
    assert sent_payloads
    assert sent_payloads[0][0] == g3_sid
    assert f'redirected_from="{g1_sid}"' in sent_payloads[0][1]

    # Cycle protection check on superseded_by
    s_svc.store._get_conn().execute(
        "UPDATE channel_conversation_generations SET superseded_by = ? WHERE conv_key = ? AND generation = 3",
        (g1_sid, conv_key),
    )
    cyc = async_dispatch.resolve_effective_callback_target(g1_sid)
    assert cyc["target_session_id"] in {g1_sid, g2_sid, g3_sid}


def test_ac5_restart_recovers_rollover_pending_and_delivered_marker(
    isolated_wp2_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-5: 清空内存重建 PrimaryAgentService 后，rollover_pending 与 last_delivered_turn_marker 从 SQLite 完整恢复。"""
    s_svc: session_service_mod.SessionOntologyService = isolated_wp2_env["session_svc"]
    conv_key = "feishu:p2p:ou_ac5"
    g1_sid = _seed_g1_session(s_svc, conv_key)
    _patch_route(monkeypatch, conv_key, "coreagent")

    s_svc.mark_channel_rollover_pending(conv_key, reason="soft:soft_steps", active_session_id=g1_sid)
    s_svc.update_channel_delivery_receipt(conv_key, session_id=g1_sid, turn_marker="marker-already-sent")

    # Simulate fresh process restart with empty memory maps
    fresh_runner = _RecordingRunner(kernel="coreagent")
    fresh_svc, _ = _make_svc(fresh_runner)
    fresh_svc._conv_route_cache[conv_key] = {
        "channel": "feishu",
        "conv_key": conv_key,
        "session_id": g1_sid,
        "reply_context": {"chat_id": "ou_ac5", "chat_type": "p2p", "message_id": "om_old"},
    }
    fresh_svc._watch_poll = lambda _ck, _since: (  # type: ignore[method-assign]
        10.0,
        SimpleNamespace(done=True, final_text="duplicate", last_uuid="marker-already-sent", tool_decision_cards=[]),
    )
    delivered_count = 0

    async def _count_deliver(_text: str, _route: dict[str, Any]) -> dict[str, Any]:
        nonlocal delivered_count
        delivered_count += 1
        return {"status": "ok", "advance_marker": True}

    fresh_svc.deliver = _count_deliver  # type: ignore[method-assign]
    flushed = asyncio.run(pa_watcher.flush_conv_delivery(fresh_svc, conv_key, bypass_mtime_cache=True))
    assert flushed is False
    assert delivered_count == 0
    assert fresh_svc._last_delivered_marker[(conv_key, g1_sid)] == "marker-already-sent"

    # Next inbound message sees persisted rollover_pending and rolls to G2
    monkeypatch.setattr(
        "frago.session.adapters.kernel_adapters.probe_context_watermark",
        lambda _fam, _sid, path=None: ContextWatermarkSnapshot(assistant_steps=1, degraded=True),
    )
    asyncio.run(fresh_svc._dispatch_group_tmux(conv_key, [_feishu_msg(conv_key, "重启后消息", msg_id="om_new")]))
    assert fresh_runner.runs[0]["slot_key"] == f"{conv_key}#g2"
    assert fresh_runner.runs[0]["generation"] == 2
    assert s_svc.get_channel_conversation(conv_key)["state"] == "active"


def test_ac6_g2_startup_failure_preserves_artifact_for_idempotent_retry(
    isolated_wp2_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-6: 模拟 G2 启动失败 -> SessionHandoffArtifact 不丢，下次入站幂等续切成功。"""
    s_svc: session_service_mod.SessionOntologyService = isolated_wp2_env["session_svc"]
    conv_key = "feishu:p2p:ou_ac6"
    g1_sid = _seed_g1_session(s_svc, conv_key)
    _patch_route(monkeypatch, conv_key, "coreagent")
    s_svc.mark_channel_rollover_pending(conv_key, reason="soft:soft_steps", active_session_id=g1_sid)

    runner = _RecordingRunner(kernel="coreagent")
    runner.fail_next_exc = TmuxStartupError("mock startup failure", tail="429 rate limit")
    svc, delivered = _make_svc(runner)

    # First attempt fails on G2 launch
    asyncio.run(svc._dispatch_group_tmux(conv_key, [_feishu_msg(conv_key, "触发切代", msg_id="om_fail")]))
    row_mid = s_svc.get_channel_conversation(conv_key)
    assert row_mid is not None
    assert row_mid["state"] == "rolling_over"
    assert row_mid["active_generation"] == 1
    gens_mid = s_svc.get_channel_conversation_generations(conv_key)
    assert len(gens_mid) == 2
    first_artifact = json.loads(gens_mid[1]["handoff_artifact_json"])
    assert first_artifact["handoff_id"]
    assert len(delivered) == 1  # restrained failure notice once

    # Second attempt succeeds and reuses the exact persisted artifact
    monkeypatch.setattr(
        "frago.session.adapters.kernel_adapters.probe_context_watermark",
        lambda _fam, _sid, path=None: ContextWatermarkSnapshot(assistant_steps=1, degraded=True),
    )
    asyncio.run(svc._dispatch_group_tmux(conv_key, [_feishu_msg(conv_key, "重试消息", msg_id="om_retry")]))
    assert runner.runs[-1]["slot_key"] == f"{conv_key}#g2"
    assert runner.runs[-1]["generation"] == 2
    assert first_artifact["content"] in (runner.runs[-1]["bootstrap"] or "")

    row_ok = s_svc.get_channel_conversation(conv_key)
    assert row_ok is not None
    assert row_ok["state"] == "active"
    assert row_ok["active_generation"] == 2
    gens_ok = s_svc.get_channel_conversation_generations(conv_key)
    assert gens_ok[1]["handoff_id"] == first_artifact["handoff_id"]


def test_ac7_slash_commands_word_boundary_group_gate_and_five_kernels(
    isolated_wp2_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-7: /new 与 /handoff 词边界防误触、标准文案、带正文直答、在途补句、群聊门禁及五内核滚动 + 无盲敲 /compact。"""
    # 1. Word boundary & group gate parsing
    assert pa_rotation.parse_explicit_rollover_command([_feishu_msg("feishu:p2p:u", "看下 /new 接口")]) is None
    assert pa_rotation.parse_explicit_rollover_command([_feishu_msg("feishu:p2p:u", "https://a.com/new")]) is None
    assert pa_rotation.parse_explicit_rollover_command([_feishu_msg("feishu:p2p:u", "/newtask")]) is None
    assert pa_rotation.parse_explicit_rollover_command([_feishu_msg("feishu:p2p:u", "/handoff_now")]) is None
    assert pa_rotation.parse_explicit_rollover_command([_feishu_msg("feishu:group:g", "/new", chat_type="group", mentioned=False)]) is None
    cmd_grp = pa_rotation.parse_explicit_rollover_command([_feishu_msg("feishu:group:g", "/new", chat_type="group", mentioned=True)])
    assert cmd_grp is not None and cmd_grp.kind == "new" and cmd_grp.body == ""
    cmd_at = pa_rotation.parse_explicit_rollover_command([_feishu_msg("feishu:group:g", '<at user_id="ou_b">Bot</at> /handoff 接着聊', chat_type="group")])
    assert cmd_at is not None and cmd_at.kind == "handoff" and cmd_at.body == "接着聊"

    s_svc: session_service_mod.SessionOntologyService = isolated_wp2_env["session_svc"]
    conv_key = "feishu:p2p:ou_ac7"
    g1_sid = _seed_g1_session(s_svc, conv_key)
    _patch_route(monkeypatch, conv_key, "coreagent")
    runner = _RecordingRunner(kernel="coreagent")
    svc, delivered = _make_svc(runner)

    # 2. Bare /new with active dispatch appends exact suffix and makes ZERO LLM calls
    async_dispatch.save_dispatch_job(
        async_dispatch.AsyncDispatchJob(
            job_id="disp-ac7-bg",
            kind="worker",
            mode="new",
            caller_session_id=g1_sid,
            caller_employee_id=None,
            caller_cwd="/tmp",
            target_session_id="worker-ac7",
            target_name="worker-ac7",
            employee_id=None,
            agent="coreagent",
            cwd="/tmp",
            prompt="bg",
            task_summary="bg",
            status="running",
            caller_conv_key=conv_key,
        )
    )
    asyncio.run(svc._dispatch_group_tmux(conv_key, [_feishu_msg(conv_key, "/new", msg_id="om_new")]))
    assert runner.runs == []
    assert delivered[-1][0] == "已开启全新对话，不带入前情，直接发新任务即可。进行中的后台任务完成后会自动回到这里汇报。"
    row2 = s_svc.get_channel_conversation(conv_key)
    assert row2["active_generation"] == 2
    assert s_svc.get_channel_conversation_generations(conv_key)[1]["carry_handoff_context"] == 0

    # 3. Bare /handoff (no active dispatch after completing bg job)
    bg_job = async_dispatch.load_dispatch_job("disp-ac7-bg")
    bg_job.status = "completed"
    bg_job.delivery_state = "delivered"
    async_dispatch.save_dispatch_job(bg_job)
    asyncio.run(svc._dispatch_group_tmux(conv_key, [_feishu_msg(conv_key, "/handoff", msg_id="om_ho")]))
    assert runner.runs == []
    assert delivered[-1][0] == "已轻装换场并保留核心前情，继续聊就行。"
    assert s_svc.get_channel_conversation(conv_key)["active_generation"] == 3

    # 4. /handoff with body rolls over and answers directly in single turn (no extra confirmation bubble)
    pre_deliv = len(delivered)
    monkeypatch.setattr(
        "frago.session.adapters.kernel_adapters.probe_context_watermark",
        lambda _fam, _sid, path=None: ContextWatermarkSnapshot(assistant_steps=1, degraded=True),
    )
    asyncio.run(svc._dispatch_group_tmux(conv_key, [_feishu_msg(conv_key, "/handoff 接着核对报价单", msg_id="om_hb")]))
    assert len(runner.runs) == 1
    assert "接着核对报价单" in runner.runs[0]["prompt"]
    assert runner.runs[0]["slot_key"] == f"{conv_key}#g4"
    assert len(delivered) == pre_deliv  # no extra confirmation bubble

    # 5. All five kernels get distinct G1 vs G2 slot_keys & no blind /compact
    monkeypatch.setattr(agy_store, "get_binding", lambda k: f"agy-id:{k}" if "#g" in k else "agy-id:g1")
    monkeypatch.setattr(codex_store, "get_binding", lambda k: f"codex-id:{k}" if "#g" in k else "codex-id:g1")
    monkeypatch.setattr(opencode_store, "get_binding", lambda k: f"oc-id:{k}" if "#g" in k else "oc-id:g1")
    for k in ("coreagent", "claude", "agy", "codex", "opencode"):
        sid1 = resolver_mod.session_id_for_conv_kernel(conv_key, k, slot_key=conv_key)
        sid2 = resolver_mod.session_id_for_conv_kernel(conv_key, k, slot_key=f"{conv_key}#g2")
        assert sid1 != sid2

    # Refuse blind /compact in PaTmuxRunner for non-claude kernels
    sent_texts: list[str] = []

    class _FakePool:
        def peek(self, _k: str) -> Any:
            return SimpleNamespace(
                driver=SimpleNamespace(agent_type="agy"),
                tmux_name="frago-test",
                send_text=lambda t: sent_texts.append(t),
                send_keys=lambda *_a: None,
            )

    real_runner = pa_tmux_runner.PaTmuxRunner(pool=_FakePool(), cwd="/tmp", agent_type="agy")
    assert real_runner.compact(conv_key) is False
    assert sent_texts == []


def test_compose_channel_handoff_budget_cap_and_context_builder_and_delivery_guard(
    isolated_wp2_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证零 LLM 交接 <=12,000 字符封顶、pa_context_builder 不读 settings.json、delivery Ring 3 护栏与 lifecycle pop_conv_markers。"""
    big_records = [
        UnifiedRecord(
            id=f"u{i}",
            session_id="s1",
            group_id=None,
            seq=i,
            ts=1798090000000 + i * 1000,
            kind="user.say",
            payload={"text": f"需求{i} [Image #{i}] " + ("长文本" * 800)},
        )
        for i in range(6)
    ] + [
        UnifiedRecord(
            id="t1",
            session_id="s1",
            group_id="g1",
            seq=10,
            ts=1798090010000,
            kind="tool.call",
            payload={"tool_family": "file-write", "args": {"file_path": "/repo/a.py"}},
        ),
        UnifiedRecord(
            id="a1",
            session_id="s1",
            group_id="g1",
            seq=11,
            ts=1798090011000,
            kind="agent.say",
            payload={"text": "回复内容" * 1000},
        ),
    ]
    art = workbench_handoff.compose_channel_handoff(
        "s1",
        conv_key="feishu:p2p:ou_b",
        generation_from=1,
        generation_to=2,
        core_constraints=["严禁改动生产库"],
        recent_conclusions=["已完成第一步核查"],
        pending_decisions=[{"proposal_id": "dec-1", "question": "是否合并？", "status": "pending"}],
        records=big_records,
    )
    assert art["llm_calls"] == 0
    assert art["char_count"] <= 12_000
    assert len(art["content"]) <= 12_000
    assert "严禁改动生产库" in art["content"]
    assert "frago session show s1 --steps" in art["content"]
    assert "[Image #" not in art["content"]
    assert "已接手" not in art["content"]
    assert "请停下" not in art["content"]

    # pa_context_builder: explicit model_id, no ~/.claude/settings.json read, no legacy cross-channel replay
    monkeypatch.setattr(
        pa_context_builder,
        "_build_conversation_history",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("legacy cross-channel history must not be called")),
    )
    boot, _ = pa_context_builder.build_bootstrap(0, create_reason="fresh_start", model_id="custom-route-model")
    assert "custom-route-model" in boot

    # delivery.py Ring 3 guard blocks mismatched source_channel_id & strips local .frago path
    svc = PrimaryAgentService()
    monkeypatch.setattr(svc._lifecycle, "deliver", lambda *_a, **_kw: {"status": "ok"})
    bad = asyncio.run(
        pa_delivery.deliver(
            svc,
            "hello",
            {
                "channel": "slack",
                "source_channel_id": "feishu",
                "conv_key": "feishu:p2p:ou_x",
                "msg_id": "om_bad",
            },
        )
    )
    assert bad["status"] == "error" and bad["reason"] == "ontology_guard_rejected"

    # Contract guard on rollover_channel_session rejects llm_calls != 0 and oversized handoff
    s_svc = isolated_wp2_env["session_svc"]
    with pytest.raises(ActionContractError):
        s_svc.rollover_channel_session(
            conv_key="feishu:p2p:ou_c",
            from_session_id="s1",
            from_generation=1,
            to_generation=2,
            slot_key="feishu:p2p:ou_c#g2",
            carry_handoff_context=True,
            reason="soft_steps",
            trigger_tier="soft",
            old_turn_drained=True,
            has_active_dispatches=False,
            has_pending_decisions=False,
            llm_calls=1,
        )
    with pytest.raises(ActionContractError):
        s_svc.rollover_channel_session(
            conv_key="feishu:p2p:ou_c",
            from_session_id="s1",
            from_generation=1,
            to_generation=2,
            slot_key="feishu:p2p:ou_c#g2",
            carry_handoff_context=True,
            reason="soft_steps",
            trigger_tier="soft",
            old_turn_drained=True,
            has_active_dispatches=True,
            has_pending_decisions=False,
        )

    # lifecycle.evict_idle_sessions closes WP-0 leftover (clears tuple keys via pop_conv_markers)
    class _EvictPool:
        def evict_idle(self, _fn: Any, _t: float) -> list[str]:
            return ["feishu:p2p:ou_evict"]

    ev_svc = PrimaryAgentService()
    ev_svc._pa_tmux_runner = SimpleNamespace(_pool=_EvictPool(), _coreagent_keys=set())
    ev_svc._last_delivered_marker[("feishu:p2p:ou_evict", "sid-1")] = "m1"
    ev_svc._last_delivered_marker["feishu:p2p:ou_evict"] = "m0"
    ev_svc._last_delivered_marker[("feishu:p2p:ou_keep", "sid-2")] = "m2"
    asyncio.run(pa_lifecycle.evict_idle_sessions(ev_svc))
    assert ("feishu:p2p:ou_evict", "sid-1") not in ev_svc._last_delivered_marker
    assert "feishu:p2p:ou_evict" not in ev_svc._last_delivered_marker
    assert ("feishu:p2p:ou_keep", "sid-2") in ev_svc._last_delivered_marker
