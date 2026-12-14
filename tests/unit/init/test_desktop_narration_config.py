"""虚拟桌面旁路播报模式（desktop.narration_mode）配置单一事实源与接口单测（UT-01）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from frago.init import config_manager
from frago.init.models import DESKTOP_NARRATION_MODES, Config, DesktopConfig
from frago.recipes import app_state
from frago.server.routes import workbench as workbench_routes


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """将 config_manager.CONFIG_PATH 隔离至临时目录，绝不触碰真实 ~/.frago/config.json。"""
    path = tmp_path / "frago-home" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_manager, "CONFIG_PATH", path)
    return path


class TestDesktopNarrationConfigSSOT:
    def test_defaults_to_broadcast_when_absent(self):
        assert DESKTOP_NARRATION_MODES == ("broadcast", "mute_audio", "silent")
        assert DesktopConfig().narration_mode == "broadcast"
        assert Config().desktop.narration_mode == "broadcast"
        assert config_manager.get_desktop_narration_mode() == "broadcast"

        config_manager.CONFIG_PATH.write_text(
            json.dumps({"schema_version": "1.0"}), encoding="utf-8"
        )
        assert config_manager.get_desktop_narration_mode() == "broadcast"

    def test_persists_all_allowed_modes_and_reloads_consistently(self, isolated_config: Path):
        for mode in DESKTOP_NARRATION_MODES:
            saved = config_manager.set_desktop_narration_mode(mode)
            assert saved == mode
            assert config_manager.get_desktop_narration_mode() == mode
            raw = json.loads(isolated_config.read_text(encoding="utf-8"))
            assert raw["desktop"]["narration_mode"] == mode
            assert config_manager.load_config().desktop.narration_mode == mode

    def test_rejects_invalid_narration_mode_values(self):
        for bad in ("off", "muted", "quiet", "", "BROADCAST"):
            with pytest.raises(ValueError):
                config_manager.set_desktop_narration_mode(bad)
            with pytest.raises(ValidationError):
                Config(desktop={"narration_mode": bad})  # type: ignore[arg-type]

        with pytest.raises(ValueError):
            config_manager.set_desktop_narration_mode(None)  # type: ignore[arg-type]


class TestDesktopNarrationEndpoints:
    def test_workbench_get_and_put_narration_mode(self, isolated_config: Path):
        app = FastAPI()
        app.include_router(workbench_routes.router, prefix="/api")
        client = TestClient(app)

        res0 = client.get("/api/workbench/desktop-voice/narration-mode")
        assert res0.status_code == 200
        assert res0.json() == {"narration_mode": "broadcast"}

        res_silent = client.put(
            "/api/workbench/desktop-voice/narration-mode",
            json={"narration_mode": "silent"},
        )
        assert res_silent.status_code == 200
        assert res_silent.json() == {"narration_mode": "silent"}
        assert config_manager.get_desktop_narration_mode() == "silent"

        res_readback = client.get("/api/workbench/desktop-voice/narration-mode")
        assert res_readback.status_code == 200
        assert res_readback.json() == {"narration_mode": "silent"}

        res_mute = client.put(
            "/api/workbench/desktop-voice/narration-mode",
            json={"narration_mode": "mute_audio"},
        )
        assert res_mute.status_code == 200
        assert res_mute.json() == {"narration_mode": "mute_audio"}
        assert config_manager.get_desktop_narration_mode() == "mute_audio"

        res_bad = client.put(
            "/api/workbench/desktop-voice/narration-mode",
            json={"narration_mode": "off"},
        )
        assert res_bad.status_code == 422
        assert config_manager.get_desktop_narration_mode() == "mute_audio"

    def test_app_agent_os_config_injects_server_narration_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        from frago.server.app import create_app

        monkeypatch.setattr(app_state, "APP_STATE_DIR", tmp_path / "app-state")
        config_manager.set_desktop_narration_mode("silent")

        client = TestClient(
            create_app(), follow_redirects=False, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000)
        )
        res = client.get("/app/agent_os/config.json")
        assert res.status_code == 200
        body = res.json()
        assert body["narrationMode"] == "silent"

        config_manager.set_desktop_narration_mode("mute_audio")
        res2 = client.get("/app/agent_os/config.json")
        assert res2.status_code == 200
        assert res2.json()["narrationMode"] == "mute_audio"

    def test_workbench_narration_endpoints_enforce_owner_auth(
        self, isolated_config: Path
    ):
        from frago.server.app import create_app

        client = TestClient(
            create_app(), follow_redirects=False, base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000)
        )
        # 带代理头且无 token 的请求不得绕过服务端鉴权读写配置
        unauth_get = client.get(
            "/api/workbench/desktop-voice/narration-mode",
            headers={"X-Forwarded-For": "203.0.113.5"},
        )
        assert unauth_get.status_code == 401

        unauth_put = client.put(
            "/api/workbench/desktop-voice/narration-mode",
            headers={"X-Forwarded-For": "203.0.113.5"},
            json={"narration_mode": "silent"},
        )
        assert unauth_put.status_code == 401
        assert config_manager.get_desktop_narration_mode() == "broadcast"

        # 本机 owner 正常通过鉴权读写持久化
        owner_put = client.put(
            "/api/workbench/desktop-voice/narration-mode",
            json={"narration_mode": "silent"},
        )
        assert owner_put.status_code == 200
        assert owner_put.json() == {"narration_mode": "silent"}

        owner_get = client.get("/api/workbench/desktop-voice/narration-mode")
        assert owner_get.status_code == 200
        assert owner_get.json() == {"narration_mode": "silent"}
