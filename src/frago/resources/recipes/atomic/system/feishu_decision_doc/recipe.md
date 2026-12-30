---
name: feishu_decision_doc
type: atomic
runtime: python
version: 1.0.0
description: "飞书多事务信息同步与决策确认三栏云文档管理器：权限探针、自动授权、三栏倒金字塔建档、四模态分页回读、乐观锁无损回写与子文档外挂"
use_cases:
  - "为飞书私聊或群聊创建三栏自动流转决策云文档（待你拍板 / 进行中 / 已完成）并生成一屏聊天入口"
  - "全量分页回读人类勾选框、高亮批注、新增段落与主/子文档评论，并对群聊不可逆高危项标注强授权门禁"
  - "在跨平台锁与乐观锁保护下原地无损反写执行回执并跨栏流转，遇复合块安全降级零丢数"
  - "为超长专项事项外挂同目录子文档并回插主文档链接"
  - "只读查询当前会话或渠道绑定的活跃决策云文档状态"
tags:
  - feishu
  - lark
  - docx
  - decision
  - bot
output_targets:
  - stdout
secrets:
  app_id: {type: string, required: true, description: "飞书应用 App ID（由 feishu_console 通过 $ref 与 feishu_send_message 共享）"}
  app_secret: {type: string, required: true, description: "飞书应用 App Secret（由 feishu_console 通过 $ref 与 feishu_send_message 共享）"}
no_proxy: true
dependencies: []
inputs:
  mode:
    type: string
    required: false
    description: "status（默认，@export 只读）| create | read_decisions | update_item | attach_subdoc"
  chat_id:
    type: string
    required: false
    description: "飞书会话 chat_id（1v1 私聊或群聊）"
  chat_type:
    type: string
    required: false
    description: "p2p | group（默认 group）"
  sender_open_id:
    type: string
    required: false
    description: "1v1 私聊对话人类 open_id（用于自动授予可编辑勾选权限）"
  channel_name:
    type: string
    required: false
    description: "来源飞书渠道实例名（如 feishu 或 feishu:<slug>）"
  tenant_trust_tier:
    type: string
    required: false
    description: "租户信任级（unclassified | owner_internal | external_client）"
  reply_context:
    type: object
    required: false
    description: "可选回复上下文，缺省字段时从中补齐 chat_id / chat_type / open_id / secret_profile"
  doc_token:
    type: string
    required: false
    description: "目标决策云文档 document_id（缺省时按 chat_id 自动定位最新活跃文档）"
  title:
    type: string
    required: false
    description: "create / attach_subdoc 标题"
  summary_window:
    type: string
    required: false
    description: "create 可选：顶部 Callout 统计时间窗说明"
  items:
    type: array
    required: false
    description: "create 必填：待同步与待拍板事项数组（item_key / title / state / priority / summary / irreversible / options / detail_markdown / mermaid）"
  overview_columns:
    type: array
    required: false
    description: "create 可选：总览表列名（默认 4 列）"
  editors:
    type: array
    required: false
    description: "create 可选：群聊收窄协作者编辑权限的 open_id 列表；留空则按 Q2=A 默认全群可编辑勾选"
  folder_token:
    type: string
    required: false
    description: "create 可选：指定受管云盘目录 folder_token"
  item_key:
    type: string
    required: false
    description: "update_item / attach_subdoc 必填：事务编号（如 D1）"
  state:
    type: string
    required: false
    description: "update_item 必填：pending_human | in_progress | blocked | completed | superseded"
  receipt:
    type: string
    required: false
    description: "update_item 必填：反写至事务下方的执行回执人话正文"
  content:
    type: string
    required: false
    description: "attach_subdoc 必填：子文档 Markdown 正文"
  include_comments:
    type: boolean
    required: false
    description: "read_decisions 可选：是否同时回读主/子文档侧边栏评论（默认 true）"
  secret_profile:
    type: string
    required: false
    description: "可选：多飞书机器人密钥槽位名（由 frago channel doc 从权威会话上下文自动继承）"
outputs:
  doc_available:
    type: boolean
    description: "云文档是否正常可用；L3 权限拦截时为 false 且零建空档"
  degrade_level:
    type: string
    description: "L1_full_interactive | L2_readonly_chat_reply | L3_attachment_fallback"
  degrade_required:
    type: boolean
    description: "是否触发 L2/L3 降级"
  doc_token:
    type: string
    description: "主决策云文档 document_id"
  doc_url:
    type: string
    description: "飞书云文档直开链接"
  missing_scopes:
    type: array
    description: "缺权时精确提取的飞书开放平台权限 Scope 清单"
  entry_message_preview:
    type: string
    description: "建议直接发往飞书聊天的一屏极简入口文案"
---
# feishu_decision_doc

随 `frago` 包内置的飞书多事务同步与决策云文档官方配方（v1.0.0），共享 `src/frago/channels/feishu_docx.py` 引擎，持久化账本与基线快照严格经 `self.store` 与 `self.lock` 管理。

## 模式说明

| mode | 职责 | 只读？ |
|---|---|---|
| `status`（默认，`@export`） | 查询当前会话或渠道绑定的活跃决策云文档台账 | **是**（零网络、零写盘） |
| `create` | 权限探针 → 受管目录建三栏倒金字塔决策文档 → 自动授权（1v1 授本人，群聊默认全群可编或按 `--editors` 收窄）→ 生成一屏入口文案 | 否 |
| `read_decisions` | 全量分页（>500 块）+ 四模态差分回读（勾选框 / 高亮批注 / 新增改动 / 主与子文档评论），群聊不可逆项标强授权门禁 | 否（只读远端 API） |
| `update_item` | 跨平台锁 + `document_revision_id` 乐观锁原地更新回执并三栏自动流转，遇复合块安全降级零丢数 | 否 |
| `attach_subdoc` | 同目录创建外挂子文档并继承同等权限，回插主文档链接 | 否 |
