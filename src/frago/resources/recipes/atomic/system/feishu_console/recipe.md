---
name: feishu_console
type: atomic
runtime: python
version: 2.0.0
description: "飞书通道交互控制台：配置飞书应用凭证、数字员工/CLI Agent/Profile 绑定、1v1 私聊与白名单策略、Card 2.0 开关及查看底座联调状态"
use_cases:
  - "在本地 WebUI 打开飞书配置控制台，把飞书私聊与群聊绑定到指定 Employee / CLI Agent / Profile"
  - "管理 1v1 p2p 免 @ 策略、联系人白名单与交互卡片（decision_card）总开关"
  - "查看飞书会话名录（p2p / group）、同步计数以及底座 G1–G4 缺口联调状态"
tags:
  - feishu
  - console
  - settings
  - p2p
  - cards
output_targets:
  - stdout
imports:
  feishu_stream_messages:
    - directory
    - read_group_messages
inputs:
  mode:
    type: string
    required: false
    description: "open（默认，发布状态并打开控制台页面）| status（@export 只读配置、多鉴权实例、脱敏凭证与底座状态）| directory（@export 会话名录与绑定汇总）| read_group_messages（@export 直接读取机器人已在群全部历史消息）| catalog（@export 员工/Agent/Profile 候选）| save_credentials（@action 写入默认飞书 app_id/app_secret，留空不覆盖）| save_bot（@action 新增或更新飞书多鉴权实例并绑定数字员工）| delete_bot（@action 删除非默认飞书多鉴权实例及其密钥槽位）| save_bindings（@action 同步保存凭证、登记通道并写入底座绑定与本地策略）| toggle_channel（@action 快捷切换开关）"
  app_id:
    type: string
    required: false
    description: "save_credentials：飞书应用 App ID（留空则不覆盖已有值）"
  app_secret:
    type: string
    required: false
    description: "save_credentials：飞书应用 App Secret（留空则不覆盖已有值；写入 recipes.local.json，绝不落盘控制台 config.json）"
  credentials:
    type: object
    required: false
    description: "save_bindings：可选飞书应用凭证 {app_id?, app_secret?}，留空字段不覆盖已有密钥"
  open:
    type: boolean
    required: false
    description: "mode=open 时是否自动唤起页面窗口，默认 true；传入 false 时仅发布并返回 url"
  channel_enabled:
    type: boolean
    required: false
    description: "save_bindings / toggle_channel：飞书通道总开关"
  cards_enabled:
    type: boolean
    required: false
    description: "save_bindings / toggle_channel：Card 2.0 决策卡片总开关"
  default_binding:
    type: object
    required: false
    description: "save_bindings：默认路由绑定 {member_post_id, agent_type, profile_name, cwd}"
  p2p_policy:
    type: object
    required: false
    description: "save_bindings：1v1 私聊策略 {enabled, require_keyword, whitelist_mode, whitelist_open_ids}"
  chat_bindings:
    type: object
    required: false
    description: "save_bindings：按 chat_id / open_id 细分的会话级绑定与白名单配置映射"
---
# feishu_console

飞书通道交互配置控制台。通过单页控制台集中读写飞书绑定（数字员工、CLI Agent、Endpoint Profile）、1v1 私聊策略、Card 2.0 开关与会话白名单，并对依赖底座 G1–G4 缺口的联调位提供清晰的非阻塞契约占位与状态说明。

## 它做什么

- `open`（默认）：读取当前配置摘要，调用 `self.publish(...)` 与 `self.open_page(...)` 打开交互页面。
- `status` / `directory` / `catalog`（`@export`）：只读返回本地持久化的配置、上游会话名录（合并 `p2p` / `group` 与同步计数）和本机数字员工 / CLI Agent / Profile 候选列表。
- `read_group_messages`（`@export`）：委托流式配方查询群历史。可选透传参数：`chat_id`（单个群）、`days`（整数或整数字符串；留空、0、max、all 取最大时间窗）、`max_pages_per_chat`（默认 10，上限 40）、`page_size`（1–50，默认 50）、`save_snapshot`（默认 true）、`secret_profile`（机器人密钥槽位）。
- `save_bindings` / `toggle_channel`（`@action`）：校验并将配置原子写入 `self.store`（`config.json`），同步刷新页面发布状态。

## 它不做什么

- 不直接向飞书发消息、不调用外部飞书 API、不读取敏感密钥。
- 不越权修改底座源码或伪造 G1–G4 未落地接口响应。
