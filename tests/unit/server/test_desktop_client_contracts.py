"""Unit tests for the 4 minimal backend contracts supporting the Tauri v2 desktop client:

1. ``frago doctor --json`` CLI + ``GET /api/init/diagnostics`` unified diagnostics
2. ``GET/PUT /api/system/autostart`` thin wrapper over ``frago.autostart``
3. ``start_daemon`` port-conflict auto-drift + atomic ``~/.frago/run/server.json`` discovery
4. ``/api/init/check-deps`` & ``InitService.check_dependencies`` bare-machine criteria
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.autostart.base import AutostartStatus
from frago.cli.main import cli
from frago.init.models import DependencyCheckResult
from frago.server import daemon
from frago.server.routes.init import router as init_router
from frago.server.routes.system import router as system_router
from frago.server.services.init_service import InitService


class _FakeProc:
    def __init__(self, pid: int = 5150, exit_code: int | None = None) -> None:
        self.pid = pid
        self._exit_code = exit_code

    def poll(self) -> int | None:
        return self._exit_code


class _FakeAutostartManager:
    def __init__(self, enabled: bool = False) -> None:
        self._enabled = enabled
        self.platform_name = "TestOS"
        self.config_path = Path("/tmp/test-autostart.plist")

    def is_enabled(self) -> bool:
        return self._enabled

    def enable(self) -> tuple[bool, str]:
        self._enabled = True
        return True, "Autostart enabled"

    def disable(self) -> tuple[bool, str]:
        self._enabled = False
        return True, "Autostart disabled"

    def get_status(self) -> AutostartStatus:
        return AutostartStatus(
            enabled=self._enabled,
            platform=self.platform_name,
            config_path=self.config_path if self._enabled else None,
        )


def _make_test_client() -> TestClient:
    app = FastAPI()
    app.include_router(init_router, prefix="/api")
    app.include_router(system_router, prefix="/api")
    return TestClient(app)


# ---------------------------------------------------------------------------
# Contract 1: frago doctor --json & GET /api/init/diagnostics
# ---------------------------------------------------------------------------


def test_doctor_cli_json_outputs_unified_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["doctor", "--json"])
    assert result.exit_code == 0, result.output

    payload = json.loads(result.output)
    assert payload["schema_version"] == 1
    assert payload["overall_status"] in ("healthy", "needs_setup", "degraded", "error")
    assert isinstance(payload["ready_for_first_run"], bool)
    for key in (
        "uv",
        "python",
        "frago_core",
        "profiles",
        "config_files",
        "server",
        "autostart",
        "proxy",
        "cft",
        "smart_app_control",
        "apparmor_userns",
        "optional_tools",
    ):
        assert key in payload["checks"]
    assert payload["checks"]["optional_tools"]["node"]["required"] is False
    assert payload["checks"]["optional_tools"]["tmux"]["required"] is False
    assert payload["checks"]["optional_tools"]["claude_code"]["required"] is False


def test_init_diagnostics_http_route_matches_doctor_schema() -> None:
    client = _make_test_client()
    resp = client.get("/api/init/diagnostics")
    assert resp.status_code == 200
    data = resp.json()
    assert data["schema_version"] == 1
    assert "checks" in data and "frago_core" in data["checks"]
    assert "issues" in data and isinstance(data["issues"], list)


# ---------------------------------------------------------------------------
# Contract 2: GET / PUT /api/system/autostart
# ---------------------------------------------------------------------------


def test_system_autostart_get_and_put_toggle() -> None:
    fake_mgr = _FakeAutostartManager(enabled=False)
    client = _make_test_client()

    with patch("frago.autostart.get_autostart_manager", return_value=fake_mgr):
        r1 = client.get("/api/system/autostart")
        assert r1.status_code == 200
        assert r1.json()["supported"] is True
        assert r1.json()["enabled"] is False
        assert r1.json()["platform"] == "TestOS"

        r2 = client.put("/api/system/autostart", json={"enabled": True})
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["ok"] is True
        assert body2["enabled"] is True
        assert body2["config_path"] == str(fake_mgr.config_path)

        r3 = client.put("/api/system/autostart", json={"enabled": False})
        assert r3.status_code == 200
        assert r3.json()["ok"] is True
        assert r3.json()["enabled"] is False


def test_system_autostart_unsupported_platform_graceful() -> None:
    client = _make_test_client()
    with patch(
        "frago.autostart.get_autostart_manager",
        side_effect=NotImplementedError("Unsupported OS"),
    ):
        r = client.get("/api/system/autostart")
        assert r.status_code == 200
        assert r.json()["supported"] is False
        assert r.json()["enabled"] is False


# ---------------------------------------------------------------------------
# Contract 3: Port-conflict auto-drift + atomic ~/.frago/run/server.json
# ---------------------------------------------------------------------------


def test_start_daemon_drifts_port_and_writes_discovery_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "server.pid"
    monkeypatch.setattr("frago.server.launch_guard.assert_system_install", lambda: None)
    monkeypatch.setattr(daemon, "get_pid_file", lambda: pid_file)
    monkeypatch.setattr(daemon, "get_log_file", lambda: tmp_path / "server.log")
    monkeypatch.setattr(daemon, "_is_systemd_managed", lambda: False)
    monkeypatch.setattr(daemon, "cleanup_stale_pid", lambda: False)
    monkeypatch.setattr(daemon, "is_server_running", lambda: (False, None))
    monkeypatch.setattr(daemon, "get_server_port", lambda: 8093)
    monkeypatch.setattr(daemon, "check_port_available", lambda: (False, "other-app (PID: 99)"))
    monkeypatch.setattr(
        daemon, "find_available_daemon_port", lambda start_port, host=None: start_port + 1
    )

    captured_env: dict[str, str] = {}

    def _fake_popen(_cmd, **kwargs):
        captured_env.update(kwargs.get("env") or {})
        return _FakeProc(pid=7788)

    monkeypatch.setattr(daemon.subprocess, "Popen", _fake_popen)

    observed_health_ports: list[int | None] = []

    def _fake_healthy(*, proc=None, port=None, **_kwargs):
        observed_health_ports.append(port)
        return True, f"port={port}"

    monkeypatch.setattr(daemon, "_wait_for_healthy", _fake_healthy)

    ok, msg = daemon.start_daemon()
    assert ok is True, msg
    assert "8095" in msg
    assert captured_env.get("FRAGO_SERVER_PORT") == "8095"
    assert observed_health_ports == [8095]

    discovery = daemon.read_server_discovery()
    assert discovery is not None
    assert discovery["port"] == 8095
    assert discovery["pid"] == 7788
    assert discovery["url"] == "http://127.0.0.1:8095"
    assert discovery["version"]
    assert discovery["started_at"]

    # Clearing removes server.json cleanly
    daemon.clear_server_discovery()
    assert daemon.read_server_discovery() is None


def test_start_daemon_cleans_discovery_on_unhealthy_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "server.pid"
    monkeypatch.setattr("frago.server.launch_guard.assert_system_install", lambda: None)
    monkeypatch.setattr(daemon, "get_pid_file", lambda: pid_file)
    monkeypatch.setattr(daemon, "get_log_file", lambda: tmp_path / "server.log")
    monkeypatch.setattr(daemon, "_is_systemd_managed", lambda: False)
    monkeypatch.setattr(daemon, "cleanup_stale_pid", lambda: False)
    monkeypatch.setattr(daemon, "is_server_running", lambda: (False, None))
    monkeypatch.setattr(daemon, "check_port_available", lambda: (True, None))
    monkeypatch.setattr(daemon.subprocess, "Popen", lambda *_a, **_k: _FakeProc(pid=1111, exit_code=1))
    monkeypatch.setattr(daemon, "_wait_for_healthy", lambda **_k: (False, "exited"))

    ok, _msg = daemon.start_daemon()
    assert ok is False
    assert not pid_file.exists()
    assert daemon.read_server_discovery() is None


# ---------------------------------------------------------------------------
# Contract 4: /api/init/check-deps bare-machine criteria
# ---------------------------------------------------------------------------


def test_check_deps_satisfied_with_frago_core_only_without_node_claude_tmux(
    tmp_path: Path,
) -> None:
    prof_path = tmp_path / "profiles.json"
    prof_path.write_text('{"profiles": [{"id": "default"}]}', encoding="utf-8")

    fake_deps = {
        "frago-core": DependencyCheckResult(
            name="frago-core",
            installed=True,
            version="1.5.146",
            path="/Users/test/.frago/bin/frago-core",
            version_sufficient=True,
            required_version="0.1.0",
            optional=False,
        ),
        "node": DependencyCheckResult(
            name="node", installed=False, required_version="20.0.0", optional=True
        ),
        "claude-code": DependencyCheckResult(
            name="claude-code", installed=False, required_version="1.0.0", optional=True
        ),
        "tmux": DependencyCheckResult(
            name="tmux", installed=False, required_version="1.0.0", optional=True
        ),
    }

    client = _make_test_client()
    with (
        patch("frago.server.services.init_service.parallel_dependency_check", return_value=fake_deps),
        patch("frago.server.services.init_service.PROFILES_PATH", prof_path),
    ):
        resp = client.post("/api/init/check-deps")
        assert resp.status_code == 200
        data = resp.json()
        assert data["all_satisfied"] is True
        assert data["node"]["optional"] is True
        assert data["claude_code"]["optional"] is True
        assert data["tmux"]["optional"] is True
        assert data["frago_core"]["optional"] is False
        assert data["frago_core"]["installed"] is True
        assert data["profiles_configured"] is True


def test_check_deps_unsatisfied_when_frago_core_missing(tmp_path: Path) -> None:
    prof_path = tmp_path / "profiles.json"
    fake_deps = {
        "frago-core": DependencyCheckResult(
            name="frago-core",
            installed=False,
            version_sufficient=False,
            required_version="0.1.0",
            optional=False,
            error="missing",
        ),
        "node": DependencyCheckResult(
            name="node", installed=True, version="22.0.0", version_sufficient=True, required_version="20.0.0", optional=True
        ),
        "claude-code": DependencyCheckResult(
            name="claude-code", installed=True, version="2.0.0", version_sufficient=True, required_version="1.0.0", optional=True
        ),
        "tmux": DependencyCheckResult(
            name="tmux", installed=True, version="3.4", version_sufficient=True, required_version="1.0.0", optional=True
        ),
    }

    with (
        patch("frago.server.services.init_service.parallel_dependency_check", return_value=fake_deps),
        patch("frago.server.services.init_service.PROFILES_PATH", prof_path),
    ):
        result = InitService.check_dependencies()
        assert result["all_satisfied"] is False
        assert result["profiles_configured"] is False
