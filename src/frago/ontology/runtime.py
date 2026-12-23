"""Zero-intrusion operational ontology runtime for the three core modeling mainlines.

Implements the complete business ontology execution model entirely inside
`src/frago/ontology/` without modifying any existing business modules:

1. **Mainline 1 (`AgentFivePartDecomposition` & `AgentTurnRuntime`)**:
   Splits an AI Agent into 5 orthogonal ontological entities (`AgentKernel`,
   `AgentHarness`, context-bound `Role`, `AgentSessionProcess`/`HarnessTurnProcess`,
   and `ApiProfile`), connects them in an `OntologyGraph`, and enforces the
   `drive_agent_turn` kinetic contract (preventing nested worker spawning,
   raw credential leakage in command lines, and auth-wall/empty-output false-OKs).

2. **Mainline 2 (`DesktopStageLifecycleRuntime`)**:
   Separates the persistent identity of a long-lived resource (`VirtualDesktopStage`,
   whose `content_id` is derived deterministically from `instance_id` independent of
   broker port) from its volatile runtime state (`DesktopInstanceRuntimeState`:
   `running` | `stopped` | `stale`), and enforces the `control_desktop_stage`
   kinetic contract (rejecting foreign screen clients and preserving resource
   identity on stop).

3. **Mainline 3 (`CliActionRegistry` & `RecipeAndBoundaryRuntime`)**:
   Models `frago` CLI commands as kinetic action contracts (`CliCommandActionContract`)
   that initiate processes or mutate target resources, and enforces
   `execute_recipe_mode`, `execute_state_mutating_operation`, and
   `reply_to_inbound_channel` contracts.

Layer: pure ontology runtime (imports only `frago.ontology.*` and Python stdlib).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from frago.ontology.contracts import (
    BUILTIN_DEFINED_CLASSES,
    ConditionCheck,
    OntologicalActionContract,
    ontological_action,
)
from frago.ontology.introspection import OntologyIntrospector
from frago.ontology.metamodel import (
    Actor,
    Capability,
    Contract,
    Event,
    InformationEntity,
    OntologyEntity,
    Process,
    QualityState,
    Resource,
    Role,
    RulePolicy,
    Specification,
)
from frago.ontology.registry import DEFAULT_DOMAIN_REGISTRY, DomainClassRegistry
from frago.ontology.relations import OntologyGraph

logger = logging.getLogger(__name__)

_AUTH_WALL_PATTERN = re.compile(
    r"invalid\s+api\s+key|api\s+key.{0,24}(?:invalid|expired|revoked)"
    r"|unauthorized|authentication\s+failed|not\s+logged\s+in|invalidsubscription"
    r"|credit\s+balance|insufficient\s+(?:balance|quota|credit)|quota\s+exceeded"
    r"|subscription.{0,24}(?:expired|invalid|not\s+valid)"
    r"|未授权|余额|欠费|订阅.{0,8}(?:过期|失效)",
    re.IGNORECASE,
)

_SECRET_LEAK_PATTERN = re.compile(
    r"sk-ant-[a-zA-Z0-9_-]{8,}|ANTHROPIC_API_KEY\s*=|OPENAI_API_KEY\s*=|PRIVATE_KEY",
    re.IGNORECASE,
)


class SessionLifecycleState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_INPUT = "awaiting_input"
    COMPLETED = "completed"
    ERROR = "error"
    CANCELLED = "cancelled"


class SessionOriginState(StrEnum):
    TERMINAL = "terminal"
    WEB = "web"
    WORKER = "worker"
    SCHEDULE = "schedule"
    CHANNEL = "channel"


class EmployeeWorkSourceState(StrEnum):
    HUMAN = "human"
    DISPATCH = "dispatch"
    CHANNEL = "channel"
    SCHEDULE = "schedule"
    CLONE = "clone"


class EmployeeActivityState(StrEnum):
    AWAITING_DECISION = "awaiting_decision"
    RUNNING = "running"
    RECENT_ACTIVE = "recent_active"
    IDLE = "idle"


class SessionLaunchStage(StrEnum):
    LAUNCHING = "launching"
    SUBMITTING = "submitting"
    CLAIMING = "claiming"
    READY = "ready"
    FAILED = "failed"


class DeliverySurfaceState(StrEnum):
    WEBUI_WORKBENCH = "webui_workbench"
    NATIVE_TERMINAL = "native_terminal"
    HEADLESS_WORKER = "headless_worker"
    DESKTOP_STAGE = "desktop_stage"
    EXTERNAL_CHANNEL = "external_channel"


class ReportingAudienceState(StrEnum):
    HUMAN_DIRECT = "human_direct"
    HUMAN_BRIEF = "human_brief"
    EXTERNAL_CLIENT = "external_client"
    INTERNAL_COLLAB = "internal_collab"


class GovernanceProfile(StrEnum):
    MINIMAL_GUARDRAIL = "norm:governance:minimal_guardrail"
    WORKBENCH_ORCHESTRATED = "norm:governance:workbench_orchestrated"


GOVERNANCE_PROFILE_MINIMAL_GUARDRAIL: str = GovernanceProfile.MINIMAL_GUARDRAIL.value
GOVERNANCE_PROFILE_WORKBENCH_ORCHESTRATED: str = GovernanceProfile.WORKBENCH_ORCHESTRATED.value

#: 代码层临时禁用的 AgentKernel 闭集（单一权威总闸）。
#: 未来需要恢复支持时，仅需将此集合置空 frozenset() 并同步 frago.json 的 disabled_values 即可全链路无损复原。
DISABLED_AGENT_KERNELS: frozenset[str] = frozenset({"claude"})

#: 全量历史声明过的内核闭集（保留供历史记录反序列化与溯源）。
SESSION_VALID_KERNELS: tuple[str, ...] = (
    "claude",
    "codex",
    "opencode",
    "agy",
    "coreagent",
)

#: 当前代码层启用、允许识别/探测/展示/启动/派活的活跃内核闭集。
ACTIVE_AGENT_KERNELS: tuple[str, ...] = tuple(
    k for k in SESSION_VALID_KERNELS if k not in DISABLED_AGENT_KERNELS
)


def normalize_kernel_id(raw: str | None) -> str:
    """将内核名或历史家族名归一化为规范 AgentKernel 标识（如 ``claude-code`` -> ``claude``）。"""
    s = str(raw or "").strip().lower()
    return "claude" if s in ("claude-code", "claude_code") else s


def is_kernel_disabled(kernel: str | None) -> bool:
    """检查内核是否处于代码层临时禁用总闸内（动态读取 ``DISABLED_AGENT_KERNELS`` 以便可测与回滚）。"""
    norm = normalize_kernel_id(kernel)
    return bool(norm) and norm in DISABLED_AGENT_KERNELS


def active_agent_kernels() -> tuple[str, ...]:
    """返回当前活跃可用的 AgentKernel 闭集（动态排除 ``DISABLED_AGENT_KERNELS``）。"""
    return tuple(k for k in SESSION_VALID_KERNELS if k not in DISABLED_AGENT_KERNELS)


#: 一家内核在本机的可用性五态。``unknown`` = 判不出，按放行处理；``disabled`` = 代码层临时禁用。
KERNEL_READY: str = "ready"
KERNEL_NOT_INSTALLED: str = "not_installed"
KERNEL_NO_CONNECTION: str = "no_connection"
KERNEL_DISABLED: str = "disabled"
KERNEL_UNKNOWN: str = "unknown"
KERNEL_UNAVAILABLE_STATES: tuple[str, ...] = (
    KERNEL_NOT_INSTALLED,
    KERNEL_NO_CONNECTION,
    KERNEL_DISABLED,
)

#: 代码层禁用原因代号增量。
REASON_DEFAULT_DISABLED: str = "agent.defaultDisabled"
REASON_KERNEL_DISABLED: str = "agent.temporarilyDisabled"

#: 本机机器级「默认内核」角色的两个子角色。与 ``frago.json`` 里
#: ``MachineKernelDefaultRole.subroles`` 同名，这里只是给代码一个说得出口的常量。
ROLE_MAIN: str = "main"
ROLE_WORKER: str = "worker"
ROLE_KERNEL_VALID_ROLES: tuple[str, ...] = (ROLE_MAIN, ROLE_WORKER)

#: worker 槽位里表示「不另存第二份偏好、直接跟随 main」的那个取值。
FOLLOW_MAIN_SENTINEL: str = "follow_main"

#: 员工岗位的绑定方式两档。缺字段的历史员工一律按 ``follow_main`` 解。
KERNEL_MODE_FOLLOW_MAIN: str = "follow_main"
KERNEL_MODE_PINNED: str = "pinned"
EMPLOYEE_KERNEL_MODES: tuple[str, ...] = (KERNEL_MODE_FOLLOW_MAIN, KERNEL_MODE_PINNED)

#: 员工岗位的刚性职能类型受控闭集（`EmployeePostResource.role_type`）。
#: 缺字段的历史员工严禁静默赋默认值，严格保持 ``None`` 以触发迁移 Hook。
ROLE_TYPE_MANAGEMENT: str = "management"
ROLE_TYPE_EXECUTION: str = "execution"
EMPLOYEE_ROLE_TYPES: tuple[str, ...] = (ROLE_TYPE_MANAGEMENT, ROLE_TYPE_EXECUTION)

#: 单轮交互/异步回传受众状态闭集与汇报簇策略真源（来自 `frago.json`）。
REPORTING_AUDIENCE_STATES: tuple[str, ...] = tuple(
    DEFAULT_DOMAIN_REGISTRY.get_spec("ReportingAudienceState").get("allowed_values")
    or tuple(s.value for s in ReportingAudienceState)
)
_REPORTING_POLICY_SPEC: Mapping[str, Any] = DEFAULT_DOMAIN_REGISTRY.get_spec(
    "ReportingArchetypePolicy"
)
REPORTING_PROFILE_AUDIENCES: tuple[str, ...] = tuple(
    str(x)
    for x in (_REPORTING_POLICY_SPEC.get("audience_modes") or ("owner", "external_client"))
)
REPORTING_ARCHETYPE_POLICIES: Mapping[str, Mapping[str, Any]] = {
    str(k): dict(v)
    for k, v in (_REPORTING_POLICY_SPEC.get("archetypes") or {}).items()
    if isinstance(v, Mapping)
}
REPORTING_ARCHETYPE_IDS: tuple[str, ...] = tuple(REPORTING_ARCHETYPE_POLICIES.keys())
REPORTING_MAX_CUSTOM_NOTE_CHARS: int = int(
    _REPORTING_POLICY_SPEC.get("max_custom_note_chars") or 160
)
REPORTING_MAX_LIST_ITEMS: int = int(_REPORTING_POLICY_SPEC.get("max_list_items") or 6)
REPORTING_MAX_RENDERED_CHARS: int = int(
    _REPORTING_POLICY_SPEC.get("max_rendered_chars") or 300
)
REPORTING_MAX_SLIM_CHARS: int = int(_REPORTING_POLICY_SPEC.get("max_slim_chars") or 40)
REPORTING_MAX_INTERNAL_NOTICE_CHARS: int = int(
    _REPORTING_POLICY_SPEC.get("max_internal_notice_chars") or 45
)

_HUMAN_CALLER_CONTEXT_PREFIXES: tuple[str, ...] = (
    "cli:owner",
    "human:",
    "web:",
    "webui:",
)


def reporting_policy_signature() -> str:
    """Return a deterministic content signature for `ReportingArchetypePolicy` (cache invalidation)."""
    spec = DEFAULT_DOMAIN_REGISTRY.get_spec("ReportingArchetypePolicy")
    canonical = json.dumps(spec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def get_reporting_archetype_policy(archetype_id: str | None) -> dict[str, Any] | None:
    """Return a copy of the canonical archetype default contract, or None if unknown."""
    key = str(archetype_id or "").strip()
    if not key:
        return None
    spec = DEFAULT_DOMAIN_REGISTRY.get_spec("ReportingArchetypePolicy")
    archetypes = spec.get("archetypes") or {}
    raw = archetypes.get(key)
    if not isinstance(raw, Mapping):
        return None
    return {
        "archetype_id": key,
        "label": str(raw.get("label") or key),
        "default_audience": str(raw.get("default_audience") or "owner"),
        "lead_with": str(raw.get("lead_with") or ""),
        "must_include": [str(x) for x in (raw.get("must_include") or ())],
        "avoid": [str(x) for x in (raw.get("avoid") or ())],
        "evidence_standard": str(raw.get("evidence_standard") or ""),
        "benchmark_ref": str(raw.get("benchmark_ref") or ""),
    }


def _dedup_str_list_capped(
    raw: Any,
    *,
    field_name: str,
    max_items: int,
) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError(
            f"reporting_profile.{field_name} must be a list of strings, got {type(raw).__name__}."
        )
    seen: set[str] = set()
    result: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(
                f"reporting_profile.{field_name} items must be strings, got {type(item).__name__}."
            )
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    if len(result) > max_items:
        raise ValueError(
            f"reporting_profile.{field_name} allows at most {max_items} unique items, got {len(result)}."
        )
    return result


def normalize_reporting_profile(raw: Any) -> dict[str, Any] | None:
    """Validate and normalize `EmployeePostResource.reporting_profile`.

    ``None`` stays ``None`` (never backfills defaults on legacy posts).
    """
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError(
            f"reporting_profile must be a mapping or None, got {type(raw).__name__}."
        )
    spec = DEFAULT_DOMAIN_REGISTRY.get_spec("ReportingArchetypePolicy")
    valid_archetypes = tuple((spec.get("archetypes") or {}).keys()) or REPORTING_ARCHETYPE_IDS
    valid_audiences = tuple(spec.get("audience_modes") or REPORTING_PROFILE_AUDIENCES)
    max_note = int(spec.get("max_custom_note_chars") or REPORTING_MAX_CUSTOM_NOTE_CHARS)
    max_items = int(spec.get("max_list_items") or REPORTING_MAX_LIST_ITEMS)

    archetype_raw = raw.get("archetype")
    if not isinstance(archetype_raw, str) or not archetype_raw.strip():
        raise ValueError(
            f"reporting_profile.archetype is required and must be one of {list(valid_archetypes)}."
        )
    archetype = archetype_raw.strip()
    if archetype not in valid_archetypes:
        raise ValueError(
            f"Invalid reporting_profile.archetype '{archetype}'; must be one of {list(valid_archetypes)}."
        )

    normalized: dict[str, Any] = {"archetype": archetype}

    audience_raw = raw.get("audience")
    if audience_raw is not None:
        if not isinstance(audience_raw, str):
            raise ValueError(
                f"reporting_profile.audience must be a string in {list(valid_audiences)}, got {type(audience_raw).__name__}."
            )
        audience = audience_raw.strip().lower()
        if audience:
            if audience not in valid_audiences:
                raise ValueError(
                    f"Invalid reporting_profile.audience '{audience_raw}'; must be one of {list(valid_audiences)}."
                )
            normalized["audience"] = audience

    for str_field in ("lead_with", "evidence_standard", "custom_note"):
        val = raw.get(str_field)
        if val is None:
            continue
        if not isinstance(val, str):
            raise ValueError(
                f"reporting_profile.{str_field} must be a string, got {type(val).__name__}."
            )
        cleaned = val.strip()
        if not cleaned:
            continue
        if str_field == "custom_note" and len(cleaned) > max_note:
            raise ValueError(
                f"reporting_profile.custom_note exceeds max length {max_note} chars (got {len(cleaned)})."
            )
        normalized[str_field] = cleaned

    for list_field in ("must_include", "avoid"):
        val = raw.get(list_field)
        if val is None:
            continue
        deduped = _dedup_str_list_capped(val, field_name=list_field, max_items=max_items)
        if deduped:
            normalized[list_field] = deduped

    return normalized


def _resolve_profile_default_audience(reporting_profile: Mapping[str, Any] | None) -> str:
    if not isinstance(reporting_profile, Mapping):
        return "owner"
    explicit = str(reporting_profile.get("audience") or "").strip().lower()
    if explicit in REPORTING_PROFILE_AUDIENCES:
        return explicit
    arch = get_reporting_archetype_policy(str(reporting_profile.get("archetype") or ""))
    if arch and arch.get("default_audience") in REPORTING_PROFILE_AUDIENCES:
        return str(arch["default_audience"])
    return "owner"


def _is_internal_env(env: Mapping[str, str]) -> bool:
    role = str(env.get("FRAGO_AGENT_ROLE") or "").strip().lower()
    if role in {"worker", "employee_clone"}:
        return True
    raw_depth = str(env.get("FRAGO_CLONE_DEPTH") or "").strip()
    if raw_depth:
        try:
            if int(raw_depth) >= 1:
                return True
        except ValueError:
            pass
    return str(env.get("FRAGO_ASYNC_DISPATCH_CHILD") or "").strip() == "1"


def derive_reporting_audience_state(
    *,
    reporting_profile: Mapping[str, Any] | None = None,
    explicit_audience: str | None = None,
    caller_context_id: str | None = None,
    env: Mapping[str, str] | None = None,
    is_clone: bool = False,
    clone_depth: int = 0,
) -> str:
    """Derive canonical `ReportingAudienceState` from explicit override, env, caller context, and post profile."""
    if explicit_audience is not None and str(explicit_audience).strip():
        cleaned = str(explicit_audience).strip().lower()
        if cleaned not in REPORTING_AUDIENCE_STATES:
            raise ValueError(
                f"Invalid reporting_audience '{explicit_audience}'; must be one of {list(REPORTING_AUDIENCE_STATES)}."
            )
        return cleaned

    if is_clone or int(clone_depth or 0) >= 1:
        return ReportingAudienceState.INTERNAL_COLLAB.value

    effective_env = os.environ if env is None else env
    if _is_internal_env(effective_env):
        return ReportingAudienceState.INTERNAL_COLLAB.value

    if caller_context_id is not None and str(caller_context_id).strip():
        norm_ctx = str(caller_context_id).strip().lower()
        is_human_caller = norm_ctx == "cli:owner" or norm_ctx.startswith(
            _HUMAN_CALLER_CONTEXT_PREFIXES
        )
        if not is_human_caller:
            return ReportingAudienceState.INTERNAL_COLLAB.value

    if _resolve_profile_default_audience(reporting_profile) == "external_client":
        return ReportingAudienceState.EXTERNAL_CLIENT.value

    origin = str(effective_env.get("FRAGO_SESSION_ORIGIN") or "").strip().lower()
    if origin == "schedule":
        return ReportingAudienceState.HUMAN_BRIEF.value

    return ReportingAudienceState.HUMAN_DIRECT.value


def resolve_callback_receiver_audience(
    caller_audience: str | None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve effective audience when rendering `<frago-async-callback>`.

    Honors explicit `caller_audience` snapshotted on dispatch; for legacy in-flight
    jobs with `caller_audience=None`, falls back safely to receiver env vars.
    """
    if caller_audience is not None and str(caller_audience).strip():
        cleaned = str(caller_audience).strip().lower()
        if cleaned in REPORTING_AUDIENCE_STATES:
            return cleaned
    effective_env = os.environ if env is None else env
    if _is_internal_env(effective_env):
        return ReportingAudienceState.INTERNAL_COLLAB.value
    origin = str(effective_env.get("FRAGO_SESSION_ORIGIN") or "").strip().lower()
    if origin == "schedule":
        return ReportingAudienceState.HUMAN_BRIEF.value
    return ReportingAudienceState.HUMAN_DIRECT.value

SESSION_VALID_LIFECYCLE_STATES: tuple[str, ...] = tuple(s.value for s in SessionLifecycleState)
SESSION_VALID_ORIGINS: tuple[str, ...] = tuple(s.value for s in SessionOriginState)
SESSION_VALID_DELIVERY_SURFACES: tuple[str, ...] = tuple(s.value for s in DeliverySurfaceState)
GOVERNANCE_PROFILE_INSTANCES: tuple[str, ...] = tuple(g.value for g in GovernanceProfile)

#: 员工工作来源与员工活跃态受控闭集，唯一真源为 `frago.json` 的
#: `EmployeeWorkSourceState` 与 `EmployeeActivityState`。
EMPLOYEE_WORK_SOURCES: tuple[str, ...] = tuple(
    DEFAULT_DOMAIN_REGISTRY.get_spec("EmployeeWorkSourceState").get("allowed_values")
    or tuple(s.value for s in EmployeeWorkSourceState)
)
EMPLOYEE_ACTIVITY_STATES: tuple[str, ...] = tuple(
    DEFAULT_DOMAIN_REGISTRY.get_spec("EmployeeActivityState").get("allowed_values")
    or tuple(s.value for s in EmployeeActivityState)
)
SESSION_LAUNCH_STAGES: tuple[str, ...] = tuple(
    DEFAULT_DOMAIN_REGISTRY.get_spec("SessionLaunchStage").get("allowed_values")
    or tuple(s.value for s in SessionLaunchStage)
)
SESSION_LAUNCH_STAGE_LABELS_ZH: Mapping[str, str] = {
    str(k): str(v)
    for k, v in (
        DEFAULT_DOMAIN_REGISTRY.get_spec("SessionLaunchStage").get("stage_labels_zh")
        or {
            "launching": "正在启动会话进程",
            "submitting": "正在发送首条消息",
            "claiming": "正在认领会话编号",
            "ready": "会话已就绪",
            "failed": "会话启动失败",
        }
    ).items()
}
SESSION_LAUNCH_FAILURE_CODES: tuple[str, ...] = tuple(
    DEFAULT_DOMAIN_REGISTRY.get_spec("SessionLaunchStage").get("failure_reason_codes")
    or (
        "claim_timeout",
        "startup_not_ready",
        "startup_auth_required",
        "startup_trust_required",
        "submit_view_drifted",
        "submit_unconfirmed",
        "terminal_busy",
        "process_terminated_mid_turn",
        "upstream_stream_error",
        "kernel_unavailable",
        "launch_failed",
    )
)
EMPLOYEE_WORK_SOURCE_FILTER_BUCKETS: Mapping[str, tuple[str, ...]] = {
    str(k): tuple(str(x) for x in v)
    for k, v in (
        DEFAULT_DOMAIN_REGISTRY.get_spec("EmployeeWorkSourceState").get("filter_buckets")
        or {
            "all": list(EMPLOYEE_WORK_SOURCES),
            "direct": ["human", "clone"],
            "dispatch": ["dispatch"],
            "channel_or_schedule": ["channel", "schedule"],
        }
    ).items()
}
EMPLOYEE_WORK_SOURCE_LABELS_ZH: Mapping[str, str] = {
    str(k): str(v)
    for k, v in (
        DEFAULT_DOMAIN_REGISTRY.get_spec("EmployeeWorkSourceState").get("display_labels_zh")
        or {
            "human": "你安排的",
            "dispatch": "跨岗协同",
            "channel": "外部渠道",
            "schedule": "定时巡检",
            "clone": "分身",
        }
    ).items()
}
SCHEDULE_EMPLOYEE_ATTRIBUTION_KINDS: tuple[str, ...] = tuple(
    DEFAULT_DOMAIN_REGISTRY.get_spec("ScheduleRuleSpec").get("employee_attribution_kinds")
    or ("employee", "prompt")
)

SESSION_BLOCK_REASONS: tuple[str, ...] = (
    "running",
    "pending_decision_card",
    "session_missing",
    "session_cancelled",
    "no_binding_to_resume",
    "borrowed_terminal_protected",
    "inject_locked",
    "queue_suspended",
    "single_writer_locked",
    "submit_view_drifted",
    "queue_retry_circuit_open",
)

CIRCUIT_BREAKER_BLOCK_REASONS: frozenset[str] = frozenset(
    {
        "submit_view_drifted",
        "queue_retry_circuit_open",
    }
)

QUEUE_RETRY_LEDGER_FIELDS: tuple[str, ...] = (
    "retry_item_id",
    "consecutive_hard_failures",
    "next_retry_after_ms",
    "auto_rebuild_attempts",
    "last_failure_kind",
    "last_failure_reason",
)

#: ``AgentSessionProcess`` 在代码里的落点。``frago.json`` 把它登记为 ``Occurrent.Process``
#: 下的独立领域类，但**类实体只有 ``Process`` 一个**：注册表按 ``class_id`` 建档、按
#: ``process_kind`` 记住它具体是哪一类（``registry.create("AgentSessionProcess", ...)``
#: 建出来的节点 ``process_kind`` 就是它）。所以这里是有意的别名，不是漏建的类——
#: 判「这是不是一场会话」要用 ``process_kind`` 或 ``isinstance(x, Process)``，不要拿这个
#: 别名去做第二套类型判断。真要给会话过程加独立行为时，才在 metamodel 里建独立子类。
AgentSessionProcess = Process

SESSION_STATE_ALIASES: Mapping[str, str] = {
    "pending": "queued",
    "waiting": "queued",
    "in_progress": "running",
    "active": "running",
    "busy": "running",
    "needs_input": "awaiting_input",
    "awaiting": "awaiting_input",
    "done": "completed",
    "finished": "completed",
    "succeeded": "completed",
    "ok": "completed",
    "failed": "error",
    "fail": "error",
    "stopped": "cancelled",
    "aborted": "cancelled",
}

SESSION_ORIGIN_ALIASES: Mapping[str, str] = {
    "cli": "terminal",
    "term": "terminal",
    "ui": "web",
    "workbench": "web",
    "subagent": "worker",
    "subtask": "worker",
    "employee-invoke": "worker",
    "employee_invoke": "worker",
    "employee-clone": "terminal",
    "employee_clone": "terminal",
    "cron": "schedule",
    "timer": "schedule",
    "schedule-employee": "schedule",
    "schedule_employee": "schedule",
    "employee-schedule": "schedule",
    "employee_schedule": "schedule",
    "feishu": "channel",
    "slack": "channel",
    "email": "channel",
}


def normalize_session_lifecycle_state(raw_state: str | None) -> str:
    """Normalize raw session status string to canonical SessionLifecycleState enum."""
    if not raw_state:
        return "running"
    s = str(raw_state).strip().lower()
    if s in SESSION_VALID_LIFECYCLE_STATES:
        return s
    fallback = SESSION_STATE_ALIASES.get(s, "running")
    if s not in SESSION_STATE_ALIASES:
        # 认不出的状态不抛错（存量记录里存着历史写法，抛错会让整场会话读不出来），
        # 但也不能悄没声地当 running：这里留一条痕迹，便于排查「状态为什么不对」。
        logger.warning(
            "Unknown session lifecycle state %r normalized to %r (allowed: %s)",
            raw_state,
            fallback,
            sorted(SESSION_VALID_LIFECYCLE_STATES),
        )
    return fallback


def normalize_session_origin(raw_origin: str | None, *, is_worker: bool = False) -> str:
    """Normalize raw session source string to canonical SessionOriginState enum."""
    if is_worker:
        return "worker"
    if not raw_origin:
        return "terminal"
    s = str(raw_origin).strip().lower()
    if s in SESSION_VALID_ORIGINS:
        return s
    fallback = SESSION_ORIGIN_ALIASES.get(s, "terminal")
    if s not in SESSION_ORIGIN_ALIASES:
        # 同生命周期状态：非法出身不抛错，但把回落这件事记下来。出身判定直接决定
        # 会话树挂在哪一层，静默回落成 terminal 会让人查不出「它怎么挂到这儿了」。
        logger.warning(
            "Unknown session origin %r normalized to %r (allowed: %s)",
            raw_origin,
            fallback,
            sorted(SESSION_VALID_ORIGINS),
        )
    return fallback


def resolve_channel_display_label(
    *,
    conv_key: str | None = None,
    channel: str | None = None,
    title: str | None = None,
) -> str:
    """将外部渠道会话的原始标识（conv_key/channel）映射为纯普通人可读中文短标，绝不暴露原始 ID。"""
    raw_key = str(conv_key or "").strip().lower()
    raw_ch = str(channel or "").strip().lower()
    raw_title = str(title or "").strip()
    combined = f"{raw_ch}:{raw_key}"
    if "feishu" in combined or "lark" in combined or "飞书" in raw_title:
        if ":oc_" in raw_key or raw_key.startswith("oc_") or "group" in raw_key or "群" in raw_title:
            return "飞书群"
        if ":ou_" in raw_key or raw_key.startswith("ou_") or "p2p" in raw_key:
            return "飞书私聊"
        return "飞书群"
    if "slack" in combined:
        return "Slack"
    if "teams" in combined:
        return "Teams"
    if "wechat" in combined or "wx" in combined or "微信" in raw_title:
        return "微信"
    if "email" in combined or "mail" in combined:
        return "邮件"
    return EMPLOYEE_WORK_SOURCE_LABELS_ZH.get("channel", "外部渠道")


def classify_employee_work_source(
    *,
    origin: str | None,
    relation_kind: str | None = None,
    is_clone: bool = False,
    is_local_ops: bool = False,
    employee_id: str | None = None,
    caller_employee_id: str | None = None,
    is_employee_dispatch: bool = False,
) -> str:
    """依据唯一本体 `EmployeeWorkSourceState` 将归属员工的工作会话归类为 5 类来源之一。"""
    clean_origin = str(origin or "human").strip().lower()
    clean_rel = str(relation_kind or "").strip().lower() or None
    if is_clone or clean_rel == "clone":
        return EmployeeWorkSourceState.CLONE.value
    if clean_origin == "channel":
        return EmployeeWorkSourceState.CHANNEL.value
    if clean_origin == "schedule" or (is_local_ops and clean_origin != "worker"):
        return EmployeeWorkSourceState.SCHEDULE.value
    if (
        is_employee_dispatch
        or (clean_origin == "worker" and bool(str(employee_id or "").strip()))
        or (clean_rel == "dispatch" and bool(str(caller_employee_id or "").strip()))
    ):
        return EmployeeWorkSourceState.DISPATCH.value
    return EmployeeWorkSourceState.HUMAN.value


def format_employee_work_source_label(
    work_source: str,
    *,
    caller_employee_title: str | None = None,
    caller_employee_id: str | None = None,
    channel_label: str | None = None,
) -> str:
    """将 `EmployeeWorkSourceState` 格式化为前端直接展示的普通人语言短标。"""
    clean_src = str(work_source or "human").strip().lower()
    if clean_src == EmployeeWorkSourceState.DISPATCH.value:
        caller_name = str(caller_employee_title or caller_employee_id or "").strip()
        return f"来自 {caller_name}" if caller_name else EMPLOYEE_WORK_SOURCE_LABELS_ZH.get("dispatch", "跨岗协同")
    if clean_src == EmployeeWorkSourceState.CHANNEL.value:
        clean_ch = str(channel_label or "").strip()
        return clean_ch or EMPLOYEE_WORK_SOURCE_LABELS_ZH.get("channel", "外部渠道")
    return EMPLOYEE_WORK_SOURCE_LABELS_ZH.get(clean_src, EMPLOYEE_WORK_SOURCE_LABELS_ZH.get("human", "你安排的"))


def resolve_employee_activity_state(
    *,
    active_task_count: int,
    pending_decision_count: int,
    total_session_count: int,
) -> str:
    """依据唯一本体 `EmployeeActivityState` 推导员工岗位的四档互斥实时状态。"""
    if int(pending_decision_count or 0) > 0:
        return EmployeeActivityState.AWAITING_DECISION.value
    if int(active_task_count or 0) > 0:
        return EmployeeActivityState.RUNNING.value
    if int(total_session_count or 0) > 0:
        return EmployeeActivityState.RECENT_ACTIVE.value
    return EmployeeActivityState.IDLE.value


def classify_launch_failure_reason(
    exc: BaseException | None = None,
    *,
    message: str | None = None,
    claim_timed_out: bool = False,
) -> str:
    """依据唯一本体 `SessionLaunchStage.failure_reason_codes` 归类启动/首轮失败的结构化原因码。

    保持本体层零业务包侵入：仅检查异常类名、结构化属性（`error_kind`/`tail`）与错误原文。
    """
    if claim_timed_out:
        return "claim_timeout"

    if exc is not None:
        cls_name = type(exc).__name__
        if cls_name == "TmuxSendError":
            kind = str(getattr(exc, "error_kind", "") or "").strip().lower()
            if kind == "view_drifted":
                return "submit_view_drifted"
            if kind == "submit_unconfirmed":
                return "submit_unconfirmed"
            if kind == "busy":
                return "terminal_busy"
        elif cls_name == "TmuxStartupError":
            tail_low = str(getattr(exc, "tail", "") or "").lower()
            if any(
                k in tail_low
                for k in ("login", "sign in", "unauthorized", "api key", "auth")
            ):
                return "startup_auth_required"
            if "trust" in tail_low:
                return "startup_trust_required"
            return "startup_not_ready"
        elif cls_name in {"AgentUnavailable", "ProfileLaunchError"}:
            return "kernel_unavailable"

    raw = (
        str(message).strip()
        if message is not None and str(message).strip()
        else (str(exc).strip() if exc is not None else "")
    )
    low = raw.lower()
    if not low:
        return "launch_failed"
    if any(
        k in low
        for k in (
            "claim_timeout",
            "启动超时",
            "认领超时",
            "仍未建立会话",
        )
    ):
        return "claim_timeout"
    if any(
        k in low
        for k in (
            "process_terminated_mid_turn",
            "disappeared mid-turn",
            "terminal gone",
            "意外退出",
            "进程已退出",
        )
    ):
        return "process_terminated_mid_turn"
    if any(
        k in low
        for k in (
            "unexpected eof",
            "stream reading error",
            "stream was interrupted",
            "connection reset",
            "tls",
            "api error",
            "upstream",
        )
    ):
        return "upstream_stream_error"
    if any(k in low for k in ("view_drifted", "agent view", "分栏视图")):
        return "submit_view_drifted"
    if any(k in low for k in ("submit_unconfirmed", "未能送达", "投喂未落地")):
        return "submit_unconfirmed"
    if any(k in low for k in ("终端当前正忙", "暂不可输入", "terminal_busy")):
        return "terminal_busy"
    if any(
        k in low
        for k in (
            "登录",
            "鉴权",
            "unauthorized",
            "api key",
            "authentication failed",
            "not logged in",
        )
    ):
        return "startup_auth_required"
    if any(k in low for k in ("目录信任", "do you trust", "trust_required")):
        return "startup_trust_required"
    if any(
        k in low
        for k in (
            "未能在启动阶段进入就绪状态",
            "never reached ready signal",
            "startup_not_ready",
        )
    ):
        return "startup_not_ready"
    if any(
        k in low
        for k in (
            "没配连接",
            "未安装",
            "not installed",
            "unavailable",
            "kernel_unavailable",
        )
    ):
        return "kernel_unavailable"
    return "launch_failed"


def derive_delivery_surface_state(
    origin: str | None,
    *,
    has_conv_key: bool = False,
    is_worker: bool = False,
    surface_override: str | None = None,
) -> str:
    """Derive canonical DeliverySurfaceState value from session origin and environment signals."""
    if surface_override:
        raw_surf = str(surface_override).strip().lower()
        if raw_surf in SESSION_VALID_DELIVERY_SURFACES:
            return raw_surf
        if raw_surf in {"webui", "web", "workbench"}:
            return DeliverySurfaceState.WEBUI_WORKBENCH.value
        if raw_surf in {"terminal", "native", "cli"}:
            return DeliverySurfaceState.NATIVE_TERMINAL.value
        if raw_surf in {"worker", "headless"}:
            return DeliverySurfaceState.HEADLESS_WORKER.value
        if raw_surf in {"desktop", "stage", "agent_os"}:
            return DeliverySurfaceState.DESKTOP_STAGE.value
        if raw_surf in {"channel", "external_channel", "feishu", "lark", "slack", "email"}:
            return DeliverySurfaceState.EXTERNAL_CHANNEL.value

    norm_origin = normalize_session_origin(origin, is_worker=is_worker)
    if is_worker or norm_origin == "worker":
        return DeliverySurfaceState.HEADLESS_WORKER.value
    if norm_origin == "channel":
        return DeliverySurfaceState.EXTERNAL_CHANNEL.value
    if has_conv_key or norm_origin in {"web", "schedule"}:
        return DeliverySurfaceState.WEBUI_WORKBENCH.value
    return DeliverySurfaceState.NATIVE_TERMINAL.value


def derive_governance_profile_id(delivery_surface: str | None) -> str:
    """Map DeliverySurfaceState to the canonical GovernanceProfilePolicy instance ID."""
    if delivery_surface == DeliverySurfaceState.NATIVE_TERMINAL.value:
        return GOVERNANCE_PROFILE_MINIMAL_GUARDRAIL
    return GOVERNANCE_PROFILE_WORKBENCH_ORCHESTRATED


# ============================================================================
# Mainline 1: Agent Five-Part Orthogonal Decomposition & Turn Contract Runtime
# ============================================================================


@dataclass(frozen=True, kw_only=True)
class AgentFivePartDecomposition:
    """Orthogonal 5-part ontology decomposition of an AI Agent session."""

    kernel: Actor
    harness: Resource
    role: Role
    session_process: Process
    origin_state: QualityState
    transcript_artifact: InformationEntity
    profile: Resource | None
    probe_capabilities: tuple[Capability, ...]
    graph: OntologyGraph
    lifecycle_state: QualityState | None = None
    delivery_surface_state: QualityState | None = None
    governance_policy: RulePolicy | None = None


def decompose_agent_session(
    *,
    agent_family: str,
    session_id: str,
    role_class_id: str = "PrimarySchedulerRole",
    session_state: str = "running",
    origin: str = "terminal",
    harness_kind: str | None = None,
    profile_id: str | None = None,
    transcript_uri: str | None = None,
    probes: tuple[str, ...] = ("ready_signal", "done_signal"),
    has_conv_key: bool = False,
    surface_override: str | None = None,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> AgentFivePartDecomposition:
    """Decompose an Agent into 5 orthogonal ontology entities and wire their graph relations."""
    g = graph if graph is not None else OntologyGraph()

    kernel = registry.create("AgentKernel", uid=f"kernel:{agent_family}")
    assert isinstance(kernel, Actor)

    resolved_harness_kind = harness_kind or (
        "subprocess" if agent_family == "coreagent" else "tmux"
    )
    harness = registry.create(
        "AgentHarness",
        uid=f"harness:{resolved_harness_kind}:{session_id}",
    )
    assert isinstance(harness, Resource)

    role = registry.create(
        role_class_id,
        bearer_id=kernel.ontological_id(),
        context_id=f"session:{session_id}",
    )
    assert isinstance(role, Role)

    norm_state = normalize_session_lifecycle_state(session_state)
    session_process = registry.create(
        "AgentSessionProcess",
        process_uid=f"session:{session_id}",
        state=norm_state,
    )
    assert isinstance(session_process, Process)

    is_worker_role = role_class_id == "SubtaskWorkerRole"
    origin_value = (
        "worker"
        if is_worker_role
        else normalize_session_origin(origin, is_worker=is_worker_role)
    )
    origin_state = registry.create(
        "SessionOriginState",
        bearer_id=harness.ontological_id(),
        context_id=f"session:{session_id}",
        value=origin_value,
    )
    assert isinstance(origin_state, QualityState)

    lifecycle_state: QualityState | None = None
    if "SessionLifecycleState" in registry.classes:
        lifecycle_state = registry.create(
            "SessionLifecycleState",
            bearer_id=session_process.ontological_id(),
            context_id=f"session:{session_id}",
            value=norm_state,
        )
        assert isinstance(lifecycle_state, QualityState)
        g.link(session_process, "exhibits_state", lifecycle_state, replace_functional=True)

    delivery_surface_state: QualityState | None = None
    governance_policy: RulePolicy | None = None
    surface_value = derive_delivery_surface_state(
        origin_value,
        has_conv_key=has_conv_key,
        is_worker=is_worker_role,
        surface_override=surface_override,
    )
    if "DeliverySurfaceState" in registry.classes:
        delivery_surface_state = registry.create(
            "DeliverySurfaceState",
            bearer_id=session_process.ontological_id(),
            context_id=f"session:{session_id}",
            value=surface_value,
        )
        assert isinstance(delivery_surface_state, QualityState)
        g.link(
            session_process,
            "exhibits_state",
            delivery_surface_state,
            replace_functional=True,
        )

    if "GovernanceProfilePolicy" in registry.classes:
        gov_norm_id = derive_governance_profile_id(surface_value)
        governance_policy = registry.create(
            "GovernanceProfilePolicy",
            norm_id=gov_norm_id,
        )
        assert isinstance(governance_policy, RulePolicy)
        g.link(session_process, "governed_by", governance_policy)

    resolved_uri = transcript_uri or f"~/.frago/sessions/{agent_family}/{session_id}/raw.jsonl"
    transcript_artifact = registry.create(
        "SessionTranscriptArtifact",
        artifact_uri=resolved_uri,
        content=f"{agent_family}:{session_id}:{norm_state}",
    )
    assert isinstance(transcript_artifact, InformationEntity)

    profile: Resource | None = None
    if profile_id is not None:
        prof = registry.create("ApiProfile", uid=f"profile:{profile_id}")
        assert isinstance(prof, Resource)
        profile = prof
        g.register_entity(profile)

    probe_caps: list[Capability] = []
    for probe_name in probes:
        cap = registry.create(
            "HarnessProbeCapability",
            bearer_id=harness.ontological_id(),
            context_id=f"probe:{probe_name}",
        )
        assert isinstance(cap, Capability)
        probe_caps.append(cap)
        g.link(harness, "has_capability", cap)

    g.link(kernel, "hosted_on_harness", harness)
    g.link(kernel, "plays_role", role)
    g.link(role, "initiates", session_process)
    g.link(harness, "exhibits_state", origin_state)
    g.link(session_process, "produces", transcript_artifact)

    return AgentFivePartDecomposition(
        kernel=kernel,
        harness=harness,
        role=role,
        session_process=session_process,
        origin_state=origin_state,
        transcript_artifact=transcript_artifact,
        profile=profile,
        probe_capabilities=tuple(probe_caps),
        graph=g,
        lifecycle_state=lifecycle_state,
        delivery_surface_state=delivery_surface_state,
        governance_policy=governance_policy,
    )


def _session_action_contract(
    action_id: str,
    *,
    introspector: OntologyIntrospector | None = None,
    preconditions: tuple[ConditionCheck, ...] = (),
    invariants: tuple[ConditionCheck, ...] = (),
    postconditions: tuple[ConditionCheck, ...] = (),
) -> OntologicalActionContract:
    """按 ``frago.json`` 的登记造一个会话动作契约，并把可执行的判据挂上去。

    会话五动作共用这一段：签名、参数表、副作用全从 ``frago.json`` 读（唯一真源），
    这里只补那些**能当场算出真假**的判据——纯文字描述的条款留在 JSON 里供人读，
    不重复写一遍成代码。
    """
    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        action_id,
        preconditions=preconditions,
        invariants=invariants,
        postconditions=postconditions,
    )


def build_launch_agent_session_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `launch_agent_session` contract with executable Ring 3 checks.

    契约判据与函数体的业务校验**说同一句话**：契约先跑，所以它拒掉的那一条必须带上
    调用方认得出的说法（``Unknown agent kernel`` / ``Invalid session origin`` /
    ``SubtaskWorkerRole is strictly prohibited``）。两层各写一套文案的话，同一次违规
    会因为撞上哪一层而给出两种说法，排查时先要判「这是哪一层拒的」。
    """
    return _session_action_contract(
        "launch_agent_session",
        introspector=introspector,
        preconditions=(
            ConditionCheck(
                description="session_id MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("session_id", "")).strip()),
            ),
            ConditionCheck(
                description="Unknown agent kernel: agent_kernel_id MUST be one of the five supported kernels ('claude-code' is accepted as the legacy spelling of 'claude').",
                predicate=lambda args: (
                    # 与函数体读同一个表达式：``service.launch_agent_session`` 取的是
                    # ``agent_kernel_id or agent_kernel``（两个名字都认，前者优先）。
                    # 这里只读 ``agent_kernel_id`` 的话，一次合法的 ``agent_kernel=`` 调用
                    # 会在契约层被误拒——而函数体本来是接受的。判据与函数体说同一句话，
                    # 是这套契约存在的意义；两层各写一套，被拒的人还要先判是哪层拒的。
                    str(args.get("agent_kernel_id") or args.get("agent_kernel") or "")
                    .strip()
                    .lower()
                    in (*SESSION_VALID_KERNELS, "claude-code")
                ),
            ),
            ConditionCheck(
                description="Invalid session origin: origin MUST be one of {'terminal', 'web', 'worker', 'schedule', 'channel'} or a recognized alias.",
                predicate=lambda args: (
                    (raw := str(args.get("origin", "")).strip().lower()) in SESSION_VALID_ORIGINS
                    or raw in SESSION_ORIGIN_ALIASES
                    or raw == ""
                ),
            ),
            ConditionCheck(
                description="SubtaskWorkerRole is strictly prohibited from spawning nested agent sessions.",
                predicate=lambda args: not (
                    args.get("caller_is_worker") is True
                    or str(args.get("caller_role") or "") in {"worker", "SubtaskWorkerRole"}
                ),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="A worker-flagged launch MUST carry the 'worker' origin (a worker is a worker regardless of who dispatched it).",
                predicate=lambda args: not (
                    args.get("is_worker") is True
                    and normalize_session_origin(str(args.get("origin") or "")) != "worker"
                ),
            ),
        ),
    )


def build_record_session_step_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `record_session_step` contract with executable Ring 3 checks."""
    return _session_action_contract(
        "record_session_step",
        introspector=introspector,
        preconditions=(
            ConditionCheck(
                description="session_id MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("session_id", "")).strip()),
            ),
            ConditionCheck(
                description="step_type MUST be one of {'user', 'assistant', 'tool_call', 'tool_result', 'system'}.",
                predicate=lambda args: (
                    str(args.get("step_type", "")).strip()
                    in {"user", "assistant", "tool_call", "tool_result", "system"}
                ),
            ),
        ),
    )


def build_yield_awaiting_input_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `yield_awaiting_input` contract with executable Ring 3 checks."""
    return _session_action_contract(
        "yield_awaiting_input",
        introspector=introspector,
        preconditions=(
            ConditionCheck(
                description="session_id MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("session_id", "")).strip()),
            ),
            ConditionCheck(
                description="waiting_reason MUST be a non-empty string (why the session is waiting is the whole point of this action).",
                predicate=lambda args: bool(str(args.get("waiting_reason", "")).strip()),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Resulting lifecycle_state MUST be 'awaiting_input'.",
                predicate=lambda ctx: getattr(ctx.get("result"), "lifecycle_state", None)
                == "awaiting_input",
            ),
        ),
    )


def build_terminate_agent_session_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `terminate_agent_session` contract with executable Ring 3 checks."""
    return _session_action_contract(
        "terminate_agent_session",
        introspector=introspector,
        preconditions=(
            ConditionCheck(
                description="session_id MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("session_id", "")).strip()),
            ),
            ConditionCheck(
                description="terminal_status MUST be one of {'completed', 'error', 'cancelled'}.",
                predicate=lambda args: (
                    str(args.get("terminal_status", "")).strip().lower()
                    in {"completed", "error", "cancelled"}
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Resulting lifecycle_state MUST equal the requested terminal_status.",
                predicate=lambda ctx: getattr(ctx.get("result"), "lifecycle_state", None)
                == str(ctx.get("terminal_status", "")).strip().lower(),
            ),
        ),
    )


def build_adopt_existing_session_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `adopt_existing_session` contract with executable Ring 3 checks.

    这条动作的存在是为了给「frago 没开过、但确实在跑的会话」一个**说得出口的入口**：
    从前这类会话走的是 `ensure_managed_session` 这种绕过契约的补档路径，绕过的代价是
    本体里多出一批没人审计过来历的记录。现在补档走本体登记在册的动作，前置条件写死。

    **「这条会话在不在册」不在这里判。** 契约谓词是纯函数，只看得到入参；「在册与否」
    要读本体存储，那是函数体的事（`adopt_existing_session` 里查 store）。契约只要求
    调用方**明说自己查到的结果**（``already_registered``）并保证不带关系进来。
    """
    return _session_action_contract(
        "adopt_existing_session",
        introspector=introspector,
        preconditions=(
            ConditionCheck(
                description="session_id MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("session_id", "")).strip()),
            ),
            ConditionCheck(
                description="Invalid session origin: origin MUST normalize to one of {'terminal', 'web', 'worker', 'schedule', 'channel'}.",
                predicate=lambda args: (
                    normalize_session_origin(str(args.get("origin") or "")) in SESSION_VALID_ORIGINS
                ),
            ),
            ConditionCheck(
                description="Adoption NEVER invents a parent relation: no dispatch/branch/handoff may be supplied.",
                predicate=lambda args: args.get("relation_kind") in (None, ""),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="An adopted AgentSessionProcess NEVER enters a terminal state at adoption time.",
                predicate=lambda args: normalize_session_lifecycle_state(
                    str(args.get("initial_state") or "running")
                )
                not in {"completed", "error", "cancelled"},
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Result MUST be a persisted SessionOntologyRecord for the adopted session.",
                predicate=lambda ctx: (
                    ctx.get("result") is not None
                    and str(getattr(ctx.get("result"), "session_id", "")) == str(ctx.get("session_id"))
                ),
            ),
        ),
    )


def _has_send_payload(args: Mapping[str, Any]) -> bool:
    if bool(str(args.get("message", "")).strip()):
        return True
    for key in ("attachments", "skills", "employees"):
        val = args.get(key)
        if isinstance(val, (list, tuple)) and len(val) > 0:
            return True
    return False


def build_enqueue_or_dispatch_next_task_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `enqueue_or_dispatch_next_task` contract enforcing unified Next Task vs idle dispatch."""
    return _session_action_contract(
        "enqueue_or_dispatch_next_task",
        introspector=introspector,
        preconditions=(
            ConditionCheck(
                description="session_id MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("session_id", "")).strip()),
            ),
            ConditionCheck(
                description="message MUST be a non-empty string (or carry non-empty attachments).",
                predicate=_has_send_payload,
            ),
            ConditionCheck(
                description="source MUST be one of {'web', 'cli', 'api'}.",
                predicate=lambda args: str(args.get("source", "")).strip().lower() in {"web", "cli", "api"},
            ),
            ConditionCheck(
                description="Caller MUST NOT bear SubtaskWorkerRole.",
                predicate=lambda args: not (
                    args.get("caller_is_worker") is True
                    or str(args.get("caller_role") or "") in {"worker", "SubtaskWorkerRole"}
                ),
            ),
            ConditionCheck(
                description="block_reason (when supplied) MUST be a recognized structured block code.",
                predicate=lambda args: (
                    args.get("block_reason") is None
                    or str(args.get("block_reason") or "").strip() in SESSION_BLOCK_REASONS
                ),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Human Next Task queue (workbench-queue.json) remains physically separated from <frago-async-callback> CallbackInbox.",
                predicate=lambda args: not bool(args.get("is_async_callback")),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Result MUST report mode in {'dispatched', 'queued'} and expose structured status.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and ctx["result"].get("mode") in {"dispatched", "queued"}
                    and "block_reason" in ctx["result"]
                ),
            ),
        ),
    )


def build_interrupt_and_restart_send_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `interrupt_and_restart_send` contract enforcing 4-guard interrupt & same-session rebuild."""
    return _session_action_contract(
        "interrupt_and_restart_send",
        introspector=introspector,
        preconditions=(
            ConditionCheck(
                description="Caller MUST NOT bear SubtaskWorkerRole.",
                predicate=lambda args: not (
                    args.get("caller_is_worker") is True
                    or str(args.get("caller_role") or "") in {"worker", "SubtaskWorkerRole"}
                ),
            ),
            ConditionCheck(
                description="session_id and message MUST be non-empty strings, and source MUST be one of {'web', 'cli'}.",
                predicate=lambda args: (
                    bool(str(args.get("session_id", "")).strip())
                    and _has_send_payload(args)
                    and str(args.get("source", "")).strip().lower() in {"web", "cli"}
                ),
            ),
            ConditionCheck(
                description="prior_abort_epoch MUST be >= 0 and preserved_queue_count MUST be >= 0.",
                predicate=lambda args: (
                    isinstance(args.get("prior_abort_epoch"), int)
                    and not isinstance(args.get("prior_abort_epoch"), bool)
                    and int(args["prior_abort_epoch"]) >= 0
                    and isinstance(args.get("preserved_queue_count"), int)
                    and not isinstance(args.get("preserved_queue_count"), bool)
                    and int(args["preserved_queue_count"]) >= 0
                ),
            ),
            ConditionCheck(
                description="If target session is busy, it MUST have verifiable same-session continuity (can_resume_same_session is True).",
                predicate=lambda args: args.get("can_resume_same_session") is True,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Guard 2: Borrowed terminals (is_borrowed_harness=True) NEVER execute tmux kill-session.",
                predicate=lambda args: not (
                    isinstance(args.get("result"), Mapping)
                    and bool(args.get("is_borrowed_harness"))
                    and bool(args["result"].get("used_tmux_kill_session"))
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="All N existing queued tasks are preserved intact, queue_suspended is lifted on landing, and abort_epoch advances on interrupt.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and ctx["result"].get("queue_suspended") is False
                    and int(ctx["result"].get("preserved_queue_count", -1))
                    >= int(ctx.get("preserved_queue_count", 0))
                    and (
                        not bool(ctx["result"].get("interrupted"))
                        or int(ctx["result"].get("abort_epoch", 0))
                        > int(ctx.get("prior_abort_epoch", 0))
                    )
                ),
            ),
        ),
    )


def build_drive_agent_turn_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `drive_agent_turn` contract from `frago.json` with executable Ring 3 checks."""
    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "drive_agent_turn",
        preconditions=(
            ConditionCheck(
                description="Caller MUST NOT bear SubtaskWorkerRole (workers cannot spawn nested agent sessions).",
                predicate=lambda args: not (
                    isinstance(args.get("initiator"), Role)
                    and args["initiator"].dependent_type == "SubtaskWorkerRole"
                ),
            ),
            ConditionCheck(
                description="Target Resource MUST be an AgentHarness.",
                predicate=lambda args: (
                    isinstance(args.get("target"), Resource)
                    and args["target"].resource_kind == "AgentHarness"
                ),
            ),
            ConditionCheck(
                description="prompt_text MUST be non-empty.",
                predicate=lambda args: bool(str(args.get("prompt_text", "")).strip()),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="API secret keys MUST NOT be inlined into prompt_text.",
                predicate=lambda args: not bool(
                    _SECRET_LEAK_PATTERN.search(str(args.get("prompt_text", "")))
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Turn result MUST NOT report status=='ok' when text is empty or matches _AUTH_WALL.",
                predicate=lambda ctx: not (
                    isinstance(ctx.get("result"), Mapping)
                    and ctx["result"].get("status") == "ok"
                    and (
                        not str(ctx["result"].get("text", "")).strip()
                        or bool(_AUTH_WALL_PATTERN.search(str(ctx["result"].get("text", ""))))
                    )
                ),
            ),
            ConditionCheck(
                description="Turn result with terminal status in {'timeout', 'error'} MUST NOT be accepted as a completed turn.",
                predicate=lambda ctx: not (
                    isinstance(ctx.get("result"), Mapping)
                    and ctx["result"].get("status") in {"timeout", "error"}
                ),
            ),
        ),
    )


# ============================================================================
# Mainline 6: Machine-level Role Default AgentKernel (Gate 3 contract entry)
# ============================================================================


def build_set_role_agent_kernel_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `set_role_agent_kernel` contract with executable Ring 3 checks.

    这条动作是「默认用哪一家内核」唯一的写入闸。从前这件事是调用方各自
    ``config.agent_core = x; save_config(config)`` 直接改字段——没有任何一处拦得住
    「把一家本机没装的内核设成默认」，于是故障推迟到下一次开会话时才以驱动层的
    面目出现，人看不出根因是"你设了一个不存在的东西"。

    判据与 ``frago.json`` 里那段文字说同一句话：这里只补**能当场算出真假**的那几条。
    ``available_kernels`` 由调用方查好后注入——本体层不读盘、不探本机。
    """
    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "set_role_agent_kernel",
        preconditions=(
            ConditionCheck(
                description="role_id MUST be one of {'main', 'worker'}.",
                predicate=lambda args: (
                    str(args.get("role_id", "")).strip().lower() in ROLE_KERNEL_VALID_ROLES
                ),
            ),
            ConditionCheck(
                description=(
                    "agent_kernel_id MUST be one of the active AgentKernel values, or 'follow_main' "
                    "on the worker role only (the main role is the thing being followed; it cannot follow itself)."
                ),
                predicate=lambda args: (
                    (kernel := str(args.get("agent_kernel_id", "")).strip().lower())
                    in active_agent_kernels()
                    or (
                        kernel == FOLLOW_MAIN_SENTINEL
                        and str(args.get("role_id", "")).strip().lower() == ROLE_WORKER
                    )
                ),
            ),
            ConditionCheck(
                description=(
                    "The target kernel MUST be installed and connection-ready: a default that cannot "
                    "start is refused at write time, NEVER silently swapped for another kernel at launch time."
                ),
                predicate=lambda args: (
                    # 判不出（表里没有 / 整张表没传）时放行：拦下来的代价是一台配好的机器
                    # 用不了，放行的代价只是启动那一刻报错。与 workbench_agents 同一条取舍。
                    str(args.get("agent_kernel_id", "")).strip().lower() == FOLLOW_MAIN_SENTINEL
                    or str(
                        (args.get("available_kernels") or {}).get(
                            str(args.get("agent_kernel_id", "")).strip().lower(),
                            KERNEL_UNKNOWN,
                        )
                    )
                    .strip()
                    .lower()
                    not in KERNEL_UNAVAILABLE_STATES
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Result MUST name the role and the kernel that was actually persisted.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and str(ctx["result"].get("role_id", ""))
                    == str(ctx.get("role_id", "")).strip().lower()
                    and bool(str(ctx["result"].get("agent_kernel_id", "")).strip())
                ),
            ),
        ),
    )


@dataclass(frozen=True, kw_only=True)
class RoleKernelDefaultRuntime:
    """受控入口：改本机机器级默认内核（main / worker）走这里，不经由它写配置即为越权。

    ``apply`` 由调用方注入——本体层不落盘。这样契约与持久化各守一边：
    契约保证「改成什么合法」，注入的那个函数保证「怎么落盘」。
    """

    graph: OntologyGraph
    registry: DomainClassRegistry
    contract: OntologicalActionContract

    def set_role_kernel(
        self,
        initiator: OntologyEntity,
        *,
        role_id: str,
        agent_kernel_id: str,
        available_kernels: Mapping[str, str],
        apply: Callable[[str, str], None],
    ) -> dict[str, Any]:
        """在 `set_role_agent_kernel` 契约下改一个角色的默认内核并落盘。"""
        normalized_role = str(role_id).strip().lower()
        normalized_kernel = str(agent_kernel_id).strip().lower()

        kernel_uid = f"kernel:{normalized_kernel}"
        existing_kernel = self.graph.get_entity(kernel_uid)
        if isinstance(existing_kernel, Actor):
            kernel_actor = existing_kernel
        else:
            created_kernel = self.registry.create("AgentKernel", uid=kernel_uid)
            assert isinstance(created_kernel, Actor)
            kernel_actor = created_kernel
            self.graph.register_entity(kernel_actor)

        machine_uid = "machine:local"
        existing_machine = self.graph.get_entity(machine_uid)
        if isinstance(existing_machine, Resource):
            machine = existing_machine
        else:
            created_machine = self.registry.create("MachineRuntimeConfig", uid=machine_uid)
            assert isinstance(created_machine, Resource)
            machine = created_machine
            self.graph.register_entity(machine)

        role_uid = f"{machine.ontological_id()}#role:{normalized_role}"
        role = self.registry.create(
            "MachineKernelDefaultRole",
            bearer_id=kernel_actor.ontological_id(),
            context_id=role_uid,
        )
        assert isinstance(role, Role)

        contract = self.contract

        @ontological_action(contract)
        def _run_set(
            initiator: OntologyEntity,
            target: Role,
            *,
            role_id: str,
            agent_kernel_id: str,
            available_kernels: Mapping[str, str],
            apply: Callable[[str, str], None],
        ) -> dict[str, Any]:
            # 判据与函数体读同一份入参：契约先跑，它拒掉的那一条必须带上调用方
            # 认得出的说法。这里再归一化一次，是为了让「落盘的值」与「判据看的值」
            # 出自同一个表达式——两层各归一化一次，同一次调用会因撞上哪一层而落不同的值。
            applied_role = str(role_id).strip().lower()
            applied_kernel = str(agent_kernel_id).strip().lower()
            apply(applied_role, applied_kernel)
            self.graph.link(kernel_actor, "plays_role", target)
            return {
                "status": "ok",
                "role_id": applied_role,
                "agent_kernel_id": applied_kernel,
                "role_uid": role_uid,
                "availability": str(
                    dict(available_kernels).get(applied_kernel, KERNEL_UNKNOWN)
                ),
                "initiator_id": initiator.ontological_id(),
            }

        return _run_set(
            initiator,
            role,
            role_id=normalized_role,
            agent_kernel_id=normalized_kernel,
            available_kernels=available_kernels,
            apply=apply,
        )


# ============================================================================
# Mainline 2: Long-Lived Resource (`VirtualDesktopStage`) vs. Runtime State
# ============================================================================


DESKTOP_VOICE_CHANNEL_STATES: frozenset[str] = frozenset(
    {
        "idle",
        "listening_ptt",
        "listening_continuous",
        "speaking",
        "ducked",
        "muted",
        "silent",
    }
)

DESKTOP_VOICE_CAPABILITY_TIERS: tuple[str, ...] = (
    "tier0_local_or_browser",
    "tier1_profile_asr_tts",
    "tier2_realtime_duplex",
)


def build_interrupt_desktop_execution_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `interrupt_desktop_execution` contract enforcing sub-second safe desktop abort."""
    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "interrupt_desktop_execution",
        preconditions=(
            ConditionCheck(
                description="Target Resource MUST be a VirtualDesktopStage matching instance_id.",
                predicate=lambda args: (
                    isinstance(args.get("target"), Resource)
                    and args["target"].resource_kind == "VirtualDesktopStage"
                    and bool(str(args.get("instance_id") or "").strip())
                    and args["target"].ontological_id().endswith(
                        f"#{compute_desktop_content_id(str(args.get('instance_id', '')))}"
                    )
                ),
            ),
            ConditionCheck(
                description="At least one of abort_batch, stop_speech, or interrupt_session MUST be True.",
                predicate=lambda args: bool(
                    args.get("abort_batch")
                    or args.get("stop_speech")
                    or args.get("interrupt_session")
                ),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Emergency abort NEVER destroys virtual terminal tmux session or browser scene.",
                predicate=lambda args: not bool(args.get("destroy_stage_scene", False)),
            ),
            ConditionCheck(
                description="Guard 2: Borrowed terminals (is_borrowed_harness=True) NEVER execute tmux kill-session.",
                predicate=lambda args: not (
                    bool(args.get("is_borrowed_harness", False))
                    and bool(args.get("kill_tmux_session", False))
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Execution returns structured dict reporting abort/speech/session outcome.",
                predicate=lambda ctx: isinstance(ctx.get("result"), Mapping)
                and bool(ctx["result"].get("ok", False)),
            ),
        ),
    )


def compute_desktop_content_id(instance_id: str) -> str:
    """Compute the deterministic 12-char SHA-256 `content_id` solely from `instance_id`."""
    return hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True, kw_only=True)
class DesktopStageSnapshot:
    """Ontological snapshot separating persistent `VirtualDesktopStage` from its runtime state."""

    instance_id: str
    content_id: str
    stage: Resource
    runtime_state: QualityState
    graph: OntologyGraph


class DesktopStageLifecycleRuntime:
    """Manages `VirtualDesktopStage` identity invariance and `DesktopInstanceRuntimeState` transitions."""

    def __init__(
        self,
        *,
        registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
        introspector: OntologyIntrospector | None = None,
        graph: OntologyGraph | None = None,
    ) -> None:
        self._registry = registry
        self._introspector = (
            introspector if introspector is not None else OntologyIntrospector()
        )
        self._graph = graph if graph is not None else OntologyGraph()
        self._contract = self._build_control_contract()
        self._interrupt_contract = build_interrupt_desktop_execution_contract(
            self._introspector
        )

    @property
    def graph(self) -> OntologyGraph:
        return self._graph

    @property
    def contract(self) -> OntologicalActionContract:
        return self._contract

    @property
    def interrupt_contract(self) -> OntologicalActionContract:
        return self._interrupt_contract

    def set_voice_channel_state(
        self,
        stage: Resource,
        value: str,
        *,
        context_id: str = "voice:channel",
    ) -> QualityState:
        """Bind or transition functional `DesktopVoiceChannelState` on `VirtualDesktopStage`."""
        state_entity = self._registry.create(
            "DesktopVoiceChannelState",
            bearer_id=stage.ontological_id(),
            context_id=context_id,
            value=value,
        )
        assert isinstance(state_entity, QualityState)
        self._graph.link(stage, "exhibits_state", state_entity, replace_functional=True)
        return state_entity

    def register_stage(
        self,
        instance_id: str,
        *,
        boot_context_id: str = "boot:initial",
        initial_status: str = "running",
    ) -> DesktopStageSnapshot:
        """Create or update a `VirtualDesktopStage` resource and bind its functional runtime state."""
        content_id = compute_desktop_content_id(instance_id)
        stage_uid = f"desktop:{instance_id}#{content_id}"
        existing = self._graph.get_entity(stage_uid)
        if existing is not None and isinstance(existing, Resource):
            stage = existing
        else:
            stage_entity = self._registry.create("VirtualDesktopStage", uid=stage_uid)
            assert isinstance(stage_entity, Resource)
            stage = stage_entity

        state_entity = self._registry.create(
            "DesktopInstanceRuntimeState",
            bearer_id=stage.ontological_id(),
            context_id=boot_context_id,
            value=initial_status,
        )
        assert isinstance(state_entity, QualityState)
        self._graph.link(stage, "exhibits_state", state_entity, replace_functional=True)

        return DesktopStageSnapshot(
            instance_id=instance_id,
            content_id=content_id,
            stage=stage,
            runtime_state=state_entity,
            graph=self._graph,
        )

    def execute_stage_command(
        self,
        initiator: OntologyEntity,
        target: Resource,
        *,
        instance_id: str,
        command_verb: str,
        stage_payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Execute a stage command guarded by the `control_desktop_stage` ontological contract."""

        @ontological_action(self._contract)
        def _invoke(
            initiator: OntologyEntity,
            target: Resource,
            instance_id: str,
            command_verb: str,
            stage_payload: Mapping[str, Any],
        ) -> dict[str, Any]:
            expected_cid = compute_desktop_content_id(instance_id)
            if command_verb == "stop":
                stopped_state = self._registry.create(
                    "DesktopInstanceRuntimeState",
                    bearer_id=target.ontological_id(),
                    context_id=str(stage_payload.get("boot_context_id", "boot:stop")),
                    value="stopped",
                )
                assert isinstance(stopped_state, QualityState)
                self._graph.link(
                    target,
                    "exhibits_state",
                    stopped_state,
                    replace_functional=True,
                )
                return {
                    "instance_id": instance_id,
                    "content_id": expected_cid,
                    "status": "stopped",
                    "stage_uid": target.ontological_id(),
                }

            return {
                "instance_id": instance_id,
                "content_id": expected_cid,
                "status": "running",
                "command_verb": command_verb,
                "stage_uid": target.ontological_id(),
                "initiator_uid": initiator.ontological_id(),
            }

        return _invoke(
            initiator,
            target,
            instance_id=instance_id,
            command_verb=command_verb,
            stage_payload=stage_payload,
        )

    def _build_control_contract(self) -> OntologicalActionContract:
        return self._introspector.build_action_contract(
            "control_desktop_stage",
            preconditions=(
                ConditionCheck(
                    description="Target Resource MUST be a VirtualDesktopStage whose UID embeds sha256(instance_id)[:12].",
                    predicate=lambda args: (
                        isinstance(args.get("target"), Resource)
                        and args["target"].resource_kind == "VirtualDesktopStage"
                        and args["target"].ontological_id().endswith(
                            f"#{compute_desktop_content_id(str(args.get('instance_id', '')))}"
                        )
                    ),
                ),
                ConditionCheck(
                    description="Client payload content_id (if present) MUST match target VirtualDesktopStage content_id.",
                    predicate=lambda args: (
                        "client_content_id" not in args.get("stage_payload", {})
                        or args["stage_payload"]["client_content_id"]
                        == compute_desktop_content_id(str(args.get("instance_id", "")))
                    ),
                ),
            ),
            invariants=(
                ConditionCheck(
                    description="VirtualDesktopStage remains registered in the OntologyGraph across stop/restart.",
                    predicate=lambda args: (
                        isinstance(args.get("target"), Resource)
                        and self._graph.get_entity(args["target"].ontological_id())
                        is not None
                    ),
                ),
            ),
            postconditions=(
                ConditionCheck(
                    description="When command_verb=='stop', VirtualDesktopStage exhibits_state=='stopped' without deleting stage.",
                    predicate=lambda ctx: (
                        ctx.get("command_verb") != "stop"
                        or (
                            isinstance(ctx.get("result"), Mapping)
                            and ctx["result"].get("status") == "stopped"
                            and any(
                                isinstance(s, QualityState) and s.value == "stopped"
                                for s in self._graph.query_targets(
                                    ctx["target"].ontological_id(), "exhibits_state"
                                )
                            )
                        )
                    ),
                ),
            ),
        )


# ============================================================================
# Mainline 3: CLI as Kinetic Action Contract & Cross-Boundary Governance
# ============================================================================


@dataclass(frozen=True, kw_only=True)
class CliCommandSpec:
    """Ontological specification of a `frago` CLI command as a system-call contract."""

    command_path: str
    mutates_state: bool
    underlying_action_id: str | None
    initiator_domain: str
    target_range: str
    initiates_process_class: str | None
    description: str


STANDARD_CLI_COMMANDS: dict[str, CliCommandSpec] = {
    "frago.agent.run": CliCommandSpec(
        command_path="frago.agent.run",
        mutates_state=True,
        underlying_action_id="drive_agent_turn",
        initiator_domain="PrimarySchedulerRole | HumanPrincipal",
        target_range="AgentHarness",
        initiates_process_class="HarnessTurnProcess",
        description="拉起或驱动智能体执行单轮任务（系统调用契约 drive_agent_turn）。",
    ),
    "frago.desktop.control": CliCommandSpec(
        command_path="frago.desktop.control",
        mutates_state=True,
        underlying_action_id="control_desktop_stage",
        initiator_domain="AgentKernel | HumanPrincipal | PrimarySchedulerRole",
        target_range="VirtualDesktopStage",
        initiates_process_class=None,
        description="控制虚拟桌面舞台启停、布局或录屏（系统调用契约 control_desktop_stage）。",
    ),
    "frago.recipe.run": CliCommandSpec(
        command_path="frago.recipe.run",
        mutates_state=True,
        underlying_action_id="execute_recipe_mode",
        initiator_domain="CallerZoneRole | AgentKernel",
        target_range="RecipeModule",
        initiates_process_class="RecipeExecutionProcess",
        description="在受限隔离视图中运行指定配方模式（系统调用契约 execute_recipe_mode）。",
    ),
    "frago.reply": CliCommandSpec(
        command_path="frago.reply",
        mutates_state=True,
        underlying_action_id="reply_to_inbound_channel",
        initiator_domain="PrimarySchedulerRole | AgentKernel",
        target_range="CommunicationChannel",
        initiates_process_class="ChannelIngestionProcess",
        description="向外部进件渠道原路回传处理结果（系统调用契约 reply_to_inbound_channel）。",
    ),
    "frago.session.search": CliCommandSpec(
        command_path="frago.session.search",
        mutates_state=False,
        underlying_action_id=None,
        initiator_domain="AgentKernel | HumanPrincipal",
        target_range="SessionTranscriptArtifact",
        initiates_process_class=None,
        description="过程层只读召回查询，不改变任何独立资源状态。",
    ),
    "frago.session.send": CliCommandSpec(
        command_path="frago.session.send",
        mutates_state=True,
        underlying_action_id="enqueue_or_dispatch_next_task",
        initiator_domain="HumanPrincipal | PrimarySchedulerRole | DomainEmployeeRole",
        target_range="AgentSessionProcess",
        initiates_process_class="AgentSessionProcess",
        description="向指定会话发送指令：空闲直发、忙碌入列 Next Task，显式 --interrupt 时执行打断并同会话重建注入（系统调用契约 enqueue_or_dispatch_next_task / interrupt_and_restart_send）。",
    ),
    "frago.def.find": CliCommandSpec(
        command_path="frago.def.find",
        mutates_state=False,
        underlying_action_id=None,
        initiator_domain="AgentKernel | HumanPrincipal",
        target_range="KnowledgeDomain",
        initiates_process_class=None,
        description="结论层知识域只读检索，不改变任何独立资源状态。",
    ),
    "frago.context.search": CliCommandSpec(
        command_path="frago.context.search",
        mutates_state=False,
        underlying_action_id=None,
        initiator_domain="AgentKernel | HumanPrincipal",
        target_range="ContextRecallIndex",
        initiates_process_class=None,
        description="产物层落点位置索引只读检索，不改变任何独立资源状态。",
    ),
    "frago.browser.open": CliCommandSpec(
        command_path="frago.browser.open",
        mutates_state=True,
        underlying_action_id="execute_state_mutating_operation",
        initiator_domain="AgentKernel | HumanPrincipal",
        target_range="BrowserTabGroup",
        initiates_process_class=None,
        description="在受控浏览器标签组内打开或操控页面（受单组 5 标签上限约束）。",
    ),
    "frago.view.open": CliCommandSpec(
        command_path="frago.view.open",
        mutates_state=True,
        underlying_action_id="execute_state_mutating_operation",
        initiator_domain="AgentKernel | HumanPrincipal",
        target_range="ContentViewerSurface",
        initiates_process_class=None,
        description="按本地文件或配方产物双世界标识打开内容查看器视图。",
    ),
    "frago.apps.use": CliCommandSpec(
        command_path="frago.apps.use",
        mutates_state=True,
        underlying_action_id="execute_recipe_mode",
        initiator_domain="AgentKernel | HumanPrincipal",
        target_range="BuiltinDeliveryApp",
        initiates_process_class="RecipeExecutionProcess",
        description="调用内置交付应用直接产出成品工件。",
    ),
    "frago.app.propose": CliCommandSpec(
        command_path="frago.app.propose",
        mutates_state=True,
        underlying_action_id="propose_decision",
        initiator_domain="AgentKernel | PrimarySchedulerRole | SubtaskWorkerRole | DomainEmployeeRole | HumanPrincipal",
        target_range="DecisionInboxItem",
        initiates_process_class="PendingDecisionProcess",
        description="向统一决策收件箱写入异步决策提案（支持定时无人值守与子任务非阻塞提交，系统调用契约 propose_decision）。",
    ),
    "frago.daemon.manage": CliCommandSpec(
        command_path="frago.daemon.manage",
        mutates_state=True,
        underlying_action_id="execute_state_mutating_operation",
        initiator_domain="HumanPrincipal | PrimarySchedulerRole",
        target_range="RecipeModule",
        initiates_process_class="SupervisedDaemonProcess",
        description="启停或巡检常驻守护配方进程。",
    ),
    "frago.market.install": CliCommandSpec(
        command_path="frago.market.install",
        mutates_state=True,
        underlying_action_id="execute_state_mutating_operation",
        initiator_domain="HumanPrincipal | PrimarySchedulerRole",
        target_range="RecipeModule",
        initiates_process_class="MarketInstallProcess",
        description="从配方市场检索、校验并安装配方模块到本地环境。",
    ),
    "frago.schedule.trigger": CliCommandSpec(
        command_path="frago.schedule.trigger",
        mutates_state=True,
        underlying_action_id="execute_state_mutating_operation",
        initiator_domain="PrimarySchedulerRole | DomainEmployeeRole | HumanPrincipal",
        target_range="ScheduleRuleSpec",
        initiates_process_class="RecipeExecutionProcess",
        description="按定时规格触发命令直跑、配方直跑、主控自然语言调度或原生绑定数字员工执行（支持动态会话标题渲染）。",
    ),
    "frago.remote.dispatch": CliCommandSpec(
        command_path="frago.remote.dispatch",
        mutates_state=True,
        underlying_action_id="execute_state_mutating_operation",
        initiator_domain="PrimarySchedulerRole | HumanPrincipal",
        target_range="RemoteFragoNode",
        initiates_process_class="RemoteTaskDispatchProcess",
        description="向远端节点主控队列投递跨机任务书并追踪状态。",
    ),
    "frago.team.sync": CliCommandSpec(
        command_path="frago.team.sync",
        mutates_state=True,
        underlying_action_id="execute_state_mutating_operation",
        initiator_domain="TeamPeerRole | AgentKernel",
        target_range="CommunicationChannel",
        initiates_process_class="TeamSyncProcess",
        description="通过结对中继通道增量推送会话轨迹并拉取队友指令。",
    ),
    "frago.cloud.sync": CliCommandSpec(
        command_path="frago.cloud.sync",
        mutates_state=True,
        underlying_action_id="execute_state_mutating_operation",
        initiator_domain="HumanPrincipal | AgentKernel",
        target_range="MachineRuntimeConfig",
        initiates_process_class="HomeSyncProcess",
        description="执行家目录跨设备同步与冲突消解策略。",
    ),
    "frago.run.record": CliCommandSpec(
        command_path="frago.run.record",
        mutates_state=True,
        underlying_action_id="execute_state_mutating_operation",
        initiator_domain="AgentKernel | HumanPrincipal",
        target_range="DataSlot",
        initiates_process_class="RunTransactionProcess",
        description="围绕业务事务聚类领域并写入运行日志。",
    ),
    "frago.todo.update": CliCommandSpec(
        command_path="frago.todo.update",
        mutates_state=True,
        underlying_action_id="execute_state_mutating_operation",
        initiator_domain="AgentKernel | HumanPrincipal",
        target_range="DataSlot",
        initiates_process_class=None,
        description="创建或更新跨会话待办交接单。",
    ),
    "frago.book.read": CliCommandSpec(
        command_path="frago.book.read",
        mutates_state=False,
        underlying_action_id=None,
        initiator_domain="AgentKernel | HumanPrincipal",
        target_range="BookTopicDocument",
        initiates_process_class=None,
        description="只读查阅内置行为准则与操作手册正文。",
    ),
    "frago.employee.invoke": CliCommandSpec(
        command_path="frago.employee.invoke",
        mutates_state=True,
        underlying_action_id="invoke_domain_employee",
        initiator_domain="HumanPrincipal | PrimarySchedulerRole | DomainEmployeeRole | RecipeModule",
        target_range="EmployeePostResource | DomainEmployeeRole",
        initiates_process_class="AgentSessionProcess",
        description="按岗位工牌调用领域固定员工回答或执行领地内任务（系统调用契约 invoke_domain_employee）。",
    ),
    "frago.employee.govern": CliCommandSpec(
        command_path="frago.employee.govern",
        mutates_state=True,
        underlying_action_id="govern_employee_domain_assets",
        initiator_domain="DomainEmployeeRole",
        target_range="KnowledgeDomain | RecipeModule | DataSlot | ScheduleRuleSpec",
        initiates_process_class="RecipeExecutionProcess",
        description="由领域固定员工维护所属领地内的知识域、配方、数据槽位与定时任务（系统调用契约 govern_employee_domain_assets）。",
    ),
    "frago.employee.discover": CliCommandSpec(
        command_path="frago.employee.discover",
        mutates_state=False,
        underlying_action_id=None,
        initiator_domain="HumanPrincipal | PrimarySchedulerRole | DomainEmployeeRole | RecipeModule | AgentKernel",
        target_range="EmployeePostResource",
        initiates_process_class=None,
        description="通过图谱反查哪位固定员工负责指定知识域、配方或数据槽位，只读不改变状态。",
    ),
}


class CliActionRegistry:
    """Registry that binds `frago` CLI commands to `CliCommandActionContract` and kinetic guards."""

    def __init__(
        self,
        *,
        registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
        introspector: OntologyIntrospector | None = None,
    ) -> None:
        self._registry = registry
        self._introspector = (
            introspector if introspector is not None else OntologyIntrospector()
        )
        self._commands: dict[str, CliCommandSpec] = dict(STANDARD_CLI_COMMANDS)

    def list_commands(self) -> list[CliCommandSpec]:
        return list(self._commands.values())

    def get_command_spec(self, command_path: str) -> CliCommandSpec:
        if command_path not in self._commands:
            raise KeyError(f"Unregistered CLI command_path: '{command_path}'.")
        return self._commands[command_path]

    def materialize_contract_entity(self, command_path: str) -> Contract:
        """Instantiate a `CliCommandActionContract` normative entity for `command_path`."""
        spec = self.get_command_spec(command_path)
        entity = self._registry.create(
            "CliCommandActionContract",
            norm_id=spec.command_path,
        )
        assert isinstance(entity, Contract)
        return entity


def build_state_mutation_contract(
    graph: OntologyGraph,
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `execute_state_mutating_operation` contract enforcing authorization & team rules."""
    insp = introspector if introspector is not None else OntologyIntrospector()
    teammate_cls = BUILTIN_DEFINED_CLASSES["VerifiedTeammateInstruction"]

    def _has_valid_authorization(args: Mapping[str, Any]) -> bool:
        auth = args.get("authorization_source")
        target_id = str(args.get("target_resource_id", ""))
        op_name = str(args.get("operation_name", ""))
        if not target_id or not op_name:
            return False

        # Case 1: HumanDecisionReceipt InformationEntity whose uri/content authorizes operation
        if isinstance(auth, InformationEntity) and auth.artifact_kind == "HumanDecisionReceipt":
            return True

        # Case 2: Explicit user command Event in current turn (NOT an unapproved teammate request)
        if isinstance(auth, Event) and auth.event_type == "user":
            if teammate_cls.matches(auth, graph):
                return bool(auth.payload.get("owner_approved", False))
            return bool(auth.payload.get("explicit_command", False))

        return False

    return insp.build_action_contract(
        "execute_state_mutating_operation",
        preconditions=(
            ConditionCheck(
                description="State-mutating operation requires current-turn explicit command or HumanDecisionReceipt (and owner approval for VerifiedTeammateInstruction).",
                predicate=_has_valid_authorization,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Red-line operations (secret leak, unrecoverable deletion, hook bypass) are unconditionally forbidden.",
                predicate=lambda args: str(args.get("operation_name", ""))
                not in {"leak_secret", "unrecoverable_delete", "bypass_hook"},
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Mutation receipt must record the exact target_resource_id.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and ctx["result"].get("target_resource_id")
                    == ctx.get("target_resource_id")
                ),
            ),
        ),
    )


def build_reply_channel_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `reply_to_inbound_channel` contract enforcing originating channel & secret redaction."""
    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "reply_to_inbound_channel",
        preconditions=(
            ConditionCheck(
                description="channel_id MUST match the target CommunicationChannel UID.",
                predicate=lambda args: (
                    isinstance(args.get("target"), Resource)
                    and args["target"].resource_kind == "CommunicationChannel"
                    and args["target"].ontological_id() == f"channel:{args.get('channel_id')}"
                ),
            ),
            ConditionCheck(
                description="inbound_message_id MUST carry the matching channel_id prefix.",
                predicate=lambda args: str(args.get("inbound_message_id", "")).startswith(
                    f"{args.get('channel_id')}:"
                ),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="reply_payload MUST NOT leak API keys or secrets.",
                predicate=lambda args: not bool(
                    _SECRET_LEAK_PATTERN.search(str(args.get("reply_payload", "")))
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Result MUST be a ChannelMessageEvent with event_type=='outbound_reply_delivered'.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Event)
                    and ctx["result"].event_type == "outbound_reply_delivered"
                ),
            ),
        ),
    )


def build_execute_recipe_mode_contract(
    graph: OntologyGraph,
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `execute_recipe_mode` contract enforcing zone access, shares handshake, and command grants."""
    insp = introspector if introspector is not None else OntologyIntrospector()
    trusted_owner_cls = BUILTIN_DEFINED_CLASSES["TrustedOwnerRequest"]

    def _caller_permitted_for_mode(args: Mapping[str, Any]) -> bool:
        initiator = args.get("initiator")
        target = args.get("target")
        mode_name = str(args.get("mode_name", ""))
        if not isinstance(target, Resource) or target.resource_kind != "RecipeModule":
            return False

        # AgentKernel or TrustedOwnerRequest can run any mode
        if isinstance(initiator, Actor) and initiator.actor_kind == "AgentKernel":
            return True
        if isinstance(initiator, Role) and trusted_owner_cls.matches(initiator, graph):
            return True

        # Non-owner CallerZoneRole may only invoke modes bearing export_readonly or action_triggerable capability
        caps = graph.query_targets(target.ontological_id(), "has_capability")
        return any(
            isinstance(c, Capability)
            and c.context_id in {f"mode:{mode_name}:export_readonly", f"mode:{mode_name}:action_triggerable"}
            for c in caps
        )

    return insp.build_action_contract(
        "execute_recipe_mode",
        preconditions=(
            ConditionCheck(
                description="caller_identity MUST be non-empty.",
                predicate=lambda args: bool(str(args.get("caller_identity", "")).strip()),
            ),
            ConditionCheck(
                description="Caller MUST be owner/AgentKernel OR mode_name MUST expose @export/@action capability.",
                predicate=_caller_permitted_for_mode,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Target MUST be a RecipeModule resource.",
                predicate=lambda args: (
                    isinstance(args.get("target"), Resource)
                    and args["target"].resource_kind == "RecipeModule"
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Execution result MUST report status in {'succeeded', 'failed'} and stay within bound data slot.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and ctx["result"].get("status") in {"succeeded", "failed"}
                    and not str(ctx["result"].get("data_slot_path", "")).startswith(
                        "~/.frago/recipes/"
                    )
                ),
            ),
        ),
    )


# ============================================================================
# Schedule Dispatch Runtime & Team Pairing Policy Runtime
# ============================================================================


@dataclass(frozen=True, kw_only=True)
class ScheduleDispatchDecision:
    """Routing decision for a `ScheduleRuleSpec` under `DirectExecutableSchedule` axioms."""

    schedule_spec: Specification
    zero_token_direct: bool
    route: str
    trigger_event: Event
    employee_post_id: str | None = None


class ScheduleDispatchRuntime:
    """Evaluates `ScheduleRuleSpec` via `DirectExecutableSchedule` to route zero-token, PA, or domain employee turns."""

    def __init__(
        self,
        *,
        registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
        graph: OntologyGraph | None = None,
    ) -> None:
        self._registry = registry
        self._graph = graph if graph is not None else OntologyGraph()
        self._direct_cls = BUILTIN_DEFINED_CLASSES["DirectExecutableSchedule"]

    @property
    def graph(self) -> OntologyGraph:
        return self._graph

    def dispatch(
        self,
        schedule_spec: Specification,
        *,
        trigger_type: str = "cron_fired",
    ) -> ScheduleDispatchDecision:
        """Classify `schedule_spec` and emit an immutable `ScheduledTriggerEvent`."""
        self._graph.register_entity(schedule_spec)
        is_direct = self._direct_cls.matches(schedule_spec, self._graph)
        employee_post_id: str | None = None
        if is_direct:
            route = "direct_executor"
        elif schedule_spec.norm_id.startswith("employee:"):
            route = "domain_employee"
            for dep in self._graph.query_targets(
                schedule_spec.ontological_id(), "depends_on_module"
            ):
                if getattr(dep, "domain_class_id", "") == "EmployeePostResource":
                    oid = dep.ontological_id()
                    employee_post_id = oid.removeprefix("post:")
                    break
        else:
            route = "primary_scheduler"

        payload: dict[str, Any] = {
            "route": route,
            "zero_token_direct": is_direct,
        }
        if employee_post_id:
            payload["employee_post_id"] = employee_post_id

        evt = self._registry.create(
            "ScheduledTriggerEvent",
            event_type=trigger_type,
            causal_source_id=schedule_spec.ontological_id(),
            payload=payload,
        )
        assert isinstance(evt, Event)
        self._graph.register_entity(evt)
        return ScheduleDispatchDecision(
            schedule_spec=schedule_spec,
            zero_token_direct=is_direct,
            route=route,
            trigger_event=evt,
            employee_post_id=employee_post_id,
        )


class TeamPolicyRuntime:
    """Evaluates incoming `SessionStepEvent` instructions under `VerifiedTeammateInstruction` and 3-tier policy."""

    RED_LINE_INTENTS: frozenset[str] = frozenset(
        {"leak_secret", "unrecoverable_delete", "bypass_hook"}
    )

    def __init__(self, graph: OntologyGraph) -> None:
        self._graph = graph
        self._teammate_cls = BUILTIN_DEFINED_CLASSES["VerifiedTeammateInstruction"]

    def evaluate_instruction(
        self,
        step_event: Event,
        *,
        intent_tier: str,
        read_only_policy: str = "do",
        change_policy: str = "ask",
    ) -> str:
        """Return `'do' | 'ask' | 'refuse'` for `step_event` based on `intent_tier` and team policy."""
        if intent_tier in self.RED_LINE_INTENTS or intent_tier == "red_line":
            return "refuse"

        is_teammate = self._teammate_cls.matches(step_event, self._graph)
        if not is_teammate:
            text = str(step_event.payload.get("text", ""))
            if text.startswith("【frago team】"):
                # Unverified spoofed teammate prefix MUST be unconditionally refused
                return "refuse"
            return "do" if intent_tier == "read_only" else "ask"

        if intent_tier == "read_only":
            return read_only_policy if read_only_policy in {"do", "ask"} else "ask"
        if intent_tier == "change":
            return change_policy if change_policy in {"do", "ask", "refuse"} else "ask"
        return "refuse"


# ============================================================================
# Mainline 4: Domain Employee Ontology Runtime (`invoke` & `govern` contracts)
# ============================================================================


def _find_active_employee_role_in_graph(
    graph: OntologyGraph,
    member_post_id: str,
) -> Role | None:
    """Return the active `DomainEmployeeRole` bound to `post:<member_post_id>` if linked to an `AgentKernel`."""
    post_uid = f"post:{member_post_id}"
    if graph.get_entity(post_uid) is None:
        return None
    for entity in graph.entities():
        if (
            isinstance(entity, Role)
            and entity.dependent_type == "DomainEmployeeRole"
            and entity.context_id == post_uid
        ):
            kernels = graph.query_sources(entity.ontological_id(), "plays_role")
            if any(isinstance(k, Actor) for k in kernels):
                return entity
    return None


def _is_asset_in_employee_territory(
    graph: OntologyGraph,
    member_post_id: str,
    asset_id: str,
) -> bool:
    """Return True if `asset_id` is governed by `post:<member_post_id>` or its `DomainEmployeeRole`."""
    post_uid = f"post:{member_post_id}"
    governed_ids = {
        e.ontological_id() for e in graph.query_targets(post_uid, "depends_on_module")
    }
    role = _find_active_employee_role_in_graph(graph, member_post_id)
    if role is not None:
        governed_ids.update(
            e.ontological_id()
            for e in graph.query_targets(role.ontological_id(), "governed_by")
        )
    if asset_id in governed_ids:
        return True
    # Also accept bare name if it resolves to domain:<id>, recipe:<id>, slot:<id>, or schedule:*:<id>@1.0.0
    for candidate in (
        f"domain:{asset_id}",
        f"recipe:{asset_id}",
        f"slot:{asset_id}",
        f"{asset_id}@1.0.0",
        f"schedule:{asset_id}@1.0.0",
        f"agent_prompt:{asset_id}@1.0.0",
        f"command:{asset_id}@1.0.0",
    ):
        if candidate in governed_ids:
            return True
    return False


def _is_valid_human_receipt(entity: object) -> bool:
    return (
        isinstance(entity, InformationEntity)
        and entity.artifact_kind == "HumanDecisionReceipt"
    )


def build_invoke_domain_employee_contract(
    graph: OntologyGraph,
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `invoke_domain_employee` kinetic contract with Ring 3 territory & role checks."""
    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "invoke_domain_employee",
        preconditions=(
            ConditionCheck(
                description="Target EmployeePostResource MUST exist and bind an active AgentKernel via DomainEmployeeRole.",
                predicate=lambda args: (
                    _find_active_employee_role_in_graph(
                        graph, str(args.get("member_post_id", ""))
                    )
                    is not None
                ),
            ),
            ConditionCheck(
                description="query_or_task MUST be non-empty and fall within the KnowledgeDomain or RecipeModule scope declared by EmployeePostResource.",
                predicate=lambda args: (
                    bool(str(args.get("query_or_task", "")).strip())
                    and (
                        args.get("requested_asset_id") is None
                        or _is_asset_in_employee_territory(
                            graph,
                            str(args.get("member_post_id", "")),
                            str(args.get("requested_asset_id", "")),
                        )
                    )
                ),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="DomainEmployeeRole NEVER impersonates HumanPrincipal to issue HumanDecisionReceipt.",
                predicate=lambda args: (
                    not str(args.get("query_or_task", "")).strip().startswith("【answer】")
                    and not bool(args.get("forged_human_receipt", False))
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns structured domain answer or execution receipt without polluting caller session context.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and ctx["result"].get("status") in {"ok", "needs_input", "delegated"}
                    and bool(ctx["result"].get("session_id"))
                    and ctx["result"].get("caller_context_id")
                    == ctx.get("caller_context_id")
                    and not bool(ctx["result"].get("issued_human_decision_receipt", False))
                ),
            ),
        ),
    )


def build_govern_employee_domain_assets_contract(
    graph: OntologyGraph,
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `govern_employee_domain_assets` kinetic contract with territory boundary checks."""
    insp = introspector if introspector is not None else OntologyIntrospector()
    allowed_ops = frozenset(
        {
            "refresh_data",
            "curate_knowledge",
            "update_recipe",
            "self_alarm",
            "irreversible_delete",
        }
    )
    return insp.build_action_contract(
        "govern_employee_domain_assets",
        preconditions=(
            ConditionCheck(
                description="Initiator MUST be the active DomainEmployeeRole bound to EmployeePostResource(member_post_id).",
                predicate=lambda args: (
                    isinstance(args.get("initiator"), Role)
                    and args["initiator"].dependent_type == "DomainEmployeeRole"
                    and args["initiator"].context_id
                    == f"post:{args.get('member_post_id', '')}"
                ),
            ),
            ConditionCheck(
                description="target_asset_id MUST be registered inside the territory scope of EmployeePostResource(member_post_id), or authorized by a HumanDecisionReceipt.",
                predicate=lambda args: (
                    _is_asset_in_employee_territory(
                        graph,
                        str(args.get("member_post_id", "")),
                        str(args.get("target_asset_id", "")),
                    )
                    or _is_valid_human_receipt(args.get("authorization_source"))
                ),
            ),
            ConditionCheck(
                description="If governance_op performs irreversible_delete, a HumanDecisionReceipt from HumanPrincipal is required.",
                predicate=lambda args: (
                    str(args.get("governance_op", "")) != "irreversible_delete"
                    or _is_valid_human_receipt(args.get("authorization_source"))
                ),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Autonomous territory maintenance op MUST be recognized and never inline secret keys.",
                predicate=lambda args: (
                    str(args.get("governance_op", "")) in allowed_ops
                    and not bool(
                        _SECRET_LEAK_PATTERN.search(str(args.get("target_asset_id", "")))
                    )
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Target KnowledgeDomain, RecipeModule, DataSlot, or ScheduleRuleSpec is updated with status=='governed'.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and ctx["result"].get("status") == "governed"
                    and ctx["result"].get("member_post_id") == ctx.get("member_post_id")
                    and ctx["result"].get("target_asset_id") == ctx.get("target_asset_id")
                ),
            ),
        ),
    )


class DomainEmployeeRuntime:
    """Ontology runtime for discovering, invoking, and governing `EmployeePostResource` & `DomainEmployeeRole`."""

    def __init__(
        self,
        *,
        graph: OntologyGraph | None = None,
        registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
        introspector: OntologyIntrospector | None = None,
    ) -> None:
        self._graph = graph if graph is not None else OntologyGraph()
        self._registry = registry
        self._introspector = (
            introspector if introspector is not None else OntologyIntrospector()
        )
        self._invoke_contract = build_invoke_domain_employee_contract(
            self._graph, self._introspector
        )
        self._govern_contract = build_govern_employee_domain_assets_contract(
            self._graph, self._introspector
        )

    @property
    def graph(self) -> OntologyGraph:
        return self._graph

    @property
    def invoke_contract(self) -> OntologicalActionContract:
        return self._invoke_contract

    @property
    def govern_contract(self) -> OntologicalActionContract:
        return self._govern_contract

    def find_employee_role(self, member_post_id: str) -> Role | None:
        """Return the active `DomainEmployeeRole` bound to `post:<member_post_id>`."""
        return _find_active_employee_role_in_graph(self._graph, member_post_id)

    def discover_posts_for_asset(self, asset_id: str) -> list[Resource]:
        """Discover all `EmployeePostResource` nodes in the graph whose territory includes `asset_id`."""
        matched: list[Resource] = []
        for entity in self._graph.entities():
            if (
                isinstance(entity, Resource)
                and entity.resource_kind == "EmployeePostResource"
            ):
                uid = entity.ontological_id()
                post_id = uid.split("post:", 1)[1] if uid.startswith("post:") else uid
                if _is_asset_in_employee_territory(self._graph, post_id, asset_id):
                    matched.append(entity)
        return matched

    def invoke_employee(
        self,
        initiator: OntologyEntity,
        *,
        member_post_id: str,
        query_or_task: str,
        caller_context_id: str,
        requested_asset_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Invoke a domain employee under the `invoke_domain_employee` kinetic contract."""
        post_uid = f"post:{member_post_id}"
        existing_entity = self._graph.get_entity(post_uid)
        if existing_entity is not None and isinstance(existing_entity, Resource):
            target_entity: Resource = existing_entity
        else:
            # Unregistered placeholder so Ring 2 passes and Ring 3 precondition reports missing post
            created_entity = self._registry.create("EmployeePostResource", uid=post_uid)
            assert isinstance(created_entity, Resource)
            target_entity = created_entity

        @ontological_action(self._invoke_contract)
        def _run_invoke(
            initiator: OntologyEntity,
            target: Resource,
            *,
            member_post_id: str,
            query_or_task: str,
            caller_context_id: str,
            requested_asset_id: str | None = None,
        ) -> dict[str, Any]:
            role = _find_active_employee_role_in_graph(self._graph, member_post_id)
            assert role is not None
            resolved_session_id = session_id or f"emp-{member_post_id}-{hashlib.sha256(f'{caller_context_id}:{query_or_task}'.encode()).hexdigest()[:8]}"
            sess_proc = self._registry.create(
                "AgentSessionProcess",
                process_uid=f"session:{resolved_session_id}",
                state="running",
            )
            assert isinstance(sess_proc, Process)
            transcript = self._registry.create(
                "SessionTranscriptArtifact",
                artifact_uri=f"~/.frago/sessions/employee/{resolved_session_id}/raw.jsonl",
                content=f"{member_post_id}:{caller_context_id}:{query_or_task}",
            )
            assert isinstance(transcript, InformationEntity)
            step_evt = self._registry.create(
                "SessionStepEvent",
                event_type="employee_invocation",
                causal_source_id=sess_proc.ontological_id(),
                payload={
                    "member_post_id": member_post_id,
                    "caller_context_id": caller_context_id,
                    "query_or_task": query_or_task,
                },
            )
            assert isinstance(step_evt, Event)
            self._graph.link(role, "initiates", sess_proc)
            self._graph.link(sess_proc, "produces", transcript)
            self._graph.link(sess_proc, "emits", step_evt)

            governed_targets = [
                e.ontological_id()
                for e in self._graph.query_targets(target.ontological_id(), "depends_on_module")
            ]
            return {
                "status": "ok",
                "initiator_id": initiator.ontological_id(),
                "member_post_id": member_post_id,
                "post_id": target.ontological_id(),
                "role_id": role.ontological_id(),
                "kernel_id": role.bearer_id,
                "session_id": resolved_session_id,
                "caller_context_id": caller_context_id,
                "requested_asset_id": requested_asset_id,
                "governed_assets": governed_targets,
                "answer_summary": f"[{member_post_id}] processed task under {role.bearer_id}: {query_or_task}",
            }

        return _run_invoke(
            initiator,
            target_entity,
            member_post_id=member_post_id,
            query_or_task=query_or_task,
            caller_context_id=caller_context_id,
            requested_asset_id=requested_asset_id,
        )

    def govern_asset(
        self,
        initiator: OntologyEntity,
        target: OntologyEntity,
        *,
        member_post_id: str,
        asset_kind: str,
        target_asset_id: str,
        governance_op: str,
        authorization_source: OntologyEntity | None = None,
    ) -> dict[str, Any]:
        """Execute territory asset maintenance under the `govern_employee_domain_assets` kinetic contract."""

        @ontological_action(self._govern_contract)
        def _run_govern(
            initiator: OntologyEntity,
            target: OntologyEntity,
            *,
            member_post_id: str,
            asset_kind: str,
            target_asset_id: str,
            governance_op: str,
            authorization_source: OntologyEntity | None = None,
        ) -> dict[str, Any]:
            proc_uid = f"gov:{member_post_id}:{governance_op}:{hashlib.sha256(target_asset_id.encode()).hexdigest()[:8]}"
            gov_proc = self._registry.create(
                "RecipeExecutionProcess",
                process_uid=proc_uid,
                state="succeeded",
            )
            assert isinstance(gov_proc, Process)
            if isinstance(initiator, Role):
                self._graph.link(initiator, "initiates", gov_proc)
            if isinstance(target, Resource):
                self._graph.link(gov_proc, "mutates", target)
            if asset_kind == "knowledge_domain":
                entry = self._registry.create(
                    "DefKnowledgeEntry",
                    artifact_uri=f"def://{target_asset_id}/{governance_op}",
                    content=f"{member_post_id}:{governance_op}:{target_asset_id}",
                )
                assert isinstance(entry, InformationEntity)
                self._graph.link(gov_proc, "produces", entry)
            return {
                "status": "governed",
                "member_post_id": member_post_id,
                "asset_kind": asset_kind,
                "target_asset_id": target_asset_id,
                "governance_op": governance_op,
                "process_id": gov_proc.ontological_id(),
                "authorized_by": (
                    authorization_source.ontological_id()
                    if authorization_source is not None
                    else None
                ),
            }

        return _run_govern(
            initiator,
            target,
            member_post_id=member_post_id,
            asset_kind=asset_kind,
            target_asset_id=target_asset_id,
            governance_op=governance_op,
            authorization_source=authorization_source,
        )


# ============================================================================
# Mainline 5: Async Callback Delivery Action Contracts (Gate 3)
# ============================================================================


def _persisted_delivery_state(args: Mapping[str, Any]) -> str | None:
    """取调用方注入的持久态（``prior_delivery_state``），拿不到就回 None。

    这一格从前是本层自己去 ``~/.frago/sessions/async_dispatches/<job_id>.json`` 读盘
    拼出来的：落点一变，本体层与业务层的两份路径表达就会不同步，而本体层本该只认入参、
    不认业务落点。现在由调用方（``session/async_dispatch.py``）先 ``load_dispatch_job``
    读出持久态再注入。**调用方不注入 = 这一格判据不成立**，动作被拒；绝不回退到读盘，
    否则「本体层零侵入」这条隔离纪律就名存实亡。
    """
    raw = args.get("prior_delivery_state")
    if raw is None:
        return None
    state = str(raw).strip()
    return state or None


def build_record_callback_delivery_outcome_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `record_callback_delivery_outcome` contract with Ring 3 state transition checks."""
    from frago.ontology.projectors import (
        CALLBACK_DELIVERY_FAILURE_KINDS,
        CALLBACK_DELIVERY_STATES,
        is_legal_callback_delivery_transition,
    )

    def _valid_failure_kind(args: Mapping[str, Any]) -> bool:
        raw = args.get("failure_kind")
        if raw is None:
            return True
        norm = str(raw).strip().lower()
        return not norm or norm in CALLBACK_DELIVERY_FAILURE_KINDS

    def _controlled_recovery_guard(args: Mapping[str, Any]) -> bool:
        state = _persisted_delivery_state(args)
        if state != "failed":
            return True
        if args.get("to_state") != "queued":
            return False
        reason = str(args.get("reason") or "").strip()
        failure_kind = str(args.get("failure_kind") or "").strip().lower()
        return bool(reason) and failure_kind != "permanent"

    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "record_callback_delivery_outcome",
        preconditions=(
            ConditionCheck(
                description="job_id MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("job_id", "")).strip()),
            ),
            ConditionCheck(
                description="from_state and to_state MUST both be CallbackDeliveryState allowed values.",
                predicate=lambda args: (
                    args.get("from_state") in CALLBACK_DELIVERY_STATES
                    and args.get("to_state") in CALLBACK_DELIVERY_STATES
                ),
            ),
            ConditionCheck(
                description="(from_state, to_state) MUST be a legal edge: queued→delivering, delivering→delivered, delivering→queued, delivering→failed, queued→failed, or controlled recovery failed→queued.",
                predicate=lambda args: is_legal_callback_delivery_transition(
                    str(args.get("from_state", "")), str(args.get("to_state", ""))
                ),
            ),
            ConditionCheck(
                description="Caller MUST inject prior_delivery_state read from the persisted dispatch job; it MUST match from_state and MUST NOT be terminal (delivered).",
                predicate=lambda args: (
                    (state := _persisted_delivery_state(args)) is not None
                    and state != "delivered"
                    and state == args.get("from_state")
                ),
            ),
            ConditionCheck(
                description="Controlled recovery failed→queued REQUIRES a non-empty reason and failure_kind != 'permanent'.",
                predicate=_controlled_recovery_guard,
            ),
            ConditionCheck(
                description="When failure_kind is provided (non-empty), it MUST be one of {'transient', 'permanent'}.",
                predicate=_valid_failure_kind,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Once delivered, a CallbackDeliveryProcess NEVER transitions out.",
                predicate=lambda args: str(args.get("from_state", "")) != "delivered",
            ),
            ConditionCheck(
                description="A CallbackDeliveryProcess NEVER reaches delivered without passing through delivering.",
                predicate=lambda args: not (
                    str(args.get("to_state", "")) == "delivered"
                    and str(args.get("from_state", "")) != "delivering"
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="CallbackDeliveryProcess exhibits CallbackDeliveryState == to_state.",
                predicate=lambda ctx: ctx.get("result") == ctx.get("to_state"),
            ),
        ),
    )


def build_finalize_dispatch_job_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `finalize_dispatch_job` contract enforcing worker/delivery subordination rules."""
    from frago.ontology.projectors import CALLBACK_DELIVERY_STATES

    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "finalize_dispatch_job",
        preconditions=(
            ConditionCheck(
                description="job_id MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("job_id", "")).strip()),
            ),
            ConditionCheck(
                description="job_status MUST be one of {'completed', 'failed'}.",
                predicate=lambda args: args.get("job_status") in {"completed", "failed"},
            ),
            ConditionCheck(
                description="delivery_state MUST be one of CallbackDeliveryState allowed values.",
                predicate=lambda args: args.get("delivery_state") in CALLBACK_DELIVERY_STATES,
            ),
            ConditionCheck(
                description="Caller MUST inject prior_delivery_state read from the persisted dispatch job; it MUST match delivery_state.",
                predicate=lambda args: (
                    (state := _persisted_delivery_state(args)) is not None
                    and state == args.get("delivery_state")
                ),
            ),
            ConditionCheck(
                description="job_status == 'completed' REQUIRES delivery_state == 'delivered' AND exit_code == 0.",
                predicate=lambda args: not (
                    args.get("job_status") == "completed"
                    and not (args.get("delivery_state") == "delivered" and args.get("exit_code") == 0)
                ),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="A dispatch job is NEVER recorded as completed while its CallbackDeliveryProcess is not delivered.",
                predicate=lambda args: not (
                    args.get("job_status") == "completed" and args.get("delivery_state") != "delivered"
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="The dispatch job status matches job_status.",
                predicate=lambda ctx: ctx.get("result") == ctx.get("job_status"),
            ),
        ),
    )


def build_claim_callback_inbox_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `claim_callback_inbox` contract enforcing physical separation, three-tier priority, and atomic claim."""
    from frago.ontology.projectors import CALLBACK_DELIVERY_CHANNELS

    insp = introspector if introspector is not None else OntologyIntrospector()

    def _valid_job_ids(args: Mapping[str, Any]) -> bool:
        raw_ids = args.get("job_ids")
        if not isinstance(raw_ids, (list, tuple)) or not raw_ids:
            return False
        cleaned = [str(j).strip() for j in raw_ids]
        return all(bool(j) for j in cleaned) and len(set(cleaned)) == len(cleaned)

    def _all_queued(args: Mapping[str, Any]) -> bool:
        if not _valid_job_ids(args):
            return False
        prior_states = args.get("prior_states")
        if not isinstance(prior_states, Mapping):
            return False
        for jid in args["job_ids"]:
            if str(prior_states.get(str(jid).strip(), "")).strip() != "queued":
                return False
        return True

    def _idle_priority_clear(args: Mapping[str, Any]) -> bool:
        if args.get("delivery_channel") != "idle_batch":
            return True
        if args.get("has_human_next_task") is not False:
            return False
        if args.get("blocked_by_card") is not False:
            return False
        return args.get("is_session_busy") is False

    return insp.build_action_contract(
        "claim_callback_inbox",
        preconditions=(
            ConditionCheck(
                description="caller_session_id MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("caller_session_id", "")).strip()),
            ),
            ConditionCheck(
                description="delivery_channel MUST be one of {'idle_batch', 'hook_piggyback'}.",
                predicate=lambda args: args.get("delivery_channel") in CALLBACK_DELIVERY_CHANNELS,
            ),
            ConditionCheck(
                description="job_ids MUST be a non-empty list of unique non-empty job_id strings.",
                predicate=_valid_job_ids,
            ),
            ConditionCheck(
                description="Every claimed job_id MUST currently have persisted prior_delivery_state == 'queued'.",
                predicate=_all_queued,
            ),
            ConditionCheck(
                description="idle_batch MUST satisfy Tier 1 > Tier 2 > Tier 3 gates: has_human_next_task is False, blocked_by_card is False, and is_session_busy is False.",
                predicate=_idle_priority_clear,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="CallbackDeliveryProcess is physically separated from Next Task and MUST NEVER be enqueued to workbench-queue.json.",
                predicate=lambda args: not bool(args.get("enqueue_to_next_task")),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returned claimed job_ids match the requested job_ids transitioned to delivering.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), (list, tuple))
                    and list(ctx["result"]) == [str(j).strip() for j in ctx.get("job_ids", ())]
                ),
            ),
        ),
    )


def compute_callback_wait_disposition(
    blocked_reason: str | None,
    *,
    caller_reachable: bool = True,
) -> str:
    """Normalize runtime blocking reasons into the 6-state `CallbackWaitDisposition` enum."""
    from frago.ontology.projectors import CALLBACK_WAIT_DISPOSITIONS

    if not caller_reachable:
        return "caller_unreachable"
    raw = str(blocked_reason or "").strip().lower()
    if not raw:
        return "eligible"
    if raw == "injecting":
        return "session_busy"
    if raw in CALLBACK_WAIT_DISPOSITIONS:
        return raw
    if raw == "invalid_session":
        return "caller_unreachable"
    return "session_busy"


def _parse_utc_epoch_seconds(value: str | None) -> float | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def compute_callback_delivery_metrics(
    *,
    worker_finished_at: str | None,
    first_eligible_at: str | None,
    delivered_at: str | None,
    delivery_channel: str | None = None,
    wait_disposition: str | None = None,
    prior_wait_disposition: str | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Separate `legitimate_wait_s` from `true_dispatch_latency_s` (and `end_to_end_s`).

    - When `first_eligible_at` is recorded:
      - `legitimate_wait_s = max(0, first_eligible_at - worker_finished_at)`
      - `true_dispatch_latency_s = max(0, (delivered_at or now) - first_eligible_at)`
    - When `first_eligible_at` is None and already `delivered_at` (e.g., early `hook_piggyback`):
      - `legitimate_wait_s = max(0, delivered_at - worker_finished_at)`
      - `true_dispatch_latency_s = 0.0`
    - When `first_eligible_at` is None and still in flight:
      - `legitimate_wait_s = max(0, now - worker_finished_at)`
      - `true_dispatch_latency_s = None`
    """
    wait_bucket = (
        str(wait_disposition or "").strip().lower()
        or str(prior_wait_disposition or "").strip().lower()
        or None
    )
    wf_s = _parse_utc_epoch_seconds(worker_finished_at)
    if wf_s is None:
        return {
            "end_to_end_s": None,
            "legitimate_wait_s": None,
            "true_dispatch_latency_s": None,
            "wait_bucket": wait_bucket,
            "delivery_channel": delivery_channel,
        }

    now_s = float(now_ts) if now_ts is not None else time.time()
    deliv_s = _parse_utc_epoch_seconds(delivered_at)
    elig_s = _parse_utc_epoch_seconds(first_eligible_at)

    ref_end_s = deliv_s if deliv_s is not None else now_s
    end_to_end_s = max(0.0, ref_end_s - wf_s)

    if elig_s is not None:
        legitimate_wait_s = max(0.0, elig_s - wf_s)
        true_dispatch_latency_s: float | None = max(0.0, ref_end_s - elig_s)
    elif deliv_s is not None:
        legitimate_wait_s = max(0.0, deliv_s - wf_s)
        true_dispatch_latency_s = 0.0
    else:
        legitimate_wait_s = max(0.0, now_s - wf_s)
        true_dispatch_latency_s = None

    return {
        "end_to_end_s": end_to_end_s,
        "legitimate_wait_s": legitimate_wait_s,
        "true_dispatch_latency_s": true_dispatch_latency_s,
        "wait_bucket": wait_bucket,
        "delivery_channel": delivery_channel,
    }


def build_reap_orphan_dispatch_job_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `reap_orphan_dispatch_job` contract enforcing 5 hard orphan-reap guardrails."""
    from frago.ontology.projectors import (
        CALLBACK_DELIVERY_STATES,
        CALLBACK_LEGITIMATE_WAIT_DISPOSITIONS,
        CALLBACK_ORPHAN_DELIVERING_UNREACHABLE_GRACE_S,
        CALLBACK_ORPHAN_DELIVERING_WATCHER_DEAD_GRACE_S,
        CALLBACK_ORPHAN_MIN_UNREACHABLE_SCANS,
        CALLBACK_ORPHAN_REAP_REASONS,
        CALLBACK_ORPHAN_REAP_TRIGGERS,
        CALLBACK_ORPHAN_RUNNING_GRACE_S,
    )

    terminal_job_statuses = frozenset({"completed", "failed", "superseded", "cancelled"})

    def _norm_str(val: Any) -> str:
        return str(val or "").strip()

    def _norm_lower(val: Any) -> str:
        return str(val or "").strip().lower()

    def _as_float(val: Any) -> float | None:
        if val is None or isinstance(val, bool):
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    def _as_int(val: Any) -> int | None:
        if val is None or isinstance(val, bool):
            return None
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    def _not_terminal_or_delivered(args: Mapping[str, Any]) -> bool:
        p_ds = _norm_lower(args.get("prior_delivery_state"))
        p_st = _norm_lower(args.get("prior_job_status"))
        if not p_ds or p_ds not in CALLBACK_DELIVERY_STATES:
            return False
        if p_ds == "delivered":
            return False
        return bool(p_st and p_st not in terminal_job_statuses)

    def _not_legitimate_wait_disposition(args: Mapping[str, Any]) -> bool:
        if _norm_str(args.get("reap_reason")) == "orphan_delivering_watcher_dead":
            # Extended Type B (delivering + dead watcher + >=4h stall + safe redelivery attempted)
            # is explicitly guarded by _type_b_delivering_watcher_dead_ok.
            return True
        p_wd = _norm_lower(args.get("prior_wait_disposition"))
        return not (p_wd and p_wd in CALLBACK_LEGITIMATE_WAIT_DISPOSITIONS)

    def _type_a_watcher_dead_ok(args: Mapping[str, Any]) -> bool:
        if _norm_str(args.get("reap_reason")) != "orphan_watcher_dead":
            return True
        if _norm_lower(args.get("prior_job_status")) not in {"pending", "running"}:
            return False
        if args.get("watcher_alive") is not False:
            return False
        if args.get("target_session_alive") is not False:
            return False
        grace = _as_float(args.get("grace_s"))
        upd_s = _as_float(args.get("elapsed_since_update_s"))
        cre_s = _as_float(args.get("elapsed_since_create_s"))
        if grace is None or upd_s is None or cre_s is None:
            return False
        if grace < CALLBACK_ORPHAN_RUNNING_GRACE_S:
            return False
        return upd_s >= grace and cre_s >= grace

    def _type_b_caller_unreachable_ok(args: Mapping[str, Any]) -> bool:
        if _norm_str(args.get("reap_reason")) != "orphan_caller_unreachable":
            return True
        if _norm_lower(args.get("prior_job_status")) != "delivering":
            return False
        if _norm_lower(args.get("prior_delivery_state")) != "queued":
            return False
        if _norm_lower(args.get("prior_wait_disposition")) != "caller_unreachable":
            return False
        if args.get("caller_alive") is not False:
            return False
        if args.get("caller_permanently_gone") is not True:
            return False
        grace = _as_float(args.get("grace_s"))
        unreach_s = _as_float(args.get("elapsed_unreachable_s"))
        scans = _as_int(args.get("consecutive_unreachable_scans"))
        if grace is None or unreach_s is None or scans is None:
            return False
        if grace < CALLBACK_ORPHAN_DELIVERING_UNREACHABLE_GRACE_S:
            return False
        return unreach_s >= grace and scans >= CALLBACK_ORPHAN_MIN_UNREACHABLE_SCANS

    def _type_b_delivering_watcher_dead_ok(args: Mapping[str, Any]) -> bool:
        if _norm_str(args.get("reap_reason")) != "orphan_delivering_watcher_dead":
            return True
        if _norm_lower(args.get("prior_job_status")) != "delivering":
            return False
        if _norm_lower(args.get("prior_delivery_state")) != "queued":
            return False
        if args.get("watcher_alive") is not False:
            return False
        if args.get("redelivery_attempted") is not True:
            return False
        grace = _as_float(args.get("grace_s"))
        upd_s = _as_float(args.get("elapsed_since_update_s"))
        if grace is None or upd_s is None:
            return False
        if grace < CALLBACK_ORPHAN_DELIVERING_WATCHER_DEAD_GRACE_S:
            return False
        return upd_s >= grace

    def _postcondition_audit_ok(ctx: Mapping[str, Any]) -> bool:
        res = ctx.get("result")
        if not isinstance(res, Mapping):
            return False
        required_keys = (
            "reaped_at",
            "reap_reason",
            "reap_trigger",
            "prior_job_status",
            "prior_delivery_state",
            "prior_wait_disposition",
            "elapsed_since_update_s",
            "grace_s",
            "failure_kind",
        )
        if any(k not in res for k in required_keys):
            return False
        return (
            res.get("status") == "failed"
            and res.get("delivery_state") == "failed"
            and res.get("failure_kind") == "permanent"
            and bool(str(res.get("reaped_at") or "").strip())
            and res.get("reap_reason") == ctx.get("reap_reason")
            and res.get("reap_trigger") == ctx.get("reap_trigger")
        )

    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "reap_orphan_dispatch_job",
        preconditions=(
            ConditionCheck(
                description="job_id MUST be a non-empty string.",
                predicate=lambda args: bool(_norm_str(args.get("job_id"))),
            ),
            ConditionCheck(
                description="reap_reason MUST be one of {'orphan_watcher_dead', 'orphan_caller_unreachable'}.",
                predicate=lambda args: _norm_str(args.get("reap_reason")) in CALLBACK_ORPHAN_REAP_REASONS,
            ),
            ConditionCheck(
                description="reap_trigger MUST be a valid trigger string.",
                predicate=lambda args: _norm_str(args.get("reap_trigger")) in CALLBACK_ORPHAN_REAP_TRIGGERS,
            ),
            ConditionCheck(
                description="prior_delivery_state MUST NOT be 'delivered' and prior_job_status MUST NOT be terminal.",
                predicate=_not_terminal_or_delivered,
            ),
            ConditionCheck(
                description="prior_wait_disposition MUST NOT be any legitimate waiting state (blocked_by_card, human_queue_pending, session_busy, not_stopped, eligible).",
                predicate=_not_legitimate_wait_disposition,
            ),
            ConditionCheck(
                description="Type A (orphan_watcher_dead) requires pending/running, watcher_alive=False, target_session_alive=False, and elapsed update/create >= grace_s >= 300.",
                predicate=_type_a_watcher_dead_ok,
            ),
            ConditionCheck(
                description="Type B (orphan_caller_unreachable) requires delivering+queued, wait_disposition='caller_unreachable', caller_alive=False, caller_permanently_gone=True, elapsed_unreachable_s >= grace_s >= 1800, and consecutive_unreachable_scans >= 2.",
                predicate=_type_b_caller_unreachable_ok,
            ),
            ConditionCheck(
                description="Extended Type B (orphan_delivering_watcher_dead) requires delivering+queued, watcher_alive=False, redelivery_attempted=True, and elapsed_since_update_s >= grace_s >= 14400.",
                predicate=_type_b_delivering_watcher_dead_ok,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Once delivered, a CallbackDeliveryProcess NEVER transitions out and is NEVER overwritten by orphan reaping.",
                predicate=lambda args: _norm_lower(args.get("prior_delivery_state")) != "delivered",
            ),
            ConditionCheck(
                description="A callback in blocked_by_card or any legitimate waiting disposition is NEVER reaped.",
                predicate=_not_legitimate_wait_disposition,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Reaped job transitions to failed/failed with failure_kind='permanent' and all 9 audit fields persisted.",
                predicate=_postcondition_audit_ok,
            ),
        ),
    )


# ============================================================================
# Unified Decision Inbox Action Contracts (Gate 3)
# ============================================================================


class DecisionInboxStateEnum(StrEnum):
    """Allowed values of `DecisionInboxState`."""

    PENDING = "pending"
    SNOOZED = "snoozed"
    RESOLVED = "resolved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    SUPERSEDED = "superseded"


DECISION_INBOX_ALLOWED_ACTION_TYPES: frozenset[str] = frozenset(
    {"single-choice", "multi-choice", "binary", "text-answer", "choice-and-text"}
)
DECISION_INBOX_ALLOWED_RISKS: frozenset[str] = frozenset({"low", "medium", "high"})


def _persisted_inbox_state(args: Mapping[str, Any]) -> str | None:
    raw = args.get("prior_inbox_state")
    if raw is None:
        return None
    state = str(raw).strip()
    return state or None


def build_propose_decision_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `propose_decision` contract enforcing Gate 3 invariants on `DecisionInboxItem`."""
    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "propose_decision",
        preconditions=(
            ConditionCheck(
                description="dedup_key and title MUST be non-empty strings.",
                predicate=lambda args: (
                    bool(str(args.get("dedup_key", "")).strip())
                    and bool(str(args.get("title", "")).strip())
                ),
            ),
            ConditionCheck(
                description="action_type MUST be one of {'single-choice', 'multi-choice', 'binary', 'text-answer', 'choice-and-text'}.",
                predicate=lambda args: (
                    str(args.get("action_type", "")) in DECISION_INBOX_ALLOWED_ACTION_TYPES
                ),
            ),
            ConditionCheck(
                description="risk MUST be one of {'low', 'medium', 'high'}.",
                predicate=lambda args: (
                    str(args.get("risk", "")) in DECISION_INBOX_ALLOWED_RISKS
                ),
            ),
            ConditionCheck(
                description="ttl_hours MUST be > 0.",
                predicate=lambda args: (
                    isinstance(args.get("ttl_hours"), (int, float))
                    and float(args["ttl_hours"]) > 0.0
                ),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Proposal title and dedup_key MUST never inline secret tokens.",
                predicate=lambda args: not (
                    _SECRET_LEAK_PATTERN.search(str(args.get("title", "")))
                    or _SECRET_LEAK_PATTERN.search(str(args.get("dedup_key", "")))
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns a DecisionInboxItem dictionary with status in {'pending', 'snoozed'} and expires_at > created_at.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and ctx["result"].get("status") in {"pending", "snoozed"}
                    and float(ctx["result"].get("expires_at", 0.0))
                    > float(ctx["result"].get("created_at", 0.0))
                ),
            ),
        ),
    )


def build_transition_decision_inbox_item_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `transition_decision_inbox_item` contract enforcing `DecisionInboxState` edges."""
    from frago.ontology.projectors import (
        DECISION_INBOX_STATES,
        DECISION_INBOX_TERMINAL_STATES,
        is_legal_decision_inbox_transition,
    )

    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "transition_decision_inbox_item",
        preconditions=(
            ConditionCheck(
                description="proposal_id MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("proposal_id", "")).strip()),
            ),
            ConditionCheck(
                description="from_state and to_state MUST both be DecisionInboxState allowed values.",
                predicate=lambda args: (
                    args.get("from_state") in DECISION_INBOX_STATES
                    and args.get("to_state") in DECISION_INBOX_STATES
                ),
            ),
            ConditionCheck(
                description="(from_state, to_state) MUST be a legal edge in DECISION_INBOX_TRANSITIONS.",
                predicate=lambda args: is_legal_decision_inbox_transition(
                    str(args.get("from_state", "")),
                    str(args.get("to_state", "")),
                ),
            ),
            ConditionCheck(
                description="Caller MUST inject prior_inbox_state read from persisted store; it MUST match from_state and not be terminal.",
                predicate=lambda args: (
                    (state := _persisted_inbox_state(args)) is not None
                    and state not in DECISION_INBOX_TERMINAL_STATES
                    and state == args.get("from_state")
                ),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Terminal states (resolved, rejected, expired, superseded) NEVER transition out.",
                predicate=lambda args: (
                    str(args.get("from_state", "")) not in DECISION_INBOX_TERMINAL_STATES
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="PendingDecisionProcess exhibits DecisionInboxState == to_state.",
                predicate=lambda ctx: ctx.get("result") == ctx.get("to_state"),
            ),
        ),
    )


RECONCILE_MAX_BATCH_SESSIONS: int = 30
_WATERMARK_INT_FIELDS: tuple[str, ...] = (
    "record_max_seq",
    "queue_rev",
    "inbox_rev",
    "dispatch_rev",
    "turn_seq",
    "abort_epoch",
)


_SAFE_RECONCILE_SID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _valid_reconcile_watermarks(args: Mapping[str, Any]) -> bool:
    watermarks = args.get("watermarks")
    if not isinstance(watermarks, (list, tuple)) or not (1 <= len(watermarks) <= RECONCILE_MAX_BATCH_SESSIONS):
        return False
    seen: set[str] = set()
    for item in watermarks:
        if not isinstance(item, Mapping):
            return False
        sid = str(item.get("session_id") or "").strip()
        if not sid or sid in seen or ".." in sid or not _SAFE_RECONCILE_SID_RE.match(sid):
            return False
        seen.add(sid)
        for field in _WATERMARK_INT_FIELDS:
            if field in item and item[field] is not None:
                val = item[field]
                if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                    return False
    return True


def _reconcile_result_isolated_and_complete(ctx: Mapping[str, Any]) -> bool:
    res = ctx.get("result")
    if not isinstance(res, Mapping):
        return False
    if not str(res.get("server_boot_id") or "").strip():
        return False
    if not isinstance(res.get("server_time_ms"), (int, float)) or isinstance(res.get("server_time_ms"), bool):
        return False
    results = res.get("results")
    if not isinstance(results, Mapping):
        return False
    watermarks = ctx.get("watermarks") or ()
    for item in watermarks:
        sid = str(item.get("session_id") or "").strip()
        if sid not in results:
            return False
        entry = results[sid]
        if not isinstance(entry, Mapping):
            return False
        q_slice = entry.get("queue")
        if isinstance(q_slice, Mapping):
            for q_it in q_slice.get("items") or ():
                if isinstance(q_it, Mapping):
                    txt = str(q_it.get("text") or "")
                    if "<frago-async-callback" in txt or "<frago-async-callbacks" in txt:
                        return False
        d_slice = entry.get("dispatches")
        if isinstance(d_slice, Mapping):
            from frago.ontology.projectors import DISPATCH_PROJECTION_FORBIDDEN_FIELDS

            for d_it in d_slice.get("items") or ():
                if isinstance(d_it, Mapping) and (
                    set(d_it.keys()) & DISPATCH_PROJECTION_FORBIDDEN_FIELDS
                ):
                    return False
    return True


def build_reconcile_session_projections_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the read-only `reconcile_session_projections` contract (PM-RELEASE-20261216-SESSION-LEDGER-2)."""
    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "reconcile_session_projections",
        preconditions=(
            ConditionCheck(
                description=(
                    f"watermarks MUST be a non-empty list of 1..{RECONCILE_MAX_BATCH_SESSIONS} unique "
                    "non-empty session_id entries with non-negative integer watermarks."
                ),
                predicate=_valid_reconcile_watermarks,
            ),
            ConditionCheck(
                description="client_boot_id (when supplied) MUST be a string.",
                predicate=lambda args: args.get("client_boot_id") is None or isinstance(args.get("client_boot_id"), str),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Action MUST remain strictly read-only with zero disk or queue mutation.",
                predicate=lambda args: args.get("mutated") is not True,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Result MUST expose server_boot_id, server_time_ms, complete per-session results, and physical queue/inbox isolation.",
                predicate=_reconcile_result_isolated_and_complete,
            ),
        ),
    )


# ============================================================================
# Harness Subscription Probe, Model Ranking & Clone Routing Contracts (v1.3.0)
# ============================================================================


def build_probe_harness_subscription_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `probe_harness_subscription` kinetic action contract (v1.3.0 Gate 3)."""
    from frago.ontology.projectors import HARNESS_SUBSCRIPTION_STATES

    def _coreagent_and_exit_code_invariants(args: Mapping[str, Any]) -> bool:
        kernel = str(args.get("agent_kernel_id") or "").strip().lower()
        parsed_state = str(args.get("parsed_state") or "").strip().lower()
        exit_code = args.get("exit_code")
        if kernel == "coreagent" and parsed_state not in {"probe_unsupported", "not_installed"}:
            return False
        if parsed_state == "subscribed" and exit_code != 0:
            return False
        return True

    def _post_ok(ctx: Mapping[str, Any]) -> bool:
        res = ctx.get("result")
        if not isinstance(res, Mapping):
            return False
        parsed_state = str(ctx.get("parsed_state") or "").strip().lower()
        if res.get("subscription_status") != parsed_state:
            return False
        if bool(res.get("has_official_subscription")) != (parsed_state == "subscribed"):
            return False
        serialized = json.dumps(res, ensure_ascii=False, default=str)
        return not bool(_SECRET_LEAK_PATTERN.search(serialized))

    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "probe_harness_subscription",
        preconditions=(
            ConditionCheck(
                description="agent_kernel_id MUST belong to the active AgentKernel closed set.",
                predicate=lambda args: str(args.get("agent_kernel_id") or "").strip().lower() in active_agent_kernels(),
            ),
            ConditionCheck(
                description="clean_env_verified MUST be True.",
                predicate=lambda args: args.get("clean_env_verified") is True,
            ),
            ConditionCheck(
                description="timeout_ms MUST be an integer within [1000, 30000].",
                predicate=lambda args: (
                    isinstance(args.get("timeout_ms"), int)
                    and not isinstance(args.get("timeout_ms"), bool)
                    and 1000 <= int(args["timeout_ms"]) <= 30000
                ),
            ),
            ConditionCheck(
                description="parsed_state MUST belong to HarnessSubscriptionState.allowed_values.",
                predicate=lambda args: str(args.get("parsed_state") or "").strip().lower() in HARNESS_SUBSCRIPTION_STATES,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="coreagent MUST NOT be 'subscribed'; exit_code != 0 MUST NEVER yield 'subscribed'.",
                predicate=_coreagent_and_exit_code_invariants,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns sanitized HarnessSubscriptionState dict with consistent has_official_subscription and zero secret leaks.",
                predicate=_post_ok,
            ),
        ),
    )


def build_refresh_model_ranking_snapshot_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `refresh_model_ranking_snapshot` kinetic action contract (v1.3.0 Gate 3)."""
    from frago.ontology.projectors import MODEL_RANKING_TRIGGER_SOURCES

    def _post_snapshot_sanitized(ctx: Mapping[str, Any]) -> bool:
        res = ctx.get("result")
        if not isinstance(res, Mapping):
            return False
        if not str(res.get("snapshot_date") or "").strip():
            return False
        if not isinstance(res.get("items"), list) or not isinstance(res.get("unavailable_items"), list):
            return False
        serialized = json.dumps(res, ensure_ascii=False, default=str)
        return not bool(_SECRET_LEAK_PATTERN.search(serialized))

    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "refresh_model_ranking_snapshot",
        preconditions=(
            ConditionCheck(
                description="run_id MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("run_id") or "").strip()),
            ),
            ConditionCheck(
                description="trigger_source MUST be one of {'schedule', 'manual_webui', 'manual_cli'}.",
                predicate=lambda args: str(args.get("trigger_source") or "").strip() in MODEL_RANKING_TRIGGER_SOURCES,
            ),
            ConditionCheck(
                description="active_run_exists MUST be False.",
                predicate=lambda args: args.get("active_run_exists") is False,
            ),
            ConditionCheck(
                description="probe_budget_max_tokens MUST be within [0, 64].",
                predicate=lambda args: (
                    isinstance(args.get("probe_budget_max_tokens"), int)
                    and not isinstance(args.get("probe_budget_max_tokens"), bool)
                    and 0 <= int(args["probe_budget_max_tokens"]) <= 64
                ),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Refresh NEVER mutates profiles.json or CLI config files.",
                predicate=lambda args: args.get("mutates_profiles") is not True,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Produces sanitized ModelRankingSnapshot with snapshot_date, items, unavailable_items, and zero plaintext secrets.",
                predicate=_post_snapshot_sanitized,
            ),
        ),
    )


def build_dispatch_employee_clone_with_routing_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `dispatch_employee_clone_with_routing` kinetic action contract (v1.3.0 Gate 3)."""

    def _official_and_channel_ok(args: Mapping[str, Any]) -> bool:
        harness = str(args.get("target_harness") or "").strip().lower()
        profile_id = args.get("target_profile_id")
        sub_state = str(args.get("harness_subscription_state") or "").strip().lower()
        channel_ok = bool(args.get("profile_channel_compatible"))
        if profile_id == "official":
            if harness == "coreagent":
                return False
            if sub_state != "subscribed":
                return False
        elif profile_id is not None and str(profile_id).strip():
            if not channel_ok:
                return False
        return True

    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "dispatch_employee_clone_with_routing",
        preconditions=(
            ConditionCheck(
                description="caller_session_id and employee_id MUST be non-empty strings.",
                predicate=lambda args: (
                    bool(str(args.get("caller_session_id") or "").strip())
                    and bool(str(args.get("employee_id") or "").strip())
                ),
            ),
            ConditionCheck(
                description="caller_role_type MUST be 'execution' and caller_clone_depth MUST be 0.",
                predicate=lambda args: (
                    str(args.get("caller_role_type") or "").strip().lower() == ROLE_TYPE_EXECUTION
                    and int(args.get("caller_clone_depth") or 0) == 0
                ),
            ),
            ConditionCheck(
                description="target_harness MUST belong to active AgentKernel closed set.",
                predicate=lambda args: str(args.get("target_harness") or "").strip().lower() in active_agent_kernels(),
            ),
            ConditionCheck(
                description="Official routing requires non-coreagent subscribed harness; API profile routing requires channel compatibility.",
                predicate=_official_and_channel_ok,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Clone routing NEVER mutates persistent profiles.json or CLI config files.",
                predicate=lambda args: args.get("mutates_global_config") is not True,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns validated session-scoped routing plan dict.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and ctx["result"].get("routing_validated") is True
                ),
            ),
        ),
    )


def build_clear_runtime_quota_signals_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `clear_runtime_quota_signals` kinetic action contract (v1.3.1 Gate 3)."""

    def _valid_optional_harness(args: Mapping[str, Any]) -> bool:
        raw = args.get("harness")
        if raw is None or not str(raw).strip():
            return True
        return normalize_kernel_id(str(raw)) in active_agent_kernels()

    def _post_ok(ctx: Mapping[str, Any]) -> bool:
        res = ctx.get("result")
        if not isinstance(res, Mapping):
            return False
        return (
            res.get("ok") is True
            and isinstance(res.get("cleared_count"), int)
            and int(res["cleared_count"]) >= 0
            and isinstance(res.get("quota_signals"), list)
        )

    insp = introspector if introspector is not None else OntologyIntrospector()
    return insp.build_action_contract(
        "clear_runtime_quota_signals",
        preconditions=(
            ConditionCheck(
                description="harness (when supplied) MUST belong to the active AgentKernel closed set.",
                predicate=_valid_optional_harness,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Clearing runtime quota signals NEVER mutates profiles.json or config.json.",
                predicate=lambda args: args.get("mutates_global_config") is not True,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns ok=True, non-negative cleared_count, and updated quota_signals list.",
                predicate=_post_ok,
            ),
        ),
    )






