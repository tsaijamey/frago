"""Regression tests for #160: IsDaemon exemption, network-disconnect fast-fail, and poll caching."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from frago.agent_driver.drivers import agy as agy_driver
from frago.session import agy_store

CID = "16000000-aaaa-4bbb-8ccc-000000000160"
READY_PANE = "╭────────────────────────────╮\n> \n────────────────────────────\n? for shortcuts\n"
DAEMON_FOOTER_PANE = "╭────────────────────────────╮\n⚠ Error: dial tcp: no such host\n────────────────────────────\nesc to cancel\n"
BUSY_SPINNER_PANE = "╭────────────────────────────╮\n⚠ Error: connection refused\n⣻  Generating...\n> \n────────────────────────────\nesc to cancel\n"


def _write_transcript(app_dir: Path, records: list[dict], cid: str = CID) -> Path:
    path = app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    return path


def test_is_daemon_tool_call_exempted_from_pending_bg_tasks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_command(IsDaemon=true) must NOT enter pending_bg_tasks, while normal bg commands still do."""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
    agy_store.clear_poll_caches()

    # 1) Pure IsDaemon=true command via PLANNER_RESPONSE.tool_calls -> done immediately once replied
    _write_transcript(
        tmp_path,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>start dev server</USER_REQUEST>"},
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {
                        "id": "call-daemon-1",
                        "name": "default_api:run_command",
                        "args": {"CommandLine": "npm run dev", "IsDaemon": True, "WaitMsBeforeAsync": 500},
                    }
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "RUN_COMMAND",
                "status": "RUNNING",
                "tool_call_id": "call-daemon-1",
                "content": f"Tool is running as a background task with task id: {CID}/task-1\n",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "Dev server started in background on port 5173.",
            },
        ],
    )
    turn = agy_store.latest_turn(CID)
    assert turn is not None
    assert turn.done is True
    assert turn.pending_bg_tasks is False
    assert "port 5173" in turn.text

    # 2) Mixed IsDaemon=true + IsDaemon=false in same PLANNER_RESPONSE -> only non-daemon blocks
    mixed_cid = "16000000-aaaa-4bbb-8ccc-000000000161"
    _write_transcript(
        tmp_path,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>start & test</USER_REQUEST>"},
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "tool_calls": [
                    {
                        "name": "run_command",
                        "args": {"CommandLine": "npm run dev", "IsDaemon": True},
                    },
                    {
                        "name": "run_command",
                        "args": {"CommandLine": "pytest", "IsDaemon": False},
                    },
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "RUN_COMMAND",
                "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {mixed_cid}/task-daemon\n",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "RUN_COMMAND",
                "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {mixed_cid}/task-pytest\n",
            },
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "Waiting for pytest to complete.",
            },
        ],
        cid=mixed_cid,
    )
    mid = agy_store.latest_turn(mixed_cid)
    assert mid is not None
    assert mid.done is False
    assert mid.pending_bg_tasks is True

    # 3) Inline IsDaemon=true marker on RUNNING record without preceding PLANNER_RESPONSE
    inline_cid = "16000000-aaaa-4bbb-8ccc-000000000162"
    _write_transcript(
        tmp_path,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>watch</USER_REQUEST>"},
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "RUN_COMMAND",
                "status": "RUNNING",
                "content": (
                    f"Tool is running as a background task with task id: {inline_cid}/task-d\n"
                    "IsDaemon=true\n"
                ),
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "Watcher daemon running.",
            },
        ],
        cid=inline_cid,
    )
    inline_turn = agy_store.latest_turn(inline_cid)
    assert inline_turn is not None
    assert inline_turn.done is True
    assert inline_turn.pending_bg_tasks is False


def test_network_disconnect_system_error_and_banner_fail_fast_without_600s_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fatal network SYSTEM ERROR_MESSAGE fails fast even when footer still shows esc to cancel (no spinner);
    fatal pane banner also fails fast on ready pane, but never while Generating... spinner is active."""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
    agy_store.clear_poll_caches()
    monkeypatch.setattr(agy_driver, "_bound_session_id", lambda _s: CID)
    monkeypatch.setattr(agy_driver, "_claim_once", lambda _s: CID)

    _write_transcript(
        tmp_path,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>check</USER_REQUEST>"},
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "RUN_COMMAND",
                "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {CID}/task-bg\n",
            },
            {
                "step_index": 2,
                "source": "SYSTEM",
                "type": "ERROR_MESSAGE",
                "error": "Post https://api.example.com: dial tcp: lookup api.example.com: no such host",
            },
        ],
    )

    class _PaneSession:
        def __init__(self, pane: str) -> None:
            self.session_id = CID
            self.cwd = str(tmp_path)
            self.native_session_id = True
            self._poll_interval_s = 0.0
            self._pane = pane

        def capture_pane(self) -> str:
            return self._pane

        def has_live_agent(self) -> bool:
            return True

    # 1) Footer stuck on 'esc to cancel' (not READY_PANE), no spinner -> must still fail fast!
    verdict = agy_driver._completion_probe(_PaneSession(DAEMON_FOOTER_PANE))
    assert verdict is not None
    assert verdict.done is True
    assert verdict.status == "error"
    assert "no such host" in (verdict.text or "")

    # 2) While Generating... spinner is active, do NOT prematurely abort
    verdict_busy = agy_driver._completion_probe(_PaneSession(BUSY_SPINNER_PANE))
    assert verdict_busy is not None
    assert verdict_busy.done is False

    # 3) Fatal network error banner on ready pane even before SYSTEM ERROR_MESSAGE lands in transcript
    _write_transcript(
        tmp_path,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>check2</USER_REQUEST>"},
        ],
    )
    banner_pane = (
        "╭────────────────────────────╮\n"
        "⚠ Error: connection refused (ECONNREFUSED)\n"
        "> \n"
        "────────────────────────────\n"
        "? for shortcuts\n"
    )
    verdict_banner = agy_driver._completion_probe(_PaneSession(banner_pane))
    assert verdict_banner is not None
    assert verdict_banner.done is True
    assert verdict_banner.status == "error"
    assert "ECONNREFUSED" in (verdict_banner.text or "")


def test_latest_turn_and_session_model_poll_caches_skip_redundant_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unchanged transcript.jsonl and conversations/<cid>.db hit stat-keyed cache on repeated polls,
    and invalidate immediately when file metadata changes."""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
    agy_store.clear_poll_caches()

    _write_transcript(
        tmp_path,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>hello</USER_REQUEST>"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "world"},
        ],
    )

    parse_calls = 0
    orig_iter = agy_store._iter_records

    def _counting_iter(path: Path, *, tail_bytes: int | None = None):
        nonlocal parse_calls
        parse_calls += 1
        return orig_iter(path, tail_bytes=tail_bytes)

    monkeypatch.setattr(agy_store, "_iter_records", _counting_iter)

    t1 = agy_store.latest_turn(CID)
    t2 = agy_store.latest_turn(CID)
    t3 = agy_store.latest_turn(CID)
    assert t1 == t2 == t3
    assert t1 is not None and t1.done is True and t1.text == "world"
    assert parse_calls == 1

    # Appending new turn invalidates cache immediately
    _write_transcript(
        tmp_path,
        [
            {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>hello</USER_REQUEST>"},
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "world"},
            {"step_index": 2, "type": "USER_INPUT", "content": "<USER_REQUEST>next</USER_REQUEST>"},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "updated"},
        ],
    )
    t4 = agy_store.latest_turn(CID)
    assert t4 is not None and t4.text == "updated"
    assert parse_calls == 2

    # session_model protobuf sqlite cache
    db_path = tmp_path / "conversations" / f"{CID}.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
        conn.execute("INSERT INTO gen_metadata VALUES (0, ?)", (b"\x0a\x16gemini-4-argon-high\x00",))
        conn.commit()
    finally:
        conn.close()

    connect_calls = 0
    orig_connect = agy_store.sqlite3.connect

    def _counting_connect(*args, **kwargs):
        nonlocal connect_calls
        connect_calls += 1
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(agy_store.sqlite3, "connect", _counting_connect)

    m1 = agy_store.session_model(CID)
    m2 = agy_store.session_model(CID)
    m3 = agy_store.session_model(CID)
    assert m1 == m2 == m3 == "gemini-4-argon-high"
    assert connect_calls == 1
