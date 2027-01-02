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
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from frago.ontology.contracts import (
    ConditionCheck,
    OntologicalActionContract,
    ontological_action,
)
from frago.ontology.introspection import OntologyIntrospector, get_default_introspector
from frago.ontology.metamodel import (
    Actor,
    Capability,
    Event,
    InformationEntity,
    OntologyEntity,
    Process,
    QualityState,
    Resource,
    Role,
    RulePolicy,
)
from frago.ontology.registry import DomainClassRegistry, get_default_domain_registry
from frago.ontology.relations import OntologyGraph

logger = logging.getLogger(__name__)


def _get_domain_spec(class_id: str) -> Mapping[str, Any]:
    """Read a domain class spec from the cached default `frago.json` schema without compiling classes."""
    return get_default_introspector().get_domain_class(class_id) or {}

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


class KernelStartupReadinessStatus(StrEnum):
    READY = "ready"
    NEEDS_AUTO_PREPARE = "needs_auto_prepare"
    BLOCKED_HUMAN_ACTION = "blocked_human_action"
    KERNEL_MISSING = "kernel_missing"
    PROBE_ERROR = "probe_error"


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


class TurnHumanOutputState(StrEnum):
    PENDING = "pending"
    READY = "ready"
    SKIPPED = "skipped"
    FALLBACK_RAW = "fallback_raw"


class HumanOutputReasonCode(StrEnum):
    SHORT_REPLY = "short_reply"
    AUDIENCE_EXCLUDED = "audience_excluded"
    ORIGIN_EXCLUDED = "origin_excluded"
    OBSERVER_UNCONFIGURED = "observer_unconfigured"
    ASK_UNSUPPORTED = "ask_unsupported"
    TIMEOUT = "timeout"
    GUARD_REJECTED = "guard_rejected"
    MODEL_ERROR = "model_error"


HUMAN_OUTPUT_STATUSES: tuple[str, ...] = tuple(s.value for s in TurnHumanOutputState)
HUMAN_OUTPUT_REASON_CODES: tuple[str, ...] = tuple(r.value for r in HumanOutputReasonCode)
HUMAN_OUTPUT_POLICY_DEFAULTS: dict[str, Any] = {
    "policy_version": "1.0.0",
    "enabled": True,
    "eligible_audiences": ("human_direct",),
    "excluded_origins": ("worker", "schedule"),
    "min_raw_chars_threshold": 140,
    "recent_turns_window": 5,
    "outbound_wait_timeout_seconds": 10.0,
    "background_timeout_seconds": 30.0,
    "model_role": "observer",
}


class GovernanceProfile(StrEnum):
    MINIMAL_GUARDRAIL = "norm:governance:minimal_guardrail"
    WORKBENCH_ORCHESTRATED = "norm:governance:workbench_orchestrated"


GOVERNANCE_PROFILE_MINIMAL_GUARDRAIL: str = GovernanceProfile.MINIMAL_GUARDRAIL.value
GOVERNANCE_PROFILE_WORKBENCH_ORCHESTRATED: str = GovernanceProfile.WORKBENCH_ORCHESTRATED.value

#: 代码层临时禁用的 AgentKernel 闭集（单一权威总闸）。
#: 已按 PM-RELEASE-20261225-COLD-START-RESUME-2 清空恢复 Claude Code 全链路启用；
#: 保留动态读取机制（is_kernel_disabled / active_agent_kernels）供单测注入验证与紧急回滚。
DISABLED_AGENT_KERNELS: frozenset[str] = frozenset()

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
    _get_domain_spec("ReportingAudienceState").get("allowed_values")
    or tuple(s.value for s in ReportingAudienceState)
)
_REPORTING_POLICY_SPEC: Mapping[str, Any] = _get_domain_spec(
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
    spec = _get_domain_spec("ReportingArchetypePolicy")
    canonical = json.dumps(spec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def get_reporting_archetype_policy(archetype_id: str | None) -> dict[str, Any] | None:
    """Return a copy of the canonical archetype default contract, or None if unknown."""
    key = str(archetype_id or "").strip()
    if not key:
        return None
    spec = _get_domain_spec("ReportingArchetypePolicy")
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
    spec = _get_domain_spec("ReportingArchetypePolicy")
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
    _get_domain_spec("EmployeeWorkSourceState").get("allowed_values")
    or tuple(s.value for s in EmployeeWorkSourceState)
)
EMPLOYEE_ACTIVITY_STATES: tuple[str, ...] = tuple(
    _get_domain_spec("EmployeeActivityState").get("allowed_values")
    or tuple(s.value for s in EmployeeActivityState)
)
SESSION_LAUNCH_STAGES: tuple[str, ...] = tuple(
    _get_domain_spec("SessionLaunchStage").get("allowed_values")
    or tuple(s.value for s in SessionLaunchStage)
)
SESSION_LAUNCH_STAGE_LABELS_ZH: Mapping[str, str] = {
    str(k): str(v)
    for k, v in (
        _get_domain_spec("SessionLaunchStage").get("stage_labels_zh")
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
    _get_domain_spec("SessionLaunchStage").get("failure_reason_codes")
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
        "startup_onboarding_required",
        "startup_modal_blocked",
        "startup_single_writer_locked",
        "startup_process_exited",
        "startup_session_missing",
        "startup_quota_or_billing_blocked",
    )
)
SESSION_LAUNCH_HUMAN_ACTION_CODES: frozenset[str] = frozenset(
    _get_domain_spec("SessionLaunchStage").get("human_action_required_codes")
    or (
        "startup_onboarding_required",
        "startup_auth_required",
        "startup_trust_required",
        "startup_quota_or_billing_blocked",
        "startup_single_writer_locked",
        "startup_modal_blocked",
    )
)
KERNEL_STARTUP_READINESS_STATES: tuple[str, ...] = tuple(
    _get_domain_spec("KernelStartupReadinessState").get("allowed_values")
    or tuple(s.value for s in KernelStartupReadinessStatus)
)
KERNEL_STARTUP_PREREQUISITE_KINDS: tuple[str, ...] = tuple(
    _get_domain_spec("KernelStartupReadinessState").get("prerequisite_kinds")
    or (
        "binary_installed",
        "onboarding_completed",
        "workspace_trusted",
        "permission_mode_bypassed",
        "update_modal_suppressed",
        "api_key_approved",
        "runtime_notice_suppressed",
        "auth_or_profile_ready",
    )
)
KERNEL_STARTUP_REMEDIATION_TIERS: tuple[str, ...] = tuple(
    _get_domain_spec("KernelStartupPolicy").get("remediation_tiers")
    or (
        "source_env_or_flag",
        "idempotent_config_seed",
        "pre_ready_modal_dismiss",
        "fail_fast_human_required",
    )
)
KERNEL_STARTUP_POLICY_VERSION: str = str(
    _get_domain_spec("KernelStartupPolicy").get("policy_version") or "1.0.0"
)
STARTUP_FAILURE_NOTICES: Mapping[str, Mapping[str, str]] = {
    str(code): {str(surf): str(text) for surf, text in surf_map.items()}
    for code, surf_map in (
        _get_domain_spec("SessionLaunchStage").get("startup_failure_notices") or {}
    ).items()
    if isinstance(surf_map, Mapping)
}
EMPLOYEE_WORK_SOURCE_FILTER_BUCKETS: Mapping[str, tuple[str, ...]] = {
    str(k): tuple(str(x) for x in v)
    for k, v in (
        _get_domain_spec("EmployeeWorkSourceState").get("filter_buckets")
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
        _get_domain_spec("EmployeeWorkSourceState").get("display_labels_zh")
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
    _get_domain_spec("ScheduleRuleSpec").get("employee_attribution_kinds")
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


_STARTUP_MISSING_SESSION_RE = re.compile(
    r"no\s+conversation\s+found\s+with\s+session\s+id"
    r"|no\s+saved\s+session\s+found\s+with\s+id"
    r"|session\s+not\s+found"
    r"|conversation\s+\S+\s+not\s+found"
    r"|session_record_missing"
    r"|startup_session_missing"
    r"|原会话记录已不存在",
    re.IGNORECASE,
)
_STARTUP_SINGLE_WRITER_RE = re.compile(
    r"already\s+has\s+an\s+active\s+writer"
    r"|this\s+conversation\s+is\s+open\s+in\s+another\s+app"
    r"|resume\s+failed\s+during\s+tui\s+bootstrap"
    r"|failed\s+to\s+resume\s+session"
    r"|startup_single_writer_locked"
    r"|single_writer_locked",
    re.IGNORECASE,
)
_STARTUP_ONBOARDING_RE = re.compile(
    r"choose\s+your\s+color\s+scheme"
    r"|terms\s+of\s+service\s*&\s*data\s+use"
    r"|choose\s+the\s+text\s+style"
    r"|welcome\s+to\s+claude\s+code"
    r"|model\s+unavailable"
    r"|startup_onboarding_required"
    r"|初始化引导",
    re.IGNORECASE,
)
_STARTUP_QUOTA_BILLING_RE = re.compile(
    r"quota\s+exceeded"
    r"|insufficient\s+(?:quota|credit|balance)"
    r"|credit\s+balance(?:\s+is\s+too\s+low)?"
    r"|subscription[^\n]{0,24}(?:expired|invalid|not\s+valid)"
    r"|invalidsubscription"
    r"|you\s+have\s+reached\s+your\s+(?:usage\s+)?limit"
    r"|startup_quota_or_billing_blocked"
    r"|额度不足|余额不足|订阅已失效",
    re.IGNORECASE,
)
_STARTUP_TRUST_RE = re.compile(
    r"do\s+you\s+trust\s+the\s+contents\s+of\s+this\s+(?:project|directory)"
    r"|do\s+you\s+trust\s+the\s+files\s+in\s+this\s+folder"
    r"|quick\s+safety\s+check"
    r"|yes,\s*i\s+trust\s+this\s+folder"
    r"|choose\s+working\s+directory\s+to\s+resume"
    r"|startup_trust_required"
    r"|目录信任",
    re.IGNORECASE,
)
_STARTUP_MODAL_RE = re.compile(
    r"bypass\s+permissions\s+mode"
    r"|do\s+you\s+want\s+to\s+use\s+this\s+api\s+key"
    r"|permission\s+required"
    r"|\bupdate\b[^\n]{0,40}\bavailable\b"
    r"|startup_modal_blocked"
    r"|交互确认弹窗",
    re.IGNORECASE,
)
_STARTUP_AUTH_RE = re.compile(
    r"invalid\s+api\s+key"
    r"|api\s+key[^\n]{0,40}(?:invalid|expired|revoked)"
    r"|not\s+logged\s+in"
    r"|not\s+signed\s+in"
    r"|select\s+login\s+method\s*:"
    r"|sign\s+in\s+with\s+(?:chatgpt|device\s+code)"
    r"|provide\s+your\s+own\s+api\s+key"
    r"|authentication\s+failed"
    r"|unauthorized"
    r"|please\s+(?:run\s*/?login|log\s*in|sign\s+in(?:\s+to\s+continue)?)"
    r"|sign\s+in\s+to\s+continue"
    r"|authwallerror"
    r"|startup_auth_required",
    re.IGNORECASE,
)
_STARTUP_EXITED_RE = re.compile(
    r"会话在就绪前已消失"
    r"|已消失"
    r"|立即退出"
    r"|pane\s+is\s+dead"
    r"|vanished"
    r"|command\s+not\s+found"
    r"|startup_process_exited",
    re.IGNORECASE,
)
_DIAGNOSIS_FORBIDDEN_NOTICE_RE = re.compile(
    r"(?:服务启动异常|Traceback\s*\(|TmuxStartupError|TmuxSendError|/Users/|/home/|C:\\)",
    re.IGNORECASE,
)


def _classify_startup_text(
    text: str,
    *,
    exit_code: int | None = None,
    is_tmux_startup: bool = False,
) -> str | None:
    """Pure ontology classifier for startup pane/error text into `SessionLaunchStage.failure_reason_codes`."""
    cleaned = str(text or "").strip()
    if cleaned:
        if _STARTUP_MISSING_SESSION_RE.search(cleaned):
            return "startup_session_missing"
        if _STARTUP_SINGLE_WRITER_RE.search(cleaned):
            return "startup_single_writer_locked"
        if _STARTUP_ONBOARDING_RE.search(cleaned):
            return "startup_onboarding_required"
        if _STARTUP_QUOTA_BILLING_RE.search(cleaned):
            return "startup_quota_or_billing_blocked"
        if _STARTUP_TRUST_RE.search(cleaned):
            return "startup_trust_required"
        if _STARTUP_MODAL_RE.search(cleaned):
            return "startup_modal_blocked"
        if _STARTUP_AUTH_RE.search(cleaned):
            return "startup_auth_required"
        if _STARTUP_EXITED_RE.search(cleaned):
            return "startup_process_exited"
        low = cleaned.lower()
        if is_tmux_startup:
            if any(k in low for k in ("login", "sign in", "api key", "auth")):
                return "startup_auth_required"
            if "trust" in low:
                return "startup_trust_required"
    if exit_code is not None and exit_code != 0:
        return "startup_process_exited"
    return "startup_not_ready" if is_tmux_startup else None


def is_human_action_startup_failure(reason_code: str | None) -> bool:
    """Return True iff `reason_code` belongs to Tier D human-action startup blocks (CLI exit 2)."""
    code = str(reason_code or "").strip()
    return bool(code) and code in SESSION_LAUNCH_HUMAN_ACTION_CODES


def classify_turn_error_reason(error_text: str | None) -> str | None:
    """Classify an explicit turn-level error payload into human-action reason codes, or None.

    Strictly restricted to explicit turn-error exits (`isApiErrorMessage` / `turn.error`).
    Never invoke on normal assistant prose, tool output, or user messages.
    """
    cleaned = str(error_text or "").strip()
    if not cleaned:
        return None
    if _STARTUP_SINGLE_WRITER_RE.search(cleaned):
        return "startup_single_writer_locked"
    if _STARTUP_QUOTA_BILLING_RE.search(cleaned):
        return "startup_quota_or_billing_blocked"
    if _STARTUP_AUTH_RE.search(cleaned):
        return "startup_auth_required"
    return None


def _normalize_notice_surface(surface: str | None) -> str:
    raw = str(surface or "").strip().lower()
    if raw in {"external_channel", "channel", "feishu", "lark", "slack", "email"}:
        return DeliverySurfaceState.EXTERNAL_CHANNEL.value
    if raw in {"webui_workbench", "webui", "web", "workbench"}:
        return DeliverySurfaceState.WEBUI_WORKBENCH.value
    if raw in {"headless_worker", "worker", "headless"}:
        return DeliverySurfaceState.HEADLESS_WORKER.value
    if raw in {"native_terminal", "terminal", "native", "cli"}:
        return DeliverySurfaceState.NATIVE_TERMINAL.value
    if raw in {"desktop_stage", "desktop", "stage", "agent_os"}:
        return DeliverySurfaceState.WEBUI_WORKBENCH.value
    return DeliverySurfaceState.EXTERNAL_CHANNEL.value


def render_startup_failure_notice(
    reason_code: str | None,
    *,
    surface: str = "external_channel",
    kernel_display_name: str | None = None,
) -> str:
    """Render a jargon-free, path-free Chinese startup failure notice strictly from `frago.json`."""
    code = str(reason_code or "").strip()
    if code not in SESSION_LAUNCH_FAILURE_CODES:
        code = "startup_not_ready"
    norm_surface = _normalize_notice_surface(surface)
    notices = _get_domain_spec("SessionLaunchStage").get("startup_failure_notices") or STARTUP_FAILURE_NOTICES
    code_map = notices.get(code) if isinstance(notices, Mapping) else None
    if not isinstance(code_map, Mapping):
        code_map = notices.get("startup_not_ready") if isinstance(notices, Mapping) else None
    template = ""
    if isinstance(code_map, Mapping):
        template = str(
            code_map.get(norm_surface)
            or code_map.get("webui_workbench")
            or code_map.get("external_channel")
            or ""
        ).strip()
    if not template:
        template = (
            "助手启动响应超时，未能完成处理（未对你的内容做任何改动）。请稍后重发一次。"
            if norm_surface == DeliverySurfaceState.EXTERNAL_CHANNEL.value
            else "{kernel} 冷启动未能在预期内进入就绪状态，请稍候重试并留意本机负载。"
        )
    kernel_label = str(kernel_display_name or "").strip() or "代理"
    return template.replace("{kernel}", kernel_label)


def classify_launch_failure_reason(
    exc: BaseException | None = None,
    *,
    message: str | None = None,
    pane_tail: str | None = None,
    exit_code: int | None = None,
    explicit_reason_code: str | None = None,
    claim_timed_out: bool = False,
) -> str:
    """依据唯一本体 `SessionLaunchStage.failure_reason_codes` 归类启动/首轮失败的结构化原因码。

    保持本体层零业务包侵入：优先消费显式结构化 `reason_code`，再检查异常类名、
    结构化属性（`error_kind`/`tail`）与统一启动特征规则表。
    """
    if claim_timed_out:
        return "claim_timeout"

    explicit = str(explicit_reason_code or "").strip()
    if explicit in SESSION_LAUNCH_FAILURE_CODES:
        return explicit

    if exc is not None:
        exc_reason = str(getattr(exc, "reason_code", "") or "").strip()
        if exc_reason in SESSION_LAUNCH_FAILURE_CODES:
            return exc_reason

        cls_name = type(exc).__name__
        if cls_name == "TmuxUnavailableError":
            return "kernel_unavailable"
        if cls_name == "TmuxSendError":
            kind = str(getattr(exc, "error_kind", "") or "").strip().lower()
            if kind == "view_drifted":
                return "submit_view_drifted"
            if kind == "submit_unconfirmed":
                return "submit_unconfirmed"
            if kind == "busy":
                return "terminal_busy"
            if kind == "session_record_missing":
                return "startup_session_missing"
            if kind == "startup_process_exited":
                return "startup_process_exited"
            if kind == "startup_auth_or_trust_blocked":
                combined = "\n".join(
                    p
                    for p in (
                        str(getattr(exc, "tail", "") or ""),
                        str(getattr(exc, "reason", "") or ""),
                        str(pane_tail or ""),
                    )
                    if p
                )
                classified = _classify_startup_text(combined, exit_code=exit_code)
                return classified or "startup_auth_required"
        elif cls_name == "TmuxStartupError":
            tail_text = "\n".join(
                p
                for p in (
                    str(getattr(exc, "tail", "") or ""),
                    str(pane_tail or ""),
                    str(message or ""),
                )
                if p
            )
            classified = _classify_startup_text(
                tail_text,
                exit_code=exit_code,
                is_tmux_startup=True,
            )
            return classified or "startup_not_ready"
        elif cls_name in {"AgentUnavailable", "ProfileLaunchError", "CoreAgentUnavailable"}:
            return "kernel_unavailable"
        elif cls_name == "SessionGone":
            return "startup_session_missing"
        elif cls_name == "AuthWallError":
            return "startup_auth_required"

    raw_parts = [
        str(pane_tail).strip() if pane_tail is not None and str(pane_tail).strip() else "",
        str(message).strip() if message is not None and str(message).strip() else "",
        str(exc).strip() if exc is not None and str(exc).strip() else "",
    ]
    raw = "\n".join(p for p in raw_parts if p)
    low = raw.lower()
    if not low:
        if exit_code is not None and exit_code != 0:
            return "startup_process_exited"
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

    startup_classified = _classify_startup_text(raw, exit_code=exit_code)
    if startup_classified is not None:
        return startup_classified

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
    registry: DomainClassRegistry | None = None,
    graph: OntologyGraph | None = None,
) -> AgentFivePartDecomposition:
    """Decompose an Agent into 5 orthogonal ontology entities and wire their graph relations."""
    reg = registry if registry is not None else get_default_domain_registry()
    registry = reg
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
    insp = introspector if introspector is not None else get_default_introspector()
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
    insp = introspector if introspector is not None else get_default_introspector()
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
    insp = introspector if introspector is not None else get_default_introspector()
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
        registry: DomainClassRegistry | None = None,
        introspector: OntologyIntrospector | None = None,
        graph: OntologyGraph | None = None,
    ) -> None:
        self._registry = registry if registry is not None else get_default_domain_registry()
        self._introspector = (
            introspector if introspector is not None else get_default_introspector()
        )
        self._graph = graph if graph is not None else OntologyGraph()
        self._interrupt_contract = build_interrupt_desktop_execution_contract(
            self._introspector
        )

    @property
    def graph(self) -> OntologyGraph:
        return self._graph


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


# ============================================================================
# Mainline 3: CLI as Kinetic Action Contract & Cross-Boundary Governance
# ============================================================================


# ============================================================================
# Schedule Dispatch Runtime & Team Pairing Policy Runtime
# ============================================================================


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
    insp = introspector if introspector is not None else get_default_introspector()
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
    insp = introspector if introspector is not None else get_default_introspector()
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
        registry: DomainClassRegistry | None = None,
        introspector: OntologyIntrospector | None = None,
    ) -> None:
        self._graph = graph if graph is not None else OntologyGraph()
        self._registry = registry if registry is not None else get_default_domain_registry()
        self._introspector = (
            introspector if introspector is not None else get_default_introspector()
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

    insp = introspector if introspector is not None else get_default_introspector()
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

    insp = introspector if introspector is not None else get_default_introspector()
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

    insp = introspector if introspector is not None else get_default_introspector()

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

    insp = introspector if introspector is not None else get_default_introspector()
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


DECISION_INBOX_ALLOWED_ACTION_TYPES: frozenset[str] = frozenset(
    {"single-choice", "multi-choice", "binary", "text-answer", "choice-and-text"}
)
DECISION_INBOX_ALLOWED_RISKS: frozenset[str] = frozenset({"low", "medium", "high"})

_DECISION_INBOX_ITEM_SPEC = _get_domain_spec("DecisionInboxItem")
DECISION_SESSION_WINDOW_DAYS: int = int(
    _DECISION_INBOX_ITEM_SPEC.get("default_session_window_days") or 7
)
DECISION_SESSION_WINDOW_HOURS: float = float(DECISION_SESSION_WINDOW_DAYS) * 24.0
DECISION_SESSION_WINDOW_MS: int = DECISION_SESSION_WINDOW_DAYS * 24 * 60 * 60 * 1000
DECISION_TAIL_SCAN_LIMIT: int = int(
    _DECISION_INBOX_ITEM_SPEC.get("tail_scan_limit") or 200
)
DECISION_INBOX_SCOPES: tuple[str, ...] = tuple(
    _DECISION_INBOX_ITEM_SPEC.get("allowed_scopes") or ("all", "navigable_sessions")
)
DECISION_INBOX_SORT_MODES: tuple[str, ...] = tuple(
    _DECISION_INBOX_ITEM_SPEC.get("allowed_sort_modes") or ("updated_desc", "oldest_first")
)
DECISION_SESSION_PROJECTION_FIELDS: tuple[str, ...] = tuple(
    _DECISION_INBOX_ITEM_SPEC.get("session_decision_projection_fields")
    or (
        "card_created_at",
        "card_record_id",
        "pending_card_count",
        "is_navigable_session",
        "employee_avatar",
    )
)

_SESSION_LIFECYCLE_STATE_SPEC = _get_domain_spec("SessionLifecycleState")
SESSION_UPDATED_RUNTIME_FIELDS: tuple[str, ...] = tuple(
    _SESSION_LIFECYCLE_STATE_SPEC.get("session_updated_runtime_fields")
    or (
        "session_id",
        "need_decision",
        "running",
        "status",
        "reason",
        "updated_at",
    )
)
SESSION_UPDATED_REASONS: tuple[str, ...] = tuple(
    _SESSION_LIFECYCLE_STATE_SPEC.get("session_updated_reasons")
    or (
        "session_reply",
        "session_reply_recorded",
        "session_card_created",
        "session_interrupt_reply",
    )
)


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
    insp = introspector if introspector is not None else get_default_introspector()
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

    insp = introspector if introspector is not None else get_default_introspector()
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
    insp = introspector if introspector is not None else get_default_introspector()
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
        invariants=(),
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
        return not (parsed_state == "subscribed" and exit_code != 0)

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

    insp = introspector if introspector is not None else get_default_introspector()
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

    insp = introspector if introspector is not None else get_default_introspector()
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

    insp = introspector if introspector is not None else get_default_introspector()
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

    insp = introspector if introspector is not None else get_default_introspector()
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


# ============================================================================
# Harness Lifecycle Contracts (`probe_harness_lifecycle`, `reclaim_harness`)
# ============================================================================

HARNESS_LIFECYCLE_STATES: frozenset[str] = frozenset(
    {"active", "cooling", "evictable", "protected", "terminated"}
)
HARNESS_RECLAIM_STRATEGIES: frozenset[str] = frozenset(
    {"pool_evict", "named_kill", "borrowed_quit"}
)


def evaluate_harness_lifecycle_state(
    *,
    is_alive: bool,
    is_protected: bool,
    idle_age: float | None,
    threshold: float,
) -> str:
    """Pure ontology state classifier for `HarnessLifecycleState`."""
    if not is_alive:
        return "terminated"
    if is_protected:
        return "protected"
    if idle_age is None:
        return "active"
    if idle_age >= threshold:
        return "evictable"
    return "cooling"


def build_probe_harness_lifecycle_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `probe_harness_lifecycle` read-only contract from `frago.json`."""

    def _valid_probe_result(ctx: Mapping[str, Any]) -> bool:
        res = ctx.get("result")
        if not isinstance(res, Mapping):
            return False
        return str(res.get("state") or "").strip() in HARNESS_LIFECYCLE_STATES

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "probe_harness_lifecycle",
        preconditions=(
            ConditionCheck(
                description="harness_id MUST be a non-empty physical harness identifier.",
                predicate=lambda args: bool(str(args.get("harness_id") or "").strip()),
            ),
            ConditionCheck(
                description="now_ts MUST be a positive numeric timestamp.",
                predicate=lambda args: (
                    isinstance(args.get("now_ts"), (int, float))
                    and not isinstance(args.get("now_ts"), bool)
                    and float(args["now_ts"]) > 0
                ),
            ),
        ),
        invariants=(),
        postconditions=(
            ConditionCheck(
                description="Returns structured lifecycle evaluation with state in HarnessLifecycleState.",
                predicate=_valid_probe_result,
            ),
        ),
        return_type=dict,
    )


def build_reclaim_harness_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `reclaim_harness` kinetic action contract from `frago.json`."""

    def _not_protected(args: Mapping[str, Any]) -> bool:
        if args.get("is_protected") is True:
            return False
        if args.get("is_busy") is True:
            return False
        return str(args.get("lifecycle_state") or "").strip() not in {"protected", "active"}

    def _borrowed_and_no_kill_server(args: Mapping[str, Any]) -> bool:
        if args.get("kill_server") is True:
            return False
        strategy = str(args.get("strategy") or "").strip()
        return not (args.get("is_borrowed") is True and strategy == "named_kill")

    def _post_reclaim_ok(ctx: Mapping[str, Any]) -> bool:
        res = ctx.get("result")
        if isinstance(res, bool):
            return True
        if isinstance(res, Mapping):
            return isinstance(res.get("ok"), bool)
        return False

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "reclaim_harness",
        preconditions=(
            ConditionCheck(
                description="harness_id MUST be a non-empty physical harness identifier.",
                predicate=lambda args: bool(str(args.get("harness_id") or "").strip()),
            ),
            ConditionCheck(
                description="Target AgentHarness MUST NOT be in 'protected' state.",
                predicate=_not_protected,
            ),
            ConditionCheck(
                description="strategy MUST be one of {'pool_evict', 'named_kill', 'borrowed_quit'}.",
                predicate=lambda args: str(args.get("strategy") or "").strip() in HARNESS_RECLAIM_STRATEGIES,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Borrowed harness NEVER executes named_kill; batch kill-server is globally prohibited.",
                predicate=_borrowed_and_no_kill_server,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns bool or structured dict containing boolean 'ok' outcome.",
                predicate=_post_reclaim_ok,
            ),
        ),
    )


# ============================================================================
# Knowledge Fast-Query & Fast-Response Contracts (unified from `frago.json`)
# ============================================================================

FAST_QUERY_TIER_CD_HARD_CAP_TOKENS: int = 25_000


def build_search_knowledge_domains_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `search_knowledge_domains` read-only contract from `frago.json`."""
    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "search_knowledge_domains",
        preconditions=(
            ConditionCheck(
                description="query MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("query") or "").strip()),
            ),
            ConditionCheck(
                description="limit MUST be a positive integer between 1 and 500.",
                predicate=lambda args: 1 <= int(args.get("limit", 0)) <= 500,
            ),
        ),
        invariants=(),
        postconditions=(
            ConditionCheck(
                description="Result MUST contain deterministic hit list and searched_domains audit metadata.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and isinstance(ctx["result"].get("hits"), list)
                    and isinstance(ctx["result"].get("searched_domains"), list)
                    and len(ctx["result"]["hits"]) <= int(ctx["limit"])
                ),
            ),
        ),
        input_types={"query": str, "limit": int},
        return_type=dict,
    )


def build_pack_knowledge_evidence_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `pack_knowledge_evidence` read-only contract from `frago.json`."""
    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "pack_knowledge_evidence",
        preconditions=(
            ConditionCheck(
                description="At least one of domains, query, or data_slots MUST be provided.",
                predicate=lambda args: (
                    bool(args.get("domains"))
                    or bool(str(args.get("query") or "").strip())
                    or bool(args.get("data_slots"))
                ),
            ),
            ConditionCheck(
                description="max_tokens, when supplied, MUST be a positive integer.",
                predicate=lambda args: (
                    args.get("max_tokens") is None
                    or (
                        isinstance(args.get("max_tokens"), int)
                        and not isinstance(args.get("max_tokens"), bool)
                        and int(args["max_tokens"]) > 0
                    )
                ),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="No silent truncation without truncated_notice when docs are excluded.",
                predicate=lambda ctx: (
                    "result" not in ctx
                    or int(ctx["result"].get("excluded_docs", 0)) == 0
                    or bool(str(ctx["result"].get("truncated_notice") or "").strip())
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="packed_tokens MUST NOT exceed budget_tokens, and >50k domains or data_slots MUST be capped <= 25,000 tokens.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and int(ctx["result"]["packed_tokens"]) <= int(ctx["result"]["budget_tokens"])
                    and (
                        ctx["result"]["tier"] not in {"CD_filtered_capped", "DATA_filtered_capped"}
                        or int(ctx["result"]["packed_tokens"]) <= FAST_QUERY_TIER_CD_HARD_CAP_TOKENS
                    )
                ),
            ),
        ),
        input_types={"query": str, "cache_reuse": bool},
        return_type=dict,
    )


def build_recall_multilayer_fast_query_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `recall_multilayer_fast_query` read-only contract from `frago.json`."""
    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "recall_multilayer_fast_query",
        preconditions=(
            ConditionCheck(
                description="prompt MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("prompt") or "").strip()),
            ),
            ConditionCheck(
                description="max_tokens MUST be between 1 and 50,000.",
                predicate=lambda args: 1 <= int(args.get("max_tokens", 0)) <= 50_000,
            ),
            ConditionCheck(
                description="timeout_s MUST be positive and <= 60 seconds.",
                predicate=lambda args: 0 < float(args.get("timeout_s", 0)) <= 60.0,
            ),
        ),
        invariants=(),
        postconditions=(
            ConditionCheck(
                description="Result MUST include gate decision, zero write side effects, and <= 1 LLM call.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and isinstance(ctx["result"].get("gate"), dict)
                    and ctx["result"].get("readonly_enforced") is True
                    and int(ctx["result"].get("llm_calls", 0)) <= 1
                ),
            ),
        ),
        input_types={
            "prompt": str,
            "include_sessions": bool,
            "max_tokens": int,
            "use_llm": bool,
            "cache_reuse": bool,
        },
        return_type=dict,
    )


# ============================================================================
# Channel Conversation Rollover & Inbound Reply Contracts (v1.5.0)
# ============================================================================

_LOCAL_HOME_PATH_RE = re.compile(
    r"file://|/Users/[^/\s]+/\.frago/|/home/[^/\s]+/\.frago/",
    re.IGNORECASE,
)


class ChannelConversationState(StrEnum):
    UNBOUND = "unbound"
    ACTIVE = "active"
    ROLLOVER_PENDING = "rollover_pending"
    ROLLING_OVER = "rolling_over"
    SUSPENDED = "suspended"


CHANNEL_CONVERSATION_STATES: tuple[str, ...] = tuple(
    _get_domain_spec("ChannelConversationBindingState").get("allowed_values")
    or tuple(s.value for s in ChannelConversationState)
)
CHANNEL_ROLLOVER_TRIGGER_TIERS: tuple[str, ...] = ("soft", "hard", "manual")
_DEFAULT_CHANNEL_ROLLOVER_FALLBACK: dict[str, Any] = {
    "enabled": True,
    "soft_assistant_steps": 60,
    "hard_assistant_steps": 100,
    "soft_user_turns": 25,
    "soft_context_ratio": 0.35,
    "soft_context_tokens": 180_000,
    "hard_context_ratio": 0.65,
    "hard_context_tokens": 320_000,
    "idle_rollover_seconds": 21_600,
    "idle_min_assistant_steps": 15,
    "idle_min_context_tokens": 60_000,
    "cooldown_min_assistant_steps": 3,
    "handoff_artifact_max_chars": 12_000,
}
CHANNEL_ROLLOVER_POLICY_DEFAULTS: Mapping[str, Any] = {
    **_DEFAULT_CHANNEL_ROLLOVER_FALLBACK,
    **dict(_get_domain_spec("ChannelSessionRolloverPolicy").get("defaults") or {}),
}


def build_rollover_channel_session_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `rollover_channel_session` kinetic action contract (v1.5.0 Gate 1/3)."""
    max_handoff_chars = int(
        CHANNEL_ROLLOVER_POLICY_DEFAULTS.get("handoff_artifact_max_chars", 12_000)
    )

    def _non_empty_str(val: Any) -> bool:
        return isinstance(val, str) and bool(val.strip())

    def _valid_generation_advance(args: Mapping[str, Any]) -> bool:
        from_gen = args.get("from_generation")
        to_gen = args.get("to_generation")
        conv_key = args.get("conv_key")
        slot_key = args.get("slot_key")
        if (
            not isinstance(from_gen, int)
            or isinstance(from_gen, bool)
            or not isinstance(to_gen, int)
            or isinstance(to_gen, bool)
        ):
            return False
        if from_gen < 1 or to_gen != from_gen + 1:
            return False
        if not _non_empty_str(conv_key) or not _non_empty_str(slot_key):
            return False
        return str(slot_key).strip() == f"{str(conv_key).strip()}#g{to_gen}"

    def _valid_soft_guards(args: Mapping[str, Any]) -> bool:
        tier = str(args.get("trigger_tier") or "").strip().lower()
        if tier not in CHANNEL_ROLLOVER_TRIGGER_TIERS:
            return False
        if tier == "soft":
            if bool(args.get("has_active_dispatches")):
                return False
            if bool(args.get("has_pending_decisions")):
                return False
        return True

    def _valid_handoff_budget(ctx: Mapping[str, Any]) -> bool:
        raw_chars = ctx.get("handoff_artifact_chars")
        if raw_chars is None:
            res = ctx.get("result")
            if isinstance(res, Mapping):
                raw_chars = res.get("handoff_artifact_chars")
        if raw_chars is None:
            return True
        return (
            isinstance(raw_chars, int)
            and not isinstance(raw_chars, bool)
            and 0 <= raw_chars <= max_handoff_chars
        )

    def _valid_zero_llm(ctx: Mapping[str, Any]) -> bool:
        llm_calls = ctx.get("llm_calls")
        if llm_calls is None:
            res = ctx.get("result")
            if isinstance(res, Mapping):
                llm_calls = res.get("llm_calls")
        if llm_calls is None:
            return True
        return (
            isinstance(llm_calls, int)
            and not isinstance(llm_calls, bool)
            and llm_calls == 0
        )

    def _post_rollover_ok(ctx: Mapping[str, Any]) -> bool:
        res = ctx.get("result")
        if not isinstance(res, Mapping):
            return False
        if int(res.get("active_generation", -1)) != int(ctx["to_generation"]):
            return False
        if str(res.get("slot_key") or "").strip() != str(ctx["slot_key"]).strip():
            return False
        rel_kind = res.get("relation_kind", "handoff")
        return rel_kind == "handoff"

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "rollover_channel_session",
        preconditions=(
            ConditionCheck(
                description="conv_key, from_session_id, slot_key, and reason MUST be non-empty strings.",
                predicate=lambda args: (
                    _non_empty_str(args.get("conv_key"))
                    and _non_empty_str(args.get("from_session_id"))
                    and _non_empty_str(args.get("slot_key"))
                    and _non_empty_str(args.get("reason"))
                ),
            ),
            ConditionCheck(
                description="from_generation >= 1, to_generation == from_generation + 1, and slot_key == f'{conv_key}#g{to_generation}'.",
                predicate=_valid_generation_advance,
            ),
            ConditionCheck(
                description="carry_handoff_context MUST be a bool and old_turn_drained MUST be True.",
                predicate=lambda args: (
                    isinstance(args.get("carry_handoff_context"), bool)
                    and args.get("old_turn_drained") is True
                ),
            ),
            ConditionCheck(
                description="trigger_tier MUST be in {'soft', 'hard', 'manual'}; soft rollover MUST defer when active dispatches or pending decisions exist.",
                predicate=_valid_soft_guards,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Channel session rollover MUST remain strictly zero-LLM (llm_calls == 0).",
                predicate=_valid_zero_llm,
            ),
            ConditionCheck(
                description=f"SessionHandoffArtifact length MUST NOT exceed {max_handoff_chars} chars.",
                predicate=_valid_handoff_budget,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Result advances active_generation, binds expected slot_key, and uses relation_kind == 'handoff'.",
                predicate=_post_rollover_ok,
            ),
        ),
        input_types={
            "conv_key": str,
            "from_session_id": str,
            "from_generation": int,
            "to_generation": int,
            "slot_key": str,
            "carry_handoff_context": bool,
            "reason": str,
            "trigger_tier": str,
            "old_turn_drained": bool,
            "has_active_dispatches": bool,
            "has_pending_decisions": bool,
        },
        return_type=dict,
    )


# ============================================================================
# Channel Tenant Trust Tier & Outbound Unification Governance (v1.9.0)
# ============================================================================

class ChannelTenantTrustTier(StrEnum):
    """Anti-rigid tenant trust tier attached to ``CommunicationChannel`` (~R, v1.9.0).

    Fail-Closed: missing or unrecognized values MUST always resolve to ``unclassified``.
    """

    UNCLASSIFIED = "unclassified"
    OWNER_INTERNAL = "owner_internal"
    EXTERNAL_CLIENT = "external_client"


CHANNEL_TENANT_TRUST_TIERS: tuple[str, ...] = (
    ChannelTenantTrustTier.UNCLASSIFIED.value,
    ChannelTenantTrustTier.OWNER_INTERNAL.value,
    ChannelTenantTrustTier.EXTERNAL_CLIENT.value,
)
DEFAULT_CHANNEL_TENANT_TRUST_TIER: str = ChannelTenantTrustTier.UNCLASSIFIED.value
RESTRICTED_TENANT_TRUST_TIERS: frozenset[str] = frozenset(
    {
        ChannelTenantTrustTier.UNCLASSIFIED.value,
        ChannelTenantTrustTier.EXTERNAL_CLIENT.value,
    }
)
CHANNEL_REPLY_SCOPES: tuple[str, ...] = ("in_session", "cross_context")


class ChannelReplyStyle(StrEnum):
    """Channel-native reply presentation style (v1.9.0 Step 2)."""

    CARD = "card"
    CHAT = "chat"


CHANNEL_REPLY_STYLES: tuple[str, ...] = (
    ChannelReplyStyle.CARD.value,
    ChannelReplyStyle.CHAT.value,
)
DEFAULT_CHANNEL_REPLY_STYLE: str = ChannelReplyStyle.CARD.value


def normalize_reply_style(raw: object) -> str | None:
    """Normalize an explicit channel reply_style override ('card' | 'chat' | None)."""
    text = str(raw or "").strip().lower()
    if not text or text == "auto":
        return None
    if text in CHANNEL_REPLY_STYLES:
        return text
    return None


def resolve_effective_reply_style(
    configured_style: object = None,
    *,
    tenant_trust_tier: object = None,
    employee_audience: object = None,
) -> str:
    """Resolve effective channel reply_style (explicit override > audience preset).

    PM-RELEASE-20261230-FEISHU-OUTBOUND-UNIFY-1 Decision #3:
    - Explicit channel ``reply_style`` (``'chat'`` or ``'card'``) always wins.
    - External client channel (``tenant_trust_tier == 'external_client'``) or
      external client employee (``employee_audience == 'external_client'``) -> ``'chat'``.
    - Owner internal or unclassified channel with non-external employee -> ``'card'``.
    """
    explicit = normalize_reply_style(configured_style)
    if explicit is not None:
        return explicit
    tier = normalize_tenant_trust_tier(tenant_trust_tier)
    aud = str(employee_audience or "").strip().lower()
    if tier == ChannelTenantTrustTier.EXTERNAL_CLIENT.value or aud == "external_client":
        return ChannelReplyStyle.CHAT.value
    return ChannelReplyStyle.CARD.value

_TENANT_TRUST_RANK: dict[str, int] = {
    ChannelTenantTrustTier.EXTERNAL_CLIENT.value: 0,
    ChannelTenantTrustTier.UNCLASSIFIED.value: 1,
    ChannelTenantTrustTier.OWNER_INTERNAL.value: 2,
}


def normalize_tenant_trust_tier(raw: object) -> str:
    """Normalize a tenant trust tier strictly Fail-Closed (unknown/empty -> 'unclassified')."""
    text = str(raw or "").strip().lower()
    if text in _TENANT_TRUST_RANK:
        return text
    return DEFAULT_CHANNEL_TENANT_TRUST_TIER


def is_restricted_tenant_tier(tier: object) -> bool:
    """Return True iff the tier is locked to in-session replies (external_client | unclassified)."""
    return normalize_tenant_trust_tier(tier) in RESTRICTED_TENANT_TRUST_TIERS


def effective_tenant_trust_tier(
    *tiers: object,
    employee_audience: object = None,
) -> str:
    """Compute the strictest intersection of all supplied tenant trust tiers and employee audience.

    - ``external_client`` (strictest) < ``unclassified`` < ``owner_internal`` (most permissive).
    - Missing/invalid tier inputs always evaluate as ``unclassified`` (Fail-Closed).
    - Employee audience ``external_client`` always tightens the result to ``external_client``.
    """
    candidates: list[str] = [normalize_tenant_trust_tier(t) for t in tiers]
    if not candidates:
        candidates.append(DEFAULT_CHANNEL_TENANT_TRUST_TIER)
    aud = str(employee_audience or "").strip().lower()
    if aud == "external_client":
        candidates.append(ChannelTenantTrustTier.EXTERNAL_CLIENT.value)
    return min(candidates, key=lambda t: _TENANT_TRUST_RANK[t])


def build_reply_to_inbound_channel_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the activated `reply_to_inbound_channel` kinetic action contract (v1.5.0 → v1.9.0)."""

    def _channel_matches_source(args: Mapping[str, Any]) -> bool:
        ch = str(args.get("channel_id") or "").strip()
        src = args.get("source_channel_id")
        if not ch:
            return False
        if src is None or not str(src).strip():
            return True
        return ch == str(src).strip()

    def _tenant_outbound_lock_ok(args: Mapping[str, Any]) -> bool:
        raw_tier = args.get("tenant_trust_tier")
        if raw_tier is None:
            return True
        tier = normalize_tenant_trust_tier(raw_tier)
        if not is_restricted_tenant_tier(tier):
            return True
        scope = str(args.get("reply_scope") or "in_session").strip().lower()
        if scope != "in_session":
            return False
        req_prof = args.get("requested_secret_profile")
        src_prof = args.get("source_secret_profile")
        if req_prof is not None or src_prof is not None:
            clean_req = str(req_prof or "").strip()
            clean_src = str(src_prof or "").strip()
            if clean_req != clean_src:
                return False
        return True

    def _fallback_blocks_attachments(args: Mapping[str, Any]) -> bool:
        is_fallback = bool(args.get("is_fallback_session")) or (
            str(args.get("conv_key") or "").strip() == "__fallback__"
        )
        if not is_fallback:
            return True
        attachments = args.get("attachments")
        return not attachments

    def _no_secret_or_forbidden_paths(ctx: Mapping[str, Any]) -> bool:
        payload = ctx.get("reply_payload")
        if not isinstance(payload, str):
            return False
        if _SECRET_LEAK_PATTERN.search(payload):
            return False
        supports_uri = ctx.get("supports_file_uri")
        return not (supports_uri is False and _LOCAL_HOME_PATH_RE.search(payload))

    def _post_delivery_event_ok(ctx: Mapping[str, Any]) -> bool:
        res = ctx.get("result")
        valid_events = {"outbound_reply_delivered", "outbound_intermediate_reply_delivered"}
        if isinstance(res, Event):
            return res.event_type in valid_events
        if isinstance(res, Mapping):
            evt_type = res.get("event_type", "outbound_reply_delivered")
            return evt_type in valid_events
        return False

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "reply_to_inbound_channel",
        preconditions=(
            ConditionCheck(
                description="channel_id and inbound_message_id MUST be non-empty strings and match source_channel_id when provided.",
                predicate=lambda args: (
                    isinstance(args.get("channel_id"), str)
                    and isinstance(args.get("inbound_message_id"), str)
                    and bool(str(args.get("inbound_message_id") or "").strip())
                    and _channel_matches_source(args)
                ),
            ),
            ConditionCheck(
                description="reply_payload MUST be a string.",
                predicate=lambda args: isinstance(args.get("reply_payload"), str),
            ),
            ConditionCheck(
                description="SEC-E01: __fallback__ sessions MUST NOT deliver business attachments.",
                predicate=_fallback_blocks_attachments,
            ),
            ConditionCheck(
                description="Restricted tenant sessions (external_client | unclassified) MUST stay in_session with matching source_secret_profile.",
                predicate=_tenant_outbound_lock_ok,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="reply_payload MUST NOT leak secrets, and channels with supports_file_uri == False MUST NOT receive raw file:// or local .frago paths.",
                predicate=_no_secret_or_forbidden_paths,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Emits or returns an outbound_reply_delivered or outbound_intermediate_reply_delivered outcome.",
                predicate=_post_delivery_event_ok,
            ),
        ),
        input_types={
            "channel_id": str,
            "inbound_message_id": str,
            "reply_payload": str,
        },
        return_type=None,
    )


# ============================================================================
# Serverless Gist Chat (`frago whisper`) Kinetic Contracts (v1.6.0)
# ============================================================================

_WHISPER_FORBIDDEN_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "github_token",
        "token",
        "hs_key",
        "hs_key_b64",
        "a_eph_priv",
        "a_eph_priv_b64",
        "b_eph_priv",
        "b_eph_priv_b64",
        "k_a2b",
        "k_a2b_b64",
        "k_b2a",
        "k_b2a_b64",
        "private_key",
    }
)


def _whisper_result_has_no_secrets(ctx: Mapping[str, Any]) -> bool:
    res = ctx.get("result")
    if not isinstance(res, Mapping):
        return False
    lowered_keys = {str(k).strip().lower() for k in res}
    if lowered_keys & _WHISPER_FORBIDDEN_SECRET_KEYS:
        return False
    serialized = json.dumps(res, ensure_ascii=False, default=str)
    return not bool(_SECRET_LEAK_PATTERN.search(serialized))


def build_create_serverless_invite_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `create_serverless_invite` pure kinetic contract (v1.6.0 Gate 3)."""
    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "create_serverless_invite",
        preconditions=(
            ConditionCheck(
                description="has_gist_auth MUST be True.",
                predicate=lambda args: args.get("has_gist_auth") is True,
            ),
            ConditionCheck(
                description="ttl_seconds MUST be an integer > 0.",
                predicate=lambda args: (
                    isinstance(args.get("ttl_seconds"), int)
                    and not isinstance(args.get("ttl_seconds"), bool)
                    and int(args["ttl_seconds"]) > 0
                ),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Result MUST NOT expose github_token, hs_key, or private keys.",
                predicate=lambda ctx: "result" not in ctx or _whisper_result_has_no_secrets(ctx),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns a dict/mapping without secret leakage.",
                predicate=_whisper_result_has_no_secrets,
            ),
        ),
        input_types={"has_gist_auth": bool, "ttl_seconds": int},
        return_type=dict,
    )


def build_accept_serverless_invite_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `accept_serverless_invite` pure kinetic contract (v1.6.0 Gate 3)."""
    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "accept_serverless_invite",
        preconditions=(
            ConditionCheck(
                description="has_gist_auth MUST be True.",
                predicate=lambda args: args.get("has_gist_auth") is True,
            ),
            ConditionCheck(
                description="invite_valid MUST be True.",
                predicate=lambda args: args.get("invite_valid") is True,
            ),
            ConditionCheck(
                description="peer_allowed MUST be True.",
                predicate=lambda args: args.get("peer_allowed") is True,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Acceptor MUST NOT leak or persist hs_key or b_eph_priv.",
                predicate=lambda ctx: "result" not in ctx or _whisper_result_has_no_secrets(ctx),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns validated join outcome without secret leakage.",
                predicate=_whisper_result_has_no_secrets,
            ),
        ),
        input_types={"has_gist_auth": bool, "invite_valid": bool, "peer_allowed": bool},
        return_type=dict,
    )


def build_confirm_serverless_handshake_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `confirm_serverless_handshake` pure kinetic contract encoding 1A guardrails (v1.6.0 Gate 3)."""

    def _valid_1a_confirmation(args: Mapping[str, Any]) -> bool:
        expected_peer = str(args.get("expected_peer") or "").strip()
        prior_state = str(args.get("prior_state") or "").strip()
        if expected_peer:
            return (
                args.get("comment_author_matches_expected") is True
                and prior_state in {"awaiting_handshake", "awaiting_confirmation"}
            )
        return (
            args.get("explicit_owner_confirmed") is True
            and prior_state == "awaiting_confirmation"
        )

    def _post_confirmed(ctx: Mapping[str, Any]) -> bool:
        if not _whisper_result_has_no_secrets(ctx):
            return False
        res = ctx.get("result")
        assert isinstance(res, Mapping)
        state = res.get("state")
        return state is None or state == "active"

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "confirm_serverless_handshake",
        preconditions=(
            ConditionCheck(
                description="channel_id MUST be non-empty.",
                predicate=lambda args: bool(str(args.get("channel_id") or "").strip()),
            ),
            ConditionCheck(
                description="1A guardrail: locked mode requires expected_peer match; open mode requires explicit_owner_confirmed and prior_state == 'awaiting_confirmation'.",
                predicate=_valid_1a_confirmation,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Confirmation MUST NOT expose secrets in contract output.",
                predicate=lambda ctx: "result" not in ctx or _whisper_result_has_no_secrets(ctx),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Confirmed channel transitions to 'active' with zero secret leaks.",
                predicate=_post_confirmed,
            ),
        ),
        input_types={
            "channel_id": str,
            "expected_peer": str,
            "comment_author_matches_expected": bool,
            "explicit_owner_confirmed": bool,
            "prior_state": str,
        },
        return_type=dict,
    )


def build_send_serverless_message_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `send_serverless_message` pure kinetic contract (v1.6.0 Gate 3)."""
    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "send_serverless_message",
        preconditions=(
            ConditionCheck(
                description="channel_id MUST be non-empty.",
                predicate=lambda args: bool(str(args.get("channel_id") or "").strip()),
            ),
            ConditionCheck(
                description="prior_state MUST equal 'active' before sending.",
                predicate=lambda args: str(args.get("prior_state") or "").strip() == "active",
            ),
            ConditionCheck(
                description="plaintext_non_empty MUST be True.",
                predicate=lambda args: args.get("plaintext_non_empty") is True,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Send output MUST NOT leak keys or tokens.",
                predicate=lambda ctx: "result" not in ctx or _whisper_result_has_no_secrets(ctx),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns dict result with zero secret leakage.",
                predicate=_whisper_result_has_no_secrets,
            ),
        ),
        input_types={
            "channel_id": str,
            "prior_state": str,
            "plaintext_non_empty": bool,
        },
        return_type=dict,
    )


def build_close_serverless_channel_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `close_serverless_channel` pure kinetic contract (v1.6.0 Gate 3)."""

    def _post_closed(ctx: Mapping[str, Any]) -> bool:
        if not _whisper_result_has_no_secrets(ctx):
            return False
        res = ctx.get("result")
        assert isinstance(res, Mapping)
        state = res.get("state")
        return state is None or state == "closed"

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "close_serverless_channel",
        preconditions=(
            ConditionCheck(
                description="channel_id MUST be non-empty.",
                predicate=lambda args: bool(str(args.get("channel_id") or "").strip()),
            ),
            ConditionCheck(
                description="prior_state MUST NOT already be in {'closed', 'revoked'}.",
                predicate=lambda args: str(args.get("prior_state") or "").strip() not in {"closed", "revoked"},
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Closed channel projection MUST NOT leak secrets.",
                predicate=lambda ctx: "result" not in ctx or _whisper_result_has_no_secrets(ctx),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Channel transitions to 'closed' with zero secret leaks.",
                predicate=_post_closed,
            ),
        ),
        input_types={"channel_id": str, "prior_state": str},
        return_type=dict,
    )


def channel_auto_supersedes_decision_cards(
    channel: str | None,
    *,
    conv_key: str | None = None,
    source: str | None = None,
    introspector: OntologyIntrospector | None = None,
) -> bool:
    """依据本体唯一真源 ``ChannelRenderingCapability`` 判断该渠道是否随新消息自动作废旧决策卡。

    - 外部异步消息渠道（如 ``feishu`` / ``feishu:<profile>`` 与 ``default``）：返回 ``False``，
      确保群聊与私聊中的待决交互卡（含指定人卡、全员会签卡、定时推卡）不会因新发言或同会话其他卡片回执被误洗失效；
    - 单人线性工作台会话（``webui`` / 无外部渠道的 ``source == 'session'`` 影子）：返回 ``True``。
    """
    insp = introspector if introspector is not None else get_default_introspector()
    cap_cls = insp.get_domain_class("ChannelRenderingCapability") or {}
    profiles = cap_cls.get("channel_profiles") or {}

    raw_ch = (channel or "").strip().lower()
    raw_ck = (conv_key or "").strip().lower()
    raw_src = (source or "").strip().lower()

    def _infer_from_conv_key(ck: str) -> str | None:
        if not ck:
            return None
        base = ck.split(":", 1)[0].strip()
        if base in {"feishu", "lark"} or base.startswith("feishu"):
            return "feishu"
        if base in {"webui", "web", "workbench"}:
            return "webui"
        if base in profiles:
            return base
        return None

    if raw_ch:
        base = raw_ch.split(":", 1)[0].strip()
        if base in {"feishu", "lark"} or base.startswith("feishu"):
            family = "feishu"
        elif base in {"webui", "web", "workbench"}:
            family = "webui"
        elif base == "cli":
            inferred = _infer_from_conv_key(raw_ck)
            if inferred is not None:
                family = inferred
            elif raw_src == "channel_card":
                family = "default"
            else:
                family = "webui"
        else:
            family = base if base in profiles else "default"
    else:
        inferred = _infer_from_conv_key(raw_ck)
        if inferred is not None:
            family = inferred
        elif raw_src == "channel_card":
            family = "default"
        else:
            family = "webui"

    profile = profiles.get(family) or profiles.get("default") or {}
    return bool(profile.get("decision_card_auto_supersede_on_new_message", family == "webui"))


def build_reconcile_placeholder_handle_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build `reconcile_placeholder_handle` kinetic contract (Top-1 Gate 3)."""

    def _not_same(args: Mapping[str, Any]) -> bool:
        h = str(args.get("handle_id") or "").strip()
        c = str(args.get("canonical_session_id") or "").strip()
        return bool(h and c and h != c)

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "reconcile_placeholder_handle",
        preconditions=(
            ConditionCheck(
                description="handle_id and canonical_session_id MUST be non-empty and distinct.",
                predicate=_not_same,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Old placeholder handle transitions to terminal cancelled state and never overwrites a terminal canonical session.",
                predicate=lambda ctx: "result" not in ctx
                or (
                    isinstance(ctx.get("result"), Mapping)
                    and ctx["result"].get("handle_closed_state") in {"cancelled", "not_found", "already_terminal"}
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns structured closure receipt.",
                predicate=lambda ctx: isinstance(ctx.get("result"), Mapping)
                and bool(ctx["result"].get("canonical_session_id")),
            ),
        ),
        input_types={"handle_id": str, "canonical_session_id": str},
        return_type=dict,
    )


def build_sync_session_index_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build `sync_session_index` kinetic contract (Top-1 Gate 3)."""
    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "sync_session_index",
        preconditions=(
            ConditionCheck(
                description="mode MUST be 'incremental' or 'full'.",
                predicate=lambda args: str(args.get("mode") or "").strip() in {"incremental", "full"},
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Projected health status MUST stay in closed set.",
                predicate=lambda ctx: "result" not in ctx
                or (
                    isinstance(ctx.get("result"), Mapping)
                    and ctx["result"].get("status") in {"healthy", "lagging", "stalled", "syncing"}
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns SessionIndexHealthProjection dict with monotonic sync_rev.",
                predicate=lambda ctx: isinstance(ctx.get("result"), Mapping)
                and isinstance(ctx["result"].get("sync_rev"), int),
            ),
        ),
        input_types={"mode": str},
        return_type=dict,
    )


def build_reconcile_stalled_sessions_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build `reconcile_stalled_sessions` kinetic contract (Top-1 Gate 3)."""
    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "reconcile_stalled_sessions",
        preconditions=(
            ConditionCheck(
                description="apply flag MUST be a boolean.",
                predicate=lambda args: isinstance(args.get("apply"), bool),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Physically live sessions are 100% exempt from zombie closure.",
                predicate=lambda ctx: "result" not in ctx
                or (
                    isinstance(ctx.get("result"), Mapping)
                    and not (
                        set(ctx["result"].get("reconciled_ids") or ())
                        & set(ctx["result"].get("skipped_live_ids") or ())
                    )
                ),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns structured 3-tier reconciliation summary.",
                predicate=lambda ctx: isinstance(ctx.get("result"), Mapping)
                and isinstance(ctx["result"].get("tiers"), Mapping),
            ),
        ),
        input_types={"apply": bool},
        return_type=dict,
    )


def build_recheck_proxy_path_advisory_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `recheck_proxy_path_advisory` kinetic action contract (Top-2 Gate 3)."""

    def _result_valid(ctx: Mapping[str, Any]) -> bool:
        res = ctx.get("result")
        if not isinstance(res, Mapping):
            return False
        if res.get("status") not in {"ok", "expiring_soon", "expired", "check_degraded"}:
            return False
        if res.get("severity") not in {"none", "advisory", "urgent", "expired"}:
            return False
        for conn in res.get("affected_connections") or ():
            if isinstance(conn, Mapping):
                host = str(conn.get("host_masked") or "")
                if host.startswith(("/", "~", "\\")) or "@" in host:
                    return False
        return True

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "recheck_proxy_path_advisory",
        preconditions=(
            ConditionCheck(
                description="force_refresh MUST be a bool.",
                predicate=lambda args: isinstance(args.get("force_refresh"), bool),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Projected proxy advisory MUST NOT expose local paths or credentials.",
                predicate=lambda ctx: "result" not in ctx or _result_valid(ctx),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns valid ProxyPathAdvisoryProjection closed-set status and severity.",
                predicate=_result_valid,
            ),
        ),
        input_types={"force_refresh": bool},
        return_type=dict,
    )


def build_adopt_orphan_dispatch_watcher_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `adopt_orphan_dispatch_watcher` contract (Top-3 cross-restart server ownership)."""
    from frago.ontology.projectors import CALLBACK_DELIVERY_STATES

    terminal_job_statuses = frozenset({"completed", "failed", "superseded", "cancelled"})

    def _norm(val: Any) -> str:
        return str(val or "").strip().lower()

    def _prior_adoptable(args: Mapping[str, Any]) -> bool:
        p_ds = _norm(args.get("prior_delivery_state"))
        p_st = _norm(args.get("prior_job_status"))
        if p_ds not in CALLBACK_DELIVERY_STATES or p_ds == "delivered":
            return False
        return bool(p_st and p_st not in terminal_job_statuses)

    def _post_adopted(ctx: Mapping[str, Any]) -> bool:
        res = ctx.get("result")
        if not isinstance(res, Mapping):
            return False
        return (
            res.get("watcher_ownership") == "server_adopted"
            and bool(str(res.get("owner_boot_id") or "").strip())
            and bool(str(res.get("adopted_at") or "").strip())
        )

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "adopt_orphan_dispatch_watcher",
        preconditions=(
            ConditionCheck(
                description="job_id MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("job_id") or "").strip()),
            ),
            ConditionCheck(
                description="new_owner_boot_id MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("new_owner_boot_id") or "").strip()),
            ),
            ConditionCheck(
                description="prior_delivery_state MUST NOT be 'delivered' and prior_job_status MUST NOT be terminal.",
                predicate=_prior_adoptable,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Server adoption NEVER downgrades a delivered job.",
                predicate=lambda args: _norm(args.get("prior_delivery_state")) != "delivered",
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Job transitions watcher_ownership to 'server_adopted' with owner_boot_id and adopted_at.",
                predicate=_post_adopted,
            ),
        ),
    )


def build_validate_worker_resume_target_boundary_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `validate_worker_resume_target_boundary` contract (Top-3 pre-submit hard block)."""

    def _boundary_ok(args: Mapping[str, Any]) -> bool:
        if bool(args.get("allow_override")):
            return True
        target_emp = str(args.get("target_employee_id") or "").strip()
        return not target_emp

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "validate_worker_resume_target_boundary",
        preconditions=(
            ConditionCheck(
                description="target_session_id MUST be a non-empty string.",
                predicate=lambda args: bool(str(args.get("target_session_id") or "").strip()),
            ),
            ConditionCheck(
                description="worker/resume MUST NOT target an employee-owned session unless explicitly overridden.",
                predicate=_boundary_ok,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Employee-owned sessions are NEVER silently hijacked by generic worker/resume channels.",
                predicate=_boundary_ok,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns boundary validation dict with allowed flag.",
                predicate=lambda ctx: isinstance(ctx.get("result"), Mapping)
                and "allowed" in ctx["result"],
            ),
        ),
    )


# ============================================================================
# Host Resource Boundary Management Policy, Pressure State & Contracts (v1.8.0)
# ============================================================================


class HostResourcePressureLevel(StrEnum):
    L0_NORMAL = "L0_normal"
    L1_WARNING = "L1_warning"
    L2_THROTTLE = "L2_throttle"
    L3_CRITICAL = "L3_critical"


HOST_RESOURCE_PRESSURE_STATES: tuple[str, ...] = tuple(
    _get_domain_spec("HostResourcePressureState").get("allowed_values")
    or tuple(s.value for s in HostResourcePressureLevel)
)
DISPATCH_ADMISSION_PRIORITIES: tuple[str, ...] = ("P0", "P1", "P2", "P3", "P4")
DISPATCH_EXEMPT_PRIORITIES: frozenset[str] = frozenset({"P0", "P1"})
DISPATCH_CONTROLLED_PRIORITIES: tuple[str, ...] = ("P2", "P3", "P4")

_DEFAULT_HOST_RESOURCE_BOUNDARY_FALLBACK: dict[str, Any] = {
    "soft_memory_ratio": 0.60,
    "l1_enter_ratio": 0.50,
    "l1_exit_ratio": 0.45,
    "l2_enter_ratio": 0.60,
    "l2_exit_ratio": 0.52,
    "l3_enter_ratio": 0.75,
    "l3_exit_ratio": 0.60,
    "sample_interval_s": 5.0,
    "escalation_consecutive_samples": 2,
    "deescalation_consecutive_samples": 6,
    "l3_deescalation_consecutive_samples": 9,
    "host_swap_warning_ratio": 0.80,
    "host_free_warning_ratio": 0.20,
    "host_swap_critical_ratio": 0.90,
    "host_free_critical_ratio": 0.10,
    "l0_concurrency_formula": "max(3, floor(total_memory_gib / 4))",
    "l1_p2_concurrency_ratio": 0.5,
    "cft_l2_idle_sleep_secs": 180.0,
    "cft_l3_idle_sleep_secs": 0.0,
    "include_managed_cft_in_self_memory": True,
    "exclude_attached_daily_browser": True,
    "idle_reclaim_cooling_secs": {
        "L0_normal": {"normal": 1800.0, "worker": 300.0, "grace": 120.0},
        "L1_warning": {"normal": 300.0, "worker": 60.0, "grace": 60.0},
        "L2_throttle": {"normal": 30.0, "worker": 30.0, "grace": 30.0},
        "L3_critical": {"normal": 15.0, "worker": 15.0, "grace": 15.0},
    },
    "priority_levels": list(DISPATCH_ADMISSION_PRIORITIES),
    "exempt_priorities": ["P0", "P1"],
    "controlled_priorities": ["P2", "P3", "P4"],
    "macos_memory_metric": "phys_footprint",
    "linux_memory_metric": "pss_plus_private_swap",
    "windows_memory_metric": "private_working_set",
}
HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS: Mapping[str, Any] = {
    **_DEFAULT_HOST_RESOURCE_BOUNDARY_FALLBACK,
    **dict(_get_domain_spec("HostResourceBoundaryPolicy").get("defaults") or {}),
}


def compute_l0_concurrency_limit(total_memory_gib: float) -> int:
    """Compute adaptive L0 steady-state concurrency cap: `max(3, floor(total_memory_gib / 4))`."""
    import math

    if not isinstance(total_memory_gib, (int, float)) or isinstance(total_memory_gib, bool):
        return 3
    if total_memory_gib <= 0:
        return 3
    return max(3, math.floor(float(total_memory_gib) / 4.0))


def compute_l1_p2_concurrency_limit(total_memory_gib: float) -> int:
    """Compute L1 warning-tier P2 concurrency quota (half of L0 limit, minimum 1)."""
    ratio = float(HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS.get("l1_p2_concurrency_ratio", 0.5))
    l0 = compute_l0_concurrency_limit(total_memory_gib)
    return max(1, int(l0 * ratio))


def resolve_idle_reclaim_cooling_secs(
    pressure_state: str,
    *,
    is_worker: bool = False,
    default_normal_secs: float | None = None,
    default_worker_secs: float | None = None,
    default_grace_secs: float | None = None,
) -> tuple[float, float]:
    """Return `(idle_timeout_secs, observed_cooling_grace_secs)` for the given pressure tier.

    Pure policy projection: never weakens safety guards, only tightens cooling thresholds.
    """
    state = str(pressure_state or HostResourcePressureLevel.L0_NORMAL.value).strip()
    tiers = HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS.get("idle_reclaim_cooling_secs") or {}
    tier_cfg = tiers.get(state) if isinstance(tiers, Mapping) else None
    if not isinstance(tier_cfg, Mapping):
        tier_cfg = _DEFAULT_HOST_RESOURCE_BOUNDARY_FALLBACK["idle_reclaim_cooling_secs"]["L0_normal"]

    if state == HostResourcePressureLevel.L0_NORMAL.value:
        base_normal = float(default_normal_secs) if default_normal_secs is not None else float(tier_cfg.get("normal", 1800.0))
        base_worker = float(default_worker_secs) if default_worker_secs is not None else float(tier_cfg.get("worker", 300.0))
        base_grace = float(default_grace_secs) if default_grace_secs is not None else float(tier_cfg.get("grace", 120.0))
        return (base_worker if is_worker else base_normal), base_grace

    tier_normal = float(tier_cfg.get("normal", 300.0))
    tier_worker = float(tier_cfg.get("worker", 60.0))
    tier_grace = float(tier_cfg.get("grace", 30.0))
    timeout = tier_worker if is_worker else tier_normal
    if default_normal_secs is not None and not is_worker:
        timeout = min(timeout, float(default_normal_secs))
    if default_worker_secs is not None and is_worker:
        timeout = min(timeout, float(default_worker_secs))
    grace = min(tier_grace, float(default_grace_secs)) if default_grace_secs is not None else tier_grace
    return timeout, grace


def build_admit_or_queue_dispatch_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `admit_or_queue_dispatch` pure kinetic action contract (Gate 3)."""

    def _valid_priority(args: Mapping[str, Any]) -> bool:
        return str(args.get("priority") or "").strip() in DISPATCH_ADMISSION_PRIORITIES

    def _valid_pressure(args: Mapping[str, Any]) -> bool:
        return str(args.get("pressure_state") or "").strip() in HOST_RESOURCE_PRESSURE_STATES

    def _valid_counts(args: Mapping[str, Any]) -> bool:
        active = args.get("active_background_count")
        limit = args.get("concurrency_limit")
        return (
            isinstance(active, int)
            and not isinstance(active, bool)
            and active >= 0
            and isinstance(limit, int)
            and not isinstance(limit, bool)
            and limit >= 1
        )

    def _p0_p1_never_queued(ctx: Mapping[str, Any]) -> bool:
        priority = str(ctx.get("priority") or "").strip()
        if ctx.get("force_queue") is True and priority in DISPATCH_EXEMPT_PRIORITIES:
            return False
        if "result" not in ctx:
            return True
        res = ctx["result"]
        if not isinstance(res, Mapping):
            return False
        decision = str(res.get("decision") or "").strip()
        if decision not in {"admit", "queue"}:
            return False
        if priority in DISPATCH_EXEMPT_PRIORITIES:
            return decision == "admit"
        return True

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "admit_or_queue_dispatch",
        preconditions=(
            ConditionCheck(
                description="priority MUST be in {'P0', 'P1', 'P2', 'P3', 'P4'}.",
                predicate=_valid_priority,
            ),
            ConditionCheck(
                description="pressure_state MUST be in {'L0_normal', 'L1_warning', 'L2_throttle', 'L3_critical'}.",
                predicate=_valid_pressure,
            ),
            ConditionCheck(
                description="active_background_count >= 0 and concurrency_limit >= 1.",
                predicate=_valid_counts,
            ),
            ConditionCheck(
                description="P0 (human/channel) and P1 (completed callback) MUST NEVER be forced into queue.",
                predicate=lambda args: not (
                    args.get("force_queue") is True
                    and str(args.get("priority") or "").strip() in DISPATCH_EXEMPT_PRIORITIES
                ),
            ),
        ),
        invariants=(
            ConditionCheck(
                description="P0 and P1 ALWAYS resolve to decision == 'admit' across all pressure states.",
                predicate=_p0_p1_never_queued,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns mapping with decision in {'admit', 'queue'} and non-empty reason.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and str(ctx["result"].get("decision") or "").strip() in {"admit", "queue"}
                    and bool(str(ctx["result"].get("reason") or "").strip())
                ),
            ),
        ),
        input_types={
            "priority": str,
            "pressure_state": str,
            "active_background_count": int,
            "concurrency_limit": int,
            "reuses_idle_resident": bool,
        },
        return_type=dict,
    )


def build_dequeue_dispatch_run_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `dequeue_dispatch_run` pure kinetic action contract (Gate 3)."""

    def _l2_serial_floor(args: Mapping[str, Any]) -> bool:
        state = str(args.get("pressure_state") or "").strip()
        if state == HostResourcePressureLevel.L3_CRITICAL.value:
            return False
        if state == HostResourcePressureLevel.L2_THROTTLE.value:
            return int(args.get("active_background_count", 1)) == 0
        return state in HOST_RESOURCE_PRESSURE_STATES

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "dequeue_dispatch_run",
        preconditions=(
            ConditionCheck(
                description="job_id MUST be non-empty and prior_state MUST equal 'queued'.",
                predicate=lambda args: (
                    bool(str(args.get("job_id") or "").strip())
                    and str(args.get("prior_state") or "").strip() == "queued"
                ),
            ),
            ConditionCheck(
                description="priority MUST be in {'P2', 'P3', 'P4'}.",
                predicate=lambda args: str(args.get("priority") or "").strip() in DISPATCH_CONTROLLED_PRIORITIES,
            ),
            ConditionCheck(
                description="Dequeue is forbidden at L3_critical and requires active_background_count == 0 at L2_throttle.",
                predicate=_l2_serial_floor,
            ),
        ),
        invariants=(),
        postconditions=(
            ConditionCheck(
                description="Returns mapping transitioning state to 'running'.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and str(ctx["result"].get("state") or "").strip() == "running"
                ),
            ),
        ),
        input_types={
            "job_id": str,
            "priority": str,
            "prior_state": str,
            "pressure_state": str,
            "active_background_count": int,
        },
        return_type=dict,
    )


def build_sleep_idle_managed_browser_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `sleep_idle_managed_browser` pure kinetic action contract (Gate 3)."""
    l2_min_idle = float(HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS.get("cft_l2_idle_sleep_secs", 180.0))

    def _eligible_pressure_and_idle(args: Mapping[str, Any]) -> bool:
        state = str(args.get("pressure_state") or "").strip()
        idle_secs = args.get("idle_secs")
        if not isinstance(idle_secs, (int, float)) or isinstance(idle_secs, bool) or idle_secs < 0:
            return False
        if state == HostResourcePressureLevel.L3_CRITICAL.value:
            return True
        if state == HostResourcePressureLevel.L2_THROTTLE.value:
            return float(idle_secs) >= l2_min_idle
        return False

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "sleep_idle_managed_browser",
        preconditions=(
            ConditionCheck(
                description="profile_dir MUST be non-empty.",
                predicate=lambda args: bool(str(args.get("profile_dir") or "").strip()),
            ),
            ConditionCheck(
                description="is_managed_cft MUST be True; sleeping user daily browser is strictly forbidden.",
                predicate=lambda args: args.get("is_managed_cft") is True,
            ),
            ConditionCheck(
                description="active_call_count MUST equal 0 (cannot sleep browser with active calls).",
                predicate=lambda args: (
                    isinstance(args.get("active_call_count"), int)
                    and not isinstance(args.get("active_call_count"), bool)
                    and int(args["active_call_count"]) == 0
                ),
            ),
            ConditionCheck(
                description=f"pressure_state MUST be L2_throttle (idle >= {l2_min_idle:.0f}s) or L3_critical.",
                predicate=_eligible_pressure_and_idle,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="User daily browser is NEVER slept.",
                predicate=lambda ctx: ctx.get("is_managed_cft") is True,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Returns mapping with boolean 'slept' field.",
                predicate=lambda ctx: (
                    isinstance(ctx.get("result"), Mapping)
                    and isinstance(ctx["result"].get("slept"), bool)
                ),
            ),
        ),
        input_types={
            "profile_dir": str,
            "is_managed_cft": bool,
            "pressure_state": str,
            "idle_secs": (int, float),
            "active_call_count": int,
        },
        return_type=dict,
    )


_READINESS_FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "oauth_token",
        "access_token",
        "refresh_token",
        "private_key",
        "secret",
        "password",
        "credential",
        "credentials",
    }
)


def _mapping_contains_forbidden_keys(obj: Any, forbidden: frozenset[str]) -> bool:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if str(k).strip().lower() in forbidden:
                return True
            if _mapping_contains_forbidden_keys(v, forbidden):
                return True
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            if _mapping_contains_forbidden_keys(item, forbidden):
                return True
    return False


def build_prepare_kernel_startup_readiness_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `prepare_kernel_startup_readiness` pure kinetic contract (v1.9.0 Gate 3)."""

    def _valid_active_kernel(args: Mapping[str, Any]) -> bool:
        kernel = normalize_kernel_id(str(args.get("agent_kernel_id") or ""))
        return bool(kernel) and kernel in active_agent_kernels()

    def _valid_surface(args: Mapping[str, Any]) -> bool:
        surf = str(args.get("delivery_surface") or "").strip().lower()
        return surf in SESSION_VALID_DELIVERY_SURFACES

    def _valid_policy_version(args: Mapping[str, Any]) -> bool:
        ver = str(args.get("policy_version") or "").strip()
        return ver == KERNEL_STARTUP_POLICY_VERSION

    def _post_readiness_snapshot(ctx: Mapping[str, Any]) -> bool:
        res = ctx.get("result")
        if not isinstance(res, Mapping):
            return False
        if res.get("status") not in KERNEL_STARTUP_READINESS_STATES:
            return False
        if res.get("telemetry_enabled") is True:
            return False
        if _mapping_contains_forbidden_keys(res, _READINESS_FORBIDDEN_KEYS):
            return False
        expected_kernel = normalize_kernel_id(str(ctx.get("agent_kernel_id") or ""))
        actual_kernel = normalize_kernel_id(str(res.get("kernel") or ""))
        return actual_kernel == expected_kernel

    def _inv_policy_compliance(ctx: Mapping[str, Any]) -> bool:
        if "result" not in ctx:
            return True
        res = ctx.get("result")
        if not isinstance(res, Mapping):
            return False
        if res.get("telemetry_enabled") is True:
            return False
        return not _mapping_contains_forbidden_keys(res, _READINESS_FORBIDDEN_KEYS)

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "prepare_kernel_startup_readiness",
        preconditions=(
            ConditionCheck(
                description="agent_kernel_id MUST belong to active AgentKernel closed set.",
                predicate=_valid_active_kernel,
            ),
            ConditionCheck(
                description="delivery_surface MUST belong to DeliverySurfaceState.allowed_values.",
                predicate=_valid_surface,
            ),
            ConditionCheck(
                description=f"policy_version MUST equal KernelStartupPolicy.policy_version ({KERNEL_STARTUP_POLICY_VERSION!r}).",
                predicate=_valid_policy_version,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="KernelStartupPolicy invariant: zero telemetry opt-in and zero secret leakage.",
                predicate=_inv_policy_compliance,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Result MUST be a valid KernelStartupReadinessState snapshot dict for the requested kernel.",
                predicate=_post_readiness_snapshot,
            ),
        ),
        input_types={
            "agent_kernel_id": str,
            "cwd": str,
            "delivery_surface": str,
            "allow_config_seed": bool,
            "policy_version": str,
        },
        return_type=dict,
    )


def build_diagnose_harness_startup_block_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `diagnose_harness_startup_block` pure kinetic contract (v1.9.0 Gate 3)."""

    def _valid_kernel(args: Mapping[str, Any]) -> bool:
        kernel = normalize_kernel_id(str(args.get("agent_kernel_id") or ""))
        return bool(kernel) and kernel in SESSION_VALID_KERNELS

    def _valid_surface(args: Mapping[str, Any]) -> bool:
        surf = str(args.get("delivery_surface") or "").strip().lower()
        return surf in SESSION_VALID_DELIVERY_SURFACES

    def _valid_explicit_reason(args: Mapping[str, Any]) -> bool:
        explicit = args.get("explicit_reason_code")
        if explicit is None:
            return True
        cleaned = str(explicit).strip()
        if not cleaned:
            return True
        return cleaned in SESSION_LAUNCH_FAILURE_CODES

    def _post_diagnosis(ctx: Mapping[str, Any]) -> bool:
        res = ctx.get("result")
        if not isinstance(res, Mapping):
            return False
        code = str(res.get("reason_code") or "").strip()
        if code not in SESSION_LAUNCH_FAILURE_CODES:
            return False
        notice = str(res.get("notice") or "").strip()
        if not notice:
            return False
        return not _DIAGNOSIS_FORBIDDEN_NOTICE_RE.search(notice)

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "diagnose_harness_startup_block",
        preconditions=(
            ConditionCheck(
                description="agent_kernel_id MUST belong to AgentKernel.allowed_values.",
                predicate=_valid_kernel,
            ),
            ConditionCheck(
                description="delivery_surface MUST belong to DeliverySurfaceState.allowed_values.",
                predicate=_valid_surface,
            ),
            ConditionCheck(
                description="explicit_reason_code, when provided, MUST belong to SessionLaunchStage.failure_reason_codes.",
                predicate=_valid_explicit_reason,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Diagnosis MUST NOT leak raw paths, stack traces, or '服务启动异常'.",
                predicate=lambda ctx: "result" not in ctx or _post_diagnosis(ctx),
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Output reason_code MUST belong to SessionLaunchStage.failure_reason_codes with clean surface-adapted notice.",
                predicate=_post_diagnosis,
            ),
        ),
        input_types={
            "agent_kernel_id": str,
            "delivery_surface": str,
            "pane_tail": str,
            "exit_code": (int, type(None)),
            "explicit_reason_code": (str, type(None)),
        },
        return_type=dict,
    )


# ============================================================================
# Collaborative Decision Cloud Doc & Tenant Trust Governance (v1.10.0)
# (CHANNEL_TENANT_TRUST_TIERS is defined above in ChannelTenantTrustTier section)
# ============================================================================

COLLABORATIVE_DOC_ITEM_STATES: tuple[str, ...] = (
    "pending_human",
    "in_progress",
    "blocked",
    "completed",
    "superseded",
)

COLLABORATIVE_DOC_SECTIONS: tuple[str, ...] = (
    "pending",
    "in_progress",
    "done",
)

COLLABORATIVE_DOC_DEGRADE_LEVELS: tuple[str, ...] = (
    "L1_full_interactive",
    "L2_readonly_chat_reply",
    "L3_attachment_fallback",
)

COLLABORATIVE_DOC_OPERATIONS: tuple[str, ...] = (
    "create",
    "read_decisions",
    "update_item",
    "attach_subdoc",
    "status",
)

_COLLAB_STATE_TO_SECTION: dict[str, str] = {
    "pending_human": "pending",
    "in_progress": "in_progress",
    "blocked": "in_progress",
    "completed": "done",
    "superseded": "done",
}

_COLLAB_FORBIDDEN_LEAK_RE = re.compile(
    r"(?:app_secret|tenant_access_token|file://|/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/)"
)


def map_collab_item_state_to_section(state: str) -> str:
    """Map a `CollaborativeDocItemState` value to one of the three live-board sections."""
    key = str(state or "").strip().lower()
    if key not in _COLLAB_STATE_TO_SECTION:
        raise ValueError(
            f"Unknown CollaborativeDocItemState '{state}'; expected one of {list(COLLABORATIVE_DOC_ITEM_STATES)}."
        )
    return _COLLAB_STATE_TO_SECTION[key]


def is_cross_tenant_profile_override_allowed(
    trust_tier: str,
    session_secret_profile: str | None,
    requested_secret_profile: str | None,
) -> bool:
    """Enforce same-origin tenant & account slot isolation.

    `external_client` and `unclassified` channels MUST NEVER override `secret_profile`
    to another bot's slot — including passing an explicit empty string ``""`` (or whitespace)
    to escape from a named external bot slot back to the owner's default bot slot.

    Strictly distinguishes ``requested_secret_profile is None`` (no override requested)
    from an explicit string value (including ``""``): only when no override is requested,
    when the normalized requested slot equals the session slot, or when the channel is
    explicitly ``owner_internal`` is the call allowed.
    """
    tier = str(trust_tier or "unclassified").strip().lower() or "unclassified"
    if tier not in CHANNEL_TENANT_TRUST_TIERS:
        return False
    if requested_secret_profile is None:
        return True
    sess = str(session_secret_profile or "").strip()
    req = str(requested_secret_profile).strip()
    if req == sess:
        return True
    return tier == "owner_internal"


def requires_group_strong_auth(chat_type: str, irreversible: bool) -> bool:
    """Return True when a group-chat doc checkbox MUST fall back to strong identity auth."""
    if not irreversible:
        return False
    return str(chat_type or "").strip().lower() != "p2p"


def build_sync_collaborative_decision_doc_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `sync_collaborative_decision_doc` kinetic action contract (v1.10.0)."""

    def _valid_op(args: Mapping[str, Any]) -> bool:
        return str(args.get("operation") or "").strip() in COLLABORATIVE_DOC_OPERATIONS

    def _valid_tier(args: Mapping[str, Any]) -> bool:
        return str(args.get("tenant_trust_tier") or "").strip() in CHANNEL_TENANT_TRUST_TIERS

    def _same_origin_isolation(args: Mapping[str, Any]) -> bool:
        raw_req = args.get("requested_secret_profile")
        return is_cross_tenant_profile_override_allowed(
            str(args.get("tenant_trust_tier") or "unclassified"),
            str(args.get("session_secret_profile") or ""),
            None if raw_req is None else str(raw_req),
        )

    def _no_destructive_clear(args: Mapping[str, Any]) -> bool:
        return args.get("destructive_clear_requested") is False

    def _post_degrade_and_strong_auth(ctx: Mapping[str, Any]) -> bool:
        res = ctx.get("result")
        if not isinstance(res, Mapping):
            return False
        if res.get("permission_blocked") or res.get("degrade_required"):
            lvl = str(res.get("degrade_level") or "")
            if lvl not in ("L2_readonly_chat_reply", "L3_attachment_fallback"):
                return False
            scopes = res.get("missing_scopes")
            if not isinstance(scopes, (list, tuple)):
                return False
            if lvl == "L3_attachment_fallback" and res.get("doc_token"):
                return False
        if (
            requires_group_strong_auth(str(ctx.get("chat_type") or ""), bool(ctx.get("irreversible")))
            and str(ctx.get("operation") or "") == "read_decisions"
        ):
            if res.get("human_decision_receipt_issued") is True:
                return False
            if res.get("requires_strong_auth") is not True:
                return False
        return True

    def _inv_no_secret_or_private_path_leak(ctx: Mapping[str, Any]) -> bool:
        if "result" not in ctx:
            return True
        try:
            dumped = json.dumps(ctx["result"], ensure_ascii=False, default=str)
        except Exception:
            return False
        return not bool(_COLLAB_FORBIDDEN_LEAK_RE.search(dumped))

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "sync_collaborative_decision_doc",
        preconditions=(
            ConditionCheck(
                description="operation MUST belong to COLLABORATIVE_DOC_OPERATIONS.",
                predicate=_valid_op,
            ),
            ConditionCheck(
                description="tenant_trust_tier MUST belong to ChannelTenantTrustTier.allowed_values.",
                predicate=_valid_tier,
            ),
            ConditionCheck(
                description="Same-origin tenant isolation forbids cross-slot secret_profile override for external_client/unclassified channels.",
                predicate=_same_origin_isolation,
            ),
            ConditionCheck(
                description="Post-create non-destructive write guard forbids destructive_clear_requested=True.",
                predicate=_no_destructive_clear,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Same-origin tenant isolation MUST hold before and after execution.",
                predicate=_same_origin_isolation,
            ),
            ConditionCheck(
                description="Result MUST NOT leak secrets, tokens, or local private paths.",
                predicate=_inv_no_secret_or_private_path_leak,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Permission blocks MUST return structured missing_scopes and L2/L3 degrade_level without orphan docs; group irreversible readback MUST require strong auth.",
                predicate=_post_degrade_and_strong_auth,
            ),
        ),
        input_types={
            "operation": str,
            "channel_name": str,
            "chat_id": str,
            "chat_type": str,
            "session_secret_profile": str,
            "requested_secret_profile": (str, type(None)),
            "tenant_trust_tier": str,
            "irreversible": bool,
            "destructive_clear_requested": bool,
        },
        return_type=dict,
    )


def build_synthesize_human_output_contract(
    introspector: OntologyIntrospector | None = None,
) -> OntologicalActionContract:
    """Build the `synthesize_human_output` kinetic action contract (v1.11.0)."""

    def _valid_session_id(args: Mapping[str, Any]) -> bool:
        return bool(str(args.get("session_id") or "").strip())

    def _valid_turn_marker(args: Mapping[str, Any]) -> bool:
        return bool(str(args.get("turn_marker") or "").strip())

    def _valid_audience(args: Mapping[str, Any]) -> bool:
        aud = str(args.get("audience") or "").strip()
        return aud in REPORTING_AUDIENCE_STATES

    def _valid_origin(args: Mapping[str, Any]) -> bool:
        ori = str(args.get("origin") or "").strip()
        return ori in SESSION_VALID_ORIGINS

    def _transcript_readonly(args: Mapping[str, Any]) -> bool:
        return args.get("mutate_transcript_requested", False) is False

    def _post_valid_projection(ctx: Mapping[str, Any]) -> bool:
        res = ctx.get("result")
        if not isinstance(res, Mapping):
            return False
        status = str(res.get("status") or "").strip()
        if status not in HUMAN_OUTPUT_STATUSES:
            return False
        rc = res.get("reason_code")
        if rc is not None and str(rc) not in HUMAN_OUTPUT_REASON_CODES:
            return False
        if status == TurnHumanOutputState.READY.value:
            if not str(res.get("text") or "").strip():
                return False
        if status in (TurnHumanOutputState.SKIPPED.value, TurnHumanOutputState.FALLBACK_RAW.value):
            if rc is None:
                return False
        return True

    def _inv_no_secret_or_private_path_in_human_text(ctx: Mapping[str, Any]) -> bool:
        if "result" not in ctx:
            return True
        res = ctx.get("result")
        if not isinstance(res, Mapping):
            return False
        if str(res.get("status") or "") != TurnHumanOutputState.READY.value:
            return True
        text = str(res.get("text") or "")
        return not bool(_COLLAB_FORBIDDEN_LEAK_RE.search(text))

    insp = introspector if introspector is not None else get_default_introspector()
    return insp.build_action_contract(
        "synthesize_human_output",
        preconditions=(
            ConditionCheck(
                description="session_id MUST be a non-empty string.",
                predicate=_valid_session_id,
            ),
            ConditionCheck(
                description="turn_marker MUST be a non-empty idempotency key.",
                predicate=_valid_turn_marker,
            ),
            ConditionCheck(
                description="audience MUST belong to ReportingAudienceState.allowed_values.",
                predicate=_valid_audience,
            ),
            ConditionCheck(
                description="origin MUST belong to SessionOriginState.allowed_values.",
                predicate=_valid_origin,
            ),
            ConditionCheck(
                description="Synthesis MUST NEVER request mutation of raw session transcript files.",
                predicate=_transcript_readonly,
            ),
        ),
        invariants=(
            ConditionCheck(
                description="Raw session transcript files MUST remain untouched (read-only invariant).",
                predicate=_transcript_readonly,
            ),
            ConditionCheck(
                description="Ready human_text MUST NOT leak secrets, tokens, or local /Users/ private paths.",
                predicate=_inv_no_secret_or_private_path_in_human_text,
            ),
        ),
        postconditions=(
            ConditionCheck(
                description="Result MUST expose a valid TurnHumanOutputState status, controlled reason_code when skipped/fallback_raw, and non-empty text when ready.",
                predicate=_post_valid_projection,
            ),
        ),
        input_types={
            "session_id": str,
            "family": str,
            "turn_marker": str,
            "raw_text": str,
            "audience": str,
            "origin": str,
            "mutate_transcript_requested": bool,
        },
        return_type=dict,
    )
