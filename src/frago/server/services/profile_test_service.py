"""Read-only model endpoint connectivity probe service.

Strictly read-only: NEVER writes profiles.json, gui_config.json, config.json,
or any other file on disk. Sends a minimal Anthropic-compatible probe request
(max_tokens=1) and maps failures into 6 structured user-friendly diagnostic codes.
"""

from __future__ import annotations

import logging
import socket
import time
from typing import Any

import httpx

from frago.init.configurator import (
    AUTH_STYLE_AUTH_TOKEN,
    PRESET_ENDPOINTS,
    resolve_auth_style,
    validate_endpoint_url,
)

logger = logging.getLogger(__name__)

# 6 structured diagnostic error codes aligned with 01-config-fields-report.md §4.6
ERR_INVALID_KEY_FORMAT = "invalid_key_format"
ERR_INVALID_API_KEY = "invalid_api_key"
ERR_INSUFFICIENT_BALANCE = "insufficient_balance"
ERR_INVALID_URL = "invalid_url"
ERR_MODEL_NOT_FOUND = "model_not_found"
ERR_NETWORK_ERROR = "network_error"

_MIN_KEY_LENGTH = 12
_PROBE_TIMEOUT_SECONDS = 15.0

_BALANCE_KEYWORDS = (
    "insufficient_balance",
    "insufficient_quota",
    "insufficient quota",
    "insufficient credit",
    "insufficient funds",
    "quota",
    "arrears",
    "overdue",
    "not_activated",
    "not activated",
    "billing",
    "payment",
    "balance",
    "credit",
    "real-name",
    "real_name",
    "实名",
    "欠费",
    "余额",
    "未开通",
)

_AUTH_KEYWORDS = (
    "invalid_api_key",
    "invalid api key",
    "authentication_error",
    "authentication failed",
    "unauthorized",
    "invalid x-api-key",
    "incorrect api key",
    "invalid token",
    "api key is invalid",
    "invalid_auth",
)

_MODEL_KEYWORDS = (
    "model_not_found",
    "model not found",
    "invalid model",
    "does not exist",
    "unknown model",
    "unsupported model",
    "no such model",
    "model is not supported",
)

_DNS_ERROR_MARKERS = (
    "name or service not known",
    "nodename nor servname",
    "getaddrinfo",
    "temporary failure in name resolution",
    "no address associated with hostname",
    "failed to resolve",
)


def _build_messages(error_code: str, model: str = "") -> tuple[str, str]:
    """Return bilingual (zh, en) plain-language user guidance for a diagnostic code."""
    if error_code == ERR_INVALID_KEY_FORMAT:
        return (
            "这串内容看起来不是有效的 API 密钥。请检查是否漏复制了一截，或不小心粘进了旁边的说明文字。",
            "This does not look like a valid API key. Check whether part of it was cut off or extra text was pasted.",
        )
    if error_code == ERR_INVALID_API_KEY:
        return (
            "服务商拒绝了这把密钥：可能是密钥复制错了、已被删除，或者在平台后台被禁用了。",
            "The provider rejected this API key. It may be mistyped, revoked, or disabled in your provider dashboard.",
        )
    if error_code == ERR_INSUFFICIENT_BALANCE:
        return (
            "密钥本身是正确的，但你在该平台的账户余额不足、尚未开通服务或需要先完成实名认证。充值/开通后再试即可。",
            "Your API key is recognized, but your account has insufficient balance, is not activated, or needs verification. Top up or activate it and retry.",
        )
    if error_code == ERR_INVALID_URL:
        return (
            "没有在这个地址找到 AI 接口。请检查网址有没有多打空格、少写字母，或者多粘了后面的路径。",
            "No AI API endpoint was found at this URL. Check for typos, extra spaces, or an extra trailing path.",
        )
    if error_code == ERR_MODEL_NOT_FOUND:
        label = model or "(empty)"
        return (
            f"平台识别了你的密钥，但找不到名为「{label}」的模型。请换用该平台文档里写明的准确模型代号。",
            f'The provider accepted your key, but could not find the model "{label}". Switch to a valid model ID listed in the provider documentation.',
        )
    return (
        "暂时连不上服务商服务器。请检查当前网络连接是否正常，确认浏览器能正常打开对应服务商官网后再重试。",
        "Unable to reach the provider server right now. Check your current internet connection and confirm you can open the provider website in your browser, then retry.",
    )


def _validate_api_key_format(api_key: str) -> bool:
    """Quick local check before making any network call."""
    if not api_key or len(api_key) < _MIN_KEY_LENGTH:
        return False
    if any(ch.isspace() for ch in api_key):
        return False
    try:
        api_key.encode("ascii")
    except UnicodeEncodeError:
        return False
    return True


def _resolve_probe_target(
    endpoint_type: str,
    url: str | None,
    default_model: str | None,
) -> tuple[str | None, str | None, str | None]:
    """Resolve (base_url, probe_url, model) using PRESET_ENDPOINTS as single truth source."""
    preset = PRESET_ENDPOINTS.get(endpoint_type)
    if preset:
        base_url = (url or "").strip() or str(preset["ANTHROPIC_BASE_URL"])
        model = (default_model or "").strip() or str(preset["ANTHROPIC_MODEL"])
    else:
        base_url = (url or "").strip()
        model = (default_model or "").strip()

    if not validate_endpoint_url(base_url):
        return None, None, model or None

    stripped = base_url.rstrip("/")
    if stripped.endswith("/v1/messages"):
        probe_url = stripped
    elif stripped.endswith("/v1"):
        probe_url = f"{stripped}/messages"
    else:
        probe_url = f"{stripped}/v1/messages"

    return base_url, probe_url, model or None


def _is_html_response(content_type: str, body_text: str) -> bool:
    ct = (content_type or "").lower()
    if "text/html" in ct:
        return True
    sample = (body_text or "").lstrip()[:64].lower()
    return sample.startswith("<!doctype html") or sample.startswith("<html")


def _extract_error_text(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                parts = [
                    str(err.get("type") or ""),
                    str(err.get("code") or ""),
                    str(err.get("message") or ""),
                ]
                return " ".join(p for p in parts if p).strip()
            if isinstance(err, str):
                return err
            msg = payload.get("message") or payload.get("detail")
            if msg:
                return str(msg)
    except Exception:
        pass
    return (response.text or "")[:300].strip()


def _classify_http_response(
    status_code: int,
    content_type: str,
    body_text: str,
    error_text: str,
) -> str | None:
    """Classify an HTTP response into None (ok) or one of the 6 diagnostic error codes."""
    if _is_html_response(content_type, body_text):
        return ERR_INVALID_URL

    if 200 <= status_code < 300:
        return None

    lower = f"{error_text} {body_text[:400]}".lower()

    if status_code == 402:
        return ERR_INSUFFICIENT_BALANCE

    if status_code in (403, 429) and any(k in lower for k in _BALANCE_KEYWORDS):
        return ERR_INSUFFICIENT_BALANCE

    if status_code == 401 or any(k in lower for k in _AUTH_KEYWORDS):
        return ERR_INVALID_API_KEY

    if status_code in (400, 404):
        if any(k in lower for k in _MODEL_KEYWORDS):
            return ERR_MODEL_NOT_FOUND
        if "not_found_error" in lower and "model" in lower:
            return ERR_MODEL_NOT_FOUND

    if status_code == 404:
        return ERR_INVALID_URL

    if any(k in lower for k in _BALANCE_KEYWORDS):
        return ERR_INSUFFICIENT_BALANCE

    if status_code == 403:
        return ERR_INVALID_API_KEY

    if status_code == 400 and "model" in lower:
        return ERR_MODEL_NOT_FOUND

    return ERR_NETWORK_ERROR


def _is_dns_error(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    visited: set[int] = set()
    while cur is not None and id(cur) not in visited:
        visited.add(id(cur))
        if isinstance(cur, socket.gaierror):
            return True
        msg = str(cur).lower()
        if any(marker in msg for marker in _DNS_ERROR_MARKERS):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


async def test_profile_connection(
    *,
    endpoint_type: str,
    api_key: str,
    url: str | None = None,
    default_model: str | None = None,
    auth: str | None = None,
    timeout: float = _PROBE_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Probe an AI provider endpoint without writing anything to disk."""
    clean_key = (api_key or "").strip()
    if not _validate_api_key_format(clean_key):
        msg_zh, msg_en = _build_messages(ERR_INVALID_KEY_FORMAT)
        return {
            "ok": False,
            "error_code": ERR_INVALID_KEY_FORMAT,
            "message_zh": msg_zh,
            "message_en": msg_en,
            "detail": "API key is empty, too short, or contains invalid characters.",
            "latency_ms": None,
            "resolved_url": None,
            "resolved_model": (default_model or "").strip() or None,
        }

    base_url, probe_url, resolved_model = _resolve_probe_target(
        endpoint_type=endpoint_type,
        url=url,
        default_model=default_model,
    )
    if not probe_url:
        msg_zh, msg_en = _build_messages(ERR_INVALID_URL)
        return {
            "ok": False,
            "error_code": ERR_INVALID_URL,
            "message_zh": msg_zh,
            "message_en": msg_en,
            "detail": "Invalid or missing API base URL.",
            "latency_ms": None,
            "resolved_url": base_url,
            "resolved_model": resolved_model,
        }

    if not resolved_model:
        msg_zh, msg_en = _build_messages(ERR_MODEL_NOT_FOUND, "")
        return {
            "ok": False,
            "error_code": ERR_MODEL_NOT_FOUND,
            "message_zh": msg_zh,
            "message_en": msg_en,
            "detail": "Model name is required.",
            "latency_ms": None,
            "resolved_url": base_url,
            "resolved_model": None,
        }

    auth_style = resolve_auth_style(
        endpoint_type, auth=auth, api_key=clean_key, url=base_url
    )
    headers = {
        "content-type": "application/json",
        "anthropic-version": "2023-06-01",
    }
    if auth_style == AUTH_STYLE_AUTH_TOKEN:
        headers["authorization"] = f"Bearer {clean_key}"
    else:
        headers["x-api-key"] = clean_key

    payload = {
        "model": resolved_model,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "hi"}],
    }

    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.post(probe_url, headers=headers, json=payload)
        latency_ms = int((time.monotonic() - started) * 1000)
    except httpx.TimeoutException as exc:
        msg_zh, msg_en = _build_messages(ERR_NETWORK_ERROR)
        return {
            "ok": False,
            "error_code": ERR_NETWORK_ERROR,
            "message_zh": msg_zh,
            "message_en": msg_en,
            "detail": f"Request timed out: {exc}",
            "latency_ms": None,
            "resolved_url": base_url,
            "resolved_model": resolved_model,
        }
    except httpx.HTTPError as exc:
        code = ERR_INVALID_URL if _is_dns_error(exc) else ERR_NETWORK_ERROR
        msg_zh, msg_en = _build_messages(code)
        return {
            "ok": False,
            "error_code": code,
            "message_zh": msg_zh,
            "message_en": msg_en,
            "detail": str(exc),
            "latency_ms": None,
            "resolved_url": base_url,
            "resolved_model": resolved_model,
        }
    except Exception as exc:  # pragma: no cover - defensive fallback
        logger.warning("Unexpected error probing profile endpoint: %s", exc)
        msg_zh, msg_en = _build_messages(ERR_NETWORK_ERROR)
        return {
            "ok": False,
            "error_code": ERR_NETWORK_ERROR,
            "message_zh": msg_zh,
            "message_en": msg_en,
            "detail": str(exc),
            "latency_ms": None,
            "resolved_url": base_url,
            "resolved_model": resolved_model,
        }

    content_type = response.headers.get("content-type", "")
    body_text = response.text or ""
    error_text = _extract_error_text(response)
    error_code = _classify_http_response(
        response.status_code, content_type, body_text, error_text
    )

    if error_code is None:
        return {
            "ok": True,
            "error_code": None,
            "message_zh": "连接测试成功，模型响应正常。",
            "message_en": "Connection verified successfully.",
            "detail": None,
            "latency_ms": latency_ms,
            "resolved_url": base_url,
            "resolved_model": resolved_model,
        }

    msg_zh, msg_en = _build_messages(error_code, resolved_model)
    return {
        "ok": False,
        "error_code": error_code,
        "message_zh": msg_zh,
        "message_en": msg_en,
        "detail": error_text or f"HTTP {response.status_code}",
        "latency_ms": latency_ms,
        "resolved_url": base_url,
        "resolved_model": resolved_model,
    }
