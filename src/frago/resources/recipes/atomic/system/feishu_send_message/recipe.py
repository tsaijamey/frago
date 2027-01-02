#!/usr/bin/env python3
# frago-recipe/1
# 本文件由 frago recipe create 生成。能力建在基类 Recipe 上，
# 落点、消息、跨模块调用、页面发布都走基类。规范：frago book recipe-creation
# /// script
# requires-python = ">=3.9"
# dependencies = ["lark-oapi"]
# ///
"""飞书出站 v4.2.0：智能排版（Card 2.0 / 富文本 post / 轻量纯文本）、原生语音消息（audio/opus）、Mermaid 双层渲染兜底、路径清洗、图文混排、引用回复、通用卡片刷新与撤回。

支持群聊（chat_id）与 1v1 私聊（open_id / p2p chat_id / receive_id_type）。
100% 兼容 v3.0.0 / v4.0.0 / v4.1.0 全部参数与 TaskLifecycle 调用。
三个 mode（send | recall | patch_card）均不导出，防止总线只读探问误发外呼消息。
凭证只走 FRAGO_SECRETS 这一条路，由平台注入。
本模块严格无状态、绝不触碰落点存储；Mermaid 渲染与非 Opus 音频转码仅在 0700 独立临时目录完成并在退出时彻底清理。
"""

import copy
import html
import importlib.resources
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

if globals().get("_FRAGO_IMPORT_PURE_HELPERS"):

    class Recipe:  # type: ignore[no-redef]
        """纯函数安全导入模式占位基类（跳过代理清理、lark_oapi 导入与 main 入口）。"""

        @classmethod
        def main(cls, _argv=None):
            return None

else:
    from frago_recipe import Recipe

    # 飞书是国内服务，带着代理打飞书会被判地域异常。
    # 仅清理代理环境变量还不够：Python 的 requests / urllib 在无环境变量时会回退读取
    # 操作系统级代理（macOS/Windows 系统代理），必须同时把飞书域名写入 NO_PROXY 兜底。
    # 以上操作必须在 import lark_oapi 之前完成。
    for _leaked in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                    "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(_leaked, None)
    _NO_PROXY_REQUIRED = (
        "open.feishu.cn",
        ".feishu.cn",
        "feishu.cn",
        "open.larksuite.com",
        ".larksuite.com",
        "localhost",
        "127.0.0.1",
        "::1",
    )
    _existing_no_proxy = [
        item.strip()
        for key in ("NO_PROXY", "no_proxy")
        for item in os.environ.get(key, "").split(",")
        if item.strip()
    ]
    _merged_no_proxy = ",".join(dict.fromkeys([*_existing_no_proxy, *_NO_PROXY_REQUIRED]))
    os.environ["NO_PROXY"] = _merged_no_proxy
    os.environ["no_proxy"] = _merged_no_proxy

    import lark_oapi as lark  # noqa: E402
    from lark_oapi.api.im.v1 import (  # noqa: E402
        CreateFileRequest,
        CreateFileRequestBody,
        CreateImageRequest,
        CreateImageRequestBody,
        CreateMessageRequest,
        CreateMessageRequestBody,
        DeleteMessageRequest,
        PatchMessageRequest,
        PatchMessageRequestBody,
        ReplyMessageRequest,
        ReplyMessageRequestBody,
    )

#: 后缀（小写）→ 上传时声明的 file_type。其余一律 stream，尤其是视频。
FILE_TYPE_BY_SUFFIX = {
    ".opus": "opus",
    ".pdf": "pdf",
    ".doc": "doc",
    ".docx": "doc",
    ".xls": "xls",
    ".xlsx": "xls",
    ".ppt": "ppt",
    ".pptx": "ppt",
}
DEFAULT_FILE_TYPE = "stream"

VALID_RECEIVE_ID_TYPES = ("chat_id", "open_id", "user_id", "email")
VALID_DECISION_CARD_TYPES = ("single-choice", "multi-choice", "text-answer", "choice-and-text")
VALID_RENDER_MODES = ("auto", "card", "post", "text")
VALID_CARD_THEMES = (
    "wathet",
    "blue",
    "indigo",
    "turquoise",
    "green",
    "orange",
    "red",
    "grey",
    "carmine",
    "purple",
    "violet",
    "yellow",
    "default",
)

# C2 冻结阈值
TIER0_MAX_CHARS = 120
TIER0_MAX_NONEMPTY_LINES = 2
NATIVE_TABLE_MIN_COLS = 2
NATIVE_TABLE_MAX_COLS = 3
NATIVE_TABLE_MAX_ROWS = 12
NATIVE_TABLE_MAX_CELL_CHARS = 40
NATIVE_TABLE_MAX_PER_CARD = 5
COLLAPSE_CODE_LINES_THRESHOLD = 20
# PM-RELEASE-20261227-FEISHU-COLLAPSE-FIX: 彻底废止 >1,000 字按位置盲折普通业务小节，
# 保留该常量并置为 0 以保持兼容；自动折叠仅限统一白名单四类场景。
COLLAPSE_LONG_TEXT_THRESHOLD = 0
COLLAPSE_TITLE_MAX_CHARS = 12
MAX_CARD_JSON_BYTES = 28000
MAX_POST_JSON_BYTES = 28000
MAX_AUDIO_FILE_BYTES = 30 * 1024 * 1024
AUDIO_TRANSCODE_TIMEOUT_SECONDS = 30.0
MERMAID_RENDER_TIMEOUT_SECONDS = 10.0
MAX_MERMAID_DIAGRAMS_PER_CARD = 8
_MERMAID_SLOT_PREFIX = "\x02FRAGO_MERMAID_SLOT_"
_MERMAID_SLOT_SUFFIX = "\x03"
_MERMAID_SLOT_RE = re.compile(r"\x02FRAGO_MERMAID_SLOT_(\d+)\x03")

# 纯字符串路径清洗正则（严禁触碰文件系统，仅做隐私脱敏与去死链）
_MD_FILE_LINK_RE = re.compile(r"\[([^\]]+)\]\(<?file://([^)\s>]+)>?\)")
_BARE_FILE_URI_RE = re.compile(r"<?file://[^\s<>)\]'\"`，。；！？、]+>?")
_PRIVACY_PREFIX_RE = re.compile(
    r"(?:^|(?<=[\s(\[「『：:,，;；]))/(?:Users|home)/[^/\s<>)\]'\"`，。；！？、]+(?:/[^\s<>)\]'\"`，。；！？、]*)*"
)
_USER_FRAGO_PREFIX_RE = re.compile(r"^/(?:Users|home)/[^/]+/\.frago/(?:data/)?")
_USER_HOME_PREFIX_RE = re.compile(r"^/(?:Users|home)/[^/]+/")

# Markdown 结构语法检测正则（用于 Tier 0 轻量纯文本判定）
_MD_HEADING_RE = re.compile(r"(?m)^\s*#{1,6}\s+\S")
_MD_BOLD_RE = re.compile(r"\*\*[^*\n]+\*\*")
_MD_LIST_RE = re.compile(r"(?m)^\s*(?:[-*+]\s+\S|\d+\.\s+\S)")
_MD_QUOTE_RE = re.compile(r"(?m)^\s*>\s+\S")
_MD_HR_RE = re.compile(r"(?m)^\s*(?:---+|\*\*\*+|___+)\s*$")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")

# 与 src/frago/ontology/frago.json ChannelDeliveryFormatPolicy.auto_collapse_policy 完全对齐
_DETAIL_SECTION_KEYWORDS = (
    "细节",
    "附录",
    "原始日志",
    "参考文件",
    "技术细节",
    "排查过程",
    "排查细节",
    "完整日志",
    "详细日志",
    "details",
    "appendix",
    "raw log",
    "references",
)

_TRAILING_INTERACTIVE_CUE_PHRASES = (
    "您看",
    "你看",
    "是否",
    "需要我",
    "要不要",
    "请确认",
    "下一步",
    "直接告诉我",
    "请告诉我",
    "请回复",
    "回复",
    "请选择",
    "请选",
    "请拍板",
    "请指示",
    "请告知",
    "您觉得",
    "你觉得",
    "方便吗",
    "可以吗",
    "行吗",
    "好吗",
    "同意吗",
    "确认一下",
    "选 A",
    "选 B",
    "选A",
    "选B",
)

_LETTER_OPTION_LINE_RE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:\*\*)?(?:\[?([A-Ea-e])\]?(?:\*\*)?\s*[.、:：)）]|方案\s*([A-Ea-e])(?:\*\*)?(?:\s*[.、:：)）·\-]|\s+))"
)
_NUMBERED_OPTION_LINE_RE = re.compile(
    r"^\s*(?:[-*+]\s+)?(?:\*\*)?(\d+)(?:\*\*)?\s*[.、:：)）]"
)
_LOG_PREFIX_RE = re.compile(
    r"^\s*(?:\[?(?:DEBUG|INFO|WARN|WARNING|ERROR|CRITICAL|TRACE)\]?[:\s]|Traceback\s*\(|File\s+\")"
)
_REPLY_ACTION_RE = re.compile(
    r"(?:请|直接|可以|只需|麻烦)?回复\s*(?:\d|[A-Za-z]|「|『|选|确认|同意|数字|序号|编号|即可|一下|我)"
    r"|请.{0,8}回复"
    r"|回复\s*[A-Ea-e1-9]\s*(?:或|/|、|还是)\s*[A-Ea-e1-9]"
    r"|选\s*[A-Ea-e1-9](?:\s*(?:或|/|、|还是)\s*[A-Ea-e1-9])?"
)
_KV_BOOL_LINE_RE = re.compile(
    r"^\s*[\w\u4e00-\u9fff.\-]+\s*[:=：]\s*(?:true|false|yes|no|0|1|on|off)\s*$",
    re.IGNORECASE,
)
_URL_STRIP_RE = re.compile(r"https?://\S+")
_INLINE_CODE_STRIP_RE = re.compile(r"`[^`\n]+`")
_FENCED_CODE_STRIP_RE = re.compile(r"```[^\n]*\n[\s\S]*?```")


def _truncate_text(text: str, max_chars: int) -> str:
    s = str(text or "")
    if len(s) <= max_chars:
        return s
    if max_chars <= 3:
        return s[:max_chars]
    return s[: max_chars - 1].rstrip() + "…"


def _clip_panel_title(title: str, max_chars: int = COLLAPSE_TITLE_MAX_CHARS) -> str:
    """将折叠面板标题规范控制在 <=12 字符（防止移动端截断）。"""
    clean = re.sub(r"[#*_`]+", "", str(title or "")).strip()
    clean = re.sub(r"\s+", " ", clean)
    if not clean:
        return "展开查看细节"
    if len(clean) <= max_chars:
        return clean
    if max_chars <= 1:
        return clean[:max_chars]
    return clean[: max_chars - 1].rstrip() + "…"


def _relative_ref_label(raw_path: str) -> str:
    """仅做纯字符串路径脱敏，剥离 file://、锚点与本机用户隐私前缀。"""
    p = str(raw_path or "").strip().strip("<>")
    if p.startswith("file://"):
        p = p[len("file://") :]
    p = p.split("#", 1)[0].split("?", 1)[0]
    p = unquote(p)
    if _USER_FRAGO_PREFIX_RE.match(p):
        p = _USER_FRAGO_PREFIX_RE.sub("", p)
    elif _USER_HOME_PREFIX_RE.match(p):
        p = _USER_HOME_PREFIX_RE.sub("", p)
    p = p.lstrip("/")
    return p or "local-file"


def clean_local_file_paths(text: str) -> tuple[str, list[str]]:
    """纯字符串清洗本地 file:// 链接与用户目录隐私前缀，绝不读取目标文件（C5）。

    返回 (清洗后的正文, 去重后的相对参考文件清单)。
    """
    raw = str(text or "")
    refs: list[str] = []
    seen: set[str] = set()

    def _add_ref(rel: str) -> None:
        if rel and rel not in seen:
            seen.add(rel)
            refs.append(rel)

    def _replace_md_link(match: re.Match) -> str:
        label = match.group(1).strip()
        uri_path = match.group(2).strip()
        rel = _relative_ref_label(uri_path)
        _add_ref(rel)
        return label or Path(rel).name or rel

    out = _MD_FILE_LINK_RE.sub(_replace_md_link, raw)

    def _replace_bare_uri(match: re.Match) -> str:
        token = match.group(0)
        rel = _relative_ref_label(token)
        _add_ref(rel)
        base = rel.rstrip("/").rsplit("/", 1)[-1]
        return base or rel

    out = _BARE_FILE_URI_RE.sub(_replace_bare_uri, out)

    def _replace_privacy_path(match: re.Match) -> str:
        token = match.group(0)
        rel = _relative_ref_label(token)
        _add_ref(rel)
        return rel

    out = _PRIVACY_PREFIX_RE.sub(_replace_privacy_path, out)
    return out, refs


def _has_markdown_table(text: str) -> bool:
    lines = text.splitlines()
    for i in range(len(lines) - 1):
        if "|" in lines[i] and _MD_TABLE_SEP_RE.match(lines[i + 1]):
            return True
    return False


def has_markdown_syntax(text: str) -> bool:
    """检测是否包含 C2 定义的结构化 Markdown 语法。"""
    s = str(text or "")
    if "```" in s:
        return True
    if _MD_HEADING_RE.search(s):
        return True
    if _MD_BOLD_RE.search(s):
        return True
    if _MD_LIST_RE.search(s):
        return True
    if _MD_QUOTE_RE.search(s):
        return True
    if _MD_HR_RE.search(s):
        return True
    return _has_markdown_table(s)


_FEISHU_AT_TAG_RE = re.compile(
    r"""<at\s+(?:user_id|id)\s*=\s*(?:"([^"\s<>]+)"|'([^'\s<>]+)'|([^\s>"']+))\s*>(.*?)</at>""",
    re.IGNORECASE | re.DOTALL,
)
_VALID_FEISHU_AT_ID_RE = re.compile(r"^(?:all|[A-Za-z0-9][A-Za-z0-9_-]{2,80})$")
_AT_CODE_SEGMENT_RE = re.compile(r"(```[\s\S]*?```|`[^`\n]+`)")


def compile_feishu_at_tags(text: str, target_format: str) -> str:
    """按飞书目标消息形态确定性编译原生 <at> 标签（不改代码块/行内代码中的示例）。

    - plain_text / text -> <at user_id="ou_xxx">姓名</at>
    - card_v2 / card / rich_post / post -> <at id=ou_xxx></at>
    """
    src = str(text or "")
    if not src or "<at" not in src.lower():
        return src
    fmt = str(target_format or "").strip().lower()
    if fmt in {"plain_text", "text"}:
        mode = "plain_text"
    elif fmt in {"card_v2", "card", "rich_post", "post"}:
        mode = "card_or_post"
    else:
        return src

    def _replace(m: re.Match) -> str:
        uid = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        label = (m.group(4) or "").strip()
        if not uid or not _VALID_FEISHU_AT_ID_RE.match(uid):
            return m.group(0)
        if mode == "plain_text":
            eff_label = label or ("所有人" if uid.lower() == "all" else "")
            return f'<at user_id="{uid}">{eff_label}</at>'
        return f"<at id={uid}></at>"

    parts = _AT_CODE_SEGMENT_RE.split(src)
    for idx in range(0, len(parts), 2):
        if parts[idx] and "<at" in parts[idx].lower():
            parts[idx] = _FEISHU_AT_TAG_RE.sub(_replace, parts[idx])
    return "".join(parts)


def _feishu_visual_text_len(text: str) -> int:
    src = str(text or "")
    if "<at" not in src.lower():
        return len(src)

    def _vis(m: re.Match) -> str:
        uid = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        label = (m.group(4) or "").strip()
        if not uid or not _VALID_FEISHU_AT_ID_RE.match(uid):
            return m.group(0)
        return f"@{label or '对方'}"

    return len(_FEISHU_AT_TAG_RE.sub(_vis, src))


def is_lightweight_plain_text(
    cleaned_text: str,
    *,
    card_title: str = "",
    inline_images: list | None = None,
    action_links: list | None = None,
    collapsible_sections: list | None = None,
    decision_card: dict | None = None,
) -> bool:
    """C2 档位 0 判定：是否应保持轻量纯文本聊天气泡。"""
    if card_title or inline_images or action_links or collapsible_sections or decision_card:
        return False
    stripped = str(cleaned_text or "").strip()
    if _feishu_visual_text_len(stripped) > TIER0_MAX_CHARS:
        return False
    nonempty_lines = [ln for ln in stripped.splitlines() if ln.strip()]
    if len(nonempty_lines) > TIER0_MAX_NONEMPTY_LINES:
        return False
    return not has_markdown_syntax(stripped)


def strip_markdown_to_plain(text: str, *, clean_paths: bool = True) -> str:
    """L3 降级输出：去除裸 Markdown 符号与本地路径，输出移动端清爽可读纯文本。"""
    s = str(text or "")
    if clean_paths:
        s, _ = clean_local_file_paths(s)
    # 先把所有 Mermaid 围栏替换为清爽视觉进度链/步骤清单，严禁裸露 flowchart/sequenceDiagram 源码
    s = replace_mermaid_with_visual_text(s)

    # 代码块围栏剥除，保留代码内容
    s = re.sub(r"(?m)^\s*```[A-Za-z0-9_+-]*\s*$", "", s)
    # 标题 # 去掉井号
    s = re.sub(r"(?m)^\s*#{1,6}\s+", "", s)
    # 粗体 / 斜体 / 行内代码
    s = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", s)
    s = re.sub(r"__([^_\n]+)__", r"\1", s)
    s = re.sub(r"`([^`\n]+)`", r"\1", s)
    # 网页超链接 [名称](https://...) -> 名称 (https://...)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", s)
    # 引用 >
    s = re.sub(r"(?m)^\s*>\s?", "", s)
    # 分割线
    s = re.sub(r"(?m)^\s*(?:---+|\*\*\*+|___+)\s*$", "────────", s)
    # 多余空行收敛
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _split_table_row(line: str) -> list[str]:
    row = line.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|"):
        row = row[:-1]
    cells: list[str] = []
    cur: list[str] = []
    escaped = False
    for ch in row:
        if escaped:
            cur.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "|":
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    cells.append("".join(cur).strip())
    return cells


def _can_use_native_table(headers: list[str], rows: list[list[str]], used_tables: int) -> bool:
    """C2 表格硬边界：2–3 列、<=12 行、单格简短、单卡 <=5 表。"""
    if used_tables >= NATIVE_TABLE_MAX_PER_CARD:
        return False
    ncols = len(headers)
    if ncols < NATIVE_TABLE_MIN_COLS or ncols > NATIVE_TABLE_MAX_COLS:
        return False
    if not rows or len(rows) > NATIVE_TABLE_MAX_ROWS:
        return False
    for h in headers:
        if "\n" in h or "<br" in h.lower() or len(h) > NATIVE_TABLE_MAX_CELL_CHARS:
            return False
    for r in rows:
        for cell in r:
            if "\n" in cell or "<br" in cell.lower() or len(cell) > NATIVE_TABLE_MAX_CELL_CHARS:
                return False
    return True


def _build_native_table_element(headers: list[str], rows: list[list[str]]) -> dict:
    col_names = [f"c{i}" for i in range(len(headers))]
    columns = [
        {
            "name": col_names[i],
            "display_name": headers[i] or f"列{i + 1}",
            "width": "auto",
            "data_type": "lark_md",
        }
        for i in range(len(headers))
    ]
    table_rows = []
    for r in rows:
        padded = r + [""] * max(0, len(headers) - len(r))
        table_rows.append({col_names[i]: padded[i] for i in range(len(headers))})
    return {
        "tag": "table",
        "page_size": max(1, min(len(table_rows), NATIVE_TABLE_MAX_ROWS)),
        "row_height": "low",
        "header_style": {
            "text_align": "left",
            "text_size": "normal",
            "background_style": "grey",
            "bold": True,
        },
        "columns": columns,
        "rows": table_rows,
    }


def _table_to_compact_list_md(headers: list[str], rows: list[list[str]]) -> str:
    """宽表/长表降级为紧凑分层列表，避免手机端横向滑动。"""
    blocks: list[str] = []
    for idx, r in enumerate(rows, start=1):
        padded = r + [""] * max(0, len(headers) - len(r))
        title_cell = padded[0].strip() or f"第 {idx} 项"
        sub_lines = [f"- **{title_cell}**"]
        for ci in range(1, len(headers)):
            val = padded[ci].strip()
            if val:
                col_label = headers[ci].strip() or f"项{ci}"
                sub_lines.append(f"  - {col_label}：{val}")
        blocks.append("\n".join(sub_lines))
    return "\n".join(blocks)


def _make_collapsible_panel(title: str, elements: list[dict], *, expanded: bool = False) -> dict:
    return {
        "tag": "collapsible_panel",
        "expanded": bool(expanded),
        "header": {
            "title": {
                "tag": "markdown",
                "content": f"**{_clip_panel_title(title)}**",
            }
        },
        "border": {"color": "grey"},
        "elements": elements or [{"tag": "markdown", "content": "（无内容）"}],
    }


def _is_detail_heading(heading_text: str) -> bool:
    low = heading_text.strip().lower()
    if not low:
        return False
    return any(kw in low for kw in _DETAIL_SECTION_KEYWORDS)


def _split_on_horizontal_rule_code_aware(text: str) -> tuple[str, str, bool]:
    """辅料区块分隔线自然闭合：仅识别代码块外的独立水平分隔线。"""
    lines = text.splitlines()
    in_fence = False
    for idx, line in enumerate(lines):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence and _MD_HR_RE.match(line):
            before = "\n".join(lines[:idx]).strip()
            after = "\n".join(lines[idx + 1 :]).strip()
            return before, after, True
    return text.strip(), "", False


def _split_paragraphs_code_aware(text: str) -> list[str]:
    """按空行分段（保持围栏代码块内部完整不被切开）。"""
    paragraphs: list[str] = []
    buf: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            buf.append(line)
            continue
        if not in_fence and not line.strip():
            chunk = "\n".join(buf).strip()
            if chunk:
                paragraphs.append(chunk)
            buf = []
            continue
        buf.append(line)
    chunk = "\n".join(buf).strip()
    if chunk:
        paragraphs.append(chunk)
    return paragraphs


def _is_pure_code_paragraph(para: str) -> bool:
    s = para.strip()
    if not s.startswith("```"):
        return False
    return _FENCED_CODE_STRIP_RE.sub("", s).strip() == ""


def _is_letter_option_list(para: str) -> bool:
    lines = [ln for ln in para.splitlines() if ln.strip()]
    if len(lines) < 2:
        return False
    letters: list[str] = []
    for ln in lines:
        m = _LETTER_OPTION_LINE_RE.match(ln)
        if m:
            letter = (m.group(1) or m.group(2) or "").lower()
            if letter:
                letters.append(letter)
    return len(letters) >= 2 and letters[:2] == ["a", "b"]


def _is_numbered_list(para: str) -> bool:
    lines = [ln for ln in para.splitlines() if ln.strip()]
    if len(lines) < 2:
        return False
    nums: list[int] = []
    for ln in lines:
        m = _NUMBERED_OPTION_LINE_RE.match(ln)
        if m:
            nums.append(int(m.group(1)))
    return len(nums) >= 2 and nums[:2] == [1, 2]


def _is_interactive_prose(para: str) -> bool:
    if _is_pure_code_paragraph(para):
        return False
    prose = _FENCED_CODE_STRIP_RE.sub("", para)
    prose = _URL_STRIP_RE.sub("", prose)
    prose = _INLINE_CODE_STRIP_RE.sub("", prose).strip()
    if not prose:
        return False

    non_empty = [ln.strip() for ln in prose.splitlines() if ln.strip()]
    if non_empty and all(_LOG_PREFIX_RE.match(ln) for ln in non_empty):
        return False
    if non_empty and all(_KV_BOOL_LINE_RE.match(ln) for ln in non_empty):
        return False

    if "？" in prose or "?" in prose:
        return True
    if _REPLY_ACTION_RE.search(prose):
        return True

    low = prose.lower()
    for phrase in _TRAILING_INTERACTIVE_CUE_PHRASES:
        if not phrase or phrase == "回复":
            continue
        if phrase.lower() in low:
            return True
    return False


def _strip_trailing_interactive_paragraphs(section_body: str) -> tuple[str, str]:
    """从文末辅料区块末尾剥离连续面向人类的提问、待拍板选项或行动号召段落。"""
    paragraphs = _split_paragraphs_code_aware(section_body)
    if not paragraphs:
        return "", ""

    cut = len(paragraphs)
    while cut > 0:
        para = paragraphs[cut - 1]
        if _is_pure_code_paragraph(para):
            break
        if _is_interactive_prose(para) or _is_letter_option_list(para):
            cut -= 1
            continue
        if _is_numbered_list(para):
            if cut < len(paragraphs):
                cut -= 1
                continue
            if cut >= 2 and _is_interactive_prose(paragraphs[cut - 2]):
                cut -= 2
                continue
        break

    if cut == len(paragraphs):
        return section_body.strip(), ""
    fold_part = "\n\n".join(paragraphs[:cut]).strip()
    released_part = "\n\n".join(paragraphs[cut:]).strip()
    return fold_part, released_part


def _split_collapsible_body_and_released_tail(
    section_body: str, *, is_last_section: bool
) -> tuple[str, str, bool]:
    """落实 PM-RELEASE-20261227-FEISHU-COLLAPSE-FIX 三道硬护栏：
    1) 分隔线自然闭合；2) 文末交互段自动剥离；3) 返回空主体时由调用方跳过空壳面板。
    """
    before_hr, after_hr, has_hr = _split_on_horizontal_rule_code_aware(section_body)
    if has_hr:
        return before_hr, after_hr, True
    if is_last_section:
        fold_part, released_part = _strip_trailing_interactive_paragraphs(section_body)
        return fold_part, released_part, False
    return section_body.strip(), "", False


_MERMAID_STATUS_ICONS = {
    "done": "✅",
    "completed": "✅",
    "complete": "✅",
    "success": "✅",
    "ok": "✅",
    "pass": "✅",
    "passed": "✅",
    "doing": "🔄",
    "active": "🔄",
    "wip": "🔄",
    "running": "🔄",
    "in_progress": "🔄",
    "inprogress": "🔄",
    "current": "🔄",
    "todo": "⬜",
    "pending": "⬜",
    "planned": "⬜",
    "wait": "⬜",
    "waiting": "⬜",
    "blocked": "⛔",
    "error": "⛔",
    "fail": "⛔",
    "failed": "⛔",
    "warn": "⚠️",
    "warning": "⚠️",
    "pick": "🎯",
    "selected": "🎯",
    "chosen": "🎯",
}

_MERMAID_EDGE_SPLIT_RE = re.compile(
    r"""
    (?P<edge>
        (?:==+>|-\.+->|--+>|---+|\.~+~|~~~+|==+|-\.-)
        (?:\s*\|(?P<pipe_label>[^|]+)\|)?
        |
        --\s+(?P<mid_label>[^-\n]+?)\s+-->
        |
        ==\s+(?P<thick_label>[^=\n]+?)\s+==>
        |
        -\.\s+(?P<dot_label>[^\n]+?)\s+\.->
    )
    """,
    re.VERBOSE,
)

_MERMAID_NODE_TOKEN_RE = re.compile(
    r"""
    ^\s*
    (?P<id>[A-Za-z0-9_\u4e00-\u9fff-]+)
    (?:
        \(\[\s*(?P<l_stadium>.*?)\s*\]\)
        | \[\(\s*(?P<l_cyl>.*?)\s*\)\]
        | \[\[\s*(?P<l_sub>.*?)\s*\]\]
        | \(\(\(\s*(?P<l_dblcircle>.*?)\s*\)\)\)
        | \(\(\s*(?P<l_circle>.*?)\s*\)\)
        | \{\{\s*(?P<l_hex>.*?)\s*\}\}
        | \[/(?P<l_para>.*?)/\]
        | \[\\(?P<l_para2>.*?)\\\]
        | \[\s*(?P<l_rect>.*?)\s*\]
        | \(\s*(?P<l_round>.*?)\s*\)
        | \{\s*(?P<l_diam>.*?)\s*\}
        | >\s*(?P<l_flag>.*?)\s*\]
    )?
    (?::::(?P<cls>[A-Za-z0-9_-]+))?
    \s*$
    """,
    re.VERBOSE,
)

_MERMAID_SEQ_MSG_RE = re.compile(
    r"^\s*([^:\-\s][^:\-]*?)\s*(?:-->>|->>|-->|->|--x|-x|--\)|-\))\s*([^:\s][^:]*?)\s*:\s*(.+?)\s*$"
)
_MERMAID_SEQ_PARTICIPANT_RE = re.compile(
    r"^\s*(?:participant|actor)\s+([A-Za-z0-9_\u4e00-\u9fff-]+)(?:\s+as\s+(.+?))?\s*$",
    re.IGNORECASE,
)
_MERMAID_SEQ_NOTE_RE = re.compile(
    r"^\s*Note\s+(?:left\s+of|right\s+of|over)\s+([^:]+?)\s*:\s*(.+?)\s*$",
    re.IGNORECASE,
)
_MERMAID_STATE_ALIAS_RE = re.compile(
    r'^\s*state\s+"([^"]+)"\s+as\s+([A-Za-z0-9_\u4e00-\u9fff-]+)\s*$',
    re.IGNORECASE,
)
_MERMAID_STATE_TRANS_RE = re.compile(
    r"^\s*(\[\*\]|[A-Za-z0-9_\u4e00-\u9fff-]+)\s*-->\s*(\[\*\]|[A-Za-z0-9_\u4e00-\u9fff-]+)(?:\s*:\s*(.+?))?\s*$"
)

_MERMAID_WKWEBVIEW_JXA = r"""
ObjC.import("Cocoa");
ObjC.import("WebKit");
ObjC.import("Foundation");

function run(argv) {
  var htmlPath = argv[0];
  var outPng = argv[1];
  var maxWaitMs = parseInt(argv[2], 10) || 7000;
  var app = $.NSApplication.sharedApplication;
  app.setActivationPolicy($.NSApplicationActivationPolicyProhibited);

  var cfg = $.WKWebViewConfiguration.alloc.init;
  cfg.websiteDataStore = $.WKWebsiteDataStore.nonPersistentDataStore;
  var webview = $.WKWebView.alloc.initWithFrameConfiguration($.NSMakeRect(0, 0, 2000, 1400), cfg);
  var url = $.NSURL.fileURLWithPath(htmlPath);
  var dirUrl = url.URLByDeletingLastPathComponent;
  webview.loadFileURLAllowingReadAccessToURL(url, dirUrl);

  var deadline = Date.now() + maxWaitMs;
  var doneTitle = null;
  var runLoop = $.NSRunLoop.currentRunLoop;
  while (Date.now() < deadline) {
    runLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.05));
    var t = ObjC.unwrap(webview.title);
    if (t && (t.indexOf("DONE:") === 0 || t.indexOf("ERR:") === 0)) {
      doneTitle = t;
      break;
    }
  }
  if (!doneTitle || doneTitle.indexOf("ERR:") === 0) {
    return "FAIL:" + (doneTitle || "TIMEOUT");
  }
  var dims = doneTitle.slice(5).split("x");
  var w = Math.max(200, Math.min(2400, parseInt(dims[0], 10) || 1000));
  var h = Math.max(100, Math.min(2400, parseInt(dims[1], 10) || 400));
  webview.setFrame($.NSMakeRect(0, 0, w, h));
  for (var i = 0; i < 6; i++) {
    runLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.05));
  }

  var snapCfg = $.WKSnapshotConfiguration.alloc.init;
  snapCfg.rect = $.NSMakeRect(0, 0, w, h);
  snapCfg.snapshotWidth = $(Math.min(w * 2, 2400));

  var snapDone = false;
  var snapErr = null;
  var writeOk = false;
  webview.takeSnapshotWithConfigurationCompletionHandler(snapCfg, function(image, error) {
    if (error && !error.isNil()) {
      snapErr = ObjC.unwrap(error.localizedDescription);
    } else if (image && !image.isNil()) {
      var tiff = image.TIFFRepresentation;
      var rep = $.NSBitmapImageRep.imageRepWithData(tiff);
      var pngData = rep.representationUsingTypeProperties($.NSBitmapImageFileTypePNG, $({}));
      writeOk = Boolean(pngData.writeToFileAtomically($(outPng), false));
    } else {
      snapErr = "empty_image";
    }
    snapDone = true;
  });

  var snapDeadline = Date.now() + 4000;
  while (!snapDone && Date.now() < snapDeadline) {
    runLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.05));
  }
  if (snapErr) return "SNAP_ERR:" + snapErr;
  if (!snapDone) return "SNAP_TIMEOUT";
  if (!writeOk) return "WRITE_FAILED";
  return "OK:" + w + "x" + h;
}
"""


def has_mermaid_block(text: str) -> bool:
    """快速检测文本中是否存在 ```mermaid 代码围栏。"""
    s = str(text or "")
    if "```" not in s:
        return False
    return bool(re.search(r"(?im)^[ \t]*`{3,}[ \t]*mermaid(?:\s|$)", s))


def replace_mermaid_blocks(text: str, replacer) -> str:
    """按行状态机扫描并替换全部 ```mermaid ... ``` 代码块（不误伤外层非 mermaid 代码块）。

    replacer(code: str) -> str 接收围栏内的 Mermaid 源码并返回替换文本。
    即使末尾围栏未闭合也会被拦截替换，绝不让原始 Mermaid 语法裸露。
    """
    raw = str(text or "")
    if not has_mermaid_block(raw):
        return raw

    lines = raw.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    n = len(lines)
    outer_fence_ticks = 0

    while i < n:
        line = lines[i]
        stripped = line.lstrip(" \t")
        m_fence = re.match(r"^(`{3,})(.*)$", stripped.rstrip("\r\n"))

        if outer_fence_ticks > 0:
            out.append(line)
            if m_fence and len(m_fence.group(1)) >= outer_fence_ticks and not m_fence.group(2).strip():
                outer_fence_ticks = 0
            i += 1
            continue

        if m_fence:
            ticks = len(m_fence.group(1))
            info = m_fence.group(2).strip()
            lang = info.split()[0].lower() if info else ""
            if lang == "mermaid":
                body_lines: list[str] = []
                i += 1
                while i < n:
                    cur = lines[i]
                    cur_s = cur.lstrip(" \t").rstrip("\r\n")
                    m_end = re.match(r"^(`{3,})\s*$", cur_s)
                    if m_end and len(m_end.group(1)) >= ticks:
                        i += 1
                        break
                    body_lines.append(cur)
                    i += 1
                mermaid_code = "".join(body_lines).strip()
                replacement = str(replacer(mermaid_code) or "").strip()
                if replacement:
                    if out and not out[-1].endswith("\n"):
                        out.append("\n")
                    out.append(replacement + "\n")
                continue
            else:
                outer_fence_ticks = ticks
                out.append(line)
                i += 1
                continue

        out.append(line)
        i += 1

    return "".join(out)


def _mermaid_alt_label(mermaid_code: str) -> str:
    """根据 Mermaid 图类型给出贴合的飞书图片 alt 文本。"""
    for ln in str(mermaid_code or "").splitlines():
        s = ln.strip().lower()
        if not s or s.startswith("%%"):
            continue
        if s.startswith("sequencediagram"):
            return "时序图"
        if s.startswith("statediagram"):
            return "状态图"
        return "流程图"
    return "流程图"


def _can_read_mermaid_dir(candidate: Path) -> tuple[Path, Path] | None:
    """校验目录内同时存在可读的 mermaid.min.js 与 frago-theme.js（兼容沙盒 PermissionError）。"""
    try:
        engine = candidate / "mermaid.min.js"
        theme = candidate / "frago-theme.js"
        if not engine.is_file() or not theme.is_file():
            return None
        with open(engine, "rb") as fh:
            if not fh.read(1):
                return None
        with open(theme, "rb") as fh:
            if not fh.read(1):
                return None
        return engine, theme
    except OSError:
        return None


def _find_mermaid_assets() -> tuple[Path, Path] | None:
    """定位本机 frago 包内置的 mermaid.min.js 与 frago-theme.js（零 Path.home() 依赖，沙盒只读友好，零写盘）。"""
    candidates: list[Path] = []

    # 1. 当前 Python 环境可直接 import frago 时优先读取
    try:
        res_dir = importlib.resources.files("frago.resources.viewer.mermaid")
        p = Path(str(res_dir))
        if p.is_dir():
            candidates.append(p)
    except Exception:  # noqa: BLE001
        pass

    # 2. 相对自身路径（适配随包 Official 路径，兼容 3/4 层目录布局）
    try:
        here_parents = Path(__file__).resolve().parents
        for depth in (3, 4):
            if len(here_parents) > depth:
                candidates.append(here_parents[depth] / "viewer" / "mermaid")
    except OSError:
        pass

    # 3. 通过 PATH 中的 frago 可执行脚本首行 shebang 反推其所属 venv 的 site-packages
    frago_bin = shutil.which("frago")
    if frago_bin:
        try:
            fb = Path(frago_bin)
            if fb.is_file():
                lines = fb.read_text(encoding="utf-8", errors="ignore").splitlines()
                first_line = lines[0].strip() if lines else ""
                if first_line.startswith("#!"):
                    interp = Path(first_line[2:].strip().split()[0])
                    venv_root = interp.parent.parent
                    for sp in venv_root.glob("lib/python*/site-packages/frago/resources/viewer/mermaid"):
                        candidates.append(sp)
        except Exception:  # noqa: BLE001
            pass

    # 4. 当前解释器 prefix / base_prefix / executable 上级目录下的 site-packages
    interp_roots: list[Path] = [Path(sys.prefix), Path(sys.base_prefix)]
    try:
        exe_parents = Path(sys.executable).resolve().parents
        if len(exe_parents) > 1:
            interp_roots.append(exe_parents[1])
    except OSError:
        pass
    for base in interp_roots:
        try:
            for sp in base.glob("lib/python*/site-packages/frago/resources/viewer/mermaid"):
                candidates.append(sp)
        except OSError:
            pass

    seen: set[str] = set()
    for cand in candidates:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        hit = _can_read_mermaid_dir(cand)
        if hit is not None:
            return hit
    return None


def _build_mermaid_render_html(mermaid_code: str, engine_js: str, theme_js: str) -> str:
    """构造自包含 Mermaid 渲染页：柔白卡片底 + 留白圆角 + WebKit foreignObject 修正，深浅模式飞书皆清晰。"""
    escaped = html.escape(str(mermaid_code or ""))
    template = """<!DOCTYPE html><html><head><meta charset="utf-8">
<style>
  html, body {
    margin: 0;
    padding: 0;
    background: #ffffff;
    overflow: hidden;
  }
  #outer {
    display: inline-block;
    padding: 14px;
    background: #f6f8fa;
    box-sizing: border-box;
  }
  #card {
    display: inline-block;
    padding: 26px 32px;
    background: #ffffff;
    border: 1px solid #e6e8ec;
    border-radius: 14px;
    box-sizing: border-box;
  }
</style>
<script>__ENGINE_JS__</script>
<script>__THEME_JS__</script>
</head><body>
<div id="outer"><div id="card"><div class="mermaid">__MERMAID_CODE__</div></div></div>
<script>
(function () {
  try {
    var cfg = fragoMermaid.config("light");
    cfg.themeCSS = (cfg.themeCSS || "") + "\\n" + [
      ".node.done .nodeLabel p, .node.doing .nodeLabel p, .node.blocked .nodeLabel p { position: static !important; display: inline !important; }",
      ".node.done .nodeLabel p::before, .node.doing .nodeLabel p::before, .node.blocked .nodeLabel p::before { position: static !important; right: auto !important; padding-right: 4px !important; display: inline !important; line-height: 1 !important; }",
      ".node.doing .nodeLabel p::before { font-size: 10px !important; vertical-align: 1px !important; }"
    ].join("\\n");
    cfg.flowchart = Object.assign({}, cfg.flowchart, { padding: 14 });
    mermaid.initialize(cfg);
    mermaid.run({ querySelector: ".mermaid" }).then(function () {
      var svg = document.querySelector(".mermaid svg");
      if (!svg) {
        document.title = "ERR:empty_svg";
        return;
      }
      fragoMermaid.postProcess(svg);
      var el = document.getElementById("outer");
      var r = el.getBoundingClientRect();
      document.title = "DONE:" + Math.ceil(r.width) + "x" + Math.ceil(r.height);
    }, function (e) {
      document.title = "ERR:" + String((e && e.message) || e);
    });
  } catch (err) {
    document.title = "ERR:" + String((err && err.message) || err);
  }
})();
</script>
</body></html>"""
    return (
        template.replace("__ENGINE_JS__", engine_js)
        .replace("__THEME_JS__", theme_js)
        .replace("__MERMAID_CODE__", escaped)
    )


def _is_valid_png(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 256:
            return False
        with open(path, "rb") as fh:
            return fh.read(8) == b"\x89PNG\r\n\x1a\n"
    except OSError:
        return False


def _render_mermaid_wkwebview_macos(
    html_path: Path, png_path: Path, tmp_dir: Path, *, timeout: float
) -> tuple[bool, str]:
    """macOS 沙盒实测零拦截方案：原生 WKWebView（nonPersistentDataStore + 2x Retina 截图）。"""
    osascript = "/usr/bin/osascript"
    if platform.system() != "Darwin" or not Path(osascript).is_file():
        return False, "wkwebview_unavailable"

    jxa_path = tmp_dir / "render_mermaid.js"
    jxa_path.write_text(_MERMAID_WKWEBVIEW_JXA, encoding="utf-8")
    wait_ms = str(max(3000, int((timeout - 2.0) * 1000)))
    try:
        res = subprocess.run(
            [osascript, "-l", "JavaScript", str(jxa_path), str(html_path), str(png_path), wait_ms],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, "wkwebview_timeout"
    except OSError as err:
        return False, f"wkwebview_exec_error: {err}"

    out = (res.stdout or "").strip()
    if out.startswith("FAIL:ERR:"):
        return False, f"mermaid_syntax_error: {out[len('FAIL:ERR:'):].strip()}"
    if res.returncode == 0 and out.startswith("OK:") and _is_valid_png(png_path):
        return True, out
    err_detail = out or (res.stderr or "").strip()[:240] or f"rc={res.returncode}"
    return False, f"wkwebview_failed: {err_detail}"


def _render_mermaid_headless_chromium(
    html_path: Path, png_path: Path, tmp_dir: Path, *, timeout: float
) -> tuple[bool, str]:
    """Linux/跨平台无头浏览器渲染备选（在无桌面容器有 chromium/chrome/edge 时生效，缺工具安全降级）。"""
    browser = None
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "microsoft-edge"):
        found = shutil.which(name)
        if found:
            browser = found
            break
    if not browser:
        return False, "headless_browser_unavailable"

    prof_dir = tmp_dir / "prof"
    prof_dir.mkdir(mode=0o700, exist_ok=True)
    cmd = [
        browser,
        "--headless=new",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-crash-reporter",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-sync",
        "--disable-extensions",
        "--hide-scrollbars",
        f"--user-data-dir={prof_dir}",
        "--force-device-scale-factor=2",
        "--window-size=1400,800",
        "--virtual-time-budget=4000",
        f"--screenshot={png_path}",
        html_path.as_uri(),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "headless_browser_timeout"
    except OSError as err:
        return False, f"headless_browser_exec_error: {err}"

    if res.returncode == 0 and _is_valid_png(png_path):
        return True, "headless_browser_ok"
    detail = (res.stderr or "").strip()[:240] or f"rc={res.returncode}"
    return False, f"headless_browser_failed: {detail}"


def _render_mermaid_via_frago_cli_svg(
    mermaid_code: str, png_path: Path, tmp_dir: Path, *, timeout: float
) -> tuple[bool, str]:
    """仅当包内静态脚本不可读且同时具备 frago CLI 与 SVG->PNG 工具时尝试。"""
    frago_bin = shutil.which("frago")
    rsvg = shutil.which("rsvg-convert")
    resvg = shutil.which("resvg")
    if not frago_bin or (not rsvg and not resvg):
        return False, "cli_svg_pipeline_unavailable"

    svg_path = tmp_dir / "diagram.svg"
    try:
        res = subprocess.run(
            [frago_bin, "app", "mermaid", mermaid_code, "-o", str(svg_path)],
            capture_output=True,
            text=True,
            timeout=min(timeout, 8.0),
        )
    except (subprocess.TimeoutExpired, OSError) as err:
        return False, f"frago_app_mermaid_failed: {err}"

    if res.returncode != 0 or not svg_path.is_file():
        return False, f"frago_app_mermaid_rc={res.returncode}"

    conv_cmd = (
        [rsvg, "--background-color=white", "--zoom=2", "-o", str(png_path), str(svg_path)]
        if rsvg
        else [resvg, "--background", "white", "--zoom", "2", str(svg_path), str(png_path)]
    )
    try:
        res2 = subprocess.run(conv_cmd, capture_output=True, text=True, timeout=min(timeout, 6.0))
    except (subprocess.TimeoutExpired, OSError) as err:
        return False, f"svg_to_png_failed: {err}"

    if res2.returncode == 0 and _is_valid_png(png_path):
        return True, "cli_svg_ok"
    return False, f"svg_to_png_rc={res2.returncode}"


def render_mermaid_to_png(
    mermaid_code: str,
    out_png: Path,
    *,
    timeout: float = MERMAID_RENDER_TIMEOUT_SECONDS,
) -> tuple[bool, str]:
    """第一层（真图直嵌）：将 Mermaid 源码渲染为高清白底留白 PNG。

    全部中间文件均放入 0700 独立临时目录并在 finally 彻底清理，绝不触碰共享 /tmp 或落点存储。
    """
    code = str(mermaid_code or "").strip()
    if not code:
        return False, "empty_mermaid"

    disabled = str(os.environ.get("FRAGO_FEISHU_DISABLE_MERMAID_IMAGE") or "").strip().lower()
    if disabled in ("1", "true", "yes"):
        return False, "disabled_by_env"

    with tempfile.TemporaryDirectory(prefix="feishu-mermaid-") as td:
        tmp_dir = Path(td)
        try:
            os.chmod(tmp_dir, 0o700)
        except OSError:
            pass

        assets = _find_mermaid_assets()
        if assets is not None:
            engine_path, theme_path = assets
            try:
                engine_js = engine_path.read_text(encoding="utf-8")
                theme_js = theme_path.read_text(encoding="utf-8")
            except OSError as err:
                return False, f"asset_read_error: {err}"

            html_path = tmp_dir / "diagram.html"
            html_path.write_text(
                _build_mermaid_render_html(code, engine_js, theme_js),
                encoding="utf-8",
            )

            if platform.system() == "Darwin":
                ok, reason = _render_mermaid_wkwebview_macos(html_path, out_png, tmp_dir, timeout=timeout)
                if ok or reason.startswith("mermaid_syntax_error:"):
                    return ok, reason
            else:
                ok, reason = _render_mermaid_headless_chromium(html_path, out_png, tmp_dir, timeout=timeout)
                if ok:
                    return ok, reason
            return False, reason

        return _render_mermaid_via_frago_cli_svg(code, out_png, tmp_dir, timeout=timeout)


def _clean_mermaid_label(raw: str) -> str:
    """清理节点/边标签中的引号、<br> 与多余空白。"""
    s = str(raw or "").strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        s = s[1:-1].strip()
    s = re.sub(r"<br\s*/?>", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _sanitize_mermaid_leak(text: str) -> str:
    """最终防泄漏闸门：确保绝不向飞书裸露 flowchart/sequenceDiagram/:::done 等源码标记。"""
    s = str(text or "")
    s = re.sub(r"(?im)^\s*(?:flowchart|graph)\s+(?:LR|RL|TD|TB|BT)\b[^\n]*$", "", s)
    s = re.sub(r"(?im)^\s*(?:sequenceDiagram|stateDiagram(?:-v2)?|classDiagram|erDiagram|gantt|pie|mindmap|timeline|gitGraph)\b[^\n]*$", "", s)
    s = re.sub(r":::[A-Za-z0-9_-]+", "", s)
    s = re.sub(r"`{3,}\s*mermaid\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _parse_flowchart_node(expr: str) -> tuple[str, str, str]:
    """解析单个节点片段，返回 (node_id, label_or_empty, status_class_or_empty)。"""
    s = str(expr or "").strip().rstrip(";")
    m = _MERMAID_NODE_TOKEN_RE.match(s)
    if not m:
        clean = _clean_mermaid_label(re.sub(r":::[A-Za-z0-9_-]+", "", s))
        return clean, clean, ""
    nid = m.group("id").strip()
    label = ""
    for grp in (
        "l_stadium", "l_cyl", "l_sub", "l_dblcircle", "l_circle",
        "l_hex", "l_para", "l_para2", "l_rect", "l_round", "l_diam", "l_flag",
    ):
        val = m.group(grp)
        if val is not None:
            label = _clean_mermaid_label(val)
            break
    cls = (m.group("cls") or "").strip().lower()
    return nid, label, cls


def _flowchart_to_visual_text(lines: list[str]) -> str:
    """将 flowchart / graph 解析为清爽易读的视觉进度链（单链一行，多分支分层展示）。"""
    node_order: list[str] = []
    node_labels: dict[str, str] = {}
    node_classes: dict[str, str] = {}
    edges: list[tuple[str, str, str]] = []

    def _register_node(nid: str, label: str, cls: str) -> None:
        if not nid:
            return
        if nid not in node_labels:
            node_order.append(nid)
            node_labels[nid] = label or nid
        elif label:
            node_labels[nid] = label
        if cls:
            node_classes[nid] = cls

    # 展开分号分隔语句
    stmts: list[str] = []
    for raw_ln in lines:
        s = raw_ln.strip()
        if not s or s.startswith("%%"):
            continue
        low = s.lower()
        if re.match(r"^(?:flowchart|graph)\s+", low):
            continue
        if re.match(r"^(?:classdef|style|linkstyle|click|direction|end|subgraph)\b", low):
            continue
        for part in s.split(";"):
            p = part.strip()
            if p:
                stmts.append(p)

    for stmt in stmts:
        # 独立 class 绑定语句：class A,B done
        m_cls = re.match(r"^class\s+([A-Za-z0-9_,\s\u4e00-\u9fff-]+?)\s+([A-Za-z0-9_-]+)\s*$", stmt)
        if m_cls:
            ids = [x.strip() for x in m_cls.group(1).split(",") if x.strip()]
            cls_name = m_cls.group(2).strip().lower()
            for nid in ids:
                _register_node(nid, "", cls_name)
            continue

        matches = list(_MERMAID_EDGE_SPLIT_RE.finditer(stmt))
        if not matches:
            nid, label, cls = _parse_flowchart_node(stmt)
            if nid:
                _register_node(nid, label, cls)
            continue

        segments: list[str] = []
        edge_labels: list[str] = []
        pos = 0
        for m in matches:
            segments.append(stmt[pos : m.start()].strip())
            el = (
                m.group("pipe_label")
                or m.group("mid_label")
                or m.group("thick_label")
                or m.group("dot_label")
                or ""
            )
            edge_labels.append(_clean_mermaid_label(el))
            pos = m.end()
        segments.append(stmt[pos:].strip())

        parsed_groups: list[list[str]] = []
        for seg in segments:
            group_ids: list[str] = []
            for part in re.split(r"\s*&\s*", seg):
                nid, label, cls = _parse_flowchart_node(part)
                if nid:
                    _register_node(nid, label, cls)
                    group_ids.append(nid)
            parsed_groups.append(group_ids)

        for idx, el in enumerate(edge_labels):
            left_ids = parsed_groups[idx]
            right_ids = parsed_groups[idx + 1] if idx + 1 < len(parsed_groups) else []
            for src in left_ids:
                for dst in right_ids:
                    edges.append((src, dst, el))

    def _fmt_node(nid: str) -> str:
        cls = node_classes.get(nid, "")
        icon = _MERMAID_STATUS_ICONS.get(cls, "•")
        lbl = node_labels.get(nid, nid)
        return f"{icon} {lbl}"

    if not node_order:
        return "（流程图已自动转换为文本摘要）"

    if not edges:
        return "\n".join(_fmt_node(nid) for nid in node_order)

    # 统计出入度，判断是否为纯粹单线进度链
    out_adj: dict[str, list[tuple[str, str]]] = {nid: [] for nid in node_order}
    in_deg: dict[str, int] = {nid: 0 for nid in node_order}
    for src, dst, el in edges:
        out_adj.setdefault(src, []).append((dst, el))
        in_deg[dst] = in_deg.get(dst, 0) + 1

    is_simple_chain = (
        all(len(out_adj.get(nid, [])) <= 1 for nid in node_order)
        and all(in_deg.get(nid, 0) <= 1 for nid in node_order)
    )
    roots = [nid for nid in node_order if in_deg.get(nid, 0) == 0]

    if is_simple_chain and len(roots) == 1:
        chain_parts: list[str] = []
        visited: set[str] = set()
        cur: str | None = roots[0]
        while cur and cur not in visited:
            visited.add(cur)
            chain_parts.append(_fmt_node(cur))
            nxts = out_adj.get(cur) or []
            if not nxts:
                break
            nxt, el = nxts[0]
            if el:
                chain_parts.append(f"—[{el}]→")
            else:
                chain_parts.append("→")
            cur = nxt
        if len(visited) == len(node_order):
            return " ".join(chain_parts)

    # 多分支 / 多链路：先拼主干链，再展开分支
    rendered_lines: list[str] = []
    visited_edges: set[tuple[str, str, str]] = set()
    start_nodes = roots or [node_order[0]]

    for start in start_nodes:
        # 沿单出度主干前推
        chain: list[str] = [_fmt_node(start)]
        cur = start
        seen_local = {start}
        while True:
            nxts = [e for e in out_adj.get(cur, []) if (cur, e[0], e[1]) not in visited_edges]
            if len(nxts) == 1 and nxts[0][0] not in seen_local:
                dst, el = nxts[0]
                visited_edges.add((cur, dst, el))
                chain.append(f"—[{el}]→" if el else "→")
                chain.append(_fmt_node(dst))
                seen_local.add(dst)
                cur = dst
            else:
                break
        if len(chain) > 1:
            rendered_lines.append(" ".join(chain))

        # 展开当前主干末尾及剩余分支边
        for src, dst, el in edges:
            if (src, dst, el) in visited_edges:
                continue
            visited_edges.add((src, dst, el))
            arrow = f"—[{el}]→" if el else "→"
            rendered_lines.append(f"- {_fmt_node(src)} {arrow} {_fmt_node(dst)}")

    return "\n".join(rendered_lines) if rendered_lines else " → ".join(_fmt_node(n) for n in node_order)


def _sequence_to_visual_text(lines: list[str]) -> str:
    """将 sequenceDiagram 解析为参与方与编号步骤箭头列表。"""
    aliases: dict[str, str] = {}
    participants: list[str] = []
    steps: list[str] = []

    def _display(name: str) -> str:
        k = name.strip()
        disp = aliases.get(k, k)
        if disp and disp not in participants:
            participants.append(disp)
        return disp

    for raw_ln in lines:
        s = raw_ln.strip()
        if not s or s.startswith("%%"):
            continue
        low = s.lower()
        if low.startswith("sequencediagram") or low in ("end", "autonumber"):
            continue
        if re.match(r"^(?:activate|deactivate)\s+", low):
            continue

        m_p = _MERMAID_SEQ_PARTICIPANT_RE.match(s)
        if m_p:
            pid = m_p.group(1).strip()
            pname = _clean_mermaid_label(m_p.group(2) or pid)
            aliases[pid] = pname
            if pname not in participants:
                participants.append(pname)
            continue

        m_n = _MERMAID_SEQ_NOTE_RE.match(s)
        if m_n:
            who = "、".join(_display(x) for x in m_n.group(1).split(",") if x.strip())
            steps.append(f"📝 备注（{who}）：{_clean_mermaid_label(m_n.group(2))}")
            continue

        m_msg = _MERMAID_SEQ_MSG_RE.match(s)
        if m_msg:
            src = _display(m_msg.group(1))
            dst = _display(m_msg.group(2))
            msg = _clean_mermaid_label(m_msg.group(3))
            steps.append(f"{src} → {dst}：{msg}")
            continue

        m_blk = re.match(r"^(?:loop|alt|else|opt|par|and|critical|break)\s+(.+)$", s, re.IGNORECASE)
        if m_blk:
            steps.append(f"▸ {_clean_mermaid_label(m_blk.group(1))}")

    out_lines: list[str] = []
    if participants:
        out_lines.append(f"**时序流程**（{'、'.join(participants)}）")
    else:
        out_lines.append("**时序流程**")
    for idx, st in enumerate(steps, start=1):
        out_lines.append(f"{idx}. {st}")
    if not steps:
        out_lines.append("• （无交互步骤）")
    return "\n".join(out_lines)


def _state_to_visual_text(lines: list[str]) -> str:
    """将 stateDiagram / stateDiagram-v2 解析为状态流转链。"""
    aliases: dict[str, str] = {}
    transitions: list[tuple[str, str, str]] = []

    def _name(tok: str, *, is_src: bool) -> str:
        t = tok.strip()
        if t == "[*]":
            return "开始" if is_src else "结束"
        return aliases.get(t, t)

    for raw_ln in lines:
        s = raw_ln.strip()
        if not s or s.startswith("%%"):
            continue
        low = s.lower()
        if low.startswith("statediagram") or low in ("{", "}", "end") or low.startswith("direction "):
            continue
        m_a = _MERMAID_STATE_ALIAS_RE.match(s)
        if m_a:
            aliases[m_a.group(2).strip()] = _clean_mermaid_label(m_a.group(1))
            continue
        m_t = _MERMAID_STATE_TRANS_RE.match(s)
        if m_t:
            src = _name(m_t.group(1), is_src=True)
            dst = _name(m_t.group(2), is_src=False)
            ev = _clean_mermaid_label(m_t.group(3) or "")
            transitions.append((src, dst, ev))

    if not transitions:
        return "**状态流转**\n• （状态图已转换为文本摘要）"

    out_lines = ["**状态流转**"]
    for idx, (src, dst, ev) in enumerate(transitions, start=1):
        arrow = f"—[{ev}]→" if ev else "→"
        out_lines.append(f"{idx}. {src} {arrow} {dst}")
    return "\n".join(out_lines)


def mermaid_to_visual_text(mermaid_code: str) -> str:
    """第二层（零失败视觉进度条兜底）：解析 Mermaid 内容为清爽可读文本，严禁裸露原始语法。"""
    raw = str(mermaid_code or "").strip()
    if not raw:
        return "（示意图）"

    lines = raw.splitlines()
    first_nonempty = ""
    for ln in lines:
        s = ln.strip()
        if s and not s.startswith("%%"):
            first_nonempty = s.lower()
            break

    if re.match(r"^(?:flowchart|graph)\b", first_nonempty):
        result = _flowchart_to_visual_text(lines)
    elif first_nonempty.startswith("sequencediagram"):
        result = _sequence_to_visual_text(lines)
    elif first_nonempty.startswith("statediagram"):
        result = _state_to_visual_text(lines)
    else:
        # 其余图型（gantt / pie / mindmap / classDiagram / erDiagram / timeline 等）提取可读行
        items: list[str] = []
        title_line = ""
        for idx, ln in enumerate(lines):
            s = ln.strip()
            if not s or s.startswith("%%"):
                continue
            low = s.lower()
            if idx == 0 or re.match(
                r"^(?:gantt|pie|mindmap|classdiagram|erdiagram|timeline|gitgraph|journey|quadrantchart|requirementdiagram|c4context)\b",
                low,
            ):
                m_pie_t = re.match(r"^pie\s+title\s+(.+)$", s, re.IGNORECASE)
                if m_pie_t:
                    title_line = _clean_mermaid_label(m_pie_t.group(1))
                continue
            if re.match(r"^(?:dateformat|axisformat|excludes|includes|tickinterval|weekday|classdef|style|end)\b", low):
                continue
            if low.startswith("title "):
                title_line = _clean_mermaid_label(s[6:])
                continue
            if low.startswith("section "):
                items.append(f"**{_clean_mermaid_label(s[8:])}**")
                continue
            cleaned = _clean_mermaid_label(re.sub(r":::[A-Za-z0-9_-]+", "", s))
            if cleaned:
                items.append(f"• {cleaned}")
        head = f"**{title_line}**" if title_line else "**图示摘要**"
        result = "\n".join([head, *items]) if items else head

    sanitized = _sanitize_mermaid_leak(result)
    return sanitized or "（流程图已自动转换为文本摘要）"


def replace_mermaid_with_visual_text(text: str) -> str:
    """将文本内全部 ```mermaid ... ``` 代码块替换为第二层清爽视觉进度链/步骤清单。"""
    return replace_mermaid_blocks(text, mermaid_to_visual_text)


def _compile_markdown_block_to_elements(
    md_text: str,
    *,
    allow_nested_collapse: bool,
    table_counter: list[int],
    mermaid_elements: dict[str, dict] | None = None,
) -> list[dict]:
    """把一段 Markdown 编译为 Card 2.0 元素列表（img / hr / native table / compact list / collapsible code / markdown）。"""
    lines = md_text.splitlines()
    elements: list[dict] = []
    buf: list[str] = []

    def _flush_buf() -> None:
        chunk = "\n".join(buf).strip()
        buf.clear()
        if chunk:
            elements.append({"tag": "markdown", "content": chunk})

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()

        # 0. Mermaid 真图占位块（直接就地插入 Card 2.0 img 元素，绝不误折进 collapsible_panel）
        if mermaid_elements and _MERMAID_SLOT_PREFIX in line:
            m_slot = _MERMAID_SLOT_RE.search(line)
            if m_slot:
                token = m_slot.group(0)
                before = line[: m_slot.start()].strip()
                after = line[m_slot.end() :].strip()
                if before:
                    buf.append(before)
                _flush_buf()
                img_el = mermaid_elements.get(token)
                if img_el:
                    elements.append(copy.deepcopy(img_el))
                if after:
                    buf.append(after)
                i += 1
                continue

        # 1. 代码块围栏
        if stripped.startswith("```"):
            fence_lines = [line]
            i += 1
            while i < n:
                fence_lines.append(lines[i])
                if lines[i].strip().startswith("```"):
                    i += 1
                    break
                i += 1
            code_body_lines = max(0, len(fence_lines) - 2)
            block_str = "\n".join(fence_lines)
            if allow_nested_collapse and code_body_lines > COLLAPSE_CODE_LINES_THRESHOLD:
                _flush_buf()
                elements.append(
                    _make_collapsible_panel(
                        f"代码({code_body_lines}行)",
                        [{"tag": "markdown", "content": block_str}],
                        expanded=False,
                    )
                )
            else:
                buf.append(block_str)
            continue

        # 2. 分割线
        if _MD_HR_RE.match(line):
            _flush_buf()
            elements.append({"tag": "hr"})
            i += 1
            continue

        # 3. GFM 表格
        if "|" in line and i + 1 < n and _MD_TABLE_SEP_RE.match(lines[i + 1]):
            headers = _split_table_row(line)
            i += 2
            rows: list[list[str]] = []
            while i < n and "|" in lines[i] and lines[i].strip():
                if _MD_HR_RE.match(lines[i]) or lines[i].strip().startswith("```"):
                    break
                rows.append(_split_table_row(lines[i]))
                i += 1
            if _can_use_native_table(headers, rows, table_counter[0]):
                _flush_buf()
                elements.append(_build_native_table_element(headers, rows))
                table_counter[0] += 1
            else:
                buf.append(_table_to_compact_list_md(headers, rows))
            continue

        buf.append(line)
        i += 1

    _flush_buf()
    return elements


def _split_top_level_sections(text: str) -> list[tuple[str, int, str]]:
    """按二级/三级标题与『细节/附录：』切分章节（忽略代码块内部）。

    返回 [(section_title, level, section_body), ...]，level=0 表示开头导语段。
    """
    sections: list[tuple[str, int, str]] = []
    cur_title = ""
    cur_level = 0
    cur_lines: list[str] = []
    in_fence = False

    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            cur_lines.append(line)
            continue
        if not in_fence:
            m = re.match(r"^\s*(#{2,3})\s+(.+?)\s*$", line)
            if m:
                if cur_lines or cur_title:
                    sections.append((cur_title, cur_level, "\n".join(cur_lines).strip()))
                cur_level = len(m.group(1))
                cur_title = m.group(2).strip()
                cur_lines = []
                continue
            m_label = re.match(
                r"^\s*(细节|附录|原始日志|参考文件|技术细节|排查过程|排查细节|完整日志|详细日志)[：:]\s*(.*)$",
                line,
            )
            if m_label:
                if cur_lines or cur_title:
                    sections.append((cur_title, cur_level, "\n".join(cur_lines).strip()))
                cur_level = 2
                cur_title = m_label.group(1).strip()
                rest = m_label.group(2).strip()
                cur_lines = [rest] if rest else []
                continue
        cur_lines.append(line)

    if cur_lines or cur_title:
        sections.append((cur_title, cur_level, "\n".join(cur_lines).strip()))
    return sections


def _serialized_bytes(obj: dict) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _enforce_card_size_limit(card: dict, max_bytes: int = MAX_CARD_JSON_BYTES) -> dict:
    """硬约束 Card 2.0 序列化体积 <= max_bytes（默认 28KB），绝不超限失败。"""
    if _serialized_bytes(card) <= max_bytes:
        return card

    notice = "\n\n……（全文较长，已截断，完整版见群云文档或附件）"
    elements = card.get("body", {}).get("elements") or []

    # 第 1 步：优先裁剪折叠面板内的正文（倒序）
    for el in reversed(elements):
        if _serialized_bytes(card) <= max_bytes:
            return card
        if el.get("tag") == "collapsible_panel":
            sub_els = el.get("elements") or []
            for sel in reversed(sub_els):
                if sel.get("tag") == "markdown":
                    content = str(sel.get("content") or "")
                    while len(content) > 80 and _serialized_bytes(card) > max_bytes:
                        content = content[: max(60, len(content) // 2)]
                        sel["content"] = content.rstrip() + "…"

    # 第 2 步：若仍超限，截断主正文 markdown（倒序）
    for el in reversed(elements):
        if _serialized_bytes(card) <= max_bytes:
            return card
        if el.get("tag") == "markdown":
            content = str(el.get("content") or "")
            while len(content) > 120 and _serialized_bytes(card) > max_bytes:
                content = content[: max(80, int(len(content) * 0.65))]
                el["content"] = content.rstrip() + notice

    # 第 3 步：极端情况逐项移除尾部多余折叠面板/元素直到满足硬上限
    while len(elements) > 1 and _serialized_bytes(card) > max_bytes:
        elements.pop()
    if elements and elements[0].get("tag") == "markdown" and _serialized_bytes(card) > max_bytes:
        text_val = str(elements[0].get("content") or "")
        while len(text_val) > 40 and _serialized_bytes(card) > max_bytes:
            text_val = text_val[: len(text_val) // 2]
            elements[0]["content"] = text_val.rstrip() + notice

    return card


def build_reading_card_2_0(
    text: str,
    *,
    card_title: str = "",
    card_subtitle: str = "",
    card_theme: str = "wathet",
    uploaded_images: list[tuple[str, str]] | None = None,
    action_links: list[dict] | None = None,
    collapsible_sections: list[dict] | None = None,
    collected_refs: list[str] | None = None,
    mermaid_elements: dict[str, dict] | None = None,
) -> dict:
    """将正文编译为符合 C2 视觉调性与阈值的飞书 Card JSON 2.0 阅读卡。"""
    body_text = str(text or "").strip()
    effective_title = str(card_title or "").strip()
    effective_subtitle = str(card_subtitle or "").strip()
    theme = str(card_theme or "wathet").strip().lower()
    if theme not in VALID_CARD_THEMES:
        theme = "wathet"

    # 眉栏克制铁律：仅显式传 card_title 或首行是 # 一级标题时启用眉栏，否则无头极简白卡
    lines = body_text.splitlines()
    first_nonempty_idx = next((idx for idx, ln in enumerate(lines) if ln.strip()), None)
    if first_nonempty_idx is not None:
        m_h1 = re.match(r"^\s*#\s+(.+?)\s*$", lines[first_nonempty_idx])
        if m_h1:
            h1_text = m_h1.group(1).strip()
            if not effective_title:
                effective_title = h1_text
                lines.pop(first_nonempty_idx)
                body_text = "\n".join(lines).strip()
            elif effective_title == h1_text:
                lines.pop(first_nonempty_idx)
                body_text = "\n".join(lines).strip()

    elements: list[dict] = []
    table_counter = [0]

    sections = _split_top_level_sections(body_text)
    last_idx = len(sections) - 1
    for sec_idx, (sec_title, sec_level, sec_body) in enumerate(sections):
        has_mermaid_slot = bool(
            (mermaid_elements and _MERMAID_SLOT_RE.search(sec_body or ""))
            or has_mermaid_block(sec_body or "")
        )
        # 兜底防线：即便调用方直接调 build_reading_card_2_0，也绝不允许裸 Mermaid 围栏进入 Card 2.0
        if has_mermaid_block(sec_body or ""):
            sec_body = replace_mermaid_with_visual_text(sec_body or "")

        if sec_level == 0:
            if sec_body:
                elements.extend(
                    _compile_markdown_block_to_elements(
                        sec_body,
                        allow_nested_collapse=True,
                        table_counter=table_counter,
                        mermaid_elements=mermaid_elements,
                    )
                )
            continue

        # PM-RELEASE-20261227-FEISHU-COLLAPSE-FIX:
        # 彻底废止按位置/总字数盲折普通业务小节；仅折叠白名单辅料标题且不含 Mermaid 的区块
        should_fold = _is_detail_heading(sec_title) and not has_mermaid_slot
        if should_fold:
            fold_body, released_tail, closed_by_hr = _split_collapsible_body_and_released_tail(
                sec_body or "",
                is_last_section=(sec_idx == last_idx),
            )
            # 空壳防护：剥离尾段后若主体为空，不生成空折叠面板
            if fold_body:
                panel_elements = _compile_markdown_block_to_elements(
                    fold_body,
                    allow_nested_collapse=False,
                    table_counter=table_counter,
                    mermaid_elements=mermaid_elements,
                )
                elements.append(_make_collapsible_panel(sec_title, panel_elements, expanded=False))
            if released_tail:
                if closed_by_hr and fold_body:
                    elements.append({"tag": "hr"})
                elements.extend(
                    _compile_markdown_block_to_elements(
                        released_tail,
                        allow_nested_collapse=True,
                        table_counter=table_counter,
                        mermaid_elements=mermaid_elements,
                    )
                )
        else:
            heading_prefix = f"**{sec_title}**"
            combined = f"{heading_prefix}\n\n{sec_body}" if sec_body else heading_prefix
            elements.extend(
                _compile_markdown_block_to_elements(
                    combined,
                    allow_nested_collapse=True,
                    table_counter=table_counter,
                    mermaid_elements=mermaid_elements,
                )
            )

    # 内嵌图片（图文混排）
    for img_key, alt_text in uploaded_images or []:
        elements.append(
            {
                "tag": "img",
                "img_key": img_key,
                "alt": {"tag": "plain_text", "content": _truncate_text(alt_text or "图片", 60)},
                "mode": "fit_horizontal",
            }
        )

    # 显式传入的折叠区
    for sec in collapsible_sections or []:
        if not isinstance(sec, dict):
            continue
        sec_t = str(sec.get("title") or "展开详情").strip()
        sec_c = str(sec.get("content") or "").strip()
        sec_exp = bool(sec.get("expanded", False))
        if not sec_c:
            continue
        if has_mermaid_block(sec_c):
            sec_c = replace_mermaid_with_visual_text(sec_c)
        sub_els = _compile_markdown_block_to_elements(
            sec_c,
            allow_nested_collapse=False,
            table_counter=table_counter,
            mermaid_elements=mermaid_elements,
        )
        elements.append(_make_collapsible_panel(sec_t, sub_els, expanded=sec_exp))

    # 清洗归集的本机参考文件名清单（默认折叠，零本机隐私前缀）
    if collected_refs:
        ref_lines = "\n".join(f"- `{r}`" for r in collected_refs[:20])
        if len(collected_refs) > 20:
            ref_lines += f"\n- ……等共 {len(collected_refs)} 项"
        elements.append(
            _make_collapsible_panel(
                "本机参考文件",
                [{"tag": "markdown", "content": ref_lines}],
                expanded=False,
            )
        )

    # 底部跳转按钮组
    valid_links = [
        lk
        for lk in (action_links or [])
        if isinstance(lk, dict)
        and str(lk.get("label") or "").strip()
        and str(lk.get("url") or "").strip()
    ]
    if valid_links:
        btn_columns = []
        for lk in valid_links[:4]:
            btn_type = str(lk.get("type") or "default").strip()
            if btn_type not in ("primary", "default", "danger"):
                btn_type = "default"
            btn_columns.append(
                {
                    "tag": "column",
                    "width": "auto",
                    "elements": [
                        {
                            "tag": "button",
                            "text": {
                                "tag": "plain_text",
                                "content": _truncate_text(str(lk["label"]).strip(), 32),
                            },
                            "type": btn_type,
                            "behaviors": [
                                {
                                    "type": "open_url",
                                    "default_url": str(lk["url"]).strip(),
                                }
                            ],
                        }
                    ],
                }
            )
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "horizontal_spacing": "small",
                "columns": btn_columns,
            }
        )

    if not elements:
        elements.append({"tag": "markdown", "content": body_text or "（空消息）"})

    card: dict = {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "wide_screen_mode": True,
            "width_mode": "fill",
        },
        "body": {"elements": elements},
    }
    if effective_title:
        header: dict = {
            "template": theme,
            "title": {
                "tag": "plain_text",
                "content": _truncate_text(effective_title, 100),
            },
        }
        if effective_subtitle:
            header["subtitle"] = {
                "tag": "plain_text",
                "content": _truncate_text(effective_subtitle, 100),
            }
        card["header"] = header

    return _enforce_card_size_limit(card, MAX_CARD_JSON_BYTES)


def build_rich_post(
    text: str,
    *,
    title: str = "",
    uploaded_images: list[tuple[str, str]] | None = None,
    action_links: list[dict] | None = None,
    collected_refs: list[str] | None = None,
) -> dict:
    """L2 富文本 post 载荷（zh_cn + md 标签 + 内嵌图 + 链接，绝不裸露 Mermaid 源码）。"""
    md_body = str(text or "").strip()
    if has_mermaid_block(md_body):
        md_body = replace_mermaid_with_visual_text(md_body)
    post_title = str(title or "").strip()
    if not post_title:
        lines = md_body.splitlines()
        for idx, ln in enumerate(lines):
            if ln.strip():
                m = re.match(r"^\s*#\s+(.+?)\s*$", ln)
                if m:
                    post_title = m.group(1).strip()
                    lines.pop(idx)
                    md_body = "\n".join(lines).strip()
                break

    if collected_refs:
        md_body += "\n\n参考文件：" + "、".join(collected_refs[:10])

    content_rows: list[list[dict]] = []
    if md_body:
        content_rows.append([{"tag": "md", "text": md_body}])
    for img_key, _ in uploaded_images or []:
        content_rows.append([{"tag": "img", "image_key": img_key}])
    for lk in action_links or []:
        if isinstance(lk, dict) and str(lk.get("url") or "").strip():
            lbl = str(lk.get("label") or lk["url"]).strip()
            content_rows.append([{"tag": "a", "text": lbl, "href": str(lk["url"]).strip()}])

    if not content_rows:
        content_rows.append([{"tag": "text", "text": "（空消息）"}])

    payload = {
        "zh_cn": {
            "title": _truncate_text(post_title, 100),
            "content": content_rows,
        }
    }
    # 保护 28KB 体积上限
    while _serialized_bytes(payload) > MAX_POST_JSON_BYTES and content_rows:
        first = content_rows[0][0]
        if first.get("tag") == "md" and len(first.get("text", "")) > 200:
            first["text"] = first["text"][: int(len(first["text"]) * 0.7)].rstrip() + "\n……（已截断）"
        else:
            break
    return payload


# 飞书决策卡满宽布局与按钮防截断基线（与 src/frago/ontology/frago.json
# ChannelRenderingCapability.channel_profiles.feishu 保持单真源一致）
DECISION_CARD_WIDTH_MODE = "fill"
DECISION_BUTTON_WIDTH = "fill"
DECISION_BUTTON_MAX_DISPLAY_UNITS = 32
_FROZEN_ANSWER_PREFIX_RE = re.compile(r"^\s*【answer】\s*")
_FROZEN_OPEN_ID_RE = re.compile(r"\bou_[0-9a-zA-Z]{8,}\b")


def _char_display_units(ch: str) -> int:
    if not ch:
        return 0
    cp = ord(ch)
    if cp < 128:
        return 1
    eaw = unicodedata.east_asian_width(ch)
    if eaw in ("W", "F", "A"):
        return 2
    if cp >= 0x2600:
        return 2
    return 1


def _display_units(text: str) -> int:
    return sum(_char_display_units(ch) for ch in str(text or ""))


def _truncate_display_units(text: str, max_units: int = DECISION_BUTTON_MAX_DISPLAY_UNITS) -> str:
    s = str(text or "").strip()
    if max_units <= 0 or not s:
        return ""
    if _display_units(s) <= max_units:
        return s
    ellipsis = "…"
    budget = max(0, max_units - _char_display_units(ellipsis))
    out: list[str] = []
    used = 0
    for ch in s:
        u = _char_display_units(ch)
        if used + u > budget:
            break
        out.append(ch)
        used += u
    return "".join(out).rstrip() + ellipsis


def _format_option_core(key: str, label: str) -> str:
    k = str(key or "").strip()
    lbl = str(label or "").strip()
    if k and lbl:
        if k == lbl:
            return k
        return f"{k} · {lbl}"
    return k or lbl


def _option_label(opt: dict, *, max_units: int = DECISION_BUTTON_MAX_DISPLAY_UNITS) -> str:
    """方案 3A 按钮/下拉文案：三档前缀（⚠ / ★ / 无）+ KEY == label 去重 + 32 视觉单位收敛。"""
    key = str(opt.get("key") or "").strip()
    label = str(opt.get("label") or key).strip()
    irreversible = opt.get("reversible") is False
    recommended = bool(opt.get("recommended"))
    if irreversible:
        prefix = "⚠ "
    elif recommended:
        prefix = "★ "
    else:
        prefix = ""

    if not key or key == label:
        return _truncate_display_units(f"{prefix}{key or label}", max_units)

    head = f"{prefix}{key} · "
    full = f"{head}{label}"
    if _display_units(full) <= max_units:
        return full

    rem_budget = max_units - _display_units(head)
    if rem_budget <= _char_display_units("…"):
        return _truncate_display_units(full, max_units)
    return head + _truncate_display_units(label, rem_budget)


def _format_remaining_phrase_zh(remaining_seconds: float) -> str:
    sec = max(0.0, float(remaining_seconds))
    if sec >= 3570:
        return f"约 {max(1, int(round(sec / 3600.0)))} 小时"
    if sec > 90:
        return f"约 {max(2, int(round(sec / 60.0)))} 分钟"
    if sec > 45:
        return "约 1 分钟"
    if sec > 15:
        rounded = max(20, int(round(sec / 10.0) * 10))
        return f"约 {rounded} 秒"
    return f"最后 {max(1, int(round(sec)))} 秒"


def _sanitize_frozen_copy(text: str) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    s = _FROZEN_ANSWER_PREFIX_RE.sub("", s)
    s = _FROZEN_OPEN_ID_RE.sub("", s)
    s = re.sub(r"(?i)\bWebUI\b", "工作台", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


def build_decision_card_2_0(card: dict, intro_text: str = "", *, now: float | None = None) -> dict:
    """将结构化 decision_card 构造为满宽、方案 3A 防截断且支持倒计时自动选的飞书 Card JSON 2.0 载荷。"""
    if not isinstance(card, dict):
        raise ValueError("decision_card 必须是对象")

    card_type = str(card.get("type") or "single-choice").strip()
    if card_type not in VALID_DECISION_CARD_TYPES:
        raise ValueError(
            f"不支持的 decision_card.type: {card_type!r}（支持 {' | '.join(VALID_DECISION_CARD_TYPES)}）"
        )

    cid = str(card.get("correlation_id") or "").strip()
    question = str(card.get("question") or "").strip()
    why = str(card.get("why") or "").strip()
    from_who = str(card.get("from") or "").strip()
    request_text = str(card.get("request") or "").strip()
    changes_raw = card.get("changes")
    changes = (
        "；".join(str(c).strip() for c in changes_raw if str(c).strip())
        if isinstance(changes_raw, list)
        else str(changes_raw or "").strip()
    )
    draft = str(card.get("draft") or "")
    suggestions = [str(s).strip() for s in (card.get("suggestions") or []) if str(s).strip()]
    multi = bool(card.get("multi", False))
    options = [o for o in (card.get("options") or []) if isinstance(o, dict)]
    has_irreversible = any(opt.get("reversible") is False for opt in options)
    allowed_operator_labels = [
        str(x).strip()
        for x in (card.get("allowed_operator_labels") or [])
        if str(x or "").strip()
    ]
    allowed_operators = [
        str(x).strip()
        for x in (card.get("allowed_operators") or [])
        if str(x or "").strip()
    ]
    assignee_display = allowed_operator_labels or allowed_operators
    require_all = bool(card.get("require_all", False))
    raw_progress = card.get("countersign_progress")
    countersign_block_md = ""
    if require_all:
        if isinstance(raw_progress, dict):
            confirmed_items = [x for x in (raw_progress.get("confirmed") or []) if isinstance(x, dict)]
            pending_items = [x for x in (raw_progress.get("pending") or []) if isinstance(x, dict)]
            confirmed_count = int(raw_progress.get("confirmed_count", len(confirmed_items)))
            pending_count = int(raw_progress.get("pending_count", len(pending_items)))
            total_count = int(raw_progress.get("total", confirmed_count + pending_count))
        else:
            confirmed_items = []
            pending_items = [{"label": name} for name in assignee_display]
            confirmed_count = 0
            pending_count = len(pending_items)
            total_count = len(pending_items)

        if total_count > 0:
            cs_lines: list[str] = [f"**全员会签（已确认 {confirmed_count}/{total_count}）**"]
            if confirmed_count > 0:
                conf_parts: list[str] = []
                for entry in confirmed_items:
                    lbl = str(
                        entry.get("label")
                        or entry.get("operator_label")
                        or entry.get("operator_id")
                        or ""
                    ).strip()
                    choice_sum = str(entry.get("choice_summary") or "").strip()
                    if choice_sum:
                        conf_parts.append(f"{lbl}（{_truncate_text(choice_sum, 60)}）")
                    elif lbl:
                        conf_parts.append(lbl)
                if conf_parts:
                    cs_lines.append(f"✅ **已确认**：{_truncate_text('、'.join(conf_parts), 400)}")
            if pending_count > 0:
                pend_names = [
                    str(entry.get("label") or entry.get("operator_id") or "").strip()
                    for entry in pending_items
                ]
                pend_names = [n for n in pend_names if n]
                if pend_names:
                    cs_lines.append(f"⏳ **待确认**：{_truncate_text('、'.join(pend_names), 240)}")
            cs_lines.append("每位指定成员各自提交一次；全员确认后卡片自动锁定。")
            countersign_block_md = "\n".join(cs_lines)

    auto_state = str(card.get("auto_select_state") or "none").strip()
    auto_at = card.get("auto_select_at")
    auto_opt_key = str(card.get("auto_select_option") or card.get("recommended") or "").strip()
    auto_meta = card.get("auto_select_meta") if isinstance(card.get("auto_select_meta"), dict) else {}
    ts_now = float(now if now is not None else time.time())
    is_countdown_armed = (
        auto_state == "armed"
        and auto_at is not None
        and not has_irreversible
        and card_type == "single-choice"
        and bool(auto_opt_key)
    )
    is_offline_cancelled = (
        auto_state == "cancelled"
        and str(auto_meta.get("reason") or "") == "offline_grace_exceeded"
    )

    title_text = "请确认（含不可撤回操作）" if has_irreversible else "需要你的决策确认"
    explicit_title = str(card.get("card_title") or card.get("title") or "").strip()
    if explicit_title and explicit_title != question:
        title_text = explicit_title

    def _assemble(intro_lim: int, why_lim: int, q_lim: int, changes_lim: int) -> dict:
        elements: list[dict] = []

        if countersign_block_md:
            elements.append(
                {
                    "tag": "markdown",
                    "content": countersign_block_md,
                }
            )
        elif assignee_display:
            assignee_text = _truncate_text("、".join(assignee_display), 200)
            elements.append(
                {
                    "tag": "markdown",
                    "content": f"**指定决策人**：{assignee_text}（仅限指定成员操作）",
                }
            )

        intro_val = _truncate_text(str(intro_text or "").strip(), intro_lim)
        if intro_val:
            elements.append({"tag": "markdown", "content": intro_val})

        md_parts: list[str] = []
        if from_who:
            md_parts.append(f"**发起方**：{from_who}")
        if request_text:
            md_parts.append(f"**转交请求**：{_truncate_text(request_text, why_lim)}")
        if changes:
            md_parts.append(f"**变更说明**：{_truncate_text(changes, changes_lim)}")

        q_val = _truncate_text(question, q_lim)
        if q_val:
            md_parts.append(f"**{q_val}**")
        why_val = _truncate_text(why, why_lim)
        if why_val:
            md_parts.append(f"说明：{why_val}")

        if is_countdown_armed:
            due_ts = float(auto_at)
            rem_phrase = _format_remaining_phrase_zh(max(1.0, due_ts - ts_now))
            due_ms = int(round(due_ts * 1000))
            rec_opt = next(
                (o for o in options if str(o.get("key") or "").strip() == auto_opt_key),
                None,
            )
            rec_display = _format_option_core(
                auto_opt_key,
                str((rec_opt or {}).get("label") or auto_opt_key),
            )
            md_parts.append(
                f"⏱ **倒计时自动确认**：{rem_phrase}（将于 "
                f'<local_datetime millisecond="{due_ms}" format_type="time_sec"></local_datetime>'
                f" 自动选择 **{rec_display}** 并继续执行）"
            )
        elif is_offline_cancelled:
            md_parts.append(
                "ℹ 因服务曾离线超过倒计时窗口，已暂停自动选择，请手动确认。"
            )

        if options:
            opt_lines = []
            for opt in options:
                key = str(opt.get("key") or "").strip()
                label = str(opt.get("label") or key).strip()
                effect = str(opt.get("effect") or "").strip()
                tags = []
                if opt.get("recommended"):
                    tags.append("推荐")
                if opt.get("reversible") is False:
                    tags.append("不可撤回")
                tag_str = f"（{' · '.join(tags)}）" if tags else ""
                core = _format_option_core(key, label)
                line = f"- **{core}**{tag_str}"
                if effect:
                    line += f" —— {_truncate_text(effect, 240)}"
                opt_lines.append(line)
            md_parts.append("\n".join(opt_lines))

        if md_parts:
            elements.append({"tag": "markdown", "content": "\n\n".join(md_parts)})

        select_options = [
            {
                "text": {"tag": "plain_text", "content": _option_label(opt, max_units=80)},
                "value": str(opt.get("key") or "").strip(),
            }
            for opt in options
            if str(opt.get("key") or "").strip()
        ]

        if card_type == "single-choice":
            if card.get("allow_note"):
                form_elements: list[dict] = [
                    {
                        "tag": "select_static",
                        "name": "selected_keys",
                        "placeholder": {"tag": "plain_text", "content": "请选择一个选项"},
                        "options": select_options,
                    },
                    {
                        "tag": "input",
                        "name": "note",
                        "placeholder": {"tag": "plain_text", "content": "补充说明（可选）"},
                    },
                    {
                        "tag": "button",
                        "name": "submit_btn",
                        "width": DECISION_BUTTON_WIDTH,
                        "text": {"tag": "plain_text", "content": "提交选择"},
                        "type": "primary",
                        "form_action_type": "submit",
                        "value": {"correlation_id": cid, "action": "submit_form"},
                    },
                ]
                elements.append({
                    "tag": "form",
                    "name": "decision_form",
                    "elements": form_elements,
                })
            else:
                for opt in options:
                    key = str(opt.get("key") or "").strip()
                    if not key:
                        continue
                    label = str(opt.get("label") or key).strip()
                    effect = str(opt.get("effect") or "").strip()
                    recommended = bool(opt.get("recommended"))
                    reversible = opt.get("reversible", True)

                    btn: dict = {
                        "tag": "button",
                        "width": DECISION_BUTTON_WIDTH,
                        "text": {
                            "tag": "plain_text",
                            "content": _option_label(opt, max_units=DECISION_BUTTON_MAX_DISPLAY_UNITS),
                        },
                        "type": "danger" if reversible is False else ("primary" if recommended else "default"),
                        "value": {
                            "correlation_id": cid,
                            "key": key,
                            "action": "select_option",
                        },
                    }
                    if reversible is False:
                        btn["confirm"] = {
                            "title": {"tag": "plain_text", "content": "不可撤回操作确认"},
                            "text": {
                                "tag": "plain_text",
                                "content": _truncate_text(
                                    effect or f"确认执行 {_format_option_core(key, label)}？此操作不可撤回。",
                                    240,
                                ),
                            },
                        }
                    elements.append(btn)

            if is_countdown_armed:
                elements.append({"tag": "hr"})
                elements.append({
                    "tag": "button",
                    "width": DECISION_BUTTON_WIDTH,
                    "text": {
                        "tag": "plain_text",
                        "content": _truncate_display_units(
                            "取消自动选（留待我手动决定）", DECISION_BUTTON_MAX_DISPLAY_UNITS
                        ),
                    },
                    "type": "default",
                    "value": {
                        "correlation_id": cid,
                        "action": "cancel_auto_select",
                    },
                })

        elif card_type == "multi-choice":
            if has_irreversible:
                elements.append({
                    "tag": "markdown",
                    "content": "⚠ 所列选项包含不可撤回操作，请仔细核对后再提交。",
                })
            elements.append({
                "tag": "form",
                "name": "decision_form",
                "elements": [
                    {
                        "tag": "multi_select_static",
                        "name": "selected_keys",
                        "placeholder": {"tag": "plain_text", "content": "请勾选一个或多个选项"},
                        "options": select_options,
                    },
                    {
                        "tag": "input",
                        "name": "note",
                        "placeholder": {"tag": "plain_text", "content": "补充说明（可选）"},
                    },
                    {
                        "tag": "button",
                        "name": "submit_btn",
                        "width": DECISION_BUTTON_WIDTH,
                        "text": {"tag": "plain_text", "content": "提交多选"},
                        "type": "primary",
                        "form_action_type": "submit",
                        "value": {"correlation_id": cid, "action": "submit_form"},
                    },
                ],
            })

        elif card_type == "text-answer":
            for sug in suggestions[:5]:
                elements.append({
                    "tag": "button",
                    "width": DECISION_BUTTON_WIDTH,
                    "text": {
                        "tag": "plain_text",
                        "content": _truncate_display_units(sug, DECISION_BUTTON_MAX_DISPLAY_UNITS),
                    },
                    "type": "default",
                    "value": {
                        "correlation_id": cid,
                        "action": "quick_suggestion",
                        "suggestion_text": sug,
                    },
                })
            input_el: dict = {
                "tag": "input",
                "name": "answer_text",
                "placeholder": {"tag": "plain_text", "content": "请输入答复内容"},
            }
            if draft:
                input_el["default_value"] = _truncate_text(draft, 1200)
            elements.append({
                "tag": "form",
                "name": "decision_form",
                "elements": [
                    input_el,
                    {
                        "tag": "button",
                        "name": "submit_btn",
                        "width": DECISION_BUTTON_WIDTH,
                        "text": {"tag": "plain_text", "content": "提交答复"},
                        "type": "primary",
                        "form_action_type": "submit",
                        "value": {"correlation_id": cid, "action": "submit_form"},
                    },
                ],
            })

        else:  # choice-and-text
            selector_tag = "multi_select_static" if multi else "select_static"
            input_el = {
                "tag": "input",
                "name": "answer_text",
                "placeholder": {"tag": "plain_text", "content": "可补充说明或直接修改草稿"},
            }
            if draft:
                input_el["default_value"] = _truncate_text(draft, 1200)
            elements.append({
                "tag": "form",
                "name": "decision_form",
                "elements": [
                    {
                        "tag": selector_tag,
                        "name": "selected_keys",
                        "placeholder": {"tag": "plain_text", "content": "请选择选项"},
                        "options": select_options,
                    },
                    input_el,
                    {
                        "tag": "button",
                        "name": "submit_btn",
                        "width": DECISION_BUTTON_WIDTH,
                        "text": {"tag": "plain_text", "content": "提交决策"},
                        "type": "primary",
                        "form_action_type": "submit",
                        "value": {"correlation_id": cid, "action": "submit_form"},
                    },
                ],
            })

        return {
            "schema": "2.0",
            "config": {
                "update_multi": True,
                "wide_screen_mode": True,
                "width_mode": DECISION_CARD_WIDTH_MODE,
            },
            "header": {
                "title": {"tag": "plain_text", "content": title_text},
                "template": "orange" if has_irreversible else "blue",
            },
            "body": {"elements": elements},
        }

    limits = (
        (6000, 4000, 1500, 3000),
        (2000, 1500, 800, 1200),
        (600, 600, 400, 500),
        (200, 250, 200, 200),
    )
    payload = _assemble(*limits[0])
    for lim in limits[1:]:
        if _serialized_bytes(payload) <= MAX_CARD_JSON_BYTES:
            break
        payload = _assemble(*lim)
    return payload


_RAW_EXTERNAL_ID_RE = re.compile(
    r"^(?:ou_|on_|oc_|om_|cli_|u_[0-9a-zA-Z]{6,}|[0-9a-f]{16,})",
    re.IGNORECASE,
)
_INTERNAL_ACTOR_SENTINELS = frozenset(
    {"channel_user", "human", "system", "system_ttl", "unknown"}
)


def _is_raw_feishu_id(value: str) -> bool:
    s = str(value or "").strip()
    if not s:
        return True
    if s.lower() in _INTERNAL_ACTOR_SENTINELS:
        return True
    return bool(_RAW_EXTERNAL_ID_RE.match(s))


def _clean_human_actor(raw_actor: str) -> str:
    """过滤原始飞书 open_id/union_id 与内部占位名，仅保留真实人类姓名（支持顿号多人会签）。"""
    s = str(raw_actor or "").strip()
    if not s:
        return ""
    if "、" in s:
        parts = [p.strip() for p in s.split("、") if p.strip() and not _is_raw_feishu_id(p)]
        return "、".join(parts)
    return "" if _is_raw_feishu_id(s) else s


def _format_human_timestamp(raw_ts: str) -> str:
    """将 ISO 8601 时间戳收敛为易读短格式（YYYY-MM-DD HH:MM），避免窄屏断字。"""
    s = str(raw_ts or "").strip()
    if not s:
        return ""
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", s)
    if m:
        return f"{m.group(1)} {m.group(2)}"
    return s


def _sanitize_frozen_text(text: str) -> str:
    """剥离面向人类卡片的内部协议前缀、原始 open_id 与工程术语。"""
    s = str(text or "").strip()
    if s.startswith("【answer】"):
        s = s[len("【answer】") :].strip()
    s = re.sub(r"\bou_[0-9a-zA-Z]{8,}\b", "", s)
    s = re.sub(r"(?i)\bWebUI\b", "工作台", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


def _build_frozen_body_markdown(
    *,
    status: str,
    summary_text: str,
    selected_label: str = "",
    selected_effect: str = "",
    note: str = "",
    participants: list[dict] | None = None,
) -> str:
    """将冻结态决策结果编排为层级分明、无协议前缀的飞书 Card 2.0 Markdown。"""
    if participants:
        total = len(participants)
        lines = [f"**全员会签完成（{total}/{total}）**"]
        for part in participants:
            if not isinstance(part, dict):
                continue
            name = _clean_human_actor(str(part.get("operator_label") or part.get("label") or ""))
            choice_sum = _sanitize_frozen_text(str(part.get("choice_summary") or ""))
            if name and choice_sum:
                lines.append(f"- **{name}**：{choice_sum}")
            elif choice_sum:
                lines.append(f"- {choice_sum}")
        return "\n".join(lines)

    clean = _sanitize_frozen_text(summary_text)
    if status == "answered":
        # 全员会签文本兜底（无结构化 participants 时）
        if clean.startswith("全员会签完成"):
            raw_lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
            out_lines = [f"**{raw_lines[0].rstrip('：:')}**"]
            for ln in raw_lines[1:]:
                m = re.match(r"^-\s*([^：:]+)[：:](.*)$", ln)
                if m:
                    who = _clean_human_actor(m.group(1)) or m.group(1).strip()
                    out_lines.append(f"- **{who}**：{m.group(2).strip()}")
                else:
                    out_lines.append(ln)
            return "\n".join(out_lines)

        lbl = str(selected_label or "").strip()
        eff = str(selected_effect or "").strip()
        extra_note = str(note or "").strip()

        if not lbl and clean:
            blocks = [b.strip() for b in re.split(r"\n{2,}", clean) if b.strip()]
            head_block = blocks[0] if blocks else ""
            if len(blocks) > 1 and not extra_note:
                extra_note = "\n".join(blocks[1:])
            if " —— " in head_block:
                lbl, eff = (p.strip() for p in head_block.split(" —— ", 1))
            elif " · " in head_block:
                lbl = head_block

        if lbl:
            parts = [f"**已选方案**：{lbl}"]
            if eff:
                parts.append(f"<font color='grey'>{eff}</font>")
            if extra_note:
                parts.append(f"**补充说明**：{extra_note}")
            return "\n".join(parts)

        if clean:
            if extra_note and extra_note != clean:
                return f"**已提交内容**\n{clean}\n\n**补充说明**：{extra_note}"
            return f"**已提交内容**\n{clean}"
        return "已确认本次决策。"

    if status == "auto_selected":
        parts = [clean or "已按倒计时自动采纳可逆推荐项。"]
        if not clean:
            parts.append(f"触发时刻：{datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S')}")
            parts.append("如与预期不符，可直接在对话中发消息调整。")
        return "\n\n".join(parts)

    if status == "rejected":
        reason_text = clean
        if reason_text.startswith("驳回："):
            reason_text = reason_text[3:].strip()
        if note and note != reason_text:
            reason_text = f"{reason_text}\n\n{note}".strip() if reason_text else note
        return f"**驳回说明**：{reason_text}" if reason_text else "已驳回本次操作。"

    if status == "expired":
        return clean or "该决策卡已超时失效，未执行变更。"

    return clean or "该决策卡已失效。"


def build_frozen_card_2_0(
    status: str = "answered",
    summary_text: str = "",
    title: str = "",
    *,
    question: str = "",
    original_question: str = "",
    answered_by: str = "",
    answered_at: str = "",
    selected_label: str = "",
    selected_effect: str = "",
    note: str = "",
    participants: list[dict] | None = None,
) -> dict:
    """生成不可点击的只读冻结态 Card 2.0（满宽排版、状态抬头、原问题下沉、绝不露出 open_id 与协议前缀）。"""
    st = str(status or "answered").strip().lower()
    if st == "resolved":
        st = "answered"

    if st == "answered":
        header_title, template = "已提交决策", "green"
    elif st == "auto_selected":
        header_title, template = "已按倒计时自动选择", "turquoise"
    elif st == "rejected":
        header_title, template = "已驳回决策", "grey"
    elif st == "expired":
        header_title, template = "决策卡已过期", "grey"
    else:
        st = "superseded"
        header_title, template = "本卡已失效", "grey"

    orig_q = _truncate_text(str(question or original_question or title or "").strip(), 240)
    elements: list[dict] = []
    if orig_q and orig_q != header_title:
        elements.append({"tag": "markdown", "content": f"**原问题**：{orig_q}"})

    body_md = _build_frozen_body_markdown(
        status=st,
        summary_text=summary_text,
        selected_label=selected_label,
        selected_effect=selected_effect,
        note=note,
        participants=participants,
    )
    elements.append({"tag": "markdown", "content": body_md})

    clean_actor = _clean_human_actor(answered_by)
    clean_time = _format_human_timestamp(answered_at)
    meta_text = ""
    if clean_actor and clean_time:
        if len(clean_actor) <= 10:
            meta_text = f"确认人：{clean_actor} ｜ {clean_time}"
        else:
            meta_text = f"确认人：{clean_actor}\n提交时间：{clean_time}"
    elif clean_actor:
        meta_text = f"确认人：{clean_actor}"
    elif clean_time:
        meta_text = f"提交时间：{clean_time}"

    if meta_text:
        elements.append({"tag": "hr"})
        elements.append(
            {
                "tag": "markdown",
                "text_size": "notation",
                "content": f"<font color='grey'>{meta_text}</font>",
            }
        )

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "wide_screen_mode": True,
            "width_mode": DECISION_CARD_WIDTH_MODE,
        },
        "header": {
            "title": {"tag": "plain_text", "content": header_title},
            "template": template,
        },
        "body": {
            "elements": elements,
        },
    }


def _normalize_inline_images(raw_val) -> list[tuple[str, str]]:
    """标准化 inline_images（支持单路径字符串、路径列表或 {path, caption} 对象列表）。"""
    if not raw_val:
        return []
    items = [raw_val] if isinstance(raw_val, str) else list(raw_val) if isinstance(raw_val, (list, tuple)) else []
    result: list[tuple[str, str]] = []
    for item in items:
        if isinstance(item, str) and item.strip():
            p = item.strip()
            result.append((p, Path(p).name))
        elif isinstance(item, dict):
            p = str(item.get("path") or item.get("image_path") or "").strip()
            if p:
                cap = str(item.get("caption") or item.get("alt") or Path(p).name).strip()
                result.append((p, cap))
    return result


def _find_media_tool(tool_name: str) -> str | None:
    """定位常见音频处理工具（ffmpeg / ffprobe），优先 PATH，兜底常见安装目录。"""
    found = shutil.which(tool_name)
    if found:
        return found
    for candidate in (
        f"/opt/homebrew/bin/{tool_name}",
        f"/usr/local/bin/{tool_name}",
        f"/usr/bin/{tool_name}",
    ):
        if Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def inspect_ogg_opus(path: Path) -> tuple[bool, int | None, str]:
    """纯 Python 校验标准 Ogg Opus（RFC 3533 + RFC 7845）并计算精确毫秒时长。

    返回 (is_valid_ogg_opus, duration_ms_or_none, detail)。
    Ogg Opus 规范中 granule_position 恒按 48000 Hz 计数，与原始输入采样率无关。
    """
    try:
        raw = path.read_bytes()
    except OSError as err:
        return False, None, f"读取音频文件失败：{err}"

    size = len(raw)
    if size < 47:
        return False, None, f"文件过小（{size} 字节），不是合法 Ogg Opus"
    if raw[:4] != b"OggS":
        return False, None, "文件头缺少 OggS 魔数（非 Ogg Opus 容器）"

    pos = 0
    page_index = 0
    opus_serial: int | None = None
    pre_skip = 0
    max_granule = -1

    while pos + 27 <= size:
        if raw[pos : pos + 4] != b"OggS":
            if page_index == 0:
                return False, None, "首个 Ogg 页魔数无效"
            return False, None, f"Ogg 容器在第 {page_index} 页偏移 {pos} 处损坏"
        version = raw[pos + 4]
        if version != 0:
            return False, None, f"不支持的 Ogg 版本号：{version}"

        granule_raw = int.from_bytes(raw[pos + 6 : pos + 14], "little", signed=False)
        serial = int.from_bytes(raw[pos + 14 : pos + 18], "little", signed=False)
        num_segments = raw[pos + 26]
        seg_table_end = pos + 27 + num_segments
        if seg_table_end > size:
            return False, None, "Ogg 页段表越界（文件截断）"

        payload_len = sum(raw[pos + 27 : seg_table_end])
        payload_start = seg_table_end
        payload_end = payload_start + payload_len
        if payload_end > size:
            return False, None, "Ogg 页载荷越界（文件截断）"

        if page_index == 0:
            payload = raw[payload_start:payload_end]
            if len(payload) < 19 or not payload.startswith(b"OpusHead"):
                return False, None, "Ogg 首包不是 OpusHead（不是 Opus 编码）"
            opus_serial = serial
            pre_skip = int.from_bytes(payload[10:12], "little", signed=False)
        elif serial == opus_serial and granule_raw != 0xFFFFFFFFFFFFFFFF:
            granule_signed = int.from_bytes(raw[pos + 6 : pos + 14], "little", signed=True)
            if granule_signed > max_granule:
                max_granule = granule_signed

        pos = payload_end
        page_index += 1

    if opus_serial is None:
        return False, None, "未识别到 OpusHead 音频头"
    if pos != size:
        return False, None, f"Ogg 尾部存在 {size - pos} 字节未对齐残余数据"

    if max_granule > pre_skip:
        samples = max_granule - pre_skip
        duration_ms = max(1, int(round(samples * 1000.0 / 48000.0)))
        return True, duration_ms, f"ok ({page_index} pages, {duration_ms}ms)"
    return True, None, f"opus_header_ok_but_missing_granule ({page_index} pages)"


def probe_audio_duration_ms(path: Path) -> int | None:
    """获取音频精确毫秒时长：优先纯 Python Ogg Opus 解析，必要时回退 ffprobe。"""
    is_opus, dur_ms, _ = inspect_ogg_opus(path)
    if is_opus and dur_ms and dur_ms > 0:
        return dur_ms

    ffprobe_bin = _find_media_tool("ffprobe")
    if not ffprobe_bin:
        return None
    try:
        res = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if res.returncode != 0:
        return None
    raw_val = (res.stdout or "").strip()
    try:
        seconds = float(raw_val)
    except ValueError:
        return None
    if seconds <= 0:
        return None
    return max(1, int(round(seconds * 1000.0)))


def transcode_to_feishu_opus(
    src_path: Path,
    dst_opus: Path,
    *,
    timeout: float = AUDIO_TRANSCODE_TIMEOUT_SECONDS,
) -> tuple[bool, int | None, str]:
    """按飞书官方语音规范将任意常见音频转码为 Ogg Opus（libopus / 单声道 / 16kHz / 32kbps）。"""
    ffmpeg_bin = _find_media_tool("ffmpeg")
    if not ffmpeg_bin:
        return (
            False,
            None,
            "未检测到 ffmpeg，无法将非 Opus 音频自动转码为飞书语音所需的 Ogg Opus；"
            "请先自行转码为标准 .opus（libopus, 16kHz, 单声道）或安装 ffmpeg",
        )

    cmd = [
        ffmpeg_bin,
        "-y",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(src_path),
        "-vn",
        "-acodec",
        "libopus",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-b:a",
        "32k",
        "-f",
        "opus",
        str(dst_opus),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, None, f"ffmpeg 转码超时（>{timeout:g}s）"
    except OSError as err:
        return False, None, f"调用 ffmpeg 失败：{err}"

    if res.returncode != 0:
        err_tail = (res.stderr or "").strip()[:300] or f"rc={res.returncode}"
        return False, None, f"ffmpeg 转码失败：{err_tail}"

    is_valid, dur_ms, detail = inspect_ogg_opus(dst_opus)
    if not is_valid:
        return False, None, f"转码产物未通过 Ogg Opus 校验：{detail}"
    if dur_ms is None:
        dur_ms = probe_audio_duration_ms(dst_opus)
    return True, dur_ms, "transcoded_ok"


class FeishuSendMessage(Recipe):
    """飞书出站 v4.2.0：智能渲染（Card 2.0 / post / text）、原生语音消息（audio/opus）、Mermaid 双层兜底、路径清洗、图文混排、引用回复与通用卡片刷新。"""

    name = "feishu_send_message"
    version = "4.2.0"

    default_mode = "send"

    #: 当仅给出 open_id 且未强制 receive_id_type="open_id" 时，只读查询 stream 名录反查 p2p chat_id。
    imports = {
        "feishu_stream_messages": ("directory",),
    }

    # ── mode 怎么定 ────────────────────────────────────────────────────────

    def resolve_mode(self) -> str:
        """把老参数 `action` 归一成 `mode`，再交给基类。"""
        asked_mode = str(self.params.get("mode") or "").strip()
        asked_action = str(self.params.get("action") or "").strip()

        if asked_action:
            if asked_action not in self.modes:
                raise self.fail(
                    f"未知 action: {asked_action}（本模块支持 "
                    f"{' | '.join(self.modes)}）。action 是 mode 的老名字，"
                    f"不认识的值 NEVER 落到默认那条路上。"
                )
            if asked_mode and asked_mode != asked_action:
                raise self.fail(
                    f"mode 与 action 打架：mode={asked_mode}，action={asked_action}。"
                    f"两个都给就必须一致——NEVER 由本模块替调用方挑一个。"
                )
            self.params = {**self.params, "mode": asked_action}

        return super().resolve_mode()

    # ── send ───────────────────────────────────────────────────────────────

    def mode_send(self) -> dict:
        """往群聊或 1v1 私聊发一条消息/Card 2.0/富文本。**不可逆**。

        顺序是定死的：先把参数验完，再加载凭证，再触网。
        """
        receive_id_type, receive_id, open_id, form, payload, extra = self._guard_send()
        client = self._client()
        reply_to = extra["reply_to_message_id"]

        out_base: dict = {
            "receive_id_type": receive_id_type,
            "receive_id": receive_id,
            "form": form,
            "degraded": False,
            "degrade_reason": "",
            "inline_images_count": 0,
        }
        if receive_id_type == "chat_id":
            out_base["chat_id"] = receive_id
        if open_id:
            out_base["open_id"] = open_id
        if reply_to:
            out_base["reply_to_message_id"] = reply_to

        if form == "decision_card":
            card_obj = payload["card"]
            intro_text = payload["intro_text"]
            if extra["clean_local_paths"] and intro_text:
                intro_text, _ = clean_local_file_paths(intro_text)
            if intro_text and has_mermaid_block(intro_text):
                intro_text = replace_mermaid_with_visual_text(intro_text)
            card_json = build_decision_card_2_0(card_obj, intro_text=intro_text)
            self.progress("发送交互卡片 (Card 2.0)", step=1, of=1)
            message_id = self._deliver_message(
                client,
                receive_id,
                "interactive",
                card_json,
                receive_id_type=receive_id_type,
                reply_to_message_id=reply_to,
            )
            return {
                **out_base,
                "message_id": message_id,
                "correlation_id": str(card_obj.get("correlation_id") or ""),
                "actual_render_format": "decision_card",
            }

        if form == "audio":
            src_path = Path(payload)
            explicit_dur = extra.get("audio_duration_ms")
            is_valid_opus, parsed_dur_ms, opus_detail = inspect_ogg_opus(src_path)

            if is_valid_opus:
                duration_ms = explicit_dur or parsed_dur_ms or probe_audio_duration_ms(src_path)
                if not duration_ms or duration_ms <= 0:
                    raise self.fail(
                        f"无法解析 Ogg Opus 音频时长（{opus_detail}），请传入正整数 audio_duration_ms 或检查音频完整性。"
                        "严禁静默降级为文件附件。"
                    )
                upload_name = (
                    src_path.name
                    if src_path.suffix.lower() == ".opus"
                    else f"{src_path.stem or 'voice'}.opus"
                )
                self.progress(f"上传原生语音（opus，{duration_ms}ms）", step=1, of=2)
                file_key = self._upload_file(
                    client,
                    src_path,
                    "opus",
                    duration_ms=duration_ms,
                    file_name=upload_name,
                )
                transcoded = False
            else:
                if src_path.suffix.lower() == ".opus":
                    self.warn(f"输入虽为 .opus 后缀但未通过 Ogg Opus 校验（{opus_detail}），尝试自动转码为规范 Ogg Opus")
                with tempfile.TemporaryDirectory(prefix="feishu-audio-") as td:
                    tmp_dir = Path(td)
                    try:
                        os.chmod(tmp_dir, 0o700)
                    except OSError:
                        pass
                    upload_name = f"{src_path.stem or 'voice'}.opus"
                    tmp_opus = tmp_dir / upload_name
                    self.progress("转码音频为飞书规范 Ogg Opus（16kHz 单声道）", step=1, of=3)
                    ok, transcoded_dur_ms, tc_detail = transcode_to_feishu_opus(src_path, tmp_opus)
                    if not ok:
                        raise self.fail(
                            f"飞书原生语音准备失败（绝不降级为 file 附件）：{tc_detail}"
                        )
                    if tmp_opus.stat().st_size > MAX_AUDIO_FILE_BYTES:
                        raise self.fail(
                            f"转码后的 Opus 音频超过飞书 30MB 上传上限（{tmp_opus.stat().st_size} 字节）"
                        )
                    duration_ms = explicit_dur or transcoded_dur_ms
                    if not duration_ms or duration_ms <= 0:
                        raise self.fail(
                            "转码后的 Opus 音频无法解析有效时长，请传入正整数 audio_duration_ms。"
                            "严禁静默降级为文件附件。"
                        )
                    self.progress(f"上传原生语音（opus，{duration_ms}ms）", step=2, of=3)
                    file_key = self._upload_file(
                        client,
                        tmp_opus,
                        "opus",
                        duration_ms=duration_ms,
                        file_name=upload_name,
                    )
                transcoded = True

            self.progress("发送飞书原生语音消息 (audio)", step=3 if transcoded else 2, of=3 if transcoded else 2)
            message_id = self._deliver_message(
                client,
                receive_id,
                "audio",
                {"file_key": file_key},
                receive_id_type=receive_id_type,
                reply_to_message_id=reply_to,
            )
            return {
                **out_base,
                "message_id": message_id,
                "file_key": file_key,
                "file_type": "opus",
                "audio_duration_ms": duration_ms,
                "audio_transcoded": transcoded,
                "actual_render_format": "audio",
            }

        if form == "file":
            path = Path(payload)
            file_type = FILE_TYPE_BY_SUFFIX.get(path.suffix.lower(), DEFAULT_FILE_TYPE)
            self.progress(f"上传文件（file_type={file_type}）", step=1, of=2)
            file_key = self._upload_file(client, path, file_type)
            self.progress("发送文件消息", step=2, of=2)
            message_id = self._deliver_message(
                client,
                receive_id,
                "file",
                {"file_key": file_key},
                receive_id_type=receive_id_type,
                reply_to_message_id=reply_to,
            )
            return {
                **out_base,
                "message_id": message_id,
                "file_key": file_key,
                "file_type": file_type,
                "actual_render_format": "file",
            }

        if form == "image":
            self.progress("上传图片", step=1, of=2)
            image_key = self._upload_image(client, Path(payload))
            self.progress("发送图片消息", step=2, of=2)
            message_id = self._deliver_message(
                client,
                receive_id,
                "image",
                {"image_key": image_key},
                receive_id_type=receive_id_type,
                reply_to_message_id=reply_to,
            )
            return {
                **out_base,
                "message_id": message_id,
                "image_key": image_key,
                "actual_render_format": "image",
            }

        if form == "card_json":
            mermaid_stats = {"rendered": 0, "fallback": 0}
            resolved_card = self._resolve_mermaid_in_card_json(client, payload, stats=mermaid_stats)
            card_payload = _enforce_card_size_limit(resolved_card, MAX_CARD_JSON_BYTES)
            self.progress("发送自定义 Card 2.0", step=1, of=1)
            message_id = self._deliver_message(
                client,
                receive_id,
                "interactive",
                card_payload,
                receive_id_type=receive_id_type,
                reply_to_message_id=reply_to,
            )
            return {
                **out_base,
                "message_id": message_id,
                "actual_render_format": "card_v2",
                "inline_images_count": mermaid_stats["rendered"],
                "mermaid_rendered_count": mermaid_stats["rendered"],
                "mermaid_fallback_count": mermaid_stats["fallback"],
            }

        # 文本 / 阅读卡 / 富文本智能发送分支
        render_mode = extra["render_mode"]
        clean_paths = extra["clean_local_paths"]
        card_title = extra["card_title"]
        card_subtitle = extra["card_subtitle"]
        card_theme = extra["card_theme"]
        inline_images = extra["inline_images"]
        action_links = extra["action_links"]
        collapsible_sections = extra["collapsible_sections"]

        cleaned_text = payload
        collected_refs: list[str] = []
        if clean_paths:
            cleaned_text, collected_refs = clean_local_file_paths(payload)

        # 决定初始目标渲染档位
        if render_mode == "text":
            target_level = "plain_text"
        elif render_mode == "post":
            target_level = "rich_post"
        elif render_mode == "card":
            target_level = "card_v2"
        else:  # auto
            if is_lightweight_plain_text(
                cleaned_text,
                card_title=card_title,
                inline_images=inline_images,
                action_links=action_links,
                collapsible_sections=collapsible_sections,
            ):
                target_level = "plain_text"
            else:
                target_level = "card_v2"

        # 若需内嵌图片（card_v2 或 rich_post），先上传获取 image_key
        uploaded_images: list[tuple[str, str]] = []
        if inline_images and target_level in ("card_v2", "rich_post"):
            for idx, (img_path, caption) in enumerate(inline_images, start=1):
                self.progress(f"上传内嵌图片 ({idx}/{len(inline_images)})", step=idx, of=len(inline_images) + 1)
                img_key = self._upload_image(client, Path(img_path))
                uploaded_images.append((img_key, caption))

        degraded = False
        degrade_reasons: list[str] = []
        mermaid_stats = {"rendered": 0, "fallback": 0}

        if target_level == "card_v2":
            mermaid_counter = [0]
            mermaid_elements: dict[str, dict] = {}
            card_body_text, body_m_els = self._prepare_mermaid_for_card(
                client, cleaned_text, counter=mermaid_counter, stats=mermaid_stats
            )
            mermaid_elements.update(body_m_els)

            card_body_text = compile_feishu_at_tags(card_body_text, "card_v2")
            prepared_collapsible: list[dict] = []
            for sec in collapsible_sections or []:
                if not isinstance(sec, dict):
                    continue
                sec_copy = dict(sec)
                sec_content = str(sec_copy.get("content") or "")
                if sec_content and has_mermaid_block(sec_content):
                    rep_content, sec_m_els = self._prepare_mermaid_for_card(
                        client, sec_content, counter=mermaid_counter, stats=mermaid_stats
                    )
                    sec_copy["content"] = compile_feishu_at_tags(rep_content, "card_v2")
                    mermaid_elements.update(sec_m_els)
                elif sec_content:
                    sec_copy["content"] = compile_feishu_at_tags(sec_content, "card_v2")
                prepared_collapsible.append(sec_copy)

            card_payload = build_reading_card_2_0(
                card_body_text,
                card_title=card_title,
                card_subtitle=card_subtitle,
                card_theme=card_theme,
                uploaded_images=uploaded_images,
                action_links=action_links,
                collapsible_sections=prepared_collapsible,
                collected_refs=collected_refs,
                mermaid_elements=mermaid_elements,
            )
            self.progress("发送 Card 2.0 阅读卡", step=1, of=1)
            ok, msg_id, err = self._try_deliver_message(
                client,
                receive_id,
                "interactive",
                card_payload,
                receive_id_type=receive_id_type,
                reply_to_message_id=reply_to,
            )
            if ok:
                return {
                    **out_base,
                    "message_id": msg_id,
                    "actual_render_format": "card_v2",
                    "degraded": False,
                    "degrade_reason": "",
                    "inline_images_count": len(uploaded_images) + mermaid_stats["rendered"],
                    "mermaid_rendered_count": mermaid_stats["rendered"],
                    "mermaid_fallback_count": mermaid_stats["fallback"],
                }
            degraded = True
            degrade_reasons.append(f"card_v2_failed: {err}")
            self.warn(f"Card 2.0 发送被拒，自动降级为富文本 post：{err}")
            target_level = "rich_post"

        # 降级或显式走 post / text 时，所有 Mermaid 统一走第二层视觉进度条（绝不裸露原始源码）
        visual_fallback_text = cleaned_text
        if has_mermaid_block(visual_fallback_text):
            visual_fallback_text = replace_mermaid_with_visual_text(visual_fallback_text)
            if mermaid_stats["fallback"] == 0 and mermaid_stats["rendered"] == 0:
                mermaid_stats["fallback"] = len(
                    re.findall(r"(?im)^[ \t]*`{3,}[ \t]*mermaid(?:\s|$)", cleaned_text)
                )

        if target_level == "rich_post":
            post_payload = build_rich_post(
                compile_feishu_at_tags(visual_fallback_text, "rich_post"),
                title=card_title,
                uploaded_images=uploaded_images,
                action_links=action_links,
                collected_refs=collected_refs,
            )
            self.progress("发送富文本消息 (post)", step=1, of=1)
            ok, msg_id, err = self._try_deliver_message(
                client,
                receive_id,
                "post",
                post_payload,
                receive_id_type=receive_id_type,
                reply_to_message_id=reply_to,
            )
            if ok:
                return {
                    **out_base,
                    "message_id": msg_id,
                    "actual_render_format": "rich_post",
                    "degraded": degraded,
                    "degrade_reason": "; ".join(degrade_reasons),
                    "inline_images_count": len(uploaded_images),
                    "mermaid_rendered_count": 0,
                    "mermaid_fallback_count": mermaid_stats["fallback"],
                }
            degraded = True
            degrade_reasons.append(f"rich_post_failed: {err}")
            self.warn(f"富文本 post 发送被拒，自动降级为整洁纯文本：{err}")

        # L3：整洁纯文本（原生 Tier 0 或最终降级兜底）
        final_plain = (
            strip_markdown_to_plain(visual_fallback_text, clean_paths=False)
            if degraded
            else visual_fallback_text
        )
        final_plain = compile_feishu_at_tags(final_plain, "plain_text")
        self.progress("发送纯文本消息", step=1, of=1)
        message_id = self._deliver_message(
            client,
            receive_id,
            "text",
            {"text": final_plain},
            receive_id_type=receive_id_type,
            reply_to_message_id=reply_to,
        )
        return {
            **out_base,
            "message_id": message_id,
            "actual_render_format": "plain_text",
            "degraded": degraded,
            "degrade_reason": "; ".join(degrade_reasons),
            "inline_images_count": 0,
            "mermaid_rendered_count": 0,
            "mermaid_fallback_count": mermaid_stats["fallback"],
        }

    # ── recall ─────────────────────────────────────────────────────────────

    def mode_recall(self) -> dict:
        """按 message_id 撤掉本应用自己发的那一条。**不可逆**，且群里留痕。"""
        message_id = str(self.params.get("message_id") or "").strip()
        if not message_id:
            raise self.fail("参数不过关（1 处）：\n  message_id: 没给，撤回只认消息 id")

        client = self._client()
        self.progress("撤回消息", step=1, of=1)
        response = client.im.v1.message.delete(
            DeleteMessageRequest.builder().message_id(message_id).build()
        )
        if not response.success():
            raise self.fail(
                f"撤回失败：code={response.code}, msg={response.msg}。"
                f"那条消息还在。飞书只允许撤回本应用自己发的消息。"
            )
        return {"message_id": message_id, "recalled": True}

    # ── patch_card ─────────────────────────────────────────────────────────

    def mode_patch_card(self) -> dict:
        """原地刷新交互卡片：支持 v3 冻结决策卡，或通过 card_json / text 通用刷新任意 Card 2.0。"""
        message_id = str(self.params.get("message_id") or "").strip()
        if not message_id:
            raise self.fail("参数不过关（1 处）：\n  message_id: 没给，patch_card 必须指定消息 id")

        raw_card_json = self.params.get("card_json")
        if isinstance(raw_card_json, str) and raw_card_json.strip():
            try:
                raw_card_json = json.loads(raw_card_json)
            except json.JSONDecodeError as err:
                raise self.fail(f"参数不过关（1 处）：\n  card_json: JSON 解析失败：{err}") from err

        status = str(self.params.get("status") or "").strip()
        text_val = str(self.params.get("text") or "").strip()
        card_title = str(self.params.get("card_title") or self.params.get("title") or "").strip()
        card_subtitle = str(self.params.get("card_subtitle") or "").strip()
        card_theme = str(self.params.get("card_theme") or "wathet").strip()
        action_links = self.params.get("action_links") or []
        collapsible_sections = self.params.get("collapsible_sections") or []
        clean_paths = bool(self.params.get("clean_local_paths", True))

        client = self._client()
        mermaid_stats = {"rendered": 0, "fallback": 0}

        if isinstance(raw_card_json, dict) and raw_card_json:
            resolved_cj = self._resolve_mermaid_in_card_json(client, raw_card_json, stats=mermaid_stats)
            patched_card = _enforce_card_size_limit(resolved_cj, MAX_CARD_JSON_BYTES)
            out_status = status or "updated"
        elif (text_val or action_links or collapsible_sections) and status not in (
            "answered",
            "auto_selected",
            "superseded",
            "rejected",
            "expired",
        ):
            cleaned = text_val
            refs: list[str] = []
            if clean_paths and cleaned:
                cleaned, refs = clean_local_file_paths(cleaned)
            mermaid_counter = [0]
            mermaid_elements: dict[str, dict] = {}
            if cleaned and has_mermaid_block(cleaned):
                cleaned, body_m_els = self._prepare_mermaid_for_card(
                    client, cleaned, counter=mermaid_counter, stats=mermaid_stats
                )
                mermaid_elements.update(body_m_els)
            prepared_collapsible: list[dict] = []
            for sec in collapsible_sections or []:
                if not isinstance(sec, dict):
                    continue
                sec_copy = dict(sec)
                sc = str(sec_copy.get("content") or "")
                if sc and has_mermaid_block(sc):
                    rep_sc, sec_m_els = self._prepare_mermaid_for_card(
                        client, sc, counter=mermaid_counter, stats=mermaid_stats
                    )
                    sec_copy["content"] = rep_sc
                    mermaid_elements.update(sec_m_els)
                prepared_collapsible.append(sec_copy)
            patched_card = build_reading_card_2_0(
                cleaned,
                card_title=card_title,
                card_subtitle=card_subtitle,
                card_theme=card_theme,
                action_links=action_links,
                collapsible_sections=prepared_collapsible,
                collected_refs=refs,
                mermaid_elements=mermaid_elements,
            )
            out_status = status or "updated"
        else:
            effective_status = status or "answered"
            summary_text = str(self.params.get("summary_text") or "").strip()
            title = str(self.params.get("title") or "").strip()
            question = str(self.params.get("question") or "").strip()
            answered_by = str(self.params.get("answered_by") or "").strip()
            answered_at = str(self.params.get("answered_at") or "").strip()
            patched_card = build_frozen_card_2_0(
                status=effective_status,
                summary_text=summary_text,
                title=title,
                question=question,
                original_question=title,
                answered_by=answered_by,
                answered_at=answered_at,
            )
            out_status = effective_status

        self.progress("更新卡片内容", step=1, of=1)
        body = (
            PatchMessageRequestBody.builder()
            .content(json.dumps(patched_card, ensure_ascii=False))
            .build()
        )
        response = client.im.v1.message.patch(
            PatchMessageRequest.builder().message_id(message_id).request_body(body).build()
        )
        if not response.success():
            detail = f"code={response.code}, msg={response.msg}"
            self.warn(f"更新卡片失败（非致命，消息可能非卡片或已撤回）：{detail}")
            return {
                "message_id": message_id,
                "patched": False,
                "status": out_status,
                "warning": detail,
            }
        return {"message_id": message_id, "patched": True, "status": out_status}

    # ── 参数这一关 ─────────────────────────────────────────────────────────

    def _guard_send(self) -> tuple:
        """把 send 这条路上的毛病一次报全，返回 (receive_id_type, receive_id, open_id, form, payload, extra)。"""
        problems = []

        explicit_type = str(self.params.get("receive_id_type") or "").strip()
        if explicit_type and explicit_type not in VALID_RECEIVE_ID_TYPES:
            problems.append(
                f"receive_id_type: 不支持的值 {explicit_type!r}（支持 {' | '.join(VALID_RECEIVE_ID_TYPES)}）"
            )

        render_mode = str(self.params.get("render_mode") or "auto").strip().lower()
        if render_mode not in VALID_RENDER_MODES:
            problems.append(
                f"render_mode: 不支持的值 {render_mode!r}（支持 {' | '.join(VALID_RENDER_MODES)}）"
            )

        reply_to_message_id = str(self.params.get("reply_to_message_id") or "").strip()
        receive_id_type, receive_id, open_id = self._resolve_target()
        if not receive_id and not reply_to_message_id:
            problems.append("chat_id / open_id / receive_id: 均未提供，reply_context 里也没有")

        inline_images = _normalize_inline_images(self.params.get("inline_images"))
        for img_path, _ in inline_images:
            if not Path(img_path).exists():
                problems.append(f"inline_images: 图片不存在：{img_path}")

        raw_audio_dur = self.params.get("audio_duration_ms")
        audio_duration_ms: int | None = None
        if raw_audio_dur is not None and str(raw_audio_dur).strip() != "":
            if isinstance(raw_audio_dur, bool):
                problems.append("audio_duration_ms: 必须是正整数毫秒值，不能是布尔值")
            else:
                try:
                    parsed_dur = int(raw_audio_dur)
                except (TypeError, ValueError):
                    problems.append(f"audio_duration_ms: 必须是正整数毫秒值，收到 {raw_audio_dur!r}")
                else:
                    if parsed_dur <= 0:
                        problems.append(f"audio_duration_ms: 必须大于 0，收到 {parsed_dur}")
                    else:
                        audio_duration_ms = parsed_dur

        form = self._pick_form()
        payload = None

        if form == "decision_card":
            raw_card = self.params.get("decision_card")
            if isinstance(raw_card, str):
                try:
                    raw_card = json.loads(raw_card)
                except json.JSONDecodeError as err:
                    problems.append(f"decision_card: JSON 解析失败：{err}")
                    raw_card = None
            if raw_card is not None and not isinstance(raw_card, dict):
                problems.append("decision_card: 必须是对象")
            elif isinstance(raw_card, dict):
                ctype = str(raw_card.get("type") or "single-choice").strip()
                if ctype not in VALID_DECISION_CARD_TYPES:
                    problems.append(
                        f"decision_card.type: 不支持 {ctype!r}（支持 {' | '.join(VALID_DECISION_CARD_TYPES)}）"
                    )
                if not str(raw_card.get("question") or "").strip():
                    problems.append("decision_card.question: 不能为空")
                intro = self._resolve_text()
                payload = {"card": raw_card, "intro_text": intro}
        elif form == "audio":
            given = str(self.params.get("audio_path") or "").strip()
            ap = Path(given)
            if not ap.exists():
                problems.append(f"audio_path: 音频文件不存在：{given}")
            elif not ap.is_file():
                problems.append(f"audio_path: 不是常规文件：{given}")
            else:
                try:
                    st_size = ap.stat().st_size
                except OSError as err:
                    problems.append(f"audio_path: 无法读取音频文件信息：{err}")
                else:
                    if st_size <= 0:
                        problems.append(f"audio_path: 音频文件为空（0 字节）：{given}")
                    elif st_size > MAX_AUDIO_FILE_BYTES:
                        problems.append(
                            f"audio_path: 音频文件超过飞书 30MB 限制（当前 {st_size} 字节）：{given}"
                        )
            payload = given
        elif form == "file":
            given = str(self.params.get("file_path") or "").strip()
            if not Path(given).exists():
                problems.append(f"file_path: 文件不存在：{given}")
            payload = given
        elif form == "image":
            given = str(self.params.get("image_path") or "").strip()
            if not Path(given).exists():
                problems.append(f"image_path: 文件不存在：{given}")
            payload = given
        elif form == "card_json":
            raw_cj = self.params.get("card_json")
            if isinstance(raw_cj, str):
                try:
                    raw_cj = json.loads(raw_cj)
                except json.JSONDecodeError as err:
                    problems.append(f"card_json: JSON 解析失败：{err}")
                    raw_cj = None
            if not isinstance(raw_cj, dict) or not raw_cj:
                problems.append("card_json: 必须是非空对象")
            payload = raw_cj
        else:
            payload = self._resolve_text()
            if not payload and not inline_images:
                problems.append(
                    "text: 没给正文，status / result_summary / error 那套模板也凑不出来"
                )

        if problems:
            listed = "\n".join(f"  {p}" for p in problems)
            raise self.fail(f"参数不过关（{len(problems)} 处）：\n{listed}")

        extra = {
            "render_mode": render_mode,
            "card_title": str(self.params.get("card_title") or "").strip(),
            "card_subtitle": str(self.params.get("card_subtitle") or "").strip(),
            "card_theme": str(self.params.get("card_theme") or "wathet").strip(),
            "inline_images": inline_images,
            "action_links": self.params.get("action_links") or [],
            "collapsible_sections": self.params.get("collapsible_sections") or [],
            "reply_to_message_id": reply_to_message_id,
            "clean_local_paths": bool(self.params.get("clean_local_paths", True)),
            "audio_duration_ms": audio_duration_ms,
        }
        return receive_id_type, receive_id, open_id, form, payload, extra

    def _resolve_secret_profile(self) -> str:
        """解析多飞书机器人密钥槽位名（优先入参，其次 reply_context）。"""
        prof = str(self.params.get("secret_profile") or "").strip()
        if prof:
            return prof
        ctx = self.params.get("reply_context")
        if isinstance(ctx, dict):
            return str(ctx.get("secret_profile") or "").strip()
        return ""

    def _lookup_p2p_chat_id(self, open_id: str) -> str:
        """只读查询 feishu_stream_messages 名录，反查 open_id 对应的 p2p chat_id。"""
        if not open_id:
            return ""
        secret_profile = self._resolve_secret_profile()
        ask_params = {"secret_profile": secret_profile} if secret_profile else None
        try:
            res = (
                self.ask("feishu_stream_messages", "directory", params=ask_params, timeout=5)
                if ask_params
                else self.ask("feishu_stream_messages", "directory", timeout=5)
            )
        except Exception:  # noqa: BLE001
            return ""
        if not isinstance(res, dict):
            return ""
        for ch in res.get("chats") or []:
            if (
                isinstance(ch, dict)
                and ch.get("chat_type") == "p2p"
                and str(ch.get("open_id") or "").strip() == open_id
                and str(ch.get("chat_id") or "").strip()
            ):
                return str(ch["chat_id"]).strip()
        return ""

    def _resolve_target(self) -> tuple[str, str, str]:
        """解析发送目标，返回 (receive_id_type, receive_id, open_id)。"""
        explicit_type = str(self.params.get("receive_id_type") or "").strip()
        receive_id = str(self.params.get("receive_id") or "").strip()
        chat_id = str(self.params.get("chat_id") or "").strip()
        open_id = str(self.params.get("open_id") or "").strip()

        context = self.params.get("reply_context")
        ctx_chat_id = ""
        ctx_open_id = ""
        if isinstance(context, dict):
            ctx_chat_id = str(context.get("chat_id") or "").strip()
            ctx_open_id = str(context.get("open_id") or "").strip()

        eff_open_id = open_id or ctx_open_id

        if receive_id:
            rtype = explicit_type or "chat_id"
            if rtype == "open_id" and not eff_open_id:
                eff_open_id = receive_id
            return rtype, receive_id, eff_open_id

        if chat_id:
            return "chat_id", chat_id, eff_open_id

        if ctx_chat_id:
            return "chat_id", ctx_chat_id, eff_open_id

        if eff_open_id:
            if explicit_type == "open_id":
                return "open_id", eff_open_id, eff_open_id
            p2p_chat = self._lookup_p2p_chat_id(eff_open_id)
            if p2p_chat:
                return "chat_id", p2p_chat, eff_open_id
            return "open_id", eff_open_id, eff_open_id

        return explicit_type or "chat_id", "", ""

    def _pick_form(self) -> str:
        """形态按参数选，优先级 decision_card > audio_path > file_path > image_path > card_json > text。"""
        has_card = bool(self.params.get("decision_card"))
        has_audio = bool(str(self.params.get("audio_path") or "").strip())
        has_file = bool(str(self.params.get("file_path") or "").strip())
        has_image = bool(str(self.params.get("image_path") or "").strip())
        has_card_json = bool(self.params.get("card_json"))
        has_text = bool(str(self.params.get("text") or "").strip())

        if has_card:
            conflicts = [
                n
                for n, flag in (
                    ("audio_path", has_audio),
                    ("file_path", has_file),
                    ("image_path", has_image),
                    ("card_json", has_card_json),
                )
                if flag
            ]
            if conflicts:
                self.warn(
                    f"同时给了 decision_card 与 {'、'.join(conflicts)}，"
                    f"按优先级 decision_card > audio_path > file_path > image_path > card_json > text，本次走的是 decision_card"
                )
            return "decision_card"

        given = [
            n
            for n, flag in (
                ("audio_path", has_audio),
                ("file_path", has_file),
                ("image_path", has_image),
                ("card_json", has_card_json),
                ("text", has_text),
            )
            if flag
        ]
        form = "text"
        if has_audio:
            form = "audio"
        elif has_file:
            form = "file"
        elif has_image:
            form = "image"
        elif has_card_json:
            form = "card_json"

        if len(given) >= 2:
            self.warn(
                f"同时给了 {len(given)} 个形态参数（{'、'.join(given)}），"
                f"按优先级 decision_card > audio_path > file_path > image_path > card_json > text，本次走的是 {form}"
            )
        return form

    def _resolve_text(self) -> str:
        """文本正文的取法，保持向后兼容。"""
        direct = str(self.params.get("text") or "").strip()
        if direct:
            return self.params["text"]

        if "status" in self.params and "reply_context" in self.params:
            summary = str(self.params.get("result_summary") or "").strip()
            if summary:
                return self.params["result_summary"]
            error = str(self.params.get("error") or "").strip()
            if error:
                return f"执行失败：{self.params['error']}"
            return f"任务已{self.params.get('status')}"

        return ""

    # ── Mermaid 双层渲染与卡片直嵌 ──────────────────────────────────────────

    def _prepare_mermaid_for_card(
        self,
        client,
        text: str,
        *,
        counter: list[int],
        stats: dict,
    ) -> tuple[str, dict[str, dict]]:
        """拦截全部 ```mermaid 代码块：优先第一层渲染 PNG 上传拿 img_key，失败则零异常退回第二层视觉进度链。

        所有临时 PNG 仅存在于 0700 独立 TemporaryDirectory 内并在退出时彻底清理。
        """
        raw = str(text or "")
        if not has_mermaid_block(raw):
            return raw, {}

        slot_map: dict[str, dict] = {}
        with tempfile.TemporaryDirectory(prefix="feishu-mermaid-upload-") as td:
            tmp_dir = Path(td)
            try:
                os.chmod(tmp_dir, 0o700)
            except OSError:
                pass

            def _handle_block(mermaid_code: str) -> str:
                idx = counter[0]
                counter[0] += 1
                if idx >= MAX_MERMAID_DIAGRAMS_PER_CARD:
                    stats["fallback"] += 1
                    return mermaid_to_visual_text(mermaid_code)

                png_path = tmp_dir / f"diagram_{idx}.png"
                ok, reason = render_mermaid_to_png(
                    mermaid_code, png_path, timeout=MERMAID_RENDER_TIMEOUT_SECONDS
                )
                if ok and _is_valid_png(png_path):
                    try:
                        img_key = self._upload_image(client, png_path)
                        token = f"{_MERMAID_SLOT_PREFIX}{idx}{_MERMAID_SLOT_SUFFIX}"
                        slot_map[token] = {
                            "tag": "img",
                            "img_key": img_key,
                            "mode": "fit_horizontal",
                            "alt": {"tag": "plain_text", "content": _mermaid_alt_label(mermaid_code)},
                        }
                        stats["rendered"] += 1
                        return f"\n{token}\n"
                    except Exception as err:  # noqa: BLE001
                        self.warn(f"Mermaid 图片上传失败，自动退回视觉进度条：{err}")
                else:
                    self.warn(f"Mermaid 渲染退回视觉进度条（{reason}）")

                stats["fallback"] += 1
                return mermaid_to_visual_text(mermaid_code)

            replaced = replace_mermaid_blocks(raw, _handle_block)

        return replaced, slot_map

    def _resolve_mermaid_in_card_json(self, client, card_obj: dict, *, stats: dict) -> dict:
        """对透传的 card_json 递归扫描 markdown 元素，就地拆分并替换全部 ```mermaid 代码块。"""
        cloned = copy.deepcopy(card_obj)
        counter = [0]

        def _walk_elements(el_list: list) -> list:
            out: list = []
            for el in el_list:
                if not isinstance(el, dict):
                    out.append(el)
                    continue
                tag = el.get("tag")
                if tag == "markdown":
                    content = str(el.get("content") or "")
                    if has_mermaid_block(content):
                        rep_text, slot_map = self._prepare_mermaid_for_card(
                            client, content, counter=counter, stats=stats
                        )
                        parts = _MERMAID_SLOT_RE.split(rep_text)
                        # parts 交替为 [text0, slot_idx0, text1, slot_idx1, ...]
                        for p_idx, part in enumerate(parts):
                            if p_idx % 2 == 0:
                                chunk = part.strip()
                                if chunk:
                                    new_md = copy.deepcopy(el)
                                    new_md["content"] = chunk
                                    out.append(new_md)
                            else:
                                token = f"{_MERMAID_SLOT_PREFIX}{part}{_MERMAID_SLOT_SUFFIX}"
                                img_el = slot_map.get(token)
                                if img_el:
                                    out.append(copy.deepcopy(img_el))
                        continue
                elif tag == "collapsible_panel" and isinstance(el.get("elements"), list):
                    el["elements"] = _walk_elements(el["elements"])
                elif tag == "column_set" and isinstance(el.get("columns"), list):
                    for col in el["columns"]:
                        if isinstance(col, dict) and isinstance(col.get("elements"), list):
                            col["elements"] = _walk_elements(col["elements"])
                out.append(el)
            return out

        body = cloned.get("body")
        if isinstance(body, dict) and isinstance(body.get("elements"), list):
            body["elements"] = _walk_elements(body["elements"])
        elif isinstance(cloned.get("elements"), list):
            cloned["elements"] = _walk_elements(cloned["elements"])
        return cloned

    # ── 跟飞书说话 ─────────────────────────────────────────────────────────

    def _client(self):
        """凭证只有 FRAGO_SECRETS 这一条路，由平台注入。"""
        try:
            secrets = json.loads(os.environ.get("FRAGO_SECRETS") or "{}")
        except json.JSONDecodeError as err:
            raise self.fail(f"FRAGO_SECRETS 解不动：{err}") from err
        if not isinstance(secrets, dict):
            secrets = {}

        app_id = str(secrets.get("app_id") or "").strip()
        app_secret = str(secrets.get("app_secret") or "").strip()
        if not app_id or not app_secret:
            raise self.fail(
                "飞书鉴权凭证未配置：FRAGO_SECRETS 里缺 app_id / app_secret。"
                "必须通过「飞书控制台 (feishu_console)」页面配置鉴权信息（收发共用同一套飞书应用凭证），"
                "平台会通过 FRAGO_SECRETS 注入；本配方不再读取 config.json。"
            )

        return (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .domain(lark.FEISHU_DOMAIN)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )

    def _upload_image(self, client, path: Path) -> str:
        body = CreateImageRequestBody.builder().image_type("message")
        with open(path, "rb") as fh:
            response = client.im.v1.image.create(
                CreateImageRequest.builder().request_body(body.image(fh).build()).build()
            )
        if not response.success():
            raise self.fail(f"上传图片失败：code={response.code}, msg={response.msg}")
        return response.data.image_key

    def _upload_file(
        self,
        client,
        path: Path,
        file_type: str,
        *,
        duration_ms: int | None = None,
        file_name: str | None = None,
    ) -> str:
        body = (
            CreateFileRequestBody.builder()
            .file_type(file_type)
            .file_name(file_name or path.name)
        )
        if duration_ms is not None and duration_ms > 0:
            body = body.duration(int(duration_ms))
        with open(path, "rb") as fh:
            response = client.im.v1.file.create(
                CreateFileRequest.builder().request_body(body.file(fh).build()).build()
            )
        if not response.success():
            raise self.fail(f"上传文件失败：code={response.code}, msg={response.msg}")
        return response.data.file_key

    def _try_deliver_message(
        self,
        client,
        receive_id: str,
        msg_type: str,
        content: dict,
        *,
        receive_id_type: str = "chat_id",
        reply_to_message_id: str = "",
    ) -> tuple[bool, str | None, str]:
        """尝试发送（或原生引用回复），返回 (ok, message_id, error_detail)。"""
        content_json = json.dumps(content, ensure_ascii=False)
        try:
            if reply_to_message_id:
                body = (
                    ReplyMessageRequestBody.builder()
                    .msg_type(msg_type)
                    .content(content_json)
                    .build()
                )
                response = client.im.v1.message.reply(
                    ReplyMessageRequest.builder()
                    .message_id(reply_to_message_id)
                    .request_body(body)
                    .build()
                )
            else:
                body = (
                    CreateMessageRequestBody.builder()
                    .receive_id(receive_id)
                    .msg_type(msg_type)
                    .content(content_json)
                    .build()
                )
                response = client.im.v1.message.create(
                    CreateMessageRequest.builder()
                    .receive_id_type(receive_id_type)
                    .request_body(body)
                    .build()
                )
        except Exception as err:  # noqa: BLE001
            return False, None, str(err)

        if not response.success():
            return False, None, f"code={response.code}, msg={response.msg}"
        mid = response.data.message_id if response.data else None
        return True, mid, ""

    def _deliver_message(
        self,
        client,
        receive_id: str,
        msg_type: str,
        content: dict,
        *,
        receive_id_type: str = "chat_id",
        reply_to_message_id: str = "",
    ) -> str | None:
        ok, mid, err = self._try_deliver_message(
            client,
            receive_id,
            msg_type,
            content,
            receive_id_type=receive_id_type,
            reply_to_message_id=reply_to_message_id,
        )
        if not ok:
            raise self.fail(f"发送失败：{err}")
        return mid


FeishuSendMessage.main()
