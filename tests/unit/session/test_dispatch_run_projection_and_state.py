"""Backend contract, 7-boundary, and security guardrail tests for PM-RELEASE-20261223-DISPATCH-CARD-AND-STATE-1."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.ontology import (
    DISPATCH_PROJECTION_FORBIDDEN_FIELDS,
    DISPATCH_RUN_PROJECTION_FIELDS,
    DISPATCH_RUN_STATES,
    ActionContractError,
    OntologyIntrospector,
    build_reconcile_session_projections_contract,
    load_ontology_schema,
    ontological_action,
    project_dispatch_run_dict,
)
from frago.server.routes import workbench as wb_routes
from frago.server.services import callback_inbox_dispatcher, tmux_sessions_service, workbench_queue
from frago.server.websocket import MessageType, get_server_boot_id, manager
from frago.session import async_dispatch, record_reader
from frago.session.unified_record import UnifiedRecord

PARENT_SID = "e366e8d4-e317-42bf-80db-97329e25435c"
CHILD_SID_1 = "596f04e1-1111-42bf-80db-97329e254001"
CHILD_SID_2 = "596f04e1-2222-42bf-80db-97329e254002"
HANDLE_SID = "186777e0-3333-42bf-80db-97329e254003"


def _make_record(seq: int, kind: str, payload: dict[str, Any]) -> UnifiedRecord:
    return UnifiedRecord(
        id=f"rec-{seq}",
        session_id=PARENT_SID,
        group_id=f"grp-{seq}",
        seq=seq,
        ts=1_766_000_000_000 + seq * 1000,
        kind=kind,
        agent_path=[],
        payload=payload,
    )


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    frago_home = tmp_path / "frago_home"
    monkeypatch.setenv("FRAGO_HOME", str(frago_home))
    async_dispatch.clear_dispatch_cache()
    workbench_queue.reset_runtime_state()
    monkeypatch.setattr(workbench_queue, "_sender_override", None)
    monkeypatch.setattr(workbench_queue, "queue_dir", lambda sid: tmp_path / "queues" / sid)
    monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)
    monkeypatch.setattr(wb_routes, "_DISPATCH_JOBS_CACHE", None)

    records_store: dict[str, list[UnifiedRecord]] = {
        PARENT_SID: [
            _make_record(1, "user.say", {"text": "请并行派遣任务"}),
            _make_record(2, "agent.say", {"text": "正在派遣后台任务"}),
        ]
    }

    def _detect_family(sid: str) -> str:
        if sid in (PARENT_SID, CHILD_SID_1, CHILD_SID_2, HANDLE_SID) or sid.startswith("core_"):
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
    yield client, records_store, tmp_path, frago_home
    async_dispatch.clear_dispatch_cache()
    workbench_queue.reset_runtime_state()


def _make_job(
    job_id: str,
    *,
    caller_sid: str = PARENT_SID,
    target_sid: str = CHILD_SID_1,
    kind: str = "employee",
    mode: str = "ask",
    agent: str = "agy",
    status: str = "running",
    delivery_state: str = "queued",
    expects_callback: bool = True,
    prompt: str = "执行后端任务",
    user_prompt: str | None = "执行后端任务",
    prompt_file: str | None = None,
    model: str | None = "gemini-4-hydrogen-xhigh",
    model_source: str = "role_default",
    profile_id: str | None = "official",
    profile_name: str | None = "Antigravity Official",
    env_list: list[str] | None = None,
    **extra: Any,
) -> async_dispatch.AsyncDispatchJob:
    return async_dispatch.AsyncDispatchJob(
        job_id=job_id,
        kind=kind,
        mode=mode,
        caller_session_id=caller_sid,
        caller_employee_id="frago-pm",
        caller_cwd="/tmp/repo",
        target_session_id=target_sid,
        target_name="frago-developer" if kind == "employee" else target_sid,
        employee_id="frago-developer" if kind in ("employee", "clone") else None,
        agent=agent,
        cwd="/tmp/repo",
        prompt=prompt,
        task_summary=(user_prompt or prompt)[:240],
        model=model,
        profile_id=profile_id,
        profile_name=profile_name,
        model_source=model_source,
        prompt_source="file" if prompt_file else "inline",
        prompt_file=prompt_file,
        user_prompt=user_prompt,
        expects_callback=expects_callback,
        launch_handle=extra.pop("launch_handle", target_sid),
        status=status,
        delivery_state=delivery_state,
        env_list=list(env_list if env_list is not None else ["ANTHROPIC_API_KEY=sk-secret-do-not-leak"]),
        **extra,
    )


def test_ontology_schema_and_projection_whitelist_forbid_env_list() -> None:
    """本体 schema 声明 DispatchRunProcess/DispatchRunState/dispatch_rev，投影与对账契约硬过滤 env_list。"""
    schema = load_ontology_schema()
    assert OntologyIntrospector(schema).validate_schema_integrity() == []

    processes = {c["class_id"]: c for c in schema["domain_classes"]["Occurrent.Process"]}
    states = {
        c["class_id"]: c
        for c in schema["domain_classes"]["Continuant.DependentContinuant.QualityState"]
    }
    assert "DispatchRunProcess" in processes
    assert "DispatchRunState" in states
    assert set(states["DispatchRunState"]["allowed_values"]) == set(DISPATCH_RUN_STATES)
    assert "dispatch_rev" in processes["AgentSessionProcess"]["audit_fields"]

    raw_job = _make_job(
        "disp-sec000000001",
        env_list=["ANTHROPIC_API_KEY=sk-top-secret", "OPENAI_API_KEY=sk-nope"],
    ).to_dict()
    raw_job["api_key"] = "sk-raw-leak"
    proj = project_dispatch_run_dict(raw_job, employee_title="frago Developer")
    pub = proj.to_public_dict()

    assert tuple(pub.keys()) == DISPATCH_RUN_PROJECTION_FIELDS
    assert not (set(pub.keys()) & DISPATCH_PROJECTION_FORBIDDEN_FIELDS)
    assert "sk-top-secret" not in json.dumps(pub)
    assert pub["employee_title"] == "frago Developer"
    assert pub["state"] == "running"
    assert pub["awaiting_callback"] is True

    # reconcile 契约后置门禁必须拦截混入 env_list 的 dispatches 切片
    contract = build_reconcile_session_projections_contract()

    @ontological_action(contract)
    def _bad_reconcile(*, client_boot_id: str | None, watermarks: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "server_boot_id": "boot-1",
            "server_time_ms": 1700000000000,
            "results": {
                PARENT_SID: {
                    "dispatches": {
                        "items": [{"job_id": "disp-leak", "env_list": ["ANTHROPIC_API_KEY=sk-1"]}]
                    }
                }
            },
        }

    with pytest.raises(ActionContractError):
        _bad_reconcile(
            client_boot_id="boot-1",
            watermarks=[{"session_id": PARENT_SID, "dispatch_rev": 0}],
        )


def test_dispatches_endpoint_active_index_and_claim_jump_ready(isolated_env) -> None:
    """验证 GET /dispatches 契约、按父会话轻量活跃索引与认领型内核 session_jump_ready 演进。"""
    client, _records, _tmp, _home = isolated_env

    # 1. 新派 agy 未认领时 session_jump_ready=False；同时放一条已完成历史单与一条等决策卡单
    j_unclaimed = _make_job(
        "disp-claim0000001",
        target_sid=HANDLE_SID,
        launch_handle=HANDLE_SID,
        session_jump_ready=False,
        claimed_at=None,
        created_at="2026-12-23T02:36:10Z",
    )
    j_decision = _make_job(
        "disp-decis0000002",
        target_sid=CHILD_SID_2,
        blocked_reason="decision_card",
        created_at="2026-12-23T02:36:20Z",
    )
    j_delivered = _make_job(
        "disp-done00000003",
        target_sid="596f04e1-9999-42bf-80db-97329e254099",
        status="completed",
        delivery_state="delivered",
        execution_completed_at="2026-12-23T02:35:00Z",
        delivered_at="2026-12-23T02:35:05Z",
        created_at="2026-12-23T02:34:00Z",
    )
    async_dispatch.save_dispatch_job(j_unclaimed)
    async_dispatch.save_dispatch_job(j_decision)
    async_dispatch.save_dispatch_job(j_delivered)

    # 零 sidecar 污染检查：async_dispatches 目录内只有 3 个任务单 JSON
    dir_files = sorted(p.name for p in async_dispatch.dispatch_store_dir().iterdir())
    assert dir_files == ["disp-claim0000001.json", "disp-decis0000002.json", "disp-done00000003.json"]

    # 播种并验证轻量活跃索引仅收录非终态 2 条
    active_map = async_dispatch.list_active_dispatch_job_ids_by_caller(readonly=False)
    assert active_map[PARENT_SID] == ["disp-claim0000001", "disp-decis0000002"]
    assert [j.job_id for j in async_dispatch.list_active_dispatches_for_caller(PARENT_SID)] == [
        "disp-claim0000001",
        "disp-decis0000002",
    ]

    resp = client.get(f"/api/workbench/sessions/{PARENT_SID}/dispatches")
    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == PARENT_SID
    assert body["server_boot_id"] == get_server_boot_id()
    assert body["dispatch_rev"] == 3
    assert body["active_count"] == 2
    assert body["awaiting_decision_count"] == 1
    assert body["stalled_count"] == 0
    assert body["awaiting_delivery_count"] == 0
    # 按 created_at 升序
    assert [it["job_id"] for it in body["items"]] == [
        "disp-done00000003",
        "disp-claim0000001",
        "disp-decis0000002",
    ]
    by_id = {it["job_id"]: it for it in body["items"]}
    assert by_id["disp-claim0000001"]["session_jump_ready"] is False
    assert by_id["disp-claim0000001"]["launch_handle"] == HANDLE_SID
    assert by_id["disp-decis0000002"]["state"] == "awaiting_child_decision"
    assert by_id["disp-done00000003"]["state"] == "callback_delivered"
    assert by_id["disp-done00000003"]["awaiting_callback"] is False
    assert by_id["disp-done00000003"]["execution_outcome"] == "succeeded"
    assert all("env_list" not in it for it in body["items"])

    # 2. 认领真实 session_id：保留原 launch_handle，点亮 session_jump_ready，递增 dispatch_rev
    updated_ids = async_dispatch.sync_claimed_target_session_id(HANDLE_SID, CHILD_SID_1)
    assert updated_ids == ["disp-claim0000001"]
    resp2 = client.get(f"/api/workbench/sessions/{PARENT_SID}/dispatches")
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["dispatch_rev"] == 4
    claimed_item = next(it for it in body2["items"] if it["job_id"] == "disp-claim0000001")
    assert claimed_item["target_session_id"] == CHILD_SID_1
    assert claimed_item["launch_handle"] == HANDLE_SID
    assert claimed_item["session_jump_ready"] is True
    assert claimed_item["claimed_at"] is not None


@pytest.mark.parametrize("command", ["show", "ask"])
@pytest.mark.parametrize("short", [False, True])
def test_read_claimed_worker_by_launch_handle(isolated_env, monkeypatch, command, short):
    from click.testing import CliRunner

    from frago.agent_driver.kernel_backend import KernelTurn
    from frago.cli.session_commands import session_group
    from frago.session import agy_store

    _, records, tmp_path, _ = isolated_env
    assert agy_store.put_binding(HANDLE_SID, CHILD_SID_1, str(tmp_path))
    card = record_reader.SessionCard(CHILD_SID_1, "agy", "worker", str(tmp_path), 1000, 2000)
    records[CHILD_SID_1] = [_make_record(1, "agent.say", {"text": "已完成"})]
    monkeypatch.setattr(record_reader, "list_sessions", lambda: [card])
    monkeypatch.setattr(
        "frago.agent_driver.kernel_backend.run_chat_turn",
        lambda *a, **kw: KernelTurn(text="已完成", status="ok", duration_ms=1),
    )
    args = [command, HANDLE_SID[:8] if short else HANDLE_SID, "--json"]
    if command == "ask":
        args.append("进展如何")
    result = CliRunner().invoke(session_group, args)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert (payload["metadata"] if command == "show" else payload)["session_id"] == CHILD_SID_1


def test_read_handle_only_when_unambiguous_and_after_native_lookup(isolated_env):
    from frago.session.session_origin import session_read_candidates

    first = _make_job(
        "disp-claimed-first", target_sid=CHILD_SID_1, launch_handle=HANDLE_SID, session_jump_ready=True
    )
    async_dispatch.save_dispatch_job(first)
    # A parent lookup may have primed the snapshot before the first handle lookup.
    assert CHILD_SID_1 in async_dispatch.latest_dispatch_parents_by_target()
    prefix = HANDLE_SID[:8]
    assert list(session_read_candidates(prefix)) == [prefix, CHILD_SID_1]
    second = _make_job(
        "disp-claimed-second", target_sid=CHILD_SID_2, launch_handle=HANDLE_SID[:-1] + "4",
        session_jump_ready=True,
    )
    async_dispatch.save_dispatch_job(second)
    assert list(session_read_candidates(prefix)) == [prefix]
    assert list(session_read_candidates(HANDLE_SID)) == [HANDLE_SID, CHILD_SID_1]


@pytest.mark.parametrize("claim", ["hook", "turn"])
def test_watcher_keeps_the_claim_that_arrived_during_a_worker_turn(
    isolated_env, monkeypatch: pytest.MonkeyPatch, claim
) -> None:
    from frago.cli import agent_command
    from frago.session import agy_store, session_origin

    job = _make_job(
        "disp-worker-claim",
        kind="worker",
        mode="new",
        target_sid=HANDLE_SID,
        session_jump_ready=False,
    )
    path = async_dispatch.save_dispatch_job(job)
    assert session_origin.record_relation(
        kind="dispatch", child_session_id=HANDLE_SID, parent_session_id=PARENT_SID,
        agent_type=job.agent, cwd=job.cwd,
    )
    claims = []

    def run_turn(prompt, **kwargs):
        if claim == "hook":
            assert agy_store.put_binding(HANDLE_SID, CHILD_SID_1, job.cwd)
            claimed = async_dispatch.load_dispatch_job(path)
            assert claimed is not None and claimed.session_jump_ready
            claims.append(claimed.claimed_at)
        return CHILD_SID_1, "ok", "完成任务"

    monkeypatch.setattr(agent_command, "_run_worker_turn_sync", run_turn)
    monkeypatch.setattr(async_dispatch, "deliver_callback_to_session", lambda *a, **kw: True)
    async_dispatch.execute_dispatch_job(path)

    finished = async_dispatch.load_dispatch_job(path)
    assert finished is not None and finished.status == "completed"
    assert finished.launch_handle == HANDLE_SID
    assert finished.target_session_id == CHILD_SID_1
    assert finished.session_jump_ready
    assert finished.claimed_at
    if claim == "hook":
        assert claims == [finished.claimed_at]
    assert session_origin.load_origin_index().handle_bindings[HANDLE_SID] == CHILD_SID_1


def test_boundary_1_crash_stalled_pid_reuse_and_orphan_reap(
    isolated_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """边界 1：watcher 死亡标记 stalled、OS PID 复用检测、孤儿回收收敛至 failed_no_callback。"""
    client, _records, _tmp, _home = isolated_env

    # 1. watcher PID 已死且距上次更新超过 30 秒 -> stalled
    old_ts = async_dispatch._utc_iso_from_ts(time.time() - 120.0)
    j_dead = _make_job(
        "disp-crash000001",
        watcher_pid=999999,
        created_at=old_ts,
        updated_at=old_ts,
    )
    async_dispatch.save_dispatch_job(j_dead)
    # 回写旧 updated_at 模拟 120 秒前最后更新
    p = async_dispatch.dispatch_store_dir() / "disp-crash000001.json"
    raw = json.loads(p.read_text(encoding="utf-8"))
    raw["updated_at"] = old_ts
    p.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    async_dispatch.clear_dispatch_cache()

    monkeypatch.setattr(async_dispatch, "_is_pid_alive", lambda _pid: False)
    body = client.get(f"/api/workbench/sessions/{PARENT_SID}/dispatches").json()
    assert body["stalled_count"] == 1
    assert body["active_count"] == 1
    assert body["items"][0]["state"] == "stalled"
    assert body["items"][0]["awaiting_callback"] is True

    # 2. PID 复用防护：OS 报告当前进程启动时间比 watcher_started_at 晚 > 5s -> 判死
    monkeypatch.setattr(async_dispatch, "_is_pid_alive", lambda _pid: True)
    monkeypatch.setattr(async_dispatch, "_get_process_start_time", lambda _pid: 2000.0)
    reused_job = _make_job("disp-reuse000001", watcher_pid=4242, watcher_started_at=1000.0)
    assert async_dispatch._is_watcher_alive(reused_job) is False
    same_proc_job = _make_job("disp-same0000001", watcher_pid=4242, watcher_started_at=1998.0)
    assert async_dispatch._is_watcher_alive(same_proc_job) is True

    # 3. 孤儿回收 -> failed_no_callback（移出运行中清单）
    async_dispatch.reap_orphan_dispatch_job(
        "disp-crash000001",
        reap_reason="orphan_watcher_dead",
        reap_trigger="periodic_reconcile",
        prior_job_status="running",
        prior_delivery_state="queued",
        watcher_alive=False,
        target_session_alive=False,
        elapsed_since_update_s=400.0,
        elapsed_since_create_s=400.0,
        grace_s=300.0,
    )
    body_after = client.get(f"/api/workbench/sessions/{PARENT_SID}/dispatches").json()
    assert body_after["active_count"] == 0
    assert body_after["stalled_count"] == 0
    assert body_after["items"][0]["state"] == "failed_no_callback"
    assert body_after["items"][0]["awaiting_callback"] is False


def test_boundary_2_timeout_with_and_without_callback(isolated_env) -> None:
    """边界 2：超时有回传进入 callback_delivered + execution_outcome='timeout'，无回传回收进入 failed_no_callback。"""
    client, _records, _tmp, _home = isolated_env

    j_timeout_delivered = _make_job(
        "disp-tout0000001",
        status="failed",
        delivery_state="delivered",
        exit_code=1,
        error="Turn timed out after 1800s",
        execution_completed_at="2026-12-23T02:40:00Z",
        delivered_at="2026-12-23T02:40:05Z",
        created_at="2026-12-23T02:10:00Z",
    )
    j_timeout_reaped = _make_job(
        "disp-tout0000002",
        target_sid=CHILD_SID_2,
        status="failed",
        delivery_state="failed",
        exit_code=1,
        error="Watcher timeout before callback",
        reaped_at="2026-12-23T02:45:00Z",
        created_at="2026-12-23T02:15:00Z",
    )
    async_dispatch.save_dispatch_job(j_timeout_delivered)
    async_dispatch.save_dispatch_job(j_timeout_reaped)

    body = client.get(f"/api/workbench/sessions/{PARENT_SID}/dispatches").json()
    assert body["active_count"] == 0
    by_id = {it["job_id"]: it for it in body["items"]}
    assert by_id["disp-tout0000001"]["state"] == "callback_delivered"
    assert by_id["disp-tout0000001"]["execution_outcome"] == "timeout"
    assert by_id["disp-tout0000001"]["awaiting_callback"] is False
    assert by_id["disp-tout0000002"]["state"] == "failed_no_callback"
    assert by_id["disp-tout0000002"]["execution_outcome"] == "timeout"
    assert by_id["disp-tout0000002"]["awaiting_callback"] is False


def test_boundary_3_manual_stop_cancels_unfinished_preserves_completed_and_broadcasts_ws(
    isolated_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """边界 3：手动停止子会话立即关单未完成派遣并广播 WS，已产出结果的保留进回传队列。"""
    client, _records, _tmp, _home = isolated_env

    # 未完成运行中派遣 -> 必须秒关为 cancelled
    j_running = _make_job(
        "disp-stop0000001",
        target_sid=CHILD_SID_1,
        status="running",
        execution_completed_at=None,
    )
    # 同子会话更早一轮已完成待回传 -> 严禁被手动停止抹掉成果
    j_delivering = _make_job(
        "disp-stop0000002",
        target_sid=CHILD_SID_1,
        status="delivering",
        delivery_state="queued",
        execution_completed_at="2026-12-23T02:38:00Z",
    )
    async_dispatch.save_dispatch_job(j_running)
    async_dispatch.save_dispatch_job(j_delivering)
    # 预热活跃索引
    async_dispatch.list_active_dispatch_job_ids_by_caller(readonly=False)
    rev_before = async_dispatch.get_caller_dispatch_rev(PARENT_SID)

    ws_events: list[dict[str, Any]] = []
    monkeypatch.setattr(workbench_queue, "is_server_process", lambda: True)
    monkeypatch.setattr(
        callback_inbox_dispatcher,
        "broadcast_dispatch_updated",
        lambda sid, *, job_id=None, dispatch_rev=None: ws_events.append(
            {"session_id": sid, "job_id": job_id, "dispatch_rev": dispatch_rev}
        ),
    )
    monkeypatch.setattr(
        tmux_sessions_service,
        "find_for_session",
        lambda sid: tmux_sessions_service.TmuxSessionLink(
            name=f"frago-agent-{sid}",
            label=sid,
            busy=True,
            managed=False,
            memory_mb=128,
        ),
    )
    monkeypatch.setattr(
        tmux_sessions_service,
        "close_sessions",
        lambda names: [{"name": names[0], "ok": True, "via": "tmux", "error": None}],
    )

    stop_resp = client.post(
        f"/api/workbench/sessions/{CHILD_SID_1}/stop",
        json={"force": True},
    )
    assert stop_resp.status_code == 200
    assert stop_resp.json()["stopped"] is True

    # 校验：未完成单立刻变为 cancelled，已完成单保持 awaiting_callback_delivery
    body = client.get(f"/api/workbench/sessions/{PARENT_SID}/dispatches").json()
    assert body["dispatch_rev"] > rev_before
    by_id = {it["job_id"]: it for it in body["items"]}
    assert by_id["disp-stop0000001"]["state"] == "cancelled"
    assert by_id["disp-stop0000001"]["awaiting_callback"] is False
    assert by_id["disp-stop0000002"]["state"] == "awaiting_callback_delivery"
    assert by_id["disp-stop0000002"]["awaiting_callback"] is True
    assert body["active_count"] == 1
    assert body["awaiting_delivery_count"] == 1

    # 轻量活跃索引同步移除已取消单
    active_ids = async_dispatch.list_active_dispatch_job_ids_by_caller(readonly=True).get(PARENT_SID, [])
    assert active_ids == ["disp-stop0000002"]

    # 确认 WS 推送已发给父会话
    assert any(
        ev["session_id"] == PARENT_SID and ev["job_id"] == "disp-stop0000001"
        for ev in ws_events
    )

    # 确认 watcher 防回写闸门识别 cancelled 终态
    cancelled_disk = async_dispatch.load_dispatch_job("disp-stop0000001")
    assert async_dispatch._is_disk_job_superseded(cancelled_disk) is True


def test_boundary_3b_manual_stop_without_live_tmux_cancels_unfinished_and_broadcasts_ws(
    isolated_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """边界 3b（DEF-01 回归）：不 mock find_for_session（实测 link is None）时，
    POST /stop 仍须立即关单未完结派遣、保留已完结待并入派遣、推进 dispatch_rev 与 abort_epoch 并广播 WS。
    """
    client, _records, _tmp, _home = isolated_env
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    stale_child_sid = "core_e2e_no_tmux_child_stp_0001"
    # 适配 main 新增的 tmux 启动硬总闸：仅隔离底层 _tmux 调用返回空输出（零存活会话），
    # 保持 find_for_session 本体未 mock 并实测返回 None，不穿透宿主机 tmux server。
    monkeypatch.setattr(tmux_sessions_service, "_tmux", lambda *_args: "")
    assert tmux_sessions_service.find_for_session(stale_child_sid) is None

    # 建一条隔离的子会话本体记录，验证无存活进程时关单同样会递增 abort_epoch（不碰宿主目录）
    svc = SessionOntologyService(
        store=SessionOntologyStore(
            store_path=_home / "sessions" / "ontology_store.json",
            legacy_ledger_path=_home / "sessions" / "legacy_ledger.json",
        )
    )
    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: svc)
    svc.ensure_managed_session(
        stale_child_sid,
        agent_kernel_id="coreagent",
        origin="worker",
        initial_state="running",
    )
    epoch_before = int(svc.get_session(stale_child_sid).abort_epoch)

    j_running = _make_job(
        "disp-stopntmx001",
        target_sid=stale_child_sid,
        agent="coreagent",
        status="running",
        execution_completed_at=None,
    )
    j_delivering = _make_job(
        "disp-stopntmx002",
        target_sid=stale_child_sid,
        agent="coreagent",
        status="delivering",
        delivery_state="queued",
        execution_completed_at="2026-12-23T02:39:00Z",
    )
    async_dispatch.save_dispatch_job(j_running)
    async_dispatch.save_dispatch_job(j_delivering)
    async_dispatch.list_active_dispatch_job_ids_by_caller(readonly=False)
    rev_before = async_dispatch.get_caller_dispatch_rev(PARENT_SID)

    ws_events: list[dict[str, Any]] = []
    monkeypatch.setattr(workbench_queue, "is_server_process", lambda: True)
    monkeypatch.setattr(
        callback_inbox_dispatcher,
        "broadcast_dispatch_updated",
        lambda sid, *, job_id=None, dispatch_rev=None: ws_events.append(
            {"session_id": sid, "job_id": job_id, "dispatch_rev": dispatch_rev}
        ),
    )

    stop_resp = client.post(
        f"/api/workbench/sessions/{stale_child_sid}/stop",
        json={"force": True},
    )
    assert stop_resp.status_code == 200
    stop_body = stop_resp.json()
    assert stop_body["alive"] is False
    assert stop_body["stopped"] is False
    assert stop_body["via"] is None
    assert stop_body["cancelled_dispatches"] == 1

    body = client.get(f"/api/workbench/sessions/{PARENT_SID}/dispatches").json()
    assert body["dispatch_rev"] > rev_before
    by_id = {it["job_id"]: it for it in body["items"]}
    assert by_id["disp-stopntmx001"]["state"] == "cancelled"
    assert by_id["disp-stopntmx001"]["awaiting_callback"] is False
    assert by_id["disp-stopntmx002"]["state"] == "awaiting_callback_delivery"
    assert by_id["disp-stopntmx002"]["awaiting_callback"] is True
    assert body["active_count"] == 1
    assert body["awaiting_delivery_count"] == 1

    # 轻量活跃索引同步移除已取消单
    active_ids = async_dispatch.list_active_dispatch_job_ids_by_caller(readonly=True).get(PARENT_SID, [])
    assert active_ids == ["disp-stopntmx002"]

    # abort_epoch 随关单递增
    assert int(svc.get_session(stale_child_sid).abort_epoch) == epoch_before + 1

    # WS 推送已发给父会话
    assert any(
        ev["session_id"] == PARENT_SID and ev["job_id"] == "disp-stopntmx001"
        for ev in ws_events
    )

    # 再次点击停机应幂等：无未完结单 -> cancelled_dispatches == 0，不重复递增 abort_epoch
    second_resp = client.post(
        f"/api/workbench/sessions/{stale_child_sid}/stop",
        json={"force": True},
    )
    assert second_resp.status_code == 200
    assert second_resp.json()["cancelled_dispatches"] == 0
    assert int(svc.get_session(stale_child_sid).abort_epoch) == epoch_before + 1


def test_boundary_4_reconcile_boot_restart_and_incremental_dispatch_rev(isolated_env) -> None:
    """边界 4：服务重启（boot_id 变更）与 dispatch_rev 增量对账严格只读且精准返回 dispatches 切片。"""
    client, _records, _tmp, _home = isolated_env
    boot_id = get_server_boot_id()

    j1 = _make_job("disp-recon000001", status="running")
    async_dispatch.save_dispatch_job(j1)
    rev1 = async_dispatch.get_caller_dispatch_rev(PARENT_SID)

    # 1. 服务重启（旧 boot_id）必须返回 dispatches 切片与 watermark.dispatch_rev
    r_boot = client.post(
        "/api/workbench/sessions/reconcile",
        json={
            "client_boot_id": "boot-before-restart",
            "sessions": [
                {
                    "session_id": PARENT_SID,
                    "record_max_seq": 2,
                    "queue_rev": 0,
                    "inbox_rev": rev1,
                    "dispatch_rev": rev1,
                }
            ],
        },
    )
    assert r_boot.status_code == 200
    entry = r_boot.json()["results"][PARENT_SID]
    assert entry["watermark"]["dispatch_rev"] == rev1
    assert entry["dispatches"]["dispatch_rev"] == rev1
    assert entry["dispatches"]["active_count"] == 1
    assert entry["dispatches"]["items"][0]["job_id"] == "disp-recon000001"
    assert "env_list" not in entry["dispatches"]["items"][0]

    # 2. 同 boot_id 且全水标一致返回 unchanged=True
    wm = entry["watermark"]
    r_same = client.post(
        "/api/workbench/sessions/reconcile",
        json={
            "client_boot_id": boot_id,
            "sessions": [
                {
                    "session_id": PARENT_SID,
                    "record_max_seq": wm["record_max_seq"],
                    "queue_rev": wm["queue_rev"],
                    "inbox_rev": wm["inbox_rev"],
                    "dispatch_rev": wm["dispatch_rev"],
                    "turn_seq": wm["turn_seq"],
                    "abort_epoch": wm["abort_epoch"],
                }
            ],
        },
    )
    assert r_same.status_code == 200
    assert r_same.json()["results"][PARENT_SID] == {"unchanged": True}

    # 3. 推进状态后 dispatch_rev 递增，再次对账精准返回更新后的 dispatches 切片
    j1.status = "delivering"
    j1.delivery_state = "queued"
    j1.execution_completed_at = "2026-12-23T02:50:00Z"
    async_dispatch.save_dispatch_job(j1)
    rev2 = async_dispatch.get_caller_dispatch_rev(PARENT_SID)
    assert rev2 > rev1

    r_delta = client.post(
        "/api/workbench/sessions/reconcile",
        json={
            "client_boot_id": boot_id,
            "sessions": [
                {
                    "session_id": PARENT_SID,
                    "record_max_seq": wm["record_max_seq"],
                    "queue_rev": wm["queue_rev"],
                    "inbox_rev": wm["inbox_rev"],
                    "dispatch_rev": rev1,
                    "turn_seq": wm["turn_seq"],
                    "abort_epoch": wm["abort_epoch"],
                }
            ],
        },
    )
    assert r_delta.status_code == 200
    d_entry = r_delta.json()["results"][PARENT_SID]
    assert d_entry["watermark"]["dispatch_rev"] == rev2
    assert d_entry["dispatches"]["awaiting_delivery_count"] == 1
    assert d_entry["dispatches"]["items"][0]["state"] == "awaiting_callback_delivery"


def test_boundary_5_sync_dispatch_never_enters_async_running_list(isolated_env) -> None:
    """边界 5：expects_callback=False 的同步调用永不计入运行中（尚未回传）清单。"""
    client, _records, _tmp, _home = isolated_env

    j_sync_running = _make_job(
        "disp-sync0000001",
        expects_callback=False,
        status="running",
    )
    j_sync_done = _make_job(
        "disp-sync0000002",
        target_sid=CHILD_SID_2,
        expects_callback=False,
        status="completed",
        execution_completed_at="2026-12-23T02:41:00Z",
    )
    async_dispatch.save_dispatch_job(j_sync_running)
    async_dispatch.save_dispatch_job(j_sync_done)

    assert async_dispatch.has_pending_async_work(PARENT_SID) is False
    body = client.get(f"/api/workbench/sessions/{PARENT_SID}/dispatches").json()
    assert body["active_count"] == 0
    by_id = {it["job_id"]: it for it in body["items"]}
    assert by_id["disp-sync0000001"]["awaiting_callback"] is False
    assert by_id["disp-sync0000002"]["state"] == "sync_finished"
    assert by_id["disp-sync0000002"]["awaiting_callback"] is False


def test_boundary_6_multiple_resume_rounds_on_same_child_session(isolated_env) -> None:
    """边界 6：同一子会话多次 --resume 按 job_id 独立追踪，互不覆盖。"""
    client, _records, _tmp, _home = isolated_env

    round1 = _make_job(
        "disp-resm0000001",
        target_sid=CHILD_SID_1,
        kind="clone",
        mode="clone",
        turn_seq=1,
        clone_depth=1,
        clone_label="backend-r1",
        status="delivering",
        delivery_state="queued",
        execution_completed_at="2026-12-23T02:35:00Z",
        created_at="2026-12-23T02:30:00Z",
    )
    round2 = _make_job(
        "disp-resm0000002",
        target_sid=CHILD_SID_1,
        kind="clone",
        mode="clone_resume",
        resume=CHILD_SID_1,
        turn_seq=2,
        clone_depth=1,
        clone_label="backend-r2",
        status="running",
        created_at="2026-12-23T02:36:00Z",
    )
    async_dispatch.save_dispatch_job(round1)
    async_dispatch.save_dispatch_job(round2)

    body = client.get(f"/api/workbench/sessions/{PARENT_SID}/dispatches").json()
    assert body["active_count"] == 2
    assert body["awaiting_delivery_count"] == 1
    assert [it["job_id"] for it in body["items"]] == ["disp-resm0000001", "disp-resm0000002"]
    assert body["items"][0]["target_turn_seq"] == 1
    assert body["items"][0]["state"] == "awaiting_callback_delivery"
    assert body["items"][1]["target_turn_seq"] == 2
    assert body["items"][1]["state"] == "running"


def test_boundary_7_legacy_compat_record_anchoring_and_prompt_file_cited_whitelist(
    isolated_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """边界 7：旧账本兼容去噪、统一记录确定性 dispatch_job_id 锚定与 Prompt 文件 scope=cited 白名单隔离。"""
    client, _records, tmp_path, _home = isolated_env

    # 1. 构造老版本 disp-*.json（缺少全部新字段，带 40KB 风格的 <frago-employee> 包装与敏感 env_list）
    legacy_dir = async_dispatch.dispatch_store_dir()
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_raw = {
        "job_id": "disp-legac000001",
        "kind": "employee",
        "mode": "ask",
        "caller_session_id": PARENT_SID,
        "caller_employee_id": "frago-pm",
        "caller_cwd": str(tmp_path),
        "target_session_id": CHILD_SID_1,
        "target_name": "frago-developer",
        "employee_id": "frago-developer",
        "agent": "agy",
        "cwd": str(tmp_path),
        "prompt": (
            '<frago-employee id="frago-developer" title="frago Developer">大段系统岗位语境</frago-employee>\n\n'
            "【跨域同侪协查请求（调用方: session:e366e8d4）】\n请排查调度链路状态机。"
        ),
        "task_summary": "请排查调度链路状态机。",
        "status": "completed",
        "exit_code": 0,
        "env_list": ["ANTHROPIC_API_KEY=sk-legacy-secret"],
        "created_at": "2026-12-20T01:00:00Z",
        "updated_at": "2026-12-20T01:05:00Z",
    }
    (legacy_dir / "disp-legac000001.json").write_text(
        json.dumps(legacy_raw, ensure_ascii=False), encoding="utf-8"
    )
    async_dispatch.clear_dispatch_cache()

    loaded = async_dispatch.load_dispatch_job("disp-legac000001")
    assert loaded is not None
    assert loaded.expects_callback is True
    assert loaded.launch_handle == CHILD_SID_1
    assert loaded.delivery_state == "delivered"

    body = client.get(f"/api/workbench/sessions/{PARENT_SID}/dispatches").json()
    legacy_proj = body["items"][0]
    assert legacy_proj["state"] == "callback_delivered"
    assert legacy_proj["awaiting_callback"] is False
    assert "<frago-employee" not in legacy_proj["user_prompt"]
    assert "请排查调度链路状态机。" in legacy_proj["user_prompt"]
    assert "env_list" not in legacy_proj

    # 2. 统一记录确定性 dispatch_job_id 锚定：仅锚定 tool.call/tool.result，绝不正则误伤自然语言
    j_bound = _make_job(
        "disp-anchor00002",
        caller_tool_call_id="call_persisted_99",
    )
    async_dispatch.save_dispatch_job(j_bound)

    sample_records = [
        _make_record(1, "agent.say", {"text": "上轮提到的 job_id=disp-anchor00001 不是派遣调用"}),
        _make_record(2, "tool.call", {"call_id": "call_shell_1", "tool_name": "run_command", "args": {}}),
        _make_record(
            3,
            "tool.result",
            {
                "call_id": "call_shell_1",
                "tool_name": "run_command",
                "body": "[dispatched] job_id=disp-anchor00001 mode=ask session_id=abc",
            },
        ),
        _make_record(4, "tool.call", {"call_id": "call_persisted_99", "tool_name": "run_command", "args": {}}),
        _make_record(5, "tool.result", {"call_id": "call_persisted_99", "tool_name": "run_command", "body": "ok"}),
    ]
    annotated = record_reader._annotate_dispatch_job_ids(PARENT_SID, sample_records)
    assert "dispatch_job_id" not in annotated[0].payload
    assert annotated[1].payload["dispatch_job_id"] == "disp-anchor00001"
    assert annotated[2].payload["dispatch_job_id"] == "disp-anchor00001"
    assert annotated[3].payload["dispatch_job_id"] == "disp-anchor00002"
    assert annotated[4].payload["dispatch_job_id"] == "disp-anchor00002"

    # 3. Prompt 文件 scope="cited" 白名单只读放行 + 严防越界与凭据读取
    external_dir = tmp_path / "external_tasks"
    external_dir.mkdir(parents=True)
    allowed_prompt_file = external_dir / "task-01.md"
    allowed_prompt_file.write_text("# 正式任务书\n请完成后端契约开发。", encoding="utf-8")
    unrelated_file = external_dir / "other-secret.md"
    unrelated_file.write_text("不应放行的外部文件", encoding="utf-8")
    sensitive_env_file = external_dir / ".env"
    sensitive_env_file.write_text("SECRET_KEY=123456", encoding="utf-8")

    session_cwd = tmp_path / "session_cwd"
    session_cwd.mkdir(parents=True)
    monkeypatch.setattr(wb_routes, "_session_root", lambda _sid: str(session_cwd.resolve()))
    monkeypatch.setattr(wb_routes, "_touched", lambda _sid: _async_return([]))

    j_with_file = _make_job(
        "disp-pfile000001",
        prompt_file=str(allowed_prompt_file),
    )
    j_with_env = _make_job(
        "disp-penv0000002",
        prompt_file=str(sensitive_env_file),
    )
    async_dispatch.save_dispatch_job(j_with_file)
    async_dispatch.save_dispatch_job(j_with_env)

    # 精确命中该父会话派遣单 prompt_file -> 200 只读预览（writable=False）
    ok_res = client.get(
        f"/api/workbench/sessions/{PARENT_SID}/file",
        params={"path": str(allowed_prompt_file), "scope": "cited"},
    )
    assert ok_res.status_code == 200
    assert "正式任务书" in ok_res.json()["text"]
    assert ok_res.json()["writable"] is False

    # 同目录未挂在派遣单上的其他文件 -> 403
    denied_other = client.get(
        f"/api/workbench/sessions/{PARENT_SID}/file",
        params={"path": str(unrelated_file), "scope": "cited"},
    )
    assert denied_other.status_code == 403

    # 敏感文件 .env 即使曾被写入 prompt_file 仍必须硬拦 403
    denied_env = client.get(
        f"/api/workbench/sessions/{PARENT_SID}/file",
        params={"path": str(sensitive_env_file), "scope": "cited"},
    )
    assert denied_env.status_code == 403

    # 其他父会话不能借此读取 PARENT_SID 的外部 prompt_file -> 403
    denied_cross_session = client.get(
        f"/api/workbench/sessions/{CHILD_SID_2}/file",
        params={"path": str(allowed_prompt_file), "scope": "cited"},
    )
    assert denied_cross_session.status_code == 403


def test_notify_endpoint_broadcasts_dispatch_updated_ws(
    isolated_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 /dispatches/notify 广播标准 SESSION_UPDATED(reason=dispatch_updated) 载荷。"""
    client, _records, _tmp, _home = isolated_env
    broadcasts: list[dict[str, Any]] = []

    async def _capture(msg: dict[str, Any]) -> None:
        broadcasts.append(msg)

    monkeypatch.setattr(manager, "broadcast", _capture)
    j = _make_job("disp-ws000000001")
    async_dispatch.save_dispatch_job(j)

    resp = client.post(
        f"/api/workbench/sessions/{PARENT_SID}/dispatches/notify",
        json={"job_id": "disp-ws000000001"},
    )
    assert resp.status_code == 200
    assert len(broadcasts) == 1
    msg = broadcasts[0]
    assert msg["type"] == MessageType.SESSION_UPDATED
    assert msg["data"]["reason"] == "dispatch_updated"
    assert msg["data"]["session_id"] == PARENT_SID
    assert msg["data"]["job_id"] == "disp-ws000000001"
    assert msg["data"]["dispatch_rev"] >= 1
    assert msg["data"]["server_boot_id"] == get_server_boot_id()


async def _async_return(val: Any) -> Any:
    return val
