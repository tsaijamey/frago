"""WP-3A 后端协议原子水标、活跃派发索引、/children 共享快照与状态/错误契约回归测试。

覆盖放行单 PM-RELEASE-20261223-ARCH-PERF-OVERHAUL-1 的 M3 / M4 / M5 / M6 / M7 后端硬门禁：
1. workbench_queue 锁内原子快照并发压测（绝不出现旧 items 错贴新 queue_rev TOCTOU）与 3 处锁缺陷修复；
2. POST /interrupt-send 含 queue_rev、WS session_queue_update 含 effective_blocked_by_card/head_is_card_answer、
   POST /reconcile 懒单例契约 + running/need_decision/has_running_worker + 状态变更感知；
3. decisions.py Tier 2 (need_decision) > Tier 3 (callback_queued) + tool_aborted + withinToday (runningToday/hostAnchorIds)；
4. dispatch_active_index 首次冷建落盘与增量维护、mtime 保活、_flock_path 超时与陈旧 .callback-claim-*.lock 安全清理；
5. /children 短 TTL 单飞共享快照压测（< 500 ms）与 session_origin.list_ledger_relations 公开接口兼容；
6. workbench.py 裸异常脱敏静态/运行期守卫与 0-await async 路由守卫；
7. 后端 OpenAPI & WS 契约快照自检。
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.file_guard import FileLockTimeoutError
from frago.server.routes import decisions as decisions_route
from frago.server.routes import workbench as wb_routes
from frago.server.services import (
    coreagent_runner,
    session_children,
    session_send,
    tmux_sessions_service,
    workbench_groups,
    workbench_queue,
    workbench_titles,
)
from frago.server.websocket import MessageType, get_server_boot_id
from frago.session import async_dispatch, record_reader, session_origin
from frago.session.async_dispatch import AsyncDispatchJob
from frago.session.record_reader import SessionCard
from frago.session.session_origin import OriginIndex
from frago.session.unified_record import UnifiedRecord

SID = "e633fe4e-7114-4d3c-aba0-5e9287460717"
CHILD_SID = "cc1f28d6-a6f2-55f9-8680-b4313d310584"


def _rec(seq: int, kind: str, payload: dict[str, Any], *, sid: str = SID) -> UnifiedRecord:
    return UnifiedRecord(
        id=f"r-{seq}",
        session_id=sid,
        group_id=f"g-{seq}",
        seq=seq,
        ts=1_700_000_000_000 + seq * 1000,
        kind=kind,
        agent_path=[],
        payload=payload,
    )


def _decision_card_record(seq: int, *, sid: str = SID) -> UnifiedRecord:
    card_json = json.dumps(
        {
            "frago_ui_component": "decision-card",
            "data": {
                "type": "single-choice",
                "question": "确认执行变更？",
                "options": [
                    {"key": "A", "label": "确认"},
                    {"key": "B", "label": "暂缓"},
                ],
            },
        },
        ensure_ascii=False,
    )
    return _rec(seq, "tool.result", {"status": "ok", "body": card_json}, sid=sid)


@pytest.fixture()
def isolated_sync_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workbench_queue.reset_runtime_state()
    wb_routes._RECONCILE_RUNTIME_FP_CACHE.clear()
    wb_routes._RECONCILE_SEQ_CACHE.clear()
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setattr(workbench_queue, "_sender_override", None)
    monkeypatch.setattr(workbench_queue, "queue_dir", lambda sid: tmp_path / "queues" / sid)
    monkeypatch.setattr(workbench_queue, "sessions_root", lambda: tmp_path / "queues")
    monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)
    monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: set())
    monkeypatch.setattr(tmux_sessions_service, "find_for_session", lambda _sid: None)
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(coreagent_runner, "busy", lambda _sid: False)
    monkeypatch.setattr(workbench_groups, "local_ops_session_ids", lambda: set())
    monkeypatch.setattr(
        async_dispatch, "dispatch_store_dir_readonly", lambda: tmp_path / "sessions" / "async_dispatches"
    )
    monkeypatch.setattr(
        async_dispatch,
        "dispatch_store_dir",
        lambda: (tmp_path / "sessions" / "async_dispatches").mkdir(parents=True, exist_ok=True)
        or (tmp_path / "sessions" / "async_dispatches"),
    )
    async_dispatch.clear_dispatch_cache()

    records_store: dict[str, list[UnifiedRecord]] = {
        SID: [
            _rec(1, "user.say", {"text": "开始检查"}),
            _rec(2, "agent.say", {"text": "检查完成"}),
        ]
    }
    monkeypatch.setattr(record_reader, "detect_family", lambda sid: "agy" if sid == SID else (_ for _ in ()).throw(record_reader.UnknownSessionFamily(f"unknown {sid}")))
    monkeypatch.setattr(
        record_reader,
        "read_records",
        lambda sid, after=0, limit=200, tail=False: [
            r for r in records_store.get(sid, []) if tail or r.seq >= after
        ][-limit:],
    )
    monkeypatch.setattr(
        record_reader,
        "locate_session_file",
        lambda sid: (tmp_path / f"{sid}.jsonl") if sid in records_store else None,
    )

    app = FastAPI()
    app.include_router(wb_routes.router, prefix="/api")
    client = TestClient(app, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))
    yield client, records_store, tmp_path
    workbench_queue.reset_runtime_state()
    wb_routes._RECONCILE_RUNTIME_FP_CACHE.clear()
    async_dispatch.clear_dispatch_cache()


# ── 1. 队列锁内原子快照并发压测与锁缺陷修复 ───────────────────────────────


def test_queue_atomic_snapshot_concurrent_stress_no_toctou_mismatch(
    isolated_sync_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """并发入队/出队/删项/重排/挂起/恢复与读快照压测：每个 queue_rev 对应的 items 快照严格唯一一致，零 TOCTOU 撕裂。"""
    _client, _records_store, _tmp = isolated_sync_env

    # 记录每条广播与原子写返回在对应 queue_rev 下的 items 序列，验证同 rev 永不出现两份不同列表
    observed_by_rev: dict[int, list[str]] = {}
    obs_lock = threading.Lock()
    mismatches: list[str] = []

    def _record_observation(source: str, rev: int, items: list[dict[str, Any]]) -> None:
        ids = [str(it["id"]) for it in items]
        with obs_lock:
            prev = observed_by_rev.get(rev)
            if prev is None:
                observed_by_rev[rev] = ids
            elif prev != ids:
                mismatches.append(f"{source} rev={rev}: expected {prev}, got {ids}")

    def _capture_broadcast(
        session_id: str,
        items: list[dict[str, Any]],
        *,
        ctrl: dict[str, Any] | None = None,
    ) -> None:
        assert ctrl is not None, "写操作必须直接传入临界区内原子 ctrl 快照，禁止锁外重读"
        assert "effective_blocked_by_card" in ctrl
        assert "head_is_card_answer" in ctrl
        _record_observation("broadcast", int(ctrl["queue_rev"]), items)

    monkeypatch.setattr(workbench_queue, "_broadcast_queue_update", _capture_broadcast)

    barrier = threading.Barrier(12)
    errors: list[Exception] = []

    def _writer(worker_idx: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for step in range(8):
                msg = f"w{worker_idx}-s{step}"
                item, items, ctrl = workbench_queue.enqueue_atomic(
                    SID, text=msg, prompt=msg, auto_schedule=False
                )
                _record_observation("enqueue", int(ctrl["queue_rev"]), items)
                if step % 3 == 0:
                    snap = workbench_queue.get_queue_atomic_snapshot(SID, evaluate_state=False)
                    _record_observation("snapshot_rw", int(snap["queue_rev"]), snap["items"])
                elif step % 3 == 1:
                    rem_items, rem_ctrl = workbench_queue.remove_item_atomic(SID, item["id"])
                    _record_observation("remove", int(rem_ctrl["queue_rev"]), rem_items)
                else:
                    popped, pop_items, pop_ctrl = workbench_queue._pop_earliest_impl(SID)
                    if popped is not None:
                        _record_observation("pop", int(pop_ctrl["queue_rev"]), pop_items)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def _reader() -> None:
        try:
            barrier.wait(timeout=5.0)
            for _ in range(25):
                snap = workbench_queue.get_queue_atomic_snapshot(
                    SID, readonly=True, evaluate_state=False
                )
                rev = int(snap["queue_rev"])
                if rev > 0:
                    _record_observation("snapshot_ro", rev, snap["items"])
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(8)] + [
        threading.Thread(target=_reader) for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)

    assert not errors, f"并发压测出现异常：{errors}"
    assert not mismatches, f"检测到 queue_rev TOCTOU 撕裂：{mismatches[:5]}"
    assert len(observed_by_rev) >= 64


def test_workbench_queue_lock_defects_fixed(
    isolated_sync_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 3 处锁缺陷修复：非 POSIX 互斥、try_auto_inject 登记 _active_inject_guard_threads、Thread.start 异常回滚。"""
    _client, _records_store, _tmp = isolated_sync_env

    # 1) Windows / 无 fcntl & 无 msvcrt 降级路径：走原子 O_CREAT|O_EXCL 真实互斥，绝不返回 -1 退化为空操作
    monkeypatch.setattr(workbench_queue, "fcntl", None)
    monkeypatch.setattr(workbench_queue, "msvcrt", None)
    fd1 = workbench_queue._try_acquire_inject_lock(SID)
    assert fd1 is not None and fd1 >= 0
    fd2 = workbench_queue._try_acquire_inject_lock(SID)
    assert fd2 is None, "非 POSIX 降级锁在已被持有时必须拒绝第二次获取"
    workbench_queue._release_inject_lock(fd1)
    fd3 = workbench_queue._try_acquire_inject_lock(SID)
    assert fd3 is not None and fd3 >= 0
    workbench_queue._release_inject_lock(fd3)

    # 2) try_auto_inject 期间必须登记 _active_inject_guard_threads 阻止 cross_process_inject_guard 并发闯入
    guard_blocked_during_send: list[bool] = []

    def _sender_checks_guard(session_id: str, _prompt: str, _cwd: str | None) -> bool:
        with workbench_queue.cross_process_inject_guard(session_id) as acquired:
            guard_blocked_during_send.append(not acquired)
        return True

    monkeypatch.setattr(workbench_queue, "_sender_override", _sender_checks_guard)
    workbench_queue.enqueue(SID, text="检锁任务", prompt="检锁任务", auto_schedule=False)
    res_sync = workbench_queue.try_auto_inject(SID, sync=True)
    assert res_sync["injected"] is True
    assert guard_blocked_during_send == [True]
    assert SID not in workbench_queue._active_inject_guard_threads

    # 3) sync=False 且 Thread.start() 失败时：必须立即归还队首并释放全部内存/磁盘锁态
    workbench_queue._last_injected_turn.clear()
    st_path = workbench_queue.queue_dir(SID) / workbench_queue.QUEUE_STATE_FILENAME
    st_data = json.loads(st_path.read_text(encoding="utf-8"))
    st_data.pop("last_injected_turn", None)
    st_path.write_text(json.dumps(st_data), encoding="utf-8")

    workbench_queue.enqueue(SID, text="不可丢的队首", prompt="不可丢的队首", auto_schedule=False)

    def _boom_start(self) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", _boom_start)
    res_fail = workbench_queue.try_auto_inject(SID, sync=False)
    assert res_fail["status"] == "failed"
    assert res_fail["reason"] == "thread_start_failed"
    assert [it["text"] for it in workbench_queue.list_queue(SID)] == ["不可丢的队首"]
    assert SID not in workbench_queue._injecting_sessions
    assert SID not in workbench_queue._active_inject_guard_threads
    receipt = workbench_queue.get_queue_delivery_receipt(SID)
    assert "injecting_pid" not in receipt
    assert "inflight_item_id" not in receipt
    with workbench_queue.cross_process_inject_guard(SID) as reacquired:
        assert reacquired is True


# ── 2. 协议增补：WS 广播、/interrupt-send、/reconcile 与六值 SessionOrigin ──


def test_ws_queue_update_includes_card_blocking_fields_and_interrupt_send_returns_queue_rev(
    isolated_sync_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WS session_queue_update 广播含 effective_blocked_by_card/head_is_card_answer，/interrupt-send 含原子 queue_rev。"""
    client, records_store, tmp_path = isolated_sync_env
    records_store[SID] = [
        _rec(1, "user.say", {"text": "给出方案"}),
        _decision_card_record(2),
    ]

    broadcast_msgs: list[dict[str, Any]] = []
    loop = asyncio.new_event_loop()

    async def _fake_broadcast(msg: dict[str, Any]) -> None:
        broadcast_msgs.append(msg)

    from frago.server.services.workbench_stream_bridge import WorkbenchStreamBridge
    from frago.server.websocket import manager

    bridge = WorkbenchStreamBridge.get_instance()
    monkeypatch.setattr(bridge, "_loop", loop)
    monkeypatch.setattr(manager, "broadcast", _fake_broadcast)
    monkeypatch.setattr(
        asyncio,
        "run_coroutine_threadsafe",
        lambda coro, _lp: loop.run_until_complete(coro),
    )

    try:
        enq1 = client.post(f"/api/workbench/sessions/{SID}/queue", json={"text": "普通后续消息"})
        assert enq1.status_code == 200
        assert enq1.json()["effective_blocked_by_card"] is True
        assert enq1.json()["head_is_card_answer"] is False

        assert broadcast_msgs
        ws_data = broadcast_msgs[-1]["data"]
        assert ws_data["effective_blocked_by_card"] is True
        assert ws_data["head_is_card_answer"] is False
        assert ws_data["queue_rev"] == enq1.json()["queue_rev"]
        assert "stop_turn_id" in ws_data

        # 测试 POST /interrupt-send 返回原子 queue_rev
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda sid, cwd_hint=None: session_send.SendTarget(
                session_id=sid, family="agy", agent_type="agy", cwd=str(tmp_path), is_new=False
            ),
        )
        from frago.session.service import SessionOntologyService
        from frago.session.store import SessionOntologyStore

        onto_svc = SessionOntologyService(
            SessionOntologyStore(tmp_path / "onto.json", legacy_ledger_path=tmp_path / "legacy.json")
        )
        monkeypatch.setattr(
            onto_svc,
            "interrupt_and_restart_send",
            lambda **kw: {
                "session_id": SID,
                "mode": "interrupted_and_dispatched",
                "interrupted": True,
                "abort_epoch": 2,
                "preserved_queue_count": 1,
                "queue_suspended": True,
                "block_reason": "queue_suspended",
            },
        )
        monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: onto_svc)
        resp_int = client.post(
            f"/api/workbench/sessions/{SID}/interrupt-send",
            json={"text": "立刻改方向"},
        )
        assert resp_int.status_code == 200
        int_body = resp_int.json()
        assert isinstance(int_body["queue_rev"], int)
        assert int_body["queue_rev"] == workbench_queue.current_queue_rev(SID)
        assert len(int_body["items"]) == 1
    finally:
        loop.close()


def test_reconcile_lazy_contract_runtime_fields_and_state_change_detection(
    isolated_sync_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 /reconcile 契约懒单例、runtime 权威三字段，以及 session_stopped/blocked_by_card/running 变化不被误判 unchanged。"""
    client, records_store, _tmp = isolated_sync_env
    boot_id = get_server_boot_id()

    # 1) 模块级懒单例验证：两次调用返回同一契约实例
    c1 = wb_routes._get_reconcile_contract()
    c2 = wb_routes._get_reconcile_contract()
    assert c1 is c2

    # 2) 初始空闲状态对账
    r1 = client.post(
        "/api/workbench/sessions/reconcile",
        json={
            "client_boot_id": "old-boot",
            "sessions": [{"session_id": SID, "record_max_seq": 0, "queue_rev": 0, "inbox_rev": 0}],
        },
    )
    assert r1.status_code == 200
    entry1 = r1.json()["results"][SID]
    rt1 = entry1["runtime"]
    assert rt1["running"] is False
    assert rt1["need_decision"] is False
    assert rt1["has_running_worker"] is False
    assert rt1["session_stopped"] is True
    assert rt1["blocked_by_card"] is False

    wm = entry1["watermark"]
    # 3) 水标与运行态均未变 -> unchanged: true
    r_same = client.post(
        "/api/workbench/sessions/reconcile",
        json={
            "client_boot_id": boot_id,
            "sessions": [
                {
                    "session_id": SID,
                    "record_max_seq": wm["record_max_seq"],
                    "queue_rev": wm["queue_rev"],
                    "inbox_rev": wm["inbox_rev"],
                    "turn_seq": wm["turn_seq"],
                    "abort_epoch": wm["abort_epoch"],
                }
            ],
        },
    )
    assert r_same.json()["results"][SID] == {"unchanged": True}

    # 4) 水标未变但会话变为运行中（session_stopped: True -> False, running: False -> True）-> 绝不返回 unchanged: true
    monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: True)
    r_busy = client.post(
        "/api/workbench/sessions/reconcile",
        json={
            "client_boot_id": boot_id,
            "sessions": [
                {
                    "session_id": SID,
                    "record_max_seq": wm["record_max_seq"],
                    "queue_rev": wm["queue_rev"],
                    "inbox_rev": wm["inbox_rev"],
                    "turn_seq": wm["turn_seq"],
                    "abort_epoch": wm["abort_epoch"],
                }
            ],
        },
    )
    busy_entry = r_busy.json()["results"][SID]
    assert busy_entry.get("unchanged") is not True
    assert busy_entry["runtime"]["running"] is True
    assert busy_entry["runtime"]["session_stopped"] is False

    # 5) 切回空闲并追加决策卡但同 seq 场景下，验证 need_decision=True 与 blocked_by_card=True
    monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)
    records_store[SID] = [_rec(1, "user.say", {"text": "给方案"}), _decision_card_record(2)]
    r_card = client.post(
        "/api/workbench/sessions/reconcile",
        json={
            "client_boot_id": boot_id,
            "sessions": [
                {
                    "session_id": SID,
                    "record_max_seq": wm["record_max_seq"],
                    "queue_rev": wm["queue_rev"],
                    "inbox_rev": wm["inbox_rev"],
                    "turn_seq": wm["turn_seq"],
                    "abort_epoch": wm["abort_epoch"],
                    "blocked_by_card": False,
                }
            ],
        },
    )
    card_entry = r_card.json()["results"][SID]
    assert card_entry.get("unchanged") is not True
    assert card_entry["runtime"]["running"] is False
    assert card_entry["runtime"]["blocked_by_card"] is True
    assert card_entry["runtime"]["need_decision"] is True


# ── 3. decisions.py 待拍板 > 回调排队 + tool_aborted + withinToday ──────────


def test_decisions_priority_and_today_window_alignment() -> None:
    """Tier 2 need_decision 严格高于 Tier 3 callback_queued；tool_aborted 不算 waiting；withinToday 对齐前端。"""
    now_ms = int(time.time() * 1000)
    floor_ms = now_ms - 24 * 3600 * 1000

    # 1) 同时 need_decision=True 且 callback_queued=True -> 必须返回 True（Tier 2 > Tier 3）
    assert (
        decisions_route._is_session_waiting(
            {
                "session_id": "s-tier2",
                "status": "idle",
                "lifecycle_state": "awaiting_input",
                "need_decision": True,
                "callback_queued": True,
                "has_running_worker": False,
                "local_ops": False,
                "origin": "human",
            }
        )
        is True
    )

    # 2) tool_aborted=True -> 归入异常中断，绝不算 waiting
    assert (
        decisions_route._is_session_waiting(
            {
                "session_id": "s-abort",
                "status": "idle",
                "lifecycle_state": "idle",
                "tool_aborted": True,
                "need_decision": True,
                "callback_queued": False,
                "has_running_worker": False,
                "local_ops": False,
                "origin": "human",
            }
        )
        is False
    )

    # 3) 空回复旧会话不因 last_active_at 被误纳入今日窗（status != running）
    stale_touched = {
        "session_id": "s-stale-touched",
        "status": "idle",
        "last_reply_at": None,
        "created_at": floor_ms - 10_000,
        "last_active_at": now_ms - 1_000,
        "local_ops": False,
        "origin": "human",
    }
    assert (
        decisions_route._in_today_window(
            stale_touched, floor_ms=floor_ms, scheduled_ids=set(), picked_group_ids=set()
        )
        is False
    )

    # 4) runningToday：旧会话今日正在运行 -> 纳入今日窗
    running_old = {**stale_touched, "session_id": "s-running-old", "status": "running"}
    assert (
        decisions_route._in_today_window(
            running_old, floor_ms=floor_ms, scheduled_ids=set(), picked_group_ids=set()
        )
        is True
    )

    # 5) hostAnchorIds：滑出 24h 的宿主挂着今日活跃平铺 worker -> 保留该最小宿主锚点
    old_host = {
        "session_id": "s-old-host",
        "status": "idle",
        "last_reply_at": floor_ms - 3600_000,
        "created_at": floor_ms - 7200_000,
        "last_active_at": floor_ms - 3600_000,
        "local_ops": False,
        "origin": "human",
        "need_decision": True,
    }
    woken_worker = {
        "session_id": "s-woken-worker",
        "status": "done",
        "last_reply_at": now_ms - 60_000,
        "created_at": floor_ms - 3500_000,
        "last_active_at": now_ms - 60_000,
        "local_ops": False,
        "origin": "worker",
        "parent_session_id": "s-old-host",
    }
    anchors = decisions_route._compute_today_host_anchor_ids(
        [old_host, woken_worker],
        floor_ms=floor_ms,
        scheduled_ids=set(),
        picked_group_ids=set(),
    )
    assert anchors == {"s-old-host"}
    assert (
        decisions_route._in_today_window(
            old_host,
            floor_ms=floor_ms,
            scheduled_ids=set(),
            picked_group_ids=set(),
            host_anchor_ids=anchors,
        )
        is True
    )


# ── 4. dispatch_active_index 冷建落盘、增量维护、超时锁与孤儿锁清理 ────────


def test_dispatch_active_index_bootstrap_incremental_and_lock_hygiene(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 dispatch_active_index 首次 save 自动冷建落盘、状态变更增量更新、_flock_path 超时与陈旧锁清理。"""
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    async_dispatch.clear_dispatch_cache()

    idx_path = (
        async_dispatch.dispatch_active_index_dir_readonly()
        / async_dispatch._ACTIVE_DISPATCHES_INDEX_FILENAME
    )
    assert not idx_path.exists()

    # 1) 首次 save_dispatch_job 自动冷建 active-dispatches-by-caller.json
    job = AsyncDispatchJob(
        job_id="disp-idx-001",
        kind="worker",
        mode="new",
        caller_session_id=SID,
        caller_employee_id=None,
        caller_cwd=str(tmp_path),
        target_session_id=CHILD_SID,
        target_name=CHILD_SID,
        employee_id=None,
        agent="coreagent",
        cwd=str(tmp_path),
        prompt="work",
        task_summary="work",
        status="running",
        delivery_state="queued",
    )
    async_dispatch.save_dispatch_job(job)
    assert idx_path.is_file(), "首次 save_dispatch_job 必须自动冷建落盘 active-dispatches 索引"
    assert async_dispatch.list_active_dispatch_job_ids_by_caller(readonly=True) == {
        SID: ["disp-idx-001"]
    }

    # 2) 同状态重写不破坏 mtime 保活：后续 readonly 查询仍直接命中磁盘索引，不触发全量重建
    rebuild_calls = 0
    orig_rebuild = async_dispatch._rebuild_active_dispatches_index

    def _counting_rebuild():
        nonlocal rebuild_calls
        rebuild_calls += 1
        return orig_rebuild()

    monkeypatch.setattr(async_dispatch, "_rebuild_active_dispatches_index", _counting_rebuild)
    job.task_summary = "work updated"
    async_dispatch.save_dispatch_job(job)
    assert async_dispatch.list_active_dispatch_job_ids_by_caller(readonly=True) == {
        SID: ["disp-idx-001"]
    }
    assert rebuild_calls == 0

    # 3) 任务进入终态 -> 增量移出索引
    job.status = "completed"
    job.delivery_state = "delivered"
    async_dispatch.save_dispatch_job(job)
    assert async_dispatch.list_active_dispatch_job_ids_by_caller(readonly=True) == {}
    assert rebuild_calls == 0

    # 4) 陈旧 .callback-claim-*.lock 清理：删除超 24h 且无持有者的文件，保留新鲜或正在持锁的文件
    store_dir = async_dispatch.dispatch_store_dir()
    stale_lock = store_dir / ".callback-claim-stale-old.lock"
    fresh_lock = store_dir / ".callback-claim-fresh-new.lock"
    held_stale_lock = store_dir / ".callback-claim-held-old.lock"
    for p in (stale_lock, fresh_lock, held_stale_lock):
        p.write_text("", encoding="utf-8")
    old_ts = time.time() - (26 * 3600)
    os.utime(stale_lock, (old_ts, old_ts))
    os.utime(held_stale_lock, (old_ts, old_ts))

    with async_dispatch._flock_path(held_stale_lock, timeout_s=1.0):
        # 同时验证 _flock_path 锁冲突会在 timeout_s 内超时抛 FileLockTimeoutError（杜绝永久阻塞）
        with (
            pytest.raises(FileLockTimeoutError),
            async_dispatch._flock_path(held_stale_lock, timeout_s=0.05),
        ):
            pass
        cleaned = async_dispatch.cleanup_stale_callback_claim_locks(
            max_age_s=24 * 3600.0, root=store_dir
        )
    assert cleaned == 1
    assert not stale_lock.exists()
    assert fresh_lock.exists()
    assert held_stale_lock.exists()


# ── 5. /children 短 TTL 单飞共享快照压测 (< 500 ms) + 公开关系接口 ──────────


def test_session_children_shared_ttl_snapshot_under_500ms_and_public_relation_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 /children 8 路并发与连续轮询共享 1 次快照、总耗时远低于 500 ms，且不直读 _ledger_entries。"""
    session_children.clear_probe_cache()
    now_iso = datetime.now(UTC).isoformat()

    counts = {"ps": 0, "tmux": 0, "cards": 0, "jobs": 0, "relations": 0}
    cnt_lock = threading.Lock()

    cards = [
        SessionCard(
            session_id=SID,
            family="claude-code",
            title="主会话",
            directory="/tmp",
            created_at=1_700_000_000_000,
            last_active_at=1_700_000_010_000,
            last_reply_at=1_700_000_010_000,
            status="done",
        )
    ]

    def _slow_ps():
        time.sleep(0.03)
        with cnt_lock:
            counts["ps"] += 1
        return {}, {}

    def _slow_tmux():
        time.sleep(0.02)
        with cnt_lock:
            counts["tmux"] += 1
        return {}

    def _slow_cards():
        time.sleep(0.02)
        with cnt_lock:
            counts["cards"] += 1
        return cards

    def _slow_jobs(active_only: bool = False, _reconcile: bool = True):
        assert _reconcile is False, "只读 /children 探测必须传 _reconcile=False"
        time.sleep(0.02)
        with cnt_lock:
            counts["jobs"] += 1
        return [
            AsyncDispatchJob(
                job_id="job-fast-1",
                kind="worker",
                mode="new",
                caller_session_id=SID,
                caller_employee_id=None,
                caller_cwd="/tmp",
                target_session_id=CHILD_SID,
                target_name=CHILD_SID,
                employee_id=None,
                agent="claude",
                cwd="/tmp",
                prompt="task",
                task_summary="共享快照子任务",
                status="running",
                created_at=now_iso,
                updated_at=now_iso,
            )
        ]

    def _public_relations():
        with cnt_lock:
            counts["relations"] += 1
        return [
            {
                "child": CHILD_SID,
                "parent": SID,
                "kind": "dispatch",
                "prompt_head": "共享快照子任务",
            }
        ]

    monkeypatch.setattr(session_children, "_snapshot_processes", _slow_ps)
    monkeypatch.setattr(session_children, "_tmux_panes", _slow_tmux)
    monkeypatch.setattr(record_reader, "list_sessions", _slow_cards)
    monkeypatch.setattr(async_dispatch, "list_dispatch_jobs", _slow_jobs)
    monkeypatch.setattr(workbench_titles, "load", lambda: {})
    monkeypatch.setattr(workbench_groups, "local_ops_session_ids", lambda: set())
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(coreagent_runner, "live_snapshot", lambda: [])
    monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: set())
    monkeypatch.setattr(tmux_sessions_service, "find_for_session", lambda _sid: None)
    monkeypatch.setattr(
        session_origin, "load_origin_index", lambda: OriginIndex(parents={}, workers=frozenset())
    )
    monkeypatch.setattr(session_origin, "list_ledger_relations", _public_relations, raising=False)
    # 严禁调用私有 _ledger_entries
    monkeypatch.setattr(
        session_origin,
        "_ledger_entries",
        lambda: (_ for _ in ()).throw(AssertionError("严禁直读私有 session_origin._ledger_entries()")),
    )

    barrier = threading.Barrier(8)
    results: list[dict[str, Any]] = []
    res_lock = threading.Lock()
    errors: list[Exception] = []

    def _call() -> None:
        try:
            barrier.wait(timeout=5.0)
            out = session_children.probe_session_children(SID)
            with res_lock:
                results.append(out)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t0 = time.monotonic()
    threads = [threading.Thread(target=_call) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    elapsed_ms = (time.monotonic() - t0) * 1000.0

    assert not errors
    assert len(results) == 8
    assert elapsed_ms < 500.0, f"8 路并发 /children 应远低于 500 ms，实测 {elapsed_ms:.1f} ms"
    assert counts == {"ps": 1, "tmux": 1, "cards": 1, "jobs": 1, "relations": 1}
    assert results[0]["summary"]["total_children"] == 1
    assert results[0]["child_sessions"][0]["session_id"] == CHILD_SID


# ── 6. 裸异常脱敏守卫 & 0-await async 路由守卫 ───────────────────────────────


def test_workbench_routes_static_guards_no_raw_exceptions_and_no_blocking_async() -> None:
    """静态守卫：workbench.py 零裸异常 detail=str(e)/{e}、零 0-await async def 路由、零私有 _ledger_entries 调用。"""
    wb_path = Path("src/frago/server/routes/workbench.py")
    wb_text = wb_path.read_text(encoding="utf-8")

    # 1) 零裸异常 detail
    m_all = list(re.finditer(r"detail\s*=\s*([^\n,\)]+(?:\n[^\n,\)]+){0,2})", wb_text))
    raw_hits = [
        (wb_text[: m.start()].count("\n") + 1, " ".join(m.group(1).split()))
        for m in m_all
        if any(tok in m.group(1) for tok in ("str(e", "{e", "{exc", "str(exc"))
        and "_safe_error_detail" not in m.group(1)
        and "sanitize_user_facing_error" not in m.group(1)
        and "{explicit_employee}" not in m.group(1)
    ]
    assert raw_hits == [], f"发现未净化的裸异常 detail：{raw_hits}"

    # 2) 零 0-await async def 路由
    tree = ast.parse(wb_text)
    zero_await_routes = [
        (node.lineno, node.name)
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and any(
            isinstance(d, ast.Call)
            and isinstance(d.func, ast.Attribute)
            and isinstance(d.func.value, ast.Name)
            and d.func.value.id == "router"
            for d in node.decorator_list
        )
        and not any(
            isinstance(sub, (ast.Await, ast.AsyncFor, ast.AsyncWith)) for sub in ast.walk(node)
        )
    ]
    assert zero_await_routes == [], f"发现阻塞型 0-await async def 路由：{zero_await_routes}"

    # 3) workbench.py 与 session_children.py 均不得在 AST 代码中访问私有 session_origin._ledger_entries
    sc_tree = ast.parse(
        Path("src/frago/server/services/session_children.py").read_text(encoding="utf-8")
    )
    for mod_name, mod_tree in (("workbench.py", tree), ("session_children.py", sc_tree)):
        priv_refs = [
            node.lineno
            for node in ast.walk(mod_tree)
            if isinstance(node, ast.Attribute) and node.attr == "_ledger_entries"
        ]
        assert priv_refs == [], f"{mod_name} 仍直读私有 _ledger_entries：{priv_refs}"


def test_safe_error_detail_sanitizes_paths_tracebacks_and_jargon() -> None:
    """运行期验证 _safe_error_detail 彻底剥离 Traceback、开发机绝对路径与英文底层异常。"""
    d_tb = wb_routes._safe_error_detail(
        RuntimeError('Traceback (most recent call last):\n  File "/Users/frago/a.py", line 1'),
        fallback="请稍后重试。",
        prefix="没发出去：",
    )
    assert d_tb == "没发出去：请稍后重试。"

    d_path = wb_routes._safe_error_detail(
        OSError("PermissionError: [Errno 13] Permission denied: '/Users/frago/.frago/secret'"),
        fallback="操作受限，请检查目录权限。",
    )
    assert "/Users/frago" not in d_path
    assert "PermissionError" not in d_path

    d_tmux = wb_routes._safe_error_detail(
        RuntimeError("tmux pane busy"),
        fallback="请稍后重试。",
        prefix="没发出去：",
    )
    assert "tmux" not in d_tmux.lower()


# ── 7. 跨栈后端 OpenAPI & WS 契约快照自检 ───────────────────────────────────


def test_backend_openapi_and_ws_contract_snapshot() -> None:
    """跨栈契约自检：确保核心工作台/决策/系统 OpenAPI 路由与 WS 事件词表不发生意外漂移。"""
    from frago.server.app import create_app

    app = create_app()
    schema = app.openapi()
    paths = schema.get("paths") or {}

    required_endpoints = {
        "/api/info": {"get"},
        "/api/status": {"get"},
        "/api/workbench/sessions": {"get", "post"},
        "/api/workbench/sessions/reconcile": {"post"},
        "/api/workbench/sessions/{sid}/queue": {"get", "post", "put"},
        "/api/workbench/sessions/{sid}/queue/{item_id}": {"delete"},
        "/api/workbench/sessions/{sid}/queue/resume": {"post"},
        "/api/workbench/sessions/{sid}/queue/drain": {"post"},
        "/api/workbench/sessions/{sid}/interrupt-send": {"post"},
        "/api/workbench/sessions/{sid}/callback-inbox": {"get"},
        "/api/workbench/sessions/{sid}/callback-inbox/drain": {"post"},
        "/api/workbench/sessions/{sid}/dispatches": {"get"},
        "/api/workbench/sessions/{sid}/children": {"get"},
        "/api/workbench/decisions": {"get"},
    }
    for path, methods in required_endpoints.items():
        assert path in paths, f"OpenAPI 缺失关键路径：{path}"
        present = {m.lower() for m in paths[path]}
        missing = methods - present
        assert not missing, f"OpenAPI 路径 {path} 缺失 HTTP 方法：{missing}"

    # 校验 SessionWatermarkItem 包含对账水标与运行态变更感知字段
    wm_schema = (schema.get("components") or {}).get("schemas", {}).get("SessionWatermarkItem", {})
    wm_props = set((wm_schema.get("properties") or {}).keys())
    assert {
        "session_id",
        "record_max_seq",
        "queue_rev",
        "inbox_rev",
        "dispatch_rev",
        "turn_seq",
        "abort_epoch",
        "session_stopped",
        "blocked_by_card",
        "running",
    }.issubset(wm_props)

    # 校验 WS 队列更新与会话更新常量存在且值稳定
    assert workbench_queue.WS_SESSION_QUEUE_UPDATE == "session_queue_update"
    assert MessageType.SESSION_UPDATED == "session_updated"
    assert MessageType.SESSION_TURN_DONE == "session_turn_done"
    assert MessageType.DECISION_INBOX_UPDATE == "decision_inbox_update"


def test_six_value_session_origin_output_and_no_ledger_default_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证会话列表统一透出六值 SessionOrigin（human/terminal/web/worker/schedule/channel），且无账本默认仍归 human。"""
    from frago.server.app import create_app
    from frago.session import service as session_service_mod
    from frago.session import store as session_store_mod
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
    (tmp_path / "employees").mkdir(parents=True, exist_ok=True)
    store = SessionOntologyStore(
        tmp_path / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    onto_svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_store_mod, "_DEFAULT_SESSION_STORE", store)
    monkeypatch.setattr(session_service_mod, "_DEFAULT_SESSION_SERVICE", onto_svc)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: onto_svc)
    monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: set())
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(workbench_titles, "load", lambda: {})
    monkeypatch.setattr(workbench_groups, "local_ops_session_ids", lambda: set())
    monkeypatch.setattr(wb_routes, "_observer_slots_state", lambda _sid, _fam: (False, False))
    monkeypatch.setattr(wb_routes, "_keep_watching_only", lambda _alive: None)
    monkeypatch.setattr(wb_routes, "_list_dispatch_jobs_cached", lambda **_kw: [])
    monkeypatch.setattr(async_dispatch, "list_dispatch_jobs", lambda **_kw: [])

    sids = {
        "human": "10000000-0000-4000-8000-000000000001",
        "terminal": "10000000-0000-4000-8000-000000000002",
        "web": "10000000-0000-4000-8000-000000000003",
        "worker": "10000000-0000-5000-8000-000000000004",
        "schedule": "10000000-0000-4000-8000-000000000005",
        "channel": "10000000-0000-4000-8000-000000000006",
    }
    # 无账本的 human 会话不写入 ontology store，确保默认归属语义不变
    for origin_val in ("terminal", "web", "schedule", "channel"):
        onto_svc.launch_agent_session(
            session_id=sids[origin_val],
            agent_kernel_id="agy",
            origin=origin_val,
            is_worker=False,
            cwd=str(tmp_path),
        )
    onto_svc.launch_agent_session(
        session_id=sids["worker"],
        agent_kernel_id="agy",
        origin="worker",
        is_worker=True,
        cwd=str(tmp_path),
    )

    now_ms = int(time.time() * 1000)
    cards = [
        SessionCard(
            session_id=sid,
            family="agy",
            title=f"session-{key}",
            directory=str(tmp_path),
            created_at=now_ms - 5000,
            last_active_at=now_ms - 1000,
            last_reply_at=now_ms - 1000,
            status="done",
            origin="worker" if key == "worker" else "human",
        )
        for key, sid in sids.items()
    ]
    monkeypatch.setattr(record_reader, "list_sessions", lambda: cards)
    monkeypatch.setattr(record_reader, "read_records", lambda *_a, **_k: [])

    client = TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))
    resp = client.get("/api/workbench/sessions")
    assert resp.status_code == 200
    by_sid = {row["session_id"]: row for row in resp.json()}
    for expected_origin, sid in sids.items():
        assert by_sid[sid]["origin"] == expected_origin


def test_decisions_endpoint_surfaces_need_decision_even_when_callback_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """端到端回归：同一会话既有未决决策卡又有待投递回调时，/api/workbench/decisions 必须收录该待拍板会话。"""
    monkeypatch.setenv("FRAGO_DECISION_INBOX_DIR", str(tmp_path / "decision-inbox"))
    now_ms = int(time.time() * 1000)

    async def _fake_rows() -> list[dict[str, Any]]:
        return [
            {
                "session_id": "ses-both-card-and-cb",
                "title": "同时含卡片与回调",
                "status": "idle",
                "lifecycle_state": "awaiting_input",
                "need_decision": True,
                "callback_queued": True,
                "has_running_worker": False,
                "local_ops": False,
                "origin": "human",
                "last_reply_at": now_ms - 10_000,
                "created_at": now_ms - 20_000,
                "last_active_at": now_ms - 10_000,
            },
            {
                "session_id": "ses-tool-aborted",
                "title": "工具中断会话",
                "status": "idle",
                "lifecycle_state": "idle",
                "tool_aborted": True,
                "need_decision": True,
                "callback_queued": False,
                "has_running_worker": False,
                "local_ops": False,
                "origin": "human",
                "last_reply_at": now_ms - 10_000,
                "created_at": now_ms - 20_000,
                "last_active_at": now_ms - 10_000,
            },
        ]

    card_json = json.dumps(
        {
            "frago_ui_component": "decision-card",
            "data": {
                "type": "single-choice",
                "question": "先处理哪项？",
                "options": [{"key": "A", "label": "选项 A"}],
            },
        },
        ensure_ascii=False,
    )
    monkeypatch.setattr(decisions_route, "collect_workbench_session_rows", _fake_rows)
    monkeypatch.setattr(
        decisions_route,
        "_extract_session_card_sync",
        lambda _sid: decisions_route.extract_decision_card_detail(card_json),
    )

    app = FastAPI()
    app.include_router(decisions_route.router, prefix="/api")
    client = TestClient(app, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))
    resp = client.get("/api/workbench/decisions")
    assert resp.status_code == 200
    body = resp.json()
    ids = {it["proposal_id"] for it in body["items"]}
    assert "session:ses-both-card-and-cb" in ids
    assert "session:ses-tool-aborted" not in ids
    assert body["counts"]["session"] == 1


def test_workbench_running_dispatch_count_excludes_delivering_and_aligns_with_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0 #2 回归守卫：delivering 待投递回调绝不计入 running_dispatch_count，与 Decision Inbox 100% 一致。"""
    import os
    from datetime import UTC, datetime

    from frago.server.app import create_app
    from frago.session import service as session_service_mod
    from frago.session import store as session_store_mod
    from frago.session.async_dispatch import AsyncDispatchJob
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    monkeypatch.setenv("FRAGO_HOME", str(tmp_path / ".frago"))
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(tmp_path / "employees"))
    monkeypatch.setenv("FRAGO_DECISION_INBOX_DIR", str(tmp_path / "decision-inbox"))
    (tmp_path / "employees").mkdir(parents=True, exist_ok=True)
    store = SessionOntologyStore(tmp_path / "ontology.db")
    onto_svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_store_mod, "_DEFAULT_SESSION_STORE", store)
    monkeypatch.setattr(session_service_mod, "_DEFAULT_SESSION_SERVICE", onto_svc)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: onto_svc)
    monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: set())
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(workbench_titles, "load", lambda: {})
    monkeypatch.setattr(workbench_groups, "local_ops_session_ids", lambda: set())
    monkeypatch.setattr(wb_routes, "_observer_slots_state", lambda _sid, _fam: (True, False))
    monkeypatch.setattr(wb_routes, "_has_trailing_unanswered_card", lambda sid, _ts: sid == "core_qa_dec_delivering")
    monkeypatch.setattr(wb_routes, "_keep_watching_only", lambda _alive: None)

    now_ms = int(time.time() * 1000)
    now_iso = datetime.now(UTC).isoformat()
    sid_delivering = "core_qa_dec_delivering"
    sid_running = "core_qa_live_running"

    job_delivering = AsyncDispatchJob(
        job_id="disp-delivering-01",
        kind="employee",
        mode="new",
        caller_session_id=sid_delivering,
        caller_employee_id=None,
        caller_cwd=str(tmp_path),
        target_session_id="core_qa_worker_done",
        target_name="core_qa_worker_done",
        employee_id=None,
        agent="coreagent",
        cwd=str(tmp_path),
        prompt="worker done awaiting delivery",
        task_summary="worker done awaiting delivery",
        status="delivering",
        delivery_state="queued",
        created_at=now_iso,
        updated_at=now_iso,
        completed_at=now_iso,
    )
    job_running = AsyncDispatchJob(
        job_id="disp-running-02",
        kind="employee",
        mode="new",
        caller_session_id=sid_running,
        caller_employee_id=None,
        caller_cwd=str(tmp_path),
        target_session_id="core_qa_worker_live",
        target_name="core_qa_worker_live",
        employee_id=None,
        agent="coreagent",
        cwd=str(tmp_path),
        prompt="worker actively running",
        task_summary="worker actively running",
        status="running",
        delivery_state="pending",
        watcher_pid=os.getpid(),
        created_at=now_iso,
        updated_at=now_iso,
    )
    async_dispatch.save_dispatch_job(job_delivering)
    async_dispatch.save_dispatch_job(job_running)
    # 即使活跃派发索引同时收录 delivering 与 running，行序列化必须严格排除 delivering
    idx_map = async_dispatch.list_active_dispatch_job_ids_by_caller(readonly=False)
    assert sid_delivering in idx_map
    assert sid_running in idx_map

    cards = [
        SessionCard(
            session_id=sid_delivering,
            family="coreagent",
            title="待拍板同时有待回传回执",
            directory=str(tmp_path),
            created_at=now_ms - 5000,
            last_active_at=now_ms - 1000,
            last_reply_at=now_ms - 1000,
            status="done",
            origin="human",
        ),
        SessionCard(
            session_id=sid_running,
            family="coreagent",
            title="确有在跑子任务",
            directory=str(tmp_path),
            created_at=now_ms - 5000,
            last_active_at=now_ms - 1000,
            last_reply_at=now_ms - 1000,
            status="done",
            origin="human",
        ),
    ]
    monkeypatch.setattr(record_reader, "list_sessions", lambda: cards)
    monkeypatch.setattr(record_reader, "read_records", lambda *_a, **_k: [])

    client = TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))
    resp = client.get("/api/workbench/sessions")
    assert resp.status_code == 200
    by_sid = {r["session_id"]: r for r in resp.json()}

    row_deliv = by_sid[sid_delivering]
    assert row_deliv["running_dispatch_count"] == 0
    assert row_deliv["has_running_worker"] is False
    assert row_deliv["callback_queued"] is True
    assert row_deliv["need_decision"] is True
    assert decisions_route._is_session_waiting(row_deliv) is True

    row_run = by_sid[sid_running]
    assert row_run["running_dispatch_count"] == 1
    assert row_run["has_running_worker"] is True
    assert decisions_route._is_session_waiting(row_run) is False


def test_safe_error_detail_sanitizes_raw_english_os_and_profiles_errors() -> None:
    """P2 回归守卫：零先验 profiles.json 缺失与纯英文 Rust/POSIX os error 必须脱敏为大白话中文。"""
    msg_profiles = wb_routes._safe_error_detail(
        RuntimeError("profiles.json unreadable: No such file or directory (os error 2)"),
        fallback="发送失败，请稍后重试。",
        log_context="test profiles missing",
    )
    assert "os error" not in msg_profiles.lower()
    assert "No such file" not in msg_profiles
    assert "模型连接" in msg_profiles

    msg_os = wb_routes._safe_error_detail(
        RuntimeError("socket bind failed: Permission denied (os error 13)"),
        fallback="当前操作暂时不可用，请稍后重试。",
        log_context="test raw os error",
    )
    assert msg_os == "当前操作暂时不可用，请稍后重试。"

