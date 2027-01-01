"""Agent driver contract — 单个 cli-agent 的适配契约。

所有 agent 特异性集中于此（启动命令、就绪信号、提交键、完成信号、答案抽取、
异常处理），主路径不可见，NEVER 出现 ``if agent == "claude"``。

Phase 0 spike 阶段，driver 以裸字符串 agent key（"claude" / "opencode"）注册，
不引入共享的 ``session.models.AgentType`` 枚举（补 OPENCODE/CODEX 属 Phase 2，
会触碰会话子系统，违反本轮零侵入约束）。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from frago.agent_driver.tmux_session import TmuxAgentSession
    from frago.agent_driver.transcript_source import TranscriptSource
    from frago.init.profile_manager import APIProfile


@dataclass(frozen=True)
class LaunchCtx:
    """生成启动命令时可见的上下文。"""

    cwd: str
    session_id: str
    # session_id 是否已是 agent 原生的真实会话 id（无需再派生）。
    # 默认 False：调用方给的是 frago 自己的标识（如 thread_id / conv-key），driver
    # 需把它确定性映射成合法的 agent 会话 id（claude 走 uuid5）。
    # True：调用方（如 WebUI 续接一个已存在的 claude 会话）给的就是真实 id，driver
    # 原样使用、跳过派生，否则会另起新会话、写进别的 jsonl，续不上原会话。
    native_session_id: bool = False
    # 这一场要跑哪个模型；调用方没指定时为 None。
    #
    # 模型对多数 agent 是**环境变量**的事（claude 读 ANTHROPIC_MODEL），那条路不经过
    # 这里。走这里的是「只认启动开关」的那一类：模型由它自己的服务端下发，不认
    # ANTHROPIC_*，只认 ``--model``。没有这个字段时，一条指定了模型的连接绑给
    # worker，worker 仍会跑在该 CLI 的缺省模型上——而界面上写着别的名字。
    model: str | None = None
    # 这场会话将带着的环境变量（driver 基线 + profile 翻译 + 调用方注入，合并后的最终值）。
    #
    # 给「profile 只能一半走环境、一半走启动开关」的那一类用：codex 的自定义 provider
    # 地址与模型只认 ``-c`` 覆盖，密钥却 MUST 只走环境——启动命令是打进 pane 的 shell 里
    # 执行的，写在命令行上会进 shell 历史、也会留在屏上。``profile_env`` 把三样都放进
    # 环境，launch 从这里读出地址与模型拼开关，密钥原样留在环境里。
    env: Mapping[str, str] = field(default_factory=dict)
    # 冷启动首句直传内容（非 None 时由支持 native 冷启动直传的驱动拼入启动命令参数）。
    # 缺省 None：保持纯预热启动（frago agent start）及既有三段式 fallback 路径零变更。
    initial_prompt: str | None = None
    # 是否强制要求目标会话记录在底层原生存储中真实存在（已停会话恢复场景为 True）。
    # 缺失时驱动 MUST 抛 TmuxSendError(..., error_kind="session_record_missing")，
    # 严禁静默降级为裸起新会话。
    require_existing_session: bool = False


@dataclass(frozen=True)
class ColdStartSpec:
    """驱动声明的冷启动首句直传契约（零末端特判，一切特异性收敛到驱动侧）。"""

    #: 有界启动确认窗（秒）：满窗进程存活但转录零推进即抛 submit_unconfirmed，严禁自动重发。
    confirm_window_s: float
    #: 是否支持对已有已停会话执行冷启动首句直传恢复。
    supports_resume_delivery: bool = True
    #: 是否支持对全新未建会话执行冷启动首句直传。
    supports_new_session_delivery: bool = False
    #: 启动前存在性硬校验：针对目标续接会话核验原生存储是否存在；返回 False 触发 409 session_record_missing。
    verify_resume_target_exists: Callable[[LaunchCtx], bool] | None = None
    #: 启动前/确认窗内读取原生转录基线快照，用于核验首句落地与三条件回退闸门的「转录零变化」。
    transcript_baseline: Callable[[TmuxAgentSession], Any] | None = None
    #: 判断当前转录快照相对启动前基线是否已发生真实推进。
    has_transcript_advanced: Callable[[TmuxAgentSession, Any, Any], bool] | None = None
    #: TC-4a 会话记录缺失错误特征（全回滚区匹配 → 映射 session_record_missing，严禁回退重试）。
    missing_session_patterns: tuple[str, ...] = ()
    #: TC-4b 非法参数标志特征（即刻非零退出 + 全回滚区命中 + 转录零变化 → 单次静默降级 fallback 并缓存）。
    unsupported_flag_patterns: tuple[str, ...] = ()
    #: 启动确认窗内鉴权登录墙 / 目录信任 / 危险模式 / API Key / 跨目录选择模态阻断特征。
    startup_block_patterns: tuple[str, ...] = ()
    #: 可选：驱动级短载体压缩函数；未提供时走通用 prepare_cold_start_prompt。
    prepare_prompt: Callable[[str, LaunchCtx], str] | None = None
    #: 可选：确认窗内确定性就绪后动作钩子（如 OpenCode 四条件唯一单键 Enter 竞态兜底）。
    #: 签名：(session, pane, baseline, now_mono, state_dict) -> None
    post_launch_poll_hook: (
        Callable[[TmuxAgentSession, str, Any, float, dict[str, Any]], None] | None
    ) = None
    #: 三条件静默回退判定窗口（秒）：仅在此短窗口内即刻非零退出才符合静默降级条件之一。
    fallback_exit_window_s: float = 5.0


@dataclass(frozen=True)
class PaneMatcher:
    """判定一块 pane 文本是否命中某状态（就绪 / 完成）。

    ``pattern`` 是正则；``regex`` 预编译；调用 ``matches(text)`` 返回 bool。
    用正则而非固定行号/坐标，避免终端换行差异导致失配。
    """

    name: str
    pattern: str

    @property
    def regex(self) -> re.Pattern[str]:
        return re.compile(self.pattern, re.MULTILINE)

    def matches(self, text: str) -> bool:
        return self.regex.search(text) is not None


@dataclass(frozen=True)
class CompletionVerdict:
    """权威完成探针的一次判定结果。

    ``done`` 为最新一轮是否答完；``text`` 是该轮最终文本（已知时），未知时为 None；
    ``marker`` 是这一轮的去重锚点（如终结记录 uuid），driver 据此判断「答完的是
    *本轮* 而非常驻会话里残留的上一轮」。

    ``status`` 是「这一轮虽然结束了，但结束得正不正常」。默认 ``ok``；探针发现本轮
    以异常方式终结（如答完却一个字都没产出——通常是鉴权失败或 provider 拒绝）时改
    成 ``needs_input`` / ``error``，上层据此把 TurnResult 标成同一档，NEVER 让一轮
    什么都没发生的对话以成功姿态返回。``done`` 为假时这个字段无意义。
    """

    done: bool
    text: str | None = None
    marker: str | None = None
    status: Literal["ok", "needs_input", "error"] = "ok"
    reason_code: str | None = None


@dataclass(frozen=True)
class ExceptionHandler:
    """启动/运行期异常的一次性处理（如更新模态 → Esc）。

    ``trigger`` 命中 pane 文本时，对 session 执行 ``action``。
    """

    name: str
    trigger: PaneMatcher
    action: Callable[[TmuxAgentSession], None]


@dataclass(frozen=True)
class PreReadyModalHandler:
    """Tier C 就绪前良性弹窗单键兜底处理器（受单次启动最大触发上限约束）。

    严禁对多步引导向导模拟方向键、Tab 或 Enter；仅限无合规/计费/安全副作用的
    纯 UI 单键弹窗（如老版 OpenCode 更新提示框按 Escape）。
    """

    name: str
    trigger: PaneMatcher
    action: Callable[[TmuxAgentSession], None]
    max_attempts: int = 2


@dataclass(frozen=True)
class StartupBlockerRule:
    """Tier D 启动期真实阻断秒级 fail-fast 规则。

    默认连续命中 ``streak_required`` 拍即中断；若同时声明 ``min_duration_s > 0``
    （例如 ``agy`` 启动期后台异步刷新过期 OAuth 令牌时可能短暂闪出登录菜单），
    则须同时满足「连续命中满 ``streak_required`` 拍」且「同一阻断持续停留满
    ``min_duration_s`` 秒」才触发中断，避免与 ``poll_interval_s`` 耦合误杀瞬时自愈屏面。
    """

    name: str
    reason_code: str
    pattern: str
    streak_required: int = 2
    remediation_hint: str | None = None
    min_duration_s: float = 0.0

    @property
    def regex(self) -> re.Pattern[str]:
        return re.compile(self.pattern, re.IGNORECASE | re.MULTILINE)

    def matches(self, text: str) -> bool:
        if not text:
            return False
        return self.regex.search(text) is not None

    def is_triggered(self, *, streak: int, elapsed_s: float) -> bool:
        """判断是否已同时满足连续命中拍数与持续宽限时间窗双门限。"""
        if streak < max(1, int(self.streak_required)):
            return False
        required_duration = max(0.0, float(self.min_duration_s))
        if required_duration <= 0.0:
            return True
        return elapsed_s + 1e-9 >= required_duration


@dataclass(frozen=True)
class StartupReadinessSpec:
    """驱动声明的启动前置就绪四档正交契约（对齐本体 `KernelStartupPolicy`）。

    - ``probe_readiness``：100% 纯只读体检（零磁盘写入、零外部网络请求）；
    - ``prepare_env_and_flags``：Tier A 会话级源头静音环境变量（零改写宿主机配置）；
    - ``prepare_config_seed``：Tier B 启动前幂等补缺（先读后判、零覆写已有键、原子写、失败不阻断）；
    - ``pre_ready_modal_handlers``：Tier C 就绪前单键良性弹窗兜底；
    - ``startup_blocker_rules``：Tier D 启动期真实阻断秒级 fail-fast 特征规则。
    """

    probe_readiness: Callable[[LaunchCtx], dict[str, Any]] | None = None
    prepare_env_and_flags: Callable[[LaunchCtx], dict[str, str]] | None = None
    prepare_config_seed: Callable[[LaunchCtx], list[str]] | None = None
    pre_ready_modal_handlers: tuple[PreReadyModalHandler, ...] = ()
    startup_blocker_rules: tuple[StartupBlockerRule, ...] = ()


@dataclass(frozen=True)
class IdentityProbeFacet:
    """切面 1：刚性身份与二进制探针契约。"""

    agent_type: str
    display_name: str
    locate: Callable[[], str | None] | None = None
    capability_level: str = "native"


@dataclass(frozen=True)
class LifecycleActionFacet:
    """切面 2：进程生命周期与交互动作契约。"""

    launch_command: Callable[[LaunchCtx], str]
    ready_signal: PaneMatcher
    submit: Callable[[TmuxAgentSession, str], None]
    done_signal: PaneMatcher
    ready_signal_ansi: bool = False
    accepts_session_id: bool = False
    clear_input: Callable[[TmuxAgentSession], bool] | None = None
    exception_handlers: list[ExceptionHandler] = field(default_factory=list)
    cold_start_prompt_delivery: str = "fallback"
    cold_start_spec: ColdStartSpec | None = None
    resolve_launch_cwd: Callable[[LaunchCtx], str] | None = None
    capability_level: str = "native"


@dataclass(frozen=True)
class TranscriptSyncFacet:
    """切面 3：会话转录与解析同步契约。"""

    extract: Callable[[str], str]
    read_answer: Callable[[str, str], str] | None = None
    completion_probe: Callable[[TmuxAgentSession], CompletionVerdict | None] | None = None
    transcript_source: Callable[[TmuxAgentSession], TranscriptSource | None] | None = None
    capability_level: str = "native"


@dataclass(frozen=True)
class AwaitingInputProbeFacet:
    """切面 4：待输入状态探针与就绪感知契约。"""

    awaiting_input: Callable[[str], bool | None] | None = None
    needs_input_signal: PaneMatcher | None = None
    capability_level: str = "fallback"
    unsupported_reason: str | None = None


@dataclass(frozen=True)
class BusyProbeFacet:
    """切面 5：终端忙碌状态探针契约。"""

    is_busy: Callable[[str], bool] | None = None
    capability_level: str = "fallback"
    unsupported_reason: str | None = None


@dataclass(frozen=True)
class ContextWatermarkFacet:
    """切面 6：上下文水位统计与模型感知契约。"""

    known_models: tuple[str, ...] = ()
    capability_level: str = "adapted"
    probe_watermark: Callable[..., Any] | None = None


def _bind_context_watermark_probe(agent_type: str) -> Callable[..., Any]:
    """Bind `ContextWatermarkFacet.probe_watermark` to `kernel_adapters.probe_context_watermark`."""

    def _probe(session_id: str, path: Any = None) -> Any:
        from frago.session.adapters.kernel_adapters import probe_context_watermark

        return probe_context_watermark(agent_type, session_id, path=path)

    return _probe


@dataclass(frozen=True)
class HookInjectionFacet:
    """切面 7：Hook 触发机制与 Profile 激活契约。"""

    profile_mode: str = "file_and_env"
    profile_protocol: str = "anthropic"
    session_env: Callable[[LaunchCtx], dict[str, str]] | None = None
    profile_env: Callable[[APIProfile], dict[str, str]] | None = None
    profile_apply: Callable[[APIProfile], None] | None = None
    profile_revert: Callable[[], None] | None = None
    profile_unsupported_reason: str | None = None
    inline_context_budget_tokens: int | None = None
    merges_tool_context_into_result: bool = False
    patch_tool_names: tuple[str, ...] = ()
    capability_level: str = "native"


@dataclass(frozen=True)
class SubscriptionProbeFacet:
    """切面 8：订阅/登录态与原生配额探测契约。"""

    capability_level: str = "unsupported"
    unsupported_reason: str | None = None


@dataclass(frozen=True)
class StartupReadinessFacet:
    """切面 9/10：受管内核启动前置就绪与四档治理契约（对应本体 `startup_readiness` 切面）。"""

    spec: StartupReadinessSpec | None = None
    capability_level: str = "adapted"
    unsupported_reason: str | None = None


@dataclass(frozen=True)
class AgentDriverFacets:
    """结构化汇聚正交能力切面的聚合视图。"""

    identity_probe: IdentityProbeFacet
    lifecycle_action: LifecycleActionFacet
    transcript_sync: TranscriptSyncFacet
    awaiting_input_probe: AwaitingInputProbeFacet
    context_watermark: ContextWatermarkFacet
    hook_injection: HookInjectionFacet
    busy_probe: BusyProbeFacet = field(default_factory=BusyProbeFacet)
    subscription_probe: SubscriptionProbeFacet = field(default_factory=SubscriptionProbeFacet)
    startup_readiness: StartupReadinessFacet = field(default_factory=StartupReadinessFacet)

    def get_facet(self, name: str) -> Any:
        try:
            return getattr(self, name)
        except AttributeError as exc:
            raise KeyError(f"Unknown capability facet '{name}'") from exc

    def as_dict(self) -> dict[str, Any]:
        return {
            "identity_probe": self.identity_probe,
            "lifecycle_action": self.lifecycle_action,
            "transcript_sync": self.transcript_sync,
            "awaiting_input_probe": self.awaiting_input_probe,
            "busy_probe": self.busy_probe,
            "context_watermark": self.context_watermark,
            "hook_injection": self.hook_injection,
            "subscription_probe": self.subscription_probe,
            "startup_readiness": self.startup_readiness,
        }


@dataclass(frozen=True)
class AgentDriver:
    """单个 cli-agent 的适配契约。"""

    agent_type: str
    launch_command: Callable[[LaunchCtx], str]
    ready_signal: PaneMatcher
    submit: Callable[[TmuxAgentSession, str], None]
    done_signal: PaneMatcher
    extract: Callable[[str], str]
    # 给人看的名字（"Claude Code" / "Codex CLI"）。界面要列出"本机能用哪几家"时照抄
    # 这一份，NEVER 在前端再维护一张 agent_type → 显示名的表：那张表与这里的注册表
    # 一分岔，新接一家的人改完 driver 会发现界面上它仍然叫裸 key，或者干脆不出现。
    # 不填时上层退回 agent_type 本身。
    display_name: str | None = None
    # 本机装没装这一家：返回可执行文件的绝对路径，找不到返回 None。
    #
    # 探测规则是**这一家自己的知识**，故落在 driver 里：claude 要翻 nvm/fnm/volta 那
    # 一堆 Node 版本管理器的目录，桌面应用自带的那家要退回应用包里去找，都不是
    # "PATH 里 which 一下"能覆盖的。不填时上层只能报"判不出装没装"。
    locate: Callable[[], str | None] | None = None
    # ready_signal 想吃**带颜色**的 pane（``capture-pane -e``）时置 True。
    # ``open()`` 等就绪的那一路据此带 ``-e`` 抓屏再喂给 ready_signal；缺省 False 照旧
    # 喂去掉颜色的纯文本，其它 driver 的就绪行为 MUST 不变。claude 用它：空输入框里的
    # 灰色输入提示 / 答完后的灰色建议都是 SGR 2 暗色字，不带颜色读屏它们看起来就是人
    # 打进去的字，``_READY_BOX`` 判「输入框非空」永远不就绪——拿到颜色才能先
    # ``blank_dim_runs`` 抹空暗色字再判空（claude 2026-09-25 升 2.1.282 后首启就中招）。
    ready_signal_ansi: bool = False
    # 起会话时能不能由调用方指定会话编号。
    #
    # True（claude）：launch 接受 ``--session-id`` 一类的开关，调用方可以
    # 先 mint 一个编号再新建，编号当场就有。
    # False（codex / opencode / agy）：编号由 agent 自己分配，frago 只能在会话起来之后去
    # **认领**（见各 driver 的 ``_claim_once``），所以新建的那一刻拿不到编号。
    # 这两条路在"页面新建一场会话"上是两种交互，判据 MUST 出自 driver 自己。
    accepts_session_id: bool = False
    exception_handlers: list[ExceptionHandler] = field(default_factory=list)
    # 可选：直接从完成时的可见 pane 抽取本轮答案（pane, prompt）→ answer。
    # 给 claude 这类"固定底部输入框 + 答案在框上方渲染 + alt-screen 无 scrollback"
    # 的 TUI 用：通用的 pre/post delta 锚点模型对其失效。设置后 driver 跳过
    # delta+extract 路径，直接喂可见 pane。opencode/codex 不设，沿用 delta 路径。
    read_answer: Callable[[str, str], str] | None = None
    # 运行期遇到认证墙/权限门/澄清门时命中；driver 据此把本轮判为 needs_input。
    needs_input_signal: PaneMatcher | None = None
    # 可选：权威完成探针。给 claude 这类把结构化 transcript 写进 session JSONL 的
    # agent 用——从 JSONL 的 stop_reason 判「本轮是否真答完」+ 取最终文本，绕开读屏
    # 在多工具轮空窗帧的误判。入参是 session（探针自行定位/读取其 transcript），
    # 返回 CompletionVerdict；探针不可用（如 jsonl 尚未生成）时返回 None，driver
    # 当帧退回 pane done_signal。不设置时（opencode/codex）行为完全不变。
    completion_probe: Callable[[TmuxAgentSession], CompletionVerdict | None] | None = None
    # 可选：先开工门禁（#126）。当 completion_probe 返回 None 退回 done_signal 时，
    # 若本轮从未出现过开工迹象（忙碌屏或探针推进），不得立刻把停留的就绪屏误判成「答完」，
    # 须在有界观察窗（FRAGO_TURN_NO_WORK_GRACE_S，默认 180s）内继续等待，窗口用尽再降级收口。
    work_before_done: bool = False
    # 可选：清空输入框残留文本的自愈动作，返回"确已清空"与否。给 claude 这类
    # 懒重绘 TUI 用——清行键（C-u）立即清空缓冲区，但 pane 不重绘、仍显示旧文本，
    # "发键后读屏等空输入框"的通用验证注定失败，必须由 driver 自己用结构手段
    # （探针字符强制重绘）确认缓冲区状态。不设置时上层退回通用行为（Escape +
    # 轮询 ready_signal）。
    clear_input: Callable[[TmuxAgentSession], bool] | None = None
    # 可选：该会话记录的增量读取来源。``TranscriptStreamer`` 据此 tail 出逐块的
    # 文本/工具事件喂给 attached 流式（spec 20260607 Phase 6）。
    #
    # 这里原先是 ``transcript_path``（一个返回 jsonl 路径的函数），换掉是因为那个
    # 签名把"记录 = 一个文件 + 字节偏移"写进了共用契约。它只对 claude 成立：
    # opencode 把记录存进 SQLite，既没有单一文件也没有字节偏移。改成来源对象后，
    # 记录怎么存完全是 driver 自己的事（spec 20260725 Phase 2）。
    # 返回 None 表示该 agent 没有可读的记录来源，此时 attached 不做增量流式，
    # 本轮照常跑完。
    transcript_source: (
        Callable[[TmuxAgentSession], TranscriptSource | None] | None
    ) = None
    # 可选：该 agent 起会话时自己需要的基线环境变量（与 profile 无关）。
    # ``TmuxAgentSession.open()`` 把它并进 ``new-session -e``，**调用方传入的 env
    # 优先级更高、可覆盖同名键**。给 opencode 这类"没有等价启动开关、只能靠会话级
    # 配置声明权限放行"的 agent 用：claude 靠 ``--dangerously-skip-permissions``
    # 跳过权限确认，opencode 只能经 ``OPENCODE_CONFIG_CONTENT`` 声明，不放行的话
    # 无人值守时会卡在权限询问上永不返回。不设置时行为完全不变。
    session_env: Callable[[LaunchCtx], dict[str, str]] | None = None
    # 可选：把一条 API profile 翻成该 agent 能消费的环境变量。
    # claude 产出 ``ANTHROPIC_*``，opencode 产出 ``OPENCODE_CONFIG_CONTENT``。
    # profile 语义只有一份（见 configurator.resolve_auth_style），翻译落在 driver。
    # 不设置时上层保持原有行为，NEVER 因缺这个字段报错。
    profile_env: Callable[[APIProfile], dict[str, str]] | None = None
    # 可选：把一条 profile 写进该 agent **自己的常驻配置**——也就是"激活"。
    #
    # 与 ``profile_env`` 的区别是作用域，不是内容：``profile_env`` 只影响 frago 起的
    # 那一个 tmux 会话，人手敲命令起的会话完全不受影响；``profile_apply`` 改的是这个
    # agent 下次启动就会读到的那份配置，人自己起的会话同样生效。同一条 profile 事实，
    # 两处翻译 MUST 一致，否则"激活了"和"worker 跑的"是两个模型。
    #
    # 权限放行这类**只对无人值守成立**的设置 NEVER 进这里：那是 frago 替 worker 做的
    # 取舍，写进用户全局配置等于替他把权限确认永久关掉。
    profile_apply: Callable[[APIProfile], None] | None = None
    # 可选：撤销 ``profile_apply``——把该 agent 的常驻配置还原成 frago 接管前的样子。
    # 与 apply 成对出现：只实现一半，用户就只能激活不能取消，或取消后留下半份配置。
    profile_revert: Callable[[], None] | None = None
    # 可选：原生登录态下的日常模型写入/清除，仅更新 CLI 配置文件顶层 model 键，
    # 绝不写入第三方 provider / API Key / BASE_URL。
    native_model_apply: Callable[[str | None], None] | None = None
    # 可选：原生登录态下的可用模型列表动态拉取，返回 [{"id": ..., "label": ...}]，
    # 须内置超时保护与静态 known_models 兜底。
    list_native_models: Callable[[], list[dict[str, str]]] | None = None
    # 可选：只读探测 CLI 常驻配置文件当前的 model 值，供前端占位回显。
    read_native_model: Callable[[], str | None] | None = None
    # profile 里哪条协议通道是给这一家的。claude / opencode 说 Anthropic 协议，codex 只认
    # OpenAI Responses。一条 profile 能不能给这一家用，看它有没有这条通道——判据出自
    # driver，NEVER 在上层写 ``if agent == "codex"``。
    profile_protocol: str = "anthropic"
    # 可选：这一家自己下发的模型名单，给界面当候选。
    #
    # 只有"模型名单是这个 agent 自己的事"的那一类才填：名单由它自己的服务端下发，
    # frago 无从推断，不列出来的话人只能凭记忆手打型号。认 ANTHROPIC_MODEL
    # 的那几家不填——它们的模型跟着端点走，端点是谁的名单就是谁的。
    # 名单是候选不是白名单：界面照列，但手打一个不在名单里的照样递下去。
    known_models: tuple[str, ...] = ()
    # 可选：说明这个 agent 为什么接不了 frago 的 profile（没有 ``profile_apply`` 时）。
    # 给人看的一句话，UI 与 CLI 原样转述。空着的话用户只会看到一个禁用的复选框而不知
    # 道为什么——那比不列出它更让人困惑。
    profile_unsupported_reason: str | None = None
    # 可选：待输入状态专用读屏探针（pane_ansi -> bool | None）。
    # 显式挂入驱动契约，供上层解耦调用，无需外部硬编码 import claude。
    awaiting_input: Callable[[str], bool | None] | None = None
    # 可选：终端忙碌状态专用读屏探针（pane_plain -> bool）。
    # 显式挂入驱动契约，对齐本体 busy_probe 切面，消除服务层跨内核 if-else 硬编码。
    is_busy: Callable[[str], bool] | None = None
    # 可选：显式声明该驱动是否已具备原生持久化转录存储（如 Claude JSONL、Codex rollout、
    # OpenCode SQLite、AGY 原生转录）。留空时以 ``transcript_source is not None`` 为判据。
    # 具备原生转录的驱动由对应 syncer 统一同步到会话清单，外层禁止再写合成 ``tmux://``
    # 双轨目录，避免单次运行分裂出原始 sid 与规范编号两条记录。
    native_transcript: bool | None = None
    # 可选：Profile 配置激活模式显式声明（"file_and_env" | "env_only" | "session_env" | "native_flag" | "unsupported"）。
    profile_mode: str | None = None
    # 可选：单次 Hook 注入的内联上下文 Token 预算上限（codex 为 8000）。
    inline_context_budget_tokens: int | None = None
    # 可选：是否将工具调用前后的 Hook 上下文并入工具执行结果返回（codex 为 True）。
    merges_tool_context_into_result: bool = False
    # 可选：该内核原生的补丁类工具名元组，供钩子引擎拆解为文件级 Write/Edit 事件（codex 为 ("apply_patch",)）。
    patch_tool_names: tuple[str, ...] = ()
    # 可选：冷启动首句直传契约（零末端特判，驱动自声明确认窗/校验/特征词/兜底状态机）。
    cold_start_spec: ColdStartSpec | None = None
    # 可选：启动工作目录归一化/同目录锁定钩子（如 Codex rollout 原目录 realpath 锁定）。
    resolve_launch_cwd: Callable[[LaunchCtx], str] | None = None
    # 可选：启动前置就绪四档声明式契约（Tier A/B/C/D + 只读体检，对应本体 startup_readiness 切面）。
    startup_readiness: StartupReadinessSpec | None = None
    # 可选：外部显式注入的完整切面结构覆盖。
    facets_override: AgentDriverFacets | None = None

    @property
    def has_native_transcript(self) -> bool:
        """返回该驱动是否已具备原生持久化转录存储。"""
        if self.native_transcript is not None:
            return self.native_transcript
        return self.transcript_source is not None

    @property
    def supports_profile_apply(self) -> bool:
        """显式声明是否支持通过 profile_apply 激活全局配置。"""
        if self.profile_mode in ("unsupported", "native_kernel"):
            return False
        return self.profile_apply is not None

    def get_capability_level(self, facet: str) -> str:
        """查询此驱动在指定切面上的四级能力等级。"""
        from frago.ontology.projectors import get_agent_capability_level

        return get_agent_capability_level(self.agent_type, facet)

    @cached_property
    def facets(self) -> AgentDriverFacets:
        """返回本驱动结构化的八大正交能力切面视图（按实例缓存，避免热路径重复构造与查表）。"""
        if self.facets_override is not None:
            return self.facets_override

        resolved_profile_mode = self.profile_mode
        if resolved_profile_mode is None:
            if self.profile_apply is not None:
                resolved_profile_mode = "file_and_env"
            elif self.profile_env is not None or self.session_env is not None:
                resolved_profile_mode = "session_env"
            else:
                resolved_profile_mode = "unsupported"

        awaiting_level = self.get_capability_level("awaiting_input_probe")
        busy_level = self.get_capability_level("busy_probe")
        sub_level = self.get_capability_level("subscription_probe")
        readiness_level = self.get_capability_level("startup_readiness")

        return AgentDriverFacets(
            identity_probe=IdentityProbeFacet(
                agent_type=self.agent_type,
                display_name=self.display_name or self.agent_type,
                locate=self.locate,
                capability_level=self.get_capability_level("identity_probe"),
            ),
            lifecycle_action=LifecycleActionFacet(
                launch_command=self.launch_command,
                ready_signal=self.ready_signal,
                submit=self.submit,
                done_signal=self.done_signal,
                ready_signal_ansi=self.ready_signal_ansi,
                accepts_session_id=self.accepts_session_id,
                clear_input=self.clear_input,
                exception_handlers=list(self.exception_handlers),
                cold_start_prompt_delivery=self.get_capability_level("cold_start_prompt_delivery"),
                cold_start_spec=self.cold_start_spec,
                resolve_launch_cwd=self.resolve_launch_cwd,
                capability_level=self.get_capability_level("lifecycle_action"),
            ),
            transcript_sync=TranscriptSyncFacet(
                extract=self.extract,
                read_answer=self.read_answer,
                completion_probe=self.completion_probe,
                transcript_source=self.transcript_source,
                capability_level=self.get_capability_level("transcript_sync"),
            ),
            awaiting_input_probe=AwaitingInputProbeFacet(
                awaiting_input=self.awaiting_input,
                needs_input_signal=self.needs_input_signal,
                capability_level=awaiting_level,
                unsupported_reason=(
                    f"awaiting_input_probe_unsupported:{self.agent_type}"
                    if awaiting_level == "unsupported"
                    else None
                ),
            ),
            busy_probe=BusyProbeFacet(
                is_busy=self.is_busy,
                capability_level=busy_level,
                unsupported_reason=(
                    f"busy_probe_unsupported:{self.agent_type}"
                    if busy_level == "unsupported"
                    else None
                ),
            ),
            context_watermark=ContextWatermarkFacet(
                known_models=self.known_models,
                capability_level=self.get_capability_level("context_watermark"),
                probe_watermark=_bind_context_watermark_probe(self.agent_type),
            ),
            hook_injection=HookInjectionFacet(
                profile_mode=resolved_profile_mode,
                profile_protocol=self.profile_protocol,
                session_env=self.session_env,
                profile_env=self.profile_env,
                profile_apply=self.profile_apply,
                profile_revert=self.profile_revert,
                profile_unsupported_reason=self.profile_unsupported_reason,
                inline_context_budget_tokens=self.inline_context_budget_tokens,
                merges_tool_context_into_result=self.merges_tool_context_into_result,
                patch_tool_names=self.patch_tool_names,
                capability_level=self.get_capability_level("hook_injection"),
            ),
            subscription_probe=SubscriptionProbeFacet(
                capability_level=sub_level,
                unsupported_reason=(
                    f"subscription_probe_unsupported:{self.agent_type}"
                    if sub_level == "unsupported"
                    else None
                ),
            ),
            startup_readiness=StartupReadinessFacet(
                spec=self.startup_readiness,
                capability_level=readiness_level,
                unsupported_reason=(
                    f"startup_readiness_unsupported:{self.agent_type}"
                    if readiness_level == "unsupported"
                    else None
                ),
            ),
        )

    def get_facet(self, name: str) -> Any:
        """获取指定切面实例。"""
        return self.facets.get_facet(name)

    def to_ontology_kernel_dict(self) -> dict[str, Any]:
        """将驱动契约导出为本体层 AgentKernel 投影标准字典。"""
        from frago.ontology.projectors import get_agent_kernel_metadata

        meta = get_agent_kernel_metadata(self.agent_type)
        return {
            "name": self.agent_type,
            "display_name": self.display_name or meta.get("display_name", self.agent_type),
            "execution_mode": meta.get("execution_mode", "tmux_tui"),
            "runs_in_tmux": meta.get("runs_in_tmux", True),
            "supports_resume": meta.get("supports_resume", True),
            "supports_branch": meta.get("supports_branch", False),
            "supports_for_you": meta.get("supports_for_you", True),
            "supports_native_login": meta.get("supports_native_login", False),
            "native_model_injection": meta.get("native_model_injection", "none"),
            "capability_tier": meta.get("capability_tier", "tier2"),
            "profile_mode": self.facets.hook_injection.profile_mode,
            "cold_start_prompt_delivery_note": meta.get("cold_start_prompt_delivery_note", ""),
            "capabilities": dict(meta.get("capabilities", {})),
        }


def runs_on_kernel(agent_type: str) -> bool:
    """这一家跑在 frago 自己的内核里吗（而不是外部 tmux TUI 驱动）。

    委托给本体元数据协议（``profile_mode == 'native_kernel'`` 或 ``execution_mode``
    属于内置内核形态），与 ``TmuxCoreProcess`` 面板承载实况完全兼容。
    """
    from frago.ontology.projectors import get_agent_kernel_metadata

    meta = get_agent_kernel_metadata(agent_type)
    return (
        meta.get("execution_mode") in ("headless_kernel", "tmux_kernel_host")
        or meta.get("profile_mode") == "native_kernel"
    )


def listed_session_id(agent_type: str, session_id: str, *, native_session_id: bool) -> str | None:
    """这场会话在清单上那一行的编号；**起会话那一刻还认不出的那几家返回 None**。

    与 :func:`runs_on_kernel` 一样，判据只此一处——起会话时要往环境里声明"我是哪一场"
    （见 :mod:`frago.agent_driver.tmux_session`），认清单上的编号要问的也是这里。

    - 内核那一场：编号是 frago 现发的（``core_`` 前缀），落盘的就是它。
    - claude：编号由 frago 的编号派生而来，规则问 claude 自己那一份（NEVER 在这里抄）。
    - **codex / opencode / agy：新建时（``native_session_id=False``）给的是 frago 自己的临时把手，
      它们的真实编号要等会话跑起来之后才由 CLI 自己分配并认领得到**（认领在各家 driver 里，
      ``agy`` 在自身工具环境内也会自动注入 ``ANTIGRAVITY_CONVERSATION_ID``）。这一刻答不出一个
      清单上真有的编号，所以返回 None——宁可什么都不声明，也不能声明一个清单里查不到的编号：
      否则 ``agy`` 的 ``SessionStart`` hook 会把临时把手误认成派活的父会话，或者让子会话挂到
      一个不存在的父亲名下。``agy`` 续接已有会话（``native_session_id=True``）时传入的已是
      清单上的真实 ``conversationId``，直接返回。
    """
    if runs_on_kernel(agent_type):
        return session_id
    if agent_type == "claude":
        from frago.agent_driver.drivers.claude import session_id_for

        return session_id_for(session_id, native=native_session_id)
    if agent_type == "agy":
        return session_id if native_session_id else None
    return None


def resolve_canonical_session_id(
    agent_type: str,
    session_id: str,
    *,
    native_session_id: bool = False,
    claimed_session_id: str | None = None,
) -> str:
    """解析面向本体账本、调度历史与会话清单的唯一规范会话编号（canonical session id）。

    优先级：
    1. 驱动运行期显式认领到的原生编号 ``claimed_session_id``（如 codex / opencode / agy
       启动后由 CLI 分配并被 driver 认领的编号）；
    2. ``listed_session_id(agent_type, session_id, native_session_id=native_session_id)``
       的确定性换算结果（如 claude 的 ``uuid5`` 派生编号，或内置内核的 ``core_`` 编号）；
    3. 尚无更具体换算规则时退回传入的 ``session_id``。
    """
    if claimed_session_id and claimed_session_id.strip():
        return claimed_session_id.strip()
    listed = listed_session_id(agent_type, session_id, native_session_id=native_session_id)
    if listed:
        return listed
    return session_id


def has_native_transcript(agent_type: str) -> bool:
    """判断 ``agent_type`` 是否已有原生持久化转录存储。

    - 内置内核（``runs_on_kernel``）由内核自身直写会话存储，视为具备原生转录；
    - 外部驱动查询已注册 ``AgentDriver.has_native_transcript``；
    - 未注册驱动返回 ``False``（由外层在必要时走单轨落盘）。
    """
    if runs_on_kernel(agent_type):
        return True
    from frago.ontology.runtime import is_kernel_disabled

    if is_kernel_disabled(agent_type):
        return True
    try:
        return load_driver(agent_type).has_native_transcript
    except KeyError:
        return False


_REGISTRY: dict[str, AgentDriver] = {}


def register_driver(driver: AgentDriver) -> None:
    """注册一个 driver；重复注册同 agent_type 覆盖旧值。代码层临时禁用的内核自动忽略。"""
    from frago.ontology.runtime import is_kernel_disabled

    if is_kernel_disabled(driver.agent_type):
        return
    _REGISTRY[driver.agent_type] = driver


def registered_drivers() -> dict[str, AgentDriver]:
    """已注册的全部活跃 driver（agent_type → driver）的快照。

    "本机支持哪几家"只有这一份判据。上层要列客户端时照着它遍历，NEVER 另写一张
    名单——两张名单迟早各走各的，那时新接的一家在界面上根本不出现，而接它的人
    在 driver 侧看不出少了什么。代码层临时禁用的内核在此统一过滤。
    """
    import frago.agent_driver.drivers  # noqa: F401 — 触发各 driver 自注册
    from frago.ontology.runtime import is_kernel_disabled

    return {k: v for k, v in _REGISTRY.items() if not is_kernel_disabled(k)}


def load_driver(agent_type: str) -> AgentDriver:
    """按 agent key 加载 driver；代码层临时禁用或未注册均抛 KeyError。"""
    from frago.ontology.runtime import is_kernel_disabled

    if is_kernel_disabled(agent_type):
        raise KeyError(f"agent_type={agent_type!r} is temporarily disabled")

    # 延迟导入触发各 driver 模块自注册，避免循环依赖。
    import frago.agent_driver.drivers  # noqa: F401

    try:
        return _REGISTRY[agent_type]
    except KeyError as exc:
        active = registered_drivers()
        known = ", ".join(sorted(active)) or "<none>"
        raise KeyError(
            f"no driver registered for agent_type={agent_type!r} (known: {known})"
        ) from exc
