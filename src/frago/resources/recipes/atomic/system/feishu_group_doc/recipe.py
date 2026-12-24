#!/usr/bin/env python3
# frago-recipe/1
# 本文件由 frago recipe create 生成。能力建在基类 Recipe 上，
# 落点、消息、跨模块调用、页面发布都走基类。规范：frago book recipe-creation
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""飞书固定群云文档与置顶动态索引卡管理器（feishu_group_doc v1.0.0）。

为每个飞书群（按 app_id + chat_id 隔离）维护：
1. 1 份固定飞书云文档（Docx），新交付章节采用「最新在上」倒序插入顶部（index=0）；
2. 1 张群置顶动态索引卡（Pin + PATCH 原地刷新），严禁重复置顶制造垃圾卡片；
3. 若应用已开通 im:chat.tabs:write_only，顺手将文档挂为群顶栏永久标签页。

当云文档接口遇租户策略或权限拦截时，返回清晰错误码、缺失 scope 与 PDF 优先降级建议（C3）。
凭证只走 FRAGO_SECRETS，状态持久化严格通过 self.store 写入 group_docs.json。
"""

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime, timezone
from urllib.parse import unquote

from frago_recipe import Recipe, export

# 飞书是国内服务，出口必须绕过代理并显式补齐 NO_PROXY 兜底。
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

FEISHU_API_BASE = "https://open.feishu.cn/open-apis"
LEDGER_FILENAME = "group_docs.json"
MAX_RECENT_ENTRIES = 10
DOCX_CHILDREN_BATCH_SIZE = 50

# 飞书权限拦截与租户策略受限错误码集合（触发 C3 PDF 优先降级）
PERMISSION_BLOCK_CODES = {
    99991672,  # Access denied (missing scope)
    99991668,  # Token permission denied
    1770032,   # Docx forbidden / no permission
    1063003,   # Drive permission denied
    1061004,   # Drive forbidden
}

# 飞书 Docx 代码块语言枚举映射（常见语言）
DOCX_CODE_LANG_MAP = {
    "plaintext": 1,
    "text": 1,
    "txt": 1,
    "bash": 7,
    "sh": 7,
    "shell": 7,
    "zsh": 7,
    "c": 10,
    "cpp": 9,
    "c++": 9,
    "css": 12,
    "go": 22,
    "golang": 22,
    "html": 24,
    "java": 29,
    "javascript": 30,
    "js": 30,
    "json": 28,
    "kotlin": 32,
    "markdown": 39,
    "md": 39,
    "python": 49,
    "py": 49,
    "rust": 53,
    "sql": 56,
    "swift": 60,
    "typescript": 63,
    "ts": 63,
    "xml": 66,
    "yaml": 67,
    "yml": 67,
}

# 纯字符串路径脱敏正则（绝不触碰本机文件系统）
_MD_FILE_LINK_RE = re.compile(r"\[([^\]]+)\]\(<?file://([^)\s>]+)>?\)")
_BARE_FILE_URI_RE = re.compile(r"<?file://[^\s<>)\]'\"`，。；！？、]+>?")
_PRIVACY_PREFIX_RE = re.compile(
    r"(?:^|(?<=[\s(\[「『：:,，;；]))/(?:Users|home)/[^/\s<>)\]'\"`，。；！？、]+(?:/[^\s<>)\]'\"`，。；！？、]*)*"
)
_USER_FRAGO_PREFIX_RE = re.compile(r"^/(?:Users|home)/[^/]+/\.frago/(?:data/)?")
_USER_HOME_PREFIX_RE = re.compile(r"^/(?:Users|home)/[^/]+/")

_INLINE_TOKEN_RE = re.compile(
    r"(\*\*[^*\n]+\*\*|`[^`\n]+`|\[[^\]]+\]\(https?://[^)\s]+\))"
)
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")


class FeishuAPIError(RuntimeError):
    """封装飞书开放平台错误码、HTTP 状态与缺失 scope 清单。"""

    def __init__(
        self,
        *,
        code: int,
        msg: str,
        http_status: int = 0,
        missing_scopes: list[str] | None = None,
        endpoint: str = "",
    ):
        self.code = int(code or 0)
        self.msg = str(msg or "")
        self.http_status = int(http_status or 0)
        self.missing_scopes = list(missing_scopes or [])
        self.endpoint = endpoint
        super().__init__(
            f"Feishu API error ({endpoint}): http={self.http_status}, code={self.code}, "
            f"msg={self.msg}, missing_scopes={self.missing_scopes}"
        )

    @property
    def is_permission_block(self) -> bool:
        if self.code in PERMISSION_BLOCK_CODES or self.http_status == 403:
            return True
        if self.missing_scopes:
            return True
        low = self.msg.lower()
        return "access denied" in low or "permission" in low or "scope" in low


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_display() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _truncate(text: str, max_chars: int) -> str:
    s = str(text or "")
    if len(s) <= max_chars:
        return s
    if max_chars <= 3:
        return s[:max_chars]
    return s[: max_chars - 1].rstrip() + "…"


def _sanitize_doc_text(text: str) -> str:
    """写入云文档前清洗本地 file:// 链接与本机用户隐私路径前缀（纯字符串变换）。"""
    def _rel(raw: str) -> str:
        p = raw.strip().strip("<>")
        if p.startswith("file://"):
            p = p[len("file://") :]
        p = unquote(p.split("#", 1)[0].split("?", 1)[0])
        if _USER_FRAGO_PREFIX_RE.match(p):
            p = _USER_FRAGO_PREFIX_RE.sub("", p)
        elif _USER_HOME_PREFIX_RE.match(p):
            p = _USER_HOME_PREFIX_RE.sub("", p)
        return p.lstrip("/") or "local-file"

    out = _MD_FILE_LINK_RE.sub(lambda m: m.group(1).strip() or _rel(m.group(2)), str(text or ""))
    out = _BARE_FILE_URI_RE.sub(lambda m: _rel(m.group(0)).rsplit("/", 1)[-1], out)
    out = _PRIVACY_PREFIX_RE.sub(lambda m: _rel(m.group(0)), out)
    return out


def _extract_missing_scopes(body: dict) -> list[str]:
    """从飞书错误体（error.permission_violations 或 msg）提取精确缺失 scope。"""
    scopes: list[str] = []
    seen: set[str] = set()

    def _add(sc: str) -> None:
        s = str(sc or "").strip()
        if s and s not in seen:
            seen.add(s)
            scopes.append(s)

    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        for v in err.get("permission_violations") or []:
            if isinstance(v, dict):
                _add(v.get("subject") or v.get("scope") or "")
    msg = str((body or {}).get("msg") or "")
    for m in re.findall(r"\b(?:im|docx|drive|docs|wiki|bitable|cardkit):[a-zA-Z0-9_.:-]+\b", msg):
        _add(m)
    return scopes


def _parse_inline_elements(text: str) -> list[dict]:
    """把单行 Markdown 拆成飞书 Docx TextElement 列表（加粗/行内代码/网页链接）。"""
    raw = str(text or "")
    if not raw:
        return [{"text_run": {"content": ""}}]

    elements: list[dict] = []
    pos = 0
    for match in _INLINE_TOKEN_RE.finditer(raw):
        if match.start() > pos:
            elements.append({"text_run": {"content": raw[pos : match.start()]}})
        tok = match.group(0)
        if tok.startswith("**") and tok.endswith("**"):
            elements.append(
                {
                    "text_run": {
                        "content": tok[2:-2],
                        "text_element_style": {"bold": True},
                    }
                }
            )
        elif tok.startswith("`") and tok.endswith("`"):
            elements.append(
                {
                    "text_run": {
                        "content": tok[1:-1],
                        "text_element_style": {"inline_code": True},
                    }
                }
            )
        elif tok.startswith("["):
            m_lk = re.match(r"^\[([^\]]+)\]\((https?://[^)\s]+)\)$", tok)
            if m_lk:
                elements.append(
                    {
                        "text_run": {
                            "content": m_lk.group(1),
                            "text_element_style": {"link": {"url": m_lk.group(2)}},
                        }
                    }
                )
            else:
                elements.append({"text_run": {"content": tok}})
        pos = match.end()

    if pos < len(raw):
        elements.append({"text_run": {"content": raw[pos:]}})
    return elements or [{"text_run": {"content": raw}}]


def _split_table_row(line: str) -> list[str]:
    row = line.strip().strip("|")
    return [cell.strip() for cell in row.split("|")]


def markdown_to_docx_blocks(
    markdown_text: str,
    *,
    chapter_title: str = "",
    summary: str = "",
    timestamp_label: str = "",
) -> list[dict]:
    """将 Markdown 本地编译为飞书 Docx v1 Block 列表（供 index=0 倒序置顶插入）。"""
    blocks: list[dict] = []
    clean_md = _sanitize_doc_text(markdown_text).strip()
    clean_title = _sanitize_doc_text(chapter_title).strip()
    clean_summary = _sanitize_doc_text(summary).strip()
    ts_str = str(timestamp_label or _now_display()).strip()

    if clean_title:
        blocks.append(
            {
                "block_type": 4,  # heading2
                "heading2": {"elements": _parse_inline_elements(f"{clean_title}（{ts_str}）")},
            }
        )
    if clean_summary:
        blocks.append(
            {
                "block_type": 15,  # quote
                "quote": {"elements": _parse_inline_elements(f"摘要：{clean_summary}")},
            }
        )

    lines = clean_md.splitlines()
    i = 0
    n = len(lines)
    para_buf: list[str] = []

    def _flush_para() -> None:
        if not para_buf:
            return
        text_val = "\n".join(para_buf).strip()
        para_buf.clear()
        if text_val:
            blocks.append(
                {
                    "block_type": 2,  # text
                    "text": {"elements": _parse_inline_elements(text_val)},
                }
            )

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            _flush_para()
            i += 1
            continue

        # 代码块
        if stripped.startswith("```"):
            _flush_para()
            lang_name = stripped[3:].strip().lower()
            lang_id = DOCX_CODE_LANG_MAP.get(lang_name, 1)
            code_lines: list[str] = []
            i += 1
            while i < n:
                if lines[i].strip().startswith("```"):
                    i += 1
                    break
                code_lines.append(lines[i])
                i += 1
            blocks.append(
                {
                    "block_type": 14,  # code
                    "code": {
                        "style": {"language": lang_id},
                        "elements": [{"text_run": {"content": "\n".join(code_lines) or " "}}],
                    },
                }
            )
            continue

        # 分割线
        if re.match(r"^(?:---+|\*\*\*+|___+)$", stripped):
            _flush_para()
            blocks.append({"block_type": 22, "divider": {}})
            i += 1
            continue

        # 标题 H1–H3
        m_h = re.match(r"^(#{1,3})\s+(.+)$", stripped)
        if m_h:
            _flush_para()
            lvl = len(m_h.group(1))
            btype = {1: 3, 2: 4, 3: 5}[lvl]
            field = {1: "heading1", 2: "heading2", 3: "heading3"}[lvl]
            blocks.append(
                {
                    "block_type": btype,
                    field: {"elements": _parse_inline_elements(m_h.group(2).strip())},
                }
            )
            i += 1
            continue

        # 表格 → 紧凑结构化列表块（手机/桌面端云文档均清爽不折行）
        if "|" in line and i + 1 < n and _MD_TABLE_SEP_RE.match(lines[i + 1]):
            _flush_para()
            headers = _split_table_row(line)
            i += 2
            while i < n and "|" in lines[i] and lines[i].strip():
                row_cells = _split_table_row(lines[i])
                parts = []
                for idx, h in enumerate(headers):
                    val = row_cells[idx] if idx < len(row_cells) else ""
                    if val:
                        parts.append(f"**{h}**：{val}" if h else val)
                if parts:
                    blocks.append(
                        {
                            "block_type": 12,  # bullet
                            "bullet": {"elements": _parse_inline_elements(" ｜ ".join(parts))},
                        }
                    )
                i += 1
            continue

        # 无序列表
        m_ul = re.match(r"^[-*+]\s+(.+)$", stripped)
        if m_ul:
            _flush_para()
            blocks.append(
                {
                    "block_type": 12,
                    "bullet": {"elements": _parse_inline_elements(m_ul.group(1).strip())},
                }
            )
            i += 1
            continue

        # 有序列表
        m_ol = re.match(r"^\d+\.\s+(.+)$", stripped)
        if m_ol:
            _flush_para()
            blocks.append(
                {
                    "block_type": 13,
                    "ordered": {"elements": _parse_inline_elements(m_ol.group(1).strip())},
                }
            )
            i += 1
            continue

        # 引用
        m_q = re.match(r"^>\s*(.+)$", stripped)
        if m_q:
            _flush_para()
            blocks.append(
                {
                    "block_type": 15,
                    "quote": {"elements": _parse_inline_elements(m_q.group(1).strip())},
                }
            )
            i += 1
            continue

        para_buf.append(line)
        i += 1

    _flush_para()
    # 章节末尾加一条分割线，清晰隔开旧章节
    blocks.append({"block_type": 22, "divider": {}})
    return blocks


def build_pin_index_card(
    *,
    doc_title: str,
    doc_url: str,
    recent_entries: list[dict],
    updated_at: str,
    tab_attached: bool = False,
) -> dict:
    """构造单群唯一置顶动态索引卡（Card JSON 2.0，原地 PATCH 刷新）。"""
    elements: list[dict] = [
        {
            "tag": "markdown",
            "content": "本群长文方案、调研总档与阶段交付均按**最新在上**倒序归档至同一份固定云文档，随时点下方按钮直达。",
        }
    ]

    if recent_entries:
        lines = ["**最近更新目录（最新在上）**"]
        for idx, entry in enumerate(recent_entries[:8], start=1):
            t = _truncate(str(entry.get("title") or "未命名章节"), 48)
            ts = str(entry.get("timestamp") or "").strip()
            sm = _truncate(str(entry.get("summary") or "").strip(), 80)
            line = f"{idx}. **{t}**"
            if ts:
                line += f"（{ts}）"
            if sm:
                line += f"\n   {sm}"
            lines.append(line)
        elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": "\n".join(lines)})

    elements.append(
        {
            "tag": "column_set",
            "flex_mode": "none",
            "horizontal_spacing": "small",
            "columns": [
                {
                    "tag": "column",
                    "width": "auto",
                    "elements": [
                        {
                            "tag": "button",
                            "text": {
                                "tag": "plain_text",
                                "content": "打开本群固定云文档",
                            },
                            "type": "primary",
                            "behaviors": [
                                {
                                    "type": "open_url",
                                    "default_url": doc_url,
                                }
                            ],
                        }
                    ],
                }
            ],
        }
    )

    foot = f"最后同步：{updated_at}"
    if tab_attached:
        foot += " · 已挂至群顶栏标签页"
    else:
        foot += " · 群置顶实时索引卡（原地刷新，不重复刷屏）"
    elements.append({"tag": "markdown", "content": f"<font color='grey'>{foot}</font>"})

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "wide_screen_mode": True,
            "width_mode": "fill",
        },
        "header": {
            "template": "wathet",
            "title": {
                "tag": "plain_text",
                "content": _truncate(doc_title or "群固定工作档案总档", 80),
            },
            "subtitle": {
                "tag": "plain_text",
                "content": f"固定云文档索引 · {updated_at}",
            },
        },
        "body": {"elements": elements},
    }


class FeishuGroupDoc(Recipe):
    """飞书单群固定云文档与置顶动态索引卡管理（status | ensure | append | sync_pin）。"""

    name = "feishu_group_doc"
    version = "1.0.0"

    default_mode = "status"

    # ── status (@export 只读) ──────────────────────────────────────────────

    @export
    def mode_status(self) -> dict:
        """只读查询 group_docs.json 中本群（或全部群）的固定文档映射状态，零网络调用。"""
        ledger = self._read_ledger()
        chat_id = str(self.params.get("chat_id") or "").strip()
        app_id, _ = self._peek_credentials()

        entries = ledger.get("bindings") or {}
        if chat_id:
            record = self._find_binding(entries, app_id, chat_id)
            return {
                "chat_id": chat_id,
                "app_id": app_id,
                "bound": record is not None,
                "binding": record,
            }

        filtered = []
        for rec in entries.values():
            if not isinstance(rec, dict):
                continue
            if app_id and rec.get("app_id") and rec.get("app_id") != app_id:
                continue
            filtered.append(rec)
        return {
            "app_id": app_id,
            "binding_count": len(filtered),
            "bindings": filtered,
        }

    # ── ensure ─────────────────────────────────────────────────────────────

    def mode_ensure(self) -> dict:
        """幂等初始化本群固定云文档、群成员可读权限、置顶动态索引卡及可选群顶标签页。"""
        chat_id = self._require_chat_id()
        app_id, app_secret = self._load_credentials()
        title = str(self.params.get("title") or "").strip() or "群工作简报与交付总档"
        tab_name = str(self.params.get("tab_name") or "").strip() or "工作档案"
        folder_token = str(self.params.get("folder_token") or "").strip()

        ledger = self._read_ledger()
        bindings = ledger.setdefault("bindings", {})
        key = self._binding_key(app_id, chat_id)
        existing = bindings.get(key)

        if isinstance(existing, dict) and existing.get("doc_token"):
            return {
                "doc_available": True,
                "created": False,
                "fallback_format": "",
                **existing,
            }

        token = self._fetch_tenant_token(app_id, app_secret)

        # 1. 创建 Docx 云文档
        self.progress("创建群固定云文档", step=1, of=4)
        try:
            doc_token, doc_url = self._api_create_docx(
                token, title=title, folder_token=folder_token
            )
        except FeishuAPIError as err:
            if err.is_permission_block:
                return self._permission_degrade_result(chat_id, app_id, "create_docx", err)
            raise self.fail(f"创建飞书云文档失败：{err}") from err

        # 2. 授予本群可读权限，失败则回落 tenant_readable
        self.progress("配置群成员可读权限", step=2, of=4)
        perm_info = self._grant_group_or_tenant_permission(token, doc_token, chat_id)

        # 3. 发送并置顶唯一动态索引卡
        self.progress("发送并置顶群索引卡", step=3, of=4)
        now_disp = _now_display()
        tab_id = ""
        tab_status = "skipped"
        missing_optional_scopes: list[str] = []

        # 4. 顺手尝试挂群顶标签页（无 im:chat.tabs:write_only 权限时静默降级不阻塞）
        self.progress("尝试挂载群顶栏标签页", step=4, of=4)
        tab_id, tab_status, tab_scopes = self._try_attach_chat_tab(
            token, chat_id, tab_name=tab_name, doc_url=doc_url
        )
        missing_optional_scopes.extend(tab_scopes)

        card_payload = build_pin_index_card(
            doc_title=title,
            doc_url=doc_url,
            recent_entries=[],
            updated_at=now_disp,
            tab_attached=(tab_status == "attached"),
        )
        pin_message_id = ""
        pin_status = "skipped"
        try:
            pin_message_id = self._api_send_card(token, chat_id, card_payload)
            self._api_pin_message(token, pin_message_id)
            pin_status = "pinned"
        except FeishuAPIError as err:
            pin_status = f"failed:{err.code}"
            self.warn(f"置顶索引卡创建或置顶失败（云文档仍可用）：{err}")
            missing_optional_scopes.extend(err.missing_scopes)

        record = {
            "app_id": app_id,
            "chat_id": chat_id,
            "doc_token": doc_token,
            "doc_url": doc_url,
            "title": title,
            "pin_message_id": pin_message_id,
            "pin_status": pin_status,
            "tab_id": tab_id,
            "tab_status": tab_status,
            "permission_status": perm_info["permission_status"],
            "permission_detail": perm_info["detail"],
            "missing_optional_scopes": sorted(set(missing_optional_scopes)),
            "recent_entries": [],
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }

        def _apply_ensure(latest: dict) -> None:
            latest.setdefault("bindings", {})[key] = record

        self._mutate_ledger(_apply_ensure)

        out = {
            "doc_available": perm_info["permission_status"] != "restricted",
            "created": True,
            "degrade_required": perm_info["permission_status"] == "restricted",
            "fallback_format": "pdf" if perm_info["permission_status"] == "restricted" else "",
            "error_code": perm_info.get("error_code", 0),
            "missing_scopes": perm_info.get("missing_scopes", []),
            **record,
        }
        return out

    # ── append ─────────────────────────────────────────────────────────────

    def mode_append(self) -> dict:
        """将 Markdown 章节编译为 Docx Block 倒序插在文档顶部（index=0），并原地 PATCH 刷新置顶索引卡。"""
        chat_id = self._require_chat_id()
        content = str(self.params.get("content") or self.params.get("markdown") or "").strip()
        if not content:
            raise self.fail("参数不过关（1 处）：\n  content: 不能为空，append 必须提供 Markdown 正文")

        chapter_title = str(self.params.get("chapter_title") or self.params.get("entry_title") or "").strip()
        if not chapter_title:
            first_line = next((ln.strip() for ln in content.splitlines() if ln.strip()), "")
            chapter_title = re.sub(r"^#{1,6}\s+", "", first_line)[:48] or "阶段交付更新"
        summary = str(self.params.get("summary") or "").strip()

        app_id, app_secret = self._load_credentials()
        ledger = self._read_ledger()
        bindings = ledger.setdefault("bindings", {})
        key = self._binding_key(app_id, chat_id)
        record = bindings.get(key)

        if not (isinstance(record, dict) and record.get("doc_token")):
            if self.params.get("auto_ensure", True):
                ensured = self.mode_ensure()
                if not ensured.get("doc_available", True):
                    return ensured
                ledger = self._read_ledger()
                bindings = ledger.setdefault("bindings", {})
                record = bindings.get(key)
            else:
                raise self.fail(f"群 {chat_id} 尚未绑定固定云文档，请先运行 ensure")

        doc_token = record["doc_token"]
        doc_url = record["doc_url"]
        token = self._fetch_tenant_token(app_id, app_secret)

        now_disp = _now_display()
        blocks = markdown_to_docx_blocks(
            content,
            chapter_title=chapter_title,
            summary=summary,
            timestamp_label=now_disp,
        )

        # 倒序插在文档顶部（index=0 起按批次保序插入）
        self.progress(f"写入云文档顶部（{len(blocks)} 块）", step=1, of=2)
        try:
            self._api_insert_blocks_at_top(token, doc_token, blocks)
        except FeishuAPIError as err:
            if err.is_permission_block:
                return self._permission_degrade_result(chat_id, app_id, "append_blocks", err)
            raise self.fail(f"追加章节到飞书云文档失败：{err}") from err

        # 更新本地账本 recent_entries（最新在上，最多留 10 条）
        entry_meta = {
            "title": chapter_title,
            "summary": summary,
            "timestamp": now_disp,
            "block_count": len(blocks),
        }
        recent = [entry_meta, *(record.get("recent_entries") or [])][:MAX_RECENT_ENTRIES]
        record["recent_entries"] = recent
        record["updated_at"] = _now_iso()

        # 原地 PATCH 刷新唯一置顶索引卡（严禁重复置顶）
        self.progress("原地刷新置顶索引卡", step=2, of=2)
        pin_card = build_pin_index_card(
            doc_title=record.get("title") or "群工作简报与交付总档",
            doc_url=doc_url,
            recent_entries=recent,
            updated_at=now_disp,
            tab_attached=(record.get("tab_status") == "attached"),
        )
        pin_id = str(record.get("pin_message_id") or "").strip()
        pin_patched = False
        pin_warning = ""
        if pin_id:
            try:
                self._api_patch_card(token, pin_id, pin_card)
                pin_patched = True
            except FeishuAPIError as err:
                pin_warning = f"code={err.code}, msg={err.msg}"
                self.warn(
                    f"原地刷新置顶索引卡失败（可能已被手动删除，可调 sync_pin 幂等重建）：{pin_warning}"
                )
        else:
            pin_warning = "未记录 pin_message_id，可调 sync_pin 重建置顶索引卡"

        def _apply_append(latest: dict) -> int:
            latest_bindings = latest.setdefault("bindings", {})
            cur = latest_bindings.get(key)
            if isinstance(cur, dict):
                merged = dict(cur)
                base_recent = cur.get("recent_entries") or []
            else:
                merged = dict(record)
                base_recent = record.get("recent_entries") or []
            new_recent = [entry_meta, *base_recent][:MAX_RECENT_ENTRIES]
            merged["recent_entries"] = new_recent
            merged["updated_at"] = _now_iso()
            latest_bindings[key] = merged
            return len(new_recent)

        recent_count = self._mutate_ledger(_apply_append)

        return {
            "doc_available": True,
            "degrade_required": False,
            "fallback_format": "",
            "chat_id": chat_id,
            "app_id": app_id,
            "doc_token": doc_token,
            "doc_url": doc_url,
            "chapter_title": chapter_title,
            "blocks_inserted": len(blocks),
            "pin_message_id": pin_id,
            "pin_patched": pin_patched,
            "pin_warning": pin_warning,
            "recent_count": recent_count,
        }

    # ── sync_pin ───────────────────────────────────────────────────────────

    def mode_sync_pin(self) -> dict:
        """幂等校准置顶索引卡：存在则原地 PATCH，已被删除或缺失时重建 1 张并置顶。"""
        chat_id = self._require_chat_id()
        app_id, app_secret = self._load_credentials()
        force_rebuild = bool(self.params.get("force_rebuild", False))

        ledger = self._read_ledger()
        bindings = ledger.setdefault("bindings", {})
        key = self._binding_key(app_id, chat_id)
        record = bindings.get(key)
        if not (isinstance(record, dict) and record.get("doc_token")):
            raise self.fail(f"群 {chat_id} 尚未绑定固定云文档，请先运行 ensure")

        token = self._fetch_tenant_token(app_id, app_secret)
        now_disp = _now_display()
        pin_card = build_pin_index_card(
            doc_title=record.get("title") or "群工作简报与交付总档",
            doc_url=record["doc_url"],
            recent_entries=record.get("recent_entries") or [],
            updated_at=now_disp,
            tab_attached=(record.get("tab_status") == "attached"),
        )

        old_pin_id = str(record.get("pin_message_id") or "").strip()
        if old_pin_id and not force_rebuild:
            try:
                self._api_patch_card(token, old_pin_id, pin_card)
                updated_at = _now_iso()

                def _apply_patch(latest: dict) -> None:
                    latest_bindings = latest.setdefault("bindings", {})
                    cur = latest_bindings.get(key)
                    merged = dict(cur) if isinstance(cur, dict) else dict(record)
                    merged["updated_at"] = updated_at
                    latest_bindings[key] = merged

                self._mutate_ledger(_apply_patch)
                return {
                    "chat_id": chat_id,
                    "doc_token": record["doc_token"],
                    "doc_url": record["doc_url"],
                    "pin_message_id": old_pin_id,
                    "action": "patched_existing",
                }
            except FeishuAPIError as err:
                self.warn(f"原置顶卡 {old_pin_id} 无法刷新（{err.code}: {err.msg}），将幂等重建")

        new_pin_id = self._api_send_card(token, chat_id, pin_card)
        self._api_pin_message(token, new_pin_id)
        updated_at = _now_iso()

        def _apply_rebuild(latest: dict) -> None:
            latest_bindings = latest.setdefault("bindings", {})
            cur = latest_bindings.get(key)
            merged = dict(cur) if isinstance(cur, dict) else dict(record)
            merged["pin_message_id"] = new_pin_id
            merged["pin_status"] = "pinned"
            merged["updated_at"] = updated_at
            latest_bindings[key] = merged

        self._mutate_ledger(_apply_rebuild)

        return {
            "chat_id": chat_id,
            "doc_token": record["doc_token"],
            "doc_url": record["doc_url"],
            "pin_message_id": new_pin_id,
            "previous_pin_message_id": old_pin_id,
            "action": "rebuilt_and_pinned",
        }

    # ── 账本与凭证辅助 ──────────────────────────────────────────────────────

    def _require_chat_id(self) -> str:
        chat_id = str(self.params.get("chat_id") or "").strip()
        if not chat_id:
            ctx = self.params.get("reply_context")
            if isinstance(ctx, dict):
                chat_id = str(ctx.get("chat_id") or "").strip()
        if not chat_id:
            raise self.fail("参数不过关（1 处）：\n  chat_id: 必填，请指定飞书群 chat_id")
        return chat_id

    @staticmethod
    def _binding_key(app_id: str, chat_id: str) -> str:
        return f"{app_id}::{chat_id}"

    @staticmethod
    def _find_binding(bindings: dict, app_id: str, chat_id: str) -> dict | None:
        if app_id:
            rec = bindings.get(f"{app_id}::{chat_id}")
            if isinstance(rec, dict):
                return rec
        for rec in bindings.values():
            if isinstance(rec, dict) and rec.get("chat_id") == chat_id:
                if not app_id or rec.get("app_id") == app_id:
                    return rec
        return None

    def _read_ledger(self) -> dict:
        data = self.store.read_json(LEDGER_FILENAME, default=None)
        if isinstance(data, dict) and isinstance(data.get("bindings"), dict):
            return data
        return {"version": 1, "bindings": {}}

    def _write_ledger(self, ledger: dict) -> None:
        self.store.write_json(ledger, LEDGER_FILENAME)

    def _mutate_ledger(self, mutator):
        """在基类文件锁 self.lock 保护下执行 group_docs.json 读-改-写，防止并发写入丢更新。"""
        with self.lock("group_docs", stale_after=30):
            ledger = self._read_ledger()
            result = mutator(ledger)
            self._write_ledger(ledger)
            return result

    def _peek_credentials(self) -> tuple[str, str]:
        raw = (os.environ.get("FRAGO_SECRETS") or "").strip() or "{}"
        try:
            secrets = json.loads(raw)
        except json.JSONDecodeError:
            secrets = {}
        if not isinstance(secrets, dict):
            secrets = {}
        return (
            str(secrets.get("app_id") or "").strip(),
            str(secrets.get("app_secret") or "").strip(),
        )

    def _load_credentials(self) -> tuple[str, str]:
        app_id, app_secret = self._peek_credentials()
        if not app_id or not app_secret:
            raise self.fail(
                "飞书鉴权凭证未配置：FRAGO_SECRETS 里缺 app_id / app_secret。"
                "请通过飞书控制台或 secret_profile 注入凭证。"
            )
        return app_id, app_secret

    def _permission_degrade_result(
        self, chat_id: str, app_id: str, stage: str, err: FeishuAPIError
    ) -> dict:
        """C3 降级回执：清晰返回错误码、缺失 scope 与 PDF 优先降级建议。"""
        self.warn(
            f"飞书云文档在 {stage} 阶段遇到权限/租户策略拦截（code={err.code}），"
            f"建议调用方按 C3 规则优先降级为 PDF 附件发送"
        )
        return {
            "doc_available": False,
            "degrade_required": True,
            "fallback_format": "pdf",
            "stage": stage,
            "chat_id": chat_id,
            "app_id": app_id,
            "error_code": err.code,
            "error_msg": err.msg,
            "http_status": err.http_status,
            "missing_scopes": err.missing_scopes,
        }

    # ── 飞书 HTTP 调用薄封装（便于离线 mock 单测）────────────────────────────

    def _feishu_request(
        self,
        method: str,
        path: str,
        *,
        token: str = "",
        body: dict | None = None,
        timeout: int = 15,
    ) -> dict:
        url = path if path.startswith("http") else f"{FEISHU_API_BASE}{path}"
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw_text) if raw_text else {}
                http_status = getattr(resp, "status", 200)
        except urllib.error.HTTPError as http_err:
            http_status = http_err.code
            raw_text = ""
            try:
                raw_text = http_err.read().decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass
            try:
                parsed = json.loads(raw_text) if raw_text else {}
            except json.JSONDecodeError:
                parsed = {"code": http_status, "msg": raw_text[:300] or str(http_err)}
            raise FeishuAPIError(
                code=int(parsed.get("code") or http_status),
                msg=str(parsed.get("msg") or str(http_err)),
                http_status=http_status,
                missing_scopes=_extract_missing_scopes(parsed),
                endpoint=path,
            ) from http_err
        except (urllib.error.URLError, OSError, TimeoutError) as net_err:
            raise FeishuAPIError(
                code=-1,
                msg=f"网络请求失败：{net_err}",
                http_status=0,
                missing_scopes=[],
                endpoint=path,
            ) from net_err

        code = int(parsed.get("code") or 0)
        if code != 0:
            raise FeishuAPIError(
                code=code,
                msg=str(parsed.get("msg") or ""),
                http_status=http_status,
                missing_scopes=_extract_missing_scopes(parsed),
                endpoint=path,
            )
        return parsed

    def _fetch_tenant_token(self, app_id: str, app_secret: str) -> str:
        res = self._feishu_request(
            "POST",
            "/auth/v3/tenant_access_token/internal",
            body={"app_id": app_id, "app_secret": app_secret},
        )
        token = str(res.get("tenant_access_token") or "").strip()
        if not token:
            raise self.fail("飞书未返回 tenant_access_token，请检查 app_id / app_secret")
        return token

    def _api_create_docx(
        self, token: str, *, title: str, folder_token: str = ""
    ) -> tuple[str, str]:
        payload: dict = {"title": title}
        if folder_token:
            payload["folder_token"] = folder_token
        res = self._feishu_request("POST", "/docx/v1/documents", token=token, body=payload)
        doc = (res.get("data") or {}).get("document") or {}
        doc_token = str(doc.get("document_id") or "").strip()
        if not doc_token:
            raise self.fail(f"创建云文档未返回 document_id：{res}")

        doc_url = f"https://feishu.cn/docx/{doc_token}"
        try:
            meta = self._feishu_request(
                "POST",
                "/drive/v1/metas/batch_query",
                token=token,
                body={
                    "request_docs": [{"doc_token": doc_token, "doc_type": "docx"}],
                    "with_url": True,
                },
            )
            metas = (meta.get("data") or {}).get("metas") or []
            if metas and isinstance(metas[0], dict) and metas[0].get("url"):
                doc_url = str(metas[0]["url"]).strip()
        except FeishuAPIError:
            pass
        return doc_token, doc_url

    def _grant_group_or_tenant_permission(
        self, token: str, doc_token: str, chat_id: str
    ) -> dict:
        """优先授本群可读，遇拒则尝试 tenant_readable；均受阻则返回 restricted 供 C3 降级。"""
        collected_scopes: list[str] = []
        last_code = 0
        try:
            self._feishu_request(
                "POST",
                f"/drive/v1/permissions/{doc_token}/members?type=docx&need_notification=false",
                token=token,
                body={
                    "member_type": "openchat",
                    "member_id": chat_id,
                    "perm": "view",
                },
            )
            return {"permission_status": "group_readable", "detail": "已授予本群成员可读权限"}
        except FeishuAPIError as err1:
            last_code = err1.code
            collected_scopes.extend(err1.missing_scopes)
            self.warn(f"本群成员授权未通过（code={err1.code}），尝试回落 tenant_readable")

        try:
            self._feishu_request(
                "PATCH",
                f"/drive/v1/permissions/{doc_token}/public?type=docx",
                token=token,
                body={
                    "external_access": False,
                    "link_share_entity": "tenant_readable",
                },
            )
            return {
                "permission_status": "tenant_readable",
                "detail": "本群直授受限，已回落为租户内持链接可读",
                "missing_scopes": sorted(set(collected_scopes)),
            }
        except FeishuAPIError as err2:
            last_code = err2.code
            collected_scopes.extend(err2.missing_scopes)
            self.warn(
                f"云文档公开权限回落 tenant_readable 亦受阻（code={err2.code}），"
                f"请按 C3 降级为 PDF 附件交付"
            )
            return {
                "permission_status": "restricted",
                "detail": f"群授权与租户可读均受限：{err2.msg}",
                "error_code": last_code,
                "missing_scopes": sorted(set(collected_scopes)),
            }

    def _try_attach_chat_tab(
        self, token: str, chat_id: str, *, tab_name: str, doc_url: str
    ) -> tuple[str, str, list[str]]:
        try:
            res = self._feishu_request(
                "POST",
                f"/im/v1/chats/{chat_id}/chat_tabs",
                token=token,
                body={
                    "chat_tabs": [
                        {
                            "tab_name": _truncate(tab_name, 16),
                            "tab_type": "url",
                            "tab_content": {"url": doc_url},
                        }
                    ]
                },
            )
            tabs = (res.get("data") or {}).get("chat_tabs") or []
            tab_id = str(tabs[0].get("tab_id") or "") if tabs and isinstance(tabs[0], dict) else ""
            return tab_id, "attached", []
        except FeishuAPIError as err:
            scopes = err.missing_scopes or (
                ["im:chat.tabs:write_only"] if err.is_permission_block else []
            )
            self.warn(
                f"群顶栏标签页未挂载（可选能力，不影响置顶索引卡）：code={err.code}, scopes={scopes}"
            )
            return "", "scope_missing" if err.is_permission_block else f"failed:{err.code}", scopes

    def _api_insert_blocks_at_top(
        self, token: str, doc_token: str, blocks: list[dict]
    ) -> None:
        offset = 0
        while offset < len(blocks):
            batch = blocks[offset : offset + DOCX_CHILDREN_BATCH_SIZE]
            self._feishu_request(
                "POST",
                f"/docx/v1/documents/{doc_token}/blocks/{doc_token}/children",
                token=token,
                body={"children": batch, "index": offset},
            )
            offset += len(batch)

    def _api_send_card(self, token: str, chat_id: str, card: dict) -> str:
        res = self._feishu_request(
            "POST",
            "/im/v1/messages?receive_id_type=chat_id",
            token=token,
            body={
                "receive_id": chat_id,
                "msg_type": "interactive",
                "content": json.dumps(card, ensure_ascii=False),
            },
        )
        mid = str((res.get("data") or {}).get("message_id") or "").strip()
        if not mid:
            raise self.fail(f"发送群置顶索引卡未返回 message_id：{res}")
        return mid

    def _api_pin_message(self, token: str, message_id: str) -> None:
        self._feishu_request(
            "POST",
            "/im/v1/pins",
            token=token,
            body={"message_id": message_id},
        )

    def _api_patch_card(self, token: str, message_id: str, card: dict) -> None:
        self._feishu_request(
            "PATCH",
            f"/im/v1/messages/{message_id}",
            token=token,
            body={"content": json.dumps(card, ensure_ascii=False)},
        )


FeishuGroupDoc.main()
