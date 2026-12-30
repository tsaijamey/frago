"""
Data Model Definitions

Contains all Pydantic models used by frago init command:
- Config: Persistent configuration
- APIEndpoint: Custom API endpoint configuration
- TemporaryState: Ctrl+C recovery state
- InstallationStep: Installation step state machine
- DependencyCheckResult: Dependency check result
- ResourceType: Resource type enumeration
- InstallResult: Resource installation result
- ResourceStatus: Resource installation status
"""

from datetime import datetime, timedelta
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator


def known_agent_cores() -> set[str]:
    """合法的活跃内核取值，与本体 ``active_agent_kernels()`` 及 ``session.models`` 对齐。

    自动排除代码层临时禁用的内核（如 ``claude``）及保留占位符（``cursor``/``cline``）。
    HTTP 写接口、可用性字典与 CLI 写入闸从这里取，NEVER 各写一张白名单。
    """
    from frago.ontology.runtime import is_kernel_disabled
    from frago.session.models import DESERIALIZABLE_AGENT_TYPES

    return {t.value for t in DESERIALIZABLE_AGENT_TYPES if not is_kernel_disabled(t.value)}


def known_deserializable_agent_cores() -> set[str]:
    """反序列化读取存量配置时宽容允许的内核集合（活跃内核 ∪ 代码层临时禁用内核）。

    保障老用户 `~/.frago/config.json` 中历史落盘的已禁用内核（如 ``"claude"``）
    在 `load_config()` 时绝不抛 `ValidationError` 或触发损坏备份清空，交由运行期做优雅回退。
    """
    from frago.ontology.runtime import DISABLED_AGENT_KERNELS

    return known_agent_cores() | set(DISABLED_AGENT_KERNELS)


def follow_main_sentinel() -> str:
    """worker 槽位里表示「跟随默认主 Agent」的那个取值。

    取自本体层那一份常量（`frago.ontology.runtime.FOLLOW_MAIN_SENTINEL`），
    NEVER 在这里另写一个字面量：本体与配置各写一遍，改名的人只会改到其中一处。
    """
    from frago.ontology.runtime import FOLLOW_MAIN_SENTINEL

    return FOLLOW_MAIN_SENTINEL


class APIEndpoint(BaseModel):
    """API endpoint configuration (nested in Config)"""

    type: Literal["deepseek", "aliyun", "kimi", "minimax", "custom"]
    url: str | None = None
    api_key: str
    # Model configuration (optional, uses preset defaults if not specified)
    default_model: str | None = None  # Maps to ANTHROPIC_MODEL
    sonnet_model: str | None = None  # Maps to ANTHROPIC_DEFAULT_SONNET_MODEL
    haiku_model: str | None = None  # Maps to ANTHROPIC_DEFAULT_HAIKU_MODEL

    @model_validator(mode="after")
    def validate_url_for_custom(self) -> "APIEndpoint":
        """Validate URL requirement (custom type must provide URL)"""
        if self.type == "custom" and not self.url:
            raise ValueError("Custom endpoint requires URL")
        return self


class ChannelSessionBinding(BaseModel):
    """Per-conversation / per-chat / per-sender routing binding for a channel."""

    match_conv_key: str | None = None
    match_chat_id: str | None = None
    match_sender_id: str | None = None
    employee_id: str | None = None
    agent_kernel: str | None = None
    profile_id: str | None = None
    cwd: str | None = None
    enabled: bool = True

    @field_validator(
        "match_conv_key",
        "match_chat_id",
        "match_sender_id",
        "employee_id",
        "agent_kernel",
        "profile_id",
        "cwd",
        mode="before",
    )
    @classmethod
    def _strip_optional_str(cls, v: object) -> str | None:
        if v is None:
            return None
        s = str(v).strip()
        return s or None

    @field_validator("agent_kernel")
    @classmethod
    def _valid_kernel(cls, v: str | None) -> str | None:
        if v is None:
            return None
        allowed = known_deserializable_agent_cores()
        if v not in allowed:
            raise ValueError(
                f"Unknown agent_kernel {v!r}; expected one of {sorted(known_agent_cores())}"
            )
        return v

    @model_validator(mode="after")
    def _require_match_target(self) -> "ChannelSessionBinding":
        if not any((self.match_conv_key, self.match_chat_id, self.match_sender_id)):
            raise ValueError(
                "Binding must specify at least one of match_conv_key, match_chat_id, match_sender_id"
            )
        return self


class TaskIngestionChannel(BaseModel):
    """One declared ingestion channel. Field names match ingestion/scheduler.py
    `ChannelConfig` so `ChannelConfig(**channel.model_dump())` works."""

    name: str
    poll_recipe: str
    notify_recipe: str
    poll_interval_seconds: int = 120
    poll_timeout_seconds: int = 20
    # "poll" = periodic invocation returning a batch; "stream" = long-lived
    # subprocess emitting one JSON event per stdout line. See
    # server/services/ingestion/scheduler.py for the full contract.
    mode: Literal["poll", "stream"] = "poll"
    enabled: bool = True
    default_employee_id: str | None = None
    default_agent_kernel: str | None = None
    default_profile_id: str | None = None
    secret_profile: str | None = None
    tenant_trust_tier: Literal["unclassified", "owner_internal", "external_client"] = "unclassified"
    tenant_label: str | None = None
    reply_style: Literal["card", "chat"] | None = None
    bindings: list[ChannelSessionBinding] = Field(default_factory=list)

    @field_validator(
        "default_employee_id",
        "default_agent_kernel",
        "default_profile_id",
        "secret_profile",
        "tenant_label",
        mode="before",
    )
    @classmethod
    def _strip_optional_defaults(cls, v: object) -> str | None:
        if v is None:
            return None
        s = str(v).strip()
        return s or None

    @field_validator("tenant_trust_tier", mode="before")
    @classmethod
    def _normalize_trust_tier(cls, v: object) -> str:
        if v is None:
            return "unclassified"
        s = str(v).strip().lower()
        return s or "unclassified"

    @field_validator("reply_style", mode="before")
    @classmethod
    def _normalize_reply_style(cls, v: object) -> str | None:
        if v is None:
            return None
        s = str(v).strip().lower()
        if not s or s == "auto":
            return None
        return s

    @field_validator("default_agent_kernel")
    @classmethod
    def _valid_default_kernel(cls, v: str | None) -> str | None:
        if v is None:
            return None
        allowed = known_deserializable_agent_cores()
        if v not in allowed:
            raise ValueError(
                f"Unknown default_agent_kernel {v!r}; expected one of {sorted(known_agent_cores())}"
            )
        return v

    @field_validator("name")
    @classmethod
    def _name_non_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Channel name cannot be empty")
        return v.strip()

    @field_validator("poll_recipe", "notify_recipe")
    @classmethod
    def _recipe_non_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Recipe name cannot be empty")
        return v.strip()

    @field_validator("poll_interval_seconds", "poll_timeout_seconds")
    @classmethod
    def _positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("Interval/timeout must be positive")
        return v


class TaskIngestionConfig(BaseModel):
    """Container for task ingestion configuration.

    Nested under `Config.task_ingestion`. Persists to config.json with the
    layout `{enabled: bool, channels: [TaskIngestionChannel, ...]}`, which
    matches what `server/app.py:_start_ingestion_scheduler` and
    `cli/reply_command.py` have always read by hand.
    """

    enabled: bool = False
    channels: list[TaskIngestionChannel] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_names(self) -> "TaskIngestionConfig":
        names = [c.name for c in self.channels]
        if len(names) != len(set(names)):
            raise ValueError("Channel names must be unique")
        return self


class WebuiSessionsConfig(BaseModel):
    """WebUI 与承载全域生命周期参数，持久化在 ~/.frago/config.json -> webui_sessions。

    server 启动时若缺失，config_manager 补默认值后回写（缺省自愈）。
    spec 20260625-webui-session-lifecycle-mediator。
    """

    # 同时常驻的 tmux claude 会话上限（LRU 数量闸），由 UI runner 注入 WarmSessionPool。
    max_resident: int = 10
    # 自最后一个终结 stop_reason 起、超过即关 tmux 的空闲秒数（Phase 2 用，默认 30min）。
    idle_timeout_secs: int = 1800
    # 会话清点浮窗里「闲了多久算该清」的筛选门槛，单位小时。**与上面那条互不相干**：
    # idle_timeout_secs 是后台自动杀会话的线，动它会改掉无人值守时的行为；这一条只是
    # 人手动清理时清单默认勾选谁，改它不会让任何会话自己消失。
    cleanup_idle_hours: float = 1.0
    # 首次观测池外会话的安全冷却宽限期（秒），默认 120 秒，防止重启瞬间误杀
    observed_cooling_grace_secs: int = 120
    # 一次性后台 Worker 交卷送达后的静默冷却回收阈值（秒），默认 300 秒（5分钟）
    worker_idle_timeout_secs: int = 300
    # 是否启用全域承载自动回收（覆盖池外及重启遗留会话），默认 True（开箱即用）
    global_reclaim_enabled: bool = True
    # Class B 真死锁（无活跃子进程、终端窗格冻结）兜底告警与收口的静默宽限期（秒），默认 1800 秒
    wedged_grace_secs: int = 1800
    # 确认真死锁前连续观测到终端窗格文本哈希不变的最少巡检次数，默认 3 次
    wedged_min_unchanged_scans: int = 3
    # 卡死取证现场（frago-wedged-*）最长保留时长（秒），默认 86400 秒（24 小时）；<=0 表示不自动清理
    wedged_forensic_ttl_secs: int = 86400


class HookReviewConfig(BaseModel):
    """LightAgent 这一层的开关（config.json -> hook_review）。

    这一层是 frago-core 在每次 UserPromptSubmit 时把最近几轮会话交给便宜模型、
    换回一句注入提示。它原本只能靠环境变量 `FRAGO_REVIEW=off` 关掉，而那条说明
    只存在于 `frago-core --help` 里——等于开关有了、说明书锁在没人会开的抽屉。
    开关因此搬到用户看得见、改得动的地方。

    段缺失 = 开（见 frago-core review.rs `enabled_in`）：已经配好模型的用户
    理应享有他为之配置的那一层，不该因为升级前没有这个字段而被静默关掉。
    所以 Config.hook_review 默认 None，只有用户真的拨过开关才落盘。
    """

    enabled: bool = True


DecisionWireMode = Literal["ollama", "decisions"]


class DecisionModelConfig(BaseModel):
    """决策模型配置（config.json -> decision_model）。

    不内置固定服务商或模型预设清单，由用户自定义填写：
    - ``ollama``：Ollama `/api/generate` 请求方式（`raw: true` + `logprobs: true`）。
    - ``decisions``：HTTP 结构化决策端点请求方式（`POST` JSON `{model, state, questions, images?, temperature?}` -> `{answers}`）。
    """

    model_config = ConfigDict(extra="allow")

    enabled: bool = True
    wire: DecisionWireMode = "decisions"
    url: str | None = None
    model: str = ""
    api_key: str = ""
    temperature: float | None = None

    @field_validator("url")
    @classmethod
    def _strip_url(cls, v: str | None) -> str | None:
        if v is None:
            return None
        stripped = v.strip()
        return stripped or None

    @field_validator("model")
    @classmethod
    def _strip_model(cls, v: str) -> str:
        return v.strip()



class DaemonItem(BaseModel):
    """One declared recipe daemon（config.json -> daemons.items[]）。

    字段与 cli/daemon_commands.py 的 raw JSON 写入、server/services/daemon_service.py
    的读取保持一致；restart_policy 等可选覆盖项经 extra 透传，不在此穷举。
    """

    model_config = ConfigDict(extra="allow")

    recipe: str
    enabled: bool = True


class DaemonsConfig(BaseModel):
    """Supervised recipe daemons（config.json -> daemons）。"""

    model_config = ConfigDict(extra="allow")

    enabled: bool = False
    items: list[DaemonItem] = Field(default_factory=list)


NarrationMode = Literal["broadcast", "mute_audio", "silent"]
DESKTOP_NARRATION_MODES: tuple[str, ...] = ("broadcast", "mute_audio", "silent")

DesktopResolution = Literal["1920×1080", "1440×900", "1280×720"]
DESKTOP_RESOLUTIONS: tuple[str, ...] = ("1920×1080", "1440×900", "1280×720")

DesktopFps = Literal[15, 30, 60]
DESKTOP_FPS_VALUES: tuple[int, ...] = (15, 30, 60)


class DecisionAutoSelectConfig(BaseModel):
    """全局默认决策倒计时自动选偏好（~/.frago/config.json -> decision_auto_select）。

    零先验默认关闭（enabled=False），默认倒计时 180 秒（合法范围 30–3600 秒，受本体
    DecisionInboxItem.auto_select_policy 约束）。仅当显式开启或单卡显式传入
    --auto-select-after 且存在可见倒计时渲染表面时才允许布防自动选。
    """

    model_config = ConfigDict(extra="allow")

    enabled: bool = False
    default_seconds: int = 180

    @field_validator("default_seconds")
    @classmethod
    def _validate_default_seconds(cls, v: int) -> int:
        if isinstance(v, bool) or not (30 <= int(v) <= 3600):
            raise ValueError(
                f"Invalid decision_auto_select.default_seconds {v!r}; expected integer in 30..3600"
            )
        return int(v)


class DesktopConfig(BaseModel):
    """虚拟桌面（Agent OS）设备级运行配置（~/.frago/config.json -> desktop）。

    operator_agent 为 None 时表示跟随全局默认主操作员（绝不复制主操作员副本，
    避免全局主操作员切换后桌面配置漂移）。
    """

    model_config = ConfigDict(extra="allow")

    narration_mode: NarrationMode = "broadcast"
    continuous_listening: bool = False
    resolution: DesktopResolution = "1920×1080"
    fps: DesktopFps = 30
    operator_agent: str | None = None

    @field_validator("resolution", mode="before")
    @classmethod
    def _normalize_resolution(cls, v: object) -> object:
        if isinstance(v, str):
            clean = v.strip().replace("x", "×").replace("X", "×").replace(" ", "")
            return clean
        return v

    @field_validator("fps", mode="before")
    @classmethod
    def _normalize_fps(cls, v: object) -> object:
        if isinstance(v, bool):
            raise ValueError(f"Invalid desktop fps {v!r}; expected one of {DESKTOP_FPS_VALUES}")
        if isinstance(v, str):
            clean = v.strip().lower().removesuffix("fps").strip()
            if clean.isdigit():
                return int(clean)
            raise ValueError(f"Invalid desktop fps {v!r}; expected one of {DESKTOP_FPS_VALUES}")
        return v

    @field_validator("operator_agent", mode="before")
    @classmethod
    def _normalize_operator_agent(cls, v: object) -> str | None:
        if v is None:
            return None
        clean = str(v).strip().lower()
        if not clean or clean in ("follow", follow_main_sentinel()):
            return None
        allowed = known_deserializable_agent_cores()
        if clean not in allowed:
            raise ValueError(
                f"Unknown desktop operator_agent {v!r}; expected None/follow or one of {sorted(known_agent_cores())}"
            )
        return clean


class Config(BaseModel):
    """Frago configuration entity (persisted to ~/.frago/config.json)

    extra="allow"：config.json 是多方共写的文件（daemon_commands 等以 raw JSON
    直写自己的段），本模型不认识的键 MUST 原样透传——否则任何
    load_config→save_config round-trip 都会静默吃掉别人的段（20260704 曾因此
    丢过 daemons 段，桌宠守护随重启消失）。
    """

    model_config = ConfigDict(extra="allow")

    _from_corrupted_read: bool = PrivateAttr(default=False)

    schema_version: str = "1.0"

    # Dependency information
    node_version: str | None = None
    node_path: str | None = None
    npm_version: str | None = None
    claude_code_version: str | None = None
    claude_code_path: str | None = None

    # Authentication configuration (mutually exclusive)
    auth_method: Literal["official", "custom"] = "official"
    api_endpoint: APIEndpoint | None = None

    # 默认内核：不显式指定时用哪个 cli-agent 驱动会话。WebUI 向导写它，
    # `frago agent --agent-type` 的缺省值读它（spec 20260725-opencode-core-support
    # Phase 5）。
    #
    # **缺省是 CoreAgent（自带的那个内核），不是某一家 CLI。** 原先缺省 claude，理由是
    # 「老用户升级后行为不变」——服务的是已经装了 claude 的老用户，却把「一条 CLI 都没装」
    # 的新用户挡在门外：那种机器上每一次不点名内核的 `frago agent` 都在启动时失败。
    # 而 frago 自带的内核（`~/.frago/bin/frago-core`，`frago init` 就装好）不需要任何
    # 第三方 CLI，只差一条模型连接。缺省指向自带的那个，产品才不依赖用户另装什么
    # （2026-10-09，按产品取向改）。
    agent_core: str = "coreagent"

    # 默认主 Agent：人类主控的新建会话（WebUI 新建会话、员工启动、结对、虚拟桌面
    # 导演 Agent、CLI 交互会话）默认启动哪一家内核。
    #
    # 与 `agent_core` 是同一件事的两个名字。`agent_core` 是旧名；2026-12-01 起主会话
    # 与 Worker 拆成两个独立槽位，主槽位正名为 `main_agent_kernel`。读写策略写死在
    # 下面那个 model_validator 里：读时 `main_agent_kernel` 缺失就取 `agent_core`
    # （老 config.json 只有后者），写时两个字段一起落盘并保持一致——让还没升级的
    # 读者看到的值不发生漂移，是「向后兼容」这句话的全部内容。
    main_agent_kernel: str | None = None

    # 默认 Worker：后台派活（`frago agent` 派发、服务端 API 派发、命令类定时任务中
    # 未显式指定内核的派发）默认启动哪一家。
    #
    # None / "" / "follow_main" 三者同义，都是「跟随默认主 Agent」。**跟随不落第二份
    # 值**：把主槽位的值复制一份存这里，会造出两个会各自漂移的真源——用户在设置里换
    # 了主 Agent，Worker 槽位还留着他上次看到的那一家。
    worker_agent_kernel: str | None = None

    # Optional features
    ccr_enabled: bool = False
    ccr_config_path: str | None = None

    # Workspace resource management
    workspace_scan_roots: list[str] = Field(default_factory=list)  # e.g. ["~/repos/", "~/work/"]
    workspace_exclude_patterns: list[str] = Field(
        default_factory=lambda: ["node_modules", ".venv", "__pycache__", ".git"]
    )

    # Community recipe repository.
    # Recipes moved out of the frago repo into their own; a config.json written
    # before that still names "tsaijamey/frago", which no longer has a recipes
    # directory. RecipeInstaller treats that legacy value as unset rather than
    # letting search silently return nothing — see recipes/installer.py.
    community_repo: str = "tsaijamey/frago-recipe-community"

    # DEPRECATED (spec 20260422-init-flow-modernization): init no longer
    # bundles or installs official commands/skills/recipes. Fields kept so
    # older config.json files continue to deserialize; values are unread.
    official_resource_sync_enabled: bool = False
    official_resource_last_sync: datetime | None = None
    official_resource_last_commit: str | None = None
    resources_installed: bool = False
    resources_version: str | None = None
    last_resource_update: datetime | None = None

    # Task ingestion configuration (spec 20260422-channel-config-ui)
    task_ingestion: TaskIngestionConfig = Field(default_factory=TaskIngestionConfig)

    # Primary Agent configuration
    primary_agent: dict = Field(default_factory=dict)

    # WebUI 会话集群生命周期配置 (spec 20260625-webui-session-lifecycle-mediator)
    webui_sessions: WebuiSessionsConfig = Field(default_factory=WebuiSessionsConfig)

    # LightAgent 这一层开关。缺省 None = 段不存在 = 开（引擎侧同解，见
    # HookReviewConfig 的注释）。NEVER 改成 default_factory —— 那会让每次
    # save_config 都给没碰过开关的用户凭空写一段。
    hook_review: HookReviewConfig | None = None

    # 决策模型配置（config.json -> decision_model）。缺省 None = 未配置。
    decision_model: DecisionModelConfig | None = None

    # Supervised recipe daemons。声明由 `frago daemon enable`（raw JSON 直写）
    # 维护；此处建模使 save_config round-trip 类型化保留该段。缺省 None = 段
    # 不存在，与"空声明"（enabled=false, items=[]）区分。
    daemons: DaemonsConfig | None = None

    # 虚拟桌面（Agent OS）设备级运行配置（含三态播报模式 broadcast / mute_audio / silent）
    desktop: DesktopConfig = Field(default_factory=DesktopConfig)

    # 决策卡全局默认倒计时自动选偏好（config.json -> decision_auto_select）。缺省 None = 关闭。
    decision_auto_select: DecisionAutoSelectConfig | None = None

    # Metadata
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)
    init_completed: bool = False

    @field_validator("agent_core")
    @classmethod
    def _known_agent_core(cls, v: str) -> str:
        """反序列化允许存量已禁用内核（防损坏清空），写入闸仍由 known_agent_cores() 拦截。"""
        allowed = known_deserializable_agent_cores()
        if v not in allowed:
            raise ValueError(
                f"Unknown agent core {v!r}; expected one of {sorted(known_agent_cores())}"
            )
        return v

    @field_validator("main_agent_kernel")
    @classmethod
    def _known_main_agent_kernel(cls, v: str | None) -> str | None:
        """主槽位反序列化宽容读入存量已禁用内核；写入闸仍拦截。"""
        if v is None:
            return None
        cleaned = str(v).strip()
        if not cleaned:
            return None
        allowed = known_deserializable_agent_cores()
        if cleaned not in allowed:
            raise ValueError(
                f"Unknown main_agent_kernel {cleaned!r}; expected one of {sorted(known_agent_cores())}"
            )
        return cleaned

    @field_validator("worker_agent_kernel")
    @classmethod
    def _known_worker_agent_kernel(cls, v: str | None) -> str | None:
        """Worker 槽位要么是「跟随」（归一成 None），要么是白名单里的一家（反序列化宽容读入存量已禁用内核）。"""
        if v is None:
            return None
        cleaned = str(v).strip().lower()
        if not cleaned or cleaned == follow_main_sentinel():
            return None
        allowed = known_deserializable_agent_cores()
        if cleaned not in allowed:
            raise ValueError(
                f"Unknown worker_agent_kernel {cleaned!r}; expected one of "
                f"{sorted(known_agent_cores())}, or {follow_main_sentinel()!r} to follow the main Agent"
            )
        return cleaned

    @model_validator(mode="after")
    def _sync_role_kernel_defaults(self) -> "Config":
        """让 `agent_core` 与 `main_agent_kernel` 始终说同一件事。

        两个方向都要管：
        - 只有旧字段（老 config.json、或还没升级的写入方）：主槽位取旧字段的值；
        - 只有新字段：旧字段跟着新字段走。

        谁优先是明确的——**新字段是正名**，旧字段是它的别名。反过来会让一个
        显式设过 `main_agent_kernel` 的配置被历史遗留的 `agent_core` 顶掉。
        """
        if not self.main_agent_kernel:
            self.main_agent_kernel = self.agent_core
        else:
            self.agent_core = self.main_agent_kernel
        return self

    def __setattr__(self, name: str, value: object) -> None:
        """构造之后的赋值也保持两个名字一致。

        构造期走 model_validator（上面那个），**赋值期走这里**。少一半的话，
        一次 `config.agent_core = x; save_config(config)` 会落下一个自相矛盾的
        文件（旧名改了、新名还是老值），而重载按「新名优先」解——人看到的是
        自己的修改被悄悄吃掉了，且没有任何一处报错。
        """
        super().__setattr__(name, value)
        if name == "agent_core":
            super().__setattr__("main_agent_kernel", value)
        elif name == "main_agent_kernel":
            super().__setattr__("agent_core", value or self.agent_core)

    @model_validator(mode="after")
    def validate_auth_consistency(self) -> "Config":
        """Validate authentication configuration consistency

        Rules:
        - official mode cannot have api_endpoint in config.json
        - custom mode does not require api_endpoint (API config stored in ~/.claude/settings.json)
        """
        if self.auth_method == "official" and self.api_endpoint:
            raise ValueError("Official auth cannot have api_endpoint")
        # Note: custom mode no longer requires api_endpoint since it's stored in settings.json
        return self


class TemporaryState(BaseModel):
    """Temporary state (for Ctrl+C recovery, saved to ~/.frago/.init_state.json)"""

    completed_steps: list[str] = Field(default_factory=list)
    current_step: str | None = None
    interrupted_at: datetime = Field(default_factory=datetime.now)
    recoverable: bool = True

    def is_expired(self, days: int = 7) -> bool:
        """Check if expired (default 7 days)"""
        return datetime.now() - self.interrupted_at > timedelta(days=days)

    def add_step(self, step: str) -> None:
        """Record completed step"""
        if step not in self.completed_steps:
            self.completed_steps.append(step)

    def set_current_step(self, step: str) -> None:
        """Set current step"""
        self.current_step = step

    def is_step_completed(self, step: str) -> bool:
        """Check if step is completed"""
        return step in self.completed_steps


class StepStatus(str, Enum):
    """Installation step status enumeration"""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"


class InstallationStep(BaseModel):
    """Installation step state machine"""

    name: str
    status: StepStatus = StepStatus.PENDING
    started_at: datetime | None = None
    completed_at: datetime | None = None
    error_message: str | None = None
    error_code: int | None = None

    def start(self) -> None:
        """Mark step as started"""
        self.status = StepStatus.IN_PROGRESS
        self.started_at = datetime.now()

    def complete(self) -> None:
        """Mark step as completed successfully"""
        self.status = StepStatus.COMPLETED
        self.completed_at = datetime.now()

    def fail(self, error: str, code: int) -> None:
        """Mark step as failed"""
        self.status = StepStatus.FAILED
        self.completed_at = datetime.now()
        self.error_message = error
        self.error_code = code

    def skip(self) -> None:
        """Mark step as skipped"""
        self.status = StepStatus.SKIPPED
        self.completed_at = datetime.now()


class DependencyCheckResult(BaseModel):
    """Dependency check result (for parallel checking)"""

    name: str
    installed: bool = False
    version: str | None = None
    path: str | None = None
    version_sufficient: bool = False
    required_version: str
    error: str | None = None
    optional: bool = False
    """Nothing frago does is blocked by this being absent.

    Node.js is the case this exists for. It used to be checked as a hard
    requirement, on the assumption that the agent CLIs arrive through npm. They
    no longer do: Claude Code ships a native installer (its binary lands in
    ``~/.local/share/claude/versions/``), and opencode and codex are native
    binaries from Homebrew. On a machine running all three, npm's global list
    contains none of them. So a missing Node stopped meaning "frago cannot
    work" and started meaning "one of several install routes is unavailable" —
    and reporting that as a failed requirement sent people installing something
    they did not need.
    """

    def needs_install(self) -> bool:
        """Whether installation is needed.

        Always False for an optional dependency: callers use this to decide what
        to install and what to block on, and an optional dependency is neither.
        """
        if self.optional:
            return False
        return not self.installed or not self.version_sufficient

    def display_status(self) -> str:
        """Generate display status"""
        if not self.installed:
            if self.optional:
                return f"[--] {self.name}: Not installed (optional)"
            return f"[X] {self.name}: Not installed"
        elif not self.version_sufficient:
            if self.optional:
                return f"[--] {self.name}: {self.version} (optional, below {self.required_version})"
            return f"[!]  {self.name}: Insufficient version (current {self.version}, requires {self.required_version})"
        else:
            return f"[OK] {self.name}: {self.version}"


class ResourceType(str, Enum):
    """Resource type enumeration"""

    COMMAND = "command"  # Claude Code slash command
    SKILL = "skill"  # Claude Code skill
    RECIPE = "recipe"  # Example recipe


class InstallResult(BaseModel):
    """Resource installation operation result"""

    resource_type: ResourceType
    installed: list[str] = Field(default_factory=list)  # List of installed file paths
    skipped: list[str] = Field(default_factory=list)  # List of skipped file paths (already exists)
    backed_up: list[str] = Field(default_factory=list)  # List of backed up file paths
    errors: list[str] = Field(default_factory=list)  # List of error messages

    @property
    def success(self) -> bool:
        """Whether all operations succeeded (no errors)"""
        return len(self.errors) == 0

    @property
    def total_count(self) -> int:
        """Total number of processed files"""
        return len(self.installed) + len(self.skipped)


class ResourceStatus(BaseModel):
    """Resource installation status (for --status display)"""

    commands: InstallResult | None = None
    skills: InstallResult | None = None
    recipes: InstallResult | None = None
    hooks_installed: list[str] = Field(default_factory=list)
    frago_version: str = ""
    install_time: datetime | None = None

    @property
    def all_success(self) -> bool:
        """Whether all resources were installed successfully"""
        results = [self.commands, self.skills, self.recipes]
        return all(r is None or r.success for r in results)
