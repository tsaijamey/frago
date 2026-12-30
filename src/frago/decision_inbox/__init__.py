"""统一决策收件箱（Decision Inbox）领域服务与持久化包。

围绕本体类 ``DecisionInboxItem``（+R 独立资源）、``PendingDecisionProcess``（+R 过程）与
``DecisionInboxState``（~R 状态）构建，提供去重聚合、72h TTL 保守收口、可逆状态撤销与
与在线等待会话的同源查询能力。
"""

from __future__ import annotations

from frago.decision_inbox.card_parser import (
    FENCE,
    _extract_ui_component_dict,
    _first_line,
    card_in,
    extract_decision_card_detail,
    format_decision_answer,
    render_decision_card_fallback_text,
    split_text_and_decision_card,
)
from frago.decision_inbox.service import (
    DEFAULT_TTL_HOURS,
    DecisionConflictError,
    DecisionInboxError,
    DecisionInboxService,
    DecisionNotFoundError,
    InvalidDecisionTransitionError,
    UndoNotAllowedError,
    build_dedup_key,
    build_outbound_decision_card,
    get_channel_delivery_hook,
    get_decision_inbox_service,
    register_channel_delivery_hook,
)
from frago.decision_inbox.store import (
    CountersignRecordResult,
    DecisionInboxStore,
    compute_countersign_progress,
    resolve_decision_inbox_dir,
)

__all__ = [
    "DEFAULT_TTL_HOURS",
    "CountersignRecordResult",
    "DecisionConflictError",
    "DecisionInboxError",
    "DecisionInboxService",
    "DecisionInboxStore",
    "DecisionNotFoundError",
    "FENCE",
    "InvalidDecisionTransitionError",
    "UndoNotAllowedError",
    "_extract_ui_component_dict",
    "_first_line",
    "build_dedup_key",
    "build_outbound_decision_card",
    "card_in",
    "compute_countersign_progress",
    "extract_decision_card_detail",
    "format_decision_answer",
    "get_channel_delivery_hook",
    "get_decision_inbox_service",
    "register_channel_delivery_hook",
    "render_decision_card_fallback_text",
    "resolve_decision_inbox_dir",
    "split_text_and_decision_card",
]
