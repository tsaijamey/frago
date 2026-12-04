"""Regression tests for #124 (PM-RELEASE-20261204-AGENT-CLI-TYPO-GUARD-1)."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from frago.cli.agent_command import agent


@pytest.mark.parametrize("typo", ["status", "list", "ps", "help", "kill", "logs", "STATUS", "LS"])
def test_misspelled_single_subcommand_is_rejected_with_nonzero_exit(typo: str) -> None:
    runner = CliRunner()
    result = runner.invoke(agent, [typo])
    assert result.exit_code != 0
    assert "未知子命令" in result.output
    assert "未派出后台 Worker" in result.output


def test_multiword_prompt_starting_with_status_is_not_blocked() -> None:
    """Multi-word bare prompts starting with a reserved word must still pass through."""
    runner = CliRunner()
    result = runner.invoke(agent, ["status", "of", "repo", "--dry-run"])
    assert "未知子命令" not in result.output
