"""Phase 1 comprehensive regression tests: admission, queueing, pressure reclaim, and CfT sleep."""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from frago.browser.extension.native_host import Daemon
from frago.browser.extension.protocol import encode_frame, read_frame_async
from frago.ontology import ActionContractError
from frago.resource_boundary.admission import (
    PressureContext,
    can_dequeue_schedule_item,
    classify_admission_priority,
    evaluate_dispatch_admission,
    is_system_self_protect_schedule,
    select_and_dequeue_ready_dispatches,
)
from frago.resource_boundary.browser_sleep import (
    ManagedBrowserProbe,
    is_managed_cft_profile_dir,
    maybe_sleep_idle_managed_cft,
    sleep_idle_managed_cft,
)
from frago.server.services.harness_lifecycle_coordinator import (
    AgentHarnessLifecycleCoordinator,
    TmuxHarnessMeta,
)
from frago.server.services.scheduler_service import SchedulerService
from frago.session import async_dispatch
from frago.session.store import SessionOntologyStore, reset_default_session_store_cache


def _ctx(
    state: str = "L0_normal",
    *,
    self_ratio: float = 0.30,
    total_gib: float = 16.0,
    trending_down: bool = False,
    host_warn: bool = False,
    host_crit: bool = False,
) -> PressureContext:
    l0 = max(3, int(total_gib // 4))
    return PressureContext(
        pressure_state=state,
        self_memory_ratio=self_ratio,
        total_memory_gib=total_gib,
        l0_concurrency_limit=l0,
        l1_p2_concurrency_limit=max(1, l0 // 2),
        host_pressure_warning=host_warn,
        host_pressure_critical=host_crit,
        memory_trending_down=trending_down,
        source="test",
    )


class TestPriorityClassificationAndAdmissionMatrix:
    def test_p0_p1_exempt_and_human_vs_programmatic_employee_distinction(self) -> None:
        # Human directly chatting with an employee (web/terminal/channel) -> P0
        assert classify_admission_priority(origin="web", is_async_dispatch=False, env={}) == "P0"
        assert classify_admission_priority(origin="channel", is_async_dispatch=False, env={}) == "P0"
        # Completed async callback delivery -> P1
        assert classify_admission_priority(is_callback_delivery=True, env={}) == "P1"
        # Programmatic 1-hop employee/clone/worker call -> P2
        assert (
            classify_admission_priority(
                is_async_dispatch=True, caller_depth=0, env={}
            )
            == "P2"
        )
        # Cascading multi-hop (>=2) fan-out -> P3
        assert (
            classify_admission_priority(
                is_async_dispatch=True,
                caller_depth=1,
                env={"FRAGO_ASYNC_DISPATCH_CHILD": "1"},
            )
            == "P3"
        )
        # Unattended schedule -> P4; whitelisted self-protect recipe -> P0
        assert (
            classify_admission_priority(
                origin="schedule", unattended_schedule=True, env={}
            )
            == "P4"
        )
        assert (
            classify_admission_priority(
                origin="schedule",
                unattended_schedule=True,
                is_self_protect_whitelist=True,
                env={},
            )
            == "P0"
        )

    def test_p0_p1_always_admitted_even_under_l3_critical(self) -> None:
        l3 = _ctx("L3_critical", self_ratio=0.82, host_crit=True)
        for prio in ("P0", "P1"):
            d = evaluate_dispatch_admission(
                priority=prio,
                pressure_ctx=l3,
                active_background_count=20,
            )
            assert d.decision == "admit"

    def test_l0_16g_4way_cap_l1_halved_and_idle_resident_reuse(self) -> None:
        l0 = _ctx("L0_normal", self_ratio=0.35, total_gib=16.0)
        # 16 GiB -> 4 slots in L0
        assert evaluate_dispatch_admission(priority="P2", pressure_ctx=l0, active_background_count=3).decision == "admit"
        assert evaluate_dispatch_admission(priority="P2", pressure_ctx=l0, active_background_count=4).decision == "queue"

        # L1 warning -> P3/P4 queued immediately, P2 halved to 2
        l1 = _ctx("L1_warning", self_ratio=0.55, total_gib=16.0)
        assert evaluate_dispatch_admission(priority="P4", pressure_ctx=l1, active_background_count=0).decision == "queue"
        assert evaluate_dispatch_admission(priority="P3", pressure_ctx=l1, active_background_count=0).decision == "queue"
        assert evaluate_dispatch_admission(priority="P2", pressure_ctx=l1, active_background_count=1).decision == "admit"
        assert evaluate_dispatch_admission(priority="P2", pressure_ctx=l1, active_background_count=2).decision == "queue"
        # Reusing an idle resident session is preferred over cold start under L1
        assert (
            evaluate_dispatch_admission(
                priority="P2",
                pressure_ctx=l1,
                active_background_count=2,
                reuses_idle_resident=True,
            ).decision
            == "admit"
        )

        # L2 & L3 queue all background dispatches
        l2 = _ctx("L2_throttle", self_ratio=0.65, total_gib=16.0)
        assert evaluate_dispatch_admission(priority="P2", pressure_ctx=l2, active_background_count=0).decision == "queue"
        l3 = _ctx("L3_critical", self_ratio=0.80, total_gib=16.0)
        assert evaluate_dispatch_admission(priority="P2", pressure_ctx=l3, active_background_count=0).decision == "queue"


class TestDispatchQueueLifecycleAndTimeoutExclusion:
    def test_l0_cap_queues_5th_dispatch_with_queued_receipt_and_priority_dequeue(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        frago_dir = tmp_path / "frago_home"
        frago_dir.mkdir(parents=True)
        monkeypatch.setenv("FRAGO_HOME", str(frago_dir))
        monkeypatch.setenv("FRAGO_SESSION_DB_PATH", str(frago_dir / "workbench" / "session-ontology.db"))
        reset_default_session_store_cache()
        async_dispatch.clear_dispatch_cache()

        spawned: list[Path] = []
        monkeypatch.setattr(async_dispatch, "_async_spawner_override", spawned.append)
        monkeypatch.setattr(
            "frago.employee.service.check_execution_role_worker_dispatch_guard",
            lambda _sid: None,
        )

        # Persist L0_normal 16 GiB pressure state into ontology SQLite
        store = SessionOntologyStore(frago_dir / "workbench" / "session-ontology.db")
        store.upsert_host_resource_pressure_state(
            machine_id="local",
            pressure_state="L0_normal",
            self_memory_bytes=int(4.0 * (1024**3)),
            total_memory_bytes=int(16.0 * (1024**3)),
            self_memory_ratio=0.25,
            l0_concurrency_limit=4,
        )

        # Dispatch 4 workers -> all admitted immediately
        admitted_jobs = []
        for i in range(4):
            j = async_dispatch.dispatch_worker_turn_async(
                mode="new",
                caller_session_id="caller-root",
                caller_cwd=str(tmp_path),
                target_session_id=f"worker-{i}",
                agent="coreagent",
                cwd=str(tmp_path),
                prompt=f"task {i}",
                task_summary=f"task {i}",
            )
            assert j.status == "running"
            admitted_jobs.append(j)
        assert len(spawned) == 4

        # 5th worker -> smoothly queued with [queued] receipt (exit-0 compatible)
        q_p4_env_job = None
        monkeypatch.setenv("FRAGO_SESSION_ORIGIN", "schedule")
        q_p4_env_job = async_dispatch.dispatch_worker_turn_async(
            mode="new",
            caller_session_id="caller-sched",
            caller_cwd=str(tmp_path),
            target_session_id="worker-p4",
            agent="coreagent",
            cwd=str(tmp_path),
            prompt="scheduled task",
            task_summary="scheduled task",
        )
        monkeypatch.delenv("FRAGO_SESSION_ORIGIN", raising=False)
        assert q_p4_env_job.status == "queued"
        assert q_p4_env_job.admission_priority == "P4"
        assert q_p4_env_job.started_at is None

        # Enqueue a P3 (multi-hop) and a P2 (1-hop) while cap is full
        monkeypatch.setenv("FRAGO_ASYNC_DISPATCH_CHILD", "1")
        q_p3_job = async_dispatch.dispatch_worker_turn_async(
            mode="new",
            caller_session_id="worker-0",
            caller_cwd=str(tmp_path),
            target_session_id="worker-p3",
            agent="coreagent",
            cwd=str(tmp_path),
            prompt="cascade task",
            task_summary="cascade task",
        )
        monkeypatch.delenv("FRAGO_ASYNC_DISPATCH_CHILD", raising=False)
        assert q_p3_job.status == "queued"
        assert q_p3_job.admission_priority == "P3"

        q_p2_job = async_dispatch.dispatch_worker_turn_async(
            mode="new",
            caller_session_id="caller-root",
            caller_cwd=str(tmp_path),
            target_session_id="worker-p2",
            agent="coreagent",
            cwd=str(tmp_path),
            prompt="interactive 1-hop task",
            task_summary="interactive 1-hop task",
        )
        assert q_p2_job.status == "queued"
        assert q_p2_job.admission_priority == "P2"
        assert len(spawned) == 4  # none of the queued jobs spawned yet

        # Check [queued] receipt formats (text and json)
        txt = async_dispatch.format_dispatched_receipt(q_p2_job, output_format="text")
        assert txt.startswith("[queued]")
        assert q_p2_job.job_id in txt
        assert "self_mem_pct=25.0%" in txt
        parsed_json = json.loads(async_dispatch.format_dispatched_receipt(q_p2_job, output_format="json"))
        assert parsed_json["status"] == "queued"
        assert parsed_json["job_id"] == q_p2_job.job_id

        # Orphan reaper MUST NOT reap queued jobs even if created long ago
        old_ts = (datetime.now() - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
        q_p2_job.created_at = old_ts
        q_p2_job.updated_at = old_ts
        async_dispatch.save_dispatch_job(q_p2_job)
        reap_summary = async_dispatch.reconcile_callback_ledger_and_orphans(trigger="test_reconcile")
        assert q_p2_job.job_id not in reap_summary.get("reaped", [])
        assert async_dispatch.load_dispatch_job(q_p2_job.job_id).status == "queued"  # type: ignore[union-attr]

        # Priority order MUST be P2 > P3 > P4
        ordered = async_dispatch.list_queued_dispatch_jobs()
        assert [j.job_id for j in ordered] == [q_p2_job.job_id, q_p3_job.job_id, q_p4_env_job.job_id]

        # L3 freezes dequeue completely
        assert select_and_dequeue_ready_dispatches(
            pressure_ctx=_ctx("L3_critical", self_ratio=0.80),
            active_background_count=0,
        ) == []

        # L2 anti-starvation floor: active==0 + memory trending down -> dequeues exactly 1 (P2 first)
        assert select_and_dequeue_ready_dispatches(
            pressure_ctx=_ctx("L2_throttle", self_ratio=0.65, trending_down=True),
            active_background_count=1,
        ) == []
        l2_popped = select_and_dequeue_ready_dispatches(
            pressure_ctx=_ctx("L2_throttle", self_ratio=0.65, trending_down=True),
            active_background_count=0,
        )
        assert [j.job_id for j in l2_popped] == [q_p2_job.job_id]
        assert l2_popped[0].status == "running"
        assert l2_popped[0].started_at is not None  # execution timeout begins ONLY now
        assert l2_popped[0].dequeued_at is not None

        # When back to L0 with headroom, remaining P3 then P4 dequeue in order
        l0_popped = select_and_dequeue_ready_dispatches(
            pressure_ctx=_ctx("L0_normal", self_ratio=0.30),
            active_background_count=1,
        )
        assert [j.job_id for j in l0_popped] == [q_p3_job.job_id, q_p4_env_job.job_id]

        store.close()
        reset_default_session_store_cache()


class TestScheduleP4DedupAndWhitelist:
    def test_schedule_dedup_and_self_protect_whitelist(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        frago_dir = tmp_path / "frago_sched"
        frago_dir.mkdir(parents=True)
        monkeypatch.setenv("FRAGO_HOME", str(frago_dir))
        monkeypatch.setenv("FRAGO_SESSION_DB_PATH", str(frago_dir / "workbench" / "session-ontology.db"))
        reset_default_session_store_cache()

        store = SessionOntologyStore(frago_dir / "workbench" / "session-ontology.db")
        # Push host into L1_warning -> P4 schedules queue and deduplicate
        store.upsert_host_resource_pressure_state(
            machine_id="local",
            pressure_state="L1_warning",
            self_memory_bytes=int(8.5 * (1024**3)),
            total_memory_bytes=int(16.0 * (1024**3)),
            self_memory_ratio=0.53,
            l0_concurrency_limit=4,
        )

        # Self-protect lightweight recipe is whitelisted
        assert is_system_self_protect_schedule({"kind": "recipe", "recipe": "macos_storage_memory_console"}) is True
        assert is_system_self_protect_schedule({"kind": "employee", "employee_id": "frago-pm"}) is False

        svc = SchedulerService()
        svc._schedules_path = frago_dir / "schedules.json"
        sch = svc.add_schedule(
            name="hourly-employee",
            kind="employee",
            employee_id="frago-pm",
            prompt="daily check",
            interval_seconds=3600,
        )

        executed_ids: list[str] = []

        async def _fake_native(schedule: dict[str, Any], *, triggered_at: str | None = None) -> None:
            _ = triggered_at
            executed_ids.append(schedule["id"])

        monkeypatch.setattr(svc, "_execute_native", _fake_native)

        # Trigger twice under L1 -> both queued, deduplicated into 1 queue entry
        asyncio.run(svc._execute(sch))
        asyncio.run(svc._execute(sch))
        assert executed_ids == []
        q_items = store.list_resource_admission_queue(status="queued", item_kind="schedule")
        assert len(q_items) == 1
        assert q_items[0]["dedup_key"] == f"schedule:{sch['id']}"

        # Cannot dequeue P4 under L1
        assert (
            can_dequeue_schedule_item(
                pressure_ctx=_ctx("L1_warning", self_ratio=0.53),
                active_background_count=0,
            )
            is False
        )
        # Recover to L0 -> drains and executes
        store.upsert_host_resource_pressure_state(
            machine_id="local",
            pressure_state="L0_normal",
            self_memory_bytes=int(4.0 * (1024**3)),
            total_memory_bytes=int(16.0 * (1024**3)),
            self_memory_ratio=0.25,
            l0_concurrency_limit=4,
        )

        async def _drain_and_wait() -> list[str]:
            launched = await svc.drain_queued_schedules()
            if svc._running_tasks:
                await asyncio.gather(*list(svc._running_tasks))
            return launched

        launched = asyncio.run(_drain_and_wait())
        assert launched == [sch["id"]]
        assert executed_ids == [sch["id"]]
        assert store.list_resource_admission_queue(status="queued", item_kind="schedule") == []

        store.close()
        reset_default_session_store_cache()


class TestPressureDrivenIdleReclaim:
    def test_pressure_tightens_cooling_thresholds_without_killing_busy_sessions(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        coord = AgentHarnessLifecycleCoordinator(scan_interval_s=60.0)
        monkeypatch.setattr(coord, "_current_pressure_state", lambda: "L2_throttle")
        assert coord._effective_scan_interval() == 5.0

        # Busy session MUST be protected even under L3_critical
        monkeypatch.setattr(coord, "_current_pressure_state", lambda: "L3_critical")
        busy_harness = TmuxHarnessMeta(
            name="frago-agent-busy1",
            session_id="busy-sess-1",
            kernel="claude",
            created_epoch_secs=time.time() - 7200,
            attached_clients=0,
            pane_command="claude",
            pane_pid=999999,
            pane_text="Thinking...",
            is_borrowed=False,
        )
        monkeypatch.setattr(coord, "_has_active_child_processes", lambda _h: True)
        verdict = coord.evaluate_guards(busy_harness)
        assert verdict.is_protected is True

        # Directly invoking reclaim_harness with is_busy=True raises ActionContractError
        with pytest.raises(ActionContractError):
            coord.reclaim_harness(busy_harness, is_protected=False, is_busy=True, lifecycle_state="evictable")

        # Idle non-protected session at 40s age is reclaimed under L2 (threshold=30s)
        idle_harness = TmuxHarnessMeta(
            name="frago-agent-idle1",
            session_id="idle-sess-1",
            kernel="claude",
            created_epoch_secs=time.time() - 400,
            attached_clients=0,
            pane_command="zsh",
            pane_pid=None,
            pane_text="",
            is_borrowed=False,
        )
        monkeypatch.setattr(coord, "_current_pressure_state", lambda: "L2_throttle")
        monkeypatch.setattr(coord, "discover_harnesses", lambda: [idle_harness])
        monkeypatch.setattr(coord, "evaluate_guards", lambda _h: SimpleNamespace(is_protected=False, guard_name="", reason=""))
        monkeypatch.setattr(coord, "compute_harness_idle_age", lambda _h, **_kw: 40.0)
        reclaimed_calls: list[str] = []
        monkeypatch.setattr(
            coord,
            "reclaim_harness",
            lambda h, **_kw: (reclaimed_calls.append(h.name) or {"ok": True, "via": "tmux_named_kill", "harness": h.name}),
        )
        cfg = SimpleNamespace(
            idle_timeout_secs=1800,
            worker_idle_timeout_secs=300,
            observed_cooling_grace_secs=120,
            wedged_forensic_ttl_secs=0,
        )
        coord._scan_and_reclaim_sync(cfg)
        assert reclaimed_calls == ["frago-agent-idle1"]


class TestManagedCftSleepAndActivityProtocol:
    def test_cft_sleep_3min_rule_and_daily_chrome_exclusion(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        cft_root = tmp_path / ".frago" / "profiles" / "cft"
        cft_profile = cft_root / "extension"
        cft_profile.mkdir(parents=True)
        daily_chrome = "/Users/owner/Library/Application Support/Google/Chrome"

        assert is_managed_cft_profile_dir(cft_profile, cft_root_dir=cft_root) is True
        assert is_managed_cft_profile_dir(daily_chrome, cft_root_dir=cft_root) is False

        # Attempting to sleep user daily browser MUST raise ActionContractError
        with pytest.raises(ActionContractError):
            sleep_idle_managed_cft(
                profile_dir=daily_chrome,
                is_managed_cft=False,
                pressure_state="L3_critical",
                idle_secs=999.0,
                active_call_count=0,
            )

        # Under L2 with idle < 180s -> does not sleep
        monkeypatch.setattr(
            "frago.resource_boundary.browser_sleep.probe_managed_cft_activity",
            lambda **_kw: ManagedBrowserProbe(
                profile_dir=str(cft_profile),
                is_managed_cft=True,
                running=True,
                browser_pid=os.getpid(),
                active_call_count=0,
                idle_secs=120.0,
                memory_bytes=2 * (1024**3),
                reason="running",
            ),
        )
        r_early = maybe_sleep_idle_managed_cft(pressure_state="L2_throttle", profile_dir=cft_profile)
        assert r_early["slept"] is False
        assert r_early["reason"] == "idle_below_l2_threshold"

        # Under L2 with active calls -> does not sleep
        monkeypatch.setattr(
            "frago.resource_boundary.browser_sleep.probe_managed_cft_activity",
            lambda **_kw: ManagedBrowserProbe(
                profile_dir=str(cft_profile),
                is_managed_cft=True,
                running=True,
                browser_pid=os.getpid(),
                active_call_count=1,
                idle_secs=300.0,
                memory_bytes=2 * (1024**3),
                reason="running",
            ),
        )
        r_busy = maybe_sleep_idle_managed_cft(pressure_state="L2_throttle", profile_dir=cft_profile)
        assert r_busy["slept"] is False
        assert r_busy["reason"] == "active_calls_in_flight"

        # Under L2 with idle >= 180s and 0 calls -> sleeps cleanly & unlinks SingletonLock
        lock_file = cft_profile / "SingletonLock"
        lock_file.write_text("dummy", encoding="utf-8")
        monkeypatch.setattr(
            "frago.resource_boundary.browser_sleep.probe_managed_cft_activity",
            lambda **_kw: ManagedBrowserProbe(
                profile_dir=str(cft_profile),
                is_managed_cft=True,
                running=True,
                browser_pid=os.getpid(),
                active_call_count=0,
                idle_secs=210.0,
                memory_bytes=2 * (1024**3),
                reason="running",
            ),
        )
        killed_pids: list[int] = []
        r_sleep = maybe_sleep_idle_managed_cft(
            pressure_state="L2_throttle",
            profile_dir=cft_profile,
            kill_fn=lambda pid, _t: (killed_pids.append(pid) or True, False),
        )
        assert r_sleep["slept"] is True
        assert killed_pids == [os.getpid()]
        assert not lock_file.exists()

    def test_extension_daemon_system_activity_rpc(self) -> None:
        async def _run() -> dict[str, Any]:
            daemon = Daemon()
            # Simulate a client writer collecting encoded frames
            buf = bytearray()

            class _FakeWriter:
                def write(self, data: bytes) -> None:
                    buf.extend(data)

                async def drain(self) -> None:
                    return None

            w = _FakeWriter()
            await daemon._route_from_client(
                {"jsonrpc": "2.0", "id": "c-1", "method": "system.activity", "params": {}},
                w,  # type: ignore[arg-type]
            )
            reader = asyncio.StreamReader()
            reader.feed_data(bytes(buf))
            reader.feed_eof()
            frame = await read_frame_async(reader)
            assert frame is not None
            return frame

        resp = asyncio.run(_run())
        assert resp["id"] == "c-1"
        assert resp["result"]["in_flight"] == 0
        assert resp["result"]["idle_secs"] >= 0.0
        assert resp["result"]["extension_connected"] is False
