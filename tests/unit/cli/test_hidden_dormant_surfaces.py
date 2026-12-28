"""Verification that dormant internal CLI commands, routes, and sync logs stay hidden.

Covers release gate PM-RELEASE-20261228-HIDE-FRIENDS-SURFACE-1:
1. Top-level CLI help, unknown-command listings, typo suggestions, and command
   enumeration omit dormant hidden subcommands (both before and after lazy load).
2. FastAPI OpenAPI schema at `/api/openapi.json` returns 200 and omits dormant
   internal routes and tags.
3. Dormant background sync lifecycle logs at DEBUG level rather than INFO.
4. Direct command resolution remains intact for dormant internal unit tests.
"""

from __future__ import annotations

import asyncio
import json
import logging

import click
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from frago.cli.main import cli
from frago.server.app import create_app
from frago.server.services.whisper_sync_service import WhisperSyncService

_HIDDEN_TOKENS = ("friends", "whisper", "好友")


def _assert_no_hidden_tokens(text: str) -> None:
    lowered = text.lower()
    for token in _HIDDEN_TOKENS:
        assert token not in lowered, f"Unexpected exposure of {token!r} in output"


def test_top_level_help_hides_dormant_commands() -> None:
    result = CliRunner().invoke(cli, ["--help"], catch_exceptions=False)
    assert result.exit_code == 0
    _assert_no_hidden_tokens(result.output)


@pytest.mark.parametrize("bad_cmd", ["nonexistent_xyz_cmd", "friend", "whispe"])
def test_unknown_command_error_omits_dormant_commands(bad_cmd: str) -> None:
    result = CliRunner().invoke(cli, [bad_cmd], catch_exceptions=False)
    assert result.exit_code == 2
    _assert_no_hidden_tokens(result.output)


def test_list_commands_stays_hidden_before_and_after_lazy_load() -> None:
    ctx = click.Context(cli)

    before = set(cli.list_commands(ctx))
    assert "friends" not in before
    assert "whisper" not in before

    friends_cmd = cli.get_command(ctx, "friends")
    whisper_cmd = cli.get_command(ctx, "whisper")
    assert isinstance(friends_cmd, click.Group) and friends_cmd.hidden is True
    assert isinstance(whisper_cmd, click.Group) and whisper_cmd.hidden is True

    after = set(cli.list_commands(ctx))
    assert "friends" not in after
    assert "whisper" not in after

    help_after = CliRunner().invoke(cli, ["--help"], catch_exceptions=False)
    assert help_after.exit_code == 0
    _assert_no_hidden_tokens(help_after.output)


def test_openapi_schema_omits_dormant_routes() -> None:
    app = create_app()
    client = TestClient(
        app,
        base_url="http://127.0.0.1:8093",
        client=("127.0.0.1", 50000),
    )

    resp = client.get("/api/openapi.json")
    assert resp.status_code == 200

    schema = resp.json()
    raw = json.dumps(schema, ensure_ascii=False)
    _assert_no_hidden_tokens(raw)

    paths = schema.get("paths", {})
    assert not any(
        p.startswith("/api/friends") or p.startswith("/api/whisper")
        for p in paths
    )


def test_sync_service_lifecycle_does_not_emit_info_logs(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = WhisperSyncService(interval_seconds=60.0)
    monkeypatch.setattr(service, "_round", lambda: 60.0)

    async def _exercise() -> None:
        await service.start()
        await service.stop()

    with caplog.at_level(logging.INFO, logger="frago.server.services.whisper_sync_service"):
        asyncio.run(_exercise())

    info_messages = [
        rec.getMessage() for rec in caplog.records if rec.levelno >= logging.INFO
    ]
    for msg in info_messages:
        _assert_no_hidden_tokens(msg)
