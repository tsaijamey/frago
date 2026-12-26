---
name: feishu_stream_messages
type: atomic
runtime: python
version: 2.1.0
description: "飞书长连接消息流：订阅 im.message.receive_v1 与 card.action.trigger，支持群聊、1v1 私聊与交互卡片回调"
use_cases:
  - "frago 服务端 IngestionScheduler 的 feishu 渠道 stream 源：被当成常驻子进程拉起，来一条消息走一条"
  - "1v1 私聊（p2p）直接与机器人对话，无需再 @机器人 或输入 frago 关键词"
  - "群里 @ 机器人或正文提了 frago，这句话要在几秒内到 PA 手上"
  - "接收飞书 Card 2.0 卡片点击回调并同步返回 Toast 与冻结态卡片"
  - "通过 directory 导出机器人见过的所有群聊、1v1 私聊会话与发送人名录"
tags:
  - feishu
  - lark
  - bot
  - ingestion
  - stream
  - p2p
  - card
output_targets:
  - stdout
imports:
  feishu_console:
    - status
secrets:
  app_id: {type: string, required: true, description: "飞书应用 App ID"}
  app_secret: {type: string, required: true, description: "飞书应用 App Secret"}
no_proxy: true
uses_frago_cli: true
inputs:
  mode:
    type: string
    required: false
    description: "stream（默认，起长连接，不退出）| directory（实时拉取当前应用群列表并更新名录）| read_group_messages（读取机器人已在群全部历史消息，默认取飞书最大允许时间窗）。别的值一律致命"
  chat_id:
    type: string
    required: false
    description: "read_group_messages 可选：指定单个会话 chat_id；留空则遍历当前机器人所在全部群"
  chat_type:
    type: string
    required: false
    description: "read_group_messages 可选：指定单会话且本地名录暂无记录时的会话类型（p2p | group）；未命中时返回 unknown，绝不硬编码 group"
  days:
    type: number|string
    required: false
    description: "read_group_messages 可选：最近 N 天（整数或整数字符串）；留空、0、max 或 all 表示按飞书允许的最大时间范围拉取"
  max_pages_per_chat:
    type: integer
    required: false
    description: "read_group_messages 可选：单群最大分页数（默认 10 页，上限 40 页；仅查最近上下文时建议传 1）"
  page_size:
    type: integer
    required: false
    description: "read_group_messages 可选：每页拉取消息条数（1-50，默认 50；仅查最近上下文时建议传 20）"
  save_snapshot:
    type: boolean
    required: false
    description: "read_group_messages 可选：是否同时落盘群消息快照（默认 true）"
  secret_profile:
    type: string
    required: false
    description: "可选：多飞书机器人并发时指定密钥槽位名（对应 recipes.local.json 的 <recipe>:<profile>）"
  notify_recipe:
    type: string
    required: false
    description: "服务端带的回话配方名。本模块不发消息，收下不用"
  p2p_require_keyword:
    type: boolean
    required: false
    description: "可选覆盖：1v1 私聊是否也要求 @机器人 或关键词 frago，默认 false（直接放行）"
outputs:
  chats:
    type: array
    description: "名录中的群聊与私聊列表：[{chat_id, name, chat_type?, open_id?}]（directory）"
  senders:
    type: array
    description: "名录中的发送人列表：[{sender_id, chat_ids, last_seen}]（directory）"
  chat_count:
    type: integer
    description: "会话数（directory）"
  sender_count:
    type: integer
    description: "发送人数（directory）"
---
# feishu_stream_messages

飞书渠道的流式入口：订阅飞书 WebSocket 长连接事件，将满足门禁的消息即时输出给 `IngestionScheduler`，并承接交互卡片点击回调（`card.action.trigger`）。

## 它做什么

| mode | 输入参数 | 输出 | 只读？ |
|---|---|---|---|
| `stream`（默认） | `notify_recipe`（服务端固定参数）、`p2p_require_keyword`（可选覆盖）、`secret_profile`（可选） | **不返回 result**。每条命中的消息一行 JSON 打到真 stdout，进程常驻 | 否——触网、下附件、打 reaction、写名录 |
| `directory` | `secret_profile`（可选） | `{chats, senders, chat_count, sender_count, app_id, source, live_chat_count, pruned_legacy_count, backup_file}` | 否——实时拉取当前应用群列表并更新名录（断网时降级读本地缓存） |
| `read_group_messages` | `chat_id`（可选单群）、`days`（可选最近 N 天或 `max`）、`max_pages_per_chat`（默认 10，上限 40）、`page_size`（1–50，默认 50）、`save_snapshot`（默认 `true`）、`secret_profile`（可选） | `{source, app_id, window, fetched_at, group_count, total_messages, groups, errors, snapshot_file?}` | 取决于 `save_snapshot`（默认写入群消息快照；`save_snapshot=false` 时不落盘） |

> **防误入长连接保护**：调用历史群消息查询时**必须显式传 `"mode": "read_group_messages"`**。若未传 `mode` 却携带 `chat_id` / `days` / `max_pages_per_chat` / `page_size` / `save_snapshot` / `limit` / `sort_type` / `max_pages` 任一查询参数，配方会在建连前立即失败并提示显式指定 `mode`，不会误起常驻 WebSocket 长连接。
>
> **Card 2.0 / 1.0 历史回读闭环（v2.1.0）**：`_extract_history_text` 与引用消息回读全面支持 `msg_type="interactive"`（兼容 Card 2.0 `body.elements`、Card 1.0 顶层 `elements` 与飞书历史拍平格式），按阅读顺序提取标题、副标题、Markdown、原生表格、折叠面板与按钮文本；损坏 JSON 兜底返回 `[interactive]`。

### 群聊与 1v1 私聊（`p2p`）门禁规则

- **J1**：发送者为机器人自己（`sender_type == "app"`) → 丢弃且不记名录。
- **J2**（全部读取 `feishu_console` 策略，不再读取 `~/.frago/config.json`）：
  - `chat_type != "p2p"`（群聊）：读取 `feishu_console` 的 `chat_bindings`（若显式设为 `whitelisted: false` 则拦截，否则放行）。
  - `chat_type == "p2p"`（1v1 私聊）：读取 `feishu_console` 的 `p2p_policy`（不可达时按 `enabled=true, require_keyword=false, whitelist_mode="open"` 安全降级）；当 `whitelist_mode == "whitelist_only"` 时校验 `sender_id in whitelist_open_ids`。
- **记名录**：在 J2 之后记录 `chat_id`、`chat_name`、`chat_type` 与 `open_id`（私聊），供 `feishu_console`、`feishu_send_message` 等消费。
- **J3**：
  - **群聊（三档互斥优先级）**：
    1. 显式 `@本机器人`（`mentions` 命中本通道 `open_id`）→ 无条件放行；
    2. 未 `@本机器人`，但存在指向其他机器人、群内成员或 `@所有人`（`@_all`）的有效显式 `@` → 严格拦截，放弃 `frago` 关键词唤醒，不投递、不打表情；
    3. 无任何有效显式 `@`，且正文包含 `frago`（忽略大小写，含纯文本 `@frago`）→ 关键词兜底放行；其余跳过不投递。
  - **1v1 私聊（`p2p`）**：默认**豁免** `@机器人` / `frago` 硬门禁，直接放行；仅当显式开启 `p2p_require_keyword=true` 时才要求触发词。
  - **附件下载前置门禁**：J3 关键词门禁使用纯文本提取（`_extract_text_only`）在 `_extract` 之前执行；群聊未命中 `@本机器人` 或 `frago` 时绝不下载图片与大文件附件。

### 出站元数据透传（零会话状态）

- `reply_context` 在原有字段之外只读补传 5 项飞书原生字段：`create_time`、`event_id`、`msg_type`、`root_id`、`thread_id`。
- `_chat_name(chat_id)` 启用进程内短时 TTL 缓存（默认 300 秒，失败不缓存）；`_record` 与 `mode_directory` 名录更新均受线程锁与 `self.lock("directory")` 保护，切换应用或清理旧群时按 `directory.legacy.<slug>.<ts>.json` 备份。

### 交互卡片回调（`card.action.trigger`）

长连接调度器同时挂载 `register_p2_card_action_trigger`：
1. 标准化提取 `secret_profile`、`correlation_id`、`operator`、`context`（含 `chat_type`）、`submission`（含只读 `raw_value` 与 `raw_form_value`）为 `card_action` 载荷；
2. 通过 `self.bus`（`POST /api/bus/card-action`）在 2.3 秒内向底座同步提交（满足飞书 3 秒 SLA）；
3. 底座就绪且 `ok: true` 时返回 `toast` 与无按钮冻结态 Card 2.0；
4. 若底座 G2 接口尚未就绪（无 `FRAGO_BUS_URL` 或 404/405/501）或超时，返回友好 warning Toast，不冻结原卡片。
