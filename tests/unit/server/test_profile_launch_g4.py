"""Batch 1 (G4) 单测与集成测试：模型档案全链路透传与脱敏只读查询。"""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from frago.agent_driver.pool import WarmSessionPool
from frago.cli.agent_command import agent as agent_cli
from frago.cli.profile_commands import profile_group
from frago.init.profile_manager import (
    KIND_ENDPOINT,
    KIND_OFFICIAL,
    KIND_VENDOR_CLI,
    KIND_WORKBUDDY,
    OFFICIAL_ID,
    APIProfile,
    ProfileChannel,
    ProfileStore,
)
from frago.server.services import workbench_agents, workbench_new_session
from frago.server.services.profile_launch import (
    ProfileLaunchError,
    resolve_kernel_profile_launch,
)
from frago.server.services.ui_session_runner import UiSessionRunner


def _make_store() -> ProfileStore:
    return ProfileStore(
        active_profile_id="p-ds",
        worker_profile_id="p-ds",
        profiles=[
            APIProfile(
                id="p-ds",
                name="DeepSeek-V3",
                kind=KIND_ENDPOINT,
                endpoint_type="deepseek",
                api_key="sk-secret-deepseek-1234567890",
                url="https://api.deepseek.com/anthropic",
                default_model="deepseek-chat",
                decision_api_key="sk-secret-decision-9999",
            ),
            APIProfile(
                id="p-custom-no-resp",
                name="Custom-Anthropic-Only",
                kind=KIND_ENDPOINT,
                endpoint_type="custom",
                api_key="sk-secret-custom-abcdef",
                url="https://example.invalid/anthropic",
                default_model="custom-model",
            ),
            APIProfile(
                id="p-agy",
                name="AGY-Account",
                kind=KIND_VENDOR_CLI,
                endpoint_type="vendor_cli",
                agent_type="agy",
                default_model="gemini-3-pro",
            ),
            APIProfile(
                id="p-wb",
                name="Old-WorkBuddy",
                kind=KIND_WORKBUDDY,
                endpoint_type="workbuddy",
            ),
        ],
    )


@pytest.fixture
def fake_profiles(monkeypatch):
    store = _make_store()
    monkeypatch.setattr("frago.init.profile_manager.load_profiles", lambda: store)
    monkeypatch.setattr("frago.server.services.profile_launch.load_profiles", lambda: store)
    return store


def test_resolve_profile_empty_is_noop(fake_profiles):
    spec = resolve_kernel_profile_launch("claude", "")
    assert spec.profile_id == ""
    assert spec.kernel_profile_id is None
    assert spec.env == {}
    assert spec.model is None


def test_resolve_profile_missing_raises(fake_profiles):
    with pytest.raises(ProfileLaunchError, match="不存在"):
        resolve_kernel_profile_launch("claude", "not-exist")


def test_resolve_profile_workbuddy_rejected(fake_profiles):
    with pytest.raises(ProfileLaunchError, match="已下线"):
        resolve_kernel_profile_launch("claude", "p-wb")


def test_resolve_profile_coreagent_endpoint_and_incompat(fake_profiles):
    spec = resolve_kernel_profile_launch("coreagent", "p-ds")
    assert spec.kernel_profile_id == "p-ds"
    assert spec.env == {}
    assert spec.model == "deepseek-chat"

    with pytest.raises(ProfileLaunchError, match="CoreAgent"):
        resolve_kernel_profile_launch("coreagent", OFFICIAL_ID)

    with pytest.raises(ProfileLaunchError, match="CoreAgent"):
        resolve_kernel_profile_launch("coreagent", "p-agy")


def test_resolve_profile_claude_endpoint_env_and_model(fake_profiles, monkeypatch):
    # Claude Code 恢复启用后正常解析 endpoint env 与 model；当总闸禁用时拒绝
    import frago.ontology.runtime as ont_runtime

    cl_spec = resolve_kernel_profile_launch("claude", "DeepSeek-V3")
    assert cl_spec.profile_id == "p-ds"
    assert cl_spec.kernel_profile_id is None
    assert cl_spec.model == "deepseek-chat"
    assert cl_spec.env.get("ANTHROPIC_API_KEY")

    with monkeypatch.context() as mp:
        mp.setattr(ont_runtime, "DISABLED_AGENT_KERNELS", frozenset({"claude"}))
        with pytest.raises(ProfileLaunchError):
            resolve_kernel_profile_launch("claude", "DeepSeek-V3")

    spec = resolve_kernel_profile_launch("opencode", "DeepSeek-V3")
    assert spec.profile_id == "p-ds"
    assert spec.kernel_profile_id is None
    assert spec.model == "deepseek-chat"


def test_resolve_profile_codex_missing_responses_channel(fake_profiles):
    with pytest.raises(ProfileLaunchError, match="Responses"):
        resolve_kernel_profile_launch("codex", "p-custom-no-resp")


def test_resolve_profile_vendor_cli_compatibility(fake_profiles):
    ok_spec = resolve_kernel_profile_launch("agy", "p-agy")
    assert ok_spec.env == {}
    assert ok_spec.model == "gemini-3-pro"

    with pytest.raises(ProfileLaunchError, match="仅适用于 'agy'"):
        resolve_kernel_profile_launch("opencode", "p-agy")


def test_resolve_profile_unsupported_driver_mode(fake_profiles, monkeypatch):
    fake_driver = SimpleNamespace(
        facets=SimpleNamespace(hook_injection=SimpleNamespace(profile_mode="unsupported")),
        profile_unsupported_reason="该内核不支持 profile",
        profile_env=None,
    )
    monkeypatch.setattr("frago.server.services.profile_launch.load_driver", lambda _t: fake_driver)
    with pytest.raises(ProfileLaunchError, match="不支持 profile"):
        resolve_kernel_profile_launch("claude", "p-ds")


def test_pool_acquire_and_run_forward_model(monkeypatch):
    from tests.agent_driver.test_pool import AlivePane

    fake = AlivePane()
    captured_models: list[str | None] = []

    from frago.agent_driver import pool as pool_mod

    orig_cls = pool_mod.TmuxAgentSession

    class SpySession(orig_cls):
        def __init__(self, *args, **kwargs):
            captured_models.append(kwargs.get("model"))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(pool_mod, "TmuxAgentSession", SpySession)
    pool = WarmSessionPool(runner=fake)
    res = pool.run(
        "hi",
        agent_type="opencode",
        session_id="s-model",
        cwd="/tmp",
        env={"OPENCODE_CONFIG_CONTENT": "{}"},
        model="qwen3-coder",
        timeout_s=5,
    )
    assert res.status == "ok"
    assert captured_models == ["qwen3-coder"]


def test_ui_session_runner_merges_profile_env_and_model():
    seen: list[dict] = []

    class FakePool:
        def has(self, _sid):
            return False

        def peek(self, _sid):
            return None

        def run(self, text, *, env=None, model=None, **kwargs):
            seen.append({"text": text, "env": env, "model": model, **kwargs})
            return SimpleNamespace(status="ok", text="ok")

    runner = UiSessionRunner(pool=FakePool())  # type: ignore[arg-type]
    act = runner.send(
        "sid-1",
        "hello",
        agent_type="claude",
        cwd="/tmp",
        profile_env={"ANTHROPIC_MODEL": "deepseek-chat", "ANTHROPIC_API_KEY": "sk-test"},
        model="deepseek-chat",
    )
    assert act.status == "activating"
    assert seen[0]["env"]["FRAGO_SURFACE"] == "webui"
    assert seen[0]["env"]["ANTHROPIC_MODEL"] == "deepseek-chat"
    assert seen[0]["model"] == "deepseek-chat"


def test_workbench_new_session_forwards_profile_to_coreagent_and_tmux(
    fake_profiles, monkeypatch
):
    monkeypatch.setattr("frago.session.claude_sessions.register_webui_session", lambda _sid: None)

    def fake_require(agent_type: str):
        return workbench_agents.WorkbenchAgent(
            agent_type=agent_type,
            display_name=agent_type,
            installed=True,
            path=f"/bin/{agent_type}",
            family=agent_type,
            selectable=True,
            reason=None,
            id_origin="caller",
        )

    monkeypatch.setattr(workbench_agents, "require_selectable", fake_require)

    core_calls: list[dict] = []

    def fake_core_send(session_id, prompt, *, cwd, title=None, surface=None, profile_id=None):
        core_calls.append(
            {
                "session_id": session_id,
                "prompt": prompt,
                "cwd": cwd,
                "surface": surface,
                "profile_id": profile_id,
            }
        )

    monkeypatch.setattr("frago.server.services.coreagent_runner.send", fake_core_send, raising=False)

    tmux_calls: list[dict] = []

    class SpyUiRunner:
        def send(
            self,
            session_id,
            text,
            *,
            agent_type,
            cwd,
            timeout_s,
            native_session_id,
            profile_env=None,
            model=None,
        ):
            tmux_calls.append(
                {
                    "session_id": session_id,
                    "agent_type": agent_type,
                    "profile_env": profile_env,
                    "model": model,
                }
            )

    monkeypatch.setattr("frago.server.services.ui_session_runner.get_runner", lambda: SpyUiRunner())

    l1 = workbench_new_session.start_with_id("coreagent", "/tmp", "hi core", session_id=None, profile="p-ds")
    l2 = workbench_new_session.start_with_id("opencode", "/tmp", "hi opencode", session_id=None, profile="p-ds")
    for th in threading.enumerate():
        if th.name.startswith(("webui-new-coreagent-", "webui-new-session-")):
            th.join(timeout=5)

    assert core_calls[0]["profile_id"] == "p-ds"
    assert l1.profile_id == "p-ds"
    assert tmux_calls[0]["model"] == "deepseek-chat"
    assert l2.profile_id == "p-ds"


def test_post_workbench_sessions_profile_validation_and_forwarding(
    fake_profiles, monkeypatch, tmp_path
):
    from frago.server.app import create_app

    def fake_require(agent_type: str):
        return workbench_agents.WorkbenchAgent(
            agent_type=agent_type,
            display_name=agent_type,
            installed=True,
            path=f"/bin/{agent_type}",
            family=agent_type,
            selectable=True,
            reason=None,
            id_origin="caller",
        )

    monkeypatch.setattr(workbench_agents, "require_selectable", fake_require)

    received: list[dict] = []

    def fake_start_with_id(agent_type, cwd, prompt, *, session_id=None, profile=""):
        received.append({"agent": agent_type, "cwd": cwd, "profile": profile})
        return workbench_new_session.PendingLaunch(
            handle="h-1",
            agent_type=agent_type,
            display_name=agent_type,
            cwd=cwd,
            session_id=session_id or "core_1234",
            profile_id=profile,
        )

    monkeypatch.setattr(workbench_new_session, "start_with_id", fake_start_with_id)
    client = TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))

    bad_missing = client.post(
        "/api/workbench/sessions",
        json={"agent": "opencode", "cwd": str(tmp_path), "text": "hello", "profile": "no-such-profile"},
    )
    assert bad_missing.status_code == 400

    bad_incompat = client.post(
        "/api/workbench/sessions",
        json={"agent": "coreagent", "cwd": str(tmp_path), "text": "hello", "profile": OFFICIAL_ID},
    )
    assert bad_incompat.status_code == 400

    ok_resp = client.post(
        "/api/workbench/sessions",
        json={"agent": "opencode", "cwd": str(tmp_path), "text": "hello", "profile": "p-ds"},
    )
    assert ok_resp.status_code == 201
    assert received[-1]["profile"] == "p-ds"


def test_cli_agent_list_types_json(monkeypatch):
    fake_agents = [
        workbench_agents.WorkbenchAgent(
            agent_type="claude",
            display_name="Claude Code",
            installed=True,
            path="/usr/bin/claude",
            family="claude",
            selectable=True,
            reason=None,
            id_origin="caller",
        )
    ]
    monkeypatch.setattr(workbench_agents, "list_agents", lambda: fake_agents)
    monkeypatch.setattr(workbench_agents, "default_agent", lambda _a=None: "claude")

    res = CliRunner().invoke(agent_cli, ["list-types", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["default"] == "claude"
    assert len(data["agents"]) == 1
    assert data["agents"][0]["agent_type"] == "claude"


def test_cli_profile_list_json_masks_secrets(fake_profiles):
    res = CliRunner().invoke(profile_group, ["list", "--json"])
    assert res.exit_code == 0, res.output
    assert "sk-secret-deepseek-1234567890" not in res.output
    assert "sk-secret-decision-9999" not in res.output
    assert "sk-secret-custom-abcdef" not in res.output

    data = json.loads(res.output)
    assert data["active_profile_id"] == "p-ds"
    assert data["worker_profile_id"] == "p-ds"
    by_id = {p["id"]: p for p in data["profiles"]}
    assert "api_key" not in by_id["p-ds"]
    assert "decision_api_key" not in by_id["p-ds"]
    assert by_id["p-ds"]["api_key_masked"] == "sk-s****7890"
