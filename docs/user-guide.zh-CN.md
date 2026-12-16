# 使用指南

简体中文 · [English](user-guide.md) · [返回 README](../README.zh-CN.md)

本指南从驾驶舱讲起，再进入日常工作。前 5 分钟只用浏览器界面，不需要命令行。后面的命令用于可重复执行的任务，逐项参数说明放在各专题页。

## 你的前 5 分钟

第一次上手不需要打开终端。安装脚本启动服务并打开 `http://127.0.0.1:8093` 后，按下面三步走。

### 第 1 步：打开驾驶舱并完成设置

1. 在浏览器打开 `http://127.0.0.1:8093`。安装脚本会自动打开它。
2. 首次进入会看到 `#setup` 向导，依次选择语言、模型服务商并填写 API Key。点一下只读连通测试，确认通过。钩子复核开关按需要打开或关闭。
3. 完成向导，进入驾驶舱。

`#setup` 只负责语言、模型服务商与密钥、连通测试和钩子复核。飞书渠道、Chrome for Testing 预下载和开机自启，见[安装指南](installation.zh-CN.md)。

### 第 2 步：交给员工一件小事

1. 打开侧栏的「员工」。
2. 点 `personal-assistant` 或 `hr`，会带着该岗位的语境打开一场新会话。
3. 用自然语言交代一件小事，例如「把这周零散的待办理成一份带优先级的清单，存成文件」。
4. 看任务时间线。需要你拍板时，员工会递出一张决策卡；选一项，任务继续。

### 第 3 步：在「数据」页查看文件

打开侧栏的「数据」，找到刚生成的目录。产出统一写在 `~/.frago/data/<主体>/<YYYYMMDD>-<slug>/` 下。可以在驾驶舱里预览文件，也可以从「文件」页打开这个目录。

看到一条任务时间线、至多一张决策卡、以及 `~/.frago/data/` 下的一个文件，第一轮流程就走完了。

## 驾驶舱导览

### 侧栏十项导航

| 导航项 | 显示什么 | 常用动作 |
|---|---|---|
| 任务 | 会话、时间线、分身任务树 | 发起或查看智能体任务 |
| 桌面 | 虚拟桌面舞台 | 观看或录制舞台演示 |
| 结对 | 并排的配对会话 | 在身旁查看对方会话 |
| 员工 | 数字员工岗位 | 打开会话或管理岗位 |
| 配方 | 本地、社区与官方配方 | 浏览、查看、运行 |
| 事务 | 本地待办清单 | 记录后续事项 |
| 定时任务 | 按时间运行的配方、提示词与命令 | 启用、手动运行、查看历史 |
| 数据 | `~/.frago/data` 目录与产出物 | 查看或定位结果 |
| 文件 | 本机文件树 | 浏览项目文件 |
| 设置 | AI 服务商、Harness 工具、旁路与轻量 AI、资源包、外观 | 配置密钥与内核 |

### 决策卡与决策收件箱

决策卡会让正在运行的会话暂停，等你做出选择。卡片有四种形态：单选、多选、纯文本、选项加文本。每个选项都包含短标识、名称和选择后的后果，员工至多标出一个推荐项。

决策收件箱里的条目是非阻塞的。无人值守或定时任务用收件箱提交提案，这类会话不能发出交互式决策卡。驾驶舱会列出待处理的条目，方便你稍后查看。

## 与数字员工协作

### 两位预置员工

`hr` 负责定义新岗位，`personal-assistant` 负责日常统筹。两位员工在首次启动时就位，都能在「员工」页打开。在终端里可以用 `frago employee list` 查看全部岗位。

### 招新岗与换内核

可以请 `hr` 帮你设计岗位，也可以在终端创建：

```bash
frago employee hire researcher \
  --title "Researcher" --role-type execution --kernel-mode follow_main \
  --description "Collect and summarize sources" --scope "Read-only research"
```

每个岗位绑定一个执行内核。更换内核不会改动岗位定义：

```bash
frago employee bind researcher --kernel codex   # 把该岗位切换到 Codex
```

`--kernel-mode` 只在创建岗位时指定。`follow_main` 跟随全局主内核，`pinned` 固定使用指定的内核。完整内核名单与适配矩阵见 [Agent 内核](agent-cores.zh-CN.md)。

### 跨岗交接

```bash
frago employee discover --domain research            # 找到负责该知识域的岗位
frago employee invoke writer "Draft release notes"   # 受守卫约束的跨岗移交
frago employee ask researcher "Confirm this figure"  # 异步向同侪提问
```

在交互会话里，`invoke` 和 `ask` 默认异步返回，结果自动回到发起方。加 `--wait` 会等待答复。`~/.frago/data` 下的共享文件和会话历史承担上下文交接。

### 同岗分身

执行岗可以在自己的会话内，把并行任务拆给多个同岗分身。分身继承本岗语境与规矩，在独立目录里工作，完成后把结果交回父会话。上限是 `depth=1`：分身不能再分身，管理岗也不能发起分身。

```bash
frago employee clone --label "tests-a" --cwd ../wt-a "Add API tests"  # 在执行岗员工会话内发起（depth=1）
frago employee clone --label "tests-b" --async "Add UI tests"         # 异步分身，完成后自动回调
```

## 日常能力

### 真机浏览器

`frago browser` 默认走扩展桥，驱动已登录的 Chrome for Testing 配置目录。页面按彩色标签组管理，后台滚动不抢焦点。扩展没连上时，运行 `frago browser start`，报错 `-32003` 就是提示。全部参数与视觉工具见[浏览器支持](browser-support.zh-CN.md)。

```bash
frago browser start                                      # 启动扩展桥浏览器
frago browser navigate https://example.com --group work  # 打开或替换组内当前标签
frago browser screenshot ~/.frago/data/research/20261217-page/page.png --group work
```

### 虚拟桌面

`frago desktop` 运行一块可脚本控制的舞台，里面有 tmux 终端、浏览器窗口、图片、视频、幻灯片、字幕条和语音。演示与录制用它，不会占用你的桌面。

```bash
frago desktop status      # 查看舞台是否在运行
frago desktop up          # 启动舞台
frago desktop play '["rec start --name demo", "browser open https://example.com", "rec stop"]'
```

舞台的完整指令见 `frago book desktop-usage` 和[浏览器支持](browser-support.zh-CN.md)。

### 零 Token 配方

配方把一次跑通的探索写成代码，之后不再调用模型。安装包自带三个 Official 飞书配方：`feishu_console`、`feishu_send_message` 和 `feishu_stream_messages`。查找顺序是 User > Community > Official。

```bash
frago recipe list                          # 列出全部来源的配方
frago recipe list --source user            # 只看自己的配方（user|community|all）
frago recipe info feishu_console           # 查看元数据与参数
frago recipe run feishu_console --params '{"action":"status"}'
```

创建或修改配方：

```bash
frago recipe plan my_report --prompt "Build a weekly summary from local files"
frago recipe create my_report
frago recipe validate ~/.frago/recipes/atomic/system/my_report
```

配方运行在内核级路径隔离中（`bwrap` 或 `sandbox-exec`）。凭据和出站网络不在隔离范围内。完整的 workflow 语法与密钥处理见[配方系统](recipes.zh-CN.md)。

### 定时任务

定时任务按间隔或 cron 表达式运行配方、自然语言提示词或 shell 命令。

```bash
frago schedule add my_report --cron "0 8 * * *" --employee analyst --notify-on change
frago schedule list          # 列出全部定时任务
frago schedule run <id>      # 立即触发一次，不改动周期
frago schedule history <id>  # 查看历史运行记录
```

### 记忆、数据与知识域

跨会话记忆放在四个地方：

- 数据目录：`~/.frago/data/<主体>/<YYYYMMDD>-<slug>/`；用 `frago context data:<关键词>` 先找现成落点。
- 知识域：`frago def list`、`frago <域名> find` 和 `frago <域名> save`。
- 会话记忆：`frago session list`、`frago session search` 和 `frago session ask`。
- 待办：`frago todo list`、`frago todo add` 和 `frago todo done <id>`。

`frago session list --agent-type` 接受 `claude|opencode|codex|coreagent|agy|all`。`session search` 扫描 Claude Code、OpenCode、Codex 三个会话库。

```bash
frago context data:weekly-report
frago session list --agent-type claude
frago session search "pricing table decision" --days 30 --top 5
```

### 跨机结对与远程控制

跨机结对把两台机器上两个人的会话配成一对。远程控制用于向另一台 frago 实例（例如部署在服务器上的那台）发送任务。

```bash
frago team open                         # 发起结对并打印连接码
frago team join --team-code <code>      # 在另一台机器加入
frago team send --team-code <code> "Check the staging logs"
frago remote add prod --url <url> --token <token>
frago remote send prod "Run the nightly report"
```

### 用量与项目资源

`frago usage report` 合并三个来源的每日 Token 用量。`frago workspace` 从扫描根目录收集技能、记忆和项目文件，存入 `~/.frago/workspaces/`。

```bash
frago usage report                        # Daily token usage
frago workspace set-scan-roots ~/repos/   # Choose directories to scan
frago workspace list                      # List discovered projects
frago workspace collect --dry-run         # Preview what would be collected
```

## 按任务分组的命令速查

| 任务 | 命令 | 详情 |
|---|---|---|
| 日常启动 | `frago start`、`frago server status`、`frago doctor` | [安装指南](installation.zh-CN.md) |
| 数字员工 | `frago employee list/show/hire/bind/invoke/ask/clone` | [Agent 内核](agent-cores.zh-CN.md) |
| 浏览器 | `frago browser start/navigate/screenshot/stop` | [浏览器支持](browser-support.zh-CN.md) |
| 虚拟桌面 | `frago desktop status/up/play/slide/strap/say` | [浏览器支持](browser-support.zh-CN.md) |
| 配方 | `frago recipe list/info/run/plan/create/validate` | [配方系统](recipes.zh-CN.md) |
| 定时任务 | `frago schedule add/list/toggle/run/history/remove` | 本页 |
| 记忆 | `frago context data:`、`frago def list`、`frago session search/ask` | [关键概念](concepts.zh-CN.md) |
| 结对与远程 | `frago team open/join/read/send/verify`、`frago remote add/send/chat` | [服务端部署](server-deployment.zh-CN.md) |
| 实战剧本 | 端到端剧本 | [实战示例](examples.zh-CN.md) |
| 用量与项目资源 | `frago usage report`、`frago workspace collect` | 本页 |
| 健康检查 | `frago doctor`、`frago doctor --json` | 本页 |

## 故障排除

### 先用 frago doctor 体检

```bash
frago doctor           # 检查 uv、Python、CoreAgent、模型配置、8093 端口、浏览器、自启
frago doctor --json    # 供脚本读取的 JSON 输出
```

排查任何问题都先跑 `frago doctor`。它会指出哪项检查失败，以及修复用的命令。

### 常见问题修复

| 问题 | 修复办法 |
|---|---|
| 8093 端口被占用 | 运行 `frago server status`，再执行 `frago server stop` 和 `frago start` |
| 缺少模型服务商配置 | 打开 `#setup` 或「设置 → AI 服务商」，填写密钥，运行连通测试 |
| 浏览器扩展桥未就绪 | 运行 `frago browser start`，检查是否报错 `-32003` |
| 找不到配方 | 运行 `frago recipe list` 和 `frago recipe list --source all`，核对名称拼写 |
| 「数据」页看不到产出 | 确认 `~/.frago/data/<主体>/<YYYYMMDD>-<slug>/` 存在，刷新「数据」页 |
| 定时任务没有触发 | 运行 `frago schedule history <id>` 和 `frago schedule list`，检查开关状态 |
| 内核不可用 | 运行 `frago profile targets`；默认内核缺失时退出码为 3 |
| 用量报表为空 | 运行 `frago usage report --day <YYYY-MM-DD>`，检查三个来源会话库 |
| 项目资源缺失 | 运行 `frago workspace list`；用 `frago workspace set-scan-roots` 设置扫描根目录 |

## 下一步

- 理解整体模型：[关键概念](concepts.zh-CN.md)
- 对比各家内核：[Agent 内核](agent-cores.zh-CN.md)
- 跟做端到端剧本：[实战示例](examples.zh-CN.md)
- 部署到服务器：[服务端部署](server-deployment.zh-CN.md)
- 返回 [README](../README.zh-CN.md)
