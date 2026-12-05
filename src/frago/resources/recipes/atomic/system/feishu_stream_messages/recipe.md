---
name: feishu_stream_messages
type: atomic
runtime: python
version: 2.0.0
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
    description: "read_group_messages 可选：指定单个群 chat_id；留空则遍历当前机器人所在全部群"
  days:
    type: string
    required: false
    description: "read_group_messages 可选：拉取最近 N 天消息；留空或传 max 表示按飞书允许的最大时间范围拉取"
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

| mode | 输入 | 输出 | 只读？ |
|---|---|---|---|
| `stream`（默认） | `notify_recipe`（服务端固定参数）、`p2p_require_keyword`（可选覆盖） | **不返回 result**。每条命中的消息一行 JSON 打到真 stdout，进程常驻 | 否——触网、下附件、打 reaction、写名录 |
| `directory` | — | `{chats, senders, chat_count, sender_count}` | 是——只读落点里的 `directory.json`，不触网 |

### 群聊与 1v1 私聊（`p2p`）门禁规则

- **J1**：发送者为机器人自己（`sender_type == "app"`) → 丢弃且不记名录。
- **J2**（全部读取 `feishu_console` 策略，不再读取 `~/.frago/config.json`）：
  - `chat_type != "p2p"`（群聊）：读取 `feishu_console` 的 `chat_bindings`（若显式设为 `whitelisted: false` 则拦截，否则放行）。
  - `chat_type == "p2p"`（1v1 私聊）：读取 `feishu_console` 的 `p2p_policy`（不可达时按 `enabled=true, require_keyword=false, whitelist_mode="open"` 安全降级）；当 `whitelist_mode == "whitelist_only"` 时校验 `sender_id in whitelist_open_ids`。
- **记名录**：在 J2 之后记录 `chat_id`、`chat_name`、`chat_type` 与 `open_id`（私聊），供 `feishu_console`、`feishu_send_message` 等消费。
- **J3**：
  - **群聊**：必须 `@机器人` 或正文包含 `frago`（忽略大小写），语义与老版本完全一致。
  - **1v1 私聊（`p2p`）**：默认**豁免** `@机器人` / `frago` 硬门禁，直接放行；仅当显式开启 `p2p_require_keyword=true` 时才要求触发词。

### 交互卡片回调（`card.action.trigger`）

长连接调度器同时挂载 `register_p2_card_action_trigger`：
1. 标准化提取 `correlation_id`、`operator`、`context`、`submission` 为 `card_action` 载荷；
2. 通过 `self.bus`（`POST /api/bus/card-action`）在 2.3 秒内向底座同步提交（满足飞书 3 秒 SLA）；
3. 底座就绪且 `ok: true` 时返回 `toast` 与无按钮冻结态 Card 2.0；
4. 若底座 G2 接口尚未就绪（无 `FRAGO_BUS_URL` 或 404/405/501）或超时，返回友好 warning Toast，不冻结原卡片。
