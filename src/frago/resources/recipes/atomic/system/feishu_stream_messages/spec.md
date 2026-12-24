# feishu_stream_messages 规格（v2.1.0）

> 对齐现行 `recipe.py`（v2.1.0）与 `PM-RELEASE-20261224-CHANNEL-ROLLOVER-1`（WP-4）：完整记录 `directory` 实时拉群与锁保护、`read_group_messages`、`#171`/`#175` 门禁、附件前置拦截、只读原生字段透传及卡片回调透传契约；严守「配方层零会话状态」。

## 机器读的部分

```yaml
type: atomic
runtime: python

modes:
  - stream
  - directory
  - read_group_messages

exports:
  - directory
  - read_group_messages

imports:
  feishu_console:
    - status

page: false
secrets:
  app_id:
    type: string
    required: true
    description: "飞书应用 App ID"
  app_secret:
    type: string
    required: true
    description: "飞书应用 App Secret"
no_proxy: true
uses_frago_cli: true
output_targets:
  - stdout
```

## 现行契约与变更说明（v2.0.0 → v2.1.0 + WP-4 加固）

1. **1v1 私聊支持（`chat_type == "p2p"`）与多机器人槽位（`secret_profile`）**：
   - J2 对群聊与 `p2p` 统一读取 `feishu_console:status` 策略（不再读取 `config.json`；控制台不可达时按 `enabled=true, require_keyword=false, whitelist_mode="open"` 降级）。
   - J3 在群聊执行三档互斥门禁（`@本机器人` 放行 → 显式 `@其他对象`/`@_all` 排他拦截 `#175` → 无显式 `@` 时仅 `frago` 关键词放行）；`p2p` 默认豁免触发词。
   - **WP-4 附件下载前置门禁（B4）**：先纯文本提取（`_extract_text_only`）完成 J3 关键词判定，未命中时绝不调用 `_extract` 下载图片/大文件附件。
   - `secret_profile` 用于隔离名录文件 `directory.<slug>.json`、历史快照 `group_messages_latest.<slug>.json` 与旧名录备份 `directory.legacy.<slug>.<ts>.json`（缺省槽位使用 `default`）。
2. **实时名录与锁保护（B5/B6）**：
   - `mode_directory()` 联网调用 `im/v1/chats` 实时拉取当前 `app_id` 群列表并清理旧组织残留（断网或无凭证时降级返回本地缓存），同 `app_id` 保留已有 `p2p` 记录；`_reconcile_directory_with_live` 与 `_record` 均通过进程内线程锁 + `self.lock("directory")` 串行化写入。
   - `_chat_name(chat_id)` 启用进程内短时 TTL 缓存（默认 300s，失败不缓存），避免每条消息重复同步 HTTP 拉群名。
3. **群历史消息回读（`read_group_messages`）与防误入守卫（`#171` / B11）**：
   - 新增 `@export` `mode_read_group_messages`，支持 `chat_id`、`chat_type`、`days`、`max_pages_per_chat`、`page_size`、`save_snapshot`、`secret_profile`，并支持 Card 2.0/1.0 `interactive` 文本还原。
   - 未显式传 `mode` 但携带任一查询参数时立即失败拦截，防止误启动常驻 WebSocket 长连接。
   - 指定单会话 `chat_id` 时优先从本地名录读取真实 `chat_type`（其次读入参 `chat_type`，缺失则记 `"unknown"`），不再硬编码 `"group"`。
4. **只读原生字段与卡片回调透传（B3/B7）**：
   - `reply_context` 在原有字段（`chat_id`、`chat_name`、`chat_type`、`message_id`、`parent_message_id`、`sender_id` 及条件字段 `secret_profile`、`bare_mention`、`open_id`、`attachments`）之外，只读补传 `create_time`、`event_id`、`msg_type`、`root_id`、`thread_id`。
   - `build_card_action_event` 保留只读 `raw_value` 并补传 `secret_profile` 与 `context.chat_type`；2.3 秒内通过 `self.bus._call("/api/bus/card-action", ...)` 同步提交，超时/未就绪时返回 warning Toast 不误冻结。
5. **不可变底线**：
   - **配方层零会话状态**：严禁记录 `session_id`、`step_count`、`turn_count`、`handoff` 或任何切分状态。
   - `_open_wire()` 仍卡在 `_load_credentials()` + `_fetch_bot_open_id()` 之后、`import lark_oapi` 之前。
   - `mode_directory()` 严禁重定向 `sys.stdout`、严禁返回本地文件路径。
