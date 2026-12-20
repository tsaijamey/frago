# frago Agent OS 实战剧本

[English](examples.md) · [返回 README](../README.zh-CN.md)

六个剧本覆盖本机 Agent OS 的核心循环：招数字员工、跨岗交接、并行分身、用已登录的真机浏览器采数、把探索固化成零 Token 配方，以及跨会话找回记忆并跨机结对。

每个剧本都按同一结构展开：

- **场景**——什么时候用得上。
- **主理人说的话**——在驾驶舱或员工会话里说的一句话。
- **看到什么**——哪些界面会发生变化。
- **产出路径**——事后可以直接打开的文件。
- **命令**——与当前 CLI 一致的折叠命令块。

各剧本共用的位置：

| 路径 | 内容 |
|---|---|
| `~/.frago/data/<主体>/<YYYYMMDD>-<slug>/` | 共享上下文与数据文件 |
| `~/.frago/recipes/` | 用户配方及其脚本 |
| `~/.frago/sessions/` | 覆盖各执行内核的可搜索会话备份 |
| `~/.frago/employees/` | 员工岗位定义与工作台账 |

第一个剧本之前先做两项检查：

```bash
frago doctor
frago employee list
```

驾驶舱地址是 `http://127.0.0.1:8093`。命令失败时先运行 `frago doctor`。更深入的参考见[使用指南](user-guide.zh-CN.md)、[配方](recipes.zh-CN.md)、[浏览器支持](browser-support.zh-CN.md)与[服务端部署](server-deployment.zh-CN.md)。

## 剧本 1：让 hr 招新员工并交付成果

**开始之前。** 先完成 `#setup`，配置好模型 Provider。驾驶舱会停在「员工」页。

**场景。** 全新安装自带 `hr` 与 `personal-assistant`。你需要一位竞品分析师，今天就要交出第一份报告。

**主理人说的话。** 打开「员工」页，选中 `hr`，输入：「帮我招一位竞品分析师，盯三家产品的官网定价，今天先交一份对比表。」

**看到什么。** `hr` 创建员工卡片、划定职责范围，并把首个任务交给新岗位。任务时间线会显示计划、读取的文件与报告草稿。

**产出路径。** `~/.frago/data/market-research/<YYYYMMDD>-competitor-pricing/`

**下一步试试。** 明天重新打开这位员工，从工作台账继续，不用重新交代背景。

**在驾驶舱里核对。** 「员工」页显示 `market-analyst` 的执行内核模式与职责范围；「任务」页显示首个任务的时间线。

<details>
<summary><b>命令</b></summary>

```bash
# 查看预置招募员工与现有岗位
frago employee list
frago employee show hr

# 招一个执行岗
frago employee hire market-analyst \
  --title "Competitor Analyst" \
  --role-type execution \
  --kernel-mode follow_main \
  --description "Track pricing for three products" \
  --scope "market-research" \
  --domain market-research

# 确认岗位，然后交付首个任务
frago employee show market-analyst
frago employee context market-analyst
frago employee invoke market-analyst "Build a pricing comparison table for three products" --wait

# 查看工作台账并定位共享数据目录
frago employee ledger market-analyst
frago employee data market-analyst
frago context data:competitor-pricing

# 让 hr 为新岗位规划一份周期摘要
frago employee ask hr "Draft a weekly pricing digest for market-analyst"
```

</details>

## 剧本 2：同岗分身并发攻坚

**开始之前。** 在驾驶舱里打开一个执行岗员工的会话。分身命令不是终端里的独立命令。

**场景。** 一位开发员工负责三个模块，任务可以清晰拆分，每个分支都需要独立的工作目录。

**主理人说的话。** 在开发员工会话里说：「认证、导出、账单这三个模块并行推进，各自开一个独立目录，做完回报。」

**看到什么。** 会话树里出现父任务与三个分身。每个分身沿用同一套岗位规则，在各自的 `git worktree` 里工作，完成后回报父会话。

**产出路径。** 各 worktree 位于 `../frago-wt-*`，报告位于 `~/.frago/data/<主体>/<YYYYMMDD>-<slug>/`

**边界。** 同岗分身只能由执行岗数字员工在其会话内发起。深度封顶为 `depth=1`：分身不能再分身，管理岗不能分身。在终端直接运行会以退出码 3 结束。

**在驾驶舱里核对。** 「任务」页显示父会话与三个子会话，各自带有 worktree 路径；父会话的工作台账会汇总它们的报告。

<details>
<summary><b>命令</b></summary>

```bash
# 在执行岗数字员工会话内运行。
# 由执行岗在其会话内发起；depth=1 表示分身不能再分身。
git worktree add ../frago-wt-auth -b feat/auth
git worktree add ../frago-wt-export -b feat/export
git worktree add ../frago-wt-billing -b feat/billing

# 三个分身：两个异步带回调，一个阻塞等待
frago employee clone --label AUTH --cwd ../frago-wt-auth --async "Implement auth middleware and tests"
frago employee clone --label EXPORT --cwd ../frago-wt-export --async "Implement CSV export and tests"
frago employee clone --label BILLING --cwd ../frago-wt-billing --wait "Implement billing summary and tests"

# 更长的任务书可以从文件读取，并显式设置超时
frago employee clone --label EXPORT --prompt-file export-task.md \
  --cwd ../frago-wt-export --async --timeout 1800

# 在父会话里检查 worktree
git worktree list
frago employee ledger developer

# 查看分身参数与岗位记录
frago employee clone --help
frago employee show developer
```

</details>

## 剧本 3：跨岗接力与决策卡拍板

**开始之前。** 需要有一个可以交接的岗位，例如剧本 1 的 `market-analyst`，以及一个用于提问的同伴岗位。

**场景。** 调研产出了竞品定价表，开发那边有个问题要快速确认，还有一个数据源选择需要你拍板。

**主理人说的话。** 对 `personal-assistant` 说：「让市场分析把竞品定价整理成表；开发那边确认导出接口；如果数据源要二选一，给我一张决策卡。」

**看到什么。** 时间线依次显示异步交接、同伴问答和一张决策卡，卡上有选项 A、选项 B 与推荐项。你点选后工作继续。无人值守会话里，同样的请求会进入决策收件箱。

**产出路径。** `~/.frago/data/market-research/<YYYYMMDD>-competitor-pricing/`

**为什么可行。** 交接传递的是文件路径与会话历史，而不是粘贴上下文。决策卡记录选择、理由与后果。

**在驾驶舱里核对。** 父会话按顺序显示交接结果、同伴回答与你的卡片选择；决策收件箱保留未阻塞流程的提案。

<details>
<summary><b>命令</b></summary>

```bash
# 找到负责该主题的岗位，然后交接并向同伴提问
frago employee discover --domain market-research
frago employee invoke market-analyst "Turn competitor pricing into a markdown table" --async
frago employee ask developer "Is the export endpoint still available?" --wait

# 带两个选项的阻塞式决策卡
frago app ask single-choice \
  --question "Which source should the pricing table trust?" \
  --why "Official pages are public; channel quotes need confirmation." \
  --option "A|Official public pages|Free to verify, may lag promotions" \
  --option "B|Channel quote sheet|Accurate but needs a sales contact" \
  --recommended A

# 无人值守运行用的非阻塞提案
frago app propose single-choice \
  --question "Publish the table to /app?" \
  --option "A|Publish|Visible to signed-in readers" \
  --option "B|Keep local|No page yet"

# 交接完成后查看双方岗位与工作台账
frago employee show market-analyst
frago employee show developer
frago employee ledger market-analyst
```

</details>

## 剧本 4：用已登录真机浏览器后台采数

**开始之前。** 先启动一次扩展桥并确认扩展已连接。首次执行 `frago browser start` 会按需拉取 Chrome for Testing。

**场景。** 定价页需要你的登录态，但你不想让一个可见窗口在你工作时抢走焦点。

**主理人说的话。** 「用我登录好的浏览器把三家官网的价格抓下来，截图存进调研目录，别抢我的鼠标。」

**看到什么。** 一个彩色标签组打开并在后台工作。导航、滚动与截图都留在这个标签组里，不会激活标签页。高亮停留在你指定的元素上。

**产出路径。** `~/.frago/data/market-research/<YYYYMMDD>-competitor-pricing/`

**更多能力。** 需要 `frago desktop` 的脚本化舞台演示时，见[浏览器支持](browser-support.zh-CN.md)。

**在驾驶舱里核对。** 「桌面」页列出带彩色标签的 `research` 标签组；「文件」页显示保存的截图。

<details>
<summary><b>命令</b></summary>

```bash
# 启动扩展桥，并在命名标签组里工作
frago browser start
frago browser navigate https://example.com/pricing --group research
frago browser get-content --group research ".price"
frago browser screenshot --group research ~/.frago/data/market-research/pricing.png --full-page
frago browser highlight --group research ".price" --color "#FF6B6B"

# 后台操作：滚动、检查并列出标签组里的标签页
frago browser scroll --group research down
frago browser exec-js --group research "document.title" --return-value
frago browser list-tabs --group research
frago browser detect --group research
frago browser get-title --group research
frago browser status
frago browser groups

# 动态价格出现前先等待
frago browser wait --group research 2
frago browser click --group research ".load-more"

# 代理认证参数是全局参数，放在子命令之前
frago --proxy-host 127.0.0.1 --proxy-port 7890 \
  --proxy-username "$PROXY_USER" --proxy-password "$PROXY_PASS" browser start

frago browser stop
```

</details>

## 剧本 5：探索一次，写成零 Token 定时配方
**场景。** 你在聊天会话里先探索一次数据源。步骤稳定后，同样的步骤应该每天早上运行，不再调用模型。

**主理人说的话。** 「把这个每天早上的价格抓取固定下来，有变化再通知我。」

**看到什么。** 一个通过校验的 Workflow 配方位于 `~/.frago/recipes/workflows/daily_prices/`，「定时任务」页出现一条排程。每次运行零 Token，并把 JSON 打印到 stdout。

**产出路径。** `~/.frago/recipes/workflows/daily_prices/`，运行历史位于 `~/.frago/recipes/`

<details>
<summary><b>命令与一份合规的 Workflow</b></summary>

```bash
frago recipe plan daily_prices --prompt "Compare daily pricing updates and post a summary via feishu_send_message" --type workflow --runtime python && frago recipe create daily_prices
frago recipe validate ~/.frago/recipes/workflows/daily_prices
printf '%s' "$REPORT_TOKEN" | frago recipe set-secret REPORT_TOKEN --recipe daily_prices
frago schedule add daily_prices --cron "0 8 * * *" --notify-on change --notify-to desktop
```

```yaml
# recipe.md
---
name: daily_prices
type: workflow
runtime: python
description: "Compile pricing updates and send a summary through feishu_send_message"
use_cases: ["Daily price tracking"]
output_targets: ["stdout"]
dependencies: ["feishu_send_message"]
uses_frago_cli: true
secrets:
  REPORT_TOKEN: {type: string, required: true}
flow:
  - step: 1
    action: "notify_summary"
    description: "Send the price digest through the bundled Feishu recipe"
    recipe: "feishu_send_message"
version: "1.0.0"
---
```

```python
# frago-recipe/1
# 由 frago recipe create 生成，基于 Recipe 基类构建。
import json, os, subprocess
from frago_recipe import Recipe

class DailyPrices(Recipe):
    name = "daily_prices"
    version = "1.0.0"
    default_mode = "run"

    def mode_run(self) -> dict:
        secrets = json.loads(os.environ.get("FRAGO_SECRETS", "{}"))
        payload = {"chat_id": self.params.get("chat_id", ""), "text": "Daily prices checked"}
        p = subprocess.run(["frago", "recipe", "run", "feishu_send_message", "--params", json.dumps(payload)], capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError(p.stderr.strip())
        return {"sent": True, "has_token": bool(secrets.get("REPORT_TOKEN"))}

DailyPrices.main()
```
</details>

## 剧本 6：找回记忆、结对与远程控制

**开始之前。** 准备一台同样运行 frago 的机器，或通过 SSH 隧道连到那台机器。会话搜索读取本地备份。

**场景。** 你记得上个月修过浏览器扩展桥的问题；现在第二台机器需要共享上下文，并接收远程任务。

**主理人说的话。** 「查一下上个月浏览器扩展桥那次是怎么修好的，把结论记进知识域；这台机器和那台机器结成一对，然后让那台跑每周报告。」

**看到什么。** `session search` 扫描来自 `claude`、`opencode` 与 `codex` 的会话记录；`session ask` 从单场会话中提取答案。知识域条目保存结论，「结对」页显示在线连接。远程任务抵达另一台机器，并在当前会话里回复。

**产出路径。** 会话记忆位于 `~/.frago/sessions/`，知识域位于 `~/.frago/def/`，远程回复回到当前会话。

**为什么可行。** 会话历史保存在普通文件里，切换执行内核之后，任意内核过去的工作仍然可以搜索。

<details>
<summary><b>命令</b></summary>

```bash
# 跨 claude、opencode、codex 搜索并追问过去的会话
frago session search "how we fixed the browser extension bridge" --terms "extension,EXTENSION_NOT_READY" --days 60 --top 5
frago session read <session-id>
frago session ask <session-id> "Root cause and final fix?" --tail 30

# 把结论存入可复用的知识域
frago def list
frago def add browser-notes --purpose "Browser troubleshooting notes" \
  --schema '{"fields":[{"name":"topic","type":"string"},{"name":"status","type":"string"}]}'
frago browser-notes save --name extension-bridge --data '{"topic":"extension bridge","status":"resolved"}' \
  --content '["Wait for EXTENSION_NOT_READY to clear before navigating"]'
frago browser-notes find -- --name=extension-bridge

# 两台机器结对并读取共享消息
frago team open
frago team join --team-code <team-code>
frago team status --team-code <team-code>
frago team read --team-code <team-code>
frago team send --team-code <team-code> "Auth module is ready for review"
frago team verify --team-code <team-code>

# 通过 SSH 隧道进行远程控制
ssh -L 18093:127.0.0.1:8093 box
frago remote add box --url http://127.0.0.1:18093 --token <token>
frago team list
frago remote list
frago remote status box
frago remote send box "Run weekly_report and publish the output to /app/weekly_report"
frago remote chat box
```

</details>
