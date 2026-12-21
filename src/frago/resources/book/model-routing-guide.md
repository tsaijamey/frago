# model-routing-guide — 数字员工运行时用模路由与指挥准则

本手册适用于全部存量与新入职数字员工（管理岗与执行岗）。每次开会话首屏注入的 4 行行动抬头是本手册的极简投影；遇到复杂选模、额度切换或排错时，按需查阅本页。

## 一、四条不可动摇的用模原则

1. **默认服从设置里的主底座**：未显式定制专属底座的员工，启动与派活一律跟随「设置 (Settings)」里的默认主底座，不因某日榜一变化而擅自换底座。
2. **按次显式覆盖，绝不污染全局配置**：调用 `frago employee clone`、`frago employee invoke/ask`、`frago agent`、`frago agent start` 时，可通过 `--harness`、`--profile`（填 `official` 或连接编号/名称）、`--model`、`--vision` 做单次会话级覆盖；不传即回默认，严禁修改全局配置文件。
3. **分级用模与「指挥到位」强绑定**：顶配强推理模型负责统筹拆解、关键决策与严格把关；边界清晰的具体执行活优先交给 `helium`、`hydrogen`、`deepseek` 一类高效能比模型，前提是指挥者把任务书下到位。
4. **订阅优先，周期额度不足才混合使用**：官方订阅额度充裕时优先把已付费订阅用满；仅当周期余量逼近警戒线（周余量 `< 20%` 或 5 小时短窗 `< 15%`）或运行期触发限流/耗尽冷却时，才进入混合分流态——珍贵订阅保攻坚与读图，具体纯文本活分流至本机低成本健康外部 API 接口（如 `deepseek`）。

> **主理人显式点名最高优先**：只要主理人当轮明确指定了某个底座、连接或模型，直接遵照执行，不以排名或成本理由擅自替换。

## 二、任务四档分级与读图硬红线

| 档位 | 适用场景 | 推荐选模思路 | 查榜命令 |
| :--- | :--- | :--- | :--- |
| **T1 极速速查** | 单点核查、格式化提取、轻量文档整理 | 速度优先的高效模型（`helium` / `deepseek` 等） | `frago model-ranking recommend --tier T1` |
| **T2 常规具体执行活** | 明确接口改写、单测编写、结构化报表生成 | 订阅充裕选订阅内 `hydrogen` / `helium`；额度紧张分流健康低价外部 API（如 `deepseek`） | `frago model-ranking recommend --tier T2` |
| **T3 复杂攻坚与把关** | 架构方案、复杂疑难根因排查、对抗审计与终审 | 始终优先强推理旗舰（如 `neon` / 订阅内顶配） | `frago model-ranking recommend --tier T3` |
| **T4 长上下文** | 整库/多文档横向归纳与长程分析 | 窗口 `>= 200K` 的健康模型 | `frago model-ranking recommend --tier T4` |

- **读图防呆红线**：任务涉及截图、海报、PDF 页面图像或界面核验时，**必须**在派活命令加上 `--vision`，系统会在启动前自动拦截纯文本模型并提示支持读图的替代候选。

## 三、高效执行模型必须配齐的「指挥到位四要素」

要把具体活安全交给 `helium` / `hydrogen` / `deepseek` 并一次交付合格结果，指挥者在任务书（`--prompt-file`）里必须写齐四件事：

1. **单目标**：一张任务单只盯一个边界清晰的可交付成果，不塞多条发散主线。
2. **全坐标**：直接给齐要读、要改的绝对文件路径、关键接口名或数据目录，不让执行者满盘盲搜。
3. **死红线**：写明绝对不能碰的范围（如禁止改前端、禁止推远端、禁止改全局配置）。
4. **明验收**：写明跑哪条验证命令、回读哪些文件、交付哪些可核验字段才算完工。

## 四、三种路由状态灯与冷却自愈

| 路由状态灯 (`routing_mode`) | 含义 | 推荐动作 |
| :--- | :--- | :--- |
| **`subscription_first`**（订阅优先·充裕） | 默认主底座或活跃订阅余量充裕 | 优先走官方订阅；攻坚用顶配，具体活优先用订阅内 `hydrogen` / `helium` |
| **`hybrid_overflow`**（额度紧张·混合分流） | 订阅周余量 `< 20%`、5h 短窗 `< 15%` 或命中运行期 429 冷却 | 攻坚与读图留给剩余订阅；T1/T2 纯文本具体活分流至低成本健康外部 API（如 `deepseek`） |
| **`api_fallback`**（外部接口兜底） | 无活跃官方订阅或全部订阅耗尽/冷却 | 按能力、速度与读图约束从健康外部 API 与免费通道选型 |

- 运行期捕获单次 429 速率限流默认冷却 **30 分钟**，周期耗尽或 15 分钟内连续两次限流默认冷却至重置时间（或 **2 小时**），到期自动恢复。
- 若确认限流已恢复或需立即手动恢复常态路由，执行：
  ```bash
  frago model-ranking clear-cooldown
  ```

## 五、管理岗与执行岗派活命令范式

- **执行岗启动 1 层同岗并发分身**：
  ```bash
  frago employee clone --label "<短标签>" --harness <agy|codex|opencode|coreagent> --profile <official|profile_id_or_name> --model <model_id> [--vision] --prompt-file <任务书.md>
  ```
- **管理岗跨岗派单 / 协查**：
  ```bash
  frago employee invoke <员工id> "<任务说明>" [--harness <h> --profile <official|id|name> --model <m> --vision]
  frago employee ask <员工id> "<协查问题>" [--harness <h> --profile <official|id|name> --model <m> --vision]
  ```
- **管理岗派发通用后台助手**：
  ```bash
  frago agent --prompt-file <任务书.md> [--harness <h> --profile <official|id|name> --model <m> --vision]
  ```
- **只读查看当前路由状态与日榜**：
  ```bash
  frago model-ranking status
  frago model-ranking recommend --tier T2 [--vision]
  frago model-ranking list --scene efficiency
  ```
