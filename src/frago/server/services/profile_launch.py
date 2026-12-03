"""模型档案（APIProfile）按目标内核的统一解析与启动参数装配服务。

各入口（WebUI 创建会话、渠道绑定常驻会话等）在起会话前统一经
:func:`resolve_kernel_profile_launch` 校验 ``profile_id`` 存在性、类型兼容性与
目标内核驱动契约，并在不合法时立即抛出 :class:`ProfileLaunchError`（路由层映射
HTTP 400），避免走到起 tmux / 子进程阶段才静默失败或串用默认连接。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from frago.agent_driver.driver import load_driver
from frago.init.profile_manager import (
    KIND_ENDPOINT,
    KIND_OFFICIAL,
    KIND_VENDOR_CLI,
    KIND_WORKBUDDY,
    MAIN_ROLE,
    OFFICIAL_ID,
    APIProfile,
    get_harness_main_binding,
    get_harness_native_model,
    load_profiles,
    official_connection,
)
from frago.ontology.projectors import project_effective_harness_model
from frago.server.services.workbench_agents import COREAGENT_AGENT_TYPE


class ProfileLaunchError(ValueError):
    """模型档案不存在或与目标内核不兼容。"""


@dataclass(frozen=True)
class ProfileLaunchSpec:
    """将一条模型档案翻译成特定内核可执行参数后的结果。"""

    profile_id: str
    profile_name: str
    kernel_profile_id: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    model: str | None = None


def _lookup_profile(profile_id: str) -> APIProfile:
    cleaned = profile_id.strip()
    if cleaned == OFFICIAL_ID:
        return official_connection()
    store = load_profiles()
    for profile in store.profiles:
        if profile.id == cleaned or profile.name == cleaned:
            return profile
    raise ProfileLaunchError(f"模型档案 '{cleaned}' 不存在")


def resolve_kernel_profile_launch(
    agent_type: str,
    profile_id: str | None,
) -> ProfileLaunchSpec:
    """把 ``profile_id`` 按 ``agent_type`` 翻译成内核可消费的启动参数。

    - ``profile_id`` 为空时返回空注入（保持历史默认行为，零额外环境变量）。
    - ``coreagent`` 仅接受带密钥的 ``endpoint`` 档案，产出 ``kernel_profile_id``。
    - tmux CLI 驱动经 ``driver.profile_env(profile)`` 产出会话级 ``env`` 与
      ``model = profile.default_model or None``；驱动标记 ``profile_mode == "unsupported"``
      或缺少对应协议通道时立即抛 :class:`ProfileLaunchError`。
    """
    cleaned_profile = str(profile_id or "").strip()
    cleaned_agent = str(agent_type or "").strip()
    if not cleaned_profile:
        effective_model: str | None = None
        if cleaned_agent and cleaned_agent != COREAGENT_AGENT_TYPE:
            store = load_profiles()
            if get_harness_main_binding(store, cleaned_agent) == OFFICIAL_ID:
                effective_model = project_effective_harness_model(
                    cleaned_agent,
                    MAIN_ROLE,
                    main_binding=OFFICIAL_ID,
                    main_native_model=get_harness_native_model(store, cleaned_agent, MAIN_ROLE),
                )
        return ProfileLaunchSpec(profile_id="", profile_name="", model=effective_model)

    if not cleaned_agent:
        raise ProfileLaunchError("目标 agent_type 不能为空")

    profile = _lookup_profile(cleaned_profile)

    if profile.kind == KIND_WORKBUDDY:
        raise ProfileLaunchError(
            f"模型档案 '{profile.name}' 类型 ({profile.kind}) 已下线，不能用于启动会话"
        )

    if cleaned_agent == COREAGENT_AGENT_TYPE:
        if profile.kind != KIND_ENDPOINT or not (profile.api_key or "").strip():
            raise ProfileLaunchError(
                f"CoreAgent 仅支持带密钥的端点型模型档案，'{profile.name}' ({profile.kind}) 不兼容"
            )
        return ProfileLaunchSpec(
            profile_id=profile.id,
            profile_name=profile.name,
            kernel_profile_id=profile.id,
            env={},
            model=(profile.default_model or "").strip() or None,
        )

    try:
        driver = load_driver(cleaned_agent)
    except KeyError as exc:
        raise ProfileLaunchError(f"未知的 agent 内核 '{cleaned_agent}'") from exc

    profile_mode = str(driver.facets.hook_injection.profile_mode or "file_and_env")
    if profile_mode == "unsupported":
        reason = driver.profile_unsupported_reason or f"{cleaned_agent} 不支持注入模型档案"
        raise ProfileLaunchError(reason)

    if profile.kind == KIND_OFFICIAL:
        store = load_profiles()
        return ProfileLaunchSpec(
            profile_id=OFFICIAL_ID,
            profile_name=profile.name,
            kernel_profile_id=None,
            env={},
            model=project_effective_harness_model(
                cleaned_agent,
                MAIN_ROLE,
                main_binding=OFFICIAL_ID,
                main_native_model=get_harness_native_model(store, cleaned_agent, MAIN_ROLE),
            ),
        )

    if profile.kind == KIND_VENDOR_CLI:
        if profile.agent_type and profile.agent_type != cleaned_agent:
            raise ProfileLaunchError(
                f"模型档案 '{profile.name}' 仅适用于 '{profile.agent_type}'，与 '{cleaned_agent}' 不兼容"
            )
        return ProfileLaunchSpec(
            profile_id=profile.id,
            profile_name=profile.name,
            kernel_profile_id=None,
            env={},
            model=(profile.default_model or "").strip() or None,
        )

    if profile.kind == KIND_ENDPOINT:
        if driver.profile_env is None:
            reason = (
                driver.profile_unsupported_reason
                or f"{cleaned_agent} 不支持环境变量注入模型档案"
            )
            raise ProfileLaunchError(reason)
        try:
            env = driver.profile_env(profile)
        except ValueError as exc:
            raise ProfileLaunchError(str(exc)) from exc
        return ProfileLaunchSpec(
            profile_id=profile.id,
            profile_name=profile.name,
            kernel_profile_id=None,
            env={str(k): str(v) for k, v in (env or {}).items()},
            model=(profile.default_model or "").strip() or None,
        )

    raise ProfileLaunchError(f"不支持的模型档案类型 '{profile.kind}'")
