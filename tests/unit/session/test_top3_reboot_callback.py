"""Unit tests for Top-3 (PM-RELEASE-20261229-TOP3-REBOOT-CALLBACK-1).

Covers all 4 root causes and acceptance criteria:
1. Host cold-reboot detection (host_boot_epoch change + recent boot uptime < 300s)
   vs normal server restart (5s buffer), 90s warmup hold, and 1 cold caller / 5s stagger.
2. Callback circuit-breaker downtime stripping (12-min offline + 19s post-boot cold failure
   MUST NOT trip permanently), 8-step >60 min backoff, exit_code=0 24h salvage +
   hook_piggyback ride-along + 4-layer idempotent zero-duplicate delivery.
3. Pre-submit hard block on worker/resume targeting employee-owned sessions (CLI +
   dispatch_worker_turn_async) AND _run_worker_turn_sync identity-confusion fix inside
   FRAGO_ASYNC_DISPATCH_CHILD=1.
4. delivering/running cross-restart server adoption (adopt_orphan_dispatch_watcher;
   NEVER reaped after 4h while caller reachable) + 120s fake-busy secondary verification
   & dead-PID injecting lock recovery + ontology 4-gate checks.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from frago.ontology import (
    CALLBACK_WATCHER_OWNERSHIP_STATES,
    OntologyIntrospector,
    build_adopt_orphan_dispatch_watcher_contract,
    build_validate_worker_resume_target_boundary_contract,
)
from frago.server.services import callback_inbox_dispatcher, workbench_queue
from frago.session import async_dispatch, boot_ledger
from frago.session.service import SessionOntologyService
from frago.session.store import SessionOntologyRecord, SessionOntologyStore


def _iso_ago(seconds: float) -> str:
    return datetime.fromtimestamp(time.time() - seconds, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def _isolate_top3_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    home = tmp_path / "frago_home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRAGO_HOME", str(home))
    monkeypatch.setenv("FRAGO_SESSION_DIR", str(home / "sessions"))
    monkeypatch.setattr("frago.session.boot_ledger.frago_home", lambda: home)
    monkeypatch.setattr("frago.session.async_dispatch.frago_home", lambda: home)
    monkeypatch.setenv("FRAGO_ASYNC_DISPATCH_NO_SERVER", "1")
    boot_ledger.reset_boot_state()
    boot_ledger.set_host_boot_epoch_override(None)
    callback_inbox_dispatcher.reset_cold_caller_stagger_for_test()
    yield home
    boot_ledger.reset_boot_state()
    boot_ledger.set_host_boot_epoch_override(None)
    callback_inbox_dispatcher.reset_cold_caller_stagger_for_test()


def _make_isolated_onto_service(tmp_path: Path) -> SessionOntologyService:
    db_path = tmp_path / "workbench" / "session-ontology.db"
    store = SessionOntologyStore(store_path=db_path)
    return SessionOntologyService(store=store)


def _make_job(
    job_id: str = "disp-test-1",
    *,
    caller_session_id: str = "caller-1",
    target_session_id: str = "target-1",
    status: str = "delivering",
    delivery_state: str = "queued",
    exit_code: int = 0,
    **kwargs: Any,
) -> async_dispatch.AsyncDispatchJob:
    job = async_dispatch.AsyncDispatchJob(
        job_id=job_id,
        kind=kwargs.pop("kind", "employee"),
        mode=kwargs.pop("mode", "invoke"),
        caller_session_id=caller_session_id,
        caller_employee_id=kwargs.pop("caller_employee_id", "frago-pm"),
        caller_cwd=kwargs.pop("caller_cwd", "/tmp"),
        target_session_id=target_session_id,
        target_name=target_session_id,
        employee_id=kwargs.pop("employee_id", "frago-developer"),
        agent=kwargs.pop("agent", "agy"),
        cwd=kwargs.pop("cwd", "/tmp"),
        prompt=kwargs.pop("prompt", "run audit"),
        task_summary=kwargs.pop("task_summary", "audit task"),
        status=status,
        delivery_state=delivery_state,
        exit_code=exit_code,
        output=kwargs.pop("output", "Audit completed cleanly."),
        worker_finished_at=kwargs.pop("worker_finished_at", _iso_ago(10)),
        execution_completed_at=kwargs.pop("execution_completed_at", _iso_ago(10)),
        **kwargs,
    )
    async_dispatch.save_dispatch_job(job)
    return job


# ---------------------------------------------------------------------------
# 1. Ontology alignment checks
# ---------------------------------------------------------------------------


def test_top3_ontology_classes_and_contracts_registered() -> None:
    insp = OntologyIntrospector()
    assert insp.validate_schema_integrity() == []
    assert insp.schema["ontology_version"] == "1.10.0"

    cls_spec = insp.get_domain_class("CallbackWatcherOwnershipState")
    assert cls_spec is not None
    assert cls_spec["rigidity"] == "~R"
    assert cls_spec["bearer_type"] == "CallbackDeliveryProcess"
    assert tuple(cls_spec["allowed_values"]) == CALLBACK_WATCHER_OWNERSHIP_STATES

    c_adopt = build_adopt_orphan_dispatch_watcher_contract(insp)
    assert c_adopt.norm_id == "adopt_orphan_dispatch_watcher"
    c_val = build_validate_worker_resume_target_boundary_contract(insp)
    assert c_val.norm_id == "validate_worker_resume_target_boundary"


# ---------------------------------------------------------------------------
# 2. Root Cause 1: Cold-reboot detection, 90s warmup & 1/5s cold-caller stagger
# ---------------------------------------------------------------------------


def test_boot_ledger_distinguishes_cold_reboot_from_normal_restart(tmp_path: Path) -> None:
    ledger = tmp_path / "server-boot-ledger.json"
    t0 = 1_800_000_000.0
    old_boot = t0 - 7200.0  # host booted 2 hours ago

    # First boot with uptime=2h -> normal startup (5s warmup)
    s1 = boot_ledger.record_server_boot_and_detect_cold_reboot(
        server_boot_id="srv-1",
        now_ts=t0,
        boot_epoch=old_boot,
        ledger_path=ledger,
    )
    assert s1["is_cold_reboot"] is False
    assert s1["warmup_seconds"] == 5.0
    assert boot_ledger.get_callback_warmup_remaining_s(now_ts=t0 + 2.0) == pytest.approx(3.0, abs=0.1)
    assert boot_ledger.get_callback_warmup_remaining_s(now_ts=t0 + 6.0) == 0.0

    # Normal server restart on same host boot epoch -> still 5s warmup
    s2 = boot_ledger.record_server_boot_and_detect_cold_reboot(
        server_boot_id="srv-2",
        now_ts=t0 + 100.0,
        boot_epoch=old_boot,
        ledger_path=ledger,
    )
    assert s2["is_cold_reboot"] is False
    assert s2["warmup_seconds"] == 5.0

    # Host cold reboot (12 minutes offline, boot_epoch jumped forward!) -> 90s warmup
    t_reboot = t0 + 100.0 + 720.0
    new_boot = t_reboot - 19.0  # 19s after OS boot
    s3 = boot_ledger.record_server_boot_and_detect_cold_reboot(
        server_boot_id="srv-3",
        now_ts=t_reboot,
        boot_epoch=new_boot,
        ledger_path=ledger,
    )
    assert s3["is_cold_reboot"] is True
    assert s3["boot_epoch_changed"] is True
    assert s3["host_recently_booted"] is True
    assert s3["warmup_seconds"] == 90.0
    assert boot_ledger.get_callback_warmup_remaining_s(now_ts=t_reboot + 19.0) == pytest.approx(71.0, abs=0.1)
    assert boot_ledger.is_in_post_reboot_recovery_window(now_ts=t_reboot + 120.0) is True
    assert boot_ledger.get_callback_warmup_remaining_s(now_ts=t_reboot + 95.0) == 0.0


def test_patrol_honors_90s_warmup_and_staggers_cold_callers_1_per_5s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = tmp_path / "server-boot-ledger.json"
    t0 = 1_800_000_000.0
    boot_ledger.record_server_boot_and_detect_cold_reboot(
        server_boot_id="srv-reboot",
        now_ts=t0,
        boot_epoch=t0 - 15.0,  # freshly booted -> 90s warmup
        ledger_path=ledger,
    )

    for idx in (1, 2, 3):
        cid = f"cold-caller-{idx}"
        _make_job(f"disp-cold-{idx}", caller_session_id=cid, target_session_id=f"tgt-{idx}")
        async_dispatch.register_active_callback_caller(cid)

    delivered_calls: list[str] = []

    def _fake_deliver(sid: str, **_k: Any) -> dict[str, Any]:
        delivered_calls.append(sid)
        return {"delivered": True, "reason": "delivered", "delivered_job_ids": [], "count": 1}

    monkeypatch.setattr(callback_inbox_dispatcher, "try_deliver_callback_inbox", _fake_deliver)
    monkeypatch.setattr(async_dispatch, "_is_resident_interactive_alive", lambda _sid: False)

    # Inside 90s warmup (t0 + 20s): ZERO callers woken!
    assert callback_inbox_dispatcher.patrol_callback_inboxes(now_ts=t0 + 20.0, now_mono=100.0) == []
    assert delivered_calls == []

    # After warmup (t0 + 95s): cold-caller stagger wakes AT MOST 1 cold caller in 5s window
    res1 = callback_inbox_dispatcher.patrol_callback_inboxes(now_ts=t0 + 95.0, now_mono=200.0)
    assert res1 == ["cold-caller-1"]

    # 2 seconds later (< 5s stagger): still throttled
    res2 = callback_inbox_dispatcher.patrol_callback_inboxes(now_ts=t0 + 97.0, now_mono=202.0)
    assert res2 == []

    # 5.5 seconds later (>= 5s stagger): wakes next cold caller
    res3 = callback_inbox_dispatcher.patrol_callback_inboxes(now_ts=t0 + 101.0, now_mono=205.5)
    assert len(res3) == 1


# ---------------------------------------------------------------------------
# 3. Root Cause 2: Downtime-stripped circuit breaker, 8-step 60-min backoff,
#    exit_code=0 24h salvage, hook_piggyback & 4-layer zero-dup idempotency
# ---------------------------------------------------------------------------


def test_circuit_breaker_strips_12min_offline_downtime_and_protects_exit_code_0(
    tmp_path: Path,
) -> None:
    # Verify 8-step backoff schedule covers >60 minutes (3825s)
    assert len(async_dispatch.CALLBACK_DELIVERY_BACKOFF_SECONDS) == 8
    assert sum(async_dispatch.CALLBACK_DELIVERY_BACKOFF_SECONDS) >= 3600
    assert async_dispatch.CALLBACK_TRANSIENT_MAX_ATTEMPTS == 8

    # Job finished 12 minutes ago (720s) on OLD host boot epoch, already had 1 attempt before shutdown
    old_boot = 1_799_990_000.0
    new_boot = 1_799_999_980.0
    boot_ledger.set_host_boot_epoch_override(new_boot)
    boot_ledger.record_server_boot_and_detect_cold_reboot(
        server_boot_id="srv-after-reboot",
        now_ts=new_boot + 19.0,
        boot_epoch=new_boot,
        ledger_path=tmp_path / "boot.json",
    )

    job = _make_job(
        "disp-reboot-cb",
        caller_session_id="caller-cb",
        status="delivering",
        delivery_state="delivering",
        exit_code=0,
        delivery_attempts=1,
        worker_finished_at=_iso_ago(720.0),
        execution_completed_at=_iso_ago(720.0),
        last_attempt_host_boot_epoch=old_boot,
    )

    # First post-reboot cold-start failure at 19s after boot MUST NOT permanently trip!
    async_dispatch.finalize_claimed_callbacks(
        "caller-cb",
        [job],
        success=False,
        reason="Target session did not accept callback batch (cold start proxy 503)",
    )
    after_1 = async_dispatch.load_dispatch_job("disp-reboot-cb")
    assert after_1 is not None
    assert after_1.delivery_state == "queued"
    assert after_1.status == "delivering"
    assert after_1.delivery_failure_kind == "transient"
    assert after_1.active_retry_window_started_at is not None
    assert after_1.last_attempt_host_boot_epoch == new_boot
    assert after_1.next_retry_at is not None

    # Exhaust all 8 transient attempts -> delivery_state='failed' with failure_kind='transient',
    # AND exit_code == 0 job.status MUST stay 'delivering' (NOT permanently overwritten to 'failed'!)
    for _ in range(7):
        cur = async_dispatch.load_dispatch_job("disp-reboot-cb")
        assert cur is not None
        async_dispatch.record_callback_delivery_outcome(
            "disp-reboot-cb",
            from_state="queued",
            to_state="delivering",
            prior_delivery_state="queued",
        )
        cur = async_dispatch.load_dispatch_job("disp-reboot-cb")
        assert cur is not None
        async_dispatch.finalize_claimed_callbacks(
            "caller-cb",
            [cur],
            success=False,
            reason="Target session did not accept callback batch",
        )

    exhausted = async_dispatch.load_dispatch_job("disp-reboot-cb")
    assert exhausted is not None
    assert exhausted.delivery_state == "failed"
    assert exhausted.delivery_failure_kind == "transient"
    assert exhausted.status == "delivering"  # protected!

    # Orphan reconcile MUST NOT finalize transient-failed exit_code=0 job within 24h!
    rec_summary = async_dispatch.reconcile_callback_ledger_and_orphans(trigger="periodic_reconcile")
    assert "disp-reboot-cb" not in rec_summary["finalized_exhausted"]
    still_protected = async_dispatch.load_dispatch_job("disp-reboot-cb")
    assert still_protected is not None
    assert still_protected.status == "delivering"

    # Cross-reboot salvage (reconcile_recoverable_callback_deliveries) recovers it failed -> queued!
    next_boot = new_boot + 600.0
    boot_ledger.set_host_boot_epoch_override(next_boot)
    salvage_summary = async_dispatch.reconcile_recoverable_callback_deliveries()
    assert "disp-reboot-cb" in salvage_summary["requeued_from_failed"]
    salvaged = async_dispatch.load_dispatch_job("disp-reboot-cb")
    assert salvaged is not None
    assert salvaged.delivery_state == "queued"
    assert salvaged.delivery_attempts == 0
    assert salvaged.reboot_salvage_count == 1
    assert salvaged.watcher_ownership == "server_adopted"


def test_hook_piggyback_salvages_transient_failed_exit_code_0_and_dedupes_idempotently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = _make_job(
        "disp-piggy-1",
        caller_session_id="caller-piggy",
        status="delivering",
        delivery_state="failed",
        delivery_failure_kind="transient",
        failure_kind="transient",
        delivery_attempts=8,
        exit_code=0,
        delivery_error="Callback circuit breaker tripped (transient, attempts=8)",
    )
    async_dispatch.register_active_callback_caller("caller-piggy")

    # hook_piggyback ride-along rescues failed(transient, exit_code=0) -> queued -> delivering!
    claimed = async_dispatch.claim_ready_callbacks_for_session(
        "caller-piggy",
        delivery_channel="hook_piggyback",
    )
    assert [j.job_id for j in claimed] == ["disp-piggy-1"]
    assert claimed[0].delivery_state == "delivering"

    # Second concurrent claim attempt gets empty list (Layer 1 lock + delivering state)
    assert (
        async_dispatch.claim_ready_callbacks_for_session(
            "caller-piggy",
            delivery_channel="hook_piggyback",
        )
        == []
    )

    # Layer 2/3 history dedup: if history already contains <frago-async-callback job_id="disp-piggy-1">,
    # try_deliver_callback_inbox MUST dedupe without sending twice!
    fake_records = [
        SimpleNamespace(
            kind="user.say",
            payload={"text": '<frago-async-callback job_id="disp-piggy-1">done</frago-async-callback>'},
        )
    ]
    assert callback_inbox_dispatcher._is_callback_already_in_history(
        "caller-piggy", "disp-piggy-1", records=fake_records
    )

    # Mark delivered cleanly
    async_dispatch.finalize_claimed_callbacks("caller-piggy", claimed, success=True)
    done = async_dispatch.load_dispatch_job("disp-piggy-1")
    assert done is not None
    assert done.delivery_state == "delivered"
    assert done.status == "completed"


# ---------------------------------------------------------------------------
# 4. Root Cause 3: Pre-submit hard block on worker/resume targeting employee
#    session + _run_worker_turn_sync identity-confusion fix
# ---------------------------------------------------------------------------


def test_worker_resume_pre_submit_blocks_employee_owned_session_without_creating_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    onto = _make_isolated_onto_service(tmp_path)
    onto.store.save(
        SessionOntologyRecord(
            session_id="emp-dev-sess-99",
            agent_kernel="agy",
            origin="web",
            lifecycle_state="awaiting_input",
            employee_id="frago-developer",
        )
    )
    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: onto)
    monkeypatch.setattr(
        "frago.employee.service.check_execution_role_worker_dispatch_guard",
        lambda *_a, **_k: None,
    )

    # 1. dispatch_worker_turn_async blocks BEFORE creating any disp-*.json!
    with pytest.raises(async_dispatch.EmployeeSessionWorkerResumeForbiddenError) as exc_info:
        async_dispatch.dispatch_worker_turn_async(
            mode="resume",
            caller_session_id="caller-pm-1",
            caller_cwd="/tmp",
            target_session_id="emp-dev-sess-99",
            agent="agy",
            cwd="/tmp",
            prompt="continue work",
            task_summary="continue work",
            resume="emp-dev-sess-99",
        )
    assert exc_info.value.target_employee_id == "frago-developer"
    assert (
        'frago employee invoke frago-developer "参考前序会话 emp-dev-sess-99 产出继续处理：'
        in exc_info.value.recommended_command
    )
    assert "--resume" not in exc_info.value.recommended_command
    assert async_dispatch.list_dispatch_jobs() == []  # ZERO disp-* created!

    # Verify the cross-role recommended command matches real `frago employee invoke` CLI params (no --resume)
    import shlex

    from frago.cli.employee_commands import employee_clone, employee_invoke

    invoke_opts = {opt for p in employee_invoke.params for opt in getattr(p, "opts", ())}
    assert "--resume" not in invoke_opts
    parsed_tokens = shlex.split(exc_info.value.recommended_command)
    assert parsed_tokens[:4] == ["frago", "employee", "invoke", "frago-developer"]
    assert len(parsed_tokens) == 5
    assert "emp-dev-sess-99" in parsed_tokens[4]

    # 2. Same-employee caller gets `frago employee clone --resume` recommendation (real option)
    clone_opts = {opt for p in employee_clone.params for opt in getattr(p, "opts", ())}
    assert "--resume" in clone_opts
    onto.store.save(
        SessionOntologyRecord(
            session_id="caller-dev-1",
            agent_kernel="agy",
            origin="web",
            lifecycle_state="running",
            employee_id="frago-developer",
        )
    )
    with pytest.raises(async_dispatch.EmployeeSessionWorkerResumeForbiddenError) as exc_same:
        async_dispatch.validate_worker_resume_target_boundary(
            "emp-dev-sess-99",
            caller_session_id="caller-dev-1",
            mode="resume",
        )
    assert "frago employee clone --resume emp-dev-sess-99" in exc_same.value.recommended_command

    # 3. Plain worker session (no employee_id) is ALLOWED
    onto.store.save(
        SessionOntologyRecord(
            session_id="plain-worker-1",
            agent_kernel="agy",
            origin="worker",
            is_worker=True,
            lifecycle_state="completed",
            employee_id=None,
        )
    )
    res_ok = async_dispatch.validate_worker_resume_target_boundary(
        "plain-worker-1",
        caller_session_id="caller-pm-1",
        mode="resume",
    )
    assert res_ok["allowed"] is True

    # 4. CLI `frago agent --resume <employee-session>` exits non-zero with valid JSON guidance
    from frago.cli import agent_command

    monkeypatch.setattr(
        agent_command,
        "_resolve_existing_worker_target",
        lambda sid: (sid, "agy", True),
    )
    runner = CliRunner()
    cli_res = runner.invoke(
        agent_command.agent_run,
        ["--resume", "emp-dev-sess-99", "--json", "hello"],
    )
    assert cli_res.exit_code != 0
    payload = json.loads(cli_res.output)
    assert payload["error_code"] == "worker_resume_employee_session_forbidden"
    assert payload["target_employee_id"] == "frago-developer"
    assert "--resume" not in payload["recommended_command"]
    assert "frago employee invoke frago-developer" in payload["recommended_command"]


def test_run_worker_turn_sync_fixes_identity_confusion_inside_async_dispatch_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from frago.cli import agent_command

    guard_calls: list[tuple[Any, ...]] = []

    def _spy_guard(*args: Any, **kwargs: Any) -> None:
        guard_calls.append(args)

    monkeypatch.setattr("frago.employee.service.check_execution_role_worker_dispatch_guard", _spy_guard)
    monkeypatch.setattr("frago.agent_driver.driver.runs_on_kernel", lambda _a: True)
    monkeypatch.setattr(
        "frago.agent_driver.kernel_backend.run_turn",
        lambda *_a, **_k: SimpleNamespace(status="ok", text="worker done", session_id="target-exec-1"),
    )
    monkeypatch.setattr("frago.cli.drive_command.register_transient_worker", lambda **_k: None)
    monkeypatch.setattr("frago.cli.drive_command.deregister_transient_worker", lambda *_a, **_k: None)

    # Inside async dispatch child watcher: FRAGO_SESSION_ID is target, NOT caller!
    monkeypatch.setenv("FRAGO_ASYNC_DISPATCH_CHILD", "1")
    monkeypatch.setenv("FRAGO_SESSION_ID", "target-exec-1")

    # Case A: explicit caller_session_id passed -> guard inspects CALLER, not target!
    sid, status, text = agent_command._run_worker_turn_sync(
        "do task",
        agent_type="coreagent",
        session_id="target-exec-1",
        native_session_id=True,
        cwd="/tmp",
        timeout=60,
        caller_session_id="caller-pm-real",
    )
    assert (sid, status, text) == ("target-exec-1", "ok", "worker done")
    assert guard_calls == [("caller-pm-real",)]

    # Case B: child watcher without explicit caller_session_id -> skips parameterless guard
    guard_calls.clear()
    agent_command._run_worker_turn_sync(
        "do task",
        agent_type="coreagent",
        session_id="target-exec-1",
        native_session_id=True,
        cwd="/tmp",
        timeout=60,
    )
    assert guard_calls == []


# ---------------------------------------------------------------------------
# 5. Root Cause 4: delivering/running server adoption + 120s fake-busy unblock
# ---------------------------------------------------------------------------


def test_orphan_reconcile_adopts_delivering_and_running_across_restart_instead_of_4h_reap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    boot_ledger.record_server_boot_and_detect_cold_reboot(
        server_boot_id="srv-new-boot",
        now_ts=time.time(),
        boot_epoch=time.time() - 3600.0,
        ledger_path=tmp_path / "boot.json",
    )

    # 1. delivering/queued job whose watcher died >5 hours ago, caller is reachable (blocked_by_card / eligible)
    _make_job(
        "disp-adopt-deliv",
        caller_session_id="caller-alive-card",
        target_session_id="tgt-done-1",
        status="delivering",
        delivery_state="queued",
        watcher_pid=999_999,
        owner_boot_id="srv-old-boot",
        worker_finished_at=_iso_ago(5 * 3600),
        execution_completed_at=_iso_ago(5 * 3600),
        updated_at=_iso_ago(5 * 3600),
        created_at=_iso_ago(6 * 3600),
    )

    # 2. running job whose watcher died across restart, target is STILL alive -> adopt!
    _make_job(
        "disp-adopt-run",
        caller_session_id="caller-run",
        target_session_id="tgt-still-running",
        status="running",
        delivery_state="queued",
        watcher_pid=999_998,
        owner_boot_id="srv-old-boot",
        worker_finished_at=None,
        execution_completed_at=None,
        updated_at=_iso_ago(700),
        created_at=_iso_ago(800),
    )

    monkeypatch.setattr(async_dispatch, "_is_watcher_alive", lambda _j: False)
    monkeypatch.setattr(
        async_dispatch,
        "_is_target_session_alive",
        lambda sid: sid == "tgt-still-running",
    )
    monkeypatch.setattr(
        async_dispatch,
        "compute_caller_wait_disposition",
        lambda _cid: ("blocked_by_card", True, False),
    )

    summary = async_dispatch.reconcile_callback_ledger_and_orphans(trigger="startup_reconcile")
    assert "disp-adopt-deliv" in summary["adopted_delivering"]
    assert "disp-adopt-deliv" not in summary["reaped_type_b"]
    assert "disp-adopt-run" in summary["adopted_running"]
    assert "disp-adopt-run" not in summary["reaped_type_a"]

    deliv = async_dispatch.load_dispatch_job("disp-adopt-deliv")
    assert deliv is not None
    assert deliv.status == "delivering"
    assert deliv.delivery_state == "queued"
    assert deliv.watcher_ownership == "server_adopted"
    assert deliv.owner_boot_id == "srv-new-boot"
    assert deliv.adopted_at is not None

    run = async_dispatch.load_dispatch_job("disp-adopt-run")
    assert run is not None
    assert run.status == "running"
    assert run.watcher_ownership == "server_adopted"
    assert run.owner_boot_id == "srv-new-boot"


def test_fake_busy_120s_secondary_verification_clears_stale_injecting_and_unblocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = "core_fake_busy_1"
    job = _make_job(
        "disp-fake-busy-1",
        caller_session_id=sid,
        status="delivering",
        delivery_state="queued",
        first_eligible_at=_iso_ago(180.0),
        worker_finished_at=_iso_ago(180.0),
    )

    # Case 1: dead-PID injecting lock >120s -> automatically cleared
    qdir = workbench_queue.queue_dir(sid)
    qdir.mkdir(parents=True, exist_ok=True)
    workbench_queue._write_queue_state(
        qdir,
        {
            "injecting": True,
            "injecting_pid": 999_997,
            "injecting_started_at_ms": int((time.time() - 180.0) * 1000),
        },
    )
    monkeypatch.setattr(async_dispatch, "_is_pid_alive", lambda _pid: False)
    unblocked, wait_s = callback_inbox_dispatcher._secondary_verify_fake_busy(
        sid, "injecting", pending_jobs=[job]
    )
    assert unblocked is True
    assert wait_s >= 120.0
    assert workbench_queue._read_queue_state(qdir).get("injecting") is False

    # Case 2: session_busy >120s with NO live resident process -> unblocked as fake-busy!
    monkeypatch.setattr(async_dispatch, "_is_resident_interactive_alive", lambda _s: False)
    unblocked_busy, _ = callback_inbox_dispatcher._secondary_verify_fake_busy(
        sid, "session_busy", pending_jobs=[job]
    )
    assert unblocked_busy is True

    # Case 3: session_busy >120s with genuinely live process -> remains blocked!
    monkeypatch.setattr(async_dispatch, "_is_resident_interactive_alive", lambda _s: True)
    unblocked_real, _ = callback_inbox_dispatcher._secondary_verify_fake_busy(
        sid, "session_busy", pending_jobs=[job]
    )
    assert unblocked_real is False
