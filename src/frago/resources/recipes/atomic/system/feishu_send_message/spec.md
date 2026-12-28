# feishu_send_message 规格（v4.2.0）

> 依据放行单 `PM-RELEASE-20261220-FEISHU-REPLY-EXPERIENCE`（决策 1、C2、C5、C6）、Mermaid 渲染热修要求及飞书原生语音消息扩展需求，在 100% 兼容 v3.0.0 / v4.0.0 / v4.1.0 全部参数与 `TaskLifecycle` 调用的前提下，补齐飞书原生语音消息（`msg_type="audio"`）发送能力。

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

## 增量规则（v3.0.0 → v4.0.0）

1. **零落盘铁律（C5）**：绝不触碰 `self.store` / `self.data_dir`，所有群文档映射交由 `feishu_group_doc` 独立维护。
2. **统一渲染档位与枚举（C2）**：
   - 入参 `render_mode`：`auto`（默认）| `card` | `post` | `text`；
   - 出参新增：`actual_render_format`（`card_v2 | rich_post | plain_text | decision_card | audio | file | image`）、`degraded`、`degrade_reason`、`inline_images_count`、`audio_duration_ms`、`audio_transcoded`；
   - 档位 0 轻量纯文本：路径清洗后 `<=120` 字且 `<=2` 非空行且无 Markdown 语法且未传 `card_title`/`inline_images`/`action_links`/`collapsible_sections`/`decision_card`；
   - 档位 1 Card JSON 2.0：仅当显式传 `card_title` 或正文首行 `# ` 一级标题时启用 `wathet` 眉栏（支持显式 `card_theme`），否则一律无头极简白卡；
   - 原生表格边界：2–3 列且 `<=12` 行且单格简短编译为原生 `table`（单卡 `<=5` 表），其余自动降级为紧凑分层列表；
   - 自动折叠（`collapsible_panel`，`expanded: false`，标题 `<=12` 字，按 `PM-RELEASE-20261227-FEISHU-COLLAPSE-FIX` 修订）：**彻底废止按字数/位置盲折普通业务小节**，仅限四类白名单触发——① 显式辅料类标题区块（命中统一词表 `细节/附录/原始日志/参考文件/技术细节/排查过程/排查细节/完整日志/详细日志/details/appendix/raw log/references` 且不含 Mermaid）、② `>20` 行非 Mermaid 代码块、③ 清洗归集的本机参考文件名清单、④ 显式传入的 `collapsible_sections`；并强制三道硬护栏（代码块外水平分隔线自然闭合、文末辅料区面向人类的问话/待拍板选项/行动号召自动剥离至展开区、剥离后空主体不生成空折叠面板）；
   - 序列化硬上限 `28 KB`，执行 `L1 card_v2 → L2 rich_post → L3 cleaned_plain_text` 三级平滑降级。
3. **路径清洗与受控图文（C5）**：
   - `clean_local_paths` 默认 `true`，纯字符串清洗 `[名](file:///...)`、裸 `file:///` 与本机用户目录前缀，绝不读取目标文件；
   - `inline_images` 声明 `path_access: read_file`，支持图文混排内嵌；
   - 支持 `action_links`、`collapsible_sections`、`card_json`、`reply_to_message_id`（原生引用回复）及 `patch_card` 通用卡片刷新。
4. **Mermaid 双层零失败兜底（v4.0.0 → v4.1.0）**：
   - 在 Card 2.0 编译前（含正文、二级章节、显式折叠区及透传 `card_json`）拦截全部 ```` ```mermaid ... ``` ```` 代码块，拆分为前后文本与图表占位块，防止被误折进代码 `collapsible_panel`；
   - 第一层优先在 `0700` 独立临时目录（`tempfile.TemporaryDirectory`，`finally` 清理，绝不写共享 `/tmp` 与落点存储）将 Mermaid 渲染为柔白留白圆角高清 PNG（macOS 沙盒内走原生 `WKWebView` 加载包内 `mermaid.min.js` + `frago-theme.js`；Linux 跨平台支持无头 Chromium 及安全降级），上传 `POST /im/v1/images` 获取 `img_key` 后原位嵌入 `{"tag": "img", "img_key": ..., "mode": "fit_horizontal", "alt": {"tag": "plain_text", "content": "流程图"}}`；
   - 第二层在渲染失败、超时、无工具、离线单测、上传异常或降级 `post`/`text` 时，自动解析 `flowchart`/`graph` 状态节点（`:::done`→✅、`:::doing`→🔄、`:::todo`→⬜、`:::blocked`→⛔、`:::pick`→🎯、普通→•）与流向、`sequenceDiagram`/`stateDiagram` 参与方与步骤箭头，绝不裸露 `flowchart LR` / `:::done` / `sequenceDiagram` 原始代码；
   - 出参补充 `mermaid_rendered_count` 与 `mermaid_fallback_count`。
5. **飞书原生语音消息（v4.1.0 → v4.2.0）**：
   - 新增单文件只读入参 `audio_path`（声明 `path_access: read_file`）与可选正整数时长 `audio_duration_ms`（毫秒）；形态路由优先级更新为 `decision_card > audio_path > file_path > image_path > card_json > text`（既有 `file_path` 行为 100% 保持不变）；
   - 上传走 `POST /im/v1/files`（`file_type="opus"` 并随附毫秒级 `duration`），发送走 `msg_type="audio"` 且 `content={"file_key": file_key}`（同时兼容 `reply_to_message_id` 原生引用回复）；
   - 支持直接上传标准 Ogg Opus（`.opus`），通过纯 Python RFC 3533/7845 `OggS` + `OpusHead` 校验与末页 `granule_position` 精确计算毫秒时长；若输入为 `.mp3`/`.wav`/`.m4a` 等其他音频，在 `0700` 独立临时目录（`tempfile.TemporaryDirectory`，退出即清、严守零落盘）调用 `ffmpeg` 按飞书规范（`libopus`、单声道、16kHz）转码后上传；
   - **严禁静默降级为 `msg_type="file"`**：文件损坏、非音频、转码失败、时长无法解析或飞书接口拒收时一律显式失败并原样透传错误码与原因；出参返回 `form="audio"`、`actual_render_format="audio"`、`file_key`、`file_type="opus"`、`audio_duration_ms`、`audio_transcoded`。
