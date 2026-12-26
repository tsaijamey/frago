"""`/api/workbench/agents` 在 Rev.2 口径下多回的那几格。

界面要靠它们分得清两件不同的事：**配的就是这一家**（保持清爽），与**配的那家后来没了**
（回显失效值、亮警示条、给修复出口）。把这两件事压成一个 ``default`` 字段，界面就只能猜。

``default`` 仍然是「保证能挑的那一个」——渠道零配置兜底那类调用方要的是这个。
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.init import agent_core, config_manager
from frago.init.models import Config
from frago.server.routes import workbench as workbench_routes
from frago.server.services import workbench_agents


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "frago-home" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_manager, "CONFIG_PATH", path)
    return path


@pytest.fixture(autouse=True)
def fake_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """一张假注册表 + 假内核探测：用例的答案不许取决于这台机器上装了什么。"""
    from tests.unit.server.test_workbench_agents import _driver

    drivers = {
        "claude": _driver(
            "claude", display_name="Claude Code", locate=lambda: None, accepts_session_id=True
        ),
        "codex": _driver(
            "codex", display_name="Codex CLI", locate=lambda: None, accepts_session_id=False
        ),
        "opencode": _driver(
            "opencode",
            display_name="opencode",
            locate=lambda: "/opt/homebrew/bin/opencode",
            accepts_session_id=False,
        ),
        "agy": _driver(
            "agy", display_name="Antigravity", locate=lambda: None, accepts_session_id=False
        ),
    }
    monkeypatch.setattr(workbench_agents, "registered_drivers", lambda: drivers)
    monkeypatch.setattr(
        workbench_agents, "_kernel_binary", lambda: (True, "/home/x/.frago/bin/frago-core")
    )
    monkeypatch.setattr(workbench_agents, "_kernel_connection_missing", lambda: False)


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(workbench_routes.router, prefix="/api")
    return TestClient(app)


class TestAgentsEndpointRev2:
    def test_reports_both_role_defaults_and_availability(self, client: TestClient) -> None:
        config_manager.save_config(
            Config(main_agent_kernel="opencode", worker_agent_kernel="coreagent")
        )

        body = client.get("/api/workbench/agents").json()

        assert body["main_default"]["agent_kernel"] == "opencode"
        assert body["main_default"]["blocked"] is False
        assert body["worker_default"]["agent_kernel"] == "coreagent"
        assert body["worker_default"]["follows_main"] is False
        assert "opencode" in body["availability"]
        assert "claude" in body["availability"]

    def test_worker_slot_left_alone_reports_following_main(self, client: TestClient) -> None:
        config_manager.save_config(Config(main_agent_kernel="opencode"))

        body = client.get("/api/workbench/agents").json()

        assert body["worker_default"]["follows_main"] is True
        assert body["worker_default"]["agent_kernel"] == "opencode"

    def test_a_stale_default_is_reported_and_not_swapped(self, client: TestClient) -> None:
        """配好的默认那家后来被卸载：如实报失效，``default`` 仍给一个能挑的。"""
        config_manager.save_config(Config(main_agent_kernel="agy"))
        monkeypatch_status = {"agy": "not_installed"}

        from frago.server.services import workbench_agents as wa

        original = wa._role_default

        def _patched(role: str):
            view = original(role)
            if role == "main":
                from dataclasses import replace

                return replace(
                    view, blocked=True, block_reason="agent.defaultNotInstalled",
                    availability="not_installed",
                )
            return view

        import unittest.mock as mock

        with mock.patch.object(wa, "_role_default", _patched):
            body = client.get("/api/workbench/agents").json()

        assert body["main_default"]["agent_kernel"] == "agy"
        assert body["main_default"]["blocked"] is True
        assert body["main_default"]["block_reason"] == "agent.defaultNotInstalled"
        # 兜底那份仍给一个跑得起来的答案（agy 没装，清单里第一个能挑的是 coreagent）。
        assert body["default"] == "coreagent"

    def test_availability_comes_from_the_single_probe(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent_core, "core_installed", lambda t: t != "agy")
        monkeypatch.setattr(agent_core, "coreagent_connection_missing", lambda: False)

        body = client.get("/api/workbench/agents").json()

        assert body["availability"]["agy"] == "not_installed"
        assert body["availability"]["opencode"] == "ready"

    def test_a_kernel_without_a_connection_is_reported_as_such(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(agent_core, "core_installed", lambda _t: True)
        monkeypatch.setattr(agent_core, "coreagent_connection_missing", lambda: True)

        body = client.get("/api/workbench/agents").json()

        assert body["availability"]["coreagent"] == "no_connection"
