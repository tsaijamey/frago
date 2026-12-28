"""Tests for `frago.whisper.auth` and `frago.whisper.gist_client` (C-1, C-6, AC-05, AC-09)."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from click.testing import CliRunner

from frago.cli.whisper_commands import whisper_group
from frago.whisper import auth as whisper_auth
from frago.whisper.exceptions import (
    WhisperAuthError,
    WhisperAuthRequiredError,
    WhisperGistNotFoundError,
    WhisperPermissionError,
    WhisperRateLimitError,
)
from frago.whisper.gist_client import GistClient


def test_bare_environment_outputs_three_step_chinese_guidance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path / ".frago"))
    monkeypatch.delenv("FRAGO_GIST_TOKEN", raising=False)
    monkeypatch.delenv("FRAGO_WHISPER_DIR", raising=False)
    monkeypatch.setattr(whisper_auth, "_read_gh_cli_token", lambda: None)

    with pytest.raises(WhisperAuthRequiredError) as exc_info:
        whisper_auth.resolve_token()
    msg = str(exc_info.value)
    assert "1." in msg and "2." in msg and "3." in msg
    assert "gh auth login" in msg
    assert "Classic" in msg

    res = CliRunner().invoke(whisper_group, ["open"])
    assert res.exit_code != 0
    assert "gh auth login" in res.output
    assert "frago whisper auth set --stdin" in res.output


def test_credential_discovery_priority_and_no_gh_disk_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("FRAGO_HOME", str(tmp_path / ".frago"))
    monkeypatch.delenv("FRAGO_GIST_TOKEN", raising=False)
    monkeypatch.delenv("FRAGO_WHISPER_DIR", raising=False)

    # 3) local token file fallback with 0600
    saved_path = whisper_auth.set_token("ghp_file_tok_123")
    assert saved_path == tmp_path / ".frago" / "whisper" / "github_token"
    assert stat.S_IMODE(saved_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(saved_path.parent.stat().st_mode) == 0o700

    monkeypatch.setattr(whisper_auth, "_read_gh_cli_token", lambda: None)
    r_file = whisper_auth.resolve_token()
    assert r_file.source == "file"
    assert r_file.token == "ghp_file_tok_123"
    assert "ghp_file_tok_123" not in repr(r_file)

    # 2) gh auth token overrides local file AND is NOT copied onto disk
    saved_path.unlink()
    monkeypatch.setattr(whisper_auth, "_read_gh_cli_token", lambda: "gho_gh_cli_tok_456")
    r_gh = whisper_auth.resolve_token()
    assert r_gh.source == "gh_cli"
    assert r_gh.token == "gho_gh_cli_tok_456"
    assert not saved_path.exists()

    # 1) FRAGO_GIST_TOKEN overrides both gh CLI and file
    monkeypatch.setenv("FRAGO_GIST_TOKEN", "ghp_env_tok_789")
    r_env = whisper_auth.resolve_token()
    assert r_env.source == "env:FRAGO_GIST_TOKEN"
    assert r_env.token == "ghp_env_tok_789"


def test_auth_check_detects_fine_grained_pat_and_missing_scope(whisper_env: dict) -> None:
    # Fine-grained PAT warning
    fg_client = GistClient(token="github_pat_alice_fg")
    res_fg = whisper_auth.check_auth(client=fg_client)
    # Using env override to simulate fine-grained token discovery
    old_env = os.environ.get("FRAGO_GIST_TOKEN")
    os.environ["FRAGO_GIST_TOKEN"] = "github_pat_alice_fg"
    try:
        res_fg = whisper_auth.check_auth()
        assert res_fg["ok"] is False
        assert res_fg["token_type"] == "fine_grained_pat"
        assert res_fg["fine_grained_warning"] is not None
        assert "Fine-grained PAT" in res_fg["fine_grained_warning"]

        cli_res = CliRunner().invoke(whisper_group, ["auth", "check"])
        assert cli_res.exit_code == 0
        assert "Fine-grained PAT" in cli_res.output

        # Missing gist scope warning
        os.environ["FRAGO_GIST_TOKEN"] = "ghp_noscope_token"
        res_noscope = whisper_auth.check_auth()
        assert res_noscope["ok"] is False
        assert res_noscope["has_gist_scope"] is False
        assert any("gist" in w for w in res_noscope["warnings"])
    finally:
        if old_env is not None:
            os.environ["FRAGO_GIST_TOKEN"] = old_env
        else:
            os.environ.pop("FRAGO_GIST_TOKEN", None)


def test_gist_client_etag_304_and_friendly_http_errors(whisper_env: dict) -> None:
    store = whisper_env["store"]
    client = GistClient(token="ghp_alice_classic")
    gist = client.create_secret_gist("test", {"manifest.json": '{"state":"awaiting_handshake"}'})
    assert gist.public is False

    # First fetch -> 200 with ETag
    f1 = client.get_gist(gist.gist_id)
    assert f1.not_modified is False
    assert f1.etag is not None

    # Second fetch with ETag -> 304 Not Modified
    f2 = client.get_gist(gist.gist_id, etag=f1.etag)
    assert f2.not_modified is True
    assert f2.gist is None

    # Bad token -> plain Chinese error without echoing token
    bad = GistClient(token="secret_bad_token_xyz")
    with pytest.raises(WhisperAuthError) as auth_exc:
        bad.get_viewer()
    assert "secret_bad_token_xyz" not in str(auth_exc.value)
    assert "gh auth login" in str(auth_exc.value)

    # Missing gist -> plain Chinese 404
    with pytest.raises(WhisperGistNotFoundError) as nf_exc:
        client.get_gist("nonexistent_gist_999")
    assert "找不到目标私密 Gist" in str(nf_exc.value)

    # Fine-grained PAT 403 on other's gist comment
    fg = GistClient(token="github_pat_alice_fg")
    with pytest.raises(WhisperPermissionError) as perm_exc:
        fg.create_comment(gist.gist_id, "hello")
    assert "Fine-grained PAT" in str(perm_exc.value)

    # Rate limit 403
    store.rate_limit_remaining = 0
    try:
        with pytest.raises(WhisperRateLimitError) as rl_exc:
            client.get_gist(gist.gist_id)
        assert "上限" in str(rl_exc.value)
    finally:
        store.rate_limit_remaining = None
