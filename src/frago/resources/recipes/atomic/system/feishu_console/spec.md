# feishu_console 规格（v2.0.0）

> 对齐现行 `recipe.py`（v2.0.0）与 `PM-RELEASE-20261204-FEISHU-BUNDLED-CONSOLE-1` / `PM-RELEASE-20261224-CHANNEL-ROLLOVER-1`（WP-4）：完整反映唯一真源分层（凭证写 `recipes.local.json`、通道与路由写 `~/.frago/config.json`、`self.store` 仅存控制台策略）、多机器人实例管理与历史消息回读委托。

## 机器读的部分

```yaml
type: atomic
runtime: python

modes:
  open:
  status: export
  directory: export
  read_group_messages: export
  catalog: export
  save_credentials: action
  save_bot: action
  delete_bot: action
  save_bindings: action
  toggle_channel: action

default_mode: open

imports:
  feishu_stream_messages: [directory, read_group_messages]

page: true
```

## 人读的部分

### 它解决什么问题

主理人在桌面 WebUI 中集中配置飞书通道：管理单个或多个飞书应用凭证槽位、把飞书私聊/群聊绑定到具体的数字员工（Employee）、命令行代理（CLI Agent）与 Endpoint Profile，管理 1v1 `p2p` 免 `@` 策略与白名单、交互卡片（Card 2.0）开关，查看实时群列表与历史消息，并呈现底座联调状态。

### 唯一真源分层

- **飞书应用凭证（`app_id` / `app_secret`）**：通过服务端 `/api/settings/recipe-secrets/{name}`（支持 `?profile=<slug>`）写入本机 `recipes.local.json`（运行期由 `FRAGO_SECRETS` 注入），留空不覆盖，绝不落盘到控制台 `config.json` 或 `self.publish()` 快照，也不向外返回明文。
- **通道登记、总开关与路由绑定**：通过服务端 `/api/settings/task-ingestion` 与 `/api/channels/feishu/bindings` 写入 `~/.frago/config.json` 的 `task_ingestion` 字段。
- **控制台自有存储（`self.store` 的 `config.json`）**：仅保留控制台侧策略（`cards_enabled`、`card_options`、`p2p_policy`、`chat_meta`、`bot_meta`、`updated_at`）。

### 每个 mode 做什么

| mode | 输入 | 输出 | 开给谁 |
|---|---|---|---|
| `open` | `open`（可选，默认 `true`） | `url`、`published_url`、`snapshot`；内部调 `self.publish` + `self.open_page` | 只有主人（默认 mode） |
| `status` | — | 合并后的配置视图、多鉴权实例、脱敏凭证状态、底座状态与 `gaps` | `export`：页面和总线只读 |
| `directory` | `secret_profile`（可选） | 透传 `secret_profile` 调用 `feishu_stream_messages:directory` 实时拉取当前应用群列表；仅当 `stream` 非实时结果时以 `silent_if_missing=True` 只读兼容已 `Deprecated` 的 `feishu_check_messages:directory`，并合并 `feishu_sync_chat_history:status`（若存在）与本地绑定 | `export`：页面和总线只读 |
| `read_group_messages` | `chat_id`、`days`、`max_pages_per_chat`、`page_size`、`save_snapshot`、`secret_profile` | 委托 `feishu_stream_messages:read_group_messages` 返回当前机器人已在群历史消息 | `export`：页面和总线只读 |
| `catalog` | — | 数字员工列表（`ask_frago(["employee","list","--json"])`）、CLI Agents、Profiles、task-ingestion 渠道现状（安全降级） | `export`：页面和总线只读 |
| `save_credentials` | `app_id`、`app_secret` | 留空不覆盖地通过服务端 API 更新默认飞书收发配方凭证，刷新 `self.publish` | `action`：控制台表单 |
| `save_bot` | `channel_name` / `bot_key` / `app_id`、`app_secret`、`employee_id`、`agent_type`、`profile_name`、`enabled`、`display_name` | 新增或更新飞书多鉴权实例（按 App ID 自动生成独立 `secret_profile` 槽位），写凭证并更新底座 `task-ingestion` 与本地 `bot_meta` | `action`：控制台表单 |
| `delete_bot` | `channel_name` | 移除指定飞书通道（含默认 `feishu`），清理对应密钥槽位与本地 `bot_meta` | `action`：控制台动作 |
| `save_bindings` | `credentials`（可选）、`channel_enabled`、`cards_enabled`、`card_options`、`default_binding`、`p2p_policy`、`chat_bindings` | 先落盘本地门禁策略，再同步底座 `task-ingestion` 与路由绑定，刷新 `self.publish` | `action`：控制台保存表单 |
| `toggle_channel` | `channel_enabled` / `cards_enabled` / `p2p_enabled` / `p2p_require_keyword` / `chat_key`+`whitelisted`+`require_keyword` | 快捷切换开关并同步底座与本地策略，刷新 `self.publish` | `action`：控制台快捷开关 |

### 它不做什么

- 不直接调用飞书开放平台发信/拉群/写消息 API；不向页面或日志回传 `app_secret` 明文；不自行维护任何 `chat_id -> session_id` 映射或会话步数状态。
- 不修改 `~/Repos/frago` 底座源码；`feishu_check_messages` 已标记 `Deprecated`，本控制台仅保留既有 `silent_if_missing=True` 只读兼容。

### 数据

- 控制台自身策略仅落在 `self.store`（`config.json`）；凭证与通道绑定严格通过平台总线调用服务端 API 读写唯一真源，NEVER 自拼家目录路径。
- `self.publish(...)` 载荷经过 `_sanitize_for_publish` 清洗，剥离敏感字段并折叠本地路径前缀。
- 跨模块名录与同步状态通过 `imports` 声明 + `self.ask(...)` 读取，单方不可达时 `self.warn(...)` 安全降级（已弃用或可选配方使用 `silent_if_missing=True`）。

### 出错怎么办

| 情况 | 怎么报 | 数据 |
|---|---|---|
| 平台未交代落点 | 基类抛 `NoLandingSpot`，不接不兜底 | 不动 |
| 非法 `whitelist_mode` / `agent_type` / `channel_name` | 致命 `RecipeFailed`，一次写明原因 | 不动 |
| 服务端 API 返回非 2xx | 致命 `RecipeFailed`（写入类）或安全降级（只读类） | 不覆盖原配置 |
| 某上游配方 `directory`/`status` 暂不可达 | `self.warn(...)` 记录并安全降级返回空列表 | 不动 |

### 怎么验

```bash
frago recipe validate feishu_console
frago recipe run feishu_console --params '{"mode":"status"}'
frago recipe run feishu_console --params '{"mode":"catalog"}'
frago recipe run feishu_console --params '{"mode":"open","open":false}'
```
