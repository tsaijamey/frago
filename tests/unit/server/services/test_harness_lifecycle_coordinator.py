"""AgentHarnessLifecycleCoordinator 全域生命周期协调器集成单元测试。

验证：
1. 全域承载发现与会话 ID 解析；
2. 首次观测安全计时基线（First-Observed Safety Anchor）：刚进入视野的池外会话受冷却宽限期保护，绝不被秒杀；
3. 一次性后台 Worker 快速冷却回收（300s）；
4. 普通工作台/员工会话闲置回收（1800s）；
5. 坏壳空 shell 自动识别并回收；
6. 销毁后 observed_tracker 键同步清理，防止内存膨胀。
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from frago.server.services.harness_lifecycle_coordinator import (
    AgentHarnessLifecycleCoordinator,
    TmuxHarnessMeta,
)
from frago.session.adapters.kernel_adapters import TurnCompletionVerdict


@pytest.fixture
def coordinator(monkeypatch: pytest.MonkeyPatch) -> AgentHarnessLifecycleCoordinator:
    from frago.server.services import harness_lifecycle_coordinator as coord_mod

    monkeypatch.setattr(coord_mod, "_tmux_executor_override", lambda *_args: "")
    return AgentHarnessLifecycleCoordinator(scan_interval_s=60.0)


def test_first_observed_grace_period_prevents_premature_kill(
    coordinator: AgentHarnessLifecycleCoordinator,
) -> None:
    """首次观测安全计时基线：即使转录文件时间是 5 小时前，首次观测未满宽限期绝对不回收（防秒杀！）。"""
    now = 10000.0
    harness = TmuxHarnessMeta(
        name="frago-agent-resumed_sid",
        session_id="resumed_sid",
        kernel="claude",
        created_epoch_secs=now - 10.0,  # 刚起来 10 秒
        attached_clients=0,
        pane_command="claude",
        pane_text="Some old text\n❯ ",
    )

    with patch.object(
        coordinator, "_find_pooled_session", return_value=None
    ), patch.object(
        coordinator, "_get_latest_dispatch_completion_ts", return_value=None
    ), patch.object(
        coordinator,
        "_get_transcript_mtime",
        return_value=now - 5 * 3600,  # 旧转录是 5 小时前！
    ), patch(
        "frago.server.services.harness_lifecycle_coordinator.get_kernel_session_adapter"
    ) as mock_get_adapter:
        mock_adapter = MagicMock()
        mock_adapter.probe_turn_completion.return_value = TurnCompletionVerdict(
            done=True, stop_reason="end_turn"
        )
        mock_get_adapter.return_value = mock_adapter

        # 首次计算：刚进入视野
        idle_first = coordinator.compute_harness_idle_age(
            harness, now=now, grace_secs=120.0
        )
        # 宽限期生效，必须返回 None 豁免！
        assert idle_first is None
        assert harness.name in coordinator._observed_tracker

        # 60 秒后（仍小于 120 秒）：仍然受到保护！
        idle_60s = coordinator.compute_harness_idle_age(
            harness, now=now + 60.0, grace_secs=120.0
        )
        assert idle_60s is None

        # 130 秒后（已过 120 秒冷却期）：开始正常返回空闲时长
        idle_130s = coordinator.compute_harness_idle_age(
            harness, now=now + 130.0, grace_secs=120.0
        )
        assert idle_130s is not None
        assert idle_130s >= 130.0


def test_one_off_worker_cooling_reclaim_threshold(
    coordinator: AgentHarnessLifecycleCoordinator,
) -> None:
    """一次性后台 Worker（已成功送达）采用更快的冷却超时门槛（300s）。"""
    job_mock = MagicMock()
    job_mock.kind = "worker"
    job_mock.mode = "new"
    job_mock.delivery_state = "delivered"
    job_mock.updated_at = "2026-11-11T10:00:00Z"

    with patch("frago.session.async_dispatch.list_dispatch_jobs", return_value=[job_mock]):
        th = coordinator._resolve_timeout_threshold(
            "worker_sid", default_timeout=1800.0, worker_timeout=300.0
        )
        assert th == 300.0

    # 普通员工会话或交互会话使用 1800s
    job_emp = MagicMock()
    job_emp.kind = "employee"
    job_emp.mode = "ask"
    job_emp.delivery_state = "delivered"
    job_emp.updated_at = "2026-11-11T10:00:00Z"

    with patch("frago.session.async_dispatch.list_dispatch_jobs", return_value=[job_emp]):
        th_emp = coordinator._resolve_timeout_threshold(
            "emp_sid", default_timeout=1800.0, worker_timeout=300.0
        )
        assert th_emp == 1800.0


def test_dead_shell_harness_can_be_reclaimed(
    coordinator: AgentHarnessLifecycleCoordinator,
) -> None:
    """智能体进程已退、窗格仅剩 zsh/bash 空壳的坏壳承载，无需等待转录 done 即可安全回收。"""
    now = 5000.0
    dead_harness = TmuxHarnessMeta(
        name="frago-agent-dead_sid",
        session_id="dead_sid",
        kernel="claude",
        created_epoch_secs=now - 2000.0,
        attached_clients=0,
        pane_command="zsh",  # 前台已退回 shell 空壳
        pane_text="frago$ ",
    )

    # 预设已经过了观测宽限期
    coordinator._observed_tracker[dead_harness.name] = now - 150.0

    with patch.object(coordinator, "_find_pooled_session", return_value=None), patch.object(
        coordinator, "_get_latest_dispatch_completion_ts", return_value=None
    ), patch.object(coordinator, "_get_transcript_mtime", return_value=now - 2000.0):
        idle_age = coordinator.compute_harness_idle_age(
            dead_harness, now=now, grace_secs=120.0
        )
        assert idle_age is not None
        assert idle_age >= 150.0


def test_scan_and_reclaim_cleans_observed_tracker(
    coordinator: AgentHarnessLifecycleCoordinator,
) -> None:
    """回收执行成功后，对应的 harness_name 会从 observed_tracker 移除，且已消亡的会话会被自动修剪。"""
    now = 10000.0

    harness_victim = TmuxHarnessMeta(
        name="frago-agent-victim_sid",
        session_id="victim_sid",
        kernel="claude",
        created_epoch_secs=now - 3000.0,
        attached_clients=0,
        pane_command="claude",
        pane_text="Finished.\n❯ ",
    )

    # 预设已过宽限期
    coordinator._observed_tracker[harness_victim.name] = now - 200.0
    coordinator._observed_tracker["frago-agent-already_gone"] = now - 500.0

    cfg_mock = MagicMock()
    cfg_mock.idle_timeout_secs = 1800
    cfg_mock.worker_idle_timeout_secs = 300
    cfg_mock.observed_cooling_grace_secs = 120
    cfg_mock.global_reclaim_enabled = True

    with patch.object(
        coordinator, "discover_harnesses", return_value=[harness_victim]
    ), patch.object(
        coordinator, "evaluate_guards"
    ) as mock_guard, patch.object(
        coordinator, "compute_harness_idle_age", return_value=2500.0  # 超过 1800s
    ), patch.object(
        coordinator, "reclaim_harness", return_value={"harness": harness_victim.name, "ok": True, "via": "tmux_named_kill"}
    ):
        guard_verdict_mock = MagicMock()
        guard_verdict_mock.is_protected = False
        mock_guard.return_value = guard_verdict_mock

        results = coordinator._scan_and_reclaim_sync(cfg_mock)

        assert len(results) == 1
        assert results[0]["ok"] is True
        # victim 已被回收并从 tracker 清理
        assert harness_victim.name not in coordinator._observed_tracker
        # already_gone 已自然消亡，被修剪清理
        assert "frago-agent-already_gone" not in coordinator._observed_tracker


def test_completed_dispatch_resumed_by_human_uses_latest_activity_and_workbench_threshold(
    coordinator: AgentHarnessLifecycleCoordinator,
) -> None:
    """历史已完成派发单被人工续接唤醒后，必须取最新活动锚点并套用工作台 1800s 阈值，严防按旧派发完成时刻误杀。"""
    now = 10000.0
    dispatch_completed_ts = now - 1620.0  # 27 分钟前历史派发单完成
    resumed_activity_ts = now - 43.0  # 43 秒前刚刚由人工在工作台写入并活动

    harness = TmuxHarnessMeta(
        name="frago-agent-core_resumed_worker",
        session_id="core_resumed_worker",
        kernel="coreagent",
        created_epoch_secs=now - 150.0,
        attached_clients=0,
        pane_command="frago-core",
        pane_text="━━━ CoreAgent (resident) · core_resumed_worker ━━━",
    )

    with patch.object(coordinator, "_find_pooled_session", return_value=None), patch.object(
        coordinator, "_get_coreagent_runner_touched_at", return_value=resumed_activity_ts
    ), patch.object(
        coordinator, "_get_latest_dispatch_completion_ts", return_value=dispatch_completed_ts
    ), patch.object(
        coordinator, "_get_transcript_mtime", return_value=resumed_activity_ts
    ), patch(
        "frago.server.services.harness_lifecycle_coordinator.get_kernel_session_adapter"
    ) as mock_get_adapter:
        mock_adapter = MagicMock()
        mock_adapter.probe_turn_completion.return_value = TurnCompletionVerdict(
            done=True, stop_reason="end_turn"
        )
        mock_get_adapter.return_value = mock_adapter

        idle_age = coordinator.compute_harness_idle_age(harness, now=now, grace_secs=120.0)
        assert idle_age is not None
        assert idle_age == pytest.approx(43.0, abs=1.0), "闲置时长必须以最新活动时刻(43s)为锚点，而非历史派发完成时刻(1620s)"

    job_mock = MagicMock()
    job_mock.kind = "worker"
    job_mock.mode = "new"
    job_mock.delivery_state = "delivered"
    job_mock.completed_at = "2026-11-18T14:01:02Z"
    job_mock.updated_at = "2026-11-18T14:01:02Z"

    # 若在 coreagent_runner 中已被工作台拉起或转录有新写入，阈值必须升为 1800s
    with patch("frago.session.async_dispatch.list_dispatch_jobs", return_value=[job_mock]), patch.object(
        coordinator, "_find_pooled_session", return_value=None
    ), patch.object(
        coordinator, "_get_coreagent_runner_touched_at", return_value=resumed_activity_ts
    ):
        th = coordinator._resolve_timeout_threshold(
            "core_resumed_worker",
            default_timeout=1800.0,
            worker_timeout=300.0,
            harness=harness,
        )
        assert th == 1800.0


def test_guard5_protects_busy_coreagent_runner(
    coordinator: AgentHarnessLifecycleCoordinator,
) -> None:
    """Guard 5 必须识别 coreagent_runner 忙碌/排队状态并予以豁免。"""
    harness = TmuxHarnessMeta(
        name="frago-agent-core_busy_guard",
        session_id="core_busy_guard",
        kernel="coreagent",
        created_epoch_secs=9000.0,
        attached_clients=0,
        pane_command="frago-core",
    )
    with patch.object(coordinator, "_is_async_dispatch_active", return_value=False), patch.object(
        coordinator, "_has_pending_workbench_queue", return_value=False
    ), patch.object(
        coordinator, "_find_pooled_session", return_value=None
    ), patch.object(
        coordinator, "_is_coreagent_runner_busy", return_value=True
    ):
        verdict = coordinator.evaluate_guards(harness)
        assert verdict.is_protected is True
        assert "CoreAgent Runner Busy" in verdict.guard_name


def test_guard3_ignores_terminal_superseded_jobs_and_patrol_reconciles_disk(
    coordinator: AgentHarnessLifecycleCoordinator,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Guard 3 过滤已终态 superseded 单据且不阻断回收；巡检周期幂等自愈存量 queued/delivering。"""
    from frago.session import async_dispatch

    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))

    # 1) 即使直接模拟 list_dispatch_jobs 返回 superseded + queued，Guard 3 也不得误锁
    stale_job = async_dispatch.AsyncDispatchJob(
        job_id="disp-sup-queued",
        kind="worker",
        mode="new",
        caller_session_id="caller-sup",
        caller_employee_id=None,
        caller_cwd="/tmp",
        target_session_id="target-sup",
        target_name="target-sup",
        employee_id=None,
        agent="claude",
        cwd="/tmp",
        prompt="p",
        task_summary="p",
        status="superseded",
        superseded_by="disp-new",
        delivery_state="queued",
    )
    with patch("frago.session.async_dispatch.list_dispatch_jobs", return_value=[stale_job]):
        assert coordinator._is_async_dispatch_active("target-sup") is False
        assert coordinator._is_async_dispatch_active("caller-sup") is False

    # 2) 真实磁盘上的存量 superseded + queued 单据，在协调器巡检时自动幂等收敛为 failed
    async_dispatch.save_dispatch_job(stale_job)
    cfg_mock = MagicMock()
    cfg_mock.idle_timeout_secs = 1800
    cfg_mock.worker_idle_timeout_secs = 300
    cfg_mock.observed_cooling_grace_secs = 120
    with patch.object(coordinator, "discover_harnesses", return_value=[]):
        coordinator._scan_and_reclaim_sync(cfg_mock)

    reconciled = async_dispatch.load_dispatch_job("disp-sup-queued")
    assert reconciled is not None
    assert reconciled.status == "superseded"
    assert reconciled.delivery_state == "failed"
    assert coordinator._is_async_dispatch_active("target-sup") is False


def test_wedged_backstop_four_guards_protect_attached_and_early_scans(
    coordinator: AgentHarnessLifecycleCoordinator,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """四重守卫验证：人类附着豁免、未满 3 轮或未满 grace 不误判、窗格文本变化重置计数。"""
    from frago.session import service as session_service_mod
    from frago.session.adapters.kernel_adapters import HarnessIdleVerdict
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    store = SessionOntologyStore(
        tmp_path / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)

    cfg_mock = MagicMock()
    cfg_mock.idle_timeout_secs = 1800
    cfg_mock.worker_idle_timeout_secs = 300
    cfg_mock.observed_cooling_grace_secs = 120
    cfg_mock.wedged_grace_secs = 1800
    cfg_mock.wedged_min_unchanged_scans = 3
    cfg_mock.global_reclaim_enabled = True

    mock_adapter = MagicMock()
    mock_adapter.probe_turn_completion.return_value = TurnCompletionVerdict(done=False)
    mock_adapter.probe_harness_idle.return_value = HarnessIdleVerdict(
        is_terminal_idle=False,
        is_busy=True,
        has_running_subshells=False,
    )

    now_box = {"t": 10000.0}
    monkeypatch.setattr(
        "frago.server.services.harness_lifecycle_coordinator.time.time",
        lambda: now_box["t"],
    )

    # 1) 人类终端附着 (attached_clients > 0)：即使静默超过 1800s 也 100% 豁免
    attached_harness = TmuxHarnessMeta(
        name="frago-agent-attached_wedged",
        session_id="attached_wedged",
        kernel="claude",
        created_epoch_secs=1000.0,
        attached_clients=1,
        pane_command="claude",
        pane_text="frozen screen",
    )
    svc.launch_agent_session(
        session_id="attached_wedged",
        agent_kernel_id="claude",
        origin="terminal",
        initial_prompt="task",
        cwd=str(tmp_path),
    )

    # 2) 未满 3 轮扫描或窗格变化重置计数：绝不误判为死锁
    unattached_harness = TmuxHarnessMeta(
        name="frago-agent-early_wedged",
        session_id="early_wedged",
        kernel="claude",
        created_epoch_secs=1000.0,
        attached_clients=0,
        pane_command="claude",
        pane_text="frozen screen v1",
    )
    svc.launch_agent_session(
        session_id="early_wedged",
        agent_kernel_id="claude",
        origin="terminal",
        initial_prompt="task",
        cwd=str(tmp_path),
    )

    with patch(
        "frago.server.services.harness_lifecycle_coordinator.get_kernel_session_adapter",
        return_value=mock_adapter,
    ), patch.object(
        coordinator, "discover_harnesses", return_value=[attached_harness, unattached_harness]
    ), patch.object(
        coordinator, "_get_transcript_mtime", return_value=1000.0
    ), patch(
        "frago.server.services.session_watchdog._notify"
    ) as mock_notify:
        # 第 1 轮（unchanged_scans=1，first_hash_ts=10000）
        res1 = coordinator._scan_and_reclaim_sync(cfg_mock)
        assert res1 == []
        # 第 2 轮，推进 2000s，但 unchanged_scans=2 < 3
        now_box["t"] = 12000.0
        res2 = coordinator._scan_and_reclaim_sync(cfg_mock)
        assert res2 == []

        # 窗格输出发生新变化：必须重置计数回 1，并刷新 first_hash_ts！
        changed_harness = TmuxHarnessMeta(
            name="frago-agent-early_wedged",
            session_id="early_wedged",
            kernel="claude",
            created_epoch_secs=1000.0,
            attached_clients=0,
            pane_command="claude",
            pane_text="new output v2",
        )
        with patch.object(
            coordinator, "discover_harnesses", return_value=[attached_harness, changed_harness]
        ):
            now_box["t"] = 12060.0
            res3 = coordinator._scan_and_reclaim_sync(cfg_mock)
            assert res3 == []
            assert coordinator._pane_hash_tracker[changed_harness.name][1] == 1
            assert coordinator._pane_hash_tracker[changed_harness.name][2] == 12060.0

        assert mock_notify.call_count == 0
        assert svc.get_session("attached_wedged").lifecycle_state == "running"
        assert svc.get_session("early_wedged").lifecycle_state == "running"


def test_type1_completed_zombie_running_converges_to_completed_and_salvages_dispatch(
    coordinator: AgentHarnessLifecycleCoordinator,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """类型 1：已交付僵尸 running 自动收敛为 completed，并打捞卡滞派发单与触发回调。"""
    from frago.session import async_dispatch
    from frago.session import service as session_service_mod
    from frago.session.adapters.kernel_adapters import HarnessIdleVerdict
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    store = SessionOntologyStore(
        tmp_path / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)

    target_sid = "zombie_target_001"
    caller_sid = "zombie_caller_001"
    svc.launch_agent_session(
        session_id=target_sid,
        agent_kernel_id="claude",
        origin="worker",
        initial_prompt="do work",
        cwd=str(tmp_path),
    )

    stuck_job = async_dispatch.AsyncDispatchJob(
        job_id="disp-zombie-salvage",
        kind="worker",
        mode="new",
        caller_session_id=caller_sid,
        caller_employee_id=None,
        caller_cwd=str(tmp_path),
        target_session_id=target_sid,
        target_name=target_sid,
        employee_id=None,
        agent="claude",
        cwd=str(tmp_path),
        prompt="do work",
        task_summary="do work",
        status="running",
        delivery_state="queued",
        output="final result ok",
        execution_completed_at="2026-11-30T10:00:00Z",
    )
    async_dispatch.save_dispatch_job(stuck_job)

    harness = TmuxHarnessMeta(
        name=f"frago-agent-{target_sid}",
        session_id=target_sid,
        kernel="claude",
        created_epoch_secs=9000.0,
        attached_clients=0,
        pane_command="claude",
        pane_text="Done\n❯ ",
    )

    cfg_mock = MagicMock()
    cfg_mock.idle_timeout_secs = 1800
    cfg_mock.worker_idle_timeout_secs = 300
    cfg_mock.observed_cooling_grace_secs = 120
    cfg_mock.wedged_grace_secs = 1800
    cfg_mock.wedged_min_unchanged_scans = 3
    cfg_mock.global_reclaim_enabled = True

    mock_adapter = MagicMock()
    mock_adapter.probe_turn_completion.return_value = TurnCompletionVerdict(
        done=True, stop_reason="end_turn"
    )
    mock_adapter.probe_harness_idle.return_value = HarnessIdleVerdict(
        is_terminal_idle=True,
        is_busy=False,
        has_running_subshells=False,
    )

    with patch(
        "frago.server.services.harness_lifecycle_coordinator.get_kernel_session_adapter",
        return_value=mock_adapter,
    ), patch.object(
        coordinator, "discover_harnesses", return_value=[harness]
    ), patch.object(
        coordinator, "evaluate_guards", return_value=MagicMock(is_protected=False)
    ), patch.object(
        coordinator, "compute_harness_idle_age", return_value=10.0
    ), patch(
        "frago.session.async_dispatch._is_watcher_alive", return_value=False
    ), patch(
        "frago.server.services.callback_inbox_dispatcher.try_deliver_callback_inbox"
    ) as mock_deliver:
        results = coordinator._scan_and_reclaim_sync(cfg_mock)

    assert any(r.get("status") == "completed_zombie_reconciled" for r in results)
    rec = svc.get_session(target_sid)
    assert rec is not None
    assert rec.lifecycle_state == "completed"
    reloaded = async_dispatch.load_dispatch_job("disp-zombie-salvage")
    assert reloaded is not None
    assert reloaded.status == "delivering"
    assert reloaded.delivery_state == "queued"
    mock_deliver.assert_called_with(caller_sid)


def test_type2_active_os_child_process_tree_100pct_exempt(
    coordinator: AgentHarnessLifecycleCoordinator,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """类型 2：存在真实/嵌套活跃 OS 子进程树时，Guard 5 与死锁兜底 100% 豁免绝不误判误杀。"""
    import os
    import subprocess

    from frago.server.services.harness_lifecycle_coordinator import _detect_active_child_pids
    from frago.session import service as session_service_mod
    from frago.session.adapters.kernel_adapters import HarnessIdleVerdict
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    # 1) 真实 OS 子进程实测（python3 -> sleep），验证 _detect_active_child_pids 识别真实子进程
    sleep_proc = subprocess.Popen(["sleep", "30"])
    try:
        active_pids = _detect_active_child_pids(os.getpid())
        assert sleep_proc.pid in active_pids
    finally:
        sleep_proc.terminate()
        sleep_proc.wait(timeout=5)

    # 2) 模拟 tmux login shell (zsh -> claude -> pytest) 嵌套树与 lone wedged (zsh -> claude) 区分
    nested_table = {
        100: (1, "zsh", False),
        200: (100, "claude", False),
        300: (200, "pytest", False),
    }
    with patch(
        "frago.server.services.harness_lifecycle_coordinator._collect_process_table",
        return_value=nested_table,
    ):
        assert _detect_active_child_pids(100, pane_command="claude") == [300]

    wedged_table = {
        100: (1, "zsh", False),
        200: (100, "claude", False),
    }
    with patch(
        "frago.server.services.harness_lifecycle_coordinator._collect_process_table",
        return_value=wedged_table,
    ):
        assert _detect_active_child_pids(100, pane_command="claude") == []

    # 3) 即使窗格输出连续 4 轮超过 1800s 静止，只要有活跃 OS 子进程，100% 豁免不标 error、不告警、不 kill
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    store = SessionOntologyStore(
        tmp_path / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)

    sid = "long_running_subproc_001"
    svc.launch_agent_session(
        session_id=sid,
        agent_kernel_id="claude",
        origin="terminal",
        initial_prompt="run long build",
        cwd=str(tmp_path),
    )

    harness = TmuxHarnessMeta(
        name=f"frago-agent-{sid}",
        session_id=sid,
        kernel="claude",
        created_epoch_secs=1000.0,
        attached_clients=0,
        pane_command="claude",
        pane_pid=100,
        pane_text="Compiling silently...",
    )

    cfg_mock = MagicMock()
    cfg_mock.idle_timeout_secs = 1800
    cfg_mock.worker_idle_timeout_secs = 300
    cfg_mock.observed_cooling_grace_secs = 120
    cfg_mock.wedged_grace_secs = 1800
    cfg_mock.wedged_min_unchanged_scans = 3
    cfg_mock.global_reclaim_enabled = True

    mock_adapter = MagicMock()
    mock_adapter.probe_turn_completion.return_value = TurnCompletionVerdict(done=False)
    mock_adapter.probe_harness_idle.return_value = HarnessIdleVerdict(
        is_terminal_idle=False,
        is_busy=True,
        has_running_subshells=False,
    )

    now_box = {"t": 10000.0}
    monkeypatch.setattr(
        "frago.server.services.harness_lifecycle_coordinator.time.time",
        lambda: now_box["t"],
    )

    with patch(
        "frago.server.services.harness_lifecycle_coordinator._collect_process_table",
        return_value=nested_table,
    ), patch(
        "frago.server.services.harness_lifecycle_coordinator.get_kernel_session_adapter",
        return_value=mock_adapter,
    ), patch.object(
        coordinator, "discover_harnesses", return_value=[harness]
    ), patch.object(
        coordinator, "_get_transcript_mtime", return_value=1000.0
    ), patch.object(
        coordinator, "reclaim_harness"
    ) as mock_reclaim, patch(
        "frago.server.services.session_watchdog._notify"
    ) as mock_notify:
        for delta in (0.0, 1000.0, 2000.0, 3000.0):
            now_box["t"] = 10000.0 + delta
            res = coordinator._scan_and_reclaim_sync(cfg_mock)
            assert res == []

        guard = coordinator.evaluate_guards(harness)
        assert guard.is_protected is True
        assert "OS Child Processes" in guard.guard_name
        mock_reclaim.assert_not_called()
        mock_notify.assert_not_called()
        assert svc.get_session(sid).lifecycle_state == "running"


def test_type3_wedged_backstop_option_a_preserves_tmux_alerts_deduped_and_unlocks_without_replay(
    coordinator: AgentHarnessLifecycleCoordinator,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """类型 3（选项 A）：真死锁保全 tmux 现场 + 写本体 error + 3600s 去重告警 + 清理旧锁解锁队列不重放。"""
    import os
    from types import SimpleNamespace

    from frago.server.services import workbench_queue
    from frago.session import async_dispatch
    from frago.session import service as session_service_mod
    from frago.session.adapters.kernel_adapters import HarnessIdleVerdict
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setenv("FRAGO_SESSION_DIR", str(tmp_path / "sessions"))
    workbench_queue.reset_runtime_state()

    store = SessionOntologyStore(
        tmp_path / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)

    sid = "wedged_sid_option_a"
    caller_sid = "caller_wait_option_a"
    svc.launch_agent_session(
        session_id=sid,
        agent_kernel_id="claude",
        origin="terminal",
        initial_prompt="wedged prompt",
        cwd=str(tmp_path),
    )

    # 准备队列现场：陈旧注入锁 + 一条在队中的后续消息（必须仅解锁后续消息，绝不重放卡死指令）
    qdir = tmp_path / "qdir"
    qdir.mkdir(parents=True)
    monkeypatch.setattr(workbench_queue, "queue_dir", lambda _s: qdir)
    workbench_queue.enqueue(
        sid,
        text="next follow-up prompt",
        prompt="next follow-up prompt",
        auto_schedule=False,
    )
    st = workbench_queue._read_queue_state(qdir)
    st.update(
        {
            "injecting_pid": os.getpid(),
            "injecting_started_at_ms": 9_000_000,
            "inflight_item_id": "item-wedged-old",
            "inflight_job_id": "disp-wedged-old",
        }
    )
    workbench_queue._write_queue_state(qdir, st)

    # 准备一条超时卡滞的孤儿 async_dispatch 单（无存活 watcher）
    old_iso = "2026-11-30T00:00:00Z"
    wedged_job = async_dispatch.AsyncDispatchJob(
        job_id="disp-wedged-orphan",
        kind="worker",
        mode="new",
        caller_session_id=caller_sid,
        caller_employee_id=None,
        caller_cwd=str(tmp_path),
        target_session_id=sid,
        target_name=sid,
        employee_id=None,
        agent="claude",
        cwd=str(tmp_path),
        prompt="wedged prompt",
        task_summary="wedged prompt",
        status="running",
        delivery_state="queued",
        created_at=old_iso,
        updated_at=old_iso,
    )
    async_dispatch.save_dispatch_job(wedged_job)

    pooled_stub = SimpleNamespace(status="busy", last_active_at=None)
    harness = TmuxHarnessMeta(
        name=f"frago-agent-{sid}",
        session_id=sid,
        kernel="claude",
        created_epoch_secs=1000.0,
        attached_clients=0,
        pane_command="claude",
        pane_pid=100,
        pane_text="Claude wedged mid-stream...",
    )

    cfg_mock = MagicMock()
    cfg_mock.idle_timeout_secs = 1800
    cfg_mock.worker_idle_timeout_secs = 300
    cfg_mock.observed_cooling_grace_secs = 120
    cfg_mock.wedged_grace_secs = 1800
    cfg_mock.wedged_min_unchanged_scans = 3
    cfg_mock.global_reclaim_enabled = True

    mock_adapter = MagicMock()
    mock_adapter.probe_turn_completion.return_value = TurnCompletionVerdict(done=False)
    mock_adapter.probe_harness_idle.return_value = HarnessIdleVerdict(
        is_terminal_idle=False,
        is_busy=True,
        has_running_subshells=False,
    )

    now_box = {"t": 1_800_000_000.0}
    monkeypatch.setattr(
        "frago.server.services.harness_lifecycle_coordinator.time.time",
        lambda: now_box["t"],
    )

    wedged_proc_table = {100: (1, "zsh", False), 200: (100, "claude", False)}
    with patch(
        "frago.server.services.harness_lifecycle_coordinator._collect_process_table",
        return_value=wedged_proc_table,
    ), patch(
        "frago.server.services.harness_lifecycle_coordinator.get_kernel_session_adapter",
        return_value=mock_adapter,
    ), patch.object(
        coordinator, "discover_harnesses", return_value=[harness]
    ), patch.object(
        coordinator, "_find_pooled_session", return_value=pooled_stub
    ), patch.object(
        coordinator, "_get_transcript_mtime", return_value=1000.0
    ), patch(
        "frago.session.async_dispatch._is_watcher_alive", return_value=False
    ), patch.object(
        coordinator, "reclaim_harness"
    ) as mock_reclaim, patch(
        "frago.server.services.session_watchdog._notify"
    ) as mock_notify, patch(
        "frago.server.services.workbench_queue.try_auto_inject"
    ) as mock_auto_inject, patch(
        "frago.server.services.callback_inbox_dispatcher.try_deliver_callback_inbox"
    ) as mock_cb_deliver:
        # 第 1 轮 (t0)
        assert coordinator._scan_and_reclaim_sync(cfg_mock) == []
        # 第 2 轮 (t0 + 900s)
        now_box["t"] += 900.0
        assert coordinator._scan_and_reclaim_sync(cfg_mock) == []
        # 第 3 轮 (t0 + 1900s >= 1800s 且 unchanged_scans == 3) -> 触发选项 A！
        now_box["t"] += 1000.0
        res3 = coordinator._scan_and_reclaim_sync(cfg_mock)
        assert len(res3) == 1
        assert res3[0]["status"] == "wedged_backstop_option_a"

        # 验证保全现场：绝不调用 reclaim_harness / kill-session
        mock_reclaim.assert_not_called()
        # 热池锁已释放
        assert pooled_stub.status == "idle"
        # 本体已写 error 且附带诊断摘要（复用既定错误通道）
        rec = svc.get_session(sid)
        assert rec is not None
        assert rec.lifecycle_state == "error"
        assert "已保全 tmux 现场" in rec.summary
        # 注入锁已清理且不把卡死指令放回队首重放
        after_st = workbench_queue._read_queue_state(qdir)
        assert "injecting_pid" not in after_st
        assert "inflight_item_id" not in after_st
        items = workbench_queue.list_queue(sid)
        assert [it["text"] for it in items] == ["next follow-up prompt"]
        mock_auto_inject.assert_called_once_with(sid)
        # 孤儿派发单收口为 permanent failed，且触发回调投递
        reaped = async_dispatch.load_dispatch_job("disp-wedged-orphan")
        assert reaped is not None
        assert reaped.status == "failed"
        assert reaped.failure_kind == "permanent"
        assert reaped.reap_reason == "orphan_watcher_dead"
        assert reaped.reap_trigger == "periodic_reconcile"
        mock_cb_deliver.assert_any_call(sid)
        mock_cb_deliver.assert_any_call(caller_sid)
        # 首次告警发送
        assert mock_notify.call_count == 1

        # 第 4 轮（+600s < 3600s）：去重抑制告警，也不重复写本体/重入队
        now_box["t"] += 600.0
        res4 = coordinator._scan_and_reclaim_sync(cfg_mock)
        assert res4[0]["status"] == "wedged_preserved_already_reconciled"
        assert mock_notify.call_count == 1
        assert mock_auto_inject.call_count == 1
        mock_reclaim.assert_not_called()

        # 第 5 轮（+3100s，累计 > 3600s）：超过 REPEAT_AFTER_S 复响一次告警
        now_box["t"] += 3100.0
        coordinator._scan_and_reclaim_sync(cfg_mock)
        assert mock_notify.call_count == 2
        assert mock_auto_inject.call_count == 1
        mock_reclaim.assert_not_called()

    workbench_queue.reset_runtime_state()


@pytest.mark.real_agent
def test_wedged_backstop_option_a_e2e_preserves_tmux_and_delivers_queue_and_callback_via_resume(
    coordinator: AgentHarnessLifecycleCoordinator,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """[P0-1] 真实隔离 tmux 端到端回归：

    严禁 mock try_auto_inject / try_deliver_callback_inbox / submit_when_idle：
    1. 选项 A 将卡死 tmux 会话重命名为取证名 frago-wedged-<sid>-<ts>（不 kill-session 完整保全现场），
       并从真实 WarmSessionPool 摘除旧句柄（不干扰其他活跃会话）；
    2. 真实 workbench_queue.try_auto_inject(sid) 沿 --resume 路径拉起新 frago-agent-<sid> 继承会话，
       _turn_finished 放行且成功投递后续排队消息（不再返回 not_now，不重放卡死指令）；
    3. 真实 callback_inbox_dispatcher.try_deliver_callback_inbox(sid_cb) 同样沿 --resume 路径
       成功将异步回执投递进新继承会话。
    """
    import json
    import os
    import shutil
    import subprocess
    import sys
    import time
    import uuid
    from datetime import UTC, datetime, timedelta
    from pathlib import Path

    if shutil.which("tmux") is None:
        pytest.skip("tmux not installed")

    monkeypatch.setenv("FRAGO_TEST_REAL_STAGE", "1")

    # 本 E2E 测试通过假 claude 可执行脚本验证 wedged tmux 恢复链，临时解除禁用总闸并注册 CLAUDE_DRIVER
    import frago.ontology.runtime as ont_runtime
    from frago.agent_driver import driver as drv_mod
    from frago.agent_driver.drivers.claude import CLAUDE_DRIVER

    monkeypatch.setattr(ont_runtime, "DISABLED_AGENT_KERNELS", frozenset())
    monkeypatch.setitem(drv_mod._REGISTRY, "claude", CLAUDE_DRIVER)

    from frago.agent_driver import tmux_session as tmux_session_mod
    from frago.agent_driver.pool import WarmSessionPool
    from frago.server.services import (
        harness_lifecycle_coordinator as coord_mod,
    )
    from frago.server.services import (
        ui_session_runner as usr_mod,
    )
    from frago.server.services import (
        workbench_queue,
    )
    from frago.session import (
        async_dispatch,
        claude_sessions,
        transcript_completion,
    )
    from frago.session import (
        service as session_service_mod,
    )
    from frago.session.monitor import encode_project_path
    from frago.session.service import SessionOntologyService
    from frago.session.store import SessionOntologyStore

    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True)
    projects_dir = home_dir / ".claude" / "projects"
    projects_dir.mkdir(parents=True)
    work_dir = tmp_path / "work"
    work_dir.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)

    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
    monkeypatch.setenv("FRAGO_SESSION_DIR", str(tmp_path / "sessions"))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(claude_sessions, "CLAUDE_PROJECTS_DIR", projects_dir)
    monkeypatch.setattr(transcript_completion, "CLAUDE_PROJECTS_DIR", projects_dir)
    workbench_queue.reset_runtime_state()

    launches_log = tmp_path / "launches.jsonl"
    prompts_log = tmp_path / "prompts.jsonl"
    proj_sub = projects_dir / encode_project_path(str(work_dir))
    proj_sub.mkdir(parents=True, exist_ok=True)

    fake_claude = bin_dir / "claude"
    fake_claude.write_text(
        f"#!{sys.executable}\n"
        "import json, sys, uuid\n"
        "from datetime import UTC, datetime\n"
        "from pathlib import Path\n"
        f"launches = Path({str(launches_log)!r})\n"
        f"prompts = Path({str(prompts_log)!r})\n"
        f"proj_dir = Path({str(proj_sub)!r})\n"
        "argv = sys.argv[1:]\n"
        "sid = ''\n"
        "for flag in ('--resume', '--session-id'):\n"
        "    if flag in argv:\n"
        "        idx = argv.index(flag)\n"
        "        if idx + 1 < len(argv):\n"
        "            sid = argv[idx + 1]\n"
        "            break\n"
        "with launches.open('a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'sid': sid, 'argv': argv}) + '\\n')\n"
        "def _record_prompt(raw_line: str) -> None:\n"
        "    import re\n"
        "    resolved = raw_line\n"
        "    m = re.search(r'<frago-prompt-file\\s+path=\"([^\"]+)\">', raw_line)\n"
        "    if m and Path(m.group(1)).is_file():\n"
        "        resolved = Path(m.group(1)).read_text(encoding='utf-8')\n"
        "    with prompts.open('a', encoding='utf-8') as f:\n"
        "        f.write(json.dumps({'sid': sid, 'line': resolved}) + '\\n')\n"
        "    if sid:\n"
        "        tf = proj_dir / f'{sid}.jsonl'\n"
        "        rec = {\n"
        "            'type': 'user',\n"
        "            'uuid': str(uuid.uuid4()),\n"
        "            'timestamp': datetime.now(UTC).isoformat(),\n"
        "            'message': {'role': 'user', 'content': resolved},\n"
        "        }\n"
        "        with tf.open('a', encoding='utf-8') as tfh:\n"
        "            tfh.write(json.dumps(rec, ensure_ascii=False) + '\\n')\n"
        "print('────────────────────────', flush=True)\n"
        "print('❯ ', flush=True)\n"
        "print('────────────────────────', flush=True)\n"
        "if '--' in argv:\n"
        "    dd = argv.index('--')\n"
        "    if dd + 1 < len(argv) and argv[dd + 1].strip():\n"
        "        _record_prompt(argv[dd + 1])\n"
        "        print(f'ECHO:{argv[dd + 1]}', flush=True)\n"
        "        print('❯ ', flush=True)\n"
        "for raw in sys.stdin:\n"
        "    line = raw.rstrip('\\r\\n')\n"
        "    if not line.strip():\n"
        "        continue\n"
        "    _record_prompt(line)\n"
        "    print(f'ECHO:{line}', flush=True)\n"
        "    print('❯ ', flush=True)\n",
        encoding="utf-8",
    )
    fake_claude.chmod(0o755)

    sock_name = f"frago-test-opt-a-{uuid.uuid4().hex[:10]}"

    def iso_tmux_runner(argv: list[str]) -> str:
        cmd = ["tmux", "-L", sock_name, *argv[1:]]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        )
        return proc.stdout

    def iso_tmux_override(*args: str) -> str:
        return iso_tmux_runner(["tmux", *args]).strip()

    monkeypatch.setattr(tmux_session_mod, "_default_runner", iso_tmux_runner)
    monkeypatch.setattr(coord_mod, "_tmux_executor_override", iso_tmux_override)

    store = SessionOntologyStore(
        tmp_path / "session-ontology-store.json",
        legacy_ledger_path=tmp_path / "agent-launches.json",
    )
    svc = SessionOntologyService(store=store)
    monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)

    real_pool = WarmSessionPool(runner=iso_tmux_runner, default_env={"FRAGO_SURFACE": "webui"})
    real_runner = usr_mod.UiSessionRunner(pool=real_pool, cwd=str(work_dir))
    monkeypatch.setattr(usr_mod, "get_runner", lambda: real_runner)

    sid_queue = str(uuid.uuid4())
    sid_cb = str(uuid.uuid4())
    sid_other = str(uuid.uuid4())

    def _seed_wedged_transcript(sid_val: str, prompt_text: str) -> Path:
        tf = proj_sub / f"{sid_val}.jsonl"
        old_ts = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        tf.write_text(
            json.dumps(
                {
                    "type": "user",
                    "uuid": str(uuid.uuid4()),
                    "timestamp": old_ts,
                    "message": {"role": "user", "content": prompt_text},
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        os.utime(tf, (time.time() - 3600.0, time.time() - 3600.0))
        return tf

    _seed_wedged_transcript(sid_queue, "wedged command queue")
    _seed_wedged_transcript(sid_cb, "wedged command callback")

    svc.launch_agent_session(
        session_id=sid_queue,
        agent_kernel_id="claude",
        origin="web",
        initial_prompt="wedged command queue",
        cwd=str(work_dir),
    )
    svc.launch_agent_session(
        session_id=sid_cb,
        agent_kernel_id="claude",
        origin="web",
        initial_prompt="wedged command callback",
        cwd=str(work_dir),
    )

    # 准备队列现场：陈旧注入锁 + 排队中的后续消息
    workbench_queue.enqueue(
        sid_queue,
        text="follow-up-after-wedge",
        prompt="follow-up-after-wedge",
        cwd=str(work_dir),
        auto_schedule=False,
    )
    qdir = workbench_queue.queue_dir(sid_queue)
    st = workbench_queue._read_queue_state(qdir)
    st.update(
        {
            "injecting_pid": os.getpid(),
            "injecting_started_at_ms": 9_000_000,
            "inflight_item_id": "item-wedged-old",
        }
    )
    workbench_queue._write_queue_state(qdir, st)

    # 准备 CallbackInbox 现场（已完成、超过 3s 防抖窗口的异步回执）
    finished_iso = (datetime.now(UTC) - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
    cb_job = async_dispatch.AsyncDispatchJob(
        job_id="job-cb-opt-a-1",
        kind="worker",
        mode="new",
        caller_session_id=sid_cb,
        caller_employee_id=None,
        caller_cwd=str(work_dir),
        target_session_id=str(uuid.uuid4()),
        target_name="worker-done",
        employee_id=None,
        agent="claude",
        cwd=str(work_dir),
        prompt="sub task",
        task_summary="sub task",
        status="delivering",
        delivery_state="queued",
        worker_finished_at=finished_iso,
        output="CALLBACK_RESULT_OK",
        created_at=finished_iso,
        updated_at=finished_iso,
    )
    async_dispatch.save_dispatch_job(cb_job)

    try:
        # 1) 在隔离 tmux server 中起两个真实"卡死进程"和一个正常活跃会话（sid_other）
        wedged_script = (
            "import sys, time; "
            "print('Claude wedged mid-stream...', flush=True); "
            "time.sleep(300)"
        )
        for wsid in (sid_queue, sid_cb):
            tname = tmux_session_mod.tmux_name_for(wsid)
            iso_tmux_runner(
                [
                    "tmux",
                    "new-session",
                    "-d",
                    "-s",
                    tname,
                    "-c",
                    str(work_dir),
                    f"exec {sys.executable} -c {wedged_script!r}",
                ]
            )
            # 注入真实池内旧句柄（模拟正在跑的卡死会话）
            from frago.agent_driver.driver import load_driver
            from frago.agent_driver.tmux_session import TmuxAgentSession

            old_handle = TmuxAgentSession(
                driver=load_driver("claude"),
                session_id=wsid,
                cwd=str(work_dir),
                runner=iso_tmux_runner,
                tmux_name=tname,
            )
            old_handle.status = "busy"
            real_pool._sessions[wsid] = old_handle

        other_sess = real_pool.acquire("claude", sid_other, str(work_dir), native_session_id=True)
        assert other_sess.status == "ready"
        # 模拟另一场会话当前正在执行任务，确保选项 A 与本轮扫描均不得干扰或摘除它
        other_sess.status = "busy"

        # 确认 pane 输出就位
        for wsid in (sid_queue, sid_cb):
            tname = tmux_session_mod.tmux_name_for(wsid)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if "Claude wedged mid-stream" in iso_tmux_runner(
                    ["tmux", "capture-pane", "-p", "-t", tname]
                ):
                    break
                time.sleep(0.05)

        cfg_mock = MagicMock()
        cfg_mock.idle_timeout_secs = 1800
        cfg_mock.worker_idle_timeout_secs = 300
        cfg_mock.observed_cooling_grace_secs = 120
        cfg_mock.wedged_grace_secs = 1800
        cfg_mock.wedged_min_unchanged_scans = 3
        cfg_mock.global_reclaim_enabled = True

        now_box = {"t": time.time()}
        monkeypatch.setattr(
            "frago.server.services.harness_lifecycle_coordinator.time.time",
            lambda: now_box["t"],
        )

        # 不 mock try_auto_inject / try_deliver_callback_inbox / submit_when_idle / discover_harnesses！
        with patch("frago.server.services.session_watchdog._notify"):
            # 第 1~2 轮积累不变扫描次数与静默时间；sid_other 保持近期活跃心跳
            other_sess.last_active_at = datetime.fromtimestamp(now_box["t"], tz=UTC)
            assert coordinator._scan_and_reclaim_sync(cfg_mock) == []
            now_box["t"] += 950.0
            other_sess.last_active_at = datetime.fromtimestamp(now_box["t"], tz=UTC)
            assert coordinator._scan_and_reclaim_sync(cfg_mock) == []
            now_box["t"] += 950.0
            other_sess.last_active_at = datetime.fromtimestamp(now_box["t"], tz=UTC)
            # 第 3 轮：触发选项 A！
            res3 = coordinator._scan_and_reclaim_sync(cfg_mock)

        by_sid = {item["session_id"]: item for item in res3}
        assert by_sid[sid_queue]["status"] == "wedged_backstop_option_a"
        assert by_sid[sid_cb]["status"] == "wedged_backstop_option_a"

        forensic_q = by_sid[sid_queue]["forensic_tmux"]
        forensic_cb = by_sid[sid_cb]["forensic_tmux"]
        assert forensic_q.startswith(f"frago-wedged-{sid_queue}-")
        assert forensic_cb.startswith(f"frago-wedged-{sid_cb}-")

        # 2) 验证旧 tmux 现场未被 kill，已重命名保全且内容可读
        live_tmux_names = iso_tmux_runner(
            ["tmux", "list-sessions", "-F", "#{session_name}"]
        ).splitlines()
        assert forensic_q in live_tmux_names
        assert forensic_cb in live_tmux_names
        assert "Claude wedged mid-stream..." in iso_tmux_runner(
            ["tmux", "capture-pane", "-p", "-t", forensic_q]
        )
        assert "Claude wedged mid-stream..." in iso_tmux_runner(
            ["tmux", "capture-pane", "-p", "-t", forensic_cb]
        )

        # 3) 验证池内其他活跃会话完全不受影响
        assert real_pool.peek(sid_other) is other_sess

        # 4) 等待真实 try_auto_inject(sid_queue) 后台线程与 try_deliver_callback_inbox(sid_cb) 彻底收尾
        deadline = time.monotonic() + 20.0
        delivered_lines: list[dict[str, str]] = []
        cb_after = None
        while time.monotonic() < deadline:
            if prompts_log.exists():
                delivered_lines = [
                    json.loads(ln)
                    for ln in prompts_log.read_text(encoding="utf-8").splitlines()
                    if ln.strip()
                ]
            has_q = any(
                d["sid"] == sid_queue and "follow-up-after-wedge" in d["line"]
                for d in delivered_lines
            )
            has_cb = any(
                d["sid"] == sid_cb and "job-cb-opt-a-1" in d["line"]
                for d in delivered_lines
            )
            q_state = workbench_queue._read_queue_state(qdir)
            q_done = (
                sid_queue not in workbench_queue._injecting_sessions
                and "inflight_item_id" not in q_state
                and bool(q_state.get("delivered_items"))
            )
            cb_after = async_dispatch.load_dispatch_job("job-cb-opt-a-1")
            if (
                has_q
                and has_cb
                and q_done
                and workbench_queue.list_queue(sid_queue) == []
                and cb_after is not None
                and cb_after.delivery_state == "delivered"
            ):
                break
            time.sleep(0.1)

        assert any(
            d["sid"] == sid_queue and "follow-up-after-wedge" in d["line"]
            for d in delivered_lines
        ), f"排队后续消息未送达新继承会话，已收={delivered_lines}"
        assert not any(
            "wedged command" in d["line"] for d in delivered_lines
        ), "绝不允许重放卡死指令"
        assert workbench_queue.list_queue(sid_queue) == []

        assert any(
            d["sid"] == sid_cb and "job-cb-opt-a-1" in d["line"]
            for d in delivered_lines
        ), f"异步回执未送达新继承会话，已收={delivered_lines}"
        cb_after = async_dispatch.load_dispatch_job("job-cb-opt-a-1")
        assert cb_after is not None and cb_after.delivery_state == "delivered"

        # 5) 核实新拉起的 tmux 会话走了 --resume 路径
        launch_records = [
            json.loads(ln)
            for ln in launches_log.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        assert any(r["sid"] == sid_queue and "--resume" in r["argv"] for r in launch_records)
        assert any(r["sid"] == sid_cb and "--resume" in r["argv"] for r in launch_records)
        assert real_pool.peek(sid_queue) is not None
        assert real_pool.peek(sid_cb) is not None
    finally:
        real_pool.shutdown()
        workbench_queue.reset_runtime_state()
        subprocess.run(
            ["tmux", "-L", sock_name, "kill-server"],
            capture_output=True,
            check=False,
        )


def test_reap_expired_wedged_forensic_sessions_respects_ttl_and_attached():
    """frago-wedged-* 超过 TTL 且无人附着时逐条关闭；未超期或有人附着时保留。"""
    coordinator = AgentHarnessLifecycleCoordinator()
    now = 1_800_000_000.0
    expired_ts = int(now - 90_000)  # > 86400s
    fresh_ts = int(now - 3_600)  # < 86400s
    attached_ts = int(now - 100_000)  # > 86400s 但有人附着

    expired_name = f"frago-wedged-11111111-1111-1111-1111-111111111111-{expired_ts}"
    fresh_name = f"frago-wedged-22222222-2222-2222-2222-222222222222-{fresh_ts}"
    attached_name = f"frago-wedged-33333333-3333-3333-3333-333333333333-{attached_ts}"
    active_name = "frago-agent-44444444-4444-4444-4444-444444444444"

    tmux_listing = "\n".join(
        [
            f"{expired_name} {expired_ts - 600} 0",
            f"{fresh_name} {fresh_ts - 600} 0",
            f"{attached_name} {attached_ts - 600} 1",
            f"{active_name} {expired_ts - 600} 0",
        ]
    )
    killed_targets: list[str] = []

    def _fake_checked(*args: str):
        if args[:2] == ("kill-session", "-t"):
            killed_targets.append(args[2])
            return True, ""
        return False, ""

    with (
        patch(
            "frago.server.services.harness_lifecycle_coordinator._run_tmux",
            return_value=tmux_listing,
        ),
        patch(
            "frago.server.services.harness_lifecycle_coordinator._run_tmux_checked",
            side_effect=_fake_checked,
        ),
    ):
        reaped = coordinator._reap_expired_wedged_forensic_sessions(
            now=now,
            ttl_secs=86400.0,
        )

    assert killed_targets == [expired_name]
    assert len(reaped) == 1
    assert reaped[0]["harness"] == expired_name
    assert reaped[0]["status"] == "wedged_forensic_expired_reaped"

    # ttl_secs <= 0 时禁用清理
    assert (
        coordinator._reap_expired_wedged_forensic_sessions(now=now, ttl_secs=0.0)
        == []
    )





def test_blocking_tui_prompt_triggers_fast_wedged_window_90_to_120s(monkeypatch):
    """无人工附着会话命中确定性阻塞 TUI 提示（Grant requested permission? / Interrupted ...）时，
    快检窗口缩短至 90–120s（默认 105s），无需干等 1800s；60s 时不误判。"""
    from frago.server.services import harness_lifecycle_coordinator as hlc

    coord = hlc.AgentHarnessLifecycleCoordinator()
    base = 1_798_900_000.0
    harness = hlc.TmuxHarnessMeta(
        name="frago-agent-fast-wedge",
        session_id="sid-fast-wedge",
        kernel="agy",
        created_epoch_secs=base - 115.0,
        attached_clients=0,
        pane_command="agy",
        pane_pid=None,
        pane_text="Reason: # browser-search\ntool:search_web\nGrant requested permission?\n> 1. Yes, grant permission",
    )
    cfg = MagicMock()
    cfg.wedged_grace_secs = 1800
    cfg.wedged_min_unchanged_scans = 3
    cfg.wedged_blocking_prompt_grace_secs = 105.0

    monkeypatch.setattr(coord, "_compute_latest_activity_anchor", lambda _h: base - 115.0)
    monkeypatch.setattr(coord, "_has_active_child_processes", lambda _h: False)
    monkeypatch.setattr(coord, "_has_alive_dispatch_watcher", lambda _s: False)
    monkeypatch.setattr(coord, "_find_pooled_session", lambda _s: None)
    monkeypatch.setattr(coord, "_detach_pooled_session", lambda _s: False)
    monkeypatch.setattr(coord, "_preserve_wedged_tmux_scene", lambda h, now: f"frago-wedged-{h.session_id}-{int(now)}")

    with (
        patch("frago.session.service.get_default_session_service"),
        patch("frago.server.services.workbench_queue.clear_wedged_inject_state"),
        patch("frago.server.services.workbench_queue.list_queue", return_value=[]),
        patch("frago.server.services.callback_inbox_dispatcher.try_deliver_callback_inbox"),
        patch("frago.server.services.session_watchdog._notify"),
    ):
        # 60s (< 105s) must not trigger
        assert (
            coord._evaluate_and_handle_wedged_backstop(
                harness,
                now=base - 55.0,
                cfg=cfg,
                completion_done=False,
                idle_verdict=None,
                unchanged_scans=3,
                first_hash_ts=base - 115.0,
            )
            is None
        )
        # 115s (>= 105s) triggers fast backstop
        res = coord._evaluate_and_handle_wedged_backstop(
            harness,
            now=base,
            cfg=cfg,
            completion_done=False,
            idle_verdict=None,
            unchanged_scans=3,
            first_hash_ts=base - 115.0,
        )
        assert res is not None
        assert res["status"] == "wedged_backstop_option_a"
        assert res["blocking_prompt"] == "grant_requested_permission"
        assert res["grace_secs"] == 105.0


def test_inspect_wedged_forensic_sessions_marks_recovered_after_wedged(monkeypatch):
    """取证巡检输出须对照本体状态标明 recovered_after_wedged。"""
    from frago.server.services import harness_lifecycle_coordinator as hlc

    coord = hlc.AgentHarnessLifecycleCoordinator()
    wedged_ts = 1_798_805_980
    tmux_lines = "\n".join(
        [
            f"frago-wedged-sid-rec-{wedged_ts} {wedged_ts} 0",
            f"frago-wedged-sid-err-{wedged_ts} {wedged_ts} 0",
        ]
    )
    monkeypatch.setattr(hlc, "_run_tmux", lambda *_a: tmux_lines)

    rec_completed = MagicMock(lifecycle_state="completed", updated_at=wedged_ts + 782)
    rec_error = MagicMock(lifecycle_state="error", updated_at=wedged_ts + 10)
    fake_svc = MagicMock()
    fake_svc.get_session.side_effect = lambda sid: (
        rec_completed if sid == "sid-rec" else rec_error
    )

    with patch("frago.session.service.get_default_session_service", return_value=fake_svc):
        rows = coord.inspect_wedged_forensic_sessions(now=wedged_ts + 1000)

    by_sid = {r["session_id"]: r for r in rows}
    assert by_sid["sid-rec"]["recovered_after_wedged"] is True
    assert by_sid["sid-rec"]["status"] == "recovered_after_wedged"
    assert by_sid["sid-err"]["recovered_after_wedged"] is False
    assert by_sid["sid-err"]["status"] == "wedged_forensic_preserved"
