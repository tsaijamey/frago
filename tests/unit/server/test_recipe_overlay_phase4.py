"""阶段 4 门禁单测：同源轻量动作桥 /api/bus/recipe-ui-action 与会话解耦语音 auto_send=false 隔离。"""

from __future__ import annotations

import base64
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.server.routes import bus as bus_routes
from frago.server.routes import workbench as workbench_routes
from frago.server.websocket import MessageType, get_server_boot_id


def _make_app() -> FastAPI:
    app = FastAPI()
    app.include_router(bus_routes.router)
    app.include_router(workbench_routes.router, prefix="/api")
    return app


def test_bus_recipe_ui_action_validates_ops_and_broadcasts():
    """/api/bus/recipe-ui-action 仅放行 aos 同构六动词并广播 RECIPE_UI_ACTION。"""
    app = _make_app()
    captured: list[dict] = []

    async def fake_broadcast(msg: dict) -> None:
        captured.append(msg)

    with patch("frago.server.websocket.manager.broadcast", side_effect=fake_broadcast):
        client = TestClient(app)
        bad = client.post(
            "/api/bus/recipe-ui-action",
            json={
                "recipe": "frago_text_studio",
                "actions": [{"op": "exec_shell", "cmd": "rm -rf /"}],
            },
        )
        assert bad.status_code == 400

        ok = client.post(
            "/api/bus/recipe-ui-action",
            json={
                "recipe": "frago_text_studio",
                "slot": "default",
                "session_id": "sess-p4",
                "actions": [
                    {"op": "cursor", "selector": "#save-btn"},
                    {"op": "click", "selector": "#save-btn"},
                    {"op": "overlay", "selector": "#para-3", "label": "已修改第 3 段"},
                ],
            },
        )
        assert ok.status_code == 200
        body = ok.json()
        assert body["ok"] is True
        assert body["count"] == 3
        assert body["server_boot_id"] == get_server_boot_id()
        assert len(captured) == 1
        assert captured[0]["type"] == MessageType.RECIPE_UI_ACTION
        assert captured[0]["data"]["session_id"] == "sess-p4"
        assert len(captured[0]["data"]["actions"]) == 3


def test_desktop_voice_transcribe_auto_send_false_never_touches_desktop_operator():
    """复用 /api/workbench/desktop-voice/transcribe(auto_send=false) 时绝不触发 desktop-operator 派发或拉起 stage。"""
    app = _make_app()
    fake_audio = base64.b64encode(b"x" * 128).decode("ascii")

    with (
        patch(
            "frago.server.services.stage_orchestrator.transcribe_desktop_audio",
            return_value={
                "text": "帮我把第三段改成更精炼的版本",
                "language": "zh",
                "model": "whisper-local",
                "tier": 0,
                "stt_backend": "local",
            },
        ),
        patch(
            "frago.server.services.stage_orchestrator.dispatch_desktop_voice_command",
            side_effect=AssertionError("auto_send=false 严禁触发 desktop-operator 派发"),
        ),
    ):
        client = TestClient(app)
        resp = client.post(
            "/api/workbench/desktop-voice/transcribe",
            json={
                "audio_base64": fake_audio,
                "mime_type": "audio/webm",
                "language": "zh-CN",
                "session_id": "sess-user-normal",
                "auto_send": False,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["text"] == "帮我把第三段改成更精炼的版本"
        assert data["dispatched"] is False
        assert data["session_id"] == "sess-user-normal"
