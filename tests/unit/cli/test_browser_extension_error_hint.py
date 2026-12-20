"""Tests for #172: _dispatch_extension_safe start hint restricted to -32003."""

from __future__ import annotations

import json
from unittest.mock import patch

import click
import pytest

from frago.browser.backends.extension import ExtensionBackendError
from frago.browser.extension.protocol import RPC_ERROR_CODES
from frago.cli import browser_commands


def _run_dispatch_expect_exit(exc: Exception, capsys) -> dict:
    with (
        patch.object(browser_commands, "_dispatch_extension", side_effect=exc),
        pytest.raises(click.exceptions.Exit) as exit_info,
    ):
        browser_commands._dispatch_extension_safe("goto", {"url": "https://example.com"})
    assert exit_info.value.exit_code == 1
    return json.loads(capsys.readouterr().out)


def test_extension_not_ready_includes_start_hint(capsys):
    err = _run_dispatch_expect_exit(
        ExtensionBackendError(RPC_ERROR_CODES["EXTENSION_NOT_READY"], "extension not connected"),
        capsys,
    )
    assert err["ok"] is False
    assert err["code"] == -32003
    assert err["hint"] == browser_commands._START_HINT


@pytest.mark.parametrize(
    ("code_name", "message"),
    [
        ("COMMAND_FAILED", "Element not found"),
        ("TIMEOUT", "Navigation timed out"),
        ("NO_TAB", "No active tab"),
        ("INVALID_PARAMS", "Invalid selector"),
    ],
)
def test_non_32003_errors_without_data_code_omit_start_hint(capsys, code_name, message):
    code = RPC_ERROR_CODES[code_name]
    err = _run_dispatch_expect_exit(ExtensionBackendError(code, message), capsys)
    assert err["ok"] is False
    assert err["code"] == code
    assert "hint" not in err


def test_named_data_code_and_remedies_preserved(capsys):
    err = _run_dispatch_expect_exit(
        ExtensionBackendError(
            RPC_ERROR_CODES["EXTENSION_NOT_READY"],
            "too many tabs",
            data={"code": "GROUP_TAB_LIMIT", "remedies": ["close a tab"]},
        ),
        capsys,
    )
    assert err["code"] == "GROUP_TAB_LIMIT"
    assert err["hint"] == ["close a tab"]


def test_transport_errors_still_include_start_hint(capsys):
    err = _run_dispatch_expect_exit(ConnectionRefusedError("refused"), capsys)
    assert err["code"] == "bridge-unreachable"
    assert err["hint"] == browser_commands._START_HINT
