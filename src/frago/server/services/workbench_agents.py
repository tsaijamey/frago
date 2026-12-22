"""工作台新建会话时能挑哪几家 CLI —— 一份从注册表现算的清单。

## 为什么这份清单不是一张手写的名单

页面上的「新建会话」从前只会起 claude：那不是有意的选择，是那条路上根本没有"挑一家"
这个概念。补上它的第一诱惑是在前端写一张 `['claude', 'codex', 'opencode']`。那张表活不
过下一次接新家——接的人改完 driver、跑通 tmux，界面上却看不见它，而 driver 那侧一点异样
都没有。所以这里**从 driver 注册表现算**：注册了就在清单里，没注册就不在，只有一处判据。

## 一家能不能挑，要过两道门

**装没装。** 探测走 driver 自己的 ``locate``：claude 多半在 nvm/fnm/volta 某个目录下，
agy 藏在它自己的用户目录里，都不是 ``which`` 一句话能覆盖的，那份知识本就属于各家
自己。没装的**照样列出来**，只是不可选、并明说"本机没装"——把它整个藏掉，人只会觉得
"frago 不支持 codex"，而真相是装一下就能用。

**记录读不读得回来。** 工作台的清单、记录流、发送三条路都以「会话属于哪一家」为轴，而
那一层认得的只有登记过家族的那几家（``RecordFamily``，这张表见
:data:`FAMILY_BY_AGENT_TYPE`）。一家 driver 注册了、跑得起来，但它的记录落在一个工作台
读不到的地方，这时让人从这里起一场会话的结果是：会话真的起来了、真的在干活，而页面上
那一行永远不出现。这比不给这个选项坏得多，所以这一家列出来但不可选，理由照实说。
**今天这一格是空的**——注册表里每一家都登记了家族——但判据留着：接下一家时忘了登记
家族，这道门就是最后一处拦得住的地方。

## CoreAgent 不从注册表来，它的两道门后面换了东西

工作台里还有第四家：frago 自己的内核（CoreAgent）。它压根没有 driver，也不该有——另外
几家都是挂在 tmux 里的交互式程序，起一次挂着、之后每句话敲进去；CoreAgent 是交一件事、
跑完就退的进程，没有可挂的 TUI。所以它在这里单写一行，判据自己算。仍然是两道门，只是
门后的东西换了：

**内核在不在。** 装的是 ``~/.frago/bin`` 下那个二进制（与 hook 引擎同一个文件）。不在
就不可挑，理由是"跑一次 ``frago init`` 补上"。

**有没有连接可用。** 内核要拿一个模型连接去调模型。一个都没配时它起来就退，而这种失败
发生在写下任何一行记录之前——人点完创建跳进那一场，看到的是一片空白，界面上没有任何
线索可说。所以这道门在这里先关上，理由照实说。

## 编号谁来 mint，是两种交互而不是一个开关

claude 接受 ``--session-id``：页面先 mint 一个编号，会话编号当场就有，点完"创建"直接
跳进那一场。codex、opencode 与 agy 的编号由它们自己分配，frago 只能在会话起来之后去认领
（见各 driver 的 ``_claim_once``），所以点完"创建"还有一段"正在起、等它报编号"的空窗。
判据出自 driver 的 ``accepts_session_id``，NEVER 在界面上按 agent 名字写死。

分层：服务层。可以 import ``agent_driver/`` 与 ``session/``，NEVER import ``cli/``。
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import logging
import os
import threading
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from frago.agent_driver.driver import registered_drivers
from frago.ontology.projectors import get_agent_kernel_metadata
from frago.server.services.session_send import AGENT_TYPE_BY_FAMILY, COREAGENT_AGENT

logger = logging.getLogger(__name__)

#: ``GET /api/workbench/agents`` 服务端短 TTL 内存缓存有效期（秒）。
#: 本机已安装 CLI 清单属于极低频变化的环境事实；配置/连接文件变动或显式 ``?refresh=1`` 会立即绕过缓存。
AGENTS_CACHE_TTL_S = 30.0
_AGENTS_SNAPSHOT_LOCK = threading.RLock()
_AGENTS_SNAPSHOT_CACHE: tuple[float, tuple[tuple[int, int, int], tuple[int, int, int]], dict[str, Any]] | None = None
_ALLOW_AGENTS_CACHE_IN_TESTS = False
_SCOPED_AVAILABILITY: contextvars.ContextVar[Mapping[str, str] | None] = contextvars.ContextVar(
    "_workbench_agents_scoped_availability",
    default=None,
)

#: agent_type → 工作台里的家族名。由 ``session_send`` 那份反过来算，NEVER 另写一份：
#: 两张表一分岔，就会出现"新建时能挑，建完读不回来"这种只有用户撞得上的错配。
FAMILY_BY_AGENT_TYPE: dict[str, str] = {
    agent_type: family for family, agent_type in AGENT_TYPE_BY_FAMILY.items()
}

#: 清单次序。摆在前面的是更可能被挑的那几家；表里没有的新家按名字排在后面——次序不对
#: 只是不好看，而漏掉一家是功能缺失，所以这里 NEVER 拿它当白名单用。
_PREFERRED_ORDER = ("coreagent", "agy", "codex", "opencode", "claude")

#: CoreAgent 那一行的 ``agent_type``。取自 ``session_send`` 那份，NEVER 在这里另拼一个
#: 字符串：两处各写一遍，页面上挑的名字与发送那条路认的名字就会各走各的。
COREAGENT_AGENT_TYPE = COREAGENT_AGENT

#: CoreAgent 的会话在工作台里的家族名。它与 agent_type 同名只是巧合，两者是两件事。
COREAGENT_FAMILY = "coreagent"

_COREAGENT_DISPLAY_NAME = "CoreAgent"

#: 那一句话发的是**代号**，不是成品文案。
#:
#: 界面有中英两套，而这里只认得一种语言——发成品字的后果是英文界面上冒出一句中文，
#: 而且没有任何一侧能修：前端拿到的是一句话，看不出它在说什么；后端不知道此刻的人
#: 在读哪一种语言。代号让这条界线落在该落的地方：这一层判断"为什么挑不了"，界面
#: 负责"这件事用当前语言怎么说"。
#:
#: 代号一律加前缀，与随手写的字符串区分得开。界面照着这几个值查词条，查不到时原样
#: 显示——一个没翻译的代号难看，但看得出是哪一种情况；显示空白则什么都看不出。
REASON_NOT_INSTALLED = "agent.notInstalled"
REASON_NOT_READABLE = "agent.notReadable"
REASON_UNKNOWN_INSTALL = "agent.unknownInstall"
REASON_NO_KERNEL = "agent.noKernel"
REASON_NO_CONNECTION = "agent.noConnection"

#: 这一层自己要用人话时（比如 CLI 的报错）照这张表取。界面不读它。
REASON_TEXT_ZH = {
    REASON_NOT_INSTALLED: "本机没找到这个命令，装好之后它会自己出现在这里",
    REASON_NOT_READABLE: "frago 驱动得动它，但它的会话记录读不进工作台，起了也不会出现在左栏",
    REASON_UNKNOWN_INSTALL: "这一家没提供探测方式，判不出装没装",
    REASON_NO_KERNEL: "frago 的内核还没装好（~/.frago/bin 下找不到），跑一次 frago init 补上",
    REASON_NO_CONNECTION: "还没给 CoreAgent 配连接，去设置页的连接里给它挑一个，它才调得动模型",
}


def reason_text(code: str | None) -> str:
    """把代号说成人话（中文）。**只给不经过界面的那些出口用**——CLI 的报错、日志。

    界面有自己的两套词条，走它自己那条路。
    """
    if not code:
        return ""
    return REASON_TEXT_ZH.get(code, code)


class AgentUnavailable(ValueError):
    """这一家现在挑不了（没注册 / 没装 / 记录读不回工作台）。"""


@dataclass(frozen=True)
class WorkbenchAgent:
    """清单里的一行：某一家 CLI 在本机现在是什么状况。"""

    agent_type: str
    display_name: str
    #: 本机装没装。探测方式缺失时为 None——"判不出"与"没装"是两回事，合并会让一台
    #: 明明装了的机器被告知没装。
    installed: bool | None
    #: 可执行文件在哪。给人排查用（"我明明装了"时看得出 frago 找到的是哪一份）。
    path: str | None
    #: 工作台里的家族名；None = 这一家的记录读不回工作台。
    family: str | None
    #: 现在能不能挑。
    selectable: bool
    #: 为什么挑不了（或能挑但有话要说）的**代号**，见上面那几个 ``REASON_*``。
    #: 不是成品文案：这一层不知道读它的人用哪种语言。没什么要说时为 None。
    reason: str | None
    #: 会话编号谁 mint："caller" = 页面先给（claude），"claimed" = 起来后认领
    #: （codex / opencode / agy），后者新建时有一段等编号的空窗。
    id_origin: str
    #: 本体七大正交能力切面支持等级字典
    capabilities: dict[str, str] = field(default_factory=dict)
    #: 运行形态："tmux_tui" | "tmux_kernel_host" | "headless_kernel"
    execution_mode: str = "tmux_tui"
    #: 是否运行在 tmux 窗格中
    runs_in_tmux: bool = True
    #: 是否支持续接
    supports_resume: bool = True
    #: 是否支持从会话划选起分支
    supports_branch: bool = False
    #: 是否支持 For you 待输入态感知
    supports_for_you: bool = True
    #: 综合能力等级评级："tier1" | "tier2" | "unsupported"
    capability_tier: str = "tier2"
    #: Profile 配置激活模式
    profile_mode: str = "file_and_env"


def _locate(agent_type: str, driver) -> tuple[bool | None, str | None]:  # noqa: ANN001
    """这一家装没装、装在哪。探测抛异常一律当"判不出"，NEVER 让它把整份清单打死。"""
    if driver.locate is None:
        return None, None
    try:
        path = driver.locate()
    except Exception:  # noqa: BLE001 — 一家探测失败不该让别家也列不出来
        logger.warning("探测 %s 装没装时出错，当作判不出", agent_type, exc_info=True)
        return None, None
    return path is not None, path


def _kernel_binary() -> tuple[bool, str | None]:
    """内核二进制在不在、在哪。"""
    try:
        from frago.server.services import coreagent_runner

        return True, str(coreagent_runner.binary())
    except Exception:  # noqa: BLE001 — 不在（或问不出来）都只是"现在挑不了"
        return False, None


def _kernel_connection_missing() -> bool:
    """CoreAgent 现在有连接可调吗；一个都没有时为 True。

    判据只有一份，在 :func:`frago.init.agent_core.coreagent_connection_missing`：
    默认槽位的写入闸、设置页的失效提示、这份清单、CLI 的报错都要看同一件事，
    各写一遍的话同一台机器在四个地方会给出四种说法。
    """
    from frago.init.agent_core import coreagent_connection_missing

    return coreagent_connection_missing()


def _coreagent_agent() -> WorkbenchAgent:
    """CoreAgent 那一行。见模块头："CoreAgent 不从注册表来"。

    ``id_origin`` 恒为 ``caller``：编号由发起方现发（``core_`` 前缀是会话页认出这一家的
    唯一判据），所以点完创建当场就知道这一场叫什么，没有等编号的空窗。
    """
    installed, path = _kernel_binary()
    if not installed:
        selectable, reason = False, REASON_NO_KERNEL
    elif _kernel_connection_missing():
        selectable, reason = False, REASON_NO_CONNECTION
    else:
        selectable, reason = True, None

    meta = get_agent_kernel_metadata(COREAGENT_AGENT_TYPE)
    return WorkbenchAgent(
        agent_type=COREAGENT_AGENT_TYPE,
        display_name=_COREAGENT_DISPLAY_NAME,
        installed=installed,
        path=path,
        family=COREAGENT_FAMILY,
        selectable=selectable,
        reason=reason,
        id_origin="caller",
        capabilities=dict(meta.get("capabilities", {})),
        execution_mode=str(meta.get("execution_mode", "tmux_kernel_host")),
        runs_in_tmux=bool(meta.get("runs_in_tmux", True)),
        supports_resume=bool(meta.get("supports_resume", True)),
        supports_branch=bool(meta.get("supports_branch", True)),
        supports_for_you=bool(meta.get("supports_for_you", True)),
        capability_tier=str(meta.get("capability_tier", "tier1")),
        profile_mode=str(meta.get("profile_mode", "native_kernel")),
    )


def _order_key(agent_type: str) -> tuple[int, str]:
    if agent_type in _PREFERRED_ORDER:
        return (_PREFERRED_ORDER.index(agent_type), "")
    return (len(_PREFERRED_ORDER), agent_type)


def list_agents() -> list[WorkbenchAgent]:
    """本机这几家 CLI 现在各是什么状况，能挑的排在前面。

    **不能挑的也在清单里。** 藏起来等于告诉人"frago 不支持它"，而真相往往只是没装。
    每一行都带着不能挑的理由，界面原样转述。

    CoreAgent 单独补一行：它不是一家 CLI，注册表里没有它（见模块头）。万一将来真有人以
    这个名字注册了一个 driver，就认注册表那一份——两行同名摆在界面上，人不知道该点哪个。
    """
    agents: list[WorkbenchAgent] = []
    for agent_type, driver in registered_drivers().items():
        installed, path = _locate(agent_type, driver)
        family = FAMILY_BY_AGENT_TYPE.get(agent_type)

        if family is None:
            selectable, reason = False, REASON_NOT_READABLE
        elif installed is False:
            selectable, reason = False, REASON_NOT_INSTALLED
        elif installed is None:
            # 判不出装没装时**放行**：拦下来的代价是一台装了的机器用不了，而放行的
            # 代价只是没装时启动那一刻报错，pane 上看得见。话得说在明处。
            selectable, reason = True, REASON_UNKNOWN_INSTALL
        else:
            selectable, reason = True, None

        meta = get_agent_kernel_metadata(agent_type)
        agents.append(
            WorkbenchAgent(
                agent_type=agent_type,
                display_name=driver.display_name or agent_type,
                installed=installed,
                path=path,
                family=family,
                selectable=selectable,
                reason=reason,
                id_origin="caller" if driver.accepts_session_id else "claimed",
                capabilities=dict(meta.get("capabilities", {})),
                execution_mode=str(meta.get("execution_mode", "tmux_tui")),
                runs_in_tmux=bool(meta.get("runs_in_tmux", True)),
                supports_resume=bool(meta.get("supports_resume", True)),
                supports_branch=bool(meta.get("supports_branch", False)),
                supports_for_you=bool(meta.get("supports_for_you", True)),
                capability_tier=str(meta.get("capability_tier", "tier2")),
                profile_mode=str(driver.facets.hook_injection.profile_mode),
            )
        )

    if not any(a.agent_type == COREAGENT_AGENT_TYPE for a in agents):
        agents.append(_coreagent_agent())

    agents.sort(key=lambda a: (not a.selectable, _order_key(a.agent_type)))
    return agents


def default_agent(agents: list[WorkbenchAgent] | None = None) -> str | None:
    """默认挑哪一家（**保证这一家能挑**）：设置里的默认主 Agent 能挑就用它，
    挑不了就退到清单里第一个能挑的。

    读不到配置不算错——那只说明这台机器还没设过内核，退到清单第一个能挑的即可。
    一家能挑的都没有时返回 None，界面据此说"本机一家都没装"，NEVER 摆一个点了必错
    的默认值。

    **这条回答的是「必须给出一个跑得起来的答案」**，给渠道零配置兜底那类调用方用。
    界面上「默认选中谁」不要用它：那里必须分得清「配的就是这一家」与「配的那家没了、
    临时退到别家」——前者界面保持清爽，后者要亮警示条并给修复出口。那两件事见
    :func:`main_default_decision`。
    """
    agents = list_agents() if agents is None else agents
    selectable = [a for a in agents if a.selectable]
    if not selectable:
        return None
    try:
        from frago.init.config_manager import get_main_agent_kernel

        configured = get_main_agent_kernel()
    except Exception:  # noqa: BLE001 — 没配过 / 读不动都只是没有偏好
        configured = None
    if configured and any(a.agent_type == configured for a in selectable):
        return configured
    return selectable[0].agent_type


@dataclass(frozen=True)
class RoleKernelDefault:
    """一个默认槽位此刻的实况，供界面渲染选中项与失效警示。"""

    role: str
    #: 这一档实际会落到哪一家（跟随已解析）。
    agent_kernel: str
    #: 这一档是不是「跟随默认主 Agent」（只有 worker 会是 True）。
    #:
    #: 判据是**槽位本身有没有单设**，不是「本次恰好落到了主槽位那个值」：
    #: 主槽位没设过时也会落到自带内核，那一次走的不是「跟随」这条路，
    #: 把两者混成一句话，界面就会把「没设过」说成「在跟随」。
    follows_main: bool
    #: 判定依据：explicit / employee_pinned / worker_default / main_default / builtin_fallback。
    resolution_source: str
    #: ready / not_installed / no_connection / unknown。
    availability: str
    #: 命中历史失效默认。True 时界面回显该失效值并亮警示条，而不是把它藏起来。
    blocked: bool
    #: 失效原因代号，见 :data:`REASON_*` 与本体层的 ``REASON_DEFAULT_*``。
    block_reason: str | None
    #: 当存量配置命中代码层临时禁用内核并优雅自动回退时，透传被回退的原内核 ID（如 ``"claude"``）；非回退态为 None。
    fallback_from: str | None = None


def _role_default(role: str) -> RoleKernelDefault:
    from frago.init.agent_core import role_kernel_decision
    from frago.init.config_manager import get_worker_agent_kernel

    decision = role_kernel_decision(role, availability=_SCOPED_AVAILABILITY.get())
    follows_main = False
    if role == "worker":
        try:
            follows_main = get_worker_agent_kernel() is None
        except Exception:  # noqa: BLE001 — 读不动只说明判不出，按「没单设」解
            follows_main = True
    return RoleKernelDefault(
        role=decision.role,
        agent_kernel=decision.resolved_kernel,
        follows_main=follows_main,
        resolution_source=decision.resolution_source,
        availability=decision.availability,
        blocked=decision.blocked,
        block_reason=decision.block_reason,
        fallback_from=decision.fallback_from,
    )


def main_default_decision() -> RoleKernelDefault:
    """默认主 Agent 这一档此刻的实况（可能是失效的——失效也要如实报出来）。"""
    return _role_default("main")


def worker_default_decision() -> RoleKernelDefault:
    """默认 Worker 这一档此刻的实况。"""
    return _role_default("worker")


def _file_sig(path: Path) -> tuple[int, int, int]:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return (0, 0, 0)


def _config_files_stamp() -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """只读提取 ``config.json`` 与 ``profiles.json`` 的文件指纹，跨进程改配置时自动令缓存失效。"""
    from frago.init import config_manager, profile_manager

    return (
        _file_sig(Path(config_manager.CONFIG_PATH)),
        _file_sig(Path(profile_manager.PROFILES_PATH)),
    )


def invalidate_agents_cache() -> None:
    """立即清空服务端本机客户端探测缓存（供设置变更或单测调用）。"""
    global _AGENTS_SNAPSHOT_CACHE
    with _AGENTS_SNAPSHOT_LOCK:
        _AGENTS_SNAPSHOT_CACHE = None


def derive_availability_from_agents(agents: list[WorkbenchAgent]) -> dict[str, str]:
    """从单次 ``list_agents()`` 探测结果直接派生全内核可用性映射，消除单次请求内重复 ``locate()`` 扫描。"""
    from frago.init.agent_core import built_in_core, core_installed, coreagent_connection_missing
    from frago.init.models import known_agent_cores
    from frago.ontology.runtime import (
        KERNEL_NO_CONNECTION,
        KERNEL_NOT_INSTALLED,
        KERNEL_READY,
    )

    builtin = built_in_core()
    by_type = {agent.agent_type: agent for agent in agents}
    availability: dict[str, str] = {}

    for kernel in sorted(known_agent_cores()):
        probed = by_type.get(kernel)
        if probed is not None:
            if probed.installed is True:
                if kernel == builtin and (
                    probed.reason == REASON_NO_CONNECTION or coreagent_connection_missing()
                ):
                    availability[kernel] = KERNEL_NO_CONNECTION
                else:
                    availability[kernel] = KERNEL_READY
                continue
            if probed.installed is False:
                if kernel == "opencode":
                    # 保留 opencode 配置目录兜底语义与 core_installed 严格同构
                    try:
                        from frago.init.opencode_plugin import is_opencode_present

                        if is_opencode_present():
                            availability[kernel] = KERNEL_READY
                            continue
                    except Exception:  # noqa: BLE001
                        pass
                availability[kernel] = KERNEL_NOT_INSTALLED
                continue

        # 仅对未在 list_agents() 覆盖或 installed is None 的条目回退单项探测
        if not core_installed(kernel):
            availability[kernel] = KERNEL_NOT_INSTALLED
        elif kernel == builtin and coreagent_connection_missing():
            availability[kernel] = KERNEL_NO_CONNECTION
        else:
            availability[kernel] = KERNEL_READY

    return availability


def get_workbench_agents_payload(*, force_refresh: bool = False) -> dict[str, Any]:
    """构建 ``GET /api/workbench/agents`` 响应体：单次请求内共享一次探测结果 + 30 秒短 TTL 缓存。

    以下任意条件满足时自动跳过缓存并重新探测：
    - 显式传入 ``force_refresh=True``（对应接口 ``?refresh=1``）；
    - ``~/.frago/config.json`` 或 ``~/.frago/profiles.json`` 的 ``(mtime_ns, size, ino)`` 发生变化；
    - 距上次探测超过 ``AGENTS_CACHE_TTL_S``（30 秒）；
    - ``pytest`` 环境下且未显式开启 ``_ALLOW_AGENTS_CACHE_IN_TESTS``（避免跨单测污染）。
    """
    global _AGENTS_SNAPSHOT_CACHE

    cache_enabled = (not os.environ.get("PYTEST_CURRENT_TEST")) or _ALLOW_AGENTS_CACHE_IN_TESTS
    stamp = _config_files_stamp()
    now_mono = time.monotonic()

    if cache_enabled and not force_refresh:
        with _AGENTS_SNAPSHOT_LOCK:
            cached = _AGENTS_SNAPSHOT_CACHE
            if (
                cached is not None
                and cached[1] == stamp
                and (now_mono - cached[0]) < AGENTS_CACHE_TTL_S
            ):
                return copy.deepcopy(cached[2])

    agents = list_agents()
    availability = derive_availability_from_agents(agents)
    token = _SCOPED_AVAILABILITY.set(availability)
    try:
        main_default = main_default_decision()
        worker_default = worker_default_decision()
    finally:
        _SCOPED_AVAILABILITY.reset(token)
    from frago.ontology.runtime import DISABLED_AGENT_KERNELS

    payload: dict[str, Any] = {
        "agents": [asdict(agent) for agent in agents],
        "default": default_agent(agents),
        "main_default": asdict(main_default),
        "worker_default": asdict(worker_default),
        "availability": availability,
        "disabled_harnesses": sorted(DISABLED_AGENT_KERNELS),
    }

    if cache_enabled:
        with contextlib.suppress(Exception):
            fresh_stamp = _config_files_stamp()
            with _AGENTS_SNAPSHOT_LOCK:
                _AGENTS_SNAPSHOT_CACHE = (time.monotonic(), fresh_stamp, copy.deepcopy(payload))

    return payload


def require_selectable(agent_type: str) -> WorkbenchAgent:
    """取这一家，挑不了就抛 :class:`AgentUnavailable`（带上为什么）。

    在**起会话之前**拦：拦不住的话，人点完创建看到的是一场起不来的会话，或者一场
    起来了却永远不出现在左栏的会话——两种都得等上一分钟才看得出不对。
    """
    from frago.init.profile_targets import DISPLAY_NAMES
    from frago.ontology.runtime import is_kernel_disabled, normalize_kernel_id

    norm = normalize_kernel_id(agent_type)
    if is_kernel_disabled(norm):
        display = DISPLAY_NAMES.get(norm, agent_type)
        raise AgentUnavailable(f"{display} 当前已临时禁用")

    for agent in list_agents():
        if agent.agent_type == agent_type:
            if not agent.selectable:
                raise AgentUnavailable(
                    f"{agent.display_name} 现在挑不了：{reason_text(agent.reason)}"
                )
            return agent
    known = ", ".join(a.agent_type for a in list_agents()) or "<无>"
    raise AgentUnavailable(f"没有叫 {agent_type!r} 的客户端（本机认得的：{known}）")
