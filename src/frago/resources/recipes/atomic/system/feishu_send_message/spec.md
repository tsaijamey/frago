# feishu_send_message 规格（v4.0.0）

> 依据放行单 `PM-RELEASE-20261220-FEISHU-REPLY-EXPERIENCE`（决策 1、C2、C5、C6），在 100% 兼容 v3.0.0 全部参数与 `TaskLifecycle` 调用的前提下，升级为飞书智能出站配方。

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
   - 出参新增：`actual_render_format`（`card_v2 | rich_post | plain_text | decision_card | file | image`）、`degraded`、`degrade_reason`、`inline_images_count`；
   - 档位 0 轻量纯文本：路径清洗后 `<=120` 字且 `<=2` 非空行且无 Markdown 语法且未传 `card_title`/`inline_images`/`action_links`/`collapsible_sections`/`decision_card`；
   - 档位 1 Card JSON 2.0：仅当显式传 `card_title` 或正文首行 `# ` 一级标题时启用 `wathet` 眉栏（支持显式 `card_theme`），否则一律无头极简白卡；
   - 原生表格边界：2–3 列且 `<=12` 行且单格简短编译为原生 `table`（单卡 `<=5` 表），其余自动降级为紧凑分层列表；
   - 自动折叠（`collapsible_panel`，`expanded: false`，标题 `<=12` 字）：命中细节/附录区块、`>20` 行代码块、`>1000` 字次要二级章节或本机参考文件名清单时自动折叠；
   - 序列化硬上限 `28 KB`，执行 `L1 card_v2 → L2 rich_post → L3 cleaned_plain_text` 三级平滑降级。
3. **路径清洗与受控图文（C5）**：
   - `clean_local_paths` 默认 `true`，纯字符串清洗 `[名](file:///...)`、裸 `file:///` 与本机用户目录前缀，绝不读取目标文件；
   - `inline_images` 声明 `path_access: read_file`，支持图文混排内嵌；
   - 支持 `action_links`、`collapsible_sections`、`card_json`、`reply_to_message_id`（原生引用回复）及 `patch_card` 通用卡片刷新。
