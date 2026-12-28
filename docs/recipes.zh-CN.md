[English](recipes.md) · 简体中文 · [返回 README](../README.zh-CN.md)

# 零 Token 配方：确定性资产

**让智能体探索一次，之后零 Token 运行一千次。**

配方把一次探索出来的流程变成确定性资产。智能体读一次页面、找对选择器、固定参数、写下步骤，之后 `frago recipe run` 不用调用模型就能重复这项工作。

配方给你什么：

- **确定性输出。** 同样的输入得到同样的结果，多次运行之间没有模型漂移。
- **零 Token 成本。** 日常运行调用本地代码，不调用语言模型。
- **可读的文件。** 每个配方都是 `~/.frago/recipes/` 下的一个 `recipe.md` 加一个脚本。

## 四大核心能力

### 确定性执行

配方运行有一份固定契约。stdout 只承载纯数据；stderr 承载进度、警告和一行摘要。失败时 stdout 保持为空，退出码非零，stderr 以单独一行 `Error:` 结尾。完整日志用 `frago recipe executions --format json` 查看。

```bash
# 用 JSON 参数运行配方
frago recipe run feishu_send_message --params '{"chat_id": "oc_xxx", "text": "hello"}'

# 读取一次执行的完整日志
frago recipe executions --format json
```

现代 Python 配方继承 `frago_recipe` 的 `Recipe` 基类。每个 `mode_*` 方法返回一个对象，`Recipe.main()` 把它包装成标准结果消息。基类提供 `self.params`、`self.data_dir`、`self.store`、`self.fail`、`self.require`、`self.publish`、`self.open_page`、`self.ask`、`self.ask_frago` 和 `self.ask_ai`。

### 交互页面与 expose 开放

配方可以在 `/app/<recipe>/` 提供一个网页。把 `index.html`、`app.js`、`app.css` 放在配方的 `assets/` 目录下。配方调用 `self.publish(state)` 或 `frago recipe publish <name>` 发布页面要展示的内容；页面地址不会变化。

```bash
# 从标准输入发布页面状态，并打印页面地址
echo '{"rows": 3}' | frago recipe publish my_board

# 把文件里的状态发布到指定槽位
frago recipe publish my_board --slot weekly --state-file state.json

# 在 WebUI 中打开配方页面
frago recipe open my_board

# 查看或收回对外开放
frago recipe exposed
frago recipe unexpose my_board
```

`publish` 从标准输入或 `--state-file` 接收状态，存到 `~/.frago/app-state/<recipe>/<slot>.json`。`frago recipe open <name|url> [--slot <name>]` 在 WebUI 里为使用者打开页面。本地页面不需要 `expose`。

页面访问分三级，标在方法本身：

| 标记 | 谁可以调用 | 允许的操作 |
|---|---|---|
| `@export` | 其他配方经总线调用，以及配方自己的页面 | 只读 |
| `@action` | 仅配方自己的页面 | 允许写入 |
| 无标记 | 仅所有者 | 允许写入 |

`@action` 是权限，不是按钮样式。能打开页面的人都能在所有者机器上用所有者的凭据触发它。不要给会花钱或以所有者身份对外操作的 mode 标 `@action`。标了 `@action` 的 mode 必须读取 `self.store` 或 `self.data_dir`，否则 `validate` 失败。

`frago recipe expose` 面向向外部读者提供页面的多账号服务器。它设置两个相互独立的轴：

- **谁能打开页面：** `--public`、`--signed-in` 或 `--allow <account>`（可重复）。
- **他们看到谁的数据：** `--each-their-own`（默认）给每位已登录读者单独的数据槽位和目录。`--shared` 让指定的读者以只读方式查看配方自己的槽位。

```bash
# 向任意已登录账号开放页面，每位读者一个数据槽位
frago recipe expose my_board --signed-in

# 与两个指定账号共享一份只读结果
frago recipe expose my_board --allow a@example.com --allow b@example.com --shared
```

`--runnable` 已退役，执行时会报错并给出说明。页面是否有按钮由配方里的 `@action` 标记决定，每台机器一致。用 `--allow`、`--deny` 或 `--only` 修改已有开放设置时，只改动被点名的账号。

### 操作系统文件沙箱与数据共享

配方脚本运行在内核级文件沙箱里。Linux 用 `bwrap`，macOS 用 `sandbox-exec`。默认模式是 `enforce`，Windows 给出警告后直接放行。脚本只能写入本次运行的落点和 `~/.frago/recipe-data/<recipe>/`。家目录里的其他内容都在可见范围之外。

配方在沙箱内不能 `import frago`。`PYTHONPATH` 上只有 `frago_recipe` 基类。要调用另一个配方，走它的 CLI 命令并声明依赖：

```python
import subprocess

completed = subprocess.run(
    ["frago", "recipe", "run", "feishu_send_message", "--params", payload],
    capture_output=True,
    text=True,
    timeout=120,
)
```

调用了 `frago` 的脚本必须在 `recipe.md` 里声明 `uses_frago_cli: true`。缺少声明时 `validate` 会拒绝该配方。`self.ask_frago([...])` 是调用 frago 命令的另一条路径；总线返回 `code`、`stdout` 和 `stderr`。

调用 `gh`、`ffmpeg` 等外部命令的脚本只声明命令名：

```yaml
uses_commands: [gh, ffmpeg]
```

在每台机器上首次运行时，CoreAgent 会审计该命令：安装在哪里、读取哪些目录、配方是否可以读取这些目录。结果存在 `~/.frago/recipe-data/<recipe>/grants.json`，配方可以读，不能改。后续运行沿用这次授权。修改配方代码会触发重新审计。常驻服务启动时不做审计；在新机器上先手动跑一次 `frago recipe run`。

配方通过两条声明共享只读数据。生产方写 `shares: share/common` 暴露一个子路径。消费方写 `reads_common: [producer_name]` 读取它。`frago recipe reads` 列出两边并报告缺失的声明。

```yaml
# 生产方
shares: share/common

# 消费方
reads_common:
  - producer_name
```

`reads_common` 中的条目指向本机不存在的配方，或该配方没有声明 `shares` 时，`validate` 失败。`self.common_dir` 是只读的；`self.seed_dir` 复制一次后归消费方所有。配方在 WebUI 网格中的文件夹存在 `~/.frago/recipes/folders.json`，不写在 `recipe.md` 里。

### 凭据与密钥

在 `recipe.md` 的 `secrets:` 块里声明凭据。值存在 `~/.frago/recipes.local.json`，权限 `0600`。运行器按 schema 过滤这些凭据，以 JSON 对象的形式注入 `FRAGO_SECRETS` 环境变量。

```python
import json
import os

secrets = json.loads(os.environ.get("FRAGO_SECRETS", "{}"))
api_key = secrets.get("digest_api_key", "")
```

只通过标准输入写入密钥。命令行参数会留在 shell 历史和进程列表里，所以 `set-secret` 检测到终端标准输入时会报错拒绝：

```bash
# 通过标准输入安全写入
printf '%s' "$TOKEN" | frago recipe set-secret digest_api_key --recipe daily_digest

# 等价的子命令形式
printf '%s' "$TOKEN" | frago recipe secret set digest_api_key --recipe daily_digest
```

`secrets:` 支持为一个配方定义多个凭据槽位。在参数或渠道设置里传 `secret_profile`，运行器从 `recipes.local.json` 读取键 `<recipe>:<profile>`。随包的飞书配方用这个机制让一个配方服务多个机器人。

声明了 `secrets:` 的配方必须在脚本里引用 `FRAGO_SECRETS`，否则 `validate` 失败。从 `os.environ` 读取 `*_API_KEY`、`*_TOKEN`、`*_SECRET` 或 `*_PASSWORD` 也是错误。`.env` 文件只存非密钥配置。

## 配方文件布局

每个配方放在一个固定名称的目录里。

```text
~/.frago/recipes/
├── atomic/
│   ├── system/            # 单一用途配方与浏览器配方
│   └── chrome/            # 浏览器驱动的原子配方
├── workflows/             # 带 flow 块的多步配方
└── folders.json           # WebUI 文件夹归属

~/.frago/recipes.local.json   # 密钥值，权限 0600
```

一个配方目录内部：

```text
daily_digest/
├── recipe.md              # 元数据、输入、输出、流程
├── recipe.py              # runtime: python 的业务逻辑
└── assets/                # 可选页面文件：index.html、app.js、app.css
```

配方数据放在配方目录之外，位于 `~/.frago/recipe-data/<recipe>/`。数据目录在沙箱内可写。配方可以读自己的目录和数据目录；家目录里的其他内容都在可见范围之外。

## 两分钟快速上手

先跑一个随包配方。frago 自带三个官方飞书配方：`feishu_console`、`feishu_send_message` 和 `feishu_stream_messages`。

```bash
# 列出所有来源的配方
frago recipe list

# 查看随包发送配方的信息
frago recipe info feishu_send_message

# 带参数运行
frago recipe run feishu_send_message --params '{"chat_id": "oc_xxx", "text": "hello"}'
```

用标准的四步流程构建自己的配方：

```bash
# 1. 编写规格（智能体调用方要在后台运行这一步）
frago recipe plan daily_digest --prompt "Send a short digest to a Feishu chat"

# 2. 按规格生成模板
frago recipe create daily_digest

# 3. 填写业务逻辑，然后校验
frago recipe validate ~/.frago/recipes/workflows/daily_digest

# 4. 运行
frago recipe run daily_digest --params '{"chat_id": "oc_xxx", "material": "today"}'
```

`plan` 和 `create` 会等 worker 写完文件，期间阻塞。智能体调用方必须在后台启动它们。`create` 的 `--prompt` 形式仍会先写一份规格，不会跳过规格。

### 示例：现代 Workflow 配方

这个示例在 v1.5.154 上能通过 `frago recipe validate`。它用 `flow:` 声明工作流，通过 `subprocess` 调用随包的 `feishu_send_message` 配方，设置 `uses_frago_cli: true`，并从 `FRAGO_SECRETS` 读取声明的密钥。

`~/.frago/recipes/workflows/daily_digest/recipe.md`：

```yaml
---
name: daily_digest
type: workflow
runtime: python
version: "1.0.0"
description: "Send a short digest message through feishu_send_message"
title:
  zh-CN: "每日摘要"
  en: "Daily Digest"
use_cases:
  - "Send a short digest to a Feishu chat on a schedule"
output_targets:
  - stdout
inputs:
  chat_id:
    type: string
    required: true
    description: "Target Feishu chat_id"
  material:
    type: string
    required: true
    description: "Text to summarize and send"
outputs:
  message_id:
    type: string
    description: "Message ID returned by feishu_send_message"
dependencies:
  - feishu_send_message
secrets:
  digest_api_key:
    type: string
    required: true
    description: "API key used by the digest script"
uses_frago_cli: true
flow:
  - step: 1
    action: "validate_input"
    description: "Check that chat_id and material are present"
    inputs:
      - source: "params.chat_id"
      - source: "params.material"
  - step: 2
    action: "send_digest"
    description: "Call feishu_send_message with the composed digest"
    recipe: "feishu_send_message"
    inputs:
      - source: "params.chat_id"
      - source: "params.material"
    outputs:
      - name: "message_id"
        type: "string"
---
```

`~/.frago/recipes/workflows/daily_digest/recipe.py`：

```python
# frago-recipe/1
# 本文件由 frago recipe create 生成。能力建在基类 Recipe 上，
# 落点、消息、跨模块调用、页面发布都走基类。规范：frago book recipe-creation
from __future__ import annotations

import json
import os
import subprocess

from frago_recipe import Recipe


class DailyDigest(Recipe):
    name = "daily_digest"
    version = "1.0.0"
    default_mode = "run"

    def mode_run(self) -> dict:
        self.require("chat_id", "material")
        secrets = json.loads(os.environ.get("FRAGO_SECRETS", "{}"))
        api_key = secrets.get("digest_api_key", "")
        if not api_key:
            raise self.fail("digest_api_key is missing from FRAGO_SECRETS")
        digest = f"[daily digest] {self.params['material']}"
        payload = json.dumps({
            "chat_id": self.params["chat_id"],
            "text": digest,
        })
        completed = subprocess.run(
            ["frago", "recipe", "run", "feishu_send_message", "--params", payload],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if completed.returncode != 0:
            raise self.fail(completed.stderr.strip() or "feishu_send_message failed")
        result = json.loads(completed.stdout)
        return {"message_id": result.get("message_id", "")}


DailyDigest.main()
```

`# frago-recipe/1` 头必须留在前十二行内。`validate` 读取它，然后检查类是否继承 `Recipe`、`name` 是否与目录名一致、是否至少有一个 `mode_*` 方法，以及文件底部是否有 `<Class>.main()`。

## 三级查找与校验

配方按固定来源顺序解析：

| 优先级 | 来源 | 位置 | 内容 |
|---|---|---|---|
| 1 | 用户 | `~/.frago/recipes/` | 你创建或本地安装的配方 |
| 2 | 社区 | `~/.frago/community-recipes/` | 从社区仓库安装的配方 |
| 3 | 官方 | `src/frago/resources/recipes/` | 随包的 `feishu_console`、`feishu_send_message`、`feishu_stream_messages` |

两个来源有同名配方时，优先级高的来源生效。`frago recipe list --source` 接受 `user`、`community` 或 `all`。默认的 `all` 包含官方配方。`--source` 没有 `official` 取值。`info`、`run`、`schedule` 和 `uninstall` 命令只接受 `user` 或 `community`。

### validate 检查项

| 检查项 | 失败条件 |
|---|---|
| Frontmatter | YAML 无法解析或缺少必填字段 |
| 名称与版本 | `name` 含非法字符；`version` 不是 `1.0` 或 `1.0.0` |
| 脚本文件 | 声明的 runtime 对应的脚本不存在或有语法错误 |
| 依赖 | 工作流依赖没有在本机注册 |
| 流程 | 工作流缺少 `flow`，或步骤缺少 `step`、`action`、`description` |
| 密钥 | 出现硬编码的凭据读取，或声明了 `secrets:` 却没使用 `FRAGO_SECRETS` |
| 数据位置 | 脚本自行拼出数据路径，或写入平台目录 |
| 模块契约 | 带标记的文件缺少 `Recipe`、匹配的 `name`、mode 或 `<Class>.main()` |
| 共享读取 | `reads_common` 指向没有声明 `shares` 的配方 |
| 隔离 | 写入路径超出可见范围，或调用 `frago` 却没声明 `uses_frago_cli` |
| 页面审计 | 对绝对路径或从家目录推导的写入位置给出警告 |

`validate` 把阻塞性问题报告为错误并以非零状态退出。页面审计问题在本机是警告；页面对外开放给其他读者时，`frago recipe expose` 会因这些问题阻塞。

## 命令参考

全部 25 个 `frago recipe` 子命令，按生命周期分组。完整参数列表运行 `frago recipe <command> --help`。

### 创建与校验

| 命令 | 用途 |
|---|---|
| `plan <name> --prompt\|--prompt-file` | 通过 worker 生成 `spec.md` |
| `create <name> [--prompt\|--spec]` | 按规格生成配方模板 |
| `validate <path> [--format json]` | 检查字段、契约、密钥和隔离 |

### 发现与运行

| 命令 | 用途 |
|---|---|
| `list [--source user\|community\|all]` | 按来源和类型列出配方 |
| `info <name> [--source user\|community]` | 显示元数据、输入和输出 |
| `run <name> --params <json>` | 执行配方；支持 `--env`、`--timeout`、`--async` |
| `schedule <name> --interval <duration>` | 安排定时运行，可选 `--max-runs` |
| `executions [--recipe <name>] [--format json]` | 列出最近的执行 |
| `execution <id>` | 查看单次执行记录及其数据 |
| `cancel <id>` | 取消正在运行的执行 |

前台配方默认超时为 300 秒。如果配方声明 `daemon: true`，省略 `--timeout` 时不设此超时；显式传入 `--timeout N` 仍然生效，`--timeout 0` 表示不限时。常驻配方建议使用 `frago daemon` 托管。异步及定时执行的默认超时保持不变。

### 页面与共享

| 命令 | 用途 |
|---|---|
| `publish <name>` | 从标准输入或 `--state-file` 发布页面状态 |
| `open <name\|url> [--slot <name>]` | 在 WebUI 中打开配方页面 |
| `expose <name>` | 设置谁可以打开页面以及看到谁的数据 |
| `unexpose <name>` | 把页面从公网收回 |
| `exposed` | 列出已开放的页面及其访问设置 |
| `folder` | 管理 WebUI 文件夹：`list`、`add`、`rename`、`icon`、`move`、`rm`、`put`、`take` |

### 密钥与数据

| 命令 | 用途 |
|---|---|
| `secret set <key> [--recipe <name>]` | 通过标准输入写入密钥 |
| `set-secret <key> [--recipe <name>]` | 同一次标准输入写入的顶层形式 |
| `reads` | 显示 `shares` 与 `reads_common` 声明及问题 |
| `data-migrate [--apply] [--audit]` | 审计或把旧数据复制到当前布局 |

### 社区

| 命令 | 用途 |
|---|---|
| `install <source>` | 安装 `community:<name>` 或本地目录 |
| `uninstall <name>` | 做完依赖检查后移除用户或社区配方 |
| `update <name> \| --all` | 从来源重新拉取已安装的配方 |
| `search [query]` | 搜索社区仓库 |
| `share <name>` | 向社区仓库提交拉取请求 |

## 环境变量与密钥

![环境变量优先级](images/frago-env-priority.jpg)

环境变量按优先级从高到低解析：

1. 命令行的 `--env KEY=VALUE`
2. 工作流共享变量
3. 项目级 `.frago/.env`
4. 用户级 `~/.frago/.env`
5. 系统环境
6. `recipe.md` 中声明的默认值

`env:` 块声明预期变量和默认值：

```yaml
env:
  REPORT_TZ:
    required: false
    default: "Asia/Shanghai"
    description: "Timezone used in report headings"
```

凭据不走 `.env` 或 `--env`。它们使用 `secrets:` schema、`recipes.local.json` 和 `FRAGO_SECRETS` 这条独立通道。运行器在合并环境之后注入 `FRAGO_SECRETS`，所以 `.env` 文件无法覆盖它。

对工作流配方，一个步骤设置的共享变量对后续步骤可见。单次运行覆盖用 `--env`，需要记录的默认值用 `env:`。`.env` 文件留给时区、区域设置或功能开关这类非密钥设置。

## 故障排查

| 现象 | 原因 | 修复 |
|---|---|---|
| `validate` 提示缺少 `uses_frago_cli` | 脚本调用了 `frago` 但没有声明 | 在 `recipe.md` 里添加 `uses_frago_cli: true` |
| `validate` 提示从未引用 `FRAGO_SECRETS` | 声明了 `secrets:` 但脚本没有使用 | 从 `FRAGO_SECRETS` 读取 JSON |
| `validate` 提示依赖的配方不存在 | 工作流指向本机没有的配方 | 安装该依赖或改正名称 |
| `validate` 拒绝 `reads_common` | 生产方不存在或没有声明 `shares` | 给生产方添加 `shares: <subpath>` |
| 配方无法导入 `frago` | 沙箱把 frago 挡在可见范围之外 | 通过 `subprocess` 调用子配方并声明 `uses_frago_cli` |
| 某个库写缓存失败 | 缓存路径在沙箱可见范围之外 | 在导入前把它的缓存变量指向 `self.data_dir` |
| 声明的命令在新机器上失败 | 还没有审计授权 | 手动运行一次 `frago recipe run` 触发审计 |
| 页面打开后空白 | 配方从未发布过状态 | 先运行配方或 `frago recipe publish` |
| `expose` 拒绝页面 | 页面审计发现了阻塞性路径 | 去掉绝对路径和从家目录推导的写入 |
| `list` 传 `--source` 的 `official` 值失败 | 只接受 `user`、`community` 和 `all` | 用 `--source all`，再按输出中的来源筛选 |

`frago book` 提供详细的编写规则：`recipe-creation`、`recipe-fields`、`recipe-authoring`、`interactive-recipe`、`recipe-expose` 和 `must-recipe-data`。

## AI 优先设计摘要

配方是为智能体创建和操作而设计的：

- **每个配方一份契约。** 所有配方使用相同的元数据字段、相同的基类和相同的输出形态。
- **先校验再执行。** `validate` 捕获字段错误、缺失声明、密钥泄露和沙箱违规。
- **磁盘上的纯文件。** 配方、状态和日志都是可读的 JSON、YAML 和 Python 文件。
- **明确的边界。** 沙箱限制文件路径，`secrets:` 限制凭据，`@export` 限制跨配方调用。
- **确定性的重复运行。** 智能体探索一次；定时运行不消耗 Token。

## 相关文档

- [概念](concepts.zh-CN.md) — 数字员工、共享上下文与护栏
- [使用指南](user-guide.zh-CN.md) — 日常命令与驾驶舱导航
- [浏览器支持](browser-support.zh-CN.md) — 已登录浏览器与虚拟桌面舞台
- [开发者指南](developer.zh-CN.md) — 源码地图与驱动契约
- [服务端部署](server-deployment.zh-CN.md) — 多账号页面与生产环境托管
