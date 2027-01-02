"""Single-process async multi-connection pool for Feishu WebSocket streams.

Phase 2 (底噪瘦身 · PM-RELEASE-20261229-RESOURCE-BOUNDARY-P1P2-1):
Replaces N × (``uv run`` + ``python feishu_stream_messages/recipe.py``) = 2N
subprocesses (~2.98 GiB for 13 channels) with ONE in-process ``asyncio``
connection manager (:class:`FeishuMultiStreamManager`) hosting N independent
:class:`FeishuChannelConnection` coroutines inside the Frago server process.

Key guarantees:
1. Per-channel isolation: each channel maintains its own ``(app_id, app_secret)``,
   ``bot_open_id``, ``lark.Client``, WebSocket connection, ping loop, frame
   reassembly cache, reconnect backoff, and ``chat_name`` cache. One channel's
   auth error or disconnect never impacts sibling channels.
2. Zero ``lark_oapi.ws.client`` global-loop coupling: drives the Feishu WS
   protobuf ``Frame`` protocol natively over ``asyncio`` + ``websockets`` and
   offloads blocking REST calls via ``asyncio.to_thread`` with
   ``requests.Session(trust_env=False)`` (never mutates global proxy env vars).
3. Silent unsubscribed event filtering (:class:`SilentUnsubscribedEventDispatcher`):
   unsubscribed Feishu events (e.g. ``im.message.message_read_v1``,
   ``im.message.reaction.created_v1``, ``im.message.reaction.deleted_v1``) are
   silently ACKed with HTTP 200 and aggregated in lightweight diagnostic
   counters — zero ``EventException``, zero error logs, zero tracebacks, zero
   Feishu retries.
4. Hot lifecycle operations: supports hot ``add_channel``, ``remove_channel``,
   ``restart_channel``, and diff-based ``reload`` without disrupting unaffected
   connections.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import http
import inspect
import json
import logging
import os
import re
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

from frago.file_guard import atomic_write_text, locked_file

if TYPE_CHECKING:
    from frago.server.services.ingestion.scheduler import ChannelConfig

logger = logging.getLogger(__name__)

FEISHU_DOMAIN = "https://open.feishu.cn"
FEISHU_WS_ENDPOINT_URL = f"{FEISHU_DOMAIN}/callback/ws/endpoint"
FEISHU_TOKEN_URL = f"{FEISHU_DOMAIN}/open-apis/auth/v3/tenant_access_token/internal"
FEISHU_BOT_INFO_URL = f"{FEISHU_DOMAIN}/open-apis/bot/v3/info"

# Protocol constants matching lark_oapi.ws.const / enum
FRAME_CONTROL = 0
FRAME_DATA = 1
MSG_TYPE_EVENT = "event"
MSG_TYPE_CARD = "card"
MSG_TYPE_PING = "ping"
MSG_TYPE_PONG = "pong"

HEADER_TYPE = "type"
HEADER_MESSAGE_ID = "message_id"
HEADER_SUM = "sum"
HEADER_SEQ = "seq"
HEADER_TRACE_ID = "trace_id"
HEADER_BIZ_RT = "biz_rt"

_NO_PROXY_FEISHU_DOMAINS = (
    "open.feishu.cn",
    ".feishu.cn",
    "feishu.cn",
    "open.larksuite.com",
    ".larksuite.com",
    "localhost",
    "127.0.0.1",
    "::1",
)

PLACEHOLDER_MAP = {
    "sticker": "[表情包]",
    "audio": "[音频]",
    "media": "[视频]",
    "folder": "[文件夹]",
    "share_chat": "[分享群名片]",
    "share_user": "[分享个人名片]",
    "location": "[位置]",
    "video_chat": "[视频会议]",
    "todo": "[待办]",
    "vote": "[投票]",
    "merge_forward": "[合并转发]",
    "hongbao": "[红包]",
}

DEFAULT_P2P_POLICY: dict[str, Any] = {
    "enabled": True,
    "require_keyword": False,
    "whitelist_mode": "open",
    "whitelist_open_ids": [],
}

_DIRECTORY_THREAD_LOCK = threading.Lock()
_MAX_IGNORED_EVENT_BUCKETS = 256


def _safe_str(val: Any) -> str:
    return str(val or "").strip()


def _ensure_feishu_no_proxy_entries() -> None:
    """Append Feishu domains to NO_PROXY/no_proxy without removing user proxy vars."""
    existing = [
        item.strip()
        for key in ("NO_PROXY", "no_proxy")
        for item in os.environ.get(key, "").split(",")
        if item.strip()
    ]
    merged = ",".join(dict.fromkeys([*existing, *_NO_PROXY_FEISHU_DOMAINS]))
    os.environ["NO_PROXY"] = merged
    os.environ["no_proxy"] = merged


def _make_direct_http_session():
    """Return a requests.Session that bypasses env/OS proxies without mutating os.environ."""
    import requests

    sess = requests.Session()
    sess.trust_env = False
    return sess


def _ws_connect_kwargs() -> dict[str, Any]:
    import websockets

    params = inspect.signature(websockets.connect).parameters
    kwargs: dict[str, Any] = {}
    if "proxy" in params:
        kwargs["proxy"] = None
    return kwargs


def _extract_event_identity(payload: bytes | str) -> tuple[str, str, str]:
    """Parse Feishu JSON event payload into ``(schema, event_type, event_key)``.

    Returns ``("", "", "")`` if payload is not valid JSON or carries neither
    v2 (``schema`` + ``header.event_type``) nor v1 (``uuid`` + ``event.type``).
    """
    try:
        text = payload.decode("utf-8") if isinstance(payload, (bytes, bytearray)) else str(payload)
        raw = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
        return "", "", ""
    if not isinstance(raw, dict):
        return "", "", ""
    if raw.get("schema"):
        header = raw.get("header")
        event_type = str(header.get("event_type") or "").strip() if isinstance(header, dict) else ""
        if event_type:
            return "p2", event_type, f"p2.{event_type}"
        return "p2", "", ""
    if raw.get("uuid"):
        ev = raw.get("event")
        event_type = str(ev.get("type") or "").strip() if isinstance(ev, dict) else ""
        if event_type:
            return "p1", event_type, f"p1.{event_type}"
        return "p1", "", ""
    return "", "", ""


class SilentUnsubscribedEventDispatcher:
    """Wrapper around ``lark.EventDispatcherHandler`` that silently ignores unsubscribed events.

    Instead of letting ``EventDispatcherHandler._do_without_validation`` raise
    ``EventException("processor not found, type: ...")`` — which causes error-level
    log storms, tracebacks, and HTTP 500 retry loops from Feishu — any event whose
    ``<schema>.<event_type>`` key has no registered processor is counted in a
    lightweight in-memory diagnostic dictionary and returns ``None`` (HTTP 200 ACK).
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._total_ignored: int = 0
        self._ignored_by_type: dict[str, int] = {}

    @property
    def inner(self) -> Any:
        return self._inner

    def get_callback_processor(self, event_key: str) -> Any | None:
        cmap = getattr(self._inner, "_callback_processor_map", None) or {}
        return cmap.get(event_key)

    def get_event_processor(self, event_key: str) -> Any | None:
        pmap = getattr(self._inner, "_processorMap", None) or {}
        return pmap.get(event_key)

    def is_registered(self, event_key: str) -> bool:
        if not event_key:
            return False
        return (
            self.get_callback_processor(event_key) is not None
            or self.get_event_processor(event_key) is not None
        )

    def inspect_payload(self, payload: bytes | str) -> tuple[str, str, bool]:
        """Return ``(event_key, event_type, registered)`` for a raw Feishu payload."""
        _schema, event_type, event_key = _extract_event_identity(payload)
        return event_key, event_type, self.is_registered(event_key)

    def record_ignored(self, event_type: str, event_key: str = "") -> None:
        """Increment silent diagnostic counters without logging any warning or error."""
        self._total_ignored += 1
        bucket = event_type or event_key or "unknown"
        if bucket in self._ignored_by_type:
            self._ignored_by_type[bucket] += 1
        elif len(self._ignored_by_type) < _MAX_IGNORED_EVENT_BUCKETS:
            self._ignored_by_type[bucket] = 1
        else:
            self._ignored_by_type["_other"] = self._ignored_by_type.get("_other", 0) + 1

    def _do_without_validation(self, payload: bytes) -> Any:
        event_key, event_type, registered = self.inspect_payload(payload)
        if not registered:
            self.record_ignored(event_type, event_key)
            return None
        return self._inner._do_without_validation(payload)

    def do_without_validation(self, payload: bytes) -> Any:
        return self._do_without_validation(payload)

    def stats(self) -> dict[str, Any]:
        return {
            "total_ignored": self._total_ignored,
            "by_event_type": dict(self._ignored_by_type),
        }

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


# ── Helpers mirrored from feishu_stream_messages/recipe.py for 100% parity ───


def _build_card_action_event(
    event: Any,
    *,
    channel_name: str = "feishu",
    secret_profile: str = "",
) -> dict[str, Any]:
    ev = getattr(event, "event", event)
    operator = getattr(ev, "operator", None)
    action = getattr(ev, "action", None)
    context = getattr(ev, "context", None)

    raw_value = getattr(action, "value", None)
    if isinstance(raw_value, str):
        try:
            raw_value = json.loads(raw_value)
        except json.JSONDecodeError:
            raw_value = {"raw": raw_value}
    if not isinstance(raw_value, dict):
        raw_value = {}

    raw_form = getattr(action, "form_value", None)
    if isinstance(raw_form, str):
        try:
            raw_form = json.loads(raw_form)
        except json.JSONDecodeError:
            raw_form = {}
    if not isinstance(raw_form, dict):
        raw_form = {}

    chat_type = _safe_str(
        getattr(context, "chat_type", "")
        or getattr(ev, "chat_type", "")
        or raw_value.get("chat_type")
    )
    resolved_profile = _safe_str(secret_profile)
    correlation_id = _safe_str(
        raw_value.get("correlation_id") or raw_form.get("correlation_id")
    )

    selected_keys: list[str] = []
    if raw_value.get("key"):
        selected_keys.append(_safe_str(raw_value.get("key")))
    form_keys = raw_form.get("selected_keys") or raw_form.get("selected_key")
    if isinstance(form_keys, list):
        for item in form_keys:
            s = _safe_str(item)
            if s and s not in selected_keys:
                selected_keys.append(s)
    elif isinstance(form_keys, str) and form_keys.strip():
        s = form_keys.strip()
        if s not in selected_keys:
            selected_keys.append(s)

    if _safe_str(raw_value.get("action")) == "cancel_auto_select":
        action_kind = "cancel_auto_select"
        text = ""
    elif raw_value.get("suggestion_text") is not None:
        action_kind = "suggestion"
        text = _safe_str(raw_value.get("suggestion_text"))
    elif raw_form:
        action_kind = "form"
        text = _safe_str(raw_form.get("answer_text") or raw_form.get("note"))
    else:
        action_kind = "select"
        text = _safe_str(raw_value.get("text"))

    return {
        "type": "card_action",
        "channel": channel_name or "feishu",
        "secret_profile": resolved_profile,
        "correlation_id": correlation_id,
        "operator": {
            "open_id": _safe_str(getattr(operator, "open_id", "")),
            "user_id": _safe_str(getattr(operator, "user_id", "")),
            "union_id": _safe_str(getattr(operator, "union_id", "")),
        },
        "context": {
            "open_message_id": _safe_str(getattr(context, "open_message_id", "")),
            "open_chat_id": _safe_str(getattr(context, "open_chat_id", "")),
            "chat_type": chat_type,
        },
        "submission": {
            "action_kind": action_kind,
            "selected_keys": selected_keys,
            "text": text,
            "raw_value": dict(raw_value),
            "raw_form_value": raw_form,
        },
        "triggered_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _build_frozen_card(resolved_summary: dict[str, Any] | None, status: str = "answered") -> dict[str, Any]:
    summary = resolved_summary if isinstance(resolved_summary, dict) else {}
    answer_text = _safe_str(summary.get("answer_text"))
    answered_by = _safe_str(summary.get("answered_by"))
    answered_at = _safe_str(summary.get("answered_at"))

    if status == "answered":
        title = "已提交决策"
        template = "green"
    elif status == "superseded":
        title = "已在对话/WebUI 中处理"
        template = "grey"
    else:
        title = "决策卡已失效"
        template = "grey"

    lines = []
    if answer_text:
        lines.append(answer_text)
    meta = [
        x
        for x in (
            f"操作人：{answered_by}" if answered_by else "",
            f"时间：{answered_at}" if answered_at else "",
        )
        if x
    ]
    if meta:
        lines.append(" · ".join(meta))
    if not lines:
        lines.append(f"当前状态：{status}")

    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": "\n\n".join(lines)},
            ]
        },
    }


def _unwrap_card_action_result(result: Any) -> tuple[int | None, Any]:
    """兼容拆包 ``handle_card_action`` 返回的 ``(status_code, body)`` 二元组与直接返回 ``dict`` 的回调替身。"""
    if (
        isinstance(result, tuple)
        and len(result) == 2
        and isinstance(result[0], int)
        and not isinstance(result[0], bool)
    ):
        return result[0], result[1]
    return None, result


def _build_card_trigger_response(
    toast_type: str,
    toast_content: str,
    card_dict: dict[str, Any] | None = None,
) -> Any:
    try:
        from lark_oapi.event.callback.model.p2_card_action_trigger import (
            CallBackCard,
            CallBackToast,
            P2CardActionTriggerResponse,
        )

        toast = CallBackToast()
        toast.type = toast_type
        toast.content = toast_content
        resp = P2CardActionTriggerResponse()
        resp.toast = toast
        if card_dict is not None:
            card = CallBackCard()
            card.type = "raw"
            card.data = card_dict
            resp.card = card
        return resp
    except Exception:
        out: dict[str, Any] = {"toast": {"type": toast_type, "content": toast_content}}
        if card_dict is not None:
            out["card"] = {"type": "raw", "data": card_dict}
        return out


def _strip_feishu_font_tags(text: str) -> str:
    return re.sub(r"</?font[^>]*>", "", str(text or "")).strip()


def _extract_text_obj(obj: Any) -> str:
    if isinstance(obj, str):
        return _strip_feishu_font_tags(obj)
    if isinstance(obj, dict):
        raw = obj.get("content")
        if raw is None:
            raw = obj.get("text")
        if raw is None:
            raw = obj.get("user_name")
        return _strip_feishu_font_tags(raw or "")
    return ""


def _walk_card_elements(elements: Any, out_lines: list[str]) -> None:
    if not isinstance(elements, list):
        return
    for item in elements:
        if isinstance(item, list):
            segs: list[str] = []
            for sub in item:
                if not isinstance(sub, dict):
                    continue
                sub_tag = str(sub.get("tag") or "").lower()
                sub_txt = _extract_text_obj(sub)
                if not sub_txt:
                    continue
                segs.append(f"[按钮: {sub_txt}]" if sub_tag == "button" else sub_txt)
            joined = " ".join(segs).strip()
            if joined:
                out_lines.append(joined)
            continue
        if not isinstance(item, dict):
            continue
        tag = str(item.get("tag") or "").lower()
        if tag in ("markdown", "lark_md", "plain_text", "text"):
            txt = _extract_text_obj(item)
            if txt:
                out_lines.append(txt)
        elif tag == "div":
            txt = _extract_text_obj(item.get("text"))
            if txt:
                out_lines.append(txt)
            for field in item.get("fields") or []:
                if isinstance(field, dict):
                    ft = _extract_text_obj(field.get("text"))
                    if ft:
                        out_lines.append(ft)
        elif tag == "button":
            btn_txt = _extract_text_obj(item.get("text")) or _extract_text_obj(item)
            if btn_txt:
                out_lines.append(f"[按钮: {btn_txt}]")
        elif tag == "column_set":
            for col in item.get("columns") or []:
                if isinstance(col, dict):
                    _walk_card_elements(col.get("elements") or [], out_lines)
        elif tag == "action":
            _walk_card_elements(item.get("actions") or [], out_lines)
        elif tag in ("column", "note", "form", "container", "collapsible_panel"):
            _walk_card_elements(item.get("elements") or [], out_lines)
        elif isinstance(item.get("elements"), list):
            _walk_card_elements(item.get("elements"), out_lines)
        else:
            txt = _extract_text_obj(item)
            if txt:
                out_lines.append(txt)


def _extract_interactive_card_text(raw_content: str) -> str:
    try:
        body = json.loads(raw_content or "")
    except (json.JSONDecodeError, TypeError):
        return "[interactive]"
    if not isinstance(body, dict) or not body:
        return "[interactive]"
    lines: list[str] = []
    header = body.get("header")
    if isinstance(header, dict):
        h_title = _extract_text_obj(header.get("title"))
        h_sub = _extract_text_obj(header.get("subtitle"))
        if h_title:
            lines.append(h_title)
        if h_sub:
            lines.append(h_sub)
    elif body.get("title"):
        top_title = _extract_text_obj(body.get("title"))
        if top_title:
            lines.append(top_title)
    card_body = body.get("body")
    if isinstance(card_body, dict) and isinstance(card_body.get("elements"), list):
        _walk_card_elements(card_body.get("elements"), lines)
    if isinstance(body.get("elements"), list):
        _walk_card_elements(body.get("elements"), lines)
    result = "\n".join(ln for ln in lines if ln).strip()
    return result or "[interactive]"


def _safe_filename(raw: Any, fallback: str) -> str:
    name = str(raw or "").replace("\\", "/")
    name = os.path.basename(name).replace("\x00", "").strip()
    if name in ("", ".", ".."):
        return fallback
    return name[:180]


def _default_load_credentials(ch: ChannelConfig) -> tuple[str, str]:
    from frago.channel_outbound_guard import resolve_channel_secret_profile
    from frago.server.services.recipe_secrets_service import RecipeSecretsService

    all_config = RecipeSecretsService._load_secrets_file()
    eff_profile, _ = resolve_channel_secret_profile(
        ch.name, explicit_secret_profile=ch.secret_profile
    )
    storage_key = RecipeSecretsService._storage_key(ch.poll_recipe, eff_profile)
    resolved, _, _ = RecipeSecretsService._resolve_ref(all_config, storage_key)
    app_id = str(resolved.get("app_id") or "").strip()
    app_secret = str(resolved.get("app_secret") or "").strip()
    if not app_id or not app_secret:
        missing = [k for k, v in (("app_id", app_id), ("app_secret", app_secret)) if not v]
        raise ValueError(
            f"Feishu channel {ch.name!r} (key={storage_key}) missing secrets: {', '.join(missing)}"
        )
    return app_id, app_secret


def _recipe_data_dir(recipe_name: str) -> Path:
    try:
        from frago.recipes.app_state import DEFAULT_SLOT, recipe_data_dir

        return recipe_data_dir(DEFAULT_SLOT, recipe_name)
    except Exception:
        return Path.home() / ".frago" / "users" / "default" / "recipe-data" / recipe_name


def _default_load_console_policy() -> tuple[dict[str, Any], dict[str, Any]]:
    policy = dict(DEFAULT_P2P_POLICY)
    bindings: dict[str, Any] = {}
    try:
        cfg_path = _recipe_data_dir("feishu_console") / "config.json"
        if cfg_path.exists():
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                p2p = raw.get("p2p_policy")
                if isinstance(p2p, dict):
                    policy.update(
                        {
                            "enabled": bool(p2p.get("enabled", True)),
                            "require_keyword": bool(p2p.get("require_keyword", False)),
                            "whitelist_mode": str(p2p.get("whitelist_mode") or "open").strip() or "open",
                            "whitelist_open_ids": [
                                str(x).strip()
                                for x in (p2p.get("whitelist_open_ids") or [])
                                if str(x).strip()
                            ],
                        }
                    )
                cb = raw.get("chat_meta")
                if not isinstance(cb, dict):
                    cb = raw.get("chat_bindings") if isinstance(raw.get("chat_bindings"), dict) else {}
                if isinstance(cb, dict):
                    bindings = cb
    except Exception as exc:
        logger.debug("Failed to read feishu_console policy, using defaults: %s", exc)
    return policy, bindings


def _is_raw_feishu_id(value: str) -> bool:
    raw = str(value or "").strip()
    return not raw or raw.startswith(("ou_", "on_", "oc_", "om_", "cli_"))


def _fetch_bot_info_sync(app_id: str, app_secret: str) -> tuple[str, str]:
    sess = _make_direct_http_session()
    try:
        r1 = sess.post(
            FEISHU_TOKEN_URL,
            json={"app_id": app_id, "app_secret": app_secret},
            timeout=10,
        )
        r1.raise_for_status()
        token = str((r1.json() or {}).get("tenant_access_token") or "").strip()
        if not token:
            raise RuntimeError("Feishu did not return tenant_access_token")
        r2 = sess.get(
            FEISHU_BOT_INFO_URL,
            headers={"Authorization": f"Bearer {token}"},
            timeout=10,
        )
        r2.raise_for_status()
        info = r2.json() or {}
        bot = info.get("bot") or {}
        open_id = str(bot.get("open_id") or "").strip()
        app_name = str(bot.get("app_name") or "").strip()
        if not open_id:
            raise RuntimeError("Feishu bot/v3/info returned empty open_id")
        return open_id, app_name
    finally:
        sess.close()


def _fetch_bot_open_id_sync(app_id: str, app_secret: str) -> str:
    open_id, _ = _fetch_bot_info_sync(app_id, app_secret)
    return open_id


def _fetch_ws_endpoint_sync(app_id: str, app_secret: str) -> tuple[str, dict[str, Any]]:
    sess = _make_direct_http_session()
    try:
        resp = sess.post(
            FEISHU_WS_ENDPOINT_URL,
            headers={"locale": "zh", "User-Agent": "frago-feishu-pool/1.0"},
            json={"AppID": app_id, "AppSecret": app_secret},
            timeout=15,
        )
        if resp.status_code != http.HTTPStatus.OK:
            msg = "system busy"
            with contextlib.suppress(Exception):
                msg = (resp.json() or {}).get("msg") or msg
            raise RuntimeError(f"WS endpoint HTTP {resp.status_code}: {msg}")
        body = resp.json() or {}
        code = body.get("code")
        if code != 0:
            raise RuntimeError(f"WS endpoint error code={code} msg={body.get('msg')}")
        data = body.get("data") or {}
        url = str(data.get("URL") or "").strip()
        if not url:
            raise RuntimeError("WS endpoint returned empty URL")
        client_cfg = data.get("ClientConfig") or {}
        return url, client_cfg if isinstance(client_cfg, dict) else {}
    finally:
        sess.close()


def _new_ping_frame_bytes(service_id: int) -> bytes:
    from lark_oapi.ws.pb.pbbp2_pb2 import Frame

    frame = Frame()
    hdr = frame.headers.add()
    hdr.key = HEADER_TYPE
    hdr.value = MSG_TYPE_PING
    frame.service = service_id
    frame.method = FRAME_CONTROL
    frame.SeqID = 0
    frame.LogID = 0
    return frame.SerializeToString()


def _frame_header(frame: Any, key: str, default: str = "") -> str:
    for hdr in frame.headers:
        if hdr.key == key:
            return hdr.value
    return default


class FeishuChannelConnection:
    """One isolated async WebSocket connection for a single Feishu channel."""

    def __init__(
        self,
        channel: ChannelConfig,
        *,
        on_message: Callable[[ChannelConfig, dict[str, Any]], Awaitable[bool]],
        on_card_action: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
        credentials_loader: Callable[[ChannelConfig], tuple[str, str]] | None = None,
        bot_open_id_fetcher: Callable[[str, str], Awaitable[str]] | None = None,
        endpoint_fetcher: Callable[[str, str], Awaitable[tuple[str, dict[str, Any]]]] | None = None,
        policy_loader: Callable[[], tuple[dict[str, Any], dict[str, Any]]] | None = None,
        ws_connector: Callable[..., Any] | None = None,
        api_client_factory: Callable[[str, str], Any] | None = None,
        initial_backoff: float = 2.0,
        max_backoff: float = 60.0,
        startup_delay: float = 0.0,
        enable_directory_write: bool = True,
        enable_reaction: bool = True,
    ) -> None:
        self.channel = channel
        self._on_message = on_message
        self._on_card_action = on_card_action
        self._credentials_loader = credentials_loader or _default_load_credentials
        self._bot_open_id_fetcher = bot_open_id_fetcher
        self._endpoint_fetcher = endpoint_fetcher
        self._policy_loader = policy_loader or _default_load_console_policy
        self._ws_connector = ws_connector
        self._api_client_factory = api_client_factory
        self._initial_backoff = max(0.05, float(initial_backoff))
        self._max_backoff = max(self._initial_backoff, float(max_backoff))
        self._startup_delay = max(0.0, float(startup_delay))
        self._enable_directory_write = enable_directory_write
        self._enable_reaction = enable_reaction

        self._stop_event = asyncio.Event()
        self._write_lock = asyncio.Lock()
        self._ws: Any = None
        self._conn_id: str = ""
        self._service_id: int = 0
        self._ping_interval: float = 120.0

        self._app_id: str = ""
        self._bot_open_id: str = ""
        self._bot_name: str = ""
        self._api: Any = None
        self._p2p_policy: dict[str, Any] = dict(DEFAULT_P2P_POLICY)
        self._chat_bindings: dict[str, Any] = {}
        self._policy_loaded_at: float = 0.0
        self._chat_name_cache: dict[str, tuple[float, str]] = {}
        self._chat_name_cache_ttl: float = 300.0
        # Speaker name & group roster caches (governed by ChannelDeliveryFormatPolicy.group_context_policy)
        self._user_name_cache: dict[str, tuple[float, str]] = {}
        self._chat_members_cache: dict[str, tuple[float, list[dict[str, str]], int]] = {}
        self._chat_members_refresh_at: dict[str, float] = {}
        self._chat_bots_cache: dict[str, dict[str, dict[str, str]]] = {}

        # Multi-part frame reassembly: msg_id -> (created_monotonic, list[bytes])
        self._frame_chunks: dict[str, tuple[float, list[bytes]]] = {}
        self._bg_tasks: set[asyncio.Task[Any]] = set()

        self._dispatcher: SilentUnsubscribedEventDispatcher | None = None

        # Runtime observability
        self.status: str = "init"
        self.last_error: str = ""
        self.messages_received: int = 0
        self.cards_received: int = 0
        self.reconnect_count: int = 0
        self.connected_at: float | None = None

    def _track_task(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            with contextlib.suppress(asyncio.CancelledError):
                exc = t.exception()
                if exc is not None:
                    logger.warning(
                        "[feishu-pool:%s] background task failed: %s",
                        self.channel.name,
                        exc,
                    )

        task.add_done_callback(_done)

    def _ensure_dispatcher(self) -> SilentUnsubscribedEventDispatcher:
        if self._dispatcher is not None:
            return self._dispatcher
        import lark_oapi as lark

        builder = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(lambda _ev: None)
        )
        if hasattr(builder, "register_p2_card_action_trigger"):
            builder = builder.register_p2_card_action_trigger(lambda _ev: None)
        self._dispatcher = SilentUnsubscribedEventDispatcher(builder.build())
        return self._dispatcher

    def _build_api_client(self, app_id: str, app_secret: str) -> Any:
        if self._api_client_factory is not None:
            return self._api_client_factory(app_id, app_secret)
        _ensure_feishu_no_proxy_entries()
        import lark_oapi as lark

        return (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .domain(lark.FEISHU_DOMAIN)
            .log_level(lark.LogLevel.WARNING)
            .timeout(10)
            .build()
        )

    def _refresh_policy_if_stale(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._policy_loaded_at) < 30.0:
            return
        self._p2p_policy, self._chat_bindings = self._policy_loader()
        self._policy_loaded_at = now

    async def stop(self) -> None:
        self._stop_event.set()
        ws = self._ws
        self._ws = None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        if self._bg_tasks:
            tasks = list(self._bg_tasks)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._bg_tasks.clear()
        self.status = "stopped"

    async def run(self) -> None:
        """Main resilient connection loop for this single channel."""
        if self._startup_delay > 0:
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._startup_delay)
                self.status = "stopped"
                return
            except TimeoutError:
                pass

        backoff = self._initial_backoff
        first_attempt = True

        while not self._stop_event.is_set():
            try:
                if not first_attempt:
                    self.reconnect_count += 1
                first_attempt = False

                self.status = "connecting"
                app_id, app_secret = self._credentials_loader(self.channel)
                self._app_id = app_id
                self._refresh_policy_if_stale(force=True)
                self._ensure_dispatcher()

                if self._bot_open_id_fetcher is not None:
                    self._bot_open_id = await self._bot_open_id_fetcher(app_id, app_secret)
                else:
                    self._bot_open_id, self._bot_name = await asyncio.to_thread(
                        _fetch_bot_info_sync, app_id, app_secret
                    )

                self._api = self._build_api_client(app_id, app_secret)

                if self._endpoint_fetcher is not None:
                    conn_url, client_cfg = await self._endpoint_fetcher(app_id, app_secret)
                else:
                    conn_url, client_cfg = await asyncio.to_thread(
                        _fetch_ws_endpoint_sync, app_id, app_secret
                    )

                self._apply_client_config(client_cfg)
                await self._run_single_session(conn_url)
                backoff = self._initial_backoff
            except asyncio.CancelledError:
                self.status = "stopped"
                raise
            except Exception as exc:
                if self._stop_event.is_set():
                    break
                self.status = "reconnecting"
                self.last_error = str(exc)
                logger.warning(
                    "[feishu-pool:%s] connection error (retry in %.1fs): %s",
                    self.channel.name,
                    backoff,
                    exc,
                )
            finally:
                await self._close_ws()

            if self._stop_event.is_set():
                break
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                break
            except TimeoutError:
                backoff = min(self._max_backoff, backoff * 2.0)

        self.status = "stopped"

    def _apply_client_config(self, cfg: dict[str, Any]) -> None:
        if not isinstance(cfg, dict):
            return
        ping = cfg.get("PingInterval")
        if isinstance(ping, (int, float)) and ping > 0:
            self._ping_interval = float(ping)

    async def _close_ws(self) -> None:
        async with self._write_lock:
            ws = self._ws
            self._ws = None
            if ws is not None:
                with contextlib.suppress(Exception):
                    await ws.close()

    async def _write_bytes(self, data: bytes) -> None:
        async with self._write_lock:
            if self._ws is None:
                return
            await self._ws.send(data)

    async def _run_single_session(self, conn_url: str) -> None:
        parsed = urlparse(conn_url)
        query = parse_qs(parsed.query)
        self._conn_id = (query.get("device_id") or [""])[0]
        raw_sid = (query.get("service_id") or ["0"])[0]
        try:
            self._service_id = int(raw_sid)
        except ValueError:
            self._service_id = 0

        if self._ws_connector is not None:
            ws = await self._ws_connector(conn_url)
        else:
            import websockets

            ws = await websockets.connect(conn_url, **_ws_connect_kwargs())

        self._ws = ws
        self.status = "connected"
        self.last_error = ""
        self.connected_at = time.time()
        logger.info(
            "[feishu-pool:%s] connected (bot_open_id=%s, profile=%s)",
            self.channel.name,
            self._bot_open_id,
            self.channel.secret_profile or "default",
        )

        ping_task = asyncio.create_task(
            self._ping_loop(),
            name=f"feishu-ping-{self.channel.name}",
        )
        try:
            while not self._stop_event.is_set():
                raw_msg = await ws.recv()
                if isinstance(raw_msg, str):
                    raw_msg = raw_msg.encode("utf-8")
                task = asyncio.create_task(
                    self._handle_raw_frame(raw_msg),
                    name=f"feishu-frame-{self.channel.name}",
                )
                self._track_task(task)
        finally:
            ping_task.cancel()
            await asyncio.gather(ping_task, return_exceptions=True)

    async def _ping_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._ping_interval)
                return
            except TimeoutError:
                pass
            if self._ws is None:
                return
            try:
                await self._write_bytes(_new_ping_frame_bytes(self._service_id))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("[feishu-pool:%s] ping failed: %s", self.channel.name, exc)

    def _combine_chunks(self, msg_id: str, total: int, seq: int, payload: bytes) -> bytes | None:
        now = time.monotonic()
        # Prune stale incomplete chunks (> 10s)
        if len(self._frame_chunks) > 64:
            stale = [k for k, (ts, _) in self._frame_chunks.items() if (now - ts) > 10.0]
            for k in stale:
                self._frame_chunks.pop(k, None)

        entry = self._frame_chunks.get(msg_id)
        if entry is None:
            buf = [b""] * total
            if 0 <= seq < total:
                buf[seq] = payload
            self._frame_chunks[msg_id] = (now, buf)
            return None

        _, buf = entry
        if 0 <= seq < len(buf):
            buf[seq] = payload
        if all(buf):
            self._frame_chunks.pop(msg_id, None)
            return b"".join(buf)
        self._frame_chunks[msg_id] = (now, buf)
        return None

    async def _handle_raw_frame(self, raw_msg: bytes) -> None:
        from lark_oapi.ws.pb.pbbp2_pb2 import Frame

        try:
            frame = Frame()
            frame.ParseFromString(raw_msg)
            if frame.method == FRAME_CONTROL:
                await self._handle_control_frame(frame)
            elif frame.method == FRAME_DATA:
                await self._handle_data_frame(frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[feishu-pool:%s] frame parse/handle error: %s", self.channel.name, exc)

    async def _handle_control_frame(self, frame: Any) -> None:
        mtype = _frame_header(frame, HEADER_TYPE)
        if mtype == MSG_TYPE_PONG and frame.payload:
            with contextlib.suppress(Exception):
                cfg = json.loads(frame.payload.decode("utf-8"))
                self._apply_client_config(cfg)

    async def _handle_data_frame(self, frame: Any) -> None:
        from lark_oapi.core.json import JSON

        msg_id = _frame_header(frame, HEADER_MESSAGE_ID)
        sum_raw = _frame_header(frame, HEADER_SUM, "1")
        seq_raw = _frame_header(frame, HEADER_SEQ, "0")
        mtype = _frame_header(frame, HEADER_TYPE)

        payload = frame.payload
        total = int(sum_raw or "1")
        seq = int(seq_raw or "0")
        if total > 1:
            combined = self._combine_chunks(msg_id, total, seq, payload)
            if combined is None:
                return
            payload = combined

        if mtype != MSG_TYPE_EVENT:
            return

        dispatcher = self._ensure_dispatcher()
        start_ms = int(round(time.time() * 1000))
        resp_dict: dict[str, Any] = {"code": int(http.HTTPStatus.OK)}

        try:
            event_key, event_type, registered = dispatcher.inspect_payload(payload)
            if not registered:
                # Phase 2 Item 3: silently ignore unsubscribed events (HTTP 200 ACK, 0 logs)
                dispatcher.record_ignored(event_type, event_key)
            elif event_key == "p2.card.action.trigger":
                proc = dispatcher.get_callback_processor(event_key)
                pl_str = payload.decode("utf-8")
                event_obj = JSON.unmarshal(pl_str, proc.type())
                result = await self._handle_card_action_event(event_obj)
                if result is not None:
                    marshaled = JSON.marshal(result).encode("utf-8")
                    resp_dict["data"] = base64.b64encode(marshaled).decode("ascii")
            elif event_key == "p2.im.message.receive_v1":
                proc = dispatcher.get_event_processor(event_key)
                pl_str = payload.decode("utf-8")
                event_obj = JSON.unmarshal(pl_str, proc.type())
                # ACK Feishu immediately so message downloads/ingest never trigger WS retry
                end_ms = int(round(time.time() * 1000))
                rt_hdr = frame.headers.add()
                rt_hdr.key = HEADER_BIZ_RT
                rt_hdr.value = str(end_ms - start_ms)
                frame.payload = json.dumps(resp_dict).encode("utf-8")
                await self._write_bytes(frame.SerializeToString())
                await self._handle_message_event(event_obj)
                return
            else:
                result = await asyncio.to_thread(dispatcher._do_without_validation, payload)
                if result is not None:
                    marshaled = JSON.marshal(result).encode("utf-8")
                    resp_dict["data"] = base64.b64encode(marshaled).decode("ascii")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "[feishu-pool:%s] failed handling subscribed event msg_id=%s: %s",
                self.channel.name,
                msg_id,
                exc,
            )
            resp_dict = {"code": int(http.HTTPStatus.INTERNAL_SERVER_ERROR)}

        end_ms = int(round(time.time() * 1000))
        rt_hdr = frame.headers.add()
        rt_hdr.key = HEADER_BIZ_RT
        rt_hdr.value = str(end_ms - start_ms)
        frame.payload = json.dumps(resp_dict).encode("utf-8")
        await self._write_bytes(frame.SerializeToString())

    # ── Card action handling (in-process, sub-10ms) ────────────────────────

    async def _handle_card_action_event(self, event: Any) -> Any:
        from frago.channel_outbound_guard import resolve_channel_secret_profile

        self.cards_received += 1
        eff_profile, _ = resolve_channel_secret_profile(
            self.channel.name, explicit_secret_profile=self.channel.secret_profile
        )
        payload = _build_card_action_event(
            event,
            channel_name=self.channel.name,
            secret_profile=eff_profile or "",
        )
        try:
            if self._on_card_action is not None:
                raw_result = await self._on_card_action(payload)
            else:
                from frago.server.services.channel_card_coordinator import handle_card_action

                raw_result = await handle_card_action(payload)
        except Exception as exc:
            logger.warning("[feishu-pool:%s] card_action failed: %s", self.channel.name, exc)
            return _build_card_trigger_response(
                "warning",
                "卡片回调处理失败，请稍后重试或直接回复文字",
            )

        _status_code, body = _unwrap_card_action_result(raw_result)
        if not isinstance(body, dict):
            return _build_card_trigger_response("warning", "卡片回调响应异常，请直接回复文字")

        toast = body.get("toast") if isinstance(body.get("toast"), dict) else None
        toast_type = (toast.get("type") if toast else None) or (
            "success" if body.get("ok") else "warning"
        )
        toast_content = (toast.get("content") if toast else None) or (
            "已提交决策" if body.get("ok") else "该决策卡暂不可用"
        )
        status = str(body.get("status") or "").strip().lower()
        card_override = body.get("card_override")
        updated_card = body.get("updated_card")
        if status == "pending":
            if isinstance(card_override, dict) and card_override:
                return _build_card_trigger_response(toast_type, toast_content, card_override)
            if isinstance(updated_card, dict) and updated_card:
                return _build_card_trigger_response(toast_type, toast_content, updated_card)
            return _build_card_trigger_response(toast_type, toast_content)

        backend_frozen = body.get("frozen_card")
        if isinstance(card_override, dict) and card_override:
            return _build_card_trigger_response(toast_type, toast_content, card_override)
        if isinstance(backend_frozen, dict) and backend_frozen:
            return _build_card_trigger_response(toast_type, toast_content, backend_frozen)

        if (
            status in ("answered", "auto_selected", "superseded", "rejected", "expired")
            or body.get("ok")
        ):
            frozen = _build_frozen_card(
                body.get("resolved_summary"),
                status=status or "answered",
            )
            return _build_card_trigger_response(toast_type, toast_content, frozen)
        return _build_card_trigger_response(toast_type, toast_content)

    # ── Inbound message filtering & P0 delivery ────────────────────────────

    def _group_allowed(self, chat_id: str) -> bool:
        binding = self._chat_bindings.get(chat_id) if chat_id else None
        return not (isinstance(binding, dict) and binding.get("whitelisted") is False)

    def _p2p_allowed(self, _chat_id: str, sender_id: str) -> bool:
        if not self._p2p_policy.get("enabled", True):
            return False
        if self._p2p_policy.get("whitelist_mode", "open") == "whitelist_only":
            allowed = set(self._p2p_policy.get("whitelist_open_ids") or [])
            return bool(sender_id and sender_id in allowed)
        return True

    def _needs_keyword(self, chat_type: str, chat_id: str, sender_id: str) -> bool:
        if chat_type != "p2p":
            return True
        for key in (sender_id, chat_id):
            if key and isinstance(self._chat_bindings.get(key), dict):
                b = self._chat_bindings[key]
                if "require_keyword" in b:
                    return bool(b["require_keyword"])
        return bool(self._p2p_policy.get("require_keyword", False))

    @staticmethod
    def _mentions_of(msg: Any) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for m in getattr(msg, "mentions", None) or []:
            mid = getattr(m, "id", None)
            out.append(
                {
                    "key": getattr(m, "key", None),
                    "id": {
                        "open_id": getattr(mid, "open_id", None),
                        "union_id": getattr(mid, "union_id", None),
                        "user_id": getattr(mid, "user_id", None),
                    }
                    if mid is not None
                    else {},
                    "name": getattr(m, "name", None),
                }
            )
        return out

    def _bot_mentioned(self, mentions: list[dict[str, Any]]) -> bool:
        if not (mentions and self._bot_open_id):
            return False
        for m in mentions:
            if not isinstance(m, dict):
                continue
            mid = m.get("id", {})
            if isinstance(mid, dict):
                if _safe_str(mid.get("open_id")) == self._bot_open_id:
                    return True
            elif _safe_str(mid) == self._bot_open_id:
                return True
        return False

    @staticmethod
    def _is_valid_explicit_mention(mention: object) -> bool:
        if not isinstance(mention, dict):
            return False
        if _safe_str(mention.get("key")) == "@_all":
            return True
        mid = mention.get("id")
        if isinstance(mid, dict):
            return any(_safe_str(mid.get(f)) for f in ("open_id", "user_id", "union_id"))
        return bool(_safe_str(mid))

    def _has_other_explicit_mention(self, mentions: list[dict[str, Any]]) -> bool:
        for m in mentions or []:
            if not self._is_valid_explicit_mention(m):
                continue
            mid = m.get("id")
            open_id = _safe_str(mid.get("open_id")) if isinstance(mid, dict) else _safe_str(mid)
            if self._bot_open_id and open_id == self._bot_open_id:
                continue
            return True
        return False

    def _strip_mentions(self, text: str, mentions: list[dict[str, Any]]) -> str:
        for m in mentions or []:
            key = m.get("key")
            if not key:
                continue
            mid = m.get("id", {})
            open_id = mid.get("open_id") if isinstance(mid, dict) else mid
            if self._bot_open_id and open_id == self._bot_open_id:
                text = text.replace(key, "")
            else:
                name = m.get("name") or ""
                if name:
                    text = text.replace(key, f"@{name}")
        return re.sub(r"@frago\s*", "", text, flags=re.IGNORECASE).strip()

    @staticmethod
    def _extract_text_only(msg_type: str, content_str: str) -> str:
        try:
            content = json.loads(content_str)
        except (json.JSONDecodeError, TypeError):
            return str(content_str or "")
        if not isinstance(content, dict):
            return ""
        if msg_type == "text":
            return content.get("text", "") or ""
        if msg_type == "post":
            title = content.get("title", "")
            parts = [title] if title else []
            for lang_content in content.values():
                if not isinstance(lang_content, list):
                    continue
                for para in lang_content:
                    if not isinstance(para, list):
                        continue
                    for elem in para:
                        if isinstance(elem, dict) and elem.get("tag") == "text":
                            parts.append(elem.get("text", "") or "")
            return "\n".join(parts)
        if msg_type == "interactive":
            extracted = _extract_interactive_card_text(content_str)
            return extracted if extracted != "[interactive]" else ""
        return ""

    def _profile_slug(self) -> str:
        from frago.channel_outbound_guard import resolve_channel_secret_profile

        eff_profile, _ = resolve_channel_secret_profile(
            self.channel.name, explicit_secret_profile=self.channel.secret_profile
        )
        raw = eff_profile or ""
        return re.sub(r"[^a-zA-Z0-9_-]+", "_", raw) if raw else ""

    def _directory_filename(self) -> str:
        slug = self._profile_slug()
        return f"directory.{slug}.json" if slug else "directory.json"

    def _record_directory_sync(
        self,
        chat_id: str,
        chat_name: str,
        sender_id: str,
        last_seen: Any,
        chat_type: str,
        open_id: str,
    ) -> None:
        if not self._enable_directory_write:
            return
        try:
            data_dir = _recipe_data_dir("feishu_stream_messages")
            data_dir.mkdir(parents=True, exist_ok=True)
            path = data_dir / self._directory_filename()
            with _DIRECTORY_THREAD_LOCK, locked_file(path, timeout_s=5.0, exclusive=True):
                book: dict[str, Any] = {"chats": [], "senders": []}
                if path.exists():
                    loaded = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        book = loaded

                chats: dict[str, dict[str, Any]] = {}
                for c in book.get("chats") or []:
                    if isinstance(c, dict) and c.get("chat_id"):
                        chats[c["chat_id"]] = dict(c)
                if chat_id:
                    prev = chats.get(chat_id, {})
                    entry: dict[str, Any] = {
                        "chat_id": chat_id,
                        "name": chat_name or prev.get("name") or chat_id,
                        "chat_type": chat_type or prev.get("chat_type") or "group",
                    }
                    oid = open_id or prev.get("open_id") or ""
                    if oid:
                        entry["open_id"] = oid
                    chats[chat_id] = entry

                senders: dict[str, dict[str, Any]] = {}
                for s in book.get("senders") or []:
                    if isinstance(s, dict) and s.get("sender_id"):
                        senders[s["sender_id"]] = dict(s)
                if sender_id:
                    cur = senders.get(sender_id)
                    if cur:
                        ids = set(cur.get("chat_ids") or [])
                        if chat_id:
                            ids.add(chat_id)
                        cur["chat_ids"] = sorted(ids)
                        cur["last_seen"] = last_seen
                    else:
                        senders[sender_id] = {
                            "sender_id": sender_id,
                            "chat_ids": [chat_id] if chat_id else [],
                            "last_seen": last_seen,
                        }

                payload = {
                    "app_id": self._app_id or str(book.get("app_id") or ""),
                    "chats": sorted(chats.values(), key=lambda c: c.get("name") or c["chat_id"]),
                    "senders": [senders[k] for k in sorted(senders)],
                }
                atomic_write_text(
                    path,
                    json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
        except Exception as exc:
            logger.debug("[feishu-pool:%s] directory record skipped: %s", self.channel.name, exc)

    def _chat_name_sync(self, chat_id: str) -> str:
        if not chat_id:
            return ""
        now = time.monotonic()
        hit = self._chat_name_cache.get(chat_id)
        if hit is not None and (now - hit[0]) < self._chat_name_cache_ttl:
            return hit[1]
        if self._api is None:
            return chat_id
        try:
            from lark_oapi.api.im.v1 import GetChatRequest

            req = GetChatRequest.builder().chat_id(chat_id).build()
            resp = self._api.im.v1.chat.get(req)
            if resp.success() and resp.data:
                name = resp.data.name or chat_id
                if len(self._chat_name_cache) >= 512:
                    self._chat_name_cache.clear()
                self._chat_name_cache[chat_id] = (now, name)
                return name
        except Exception:
            pass
        return chat_id

    def _group_context_policy(self) -> Any:
        from frago.server.services.channel_policy import get_channel_policy

        return get_channel_policy(self.channel.name).format_policy

    def _cache_user_name(self, open_id: str, name: str, *, now: float | None = None) -> None:
        oid = _safe_str(open_id)
        clean = _safe_str(name)
        if not oid or _is_raw_feishu_id(clean):
            return
        ts = time.monotonic() if now is None else now
        if len(self._user_name_cache) >= 2048:
            self._user_name_cache.clear()
        self._user_name_cache[oid] = (ts, clean)

    def _fetch_chat_members_sync(
        self,
        chat_id: str,
        *,
        force_refresh: bool = False,
    ) -> tuple[list[dict[str, str]], int]:
        """Paginated fetch of Feishu group members with TTL cache and graceful degradation."""
        clean_chat = _safe_str(chat_id)
        if not clean_chat:
            return [], 0
        pol = self._group_context_policy()
        hit_ttl = float(getattr(pol, "group_roster_cache_ttl_seconds", 600.0))
        miss_ttl = float(getattr(pol, "group_roster_miss_ttl_seconds", 300.0))
        max_pages = max(1, int(getattr(pol, "group_roster_max_pages", 5)))

        now = time.monotonic()
        if not force_refresh:
            cached = self._chat_members_cache.get(clean_chat)
            if cached is not None:
                ts, items, total = cached
                ttl = hit_ttl if items else miss_ttl
                if (now - ts) < ttl:
                    return list(items), int(total)

        if self._api is None:
            return [], 0

        self._chat_members_refresh_at[clean_chat] = now
        members: list[dict[str, str]] = []
        seen: set[str] = set()
        reported_total = 0
        page_token = ""
        api_ok = False
        try:
            from lark_oapi.api.im.v1 import GetChatMembersRequest

            for _ in range(max_pages):
                builder = (
                    GetChatMembersRequest.builder()
                    .chat_id(clean_chat)
                    .member_id_type("open_id")
                    .page_size(100)
                )
                if page_token:
                    builder = builder.page_token(page_token)
                resp = self._api.im.v1.chat_members.get(builder.build())
                if not resp.success() or not resp.data:
                    break
                api_ok = True
                raw_total = getattr(resp.data, "member_total", None)
                if isinstance(raw_total, int) and raw_total > reported_total:
                    reported_total = raw_total
                for member in getattr(resp.data, "items", None) or []:
                    mid = _safe_str(getattr(member, "member_id", ""))
                    if not mid or mid in seen:
                        continue
                    seen.add(mid)
                    mname = _safe_str(getattr(member, "name", ""))
                    if _is_raw_feishu_id(mname):
                        mname = ""
                    if mname:
                        self._cache_user_name(mid, mname, now=now)
                    members.append({"open_id": mid, "name": mname, "role": "member"})
                has_more = bool(getattr(resp.data, "has_more", False))
                next_token = _safe_str(getattr(resp.data, "page_token", ""))
                if not has_more or not next_token:
                    break
                page_token = next_token
        except Exception as exc:
            logger.debug("[feishu-pool:%s] chat_members fetch failed: %s", self.channel.name, exc)

        total = max(reported_total, len(members))
        if len(self._chat_members_cache) >= 512:
            self._chat_members_cache.clear()
        self._chat_members_cache[clean_chat] = (now, list(members), total if api_ok else 0)
        return members, (total if api_ok else 0)

    def _resolve_user_name_sync(self, open_id: str, *, chat_id: str = "") -> str:
        """Resolve Feishu user real name: cache -> chat_members -> contact.v3 -> debounced refresh."""
        oid = _safe_str(open_id)
        if not oid:
            return ""
        pol = self._group_context_policy()
        hit_ttl = float(getattr(pol, "group_roster_cache_ttl_seconds", 600.0))
        miss_ttl = float(getattr(pol, "group_roster_miss_ttl_seconds", 300.0))

        now = time.monotonic()
        hit = self._user_name_cache.get(oid)
        if hit is not None:
            ts, cached_name = hit
            if (now - ts) < (hit_ttl if cached_name else miss_ttl):
                return cached_name

        if self._api is None:
            return ""

        clean_chat = _safe_str(chat_id)
        if clean_chat:
            self._fetch_chat_members_sync(clean_chat, force_refresh=False)
            found = self._user_name_cache.get(oid)
            if found is not None and found[1]:
                return found[1]

        # Fallback 1: single-user contact lookup (works when contact:user.base:readonly is granted)
        try:
            from lark_oapi.api.contact.v3 import GetUserRequest

            req = (
                GetUserRequest.builder()
                .user_id(oid)
                .user_id_type("open_id")
                .build()
            )
            resp = self._api.contact.v3.user.get(req)
            user_obj = getattr(resp.data, "user", None) if resp.success() and resp.data else None
            uname = _safe_str(getattr(user_obj, "name", "") if user_obj else "")
            if uname and not _is_raw_feishu_id(uname):
                self._cache_user_name(oid, uname, now=now)
                return uname
        except Exception:
            pass

        # Fallback 2: debounced forced refresh of chat_members for newly joined members inside 600s TTL
        if clean_chat and (now - self._chat_members_refresh_at.get(clean_chat, 0.0)) >= 15.0:
            self._fetch_chat_members_sync(clean_chat, force_refresh=True)
            found = self._user_name_cache.get(oid)
            if found is not None and found[1]:
                return found[1]

        if len(self._user_name_cache) >= 2048:
            self._user_name_cache.clear()
        self._user_name_cache[oid] = (now, "")
        return ""

    def _collect_group_roster_sync(
        self,
        chat_id: str,
        *,
        sender_id: str,
        sender_name: str,
        mentions: list[dict[str, Any]],
    ) -> tuple[list[dict[str, str]], int]:
        """Collect merged group roster (human members + observed bots), prioritized and capped."""
        clean_chat = _safe_str(chat_id)
        if not clean_chat:
            return [], 0

        pol = self._group_context_policy()
        max_entries = max(1, int(getattr(pol, "group_roster_max_entries", 50)))

        human_members, human_total = self._fetch_chat_members_sync(clean_chat, force_refresh=False)
        human_ids = {m["open_id"] for m in human_members if m.get("open_id")}

        # Track observed bots for this chat from self bot info + message mentions
        bots_map = self._chat_bots_cache.setdefault(clean_chat, {})
        if len(self._chat_bots_cache) >= 512 and clean_chat not in self._chat_bots_cache:
            self._chat_bots_cache.clear()
            bots_map = self._chat_bots_cache.setdefault(clean_chat, {})
        if self._bot_open_id and self._bot_open_id not in human_ids:
            bot_label = self._bot_name if not _is_raw_feishu_id(self._bot_name) else ""
            existing_self = bots_map.get(self._bot_open_id)
            if existing_self is None:
                bots_map[self._bot_open_id] = {
                    "open_id": self._bot_open_id,
                    "name": bot_label,
                    "role": "bot",
                }
            elif bot_label and not existing_self.get("name"):
                existing_self["name"] = bot_label

        for m in mentions or []:
            if not isinstance(m, dict):
                continue
            mid_obj = m.get("id")
            oid = (
                _safe_str(mid_obj.get("open_id"))
                if isinstance(mid_obj, dict)
                else _safe_str(mid_obj)
            )
            mname = _safe_str(m.get("name"))
            if _is_raw_feishu_id(mname):
                mname = ""
            if not oid or oid == "all":
                continue
            if oid in human_ids:
                if mname:
                    self._cache_user_name(oid, mname)
                continue
            # Mentioned member not in human chat_members -> bot (or newly joined user; bot if known)
            if oid == self._bot_open_id or oid not in human_ids:
                prev = bots_map.get(oid)
                if prev is None:
                    bots_map[oid] = {"open_id": oid, "name": mname, "role": "bot"}
                elif mname and not prev.get("name"):
                    prev["name"] = mname

        # Merge and prioritize: current sender -> observed bots -> other human members
        ordered: list[dict[str, str]] = []
        seen: set[str] = set()

        if sender_id:
            clean_sender_name = sender_name if not _is_raw_feishu_id(sender_name) else ""
            if not clean_sender_name:
                cached = self._user_name_cache.get(sender_id)
                if cached and cached[1]:
                    clean_sender_name = cached[1]
            ordered.append(
                {
                    "open_id": sender_id,
                    "name": clean_sender_name,
                    "role": "member",
                }
            )
            seen.add(sender_id)

        for oid, binfo in bots_map.items():
            if oid in seen:
                continue
            seen.add(oid)
            ordered.append(dict(binfo))

        for hm in human_members:
            oid = hm.get("open_id", "")
            if not oid or oid in seen:
                continue
            seen.add(oid)
            ordered.append(dict(hm))

        total = max(human_total + len(bots_map), len(ordered))
        return ordered[:max_entries], total

    def _download_image_sync(self, image_key: str, message_id: str) -> str | None:
        if self._api is None:
            return None
        try:
            from lark_oapi.api.im.v1 import GetImageRequest, GetMessageResourceRequest

            out_dir = _recipe_data_dir("feishu_stream_messages") / "attachments" / "images"
            out_dir.mkdir(parents=True, exist_ok=True)
            cached = out_dir / f"{_safe_filename(image_key, 'image')}.png"
            if cached.exists():
                return str(cached)
            if message_id:
                req = (
                    GetMessageResourceRequest.builder()
                    .message_id(message_id)
                    .file_key(image_key)
                    .type("image")
                    .build()
                )
                resp = self._api.im.v1.message_resource.get(req)
                if resp.success() and resp.file:
                    cached.write_bytes(resp.file.read())
                    return str(cached)
            req = GetImageRequest.builder().image_key(image_key).build()
            resp = self._api.im.v1.image.get(req)
            if resp.success() and resp.file:
                cached.write_bytes(resp.file.read())
                return str(cached)
        except Exception as exc:
            logger.debug("[feishu-pool:%s] image download failed: %s", self.channel.name, exc)
        return None

    def _download_file_sync(self, file_key: str, file_name: str, message_id: str) -> str | None:
        if self._api is None:
            return None
        try:
            from lark_oapi.api.im.v1 import GetMessageResourceRequest

            out_dir = _recipe_data_dir("feishu_stream_messages") / "attachments" / "files"
            out_dir.mkdir(parents=True, exist_ok=True)
            safe = _safe_filename(file_name, "unknown")
            cached = out_dir / f"{_safe_filename(file_key, 'file')}_{safe}"
            if cached.exists():
                return str(cached)
            req = (
                GetMessageResourceRequest.builder()
                .message_id(message_id)
                .file_key(file_key)
                .type("file")
                .build()
            )
            resp = self._api.im.v1.message_resource.get(req)
            if resp.success() and resp.file:
                cached.write_bytes(resp.file.read())
                return str(cached)
        except Exception as exc:
            logger.debug("[feishu-pool:%s] file download failed: %s", self.channel.name, exc)
        return None

    def _extract_full_sync(self, msg_type: str, content_str: str, message_id: str) -> tuple[str, str, list[str]]:
        try:
            content = json.loads(content_str)
        except (json.JSONDecodeError, TypeError):
            return str(content_str or ""), "", []
        if not isinstance(content, dict):
            return "", PLACEHOLDER_MAP.get(msg_type, f"[{msg_type}]"), []

        paths: list[str] = []
        if msg_type == "text":
            return content.get("text", "") or "", "", paths
        if msg_type == "post":
            title = content.get("title", "")
            text_parts = [title] if title else []
            ph_parts: list[str] = []
            for lang_content in content.values():
                if not isinstance(lang_content, list):
                    continue
                for para in lang_content:
                    if not isinstance(para, list):
                        continue
                    for elem in para:
                        if not isinstance(elem, dict):
                            continue
                        if elem.get("tag") == "text":
                            text_parts.append(elem.get("text", "") or "")
                        elif elem.get("tag") == "img" and elem.get("image_key"):
                            p = self._download_image_sync(elem["image_key"], message_id)
                            if p:
                                paths.append(p)
                                ph_parts.append(f"[图片: {p}]")
            return "\n".join(text_parts), "\n".join(ph_parts), paths
        if msg_type == "image":
            image_key = content.get("image_key", "")
            if image_key:
                p = self._download_image_sync(image_key, message_id)
                if p:
                    paths.append(p)
                    return "", f"[图片: {p}]", paths
            return "", "[图片]", paths
        if msg_type == "file":
            file_name = content.get("file_name", "unknown")
            file_key = content.get("file_key", "")
            if file_key and message_id:
                p = self._download_file_sync(file_key, file_name, message_id)
                if p:
                    paths.append(p)
                    return "", f"[文件: {p}]", paths
            return "", f"[文件: {_safe_filename(file_name, 'unknown')}]", paths
        if msg_type == "interactive":
            extracted = _extract_interactive_card_text(content_str)
            return (extracted, "", paths) if extracted != "[interactive]" else ("", "[interactive]", paths)
        return "", PLACEHOLDER_MAP.get(msg_type, f"[{msg_type}]"), paths

    def _quoted_text_sync(self, parent_id: str) -> str | None:
        if not parent_id or self._api is None:
            return None
        try:
            from lark_oapi.api.im.v1 import GetMessageRequest

            req = GetMessageRequest.builder().message_id(parent_id).build()
            resp = self._api.im.v1.message.get(req)
            if not resp.success() or not resp.data or not resp.data.items:
                return None
            msg = resp.data.items[0]
            body, ph, _ = self._extract_full_sync(
                msg.msg_type,
                msg.body.content if msg.body else "{}",
                parent_id,
            )
            combined = "\n".join(p for p in (body, ph) if p).strip()
            return combined or None
        except Exception:
            return None

    def _react_sync(self, message_id: str, emoji_type: str = "OK") -> None:
        if not self._enable_reaction or self._api is None:
            return
        try:
            from lark_oapi.api.im.v1 import (
                CreateMessageReactionRequest,
                CreateMessageReactionRequestBody,
                Emoji,
            )

            body = (
                CreateMessageReactionRequestBody.builder()
                .reaction_type(Emoji.builder().emoji_type(emoji_type).build())
                .build()
            )
            req = (
                CreateMessageReactionRequest.builder()
                .message_id(message_id)
                .request_body(body)
                .build()
            )
            self._api.im.v1.message_reaction.create(req)
        except Exception:
            pass

    async def _handle_message_event(self, event: Any) -> None:
        self._refresh_policy_if_stale()
        ev = getattr(event, "event", None)
        if ev is None:
            return
        msg = getattr(ev, "message", None)
        sender = getattr(ev, "sender", None)
        if msg is None:
            return

        msg_id = _safe_str(getattr(msg, "message_id", ""))
        chat_id = _safe_str(getattr(msg, "chat_id", ""))
        chat_type = _safe_str(getattr(msg, "chat_type", "")) or "group"
        create_time = getattr(msg, "create_time", "")
        msg_type = _safe_str(getattr(msg, "message_type", ""))

        sender_id = ""
        if sender and getattr(sender, "sender_id", None):
            sender_id = _safe_str(getattr(sender.sender_id, "open_id", ""))
        sender_type = _safe_str(getattr(sender, "sender_type", "")) if sender else ""

        # J1: ignore app/bot self messages
        if sender_type == "app":
            return

        # J2: console policy gate
        if chat_type == "p2p":
            if not self._p2p_allowed(chat_id, sender_id):
                return
        elif not self._group_allowed(chat_id):
            return

        chat_name = await asyncio.to_thread(self._chat_name_sync, chat_id) if chat_id else ""
        if chat_type == "p2p" and (not chat_name or chat_name == chat_id):
            chat_name = f"私聊:{sender_id[-6:]}" if sender_id else chat_id

        if self._enable_directory_write:
            self._track_task(
                asyncio.create_task(
                    asyncio.to_thread(
                        self._record_directory_sync,
                        chat_id,
                        chat_name,
                        sender_id,
                        create_time,
                        chat_type,
                        sender_id if chat_type == "p2p" else "",
                    )
                )
            )

        mentions = self._mentions_of(msg)
        needs_keyword = self._needs_keyword(chat_type, chat_id, sender_id)
        bot_mentioned = self._bot_mentioned(mentions)

        # J3 (P2 exclusive mention block)
        if (
            needs_keyword
            and chat_type != "p2p"
            and not bot_mentioned
            and self._has_other_explicit_mention(mentions)
        ):
            return

        probe_text = self._extract_text_only(msg_type, getattr(msg, "content", None) or "{}")
        frago_keyword_hit = bool(probe_text and re.search(r"frago", probe_text, re.IGNORECASE))
        bare_frago_mention = bool(probe_text and re.search(r"@frago", probe_text, re.IGNORECASE))
        if needs_keyword and not (bot_mentioned or frago_keyword_hit):
            return

        # J5: skip system messages
        if msg_type == "system":
            return

        body_text, placeholder, attachments = await asyncio.to_thread(
            self._extract_full_sync,
            msg_type,
            getattr(msg, "content", None) or "{}",
            msg_id,
        )
        if "This message was recalled" in body_text or "This message was recalled" in placeholder:
            return

        clean_body = self._strip_mentions(body_text, mentions) if body_text else ""
        prompt = "\n".join(p for p in (clean_body, placeholder) if p).strip()

        parent_id = getattr(msg, "parent_id", None) or None
        quoted = await asyncio.to_thread(self._quoted_text_sync, parent_id) if parent_id else None

        bare_mention = False
        if not prompt:
            if bot_mentioned or bare_frago_mention:
                bare_mention = True
                prompt = "（用户仅 @ 了你，未附带新正文，请结合本群最近上下文理解前文讨论并回复）"
            elif quoted:
                prompt = f"<quoted_message>{quoted}</quoted_message>"
                quoted = None
            else:
                return

        if quoted:
            prompt = f"<quoted_message>{quoted}</quoted_message>\n{prompt}"

        event_id = _safe_str(getattr(getattr(event, "header", None), "event_id", None))
        root_id = _safe_str(getattr(msg, "root_id", None))
        thread_id = _safe_str(getattr(msg, "thread_id", None))

        reply_context: dict[str, Any] = {
            "chat_id": chat_id,
            "chat_name": chat_name,
            "chat_type": chat_type,
            "message_id": msg_id,
            "parent_message_id": parent_id,
            "sender_id": sender_id,
            "sender_type": sender_type or "user",
            "create_time": _safe_str(create_time),
            "event_id": event_id,
            "msg_type": msg_type,
            "root_id": root_id,
            "thread_id": thread_id,
        }
        from frago.channel_outbound_guard import resolve_channel_secret_profile

        eff_profile, _ = resolve_channel_secret_profile(
            self.channel.name, explicit_secret_profile=self.channel.secret_profile
        )
        if eff_profile:
            reply_context["secret_profile"] = eff_profile
        if bare_mention:
            reply_context["bare_mention"] = True
        if chat_type == "p2p" and sender_id:
            reply_context["open_id"] = sender_id
        sender_name = ""
        if sender_id:
            sender_name = await asyncio.to_thread(
                self._resolve_user_name_sync, sender_id, chat_id=chat_id
            )
            if sender_name and not _is_raw_feishu_id(sender_name):
                reply_context["sender_name"] = sender_name
        if chat_type != "p2p" and chat_id:
            pol = self._group_context_policy()
            if pol.group_context_enabled_for(self.channel.name) and pol.group_inject_roster:
                chat_members, chat_member_total = await asyncio.to_thread(
                    self._collect_group_roster_sync,
                    chat_id,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    mentions=mentions,
                )
                if chat_members:
                    reply_context["chat_members"] = chat_members
                    reply_context["chat_member_total"] = chat_member_total
        if attachments:
            reply_context["attachments"] = attachments

        self.messages_received += 1
        await self._on_message(
            self.channel,
            {
                "type": "message",
                "id": msg_id,
                "prompt": prompt,
                "reply_context": reply_context,
            },
        )
        if self._enable_reaction:
            self._track_task(asyncio.create_task(asyncio.to_thread(self._react_sync, msg_id)))

    def snapshot(self) -> dict[str, Any]:
        ignored = self._dispatcher.stats() if self._dispatcher is not None else {
            "total_ignored": 0,
            "by_event_type": {},
        }
        return {
            "channel": self.channel.name,
            "secret_profile": self.channel.secret_profile,
            "status": self.status,
            "bot_open_id": self._bot_open_id,
            "messages_received": self.messages_received,
            "cards_received": self.cards_received,
            "reconnect_count": self.reconnect_count,
            "last_error": self.last_error,
            "ignored_events": ignored,
        }


class FeishuMultiStreamManager:
    """Single-process manager hosting all Feishu stream channels as async coroutines.

    Replaces per-channel ``RecipeSupervisor`` subprocess pairs (``uv run`` +
    ``python recipe.py``) with lightweight in-process ``asyncio.Task`` connections.
    """

    def __init__(
        self,
        *,
        on_message: Callable[[ChannelConfig, dict[str, Any]], Awaitable[bool]],
        on_card_action: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
        connection_factory: Callable[[ChannelConfig], FeishuChannelConnection] | None = None,
    ) -> None:
        self._on_message = on_message
        self._on_card_action = on_card_action
        self._connection_factory = connection_factory
        self._connections: dict[str, FeishuChannelConnection] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._signatures: dict[str, tuple[str, str, str, str | None]] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _channel_signature(ch: ChannelConfig) -> tuple[str, str, str, str | None]:
        from frago.channel_outbound_guard import resolve_channel_secret_profile

        eff_profile, _ = resolve_channel_secret_profile(
            ch.name, explicit_secret_profile=ch.secret_profile
        )
        return (
            ch.name,
            ch.poll_recipe,
            ch.notify_recipe,
            eff_profile,
        )

    def _make_connection(self, ch: ChannelConfig) -> FeishuChannelConnection:
        if self._connection_factory is not None:
            return self._connection_factory(ch)
        return FeishuChannelConnection(
            ch,
            on_message=self._on_message,
            on_card_action=self._on_card_action,
            startup_delay=0.5,
        )

    @property
    def active_channel_names(self) -> list[str]:
        return list(self._tasks.keys())

    @property
    def is_running(self) -> bool:
        return bool(self._tasks)

    async def start(self, channels: list[ChannelConfig]) -> None:
        async with self._lock:
            for ch in channels:
                await self._start_channel_locked(ch)
            if channels:
                logger.info(
                    "FeishuMultiStreamManager started %d channel(s) in single process (0 child procs): %s",
                    len(channels),
                    [c.name for c in channels],
                )

    async def stop(self) -> None:
        async with self._lock:
            names = list(self._tasks.keys())
            for name in names:
                await self._stop_channel_locked(name)
            if names:
                logger.info("FeishuMultiStreamManager stopped %d channel(s)", len(names))

    async def add_channel(self, ch: ChannelConfig) -> None:
        """Hot-add a single Feishu channel without disturbing sibling connections."""
        async with self._lock:
            if ch.name in self._tasks:
                await self._stop_channel_locked(ch.name)
            await self._start_channel_locked(ch)

    async def remove_channel(self, channel_name: str) -> bool:
        """Hot-remove a single Feishu channel without disturbing sibling connections."""
        async with self._lock:
            return await self._stop_channel_locked(channel_name)

    async def restart_channel(
        self,
        channel_name: str,
        ch: ChannelConfig | None = None,
    ) -> bool:
        """Hot-restart a single channel (e.g., after secret rotation)."""
        async with self._lock:
            existing = self._connections.get(channel_name)
            target_ch = ch or (existing.channel if existing is not None else None)
            if target_ch is None:
                return False
            await self._stop_channel_locked(channel_name)
            await self._start_channel_locked(target_ch)
            return True

    async def reload(self, channels: list[ChannelConfig]) -> dict[str, list[str]]:
        """Diff-based hot reload: only stop removed, start added, restart changed channels."""
        async with self._lock:
            target_by_name = {ch.name: ch for ch in channels}
            removed: list[str] = []
            restarted: list[str] = []
            added: list[str] = []
            kept: list[str] = []

            for name in list(self._tasks.keys()):
                if name not in target_by_name:
                    await self._stop_channel_locked(name)
                    removed.append(name)

            for name, ch in target_by_name.items():
                sig = self._channel_signature(ch)
                if name not in self._tasks:
                    await self._start_channel_locked(ch)
                    added.append(name)
                elif self._signatures.get(name) != sig:
                    await self._stop_channel_locked(name)
                    await self._start_channel_locked(ch)
                    restarted.append(name)
                else:
                    kept.append(name)

            return {
                "added": added,
                "removed": removed,
                "restarted": restarted,
                "kept": kept,
            }

    async def _start_channel_locked(self, ch: ChannelConfig) -> None:
        conn = self._make_connection(ch)
        task = asyncio.create_task(
            conn.run(),
            name=f"feishu-pool-{ch.name}",
        )
        self._connections[ch.name] = conn
        self._tasks[ch.name] = task
        self._signatures[ch.name] = self._channel_signature(ch)

    async def _stop_channel_locked(self, channel_name: str) -> bool:
        conn = self._connections.pop(channel_name, None)
        task = self._tasks.pop(channel_name, None)
        self._signatures.pop(channel_name, None)
        if conn is None and task is None:
            return False
        if conn is not None:
            await conn.stop()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return True

    def get_connection(self, channel_name: str) -> FeishuChannelConnection | None:
        return self._connections.get(channel_name)

    def get_status(self) -> dict[str, Any]:
        per_channel: list[dict[str, Any]] = []
        total_ignored = 0
        merged_ignored: dict[str, int] = {}
        connected_count = 0
        for name in sorted(self._connections):
            snap = self._connections[name].snapshot()
            per_channel.append(snap)
            if snap["status"] == "connected":
                connected_count += 1
            ig = snap.get("ignored_events") or {}
            total_ignored += int(ig.get("total_ignored", 0))
            for k, v in (ig.get("by_event_type") or {}).items():
                merged_ignored[k] = merged_ignored.get(k, 0) + int(v)
        return {
            "process_count": 1,
            "spawned_subprocess_count": 0,
            "channel_count": len(per_channel),
            "connected_count": connected_count,
            "ignored_events_total": total_ignored,
            "ignored_events_by_type": merged_ignored,
            "channels": per_channel,
        }
