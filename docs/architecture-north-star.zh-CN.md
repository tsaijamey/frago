# 架构北极星图

简体中文 · [English](architecture-north-star.md) · [返回 README](../README.zh-CN.md)

本页分两部分。上半部分对应 v1.5.154 当前的 Agent OS 结构。下半部分给出目标分层、依赖规则、生效中的十二条 `.importlinter` 契约，以及贡献者提交 PR 前的自查清单。

## 系统架构总览

```mermaid
flowchart TB
    subgraph L1["第 1 层 · 入口与呈现"]
        CLI["cli/"]
        SRV["server/"]
        CLIENT["client/ (WebUI)"]
        VIEWER["viewer/"]
        CLI --> SRV
        CLIENT --> SRV
        VIEWER --> SRV
    end
    subgraph L2["第 2 层 · 领域服务"]
        EMP["employee/"]
        DOM["recipes/ · session/ · team/ · decision_inbox/"]
        SRV --> EMP
        SRV --> DOM
    end
    subgraph L3["第 3 层 · 操作本体核心"]
        ONT["ontology/ · frago.json"]
        EMP --> ONT
        DOM --> ONT
    end
    subgraph L4["第 4 层 · 工作空间与内核适配"]
        DRV["agent_driver/ · 5 个内核"]
        BRW["browser/"]
        DESK["desktop/"]
        EMP --> DRV
        DRV --> BRW
        DRV --> DESK
    end
    subgraph L5["第 5 层 · 跨层基础"]
        INIT["init/ · config/ · autostart/"]
        FILES["files/ · watcher/ · compat"]
    end
```

箭头表示允许的依赖方向。本体核心是单向零侵入的：领域模块依赖它的契约，而元模型不导入任何业务模块。基础模块位于所有层之下。

### 核心模块与不变量

| 模块 | 职责 | 关键不变量 |
|---|---|---|
| `ontology/` | 操作本体核心；单一来源 [`frago.json`](../src/frago/ontology/frago.json) 包含 11 个分组的 80 个领域类和 25 条动作契约 | 单向零侵入：元模型不导入 `cli/`、`server/` 或 `client/`；运行时使用影子投影 |
| `employee/` | 数字员工岗位、角色绑定、工作台账、分身调度 | 不导入 `server/` 或 `cli/`；分身上限为 `depth=1` |
| `agent_driver/` | 驱动契约、驱动池、会话记录同步；5 个活跃内核与 7 个正交能力切面 | 不导入 `server/` 或 `cli/`；默认内核缺失时退出码为 3 |
| `browser/` | 扩展桥与 CDP 两条轨道；含 `cdp/`、`extension/`、`backends/` 子包 | 四条契约守住子包边界 |
| `desktop/` | 虚拟桌面舞台、录制、语音、幻灯片和字幕条 | CDP 端口只开放 9222 和 9223 |
| `team/` | 跨机结对会话 | 与本机员工交接相互独立 |
| `decision_inbox/` | 非阻塞决策提案 | 定时会话不发出交互式决策卡 |
| `viewer/` | 基于 server 的功能层 | 可以导入 `server/`，不能导入 `cli/` |
| `client/` | `src/frago/client/` 下的 Web 界面 | 不导入 Python 代码；只走 HTTP 和 WebSocket |
| `recipes/` | 配方注册、校验、隔离执行 | 不导入 `server/`、`cli/` 或 `browser/`，仅保留一处受容忍的延迟调用 |
| `session/` | 跨内核的会话记录、搜索与同步 | 处于较低层；不导入 `server/` 或 `cli/` |
| `init/` | 首次启动设置、配置目标、开机自启 | 不导入 `server/` 或 `cli/` |

五个活跃内核是 `CoreAgent`（内置）、`Claude Code`、`Codex`、`OpenCode` 和 `Antigravity`（`agy`）。七个正交能力切面是 `identity_probe`、`lifecycle_action`、`transcript_sync`、`awaiting_input_probe`、`busy_probe`、`context_watermark` 和 `hook_injection`。

## 目标分层与依赖矩阵

行是来源模块，列是目标模块。`allow` 表示允许导入，`forbid` 表示禁止导入，`—` 表示对角线。

| 来源 | cli | server | client | viewer | domain | ontology | drivers | foundation |
|---|---|---|---|---|---|---|---|---|
| **cli** | — | allow | forbid | forbid | allow | allow | allow | allow |
| **server** | forbid | — | forbid | allow | allow | allow | allow | allow |
| **client** | forbid | forbid | — | forbid | forbid | forbid | forbid | forbid |
| **viewer** | forbid | allow | forbid | — | allow | allow | forbid | allow |
| **domain** | forbid | forbid | forbid | forbid | allow | allow | allow | allow |
| **ontology** | forbid | forbid | forbid | forbid | forbid | allow | forbid | allow |
| **drivers** | forbid | forbid | forbid | forbid | forbid | allow | allow | allow |
| **foundation** | forbid | forbid | forbid | forbid | forbid | forbid | forbid | — |

关键不变量：

- 领域服务无需 `server/`、浏览器或网络即可测试；输入输出放在适配器或基础模块里。
- `ontology/` 是契约的唯一来源；业务模块依赖它，反向依赖不允许。
- `client/` 不与 Python 共享代码，只通过 HTTP 和 WebSocket 通信。
- 基础模块不依赖任何上层。
- 工作空间适配器（`agent_driver/`、`browser/`、`desktop/`）不导入 `server/` 或 `cli/`。

## 生效中的 `.importlinter` 契约

`.importlinter` 记录了十二条契约。`scripts/check_arch.sh` 以只报告模式运行 `lint-imports`。当前违规数量是债务基线，不是 CI 门禁；后续阶段才会改为阻断。

| # | 契约 | 规则 |
|---|---|---|
| 1 | `browser-root` | `frago.browser` 不导入 `frago.server`、`frago.cli` 或 `frago.recipes` |
| 2 | `browser-cdp` | `frago.browser.cdp` 不导入 `server/`、`cli/`、`recipes/` 或 `browser/extension/` |
| 3 | `browser-extension` | `frago.browser.extension` 不导入 `server/`、`cli/`、`browser/cdp/` 或 `browser/backends/` |
| 4 | `browser-backends` | `frago.browser.backends` 不导入 `server/`、`cli/` 或 `recipes/` |
| 5 | `recipes-server` | `frago.recipes` 不导入 `server/` 或 `cli/` |
| 6 | `recipes-browser` | `frago.recipes` 不导入 `browser/`（对 `open_url` 保留一处永久受容忍的延迟例外） |
| 7 | `agent_driver` | `frago.agent_driver` 不导入 `server/` 或 `cli/` |
| 8 | `viewer` | `frago.viewer` 不导入 `cli/`；`viewer/` 导入 `server/` 合法 |
| 9 | `session` | `frago.session` 不导入 `server/` 或 `cli/` |
| 10 | `init` | `frago.init` 不导入 `server/` 或 `cli/` |
| 11 | `employee` | `frago.employee` 不导入 `server/` 或 `cli/` |
| 12 | `layers` | `frago.cli` 位于 `frago.server` 之上；`cli/` 可导入 `server/`，反向禁止 |

<details>
<summary>历史债务迁移映射（9 条旧路径）</summary>

| 当前或历史位置 | 目标位置 | 迁移目标 |
|---|---|---|
| `tools/sync_repo.py`（历史路径；同步逻辑现位于 `cloud/`） | `domains/sync/` + `adapters/fs/git.py` | 把冲突规则与 Git、文件 IO 分开 |
| `tools/deployment_planner.py` | `domains/workspace/planner.py` | 把纯工作空间规划移入领域模块 |
| `tools/workspace.py` | `domains/workspace/` + `adapters/fs/` | 把工作空间规则与文件操作分开 |
| `browser/cdp/`、`browser/extension/`、`browser/backends/`（历史上的 `chrome/` 与顶层 `cdp/`） | `adapters/chrome/` | 当前代码已位于 `browser/` 下；目标状态将其归为适配器 |
| `recipes/` | `domains/recipes/` + `runtime/recipes/` | 分开契约检查与执行编排，并移除对 `server/` 的反向导入 |
| `session/` | `domains/sessions/` + `adapters/fs/sessions_store.py` | 分开会话语义与本地持久化 |
| `run/` | `domains/runs/` + `adapters/fs/runs_store.py` | 分开 Run 生命周期逻辑与存储 |
| `server/services/agent_service.py` | `adapters/llm/claude_code_process.py` | 把外部进程封装下移到适配器层 |
| `init/`、`compat.py`、`client_manager.py` | `core/` | 把跨层基础能力移入零依赖基础层 |

</details>

### 契约校验

改动导入关系或新增模块后，运行下面检查：

```bash
uv run lint-imports                                           # Full contract report
scripts/check_arch.sh                                         # Report-only debt baseline
uv run --no-sync pytest --no-cov tests/arch/test_import_contracts.py
```

新模块必须归入矩阵中的某一层。引入新边界时，在同一个 PR 中补充 `.importlinter` 契约。

## 命名约定与 PR 自查清单

### 命名约定

- 「Agent」只指 Claude Code、Codex 这类 AI 智能体，不用于纯逻辑类。
  - 推荐：`DeploymentPlanner`、`ClaudeCodeProcess`
  - 避免：`DeploymentAgent`、`AgentService`
- 「Service」只留给 `server/services/` 下的薄编排层。纯业务逻辑不带 `Service` 后缀。
- 「Manager」少用。优先使用有明确职责的名字，例如 `TabGroupManager`；把 `SessionManager` 拆成更窄的类。

### PR 归属自查清单

- [ ] 写代码前先在上面的矩阵中确定所属层。
- [ ] 按十二条契约核对导入方向。
- [ ] 运行 `uv run lint-imports` 或 `scripts/check_arch.sh`，记录违规数量变化。
- [ ] 运行 `uv run --no-sync pytest --no-cov tests/arch/test_import_contracts.py`。
- [ ] 如果改动涉及 `ontology/`，通过本体准入检查，必要时补充动作契约。
- [ ] 如果新增模块，同步更新本页与 `.importlinter`。
- [ ] 在 PR 描述中写明候选分层和一个反例（「为什么不放在 X 层」）。

## 修订记录

- 2026-05-06：v0 目标分层与契约基线。
- 2026-11-28：在 `docs/` 下公开发布，供贡献者与契约测试共用。
- 2026-12-17：v1.5.154 更新，补充五层 Agent OS 全景图、本体规模数字、内核能力切面与十二条生效契约。

**下一步**：[关键概念](concepts.zh-CN.md) · [开发者指南](developer.zh-CN.md) · [设计原则](../DESIGN_PRINCIPLE.zh-CN.md) · [返回 README](../README.zh-CN.md)
