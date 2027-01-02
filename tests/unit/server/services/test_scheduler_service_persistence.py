"""Regression tests for #117: schedules.json locking, atomic writes, corruption guard, and audit log."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from frago.file_guard import ProtectedFileReadError
from frago.server.services.scheduler_service import SchedulerService


def _make_service(tmp_path: Path) -> SchedulerService:
    svc = SchedulerService()
    svc._schedules_path = tmp_path / "schedules.json"
    return svc


def test_concurrent_add_preserves_all_schedules(tmp_path: Path) -> None:
    """Multiple writers adding schedules concurrently must not drop entries."""
    schedules_path = tmp_path / "schedules.json"
    errors: list[Exception] = []

    def _worker(worker_idx: int) -> None:
        try:
            for i in range(6):
                svc = SchedulerService()
                svc._schedules_path = schedules_path
                svc.add_schedule(
                    command="true",
                    interval_seconds=600,
                    name=f"race-{worker_idx}-{i}",
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(w,)) for w in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    data = json.loads(schedules_path.read_text(encoding="utf-8"))
    assert len(data["schedules"]) == 24
    ids = {s["id"] for s in data["schedules"]}
    assert len(ids) == 24


def test_corrupted_schedules_refuses_overwrite_and_preserves_backup(tmp_path: Path) -> None:
    """A half-written/corrupted schedules.json must never be silently wiped to empty."""
    svc = _make_service(tmp_path)
    corrupt_content = '{"schedules": [{"id": "sch_broken"'
    svc._schedules_path.write_text(corrupt_content, encoding="utf-8")

    with pytest.raises(ProtectedFileReadError):
        svc.add_schedule(command="echo hi", interval_seconds=60, name="new-job")

    # Original file content remains untouched and a .bak backup was created
    assert svc._schedules_path.read_text(encoding="utf-8") == corrupt_content
    backups = list(tmp_path.glob("schedules.json.corrupt.*.bak"))
    assert len(backups) == 1


def test_config_mutations_append_audit_log_and_runtime_updates_do_not(tmp_path: Path) -> None:
    """add/update/toggle/remove write audit records; runtime result writebacks do not."""
    svc = _make_service(tmp_path)
    sched = svc.add_schedule(command="echo 1", interval_seconds=300, name="daily-check")
    sid = sched["id"]

    svc.update_schedule(sid, name="daily-check-v2", interval_seconds=600)
    svc.toggle_schedule(sid)
    # Runtime update must not pollute config audit log
    svc.update_schedule_result(sid, "success")
    assert svc.remove_schedule(sid) is True

    audit_path = tmp_path / "schedules.audit.jsonl"
    assert audit_path.exists()
    rows = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [r["action"] for r in rows] == ["add", "update", "toggle", "remove"]
    assert rows[0]["schedule_id"] == sid
    assert rows[0]["schedule_name"] == "daily-check"
    assert rows[1]["changes"]["name"] == {"before": "daily-check", "after": "daily-check-v2"}
    assert rows[1]["changes"]["interval_seconds"] == {"before": 300, "after": 600}
    assert rows[2]["changes"]["enabled"] == {"before": True, "after": False}
    assert rows[3]["schedule_name"] == "daily-check-v2"
    assert rows[3]["after_count"] == 0


@pytest.mark.asyncio
async def test_notify_delivery_failure_logs_error_and_escalates(tmp_path: Path, caplog) -> None:
    """#125 (PM-RELEASE-20261204-SCHEDULE-NOTIFY-ERR-1): notify error must log, count, and escalate."""
    from unittest.mock import AsyncMock, patch

    from frago.server.services import schedule_executor as ex

    svc = _make_service(tmp_path)
    sched = svc.add_schedule(
        command="echo changed",
        interval_seconds=60,
        name="alert-check",
        notify={"on": "always", "to": "webhook:bad"},
    )
    pa_notices: list[dict] = []

    async def fake_pa_enqueue(msg: dict) -> None:
        pa_notices.append(msg)

    svc.set_pa_enqueue(fake_pa_enqueue)
    fake_outcome = ex.RunOutcome(ok=True, kind="command", stdout="changed", digest="d1", exit_code=0, duration_ms=10)

    with (
        patch.object(ex, "run_scheduled", new=AsyncMock(return_value=fake_outcome)),
        patch.object(ex, "deliver", return_value={"status": "error", "target": "webhook:bad", "error": "HTTP 401"}),
        caplog.at_level("ERROR"),
    ):
        await svc._execute_native(sched)

    updated = svc.list_schedules()[0]
    assert updated["consecutive_notify_failures"] == 1
    assert updated["last_notify_error"] == "HTTP 401"
    assert updated["last_run"]["notify_status"] == "error"
    assert updated["last_run"]["notify_error"] == "HTTP 401"
    assert any("notify delivery failed" in r.message and "HTTP 401" in r.message for r in caplog.records)
    assert len(pa_notices) == 1
    assert "通知推送失败" in pa_notices[0]["prompt"]


@pytest.mark.asyncio
async def test_native_history_uses_the_exact_execution_timestamp(tmp_path, monkeypatch):
    from frago.server.services import schedule_executor as ex

    svc = _make_service(tmp_path)
    schedule = svc.add_schedule(command="synthetic", interval_seconds=60, notify={"on": "never"})
    calls = []

    async def fake_run(schedule):
        calls.append(schedule["_triggered_at"])
        return ex.RunOutcome(ok=True, kind="command", digest="native")

    monkeypatch.setattr(ex, "run_scheduled", fake_run)
    await svc._execute_native(schedule)
    row = svc.list_schedules()[0]["history"][-1]
    assert row["manual"] is False
    assert calls == [row["triggered_at"]]
    assert row["triggered_at"]
