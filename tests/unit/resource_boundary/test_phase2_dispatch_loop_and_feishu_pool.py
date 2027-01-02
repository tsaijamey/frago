"""Phase 2 tests: server event-loop async_dispatch, single-process Feishu pool, and silent unsubscribed events."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import websockets

from frago.ontology.runtime import HostResourcePressureLevel
from frago.resource_boundary.admission import PressureContext
from frago.server.services.dispatch_runtime_service import AsyncDispatchRuntimeService
from frago.server.services.ingestion.feishu_pool import (
    FRAME_DATA,
    HEADER_MESSAGE_ID,
    HEADER_SEQ,
    HEADER_SUM,
    HEADER_TRACE_ID,
    HEADER_TYPE,
    MSG_TYPE_EVENT,
    FeishuChannelConnection,
    FeishuMultiStreamManager,
    SilentUnsubscribedEventDispatcher,
)
from frago.server.services.ingestion.scheduler import ChannelConfig, IngestionScheduler
from frago.session import async_dispatch


def _make_dispatch_job(
    *,
    job_id: str,
    caller_session_id: str,
    target_session_id: str,
    prompt: str = "task",
    status: str = "pending",
    delivery_state: str = "queued",
    admission_priority: str = "P3",
    execution_completed_at: str | None = None,
    delivered_at: float | None = None,
    exit_code: int | None = None,
    output: str = "",
    watcher_pid: int | None = None,
) -> async_dispatch.AsyncDispatchJob:
    return async_dispatch.AsyncDispatchJob(
        job_id=job_id,
        kind="employee",
        mode="invoke",
        caller_session_id=caller_session_id,
        caller_employee_id="frago-pm",
        caller_cwd="/tmp",
        target_session_id=target_session_id,
        target_name="frago-developer",
        employee_id="frago-developer",
        agent="agy",
        cwd="/tmp",
        prompt=prompt,
        task_summary=prompt[:60],
        status=status,
        delivery_state=delivery_state,
        admission_priority=admission_priority,
        execution_completed_at=execution_completed_at,
        delivered_at=delivered_at,
        exit_code=exit_code,
        output=output,
        watcher_pid=watcher_pid,
    )


def _make_pressure_ctx(
    level: HostResourcePressureLevel,
    *,
    l0_cap: int = 4,
    memory_trending_down: bool = False,
) -> PressureContext:
    ratio_map = {
        HostResourcePressureLevel.L0_NORMAL: 0.25,
        HostResourcePressureLevel.L1_WARNING: 0.55,
        HostResourcePressureLevel.L2_THROTTLE: 0.65,
        HostResourcePressureLevel.L3_CRITICAL: 0.78,
    }
    return PressureContext(
        pressure_state=level.value,
        self_memory_ratio=ratio_map[level],
        total_memory_gib=16.0,
        l0_concurrency_limit=l0_cap,
        l1_p2_concurrency_limit=max(2, l0_cap // 2),
        host_pressure_warning=level in (HostResourcePressureLevel.L1_WARNING, HostResourcePressureLevel.L3_CRITICAL),
        host_pressure_critical=level == HostResourcePressureLevel.L3_CRITICAL,
        memory_trending_down=memory_trending_down,
        source="test",
    )


def _make_feishu_data_frame(payload_dict: dict, *, msg_id: str = "frame_1") -> bytes:
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    frame = Frame()
    frame.SeqID = 1
    frame.LogID = 1
    frame.service = 42
    frame.method = FRAME_DATA
    for k, v in (
        (HEADER_TYPE, MSG_TYPE_EVENT),
        (HEADER_MESSAGE_ID, msg_id),
        (HEADER_TRACE_ID, f"trace_{msg_id}"),
        (HEADER_SUM, "1"),
        (HEADER_SEQ, "0"),
    ):
        hdr = frame.headers.add()
        hdr.key = k
        hdr.value = v
    frame.payload = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
    return frame.SerializeToString()


def _parse_ws_ack(raw_bytes: bytes) -> dict:
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    frame = Frame()
    frame.ParseFromString(raw_bytes)
    return json.loads(frame.payload.decode("utf-8"))


def _p2_message_payload(
    *,
    msg_id: str,
    chat_id: str,
    text: str,
    bot_open_id: str,
    chat_type: str = "group",
    sender_id: str = "ou_human_1",
) -> dict:
    mentions = []
    if chat_type == "group":
        mentions.append(
            {
                "key": "@_user_1",
                "id": {"open_id": bot_open_id},
                "name": "FragoBot",
            }
        )
        text = f"@_user_1 {text}"
    return {
        "schema": "2.0",
        "header": {
            "event_id": f"ev_{msg_id}",
            "event_type": "im.message.receive_v1",
            "create_time": "1767000000000",
            "token": "tok",
            "app_id": "cli_test",
            "tenant_key": "tk",
        },
        "event": {
            "sender": {
                "sender_id": {"open_id": sender_id},
                "sender_type": "user",
            },
            "message": {
                "message_id": msg_id,
                "chat_id": chat_id,
                "chat_type": chat_type,
                "create_time": "1767000000000",
                "message_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
                "mentions": mentions,
            },
        },
    }


def _p2_unsubscribed_payload(event_type: str, idx: int) -> dict:
    return {
        "schema": "2.0",
        "header": {
            "event_id": f"ev_ign_{idx}",
            "event_type": event_type,
            "create_time": "1767000000000",
            "token": "tok",
            "app_id": "cli_test",
            "tenant_key": "tk",
        },
        "event": {
            "message_id": f"om_ign_{idx}",
            "reader": {"reader_id": {"open_id": "ou_reader"}},
        },
    }


def _p2_card_action_payload(correlation_id: str) -> dict:
    return {
        "schema": "2.0",
        "header": {
            "event_id": "ev_card_1",
            "event_type": "card.action.trigger",
            "create_time": "1767000000000",
            "token": "tok",
            "app_id": "cli_test",
            "tenant_key": "tk",
        },
        "event": {
            "operator": {"open_id": "ou_owner_1", "user_id": "u_owner_1"},
            "action": {
                "tag": "button",
                "value": {
                    "correlation_id": correlation_id,
                    "key": "A",
                    "chat_type": "p2p",
                },
            },
            "context": {
                "open_message_id": "om_card_msg_1",
                "open_chat_id": "oc_card_chat_1",
            },
        },
    }


# ── Phase 2 Item 1: AsyncDispatchRuntimeService (single server event loop) ──


class TestAsyncDispatchRuntimeService:
    @pytest.mark.asyncio
    async def test_13_concurrent_dispatches_in_server_loop_zero_subprocesses(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(async_dispatch, "dispatch_store_dir", lambda: tmp_path)
        monkeypatch.setattr(async_dispatch, "dispatch_store_dir_readonly", lambda: tmp_path)
        monkeypatch.setattr(async_dispatch, "notify_dispatch_updated", lambda *a, **k: None)
        monkeypatch.setattr(async_dispatch, "register_active_callback_caller", lambda *a, **k: None)
        monkeypatch.setattr(async_dispatch, "has_pending_async_work", lambda *a, **k: False)
        monkeypatch.setattr(async_dispatch, "_detect_target_decision_card", lambda *a, **k: None)
        monkeypatch.setattr(async_dispatch, "_apply_task_interval_report", lambda job, out, **k: out)
        monkeypatch.setattr(async_dispatch, "current_next_seq", lambda *a, **k: 0)
        monkeypatch.setattr(async_dispatch, "_refresh_caller_callback_index", lambda *a, **k: None)
        monkeypatch.setattr(
            subprocess,
            "Popen",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("Watcher subprocess must NOT be spawned!")),
        )

        executed: list[str] = []
        delivered: list[str] = []

        def _fake_turn(job: async_dispatch.AsyncDispatchJob) -> tuple[int, str, str]:
            executed.append(job.job_id)
            return 0, f"done:{job.job_id}", ""

        def _fake_deliver(job: async_dispatch.AsyncDispatchJob) -> bool:
            delivered.append(job.job_id)
            return True

        AsyncDispatchRuntimeService.reset_instance()
        runtime = AsyncDispatchRuntimeService(
            sweep_interval_s=0.2,
            turn_runner=_fake_turn,
            callback_deliverer=_fake_deliver,
        )
        AsyncDispatchRuntimeService._instance = runtime
        await runtime.start()

        try:
            job_ids: list[str] = []
            for idx in range(13):
                jid = f"p2_loop_{idx:02d}"
                job = _make_dispatch_job(
                    job_id=jid,
                    caller_session_id="caller_s1",
                    target_session_id=f"target_{idx:02d}",
                    prompt=f"task {idx}",
                    status="pending",
                    admission_priority="P3",
                )
                async_dispatch.save_dispatch_job(job)
                # Verify _spawn_detached_watcher hands off directly to server loop (0 subprocesses)
                async_dispatch._spawn_detached_watcher(
                    tmp_path / f"{jid}.json",
                    target_session_id=f"target_{idx:02d}",
                )
                job_ids.append(jid)

            # Wait for all 13 coroutines to finish end-to-end (including final disk convergence)
            deadline = time.monotonic() + 10.0
            while (len(delivered) < 13 or runtime.hosted_task_count > 0) and time.monotonic() < deadline:
                await asyncio.sleep(0.02)

            assert len(executed) == 13
            assert len(delivered) == 13
            assert runtime.spawned_subprocess_count == 0

            for jid in job_ids:
                disk = async_dispatch.load_dispatch_job(tmp_path / f"{jid}.json")
                assert disk is not None
                assert disk.status == "completed"
                assert disk.delivery_state == "delivered"
                assert disk.watcher_mode == "server_loop"
                assert disk.watcher_pid == os.getpid()
        finally:
            await runtime.stop()
            AsyncDispatchRuntimeService.reset_instance()

    @pytest.mark.asyncio
    async def test_p1_callback_delivery_exempt_under_l2_and_l3_pressure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from frago.resource_boundary.admission import evaluate_dispatch_admission

        monkeypatch.setattr(async_dispatch, "dispatch_store_dir", lambda: tmp_path)
        monkeypatch.setattr(async_dispatch, "dispatch_store_dir_readonly", lambda: tmp_path)
        monkeypatch.setattr(async_dispatch, "notify_dispatch_updated", lambda *a, **k: None)
        monkeypatch.setattr(async_dispatch, "register_active_callback_caller", lambda *a, **k: None)
        monkeypatch.setattr(async_dispatch, "_refresh_caller_callback_index", lambda *a, **k: None)

        # Under L3 critical: new P3 background dispatch MUST be queued, while P1 callback MUST be admitted
        l3_ctx = _make_pressure_ctx(HostResourcePressureLevel.L3_CRITICAL)
        p3_dec = evaluate_dispatch_admission(
            priority="P3",
            pressure_ctx=l3_ctx,
            active_background_count=2,
            job_id="p3_under_l3",
        )
        p1_dec = evaluate_dispatch_admission(
            priority="P1",
            pressure_ctx=l3_ctx,
            active_background_count=2,
            job_id="p1_cb_under_l3",
        )
        assert p3_dec.decision == "queue"
        assert p1_dec.decision == "admit" and p1_dec.priority == "P1"

        # Runtime recovers & delivers completed job's P1 callback even under L3
        delivered: list[str] = []
        job = _make_dispatch_job(
            job_id="p1_cb_under_l3",
            caller_session_id="caller_l3",
            target_session_id="target_l3",
            prompt="already executed",
            status="delivering",
            delivery_state="queued",
            execution_completed_at="2026-12-29T12:00:00Z",
            exit_code=0,
            output="final report",
        )
        async_dispatch.save_dispatch_job(job)

        runtime = AsyncDispatchRuntimeService(
            sweep_interval_s=5.0,
            callback_deliverer=lambda j: delivered.append(j.job_id) or True,
        )
        with patch(
            "frago.resource_boundary.admission.resolve_current_pressure_context",
            return_value=l3_ctx,
        ):
            await runtime.start()
            try:
                assert delivered == ["p1_cb_under_l3"]
                disk = async_dispatch.load_dispatch_job(tmp_path / "p1_cb_under_l3.json")
                assert disk is not None
                assert disk.status == "completed"
                assert disk.delivery_state == "delivered"
            finally:
                await runtime.stop()

    @pytest.mark.asyncio
    async def test_restart_recovery_zero_loss_and_zero_duplicate_delivery(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(async_dispatch, "dispatch_store_dir", lambda: tmp_path)
        monkeypatch.setattr(async_dispatch, "dispatch_store_dir_readonly", lambda: tmp_path)
        monkeypatch.setattr(async_dispatch, "notify_dispatch_updated", lambda *a, **k: None)
        monkeypatch.setattr(async_dispatch, "register_active_callback_caller", lambda *a, **k: None)
        monkeypatch.setattr(async_dispatch, "has_pending_async_work", lambda *a, **k: False)
        monkeypatch.setattr(async_dispatch, "_detect_target_decision_card", lambda *a, **k: None)
        monkeypatch.setattr(async_dispatch, "_apply_task_interval_report", lambda job, out, **k: out)
        monkeypatch.setattr(async_dispatch, "current_next_seq", lambda *a, **k: 0)
        monkeypatch.setattr(async_dispatch, "_refresh_caller_callback_index", lambda *a, **k: None)
        monkeypatch.setattr(async_dispatch, "_is_target_session_alive", lambda *a, **k: False)
        monkeypatch.setattr(async_dispatch, "_try_salvage_completed_orphan_target", lambda *a, **k: False)

        # 1. Already delivered before restart (must NEVER be redelivered)
        async_dispatch.save_dispatch_job(
            _make_dispatch_job(
                job_id="job_already_done",
                caller_session_id="caller_r",
                target_session_id="t1",
                prompt="done",
                status="completed",
                delivery_state="delivered",
                execution_completed_at="2026-12-29T11:00:00Z",
                delivered_at=time.time(),
            )
        )
        # 2. Execution done, waiting in callback inbox (queued)
        async_dispatch.save_dispatch_job(
            _make_dispatch_job(
                job_id="job_wait_cb_queued",
                caller_session_id="caller_r",
                target_session_id="t2",
                prompt="cb1",
                status="delivering",
                delivery_state="queued",
                execution_completed_at="2026-12-29T11:05:00Z",
                exit_code=0,
                output="result2",
            )
        )
        # 3. Interrupted mid-delivery (delivering)
        async_dispatch.save_dispatch_job(
            _make_dispatch_job(
                job_id="job_wait_cb_inflight",
                caller_session_id="caller_r",
                target_session_id="t3",
                prompt="cb2",
                status="delivering",
                delivery_state="delivering",
                execution_completed_at="2026-12-29T11:06:00Z",
                exit_code=0,
                output="result3",
            )
        )
        # 4. Persisted pending job before server crash (watcher_pid=None)
        async_dispatch.save_dispatch_job(
            _make_dispatch_job(
                job_id="job_pending_unstarted",
                caller_session_id="caller_r",
                target_session_id="t4",
                prompt="run after restart",
                status="pending",
                watcher_pid=None,
            )
        )

        delivery_counts: dict[str, int] = {}

        def _deliver(job: async_dispatch.AsyncDispatchJob) -> bool:
            delivery_counts[job.job_id] = delivery_counts.get(job.job_id, 0) + 1
            return True

        runtime = AsyncDispatchRuntimeService(
            sweep_interval_s=5.0,
            turn_runner=lambda j: (0, f"recovered:{j.job_id}", ""),
            callback_deliverer=_deliver,
        )
        with patch(
            "frago.resource_boundary.admission.resolve_current_pressure_context",
            return_value=_make_pressure_ctx(HostResourcePressureLevel.L0_NORMAL),
        ):
            await runtime.start()
            try:
                deadline = time.monotonic() + 5.0
                while "job_pending_unstarted" not in delivery_counts and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)

                # Simulate a SECOND restart right after -> must stay strictly idempotent!
                await runtime.stop()
                runtime2 = AsyncDispatchRuntimeService(
                    sweep_interval_s=5.0,
                    turn_runner=lambda j: (0, f"unexpected:{j.job_id}", ""),
                    callback_deliverer=_deliver,
                )
                await runtime2.start()
                await asyncio.sleep(0.1)
                await runtime2.stop()
            finally:
                await runtime.stop()

        assert "job_already_done" not in delivery_counts
        assert delivery_counts == {
            "job_wait_cb_queued": 1,
            "job_wait_cb_inflight": 1,
            "job_pending_unstarted": 1,
        }

    @pytest.mark.asyncio
    async def test_queued_dispatch_auto_drains_when_pressure_drops_to_l0(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """Full lifecycle queued -> running -> delivering -> completed inside server event loop."""
        monkeypatch.setattr(async_dispatch, "dispatch_store_dir", lambda: tmp_path)
        monkeypatch.setattr(async_dispatch, "dispatch_store_dir_readonly", lambda: tmp_path)
        monkeypatch.setattr(async_dispatch, "notify_dispatch_updated", lambda *a, **k: None)
        monkeypatch.setattr(async_dispatch, "register_active_callback_caller", lambda *a, **k: None)
        monkeypatch.setattr(async_dispatch, "has_pending_async_work", lambda *a, **k: False)
        monkeypatch.setattr(async_dispatch, "_detect_target_decision_card", lambda *a, **k: None)
        monkeypatch.setattr(async_dispatch, "_apply_task_interval_report", lambda job, out, **k: out)
        monkeypatch.setattr(async_dispatch, "current_next_seq", lambda *a, **k: 0)
        monkeypatch.setattr(async_dispatch, "_refresh_caller_callback_index", lambda *a, **k: None)
        monkeypatch.setattr(
            subprocess,
            "Popen",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("Watcher subprocess must NOT be spawned!")),
        )

        # Save queued P4 and P2 jobs (simulating L2 admission queue)
        now = time.time()
        j_p4 = _make_dispatch_job(
            job_id="q_p4_first",
            caller_session_id="caller_q",
            target_session_id="tq_p4",
            status="queued",
            admission_priority="P4",
        )
        j_p4.queued_at = now - 10.0
        j_p2 = _make_dispatch_job(
            job_id="q_p2_second",
            caller_session_id="caller_q",
            target_session_id="tq_p2",
            status="queued",
            admission_priority="P2",
        )
        j_p2.queued_at = now - 1.0
        async_dispatch.save_dispatch_job(j_p4)
        async_dispatch.save_dispatch_job(j_p2)

        delivered: list[str] = []
        runtime = AsyncDispatchRuntimeService(
            sweep_interval_s=5.0,
            turn_runner=lambda j: (0, f"ok:{j.job_id}", ""),
            callback_deliverer=lambda j: delivered.append(j.job_id) or True,
        )
        # Start under L3 (dequeue frozen) -> neither job launched
        with patch(
            "frago.resource_boundary.admission.resolve_current_pressure_context",
            return_value=_make_pressure_ctx(HostResourcePressureLevel.L3_CRITICAL),
        ):
            await runtime.start()
            try:
                assert await runtime.drain_queued_dispatches(
                    pressure_ctx=_make_pressure_ctx(HostResourcePressureLevel.L3_CRITICAL)
                ) == []

                # Pressure recovers to L0 -> dequeued in strict P2 > P4 priority order and executed in-loop
                launched = await runtime.drain_queued_dispatches(
                    pressure_ctx=_make_pressure_ctx(HostResourcePressureLevel.L0_NORMAL)
                )
                assert launched == ["q_p2_second", "q_p4_first"]

                deadline = time.monotonic() + 5.0
                while (len(delivered) < 2 or runtime.hosted_task_count > 0) and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)

                assert set(delivered) == {"q_p2_second", "q_p4_first"}
                assert runtime.spawned_subprocess_count == 0
                for jid in ("q_p2_second", "q_p4_first"):
                    disk = async_dispatch.load_dispatch_job(tmp_path / f"{jid}.json")
                    assert disk is not None
                    assert disk.status == "completed"
                    assert disk.delivery_state == "delivered"
                    assert disk.watcher_mode == "server_loop"
            finally:
                await runtime.stop()


# ── Phase 2 Items 2 & 3: FeishuMultiStreamManager + Silent Unsubscribed Events ──


class TestFeishuSingleProcessPoolAndSilentEvents:
    @pytest.mark.asyncio
    async def test_multi_channel_concurrent_receive_in_single_process(self):
        """5 Feishu channels share ONE process with isolated bot_open_id & profiles."""
        acks_by_channel: dict[str, list[dict]] = {}
        server_ready_by_channel: dict[str, asyncio.Event] = {}

        async def _ws_handler(websocket):
            path = websocket.request.path if hasattr(websocket, "request") else getattr(websocket, "path", "/")
            ch_key = path.strip("/").split("?")[0]
            acks_by_channel.setdefault(ch_key, [])
            bot_oid = f"ou_bot_{ch_key}"
            # Push 2 messages per channel: one @this_bot (pass), one @other_bot (blocked)
            frame_ok = _make_feishu_data_frame(
                _p2_message_payload(
                    msg_id=f"om_{ch_key}_ok",
                    chat_id="oc_shared_group",
                    text=f"hello {ch_key}",
                    bot_open_id=bot_oid,
                ),
                msg_id=f"f_{ch_key}_1",
            )
            frame_other = _make_feishu_data_frame(
                _p2_message_payload(
                    msg_id=f"om_{ch_key}_other",
                    chat_id="oc_shared_group",
                    text="for someone else frago",
                    bot_open_id="ou_bot_stranger",
                ),
                msg_id=f"f_{ch_key}_2",
            )
            await websocket.send(frame_ok)
            acks_by_channel[ch_key].append(_parse_ws_ack(await websocket.recv()))
            await websocket.send(frame_other)
            acks_by_channel[ch_key].append(_parse_ws_ack(await websocket.recv()))
            if ch_key in server_ready_by_channel:
                server_ready_by_channel[ch_key].set()
            await websocket.wait_closed()

        async with websockets.serve(_ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]

            channels = [
                ChannelConfig(
                    name=f"feishu:bot_{i}",
                    poll_recipe="feishu_stream_messages",
                    notify_recipe="feishu_send_message",
                    mode="stream",
                    secret_profile=f"bot_{i}",
                )
                for i in range(5)
            ]
            for ch in channels:
                server_ready_by_channel[ch.secret_profile or ""] = asyncio.Event()

            received: list[tuple[str, dict]] = []

            async def _on_msg(ch: ChannelConfig, payload: dict) -> bool:
                received.append((ch.name, payload))
                return True

            def _make_conn(ch: ChannelConfig) -> FeishuChannelConnection:
                prof = ch.secret_profile or "default"
                return FeishuChannelConnection(
                    ch,
                    on_message=_on_msg,
                    credentials_loader=lambda c: (f"app_{c.secret_profile}", f"sec_{c.secret_profile}"),
                    bot_open_id_fetcher=AsyncMock(return_value=f"ou_bot_{prof}"),
                    endpoint_fetcher=AsyncMock(
                        return_value=(f"ws://127.0.0.1:{port}/{prof}?device_id=d_{prof}&service_id=1", {"PingInterval": 60})
                    ),
                    policy_loader=lambda: ({"enabled": True, "require_keyword": False, "whitelist_mode": "open", "whitelist_open_ids": []}, {}),
                    api_client_factory=lambda _a, _s: None,
                    initial_backoff=0.05,
                    max_backoff=0.2,
                    startup_delay=0.0,
                    enable_directory_write=False,
                    enable_reaction=False,
                )

            pool = FeishuMultiStreamManager(on_message=_on_msg, connection_factory=_make_conn)
            await pool.start(channels)
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(ev.wait() for ev in server_ready_by_channel.values())),
                    timeout=5.0,
                )
                # Wait briefly for async message handlers to finish
                deadline = time.monotonic() + 3.0
                while len(received) < 5 and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)

                status = pool.get_status()
                assert status["process_count"] == 1
                assert status["spawned_subprocess_count"] == 0
                assert status["channel_count"] == 5
                assert status["connected_count"] == 5

                assert len(received) == 5
                got_by_ch = dict(received)
                for i in range(5):
                    key = f"feishu:bot_{i}"
                    assert key in got_by_ch
                    assert got_by_ch[key]["id"] == f"om_bot_{i}_ok"
                    assert got_by_ch[key]["prompt"] == f"hello bot_{i}"
                    assert got_by_ch[key]["reply_context"]["secret_profile"] == f"bot_{i}"
                    assert all(ack["code"] == 200 for ack in acks_by_channel[f"bot_{i}"])
            finally:
                await pool.stop()

    @pytest.mark.asyncio
    async def test_single_channel_disconnect_and_auth_failure_isolated(self):
        """Auth failure on bot_bad and disconnect on bot_flaky never disrupt bot_healthy."""
        flaky_attempts = 0
        delivered_events = asyncio.Event()
        received: dict[str, list[str]] = {}

        async def _ws_handler(websocket):
            nonlocal flaky_attempts
            path = websocket.request.path if hasattr(websocket, "request") else getattr(websocket, "path", "/")
            ch_key = path.strip("/").split("?")[0]
            if ch_key == "flaky":
                flaky_attempts += 1
                if flaky_attempts == 1:
                    await websocket.close(code=1011, reason="simulated drop")
                    return
            frame = _make_feishu_data_frame(
                _p2_message_payload(
                    msg_id=f"om_{ch_key}_1",
                    chat_id="oc_p2p",
                    chat_type="p2p",
                    text=f"ping from {ch_key}",
                    bot_open_id=f"ou_bot_{ch_key}",
                ),
                msg_id=f"f_{ch_key}",
            )
            await websocket.send(frame)
            await websocket.recv()
            await websocket.wait_closed()

        async with websockets.serve(_ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]

            async def _on_msg(ch: ChannelConfig, payload: dict) -> bool:
                received.setdefault(ch.name, []).append(payload["id"])
                if "feishu:healthy" in received and "feishu:flaky" in received:
                    delivered_events.set()
                return True

            def _make_conn(ch: ChannelConfig) -> FeishuChannelConnection:
                prof = ch.secret_profile or "default"

                def _creds(c: ChannelConfig) -> tuple[str, str]:
                    if c.secret_profile == "bad":
                        raise ValueError("invalid app_secret for bad channel")
                    return f"app_{prof}", f"sec_{prof}"

                return FeishuChannelConnection(
                    ch,
                    on_message=_on_msg,
                    credentials_loader=_creds,
                    bot_open_id_fetcher=AsyncMock(return_value=f"ou_bot_{prof}"),
                    endpoint_fetcher=AsyncMock(
                        return_value=(f"ws://127.0.0.1:{port}/{prof}?device_id=d&service_id=1", {"PingInterval": 60})
                    ),
                    policy_loader=lambda: ({"enabled": True, "require_keyword": False, "whitelist_mode": "open", "whitelist_open_ids": []}, {}),
                    api_client_factory=lambda _a, _s: None,
                    initial_backoff=0.05,
                    max_backoff=0.1,
                    startup_delay=0.0,
                    enable_directory_write=False,
                    enable_reaction=False,
                )

            channels = [
                ChannelConfig(name="feishu:bad", poll_recipe="feishu_stream_messages", notify_recipe="feishu_send_message", mode="stream", secret_profile="bad"),
                ChannelConfig(name="feishu:flaky", poll_recipe="feishu_stream_messages", notify_recipe="feishu_send_message", mode="stream", secret_profile="flaky"),
                ChannelConfig(name="feishu:healthy", poll_recipe="feishu_stream_messages", notify_recipe="feishu_send_message", mode="stream", secret_profile="healthy"),
            ]
            pool = FeishuMultiStreamManager(on_message=_on_msg, connection_factory=_make_conn)
            await pool.start(channels)
            try:
                await asyncio.wait_for(delivered_events.wait(), timeout=5.0)
                assert received["feishu:healthy"] == ["om_healthy_1"]
                assert received["feishu:flaky"] == ["om_flaky_1"]
                assert "feishu:bad" not in received
                assert flaky_attempts >= 2
                assert pool.get_connection("feishu:healthy").reconnect_count == 0
                assert pool.get_connection("feishu:flaky").reconnect_count >= 1
                assert pool.get_connection("feishu:bad").status == "reconnecting"
            finally:
                await pool.stop()

    @pytest.mark.asyncio
    async def test_scheduler_hot_reload_and_single_channel_restart(self):
        """Hot add/remove/restart via IngestionScheduler never disturbs unchanged Feishu channels."""
        connect_counts: dict[str, int] = {}

        async def _ws_handler(websocket):
            path = websocket.request.path if hasattr(websocket, "request") else getattr(websocket, "path", "/")
            ch_key = path.strip("/").split("?")[0]
            connect_counts[ch_key] = connect_counts.get(ch_key, 0) + 1
            await websocket.wait_closed()

        async with websockets.serve(_ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]

            ch_a = ChannelConfig(name="feishu:a", poll_recipe="feishu_stream_messages", notify_recipe="feishu_send_message", mode="stream", secret_profile="a")
            ch_b = ChannelConfig(name="feishu:b", poll_recipe="feishu_stream_messages", notify_recipe="feishu_send_message", mode="stream", secret_profile="b")
            ch_c = ChannelConfig(name="feishu:c", poll_recipe="feishu_stream_messages", notify_recipe="feishu_send_message", mode="stream", secret_profile="c")

            scheduler = IngestionScheduler([ch_a, ch_b])
            scheduler._feishu_pool = FeishuMultiStreamManager(
                on_message=scheduler.ingest_message,
                connection_factory=lambda c: FeishuChannelConnection(
                    c,
                    on_message=scheduler.ingest_message,
                    credentials_loader=lambda ch: (f"app_{ch.secret_profile}", f"sec_{ch.secret_profile}"),
                    bot_open_id_fetcher=AsyncMock(return_value=f"ou_bot_{c.secret_profile}"),
                    endpoint_fetcher=AsyncMock(
                        return_value=(f"ws://127.0.0.1:{port}/{c.secret_profile}?device_id=d&service_id=1", {"PingInterval": 60})
                    ),
                    policy_loader=lambda: ({"enabled": True, "require_keyword": False, "whitelist_mode": "open", "whitelist_open_ids": []}, {}),
                    api_client_factory=lambda _a, _s: None,
                    initial_backoff=0.05,
                    max_backoff=0.1,
                    startup_delay=0.0,
                    enable_directory_write=False,
                    enable_reaction=False,
                ),
            )

            await scheduler.start()
            try:
                deadline = time.monotonic() + 3.0
                while (connect_counts.get("a", 0) < 1 or connect_counts.get("b", 0) < 1) and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)

                conn_a_before = scheduler._feishu_pool.get_connection("feishu:a")
                conn_b_before = scheduler._feishu_pool.get_connection("feishu:b")
                assert set(scheduler.active_channel_names) == {"feishu:a", "feishu:b"}

                # Hot add feishu:c via reload -> feishu:a & feishu:b stay on SAME connection instances!
                await scheduler.reload(enabled=True, channels=[ch_a, ch_b, ch_c])
                deadline = time.monotonic() + 3.0
                while connect_counts.get("c", 0) < 1 and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                assert scheduler._feishu_pool.get_connection("feishu:a") is conn_a_before
                assert scheduler._feishu_pool.get_connection("feishu:b") is conn_b_before
                assert set(scheduler.active_channel_names) == {"feishu:a", "feishu:b", "feishu:c"}

                # Hot restart ONLY secret_profile="b" -> only b reconnects; a and c untouched!
                restarted = await scheduler.restart_recipe_streams("feishu_stream_messages", secret_profile="b")
                assert restarted == ["feishu:b"]
                deadline = time.monotonic() + 3.0
                while connect_counts.get("b", 0) < 2 and time.monotonic() < deadline:
                    await asyncio.sleep(0.02)
                assert connect_counts["a"] == 1
                assert connect_counts["b"] == 2
                assert connect_counts["c"] == 1
                assert scheduler._feishu_pool.get_connection("feishu:a") is conn_a_before

                # Hot remove feishu:c via reload
                await scheduler.reload(enabled=True, channels=[ch_a, ch_b])
                assert set(scheduler.active_channel_names) == {"feishu:a", "feishu:b"}
                assert scheduler._feishu_pool.get_connection("feishu:a") is conn_a_before
            finally:
                await scheduler.stop()

    @pytest.mark.asyncio
    async def test_unsubscribed_events_500_burst_silent_zero_error_logs_and_nonblocking(
        self, caplog: pytest.LogCaptureFixture
    ):
        """500 high-frequency unsubscribed events produce 0 ERROR/WARNING logs & never block im.message.receive_v1."""
        unsubscribed_types = [
            "im.message.message_read_v1",
            "im.message.reaction.created_v1",
            "im.message.reaction.deleted_v1",
        ]
        all_acks: list[dict] = []
        done_sending = asyncio.Event()

        async def _ws_handler(websocket):
            # Interleave 500 unsubscribed events with 10 valid P0 messages
            for idx in range(500):
                ev_type = unsubscribed_types[idx % len(unsubscribed_types)]
                await websocket.send(
                    _make_feishu_data_frame(
                        _p2_unsubscribed_payload(ev_type, idx),
                        msg_id=f"ign_{idx}",
                    )
                )
                all_acks.append(_parse_ws_ack(await websocket.recv()))
                if idx % 50 == 0:
                    msg_idx = idx // 50
                    await websocket.send(
                        _make_feishu_data_frame(
                            _p2_message_payload(
                                msg_id=f"om_valid_{msg_idx}",
                                chat_id="oc_p2p_fast",
                                chat_type="p2p",
                                text=f"valid message {msg_idx}",
                                bot_open_id="ou_bot_silent",
                            ),
                            msg_id=f"val_{msg_idx}",
                        )
                    )
                    all_acks.append(_parse_ws_ack(await websocket.recv()))
            done_sending.set()
            await websocket.wait_closed()

        received_valid: list[str] = []

        async def _on_msg(_ch: ChannelConfig, payload: dict) -> bool:
            received_valid.append(payload["id"])
            return True

        async with websockets.serve(_ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            ch = ChannelConfig(
                name="feishu:silent_test",
                poll_recipe="feishu_stream_messages",
                notify_recipe="feishu_send_message",
                mode="stream",
                secret_profile="silent_test",
            )
            pool = FeishuMultiStreamManager(
                on_message=_on_msg,
                connection_factory=lambda c: FeishuChannelConnection(
                    c,
                    on_message=_on_msg,
                    credentials_loader=lambda _ch: ("app_s", "sec_s"),
                    bot_open_id_fetcher=AsyncMock(return_value="ou_bot_silent"),
                    endpoint_fetcher=AsyncMock(
                        return_value=(f"ws://127.0.0.1:{port}/silent?device_id=d&service_id=1", {"PingInterval": 60})
                    ),
                    policy_loader=lambda: ({"enabled": True, "require_keyword": False, "whitelist_mode": "open", "whitelist_open_ids": []}, {}),
                    api_client_factory=lambda _a, _s: None,
                    initial_backoff=0.05,
                    max_backoff=0.1,
                    startup_delay=0.0,
                    enable_directory_write=False,
                    enable_reaction=False,
                ),
            )
            with caplog.at_level(logging.WARNING):
                await pool.start([ch])
                try:
                    await asyncio.wait_for(done_sending.wait(), timeout=15.0)
                    deadline = time.monotonic() + 3.0
                    while len(received_valid) < 10 and time.monotonic() < deadline:
                        await asyncio.sleep(0.02)

                    status = pool.get_status()
                    assert len(all_acks) == 510
                    assert all(ack["code"] == 200 for ack in all_acks)
                    assert len(received_valid) == 10
                    assert status["ignored_events_total"] == 500
                    assert status["ignored_events_by_type"]["im.message.message_read_v1"] == 167
                    assert status["ignored_events_by_type"]["im.message.reaction.created_v1"] == 167
                    assert status["ignored_events_by_type"]["im.message.reaction.deleted_v1"] == 166
                finally:
                    await pool.stop()

            # Zero WARNING or ERROR records emitted by unsubscribed events
            bad_records = [r for r in caplog.records if r.levelno >= logging.WARNING]
            assert bad_records == [], f"Unexpected warning/error logs: {[r.getMessage() for r in bad_records]}"

    @pytest.mark.asyncio
    async def test_card_action_in_process_roundtrip(self):
        """card.action.trigger executes in-process and returns HTTP 200 + frozen Card 2.0 in WS reply."""
        ack_holder: list[dict] = []
        done = asyncio.Event()

        async def _ws_handler(websocket):
            await websocket.send(
                _make_feishu_data_frame(
                    _p2_card_action_payload("corr_p2_1"),
                    msg_id="card_f1",
                )
            )
            ack_holder.append(_parse_ws_ack(await websocket.recv()))
            done.set()
            await websocket.wait_closed()

        card_calls: list[dict] = []

        async def _on_card(payload: dict) -> dict:
            card_calls.append(payload)
            return {
                "ok": True,
                "status": "answered",
                "toast": {"type": "success", "content": "已确认执行"},
                "resolved_summary": {
                    "answer_text": "【answer】A · 立即推进",
                    "answered_by": "owner",
                    "answered_at": "2026-12-29T15:00:00+08:00",
                },
            }

        async with websockets.serve(_ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            ch = ChannelConfig(
                name="feishu:card_bot",
                poll_recipe="feishu_stream_messages",
                notify_recipe="feishu_send_message",
                mode="stream",
                secret_profile="card_bot",
            )
            pool = FeishuMultiStreamManager(
                on_message=AsyncMock(return_value=True),
                on_card_action=_on_card,
                connection_factory=lambda c: FeishuChannelConnection(
                    c,
                    on_message=AsyncMock(return_value=True),
                    on_card_action=_on_card,
                    credentials_loader=lambda _ch: ("app_c", "sec_c"),
                    bot_open_id_fetcher=AsyncMock(return_value="ou_bot_card"),
                    endpoint_fetcher=AsyncMock(
                        return_value=(f"ws://127.0.0.1:{port}/card?device_id=d&service_id=1", {"PingInterval": 60})
                    ),
                    policy_loader=lambda: ({"enabled": True, "require_keyword": False, "whitelist_mode": "open", "whitelist_open_ids": []}, {}),
                    api_client_factory=lambda _a, _s: None,
                    initial_backoff=0.05,
                    max_backoff=0.1,
                    startup_delay=0.0,
                    enable_directory_write=False,
                    enable_reaction=False,
                ),
            )
            await pool.start([ch])
            try:
                await asyncio.wait_for(done.wait(), timeout=5.0)
                assert len(card_calls) == 1
                assert card_calls[0]["correlation_id"] == "corr_p2_1"
                assert card_calls[0]["secret_profile"] == "card_bot"
                assert ack_holder[0]["code"] == 200
                decoded = json.loads(base64.b64decode(ack_holder[0]["data"]).decode("utf-8"))
                assert decoded["toast"]["content"] == "已确认执行"
                assert decoded["card"]["data"]["schema"] == "2.0"
                assert decoded["card"]["data"]["header"]["title"]["content"] == "已提交决策"
            finally:
                await pool.stop()

    @pytest.mark.asyncio
    async def test_card_action_tuple_unpack_and_branches_e2e(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        """Regression: scheduler._dispatch_card & feishu_pool._handle_card_action_event must unpack
        (status_code, body) tuples from handle_card_action across answered / cancel_auto_select /
        countersign / expired / forbidden / not_found branches without misreporting callback error.
        """
        from frago.decision_inbox.service import DecisionInboxService
        from frago.decision_inbox.store import DecisionInboxStore
        from frago.server.services import channel_card_coordinator
        from frago.server.services.ingestion.scheduler import IngestionScheduler

        ch = ChannelConfig(
            name="feishu:card_tuple",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
            secret_profile="card_tuple",
        )

        def _make_card_event(corr_id: str, value: dict, *, operator_open_id: str = "ou_owner_1"):
            return SimpleNamespace(
                event=SimpleNamespace(
                    operator=SimpleNamespace(open_id=operator_open_id, user_id="u_owner_1", union_id="on_1"),
                    context=SimpleNamespace(
                        open_message_id="om_card_1",
                        open_chat_id="oc_chat_1",
                        chat_type="group",
                    ),
                    action=SimpleNamespace(value=value, form_value={}),
                )
            )

        # 1. End-to-end with real DecisionInboxService + real channel_card_coordinator.handle_card_action
        #    routed through IngestionScheduler._ensure_feishu_pool()._on_card_action (_dispatch_card)
        monkeypatch.setenv("FRAGO_DECISION_INBOX_DIR", str(tmp_path / "decision-inbox"))
        inbox_svc = DecisionInboxService(store=DecisionInboxStore(tmp_path / "decision-inbox"))
        monkeypatch.setattr(
            channel_card_coordinator,
            "get_decision_inbox_service",
            lambda: inbox_svc,
        )
        monkeypatch.setattr(
            channel_card_coordinator,
            "_dispatch_wakeup",
            AsyncMock(return_value=True),
        )

        item_ok = inbox_svc.register_channel_card(
            card={
                "question": "是否推进上线？",
                "action_type": "single-choice",
                "options": [
                    {"key": "A", "label": "立即推进", "effect": "执行发布", "recommended": True, "reversible": True},
                    {"key": "B", "label": "暂缓", "effect": "保持现状", "reversible": True},
                ],
                "recommended": "A",
                "auto_select_after": 120,
            },
            conv_key="feishu:card_tuple:group:oc_chat_1",
            channel="feishu:card_tuple",
            reply_context={"chat_id": "oc_chat_1", "chat_type": "group", "secret_profile": "card_tuple"},
            turn_marker="turn:ok",
        )
        item_cancel = inbox_svc.register_channel_card(
            card={
                "question": "倒计时待取消卡",
                "action_type": "single-choice",
                "options": [
                    {"key": "A", "label": "方案甲", "effect": "执行甲", "recommended": True, "reversible": True},
                    {"key": "B", "label": "方案乙", "effect": "执行乙", "reversible": True},
                ],
                "recommended": "A",
                "auto_select_after": 180,
            },
            conv_key="feishu:card_tuple:group:oc_chat_1",
            channel="feishu:card_tuple",
            reply_context={"chat_id": "oc_chat_1", "chat_type": "group", "secret_profile": "card_tuple"},
            turn_marker="turn:cancel",
        )
        item_expired = inbox_svc.register_channel_card(
            card={
                "question": "已超时卡",
                "action_type": "single-choice",
                "options": [{"key": "A", "label": "甲", "effect": "执行甲"}],
            },
            conv_key="feishu:card_tuple:group:oc_chat_1",
            channel="feishu:card_tuple",
            reply_context={"chat_id": "oc_chat_1", "chat_type": "group", "secret_profile": "card_tuple"},
            turn_marker="turn:expired",
            ttl_hours=0.0001,
            now=1000.0,
        )
        # Expire item_expired explicitly via get(now=...)
        inbox_svc.get(item_expired["proposal_id"], now=2000.0)

        scheduler = IngestionScheduler([ch])
        pool = scheduler._ensure_feishu_pool()
        conn = FeishuChannelConnection(
            ch,
            on_message=AsyncMock(return_value=True),
            on_card_action=pool._on_card_action,
        )

        # 1a) Normal click -> real (200, body) unpacked by _dispatch_card -> success toast + frozen card
        resp_ok = await conn._handle_card_action_event(
            _make_card_event(item_ok["proposal_id"], {"correlation_id": item_ok["proposal_id"], "key": "A"})
        )
        assert resp_ok.toast.type == "success"
        assert "卡片回调响应异常" not in resp_ok.toast.content
        assert resp_ok.card is not None
        assert resp_ok.card.type == "raw"
        assert resp_ok.card.data["schema"] == "2.0"
        assert resp_ok.card.data["header"]["template"] == "green"

        # 1b) Cancel auto-select countdown -> real (200, body) with status="pending" + active card_override (NOT frozen!)
        resp_cancel = await conn._handle_card_action_event(
            _make_card_event(
                item_cancel["proposal_id"],
                {"correlation_id": item_cancel["proposal_id"], "action": "cancel_auto_select"},
            )
        )
        assert resp_cancel.toast.type == "info"
        assert "取消自动选择" in resp_cancel.toast.content
        assert resp_cancel.card is not None
        assert resp_cancel.card.data["schema"] == "2.0"
        # Active card must NOT be frozen as green/grey "已提交决策" / "决策卡已失效"
        assert resp_cancel.card.data["header"]["title"]["content"] != "已提交决策"
        assert resp_cancel.card.data["header"]["title"]["content"] != "决策卡已失效"
        assert inbox_svc.get(item_cancel["proposal_id"])["status"] == "pending"

        # 1c) Expired card -> real (409, body) -> warning toast + frozen expired card
        resp_exp = await conn._handle_card_action_event(
            _make_card_event(item_expired["proposal_id"], {"correlation_id": item_expired["proposal_id"], "key": "A"})
        )
        assert resp_exp.toast.type == "warning"
        assert "超时" in resp_exp.toast.content or "失效" in resp_exp.toast.content
        assert resp_exp.card is not None
        assert resp_exp.card.data["schema"] == "2.0"

        # 1d) Non-existent card -> real (404, body) -> warning toast, NO card freeze
        resp_404 = await conn._handle_card_action_event(
            _make_card_event("dec_nonexistent_404", {"correlation_id": "dec_nonexistent_404", "key": "A"})
        )
        assert resp_404.toast.type == "warning"
        assert "不存在" in resp_404.toast.content
        assert getattr(resp_404, "card", None) is None

        # 2. Direct fallback in FeishuChannelConnection when on_card_action=None (calls handle_card_action directly)
        item_direct = inbox_svc.register_channel_card(
            card={
                "question": "直连兜底卡",
                "action_type": "single-choice",
                "options": [{"key": "A", "label": "确认", "effect": "执行"}],
            },
            conv_key="feishu:card_tuple:group:oc_chat_1",
            channel="feishu:card_tuple",
            reply_context={"chat_id": "oc_chat_1", "chat_type": "group", "secret_profile": "card_tuple"},
            turn_marker="turn:direct",
        )
        conn_direct = FeishuChannelConnection(
            ch,
            on_message=AsyncMock(return_value=True),
            on_card_action=None,
        )
        resp_direct = await conn_direct._handle_card_action_event(
            _make_card_event(item_direct["proposal_id"], {"correlation_id": item_direct["proposal_id"], "key": "A"})
        )
        assert resp_direct.toast.type == "success"
        assert "卡片回调响应异常" not in resp_direct.toast.content
        assert resp_direct.card is not None
        assert resp_direct.card.data["header"]["template"] == "green"

        # 2b) Full WebSocket frame roundtrip with real _dispatch_card + real handle_card_action
        item_ws = inbox_svc.register_channel_card(
            card={
                "question": "WS 端到端实测卡",
                "action_type": "single-choice",
                "options": [{"key": "A", "label": "批准", "effect": "立即执行"}],
            },
            conv_key="feishu:card_tuple:group:oc_chat_1",
            channel="feishu:card_tuple",
            reply_context={"chat_id": "oc_chat_1", "chat_type": "group", "secret_profile": "card_tuple"},
            turn_marker="turn:ws",
        )
        ws_acks: list[dict] = []
        ws_done = asyncio.Event()

        async def _ws_card_server(websocket):
            await websocket.send(
                _make_feishu_data_frame(
                    _p2_card_action_payload(item_ws["proposal_id"]),
                    msg_id="ws_card_real_1",
                )
            )
            ws_acks.append(_parse_ws_ack(await websocket.recv()))
            ws_done.set()
            await websocket.wait_closed()

        async with websockets.serve(_ws_card_server, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            ws_pool = FeishuMultiStreamManager(
                on_message=AsyncMock(return_value=True),
                on_card_action=pool._on_card_action,
                connection_factory=lambda c: FeishuChannelConnection(
                    c,
                    on_message=AsyncMock(return_value=True),
                    on_card_action=pool._on_card_action,
                    credentials_loader=lambda _ch: ("app_ws", "sec_ws"),
                    bot_open_id_fetcher=AsyncMock(return_value="ou_bot_ws"),
                    endpoint_fetcher=AsyncMock(
                        return_value=(f"ws://127.0.0.1:{port}/ws_card?device_id=d&service_id=1", {"PingInterval": 60})
                    ),
                    policy_loader=lambda: ({"enabled": True, "require_keyword": False, "whitelist_mode": "open", "whitelist_open_ids": []}, {}),
                    api_client_factory=lambda _a, _s: None,
                    initial_backoff=0.05,
                    max_backoff=0.1,
                    startup_delay=0.0,
                    enable_directory_write=False,
                    enable_reaction=False,
                ),
            )
            await ws_pool.start([ch])
            try:
                await asyncio.wait_for(ws_done.wait(), timeout=5.0)
                assert ws_acks[0]["code"] == 200
                ws_decoded = json.loads(base64.b64decode(ws_acks[0]["data"]).decode("utf-8"))
                assert ws_decoded["toast"]["type"] == "success"
                assert "卡片回调响应异常" not in ws_decoded["toast"]["content"]
                assert ws_decoded["card"]["data"]["schema"] == "2.0"
                assert ws_decoded["card"]["data"]["header"]["template"] == "green"
                assert inbox_svc.get(item_ws["proposal_id"])["status"] == "resolved"
            finally:
                await ws_pool.stop()

        # 3. Direct tuple-returning custom callback (e.g. countersign pending updated_card & 403 forbidden)
        live_card = {"schema": "2.0", "header": {"title": {"tag": "plain_text", "content": "会签进度 1/2"}, "template": "blue"}, "body": {"elements": []}}
        conn_tuple = FeishuChannelConnection(
            ch,
            on_message=AsyncMock(return_value=True),
            on_card_action=AsyncMock(
                side_effect=[
                    (200, {"ok": True, "status": "pending", "toast": {"type": "success", "content": "已记录你的确认（1/2）"}, "updated_card": live_card}),
                    (403, {"ok": False, "status": "pending", "toast": {"type": "error", "content": "无权操作该决策卡"}}),
                ]
            ),
        )
        resp_cs = await conn_tuple._handle_card_action_event(_make_card_event("dec_cs", {"correlation_id": "dec_cs", "key": "A"}))
        assert resp_cs.toast.type == "success"
        assert resp_cs.card is not None
        assert resp_cs.card.data["header"]["title"]["content"] == "会签进度 1/2"

        resp_403 = await conn_tuple._handle_card_action_event(_make_card_event("dec_cs", {"correlation_id": "dec_cs", "key": "A"}))
        assert resp_403.toast.type == "error"
        assert "无权" in resp_403.toast.content
        assert getattr(resp_403, "card", None) is None

    def test_standalone_recipe_silent_dispatcher_ignores_unsubscribed_events(self):
        """Standalone feishu_stream_messages/recipe.py wrapper also silently ignores unsubscribed events."""
        import lark_oapi as lark

        runtime_dir = str(Path(__file__).resolve().parents[3] / "src/frago/recipes/runtime")
        recipe_path = (
            Path(__file__).resolve().parents[3]
            / "src/frago/resources/recipes/atomic/system/feishu_stream_messages/recipe.py"
        )
        added = runtime_dir not in sys.path
        if added:
            sys.path.insert(0, runtime_dir)
        try:
            import frago_recipe

            spec = importlib.util.spec_from_file_location("feishu_stream_silent_test_mod", recipe_path)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            with patch.object(frago_recipe.Recipe, "main", classmethod(lambda cls, argv=None: None)):
                spec.loader.exec_module(mod)
        finally:
            if added and runtime_dir in sys.path:
                sys.path.remove(runtime_dir)

        received: list[object] = []
        inner = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(lambda ev: received.append(ev))
            .build()
        )
        wrapped = mod._SilentUnsubscribedEventDispatcher(inner)

        for idx, ev_type in enumerate(
            ("im.message.message_read_v1", "im.message.reaction.created_v1", "im.message.reaction.deleted_v1")
        ):
            payload = json.dumps(_p2_unsubscribed_payload(ev_type, idx)).encode("utf-8")
            assert wrapped._do_without_validation(payload) is None

        assert wrapped.stats()["total_ignored"] == 3
        assert received == []

        # Subscribed event still dispatches normally
        msg_payload = json.dumps(
            _p2_message_payload(
                msg_id="om_standalone_1",
                chat_id="oc_1",
                chat_type="p2p",
                text="hello",
                bot_open_id="ou_bot",
            )
        ).encode("utf-8")
        wrapped._do_without_validation(msg_payload)
        assert len(received) == 1

    def test_silent_dispatcher_direct_unit(self):
        """SilentUnsubscribedEventDispatcher handles p2, p1, and malformed payloads without raising."""
        fake_inner = SimpleNamespace(
            _callback_processor_map={},
            _processorMap={"p2.im.message.receive_v1": object()},
            _do_without_validation=lambda pl: {"handled": True},
        )
        disp = SilentUnsubscribedEventDispatcher(fake_inner)

        assert disp._do_without_validation(
            json.dumps(_p2_unsubscribed_payload("im.message.message_read_v1", 1)).encode("utf-8")
        ) is None
        assert disp._do_without_validation(
            json.dumps({"uuid": "u1", "event": {"type": "message_read"}}).encode("utf-8")
        ) is None
        assert disp._do_without_validation(b"{not-json") is None
        assert disp.stats() == {
            "total_ignored": 3,
            "by_event_type": {
                "im.message.message_read_v1": 1,
                "message_read": 1,
                "unknown": 1,
            },
        }
        assert disp._do_without_validation(
            json.dumps(
                _p2_message_payload(
                    msg_id="m1", chat_id="c1", text="hi", bot_open_id="ou_b"
                )
            ).encode("utf-8")
        ) == {"handled": True}
