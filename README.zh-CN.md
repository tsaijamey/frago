<div align="center">

<img src="docs/images/logo.png" width="72" alt="frago" />

# frago

**跑在你电脑上的 Agent OS，配一支常驻的数字员工团队。**

frago 把 AI 放进一台电脑里干活。招几位数字员工（研究员、开发、助理），每个岗位有自己的职责、规矩和专属数据目录。他们各自维护工作台账，交接不用你复制粘贴，还会用你的浏览器和后台桌面把事办完。需要你拍板时，只递一张决策卡，然后停下等你。

**MIT 开源 · 支持 macOS、Windows、Linux · 内置 CoreAgent 开箱即用 · 无需预装任何 CLI 智能体**

简体中文 · [English](README.md) · [**30 秒安装**](#30-秒安装) · [关键概念](docs/concepts.zh-CN.md) · [文档](#文档与社区) · [官网 frago.ai](https://www.frago.ai) · [讨论区](https://github.com/tsaijamey/frago/discussions)

<img src="docs/images/hero-cockpit-annotated-zh.png" width="880" alt="frago 主理人驾驶舱：左侧是数字员工与分身任务树，中间是共享的本机产出物，右侧是一张等你拍板的决策卡" />

</div>

---

## 30 秒安装

**macOS / Linux**
```bash
curl -fsSL https://frago.ai/install.sh | sh
```

**Windows（PowerShell）**
```powershell
irm https://frago.ai/install.ps1 | iex
```

安装脚本不检查 Node.js，也不要求先装任何 CLI 智能体。装完会发生三件事：

1. 装好 `frago` CLI、内置 `CoreAgent` 和本机服务。
2. 服务启动，并打开驾驶舱 `http://127.0.0.1:8093`。
3. `#setup` 首启向导设置语言、模型服务商与 API Key，执行只读连通测试，并复核钩子。

飞书渠道向导、Chrome for Testing 预下载与开机自启按需运行：用 `frago init` 或 `frago autostart enable`。

国内镜像传 `--cn`，走 PyPI 传 `--official`，装完不启动服务传 `--no-start`。

<details>
<summary>手动安装与 Claude Code 插件（2 种方式）</summary>

**手动安装**（需要 Python 3.13+）：
```bash
uv tool install frago-cli   # 安装 CLI 与主理人驾驶舱
frago init                  # 检测依赖并初始化配置
frago server start          # 启动服务（http://127.0.0.1:8093）
```

**Claude Code 插件**：在 Claude Code 里执行这两条命令，然后对它说「帮我安装 frago」。
```text
/plugin marketplace add tsaijamey/how-to-install-frago
/plugin install how-to-install-frago@how-to-install-frago
```
完整说明见 [安装指南](docs/installation.zh-CN.md) 与 [how-to-install-frago](https://github.com/tsaijamey/how-to-install-frago)。

</details>

---

## 聊天框接不住长活

普通工具总有一部分控制面不在你手里。下表对比每种做法由谁掌控，以及 frago 补上什么。

| 常见用法 | 控制面归谁 | frago Agent OS 补上什么 |
|---|---|---|
| **单个聊天框** | 厂商云端的一条对话线程 | 岗位、工作台账、本机文件、浏览器与桌面，关窗不消失 |
| **多智能体脚本框架** | 你的脚本与提示词拼接 | 常驻岗位、共享数据目录、轮次之间的规则与钩子 |
| **拖拽式编排器** | 事先画好的固定节点图 | 智能体在本机环境里探索，把跑通的流程写成配方 |
| **裸跑 CLI 智能体** | 一次一个终端会话 | 常驻员工、浏览器标签组、后台桌面、定时任务与跨岗交接 |

frago 把控制面放在你的电脑上：岗位、记忆、工作空间、规则和决策流程。

---

## 数字员工

frago 给每个岗位一块能长期干活的地方：岗位定义、数据目录、工作台账和一套规矩，不会随某个模型一起消失。每位员工有固定的名字、专属数据目录，以及一份记录自己名下资产的台账。

### 开箱就有两位员工

全新安装自带 `hr` 和 `personal-assistant`。让 `hr` 定义一个岗位（研究员、开发、设计、分析，什么都可以），再把它招进来。每位员工维护自己的工作台账（`frago employee ledger <id>`）和数据目录，隔几天再唤醒也不用重新交代背景。

新岗位会带上明确的职责范围，下一次会话接着用同一套边界。

### 换模型，不换岗位

岗位定义职责、数据目录、知识域和配方。底层内核只是一个随时可换的绑定。内置 `CoreAgent` 直连你自己的 API Key，不锁死任何厂商。

同一个岗位也可以绑定 `Claude Code`、`Codex`、`OpenCode` 或 `Antigravity`（`agy`）。如果配置的默认内核不可用，frago 以退出码 `3` 报错，不会静默换核。

`frago profile default` 查看或设置默认内核。`frago employee bind <id> --kernel <core>` 把某位员工绑到另一个内核，不动岗位本身。

### 跨岗交接，或同岗分身

员工用 `frago employee invoke` 把工作移交给其他岗位，或用 `frago employee ask` 向同侪提问，答复自动回到发起会话。执行岗还可以同时派出几个隔离的同岗分身，比如各自用一个 `git worktree`。分身继承本岗规矩，做完自动回传；分身不能再分身（`depth=1`），数量有上限。

工作台账（`frago employee ledger <id>`）列出员工名下的资产；`frago employee sync-ledger <id>` 巡检 `~/.frago` 并把新资源入账。

<p align="center"><img src="docs/images/compare-crew-context-zh.png" width="840" alt="左边：人在多个聊天窗口间复制粘贴传话；右边：数字员工直接管理本机结构化数据与会话记录，上一棒的产出物就是下一棒的上下文" /></p>

```bash
frago employee list                                    # 查看本机在岗的数字员工
frago employee invoke dev "Implement OAuth callback"   # 按职责围栏把工作移交给另一个岗位
frago employee ask pm "Confirm API error contract"     # 异步向同侪提问，答复自动回到当前会话
frago employee clone --label "auth-tests" --cwd ../wt-auth "Write OAuth tests"  # 由执行岗员工在会话内发起；分身不能再分身（depth=1）
```

---

## 员工背后的系统

员工背后有四套子系统。每套都只用一条命令进入，也各有专门文档。

| 领域 | 做什么 | 常用命令 |
|---|---|---|
| **共享本机文件与规则复核** | 产出物、知识、记忆与待办在 `~/.frago/data`；规则、钩子与 `LightAgent` 复核。 | `frago def`、`frago session`、`frago todo` |
| **真机浏览器与后台桌面** | 已登录浏览器的彩色标签组；一块可编程的后台虚拟桌面舞台。 | `frago browser`、`frago desktop` |
| **决策卡与零 Token 配方** | 需要你拍板时递一张决策卡；重复流程写成确定性代码。 | `frago app ask`、`frago recipe` |
| **定时、跨机结对与远程控制** | 定时执行、跨机结对、给远端 frago 下发任务。 | `frago schedule`、`frago team`、`frago remote` |

这四块都能在驾驶舱或命令行里操作。

---

## 启动后的前两分钟

1. 打开 `http://127.0.0.1:8093`。`#setup` 向导设置语言、模型服务商、API Key，并检查连通性与钩子。
2. 看侧栏：**任务 / 桌面 / 结对 / 员工 / 配方 / 事务 / 定时任务 / 数据 / 文件 / 设置**。打开「员工」，让 `hr` 招第一个岗位，或先用 `personal-assistant`。
3. 派一件事。需要业务拍板时，「任务」里会出现决策卡；选一个选项，员工继续干活。

整个流程都在浏览器里完成，不需要敲终端命令。

---

## 文档与社区

每个二级主题都有一个入口。按你的问题挑一行即可。

| 主题 | 从这里看 |
|---|---|
| 安装与升级 | [安装指南](docs/installation.zh-CN.md) |
| 日常使用与驾驶舱 | [使用指南](docs/user-guide.zh-CN.md) |
| 核心模型与术语 | [关键概念](docs/concepts.zh-CN.md) |
| 端到端场景 | [示例](docs/examples.zh-CN.md) |
| 内核选择与对比 | [内核对比](docs/agent-cores.zh-CN.md) |
| 浏览器标签组与虚拟桌面 | [浏览器支持](docs/browser-support.zh-CN.md) |
| 零 Token 配方 | [配方系统](docs/recipes.zh-CN.md) |
| 云端与服务器部署 | [服务端部署](docs/server-deployment.zh-CN.md) |
| 源码地图与本地开发 | [开发者文档](docs/developer.zh-CN.md) |
| 架构与分层 | [架构北极星](docs/architecture-north-star.zh-CN.md) |
| 设计原则 | [设计原则](DESIGN_PRINCIPLE.zh-CN.md) |
| 贡献与行为准则 | [贡献指南](CONTRIBUTING.md) · [行为准则](CODE_OF_CONDUCT.md) |

社区：[社区配方仓库](https://github.com/tsaijamey/frago-recipe-community) · [讨论区](https://github.com/tsaijamey/frago/discussions) · [Issues](https://github.com/tsaijamey/frago/issues)

---

## 贡献者

感谢所有为 frago 做出贡献的伙伴。

<a href="https://github.com/tsaijamey/frago/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=tsaijamey/frago" alt="frago 贡献者" />
</a>

<div align="center">
<sub>MIT License · 你的数字员工与本机数据永远属于你自己<br/>注：frago 为独立开源项目，与 OpenClaw 及其关联方无任何关联。</sub>
</div>
