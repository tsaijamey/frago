"""Unit tests for #13 (CALLBACK-ORPHAN-1):
- Six-state CallbackWaitDisposition & monotonic first_eligible_at
- Dual-metric separation (legitimate_wait_s vs true_dispatch_latency_s)
- Type A (pending/running >= 300s) salvage-first & permanent orphan reap
- Type B (delivering/queued + caller_unreachable >= 1800s & >= 2 scans) orphan reap & dormant tab exemption
- Startup + 60s periodic ledger reconciliation & Wave B1 permanent exclusion
- WebUI visibility without silent 30-min hiding
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from frago.ontology import (
    CALLBACK_ORPHAN_DELIVERING_UNREACHABLE_GRACE_S,
    CALLBACK_ORPHAN_RUNNING_GRACE_S,
    ActionContractError,
    compute_callback_delivery_metrics,
)
from frago.server.routes import workbench as wb_route
from frago.server.services import (
    callback_inbox_dispatcher,
    coreagent_runner,
    session_children,
    session_observer,
    tmux_sessions_service,
    workbench_groups,
    workbench_queue,
    workbench_titles,
)
from frago.server.services.workbench_queue_patrol_service import (
    DEFAULT_CALLBACK_FULL_RECONCILE_INTERVAL_S,
    WorkbenchQueuePatrolService,
)
from frago.session import async_dispatch, record_reader, session_origin
from frago.session.record_reader import SessionCard
from frago.session.session_origin import OriginIndex
from frago.session.unified_record import UnifiedRecord

CALLER_SID = "00a02979-7eb4-5c70-94ae-867c8281e3f6"
TARGET_SID = "11b13080-8fc5-5d81-95bf-978d9392f4a7"


def _make_record(
    index: int,
    kind: str,
    payload: dict[str, Any],
    *,
    sid: str = CALLER_SID,
    group_id: str = "turn-01",
) -> UnifiedRecord:
    return UnifiedRecord(
        id=f"rec-{index}",
        session_id=sid,
        seq=index,
        ts=1_700_000_000 + index,
        kind=kind,  # type: ignore[arg-type]
        agent_path=[],
        group_id=group_id,
        payload=payload,
    )


def _card_turn(sid: str = CALLER_SID) -> list[UnifiedRecord]:
    return [
        _make_record(1, "user.say", {"text": "choose"}, sid=sid),
        _make_record(
            2,
            "agent.say",
            {
                "text": (
                    "请确认：\n```answer-needed-by-human\n"
                    '{"type":"single-choice","question":"A or B?","options":['
                    '{"key":"A","label":"Opt A","effect":"Run A"},'
                    '{"key":"B","label":"Opt B","effect":"Run B"}]}\n```'
                )
            },
            sid=sid,
        ),
    ]


def _ready_turn(sid: str = CALLER_SID) -> list[UnifiedRecord]:
    return [
        _make_record(1, "user.say", {"text": "hello"}, sid=sid),
        _make_record(2, "agent.say", {"text": "done"}, sid=sid),
    ]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workbench_queue.reset_runtime_state()
    monkeypatch.setattr(workbench_queue, "_sender_override", None)
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    sessions_root = tmp_path / "sessions"
    monkeypatch.setenv("FRAGO_SESSION_DIR", str(sessions_root))
    monkeypatch.setattr(
        session_observer,
        "session_dir",
        lambda sid, family: sessions_root / family / sid,
    )
    monkeypatch.setattr(async_dispatch, "frago_home", lambda: tmp_path)
    monkeypatch.setattr(record_reader, "detect_family", lambda _sid: "claude-code")
    monkeypatch.setattr(record_reader, "locate_session_file", lambda _sid: None)
    monkeypatch.setattr(record_reader, "read_records", lambda *_a, **_k: [])
    monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)
    monkeypatch.setattr(coreagent_runner, "running", lambda _sid: False)
    monkeypatch.setattr(tmux_sessions_service, "open_session_names", lambda: set())
    WorkbenchQueuePatrolService.reset_instance()
    yield tmp_path
    workbench_queue.reset_runtime_state()


class TestCallbackWaitDispositionAndOrphanReap:
    def test_ut01_wait_disposition_long_wait_protection_monotonic_eligible_and_dual_metrics(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UT-01: 六态处置、45 分钟长阻塞不回收、单调 first_eligible_at、hook_piggyback 豁免与双指标剥离。"""
        t0 = datetime(2026, 11, 28, 10, 0, 0, tzinfo=UTC).timestamp()
        transcript = tmp_path / f"{CALLER_SID}.jsonl"
        transcript.write_text('{"type":"user"}\n', encoding="utf-8")
        monkeypatch.setattr(record_reader, "locate_session_file", lambda sid: transcript if sid == CALLER_SID else None)

        # 1) 挂着待拍板交互卡 (blocked_by_card)
        monkeypatch.setattr(record_reader, "read_records", lambda *_a, **_k: _card_turn())
        job = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut01-card",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name=TARGET_SID,
            employee_id=None,
            agent="claude",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="work",
            status="delivering",
            delivery_state="queued",
            worker_finished_at=_iso(t0),
            created_at=_iso(t0 - 10),
        )
        async_dispatch.save_dispatch_job(job)
        async_dispatch.register_active_callback_caller(CALLER_SID)

        # 经过 45 分钟 (2700s > 1800s) 多轮 60s 对账，绝对不能回收且 first_eligible_at 保持 None
        for step in range(1, 6):
            summary = async_dispatch.reconcile_callback_ledger_and_orphans(
                trigger="periodic_reconcile",
                now_ts=t0 + step * 540,
            )
            assert summary["reaped_type_b"] == []
            cur = async_dispatch.load_dispatch_job(job.job_id)
            assert cur is not None
            assert cur.status == "delivering"
            assert cur.delivery_state == "queued"
            assert cur.wait_disposition == "blocked_by_card"
            assert cur.first_eligible_at is None

        # 2) 人类阻塞队列 (human_queue_pending)
        monkeypatch.setattr(record_reader, "read_records", lambda *_a, **_k: _ready_turn())
        monkeypatch.setattr(workbench_queue, "list_queue", lambda _sid: [{"id": "q1", "text": "next"}])
        async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=t0 + 2800,
        )
        cur = async_dispatch.load_dispatch_job(job.job_id)
        assert cur is not None
        assert cur.wait_disposition == "human_queue_pending"
        assert cur.first_eligible_at is None

        # 3) 会话正忙 (session_busy) & 未停顿 (not_stopped)
        monkeypatch.setattr(workbench_queue, "list_queue", lambda _sid: [])
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: True)
        async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=t0 + 2860,
        )
        assert async_dispatch.load_dispatch_job(job.job_id).wait_disposition == "session_busy"  # type: ignore[union-attr]

        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)
        monkeypatch.setattr(workbench_queue, "detect_stop_turn_id", lambda _recs: None)
        async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=t0 + 2920,
        )
        assert async_dispatch.load_dispatch_job(job.job_id).wait_disposition == "not_stopped"  # type: ignore[union-attr]

        # 4) 首次进入 eligible -> 写入单调 first_eligible_at
        monkeypatch.setattr(workbench_queue, "detect_stop_turn_id", lambda _recs: "turn-01")
        t_eligible = t0 + 3000
        async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=t_eligible,
        )
        eligible_job = async_dispatch.load_dispatch_job(job.job_id)
        assert eligible_job is not None
        assert eligible_job.wait_disposition == "eligible"
        assert eligible_job.first_eligible_at == _iso(t_eligible)

        # 后续短暂重入 session_busy，first_eligible_at 绝不被擦除或覆盖
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: True)
        async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=t_eligible + 120,
        )
        busy_again = async_dispatch.load_dispatch_job(job.job_id)
        assert busy_again is not None
        assert busy_again.wait_disposition == "session_busy"
        assert busy_again.first_eligible_at == _iso(t_eligible)

        # 5) 最终投递收敛 delivered：wait_disposition 清空为 None（保留 prior_wait_disposition），first_eligible_at 保留
        async_dispatch.record_callback_delivery_outcome(
            job.job_id,
            from_state="queued",
            to_state="delivering",
            prior_delivery_state="queued",
        )
        async_dispatch.record_callback_delivery_outcome(
            job.job_id,
            from_state="delivering",
            to_state="delivered",
            prior_delivery_state="delivering",
        )
        async_dispatch.finalize_dispatch_job(
            job.job_id,
            exit_code=0,
            delivery_state="delivered",
            job_status="completed",
            prior_delivery_state="delivered",
        )
        delivered_job = async_dispatch.load_dispatch_job(job.job_id)
        assert delivered_job is not None
        assert delivered_job.wait_disposition is None
        assert delivered_job.prior_wait_disposition == "session_busy"
        assert delivered_job.first_eligible_at == _iso(t_eligible)

        metrics = compute_callback_delivery_metrics(
            worker_finished_at=_iso(t0),
            first_eligible_at=_iso(t_eligible),
            delivered_at=_iso(t_eligible + 15),
            delivery_channel="idle_batch",
        )
        assert metrics["legitimate_wait_s"] == 3000.0
        assert metrics["true_dispatch_latency_s"] == 15.0
        assert metrics["end_to_end_s"] == 3015.0

        # 6) hook_piggyback 提前消费且从未进入 eligible -> first_eligible_at 保持 None
        piggy = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut01-piggy",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name=TARGET_SID,
            employee_id=None,
            agent="claude",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="work",
            status="delivering",
            delivery_state="queued",
            worker_finished_at=_iso(t0),
            wait_disposition="blocked_by_card",
        )
        async_dispatch.save_dispatch_job(piggy)
        claimed = async_dispatch.claim_ready_callbacks_for_session(
            CALLER_SID,
            delivery_channel="hook_piggyback",
            blocked_by_card=True,
        )
        assert [c.job_id for c in claimed] == ["disp-ut01-piggy"]
        async_dispatch.finalize_claimed_callbacks(CALLER_SID, claimed, success=True)
        piggy_done = async_dispatch.load_dispatch_job("disp-ut01-piggy")
        assert piggy_done is not None
        assert piggy_done.delivery_state == "delivered"
        assert piggy_done.delivery_channel == "hook_piggyback"
        assert piggy_done.first_eligible_at is None
        assert piggy_done.wait_disposition is None
        assert piggy_done.prior_wait_disposition == "blocked_by_card"

        piggy_metrics = compute_callback_delivery_metrics(
            worker_finished_at=piggy_done.worker_finished_at,
            first_eligible_at=piggy_done.first_eligible_at,
            delivered_at=piggy_done.delivered_at,
            delivery_channel=piggy_done.delivery_channel,
            wait_disposition=piggy_done.wait_disposition,
            prior_wait_disposition=piggy_done.prior_wait_disposition,
        )
        assert piggy_metrics["true_dispatch_latency_s"] == 0.0
        assert piggy_metrics["delivery_channel"] == "hook_piggyback"

    def test_ut02_concurrent_delivery_wins_under_flock_reread(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UT-02: 持锁前磁盘已推进至 completed/delivered，flock 内二次读盘拒绝覆写且不破坏已送达记录。"""
        t0 = datetime(2026, 11, 28, 10, 0, 0, tzinfo=UTC).timestamp()
        job = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut02-race",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name=TARGET_SID,
            employee_id=None,
            agent="claude",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="work",
            status="delivering",
            delivery_state="queued",
            wait_disposition="caller_unreachable",
            unreachable_since=_iso(t0),
            unreachable_scan_count=2,
            created_at=_iso(t0 - 2000),
        )
        async_dispatch.save_dispatch_job(job)

        # 模拟在锁外探针阶段，另一线程抢先把磁盘单据推进为 completed / delivered
        def racing_probe(_sid: str, **_kw: Any) -> tuple[str, bool, bool]:
            async_dispatch.record_callback_delivery_outcome(
                job.job_id,
                from_state="queued",
                to_state="delivering",
                prior_delivery_state="queued",
            )
            async_dispatch.record_callback_delivery_outcome(
                job.job_id,
                from_state="delivering",
                to_state="delivered",
                prior_delivery_state="delivering",
            )
            async_dispatch.finalize_dispatch_job(
                job.job_id,
                exit_code=0,
                delivery_state="delivered",
                job_status="completed",
                prior_delivery_state="delivered",
            )
            return ("caller_unreachable", False, True)

        monkeypatch.setattr(async_dispatch, "compute_caller_wait_disposition", racing_probe)
        summary = async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=t0 + CALLBACK_ORPHAN_DELIVERING_UNREACHABLE_GRACE_S + 100,
        )
        assert summary["reaped_type_b"] == []
        final = async_dispatch.load_dispatch_job(job.job_id)
        assert final is not None
        assert final.status == "completed"
        assert final.delivery_state == "delivered"
        assert final.reaped_at is None

        # 直接强行调用契约动作同样在 locked_file 内拒绝覆写已送达记录
        with pytest.raises(ActionContractError):
            async_dispatch.reap_orphan_dispatch_job(
                job.job_id,
                reap_reason="orphan_caller_unreachable",
                reap_trigger="periodic_reconcile",
                prior_job_status="delivering",
                prior_delivery_state="queued",
                prior_wait_disposition="caller_unreachable",
                caller_alive=False,
                caller_permanently_gone=True,
                elapsed_unreachable_s=2000.0,
                consecutive_unreachable_scans=2,
                grace_s=CALLBACK_ORPHAN_DELIVERING_UNREACHABLE_GRACE_S,
            )
        assert async_dispatch.load_dispatch_job(job.job_id).delivery_state == "delivered"  # type: ignore[union-attr]

    def test_ut03_type_a_orphan_reap_and_salvage_first_guard(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UT-03: Type A (pending/running >= 300s) 死孤儿永久回收 + 9 审计字段 + 打捞优先 + 活进程豁免。"""
        t0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC).timestamp()
        old_iso = _iso(t0 - 400)

        # 1) 死 watcher + 死 target + 无输出 -> 回收
        dead_job = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut03-dead",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id="worker-dead-1",
            target_name="worker-dead-1",
            employee_id=None,
            agent="coreagent",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="work",
            status="running",
            delivery_state="queued",
            watcher_pid=999_999_991,
            created_at=old_iso,
        )
        p_dead = async_dispatch.save_dispatch_job(dead_job)
        # 回写旧 updated_at（save_dispatch_job 会刷新为当前时刻）
        raw = json.loads(p_dead.read_text(encoding="utf-8"))
        raw["updated_at"] = old_iso
        p_dead.write_text(json.dumps(raw), encoding="utf-8")

        # 2) 死 watcher 但目标会话转录已完成且有实质输出 -> 打捞转正
        salvage_target = "worker-salvage-2"
        salvage_job = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut03-salvage",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=salvage_target,
            target_name=salvage_target,
            employee_id=None,
            agent="coreagent",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="work",
            status="running",
            delivery_state="queued",
            watcher_pid=999_999_992,
            created_at=old_iso,
        )
        p_salv = async_dispatch.save_dispatch_job(salvage_job)
        raw_s = json.loads(p_salv.read_text(encoding="utf-8"))
        raw_s["updated_at"] = old_iso
        p_salv.write_text(json.dumps(raw_s), encoding="utf-8")

        # 3) watcher_pid 仍存活（当前进程）-> 严禁回收
        alive_job = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut03-alive",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id="worker-alive-3",
            target_name="worker-alive-3",
            employee_id=None,
            agent="coreagent",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="work",
            status="running",
            delivery_state="queued",
            watcher_pid=os.getpid(),
            created_at=old_iso,
        )
        p_alive = async_dispatch.save_dispatch_job(alive_job)
        raw_a = json.loads(p_alive.read_text(encoding="utf-8"))
        raw_a["updated_at"] = old_iso
        p_alive.write_text(json.dumps(raw_a), encoding="utf-8")

        salvage_file = tmp_path / "salvage.jsonl"
        salvage_file.write_text('{"type":"assistant"}\n', encoding="utf-8")
        monkeypatch.setattr(
            record_reader,
            "locate_session_file",
            lambda sid: salvage_file if sid == salvage_target else None,
        )
        from frago.session import transcript_completion

        class _DoneVerdict:
            done = True

        monkeypatch.setattr(
            transcript_completion,
            "evaluate_file",
            lambda path: _DoneVerdict() if path == salvage_file else None,
        )
        monkeypatch.setattr(
            async_dispatch,
            "_extract_latest_assistant_output",
            lambda sid: "Final salvaged worker answer" if sid == salvage_target else None,
        )

        summary = async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=t0,
        )
        assert summary["reaped_type_a"] == ["disp-ut03-dead"]
        assert summary["salvaged"] == ["disp-ut03-salvage"]

        reaped = async_dispatch.load_dispatch_job("disp-ut03-dead")
        assert reaped is not None
        assert reaped.status == "failed"
        assert reaped.delivery_state == "failed"
        assert reaped.failure_kind == "permanent"
        assert reaped.delivery_failure_kind == "permanent"
        assert reaped.reaped_at is not None
        assert reaped.reap_reason == "orphan_watcher_dead"
        assert reaped.reap_trigger == "periodic_reconcile"
        assert reaped.prior_job_status == "running"
        assert reaped.prior_delivery_state == "queued"
        assert reaped.prior_wait_disposition is None
        assert reaped.elapsed_since_update_s is not None and reaped.elapsed_since_update_s >= 300.0
        assert reaped.grace_s == CALLBACK_ORPHAN_RUNNING_GRACE_S

        salvaged = async_dispatch.load_dispatch_job("disp-ut03-salvage")
        assert salvaged is not None
        assert salvaged.status == "delivering"
        assert salvaged.delivery_state == "queued"
        assert salvaged.output == "Final salvaged worker answer"
        assert salvaged.worker_finished_at is not None
        assert salvaged.execution_completed_at is not None
        assert CALLER_SID in async_dispatch.list_active_callback_callers()

        still_alive = async_dispatch.load_dispatch_job("disp-ut03-alive")
        assert still_alive is not None
        assert still_alive.status == "running"
        assert still_alive.reaped_at is None

    def test_ut04_type_b_orphan_reap_and_dormant_closed_tab_exemption(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UT-04: 普通关闭网页标签页（会话磁盘完好）绝不回收；永久销毁会话须 >=1800s 且 >=2 次扫描才回收。"""
        t0 = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC).timestamp()
        dormant_caller = "22c24191-9ad6-5e92-a6c0-a89e04a305b8"
        gone_caller = "33d35202-0be7-5f03-b7d1-b9af15b416c9"

        dormant_file = tmp_path / f"{dormant_caller}.jsonl"
        dormant_file.write_text('{"type":"user"}\n', encoding="utf-8")
        monkeypatch.setattr(
            record_reader,
            "locate_session_file",
            lambda sid: dormant_file if sid == dormant_caller else None,
        )

        job_dormant = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut04-dormant",
            kind="worker",
            mode="new",
            caller_session_id=dormant_caller,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name=TARGET_SID,
            employee_id=None,
            agent="claude",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="work",
            status="delivering",
            delivery_state="queued",
            worker_finished_at=_iso(t0),
            created_at=_iso(t0 - 10),
        )
        job_gone = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut04-gone",
            kind="worker",
            mode="new",
            caller_session_id=gone_caller,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name=TARGET_SID,
            employee_id=None,
            agent="claude",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="work",
            status="delivering",
            delivery_state="queued",
            worker_finished_at=_iso(t0),
            created_at=_iso(t0 - 10),
        )
        async_dispatch.save_dispatch_job(job_dormant)
        async_dispatch.save_dispatch_job(job_gone)
        async_dispatch.register_active_callback_caller(dormant_caller)
        async_dispatch.register_active_callback_caller(gone_caller)

        # 第一次扫描：gone_caller 进入 caller_unreachable（scan=1），未满 1800s & 2 次不回收
        s1 = async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=t0,
        )
        assert s1["reaped_type_b"] == []
        d1 = async_dispatch.load_dispatch_job("disp-ut04-dormant")
        g1 = async_dispatch.load_dispatch_job("disp-ut04-gone")
        assert d1 is not None and d1.wait_disposition == "eligible"
        assert g1 is not None
        assert g1.wait_disposition == "caller_unreachable"
        assert g1.unreachable_since == _iso(t0)
        assert g1.unreachable_scan_count == 1

        # 推进 7200s 后第二次扫描：
        # - dormant_caller 哪怕等 2 小时仍完好可恢复，绝不被判 caller_unreachable 也绝不回收
        # - gone_caller 满足 >=1800s 且 scan>=2，触发 Type B 受控回收并移出活跃索引
        s2 = async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=t0 + 7200,
        )
        assert s2["reaped_type_b"] == ["disp-ut04-gone"]
        d2 = async_dispatch.load_dispatch_job("disp-ut04-dormant")
        g2 = async_dispatch.load_dispatch_job("disp-ut04-gone")
        assert d2 is not None and d2.status == "delivering" and d2.reaped_at is None
        assert g2 is not None
        assert g2.status == "failed"
        assert g2.delivery_state == "failed"
        assert g2.failure_kind == "permanent"
        assert g2.delivery_failure_kind == "permanent"
        assert g2.reap_reason == "orphan_caller_unreachable"
        assert g2.prior_wait_disposition == "caller_unreachable"
        assert g2.wait_disposition is None
        assert g2.grace_s == CALLBACK_ORPHAN_DELIVERING_UNREACHABLE_GRACE_S

        active = async_dispatch.list_active_callback_callers()
        assert dormant_caller in active
        assert gone_caller not in active

    def test_ut05_startup_and_periodic_reconcile_self_heals_and_blocks_wave_b1_resurrection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UT-05: 启动+60s巡检自愈索引、恢复卡死 delivering、永久回收单绝不被 Wave B1 拉起。"""
        t0 = datetime(2026, 11, 28, 14, 0, 0, tzinfo=UTC).timestamp()
        transcript = tmp_path / f"{CALLER_SID}.jsonl"
        transcript.write_text('{"type":"user"}\n', encoding="utf-8")
        monkeypatch.setattr(record_reader, "locate_session_file", lambda sid: transcript if sid == CALLER_SID else None)
        monkeypatch.setattr(record_reader, "read_records", lambda *_a, **_k: _ready_turn())

        # 1) 卡死在 delivering 超过 60s 的单据，且 .active-callback-callers.json 缺失
        stuck_job = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut05-stuck",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name=TARGET_SID,
            employee_id=None,
            agent="claude",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="work",
            status="delivering",
            delivery_state="delivering",
            worker_finished_at=_iso(t0 - 120),
            created_at=_iso(t0 - 150),
        )
        p_stuck = async_dispatch.save_dispatch_job(stuck_job)
        raw_stuck = json.loads(p_stuck.read_text(encoding="utf-8"))
        raw_stuck["updated_at"] = _iso(t0 - 90)
        p_stuck.write_text(json.dumps(raw_stuck), encoding="utf-8")

        # 2) 超期 300s 死孤儿（delivery_error 故意写成看似瞬态的文字，验证 permanent 阻止 Wave B1 复活）
        dead_job = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut05-dead",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id="dead-target-05",
            target_name="dead-target-05",
            employee_id=None,
            agent="coreagent",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="work",
            status="pending",
            delivery_state="queued",
            watcher_pid=999_999_995,
            delivery_error="connection refused",
            created_at=_iso(t0 - 400),
        )
        p_dead = async_dispatch.save_dispatch_job(dead_job)
        raw_dead = json.loads(p_dead.read_text(encoding="utf-8"))
        raw_dead["updated_at"] = _iso(t0 - 400)
        p_dead.write_text(json.dumps(raw_dead), encoding="utf-8")

        # 写一个含幽灵 caller 的损坏索引，验证对账自愈补漏并修剪幽灵
        async_dispatch._write_active_callback_callers_raw({"ghost-empty-caller"}, seeded=True)

        summary = async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="startup_reconcile",
            now_ts=t0,
        )
        assert "disp-ut05-stuck" in summary["recovered_stale_delivering"]
        assert "disp-ut05-dead" in summary["reaped_type_a"]
        assert summary["active_callers_healed"] >= 1
        assert summary["active_callers_pruned"] >= 1

        active = async_dispatch.list_active_callback_callers()
        assert CALLER_SID in active
        assert "ghost-empty-caller" not in active

        stuck_after = async_dispatch.load_dispatch_job("disp-ut05-stuck")
        assert stuck_after is not None
        assert stuck_after.delivery_state == "queued"
        assert stuck_after.wait_disposition == "eligible"

        # 关键防线：Wave B1 巡检绝不能把已被永久回收的孤儿单从 failed 拉回 queued
        b1_summary = async_dispatch.reconcile_recoverable_callback_deliveries(now_ts=t0 + 10)
        assert "disp-ut05-dead" not in b1_summary["requeued_from_failed"]
        dead_after_b1 = async_dispatch.load_dispatch_job("disp-ut05-dead")
        assert dead_after_b1 is not None
        assert dead_after_b1.status == "failed"
        assert dead_after_b1.delivery_state == "failed"
        assert dead_after_b1.failure_kind == "permanent"

        # 验证 WorkbenchQueuePatrolService 默认 60s 周期配置并可调 reconcile_callback_ledger_and_orphans
        patrol = WorkbenchQueuePatrolService()
        assert patrol.full_reconcile_interval_seconds == DEFAULT_CALLBACK_FULL_RECONCILE_INTERVAL_S == 60.0

        called_triggers: list[str] = []
        monkeypatch.setattr(
            async_dispatch,
            "reconcile_callback_ledger_and_orphans",
            lambda *, trigger="periodic_reconcile", **_k: called_triggers.append(trigger) or {},
        )
        monkeypatch.setattr(async_dispatch, "reconcile_recoverable_callback_deliveries", lambda **_k: {})
        monkeypatch.setattr(workbench_queue, "patrol_active_queues", lambda **_k: None)
        monkeypatch.setattr(callback_inbox_dispatcher, "patrol_callback_inboxes", lambda **_k: None)

        async def _run_one_tick() -> None:
            patrol_fast = WorkbenchQueuePatrolService(interval_seconds=0.05)
            await patrol_fast.start()
            await asyncio.sleep(0.12)
            await patrol_fast.stop()

        asyncio.run(_run_one_tick())
        assert "periodic_reconcile" in called_triggers

    def test_ut06_webui_visibility_after_30min_without_silent_hiding(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UT-06: 移除 30 分钟静默隐藏后，合理长等 delivering 单在工作台列表、CallbackInbox 摘要与子会话面板均真实可见；已回收单不再误报。"""
        now_dt = datetime(2026, 11, 28, 16, 0, 0, tzinfo=UTC)
        old_iso = (now_dt - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        now_ms = int(now_dt.timestamp() * 1000)
        old_ms = int((now_dt - timedelta(hours=2)).timestamp() * 1000)

        # 1) 等待 2 小时 (> 30min) 的合法 blocked_by_card delivering 单
        long_wait_job = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut06-longwait",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name=TARGET_SID,
            employee_id=None,
            agent="claude",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="wait for decision card",
            status="delivering",
            delivery_state="queued",
            wait_disposition="blocked_by_card",
            worker_finished_at=old_iso,
            created_at=old_iso,
        )
        p_wait = async_dispatch.save_dispatch_job(long_wait_job)
        raw_w = json.loads(p_wait.read_text(encoding="utf-8"))
        raw_w["updated_at"] = old_iso
        p_wait.write_text(json.dumps(raw_w), encoding="utf-8")

        # 2) 已被回收的死单（不应再报 callback_queued）
        reaped_caller = "44e46313-1cf8-5014-c8e2-cab026c527d0"
        reaped_job = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut06-reaped",
            kind="worker",
            mode="new",
            caller_session_id=reaped_caller,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id="dead-child-ut06",
            target_name="dead-child-ut06",
            employee_id=None,
            agent="claude",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="dead job",
            status="failed",
            delivery_state="failed",
            failure_kind="permanent",
            delivery_failure_kind="permanent",
            reaped_at=old_iso,
            reap_reason="orphan_watcher_dead",
            created_at=old_iso,
        )
        async_dispatch.save_dispatch_job(reaped_job)

        running_callers, callback_callers = wb_route._dispatch_states_by_caller(
            active_target_ids=set(),
            caller_last_reply_ms={CALLER_SID: old_ms - 10_000},
            now_ms=now_ms,
        )
        assert running_callers == set()
        assert CALLER_SID in callback_callers
        assert reaped_caller not in callback_callers

        monkeypatch.setattr(
            callback_inbox_dispatcher,
            "callback_inbox_blocked_reason",
            lambda sid, **_k: "blocked_by_card" if sid == CALLER_SID else None,
        )
        summaries = wb_route._callback_inbox_summaries_by_caller()
        assert CALLER_SID in summaries
        assert summaries[CALLER_SID]["count"] == 1
        assert summaries[CALLER_SID]["items"][0]["wait_disposition"] == "blocked_by_card"

        # 3) session_children.probe_session_children 同样保持 delivering 可见（不被 30 分钟静默隐藏）
        cards = [
            SessionCard(
                session_id=CALLER_SID,
                family="claude-code",
                title="Parent",
                directory=str(tmp_path),
                created_at=old_ms - 20_000,
                last_active_at=old_ms - 10_000,
                last_reply_at=old_ms - 10_000,
                status="done",
            ),
            SessionCard(
                session_id=TARGET_SID,
                family="claude-code",
                title="Child",
                directory=str(tmp_path),
                created_at=old_ms - 15_000,
                last_active_at=old_ms,
                last_reply_at=old_ms,
                status="done",
                origin="worker",
                parent_session_id=CALLER_SID,
            ),
        ]
        monkeypatch.setattr(record_reader, "list_sessions", lambda: cards)
        monkeypatch.setattr(workbench_titles, "load", lambda: {})
        monkeypatch.setattr(workbench_groups, "local_ops_session_ids", lambda: set())
        monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
        monkeypatch.setattr(coreagent_runner, "live_snapshot", lambda: [])
        monkeypatch.setattr(tmux_sessions_service, "find_for_session", lambda _sid: None)
        monkeypatch.setattr(session_children, "_tmux_panes", lambda: {})
        monkeypatch.setattr(session_children, "_snapshot_processes", lambda: ({}, {}))
        monkeypatch.setattr(
            session_origin,
            "load_origin_index",
            lambda: OriginIndex(parents={}, workers=frozenset()),
        )

        monkeypatch.setattr(session_children.time, "time", lambda: now_dt.timestamp())
        res = session_children.probe_session_children(CALLER_SID)
        assert res["summary"]["delivering_children"] == 1
        assert res["summary"]["has_running"] is True
        assert len(res["child_sessions"]) == 1
        assert res["child_sessions"][0]["status"] == "delivering"

    def test_ut07_delivering_in_flight_never_reaped_and_dispatcher_lazy_disposition(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UT-07: delivery_state=='delivering' 绝不直接回收；dispatcher 懒写 wait_disposition 与 first_eligible_at。"""
        t0 = datetime(2026, 11, 28, 18, 0, 0, tzinfo=UTC).timestamp()

        # 1) delivery_state == "delivering" 严禁直接回收
        in_flight = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut07-inflight",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name=TARGET_SID,
            employee_id=None,
            agent="claude",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="work",
            status="delivering",
            delivery_state="delivering",
            wait_disposition="caller_unreachable",
            unreachable_since=_iso(t0 - 3600),
            unreachable_scan_count=3,
            created_at=_iso(t0 - 3700),
        )
        async_dispatch.save_dispatch_job(in_flight)

        with pytest.raises(ActionContractError):
            async_dispatch.reap_orphan_dispatch_job(
                in_flight.job_id,
                reap_reason="orphan_caller_unreachable",
                reap_trigger="periodic_reconcile",
                prior_job_status="delivering",
                prior_delivery_state="delivering",
                prior_wait_disposition="caller_unreachable",
                caller_alive=False,
                caller_permanently_gone=True,
                elapsed_unreachable_s=3600.0,
                consecutive_unreachable_scans=3,
                grace_s=CALLBACK_ORPHAN_DELIVERING_UNREACHABLE_GRACE_S,
            )

        # 2) callback_inbox_dispatcher 懒写 wait_disposition 与 first_eligible_at
        queued_job = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut07-disp",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name=TARGET_SID,
            employee_id=None,
            agent="claude",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="work",
            status="delivering",
            delivery_state="queued",
            worker_finished_at=_iso(t0),
            created_at=_iso(t0 - 10),
        )
        async_dispatch.save_dispatch_job(queued_job)
        async_dispatch.register_active_callback_caller(CALLER_SID)

        transcript = tmp_path / f"{CALLER_SID}.jsonl"
        transcript.write_text('{"type":"user"}\n', encoding="utf-8")
        monkeypatch.setattr(record_reader, "locate_session_file", lambda sid: transcript if sid == CALLER_SID else None)

        res_blocked = callback_inbox_dispatcher.try_deliver_callback_inbox(
            CALLER_SID,
            records=_card_turn(),
            debounce_ms=0,
        )
        assert res_blocked["delivered"] is False
        assert res_blocked["reason"] == "blocked_by_card"
        after_blocked = async_dispatch.load_dispatch_job(queued_job.job_id)
        assert after_blocked is not None
        assert after_blocked.wait_disposition == "blocked_by_card"
        assert after_blocked.first_eligible_at is None

        # 放行进入 eligible 后在认领前拦截，验证 wait_disposition='eligible' 与 first_eligible_at 已打上
        monkeypatch.setattr(
            async_dispatch,
            "claim_ready_callbacks_for_session",
            lambda *_a, **_k: [],
        )
        res_unblocked = callback_inbox_dispatcher.try_deliver_callback_inbox(
            CALLER_SID,
            records=_ready_turn(),
            debounce_ms=0,
        )
        assert res_unblocked["delivered"] is False
        after_eligible = async_dispatch.load_dispatch_job(queued_job.job_id)
        assert after_eligible is not None
        assert after_eligible.wait_disposition == "eligible"
        assert after_eligible.first_eligible_at is not None

    def test_ut08_delivering_queued_dead_watcher_intact_agy_caller_dual_scenarios(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UT-08: delivering/queued + dead watcher_pid + 完好 agy caller 双场景（eligible 自愈投递 vs human_queue_pending 保活）。"""
        t0 = datetime(2026, 11, 30, 9, 0, 0, tzinfo=UTC).timestamp()
        agy_caller = "92d6e359-49c5-4b9b-9a5f-ac5b36fe1996"
        agy_transcript = tmp_path / f"{agy_caller}.jsonl"
        agy_transcript.write_text('{"type":"user"}\n', encoding="utf-8")

        monkeypatch.setattr(record_reader, "detect_family", lambda sid: "agy" if sid == agy_caller else "claude-code")
        monkeypatch.setattr(record_reader, "locate_session_file", lambda sid: agy_transcript if sid == agy_caller else None)
        monkeypatch.setattr(record_reader, "read_records", lambda *_a, **_k: _ready_turn(sid=agy_caller))

        sent_prompts: list[tuple[str, str]] = []
        monkeypatch.setattr(
            workbench_queue,
            "_sender_override",
            lambda sid, prompt, _cwd=None: sent_prompts.append((sid, prompt)) or True,
        )

        # 场景 A (eligible): .active-callback-callers.json 缺失，watcher_pid 已死，但 agy caller 完好
        job_a = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut08-eligible",
            kind="worker",
            mode="new",
            caller_session_id=agy_caller,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name=TARGET_SID,
            employee_id=None,
            agent="claude",
            cwd=str(tmp_path),
            prompt="work a",
            task_summary="work a",
            status="delivering",
            delivery_state="queued",
            watcher_pid=999_999_997,
            output="Scenario A result",
            worker_finished_at=_iso(t0 - 120),
            created_at=_iso(t0 - 2000),
        )
        p_a = async_dispatch.save_dispatch_job(job_a)
        raw_a = json.loads(p_a.read_text(encoding="utf-8"))
        raw_a["updated_at"] = _iso(t0 - 1800)
        p_a.write_text(json.dumps(raw_a), encoding="utf-8")
        # 确保 .active-callback-callers.json 缺失
        active_index = async_dispatch.dispatch_store_dir() / ".active-callback-callers.json"
        if active_index.exists():
            active_index.unlink()

        summary_a = async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=t0,
        )
        assert summary_a["reaped_type_a"] == []
        assert summary_a["reaped_type_b"] == []
        assert agy_caller in async_dispatch.list_active_callback_callers()
        cur_a = async_dispatch.load_dispatch_job("disp-ut08-eligible")
        assert cur_a is not None
        assert cur_a.status == "delivering"
        assert cur_a.delivery_state == "queued"
        assert cur_a.wait_disposition == "eligible"

        delivered_sids = callback_inbox_dispatcher.patrol_callback_inboxes(debounce_ms=0)
        assert delivered_sids == [agy_caller]
        assert len(sent_prompts) == 1
        assert "disp-ut08-eligible" in sent_prompts[0][1]
        done_a = async_dispatch.load_dispatch_job("disp-ut08-eligible")
        assert done_a is not None
        assert done_a.status == "completed"
        assert done_a.delivery_state == "delivered"
        assert agy_caller not in async_dispatch.list_active_callback_callers()

        # 场景 B (human_queue_pending): 真实人类 Next Task 存在，持续超 1800s 保持 Tier 1 阻断且绝不被 Type B 误回收
        job_b = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut08-human-block",
            kind="worker",
            mode="new",
            caller_session_id=agy_caller,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name=TARGET_SID,
            employee_id=None,
            agent="claude",
            cwd=str(tmp_path),
            prompt="work b",
            task_summary="work b",
            status="delivering",
            delivery_state="queued",
            watcher_pid=999_999_996,
            output="Scenario B result",
            worker_finished_at=_iso(t0 - 120),
            created_at=_iso(t0 - 2000),
        )
        async_dispatch.save_dispatch_job(job_b)
        workbench_queue.enqueue(
            agy_caller,
            text="主人真实 Next Task",
            prompt="主人真实 Next Task",
            auto_schedule=False,
        )

        for step in (0, 1200, 2500):
            s_b = async_dispatch.reconcile_callback_ledger_and_orphans(
                trigger="periodic_reconcile",
                now_ts=t0 + step,
            )
            assert s_b["reaped_type_a"] == []
            assert s_b["reaped_type_b"] == []

        cur_b = async_dispatch.load_dispatch_job("disp-ut08-human-block")
        assert cur_b is not None
        assert cur_b.status == "delivering"
        assert cur_b.delivery_state == "queued"
        assert cur_b.wait_disposition == "human_queue_pending"
        assert cur_b.first_eligible_at is None
        assert cur_b.reaped_at is None

        # Tier 1 > Tier 3: 巡检不得越过人类 Next Task 抢跑投递
        assert callback_inbox_dispatcher.patrol_callback_inboxes(debounce_ms=0) == []
        assert len(sent_prompts) == 1

    def test_ut09_same_job_id_legacy_queue_self_blocking_stripped_preserving_human_fifo(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UT-09: 剥离 workbench-queue.json 中同 job_id 旧格式自阻塞回执项，严格保留真实人类 Next Task 与 FIFO 顺序。"""
        t0 = datetime(2026, 11, 30, 10, 0, 0, tzinfo=UTC).timestamp()
        transcript = tmp_path / f"{CALLER_SID}.jsonl"
        transcript.write_text('{"type":"user"}\n', encoding="utf-8")
        monkeypatch.setattr(record_reader, "locate_session_file", lambda sid: transcript if sid == CALLER_SID else None)
        monkeypatch.setattr(record_reader, "read_records", lambda *_a, **_k: _ready_turn())

        sent_prompts: list[str] = []
        monkeypatch.setattr(
            workbench_queue,
            "_sender_override",
            lambda _sid, prompt, _cwd=None: sent_prompts.append(prompt) or True,
        )

        self_job = async_dispatch.AsyncDispatchJob(
            job_id="disp-ut09-self",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name=TARGET_SID,
            employee_id=None,
            agent="claude",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="self job",
            status="delivering",
            delivery_state="queued",
            watcher_pid=999_999_995,
            output="self job result",
            worker_finished_at=_iso(t0 - 120),
            created_at=_iso(t0 - 300),
        )
        async_dispatch.save_dispatch_job(self_job)
        async_dispatch.register_active_callback_caller(CALLER_SID)

        # 1) 混合队列：含无顶层 job_id 的旧格式同 job_id 回调项 + 2 条真实人类任务 + 1 条未由 CallbackInbox 接管的旧项
        q_dir = workbench_queue.queue_dir(CALLER_SID)
        q_dir.mkdir(parents=True, exist_ok=True)
        q_file = q_dir / "workbench-queue.json"
        legacy_self_prompt = '<frago-async-callback kind="worker" mode="new" job_id="disp-ut09-self">old</frago-async-callback>'
        legacy_unmanaged_prompt = '<frago-async-callback kind="worker" mode="new" job_id="disp-ut09-unmanaged">other</frago-async-callback>'
        q_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "items": [
                        {
                            "id": "q-legacy-self",
                            "text": legacy_self_prompt,
                            "prompt": legacy_self_prompt,
                            "created_at": 1000,
                        },
                        {
                            "id": "q-human-1",
                            "text": "人类优先任务 1",
                            "prompt": "人类优先任务 1",
                            "created_at": 1001,
                        },
                        {
                            "id": "q-unmanaged",
                            "text": legacy_unmanaged_prompt,
                            "prompt": legacy_unmanaged_prompt,
                            "created_at": 1002,
                        },
                        {
                            "id": "q-human-2",
                            "text": "人类优先任务 2",
                            "prompt": "人类优先任务 2",
                            "created_at": 1003,
                        },
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        # 阻塞原因仍为 human_queue_pending（Tier 1 优先），同时仅剥离 q-legacy-self，保留其余 3 条且 FIFO 顺序不变
        assert callback_inbox_dispatcher.callback_inbox_blocked_reason(CALLER_SID) == "human_queue_pending"
        remaining_ids = [it["id"] for it in workbench_queue.list_queue(CALLER_SID)]
        assert remaining_ids == ["q-human-1", "q-unmanaged", "q-human-2"]

        # 2) 重新注入队首同 job_id 自阻塞项 + 人类任务，验证 workbench_queue.try_auto_inject 先剥离自阻塞项并按 FIFO 注入 q-human-1
        q_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "items": [
                        {
                            "id": "q-legacy-self-2",
                            "text": legacy_self_prompt,
                            "prompt": legacy_self_prompt,
                            "created_at": 2000,
                        },
                        {
                            "id": "q-human-only",
                            "text": "人类 Next Task FIFO",
                            "prompt": "人类 Next Task FIFO",
                            "created_at": 2001,
                        },
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        inject_res = workbench_queue.try_auto_inject(CALLER_SID, records=_ready_turn(), sync=True)
        assert inject_res["injected"] is True
        assert inject_res["item"]["id"] == "q-human-only"
        assert sent_prompts == ["人类 Next Task FIFO"]
        assert workbench_queue.list_queue(CALLER_SID) == []

        # 3) 当 workbench-queue.json 只剩同 job_id 旧格式自阻塞项时，彻底解开自阻塞并完成 CallbackInbox 投递
        q_file.write_text(
            json.dumps(
                {
                    "version": 1,
                    "items": [
                        {
                            "id": "q-legacy-self-only",
                            "text": legacy_self_prompt,
                            "prompt": legacy_self_prompt,
                            "created_at": 3000,
                        }
                    ],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        assert callback_inbox_dispatcher.callback_inbox_blocked_reason(CALLER_SID) is None
        assert workbench_queue.list_queue(CALLER_SID) == []
        disp, _alive, _gone = async_dispatch.compute_caller_wait_disposition(CALLER_SID)
        assert disp == "eligible"

        deliver_res = callback_inbox_dispatcher.try_deliver_callback_inbox(
            CALLER_SID,
            records=_ready_turn(),
            debounce_ms=0,
        )
        assert deliver_res["delivered"] is True
        assert deliver_res["delivered_job_ids"] == ["disp-ut09-self"]
        final_self = async_dispatch.load_dispatch_job("disp-ut09-self")
        assert final_self is not None
        assert final_self.status == "completed"
        assert final_self.delivery_state == "delivered"

    def test_ut10_reconcile_non_terminal_priority_and_volatile_memory_snapshot_cache(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """UT-10: max_jobs_per_pass=200 下 260 笔历史终态单绝不饿死非终态单；纯内存 (mtime_ns, size) 索引无磁盘旁路文件且外部改盘即失效。"""
        t0 = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC).timestamp()
        transcript = tmp_path / f"{CALLER_SID}.jsonl"
        transcript.write_text('{"type":"user"}\n', encoding="utf-8")
        monkeypatch.setattr(record_reader, "locate_session_file", lambda sid: transcript if sid == CALLER_SID else None)
        monkeypatch.setattr(record_reader, "read_records", lambda *_a, **_k: _ready_turn())

        # 1) 写入 260 笔字母序排在前面 (disp-000..disp-259) 的历史终态单
        for i in range(260):
            term_job = async_dispatch.AsyncDispatchJob(
                job_id=f"disp-{i:03d}-term",
                kind="worker",
                mode="new",
                caller_session_id=CALLER_SID,
                caller_employee_id=None,
                caller_cwd=str(tmp_path),
                target_session_id=f"worker-term-{i:03d}",
                target_name=f"worker-term-{i:03d}",
                employee_id=None,
                agent="claude",
                cwd=str(tmp_path),
                prompt="done",
                task_summary="done",
                status="completed",
                delivery_state="delivered",
                created_at=_iso(t0 - 10_000),
            )
            async_dispatch.save_dispatch_job(term_job)

        # 2) 写入 2 笔字母序在 260 之后的非终态卡死单
        stuck_deliv = async_dispatch.AsyncDispatchJob(
            job_id="disp-zzz-stuck-deliv",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name=TARGET_SID,
            employee_id=None,
            agent="claude",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="stuck deliv",
            status="delivering",
            delivery_state="queued",
            watcher_pid=999_999_994,
            created_at=_iso(t0 - 500),
        )
        async_dispatch.save_dispatch_job(stuck_deliv)

        stuck_run = async_dispatch.AsyncDispatchJob(
            job_id="disp-zzz-stuck-run",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id="worker-zzz-dead",
            target_name="worker-zzz-dead",
            employee_id=None,
            agent="coreagent",
            cwd=str(tmp_path),
            prompt="work",
            task_summary="stuck run",
            status="running",
            delivery_state="queued",
            watcher_pid=999_999_993,
            created_at=_iso(t0 - 500),
        )
        p_run = async_dispatch.save_dispatch_job(stuck_run)
        raw_run = json.loads(p_run.read_text(encoding="utf-8"))
        raw_run["updated_at"] = _iso(t0 - 500)
        p_run.write_text(json.dumps(raw_run), encoding="utf-8")

        # 首次扫描刷新快照后，统计第二次 list_dispatch_jobs 的磁盘 JSON 解析次数（应为 0）
        _ = async_dispatch.list_dispatch_jobs(active_only=False)
        orig_load = async_dispatch._read_dispatch_job_file
        disk_load_calls: list[str] = []

        def _spy_load(path: Path) -> async_dispatch.AsyncDispatchJob | None:
            disk_load_calls.append(str(path))
            return orig_load(path)

        monkeypatch.setattr(async_dispatch, "_read_dispatch_job_file", _spy_load)

        # 未变更文件命中纯内存 (mtime_ns, size, ino) 索引：0 次磁盘 JSON 解析
        cached_list = async_dispatch.list_dispatch_jobs(active_only=False)
        assert len(cached_list) == 262
        assert disk_load_calls == []

        # 执行 60s 巡检（max_jobs_per_pass=200）：终态单不占配额、不饿死 disp-zzz-* 非终态单
        summary = async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=t0,
            max_jobs_per_pass=200,
        )
        assert "disp-zzz-stuck-run" in summary["reaped_type_a"]
        assert "disp-zzz-stuck-deliv" in summary["updated_dispositions"]
        assert CALLER_SID in async_dispatch.list_active_callback_callers()

        # 验证 dispatch_store_dir 无任何新建磁盘旁路索引文件
        store_files = {p.name for p in async_dispatch.dispatch_store_dir().iterdir()}
        unexpected_files = [
            name
            for name in store_files
            if not name.endswith(".json")
            and not name.endswith(".lock")
        ]
        assert unexpected_files == []
        assert not any("snapshot" in name or "dispatch-index" in name for name in store_files)

        # 验证外部直接修改磁盘 JSON（未走 save_dispatch_job）使 (mtime_ns, size, ino) 失效并立即读出新值
        disk_load_calls.clear()
        p_deliv = async_dispatch.dispatch_store_dir() / "disp-zzz-stuck-deliv.json"
        raw_deliv = json.loads(p_deliv.read_text(encoding="utf-8"))
        raw_deliv["task_summary"] = "externally-edited-summary"
        p_deliv.write_text(json.dumps(raw_deliv), encoding="utf-8")

        refreshed = async_dispatch.list_dispatch_jobs(caller_session_id=CALLER_SID, active_only=True)
        matched = [j for j in refreshed if j.job_id == "disp-zzz-stuck-deliv"]
        assert len(matched) == 1
        assert matched[0].task_summary == "externally-edited-summary"
        assert len(disk_load_calls) == 1

        # 3) 验证 max_jobs_per_pass=1 时，在活跃 caller 下的 delivering 单据优先于更早的 pending/running 单据被巡检覆盖
        older_pending = async_dispatch.AsyncDispatchJob(
            job_id="disp-aaa-older-pending",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id="worker-aaa-pending",
            target_name="worker-aaa-pending",
            employee_id=None,
            agent="coreagent",
            cwd=str(tmp_path),
            prompt="pending",
            task_summary="older pending",
            status="pending",
            delivery_state="queued",
            watcher_pid=999_999_992,
            created_at=_iso(t0 - 5000),
        )
        p_pend = async_dispatch.save_dispatch_job(older_pending)
        raw_pend = json.loads(p_pend.read_text(encoding="utf-8"))
        raw_pend["updated_at"] = _iso(t0 - 5000)
        p_pend.write_text(json.dumps(raw_pend), encoding="utf-8")

        _ = async_dispatch.list_dispatch_jobs(active_only=False)
        orig_load_job = async_dispatch.load_dispatch_job
        reconcile_load_calls: list[str] = []

        def _spy_load_job(job_id_or_path: str | Path) -> async_dispatch.AsyncDispatchJob | None:
            reconcile_load_calls.append(str(job_id_or_path))
            return orig_load_job(job_id_or_path)

        monkeypatch.setattr(async_dispatch, "load_dispatch_job", _spy_load_job)
        cap1_summary = async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=t0 + 10,
            max_jobs_per_pass=1,
        )
        assert cap1_summary["reaped_type_a"] == []
        assert reconcile_load_calls == [str(p_deliv)]
        still_pending = orig_load_job("disp-aaa-older-pending")
        assert still_pending is not None
        assert still_pending.status == "pending"


class TestP01CallbackLoopAndDeliveringWatcherDead:
    """PM-RELEASE-20261204-P0P1-RELIABILITY-1 [P0-1]:
    - Retry cap & TTL exhaustion atomically converges delivery_state + job.status to failed
    - Dangling delivering+failed (e.g. disp-e0f3e912f1ff) heals in 1 reconcile pass
    - Extended Type B (delivering+queued, watcher dead, >=4h stall) attempts safe redelivery then reaps
    """

    def test_finalize_claimed_callbacks_circuit_breaker_then_reconcile_converges_to_failed(
        self,
        tmp_path: Path,
    ) -> None:
        now = 1_700_050_000.0
        job = async_dispatch.AsyncDispatchJob(
            job_id="disp-p01-exhaust-01",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name="worker-exhaust",
            employee_id=None,
            agent="coreagent",
            cwd=str(tmp_path),
            prompt="run",
            task_summary="exhaust test",
            status="delivering",
            delivery_state="delivering",
            delivery_attempts=async_dispatch.CALLBACK_TRANSIENT_MAX_ATTEMPTS - 1,
            worker_finished_at=_iso(now - 600),
            created_at=_iso(now - 700),
            exit_code=0,
        )
        async_dispatch.save_dispatch_job(job)
        async_dispatch.register_active_callback_caller(CALLER_SID)

        async_dispatch.finalize_claimed_callbacks(
            CALLER_SID,
            [job],
            success=False,
            reason="Target session did not accept callback batch",
        )

        # PR #134 circuit breaker trips delivery_state -> failed
        tripped = async_dispatch.load_dispatch_job("disp-p01-exhaust-01")
        assert tripped is not None
        assert tripped.delivery_state == "failed"
        assert tripped.delivery_attempts == async_dispatch.CALLBACK_TRANSIENT_MAX_ATTEMPTS
        assert "Callback circuit breaker tripped" in (tripped.delivery_error or "")

        # P0-1 reconcile converges delivering+failed -> terminal failed in 1 pass
        summary = async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=now + 60,
        )
        assert "disp-p01-exhaust-01" in summary["finalized_exhausted"]
        assert CALLER_SID not in async_dispatch.list_active_callback_callers()
        after = async_dispatch.load_dispatch_job("disp-p01-exhaust-01")
        assert after is not None
        assert after.status == "failed"
        assert after.delivery_state == "failed"
        assert after.delivery_attempts == async_dispatch.CALLBACK_TRANSIENT_MAX_ATTEMPTS

        # Second reconcile pass is a no-op
        summary2 = async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=now + 120,
        )
        assert summary2["finalized_exhausted"] == []

    def test_reconcile_heals_dangling_delivering_failed_circuit_breaker_job(
        self,
        tmp_path: Path,
    ) -> None:
        now = 1_700_050_000.0
        job = async_dispatch.AsyncDispatchJob(
            job_id="disp-e0f3e912f1ff",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name="worker-loop",
            employee_id=None,
            agent="coreagent",
            cwd=str(tmp_path),
            prompt="run",
            task_summary="circuit breaker loop",
            status="delivering",
            delivery_state="failed",
            delivery_attempts=4989,
            wait_disposition="eligible",
            delivery_error="Callback circuit breaker tripped (transient, attempts=4989): Target session did not accept callback batch",
            watcher_pid=999_999_991,
            worker_finished_at=_iso(now - 200_000),
            created_at=_iso(now - 200_100),
            exit_code=0,
        )
        async_dispatch.save_dispatch_job(job)
        async_dispatch.register_active_callback_caller(CALLER_SID)

        summary = async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=now,
        )
        assert "disp-e0f3e912f1ff" in summary["finalized_exhausted"]
        assert CALLER_SID not in async_dispatch.list_active_callback_callers()

        healed = async_dispatch.load_dispatch_job("disp-e0f3e912f1ff")
        assert healed is not None
        assert healed.status == "failed"
        assert healed.delivery_state == "failed"
        assert healed.failure_kind == "permanent"
        assert healed.delivery_failure_kind == "permanent"
        assert healed.wait_disposition is None
        assert healed.prior_wait_disposition == "eligible"
        assert healed.delivery_attempts == 4989

    def test_reconcile_extended_type_b_delivering_watcher_dead_redelivers_or_reaps(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        now = 1_700_050_000.0
        caller_file = tmp_path / "sessions" / "claude-code" / CALLER_SID / "raw.jsonl"
        caller_file.parent.mkdir(parents=True, exist_ok=True)
        caller_file.write_text("{}\n", encoding="utf-8")
        monkeypatch.setattr(record_reader, "locate_session_file", lambda _sid: caller_file)
        monkeypatch.setattr(async_dispatch, "_is_watcher_alive", lambda _job: False)

        # Case A: stalled >= 4h, caller eligible -> safe redelivery succeeds
        monkeypatch.setattr(record_reader, "read_records", lambda *_a, **_k: _ready_turn())
        monkeypatch.setattr(
            async_dispatch,
            "deliver_callback_to_session",
            lambda *_a, **_k: True,
        )
        job_ok = async_dispatch.AsyncDispatchJob(
            job_id="disp-p01-redeliver-ok",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name="worker-redeliver",
            employee_id=None,
            agent="coreagent",
            cwd=str(tmp_path),
            prompt="run",
            task_summary="redeliver ok",
            status="delivering",
            delivery_state="queued",
            watcher_pid=999_999_992,
            worker_finished_at=_iso(now - 20_000),
            created_at=_iso(now - 20_100),
            exit_code=0,
        )
        async_dispatch.save_dispatch_job(job_ok)

        s1 = async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=now,
        )
        assert "disp-p01-redeliver-ok" in s1["redelivered_type_b"]
        j_ok = async_dispatch.load_dispatch_job("disp-p01-redeliver-ok")
        assert j_ok is not None
        assert j_ok.status == "completed"
        assert j_ok.delivery_state == "delivered"

        # Case B: stalled >= 4h with blocked_by_card and dead watcher -> reaped
        # Case C: stalled < 4h (2h) with blocked_by_card -> NOT reaped
        monkeypatch.setattr(record_reader, "read_records", lambda *_a, **_k: _card_turn())
        job_stale = async_dispatch.AsyncDispatchJob(
            job_id="disp-de60db431343",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name="worker-stale",
            employee_id=None,
            agent="coreagent",
            cwd=str(tmp_path),
            prompt="run",
            task_summary="stale delivering",
            status="delivering",
            delivery_state="queued",
            watcher_pid=999_999_993,
            worker_finished_at=_iso(now - 48 * 3600),
            created_at=_iso(now - 48 * 3600 - 60),
            exit_code=0,
        )
        job_fresh = async_dispatch.AsyncDispatchJob(
            job_id="disp-p01-fresh-card",
            kind="worker",
            mode="new",
            caller_session_id=CALLER_SID,
            caller_employee_id=None,
            caller_cwd=str(tmp_path),
            target_session_id=TARGET_SID,
            target_name="worker-fresh",
            employee_id=None,
            agent="coreagent",
            cwd=str(tmp_path),
            prompt="run",
            task_summary="fresh card wait",
            status="delivering",
            delivery_state="queued",
            watcher_pid=999_999_994,
            worker_finished_at=_iso(now - 7200),
            created_at=_iso(now - 7260),
            exit_code=0,
        )
        async_dispatch.save_dispatch_job(job_stale)
        async_dispatch.save_dispatch_job(job_fresh)

        s2 = async_dispatch.reconcile_callback_ledger_and_orphans(
            trigger="periodic_reconcile",
            now_ts=now,
        )
        assert "disp-de60db431343" in s2["reaped_type_b"]
        assert "disp-p01-fresh-card" not in s2["reaped_type_b"]

        j_stale = async_dispatch.load_dispatch_job("disp-de60db431343")
        assert j_stale is not None
        assert j_stale.status == "failed"
        assert j_stale.delivery_state == "failed"
        assert j_stale.reap_reason == "orphan_delivering_watcher_dead"
        assert j_stale.failure_kind == "permanent"
        assert j_stale.prior_wait_disposition == "blocked_by_card"

        j_fresh = async_dispatch.load_dispatch_job("disp-p01-fresh-card")
        assert j_fresh is not None
        assert j_fresh.status == "delivering"
        assert j_fresh.delivery_state == "queued"
        assert j_fresh.wait_disposition == "blocked_by_card"



