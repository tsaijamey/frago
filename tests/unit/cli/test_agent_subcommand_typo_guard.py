"""Regression tests for #124 and PM-RELEASE-20261224-AGENT-STATUS-RECURSION-1 (G2)."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from frago.cli.agent_command import agent


@pytest.mark.parametrize(
    "typo",
    ["status", "list", "ps", "help", "kill", "logs", "cancel", "info", "show", "version", "STATUS", "LS"],
)
def test_misspelled_single_subcommand_is_rejected_with_nonzero_exit(typo: str) -> None:
    runner = CliRunner()
    result = runner.invoke(agent, [typo])
    assert result.exit_code != 0
    assert "未知子命令" in result.output
    assert "未派出后台 Worker" in result.output
    assert "frago session list" in result.output
    assert "frago session show" in result.output
    assert "frago agent ls" in result.output
    assert "frago agent peek" in result.output


@pytest.mark.parametrize(
    "argv",
    [
        # Preceding options (C2.1)
        ["--json", "status", "core_f8024740f18d4820acfa033331d73c05"],
        ["--wait", "status", "core_f8024740f18d4820acfa033331d73c05"],
        ["--quiet", "list"],
        ["-q", "status"],
        ["--model", "sonnet", "status"],
        ["--model=sonnet", "list"],
        ["--json", "list", "--limit", "10", "--all"],
        # Trailing / unknown subcommand flags (C2.2)
        ["list", "--limit", "10"],
        ["status", "--all"],
        ["status", "--json"],
        ["status", "--dry-run"],
        ["list", "--limit", "10", "--all"],
        # Two-token `<typo> <target>` unquoted & quoted
        ["status", "core_f8024740f18d4820acfa033331d73c05"],
        ["status core_f8024740f18d4820acfa033331d73c05"],
        ["kill", "7e56a77b"],
        ["cancel", "disp-27ee278851da"],
        ["logs", "core_abc123"],
        ["show", "ses_abc12345"],
        ["info", "webui-14b26774"],
        # Quoted with embedded flags (C2.2)
        ["list --limit 10 --all"],
        ["status core_f8024740f18d4820acfa033331d73c05 --json"],
        # 3+ tokens where 2nd token matches Frago entity ID (C2.3)
        ["status", "core_f8024740f18d4820acfa033331d73c05", "detail"],
        ["status", "disp-27ee278851da", "verbose"],
        ["status", "sch_a3062b7e", "history"],
        ["show", "ses_abc12345", "summary"],
        ["info", "webui-14b26774-4618-473e-9a76-463c150c6655", "full"],
        ["logs", "7e56a77b-555c-4c0b-bf0c-c3081c62cd8e", "50"],
        ["logs", "7e56a77b", "50"],
    ],
)
def test_misspelled_subcommand_variants_are_blocked_fail_fast(argv: list[str]) -> None:
    runner = CliRunner()
    result = runner.invoke(agent, argv)
    assert result.exit_code != 0, f"expected rejection for argv={argv!r}, got output={result.output!r}"
    assert "未知子命令" in result.output
    assert "未派出后台 Worker" in result.output


@pytest.mark.parametrize(
    "argv",
    [
        ["status", "of", "repo", "--dry-run"],
        ["status of repo", "--dry-run"],
        ["list all open PRs in this repo", "--json", "--dry-run"],
        ["show me the diff of main branch", "--dry-run"],
    ],
)
def test_multiword_natural_prompt_starting_with_reserved_word_is_not_blocked(
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-word natural-language bare prompts starting with a reserved word must still pass through."""
    monkeypatch.delenv("FRAGO_AGENT_ROLE", raising=False)
    monkeypatch.delenv("FRAGO_CLONE_DEPTH", raising=False)
    monkeypatch.delenv("FRAGO_EMPLOYEE_ID", raising=False)
    runner = CliRunner()
    result = runner.invoke(agent, argv)
    assert "未知子命令" not in result.output


def test_explicit_prompt_file_and_resume_bypass_typo_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit `--prompt-file` or `--resume` must never be blocked by typo guard."""
    monkeypatch.delenv("FRAGO_AGENT_ROLE", raising=False)
    monkeypatch.delenv("FRAGO_CLONE_DEPTH", raising=False)
    monkeypatch.delenv("FRAGO_EMPLOYEE_ID", raising=False)
    pf = tmp_path / "task.md"
    pf.write_text("status core_f8024740f18d4820acfa033331d73c05\n", encoding="utf-8")

    runner = CliRunner()
    res_pf = runner.invoke(agent, ["--prompt-file", str(pf), "--dry-run"])
    assert "未知子命令" not in res_pf.output

    res_resume = runner.invoke(
        agent,
        ["--resume", "core_f8024740f18d4820acfa033331d73c05", "status", "--dry-run"],
    )
    assert "未知子命令" not in res_resume.output
