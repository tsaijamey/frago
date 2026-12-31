"""统一决策收件箱 REST API（``/api/workbench/decisions``）。

双源聚合唯一真源：
1. ``source="schedule"``：读取 :class:`DecisionInboxService` 管理的异步提案（``~/.frago/decision-inbox/``）；
2. ``source="session"``：同源复用 :func:`workbench.collect_workbench_session_rows` 中处于
   「Waiting decision」（``need_decision=True`` 且非运行中/错误/待回传）的今日在线会话，
   与 ``SessionRail`` 的「待决 (decision)」计数严格一致，绝不另算第二套会话计数器。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from frago.decision_inbox import (
    DecisionConflictError,
    DecisionInboxError,
    DecisionNotFoundError,
    InvalidDecisionTransitionError,
    UndoNotAllowedError,
    build_outbound_decision_card,
    extract_decision_card_detail as extract_decision_card_detail,
    format_decision_answer,
    get_decision_inbox_service,
)
from frago.decision_inbox.feishu_card_builder import build_decision_card_2_0
from frago.ontology import (
    DECISION_SESSION_WINDOW_DAYS,
    DECISION_SESSION_WINDOW_MS,
    DECISION_TAIL_SCAN_LIMIT,
    ProjectionValidationError,
    channel_auto_supersedes_decision_cards,
    project_decision_inbox_queue,
)
from frago.server.routes.workbench import (
    SendRequest,
    collect_workbench_session_rows,
    send_to_session,
)
from frago.server.services import workbench_today
from frago.server.services.channel_card_coordinator import (
    _dispatch_wakeup,
    resolve_conv_key_for_session,
    trigger_patch_card_for_items,
)
from frago.server.websocket import broadcast_decision_inbox_update
from frago.session import record_reader

router = APIRouter()

_DEFAULT_SESSION_WINDOW_DAYS = float(DECISION_SESSION_WINDOW_DAYS)
_TODAY_WINDOW_MS = DECISION_SESSION_WINDOW_MS
_SESSION_PREFIX = "session:"


async def _emit_decision_inbox_update(
    counts: dict[str, int] | None = None,
    *,
    action: str = "refresh",
    proposal_id: str | None = None,
    session_id: str | None = None,
) -> None:
    """兼容式广播决策收件箱更新事件（支持旧 3 参 stub 与新 4 参带 session_id 广播）。"""
    fn = broadcast_decision_inbox_update
    try:
        sig = inspect.signature(fn)
        accepts_sid = "session_id" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_sid = False
    if accepts_sid:
        await fn(counts, action=action, proposal_id=proposal_id, session_id=session_id)
    else:
        await fn(counts, action=action, proposal_id=proposal_id)


class ResolveDecisionBody(BaseModel):
    choice: str | None = None
    choices: list[str] | None = None
    answer_text: str | None = None
    note: str | None = None
    actor: str = "human"
    idempotency_key: str | None = None


class RejectDecisionBody(BaseModel):
    note: str | None = None
    actor: str = "human"


class TransitionDecisionBody(BaseModel):
    actor: str = "human"


def _is_clone_row(row: dict[str, Any]) -> bool:
    rel = row.get("relation")
    rel_kind = rel.get("kind") if isinstance(rel, dict) else None
    clone_depth = row.get("clone_depth")
    return rel_kind == "clone" or (isinstance(clone_depth, int) and clone_depth >= 1)


def _is_session_waiting(row: dict[str, Any]) -> bool:
    """与前端 ``sessionLifecycleOf`` 保持 1:1 等价的在线等待判定。

    严格遵守优先级层级：
    ``Tier 1（运行中 / 子任务在跑）> 异常中断与错误（tool_aborted / error）> Tier 2（待拍板 need_decision）> Tier 3（异步回调排队 callback_queued）``。
    同岗分身（``clone``）视同可进会话的人类交互面，不因底层 ``origin='worker'`` 误排除。
    """
    origin = str(row.get("origin") or "")
    if bool(row.get("local_ops")) or origin == "schedule":
        return False
    if origin == "worker" and not _is_clone_row(row):
        return False
    status = str(row.get("status") or "")
    onto_state = str(row.get("lifecycle_state") or "").lower()
    tool_aborted = bool(row.get("tool_aborted"))
    if (
        status == "running"
        or bool(row.get("has_running_worker"))
        or int(row.get("running_worker_count") or 0) > 0
        or int(row.get("running_collab_count") or 0) > 0
        or int(row.get("running_dispatch_count") or 0) > 0
        or (
            onto_state in {"running", "queued"}
            and status not in {"done", "idle", "error"}
            and not tool_aborted
        )
    ):
        return False
    if tool_aborted:
        return False
    if status == "error" or (onto_state == "error" and status not in {"done", "idle"}):
        return False
    return bool(row.get("need_decision"))


def _dedupe_session_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """与前端 ``dedupeSessions`` 保持一致，按 ``session_id`` 保留首条记录。"""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        sid = str(row.get("session_id") or "")
        if not sid or sid in seen:
            continue
        seen.add(sid)
        out.append(row)
    return out


def _is_scheduled_row(row: dict[str, Any]) -> bool:
    """与前端 ``SessionRail.isScheduledSession`` 保持一致（local_ops 或 origin === 'schedule'）。"""
    return bool(row.get("local_ops")) or str(row.get("origin") or "") == "schedule"


def _expand_picked_group_ids(rows: list[dict[str, Any]]) -> set[str]:
    """与前端 ``expandSessionGroupIds(sessions, pickedToday)`` 对齐：将今日捡回会话扩成家族整组。"""
    try:
        picked = workbench_today.list_picked()
    except Exception:  # noqa: BLE001
        return set()
    seeds = [str(sid) for sid in picked if str(sid).strip()]
    if not seeds:
        return set()

    by_id: dict[str, dict[str, Any]] = {}
    parent_of: dict[str, str | None] = {}
    kids_of: dict[str, list[str]] = {}
    for row in rows:
        sid = str(row.get("session_id") or "")
        if not sid:
            continue
        by_id[sid] = row
        pid = row.get("parent_session_id")
        parent_of[sid] = str(pid) if pid else None
        if pid:
            kids_of.setdefault(str(pid), []).append(sid)

    out: set[str] = set()
    visited_roots: set[str] = set()
    for seed in seeds:
        out.add(seed)
        if seed not in by_id:
            continue
        cur = seed
        guard: set[str] = set()
        while parent_of.get(cur) and parent_of[cur] in by_id and cur not in guard:
            guard.add(cur)
            cur = str(parent_of[cur])
        if cur in visited_roots:
            continue
        visited_roots.add(cur)
        stack = [cur]
        seen_sub: set[str] = set()
        while stack:
            node = stack.pop()
            if node in seen_sub:
                continue
            seen_sub.add(node)
            out.add(node)
            for child in kids_of.get(node, ()):
                if child not in seen_sub:
                    stack.append(child)
    return out


def _is_flat_worker_row(row: dict[str, Any] | None) -> bool:
    """判断行是否属于平铺 worker（与前端 ``withinToday.isFlatWorker`` 1:1 等价）。"""
    if not isinstance(row, dict):
        return False
    if str(row.get("origin") or "") != "worker":
        return False
    rel = row.get("relation")
    rel_kind = rel.get("kind") if isinstance(rel, dict) else None
    if rel_kind in {"branch", "handoff", "clone"}:
        return False
    clone_depth = row.get("clone_depth")
    return not (isinstance(clone_depth, int) and clone_depth >= 1)


def _in_today_base(
    row: dict[str, Any],
    *,
    floor_ms: int,
    scheduled_ids: set[str],
    picked_group_ids: set[str],
) -> bool:
    """前端 ``withinToday`` 基础保留集合：今日捡回、24h 内回复、24h 内新建、或 24h 内运行中（不盲回退 ``last_active_at``）。"""
    if _is_scheduled_row(row):
        return False
    parent_id = row.get("parent_session_id")
    if parent_id and str(parent_id) in scheduled_ids:
        return False
    sid = str(row.get("session_id") or "")
    if sid in picked_group_ids:
        return True
    last_reply = row.get("last_reply_at")
    created_at = row.get("created_at")
    last_active = row.get("last_active_at")
    replied_today = last_reply is not None and int(last_reply) >= floor_ms
    born_today = last_reply is None and created_at is not None and int(created_at) >= floor_ms
    running_today = (
        str(row.get("status") or "") == "running"
        and last_active is not None
        and int(last_active) >= floor_ms
    )
    return replied_today or born_today or running_today


def _compute_today_host_anchor_ids(
    rows: list[dict[str, Any]],
    *,
    floor_ms: int,
    scheduled_ids: set[str],
    picked_group_ids: set[str],
) -> set[str]:
    """与前端 ``withinToday`` ``hostAnchorIds`` 对齐：为 24h 内活跃的平铺 worker 保留最小非平铺宿主锚点。"""
    by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        sid = str(row.get("session_id") or "")
        if sid:
            by_id[sid] = row
    base_keep_ids = {
        sid
        for sid, row in by_id.items()
        if _in_today_base(
            row,
            floor_ms=floor_ms,
            scheduled_ids=scheduled_ids,
            picked_group_ids=picked_group_ids,
        )
    }
    host_anchor_ids: set[str] = set()
    for sid in base_keep_ids:
        row = by_id.get(sid)
        if not _is_flat_worker_row(row):
            continue
        cur = row.get("parent_session_id") if row else None
        seen: set[str] = {sid}
        anchor_id: str | None = None
        while cur and str(cur) not in seen:
            cur_s = str(cur)
            seen.add(cur_s)
            node = by_id.get(cur_s)
            if node is None:
                break
            if not _is_flat_worker_row(node):
                anchor_id = cur_s
                break
            cur = node.get("parent_session_id")
        if not anchor_id and row:
            host_sid = str(row.get("host_session_id") or "").strip()
            if host_sid and host_sid != sid:
                host_node = by_id.get(host_sid)
                if host_node is not None and not _is_flat_worker_row(host_node):
                    anchor_id = host_sid
        if anchor_id and anchor_id not in base_keep_ids:
            anchor = by_id.get(anchor_id)
            if anchor is not None and not _is_scheduled_row(anchor):
                host_anchor_ids.add(anchor_id)
    return host_anchor_ids


def _in_today_window(
    row: dict[str, Any],
    *,
    floor_ms: int,
    scheduled_ids: set[str],
    picked_group_ids: set[str],
    host_anchor_ids: set[str] | None = None,
) -> bool:
    """与前端 ``useWorkbenchSessions.withinToday`` 及 ``SessionRail`` ``decision`` 口径严格对齐：
    1. 严格排除定时任务 / 本机管理会话（含其子会话），避免混入 ``source='session'``；
    2. 无条件保留今日捡回家族整组（``picked_group_ids``）与活跃平铺 worker 的最小非平铺宿主锚点（``host_anchor_ids``）；
    3. 滚动 24 小时窗口判定 ``repliedToday`` / ``bornToday`` / ``runningToday``，空回复时绝不盲回退 ``last_active_at``。
    """
    if _is_scheduled_row(row):
        return False
    parent_id = row.get("parent_session_id")
    if parent_id and str(parent_id) in scheduled_ids:
        return False
    sid = str(row.get("session_id") or "")
    if host_anchor_ids and sid in host_anchor_ids:
        return True
    if bool(row.get("alive")):
        return True
    return _in_today_base(
        row,
        floor_ms=floor_ms,
        scheduled_ids=scheduled_ids,
        picked_group_ids=picked_group_ids,
    )


def _extract_session_card_sync(session_id: str) -> dict[str, Any] | None:
    """同步读取最近记录中末轮未作答的交互决策卡合并摘要；若已被回答或无卡则返回 None。

    统一采用本体常量 ``DECISION_TAIL_SCAN_LIMIT``（200 条）深度，并按物理序合并单会话末轮
    多张未答卡为 1 条，锚定最早一张未答卡的真实落盘发起时间 ``card_created_at`` 与记录 ID。
    """
    try:
        from frago.server.services import workbench_queue

        recs = record_reader.read_records(
            session_id, limit=DECISION_TAIL_SCAN_LIMIT, tail=True
        )
    except Exception:  # noqa: BLE001
        return None
    return workbench_queue.extract_trailing_unanswered_card_summary(recs)


def _to_epoch_sec(raw_ts: Any, fallback_sec: float) -> float:
    if raw_ts is None:
        return fallback_sec
    val = float(raw_ts)
    if val > 1e11:
        val = val / 1000.0
    return val


def _synthesize_session_item(
    row: dict[str, Any],
    card_detail: dict[str, Any] | None,
    *,
    snoozed_record: dict[str, Any] | None,
    channel_card_record: dict[str, Any] | None = None,
    now_sec: float,
    channel_cards: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    sid = str(row["session_id"])
    title = (
        (card_detail or {}).get("question")
        or str(row.get("title") or "").strip()
        or sid
    )
    why = str((card_detail or {}).get("why") or "").strip()
    options = list((card_detail or {}).get("options") or [])
    recommended = (card_detail or {}).get("recommended")
    if recommended is None and options:
        recommended = next((o["key"] for o in options if o.get("recommended")), None)
    irreversible = any(opt.get("reversible") is False for opt in options)
    action_type = str((card_detail or {}).get("action_type") or "text-answer")
    if action_type == "choice-and-text":
        action_type = "single-choice" if options else "text-answer"

    # 卡片真实发起时间优先取最早未答卡记录自身落盘时间戳，严禁因后续补充文本/日志刷新会话活跃时间而漂移
    raw_card_ts = (card_detail or {}).get("card_created_at")
    pending_ch_cards = [
        c for c in (channel_cards or ()) if str(c.get("status") or "") == "pending"
    ]
    if raw_card_ts is not None:
        card_created_sec = _to_epoch_sec(raw_card_ts, now_sec)
    elif pending_ch_cards:
        card_created_sec = min(
            _to_epoch_sec(c.get("created_at"), now_sec) for c in pending_ch_cards
        )
    else:
        card_created_sec = _to_epoch_sec(
            row.get("last_reply_at") or row.get("last_active_at") or row.get("created_at"),
            now_sec,
        )

    card_record_id = (card_detail or {}).get("card_record_id")
    raw_card_ids = (card_detail or {}).get("card_record_ids")
    card_record_ids = (
        [str(x) for x in raw_card_ids if str(x).strip()]
        if isinstance(raw_card_ids, list)
        else ([str(card_record_id)] if card_record_id else [])
    )
    pending_card_count = max(
        int((card_detail or {}).get("pending_card_count") or 1),
        len(pending_ch_cards) if pending_ch_cards else 1,
    )

    digest = str(row.get("digest_done") or "").strip()
    summary = why or digest or title
    risk = "high" if irreversible else "medium"
    risk_label = "高危不可逆" if irreversible else "阻塞主线程"
    # 若在线影子记录或全部关联渠道卡处于 snoozed，沿用 snoozed 状态
    if snoozed_record is not None:
        status = str(snoozed_record["status"])
    elif channel_cards and all(str(c.get("status") or "") == "snoozed" for c in channel_cards):
        status = "snoozed"
    else:
        status = "pending"

    first_ch = (channel_cards or [None])[0]
    conv_key = row.get("channel_conv_key") or (first_ch.get("conv_key") if first_ch else None)
    channel = first_ch.get("channel") if first_ch else None
    channel_proposal_ids = [
        str(c["proposal_id"]) for c in (channel_cards or ()) if c.get("proposal_id")
    ]
    countdown_src = channel_card_record or first_ch or snoozed_record or {}

    item: dict[str, Any] = {
        "proposal_id": f"{_SESSION_PREFIX}{sid}",
        "dedup_key": f"{_SESSION_PREFIX}{sid}",
        "source": "session",
        "source_label": "在线等待",
        "action_type": action_type,
        "risk": risk,
        "risk_label": risk_label,
        "irreversible": irreversible,
        "title": title,
        "summary": summary,
        "why": why,
        "skip_reason": (
            f"在线会话调用交互决策卡（{action_type}），等待主理人确认。"
            if card_detail
            else "在线会话当前处于待决策状态，等待主理人回复。"
        ),
        "impact_scope": f"在线会话 · {row.get('title') or sid}",
        "evidence": digest or title,
        "options": options,
        "recommended": recommended,
        "selected_opt": recommended or (options[0]["key"] if options else None),
        "draft": (card_detail or {}).get("draft"),
        "suggestion": ((card_detail or {}).get("suggestions") or [None])[0],
        "session_id": sid,
        "session_title": row.get("title") or sid,
        "schedule_id": None,
        "schedule_name": f"在线对话 · {row.get('title') or sid}",
        "employee_id": row.get("employee_id"),
        "employee_name": row.get("employee_title") or row.get("employee_id") or "会话主控",
        "employee_color": row.get("employee_color") or "amber",
        "employee_avatar": row.get("employee_avatar"),
        "work_source": row.get("work_source"),
        "channel_label": row.get("channel_label"),
        "conv_key": conv_key,
        "channel": channel,
        "status": status,
        "ttl_hours": None,
        "created_at": card_created_sec,
        "card_created_at": card_created_sec,
        "card_record_id": str(card_record_id) if card_record_id else None,
        "card_record_ids": card_record_ids,
        "pending_card_count": pending_card_count,
        "is_navigable_session": True,
        "updated_at": float(snoozed_record["updated_at"]) if snoozed_record else card_created_sec,
        "last_seen_at": card_created_sec,
        "expires_at": None,
        "occurrence_count": pending_card_count,
        "last_reversible_from_state": (
            snoozed_record.get("last_reversible_from_state") if snoozed_record else None
        ),
        "auto_select_state": str(countdown_src.get("auto_select_state") or "none"),
        "auto_select_option": countdown_src.get("auto_select_option"),
        "auto_select_seconds": countdown_src.get("auto_select_seconds"),
        "auto_select_at": countdown_src.get("auto_select_at"),
        "resolution": None,
    }
    if channel_proposal_ids:
        item["channel_proposal_ids"] = channel_proposal_ids
    return item


def _enrich_persisted_item(
    item: dict[str, Any],
    *,
    is_navigable_session: bool,
    pending_card_count: int = 1,
    card_created_at: float | None = None,
    row: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """为持久化条目（schedule / channel_card）补齐本体投影标准字段。"""
    base_created = float(
        card_created_at
        if card_created_at is not None
        else (item.get("created_at") or item.get("updated_at") or 0.0)
    )
    enriched = {
        **item,
        "created_at": base_created,
        "card_created_at": base_created,
        "card_record_id": item.get("card_record_id"),
        "pending_card_count": max(1, int(pending_card_count)),
        "is_navigable_session": bool(is_navigable_session),
    }
    if row is not None:
        if not enriched.get("session_title") and row.get("title"):
            enriched["session_title"] = row.get("title")
        if not enriched.get("employee_id") and row.get("employee_id"):
            enriched["employee_id"] = row.get("employee_id")
        if not enriched.get("employee_name"):
            enriched["employee_name"] = (
                row.get("employee_title") or row.get("employee_id") or "会话主控"
            )
        if not enriched.get("employee_color") and row.get("employee_color"):
            enriched["employee_color"] = row.get("employee_color")
        if "employee_avatar" not in enriched or enriched.get("employee_avatar") is None:
            enriched["employee_avatar"] = row.get("employee_avatar")
        if "work_source" not in enriched:
            enriched["work_source"] = row.get("work_source")
        if "channel_label" not in enriched:
            enriched["channel_label"] = row.get("channel_label")
    else:
        enriched.setdefault("employee_avatar", None)
    return enriched


async def _fetch_session_rows_for_decisions(*, window_hours: float) -> list[dict[str, Any]]:
    """兼容调用 ``collect_workbench_session_rows``：支持向生产函数下推 ``window_hours``，也兼容零参单测 stub。"""
    fn = collect_workbench_session_rows
    try:
        sig = inspect.signature(fn)
        accepts_window = "window_hours" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_window = False
    if accepts_window:
        return _dedupe_session_rows(await fn(window_hours=window_hours))
    return _dedupe_session_rows(await fn())


async def _collect_all_items(*, window_days: float | None = None) -> list[dict[str, Any]]:
    svc = get_decision_inbox_service()
    now_sec = time.time()
    effective_window_days = (
        float(window_days)
        if window_days is not None and float(window_days) > 0
        else _DEFAULT_SESSION_WINDOW_DAYS
    )
    window_hours = effective_window_days * 24.0
    window_ms = int(window_hours * 3600.0 * 1000.0)

    persisted_items = svc.list_items(
        statuses=("pending", "snoozed", "resolved", "rejected", "expired", "superseded"),
        now=now_sec,
    )

    rows = await _fetch_session_rows_for_decisions(window_hours=window_hours)
    row_by_sid: dict[str, dict[str, Any]] = {
        str(r["session_id"]): r for r in rows if str(r.get("session_id") or "").strip()
    }
    sid_by_conv_key: dict[str, str] = {}
    for r in rows:
        ck = str(r.get("channel_conv_key") or "").strip()
        sid = str(r.get("session_id") or "").strip()
        if ck and sid and ck not in sid_by_conv_key:
            sid_by_conv_key[ck] = sid

    # 分流持久化条目：
    # 1) source="session" 仅作在线会话搁置状态影子，不单独输出；
    # 2) source="channel_card" 活跃项按 session_id（回退 conv_key）归组，与在线会话严格按会话去重；
    # 3) source="schedule" 定时异步提案标记 is_navigable_session=False，保持既有统一收件箱可见性。
    snoozed_by_session: dict[str, dict[str, Any]] = {}
    active_channel_cards_by_sid: dict[str, list[dict[str, Any]]] = {}
    orphan_channel_cards_by_conv: dict[str, list[dict[str, Any]]] = {}
    channel_card_by_session: dict[str, dict[str, Any]] = {}
    items: list[dict[str, Any]] = []

    for item in persisted_items:
        dk = str(item.get("dedup_key") or "")
        src = str(item.get("source") or "")
        st = str(item.get("status") or "")
        if src == "session" and dk.startswith(_SESSION_PREFIX):
            sid = dk[len(_SESSION_PREFIX) :]
            if st in {"pending", "snoozed"}:
                snoozed_by_session[sid] = item
            continue
        if src == "channel_card":
            if st not in {"pending", "snoozed"}:
                items.append(_enrich_persisted_item(item, is_navigable_session=False))
                continue
            resolved_sid = str(item.get("session_id") or "").strip()
            conv_key = str(item.get("conv_key") or "").strip()
            if not resolved_sid and conv_key:
                resolved_sid = sid_by_conv_key.get(conv_key, "")
            if resolved_sid:
                normalized_card = (
                    {**item, "session_id": resolved_sid}
                    if item.get("session_id") != resolved_sid
                    else item
                )
                active_channel_cards_by_sid.setdefault(resolved_sid, []).append(normalized_card)
                prev_cc = channel_card_by_session.get(resolved_sid)
                if prev_cc is None or float(normalized_card.get("created_at") or 0.0) > float(
                    prev_cc.get("created_at") or 0.0
                ):
                    channel_card_by_session[resolved_sid] = normalized_card
            else:
                group_key = conv_key or str(item["proposal_id"])
                orphan_channel_cards_by_conv.setdefault(group_key, []).append(item)
            continue
        items.append(_enrich_persisted_item(item, is_navigable_session=False))

    picked_group_ids = _expand_picked_group_ids(rows)
    scheduled_ids = {str(r["session_id"]) for r in rows if _is_scheduled_row(r)}
    floor_ms = int((now_sec * 1000) - window_ms)
    host_anchor_ids = _compute_today_host_anchor_ids(
        rows,
        floor_ms=floor_ms,
        scheduled_ids=scheduled_ids,
        picked_group_ids=picked_group_ids,
    )
    waiting_rows = [
        r
        for r in rows
        if _in_today_window(
            r,
            floor_ms=floor_ms,
            scheduled_ids=scheduled_ids,
            picked_group_ids=picked_group_ids,
            host_anchor_ids=host_anchor_ids,
        )
        and _is_session_waiting(r)
    ]
    waiting_by_sid = {str(r["session_id"]): r for r in waiting_rows}

    # 清理跨轮次滞留的在线会话影子记录（经由 DecisionInboxService.supersede 本体跃迁）：
    # 1) 会话已脱离 waiting（如直接在原会话回复）；
    # 2) 或同一会话产生了晚于影子更新时间的新回复轮次。
    for sid, shadow in list(snoozed_by_session.items()):
        waiting_row = waiting_by_sid.get(sid)
        stale_reason: str | None = None
        if waiting_row is None:
            stale_reason = "在线会话已脱离待决状态，原搁置记录自动失效"
        else:
            latest_reply_sec = _to_epoch_sec(waiting_row.get("last_reply_at"), 0.0)
            shadow_updated_sec = float(shadow.get("updated_at") or 0.0)
            if latest_reply_sec > shadow_updated_sec:
                stale_reason = "在线会话产生新回复轮次，原搁置记录自动失效"
        if stale_reason is not None:
            with contextlib.suppress(
                DecisionInboxError, DecisionNotFoundError, InvalidDecisionTransitionError
            ):
                svc.supersede(
                    str(shadow["proposal_id"]),
                    reason=stale_reason,
                    actor="system",
                    now=now_sec,
                )
            snoozed_by_session.pop(sid, None)

    if waiting_rows:
        card_details = await asyncio.gather(
            *[
                asyncio.to_thread(_extract_session_card_sync, str(r["session_id"]))
                for r in waiting_rows
            ]
        )
        for row, detail in zip(waiting_rows, card_details, strict=True):
            sid = str(row["session_id"])
            matched_ch_cards = active_channel_cards_by_sid.pop(sid, [])
            if detail is None:
                # 实查末尾已无未答卡，仅清理允许自动替代的渠道旧卡；飞书持久化卡按 v1.5.174 保持待决
                for stale_card in matched_ch_cards:
                    if not channel_auto_supersedes_decision_cards(
                        stale_card.get("channel"),
                        conv_key=stale_card.get("conv_key"),
                        source=stale_card.get("source"),
                    ):
                        continue
                    with contextlib.suppress(
                        DecisionInboxError, DecisionNotFoundError, InvalidDecisionTransitionError
                    ):
                        svc.supersede(
                            str(stale_card["proposal_id"]),
                            reason="在线会话末尾已无未答决策卡，同会话渠道旧卡自动失效",
                            actor="system",
                            now=now_sec,
                        )
                continue
            items.append(
                _synthesize_session_item(
                    row,
                    detail,
                    snoozed_record=snoozed_by_session.get(sid),
                    channel_card_record=channel_card_by_session.get(sid),
                    now_sec=now_sec,
                    channel_cards=matched_ch_cards or None,
                )
            )

    # 合并未命中 waiting_rows 但仍活跃的渠道卡片（同 session_id 严格合并为 1 条，最早卡为锚点）
    for sid, ch_cards in active_channel_cards_by_sid.items():
        row = row_by_sid.get(sid)
        # 若该会话明确在工作台窗口内且已结束待决（非运行中且 need_decision=False 且最新回复晚于发卡时间），
        # 自动作废滞留渠道旧卡，杜绝幽灵残留。
        if row is not None and not _is_session_waiting(row):
            row_status = str(row.get("status") or "")
            row_running = (
                row_status == "running"
                or bool(row.get("has_running_worker"))
                or int(row.get("running_worker_count") or 0) > 0
                or int(row.get("running_collab_count") or 0) > 0
                or int(row.get("running_dispatch_count") or 0) > 0
            )
            in_win = _in_today_window(
                row,
                floor_ms=floor_ms,
                scheduled_ids=scheduled_ids,
                picked_group_ids=picked_group_ids,
                host_anchor_ids=host_anchor_ids,
            )
            if in_win and not row_running and not bool(row.get("need_decision")):
                superseded_stale: list[dict[str, Any]] = []
                for stale_card in ch_cards:
                    with contextlib.suppress(
                        DecisionInboxError, DecisionNotFoundError, InvalidDecisionTransitionError
                    ):
                        superseded_stale.append(
                            svc.supersede(
                                str(stale_card["proposal_id"]),
                                reason="关联在线渠道会话已脱离待决状态，渠道旧卡自动失效",
                                actor="system",
                                now=now_sec,
                            )
                        )
                if superseded_stale:
                    trigger_patch_card_for_items(
                        superseded_stale,
                        status="superseded",
                        summary_text="关联会话已回复，旧卡已失效",
                    )
                continue

        pending_cards = [c for c in ch_cards if str(c.get("status") or "") == "pending"]
        pool = pending_cards if pending_cards else ch_cards
        pool.sort(key=lambda c: (float(c.get("created_at") or 0.0), str(c.get("proposal_id") or "")))
        earliest = pool[0]
        items.append(
            _enrich_persisted_item(
                earliest,
                is_navigable_session=True,
                pending_card_count=len(pending_cards) if pending_cards else 1,
                card_created_at=float(earliest.get("created_at") or now_sec),
                row=row,
            )
        )

    # 无 session_id 的孤立渠道卡同样按 conv_key 合并为 1 条，但标记不可进会话
    for ch_cards in orphan_channel_cards_by_conv.values():
        pending_cards = [c for c in ch_cards if str(c.get("status") or "") == "pending"]
        pool = pending_cards if pending_cards else ch_cards
        pool.sort(key=lambda c: (float(c.get("created_at") or 0.0), str(c.get("proposal_id") or "")))
        earliest = pool[0]
        items.append(
            _enrich_persisted_item(
                earliest,
                is_navigable_session=False,
                pending_card_count=len(pending_cards) if pending_cards else 1,
                card_created_at=float(earliest.get("created_at") or now_sec),
            )
        )

    items.sort(key=lambda i: float(i.get("updated_at") or i.get("created_at") or 0.0), reverse=True)
    return items


def _compute_counts(items: list[dict[str, Any]]) -> dict[str, int]:
    pending_items = [i for i in items if i.get("status") == "pending"]
    snoozed_items = [i for i in items if i.get("status") == "snoozed"]
    return {
        "pending": len(pending_items),
        "schedule": sum(1 for i in pending_items if i.get("source") == "schedule"),
        "session": sum(
            1 for i in pending_items if i.get("source") in {"session", "channel_card"}
        ),
        "snoozed": len(snoozed_items),
    }


def _format_session_reply(
    item: dict[str, Any],
    *,
    approved: bool,
    choice: str | None = None,
    choices: list[str] | None = None,
    answer_text: str | None = None,
    note: str | None = None,
) -> str:
    return format_decision_answer(
        item,
        approved=approved,
        choice=choice,
        choices=choices,
        answer_text=answer_text,
        note=note,
    )


async def _find_session_item(sid: str) -> dict[str, Any] | None:
    items = await _collect_all_items()
    target_id = f"{_SESSION_PREFIX}{sid}"
    return next((i for i in items if i["proposal_id"] == target_id), None)


@router.get("/workbench/decisions")
async def list_workbench_decisions(
    status: str | None = Query(default=None),
    source: str | None = Query(default=None),
    scope: str | None = Query(default=None),
    sort: str | None = Query(default=None),
    exclude_session_id: str | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1, le=200),
    window_days: float | None = Query(default=None, gt=0, le=365),
) -> dict[str, Any]:
    """返回统一决策收件箱聚合清单与同源计数。

    可选参数（保持旧调用方 100% 向后兼容）：
    - ``scope``：``all``（默认，统一收件箱含定时提案与搁置）| ``navigable_sessions``（右侧公共区可进会话待确认交互卡，自动排除 ``snoozed`` 与无会话定时提案）；
    - ``sort``：``updated_desc``（默认，最新在前）| ``oldest_first``（严格按卡片真实落盘发起时间 ``card_created_at`` 升序，最老在前）；
    - ``exclude_session_id``：排除指定会话（如当前正在查看的 ``current`` 会话）；
    - ``limit``：排除与排序后截断前 N 条（如 ``3``），同时在 ``total`` 返回截断前匹配总数；
    - ``window_days``：已停会话待确认时间窗口天数（默认本体真源 ``7`` 天）。
    """
    all_items = await _collect_all_items(window_days=window_days)
    counts = _compute_counts(all_items)

    has_extended_query = any(
        val is not None for val in (scope, sort, exclude_session_id, limit, window_days)
    )
    effective_scope = scope or "all"
    effective_sort = sort or "updated_desc"

    try:
        projected = project_decision_inbox_queue(
            all_items,
            scope=effective_scope,
            status=status,
            source=source,
            sort=effective_sort,
            exclude_session_id=exclude_session_id,
            limit=limit,
        )
    except ProjectionValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not has_extended_query:
        return {
            "items": projected["items"],
            "counts": counts,
        }
    return {
        "items": projected["items"],
        "counts": counts,
        "total": projected["total"],
    }


@router.post("/workbench/decisions/{proposal_id}/resolve")
async def resolve_workbench_decision(
    proposal_id: str, body: ResolveDecisionBody
) -> dict[str, Any]:
    """批复（批准执行 / 选定方案）指定提案或在线等待会话。"""
    if proposal_id.startswith(_SESSION_PREFIX):
        sid = proposal_id[len(_SESSION_PREFIX) :]
        item = await _find_session_item(sid)
        if item is None:
            raise HTTPException(status_code=404, detail=f"未找到待决会话 {sid}")
        reply_text = _format_session_reply(
            item,
            approved=True,
            choice=body.choice,
            choices=body.choices,
            answer_text=body.answer_text,
            note=body.note,
        )
        send_res = await send_to_session(sid, SendRequest(text=reply_text, wait=False))
        svc = get_decision_inbox_service()
        shadow = svc.store.find_active_by_dedup_key(proposal_id)
        if shadow is not None:
            svc.resolve(
                shadow["proposal_id"],
                choice=body.choice,
                choices=body.choices,
                answer_text=body.answer_text,
                note=body.note,
                actor=body.actor,
                idempotency_key=body.idempotency_key,
            )
        conv_key = await asyncio.to_thread(resolve_conv_key_for_session, sid)
        superseded_cards = svc.supersede_pending_for_conv(
            conv_key=conv_key or item.get("conv_key"),
            session_id=sid,
            reason="已在工作台批复同会话待决卡，本卡自动失效",
            actor="system",
        )
        if superseded_cards:
            trigger_patch_card_for_items(
                superseded_cards,
                status="superseded",
                summary_text="已在工作台批复同会话待决卡，本卡自动失效",
                source_surface="webui",
            )
        all_items = await _collect_all_items()
        counts = _compute_counts(all_items)
        await _emit_decision_inbox_update(
            counts, action="resolve", proposal_id=proposal_id, session_id=sid
        )
        return {
            "item": {**item, "status": "resolved"},
            "counts": counts,
            "dispatch": send_res,
        }

    svc = get_decision_inbox_service()
    try:
        updated = svc.resolve(
            proposal_id,
            choice=body.choice,
            choices=body.choices,
            answer_text=body.answer_text,
            note=body.note,
            actor=body.actor,
            idempotency_key=body.idempotency_key,
        )
    except DecisionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (DecisionConflictError, InvalidDecisionTransitionError, DecisionInboxError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    canonical_answer = format_decision_answer(
        updated,
        approved=True,
        choice=body.choice,
        choices=body.choices,
        answer_text=body.answer_text,
        note=body.note,
    )
    trigger_patch_card_for_items(
        [updated],
        status="answered",
        summary_text=canonical_answer,
        source_surface="webui",
    )
    if updated.get("conv_key") or updated.get("session_id"):
        superseded_others = svc.supersede_pending_for_conv(
            conv_key=updated.get("conv_key"),
            session_id=updated.get("session_id"),
            reason="同会话已有新决策，本卡自动失效",
            actor="system",
            exclude_proposal_id=proposal_id,
        )
        if superseded_others:
            trigger_patch_card_for_items(
                superseded_others,
                status="superseded",
                source_surface="new_decision",
            )
    if updated.get("conv_key"):
        await _dispatch_wakeup(updated, canonical_answer=canonical_answer)

    all_items = await _collect_all_items()
    counts = _compute_counts(all_items)
    await _emit_decision_inbox_update(
        counts,
        action="resolve",
        proposal_id=proposal_id,
        session_id=updated.get("session_id"),
    )
    return {"item": updated, "counts": counts}


@router.post("/workbench/decisions/{proposal_id}/reject")
async def reject_workbench_decision(
    proposal_id: str, body: RejectDecisionBody
) -> dict[str, Any]:
    """驳回指定提案或在线等待会话。"""
    if proposal_id.startswith(_SESSION_PREFIX):
        sid = proposal_id[len(_SESSION_PREFIX) :]
        item = await _find_session_item(sid)
        if item is None:
            raise HTTPException(status_code=404, detail=f"未找到待决会话 {sid}")
        reply_text = _format_session_reply(item, approved=False, note=body.note)
        send_res = await send_to_session(sid, SendRequest(text=reply_text, wait=False))
        svc = get_decision_inbox_service()
        shadow = svc.store.find_active_by_dedup_key(proposal_id)
        if shadow is not None:
            svc.reject(shadow["proposal_id"], note=body.note, actor=body.actor)
        conv_key = await asyncio.to_thread(resolve_conv_key_for_session, sid)
        superseded_cards = svc.supersede_pending_for_conv(
            conv_key=conv_key or item.get("conv_key"),
            session_id=sid,
            reason="已在工作台驳回同会话待决卡，本卡自动失效",
            actor="system",
        )
        if superseded_cards:
            trigger_patch_card_for_items(
                superseded_cards,
                status="superseded",
                summary_text="已在工作台驳回同会话待决卡，本卡自动失效",
                source_surface="webui",
            )
        all_items = await _collect_all_items()
        counts = _compute_counts(all_items)
        await _emit_decision_inbox_update(
            counts, action="reject", proposal_id=proposal_id, session_id=sid
        )
        return {
            "item": {**item, "status": "rejected"},
            "counts": counts,
            "dispatch": send_res,
        }

    svc = get_decision_inbox_service()
    try:
        updated = svc.reject(proposal_id, note=body.note, actor=body.actor)
    except DecisionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (DecisionConflictError, InvalidDecisionTransitionError, DecisionInboxError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    canonical_reject = format_decision_answer(updated, approved=False, note=body.note)
    trigger_patch_card_for_items(
        [updated],
        status="rejected",
        summary_text=canonical_reject,
        source_surface="webui",
    )
    if updated.get("conv_key") or updated.get("session_id"):
        superseded_others = svc.supersede_pending_for_conv(
            conv_key=updated.get("conv_key"),
            session_id=updated.get("session_id"),
            reason="已在工作台驳回同会话决策，本卡自动失效",
            actor="system",
            exclude_proposal_id=proposal_id,
        )
        if superseded_others:
            trigger_patch_card_for_items(
                superseded_others,
                status="superseded",
                source_surface="new_decision",
            )
    if updated.get("conv_key"):
        await _dispatch_wakeup(updated, canonical_answer=canonical_reject)

    all_items = await _collect_all_items()
    counts = _compute_counts(all_items)
    await _emit_decision_inbox_update(
        counts,
        action="reject",
        proposal_id=proposal_id,
        session_id=updated.get("session_id"),
    )
    return {"item": updated, "counts": counts}


@router.post("/workbench/decisions/{proposal_id}/snooze")
async def snooze_workbench_decision(
    proposal_id: str, body: TransitionDecisionBody | None = None
) -> dict[str, Any]:
    """搁置指定提案（可撤销）。"""
    actor = body.actor if body else "human"
    svc = get_decision_inbox_service()

    if proposal_id.startswith(_SESSION_PREFIX):
        sid = proposal_id[len(_SESSION_PREFIX) :]
        item = await _find_session_item(sid)
        if item is None:
            raise HTTPException(status_code=404, detail=f"未找到待决会话 {sid}")
        shadow = svc.store.find_active_by_dedup_key(proposal_id)
        if shadow is None:
            shadow = svc.propose(
                question=item["title"],
                action_type=item["action_type"],
                options=item.get("options"),
                recommended=item.get("recommended"),
                why=item.get("why") or "",
                impact_scope=item.get("impact_scope") or "",
                evidence=item.get("evidence") or "",
                risk=item.get("risk") or "low",
                irreversible=bool(item.get("irreversible")),
                dedup_key=proposal_id,
                source="session",
                session_id=sid,
                employee_id=item.get("employee_id"),
                employee_name=item.get("employee_name"),
                employee_color=item.get("employee_color"),
            )
        if shadow["status"] == "pending":
            shadow = svc.snooze(shadow["proposal_id"], actor=actor)
        # 搁置在线会话时，如存在绑定的飞书布防倒计时卡，一并取消倒计时并原地撤除飞书倒计时条
        conv_key = await asyncio.to_thread(resolve_conv_key_for_session, sid)
        armed_cards: dict[str, dict[str, Any]] = {}
        if conv_key:
            for cc in svc.list_items(statuses=("pending", "snoozed"), conv_key=conv_key):
                if cc.get("auto_select_state") == "armed":
                    armed_cards[cc["proposal_id"]] = cc
        for cc in svc.list_items(statuses=("pending", "snoozed"), session_id=sid):
            if cc.get("auto_select_state") == "armed":
                armed_cards[cc["proposal_id"]] = cc
        for cc_id in armed_cards:
            outcome, updated_cc = svc.cancel_auto_select(cc_id, actor=actor, reason="snoozed")
            if outcome == "cancelled" and updated_cc.get("external_message_id"):
                trigger_patch_card_for_items(
                    [updated_cc],
                    status="pending",
                    card_json=build_decision_card_2_0(build_outbound_decision_card(updated_cc)),
                )
        all_items = await _collect_all_items()
        counts = _compute_counts(all_items)
        await _emit_decision_inbox_update(
            counts, action="snooze", proposal_id=proposal_id, session_id=sid
        )
        return {
            "item": {
                **item,
                "status": "snoozed",
                "auto_select_state": (
                    "cancelled" if armed_cards else item.get("auto_select_state", "none")
                ),
            },
            "counts": counts,
        }

    pre_item = svc.store.get(proposal_id)
    was_armed = bool(pre_item and pre_item.get("auto_select_state") == "armed")
    try:
        updated = svc.snooze(proposal_id, actor=actor)
    except DecisionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (InvalidDecisionTransitionError, DecisionInboxError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    if was_armed and updated.get("external_message_id"):
        trigger_patch_card_for_items(
            [updated],
            status="pending",
            card_json=build_decision_card_2_0(build_outbound_decision_card(updated)),
        )

    all_items = await _collect_all_items()
    counts = _compute_counts(all_items)
    await _emit_decision_inbox_update(
        counts,
        action="snooze",
        proposal_id=proposal_id,
        session_id=updated.get("session_id"),
    )
    return {"item": updated, "counts": counts}


@router.post("/workbench/decisions/{proposal_id}/unsnooze")
async def unsnooze_workbench_decision(
    proposal_id: str, body: TransitionDecisionBody | None = None
) -> dict[str, Any]:
    """恢复已搁置提案为待处理（可撤销）。"""
    actor = body.actor if body else "human"
    svc = get_decision_inbox_service()

    if proposal_id.startswith(_SESSION_PREFIX):
        sid = proposal_id[len(_SESSION_PREFIX) :]
        shadow = svc.store.find_active_by_dedup_key(proposal_id)
        if shadow is None:
            raise HTTPException(status_code=404, detail=f"会话 {sid} 未处于搁置状态")
        if shadow["status"] == "snoozed":
            svc.unsnooze(shadow["proposal_id"], actor=actor)
        item = await _find_session_item(sid)
        all_items = await _collect_all_items()
        counts = _compute_counts(all_items)
        await _emit_decision_inbox_update(
            counts, action="unsnooze", proposal_id=proposal_id, session_id=sid
        )
        return {"item": item or {**shadow, "status": "pending"}, "counts": counts}

    try:
        updated = svc.unsnooze(proposal_id, actor=actor)
    except DecisionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (InvalidDecisionTransitionError, DecisionInboxError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    all_items = await _collect_all_items()
    counts = _compute_counts(all_items)
    await _emit_decision_inbox_update(
        counts,
        action="unsnooze",
        proposal_id=proposal_id,
        session_id=updated.get("session_id"),
    )
    return {"item": updated, "counts": counts}


@router.post("/workbench/decisions/{proposal_id}/undo")
async def undo_workbench_decision(
    proposal_id: str, body: TransitionDecisionBody | None = None
) -> dict[str, Any]:
    """撤销最近一次可逆状态切换（仅 pending ↔ snoozed；已批复/已驳回严禁伪撤销）。"""
    actor = body.actor if body else "human"
    svc = get_decision_inbox_service()

    if proposal_id.startswith(_SESSION_PREFIX):
        sid = proposal_id[len(_SESSION_PREFIX) :]
        shadow = svc.store.find_active_by_dedup_key(proposal_id)
        if shadow is None:
            raise HTTPException(status_code=409, detail="该会话条目当前没有可撤销的状态切换。")
        try:
            updated_shadow = svc.undo(shadow["proposal_id"], actor=actor)
        except UndoNotAllowedError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        item = await _find_session_item(sid)
        all_items = await _collect_all_items()
        counts = _compute_counts(all_items)
        await _emit_decision_inbox_update(
            counts, action="undo", proposal_id=proposal_id, session_id=sid
        )
        return {
            "item": item or {**updated_shadow, "proposal_id": proposal_id},
            "counts": counts,
        }

    try:
        updated = svc.undo(proposal_id, actor=actor)
    except DecisionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (UndoNotAllowedError, InvalidDecisionTransitionError, DecisionInboxError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    all_items = await _collect_all_items()
    counts = _compute_counts(all_items)
    await _emit_decision_inbox_update(
        counts,
        action="undo",
        proposal_id=proposal_id,
        session_id=updated.get("session_id"),
    )
    return {"item": updated, "counts": counts}


@router.post("/workbench/decisions/{proposal_id}/cancel-auto-select")
async def cancel_workbench_decision_auto_select(
    proposal_id: str, body: TransitionDecisionBody | None = None
) -> dict[str, Any]:
    """取消指定决策项的倒计时自动选择，并原地刷新关联飞书卡片撤除倒计时条（保留待决状态）。"""
    actor = body.actor if body else "human"
    svc = get_decision_inbox_service()

    if proposal_id.startswith(_SESSION_PREFIX):
        sid = proposal_id[len(_SESSION_PREFIX) :]
        conv_key = await asyncio.to_thread(resolve_conv_key_for_session, sid)
        candidates: dict[str, dict[str, Any]] = {}
        if conv_key:
            for cc in svc.list_items(statuses=("pending", "snoozed"), conv_key=conv_key):
                if cc.get("auto_select_state") == "armed":
                    candidates[cc["proposal_id"]] = cc
        for cc in svc.list_items(statuses=("pending", "snoozed"), session_id=sid):
            if cc.get("auto_select_state") == "armed":
                candidates[cc["proposal_id"]] = cc
        if not candidates:
            item = await _find_session_item(sid)
            if item is None:
                raise HTTPException(status_code=404, detail=f"未找到待决会话 {sid}")
            all_items = await _collect_all_items()
            counts = _compute_counts(all_items)
            return {"item": item, "outcome": "already_inactive", "counts": counts}
        cancelled_any = False
        for cc_id in candidates:
            outcome, updated_cc = svc.cancel_auto_select(
                cc_id, actor=actor, reason="human_cancelled"
            )
            if outcome == "cancelled":
                cancelled_any = True
                if updated_cc.get("external_message_id"):
                    trigger_patch_card_for_items(
                        [updated_cc],
                        status="pending",
                        card_json=build_decision_card_2_0(
                            build_outbound_decision_card(updated_cc)
                        ),
                    )
        item = await _find_session_item(sid)
        all_items = await _collect_all_items()
        counts = _compute_counts(all_items)
        await broadcast_decision_inbox_update(
            counts, action="cancel_auto_select", proposal_id=proposal_id
        )
        return {
            "item": item or {"proposal_id": proposal_id, "auto_select_state": "cancelled"},
            "outcome": "cancelled" if cancelled_any else "already_inactive",
            "counts": counts,
        }

    try:
        outcome, updated = svc.cancel_auto_select(
            proposal_id, actor=actor, reason="human_cancelled"
        )
    except DecisionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (InvalidDecisionTransitionError, DecisionInboxError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    if outcome == "cancelled" and updated.get("external_message_id"):
        trigger_patch_card_for_items(
            [updated],
            status="pending",
            card_json=build_decision_card_2_0(build_outbound_decision_card(updated)),
        )

    all_items = await _collect_all_items()
    counts = _compute_counts(all_items)
    await broadcast_decision_inbox_update(
        counts, action="cancel_auto_select", proposal_id=proposal_id
    )
    return {"item": updated, "outcome": outcome, "counts": counts}
