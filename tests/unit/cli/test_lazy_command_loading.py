"""CLI paths that load the shared command module without running a browser."""

from click.testing import CliRunner

from frago.cli.main import cli


def test_browser_help_lists_commands() -> None:
    result = CliRunner().invoke(cli, ["browser", "--help"], catch_exceptions=False)

    assert result.exit_code == 0
    assert "navigate" in result.output


def test_recipe_typo_shows_suggestion_and_example() -> None:
    result = CliRunner().invoke(cli, ["recipe", "execs"], catch_exceptions=False)

    assert result.exit_code == 2
    assert "Did you mean:" in result.output
    assert "frago recipe executions" in result.output
