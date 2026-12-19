---
name: feishu_send_message
type: atomic
runtime: python
version: 3.0.0
description: "把消息（文本/图片/文件/Card 2.0 交互卡）发往飞书群聊或 1v1 私聊，原地刷新卡片状态，或按 message_id 撤回消息"
use_cases:
  - "常驻 PA 或会话答完一轮，把终答或 decision_card 交互卡推回来源飞书群聊或 1v1 私聊"
  - "通过 open_id 或 chat_id 向指定飞书联系人发送私聊文本、图片、文件或决策卡片"
  - "通过 patch_card 原地将历史决策卡片更新为已选择/已失效冻结态"
  - "误发或需要收回时，按 message_id 撤回本应用自己发的那条消息"
tags:
  - feishu
  - lark
  - bot
  - communication
output_targets:
  - stdout
imports:
  feishu_stream_messages:
    - directory
inputs:
  mode:
    type: string
    required: false
    description: "send（默认，发消息/交互卡，不可逆）| recall（撤回消息）| patch_card（原地刷新卡片为冻结态）"
  action:
    type: string
    required: false
    description: "mode 的老名字，等价。两个都给必须一致，不认识的值一律致命"
  chat_id:
    type: string
    required: false
    description: "目标会话 chat_id（群聊或 p2p 会话）。缺省时依次取 reply_context.chat_id、open_id / receive_id"
  open_id:
    type: string
    required: false
    description: "1v1 私聊接收人 open_id（ou_...）。缺省 chat_id 时优先反查已记录的 p2p chat_id，未命中则直用 receive_id_type=open_id"
  receive_id:
    type: string
    required: false
    description: "显式接收方 ID，配合 receive_id_type 使用"
  receive_id_type:
    type: string
    required: false
    description: "接收方类型：chat_id（默认）| open_id | user_id | email"
  reply_context:
    type: object
    required: false
    description: "服务端递来的回复上下文，支持从中读取 chat_id 与 open_id"
  decision_card:
    type: object
    required: false
    description: "四型决策卡片载荷（single-choice | multi-choice | text-answer | choice-and-text），优先级最高，构造飞书 Card 2.0 交互卡片"
  text:
    type: string
    required: false
    description: "文本正文；与 decision_card 同传时作为卡片导语，为空时按 status / result_summary / error 模板兜底"
  image_path:
    type: string
    required: false
    path_access: read_file
    description: "本地图片绝对路径。先上传拿 image_key 再发图片消息"
  file_path:
    type: string
    required: false
    path_access: read_file
    description: "本地文件绝对路径。优先级 decision_card > file_path > image_path > text"
  status:
    type: string
    required: false
    description: "send 模式下为模板兜底字段；patch_card 模式下为卡片目标状态（answered | superseded | expired）"
  summary_text:
    type: string
    required: false
    description: "patch_card 模式下的冻结态摘要正文"
  title:
    type: string
    required: false
    description: "patch_card 模式下的卡片标题覆盖（可选）"
  result_summary:
    type: string
    required: false
    description: "模板兜底字段，非空时直接当正文"
  error:
    type: string
    required: false
    description: "模板兜底字段，非空时正文为「执行失败：<error>」"
  message_id:
    type: string
    required: false
    description: "要撤回或更新的消息 id。recall / patch_card 必填"
  html_body:
    type: string
    required: false
    description: "email 通道透传字段，飞书无 HTML 形态，静默忽略不告警"
outputs:
  receive_id_type:
    type: string
    description: "实际使用的飞书 receive_id_type（send）"
  receive_id:
    type: string
    description: "实际发送的目标 ID（send）"
  chat_id:
    type: string
    description: "当 receive_id_type=chat_id 时返回目标会话 ID（send）"
  open_id:
    type: string
    description: "当使用或提供了 open_id 时返回目标 open_id（send）"
  message_id:
    type: string
    description: "发出去、更新或撤掉的那条消息的 id"
  form:
    type: string
    description: "这次走了哪条路：decision_card | file | image | text（send）"
  correlation_id:
    type: string
    description: "decision_card 关联 ID（仅 decision_card 形态）"
  image_key:
    type: string
    description: "图片上传后的 image_key（仅 image 形态）"
  file_key:
    type: string
    description: "文件上传后的 file_key（仅 file 形态）"
  file_type:
    type: string
    description: "上传时声明的类型：opus | pdf | doc | xls | ppt | stream（仅 file 形态）"
  recalled:
    type: boolean
    description: "撤回成功（recall）"
  patched:
    type: boolean
    description: "卡片原地刷新是否成功（patch_card）"
secrets:
  app_id: {type: string, required: true, description: "飞书应用 App ID"}
  app_secret: {type: string, required: true, description: "飞书应用 App Secret"}
no_proxy: true
dependencies: []
---
# feishu_send_message

frago 的飞书出站。负责三件事：把一条消息/Card 2.0 交互卡发往群聊或 1v1 私聊，原地刷新历史卡片为冻结态，或把本应用发出的消息撤掉。

## 它做什么

| mode | 输入 | 输出 | 只读？ | 不可逆？ |
|---|---|---|---|---|
| `send`（默认，不导出） | `chat_id` / `open_id` / `receive_id` / `reply_context` + `decision_card` / `file_path` / `image_path` / `text` | `receive_id_type` / `receive_id` / `message_id` / `form`（+ `chat_id`、`open_id`、`correlation_id` 等） | 否 | **是** |
| `patch_card`（不导出） | `message_id` + `status` / `summary_text` / `title` | `message_id` / `patched` / `status` | 否 | 原地覆盖原卡片 |
| `recall`（不导出） | `message_id` | `message_id` / `recalled` | 否 | **是** |

### 形态与 1v1 寻址规则

1. **形态优先级**：`decision_card > file_path > image_path > text`。`decision_card` 与 `text` 同传时，`text` 自动作为卡片顶部导语，不报冲突警告；其余多形态同时出现时告警提示并只发优先级最高的一条。
2. **Card JSON 2.0 映射**：支持 `single-choice`、`multi-choice`、`text-answer`、`choice-and-text` 四型；任意选项 `reversible: false` 时卡片头部置为橙色警示，且 `single-choice` 按钮自动挂载飞书原生 `confirm` 二次确认弹窗；序列化超限（>28KB）自动安全截断文案。
3. **1v1 寻址**：支持 `receive_id_type`（`chat_id` | `open_id` | `user_id` | `email`）。仅传 `open_id` 时优先通过 `feishu_stream_messages:directory` 反查已记录的 `p2p` `chat_id`，未命中或显式指定 `receive_id_type="open_id"` 时直接使用 `open_id` 投递。
4. **原地更新冻结卡**：`patch_card` 调 `im.v1.message.patch` 将原卡片刷新为无交互组件的只读 Card 2.0；若原消息非卡片或已撤回，通过 `self.warn` 降级提示并返回 `patched: false`，不阻塞主流程。

```bash
# 发 1v1 私聊文本（按 open_id 寻址）
frago recipe run feishu_send_message --params '{"open_id":"ou_xxx","text":"你好，这是私聊测试"}'

# 显式指定 receive_id_type=open_id
frago recipe run feishu_send_message --params '{"receive_id":"ou_xxx","receive_id_type":"open_id","text":"直连 open_id"}'

# 发送 Card 2.0 决策卡
frago recipe run feishu_send_message --params '{"chat_id":"oc_xxx","decision_card":{"correlation_id":"dc_1","type":"single-choice","question":"继续发布？","options":[{"key":"A","label":"发布","reversible":false,"recommended":true}]}}'

# 原地冻结卡片
frago recipe run feishu_send_message --params '{"mode":"patch_card","message_id":"om_xxx","status":"superseded","summary_text":"已在对话中处理"}'
```

## 它不做什么

- **不落盘**：绝不触碰 `self.store` / `self.data_dir`，不写锁文件或发送日志。
- **不重试**：上传/发送/撤回失败绝不自动重试，防止飞书重复消息。
- **不群发 / 不收消息 / 不拉历史**：分别由 `feishu_broadcast_message`、`feishu_stream_messages` / `feishu_check_messages`、`feishu_sync_chat_history` 负责。
