"""Lightweight CLI bootstrap with fast-path dispatch for latency-critical hooks.

``agy`` invokes ``frago agy-hook --event <EVENT>`` on every SessionStart /
PreInvocation / PreToolUse / PostToolUse / Stop lifecycle event. Dispatching
that single subcommand directly skips importing 45+ unrelated CLI command groups
(and their heavy transitive dependencies), cutting cold-start overhead by ~1s
for all users with zero manual configuration.
"""

from __future__ import annotations

import sys


def cli_entry() -> None:
    """Entry point registered as the ``frago`` console script."""
    argv = sys.argv[1:]
    if (
        len(argv) >= 2
        and argv[0] == "agy-hook"
        and "--help" not in argv
        and "-h" not in argv
    ):
        from frago.cli.agy_hook import run_fast_cli

        raise SystemExit(run_fast_cli(argv[1:]))

    from frago.cli.main import cli

    cli()
