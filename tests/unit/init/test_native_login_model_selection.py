"""Unit tests for native-login model selection across ontology, drivers, config, routes, and dispatch.

All tests run strictly under ``tmp_path`` / monkeypatched fake HOME and NEVER touch real user config files.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from frago.agent_driver.driver import LaunchCtx, load_driver
from frago.init import profile_manager, profile_targets
from frago.ontology.projectors import (
    get_native_model_injection,
    project_effective_harness_model,
    supports_native_login,
)


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate HOME, PROFILES_PATH, and native models cache for every test."""
    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("CODEX_HOME", str(fake_home / ".codex"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    profiles_path = fake_home / ".frago" / "profiles.json"
    monkeypatch.setattr(profile_manager, "PROFILES_PATH", profiles_path)
    from frago.init import profile_target_backup

    monkeypatch.setattr(
        profile_target_backup,
        "BACKUP_PATH",
        fake_home / ".frago" / "profile-target-backup.json",
    )
    profile_targets.clear_native_models_cache()
    yield fake_home
    profile_targets.clear_native_models_cache()


# ---------------------------------------------------------------------------
# 1. Ontology projection tests
# ---------------------------------------------------------------------------


def test_ontology_kernel_native_login_metadata() -> None:
    for kernel in ("agy", "claude", "codex", "opencode"):
        assert supports_native_login(kernel) is True
    assert supports_native_login("coreagent") is False
    assert supports_native_login("unknown-kernel") is False

    assert get_native_model_injection("agy") == "cli_flag"
    assert get_native_model_injection("claude") == "cli_flag"
    assert get_native_model_injection("codex") == "cli_flag"
    assert get_native_model_injection("opencode") == "session_env"
    assert get_native_model_injection("coreagent") == "none"


def test_project_effective_harness_model_precedence() -> None:
    # 1. Explicit override wins over everything
    assert (
        project_effective_harness_model(
            "agy",
            "worker",
            explicit_model="gemini-4-carbon-high",
            main_binding="official",
            worker_binding="official",
            main_native_model="gemini-4-neon-medium",
            worker_native_model="gemini-4-hydrogen-medium",
        )
        == "gemini-4-carbon-high"
    )

    # 2. Worker official uses worker_native_model (isolated from main_native_model)
    assert (
        project_effective_harness_model(
            "agy",
            "worker",
            main_binding="official",
            worker_binding="official",
            main_native_model="gemini-4-neon-medium",
            worker_native_model="gemini-4-hydrogen-medium",
        )
        == "gemini-4-hydrogen-medium"
    )

    # 3. Worker follow inherits main_native_model when main is official
    assert (
        project_effective_harness_model(
            "agy",
            "worker",
            main_binding="official",
            worker_binding="follow",
            main_native_model="gemini-4-neon-medium",
            worker_native_model="gemini-4-hydrogen-medium",
        )
        == "gemini-4-neon-medium"
    )

    # 4. Main official with no native model -> None (defer to CLI default)
    assert (
        project_effective_harness_model(
            "agy",
            "main",
            main_binding="official",
            worker_binding="follow",
            main_native_model=None,
        )
        is None
    )

    # 5. Custom profile uses profile_model and ignores native_model
    assert (
        project_effective_harness_model(
            "claude",
            "main",
            main_binding="prof-deepseek",
            worker_binding="follow",
            main_native_model="opus",
            profile_model="deepseek-chat",
        )
        == "deepseek-chat"
    )

    # 6. CoreAgent does not support native login -> returns None under official
    assert (
        project_effective_harness_model(
            "coreagent",
            "main",
            main_binding="official",
            main_native_model="opus",
        )
        is None
    )


# ---------------------------------------------------------------------------
# 2. Drivers: _launch, _native_model_apply, _list_native_models, _read_native_model
# ---------------------------------------------------------------------------


def test_agy_driver_launch_apply_and_list(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frago.agent_driver.drivers import agy as agy_driver

    # _launch with model containing spaces/parens uses shlex.quote
    monkeypatch.setattr(agy_driver.agy_store, "get_binding", lambda _sid: None)
    monkeypatch.setattr(agy_driver.agy_store, "conversation_exists", lambda _sid: True)

    cmd_new = agy_driver._launch(
        LaunchCtx(cwd=str(isolated_env), session_id="s1", model="Gemini 4 Neon (Medium)")
    )
    assert "--model 'Gemini 4 Neon (Medium)'" in cmd_new

    cmd_resume = agy_driver._launch(
        LaunchCtx(
            cwd=str(isolated_env),
            session_id="conv-123",
            native_session_id=True,
            model="gemini-4-hydrogen-medium",
        )
    )
    assert "--model gemini-4-hydrogen-medium" in cmd_resume
    assert "--conversation conv-123" in cmd_resume

    # _native_model_apply writes ONLY top-level "model", never "modelProvider"
    settings_path = isolated_env / ".gemini" / "antigravity-cli" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps({"colorScheme": "dark", "trustedWorkspaces": ["/tmp/a"]}),
        encoding="utf-8",
    )

    agy_driver._native_model_apply("gemini-4-neon-medium")
    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved["model"] == "gemini-4-neon-medium"
    assert saved["colorScheme"] == "dark"
    assert saved["trustedWorkspaces"] == ["/tmp/a"]
    assert "modelProvider" not in saved
    assert agy_driver._read_native_model() == "gemini-4-neon-medium"

    # Clearing model removes top-level "model" key without touching other keys
    agy_driver._native_model_apply(None)
    cleared = json.loads(settings_path.read_text(encoding="utf-8"))
    assert "model" not in cleared
    assert cleared["colorScheme"] == "dark"
    assert agy_driver._read_native_model() is None

    # _list_native_models parses `<id>\t<Display Name>`
    fake_proc = SimpleNamespace(
        returncode=0,
        stdout="gemini-4-neon-medium\tGemini 4 Neon (Medium)\ngemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n",
    )
    monkeypatch.setattr(agy_driver.subprocess, "run", lambda *a, **kw: fake_proc)
    listed = agy_driver._list_native_models()
    assert listed == [
        {"id": "gemini-4-neon-medium", "label": "Gemini 4 Neon (Medium)"},
        {"id": "gemini-4-hydrogen-low", "label": "Gemini 4 Hydrogen (Low)"},
    ]

    # Timeout falls back gracefully to static known_models
    def _raise_timeout(*_a, **_kw):
        raise subprocess.TimeoutExpired(cmd=["agy", "models"], timeout=5)

    monkeypatch.setattr(agy_driver.subprocess, "run", _raise_timeout)
    fallback = agy_driver._list_native_models()
    assert any(item["id"] == "gemini-4-neon-medium" for item in fallback)


def test_claude_driver_launch_and_native_model_apply(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frago.agent_driver.drivers import claude as claude_driver

    monkeypatch.setattr(claude_driver.tc_mod, "locate_transcript", lambda _sid, cwd=None: None)

    cmd = claude_driver._launch(
        LaunchCtx(cwd=str(isolated_env), session_id="s-claude", model="opus[1m]")
    )
    assert "--model 'opus[1m]'" in cmd

    # When ANTHROPIC_MODEL is already injected by custom endpoint profile, do not duplicate --model
    cmd_profile = claude_driver._launch(
        LaunchCtx(
            cwd=str(isolated_env),
            session_id="s-claude-2",
            model="deepseek-chat",
            env={"ANTHROPIC_MODEL": "deepseek-chat"},
        )
    )
    assert "--model " not in cmd_profile

    settings_path = isolated_env / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps({"hooks": {"Stop": []}, "env": {"FOO": "bar"}}),
        encoding="utf-8",
    )
    claude_driver._native_model_apply("sonnet")
    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved["model"] == "sonnet"
    assert saved["hooks"] == {"Stop": []}
    assert saved["env"] == {"FOO": "bar"}
    assert "ANTHROPIC_BASE_URL" not in saved["env"]
    assert claude_driver._read_native_model() == "sonnet"


def test_codex_driver_launch_and_native_model_apply(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frago.agent_driver.drivers import codex as codex_driver

    monkeypatch.setattr(codex_driver.codex_store, "get_binding", lambda _sid: None)
    monkeypatch.setattr(codex_driver.codex_store, "session_exists", lambda _sid: True)

    # Both new and native_session_id=True resume receive `-m`
    cmd_new = codex_driver._launch(
        LaunchCtx(cwd=str(isolated_env), session_id="c1", model="gpt-5.4")
    )
    assert "-m gpt-5.4" in cmd_new

    cmd_resume = codex_driver._launch(
        LaunchCtx(
            cwd=str(isolated_env),
            session_id="native-c1",
            native_session_id=True,
            model="o3",
        )
    )
    assert "-m o3" in cmd_resume
    assert "resume native-c1" in cmd_resume

    # Custom provider env uses `-c` overrides, not `-m`
    cmd_custom = codex_driver._launch(
        LaunchCtx(
            cwd=str(isolated_env),
            session_id="c2",
            model="gpt-5.4",
            env={
                codex_driver._ENV_BASE_URL: "https://example.com/v1",
                codex_driver._ENV_MODEL: "custom-model",
            },
        )
    )
    assert "-m " not in cmd_custom
    assert "frago-profile" in cmd_custom

    # _native_model_apply updates top-level model only, preserving tables
    config_path = isolated_env / ".codex" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('approval_policy = "never"\n\n[mcp_servers.demo]\ncommand = "echo"\n', encoding="utf-8")

    codex_driver._native_model_apply("gpt-5.3-codex")
    content = config_path.read_text(encoding="utf-8")
    assert 'model = "gpt-5.3-codex"' in content
    assert "model_provider" not in content
    assert "[mcp_servers.demo]" in content
    assert codex_driver._read_native_model() == "gpt-5.3-codex"

    # _list_native_models reads models_cache.json
    (isolated_env / ".codex" / "models_cache.json").write_text(
        json.dumps({"models": [{"slug": "gpt-5.5-preview", "display_name": "GPT 5.5 Preview"}]}),
        encoding="utf-8",
    )
    models = codex_driver._list_native_models()
    assert models[0] == {"id": "gpt-5.5-preview", "label": "GPT 5.5 Preview"}


def test_opencode_driver_session_env_and_native_model_apply(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from frago.agent_driver.drivers import opencode as opencode_driver

    env = opencode_driver._session_env(
        LaunchCtx(cwd=str(isolated_env), session_id="oc1", model="openai/gpt-5")
    )
    cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert cfg["model"] == "openai/gpt-5"
    assert "permission" in cfg

    config_path = isolated_env / ".config" / "opencode" / "opencode.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps({"provider": {"myprov": {"models": {"m1": {"name": "Model One"}}}}}),
        encoding="utf-8",
    )
    opencode_driver._native_model_apply("myprov/m1")
    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved["model"] == "myprov/m1"
    assert "frago-profile" not in saved["provider"]
    assert opencode_driver._read_native_model() == "myprov/m1"

    # CLI failure falls back to local opencode.json provider.*.models
    def _fail_run(*_a, **_kw):
        raise OSError("not found")

    monkeypatch.setattr(opencode_driver.subprocess, "run", _fail_run)
    models = opencode_driver._list_native_models()
    assert models == [{"id": "myprov/m1", "label": "Model One (myprov/m1)"}]


# ---------------------------------------------------------------------------
# 3. ProfileStore legacy compatibility & bind_harness
# ---------------------------------------------------------------------------


def test_profile_store_legacy_compat_and_bind_harness(isolated_env: Path) -> None:
    # Legacy profiles.json without harness_native_models fields loads cleanly
    legacy = {
        "schema_version": "1.0",
        "harness_profiles": {"agy": "official"},
        "worker_harness_profiles": {"agy": "follow"},
        "profiles": [],
    }
    profile_manager.PROFILES_PATH.parent.mkdir(parents=True, exist_ok=True)
    profile_manager.PROFILES_PATH.write_text(json.dumps(legacy), encoding="utf-8")

    store = profile_manager.load_profiles()
    assert store.harness_native_models == {}
    assert store.worker_harness_native_models == {}

    # Bind agy daily native model -> updates settings.json without modelProvider
    profile_manager.bind_harness(
        "agy", "main", "official", native_model="gemini-4-neon-medium"
    )
    agy_settings = isolated_env / ".gemini" / "antigravity-cli" / "settings.json"
    data = json.loads(agy_settings.read_text(encoding="utf-8"))
    assert data["model"] == "gemini-4-neon-medium"
    assert "modelProvider" not in data

    # Bind agy worker native model -> NEVER touches settings.json
    profile_manager.bind_harness(
        "agy", "worker", "official", native_model="gemini-4-hydrogen-medium"
    )
    data_after_worker = json.loads(agy_settings.read_text(encoding="utf-8"))
    assert data_after_worker["model"] == "gemini-4-neon-medium"

    assert (
        profile_manager.resolve_harness_effective_model("agy", "main")
        == "gemini-4-neon-medium"
    )
    assert (
        profile_manager.resolve_harness_effective_model("agy", "worker")
        == "gemini-4-hydrogen-medium"
    )

    # Switching worker back to follow inherits main native model
    profile_manager.bind_harness("agy", "worker", "follow")
    assert (
        profile_manager.resolve_harness_effective_model("agy", "worker")
        == "gemini-4-neon-medium"
    )


# ---------------------------------------------------------------------------
# 4. Profile launch service, CLI agent_command (--dry-run), and employee_commands
# ---------------------------------------------------------------------------


def test_profile_launch_and_agent_dry_run_and_employee_passthrough(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from click.testing import CliRunner

    from frago.cli import agent_command, employee_commands
    from frago.server.services.profile_launch import resolve_kernel_profile_launch

    profile_manager.bind_harness(
        "agy", "main", "official", native_model="gemini-4-neon-medium"
    )
    profile_manager.bind_harness(
        "agy", "worker", "official", native_model="gemini-4-hydrogen-medium"
    )

    # profile_launch resolves main native model for both None and "official"
    spec_none = resolve_kernel_profile_launch("agy", None)
    assert spec_none.model == "gemini-4-neon-medium"
    assert spec_none.env == {}

    spec_official = resolve_kernel_profile_launch("agy", "official")
    assert spec_official.model == "gemini-4-neon-medium"
    assert spec_official.env == {}

    # frago agent --agent-type agy --dry-run uses worker native model
    monkeypatch.delenv("FRAGO_AGENT_ROLE", raising=False)
    monkeypatch.delenv("FRAGO_SESSION_ID", raising=False)
    monkeypatch.setattr(
        "frago.agent_driver.drivers.agy.agy_store.get_binding", lambda _sid: None
    )
    runner = CliRunner()
    res_worker = runner.invoke(
        agent_command.agent,
        ["--agent-type", "agy", "--dry-run", "ping"],
    )
    assert res_worker.exit_code == 0, res_worker.output
    assert "worker connection: official on agy (gemini-4-hydrogen-medium)" in res_worker.output

    # Switching worker to follow inherits main native model
    profile_manager.bind_harness("agy", "worker", "follow")
    res_follow = runner.invoke(
        agent_command.agent,
        ["--agent-type", "agy", "--dry-run", "ping"],
    )
    assert res_follow.exit_code == 0, res_follow.output
    assert "worker connection: official on agy (gemini-4-neon-medium)" in res_follow.output

    # employee_commands passes resolved main native model into SessionLauncher.run
    captured: dict[str, object] = {}

    class _FakeLauncher:
        def run(self, prompt: str, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(
                canonical_session_id="emp-sid-1",
                status="ok",
                text="done",
            )

    monkeypatch.setattr("frago.agent_driver.SessionLauncher", _FakeLauncher)
    sid, status, text = employee_commands._run_agent_turn_for_employee(
        "agy", "hello", cwd=str(isolated_env)
    )
    assert sid == "emp-sid-1"
    assert status == "ok"
    assert text == "done"
    assert captured.get("model") == "gemini-4-neon-medium"


# ---------------------------------------------------------------------------
# 5. Settings API endpoints
# ---------------------------------------------------------------------------


def test_settings_routes_native_model_endpoints(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from frago.server.routes import settings as settings_routes

    app = FastAPI()
    app.include_router(settings_routes.router, prefix="/api")
    client = TestClient(app)

    # Mock StateManager refresh so PUT does not spin up real server state
    fake_sm = MagicMock()

    async def _noop_refresh(*_a, **_kw):
        return None

    fake_sm.refresh_config = _noop_refresh
    monkeypatch.setattr(
        settings_routes.StateManager, "get_instance", classmethod(lambda cls: fake_sm)
    )

    # Seed detected model in agy settings.json
    agy_settings = isolated_env / ".gemini" / "antigravity-cli" / "settings.json"
    agy_settings.parent.mkdir(parents=True, exist_ok=True)
    agy_settings.write_text(json.dumps({"model": "Gemini 4 Neon (Medium)"}), encoding="utf-8")

    resp = client.get("/api/settings/connections")
    assert resp.status_code == 200
    body = resp.json()
    by_agent = {h["agent_type"]: h for h in body["harnesses"]}
    assert by_agent["agy"]["supports_native_login"] is True
    assert by_agent["agy"]["detected_native_model"] == "Gemini 4 Neon (Medium)"
    assert by_agent["coreagent"]["supports_native_login"] is False

    # PUT native model for agy main
    put_resp = client.put(
        "/api/settings/connections/harnesses/agy",
        json={
            "role": "main",
            "profile_id": "official",
            "native_model": "gemini-4-neon-high",
            "update_native_model": True,
        },
    )
    assert put_resp.status_code == 200
    assert put_resp.json()["status"] == "ok"

    resp2 = client.get("/api/settings/connections")
    by_agent2 = {h["agent_type"]: h for h in resp2.json()["harnesses"]}
    assert by_agent2["agy"]["main_native_model"] == "gemini-4-neon-high"

    # GET models endpoint returns live then cached
    call_count = {"n": 0}
    from frago.agent_driver.drivers import agy as agy_driver

    def _fake_subprocess_run(*_a, **_kw):
        call_count["n"] += 1
        return SimpleNamespace(
            returncode=0,
            stdout="gemini-4-neon-medium\tGemini 4 Neon (Medium)\n",
        )

    monkeypatch.setattr(agy_driver.subprocess, "run", _fake_subprocess_run)
    m1 = client.get("/api/settings/connections/harnesses/agy/models?refresh=false")
    assert m1.status_code == 200
    assert m1.json()["source"] == "live"
    assert m1.json()["models"] == [
        {"id": "gemini-4-neon-medium", "label": "Gemini 4 Neon (Medium)"}
    ]

    m2 = client.get("/api/settings/connections/harnesses/agy/models?refresh=false")
    assert m2.status_code == 200
    assert m2.json()["source"] == "cache"
    assert call_count["n"] == 1

    m3 = client.get("/api/settings/connections/harnesses/agy/models?refresh=true")
    assert m3.status_code == 200
    assert m3.json()["source"] == "live"
    assert call_count["n"] == 2

    # Unknown harness -> 404
    m404 = client.get("/api/settings/connections/harnesses/nonexistent/models")
    assert m404.status_code == 404
