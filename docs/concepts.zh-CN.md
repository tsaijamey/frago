# 关键概念

简体中文 · [English](concepts.md) · [返回 README](../README.zh-CN.md)

frago 是一套跑在本机上的 Agent OS，常驻的数字员工是它的核心主体。本文梳理核心实体、它们之间的关系，以及操作这些实体的命令。所有路径和命令均与 v1.5.154 一致。

```mermaid
flowchart TB
    C["主理人驾驶舱"] --> E["数字员工"]
    E --> P["常驻岗位 (+R)"]
    E --> K["可换内核 (~R)"]
    K --> K1["CoreAgent"]
    K --> K2["Claude Code / Codex"]
    K --> K3["OpenCode / Antigravity"]
    P --> L["工作台账与数据"]
    L --> D["~/.frago/data"]
    L --> G["知识与记忆"]
    E --> W["浏览器与虚拟桌面"]
    E --> R["零 Token 配方"]
    E --> Q["决策卡"]
```

读图顺序自上而下。你在驾驶舱里统筹；每位员工拥有常驻岗位、工作台账和共享本机文件，底层内核和工具可以随时更换。

## 1. 数字员工

聊天窗口一关，任务上下文就断了。数字员工跨会话保留岗位名称、职责范围、数据目录和工作台账。frago 首次启动会预置两位员工：`hr` 负责定义新岗位，`personal-assistant` 负责日常事务。

### 常驻岗位与可换内核

岗位是长期稳定的一半，记为 `+R`：职责、边界、数据槽位、知识域和可用配方都写在这里。内核是可替换的一半，记为 `~R`：实际执行这一轮任务的模型或命令行智能体。更换内核时，岗位定义、工作台账和本机文件都不需要重写。

### 工作台账与跨岗交接

每位员工维护一本工作台账，记录名下产出物和未完成事项。`frago employee ledger <post>` 查看台账，`frago employee sync-ledger <post>` 重新扫描 `~/.frago` 并登记新增资源。遇到跨岗事务，员工先用 `frago employee discover --domain <domain>` 找到责任人，再用 `frago employee ask` 发起异步协查，或用 `frago employee invoke` 发起受守卫约束的正式移交。结果回到发起方会话，`~/.frago/data` 下的文件把上下文交给下一棒。

### 同岗分身

执行岗可以把并行任务拆给多个同岗分身。分身由执行岗员工在自己的会话内发起，继承本岗语境与规矩，在独立目录（例如自己的 `git worktree`）里工作。完成后，分身把结果交回父会话。上限是 `depth=1`：分身不能再分身，管理岗也不能发起分身。

```bash
frago employee list                                   # 查看在岗员工
frago employee discover --domain research             # 找到负责该知识域的岗位
frago employee invoke <post> "..."                    # 受守卫约束的跨岗移交
frago employee ask <post> "..."                       # 异步向同侪提问
frago employee clone --label "auth-tests" --cwd ../wt-auth "..."  # 在执行岗员工会话内发起（depth=1）
```

### 一件任务从开始到结束

1. 你在驾驶舱里打开一个岗位，或用 `frago employee invoke` 调用它。
2. 岗位加载职责范围、数据槽位和规矩，把这一轮交给绑定的内核。
3. 内核使用浏览器、虚拟桌面舞台、配方和共享文件完成任务。
4. 遇到岔路时，员工递出决策卡；否则把产出写到 `~/.frago/data` 下。
5. 工作台账登记新产出物，结果回到发起方会话。

## 2. 可换内核

岗位不绑死任何一家厂商。五个活跃内核运行在同一套契约之上：内置的 `CoreAgent`、`Claude Code`、`Codex`、`OpenCode` 和 `Antigravity`（`agy`）。`CoreAgent` 是默认内核，不需要外部命令行工具。五家都支持通过 `frago profile` 激活。

两个全局槽位决定默认内核。`main_agent_kernel` 默认是 `coreagent`，`worker_agent_kernel` 默认是 `follow_main`。选定的内核不可用时，frago 以退出码 3 报错并给出修复路径，不会静默换核。

岗位在创建时用 `--kernel-mode pinned|follow_main` 决定绑定模式，之后用 `frago employee bind <id> --kernel <core>` 更换绑定的内核。处于 `follow_main` 模式的岗位跟随全局主内核，处于 `pinned` 模式的岗位保留自己指定的内核。

本体定义了七个正交能力切面，每个内核适配层都要实现：`identity_probe`、`lifecycle_action`、`transcript_sync`、`awaiting_input_probe`、`busy_probe`、`context_watermark` 和 `hook_injection`。每个切面按 native、adapted、fallback 三档适配。逐家内核的适配矩阵见 [Agent 内核](agent-cores.zh-CN.md)。

### 内核槽位与切换

两个全局槽位保存默认值，`frago profile default` 用于读取或设置它们。

| 槽位 | 默认值 | 含义 |
|---|---|---|
| `main_agent_kernel` | `coreagent` | 交互会话使用的内核 |
| `worker_agent_kernel` | `follow_main` | 工作轮次使用的内核；跟随主槽位 |

```bash
frago profile list                            # Show saved API profiles
frago profile targets                         # Show kernels available on this machine
frago profile default                         # Read the current default kernel
frago employee bind researcher --kernel codex  # Rebind one post without editing it
```

`frago profile targets` 还会说明某个内核为什么不可选。任务需要另一家命令行工具时，重新绑定岗位即可；岗位定义、工作台账和文件都不变。

## 3. 明文文件里的共享上下文

记忆保存在本机明文文件里，不关在封闭的聊天记录中。四类共享上下文各管一件事：

- **数据目录**：产出统一写入 `~/.frago/data/<主体>/<YYYYMMDD>-<slug>/`，两层缺一不可。新建目录前先跑 `frago context data:<关键词>` 查有没有现成落点。
- **知识域**：按域保存结构化经验。用 `frago def list`、`frago <域名> find` 和 `frago <域名> save --name=<文档名> --data='{...}' --content='[...]'`。
- **会话记忆**：`frago session list`、`frago session search`、`frago session ask` 和 `frago session read`。搜索覆盖 Claude Code、OpenCode、Codex 三个会话库。
- **待办**：`frago todo add`、`frago todo list` 和 `frago todo done <id>`，每条待办一个 JSON 文件。

![两支团队通过本机文件共享上下文](images/compare-crew-context-zh.png)

每位员工都直接读写这些文件。跨岗交接传的是文件路径和会话记录，下一棒直接从上一棒的产出继续。

### 共享上下文命令

```bash
frago context data:release-notes                          # Find an existing data folder
frago def list                                            # List knowledge domains
frago session search "launch checklist" --days 30 --top 5  # Search past sessions
frago todo add "Review the pricing page"                  # Capture a follow-up
frago employee ledger personal-assistant                  # Show an employee's ledger
frago employee sync-ledger personal-assistant             # Rescan ~/.frago for new artifacts
```

交接传的是路径，不是隐藏状态。任何员工、内核或终端会话都能接手同一个目录继续工作。

## 4. 两个工作空间与决策卡

### 真机浏览器与虚拟桌面

`frago browser` 通过扩展桥驱动已登录的浏览器。默认使用 Chrome for Testing，取不到时回退到本机已安装的浏览器。页面按彩色标签组管理，后台操作不抢焦点，传 `scroll --activate` 才把页面切到前台。`frago desktop` 驱动虚拟桌面舞台，支持 tmux、浏览器、图片、视频、HTML 幻灯片、字幕条、语音、镜头移动和录制的分镜脚本。CDP 端口只开放 9222 和 9223。

### 决策卡与决策收件箱

需要业务判断的路口，员工调用 `frago app ask` 递出一张决策卡。卡片有四种组件：`single-choice`、`multi-choice`、`text-answer` 和 `choice-and-text`。选项格式是 `KEY|短名|后果`，至多标一个推荐项。无人值守或定时会话用 `frago app propose` 把非阻塞提案放进决策收件箱。定时会话不允许发出交互式决策卡。

```bash
frago app ask single-choice --question "Ship to beta?" \
  --option "A|Yes|Enable beta users today" --option "B|No|Hold for one week" --recommended A
frago app propose single-choice --question "Publish the updated pricing copy?" \
  --why "Low risk, can wait" \
  --option "A|Publish|Update public pricing copy" --option "B|Hold|Keep current draft" --recommended A
```

## 5. 零 Token 配方与规则复核

### 探索一次，写成代码

第一次运行由数字员工调用模型探索。流程跑通后，用 `frago recipe plan`、`frago recipe create` 和 `frago recipe validate` 把它写成可执行代码。之后每次重跑都不消耗 Token，结果保持一致。配方运行在内核级路径隔离中（Linux 用 `bwrap`，macOS 用 `sandbox-exec`），凭据和出站网络不在隔离范围内。

配方来源按 User > Community > Official 的顺序查找。安装包自带三个 Official 飞书配方：`feishu_console`、`feishu_send_message` 和 `feishu_stream_messages`。`frago recipe list --source` 只接受 `user`、`community` 或 `all`。

### 规则、钩子与 LightAgent

后台有两层复核。静态规则放在 `~/.frago/hook/builtin-rules.json` 和 `~/.frago/hook-rules.json`，毫秒级匹配事件，用 `frago hook-rules` 管理。LightAgent 在三个时刻把最近几轮会话连同规则、book 和知识域索引交给一个低成本模型：提交提示词之前、一轮结束时、执行否决之前。开关在 `~/.frago/config.json` 的 `hook_review.enabled`，`FRAGO_REVIEW=off` 可在单个会话内覆盖。

### 配方与守卫命令

```bash
frago recipe list                          # List recipes across all sources
frago recipe list --source user            # Only your recipes (user|community|all)
frago recipe info feishu_console           # Show metadata and parameters
frago recipe run feishu_console --params '{"action":"status"}'
frago recipe plan my_report --prompt "Build a weekly summary from local files"
frago recipe create my_report
frago recipe validate ~/.frago/recipes/atomic/system/my_report
frago hook-rules list                      # Show static hook rules
```

配方是保存在 `~/.frago/recipes/` 下的可审查代码。不要把密钥写进配方文件，改用密钥存储传入。

## 6. 跨出单机

| 能力 | 命令 | 作用 |
|---|---|---|
| 定时任务 | `frago schedule` | 按 cron 或间隔运行配方、提示词或命令，可绑定员工 |
| 跨机结对 | `frago team` | 经中继把两台机器上两个人的会话结成一个 team |
| 远程控制 | `frago remote` | 向另一台 frago 实例发送任务并读取回复 |
| 消息渠道 | `frago channel` | 把飞书等渠道接到数字员工 |
| 用量账本 | `frago usage report` | 合并三个来源的每日 Token 用量 |
| 项目资源 | `frago workspace` | 从扫描根目录收集技能、记忆和项目文件 |

### 定时、结对与远程

```bash
frago schedule add my_report --cron "0 8 * * *" --employee analyst --notify-on change
frago team open                                         # Start a pair and print the join code
frago remote add prod --url <url> --token <token>       # Save another frago instance
frago usage report                                      # Daily token usage from three sources
frago workspace collect --dry-run                       # Preview collected project resources
```

定时任务可以绑定员工并在内容变化时通知。远程实例把一条任务交给另一台 frago 的主理人助理并等待回复。第二台机器的配置步骤见[服务端部署](server-deployment.zh-CN.md)。

## 7. 与邻近概念的区别

| 邻近概念 | 它是什么 | frago 的不同 |
|---|---|---|
| Skill | 给智能体的方法论文档 | frago 把它放进有台账的岗位里运行，并配合可执行配方 |
| 工作流编排器 | 拖拽节点画出的流程图 | frago 配方从一次观察到的运行中生成脚本，不需要维护流程图 |
| RAG | 对文档分块的向量检索 | frago 用明文文件和结构化知识域，由智能体直接阅读 |
| 多智能体框架 | 在一个脚本里用提示词定义角色 | frago 岗位持久保存在磁盘上，配有数据目录、规矩和有界分身 |

## 8. 概念速查表

| 概念 | 解决什么问题 | 核心命令 | 保存位置 |
|---|---|---|---|
| 数字员工 | 持续负责一项长期工作 | `frago employee list` | `~/.frago/employees/` |
| 常驻岗位 (+R) | 长期稳定的职责与边界 | `frago employee hire` | `~/.frago/employees/` |
| 可换内核 (~R) | 换模型不丢岗位 | `frago employee bind <id> --kernel <core>` | 岗位配置 |
| 工作台账 | 记录名下产出物 | `frago employee ledger <post>` | `~/.frago/` |
| 同岗分身 | 有上限的并行工作 | `frago employee clone` | 独立工作目录 |
| 共享上下文 | 跨会话记忆 | `frago context data:<关键词>` | `~/.frago/data/` |
| 知识域 | 可复用的结构化经验 | `frago def list` | 知识域文件 |
| 决策卡 | 路口的一次清晰选择 | `frago app ask` | 会话界面 |
| 零 Token 配方 | 不耗模型成本地重跑 | `frago recipe run` | `~/.frago/recipes/` |
| 真机浏览器 | 在已登录页面里工作 | `frago browser navigate` | 浏览器配置目录 |
| 定时任务 | 按时间运行工作 | `frago schedule add` | 定时任务配置 |
| 跨机结对 | 跨机器配对会话 | `frago team open` | 中继会话 |
| 虚拟桌面 | 可脚本控制的舞台与录制 | `frago desktop up` | 舞台运行时 |
| 用量账本 | 每日 Token 汇总 | `frago usage report` | 用量记录 |

**下一步**：[使用指南](user-guide.zh-CN.md) · [Agent 内核](agent-cores.zh-CN.md) · [架构北极星图](architecture-north-star.zh-CN.md) · [返回 README](../README.zh-CN.md)
