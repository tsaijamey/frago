"""渠道交互决策卡统一协调器（G2）。

职责：
1. 接收渠道卡片回执（``POST /api/channels/card-action``、``POST /api/bus/card-action``、
   ``IngestionScheduler._ChannelIngestSink`` 与 ``frago channel card-action`` 共用入口）；
2. 校验卡片存在性（404）、操作人权限（403）、幂等键重放（200 IDEMPOTENT_REPLAY）、
   状态机冲突/过期/替代（409 ALREADY_RESOLVED / CARD_EXPIRED / CARD_SUPERSEDED）、
   与选项/文本合法性（422 INVALID_SUBMISSION）；
3. 通过 ``DecisionInboxService.resolve_idempotent`` 原子落盘，格式化为与
   ``decisionBlock.ts`` 一致的 ``【answer】KEY · label —— effect``，并**非阻塞**入队唤醒
   目标 ``conv_key`` 或 ``session_id`` 会话；
4. 提供跨端冻结旧卡辅助：``trigger_patch_card_for_items`` 异步触发对应渠道配方的
   ``mode="patch_card"`` 刷新旧卡为只读冻结态。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from frago.decision_inbox import (
    DecisionConflictError,
    DecisionInboxService,
    DecisionNotFoundError,
    InvalidDecisionTransitionError,
    format_decision_answer,
    get_decision_inbox_service,
)

logger = logging.getLogger(__name__)

_BACKGROUND_PATCH_TASKS: set[asyncio.Task[Any]] = set()


def _track_bg_task(task: asyncio.Task[Any]) -> None:
    _BACKGROUND_PATCH_TASKS.add(task)

    def _done(t: asyncio.Task[Any]) -> None:
        _BACKGROUND_PATCH_TASKS.discard(t)
        with contextlib.suppress(asyncio.CancelledError):
            exc = t.exception()
            if exc is not None:
                logger.warning("Background patch_card task failed: %s", exc)

    task.add_done_callback(_done)


def _iso_time(ts: float | None) -> str:
    val = float(ts) if ts is not None else time.time()
    return datetime.fromtimestamp(val, tz=UTC).astimezone().isoformat(timespec="seconds")


def _extract_operator(payload: dict[str, Any]) -> tuple[str, list[str], str]:
    """解析操作人标识：兼容 ``external_user_id`` 与飞书 ``open_id`` / ``user_id``。"""
    op = payload.get("operator") if isinstance(payload.get("operator"), dict) else {}
    ext_uid = str(
        op.get("external_user_id")
        or op.get("open_id")
        or op.get("user_id")
        or op.get("union_id")
        or ""
    ).strip()
    aliases: list[str] = []
    for k in ("external_user_id", "open_id", "user_id", "union_id"):
        v = str(op.get(k) or "").strip()
        if v and v not in aliases:
            aliases.append(v)
    display_name = str(op.get("display_name") or op.get("name") or ext_uid or "channel_user").strip()
    return ext_uid, aliases, display_name


def _extract_context(payload: dict[str, Any]) -> dict[str, str]:
    ctx = payload.get("context") if isinstance(payload.get("context"), dict) else {}
    return {
        "conv_key": str(ctx.get("conv_key") or "").strip(),
        "external_message_id": str(
            ctx.get("external_message_id") or ctx.get("open_message_id") or ""
        ).strip(),
        "chat_id": str(ctx.get("chat_id") or ctx.get("open_chat_id") or "").strip(),
    }


def _extract_submission(payload: dict[str, Any]) -> tuple[str, list[str], str]:
    sub = payload.get("submission") if isinstance(payload.get("submission"), dict) else {}
    action_kind = str(sub.get("action_kind") or "select").strip() or "select"

    raw_keys = sub.get("selected_keys")
    selected_keys: list[str] = []
    if isinstance(raw_keys, list):
        for k in raw_keys:
            ks = str(k or "").strip()
            if ks and ks not in selected_keys:
                selected_keys.append(ks)
    elif isinstance(raw_keys, str) and raw_keys.strip():
        selected_keys = [p.strip() for p in raw_keys.split(",") if p.strip()]
    else:
        single = str(sub.get("key") or sub.get("choice") or "").strip()
        if single:
            selected_keys = [single]

    text = str(sub.get("text") or sub.get("note") or sub.get("answer_text") or "").strip()
    if not text and isinstance(sub.get("raw_form_value"), dict):
        rf = sub["raw_form_value"]
        for tk in ("text", "note", "answer_text", "input", "reason"):
            tv = rf.get(tk)
            if isinstance(tv, str) and tv.strip():
                text = tv.strip()
                break
    return action_kind, selected_keys, text


def _resolved_summary_from_item(item: dict[str, Any]) -> dict[str, Any]:
    res = item.get("resolution") if isinstance(item.get("resolution"), dict) else {}
    status = str(item.get("status") or "")
    if status == "rejected":
        answer_text = format_decision_answer(
            item,
            approved=False,
            note=res.get("note"),
        )
    elif status in {"expired", "superseded"}:
        answer_text = str(res.get("note") or ("卡片已超时" if status == "expired" else "卡片已被替代"))
    else:
        answer_text = format_decision_answer(
            item,
            approved=True,
            choice=res.get("choice"),
            choices=res.get("choices"),
            answer_text=res.get("answer_text"),
            note=res.get("note"),
        )
    return {
        "answer_text": answer_text,
        "answered_by": str(res.get("actor") or "human"),
        "answered_at": _iso_time(res.get("decided_at") or item.get("updated_at")),
    }


def _authorize_operator(
    item: dict[str, Any],
    *,
    ext_uid: str,
    aliases: list[str],
) -> tuple[bool, str]:
    rc = item.get("reply_context") if isinstance(item.get("reply_context"), dict) else {}
    chat_type = str(rc.get("chat_type") or "").strip().lower()
    expected_owner = str(rc.get("open_id") or rc.get("sender_id") or "").strip()

    if chat_type == "p2p" and expected_owner and (not aliases or expected_owner not in aliases):
        return False, "私聊决策卡仅限原对话发起人操作"

    allowed = rc.get("allowed_operators") or rc.get("allowed_senders")
    if isinstance(allowed, list) and allowed:
        allowed_set = {str(x).strip() for x in allowed if str(x).strip()}
        if allowed_set and not (set(aliases) & allowed_set):
            raw_labels = rc.get("allowed_operator_labels")
            labels = (
                [str(x).strip() for x in raw_labels if str(x or "").strip()]
                if isinstance(raw_labels, list)
                else []
            )
            if labels:
                return False, f"仅限指定决策人（{'、'.join(labels)}）操作该决策卡"
            return False, "当前操作人不在允许决策名单内"

    if chat_type == "p2p" and not expected_owner and not ext_uid:
        return False, "缺少私聊操作人身份标识"

    return True, ""


def _validate_submission(
    item: dict[str, Any],
    *,
    selected_keys: list[str],
    text: str,
) -> tuple[bool, str]:
    action_type = str(item.get("action_type") or "single-choice").strip()
    options = [o for o in (item.get("options") or []) if isinstance(o, dict)]
    valid_keys = {str(o.get("key") or "").strip() for o in options if str(o.get("key") or "").strip()}

    for key in selected_keys:
        if valid_keys and key not in valid_keys:
            return False, f"非法选项 key：{key}"

    if action_type == "text-answer":
        if not text:
            return False, "文本回复卡必须填写非空答复内容"
        if selected_keys:
            return False, "文本回复卡不接受选项 key"
        return True, ""

    if action_type in {"single-choice", "binary"}:
        if not selected_keys:
            return False, "单选决策卡必须选择一个选项"
        if len(selected_keys) > 1:
            return False, "单选决策卡仅允许选择一个选项"
        return True, ""

    if action_type == "multi-choice":
        if not selected_keys:
            return False, "多选决策卡至少选择一个选项"
        return True, ""

    if action_type == "choice-and-text":
        if not selected_keys and not text:
            return False, "选填混合卡不能全空提交，请至少选择选项或输入文字"
        if len(selected_keys) > 1 and not item.get("multi"):
            # 若上游未显式标 multi，仍兼容多 key 仅当合法；此处放行多选以便表单兼容
            pass
        return True, ""

    if not selected_keys and not text:
        return False, "提交内容不能为空"
    return True, ""


async def _dispatch_wakeup(
    item: dict[str, Any],
    *,
    canonical_answer: str,
    fallback_conv_key: str = "",
    fallback_channel: str = "",
    fallback_ext_msg_id: str = "",
) -> bool:
    """非阻塞投递唤醒消息到原会话（PA ``enqueue_message`` 或工作台 ``send_to_session``）。"""
    conv_key = str(item.get("conv_key") or fallback_conv_key or "").strip()
    session_id = str(item.get("session_id") or "").strip()
    channel = str(item.get("channel") or fallback_channel or "channel").strip()
    ext_msg_id = str(item.get("external_message_id") or fallback_ext_msg_id or "").strip()

    if conv_key:
        try:
            from frago.server.services.primary_agent_service import PrimaryAgentService

            pa = PrimaryAgentService.get_instance()
            await pa.enqueue_message(
                {
                    "type": "user_message",
                    "msg_id": f"card_act_{uuid.uuid4().hex[:12]}",
                    "channel": channel,
                    "channel_message_id": ext_msg_id or item["proposal_id"],
                    "prompt": canonical_answer,
                    "reply_context": item.get("reply_context") or {},
                    "conv_key": conv_key,
                    "decision_proposal_id": item["proposal_id"],
                    "received_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
            )
            return True
        except Exception:
            logger.exception(
                "Failed to enqueue card action wakeup for conv_key=%s proposal=%s",
                conv_key,
                item["proposal_id"],
            )
            return False

    if session_id:
        try:
            from frago.server.routes.workbench import SendRequest, send_to_session

            await send_to_session(session_id, SendRequest(text=canonical_answer, wait=False))
            return True
        except Exception:
            logger.exception(
                "Failed to dispatch card action wakeup to session=%s proposal=%s",
                session_id,
                item["proposal_id"],
            )
            return False

    return False


async def patch_card_for_item(
    item: dict[str, Any],
    *,
    status: str,
    summary_text: str,
) -> dict[str, Any] | None:
    """调用渠道 notify_recipe(mode='patch_card') 异步刷新历史卡片为冻结态（非致命）。"""
    ext_id = str(item.get("external_message_id") or "").strip()
    channel = str(item.get("channel") or "").strip()
    if not ext_id or not channel or channel == "cli":
        return None

    try:
        from frago.recipes.runner import RecipeRunner
        from frago.server.services.task_lifecycle import TaskLifecycle

        notify_recipe, cfg_secret_profile = TaskLifecycle._resolve_channel_delivery(channel)
        if not notify_recipe:
            return None

        rc = item.get("reply_context") if isinstance(item.get("reply_context"), dict) else {}
        secret_profile = (
            str(rc.get("secret_profile") or "").strip()
            or (cfg_secret_profile or "").strip()
            or None
        )

        runner = RecipeRunner()
        params = {
            "mode": "patch_card",
            "message_id": ext_id,
            "status": status,
            "summary_text": summary_text,
            "title": str(item.get("title") or ""),
        }
        return await asyncio.to_thread(
            TaskLifecycle._invoke_runner,
            runner,
            notify_recipe,
            params=params,
            secret_profile=secret_profile,
        )
    except Exception:
        logger.warning(
            "patch_card failed (non-fatal) for proposal=%s channel=%s message_id=%s",
            item.get("proposal_id"),
            channel,
            ext_id,
            exc_info=True,
        )
        return None


def trigger_patch_card_for_items(
    items: list[dict[str, Any]],
    *,
    status: str,
    summary_text: str,
) -> None:
    """为一批带有 ``external_message_id`` 的渠道卡片调度异步 ``patch_card`` 冻结任务。"""
    eligible = [
        item
        for item in items
        if isinstance(item, dict)
        and str(item.get("external_message_id") or "").strip()
        and str(item.get("channel") or "").strip()
    ]
    if not eligible:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    for item in eligible:
        task = loop.create_task(
            patch_card_for_item(item, status=status, summary_text=summary_text)
        )
        _track_bg_task(task)


async def handle_card_action(
    payload: dict[str, Any],
    *,
    svc: DecisionInboxService | None = None,
    now: float | None = None,
) -> tuple[int, dict[str, Any]]:
    """统一处理渠道卡片回调动作，返回 ``(http_status, response_body)``。"""
    inbox_svc = svc if svc is not None else get_decision_inbox_service()
    ts = float(now if now is not None else time.time())

    proposal_id = str(
        payload.get("correlation_id") or payload.get("proposal_id") or ""
    ).strip()
    if not proposal_id:
        return 404, {
            "ok": False,
            "error_code": "CARD_NOT_FOUND",
            "status": "not_found",
            "toast": {"type": "error", "content": "缺少卡片标识（correlation_id）"},
        }

    ext_uid, aliases, display_name = _extract_operator(payload)
    ctx = _extract_context(payload)
    _action_kind, selected_keys, text = _extract_submission(payload)
    idempotency_key = str(payload.get("idempotency_key") or "").strip()
    payload_channel = str(payload.get("channel") or "").strip()

    try:
        item = inbox_svc.get(proposal_id, now=ts)
    except DecisionNotFoundError:
        return 404, {
            "ok": False,
            "error_code": "CARD_NOT_FOUND",
            "proposal_id": proposal_id,
            "correlation_id": proposal_id,
            "status": "not_found",
            "toast": {"type": "warning", "content": "决策卡不存在或已失效"},
        }

    # 1. 操作人权限校验（仅校验，绝不改动 pending 状态）
    allowed, forbid_msg = _authorize_operator(item, ext_uid=ext_uid, aliases=aliases)
    if not allowed:
        return 403, {
            "ok": False,
            "error_code": "FORBIDDEN_OPERATOR",
            "proposal_id": proposal_id,
            "correlation_id": proposal_id,
            "status": str(item.get("status") or "pending"),
            "toast": {"type": "error", "content": forbid_msg or "无权操作该决策卡"},
        }

    # 2. 幂等键重放检查（严禁重复唤醒原会话）
    if (
        idempotency_key
        and item.get("idempotency_key") == idempotency_key
        and item.get("status") == "resolved"
    ):
        summary = _resolved_summary_from_item(item)
        return 200, {
            "ok": True,
            "error_code": "IDEMPOTENT_REPLAY",
            "proposal_id": proposal_id,
            "correlation_id": proposal_id,
            "status": "answered",
            "canonical_answer": summary["answer_text"],
            "toast": {"type": "info", "content": "该操作已处理，无需重复提交"},
            "resolved_summary": summary,
            "dispatched": False,
        }

    # 3. 终态冲突校验（expired / superseded / resolved / rejected）
    cur_status = str(item.get("status") or "")
    if cur_status == "expired":
        return 409, {
            "ok": False,
            "error_code": "CARD_EXPIRED",
            "proposal_id": proposal_id,
            "correlation_id": proposal_id,
            "status": "expired",
            "toast": {"type": "warning", "content": "该决策卡已超时失效"},
            "resolved_summary": _resolved_summary_from_item(item),
        }
    if cur_status == "superseded":
        return 409, {
            "ok": False,
            "error_code": "CARD_SUPERSEDED",
            "proposal_id": proposal_id,
            "correlation_id": proposal_id,
            "status": "superseded",
            "toast": {"type": "warning", "content": "该决策卡已被新消息替代"},
            "resolved_summary": _resolved_summary_from_item(item),
        }
    if cur_status in {"resolved", "rejected"}:
        out_status = "answered" if cur_status == "resolved" else "rejected"
        return 409, {
            "ok": False,
            "error_code": "ALREADY_RESOLVED",
            "proposal_id": proposal_id,
            "correlation_id": proposal_id,
            "status": out_status,
            "toast": {"type": "warning", "content": "该决策卡已被其他终端处理"},
            "resolved_summary": _resolved_summary_from_item(item),
        }

    # 4. 提交载荷合法性校验（422）
    valid_sub, invalid_reason = _validate_submission(
        item, selected_keys=selected_keys, text=text
    )
    if not valid_sub:
        return 422, {
            "ok": False,
            "error_code": "INVALID_SUBMISSION",
            "proposal_id": proposal_id,
            "correlation_id": proposal_id,
            "status": cur_status,
            "toast": {"type": "error", "content": invalid_reason},
        }

    # 5. 原子状态跃迁 + 幂等落盘
    action_type = str(item.get("action_type") or "single-choice")
    choice_arg = selected_keys[0] if len(selected_keys) == 1 else None
    choices_arg = selected_keys if len(selected_keys) > 1 else None
    answer_text_arg = text if (action_type == "text-answer" or not selected_keys) else None
    note_arg = text if (selected_keys and text) else None

    try:
        updated, replayed = inbox_svc.resolve_idempotent(
            proposal_id,
            choice=choice_arg,
            choices=choices_arg,
            answer_text=answer_text_arg,
            note=note_arg,
            actor=display_name,
            idempotency_key=idempotency_key or None,
            now=ts,
        )
    except DecisionConflictError:
        latest = inbox_svc.store.get(proposal_id) or item
        latest_status = str(latest.get("status") or "")
        if latest_status == "expired":
            err_code, out_status, msg = "CARD_EXPIRED", "expired", "该决策卡已超时失效"
        elif latest_status == "superseded":
            err_code, out_status, msg = "CARD_SUPERSEDED", "superseded", "该决策卡已被新消息替代"
        else:
            err_code = "ALREADY_RESOLVED"
            out_status = "answered" if latest_status == "resolved" else "rejected"
            msg = "该决策卡已被其他终端处理"
        return 409, {
            "ok": False,
            "error_code": err_code,
            "proposal_id": proposal_id,
            "correlation_id": proposal_id,
            "status": out_status,
            "toast": {"type": "warning", "content": msg},
            "resolved_summary": _resolved_summary_from_item(latest),
        }
    except (InvalidDecisionTransitionError, DecisionNotFoundError) as exc:
        return 422, {
            "ok": False,
            "error_code": "INVALID_SUBMISSION",
            "proposal_id": proposal_id,
            "correlation_id": proposal_id,
            "status": cur_status,
            "toast": {"type": "error", "content": str(exc)},
        }

    if replayed:
        summary = _resolved_summary_from_item(updated)
        return 200, {
            "ok": True,
            "error_code": "IDEMPOTENT_REPLAY",
            "proposal_id": proposal_id,
            "correlation_id": proposal_id,
            "status": "answered",
            "canonical_answer": summary["answer_text"],
            "toast": {"type": "info", "content": "该操作已处理，无需重复提交"},
            "resolved_summary": summary,
            "dispatched": False,
        }

    canonical_answer = format_decision_answer(
        updated,
        approved=True,
        choice=choice_arg,
        choices=choices_arg,
        answer_text=answer_text_arg,
        note=note_arg,
    )

    # 6. 同会话其余挂起卡片置 superseded 并异步冻结
    superseded_others = inbox_svc.supersede_pending_for_conv(
        conv_key=updated.get("conv_key") or ctx.get("conv_key") or None,
        session_id=updated.get("session_id"),
        reason="同会话已有新决策回执，旧卡自动失效",
        actor="system",
        exclude_proposal_id=proposal_id,
        now=ts,
    )
    if superseded_others:
        trigger_patch_card_for_items(
            superseded_others,
            status="superseded",
            summary_text="同会话已有新决策回执，旧卡已失效",
        )

    # 7. 非阻塞唤醒目标会话 + 刷新 WebUI 决策收件箱
    dispatched = await _dispatch_wakeup(
        updated,
        canonical_answer=canonical_answer,
        fallback_conv_key=ctx.get("conv_key", ""),
        fallback_channel=payload_channel,
        fallback_ext_msg_id=ctx.get("external_message_id", ""),
    )
    with contextlib.suppress(Exception):
        from frago.server.websocket import broadcast_decision_inbox_update

        await broadcast_decision_inbox_update(None, action="resolve", proposal_id=proposal_id)

    summary = _resolved_summary_from_item(updated)
    toast_suffix = "、".join(selected_keys) if selected_keys else (text[:20] if text else "已确认")
    return 200, {
        "ok": True,
        "error_code": None,
        "proposal_id": proposal_id,
        "correlation_id": proposal_id,
        "status": "answered",
        "canonical_answer": canonical_answer,
        "toast": {"type": "success", "content": f"已提交决策 {toast_suffix}"},
        "resolved_summary": summary,
        "dispatched": dispatched,
    }
