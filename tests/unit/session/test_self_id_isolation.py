"""Regression tests for #122: cross-kernel session identity isolation."""

from __future__ import annotations

from frago.session.self_id import (
    inherited_session_identity_unset_keys,
    resolve_self,
)


def test_resolve_self_ignores_foreign_kernel_session_id_in_coreagent() -> None:
    """A coreagent child inheriting CLAUDE_CODE_SESSION_ID must resolve its own FRAGO_SESSION_ID."""
    env = {
        "FRAGO_CLI_AGENT": "coreagent",
        "CLAUDE_CODE_SESSION_ID": "parent-claude-session-111",
        "FRAGO_SESSION_ID": "child-coreagent-session-222",
    }
    found = resolve_self(env=env, cwd="/tmp")
    assert found is not None
    assert found.session_id == "child-coreagent-session-222"
    assert found.source == "env:FRAGO_SESSION_ID"
    assert found.agent == "coreagent"


def test_resolve_self_ignores_foreign_claude_id_in_agy() -> None:
    """An agy child inheriting CLAUDE_CODE_SESSION_ID must resolve ANTIGRAVITY_CONVERSATION_ID."""
    env = {
        "FRAGO_CLI_AGENT": "agy",
        "CLAUDE_CODE_SESSION_ID": "parent-claude-session-111",
        "ANTIGRAVITY_CONVERSATION_ID": "child-agy-session-333",
    }
    found = resolve_self(env=env, cwd="/tmp")
    assert found is not None
    assert found.session_id == "child-agy-session-333"
    assert found.source == "env:ANTIGRAVITY_CONVERSATION_ID"
    assert found.agent == "agy"


def test_inherited_session_identity_unset_keys_excludes_explicit_keep() -> None:
    unset_keys = inherited_session_identity_unset_keys(keep={"FRAGO_SESSION_ID", "FRAGO_CLI_AGENT"})
    assert "CLAUDE_CODE_SESSION_ID" in unset_keys
    assert "ANTIGRAVITY_CONVERSATION_ID" in unset_keys
    assert "CODEX_THREAD_ID" in unset_keys
    assert "FRAGO_SESSION_ID" not in unset_keys
    assert "FRAGO_CLI_AGENT" not in unset_keys
