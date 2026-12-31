"""Frago 环境变量唯一声明式注册表（单一权威真源）。

纯标准库、零业务依赖、零运行时副作用。所有涉及环境变量剥离、透传与测试净化的
消费方一律从本模块派生名单，禁止私设并行元组或局部黑名单：

- ``frago.session.self_id.SESSION_IDENTITY_ENV``
- ``frago.server.launch_guard``（守护进程启动剥离）
- ``frago.session.async_dispatch``（派发子进程环境清洗）
- ``frago.agent_driver.kernel_backend``（CoreAgent 内核启动剥离与凭据覆盖剥离）
- ``frago.agent_driver.tmux_session``（tmux 窗格剥离、代理透传与隔离路径透传）
- ``tests/conftest.py``（pytest 默认白名单式先清后填净化）
- ``tests/arch/test_env_registry_guard.py``（静态双模防漂移与死键守卫）
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from typing import Literal

EnvCategory = Literal[
    "identity",
    "isolation_path",
    "runtime_policy",
    "credential_proxy",
    "test_control",
]

TestPolicy = Literal[
    "scrub",
    "redirect_required",
    "keep",
    "explicit_opt_in",
]


@dataclass(frozen=True)
class EnvVarSpec:
    """单个环境变量的声明式生命周期元数据。"""

    name: str
    category: EnvCategory
    owner_module: str
    kernel_scope: str = "all"
    strip_on_daemon: bool = False
    strip_on_child_agent: bool = False
    forward_to_tmux: bool = False
    test_policy: TestPolicy = "keep"
    description: str = ""
    session_identity: bool = False
    kernel_runtime: bool = False
    kernel_cred: bool = False
    external_contract: bool = False


def _id(
    name: str,
    owner: str,
    desc: str,
    *,
    kernel: str = "all",
    session_identity: bool = True,
    external_contract: bool = False,
) -> EnvVarSpec:
    return EnvVarSpec(
        name=name,
        category="identity",
        owner_module=owner,
        kernel_scope=kernel,
        strip_on_daemon=True,
        strip_on_child_agent=True,
        forward_to_tmux=False,
        test_policy="scrub",
        description=desc,
        session_identity=session_identity,
        external_contract=external_contract,
    )


def _iso(
    name: str,
    owner: str,
    desc: str,
    *,
    kernel: str = "all",
    forward_to_tmux: bool = False,
    test_policy: TestPolicy = "scrub",
) -> EnvVarSpec:
    return EnvVarSpec(
        name=name,
        category="isolation_path",
        owner_module=owner,
        kernel_scope=kernel,
        strip_on_daemon=False,
        strip_on_child_agent=False,
        forward_to_tmux=forward_to_tmux,
        test_policy=test_policy,
        description=desc,
    )


def _pol(
    name: str,
    owner: str,
    desc: str,
    *,
    kernel: str = "all",
    strip_on_daemon: bool = False,
    strip_on_child_agent: bool = False,
    test_policy: TestPolicy = "scrub",
    kernel_runtime: bool = False,
    kernel_cred: bool = False,
    external_contract: bool = False,
) -> EnvVarSpec:
    return EnvVarSpec(
        name=name,
        category="runtime_policy",
        owner_module=owner,
        kernel_scope=kernel,
        strip_on_daemon=strip_on_daemon,
        strip_on_child_agent=strip_on_child_agent,
        forward_to_tmux=False,
        test_policy=test_policy,
        description=desc,
        kernel_runtime=kernel_runtime,
        kernel_cred=kernel_cred,
        external_contract=external_contract,
    )


def _cred(
    name: str,
    owner: str,
    desc: str,
    *,
    kernel: str = "all",
    forward_to_tmux: bool = False,
    test_policy: TestPolicy = "keep",
) -> EnvVarSpec:
    return EnvVarSpec(
        name=name,
        category="credential_proxy",
        owner_module=owner,
        kernel_scope=kernel,
        strip_on_daemon=False,
        strip_on_child_agent=False,
        forward_to_tmux=forward_to_tmux,
        test_policy=test_policy,
        description=desc,
    )


def _test(
    name: str,
    owner: str,
    desc: str,
    *,
    test_policy: TestPolicy = "scrub",
) -> EnvVarSpec:
    return EnvVarSpec(
        name=name,
        category="test_control",
        owner_module=owner,
        kernel_scope="all",
        strip_on_daemon=True,
        strip_on_child_agent=True,
        forward_to_tmux=False,
        test_policy=test_policy,
        description=desc,
    )


_SPECS: tuple[EnvVarSpec, ...] = (
    # ── 1. 会话身份、内核标识与血缘上下文（顺序：自报 ID 优先） ────────────────
    _id("CLAUDE_CODE_SESSION_ID", "frago.session.self_id", "Claude Code 自报当前会话编号", kernel="claude"),
    _id("ANTIGRAVITY_CONVERSATION_ID", "frago.session.self_id", "Antigravity CLI 自报当前会话编号", kernel="agy"),
    _id("CODEX_THREAD_ID", "frago.session.self_id", "Codex CLI 自报当前会话编号", kernel="codex"),
    _id("OPENCODE_SESSION_ID", "frago.session.self_id", "OpenCode 自报当前会话编号", kernel="opencode"),
    _id("FRAGO_SESSION_ID", "frago.session.self_id", "Frago 声明当前进程所属会话编号"),
    _id("FRAGO_LAUNCH_HANDLE", "frago.session.self_id", "认领型内核启动把手（webui-*）"),
    _id("FRAGO_CALLBACK_SESSION_ID", "frago.session.async_dispatch", "异步派发显式回调目标会话编号"),
    _id("FRAGO_CALLER_TOOL_CALL_ID", "frago.session.async_dispatch", "调用方触发异步派发的工具调用 ID（子会话剥离防串用）"),
    _id("FRAGO_EMPLOYEE_ID", "frago.employee.service", "当前会话绑定的数字员工 ID"),
    _id("FRAGO_EMPLOYEE_ROLE_TYPE", "frago.employee.service", "当前员工角色类型（execution/management）"),
    _id("FRAGO_ASYNC_DISPATCH_CHILD", "frago.session.async_dispatch", "异步派发子进程标识"),
    _id(
        "FRAGO_DISPATCH_ENV_HANDOFF",
        "frago.session.async_dispatch",
        "离线派发 watcher 子进程一次性搬运落盘被脱敏的真凭据 env 条目（消费后即弹出，绝不落盘）",
        session_identity=False,
    ),
    _id("FRAGO_AGENT_ROLE", "frago.agent_driver.tmux_session", "当前会话代理角色（employee/employee_clone/worker）"),
    _id("FRAGO_CLI_AGENT", "frago.session.self_id", "显式声明当前命令所属 CLI 内核以收窄身份采信"),
    _id("ANTIGRAVITY_AGENT", "frago.session.self_id", "Antigravity CLI 隐式运行标识", kernel="agy"),
    _id("ANTIGRAVITY_CLI_ALIAS", "frago.session.self_id", "Antigravity CLI 别名标识", kernel="agy"),
    _id("ANTIGRAVITY_TRAJECTORY_ID", "frago.session.self_id", "Antigravity CLI 轨迹编号", kernel="agy", external_contract=True),
    _id("ANTIGRAVITY_SOURCE_METADATA", "frago.session.self_id", "Antigravity CLI 来源元数据", kernel="agy", external_contract=True),
    # 第三方内核隐式标识
    _id("CLAUDECODE", "frago.session.self_id", "Claude Code 隐式运行标识", kernel="claude"),
    _id("CODEX_CI", "frago.session.self_id", "Codex CLI 隐式 CI 运行标识", kernel="codex"),
    _id("CODEX_SANDBOX", "frago.session.self_id", "Codex CLI 沙箱运行标识", kernel="codex"),
    _id("OPENCODE", "frago.session.self_id", "OpenCode 隐式运行标识", kernel="opencode"),
    _id("AI_AGENT", "frago.session.self_id", "通用第三方 AI Agent 标识（如 opencode）"),
    # 血缘与会话路由上下文
    _id("FRAGO_CLONE_DEPTH", "frago.cli.employee_commands", "同岗分身嵌套深度（>=1 禁止再派）"),
    _id("FRAGO_CONV_KEY", "frago.agent_driver.tmux_session", "会话路由键（如 feishu:oc_xxx 或多机器人 feishu:<profile>:<chat_id>）"),
    _id("FRAGO_SESSION_ORIGIN", "frago.cli.agent_command", "显式会话来源归属（human/worker/schedule/channel）"),
    _id("FRAGO_CHANNEL", "frago.cli.propose_commands", "当前消息渠道归类标识（family，如 feishu）"),
    _id("FRAGO_CHANNEL_INSTANCE", "frago.server.services.routing.channel_route_resolver", "当前消息渠道具体实例标识（如 feishu 或 feishu:<app_id>）"),
    _id("FRAGO_TENANT_TRUST_TIER", "frago.channel_outbound_guard", "当前外部渠道租户信任分级（unclassified/owner_internal/external_client，Fail-Closed）"),
    _id("FRAGO_REPLY_STYLE", "frago.server.services.routing.channel_route_resolver", "当前外部渠道生效回复风格（card 结构化卡片 | chat 对话气泡）"),
    _id("FRAGO_SURFACE", "frago.ontology.projectors", "当前交互入口平面（webui/cli/channel）"),
    _id("FRAGO_REPLY_CONTEXT_JSON", "frago.cli.propose_commands", "回复上下文 JSON 载荷"),
    _id("FRAGO_SCHEDULE_OWNER_EMPLOYEE_ID", "frago.server.services.schedule_executor", "定时任务归属员工 ID"),
    # 同步配方与执行上下文
    _id("FRAGO_CURRENT_RUN", "frago.recipes.context", "当前同步配方 run ID", session_identity=False),
    _id("FRAGO_EXECUTION_ID", "frago.recipes.context", "当前配方执行 ID", session_identity=False),
    _id("FRAGO_RECIPE_DATA_DIR", "frago.recipes.context", "当前配方隔离数据目录", session_identity=False),
    _id("FRAGO_RECIPE_NAME", "frago.cli.recipe_commands", "当前运行配方名", session_identity=False),
    _id("FRAGO_RECIPE_CALLER_NAME", "frago.cli.recipe_commands", "调用当前配方的上层名称", session_identity=False),
    _id("FRAGO_RECIPE_CALLER", "frago.recipes.context", "调用当前配方的上层标识", session_identity=False),
    _id("FRAGO_RECIPE_COMMON_DIR", "frago.recipes.context", "配方共享目录路径", session_identity=False),
    _id("FRAGO_RECIPE_SLOT", "frago.recipes.context", "配方运行槽位标识", session_identity=False),
    # 运行态会话行为标志
    _id("FRAGO_UNATTENDED", "frago.cli.agent_command", "无人值守运行标志", session_identity=False),
    _id("FRAGO_STOP_CHECK", "frago.cli.agent_command", "停止检查子回合标志", session_identity=False),
    _id("FRAGO_REVIEW", "frago.cli.agent_command", "审查子回合标志", session_identity=False),

    # ── 2. 隔离路径与存储根 ────────────────────────────────────────────────────
    _iso("HOME", "frago.compat", "POSIX 用户家目录（测试态强制指向 tmp_path）", forward_to_tmux=True, test_policy="redirect_required"),
    _iso("USERPROFILE", "frago.compat", "Windows 用户家目录（测试态强制指向 tmp_path）", forward_to_tmux=True, test_policy="redirect_required"),
    _iso("CODEX_HOME", "frago.init.codex_hooks", "Codex 配置与会话根目录", kernel="codex", forward_to_tmux=True, test_policy="redirect_required"),
    _iso("FRAGO_HOME", "frago.def_.fast_query", "Frago 主数据根目录覆盖", forward_to_tmux=True),
    _iso("CLAUDE_CONFIG_DIR", "frago.agent_driver.drivers.claude", "Claude Code 配置根目录覆盖", kernel="claude", forward_to_tmux=True),
    _iso("OPENCODE_CONFIG_DIR", "frago.server.routes.settings", "OpenCode 配置目录覆盖", kernel="opencode", forward_to_tmux=True),
    _iso("FRAGO_OPENCODE_DB", "frago.session.opencode_store", "OpenCode 数据库路径覆盖", kernel="opencode", forward_to_tmux=True),
    _iso("FRAGO_AGY_APP_DIR", "frago.agent_driver.drivers.agy", "Antigravity CLI 应用目录覆盖", kernel="agy", forward_to_tmux=True),
    _iso("FRAGO_AGY_PROMPT_SPOOL_DIR", "frago.agent_driver.drivers.agy", "Antigravity CLI 提示词暂存目录覆盖", kernel="agy", forward_to_tmux=True),
    _iso("FRAGO_SESSION_DIR", "frago.session.storage", "Frago 会话存储目录覆盖", forward_to_tmux=True),
    _iso("FRAGO_SESSIONS_DIR", "frago.server.identity", "服务端会话文件目录覆盖", forward_to_tmux=True),
    _iso("FRAGO_SESSION_DB_PATH", "frago.session.store", "会话本体 SQLite WAL 单库路径覆盖", forward_to_tmux=True),
    _iso("FRAGO_SESSION_STORE_PATH", "frago.session.store", "会话本体账本文件路径覆盖（兼容映射至 SQLite 单库）", forward_to_tmux=True),
    _iso("FRAGO_EMPLOYEES_DIR", "frago.employee.service", "数字员工定义与账本根目录覆盖", forward_to_tmux=True),
    _iso("FRAGO_COREAGENT_PANES_DIR", "frago.agent_driver.coreagent_pane_host", "CoreAgent 终端留底目录覆盖", kernel="coreagent", forward_to_tmux=True),
    _iso("FRAGO_LAUNCH_LEDGER_PATH", "frago.session.store", "旧启动账本路径覆盖（仅作只读一次性迁移源，已停写）", forward_to_tmux=True),
    _iso("TMUX_TMPDIR", "frago.agent_driver.tmux_session", "tmux socket 独立临时目录隔离", forward_to_tmux=True),
    _iso("FRAGO_TMUX_SOCKET", "frago.agent_driver.tmux_cmd", "tmux -L <name> 独立 socket 名称隔离"),
    _pol("FRAGO_TMUX_TIMEOUT_S", "frago.agent_driver.tmux_cmd", "单条 tmux 子进程命令默认硬超时秒数"),
    _iso("FRAGO_CLAUDE_DIR", "frago.session.monitor", "Claude 记录根目录覆盖", kernel="claude"),
    _iso("FRAGO_PROJECTS_DIR", "frago.session.storage", "Claude projects 目录覆盖", kernel="claude"),
    _iso("FRAGO_TODO_DIR", "frago.todo.store", "待办数据目录覆盖"),
    _iso("FRAGO_CALENDAR_DIR", "frago.calendar.store", "日历数据目录覆盖"),
    _iso("FRAGO_DRIVE_DIR", "frago.cli.drive_command", "Drive 数据目录覆盖"),
    _iso("FRAGO_OUTBOX_DIR", "frago.server.services.pa_outbox", "外发队列目录覆盖"),
    _iso("FRAGO_OUTBOX_STAGING_DIR", "frago.recipes.attachment_security", "附件暂存目录覆盖"),
    _iso("FRAGO_DECISION_INBOX_DIR", "frago.decision_inbox.store", "决策收件箱目录覆盖"),
    _iso("FRAGO_USER_STATE_DIR", "frago.recipes.app_state", "配方应用用户状态目录覆盖"),
    _iso("FRAGO_LEGACY_USER_STATE_DIR", "frago.server.identity", "旧版用户状态目录覆盖"),
    _iso("FRAGO_USAGE_LEDGER", "frago.session.usage_ledger", "用量账本路径覆盖"),
    _iso("FRAGO_IDENTITY_FILE", "frago.recipes.context", "身份文件路径覆盖"),
    _iso("FRAGO_TOKEN_FILE", "frago.server.security", "访问令牌文件路径覆盖"),
    _iso("FRAGO_USERS_FILE", "frago.server.identity", "用户表文件路径覆盖"),
    _iso("FRAGO_REMOTES_FILE", "frago.cli.remote_commands", "远端节点配置路径覆盖"),
    _iso("FRAGO_PUBLISHED_FILE", "frago.recipes.publish", "已发布配方记录文件路径覆盖"),
    _iso("FRAGO_MIGRATION_MANIFEST", "frago.recipes.data_migration", "数据迁移清单文件路径覆盖"),
    _iso("FRAGO_FILE_WRITE_ROOTS", "frago.server.path_policy", "服务端允许写入根路径白名单"),
    _iso("FRAGO_RECIPES_LOCAL_PATH", "frago.recipes.secrets", "本地配方目录覆盖"),
    _iso("FRAGO_RUN_TMP_ROOT", "frago.recipes.isolation", "配方沙箱临时目录根"),
    _iso("FRAGO_ROOT", "frago.context", "Frago 上下文根目录覆盖"),
    _iso("TMPDIR", "frago.recipes.command_grants", "系统临时目录", test_policy="keep"),
    _iso("XDG_CONFIG_HOME", "frago.recipes.command_grants", "XDG 配置目录", test_policy="keep"),
    _iso("XDG_DATA_HOME", "frago.files.trash", "XDG 数据目录", test_policy="keep"),

    # ── 3. 运行策略、内核覆盖、服务端与系统环境 ────────────────────────────────
    # CoreAgent 内核运行期覆盖（守护进程启动必剥离，profile 模式必剥离）
    _pol("FRAGO_KERNEL_MODEL", "frago.agent_driver.kernel_backend", "CoreAgent 单轮模型覆盖", kernel="coreagent", strip_on_daemon=True, kernel_runtime=True, kernel_cred=True),
    _pol("FRAGO_KERNEL_ENDPOINT", "frago.agent_driver.kernel_backend", "CoreAgent 单轮端点覆盖", kernel="coreagent", strip_on_daemon=True, kernel_runtime=True, kernel_cred=True),
    _pol("FRAGO_KERNEL_API_KEY", "frago.agent_driver.kernel_backend", "CoreAgent 单轮 API 密钥覆盖", kernel="coreagent", strip_on_daemon=True, kernel_runtime=True, kernel_cred=True),
    _pol("FRAGO_KERNEL_WIRE", "frago.agent_driver.kernel_backend", "CoreAgent 单轮协议线路覆盖", kernel="coreagent", strip_on_daemon=True, kernel_runtime=True, kernel_cred=True),
    _pol("FRAGO_KERNEL_PROTOCOL", "frago.agent_driver.kernel_backend", "CoreAgent 单轮协议覆盖", kernel="coreagent", strip_on_daemon=True, kernel_runtime=True, kernel_cred=True, external_contract=True),
    _pol("FRAGO_COREAGENT_CWD_FILE", "frago.def_.fast_response", "CoreAgent 工作目录同步文件", kernel="coreagent", strip_on_daemon=True, kernel_runtime=True),
    # 守护进程与安装引导令牌
    _pol("FRAGO_DAEMON_SPAWN_TOKEN", "frago.server.launch_guard", "守护进程合法启动哨兵令牌", strip_on_daemon=False, test_policy="scrub"),
    _pol("FRAGO_REINSTALL_DONE", "frago.cli.server_command", "源码重装交接完成标记", strip_on_daemon=True, test_policy="scrub"),
    # 内核特定选项
    _pol("AGY_CLI_MAC_OPTION_AS_ALT", "frago.agent_driver.tmux_session", "Antigravity macOS Option-as-Alt 开关", kernel="agy", test_policy="scrub"),
    _pol("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "frago.init.configurator", "Claude Code 自动压缩窗口", kernel="claude"),
    _pol("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "frago.init.configurator", "Claude Code 禁用非必要流量开关", kernel="claude"),
    _pol("CLAUDE_CODE_MAX_CONTEXT_TOKENS", "frago.init.configurator", "Claude Code 最大上下文 Token", kernel="claude"),
    _pol("FRAGO_CODEX_BASE_URL", "frago.agent_driver.drivers.codex", "Codex 基地址覆盖", kernel="codex"),
    _pol("FRAGO_CODEX_CONTEXT_WINDOW", "frago.agent_driver.drivers.codex", "Codex 上下文窗口", kernel="codex"),
    _pol("FRAGO_CODEX_KEY", "frago.agent_driver.drivers.codex", "Codex API 密钥", kernel="codex"),
    _pol("FRAGO_CODEX_MODEL", "frago.agent_driver.drivers.codex", "Codex 模型名", kernel="codex"),
    _pol("FRAGO_CODEX_PROBE_MODE", "frago.server.services.tmux_sessions_service", "Codex 探针模式", kernel="codex"),
    _pol("FRAGO_DISABLE_CODEX_HOOKS", "frago.init.codex_hooks", "禁用 Codex hooks 开关", kernel="codex"),
    _pol("OPENCODE_CONFIG_CONTENT", "frago.agent_driver.drivers.opencode", "OpenCode 内联配置 JSON", kernel="opencode"),
    _pol("OPENCODE_MODEL", "frago.init.subscription_probe", "OpenCode 模型探测覆盖", kernel="opencode"),
    # 派发与超时策略
    _pol("FRAGO_ASYNC_DISPATCH_ALLOW_SERVER", "frago.session.async_dispatch", "允许在服务端进程内异步派发"),
    _pol("FRAGO_ASYNC_DISPATCH_INLINE", "frago.session.async_dispatch", "强制内联执行异步派发任务"),
    _pol("FRAGO_ASYNC_DISPATCH_MAX_WALL_S", "frago.session.async_dispatch", "异步派发最大墙钟秒数"),
    _pol("FRAGO_ASYNC_DISPATCH_NO_SERVER", "frago.session.async_dispatch", "禁用异步派发服务端唤醒"),
    _pol("FRAGO_COREAGENT_NO_TMUX", "frago.agent_driver.coreagent_pane_host", "CoreAgent 禁用 tmux 承载", kernel="coreagent"),
    _pol("FRAGO_AGY_ABANDONED_BG_IDLE_TIMEOUT_S", "frago.session.agy_store", "Antigravity 遗弃后台任务空闲超时", kernel="agy"),
    _pol("FRAGO_AGY_PENDING_BG_IDLE_TIMEOUT_S", "frago.session.agy_store", "Antigravity 挂起后台任务空闲超时", kernel="agy"),
    _pol("FRAGO_AGY_TIMER_EXPIRY_GRACE_S", "frago.session.agy_store", "Antigravity 定时器到期宽限秒数", kernel="agy"),
    _pol("FRAGO_TURN_NO_WORK_GRACE_S", "frago.agent_driver.tmux_session", "回合无工作进展宽限秒数"),
    _pol("FRAGO_NEEDS_INPUT_CONFIRM_POLLS", "frago.agent_driver.tmux_session", "需人工输入确认轮询次数"),
    _pol("FRAGO_NEEDS_INPUT_TRANSCRIPT_QUIET_S", "frago.agent_driver.tmux_session", "需人工输入转录静默秒数"),
    _pol("FRAGO_NEW_SESSION_CLAIM_TIMEOUT_S", "frago.server.services.workbench_new_session", "新建会话认领超时秒数"),
    _pol("FRAGO_NEW_SESSION_LAUNCH_HARD_TIMEOUT_S", "frago.server.services.workbench_new_session", "新建会话启动硬超时秒数"),
    _pol("FRAGO_NEW_SESSION_LIVENESS_EXTEND_S", "frago.server.services.workbench_new_session", "新建会话存活延长秒数"),
    _pol("FRAGO_CALLBACK_FULL_RECONCILE_INTERVAL_S", "frago.server.services.workbench_queue_patrol_service", "回调全量对账间隔秒数"),
    _pol("FRAGO_CALLBACK_RECOVERY_INTERVAL_S", "frago.server.services.workbench_queue_patrol_service", "回调恢复轮询间隔秒数"),
    _pol("FRAGO_QUEUE_PATROL_INTERVAL_S", "frago.server.services.workbench_queue_patrol_service", "队列巡检间隔秒数"),
    # 排程、钩子、员工与配方运行策略
    _pol("FRAGO_ALLOW_INTERACTIVE_ASK", "frago.cli.ask_commands", "允许交互式 ask 提问卡片"),
    _pol("FRAGO_EMPLOYEE_AUTO_SCHEDULE", "frago.cli.employee_commands", "员工自动排程开关"),
    _pol("FRAGO_HARNESS", "frago.cli.agy_hook", "钩子显式指定 harness"),
    _pol("FRAGO_HOOK_PROMPT", "frago.cli.agy_hook", "钩子注入提示语"),
    _pol("FRAGO_PROFILE", "frago.init.subscription_probe", "探测目标配置档名称"),
    _pol("FRAGO_RECIPE_ISOLATION", "frago.recipes.isolation", "配方沙箱隔离策略"),
    _pol("FRAGO_SCHEDULE_ID", "frago.cli.propose_commands", "当前定时任务 ID", strip_on_daemon=True, strip_on_child_agent=True),
    _pol("FRAGO_SCHEDULE_NAME", "frago.cli.propose_commands", "当前定时任务名称", strip_on_daemon=True, strip_on_child_agent=True),
    _pol("FRAGO_SCHEDULE_SESSION_FILE", "frago.cli.employee_commands", "定时任务会话文件路径", strip_on_daemon=True, strip_on_child_agent=True),
    _pol("FRAGO_SCHEDULE_WRITE_TITLES", "frago.server.services.schedule_executor", "定时任务标题写入策略"),
    _pol("FRAGO_DOMAIN", "frago.run.manager", "运行域标识"),
    _pol("FRAGO_FEISHU_DISABLE_MERMAID_IMAGE", "frago.resources.recipes.atomic.system.feishu_send_message.recipe", "飞书禁用 Mermaid 图片渲染"),
    # 浏览器与扩展
    _pol("FRAGO_BROWSER_BACKEND", "frago.cli.browser_commands", "浏览器后端选择"),
    _pol("FRAGO_BROWSER_PROXY", "frago.browser.proxy_detect", "浏览器显式代理地址"),
    _pol("FRAGO_BROWSER_PROXY_BYPASS", "frago.browser.proxy_detect", "浏览器代理绕过规则"),
    _pol("FRAGO_CFT_ALLOW_COOKIE_RISK", "frago.browser.cft_fetch", "允许 CfT cookie 风险访问"),
    _pol("FRAGO_EXTENSION_TRANSPORT", "frago.browser.extension.transport", "扩展通信传输方式"),
    _pol("FRAGO_NO_SANDBOX", "frago.browser.backends.extension", "禁用浏览器沙箱开关"),
    # 服务端网络、安全与配额
    _pol("FRAGO_ALLOWED_EXTENSION_IDS", "frago.server.security", "允许接入的浏览器扩展 ID 列表"),
    _pol("FRAGO_ALLOWED_HOSTS", "frago.server.security", "服务端 Host 白名单"),
    _pol("FRAGO_ALLOWED_ORIGINS", "frago.server.security", "服务端 Origin 白名单"),
    _pol("FRAGO_ANON_POST_BURST", "frago.server.security", "匿名 POST 突发限流"),
    _pol("FRAGO_ANON_POST_WINDOW", "frago.server.security", "匿名 POST 限流窗口"),
    _pol("FRAGO_API_URL", "frago.cloud.config", "云端 API 地址"),
    _pol("FRAGO_BEHIND_PROXY", "frago.server.security", "部署在反向代理后标识"),
    _pol("FRAGO_BUS_URL", "frago.cli.channel_commands", "渠道消息总线 URL"),
    _pol("FRAGO_CORS_ORIGINS", "frago.server.app", "CORS 允许来源列表"),
    _pol("FRAGO_LOGIN_PORTAL", "frago.server.security", "登录门户地址"),
    _pol("FRAGO_MAX_SESSIONS", "frago.server.identity", "全局最大会话数"),
    _pol("FRAGO_MAX_SESSIONS_PER_USER", "frago.server.identity", "单用户最大会话数"),
    _pol("FRAGO_MAX_UNUSED_USERS", "frago.server.identity", "最大未使用用户数"),
    _pol("FRAGO_MAX_USERS", "frago.server.identity", "最大用户数"),
    _pol("FRAGO_PUBLIC_HTTPS", "frago.server.identity", "公网 HTTPS 部署标识"),
    _pol("FRAGO_PYPI_JSON_URL", "frago.server.services.version_service", "版本检查 PyPI JSON URL"),
    _pol("FRAGO_SERVER_HOST", "frago.server.daemon", "服务端监听主机"),
    _pol("FRAGO_SERVER_PORT", "frago.cli.employee_commands", "服务端监听端口"),
    _pol("FRAGO_SESSION_TTL", "frago.server.identity", "服务端登录会话 TTL"),
    _pol("FRAGO_SIGNUP_GATE", "frago.server.identity", "注册门禁开关"),
    _pol("FRAGO_SSL_CERTFILE", "frago.server.daemon", "TLS 证书文件路径"),
    _pol("FRAGO_SSL_KEYFILE", "frago.server.daemon", "TLS 私钥文件路径"),
    _pol("FRAGO_SSL_PORT", "frago.server.daemon", "HTTPS 监听端口"),
    _pol("FRAGO_TRUSTED_PROXIES", "frago.server.identity", "可信反向代理列表"),
    _pol("FRAGO_TRUST_LAN", "frago.server.security", "信任局域网访问开关"),
    _pol("FRAGO_VISITOR_BURST", "frago.server.identity", "访客限流突发阈值"),
    _pol("FRAGO_VISITOR_WINDOW", "frago.server.identity", "访客限流时间窗口"),
    # 操作系统与开发者工具链环境（保留）
    _pol("APPDATA", "frago.compat", "Windows Roaming 应用数据目录", test_policy="keep"),
    _pol("ASDF_DATA_DIR", "frago.compat", "asdf 数据目录", test_policy="keep"),
    _pol("CI", "frago.telemetry.client", "CI 环境检测标志", test_policy="keep"),
    _pol("FNM_DIR", "frago.compat", "fnm 版本管理器目录", test_policy="keep"),
    _pol("LOCALAPPDATA", "frago.browser.backends.extension", "Windows Local 应用数据目录", test_policy="keep"),
    _pol("NVM_DIR", "frago.compat", "nvm 目录", test_policy="keep"),
    _pol("NVM_HOME", "frago.compat", "Windows nvm 目录", test_policy="keep"),
    _pol("N_PREFIX", "frago.compat", "n Node 版本管理器前缀", test_policy="keep"),
    _pol("PATH", "frago.agent_driver.coreagent_pane_host", "可执行文件搜索路径", test_policy="keep"),
    _pol("PNPM_HOME", "frago.compat", "pnpm 目录", test_policy="keep"),
    _pol("Path", "frago.agent_driver.coreagent_pane_host", "Windows 大小写敏感 Path 键", test_policy="keep"),
    _pol("ProgramFiles", "frago.server.services.subprocess_utils", "Windows Program Files 目录", test_policy="keep"),
    _pol("SHELL", "frago.cloud.installer", "默认登录 shell", test_policy="keep"),
    _pol("SYSTEMROOT", "frago.files.guard", "Windows 系统根目录", test_policy="keep"),
    _pol("TERM_PROGRAM", "frago.compat", "终端程序名称", test_policy="keep"),
    _pol("USER", "frago.autostart.linux", "POSIX 用户名", test_policy="keep"),
    _pol("USERNAME", "frago.recipes.context", "Windows 用户名", test_policy="keep"),
    _pol("UV_CACHE_DIR", "frago.recipes.isolation", "uv 缓存目录", test_policy="keep"),
    _pol("VIRTUAL_ENV", "frago.cli.server_command", "当前 Python 虚拟环境路径", test_policy="keep"),
    _pol("VOLTA_HOME", "frago.compat", "Volta 目录", test_policy="keep"),
    _pol("WT_SESSION", "frago.compat", "Windows Terminal 会话标识", test_policy="keep"),

    # ── 4. 凭据与出网代理 ──────────────────────────────────────────────────────
    _cred("HTTP_PROXY", "frago.agent_driver.tmux_session", "大写 HTTP 出网代理", forward_to_tmux=True),
    _cred("HTTPS_PROXY", "frago.agent_driver.tmux_session", "大写 HTTPS 出网代理", forward_to_tmux=True),
    _cred("ALL_PROXY", "frago.agent_driver.tmux_session", "大写全局出网代理", forward_to_tmux=True),
    _cred("NO_PROXY", "frago.agent_driver.tmux_session", "大写代理绕过列表", forward_to_tmux=True),
    _cred("http_proxy", "frago.agent_driver.tmux_session", "小写 HTTP 出网代理", forward_to_tmux=True),
    _cred("https_proxy", "frago.agent_driver.tmux_session", "小写 HTTPS 出网代理", forward_to_tmux=True),
    _cred("all_proxy", "frago.agent_driver.tmux_session", "小写全局出网代理", forward_to_tmux=True),
    _cred("no_proxy", "frago.agent_driver.tmux_session", "小写代理绕过列表", forward_to_tmux=True),
    _cred("ANTIGRAVITY_API_KEY", "frago.init.subscription_probe", "Antigravity API 密钥", kernel="agy", test_policy="scrub"),
    _cred("OPENCODE_API_KEY", "frago.init.subscription_probe", "OpenCode API 密钥", kernel="opencode", test_policy="scrub"),
    _cred("FRAGO_BUS_TOKEN", "frago.cli.channel_commands", "渠道消息总线令牌", test_policy="scrub"),
    _cred("FRAGO_REMOTE_TOKEN", "frago.cli.remote_commands", "远端节点访问令牌", test_policy="scrub"),
    _cred("FRAGO_SECRETS", "frago.cli.recipe_commands", "配方运行期注入密钥映射", test_policy="scrub"),
    _cred("GITHUB_TOKEN", "frago.recipes.installer", "GitHub 安装/下载令牌", test_policy="scrub"),
    _cred("GROQ_API_KEY", "frago.server.services.stage_orchestrator", "Groq API 密钥（舞台旁白）", test_policy="scrub"),

    # ── 5. 测试控制与豁免开关 ──────────────────────────────────────────────────
    _test("FRAGO_TEST_ALLOW_ASYNC_DISPATCH", "frago.session.async_dispatch", "pytest 下显式允许读取用例注入的身份变量并走异步派发"),
    _test("FRAGO_TEST_ALLOW_ROLE_TYPE_GUARD", "frago.employee.service", "pytest 下显式放行角色类型守卫"),
    _test("FRAGO_TEST_ALLOW_ROLE_TYPE_HOOK", "frago.cli.employee_commands", "pytest 下显式放行角色类型钩子"),
    _test("FRAGO_TEST_REAL_STAGE", "frago.server.services.stage_orchestrator", "pytest 下显式允许连接真实 tmux/舞台进程"),
    _test("FRAGO_ALLOW_CHECKOUT_CLI", "frago.server.launch_guard", "允许在源码仓 venv 内运行 CLI（测试套件专用）", test_policy="keep"),
    _test("PYTEST_CURRENT_TEST", "frago.cli.agent_command", "pytest 自动注入的当前用例标识", test_policy="keep"),
)

ENV_REGISTRY: dict[str, EnvVarSpec] = {spec.name: spec for spec in _SPECS}

if len(ENV_REGISTRY) != len(_SPECS):
    _seen: set[str] = set()
    _dups: list[str] = []
    for _s in _SPECS:
        if _s.name in _seen:
            _dups.append(_s.name)
        _seen.add(_s.name)
    raise ValueError(f"Duplicate env var entries in ENV_REGISTRY: {_dups}")


@functools.lru_cache(maxsize=1)
def registered_names() -> tuple[str, ...]:
    """返回全部已登记环境变量名。"""
    return tuple(ENV_REGISTRY.keys())


def get_spec(name: str) -> EnvVarSpec | None:
    """按变量名查询注册表元数据。"""
    return ENV_REGISTRY.get(name)


@functools.lru_cache(maxsize=1)
def session_identity_env() -> tuple[str, ...]:
    """返回会话身份环境变量名（保持自报 ID 优先顺序）。"""
    return tuple(s.name for s in _SPECS if s.session_identity)


@functools.lru_cache(maxsize=1)
def daemon_strip_env() -> tuple[str, ...]:
    """返回常驻守护进程启动时必须剥离的环境变量名。"""
    return tuple(s.name for s in _SPECS if s.strip_on_daemon)


@functools.lru_cache(maxsize=1)
def child_agent_strip_env() -> tuple[str, ...]:
    """返回拉起子会话/派发子进程前必须先剥离的环境变量名。"""
    return tuple(s.name for s in _SPECS if s.strip_on_child_agent)


@functools.lru_cache(maxsize=1)
def kernel_runtime_env() -> tuple[str, ...]:
    """返回 CoreAgent 运行期注入的模型/端点/密钥与工作目录同步覆盖变量。"""
    return tuple(s.name for s in _SPECS if s.kernel_runtime)


@functools.lru_cache(maxsize=1)
def kernel_cred_env() -> tuple[str, ...]:
    """返回 CoreAgent 按 profile 启动时必须剥离的凭据/端点/模型覆盖变量。"""
    return tuple(s.name for s in _SPECS if s.kernel_cred)


@functools.lru_cache(maxsize=1)
def proxy_env_names() -> tuple[str, ...]:
    """返回出网代理环境变量名（大小写两套）。"""
    return tuple(
        s.name
        for s in _SPECS
        if s.category == "credential_proxy" and s.forward_to_tmux
    )


@functools.lru_cache(maxsize=1)
def tmux_isolation_path_env() -> tuple[str, ...]:
    """返回 tmux 拉起窗格时必须透传的隔离路径环境变量名。"""
    return tuple(
        s.name
        for s in _SPECS
        if s.category == "isolation_path" and s.forward_to_tmux
    )


@functools.lru_cache(maxsize=1)
def tmux_forward_env() -> tuple[str, ...]:
    """返回 tmux 拉起窗格时需显式透传的全部环境变量名（隔离路径 + 代理）。"""
    return tuple(s.name for s in _SPECS if s.forward_to_tmux)


@functools.lru_cache(maxsize=1)
def test_scrub_env() -> tuple[str, ...]:
    """返回 pytest 默认白名单式净化夹具必须清空的环境变量名。"""
    return tuple(s.name for s in _SPECS if s.test_policy == "scrub")


@functools.lru_cache(maxsize=1)
def test_redirect_required_env() -> tuple[str, ...]:
    """返回测试态必须重定向至临时目录的环境变量名。"""
    return tuple(s.name for s in _SPECS if s.test_policy == "redirect_required")


@functools.lru_cache(maxsize=1)
def nested_cli_marker_env() -> tuple[str, ...]:
    """返回会在子进程中触发第三方 CLI 嵌套检测的隐式标记变量（如 CLAUDECODE）。"""
    return tuple(
        s.name
        for s in _SPECS
        if s.session_identity and s.kernel_scope == "claude" and not s.name.endswith("_SESSION_ID")
    )
