"""PM-RELEASE-20261229-RIGHT-ASIDE-DECISIONS-S2 阶段二后端 5 项滞留与性能根因专项回归测试。

逐项覆盖：
1. 真源本体契约与运行时常量校验（frago.json 完整性、SessionLifecycleState 广播字段、enqueue_or_dispatch_next_task 与 reconcile_session_projections 契约）；
2. (1) 秒级释放注入锁（cross_process_inject_guard 在 on_submitted 确认落盘后立即释放，不横跨 180s 同步等待）+ send_to_session 超时/异常落盘自检不跳缓存失效、状态推进与广播；
3. (2) 会话列表缓存原地运行态覆写（带单调代次防在途慢任务回写旧快照）+ WorkbenchStreamBridge 后台线程经 call_soon_threadsafe 触发事件循环刷新；
4. (3) session_updated 轻量权威状态广播全字段契约（session_reply / session_interrupt_reply / session_reply_recorded / session_card_created）与向后兼容；
5. (4) 本体 Tier-1 压制口径统一（_session_needs_decision 与 _reconcile_sessions_core 均以 status == running 严格压制 need_decision）；
6. (5) list_dispatch_jobs(active_only=True) 消除万级文件扫盘瓶颈（O(活跃数) v2 索引读取、增量维护、全形态覆盖、严格只读零写盘与外部写盘自愈回退）。
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.agent_driver.pool import WarmSessionPool
from frago.agent_driver.tmux_session import TurnResult
from frago.decision_inbox import get_decision_inbox_service
from frago.ontology import (
    SESSION_UPDATED_REASONS,
    SESSION_UPDATED_RUNTIME_FIELDS,
    OntologyIntrospector,
)
from frago.server import websocket as ws_mod
from frago.server.routes import workbench as workbench_route
from frago.server.services import (
    channel_card_coordinator,
    coreagent_runner,
    decision_send_guard,
    session_send,
    workbench_queue,
    workbench_today,
)
from frago.server.services.workbench_stream_bridge import WorkbenchStreamBridge
from frago.session import async_dispatch, record_reader
from frago.session.async_dispatch import AsyncDispatchJob
from frago.session.service import SessionOntologyService
from frago.session.store import SessionOntologyStore
from frago.session.unified_record import UnifiedRecord


def _card_json(question: str = "确认发布？", *, why: str = "待拍板") -> str:
    return json.dumps(
        {
            "frago_ui_component": "decision-card",
            "component_type": "single-choice",
            "data": {
                "type": "single-choice",
                "question": question,
                "why": why,
                "options": [
                    {
                        "key": "A",
                        "label": "方案 A",
                        "effect": "按方案 A 执行",
                        "recommended": True,
                        "reversible": True,
                    },
                    {
                        "key": "B",
                        "label": "方案 B",
                        "effect": "按方案 B 执行",
                        "recommended": False,
                        "reversible": False,
                    },
                ],
            },
        },
        ensure_ascii=False,
    )


def _rec(
    sid: str,
    rec_id: str,
    seq: int,
    kind: str,
    payload: dict[str, Any],
    *,
    ts_ms: int,
) -> UnifiedRecord:
    return UnifiedRecord(
        id=rec_id,
        session_id=sid,
        group_id=f"g-{seq}",
        seq=seq,
        ts=ts_ms,
        kind=kind,  # type: ignore[arg-type]
        agent_path=[],
        payload=payload,
        raw_available=True,
    )


@pytest.fixture
def clean_stage2_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    inbox_dir = tmp_path / "decision-inbox"
    monkeypatch.setenv("FRAGO_DECISION_INBOX_DIR", str(inbox_dir))
    monkeypatch.setattr(workbench_today, "list_picked", lambda: {})
    monkeypatch.setattr(workbench_queue, "queue_dir", lambda sid: tmp_path / "queues" / sid)
    workbench_route.reset_session_rows_patch_state()
    decision_send_guard.reset_decision_send_guard_state()
    workbench_queue.reset_runtime_state()
    yield tmp_path
    workbench_route.reset_session_rows_patch_state()
    decision_send_guard.reset_decision_send_guard_state()
    workbench_queue.reset_runtime_state()


class TestStage2OntologyContracts:
    """真源本体 frago.json 阶段二契约与运行时常量一致性核验。"""

    def test_stage2_ontology_schema_and_runtime_constants(self) -> None:
        insp = OntologyIntrospector()
        assert insp.validate_schema_integrity() == []

        lifecycle_spec = insp.get_domain_class("SessionLifecycleState")
        assert lifecycle_spec is not None
        assert tuple(lifecycle_spec["session_updated_runtime_fields"]) == SESSION_UPDATED_RUNTIME_FIELDS
        assert set(SESSION_UPDATED_RUNTIME_FIELDS) == {
            "session_id",
            "need_decision",
            "running",
            "status",
            "reason",
            "updated_at",
        }
        assert tuple(lifecycle_spec["session_updated_reasons"]) == SESSION_UPDATED_REASONS
        assert set(SESSION_UPDATED_REASONS) == {
            "session_reply",
            "session_reply_recorded",
            "session_card_created",
            "session_interrupt_reply",
        }

        contracts = {
            c["action_id"]: c
            for c in insp.schema.get("kinetic_action_contracts", [])
            if isinstance(c, dict) and c.get("action_id")
        }
        enq_action = contracts.get("enqueue_or_dispatch_next_task")
        assert enq_action is not None
        enq_invs = " ".join(enq_action["contract"]["invariants"])
        assert "on_submitted" in enq_invs
        assert "workbench-inject.lock" in enq_invs

        rec_action = contracts.get("reconcile_session_projections")
        assert rec_action is not None
        rec_invs = " ".join(rec_action["contract"]["invariants"])
        assert "O(active_count)" in rec_invs


class TestItem1InjectLockReleaseAndTimeoutSelfCheck:
    """项 (1)：秒级释放注入锁 + 超时/异常落盘自检不跳过收尾。"""

    def test_inject_guard_releases_immediately_on_submitted_before_turn_finishes(
        self, clean_stage2_state: Path
    ) -> None:
        sid = "ses-inject-release-1"
        store = SessionOntologyStore(clean_stage2_state / "onto.db")
        svc = SessionOntologyService(store=store)
        submitted_evt = threading.Event()
        allow_finish_evt = threading.Event()
        locked_before_submit: list[bool] = []
        locked_after_submit_while_waiting: list[bool] = []
        other_thread_acquired_while_waiting: list[bool] = []

        def _slow_dispatch(
            *,
            session_id: str,
            on_submitted=None,
            **_kw: Any,
        ) -> dict[str, Any]:
            # 提交前（持锁中）：其他线程应观察到 inject_locked
            probe_before = threading.Event()

            def _check_before() -> None:
                locked_before_submit.append(workbench_queue._is_cross_process_injecting(session_id))
                probe_before.set()

            t0 = threading.Thread(target=_check_before)
            t0.start()
            probe_before.wait(timeout=2.0)

            assert callable(on_submitted), "enqueue_or_dispatch_next_task 必须向 dispatch 透传 on_submitted"
            on_submitted()
            submitted_evt.set()

            # 模拟后续 180s 整轮等待期间：注入锁必须已经秒级释放！
            allow_finish_evt.wait(timeout=3.0)
            return {"status": "activating", "text": "done", "session_id": session_id, "items": []}

        ops = {
            "queue_lock": workbench_queue._lock_for,
            "inject_guard": workbench_queue.cross_process_inject_guard,
            "probe_dispatch_state": lambda _s: {
                "is_busy": False,
                "block_reason": None,
                "queue_suspended": False,
                "queue_count": 0,
                "kernel": "agy",
            },
            "dispatch": _slow_dispatch,
        }

        result_box: dict[str, Any] = {}

        def _run_send() -> None:
            result_box["res"] = svc.enqueue_or_dispatch_next_task(
                session_id=sid,
                message="【answer】A · 方案 A",
                source="web",
                runtime_ops=ops,
            )

        worker = threading.Thread(target=_run_send)
        worker.start()
        assert submitted_evt.wait(timeout=2.0), "on_submitted 未在预期时间内触发"

        # 仍在等待整轮结束时：其他线程探测必须已放锁且不再报 inject_locked
        locked_after_submit_while_waiting.append(
            workbench_queue._is_cross_process_injecting(sid)
        )
        with workbench_queue.cross_process_inject_guard(sid) as reacquired:
            other_thread_acquired_while_waiting.append(reacquired)

        allow_finish_evt.set()
        worker.join(timeout=3.0)
        store.close()

        assert locked_before_submit == [True]
        assert locked_after_submit_while_waiting == [False]
        assert other_thread_acquired_while_waiting == [True]
        assert result_box["res"]["mode"] == "dispatched"

    def test_pool_run_and_coreagent_send_fire_on_submitted_before_waiting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1) WarmSessionPool.run 冷启动路径：进入 await_cold_start_turn 前触发 on_submitted
        events: list[str] = []

        class _FakeColdSession:
            def await_cold_start_turn(self, prompt: str, **_kw: Any) -> TurnResult:
                events.append("await_cold_start_turn")
                now = datetime.now()
                return TurnResult(
                    text="ok",
                    raw_delta="ok",
                    status="ok",
                    duration_ms=10,
                    started_at=now,
                    ended_at=now,
                    canonical_session_id="sid-cold",
                    tmux_name="frago-agent-sid-cold",
                )

        pool = WarmSessionPool(max_size=2)
        monkeypatch.setattr(
            pool,
            "_acquire_internal",
            lambda *_a, **_kw: (_FakeColdSession(), ("marker-0", "pre")),
        )
        pool.run(
            "hello",
            agent_type="agy",
            session_id="sid-cold",
            cwd=str(tmp_path),
            on_submitted=lambda: events.append("on_submitted"),
        )
        assert events == ["on_submitted", "await_cold_start_turn"]

        # 2) WarmSessionPool.run 热会话路径：session.send 在 submit 后、轮询前触发 on_submitted
        warm_events: list[str] = []

        class _FakeWarmSession:
            def send(self, prompt: str, *, timeout_s=None, on_submitted=None) -> TurnResult:
                warm_events.append("driver_submit")
                if on_submitted is not None:
                    on_submitted()
                warm_events.append("poll_completion")
                now = datetime.now()
                return TurnResult(
                    text="ok",
                    raw_delta="ok",
                    status="ok",
                    duration_ms=10,
                    started_at=now,
                    ended_at=now,
                    canonical_session_id="sid-warm",
                    tmux_name="frago-agent-sid-warm",
                )

        monkeypatch.setattr(
            pool,
            "_acquire_internal",
            lambda *_a, **_kw: (_FakeWarmSession(), None),
        )
        pool.run(
            "hello",
            agent_type="agy",
            session_id="sid-warm",
            cwd=str(tmp_path),
            on_submitted=lambda: warm_events.append("on_submitted"),
        )
        assert warm_events == ["driver_submit", "on_submitted", "poll_completion"]

        # 3) coreagent_runner.send 在 _enqueue 后、_wait_for_turn 前触发 on_submitted
        core_events: list[str] = []
        fake_sess = SimpleNamespace(feeder=None)
        monkeypatch.setattr(coreagent_runner, "_is_desktop_operator_session", lambda _s, _p: False)
        monkeypatch.setattr(coreagent_runner, "_session_for", lambda *_a, **_kw: fake_sess)
        monkeypatch.setattr(coreagent_runner, "_enqueue", lambda _s, _p: core_events.append("enqueue"))
        monkeypatch.setattr(
            coreagent_runner,
            "_wait_for_turn",
            lambda _s, _w: (core_events.append("wait_for_turn"), {"text": "done"})[1],
        )
        coreagent_runner.send(
            "core_test_1",
            "hello",
            cwd=str(tmp_path),
            on_submitted=lambda: core_events.append("on_submitted"),
        )
        assert core_events == ["enqueue", "on_submitted", "wait_for_turn"]

    def test_send_timeout_after_message_landed_never_skips_invalidation_and_broadcast(
        self, clean_stage2_state: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sid = "ses-timeout-landed-1"
        conv_key = "feishu:default:oc_timeout_1"
        now_ms = int(time.time() * 1000)

        # 初始盘面有一张未答交互决策卡
        records_store: list[UnifiedRecord] = [
            _rec(
                sid,
                "r-card-1",
                10,
                "tool.result",
                {"status": "ok", "body": _card_json("是否继续阶段二？")},
                ts_ms=now_ms - 5_000,
            )
        ]
        monkeypatch.setattr(
            record_reader,
            "read_records",
            lambda _sid, after=0, limit=200, tail=False: list(records_store),
        )
        monkeypatch.setattr(
            workbench_route,
            "_resolve_session_conv_key_for_decisions",
            lambda _s: conv_key,
        )
        monkeypatch.setattr(workbench_route, "_ALLOW_SESSION_ROWS_CACHE_IN_TESTS", True)

        # 预填 SWR 列表快照缓存与尾卡缓存，模拟截图中的旧快照 need_decision=True
        cache_key = (None, 24.0, frozenset())
        workbench_route._session_rows_cache_set(
            cache_key,
            [{"session_id": sid, "status": "done", "need_decision": True, "alive": False}],
            1,
        )
        workbench_route._lru_cache_set(workbench_route._TRAILING_CARD_CACHE, sid, (now_ms, True))

        # 登记同会话渠道卡（非持久化通道应随新回复自动失效；飞书持久化卡按 v1.5.174 保持 pending）
        svc = get_decision_inbox_service()
        ch = svc.register_channel_card(
            card={"type": "single-choice", "question": "是否继续阶段二？", "options": [{"key": "A", "label": "方案 A"}]},
            conv_key=conv_key,
            channel="webui",
            turn_marker="tm_to_1",
            session_id=sid,
        )
        svc.bind_delivery_result(ch["proposal_id"], external_message_id="om_to_1", channel="webui", conv_key=conv_key)
        ch_feishu = svc.register_channel_card(
            card={"type": "single-choice", "question": "飞书持久化卡？", "options": [{"key": "A", "label": "方案 A"}]},
            conv_key=conv_key,
            channel="feishu",
            turn_marker="tm_to_1_fs",
            session_id=sid,
        )
        svc.bind_delivery_result(ch_feishu["proposal_id"], external_message_id="om_to_1_fs", channel="feishu", conv_key=conv_key)

        inbox_broadcasts: list[dict[str, Any]] = []
        session_updates: list[dict[str, Any]] = []
        patched_cards: list[dict[str, Any]] = []
        ontology_started: list[str] = []

        async def _fake_inbox_broadcast(counts=None, *, action="refresh", proposal_id=None, session_id=None):
            inbox_broadcasts.append({"action": action, "session_id": session_id, "proposal_id": proposal_id})

        async def _fake_session_broadcast(
            session_id: str, *, need_decision: bool, running: bool, status: str, reason: str, updated_at=None, extra=None
        ):
            payload = {
                "session_id": session_id,
                "need_decision": need_decision,
                "running": running,
                "status": status,
                "reason": reason,
                "updated_at": updated_at or time.time(),
            }
            session_updates.append(payload)
            return payload

        monkeypatch.setattr(ws_mod, "broadcast_decision_inbox_update", _fake_inbox_broadcast)
        monkeypatch.setattr(ws_mod, "broadcast_session_updated", _fake_session_broadcast)
        monkeypatch.setattr(
            channel_card_coordinator,
            "trigger_patch_card_for_items",
            lambda items, *, status, summary_text: patched_cards.extend(
                {"proposal_id": it["proposal_id"], "status": status} for it in items
            ),
        )
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda s, cwd_hint=None: SimpleNamespace(family="agy", session_id=s),
        )
        monkeypatch.setattr(
            session_send,
            "_mark_ontology_turn_started",
            lambda s, fam, origin="web": ontology_started.append(f"{s}:{fam}:{origin}"),
        )

        # 模拟不调 on_submitted 但磁盘已写入 user.say 后在 180s 抛 TimeoutError（检验磁盘落盘自检兜底）
        class _FakeTimeoutOntoSvc:
            def get_session(self, s: str):
                return SimpleNamespace(extra={"conv_key": conv_key}) if s == sid else None

            def enqueue_or_dispatch_next_task(self, **_kw: Any):
                records_store.append(
                    _rec(
                        sid,
                        "r-user-ans",
                        11,
                        "user.say",
                        {"text": "【answer】A · 方案 A —— 按方案 A 执行"},
                        ts_ms=now_ms + 1_000,
                    )
                )
                raise TimeoutError("等待会话响应超时（180s）")

        monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: _FakeTimeoutOntoSvc())
        # 避免 _invalidate_session_rows_cache 后台重算真正扫盘，模拟返回同条会话行
        monkeypatch.setattr(
            workbench_route,
            "_collect_workbench_session_rows_impl",
            lambda **_kw: asyncio.sleep(
                0,
                result=(
                    [{"session_id": sid, "status": "running", "need_decision": False, "alive": True}],
                    1,
                ),
            ),
        )

        app = FastAPI()
        app.include_router(workbench_route.router, prefix="/api")
        client = TestClient(app, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))

        resp = client.post(
            f"/api/workbench/sessions/{sid}/send",
            json={
                "text": "【answer】A · 方案 A —— 按方案 A 执行",
                "card_record_id": "r-card-1",
                "card_session_id": sid,
            },
        )
        assert resp.status_code == 500
        # 即使抛出 TimeoutError，落盘自检命中后以下全部收尾动作绝不可跳过：
        assert workbench_route.peek_trailing_card_cache(sid) is None
        cached_rows = workbench_route._session_rows_cache_get(cache_key)
        assert cached_rows is not None
        assert cached_rows[1][0]["need_decision"] is False
        assert cached_rows[1][0]["status"] == "running"
        assert svc.get(ch["proposal_id"])["status"] == "superseded"
        assert svc.get(ch_feishu["proposal_id"])["status"] == "pending"
        assert any(p["proposal_id"] == ch["proposal_id"] and p["status"] == "superseded" for p in patched_cards)
        assert any(b["action"] == "session_reply" and b["session_id"] == sid for b in inbox_broadcasts)
        assert any(
            u["session_id"] == sid
            and u["need_decision"] is False
            and u["running"] is True
            and u["status"] == "running"
            and u["reason"] == "session_reply"
            for u in session_updates
        )
        assert ontology_started == [f"{sid}:agy:web"]

    def test_send_error_before_landing_does_not_clear_decision_and_releases_claim(
        self, clean_stage2_state: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sid = "ses-err-not-landed-1"
        now_ms = int(time.time() * 1000)
        records_store = [
            _rec(
                sid,
                "r-card-1",
                10,
                "tool.result",
                {"status": "ok", "body": _card_json("未落盘时不得误消退？")},
                ts_ms=now_ms - 5_000,
            )
        ]
        monkeypatch.setattr(
            record_reader,
            "read_records",
            lambda _sid, after=0, limit=200, tail=False: list(records_store),
        )
        monkeypatch.setattr(workbench_route, "_ALLOW_SESSION_ROWS_CACHE_IN_TESTS", True)
        cache_key = (None, 24.0, frozenset())
        workbench_route._session_rows_cache_set(
            cache_key,
            [{"session_id": sid, "status": "done", "need_decision": True}],
            1,
        )

        session_updates: list[dict[str, Any]] = []

        async def _fake_session_broadcast(*args, **kwargs):
            session_updates.append(kwargs)
            return kwargs

        monkeypatch.setattr(ws_mod, "broadcast_session_updated", _fake_session_broadcast)

        class _FakeFailOntoSvc:
            def enqueue_or_dispatch_next_task(self, **_kw: Any):
                raise RuntimeError("driver crashed before submit")

        monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: _FakeFailOntoSvc())

        app = FastAPI()
        app.include_router(workbench_route.router, prefix="/api")
        client = TestClient(app, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))

        payload = {
            "text": "【answer】A · 方案 A —— 按方案 A 执行",
            "card_record_id": "r-card-1",
            "card_session_id": sid,
            "client_intent_id": "intent-retry-1",
        }
        r1 = client.post(f"/api/workbench/sessions/{sid}/send", json=payload)
        assert r1.status_code == 500
        # 未落盘：缓存仍保留 need_decision=True、未广播 session_updated、且 claim 已释放可重试（不报 409）
        assert workbench_route._session_rows_cache_get(cache_key)[1][0]["need_decision"] is True
        assert session_updates == []
        r2 = client.post(f"/api/workbench/sessions/{sid}/send", json=payload)
        assert r2.status_code == 500  # 通过了幂等检查进入派发（非 409 duplicate）


class TestItem2And3CacheInPlacePatchBridgeThreadSafetyAndBroadcast:
    """项 (2) & (3)：缓存原地状态覆写防旧任务回写 + 监听桥跨线程安全刷新 + session_updated 全契约广播。"""

    def test_runtime_patch_updates_cache_in_place_and_blocks_inflight_stale_overwrite(
        self, clean_stage2_state: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sid = "ses-runtime-patch-1"
        monkeypatch.setattr(workbench_route, "_ALLOW_SESSION_ROWS_CACHE_IN_TESTS", True)
        cache_key = (None, 24.0, frozenset())
        workbench_route._session_rows_cache_set(
            cache_key,
            [{"session_id": sid, "status": "done", "lifecycle_state": "completed", "need_decision": True, "alive": False}],
            1,
        )

        async def _run() -> None:
            started_evt = asyncio.Event()
            release_evt = asyncio.Event()

            async def _slow_stale_collect(**_kw: Any):
                started_evt.set()
                await release_evt.wait()
                # 模拟慢重算读取到的是旧盘面状态
                return (
                    [{"session_id": sid, "status": "done", "lifecycle_state": "completed", "need_decision": True, "alive": False}],
                    1,
                )

            monkeypatch.setattr(workbench_route, "_collect_workbench_session_rows_impl", _slow_stale_collect)
            bg_task = workbench_route._start_session_rows_task(
                cache_key,
                filter_employee_id=None,
                window_hours=24.0,
                include_ids=None,
            )
            await started_evt.wait()

            # 慢任务在途期间，原地覆写为 running + need_decision=False
            workbench_route.patch_session_runtime_in_cache(
                sid,
                need_decision=False,
                running=True,
                status="running",
            )
            mid_cached = workbench_route._session_rows_cache_get(cache_key)
            assert mid_cached is not None
            assert mid_cached[1][0]["need_decision"] is False
            assert mid_cached[1][0]["status"] == "running"
            assert mid_cached[1][0]["lifecycle_state"] == "running"
            assert mid_cached[1][0]["alive"] is True

            # 放行慢任务回写：单调代次必须拦截旧快照，绝不回弹 need_decision=True
            release_evt.set()
            rows_after, _ = await bg_task
            assert rows_after[0]["need_decision"] is False
            assert rows_after[0]["status"] == "running"
            final_cached = workbench_route._session_rows_cache_get(cache_key)
            assert final_cached is not None
            assert final_cached[1][0]["need_decision"] is False
            assert final_cached[1][0]["status"] == "running"

        asyncio.run(_run())

    def test_stream_bridge_worker_thread_schedules_refresh_and_broadcasts_session_updated(
        self, clean_stage2_state: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sid = "ses-bridge-thread-1"
        monkeypatch.setattr(workbench_route, "_ALLOW_SESSION_ROWS_CACHE_IN_TESTS", True)
        monkeypatch.setattr(workbench_route, "_resolve_session_conv_key_for_decisions", lambda _s: None)

        cache_key = (None, 24.0, frozenset())
        workbench_route._session_rows_cache_set(
            cache_key,
            [{"session_id": sid, "status": "done", "need_decision": True, "alive": False}],
            1,
        )

        refresh_started = 0
        ws_messages: list[dict[str, Any]] = []

        async def _fake_collect(**_kw: Any):
            nonlocal refresh_started
            refresh_started += 1
            return (
                [{"session_id": sid, "status": "running", "need_decision": False, "alive": True}],
                1,
            )

        async def _capture_ws_broadcast(msg: dict[str, Any]) -> None:
            ws_messages.append(msg)

        monkeypatch.setattr(workbench_route, "_collect_workbench_session_rows_impl", _fake_collect)
        monkeypatch.setattr(ws_mod.manager, "broadcast", _capture_ws_broadcast)

        async def _run() -> None:
            loop = asyncio.get_running_loop()
            bridge = WorkbenchStreamBridge(loop=loop)
            monkeypatch.setattr(bridge, "_trigger_the_observer", lambda _s, _r: None)

            # 1) 在无 running loop 的真正后台工作线程中触发人类回复落盘
            done_evt = threading.Event()

            def _watcher_thread_reply() -> None:
                bridge._on_new_records(
                    sid,
                    [
                        {
                            "id": "r-human-1",
                            "kind": "user.say",
                            "agent_path": [],
                            "ts": int(time.time() * 1000),
                            "payload": {"text": "【answer】A · 方案 A"},
                        }
                    ],
                )
                done_evt.set()

            t1 = threading.Thread(target=_watcher_thread_reply)
            t1.start()
            t1.join(timeout=2.0)
            assert done_evt.is_set()

            # 同步验证原地覆写立即生效，无需等待后台刷新结束
            assert workbench_route._session_rows_cache_get(cache_key)[1][0]["need_decision"] is False
            assert workbench_route._session_rows_cache_get(cache_key)[1][0]["status"] == "running"

            await asyncio.sleep(0.08)
            assert refresh_started >= 1, "后台线程调用必须经 call_soon_threadsafe 启动列表刷新任务"

            su_msgs = [m for m in ws_messages if m.get("type") == "session_updated"]
            assert len(su_msgs) == 1
            data = su_msgs[0]["data"]
            assert data["session_id"] == sid
            assert data["need_decision"] is False
            assert data["running"] is True
            assert data["status"] == "running"
            assert data["reason"] == "session_reply_recorded"
            assert isinstance(data["updated_at"], float)

            # 2) 在后台线程中触发新未答交互决策卡产生 -> 原地覆写 + session_updated(session_card_created)
            ws_messages.clear()
            done_evt2 = threading.Event()

            def _watcher_thread_card() -> None:
                bridge._on_new_records(
                    sid,
                    [
                        {
                            "id": "r-new-card-2",
                            "kind": "tool.result",
                            "agent_path": [],
                            "ts": int(time.time() * 1000),
                            "payload": {"status": "ok", "body": _card_json("新决策？")},
                        }
                    ],
                )
                done_evt2.set()

            t2 = threading.Thread(target=_watcher_thread_card)
            t2.start()
            t2.join(timeout=2.0)
            assert done_evt2.is_set()
            assert workbench_route._session_rows_cache_get(cache_key)[1][0]["need_decision"] is True

            await asyncio.sleep(0.08)
            su_card = [m for m in ws_messages if m.get("type") == "session_updated"]
            assert len(su_card) == 1
            cdata = su_card[0]["data"]
            assert cdata["session_id"] == sid
            assert cdata["need_decision"] is True
            assert cdata["running"] is False
            assert cdata["status"] == "done"
            assert cdata["reason"] == "session_card_created"
            assert isinstance(cdata["updated_at"], float)

        asyncio.run(_run())

    def test_send_and_interrupt_send_broadcast_session_updated_contract(
        self, clean_stage2_state: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sid = "ses-ws-contract-1"
        now_ms = int(time.time() * 1000)
        card_recs = [
            _rec(
                sid,
                "r-card-ws",
                10,
                "tool.result",
                {"status": "ok", "body": _card_json("确认推送契约？")},
                ts_ms=now_ms - 5_000,
            )
        ]
        monkeypatch.setattr(
            record_reader,
            "read_records",
            lambda _sid, after=0, limit=200, tail=False: list(card_recs),
        )
        monkeypatch.setattr(workbench_route, "_resolve_session_conv_key_for_decisions", lambda _s: None)
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _s: True)
        monkeypatch.setattr(
            workbench_queue,
            "get_queue_atomic_snapshot",
            lambda _s, evaluate_state=False: {
                "items": [],
                "queue_rev": 1,
                "abort_epoch": 2,
                "queue_suspended": False,
                "block_reason": None,
            },
        )

        class _FakeOnto:
            def get_session(self, _s: str):
                return None

            def enqueue_or_dispatch_next_task(self, **_kw: Any):
                return {"session_id": sid, "mode": "dispatched", "status": "activating", "text": "ok", "items": []}

            def interrupt_and_restart_send(self, **_kw: Any):
                return {
                    "session_id": sid,
                    "mode": "interrupted_and_dispatched",
                    "interrupted": True,
                    "abort_epoch": 2,
                }

        monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: _FakeOnto())

        ws_msgs: list[dict[str, Any]] = []

        async def _capture_ws(msg: dict[str, Any]) -> None:
            ws_msgs.append(msg)

        monkeypatch.setattr(ws_mod.manager, "broadcast", _capture_ws)

        app = FastAPI()
        app.include_router(workbench_route.router, prefix="/api")
        client = TestClient(app, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))

        # 1) POST /send -> session_updated (reason=session_reply)
        r1 = client.post(
            f"/api/workbench/sessions/{sid}/send",
            json={"text": "【answer】A · 方案 A —— 按方案 A 执行", "card_record_id": "r-card-ws", "card_session_id": sid},
        )
        assert r1.status_code == 200
        su1 = [m["data"] for m in ws_msgs if m.get("type") == "session_updated"]
        assert any(
            d["session_id"] == sid
            and d["need_decision"] is False
            and d["running"] is True
            and d["status"] == "running"
            and d["reason"] == "session_reply"
            and isinstance(d["updated_at"], float)
            and bool(d.get("server_boot_id"))
            for d in su1
        )

        # 2) POST /interrupt-send -> session_updated (reason=session_interrupt_reply)
        ws_msgs.clear()
        r2 = client.post(
            f"/api/workbench/sessions/{sid}/interrupt-send",
            json={"text": "先停一下，换方案 B"},
        )
        assert r2.status_code == 200
        su2 = [m["data"] for m in ws_msgs if m.get("type") == "session_updated"]
        assert any(
            d["session_id"] == sid
            and d["need_decision"] is False
            and d["running"] is True
            and d["status"] == "running"
            and d["reason"] == "session_interrupt_reply"
            and isinstance(d["updated_at"], float)
            for d in su2
        )


class TestItem4Tier1SuppressionConsistency:
    """项 (4)：本体 Tier-1 压制口径统一（status == running 严格压制 need_decision）。"""

    def test_running_status_strictly_suppresses_need_decision_in_list_and_reconcile(
        self, clean_stage2_state: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sid = "ses-tier1-running-1"
        now_ms = int(time.time() * 1000)
        card_recs = [
            _rec(
                sid,
                "r-card-1",
                10,
                "tool.result",
                {"status": "ok", "body": _card_json("运行中不得亮待确认？")},
                ts_ms=now_ms - 1_000,
            )
        ]
        monkeypatch.setattr(
            record_reader,
            "read_records",
            lambda _sid, after=0, limit=200, tail=False: list(card_recs),
        )
        card = SimpleNamespace(session_id=sid, last_active_at=now_ms, origin="human")

        # 1) _session_needs_decision：running 严格压制，done/idle 正常返回 True
        assert (
            workbench_route._session_needs_decision(
                card,
                status="running",
                is_alive=True,
                has_running_worker=False,
                callback_queued=False,
                now_ms=now_ms,
            )
            is False
        )
        assert (
            workbench_route._session_needs_decision(
                card,
                status="RUNNING",
                is_alive=True,
                has_running_worker=False,
                callback_queued=False,
                now_ms=now_ms,
            )
            is False
        )
        assert (
            workbench_route._session_needs_decision(
                card,
                status="done",
                is_alive=True,
                has_running_worker=False,
                callback_queued=False,
                now_ms=now_ms,
            )
            is True
        )

        # 2) _reconcile_sessions_core 同口径校验
        monkeypatch.setattr(record_reader, "detect_family", lambda _s: "agy")
        monkeypatch.setattr(record_reader, "locate_session_file", lambda _s: clean_stage2_state / "dummy.jsonl")
        monkeypatch.setattr(workbench_route, "_list_dispatch_jobs_cached", lambda **_kw: [])
        monkeypatch.setattr("frago.server.services.tmux_sessions_service.open_session_names", lambda: set())
        monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
        monkeypatch.setattr(
            workbench_queue,
            "get_queue_atomic_snapshot",
            lambda _s, **_kw: {
                "items": [],
                "queue_rev": 1,
                "abort_epoch": 0,
                "busy": True,
                "injecting": False,
                "session_stopped": False,
                "blocked_by_card": True,
                "effective_blocked_by_card": False,
                "queue_suspended": False,
                "block_reason": "running",
            },
        )
        rec_res = workbench_route._reconcile_sessions_core(
            client_boot_id=None,
            watermarks=[{"session_id": sid, "record_max_seq": 0}],
        )
        runtime_slice = rec_res["results"][sid]["runtime"]
        assert runtime_slice["running"] is True
        assert runtime_slice["need_decision"] is False


class TestItem5ActiveDispatchIndexPerformance:
    """项 (5)：list_dispatch_jobs(active_only=True) O(活跃数) 轻索引读取与增量维护。"""

    def test_active_only_uses_v2_index_without_scanning_thousands_of_terminal_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        frago_home = tmp_path / "frago_home"
        dispatch_dir = frago_home / "sessions" / "async_dispatches"
        dispatch_dir.mkdir(parents=True)
        monkeypatch.setenv("FRAGO_HOME", str(frago_home))
        async_dispatch.clear_dispatch_cache()

        base = {
            "kind": "worker",
            "mode": "new",
            "caller_session_id": "caller-main",
            "caller_employee_id": None,
            "caller_cwd": "/tmp",
            "target_name": None,
            "employee_id": None,
            "agent": "agy",
            "cwd": "/tmp",
            "prompt": "work",
            "task_summary": "work",
            "status": "completed",
            "delivery_state": "delivered",
            "expects_callback": True,
            "created_at": "2026-12-20T00:00:00Z",
            "updated_at": "2026-12-20T00:01:00Z",
        }
        # 写入 3,000 个历史终态单 + 3 个不同形态的活跃单 + 1 个 superseded 待收口单
        for i in range(3000):
            jid = f"disp-term-{i:04d}"
            (dispatch_dir / f"{jid}.json").write_text(
                json.dumps({**base, "job_id": jid, "target_session_id": f"t-{i:04d}"}, separators=(",", ":")),
                encoding="utf-8",
            )
        special_jobs = [
            {**base, "job_id": "disp-act-normal", "target_session_id": "t-act-1", "status": "running", "delivery_state": "queued"},
            {**base, "job_id": "disp-act-nocb", "target_session_id": "t-act-2", "status": "running", "delivery_state": "queued", "expects_callback": False},
            {**base, "job_id": "disp-act-orphan", "target_session_id": "t-act-3", "caller_session_id": "", "status": "pending", "delivery_state": "queued"},
            {**base, "job_id": "disp-sup-queued", "target_session_id": "t-sup-1", "status": "superseded", "delivery_state": "queued", "superseded_by": "caller-gen2"},
        ]
        for sp in special_jobs:
            (dispatch_dir / f"{sp['job_id']}.json").write_text(
                json.dumps(sp, separators=(",", ":")),
                encoding="utf-8",
            )

        # 1) 启动预热冷建 v2 轻索引
        async_dispatch.ensure_active_dispatch_index_initialized()
        idx_path = (
            async_dispatch.dispatch_active_index_dir_readonly()
            / async_dispatch._ACTIVE_DISPATCHES_INDEX_FILENAME
        )
        assert idx_path.is_file()
        idx_data = json.loads(idx_path.read_text(encoding="utf-8"))
        assert idx_data["all_active_seeded"] is True
        assert set(idx_data["active_job_ids"]) == {"disp-act-normal", "disp-act-nocb", "disp-act-orphan"}
        assert idx_data["reconcile_job_ids"] == ["disp-sup-queued"]

        # 2) 清空进程内内存快照（模拟全新冷进程），并禁止调用 _refresh_dispatch_bucket 扫盘
        async_dispatch.clear_dispatch_cache()
        real_refresh = async_dispatch._refresh_dispatch_bucket

        def _forbid_full_scan(_root: Path):
            raise AssertionError("active_only=True 命中新鲜 v2 轻索引时严禁触发全目录扫描")

        monkeypatch.setattr(async_dispatch, "_refresh_dispatch_bucket", _forbid_full_scan)

        t0 = time.perf_counter()
        active_jobs = async_dispatch.list_dispatch_jobs(active_only=True, _reconcile=False, readonly=True)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert {j.job_id for j in active_jobs} == {"disp-act-normal", "disp-act-nocb", "disp-act-orphan"}
        assert elapsed_ms < 25.0, f"冷进程 O(活跃数) 查询应为毫秒级，实测 {elapsed_ms:.2f}ms"

        # 带 caller_session_id 的 active_only=True 与 active_only=False 均走轻量索引零扫盘
        caller_active = async_dispatch.list_dispatch_jobs(
            caller_session_id="caller-main", active_only=True, _reconcile=False, readonly=True
        )
        assert {j.job_id for j in caller_active} == {"disp-act-normal", "disp-act-nocb"}

        caller_empty = async_dispatch.list_dispatch_jobs(
            caller_session_id="caller-with-zero-dispatches",
            active_only=False,
            _reconcile=False,
            readonly=True,
        )
        assert caller_empty == []

        # 3) save_dispatch_job 增量维护 v2 索引（新增活跃单 + 终态移出），全程零全量扫盘
        new_job = AsyncDispatchJob(
            job_id="disp-act-inc",
            kind="worker",
            mode="new",
            caller_session_id="caller-main",
            caller_employee_id=None,
            caller_cwd="/tmp",
            target_session_id="t-inc",
            target_name="t-inc",
            employee_id=None,
            agent="agy",
            cwd="/tmp",
            prompt="inc",
            task_summary="inc",
            status="running",
            delivery_state="queued",
            expects_callback=False,
        )
        async_dispatch.save_dispatch_job(new_job)
        async_dispatch.clear_dispatch_cache()
        after_add = async_dispatch.list_dispatch_jobs(active_only=True, _reconcile=False, readonly=True)
        assert {j.job_id for j in after_add} == {
            "disp-act-normal",
            "disp-act-nocb",
            "disp-act-orphan",
            "disp-act-inc",
        }

        new_job.status = "completed"
        new_job.delivery_state = "delivered"
        async_dispatch.save_dispatch_job(new_job)
        async_dispatch.clear_dispatch_cache()
        after_done = async_dispatch.list_dispatch_jobs(active_only=True, _reconcile=False, readonly=True)
        assert {j.job_id for j in after_done} == {"disp-act-normal", "disp-act-nocb", "disp-act-orphan"}

        # 4) 外部绕过 save_dispatch_job 直接写盘（目录 mtime 领先于索引）-> 自动平滑回退不漏新任务
        monkeypatch.setattr(async_dispatch, "_refresh_dispatch_bucket", real_refresh)
        ext_path = dispatch_dir / "disp-ext-bypass.json"
        ext_path.write_text(
            json.dumps({**base, "job_id": "disp-ext-bypass", "target_session_id": "t-ext", "status": "running", "delivery_state": "queued"}),
            encoding="utf-8",
        )
        future_ns = idx_path.stat().st_mtime_ns + 5_000_000_000
        os.utime(dispatch_dir, ns=(future_ns, future_ns))
        async_dispatch.clear_dispatch_cache()
        after_bypass = async_dispatch.list_dispatch_jobs(active_only=True, _reconcile=False, readonly=False)
        assert "disp-ext-bypass" in {j.job_id for j in after_bypass}
        # 非只读回退后自动回写新鲜 v2 索引
        idx_rebuilt = json.loads(idx_path.read_text(encoding="utf-8"))
        assert "disp-ext-bypass" in idx_rebuilt["active_job_ids"]
