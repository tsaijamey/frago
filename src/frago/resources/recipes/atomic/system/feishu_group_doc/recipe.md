---
name: feishu_group_doc
type: atomic
runtime: python
version: 1.0.0
description: "飞书单群固定云文档与置顶动态索引卡管理器：幂等建档授权、Markdown 倒序置顶写入、原地 PATCH 刷新置顶索引卡与可选群顶标签页"
use_cases:
  - "为指定飞书群初始化唯一固定云文档（Docx）并置顶 1 张动态索引卡"
  - "将长篇报告或阶段交付 Markdown 编译为 Docx Block 倒序插在文档顶部（index=0）并原地刷新置顶目录卡"
  - "只读查询本群是否已绑定固定云文档、文档链接与最近追加目录"
  - "群置顶索引卡被误删时幂等重建并重新置顶"
tags:
  - feishu
  - lark
  - docx
  - bot
  - knowledge
output_targets:
  - stdout
secrets:
  app_id: {type: string, required: true, description: "飞书应用 App ID"}
  app_secret: {type: string, required: true, description: "飞书应用 App Secret"}
no_proxy: true
dependencies: []
inputs:
  mode:
    type: string
    required: false
    description: "status（默认，@export 只读查询）| ensure（幂等建档+授权+置顶卡+可选标签页）| append（倒序插顶+原地 PATCH 置顶卡）| sync_pin（幂等校准/重建置顶卡）"
  chat_id:
    type: string
    required: false
    description: "飞书群 chat_id（ensure / append / sync_pin 必填；status 可选，缺省返全量映射）"
  reply_context:
    type: object
    required: false
    description: "可选回复上下文，缺省 chat_id 时自动从中读取 chat_id"
  title:
    type: string
    required: false
    description: "ensure 可选：固定群云文档标题（默认『群工作简报与交付总档』）"
  tab_name:
    type: string
    required: false
    description: "ensure 可选：群顶栏标签页名称（默认『工作档案』，需应用开通 im:chat.tabs:write_only）"
  folder_token:
    type: string
    required: false
    description: "ensure 可选：指定云盘文件夹 folder_token"
  content:
    type: string
    required: false
    description: "append 必填：待写入文档顶部的 Markdown 正文"
  chapter_title:
    type: string
    required: false
    description: "append 可选：本章标题（缺省自动取正文首行）"
  summary:
    type: string
    required: false
    description: "append 可选：本章一句话摘要（同时展示在文档引用块与置顶索引卡目录中）"
  auto_ensure:
    type: boolean
    required: false
    description: "append 可选：本群未建档时是否自动 ensure 初始化（默认 true）"
  force_rebuild:
    type: boolean
    required: false
    description: "sync_pin 可选：是否强制发送新置顶索引卡并重新置顶（默认 false，优先原地 PATCH）"
  secret_profile:
    type: string
    required: false
    description: "可选：多飞书机器人并发时指定密钥槽位名（对应 recipes.local.json 的 feishu_group_doc:<profile>）"
outputs:
  doc_available:
    type: boolean
    description: "云文档是否正常可用；遇租户权限拦截时为 false 并提示 PDF 优先降级"
  degrade_required:
    type: boolean
    description: "是否需要调用方按 C3 策略降级为 PDF 附件"
  fallback_format:
    type: string
    description: "推荐降级形态（受阻时恒为 pdf）"
  doc_token:
    type: string
    description: "固定群云文档 document_id / token"
  doc_url:
    type: string
    description: "飞书客户端内可直开的云文档 URL"
  pin_message_id:
    type: string
    description: "本群唯一置顶索引卡的 message_id"
  tab_id:
    type: string
    description: "群顶栏标签页 ID（若已开通 im:chat.tabs:write_only）"
  error_code:
    type: integer
    description: "权限受阻时的飞书开放平台错误码"
  missing_scopes:
    type: array
    description: "权限受阻时精确提取的缺失 scope 列表"
---
# feishu_group_doc

飞书单群固定云文档与置顶动态索引卡管理器（v1.0.0）。持久化映射账本存放在 `self.store` 下的 `group_docs.json`（按 `app_id + chat_id` 隔离），与严守零落盘的 `feishu_send_message` 职责彻底解耦。

## 它做什么

| mode | 输入 | 输出 | 只读？ |
|---|---|---|---|
| `status`（默认，`@export`） | `chat_id`（可选） | `bound`、`binding`（含 `doc_token` / `doc_url` / `pin_message_id` / `tab_id` / `recent_entries`） | **是**（零网络、零写盘） |
| `ensure` | `chat_id`、`title`（可选）、`tab_name`（可选） | 幂等建档 + 群可读/租户可读授权 + 发置顶索引卡 + 尝试挂群顶标签页 | 否 |
| `append` | `chat_id`、`content`、`chapter_title`、`summary` | Markdown 本地转 Docx Block 倒序插在顶部（`index=0`）+ 原地 `PATCH` 刷新置顶索引卡 | 否 |
| `sync_pin` | `chat_id`、`force_rebuild`（可选） | 幂等校准或重建群置顶索引卡 | 否 |

## C3 权限受阻降级支持

若租户策略拦截云文档创建或授权，配方清晰返回 `doc_available: false`、`degrade_required: true`、`fallback_format: "pdf"`、`error_code` 与 `missing_scopes`，供上游调用方按 `pa_delivery_md_to_pdf` 先例优先降级为 PDF 附件交付。
