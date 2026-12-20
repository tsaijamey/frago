"""Phase 1 Gate 2-4 后端单调水标与批量只读对账测试（PM-RELEASE-20261216-SESSION-LEDGER-2）。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.server.routes import workbench as wb_routes
from frago.server.services import workbench_queue
from frago.server.websocket import get_server_boot_id
from frago.session import async_dispatch, record_reader
from frago.session.unified_record import UnifiedRecord

SID = "e633fe4e-7114-4d3c-aba0-5e9287460717"
MISSING_SID = "11111111-2222-4333-8444-555555555555"


def _rec(seq: int, kind: str, payload: dict[str, Any]) -> UnifiedRecord:
    return UnifiedRecord(
        id=f"r-{seq}",
        session_id=SID,
        group_id=f"g-{seq}",
        seq=seq,
        ts=1_700_000_000_000 + seq * 1000,
        kind=kind,
        agent_path=[],
        payload=payload,
    )


@pytest.fixture
def isolated_phase1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workbench_queue.reset_runtime_state()
    monkeypatch.setattr(workbench_queue, "_sender_override", None)
    monkeypatch.setattr(
        workbench_queue, "queue_dir", lambda sid: tmp_path / "queues" / sid
    )
    monkeypatch.setattr(
        async_dispatch, "dispatch_store_dir_readonly", lambda: tmp_path / "dispatches"
    )
    monkeypatch.setattr(
        async_dispatch, "dispatch_store_dir", lambda: (tmp_path / "dispatches").mkdir(parents=True, exist_ok=True) or (tmp_path / "dispatches")
    )
    monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)

    records_store: dict[str, list[UnifiedRecord]] = {
        SID: [
            _rec(1, "user.say", {"text": "开始巡检"}),
            _rec(2, "agent.say", {"text": "已派发巡检任务"}),
        ]
    }

    def _detect_family(sid: str) -> str:
        if sid in (SID, MISSING_SID) or sid.startswith("s-"):
            return "agy"
        raise record_reader.UnknownSessionFamily(f"unknown {sid}")

    monkeypatch.setattr(record_reader, "detect_family", _detect_family)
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
    client = TestClient(app)
    yield client, records_store, tmp_path
    workbench_queue.reset_runtime_state()


def test_queue_rev_monotonic_across_all_mutations(isolated_phase1) -> None:
    _client, _records_store, _tmp = isolated_phase1
    assert workbench_queue.current_queue_rev(SID) == 0

    it1 = workbench_queue.enqueue(SID, text="第一条", prompt="第一条", auto_schedule=False)
    r1 = workbench_queue.current_queue_rev(SID)
    assert r1 == 1

    it2 = workbench_queue.enqueue(SID, text="第二条", prompt="第二条", auto_schedule=False)
    r2 = workbench_queue.current_queue_rev(SID)
    assert r2 == 2

    workbench_queue.reorder_queue(SID, [it2["id"], it1["id"]])
    r3 = workbench_queue.current_queue_rev(SID)
    assert r3 == 3

    sus = workbench_queue.suspend_queue(SID)
    assert sus["queue_rev"] == 4
    res = workbench_queue.resume_queue(SID)
    assert res["queue_rev"] == 5

    popped = workbench_queue.pop_earliest(SID)
    assert popped is not None and popped["id"] == it2["id"]
    assert workbench_queue.current_queue_rev(SID) == 6

    workbench_queue.prepend_item(SID, popped)
    assert workbench_queue.current_queue_rev(SID) == 7

    workbench_queue.remove_item(SID, it1["id"])
    assert workbench_queue.current_queue_rev(SID) == 8

    q_state = workbench_queue.evaluate_queue_state(SID)
    assert q_state["queue_rev"] == 8


def test_inbox_rev_monotonic_and_physically_separated(isolated_phase1) -> None:
    _client, _records_store, tmp_path = isolated_phase1
    assert async_dispatch.get_caller_inbox_rev(SID) == 0

    job = async_dispatch.AsyncDispatchJob(
        job_id="disp-test-001",
        kind="worker",
        mode="new",
        caller_session_id=SID,
        caller_employee_id="frago-developer",
        caller_cwd="/tmp",
        target_session_id="worker-1",
        target_name="worker-1",
        employee_id=None,
        agent="coreagent",
        cwd="/tmp",
        prompt="test prompt",
        task_summary="test summary",
        status="delivering",
        delivery_state="queued",
    )
    async_dispatch.save_dispatch_job(job)
    assert async_dispatch.get_caller_inbox_rev(SID) == 1

    job.delivery_state = "delivering"
    async_dispatch.save_dispatch_job(job)
    assert async_dispatch.get_caller_inbox_rev(SID) == 2

    # 物理隔离：inbox_rev 写入独立 _inbox_revs，绝不污染 workbench-queue.json
    assert workbench_queue.current_queue_rev(SID) == 0
    assert not (tmp_path / "queues" / SID / "workbench-queue.json").exists()


def test_reconcile_endpoint_shadow_parity_delta_and_guardrails(isolated_phase1) -> None:
    client, records_store, _tmp = isolated_phase1
    boot_id = get_server_boot_id()

    # 1. 超过 30 场必须拒绝 400
    over = client.post(
        "/api/workbench/sessions/reconcile",
        json={
            "client_boot_id": boot_id,
            "sessions": [{"session_id": f"s-{i}"} for i in range(31)],
        },
    )
    assert over.status_code == 400

    # 2. 空列表、重复 session_id 或路径穿越非法 session_id 必须拒绝 400
    assert client.post("/api/workbench/sessions/reconcile", json={"sessions": []}).status_code == 400
    assert (
        client.post(
            "/api/workbench/sessions/reconcile",
            json={"sessions": [{"session_id": SID}, {"session_id": SID}]},
        ).status_code
        == 400
    )
    for bad_sid in ("core_../../etc/passwd", "ses_../secret", "core_a/b", "..", "../x"):
        assert (
            client.post(
                "/api/workbench/sessions/reconcile",
                json={"sessions": [{"session_id": bad_sid}]},
            ).status_code
            == 400
        ), f"非法路径穿越 session_id 未被契约拦截：{bad_sid}"

    # 3. 案例 A 影子等价验证：入队 -> 对账 -> 出队 -> 再次对账
    enq = client.post(f"/api/workbench/sessions/{SID}/queue", json={"text": "停止监控，整理今天事务"})
    assert enq.status_code == 200
    q_rev_1 = enq.json()["queue_rev"]
    assert q_rev_1 >= 1

    # 首次对账（boot_id 不匹配或 0 水标）应返回完整 queue / inbox / records_delta 与 missing
    r_full = client.post(
        "/api/workbench/sessions/reconcile",
        json={
            "client_boot_id": "old-boot-id",
            "sessions": [
                {"session_id": SID, "record_max_seq": 0, "queue_rev": 0, "inbox_rev": 0},
                {"session_id": MISSING_SID, "record_max_seq": 0, "queue_rev": 0, "inbox_rev": 0},
            ],
        },
    )
    assert r_full.status_code == 200
    body = r_full.json()
    assert body["server_boot_id"] == boot_id
    assert body["results"][MISSING_SID] == {"missing": True}

    sid_res = body["results"][SID]
    # Gate 2 影子等价：reconcile 返回的 queue/inbox 与旧单接口完全等价
    old_queue = client.get(f"/api/workbench/sessions/{SID}/queue").json()
    old_inbox = client.get(f"/api/workbench/sessions/{SID}/callback-inbox").json()
    assert sid_res["queue"]["items"] == old_queue["items"]
    assert sid_res["queue"]["queue_rev"] == old_queue["queue_rev"]
    assert sid_res["inbox"]["count"] == old_inbox["count"]
    assert sid_res["inbox"]["inbox_rev"] == old_inbox["inbox_rev"]
    assert len(sid_res["records_delta"]) == 2
    assert sid_res["watermark"]["record_max_seq"] == 2

    # 4. 同 boot_id 且水标完全对齐时返回 unchanged=True，且严格只读不改变 queue_rev
    wm = sid_res["watermark"]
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
    assert r_same.status_code == 200
    assert r_same.json()["results"][SID] == {"unchanged": True}
    assert workbench_queue.current_queue_rev(SID) == q_rev_1

    # 5. 后端弹出队列并新增一条 user.say 记录后，只回传落后的 delta 切片
    popped = workbench_queue.pop_earliest(SID)
    assert popped is not None
    records_store[SID].append(_rec(3, "user.say", {"text": "停止监控，整理今天事务"}))

    r_delta = client.post(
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
    assert r_delta.status_code == 200
    d_entry = r_delta.json()["results"][SID]
    assert d_entry["queue"]["items"] == []
    assert d_entry["queue"]["queue_rev"] == q_rev_1 + 1
    assert [r["seq"] for r in d_entry["records_delta"]] == [3]
    assert "inbox" not in d_entry  # 未变化的切片不冗余下发


def test_reconcile_is_strictly_readonly_zero_disk_writes(isolated_phase1) -> None:
    """F-01 回归验证：无论空会话还是不存在会话，POST /reconcile 严禁向磁盘创建任何目录或 .lock 文件。"""
    client, _records_store, tmp_path = isolated_phase1
    boot_id = get_server_boot_id()

    def _snapshot_tree(root: Path) -> set[str]:
        if not root.exists():
            return set()
        return {str(p.relative_to(root)) for p in root.rglob("*")}

    before = _snapshot_tree(tmp_path)
    res = client.post(
        "/api/workbench/sessions/reconcile",
        json={
            "client_boot_id": boot_id,
            "sessions": [
                {"session_id": SID, "record_max_seq": 0, "queue_rev": 0, "inbox_rev": 0},
                {"session_id": MISSING_SID, "record_max_seq": 0, "queue_rev": 0, "inbox_rev": 0},
                {"session_id": "core_not_exists_xyz", "record_max_seq": 0, "queue_rev": 0, "inbox_rev": 0},
            ],
        },
    )
    assert res.status_code == 200
    body = res.json()["results"]
    assert body[MISSING_SID] == {"missing": True}
    assert body["core_not_exists_xyz"] == {"missing": True}
    assert SID in body

    after = _snapshot_tree(tmp_path)
    created = sorted(after - before)
    assert created == [], f"reconcile 不得产生任何磁盘写入或 .lock 文件，实得新增：{created}"


def test_reconcile_inbox_cache_consistency_within_ttl(
    isolated_phase1, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-02 回归验证：启用 5 秒派发单缓存时，新落盘回执在 5 秒窗内对账必须返回新水标与对应回执内容。"""
    client, _records_store, _tmp = isolated_phase1
    boot_id = get_server_boot_id()

    monkeypatch.setattr(wb_routes, "_ALLOW_SESSION_ROWS_CACHE_IN_TESTS", True)
    monkeypatch.setattr(wb_routes, "_DISPATCH_JOBS_CACHE", None)

    # 1. 空态预热缓存与首次对账
    r0 = client.post(
        "/api/workbench/sessions/reconcile",
        json={
            "client_boot_id": "boot-0",
            "sessions": [{"session_id": SID, "record_max_seq": 0, "queue_rev": 0, "inbox_rev": 0}],
        },
    )
    assert r0.status_code == 200
    assert r0.json()["results"][SID]["inbox"]["inbox_rev"] == 0
    assert r0.json()["results"][SID]["inbox"]["count"] == 0
    # 同步预热路由级 5 秒派发单缓存
    assert wb_routes._list_dispatch_jobs_cached() == []

    # 2. 模拟跨进程落盘待送达异步回执单（在 5 秒缓存窗口内）
    job = async_dispatch.AsyncDispatchJob(
        job_id="disp-f02-001",
        kind="worker",
        mode="new",
        caller_session_id=SID,
        caller_employee_id="frago-developer",
        caller_cwd="/tmp",
        target_session_id="worker-f02",
        target_name="worker-f02",
        employee_id=None,
        agent="coreagent",
        cwd="/tmp",
        prompt="f02 prompt",
        task_summary="f02 summary",
        status="delivering",
        delivery_state="queued",
    )
    async_dispatch.save_dispatch_job(job)

    # 验证普通缓存路径也因真实目录 mtime 变化立即失效
    cached_jobs = wb_routes._list_dispatch_jobs_cached()
    assert len(cached_jobs) == 1 and cached_jobs[0].job_id == "disp-f02-001"

    # 3. 立即调用对账：绝不允许出现 inbox_rev=1 搭配 count=0 的撕裂
    r1 = client.post(
        "/api/workbench/sessions/reconcile",
        json={
            "client_boot_id": boot_id,
            "sessions": [{"session_id": SID, "record_max_seq": 2, "queue_rev": 0, "inbox_rev": 0}],
        },
    )
    assert r1.status_code == 200
    entry = r1.json()["results"][SID]
    assert entry["inbox"]["inbox_rev"] == 1
    assert entry["inbox"]["count"] == 1
    assert entry["inbox"]["items"][0]["job_id"] == "disp-f02-001"

    # 4. 持新水标 inbox_rev=1 二次对账返回 unchanged=True
    r2 = client.post(
        "/api/workbench/sessions/reconcile",
        json={
            "client_boot_id": boot_id,
            "sessions": [{"session_id": SID, "record_max_seq": 2, "queue_rev": 0, "inbox_rev": 1}],
        },
    )
    assert r2.status_code == 200
    assert r2.json()["results"][SID] == {"unchanged": True}


def test_readonly_callback_inbox_and_reconcile_reuse_cache_and_invalidate_on_write(
    isolated_phase1, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-1 回归验证：readonly 对账与 callback-inbox 命中复合印记只读缓存、避免全盘穿透，且跨进程写盘立即失效。"""
    client, _records_store, _tmp = isolated_phase1
    boot_id = get_server_boot_id()

    monkeypatch.setattr(wb_routes, "_ALLOW_SESSION_ROWS_CACHE_IN_TESTS", True)
    monkeypatch.setattr(wb_routes, "_DISPATCH_JOBS_CACHE", None)

    real_list = async_dispatch.list_dispatch_jobs
    calls: list[tuple[bool, bool]] = []

    def _counting_list(*, active_only: bool = False, _reconcile: bool = True, **kwargs):
        calls.append((bool(active_only), bool(_reconcile)))
        return real_list(active_only=active_only, _reconcile=_reconcile, **kwargs)

    monkeypatch.setattr(async_dispatch, "list_dispatch_jobs", _counting_list)

    # 先写一条已完成历史派发单确保目录存在
    done_job = async_dispatch.AsyncDispatchJob(
        job_id="disp-hist-done-001",
        kind="worker",
        mode="new",
        caller_session_id=SID,
        caller_employee_id="frago-developer",
        caller_cwd="/tmp",
        target_session_id="worker-done",
        target_name="worker-done",
        employee_id=None,
        agent="coreagent",
        cwd="/tmp",
        prompt="done",
        task_summary="done",
        status="completed",
        delivery_state="delivered",
    )
    async_dispatch.save_dispatch_job(done_job)
    calls.clear()

    # 连续多次调用 callback-inbox 与 reconcile（目录与 revs 均未变化）：只应扫描一次且 active_only=True, _reconcile=False
    for _ in range(3):
        resp = client.get(f"/api/workbench/sessions/{SID}/callback-inbox")
        assert resp.status_code == 200
        assert resp.json()["count"] == 0

    for _ in range(2):
        resp = client.post(
            "/api/workbench/sessions/reconcile",
            json={
                "client_boot_id": boot_id,
                "sessions": [{"session_id": SID, "record_max_seq": 2, "queue_rev": 0, "inbox_rev": 1}],
            },
        )
        assert resp.status_code == 200

    assert calls == [(True, False)], f"同印记只读热路径应仅穿透 1 次并走 active_only=True/_reconcile=False，实得：{calls}"

    # 模拟新回执落盘：复合印记立即变更，缓存必须立即失效并返回新回执
    delivering_job = async_dispatch.AsyncDispatchJob(
        job_id="disp-live-delivering-002",
        kind="worker",
        mode="new",
        caller_session_id=SID,
        caller_employee_id="frago-developer",
        caller_cwd="/tmp",
        target_session_id="worker-live",
        target_name="worker-live",
        employee_id=None,
        agent="coreagent",
        cwd="/tmp",
        prompt="live",
        task_summary="live summary",
        status="delivering",
        delivery_state="queued",
    )
    async_dispatch.save_dispatch_job(delivering_job)

    resp_after = client.get(f"/api/workbench/sessions/{SID}/callback-inbox")
    assert resp_after.status_code == 200
    body = resp_after.json()
    assert body["count"] == 1
    assert body["items"][0]["job_id"] == "disp-live-delivering-002"
    assert len(calls) == 2


def test_dispatch_jobs_cached_single_flight_under_concurrency(
    isolated_phase1, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-1 回归验证：冷缓存并发请求通过单飞锁合并为 1 次底层扫描，避免线程池惊群。"""
    import threading
    import time

    _client, _records_store, _tmp = isolated_phase1
    monkeypatch.setattr(wb_routes, "_ALLOW_SESSION_ROWS_CACHE_IN_TESTS", True)
    monkeypatch.setattr(wb_routes, "_DISPATCH_JOBS_CACHE", None)

    # 创建派发目录使缓存路径生效
    async_dispatch.dispatch_store_dir().mkdir(parents=True, exist_ok=True)

    scan_count = 0
    scan_lock = threading.Lock()
    barrier = threading.Barrier(6)

    def _slow_list(*, active_only: bool = False, _reconcile: bool = True, **kwargs):
        nonlocal scan_count
        time.sleep(0.05)
        with scan_lock:
            scan_count += 1
        return []

    monkeypatch.setattr(async_dispatch, "list_dispatch_jobs", _slow_list)

    errors: list[Exception] = []

    def _worker() -> None:
        try:
            barrier.wait(timeout=3.0)
            wb_routes._list_dispatch_jobs_cached(
                force_refresh=False,
                reconcile_superseded=False,
                active_only=True,
            )
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert not errors
    assert scan_count == 1, f"6 路并发冷缓存请求应合并为 1 次扫描，实得：{scan_count}"


def test_callback_inbox_drain_broadcasts_session_updated_and_cache_defensive_copy(
    isolated_phase1, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HIGH-3 + LOW-1 回归验证：callback-inbox/drain 广播 SESSION_UPDATED，且派发单缓存隔离目录并返回防御副本。"""
    from frago.server.websocket import MessageType, manager

    client, _records_store, tmp = isolated_phase1
    monkeypatch.setattr(wb_routes, "_ALLOW_SESSION_ROWS_CACHE_IN_TESTS", True)
    monkeypatch.setattr(wb_routes, "_DISPATCH_JOBS_CACHE", None)

    broadcasts: list[dict[str, Any]] = []

    async def _fake_broadcast(msg: dict[str, Any]) -> None:
        broadcasts.append(msg)

    monkeypatch.setattr(manager, "broadcast", _fake_broadcast)

    job = async_dispatch.AsyncDispatchJob(
        job_id="disp-high3-001",
        kind="worker",
        mode="new",
        caller_session_id=SID,
        caller_employee_id="frago-developer",
        caller_cwd="/tmp",
        target_session_id="worker-high3",
        target_name="worker-high3",
        employee_id=None,
        agent="coreagent",
        cwd="/tmp",
        prompt="high3",
        task_summary="high3 summary",
        status="delivering",
        delivery_state="queued",
    )
    async_dispatch.save_dispatch_job(job)

    # 1. 验证 LOW-1：缓存返回副本，调用方篡改返回列表不会污染缓存
    first_copy = wb_routes._list_dispatch_jobs_cached(
        force_refresh=False,
        reconcile_superseded=False,
        active_only=True,
    )
    assert len(first_copy) == 1
    first_copy.clear()
    second_copy = wb_routes._list_dispatch_jobs_cached(
        force_refresh=False,
        reconcile_superseded=False,
        active_only=True,
    )
    assert len(second_copy) == 1 and second_copy[0].job_id == "disp-high3-001"

    # 切换不同派发目录时按绝对路径隔离缓存桶（即便 mtime 相同也不串桶）
    alt_dir = tmp / "alt-dispatches"
    alt_dir.mkdir(parents=True, exist_ok=True)
    orig_dir_fn = async_dispatch.dispatch_store_dir_readonly
    monkeypatch.setattr(async_dispatch, "dispatch_store_dir_readonly", lambda: alt_dir)
    assert (
        wb_routes._list_dispatch_jobs_cached(
            force_refresh=False,
            reconcile_superseded=False,
            active_only=True,
        )
        == []
    )
    monkeypatch.setattr(async_dispatch, "dispatch_store_dir_readonly", orig_dir_fn)

    # 2. 验证 HIGH-3：POST /callback-inbox/drain 触发 SESSION_UPDATED 广播
    resp = client.post(f"/api/workbench/sessions/{SID}/callback-inbox/drain")
    assert resp.status_code == 200
    matched = [
        m
        for m in broadcasts
        if m.get("type") == MessageType.SESSION_UPDATED
        and (m.get("data") or {}).get("session_id") == SID
        and (m.get("data") or {}).get("reason") == "callback_inbox"
    ]
    assert len(matched) == 1, f"期望广播 1 条 SESSION_UPDATED，实得：{broadcasts}"
    assert matched[0]["data"]["inbox_rev"] >= 1
