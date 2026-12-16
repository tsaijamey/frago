[English](agent-cores.md) · [README](../README.zh-CN.md)

# 执行内核：为数字员工选配内核

为不同数字员工选配最合适的执行内核，不绑死任何厂商。换内核时，岗位职责、规则、知识域与工作台账原样保留。

今天有五个活跃内核：内置的 `CoreAgent`、`Claude Code`、`Codex`、`OpenCode` 与 `Antigravity (agy)`。五家都能通过 `frago profile` 连接完成激活。`CoreAgent` 是默认内核，因为它不需要任何外部 CLI。

## 五大活跃内核

| 内核 | 定位 | 外部 CLI | 原生登录 | Profile 激活 | 推荐岗位 |
|---|---|---|---|---|---|
| **CoreAgent** | 内置默认（Tier 1） | 无 | 你自己的 Anthropic 兼容 API Key | ✅ | 日常工作、定时任务、零配置岗位 |
| **Claude Code** | 外部（Tier 1） | `claude` | Anthropic 账号 | ✅ | 重软件工程 |
| **Codex** | 外部（Tier 1） | `codex` | OpenAI 账号 | ✅ | 需要系统沙箱的工作与 ChatGPT 流程 |
| **OpenCode** | 外部（Tier 2） | `opencode` | 各 Provider 账号 | ✅ | 插件密集或嵌入式使用 |
| **Antigravity (`agy`)** | 外部（Tier 2） | `agy` | Google 账号 | ✅ | Gemini 与 Antigravity 流程 |

所有内核共用同一套数字员工层。替换岗位下面的内核时，岗位的角色类型、专业方向、数据槽位与配方保持不变。

## 内置 CoreAgent

`CoreAgent` 是默认内核。它以预编译的 `frago-core` 二进制随包分发，位于 `src/frago/bin/<platform>/`，覆盖 `darwin-arm64`、`darwin-x86_64`、`linux-x86_64` 与 `windows-x86_64`。新机器无需安装任何外部 CLI 就能运行数字员工。

`CoreAgent` 直接连接 Profile 中保存的 Anthropic 兼容端点与 API Key，不要求 Anthropic 账号或任何厂商登录。

它有两种运行模式：

- `--mode agent` 运行完整工具循环，会话保存在 `~/.frago/coreagent/sessions/`。
- `--mode chat` 不加载工具，也不留下会话记录。frago 用这种模式做短文本与 JSON 生成。

```bash
# 查看两个全局内核槽位
frago profile default

# 把主槽位固定为内置内核
frago profile default main coreagent

# 用岗位配置的内核调用数字员工
frago employee invoke personal-assistant "summarize today's todos"
```

## 全局双槽位

全局内核选择在 `~/.frago/config.json` 中有两个槽位：

| 槽位 | 字段 | 默认值 | 含义 |
|---|---|---|---|
| 主槽位 | `main_agent_kernel` | `coreagent` | 主会话与主理人驱动工作使用的内核 |
| 工作槽位 | `worker_agent_kernel` | `follow_main` | 工作会话使用的内核，默认跟随主槽位 |

`agent_core` 是 `main_agent_kernel` 的历史别名。读取任一字段得到的内核相同。

```bash
# 把主槽位设为 Codex
frago profile default main codex

# 让工作槽位跟随主槽位
frago profile default worker follow

# 给工作槽位单独指定内核
frago profile default worker opencode
```

选中的内核在本机不可用时，frago 以退出码 `3` 结束并打印修复提示。它绝不会静默换成另一个内核。

## 按数字员工绑定内核

每个数字员工自带内核绑定。创建时用 `hire` 设置绑定，之后用 `bind` 更换内核。

```bash
# 招聘一个固定使用 Codex 的岗位
frago employee hire report-writer \
  --title "Report Writer" \
  --role-type execution \
  --kernel codex \
  --kernel-mode pinned

# 招聘一个跟随全局主槽位的岗位
frago employee hire daily-ops \
  --title "Daily Ops" \
  --role-type execution \
  --kernel-mode follow_main

# 只更换已有岗位绑定的内核
frago employee bind report-writer --kernel claude
```

`--kernel-mode` 只属于 `employee hire`。`employee bind` 只接受 `--kernel`，没有 `--kernel-mode` 选项。

执行岗数字员工可以在会话内用另一个内核启动一次同岗分身：

```bash
# 由执行岗数字员工会话内发起（depth=1 上限）
frago employee clone --agent-type codex --label "schema-review" "review the schema change"
```

`--agent-type` 只对本次分身生效，不会改写岗位绑定。分身不能再启动分身。

## 七大能力切面

本体用七个正交能力切面描述多内核支持。每个切面有一个适配级别：`native`、`adapted` 或 `fallback`。

| 切面 | 覆盖内容 |
|---|---|
| `identity_probe` | 定位内核二进制并确认其身份 |
| `lifecycle_action` | 启动、提交输入、清空输入，以及检测就绪与完成状态 |
| `transcript_sync` | 读取并解析会话转录、完成探测与转录来源 |
| `awaiting_input_probe` | 检测内核是否正在等待人工输入 |
| `busy_probe` | 检测当前回合是否仍在运行 |
| `context_watermark` | 对照已知模型上限跟踪上下文用量 |
| `hook_injection` | 通过钩子注入规则与上下文，并激活 Profile |

切面 1–4：

| 切面 | CoreAgent | Claude Code | Codex | OpenCode | Antigravity |
|---|---|---|---|---|---|
| `identity_probe` | native | native | adapted | adapted | adapted |
| `lifecycle_action` | native | native | native | native | native |
| `transcript_sync` | native | native | adapted | adapted | adapted |
| `awaiting_input_probe` | adapted | adapted | adapted | fallback | fallback |

切面 5–7：

| 切面 | CoreAgent | Claude Code | Codex | OpenCode | Antigravity |
|---|---|---|---|---|---|
| `busy_probe` | native | native | adapted | adapted | adapted |
| `context_watermark` | native | native | adapted | adapted | adapted |
| `hook_injection` | native | native | adapted | adapted | adapted |

有一项能力边界来自内核本身。匹配 `Edit`、`Write` 或文件路径的规则在 Codex 上不会触发，因为 Codex 通过 `apply_patch` 改文件，钩子载荷里没有 `file_path`。匹配 Shell 命令的规则照常生效。

## 跨内核的规则与钩子

钩子规则只写一次，各驱动把它翻译成对应内核自己的钩子机制。

| 规则匹配 | Claude Code | Codex | OpenCode | Antigravity | CoreAgent |
|---|---|---|---|---|---|
| Shell 命令 | 命令钩子 | 命令钩子 | 插件钩子 | `agy-hook` 垫片 | 原生钩子 |
| `Edit`、`Write`、文件路径 | 命令钩子 | 载荷无对应字段 | 插件钩子 | `agy-hook` 垫片 | 原生钩子 |
| 上下文注入 | 命令钩子 stdout | 命令钩子 stdout | 插件改写提示词 | `agy-hook` 垫片 | 原生钩子 |

Codex 那一行是矩阵里唯一的缺口。必须对所有内核生效的守卫，请写成 Shell 命令规则。路径规则在 Claude Code、OpenCode、Antigravity 与 CoreAgent 上仍可工作。

## 会话工作台与混合团队

会话工作台在一个列表里展示全部五个内核的会话。需要缩小范围时按内核筛选。

```bash
# 列出全部内核的会话
frago session list --agent-type all

# 只列出 CoreAgent 会话
frago session list --agent-type coreagent
```

`--agent-type` 接受 `claude`、`opencode`、`codex`、`coreagent`、`agy` 与 `all`。`frago session search` 扫描 `claude`、`opencode`、`codex` 三个库。

一个团队可以自由混用内核。跑在 CoreAgent 上的调研岗可以把工作交接给跑在 Claude Code 上的编码岗，工作台账把两个回合记在同一个团队名下。主理人看到的是一个收件箱、一份台账和一套规则。

## Profile 激活

五个内核都是 Profile 激活目标。`AGENT_TARGETS` 包含 `claude`、`opencode`、`codex`、`agy` 与 `coreagent`。

```bash
# 列出已保存的 API Profile，密钥打码显示
frago profile list

# 查看激活目标及其本机状态
frago profile targets

# 把主角色绑定到一个连接，并写入所选内核的配置
frago profile bind main "OpenRouter Kimi K3" --target claude --target codex
```

`coreagent` 把连接保存在 Frago Profile 存储里。四个外部内核各自写入自己的配置文件。Profile 激活按范围生效：你选择哪些内核接收变更，取消勾选某个内核会恢复它在 frago 介入前的状态。

`--use-profile` 为单个会话覆盖连接。一次性的 `--model`、`--endpoint` 与 `--api-key` 参数只写入 `ANTHROPIC_*` 变量。Claude Code 与 Codex 会把它们映射为启动参数；OpenCode 与 Antigravity 会忽略这些变量。这两个内核请使用 `--use-profile`。

## 按岗选型

| 岗位类型 | 推荐内核 | 原因 |
|---|---|---|
| 通用助理、定时巡检、零配置岗位 | `coreagent` | 无外部 CLI，直连你自己的 API Key |
| 深度软件工程 | `claude` | 工具、技能、插件与子代理齐全 |
| 隔离的代码执行 | `codex` | 操作系统沙箱配合审批策略 |
| 插件密集或嵌入式工作流 | `opencode` | 进程内 JS 插件、服务端、Web UI 与 ACP |
| Gemini 或 Antigravity 流程 | `agy` | 原生接入 Antigravity 工具链 |

同一个团队里可以混用内核。会话工作台在一个视图里列出全部内核的会话，钩子规则只写一次，由各驱动翻译。

## 扩展代理内核驱动

每个外部内核都实现 `src/frago/agent_driver/driver.py` 中的 `AgentDriver` 契约。契约类、注册路径与测试见 [扩展新的代理内核](developer.zh-CN.md#扩展新的代理内核)。

## 外部 CLI 架构差异

<details>
<summary>外部 CLI 架构差异（4 个工具）</summary>

这些说明只覆盖架构与协议形态。易变的子命令参数随上游版本变化，这里不追踪。需要准确参数时，请对已安装版本运行 `frago book` 或查看 CLI 帮助。

| 领域 | Claude Code | Codex | OpenCode | Antigravity (`agy`) |
|---|---|---|---|---|
| 权限模型 | 策略模式与工具白名单 | 系统沙箱级别 × 审批策略 | 动作、资源、结果的规则表 | 策略模式配合沙箱开关 |
| 扩展模型 | 外部命令钩子，JSON 管道 | 外部命令钩子，JSON 管道 | 进程内 JavaScript 插件模块 | 命令钩子，经 `frago agy-hook` 方言垫片 |
| 配置面 | 设置 JSON 加环境变量 | 一份 `config.toml`，CLI 与 IDE 客户端共用 | JSON 配置加会话环境变量覆盖 | 各自的配置文件 |
| 会话存储 | 每个项目一份只追加 JSONL | 只追加 JSONL rollout 文件 | SQLite 会话表 | 只追加 JSONL 转录 |
| 完成信号 | 转录中的终止记录 | 结构化的回合完成事件 | 带完成时间的助手消息 | 最后一条用户输入之后的最终回复 |
| 协议形态要点 | 钩子载荷与 stdout 词汇与 Codex 同源 | 钩子协议形似 Claude Code；基于补丁的编辑 | 插件钩子可改写提示词、参数与工具输出 | camelCase 钩子载荷，决策结构自成一套 |

</details>

## 内核选型排错

| 现象 | 原因 | 处理 |
|---|---|---|
| 会话以退出码 `3` 结束 | 选中的内核未安装 | 安装该 CLI，或把槽位改回 `coreagent` |
| `--model` 在 OpenCode 或 Antigravity 上无效 | 一次性参数只写入 `ANTHROPIC_*` | 改用 `--use-profile` |
| `employee bind` 拒绝 `--kernel-mode` | 该选项只属于 `employee hire` | 给 `bind` 传 `--kernel`；模式在招聘时设定 |
| 工作槽位不跟随主槽位变更 | 工作槽位被设成了固定内核 | 运行 `frago profile default worker follow` |
| 路径规则在 Codex 上不触发 | Codex 经 `apply_patch` 编辑，没有 `file_path` | 改用 Shell 命令规则 |

## 相关文档

- [核心概念](concepts.zh-CN.md) — 数字员工、共享上下文、配方与规则复核
- [使用指南](user-guide.zh-CN.md) — 日常命令与驾驶舱导览
- [配方系统](recipes.zh-CN.md) — 零 Token 的确定性执行
- [开发者指南](developer.zh-CN.md) — 源码地图与驱动契约
