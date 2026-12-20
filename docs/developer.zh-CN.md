# 开发者文档

简体中文 · [English](developer.md) · [返回 README](../README.zh-CN.md)

这是 frago 本地 Agent OS 的开发者入口。本页覆盖 v1.5.154 源码地图、本地工具链搭建、防版本分裂的开发流程、验证命令，以及 `AgentDriver` 扩展契约。

## 源码地图

代码位于 `src/frago/` 下，每个包承担一项职责。下表停在目录一级，最多列两个入口文件。

| 包 | 职责 | 入口文件 |
|---|---|---|
| `ontology/` | 操作本体核心。唯一真源 [`frago.json`](../src/frago/ontology/frago.json) 定义 11 个分组的 80 个领域类和 25 条动作契约。 | `frago.json`、`contracts.py` |
| `employee/` | 数字员工岗位、角色绑定、工作台账与同岗分身调度。 | `service.py`、`ledger.py` |
| `agent_driver/` | 内核驱动契约、热会话池、会话记录同步，驱动 5 个活跃内核和 7 个能力切面。 | `driver.py`、`drivers/__init__.py` |
| `recipes/` | 零 Token 配方注册、校验与操作系统级路径隔离。 | `runner.py`、`isolation.py` |
| `browser/` | 真机浏览器扩展桥与 CDP 轨道。 | `extension/`、`cdp/` |
| `desktop/` | 虚拟桌面舞台、录制、语音、幻灯片与字幕条。 | `stage.py` |
| `server/` | FastAPI 与 WebSocket 服务、守护进程生命周期、启动守卫、随包 WebUI 静态资源。 | `app.py`、`launch_guard.py` |
| `client/` | React WebUI 驾驶舱，构建产物写入 `src/frago/server/assets/`。 | `package.json`、`vite.config.ts` |
| `cli/` | 所有 `frago <command>` 的 Click 命令树。 | `main.py` |
| `bin/` | 预编译 `frago-core`，覆盖 `darwin-arm64`、`darwin-x86_64`、`linux-x86_64`、`windows-x86_64` 四个平台。 | `frago-core` |
| `desktop/src-tauri/`（仓库根目录） | Tauri v2 桌面壳源码，尚未通过 GitHub Releases 正式分发；日常入口仍是 `frago start`。 | `tauri.conf.json` |

地图旁边还有支撑包：`session/`（会话记录、搜索与同步）、`team/`（跨机结对）、`decision_inbox/`（非阻塞提案）、`def_/`（知识域）、`init/`（首次启动设置）、`autostart/`（开机自启）。

目标分层、依赖矩阵与十二条 `.importlinter` 契约见 [架构北极星图](architecture-north-star.zh-CN.md)。本页描述当前代码，那一页描述分层演进方向。

## 本地环境搭建

前置要求：Python 3.13+、`uv`、Node.js 24+ 与 Git。Linux 上需安装 `bubblewrap`（`bwrap`）以启用配方文件系统隔离。构建 Tauri 桌面壳还需要 Rust 工具链。

```bash
git clone https://github.com/tsaijamey/frago.git
cd frago
uv sync --all-extras --dev
cd src/frago/client && npm ci && cd ../../..
```

`uv sync --all-extras --dev` 安装运行时依赖、可选扩展与开发工具（`pytest`、`ruff`、`mypy`、`lint-imports`）。`npm ci` 按锁文件安装精确的前端依赖版本。

## 开发工作流

开发机上有两份安装：源码目录的 `.venv` 和系统安装的 `frago`。仓库代码配系统服务端是任何用户机器都不会出现的组合，会制造版本分裂，因此 `src/frago/server/launch_guard.py` 设了三道门禁：

- **命令行守卫。** `assert_cli_not_source_checkout` 拒绝在源码目录执行 `uv run frago <cmd>`，只放行 `server`（打包路径）与 `agy-hook`；`--help` 仍可读，测试通过 `FRAGO_ALLOW_CHECKOUT_CLI=1` 绕过。
- **启动令牌。** 守护进程入口要求 `FRAGO_DAEMON_SPAWN_TOKEN`，只有受认可的启动器会设置它。直接运行 `python -m frago.server.runner --daemon` 会被拒绝。
- **系统安装检查。** `assert_system_install` 拒绝从源码目录的 `.venv` 启动守护进程。

要让后端改动在 `8093` 端口生效，唯一受支持的命令是：

```bash
# 把仓库重新构建并安装为系统 frago，然后重启服务
uv run frago server restart
```

该命令从源码目录构建本地 wheel，安装为系统 `frago` 后交由其重启服务。不要通过单独安装 CLI 来更新开发环境。

前端改动在 `src/frago/client` 目录进行：

```bash
# 在 http://127.0.0.1:5173 热重载，/api、/app、/ws 代理到 8093
npm run dev

# 生产构建输出到 src/frago/server/assets/
npm run build
```

开发服务器代理到 `8093` 上已安装的后端，因此 Python 改动仍需执行 `uv run frago server restart`。发布前端资源时，先运行 `npm run build`，再运行 `uv run frago server restart`。

## 测试与静态检查

仓库包含 397 个 `test_*.py` 文件以及前端 Vitest 测试集。运行测试不需要浏览器，也不需要录屏权限。后端与前端命令与 `.github/workflows/ci-tests.yml` 保持一致：

```bash
# 后端单元测试与架构测试（CI 命令）
uv run --no-sync pytest --no-cov tests/unit tests/arch -m "not perf"

# 前端 lint、类型检查与 Vitest
cd src/frago/client && npm run lint && npm run type-check && npm test
```

静态检查：

```bash
uv run ruff check src tests        # 代码检查与导入排序
uv run mypy src/frago              # 静态类型检查
uv run lint-imports                # 架构契约
scripts/check_arch.sh              # 只报告契约基线
```

CI 由手动 `workflow_dispatch` 触发，本地检查是第一道防线。驱动测试位于 `tests/agent_driver/`，本体测试位于 `tests/unit/ontology/`。

## 扩展新的代理内核

所有内核特异性行为都放在 `src/frago/agent_driver/` 下。`src/frago/agent_driver/driver.py` 中的契约让 `if kernel == "..."` 分支不出现在其余代码里。当前有 5 个活跃内核：内置 `CoreAgent`（预编译 `frago-core` 二进制）、`Claude Code`、`Codex`、`OpenCode` 与 `Antigravity (agy)`。

核心契约类型：

| 类型 | 作用 |
|---|---|
| `AgentDriver` | 单个内核的冻结数据类：`agent_type`、`display_name`、`launch_command`、`ready_signal`、`submit`、`done_signal`、`extract`，以及可选的 `locate`、`completion_probe`、`needs_input_signal`、`exception_handlers` 与七个能力切面 |
| `LaunchCtx` | 启动输入：`cwd`、`session_id`、`native_session_id`、`model` 与合并后的 `env` |
| `PaneMatcher` | 命名正则，用 `matches(text)` 判断终端文本是否就绪或完成 |
| `CompletionVerdict` | 探针结果：`done`、最终 `text`、去重锚点 `marker`，以及 `ok`、`needs_input`、`error` 三态 `status` |
| `ExceptionHandler` | 一次性恢复：`trigger` 匹配器加 `action(session)` |
| `register_driver(driver)` | 按 `agent_type` 注册；重复注册同一键会覆盖旧驱动 |

最小驱动骨架：

```python
from frago.agent_driver.driver import AgentDriver, PaneMatcher, register_driver
from frago.agent_driver.tmux_session import TmuxAgentSession

def _submit(session: TmuxAgentSession, prompt: str) -> None:
    session.send_text(prompt)
    session.send_keys("Enter")

register_driver(
    AgentDriver(
        agent_type="my-agent",
        display_name="My Agent",
        launch_command=lambda ctx: f"my-agent --cwd {ctx.cwd}",
        ready_signal=PaneMatcher("ready", r"^❯ "),
        submit=_submit,
        done_signal=PaneMatcher("done", r"^❯ "),
        extract=lambda text: text,
    )
)
```

注册路径：在 `src/frago/agent_driver/drivers/` 下新增模块，并在 `drivers/__init__.py` 中导入它。导入 `frago.agent_driver.drivers` 会触发各模块的 `register_driver()` 调用，`registered_drivers()` 返回上层使用的快照。内置外部驱动是 `claude.py`、`codex.py`、`opencode.py` 与 `agy.py`；`CoreAgent` 走预编译二进制和 `coreagent_pane_host.py`。

本体定义了驱动需要满足的 7 个正交能力切面：`identity_probe`、`lifecycle_action`、`transcript_sync`、`awaiting_input_probe`、`busy_probe`、`context_watermark` 与 `hook_injection`。内核矩阵与 Profile 激活见 [代理内核](agent-cores.zh-CN.md)。

在 `tests/agent_driver/` 下补充测试并运行：

```bash
uv run --no-sync pytest --no-cov tests/agent_driver
```

## 随包知识库：frago book

`frago book` 读取从随包 `src/frago/resources/book` 写入 `~/.frago/book` 的操作知识库。它与代码保持同步，当本页文档与它不一致时以它为准。

```bash
frago book                  # 主题索引与场景
frago book --brief          # 主题精简列表
frago book recipe-authoring # 阅读单个主题
```

主题覆盖浏览器后端、配方编写、桌面舞台、数据目录规则等。

## 文档索引

| 页面 | 内容 |
|---|---|
| [README](../README.zh-CN.md) | 项目概览、安装、数字员工 |
| [安装指南](installation.zh-CN.md) | 终端用户安装、升级与排障 |
| [使用指南](user-guide.zh-CN.md) | 驾驶舱导航与日常命令 |
| [关键概念](concepts.zh-CN.md) | 数字员工、共享上下文、配方与规则复核 |
| [示例参考](examples.zh-CN.md) | 端到端工作流剧本 |
| [代理内核](agent-cores.zh-CN.md) | 5 个活跃内核与 Profile 激活 |
| [浏览器支持](browser-support.zh-CN.md) | 扩展桥与虚拟桌面舞台 |
| [配方系统](recipes.zh-CN.md) | 零 Token 确定性执行与沙箱 |
| [服务端部署](server-deployment.zh-CN.md) | 7×24 自托管部署与安全 |
| [架构北极星图](architecture-north-star.zh-CN.md) | 目标分层与导入契约 |
| [设计原则](../DESIGN_PRINCIPLE.zh-CN.md) | 七条第一性设计原则与反目标 |
| [参与贡献](../CONTRIBUTING.md) | 贡献路径、审核轨道与 PR 规范 |
| [行为准则](../CODE_OF_CONDUCT.md) | 社区标准与举报渠道 |

**下一步**：[架构北极星图](architecture-north-star.zh-CN.md) · [服务端部署](server-deployment.zh-CN.md) · [参与贡献](../CONTRIBUTING.md) · [返回 README](../README.zh-CN.md)
