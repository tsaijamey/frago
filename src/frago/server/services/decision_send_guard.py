"""WebUI 拍板卡回执（``【answer】``）发信前归属硬校验与幂等防重放闸门。

防线位置：``POST /api/workbench/sessions/{sid}/send`` 在将消息送入队列或投喂到终端进程
（进而写入目标会话磁盘转录）**之前**执行。

四重硬校验：
1. **显式来源会话核对**：前端上报 ``card_session_id`` 且与路由 ``sid`` 不一致，直接 409 拒收；
2. **目标会话未决卡片存在性核对**：读取 ``sid`` 权威尾部记录，确认 ``sid`` 当前存在未作答的
   交互拍板卡；若上报了 ``card_record_id``，须对应 ``sid`` 尾部未作答的卡片记录（或同轮委托
   展示该卡的 ``agent.say`` 记录），若已作答或不属于本会话直接 409 拒收；
3. **选项语义核对**：若 ``【answer】`` 含结构化选项（``KEY · label``），逐项核验其选项文案
   命中 ``sid`` 当前待拍板卡片的真实选项，防止两场会话恰好都有卡片时发生串发落盘；
4. **队列与内存幂等防重放**：同会话同张拍板卡（或同一 ``client_intent_id``）在有效窗口内
   已受理或已入队时拒绝重复投喂；若后续投喂真实失败则自动释放占位，保障合法重试。
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from frago.decision_inbox.card_parser import extract_decision_card_detail
from frago.ontology.runtime import DECISION_TAIL_SCAN_LIMIT
from frago.server.services import workbench_queue
from frago.session import record_reader
from frago.session.unified_record import UnifiedRecord

ANSWER_PREFIX = "【answer】"
_RELAY_PREFIX = "【frago team】"
_IDEMPOTENCY_TTL_S = 180.0

# 匹配单选/多选回执行：`A · label —— effect` 或 `- A · label —— effect`
_OPTION_LINE_RE = re.compile(
    r"^(?:-\s+)?([A-Za-z0-9_-]{1,8})\s*·\s*(.+?)(?:\s*——.*)?$"
)


class DecisionCardSendRejected(Exception):
    """拍板卡回执未通过归属或幂等校验，禁止投喂至目标会话终端。"""

    def __init__(self, block_reason: str, detail: str) -> None:
        super().__init__(detail)
        self.block_reason = block_reason
        self.detail = detail


@dataclass(frozen=True)
class DecisionClaimToken:
    """一次已通过校验的拍板卡提交占位令牌，投喂异常时可释放以便重试。"""

    session_id: str
    card_key: str | None = None
    intent_key: str | None = None


_LOCK = threading.Lock()
_CLAIMED_CARDS: dict[tuple[str, str], float] = {}
_CLAIMED_INTENTS: dict[tuple[str, str], float] = {}


def reset_decision_send_guard_state() -> None:
    """清空内存幂等占位（供单测隔离使用）。"""
    with _LOCK:
        _CLAIMED_CARDS.clear()
        _CLAIMED_INTENTS.clear()


def _prune_expired(now: float) -> None:
    cutoff = now - _IDEMPOTENCY_TTL_S
    for store in (_CLAIMED_CARDS, _CLAIMED_INTENTS):
        expired = [k for k, ts in store.items() if ts < cutoff]
        for k in expired:
            store.pop(k, None)


def release_claim(token: DecisionClaimToken | None) -> None:
    """投喂在落地前真实失败时释放占位，允许用户重试提交。"""
    if token is None:
        return
    with _LOCK:
        if token.card_key:
            _CLAIMED_CARDS.pop((token.session_id, token.card_key), None)
        if token.intent_key:
            _CLAIMED_INTENTS.pop((token.session_id, token.intent_key), None)


def is_decision_answer_request(
    text: str | None,
    *,
    card_record_id: str | None = None,
    card_session_id: str | None = None,
) -> bool:
    """判断本次发信请求是否属于拍板卡回执提交。"""
    if (card_record_id or "").strip() or (card_session_id or "").strip():
        return True
    return isinstance(text, str) and text.lstrip().startswith(ANSWER_PREFIX)


def _rec_field(rec: UnifiedRecord | dict[str, Any], key: str) -> Any:
    if isinstance(rec, dict):
        return rec.get(key)
    return getattr(rec, key, None)


def _strip_leading_async_callbacks(text: str) -> tuple[str, bool]:
    stripped = text.lstrip()
    if not stripped.startswith("<frago-async-callbacks"):
        return text, False
    end_tag = "</frago-async-callbacks>"
    idx = stripped.rfind(end_tag)
    if idx < 0:
        return "", True
    remainder = stripped[idx + len(end_tag) :].strip()
    return remainder, True


def _is_human_reply_record(rec: UnifiedRecord | dict[str, Any]) -> bool:
    """与前端 useDecisionCards.humanReplyText 同口径：判断某条主会话记录是否构成人类回复。"""
    if _rec_field(rec, "agent_path"):
        return False
    kind = str(_rec_field(rec, "kind") or "")
    payload = _rec_field(rec, "payload") or {}
    if not isinstance(payload, dict):
        return False
    text: Any = None
    if kind == "user.say":
        if payload.get("command"):
            return False
        text = payload.get("text")
    elif kind == "context.inject" and payload.get("channel") == "queued_command":
        text = payload.get("body")
    if not isinstance(text, str) or not text.strip():
        return False
    remainder, had_callbacks = _strip_leading_async_callbacks(text)
    if had_callbacks and not remainder:
        return False
    effective = remainder if remainder else text.strip()
    if effective.startswith(_RELAY_PREFIX):
        return False
    return True


def _record_card_source_text(rec: UnifiedRecord | dict[str, Any]) -> str:
    kind = str(_rec_field(rec, "kind") or "")
    payload = _rec_field(rec, "payload") or {}
    if not isinstance(payload, dict):
        return ""
    if kind == "tool.result":
        body = payload.get("body")
        return body if isinstance(body, str) else ""
    if kind == "agent.say":
        text = payload.get("text")
        return text if isinstance(text, str) else ""
    return ""


def _normalize_label(raw: str) -> str:
    return " ".join((raw or "").strip().split()).casefold()


def _extract_picked_options(answer_text: str) -> list[tuple[str, str]]:
    """从规范 ``【answer】`` 文本中提取用户勾选的 ``(key, label)`` 选项列表。"""
    stripped = (answer_text or "").lstrip()
    if not stripped.startswith(ANSWER_PREFIX):
        return []
    body = stripped[len(ANSWER_PREFIX) :].strip()
    if not body:
        return []

    picks: list[tuple[str, str]] = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            # 空行之后是用户自由补充文字，不再按选项解析
            if picks:
                break
            continue
        m = _OPTION_LINE_RE.match(line)
        if not m:
            if picks:
                break
            # 首行不是「KEY · label」结构（如 text-answer / 驳回 / 确认批准），视作自由文本答复
            return []
        key = m.group(1).strip()
        label = m.group(2).strip()
        if key and label:
            picks.append((key, label))
    return picks


def _option_matches_card(
    picked_key: str,
    picked_label: str,
    card_detail: dict[str, Any],
) -> bool:
    options = card_detail.get("options") or []
    if not isinstance(options, list) or not options:
        return False
    norm_picked = _normalize_label(picked_label)
    norm_key_picked = _normalize_label(f"{picked_key} · {picked_label}")
    norm_key = picked_key.strip().casefold()

    for opt in options:
        if not isinstance(opt, dict):
            continue
        opt_key = str(opt.get("key") or "").strip().casefold()
        opt_label_raw = str(opt.get("label") or "").strip()
        norm_opt = _normalize_label(opt_label_raw)
        # 兼容部分旧命令把 "A · 标题 —— 说明" 整串写进 label 的写法
        norm_opt_head = _normalize_label(opt_label_raw.split("——", 1)[0])
        if norm_opt_head.startswith(f"{norm_key} · "):
            norm_opt_stripped = norm_opt_head[len(f"{norm_key} · ") :].strip()
        else:
            norm_opt_stripped = norm_opt_head

        if norm_picked and norm_picked in (norm_opt, norm_opt_head, norm_opt_stripped):
            return True
        if norm_key_picked and norm_key_picked in (norm_opt, norm_opt_head):
            return True
        if opt_key == norm_key and norm_picked and norm_opt and (
            norm_picked in norm_opt or norm_opt_stripped in norm_picked
        ):
            return True
    return False


def _find_tail_decision_context(
    records: Sequence[UnifiedRecord | dict[str, Any]],
) -> tuple[list[UnifiedRecord | dict[str, Any]], set[str], set[str]]:
    """分析会话尾部未作答的拍板卡集合、同轮可托管卡片的记录 ID 与已作答的历史卡片 ID。"""
    unanswered_cards: list[UnifiedRecord | dict[str, Any]] = []
    unanswered_tail_ids: set[str] = set()
    answered_card_ids: set[str] = set()

    for rec in records:
        if _rec_field(rec, "agent_path"):
            continue
        rec_id = str(_rec_field(rec, "id") or "").strip()
        if workbench_queue.record_has_interactive_card(rec, records):
            unanswered_cards.append(rec)
            if rec_id:
                unanswered_tail_ids.add(rec_id)
        elif unanswered_cards and _is_human_reply_record(rec):
            for c in unanswered_cards:
                cid = str(_rec_field(c, "id") or "").strip()
                if cid:
                    answered_card_ids.add(cid)
            unanswered_cards = []
            unanswered_tail_ids = set()
        elif unanswered_cards and str(_rec_field(rec, "kind") or "") == "agent.say" and rec_id:
            # 允许同轮内前端把 tool.result 卡片委托展示在 stop agent.say 上时携带该 agent.say 的 id
            unanswered_tail_ids.add(rec_id)

    return unanswered_cards, unanswered_tail_ids, answered_card_ids


def validate_and_claim_decision_answer(
    session_id: str,
    text: str,
    *,
    card_record_id: str | None = None,
    card_session_id: str | None = None,
    client_intent_id: str | None = None,
    records: Sequence[UnifiedRecord | dict[str, Any]] | None = None,
) -> DecisionClaimToken | None:
    """校验拍板卡回执的会话归属、卡片存在性、选项匹配与防重放占位。

    普通非拍板消息直接返回 ``None``；校验失败抛出 :class:`DecisionCardSendRejected`。
    """
    sid = (session_id or "").strip()
    clean_card_sid = (card_session_id or "").strip() or None
    clean_card_rid = (card_record_id or "").strip() or None
    clean_intent_id = (client_intent_id or "").strip() or None

    if not is_decision_answer_request(
        text,
        card_record_id=clean_card_rid,
        card_session_id=clean_card_sid,
    ):
        return None

    # 1. 显式来源会话硬校验（零 I/O 直接拦截跨会话串发）
    if clean_card_sid and clean_card_sid != sid:
        raise DecisionCardSendRejected(
            "card_session_mismatch",
            "这张拍板卡属于另一场会话，已拦截投递，防止跨会话串发",
        )

    # 2. 读取目标会话权威尾部记录并定位未决拍板卡
    if records is None:
        try:
            loaded = record_reader.read_records(
                sid, tail=True, limit=DECISION_TAIL_SCAN_LIMIT
            )
        except Exception:  # noqa: BLE001
            loaded = []
    else:
        loaded = list(records)

    # 仅保留真实归属于 sid 的记录
    scoped_records = [
        r for r in loaded if not _rec_field(r, "session_id") or str(_rec_field(r, "session_id")) == sid
    ]
    unanswered_cards, unanswered_tail_ids, answered_card_ids = _find_tail_decision_context(
        scoped_records
    )

    if clean_card_rid:
        if clean_card_rid in answered_card_ids:
            raise DecisionCardSendRejected(
                "card_already_answered",
                "这张拍板卡已经回复过了，无需重复提交",
            )
        if not unanswered_cards or clean_card_rid not in unanswered_tail_ids:
            raise DecisionCardSendRejected(
                "card_not_in_session",
                "目标会话中找不到对应的未决拍板卡片，已拦截跨会话误发",
            )
        matched_cards = [
            c for c in unanswered_cards if str(_rec_field(c, "id") or "").strip() == clean_card_rid
        ] or list(unanswered_cards)
    else:
        if not unanswered_cards:
            raise DecisionCardSendRejected(
                "no_pending_decision_card",
                "当前会话没有等待回复的拍板卡片，已拦截错位拍板回执",
            )
        matched_cards = list(unanswered_cards)

    # 3. 选项级语义校验：若回执带结构化选项（KEY · label），必须命中目标会话未决卡的真实选项
    picked_options = _extract_picked_options(text)
    if picked_options:
        card_details = [
            detail
            for c in matched_cards
            if (detail := extract_decision_card_detail(_record_card_source_text(c))) is not None
        ]
        cards_with_options = [d for d in card_details if d.get("options")]
        if cards_with_options:
            for picked_key, picked_label in picked_options:
                if not any(
                    _option_matches_card(picked_key, picked_label, d) for d in cards_with_options
                ):
                    raise DecisionCardSendRejected(
                        "card_option_mismatch",
                        "该拍板选项与当前会话的待拍板卡片不匹配，已拦截跨会话误发",
                    )

    # 4. 队列与内存幂等防重放校验
    normalized_text = " ".join((text or "").strip().split())
    try:
        queued_items = workbench_queue.list_queue(sid)
    except Exception:  # noqa: BLE001
        queued_items = []
    for item in queued_items:
        qtext = " ".join(str(item.get("text") or "").strip().split())
        if qtext and qtext.startswith(ANSWER_PREFIX) and (
            qtext == normalized_text or len(unanswered_cards) == 1
        ):
            raise DecisionCardSendRejected(
                "duplicate_card_answer",
                "这条拍板答复已在当前会话排队等待投递，请勿重复提交",
            )

    canonical_card_id = (
        str(_rec_field(matched_cards[-1], "id") or "").strip() if matched_cards else ""
    )
    card_key = f"card:{canonical_card_id or clean_card_rid}" if (canonical_card_id or clean_card_rid) else None
    intent_key = f"intent:{clean_intent_id}" if clean_intent_id else None

    now = time.monotonic()
    with _LOCK:
        _prune_expired(now)
        if card_key and (sid, card_key) in _CLAIMED_CARDS:
            raise DecisionCardSendRejected(
                "duplicate_card_answer",
                "这张拍板卡刚才已提交，正在投递中，请勿重复发送",
            )
        if intent_key and (sid, intent_key) in _CLAIMED_INTENTS:
            raise DecisionCardSendRejected(
                "duplicate_card_answer",
                "本次拍板提交已受理，请勿重复发送",
            )
        if card_key:
            _CLAIMED_CARDS[(sid, card_key)] = now
        if intent_key:
            _CLAIMED_INTENTS[(sid, intent_key)] = now

    return DecisionClaimToken(session_id=sid, card_key=card_key, intent_key=intent_key)


__all__ = [
    "DecisionCardSendRejected",
    "DecisionClaimToken",
    "is_decision_answer_request",
    "release_claim",
    "reset_decision_send_guard_state",
    "validate_and_claim_decision_answer",
]
