"""Unit tests for G2 read-only connectivity probe, G3 DeepSeek preset, and G5 presets."""

import socket
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from frago.server.routes.settings import router as settings_router
from frago.server.services.profile_test_service import (
    ERR_INSUFFICIENT_BALANCE,
    ERR_INVALID_API_KEY,
    ERR_INVALID_KEY_FORMAT,
    ERR_INVALID_URL,
    ERR_MODEL_NOT_FOUND,
    ERR_NETWORK_ERROR,
)


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(settings_router, prefix="/api")
    return TestClient(app)


def _mock_response(
    status_code: int,
    *,
    json_body: dict | None = None,
    text_body: str | None = None,
    content_type: str = "application/json",
) -> httpx.Response:
    req = httpx.Request("POST", "https://api.deepseek.com/anthropic/v1/messages")
    if json_body is not None:
        return httpx.Response(
            status_code,
            request=req,
            json=json_body,
            headers={"content-type": content_type},
        )
    return httpx.Response(
        status_code,
        request=req,
        text=text_body or "",
        headers={"content-type": content_type},
    )


def test_endpoint_presets_deepseek_model_and_zhipu_openrouter():
    """G3 + G5: /api/settings/endpoint-presets uses deepseek-chat and includes zhipu & openrouter."""
    client = _make_client()
    resp = client.get("/api/settings/endpoint-presets")
    assert resp.status_code == 200
    presets = {p["id"]: p for p in resp.json()["presets"]}

    assert "deepseek" in presets
    assert presets["deepseek"]["default_model"] == "deepseek-chat"
    assert presets["deepseek"]["sonnet_model"] == "deepseek-chat"

    assert "zhipu" in presets
    assert presets["zhipu"]["base_url"] == "https://open.bigmodel.cn/api/anthropic"
    assert presets["zhipu"]["default_model"] == "glm-4.5"

    assert "openrouter" in presets
    assert presets["openrouter"]["base_url"] == "https://openrouter.ai/api"
    assert presets["openrouter"]["default_model"] == "anthropic/claude-sonnet-4"


def test_profile_probe_success_and_strictly_read_only(tmp_path: Path):
    """G2: Successful probe returns ok=True and writes zero files to disk."""
    client = _make_client()
    mock_post = AsyncMock(
        return_value=_mock_response(200, json_body={"id": "msg_1", "content": [{"text": "ok"}]})
    )

    with (
        patch("frago.init.profile_manager.PROFILES_PATH", tmp_path / "profiles.json"),
        patch("frago.init.config_manager.CONFIG_PATH", tmp_path / "config.json"),
        patch("frago.config.config_service.CONFIG_FILE", tmp_path / "gui_config.json"),
        patch("httpx.AsyncClient.post", mock_post),
    ):
        resp = client.post(
            "/api/settings/profiles/test",
            json={
                "endpoint_type": "deepseek",
                "api_key": "sk-valid-deepseek-key-123456",
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["error_code"] is None
    assert data["resolved_model"] == "deepseek-chat"
    assert data["resolved_url"] == "https://api.deepseek.com/anthropic"
    assert not (tmp_path / "profiles.json").exists()
    assert not (tmp_path / "gui_config.json").exists()
    assert not (tmp_path / "config.json").exists()


@pytest.mark.parametrize(
    ("payload", "side_effect", "expected_code"),
    [
        # 1. Invalid key format (Chinese / too short)
        (
            {"endpoint_type": "deepseek", "api_key": "中文密钥"},
            None,
            ERR_INVALID_KEY_FORMAT,
        ),
        # 2. Invalid API key (HTTP 401)
        (
            {"endpoint_type": "deepseek", "api_key": "sk-bad-key-1234567890"},
            _mock_response(401, json_body={"error": {"type": "authentication_error", "message": "invalid_api_key"}}),
            ERR_INVALID_API_KEY,
        ),
        # 3. Insufficient balance / quota (HTTP 402)
        (
            {"endpoint_type": "deepseek", "api_key": "sk-valid-key-1234567890"},
            _mock_response(402, json_body={"error": {"message": "insufficient_balance"}}),
            ERR_INSUFFICIENT_BALANCE,
        ),
        # 4a. Invalid URL (HTTP 404 HTML page)
        (
            {
                "endpoint_type": "custom",
                "api_key": "sk-valid-key-1234567890",
                "url": "https://example.com/wrong-path",
                "default_model": "deepseek-chat",
            },
            _mock_response(404, text_body="<!DOCTYPE html><html>404</html>", content_type="text/html"),
            ERR_INVALID_URL,
        ),
        # 4b. Invalid URL (DNS resolution failure)
        (
            {
                "endpoint_type": "custom",
                "api_key": "sk-valid-key-1234567890",
                "url": "https://nonexistent.invalid",
                "default_model": "deepseek-chat",
            },
            httpx.ConnectError("DNS failed", request=None),
            ERR_NETWORK_ERROR,
        ),
        # 5. Model not found (HTTP 400 / model_not_found)
        (
            {
                "endpoint_type": "deepseek",
                "api_key": "sk-valid-key-1234567890",
                "default_model": "deepseek-nonexistent",
            },
            _mock_response(400, json_body={"error": {"code": "model_not_found", "message": "Model does not exist"}}),
            ERR_MODEL_NOT_FOUND,
        ),
        # 6. Network timeout
        (
            {"endpoint_type": "deepseek", "api_key": "sk-valid-key-1234567890"},
            httpx.ReadTimeout("timed out"),
            ERR_NETWORK_ERROR,
        ),
    ],
)
def test_profile_probe_six_error_categories_and_no_disk_writes(
    tmp_path: Path, payload: dict, side_effect: object, expected_code: str
):
    """G2: All 6 diagnostic error codes map cleanly and leave disk untouched."""
    client = _make_client()

    async def _fake_post(*args, **kwargs):
        if isinstance(side_effect, Exception):
            raise side_effect
        return side_effect

    with (
        patch("frago.init.profile_manager.PROFILES_PATH", tmp_path / "profiles.json"),
        patch("frago.init.config_manager.CONFIG_PATH", tmp_path / "config.json"),
        patch("frago.config.config_service.CONFIG_FILE", tmp_path / "gui_config.json"),
        patch("httpx.AsyncClient.post", side_effect=_fake_post),
    ):
        resp = client.post("/api/settings/profiles/test", json=payload)

    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert data["error_code"] == expected_code
    assert data["message_zh"]
    assert data["message_en"]
    # Zero files written on failure
    assert not (tmp_path / "profiles.json").exists()
    assert not (tmp_path / "gui_config.json").exists()
    assert not (tmp_path / "config.json").exists()


def test_profile_probe_dns_gaierror_maps_to_invalid_url():
    """DNS gaierror specifically maps to invalid_url."""
    client = _make_client()
    dns_exc = httpx.ConnectError("Name or service not known")
    dns_exc.__cause__ = socket.gaierror(8, "nodename nor servname provided")

    with patch("httpx.AsyncClient.post", side_effect=dns_exc):
        resp = client.post(
            "/api/settings/profiles/test",
            json={
                "endpoint_type": "custom",
                "api_key": "sk-valid-key-1234567890",
                "url": "https://typo-domain.invalid",
                "default_model": "deepseek-chat",
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert data["error_code"] == ERR_INVALID_URL
