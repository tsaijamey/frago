"""Regression tests for #123: agy concurrent claim isolation, strict workspace verification, and short-prompt claiming."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from frago.session import agy_store


def _write_transcript(app_dir: Path, cid: str, content: str, created_at: str = "2026-12-17T01:00:00Z") -> Path:
    path = app_dir / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "step_index": 0,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": created_at,
        "content": content,
    }
    path.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _write_history(app_dir: Path, entries: list[dict[str, str]]) -> None:
    path = app_dir / "history.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in entries) + "\n",
        encoding="utf-8",
    )


def _write_last_conversations(app_dir: Path, mapping: dict[str, str]) -> None:
    path = app_dir / "cache" / "last_conversations.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(mapping, ensure_ascii=False), encoding="utf-8")


def _write_summaries_db(app_dir: Path, rows: list[tuple[str, str, str]]) -> None:
    """rows: [(cid, workspace_path, last_modified_time_iso), ...]"""
    db_path = app_dir / "conversation_summaries.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT DEFAULT '',
                preview TEXT DEFAULT '',
                workspace_uris TEXT DEFAULT '',
                last_modified_time TEXT DEFAULT '',
                last_user_input_time TEXT DEFAULT '',
                step_count INTEGER DEFAULT 0
            )
            """
        )
        for cid, ws, ts in rows:
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, '', '', ?, ?, ?, 1)",
                (cid, json.dumps([f"file://{ws}"]), ts, ts),
            )
        conn.commit()
    finally:
        conn.close()


def test_put_binding_rejects_duplicate_conversation_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two different frago handles must never be bound to the same agy conversation_id."""
    monkeypatch.setattr(agy_store, "BINDINGS_PATH", tmp_path / "agy-sessions.json")
    assert agy_store.put_binding("handle-a", "conv-123", "/tmp/work") is True
    assert agy_store.put_binding("handle-b", "conv-123", "/tmp/work") is False
    assert agy_store.get_binding("handle-a") == "conv-123"
    assert agy_store.get_binding("handle-b") is None


def test_claim_conversation_returns_none_on_concurrent_ambiguity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """When multiple fresh unclaimed transcripts exist in the same cwd without unique match, do not guess."""
    monkeypatch.setattr(agy_store, "BINDINGS_PATH", tmp_path / "agy-sessions.json")
    fresh = [
        (1000.0, "conv-a", "prompt for alpha"),
        (1001.0, "conv-b", "prompt for beta"),
    ]
    with (
        patch.object(agy_store, "list_conversations", return_value=[]),
        patch.object(agy_store, "_iter_fresh_unclaimed_transcripts", return_value=fresh),
        patch.object(agy_store, "_last_conversation_for", return_value="conv-a"),
    ):
        # No handle or tail matches -> with 2 concurrent transcripts, must return None instead of guessing conv-a
        res = agy_store.claim_conversation("/tmp/work", 900_000, handle="handle-gamma")
        assert res is None

        # Unique prompt_tail match -> succeeds even for short prompt
        res_b = agy_store.claim_conversation(
            "/tmp/work", 900_000, handle="handle-beta", prompt_tail="for beta"
        )
        assert res_b == "conv-b"


def test_cross_directory_same_tail_never_hijacked_via_last_conversations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before summary DB flushes, a session recorded under /dir/b in last_conversations.json
    must never be hijacked by /dir/a even when both use the exact same prompt_tail."""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
    dir_a = str(tmp_path / "proj-a")
    dir_b = str(tmp_path / "proj-b")
    shared_tail = "请汇总今天的状态并回复结论"

    _write_transcript(tmp_path, "conv-dir-b", f"<USER_REQUEST>{shared_tail}</USER_REQUEST>")
    _write_last_conversations(tmp_path, {dir_b: "conv-dir-b"})

    since_ms = 1_797_469_000_000  # before 2026-12-17T01:00:00Z
    assert (
        agy_store.claim_conversation(
            dir_a, since_ms, prompt_tail=shared_tail, handle="handle-proj-a"
        )
        is None
    )
    assert (
        agy_store.claim_conversation(
            dir_b, since_ms, prompt_tail=shared_tail, handle="handle-proj-b"
        )
        == "conv-dir-b"
    )


def test_cross_directory_same_tail_ambiguous_history_blocks_unverified_hijack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When history.jsonl shows BOTH /dir/a and /dir/b submitted the same prompt_tail,
    an unverified transcript (not yet in summaries DB or last_conversations.json) must not be hijacked;
    once /dir/a's own session gets workspace confirmation, /dir/a claims only its own session."""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
    dir_a = str(tmp_path / "proj-a")
    dir_b = str(tmp_path / "proj-b")
    shared_tail = "请按规范输出今日巡检日报"

    # Only /dir/b's transcript has flushed so far (summary DB still lagging)
    _write_transcript(tmp_path, "conv-b-only", f"<USER_REQUEST>{shared_tail}</USER_REQUEST>")
    _write_history(
        tmp_path,
        [
            {"timestamp": "2026-12-17T01:00:00Z", "workspace": dir_b, "text": shared_tail},
            {"timestamp": "2026-12-17T01:00:01Z", "workspace": dir_a, "text": shared_tail},
        ],
    )

    since_ms = 1_797_469_000_000
    assert (
        agy_store.claim_conversation(
            dir_a, since_ms, prompt_tail=shared_tail, handle="handle-proj-a"
        )
        is None
    )

    # Now /dir/a's transcript flushes AND gets directory confirmation in summaries DB
    _write_transcript(tmp_path, "conv-a-own", f"<USER_REQUEST>{shared_tail}</USER_REQUEST>")
    _write_summaries_db(
        tmp_path,
        [
            ("conv-b-only", dir_b, "2026-12-17 01:00:00.000000+00:00"),
            ("conv-a-own", dir_a, "2026-12-17 01:00:01.000000+00:00"),
        ],
    )
    assert (
        agy_store.claim_conversation(
            dir_a, since_ms, prompt_tail=shared_tail, handle="handle-proj-a"
        )
        == "conv-a-own"
    )
    assert (
        agy_store.claim_conversation(
            dir_b, since_ms, prompt_tail=shared_tail, handle="handle-proj-b"
        )
        == "conv-b-only"
    )


def test_same_directory_concurrent_claim_never_steals_mismatched_prompt_or_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In the same directory, if session-1's transcript already exists with a different prompt
    (or different spooled handle) and session-2's transcript hasn't flushed yet,
    session-2 must NOT steal session-1 via Stage 2/3/4 fallback heuristics."""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
    work_dir = str(tmp_path / "shared-repo")

    _write_transcript(
        tmp_path,
        "conv-alpha",
        "<USER_REQUEST>请先读文件：/tmp/employee-handle_alpha_01-1797469000000-1.md\n排查登录报错</USER_REQUEST>",
    )
    _write_last_conversations(tmp_path, {work_dir: "conv-alpha"})
    _write_summaries_db(
        tmp_path,
        [("conv-alpha", work_dir, "2026-12-17 01:00:00.000000+00:00")],
    )
    _write_history(
        tmp_path,
        [
            {"timestamp": "2026-12-17T01:00:00Z", "workspace": work_dir, "text": "排查登录报错"},
        ],
    )

    since_ms = 1_797_469_000_000
    # Session-2 has different handle AND different prompt_tail: must NOT steal conv-alpha
    assert (
        agy_store.claim_conversation(
            work_dir, since_ms, prompt_tail="核查账单差异", handle="handle_beta_02"
        )
        is None
    )
    # Even if prompt_tail happened to collide, mismatched embedded spool handle must block stealing
    assert (
        agy_store.claim_conversation(
            work_dir, since_ms, prompt_tail="排查登录报错", handle="handle_beta_02"
        )
        is None
    )

    # Once session-2's transcript arrives, both claim accurately without cross-binding
    _write_transcript(
        tmp_path,
        "conv-beta",
        "<USER_REQUEST>请先读文件：/tmp/employee-handle_beta_02-1797469001000-2.md\n核查账单差异</USER_REQUEST>",
        created_at="2026-12-17T01:00:01Z",
    )
    assert (
        agy_store.claim_and_bind(
            "handle_beta_02", work_dir, since_ms, prompt_tail="核查账单差异"
        )
        == "conv-beta"
    )
    assert (
        agy_store.claim_and_bind(
            "handle_alpha_01", work_dir, since_ms, prompt_tail="排查登录报错"
        )
        == "conv-alpha"
    )


def test_short_prompt_claims_accurately_within_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Short prompts (e.g. '继续', '查状态') still claim accurately in same-directory
    and concurrent scenarios when uniquely matched."""
    monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
    work_dir = str(tmp_path / "repo")

    _write_transcript(tmp_path, "conv-short-1", "<USER_REQUEST>查状态</USER_REQUEST>")
    _write_transcript(
        tmp_path, "conv-short-2", "<USER_REQUEST>跑测试</USER_REQUEST>", created_at="2026-12-17T01:00:01Z"
    )
    _write_history(
        tmp_path,
        [
            {"timestamp": "2026-12-17T01:00:00Z", "workspace": work_dir, "text": "查状态"},
            {"timestamp": "2026-12-17T01:00:01Z", "workspace": work_dir, "text": "跑测试"},
        ],
    )

    since_ms = 1_797_469_000_000
    assert (
        agy_store.claim_and_bind("short-h1", work_dir, since_ms, prompt_tail="查状态")
        == "conv-short-1"
    )
    assert (
        agy_store.claim_and_bind("short-h2", work_dir, since_ms, prompt_tail="跑测试")
        == "conv-short-2"
    )

