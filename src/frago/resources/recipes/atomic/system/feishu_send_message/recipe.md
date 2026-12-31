---
name: feishu_send_message
type: atomic
runtime: python
version: 4.2.0
description: "飞书智能出站：按内容自动分流 Card 2.0 阅读卡、富文本 post 与轻量纯文本，支持原生语音消息（audio/opus）、Mermaid 双层渲染兜底、路径清洗、图文混排、引用回复、通用卡片刷新与撤回"
use_cases:
  - "常驻 PA 或员工会话答完一轮，将结构化回复自动排版为 Card 2.0 阅读卡并清洗不可点 file:// 路径"
  - "极短确认句（<=120 字、<=2 行、无 Markdown）保持轻量纯文本气泡，兼顾轻快呼吸感"
  - "通过 audio_path 发送飞书原生可点播语音条（msg_type=audio，支持 Ogg Opus 直传或常见音频自动转码并带精准时长）"
  - "将多张本地图片内嵌卡片图文混排，或在底部挂接跳转按钮与折叠详情区"
  - "通过 patch_card 原地冻结决策卡，或通过 card_json / text 通用刷新群置顶索引卡等任意卡片"
  - "通过 reply_to_message_id 发起飞书原生引用回复，或按 message_id 撤回消息"
tags:
  - feishu
  - lark
  - bot
  - communication
  - card
  - audio
  - voice
output_targets:
  - stdout
imports:
  feishu_stream_messages:
    - directory
inputs:
  mode:
    type: string
    required: false
    description: "send（默认，发消息/阅读卡/交互卡，不可逆）| recall（撤回消息）| patch_card（原地刷新卡片内容或冻结态）"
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
    description: "服务端递来的回复上下文，支持从中读取 chat_id、open_id 与 secret_profile"
  secret_profile:
    type: string
    required: false
    description: "可选：多飞书机器人并发时指定密钥槽位名；反查 p2p chat_id 时自动透传给 feishu_stream_messages:directory"
  reply_to_message_id:
    type: string
    required: false
    description: "若提供，改调飞书原生引用回复接口 POST /im/v1/messages/{id}/reply"
  render_mode:
    type: string
    required: false
    description: "文本渲染档位：auto（默认，智能分流轻量纯文本与 Card 2.0）| card（强制 Card 2.0）| post（富文本）| text（纯文本）"
  card_title:
    type: string
    required: false
    description: "显式卡片标题；留空且正文首行非 # 标题时使用无头极简白卡"
  card_subtitle:
    type: string
    required: false
    description: "可选卡片副标题（与 card_title 或首行 H1 配合显示在眉栏）"
  card_theme:
    type: string
    required: false
    description: "眉栏主题色，默认恒为 wathet；支持 wathet | blue | indigo | turquoise | green | orange | red | grey 等"
  clean_local_paths:
    type: boolean
    required: false
    description: "是否纯字符串清洗 [名](file:///...)、裸 file:/// 与本机用户目录前缀（默认 true，绝不读目标文件）"
  inline_images:
    type: string | array
    required: false
    path_access: read_file
    description: "内嵌到 Card 2.0 的本地图片路径（单路径字符串、路径数组或 {path, caption} 对象数组），上传拿 image_key 图文混排"
  action_links:
    type: array
    required: false
    description: "卡片底部跳转按钮列表：[{label, url, type?: primary|default}]"
  collapsible_sections:
    type: array
    required: false
    description: "显式折叠面板列表：[{title, content, expanded?: false}]（标题自动收敛至 <=12 字）"
  card_json:
    type: object
    required: false
    description: "透传自定义 Card 2.0 JSON 对象（send 与 patch_card 均支持）"
  decision_card:
    type: object
    required: false
    description: "四型决策卡片载荷（single-choice | multi-choice | text-answer | choice-and-text），优先级最高"
  text:
    type: string
    required: false
    description: "文本正文；与 decision_card 同传时作为卡片导语，为空时按 status / result_summary / error 模板兜底"
  audio_path:
    type: string
    required: false
    path_access: read_file
    description: "本地音频绝对路径，按飞书原生语音消息（msg_type=audio）发送。支持标准 Ogg Opus（.opus）直传，其余常见音频在 0700 临时目录自动转码为 libopus 16kHz 单声道并解析时长；绝不静默降级为 file 附件"
  audio_duration_ms:
    type: integer
    required: false
    description: "可选，原生语音时长（毫秒，正整数）。缺省时自动从 Ogg Opus 音频流精确解析，上传 /im/v1/files 时随 duration 字段提交"
  image_path:
    type: string
    required: false
    path_access: read_file
    description: "本地图片绝对路径。先上传拿 image_key 再发独立图片消息"
  file_path:
    type: string
    required: false
    path_access: read_file
    description: "本地文件绝对路径。优先级 decision_card > audio_path > file_path > image_path > card_json > text"
  status:
    type: string
    required: false
    description: "send 模式下为模板兜底字段；patch_card 模式下为状态（pending | answered | auto_selected | superseded | rejected | expired）"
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
    description: "形态路由：decision_card | audio | file | image | card_json | text（send）"
  actual_render_format:
    type: string
    description: "实际送达渲染形态：card_v2 | rich_post | plain_text | decision_card | audio | file | image（send）"
  degraded:
    type: boolean
    description: "本次发送是否发生平滑降级（send）"
  degrade_reason:
    type: string
    description: "发生降级时的失败原因说明；未降级为空字符串（send）"
  inline_images_count:
    type: integer
    description: "本次内嵌进卡片/富文本的图片张数（含用户 inline_images 与 Mermaid 真图渲染张数，send）"
  mermaid_rendered_count:
    type: integer
    description: "本次成功渲染为高清 PNG 并直嵌卡片的 Mermaid 图表张数（send）"
  mermaid_fallback_count:
    type: integer
    description: "本次通过第二层视觉进度链/步骤清单兜底转换的 Mermaid 图表数量（send）"
  correlation_id:
    type: string
    description: "decision_card 关联 ID（仅 decision_card 形态）"
  image_key:
    type: string
    description: "图片上传后的 image_key（仅 image 形态）"
  file_key:
    type: string
    description: "文件或原生语音上传后的 file_key（file / audio 形态）"
  file_type:
    type: string
    description: "上传时声明的类型：opus | pdf | doc | xls | ppt | stream（file / audio 形态；audio 恒为 opus）"
  audio_duration_ms:
    type: integer
    description: "上传飞书时声明的语音时长（毫秒，仅 audio 形态）"
  audio_transcoded:
    type: boolean
    description: "发送前是否自动转码为飞书规范 Ogg Opus（仅 audio 形态）"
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

frago 的飞书无状态智能出站配方（v4.2.0）。100% 兼容 v3.0.0 / v4.0.0 / v4.1.0 全参数与 `TaskLifecycle` 调用，按 C2 冻结阈值自动在轻量纯文本、Card JSON 2.0 阅读卡与富文本 `post` 之间分流并支持三级平滑降级；支持飞书原生语音消息（`msg_type="audio"`）；全面拦截飞书不原生渲染的 ```` ```mermaid ```` 代码块并提供「真图直嵌 + 视觉进度条」双层零失败兜底。

## 它做什么

| mode | 输入 | 输出 | 只读？ | 不可逆？ |
|---|---|---|---|---|
| `send`（默认，不导出） | `chat_id` / `open_id` / `receive_id` / `reply_context` / `reply_to_message_id` + `text` / `card_json` / `decision_card` / `audio_path`（+ `audio_duration_ms`） / `file_path` / `image_path` + `render_mode` 等 | `message_id`、`form`、`actual_render_format`、`degraded`、`degrade_reason`、`inline_images_count`、`file_key`、`audio_duration_ms`、`audio_transcoded` 等 | 否 | **是** |
| `patch_card`（不导出） | `message_id` + (`card_json` 或 `text`/`card_title`/`action_links` 或 v3 冻结参数 `status`/`summary_text`/`title`) | `message_id` / `patched` / `status` | 否 | 原地覆盖原卡片 |
| `recall`（不导出） | `message_id` | `message_id` / `recalled` | 否 | **是** |

## C2 渲染与降级铁律

1. **档位 0 轻量纯文本**：路径清洗后 `<=120` 字且 `<=2` 非空行且不含 Markdown 语法且未传卡片组件参数 → 走 `plain_text`。
2. **档位 1 Card JSON 2.0**：仅当显式传 `card_title` 或首行是 `# ` 一级标题时启用 `wathet` 眉栏，否则采用无头极简白卡；2–3 列且 `<=12` 行简短表走原生 `table`（单卡 `<=5` 表），宽表/长表自动降级紧凑分层列表；自动折叠按 `PM-RELEASE-20261227-FEISHU-COLLAPSE-FIX` 仅限显式辅料类标题（统一 13 词表且不含 Mermaid）、`>20` 行非 Mermaid 代码块、本机参考文件清单与显式 `collapsible_sections`（默认折叠，标题 `<=12` 字），普通业务小节一律默认展开，并强制分隔线自然闭合、文末交互段自动剥离防吞与空壳防护。
3. **三级平滑降级**：`L1 card_v2 → L2 rich_post (post) → L3 cleaned_plain_text (text)`，序列化硬上限 `28 KB`。
4. **Mermaid 双层渲染兜底（v4.1.0）**：
   - **第一层（真图直嵌，首选）**：拦截正文、二级章节、折叠区与透传 `card_json` 中的全部 ```` ```mermaid ```` 围栏，在 `0700` 独立临时目录（`tempfile.TemporaryDirectory`，退出自动清理，零落盘）渲染为柔白留白圆角高清 PNG（macOS 沙盒内走原生 `WKWebView` + 包内 `mermaid.min.js`/`frago-theme.js` 并修复 WebKit `foreignObject` 伪元素定位，Linux 跨平台走无头 Chromium / CLI SVG 备选），经 `POST /im/v1/images` 上传后在原位插入 `{"tag": "img", "img_key": ..., "mode": "fit_horizontal", "alt": {"tag": "plain_text", "content": "流程图"}}`，避免被误折进代码折叠面板；
   - **第二层（零失败视觉进度条兜底）**：当渲染失败、超时、无渲染器、上传失败、离线单测或降级到 `post`/`text` 时，自动解析 `flowchart`/`graph` 节点状态（`:::done`→✅、`:::doing`→🔄、`:::todo`→⬜、`:::blocked`→⛔、`:::pick`→🎯、普通→•）与流向为视觉进度链，解析 `sequenceDiagram`/`stateDiagram` 为参与方与步骤箭头清单，严禁裸露原始 Mermaid 源码。
5. **飞书原生语音消息（v4.2.0）**：
   - 传入 `audio_path` 走原生语音条路径：以 `file_type="opus"` + 毫秒级 `duration` 上传 `POST /im/v1/files`，再以 `msg_type="audio"`、`content={"file_key": "..."}` 发送（同样支持 `reply_to_message_id` 引用回复）；
   - 原生 Ogg Opus（`.opus`）直接由纯 Python 校验头部并解析精确毫秒时长，零外部依赖；其他音频格式在 `0700` 独立临时目录调用 `ffmpeg` 转码为 `libopus` 16kHz 单声道后上传并自动清理临时文件；
   - **绝不静默降级为 `msg_type="file"`**：格式不合规、转码失败、时长不可解析或飞书返回权限/协议错误时，直接失败并原样透传错误码与详情。

## 它不做什么

- **严守零落盘**：绝不触碰 `self.store` / `self.data_dir`，不写任何本地账本（群云文档映射由独立原子配方 `feishu_group_doc` 负责）。
- **路径清洗零读盘**：仅做纯字符串脱敏与去死链，绝不读取目标文件内容。
