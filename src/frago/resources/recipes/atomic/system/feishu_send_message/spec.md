# feishu_send_message 规格（v3.0.0）

> 本次升级依据 `20261129-feishu-recipe-upgrade` Phase 1 定稿的 `spec.md` 与 `card-callback-contract.md`，在 100% 保留 v2.0.0 既有调用方兼容性的前提下，新增 **1v1 `open_id` 寻址**、**Card JSON 2.0 决策卡渲染**与 **`patch_card` 原地冻结更新**。

## 机器读的部分

```yaml
type: atomic
runtime: python

modes:
  - send
  - recall
  - patch_card

exports: []

imports:
  feishu_stream_messages:
    - directory

page: false
```

## 增量规则（v2.0.0 → v3.0.0）

1. **向后兼容冻结契约**：
   - `send` 仍为默认 `mode`（`modes[0]`）；
   - `action` 归一至 `mode` 的规则（M1–M4）保持不变，支持 `send | recall | patch_card`；
   - `reply_context.chat_id`、`status` / `result_summary` / `error` 模板兜底、`html_body` 静默忽略、`FILE_TYPE_BY_SUFFIX` 映射（含未知后缀与视频走 `stream`）全部不变；
   - **绝不触碰 `self.store` / `self.data_dir`**，零落盘失败面。
2. **1v1 私聊与 `open_id` 寻址**：
   - 支持 `receive_id` + `receive_id_type`（`chat_id` | `open_id` | `user_id` | `email`）以及便捷字段 `open_id`（顶层或 `reply_context.open_id`）；
   - 当仅提供 `open_id` 且未强制 `receive_id_type="open_id"` 时，先只读查询 `feishu_stream_messages:directory` 中 `chat_type == "p2p"` 的对应 `chat_id`，命中走 `chat_id`，未命中或总线不可达时降级直走 `receive_id_type="open_id"`。
3. **四型 `decision_card` → Card JSON 2.0**：
   - 形态优先级 `decision_card > file_path > image_path > text`；`decision_card` 与 `text` 同传时将 `text` 渲染为卡片导语，不触发多形态告警；
   - 完整支持 `single-choice`、`multi-choice`、`text-answer`、`choice-and-text`；
   - 任一选项 `reversible: false` 时，卡片头部置橙色（`orange`），`single-choice` 对应按钮置为 `danger` 并挂载飞书原生 `confirm` 二次确认弹窗；
   - 序列化体积保护：超过 28KB 时分段安全截断导语/说明文本。
4. **`patch_card` 模式**：
   - `message_id` 必填，生成不含任何交互组件的只读 Card 2.0（支持 `answered` / `superseded` / `expired`）并调用 `im.v1.message.patch`；
   - 若飞书返回失败（例如原消息非卡片或已撤回），通过 `self.warn` 记录告警并返回 `patched: false`，不抛出致命异常阻塞主流程。
