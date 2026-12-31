"""frago session — ontology-backed service with concentric action contract guards.

Provides Ring 3 concentric contract guards (`@ontological_action` and `ActionContractError`)
for the five canonical Session actions registered in `frago.json`:
1. ``launch_agent_session``: prevents nested worker spawning, validates kernels and origins,
   and registers initial `AgentSessionProcess` + states into storage.
2. ``record_session_step``: emits immutable `SessionStepEvent` and advances step counter.
3. ``yield_awaiting_input``: safely transitions running session into awaiting_input state.
4. ``terminate_agent_session``: finalizes session into completed/error/cancelled, rejecting
   illegal backward state transitions.
5. ``adopt_existing_session``: takes an already-running session that frago did not launch
   (pre-existing transcripts, sessions started by an external CLI) into ontology
   management without inventing a parent relation.

每个动作都同时挂两层护栏：`@ontological_action` 执行 `frago.json` 里登记的同心圆契约
（参数 ⊂ 签名 ⊂ 契约），函数体内的显式校验负责业务语义（内核白名单、worker 禁止嵌套、
状态机合法跃迁）。前者管「这个动作按本体说法能不能这么调」，后者管「这次调用在业务上
站不站得住」，两层都过才算数。

Layer: domain service — imports `frago.session.store` and `frago.ontology.*`.
NEVER imports `frago.server` or `frago.cli`.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import logging
import os
import re
import shlex
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from frago.ontology import (
    AgentSessionProcess,
    DomainClassRegistry,
    OntologyGraph,
    SessionProcessProjection,
    get_default_domain_registry,
    project_session_process_dict,
)
from frago.ontology.contracts import ActionContractError, ontological_action
from frago.ontology.introspection import get_default_introspector
from frago.ontology.runtime import (
    SESSION_VALID_KERNELS,
    SESSION_VALID_ORIGINS,
    build_adopt_existing_session_contract,
    build_enqueue_or_dispatch_next_task_contract,
    build_interrupt_and_restart_send_contract,
    build_launch_agent_session_contract,
    build_reconcile_placeholder_handle_contract,
    build_reconcile_stalled_sessions_contract,
    build_record_session_step_contract,
    build_rollover_channel_session_contract,
    build_terminate_agent_session_contract,
    build_yield_awaiting_input_contract,
    normalize_session_lifecycle_state,
    normalize_session_origin,
)
from frago.session.store import (
    LEGACY_RELATION_KINDS,
    SessionOntologyRecord,
    SessionOntologyStore,
    StaleAbortEpochError,
    StaleTurnSeqError,
    get_default_session_store,
)

logger = logging.getLogger(__name__)

TERMINAL_STATES: frozenset[str] = frozenset({"completed", "error", "cancelled"})
ZOMBIE_IDLE_TIMEOUT_SECONDS: int = 6 * 60 * 60  # 6 hours

_NON_PERSISTABLE_OUTBOUND_CHANNELS: frozenset[str] = frozenset({
    "cli",
    "internal",
    "reflection",
    "scheduled_task",
    "schedule_notice",
    "system",
    "heartbeat",
    "worker_done",
    "agent_completed",
    "agent_failed",
    "recovered_failed_task",
    "reply_failed",
})

_ALLOWED_OUTBOUND_REPLY_CONTEXT_KEYS: frozenset[str] = frozenset({
    "chat_id",
    "chat_name",
    "chat_type",
    "message_id",
    "parent_message_id",
    "root_id",
    "thread_id",
    "thread_ts",
    "sender_id",
    "sender",
    "sender_name",
    "open_id",
    "user_id",
    "receive_id",
    "receive_id_type",
    "channel_id",
    "channel",
    "secret_profile",
    "team_id",
    "conversation_id",
    "service_url",
    "reply_to",
    "subject",
    "from_addr",
    "to_addr",
    "message_thread_id",
    "is_group",
})

_SENSITIVE_ROUTE_KEY_RE = re.compile(
    r"(?:token|password|passwd|api[_-]?key|cookie|authorization|auth[_-]?header|"
    r"credential|private[_-]?key|bearer|access[_-]?key|app[_-]?secret|client[_-]?secret|"
    r"session[_-]?secret|signing[_-]?secret)",
    re.IGNORECASE,
)
_SECRET_PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_SECRET_VALUE_PREFIXES: tuple[str, ...] = (
    "bearer ",
    "basic ",
    "sk-",
    "ghp_",
    "gho_",
    "github_pat_",
    "xoxb-",
    "xoxp-",
    "pypi-",
)
_KNOWN_EXTERNAL_CHANNEL_FAMILIES: frozenset[str] = frozenset(
    {"feishu", "lark", "slack", "email", "voice", "teams", "wechat"}
)
_EXPLICIT_CHAT_TYPES: frozenset[str] = frozenset(
    {"p2p", "group", "private", "direct", "topic"}
)


def sanitize_outbound_reply_context(
    reply_context: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Filter inbound ``reply_context`` through strict routing allowlist & credential denylist.

    ``secret_profile`` only retains a clean profile identifier (never raw secrets/tokens).
    """
    if not isinstance(reply_context, Mapping):
        return {}
    clean: dict[str, Any] = {}
    for raw_k, raw_v in reply_context.items():
        key = str(raw_k or "").strip()
        if not key or key not in _ALLOWED_OUTBOUND_REPLY_CONTEXT_KEYS:
            continue
        if key != "secret_profile" and (
            "secret" in key.lower() or _SENSITIVE_ROUTE_KEY_RE.search(key)
        ):
            continue
        if raw_v is None:
            continue
        if isinstance(raw_v, bool | int | float):
            if key == "secret_profile":
                continue
            clean[key] = raw_v
        elif isinstance(raw_v, str):
            val = raw_v.strip()
            if not val:
                continue
            val_low = val.lower()
            if any(val_low.startswith(pref) for pref in _SECRET_VALUE_PREFIXES):
                continue
            if key == "secret_profile" and not _SECRET_PROFILE_NAME_RE.match(val):
                continue
            clean[key] = val[:512]
    return clean


def resolve_persisted_outbound_route(
    row: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Resolve an outbound delivery route from a persisted ``channel_conversations`` row.

    Prefers explicitly persisted ``outbound_channel`` + sanitized ``outbound_reply_context_json``;
    for legacy pre-v4 rows where those columns are NULL, falls back purely deterministically
    from ``conv_key`` without guessing ``chat_type`` from ``oc_`` prefixes.
    """
    if not isinstance(row, Mapping):
        return None
    conv_key = str(row.get("conv_key") or "").strip()
    if not conv_key or conv_key == "__fallback__":
        return None

    persisted_channel = str(row.get("outbound_channel") or "").strip()
    persisted_ctx: dict[str, Any] = {}
    raw_json = row.get("outbound_reply_context_json")
    if isinstance(raw_json, str) and raw_json.strip():
        with contextlib.suppress(json.JSONDecodeError, ValueError, TypeError):
            parsed = json.loads(raw_json)
            if isinstance(parsed, Mapping):
                persisted_ctx = sanitize_outbound_reply_context(parsed)

    derived_channel = ""
    derived_ctx: dict[str, Any] = {}
    if (not persisted_channel or not persisted_ctx) and ":" in conv_key:
        parts = conv_key.split(":")
        prefix = parts[0].strip().lower()
        if prefix in _KNOWN_EXTERNAL_CHANNEL_FAMILIES:
            target_id = parts[-1].strip()
            if target_id:
                if len(parts) >= 3:
                    middle = parts[1].strip()
                    if prefix in {"feishu", "lark"} and middle.lower() not in _EXPLICIT_CHAT_TYPES:
                        derived_channel = ":".join(parts[:-1]).strip()
                        derived_ctx = {"chat_id": target_id}
                        if _SECRET_PROFILE_NAME_RE.match(middle):
                            derived_ctx["secret_profile"] = middle
                    elif middle.lower() in _EXPLICIT_CHAT_TYPES:
                        derived_channel = prefix
                        if prefix in {"feishu", "lark", "wechat"}:
                            derived_ctx = {"chat_id": target_id, "chat_type": middle}
                        elif prefix == "slack":
                            derived_ctx = {"channel_id": target_id}
                        elif prefix in {"email", "voice"}:
                            derived_ctx = {"sender_id": target_id}
                        elif prefix == "teams":
                            derived_ctx = {"conversation_id": target_id}
                    else:
                        derived_channel = ":".join(parts[:-1]).strip()
                        if prefix == "slack":
                            derived_ctx = {"channel_id": target_id}
                        elif prefix in {"email", "voice"}:
                            derived_ctx = {"sender_id": target_id}
                        elif prefix == "teams":
                            derived_ctx = {"conversation_id": target_id}
                        else:
                            derived_ctx = {"chat_id": target_id}
                else:
                    derived_channel = prefix
                    if prefix in {"feishu", "lark", "wechat"}:
                        derived_ctx = {"chat_id": target_id}
                    elif prefix == "slack":
                        derived_ctx = {"channel_id": target_id}
                    elif prefix in {"email", "voice"}:
                        derived_ctx = {"sender_id": target_id}
                    elif prefix == "teams":
                        derived_ctx = {"conversation_id": target_id}

    eff_channel = persisted_channel or derived_channel
    eff_ctx = persisted_ctx or derived_ctx
    if not eff_channel or eff_channel.lower() in _NON_PERSISTABLE_OUTBOUND_CHANNELS:
        return None
    if not eff_ctx:
        return None

    route: dict[str, Any] = {
        "channel": eff_channel,
        "conv_key": conv_key,
        "reply_context": eff_ctx,
    }
    sid = str(row.get("active_session_id") or "").strip()
    emp = str(row.get("outbound_employee_id") or "").strip()
    if sid:
        route["session_id"] = sid
    if emp:
        route["employee_id"] = emp
    return route


class StaleTurnEventError(ActionContractError):
    """Raised when a late turn completion/cancellation event carries an outdated turn_seq."""


class HarnessReclaimForbiddenError(ActionContractError):
    """Raised when Guard 2 forbids killing a borrowed terminal harness."""


class SessionNotFoundError(ActionContractError):
    """Raised when the target session does not exist."""


_ALLOWED_STEP_TYPES: frozenset[str] = frozenset(
    {"user", "assistant", "tool_call", "tool_result", "system"}
)

#: 动作的同心圆契约使用共享只读 schema 缓存按需构建（契约内容来自 frago.json 这个唯一真源）。
_SESSION_ACTION_CONTRACTS = get_default_introspector()
_LAUNCH_AGENT_SESSION_CONTRACT = build_launch_agent_session_contract(_SESSION_ACTION_CONTRACTS)
_RECORD_SESSION_STEP_CONTRACT = build_record_session_step_contract(_SESSION_ACTION_CONTRACTS)
_YIELD_AWAITING_INPUT_CONTRACT = build_yield_awaiting_input_contract(_SESSION_ACTION_CONTRACTS)
_TERMINATE_AGENT_SESSION_CONTRACT = build_terminate_agent_session_contract(_SESSION_ACTION_CONTRACTS)
_ADOPT_EXISTING_SESSION_CONTRACT = build_adopt_existing_session_contract(_SESSION_ACTION_CONTRACTS)
_ENQUEUE_OR_DISPATCH_NEXT_TASK_CONTRACT = build_enqueue_or_dispatch_next_task_contract(
    _SESSION_ACTION_CONTRACTS
)
_INTERRUPT_AND_RESTART_SEND_CONTRACT = build_interrupt_and_restart_send_contract(
    _SESSION_ACTION_CONTRACTS
)
_ROLLOVER_CHANNEL_SESSION_CONTRACT = build_rollover_channel_session_contract(
    _SESSION_ACTION_CONTRACTS
)
_RECONCILE_PLACEHOLDER_HANDLE_CONTRACT = build_reconcile_placeholder_handle_contract(
    _SESSION_ACTION_CONTRACTS
)
_RECONCILE_STALLED_SESSIONS_CONTRACT = build_reconcile_stalled_sessions_contract(
    _SESSION_ACTION_CONTRACTS
)

_TERMINATION_ARCHIVE_HOOKS: list[Any] = []


def register_termination_archive_hook(callback: Any) -> None:
    """Register an event-driven O(1) single-session archive callback invoked on session termination."""
    if callable(callback) and callback not in _TERMINATION_ARCHIVE_HOOKS:
        _TERMINATION_ARCHIVE_HOOKS.append(callback)


def clear_termination_archive_hooks() -> None:
    """Test helper: clear registered termination archive callbacks."""
    _TERMINATION_ARCHIVE_HOOKS.clear()


class SessionOntologyService:
    """Ontology-backed service managing the lifecycle and contracts of `AgentSessionProcess`."""

    def __init__(
        self,
        store: SessionOntologyStore | None = None,
        *,
        registry: DomainClassRegistry | None = None,
        runtime_ops: Mapping[str, Any] | None = None,
    ) -> None:
        self._explicit_store: SessionOntologyStore | None = store
        self._explicit_registry: DomainClassRegistry | None = registry
        self._runtime_ops: dict[str, Any] = dict(runtime_ops) if runtime_ops else {}

    @property
    def _store(self) -> SessionOntologyStore:
        if self._explicit_store is not None:
            return self._explicit_store
        return get_default_session_store()

    @_store.setter
    def _store(self, value: SessionOntologyStore | None) -> None:
        self._explicit_store = value

    @property
    def _registry(self) -> DomainClassRegistry:
        if self._explicit_registry is not None:
            return self._explicit_registry
        return get_default_domain_registry()

    @_registry.setter
    def _registry(self, value: DomainClassRegistry | None) -> None:
        self._explicit_registry = value

    @property
    def store(self) -> SessionOntologyStore:
        return self._store

    def _resolve_ops(self, runtime_ops: Mapping[str, Any] | None = None) -> dict[str, Any]:
        merged = dict(self._runtime_ops)
        if runtime_ops:
            merged.update(runtime_ops)
        return merged

    # ──────────────────────────────────────────────────────────────────────────
    # Ring 3 Action 1: launch_agent_session
    # ──────────────────────────────────────────────────────────────────────────

    @ontological_action(_LAUNCH_AGENT_SESSION_CONTRACT)
    def launch_agent_session(
        self,
        *,
        session_id: str,
        agent_kernel_id: str | None = None,
        agent_kernel: str | None = None,
        origin: str = "terminal",
        initial_prompt: str = "",
        model_override: str | None = None,  # noqa: ARG002
        is_worker: bool = False,
        parent_session_id: str | None = None,
        caller_role: str | None = None,
        caller_is_worker: bool = False,
        cwd: str = "",
        relation_kind: str | None = None,
        employee_id: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> SessionProcessProjection:
        """Launch an AgentSessionProcess with strict Ring 3 contract guardrails.

        Preconditions:
        - Caller MUST NOT bear SubtaskWorkerRole (subtask workers are strictly forbidden from spawning child sessions).
        - origin MUST be one of {'terminal', 'web', 'worker', 'schedule', 'channel'}.
        - session_id MUST be non-empty and not currently in 'running' state.
        - agent_kernel_id MUST be one of five supported kernels.
        """
        clean_sid = str(session_id or "").strip()
        if not clean_sid:
            raise ActionContractError("session_id MUST be a non-empty string.")

        # Hard guardrail 1: Worker nesting prohibition
        if caller_is_worker or caller_role in {"worker", "SubtaskWorkerRole"}:
            raise ActionContractError(
                f"Caller bearing SubtaskWorkerRole is strictly prohibited from spawning "
                f"nested agent sessions (attempted launch of '{clean_sid}')."
            )

        # Check if parent session was a worker
        if parent_session_id:
            parent_rec = self._store.get(parent_session_id)
            if parent_rec is not None and parent_rec.is_worker and not is_worker:
                raise ActionContractError(
                    f"Parent session '{parent_session_id}' is a worker and cannot spawn non-worker session '{clean_sid}'."
                )

        target_kernel = agent_kernel_id or agent_kernel or ""
        clean_kernel = str(target_kernel).strip().lower()
        # 只认本体登记在册的内核名：`claude-code` 是同一个内核的旧写法，归一到 `claude`；
        # 其余拼错的名字当场拒掉，NEVER 静默回落成某个默认内核——回落会把别家的会话
        # 记到 Claude 名下，出身与能力切面跟着一起错。
        if clean_kernel == "claude-code":
            clean_kernel = "claude"
        if clean_kernel not in SESSION_VALID_KERNELS:
            raise ActionContractError(
                f"Unknown agent kernel '{clean_kernel}'. Allowed kernels: {sorted(SESSION_VALID_KERNELS)}."
            )

        clean_origin = str(origin or "").strip().lower()
        normalized_origin = normalize_session_origin(clean_origin, is_worker=is_worker)
        if clean_origin not in SESSION_VALID_ORIGINS and clean_origin != normalized_origin:
            raise ActionContractError(
                f"Invalid session origin '{clean_origin}'. Allowed origins: {sorted(SESSION_VALID_ORIGINS)}."
            )

        # 关系要由调用方明说，或者由 worker 身份推出来。人自己开的会话（终端 / 网页 /
        # 定时 / 渠道）没有关系，落库时留空——给它安一个「派活」会让它在出身判定里
        # 变成「认不出谁派的 worker」，从会话树上掉下去。
        clean_relation = str(relation_kind).strip() if relation_kind else None
        if clean_relation not in LEGACY_RELATION_KINDS:
            clean_relation = None
        if clean_relation is None and (is_worker or normalized_origin == "worker"):
            clean_relation = "dispatch"

        existing = self._store.get(clean_sid)
        if existing is not None and existing.lifecycle_state in {"running", "awaiting_input"}:
            raise ActionContractError(
                f"Session '{clean_sid}' already exists and is currently in active state '{existing.lifecycle_state}'."
            )

        clean_employee = str(employee_id).strip() or None if employee_id else None
        if not clean_employee and extra and extra.get("employee_id"):
            clean_employee = str(extra.get("employee_id")).strip() or None

        rec = SessionOntologyRecord(
            session_id=clean_sid,
            agent_kernel=clean_kernel,
            origin=normalized_origin,
            lifecycle_state="running",
            is_worker=is_worker,
            parent_session_id=parent_session_id,
            relation_kind=clean_relation,
            cwd=cwd,
            turn_seq=max(1, (existing.turn_seq + 1) if existing is not None else 1),
            abort_epoch=existing.abort_epoch if existing is not None else 0,
            employee_id=clean_employee,
            prompt_head=initial_prompt[:120],
            extra=dict(extra or {}),
        )
        self._store.save(rec)

        return self.project_session(clean_sid)

    # ──────────────────────────────────────────────────────────────────────────
    # Ring 3 Action 2: record_session_step
    # ──────────────────────────────────────────────────────────────────────────

    @ontological_action(_RECORD_SESSION_STEP_CONTRACT)
    def record_session_step(
        self,
        *,
        session_id: str,
        step_type: str,
        payload_dict: Mapping[str, Any] | None = None,
        tool_name: str | None = None,
    ) -> int:
        """Record an immutable SessionStepEvent into the session lifecycle."""
        clean_sid = str(session_id or "").strip()
        rec = self._store.get(clean_sid)
        if rec is None:
            raise ActionContractError(f"Target AgentSessionProcess '{clean_sid}' does not exist.")

        if rec.lifecycle_state in TERMINAL_STATES:
            raise ActionContractError(
                f"Cannot record session step: target session '{clean_sid}' is terminated ('{rec.lifecycle_state}')."
            )

        clean_step_type = str(step_type or "").strip()
        if clean_step_type not in _ALLOWED_STEP_TYPES:
            raise ActionContractError(
                f"Invalid step_type '{clean_step_type}'. Allowed step types: {sorted(_ALLOWED_STEP_TYPES)}."
            )

        new_count = self._store.increment_step(clean_sid)
        if payload_dict or tool_name:
            rec.step_count = new_count
            rec.extra["latest_step"] = {
                "step_type": clean_step_type,
                "tool_name": tool_name,
                "step_count": new_count,
            }
            self._store.save(rec)
        return new_count

    # ──────────────────────────────────────────────────────────────────────────
    # Ring 3 Action 3: yield_awaiting_input
    # ──────────────────────────────────────────────────────────────────────────

    @ontological_action(_YIELD_AWAITING_INPUT_CONTRACT)
    def yield_awaiting_input(
        self,
        *,
        session_id: str,
        waiting_reason: str,
    ) -> SessionOntologyRecord:
        """Transition an active session from 'running' to 'awaiting_input'."""
        clean_sid = str(session_id or "").strip()
        rec = self._store.get(clean_sid)
        if rec is None:
            raise ActionContractError(f"Target AgentSessionProcess '{clean_sid}' does not exist.")

        if rec.lifecycle_state in TERMINAL_STATES:
            raise ActionContractError(
                f"Cannot transition to 'awaiting_input': session '{clean_sid}' is already in terminal state '{rec.lifecycle_state}'."
            )

        updated = self._store.update_lifecycle_state(
            clean_sid,
            "awaiting_input",
            waiting_reason=waiting_reason,
        )
        if updated is None:
            # 走到这里说明记录在「刚读过」与「刚写入」之间消失了（并发的另一路把它删了）。
            # 从前这一格是 `assert`：`-O` 跑起来整句被优化掉，函数就带着 None 往下走，
            # 上层拿到 None 再取值才炸，现场与原因隔了一层。这里直接抛。
            raise ActionContractError(
                f"Session '{clean_sid}' disappeared from the store while transitioning to 'awaiting_input'."
            )
        return updated

    # ──────────────────────────────────────────────────────────────────────────
    # Ring 3 Action 4: terminate_agent_session
    # ──────────────────────────────────────────────────────────────────────────

    @ontological_action(_TERMINATE_AGENT_SESSION_CONTRACT)
    def terminate_agent_session(
        self,
        *,
        session_id: str,
        terminal_status: str = "completed",
        summary: str | None = None,
    ) -> SessionOntologyRecord:
        """Finalize an AgentSessionProcess with terminal status validation."""
        clean_sid = str(session_id or "").strip()
        rec = self._store.get(clean_sid)
        if rec is None:
            raise ActionContractError(f"Target AgentSessionProcess '{clean_sid}' does not exist.")

        clean_status = str(terminal_status or "").strip().lower()
        if clean_status not in TERMINAL_STATES:
            raise ActionContractError(
                f"Invalid terminal_status '{clean_status}'. Allowed terminal states: {sorted(TERMINAL_STATES)}."
            )

        if rec.lifecycle_state in TERMINAL_STATES:
            raise ActionContractError(
                f"Session '{clean_sid}' is already in terminal state '{rec.lifecycle_state}' and cannot be terminated again."
            )

        updated = self._store.update_lifecycle_state(
            clean_sid,
            clean_status,
            summary=summary,
        )
        if updated is None:
            raise ActionContractError(
                f"Session '{clean_sid}' disappeared from the store while terminating as '{clean_status}'."
            )
        for hook_cb in tuple(_TERMINATION_ARCHIVE_HOOKS):
            with contextlib.suppress(Exception):
                hook_cb(clean_sid, updated.agent_kernel)
        return updated

    # ──────────────────────────────────────────────────────────────────────────
    # Top-1 Ring 3 Actions: reconcile_placeholder_handle & reconcile_zombies
    # ──────────────────────────────────────────────────────────────────────────

    @ontological_action(_RECONCILE_PLACEHOLDER_HANDLE_CONTRACT)
    def reconcile_placeholder_handle(
        self,
        *,
        handle_id: str,
        canonical_session_id: str,
        agent_kernel: str | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        """Atomically migrate placeholder handle attribution to canonical_session_id and close old handle."""
        clean_handle = str(handle_id or "").strip()
        clean_canon = str(canonical_session_id or "").strip()
        if not clean_handle or not clean_canon or clean_handle == clean_canon:
            raise ActionContractError(
                "handle_id and canonical_session_id MUST be non-empty and distinct."
            )

        handle_rec = self._store.get(clean_handle)
        canon_rec = self._store.get(clean_canon)

        migrated_fields: list[str] = []
        if handle_rec is not None:
            if canon_rec is None:
                new_extra = dict(handle_rec.extra or {})
                new_extra["claimed_from_handle"] = clean_handle
                canon_rec = SessionOntologyRecord(
                    session_id=clean_canon,
                    agent_kernel=agent_kernel or handle_rec.agent_kernel,
                    origin=handle_rec.origin,
                    lifecycle_state=(
                        "running"
                        if handle_rec.lifecycle_state in {"running", "queued"}
                        else handle_rec.lifecycle_state
                    ),
                    is_worker=handle_rec.is_worker,
                    parent_session_id=handle_rec.parent_session_id,
                    relation_kind=handle_rec.relation_kind,
                    cwd=cwd or handle_rec.cwd,
                    employee_id=handle_rec.employee_id,
                    prompt_head=handle_rec.prompt_head,
                    clone_depth=handle_rec.clone_depth,
                    extra=new_extra,
                )
                self._store.save(canon_rec)
                migrated_fields.extend(["origin", "employee_id", "parent_session_id", "cwd"])
            else:
                # Invariant: NEVER overwrite terminal lifecycle_state on canonical session!
                changed = False
                if not canon_rec.employee_id and handle_rec.employee_id:
                    canon_rec.employee_id = handle_rec.employee_id
                    migrated_fields.append("employee_id")
                    changed = True
                if not canon_rec.parent_session_id and handle_rec.parent_session_id and handle_rec.parent_session_id != clean_canon:
                    canon_rec.parent_session_id = handle_rec.parent_session_id
                    if not canon_rec.relation_kind:
                        canon_rec.relation_kind = handle_rec.relation_kind or (
                            "dispatch" if handle_rec.is_worker else "clone"
                        )
                    if handle_rec.is_worker and not canon_rec.is_worker:
                        canon_rec.is_worker = True
                    if handle_rec.clone_depth and not canon_rec.clone_depth:
                        canon_rec.clone_depth = handle_rec.clone_depth
                    migrated_fields.append("parent_session_id")
                    changed = True
                if (not canon_rec.origin or canon_rec.origin == "terminal") and handle_rec.origin:
                    canon_rec.origin = handle_rec.origin
                    migrated_fields.append("origin")
                    changed = True
                if not canon_rec.cwd and (cwd or handle_rec.cwd):
                    canon_rec.cwd = cwd or handle_rec.cwd
                    migrated_fields.append("cwd")
                    changed = True
                if not canon_rec.relation_kind and handle_rec.relation_kind:
                    canon_rec.relation_kind = handle_rec.relation_kind
                    changed = True
                if changed:
                    canon_rec.extra = dict(canon_rec.extra or {})
                    canon_rec.extra.setdefault("claimed_from_handle", clean_handle)
                    self._store.save(canon_rec)

            if handle_rec.lifecycle_state not in TERMINAL_STATES:
                handle_rec.lifecycle_state = "cancelled"
                handle_rec.summary = f"superseded_by_canonical:{clean_canon}"
                handle_rec.extra = dict(handle_rec.extra or {})
                handle_rec.extra["close_reason"] = "superseded_by_canonical"
                handle_rec.extra["superseded_by"] = clean_canon
                handle_rec.extra["is_placeholder_handle"] = True
                self._store.save(handle_rec)
                handle_closed_state = "cancelled"
            else:
                handle_rec.extra = dict(handle_rec.extra or {})
                handle_rec.extra.setdefault("close_reason", "superseded_by_canonical")
                handle_rec.extra.setdefault("superseded_by", clean_canon)
                handle_rec.extra["is_placeholder_handle"] = True
                self._store.save(handle_rec)
                handle_closed_state = "already_terminal"
        else:
            handle_closed_state = "not_found"

        return {
            "handle_id": clean_handle,
            "canonical_session_id": clean_canon,
            "handle_closed_state": handle_closed_state,
            "migrated_fields": migrated_fields,
        }

    @ontological_action(_RECONCILE_STALLED_SESSIONS_CONTRACT)
    def reconcile_zombies(
        self,
        *,
        apply: bool = False,
        session_ids: Sequence[str] | None = None,
        live_tmux_ids: set[str] | frozenset[str] | None = None,
        core_alive: Mapping[str, bool] | None = None,
        active_dispatch_targets: set[str] | frozenset[str] | None = None,
        backup_dir: Path | None = None,
        now_s: float | None = None,
        min_age_s: float = 86400.0,
        transcript_status_resolver: Any = None,
    ) -> dict[str, Any]:
        """Three-tier precise zombie convergence with automatic DB snapshot backup & triple live-process exemption."""
        import shutil

        from frago.ontology.projectors import is_placeholder_session_handle

        cur_s = float(now_s if now_s is not None else time.time())
        target_filter = {str(s).strip() for s in session_ids if str(s or "").strip()} if session_ids else None

        # Triple live-process whitelist (tmux ∪ coreagent ∪ active dispatch targets)
        live_set: set[str] = set()
        if live_tmux_ids is not None:
            live_set.update(str(s) for s in live_tmux_ids if s)
        if core_alive is not None:
            live_set.update(str(s) for s, alive in core_alive.items() if alive)
        if active_dispatch_targets is not None:
            live_set.update(str(s) for s in active_dispatch_targets if s)

        if live_tmux_ids is None and core_alive is None and active_dispatch_targets is None:
            with contextlib.suppress(Exception):
                probes = collect_live_runtime_probes(now_s=cur_s)
                live_set.update(probes.live_tmux_ids)
                live_set.update(probes.live_drive_pids)
                live_set.update(probes.live_core_markers)
                live_set.update(probes.live_dispatch_targets)

        all_recs = self._store.list_all()
        by_sid = {r.session_id: r for r in all_recs if r.session_id}

        tiers: dict[str, list[dict[str, Any]]] = {
            "tier1_bound_placeholder": [],
            "tier2_empty_unclaimed": [],
            "tier3_dead_with_steps": [],
        }
        skipped_live_ids: list[str] = []
        skipped_fresh_ids: list[str] = []
        planned: list[tuple[SessionOntologyRecord, str, str, str]] = []

        def _default_derive_tier3_status(rec: SessionOntologyRecord) -> str:
            if callable(transcript_status_resolver):
                resolved = str(transcript_status_resolver(rec) or "").strip().lower()
                if resolved in {"completed", "error", "cancelled"}:
                    return resolved
            try:
                from frago.session import record_reader

                recs = record_reader.read_records(rec.session_id, tail=True, limit=10)
                if recs:
                    last = recs[-1]
                    if last.kind == "error":
                        return "error"
                    if last.kind in {"tool.call", "agent.think", "user.say"}:
                        return "error"
                    if last.kind == "agent.say":
                        return "completed"
            except Exception:
                pass
            return "error"

        for rec in all_recs:
            sid = rec.session_id
            if target_filter is not None and sid not in target_filter:
                continue
            lc = str(rec.lifecycle_state or "").strip().lower()
            if lc not in {"running", "queued"}:
                continue
            if sid in live_set:
                skipped_live_ids.append(sid)
                continue

            extra = rec.extra if isinstance(rec.extra, dict) else {}
            superseded_by = str(extra.get("superseded_by") or "").strip()
            canon_target = by_sid.get(superseded_by) if superseded_by else None
            raw_upd = rec.updated_at if rec.updated_at else rec.created_at
            if isinstance(raw_upd, (int, float)) and not isinstance(raw_upd, bool) and raw_upd > 0:
                updated_s = float(raw_upd)
            else:
                updated_s = _parse_iso_epoch(raw_upd) or 0.0
            age_s = max(0.0, cur_s - updated_s) if updated_s > 0 else float(min_age_s)

            # Tier 1: bound placeholder whose canonical session exists/terminal
            if superseded_by and (
                canon_target is None
                or str(canon_target.lifecycle_state or "").strip().lower() in TERMINAL_STATES
                or superseded_by != sid
            ):
                planned.append((rec, "cancelled", "superseded_by_canonical", "tier1_bound_placeholder"))
                tiers["tier1_bound_placeholder"].append(
                    {"session_id": sid, "target_state": "cancelled", "reason": "superseded_by_canonical", "superseded_by": superseded_by}
                )
                continue

            # Explicit single/batch request bypasses 24h threshold if not live; global sweep enforces min_age_s
            effective_min_age = 0.0 if target_filter is not None else float(min_age_s)
            if age_s < effective_min_age:
                skipped_fresh_ids.append(sid)
                continue

            # Tier 2: >24h unclaimed empty handle (step_count == 0, no live process)
            if int(rec.step_count or 0) == 0 or is_placeholder_session_handle(
                sid, extra=extra, has_transcript=False, step_count=int(rec.step_count or 0)
            ):
                planned.append((rec, "cancelled", "stale_unclaimed_placeholder", "tier2_empty_unclaimed"))
                tiers["tier2_empty_unclaimed"].append(
                    {"session_id": sid, "target_state": "cancelled", "reason": "stale_unclaimed_placeholder", "age_s": int(age_s)}
                )
                continue

            # Tier 3: >24h with real steps & dead process -> inspect native transcript
            derived_state = _default_derive_tier3_status(rec)
            reason = "transcript_derived_completed" if derived_state == "completed" else "transcript_derived_error"
            planned.append((rec, derived_state, reason, "tier3_dead_with_steps"))
            tiers["tier3_dead_with_steps"].append(
                {"session_id": sid, "target_state": derived_state, "reason": reason, "age_s": int(age_s)}
            )

        backup_path_str: str | None = None
        reconciled_ids: list[str] = []
        if apply and planned:
            db_path = Path(self._store.store_path)
            if db_path.exists():
                bdir = Path(backup_dir) if backup_dir is not None else db_path.parent
                bdir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                backup_file = bdir / f"{db_path.stem}.backup-{stamp}{db_path.suffix}"
                shutil.copy2(db_path, backup_file)
                backup_path_str = str(backup_file)
            for rec, target_state, reason, _tier_key in planned:
                rec.lifecycle_state = target_state
                rec.summary = reason
                rec.extra = dict(rec.extra or {})
                rec.extra["close_reason"] = reason
                self._store.save(rec)
                reconciled_ids.append(rec.session_id)

        return {
            "apply": bool(apply),
            "dry_run": not apply,
            "backup_path": backup_path_str,
            "total_candidates": len(planned),
            "reconciled_count": len(reconciled_ids),
            "reconciled_ids": reconciled_ids,
            "skipped_live_ids": skipped_live_ids,
            "skipped_fresh_ids": skipped_fresh_ids,
            "tiers": tiers,
        }

    # ──────────────────────────────────────────────────────────────────────────
    # Ring 3 Action 5: adopt_existing_session
    # ──────────────────────────────────────────────────────────────────────────

    @ontological_action(_ADOPT_EXISTING_SESSION_CONTRACT)
    def adopt_existing_session(
        self,
        *,
        session_id: str,
        agent_kernel_id: str = "claude",
        origin: str = "terminal",
        initial_state: str = "running",
        already_registered: bool = False,
        relation_kind: str | None = None,  # noqa: ARG002 — 契约要求它出现在签名里（补档不得编造关系），
        # 函数体不读它：这个动作一律写 relation_kind=None，传什么都不影响结果，前置条件会先拒掉非空值。
    ) -> SessionOntologyRecord:
        """把一场 frago 没开过、但确实存在的会话纳入本体纳管。

        ``already_registered`` 由调用方明说它是否已经在本体存储里：这条动作只负责
        **补档**（存量历史会话、外部 CLI 直接拉起的会话），已经在册的会话要走读回路径，
        不能借补档之名重写既有记录——那会把内核、出身这些已经认准的事实覆盖掉。
        调用方拿不准时先 ``get_session`` 看一眼，别把猜测当事实传进来。
        """
        clean_sid = str(session_id or "").strip()
        if not clean_sid:
            raise ActionContractError("session_id MUST be a non-empty string.")

        existing = self._store.get(clean_sid)
        if existing is not None:
            if already_registered:
                return existing
            raise ActionContractError(
                f"Session '{clean_sid}' is already registered in the ontology store; "
                f"read it back instead of re-adopting it."
            )
        if already_registered:
            # 调用方声称在册、实际查不到：这是调用方与存储不一致，别替它圆过去。
            raise ActionContractError(
                f"Caller declared session '{clean_sid}' as already registered, but the store has no such record."
            )

        # 内核别名归一 + 非法回落：补档这条路是存量会话的唯一入口，宁可回落成 claude
        # 也不能抛错——抛错会让整场历史会话从本体里彻底消失（上层是宽 except）。
        # 但回落这件事本身要留痕迹，见下面的 warning。
        kernel = "claude" if agent_kernel_id in ("claude-code", "claude") else str(agent_kernel_id or "")
        if kernel not in SESSION_VALID_KERNELS:
            logger.warning(
                "adopt_existing_session: unknown kernel %r for session %s, falling back to 'claude'.",
                agent_kernel_id,
                clean_sid,
            )
            kernel = "claude"

        new_rec = SessionOntologyRecord(
            session_id=clean_sid,
            agent_kernel=kernel,
            origin=normalize_session_origin(origin),
            lifecycle_state=normalize_session_lifecycle_state(initial_state),
            # 走这条路的都是存量或外部直接拉起的会话，没有一条「谁派了谁」的事实可记。
            # 显式留空，NEVER 让它默认成「派活」——那会把人的会话写成 worker。
            relation_kind=None,
        )
        self._store.save(new_rec)
        return new_rec

    # ──────────────────────────────────────────────────────────────────────────
    # Ring 3 Action 6: enqueue_or_dispatch_next_task
    # ──────────────────────────────────────────────────────────────────────────

    @ontological_action(_ENQUEUE_OR_DISPATCH_NEXT_TASK_CONTRACT)
    def enqueue_or_dispatch_next_task(
        self,
        *,
        session_id: str,
        message: str = "",
        source: str = "web",
        is_session_busy: bool = False,
        lifecycle_state: str = "running",  # noqa: ARG002
        block_reason: str | None = None,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        skills: Sequence[str] | None = None,
        employees: Sequence[str] | None = None,
        caller_role: str | None = None,
        caller_is_worker: bool = False,
        agent_kernel_id: str | None = None,
        origin: str | None = None,
        is_async_callback: bool = False,
        runtime_ops: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Dispatch immediately when idle and unblocked; otherwise enqueue into Next Task FIFO."""
        clean_sid = str(session_id or "").strip()
        if not clean_sid:
            raise ActionContractError("session_id MUST be a non-empty string.")
        if caller_is_worker or caller_role in {"worker", "SubtaskWorkerRole"}:
            raise ActionContractError(
                "Caller bearing SubtaskWorkerRole is strictly prohibited from dispatching cross-session sends."
            )
        if caller_role == "employee_clone":
            raise ActionContractError(
                "Caller bearing employee_clone (depth >= 1) is strictly prohibited from dispatching cross-session sends."
            )
        if is_async_callback:
            raise ActionContractError(
                "CallbackDeliveryProcess MUST NOT be enqueued into human Next Task queue."
            )

        ops = self._resolve_ops(runtime_ops)
        queue_lock_fn = ops.get("queue_lock")
        inject_guard_fn = ops.get("inject_guard")
        post_dispatch_fn = ops.get("post_dispatch")
        use_two_phase_lock = callable(queue_lock_fn) and callable(inject_guard_fn)

        def _run_enqueue(
            *,
            eff_block: str | None,
            eff_suspended: bool,
            probed_state: Mapping[str, Any],
        ) -> dict[str, Any]:
            enqueue_fn = ops.get("enqueue")
            if callable(enqueue_fn):
                enq_res = enqueue_fn(
                    session_id=clean_sid,
                    message=message,
                    attachments=list(attachments or ()),
                    skills=list(skills or ()),
                    employees=list(employees or ()),
                    source=source,
                    block_reason=eff_block,
                    queue_suspended=eff_suspended,
                )
                res_dict = dict(enq_res) if isinstance(enq_res, Mapping) else {}
            else:
                res_dict = {
                    "status": "queued",
                    "queue_position": int(probed_state.get("queue_count", 0)) + 1,
                    "items": [],
                }
            res_dict.setdefault("status", "queued")
            res_dict["mode"] = "queued"
            res_dict["session_id"] = clean_sid
            res_dict.setdefault("block_reason", eff_block)
            res_dict.setdefault("queue_suspended", eff_suspended)
            return res_dict

        def _decide_in_queue_lock() -> tuple[
            dict[str, Any] | None,
            str,
            str,
            Any,
            Mapping[str, Any],
            bool,
        ]:
            rec = self._store.get(clean_sid)
            probe_fn = ops.get("probe_dispatch_state")
            probed: Mapping[str, Any] = {}
            if callable(probe_fn):
                raw_probe = probe_fn(clean_sid)
                if isinstance(raw_probe, Mapping):
                    probed = raw_probe

            effective_suspended = bool(
                probed.get("queue_suspended")
                or (rec is not None and rec.queue_suspended)
            )
            effective_block = (
                probed.get("block_reason")
                or block_reason
                or ("queue_suspended" if effective_suspended else None)
            )
            effective_busy = bool(
                probed.get("is_busy")
                or is_session_busy
                or effective_suspended
            )
            if effective_busy and not effective_block:
                effective_block = "running"
            # 人类点击交互决策卡发出的【answer】回执用于解除待拍板卡片；
            # 会话空闲时绝不能反过来被 pending_decision_card 挡入队列形成死锁。
            is_card_answer = isinstance(message, str) and message.lstrip().startswith("【answer】")
            if is_card_answer and not effective_busy and effective_block == "pending_decision_card":
                effective_block = None

            resolved_kernel = str(
                probed.get("kernel")
                or agent_kernel_id
                or (rec.agent_kernel if rec is not None else "claude")
            ).strip().lower()
            resolved_origin = str(
                origin
                or (rec.origin if rec is not None else None)
                or ("web" if source == "web" else "terminal")
            ).strip().lower()

            if effective_busy or effective_block:
                return (
                    _run_enqueue(
                        eff_block=effective_block,
                        eff_suspended=effective_suspended,
                        probed_state=probed,
                    ),
                    resolved_kernel,
                    resolved_origin,
                    rec,
                    probed,
                    effective_suspended,
                )
            return (
                None,
                resolved_kernel,
                resolved_origin,
                rec,
                probed,
                effective_suspended,
            )

        def _finalize_dispatch(
            disp_res: Any,
            *,
            resolved_kernel: str,
            resolved_origin: str,
            rec: Any,
        ) -> dict[str, Any]:
            if disp_res is not None:
                res_dict = dict(disp_res) if isinstance(disp_res, Mapping) else {"status": "ok"}
                if res_dict.get("status") == "queued":
                    res_dict["mode"] = "queued"
                    res_dict.setdefault("block_reason", res_dict.get("block_reason") or "running")
                    res_dict.setdefault("queue_suspended", bool(res_dict.get("queue_suspended", False)))
                else:
                    res_dict["mode"] = "dispatched"
                    res_dict.setdefault("block_reason", None)
                    res_dict.setdefault("queue_suspended", False)
                res_dict.setdefault("session_id", clean_sid)
                return res_dict

            if can_write_ontology_store(self):
                started = self.start_turn(
                    clean_sid,
                    agent_kernel_id=resolved_kernel,
                    origin=resolved_origin,
                )
                turn_seq = started.turn_seq
            else:
                turn_seq = (rec.turn_seq + 1) if rec is not None else 1

            return {
                "status": "ok",
                "mode": "dispatched",
                "session_id": clean_sid,
                "turn_seq": turn_seq,
                "block_reason": None,
                "queue_suspended": False,
            }

        if use_two_phase_lock:
            inject_stack = contextlib.ExitStack()
            guard_release_lock = threading.Lock()
            guard_released = False

            def _release_inject_guard() -> None:
                nonlocal guard_released
                with guard_release_lock:
                    if guard_released:
                        return
                    guard_released = True
                inject_stack.close()

            try:
                # 阶段 1（决策段）：仅在队列锁内判定忙闲与抢占注入锁，判定后立刻释放队列锁。
                with queue_lock_fn(clean_sid):
                    queued_res, resolved_kernel, resolved_origin, rec, probed, effective_suspended = (
                        _decide_in_queue_lock()
                    )
                    if queued_res is not None:
                        return queued_res
                    dispatch_fn = ops.get("dispatch")
                    if callable(dispatch_fn):
                        inject_acquired = bool(
                            inject_stack.enter_context(inject_guard_fn(clean_sid))
                        )
                        if not inject_acquired:
                            # 并发直发命中第一条消息的注入锁：平滑转入 Next Task 队列，绝不报错打回。
                            _release_inject_guard()
                            return _run_enqueue(
                                eff_block="running",
                                eff_suspended=effective_suspended,
                                probed_state=probed,
                            )
                    else:
                        return _finalize_dispatch(
                            None,
                            resolved_kernel=resolved_kernel,
                            resolved_origin=resolved_origin,
                            rec=rec,
                        )

                # 阶段 2（投喂段）：已释放队列锁，仅在消息投喂并确认落盘前持有注入锁；
                # 驱动确认落盘触发 on_submitted 后秒级放锁，绝不横跨 180s 整轮等待持锁。
                dispatch_kwargs: dict[str, Any] = {
                    "session_id": clean_sid,
                    "message": message,
                    "attachments": list(attachments or ()),
                    "skills": list(skills or ()),
                    "employees": list(employees or ()),
                    "source": source,
                    "agent_kernel_id": resolved_kernel,
                    "origin": resolved_origin,
                }
                supports_on_submitted = False
                with contextlib.suppress(TypeError, ValueError):
                    sig = inspect.signature(dispatch_fn)
                    supports_on_submitted = "on_submitted" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in sig.parameters.values()
                    )
                if supports_on_submitted:
                    dispatch_kwargs["on_submitted"] = _release_inject_guard
                disp_res = dispatch_fn(**dispatch_kwargs)
            finally:
                # 兜底确保未触发 on_submitted 的失败/早退路径也彻底释放注入锁，
                # 杜绝持注入锁反拿队列锁的反向套锁。
                _release_inject_guard()

            res_dict = _finalize_dispatch(
                disp_res,
                resolved_kernel=resolved_kernel,
                resolved_origin=resolved_origin,
                rec=rec,
            )
            # 阶段 3（派发后队列收尾）：无注入锁状态下恢复挂起并读取最新队列。
            if callable(post_dispatch_fn):
                post_res = post_dispatch_fn(session_id=clean_sid, dispatch_result=res_dict)
                if isinstance(post_res, Mapping):
                    res_dict.update(post_res)
            return res_dict

        lock_fn = ops.get("session_lock")
        lock_cm = lock_fn(clean_sid) if callable(lock_fn) else contextlib.nullcontext()
        with lock_cm:
            queued_res, resolved_kernel, resolved_origin, rec, _probed, _eff_susp = (
                _decide_in_queue_lock()
            )
            if queued_res is not None:
                return queued_res

            dispatch_fn = ops.get("dispatch")
            disp_res = (
                dispatch_fn(
                    session_id=clean_sid,
                    message=message,
                    attachments=list(attachments or ()),
                    skills=list(skills or ()),
                    employees=list(employees or ()),
                    source=source,
                    agent_kernel_id=resolved_kernel,
                    origin=resolved_origin,
                )
                if callable(dispatch_fn)
                else None
            )
            res_dict = _finalize_dispatch(
                disp_res,
                resolved_kernel=resolved_kernel,
                resolved_origin=resolved_origin,
                rec=rec,
            )
            if callable(post_dispatch_fn):
                post_res = post_dispatch_fn(session_id=clean_sid, dispatch_result=res_dict)
                if isinstance(post_res, Mapping):
                    res_dict.update(post_res)
            return res_dict

    # ──────────────────────────────────────────────────────────────────────────
    # Ring 3 Action 7: interrupt_and_restart_send
    # ──────────────────────────────────────────────────────────────────────────

    @ontological_action(_INTERRUPT_AND_RESTART_SEND_CONTRACT)
    def interrupt_and_restart_send(
        self,
        *,
        session_id: str,
        message: str = "",
        source: str = "web",
        prior_abort_epoch: int = 0,
        is_borrowed_harness: bool = False,
        can_resume_same_session: bool = True,
        preserved_queue_count: int = 0,
        attachments: Sequence[Mapping[str, Any]] | None = None,
        skills: Sequence[str] | None = None,
        employees: Sequence[str] | None = None,
        caller_role: str | None = None,
        caller_is_worker: bool = False,
        agent_kernel_id: str | None = None,
        origin: str | None = None,
        reason: str = "interrupt_and_restart_send",
        runtime_ops: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Interrupt active turn with 4 guards, preserve all N queued tasks, and inject in-place."""
        clean_sid = str(session_id or "").strip()
        if not clean_sid:
            raise ActionContractError("session_id MUST be a non-empty string.")
        if caller_is_worker or caller_role in {"worker", "SubtaskWorkerRole"}:
            raise ActionContractError(
                "Caller bearing SubtaskWorkerRole is strictly prohibited from interrupting sessions."
            )
        if caller_role == "employee_clone":
            raise ActionContractError(
                "Caller bearing employee_clone (depth >= 1) is strictly prohibited from interrupting sessions."
            )

        ops = self._resolve_ops(runtime_ops)
        lock_fn = ops.get("session_lock")
        lock_cm = lock_fn(clean_sid) if callable(lock_fn) else contextlib.nullcontext()

        with lock_cm:
            rec = self._store.get(clean_sid)
            probe_fn = ops.get("probe_interrupt_state")
            probed: Mapping[str, Any] = {}
            if callable(probe_fn):
                raw_probe = probe_fn(clean_sid)
                if isinstance(raw_probe, Mapping):
                    probed = raw_probe

            effective_queue_count = max(
                int(preserved_queue_count),
                int(probed.get("queue_count", preserved_queue_count) or 0),
            )
            effective_borrowed = bool(
                is_borrowed_harness or probed.get("is_borrowed", False)
            )
            effective_can_resume = bool(
                can_resume_same_session and probed.get("can_resume", True)
            )
            is_busy = bool(probed.get("is_busy", True))
            resolved_kernel = str(
                probed.get("kernel")
                or agent_kernel_id
                or (rec.agent_kernel if rec is not None else "claude")
            ).strip().lower()
            resolved_origin = str(
                origin
                or (rec.origin if rec is not None else None)
                or ("web" if source == "web" else "terminal")
            ).strip().lower()
            current_epoch = max(
                int(prior_abort_epoch),
                int(rec.abort_epoch if rec is not None else 0),
                int(probed.get("current_abort_epoch", 0) or 0),
            )

            prior_lifecycle_state = rec.lifecycle_state if rec is not None else None
            prior_block_reason = rec.block_reason if rec is not None else None
            prior_waiting_reason = rec.waiting_reason if rec is not None else None
            prior_summary = rec.summary if rec is not None else None
            resume_q_fn = ops.get("resume_queue")

            # Target is idle: dispatch directly without useless restart
            if not is_busy:
                dispatch_fn = ops.get("dispatch_idle") or ops.get("dispatch")
                if callable(dispatch_fn):
                    disp_res = dispatch_fn(
                        session_id=clean_sid,
                        message=message,
                        attachments=list(attachments or ()),
                        skills=list(skills or ()),
                        employees=list(employees or ()),
                        source=source,
                        agent_kernel_id=resolved_kernel,
                        origin=resolved_origin,
                    )
                    res_dict = dict(disp_res) if isinstance(disp_res, Mapping) else {"status": "ok"}
                else:
                    if can_write_ontology_store(self):
                        self.start_turn(
                            clean_sid,
                            agent_kernel_id=resolved_kernel,
                            origin=resolved_origin,
                        )
                    res_dict = {"status": "ok"}
                if can_write_ontology_store(self) and rec is not None and rec.queue_suspended:
                    self._store.commit_interrupt_resumed(
                        clean_sid,
                        expected_abort_epoch=rec.abort_epoch,
                    )
                if callable(resume_q_fn) and rec is not None and rec.queue_suspended:
                    with contextlib.suppress(Exception):
                        resume_q_fn(
                            clean_sid,
                            abort_epoch=current_epoch,
                            block_reason=None,
                        )
                res_dict.setdefault("status", "ok")
                res_dict["mode"] = "dispatched"
                res_dict["interrupted"] = False
                res_dict["session_id"] = clean_sid
                res_dict["abort_epoch"] = current_epoch
                res_dict["prior_abort_epoch"] = prior_abort_epoch
                res_dict["preserved_queue_count"] = effective_queue_count
                res_dict["queue_suspended"] = False
                res_dict["block_reason"] = None
                res_dict["used_tmux_kill_session"] = False
                return res_dict

            # Guard 4: Same-session continuity check before disturbing active turn
            if not effective_can_resume:
                raise ActionContractError(
                    str(probed.get("no_binding_reason") or "")
                    or "当前会话尚未建立历史记录，无法中断后原地续接；请等待当前轮完成或新建会话。"
                )

            # Guard 2: Suspend queue & bump abort_epoch BEFORE interrupt
            if rec is None and can_write_ontology_store(self):
                rec = self.ensure_managed_session(
                    clean_sid,
                    agent_kernel_id=resolved_kernel,
                    origin=resolved_origin,
                    initial_state="running",
                )
                prior_lifecycle_state = prior_lifecycle_state or rec.lifecycle_state

            if can_write_ontology_store(self):
                try:
                    suspended_rec = self._store.begin_interrupt_and_suspend(
                        clean_sid,
                        reason=reason,
                    )
                except StaleAbortEpochError as exc:
                    raise ActionContractError(str(exc)) from exc
                new_epoch = (
                    suspended_rec.abort_epoch
                    if suspended_rec is not None
                    else current_epoch + 1
                )
            else:
                new_epoch = current_epoch + 1

            suspend_q_fn = ops.get("suspend_queue")
            if callable(suspend_q_fn):
                suspend_q_fn(
                    clean_sid,
                    abort_epoch=new_epoch,
                    block_reason="queue_suspended",
                )

            process_disturbed = False
            try:
                reinject_fn = ops.get("interrupt_and_reinject")
                reinject_extra: dict[str, Any] = {}
                if callable(reinject_fn):
                    raw_reinject = reinject_fn(
                        session_id=clean_sid,
                        message=message,
                        attachments=list(attachments or ()),
                        skills=list(skills or ()),
                        employees=list(employees or ()),
                        source=source,
                        abort_epoch=new_epoch,
                        is_borrowed_harness=effective_borrowed,
                        preserved_queue_count=effective_queue_count,
                    )
                    if not isinstance(raw_reinject, Mapping):
                        raise ActionContractError("Interrupt reinject hook returned invalid result.")
                    reinject_extra = dict(raw_reinject)
                    if effective_borrowed and bool(reinject_extra.get("used_tmux_kill_session")):
                        process_disturbed = bool(reinject_extra.get("process_disturbed", True))
                        raise HarnessReclaimForbiddenError(
                            "Guard 2 violation: borrowed terminal MUST NOT execute tmux kill-session."
                        )
                    if reinject_extra.get("landed") is False:
                        # 仅当明确标注尚未触动旧进程（process_disturbed=False）时才归入 A 类回滚；
                        # 已停/已重建旧进程但新消息未落地（B 类）必须维持 queue_suspended=True 防抢跑。
                        process_disturbed = bool(reinject_extra.get("process_disturbed", True))
                        raise ActionContractError(
                            str(reinject_extra.get("error") or "Interrupt reinjection failed to land.")
                        )
                    process_disturbed = True

                audit_fn = ops.get("write_audit_record")
                if callable(audit_fn):
                    audit_fn(
                        session_id=clean_sid,
                        source=source,
                        preserved_queue_count=effective_queue_count,
                        abort_epoch=new_epoch,
                        kernel=resolved_kernel,
                    )

                if can_write_ontology_store(self):
                    self._store.commit_interrupt_resumed(
                        clean_sid,
                        expected_abort_epoch=new_epoch,
                    )
                if callable(resume_q_fn):
                    resume_q_fn(
                        clean_sid,
                        abort_epoch=new_epoch,
                        block_reason=None,
                    )
            except Exception as exc:
                disturbed = process_disturbed or bool(getattr(exc, "process_disturbed", False))
                if not disturbed:
                    # A 类失败（尚未触动旧进程即被前置拦截）：安全回滚挂起标记并恢复原 lifecycle_state。
                    if can_write_ontology_store(self):
                        with contextlib.suppress(Exception):
                            self._store.rollback_interrupt_suspend(
                                clean_sid,
                                block_reason=prior_block_reason,
                                restore_lifecycle_state=prior_lifecycle_state or "running",
                                waiting_reason=prior_waiting_reason,
                                summary=prior_summary if prior_summary is not None else "",
                            )
                    if callable(resume_q_fn):
                        with contextlib.suppress(Exception):
                            resume_q_fn(
                                clean_sid,
                                abort_epoch=new_epoch,
                                block_reason=None,
                            )
                # B 类失败（已向旧进程发过停止/重建动作但新消息未 landed）：严禁解除 queue_suspended，
                # 保持 queue_suspended=True、递增后的 abort_epoch 与 block_reason="queue_suspended"。
                raise

            result: dict[str, Any] = {
                **reinject_extra,
                "status": "ok",
                "mode": "interrupted_and_dispatched",
                "interrupted": True,
                "session_id": clean_sid,
                "abort_epoch": new_epoch,
                "prior_abort_epoch": prior_abort_epoch,
                "preserved_queue_count": effective_queue_count,
                "queue_suspended": False,
                "block_reason": None,
                "used_tmux_kill_session": bool(reinject_extra.get("used_tmux_kill_session", False)),
            }
            return result

    # ──────────────────────────────────────────────────────────────────────────
    # State Machine Transition Guard & Monotonic Turn Seq
    # ──────────────────────────────────────────────────────────────────────────

    def start_turn(
        self,
        session_id: str,
        *,
        agent_kernel_id: str = "claude",
        origin: str = "terminal",
        summary: str | None = None,
    ) -> SessionOntologyRecord:
        """Start a new active turn for ``session_id`` and bump monotonic ``turn_seq``."""
        clean_sid = str(session_id or "").strip()
        self.ensure_managed_session(
            clean_sid,
            agent_kernel_id=agent_kernel_id,
            origin=origin,
            initial_state="running",
        )
        updated = self._store.start_turn(clean_sid, summary=summary)
        if updated is None:
            raise ActionContractError(
                f"Session '{clean_sid}' disappeared from the store while starting turn."
            )
        return updated

    def bump_abort_epoch(self, session_id: str) -> SessionOntologyRecord | None:
        """Increment ``abort_epoch`` for ``session_id`` on explicit stop/cancel."""
        clean_sid = str(session_id or "").strip()
        if not clean_sid:
            return None
        return self._store.bump_abort_epoch(clean_sid)

    def complete_turn_if_current(
        self,
        session_id: str,
        *,
        turn_seq: int,
        target_state: str = "completed",
        waiting_reason: str | None = None,
        summary: str | None = None,
    ) -> tuple[SessionOntologyRecord | None, bool]:
        """Complete/yield a turn ONLY when ``turn_seq`` matches the latest active turn.

        Late completion/cancellation callbacks carrying ``turn_seq < rec.turn_seq``
        are safely dropped (returns ``(rec, False)``) and NEVER downgrade or cancel
        the currently running turn.
        """
        clean_sid = str(session_id or "").strip()
        rec = self._store.get(clean_sid)
        if rec is None:
            return None, False
        if int(turn_seq) < int(rec.turn_seq):
            logger.warning(
                "Late turn event dropped for session %s: event_turn_seq=%s < current_turn_seq=%s (target=%s)",
                clean_sid,
                turn_seq,
                rec.turn_seq,
                target_state,
            )
            return rec, False
        target = normalize_session_lifecycle_state(target_state)
        try:
            updated = self._store.update_lifecycle_state(
                clean_sid,
                target,
                waiting_reason=waiting_reason,
                summary=summary,
                expected_turn_seq=int(turn_seq),
            )
        except StaleTurnSeqError:
            latest = self._store.get(clean_sid)
            logger.warning(
                "Late turn event dropped under store lock for session %s: event_turn_seq=%s (current=%s)",
                clean_sid,
                turn_seq,
                latest.turn_seq if latest else "?",
            )
            return latest, False
        return updated, updated is not None

    def transition_state(
        self,
        session_id: str,
        target_state: str,
        *,
        reason: str | None = None,
        summary: str | None = None,
        allow_resume: bool = False,
        turn_seq: int | None = None,
    ) -> SessionOntologyRecord:
        """Enforce strict state machine transitions across session lifecycle."""
        clean_sid = str(session_id or "").strip()
        rec = self._store.get(clean_sid)
        if rec is None:
            raise ActionContractError(f"Session '{clean_sid}' not found.")

        if turn_seq is not None and int(turn_seq) < int(rec.turn_seq):
            raise StaleTurnEventError(
                f"Late turn event rejected for session '{clean_sid}': "
                f"event turn_seq={turn_seq} < current turn_seq={rec.turn_seq}."
            )

        current = rec.lifecycle_state
        target = normalize_session_lifecycle_state(target_state)

        # Illegal backward transition: terminal -> active without explicit allow_resume
        if current in TERMINAL_STATES and target not in TERMINAL_STATES and not allow_resume:
            raise ActionContractError(
                f"Illegal state machine transition: session '{clean_sid}' cannot jump backward "
                f"from terminal state '{current}' to '{target}' without explicit resume."
            )

        try:
            updated = self._store.update_lifecycle_state(
                clean_sid,
                target,
                waiting_reason=reason,
                summary=summary,
                expected_turn_seq=turn_seq,
            )
        except StaleTurnSeqError as exc:
            raise StaleTurnEventError(str(exc)) from exc
        if updated is None:
            # 同另外两处：`assert` 在 `-O` 下整句被剥掉，契约会静默消失；这里显式抛。
            raise ActionContractError(
                f"Session '{clean_sid}' disappeared from the store while transitioning to '{target}'."
            )
        return updated

    def reconcile_session_lifecycle(
        self,
        session_id: str,
        *,
        agent_kernel_id: str = "claude",
        origin: str = "terminal",
        is_alive: bool | None = None,
        last_activity_ts: float | None = None,
        observed_error: str | None = None,
        observed_terminal_state: str | None = None,
        waiting_reason: str | None = None,
        observed_active: bool = False,
        turn_seq: int | None = None,
        stale_after_seconds: float = ZOMBIE_IDLE_TIMEOUT_SECONDS,
        now_ts: float | None = None,
        persist: bool = True,
    ) -> SessionOntologyRecord | None:
        """Reconcile a session's ontology five-state lifecycle against live liveness & transcript signals.

        Rules enforced:
        1. Late events with ``turn_seq < rec.turn_seq`` NEVER downgrade an active turn.
        2. Authoritative ``observed_error`` NEVER collapses into ``completed``; if a session
           was previously mis-folded as ``completed`` (or stuck ``running``), it heals to ``error``.
        3. Disconnected sessions (``is_alive is False``) stuck in ``running`` or ``queued`` beyond
           ``stale_after_seconds`` (default 6h) converge to ``error`` (if error observed) or
           ``completed`` — eliminating >6h zombie ``running`` sessions. ``awaiting_input`` is NEVER
           auto-completed below ``ZOMBIE_IDLE_TIMEOUT_SECONDS`` (6h).
        """
        clean_sid = str(session_id or "").strip()
        if not clean_sid:
            return None

        rec = self._store.get(clean_sid)
        if rec is None:
            if not persist:
                return None
            rec = self.ensure_managed_session(
                clean_sid,
                agent_kernel_id=agent_kernel_id,
                origin=origin,
                initial_state="running" if is_alive else "completed",
            )

        if turn_seq is not None and int(turn_seq) < int(rec.turn_seq):
            logger.warning(
                "reconcile_session_lifecycle dropped stale event for %s (event_turn_seq=%s < current=%s)",
                clean_sid,
                turn_seq,
                rec.turn_seq,
            )
            return rec

        now = float(now_ts if now_ts is not None else time.time())
        ref_ts = float(last_activity_ts if last_activity_ts is not None else rec.updated_at or rec.created_at)
        age = max(0.0, now - ref_ts)
        current = rec.lifecycle_state
        target = current
        new_summary = rec.summary
        new_waiting_reason = rec.waiting_reason

        clean_error = str(observed_error).strip() if observed_error else ""
        clean_obs_terminal = (
            normalize_session_lifecycle_state(observed_terminal_state)
            if observed_terminal_state
            else None
        )
        # awaiting_input 绝不纳入僵尸自动结案集合：无论等待多久都保持 awaiting_input，
        # 绝不能被 6 小时超时洗白为 completed。
        zombie_states = {"running", "queued"}

        if observed_active and not clean_error:
            # Active turn observed (e.g., new user prompt / tool call / live runner) supersedes
            # any stale error/completed state from a previous turn.
            target = "running"
            new_waiting_reason = None
            if current == "error":
                new_summary = ""
        elif current == "cancelled":
            # 人工取消（cancelled）为受保护终态：非新一轮活跃重启时，旧轮次的报错或终态观测信号
            # 绝不可将其覆写为 error / completed / awaiting_input。
            target = "cancelled"
        elif clean_error:
            # Error MUST remain explicitly exposed and NEVER folded into completed
            if is_alive is not True or current in {"running", "queued", "completed"}:
                target = "error"
                new_summary = clean_error[:500]
                new_waiting_reason = None
        elif clean_obs_terminal in TERMINAL_STATES:
            if current == "error" and clean_obs_terminal == "completed":
                target = "error"
            elif is_alive is not True:
                target = clean_obs_terminal
                new_waiting_reason = None
        elif clean_obs_terminal == "awaiting_input":
            if current == "error":
                target = "error"
            elif is_alive is not True or current in {"running", "queued", "awaiting_input"}:
                target = "awaiting_input"
                if waiting_reason is not None:
                    new_waiting_reason = waiting_reason
        elif (
            (
                current == "awaiting_input"
                and str(rec.waiting_reason or "").strip().lower() == "end_turn"
                and (is_background_session(rec) or is_alive is False)
                and not session_has_unanswered_interactive_card(clean_sid)
                and not session_has_in_flight_dispatch(clean_sid)
            )
            or (
                current in zombie_states
                and is_alive in {False, None}
                and age >= float(stale_after_seconds)
            )
        ):
            target = "completed"
            new_waiting_reason = None

        if (
            target != current
            or new_summary != rec.summary
            or new_waiting_reason != rec.waiting_reason
        ):
            if not persist:
                rec.lifecycle_state = target
                rec.summary = new_summary
                rec.waiting_reason = new_waiting_reason
                return rec
            try:
                updated = self._store.update_lifecycle_state(
                    clean_sid,
                    target,
                    waiting_reason=new_waiting_reason if new_waiting_reason != rec.waiting_reason else None,
                    summary=new_summary if new_summary != rec.summary else None,
                    expected_turn_seq=turn_seq,
                )
                return updated or rec
            except StaleTurnSeqError:
                return self._store.get(clean_sid) or rec
        return rec

    def list_sessions_by_employee(self, member_post_id: str) -> list[SessionOntologyRecord]:
        """Return sessions explicitly bound to ``member_post_id`` in the ontology store."""
        clean_post = str(member_post_id or "").strip()
        if not clean_post:
            return []
        return [
            rec
            for rec in self._store.list_all()
            if rec.employee_id == clean_post
            or rec.extra.get("employee_id") == clean_post
        ]

    # ──────────────────────────────────────────────────────────────────────────
    # Projection & Graph Discovery & Defensive Admission
    # ──────────────────────────────────────────────────────────────────────────

    def ensure_managed_session(
        self,
        session_id: str,
        *,
        agent_kernel_id: str = "claude",
        origin: str = "terminal",
        initial_state: str = "running",
    ) -> SessionOntologyRecord:
        """保证会话被纳入 SessionOntologyStore 纳管。

        若 session_id 已存在，直接返回其本体记录；
        若尚不存在（存量历史会话或外部 CLI 直接拉起的会话），经本体登记在册的显式动作
        :meth:`adopt_existing_session` 补档，防止流式推进时因找不到实体而抛出未捕获的
        ActionContractError 导致后台线程崩溃。

        这里从前是自己拼一条 ``SessionOntologyRecord`` 直接落库的——绕过了契约，本体里
        于是多出一批来历没经过审计的记录。现在补档这件事本身也是一个本体动作，前置条件
        写在 ``frago.json`` 里（不在册才可补档、不许借补档编造父子关系）。
        """
        clean_sid = str(session_id or "").strip()
        rec = self._store.get(clean_sid)
        if rec is not None:
            return rec

        return self.adopt_existing_session(
            session_id=clean_sid,
            agent_kernel_id=agent_kernel_id,
            origin=origin,
            initial_state=initial_state,
            already_registered=False,
        )

    def get_session(self, session_id: str) -> SessionOntologyRecord | None:
        return self._store.get(session_id)

    def get_session_process(self, session_id: str) -> AgentSessionProcess | None:
        """Return the AgentSessionProcess entity node from the session ontology projection."""
        rec = self.get_session(session_id)
        if rec is None:
            return None
        return self.project_session(session_id).session_process

    def list_sessions(self) -> list[SessionOntologyRecord]:
        return self._store.list_all()

    def list_running_session_ids(self) -> frozenset[str]:
        """Return running session IDs via indexed SQL lookup without deserializing full store."""
        return self._store.list_running_session_ids()

    def project_session(
        self,
        session_id: str,
        *,
        raw_steps: Sequence[Mapping[str, Any]] = (),
        graph: OntologyGraph | None = None,
    ) -> SessionProcessProjection:
        """Project a persisted session record into its complete 5-part ontology graph."""
        rec = self.get_session(session_id)
        if rec is None:
            raise ActionContractError(f"Session '{session_id}' not found in store.")

        raw_dict = {
            "session_id": rec.session_id,
            "agent_type": rec.agent_kernel,
            "status": rec.lifecycle_state,
            "source": rec.origin,
            "source_file": rec.transcript_uri,
        }
        return project_session_process_dict(
            raw_dict,
            raw_steps=raw_steps,
            is_worker=rec.is_worker,
            registry=self._registry,
            graph=graph,
        )

    def build_sessions_graph(self) -> OntologyGraph:
        """Project all stored sessions into an aggregate `OntologyGraph` for cross-session reasoning."""
        g = OntologyGraph()
        for rec in self.list_sessions():
            try:
                self.project_session(rec.session_id, graph=g)
            except Exception:
                logger.debug("Skipping invalid session projection for %s", rec.session_id, exc_info=True)
        return g

    # ──────────────────────────────────────────────────────────────────────────
    # Channel Conversation Rollover, Watermark Sync & Callback Redirection (WP-2)
    # ──────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _parse_conv_key_parts(conv_key: str) -> tuple[str, str, str]:
        clean = str(conv_key or "").strip()
        if ":" not in clean:
            return ("channel", clean, "")
        parts = clean.split(":")
        channel_id = parts[0].strip() or "channel"
        if len(parts) >= 3:
            # 严禁将多机器人配置档（如 cli_xxx）或 oc_ 前缀误判为 chat_type。
            middle = parts[1].strip()
            known_chat_types = {"p2p", "group", "private", "direct", "topic"}
            chat_type = middle if middle.lower() in known_chat_types else ""
            return (channel_id, parts[-1].strip(), chat_type)
        return (channel_id, parts[1].strip(), "")

    def get_channel_conversation(self, conv_key: str) -> dict[str, Any] | None:
        return self._store.get_channel_conversation(conv_key)

    def list_channel_conversations(self) -> list[dict[str, Any]]:
        return self._store.list_channel_conversations()

    def list_channel_conversations_updated_since(self, since_ts: int) -> list[dict[str, Any]]:
        return self._store.list_channel_conversations_updated_since(since_ts)

    def find_channel_conversation_by_active_session(self, session_id: str) -> dict[str, Any] | None:
        return self._store.find_channel_conversation_by_active_session(session_id)

    def get_channel_conversation_generations(self, conv_key: str) -> list[dict[str, Any]]:
        return self._store.get_channel_conversation_generations(conv_key)

    def list_channel_generation_rows_by_session(self) -> dict[str, dict[str, Any]]:
        return self._store.list_channel_generation_rows_by_session()

    def _ensure_channel_conv_row_unlocked(
        self,
        conn: Any,
        *,
        conv_key: str,
        channel_id: str = "",
        chat_id: str = "",
        chat_type: str = "",
        thread_id: str | None = None,
        active_session_id: str | None = None,
        agent_kernel: str = "",
        binding_fingerprint: str | None = None,
        now_ts: int,
    ) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM channel_conversations WHERE conv_key = ?",
            (conv_key,),
        ).fetchone()
        if row is not None:
            return dict(row)
        p_ch, p_chat, p_type = self._parse_conv_key_parts(conv_key)
        eff_ch = (channel_id or p_ch).strip() or "channel"
        eff_chat = (chat_id or p_chat).strip()
        eff_type = (chat_type or p_type).strip()
        eff_sid = (active_session_id or "").strip() or None
        conn.execute(
            """
            INSERT INTO channel_conversations(
                conv_key, channel_id, chat_id, chat_type, thread_id,
                state, active_session_id, active_generation, slot_key,
                binding_fingerprint, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'active', ?, 1, ?, ?, ?, ?)
            """,
            (
                conv_key,
                eff_ch,
                eff_chat,
                eff_type,
                (thread_id or "").strip() or None,
                eff_sid,
                conv_key,
                (binding_fingerprint or "").strip() or None,
                now_ts,
                now_ts,
            ),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO channel_conversation_generations(
                conv_key, generation, slot_key, session_id, agent_kernel,
                carry_handoff_context, created_at
            ) VALUES (?, 1, ?, ?, ?, 1, ?)
            """,
            (
                conv_key,
                conv_key,
                eff_sid,
                (agent_kernel or "").strip() or None,
                now_ts,
            ),
        )
        created = conn.execute(
            "SELECT * FROM channel_conversations WHERE conv_key = ?",
            (conv_key,),
        ).fetchone()
        return dict(created)

    def ensure_channel_conversation(
        self,
        conv_key: str,
        *,
        channel_id: str = "",
        chat_id: str = "",
        chat_type: str = "",
        thread_id: str | None = None,
        active_session_id: str | None = None,
        agent_kernel: str = "",
        binding_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        """Idempotently ensure a G1 row exists for ``conv_key``."""
        clean_conv = str(conv_key or "").strip()
        now_ts = int(time.time())
        with self._store._borrow_conn() as conn, self._store._write_tx(conn):
            return self._ensure_channel_conv_row_unlocked(
                conn,
                conv_key=clean_conv,
                channel_id=channel_id,
                chat_id=chat_id,
                chat_type=chat_type,
                thread_id=thread_id,
                active_session_id=active_session_id,
                agent_kernel=agent_kernel,
                binding_fingerprint=binding_fingerprint,
                now_ts=now_ts,
            )

    def mark_channel_rollover_pending(
        self,
        conv_key: str,
        *,
        reason: str,
        active_session_id: str | None = None,
        channel_id: str = "",
        chat_id: str = "",
        chat_type: str = "",
        agent_kernel: str = "",
        last_user_activity_at: int | None = None,
    ) -> dict[str, Any]:
        """Phase A: persist ``rollover_pending`` without spawning the next generation."""
        clean_conv = str(conv_key or "").strip()
        now_ts = int(time.time())
        with self._store._borrow_conn() as conn, self._store._write_tx(conn):
            cur = self._ensure_channel_conv_row_unlocked(
                conn,
                conv_key=clean_conv,
                channel_id=channel_id,
                chat_id=chat_id,
                chat_type=chat_type,
                active_session_id=active_session_id,
                agent_kernel=agent_kernel,
                now_ts=now_ts,
            )
            eff_sid = (active_session_id or "").strip() or cur.get("active_session_id")
            eff_activity = (
                int(last_user_activity_at)
                if last_user_activity_at is not None
                else cur.get("last_user_activity_at")
            )
            # Do not downgrade an in-flight rolling_over compensation state back to pending.
            next_state = (
                "rolling_over"
                if cur.get("state") == "rolling_over"
                else "rollover_pending"
            )
            conn.execute(
                """
                UPDATE channel_conversations
                SET state = ?, rollover_reason = ?, active_session_id = ?,
                    last_user_activity_at = ?, updated_at = ?
                WHERE conv_key = ?
                """,
                (next_state, str(reason or "").strip(), eff_sid, eff_activity, now_ts, clean_conv),
            )
            if eff_sid:
                conn.execute(
                    """
                    UPDATE channel_conversation_generations
                    SET session_id = COALESCE(NULLIF(session_id, ''), ?),
                        agent_kernel = COALESCE(NULLIF(agent_kernel, ''), ?)
                    WHERE conv_key = ? AND generation = ?
                    """,
                    (
                        eff_sid,
                        (agent_kernel or "").strip() or None,
                        clean_conv,
                        int(cur.get("active_generation") or 1),
                    ),
                )
            return dict(
                conn.execute(
                    "SELECT * FROM channel_conversations WHERE conv_key = ?",
                    (clean_conv,),
                ).fetchone()
            )

    def record_channel_user_activity(
        self,
        conv_key: str,
        *,
        active_session_id: str | None = None,
        channel_id: str = "",
        chat_id: str = "",
        chat_type: str = "",
        agent_kernel: str = "",
        activity_ts: int | None = None,
        clear_pending_reason: bool = False,
    ) -> dict[str, Any]:
        """Persist latest user activity timestamp without disturbing pending/rolling_over unless asked."""
        clean_conv = str(conv_key or "").strip()
        now_ts = int(time.time())
        ts = now_ts if activity_ts is None else int(activity_ts)
        with self._store._borrow_conn() as conn, self._store._write_tx(conn):
            cur = self._ensure_channel_conv_row_unlocked(
                conn,
                conv_key=clean_conv,
                channel_id=channel_id,
                chat_id=chat_id,
                chat_type=chat_type,
                active_session_id=active_session_id,
                agent_kernel=agent_kernel,
                now_ts=now_ts,
            )
            eff_sid = (active_session_id or "").strip() or cur.get("active_session_id")
            if clear_pending_reason and cur.get("state") == "rollover_pending":
                next_state = "active"
                next_reason = None
            else:
                next_state = str(cur.get("state") or "active")
                next_reason = cur.get("rollover_reason")
            conn.execute(
                """
                UPDATE channel_conversations
                SET state = ?, rollover_reason = ?, active_session_id = ?,
                    last_user_activity_at = ?, updated_at = ?
                WHERE conv_key = ?
                """,
                (next_state, next_reason, eff_sid, ts, now_ts, clean_conv),
            )
            return dict(
                conn.execute(
                    "SELECT * FROM channel_conversations WHERE conv_key = ?",
                    (clean_conv,),
                ).fetchone()
            )

    def prepare_channel_rollover(
        self,
        *,
        conv_key: str,
        from_session_id: str,
        from_generation: int,
        to_generation: int,
        slot_key: str,
        carry_handoff_context: bool,
        reason: str,
        agent_kernel: str = "",
        handoff_artifact: Mapping[str, Any] | None = None,
        channel_id: str = "",
        chat_id: str = "",
        chat_type: str = "",
    ) -> dict[str, Any]:
        """Phase B step 1: persist ``SessionHandoffArtifact`` and enter ``rolling_over`` before launch.

        Keeping ``active_generation == from_generation`` until launch succeeds ensures a
        startup error (429 / auth / ``TmuxStartupError``) never loses the handoff artifact
        and permits idempotent retry on the next inbound message.
        """
        clean_conv = str(conv_key or "").strip()
        clean_from = str(from_session_id or "").strip()
        now_ts = int(time.time())
        artifact_dict = dict(handoff_artifact) if isinstance(handoff_artifact, Mapping) else None
        handoff_id = str((artifact_dict or {}).get("handoff_id") or "").strip() or None
        artifact_json = (
            json.dumps(artifact_dict, ensure_ascii=False, separators=(",", ":"))
            if artifact_dict is not None
            else None
        )
        with self._store._borrow_conn() as conn, self._store._write_tx(conn):
            self._ensure_channel_conv_row_unlocked(
                conn,
                conv_key=clean_conv,
                channel_id=channel_id,
                chat_id=chat_id,
                chat_type=chat_type,
                active_session_id=clean_from or None,
                agent_kernel=agent_kernel,
                now_ts=now_ts,
            )
            conn.execute(
                """
                UPDATE channel_conversations
                SET state = 'rolling_over', rollover_reason = ?, updated_at = ?
                WHERE conv_key = ?
                """,
                (str(reason or "").strip(), now_ts, clean_conv),
            )
            if clean_from:
                conn.execute(
                    """
                    UPDATE channel_conversation_generations
                    SET session_id = COALESCE(NULLIF(session_id, ''), ?),
                        agent_kernel = COALESCE(NULLIF(agent_kernel, ''), ?)
                    WHERE conv_key = ? AND generation = ?
                    """,
                    (clean_from, (agent_kernel or "").strip() or None, clean_conv, int(from_generation)),
                )
            conn.execute(
                """
                INSERT INTO channel_conversation_generations(
                    conv_key, generation, slot_key, session_id, agent_kernel,
                    rollover_reason, carry_handoff_context, handoff_id,
                    handoff_artifact_json, created_at
                ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conv_key, generation) DO UPDATE SET
                    slot_key = excluded.slot_key,
                    agent_kernel = COALESCE(excluded.agent_kernel, channel_conversation_generations.agent_kernel),
                    rollover_reason = excluded.rollover_reason,
                    carry_handoff_context = excluded.carry_handoff_context,
                    handoff_id = COALESCE(excluded.handoff_id, channel_conversation_generations.handoff_id),
                    handoff_artifact_json = COALESCE(excluded.handoff_artifact_json, channel_conversation_generations.handoff_artifact_json)
                """,
                (
                    clean_conv,
                    int(to_generation),
                    str(slot_key).strip(),
                    (agent_kernel or "").strip() or None,
                    str(reason or "").strip(),
                    1 if carry_handoff_context else 0,
                    handoff_id,
                    artifact_json,
                    now_ts,
                ),
            )
            return dict(
                conn.execute(
                    "SELECT * FROM channel_conversation_generations WHERE conv_key = ? AND generation = ?",
                    (clean_conv, int(to_generation)),
                ).fetchone()
            )

    @staticmethod
    def _record_handoff_relation_unlocked(
        conn: Any,
        *,
        from_session_id: str,
        to_session_id: str,
        note: str,
        now_ts: int,
        conv_key: str,
        to_generation: int,
        slot_key: str,
        agent_kernel: str = "",
        cwd: str = "",
        employee_id: str | None = None,
    ) -> None:
        """Ensure target session row exists and record ``session_relations(kind='handoff')``."""
        if not from_session_id or not to_session_id or from_session_id == to_session_id:
            return
        # Ensure target session record exists so foreign keys & relation graph remain consistent.
        target_row = conn.execute(
            "SELECT session_id, extra_json FROM sessions WHERE session_id = ?",
            (to_session_id,),
        ).fetchone()
        if target_row is None:
            src_row = conn.execute(
                "SELECT agent_kernel_id, cwd, employee_id FROM sessions WHERE session_id = ?",
                (from_session_id,),
            ).fetchone()
            eff_kernel = (
                (agent_kernel or "").strip()
                or (str(src_row["agent_kernel_id"]) if src_row is not None else "")
                or "coreagent"
            )
            if eff_kernel == "claude-code":
                eff_kernel = "claude"
            eff_cwd = cwd or (str(src_row["cwd"]) if src_row is not None else "")
            eff_emp = employee_id or (str(src_row["employee_id"]) if src_row is not None and src_row["employee_id"] else None)
            extra_str = json.dumps(
                {
                    "conv_key": conv_key,
                    "generation": int(to_generation),
                    "slot_key": slot_key,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            conn.execute(
                """
                INSERT INTO sessions(
                    session_id, agent_kernel_id, origin, is_worker, cwd,
                    employee_id, transcript_uri, prompt_head, clone_depth,
                    created_at, extra_json
                ) VALUES (?, ?, 'channel', 0, ?, ?, '', '', 0, ?, ?)
                """,
                (to_session_id, eff_kernel, eff_cwd, eff_emp, now_ts, extra_str),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO session_state(
                    session_id, lifecycle_state, turn_seq, abort_epoch,
                    step_count, assistant_steps, tool_calls, context_tokens,
                    context_window, watermark_updated_at,
                    queue_suspended, block_reason, waiting_reason,
                    summary, updated_at, state_extra_json
                ) VALUES (?, 'running', 1, 0, 0, 0, 0, 0, NULL, NULL, 0, NULL, NULL, '', ?, '{}')
                """,
                (to_session_id, now_ts),
            )

        # Persist superseded_by marker on old session extra_json for direct session-chain walks.
        old_row = conn.execute(
            "SELECT extra_json FROM sessions WHERE session_id = ?",
            (from_session_id,),
        ).fetchone()
        if old_row is not None:
            old_extra: dict[str, Any] = {}
            with contextlib.suppress(json.JSONDecodeError, ValueError, TypeError):
                parsed = json.loads(old_row["extra_json"] or "{}")
                if isinstance(parsed, dict):
                    old_extra = parsed
            old_extra["superseded_by"] = to_session_id
            old_extra.setdefault("conv_key", conv_key)
            conn.execute(
                "UPDATE sessions SET extra_json = ? WHERE session_id = ?",
                (json.dumps(old_extra, ensure_ascii=False, separators=(",", ":")), from_session_id),
            )

        conn.execute(
            """
            INSERT INTO session_relations(
                child_session_id, parent_session_id, relation_kind,
                anchor_id, note, closed, closed_at, closed_by,
                created_at, updated_at
            ) VALUES (?, ?, 'handoff', NULL, ?, 0, NULL, NULL, ?, ?)
            ON CONFLICT(child_session_id) DO UPDATE SET
                parent_session_id = excluded.parent_session_id,
                relation_kind = 'handoff',
                note = excluded.note,
                updated_at = excluded.updated_at
            """,
            (to_session_id, from_session_id, note, now_ts, now_ts),
        )
        SessionOntologyStore._bump_relations_version_unlocked(conn)

    @ontological_action(_ROLLOVER_CHANNEL_SESSION_CONTRACT)
    def rollover_channel_session(
        self,
        *,
        conv_key: str,
        from_session_id: str,
        from_generation: int,
        to_generation: int,
        slot_key: str,
        carry_handoff_context: bool = True,
        reason: str = "soft_steps",
        trigger_tier: str = "soft",
        old_turn_drained: bool = True,  # noqa: ARG002 — enforced by Ring 3 contract
        has_active_dispatches: bool = False,  # noqa: ARG002 — enforced by Ring 3 contract
        has_pending_decisions: bool = False,  # noqa: ARG002 — enforced by Ring 3 contract
        channel_id: str = "",
        chat_id: str = "",
        chat_type: str = "",
        thread_id: str | None = None,
        agent_kernel: str = "",
        employee_id: str | None = None,
        cwd: str = "",
        binding_fingerprint: str | None = None,
        to_session_id: str | None = None,
        handoff_artifact: Mapping[str, Any] | None = None,
        handoff_artifact_chars: int = 0,
        llm_calls: int = 0,
        last_user_activity_at: int | None = None,
        watermark_snapshot: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically advance a channel conversation generation under Ring 3 contract guardrails."""
        clean_conv = str(conv_key or "").strip()
        clean_from = str(from_session_id or "").strip()
        clean_slot = str(slot_key or "").strip()
        clean_to = (str(to_session_id or "").strip() or None)
        clean_reason = str(reason or "").strip()
        clean_tier = str(trigger_tier or "soft").strip().lower()
        now_ts = int(time.time())

        artifact_dict = dict(handoff_artifact) if isinstance(handoff_artifact, Mapping) else None
        eff_handoff_id = str((artifact_dict or {}).get("handoff_id") or "").strip() or None
        artifact_json = (
            json.dumps(artifact_dict, ensure_ascii=False, separators=(",", ":"))
            if artifact_dict is not None
            else None
        )
        eff_chars = int(handoff_artifact_chars or 0)
        if artifact_dict is not None and eff_chars == 0:
            eff_chars = int(
                artifact_dict.get("char_count")
                or len(str(artifact_dict.get("content") or ""))
            )

        is_auto = clean_tier != "manual"
        rel_note = f"{'auto_rollover' if is_auto else 'manual'}:{clean_reason}"
        superseded_marker = clean_to if clean_to else f"slot:{clean_slot}"

        with self._store._borrow_conn() as conn, self._store._write_tx(conn):
            cur = self._ensure_channel_conv_row_unlocked(
                conn,
                conv_key=clean_conv,
                channel_id=channel_id,
                chat_id=chat_id,
                chat_type=chat_type,
                thread_id=thread_id,
                active_session_id=clean_from or None,
                agent_kernel=agent_kernel,
                binding_fingerprint=binding_fingerprint,
                now_ts=now_ts,
            )
            eff_activity = (
                int(last_user_activity_at)
                if last_user_activity_at is not None
                else cur.get("last_user_activity_at")
            )
            wm = watermark_snapshot if isinstance(watermark_snapshot, Mapping) else None
            if wm is not None:
                conn.execute(
                    """
                    UPDATE channel_conversation_generations
                    SET session_id = COALESCE(NULLIF(session_id, ''), ?),
                        agent_kernel = COALESCE(NULLIF(agent_kernel, ''), ?),
                        superseded_by = ?,
                        rollover_reason = ?,
                        assistant_steps = ?,
                        tool_calls = ?,
                        context_tokens = ?,
                        context_window = ?,
                        retired_at = ?
                    WHERE conv_key = ? AND generation = ?
                    """,
                    (
                        clean_from or None,
                        (agent_kernel or "").strip() or None,
                        superseded_marker,
                        clean_reason,
                        max(0, int(wm.get("assistant_steps") or 0)),
                        max(0, int(wm.get("tool_calls") or 0)),
                        max(0, int(wm.get("context_tokens") or 0)),
                        wm.get("context_window"),
                        now_ts,
                        clean_conv,
                        int(from_generation),
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE channel_conversation_generations
                    SET session_id = COALESCE(NULLIF(session_id, ''), ?),
                        agent_kernel = COALESCE(NULLIF(agent_kernel, ''), ?),
                        superseded_by = ?,
                        rollover_reason = ?,
                        retired_at = ?
                    WHERE conv_key = ? AND generation = ?
                    """,
                    (
                        clean_from or None,
                        (agent_kernel or "").strip() or None,
                        superseded_marker,
                        clean_reason,
                        now_ts,
                        clean_conv,
                        int(from_generation),
                    ),
                )

            conn.execute(
                """
                INSERT INTO channel_conversation_generations(
                    conv_key, generation, slot_key, session_id, agent_kernel,
                    rollover_reason, carry_handoff_context, handoff_id,
                    handoff_artifact_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conv_key, generation) DO UPDATE SET
                    slot_key = excluded.slot_key,
                    session_id = COALESCE(excluded.session_id, channel_conversation_generations.session_id),
                    agent_kernel = COALESCE(excluded.agent_kernel, channel_conversation_generations.agent_kernel),
                    rollover_reason = excluded.rollover_reason,
                    carry_handoff_context = excluded.carry_handoff_context,
                    handoff_id = COALESCE(excluded.handoff_id, channel_conversation_generations.handoff_id),
                    handoff_artifact_json = COALESCE(excluded.handoff_artifact_json, channel_conversation_generations.handoff_artifact_json)
                """,
                (
                    clean_conv,
                    int(to_generation),
                    clean_slot,
                    clean_to,
                    (agent_kernel or "").strip() or None,
                    clean_reason,
                    1 if carry_handoff_context else 0,
                    eff_handoff_id,
                    artifact_json,
                    now_ts,
                ),
            )

            conn.execute(
                """
                UPDATE channel_conversations
                SET state = 'active',
                    active_session_id = ?,
                    active_generation = ?,
                    slot_key = ?,
                    rollover_reason = ?,
                    binding_fingerprint = COALESCE(?, binding_fingerprint),
                    last_user_activity_at = ?,
                    updated_at = ?
                WHERE conv_key = ?
                """,
                (
                    clean_to,
                    int(to_generation),
                    clean_slot,
                    clean_reason,
                    (binding_fingerprint or "").strip() or None,
                    eff_activity,
                    now_ts,
                    clean_conv,
                ),
            )

            if clean_to and clean_from and clean_to != clean_from:
                self._record_handoff_relation_unlocked(
                    conn,
                    from_session_id=clean_from,
                    to_session_id=clean_to,
                    note=rel_note,
                    now_ts=now_ts,
                    conv_key=clean_conv,
                    to_generation=int(to_generation),
                    slot_key=clean_slot,
                    agent_kernel=agent_kernel,
                    cwd=cwd,
                    employee_id=employee_id,
                )
            elif clean_from:
                # Pending claim (agy/codex/opencode): store slot:<slot_key> so callbacks can wait/follow.
                old_row = conn.execute(
                    "SELECT extra_json FROM sessions WHERE session_id = ?",
                    (clean_from,),
                ).fetchone()
                if old_row is not None:
                    old_extra = {}
                    with contextlib.suppress(json.JSONDecodeError, ValueError, TypeError):
                        parsed = json.loads(old_row["extra_json"] or "{}")
                        if isinstance(parsed, dict):
                            old_extra = parsed
                    old_extra["superseded_by"] = superseded_marker
                    old_extra.setdefault("conv_key", clean_conv)
                    conn.execute(
                        "UPDATE sessions SET extra_json = ? WHERE session_id = ?",
                        (json.dumps(old_extra, ensure_ascii=False, separators=(",", ":")), clean_from),
                    )

        return {
            "conv_key": clean_conv,
            "from_session_id": clean_from,
            "to_session_id": clean_to,
            "active_generation": int(to_generation),
            "slot_key": clean_slot,
            "relation_kind": "handoff",
            "auto_rollover": is_auto,
            "trigger_tier": clean_tier,
            "reason": clean_reason,
            "handoff_id": eff_handoff_id,
            "handoff_artifact_chars": eff_chars,
            "llm_calls": int(llm_calls),
            "state": "active",
        }

    def bind_claimed_channel_generation(
        self,
        conv_key: str,
        slot_key: str,
        claimed_session_id: str,
        *,
        agent_kernel: str = "",
        cwd: str = "",
        employee_id: str | None = None,
    ) -> bool:
        """Atomically backfill the real ``session_id`` once a claim-based kernel claims ``slot_key``."""
        clean_conv = str(conv_key or "").strip()
        clean_slot = str(slot_key or "").strip()
        clean_sid = str(claimed_session_id or "").strip()
        if not clean_conv or not clean_slot or not clean_sid:
            return False
        now_ts = int(time.time())
        with self._store._borrow_conn() as conn, self._store._write_tx(conn):
            gen_row = conn.execute(
                """
                SELECT generation, session_id, rollover_reason
                FROM channel_conversation_generations
                WHERE conv_key = ? AND slot_key = ?
                ORDER BY generation DESC LIMIT 1
                """,
                (clean_conv, clean_slot),
            ).fetchone()
            if gen_row is None:
                return False
            target_gen = int(gen_row["generation"])
            reason = str(gen_row["rollover_reason"] or "rollover")
            conn.execute(
                """
                UPDATE channel_conversation_generations
                SET session_id = ?,
                    agent_kernel = COALESCE(NULLIF(?, ''), agent_kernel)
                WHERE conv_key = ? AND generation = ?
                """,
                (clean_sid, (agent_kernel or "").strip(), clean_conv, target_gen),
            )
            conn.execute(
                """
                UPDATE channel_conversations
                SET active_session_id = ?, updated_at = ?
                WHERE conv_key = ? AND slot_key = ?
                """,
                (clean_sid, now_ts, clean_conv, clean_slot),
            )
            if target_gen > 1:
                prev_row = conn.execute(
                    """
                    SELECT session_id FROM channel_conversation_generations
                    WHERE conv_key = ? AND generation = ?
                    """,
                    (clean_conv, target_gen - 1),
                ).fetchone()
                conn.execute(
                    """
                    UPDATE channel_conversation_generations
                    SET superseded_by = ?
                    WHERE conv_key = ? AND generation = ?
                    """,
                    (clean_sid, clean_conv, target_gen - 1),
                )
                prev_sid = str(prev_row["session_id"] or "").strip() if prev_row is not None else ""
                if prev_sid and prev_sid != clean_sid:
                    is_manual = reason.startswith("manual")
                    note = f"{'manual' if is_manual else 'auto_rollover'}:{reason}"
                    self._record_handoff_relation_unlocked(
                        conn,
                        from_session_id=prev_sid,
                        to_session_id=clean_sid,
                        note=note,
                        now_ts=now_ts,
                        conv_key=clean_conv,
                        to_generation=target_gen,
                        slot_key=clean_slot,
                        agent_kernel=agent_kernel,
                        cwd=cwd,
                        employee_id=employee_id,
                    )
        return True

    def update_channel_delivery_receipt(
        self,
        conv_key: str,
        *,
        session_id: str | None,
        turn_marker: str | None,
    ) -> bool:
        """Persist confirmed outbound delivery cursor onto ``channel_conversations``."""
        clean_conv = str(conv_key or "").strip()
        clean_marker = str(turn_marker or "").strip()
        if not clean_conv or not clean_marker:
            return False
        now_ts = int(time.time())
        with self._store._borrow_conn() as conn, self._store._write_tx(conn):
            row = conn.execute(
                "SELECT conv_key FROM channel_conversations WHERE conv_key = ?",
                (clean_conv,),
            ).fetchone()
            if row is None:
                self._ensure_channel_conv_row_unlocked(
                    conn,
                    conv_key=clean_conv,
                    active_session_id=session_id,
                    now_ts=now_ts,
                )
            conn.execute(
                """
                UPDATE channel_conversations
                SET last_delivered_session_id = ?,
                    last_delivered_turn_marker = ?,
                    updated_at = ?
                WHERE conv_key = ?
                """,
                ((session_id or "").strip() or None, clean_marker, now_ts, clean_conv),
            )
        return True

    def upsert_channel_outbound_route(
        self,
        conv_key: str,
        *,
        channel: str,
        reply_context: Mapping[str, Any] | None = None,
        session_id: str | None = None,
        employee_id: str | None = None,
        agent_kernel: str | None = None,
    ) -> bool:
        """Atomically persist sanitized external outbound route onto ``channel_conversations`` (~R)."""
        clean_conv = str(conv_key or "").strip()
        clean_channel = str(channel or "").strip()
        if not clean_conv or clean_conv == "__fallback__" or not clean_channel:
            return False
        ch_low = clean_channel.lower()
        if ch_low in _NON_PERSISTABLE_OUTBOUND_CHANNELS:
            return False

        sanitized_ctx = sanitize_outbound_reply_context(reply_context)
        ctx_json = (
            json.dumps(sanitized_ctx, ensure_ascii=False, separators=(",", ":"))
            if sanitized_ctx
            else None
        )
        clean_sid = (str(session_id or "").strip()) or None
        clean_emp = (str(employee_id or "").strip()) or None
        explicit_chat_id = str(
            sanitized_ctx.get("chat_id")
            or sanitized_ctx.get("channel_id")
            or sanitized_ctx.get("sender_id")
            or sanitized_ctx.get("sender")
            or ""
        ).strip()
        explicit_chat_type = str(sanitized_ctx.get("chat_type") or "").strip()
        base_ch = clean_channel.split(":", 1)[0].strip() if ":" in clean_channel else clean_channel

        now_ts = int(time.time())
        with self._store._borrow_conn() as conn, self._store._write_tx(conn):
            row = conn.execute(
                "SELECT * FROM channel_conversations WHERE conv_key = ?",
                (clean_conv,),
            ).fetchone()
            if row is None:
                self._ensure_channel_conv_row_unlocked(
                    conn,
                    conv_key=clean_conv,
                    channel_id=base_ch,
                    chat_id=explicit_chat_id,
                    chat_type=explicit_chat_type,
                    active_session_id=clean_sid,
                    agent_kernel=str(agent_kernel or "").strip(),
                    now_ts=now_ts,
                )
                row = conn.execute(
                    "SELECT * FROM channel_conversations WHERE conv_key = ?",
                    (clean_conv,),
                ).fetchone()
            cur = dict(row) if row is not None else {}
            eff_chat_id = explicit_chat_id or str(cur.get("chat_id") or "").strip()
            eff_chat_type = explicit_chat_type or str(cur.get("chat_type") or "").strip()
            eff_ctx_json = ctx_json if ctx_json is not None else cur.get("outbound_reply_context_json")
            eff_emp = clean_emp if clean_emp is not None else cur.get("outbound_employee_id")
            eff_sid = clean_sid if clean_sid is not None else cur.get("active_session_id")
            eff_updated = max(now_ts, int(cur.get("updated_at") or 0))
            conn.execute(
                """
                UPDATE channel_conversations
                SET outbound_channel = ?,
                    outbound_reply_context_json = ?,
                    outbound_employee_id = ?,
                    chat_id = ?,
                    chat_type = ?,
                    active_session_id = COALESCE(active_session_id, ?),
                    updated_at = ?
                WHERE conv_key = ?
                """,
                (
                    clean_channel,
                    eff_ctx_json,
                    eff_emp,
                    eff_chat_id,
                    eff_chat_type,
                    eff_sid,
                    eff_updated,
                    clean_conv,
                ),
            )
        return True

    def touch_channel_callback_wakeup(self, session_id: str) -> str | None:
        """Strictly-monotonically bump ``updated_at`` for the channel conversation bound to ``session_id``.

        Works across processes (even when ``PrimaryAgentService._instance`` is None in a
        worker/CLI process) so the running server watcher discovers and monitors the woken
        external channel session regardless of warm_convs or age windows.
        """
        clean_sid = str(session_id or "").strip()
        if not clean_sid or not self._store._has_any_backing_file():
            return None
        now_ts = int(time.time())
        with self._store._borrow_conn() as conn, self._store._write_tx(conn):
            row = conn.execute(
                """
                SELECT conv_key, updated_at FROM channel_conversations
                WHERE active_session_id = ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (clean_sid,),
            ).fetchone()
            if row is None:
                gen = conn.execute(
                    """
                    SELECT conv_key FROM channel_conversation_generations
                    WHERE session_id = ?
                    ORDER BY generation DESC
                    LIMIT 1
                    """,
                    (clean_sid,),
                ).fetchone()
                if gen is None:
                    return None
                row = conn.execute(
                    "SELECT conv_key, updated_at FROM channel_conversations WHERE conv_key = ?",
                    (str(gen["conv_key"]),),
                ).fetchone()
                if row is None:
                    return None
            conv_key = str(row["conv_key"])
            prev_ts = int(row["updated_at"] or 0)
            next_ts = max(now_ts, prev_ts + 1)
            conn.execute(
                "UPDATE channel_conversations SET updated_at = ? WHERE conv_key = ?",
                (next_ts, conv_key),
            )
            return conv_key

    def resolve_effective_callback_target(
        self,
        caller_session_id: str,
        *,
        caller_conv_key: str | None = None,
    ) -> dict[str, Any]:
        """Follow the ``superseded_by`` chain (cycle-safe) to the active channel generation."""
        orig_sid = str(caller_session_id or "").strip()
        if not orig_sid:
            return {
                "target_session_id": "",
                "redirected_from": None,
                "pending_claim": False,
                "conv_key": caller_conv_key,
                "slot_key": None,
                "active_generation": None,
                "superseded": False,
            }
        if not self._store._has_any_backing_file():
            return {
                "target_session_id": orig_sid,
                "redirected_from": None,
                "pending_claim": False,
                "conv_key": caller_conv_key,
                "slot_key": None,
                "active_generation": None,
                "superseded": False,
            }

        cur = orig_sid
        visited: set[str] = set()
        conv_key: str | None = (str(caller_conv_key or "").strip() or None)
        slot_key: str | None = None
        active_gen: int | None = None
        pending_claim = False
        superseded = False

        with self._store._borrow_conn() as conn:
            for _ in range(32):
                if not cur or cur in visited:
                    break
                visited.add(cur)

                if cur.startswith("slot:"):
                    raw_slot = cur[5:].strip()
                    slot_key = raw_slot
                    superseded = True
                    slot_row = conn.execute(
                        """
                        SELECT conv_key, generation, session_id, superseded_by
                        FROM channel_conversation_generations
                        WHERE slot_key = ?
                        ORDER BY generation DESC LIMIT 1
                        """,
                        (raw_slot,),
                    ).fetchone()
                    if slot_row is not None:
                        conv_key = str(slot_row["conv_key"] or conv_key or "").strip() or conv_key
                        active_gen = int(slot_row["generation"])
                        claimed_sid = str(slot_row["session_id"] or "").strip()
                        nxt = str(slot_row["superseded_by"] or "").strip()
                        if claimed_sid and claimed_sid not in visited:
                            cur = claimed_sid
                            continue
                        if nxt and nxt not in visited:
                            cur = nxt
                            continue
                    if conv_key:
                        crow = conn.execute(
                            "SELECT active_session_id, active_generation, slot_key FROM channel_conversations WHERE conv_key = ?",
                            (conv_key,),
                        ).fetchone()
                        if crow is not None:
                            active_gen = int(crow["active_generation"] or 1)
                            slot_key = str(crow["slot_key"] or slot_key or "").strip() or slot_key
                            active_sid = str(crow["active_session_id"] or "").strip()
                            if active_sid and active_sid not in visited:
                                cur = active_sid
                                continue
                    pending_claim = True
                    break

                gen_row = conn.execute(
                    """
                    SELECT conv_key, generation, slot_key, superseded_by
                    FROM channel_conversation_generations
                    WHERE session_id = ?
                    ORDER BY generation DESC LIMIT 1
                    """,
                    (cur,),
                ).fetchone()
                if gen_row is not None:
                    conv_key = str(gen_row["conv_key"] or conv_key or "").strip() or conv_key
                    slot_key = str(gen_row["slot_key"] or slot_key or "").strip() or slot_key
                    active_gen = int(gen_row["generation"])
                    nxt = str(gen_row["superseded_by"] or "").strip()
                    if nxt:
                        superseded = True
                        if nxt not in visited:
                            cur = nxt
                            continue
                        break

                s_row = conn.execute(
                    "SELECT extra_json FROM sessions WHERE session_id = ?",
                    (cur,),
                ).fetchone()
                if s_row is not None and s_row["extra_json"]:
                    extra: Any = None
                    with contextlib.suppress(json.JSONDecodeError, ValueError, TypeError):
                        extra = json.loads(s_row["extra_json"])
                    if isinstance(extra, dict):
                        if not conv_key and extra.get("conv_key"):
                            conv_key = str(extra["conv_key"]).strip() or None
                        nxt_extra = str(extra.get("superseded_by") or "").strip()
                        if nxt_extra:
                            superseded = True
                            if nxt_extra not in visited:
                                cur = nxt_extra
                                continue
                            break

                # Final fallback: if caller_conv_key is known and points to a newer claimed generation, follow it.
                if conv_key:
                    crow = conn.execute(
                        "SELECT active_session_id, active_generation, slot_key FROM channel_conversations WHERE conv_key = ?",
                        (conv_key,),
                    ).fetchone()
                    if crow is not None:
                        c_gen = int(crow["active_generation"] or 1)
                        c_sid = str(crow["active_session_id"] or "").strip()
                        c_slot = str(crow["slot_key"] or "").strip()
                        if active_gen is not None and c_gen > active_gen:
                            superseded = True
                            active_gen = c_gen
                            slot_key = c_slot or slot_key
                            if c_sid and c_sid not in visited:
                                cur = c_sid
                                continue
                            if not c_sid:
                                pending_claim = True
                                break
                break

        effective_sid = orig_sid if pending_claim else (cur if not cur.startswith("slot:") else orig_sid)
        redirected_from = (
            orig_sid
            if (not pending_claim and effective_sid and effective_sid != orig_sid)
            else None
        )
        return {
            "target_session_id": effective_sid,
            "redirected_from": redirected_from,
            "pending_claim": pending_claim,
            "conv_key": conv_key,
            "slot_key": slot_key,
            "active_generation": active_gen,
            "superseded": superseded,
        }

    def sync_session_watermark(
        self,
        session_id: str,
        *,
        agent_kernel: str | None = None,
        path: Path | None = None,
        snapshot: Any | None = None,
        conv_key: str | None = None,
        slot_key: str | None = None,
    ) -> Any | None:
        """Probe (via ``ContextWatermarkFacet``) and persist real watermark counters into ``session_state``."""
        clean_sid = str(session_id or "").strip()
        if not clean_sid:
            return None
        rec = self._store.get(clean_sid)
        eff_kernel = str(
            agent_kernel
            or (rec.agent_kernel if rec is not None else "")
            or ""
        ).strip().lower()
        if snapshot is None:
            if not eff_kernel:
                return None
            probe_fn = None
            with contextlib.suppress(Exception):
                from frago.agent_driver.driver import load_driver

                driver = load_driver(eff_kernel)
                facet = getattr(driver, "watermark", None)
                candidate = getattr(facet, "probe_watermark", None)
                if callable(candidate):
                    probe_fn = candidate
            if probe_fn is not None:
                snapshot = probe_fn(clean_sid, path=path)
            else:
                from frago.session.adapters.kernel_adapters import (
                    probe_context_watermark,
                )

                adapter_family = "claude-code" if eff_kernel == "claude" else eff_kernel
                snapshot = probe_context_watermark(adapter_family, clean_sid, path=path)

        if snapshot is None:
            return None
        now_ts = int(time.time())
        a_steps = max(0, int(getattr(snapshot, "assistant_steps", 0) or 0))
        t_calls = max(0, int(getattr(snapshot, "tool_calls", 0) or 0))
        u_turns = max(0, int(getattr(snapshot, "user_turns", 0) or 0))
        c_tokens = max(0, int(getattr(snapshot, "context_tokens", 0) or 0))
        raw_win = getattr(snapshot, "context_window", None)
        c_window = (
            int(raw_win)
            if isinstance(raw_win, int) and not isinstance(raw_win, bool) and raw_win > 0
            else None
        )
        new_step_count = (a_steps + t_calls + u_turns) if (a_steps or t_calls or u_turns) else None
        if rec is not None:
            if new_step_count is not None:
                new_step_count = max(int(rec.step_count or 0), new_step_count)
            self._store.update_session_watermark(
                clean_sid,
                assistant_steps=a_steps,
                tool_calls=t_calls,
                context_tokens=c_tokens,
                context_window=c_window,
                watermark_updated_at=now_ts,
                step_count=new_step_count,
            )

        eff_conv = str(
            conv_key
            or ((rec.extra.get("conv_key") if rec is not None else "") or "")
        ).strip()
        if eff_conv:
            with self._store._borrow_conn() as conn, self._store._write_tx(conn):
                if slot_key:
                    conn.execute(
                        """
                        UPDATE channel_conversation_generations
                        SET session_id = COALESCE(NULLIF(session_id, ''), ?),
                            assistant_steps = ?, tool_calls = ?,
                            context_tokens = ?, context_window = ?
                        WHERE conv_key = ? AND slot_key = ?
                        """,
                        (clean_sid, a_steps, t_calls, c_tokens, c_window, eff_conv, str(slot_key).strip()),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE channel_conversation_generations
                        SET assistant_steps = ?, tool_calls = ?,
                            context_tokens = ?, context_window = ?
                        WHERE conv_key = ? AND session_id = ?
                        """,
                        (a_steps, t_calls, c_tokens, c_window, eff_conv, clean_sid),
                    )
        return snapshot


_DEFAULT_SESSION_SERVICE = SessionOntologyService()


def get_default_session_service() -> SessionOntologyService:
    return _DEFAULT_SESSION_SERVICE


SHORT_SETTLED_GRACE_SECONDS = 60.0
DISCONNECT_CRASH_GRACE_SECONDS = 300.0
IN_PROGRESS_TRANSCRIPT_KINDS: frozenset[str] = frozenset(
    {"tool.call", "tool.result", "subagent.dispatch", "user.say", "agent.think"}
)
BACKGROUND_SESSION_ORIGINS: frozenset[str] = frozenset({"worker", "schedule", "dispatch"})


def is_background_session(
    onto_rec: Any = None,
    *,
    origin: str | None = None,
    is_worker: bool = False,
    extra_env: Mapping[str, Any] | None = None,
) -> bool:
    """Return True iff the session is a background/autonomous origin (worker/schedule/dispatch).

    Uses strict ``is True`` checks on ``is_worker`` so ``MagicMock`` objects in unit tests
    never falsely evaluate as background sessions.
    """
    if is_worker is True:
        return True
    if onto_rec is not None:
        if getattr(onto_rec, "is_worker", False) is True:
            return True
        rec_origin = getattr(onto_rec, "origin", None)
        if isinstance(rec_origin, str) and rec_origin.strip().lower() in BACKGROUND_SESSION_ORIGINS:
            return True
        rec_rel = getattr(onto_rec, "relation_kind", None)
        if isinstance(rec_rel, str) and rec_rel.strip().lower() == "dispatch":
            return True
    if isinstance(origin, str) and origin.strip().lower() in BACKGROUND_SESSION_ORIGINS:
        return True
    if extra_env:
        if str(extra_env.get("FRAGO_AGENT_ROLE") or "").strip().lower() == "worker":
            return True
        env_origin = str(extra_env.get("FRAGO_SESSION_ORIGIN") or "").strip().lower()
        if env_origin in BACKGROUND_SESSION_ORIGINS:
            return True
        if str(extra_env.get("FRAGO_SCHEDULE_ID") or "").strip():
            return True
        if str(extra_env.get("FRAGO_UNATTENDED") or "").strip() == "1":
            return True
    return False


def session_has_unanswered_interactive_card(
    session_id: str,
    *,
    records: Sequence[Any] | None = None,
) -> bool:
    """Pure/domain-layer check whether *session_id* currently holds an unanswered human decision card."""
    clean_sid = str(session_id or "").strip()
    if not clean_sid and records is None:
        return False
    with contextlib.suppress(Exception):
        from frago.decision_inbox.card_parser import records_have_unanswered_interactive_card

        if records is None:
            from frago.session import record_reader

            try:
                records = record_reader.read_records(clean_sid, tail=True, limit=200)
            except TypeError:
                records = record_reader.read_records(clean_sid)
        return records_have_unanswered_interactive_card(records)
    return False


def session_has_in_flight_dispatch(session_id: str) -> bool:
    """Return True if *session_id* is the target or caller of an active async dispatch job."""
    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        return False
    with contextlib.suppress(Exception):
        from frago.session.async_dispatch import list_dispatch_jobs

        for job in list_dispatch_jobs(active_only=True):
            tid = str(getattr(job, "target_session_id", "") or "").strip()
            cid = str(getattr(job, "caller_session_id", "") or "").strip()
            if clean_sid in (tid, cid):
                return True
    return False


def can_write_ontology_store(svc: SessionOntologyService | None = None) -> bool:
    """Return True when writing to ``svc.store`` is safe (respecting pytest home protection)."""
    from frago.session.store import DEFAULT_SESSION_STORE_PATH

    target = svc if svc is not None else get_default_session_service()
    store_path = getattr(getattr(target, "store", None), "store_path", None)
    return (
        store_path != DEFAULT_SESSION_STORE_PATH
        or not os.environ.get("PYTEST_CURRENT_TEST")
    )


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import psutil

        if not psutil.pid_exists(pid):
            return False
        with contextlib.suppress(psutil.Error, OSError):
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return False
        return True
    except ImportError:
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False


def _parse_iso_epoch(value: Any) -> float | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


@dataclass
class LiveRuntimeProbes:
    """Cross-process physical runtime liveness snapshot (drive PIDs, core markers, async_dispatch)."""

    live_drive_pids: set[str] = field(default_factory=set)
    live_drive_tmux: dict[str, str] = field(default_factory=dict)
    live_core_markers: set[str] = field(default_factory=set)
    live_dispatch_targets: set[str] = field(default_factory=set)
    live_dispatch_callers: set[str] = field(default_factory=set)
    latest_dispatch_by_target: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EvaluatedSessionState:
    """Converged read-side session status + ontology lifecycle + optional heal directive."""

    ui_status: str
    lifecycle_state: str
    physically_alive: bool
    actively_running: bool
    heal_target: str | None = None
    heal_summary: str | None = None
    heal_waiting_reason: str | None = None
    tool_aborted: bool = False


_AGENT_PROCESS_NAMES: frozenset[str] = frozenset(
    {"frago", "frago-core", "coreagent", "claude", "codex", "opencode", "agy", "tmux"}
)


def _probe_pid_process_info(pid: int) -> tuple[str | None, float | None]:
    """Return ``(cmdline, create_time_epoch)`` for a live PID, or ``(None, None)``."""
    if pid <= 0:
        return None, None
    cmdline: str | None = None
    create_time: float | None = None
    with contextlib.suppress(Exception):
        import psutil

        if not psutil.pid_exists(pid):
            return None, None
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None, None
        create_time = float(proc.create_time())
        parts = proc.cmdline()
        joined = " ".join(parts).strip() if parts else ""
        if joined:
            cmdline = joined

    if cmdline is None:
        with contextlib.suppress(Exception):
            res = subprocess.run(
                ["ps", "-o", "command=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                cmdline = res.stdout.strip()

    if cmdline is not None and create_time is None:
        with contextlib.suppress(Exception):
            res = subprocess.run(
                ["ps", "-o", "lstart=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                dt = datetime.strptime(" ".join(res.stdout.split()), "%a %b %d %H:%M:%S %Y")
                create_time = dt.timestamp()

    return cmdline, create_time


def _is_agent_process_cmdline(cmdline: str) -> bool:
    """Return True iff *cmdline* belongs to a frago / agent / tmux runtime process."""
    raw = str(cmdline or "").strip()
    if not raw:
        return False
    head = raw.split(" -", 1)[0].strip()
    head_exe = Path(head).name.lower() if head else ""
    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()
    if not tokens:
        return False
    tok0_exe = Path(tokens[0]).name.lower()

    if head_exe in _AGENT_PROCESS_NAMES or tok0_exe in _AGENT_PROCESS_NAMES:
        return True

    is_python = head_exe.startswith("python") or tok0_exe.startswith("python")
    is_wrapper = is_python or tok0_exe in {"uv", "node", "env", "bash", "sh", "zsh"}
    if is_wrapper:
        for tok in tokens[1:]:
            tok_name = Path(tok).name.lower()
            if tok_name in _AGENT_PROCESS_NAMES:
                return True
            if is_python and (
                tok.lower() == "frago"
                or tok.lower().startswith("frago.")
                or "/frago/" in tok.lower()
                or "\\frago\\" in tok.lower()
            ):
                return True
        if is_python and "-m frago" in raw.lower():
            return True

    return False


def _is_valid_drive_pid_owner(
    pid: int,
    data: Mapping[str, Any],
    *,
    file_mtime: float | None = None,
) -> bool:
    """Verify *pid* is alive, belongs to an agent/frago process, and is not OS-reused."""
    if not isinstance(pid, int) or pid <= 0 or not _pid_is_alive(pid):
        return False
    cmdline, live_ctime = _probe_pid_process_info(pid)
    if not cmdline or not _is_agent_process_cmdline(cmdline):
        return False

    recorded_ctime = data.get("proc_create_time")
    if isinstance(recorded_ctime, int | float) and float(recorded_ctime) > 0:
        if live_ctime is not None and abs(float(live_ctime) - float(recorded_ctime)) > 5.0:
            return False
    else:
        reg_at = data.get("registered_at")
        ref_ts = (
            float(reg_at)
            if isinstance(reg_at, int | float) and float(reg_at) > 0
            else file_mtime
        )
        if (
            ref_ts is not None
            and ref_ts > 0
            and live_ctime is not None
            and float(live_ctime) > float(ref_ts) + 60.0
        ):
            return False

    return True


def collect_live_runtime_probes(
    *,
    live_tmux_ids: set[str] | None = None,
    core_alive: Mapping[str, bool] | None = None,
    now_s: float | None = None,
    dispatch_jobs: Sequence[Any] | None = None,
) -> LiveRuntimeProbes:
    """Collect cross-process runtime probes across drive registry, coreagent markers, and async_dispatch."""
    probes = LiveRuntimeProbes()
    cur_now = float(now_s if now_s is not None else time.time())

    # 1. Transient drive entries (~/.frago/drive/*.json)
    with contextlib.suppress(Exception):
        from frago.employee.store import frago_home

        drive_dir = frago_home() / "drive"
        if drive_dir.is_dir():
            for path in drive_dir.glob("*.json"):
                with contextlib.suppress(Exception):
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(data, dict):
                        continue
                    sid = str(data.get("session_id") or data.get("name") or path.stem).strip()
                    if not sid:
                        continue
                    file_mtime: float | None = None
                    with contextlib.suppress(OSError):
                        file_mtime = path.stat().st_mtime
                    pid = data.get("pid")
                    if isinstance(pid, int) and _is_valid_drive_pid_owner(
                        pid, data, file_mtime=file_mtime
                    ):
                        probes.live_drive_pids.add(sid)
                        if path.stem and path.stem != sid:
                            probes.live_drive_pids.add(path.stem)
                    tmux_name = str(data.get("tmux_name") or "").strip()
                    if tmux_name:
                        tmux_sid = (
                            tmux_name[len("frago-agent-") :]
                            if tmux_name.startswith("frago-agent-")
                            else sid
                        )
                        if (
                            live_tmux_ids is None
                            or tmux_sid in live_tmux_ids
                            or sid in live_tmux_ids
                        ):
                            probes.live_drive_tmux[sid] = tmux_name

    # 2. CoreAgent active pane markers (~/.frago/coreagent/panes/*.active_run)
    with contextlib.suppress(Exception):
        from frago.agent_driver.coreagent_pane_host import panes_dir

        pdir = panes_dir()
        if pdir.is_dir():
            for marker in pdir.glob("*.active_run"):
                with contextlib.suppress(Exception):
                    run_str = marker.read_text(encoding="utf-8", errors="replace").strip()
                    if not run_str:
                        continue
                    run_dir = Path(run_str)
                    if (
                        not run_dir.is_dir()
                        or (run_dir / "exit.code").is_file()
                        or (run_dir / "superseded").is_file()
                    ):
                        continue
                    pid_file = run_dir / "core.pid"
                    if not pid_file.is_file():
                        continue
                    pid = int(pid_file.read_text(encoding="utf-8").strip())
                    if not _pid_is_alive(pid):
                        continue
                    probes.live_core_markers.add(marker.stem)
                    launch_file = run_dir / "launch.json"
                    if launch_file.is_file():
                        launch = json.loads(launch_file.read_text(encoding="utf-8"))
                        if isinstance(launch, dict):
                            lsid = str(launch.get("session_id") or "").strip()
                            if lsid:
                                probes.live_core_markers.add(lsid)

    # 3. Async dispatch ledger (~/.frago/sessions/async_dispatches/*.json)
    with contextlib.suppress(Exception):
        from frago.session.async_dispatch import list_dispatch_jobs

        best_key: dict[str, tuple[int, float, float]] = {}
        jobs_iter = (
            dispatch_jobs if dispatch_jobs is not None else list_dispatch_jobs(active_only=False)
        )
        for job in jobs_iter:
            tid = str(getattr(job, "target_session_id", "") or "").strip()
            if not tid:
                continue
            rank = (
                int(getattr(job, "turn_seq", 0) or 0),
                _parse_iso_epoch(getattr(job, "updated_at", None)) or 0.0,
                _parse_iso_epoch(getattr(job, "created_at", None)) or 0.0,
            )
            prev = best_key.get(tid)
            if prev is None or rank >= prev:
                best_key[tid] = rank
                probes.latest_dispatch_by_target[tid] = job

            st = str(getattr(job, "status", "") or "").strip().lower()
            if st in ("pending", "running", "delivering"):
                wpid = getattr(job, "watcher_pid", None)
                created_s = _parse_iso_epoch(getattr(job, "created_at", None))
                watcher_alive = isinstance(wpid, int) and wpid > 0 and _pid_is_alive(wpid)
                within_grace = (
                    created_s is not None
                    and (cur_now - created_s) <= SHORT_SETTLED_GRACE_SECONDS
                )
                target_alive = (
                    (live_tmux_ids is not None and tid in live_tmux_ids)
                    or (core_alive is not None and tid in core_alive)
                    or (tid in probes.live_drive_pids)
                    or (tid in probes.live_core_markers)
                )
                if st in ("pending", "running") and (watcher_alive or within_grace or target_alive):
                    probes.live_dispatch_targets.add(tid)
                cid = str(getattr(job, "caller_session_id", "") or "").strip()
                if cid and (
                    st == "delivering" or watcher_alive or within_grace or target_alive
                ):
                    probes.live_dispatch_callers.add(cid)

    # 4. 认领型内核（agy / codex / opencode）的「启动把手 → 真实会话编号」映射回溯：
    # 若 tmux 窗口仍保留临时把手名（如 rename_tmux 失败或尚未重命名），把对应真实会话编号也
    # 标为物理存活，防止终端里正在运行的会话在静默满 5 分钟后被误判为离线中断。
    if live_tmux_ids:
        with contextlib.suppress(Exception):
            from frago.session.session_origin import _load_handle_bindings

            for handle, bound_sid in _load_handle_bindings().items():
                if handle in live_tmux_ids and bound_sid and bound_sid not in probes.live_drive_tmux:
                    probes.live_drive_tmux[bound_sid] = f"frago-agent-{handle}"

    return probes


def _normalize_transcript_kind(last_kind: str | None) -> str | None:
    if not last_kind:
        return None
    mapping = {
        "assistant_text": "agent.say",
        "turn_end": "agent.say",
        "assistant_tool": "tool.call",
        "assistant_think": "agent.think",
        "user": "user.say",
    }
    clean = str(last_kind).strip()
    return mapping.get(clean, clean)


def evaluate_session_liveness_and_state(
    *,
    session_id: str,
    onto_rec: SessionOntologyRecord | None,
    card_status: str,
    last_kind: str | None,
    last_active_s: float,
    last_reply_s: float | None = None,
    digest_stuck: str | None = None,
    in_tmux: bool = False,
    liveness_flag: bool | None = None,
    core_alive: Mapping[str, bool] | None = None,
    probes: LiveRuntimeProbes | None = None,
    now_s: float | None = None,
    collapse_unmanaged_dead: bool = True,
    has_unanswered_card: bool | None = None,
    has_in_flight_dispatch: bool | None = None,
) -> EvaluatedSessionState:
    """Shared 6-precondition read-side evaluator (60s settled / 300s mid-turn crash / 21600s zombie).

    Enforces:
    1. Source state for 60s/300s self-heal is ONLY ``running`` or ``queued`` (NEVER ``awaiting_input``).
    2. Full physical offline check (tmux, coreagent resident pool, drive PID, core marker, live dispatch).
    3. 60s race-window floor from ``max(last_active_s, onto_updated_s)``.
    4. Settled evidence (``agent.say``/``done``/``idle``/``error`` or settled dispatch job) vs
       mid-turn crash (``IN_PROGRESS_TRANSCRIPT_KINDS`` waits 300s then heals to ``error``).
    5. Error fidelity (error signals MUST become ``error``, ``needs_input`` -> ``awaiting_input``).
    6. 21600s (6h) ultimate fallback for zombie ``running``/``queued`` (collapsing mid-turn tool aborts
       to ``error``; ``awaiting_input`` NEVER washes out to ``completed``).
    """
    now = float(now_s if now_s is not None else time.time())
    norm_kind = _normalize_transcript_kind(last_kind)
    norm_card_status = str(card_status or "idle").strip().lower()

    is_core_busy = core_alive is not None and core_alive.get(session_id) is True
    is_core_resident = core_alive is not None and session_id in core_alive
    has_drive_pid = probes is not None and session_id in probes.live_drive_pids
    has_drive_tmux = probes is not None and session_id in probes.live_drive_tmux
    has_core_marker = probes is not None and session_id in probes.live_core_markers
    has_live_dispatch = probes is not None and session_id in probes.live_dispatch_targets

    physically_alive = bool(
        in_tmux
        or liveness_flag is True
        or is_core_resident
        or has_drive_pid
        or has_drive_tmux
        or has_core_marker
        or has_live_dispatch
    )
    actively_running = bool(
        in_tmux
        or liveness_flag is True
        or is_core_busy
        or has_drive_pid
        or has_drive_tmux
        or has_core_marker
        or has_live_dispatch
    )

    onto_state = (
        str(getattr(onto_rec, "lifecycle_state", "") or "").strip().lower()
        if onto_rec is not None
        else None
    )
    onto_updated_s = (
        float(getattr(onto_rec, "updated_at", 0) or 0) if onto_rec is not None else 0.0
    )
    onto_turn_seq = (
        int(getattr(onto_rec, "turn_seq", 0) or 0) if onto_rec is not None else 0
    )

    has_fresh_onto_turn = (
        onto_rec is not None
        and onto_state == "running"
        and onto_turn_seq > 0
        and onto_updated_s > last_active_s + 1.0
    )
    fresh_onto_turn = has_fresh_onto_turn and (
        actively_running
        or (
            liveness_flag is None
            and probes is None
            and (now - onto_updated_s) < float(ZOMBIE_IDLE_TIMEOUT_SECONDS)
        )
        or (
            liveness_flag is None
            and (now - onto_updated_s) < SHORT_SETTLED_GRACE_SECONDS
        )
    )
    can_reopen_terminal_onto = is_core_busy or has_live_dispatch
    is_transcript_running = (
        actively_running
        and norm_kind != "error"
        and (
            (onto_state not in {"completed", "cancelled", "error"} or can_reopen_terminal_onto)
            and (
                norm_kind in IN_PROGRESS_TRANSCRIPT_KINDS
                or (
                    onto_state not in {"completed", "cancelled", "error", "awaiting_input"}
                    and norm_kind != "agent.say"
                    and norm_card_status == "running"
                )
            )
        )
    )
    resumed_newer_transcript = (
        onto_rec is not None
        and onto_state == "error"
        and norm_card_status == "running"
        and norm_kind in IN_PROGRESS_TRANSCRIPT_KINDS
        and liveness_flag is not False
        and last_active_s > onto_updated_s + 2.0
        and (now - last_active_s) < DISCONNECT_CRASH_GRACE_SECONDS
    )

    if is_core_busy or fresh_onto_turn or is_transcript_running or resumed_newer_transcript:
        return EvaluatedSessionState(
            ui_status="running",
            lifecycle_state="running",
            physically_alive=physically_alive,
            actively_running=actively_running or resumed_newer_transcript,
            heal_target="running" if onto_state == "error" else None,
            heal_summary="" if onto_state == "error" else None,
        )

    onto_summary = (
        str(getattr(onto_rec, "summary", "") or "").strip()
        if onto_rec is not None
        else ""
    )
    if (
        onto_rec is not None
        and onto_state == "error"
        and norm_card_status != "error"
        and norm_kind == "agent.say"
        and (
            (last_reply_s is not None and last_reply_s > onto_updated_s + 5.0)
            or onto_summary == "process_terminated_mid_turn"
        )
    ):
        return EvaluatedSessionState(
            ui_status="done" if norm_card_status == "running" else norm_card_status,
            lifecycle_state="completed",
            physically_alive=physically_alive,
            actively_running=actively_running,
            heal_target="completed",
            heal_summary="",
        )

    # 人工取消（cancelled）为受保护终态：除非前面已由真实活跃轮次重开（is_core_busy / has_live_dispatch），
    # 否则任何旧卡片/转录的 error、tool_abort 或 idle 信号都绝不可将其改判为 error，
    # 更严禁生成 heal_target 覆写持久化本体存储。
    if onto_state == "cancelled":
        ui = (
            "done"
            if norm_kind == "agent.say"
            else (
                norm_card_status
                if norm_card_status in {"done", "idle"}
                else "idle"
            )
        )
        return EvaluatedSessionState(
            ui_status=ui,
            lifecycle_state="cancelled",
            physically_alive=physically_alive,
            actively_running=False,
            heal_target=None,
            tool_aborted=False,
        )

    if (
        norm_kind == "error"
        or (norm_card_status == "error" and onto_state != "awaiting_input")
    ):
        should_heal_error = (
            onto_rec is not None
            and onto_state not in {"error", "cancelled"}
            and not (liveness_flag is None and has_fresh_onto_turn)
        )
        is_mid_turn_abort = norm_kind in IN_PROGRESS_TRANSCRIPT_KINDS or (
            onto_rec is not None
            and str(getattr(onto_rec, "summary", "") or "").strip() == "process_terminated_mid_turn"
        )
        return EvaluatedSessionState(
            ui_status="error",
            lifecycle_state="error",
            physically_alive=physically_alive,
            actively_running=actively_running,
            heal_target="error" if should_heal_error else None,
            heal_summary=(
                ("process_terminated_mid_turn" if is_mid_turn_abort else (digest_stuck or "session_error"))
                if should_heal_error
                else None
            ),
            tool_aborted=is_mid_turn_abort,
        )

    if onto_state == "error":
        onto_summary = str(getattr(onto_rec, "summary", "") or "").strip()
        is_mid_turn_abort = (
            norm_kind in IN_PROGRESS_TRANSCRIPT_KINDS
            or onto_summary == "process_terminated_mid_turn"
        )
        return EvaluatedSessionState(
            ui_status="error",
            lifecycle_state="error",
            physically_alive=physically_alive,
            actively_running=actively_running,
            tool_aborted=is_mid_turn_abort,
        )

    ref_ts = (
        max(last_active_s, onto_updated_s)
        if onto_rec is not None and onto_updated_s > 0
        else last_active_s
    )
    age_s = max(0.0, now - ref_ts)
    activity_age_s = max(0.0, now - last_active_s)

    latest_job = probes.latest_dispatch_by_target.get(session_id) if probes is not None else None
    job_turn = int(getattr(latest_job, "turn_seq", 0) or 0) if latest_job is not None else 0
    job_matches = latest_job is not None and (onto_rec is None or job_turn >= onto_turn_seq)
    job_status = str(getattr(latest_job, "status", "") or "").strip().lower() if job_matches else ""
    job_settled = job_status in {"completed", "failed", "superseded", "cancelled"}
    job_exit_code = int(getattr(latest_job, "exit_code", 0) or 0) if job_matches else 0
    job_error = str(getattr(latest_job, "error", "") or "").strip() if job_matches else ""

    if onto_state in {"completed", "cancelled"}:
        # 存量自愈（仅针对 completed，绝不覆盖人工 cancelled）：
        # 1. 存量工具/中间态中途退场被旧 90s/6h 逻辑误写成 completed：末帧停在未闭合中间态、
        #    进程已离线、其后无更新的 agent.say 结案回复且无已成功派发单，纠偏为 error。
        if (
            onto_state == "completed"
            and not physically_alive
            and norm_kind in IN_PROGRESS_TRANSCRIPT_KINDS
            and not (job_settled and job_status == "completed")
            and (last_reply_s is None or last_active_s > last_reply_s + 1.0)
            and (liveness_flag is False or activity_age_s >= DISCONNECT_CRASH_GRACE_SECONDS)
        ):
            return EvaluatedSessionState(
                ui_status="error",
                lifecycle_state="error",
                physically_alive=False,
                actively_running=False,
                heal_target="error",
                heal_summary="process_terminated_mid_turn",
                tool_aborted=True,
            )
        # 2. 存量 awaiting_input 被旧 6h 逻辑误洗白成 completed：底层仍为 awaiting_input
        #    且其后无更新的完成回复时安全恢复为 awaiting_input（绝不误伤后续已结案会话）。
        if (
            onto_state == "completed"
            and not physically_alive
            and norm_card_status == "awaiting_input"
            and (last_reply_s is None or last_reply_s <= onto_updated_s + 5.0)
        ):
            return EvaluatedSessionState(
                ui_status="idle",
                lifecycle_state="awaiting_input",
                physically_alive=False,
                actively_running=False,
                heal_target="awaiting_input",
            )
        ui = (
            ("done" if norm_kind == "agent.say" else "idle")
            if norm_card_status == "running"
            else norm_card_status
        )
        return EvaluatedSessionState(
            ui_status=ui,
            lifecycle_state=onto_state,
            physically_alive=physically_alive,
            actively_running=False,
        )

    transcript_settled = (norm_kind not in IN_PROGRESS_TRANSCRIPT_KINDS) and (
        norm_kind in ("agent.say", "error")
        or norm_card_status in ("done", "idle", "completed", "error")
    )
    onto_is_worker = bool(
        onto_rec is not None
        and (
            bool(getattr(onto_rec, "is_worker", False))
            or str(getattr(onto_rec, "origin", "") or "").strip().lower() == "worker"
        )
    )
    missing_transcript_crashed = (
        norm_kind is None
        and not transcript_settled
        and not job_settled
        and (liveness_flag is False or (onto_is_worker and probes is not None))
    )
    in_progress_crashed = (
        (norm_kind in IN_PROGRESS_TRANSCRIPT_KINDS) or missing_transcript_crashed
    ) and not job_settled

    # Case A: onto in running/queued (or unmanaged running)
    if onto_state in {"running", "queued"} or (onto_rec is None and norm_card_status == "running"):
        if not physically_alive:
            if age_s >= SHORT_SETTLED_GRACE_SECONDS and (transcript_settled or job_settled):
                if job_status == "failed" or (job_settled and job_exit_code != 0):
                    if "needs_input" in job_error.lower() or job_exit_code == 2:
                        return EvaluatedSessionState(
                            ui_status="done" if norm_kind == "agent.say" else "idle",
                            lifecycle_state="awaiting_input",
                            physically_alive=False,
                            actively_running=False,
                            heal_target="awaiting_input" if onto_rec is not None else None,
                            heal_waiting_reason="needs_input" if onto_rec is not None else None,
                        )
                    return EvaluatedSessionState(
                        ui_status="error",
                        lifecycle_state="error",
                        physically_alive=False,
                        actively_running=False,
                        heal_target="error" if onto_rec is not None else None,
                        heal_summary=(job_error or "dispatch_failed")[:500]
                        if onto_rec is not None
                        else None,
                        tool_aborted=norm_kind in IN_PROGRESS_TRANSCRIPT_KINDS,
                    )
                return EvaluatedSessionState(
                    ui_status="done" if norm_kind == "agent.say" else "idle",
                    lifecycle_state="completed",
                    physically_alive=False,
                    actively_running=False,
                    heal_target="completed" if onto_rec is not None else None,
                    heal_summary="" if onto_rec is not None else None,
                )

            if in_progress_crashed and age_s >= DISCONNECT_CRASH_GRACE_SECONDS:
                return EvaluatedSessionState(
                    ui_status="error",
                    lifecycle_state="error",
                    physically_alive=False,
                    actively_running=False,
                    heal_target="error" if onto_rec is not None else None,
                    heal_summary="process_terminated_mid_turn" if onto_rec is not None else None,
                    tool_aborted=True,
                )

            if activity_age_s >= float(ZOMBIE_IDLE_TIMEOUT_SECONDS):
                if in_progress_crashed or norm_kind in IN_PROGRESS_TRANSCRIPT_KINDS:
                    return EvaluatedSessionState(
                        ui_status="error",
                        lifecycle_state="error",
                        physically_alive=False,
                        actively_running=False,
                        heal_target="error" if onto_rec is not None else None,
                        heal_summary="process_terminated_mid_turn" if onto_rec is not None else None,
                        tool_aborted=True,
                    )
                return EvaluatedSessionState(
                    ui_status="done" if norm_kind == "agent.say" else "idle",
                    lifecycle_state="completed",
                    physically_alive=False,
                    actively_running=False,
                    heal_target="completed" if onto_rec is not None else None,
                )

            # Unmanaged dead running cards in workbench/usage (when collapse_unmanaged_dead is True)
            if onto_rec is None and collapse_unmanaged_dead and norm_card_status == "running":
                if norm_kind in IN_PROGRESS_TRANSCRIPT_KINDS:
                    # 刚启动的认领型内核（agy / codex / opencode）在把手过户完成前的空窗期内，
                    # 本体尚未登记且 tmux 窗口仍叫临时把手名；60 秒启动宽限期内绝不秒判异常中断。
                    if activity_age_s < SHORT_SETTLED_GRACE_SECONDS:
                        return EvaluatedSessionState(
                            ui_status="running",
                            lifecycle_state="running",
                            physically_alive=False,
                            actively_running=False,
                            tool_aborted=False,
                        )
                    return EvaluatedSessionState(
                        ui_status="error",
                        lifecycle_state="error",
                        physically_alive=False,
                        actively_running=False,
                        tool_aborted=True,
                    )
                return EvaluatedSessionState(
                    ui_status="done" if norm_kind == "agent.say" else "idle",
                    lifecycle_state="completed",
                    physically_alive=False,
                    actively_running=False,
                )

        if onto_state == "running":
            return EvaluatedSessionState(
                ui_status="running",
                lifecycle_state="running",
                physically_alive=physically_alive,
                actively_running=actively_running,
            )
        if onto_state == "queued":
            return EvaluatedSessionState(
                ui_status=norm_card_status,
                lifecycle_state="queued",
                physically_alive=physically_alive,
                actively_running=actively_running,
            )
        return EvaluatedSessionState(
            ui_status=norm_card_status,
            lifecycle_state="running" if norm_card_status == "running" else "completed",
            physically_alive=physically_alive,
            actively_running=actively_running,
        )

    # Case B: onto in awaiting_input
    # - 显式暂停原因（needs_input / awaiting approval 等非 end_turn）、未作答交互卡、在途派发均严禁收敛；
    # - 历史无 waiting_reason 的普通人类会话严禁靠时间/6h 僵尸洗白（保持 awaiting_input）；
    # - 后台来源（worker/schedule/dispatch）在 end_turn 或转录已收口且无未答卡/在途派发时直落 completed；
    # - 人类会话物理进程已退出 + waiting_reason == "end_turn" + 转录已收口且无未答卡/在途派发时收敛为 completed；
    # - 人类会话物理进程仍存活 + waiting_reason == "end_turn" 保留 awaiting_input（选项 A）。
    if onto_state == "awaiting_input":
        ui = (
            ("done" if norm_kind == "agent.say" else "idle")
            if norm_card_status == "running"
            else norm_card_status
        )
        onto_waiting = str(getattr(onto_rec, "waiting_reason", "") or "").strip().lower()
        explicit_hold = onto_waiting == "needs_input" or (
            bool(onto_waiting) and onto_waiting != "end_turn"
        )
        in_flight_dispatch = (
            bool(has_in_flight_dispatch)
            if has_in_flight_dispatch is not None
            else (
                probes is not None
                and (
                    session_id in probes.live_dispatch_targets
                    or session_id in probes.live_dispatch_callers
                )
            )
        )
        is_bg = is_background_session(onto_rec)
        dead_process = (not physically_alive) and (
            liveness_flag is False or activity_age_s >= DISCONNECT_CRASH_GRACE_SECONDS
        )
        would_converge = False
        if not explicit_hold and not in_flight_dispatch:
            if is_bg:
                would_converge = onto_waiting == "end_turn" or transcript_settled
            elif dead_process and onto_waiting == "end_turn" and transcript_settled:
                would_converge = True
        resolved_unanswered_card = False
        if would_converge:
            resolved_unanswered_card = (
                bool(has_unanswered_card)
                if has_unanswered_card is not None
                else session_has_unanswered_interactive_card(session_id)
            )
        can_converge_to_completed = would_converge and not resolved_unanswered_card
        if can_converge_to_completed:
            return EvaluatedSessionState(
                ui_status=ui,
                lifecycle_state="completed",
                physically_alive=physically_alive,
                actively_running=False,
                heal_target="completed",
                heal_summary="",
            )
        return EvaluatedSessionState(
            ui_status=ui,
            lifecycle_state="awaiting_input",
            physically_alive=physically_alive,
            actively_running=actively_running,
        )

    # Case C: unmanaged non-running card
    if not physically_alive and norm_card_status == "running" and collapse_unmanaged_dead:
        if norm_kind in IN_PROGRESS_TRANSCRIPT_KINDS:
            if activity_age_s < SHORT_SETTLED_GRACE_SECONDS:
                return EvaluatedSessionState(
                    ui_status="running",
                    lifecycle_state="running",
                    physically_alive=False,
                    actively_running=False,
                    tool_aborted=False,
                )
            return EvaluatedSessionState(
                ui_status="error",
                lifecycle_state="error",
                physically_alive=False,
                actively_running=False,
                tool_aborted=True,
            )
        return EvaluatedSessionState(
            ui_status="done" if norm_kind == "agent.say" else "idle",
            lifecycle_state="completed",
            physically_alive=False,
            actively_running=False,
        )

    # Unmanaged dead mid-turn abort (e.g., card_status=idle with last_kind=tool.call) MUST NOT
    # fall back to lifecycle_state="completed", but fresh sessions within the 60s launch/claim
    # grace window must not be prematurely flagged as aborted.
    if (
        onto_rec is None
        and not physically_alive
        and norm_kind in IN_PROGRESS_TRANSCRIPT_KINDS
        and not (job_settled and job_status == "completed")
        and (
            (liveness_flag is False and activity_age_s >= SHORT_SETTLED_GRACE_SECONDS)
            or activity_age_s >= DISCONNECT_CRASH_GRACE_SECONDS
        )
    ):
        return EvaluatedSessionState(
            ui_status="error",
            lifecycle_state="error",
            physically_alive=False,
            actively_running=False,
            tool_aborted=True,
        )

    if norm_card_status == "awaiting_input":
        return EvaluatedSessionState(
            ui_status="idle",
            lifecycle_state="awaiting_input",
            physically_alive=physically_alive,
            actively_running=actively_running,
        )

    fallback_lifecycle = (
        onto_state
        or (
            norm_card_status
            if norm_card_status in {"running", "queued", "cancelled", "error"}
            else "completed"
        )
    )
    return EvaluatedSessionState(
        ui_status=norm_card_status,
        lifecycle_state=fallback_lifecycle,
        physically_alive=physically_alive,
        actively_running=actively_running,
    )
