"""统一决策收件箱业务服务（受 Gate 3 本体动作契约与影子投影保护）。"""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from frago.decision_inbox.card_parser import render_decision_card_fallback_text
from frago.decision_inbox.store import DecisionInboxStore, compute_countersign_progress
from frago.ontology import (
    DECISION_INBOX_ALLOWED_ACTION_TYPES,
    DECISION_INBOX_ALLOWED_RISKS,
    ActionContractError,
    build_propose_decision_contract,
    build_transition_decision_inbox_item_contract,
    channel_auto_supersedes_decision_cards,
    is_legal_decision_inbox_transition,
    ontological_action,
    project_decision_inbox_item_dict,
)
from frago.ontology.introspection import OntologyIntrospector, load_ontology_schema

logger = logging.getLogger(__name__)

_PROPOSE_DECISION_CONTRACT: Any | None = None
_TRANSITION_DECISION_CONTRACT: Any | None = None


def _get_propose_decision_contract() -> Any:
    global _PROPOSE_DECISION_CONTRACT
    if _PROPOSE_DECISION_CONTRACT is None:
        _PROPOSE_DECISION_CONTRACT = build_propose_decision_contract()
    return _PROPOSE_DECISION_CONTRACT


def _get_transition_decision_contract() -> Any:
    global _TRANSITION_DECISION_CONTRACT
    if _TRANSITION_DECISION_CONTRACT is None:
        _TRANSITION_DECISION_CONTRACT = build_transition_decision_inbox_item_contract()
    return _TRANSITION_DECISION_CONTRACT

DEFAULT_TTL_HOURS = 72.0


@dataclass(frozen=True)
class AutoSelectPolicySpec:
    """从本体 ``DecisionInboxItem.auto_select_policy`` 加载的可见倒计时自动选唯一治理策略。"""

    allowed_action_types: tuple[str, ...] = ("single-choice",)
    min_seconds: int = 30
    max_seconds: int = 3600
    default_seconds: int = 180
    default_enabled: bool = False
    grace_window_seconds: int = 60
    require_recommended_reversible: bool = True
    forbid_teammate_requests: bool = True
    forbid_when_any_option_irreversible: bool = True


@lru_cache(maxsize=2)
def load_auto_select_policy() -> AutoSelectPolicySpec:
    """从 ``src/frago/ontology/frago.json`` 唯一权威真源加载倒计时自动选治理策略。"""
    schema = load_ontology_schema(include_user_overlay=False)
    insp = OntologyIntrospector(schema)
    cls_spec = insp.get_domain_class("DecisionInboxItem") or {}
    raw = cls_spec.get("auto_select_policy")
    if not isinstance(raw, dict):
        return AutoSelectPolicySpec()
    allowed = tuple(str(x).strip() for x in (raw.get("allowed_action_types") or ("single-choice",)) if str(x).strip())
    return AutoSelectPolicySpec(
        allowed_action_types=allowed or ("single-choice",),
        min_seconds=int(raw.get("min_seconds", 30)),
        max_seconds=int(raw.get("max_seconds", 3600)),
        default_seconds=int(raw.get("default_seconds", 180)),
        default_enabled=bool(raw.get("default_enabled", False)),
        grace_window_seconds=int(raw.get("grace_window_seconds", 60)),
        require_recommended_reversible=bool(raw.get("require_recommended_reversible", True)),
        forbid_teammate_requests=bool(raw.get("forbid_teammate_requests", True)),
        forbid_when_any_option_irreversible=bool(raw.get("forbid_when_any_option_irreversible", True)),
    )


def clear_auto_select_policy_cache() -> None:
    """清除倒计时策略缓存（供单测使用）。"""
    load_auto_select_policy.cache_clear()


def validate_auto_select_request(
    *,
    action_type: str,
    options: list[dict[str, Any]],
    recommended: str | None,
    auto_select_after: int,
    from_who: str | None = None,
    irreversible: bool = False,
    policy: AutoSelectPolicySpec | None = None,
) -> tuple[str, int]:
    """严格校验倒计时自动选安全护栏；违规立即抛 ``InvalidDecisionTransitionError``，严禁静默吞参。

    返回通过校验的 ``(recommended_key, seconds)``。
    """
    pol = policy or load_auto_select_policy()
    if isinstance(auto_select_after, bool) or not isinstance(auto_select_after, int):
        raise InvalidDecisionTransitionError(
            f"--auto-select-after 必须是整数秒（{pol.min_seconds}–{pol.max_seconds}），当前收到 {auto_select_after!r}。"
        )
    if not (pol.min_seconds <= auto_select_after <= pol.max_seconds):
        raise InvalidDecisionTransitionError(
            f"--auto-select-after 必须在 {pol.min_seconds}–{pol.max_seconds} 秒之间（推荐 {pol.default_seconds} 秒），当前收到 {auto_select_after}。"
        )
    clean_type = str(action_type or "").strip()
    if clean_type not in pol.allowed_action_types:
        raise InvalidDecisionTransitionError(
            f"倒计时自动选首期仅支持 {', '.join(pol.allowed_action_types)} 题型，当前为 {clean_type!r}。"
        )
    if pol.forbid_teammate_requests and str(from_who or "").strip().lower() == "teammate":
        raise InvalidDecisionTransitionError(
            "结对队友转交请求（--from-teammate）严禁启用倒计时自动选，必须由本机主人亲自确认。"
        )
    if not options:
        raise InvalidDecisionTransitionError("倒计时自动选必须提供至少一个合法选项。")
    if pol.forbid_when_any_option_irreversible and (
        irreversible or any(o.get("reversible") is False for o in options)
    ):
        raise InvalidDecisionTransitionError(
            "卡片包含不可撤回选项（reversible=false），按保守安全门禁整卡严禁启用倒计时自动选，必须由人工亲自确认。"
        )
    rec_key = str(recommended or "").strip()
    if not rec_key:
        rec_key = next(
            (str(o.get("key") or "").strip() for o in options if o.get("recommended")),
            "",
        )
    if not rec_key:
        raise InvalidDecisionTransitionError(
            "启用倒计时自动选必须指定唯一推荐项（--recommended KEY）。"
        )
    rec_opt = next(
        (o for o in options if str(o.get("key") or "").strip() == rec_key),
        None,
    )
    if rec_opt is None:
        raise InvalidDecisionTransitionError(
            f"推荐项 {rec_key!r} 不在选项列表中，无法布防倒计时自动选。"
        )
    if pol.require_recommended_reversible and rec_opt.get("reversible") is False:
        raise InvalidDecisionTransitionError(
            f"推荐项 {rec_key!r} 为不可撤回操作，严禁启用倒计时自动选。"
        )
    return rec_key, int(auto_select_after)


def _channel_has_visible_countdown_surface(channel: str | None) -> bool:
    """检查目标渠道是否已具备可见倒计时与取消按钮的渲染表面（目前仅飞书就绪）。"""
    clean = str(channel or "").strip().lower()
    if not clean or clean in {"cli", "webui", "web", "workbench"}:
        return False
    base = clean.split(":", 1)[0].strip()
    return base in {"feishu", "lark"} or base.startswith("feishu")

ChannelDeliverer = Callable[[dict[str, Any]], dict[str, Any] | None]
_DEFAULT_CHANNEL_DELIVERER: ChannelDeliverer | None = None


def register_channel_delivery_hook(deliverer: ChannelDeliverer | None) -> None:
    """注册渠道推卡回调（依赖倒置，避免 decision_inbox 导入 server/cli）。"""
    global _DEFAULT_CHANNEL_DELIVERER
    _DEFAULT_CHANNEL_DELIVERER = deliverer


def get_channel_delivery_hook() -> ChannelDeliverer | None:
    """读取当前全局注册的渠道推卡回调。"""
    return _DEFAULT_CHANNEL_DELIVERER


def resolve_allowed_operators_for_reply_context(
    reply_context: dict[str, Any] | None,
    allowed_operators: list[str] | tuple[str, ...] | None,
    allowed_operator_labels: list[str] | tuple[str, ...] | None = None,
    *,
    context_tag: str = "",
) -> dict[str, Any]:
    """将卡片/命令携带的指定决策人合并写入 ``reply_context`` 新副本（绝不原地 mutate 调用方 dict）。

    - 支持将 ``"@sender"``（大小写不敏感）解析替换为 ``reply_context.get("sender_id") or reply_context.get("open_id")``；
    - 若两者皆空则安全跳过该占位符并打 debug 日志，不崩溃也不误锁死卡片；
    - 去重并保持顺序，仅当存在真实显示名时写入 ``allowed_operator_labels``。
    """
    merged: dict[str, Any] = dict(reply_context) if isinstance(reply_context, dict) else {}

    raw_ops: list[str] = []
    if isinstance(allowed_operators, (list, tuple)):
        raw_ops = [str(x).strip() for x in allowed_operators if str(x or "").strip()]
    elif isinstance(allowed_operators, str) and allowed_operators.strip():
        raw_ops = [allowed_operators.strip()]

    raw_labels: list[str] = []
    if isinstance(allowed_operator_labels, (list, tuple)):
        raw_labels = [str(x).strip() for x in allowed_operator_labels]
    elif isinstance(allowed_operator_labels, str) and allowed_operator_labels.strip():
        raw_labels = [allowed_operator_labels.strip()]

    if not raw_ops:
        existing_ops = merged.get("allowed_operators")
        if isinstance(existing_ops, list) and existing_ops:
            raw_ops = [str(x).strip() for x in existing_ops if str(x or "").strip()]
            existing_labels = merged.get("allowed_operator_labels")
            if isinstance(existing_labels, list):
                raw_labels = [str(x).strip() for x in existing_labels]
        else:
            return merged

    sender_fallback = str(merged.get("sender_id") or merged.get("open_id") or "").strip()
    resolved_ops: list[str] = []
    resolved_labels: list[str] = []
    index_by_op: dict[str, int] = {}
    has_explicit_label = False

    for idx, op_entry in enumerate(raw_ops):
        raw_lbl = raw_labels[idx] if idx < len(raw_labels) else ""
        op_id = op_entry
        lbl = raw_lbl
        if op_id.lower() == "@sender":
            if not sender_fallback:
                logger.debug(
                    "Skipping @sender allowed_operator placeholder because reply_context lacks sender_id/open_id (%s)",
                    context_tag or "unknown",
                )
                continue
            op_id = sender_fallback
            if lbl.lower() == "@sender":
                lbl = ""

        if op_id in index_by_op:
            prev_idx = index_by_op[op_id]
            if lbl and (not resolved_labels[prev_idx] or resolved_labels[prev_idx] == op_id):
                resolved_labels[prev_idx] = lbl
                has_explicit_label = True
            continue

        index_by_op[op_id] = len(resolved_ops)
        resolved_ops.append(op_id)
        if lbl:
            has_explicit_label = True
        resolved_labels.append(lbl)

    if resolved_ops:
        merged["allowed_operators"] = resolved_ops
        if has_explicit_label:
            merged["allowed_operator_labels"] = [
                lbl or op for op, lbl in zip(resolved_ops, resolved_labels, strict=True)
            ]
        else:
            merged.pop("allowed_operator_labels", None)
    else:
        merged.pop("allowed_operators", None)
        merged.pop("allowed_operator_labels", None)

    return merged


def build_outbound_decision_card(
    item: dict[str, Any],
    *,
    source_card: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """将统一决策收件箱条目装配为出站渠道配方所需的 ``decision_card`` 字典。"""
    raw_type = str(item.get("action_type") or "single-choice").strip()
    outbound_type = "single-choice" if raw_type == "binary" else raw_type
    if outbound_type not in {"single-choice", "multi-choice", "text-answer", "choice-and-text"}:
        outbound_type = "single-choice" if item.get("options") else "text-answer"

    card: dict[str, Any] = {
        "type": outbound_type,
        "correlation_id": str(item["proposal_id"]),
        "proposal_id": str(item["proposal_id"]),
        "question": str(item.get("title") or ""),
    }
    if item.get("why"):
        card["why"] = str(item["why"])
    options = item.get("options") or []
    if options and outbound_type != "text-answer":
        card["options"] = options
    if item.get("recommended"):
        card["recommended"] = item["recommended"]
    if item.get("draft") is not None:
        card["draft"] = item["draft"]
    if item.get("suggestion"):
        card["suggestions"] = [
            s.strip() for s in str(item["suggestion"]).split(" / ") if s.strip()
        ]
    rc = item.get("reply_context") if isinstance(item.get("reply_context"), dict) else {}
    card_meta = rc.get("card_meta") if isinstance(rc.get("card_meta"), dict) else {}
    for meta_src in (card_meta, source_card):
        if not isinstance(meta_src, dict):
            continue
        if meta_src.get("multi") is True and outbound_type == "choice-and-text":
            card["multi"] = True
        if meta_src.get("allow_note") is True:
            card["allow_note"] = True
        for extra_key in ("from", "request", "changes", "title"):
            if meta_src.get(extra_key):
                card[extra_key] = meta_src[extra_key]
        if not card.get("suggestions") and meta_src.get("suggestions"):
            card["suggestions"] = list(meta_src["suggestions"])

    rc_ops = [
        str(x).strip()
        for x in (rc.get("allowed_operators") or rc.get("allowed_senders") or [])
        if str(x or "").strip()
    ]
    rc_labels = [
        str(x).strip()
        for x in (rc.get("allowed_operator_labels") or [])
        if str(x or "").strip()
    ]
    if rc_ops:
        card["allowed_operators"] = rc_ops
        if rc_labels:
            card["allowed_operator_labels"] = rc_labels
    elif isinstance(source_card, dict):
        src_ops = [
            str(x).strip()
            for x in (source_card.get("allowed_operators") or [])
            if str(x or "").strip()
        ]
        src_labels = [
            str(x).strip()
            for x in (source_card.get("allowed_operator_labels") or [])
        ]
        filtered_ops: list[str] = []
        filtered_labels: list[str] = []
        has_src_label = False
        for idx, op in enumerate(src_ops):
            if op.lower() == "@sender":
                continue
            filtered_ops.append(op)
            lbl = src_labels[idx] if idx < len(src_labels) else ""
            if lbl and lbl.lower() != "@sender":
                has_src_label = True
                filtered_labels.append(lbl)
            else:
                filtered_labels.append("")
        if filtered_ops:
            card["allowed_operators"] = filtered_ops
            if has_src_label:
                card["allowed_operator_labels"] = [
                    lbl or op
                    for op, lbl in zip(filtered_ops, filtered_labels, strict=True)
                ]

    is_require_all = bool(rc.get("require_all")) or (
        isinstance(source_card, dict) and bool(source_card.get("require_all"))
    )
    if is_require_all and card.get("allowed_operators"):
        card["require_all"] = True
        progress = compute_countersign_progress(item)
        if progress["total"] == 0:
            ops = list(card["allowed_operators"])
            lbls = list(card.get("allowed_operator_labels") or [])
            pending = [
                {
                    "operator_id": op,
                    "label": (lbls[i] if i < len(lbls) and lbls[i] else op),
                }
                for i, op in enumerate(ops)
            ]
            progress = {
                "total": len(ops),
                "confirmed_count": 0,
                "pending_count": len(pending),
                "confirmed": [],
                "pending": pending,
                "all_signed": False,
            }
        card["countersign_progress"] = progress

    if item.get("auto_select_state"):
        card["auto_select_state"] = str(item["auto_select_state"])
    if item.get("auto_select_option"):
        card["auto_select_option"] = str(item["auto_select_option"])
    if item.get("auto_select_seconds") is not None:
        card["auto_select_seconds"] = int(item["auto_select_seconds"])
    if item.get("auto_select_at") is not None:
        card["auto_select_at"] = float(item["auto_select_at"])
    if isinstance(item.get("auto_select_meta"), dict):
        card["auto_select_meta"] = dict(item["auto_select_meta"])
    card["fallback_text"] = render_decision_card_fallback_text(card)
    return card


class DecisionInboxError(RuntimeError):
    """统一决策收件箱领域异常基类。"""


class DecisionNotFoundError(DecisionInboxError):
    """找不到对应的决策提案。"""


class InvalidDecisionTransitionError(DecisionInboxError):
    """违反 DecisionInboxState 状态机的非法跃迁或参数校验失败。"""


class DecisionConflictError(InvalidDecisionTransitionError):
    """并发竞争或幂等冲突导致的状态跃迁冲突（映射 HTTP 409）。"""


class UndoNotAllowedError(DecisionInboxError):
    """不可撤销的操作（终态/不可逆已落盘动作严禁伪撤销）。"""


def build_dedup_key(
    *,
    dedup_key: str | None = None,
    question: str,
    schedule_id: str | None = None,
    session_id: str | None = None,
    employee_id: str | None = None,
) -> str:
    """生成确定性的 ``dedup_key``。显式传入优先；否则按作用域 + 归一化问句生成稳定键。"""
    explicit = (dedup_key or "").strip()
    if explicit:
        return explicit
    scope = (
        (schedule_id or "").strip()
        or (session_id or "").strip()
        or (employee_id or "").strip()
        or "global"
    )
    normalized_q = " ".join(str(question or "").lower().split())[:120]
    digest = hashlib.sha256(normalized_q.encode("utf-8")).hexdigest()[:16]
    return f"{scope}:{digest}"


def _derive_risk_label(risk: str, irreversible: bool) -> str:
    if irreversible or risk == "high":
        return "高危不可逆"
    if risk == "medium":
        return "外发变更"
    return "常规待决"


def _normalize_options(
    options: list[dict[str, Any]] | None,
    *,
    action_type: str,
    recommended: str | None,
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for idx, opt in enumerate(options or []):
        if not isinstance(opt, dict):
            continue
        key = str(opt.get("key") or opt.get("id") or chr(65 + idx)).strip()
        label = str(opt.get("label") or key).strip()
        effect = str(opt.get("effect") or "").strip()
        is_rec = bool(opt.get("recommended")) or (
            recommended is not None and key == recommended
        )
        item_dict: dict[str, Any] = {
            "key": key,
            "label": label,
            "effect": effect,
            "recommended": is_rec,
        }
        if "reversible" in opt and isinstance(opt.get("reversible"), bool):
            item_dict["reversible"] = opt["reversible"]
        normalized.append(item_dict)
    if action_type == "binary" and not normalized:
        rec_key = (recommended or "approve").strip()
        normalized = [
            {
                "key": "approve",
                "label": "确认执行",
                "effect": "批准执行该提案描述的操作",
                "recommended": rec_key == "approve",
            },
            {
                "key": "reject",
                "label": "拒绝执行",
                "effect": "取消该提案，维持现状",
                "recommended": rec_key == "reject",
            },
        ]
    return normalized


class DecisionInboxService:
    """统一决策收件箱核心领域服务。"""

    def __init__(
        self,
        store: DecisionInboxStore | None = None,
        *,
        channel_deliverer: ChannelDeliverer | None = None,
    ) -> None:
        self._store = store if store is not None else DecisionInboxStore()
        self._channel_deliverer = channel_deliverer
        self._propose_contract = _get_propose_decision_contract()
        self._transition_contract = _get_transition_decision_contract()

        @ontological_action(self._propose_contract)
        def _exec_propose(
            *,
            proposal_id: str,  # noqa: ARG001
            dedup_key: str,  # noqa: ARG001
            action_type: str,  # noqa: ARG001
            risk: str,  # noqa: ARG001
            irreversible: bool,  # noqa: ARG001
            ttl_hours: float,  # noqa: ARG001
            title: str,  # noqa: ARG001
            recommended: str | None,  # noqa: ARG001
            source: str,  # noqa: ARG001
            payload_builder: Any,
        ) -> dict[str, Any]:
            return payload_builder()

        @ontological_action(self._transition_contract)
        def _exec_transition(
            *,
            proposal_id: str,  # noqa: ARG001
            from_state: str,  # noqa: ARG001
            to_state: str,
            action_verb: str,  # noqa: ARG001
            actor_principal: str,  # noqa: ARG001
            irreversible: bool,  # noqa: ARG001
            prior_inbox_state: str | None,  # noqa: ARG001
        ) -> str:
            return to_state

        self._exec_propose = _exec_propose
        self._exec_transition = _exec_transition

    @property
    def store(self) -> DecisionInboxStore:
        return self._store

    def propose(
        self,
        *,
        question: str,
        action_type: str = "single-choice",
        options: list[dict[str, Any]] | None = None,
        recommended: str | None = None,
        why: str = "",
        skip_reason: str = "",
        impact_scope: str = "",
        evidence: str = "",
        risk: str = "low",
        irreversible: bool = False,
        ttl_hours: float = DEFAULT_TTL_HOURS,
        dedup_key: str | None = None,
        source: str = "schedule",
        session_id: str | None = None,
        schedule_id: str | None = None,
        schedule_name: str | None = None,
        employee_id: str | None = None,
        employee_name: str | None = None,
        employee_color: str | None = None,
        draft: str | None = None,
        suggestion: str | None = None,
        conv_key: str | None = None,
        channel: str | None = None,
        reply_context: dict[str, Any] | None = None,
        external_message_id: str | None = None,
        deliver_to_channel: bool = True,
        require_all: bool = False,
        auto_select_after: int | None = None,
        auto_select_disabled: bool = False,
        from_who: str | None = None,
        has_visible_countdown_surface: bool | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = float(now if now is not None else time.time())
        clean_title = str(question or "").strip()
        if not clean_title:
            raise InvalidDecisionTransitionError("question 不能为空。")
        clean_type = str(action_type or "single-choice").strip()
        if clean_type not in DECISION_INBOX_ALLOWED_ACTION_TYPES:
            raise InvalidDecisionTransitionError(
                f"不支持的 action_type '{clean_type}'，允许：{sorted(DECISION_INBOX_ALLOWED_ACTION_TYPES)}"
            )
        clean_risk = str(risk or "low").strip().lower()
        if clean_risk not in DECISION_INBOX_ALLOWED_RISKS:
            raise InvalidDecisionTransitionError(
                f"不支持的 risk '{clean_risk}'，允许：{sorted(DECISION_INBOX_ALLOWED_RISKS)}"
            )
        if ttl_hours <= 0:
            raise InvalidDecisionTransitionError("ttl_hours 必须大于 0。")
        if irreversible and clean_risk == "low":
            clean_risk = "high"

        raw_source = str(source or "schedule").strip().lower()
        if raw_source == "session":
            clean_source = "session"
            source_label = "在线等待"
        elif raw_source == "channel_card":
            clean_source = "channel_card"
            source_label = "渠道交互卡"
        else:
            clean_source = "schedule"
            source_label = "定时任务跳过"

        clean_conv_key = (conv_key or "").strip() or None
        clean_channel = (channel or "").strip() or None
        clean_ext_msg_id = (external_message_id or "").strip() or None
        clean_reply_context = (
            dict(reply_context) if isinstance(reply_context, dict) and reply_context else None
        )
        effective_require_all = bool(require_all) or bool(
            isinstance(clean_reply_context, dict) and clean_reply_context.get("require_all")
        )
        if effective_require_all:
            rc_ops = [
                str(x).strip()
                for x in (
                    (clean_reply_context or {}).get("allowed_operators")
                    or (clean_reply_context or {}).get("allowed_senders")
                    or []
                )
                if str(x or "").strip()
            ]
            if rc_ops:
                clean_reply_context = dict(clean_reply_context or {})
                clean_reply_context["require_all"] = True
                if not isinstance(clean_reply_context.get("countersign_records"), (list, dict)):
                    clean_reply_context["countersign_records"] = []
            elif isinstance(clean_reply_context, dict):
                clean_reply_context.pop("require_all", None)
                clean_reply_context.pop("countersign_records", None)
                if not clean_reply_context:
                    clean_reply_context = None

        clean_rec = str(recommended).strip() if recommended else None
        norm_options = _normalize_options(
            options, action_type=clean_type, recommended=clean_rec
        )
        if clean_rec is None:
            clean_rec = next(
                (str(o["key"]) for o in norm_options if o.get("recommended")),
                None,
            )

        # ── 校验并计算可见倒计时自动选布防参数（本体唯一策略真源 + 双层安全门禁） ──
        pol = load_auto_select_policy()
        surface_ready = (
            bool(has_visible_countdown_surface)
            if has_visible_countdown_surface is not None
            else _channel_has_visible_countdown_surface(clean_channel)
        )
        armed_opt: str | None = None
        armed_seconds: int | None = None
        armed_at: float | None = None
        armed_state: str = "none"
        armed_meta: dict[str, Any] | None = None

        if auto_select_after is not None and auto_select_disabled:
            raise InvalidDecisionTransitionError(
                "auto_select_after 与 auto_select_disabled 互斥，不能同时生效。"
            )
        if auto_select_after is not None:
            # 显式传参必须先过全量安全护栏，违规直接报错，严禁静默吞参
            valid_rec, valid_sec = validate_auto_select_request(
                action_type=clean_type,
                options=norm_options,
                recommended=clean_rec,
                auto_select_after=auto_select_after,
                from_who=from_who,
                irreversible=bool(irreversible),
                policy=pol,
            )
            if surface_ready:
                armed_opt = valid_rec
                armed_seconds = valid_sec
                armed_at = ts + float(valid_sec)
                armed_state = "armed"
                armed_meta = {"source": "explicit_card", "armed_at": ts}
            else:
                armed_state = "none"
                armed_meta = {"skipped_reason": "no_visible_countdown_surface"}
        elif not auto_select_disabled and surface_ready:
            # 零先验默认关闭；仅当用户在 config.json -> decision_auto_select 主动开启时尝试按安全护栏自动布防
            global_enabled = bool(pol.default_enabled)
            global_seconds = int(pol.default_seconds)
            try:
                from frago.init.config_manager import get_decision_auto_select_settings

                user_pref = get_decision_auto_select_settings()
                global_enabled = bool(user_pref.enabled)
                global_seconds = int(user_pref.default_seconds)
            except Exception:
                pass
            if global_enabled:
                try:
                    valid_rec, valid_sec = validate_auto_select_request(
                        action_type=clean_type,
                        options=norm_options,
                        recommended=clean_rec,
                        auto_select_after=global_seconds,
                        from_who=from_who,
                        irreversible=bool(irreversible),
                        policy=pol,
                    )
                    armed_opt = valid_rec
                    armed_seconds = valid_sec
                    armed_at = ts + float(valid_sec)
                    armed_state = "armed"
                    armed_meta = {"source": "global_default", "armed_at": ts}
                except InvalidDecisionTransitionError:
                    # 全局默认仅对合规范的可逆单选推荐卡生效；不合规卡片安静走人工确认
                    pass

        resolved_dedup_key = build_dedup_key(
            dedup_key=dedup_key,
            question=clean_title,
            schedule_id=schedule_id,
            session_id=session_id or clean_conv_key,
            employee_id=employee_id,
        )

        # 先做一次超期收口，避免聚合到已经超期的历史条目上
        self.sweep_expired(now=ts)

        existing = self._store.find_active_by_dedup_key(resolved_dedup_key)
        is_dedup = existing is not None
        target_id = existing["proposal_id"] if existing is not None else f"dec_{uuid.uuid4().hex[:12]}"

        def _build_and_save() -> dict[str, Any]:
            if existing is not None:
                selected_opt = existing.get("selected_opt") or clean_rec or (
                    norm_options[0]["key"] if norm_options else None
                )
                if clean_reply_context:
                    existing_rc = (
                        existing.get("reply_context")
                        if isinstance(existing.get("reply_context"), dict)
                        else {}
                    )
                    merged_rc: dict[str, Any] | None = {**existing_rc, **clean_reply_context}
                    for k in (
                        "secret_profile",
                        "allowed_operators",
                        "allowed_operator_labels",
                        "allowed_senders",
                        "require_all",
                        "countersign_records",
                        "card_meta",
                    ):
                        if (existing_rc.get(k) and not merged_rc.get(k)) or (
                            k in ("countersign_records", "card_meta")
                            and k in existing_rc
                            and merged_rc.get(k) is None
                        ):
                            merged_rc[k] = existing_rc[k]
                else:
                    merged_rc = existing.get("reply_context")
                candidate = {
                    **existing,
                    "action_type": clean_type,
                    "risk": clean_risk,
                    "risk_label": _derive_risk_label(clean_risk, irreversible),
                    "irreversible": bool(irreversible),
                    "title": clean_title,
                    "summary": str(why or existing.get("summary") or clean_title).strip(),
                    "why": str(why or existing.get("why") or "").strip(),
                    "skip_reason": str(skip_reason or existing.get("skip_reason") or "").strip(),
                    "impact_scope": str(impact_scope or existing.get("impact_scope") or "").strip(),
                    "evidence": str(evidence or existing.get("evidence") or "").strip(),
                    "options": norm_options or existing.get("options") or [],
                    "recommended": clean_rec if clean_rec is not None else existing.get("recommended"),
                    "selected_opt": selected_opt,
                    "draft": draft if draft is not None else existing.get("draft"),
                    "suggestion": suggestion if suggestion is not None else existing.get("suggestion"),
                    "session_id": session_id or existing.get("session_id"),
                    "schedule_id": schedule_id or existing.get("schedule_id"),
                    "schedule_name": schedule_name or existing.get("schedule_name"),
                    "employee_id": employee_id or existing.get("employee_id"),
                    "employee_name": employee_name or existing.get("employee_name"),
                    "employee_color": employee_color or existing.get("employee_color"),
                    "conv_key": clean_conv_key or existing.get("conv_key"),
                    "channel": clean_channel or existing.get("channel"),
                    "external_message_id": clean_ext_msg_id or existing.get("external_message_id"),
                    "reply_context": merged_rc,
                    # 关键不变量：去重命中时严禁重置 created_at/expires_at，不把 snoozed 翻回 pending，
                    # 也不把已取消/终态倒计时复活回 armed
                    "status": existing["status"],
                    "created_at": existing["created_at"],
                    "expires_at": existing["expires_at"],
                    "updated_at": ts,
                    "last_seen_at": ts,
                    "occurrence_count": int(existing.get("occurrence_count", 1)) + 1,
                    "auto_select_option": existing.get("auto_select_option"),
                    "auto_select_seconds": existing.get("auto_select_seconds"),
                    "auto_select_at": existing.get("auto_select_at"),
                    "auto_select_state": existing.get("auto_select_state") or "none",
                    "auto_select_last_patched_at": existing.get("auto_select_last_patched_at"),
                    "auto_select_meta": existing.get("auto_select_meta"),
                }
            else:
                selected_opt = clean_rec or (norm_options[0]["key"] if norm_options else None)
                candidate = {
                    "proposal_id": target_id,
                    "dedup_key": resolved_dedup_key,
                    "source": clean_source,
                    "source_label": source_label,
                    "action_type": clean_type,
                    "risk": clean_risk,
                    "risk_label": _derive_risk_label(clean_risk, irreversible),
                    "irreversible": bool(irreversible),
                    "title": clean_title,
                    "summary": str(why or clean_title).strip(),
                    "why": str(why or "").strip(),
                    "skip_reason": str(skip_reason or "").strip(),
                    "impact_scope": str(impact_scope or "").strip(),
                    "evidence": str(evidence or "").strip(),
                    "options": norm_options,
                    "recommended": clean_rec,
                    "selected_opt": selected_opt,
                    "draft": draft,
                    "suggestion": suggestion,
                    "session_id": (session_id or "").strip() or None,
                    "schedule_id": (schedule_id or "").strip() or None,
                    "schedule_name": (schedule_name or "").strip() or None,
                    "employee_id": (employee_id or "").strip() or None,
                    "employee_name": (employee_name or "").strip() or None,
                    "employee_color": (employee_color or "").strip() or None,
                    "conv_key": clean_conv_key,
                    "channel": clean_channel,
                    "external_message_id": clean_ext_msg_id,
                    "reply_context": clean_reply_context,
                    "idempotency_key": None,
                    "auto_select_option": armed_opt,
                    "auto_select_seconds": armed_seconds,
                    "auto_select_at": armed_at,
                    "auto_select_state": armed_state,
                    "auto_select_last_patched_at": None,
                    "auto_select_meta": armed_meta,
                    "status": "pending",
                    "ttl_hours": float(ttl_hours),
                    "created_at": ts,
                    "updated_at": ts,
                    "last_seen_at": ts,
                    "expires_at": ts + float(ttl_hours) * 3600.0,
                    "occurrence_count": 1,
                    "last_reversible_from_state": None,
                    "resolution": None,
                    "schedule_notified_at": None,
                }

            # Gate 2/3 本体影子投影校验
            project_decision_inbox_item_dict(candidate)
            saved = self._store.upsert(
                candidate,
                event_type="proposal_deduped" if is_dedup else "proposal_created",
                event_detail={"occurrence_count": candidate["occurrence_count"]},
            )
            return {**saved, "deduped": is_dedup}

        try:
            saved = self._exec_propose(
                proposal_id=target_id,
                dedup_key=resolved_dedup_key,
                action_type=clean_type,
                risk=clean_risk,
                irreversible=bool(irreversible),
                ttl_hours=float(ttl_hours),
                title=clean_title,
                recommended=clean_rec,
                source=clean_source,
                payload_builder=_build_and_save,
            )
        except ActionContractError as exc:
            raise InvalidDecisionTransitionError(str(exc)) from exc

        if (
            deliver_to_channel
            and clean_conv_key
            and clean_channel
            and clean_channel != "cli"
            and not saved.get("external_message_id")
        ):
            deliverer = (
                self._channel_deliverer
                if self._channel_deliverer is not None
                else _DEFAULT_CHANNEL_DELIVERER
            )
            if deliverer is not None:
                try:
                    delivery_res = deliverer(saved)
                except Exception:
                    logger.warning(
                        "Channel delivery hook failed for proposal %s (conv=%s, channel=%s)",
                        saved["proposal_id"],
                        clean_conv_key,
                        clean_channel,
                        exc_info=True,
                    )
                    delivery_res = None
                if isinstance(delivery_res, dict):
                    ext_id = delivery_res.get("external_message_id") or delivery_res.get("message_id")
                    if ext_id:
                        bound = self._store.update_delivery_binding(
                            saved["proposal_id"],
                            external_message_id=str(ext_id),
                            channel=clean_channel,
                            conv_key=clean_conv_key,
                            reply_context=clean_reply_context,
                        )
                        if bound is not None:
                            saved = {**bound, "deduped": is_dedup}
        return saved

    def register_channel_card(
        self,
        *,
        card: dict[str, Any],
        conv_key: str,
        channel: str,
        turn_marker: str | None = None,
        reply_context: dict[str, Any] | None = None,
        session_id: str | None = None,
        employee_id: str | None = None,
        ttl_hours: float = DEFAULT_TTL_HOURS,
        now: float | None = None,
    ) -> dict[str, Any]:
        """为即将外发到渠道的结构化决策卡登记唯一单真源条目（分配 ``dec_<hex12>``）。"""
        clean_conv = str(conv_key or "").strip()
        clean_channel = str(channel or "").strip()
        if not clean_conv or not clean_channel:
            raise InvalidDecisionTransitionError("register_channel_card 需要非空的 conv_key 与 channel。")

        action_type = str(card.get("action_type") or card.get("type") or "single-choice").strip()
        if action_type not in DECISION_INBOX_ALLOWED_ACTION_TYPES:
            action_type = "single-choice" if card.get("options") else "text-answer"

        options = [o for o in (card.get("options") or []) if isinstance(o, dict)]
        question = str(card.get("question") or card.get("title") or "").strip()
        if not question:
            question = "需要你的决策确认"
        why = str(card.get("why") or "").strip()
        recommended = card.get("recommended")
        irreversible = bool(card.get("irreversible")) or any(
            opt.get("reversible") is False for opt in options
        )
        risk = "high" if irreversible else "medium"
        suggestions_raw = card.get("suggestions")
        suggestion_str: str | None = None
        if isinstance(suggestions_raw, list):
            cleaned_sugs = [str(s).strip() for s in suggestions_raw if str(s).strip()]
            suggestion_str = " / ".join(cleaned_sugs) if cleaned_sugs else None
        elif isinstance(card.get("suggestion"), str) and card["suggestion"].strip():
            suggestion_str = card["suggestion"].strip()

        clean_marker = (turn_marker or "").strip()
        clean_sid = (session_id or "").strip() or None
        if clean_marker:
            dedup_key = (
                f"channel:{clean_conv}:{clean_sid}:{clean_marker}"
                if clean_sid
                else f"channel:{clean_conv}:{clean_marker}"
            )
        else:
            dedup_key = build_dedup_key(
                question=question,
                session_id=clean_sid or clean_conv,
                employee_id=employee_id,
            )

        merged_reply_context = resolve_allowed_operators_for_reply_context(
            reply_context,
            card.get("allowed_operators"),
            card.get("allowed_operator_labels"),
            context_tag=f"conv_key={clean_conv}",
        )
        req_all = bool(card.get("require_all")) and bool(
            merged_reply_context.get("allowed_operators")
        )
        if req_all:
            merged_reply_context["require_all"] = True
            if not isinstance(merged_reply_context.get("countersign_records"), (list, dict)):
                merged_reply_context["countersign_records"] = []
            card_meta: dict[str, Any] = {}
            if card.get("multi") is True:
                card_meta["multi"] = True
            if card.get("allow_note") is True:
                card_meta["allow_note"] = True
            for meta_key in ("from", "request", "changes", "title"):
                if card.get(meta_key):
                    card_meta[meta_key] = card[meta_key]
            merged_reply_context["card_meta"] = card_meta

        return self.propose(
            question=question,
            action_type=action_type,
            options=options or None,
            recommended=str(recommended).strip() if recommended else None,
            why=why,
            risk=risk,
            irreversible=irreversible,
            ttl_hours=ttl_hours,
            dedup_key=dedup_key,
            source="channel_card",
            session_id=session_id,
            employee_id=employee_id,
            draft=card.get("draft"),
            suggestion=suggestion_str,
            conv_key=clean_conv,
            channel=clean_channel,
            reply_context=merged_reply_context or None,
            deliver_to_channel=False,
            require_all=req_all,
            auto_select_after=card.get("auto_select_after"),
            auto_select_disabled=bool(card.get("auto_select_disabled", False)),
            from_who=card.get("from"),
            has_visible_countdown_surface=_channel_has_visible_countdown_surface(clean_channel),
            now=now,
        )

    def bind_delivery_result(
        self,
        proposal_id: str,
        *,
        external_message_id: str | None = None,
        channel: str | None = None,
        conv_key: str | None = None,
        reply_context: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """回写外发渠道消息 ID 与回复上下文绑定。"""
        return self._store.update_delivery_binding(
            proposal_id,
            external_message_id=external_message_id,
            channel=channel,
            conv_key=conv_key,
            reply_context=reply_context,
        )

    def sweep_expired(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """对超期活跃提案执行保守收口（不可逆或无推荐项安全中止；可逆且有推荐项按推荐项落盘）。"""
        ts = float(now if now is not None else time.time())
        active = self._store.list_all(statuses=("pending", "snoozed"))
        expired_items: list[dict[str, Any]] = []
        for item in active:
            if float(item["expires_at"]) > ts:
                continue
            from_state = str(item["status"])
            try:
                self._exec_transition(
                    proposal_id=item["proposal_id"],
                    from_state=from_state,
                    to_state="expired",
                    action_verb="expire",
                    actor_principal="PrimarySchedulerRole",
                    irreversible=bool(item.get("irreversible")),
                    prior_inbox_state=from_state,
                )
            except ActionContractError as exc:
                logger.warning(
                    "Decision inbox sweep_expired skipped proposal %s (from=%s): %s",
                    item.get("proposal_id"),
                    from_state,
                    exc,
                )
                continue
            rec = item.get("recommended")
            if (not item.get("irreversible")) and rec:
                resolution = {
                    "mode": "ttl_recommended_fallback",
                    "choice": rec,
                    "note": f"超过 {float(item.get('ttl_hours', DEFAULT_TTL_HOURS)):g} 小时未拍板，已按推荐项「{rec}」保守收口",
                    "actor": "system_ttl",
                    "decided_at": ts,
                }
            else:
                resolution = {
                    "mode": "ttl_safe_hold",
                    "choice": None,
                    "note": "安全维持原状（超期未拍板，不可逆或无推荐项操作严禁自动执行）",
                    "actor": "system_ttl",
                    "decided_at": ts,
                }
            updated_auto_state = (
                "superseded"
                if item.get("auto_select_state") == "armed"
                else (item.get("auto_select_state") or "none")
            )
            updated = {
                **item,
                "status": "expired",
                "updated_at": ts,
                "last_reversible_from_state": None,
                "resolution": resolution,
                "auto_select_state": updated_auto_state,
            }
            project_decision_inbox_item_dict(updated)
            saved = self._store.upsert(
                updated,
                event_type="proposal_expired",
                event_detail={"resolution_mode": resolution["mode"]},
            )
            expired_items.append(saved)
        return expired_items

    def get(self, proposal_id: str, *, now: float | None = None) -> dict[str, Any]:
        self.sweep_expired(now=now)
        item = self._store.get(proposal_id)
        if item is None:
            raise DecisionNotFoundError(f"找不到决策提案：{proposal_id}")
        return item

    def list_items(
        self,
        *,
        statuses: tuple[str, ...] | None = None,
        source: str | None = None,
        schedule_id: str | None = None,
        conv_key: str | None = None,
        session_id: str | None = None,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        self.sweep_expired(now=now)
        return self._store.list_all(
            statuses=statuses,
            source=source,
            schedule_id=schedule_id,
            conv_key=conv_key,
            session_id=session_id,
        )

    def _apply_transition(
        self,
        proposal_id: str,
        *,
        to_state: str,
        action_verb: str,
        actor: str = "human",
        actor_principal: str = "HumanPrincipal",
        resolution: dict[str, Any] | None = None,
        reversible_from: str | None = None,
        selected_opt: str | None = None,
        idempotency_key: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = float(now if now is not None else time.time())
        self.sweep_expired(now=ts)
        item = self._store.get(proposal_id)
        if item is None:
            raise DecisionNotFoundError(f"找不到决策提案：{proposal_id}")
        from_state = str(item["status"])
        if not is_legal_decision_inbox_transition(from_state, to_state):
            raise DecisionConflictError(
                f"提案 {proposal_id} 当前状态为 '{from_state}'，无法执行 '{action_verb}' 跃迁至 '{to_state}'。"
            )
        try:
            self._exec_transition(
                proposal_id=proposal_id,
                from_state=from_state,
                to_state=to_state,
                action_verb=action_verb,
                actor_principal=actor_principal,
                irreversible=bool(item.get("irreversible")),
                prior_inbox_state=from_state,
            )
        except ActionContractError as exc:
            raise InvalidDecisionTransitionError(str(exc)) from exc

        clean_idem = (idempotency_key or "").strip() or None
        cur_auto_state = str(item.get("auto_select_state") or "none")
        next_auto_state = cur_auto_state
        next_auto_meta = (
            dict(item["auto_select_meta"])
            if isinstance(item.get("auto_select_meta"), dict)
            else None
        )
        if cur_auto_state == "armed":
            if to_state == "snoozed":
                # 搁置即暂停自动选；恢复待决或撤销搁置后严禁自动复活
                next_auto_state = "cancelled"
                next_auto_meta = {
                    **(next_auto_meta or {}),
                    "reason": "snoozed",
                    "actor": actor,
                    "cancelled_at": ts,
                }
            elif to_state in {"resolved", "rejected", "superseded", "expired"}:
                next_auto_state = "superseded"
                next_auto_meta = {
                    **(next_auto_meta or {}),
                    "reason": f"terminated_by_{action_verb}",
                    "actor": actor,
                    "terminated_at": ts,
                }
        updated = {
            **item,
            "status": to_state,
            "updated_at": ts,
            "last_reversible_from_state": reversible_from,
            "resolution": resolution if resolution is not None else item.get("resolution"),
            "selected_opt": selected_opt if selected_opt is not None else item.get("selected_opt"),
            "idempotency_key": clean_idem if clean_idem is not None else item.get("idempotency_key"),
            "auto_select_state": next_auto_state,
            "auto_select_meta": next_auto_meta,
        }
        project_decision_inbox_item_dict(updated)
        outcome, saved = self._store.conditional_transition(
            proposal_id,
            expected_status=from_state,
            updated_item=updated,
            event_type=f"proposal_{action_verb}",
            event_detail={"from_state": from_state, "to_state": to_state, "actor": actor},
        )
        if outcome == "not_found":
            raise DecisionNotFoundError(f"找不到决策提案：{proposal_id}")
        if outcome == "conflict" or saved is None:
            cur_status = (saved or {}).get("status")
            raise DecisionConflictError(
                f"提案 {proposal_id} 已被并发更新为 '{cur_status}'，无法重复执行 '{action_verb}'。"
            )
        return saved

    def resolve(
        self,
        proposal_id: str,
        *,
        choice: str | None = None,
        choices: list[str] | None = None,
        answer_text: str | None = None,
        note: str | None = None,
        actor: str = "human",
        idempotency_key: str | None = None,
        resolution_mode: str = "human_approve",
        participants: list[dict[str, Any]] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = float(now if now is not None else time.time())
        item = self.get(proposal_id, now=ts)
        receipt_id = f"receipt_{uuid.uuid4().hex[:12]}"
        if resolution_mode == "countersign_all":
            chosen = choice
            resolution: dict[str, Any] = {
                "mode": "countersign_all",
                "choice": chosen,
                "choices": list(choices) if choices else [],
                "answer_text": (answer_text or "").strip() or None,
                "note": (note or "").strip() or None,
                "actor": actor,
                "decided_at": ts,
                "receipt_id": receipt_id,
                "participants": list(participants or []),
            }
        else:
            chosen = choice
            if chosen is None and choices:
                chosen = ",".join(str(c) for c in choices if str(c).strip())
            if chosen is None and answer_text:
                chosen = answer_text.strip()
            if chosen is None:
                chosen = item.get("selected_opt") or item.get("recommended")
            resolution = {
                "mode": resolution_mode,
                "choice": chosen,
                "choices": list(choices) if choices else ([chosen] if chosen else []),
                "answer_text": (answer_text or "").strip() or None,
                "note": (note or "").strip() or None,
                "actor": actor,
                "decided_at": ts,
                "receipt_id": receipt_id,
            }
        return self._apply_transition(
            proposal_id,
            to_state="resolved",
            action_verb="resolve",
            actor=actor,
            resolution=resolution,
            reversible_from=None,
            selected_opt=chosen,
            idempotency_key=idempotency_key,
            now=ts,
        )

    def resolve_idempotent(
        self,
        proposal_id: str,
        *,
        choice: str | None = None,
        choices: list[str] | None = None,
        answer_text: str | None = None,
        note: str | None = None,
        actor: str = "human",
        idempotency_key: str | None = None,
        resolution_mode: str = "human_approve",
        participants: list[dict[str, Any]] | None = None,
        now: float | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """带幂等键的原子批复：同 ``idempotency_key`` 重放返回 ``(item, True)``，并发竞争抛出 ``DecisionConflictError``。"""
        ts = float(now if now is not None else time.time())
        clean_idem = (idempotency_key or "").strip() or None
        self.sweep_expired(now=ts)
        if clean_idem:
            existing = self._store.find_by_idempotency_key(clean_idem)
            if (
                existing is not None
                and existing["proposal_id"] == proposal_id
                and existing["status"] == "resolved"
            ):
                return existing, True
        try:
            saved = self.resolve(
                proposal_id,
                choice=choice,
                choices=choices,
                answer_text=answer_text,
                note=note,
                actor=actor,
                idempotency_key=clean_idem,
                resolution_mode=resolution_mode,
                participants=participants,
                now=ts,
            )
            return saved, False
        except DecisionConflictError:
            if clean_idem:
                latest = self._store.get(proposal_id)
                if (
                    latest is not None
                    and latest.get("idempotency_key") == clean_idem
                    and latest.get("status") == "resolved"
                ):
                    return latest, True
            raise

    def submit_countersign(
        self,
        proposal_id: str,
        *,
        operator_id: str,
        operator_label: str,
        selected_keys: list[str] | tuple[str, ...] = (),
        text: str = "",
        idempotency_key: str | None = None,
        now: float | None = None,
    ) -> tuple[dict[str, Any], bool, bool, dict[str, Any]]:
        """原子记录单人会签确认；凑齐全员时经由本体契约 ``resolve_idempotent`` 原子结案。

        返回 ``(item, already_signed, all_signed, progress)``。
        """
        ts = float(now if now is not None else time.time())
        self.sweep_expired(now=ts)
        rec = self._store.record_countersign_submission(
            proposal_id,
            operator_id=operator_id,
            operator_label=operator_label,
            selected_keys=list(selected_keys or []),
            text=text,
            idempotency_key=idempotency_key,
            now=ts,
        )
        if rec.outcome == "not_found" or rec.item is None:
            raise DecisionNotFoundError(f"找不到决策提案：{proposal_id}")
        if rec.outcome == "conflict":
            raise DecisionConflictError(
                f"提案 {proposal_id} 当前状态为 '{rec.item.get('status')}'，无法继续会签。"
            )
        if rec.outcome == "forbidden":
            raise InvalidDecisionTransitionError(
                f"操作人 {operator_id} 不在提案 {proposal_id} 的允许会签名单内。"
            )
        assert rec.progress is not None
        if rec.already_signed or not rec.all_signed:
            return rec.item, rec.already_signed, False, rec.progress

        participants = [
            {
                "operator_id": entry["operator_id"],
                "operator_label": entry["label"],
                "selected_keys": list(entry["selected_keys"]),
                "text": entry["text"],
                "choice_summary": entry["choice_summary"],
                "signed_at": entry["signed_at"],
            }
            for entry in rec.progress["confirmed"]
        ]
        summary_lines = [
            f"全员会签完成（{rec.progress['confirmed_count']}/{rec.progress['total']}）："
        ]
        for part in participants:
            summary_lines.append(f"- {part['operator_label']}：{part['choice_summary']}")
        summary_text = "\n".join(summary_lines)
        actors_display = "、".join(p["operator_label"] for p in participants) or operator_label

        resolved_item, _replayed = self.resolve_idempotent(
            proposal_id,
            answer_text=summary_text,
            actor=actors_display,
            idempotency_key=idempotency_key,
            resolution_mode="countersign_all",
            participants=participants,
            now=ts,
        )
        return resolved_item, False, True, rec.progress

    def reject(
        self,
        proposal_id: str,
        *,
        note: str | None = None,
        actor: str = "human",
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = float(now if now is not None else time.time())
        receipt_id = f"receipt_{uuid.uuid4().hex[:12]}"
        resolution = {
            "mode": "human_reject",
            "choice": None,
            "note": (note or "").strip() or "人类驳回执行",
            "actor": actor,
            "decided_at": ts,
            "receipt_id": receipt_id,
        }
        return self._apply_transition(
            proposal_id,
            to_state="rejected",
            action_verb="reject",
            actor=actor,
            resolution=resolution,
            reversible_from=None,
            now=ts,
        )

    def snooze(
        self,
        proposal_id: str,
        *,
        actor: str = "human",
        now: float | None = None,
    ) -> dict[str, Any]:
        return self._apply_transition(
            proposal_id,
            to_state="snoozed",
            action_verb="snooze",
            actor=actor,
            reversible_from="pending",
            now=now,
        )

    def unsnooze(
        self,
        proposal_id: str,
        *,
        actor: str = "human",
        now: float | None = None,
    ) -> dict[str, Any]:
        return self._apply_transition(
            proposal_id,
            to_state="pending",
            action_verb="unsnooze",
            actor=actor,
            reversible_from="snoozed",
            now=now,
        )

    def undo(
        self,
        proposal_id: str,
        *,
        actor: str = "human",
        now: float | None = None,
    ) -> dict[str, Any]:
        """仅支持可逆状态切换（pending ↔ snoozed）；已批复/已驳回/超期终态严格拒绝对外伪撤销。"""
        ts = float(now if now is not None else time.time())
        item = self.get(proposal_id, now=ts)
        status = str(item["status"])
        prev = item.get("last_reversible_from_state")
        if status not in {"pending", "snoozed"} or prev not in {"pending", "snoozed"} or prev == status:
            raise UndoNotAllowedError(
                f"提案 {proposal_id} 当前状态为 '{status}'，仅搁置/恢复待决切换支持撤销，已落盘或不可逆动作严禁伪撤销。"
            )
        verb = "unsnooze" if prev == "pending" else "snooze"
        return self._apply_transition(
            proposal_id,
            to_state=prev,
            action_verb=verb,
            actor=actor,
            reversible_from=None,
            now=ts,
        )

    def list_armed_auto_select(self) -> list[dict[str, Any]]:
        """只读列出所有处于 pending + armed 倒计时状态的提案。"""
        return self._store.list_armed_auto_select()

    def record_auto_select_patched(self, proposal_id: str, patched_at: float) -> None:
        """记录倒计时阶梯原地刷新时间戳。"""
        self._store.update_auto_select_patched_at(proposal_id, patched_at)

    def cancel_auto_select(
        self,
        proposal_id: str,
        *,
        actor: str = "human",
        reason: str = "human_cancelled",
        now: float | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """原子取消布防中的自动选倒计时（卡片保持 ``pending`` 可供人工手动拍板）。

        返回 ``("cancelled", updated_item)`` 或 ``("already_inactive", current_item)``。
        """
        ts = float(now if now is not None else time.time())
        item = self.get(proposal_id, now=ts)
        if item["status"] != "pending" or item.get("auto_select_state") != "armed":
            return "already_inactive", item
        prev_meta = (
            dict(item["auto_select_meta"])
            if isinstance(item.get("auto_select_meta"), dict)
            else {}
        )
        next_meta = {
            **prev_meta,
            "reason": reason,
            "actor": actor,
            "cancelled_at": ts,
        }
        outcome, saved = self._store.cas_cancel_auto_select(
            proposal_id,
            meta=next_meta,
            updated_at=ts,
            event_detail={"reason": reason, "actor": actor},
        )
        if outcome == "not_found" or saved is None:
            raise DecisionNotFoundError(f"找不到决策提案：{proposal_id}")
        if outcome == "conflict":
            return "already_inactive", saved
        return "cancelled", saved

    def trigger_auto_select_if_due(
        self,
        proposal_id: str,
        *,
        now: float | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """到期检查并执行原子抢占自动选（含跨重启离线宽限窗安全退让与零伪造人类回执红线）。

        返回值：
        - ``("not_found", None)``：条目不存在；
        - ``("inactive", item)``：非 ``pending + armed``；
        - ``("not_due", item)``：尚未到达 ``auto_select_at``；
        - ``("offline_cancelled", saved)``：超时超过 ``grace_window_seconds``，安全退回人工待决；
        - ``("triggered", saved)``：原子 CAS 成功采纳可逆推荐项（主体 ``PrimarySchedulerRole``，无 ``HumanDecisionReceipt``）；
        - ``("conflict", current)``：毫秒级并发下已被人类操作/取消抢先。
        """
        ts = float(now if now is not None else time.time())
        item = self._store.get(proposal_id)
        if item is None:
            return "not_found", None
        if item["status"] != "pending" or item.get("auto_select_state") != "armed":
            return "inactive", item
        due_at = item.get("auto_select_at")
        if due_at is None:
            return "inactive", item
        if ts < float(due_at):
            return "not_due", item

        pol = load_auto_select_policy()
        # 1. 跨重启/休眠宽限窗校验：离线超窗绝不突袭补执行，安全退回人工待决
        if (ts - float(due_at)) > float(pol.grace_window_seconds):
            status_out, saved = self.cancel_auto_select(
                proposal_id,
                actor="system_auto_select",
                reason="offline_grace_exceeded",
                now=ts,
            )
            if status_out == "cancelled":
                return "offline_cancelled", saved
            return "conflict", saved

        # 2. 二次安全复核（防脏数据突破不可逆红线）
        opt_key = str(item.get("auto_select_option") or item.get("recommended") or "").strip()
        options = [o for o in (item.get("options") or []) if isinstance(o, dict)]
        try:
            validate_auto_select_request(
                action_type=str(item.get("action_type") or ""),
                options=options,
                recommended=opt_key,
                auto_select_after=int(item.get("auto_select_seconds") or pol.default_seconds),
                irreversible=bool(item.get("irreversible")),
                policy=pol,
            )
        except InvalidDecisionTransitionError:
            _, saved = self.cancel_auto_select(
                proposal_id,
                actor="system_auto_select",
                reason="safety_guard_aborted",
                now=ts,
            )
            return "offline_cancelled", saved

        # 3. 本体动作契约（发起主体严格为 PrimarySchedulerRole，绝不冒充 HumanPrincipal）
        try:
            self._exec_transition(
                proposal_id=proposal_id,
                from_state="pending",
                to_state="resolved",
                action_verb="resolve",
                actor_principal="PrimarySchedulerRole",
                irreversible=False,
                prior_inbox_state="pending",
            )
        except ActionContractError:
            return "conflict", self._store.get(proposal_id)

        # 4. 构造不含 receipt_id 的系统自动选决议，并通过本体投影验证 receipt is None
        resolution = {
            "mode": "auto_select_countdown",
            "choice": opt_key,
            "choices": [opt_key],
            "answer_text": None,
            "note": None,
            "actor": "system_auto_select",
            "principal_kind": "system_auto_select",
            "decided_at": ts,
        }
        prev_meta = (
            dict(item["auto_select_meta"])
            if isinstance(item.get("auto_select_meta"), dict)
            else {}
        )
        next_meta = {
            **prev_meta,
            "triggered_at": ts,
            "triggered_option": opt_key,
        }
        updated = {
            **item,
            "status": "resolved",
            "auto_select_state": "triggered",
            "selected_opt": opt_key,
            "resolution": resolution,
            "auto_select_meta": next_meta,
            "last_reversible_from_state": None,
            "updated_at": ts,
        }
        proj = project_decision_inbox_item_dict(updated)
        if proj.receipt is not None:
            raise InvalidDecisionTransitionError(
                "系统倒计时自动选严禁生成 HumanDecisionReceipt。"
            )

        outcome, saved = self._store.cas_trigger_auto_select(
            proposal_id,
            updated_item=updated,
            event_detail={"choice": opt_key, "mode": "auto_select_countdown"},
        )
        if outcome == "ok" and saved is not None:
            return "triggered", saved
        return "conflict", saved

    def supersede(
        self,
        proposal_id: str,
        *,
        reason: str | None = None,
        actor: str = "system",
        now: float | None = None,
    ) -> dict[str, Any]:
        """经由本体契约将活跃提案（pending/snoozed）跃迁为 superseded 终态。"""
        ts = float(now if now is not None else time.time())
        resolution = {
            "mode": "superseded",
            "choice": None,
            "note": (reason or "").strip() or "原待决轮次已被新上下文替代",
            "actor": actor,
            "decided_at": ts,
        }
        principal = "PrimarySchedulerRole" if actor == "system" else "HumanPrincipal"
        return self._apply_transition(
            proposal_id,
            to_state="superseded",
            action_verb="supersede",
            actor=actor,
            actor_principal=principal,
            resolution=resolution,
            reversible_from=None,
            now=ts,
        )

    def supersede_pending_for_conv(
        self,
        *,
        conv_key: str | None = None,
        session_id: str | None = None,
        reason: str = "同会话已有新回复，原待决卡片自动失效",
        actor: str = "system",
        exclude_proposal_id: str | None = None,
        respect_channel_policy: bool = True,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """将同一会话（``conv_key`` 或 ``session_id``）下符合渠道策略的其余活跃提案批量置为 ``superseded``。

        默认遵守本体 ``ChannelRenderingCapability.decision_card_auto_supersede_on_new_message``：
        飞书等外部异步消息渠道的持久化交互卡片（含私聊、群聊指定人、全员会签、定时推卡）不会被自动作废，
        仅单人线性工作台面（``webui``）的待决条目或影子记录随新轮自动替代。
        """
        clean_conv = (conv_key or "").strip() or None
        clean_sid = (session_id or "").strip() or None
        if not clean_conv and not clean_sid:
            return []

        ts = float(now if now is not None else time.time())
        self.sweep_expired(now=ts)

        candidates: dict[str, dict[str, Any]] = {}
        if clean_conv:
            for item in self._store.list_all(statuses=("pending", "snoozed"), conv_key=clean_conv):
                candidates[item["proposal_id"]] = item
        if clean_sid:
            for item in self._store.list_all(statuses=("pending", "snoozed"), session_id=clean_sid):
                candidates[item["proposal_id"]] = item

        superseded: list[dict[str, Any]] = []
        for pid, item in candidates.items():
            if exclude_proposal_id and pid == exclude_proposal_id:
                continue
            if respect_channel_policy and not channel_auto_supersedes_decision_cards(
                item.get("channel"),
                conv_key=item.get("conv_key"),
                source=item.get("source"),
            ):
                continue
            try:
                updated = self.supersede(pid, reason=reason, actor=actor, now=ts)
            except (DecisionNotFoundError, InvalidDecisionTransitionError):
                continue
            superseded.append(updated)
        return superseded

    def note_for_schedule(
        self,
        schedule_id: str,
        *,
        mark_consumed: bool = True,
        now: float | None = None,
    ) -> str | None:
        """为定时任务下一次运行装配「人类近期拍板 / 超期保守收口」前置提示，替代旧文本抓卡。"""
        clean_id = (schedule_id or "").strip()
        if not clean_id:
            return None
        ts = float(now if now is not None else time.time())
        self.sweep_expired(now=ts)
        items = self._store.list_all(
            statuses=("resolved", "rejected", "expired"),
            schedule_id=clean_id,
        )
        fresh = [i for i in items if i.get("schedule_notified_at") is None]
        if not fresh:
            return None

        lines: list[str] = ["【统一决策收件箱最新回执】请优先遵循以下人类拍板或超期策略结论："]
        consumed_ids: list[str] = []
        for item in fresh:
            consumed_ids.append(item["proposal_id"])
            res = item.get("resolution") or {}
            status = item["status"]
            choice = res.get("choice")
            note = res.get("note") or ""
            if status == "resolved":
                lines.append(
                    f"- [已批准] {item['title']} -> 选择：{choice or '默认'}"
                    + (f"（备注：{note}）" if note else "")
                )
            elif status == "rejected":
                lines.append(
                    f"- [已驳回] {item['title']} -> 勿执行该操作"
                    + (f"（原因：{note}）" if note else "")
                )
            else:
                mode = res.get("mode")
                if mode == "ttl_recommended_fallback" and choice:
                    lines.append(
                        f"- [超期按推荐项保守执行] {item['title']} -> 默认采用推荐项：{choice}（请在最终答复注明这是按超时默认推荐项处理的）"
                    )
                else:
                    lines.append(
                        f"- [超期安全中止] {item['title']} -> {note or '安全维持原状，严禁自行执行'}"
                    )

        if mark_consumed and consumed_ids:
            self._store.mark_schedule_notified(consumed_ids, ts)

        return "\n".join(lines)


def get_decision_inbox_service(root_dir: Path | None = None) -> DecisionInboxService:
    return DecisionInboxService(DecisionInboxStore(root_dir=root_dir))
