"""Authoritative server-side channel outbound reply service.

Implements PM-RELEASE-20261230-FEISHU-OUTBOUND-UNIFY-1 (Step 1):
- Unifies ``frago reply`` onto the same authoritative outbound context, Ring 3
  ``reply_to_inbound_channel`` contract guard, ``OutboundSanitizer``, per-conv
  delivery lock, and observability/WebSocket trail (``trace_entry`` + ``pa_reply``)
  as automatic turn-end delivery.
- Cleanly separates two product semantics:
  1. ``in_session`` (default): zero-param reply to the current source conversation
     resolved from live PA caches / SQLite ``channel_conversations`` / config.json.
  2. ``cross_context`` (explicit ``--to-channel`` / legacy ``--channel``):
     explicit proactive send, physically blocked for ``external_client`` and
     ``unclassified`` sessions.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from frago.channel_outbound_guard import (
    MultiBotSecretProfileRequiredError,
    TenantOutboundLockError,
    default_config_path,
    enforce_channel_reply_guard,
    find_channel_dict,
    load_channels_from_config,
    resolve_caller_outbound_context,
    resolve_channel_secret_profile,
    strip_generation_suffix,
)
from frago.server.services.channel_policy import get_channel_policy
from frago.server.services.primary.delivery import (
    _FALLBACK_SESSION_KEY,
    _guard_reply_to_inbound_channel,
    _sanitize_external_payload_paths,
)
from frago.server.services.primary.outbound_formatter import (
    OutboundSanitizer,
    has_markdown_structure,
)

logger = logging.getLogger(__name__)


def _live_pa_instance() -> Any | None:
    try:
        from frago.server.services.primary_agent_service import PrimaryAgentService

        return PrimaryAgentService._instance
    except Exception:  # noqa: BLE001
        return None


def _resolve_conv_key_by_session_id(pa: Any | None, session_id: str) -> str:
    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        return ""
    if pa is not None:
        meta_map = getattr(pa, "_conv_session_meta", None)
        if isinstance(meta_map, Mapping):
            for ck, meta in meta_map.items():
                if not isinstance(meta, Mapping):
                    continue
                if str(meta.get("session_id") or meta.get("core_sid") or "").strip() == clean_sid:
                    return strip_generation_suffix(str(ck))
    with contextlib.suppress(Exception):
        from frago.session.store import get_default_session_store

        store = get_default_session_store()
        if hasattr(store, "find_channel_conversation_by_session_id"):
            row = store.find_channel_conversation_by_session_id(clean_sid)
            if isinstance(row, Mapping) and row.get("conv_key"):
                return strip_generation_suffix(str(row["conv_key"]))
    return ""


def _resolve_live_pa_route(pa: Any | None, conv_key: str) -> dict[str, Any]:
    if pa is None or not conv_key:
        return {}
    inflight = (getattr(pa, "_inflight_turn_routes", None) or {}).get(conv_key)
    route: dict[str, Any] = {}
    if inflight is not None and hasattr(inflight, "to_route_dict"):
        route = dict(inflight.to_route_dict())
    elif isinstance(inflight, Mapping):
        route = dict(inflight)
    else:
        cached = (getattr(pa, "_conv_route_cache", None) or {}).get(conv_key)
        if isinstance(cached, Mapping):
            route = dict(cached)

    rc_cache = getattr(pa, "_reply_context_cache", None)
    if isinstance(rc_cache, Mapping):
        cached_rc = rc_cache.get(f"conv:{conv_key}")
        if isinstance(cached_rc, Mapping) and cached_rc:
            merged_rc = dict(cached_rc)
            if isinstance(route.get("reply_context"), Mapping):
                merged_rc.update(route["reply_context"])
            route["reply_context"] = merged_rc
    return route


def _invoke_recipe_runner(
    notify_recipe: str,
    *,
    params: dict[str, Any],
    secret_profile: str | None,
    allow_default_secret_profile: bool,
) -> dict[str, Any]:
    from frago.recipes import RecipeRunner

    runner = RecipeRunner()
    run_fn = runner.run
    kwargs: dict[str, Any] = {"params": params}
    try:
        sig = inspect.signature(run_fn)
        if secret_profile is not None:
            has_varkw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if has_varkw or "secret_profile" in sig.parameters:
                kwargs["secret_profile"] = secret_profile
        if "allow_default_secret_profile" in sig.parameters:
            kwargs["allow_default_secret_profile"] = bool(allow_default_secret_profile)
    except (TypeError, ValueError):
        if secret_profile is not None:
            kwargs["secret_profile"] = secret_profile
    res = run_fn(notify_recipe, **kwargs)
    return res if isinstance(res, dict) else {"success": False, "error": "unexpected runner result"}


def _extract_external_message_id(run_res: Mapping[str, Any]) -> str | None:
    data = run_res.get("data") if isinstance(run_res.get("data"), Mapping) else {}
    raw = (
        data.get("external_message_id")
        or data.get("message_id")
        or run_res.get("external_message_id")
        or run_res.get("message_id")
    )
    return str(raw).strip() if raw else None


async def handle_channel_reply(
    payload: Mapping[str, Any],
    *,
    config_path: Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Execute an authoritative outbound channel reply (in-session or explicit cross-context).

    Returns ``(http_status_code, response_dict)``.
    """
    cfg_file = config_path if config_path is not None else default_config_path()
    if not cfg_file.exists():
        return 400, {"ok": False, "error_code": "CONFIG_NOT_FOUND", "error": "config.json not found"}

    channels = load_channels_from_config(config_path=cfg_file)
    if not channels:
        # Distinguish corrupted JSON vs empty channel list
        try:
            import json as _json

            _json.loads(cfg_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return 400, {
                "ok": False,
                "error_code": "CONFIG_READ_ERROR",
                "error": f"Error reading config: {exc}",
            }

    scope = str(payload.get("scope") or "in_session").strip().lower()
    if scope not in ("in_session", "cross_context"):
        return 400, {
            "ok": False,
            "error_code": "INVALID_SCOPE",
            "error": f"Invalid scope {scope!r}; expected 'in_session' or 'cross_context'",
        }

    legacy_compat = bool(payload.get("legacy_compat", False))
    text = str(payload.get("text") or "")
    explicit_channel = str(payload.get("channel") or "").strip()
    explicit_chat_id = str(payload.get("chat_id") or "").strip()
    render_mode = str(payload.get("render_mode") or "").strip().lower() or None
    if render_mode is not None and render_mode not in ("auto", "text", "card", "post"):
        return 400, {
            "ok": False,
            "error_code": "INVALID_RENDER_MODE",
            "error": f"Invalid render_mode {render_mode!r}; expected auto|text|card|post",
        }
    quote = bool(payload.get("quote", False))
    raw_params = dict(payload.get("params") or {}) if isinstance(payload.get("params"), Mapping) else {}
    caller_env = (
        {str(k): str(v) for k, v in (payload.get("caller_context") or {}).items() if v is not None}
        if isinstance(payload.get("caller_context"), Mapping)
        else {}
    )

    pa = _live_pa_instance()
    conv_key = strip_generation_suffix(
        str(payload.get("conv_key") or caller_env.get("FRAGO_CONV_KEY") or "").strip()
    )
    session_id = str(payload.get("session_id") or caller_env.get("FRAGO_SESSION_ID") or "").strip()
    if not conv_key and session_id:
        conv_key = _resolve_conv_key_by_session_id(pa, session_id)

    ctx = resolve_caller_outbound_context(
        env=caller_env,
        conv_key=conv_key or None,
        session_id=session_id or None,
        config_path=cfg_file,
    )

    live_route = _resolve_live_pa_route(pa, conv_key) if conv_key else {}
    live_channel = str(live_route.get("channel") or "").strip()
    live_rc = (
        dict(live_route.get("reply_context") or {})
        if isinstance(live_route.get("reply_context"), Mapping)
        else {}
    )

    # Merge authoritative reply_context (persisted SQLite < live PA cache)
    auth_reply_context: dict[str, Any] = dict(ctx.persisted_reply_context)
    auth_reply_context.update(live_rc)
    if ctx.source_chat_id and not auth_reply_context.get("chat_id"):
        auth_reply_context["chat_id"] = ctx.source_chat_id
    if ctx.source_open_id and not auth_reply_context.get("open_id"):
        auth_reply_context["open_id"] = ctx.source_open_id
    if ctx.source_channel_id and not auth_reply_context.get("channel_id"):
        auth_reply_context["channel_id"] = ctx.source_channel_id
    if ctx.source_sender_id and not auth_reply_context.get("sender_id"):
        auth_reply_context["sender_id"] = ctx.source_sender_id

    if scope == "in_session" and not explicit_channel:
        target_channel = (live_channel or ctx.source_channel or "").strip()
        if not target_channel:
            return 400, {
                "ok": False,
                "error_code": "MISSING_SOURCE_CHANNEL",
                "error": (
                    "无法从当前会话上下文解析来源通道（缺少 FRAGO_CONV_KEY / FRAGO_CHANNEL_INSTANCE "
                    "或持久出站信封）。跨会话主动发送请显式指定 --to-channel 与 --to-chat。"
                ),
            }
    else:
        target_channel = explicit_channel or live_channel or ctx.source_channel
        if not target_channel:
            return 400, {
                "ok": False,
                "error_code": "MISSING_CHANNEL",
                "error": "必须指定目标通道（--to-channel 或兼容参数 --channel）。",
            }

    matched_ch = find_channel_dict(channels, target_channel)
    if matched_ch is None:
        available = [ch.get("name", "?") for ch in channels]
        return 404, {
            "ok": False,
            "error_code": "CHANNEL_NOT_FOUND",
            "error": f"Channel '{target_channel}' not found. Available: {available}",
        }

    notify_recipe = str(matched_ch.get("notify_recipe") or "").strip()
    if not notify_recipe:
        return 400, {
            "ok": False,
            "error_code": "NO_NOTIFY_RECIPE",
            "error": f"Channel '{target_channel}' has no notify_recipe configured",
        }

    configured_secret_profile, allow_default_slot = resolve_channel_secret_profile(
        target_channel, matched_ch
    )
    authoritative_inbound_msg_id = str(
        auth_reply_context.get("message_id")
        or live_route.get("inbound_msg_id")
        or live_route.get("msg_id")
        or ""
    ).strip()

    # Enforce cross-tenant lock & multi-bot anti-fallback guard
    try:
        effective_secret_profile = enforce_channel_reply_guard(
            ctx,
            scope=scope,
            target_channel=target_channel,
            target_secret_profile=configured_secret_profile,
            notify_recipe=notify_recipe,
            params=raw_params,
            explicit_chat_id=explicit_chat_id or None,
            allow_default_secret_profile=allow_default_slot,
            authoritative_message_id=authoritative_inbound_msg_id or None,
            config_path=cfg_file,
            env=caller_env,
        )
    except TenantOutboundLockError as exc:
        return 403, {
            "ok": False,
            "error_code": "TENANT_OUTBOUND_LOCKED",
            "error": str(exc),
        }
    except MultiBotSecretProfileRequiredError as exc:
        return 400, {
            "ok": False,
            "error_code": "SECRET_PROFILE_REQUIRED",
            "error": str(exc),
        }

    # Build outbound params + apply OutboundSanitizer & Ring 3 contract guard
    policy_bundle = get_channel_policy(target_channel)
    capability = policy_bundle.capability
    supports_file_uri = bool(getattr(capability, "supports_file_uri", False))

    if legacy_compat and not text and not explicit_chat_id and render_mode is None and not quote:
        send_params = dict(raw_params)
        raw_check_text = str(
            send_params.get("text")
            or send_params.get("result_summary")
            or send_params.get("content")
            or ""
        )
        if raw_check_text and not supports_file_uri:
            san_legacy = OutboundSanitizer.sanitize(raw_check_text, capability)
            cleaned_legacy = _sanitize_external_payload_paths(
                san_legacy.text, supports_file_uri=supports_file_uri
            )
            if "text" in send_params and isinstance(send_params["text"], str):
                send_params["text"] = cleaned_legacy
            guard_payload_text = cleaned_legacy
        else:
            guard_payload_text = raw_check_text
        # Auto-fill bound chat_id if caller omitted it in same-session legacy call
        if (
            ctx.source_channel == target_channel
            and not any(send_params.get(k) for k in ("chat_id", "open_id", "receive_id", "reply_context"))
            and auth_reply_context
            and notify_recipe == "feishu_send_message"
        ):
            send_params["reply_context"] = dict(auth_reply_context)
            if auth_reply_context.get("chat_id"):
                send_params["chat_id"] = auth_reply_context["chat_id"]
    else:
        effective_text = (text or str(raw_params.get("text") or "")).strip()
        if not effective_text and not raw_params.get("decision_card"):
            return 400, {
                "ok": False,
                "error_code": "EMPTY_REPLY",
                "error": "回复正文不能为空。",
            }

        san = OutboundSanitizer.sanitize(effective_text, capability)
        sanitized_text = _sanitize_external_payload_paths(
            san.text, supports_file_uri=supports_file_uri
        )
        guard_payload_text = sanitized_text

        send_params = dict(raw_params)
        send_params["text"] = sanitized_text

        # Build reply_context for target (in locked sessions, caller params MUST NOT overwrite
        # authoritative routing fields such as chat_id, open_id, secret_profile, or message_id).
        merged_rc: dict[str, Any] = {}
        if ctx.is_locked:
            if isinstance(raw_params.get("reply_context"), Mapping):
                merged_rc.update(raw_params["reply_context"])
            if scope == "in_session" or target_channel == ctx.source_channel:
                merged_rc.update(auth_reply_context)
        else:
            if scope == "in_session" or target_channel == ctx.source_channel:
                merged_rc.update(auth_reply_context)
            if isinstance(raw_params.get("reply_context"), Mapping):
                merged_rc.update(raw_params["reply_context"])
        if explicit_chat_id:
            merged_rc["chat_id"] = explicit_chat_id
            send_params["chat_id"] = explicit_chat_id
        elif merged_rc.get("chat_id") and not send_params.get("chat_id"):
            send_params["chat_id"] = merged_rc["chat_id"]
        if effective_secret_profile:
            merged_rc["secret_profile"] = effective_secret_profile
        if merged_rc:
            send_params["reply_context"] = merged_rc

        if capability.supports_card_v2:
            send_params.setdefault("clean_local_paths", False)
            if render_mode:
                send_params["render_mode"] = render_mode
            elif "render_mode" not in send_params:
                send_params["render_mode"] = (
                    "text" if not has_markdown_structure(sanitized_text) else "auto"
                )
        elif render_mode:
            send_params["render_mode"] = render_mode

        if quote:
            inbound_mid = (
                authoritative_inbound_msg_id
                if ctx.is_locked
                else (
                    authoritative_inbound_msg_id
                    or str(merged_rc.get("message_id") or "").strip()
                )
            )
            if inbound_mid:
                send_params["reply_to_message_id"] = inbound_mid

    # Ring 3 ontology contract guard (blocks secrets, forbidden local paths, and tenant mismatch)
    is_fallback = (conv_key == _FALLBACK_SESSION_KEY)
    effective_inbound_id = (
        str(auth_reply_context.get("message_id") or "").strip()
        or str(live_route.get("inbound_msg_id") or live_route.get("msg_id") or "").strip()
        or f"reply:{conv_key or target_channel}"
    )
    source_channel_for_guard = (
        ctx.source_channel
        if (ctx.is_locked or scope == "in_session") and ctx.source_channel
        else target_channel
    )
    try:
        _guard_reply_to_inbound_channel(
            channel_id=target_channel,
            inbound_message_id=effective_inbound_id,
            reply_payload=guard_payload_text,
            source_channel_id=source_channel_for_guard,
            conv_key=(conv_key or None),
            is_fallback_session=is_fallback,
            attachments=(),
            supports_file_uri=supports_file_uri,
            reply_scope=scope,
            tenant_trust_tier=(ctx.effective_tier if ctx.is_channel_context else None),
            requested_secret_profile=effective_secret_profile,
            source_secret_profile=(ctx.source_secret_profile if ctx.is_locked else effective_secret_profile),
            event_type="outbound_intermediate_reply_delivered",
        )
    except Exception as guard_exc:
        logger.warning(
            "channel_reply blocked by reply_to_inbound_channel contract (conv=%s, channel=%s): %s",
            conv_key or "-",
            target_channel,
            guard_exc,
        )
        return 403, {
            "ok": False,
            "error_code": "ONTOLOGY_GUARD_REJECTED",
            "error": f"Reply blocked by ontology guardrail: {guard_exc}",
        }

    # Acquire per-conversation delivery lock when running inside live server with PA
    lock_cm: Any = contextlib.nullcontext()
    if pa is not None and conv_key and conv_key != _FALLBACK_SESSION_KEY:
        from frago.server.services.primary.watcher import _delivery_lock_for

        lock_cm = _delivery_lock_for(pa, conv_key)

    try:
        if hasattr(lock_cm, "__aenter__"):
            async with lock_cm:
                run_res = await asyncio.to_thread(
                    _invoke_recipe_runner,
                    notify_recipe,
                    params=send_params,
                    secret_profile=effective_secret_profile,
                    allow_default_secret_profile=allow_default_slot,
                )
        else:
            run_res = await asyncio.to_thread(
                _invoke_recipe_runner,
                notify_recipe,
                params=send_params,
                secret_profile=effective_secret_profile,
                allow_default_secret_profile=allow_default_slot,
            )
    except Exception as exc:
        logger.exception("channel_reply execution failed (channel=%s)", target_channel)
        return 500, {
            "ok": False,
            "error_code": "DELIVERY_EXCEPTION",
            "error": f"Reply failed: {exc}",
        }

    if not run_res.get("success"):
        err_msg = str(run_res.get("error") or "unknown error")
        return 502, {
            "ok": False,
            "error_code": "RECIPE_FAILED",
            "error": f"Reply failed: {err_msg}",
        }

    external_msg_id = _extract_external_message_id(run_res)
    reply_summary = guard_payload_text or str(send_params.get("text") or "")

    # Record observability trail + broadcast intermediate pa_reply event for workbench visibility
    with contextlib.suppress(Exception):
        from frago.telemetry.trace import trace_entry

        trace_entry(
            origin="internal",
            subkind="pa",
            data_type="action_result",
            thread_id=conv_key or None,
            task_id=str(live_route.get("task_id") or "") or None,
            data={
                "action": "reply",
                "reply_kind": "intermediate",
                "scope": scope,
                "status": "ok",
                "channel": target_channel,
                "conv_key": conv_key or None,
                "text_len": len(reply_summary),
                "requested_format": str(send_params.get("render_mode") or "auto"),
                "external_message_id": external_msg_id,
            },
            msg_id=effective_inbound_id,
            event=f"reply 成功(中间回复): {target_channel}",
        )

    if pa is not None and hasattr(pa, "_broadcast_pa_event"):
        with contextlib.suppress(Exception):
            await pa._broadcast_pa_event(
                "pa_reply",
                {
                    "task_id": str(live_route.get("task_id") or ""),
                    "msg_id": effective_inbound_id,
                    "channel": target_channel,
                    "conv_key": conv_key or "",
                    "reply_text": reply_summary,
                    "reply_kind": "intermediate",
                    "scope": scope,
                    "requested_format": str(send_params.get("render_mode") or "auto"),
                    "external_message_id": external_msg_id,
                },
            )

    out: dict[str, Any] = {
        "ok": True,
        "channel": target_channel,
        "scope": scope,
        "reply_kind": "intermediate",
        "text_delivered": True,
    }
    if conv_key:
        out["conv_key"] = conv_key
    if effective_secret_profile:
        out["secret_profile"] = effective_secret_profile
    if external_msg_id:
        out["external_message_id"] = external_msg_id
    if send_params.get("reply_to_message_id"):
        out["reply_to_message_id"] = send_params["reply_to_message_id"]
    return 200, out
