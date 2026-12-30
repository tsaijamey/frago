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
import functools
import importlib.resources
import inspect
import logging
import re
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from frago.decision_inbox import (
    DecisionConflictError,
    DecisionInboxService,
    DecisionNotFoundError,
    InvalidDecisionTransitionError,
    build_outbound_decision_card,
    format_decision_answer,
    get_decision_inbox_service,
    parse_human_answer_text,
)
from frago.decision_inbox.feishu_card_builder import (
    build_decision_card_2_0,
    build_frozen_card_from_item,
    load_feishu_decision_card_limits,
)

logger = logging.getLogger(__name__)

_BACKGROUND_PATCH_TASKS: set[asyncio.Task[Any]] = set()
_AUTO_SELECT_LOOP_TASK: asyncio.Task[Any] | None = None


def _track_bg_task(task: asyncio.Task[Any]) -> None:
    _BACKGROUND_PATCH_TASKS.add(task)

    def _done(t: asyncio.Task[Any]) -> None:
        _BACKGROUND_PATCH_TASKS.discard(t)
        with contextlib.suppress(asyncio.CancelledError):
            exc = t.exception()
            if exc is not None:
                logger.warning("Background patch_card task failed: %s", exc)

    task.add_done_callback(_done)


_RAW_EXTERNAL_ID_RE = re.compile(
    r"^(?:ou_|on_|oc_|om_|cli_|u_[0-9a-zA-Z]{6,}|[0-9a-f]{16,})",
    re.IGNORECASE,
)
_INTERNAL_ACTOR_SENTINELS = frozenset(
    {"channel_user", "human", "system", "system_ttl", "unknown"}
)


def _is_raw_external_id(value: str | None) -> bool:
    s = str(value or "").strip()
    if not s:
        return True
    if s.lower() in _INTERNAL_ACTOR_SENTINELS:
        return True
    return bool(_RAW_EXTERNAL_ID_RE.match(s))


def _iso_time(ts: float | None) -> str:
    val = float(ts) if ts is not None else time.time()
    return datetime.fromtimestamp(val, tz=UTC).astimezone().isoformat(timespec="seconds")


def _extract_operator(payload: dict[str, Any]) -> tuple[str, list[str], str]:
    """解析操作人标识：兼容 ``external_user_id`` 与飞书 ``open_id`` / ``user_id``。

    仅保留显式提供的真实 ``display_name`` / ``name``，绝不把原始 ``ou_...`` 外部 ID 伪装成人类显示名。
    """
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
    raw_name = str(op.get("display_name") or op.get("name") or "").strip()
    display_name = "" if _is_raw_external_id(raw_name) else raw_name
    return ext_uid, aliases, display_name


def _resolve_operator_display_name(
    item: dict[str, Any],
    *,
    ext_uid: str,
    aliases: list[str],
    display_name: str,
) -> str:
    """解析面向人类展示的操作人真实姓名：指定人标签 -> 回调显式姓名 -> 会话 sender_name；拿不到时返回空串，绝不泄露 open_id。"""
    rc = item.get("reply_context") if isinstance(item.get("reply_context"), dict) else {}
    raw_ops = [
        str(x).strip()
        for x in (rc.get("allowed_operators") or rc.get("allowed_senders") or [])
        if str(x or "").strip()
    ]
    raw_labels = (
        [str(x).strip() for x in rc["allowed_operator_labels"]]
        if isinstance(rc.get("allowed_operator_labels"), list)
        else []
    )
    alias_set = set(aliases)
    if ext_uid:
        alias_set.add(ext_uid)
    for idx, op_id in enumerate(raw_ops):
        if op_id in alias_set and idx < len(raw_labels):
            lbl = raw_labels[idx]
            if lbl and not _is_raw_external_id(lbl):
                return lbl

    if display_name and not _is_raw_external_id(display_name):
        return display_name

    sender_name = str(rc.get("sender_name") or "").strip()
    if sender_name and not _is_raw_external_id(sender_name):
        chat_type = str(rc.get("chat_type") or "").strip().lower()
        rc_owner = str(rc.get("open_id") or rc.get("sender_id") or "").strip()
        if chat_type == "p2p" or (rc_owner and rc_owner in alias_set):
            return sender_name

    return ""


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
    raw_actor = str(res.get("actor") or "").strip()
    if "、" in raw_actor:
        clean_parts = [
            p.strip() for p in raw_actor.split("、")
            if p.strip() and not _is_raw_external_id(p)
        ]
        display_actor = "、".join(clean_parts)
    else:
        display_actor = "" if _is_raw_external_id(raw_actor) else raw_actor
    answered_by = display_actor or "human"
    return {
        "question": str(item.get("title") or "").strip(),
        "answer_text": answer_text,
        "answered_by": answered_by,
        "display_actor": display_actor,
        "answered_at": _iso_time(res.get("decided_at") or item.get("updated_at")),
    }


@functools.lru_cache(maxsize=1)
def _load_feishu_card_builders() -> tuple[
    Callable[[dict[str, Any], str], dict[str, Any]],
    Callable[..., dict[str, Any]],
]:
    """无副作用加载随包 ``feishu_send_message`` 的纯活卡与冻结卡构建器（单一真源）。"""
    recipe_file = importlib.resources.files(
        "frago.resources.recipes.atomic.system.feishu_send_message"
    ).joinpath("recipe.py")
    source = recipe_file.read_text(encoding="utf-8")
    ns: dict[str, Any] = {
        "__name__": "_frago_feishu_send_message_pure_helpers",
        "__file__": str(recipe_file),
        "_FRAGO_IMPORT_PURE_HELPERS": True,
    }
    exec(compile(source, str(recipe_file), "exec"), ns)  # noqa: S102
    live_builder = ns.get("build_decision_card_2_0")
    frozen_builder = ns.get("build_frozen_card_2_0")
    if not callable(live_builder) or not callable(frozen_builder):
        raise RuntimeError("feishu_send_message 缺少可调用的 build_decision_card_2_0 / build_frozen_card_2_0")
    return live_builder, frozen_builder


def _load_feishu_decision_card_builder() -> Callable[[dict[str, Any], str], dict[str, Any]]:
    return _load_feishu_card_builders()[0]


def _build_live_feishu_card(item: dict[str, Any]) -> dict[str, Any]:
    """基于决策收件箱最新条目原貌与会签进度，原地重绘可交互飞书 Card 2.0 活卡。"""
    outbound_card = build_outbound_decision_card(item)
    builder = _load_feishu_decision_card_builder()
    return builder(outbound_card, "")


def _build_frozen_feishu_card(
    item: dict[str, Any],
    *,
    status: str | None = None,
    summary_text: str = "",
) -> dict[str, Any]:
    """基于后端单一真源构建只读冻结态飞书 Card 2.0（满宽排版、绝不露出 open_id 与协议前缀）。"""
    _, frozen_builder = _load_feishu_card_builders()
    res = item.get("resolution") if isinstance(item.get("resolution"), dict) else {}
    effective_status = str(status or item.get("status") or "answered").strip().lower()
    if effective_status == "resolved":
        effective_status = "answered"

    summary = _resolved_summary_from_item(item)
    effective_summary_text = str(summary_text or "").strip() or summary["answer_text"]
    participants = res.get("participants") if isinstance(res.get("participants"), list) else None

    selected_label = ""
    selected_effect = ""
    note_text = str(res.get("note") or "").strip()
    if effective_status == "answered" and not participants:
        options_by_key = {
            str(o.get("key") or "").strip(): o
            for o in (item.get("options") or [])
            if isinstance(o, dict) and str(o.get("key") or "").strip()
        }
        raw_choices = res.get("choices") if isinstance(res.get("choices"), list) else []
        keys = [str(k).strip() for k in raw_choices if str(k or "").strip()]
        if not keys and res.get("choice"):
            keys = [str(res["choice"]).strip()]
        if keys and all(k in options_by_key for k in keys):
            if len(keys) == 1:
                opt = options_by_key[keys[0]]
                opt_lbl = str(opt.get("label") or "").strip()
                selected_label = f"{keys[0]} · {opt_lbl}" if opt_lbl and opt_lbl != keys[0] else keys[0]
                selected_effect = str(opt.get("effect") or "").strip()
            else:
                lbl_parts = []
                for k in keys:
                    opt = options_by_key[k]
                    opt_lbl = str(opt.get("label") or "").strip()
                    lbl_parts.append(f"{k} · {opt_lbl}" if opt_lbl and opt_lbl != k else k)
                selected_label = "、".join(lbl_parts)

    return frozen_builder(
        status=effective_status,
        summary_text=effective_summary_text,
        question=summary["question"],
        answered_by=summary["display_actor"],
        answered_at=summary["answered_at"],
        selected_label=selected_label,
        selected_effect=selected_effect,
        note=note_text,
        participants=participants,
    )


def _match_countersign_operator(
    rc: dict[str, Any],
    *,
    ext_uid: str,
    aliases: list[str],
    display_name: str,
) -> tuple[str, str]:
    """按 ``allowed_operators`` 与操作人别名交集匹配规范 ID 及显示名。"""
    raw_ops = [
        str(x).strip()
        for x in (rc.get("allowed_operators") or rc.get("allowed_senders") or [])
        if str(x or "").strip()
    ]
    raw_labels = (
        [str(x).strip() for x in rc["allowed_operator_labels"]]
        if isinstance(rc.get("allowed_operator_labels"), list)
        else []
    )
    alias_set = set(aliases)
    matched_id = ""
    matched_idx = -1
    for idx, op in enumerate(raw_ops):
        if op in alias_set:
            matched_id = op
            matched_idx = idx
            break
    if not matched_id:
        matched_id = ext_uid or (aliases[0] if aliases else "channel_user")

    label_from_rc = (
        raw_labels[matched_idx]
        if 0 <= matched_idx < len(raw_labels) and raw_labels[matched_idx]
        else ""
    )
    if label_from_rc and label_from_rc != matched_id:
        resolved_label = label_from_rc
    elif display_name and display_name != "channel_user":
        resolved_label = display_name
    else:
        resolved_label = label_from_rc or matched_id
    return matched_id, resolved_label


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
            res_dict = item.get("resolution") if isinstance(item.get("resolution"), dict) else {}
            wakeup_msg: dict[str, Any] = {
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
            decision_q = str(item.get("title") or "").strip()
            if decision_q:
                wakeup_msg["decision_question"] = decision_q
            decision_op = str(res_dict.get("actor") or "").strip()
            if decision_op and not _is_raw_external_id(decision_op):
                wakeup_msg["decision_operator"] = decision_op
            await pa.enqueue_message(wakeup_msg)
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


def _is_feishu_channel(channel: str | None) -> bool:
    clean = str(channel or "").strip().lower()
    if not clean:
        return False
    base = clean.split(":", 1)[0].strip()
    return base in {"feishu", "lark"} or base.startswith("feishu")


def _extract_raw_action_name(payload: dict[str, Any]) -> str:
    sub = payload.get("submission") if isinstance(payload.get("submission"), dict) else {}
    raw_val = sub.get("raw_value") if isinstance(sub.get("raw_value"), dict) else {}
    return str(
        raw_val.get("action")
        or sub.get("action")
        or sub.get("action_kind")
        or payload.get("action")
        or ""
    ).strip()


def resolve_conv_key_for_session(session_id: str) -> str | None:
    """经 SessionOntologyService 反查该 ``session_id`` 绑定的外部渠道 ``conv_key``（失败返回 None）。"""
    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        return None
    try:
        from frago.session.service import get_default_session_service

        onto_svc = get_default_session_service()
        for row in onto_svc.list_channel_conversations():
            if not isinstance(row, dict):
                continue
            if str(row.get("active_session_id") or "").strip() == clean_sid:
                ck = str(row.get("conv_key") or "").strip()
                if ck:
                    return ck
    except Exception:
        logger.debug("resolve_conv_key_for_session failed for sid=%s", clean_sid, exc_info=True)
    return None


async def patch_card_for_item(
    item: dict[str, Any],
    *,
    status: str,
    summary_text: str = "",
    card_json: dict[str, Any] | None = None,
    source_surface: str | None = None,
) -> dict[str, Any] | None:
    """调用渠道 notify_recipe(mode='patch_card') 异步刷新历史卡片（单一权威构建器，非致命）。"""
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

        from frago.channel_outbound_guard import resolve_channel_secret_profile

        rc = item.get("reply_context") if isinstance(item.get("reply_context"), dict) else {}
        explicit_prof = str(rc.get("secret_profile") or "").strip() or (cfg_secret_profile or "").strip() or None
        secret_profile, allow_default_slot = resolve_channel_secret_profile(
            channel,
            explicit_secret_profile=explicit_prof,
        )

        effective_card_json = card_json
        if effective_card_json is None and _is_feishu_channel(channel):
            effective_card_json = build_frozen_card_from_item(
                item,
                status=status,
                source_surface=source_surface,
                summary_text=summary_text,
            )

        runner = RecipeRunner()
        params: dict[str, Any] = {
            "mode": "patch_card",
            "message_id": ext_id,
            "status": status,
            "summary_text": summary_text,
            "title": str(item.get("title") or ""),
        }
        if isinstance(effective_card_json, dict) and effective_card_json:
            params["card_json"] = effective_card_json
        return await asyncio.to_thread(
            TaskLifecycle._invoke_runner,
            runner,
            notify_recipe,
            params=params,
            secret_profile=secret_profile,
            allow_default_secret_profile=allow_default_slot,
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
    summary_text: str = "",
    card_json: dict[str, Any] | None = None,
    source_surface: str | None = None,
) -> None:
    """为一批带有 ``external_message_id`` 的渠道卡片调度异步 ``patch_card`` 刷新/冻结任务。"""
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

    try:
        sig = inspect.signature(patch_card_for_item)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        has_var_kw = True

    for item in eligible:
        call_kwargs: dict[str, Any] = {
            "status": status,
            "summary_text": summary_text,
        }
        if has_var_kw or "card_json" in params:
            call_kwargs["card_json"] = card_json
        if has_var_kw or "source_surface" in params:
            call_kwargs["source_surface"] = source_surface
        task = loop.create_task(patch_card_for_item(item, **call_kwargs))
        _track_bg_task(task)


async def sync_external_cards_after_session_reply(
    session_id: str,
    *,
    text: str,
    is_decision_answer: bool = False,
    actor: str = "webui",
    svc: DecisionInboxService | None = None,
) -> dict[str, int]:
    """WebUI 会话页点卡或发送普通消息后，同步跃迁并冻结关联飞书旧卡（无挂起卡 O(1) 早退）。"""
    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        return {"resolved": 0, "superseded": 0}

    inbox_svc = svc if svc is not None else get_decision_inbox_service()
    conv_key = await asyncio.to_thread(resolve_conv_key_for_session, clean_sid)

    candidates: dict[str, dict[str, Any]] = {}
    if conv_key:
        for it in await asyncio.to_thread(
            inbox_svc.list_items, statuses=("pending", "snoozed"), conv_key=conv_key
        ):
            candidates[it["proposal_id"]] = it
    for it in await asyncio.to_thread(
        inbox_svc.list_items, statuses=("pending", "snoozed"), session_id=clean_sid
    ):
        candidates[it["proposal_id"]] = it

    if not candidates:
        return {"resolved": 0, "superseded": 0}

    resolved_count = 0
    rejected_count = 0
    superseded_items: list[dict[str, Any]] = []
    resolved_item: dict[str, Any] | None = None
    rejected_item: dict[str, Any] | None = None

    if is_decision_answer:
        # 选取最新一条活跃渠道决策卡，尝试解析【answer】选项（含驳回）并正式落盘
        channel_cards = sorted(
            [c for c in candidates.values() if c.get("source") == "channel_card"],
            key=lambda x: float(x.get("created_at") or 0.0),
            reverse=True,
        )
        target = channel_cards[0] if channel_cards else None
        if target is not None:
            parsed = parse_human_answer_text(
                text,
                options=target.get("options") or (),
                action_type=str(target.get("action_type") or "single-choice"),
            )
            if parsed is not None:
                if parsed.get("approved") is False:
                    try:
                        rejected_item = await asyncio.to_thread(
                            inbox_svc.reject,
                            target["proposal_id"],
                            note=parsed.get("note"),
                            actor=actor,
                        )
                        rejected_count = 1
                    except (
                        DecisionConflictError,
                        InvalidDecisionTransitionError,
                        DecisionNotFoundError,
                    ):
                        rejected_item = None
                else:
                    try:
                        resolved_item = await asyncio.to_thread(
                            inbox_svc.resolve,
                            target["proposal_id"],
                            choice=parsed.get("choice"),
                            choices=parsed.get("choices") or None,
                            answer_text=parsed.get("answer_text"),
                            note=parsed.get("note"),
                            actor=actor,
                        )
                        resolved_count = 1
                    except (
                        DecisionConflictError,
                        InvalidDecisionTransitionError,
                        DecisionNotFoundError,
                    ):
                        resolved_item = None

    if resolved_item is not None:
        trigger_patch_card_for_items(
            [resolved_item],
            status="answered",
            source_surface="webui",
        )
        superseded_items = await asyncio.to_thread(
            inbox_svc.supersede_pending_for_conv,
            conv_key=conv_key,
            session_id=clean_sid,
            reason="已在工作台完成决策，更早挂起旧卡自动失效",
            actor="system",
            exclude_proposal_id=resolved_item["proposal_id"],
        )
        if superseded_items:
            trigger_patch_card_for_items(
                superseded_items,
                status="superseded",
                source_surface="new_decision",
            )
    elif rejected_item is not None:
        trigger_patch_card_for_items(
            [rejected_item],
            status="rejected",
            source_surface="webui",
        )
        superseded_items = await asyncio.to_thread(
            inbox_svc.supersede_pending_for_conv,
            conv_key=conv_key,
            session_id=clean_sid,
            reason="已在工作台驳回同会话决策，更早挂起旧卡自动失效",
            actor="system",
            exclude_proposal_id=rejected_item["proposal_id"],
        )
        if superseded_items:
            trigger_patch_card_for_items(
                superseded_items,
                status="superseded",
                source_surface="new_decision",
            )
    else:
        # 普通续聊消息，或自由编辑后的【answer】无法命中选项 key → 安全降级为 superseded 冻结旧卡
        superseded_items = await asyncio.to_thread(
            inbox_svc.supersede_pending_for_conv,
            conv_key=conv_key,
            session_id=clean_sid,
            reason="已在工作台继续对话，本卡自动失效",
            actor="system",
        )
        if superseded_items:
            trigger_patch_card_for_items(
                superseded_items,
                status="superseded",
                source_surface="webui",
            )

    if resolved_count > 0 or rejected_count > 0 or superseded_items:
        with contextlib.suppress(Exception):
            from frago.server.websocket import broadcast_decision_inbox_update

            if resolved_count > 0:
                ws_action = "resolve"
                ws_pid = resolved_item["proposal_id"] if resolved_item is not None else None
            elif rejected_count > 0:
                ws_action = "reject"
                ws_pid = rejected_item["proposal_id"] if rejected_item is not None else None
            else:
                ws_action = "supersede"
                ws_pid = superseded_items[0]["proposal_id"]

            await broadcast_decision_inbox_update(
                None,
                action=ws_action,
                proposal_id=ws_pid,
                session_id=clean_sid,
            )

    result: dict[str, int] = {
        "resolved": resolved_count,
        "superseded": len(superseded_items),
    }
    if rejected_count > 0:
        result["rejected"] = rejected_count
    return result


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

    # 1b. 取消倒计时自动选分支（严禁误冻卡片：返回 status="pending" + 去倒计时活跃卡 card_override）
    raw_action = _extract_raw_action_name(payload)
    if raw_action == "cancel_auto_select":
        cur_st = str(item.get("status") or "")
        if cur_st in {"resolved", "rejected", "expired", "superseded"}:
            frozen_card = build_frozen_card_from_item(item)
            out_st = (
                "auto_selected"
                if cur_st == "resolved"
                and (
                    (item.get("resolution") or {}).get("mode") == "auto_select_countdown"
                    or item.get("auto_select_state") == "triggered"
                )
                else ("answered" if cur_st == "resolved" else cur_st)
            )
            return 409, {
                "ok": False,
                "error_code": "ALREADY_RESOLVED",
                "proposal_id": proposal_id,
                "correlation_id": proposal_id,
                "status": out_st,
                "toast": {"type": "warning", "content": "该决策卡已处理完成，无法再取消倒计时"},
                "resolved_summary": _resolved_summary_from_item(item),
                "card_override": frozen_card,
            }
        cancel_outcome, updated_item = inbox_svc.cancel_auto_select(
            proposal_id,
            actor=display_name,
            reason="human_cancelled",
            now=ts,
        )
        active_card = build_decision_card_2_0(
            build_outbound_decision_card(updated_item),
            now=ts,
        )
        if cancel_outcome == "cancelled":
            with contextlib.suppress(Exception):
                from frago.server.websocket import broadcast_decision_inbox_update

                await broadcast_decision_inbox_update(
                    None, action="cancel_auto_select", proposal_id=proposal_id
                )
            toast_msg = "已取消自动选择，卡片将保留等待你手动决定"
        else:
            toast_msg = "自动选择倒计时已关闭，请直接选择选项"
        return 200, {
            "ok": True,
            "error_code": None,
            "proposal_id": proposal_id,
            "correlation_id": proposal_id,
            "status": "pending",
            "auto_select_state": str(updated_item.get("auto_select_state") or "cancelled"),
            "toast": {"type": "info", "content": toast_msg},
            "card_override": active_card,
            "dispatched": False,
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
            "frozen_card": _build_frozen_feishu_card(item, status="answered"),
            "card_override": build_frozen_card_from_item(item, source_surface="feishu"),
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
            "frozen_card": _build_frozen_feishu_card(item, status="expired"),
            "card_override": build_frozen_card_from_item(item, status="expired"),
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
            "frozen_card": _build_frozen_feishu_card(item, status="superseded"),
            "card_override": build_frozen_card_from_item(item, status="superseded"),
        }
    if cur_status in {"resolved", "rejected"}:
        res_mode = str((item.get("resolution") or {}).get("mode") or "").strip().lower()
        out_status = (
            "auto_selected"
            if cur_status == "resolved" and res_mode == "auto_select_countdown"
            else ("answered" if cur_status == "resolved" else "rejected")
        )
        return 409, {
            "ok": False,
            "error_code": "ALREADY_RESOLVED",
            "proposal_id": proposal_id,
            "correlation_id": proposal_id,
            "status": out_status,
            "toast": {"type": "warning", "content": "该决策卡已被其他终端处理"},
            "resolved_summary": _resolved_summary_from_item(item),
            "frozen_card": _build_frozen_feishu_card(item, status=out_status),
            "card_override": build_frozen_card_from_item(item, status=out_status),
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

    # 4.5 全员会签模式（require_all=True 且指定名单非空）：逐人记录、原地刷新活卡、全员确认后统一结案
    rc = item.get("reply_context") if isinstance(item.get("reply_context"), dict) else {}
    allowed_ops = [
        str(x).strip()
        for x in (rc.get("allowed_operators") or rc.get("allowed_senders") or [])
        if str(x or "").strip()
    ]
    if bool(rc.get("require_all")) and allowed_ops:
        canonical_op_id, canonical_op_label = _match_countersign_operator(
            rc,
            ext_uid=ext_uid,
            aliases=aliases,
            display_name=display_name,
        )
        try:
            updated, already_signed, all_signed, progress = inbox_svc.submit_countersign(
                proposal_id,
                operator_id=canonical_op_id,
                operator_label=canonical_op_label,
                selected_keys=selected_keys,
                text=text,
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

        done_count = int(progress["confirmed_count"])
        total_count = int(progress["total"])

        if already_signed:
            live_card = _build_live_feishu_card(updated)
            return 200, {
                "ok": True,
                "error_code": "ALREADY_SIGNED",
                "proposal_id": proposal_id,
                "correlation_id": proposal_id,
                "status": "pending",
                "toast": {
                    "type": "info",
                    "content": f"你已完成确认，正在等待其余成员（{done_count}/{total_count}）",
                },
                "countersign_progress": progress,
                "updated_card": live_card,
                "dispatched": False,
            }

        if not all_signed:
            live_card = _build_live_feishu_card(updated)
            with contextlib.suppress(Exception):
                from frago.server.websocket import broadcast_decision_inbox_update

                await broadcast_decision_inbox_update(
                    None, action="countersign_progress", proposal_id=proposal_id
                )
            return 200, {
                "ok": True,
                "error_code": None,
                "proposal_id": proposal_id,
                "correlation_id": proposal_id,
                "status": "pending",
                "toast": {
                    "type": "success",
                    "content": f"已记录你的确认（{done_count}/{total_count}），等待其余成员确认",
                },
                "countersign_progress": progress,
                "updated_card": live_card,
                "dispatched": False,
            }

        # 最后一位成员完成会签：仅冻结本卡并触发唯一一次汇总唤醒；同会话其余挂起卡遵循渠道持久化策略
        # （飞书等外部渠道的多卡并行保持待决不被误洗，仅清理受 webui 线性策略约束的旧影子）
        summary = _resolved_summary_from_item(updated)
        canonical_answer = summary["answer_text"]
        trigger_patch_card_for_items(
            [updated],
            status="answered",
            summary_text=canonical_answer,
        )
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

        return 200, {
            "ok": True,
            "error_code": None,
            "proposal_id": proposal_id,
            "correlation_id": proposal_id,
            "status": "answered",
            "canonical_answer": canonical_answer,
            "toast": {
                "type": "success",
                "content": f"全员已确认（{total_count}/{total_count}），决策已落盘",
            },
            "resolved_summary": summary,
            "frozen_card": _build_frozen_feishu_card(updated, status="answered"),
            "countersign_progress": progress,
            "dispatched": dispatched,
        }

    # 5. 原子状态跃迁 + 幂等落盘
    action_type = str(item.get("action_type") or "single-choice")
    choice_arg = selected_keys[0] if len(selected_keys) == 1 else None
    choices_arg = selected_keys if len(selected_keys) > 1 else None
    answer_text_arg = text if (action_type == "text-answer" or not selected_keys) else None
    note_arg = text if (selected_keys and text) else None
    resolved_human_actor = _resolve_operator_display_name(
        item,
        ext_uid=ext_uid,
        aliases=aliases,
        display_name=display_name,
    )

    try:
        updated, replayed = inbox_svc.resolve_idempotent(
            proposal_id,
            choice=choice_arg,
            choices=choices_arg,
            answer_text=answer_text_arg,
            note=note_arg,
            actor=resolved_human_actor or "human",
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
            latest_mode = str((latest.get("resolution") or {}).get("mode") or "").strip().lower()
            out_status = (
                "auto_selected"
                if latest_status == "resolved"
                and (
                    latest_mode == "auto_select_countdown"
                    or latest.get("auto_select_state") == "triggered"
                )
                else ("answered" if latest_status == "resolved" else "rejected")
            )
            msg = "该决策卡已被其他终端处理"
        return 409, {
            "ok": False,
            "error_code": err_code,
            "proposal_id": proposal_id,
            "correlation_id": proposal_id,
            "status": out_status,
            "toast": {"type": "warning", "content": msg},
            "resolved_summary": _resolved_summary_from_item(latest),
            "card_override": build_frozen_card_from_item(latest, status=out_status),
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
            "frozen_card": _build_frozen_feishu_card(updated, status="answered"),
            "card_override": build_frozen_card_from_item(updated, source_surface="feishu"),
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

    # 6. 依渠道策略清理非持久化同会话旧条目（飞书等外部渠道多卡并行互不误伤）
    superseded_others = inbox_svc.supersede_pending_for_conv(
        conv_key=updated.get("conv_key") or ctx.get("conv_key") or None,
        session_id=updated.get("session_id"),
        reason="同会话已有新决策，本卡自动失效",
        actor="system",
        exclude_proposal_id=proposal_id,
        now=ts,
    )
    if superseded_others:
        trigger_patch_card_for_items(
            superseded_others,
            status="superseded",
            source_surface="new_decision",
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

        await broadcast_decision_inbox_update(
            None,
            action="resolve",
            proposal_id=proposal_id,
            session_id=updated.get("session_id"),
        )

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
        "frozen_card": _build_frozen_feishu_card(updated, status="answered"),
        "card_override": build_frozen_card_from_item(updated, source_surface="feishu"),
        "dispatched": dispatched,
    }


def _compute_countdown_milestones(
    total_seconds: int,
    base_milestones: tuple[int, ...],
) -> tuple[int, ...]:
    """按本体基线与总时长生成去重降序关键刷新节点（总时长超 300s 追加 300/180 节点，跳过紧邻总时长的冗余节点）。"""
    nodes = list(base_milestones)
    if total_seconds > 300:
        for extra in (300, 180):
            if extra not in nodes:
                nodes.append(extra)
    filtered = sorted({m for m in nodes if 0 < m <= total_seconds - 5}, reverse=True)
    return tuple(filtered)


def format_auto_select_wakeup_message(item: dict[str, Any], choice_key: str) -> str:
    """构造倒计时到期自动选唤醒消息：明示系系统自动采纳可逆推荐项、非人类亲手确认。"""
    base = format_decision_answer(item, approved=True, choice=choice_key)
    return (
        f"{base}\n\n"
        "（系统提示：本项系倒计时归零自动采纳的可逆推荐项，非人类亲手确认，"
        "后续遇不可逆操作仍须重新请示。）"
    )


async def run_auto_select_tick(
    *,
    svc: DecisionInboxService | None = None,
    now: float | None = None,
    patcher: Any | None = None,
    waker: Any | None = None,
) -> dict[str, int]:
    """执行一次可见倒计时自动选巡检：阶梯刷新提醒、跨重启超窗退让与到期原子触发。"""
    inbox_svc = svc if svc is not None else get_decision_inbox_service()
    ts = float(now if now is not None else time.time())
    patch_fn = patcher if patcher is not None else patch_card_for_item
    wake_fn = waker if waker is not None else _dispatch_wakeup

    caps = load_feishu_decision_card_limits()
    base_milestones = tuple(int(x) for x in caps["countdown_patch_milestones_seconds"])
    min_interval = float(caps["countdown_patch_min_interval_seconds"])

    stats = {"checked": 0, "patched": 0, "triggered": 0, "offline_cancelled": 0}
    armed_items = await asyncio.to_thread(inbox_svc.list_armed_auto_select)

    for item in armed_items:
        stats["checked"] += 1
        pid = item["proposal_id"]
        due_at = item.get("auto_select_at")
        if due_at is None:
            continue
        remaining = float(due_at) - ts

        if remaining <= 0:
            outcome, saved = await asyncio.to_thread(
                inbox_svc.trigger_auto_select_if_due, pid, now=ts
            )
            if outcome == "offline_cancelled" and saved is not None:
                stats["offline_cancelled"] += 1
                if saved.get("external_message_id") and _is_feishu_channel(saved.get("channel")):
                    active_card = build_decision_card_2_0(
                        build_outbound_decision_card(saved),
                        now=ts,
                    )
                    with contextlib.suppress(Exception):
                        await patch_fn(
                            saved,
                            status="pending",
                            card_json=active_card,
                        )
                with contextlib.suppress(Exception):
                    from frago.server.websocket import broadcast_decision_inbox_update

                    await broadcast_decision_inbox_update(
                        None, action="auto_select_cancelled", proposal_id=pid
                    )
            elif outcome == "triggered" and saved is not None:
                stats["triggered"] += 1
                chosen_key = str(
                    (saved.get("resolution") or {}).get("choice")
                    or saved.get("auto_select_option")
                    or saved.get("recommended")
                    or ""
                ).strip()
                # 1. 冻结同会话更早挂起旧卡
                superseded_others = await asyncio.to_thread(
                    inbox_svc.supersede_pending_for_conv,
                    conv_key=saved.get("conv_key"),
                    session_id=saved.get("session_id"),
                    reason="同会话已有新决策，本卡自动失效",
                    actor="system",
                    exclude_proposal_id=pid,
                    now=ts,
                )
                if superseded_others:
                    trigger_patch_card_for_items(
                        superseded_others,
                        status="superseded",
                        source_surface="new_decision",
                    )
                # 2. 原地冻结飞书本卡为青绿「已按倒计时自动选择」只读卡
                if saved.get("external_message_id") and _is_feishu_channel(saved.get("channel")):
                    frozen_card = build_frozen_card_from_item(saved, status="auto_selected")
                    with contextlib.suppress(Exception):
                        await patch_fn(
                            saved,
                            status="auto_selected",
                            card_json=frozen_card,
                        )
                # 3. 唤醒原对话会话（明示系倒计时自动采纳，非人类亲手确认）
                wakeup_text = format_auto_select_wakeup_message(saved, chosen_key)
                with contextlib.suppress(Exception):
                    await wake_fn(saved, canonical_answer=wakeup_text)
                # 4. 实时广播 WebUI 决策收件箱状态更新
                with contextlib.suppress(Exception):
                    from frago.server.websocket import broadcast_decision_inbox_update

                    await broadcast_decision_inbox_update(
                        None, action="auto_select_triggered", proposal_id=pid
                    )
            continue

        # 尚未到期：检查是否跨过飞书关键刷新节点（限频/失败非致命跳过，绝不阻断到期触发）
        if not item.get("external_message_id") or not _is_feishu_channel(item.get("channel")):
            continue
        total_sec = int(item.get("auto_select_seconds") or 0)
        if total_sec <= 0:
            continue
        milestones = _compute_countdown_milestones(total_sec, base_milestones)
        if not milestones:
            continue
        created_ts = float(item.get("created_at") or (float(due_at) - total_sec))
        last_patched = item.get("auto_select_last_patched_at")
        anchor_ts = float(last_patched) if last_patched is not None else created_ts
        if (ts - anchor_ts) < min_interval:
            continue
        prev_remaining = float(due_at) - anchor_ts
        crossed = [m for m in milestones if remaining <= m < prev_remaining]
        if not crossed:
            continue

        refreshed_card = build_decision_card_2_0(
            build_outbound_decision_card(item),
            now=ts,
        )
        try:
            await patch_fn(item, status="pending", card_json=refreshed_card)
            await asyncio.to_thread(inbox_svc.record_auto_select_patched, pid, ts)
            stats["patched"] += 1
        except Exception:
            logger.debug(
                "Countdown milestone patch skipped (non-fatal) for proposal=%s",
                pid,
                exc_info=True,
            )

    return stats


def start_auto_select_loop(interval_s: float = 2.0) -> asyncio.Task[Any]:
    """启动服务端常驻决策倒计时自动选后台循环（幂等）。"""
    global _AUTO_SELECT_LOOP_TASK
    if _AUTO_SELECT_LOOP_TASK is not None and not _AUTO_SELECT_LOOP_TASK.done():
        return _AUTO_SELECT_LOOP_TASK

    async def _loop() -> None:
        while True:
            try:
                await run_auto_select_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("decision_auto_select_loop tick failed", exc_info=True)
            await asyncio.sleep(interval_s)

    _AUTO_SELECT_LOOP_TASK = asyncio.create_task(_loop(), name="decision-auto-select-loop")
    return _AUTO_SELECT_LOOP_TASK


async def stop_auto_select_loop() -> None:
    """优雅停止服务端常驻决策倒计时自动选后台循环。"""
    global _AUTO_SELECT_LOOP_TASK
    task = _AUTO_SELECT_LOOP_TASK
    _AUTO_SELECT_LOOP_TASK = None
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
