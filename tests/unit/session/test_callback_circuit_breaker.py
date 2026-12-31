"""Regression tests for #134 (PM-RELEASE-20261204-DISPATCH-CIRCUIT-BREAKER-1)."""

from __future__ import annotations

from pathlib import Path

from frago.session import async_dispatch


def _seed_delivering_job(tmp_path: Path, monkeypatch, job_id: str, attempts: int = 0) -> async_dispatch.AsyncDispatchJob:
    store_dir = tmp_path / "dispatches"
    store_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(async_dispatch, "dispatch_store_dir", lambda: store_dir)
    job = async_dispatch.AsyncDispatchJob(
        job_id=job_id,
        kind="employee",
        mode="invoke",
        caller_session_id="caller-1",
        caller_employee_id="frago-developer",
        caller_cwd="/tmp",
        target_name="frago-pm",
        target_session_id="target-1",
        employee_id="frago-pm",
        agent="agy",
        cwd="/tmp",
        prompt="check",
        task_summary="check",
        status="completed",
        exit_code=0,
        output="done",
        delivery_state="delivering",
        delivery_attempts=attempts,
    )
    async_dispatch.save_dispatch_job(job)
    return job


def test_permanent_error_trips_circuit_breaker_at_3_attempts(tmp_path: Path, monkeypatch) -> None:
    """Permanent errors like Eligibility check failed / EOF must stop retrying at attempt 3."""
    job = _seed_delivering_job(tmp_path, monkeypatch, "disp-perm-1", attempts=2)
    async_dispatch.finalize_claimed_callbacks(
        "caller-1",
        [job],
        success=False,
        reason="Eligibility check failed: EOF",
    )
    reloaded = async_dispatch.load_dispatch_job("disp-perm-1")
    assert reloaded is not None
    assert reloaded.delivery_state == "failed"
    assert reloaded.delivery_attempts == 3
    assert reloaded.next_retry_at is None
    assert "circuit breaker tripped" in (reloaded.delivery_error or "").lower()


def test_transient_error_sets_backoff_and_trips_at_5_attempts(tmp_path: Path, monkeypatch) -> None:
    """Transient errors back off with next_retry_at and trip circuit breaker at attempt 5."""
    job = _seed_delivering_job(tmp_path, monkeypatch, "disp-trans-1", attempts=0)
    async_dispatch.finalize_claimed_callbacks(
        "caller-1",
        [job],
        success=False,
        reason="Target session temporarily busy",
    )
    mid = async_dispatch.load_dispatch_job("disp-trans-1")
    assert mid is not None
    assert mid.delivery_state == "queued"
    assert mid.delivery_attempts == 1
    assert mid.next_retry_at is not None

    # Next claim while inside backoff window must skip this job
    claimed = async_dispatch.claim_ready_callbacks_for_session("caller-1", delivery_channel="idle_batch")
    assert claimed == []

    # Simulate reaching final transient attempt (8th under Top-3 60-min backoff) -> trips to failed
    mid.delivery_state = "delivering"
    mid.delivery_attempts = async_dispatch.CALLBACK_TRANSIENT_MAX_ATTEMPTS - 1
    async_dispatch.save_dispatch_job(mid)
    async_dispatch.finalize_claimed_callbacks(
        "caller-1",
        [mid],
        success=False,
        reason="Target session temporarily busy",
    )
    final = async_dispatch.load_dispatch_job("disp-trans-1")
    assert final is not None
    assert final.delivery_state == "failed"
    assert final.delivery_attempts == async_dispatch.CALLBACK_TRANSIENT_MAX_ATTEMPTS
