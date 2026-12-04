"""Regression tests for #123: agy concurrent claim isolation and unique-match guard."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from frago.session import agy_store


def test_put_binding_rejects_duplicate_conversation_id(tmp_path: Path, monkeypatch) -> None:
    """Two different frago handles must never be bound to the same agy conversation_id."""
    monkeypatch.setattr(agy_store, "BINDINGS_PATH", tmp_path / "agy-sessions.json")
    assert agy_store.put_binding("handle-a", "conv-123", "/tmp/work") is True
    assert agy_store.put_binding("handle-b", "conv-123", "/tmp/work") is False
    assert agy_store.get_binding("handle-a") == "conv-123"
    assert agy_store.get_binding("handle-b") is None


def test_claim_conversation_returns_none_on_concurrent_ambiguity(tmp_path: Path, monkeypatch) -> None:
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
