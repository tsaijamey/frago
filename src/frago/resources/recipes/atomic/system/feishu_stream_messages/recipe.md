---
name: feishu_stream_messages
type: atomic
runtime: python
version: 2.4.0
description: "飞书长连接消息流与历史只读检索/无损资源下载：订阅 im.message.receive_v1 与 card.action.trigger，支持群聊、1v1 私聊、卡片回调、名录同步、历史回读及历史附件/合并转发无损下载"
use_cases:
  - "frago 服务端 IngestionScheduler 的 feishu 渠道 stream 源：被当成常驻子进程拉起，来一条消息走一条"
  - "1v1 私聊（p2p）直接与机器人对话，无需再 @机器人 或输入 frago 关键词"
  - "群里 @ 机器人或正文提了 frago，这句话要在几秒内到 PA 手上"
  - "接收飞书 Card 2.0 卡片点击回调并同步返回 Toast 与冻结态卡片"
  - "通过 directory 导出机器人见过的所有群聊、1v1 私聊会话与发送人名录"
  - "通过 download_resources 按群、消息 ID 或资源键只读无损下载历史 file/image/post/media/audio 附件并自动展开 merge_forward 合并转发，复用本地缓存并输出路径、字节数、格式与 SHA-256 清单"
tags:
  - feishu
  - lark
  - bot
  - ingestion
  - stream
  - p2p
  - card
  - media-download
  - merge-forward
output_targets:
  - stdout
  - file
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
    description: "stream（默认，起长连接，不退出）| directory（实时拉取当前应用群列表并更新名录）| read_group_messages（读取机器人已在群全部历史消息）| download_resources（只读无损下载历史附件与合并转发资源并输出 SHA-256 清单）。别的值一律致命"
  chat_id:
    type: string
    required: false
    description: "read_group_messages / download_resources 可选：指定单个群 chat_id（download_resources 亦可传逗号分隔多群或使用 chat_ids）"
  chat_type:
    type: string
    required: false
    description: "read_group_messages 可选：指定单会话且本地名录暂无记录时的会话类型（p2p | group）；未命中时返回 unknown"
  chat_ids:
    type: array
    required: false
    description: "download_resources 可选：指定多个群 chat_id 数组"
  message_id:
    type: string
    required: false
    description: "read_group_messages / download_resources 可选：单条直取指定 message_id（download_resources 支持逗号分隔多条并自动展开 merge_forward）"
  message_ids:
    type: array
    required: false
    description: "download_resources 可选：按多个 message_id 数组直取消息及附件（含 merge_forward 展开）"
  resources:
    type: array
    required: false
    description: "download_resources 可选：显式指定待下载资源数组 [{message_id?, file_key|image_key, kind?: file|image|media|audio, file_name?}]（image 类缺 message_id 时自动走 im/v1/images/{image_key} 兜底）"
  days:
    type: number|string
    required: false
    description: "read_group_messages / download_resources 可选：最近 N 天（整数或整数字符串）；留空、0、max 或 all 表示按飞书允许的最大时间范围拉取"
  start_time:
    type: string
    required: false
    description: "download_resources 可选：起始时间（含边界），支持 Unix 秒/毫秒、YYYY-MM-DD 或 ISO 8601 时间字符串"
  end_time:
    type: string
    required: false
    description: "download_resources 可选：截止时间（含边界），支持 Unix 秒/毫秒、YYYY-MM-DD 或 ISO 8601 时间字符串"
  max_pages_per_chat:
    type: integer
    required: false
    description: "read_group_messages / download_resources 可选：单群最大分页数（默认 10 页，上限 40 页）"
  page_size:
    type: integer
    required: false
    description: "read_group_messages / download_resources 可选：每页拉取消息条数（1-50，默认 50）"
  order:
    type: string
    required: false
    description: "download_resources 可选：候选资源排序方向，asc（默认，从旧到新）| desc（从新到旧）"
  resource_kinds:
    type: array
    required: false
    description: "download_resources 可选：资源类别白名单（支持数组或逗号分隔），可选值：image、file、media、audio；留空表示全选"
  msg_types:
    type: array
    required: false
    description: "download_resources 可选：来源消息类型过滤（如 [\"file\",\"post\",\"merge_forward\"]），留空表示不限"
  file_name_contains:
    type: string
    required: false
    description: "download_resources 可选：按文件名或 file_key 忽略大小写子串过滤"
  extensions:
    type: array
    required: false
    description: "download_resources 可选：按文件扩展名白名单过滤（如 [\"pdf\",\"ofd\",\"xlsx\",\"mp4\"]，亦支持逗号分隔）"
  expand_merge_forward:
    type: boolean
    required: false
    description: "download_resources 可选：遇到 merge_forward 合并转发消息时是否自动展开全部嵌套子消息并提取其中附件（默认 true）"
  max_merge_depth:
    type: integer
    required: false
    description: "download_resources 可选：合并转发嵌套递归展开最大深度（默认 3，范围 1-5）"
  include_deleted:
    type: boolean
    required: false
    description: "download_resources 可选：是否包含已撤回（deleted=true）消息（默认 false，自动跳过并计入 skipped_deleted_messages）"
  max_items:
    type: integer
    required: false
    description: "download_resources 可选：单次最多处理的资源条目数（默认 50，范围 1-200）"
  max_size_mb:
    type: number
    required: false
    description: "download_resources 可选：单文件下载体积硬上限 MB（默认 100，范围 1-500；超出即时中止并标记 skipped_too_large）"
  force_redownload:
    type: boolean
    required: false
    description: "download_resources 可选：即使本地附件缓存命中也强制重新从飞书拉取覆盖（默认 false，默认直接复用本地非空缓存）"
  dedup_by_hash:
    type: boolean
    required: false
    description: "download_resources 可选：是否按内容 SHA-256 对本批次相同字节内容去重标记（默认 false）"
  dry_run:
    type: boolean
    required: false
    description: "download_resources 可选：仅扫描消息、展开合并转发并预判缓存命中情况，不发起资源下载且不写任何文件（默认 false）"
  output_dir:
    type: string
    required: false
    description: "download_resources 可选：额外复制交付副本的目标目录；不传时直接返回本地附件缓存路径（避免大文件双份拷贝）；若目录受平台沙箱拦截不可写，自动告警回落至 self.store.path(\"downloads\")/<run_id>"
  filename_prefix:
    type: string
    required: false
    description: "download_resources 可选：向 output_dir 复制交付副本时附加的文件名前缀"
  overwrite:
    type: boolean
    required: false
    description: "download_resources 可选：向 output_dir 复制交付副本遇到同名文件时是否覆盖（默认 false，自动追加 _2/_3 去重）"
  save_manifest:
    type: boolean
    required: false
    description: "download_resources 可选：是否将完整清单写入 manifest.json（默认 true；dry_run=true 时不落盘）"
  save_snapshot:
    type: boolean
    required: false
    description: "read_group_messages 可选：是否同时落盘群消息快照（默认 true）"
  download_attachments:
    type: boolean
    required: false
    description: "read_group_messages 可选：是否把历史消息里的图片/视频/音频/文件附件下载落盘并在结果里返回本地路径（默认 false，保持旧调用方兼容）"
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
  items:
    type: array
    description: "download_resources 资源清单：[{index, kind, status, cached, message_id, chat_id, chat_name, msg_type, sender_id, create_time_iso, from_merge_forward, parent_merge_forward_id, upper_message_id, merge_depth, file_key, file_name, path, cache_path, size_bytes, sha256, detected_format, content_type, width, height, channel, error}]"
  merge_forwards:
    type: array
    description: "download_resources 展开的合并转发消息树摘要：[{message_id, chat_id, chat_name, child_count, resource_count, truncated_depth, children}]"
  output_dir:
    type: string
    description: "download_resources 实际交付目录或附件缓存根目录路径"
  manifest_path:
    type: string
    description: "download_resources 落盘的 manifest.json 绝对路径（save_manifest=true 且非 dry_run）"
---
# feishu_stream_messages

飞书渠道的流式入口与只读历史消息/无损资源下载工具：订阅飞书 WebSocket 长连接事件，将满足门禁的消息即时输出给 `IngestionScheduler`，承接交互卡片点击回调（`card.action.trigger`），并提供名录同步、历史回读与历史附件/合并转发无损下载能力。

## 它做什么

| mode | 输入参数 | 输出 | 只读？ |
|---|---|---|---|
| `stream`（默认） | `notify_recipe`（服务端固定参数）、`p2p_require_keyword`（可选覆盖）、`secret_profile`（可选） | **不返回 result**。每条命中的消息一行 JSON 打到真 stdout，进程常驻 | 否——触网、下附件、打 reaction、写名录 |
| `directory` | `secret_profile`（可选） | `{chats, senders, chat_count, sender_count, app_id, source, live_chat_count, pruned_legacy_count, backup_file}` | 否——实时拉取当前应用群列表并更新名录（断网时降级读本地缓存） |
| `read_group_messages` | `chat_id`（可选单群）、`message_id`（可选单条直取）、`days`（可选最近 N 天或 `max`）、`max_pages_per_chat`（默认 10，上限 40）、`page_size`（1–50，默认 50）、`save_snapshot`（默认 `true`）、`download_attachments`（默认 `false`）、`secret_profile`（可选） | 多群：`{source, app_id, window, fetched_at, group_count, total_messages, groups, errors, snapshot_file?}`；单条：`{source, app_id, window:"single_message", message_id, message, attachments, snapshot_file?}` | 取决于 `save_snapshot`（默认写入快照；`save_snapshot=false` 时不落盘） |
| `download_resources` | 范围三选一（可组合）：`chat_id`/`chat_ids`、`message_id`/`message_ids`、`resources`；可选时间窗、过滤条件、`expand_merge_forward`（默认 `true`）、`max_items`（默认 50，上限 200）、`max_size_mb`（默认 100，上限 500）、`dedup_by_hash`、`dry_run`、`output_dir`、`save_manifest`、`secret_profile` | `{mode, source, app_id, secret_profile, fetched_at, dry_run, output_dir, output_dir_requested, sandbox_fallback, manifest_path, scanned_chats, scanned_message_count, skipped_deleted_messages, expanded_merge_forward_count, total_candidates, selected_count, truncated, downloaded_count, cached_count, deduplicated_count, skipped_count, failed_count, total_bytes, merge_forwards, items, errors}` | 对飞书远端严格只读；本地仅写附件缓存/清单（`dry_run=true` 时零写盘） |

## 常用命令行示例（`download_resources`）

```bash
# 1. 干跑扫描指定群全部可下载附件与合并转发（零下载、零写盘，预判本地缓存命中）
frago recipe run feishu_stream_messages --params '{"mode":"download_resources","chat_id":"<chat_id>","dry_run":true,"secret_profile":"<secret_profile>"}'

# 2. 下载指定群内的 PDF / OFD 电子票据，自动跳过已撤回消息并按 SHA-256 去重
frago recipe run feishu_stream_messages --params '{"mode":"download_resources","chat_id":"<chat_id>","extensions":["pdf","ofd"],"dedup_by_hash":true,"secret_profile":"<secret_profile>"}'

# 3. 直取合并转发消息，自动展开嵌套子消息文本并下载其中全部图片/文件/视频附件
frago recipe run feishu_stream_messages --params '{"mode":"download_resources","message_ids":["<message_id>"],"secret_profile":"<secret_profile>"}'

# 4. 直取 post 富文本文件消息（自动复用本地缓存并输出字节数、格式与 SHA-256）
frago recipe run feishu_stream_messages --params '{"mode":"download_resources","message_id":"<message_id>","secret_profile":"<secret_profile>"}'

# 5. 按显式 resources 资源键直下（image 类缺 message_id 时自动回退 im/v1/images/{image_key}）
frago recipe run feishu_stream_messages --params '{"mode":"download_resources","resources":[{"message_id":"om_xxx","file_key":"file_v3_xxx","kind":"file","file_name":"report.pdf"}],"secret_profile":"<secret_profile>"}'
```

> **防误入长连接保护**：调用历史群消息查询或资源下载时**必须显式传 `"mode": "read_group_messages"` 或 `"mode": "download_resources"`**。若未传 `mode` 却携带任何查询/下载参数，配方会在建连前立即失败并提示显式指定 `mode`，不会误起常驻 WebSocket 长连接。
>
> **附件全类别落盘与合并转发展开（v2.4.0）**：实时流、历史回读与 `download_resources` 共享同一套本地附件缓存（`attachments/{images,files,media,audio}/`）与解析规则——支持 `file`、`image`、`media`、`audio`、`post` 富文本内嵌元素及顶层 `files` 数组，以及 `merge_forward` 合并转发递归展开。下载通道优先 `im/v1/messages/{mid}/resources/{key}?type=`（按类别依次试 `file`/`image`，流式校验体积上限与原子落盘），合并转发子消息失败自动回退父消息 ID，图片类额外支持 `im/v1/images/{image_key}` 兜底，遇到 token 过期自动刷新一次重试；默认直接复用非空本地缓存并输出字节数、真实魔数格式、图片像素宽高与 SHA-256 清单。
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

### 交互卡片回调（`card.action.trigger`）

长连接调度器同时挂载 `register_p2_card_action_trigger`：
1. 标准化提取 `correlation_id`、`operator`、`context`、`submission` 为 `card_action` 载荷；
2. 通过 `self.bus`（`POST /api/bus/card-action`）在 2.3 秒内向底座同步提交（满足飞书 3 秒 SLA）；
3. 底座就绪且 `ok: true` 时返回 `toast` 与无按钮冻结态 Card 2.0；
4. 若底座 G2 接口尚未就绪（无 `FRAGO_BUS_URL` 或 404/405/501）或超时，返回友好 warning Toast，不冻结原卡片。
