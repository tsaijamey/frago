# feishu_stream_messages 规格（v2.0.0）

> Phase 2A 升级：`20261129-feishu-recipe-upgrade`（在完全保持 v1.0.0 核心契约与 stdout 协议的基础上，新增 `p2p` 1v1 私聊放行、`open_id` 名录沉淀与 `card.action.trigger` 回调处理）。

## 机器读的部分

```yaml
type: atomic
runtime: python

modes:
  - stream
  - directory

exports:
  - directory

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
output_targets:
  - stdout
```

## 变更说明（v1.0.0 → v2.0.0）

1. **1v1 私聊支持（`chat_type == "p2p"`）**：
   - J2 对 `p2p` 读取 `feishu_console:status` 的 `p2p_policy`（不可达时按 `enabled=true, require_keyword=false, whitelist_mode="open"` 降级）。
   - J4 在 `chat_type == "p2p"` 且未开启 `require_keyword` 时豁免 `@机器人` / `frago` 触发词门禁；群聊保持原 `@机器人` / `frago` 语义零回退。
2. **名录与上下文扩展**：
   - `directory.json` 中的 `chats` 记录保留 `chat_id`、`name`，新增 `chat_type`（`"p2p"` / `"group"`）及私聊对端 `open_id`。
   - `reply_context` 在原有 5 个必选键之外补充 `chat_type`，私聊额外带出 `open_id`。
3. **交互卡片回调（`register_p2_card_action_trigger`）**：
   - 对齐 `card-callback-contract.md §3.3`，提取 `card_action` 载荷并在 2.3 秒超时内通过 `self.bus._call("/api/bus/card-action", ...)` 同步提交。
   - 底座 G2 接口未就绪或超时时返回友好 warning Toast，不阻塞长连接也不误冻结卡片。
4. **不可变底线保留**：
   - `_open_wire()` 仍卡在 `_load_credentials()` + `_fetch_bot_open_id()` 之后、`import lark_oapi` 之前。
   - `mode_directory()` 严禁重定向 `sys.stdout`、严禁触网、严禁返回本地文件路径。
