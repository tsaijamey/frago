"""Outbound formatting, sanitization, and overflow routing pipeline for external channels.

Implements PM-RELEASE-20261220-FEISHU-REPLY-EXPERIENCE (B3, C2/C3/C5):
1. ``OutboundSanitizer``: pure string sanitization (NEVER reads files on disk) that
   strips ``file://`` links and private local home prefixes (``/Users/<user>/.frago/``),
   cleans GFM ``[^N]`` footnotes, and converts wide Markdown tables (>= 4 columns or
   > 12 rows or long multi-line cells) into mobile-friendly hierarchical bullet lists
   while keeping compact 2-3 column tables intact for Card 2.0 native ``table``.
2. ``OverflowRouter``: routes messages across the frozen three tiers driven solely by
   ontology-loaded ``ChannelPolicyBundle``:
   - Tier 0 (``text``): <= 120 chars, <= 2 non-empty lines, no Markdown syntax, no card props.
   - Tier 1 (``card``): structured or 121-1,800 chars (<= 26 KB card JSON); ``wathet``
     header only on explicit ``card_title`` or leading ``# `` H1, otherwise headless
     minimalist card; auto-collapses detail/appendix sections, >20-line code blocks,
     secondary sections when >1,000 chars, and privacy-scrubbed local reference lists.
   - Tier 2 (overflow: > 1,800 chars or > 26 KB): concise summary card (<= 600 chars) +
     primary pinned group cloud doc (``feishu_group_doc``) or C3 attachment fallback
     (PDF first, ``.md`` only when local PDF export is unavailable), staged inside a
     private ``0700`` directory under ``outbox_staging_root()`` (NEVER bare ``/tmp``)
     that callers clean up in ``finally``.
   - SEC-E01: ``__fallback__`` sessions NEVER write pinned group docs or generate/attach
     overflow files.
"""

from __future__ import annotations

import contextlib
import html
import logging
import os
import re
import shutil
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from frago.recipes.attachment_security import outbox_staging_root
from frago.server.services.channel_policy import (
    ChannelPolicyBundle,
    ChannelRenderingCapabilitySpec,
    get_channel_policy,
    resolve_pinned_doc_binding,
)

logger = logging.getLogger(__name__)

# Matches [label](file:///abs/path#L1-L2) or [label](<file:///abs/path>)
_MD_FILE_LINK_RE = re.compile(
    r"\[([^\]]+)\]\(\s*<?file://([^>\s\)]+)>?(?:\s+\"[^\"]*\")?\s*\)"
)
# Matches bare file:///... URIs
_BARE_FILE_URI_RE = re.compile(r"(?<!\()<?file://([^\s\)>\"'`]+)>?")
# Matches private home directory prefixes (/Users/<user>/... or /home/<user>/...)
_PRIVATE_FRAGO_DATA_RE = re.compile(
    r"(?:/Users|/home)/[^/\s\"'`\)]+/\.frago/data/([^\s\"'`\)]+)"
)
_PRIVATE_FRAGO_HOME_RE = re.compile(
    r"(?:/Users|/home)/[^/\s\"'`\)]+/\.frago/([^\s\"'`\)]+)"
)
_PRIVATE_USER_HOME_RE = re.compile(
    r"(?:/Users|/home)/[^/\s\"'`\)]+/([^\s\"'`\)]+)"
)

# GFM footnote definition & inline reference
_FOOTNOTE_DEF_RE = re.compile(r"^\[\^([^\]]+)\]:\s*(.+)$")
_FOOTNOTE_REF_RE = re.compile(r"\[\^([^\]]+)\]")
_MD_HTTP_LINK_RE = re.compile(
    r"\[([^\]]+)\]\((https?://[^\s\)]+)(?:\s+\"[^\"]*\")?\)"
)

# Markdown structure detection for Tier 0 (plain text vs card)
_MD_STRUCTURE_PATTERNS = (
    re.compile(r"(?m)^\s*#{1,6}\s+"),
    re.compile(r"\*\*[^*\n]+\*\*"),
    re.compile(r"```"),
    re.compile(r"(?m)^\s*[-*+]\s+"),
    re.compile(r"(?m)^\s*\d+\.\s+"),
    re.compile(r"(?m)^\s*>\s+"),
    re.compile(r"(?m)^\s*\|.*\|.*$"),
    re.compile(r"(?m)^\s*---+\s*$"),
)

# Detail / appendix headings that auto-collapse per C2
_COLLAPSIBLE_HEADING_KEYWORDS = (
    "细节",
    "附录",
    "原始日志",
    "参考文件",
    "技术细节",
    "完整日志",
    "排查细节",
)

# Mermaid fenced code block markers (must remain intact for feishu_send_message v4.1.0 rendering)
_MERMAID_FENCE_OPEN_RE = re.compile(r"^```\s*mermaid(?:\s|$)", re.IGNORECASE)
_MERMAID_FENCE_SEARCH_RE = re.compile(r"(?im)^\s*```\s*mermaid(?:\s|$)")


def _normalize_path_key(raw_path: str) -> str:
    """Pure string normalization for matching link paths against attachment paths (no disk I/O)."""
    cleaned = unquote(str(raw_path or "").strip())
    if "#" in cleaned:
        cleaned = cleaned.split("#", 1)[0]
    cleaned = os.path.normpath(cleaned) if cleaned else ""
    return cleaned.casefold()


def scrub_private_path_display(raw_path: str) -> str:
    """Strip ``file://`` and local home privacy prefixes without touching disk."""
    s = unquote(str(raw_path or "").strip())
    if s.startswith("file://"):
        s = s[len("file://") :]
    if "#" in s:
        s = s.split("#", 1)[0]
    m = _PRIVATE_FRAGO_DATA_RE.match(s)
    if m:
        return m.group(1)
    m = _PRIVATE_FRAGO_HOME_RE.match(s)
    if m:
        return m.group(1)
    m = _PRIVATE_USER_HOME_RE.match(s)
    if m:
        return Path(m.group(1)).name or m.group(1)
    return Path(s).name or s


def _scrub_private_prefixes_in_text(text: str) -> tuple[str, int]:
    """Scrub any stray ``/Users/<user>/.frago/...`` or ``/Users/<user>/...`` paths in text."""
    count = 0

    def _repl_frago_data(m: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return m.group(1)

    def _repl_frago_home(m: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return Path(m.group(1)).name or m.group(1)

    def _repl_user_home(m: re.Match[str]) -> str:
        nonlocal count
        count += 1
        rel = m.group(1)
        return Path(rel).name or rel

    out = _PRIVATE_FRAGO_DATA_RE.sub(_repl_frago_data, text)
    out = _PRIVATE_FRAGO_HOME_RE.sub(_repl_frago_home, out)
    out = _PRIVATE_USER_HOME_RE.sub(_repl_user_home, out)
    return out, count


def _parse_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_separator(line: str) -> bool:
    stripped = line.strip()
    if "|" not in stripped:
        return False
    cells = _parse_table_row(stripped)
    if len(cells) < 2:
        return False
    return all(bool(re.fullmatch(r":?-{3,}:?", c.replace(" ", ""))) for c in cells)


def _convert_wide_tables(
    text: str,
    *,
    max_cols: int,
    max_rows: int,
    max_cell_chars: int = 80,
) -> tuple[str, int]:
    """Convert wide or long Markdown tables into compact hierarchical lists.

    Tables within ``2..max_cols`` columns and ``<= max_rows`` data rows with short
    single-line cells are preserved for Card 2.0 native ``table`` rendering.
    """
    lines = text.splitlines()
    out_lines: list[str] = []
    converted_count = 0
    in_code_fence = False
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        if line.strip().startswith("```"):
            in_code_fence = not in_code_fence
            out_lines.append(line)
            i += 1
            continue

        if (
            not in_code_fence
            and i + 1 < n
            and "|" in line
            and _is_table_separator(lines[i + 1])
        ):
            headers = _parse_table_row(line)
            sep_cols = _parse_table_row(lines[i + 1])
            if len(headers) >= 2 and len(headers) == len(sep_cols):
                j = i + 2
                rows: list[list[str]] = []
                while j < n and "|" in lines[j] and lines[j].strip():
                    row = _parse_table_row(lines[j])
                    if len(row) != len(headers):
                        break
                    rows.append(row)
                    j += 1

                is_too_wide = len(headers) > max_cols
                is_too_long = len(rows) > max_rows
                has_long_cell = any(
                    len(cell) > max_cell_chars or "<br" in cell.lower()
                    for row in rows
                    for cell in row
                )

                if is_too_wide or is_too_long or has_long_cell:
                    converted_count += 1
                    for row in rows:
                        lead = row[0] or "-"
                        out_lines.append(f"- **{lead}**")
                        for h, val in zip(headers[1:], row[1:], strict=True):
                            clean_val = re.sub(r"<br\s*/?>", " / ", val, flags=re.IGNORECASE).strip()
                            if clean_val:
                                out_lines.append(f"  - {h}：{clean_val}")
                    i = j
                    continue

        out_lines.append(line)
        i += 1

    return "\n".join(out_lines), converted_count


@dataclass(frozen=True)
class SanitizeResult:
    """Output of ``OutboundSanitizer.sanitize``."""

    text: str
    stripped_references: tuple[str, ...] = ()
    wide_tables_converted: int = 0
    footnotes_cleaned: int = 0
    paths_stripped: int = 0


class OutboundSanitizer:
    """Pure string sanitizer governed by ``ChannelRenderingCapabilitySpec``."""

    @staticmethod
    def sanitize(
        text: str,
        capability: ChannelRenderingCapabilitySpec,
        attachments: Sequence[Mapping[str, Any]] = (),
    ) -> SanitizeResult:
        raw = str(text or "")
        if not raw:
            return SanitizeResult(text="")

        attached_keys = {
            _normalize_path_key(str(att.get("path") or ""))
            for att in attachments
            if isinstance(att, Mapping) and att.get("path")
        }

        stripped_refs: list[str] = []
        paths_stripped = 0
        footnotes_cleaned = 0
        wide_tables_converted = 0
        working = raw

        # 1. Strip GFM footnotes when channel does not support them
        if not capability.supports_gfm_footnotes:
            working, footnotes_cleaned = OutboundSanitizer._clean_gfm_footnotes(working)

        # 2. Strip file:// links and local home privacy prefixes when supports_file_uri=False
        if not capability.supports_file_uri:
            def _repl_md_file_link(m: re.Match[str]) -> str:
                nonlocal paths_stripped
                paths_stripped += 1
                label = m.group(1).strip()
                target_raw = m.group(2).strip()
                norm_target = _normalize_path_key(target_raw)
                scrubbed = scrub_private_path_display(target_raw)
                if scrubbed and scrubbed not in stripped_refs:
                    stripped_refs.append(scrubbed)
                display = label or scrubbed or "文件"
                if norm_target and norm_target in attached_keys:
                    return f"`{display}`（见随附文件）"
                return f"`{display}`"

            working = _MD_FILE_LINK_RE.sub(_repl_md_file_link, working)

            def _repl_bare_file_uri(m: re.Match[str]) -> str:
                nonlocal paths_stripped
                paths_stripped += 1
                target_raw = m.group(1).strip()
                norm_target = _normalize_path_key(target_raw)
                scrubbed = scrub_private_path_display(target_raw)
                if scrubbed and scrubbed not in stripped_refs:
                    stripped_refs.append(scrubbed)
                if norm_target and norm_target in attached_keys:
                    return f"`{scrubbed}`（见随附文件）"
                return f"`{scrubbed}`"

            working = _BARE_FILE_URI_RE.sub(_repl_bare_file_uri, working)

            working, extra_scrubs = _scrub_private_prefixes_in_text(working)
            paths_stripped += extra_scrubs

        # 3. Convert wide/long Markdown tables when supports_wide_markdown_table=False
        if not capability.supports_wide_markdown_table and capability.max_native_table_cols > 0:
            working, wide_tables_converted = _convert_wide_tables(
                working,
                max_cols=capability.max_native_table_cols,
                max_rows=capability.max_native_table_rows,
            )

        # Clean excessive blank lines created by footnote removal
        working = re.sub(r"\n{3,}", "\n\n", working).strip()

        return SanitizeResult(
            text=working,
            stripped_references=tuple(stripped_refs),
            wide_tables_converted=wide_tables_converted,
            footnotes_cleaned=footnotes_cleaned,
            paths_stripped=paths_stripped,
        )

    @staticmethod
    def _clean_gfm_footnotes(text: str) -> tuple[str, int]:
        lines = text.splitlines()
        body_lines: list[str] = []
        http_sources: list[str] = []
        cleaned = 0
        in_code_fence = False

        for line in lines:
            if line.strip().startswith("```"):
                in_code_fence = not in_code_fence
                body_lines.append(line)
                continue
            if not in_code_fence:
                m = _FOOTNOTE_DEF_RE.match(line.strip())
                if m:
                    cleaned += 1
                    defn = m.group(2).strip()
                    link_m = _MD_HTTP_LINK_RE.search(defn)
                    if link_m:
                        item = f"- [{link_m.group(1).strip()}]({link_m.group(2).strip()})"
                        if item not in http_sources:
                            http_sources.append(item)
                    continue
            body_lines.append(line)

        rebuilt = "\n".join(body_lines)
        # Remove inline [^N] markers outside code fences
        out_parts: list[str] = []
        in_fence = False
        for line in rebuilt.splitlines():
            if line.strip().startswith("```"):
                in_fence = not in_fence
                out_parts.append(line)
                continue
            if not in_fence:
                new_line, n_sub = _FOOTNOTE_REF_RE.subn("", line)
                cleaned += n_sub
                out_parts.append(new_line)
            else:
                out_parts.append(line)

        result = "\n".join(out_parts).strip()
        if http_sources:
            result = f"{result}\n\n**参考来源**\n" + "\n".join(http_sources)
        return result, cleaned


def has_markdown_structure(text: str) -> bool:
    """Return True if text contains Markdown structural syntax (Tier 0 exclusion)."""
    return any(pat.search(text) for pat in _MD_STRUCTURE_PATTERNS)


def _truncate_title(title: str, max_chars: int) -> str:
    clean = re.sub(r"[#*_`]+", "", title).strip()
    if len(clean) <= max_chars:
        return clean
    return clean[: max(1, max_chars - 1)] + "…"


def _extract_leading_h1(text: str) -> tuple[str, str]:
    """If the first non-empty line is an H1 (``# Title``), extract it and return remaining body."""
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if not line.strip():
            continue
        m = re.match(r"^#\s+(.+?)\s*$", line.strip())
        if m:
            title = m.group(1).strip()
            rest = "\n".join(lines[:idx] + lines[idx + 1 :]).strip()
            return title, rest
        break
    return "", text


def _extract_collapsible_sections(
    text: str,
    *,
    capability: ChannelRenderingCapabilitySpec,
    stripped_references: Sequence[str] = (),
) -> tuple[str, list[dict[str, Any]]]:
    """Extract auto-collapsible sections per C2 rules (detail/appendix, >20-line code, >1000-char secondary sections)."""
    sections: list[dict[str, Any]] = []
    max_title = max(4, capability.collapsible_title_max_chars)
    body = text

    # 1. Extract fenced code blocks exceeding collapsible_code_min_lines
    code_re = re.compile(r"(```[^\n]*\n[\s\S]*?```)", re.MULTILINE)
    code_idx = 0

    def _collapse_long_code(m: re.Match[str]) -> str:
        nonlocal code_idx
        block = m.group(1)
        inner_lines = block.splitlines()
        # Preserve ```mermaid blocks intact for feishu_send_message v4.1.0 image/visual rendering
        if inner_lines and _MERMAID_FENCE_OPEN_RE.match(inner_lines[0].strip()):
            return block
        # Exclude opening and closing fence lines
        code_line_count = max(0, len(inner_lines) - 2)
        if code_line_count > capability.collapsible_code_min_lines:
            code_idx += 1
            title = _truncate_title(f"展开代码片段{code_idx}", max_title)
            sections.append(
                {
                    "title": title,
                    "content": block,
                    "expanded": False,
                }
            )
            return f"（代码片段共 {code_line_count} 行，已收纳至下方折叠区）"
        return block

    body = code_re.sub(_collapse_long_code, body)

    # 2. Split by H2/H3 sections for detail/appendix keywords or >1000-char secondary sections
    heading_re = re.compile(r"(?m)^(#{2,3}\s+.+)$")
    parts = heading_re.split(body)
    if len(parts) >= 3:
        rebuilt_parts: list[str] = [parts[0]]
        sec_pairs = [(parts[i], parts[i + 1]) for i in range(1, len(parts) - 1, 2)]
        total_len = len(body)
        for sec_idx, (heading_line, sec_content) in enumerate(sec_pairs):
            heading_text = re.sub(r"^#{2,3}\s+", "", heading_line).strip()
            is_detail_section = any(kw in heading_text for kw in _COLLAPSIBLE_HEADING_KEYWORDS)
            has_mermaid = bool(_MERMAID_FENCE_SEARCH_RE.search(sec_content))
            is_secondary_long = (
                total_len > capability.collapsible_min_chars
                and sec_idx >= 1
                and not has_mermaid
            )
            if (is_detail_section or is_secondary_long) and sec_content.strip():
                sections.append(
                    {
                        "title": _truncate_title(heading_text or "展开查看细节", max_title),
                        "content": sec_content.strip(),
                        "expanded": False,
                    }
                )
            else:
                rebuilt_parts.append(heading_line)
                rebuilt_parts.append(sec_content)
        body = "".join(rebuilt_parts).strip()

    # 3. Collect privacy-scrubbed local reference filenames into a collapsible section
    if stripped_references:
        ref_lines = "\n".join(f"- `{ref}`" for ref in stripped_references)
        sections.append(
            {
                "title": _truncate_title("本机参考档案", max_title),
                "content": ref_lines,
                "expanded": False,
            }
        )

    return body, sections


def _build_overflow_summary(text: str, *, max_chars: int = 600) -> str:
    """Build a crisp <= max_chars summary (lead conclusion + up to 5 bullet points)."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ""

    lead = ""
    bullets: list[str] = []
    in_code_fence = False
    for ln in lines:
        if ln.startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            continue
        if re.match(r"^#{1,6}\s+", ln):
            if not lead:
                lead = re.sub(r"^#{1,6}\s+", "", ln).strip()
            continue
        if re.match(r"^(?:[-*+]|\d+\.)\s+", ln):
            cleaned_bullet = re.sub(r"^(?:[-*+]|\d+\.)\s+", "", ln).strip()
            if cleaned_bullet and len(bullets) < 5:
                bullets.append(f"- {cleaned_bullet}")
            continue
        if not lead:
            lead = ln
        elif len(bullets) < 5 and len(ln) <= 140:
            bullets.append(f"- {ln}")

    pieces: list[str] = []
    if lead:
        pieces.append(lead)
    if bullets:
        pieces.append("\n".join(bullets))
    summary = "\n\n".join(pieces).strip() or text[:max_chars].strip()
    if len(summary) > max_chars:
        summary = summary[: max(1, max_chars - 1)].rstrip() + "…"
    return summary


def _safe_slug(title: str) -> str:
    base = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", (title or "").strip()).strip("-")
    if not base:
        base = "report"
    return base[:40]


def export_markdown_to_pdf(markdown_text: str, output_pdf_path: Path) -> bool:
    """Best-effort zero-config local Markdown -> PDF exporter (C3).

    Tries ``weasyprint``, ``pandoc``, or headless Chromium/Chrome in order.
    Returns ``True`` iff ``output_pdf_path`` was successfully generated and non-empty.
    """
    html_body = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<style>"
        "body{font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Noto Sans CJK SC',sans-serif;"
        "line-height:1.65;color:#1f2329;max-width:780px;margin:32px auto;padding:0 20px;font-size:13px;}"
        "pre{background:#f5f6f7;padding:12px;border-radius:6px;white-space:pre-wrap;word-break:break-word;}"
        "</style></head><body>"
        f"<pre>{html.escape(markdown_text)}</pre>"
        "</body></html>"
    )

    # 1. Try weasyprint Python package if installed
    try:
        import weasyprint  # type: ignore[import-not-found]

        weasyprint.HTML(string=html_body).write_pdf(str(output_pdf_path))
        if output_pdf_path.is_file() and output_pdf_path.stat().st_size > 0:
            return True
    except Exception:
        pass

    # 2. Try pandoc if installed
    pandoc_bin = shutil.which("pandoc")
    if pandoc_bin:
        md_tmp = output_pdf_path.with_suffix(".src.md")
        try:
            md_tmp.write_text(markdown_text, encoding="utf-8")
            proc = subprocess.run(
                [pandoc_bin, str(md_tmp), "-o", str(output_pdf_path)],
                capture_output=True,
                timeout=20,
                check=False,
            )
            if proc.returncode == 0 and output_pdf_path.is_file() and output_pdf_path.stat().st_size > 0:
                return True
        except Exception:
            pass
        finally:
            with contextlib.suppress(OSError):
                md_tmp.unlink()

    # 3. Try headless Chrome/Chromium if installed
    chrome_candidates = [
        shutil.which("google-chrome"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    chrome_bin = next((c for c in chrome_candidates if c and Path(c).is_file()), None)
    if chrome_bin:
        html_tmp = output_pdf_path.with_suffix(".src.html")
        try:
            html_tmp.write_text(html_body, encoding="utf-8")
            proc = subprocess.run(
                [
                    chrome_bin,
                    "--headless",
                    "--disable-gpu",
                    "--no-sandbox",
                    f"--print-to-pdf={output_pdf_path}",
                    html_tmp.as_uri(),
                ],
                capture_output=True,
                timeout=20,
                check=False,
            )
            if proc.returncode == 0 and output_pdf_path.is_file() and output_pdf_path.stat().st_size > 0:
                return True
        except Exception:
            pass
        finally:
            with contextlib.suppress(OSError):
                html_tmp.unlink()

    return False


def _default_pinned_doc_writer(
    *,
    channel: str,  # noqa: ARG001
    chat_id: str,
    title: str,
    markdown_content: str,
    summary: str = "",
    secret_profile: str | None = None,
) -> dict[str, Any]:
    """Append overflow content to the group's fixed Feishu cloud doc via ``feishu_group_doc``."""
    from frago.recipes.runner import RecipeRunner

    runner = RecipeRunner()
    params: dict[str, Any] = {
        "mode": "append",
        "chat_id": chat_id,
        "chapter_title": title,
        "content": markdown_content,
        "auto_ensure": True,
    }
    if summary:
        params["summary"] = summary[:160]
    res = runner.run("feishu_group_doc", params=params, secret_profile=secret_profile)
    data = res.get("data") if isinstance(res, dict) and isinstance(res.get("data"), dict) else res
    if not isinstance(data, dict):
        raise RuntimeError("feishu_group_doc returned unexpected payload")
    if data.get("doc_available") is False or data.get("degrade_required") is True:
        code = data.get("error_code") or "permission_denied"
        scopes = data.get("missing_scopes") or []
        raise RuntimeError(f"feishu_group_doc unavailable (code={code}, missing_scopes={scopes})")
    doc_url = str(data.get("doc_url") or data.get("url") or "").strip()
    if not doc_url:
        raise RuntimeError(str(data.get("error") or "feishu_group_doc missing doc_url"))
    return {"doc_url": doc_url, "doc_token": str(data.get("doc_token") or "")}


@dataclass
class OutboundFormatPlan:
    """Compiled outbound delivery plan produced by ``OverflowRouter``."""

    reply_params: dict[str, Any]
    attachments: list[dict[str, Any]]
    requested_format: str
    overflow_mode: str = "none"  # none | attachment | pinned_doc
    overflow_attachment_format: str | None = None  # pdf | md | None
    degraded: bool = False
    degrade_reason: str | None = None
    staging_dirs: list[Path] = field(default_factory=list)
    sanitize_result: SanitizeResult = field(default_factory=lambda: SanitizeResult(text=""))

    def cleanup_staging(self) -> None:
        """Delete all private 0700 overflow staging directories."""
        for sdir in self.staging_dirs:
            shutil.rmtree(sdir, ignore_errors=True)
        self.staging_dirs.clear()


class OverflowRouter:
    """Three-tier channel rendering & overflow router governed by ontology policy."""

    @staticmethod
    def _estimate_card_bytes(
        text: str,
        *,
        card_title: str = "",
        collapsible_sections: Sequence[Mapping[str, Any]] = (),
        action_links: Sequence[Mapping[str, Any]] = (),
    ) -> int:
        overhead = 600
        size = len(text.encode("utf-8")) + len(card_title.encode("utf-8")) + overhead
        for sec in collapsible_sections:
            size += len(str(sec.get("title") or "").encode("utf-8"))
            size += len(str(sec.get("content") or "").encode("utf-8"))
            size += 180
        for link in action_links:
            size += len(str(link.get("label") or "").encode("utf-8"))
            size += len(str(link.get("url") or "").encode("utf-8"))
            size += 160
        return size

    @staticmethod
    def _stage_overflow_attachment(
        full_markdown: str,
        *,
        title: str,
        pdf_exporter: Callable[[str, Path], bool] | None = None,
        staging_root: Path | None = None,
    ) -> tuple[dict[str, Any], Path, str]:
        """Write overflow content to a private 0700 staging dir; PDF first, .md fallback (C3/C5)."""
        root = staging_root if staging_root is not None else outbox_staging_root()
        root.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(root, 0o700)

        run_staging = root / f"overflow-{uuid.uuid4().hex[:12]}"
        run_staging.mkdir(mode=0o700, parents=True, exist_ok=False)
        with contextlib.suppress(OSError):
            os.chmod(run_staging, 0o700)

        date_tag = datetime.now().strftime("%Y%m%d")
        slug = _safe_slug(title)
        exporter = pdf_exporter if pdf_exporter is not None else export_markdown_to_pdf

        pdf_path = (run_staging / f"{date_tag}-{slug}.pdf").resolve()
        pdf_ok = False
        try:
            pdf_ok = bool(exporter(full_markdown, pdf_path)) and pdf_path.is_file() and pdf_path.stat().st_size > 0
        except Exception as exc:
            logger.debug("PDF export unavailable/failed, falling back to .md: %s", exc)
            pdf_ok = False

        if pdf_ok:
            return (
                {"kind": "file", "path": str(pdf_path), "_generated_overflow": True},
                run_staging,
                "pdf",
            )

        with contextlib.suppress(OSError):
            if pdf_path.exists():
                pdf_path.unlink()

        md_path = (run_staging / f"{date_tag}-{slug}.md").resolve()
        md_path.write_text(full_markdown, encoding="utf-8")
        return (
            {"kind": "file", "path": str(md_path), "_generated_overflow": True},
            run_staging,
            "md",
        )

    @classmethod
    def route(
        cls,
        *,
        channel: str,
        text: str,
        attachments: Sequence[Mapping[str, Any]] = (),
        decision_card: Mapping[str, Any] | None = None,
        reply_context: Mapping[str, Any] | None = None,
        card_title: str = "",
        card_theme: str = "",
        action_links: Sequence[Mapping[str, Any]] = (),
        collapsible_sections: Sequence[Mapping[str, Any]] = (),
        reply_to_message_id: str = "",
        is_fallback_session: bool = False,
        policy_bundle: ChannelPolicyBundle | None = None,
        pinned_doc_writer: Callable[..., dict[str, Any]] | None = None,
        pdf_exporter: Callable[[str, Path], bool] | None = None,
        config_path: Path | None = None,
        staging_root: Path | None = None,
    ) -> OutboundFormatPlan:
        bundle = policy_bundle if policy_bundle is not None else get_channel_policy(channel)
        cap = bundle.capability

        # SEC-E01: fallback session NEVER carries business attachments
        att_list: list[dict[str, Any]] = (
            []
            if is_fallback_session
            else [dict(a) for a in attachments if isinstance(a, Mapping)]
        )

        # Stage 2: Outbound content sanitization (pure string transform)
        san = OutboundSanitizer.sanitize(text, cap, att_list)
        clean_text = san.text

        # Non-card channels (e.g., generic plain-text channels): return sanitized plain text
        if not cap.supports_card_v2:
            params: dict[str, Any] = {"text": clean_text}
            if decision_card is not None:
                params["decision_card"] = dict(decision_card)
            return OutboundFormatPlan(
                reply_params=params,
                attachments=att_list,
                requested_format="decision_card" if decision_card else "plain_text",
                overflow_mode="none",
                sanitize_result=san,
            )

        # Scenario A: Decision card passthrough (with sanitized intro text)
        if decision_card is not None:
            params = {
                "text": clean_text,
                "decision_card": dict(decision_card),
                "clean_local_paths": False,
            }
            if reply_to_message_id:
                params["reply_to_message_id"] = reply_to_message_id
            return OutboundFormatPlan(
                reply_params=params,
                attachments=att_list,
                requested_format="decision_card",
                overflow_mode="none",
                sanitize_result=san,
            )

        links_list = [dict(x) for x in action_links]
        extra_collapsible = [dict(x) for x in collapsible_sections]
        has_images = any(str(a.get("kind") or "") == "image" for a in att_list)

        # Scenario B: Tier 0 — Lightweight plain text (ALL 4 C2 conditions must hold)
        non_empty_lines = [ln for ln in clean_text.splitlines() if ln.strip()]
        is_tier0_plain = (
            len(clean_text) <= cap.short_text_max_chars
            and len(non_empty_lines) <= cap.short_text_max_lines
            and not has_markdown_structure(clean_text)
            and not card_title.strip()
            and not has_images
            and not links_list
            and not extra_collapsible
        )
        if is_tier0_plain:
            params = {
                "text": clean_text,
                "render_mode": "text",
                "clean_local_paths": False,
            }
            if reply_to_message_id:
                params["reply_to_message_id"] = reply_to_message_id
            return OutboundFormatPlan(
                reply_params=params,
                attachments=att_list,
                requested_format="plain_text",
                overflow_mode="none",
                sanitize_result=san,
            )

        # Extract leading H1 title (header restraint: only explicit card_title or leading # H1 gets header)
        effective_title = card_title.strip()
        working_body = clean_text
        if not effective_title:
            h1_title, body_without_h1 = _extract_leading_h1(clean_text)
            if h1_title:
                effective_title = h1_title
                working_body = body_without_h1 or clean_text

        effective_theme = ""
        if effective_title:
            candidate_theme = (card_theme or cap.default_card_theme or "wathet").strip().lower()
            effective_theme = (
                candidate_theme
                if candidate_theme in cap.allowed_card_themes
                else cap.default_card_theme
            )

        # Auto-collapsible extraction for Tier 1
        card_body, auto_collapsible = _extract_collapsible_sections(
            working_body,
            capability=cap,
            stripped_references=san.stripped_references,
        )
        all_collapsible = [*extra_collapsible, *auto_collapsible]

        estimated_bytes = cls._estimate_card_bytes(
            card_body,
            card_title=effective_title,
            collapsible_sections=all_collapsible,
            action_links=links_list,
        )

        # Scenario D: Tier 2 — Overflow (> 1,800 chars or > 26 KB)
        is_overflow = (
            len(clean_text) > cap.comfortable_read_chars
            or estimated_bytes > cap.card_overflow_bytes
        )
        if is_overflow:
            summary = _build_overflow_summary(
                working_body,
                max_chars=cap.overflow_summary_max_chars,
            )
            doc_title = effective_title or "完整回复档案"
            staging_dirs: list[Path] = []
            overflow_mode = "none"
            overflow_att_fmt: str | None = None
            degraded = False
            degrade_reason: str | None = None

            # SEC-E01: fallback session NEVER writes group docs or attaches files
            if not is_fallback_session:
                chat_id = str((reply_context or {}).get("chat_id") or "").strip()
                pinned_binding = resolve_pinned_doc_binding(
                    channel,
                    chat_id,
                    config_path=config_path,
                )
                doc_attempted = False
                if pinned_binding is not None or (
                    pinned_doc_writer is not None and chat_id
                ):
                    doc_attempted = True
                    writer = (
                        pinned_doc_writer
                        if pinned_doc_writer is not None
                        else _default_pinned_doc_writer
                    )
                    try:
                        secret_profile = (
                            (reply_context or {}).get("secret_profile")
                            or (pinned_binding or {}).get("secret_profile")
                        )
                        doc_res = writer(
                            channel=channel,
                            chat_id=chat_id,
                            title=doc_title,
                            markdown_content=clean_text,
                            secret_profile=secret_profile,
                        )
                        doc_url = str(doc_res.get("doc_url") or "").strip()
                        if not doc_url:
                            raise RuntimeError("pinned doc writer returned empty doc_url")
                        links_list.append(
                            {
                                "label": "打开本群固定云文档",
                                "url": doc_url,
                                "type": "primary",
                            }
                        )
                        summary = (
                            f"{summary}\n\n"
                            f"完整内容共 {len(clean_text)} 字，已写入本群固定云文档。"
                        )
                        overflow_mode = "pinned_doc"
                    except Exception as exc:
                        degraded = True
                        degrade_reason = f"pinned_doc_failed:{exc}"
                        logger.warning(
                            "Overflow pinned_doc write failed (channel=%s, chat_id=%s); "
                            "falling back to C3 PDF-first attachment: %s",
                            channel,
                            chat_id,
                            exc,
                        )

                if overflow_mode != "pinned_doc":
                    att_item, sdir, att_fmt = cls._stage_overflow_attachment(
                        clean_text,
                        title=doc_title,
                        pdf_exporter=pdf_exporter,
                        staging_root=staging_root,
                    )
                    att_list.append(att_item)
                    staging_dirs.append(sdir)
                    overflow_mode = "attachment"
                    overflow_att_fmt = att_fmt
                    fmt_label = "PDF 文档" if att_fmt == "pdf" else "Markdown 文件"
                    note = f"完整版共 {len(clean_text)} 字，已作为 {fmt_label}附件紧随发送。"
                    if doc_attempted and degrade_reason:
                        note += "（本群云文档暂不可用，已自动回落附件交付）"
                    summary = f"{summary}\n\n{note}"
            else:
                summary = f"{summary}\n\n（兜底会话受安全边界限制，已输出精炼摘要）"

            params = {
                "text": summary,
                "render_mode": "card",
                "clean_local_paths": False,
            }
            if effective_title:
                params["card_title"] = effective_title
                params["card_theme"] = effective_theme or cap.default_card_theme
            if links_list:
                params["action_links"] = links_list
            if reply_to_message_id:
                params["reply_to_message_id"] = reply_to_message_id

            return OutboundFormatPlan(
                reply_params=params,
                attachments=att_list,
                requested_format="card_v2",
                overflow_mode=overflow_mode,
                overflow_attachment_format=overflow_att_fmt,
                degraded=degraded,
                degrade_reason=degrade_reason,
                staging_dirs=staging_dirs,
                sanitize_result=san,
            )

        # Scenario C: Tier 1 — Card JSON 2.0 Reading Card
        params = {
            "text": card_body or clean_text,
            "render_mode": "card",
            "clean_local_paths": False,
        }
        if effective_title:
            params["card_title"] = effective_title
            params["card_theme"] = effective_theme or cap.default_card_theme
        if links_list:
            params["action_links"] = links_list
        if all_collapsible:
            params["collapsible_sections"] = all_collapsible
        if reply_to_message_id:
            params["reply_to_message_id"] = reply_to_message_id

        return OutboundFormatPlan(
            reply_params=params,
            attachments=att_list,
            requested_format="card_v2",
            overflow_mode="none",
            sanitize_result=san,
        )


def format_outbound_reply(
    *,
    channel: str,
    text: str,
    attachments: Sequence[Mapping[str, Any]] = (),
    decision_card: Mapping[str, Any] | None = None,
    reply_context: Mapping[str, Any] | None = None,
    reply_to_message_id: str = "",
    is_fallback_session: bool = False,
    pinned_doc_writer: Callable[..., dict[str, Any]] | None = None,
    pdf_exporter: Callable[[str, Path], bool] | None = None,
    config_path: Path | None = None,
    staging_root: Path | None = None,
) -> OutboundFormatPlan:
    """Convenience entry point for ``delivery.py``."""
    return OverflowRouter.route(
        channel=channel,
        text=text,
        attachments=attachments,
        decision_card=decision_card,
        reply_context=reply_context,
        reply_to_message_id=reply_to_message_id,
        is_fallback_session=is_fallback_session,
        pinned_doc_writer=pinned_doc_writer,
        pdf_exporter=pdf_exporter,
        config_path=config_path,
        staging_root=staging_root,
    )
