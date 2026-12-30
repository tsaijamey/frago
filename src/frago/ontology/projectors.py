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
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from frago.ontology.contracts import BUILTIN_DEFINED_CLASSES
from frago.ontology.metamodel import (
    Actor,
    Capability,
    Contract,
    Event,
    InformationEntity,
    OntologyError,
    Process,
    QualityState,
    Resource,
    Role,
    RulePolicy,
    Specification,
)
from frago.ontology.registry import DomainClassRegistry, get_default_domain_registry
from frago.ontology.relations import OntologyGraph
from frago.ontology.runtime import (
    EMPLOYEE_KERNEL_MODES,
    EMPLOYEE_ROLE_TYPES,
    FOLLOW_MAIN_SENTINEL,
    KERNEL_MODE_FOLLOW_MAIN,
    KERNEL_MODE_PINNED,
    KERNEL_NO_CONNECTION,
    KERNEL_NOT_INSTALLED,
    KERNEL_STARTUP_POLICY_VERSION,
    KERNEL_STARTUP_PREREQUISITE_KINDS,
    KERNEL_STARTUP_READINESS_STATES,
    KERNEL_STARTUP_REMEDIATION_TIERS,
    KERNEL_UNKNOWN,
    ROLE_MAIN,
    ROLE_WORKER,
    SESSION_LAUNCH_FAILURE_CODES,
    SESSION_VALID_DELIVERY_SURFACES,
    SESSION_VALID_KERNELS,
    AgentFivePartDecomposition,
    classify_launch_failure_reason,
    decompose_agent_session,
    is_human_action_startup_failure,
    normalize_kernel_id,
    normalize_reporting_profile,
    normalize_session_lifecycle_state,
    normalize_session_origin,
    render_startup_failure_notice,
)

CAPABILITY_NATIVE: str = "native"
CAPABILITY_ADAPTED: str = "adapted"
CAPABILITY_FALLBACK: str = "fallback"
CAPABILITY_UNSUPPORTED: str = "unsupported"

AGENT_ORTHOGONAL_FACETS: tuple[str, ...] = (
    "identity_probe",
    "lifecycle_action",
    "cold_start_prompt_delivery",
    "transcript_sync",
    "awaiting_input_probe",
    "busy_probe",
    "context_watermark",
    "hook_injection",
    "subscription_probe",
    "startup_readiness",
)

AGENT_CAPABILITY_MATRIX: dict[str, dict[str, str]] = {
    "claude": {
        "identity_probe": CAPABILITY_NATIVE,
        "lifecycle_action": CAPABILITY_NATIVE,
        "cold_start_prompt_delivery": CAPABILITY_NATIVE,
        "transcript_sync": CAPABILITY_NATIVE,
        "awaiting_input_probe": CAPABILITY_ADAPTED,
        "busy_probe": CAPABILITY_NATIVE,
        "context_watermark": CAPABILITY_NATIVE,
        "hook_injection": CAPABILITY_NATIVE,
        "subscription_probe": CAPABILITY_NATIVE,
        "startup_readiness": CAPABILITY_ADAPTED,
    },
    "agy": {
        "identity_probe": CAPABILITY_ADAPTED,
        "lifecycle_action": CAPABILITY_NATIVE,
        "cold_start_prompt_delivery": CAPABILITY_NATIVE,
        "transcript_sync": CAPABILITY_ADAPTED,
        "awaiting_input_probe": CAPABILITY_FALLBACK,
        "busy_probe": CAPABILITY_ADAPTED,
        "context_watermark": CAPABILITY_ADAPTED,
        "hook_injection": CAPABILITY_ADAPTED,
        "subscription_probe": CAPABILITY_NATIVE,
        "startup_readiness": CAPABILITY_ADAPTED,
    },
    "opencode": {
        "identity_probe": CAPABILITY_ADAPTED,
        "lifecycle_action": CAPABILITY_NATIVE,
        "cold_start_prompt_delivery": CAPABILITY_NATIVE,
        "transcript_sync": CAPABILITY_ADAPTED,
        "awaiting_input_probe": CAPABILITY_FALLBACK,
        "busy_probe": CAPABILITY_ADAPTED,
        "context_watermark": CAPABILITY_ADAPTED,
        "hook_injection": CAPABILITY_ADAPTED,
        "subscription_probe": CAPABILITY_ADAPTED,
        "startup_readiness": CAPABILITY_ADAPTED,
    },
    "codex": {
        "identity_probe": CAPABILITY_ADAPTED,
        "lifecycle_action": CAPABILITY_NATIVE,
        "cold_start_prompt_delivery": CAPABILITY_NATIVE,
        "transcript_sync": CAPABILITY_ADAPTED,
        "awaiting_input_probe": CAPABILITY_ADAPTED,
        "busy_probe": CAPABILITY_ADAPTED,
        "context_watermark": CAPABILITY_ADAPTED,
        "hook_injection": CAPABILITY_ADAPTED,
        "subscription_probe": CAPABILITY_ADAPTED,
        "startup_readiness": CAPABILITY_ADAPTED,
    },
    "coreagent": {
        "identity_probe": CAPABILITY_NATIVE,
        "lifecycle_action": CAPABILITY_NATIVE,
        "cold_start_prompt_delivery": CAPABILITY_NATIVE,
        "transcript_sync": CAPABILITY_NATIVE,
        "awaiting_input_probe": CAPABILITY_ADAPTED,
        "busy_probe": CAPABILITY_NATIVE,
        "context_watermark": CAPABILITY_NATIVE,
        "hook_injection": CAPABILITY_NATIVE,
        "subscription_probe": CAPABILITY_UNSUPPORTED,
        "startup_readiness": CAPABILITY_NATIVE,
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
        "cold_start_prompt_delivery_note": "--resume <ID> -- \"<短指令>\" 直传（25s 确认窗 + 目标目录 realpath 信任预写）",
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
        "cold_start_prompt_delivery_note": "--resume <ID> -i \"<短指令>\" 直传（15s 确认窗 + realpath 目录信任预写）",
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
        "cold_start_prompt_delivery_note": "-s -p <session.directory> 直传 + 就绪后四条件唯一单键 Enter 竞态兜底（20s 确认窗）",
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
        "cold_start_prompt_delivery_note": "resume <ID> \"<短指令>\" 直传（10s 暂锁确认窗 + rollout 原目录 realpath 同目录锁定）",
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
        "cold_start_prompt_delivery_note": "流式 JSON 标准输入管道（stream-json），不经终端模拟输入",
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

    if normalized_role == ROLE_WORKER and norm_worker != "follow":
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


# ============================================================================
# Pillar 1: Session Companion (`builtin-rules.json` / `hook-rules.json`)
# ============================================================================


# ============================================================================
# Pillar 2: Hand & Eye (`agent_os` Instance Registry JSON)
# ============================================================================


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
    registry: DomainClassRegistry | None = None,
    graph: OntologyGraph | None = None,
) -> SessionRecordProjection:
    """Project a `MonitoredSession` dict and optional `SessionStep` dicts into an `OntologyGraph`."""
    registry = registry if registry is not None else get_default_domain_registry()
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
    registry: DomainClassRegistry | None = None,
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
CALLBACK_WATCHER_OWNERSHIP_STATES: tuple[str, ...] = (
    "watcher_owned",
    "server_adopted",
    "orphan_reaped",
)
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


# ============================================================================
# DispatchRunProcess (+R) & DispatchRunState (~R) — PM-RELEASE-20261223-DISPATCH-CARD-AND-STATE-1
# ============================================================================

DISPATCH_RUN_STATES: tuple[str, ...] = (
    "queued",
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
        "queued",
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
        if status == "queued":
            return "queued"
        return "stalled" if is_stalled else "running"

    if status == "cancelled":
        return "cancelled"
    if status == "superseded" or superseded_by:
        return "superseded"
    if delivery_state == "delivered" or (status == "completed" and delivery_state != "failed"):
        return "callback_delivered"
    if status == "failed" or delivery_state == "failed" or reaped_at:
        return "failed_no_callback"

    if status == "queued" and not exec_done:
        return "queued"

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
    registry: DomainClassRegistry | None = None,
    graph: OntologyGraph | None = None,
) -> DispatchRunProjection:
    """Project an `AsyncDispatchJob` ledger dict into `DispatchRunProcess` (+R) + `DispatchRunState` (~R).

    Hard security invariant: `env_list` and any credential/environment fields are NEVER read or emitted.
    """
    registry = registry if registry is not None else get_default_domain_registry()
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
    registry: DomainClassRegistry | None = None,
    graph: OntologyGraph | None = None,
) -> RecipeProjection:
    """Project a `RecipeMetadata` dictionary into `RecipeModule`, `RecipeModuleContract`, and capabilities."""
    registry = registry if registry is not None else get_default_domain_registry()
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


# ============================================================================
# Extended Subsystem Projectors (Browser, Viewer, Recall, Exposure, Schedule, Team)
# ============================================================================


def project_recipe_exposure_dict(
    raw_exposure: Mapping[str, Any],
    *,
    registry: DomainClassRegistry | None = None,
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
    registry = registry if registry is not None else get_default_domain_registry()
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
    registry: DomainClassRegistry | None = None,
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
    registry = registry if registry is not None else get_default_domain_registry()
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


# ============================================================================
# Pillar 5: Unified Five-Pillar Shadow Projector
# ============================================================================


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

AUTO_SELECT_COUNTDOWN_STATES: frozenset[str] = frozenset(
    {"none", "armed", "cancelled", "triggered", "superseded"}
)

AUTO_SELECT_COUNTDOWN_TERMINAL_STATES: frozenset[str] = frozenset(
    {"cancelled", "triggered", "superseded"}
)

AUTO_SELECT_COUNTDOWN_TRANSITIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("none", "armed"),
        ("armed", "cancelled"),
        ("armed", "triggered"),
        ("armed", "superseded"),
    }
)


def is_legal_decision_inbox_transition(from_state: str, to_state: str) -> bool:
    """Return True iff `(from_state, to_state)` is a legal edge of `DecisionInboxState`."""
    return (from_state, to_state) in DECISION_INBOX_TRANSITIONS


def is_legal_auto_select_transition(from_state: str, to_state: str) -> bool:
    """Return True iff `(from_state, to_state)` is a legal edge of `AutoSelectCountdownState`."""
    return (from_state, to_state) in AUTO_SELECT_COUNTDOWN_TRANSITIONS


def _is_human_decision_resolution(resolution: Mapping[str, Any]) -> bool:
    """Return True iff resolution represents a human-signed approval/rejection (never system auto-select)."""
    mode = str(resolution.get("mode") or "").strip().lower()
    principal_kind = str(resolution.get("principal_kind") or "").strip().lower()
    actor = str(resolution.get("actor") or "").strip().lower()
    if mode in {
        "auto_select_countdown",
        "ttl_recommended_fallback",
        "ttl_safe_hold",
        "superseded",
    }:
        return False
    return principal_kind != "system_auto_select" and actor != "system_auto_select"


@dataclass(frozen=True, kw_only=True)
class DecisionInboxProjection:
    """Projected ontological graph entities for a decision inbox proposal."""

    item: Resource
    process: Process
    state: QualityState
    receipt: InformationEntity | None
    graph: OntologyGraph
    auto_select_state: QualityState | None = None


def project_decision_inbox_item_dict(
    raw_item: Mapping[str, Any],
    *,
    registry: DomainClassRegistry | None = None,
    graph: OntologyGraph | None = None,
) -> DecisionInboxProjection:
    """Project a decision inbox proposal dictionary into `DecisionInboxItem`, `PendingDecisionProcess`, `DecisionInboxState`, and optional `AutoSelectCountdownState`."""
    registry = registry if registry is not None else get_default_domain_registry()
    g = graph if graph is not None else OntologyGraph()
    proposal_id = str(raw_item.get("proposal_id", "")).strip()
    dedup_key = str(raw_item.get("dedup_key", "")).strip()
    title = str(raw_item.get("title") or raw_item.get("question") or "").strip()
    status = str(raw_item.get("status", "pending")).strip() or "pending"
    auto_state_val = str(raw_item.get("auto_select_state") or "none").strip() or "none"
    if not proposal_id or not dedup_key or not title:
        raise ProjectionValidationError(
            "DecisionInboxItem JSON requires non-empty 'proposal_id', 'dedup_key', and 'title'."
        )
    if status not in DECISION_INBOX_STATES:
        raise ProjectionValidationError(
            f"DecisionInboxState '{status}' is invalid; expected one of {sorted(DECISION_INBOX_STATES)}."
        )
    if auto_state_val not in AUTO_SELECT_COUNTDOWN_STATES:
        raise ProjectionValidationError(
            f"AutoSelectCountdownState '{auto_state_val}' is invalid; expected one of {sorted(AUTO_SELECT_COUNTDOWN_STATES)}."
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

    auto_state_obj: QualityState | None = None
    if auto_state_val != "none":
        auto_state_obj = registry.create(
            "AutoSelectCountdownState",
            bearer_id=proc.ontological_id(),
            context_id=f"{proc.ontological_id()}:auto_select",
            value=auto_state_val,
        )
        assert isinstance(auto_state_obj, QualityState)
        g.link(proc, "exhibits_state", auto_state_obj)

    receipt: InformationEntity | None = None
    resolution = raw_item.get("resolution")
    if (
        status in {"resolved", "rejected"}
        and isinstance(resolution, Mapping)
        and _is_human_decision_resolution(resolution)
    ):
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
        auto_select_state=auto_state_obj,
    )


DECISION_QUEUE_ALLOWED_SCOPES: frozenset[str] = frozenset({"all", "navigable_sessions"})
DECISION_QUEUE_ALLOWED_SORT_MODES: frozenset[str] = frozenset({"updated_desc", "oldest_first"})


def _decision_oldest_sort_key(item: Mapping[str, Any]) -> tuple[float, str]:
    raw_ts = item.get("card_created_at")
    if raw_ts is None:
        raw_ts = item.get("created_at")
    try:
        ts_val = float(raw_ts) if raw_ts is not None else 0.0
    except (TypeError, ValueError):
        ts_val = 0.0
    return (ts_val, str(item.get("proposal_id") or ""))


def _decision_updated_desc_sort_key(item: Mapping[str, Any]) -> tuple[float, str]:
    raw_ts = item.get("updated_at")
    if raw_ts is None:
        raw_ts = item.get("created_at")
    try:
        ts_val = float(raw_ts) if raw_ts is not None else 0.0
    except (TypeError, ValueError):
        ts_val = 0.0
    return (ts_val, str(item.get("proposal_id") or ""))


def project_decision_inbox_queue(
    items: Sequence[Mapping[str, Any]],
    *,
    scope: str = "all",
    status: str | None = None,
    source: str | None = None,
    sort: str = "updated_desc",
    exclude_session_id: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """依据 `DecisionInboxItem` 唯一真源契约对全站决策收件箱条目执行过滤、排除当前会话、排序与截断。

    不变量：
    - `scope="navigable_sessions"` 仅收录 `status == "pending"` 且可点击进入对话会话的交互卡
      （自动排除 `snoozed`、终态与无对话会话可进的 `schedule` 定时异步提案）；
    - `exclude_session_id` 先于 `limit` 生效，确保「总 3 含 current → 余 2」「总 5 含 current → 排后取最老前 3 且 total=4」；
    - `sort="oldest_first"` 严格按卡片自身真实发起时间 `card_created_at` 升序（同秒按 `proposal_id` 稳定排布）。
    """
    clean_scope = str(scope or "all").strip().lower() or "all"
    if clean_scope not in DECISION_QUEUE_ALLOWED_SCOPES:
        raise ProjectionValidationError(
            f"DecisionInboxItem scope '{clean_scope}' is invalid; expected one of {sorted(DECISION_QUEUE_ALLOWED_SCOPES)}."
        )
    clean_sort = str(sort or "updated_desc").strip().lower() or "updated_desc"
    if clean_sort not in DECISION_QUEUE_ALLOWED_SORT_MODES:
        raise ProjectionValidationError(
            f"DecisionInboxItem sort '{clean_sort}' is invalid; expected one of {sorted(DECISION_QUEUE_ALLOWED_SORT_MODES)}."
        )

    filtered: list[dict[str, Any]] = [dict(i) for i in items]
    if clean_scope == "navigable_sessions":
        filtered = [
            i
            for i in filtered
            if i.get("status") == "pending"
            and bool(i.get("is_navigable_session"))
            and bool(str(i.get("session_id") or "").strip())
            and str(i.get("source") or "") != "schedule"
        ]
    else:
        if status and status != "all":
            filtered = [i for i in filtered if i.get("status") == status]
        else:
            filtered = [i for i in filtered if i.get("status") in {"pending", "snoozed"}]

    if source and source != "all":
        filtered = [i for i in filtered if i.get("source") == source]

    clean_exclude = str(exclude_session_id or "").strip()
    if clean_exclude:
        filtered = [
            i
            for i in filtered
            if str(i.get("session_id") or "").strip() != clean_exclude
        ]

    if clean_sort == "oldest_first":
        filtered.sort(key=_decision_oldest_sort_key)
    else:
        filtered.sort(key=_decision_updated_desc_sort_key, reverse=True)

    total_matching = len(filtered)
    out_items = filtered[:limit] if limit is not None and limit >= 0 else filtered

    return {
        "items": out_items,
        "total": total_matching,
        "scope": clean_scope,
        "sort": clean_sort,
    }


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


def is_agy_gemini_quota_group(group_name: str | None) -> bool:
    """Return True iff ``group_name`` identifies Antigravity's authoritative ``Gemini Models`` bucket."""
    return "gemini" in str(group_name or "").strip().lower()


def select_agy_authoritative_quota_group(
    quota_groups: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Select the authoritative ``Gemini Models`` quota group for ``agy``.

    Hard rule: ``agy`` quota MUST come strictly from ``Gemini Models`` weekly remaining pct,
    NEVER from ``Claude and GPT models`` and NEVER by taking ``min(...)`` across groups/windows.
    """
    for grp in quota_groups:
        if isinstance(grp, Mapping) and is_agy_gemini_quota_group(grp.get("group_name")):
            return grp
    return None


def derive_harness_quota_status(
    *,
    subscription_status: str | None,
    weekly_remaining_pct: int | None = None,
    short_window_remaining_pct: int | None = None,
    active_signals: Sequence[Mapping[str, Any]] = (),
    agent_type: str | None = None,
) -> tuple[str, int | None]:
    """Pure Gate 2 projection: derive ``(quota_status, effective_remaining_pct)`` for one harness.

    For ``agent_type == "agy"``, strictly uses ``weekly_remaining_pct`` (from ``Gemini Models``)
    and active runtime cooldown signals; ``short_window_remaining_pct`` NEVER participates in
    ``min(...)`` or triggers ``tight`` / ``exhausted``.
    For other harnesses, merges official dual-window percentages (``min(weekly, short_window)``)
    with active runtime cooldown signals (``rate_limited`` / ``quota_exhausted``).
    Never reads disk or spawns subprocesses.
    """
    sub = str(subscription_status or "").strip().lower()
    if sub != "subscribed":
        return "unsubscribed", None

    is_agy = str(agent_type or "").strip().lower() == "agy"
    if is_agy:
        eff_pct: int | None = int(weekly_remaining_pct) if weekly_remaining_pct is not None else None
    else:
        pct_values: list[int] = []
        if weekly_remaining_pct is not None:
            pct_values.append(int(weekly_remaining_pct))
        if short_window_remaining_pct is not None:
            pct_values.append(int(short_window_remaining_pct))
        eff_pct = min(pct_values) if pct_values else None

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
    if (
        not is_agy
        and short_window_remaining_pct is not None
        and int(short_window_remaining_pct) < QUOTA_SHORT_WINDOW_TIGHT_THRESHOLD_PCT
    ):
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
        if eff is None:
            return ""
        if str(q.get("agent_type") or "").strip().lower() == "agy":
            return f"（Gemini 周余量 {eff}%）"
        return f"（有效余量 {eff}%）"

    if main_is_sub and main_q is not None:
        m_status = str(main_q.get("quota_status") or "abundant")
        m_name = str(main_q.get("display_name") or norm_main)
        m_signals = int(main_q.get("active_signal_count") or 0)
        groups = main_q.get("quota_groups") or []
        if norm_main == "agy":
            # agy 唯一权威额度口径 = Gemini Models 周余量；
            # 严禁让 Claude and GPT models 分组或 5h 短窗把 agy 底座拖入 hybrid_overflow / exhausted。
            gemini_grp = select_agy_authoritative_quota_group(groups)
            gemini_weekly = (
                gemini_grp.get("weekly_remaining_pct")
                if isinstance(gemini_grp, Mapping)
                else None
            )
            any_group_tight = (
                gemini_weekly is not None
                and int(gemini_weekly) < QUOTA_WEEKLY_TIGHT_THRESHOLD_PCT
            )
        else:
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


# ============================================================================
# Channel Conversation Unit & Binding State Projection (v1.5.0)
# ============================================================================

CHANNEL_CONVERSATION_STATES: tuple[str, ...] = (
    "unbound",
    "active",
    "rollover_pending",
    "rolling_over",
    "suspended",
)

CHANNEL_CONVERSATION_PUBLIC_FIELDS: tuple[str, ...] = (
    "conv_key",
    "channel_id",
    "chat_id",
    "chat_type",
    "thread_id",
    "state",
    "active_session_id",
    "active_generation",
    "slot_key",
    "rollover_reason",
    "binding_fingerprint",
    "last_delivered_session_id",
    "last_delivered_turn_marker",
    "last_user_activity_at",
    "inflight_progress_msg_id",
    "inflight_progress_turn_marker",
    "inflight_progress_updated_at",
    "created_at",
    "updated_at",
)

CHANNEL_ROLLOVER_KINDS: tuple[str, ...] = (
    "auto",
    "manual_handoff",
    "manual_new",
)

CHANNEL_SESSION_WORKBENCH_PROJECTION_FIELDS: tuple[str, ...] = (
    "channel_conv_key",
    "channel_generation",
    "channel_rollover_kind",
    "channel_rollover_reason",
)

_CHANNEL_GEN_SUFFIX_RE = re.compile(r"#g(\d+)$")
_CHANNEL_REASON_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]*$")
_CHANNEL_REASON_PREFIXES: frozenset[str] = frozenset(
    {"auto_rollover", "auto", "soft", "hard", "manual"}
)


def _opt_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int | float):
        return int(val)
    text = str(val).strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def _opt_pos_int(val: Any) -> int | None:
    num = _opt_int(val)
    return num if (num is not None and num >= 1) else None


def _strip_channel_gen_suffix(raw: Any) -> str | None:
    text = _opt_clean_str(raw)
    if not text or text == "__fallback__":
        return None
    base = _CHANNEL_GEN_SUFFIX_RE.sub("", text).strip()
    if not base or base == "__fallback__":
        return None
    return base


def _extract_gen_from_slot_key(slot_key: Any, *, conv_key: str | None) -> int | None:
    text = _opt_clean_str(slot_key)
    if not text or text == "__fallback__":
        return None
    m = _CHANNEL_GEN_SUFFIX_RE.search(text)
    if m is not None:
        return _opt_pos_int(m.group(1))
    if conv_key and text == conv_key:
        return 1
    return None


def _opt_carry_context_flag(gen_row: Mapping[str, Any] | None) -> bool | None:
    if not isinstance(gen_row, Mapping):
        return None
    raw = gen_row.get("carry_handoff_context")
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    num = _opt_int(raw)
    if num is not None:
        return num != 0
    return None


def _normalize_channel_rollover_reason(raw: Any) -> str | None:
    """Normalize a raw rollover reason into a structured machine-readable enum code (no UI prose)."""
    text = _opt_clean_str(raw)
    if not text:
        return None
    cur = text.lower()
    for _ in range(2):
        if ":" not in cur:
            break
        prefix, rest = cur.split(":", 1)
        if prefix.strip() in _CHANNEL_REASON_PREFIXES:
            cur = rest.strip()
        else:
            break
    if not cur or not _CHANNEL_REASON_CODE_RE.match(cur):
        return None
    return cur


@dataclass(frozen=True, kw_only=True)
class ChannelSessionWorkbenchProjection:
    """Read-only 4-field channel lineage projection for `/api/workbench/sessions` cards.

    Non-channel sessions strictly project all four fields as ``None``.
    """

    channel_conv_key: str | None = None
    channel_generation: int | None = None
    channel_rollover_kind: str | None = None
    channel_rollover_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            field: getattr(self, field)
            for field in CHANNEL_SESSION_WORKBENCH_PROJECTION_FIELDS
        }


def project_channel_session_workbench_fields(
    *,
    is_channel_session: bool,
    gen_row: Mapping[str, Any] | None = None,
    conv_row: Mapping[str, Any] | None = None,
    session_extra: Mapping[str, Any] | None = None,
    relation_kind: str | None = None,
    relation_note: str | None = None,
) -> ChannelSessionWorkbenchProjection:
    """Single authoritative read-only projector for channel conversation grouping & rollover metadata.

    Precedence & invariants:
    1. Non-channel sessions (human / web / terminal / worker / schedule / clone) ALWAYS return all ``None``.
    2. ``channel_conv_key`` prefers ``channel_conversation_generations.conv_key`` ->
       ``channel_conversations.conv_key`` -> ``sessions.extra_json.conv_key`` -> stripped ``slot_key``.
    3. ``channel_generation`` prefers ``channel_conversation_generations.generation`` ->
       ``sessions.extra_json.generation`` -> ``channel_conversations.active_generation`` ->
       ``#g<N>`` suffix parsed from ``slot_key``.
    4. ``channel_rollover_kind`` & ``channel_rollover_reason`` describe **how this generation was entered**
       (never the retirement reason written onto a superseded generation row):
       - Generation 1 (root) ALWAYS projects ``(None, None)``.
       - Primary source is ``session_relations.note`` (``auto_rollover:<reason>`` / ``manual:<reason>``)
         combined with ``channel_conversation_generations.carry_handoff_context`` to cleanly separate
         ``"auto"``, ``"manual_handoff"``, and ``"manual_new"``.
       - Only when ``relation_note`` is absent on G2+ does it fall back to ``gen_row`` (and only reads
         ``gen_row.rollover_reason`` if ``gen_row.superseded_by`` is empty so a retirement reason is
         never misattributed as an entry reason).
    """
    if not is_channel_session:
        return ChannelSessionWorkbenchProjection()

    extra = session_extra if isinstance(session_extra, Mapping) else {}
    gen = gen_row if isinstance(gen_row, Mapping) else None
    conv = conv_row if isinstance(conv_row, Mapping) else None

    conv_key = (
        _strip_channel_gen_suffix(gen.get("conv_key") if gen is not None else None)
        or _strip_channel_gen_suffix(conv.get("conv_key") if conv is not None else None)
        or _strip_channel_gen_suffix(extra.get("conv_key"))
        or _strip_channel_gen_suffix(gen.get("slot_key") if gen is not None else None)
        or _strip_channel_gen_suffix(extra.get("slot_key"))
    )

    generation = (
        _opt_pos_int(gen.get("generation") if gen is not None else None)
        or _opt_pos_int(extra.get("generation"))
        or _opt_pos_int(conv.get("active_generation") if conv is not None else None)
        or _extract_gen_from_slot_key(
            gen.get("slot_key") if gen is not None else None, conv_key=conv_key
        )
        or _extract_gen_from_slot_key(extra.get("slot_key"), conv_key=conv_key)
    )

    clean_rel_kind = str(relation_kind or "").strip().lower() or None
    clean_note = _opt_clean_str(relation_note)
    note_low = clean_note.lower() if clean_note else ""
    carry_context = _opt_carry_context_flag(gen)

    rollover_kind: str | None = None
    rollover_reason: str | None = None

    # Generation 1 is always the original conversation root unless an explicit rollover note says otherwise.
    is_g1_root = generation == 1 and not (
        note_low.startswith("auto_rollover:") or note_low.startswith("manual:")
    )
    if not is_g1_root:
        if note_low.startswith("auto_rollover:") and clean_rel_kind in (None, "handoff"):
            rollover_kind = "auto"
            rollover_reason = _normalize_channel_rollover_reason(
                clean_note.split(":", 1)[1] if clean_note else None
            )
        elif note_low.startswith("manual:") and clean_rel_kind in (None, "handoff"):
            parsed_reason = _normalize_channel_rollover_reason(
                clean_note.split(":", 1)[1] if clean_note else None
            )
            if carry_context is False or parsed_reason in ("manual_new", "new"):
                rollover_kind = "manual_new"
            else:
                rollover_kind = "manual_handoff"
            rollover_reason = parsed_reason or rollover_kind
        elif generation is not None and generation >= 2:
            # Fallback when session_relations.note is absent on a G2+ row.
            is_retired = bool(_opt_clean_str(gen.get("superseded_by")) if gen is not None else None)
            raw_gen_reason = _opt_clean_str(gen.get("rollover_reason")) if gen is not None else None
            if carry_context is False:
                rollover_kind = "manual_new"
                fallback_reason = (
                    _normalize_channel_rollover_reason(raw_gen_reason)
                    if not is_retired
                    else None
                )
                rollover_reason = fallback_reason or "manual_new"
            elif not is_retired and raw_gen_reason:
                norm_reason = _normalize_channel_rollover_reason(raw_gen_reason)
                if raw_gen_reason.lower().startswith("manual") or norm_reason in (
                    "manual_new",
                    "manual_handoff",
                    "new",
                    "handoff",
                ):
                    rollover_kind = (
                        "manual_new"
                        if norm_reason in ("manual_new", "new")
                        else "manual_handoff"
                    )
                    rollover_reason = norm_reason or rollover_kind
                elif norm_reason:
                    rollover_kind = "auto"
                    rollover_reason = norm_reason
            elif clean_rel_kind == "handoff":
                # Retired G2+ row missing relation_note: do not misattribute retirement rollover_reason.
                rollover_kind = "auto"
                rollover_reason = None

    return ChannelSessionWorkbenchProjection(
        channel_conv_key=conv_key,
        channel_generation=generation,
        channel_rollover_kind=rollover_kind,
        channel_rollover_reason=rollover_reason,
    )


@dataclass(frozen=True, kw_only=True)
class ChannelConversationProjection:
    """Whitelisted projection of `ChannelConversationUnit` (+R) + `ChannelConversationBindingState` (~R)."""

    conv_key: str
    channel_id: str
    chat_id: str
    chat_type: str
    thread_id: str | None
    state: str
    active_session_id: str | None
    active_generation: int
    slot_key: str
    rollover_reason: str | None
    binding_fingerprint: str | None
    last_delivered_session_id: str | None
    last_delivered_turn_marker: str | None
    last_user_activity_at: int | None
    inflight_progress_msg_id: str | None
    inflight_progress_turn_marker: str | None
    inflight_progress_updated_at: int | None
    created_at: int | None
    updated_at: int | None
    unit: Resource
    binding_state: QualityState
    policy: RulePolicy | None
    graph: OntologyGraph

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize strictly through `CHANNEL_CONVERSATION_PUBLIC_FIELDS` whitelist."""
        return {field: getattr(self, field) for field in CHANNEL_CONVERSATION_PUBLIC_FIELDS}


def project_channel_conversation_dict(
    raw_conv: Mapping[str, Any],
    *,
    registry: DomainClassRegistry | None = None,
    graph: OntologyGraph | None = None,
) -> ChannelConversationProjection:
    """Project a `channel_conversations` row/dict into `ChannelConversationUnit` (+R) and `ChannelConversationBindingState` (~R)."""
    registry = registry if registry is not None else get_default_domain_registry()
    g = graph if graph is not None else OntologyGraph()

    conv_key = str(raw_conv.get("conv_key") or "").strip()
    channel_id = str(raw_conv.get("channel_id") or "").strip()
    if not conv_key or not channel_id:
        raise ProjectionValidationError(
            "ChannelConversationUnit requires non-empty 'conv_key' and 'channel_id'."
        )

    state = str(raw_conv.get("state") or "active").strip() or "active"
    if state not in CHANNEL_CONVERSATION_STATES:
        raise ProjectionValidationError(
            f"Invalid ChannelConversationBindingState '{state}'; expected one of {list(CHANNEL_CONVERSATION_STATES)}."
        )

    raw_gen = raw_conv.get("active_generation", 1)
    active_generation = _opt_int(raw_gen)
    if active_generation is None or active_generation < 1:
        raise ProjectionValidationError(
            f"ChannelConversationBindingState active_generation must be int >= 1, got {raw_gen!r}."
        )

    slot_key = str(raw_conv.get("slot_key") or conv_key).strip()
    if not slot_key:
        raise ProjectionValidationError(
            "ChannelConversationBindingState requires non-empty 'slot_key'."
        )

    chat_id = str(raw_conv.get("chat_id") or "").strip()
    chat_type = str(raw_conv.get("chat_type") or "").strip()
    thread_id = _opt_clean_str(raw_conv.get("thread_id"))
    active_session_id = _opt_clean_str(raw_conv.get("active_session_id"))
    rollover_reason = _opt_clean_str(raw_conv.get("rollover_reason"))
    binding_fingerprint = _opt_clean_str(raw_conv.get("binding_fingerprint"))
    last_delivered_session_id = _opt_clean_str(raw_conv.get("last_delivered_session_id"))
    last_delivered_turn_marker = _opt_clean_str(raw_conv.get("last_delivered_turn_marker"))
    last_user_activity_at = _opt_int(raw_conv.get("last_user_activity_at"))
    inflight_progress_msg_id = _opt_clean_str(raw_conv.get("inflight_progress_msg_id"))
    inflight_progress_turn_marker = _opt_clean_str(raw_conv.get("inflight_progress_turn_marker"))
    inflight_progress_updated_at = _opt_int(raw_conv.get("inflight_progress_updated_at"))
    created_at = _opt_int(raw_conv.get("created_at"))
    updated_at = _opt_int(raw_conv.get("updated_at"))

    unit = registry.create("ChannelConversationUnit", uid=f"channel_conv:{conv_key}")
    assert isinstance(unit, Resource)
    binding_state = registry.create(
        "ChannelConversationBindingState",
        bearer_id=unit.ontological_id(),
        context_id=slot_key,
        value=state,
    )
    assert isinstance(binding_state, QualityState)
    g.link(unit, "exhibits_state", binding_state)

    policy = registry.create(
        "ChannelSessionRolloverPolicy",
        norm_id=f"channel_rollover_policy:{channel_id}",
    )
    assert isinstance(policy, RulePolicy)
    g.register_entity(policy)

    if active_session_id:
        proc = registry.create(
            "AgentSessionProcess",
            process_uid=f"session:{active_session_id}",
        )
        assert isinstance(proc, Process)
        g.link(proc, "governed_by", policy)

    return ChannelConversationProjection(
        conv_key=conv_key,
        channel_id=channel_id,
        chat_id=chat_id,
        chat_type=chat_type,
        thread_id=thread_id,
        state=state,
        active_session_id=active_session_id,
        active_generation=active_generation,
        slot_key=slot_key,
        rollover_reason=rollover_reason,
        binding_fingerprint=binding_fingerprint,
        last_delivered_session_id=last_delivered_session_id,
        last_delivered_turn_marker=last_delivered_turn_marker,
        last_user_activity_at=last_user_activity_at,
        inflight_progress_msg_id=inflight_progress_msg_id,
        inflight_progress_turn_marker=inflight_progress_turn_marker,
        inflight_progress_updated_at=inflight_progress_updated_at,
        created_at=created_at,
        updated_at=updated_at,
        unit=unit,
        binding_state=binding_state,
        policy=policy,
        graph=g,
    )


# ============================================================================
# Serverless Gist Chat (`frago whisper`) Shadow Projection (v1.6.0)
# ============================================================================

SERVERLESS_CHANNEL_STATES: tuple[str, ...] = (
    "awaiting_handshake",
    "awaiting_confirmation",
    "active",
    "closed",
    "revoked",
    "expired",
)

SERVERLESS_CHANNEL_STATE_ALIASES: Mapping[str, str] = {
    "pending_activation": "awaiting_confirmation",
}

SERVERLESS_CHANNEL_PUBLIC_FIELDS: tuple[str, ...] = (
    "channel_id",
    "role",
    "state",
    "local_state",
    "own_login",
    "peer_login",
    "expected_peer",
    "own_gist_id",
    "peer_gist_id",
    "session_id",
    "sas_code",
    "expires_at",
    "last_own_seq",
    "last_peer_seq",
    "created_at",
    "updated_at",
    "friend_alias",
    "friend_tags",
    "friend_note",
    "peer_profile",
)

REMOTE_ASSIST_ROLES: tuple[str, ...] = ("requester", "helper")
RELAY_LINK_HEALTH_STATES: tuple[str, ...] = (
    "connected",
    "transient_retrying",
    "expired_or_invalid",
    "disconnected",
)

SERVERLESS_CHANNEL_FORBIDDEN_FIELDS: frozenset[str] = frozenset(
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
        "invite_token",
        "secret",
        "private_key",
    }
)


@dataclass(frozen=True, kw_only=True)
class ServerlessGistChannelProjection:
    """Strictly whitelisted shadow projection of `ServerlessGistChannel` (+R) & `ServerlessChannelState` (~R)."""

    channel_id: str
    role: str
    state: str
    local_state: str
    own_login: str | None
    peer_login: str | None
    expected_peer: str | None
    own_gist_id: str | None
    peer_gist_id: str | None
    session_id: str | None
    sas_code: str | None
    expires_at: int | None
    last_own_seq: int
    last_peer_seq: int
    created_at: int | None
    updated_at: int | None
    friend_alias: str | None
    friend_tags: list[str]
    friend_note: str | None
    peer_profile: dict[str, Any] | None
    channel: Resource
    state_node: QualityState
    peer_role: Role | None
    policy: RulePolicy | None
    graph: OntologyGraph

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize strictly through `SERVERLESS_CHANNEL_PUBLIC_FIELDS` whitelist (zero key leakage)."""
        return {
            field: getattr(self, field)
            for field in SERVERLESS_CHANNEL_PUBLIC_FIELDS
            if field not in SERVERLESS_CHANNEL_FORBIDDEN_FIELDS
        }


def project_serverless_channel(
    raw_channel: Mapping[str, Any],
    *,
    registry: DomainClassRegistry | None = None,
    graph: OntologyGraph | None = None,
) -> ServerlessGistChannelProjection:
    """Project a whisper channel dictionary into `ServerlessGistChannel` (+R) and `ServerlessChannelState` (~R).

    Strictly enforces a public field whitelist and NEVER reads, stores, or projects
    `github_token`, `hs_key`, `a_eph_priv`, `k_a2b`, `k_b2a`, or any other secret key fields.
    """
    registry = registry if registry is not None else get_default_domain_registry()
    g = graph if graph is not None else OntologyGraph()

    channel_id = str(raw_channel.get("channel_id") or "").strip()
    if not channel_id:
        raise ProjectionValidationError(
            "ServerlessGistChannel requires non-empty 'channel_id'."
        )

    raw_state = str(raw_channel.get("state") or "awaiting_handshake").strip().lower()
    canonical_state = SERVERLESS_CHANNEL_STATE_ALIASES.get(raw_state, raw_state)
    if canonical_state not in SERVERLESS_CHANNEL_STATES:
        raise ProjectionValidationError(
            f"Invalid ServerlessChannelState '{raw_state}'; expected one of {list(SERVERLESS_CHANNEL_STATES)}."
        )

    raw_role = str(raw_channel.get("role") or "creator").strip().lower()
    if raw_role not in {"creator", "acceptor"}:
        raise ProjectionValidationError(
            f"Invalid ServerlessPeerRole '{raw_role}'; expected 'creator' or 'acceptor'."
        )

    own_login = _opt_clean_str(raw_channel.get("own_login"))
    peer_login = _opt_clean_str(raw_channel.get("peer_login"))
    expected_peer = _opt_clean_str(raw_channel.get("expected_peer"))
    own_gist_id = _opt_clean_str(raw_channel.get("own_gist_id"))
    peer_gist_id = _opt_clean_str(raw_channel.get("peer_gist_id"))
    session_id = _opt_clean_str(raw_channel.get("session_id"))
    sas_code = _opt_clean_str(raw_channel.get("sas_code"))
    expires_at = _opt_int(raw_channel.get("expires_at"))
    last_own_seq = _opt_int(raw_channel.get("last_own_seq"))
    last_peer_seq = _opt_int(raw_channel.get("last_peer_seq"))
    created_at = _opt_int(raw_channel.get("created_at"))
    updated_at = _opt_int(raw_channel.get("updated_at"))
    friend_alias = _opt_clean_str(raw_channel.get("friend_alias"))
    raw_tags = raw_channel.get("friend_tags")
    friend_tags: list[str] = []
    if isinstance(raw_tags, list):
        for item in raw_tags:
            cleaned = str(item or "").strip()
            if cleaned and cleaned not in friend_tags:
                friend_tags.append(cleaned[:32])
            if len(friend_tags) >= 6:
                break
    friend_note = _opt_clean_str(raw_channel.get("friend_note"))
    raw_profile = raw_channel.get("peer_profile")
    peer_profile: dict[str, Any] | None = None
    if isinstance(raw_profile, Mapping):
        p_name = _opt_clean_str(raw_profile.get("display_name")) or ""
        p_bio = _opt_clean_str(raw_profile.get("bio")) or ""
        p_specs: list[str] = []
        raw_specs = raw_profile.get("specialties")
        if isinstance(raw_specs, list):
            for sp in raw_specs:
                sc = str(sp or "").strip()
                if sc and sc not in p_specs:
                    p_specs.append(sc[:32])
                if len(p_specs) >= 6:
                    break
        if p_name or p_bio or p_specs:
            peer_profile = {
                "display_name": p_name,
                "specialties": p_specs,
                "bio": p_bio,
            }

    channel_entity = registry.create("ServerlessGistChannel", uid=f"whisper:{channel_id}")
    assert isinstance(channel_entity, Resource)
    state_node = registry.create(
        "ServerlessChannelState",
        bearer_id=channel_entity.ontological_id(),
        context_id=f"channel:{channel_id}",
        value=canonical_state,
    )
    assert isinstance(state_node, QualityState)
    g.link(channel_entity, "exhibits_state", state_node, replace_functional=True)

    peer_role: Role | None = None
    if own_login:
        principal = registry.create("HumanPrincipal", uid=f"github:{own_login}")
        assert isinstance(principal, Actor)
        peer_role = registry.create(
            "ServerlessPeerRole",
            bearer_id=principal.ontological_id(),
            context_id=channel_entity.ontological_id(),
        )
        assert isinstance(peer_role, Role)
        g.link(principal, "plays_role", peer_role)

    policy = registry.create(
        "ServerlessPeerSecurityPolicy",
        norm_id="policy:serverless-peer-security",
    )
    assert isinstance(policy, RulePolicy)
    g.register_entity(policy)

    return ServerlessGistChannelProjection(
        channel_id=channel_id,
        role=raw_role,
        state=canonical_state,
        local_state=raw_state,
        own_login=own_login,
        peer_login=peer_login,
        expected_peer=expected_peer,
        own_gist_id=own_gist_id,
        peer_gist_id=peer_gist_id,
        session_id=session_id,
        sas_code=sas_code,
        expires_at=expires_at,
        last_own_seq=-1 if last_own_seq is None else last_own_seq,
        last_peer_seq=-1 if last_peer_seq is None else last_peer_seq,
        created_at=created_at,
        updated_at=updated_at,
        friend_alias=friend_alias,
        friend_tags=friend_tags,
        friend_note=friend_note,
        peer_profile=peer_profile,
        channel=channel_entity,
        state_node=state_node,
        peer_role=peer_role,
        policy=policy,
        graph=g,
    )


# ============================================================================
# Host Resource Boundary Policy & Pressure State Shadow Projection (v1.8.0)
# ============================================================================

HOST_RESOURCE_BOUNDARY_PUBLIC_FIELDS: tuple[str, ...] = (
    "machine_id",
    "pressure_state",
    "soft_limit_ratio",
    "self_memory_ratio",
    "self_memory_bytes",
    "total_memory_bytes",
    "l0_concurrency_limit",
    "host_free_ratio",
    "host_swap_used_ratio",
    "host_pressure_warning",
    "host_pressure_critical",
    "queued_dispatch_count",
    "managed_cft_bytes",
)


@dataclass(frozen=True, kw_only=True)
class HostResourceBoundaryProjection:
    """Zero-intrusion shadow projection of `MachineRuntimeConfig` (+R),
    `HostResourcePressureState` (~R), and `HostResourceBoundaryPolicy` (+R).
    """

    machine_id: str
    pressure_state: str
    soft_limit_ratio: float
    self_memory_ratio: float
    self_memory_bytes: int
    total_memory_bytes: int
    l0_concurrency_limit: int
    host_free_ratio: float
    host_swap_used_ratio: float
    host_pressure_warning: bool
    host_pressure_critical: bool
    queued_dispatch_count: int
    managed_cft_bytes: int
    machine: Resource
    pressure_node: QualityState
    policy: RulePolicy
    graph: OntologyGraph

    def to_public_dict(self) -> dict[str, Any]:
        return {field: getattr(self, field) for field in HOST_RESOURCE_BOUNDARY_PUBLIC_FIELDS}


def project_host_resource_boundary(
    raw_snapshot: Mapping[str, Any],
    *,
    queued_job_ids: Sequence[str] = (),
    browser_group_ids: Sequence[str] = (),
    daemon_ids: Sequence[str] = (),
    registry: DomainClassRegistry | None = None,
    graph: OntologyGraph | None = None,
) -> HostResourceBoundaryProjection:
    """Pure shadow projector for host resource boundary policy and pressure state.

    All measurements and active resource IDs are explicitly injected by the caller
    (never reads disk or probes OS directly).
    """
    from frago.ontology.runtime import (
        HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS,
        HOST_RESOURCE_PRESSURE_STATES,
        compute_l0_concurrency_limit,
    )

    registry = registry if registry is not None else get_default_domain_registry()
    g = graph if graph is not None else OntologyGraph()

    machine_id = str(raw_snapshot.get("machine_id") or "local").strip() or "local"
    pressure_state = str(raw_snapshot.get("pressure_state") or "L0_normal").strip()
    if pressure_state not in HOST_RESOURCE_PRESSURE_STATES:
        raise ProjectionValidationError(
            f"Invalid HostResourcePressureState '{pressure_state}'; "
            f"expected one of {list(HOST_RESOURCE_PRESSURE_STATES)}."
        )

    total_bytes = max(0, int(raw_snapshot.get("total_memory_bytes") or 0))
    self_bytes = max(0, int(raw_snapshot.get("self_memory_bytes") or 0))
    soft_limit_ratio = float(
        raw_snapshot.get("soft_limit_ratio")
        or HOST_RESOURCE_BOUNDARY_POLICY_DEFAULTS.get("soft_memory_ratio", 0.60)
    )
    self_ratio = (
        float(raw_snapshot["self_memory_ratio"])
        if raw_snapshot.get("self_memory_ratio") is not None
        else (self_bytes / total_bytes if total_bytes > 0 else 0.0)
    )
    total_gib = total_bytes / (1024**3) if total_bytes > 0 else 0.0
    l0_limit = (
        int(raw_snapshot["l0_concurrency_limit"])
        if raw_snapshot.get("l0_concurrency_limit") is not None
        else compute_l0_concurrency_limit(total_gib)
    )
    host_free_ratio = float(raw_snapshot.get("host_free_ratio") or 1.0)
    host_swap_used_ratio = float(raw_snapshot.get("host_swap_used_ratio") or 0.0)
    host_pressure_warning = bool(raw_snapshot.get("host_pressure_warning", False))
    host_pressure_critical = bool(raw_snapshot.get("host_pressure_critical", False))
    managed_cft_bytes = max(0, int(raw_snapshot.get("managed_cft_bytes") or 0))

    machine = registry.create("MachineRuntimeConfig", uid=f"machine:{machine_id}")
    assert isinstance(machine, Resource)
    pressure_node = registry.create(
        "HostResourcePressureState",
        bearer_id=machine.ontological_id(),
        context_id=f"machine:{machine_id}:host_resource_pressure",
        value=pressure_state,
    )
    assert isinstance(pressure_node, QualityState)
    g.link(machine, "exhibits_state", pressure_node, replace_functional=True)

    policy = registry.create(
        "HostResourceBoundaryPolicy",
        norm_id="policy:host-resource-boundary",
    )
    assert isinstance(policy, RulePolicy)
    g.register_entity(policy)

    clean_queued_ids: list[str] = []
    for raw_jid in queued_job_ids:
        jid = str(raw_jid or "").strip()
        if not jid:
            continue
        clean_queued_ids.append(jid)
        proc = registry.create("DispatchRunProcess", process_uid=f"dispatch:{jid}")
        assert isinstance(proc, Process)
        q_state = registry.create(
            "DispatchRunState",
            bearer_id=proc.ontological_id(),
            context_id=f"dispatch:{jid}:state",
            value="queued",
        )
        assert isinstance(q_state, QualityState)
        g.link(proc, "exhibits_state", q_state, replace_functional=True)
        g.link(proc, "governed_by", policy)

    for raw_gid in browser_group_ids:
        gid = str(raw_gid or "").strip()
        if not gid:
            continue
        grp = registry.create("BrowserTabGroup", uid=f"browser_group:{gid}")
        assert isinstance(grp, Resource)
        g.register_entity(grp)
        bproc = registry.create(
            "SupervisedDaemonProcess",
            process_uid=f"daemon:managed_browser:{gid}",
        )
        assert isinstance(bproc, Process)
        g.link(bproc, "mutates", grp)
        g.link(bproc, "governed_by", policy)

    for raw_did in daemon_ids:
        did = str(raw_did or "").strip()
        if not did:
            continue
        dproc = registry.create("SupervisedDaemonProcess", process_uid=f"daemon:{did}")
        assert isinstance(dproc, Process)
        g.link(dproc, "governed_by", policy)

    return HostResourceBoundaryProjection(
        machine_id=machine_id,
        pressure_state=pressure_state,
        soft_limit_ratio=soft_limit_ratio,
        self_memory_ratio=self_ratio,
        self_memory_bytes=self_bytes,
        total_memory_bytes=total_bytes,
        l0_concurrency_limit=l0_limit,
        host_free_ratio=host_free_ratio,
        host_swap_used_ratio=host_swap_used_ratio,
        host_pressure_warning=host_pressure_warning,
        host_pressure_critical=host_pressure_critical,
        queued_dispatch_count=len(clean_queued_ids),
        managed_cft_bytes=managed_cft_bytes,
        machine=machine,
        pressure_node=pressure_node,
        policy=policy,
        graph=g,
    )


class FivePillarShadowProjector:
    """Thin shadow-projector facade sharing one `DomainClassRegistry` and `OntologyGraph`."""

    def __init__(
        self,
        *,
        registry: DomainClassRegistry | None = None,
        graph: OntologyGraph | None = None,
    ) -> None:
        self._registry = registry if registry is not None else get_default_domain_registry()
        self._graph = graph if graph is not None else OntologyGraph()

    @property
    def graph(self) -> OntologyGraph:
        return self._graph

    def project_serverless_channel(
        self,
        raw_channel: Mapping[str, Any],
    ) -> ServerlessGistChannelProjection:
        """Project a `ServerlessGistChannel` (+R) and `ServerlessChannelState` (~R) onto `self.graph`."""
        return project_serverless_channel(
            raw_channel,
            registry=self._registry,
            graph=self._graph,
        )

    def project_host_resource_boundary(
        self,
        raw_snapshot: Mapping[str, Any],
        *,
        queued_job_ids: Sequence[str] = (),
        browser_group_ids: Sequence[str] = (),
        daemon_ids: Sequence[str] = (),
    ) -> HostResourceBoundaryProjection:
        """Project host resource boundary policy, pressure state, and queued dispatches onto `self.graph`."""
        return project_host_resource_boundary(
            raw_snapshot,
            queued_job_ids=queued_job_ids,
            browser_group_ids=browser_group_ids,
            daemon_ids=daemon_ids,
            registry=self._registry,
            graph=self._graph,
        )

    def project_dispatch_run(
        self,
        raw_job: Mapping[str, Any],
        *,
        employee_title: str | None = None,
        session_jump_ready: bool | None = None,
        is_stalled: bool = False,
        child_awaiting_decision: bool = False,
    ) -> DispatchRunProjection:
        """Project a `DispatchRunProcess` (+R) and `DispatchRunState` (~R, including `queued`) onto `self.graph`."""
        return project_dispatch_run_dict(
            raw_job,
            employee_title=employee_title,
            session_jump_ready=session_jump_ready,
            is_stalled=is_stalled,
            child_awaiting_decision=child_awaiting_decision,
            registry=self._registry,
            graph=self._graph,
        )

    def project_kernel_startup_readiness(
        self,
        raw_readiness: Mapping[str, Any],
    ) -> KernelStartupReadinessProjection:
        """Project a `KernelStartupReadinessState` (~R) onto `self.graph`."""
        return project_kernel_startup_readiness_dict(
            raw_readiness,
            registry=self._registry,
            graph=self._graph,
        )

    def project_startup_diagnosis(
        self,
        raw_diagnosis: Mapping[str, Any],
    ) -> StartupDiagnosisProjection:
        """Project a harness startup diagnosis onto `self.graph`."""
        return project_startup_diagnosis_dict(
            raw_diagnosis,
            registry=self._registry,
            graph=self._graph,
        )


# ---------------------------------------------------------------------------
# Top-1 (PM-RELEASE-20261229-TOP1-INDEX-LIVENESS-1):
# Contract 1 (SessionLivenessProjection) & Contract 2 (SessionIndexHealthProjection)
# ---------------------------------------------------------------------------

SESSION_LIVENESS_TIERS: tuple[str, ...] = (
    "active_running",
    "awaiting_decision",
    "suspect_stalled",
    "terminal",
)
STALLED_REASON_CODES: tuple[str, ...] = (
    "no_live_process",
    "heartbeat_stale",
    "orphan_handle",
    "handle_unclosed",
)
SESSION_INDEX_HEALTH_STATUSES: tuple[str, ...] = (
    "healthy",
    "lagging",
    "stalled",
    "syncing",
)
SESSION_INDEX_HEALTH_REASON_CODES: tuple[str, ...] = (
    "index.healthy",
    "index.lagging",
    "index.syncDisabled",
    "index.pollError",
)
_PLACEHOLDER_PREFIXES: tuple[str, ...] = (
    "webui-",
    "emp-",
    "sched-",
    "handle-",
    "tmp-handle-",
)
_TERMINAL_LIFECYCLE_SET: frozenset[str] = frozenset({"completed", "error", "cancelled"})


def is_placeholder_session_handle(
    session_id: str,
    *,
    extra: Mapping[str, Any] | None = None,
    has_transcript: bool = True,
    step_count: int = 0,
) -> bool:
    """Pure Gate 2 classifier identifying non-canonical placeholder handles."""
    sid = str(session_id or "").strip()
    ex = extra if isinstance(extra, Mapping) else {}
    if ex.get("superseded_by"):
        return True
    if str(ex.get("close_reason") or "").strip() in {
        "superseded_by_canonical",
        "stale_unclaimed_placeholder",
    }:
        return True
    if ex.get("is_placeholder_handle") is True:
        return True
    if sid.startswith(_PLACEHOLDER_PREFIXES) and (not has_transcript or int(step_count or 0) == 0):
        return True
    return False


def project_session_liveness(
    *,
    session_id: str,
    status: str | None = None,
    lifecycle_state: str | None = None,
    is_alive: bool = False,
    need_decision: bool = False,
    has_running_worker: bool = False,
    last_active_ms: int | float | None = None,
    now_ms: int | float | None = None,
    extra: Mapping[str, Any] | None = None,
    step_count: int = 0,
    has_transcript: bool = True,
    stale_threshold_s: int = 3600,
) -> dict[str, Any]:
    """Pure Gate 2 projection for Contract 1 (`SessionLivenessProjection`).

    Single authoritative source of `liveness_tier`, `stalled_reason_code`,
    `stalled_since_ms`, `silent_seconds`, `is_placeholder_handle`, and `can_reconcile_close`.
    """
    norm_status = str(status or "").strip().lower()
    norm_lc = str(lifecycle_state or "").strip().lower()
    ex = extra if isinstance(extra, Mapping) else {}
    is_placeholder = is_placeholder_session_handle(
        session_id,
        extra=ex,
        has_transcript=has_transcript,
        step_count=step_count,
    )

    last_ms_int: int | None = None
    if isinstance(last_active_ms, (int, float)) and not isinstance(last_active_ms, bool) and last_active_ms > 0:
        last_ms_int = int(last_active_ms)
    now_ms_int: int | None = None
    if isinstance(now_ms, (int, float)) and not isinstance(now_ms, bool) and now_ms > 0:
        now_ms_int = int(now_ms)

    silent_seconds: int | None = None
    if last_ms_int is not None and now_ms_int is not None:
        silent_seconds = max(0, int((now_ms_int - last_ms_int) // 1000))

    # Superseded / closed placeholder handles that remain marked active
    is_marked_active = (
        norm_lc in {"running", "queued"}
        or norm_status in {"running", "queued"}
        or bool(has_running_worker)
    )

    if norm_lc in _TERMINAL_LIFECYCLE_SET and not is_alive and not has_running_worker:
        return {
            "liveness_tier": "terminal",
            "stalled_reason_code": None,
            "stalled_since_ms": None,
            "silent_seconds": silent_seconds,
            "is_placeholder_handle": is_placeholder,
            "can_reconcile_close": False,
        }

    if need_decision and not is_placeholder and norm_lc not in _TERMINAL_LIFECYCLE_SET:
        return {
            "liveness_tier": "awaiting_decision",
            "stalled_reason_code": None,
            "stalled_since_ms": None,
            "silent_seconds": silent_seconds,
            "is_placeholder_handle": False,
            "can_reconcile_close": False,
        }

    if is_marked_active:
        if is_placeholder and not is_alive:
            reason = "handle_unclosed" if ex.get("superseded_by") else "orphan_handle"
            return {
                "liveness_tier": "suspect_stalled",
                "stalled_reason_code": reason,
                "stalled_since_ms": last_ms_int,
                "silent_seconds": silent_seconds,
                "is_placeholder_handle": True,
                "can_reconcile_close": True,
            }
        if not is_alive and not has_running_worker:
            reason = (
                "heartbeat_stale"
                if (silent_seconds is not None and silent_seconds >= int(stale_threshold_s))
                else "no_live_process"
            )
            return {
                "liveness_tier": "suspect_stalled",
                "stalled_reason_code": reason,
                "stalled_since_ms": last_ms_int,
                "silent_seconds": silent_seconds,
                "is_placeholder_handle": is_placeholder,
                "can_reconcile_close": True,
            }
        return {
            "liveness_tier": "active_running",
            "stalled_reason_code": None,
            "stalled_since_ms": None,
            "silent_seconds": silent_seconds,
            "is_placeholder_handle": is_placeholder,
            "can_reconcile_close": False,
        }

    if norm_lc == "awaiting_input" and not is_placeholder:
        return {
            "liveness_tier": "awaiting_decision" if need_decision else "terminal",
            "stalled_reason_code": None,
            "stalled_since_ms": None,
            "silent_seconds": silent_seconds,
            "is_placeholder_handle": False,
            "can_reconcile_close": False,
        }

    return {
        "liveness_tier": "terminal",
        "stalled_reason_code": None,
        "stalled_since_ms": None,
        "silent_seconds": silent_seconds,
        "is_placeholder_handle": is_placeholder,
        "can_reconcile_close": False,
    }


def project_session_index_health(
    *,
    server_boot_id: str,
    sync_rev: int,
    last_indexed_at: str | None = None,
    lag_seconds: int | float | None = None,
    missing_session_estimate: int = 0,
    ledger_cursor_lagging: bool = False,
    ledger_unclaimed_ratio_pct: float = 0.0,
    stalled_total_count: int = 0,
    syncing: bool = False,
    sync_disabled: bool = False,
    poll_error: bool = False,
    lag_threshold_s: int = 600,
    stall_threshold_s: int = 3600,
) -> dict[str, Any]:
    """Pure Gate 2 projection for Contract 2 (`SessionIndexHealthProjection`)."""
    lag_int: int | None = None
    if isinstance(lag_seconds, (int, float)) and not isinstance(lag_seconds, bool):
        lag_int = max(0, int(lag_seconds))
    missing_int = max(0, int(missing_session_estimate or 0))
    stalled_int = max(0, int(stalled_total_count or 0))
    unclaimed_pct = round(max(0.0, min(100.0, float(ledger_unclaimed_ratio_pct or 0.0))), 1)

    if syncing:
        status = "syncing"
        reason_code = "index.lagging"
    elif sync_disabled:
        status = "stalled"
        reason_code = "index.syncDisabled"
    elif poll_error:
        status = "stalled"
        reason_code = "index.pollError"
    elif (lag_int is not None and lag_int >= int(stall_threshold_s)) or (
        missing_int >= 50 and lag_int is not None and lag_int >= int(lag_threshold_s)
    ):
        status = "stalled"
        reason_code = "index.lagging"
    elif (
        (lag_int is not None and lag_int >= int(lag_threshold_s))
        or missing_int > 0
        or ledger_cursor_lagging
    ):
        status = "lagging"
        reason_code = "index.lagging"
    else:
        status = "healthy"
        reason_code = "index.healthy"

    return {
        "server_boot_id": str(server_boot_id),
        "sync_rev": int(sync_rev),
        "status": status,
        "reason_code": reason_code,
        "lag_seconds": lag_int,
        "last_indexed_at": last_indexed_at,
        "missing_session_estimate": missing_int,
        "ledger_cursor_lagging": bool(ledger_cursor_lagging),
        "ledger_unclaimed_ratio_pct": unclaimed_pct,
        "stalled_total_count": stalled_int,
        "can_trigger_sync": not syncing,
    }


# ---------------------------------------------------------------------------
# Top-2 (PM-RELEASE-20261229-TOP2-SECURITY-GATE-1):
# Contract 3 (ProxyPathAdvisoryProjection) & Contract 4 (RecordGuardBlockProjection)
# ---------------------------------------------------------------------------

PROXY_PATH_CUTOFF_DATE = "2027-01-05"
PROXY_PATH_URGENT_DAYS = 10
PROXY_ADVISORY_STATUSES: tuple[str, ...] = (
    "ok",
    "expiring_soon",
    "expired",
    "check_degraded",
)
PROXY_ADVISORY_SEVERITIES: tuple[str, ...] = (
    "none",
    "advisory",
    "urgent",
    "expired",
)
PROXY_ADVISORY_REASON_CODES: tuple[str, ...] = (
    "proxy.pathChangeUpcoming",
    "proxy.pathChangeUrgent",
    "proxy.pathChangeOverdue",
    "proxy.probeDegraded",
    "proxy.ok",
)
PROXY_MIGRATION_STEP_CODES: tuple[str, ...] = (
    "verify_guard_active",
    "switch_proxy_path_and_rotate",
    "recheck_probe_clear",
)
PROXY_CHECK_STATUSES: tuple[str, ...] = (
    "legacy_path",
    "migrated_ok",
    "unreachable",
)


def mask_endpoint_host(url: str | None) -> str:
    """Pure sanitizer: extract only ``host[:port]`` from an endpoint URL, stripping creds/paths."""
    if not url or not isinstance(url, str):
        return ""
    raw = url.strip()
    if not raw or raw.startswith(("/", "~", "\\")):
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw if "://" in raw else f"http://{raw}")
    except ValueError:
        return ""
    host = (parsed.hostname or "").strip()
    if not host:
        return ""
    if parsed.port is not None:
        return f"{host}:{parsed.port}"
    return host


def project_proxy_path_advisory(
    *,
    server_boot_id: str,
    advisory_rev: int,
    checked_at: str,
    today: date | None = None,
    cutoff_date: str = PROXY_PATH_CUTOFF_DATE,
    affected_connections: Sequence[Mapping[str, Any]] | None = None,
    probe_degraded: bool = False,
) -> dict[str, Any]:
    """Pure Gate 2 projection for Contract 3 (`ProxyPathAdvisoryProjection`).

    Dynamically computes ``days_remaining`` from ``cutoff_date`` and derives the closed-set
    ``status``, ``severity``, and ``reason_code`` enums with zero hardcoded countdown days.
    """
    ref_day = today if today is not None else date.today()
    target_day = date.fromisoformat(cutoff_date)
    days_remaining = (target_day - ref_day).days

    normalized_conns: list[dict[str, Any]] = []
    has_legacy = False
    has_unreachable = False
    for conn in affected_connections or ():
        if not isinstance(conn, Mapping):
            continue
        check_status = str(conn.get("check_status") or "legacy_path").strip()
        if check_status not in PROXY_CHECK_STATUSES:
            check_status = "legacy_path"
        if check_status == "legacy_path":
            has_legacy = True
        elif check_status == "unreachable":
            has_unreachable = True
        host_masked = mask_endpoint_host(str(conn.get("host_masked") or ""))
        normalized_conns.append(
            {
                "profile_id": str(conn.get("profile_id") or ""),
                "profile_name": str(conn.get("profile_name") or ""),
                "host_masked": host_masked,
                "bound_roles": [
                    str(r) for r in (conn.get("bound_roles") or ()) if isinstance(r, str) and r
                ],
                "check_status": check_status,
            }
        )

    if not normalized_conns and probe_degraded:
        status = "check_degraded"
        severity = "advisory"
        reason_code = "proxy.probeDegraded"
    elif not has_legacy and has_unreachable and probe_degraded:
        status = "check_degraded"
        severity = "advisory"
        reason_code = "proxy.probeDegraded"
    elif not has_legacy and not has_unreachable:
        status = "ok"
        severity = "none"
        reason_code = "proxy.ok"
    elif days_remaining < 0:
        status = "expired"
        severity = "expired"
        reason_code = "proxy.pathChangeOverdue"
    elif days_remaining <= PROXY_PATH_URGENT_DAYS:
        status = "expiring_soon"
        severity = "urgent"
        reason_code = "proxy.pathChangeUrgent"
    else:
        status = "expiring_soon"
        severity = "advisory"
        reason_code = "proxy.pathChangeUpcoming"

    return {
        "server_boot_id": str(server_boot_id),
        "advisory_rev": int(advisory_rev),
        "status": status,
        "severity": severity,
        "reason_code": reason_code,
        "cutoff_date": cutoff_date,
        "days_remaining": days_remaining,
        "checked_at": str(checked_at),
        "affected_connections": normalized_conns,
        "migration_step_codes": list(PROXY_MIGRATION_STEP_CODES),
    }


GUARD_BLOCK_CATEGORIES: tuple[str, ...] = (
    "secret_leak_guard",
    "high_risk_fail_closed",
    "engine_unavailable_fail_closed",
    "policy_deny",
)
GUARD_ACTION_SUMMARY_CODES: tuple[str, ...] = (
    "read_secret_file",
    "print_env_secret",
    "dump_credentials",
    "destructive_shell",
    "external_send",
    "other",
)
GUARD_GUIDANCE_CODES: tuple[str, ...] = (
    "avoid_secret_dump",
    "retry_after_guard_ready",
    "confirm_high_risk_action",
    "use_safe_alternative",
    "none",
)
GUARD_TARGET_KINDS: tuple[str, ...] = (
    "shell",
    "file",
    "network",
    "env",
    "other",
)

_GUARD_RULE_ID_RE = re.compile(r"\b(builtin-[a-z0-9-]+|agy-hook-fail-closed)\b")


def _infer_guard_target_kind(tool_name: str, combined_text: str) -> str:
    low = (tool_name or "").strip().lower()
    if low in ("read", "read_file", "view_file", "multimodal_view_file", "write", "write_file", "edit", "edit_file"):
        return "file"
    if low in ("webfetch", "websearch", "read_url", "search_web"):
        return "network"
    if low in ("bash", "run_command", "shell"):
        if any(k in combined_text for k in ("环境变量", "printenv", "export -p", "env")):
            return "env"
        if any(k in combined_text for k in ("profiles.json", ".ssh/", ".netrc", ".env")):
            return "file"
        return "shell"
    return "other"


def project_record_guard_block(
    *,
    status: str | None = None,
    reason: str | None = None,
    body: str | None = None,
    tool_name: str | None = None,
    denial_kind: str | None = None,
) -> dict[str, Any] | None:
    """Pure Gate 2 projection for Contract 4 (`RecordGuardBlockProjection`).

    Returns None for normal (non-blocked) records. NEVER embeds raw command arguments.
    """
    r_text = str(reason or "")
    b_text = str(body or "")
    combined = f"{r_text}\n{b_text}"
    combined_low = combined.lower()
    t_name = str(tool_name or "")

    is_secret_leak = (
        "防凭据与敏感环境变量倾倒" in combined
        or "builtin-bash-secret-env-dump-deny" in combined_low
        or "secret_leak_guard" in combined_low
    )
    is_engine_unavail = (
        "【安全门暂不可用·已阻断】" in combined
        or "engine_unavailable_fail_closed" in combined_low
    )
    is_high_risk = (
        "【已拦截·丢弃工作区改动】" in combined
        or "rm 已被拦下" in combined
        or "high_risk_fail_closed" in combined_low
    )
    is_policy_deny = bool(denial_kind) or status == "denied" or (
        "tool call denied by pre-tool hook" in combined_low
        or "【已拦截" in combined
    )

    if not (is_secret_leak or is_engine_unavail or is_high_risk or is_policy_deny):
        return None

    target_kind = _infer_guard_target_kind(t_name, combined_low)
    matched_rule = _GUARD_RULE_ID_RE.search(combined)
    rule_code = matched_rule.group(1) if matched_rule else None

    if is_secret_leak:
        if target_kind == "file":
            action_summary = "read_secret_file"
        elif target_kind == "env":
            action_summary = "print_env_secret"
        else:
            action_summary = "dump_credentials"
        return {
            "category": "secret_leak_guard",
            "action_summary_code": action_summary,
            "guidance_code": "avoid_secret_dump",
            "target_kind": target_kind,
            "rule_code": rule_code or "builtin-bash-secret-env-dump-deny",
            "can_expand_raw": False,
            "hide_call_args": True,
        }

    if is_engine_unavail:
        action_summary = "destructive_shell" if target_kind == "shell" else "other"
        return {
            "category": "engine_unavailable_fail_closed",
            "action_summary_code": action_summary,
            "guidance_code": "retry_after_guard_ready",
            "target_kind": target_kind,
            "rule_code": rule_code or "agy-hook-fail-closed",
            "can_expand_raw": False,
            "hide_call_args": True,
        }

    if is_high_risk:
        return {
            "category": "high_risk_fail_closed",
            "action_summary_code": "destructive_shell",
            "guidance_code": "confirm_high_risk_action",
            "target_kind": target_kind,
            "rule_code": rule_code or "builtin-bash-git-discard-worktree-deny",
            "can_expand_raw": True,
            "hide_call_args": False,
        }

    action_summary = (
        "external_send"
        if any(k in combined_low for k in ("open ", "xdg-open", "team send", "assist send"))
        else "other"
    )
    return {
        "category": "policy_deny",
        "action_summary_code": action_summary,
        "guidance_code": "use_safe_alternative",
        "target_kind": target_kind,
        "rule_code": rule_code,
        "can_expand_raw": True,
        "hide_call_args": False,
    }


# ============================================================================
# Kernel Startup Readiness & Diagnosis Shadow Projectors (v1.9.0 Gate 2)
# ============================================================================

KERNEL_STARTUP_READINESS_FORBIDDEN_FIELDS: frozenset[str] = frozenset(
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


@dataclass(frozen=True, kw_only=True)
class KernelStartupReadinessProjection:
    """Shadow projection of `AgentKernel` (+R) exhibiting `KernelStartupReadinessState` (~R)."""

    kernel: str
    display_name: str
    status: str
    capability_level: str
    policy_version: str
    installed: bool
    binary_path: str | None
    cwd_hash: str
    machine_fingerprint: str
    prerequisites: tuple[dict[str, Any], ...]
    blocking_reasons: tuple[str, ...]
    auto_prepare_actions: tuple[str, ...]
    telemetry_enabled: bool
    kernel_entity: Actor
    readiness_state: QualityState
    policy: RulePolicy
    graph: OntologyGraph

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize strictly without secrets or raw credentials for doctor / API diagnostics."""
        return {
            "kernel": self.kernel,
            "display_name": self.display_name,
            "status": self.status,
            "capability_level": self.capability_level,
            "policy_version": self.policy_version,
            "installed": self.installed,
            "binary_path": self.binary_path,
            "cwd_hash": self.cwd_hash,
            "machine_fingerprint": self.machine_fingerprint,
            "prerequisites": [dict(item) for item in self.prerequisites],
            "blocking_reasons": list(self.blocking_reasons),
            "auto_prepare_actions": list(self.auto_prepare_actions),
            "telemetry_enabled": False,
        }


def _assert_no_forbidden_readiness_keys(obj: Any) -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if str(k).strip().lower() in KERNEL_STARTUP_READINESS_FORBIDDEN_FIELDS:
                raise ProjectionValidationError(
                    f"KernelStartupReadinessState forbids projecting secret field '{k}'."
                )
            _assert_no_forbidden_readiness_keys(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _assert_no_forbidden_readiness_keys(item)


def project_kernel_startup_readiness_dict(
    raw_readiness: Mapping[str, Any],
    *,
    registry: DomainClassRegistry | None = None,
    graph: OntologyGraph | None = None,
) -> KernelStartupReadinessProjection:
    """Project a kernel startup readiness snapshot dict into `OntologyGraph` (zero secrets, zero telemetry)."""
    _assert_no_forbidden_readiness_keys(raw_readiness)
    if raw_readiness.get("telemetry_enabled") is True:
        raise ProjectionValidationError(
            "KernelStartupPolicy forbids setting telemetry_enabled=True."
        )

    registry = registry if registry is not None else get_default_domain_registry()
    g = graph if graph is not None else OntologyGraph()

    kernel = normalize_kernel_id(str(raw_readiness.get("kernel") or ""))
    if kernel not in SESSION_VALID_KERNELS:
        raise ProjectionValidationError(
            f"Unknown kernel '{raw_readiness.get('kernel')}' for KernelStartupReadinessState; "
            f"allowed: {list(SESSION_VALID_KERNELS)}."
        )

    status = str(raw_readiness.get("status") or "").strip().lower()
    if status not in KERNEL_STARTUP_READINESS_STATES:
        raise ProjectionValidationError(
            f"Invalid KernelStartupReadinessState status '{status}'; "
            f"allowed: {list(KERNEL_STARTUP_READINESS_STATES)}."
        )

    raw_prereqs = raw_readiness.get("prerequisites") or ()
    if not isinstance(raw_prereqs, Sequence) or isinstance(raw_prereqs, (str, bytes)):
        raise ProjectionValidationError(
            "KernelStartupReadinessState 'prerequisites' must be a sequence of mappings."
        )
    normalized_prereqs: list[dict[str, Any]] = []
    for item in raw_prereqs:
        if not isinstance(item, Mapping):
            raise ProjectionValidationError(
                "Each prerequisite entry in KernelStartupReadinessState must be a mapping."
            )
        kind = str(item.get("kind") or "").strip()
        if kind not in KERNEL_STARTUP_PREREQUISITE_KINDS:
            raise ProjectionValidationError(
                f"Invalid prerequisite kind '{kind}'; allowed: {list(KERNEL_STARTUP_PREREQUISITE_KINDS)}."
            )
        tier = str(item.get("tier") or "source_env_or_flag").strip()
        if tier not in KERNEL_STARTUP_REMEDIATION_TIERS:
            raise ProjectionValidationError(
                f"Invalid remediation tier '{tier}'; allowed: {list(KERNEL_STARTUP_REMEDIATION_TIERS)}."
            )
        entry: dict[str, Any] = {
            "kind": kind,
            "satisfied": bool(item.get("satisfied", False)),
            "tier": tier,
            "detail": str(item.get("detail") or "").strip(),
        }
        if item.get("reason_code"):
            rc = str(item["reason_code"]).strip()
            if rc not in SESSION_LAUNCH_FAILURE_CODES:
                raise ProjectionValidationError(
                    f"Invalid prerequisite reason_code '{rc}'; allowed: {list(SESSION_LAUNCH_FAILURE_CODES)}."
                )
            entry["reason_code"] = rc
        normalized_prereqs.append(entry)

    blocking_reasons = tuple(
        str(x).strip()
        for x in (raw_readiness.get("blocking_reasons") or ())
        if str(x).strip()
    )
    for br in blocking_reasons:
        if br not in SESSION_LAUNCH_FAILURE_CODES:
            raise ProjectionValidationError(
                f"Invalid blocking_reason '{br}'; allowed: {list(SESSION_LAUNCH_FAILURE_CODES)}."
            )

    auto_prepare_actions = tuple(
        str(x).strip()
        for x in (raw_readiness.get("auto_prepare_actions") or ())
        if str(x).strip()
    )

    meta = get_agent_kernel_metadata(kernel)
    display_name = str(raw_readiness.get("display_name") or meta.get("display_name") or kernel).strip()
    capability_level = get_agent_capability_level(kernel, "startup_readiness")
    policy_version = str(raw_readiness.get("policy_version") or KERNEL_STARTUP_POLICY_VERSION).strip()
    machine_fp = str(raw_readiness.get("machine_fingerprint") or "local").strip() or "local"
    cwd_hash = str(raw_readiness.get("cwd_hash") or "default").strip() or "default"
    installed = bool(raw_readiness.get("installed", status != "kernel_missing"))
    binary_path = _opt_clean_str(raw_readiness.get("binary_path"))

    kernel_entity = registry.create("AgentKernel", uid=f"kernel:{kernel}")
    assert isinstance(kernel_entity, Actor)
    readiness_state = registry.create(
        "KernelStartupReadinessState",
        bearer_id=kernel_entity.ontological_id(),
        context_id=f"{machine_fp}:{cwd_hash}:startup_readiness",
        value=status,
    )
    assert isinstance(readiness_state, QualityState)
    g.link(kernel_entity, "exhibits_state", readiness_state, replace_functional=True)

    policy = registry.create(
        "KernelStartupPolicy",
        norm_id="norm:kernel_startup:default_v1",
        semantic_version=policy_version,
    )
    assert isinstance(policy, RulePolicy)
    g.register_entity(policy)

    return KernelStartupReadinessProjection(
        kernel=kernel,
        display_name=display_name,
        status=status,
        capability_level=capability_level,
        policy_version=policy_version,
        installed=installed,
        binary_path=binary_path,
        cwd_hash=cwd_hash,
        machine_fingerprint=machine_fp,
        prerequisites=tuple(normalized_prereqs),
        blocking_reasons=blocking_reasons,
        auto_prepare_actions=auto_prepare_actions,
        telemetry_enabled=False,
        kernel_entity=kernel_entity,
        readiness_state=readiness_state,
        policy=policy,
        graph=g,
    )


@dataclass(frozen=True, kw_only=True)
class StartupDiagnosisProjection:
    """Shadow projection of a harness startup block into `SessionLaunchStage` (~R)."""

    kernel: str
    display_name: str
    surface: str
    reason_code: str
    notice: str
    needs_human_action: bool
    cli_exit_code: int
    blocker_name: str | None
    remediation_hint: str | None
    launch_stage: QualityState
    graph: OntologyGraph

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "kernel": self.kernel,
            "display_name": self.display_name,
            "surface": self.surface,
            "reason_code": self.reason_code,
            "notice": self.notice,
            "needs_human_action": self.needs_human_action,
            "cli_exit_code": self.cli_exit_code,
            "blocker_name": self.blocker_name,
            "remediation_hint": self.remediation_hint,
        }


def project_startup_diagnosis_dict(
    raw_diagnosis: Mapping[str, Any],
    *,
    registry: DomainClassRegistry | None = None,
    graph: OntologyGraph | None = None,
) -> StartupDiagnosisProjection:
    """Project a harness startup failure diagnosis into `SessionLaunchStage` and surface notice."""
    registry = registry if registry is not None else get_default_domain_registry()
    g = graph if graph is not None else OntologyGraph()

    kernel = normalize_kernel_id(str(raw_diagnosis.get("kernel") or raw_diagnosis.get("agent_kernel_id") or ""))
    if kernel not in SESSION_VALID_KERNELS:
        raise ProjectionValidationError(
            f"Unknown kernel '{raw_diagnosis.get('kernel')}' for StartupDiagnosisProjection."
        )

    surface = str(raw_diagnosis.get("surface") or raw_diagnosis.get("delivery_surface") or "external_channel").strip().lower()
    if surface not in SESSION_VALID_DELIVERY_SURFACES:
        raise ProjectionValidationError(
            f"Invalid delivery surface '{surface}'; allowed: {list(SESSION_VALID_DELIVERY_SURFACES)}."
        )

    explicit_rc = _opt_clean_str(raw_diagnosis.get("reason_code") or raw_diagnosis.get("explicit_reason_code"))
    if explicit_rc is not None and explicit_rc not in SESSION_LAUNCH_FAILURE_CODES:
        raise ProjectionValidationError(
            f"Invalid failure reason_code '{explicit_rc}'; allowed: {list(SESSION_LAUNCH_FAILURE_CODES)}."
        )

    pane_tail = str(raw_diagnosis.get("pane_tail") or "")
    exit_code_raw = raw_diagnosis.get("exit_code")
    exit_code = int(exit_code_raw) if isinstance(exit_code_raw, int) else None
    reason_code = explicit_rc or classify_launch_failure_reason(
        pane_tail=pane_tail,
        exit_code=exit_code,
        message=_opt_clean_str(raw_diagnosis.get("message")),
    )
    if reason_code == "launch_failed" and explicit_rc is None:
        reason_code = "startup_not_ready"
    if reason_code not in SESSION_LAUNCH_FAILURE_CODES:
        reason_code = "startup_not_ready"

    meta = get_agent_kernel_metadata(kernel)
    display_name = str(raw_diagnosis.get("display_name") or meta.get("display_name") or kernel).strip()
    notice_kernel_label = raw_diagnosis.get("notice_kernel_label")
    rendered_label = (
        str(notice_kernel_label).strip()
        if notice_kernel_label is not None
        else display_name
    )
    notice = render_startup_failure_notice(
        reason_code,
        surface=surface,
        kernel_display_name=rendered_label or None,
    )
    needs_human = is_human_action_startup_failure(reason_code)
    cli_exit_code = 2 if needs_human else 3
    blocker_name = _opt_clean_str(raw_diagnosis.get("blocker_name"))
    remediation_hint = _opt_clean_str(raw_diagnosis.get("remediation_hint"))

    harness_id = str(raw_diagnosis.get("harness_id") or f"harness:startup:{kernel}").strip()
    harness = registry.create("AgentHarness", uid=harness_id)
    assert isinstance(harness, Resource)
    stage_node = registry.create(
        "SessionLaunchStage",
        bearer_id=harness.ontological_id(),
        context_id=f"startup:{kernel}:{reason_code}",
        value="failed",
    )
    assert isinstance(stage_node, QualityState)
    g.link(harness, "exhibits_state", stage_node, replace_functional=True)

    return StartupDiagnosisProjection(
        kernel=kernel,
        display_name=display_name,
        surface=surface,
        reason_code=reason_code,
        notice=notice,
        needs_human_action=needs_human,
        cli_exit_code=cli_exit_code,
        blocker_name=blocker_name,
        remediation_hint=remediation_hint,
        launch_stage=stage_node,
        graph=g,
    )


# ============================================================================
# Collaborative Decision Cloud Doc Projection (v1.10.0)
# ============================================================================

COLLABORATIVE_DOC_FORBIDDEN_FIELDS: frozenset[str] = frozenset(
    {
        "app_secret",
        "tenant_access_token",
        "access_token",
        "refresh_token",
        "secret",
        "secrets",
        "password",
        "private_key",
    }
)


@dataclass(frozen=True, kw_only=True)
class CollaborativeDecisionDocProjection:
    """Whitelist shadow projection of an `ExternalManagedAsset` (decision_sync_doc) + item states."""

    channel_instance_id: str
    chat_id: str
    chat_type: str
    tenant_trust_tier: str
    doc_token: str
    doc_url: str
    title: str
    degrade_level: str
    asset_purpose: str
    item_states: Mapping[str, str]
    asset_entity: Resource
    trust_tier_state: QualityState
    graph: OntologyGraph

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "channel_instance_id": self.channel_instance_id,
            "chat_id": self.chat_id,
            "chat_type": self.chat_type,
            "tenant_trust_tier": self.tenant_trust_tier,
            "doc_token": self.doc_token,
            "doc_url": self.doc_url,
            "title": self.title,
            "degrade_level": self.degrade_level,
            "asset_purpose": self.asset_purpose,
            "item_states": dict(self.item_states),
        }


def project_collaborative_decision_doc_dict(
    raw_doc: Mapping[str, Any],
    *,
    registry: DomainClassRegistry | None = None,
    graph: OntologyGraph | None = None,
) -> CollaborativeDecisionDocProjection:
    """Project a Feishu collaborative decision doc snapshot into `OntologyGraph` (zero secrets)."""
    from frago.ontology.runtime import (
        CHANNEL_TENANT_TRUST_TIERS,
        COLLABORATIVE_DOC_DEGRADE_LEVELS,
        COLLABORATIVE_DOC_ITEM_STATES,
    )

    for k in raw_doc:
        if str(k).strip().lower() in COLLABORATIVE_DOC_FORBIDDEN_FIELDS:
            raise ProjectionValidationError(
                f"CollaborativeDecisionDocProjection forbids secret field '{k}'."
            )

    registry = registry if registry is not None else get_default_domain_registry()
    g = graph if graph is not None else OntologyGraph()

    channel_instance_id = str(raw_doc.get("channel_instance_id") or raw_doc.get("channel") or "feishu").strip()
    chat_id = str(raw_doc.get("chat_id") or "").strip()
    chat_type = str(raw_doc.get("chat_type") or "group").strip().lower() or "group"
    tier = str(raw_doc.get("tenant_trust_tier") or "unclassified").strip().lower() or "unclassified"
    if tier not in CHANNEL_TENANT_TRUST_TIERS:
        raise ProjectionValidationError(
            f"Invalid ChannelTenantTrustTier '{tier}'; allowed: {list(CHANNEL_TENANT_TRUST_TIERS)}."
        )

    degrade_level = str(raw_doc.get("degrade_level") or "L1_full_interactive").strip()
    if degrade_level not in COLLABORATIVE_DOC_DEGRADE_LEVELS:
        raise ProjectionValidationError(
            f"Invalid degrade_level '{degrade_level}'; allowed: {list(COLLABORATIVE_DOC_DEGRADE_LEVELS)}."
        )

    doc_token = str(raw_doc.get("doc_token") or "").strip()
    doc_url = str(raw_doc.get("doc_url") or "").strip()
    title = str(raw_doc.get("title") or "").strip()
    asset_purpose = str(raw_doc.get("asset_purpose") or "decision_sync_doc").strip()

    raw_items = raw_doc.get("item_states") or {}
    item_states: dict[str, str] = {}
    if isinstance(raw_items, Mapping):
        for item_key, st in raw_items.items():
            clean_st = str(st or "").strip().lower()
            if clean_st not in COLLABORATIVE_DOC_ITEM_STATES:
                raise ProjectionValidationError(
                    f"Invalid CollaborativeDocItemState '{st}' for item '{item_key}'; "
                    f"allowed: {list(COLLABORATIVE_DOC_ITEM_STATES)}."
                )
            item_states[str(item_key).strip()] = clean_st

    ch_entity = registry.create("CommunicationChannel", uid=f"channel:{channel_instance_id}")
    assert isinstance(ch_entity, Resource)
    trust_state = registry.create(
        "ChannelTenantTrustTier",
        bearer_id=ch_entity.ontological_id(),
        context_id=f"tenant_trust:{channel_instance_id}",
        value=tier,
    )
    assert isinstance(trust_state, QualityState)
    g.link(ch_entity, "exhibits_state", trust_state, replace_functional=True)

    asset_uid = f"asset:{channel_instance_id}:docx:{doc_token or chat_id or 'pending'}"
    asset_entity = registry.create("ExternalManagedAsset", uid=asset_uid)
    assert isinstance(asset_entity, Resource)
    g.register_entity(asset_entity)

    for item_key, st in item_states.items():
        st_node = registry.create(
            "CollaborativeDocItemState",
            bearer_id=asset_entity.ontological_id(),
            context_id=f"item:{item_key}",
            value=st,
        )
        assert isinstance(st_node, QualityState)
        g.register_entity(st_node)

    return CollaborativeDecisionDocProjection(
        channel_instance_id=channel_instance_id,
        chat_id=chat_id,
        chat_type=chat_type,
        tenant_trust_tier=tier,
        doc_token=doc_token,
        doc_url=doc_url,
        title=title,
        degrade_level=degrade_level,
        asset_purpose=asset_purpose,
        item_states=item_states,
        asset_entity=asset_entity,
        trust_tier_state=trust_state,
        graph=g,
    )

