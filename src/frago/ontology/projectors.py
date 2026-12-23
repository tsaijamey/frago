"""Zero-intrusion shadow projectors for real on-disk JSON structures across the 5 pillars.

Projects raw dictionaries (as loaded from disk in `sessions/`, `agent_os`, `recipes/`,
`hook/`, and `todo/`) directly into an `OntologyGraph` using `DomainClassRegistry`,
without importing any business subsystem modules:

1. **Pillar 1 (Session Companion — `project_hook_rules_dict`)**:
   Projects `builtin-rules.json` / `hook-rules.json` (`version`, `rules[*]`) into
   `HookInjectionRule` (`RulePolicy`) and `BookTopicDocument` (`InformationEntity`),
   binding rules to governed `AgentSessionProcess` instances.
2. **Pillar 2 (Hand & Eye — `project_desktop_instance_dict`)**:
   Projects `agent_os` instance registry JSON (`IDENTITY_FIELDS`: `id`, `content_id`,
   `desktop_url`, `tmux_session`, `created_at`; `RUNTIME_FIELDS`: `pid`,
   `port`, `status`, `started_at`, `heartbeat_at`, `desired`) into `VirtualDesktopStage`
   (`Resource`) and `DesktopInstanceRuntimeState` (`QualityState`), verifying that
   `content_id == sha256(id)[:12]`.
3. **Pillar 3 (Memory & Recall — `project_session_dict` & `project_todo_dict`)**:
   Projects `MonitoredSession` + `SessionStep` JSON dicts into the 5-part Agent ontology
   plus `SessionStepEvent` nodes, and projects `~/.frago/todo/<id>.json` (`TODO_SCHEMA`)
   into `TodoHandoffArtifact` linked via `produces` to every session in `todo["sessions"]`
   (while enforcing that `status == "dropped"` requires a non-empty `drop_reason`).
4. **Pillar 4 (Recipes — `project_recipe_metadata_dict` & `verify_recipe_shares_handshake`)**:
   Projects `RecipeMetadata` frontmatter (`name`, `version`, `dependencies`,
   `reads_common`, `shares`, `uses_commands`, `uses_frago_cli`, `daemon`, `modes`)
   into `RecipeModule`, `RecipeModuleContract`, `RecipeModeCapability`,
   `ExternalCommandCapability`, and transitive `depends_on_module` edges, and verifies
   bidirectional `reads_common` <-> `shares` handshakes.
5. **Pillar 5 (Boundaries & Cross-Pillar Orchestration — `FivePillarShadowProjector`)**:
   Unifies all five pillars into a single operational `OntologyGraph` for cross-session
   SPARQL path queries, `DefinedClass` inference, and multi-hop causal provenance.

Layer: pure ontology shadow projector (imports only `frago.ontology.*` and Python stdlib).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from frago.ontology.contracts import BUILTIN_DEFINED_CLASSES
from frago.ontology.metamodel import (
    Actor,
    Capability,
    Contract,
    Event,
    IdentityCriterionError,
    InformationEntity,
    MutabilityViolationError,
    OntologyError,
    Process,
    QualityState,
    Resource,
    Role,
    RulePolicy,
    Specification,
)
from frago.ontology.registry import DEFAULT_DOMAIN_REGISTRY, DomainClassRegistry
from frago.ontology.relations import OntologyGraph
from frago.ontology.runtime import (
    EMPLOYEE_KERNEL_MODES,
    EMPLOYEE_ROLE_TYPES,
    FOLLOW_MAIN_SENTINEL,
    KERNEL_MODE_FOLLOW_MAIN,
    KERNEL_MODE_PINNED,
    KERNEL_NO_CONNECTION,
    KERNEL_NOT_INSTALLED,
    KERNEL_UNKNOWN,
    ROLE_MAIN,
    ROLE_WORKER,
    SESSION_VALID_KERNELS,
    AgentFivePartDecomposition,
    compute_desktop_content_id,
    decompose_agent_session,
    normalize_reporting_profile,
    normalize_session_lifecycle_state,
    normalize_session_origin,
)

BROWSER_MAX_TABS_PER_GROUP: int = 5
DESKTOP_IDENTITY_FIELDS: tuple[str, ...] = (
    "id",
    "content_id",
    "desktop_url",
    "tmux_session",
    "created_at",
)
DESKTOP_RUNTIME_FIELDS: tuple[str, ...] = (
    "pid",
    "port",
    "status",
    "started_at",
    "heartbeat_at",
)
TODO_VALID_STATUSES: frozenset[str] = frozenset({"todo", "doing", "done", "dropped"})

CAPABILITY_NATIVE: str = "native"
CAPABILITY_ADAPTED: str = "adapted"
CAPABILITY_FALLBACK: str = "fallback"
CAPABILITY_UNSUPPORTED: str = "unsupported"

AGENT_ORTHOGONAL_FACETS: tuple[str, ...] = (
    "identity_probe",
    "lifecycle_action",
    "transcript_sync",
    "awaiting_input_probe",
    "busy_probe",
    "context_watermark",
    "hook_injection",
    "subscription_probe",
)

AGENT_CAPABILITY_MATRIX: dict[str, dict[str, str]] = {
    "claude": {
        "identity_probe": CAPABILITY_NATIVE,
        "lifecycle_action": CAPABILITY_NATIVE,
        "transcript_sync": CAPABILITY_NATIVE,
        "awaiting_input_probe": CAPABILITY_ADAPTED,
        "busy_probe": CAPABILITY_NATIVE,
        "context_watermark": CAPABILITY_NATIVE,
        "hook_injection": CAPABILITY_NATIVE,
        "subscription_probe": CAPABILITY_NATIVE,
    },
    "agy": {
        "identity_probe": CAPABILITY_ADAPTED,
        "lifecycle_action": CAPABILITY_NATIVE,
        "transcript_sync": CAPABILITY_ADAPTED,
        "awaiting_input_probe": CAPABILITY_FALLBACK,
        "busy_probe": CAPABILITY_ADAPTED,
        "context_watermark": CAPABILITY_ADAPTED,
        "hook_injection": CAPABILITY_ADAPTED,
        "subscription_probe": CAPABILITY_NATIVE,
    },
    "opencode": {
        "identity_probe": CAPABILITY_ADAPTED,
        "lifecycle_action": CAPABILITY_NATIVE,
        "transcript_sync": CAPABILITY_ADAPTED,
        "awaiting_input_probe": CAPABILITY_FALLBACK,
        "busy_probe": CAPABILITY_ADAPTED,
        "context_watermark": CAPABILITY_ADAPTED,
        "hook_injection": CAPABILITY_ADAPTED,
        "subscription_probe": CAPABILITY_ADAPTED,
    },
    "codex": {
        "identity_probe": CAPABILITY_ADAPTED,
        "lifecycle_action": CAPABILITY_NATIVE,
        "transcript_sync": CAPABILITY_ADAPTED,
        "awaiting_input_probe": CAPABILITY_ADAPTED,
        "busy_probe": CAPABILITY_ADAPTED,
        "context_watermark": CAPABILITY_ADAPTED,
        "hook_injection": CAPABILITY_ADAPTED,
        "subscription_probe": CAPABILITY_ADAPTED,
    },
    "coreagent": {
        "identity_probe": CAPABILITY_NATIVE,
        "lifecycle_action": CAPABILITY_NATIVE,
        "transcript_sync": CAPABILITY_NATIVE,
        "awaiting_input_probe": CAPABILITY_ADAPTED,
        "busy_probe": CAPABILITY_NATIVE,
        "context_watermark": CAPABILITY_NATIVE,
        "hook_injection": CAPABILITY_NATIVE,
        "subscription_probe": CAPABILITY_UNSUPPORTED,
    },
}

AGENT_KERNEL_METADATA: dict[str, dict[str, Any]] = {
    "claude": {
        "name": "claude",
        "display_name": "Claude Code",
        "execution_mode": "tmux_tui",
        "runs_in_tmux": True,
        "supports_resume": True,
        "supports_branch": True,
        "supports_for_you": True,
        "supports_native_login": True,
        "native_model_injection": "cli_flag",
        "capability_tier": "tier1",
        "profile_mode": "file_and_env",
        "capabilities": AGENT_CAPABILITY_MATRIX["claude"],
    },
    "agy": {
        "name": "agy",
        "display_name": "Antigravity",
        "execution_mode": "tmux_tui",
        "runs_in_tmux": True,
        "supports_resume": True,
        "supports_branch": True,
        "supports_for_you": True,
        "supports_native_login": True,
        "native_model_injection": "cli_flag",
        "capability_tier": "tier2",
        "profile_mode": "file_and_env",
        "capabilities": AGENT_CAPABILITY_MATRIX["agy"],
    },
    "opencode": {
        "name": "opencode",
        "display_name": "OpenCode",
        "execution_mode": "tmux_tui",
        "runs_in_tmux": True,
        "supports_resume": True,
        "supports_branch": True,
        "supports_for_you": True,
        "supports_native_login": True,
        "native_model_injection": "session_env",
        "capability_tier": "tier2",
        "profile_mode": "file_and_env",
        "capabilities": AGENT_CAPABILITY_MATRIX["opencode"],
    },
    "codex": {
        "name": "codex",
        "display_name": "Codex CLI",
        "execution_mode": "tmux_tui",
        "runs_in_tmux": True,
        "supports_resume": True,
        "supports_branch": True,
        "supports_for_you": True,
        "supports_native_login": True,
        "native_model_injection": "cli_flag",
        "capability_tier": "tier1",
        "profile_mode": "file_and_env",
        "capabilities": AGENT_CAPABILITY_MATRIX["codex"],
    },
    "coreagent": {
        "name": "coreagent",
        "display_name": "CoreAgent",
        "execution_mode": "tmux_kernel_host",
        "runs_in_tmux": True,
        "supports_resume": True,
        "supports_branch": True,
        "supports_for_you": True,
        "supports_native_login": False,
        "native_model_injection": "none",
        "capability_tier": "tier1",
        "profile_mode": "native_kernel",
        "capabilities": AGENT_CAPABILITY_MATRIX["coreagent"],
    },
}


def list_agent_kernels(*, include_disabled: bool = False) -> tuple[str, ...]:
    """Return declared AgentKernel identifiers in ontological order (excluding disabled kernels by default)."""
    if include_disabled:
        return tuple(AGENT_KERNEL_METADATA.keys())
    from frago.ontology.runtime import is_kernel_disabled

    return tuple(k for k in AGENT_KERNEL_METADATA if not is_kernel_disabled(k))


def get_agent_kernel_metadata(kernel: str) -> dict[str, Any]:
    """Return full execution mode, UI features and capability matrix metadata for an agent kernel."""
    normalized = kernel.strip().lower()
    meta = AGENT_KERNEL_METADATA.get(normalized)
    if meta is not None:
        return dict(meta)
    return {
        "name": normalized,
        "display_name": normalized,
        "execution_mode": "unknown",
        "runs_in_tmux": True,
        "supports_resume": False,
        "supports_branch": False,
        "supports_for_you": False,
        "supports_native_login": False,
        "native_model_injection": "none",
        "capability_tier": "unsupported",
        "profile_mode": "unsupported",
        "capabilities": dict.fromkeys(AGENT_ORTHOGONAL_FACETS, CAPABILITY_UNSUPPORTED),
    }


def runs_in_tmux(kernel: str) -> bool:
    """Return True if the kernel executes within a tmux interactive TUI session."""
    return bool(get_agent_kernel_metadata(kernel).get("runs_in_tmux", True))


def supports_profile_binding(kernel: str) -> bool:
    """Return True if the kernel supports profile configuration binding."""
    mode = str(get_agent_kernel_metadata(kernel).get("profile_mode", ""))
    return mode in ("file_and_env", "env_only", "session_env", "native_flag", "native_kernel")


def supports_for_you(kernel: str) -> bool:
    """Return True if the kernel can expose awaiting-input status to For you view."""
    return bool(get_agent_kernel_metadata(kernel).get("supports_for_you", False))


def supports_native_login(kernel: str) -> bool:
    """Return True if the kernel supports official CLI-managed native login."""
    return bool(get_agent_kernel_metadata(kernel).get("supports_native_login", False))


def get_native_model_injection(kernel: str) -> str:
    """Return the native model injection mechanism ('cli_flag' | 'session_env' | 'none')."""
    return str(get_agent_kernel_metadata(kernel).get("native_model_injection", "none"))


def _clean_optional_model(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned or None


def project_effective_harness_model(
    agent_type: str,
    role: str = ROLE_MAIN,
    *,
    explicit_model: str | None = None,
    main_binding: str = "official",
    worker_binding: str = "follow",
    main_native_model: str | None = None,
    worker_native_model: str | None = None,
    profile_model: str | None = None,
) -> str | None:
    """Single authoritative projection for the effective model of a harness launch.

    Orthogonally separates connection/auth source (`official` | `profile:<id>` | `follow`)
    from native model selection. Precedence (highest to lowest):
      1. `explicit_model` (explicit `--model` override on this invocation)
      2. When `role == "worker"`:
         - `worker_binding == "follow"` -> fall through to `role == "main"`
         - `worker_binding == "official"` -> `worker_native_model` (only if kernel supports native login)
         - otherwise (custom profile) -> `profile_model`
      3. When `role == "main"`:
         - `main_binding == "official"` -> `main_native_model` (only if kernel supports native login)
         - otherwise (custom profile) -> `profile_model`
      4. None (defer to CLI default model).
    """
    override = _clean_optional_model(explicit_model)
    if override is not None:
        return override

    normalized_role = normalize_role_id(role)
    native_supported = supports_native_login(agent_type)
    norm_main = str(main_binding or "official").strip() or "official"
    norm_worker = str(worker_binding or "follow").strip() or "follow"

    if normalized_role == ROLE_WORKER:
        if norm_worker != "follow":
            if norm_worker == "official":
                return _clean_optional_model(worker_native_model) if native_supported else None
            return _clean_optional_model(profile_model)
        # worker_binding == "follow" -> inherit main binding & main native model

    if norm_main == "official":
        return _clean_optional_model(main_native_model) if native_supported else None
    return _clean_optional_model(profile_model)


def get_agent_capability_level(agent_kernel: str, facet: str) -> str:
    """Return the four-level capability declaration ('native' | 'adapted' | 'fallback' | 'unsupported')."""
    normalized = agent_kernel.strip().lower()
    kernel_caps = AGENT_CAPABILITY_MATRIX.get(normalized)
    if kernel_caps is None:
        return CAPABILITY_UNSUPPORTED
    return kernel_caps.get(facet, CAPABILITY_UNSUPPORTED)


AGENT_SEND_ACTION_MATRIX: dict[str, dict[str, dict[str, Any]]] = {
    "claude": {
        "enqueue_or_dispatch_next_task": {
            "level": CAPABILITY_NATIVE,
            "idle_dispatch": "direct_send",
            "busy_strategy": "enqueue_workbench_queue",
            "requires_binding": False,
        },
        "interrupt_and_restart_send": {
            "level": CAPABILITY_NATIVE,
            "interrupt_strategy": "soft_escape_then_safe_close",
            "resume_strategy": "claude_resume_uuid",
            "borrowed_terminal_policy": "guard2_soft_interrupt_only_no_kill",
            "requires_binding": False,
        },
    },
    "codex": {
        "enqueue_or_dispatch_next_task": {
            "level": CAPABILITY_ADAPTED,
            "idle_dispatch": "direct_send",
            "busy_strategy": "enqueue_workbench_queue",
            "requires_binding": False,
        },
        "interrupt_and_restart_send": {
            "level": CAPABILITY_ADAPTED,
            "interrupt_strategy": "soft_interrupt_wait_single_writer_lock_release",
            "resume_strategy": "codex_resume_binding",
            "borrowed_terminal_policy": "guard2_soft_interrupt_only_no_kill",
            "requires_binding": True,
            "no_binding_policy": "reject_no_binding_to_resume",
        },
    },
    "opencode": {
        "enqueue_or_dispatch_next_task": {
            "level": CAPABILITY_ADAPTED,
            "idle_dispatch": "direct_send",
            "busy_strategy": "enqueue_workbench_queue",
            "requires_binding": False,
        },
        "interrupt_and_restart_send": {
            "level": CAPABILITY_ADAPTED,
            "interrupt_strategy": "soft_escape_ctrl_c_then_safe_close",
            "resume_strategy": "opencode_s_binding",
            "borrowed_terminal_policy": "guard2_soft_interrupt_only_no_kill",
            "requires_binding": True,
            "no_binding_policy": "reject_no_binding_to_resume",
        },
    },
    "agy": {
        "enqueue_or_dispatch_next_task": {
            "level": CAPABILITY_ADAPTED,
            "idle_dispatch": "direct_send",
            "busy_strategy": "enqueue_workbench_queue",
            "requires_binding": False,
        },
        "interrupt_and_restart_send": {
            "level": CAPABILITY_ADAPTED,
            "interrupt_strategy": "soft_escape_ctrl_c_then_safe_close",
            "resume_strategy": "agy_conversation_binding",
            "borrowed_terminal_policy": "guard2_soft_interrupt_only_no_kill",
            "requires_binding": True,
            "no_binding_policy": "reject_no_binding_to_resume",
        },
    },
    "coreagent": {
        "enqueue_or_dispatch_next_task": {
            "level": CAPABILITY_NATIVE,
            "idle_dispatch": "direct_send",
            "busy_strategy": "enqueue_workbench_queue",
            "requires_binding": False,
        },
        "interrupt_and_restart_send": {
            "level": CAPABILITY_NATIVE,
            "interrupt_strategy": "cancel_active_turn_preserve_queue_suspend",
            "resume_strategy": "coreagent_same_jsonl_restart",
            "borrowed_terminal_policy": "in_process_kernel_stop_no_tmux_kill",
            "requires_binding": False,
        },
    },
}


def get_agent_send_action_capability(agent_kernel: str, action: str) -> dict[str, Any]:
    """Return the send/interrupt-send capability declaration for an agent kernel."""
    normalized = agent_kernel.strip().lower()
    if normalized == "claude-code":
        normalized = "claude"
    kernel_actions = AGENT_SEND_ACTION_MATRIX.get(normalized)
    if kernel_actions is None:
        return {"level": CAPABILITY_UNSUPPORTED, "requires_binding": False}
    decl = kernel_actions.get(action)
    if decl is None:
        return {"level": CAPABILITY_UNSUPPORTED, "requires_binding": False}
    return dict(decl)


@dataclass(frozen=True, kw_only=True)
class AgentKernelProjection:
    """Projected ontological `AgentKernel` actor and its declared capability matrix."""

    kernel: Actor
    capabilities: Mapping[str, str]
    graph: OntologyGraph


def project_agent_kernel_dict(
    raw_kernel: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> AgentKernelProjection:
    """Project an AgentKernel dictionary into `AgentKernel` (Actor) and linked `Capability` entities."""
    g = graph if graph is not None else OntologyGraph()
    raw_name = str(
        raw_kernel.get("name")
        or raw_kernel.get("agent_kernel")
        or raw_kernel.get("kernel")
        or raw_kernel.get("family")
        or ""
    ).strip()
    if not raw_name:
        raise ProjectionValidationError("AgentKernel JSON requires a non-empty kernel name.")

    kernel_name = raw_name.lower()
    if kernel_name not in AGENT_CAPABILITY_MATRIX:
        raise ProjectionValidationError(
            f"Unknown agent kernel '{raw_name}'. Allowed kernels: {sorted(AGENT_CAPABILITY_MATRIX.keys())}."
        )

    kernel_uid = f"kernel:{kernel_name}"
    existing_kernel = g.get_entity(kernel_uid)
    if isinstance(existing_kernel, Actor):
        kernel = existing_kernel
    else:
        created_kernel = registry.create("AgentKernel", uid=kernel_uid)
        assert isinstance(created_kernel, Actor)
        kernel = created_kernel
        g.register_entity(kernel)

    caps_map = AGENT_CAPABILITY_MATRIX[kernel_name]
    for facet, level in caps_map.items():
        cap = Capability(
            bearer_id=kernel.ontological_id(),
            context_id=f"facet:{facet}:{level}",
            dependent_type=facet,
        )
        g.link(kernel, "has_capability", cap)

    return AgentKernelProjection(
        kernel=kernel,
        capabilities=caps_map,
        graph=g,
    )


class ProjectionValidationError(OntologyError):
    """Raised when an on-disk JSON dictionary violates ontological projection constraints."""


# ============================================================================
# Role default AgentKernel resolution — the single decision every entry shares
# ============================================================================
#
# 这一节回答的是同一个问题在六处被各写一遍的那个：「这一次该起哪一家内核？」
# WebUI 新建会话、员工启动、结对、虚拟桌面、`frago agent` 派活、定时员工任务，
# 从前各有一套自己的 if/else，于是同一次启动会因为走哪条路而挑中不同的内核。
# 这里把它收敛成一个纯函数：输入全是调用方从自己那一侧读来的事实，输出一份
# 确定的判定（选谁、依据是哪一条、是否被拦下）。**这个模块不读盘、不探本机**——
# 「这一家装没装」由调用方查好后作为 `availability` 传进来。
#
# 主会话与员工入口（P1–P3）与 Worker 入口（W1–W3）的次序**刻意不同**，不是笔误：
# 员工岗位专配只在主会话那一侧有意义（Worker 派活不认员工岗位），而 Worker 的
# 第二顺位是它自己的默认槽位，主默认只在它选择跟随、或压根没设时才轮到。

#: 判定依据。调用方拿它决定「要不要弹警示条」「报错文案里说哪一层」。
RESOLUTION_EXPLICIT: str = "explicit"
RESOLUTION_EMPLOYEE_PINNED: str = "employee_pinned"
RESOLUTION_WORKER_DEFAULT: str = "worker_default"
RESOLUTION_MAIN_DEFAULT: str = "main_default"
RESOLUTION_BUILTIN_FALLBACK: str = "builtin_fallback"
RESOLUTION_DISABLED_FALLBACK: str = "disabled_kernel_fallback"

#: 存量主底座/岗位底座已临时禁用时的优雅回退优先级。
DISABLED_KERNEL_FALLBACK_PRIORITY: tuple[str, ...] = (
    "agy",
    "codex",
    "opencode",
    "coreagent",
)

#: 拦下来的原因代号。与 `workbench_agents.REASON_*` 同一条规矩：这一层说
#: 「是哪一种情况」，界面负责「这件事用当前语言怎么说」。
REASON_DEFAULT_NOT_INSTALLED: str = "agent.defaultNotInstalled"
REASON_DEFAULT_NO_CONNECTION: str = "agent.defaultNoConnection"
REASON_NOTHING_SELECTABLE: str = "agent.noSelectable"


def normalize_role_id(raw_role: str | None) -> str:
    """把角色名收敛成 ``main`` / ``worker``；认不出来的一律当 ``main``。

    认不出来时落到 ``main`` 而不是抛：这条函数在启动路径上被调，一次拼错的角色名
    不该让一场会话起不来。真要判「这个角色名合不合法」用
    :data:`ROLE_KERNEL_VALID_ROLES`。
    """
    cleaned = str(raw_role or "").strip().lower()
    return ROLE_WORKER if cleaned == ROLE_WORKER else ROLE_MAIN


def normalize_kernel_mode(raw_mode: str | None) -> str:
    """把员工岗位的 ``kernel_mode`` 收敛成两档；缺字段 / 认不出一律按 ``follow_main``。

    历史员工文件里没有这个字段（本机 26 份全部如此）。按 ``follow_main`` 解，是让
    「用户在设置里换一次默认主 Agent，未专配的员工立刻跟着换」这件事成立；把缺字段
    当成 ``pinned`` 会让那 26 份文件里当年随手填的值暗中顶掉用户的显式选择。
    """
    cleaned = str(raw_mode or "").strip().lower()
    return KERNEL_MODE_PINNED if cleaned == KERNEL_MODE_PINNED else KERNEL_MODE_FOLLOW_MAIN


def normalize_worker_default(raw_kernel: str | None) -> str | None:
    """worker 槽位的取值收敛：空 / ``follow_main`` 都表示「跟随 main」，回 ``None``。"""
    cleaned = str(raw_kernel or "").strip().lower()
    if not cleaned or cleaned == FOLLOW_MAIN_SENTINEL:
        return None
    return cleaned


@dataclass(frozen=True, kw_only=True)
class RoleKernelDecision:
    """「这一次起哪一家内核」的完整判定：选谁、依据、有没有被拦下。"""

    role: str
    #: 最终选中的内核。被拦下时仍是那个**不可用的**内核——不是别的。
    #: 拦下的意思就是「不许换」，所以这里 NEVER 填一个替代品。
    resolved_kernel: str
    resolution_source: str
    #: 被拦下没有。True 时调用方按自己的形态处置：交互式弹警示条，非交互式报错中断。
    blocked: bool
    block_reason: str | None
    #: 这一家的可用性（调用方传进来的那一份，原样带出，省得再查一遍）。
    availability: str
    #: 槽位解析过程中的说明：worker 跟随了 main、或员工岗位是跟随档因而落到主默认。
    #: 它**不是错误**，只是「为什么是这一家」的来路；界面用它写那句轻提示。
    note: str | None
    #: 存量配置或岗位原设内核被代码层临时禁用而自动回退时，记录原内核名（如 ``"claude"``）。
    fallback_from: str | None = None


def _pick_disabled_kernel_fallback(
    avail: Mapping[str, str],
    *,
    builtin: str,
) -> str:
    """从活跃内核优先级中选出首个就绪底座，均未就绪则回退内置内核。"""
    from frago.ontology.runtime import KERNEL_READY, is_kernel_disabled

    for candidate in DISABLED_KERNEL_FALLBACK_PRIORITY:
        if is_kernel_disabled(candidate):
            continue
        st = str(avail.get(candidate, KERNEL_UNKNOWN)).strip().lower() or KERNEL_UNKNOWN
        if st == KERNEL_READY:
            return candidate
    if not is_kernel_disabled(builtin):
        return builtin
    for candidate in DISABLED_KERNEL_FALLBACK_PRIORITY:
        if not is_kernel_disabled(candidate):
            return candidate
    return builtin


def project_role_kernel_decision(
    *,
    role: str,
    explicit_kernel: str | None = None,
    main_agent_kernel: str | None = None,
    worker_agent_kernel: str | None = None,
    employee_kernel: str | None = None,
    employee_kernel_mode: str | None = None,
    availability: Mapping[str, str] | None = None,
    builtin_kernel: str = "coreagent",
) -> RoleKernelDecision:
    """按调用角色解析本次要起的内核，输出一份确定判定。

    主会话与员工入口（由高到低）::

        P1 本次显式切换（WebUI 点选 / CLI --agent-type / --resume 识别出的家族）
        P2 员工岗位专配固定（employee_kernel_mode == 'pinned'）
        P3 全局默认主 Agent（main_agent_kernel）
        →  以上都没有 / 都没设：自带内核

    Worker 入口（由高到低）::

        W1 本次显式指定（--agent-type / --resume / API 显式 agent_type）
        W2 全局默认 Worker（worker_agent_kernel，非 follow_main 时）
        W3 跟随默认主 Agent（worker 槽位为空或 'follow_main'）
        →  以上都没有 / 都没设：自带内核

    **显式指定的那一路不做可用性拦截（除代码层临时禁用内核外）**：人点名要跑在某一家上，
    那是他的选择，这一层只把可用性原样带出去让调用方处置；但若点名的是代码层已临时禁用的
    内核（如 ``claude``），统一拦截并返回 ``REASON_KERNEL_DISABLED``。
    对于存量配置/岗位中原先落盘的已禁用内核，按已批准的产品兼容口径做优雅自动回退，
    并通过 ``fallback_from`` 与 ``note`` 显式告知（不静默改写磁盘配置）。
    """
    from frago.ontology.runtime import (
        KERNEL_DISABLED,
        REASON_KERNEL_DISABLED,
        is_kernel_disabled,
        normalize_kernel_id,
    )

    normalized_role = normalize_role_id(role)
    avail: Mapping[str, str] = availability if availability is not None else {}
    builtin = str(builtin_kernel or "").strip().lower() or "coreagent"

    def _status(kernel: str) -> str:
        if is_kernel_disabled(kernel):
            return KERNEL_DISABLED
        return str(avail.get(kernel, KERNEL_UNKNOWN)).strip().lower() or KERNEL_UNKNOWN

    def _display(kernel: str) -> str:
        return str(get_agent_kernel_metadata(kernel).get("display_name") or kernel)

    explicit = normalize_kernel_id(explicit_kernel)
    if explicit:
        if is_kernel_disabled(explicit):
            return RoleKernelDecision(
                role=normalized_role,
                resolved_kernel=explicit,
                resolution_source=RESOLUTION_EXPLICIT,
                blocked=True,
                block_reason=REASON_KERNEL_DISABLED,
                availability=KERNEL_DISABLED,
                note=f"{_display(explicit)} 当前已临时禁用。",
                fallback_from=None,
            )
        return RoleKernelDecision(
            role=normalized_role,
            resolved_kernel=explicit,
            resolution_source=RESOLUTION_EXPLICIT,
            blocked=False,
            block_reason=None,
            availability=_status(explicit),
            note=None,
            fallback_from=None,
        )

    main_default = normalize_kernel_id(main_agent_kernel) or builtin
    worker_default_raw = normalize_worker_default(worker_agent_kernel)
    worker_default = normalize_kernel_id(worker_default_raw) if worker_default_raw else None
    mode = normalize_kernel_mode(employee_kernel_mode)
    pinned_kernel = normalize_kernel_id(employee_kernel)

    note: str | None = None
    fallback_from: str | None = None

    def _resolve_active_main() -> tuple[str, str, str | None, str | None]:
        if is_kernel_disabled(main_default):
            picked = _pick_disabled_kernel_fallback(avail, builtin=builtin)
            return (
                picked,
                RESOLUTION_DISABLED_FALLBACK,
                (
                    f"原默认主 Agent（{_display(main_default)}）已临时禁用，"
                    f"当前自动回退至 {picked}；请前往设置页更新默认主 Agent。"
                ),
                main_default,
            )
        src = (
            RESOLUTION_MAIN_DEFAULT
            if str(main_agent_kernel or "").strip()
            else RESOLUTION_BUILTIN_FALLBACK
        )
        n = (
            None
            if str(main_agent_kernel or "").strip()
            else "本机还没设过默认主 Agent，落到自带内核"
        )
        return main_default, src, n, None

    if normalized_role == ROLE_WORKER:
        if worker_default is not None:
            if is_kernel_disabled(worker_default):
                picked, _m_src, _m_note, _m_fb = _resolve_active_main()
                candidate = picked
                source = RESOLUTION_DISABLED_FALLBACK
                fallback_from = worker_default
                note = (
                    f"原默认 Worker（{_display(worker_default)}）已临时禁用，"
                    f"当前自动跟随主底座 {picked}；请前往设置页更新默认配置。"
                )
            else:
                candidate, source = worker_default, RESOLUTION_WORKER_DEFAULT
        else:
            candidate, source, main_note, fallback_from = _resolve_active_main()
            note = main_note or "worker 槽位未单独指定，跟随默认主 Agent"
    elif mode == KERNEL_MODE_PINNED and pinned_kernel:
        if is_kernel_disabled(pinned_kernel):
            picked, _m_src, _m_note, _m_fb = _resolve_active_main()
            candidate = picked
            source = RESOLUTION_DISABLED_FALLBACK
            fallback_from = pinned_kernel
            note = (
                f"岗位原固定底座（{_display(pinned_kernel)}）已临时禁用，"
                f"当前自动回退至 {picked}；建议前往岗位设置更新底座或改为跟随主底座。"
            )
        else:
            candidate, source = pinned_kernel, RESOLUTION_EMPLOYEE_PINNED
    else:
        candidate, source, main_note, fallback_from = _resolve_active_main()
        if main_note:
            note = main_note
        elif mode == KERNEL_MODE_FOLLOW_MAIN and pinned_kernel:
            note = "岗位为跟随档，本次落到全局默认主 Agent"

    status = _status(candidate)
    blocked = status in (KERNEL_NOT_INSTALLED, KERNEL_NO_CONNECTION)
    block_reason: str | None = None
    if blocked:
        block_reason = (
            REASON_DEFAULT_NOT_INSTALLED
            if status == KERNEL_NOT_INSTALLED
            else REASON_DEFAULT_NO_CONNECTION
        )

    return RoleKernelDecision(
        role=normalized_role,
        resolved_kernel=candidate,
        resolution_source=source,
        blocked=blocked,
        block_reason=block_reason,
        availability=status,
        note=note,
        fallback_from=fallback_from,
    )


def project_machine_runtime_config_dict(
    raw_config: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> MachineRuntimeConfigProjection:
    """把 ``~/.frago/config.json`` 投影成 `MachineRuntimeConfig` (+R) 与其 `MachineKernelDefaultRole` (~R)。

    刚性核心是「这是哪台机器」（``machine_fingerprint``）；默认内核是**内核在本机上扮演的角色**，
    反刚性——换一家内核不动机器身份。两个子角色各自一个节点，靠 ``context_id`` 区分；
    worker 槽位为 ``follow_main`` 时**不建 worker 节点**：它表达的就是「本机没有第二份偏好」，
    凭空建一个等于把「跟随」写成一份会各自漂移的副本。
    """
    g = graph if graph is not None else OntologyGraph()
    fingerprint = str(
        raw_config.get("machine_fingerprint")
        or raw_config.get("machine_id")
        or raw_config.get("hostname")
        or "local"
    ).strip() or "local"
    machine = registry.create("MachineRuntimeConfig", uid=f"machine:{fingerprint}")
    assert isinstance(machine, Resource)
    g.register_entity(machine)

    main_kernel = str(raw_config.get("main_agent_kernel") or "").strip().lower()
    if not main_kernel:
        # 向后兼容：老 config.json 只有 agent_core，它就是当时的「默认主 Agent」。
        main_kernel = str(raw_config.get("agent_core") or "").strip().lower()
    if not main_kernel:
        main_kernel = "coreagent"
    if main_kernel not in AGENT_CAPABILITY_MATRIX:
        raise ProjectionValidationError(
            f"Unknown main_agent_kernel '{main_kernel}'. "
            f"Allowed kernels: {sorted(AGENT_CAPABILITY_MATRIX.keys())}."
        )

    def _bind(role_id: str, kernel: str) -> Role:
        kernel_uid = f"kernel:{kernel}"
        existing_kernel = g.get_entity(kernel_uid)
        if isinstance(existing_kernel, Actor):
            kernel_actor = existing_kernel
        else:
            created = registry.create("AgentKernel", uid=kernel_uid)
            assert isinstance(created, Actor)
            kernel_actor = created
            g.register_entity(kernel_actor)
        role = registry.create(
            "MachineKernelDefaultRole",
            bearer_id=kernel_actor.ontological_id(),
            context_id=f"{machine.ontological_id()}#role:{role_id}",
        )
        assert isinstance(role, Role)
        g.link(kernel_actor, "plays_role", role)
        return role

    main_role = _bind(ROLE_MAIN, main_kernel)

    worker_raw = normalize_worker_default(raw_config.get("worker_agent_kernel"))
    worker_role: Role | None = None
    if worker_raw is not None:
        if worker_raw not in AGENT_CAPABILITY_MATRIX:
            raise ProjectionValidationError(
                f"Unknown worker_agent_kernel '{worker_raw}'. Allowed kernels: "
                f"{sorted(AGENT_CAPABILITY_MATRIX.keys())}, or '{FOLLOW_MAIN_SENTINEL}'."
            )
        worker_role = _bind(ROLE_WORKER, worker_raw)

    return MachineRuntimeConfigProjection(
        machine=machine,
        main_default=main_role,
        worker_default=worker_role,
        follows_main=worker_role is None,
        graph=g,
    )


@dataclass(frozen=True, kw_only=True)
class MachineRuntimeConfigProjection:
    """Projected `MachineRuntimeConfig` (+R) with its anti-rigid `MachineKernelDefaultRole` (~R)."""

    machine: Resource
    #: main 子角色：本机默认主 Agent 由哪一家内核扮演。
    main_default: Role
    #: worker 槽位单设时为那个角色节点；跟随 main 时为 None（本机没有第二份偏好）。
    worker_default: Role | None
    follows_main: bool
    graph: OntologyGraph


# ============================================================================
# Pillar 1: Session Companion (`builtin-rules.json` / `hook-rules.json`)
# ============================================================================


@dataclass(frozen=True, kw_only=True)
class HookRulesProjection:
    """Projected ontological entities from a hook rules JSON configuration."""

    rules: tuple[RulePolicy, ...]
    referenced_books: tuple[InformationEntity, ...]
    graph: OntologyGraph


def project_hook_rules_dict(
    raw_hook_config: Mapping[str, Any],
    *,
    governed_session_ids: Sequence[str] = (),
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> HookRulesProjection:
    """Project `builtin-rules.json` or `hook-rules.json` into `HookInjectionRule` and `BookTopicDocument`."""
    g = graph if graph is not None else OntologyGraph()
    raw_rules = raw_hook_config.get("rules")
    if not isinstance(raw_rules, Sequence):
        raise ProjectionValidationError("Hook config JSON must contain a 'rules' list.")

    projected_rules: list[RulePolicy] = []
    projected_books: list[InformationEntity] = []
    version_str = f"{raw_hook_config.get('version', 1)}.0.0"

    for item in raw_rules:
        if not isinstance(item, Mapping) or not item.get("id"):
            raise ProjectionValidationError("Each hook rule must be an object with a non-empty 'id'.")
        rule_id = str(item["id"])
        rule_entity = registry.create(
            "HookInjectionRule",
            norm_id=f"hook:{rule_id}",
            semantic_version=version_str,
        )
        assert isinstance(rule_entity, RulePolicy)
        g.register_entity(rule_entity)
        projected_rules.append(rule_entity)

        action = item.get("action", {})
        if isinstance(action, Mapping):
            cmd = action.get("command")
            if isinstance(cmd, Sequence) and len(cmd) >= 2 and cmd[0] == "book":
                book_slug = str(cmd[1]).lstrip("-")
                book_doc = registry.create(
                    "BookTopicDocument",
                    artifact_uri=f"book://{book_slug}",
                    content=f"{rule_id}:{book_slug}",
                )
                assert isinstance(book_doc, InformationEntity)
                g.register_entity(book_doc)
                projected_books.append(book_doc)

        for sess_id in governed_session_ids:
            proc_uid = sess_id if sess_id.startswith("session:") else f"session:{sess_id}"
            sess_ent = g.get_entity(proc_uid)
            if isinstance(sess_ent, Process):
                g.link(sess_ent, "governed_by", rule_entity)

    return HookRulesProjection(
        rules=tuple(projected_rules),
        referenced_books=tuple(projected_books),
        graph=g,
    )


# ============================================================================
# Pillar 2: Hand & Eye (`agent_os` Instance Registry JSON)
# ============================================================================


@dataclass(frozen=True, kw_only=True)
class DesktopInstanceProjection:
    """Projected `VirtualDesktopStage` identity and `DesktopInstanceRuntimeState` from registry JSON."""

    instance_id: str
    content_id: str
    stage: Resource
    runtime_state: QualityState
    desired: str
    graph: OntologyGraph


def project_desktop_instance_dict(
    raw_instance: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> DesktopInstanceProjection:
    """Project an `agent_os` instance registry JSON dict into `VirtualDesktopStage` + `DesktopInstanceRuntimeState`."""
    g = graph if graph is not None else OntologyGraph()

    missing_id_fields = [f for f in DESKTOP_IDENTITY_FIELDS if f not in raw_instance]
    if missing_id_fields:
        raise ProjectionValidationError(
            f"Desktop instance JSON missing identity fields: {missing_id_fields}."
        )
    missing_rt_fields = [f for f in DESKTOP_RUNTIME_FIELDS if f not in raw_instance]
    if missing_rt_fields:
        raise ProjectionValidationError(
            f"Desktop instance JSON missing runtime fields: {missing_rt_fields}."
        )

    instance_id = str(raw_instance["id"])
    actual_content_id = str(raw_instance["content_id"])
    expected_content_id = compute_desktop_content_id(instance_id)
    if actual_content_id != expected_content_id:
        raise IdentityCriterionError(
            f"Desktop instance '{instance_id}' content_id mismatch: expected "
            f"sha256('{instance_id}')[:12]=='{expected_content_id}', got '{actual_content_id}'."
        )

    stage_uid = f"desktop:{instance_id}#{actual_content_id}"
    existing = g.get_entity(stage_uid)
    if isinstance(existing, Resource):
        stage = existing
    else:
        created = registry.create("VirtualDesktopStage", uid=stage_uid)
        assert isinstance(created, Resource)
        stage = created

    status_val = str(raw_instance["status"])
    started_at_ctx = str(raw_instance.get("started_at") or "boot:0")
    runtime_state = registry.create(
        "DesktopInstanceRuntimeState",
        bearer_id=stage.ontological_id(),
        context_id=f"boot:{started_at_ctx}",
        value=status_val,
    )
    assert isinstance(runtime_state, QualityState)
    g.link(stage, "exhibits_state", runtime_state, replace_functional=True)

    desired = str(raw_instance.get("desired", status_val))
    return DesktopInstanceProjection(
        instance_id=instance_id,
        content_id=actual_content_id,
        stage=stage,
        runtime_state=runtime_state,
        desired=desired,
        graph=g,
    )


# ============================================================================
# Pillar 3: Memory & Recall (`MonitoredSession`, `SessionStep`, and `Todo` JSON)
# ============================================================================


#: 五个内核的名字只在本体层留一份定义（`runtime.py`），这里从那里导入。
#: 从前两份各写一遍（内容相同），加第六个内核时必然漏改一处，本模块这一份已删。


@dataclass(frozen=True, kw_only=True)
class SessionRecordProjection:
    """Projected 5-part Agent decomposition plus immutable `SessionStepEvent` nodes."""

    decomposition: AgentFivePartDecomposition
    step_events: tuple[Event, ...]
    graph: OntologyGraph

    @property
    def session_process(self) -> Process:
        return self.decomposition.session_process

    @property
    def lifecycle_state(self) -> QualityState | None:
        return self.decomposition.lifecycle_state

    @property
    def origin_state(self) -> QualityState:
        return self.decomposition.origin_state

    @property
    def delivery_surface_state(self) -> QualityState | None:
        return self.decomposition.delivery_surface_state

    @property
    def governance_policy(self) -> RulePolicy | None:
        return self.decomposition.governance_policy

    @property
    def role(self) -> Role:
        return self.decomposition.role

    @property
    def kernel(self) -> Actor:
        return self.decomposition.kernel

    @property
    def transcript_artifact(self) -> InformationEntity:
        return self.decomposition.transcript_artifact


SessionProcessProjection = SessionRecordProjection


def project_session_dict(
    raw_session: Mapping[str, Any],
    *,
    raw_steps: Sequence[Mapping[str, Any]] = (),
    is_worker: bool = False,
    profile_id: str | None = None,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> SessionRecordProjection:
    """Project a `MonitoredSession` dict and optional `SessionStep` dicts into an `OntologyGraph`."""
    g = graph if graph is not None else OntologyGraph()

    session_id = str(raw_session.get("session_id", "")).strip()
    raw_agent_type = (
        raw_session.get("agent_type")
        or raw_session.get("agent_family")
        or raw_session.get("agent_kernel")
        or ""
    )
    agent_type = str(raw_agent_type).strip().lower()
    if not session_id or not agent_type:
        raise ProjectionValidationError(
            "Session JSON must provide non-empty 'session_id' and 'agent_type'."
        )
    if agent_type not in SESSION_VALID_KERNELS:
        raise ProjectionValidationError(
            f"Unknown agent kernel '{agent_type}'. Allowed kernels: {sorted(SESSION_VALID_KERNELS)}."
        )

    raw_status = raw_session.get("status")
    status = normalize_session_lifecycle_state(str(raw_status) if raw_status is not None else "running")
    raw_source = raw_session.get("source") or raw_session.get("origin")
    source = normalize_session_origin(
        str(raw_source) if raw_source is not None else "terminal",
        is_worker=is_worker,
    )
    has_conv_key = bool(
        raw_session.get("has_conv_key")
        or str(
            raw_session.get("conv_key")
            or raw_session.get("FRAGO_CONV_KEY")
            or ""
        ).strip()
    )
    surface_override = (
        str(raw_session["delivery_surface"]).strip()
        if raw_session.get("delivery_surface")
        else (
            str(raw_session["FRAGO_SURFACE"]).strip()
            if raw_session.get("FRAGO_SURFACE")
            else None
        )
    )
    role_cls = "SubtaskWorkerRole" if is_worker else "PrimarySchedulerRole"
    transcript_uri = str(
        raw_session.get("source_jsonl")
        or raw_session.get("source_file")
        or f"~/.frago/sessions/{agent_type}/{session_id}/raw.jsonl"
    )

    decomp = decompose_agent_session(
        agent_family=agent_type,
        session_id=session_id,
        role_class_id=role_cls,
        session_state=status,
        origin=source,
        profile_id=profile_id,
        transcript_uri=transcript_uri,
        has_conv_key=has_conv_key,
        surface_override=surface_override,
        registry=registry,
        graph=g,
    )

    step_events: list[Event] = []
    for raw_step in raw_steps:
        step_type = str(raw_step.get("type", "system"))
        raw_ts = raw_step.get("timestamp")
        occurred_at = (
            datetime.fromisoformat(str(raw_ts))
            if isinstance(raw_ts, str)
            else (raw_ts if isinstance(raw_ts, datetime) else datetime.now())
        )
        evt = registry.create(
            "SessionStepEvent",
            event_type=step_type,
            causal_source_id=decomp.session_process.ontological_id(),
            occurred_at=occurred_at,
            payload={
                "step_id": int(raw_step.get("step_id", 1)),
                "raw_uuid": str(raw_step.get("raw_uuid", "")),
                "tool_name": raw_step.get("tool_name"),
            },
        )
        assert isinstance(evt, Event)
        g.link(decomp.session_process, "emits", evt)
        step_events.append(evt)

    return SessionRecordProjection(
        decomposition=decomp,
        step_events=tuple(step_events),
        graph=g,
    )


def project_session_process_dict(
    raw_session: Mapping[str, Any],
    *,
    raw_steps: Sequence[Mapping[str, Any]] = (),
    is_worker: bool = False,
    profile_id: str | None = None,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> SessionRecordProjection:
    """Project a session dictionary into an ontological process graph (canonical entrypoint)."""
    return project_session_dict(
        raw_session,
        raw_steps=raw_steps,
        is_worker=is_worker,
        profile_id=profile_id,
        registry=registry,
        graph=graph,
    )


# ============================================================================
# Pillar 3b: Async Callback Delivery (`~/.frago/sessions/async_dispatches/<job_id>.json`)
# ============================================================================

CALLBACK_DELIVERY_STATES: tuple[str, ...] = ("queued", "delivering", "delivered", "failed")
CALLBACK_DELIVERY_CHANNELS: tuple[str, ...] = ("idle_batch", "hook_piggyback")
CALLBACK_INBOX_PENDING_STATES: frozenset[str] = frozenset({"queued", "delivering"})
CALLBACK_DELIVERY_FAILURE_KINDS: frozenset[str] = frozenset({"transient", "permanent"})
CALLBACK_WAIT_DISPOSITIONS: tuple[str, ...] = (
    "eligible",
    "blocked_by_card",
    "human_queue_pending",
    "session_busy",
    "not_stopped",
    "caller_unreachable",
)
CALLBACK_LEGITIMATE_WAIT_DISPOSITIONS: frozenset[str] = frozenset(
    {
        "eligible",
        "blocked_by_card",
        "human_queue_pending",
        "session_busy",
        "not_stopped",
    }
)
CALLBACK_ORPHAN_REAP_REASONS: frozenset[str] = frozenset(
    {
        "orphan_watcher_dead",
        "orphan_caller_unreachable",
        "orphan_delivering_watcher_dead",
    }
)
CALLBACK_ORPHAN_REAP_TRIGGERS: frozenset[str] = frozenset(
    {"startup_reconcile", "periodic_reconcile", "manual"}
)
CALLBACK_ORPHAN_RUNNING_GRACE_S: float = 300.0
CALLBACK_ORPHAN_DELIVERING_UNREACHABLE_GRACE_S: float = 1800.0
CALLBACK_ORPHAN_DELIVERING_WATCHER_DEAD_GRACE_S: float = 4 * 3600.0
CALLBACK_ORPHAN_MIN_UNREACHABLE_SCANS: int = 2
CALLBACK_DELIVERY_TRANSITIONS: Mapping[str, frozenset[str]] = {
    "queued": frozenset({"delivering", "failed"}),
    "delivering": frozenset({"delivered", "queued", "failed"}),
    "delivered": frozenset(),
    "failed": frozenset({"queued"}),
}
"""Legal callback-delivery transitions.

``queued → delivering → delivered`` is the only road to ``delivered``; a transient delivery
failure goes ``delivering → queued`` (re-queued with backoff); ``failed`` is reachable from
``queued`` or ``delivering`` once retries are exhausted or the target is unreachable;
``failed → queued`` is a controlled recovery edge (enforced by Gate 3 contract: requires
non-empty ``reason`` and ``failure_kind != 'permanent'``). ``delivered`` is strictly terminal.
The registry's generic state table is a full mesh, so the narrower contract is pinned here.
"""


def is_legal_callback_delivery_transition(from_state: str, to_state: str) -> bool:
    """Whether ``from_state → to_state`` is allowed for a `CallbackDeliveryProcess`."""
    return to_state in CALLBACK_DELIVERY_TRANSITIONS.get(from_state, frozenset())


def infer_callback_delivery_state(raw_job: Mapping[str, Any]) -> str | None:
    """Read the delivery state from a dispatch ledger dict.

    New ledgers carry ``delivery_state``. Legacy ledgers (before delivery was modelled)
    only have ``status``, whose ``completed`` historically meant "worker ok and callback
    sent": map it to ``delivered``; ``failed`` to ``failed``; anything still in flight
    (``pending`` / ``running`` / ``delivering``) to ``queued``. ``superseded`` jobs never
    deliver and are not projected (returns None).
    """
    explicit = raw_job.get("delivery_state")
    if explicit:
        value = str(explicit).strip().lower()
        if value not in CALLBACK_DELIVERY_STATES:
            raise ProjectionValidationError(
                f"Unknown callback delivery_state '{value}'. Allowed: {list(CALLBACK_DELIVERY_STATES)}."
            )
        return value
    status = str(raw_job.get("status") or "").strip().lower()
    if status == "completed":
        return "delivered"
    if status == "failed":
        return "failed"
    if status in {"pending", "running", "delivering"}:
        return "queued"
    return None


@dataclass(frozen=True, kw_only=True)
class CallbackDeliveryProjection:
    """Projected `CallbackDeliveryProcess` (+R, keyed by job_id) and its `CallbackDeliveryState` (~R)."""

    job_id: str
    caller_session_id: str
    worker_session_id: str | None
    process: Process
    state: QualityState
    worker_succeeded: bool | None
    graph: OntologyGraph
    delivery_channel: str | None = None
    delivery_failure_kind: str | None = None
    next_retry_at: str | None = None
    wait_disposition: str | None = None
    wait_disposition_state: QualityState | None = None
    first_eligible_at: str | None = None
    failure_kind: str | None = None
    reaped_at: str | None = None
    reap_reason: str | None = None
    reap_trigger: str | None = None
    prior_wait_disposition: str | None = None


def project_callback_delivery_dict(
    raw_job: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> CallbackDeliveryProjection:
    """Project an async dispatch ledger dict into `CallbackDeliveryProcess` + `CallbackDeliveryState`.

    Worker outcome (``exit_code``) and delivery outcome are kept apart: ``worker_succeeded``
    comes from ``exit_code`` only, the state node from ``delivery_state`` only. A ledger whose
    ``status`` says ``completed`` while delivery is not ``delivered`` violates the
    dispatch-status subordination rule and is rejected.
    """
    g = graph if graph is not None else OntologyGraph()

    job_id = str(raw_job.get("job_id") or "").strip()
    caller = str(raw_job.get("caller_session_id") or "").strip()
    if not job_id or not caller:
        raise ProjectionValidationError(
            "Dispatch JSON must provide non-empty 'job_id' and 'caller_session_id'."
        )
    delivery_state = infer_callback_delivery_state(raw_job)
    if delivery_state is None:
        raise ProjectionValidationError(
            f"Dispatch job '{job_id}' (status={raw_job.get('status')!r}) has no callback delivery to project."
        )
    if str(raw_job.get("status") or "") == "completed" and delivery_state != "delivered":
        raise ProjectionValidationError(
            f"Dispatch job '{job_id}' is 'completed' but callback delivery is '{delivery_state}'; "
            "completed requires delivered."
        )

    process_uid = f"callback-delivery:{job_id}"
    existing = g.get_entity(process_uid)
    if isinstance(existing, Process):
        process = existing
    else:
        created = registry.create(
            "CallbackDeliveryProcess", process_uid=process_uid, state=delivery_state
        )
        assert isinstance(created, Process)
        process = created

    state = registry.create(
        "CallbackDeliveryState",
        bearer_id=process.ontological_id(),
        context_id=f"caller:{caller}",
        value=delivery_state,
    )
    assert isinstance(state, QualityState)
    g.link(process, "exhibits_state", state, replace_functional=True)

    caller_uid = f"session:{caller}"
    caller_proc = g.get_entity(caller_uid)
    if not isinstance(caller_proc, Process):
        caller_proc = registry.create("AgentSessionProcess", process_uid=caller_uid)
        assert isinstance(caller_proc, Process)
    g.link(process, "delivers_to_session", caller_proc)

    raw_exit = raw_job.get("exit_code")
    worker_succeeded: bool | None
    if raw_exit is None:
        worker_succeeded = None
    else:
        try:
            worker_succeeded = int(raw_exit) == 0
        except (TypeError, ValueError):
            worker_succeeded = False
    worker_sid = str(raw_job.get("target_session_id") or "").strip() or None

    if worker_sid:
        worker_uid = f"session:{worker_sid}"
        worker_proc = g.get_entity(worker_uid)
        if not isinstance(worker_proc, Process):
            worker_proc = registry.create("AgentSessionProcess", process_uid=worker_uid)
            assert isinstance(worker_proc, Process)
        g.link(process, "dispatched_from_worker", worker_proc)

    raw_channel = raw_job.get("delivery_channel")
    delivery_channel: str | None = None
    if raw_channel is not None and str(raw_channel).strip():
        ch = str(raw_channel).strip()
        if ch not in CALLBACK_DELIVERY_CHANNELS:
            raise ProjectionValidationError(
                f"Unknown callback delivery_channel '{ch}'. Allowed: {list(CALLBACK_DELIVERY_CHANNELS)}."
            )
        delivery_channel = ch
    raw_failure_kind = raw_job.get("delivery_failure_kind")
    delivery_failure_kind = str(raw_failure_kind).strip().lower() if raw_failure_kind else None
    raw_job_failure_kind = raw_job.get("failure_kind")
    failure_kind = (
        str(raw_job_failure_kind).strip().lower()
        if raw_job_failure_kind is not None and str(raw_job_failure_kind).strip()
        else delivery_failure_kind
    )
    if failure_kind and failure_kind not in CALLBACK_DELIVERY_FAILURE_KINDS:
        raise ProjectionValidationError(
            f"Unknown callback failure_kind '{failure_kind}'. Allowed: {sorted(CALLBACK_DELIVERY_FAILURE_KINDS)}."
        )
    raw_next_retry = raw_job.get("next_retry_at")
    next_retry_at = str(raw_next_retry).strip() if raw_next_retry else None

    raw_wait_disp = raw_job.get("wait_disposition")
    wait_disposition: str | None = None
    wait_disposition_state: QualityState | None = None
    if raw_wait_disp is not None and str(raw_wait_disp).strip():
        wd = str(raw_wait_disp).strip().lower()
        if wd not in CALLBACK_WAIT_DISPOSITIONS:
            raise ProjectionValidationError(
                f"Unknown callback wait_disposition '{wd}'. Allowed: {list(CALLBACK_WAIT_DISPOSITIONS)}."
            )
        wait_disposition = wd
        ws = registry.create(
            "CallbackWaitDisposition",
            bearer_id=process.ontological_id(),
            context_id=f"caller:{caller}",
            value=wd,
        )
        assert isinstance(ws, QualityState)
        g.link(process, "exhibits_state", ws, replace_functional=True)
        wait_disposition_state = ws

    raw_prior_wd = raw_job.get("prior_wait_disposition")
    prior_wait_disposition: str | None = None
    if raw_prior_wd is not None and str(raw_prior_wd).strip():
        pwd = str(raw_prior_wd).strip().lower()
        if pwd not in CALLBACK_WAIT_DISPOSITIONS:
            raise ProjectionValidationError(
                f"Unknown callback prior_wait_disposition '{pwd}'. Allowed: {list(CALLBACK_WAIT_DISPOSITIONS)}."
            )
        prior_wait_disposition = pwd

    raw_first_eligible = raw_job.get("first_eligible_at")
    first_eligible_at = str(raw_first_eligible).strip() if raw_first_eligible else None
    raw_reaped_at = raw_job.get("reaped_at")
    reaped_at = str(raw_reaped_at).strip() if raw_reaped_at else None
    raw_reap_reason = raw_job.get("reap_reason")
    reap_reason: str | None = None
    if raw_reap_reason is not None and str(raw_reap_reason).strip():
        rr = str(raw_reap_reason).strip()
        if rr not in CALLBACK_ORPHAN_REAP_REASONS:
            raise ProjectionValidationError(
                f"Unknown callback reap_reason '{rr}'. Allowed: {sorted(CALLBACK_ORPHAN_REAP_REASONS)}."
            )
        reap_reason = rr
    raw_reap_trigger = raw_job.get("reap_trigger")
    reap_trigger = str(raw_reap_trigger).strip() if raw_reap_trigger else None

    return CallbackDeliveryProjection(
        job_id=job_id,
        caller_session_id=caller,
        worker_session_id=worker_sid,
        process=process,
        state=state,
        worker_succeeded=worker_succeeded,
        graph=g,
        delivery_channel=delivery_channel,
        delivery_failure_kind=delivery_failure_kind,
        next_retry_at=next_retry_at,
        wait_disposition=wait_disposition,
        wait_disposition_state=wait_disposition_state,
        first_eligible_at=first_eligible_at,
        failure_kind=failure_kind,
        reaped_at=reaped_at,
        reap_reason=reap_reason,
        reap_trigger=reap_trigger,
        prior_wait_disposition=prior_wait_disposition,
    )


# ============================================================================
# DispatchRunProcess (+R) & DispatchRunState (~R) — PM-RELEASE-20261223-DISPATCH-CARD-AND-STATE-1
# ============================================================================

DISPATCH_RUN_STATES: tuple[str, ...] = (
    "running",
    "awaiting_child_decision",
    "awaiting_callback_delivery",
    "stalled",
    "callback_delivered",
    "cancelled",
    "superseded",
    "failed_no_callback",
    "sync_finished",
)
DISPATCH_RUN_ACTIVE_STATES: frozenset[str] = frozenset(
    {
        "running",
        "awaiting_child_decision",
        "awaiting_callback_delivery",
        "stalled",
    }
)
DISPATCH_RUN_TERMINAL_STATES: frozenset[str] = frozenset(
    {
        "callback_delivered",
        "cancelled",
        "superseded",
        "failed_no_callback",
        "sync_finished",
    }
)
DISPATCH_RUN_KINDS: frozenset[str] = frozenset({"worker", "employee", "clone", "drive_send"})
DISPATCH_RUN_MODES: frozenset[str] = frozenset(
    {"new", "resume", "invoke", "ask", "clone", "clone_resume", "send"}
)
DISPATCH_MODEL_SOURCES: frozenset[str] = frozenset(
    {"explicit", "profile_default", "role_default", "harness_default", "unknown"}
)
DISPATCH_PROMPT_SOURCES: frozenset[str] = frozenset({"inline", "file"})
DISPATCH_EXECUTION_OUTCOMES: frozenset[str] = frozenset(
    {"succeeded", "failed", "timeout", "needs_input"}
)
DISPATCH_PROJECTION_FORBIDDEN_FIELDS: frozenset[str] = frozenset(
    {"env_list", "api_key", "auth_token", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"}
)
DISPATCH_RUN_PROJECTION_FIELDS: tuple[str, ...] = (
    "job_id",
    "caller_session_id",
    "target_session_id",
    "launch_handle",
    "session_jump_ready",
    "kind",
    "mode",
    "employee_id",
    "employee_title",
    "clone_label",
    "clone_depth",
    "target_turn_seq",
    "harness",
    "profile_id",
    "profile_name",
    "model",
    "model_source",
    "prompt_source",
    "prompt_file",
    "user_prompt",
    "task_summary",
    "expects_callback",
    "state",
    "awaiting_callback",
    "execution_outcome",
    "wait_disposition",
    "delivery_state",
    "blocked_reason",
    "report_file",
    "cwd",
    "caller_tool_call_id",
    "created_at",
    "claimed_at",
    "execution_completed_at",
    "callback_delivered_at",
    "updated_at",
)

_FRAGO_WRAPPER_TAG_RE = re.compile(
    r"<frago-(?:employee|employee-clone|prompt-file)\b[^>]*>.*?</frago-(?:employee|employee-clone|prompt-file)>",
    re.DOTALL,
)
_PEER_HEADER_RE = re.compile(r"^【跨域同侪协查请求（[^】]*）】\s*\n?")
_TIMEOUT_ERROR_RE = re.compile(r"(?:timed?\s*out|timeout|超时)", re.IGNORECASE)


def strip_system_prompt_wrapper(raw_prompt: str | None, *, fallback_summary: str = "") -> str:
    """Strip injected `<frago-employee*>` / `<frago-prompt-file>` system wrappers from legacy prompts."""
    text = str(raw_prompt or "")
    if not text.strip():
        return str(fallback_summary or "").strip()
    cleaned = _FRAGO_WRAPPER_TAG_RE.sub("", text).strip()
    cleaned = _PEER_HEADER_RE.sub("", cleaned).strip()
    if cleaned:
        return cleaned
    return str(fallback_summary or "").strip()


def derive_dispatch_execution_outcome(raw_job: Mapping[str, Any]) -> str | None:
    """Derive orthogonal child execution outcome (`succeeded|failed|timeout|needs_input|None`)."""
    status = str(raw_job.get("status") or "").strip().lower()
    exec_done = str(raw_job.get("execution_completed_at") or "").strip()
    worker_done = str(raw_job.get("worker_finished_at") or "").strip()
    completed_at = str(raw_job.get("completed_at") or "").strip()
    delivery_state = str(raw_job.get("delivery_state") or "").strip().lower()
    blocked_reason = str(raw_job.get("blocked_reason") or "").strip().lower()

    finished_execution = bool(
        exec_done
        or worker_done
        or completed_at
        or delivery_state == "delivered"
        or status in ("delivering", "completed", "failed", "sync_finished")
    )
    if not finished_execution:
        return None
    if blocked_reason == "decision_card":
        return "needs_input"

    raw_exit = raw_job.get("exit_code")
    err_text = str(raw_job.get("error") or "")
    if _TIMEOUT_ERROR_RE.search(err_text):
        return "timeout"
    if raw_exit is not None:
        try:
            if int(raw_exit) == 0 and status != "failed":
                return "succeeded"
            return "failed"
        except (TypeError, ValueError):
            return "failed"
    return "failed" if status == "failed" else "succeeded"


def derive_dispatch_run_state(
    raw_job: Mapping[str, Any],
    *,
    is_stalled: bool = False,
    child_awaiting_decision: bool = False,
) -> str:
    """Authoritative mapping from raw dispatch ledger dict to 9-state `DispatchRunState`."""
    raw_expects = raw_job.get("expects_callback")
    expects_callback = True if raw_expects is None else bool(raw_expects)
    status = str(raw_job.get("status") or "pending").strip().lower()
    delivery_state = str(raw_job.get("delivery_state") or "").strip().lower()
    superseded_by = str(raw_job.get("superseded_by") or "").strip()
    blocked_reason = str(raw_job.get("blocked_reason") or "").strip().lower()
    reaped_at = str(raw_job.get("reaped_at") or "").strip()
    exec_done = str(raw_job.get("execution_completed_at") or "").strip()

    if not expects_callback:
        if status in ("completed", "failed", "cancelled", "superseded", "sync_finished") or exec_done:
            return "sync_finished"
        return "stalled" if is_stalled else "running"

    if status == "cancelled":
        return "cancelled"
    if status == "superseded" or superseded_by:
        return "superseded"
    if delivery_state == "delivered" or (status == "completed" and delivery_state != "failed"):
        return "callback_delivered"
    if status == "failed" or delivery_state == "failed" or reaped_at:
        return "failed_no_callback"

    if status == "delivering" or (exec_done and delivery_state in ("queued", "delivering")):
        if is_stalled:
            return "stalled"
        return "awaiting_callback_delivery"

    if blocked_reason == "decision_card" or child_awaiting_decision:
        return "awaiting_child_decision"
    if is_stalled:
        return "stalled"
    return "running"


@dataclass(frozen=True, kw_only=True)
class DispatchRunProjection:
    """Whitelisted public projection of `DispatchRunProcess` (+R) + `DispatchRunState` (~R).

    Strictly excludes `env_list` and any credential/environment fields.
    """

    job_id: str
    caller_session_id: str
    target_session_id: str
    launch_handle: str | None
    session_jump_ready: bool
    kind: str
    mode: str
    employee_id: str | None
    employee_title: str | None
    clone_label: str | None
    clone_depth: int | None
    target_turn_seq: int
    harness: str
    profile_id: str | None
    profile_name: str | None
    model: str | None
    model_source: str
    prompt_source: str
    prompt_file: str | None
    user_prompt: str
    task_summary: str
    expects_callback: bool
    state: str
    awaiting_callback: bool
    execution_outcome: str | None
    wait_disposition: str | None
    delivery_state: str | None
    blocked_reason: str | None
    report_file: str | None
    cwd: str | None
    caller_tool_call_id: str | None
    created_at: str | None
    claimed_at: str | None
    execution_completed_at: str | None
    callback_delivered_at: str | None
    updated_at: str | None
    process: Process
    state_node: QualityState
    graph: OntologyGraph

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize strictly through the 36-field contract whitelist (zero credential leakage)."""
        payload: dict[str, Any] = {
            "job_id": self.job_id,
            "caller_session_id": self.caller_session_id,
            "target_session_id": self.target_session_id,
            "launch_handle": self.launch_handle,
            "session_jump_ready": self.session_jump_ready,
            "kind": self.kind,
            "mode": self.mode,
            "employee_id": self.employee_id,
            "employee_title": self.employee_title,
            "clone_label": self.clone_label,
            "clone_depth": self.clone_depth,
            "target_turn_seq": self.target_turn_seq,
            "harness": self.harness,
            "profile_id": self.profile_id,
            "profile_name": self.profile_name,
            "model": self.model,
            "model_source": self.model_source,
            "prompt_source": self.prompt_source,
            "prompt_file": self.prompt_file,
            "user_prompt": self.user_prompt,
            "task_summary": self.task_summary,
            "expects_callback": self.expects_callback,
            "state": self.state,
            "awaiting_callback": self.awaiting_callback,
            "execution_outcome": self.execution_outcome,
            "wait_disposition": self.wait_disposition,
            "delivery_state": self.delivery_state,
            "blocked_reason": self.blocked_reason,
            "report_file": self.report_file,
            "cwd": self.cwd,
            "caller_tool_call_id": self.caller_tool_call_id,
            "created_at": self.created_at,
            "claimed_at": self.claimed_at,
            "execution_completed_at": self.execution_completed_at,
            "callback_delivered_at": self.callback_delivered_at,
            "updated_at": self.updated_at,
        }
        return payload


def _opt_clean_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s or None


def project_dispatch_run_dict(
    raw_job: Mapping[str, Any],
    *,
    employee_title: str | None = None,
    session_jump_ready: bool | None = None,
    is_stalled: bool = False,
    child_awaiting_decision: bool = False,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> DispatchRunProjection:
    """Project an `AsyncDispatchJob` ledger dict into `DispatchRunProcess` (+R) + `DispatchRunState` (~R).

    Hard security invariant: `env_list` and any credential/environment fields are NEVER read or emitted.
    """
    g = graph if graph is not None else OntologyGraph()

    job_id = str(raw_job.get("job_id") or "").strip()
    caller = str(raw_job.get("caller_session_id") or "").strip()
    target_sid = str(raw_job.get("target_session_id") or "").strip()
    if not job_id or not caller:
        raise ProjectionValidationError(
            "DispatchRunProjection requires non-empty 'job_id' and 'caller_session_id'."
        )

    raw_kind = str(raw_job.get("kind") or "worker").strip().lower()
    kind = raw_kind if raw_kind in DISPATCH_RUN_KINDS else "worker"
    raw_mode = str(raw_job.get("mode") or "new").strip().lower()
    mode = raw_mode if raw_mode in DISPATCH_RUN_MODES else "new"

    raw_expects = raw_job.get("expects_callback")
    expects_callback = True if raw_expects is None else bool(raw_expects)

    state = derive_dispatch_run_state(
        raw_job,
        is_stalled=is_stalled,
        child_awaiting_decision=child_awaiting_decision,
    )
    if state not in DISPATCH_RUN_STATES:
        raise ProjectionValidationError(f"Invalid DispatchRunState '{state}'.")

    awaiting_callback = bool(expects_callback) and (state in DISPATCH_RUN_ACTIVE_STATES)
    execution_outcome = derive_dispatch_execution_outcome(raw_job)

    launch_handle = _opt_clean_str(raw_job.get("launch_handle")) or (target_sid or None)
    claimed_at = _opt_clean_str(raw_job.get("claimed_at"))
    harness = str(raw_job.get("agent") or raw_job.get("harness") or "").strip().lower() or "claude"

    if session_jump_ready is not None:
        jump_ready = bool(session_jump_ready)
    elif raw_job.get("session_jump_ready") is not None:
        jump_ready = bool(raw_job.get("session_jump_ready"))
    else:
        jump_ready = bool(target_sid)

    raw_model_source = str(raw_job.get("model_source") or "").strip().lower()
    model = _opt_clean_str(raw_job.get("model"))
    if raw_model_source in DISPATCH_MODEL_SOURCES:
        model_source = raw_model_source
    elif model:
        model_source = "unknown"
    else:
        model_source = "unknown"

    prompt_file = _opt_clean_str(raw_job.get("prompt_file"))
    raw_prompt_source = str(raw_job.get("prompt_source") or "").strip().lower()
    if raw_prompt_source in DISPATCH_PROMPT_SOURCES:
        prompt_source = raw_prompt_source
    else:
        prompt_source = "file" if prompt_file else "inline"

    task_summary = str(raw_job.get("task_summary") or "").strip()
    raw_user_prompt = _opt_clean_str(raw_job.get("user_prompt"))
    if raw_user_prompt is not None:
        user_prompt = raw_user_prompt
    else:
        user_prompt = strip_system_prompt_wrapper(
            raw_job.get("prompt"),
            fallback_summary=task_summary,
        )
    if not task_summary and user_prompt:
        task_summary = user_prompt[:240]

    raw_clone_depth = raw_job.get("clone_depth")
    if kind == "clone":
        try:
            clone_depth: int | None = max(1, int(raw_clone_depth or 1))
        except (TypeError, ValueError):
            clone_depth = 1
    else:
        try:
            parsed_cd = int(raw_clone_depth) if raw_clone_depth is not None else 0
            clone_depth = parsed_cd if parsed_cd > 0 else None
        except (TypeError, ValueError):
            clone_depth = None

    try:
        target_turn_seq = max(0, int(raw_job.get("turn_seq") or 0))
    except (TypeError, ValueError):
        target_turn_seq = 0

    raw_delivery_state = _opt_clean_str(raw_job.get("delivery_state"))
    # While still running (before execution completes), expose delivery_state only once relevant or present
    status_lower = str(raw_job.get("status") or "").strip().lower()
    if status_lower in ("pending", "running") and not _opt_clean_str(raw_job.get("execution_completed_at")):
        delivery_state_out: str | None = None
    else:
        delivery_state_out = raw_delivery_state.lower() if raw_delivery_state else None

    process_uid = f"dispatch-run:{job_id}"
    existing_proc = g.get_entity(process_uid)
    if isinstance(existing_proc, Process):
        process = existing_proc
    else:
        created_proc = registry.create("DispatchRunProcess", process_uid=process_uid, state=state)
        assert isinstance(created_proc, Process)
        process = created_proc

    state_node = registry.create(
        "DispatchRunState",
        bearer_id=process.ontological_id(),
        context_id=f"caller:{caller}",
        value=state,
    )
    assert isinstance(state_node, QualityState)
    g.link(process, "exhibits_state", state_node, replace_functional=True)

    caller_uid = f"session:{caller}"
    caller_proc = g.get_entity(caller_uid)
    if not isinstance(caller_proc, Process):
        caller_proc = registry.create("AgentSessionProcess", process_uid=caller_uid)
        assert isinstance(caller_proc, Process)
    g.link(process, "delivers_to_session", caller_proc)

    if target_sid:
        target_uid = f"session:{target_sid}"
        target_proc = g.get_entity(target_uid)
        if not isinstance(target_proc, Process):
            target_proc = registry.create("AgentSessionProcess", process_uid=target_uid)
            assert isinstance(target_proc, Process)
        g.link(process, "dispatched_from_worker", target_proc)

    return DispatchRunProjection(
        job_id=job_id,
        caller_session_id=caller,
        target_session_id=target_sid,
        launch_handle=launch_handle,
        session_jump_ready=jump_ready,
        kind=kind,
        mode=mode,
        employee_id=_opt_clean_str(raw_job.get("employee_id")),
        employee_title=_opt_clean_str(employee_title) or _opt_clean_str(raw_job.get("employee_title")),
        clone_label=_opt_clean_str(raw_job.get("clone_label")),
        clone_depth=clone_depth,
        target_turn_seq=target_turn_seq,
        harness=harness,
        profile_id=_opt_clean_str(raw_job.get("profile_id")),
        profile_name=_opt_clean_str(raw_job.get("profile_name")),
        model=model,
        model_source=model_source,
        prompt_source=prompt_source,
        prompt_file=prompt_file,
        user_prompt=user_prompt,
        task_summary=task_summary,
        expects_callback=expects_callback,
        state=state,
        awaiting_callback=awaiting_callback,
        execution_outcome=execution_outcome,
        wait_disposition=_opt_clean_str(raw_job.get("wait_disposition")),
        delivery_state=delivery_state_out,
        blocked_reason=_opt_clean_str(raw_job.get("blocked_reason")),
        report_file=_opt_clean_str(raw_job.get("report_file")),
        cwd=_opt_clean_str(raw_job.get("cwd")),
        caller_tool_call_id=_opt_clean_str(raw_job.get("caller_tool_call_id")),
        created_at=_opt_clean_str(raw_job.get("created_at")),
        claimed_at=claimed_at,
        execution_completed_at=_opt_clean_str(raw_job.get("execution_completed_at")),
        callback_delivered_at=_opt_clean_str(raw_job.get("delivered_at")),
        updated_at=_opt_clean_str(raw_job.get("updated_at")),
        process=process,
        state_node=state_node,
        graph=g,
    )


def project_todo_dict(
    raw_todo: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> InformationEntity:
    """Project a `~/.frago/todo/<id>.json` dict into a `TodoHandoffArtifact` and link its sessions."""
    g = graph if graph is not None else OntologyGraph()

    todo_id = str(raw_todo.get("id", "")).strip()
    title = str(raw_todo.get("title", "")).strip()
    if not todo_id or not title:
        raise ProjectionValidationError("Todo JSON requires non-empty 'id' and 'title'.")

    status = str(raw_todo.get("status", "todo"))
    if status not in TODO_VALID_STATUSES:
        raise MutabilityViolationError(
            f"Todo '{todo_id}' has invalid status '{status}' (expected one of {sorted(TODO_VALID_STATUSES)})."
        )

    drop_reason = raw_todo.get("drop_reason")
    if status == "dropped" and (not drop_reason or not str(drop_reason).strip()):
        raise MutabilityViolationError(
            f"Todo '{todo_id}' has status=='dropped' but is missing a required 'drop_reason'."
        )

    artifact = registry.create(
        "TodoHandoffArtifact",
        artifact_uri=f"todo://{todo_id}",
        content=f"{todo_id}:{title}:{status}:{raw_todo.get('updated', '')}",
    )
    assert isinstance(artifact, InformationEntity)
    g.register_entity(artifact)

    sessions = raw_todo.get("sessions", [])
    if isinstance(sessions, Sequence):
        for sid in sessions:
            proc_uid = f"session:{sid}"
            proc_ent = g.get_entity(proc_uid)
            if isinstance(proc_ent, Process):
                g.link(proc_ent, "produces", artifact)

    return artifact


# ============================================================================
# Pillar 4: Recipes (`RecipeMetadata` Dict & Bidirectional `shares` Handshake)
# ============================================================================


@dataclass(frozen=True, kw_only=True)
class RecipeProjection:
    """Projected ontological entities for a single `RecipeMetadata` dictionary."""

    recipe: Resource
    contract: Contract
    mode_capabilities: tuple[Capability, ...]
    external_command_capabilities: tuple[Capability, ...]
    reads_common: tuple[str, ...]
    shares: str
    graph: OntologyGraph


def project_recipe_metadata_dict(
    raw_recipe: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> RecipeProjection:
    """Project a `RecipeMetadata` dictionary into `RecipeModule`, `RecipeModuleContract`, and capabilities."""
    g = graph if graph is not None else OntologyGraph()

    name = str(raw_recipe.get("name", "")).strip()
    if not name:
        raise ProjectionValidationError("Recipe metadata JSON requires a non-empty 'name'.")
    version = str(raw_recipe.get("version", "1.0.0"))

    recipe_res = registry.create("RecipeModule", uid=f"recipe:{name}")
    assert isinstance(recipe_res, Resource)
    g.register_entity(recipe_res)

    recipe_contract = registry.create(
        "RecipeModuleContract",
        norm_id=f"recipe_contract:{name}",
        semantic_version=version,
    )
    assert isinstance(recipe_contract, Contract)
    g.register_entity(recipe_contract)

    mode_caps: list[Capability] = []
    modes_map = raw_recipe.get("modes", {})
    if isinstance(modes_map, Mapping):
        for mode_name, level in modes_map.items():
            cap = registry.create(
                "RecipeModeCapability",
                bearer_id=recipe_res.ontological_id(),
                context_id=f"mode:{mode_name}:{level}",
            )
            assert isinstance(cap, Capability)
            g.link(recipe_res, "has_capability", cap)
            mode_caps.append(cap)
            if level == "action_triggerable":
                # Also attach a canonical action_triggerable marker capability for PublicExposableRecipe check
                marker_cap = Capability(
                    bearer_id=recipe_res.ontological_id(),
                    context_id=f"mode:{mode_name}",
                    dependent_type="action_triggerable",
                )
                g.link(recipe_res, "has_capability", marker_cap)

    ext_caps: list[Capability] = []
    uses_commands = raw_recipe.get("uses_commands", [])
    if isinstance(uses_commands, Sequence):
        for cmd_name in uses_commands:
            ecap = registry.create(
                "ExternalCommandCapability",
                bearer_id=recipe_res.ontological_id(),
                context_id=f"cmd:{cmd_name}",
            )
            assert isinstance(ecap, Capability)
            g.link(recipe_res, "has_capability", ecap)
            ext_caps.append(ecap)

    if bool(raw_recipe.get("uses_frago_cli", False)):
        fcap = registry.create(
            "ExternalCommandCapability",
            bearer_id=recipe_res.ontological_id(),
            context_id="cli:frago",
        )
        assert isinstance(fcap, Capability)
        g.link(recipe_res, "has_capability", fcap)
        ext_caps.append(fcap)

    reads_common = tuple(str(r) for r in raw_recipe.get("reads_common", []))
    dependencies = tuple(str(d) for d in raw_recipe.get("dependencies", []))
    for upstream_name in (*dependencies, *reads_common):
        upstream_uid = f"recipe:{upstream_name}"
        upstream_ent = g.get_entity(upstream_uid)
        if upstream_ent is None:
            upstream_ent = registry.create("RecipeModule", uid=upstream_uid)
        g.link(recipe_res, "depends_on_module", upstream_ent)

    return RecipeProjection(
        recipe=recipe_res,
        contract=recipe_contract,
        mode_capabilities=tuple(mode_caps),
        external_command_capabilities=tuple(ext_caps),
        reads_common=reads_common,
        shares=str(raw_recipe.get("shares", "")).strip(),
        graph=g,
    )


def verify_recipe_shares_handshake(
    projections: Sequence[RecipeProjection],
) -> list[str]:
    """Verify that every target in `reads_common` declares a non-empty `shares` subpath."""
    by_name: dict[str, RecipeProjection] = {
        p.recipe.ontological_id().removeprefix("recipe:"): p for p in projections
    }
    violations: list[str] = []
    for proj in projections:
        consumer_name = proj.recipe.ontological_id().removeprefix("recipe:")
        for target_name in proj.reads_common:
            target_proj = by_name.get(target_name)
            if target_proj is None:
                violations.append(
                    f"Recipe '{consumer_name}' declares reads_common '{target_name}', which is not registered."
                )
            elif not target_proj.shares:
                violations.append(
                    f"Recipe '{consumer_name}' reads_common '{target_name}', but '{target_name}' declares empty shares."
                )
    return violations


# ============================================================================
# Extended Subsystem Projectors (Browser, Viewer, Recall, Exposure, Schedule, Team)
# ============================================================================


def project_browser_tab_group_dict(
    raw_group: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> Resource:
    """Project a controlled browser tab-group JSON dict into `BrowserTabGroup`, enforcing the 5-tab limit."""
    g = graph if graph is not None else OntologyGraph()
    group_name = str(raw_group.get("group_name", "")).strip()
    if not group_name:
        raise ProjectionValidationError("BrowserTabGroup JSON requires non-empty 'group_name'.")

    tabs = raw_group.get("tabs", [])
    if not isinstance(tabs, Sequence):
        raise ProjectionValidationError("BrowserTabGroup 'tabs' must be a sequence.")
    if len(tabs) > BROWSER_MAX_TABS_PER_GROUP:
        raise ProjectionValidationError(
            f"BrowserTabGroup '{group_name}' has {len(tabs)} tabs, exceeding max limit {BROWSER_MAX_TABS_PER_GROUP}."
        )

    group_res = registry.create("BrowserTabGroup", uid=f"browser_group:{group_name}")
    assert isinstance(group_res, Resource)
    g.register_entity(group_res)
    return group_res


def project_viewer_surface_dict(
    raw_view: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> Resource:
    """Project a dual-world `frago view` surface (`file` vs `recipe`) into `ContentViewerSurface`."""
    g = graph if graph is not None else OntologyGraph()
    world = str(raw_view.get("world", "file")).strip()
    content_id = str(raw_view.get("content_id", "")).strip()
    if world not in {"file", "recipe"} or not content_id:
        raise ProjectionValidationError(
            "ContentViewerSurface requires 'world' in {'file', 'recipe'} and non-empty 'content_id'."
        )
    surface = registry.create(
        "ContentViewerSurface",
        uid=f"viewer:{world}:{content_id}",
    )
    assert isinstance(surface, Resource)
    g.register_entity(surface)
    return surface


@dataclass(frozen=True, kw_only=True)
class DefDomainProjection:
    """Projected `KnowledgeDomain` resource and its `DefKnowledgeEntry` artifacts."""

    domain: Resource
    entries: tuple[InformationEntity, ...]
    graph: OntologyGraph


def project_def_knowledge_dict(
    raw_domain: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> DefDomainProjection:
    """Project a `frago def` domain and structured knowledge entries into `KnowledgeDomain` and `DefKnowledgeEntry`."""
    g = graph if graph is not None else OntologyGraph()
    domain_name = str(raw_domain.get("domain", "")).strip()
    if not domain_name:
        raise ProjectionValidationError("Def knowledge JSON requires a non-empty 'domain'.")

    domain_res = registry.create("KnowledgeDomain", uid=f"domain:{domain_name}")
    assert isinstance(domain_res, Resource)
    g.register_entity(domain_res)

    entries: list[InformationEntity] = []
    raw_entries = raw_domain.get("entries", [])
    if isinstance(raw_entries, Sequence):
        for item in raw_entries:
            if not isinstance(item, Mapping) or not item.get("doc_name"):
                raise ProjectionValidationError("Each def entry requires a non-empty 'doc_name'.")
            doc_name = str(item["doc_name"])
            entry_ent = registry.create(
                "DefKnowledgeEntry",
                artifact_uri=f"def://{domain_name}/{doc_name}",
                content=str(item.get("summary") or item.get("content") or doc_name),
            )
            assert isinstance(entry_ent, InformationEntity)
            g.register_entity(entry_ent)
            entries.append(entry_ent)

    return DefDomainProjection(
        domain=domain_res,
        entries=tuple(entries),
        graph=g,
    )


def project_data_slot_dict(
    raw_slot: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> tuple[Resource, InformationEntity | None]:
    """Project a `DataSlot` path and optional `ContextRecallIndex` into the ontology graph."""
    g = graph if graph is not None else OntologyGraph()
    slot_path = str(raw_slot.get("canonical_slot_path", "")).strip()
    if not slot_path:
        raise ProjectionValidationError("DataSlot JSON requires 'canonical_slot_path'.")

    slot_res = registry.create("DataSlot", uid=f"slot:{slot_path}")
    assert isinstance(slot_res, Resource)
    g.register_entity(slot_res)

    recall_index: InformationEntity | None = None
    subject_slug = str(raw_slot.get("subject_slug", "")).strip()
    if subject_slug:
        idx = registry.create(
            "ContextRecallIndex",
            artifact_uri=f"context://{subject_slug}",
            content=f"{subject_slug}->{slot_path}",
        )
        assert isinstance(idx, InformationEntity)
        g.register_entity(idx)
        recall_index = idx

    return slot_res, recall_index


def project_run_transaction_dict(
    raw_run: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> Process:
    """Project a `frago run` transaction into `RunTransactionProcess` governed by `RunDomainDictSpec`."""
    g = graph if graph is not None else OntologyGraph()
    run_id = str(raw_run.get("run_id", "")).strip()
    canonical_domain = str(raw_run.get("canonical_domain", "")).strip()
    if not run_id or not canonical_domain:
        raise ProjectionValidationError(
            "RunTransaction JSON requires non-empty 'run_id' and 'canonical_domain'."
        )

    proc = registry.create(
        "RunTransactionProcess",
        process_uid=f"run:{run_id}",
        state=str(raw_run.get("state", "running")),
    )
    assert isinstance(proc, Process)
    spec = registry.create(
        "RunDomainDictSpec",
        norm_id=f"run_dict:{canonical_domain}",
    )
    assert isinstance(spec, Specification)
    g.link(proc, "governed_by", spec)

    slot_path = str(raw_run.get("data_slot_path", "")).strip()
    if slot_path:
        slot_uid = f"slot:{slot_path}"
        slot_ent = g.get_entity(slot_uid)
        if not isinstance(slot_ent, Resource):
            slot_ent = registry.create("DataSlot", uid=slot_uid)
            assert isinstance(slot_ent, Resource)
        g.link(proc, "mutates", slot_ent)

    return proc


def project_token_usage_dict(
    raw_usage: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> InformationEntity:
    """Project a token usage calendar entry into `TokenUsageLedger`."""
    g = graph if graph is not None else OntologyGraph()
    date_str = str(raw_usage.get("date", "")).strip()
    agent_family = str(raw_usage.get("agent_family", "")).strip()
    model_name = str(raw_usage.get("model", "")).strip()
    if not date_str or not agent_family or not model_name:
        raise ProjectionValidationError(
            "TokenUsageLedger JSON requires 'date', 'agent_family', and 'model'."
        )
    ledger = registry.create(
        "TokenUsageLedger",
        artifact_uri=f"ledger://{date_str}/{agent_family}/{model_name}",
        content=f"{date_str}:{agent_family}:{model_name}:{raw_usage.get('tokens', 0)}",
    )
    assert isinstance(ledger, InformationEntity)
    g.register_entity(ledger)
    return ledger


def project_recipe_exposure_dict(
    raw_exposure: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> RulePolicy:
    """Project a `RecipeExposurePolicy` and verify `PublicExposableRecipe` axioms when `access == 'public'`.

    The axiom has two clauses, and both are about what an **anonymous reader can
    reach**. Both facts live outside this layer — which may import only the
    standard library and `frago.ontology.*` — so the caller states them:

    * ``unargued_anon_write`` — whether an anonymous caller can reach a write
      through this recipe that **nobody argued for**. Not "the recipe marks an
      ``@action``": a page action is reachable only by the owner now that the
      anonymous zone admits GET and HEAD and those reach `@export` only. Every
      anonymous entrance has to be registered by name in
      `frago.server.security._ANON_POST`, with its reason beside it, and a
      decision is not what this class exists to refuse.
    * ``page_calls_api_from_public_page`` — whether the page fetches
      ``api/<mode>`` in a way the anonymous zone refuses, which is the failure
      ``frago recipe expose --public`` refuses up front.

    Leaving either out means false, which lets a caller project a recipe it
    knows nothing about without claiming anything about it. What the defaults
    must not do is *infer* from the recipe's own declaration — that inference is
    the disagreement with reality this function used to produce for
    `frago_home`, where the recipe marks `@action submit_request`, is published
    `--public`, and both are true.

    A recipe that is not in the graph is not judged: there is nothing to attach
    a capability to, and refusing here would turn "the caller did not project
    the recipe first" into a security verdict.
    """
    from frago.ontology.contracts import (
        ACTION_TRIGGERABLE_CAPABILITY,
        PUBLIC_PAGE_CALLS_BACKEND_CAPABILITY,
    )

    g = graph if graph is not None else OntologyGraph()
    recipe_name = str(raw_exposure.get("recipe_name", "")).strip()
    access = str(raw_exposure.get("access", "owner")).strip()
    if not recipe_name or access not in {"owner", "signed-in", "allow", "public"}:
        raise ProjectionValidationError(
            "RecipeExposurePolicy requires 'recipe_name' and valid 'access' level."
        )

    recipe_uid = f"recipe:{recipe_name}"
    recipe_ent = g.get_entity(recipe_uid)

    # Stated as capabilities, so the axiom reads one shape whether the caller
    # passed the fact in or the recipe already carried it. Built directly rather
    # than through the registry: these two markers are not domain classes in
    # `frago.json` — they are the vocabulary this axiom is written in, and
    # `registry.create` instantiates a declared class by name.
    if recipe_ent is not None:
        if bool(raw_exposure.get("unargued_anon_write", False)):
            g.link(
                recipe_ent,
                "has_capability",
                Capability(
                    bearer_id=recipe_ent.ontological_id(),
                    context_id=f"recipe:{recipe_name}",
                    dependent_type=ACTION_TRIGGERABLE_CAPABILITY,
                ),
            )
        if bool(raw_exposure.get("page_calls_api_from_public_page", False)):
            g.link(
                recipe_ent,
                "has_capability",
                Capability(
                    bearer_id=recipe_ent.ontological_id(),
                    context_id=f"page:{recipe_name}",
                    dependent_type=PUBLIC_PAGE_CALLS_BACKEND_CAPABILITY,
                ),
            )

    if access == "public" and recipe_ent is not None:
        pub_cls = BUILTIN_DEFINED_CLASSES["PublicExposableRecipe"]
        if not pub_cls.matches(recipe_ent, g):
            raise ProjectionValidationError(
                f"Recipe '{recipe_name}' does not satisfy PublicExposableRecipe axioms and cannot be exposed as 'public'."
            )

    policy = registry.create(
        "RecipeExposurePolicy",
        norm_id=f"exposure:{recipe_name}:{access}",
    )
    assert isinstance(policy, RulePolicy)
    g.register_entity(policy)
    return policy


def project_schedule_rule_dict(
    raw_schedule: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> Specification:
    """Project a `frago schedule` entry into `ScheduleRuleSpec` with `target_kind` and optional `employee_id` binding."""
    g = graph if graph is not None else OntologyGraph()
    rule_id = str(raw_schedule.get("id", "")).strip()
    target_kind = str(raw_schedule.get("target_kind", "")).strip()
    allowed_kinds = {"command", "recipe", "agent_prompt", "employee"}
    if not rule_id or target_kind not in allowed_kinds:
        raise ProjectionValidationError(
            "ScheduleRuleSpec requires non-empty 'id' and 'target_kind' in "
            "{'command', 'recipe', 'agent_prompt', 'employee'}."
        )

    spec = registry.create(
        "ScheduleRuleSpec",
        norm_id=f"{target_kind}:{rule_id}",
    )
    assert isinstance(spec, Specification)
    g.register_entity(spec)

    if target_kind == "employee":
        employee_id = str(raw_schedule.get("employee_id", "")).strip()
        if not employee_id:
            raise ProjectionValidationError(
                "ScheduleRuleSpec with target_kind='employee' requires a non-empty 'employee_id'."
            )
        post_uid = employee_id if employee_id.startswith("post:") else f"post:{employee_id}"
        existing_post = g.get_entity(post_uid)
        if isinstance(existing_post, Resource):
            post_res = existing_post
        else:
            created_post = registry.create("EmployeePostResource", uid=post_uid)
            assert isinstance(created_post, Resource)
            post_res = created_post
        g.link(spec, "depends_on_module", post_res)
        for ent in g.entities():
            if (
                isinstance(ent, Role)
                and getattr(ent, "domain_class_id", "") == "DomainEmployeeRole"
                and getattr(ent, "context_id", "") == post_uid
            ):
                g.link(ent, "governed_by", spec)

    return spec


@dataclass(frozen=True, kw_only=True)
class TeamPairingProjection:
    """Projected `HumanPrincipal`, `TeamPeerRole`, and `TeamPairingSecurityPolicy`."""

    principal: Actor
    peer_role: Role
    policy: RulePolicy
    graph: OntologyGraph


@dataclass(frozen=True, kw_only=True)
class EmployeePostProjection:
    """Projected `EmployeePostResource`, `DomainEmployeeRole`, `AgentKernel`, and governed domain/recipe/schedule assets."""

    post: Resource
    employee_role: Role
    kernel: Actor
    #: 这个岗位的绑定方式（`follow_main` / `pinned`），见 `DomainEmployeeRole.kernel_mode`。
    kernel_mode: str
    #: 刚性岗位职能类型（`management` / `execution` / `None`），见 `EmployeePostResource.role_type`。
    role_type: str | None = None
    domains: tuple[Resource, ...]
    recipes: tuple[Resource, ...]
    data_slots: tuple[Resource, ...]
    schedules: tuple[Specification, ...]
    active_sessions: tuple[Process, ...]
    graph: OntologyGraph
    #: 可选轻覆写汇报档案（引用 `ReportingArchetypePolicy` 10 簇之一，缺省保持 `None`）。
    reporting_profile: dict[str, Any] | None = None


def project_employee_post_dict(
    raw_post: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> EmployeePostProjection:
    """Project a proactive fixed employee post dictionary into `EmployeePostResource`, `DomainEmployeeRole`, and its 5-branch edges.

    Models the 5 branches of a proactive domain employee:
    1. Manage KnowledgeDomain (`depends_on_module` from `EmployeePostResource` to `KnowledgeDomain`).
    2. Manage RecipeModule & DataSlot (`depends_on_module` from `EmployeePostResource` to `RecipeModule` and `DataSlot`).
    3. Receive sessions (`initiates` from `DomainEmployeeRole` to `AgentSessionProcess`).
    4. Invokable by contract (`governed_by` linking `DomainEmployeeRole` to `ScheduleRuleSpec` or normative specs).
    5. Bound to an interchangeable `AgentKernel` via `plays_role`.
    """
    g = graph if graph is not None else OntologyGraph()
    post_id = str(raw_post.get("member_post_id", "")).strip()
    agent_kernel_name = str(raw_post.get("agent_kernel", "")).strip()
    if not post_id:
        raise ProjectionValidationError(
            "EmployeePost JSON requires a non-empty 'member_post_id'."
        )

    raw_kernel_mode = raw_post.get("kernel_mode")
    if raw_kernel_mode is not None and str(raw_kernel_mode).strip():
        cleaned_mode = str(raw_kernel_mode).strip().lower()
        if cleaned_mode not in EMPLOYEE_KERNEL_MODES:
            raise ProjectionValidationError(
                f"EmployeePost 'kernel_mode' must be one of {list(EMPLOYEE_KERNEL_MODES)}, "
                f"got '{raw_kernel_mode}'."
            )
    kernel_mode = normalize_kernel_mode(
        None if raw_kernel_mode is None else str(raw_kernel_mode)
    )

    post_spec = registry.get_spec("EmployeePostResource")
    allowed_role_types = set(post_spec.get("allowed_role_types") or EMPLOYEE_ROLE_TYPES)
    raw_role_type = raw_post.get("role_type")
    projected_role_type: str | None = None
    if raw_role_type is not None:
        if not isinstance(raw_role_type, str):
            raise ProjectionValidationError(
                f"EmployeePost 'role_type' must be a string in {sorted(allowed_role_types)}, "
                f"got {type(raw_role_type).__name__}."
            )
        cleaned_role_type = raw_role_type.strip().lower()
        if cleaned_role_type not in allowed_role_types:
            raise ProjectionValidationError(
                f"EmployeePost 'role_type' must be one of {sorted(allowed_role_types)}, "
                f"got '{raw_role_type}'."
            )
        projected_role_type = cleaned_role_type

    try:
        projected_reporting_profile = normalize_reporting_profile(
            raw_post.get("reporting_profile")
        )
    except ValueError as exc:
        raise ProjectionValidationError(str(exc)) from exc

    kernel_spec = registry.get_spec("AgentKernel")
    allowed_kernels = set(kernel_spec.get("allowed_values") or ())
    if not agent_kernel_name or (
        allowed_kernels and agent_kernel_name not in allowed_kernels
    ):
        raise ProjectionValidationError(
            f"EmployeePost JSON requires 'agent_kernel' in {sorted(allowed_kernels)}, got '{agent_kernel_name}'."
        )

    post_uid = post_id if post_id.startswith("post:") else f"post:{post_id}"
    post_res = registry.create("EmployeePostResource", uid=post_uid)
    assert isinstance(post_res, Resource)
    g.register_entity(post_res)

    kernel_uid = f"kernel:{agent_kernel_name}"
    existing_kernel = g.get_entity(kernel_uid)
    if isinstance(existing_kernel, Actor):
        kernel = existing_kernel
    else:
        created_kernel = registry.create("AgentKernel", uid=kernel_uid)
        assert isinstance(created_kernel, Actor)
        kernel = created_kernel

    emp_role = registry.create(
        "DomainEmployeeRole",
        bearer_id=kernel.ontological_id(),
        context_id=post_res.ontological_id(),
    )
    assert isinstance(emp_role, Role)
    g.link(kernel, "plays_role", emp_role)

    # Branch 1: Manage KnowledgeDomain
    raw_domains = raw_post.get("knowledge_domains", [])
    if not isinstance(raw_domains, Sequence) or isinstance(raw_domains, (str, bytes)):
        raise ProjectionValidationError(
            "EmployeePost 'knowledge_domains' must be a list of domain names."
        )
    domains: list[Resource] = []
    for d_name in raw_domains:
        clean_domain = str(d_name).strip()
        if not clean_domain:
            continue
        dom_uid = (
            clean_domain
            if clean_domain.startswith("domain:")
            else f"domain:{clean_domain}"
        )
        existing_dom = g.get_entity(dom_uid)
        if isinstance(existing_dom, Resource):
            dom_res = existing_dom
        else:
            created_dom = registry.create("KnowledgeDomain", uid=dom_uid)
            assert isinstance(created_dom, Resource)
            dom_res = created_dom
        g.link(post_res, "depends_on_module", dom_res)
        domains.append(dom_res)

    # Branch 2: Manage related RecipeModule & DataSlot
    raw_recipes = raw_post.get("recipes", [])
    if not isinstance(raw_recipes, Sequence) or isinstance(raw_recipes, (str, bytes)):
        raise ProjectionValidationError(
            "EmployeePost 'recipes' must be a list of recipe names."
        )
    recipes: list[Resource] = []
    for r_name in raw_recipes:
        clean_recipe = str(r_name).strip()
        if not clean_recipe:
            continue
        rec_uid = (
            clean_recipe
            if clean_recipe.startswith("recipe:")
            else f"recipe:{clean_recipe}"
        )
        existing_rec = g.get_entity(rec_uid)
        if isinstance(existing_rec, Resource):
            rec_res = existing_rec
        else:
            created_rec = registry.create("RecipeModule", uid=rec_uid)
            assert isinstance(created_rec, Resource)
            rec_res = created_rec
        g.link(post_res, "depends_on_module", rec_res)
        recipes.append(rec_res)

    raw_slots = raw_post.get("data_slots", [])
    if not isinstance(raw_slots, Sequence) or isinstance(raw_slots, (str, bytes)):
        raise ProjectionValidationError(
            "EmployeePost 'data_slots' must be a list of canonical slot paths."
        )
    data_slots: list[Resource] = []
    for s_path in raw_slots:
        clean_slot = str(s_path).strip()
        if not clean_slot:
            continue
        slot_uid = (
            clean_slot if clean_slot.startswith("slot:") else f"slot:{clean_slot}"
        )
        existing_slot = g.get_entity(slot_uid)
        if isinstance(existing_slot, Resource):
            slot_res = existing_slot
        else:
            created_slot = registry.create("DataSlot", uid=slot_uid)
            assert isinstance(created_slot, Resource)
            slot_res = created_slot
        g.link(post_res, "depends_on_module", slot_res)
        data_slots.append(slot_res)

    # Branch 3: Receive sessions
    raw_sessions = raw_post.get("active_session_ids", [])
    if not isinstance(raw_sessions, Sequence) or isinstance(raw_sessions, (str, bytes)):
        raise ProjectionValidationError(
            "EmployeePost 'active_session_ids' must be a list of session IDs."
        )
    active_sessions: list[Process] = []
    for s_id in raw_sessions:
        clean_sess = str(s_id).strip()
        if not clean_sess:
            continue
        sess_uid = (
            clean_sess
            if clean_sess.startswith("session:")
            else f"session:{clean_sess}"
        )
        existing_sess = g.get_entity(sess_uid)
        if isinstance(existing_sess, Process):
            sess_proc = existing_sess
        else:
            created_sess = registry.create(
                "AgentSessionProcess",
                process_uid=sess_uid,
                state="running",
            )
            assert isinstance(created_sess, Process)
            sess_proc = created_sess
        g.link(emp_role, "initiates", sess_proc)
        active_sessions.append(sess_proc)

    # Branch 5 (more): Governed by / invokes ScheduleRuleSpec
    raw_schedules = raw_post.get("schedule_ids", [])
    if not isinstance(raw_schedules, Sequence) or isinstance(raw_schedules, (str, bytes)):
        raise ProjectionValidationError(
            "EmployeePost 'schedule_ids' must be a list of schedule rule IDs."
        )
    schedules: list[Specification] = []
    for sched_id in raw_schedules:
        clean_sched = str(sched_id).strip()
        if not clean_sched:
            continue
        norm_id = (
            clean_sched
            if ":" in clean_sched
            else f"agent_prompt:{clean_sched}"
        )
        existing_sched = g.get_entity(f"{norm_id}@1.0.0")
        if isinstance(existing_sched, Specification):
            sched_spec = existing_sched
        else:
            created_sched = registry.create("ScheduleRuleSpec", norm_id=norm_id)
            assert isinstance(created_sched, Specification)
            sched_spec = created_sched
        g.link(emp_role, "governed_by", sched_spec)
        schedules.append(sched_spec)

    # Optional anti-rigid (~R) visual avatar configuration on EmployeePostResource
    raw_avatar = raw_post.get("avatar")
    if raw_avatar is not None:
        if not isinstance(raw_avatar, Mapping):
            raise ProjectionValidationError(
                "EmployeePost 'avatar' must be a mapping when provided."
            )
        avatar_kind = str(raw_avatar.get("kind", "default") or "default").strip().lower()
        if avatar_kind not in ("default", "micah", "preset", "upload"):
            raise ProjectionValidationError(
                f"EmployeePost 'avatar.kind' must be one of ('default', 'micah', 'preset', 'upload'), got '{avatar_kind}'."
            )
        raw_bg = raw_avatar.get("bg_color")
        if raw_bg not in (None, ""):
            bg_str = str(raw_bg).strip()
            if (
                len(bg_str) != 7
                or not bg_str.startswith("#")
                or any(ch not in "0123456789abcdefABCDEF" for ch in bg_str[1:])
            ):
                raise ProjectionValidationError(
                    f"EmployeePost 'avatar.bg_color' must be a #RRGGBB hex color, got '{bg_str}'."
                )
        if avatar_kind == "micah":
            seed_str = str(raw_avatar.get("seed", "") or "").strip()
            if not seed_str:
                raise ProjectionValidationError(
                    "EmployeePost 'avatar.seed' must be non-empty when avatar.kind is 'micah'."
                )
        elif avatar_kind == "preset":
            pack_str = str(raw_avatar.get("pack_id", "") or "").strip().lower()
            av_str = str(raw_avatar.get("avatar_id", "") or "").strip().lower()
            if (
                not pack_str
                or not av_str
                or "/" in pack_str
                or "\\" in pack_str
                or ".." in pack_str
                or "/" in av_str
                or "\\" in av_str
                or ".." in av_str
            ):
                raise ProjectionValidationError(
                    "EmployeePost 'avatar.pack_id' and 'avatar.avatar_id' must be safe non-empty identifiers when avatar.kind is 'preset'."
                )
        elif avatar_kind == "upload":
            fname = raw_avatar.get("file_name")
            if (
                not isinstance(fname, str)
                or not fname
                or "/" in fname
                or "\\" in fname
                or ".." in fname
                or "\x00" in fname
                or not fname.lower().endswith((".png", ".jpg", ".webp"))
            ):
                raise ProjectionValidationError(
                    "EmployeePost 'avatar.file_name' must be a safe single raster filename (.png/.jpg/.webp) when avatar.kind is 'upload'."
                )
            mime_val = raw_avatar.get("mime_type")
            if mime_val not in (None, "") and str(mime_val).strip().lower() not in (
                "image/png",
                "image/jpeg",
                "image/webp",
            ):
                raise ProjectionValidationError(
                    f"EmployeePost 'avatar.mime_type' must be PNG/JPEG/WebP, got '{mime_val}'."
                )

    return EmployeePostProjection(
        post=post_res,
        employee_role=emp_role,
        kernel=kernel,
        kernel_mode=kernel_mode,
        role_type=projected_role_type,
        domains=tuple(domains),
        recipes=tuple(recipes),
        data_slots=tuple(data_slots),
        schedules=tuple(schedules),
        active_sessions=tuple(active_sessions),
        graph=g,
        reporting_profile=projected_reporting_profile,
    )


def project_team_pairing_dict(
    raw_team: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> TeamPairingProjection:
    """Project a `frago team` pairing state dictionary into `HumanPrincipal`, `TeamPeerRole`, and `TeamPairingSecurityPolicy`."""
    g = graph if graph is not None else OntologyGraph()
    team_code = str(raw_team.get("team_code", "")).strip()
    member_uuid = str(raw_team.get("member_uuid", "")).strip()
    side = str(raw_team.get("side", "A")).strip()
    if not team_code or not member_uuid or side not in {"A", "B"}:
        raise ProjectionValidationError(
            "Team pairing JSON requires 'team_code', 'member_uuid', and 'side' in {'A', 'B'}."
        )

    principal = registry.create("HumanPrincipal", uid=f"principal:{member_uuid}")
    assert isinstance(principal, Actor)
    peer_role = registry.create(
        "TeamPeerRole",
        bearer_id=principal.ontological_id(),
        context_id=f"team:{team_code}:side_{side}",
    )
    assert isinstance(peer_role, Role)
    policy = registry.create(
        "TeamPairingSecurityPolicy",
        norm_id=f"team_policy:{team_code}",
    )
    assert isinstance(policy, RulePolicy)

    g.link(principal, "plays_role", peer_role)
    g.link(peer_role, "governed_by", policy)
    return TeamPairingProjection(
        principal=principal,
        peer_role=peer_role,
        policy=policy,
        graph=g,
    )


# ============================================================================
# Pillar 5: Unified Five-Pillar Shadow Projector
# ============================================================================


class FivePillarShadowProjector:
    """Zero-intrusion orchestrator that projects raw JSON dictionaries from all 5 pillars into one `OntologyGraph`."""

    def __init__(
        self,
        *,
        registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
        graph: OntologyGraph | None = None,
    ) -> None:
        self._registry = registry
        self._graph = graph if graph is not None else OntologyGraph()
        self._recipe_projections: list[RecipeProjection] = []

    @property
    def graph(self) -> OntologyGraph:
        return self._graph

    def project_session_process(
        self,
        raw_session: Mapping[str, Any],
        *,
        raw_steps: Sequence[Mapping[str, Any]] = (),
        is_worker: bool = False,
        profile_id: str | None = None,
    ) -> SessionRecordProjection:
        return project_session_process_dict(
            raw_session,
            raw_steps=raw_steps,
            is_worker=is_worker,
            profile_id=profile_id,
            registry=self._registry,
            graph=self._graph,
        )

    def project_callback_delivery(
        self, raw_job: Mapping[str, Any]
    ) -> CallbackDeliveryProjection:
        return project_callback_delivery_dict(
            raw_job, registry=self._registry, graph=self._graph
        )

    def project_session(
        self,
        raw_session: Mapping[str, Any],
        *,
        raw_steps: Sequence[Mapping[str, Any]] = (),
        is_worker: bool = False,
        profile_id: str | None = None,
    ) -> SessionRecordProjection:
        return self.project_session_process(
            raw_session,
            raw_steps=raw_steps,
            is_worker=is_worker,
            profile_id=profile_id,
        )

    def project_hook_rules(
        self,
        raw_hook_config: Mapping[str, Any],
        *,
        governed_session_ids: Sequence[str] = (),
    ) -> HookRulesProjection:
        return project_hook_rules_dict(
            raw_hook_config,
            governed_session_ids=governed_session_ids,
            registry=self._registry,
            graph=self._graph,
        )

    def project_desktop_instance(
        self,
        raw_instance: Mapping[str, Any],
    ) -> DesktopInstanceProjection:
        return project_desktop_instance_dict(
            raw_instance,
            registry=self._registry,
            graph=self._graph,
        )

    def project_browser_tab_group(
        self,
        raw_group: Mapping[str, Any],
    ) -> Resource:
        return project_browser_tab_group_dict(
            raw_group,
            registry=self._registry,
            graph=self._graph,
        )

    def project_viewer_surface(
        self,
        raw_view: Mapping[str, Any],
    ) -> Resource:
        return project_viewer_surface_dict(
            raw_view,
            registry=self._registry,
            graph=self._graph,
        )

    def project_def_knowledge(
        self,
        raw_domain: Mapping[str, Any],
    ) -> DefDomainProjection:
        return project_def_knowledge_dict(
            raw_domain,
            registry=self._registry,
            graph=self._graph,
        )

    def project_data_slot(
        self,
        raw_slot: Mapping[str, Any],
    ) -> tuple[Resource, InformationEntity | None]:
        return project_data_slot_dict(
            raw_slot,
            registry=self._registry,
            graph=self._graph,
        )

    def project_run_transaction(
        self,
        raw_run: Mapping[str, Any],
    ) -> Process:
        return project_run_transaction_dict(
            raw_run,
            registry=self._registry,
            graph=self._graph,
        )

    def project_token_usage(
        self,
        raw_usage: Mapping[str, Any],
    ) -> InformationEntity:
        return project_token_usage_dict(
            raw_usage,
            registry=self._registry,
            graph=self._graph,
        )

    def project_todo(
        self,
        raw_todo: Mapping[str, Any],
    ) -> InformationEntity:
        return project_todo_dict(
            raw_todo,
            registry=self._registry,
            graph=self._graph,
        )

    def project_recipe(
        self,
        raw_recipe: Mapping[str, Any],
    ) -> RecipeProjection:
        proj = project_recipe_metadata_dict(
            raw_recipe,
            registry=self._registry,
            graph=self._graph,
        )
        self._recipe_projections.append(proj)
        return proj

    def project_recipe_exposure(
        self,
        raw_exposure: Mapping[str, Any],
    ) -> RulePolicy:
        return project_recipe_exposure_dict(
            raw_exposure,
            registry=self._registry,
            graph=self._graph,
        )

    def project_schedule_rule(
        self,
        raw_schedule: Mapping[str, Any],
    ) -> Specification:
        return project_schedule_rule_dict(
            raw_schedule,
            registry=self._registry,
            graph=self._graph,
        )

    def project_team_pairing(
        self,
        raw_team: Mapping[str, Any],
    ) -> TeamPairingProjection:
        return project_team_pairing_dict(
            raw_team,
            registry=self._registry,
            graph=self._graph,
        )

    def project_employee_post(
        self,
        raw_post: Mapping[str, Any],
    ) -> EmployeePostProjection:
        return project_employee_post_dict(
            raw_post,
            registry=self._registry,
            graph=self._graph,
        )

    def project_agent_kernel(
        self,
        raw_kernel: Mapping[str, Any],
    ) -> AgentKernelProjection:
        return project_agent_kernel_dict(
            raw_kernel,
            registry=self._registry,
            graph=self._graph,
        )

    def project_decision_inbox_item(
        self,
        raw_item: Mapping[str, Any],
    ) -> DecisionInboxProjection:
        return project_decision_inbox_item_dict(
            raw_item,
            registry=self._registry,
            graph=self._graph,
        )

    def project_harness_subscription(
        self,
        raw_sub: Mapping[str, Any],
        *,
        machine_fingerprint: str = "local",
    ) -> HarnessSubscriptionProjection:
        return project_harness_subscription_dict(
            raw_sub,
            machine_fingerprint=machine_fingerprint,
            registry=self._registry,
            graph=self._graph,
        )

    def project_model_ranking_snapshot(
        self,
        raw_snapshot: Mapping[str, Any],
    ) -> ModelRankingSnapshotProjection:
        return project_model_ranking_snapshot_dict(
            raw_snapshot,
            registry=self._registry,
            graph=self._graph,
        )

    def validate_recipe_handshakes(self) -> list[str]:
        return verify_recipe_shares_handshake(self._recipe_projections)


# ============================================================================
# Unified Decision Inbox Projection (DecisionInboxItem / PendingDecisionProcess / DecisionInboxState)
# ============================================================================

DECISION_INBOX_STATES: frozenset[str] = frozenset(
    {"pending", "snoozed", "resolved", "rejected", "expired", "superseded"}
)
DECISION_INBOX_ACTIVE_STATES: frozenset[str] = frozenset({"pending", "snoozed"})
DECISION_INBOX_TERMINAL_STATES: frozenset[str] = frozenset(
    {"resolved", "rejected", "expired", "superseded"}
)
DECISION_INBOX_TRANSITIONS: Mapping[tuple[str, str], str] = {
    ("pending", "snoozed"): "snooze",
    ("snoozed", "pending"): "unsnooze",
    ("pending", "resolved"): "resolve",
    ("snoozed", "resolved"): "resolve",
    ("pending", "rejected"): "reject",
    ("snoozed", "rejected"): "reject",
    ("pending", "expired"): "expire",
    ("snoozed", "expired"): "expire",
    ("pending", "superseded"): "supersede",
    ("snoozed", "superseded"): "supersede",
}


def is_legal_decision_inbox_transition(from_state: str, to_state: str) -> bool:
    """Return True iff `(from_state, to_state)` is a legal edge of `DecisionInboxState`."""
    return (from_state, to_state) in DECISION_INBOX_TRANSITIONS


@dataclass(frozen=True, kw_only=True)
class DecisionInboxProjection:
    """Projected ontological graph entities for a decision inbox proposal."""

    item: Resource
    process: Process
    state: QualityState
    receipt: InformationEntity | None
    graph: OntologyGraph


def project_decision_inbox_item_dict(
    raw_item: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> DecisionInboxProjection:
    """Project a decision inbox proposal dictionary into `DecisionInboxItem`, `PendingDecisionProcess`, and `DecisionInboxState`."""
    g = graph if graph is not None else OntologyGraph()
    proposal_id = str(raw_item.get("proposal_id", "")).strip()
    dedup_key = str(raw_item.get("dedup_key", "")).strip()
    title = str(raw_item.get("title") or raw_item.get("question") or "").strip()
    status = str(raw_item.get("status", "pending")).strip() or "pending"
    if not proposal_id or not dedup_key or not title:
        raise ProjectionValidationError(
            "DecisionInboxItem JSON requires non-empty 'proposal_id', 'dedup_key', and 'title'."
        )
    if status not in DECISION_INBOX_STATES:
        raise ProjectionValidationError(
            f"DecisionInboxState '{status}' is invalid; expected one of {sorted(DECISION_INBOX_STATES)}."
        )

    item = registry.create("DecisionInboxItem", uid=f"decision_item:{proposal_id}")
    assert isinstance(item, Resource)
    proc = registry.create(
        "PendingDecisionProcess",
        process_uid=f"decision_proc:{proposal_id}",
        state=status,
    )
    assert isinstance(proc, Process)
    state_obj = registry.create(
        "DecisionInboxState",
        bearer_id=proc.ontological_id(),
        context_id=proc.ontological_id(),
        value=status,
    )
    assert isinstance(state_obj, QualityState)

    g.link(proc, "mutates", item)
    g.link(proc, "exhibits_state", state_obj)

    receipt: InformationEntity | None = None
    resolution = raw_item.get("resolution")
    if status in {"resolved", "rejected"} and isinstance(resolution, Mapping):
        receipt_id = str(
            resolution.get("receipt_id") or f"decision_receipt:{proposal_id}"
        ).strip()
        receipt_payload = json.dumps(
            {
                "proposal_id": proposal_id,
                "status": status,
                "choice": resolution.get("choice"),
                "note": resolution.get("note"),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        receipt = registry.create(
            "HumanDecisionReceipt",
            artifact_uri=f"answer://{receipt_id}",
            content=receipt_payload,
        )
        assert isinstance(receipt, InformationEntity)
        g.link(proc, "produces", receipt)

    return DecisionInboxProjection(
        item=item,
        process=proc,
        state=state_obj,
        receipt=receipt,
        graph=g,
    )


# ============================================================================
# Harness Subscription & Daily Model Ranking Projections (v1.3.0)
# ============================================================================

HARNESS_SUBSCRIPTION_STATES: frozenset[str] = frozenset(
    {
        "subscribed",
        "unsubscribed",
        "api_key_only",
        "not_installed",
        "probe_timeout",
        "probe_unsupported",
        "probe_error",
    }
)

MODEL_CANDIDATE_HEALTH_STATES: frozenset[str] = frozenset(
    {"verified", "degraded", "unreachable", "estimated"}
)

MODEL_RANKING_PROCESS_STATES: frozenset[str] = frozenset(
    {
        "queued",
        "probing_subscriptions",
        "probing_endpoints",
        "scoring",
        "completed",
        "partial",
        "failed",
    }
)

MODEL_RANKING_TRIGGER_SOURCES: frozenset[str] = frozenset(
    {"schedule", "manual_webui", "manual_cli"}
)


def derive_harness_binding_mode(
    subscription_status: str,
    bound_profile_id: str | None,
) -> str:
    """Orthogonally derive effective auth mode from subscription truth and binding choice.

    Returns one of:
    - ``"profile_api"``: bound to a saved API endpoint profile
    - ``"official_subscription"``: bound to ``"official"`` AND verified ``"subscribed"``
    - ``"official_unverified_or_missing"``: bound to ``"official"`` WITHOUT verified subscription
    """
    norm_sub = str(subscription_status or "").strip().lower()
    norm_prof = str(bound_profile_id or "official").strip() or "official"
    if norm_prof != "official":
        return "profile_api"
    if norm_sub == "subscribed":
        return "official_subscription"
    return "official_unverified_or_missing"


@dataclass(frozen=True, kw_only=True)
class HarnessSubscriptionProjection:
    """Projected ontological graph entities for one harness subscription probe."""

    kernel: Actor
    state: QualityState
    graph: OntologyGraph


def project_harness_subscription_dict(
    raw_sub: Mapping[str, Any],
    *,
    machine_fingerprint: str = "local",
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> HarnessSubscriptionProjection:
    """Project a harness subscription dict into `AgentKernel` (+R) and `HarnessSubscriptionState` (~R)."""
    g = graph if graph is not None else OntologyGraph()
    agent_type = str(raw_sub.get("agent_type", "")).strip().lower()
    if agent_type not in SESSION_VALID_KERNELS:
        raise ProjectionValidationError(
            f"HarnessSubscriptionState requires agent_type in {sorted(SESSION_VALID_KERNELS)}, got '{agent_type}'."
        )
    status = str(raw_sub.get("subscription_status", "")).strip().lower()
    if status not in HARNESS_SUBSCRIPTION_STATES:
        raise ProjectionValidationError(
            f"HarnessSubscriptionState '{status}' is invalid; expected one of {sorted(HARNESS_SUBSCRIPTION_STATES)}."
        )
    if agent_type == "coreagent" and status not in {"probe_unsupported", "not_installed"}:
        raise ProjectionValidationError(
            f"coreagent subscription_status MUST be 'probe_unsupported' or 'not_installed', got '{status}'."
        )
    has_sub = raw_sub.get("has_official_subscription")
    if has_sub is not None and bool(has_sub) != (status == "subscribed"):
        raise ProjectionValidationError(
            f"has_official_subscription ({has_sub}) contradicts subscription_status ('{status}')."
        )

    kernel = registry.create("AgentKernel", uid=f"kernel:{agent_type}")
    assert isinstance(kernel, Actor)
    state_obj = registry.create(
        "HarnessSubscriptionState",
        bearer_id=kernel.ontological_id(),
        context_id=f"machine:{machine_fingerprint}:subscription_state",
        value=status,
    )
    assert isinstance(state_obj, QualityState)
    g.link(kernel, "exhibits_state", state_obj)
    return HarnessSubscriptionProjection(kernel=kernel, state=state_obj, graph=g)


@dataclass(frozen=True, kw_only=True)
class ModelRankingSnapshotProjection:
    """Projected ontological graph entities for a daily `ModelRankingSnapshot`."""

    process: Process
    snapshot: InformationEntity
    evaluations: tuple[QualityState, ...]
    graph: OntologyGraph


def project_model_ranking_snapshot_dict(
    raw_snapshot: Mapping[str, Any],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> ModelRankingSnapshotProjection:
    """Project a `latest.json` model ranking snapshot into `ModelRankingRefreshProcess`,
    `ModelRankingSnapshot` (+R), and per-candidate `ModelCandidateEvaluation` (~R).
    """
    g = graph if graph is not None else OntologyGraph()
    snapshot_date = str(raw_snapshot.get("snapshot_date", "")).strip()
    if not snapshot_date:
        raise ProjectionValidationError(
            "ModelRankingSnapshot requires a non-empty 'snapshot_date'."
        )
    proc_status = str(raw_snapshot.get("status", "completed")).strip().lower() or "completed"
    if proc_status not in MODEL_RANKING_PROCESS_STATES:
        raise ProjectionValidationError(
            f"ModelRankingRefreshProcess status '{proc_status}' invalid; expected one of {sorted(MODEL_RANKING_PROCESS_STATES)}."
        )
    run_id = str(raw_snapshot.get("run_id") or f"rank_{snapshot_date}").strip()

    proc = registry.create(
        "ModelRankingRefreshProcess",
        process_uid=f"model_ranking_proc:{run_id}",
        state=proc_status,
    )
    assert isinstance(proc, Process)

    # Canonical content representation (must already be secret-free)
    canonical_payload = json.dumps(
        {
            "snapshot_date": snapshot_date,
            "generated_at": raw_snapshot.get("generated_at"),
            "items_count": len(raw_snapshot.get("items") or []),
            "unavailable_count": len(raw_snapshot.get("unavailable_items") or []),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    snapshot = registry.create(
        "ModelRankingSnapshot",
        artifact_uri=f"model-ranking://{snapshot_date}/{run_id}",
        content=canonical_payload,
    )
    assert isinstance(snapshot, InformationEntity)
    g.link(proc, "produces", snapshot)

    # Project harness subscriptions if embedded
    sub_status_by_kernel: dict[str, str] = {}
    raw_subs = raw_snapshot.get("harness_subscriptions")
    if isinstance(raw_subs, Mapping):
        for k, v in raw_subs.items():
            if isinstance(v, Mapping):
                sub_entry = dict(v)
                sub_entry.setdefault("agent_type", k)
                proj_sub = project_harness_subscription_dict(
                    sub_entry, registry=registry, graph=g
                )
                sub_status_by_kernel[str(k).strip().lower()] = str(proj_sub.state.value)
    elif isinstance(raw_subs, Sequence):
        for v in raw_subs:
            if isinstance(v, Mapping):
                proj_sub = project_harness_subscription_dict(v, registry=registry, graph=g)
                at = str(v.get("agent_type", "")).strip().lower()
                sub_status_by_kernel[at] = str(proj_sub.state.value)

    evaluations: list[QualityState] = []
    for item in raw_snapshot.get("items") or ():
        if not isinstance(item, Mapping):
            continue
        source_kind = str(item.get("source_kind", "")).strip()
        model_id = str(item.get("model_id", "")).strip()
        health = str(item.get("health_status", "verified")).strip().lower()
        if health not in MODEL_CANDIDATE_HEALTH_STATES:
            raise ProjectionValidationError(
                f"ModelCandidateEvaluation health_status '{health}' invalid for '{model_id}'."
            )
        if source_kind == "official_subscription":
            primary_harness = str(item.get("primary_harness", "")).strip().lower()
            if (
                sub_status_by_kernel
                and primary_harness in sub_status_by_kernel
                and sub_status_by_kernel[primary_harness] != "subscribed"
            ):
                raise ProjectionValidationError(
                    f"Non-subscribed official harness '{primary_harness}' MUST NEVER appear in active items[]."
                )
            bearer = registry.create("AgentKernel", uid=f"kernel:{primary_harness or 'unknown'}")
        else:
            profile_id = str(item.get("profile_id") or "unknown").strip()
            bearer = registry.create("ApiProfile", uid=f"profile:{profile_id}")

        ev = registry.create(
            "ModelCandidateEvaluation",
            bearer_id=bearer.ontological_id(),
            context_id=f"ranking:{snapshot_date}:{source_kind}:{model_id}",
            value=health,
        )
        assert isinstance(ev, QualityState)
        g.link(bearer, "exhibits_state", ev)
        evaluations.append(ev)

    return ModelRankingSnapshotProjection(
        process=proc,
        snapshot=snapshot,
        evaluations=tuple(evaluations),
        graph=g,
    )


# ============================================================================
# Harness Quota Status, Runtime Quota Signal & Model Routing Mode (v1.3.1 ~R)
# ============================================================================

HARNESS_QUOTA_STATES: tuple[str, ...] = (
    "abundant",
    "tight",
    "exhausted",
    "unsubscribed",
)

RUNTIME_QUOTA_SIGNAL_KINDS: tuple[str, ...] = (
    "rate_limited",
    "quota_exhausted",
)

MODEL_ROUTING_MODES: tuple[str, ...] = (
    "subscription_first",
    "hybrid_overflow",
    "api_fallback",
)

ROUTING_REASON_CODES: tuple[str, ...] = (
    "routing.subscriptionAbundant",
    "routing.primaryQuotaTight",
    "routing.primaryQuotaExhausted",
    "routing.runtimeCooldownActive",
    "routing.noActiveSubscription",
    "routing.allSubscriptionsExhausted",
    "routing.neverProbed",
)

QUOTA_WEEKLY_TIGHT_THRESHOLD_PCT: int = 20
QUOTA_SHORT_WINDOW_TIGHT_THRESHOLD_PCT: int = 15
QUOTA_EXHAUSTED_THRESHOLD_PCT: int = 5


def derive_harness_quota_status(
    *,
    subscription_status: str | None,
    weekly_remaining_pct: int | None = None,
    short_window_remaining_pct: int | None = None,
    active_signals: Sequence[Mapping[str, Any]] = (),
) -> tuple[str, int | None]:
    """Pure Gate 2 projection: derive ``(quota_status, effective_remaining_pct)`` for one harness.

    Merges official dual-window percentages (``min(weekly, short_window)``) with
    active runtime cooldown signals (``rate_limited`` / ``quota_exhausted``).
    Never reads disk or spawns subprocesses.
    """
    sub = str(subscription_status or "").strip().lower()
    if sub != "subscribed":
        return "unsubscribed", None

    pct_values: list[int] = []
    if weekly_remaining_pct is not None:
        pct_values.append(int(weekly_remaining_pct))
    if short_window_remaining_pct is not None:
        pct_values.append(int(short_window_remaining_pct))
    eff_pct: int | None = min(pct_values) if pct_values else None

    has_exhausted_signal = any(
        str(sig.get("kind") or "").strip().lower() == "quota_exhausted"
        for sig in active_signals
        if isinstance(sig, Mapping)
    )
    has_rate_limit_signal = any(
        str(sig.get("kind") or "").strip().lower() == "rate_limited"
        for sig in active_signals
        if isinstance(sig, Mapping)
    )

    if has_exhausted_signal:
        return "exhausted", eff_pct
    if eff_pct is not None and eff_pct <= QUOTA_EXHAUSTED_THRESHOLD_PCT:
        return "exhausted", eff_pct

    if has_rate_limit_signal:
        return "tight", eff_pct
    if short_window_remaining_pct is not None and int(short_window_remaining_pct) < QUOTA_SHORT_WINDOW_TIGHT_THRESHOLD_PCT:
        return "tight", eff_pct
    if eff_pct is not None and eff_pct < QUOTA_WEEKLY_TIGHT_THRESHOLD_PCT:
        return "tight", eff_pct

    return "abundant", eff_pct


def derive_model_routing_mode(
    *,
    main_harness: str,
    harness_quotas: Sequence[Mapping[str, Any]],
    has_snapshot: bool = True,
) -> tuple[str, str, str]:
    """Pure Gate 2 projection: derive ``(routing_mode, routing_reason_code, routing_reason)``.

    Single authoritative decision shared by WebUI routing lamp, WS broadcast,
    CLI (`status`/`recommend`), and Employee runtime context block (Gate 4).
    """
    norm_main = str(main_harness or "").strip().lower()
    by_agent: dict[str, Mapping[str, Any]] = {
        str(q.get("agent_type") or "").strip().lower(): q
        for q in harness_quotas
        if isinstance(q, Mapping) and q.get("agent_type")
    }
    subscribed = [
        q
        for q in harness_quotas
        if isinstance(q, Mapping)
        and str(q.get("subscription_status") or "").strip().lower() == "subscribed"
    ]

    if not has_snapshot and not subscribed:
        return (
            "api_fallback",
            "routing.neverProbed",
            "尚未完成本机订阅与模型效能比探测，当前暂按外部接口兜底；建议刷新快照以启用订阅优先路由。",
        )

    if not subscribed:
        return (
            "api_fallback",
            "routing.noActiveSubscription",
            "本机当前无活跃官方订阅底座，自动采用健康外部 API 接口按效能比路由。",
        )

    main_q = by_agent.get(norm_main)
    main_is_sub = (
        main_q is not None
        and str(main_q.get("subscription_status") or "").strip().lower() == "subscribed"
    )
    abundant_subs = [
        q for q in subscribed if str(q.get("quota_status") or "") == "abundant"
    ]
    tight_subs = [
        q for q in subscribed if str(q.get("quota_status") or "") == "tight"
    ]

    if not abundant_subs and not tight_subs:
        return (
            "api_fallback",
            "routing.allSubscriptionsExhausted",
            "本机全部官方订阅底座均处于配额耗尽或运行期冷却中，当前切至外部健康 API 接口兜底。",
        )

    def _pct_hint(q: Mapping[str, Any]) -> str:
        eff = q.get("effective_remaining_pct")
        return f"（有效余量 {eff}%）" if eff is not None else ""

    if main_is_sub and main_q is not None:
        m_status = str(main_q.get("quota_status") or "abundant")
        m_name = str(main_q.get("display_name") or norm_main)
        m_signals = int(main_q.get("active_signal_count") or 0)
        groups = main_q.get("quota_groups") or []
        any_group_tight = any(
            isinstance(g, Mapping) and str(g.get("quota_status") or "") in ("tight", "exhausted")
            for g in groups
        )
        if m_status == "abundant" and not any_group_tight:
            return (
                "subscription_first",
                "routing.subscriptionAbundant",
                f"默认主底座 {m_name} 订阅余量充裕{_pct_hint(main_q)}，优先使用官方订阅模型。",
            )
        if m_signals > 0 and m_status in ("tight", "exhausted"):
            return (
                "hybrid_overflow",
                "routing.runtimeCooldownActive",
                f"默认主底座 {m_name} 运行期触发限流/配额冷却，当前进入混合分流：珍贵订阅保攻坚与读图，具体纯文本活分流至外部高性价比接口。",
            )
        if m_status == "exhausted":
            return (
                "hybrid_overflow",
                "routing.primaryQuotaExhausted",
                f"默认主底座 {m_name} 订阅周期额度告罄{_pct_hint(main_q)}，当前进入混合分流（优先低成本健康外部接口，必要时跨其他订阅底座）。",
            )
        return (
            "hybrid_overflow",
            "routing.primaryQuotaTight",
            f"默认主底座 {m_name} 订阅余量紧张{_pct_hint(main_q)}，当前进入混合分流：订阅额度优先保攻坚与读图，具体纯文本活分流至外部高性价比接口。",
        )

    # Default main harness is not subscribed, but another active harness has a subscription
    if abundant_subs:
        first_sub = abundant_subs[0]
        s_name = str(first_sub.get("display_name") or first_sub.get("agent_type") or "")
        return (
            "subscription_first",
            "routing.subscriptionAbundant",
            f"本机已订阅底座 {s_name} 余量充裕{_pct_hint(first_sub)}，优先使用官方订阅模型。",
        )

    # Only tight subscriptions remain
    first_tight = tight_subs[0]
    t_name = str(first_tight.get("display_name") or first_tight.get("agent_type") or "")
    t_signals = int(first_tight.get("active_signal_count") or 0)
    if t_signals > 0:
        return (
            "hybrid_overflow",
            "routing.runtimeCooldownActive",
            f"已订阅底座 {t_name} 处于运行期限流冷却中，当前进入混合分流模式。",
        )
    return (
        "hybrid_overflow",
        "routing.primaryQuotaTight",
        f"已订阅底座 {t_name} 余量紧张{_pct_hint(first_tight)}，当前进入混合分流模式。",
    )


def project_quota_signals_dict(
    raw_signals: Sequence[Mapping[str, Any]],
    *,
    registry: DomainClassRegistry = DEFAULT_DOMAIN_REGISTRY,
    graph: OntologyGraph | None = None,
) -> tuple[tuple[QualityState, ...], OntologyGraph]:
    """Project active runtime quota signal dicts into `RuntimeQuotaSignal` (~R) ontology states."""
    g = graph if graph is not None else OntologyGraph()
    states: list[QualityState] = []
    for sig in raw_signals:
        if not isinstance(sig, Mapping):
            continue
        harness = str(sig.get("harness") or "").strip().lower()
        kind = str(sig.get("kind") or "").strip().lower()
        model_group = str(sig.get("model_group") or "default").strip().lower() or "default"
        if harness not in SESSION_VALID_KERNELS:
            raise ProjectionValidationError(
                f"RuntimeQuotaSignal invalid harness '{harness}'."
            )
        if kind not in RUNTIME_QUOTA_SIGNAL_KINDS:
            raise ProjectionValidationError(
                f"RuntimeQuotaSignal invalid kind '{kind}'; expected one of {RUNTIME_QUOTA_SIGNAL_KINDS}."
            )
        kernel = registry.create("AgentKernel", uid=f"kernel:{harness}")
        assert isinstance(kernel, Actor)
        st = registry.create(
            "RuntimeQuotaSignal",
            bearer_id=kernel.ontological_id(),
            context_id=f"quota_signal:{harness}:{model_group}:{kind}",
            value=kind,
        )
        assert isinstance(st, QualityState)
        g.link(kernel, "exhibits_state", st)
        states.append(st)
    return tuple(states), g
