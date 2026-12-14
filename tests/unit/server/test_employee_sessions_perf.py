"""Verify Top-2 employee sessions fast path equivalence, read-only index helpers, and prefetch guard."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from frago.employee import EmployeePostRecord, save_post
from frago.server.routes import workbench as workbench_routes
from frago.server.services import coreagent_runner, tmux_sessions_service, workbench_titles
from frago.session import (
    agy_store,
    async_dispatch,
    codex_store,
    coreagent_store,
    opencode_store,
    record_reader,
    session_index,
    session_origin,
)


@dataclass
class _FakeOntoRec:
    session_id: str
    employee_id: str | None = None
    lifecycle_state: str | None = None
    turn_seq: int = 0
    updated_at: float = 0.0
    family: str | None = None
    origin: str | None = None
    summary: str | None = None


class _FakeOntoService:
    def __init__(self, records: list[_FakeOntoRec] | None = None) -> None:
        self._records = records or []
        self.store = self

    def list_sessions(self) -> list[_FakeOntoRec]:
        return list(self._records)

    def batch_reconcile_states(self, _heals: list[tuple[str, str, str | None, str | None]]) -> None:
        return None


def _write_claude_jsonl(path: Path, sid: str, text: str, *, employee_id: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"type": "user", "timestamp": "2026-11-30T01:00:00Z", "cwd": "/tmp/repo", "message": {"content": text}},
        {"type": "assistant", "timestamp": "2026-11-30T01:00:05Z", "message": {"content": [{"type": "text", "text": f"done:{sid}"}]}},
    ]
    if employee_id:
        rows[0]["frago_employee_id"] = employee_id  # non-breaking extra field; direct emp comes from cache/onto
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    emp_dir = tmp_path / "employees"
    emp_dir.mkdir(parents=True, exist_ok=True)
    frago_home = tmp_path / "frago_home"
    frago_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
    monkeypatch.setenv("FRAGO_HOME", str(frago_home))

    claude_dir = tmp_path / "claude_projects"
    core_dir = tmp_path / "coreagent_sessions"
    codex_home = tmp_path / "codex_home"
    codex_dir = codex_home / "sessions"
    agy_app_dir = tmp_path / "agy_app"
    agy_brain_dir = tmp_path / "agy_brain"
    for d in (claude_dir, core_dir, codex_dir, agy_app_dir, agy_brain_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(session_index, "CLAUDE_PROJECTS_DIR", claude_dir)
    monkeypatch.setattr(session_index, "CACHE_FILE", tmp_path / "cache_claude.json")
    monkeypatch.setattr(session_index, "COREAGENT_CACHE_FILE", tmp_path / "cache_coreagent.json")
    monkeypatch.setattr(session_index, "OPENCODE_CACHE_FILE", tmp_path / "cache_opencode.json")
    monkeypatch.setattr(session_index, "CODEX_CACHE_FILE", tmp_path / "cache_codex.json")
    monkeypatch.setattr(session_index, "AGY_CACHE_FILE", tmp_path / "cache_agy.json")
    monkeypatch.setattr(coreagent_store, "sessions_root", lambda: core_dir)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(codex_store, "BINDINGS_PATH", tmp_path / "codex_bindings.json")
    monkeypatch.setenv("FRAGO_OPENCODE_DB", str(tmp_path / "missing_opencode.db"))
    monkeypatch.setattr(opencode_store, "BINDINGS_PATH", tmp_path / "opencode_bindings.json")
    monkeypatch.setattr(agy_store, "BINDINGS_PATH", tmp_path / "agy_bindings.json")
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(agy_app_dir))
    monkeypatch.setenv("FRAGO_AGY_BRAIN_DIR", str(agy_brain_dir))
    monkeypatch.setattr(session_origin, "LAUNCH_LEDGER", tmp_path / "agent_launches.json")
    monkeypatch.setattr(session_origin, "PARENT_SCAN_CACHE", tmp_path / "agent_parent_scan.json")
    monkeypatch.setattr(workbench_titles, "TITLES_FILE", tmp_path / "workbench_titles.json")
    monkeypatch.setattr(workbench_titles, "_LEGACY_FILE_CACHE", None)

    session_origin.clear_cache()
    session_index.clear_cache()
    async_dispatch.clear_dispatch_cache()
    return tmp_path


def test_for_ids_helpers_never_overwrite_full_disk_caches(isolated_env: Path) -> None:
    claude_dir = session_index.CLAUDE_PROJECTS_DIR
    p1 = claude_dir / "proj" / "s-1.jsonl"
    p2 = claude_dir / "proj" / "s-2.jsonl"
    _write_claude_jsonl(p1, "s-1", "first task")
    _write_claude_jsonl(p2, "s-2", "second task")

    # Populate full Claude cache (2 entries)
    full = session_index.list_session_summaries(claude_dir, session_index.CACHE_FILE)
    assert {s.sid for s in full} == {"s-1", "s-2"}
    full_cache_raw = session_index.CACHE_FILE.read_text(encoding="utf-8")

    # Inject employee_id into cache entry for s-1 to verify cached_employee_hints reads it
    cache_data = json.loads(full_cache_raw)
    cache_data["entries"][str(p1)]["employee_id"] = "dev-bot"
    session_index.CACHE_FILE.write_text(json.dumps(cache_data), encoding="utf-8")
    with session_index._MEM_INDEX_LOCK:
        session_index._MEM_INDEX_CACHE.clear()

    hints = session_index.cached_employee_hints()
    assert hints.caches_populated is True
    assert hints.emp_by_sid.get("s-1") == "dev-bot"
    assert hints.family_by_sid.get("s-1") == "claude-code"

    # Query subset ["s-1"] via *_for_ids: must return only s-1 AND leave both entries in disk cache
    before_bytes = session_index.CACHE_FILE.read_text(encoding="utf-8")
    subset = session_index.list_session_summaries_for_ids(
        ["s-1"], path_hints=hints.claude_paths
    )
    assert [s.sid for s in subset] == ["s-1"]
    assert session_index.CACHE_FILE.read_text(encoding="utf-8") == before_bytes


def test_list_sessions_for_ids_equivalence_across_stores(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude_dir = session_index.CLAUDE_PROJECTS_DIR
    _write_claude_jsonl(claude_dir / "proj" / "s-cc.jsonl", "s-cc", "claude hello")
    _write_claude_jsonl(claude_dir / "proj" / "s-cc-other.jsonl", "s-cc-other", "claude other")

    # Codex rollout
    cx_path = (
        codex_store.sessions_root()
        / "2026"
        / "11"
        / "30"
        / "rollout-2026-11-30T01-00-00-cx-1.jsonl"
    )
    cx_path.parent.mkdir(parents=True, exist_ok=True)
    cx_path.write_text(
        json.dumps({"timestamp": "2026-11-30T01:00:00Z", "type": "session_meta", "payload": {"id": "cx-1", "cwd": "/tmp/cx"}})
        + "\n"
        + json.dumps({"timestamp": "2026-11-30T01:00:05Z", "type": "event_msg", "payload": {"type": "user_message", "message": "codex task"}})
        + "\n",
        encoding="utf-8",
    )

    # Opencode SQLite DB
    oc_db = isolated_env / "opencode.db"
    monkeypatch.setenv("FRAGO_OPENCODE_DB", str(oc_db))
    conn = sqlite3.connect(oc_db)
    try:
        conn.execute(
            "CREATE TABLE session (id text PRIMARY KEY, title text, directory text, time_created integer, time_updated integer)"
        )
        conn.execute(
            "INSERT INTO session VALUES (?, ?, ?, ?, ?)",
            ("ses_oc1", "OC title", "/tmp/oc", 1_700_000_000_000, 1_700_000_100_000),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(
        "frago.session.service.get_default_session_service",
        lambda: _FakeOntoService([]),
    )

    # Warm all caches via full list_sessions()
    full_cards = {c.session_id: c for c in record_reader.list_sessions()}
    assert {"s-cc", "s-cc-other", "cx-1", "ses_oc1"}.issubset(full_cards)

    hints = session_index.cached_employee_hints()
    subset_cards = record_reader.list_sessions_for_ids(
        ["s-cc", "cx-1", "ses_oc1"],
        hints=hints,
    )
    subset_by_id = {c.session_id: c for c in subset_cards}
    assert set(subset_by_id) == {"s-cc", "cx-1", "ses_oc1"}

    for sid in ("s-cc", "cx-1", "ses_oc1"):
        a = full_cards[sid]
        b = subset_by_id[sid]
        assert (b.family, b.title, b.directory, b.created_at, b.status) == (
            a.family,
            a.title,
            a.directory,
            a.created_at,
            a.status,
        )


def test_employee_sessions_fast_path_matches_full_path_100_percent(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    save_post(
        EmployeePostRecord(
            member_post_id="dev-bot",
            title="Dev Bot",
            color="violet",
            active_session_ids=["s-slot"],
        )
    )
    save_post(EmployeePostRecord(member_post_id="other-bot", title="Other Bot", color="ocean"))

    claude_dir = session_index.CLAUDE_PROJECTS_DIR
    all_sids = [
        "s-direct",
        "s-onto",
        "s-slot",
        "w-mid",
        "s-grandchild",
        "w-running",
        "s-dispatch-target",
        "s-other",
        "s-unrelated",
    ]
    for sid in all_sids:
        _write_claude_jsonl(claude_dir / "proj" / f"{sid}.jsonl", sid, f"prompt {sid}")

    # Lineage:
    # - s-direct -> w-mid (worker) -> s-grandchild (human/branch): s-grandchild MUST appear, w-mid MUST NOT
    # - s-direct -> w-running (worker, running in tmux): excluded from output, sets has_running_worker=True on s-direct
    # - s-other -> s-other-child: stopped at other-bot
    session_origin.record_relation(
        kind="dispatch",
        child_session_id="w-mid",
        parent_session_id="s-direct",
        agent_type="claude",
        cwd="/tmp/repo",
    )
    session_origin.record_relation(
        kind="branch",
        child_session_id="s-grandchild",
        parent_session_id="w-mid",
        agent_type="claude",
        cwd="/tmp/repo",
    )
    session_origin.record_relation(
        kind="dispatch",
        child_session_id="w-running",
        parent_session_id="s-direct",
        agent_type="claude",
        cwd="/tmp/repo",
    )
    session_origin.clear_cache()

    # Active dispatch job from s-slot -> s-dispatch-target (running in tmux)
    async_dispatch.save_dispatch_job(
        async_dispatch.AsyncDispatchJob(
            job_id="job-active-1",
            kind="worker",
            mode="new",
            caller_session_id="s-slot",
            caller_employee_id="dev-bot",
            caller_cwd="/tmp/repo",
            target_session_id="s-dispatch-target",
            target_name=None,
            employee_id=None,
            agent="claude",
            cwd="/tmp/repo",
            prompt="run",
            task_summary="run",
            status="running",
        )
    )

    # Custom per-session title on s-direct
    workbench_titles.set_title("s-direct", "Custom Direct Title", family="claude-code")

    onto_records = [
        _FakeOntoRec(session_id="s-direct", employee_id="dev-bot", lifecycle_state="completed", family="claude-code"),
        _FakeOntoRec(session_id="s-onto", employee_id="dev-bot", lifecycle_state="awaiting_input", family="claude-code"),
        _FakeOntoRec(session_id="s-other", employee_id="other-bot", lifecycle_state="completed", family="claude-code"),
    ]
    monkeypatch.setattr(
        "frago.session.service.get_default_session_service",
        lambda: _FakeOntoService(onto_records),
    )
    monkeypatch.setattr(
        tmux_sessions_service,
        "open_session_names",
        lambda: {"frago-agent-w-running", "frago-agent-s-dispatch-target"},
    )
    monkeypatch.setattr(coreagent_runner, "live_states", lambda: {})
    monkeypatch.setattr("frago.server.routes.workbench.workbench_groups.local_ops_session_ids", lambda: set())
    monkeypatch.setattr(workbench_routes, "_observer_slots_state", lambda _sid, _fam: (False, False))
    monkeypatch.setattr(workbench_routes, "_keep_watching_only", lambda _alive: None)

    # Warm disk cache once
    record_reader.list_sessions()

    from frago.server.app import create_app

    client = TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))

    # 1. Fast path response (forbid full list_session_summaries to prove fast path runs
    # while preserving record_reader.list_sessions is _DEFAULT_RECORD_READER_LIST_SESSIONS)
    orig_list_summaries = session_index.list_session_summaries
    monkeypatch.setattr(
        session_index,
        "list_session_summaries",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("Fast path should not call full list_session_summaries")
        ),
    )
    fast_res = client.get("/api/employees/dev-bot/sessions?limit=20&offset=0")
    assert fast_res.status_code == 200
    fast_body = fast_res.json()

    fast_ids = [s["session_id"] for s in fast_body["sessions"]]
    assert set(fast_ids) == {"s-direct", "s-onto", "s-slot", "s-grandchild"}
    assert "w-mid" not in fast_ids
    assert "w-running" not in fast_ids
    assert "s-other" not in fast_ids
    assert "s-unrelated" not in fast_ids

    by_id = {s["session_id"]: s for s in fast_body["sessions"]}
    assert by_id["s-direct"]["title"] == "Custom Direct Title"
    assert by_id["s-direct"]["has_running_worker"] is True
    assert by_id["s-slot"]["has_running_worker"] is True

    # 2. Force fallback to full path (invalidate caches) and compare 100% equality
    monkeypatch.setattr(session_index, "list_session_summaries", orig_list_summaries)
    session_index.clear_cache()
    full_res = client.get("/api/employees/dev-bot/sessions?limit=20&offset=0")
    assert full_res.status_code == 200
    full_body = full_res.json()

    assert fast_body["total"] == full_body["total"]
    assert fast_body["active_count"] == full_body["active_count"]
    assert fast_body["completed_count"] == full_body["completed_count"]
    assert fast_body["has_more"] == full_body["has_more"]
    assert [s["session_id"] for s in fast_body["sessions"]] == [
        s["session_id"] for s in full_body["sessions"]
    ]
    assert fast_body["sessions"] == full_body["sessions"]


def test_client_index_html_prefetch_route_guard() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    for rel in ("src/frago/client/index.html", "src/frago/server/assets/index.html"):
        html = (repo_root / rel).read_text(encoding="utf-8")
        assert "/api/workbench/sessions?window_hours=24" in html
        assert "shouldPrefetch" in html
        assert "#/sessions" in html
        # Confirm guard wraps the fetch call rather than unconditionally fetching
        assert "if (shouldPrefetch)" in html
