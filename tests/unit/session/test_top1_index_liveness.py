"""Comprehensive unit tests for Top-1 (PM-RELEASE-20261229-TOP1-INDEX-LIVENESS-1).

Covers:
1. Contract 1 (`SessionLivenessProjection`): `GET /api/workbench/sessions` top-level list[dict]
   compatibility + headers (`X-Frago-Index-Health-Status`, `X-Frago-Index-Lag-Sec`),
   `GET /api/employees/{id}/sessions` alignment (excluding suspect_stalled & placeholder),
   `GET /api/employees` `work_summary.active_tasks` alignment, and `POST /api/workbench/sessions/reconcile`
   single-flight secondary live-process check.
2. Contract 2 (`SessionIndexHealthProjection`): `GET /api/workbench/index-health`,
   `POST /api/workbench/index/sync` + WS `DATA_SESSION_INDEX_HEALTH_UPDATED`,
   `GET /api/status` accurate `tasks_running` + `session_index_sync`, persisted watermarks,
   and bounded `SingleSessionArchiveQueue` hooked from `terminate_agent_session`.
3. Placeholder handle atomic closure (`reconcile_placeholder_handle` + `agy_hook._bind_launch_handle`).
4. 3-tier zombie reconciliation (`reconcile_zombies` + `frago session reconcile-zombies --dry-run/--apply`)
   with automatic SQLite DB snapshot backup and triple live-process whitelist exemption.
5. Employee ledger cursor unfreeze driven by ontology records + `<frago-employee>` backfill (incl. `frago-coo`).
6. Ontology 4 admission gates for `SessionLivenessState`, `SessionIndexHealthState`, and 3 active contracts.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi import Response

from frago.ontology import (
    OntologyIntrospector,
    project_session_index_health,
    project_session_liveness,
)
from frago.server.services.sync_service import SingleSessionArchiveQueue, SyncService
from frago.session.service import (
    SessionOntologyService,
    clear_termination_archive_hooks,
    register_termination_archive_hook,
)
from frago.session.store import SessionOntologyRecord, SessionOntologyStore


def _make_isolated_service(tmp_path: Path) -> SessionOntologyService:
    db_path = tmp_path / "session-ontology.db"
    store = SessionOntologyStore(store_path=db_path)
    return SessionOntologyService(store=store)


# ---------------------------------------------------------------------------
# 1. Pure Contract 1 & Contract 2 projectors + Ontology 4 admission gates
# ---------------------------------------------------------------------------


def test_top1_contract1_and_contract2_projectors_exact_schema() -> None:
    now_ms = int(time.time() * 1000)

    active = project_session_liveness(
        session_id="sess-live-1",
        status="running",
        lifecycle_state="running",
        is_alive=True,
        last_active_ms=now_ms - 5_000,
        now_ms=now_ms,
    )
    assert active["liveness_tier"] == "active_running"
    assert active["stalled_reason_code"] is None
    assert active["is_placeholder_handle"] is False
    assert active["can_reconcile_close"] is False

    stalled = project_session_liveness(
        session_id="sess-zombie-1",
        status="running",
        lifecycle_state="running",
        is_alive=False,
        last_active_ms=now_ms - 7200_000,
        now_ms=now_ms,
    )
    assert stalled["liveness_tier"] == "suspect_stalled"
    assert stalled["stalled_reason_code"] == "heartbeat_stale"
    assert stalled["stalled_since_ms"] == now_ms - 7200_000
    assert stalled["silent_seconds"] == 7200
    assert stalled["can_reconcile_close"] is True

    placeholder = project_session_liveness(
        session_id="webui-dead-placeholder",
        status="running",
        lifecycle_state="running",
        is_alive=False,
        last_active_ms=now_ms - 300_000,
        now_ms=now_ms,
        has_transcript=False,
        step_count=0,
    )
    assert placeholder["liveness_tier"] == "suspect_stalled"
    assert placeholder["stalled_reason_code"] == "orphan_handle"
    assert placeholder["is_placeholder_handle"] is True
    assert placeholder["can_reconcile_close"] is True

    waiting = project_session_liveness(
        session_id="sess-wait-1",
        status="idle",
        lifecycle_state="awaiting_input",
        is_alive=False,
        need_decision=True,
        last_active_ms=now_ms - 60_000,
        now_ms=now_ms,
    )
    assert waiting["liveness_tier"] == "awaiting_decision"
    assert waiting["can_reconcile_close"] is False

    # Contract 2 projector
    health = project_session_index_health(
        server_boot_id="boot-top1",
        sync_rev=7,
        last_indexed_at="2026-12-24T13:02:14+08:00",
        lag_seconds=417564,
        missing_session_estimate=733,
        ledger_cursor_lagging=True,
        ledger_unclaimed_ratio_pct=80.9,
        stalled_total_count=285,
    )
    assert set(health.keys()) == {
        "server_boot_id",
        "sync_rev",
        "status",
        "reason_code",
        "lag_seconds",
        "last_indexed_at",
        "missing_session_estimate",
        "ledger_cursor_lagging",
        "ledger_unclaimed_ratio_pct",
        "stalled_total_count",
        "can_trigger_sync",
    }
    assert health["status"] == "stalled"
    assert health["reason_code"] == "index.lagging"
    assert health["can_trigger_sync"] is True


def test_top1_ontology_registration_passes_integrity_gates() -> None:
    insp = OntologyIntrospector()
    assert insp.validate_schema_integrity() == []
    for cid, bearer in (
        ("SessionLivenessState", "AgentSessionProcess"),
        ("SessionIndexHealthState", "MachineRuntimeConfig"),
    ):
        cls = insp.get_domain_class(cid)
        assert cls is not None
        assert cls["rigidity"] == "~R"
        assert cls["bearer_type"] == bearer
    for aid in (
        "reconcile_placeholder_handle",
        "sync_session_index",
        "reconcile_stalled_sessions",
    ):
        c = insp.build_action_contract(aid)
        assert c.norm_id == aid


# ---------------------------------------------------------------------------
# 2. Placeholder handle atomic closure & 3-tier zombie reconciliation + backup
# ---------------------------------------------------------------------------


def test_reconcile_placeholder_handle_migrates_metadata_and_protects_terminal_canonical(
    tmp_path: Path,
) -> None:
    svc = _make_isolated_service(tmp_path)
    svc.store.save(
        SessionOntologyRecord(
            session_id="webui-placeholder-1",
            agent_kernel="agy",
            origin="web",
            lifecycle_state="running",
            employee_id="frago-coo",
            parent_session_id="parent-1",
            relation_kind="clone",
            clone_depth=1,
            cwd="/Users/demo/proj",
        )
    )
    svc.store.save(
        SessionOntologyRecord(
            session_id="canon-already-done",
            agent_kernel="agy",
            origin="terminal",
            lifecycle_state="completed",
        )
    )

    res = svc.reconcile_placeholder_handle(
        handle_id="webui-placeholder-1",
        canonical_session_id="canon-already-done",
    )
    assert res["handle_closed_state"] == "cancelled"
    assert "employee_id" in res["migrated_fields"]

    old_handle = svc.store.get("webui-placeholder-1")
    assert old_handle is not None
    assert old_handle.lifecycle_state == "cancelled"
    assert old_handle.extra["close_reason"] == "superseded_by_canonical"
    assert old_handle.extra["superseded_by"] == "canon-already-done"

    # Canonical session received employee_id/origin but stayed terminal 'completed'!
    canon = svc.store.get("canon-already-done")
    assert canon is not None
    assert canon.lifecycle_state == "completed"
    assert canon.employee_id == "frago-coo"
    assert canon.parent_session_id == "parent-1"


def test_three_tier_zombie_reconciliation_auto_backup_and_triple_live_whitelist(
    tmp_path: Path,
) -> None:
    svc = _make_isolated_service(tmp_path)
    old_ts = (datetime.now() - timedelta(hours=48)).timestamp()
    fresh_ts = (datetime.now() - timedelta(minutes=5)).timestamp()

    # Live sessions across all 3 whitelist categories -> MUST BE 100% EXEMPT
    for sid in ("live-tmux-1", "live-core-1", "live-dispatch-1"):
        svc.store.save(
            SessionOntologyRecord(
                session_id=sid,
                agent_kernel="agy",
                origin="web",
                lifecycle_state="running",
                step_count=5,
                created_at=old_ts,
                updated_at=old_ts,
            )
        )

    # Tier 1: bound placeholder whose canonical session is already completed
    svc.store.save(
        SessionOntologyRecord(
            session_id="canon-done-1",
            agent_kernel="agy",
            origin="web",
            lifecycle_state="completed",
            created_at=old_ts,
            updated_at=old_ts,
        )
    )
    svc.store.save(
        SessionOntologyRecord(
            session_id="handle-bound-1",
            agent_kernel="agy",
            origin="web",
            lifecycle_state="running",
            created_at=fresh_ts,
            updated_at=fresh_ts,
            extra={"superseded_by": "canon-done-1"},
        )
    )

    # Tier 2: >24h empty unclaimed handle (step_count == 0)
    svc.store.save(
        SessionOntologyRecord(
            session_id="empty-unclaimed-1",
            agent_kernel="agy",
            origin="schedule",
            lifecycle_state="running",
            step_count=0,
            created_at=old_ts,
            updated_at=old_ts,
        )
    )

    # Tier 3a & 3b: >24h dead sessions with real steps -> transcript decides completed vs error
    svc.store.save(
        SessionOntologyRecord(
            session_id="dead-steps-ok",
            agent_kernel="agy",
            origin="web",
            lifecycle_state="running",
            step_count=12,
            created_at=old_ts,
            updated_at=old_ts,
        )
    )
    svc.store.save(
        SessionOntologyRecord(
            session_id="dead-steps-err",
            agent_kernel="agy",
            origin="web",
            lifecycle_state="running",
            step_count=8,
            created_at=old_ts,
            updated_at=old_ts,
        )
    )

    def _backdate(sid: str, ts_epoch: float) -> None:
        with svc.store._borrow_conn() as conn, svc.store._write_tx(conn):
            conn.execute(
                "UPDATE session_state SET updated_at = ? WHERE session_id = ?",
                (int(ts_epoch), sid),
            )

    for aged_sid in (
        "live-tmux-1",
        "live-core-1",
        "live-dispatch-1",
        "canon-done-1",
        "empty-unclaimed-1",
        "dead-steps-ok",
        "dead-steps-err",
    ):
        _backdate(aged_sid, old_ts)

    # Fresh (<24h) unclaimed handle MUST remain in skipped_fresh_ids
    svc.store.save(
        SessionOntologyRecord(
            session_id="fresh-unclaimed-1",
            agent_kernel="agy",
            origin="web",
            lifecycle_state="running",
            step_count=0,
        )
    )

    def _resolver(rec: SessionOntologyRecord) -> str:
        return "completed" if rec.session_id == "dead-steps-ok" else "error"

    # Dry-run makes ZERO changes and no backup
    dry = svc.reconcile_zombies(
        apply=False,
        live_tmux_ids={"live-tmux-1"},
        core_alive={"live-core-1": True},
        active_dispatch_targets={"live-dispatch-1"},
        transcript_status_resolver=_resolver,
    )
    assert dry["dry_run"] is True
    assert dry["reconciled_count"] == 0
    assert dry["total_candidates"] == 4
    assert dry["backup_path"] is None
    assert set(dry["skipped_live_ids"]) == {"live-tmux-1", "live-core-1", "live-dispatch-1"}
    assert "fresh-unclaimed-1" in dry["skipped_fresh_ids"]
    assert svc.store.get("empty-unclaimed-1").lifecycle_state == "running"  # type: ignore[union-attr]

    # Apply creates automatic DB backup snapshot BEFORE mutating rows
    applied = svc.reconcile_zombies(
        apply=True,
        live_tmux_ids={"live-tmux-1"},
        core_alive={"live-core-1": True},
        active_dispatch_targets={"live-dispatch-1"},
        transcript_status_resolver=_resolver,
    )
    assert applied["apply"] is True
    assert applied["reconciled_count"] == 4
    assert applied["backup_path"] is not None
    assert Path(applied["backup_path"]).is_file()

    # Live sessions 100% untouched
    for sid in ("live-tmux-1", "live-core-1", "live-dispatch-1"):
        assert svc.store.get(sid).lifecycle_state == "running"  # type: ignore[union-attr]

    # 3 tiers converged precisely
    assert svc.store.get("handle-bound-1").lifecycle_state == "cancelled"  # type: ignore[union-attr]
    assert svc.store.get("empty-unclaimed-1").lifecycle_state == "cancelled"  # type: ignore[union-attr]
    assert svc.store.get("dead-steps-ok").lifecycle_state == "completed"  # type: ignore[union-attr]
    assert svc.store.get("dead-steps-err").lifecycle_state == "error"  # type: ignore[union-attr]


def test_cli_reconcile_zombies_defaults_to_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frago.cli.session_commands import session_group

    svc = _make_isolated_service(tmp_path)
    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: svc)

    runner = CliRunner()
    res = runner.invoke(session_group, ["reconcile-zombies", "--json"])
    assert res.exit_code == 0
    data = json.loads(res.output)
    assert data["dry_run"] is True
    assert data["apply"] is False


# ---------------------------------------------------------------------------
# 3. Persisted watermarks, bounded archive queue, API endpoints & WS broadcast
# ---------------------------------------------------------------------------


def test_sync_service_watermarks_archive_queue_and_index_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frago.server import websocket as ws_mod
    from frago.server.routes import workbench

    clear_termination_archive_hooks()
    wm_path = tmp_path / "sync-watermarks.json"
    sync_svc = SyncService(watermarks_path=wm_path)

    # Bounded dedup SingleSessionArchiveQueue receives terminated sessions via ontology hook
    onto_svc = _make_isolated_service(tmp_path)
    onto_svc.store.save(
        SessionOntologyRecord(
            session_id="term-sess-1",
            agent_kernel="agy",
            origin="web",
            lifecycle_state="running",
        )
    )
    onto_svc.terminate_agent_session(session_id="term-sess-1", terminal_status="completed")
    assert sync_svc.archive_queue.pending_count() == 1
    assert sync_svc.archive_queue.enqueue("term-sess-1", "agy") is False  # deduplicated

    # Stub underlying kernel sync functions to avoid touching host dirs
    zero_res = SimpleNamespace(synced=1, updated=0, skipped=0, errors=[])
    monkeypatch.setattr(sync_svc, "_sync_opencode", lambda: zero_res)
    monkeypatch.setattr(sync_svc, "_sync_codex", lambda: zero_res)
    monkeypatch.setattr(sync_svc, "_sync_coreagent", lambda: zero_res)
    monkeypatch.setattr(sync_svc, "_sync_agy", lambda: zero_res)
    monkeypatch.setattr("frago.session.sync.sync_all_projects", lambda **k: zero_res)
    monkeypatch.setattr(SyncService, "get_instance", classmethod(lambda cls: sync_svc))
    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: onto_svc)

    # POST /api/workbench/index/sync advances sync_rev, persists watermarks, broadcasts WS
    broadcasted: list[dict[str, Any]] = []

    async def _fake_broadcast(msg: dict[str, Any]) -> None:
        broadcasted.append(msg)

    monkeypatch.setattr(ws_mod.manager, "broadcast", _fake_broadcast)

    health = asyncio.run(
        workbench.trigger_workbench_index_sync(
            workbench.WorkbenchIndexSyncRequest(mode="incremental")
        )
    )
    assert health["sync_rev"] == 1
    assert health["status"] == "healthy"
    assert wm_path.is_file()
    assert len(broadcasted) == 1
    assert broadcasted[0]["type"] == ws_mod.MessageType.DATA_SESSION_INDEX_HEALTH_UPDATED

    # Watermarks reload cleanly across restarts
    reloaded = SyncService(watermarks_path=wm_path)
    assert reloaded._sync_rev == 1
    assert reloaded._last_indexed_at == health["last_indexed_at"]

    # GET /api/workbench/index-health returns matching snapshot
    health_get = asyncio.run(workbench.get_workbench_index_health())
    assert health_get["sync_rev"] == 1


def test_workbench_sessions_top_level_array_compat_headers_and_employee_alignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frago.server.routes import employees as emp_routes
    from frago.server.routes import workbench

    fake_rows = [
        {
            "session_id": "s-live",
            "status": "running",
            "lifecycle_state": "running",
            "liveness_tier": "active_running",
            "stalled_reason_code": None,
            "stalled_since_ms": None,
            "silent_seconds": 3,
            "is_placeholder_handle": False,
            "can_reconcile_close": False,
        },
        {
            "session_id": "s-stalled",
            "status": "running",
            "lifecycle_state": "running",
            "liveness_tier": "suspect_stalled",
            "stalled_reason_code": "no_live_process",
            "stalled_since_ms": 1798400000000,
            "silent_seconds": 5400,
            "is_placeholder_handle": False,
            "can_reconcile_close": True,
        },
        {
            "session_id": "webui-ph",
            "status": "running",
            "lifecycle_state": "running",
            "liveness_tier": "suspect_stalled",
            "stalled_reason_code": "orphan_handle",
            "stalled_since_ms": 1798400000000,
            "silent_seconds": 900,
            "is_placeholder_handle": True,
            "can_reconcile_close": True,
        },
    ]

    async def _fake_collect(*_a: Any, **_k: Any) -> tuple[list[dict[str, Any]], int]:
        return fake_rows, len(fake_rows)

    sync_svc = SyncService(watermarks_path=tmp_path / "wm.json")
    monkeypatch.setattr(SyncService, "get_instance", classmethod(lambda cls: sync_svc))
    monkeypatch.setattr(workbench, "_collect_workbench_session_rows_coalesced", _fake_collect)

    resp = Response()
    result = asyncio.run(workbench.list_workbench_sessions(response=resp))
    # STRICT COMPATIBILITY: top-level JSON array list[dict]
    assert isinstance(result, list)
    assert len(result) == 3
    assert resp.headers["X-Frago-Total-Sessions"] == "3"
    assert "X-Frago-Index-Health-Status" in resp.headers
    assert "X-Frago-Index-Lag-Sec" in resp.headers

    # Employee active check excludes suspect_stalled & is_placeholder_handle
    assert emp_routes._is_session_active(fake_rows[0]) is True
    assert emp_routes._is_session_active(fake_rows[1]) is False
    assert emp_routes._is_session_active(fake_rows[2]) is False


def test_post_workbench_sessions_reconcile_close_stalled_secondary_liveness_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frago.server.routes import workbench

    svc = _make_isolated_service(tmp_path)
    old_ts = (datetime.now() - timedelta(hours=30)).timestamp()
    svc.store.save(
        SessionOntologyRecord(
            session_id="stalled-dead-1",
            agent_kernel="agy",
            origin="web",
            lifecycle_state="running",
            step_count=0,
            created_at=old_ts,
            updated_at=old_ts,
        )
    )
    svc.store.save(
        SessionOntologyRecord(
            session_id="actually-alive-1",
            agent_kernel="agy",
            origin="web",
            lifecycle_state="running",
            step_count=2,
            created_at=old_ts,
            updated_at=old_ts,
        )
    )

    fake_probes = SimpleNamespace(
        live_tmux_ids={"actually-alive-1"},
        live_drive_pids=set(),
        live_core_markers=set(),
        live_dispatch_targets=set(),
    )
    sync_svc = SyncService(watermarks_path=tmp_path / "wm.json")
    monkeypatch.setattr(SyncService, "get_instance", classmethod(lambda cls: sync_svc))
    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: svc)
    monkeypatch.setattr("frago.session.service.collect_live_runtime_probes", lambda **_k: fake_probes)
    monkeypatch.setattr(workbench.coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr(workbench, "_invalidate_session_rows_cache", lambda: None)

    out = asyncio.run(
        workbench.reconcile_workbench_sessions(
            workbench.SessionReconcileRequest(
                action="close_stalled",
                session_ids=["stalled-dead-1", "actually-alive-1"],
            )
        )
    )
    assert out["action"] == "close_stalled"
    assert out["reconciled_ids"] == ["stalled-dead-1"]
    assert out["still_live_ids"] == ["actually-alive-1"]
    assert svc.store.get("stalled-dead-1").lifecycle_state == "cancelled"  # type: ignore[union-attr]
    assert svc.store.get("actually-alive-1").lifecycle_state == "running"  # type: ignore[union-attr]


def test_ledger_cursor_unfreezes_from_ontology_and_backfills_employee_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frago.employee import ledger as emp_ledger
    from frago.employee.store import EmployeePostRecord, LedgerCursor

    svc = _make_isolated_service(tmp_path)
    ts_new_dt = datetime(2026, 12, 29, 10, 30, 0)
    ts_new = ts_new_dt.isoformat(timespec="seconds")
    ts_new_epoch = ts_new_dt.timestamp()
    svc.store.save(
        SessionOntologyRecord(
            session_id="coo-sess-1",
            agent_kernel="agy",
            origin="web",
            lifecycle_state="completed",
            employee_id=None,
            prompt_head='<frago-employee id="frago-coo">经营总控</frago-employee>今日复盘',
            created_at=ts_new_epoch,
            updated_at=ts_new_epoch,
        )
    )

    monkeypatch.setattr(emp_ledger, "frago_home", lambda: tmp_path / "frago_home")
    monkeypatch.setattr("frago.session.service.get_default_session_service", lambda: svc)
    monkeypatch.setattr("frago.session.service.can_write_ontology_store", lambda _s: True)
    monkeypatch.setattr("frago.session.storage._live_tmux_session_ids", lambda: set())

    post = EmployeePostRecord(
        member_post_id="frago-coo",
        title="Frago 首席运营官",
        agent_kernel="agy",
        description="经营总控",
    )
    cursor = LedgerCursor(sessions_through="2026-12-24T13:02:14")
    matched, _topics, watermark = emp_ledger._scan_sessions(
        set(),
        cursor,
        record=post,
        existing_ledger=None,
    )
    assert watermark >= ts_new
    assert any(item["session_id"] == "coo-sess-1" for item in matched)
    # Ontology record was backfilled with employee_id='frago-coo'
    assert svc.store.get("coo-sess-1").employee_id == "frago-coo"  # type: ignore[union-attr]


def test_employee_sessions_and_system_status_contract_alignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frago.employee.store import EmployeePostRecord
    from frago.server.routes import employees as emp_routes
    from frago.server.routes import workbench
    from frago.server.services.system_service import SystemService

    emp = EmployeePostRecord(
        member_post_id="frago-coo",
        title="COO",
        agent_kernel="agy",
        description="ops",
    )
    fake_rows = [
        {
            "session_id": "s-emp-live",
            "status": "running",
            "lifecycle_state": "running",
            "liveness_tier": "active_running",
            "stalled_reason_code": None,
            "stalled_since_ms": None,
            "silent_seconds": 5,
            "is_placeholder_handle": False,
            "can_reconcile_close": False,
            "last_active_at": 2000,
        },
        {
            "session_id": "s-emp-stalled",
            "status": "running",
            "lifecycle_state": "running",
            "liveness_tier": "suspect_stalled",
            "stalled_reason_code": "no_live_process",
            "stalled_since_ms": 1798400000000,
            "silent_seconds": 4000,
            "is_placeholder_handle": False,
            "can_reconcile_close": True,
            "last_active_at": 1000,
        },
    ]

    async def _fake_collect_rows(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return fake_rows

    monkeypatch.setattr(emp_routes, "list_posts", lambda: [emp])
    monkeypatch.setattr(workbench, "collect_workbench_session_rows", _fake_collect_rows)

    emp_res = asyncio.run(
        emp_routes.list_employee_sessions("frago-coo", status="active", limit=50, offset=0)
    )
    assert [s["session_id"] for s in emp_res["sessions"]] == ["s-emp-live"]
    assert emp_res["sessions"][0]["liveness_tier"] == "active_running"
    emp_all = asyncio.run(
        emp_routes.list_employee_sessions("frago-coo", status="all", limit=50, offset=0)
    )
    assert len(emp_all["sessions"]) == 2
    assert emp_all["sessions"][1]["liveness_tier"] == "suspect_stalled"

    # SystemService.get_status exposes Contract 1 tier counts + Contract 2 session_index_sync
    sync_svc = SyncService(watermarks_path=tmp_path / "wm.json")
    monkeypatch.setattr(SyncService, "get_instance", classmethod(lambda cls: sync_svc))
    monkeypatch.setattr(
        "frago.server.services.system_service._count_sessions_by_liveness_tier",
        lambda: {"active_running": 2, "awaiting_decision": 1, "suspect_stalled": 4, "terminal": 10},
    )
    monkeypatch.setattr(
        "frago.server.services.system_service._get_browser_status_cached",
        lambda: (False, False),
    )
    status = SystemService.get_status()
    assert status["tasks_running"] == 2
    assert status["tasks_awaiting_decision"] == 1
    assert status["tasks_stalled_suspected"] == 4
    assert isinstance(status["session_index_sync"], dict)
    assert status["session_index_sync"]["stalled_total_count"] == 4
    assert "server_boot_id" in status["session_index_sync"]
    assert "sync_rev" in status["session_index_sync"]



# ---------------------------------------------------------------------------
# 7. 会话清单索引缝隙回归（#229 / #205 / B-01B Top-1）
# ---------------------------------------------------------------------------


def _patch_session_sources(monkeypatch: pytest.MonkeyPatch, onto_records: dict[str, Any]) -> None:
    """把会话清单的外部信号换成本地桩：不碰宿主机 tmux / 本体库 / 原生会话。"""
    from frago.session import storage

    monkeypatch.setattr(storage, "_load_ontology_index", lambda: dict(onto_records))
    monkeypatch.setattr(storage, "_live_tmux_session_ids", lambda: set())
    monkeypatch.setattr(storage, "_live_coreagent_states", lambda: {})
    monkeypatch.setattr(
        "frago.session.service.collect_live_runtime_probes",
        lambda **_kw: SimpleNamespace(
            live_drive_pids=set(),
            live_drive_tmux={},
            live_core_markers=set(),
            live_dispatch_targets=set(),
            live_dispatch_callers=set(),
            latest_dispatch_by_target={},
        ),
    )


def _onto_rec(sid: str, **kw: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "session_id": sid,
        "agent_kernel": "agy",
        "origin": "web",
        "lifecycle_state": "completed",
        "created_at": int(time.time()) - 3600,
        "updated_at": int(time.time()) - 3600,
        "cwd": "/tmp/proj",
        "step_count": 4,
        "tool_calls": 2,
        "transcript_uri": "",
        "prompt_head": "未镜像会话",
        "turn_seq": 0,
    }
    base.update(kw)
    return SimpleNamespace(**base)


def test_list_sessions_survives_missing_archive_dir_and_reads_ontology_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_home: Path
) -> None:
    """场景 ①：`~/.frago/sessions/` 整个不存在时清单照样出得来（本体索引直读）。"""
    from frago.session import storage

    missing_dir = tmp_path / "no-archive-sessions"
    monkeypatch.setenv("FRAGO_SESSION_DIR", str(missing_dir))
    monkeypatch.setenv("FRAGO_INCLUDE_NATIVE_IN_CUSTOM_DIR", "1")
    monkeypatch.delenv("FRAGO_SESSION_LIST_LEGACY_ARCHIVE_ONLY", raising=False)
    _patch_session_sources(
        monkeypatch,
        {"sess-unmirrored": _onto_rec("sess-unmirrored", origin="worker")},
    )

    assert not missing_dir.exists()
    sessions = storage.list_sessions(limit=50)
    hit = next((s for s in sessions if s.session_id == "sess-unmirrored"), None)
    assert hit is not None
    assert hit.agent_type.value == "agy"
    # 出身映射到合法来源枚举（旧代码此处引用不存在的 SessionSource.DIRECT 直接崩）
    assert hit.source.value == "worker"
    assert storage.count_sessions() == 1


def test_list_sessions_includes_unmirrored_coreagent_native_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_home: Path
) -> None:
    """场景 ②：未镜像进本体索引、档案目录也没有的原生 CoreAgent 转录，清单照样列得出。"""
    from frago.session import coreagent_store, storage
    from frago.session.models import AgentType, SessionStatus

    monkeypatch.setenv("FRAGO_SESSION_DIR", str(tmp_path / "empty-archive"))
    monkeypatch.setenv("FRAGO_INCLUDE_NATIVE_IN_CUSTOM_DIR", "1")
    monkeypatch.delenv("FRAGO_SESSION_LIST_LEGACY_ARCHIVE_ONLY", raising=False)
    _patch_session_sources(monkeypatch, {})

    sid = "core_native_only_01"
    rec_dir = coreagent_store.sessions_root() / "-tmp-work"
    rec_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps({
            "type": "user",
            "cwd": "/tmp/work",
            "timestamp": "2026-11-05T15:00:00.000Z",
            "message": {"role": "user", "content": [{"type": "text", "text": "原生未镜像会话"}]},
        }, ensure_ascii=False),
        json.dumps({
            "type": "assistant",
            "cwd": "/tmp/work",
            "timestamp": "2026-11-05T15:00:05.000Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "完成"}]},
        }, ensure_ascii=False),
        json.dumps({
            "type": "system",
            "subtype": "turn_duration",
            "cwd": "/tmp/work",
            "timestamp": "2026-11-05T15:00:05.100Z",
            "durationMs": 5100,
            "finished": True,
        }, ensure_ascii=False),
    ]
    (rec_dir / f"{sid}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    sessions = storage.list_sessions(agent_type=AgentType.COREAGENT, limit=50)
    hit = next((s for s in sessions if s.session_id == sid), None)
    assert hit is not None
    assert hit.agent_type is AgentType.COREAGENT
    assert hit.status is SessionStatus.COMPLETED
    assert storage.count_sessions(agent_type=AgentType.COREAGENT) >= 1


def test_count_and_list_agree_on_unmirrored_ontology_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_home: Path
) -> None:
    """场景 ③：陈列目录空、本体索引有记录时，清单与总数都不崩且不漏列。"""
    from frago.session import storage
    from frago.session.models import AgentType

    archive = tmp_path / "sessions"
    archive.mkdir()
    monkeypatch.setenv("FRAGO_SESSION_DIR", str(archive))
    monkeypatch.setenv("FRAGO_INCLUDE_NATIVE_IN_CUSTOM_DIR", "1")
    monkeypatch.delenv("FRAGO_SESSION_LIST_LEGACY_ARCHIVE_ONLY", raising=False)
    _patch_session_sources(
        monkeypatch,
        {
            "sess-a": _onto_rec("sess-a"),
            "sess-b": _onto_rec("sess-b", agent_kernel="coreagent", origin="schedule"),
        },
    )

    sessions = storage.list_sessions(limit=50)
    assert {s.session_id for s in sessions} == {"sess-a", "sess-b"}
    assert storage.count_sessions() == 2
    assert storage.count_sessions(agent_type=AgentType.COREAGENT) == 1
