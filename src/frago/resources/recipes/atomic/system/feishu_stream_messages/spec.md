# feishu_stream_messages 规格（v2.4.0）

> 面向飞书渠道的流式事件入口、群与私聊名录、历史消息只读回读，以及群历史附件/合并转发无损资源下载配方。
> 遵循 `frago-recipe/1` 契约规范（`frago book recipe-spec-writing` / `frago book recipe-creation`）。

## 机器读的部分

```yaml
type: atomic
runtime: python

modes:
  stream:
  directory: export
  read_group_messages: export
  download_resources:

default_mode: stream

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
  - file
```

## 人读的部分

### 它解决什么问题

1. **实时入站流（`stream`）**：作为 `frago` 服务端 `IngestionScheduler` 的飞书长连接常驻子进程，订阅 `im.message.receive_v1` 与 `card.action.trigger`，支持群聊三档门禁、1v1 私聊与 Card 2.0 交互卡片回调。
2. **应用名录（`directory`）**：实时拉取当前机器人所在群列表并与本地名录对账（按 `app_id` 隔离，断网降级本地缓存）。
3. **历史消息回读（`read_group_messages`）**：按群或单条 `message_id` 回读历史消息与 Card 2.0/1.0 还原文本，可选附带附件落盘。
4. **只读无损资源下载与合并转发展开（`download_resources`）**：按 `chat_id`/`chat_ids`、`message_id`/`message_ids` 或显式 `resources` 批量/定向无损下载历史消息中的 `file`、`image`、`post` 嵌图与顶层 `files`、`media`、`audio`，并自动展开 `merge_forward`（合并转发）嵌套子消息及其附件；复用平台 `FRAGO_SECRETS` 与 `NO_PROXY` 直连通道，自动复用本地附件缓存并输出路径、字节数、魔数格式、图像宽高与 SHA-256 清单，彻底消除多场会话手写脚本直读 `~/.frago/recipes.local.json` 的安全隐患。

### 每个 mode 做什么

| mode | 输入 | 输出 | 开给谁 |
|---|---|---|---|
| `stream`（默认） | `notify_recipe`、`p2p_require_keyword`、`secret_profile` | 不返回 result；每条命中消息一行 JSON 写入真 stdout，进程常驻 | 只有主人 / 服务端 |
| `directory` | `secret_profile` | `{chats, senders, chat_count, sender_count, app_id, source, live_chat_count, pruned_legacy_count, backup_file}` | `export` |
| `read_group_messages` | `chat_id`、`message_id`、`days`、`max_pages_per_chat`、`page_size`、`save_snapshot`、`download_attachments`、`secret_profile` | 多群或单条历史消息 JSON（含可选 `attachments` 与 `snapshot_file`） | `export` |
| `download_resources` | 范围三选一（可组合）：`chat_id`/`chat_ids`、`message_id`/`message_ids`、`resources`；可选 `days`、`start_time`、`end_time`、`max_pages_per_chat`、`page_size`、`order`、`resource_kinds`、`msg_types`、`file_name_contains`、`extensions`、`expand_merge_forward`（默认 `true`）、`max_merge_depth`（默认 `3`，上限 `5`）、`include_deleted`（默认 `false`）、`max_items`（默认 `50`，上限 `200`）、`max_size_mb`（默认 `100`，上限 `500`）、`force_redownload`（默认 `false`）、`dedup_by_hash`（默认 `false`）、`dry_run`（默认 `false`）、`output_dir`、`filename_prefix`、`overwrite`、`save_manifest`（默认 `true`）、`secret_profile` | `{mode, source, app_id, secret_profile, fetched_at, dry_run, output_dir, output_dir_requested, sandbox_fallback, manifest_path, scanned_chats, scanned_message_count, skipped_deleted_messages, expanded_merge_forward_count, total_candidates, selected_count, truncated, downloaded_count, cached_count, deduplicated_count, skipped_count, failed_count, total_bytes, merge_forwards, items, errors}` | 只有主人 |

### 它不做什么

- 不发送飞书消息、不修改群设置、不撤回或删除远端消息（`download_resources` 对飞书远端 100% 严格只读）。
- 不直接读取 `~/.frago/recipes.local.json` 或暴露 `app_secret` / `tenant_access_token`。
- `download_resources` 拒绝无任何范围条件的无界全群扫盘；单次强制限流 `max_items <= 200`、`max_size_mb <= 500`、`max_merge_depth <= 5`。
- 未传 `mode` 但携带任何历史查询或下载参数时，立即在建连前拦截，绝不误启动常驻 WebSocket 长连接。

### 数据

- 附件缓存与现有 `stream` / `read_group_messages` 共享同一平台落点：`self.store.path("attachments", "{images,files,media,audio}", ...)`。命中非空本地缓存时默认零网络请求直接复用。
- `download_resources` 未传 `output_dir` 时直接返回缓存路径（避免大视频双份拷贝），并在 `self.store.path("manifests", ...)` 写入清单；显式传入 `output_dir` 若被沙箱拦截不可写，则告警并优雅回落到 `self.store.path("downloads", run_id)`，同时保留 `output_dir_requested` 与 `sandbox_fallback: true`。

### 出错怎么办

| 情况 | 怎么报 | 数据 |
|---|---|---|
| 未传 `mode` 却传了查询/下载参数 | 致命，`raise self.fail(...)` 阻止误起长连接 | 不动 |
| 缺少 `FRAGO_SECRETS` 中的 `app_id` / `app_secret` | 致命，`raise self.fail(...)` 指引配置 | 不动 |
| `download_resources` 未传任何范围条件或枚举/上下界参数非法 | 致命，`raise self.fail(...)` 在发起网络请求前拦截 | 不动 |
| 单条资源超过 `max_size_mb`（预检 `Content-Length` 或流式计数） | 不致命，立即中断并清理 `.part`，标记 `skipped_too_large` | 不留残片 |
| 单条资源下载失败（缺权限/过期/404） | 依次尝试 `type=file/image`、合并转发父消息 ID 回退与图片 `im/v1/images/{key}` 兜底；仍失败则该条标 `failed` 并继续其余条目 | 已成功项保留 |
| 显式 `output_dir` 遇沙箱 `PermissionError` | 不致命，`self.warn(...)` 并自动回落 `self.store.path("downloads", run_id)` | 落平台目录 |

### 怎么验

```bash
# 1. 契约校验
frago recipe validate ~/.frago/recipes/atomic/system/feishu_stream_messages --format json

# 2. 负向边界校验（无范围 / 非法 resource_kinds / 漏传 mode 拦截）
frago recipe run feishu_stream_messages --params '{"mode":"download_resources","secret_profile":"<secret_profile>"}'
frago recipe run feishu_stream_messages --params '{"mode":"download_resources","chat_id":"<chat_id>","resource_kinds":["bad"],"secret_profile":"<secret_profile>"}'
frago recipe run feishu_stream_messages --params '{"message_ids":["om_test"]}'

# 3. 干跑扫描群附件与合并转发展开（零下载写盘）
frago recipe run feishu_stream_messages --params '{"mode":"download_resources","chat_id":"<chat_id>","dry_run":true,"secret_profile":"<secret_profile>"}'

# 4. 真实下载：群 PDF/OFD 票据 + 缓存复跑 + 合并转发展开 + post 大视频缓存复用
frago recipe run feishu_stream_messages --params '{"mode":"download_resources","chat_id":"<chat_id>","max_items":5,"secret_profile":"<secret_profile>"}'
frago recipe run feishu_stream_messages --params '{"mode":"download_resources","message_ids":["<message_id>"],"secret_profile":"<secret_profile>"}'
frago recipe run feishu_stream_messages --params '{"mode":"download_resources","message_ids":["<message_id>"],"secret_profile":"<secret_profile>"}'

# 5. 既有模式回归（directory / read_group_messages）
frago recipe run feishu_stream_messages --params '{"mode":"directory","secret_profile":"<secret_profile>"}'
frago recipe run feishu_stream_messages --params '{"mode":"read_group_messages","chat_id":"<chat_id>","max_pages_per_chat":1,"page_size":5,"save_snapshot":false,"secret_profile":"<secret_profile>"}'
```

## 变更说明（v2.2.0 → v2.4.0）

1. **新增只读 `download_resources` 模式**：支持 `chat_id`/`chat_ids`、`message_id`/`message_ids`、`resources` 三路入口自由组合，全面覆盖 `file`、`image`、`post`（内嵌图/附件 + 顶层 `files`）、`media`、`audio` 以及 `merge_forward`（合并转发递归展开与父子结构摘要输出）。
2. **多通道无损下载与缓存复用**：流式分块读写计算 SHA-256、实时校验 `max_size_mb` 防大文件内存/磁盘失控；复用现有 `attachments/{images,files,media,audio}/` 缓存（命中零触网）；支持合并转发子消息回退父 ID、图片 `im/v1/images/{image_key}` REST 兜底与 401/99991663 令牌过期自动刷新一次；自动识别魔数格式（含 PDF/OFD/Office/MP4/PNG/JPEG/WebP）与纯标准库图片像素宽高。
3. **沙箱回落、去重与防重入保护**：支持 `dry_run`、`dedup_by_hash`、`output_dir`（受沙箱拦截自动回落 `self.store.path("downloads", run_id)`）与 `manifest.json` 落盘；默认跳过 `deleted: true` 已撤回消息；`_QUERY_ONLY_PARAMS` 同步增补所有新参数防止漏传 `mode` 误入长连接。
4. **不可变底线保留**：`mode_stream`（含 `_open_wire()` 位置、门禁与卡片回调）、`mode_directory`、`mode_read_group_messages` 保持 100% 向后兼容。
