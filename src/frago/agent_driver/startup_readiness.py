"""受管内核启动前置就绪编排与同心圆契约守卫（v1.9.0 闸门 3）。

集中收口两条活跃本体动作契约的运行时守卫入口：
1. ``prepare_kernel_startup_readiness``：挂载 ``@ontological_action`` 守卫，按
   ``KernelStartupPolicy`` 四档阶梯执行启动前幂等预置（``allow_config_seed=True``）
   或纯只读启动就绪体检（``allow_config_seed=False``，供 ``frago doctor`` 与
   ``GET /api/init/diagnostics`` 直接消费）；
2. ``diagnose_harness_startup_block``：挂载 ``@ontological_action`` 守卫，将任意受管
   内核的启动期屏面/退出码/结构化阻断统一归入 ``SessionLaunchStage.failure_reason_codes``
   受控闭集，并从 ``frago.json`` 唯一真源渲染零黑话、零路径泄漏、渠道适配的中文提示。

红线（由本体契约与本模块共同守护）：
- 遥测零自动勾选；
- 凭据零伪造；
- 既有用户配置零覆写；
- 启动前准备路径零外部网络请求。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import platform
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from frago.agent_driver.driver import (
    AgentDriver,
    LaunchCtx,
    StartupBlockerRule,
    load_driver,
    runs_on_kernel,
)
from frago.ontology import (
    KERNEL_STARTUP_POLICY_VERSION,
    SESSION_LAUNCH_FAILURE_CODES,
    SESSION_VALID_DELIVERY_SURFACES,
    active_agent_kernels,
    build_diagnose_harness_startup_block_contract,
    build_prepare_kernel_startup_readiness_contract,
    classify_launch_failure_reason,
    classify_turn_error_reason,
    derive_delivery_surface_state,
    get_agent_kernel_metadata,
    is_human_action_startup_failure,
    normalize_kernel_id,
    ontological_action,
    project_kernel_startup_readiness_dict,
    project_startup_diagnosis_dict,
)

logger = logging.getLogger(__name__)

_ANSI_ESCAPE_RE = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Za-z0-9]"
)


def strip_ansi_escapes(text: str) -> str:
    """去除终端 ANSI 控制序列，便于阻断探针与弹窗触发器做纯文本匹配。"""
    return _ANSI_ESCAPE_RE.sub("", text or "")


def compute_cwd_hash(cwd: str) -> str:
    """计算工作目录规范路径的短哈希，避免在只读投影键里直接拼入敏感绝对路径。"""
    raw = str(cwd or "").strip()
    if not raw:
        return "default"
    try:
        normalized = os.path.realpath(raw)
    except OSError:
        normalized = raw
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]


def machine_fingerprint() -> str:
    """返回稳定的脱敏本机指纹标识（不含用户名或私密主机路径）。"""
    sys_name = platform.system().lower() or "unknown"
    arch = platform.machine().lower() or "unknown"
    return f"{sys_name}-{arch}"


def resolve_delivery_surface(
    env: Mapping[str, str] | None = None,
    *,
    origin: str | None = None,
    conv_key: str | None = None,
    surface_override: str | None = None,
) -> str:
    """从环境或调用上下文归一出合法 `DeliverySurfaceState` 枚举值。"""
    eff_env = env or {}
    override = (
        surface_override
        or eff_env.get("FRAGO_SURFACE")
        or None
    )
    eff_origin = origin or eff_env.get("FRAGO_SESSION_ORIGIN") or None
    eff_conv = conv_key or eff_env.get("FRAGO_CONV_KEY") or None
    is_worker = str(eff_env.get("FRAGO_AGENT_ROLE") or "").strip().lower() == "worker"
    derived = derive_delivery_surface_state(
        eff_origin,
        has_conv_key=bool(eff_conv),
        is_worker=is_worker,
        surface_override=override,
    )
    return derived if derived in SESSION_VALID_DELIVERY_SURFACES else "native_terminal"


def match_startup_blocker(driver: AgentDriver, pane: str) -> StartupBlockerRule | None:
    """按驱动声明的 Tier D `startup_blocker_rules` 顺序匹配当前屏面，命中返回首条规则。"""
    if not pane:
        return None
    spec = driver.facets.startup_readiness.spec
    if spec is None or not spec.startup_blocker_rules:
        return None
    plain = strip_ansi_escapes(pane)
    for rule in spec.startup_blocker_rules:
        if rule.matches(plain):
            return rule
    return None


_INITIAL_PROFILES_PATH: Path | None = None


def _resolve_profiles_path_readonly() -> Path:
    """纯只读定位 profiles.json（兼容单测 monkeypatch PROFILES_PATH 与动态切换 HOME）。"""
    global _INITIAL_PROFILES_PATH
    from frago.init import profile_manager

    if _INITIAL_PROFILES_PATH is None:
        _INITIAL_PROFILES_PATH = profile_manager.PROFILES_PATH
    current = profile_manager.PROFILES_PATH
    if current != _INITIAL_PROFILES_PATH:
        return current
    return Path.home() / ".frago" / "profiles.json"


def probe_coreagent_readiness(
    cwd: str,
    *,
    profile_id: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """CoreAgent 纯只读启动前置就绪体检（零磁盘写入、零外部网络请求、零凭据暴露）。

    与 ``frago.init.checker.check_frago_core()`` 共享同一只读解析真源
    ``resolve_core_binary_readonly()``：
    - 已部署至 ``~/.frago/bin/frago-core``（``deployed``）：二进制直接就绪；
    - 仅随包内置存在、尚未落位至 ``~/.frago/bin``（``bundled``）：``installed=True``，
      绝不误报 ``kernel_missing``，通过 ``auto_prepare_actions=["deploy_coreagent_binary"]``
      与前提说明准确区分「待初始化/服务启动自动落位」；
    - 两者均缺失（``missing``）：报告 ``installed=False`` 与 ``kernel_missing``。
    """
    from frago.init.hook_binary import resolve_core_binary_readonly

    bin_path, binary_source, _binary_error = resolve_core_binary_readonly()
    installed = bin_path is not None
    profiles_path = _resolve_profiles_path_readonly()

    eff_env = env if env is not None else os.environ
    has_inline_key = bool(str(eff_env.get("FRAGO_KERNEL_API_KEY") or "").strip())

    profiles_list: list[dict[str, Any]] = []
    profiles_error: str | None = None
    if profiles_path.is_file():
        try:
            raw = json.loads(profiles_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("profiles"), list):
                profiles_list = [p for p in raw["profiles"] if isinstance(p, dict)]
            else:
                profiles_error = "profiles.json 缺少有效的 profiles 列表"
        except (OSError, json.JSONDecodeError) as exc:
            profiles_error = f"profiles.json 无法解析：{type(exc).__name__}"

    auth_ok = False
    auth_detail = ""
    if has_inline_key:
        auth_ok = True
        auth_detail = "已提供会话级内联连接凭据"
    elif profile_id:
        pid = str(profile_id).strip()
        auth_ok = any(
            str(p.get("id") or "").strip() == pid or str(p.get("name") or "").strip() == pid
            for p in profiles_list
        )
        auth_detail = "目标连接档案已就绪" if auth_ok else "指定的连接档案未在 profiles.json 中找到"
    else:
        auth_ok = len(profiles_list) > 0 and profiles_error is None
        auth_detail = (
            f"已配置 {len(profiles_list)} 条连接档案"
            if auth_ok
            else (profiles_error or "尚未配置任何可用模型连接档案")
        )

    if binary_source == "deployed":
        binary_prereq: dict[str, Any] = {
            "kind": "binary_installed",
            "satisfied": True,
            "tier": "fail_fast_human_required",
            "detail": "已部署内置 frago-core 二进制",
        }
    elif binary_source == "bundled":
        binary_prereq = {
            "kind": "binary_installed",
            "satisfied": True,
            "tier": "idempotent_config_seed",
            "detail": "已检测到随包内置 frago-core 二进制（待初始化或服务启动自动落位至 ~/.frago/bin）",
        }
    else:
        binary_prereq = {
            "kind": "binary_installed",
            "satisfied": False,
            "tier": "fail_fast_human_required",
            "detail": "未检测到内置 frago-core 二进制",
            "reason_code": "kernel_unavailable",
        }

    prerequisites: list[dict[str, Any]] = [
        binary_prereq,
        {
            "kind": "auth_or_profile_ready",
            "satisfied": auth_ok,
            "tier": "fail_fast_human_required",
            "detail": auth_detail,
            **({} if auth_ok else {"reason_code": "startup_auth_required"}),
        },
        {
            "kind": "update_modal_suppressed",
            "satisfied": True,
            "tier": "source_env_or_flag",
            "detail": "内置流式协议内核无交互更新弹窗",
        },
        {
            "kind": "onboarding_completed",
            "satisfied": True,
            "tier": "source_env_or_flag",
            "detail": "内置流式协议内核无交互首启向导",
        },
    ]

    auto_prepare_actions: list[str] = (
        ["deploy_coreagent_binary"] if binary_source == "bundled" else []
    )

    blocking_reasons: list[str] = []
    if not installed:
        status = "kernel_missing"
        blocking_reasons.append("kernel_unavailable")
    elif not auth_ok:
        status = "blocked_human_action"
        blocking_reasons.append("startup_auth_required")
    elif binary_source == "bundled":
        status = "needs_auto_prepare"
    else:
        status = "ready"

    return {
        "kernel": "coreagent",
        "display_name": "CoreAgent",
        "status": status,
        "installed": installed,
        "binary_path": str(bin_path) if installed else None,
        "cwd_hash": compute_cwd_hash(cwd),
        "machine_fingerprint": machine_fingerprint(),
        "prerequisites": prerequisites,
        "blocking_reasons": blocking_reasons,
        "auto_prepare_actions": auto_prepare_actions,
        "telemetry_enabled": False,
        "policy_version": KERNEL_STARTUP_POLICY_VERSION,
    }


def _build_default_driver_readiness_snapshot(
    driver: AgentDriver,
    cwd: str,
    *,
    applied_actions: list[str] | None = None,
) -> dict[str, Any]:
    located: str | None = None
    if callable(driver.locate):
        with contextlib.suppress(Exception):
            located = driver.locate()
    installed = bool(located)
    meta = get_agent_kernel_metadata(driver.agent_type)
    status = "ready" if installed else "kernel_missing"
    return {
        "kernel": driver.agent_type,
        "display_name": driver.display_name or str(meta.get("display_name") or driver.agent_type),
        "status": status,
        "installed": installed,
        "binary_path": located,
        "cwd_hash": compute_cwd_hash(cwd),
        "machine_fingerprint": machine_fingerprint(),
        "prerequisites": [
            {
                "kind": "binary_installed",
                "satisfied": installed,
                "tier": "fail_fast_human_required",
                "detail": "已检测到可执行程序" if installed else "未检测到可执行程序",
                **({} if installed else {"reason_code": "kernel_unavailable"}),
            }
        ],
        "blocking_reasons": [] if installed else ["kernel_unavailable"],
        "auto_prepare_actions": list(applied_actions or ()),
        "telemetry_enabled": False,
        "policy_version": KERNEL_STARTUP_POLICY_VERSION,
    }


_PREPARE_CONTRACT = build_prepare_kernel_startup_readiness_contract()
_DIAGNOSE_CONTRACT = build_diagnose_harness_startup_block_contract()


@ontological_action(_PREPARE_CONTRACT)
def prepare_kernel_startup_readiness(
    *,
    agent_kernel_id: str,
    cwd: str,
    delivery_surface: str = "native_terminal",  # noqa: ARG001 — validated by @ontological_action contract
    allow_config_seed: bool = True,
    policy_version: str = KERNEL_STARTUP_POLICY_VERSION,
    ctx: LaunchCtx | None = None,
    profile_id: str | None = None,
) -> dict[str, Any]:
    """受 `@ontological_action` 守卫的启动前置准备与只读体检统一出口。

    - ``allow_config_seed=True``：执行驱动声明的 Tier B 幂等补缺后再只读投影就绪态；
    - ``allow_config_seed=False``：100% 纯只读体检（零磁盘写入、零网络请求）。
    """
    kernel = normalize_kernel_id(agent_kernel_id)
    effective_cwd = str(cwd or "").strip() or str(Path.home())

    if runs_on_kernel(kernel):
        applied_core_actions: list[str] = []
        if allow_config_seed:
            from frago.init.hook_binary import deploy_hook_binary, resolve_core_binary_readonly

            _, core_src, _ = resolve_core_binary_readonly()
            if core_src == "bundled":
                try:
                    deploy_hook_binary()
                    applied_core_actions.append("deploy_coreagent_binary")
                except Exception:  # noqa: BLE001 — 写失败绝不阻断启动
                    logger.warning(
                        "startup_readiness Tier B coreagent binary deploy failed (non-blocking)",
                        exc_info=True,
                    )
        raw = probe_coreagent_readiness(
            effective_cwd,
            profile_id=profile_id,
            env=ctx.env if ctx is not None else None,
        )
        raw["policy_version"] = policy_version
        if applied_core_actions:
            existing_actions = list(raw.get("auto_prepare_actions") or ())
            for act in applied_core_actions:
                if act not in existing_actions:
                    existing_actions.append(act)
            raw["auto_prepare_actions"] = existing_actions
        return project_kernel_startup_readiness_dict(raw).to_public_dict()

    driver = load_driver(kernel)
    spec = driver.facets.startup_readiness.spec
    effective_ctx = (
        ctx
        if ctx is not None
        else LaunchCtx(cwd=effective_cwd, session_id="readiness-probe", env={})
    )

    applied_actions: list[str] = []
    if allow_config_seed and spec is not None and spec.prepare_config_seed is not None:
        try:
            seeded = spec.prepare_config_seed(effective_ctx)
            if isinstance(seeded, (list, tuple)):
                applied_actions = [str(x).strip() for x in seeded if str(x).strip()]
        except Exception:  # noqa: BLE001 — 写失败绝不阻断启动
            logger.warning(
                "startup_readiness Tier B config seed failed for kernel=%s (non-blocking)",
                kernel,
                exc_info=True,
            )

    if spec is not None and spec.probe_readiness is not None:
        try:
            raw = dict(spec.probe_readiness(effective_ctx))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "startup_readiness probe failed for kernel=%s: %s",
                kernel,
                exc,
                exc_info=True,
            )
            raw = {
                "kernel": kernel,
                "status": "probe_error",
                "installed": False,
                "binary_path": None,
                "cwd_hash": compute_cwd_hash(effective_cwd),
                "machine_fingerprint": machine_fingerprint(),
                "prerequisites": [],
                "blocking_reasons": [],
                "auto_prepare_actions": applied_actions,
                "telemetry_enabled": False,
                "policy_version": policy_version,
            }
    else:
        raw = _build_default_driver_readiness_snapshot(
            driver, effective_cwd, applied_actions=applied_actions
        )

    raw["kernel"] = kernel
    raw["policy_version"] = policy_version
    raw.setdefault("cwd_hash", compute_cwd_hash(effective_cwd))
    raw.setdefault("machine_fingerprint", machine_fingerprint())
    raw.setdefault("telemetry_enabled", False)
    if applied_actions:
        existing_actions = list(raw.get("auto_prepare_actions") or ())
        for act in applied_actions:
            if act not in existing_actions:
                existing_actions.append(act)
        raw["auto_prepare_actions"] = existing_actions

    return project_kernel_startup_readiness_dict(raw).to_public_dict()


@ontological_action(_DIAGNOSE_CONTRACT)
def diagnose_harness_startup_block(
    *,
    agent_kernel_id: str,
    delivery_surface: str = "external_channel",
    pane_tail: str = "",
    exit_code: int | None = None,
    explicit_reason_code: str | None = None,
    blocker_name: str | None = None,
    remediation_hint: str | None = None,
    notice_kernel_label: str | None = None,
    exc: BaseException | None = None,
) -> dict[str, Any]:
    """受 `@ontological_action` 守卫的启动阻断统一诊断与渠道提示渲染出口。"""
    kernel = normalize_kernel_id(agent_kernel_id)
    cleaned_explicit = str(explicit_reason_code or "").strip() or None
    resolved_blocker = blocker_name
    resolved_hint = remediation_hint
    plain_tail = strip_ansi_escapes(pane_tail)

    reason_code = cleaned_explicit
    if reason_code is None and not runs_on_kernel(kernel) and plain_tail:
        with contextlib.suppress(Exception):
            driver = load_driver(kernel)
            matched_rule = match_startup_blocker(driver, plain_tail)
            if matched_rule is not None:
                reason_code = matched_rule.reason_code
                resolved_blocker = resolved_blocker or matched_rule.name
                resolved_hint = resolved_hint or matched_rule.remediation_hint

    if reason_code is None:
        reason_code = classify_launch_failure_reason(
            exc,
            pane_tail=plain_tail,
            exit_code=exit_code,
        )
        if reason_code == "launch_failed":
            reason_code = "startup_not_ready"
    if reason_code not in SESSION_LAUNCH_FAILURE_CODES:
        reason_code = "startup_not_ready"

    raw_diag: dict[str, Any] = {
        "kernel": kernel,
        "surface": delivery_surface,
        "pane_tail": plain_tail,
        "exit_code": exit_code,
        "reason_code": reason_code,
        "blocker_name": resolved_blocker,
        "remediation_hint": resolved_hint,
    }
    if notice_kernel_label is not None:
        raw_diag["notice_kernel_label"] = notice_kernel_label
    return project_startup_diagnosis_dict(raw_diag).to_public_dict()


def classify_turn_error_verdict(
    agent_kernel_id: str,
    error_text: str | None,
    *,
    delivery_surface: str = "native_terminal",
) -> tuple[Literal["needs_input", "error"], str | None]:
    """经本体统一诊断入口归类显式回合级错误载荷（严禁用于普通正文或工具输出）。

    命中明确人工介入鉴权/配额/单写者锁错误时返回 ``("needs_input", reason_code)``，
    其余系统/瞬态错误（如 500、429 rate_limit、普通异常）保持 ``("error", None)``。
    """
    reason = classify_turn_error_reason(error_text)
    if reason is None:
        return "error", None
    resolved_reason = reason
    needs_human = is_human_action_startup_failure(reason)
    with contextlib.suppress(Exception):
        diag = diagnose_harness_startup_block(
            agent_kernel_id=agent_kernel_id,
            delivery_surface=delivery_surface,
            pane_tail=str(error_text or ""),
            explicit_reason_code=reason,
        )
        resolved_reason = str(diag.get("reason_code") or reason)
        needs_human = bool(diag.get("needs_human_action", needs_human))
    return ("needs_input" if needs_human else "error"), resolved_reason


def probe_all_kernels_readiness(
    *,
    cwd: str | None = None,
    delivery_surface: str = "native_terminal",
) -> dict[str, dict[str, Any]]:
    """对所有活跃受管内核执行纯只读启动就绪体检（供 `frago doctor` 与 `/api/init/diagnostics`）。"""
    effective_cwd = str(cwd or "").strip() or os.getcwd()
    results: dict[str, dict[str, Any]] = {}
    for kernel in active_agent_kernels():
        try:
            results[kernel] = prepare_kernel_startup_readiness(
                agent_kernel_id=kernel,
                cwd=effective_cwd,
                delivery_surface=delivery_surface,
                allow_config_seed=False,
                policy_version=KERNEL_STARTUP_POLICY_VERSION,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("probe_all_kernels_readiness failed for %s: %s", kernel, exc)
            meta = get_agent_kernel_metadata(kernel)
            results[kernel] = project_kernel_startup_readiness_dict(
                {
                    "kernel": kernel,
                    "display_name": str(meta.get("display_name") or kernel),
                    "status": "probe_error",
                    "installed": False,
                    "binary_path": None,
                    "cwd_hash": compute_cwd_hash(effective_cwd),
                    "machine_fingerprint": machine_fingerprint(),
                    "prerequisites": [],
                    "blocking_reasons": [],
                    "auto_prepare_actions": [],
                    "telemetry_enabled": False,
                    "policy_version": KERNEL_STARTUP_POLICY_VERSION,
                }
            ).to_public_dict()
    return results
