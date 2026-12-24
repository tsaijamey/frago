# feishu_group_doc 规格（v1.0.0）

> 依据放行单 `PM-RELEASE-20261220-FEISHU-REPLY-EXPERIENCE`（决策 2、C3、C5），新建独立原子配方承载飞书单群固定云文档与置顶动态索引卡，保证 `feishu_send_message` 严守零落盘。

## 机器读的部分

```yaml
type: atomic
runtime: python

modes:
  - status
  - ensure
  - append
  - sync_pin

exports:
  - status

imports: {}

page: false
```

## 核心规则

1. **账本隔离与并发锁**：持久化至 `self.store` 的 `group_docs.json`，主键为 `app_id::chat_id`，记录 `doc_token`、`doc_url`、`title`、`pin_message_id`、`tab_id`、`permission_status`、`recent_entries`（最近 10 条）；所有 `group_docs.json` 读-改-写均受 `self.lock("group_docs")` 保护，避免并发 `append` 丢失条目。
2. **单群双层承载（决策 2）**：
   - `ensure` 幂等建档 → 优先授本群可读（`openchat` + `view`），失败回落 `tenant_readable` → 发 1 张索引卡并 `POST /im/v1/pins` 置顶 → 若有 `im:chat.tabs:write_only` 顺手挂群顶标签页（无权限则记 `missing_optional_scopes` 不阻塞）；
   - `append` 本地编译 Markdown 为 Docx v1 Block 并分批按 `index=0` 倒序插在文档顶部，写入前自动清洗本机 `file://` 与隐私路径前缀，随后原地 `PATCH` 刷新置顶索引卡，严禁重复置顶；
   - `sync_pin` 优先原地 `PATCH`，仅当原置顶卡已被删或 `force_rebuild=true` 时才重建并置顶 1 张新卡。
3. **C3 降级信号**：云文档遇租户权限拦截（`99991672` 等）时，返回 `doc_available: false`、`degrade_required: true`、`fallback_format: "pdf"`、`error_code` 与精确 `missing_scopes`。
