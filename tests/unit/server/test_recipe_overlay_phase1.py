"""阶段 1 门禁单测：has_page 透出、RECIPE_STATE_CHANGED 单调版本广播、CLI 写模式上报与 RECIPE_APP_OPEN 透传。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.recipes.runner import _is_readonly_recipe_mode
from frago.server.routes import bus as bus_routes
from frago.server.routes import recipes as recipes_routes
from frago.server.websocket import (
    MessageType,
    broadcast_recipe_state_changed,
    get_server_boot_id,
    next_recipe_rev,
    reset_recipe_revs,
)


def _make_app() -> FastAPI:
    app = FastAPI()
    app.include_router(recipes_routes.router, prefix="/api")
    app.include_router(bus_routes.router)
    return app


def test_list_recipes_exposes_has_page_boolean():
    """GET /api/recipes 必须透出每个配方的 has_page 布尔字段。"""
    app = _make_app()
    fake_recipes = [
        SimpleNamespace(
            name="frago_text_studio",
            title={"zh-CN": "文本工作台"},
            description="editor",
            category="workflow",
            icon=None,
            tags=["writing"],
            path="/tmp/a",
            source="user",
            runtime="python",
        ),
        SimpleNamespace(
            name="cli_only_tool",
            title={},
            description="cli",
            category="atomic",
            icon=None,
            tags=[],
            path="/tmp/b",
            source="user",
            runtime="python",
        ),
    ]
    fake_sm = SimpleNamespace(
        is_initialized=lambda: True,
        get_recipes=lambda: fake_recipes,
    )
    with (
        patch.object(recipes_routes.StateManager, "get_instance", return_value=fake_sm),
        patch.object(recipes_routes.folders, "assignments", return_value={}),
        patch.object(
            recipes_routes,
            "has_page",
            side_effect=lambda name: name == "frago_text_studio",
        ),
    ):
        client = TestClient(app)
        resp = client.get("/api/recipes")
        assert resp.status_code == 200
        items = {item["name"]: item for item in resp.json()}
        assert items["frago_text_studio"]["has_page"] is True
        assert items["cli_only_tool"]["has_page"] is False


def test_recipe_rev_monotonic_and_bus_recipe_changed_broadcast():
    """POST /api/bus/recipe-changed 必须广播带单调递增 recipe_rev 与 server_boot_id 的事件。"""
    reset_recipe_revs()
    assert next_recipe_rev("demo_recipe", "default") == 1
    assert next_recipe_rev("demo_recipe", "default") == 2
    assert next_recipe_rev("demo_recipe", "slot_b") == 1

    app = _make_app()
    captured: list[dict] = []

    async def fake_broadcast(msg: dict) -> None:
        captured.append(msg)

    with patch("frago.server.websocket.manager.broadcast", side_effect=fake_broadcast):
        client = TestClient(app)
        r1 = client.post(
            "/api/bus/recipe-changed",
            json={
                "recipe": "frago_text_studio",
                "slot": "default",
                "mode": "save_content",
                "source_session_id": "sess-1",
                "resource_id": "doc-42",
            },
        )
        r2 = client.post(
            "/api/bus/recipe-changed",
            json={
                "recipe": "frago_text_studio",
                "slot": "default",
                "mode": "reformat",
            },
            headers={"X-Frago-Session-Id": "sess-2"},
        )
        assert r1.status_code == 200
        assert r2.status_code == 200
        b1, b2 = r1.json(), r2.json()
        assert b1["ok"] is True
        assert b1["recipe_rev"] == 1
        assert b2["recipe_rev"] == 2
        assert b1["server_boot_id"] == get_server_boot_id()
        assert len(captured) == 2
        assert captured[0]["type"] == MessageType.RECIPE_STATE_CHANGED
        assert captured[0]["data"]["source_session_id"] == "sess-1"
        assert captured[0]["data"]["resource_id"] == "doc-42"
        assert captured[1]["data"]["source_session_id"] == "sess-2"


def test_show_recipe_app_forwards_source_session_id_and_resource_id():
    """RECIPE_APP_OPEN 必须透传可选 source_session_id 与 resource_id。"""
    app = _make_app()
    captured: list[dict] = []

    async def fake_broadcast(msg: dict) -> None:
        captured.append(msg)
        req_id = msg.get("data", {}).get("request_id")
        if req_id and req_id in recipes_routes._pending_shows:
            recipes_routes._pending_shows[req_id].set()

    with (
        patch.object(recipes_routes, "has_page", return_value=True),
        patch("frago.server.websocket.manager.broadcast", side_effect=fake_broadcast),
        patch("frago.server.websocket.ConnectionManager.connection_count", new=1),
    ):
        client = TestClient(app)
        resp = client.post(
            "/api/recipe-apps/frago_text_studio/show",
            json={
                "slot": "default",
                "source_session_id": "sess-xyz",
                "resource_id": "doc-9",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["delivered"] is True
        assert len(captured) == 1
        assert captured[0]["type"] == MessageType.RECIPE_APP_OPEN
        data = captured[0]["data"]
        assert data["name"] == "frago_text_studio"
        assert data["source_session_id"] == "sess-xyz"
        assert data["resource_id"] == "doc-9"
        assert data["server_boot_id"] == get_server_boot_id()


def test_is_readonly_recipe_mode_distinguishes_export_from_write(tmp_path: Path):
    """@export 标记的方法应被判为只读，其余非导出方法判为可写模式。"""
    script = tmp_path / "recipe.py"
    script.write_text(
        """# frago-recipe/1
from frago_recipe import Recipe, export, action

class Demo(Recipe):
    name = "demo"
    default_mode = "open"

    @export
    def mode_library(self, params):
        return {"docs": []}

    @action
    def mode_save_content(self, params):
        return {"ok": True}

    def mode_generate(self, params):
        return {"ok": True}
""",
        encoding="utf-8",
    )
    fake_recipe = SimpleNamespace(script_path=script)
    assert _is_readonly_recipe_mode(fake_recipe, {"mode": "library"}) is True
    assert _is_readonly_recipe_mode(fake_recipe, {"mode": "save_content"}) is False
    assert _is_readonly_recipe_mode(fake_recipe, {"mode": "generate"}) is False
    assert _is_readonly_recipe_mode(fake_recipe, {"mode": "generate", "readonly": True}) is True


def test_ontology_registers_recipe_state_changed_event():
    """后端权威本体 frago.json 必须登记 RecipeStateChangedEvent 与 ContentViewerSurface 会话关联。"""
    ontology_path = Path(__file__).resolve().parents[3] / "src/frago/ontology/frago.json"
    schema = json.loads(ontology_path.read_text(encoding="utf-8"))
    events = schema["domain_classes"]["Occurrent.Event"]
    event_ids = {e["class_id"]: e for e in events}
    assert "RecipeStateChangedEvent" in event_ids
    assert "RECIPE_STATE_CHANGED" in event_ids["RecipeStateChangedEvent"]["event_types"]

    resources = {
        r["class_id"]: r
        for r in schema["domain_classes"]["Continuant.IndependentContinuant.Resource"]
    }
    assert "source_session_id" in resources["ContentViewerSurface"]["optional_attributes"]
