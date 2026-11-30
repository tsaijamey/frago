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
