"""PA 投递路径（Phase 4 抽出）：把 agent 终答 + outbox 附件送回源 channel。

接 svc 首参的自由函数（route_for_group / warn_bareword_paths 无状态），跨方法调用走
svc.<method>。行为与原 PrimaryAgentService.deliver / _route_for_group /
_warn_bareword_paths 逐字一致（self → svc）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from frago.ontology.contracts import ontological_action
from frago.ontology.introspection import get_default_introspector
from frago.ontology.runtime import build_reply_to_inbound_channel_contract
from frago.server.services.primary.helpers import NON_DELIVERABLE_CHANNELS

logger = logging.getLogger(__name__)

_REPLY_TO_INBOUND_CHANNEL_CONTRACT = build_reply_to_inbound_channel_contract(
    get_default_introspector()
)
_EXTERNAL_LOCAL_PATH_RE = re.compile(
    r"file://[^\s)]+|/Users/[^/\s]+/\.frago/[^\s)]+|/home/[^/\s]+/\.frago/[^\s)]+",
    re.IGNORECASE,
)


@ontological_action(_REPLY_TO_INBOUND_CHANNEL_CONTRACT)
def _guard_reply_to_inbound_channel(
    *,
    channel_id: str,
    inbound_message_id: str,
    reply_payload: str,  # noqa: ARG001 — enforced by Ring 3 contract
    source_channel_id: str | None = None,  # noqa: ARG001 — enforced by Ring 3 contract
    conv_key: str | None = None,
    is_fallback_session: bool = False,
    attachments: Sequence[Any] = (),
    supports_file_uri: bool = True,
    reply_scope: str = "in_session",
    tenant_trust_tier: str | None = None,
    requested_secret_profile: str | None = None,
    source_secret_profile: str | None = None,
    event_type: str = "outbound_reply_delivered",
) -> dict[str, Any]:
    """Ring 3 ``reply_to_inbound_channel`` 出站同心圆护栏。"""
    return {
        "event_type": event_type,
        "channel_id": channel_id,
        "inbound_message_id": inbound_message_id,
        "conv_key": conv_key,
        "attachment_count": len(attachments),
        "is_fallback_session": bool(is_fallback_session),
        "supports_file_uri": bool(supports_file_uri),
        "reply_scope": reply_scope,
        "tenant_trust_tier": tenant_trust_tier,
    }


def _sanitize_external_payload_paths(text: str, *, supports_file_uri: bool) -> str:
    if supports_file_uri or not text:
        return text
    return _EXTERNAL_LOCAL_PATH_RE.sub("（本机文件）", text)

# Maximum consecutive reply_failed re-enqueues per conversation before circuit-breaking.
# Depth 1 means: first delivery failure notifies the original session once; if the
# session's follow-up reply ALSO fails to deliver, circuit-break immediately instead
# of entering an infinite failure/explanation loop (SEC-E02).
MAX_REPLY_FAILED_DEPTH = 1
_FALLBACK_SESSION_KEY = "__fallback__"


def _reply_failed_depth_map(svc: Any) -> dict[str, int]:
    depth_map = getattr(svc, "_reply_failed_depth", None)
    if not isinstance(depth_map, dict):
        depth_map = {}
        svc._reply_failed_depth = depth_map
    return depth_map


def route_for_group(group: list[dict]) -> dict[str, Any]:
    """Pick the representative inbound message that carries the reply target.

    Prefers a message with a ``channel``; falls back to the first dict.
    Used as the ``route`` arg to ``deliver`` (channel + reply_context + ids).
    """
    for m in group:
        if isinstance(m, dict) and m.get("channel"):
            return m
    return group[0] if group and isinstance(group[0], dict) else {}


def warn_bareword_paths(
    text: str, attachments: list[dict[str, Any]], conv_key: str,
) -> None:
    """兜底观测：扫正文里「像存在的文件路径却没进 outbox」的，记日志。

    agent 漏调 ``frago agent attach`` 直接在正文写路径时，用户收到的还是路径
    文字而非附件。这里只记日志（可观测 + 后续补救线索），NEVER 自动投递——
    嗅探出的路径未必是要交付的制品（可能是引用的源码、日志等）。
    """
    import re

    attached = {Path(a.get("path", "")).resolve() for a in attachments}
    # 绝对路径 / ~ 起头 / 带至少一个目录分隔且含扩展名的相对路径。
    candidates = set(re.findall(r"(?:~|/|\.{1,2}/)[\w./\-]+\.\w+", text))
    missed: list[str] = []
    for cand in candidates:
        try:
            p = Path(cand).expanduser()
        except (OSError, ValueError):
            continue
        if p.exists() and p.is_file() and p.resolve() not in attached:
            missed.append(str(p))
    if missed:
        logger.warning(
            "deliver: %d bareword path(s) in text exist but were not attached "
            "(conv=%s) — agent should use `frago agent attach`: %s",
            len(missed), conv_key, missed,
        )


async def deliver(svc: Any, text: str, route: dict[str, Any]) -> dict[str, Any]:
    """Push the agent's natural-language text back to the source channel.

    Returns a structured outcome dict with ``status`` and ``advance_marker`` so
    the transcript watcher advances its marker only after confirmed delivery or
    when no further retry should occur.
    """
    from frago.decision_inbox.card_parser import split_text_and_decision_card
    from frago.decision_inbox.service import (
        build_outbound_decision_card,
        get_decision_inbox_service,
    )
    from frago.telemetry.trace import trace_entry

    raw_text = (text or "").strip()
    channel = route.get("channel", "") or route.get("type", "")
    clean_text, parsed_card = split_text_and_decision_card(raw_text)
    tool_cards = [c for c in (route.get("tool_decision_cards") or []) if isinstance(c, dict)]
    explicit_card = route.get("decision_card") if isinstance(route.get("decision_card"), dict) else None
    card_detail = explicit_card or parsed_card or (tool_cards[-1] if tool_cards else None)

    if not channel:
        if not clean_text and card_detail is None:
            logger.info("deliver skipped: empty agent output (channel=%s)", channel)
            return {"status": "skipped", "reason": "empty", "advance_marker": True}
        logger.warning("deliver skipped: no channel on route (route keys=%s)", list(route))
        return {"status": "skipped", "reason": "no_channel", "advance_marker": False}
    if channel in NON_DELIVERABLE_CHANNELS:
        if not clean_text and card_detail is None:
            logger.info("deliver skipped: empty agent output (channel=%s)", channel)
            return {"status": "skipped", "reason": "empty", "advance_marker": True}
        logger.info(
            "deliver skipped: internal channel %s has no outbound destination "
            "(text dropped, no reply_failed re-enqueued)", channel,
        )
        return {"status": "skipped", "reason": "non_deliverable", "advance_marker": True}

    conv_key = route.get("conv_key")
    cached_route = (
        (getattr(svc, "_conv_route_cache", None) or {}).get(str(conv_key))
        if conv_key
        else None
    )
    cached_meta = (
        (getattr(svc, "_conv_session_meta", None) or {}).get(str(conv_key))
        if conv_key
        else None
    )
    session_id = (
        str(route.get("session_id") or "").strip()
        or str((cached_route or {}).get("session_id") or "").strip()
        or str((cached_meta or {}).get("session_id") or (cached_meta or {}).get("core_sid") or "").strip()
        or None
    )
    employee_id = (
        str(route.get("employee_id") or "").strip()
        or str((cached_route or {}).get("employee_id") or "").strip()
        or str((cached_meta or {}).get("employee_id") or "").strip()
        or None
    )
    active_session_id = (
        str((cached_meta or {}).get("session_id") or (cached_meta or {}).get("core_sid") or "").strip()
        or str((cached_route or {}).get("session_id") or "").strip()
        or session_id
    )
    reply_context = (
        route.get("reply_context")
        or (svc._reply_context_cache.get(f"conv:{conv_key}") if conv_key else None)
        or svc._reply_context_cache.get(f"channel:{channel}")
    )
    task_id = route.get("task_id", "") or ""
    msg_id = route.get("inbound_msg_id") or route.get("msg_id", "") or ""

    # Phase 8（spec 20260627 交付即核心）+ PM-RELEASE-20261230-FEISHU-OUTBOUND-UNIFY-1：
    # 即使本轮最终文本为空（例如中途已通过 frago reply 发完正文），只要 (conv_key, session_id)
    # 的 outbox 中存在待投递真实附件，也必须继续 drain 并投递，严禁吞掉附件。
    # 兜底会话 (__fallback__) 严禁读取或跨群静默代发业务附件（SEC-E01）。
    is_fallback = (not conv_key) or (str(conv_key) == _FALLBACK_SESSION_KEY)
    attachments: list[dict[str, Any]] = []
    if conv_key and str(conv_key) != _FALLBACK_SESSION_KEY and not route.get("skip_outbox"):
        from frago.server.services import pa_outbox

        attachments = await asyncio.to_thread(
            pa_outbox.drain,
            str(conv_key),
            session_id=session_id,
            active_session_id=active_session_id,
        )
        if clean_text:
            svc._warn_bareword_paths(clean_text, attachments, str(conv_key))

    if not clean_text and card_detail is None and not attachments:
        logger.info("deliver skipped: empty agent output (channel=%s)", channel)
        return {"status": "skipped", "reason": "empty", "advance_marker": True}

    outbound_card: dict[str, Any] | None = None
    if card_detail is not None:
        if card_detail.get("proposal_id") or card_detail.get("correlation_id"):
            outbound_card = dict(card_detail)
        else:
            effective_conv_key = str(conv_key or f"channel:{channel}")
            inbox_svc = get_decision_inbox_service()
            from frago.decision_inbox.service import InvalidDecisionTransitionError

            try:
                inbox_item = await asyncio.to_thread(
                    inbox_svc.register_channel_card,
                    card=card_detail,
                    conv_key=effective_conv_key,
                    channel=channel,
                    turn_marker=route.get("turn_marker"),
                    reply_context=reply_context if isinstance(reply_context, dict) else None,
                    session_id=session_id,
                    employee_id=employee_id,
                )
            except InvalidDecisionTransitionError as auto_exc:
                if card_detail.get("auto_select_after") is None:
                    raise
                logger.warning(
                    "deliver: decision_card auto_select_after rejected by safety guardrail "
                    "(conv=%s, channel=%s), degrading to manual confirmation card: %s",
                    effective_conv_key,
                    channel,
                    auto_exc,
                )
                safe_card = {
                    **card_detail,
                    "auto_select_after": None,
                    "auto_select_disabled": True,
                }
                inbox_item = await asyncio.to_thread(
                    inbox_svc.register_channel_card,
                    card=safe_card,
                    conv_key=effective_conv_key,
                    channel=channel,
                    turn_marker=route.get("turn_marker"),
                    reply_context=reply_context if isinstance(reply_context, dict) else None,
                    session_id=session_id,
                    employee_id=employee_id,
                )
            outbound_card = build_outbound_decision_card(inbox_item, source_card=card_detail)
            with contextlib.suppress(Exception):
                from frago.server.websocket import broadcast_decision_inbox_update

                await broadcast_decision_inbox_update(
                    None,
                    action="channel_card_created",
                    proposal_id=str(inbox_item.get("proposal_id") or "") or None,
                    session_id=session_id,
                )

    import inspect
    import os

    from frago.server.services.channel_policy import (
        get_channel_policy,
        resolve_channel_reply_style,
    )
    from frago.server.services.primary.outbound_formatter import format_outbound_reply

    explicit_route_style = str(route.get("reply_style") or "").strip() or None
    effective_reply_style = resolve_channel_reply_style(
        channel,
        employee_id=employee_id,
        explicit_style=explicit_route_style,
    )

    plan = await asyncio.to_thread(
        format_outbound_reply,
        channel=channel,
        text=clean_text,
        attachments=attachments,
        decision_card=outbound_card,
        reply_context=reply_context if isinstance(reply_context, dict) else None,
        reply_style=effective_reply_style,
        is_fallback_session=is_fallback,
    )

    policy_bundle = get_channel_policy(channel)
    capability = policy_bundle.capability
    supports_file_uri = bool(getattr(capability, "supports_file_uri", False))
    sanitized_text = _sanitize_external_payload_paths(
        str(plan.reply_params.get("text") or ""),
        supports_file_uri=supports_file_uri,
    )
    if sanitized_text != str(plan.reply_params.get("text") or ""):
        plan.reply_params["text"] = sanitized_text

    if plan.bubble_segments:
        for seg in plan.bubble_segments:
            seg_raw = str(seg.get("text") or "")
            seg_san = _sanitize_external_payload_paths(
                seg_raw, supports_file_uri=supports_file_uri
            )
            if seg_san != seg_raw:
                seg["text"] = seg_san
        guard_combined_text = "\n\n".join(
            str(seg.get("text") or "")
            for seg in plan.bubble_segments
            if str(seg.get("text") or "")
        ) or sanitized_text
    else:
        guard_combined_text = sanitized_text

    source_channel_id = str(
        route.get("source_channel_id")
        or (reply_context.get("channel") if isinstance(reply_context, dict) else "")
        or ""
    ).strip() or None
    effective_inbound_msg_id = (
        str(msg_id or "").strip()
        or str(route.get("turn_marker") or "").strip()
        or f"outbound:{str(conv_key or channel).strip()}"
    )
    try:
        _guard_reply_to_inbound_channel(
            channel_id=str(channel).strip(),
            inbound_message_id=effective_inbound_msg_id,
            reply_payload=guard_combined_text,
            source_channel_id=source_channel_id,
            conv_key=(str(conv_key) if conv_key else None),
            is_fallback_session=is_fallback,
            attachments=(() if is_fallback else plan.attachments),
            supports_file_uri=supports_file_uri,
        )
    except Exception as guard_exc:
        plan.cleanup_staging()
        logger.error(
            "deliver blocked by reply_to_inbound_channel contract (conv=%s, channel=%s): %s",
            conv_key or _FALLBACK_SESSION_KEY,
            channel,
            guard_exc,
        )
        return {
            "status": "error",
            "reason": "ontology_guard_rejected",
            "advance_marker": True,
            "error": str(guard_exc),
        }

    deliver_kwargs: dict[str, Any] = {
        "reply_context": reply_context,
        "attachments": plan.attachments,
        "task_id": task_id,
        "msg_id": msg_id,
    }
    if plan.bubble_segments:
        raw_delay = route.get("bubble_delay_seconds")
        if raw_delay is not None:
            bubble_delay = max(0.0, float(raw_delay))
        elif os.environ.get("PYTEST_CURRENT_TEST"):
            bubble_delay = 0.0
        else:
            bubble_delay = float(policy_bundle.format_policy.chat_bubble_default_delay_seconds)
        try:
            sig = inspect.signature(svc._lifecycle.deliver)
            has_varkw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if has_varkw or "bubble_segments" in sig.parameters:
                deliver_kwargs["bubble_segments"] = plan.bubble_segments
            if has_varkw or "bubble_delay_seconds" in sig.parameters:
                deliver_kwargs["bubble_delay_seconds"] = bubble_delay
        except (TypeError, ValueError):
            deliver_kwargs["bubble_segments"] = plan.bubble_segments
            deliver_kwargs["bubble_delay_seconds"] = bubble_delay

    try:
        result = await asyncio.to_thread(
            svc._lifecycle.deliver,
            channel,
            plan.reply_params,
            **deliver_kwargs,
        )
    finally:
        plan.cleanup_staging()

    formatted_text = str(plan.reply_params.get("text") or "").strip()
    reply_text_summary = formatted_text or clean_text or (str((outbound_card or {}).get("question") or "").strip())
    actual_render_format = str(
        result.get("actual_render_format") or plan.requested_format
    )
    degraded_flag = bool(result.get("degraded") or plan.degraded)
    depth_map = _reply_failed_depth_map(svc)
    depth_key = str(conv_key) if conv_key else f"channel:{channel}"
    effective_tid = str(conv_key) if (conv_key and str(conv_key) != _FALLBACK_SESSION_KEY) else None

    if result.get("status") == "ok":
        depth_map.pop(depth_key, None)
        turn_marker = str(route.get("turn_marker") or "").strip()
        if effective_tid and turn_marker:
            try:
                from frago.session.service import (
                    SessionOntologyService,
                    can_write_ontology_store,
                )

                session_svc = SessionOntologyService()
                if can_write_ontology_store(session_svc):
                    session_svc.update_channel_delivery_receipt(
                        effective_tid,
                        session_id=session_id,
                        turn_marker=turn_marker,
                    )
            except Exception:  # noqa: BLE001
                logger.debug(
                    "Persist channel delivery receipt failed (conv=%s)",
                    effective_tid,
                    exc_info=True,
                )
        _reply_data = {
            "task_id": task_id or "",
            "msg_id": msg_id or "",
            "channel": channel or "",
            "reply_text": reply_text_summary,
            "reply_style": plan.reply_style,
            "bubble_count": len(plan.bubble_segments) if plan.bubble_segments else 1,
            "requested_format": plan.requested_format,
            "actual_render_format": actual_render_format,
            "degraded": degraded_flag,
            "overflow_mode": plan.overflow_mode,
        }
        await svc._broadcast_pa_event("pa_reply", _reply_data)
        from frago.telemetry.trace import trace as _trace
        _trace(msg_id, task_id, "pa", f"回复 {channel}: {reply_text_summary[:80]}",
               data={"event_type": "pa_reply", **_reply_data})
        trace_entry(
            origin="internal", subkind="pa", data_type="action_result",
            thread_id=effective_tid, task_id=task_id or None,
            data={
                "action": "reply",
                "status": "ok",
                "channel": channel,
                "text_len": len(reply_text_summary),
                "requested_format": plan.requested_format,
                "actual_render_format": actual_render_format,
                "degraded": degraded_flag,
                "overflow_mode": plan.overflow_mode,
            },
            msg_id=msg_id or None,
            event=f"reply 成功: {channel}",
        )
        return {
            "status": "ok",
            "advance_marker": True,
            "external_message_id": result.get("external_message_id"),
        }
    elif result.get("status") == "error":
        error_detail = result.get("error", "unknown")
        sent_atts = list(result.get("sent_attachments") or [])
        failed_atts = list(result.get("failed_attachments") or [])
        skipped_atts = list(result.get("skipped_attachments") or [])
        text_delivered = bool(result.get("text_delivered", False))

        trace_entry(
            origin="internal", subkind="pa", data_type="action_result",
            thread_id=effective_tid, task_id=task_id or None,
            data={
                "action": "reply",
                "status": "failed",
                "reason": "send_failed",
                "detail": error_detail,
                "channel": channel,
                "conv_key": effective_tid,
                "text_delivered": text_delivered,
                "sent_attachments_count": len(sent_atts),
                "failed_attachments_count": len(failed_atts),
            },
            msg_id=msg_id or None,
            event=f"reply 失败: {error_detail[:80]}",
        )

        # Anti-loop circuit breaker (SEC-E02): if a previous reply_failed alert
        # already triggered a follow-up turn whose delivery ALSO failed, stop
        # re-enqueuing to prevent infinite feedback loops.
        route_depth = int(route.get("reply_failed_depth") or 0)
        current_depth = max(route_depth, int(depth_map.get(depth_key, 0)))
        if current_depth >= MAX_REPLY_FAILED_DEPTH:
            logger.error(
                "deliver: reply_failed circuit-breaker tripped (conv=%s, channel=%s, "
                "depth=%d >= max=%d); dropping further reply_failed enqueue: %s",
                effective_tid or _FALLBACK_SESSION_KEY,
                channel,
                current_depth,
                MAX_REPLY_FAILED_DEPTH,
                error_detail[:200],
            )
            trace_entry(
                origin="internal",
                subkind="pa",
                data_type="error",
                thread_id=effective_tid,
                task_id=task_id or None,
                data={
                    "action": "reply_failed_circuit_break",
                    "channel": channel,
                    "conv_key": effective_tid,
                    "depth": current_depth,
                    "max_depth": MAX_REPLY_FAILED_DEPTH,
                    "detail": error_detail[:300],
                },
                msg_id=msg_id or None,
                event=f"reply_failed 触发防环熔断 (depth={current_depth})",
            )
            return {
                "status": "error",
                "reason": "circuit_broken",
                "advance_marker": True,
                "error": error_detail,
            }

        next_depth = current_depth + 1
        depth_map[depth_key] = next_depth

        fail_msg: dict[str, Any] = {
            "type": "reply_failed",
            "task_id": task_id,
            "channel": channel,
            "error": error_detail,
            "original_text": reply_text_summary,
            "text_delivered": text_delivered,
            "reply_failed_depth": next_depth,
        }
        if effective_tid:
            fail_msg["thread_id"] = effective_tid
            fail_msg["conv_key"] = effective_tid
            if isinstance(reply_context, dict) and reply_context:
                fail_msg["reply_context"] = dict(reply_context)
            if session_id:
                fail_msg["session_id"] = session_id
            if employee_id:
                fail_msg["employee_id"] = employee_id
            fail_msg["sent_attachments"] = sent_atts
            fail_msg["failed_attachments"] = failed_atts
            if skipped_atts:
                fail_msg["skipped_attachments"] = skipped_atts
        else:
            # Unattributed system failure heading to __fallback__: NEVER expose
            # private business attachment lists for cross-group resending (SEC-E01).
            fail_msg["allow_cross_group_attachments"] = False
            fail_msg["failed_attachments_count"] = len(failed_atts)

        await svc.enqueue_message(fail_msg)
        # 若正文已送达（仅附件部分失败），避免 watcher 下一拍重发正文造成双份消息。
        if text_delivered:
            return {
                "status": "error",
                "reason": "partial_failure_enqueued",
                "advance_marker": True,
                "error": error_detail,
            }
        return {
            "status": "error",
            "reason": "send_failed",
            "advance_marker": False,
            "error": error_detail,
        }
    return {"status": str(result.get("status") or "unknown"), "advance_marker": False}
