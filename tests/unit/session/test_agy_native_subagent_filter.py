"""Unit tests for PM-RELEASE-20261204-P0P1-RELIABILITY-1 [P1]:
- AgyConversation captures parent_conversation_id, nesting_depth, agent_name
- Legacy conversation_summaries.db missing new columns degrades gracefully
- list_conversations() excludes native subagents by default (with include_native_subagents=True switch)
- claim_conversation() hard-excludes native subagents across all 4 stages
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from frago.session import agy_store


def _create_summaries_db(
    db_path: Path,
    rows: list[tuple],
    *,
    legacy_schema: bool = False,
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        if legacy_schema:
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
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        else:
            conn.execute(
                """
                CREATE TABLE conversation_summaries (
                    conversation_id TEXT PRIMARY KEY,
                    title TEXT DEFAULT '',
                    preview TEXT DEFAULT '',
                    workspace_uris TEXT DEFAULT '',
                    last_modified_time TEXT DEFAULT '',
                    last_user_input_time TEXT DEFAULT '',
                    step_count INTEGER DEFAULT 0,
                    parent_conversation_id TEXT DEFAULT '',
                    nesting_depth INTEGER DEFAULT 0,
                    agent_name TEXT DEFAULT ''
                )
                """
            )
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
        conn.commit()
    finally:
        conn.close()


class TestP1AgyNativeSubagentFilter:
    def test_list_conversations_excludes_native_subagents_and_supports_debug_switch(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
        ws = json.dumps(["file:///Users/frago/Repos/frago"])
        _create_summaries_db(
            tmp_path / "conversation_summaries.db",
            [
                ("main-conv-001", "Main", "hi", ws, "2026-12-04 01:00:00+00:00", "2026-12-04 01:00:00+00:00", 5, "", 0, ""),
                # run_workflow subagent: parent='' and depth=0, only agent_name='self'
                ("wf-sub-368017d6", "Sub WF", "task", ws, "2026-12-04 01:05:00+00:00", "2026-12-04 01:05:00+00:00", 3, "", 0, "self"),
                # invoke_subagent: parent set, depth=1, agent_name='research'
                ("res-sub-002", "Sub Res", "search", ws, "2026-12-04 01:06:00+00:00", "2026-12-04 01:06:00+00:00", 4, "main-conv-001", 1, "research"),
                # parent-only subagent
                ("par-sub-003", "Sub Par", "p", ws, "2026-12-04 01:07:00+00:00", "2026-12-04 01:07:00+00:00", 2, "main-conv-001", 0, ""),
            ],
        )

        default_list = agy_store.list_conversations()
        assert [c.conversation_id for c in default_list] == ["main-conv-001"]
        assert default_list[0].is_native_subagent is False

        all_list = agy_store.list_conversations(include_native_subagents=True)
        assert {c.conversation_id for c in all_list} == {
            "main-conv-001",
            "wf-sub-368017d6",
            "res-sub-002",
            "par-sub-003",
        }
        by_id = {c.conversation_id: c for c in all_list}
        assert by_id["wf-sub-368017d6"].is_native_subagent is True
        assert by_id["wf-sub-368017d6"].agent_name == "self"
        assert by_id["res-sub-002"].is_native_subagent is True
        assert by_id["res-sub-002"].nesting_depth == 1
        assert by_id["par-sub-003"].is_native_subagent is True
        assert by_id["par-sub-003"].parent_conversation_id == "main-conv-001"

    def test_claim_conversation_hard_excludes_native_subagents_all_stages(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
        work_dir = str(tmp_path / "repo")
        ws = json.dumps([f"file://{work_dir}"])
        _create_summaries_db(
            tmp_path / "conversation_summaries.db",
            [
                ("wf-sub-368017d6", "Sub WF", "task", ws, "2026-12-04 02:00:00+00:00", "2026-12-04 02:00:00+00:00", 3, "", 0, "self"),
                ("res-sub-002", "Sub Res", "search", ws, "2026-12-04 02:01:00+00:00", "2026-12-04 02:01:00+00:00", 4, "main-parent", 1, "research"),
            ],
        )
        # Poison Stage 2 (last_conversations.json) with native subagent
        cache_path = tmp_path / "cache" / "last_conversations.json"
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({work_dir: "wf-sub-368017d6"}), encoding="utf-8")

        # Poison Stage 1 (live transcript) with matching handle
        t_path = tmp_path / "brain" / "wf-sub-368017d6" / ".system_generated" / "logs" / "transcript.jsonl"
        t_path.parent.mkdir(parents=True, exist_ok=True)
        t_path.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "handle_xyz123 prompt tail", "created_at": "2026-12-04T02:00:00Z"}) + "\n",
            encoding="utf-8",
        )

        # None of the 4 stages may claim a native subagent
        since_ms = 1_796_340_000_000  # before 2026-12-04T02:00:00Z
        claimed = agy_store.claim_conversation(
            work_dir,
            since_ms,
            prompt_tail="prompt tail",
            handle="handle_xyz123",
        )
        assert claimed is None

        # Adding a genuine main session allows claiming ONLY the genuine main session
        conn = sqlite3.connect(str(tmp_path / "conversation_summaries.db"))
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("real-main-999", "Real", "hi", ws, "2026-12-04 02:02:00+00:00", "2026-12-04 02:02:00+00:00", 1, "", 0, ""),
        )
        conn.commit()
        conn.close()

        claimed2 = agy_store.claim_conversation(work_dir, since_ms)
        assert claimed2 == "real-main-999"

    def test_legacy_summaries_db_without_new_columns_degrades_gracefully(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
        ws = json.dumps(["file:///Users/frago/Repos/frago"])
        _create_summaries_db(
            tmp_path / "conversation_summaries.db",
            [
                ("legacy-conv-001", "Legacy", "hello", ws, "2026-12-04 01:00:00+00:00", "2026-12-04 01:00:00+00:00", 2),
            ],
            legacy_schema=True,
        )

        convs = agy_store.list_conversations()
        assert len(convs) == 1
        assert convs[0].conversation_id == "legacy-conv-001"
        assert convs[0].parent_conversation_id == ""
        assert convs[0].nesting_depth == 0
        assert convs[0].agent_name == ""
        assert convs[0].is_native_subagent is False
