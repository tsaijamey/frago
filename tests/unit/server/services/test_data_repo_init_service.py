"""Tests for deterministic ~/.frago auto-init state machine & .gitignore rules.

All tests operate exclusively in isolated pytest ``tmp_path`` directories with
mocked ``gh`` CLI calls (and local bare git remotes for push tests). Real
``~/.frago`` and GitHub are never touched.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from frago.server.services import data_repo_init_service as init_svc
from frago.server.services import data_repo_service as repo_svc
from frago.server.services.data_repo_init_service import (
    DataRepoInitService,
    ensure_gitignore,
    load_gitignore_template,
)


@pytest.fixture(autouse=True)
def _reset_init_service():
    DataRepoInitService.reset()
    yield
    DataRepoInitService.reset()


def _cp(returncode: int = 0, stdout: str = "", stderr: str = "") -> MagicMock:
    m = MagicMock()
    m.returncode = returncode
    m.stdout = stdout
    m.stderr = stderr
    return m


def _online_gh(username: str = "alice") -> dict:
    return {
        "installed": True,
        "version": "2.86.0",
        "authenticated": True,
        "username": username,
        "verified": True,
        "verify_error": None,
    }


def _setup_bare_remote(tmp_path: Path, name: str = "remote.git") -> Path:
    bare = tmp_path / name
    bare.mkdir()
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    return bare


class TestGitignoreTemplateAndMerge:
    def test_template_has_accurate_header_and_all_required_rules(self):
        text = load_gitignore_template()
        assert "由 frago init 写入" not in text
        lines = {
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        for required in (
            "/tools/",
            "/schedules.json",
            "/feishu_poll_state.json",
            "/certs/",
            "/tmp/",
            "/sessions/",
            "/executions/",
            "/traces/",
            "/threads/",
            "/cache/",
            "/logs/",
            "/server-token",
            "/remotes.json",
            "/config.yaml",
            "/users.json",
            "/login-sessions/",
            "*.png",
            "*.jpg",
            "*.jpeg",
            "*.webp",
            "*.pem",
            "*.key",
            ".env",
            ".env.*",
        ):
            assert required in lines, f"Missing {required} in authoritative template"

    def test_ensure_gitignore_preserves_custom_rules_and_merges_missing(self, tmp_path: Path):
        work = tmp_path / "frago_home"
        work.mkdir()
        custom = "# My custom comment\nmy-custom-cache/\n/sessions/\n"
        (work / ".gitignore").write_text(custom, encoding="utf-8")

        ensure_gitignore(work)
        merged = (work / ".gitignore").read_text(encoding="utf-8")

        assert "# My custom comment" in merged
        assert "my-custom-cache/" in merged
        assert "/server-token" in merged
        assert "/tools/" in merged
        assert "/schedules.json" in merged


class TestSafetyBlocking:
    @pytest.mark.parametrize(
        "rel_path",
        [
            "server-token",
            "remotes.json",
            "config.yaml",
            "users.json",
            "login-sessions/sess1",
            "certs/priv.crt",
            ".env",
            ".env.local",
            "keys/dev.pem",
            "keys/dev.key",
            "credentials.json",
        ],
    )
    def test_pre_commit_scan_blocks_unignored_credential_before_commit_or_create(
        self, tmp_path: Path, rel_path: str
    ):
        work = tmp_path / "frago_home"
        work.mkdir()
        target = work / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("secret", encoding="utf-8")

        # Simulate a pathological .gitignore that negates everything so git status exposes the file.
        def fake_ensure(_repo):
            (work / ".gitignore").write_text("!*\n", encoding="utf-8")

        def gh_side_effect(cmd, **kwargs):
            if cmd[1:3] == ["auth", "status"]:
                return _cp(0, stderr="Logged in to github.com account alice\n- Token scopes: 'repo'\n")
            if cmd[1:3] == ["repo", "view"]:
                return _cp(1, stderr="Could not resolve to a Repository")
            raise AssertionError(f"Unexpected gh call (e.g. repo create should be blocked!): {cmd}")

        with (
            patch.object(init_svc, "repo_path", return_value=work),
            patch.object(init_svc, "ensure_gitignore", side_effect=fake_ensure),
            patch.object(init_svc, "run_subprocess", side_effect=gh_side_effect),
        ):
            res = DataRepoInitService.run_sync(_online_gh())

        assert res["state"] == "error"
        assert "安全扫描" in res["message"]
        assert rel_path in (res["error"] or "")
        # No commit was ever created.
        head = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True)
        assert head.returncode != 0

    def test_pre_commit_scan_blocks_files_over_50mb(self, tmp_path: Path):
        work = tmp_path / "frago_home"
        work.mkdir()
        big = work / "data" / "huge.bin"
        big.parent.mkdir(parents=True)
        with open(big, "wb") as fh:
            fh.truncate(51 * 1024 * 1024)

        def gh_side_effect(cmd, **kwargs):
            if cmd[1:3] == ["auth", "status"]:
                return _cp(0, stderr="Logged in to github.com account alice\n- Token scopes: 'repo'\n")
            if cmd[1:3] == ["repo", "view"]:
                return _cp(1, stderr="Could not resolve to a Repository")
            raise AssertionError(f"gh repo create must not run when 50MB guard trips: {cmd}")

        with (
            patch.object(init_svc, "repo_path", return_value=work),
            patch.object(init_svc, "run_subprocess", side_effect=gh_side_effect),
        ):
            res = DataRepoInitService.run_sync(_online_gh())

        assert res["state"] == "error"
        assert "50MB" in (res["error"] or "")
        head = subprocess.run(["git", "-C", str(work), "rev-parse", "HEAD"], capture_output=True)
        assert head.returncode != 0


class TestRemoteConflictAndIdempotencyMatrix:
    def test_blocks_public_repo_as_conflict(self, tmp_path: Path):
        work = tmp_path / "frago_home"
        work.mkdir()

        def gh_side_effect(cmd, **kwargs):
            if cmd[1:3] == ["auth", "status"]:
                return _cp(0, stderr="- Token scopes: 'repo'\n")
            if cmd[1:3] == ["repo", "view"]:
                return _cp(
                    0,
                    stdout=json.dumps(
                        {
                            "nameWithOwner": "alice/frago-working-dir",
                            "isPrivate": False,
                            "isEmpty": True,
                            "url": "https://github.com/alice/frago-working-dir",
                        }
                    ),
                )
            raise AssertionError(f"Unexpected gh call: {cmd}")

        with (
            patch.object(init_svc, "repo_path", return_value=work),
            patch.object(init_svc, "run_subprocess", side_effect=gh_side_effect),
        ):
            res = DataRepoInitService.run_sync(_online_gh())

        assert res["state"] == "conflict"
        assert res["conflict_reason"] == "public_repo"
        assert res["remote_url"] == "https://github.com/alice/frago-working-dir"
        assert not (work / ".git").exists()

    def test_stops_on_non_empty_private_repo_without_overwriting(self, tmp_path: Path):
        work = tmp_path / "frago_home"
        work.mkdir()

        def gh_side_effect(cmd, **kwargs):
            if cmd[1:3] == ["auth", "status"]:
                return _cp(0, stderr="- Token scopes: 'repo'\n")
            if cmd[1:3] == ["repo", "view"]:
                return _cp(
                    0,
                    stdout=json.dumps(
                        {
                            "nameWithOwner": "alice/frago-working-dir",
                            "isPrivate": True,
                            "isEmpty": False,
                            "url": "https://github.com/alice/frago-working-dir",
                        }
                    ),
                )
            raise AssertionError(f"Unexpected gh call: {cmd}")

        with (
            patch.object(init_svc, "repo_path", return_value=work),
            patch.object(init_svc, "run_subprocess", side_effect=gh_side_effect),
        ):
            res = DataRepoInitService.run_sync(_online_gh())

        assert res["state"] == "conflict"
        assert res["conflict_reason"] == "non_empty_remote"
        assert res["remote_url"] == "https://github.com/alice/frago-working-dir"
        assert not (work / ".git").exists()

    def test_preserves_existing_local_custom_origin(self, tmp_path: Path):
        work = tmp_path / "frago_home"
        work.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(work), "remote", "add", "origin", "https://example.com/custom/repo.git"],
            check=True,
            capture_output=True,
        )

        with (
            patch.object(init_svc, "repo_path", return_value=work),
            patch.object(init_svc, "run_subprocess", side_effect=AssertionError("Must not probe gh")),
        ):
            res = DataRepoInitService.run_sync(_online_gh())

        assert res["state"] == "ready"
        assert res["remote_url"] == "https://example.com/custom/repo.git"
        current_origin = subprocess.run(
            ["git", "-C", str(work), "remote", "get-url", "origin"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert current_origin == "https://example.com/custom/repo.git"

    def test_private_empty_repo_binds_commits_and_pushes(self, tmp_path: Path):
        work = tmp_path / "frago_home"
        work.mkdir()
        (work / "recipes" / "demo").mkdir(parents=True)
        (work / "recipes" / "demo" / "recipe.md").write_text("# demo\n", encoding="utf-8")
        # Also drop a credential file that MUST be ignored by the written .gitignore.
        (work / "server-token").write_text("top-secret-bearer", encoding="utf-8")
        bare = _setup_bare_remote(tmp_path)

        def gh_side_effect(cmd, **kwargs):
            if cmd[1:3] == ["auth", "status"]:
                return _cp(0, stderr="- Token scopes: 'repo'\n")
            if cmd[1:3] == ["repo", "view"]:
                return _cp(
                    0,
                    stdout=json.dumps(
                        {
                            "nameWithOwner": "alice/frago-working-dir",
                            "isPrivate": True,
                            "isEmpty": True,
                            "url": "https://github.com/alice/frago-working-dir",
                        }
                    ),
                )
            if cmd[1:3] == ["api", "user"]:
                return _cp(0, stdout=json.dumps({"login": "alice", "name": "Alice", "email": None}))
            raise AssertionError(f"Unexpected gh call: {cmd}")

        orig_git = init_svc._git

        def git_with_local_bare(repo: Path, *args: str, timeout: int = 30):
            if args[:2] == ("remote", "add") and args[2] == "origin":
                return orig_git(repo, "remote", "add", "origin", str(bare), timeout=timeout)
            return orig_git(repo, *args, timeout=timeout)

        with (
            patch.object(init_svc, "repo_path", return_value=work),
            patch.object(init_svc, "run_subprocess", side_effect=gh_side_effect),
            patch.object(init_svc, "_git", side_effect=git_with_local_bare),
        ):
            res = DataRepoInitService.run_sync(_online_gh())

        assert res["state"] == "ready"
        # Verify server-token was ignored and NOT committed, while recipe.md WAS committed & pushed.
        ls = subprocess.run(
            ["git", "-C", str(bare), "ls-tree", "-r", "--name-only", "main"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        assert ".gitignore" in ls
        assert "recipes/demo/recipe.md" in ls
        assert "server-token" not in ls

    def test_absent_repo_creates_private_repo_sets_local_identity_and_pushes(self, tmp_path: Path):
        work = tmp_path / "frago_home"
        work.mkdir()
        (work / "hook-rules.json").write_text("{}\n", encoding="utf-8")
        bare = _setup_bare_remote(tmp_path)
        gh_calls: list[list[str]] = []

        def gh_side_effect(cmd, **kwargs):
            gh_calls.append(cmd)
            if cmd[1:3] == ["auth", "status"]:
                return _cp(0, stderr="- Token scopes: 'repo'\n")
            if cmd[1:3] == ["repo", "view"]:
                return _cp(1, stderr="GraphQL: Could not resolve to a Repository")
            if cmd[1:3] == ["api", "user"]:
                return _cp(0, stdout=json.dumps({"login": "alice", "name": "Alice", "email": None}))
            if cmd[1:3] == ["repo", "create"]:
                return _cp(0, stdout="https://github.com/alice/frago-working-dir\n")
            raise AssertionError(f"Unexpected gh call: {cmd}")

        orig_git = init_svc._git

        def git_isolated_identity(repo: Path, *args: str, timeout: int = 30):
            # Force missing global git identity so repo-local fallback runs deterministically.
            if args == ("config", "--get", "user.name"):
                return orig_git(repo, "config", "--local", "--get", "user.name", timeout=timeout)
            if args == ("config", "--get", "user.email"):
                return orig_git(repo, "config", "--local", "--get", "user.email", timeout=timeout)
            if args[:2] == ("remote", "add") and args[2] == "origin":
                return orig_git(repo, "remote", "add", "origin", str(bare), timeout=timeout)
            return orig_git(repo, *args, timeout=timeout)

        with (
            patch.object(init_svc, "repo_path", return_value=work),
            patch.object(init_svc, "run_subprocess", side_effect=gh_side_effect),
            patch.object(init_svc, "_git", side_effect=git_isolated_identity),
        ):
            res = DataRepoInitService.run_sync(_online_gh())

        assert res["state"] == "ready"
        assert any(c[1:4] == ["repo", "create", "frago-working-dir"] and "--private" in c for c in gh_calls)
        local_name = subprocess.run(
            ["git", "-C", str(work), "config", "--local", "--get", "user.name"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        local_email = subprocess.run(
            ["git", "-C", str(work), "config", "--local", "--get", "user.email"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert local_name == "Alice"
        assert local_email == "alice@users.noreply.github.com"

    def test_missing_repo_scope_enters_needs_scope(self, tmp_path: Path):
        work = tmp_path / "frago_home"
        work.mkdir()

        def gh_side_effect(cmd, **kwargs):
            if cmd[1:3] == ["auth", "status"]:
                return _cp(0, stderr="Logged in to github.com\n- Token scopes: 'gist', 'read:org'\n")
            raise AssertionError(f"Should stop before repo view when repo scope missing: {cmd}")

        with (
            patch.object(init_svc, "repo_path", return_value=work),
            patch.object(init_svc, "run_subprocess", side_effect=gh_side_effect),
        ):
            res = DataRepoInitService.run_sync(_online_gh())

        assert res["state"] == "needs_scope"
        assert res["recommended_command"] == "gh auth refresh -s repo"


class TestSingleFlightAndNonLoopingHalt:
    def test_single_flight_and_terminal_halt_prevent_duplicate_runs(self, tmp_path: Path):
        work = tmp_path / "frago_home"
        work.mkdir()
        gate = threading.Event()
        view_calls = 0

        def gh_side_effect(cmd, **kwargs):
            nonlocal view_calls
            if cmd[1:3] == ["auth", "status"]:
                return _cp(0, stderr="- Token scopes: 'repo'\n")
            if cmd[1:3] == ["repo", "view"]:
                view_calls += 1
                gate.wait(timeout=3)
                return _cp(
                    0,
                    stdout=json.dumps(
                        {
                            "nameWithOwner": "alice/frago-working-dir",
                            "isPrivate": False,
                            "isEmpty": True,
                            "url": "https://github.com/alice/frago-working-dir",
                        }
                    ),
                )
            return _cp(1)

        with (
            patch.object(init_svc, "repo_path", return_value=work),
            patch.object(init_svc, "run_subprocess", side_effect=gh_side_effect),
        ):
            s1 = DataRepoInitService.maybe_start_async(_online_gh("alice"))
            s2 = DataRepoInitService.maybe_start_async(_online_gh("alice"))
            assert s1["state"] == "initializing"
            assert s2["state"] == "initializing"

            gate.set()
            DataRepoInitService.wait_for_idle(timeout=5)
            assert view_calls == 1
            assert DataRepoInitService.get_status()["state"] == "conflict"

            # Passive polling with same identity MUST NOT re-trigger once terminal.
            DataRepoInitService.maybe_start_async(_online_gh("alice"))
            DataRepoInitService.wait_for_idle(timeout=5)
            assert view_calls == 1

            # Identity change (different user) allows a fresh attempt.
            DataRepoInitService.maybe_start_async(_online_gh("bob"))
            DataRepoInitService.wait_for_idle(timeout=5)
            assert view_calls == 2

    def test_offline_authenticated_does_not_start_or_fail(self, tmp_path: Path):
        work = tmp_path / "frago_home"
        work.mkdir()
        offline = {**_online_gh(), "verified": False}

        with (
            patch.object(init_svc, "repo_path", return_value=work),
            patch.object(init_svc, "run_subprocess", side_effect=AssertionError("Must not run")),
        ):
            res = DataRepoInitService.maybe_start_async(offline)

        assert res["state"] == "idle"

    def test_data_repo_service_get_status_reports_has_origin_and_auto_init(self, tmp_path: Path):
        work = tmp_path / "frago_home"
        work.mkdir()
        with patch.object(repo_svc, "repo_path", return_value=work), patch.object(
            init_svc, "repo_path", return_value=work
        ):
            res = repo_svc.get_status()
        assert res["configured"] is False
        assert res["has_origin"] is False
        assert res["auto_init"]["state"] == "idle"
