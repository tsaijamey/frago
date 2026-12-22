"""实际用哪个内核跑这一轮 —— 偏好里那个装了就用它，没装退回自带内核。

## 为什么需要这一层

`agent_core` 是一个**偏好**，不是"这台机器上一定有的东西"。它可能指向一家这个用户压根
没装的 CLI：那样每一次不点名内核的会话都会在启动那一刻失败，报的还是驱动层的错（"没有
命令"这种），看不出根因是"你偏好了一个不存在的东西"。

页面那条路早就自愈了（`workbench_agents.default_agent()`：配的那家不可选就退到清单里
第一个能挑的）。**无界面那条一直没跟上** —— `frago agent` 和两个 HTTP 启动接口都是把
配置值原样拿去用。本模块补的就是这一句，给两条路同一份判据。

## 退回的是自带内核，不是另一家 CLI

`CoreAgent` 与 frago 同一个安装包（`~/.frago/bin/frago-core`，`frago init` 就装好），
是唯一一件**不需要用户另外装什么**的内核。退到它，最坏情况是"还没配模型连接"——那件事
有一句明确的报错，而不是一个用户看不懂的启动失败。

## 它也没装的时候不装作有

偏好和自带内核都没有时，照样把自带内核交出去，让内核后端自己去报"内核不在，跑一次
`frago init` 补上"。那句话比这里能编的任何一句都具体，NEVER 在这里替它编一个。

分层：`init/` 层。可以 import `compat` 与 `agent_driver`（后者按 `profile_manager` 的
既有做法延迟 import）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping


def built_in_core() -> str:
    """自带内核的 agent 名（与 `AgentType` 对齐，NEVER 另拼字符串）。"""
    from frago.session.models import AgentType

    return AgentType.COREAGENT.value


def kernel_installed() -> bool:
    """自带内核在这台机器上装了吗（纯只读检查 `~/.frago/bin` 下那个二进制在不在）。

    NEVER 调用会 ``mkdir`` 的 ``get_hook_deploy_dir()``，保证空 HOME 下的探测零建目录副作用。
    """
    try:
        from frago.init.hook_binary import get_binary_name, get_hook_deploy_path

        return (get_hook_deploy_path() / get_binary_name()).is_file()
    except Exception:  # noqa: BLE001 — 探测不出来当作没装，退回自带内核那条路本就无副作用
        return False


def core_installed(agent_type: str) -> bool:
    """这一家内核本机装了吗。

    **这一处是全系统「内核装没装」的唯一判据**——设置接口（``_agent_core_availability``、
    ``_cli_agents_status``）、CLI、启动接口都从这里取，NEVER 各写一份。

    判据按内核形态分岔，并与各驱动 ``locate`` 语义及历史配置语义统一收口：
    - 自带内核（``runs_on_kernel``）：纯只读检查 ``~/.frago/bin/frago-core`` 是否存在（``kernel_installed``）；
    - 外部 CLI 内核：优先复用已注册 driver 的 ``locate()``（涵盖 ``claude`` 的深层 node 管理器查找、
      ``agy`` 的 ``~/.local/bin/agy`` 查找等），未注册或未提供 ``locate`` 时回退 ``compat.find_agent_cli``；
    - ``opencode``：二进制未命中时额外兼容 ``opencode_plugin.is_opencode_present()``（配置目录或 PATH 二进制）。
    """
    from frago.agent_driver.driver import registered_drivers, runs_on_kernel
    from frago.ontology.runtime import is_kernel_disabled

    if is_kernel_disabled(agent_type):
        return False

    if runs_on_kernel(agent_type):
        return kernel_installed()

    try:
        driver = registered_drivers().get(agent_type)
        if driver is not None and driver.locate is not None:
            if driver.locate() is not None:
                return True
        else:
            from frago.compat import find_agent_cli

            if find_agent_cli(agent_type) is not None:
                return True
    except Exception:  # noqa: BLE001 — 一家探测失败不该让整轮会话起不来
        pass

    if agent_type == "opencode":
        try:
            from frago.init.opencode_plugin import is_opencode_present

            return is_opencode_present()
        except Exception:  # noqa: BLE001 — 同上，兜底探测失败当作未装
            return False

    return False


def resolve_agent_core(preference: str) -> tuple[str, str | None]:
    """这一轮实际用哪个内核。返回 ``(内核, 给用户的一句说明或 None)``。

    偏好里那个装了就用它（说明为 None，无事发生）。没装退回自带内核，并给一句说明——
    "你以为在用 A、实际在用 B"这件事必须当场看得见，静默换掉和静默失败一样坏。

    **这是「探一探偏好那家装没装」的旧helper，不是「该起哪一家」的策略。**
    策略在 :func:`role_kernel_decision`：它按调用角色区分显式指定与默认，
    并在默认不可用时**拦下而不是换掉**。新调用方走那一条。
    """
    from frago.ontology.projectors import DISABLED_KERNEL_FALLBACK_PRIORITY
    from frago.ontology.runtime import is_kernel_disabled

    if is_kernel_disabled(preference):
        for candidate in DISABLED_KERNEL_FALLBACK_PRIORITY:
            if not is_kernel_disabled(candidate) and core_installed(candidate):
                return (
                    candidate,
                    f"偏好内核 {preference!r} 当前已临时禁用，这一轮自动回退至 {candidate!r}。",
                )
        fallback = built_in_core()
        return (
            fallback,
            f"偏好内核 {preference!r} 当前已临时禁用，这一轮自动回退至自带内核 {fallback!r}。",
        )

    if core_installed(preference):
        return preference, None

    fallback = built_in_core()
    if preference == fallback:
        # 偏好就是自带内核而它也没装：照原样交给内核后端，让它报那句具体的"跑一次 frago init"。
        return fallback, None
    return fallback, f"偏好内核 {preference!r} 本机没装，这一轮改用自带内核 {fallback!r}。"


def coreagent_connection_missing() -> bool:
    """自带内核现在有模型连接可调吗；一个都没配时为 True。

    读不动连接配置时**当作配过了**：拦下来的代价是一台配好的机器用不了，放行的代价
    只是启动那一刻失败。这条取舍与 :func:`kernel_availability_map` 全篇一致。
    """
    try:
        from frago.init import profile_manager

        return profile_manager.role_view(profile_manager.COREAGENT_ROLE) is None
    except Exception:  # noqa: BLE001 — 读不动只说明判不出，不说明没配
        return False


def kernel_availability_map() -> dict[str, str]:
    """本机每一家活跃内核现在什么状态，供默认槽位的判据与界面置灰共用。

    取值见 ``frago.ontology.runtime`` 的 ``KERNEL_READY`` / ``KERNEL_NOT_INSTALLED``
    / ``KERNEL_NO_CONNECTION``。**装没装一律经 :func:`core_installed`**（全系统唯一
    判据）；「有没有连接」只对自带内核有意义——另外几家的凭据是它们自己的账号，
    不由 frago 的 profile 管。
    """
    from frago.init.models import known_agent_cores
    from frago.ontology.runtime import KERNEL_NO_CONNECTION, KERNEL_NOT_INSTALLED, KERNEL_READY

    builtin = built_in_core()
    availability: dict[str, str] = {}
    for kernel in sorted(known_agent_cores()):
        if not core_installed(kernel):
            availability[kernel] = KERNEL_NOT_INSTALLED
        elif kernel == builtin and coreagent_connection_missing():
            availability[kernel] = KERNEL_NO_CONNECTION
        else:
            availability[kernel] = KERNEL_READY
    return availability


class AgentKernelUnavailable(RuntimeError):
    """默认内核在本机跑不起来，且按产品口径**不许静默换一家**。

    `reason` 是本体层给的代号（``agent.defaultNotInstalled`` / ``agent.defaultNoConnection``），
    `kernel` 是那个不可用的内核——**不是替代品**。调用方按自己的形态处置：
    交互式入口弹警示条并给修复出口，非交互式（CLI / 后台 Worker）报错中断。
    """

    def __init__(self, kernel: str, reason: str, *, role: str) -> None:
        self.kernel = kernel
        self.reason = reason
        self.role = role
        super().__init__(
            f"默认 {'Worker' if role == 'worker' else '主 Agent'} 内核 {kernel!r} "
            f"当前不可用（{reason}）"
        )


def role_kernel_decision(
    role: str,
    *,
    explicit_kernel: str | None = None,
    employee_kernel: str | None = None,
    employee_kernel_mode: str | None = None,
    worker_agent_kernel: str | None = None,
    main_agent_kernel: str | None = None,
    availability: Mapping[str, str] | None = None,
):
    """本机此刻该给这个角色起哪一家内核 —— 六个入口共用的那一句话。

    读配置（主槽位 / Worker 槽位）与本机可用性，交给本体层的纯函数判定，
    返回 :class:`frago.ontology.projectors.RoleKernelDecision`。
    **本模块只负责把事实取齐**，次序与拦不拦由本体那一份说了算——
    六个入口各写一遍次序，正是这次要消灭的东西。

    ``worker_agent_kernel`` / ``main_agent_kernel`` 是给**槽位本身要由调用方补充**
    的场合用的（今天只有一处：`frago agent` 的 worker 绑定连接自带内核名，
    那是 Worker 槽位的历史来源）。传了就用传进来的那份，没传就读配置。
    """
    from frago.init.config_manager import get_main_agent_kernel, get_worker_agent_kernel
    from frago.ontology.projectors import project_role_kernel_decision

    return project_role_kernel_decision(
        role=role,
        explicit_kernel=explicit_kernel,
        main_agent_kernel=(
            main_agent_kernel if main_agent_kernel is not None else get_main_agent_kernel()
        ),
        worker_agent_kernel=(
            worker_agent_kernel
            if worker_agent_kernel is not None
            else get_worker_agent_kernel()
        ),
        employee_kernel=employee_kernel,
        employee_kernel_mode=employee_kernel_mode,
        availability=availability if availability is not None else kernel_availability_map(),
        builtin_kernel=built_in_core(),
    )


def enforce_role_kernel(decision) -> str:
    """判定被拦下时抛 :class:`AgentKernelUnavailable`，否则返回选中的内核。

    给**非交互式**入口用（CLI 派活、后台 Worker、定时任务）：这些地方没有人当场
    看见警示条，静默换一家等于让用户以为自己在用 X 跑批、实际跑在完全不同的工具链上。
    """
    if decision.blocked:
        raise AgentKernelUnavailable(
            decision.resolved_kernel, decision.block_reason or "", role=decision.role
        )
    return decision.resolved_kernel
