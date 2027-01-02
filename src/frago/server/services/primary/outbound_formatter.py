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
     minimalist card; auto-collapses ONLY whitelisted detail/appendix headings (non-Mermaid),
     >20-line non-Mermaid code blocks, privacy-scrubbed local reference lists, and explicit
     ``collapsible_sections`` — never folds ordinary business sections by position/length,
     and enforces horizontal-rule closure, trailing human-interaction stripping, and empty-panel
     protection (PM-RELEASE-20261227-FEISHU-COLLAPSE-FIX).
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

from frago.channels.feishu_at import (
    compile_feishu_at_tags,
    feishu_visual_text_len,
    protect_feishu_at_tags,
    restore_feishu_at_tags,
)
from frago.recipes.attachment_security import outbox_staging_root
from frago.server.services.channel_policy import (
    DEFAULT_COLLAPSIBLE_DETAIL_HEADING_KEYWORDS,
    DEFAULT_TRAILING_INTERACTIVE_CUE_PHRASES,
    ChannelDeliveryFormatPolicySpec,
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

# Detail / appendix headings that auto-collapse per revised C2 (authoritatively mirrored from ontology)
_COLLAPSIBLE_HEADING_KEYWORDS = DEFAULT_COLLAPSIBLE_DETAIL_HEADING_KEYWORDS

# Horizontal rule & trailing human-interaction guard patterns (PM-RELEASE-20261227-FEISHU-COLLAPSE-FIX)
_HR_LINE_RE = re.compile(r"^\s*(?:---+|\*\*\*+|___+)\s*$")
_SECTION_HEADING_RE = re.compile(r"^\s*(#{2,3})\s+(.+?)\s*$")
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
_KV_BOOL_LINE_RE = re.compile(r"^\s*[\w\u4e00-\u9fff.\-]+\s*[:=：]\s*(?:true|false|yes|no|0|1|on|off)\s*$", re.IGNORECASE)
_URL_STRIP_RE = re.compile(r"https?://\S+")
_INLINE_CODE_STRIP_RE = re.compile(r"`[^`\n]+`")
_FENCED_CODE_STRIP_RE = re.compile(r"```[^\n]*\n[\s\S]*?```")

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


def _is_detail_collapsible_heading(
    heading_text: str, keywords: Sequence[str] = _COLLAPSIBLE_HEADING_KEYWORDS
) -> bool:
    """Return True iff heading text matches the ontology-unified detail/appendix whitelist."""
    low = heading_text.strip().lower()
    if not low:
        return False
    return any(str(kw).lower() in low for kw in keywords if kw)


def _split_sections_code_aware(text: str) -> tuple[str, list[tuple[str, str, str]]]:
    """Split text into leading intro + list of (heading_line, heading_text, section_body),
    ignoring any ``##`` / ``###`` lines inside fenced code blocks."""
    lead_lines: list[str] = []
    sections: list[tuple[str, str, str]] = []
    cur_heading_line: str | None = None
    cur_heading_text = ""
    cur_body_lines: list[str] = []
    in_fence = False

    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            if cur_heading_line is None:
                lead_lines.append(line)
            else:
                cur_body_lines.append(line)
            continue
        if not in_fence:
            m = _SECTION_HEADING_RE.match(line)
            if m:
                if cur_heading_line is not None:
                    sections.append(
                        (cur_heading_line, cur_heading_text, "\n".join(cur_body_lines))
                    )
                cur_heading_line = line
                cur_heading_text = m.group(2).strip()
                cur_body_lines = []
                continue
        if cur_heading_line is None:
            lead_lines.append(line)
        else:
            cur_body_lines.append(line)

    if cur_heading_line is not None:
        sections.append((cur_heading_line, cur_heading_text, "\n".join(cur_body_lines)))

    return "\n".join(lead_lines), sections


def _split_on_horizontal_rule_code_aware(text: str) -> tuple[str, str, bool]:
    """Split section body on the first standalone horizontal rule outside fenced code blocks."""
    lines = text.splitlines()
    in_fence = False
    for idx, line in enumerate(lines):
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence and _HR_LINE_RE.match(line):
            before = "\n".join(lines[:idx]).strip()
            after = "\n".join(lines[idx + 1 :]).strip()
            return before, after, True
    return text.strip(), "", False


def _split_paragraphs_code_aware(text: str) -> list[str]:
    """Split text on blank lines while keeping fenced code blocks intact."""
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
    rem = _FENCED_CODE_STRIP_RE.sub("", s).strip()
    return rem == ""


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


def _is_interactive_prose(para: str, cue_phrases: Sequence[str]) -> bool:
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
    for phrase in cue_phrases:
        p = str(phrase or "").strip()
        if not p or p == "回复":
            continue
        if p.lower() in low:
            return True
    return False


def _strip_trailing_interactive_paragraphs(
    section_body: str, cue_phrases: Sequence[str]
) -> tuple[str, str]:
    """Strip trailing human-facing question / decision option / CTA paragraphs from a tail collapsible section."""
    paragraphs = _split_paragraphs_code_aware(section_body)
    if not paragraphs:
        return "", ""

    cut = len(paragraphs)
    while cut > 0:
        para = paragraphs[cut - 1]
        if _is_pure_code_paragraph(para):
            break
        if _is_interactive_prose(para, cue_phrases) or _is_letter_option_list(para):
            cut -= 1
            continue
        if _is_numbered_list(para):
            if cut < len(paragraphs):
                cut -= 1
                continue
            if cut >= 2 and _is_interactive_prose(paragraphs[cut - 2], cue_phrases):
                cut -= 2
                continue
        break

    if cut == len(paragraphs):
        return section_body.strip(), ""
    fold_part = "\n\n".join(paragraphs[:cut]).strip()
    released_part = "\n\n".join(paragraphs[cut:]).strip()
    return fold_part, released_part


def _split_collapsible_body_and_released_tail(
    section_body: str,
    *,
    is_last_section: bool,
    format_policy: ChannelDeliveryFormatPolicySpec,
) -> tuple[str, str]:
    """Apply PM-RELEASE-20261227-FEISHU-COLLAPSE-FIX guardrails to a whitelisted detail section:
    1. Horizontal-rule natural closure outside code fences.
    2. Trailing human-interaction stripping when no horizontal rule is present at document tail.
    """
    if not format_policy.trailing_interaction_guard_enabled:
        return section_body.strip(), ""

    if format_policy.trailing_close_on_horizontal_rule:
        before_hr, after_hr, has_hr = _split_on_horizontal_rule_code_aware(section_body)
        if has_hr:
            return before_hr, after_hr

    if is_last_section and format_policy.trailing_strip_interactive_paragraphs:
        return _strip_trailing_interactive_paragraphs(
            section_body,
            format_policy.trailing_interactive_cue_phrases
            or DEFAULT_TRAILING_INTERACTIVE_CUE_PHRASES,
        )

    return section_body.strip(), ""


def _extract_collapsible_sections(
    text: str,
    *,
    capability: ChannelRenderingCapabilitySpec,
    format_policy: ChannelDeliveryFormatPolicySpec | None = None,
    stripped_references: Sequence[str] = (),
) -> tuple[str, list[dict[str, Any]]]:
    """Extract auto-collapsible sections per revised C2 rules (PM-RELEASE-20261227-FEISHU-COLLAPSE-FIX).

    Allowed automatic triggers ONLY:
    1. Non-Mermaid fenced code blocks exceeding ``capability.collapsible_code_min_lines`` (>20 lines).
    2. Whitelisted detail/appendix headings (case-insensitive, non-Mermaid) with horizontal-rule
       closure, trailing human-interaction stripping, and empty-panel protection.
    3. Privacy-scrubbed local reference filename list.
    (Ordinary business sections are NEVER folded by position or document length.)
    """
    policy = (
        format_policy
        if format_policy is not None
        else get_channel_policy(capability.channel_family).format_policy
    )
    sections: list[dict[str, Any]] = []
    max_title = max(4, capability.collapsible_title_max_chars)
    body = text

    # 1. Extract fenced code blocks exceeding collapsible_code_min_lines (non-Mermaid only)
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
        if capability.collapsible_code_min_lines > 0 and code_line_count > capability.collapsible_code_min_lines:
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

    # 2. Split by H2/H3 sections (code-fence aware); fold ONLY whitelisted non-Mermaid detail headings
    lead_text, parsed_sections = _split_sections_code_aware(body)
    if parsed_sections:
        rebuilt_chunks: list[str] = []
        if lead_text.strip():
            rebuilt_chunks.append(lead_text.strip())
        keywords = policy.collapsible_detail_heading_keywords or _COLLAPSIBLE_HEADING_KEYWORDS
        last_idx = len(parsed_sections) - 1

        for sec_idx, (heading_line, heading_text, sec_content) in enumerate(parsed_sections):
            is_detail_section = _is_detail_collapsible_heading(heading_text, keywords)
            has_mermaid = policy.collapsible_exclude_mermaid and bool(
                _MERMAID_FENCE_SEARCH_RE.search(sec_content)
            )
            if is_detail_section and not has_mermaid and sec_content.strip():
                fold_body, released_tail = _split_collapsible_body_and_released_tail(
                    sec_content,
                    is_last_section=(sec_idx == last_idx),
                    format_policy=policy,
                )
                if fold_body or not policy.trailing_drop_empty_panel:
                    if fold_body:
                        sections.append(
                            {
                                "title": _truncate_title(
                                    heading_text or "展开查看细节", max_title
                                ),
                                "content": fold_body,
                                "expanded": False,
                            }
                        )
                if released_tail:
                    rebuilt_chunks.append(released_tail)
            else:
                sec_block = (
                    f"{heading_line}\n{sec_content}".strip()
                    if sec_content.strip()
                    else heading_line.strip()
                )
                rebuilt_chunks.append(sec_block)

        body = "\n\n".join(rebuilt_chunks).strip()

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
    reply_style: str = "card"  # card | chat
    bubble_segments: list[dict[str, Any]] = field(default_factory=list)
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


_CHAT_LONG_CODE_MIN_LINES = 6
_CHAT_LONG_CODE_MIN_CHARS = 120
_CHAT_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;])\s*")
_CHAT_HEADING_PREFIX_RE = re.compile(r"(?m)^\s*#{1,6}\s+")


def _strip_heading_hashes_for_chat_text(text: str) -> str:
    """Clean raw Markdown heading prefixes for natural plain-text chat bubbles."""
    cleaned = _CHAT_HEADING_PREFIX_RE.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _parse_chat_blocks(text: str) -> list[tuple[str, str]]:
    """Split text into ordered atomic blocks: ``('prose' | 'table' | 'mermaid' | 'long_code', content)``.

    Compact Markdown tables, Mermaid fenced blocks, and long fenced code blocks are kept
    100% intact so chat-bubble segmentation never tears structured visuals apart.
    """
    lines = text.splitlines()
    n = len(lines)
    blocks: list[tuple[str, str]] = []
    prose_buf: list[str] = []
    i = 0

    def _flush_prose() -> None:
        chunk = "\n".join(prose_buf).strip()
        if chunk:
            blocks.append(("prose", chunk))
        prose_buf.clear()

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Fenced code block (Mermaid or long code preserved intact)
        if stripped.startswith("```"):
            is_mermaid = bool(_MERMAID_FENCE_OPEN_RE.match(stripped))
            j = i + 1
            while j < n and not lines[j].strip().startswith("```"):
                j += 1
            end_idx = j + 1 if j < n else n
            block_lines = lines[i:end_idx]
            block_text = "\n".join(block_lines)
            inner_line_count = max(0, len(block_lines) - 2)
            if is_mermaid:
                _flush_prose()
                blocks.append(("mermaid", block_text))
            elif (
                inner_line_count >= _CHAT_LONG_CODE_MIN_LINES
                or len(block_text) >= _CHAT_LONG_CODE_MIN_CHARS
            ):
                _flush_prose()
                blocks.append(("long_code", block_text))
            else:
                prose_buf.extend(block_lines)
            i = end_idx
            continue

        # Compact Markdown table (already narrowed by OutboundSanitizer)
        if i + 1 < n and "|" in line and _is_table_separator(lines[i + 1]):
            headers = _parse_table_row(line)
            sep_cols = _parse_table_row(lines[i + 1])
            if len(headers) >= 2 and len(headers) == len(sep_cols):
                j = i + 2
                while j < n and "|" in lines[j] and lines[j].strip():
                    row = _parse_table_row(lines[j])
                    if len(row) != len(headers):
                        break
                    j += 1
                _flush_prose()
                blocks.append(("table", "\n".join(lines[i:j]).strip()))
                i = j
                continue

        prose_buf.append(line)
        i += 1

    _flush_prose()
    return blocks


def _split_long_paragraph_by_sentences(para: str, max_chars: int) -> list[str]:
    """Deterministically split an oversized single paragraph along sentence boundaries.

    Protects native Feishu ``<at ...>...</at>`` tags as atomic tokens so sentence
    splitting never tears a mention tag in half or strands it as an empty chunk.
    """
    if feishu_visual_text_len(para) <= max_chars:
        return [para]
    protected, at_map = protect_feishu_at_tags(para)
    sentences = [s.strip() for s in _CHAT_SENTENCE_SPLIT_RE.split(protected) if s.strip()]
    if len(sentences) <= 1:
        # Try single newlines if no punctuation split worked
        sub_lines = [ln.strip() for ln in protected.splitlines() if ln.strip()]
        if len(sub_lines) <= 1:
            return [para]
        sentences = sub_lines

    out: list[str] = []
    buf = ""
    for sent in sentences:
        sep = "" if (not buf or buf[-1] in "。！？!?；;") else " "
        cand = f"{buf}{sep}{sent}" if buf else sent
        cand_vis = feishu_visual_text_len(restore_feishu_at_tags(cand, at_map))
        if buf and cand_vis > max_chars:
            out.append(restore_feishu_at_tags(buf.strip(), at_map))
            buf = sent
        else:
            buf = cand
    if buf.strip():
        out.append(restore_feishu_at_tags(buf.strip(), at_map))
    return out or [para]


def _split_prose_into_chat_bubbles(
    prose: str,
    *,
    min_chunks: int = 2,
    max_chunks: int = 4,
    target_max_chars: int = 240,
    short_single_max_chars: int = 120,
) -> list[str]:
    """Deterministically split prose into 1 (if short) or 2..4 natural chat bubbles."""
    cleaned = _strip_heading_hashes_for_chat_text(prose)
    if not cleaned:
        return []

    raw_paras = [p.strip() for p in re.split(r"\n\s*\n", cleaned) if p.strip()]
    if not raw_paras:
        return []

    # Short single-paragraph confirmations stay as 1 natural bubble (no artificial chopping)
    if len(raw_paras) == 1 and feishu_visual_text_len(cleaned) <= short_single_max_chars:
        return [cleaned]

    # Expand any oversized single paragraph along sentence boundaries
    units: list[str] = []
    for para in raw_paras:
        if feishu_visual_text_len(para) > target_max_chars:
            units.extend(_split_long_paragraph_by_sentences(para, target_max_chars))
        else:
            units.append(para)

    # Single medium paragraph with multiple sentences (> short_single_max_chars): encourage natural 2-way split
    if len(units) == 1 and feishu_visual_text_len(units[0]) > short_single_max_chars:
        half_target = max(80, feishu_visual_text_len(units[0]) // 2 + 20)
        units = _split_long_paragraph_by_sentences(units[0], half_target)

    if len(units) <= 1:
        return units

    cap_max = max(2, int(max_chunks))
    # First pass: gently pack tiny adjacent units while respecting target_max_chars and keeping >= min_chunks
    if len(units) > cap_max:
        # Balanced greedy partition into <= cap_max chunks
        total_len = sum(len(u) for u in units)
        ideal = max(target_max_chars, (total_len + cap_max - 1) // cap_max)
        chunks: list[str] = []
        cur = ""
        for idx, unit in enumerate(units):
            remaining_units = len(units) - idx
            remaining_slots = cap_max - len(chunks)
            if cur and remaining_slots > 1 and (len(cur) + 2 + len(unit) > ideal or remaining_units <= remaining_slots - 1):
                chunks.append(cur)
                cur = unit
            else:
                cur = f"{cur}\n\n{unit}" if cur else unit
        if cur:
            chunks.append(cur)
        # Guarantee strictly <= cap_max chunks by merging tail if needed
        while len(chunks) > cap_max:
            tail = chunks.pop()
            chunks[-1] = f"{chunks[-1]}\n\n{tail}"
        return chunks

    # When len(units) is already in [min_chunks, cap_max], keep each natural paragraph as its own bubble
    if len(units) >= min_chunks:
        return units
    return units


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
    def _route_chat_style(
        cls,
        *,
        channel: str,
        clean_text: str,
        san: SanitizeResult,
        att_list: list[dict[str, Any]],
        decision_card: Mapping[str, Any] | None,
        reply_context: Mapping[str, Any] | None,
        card_title: str,
        card_theme: str,
        action_links: list[dict[str, Any]],
        reply_to_message_id: str,
        is_fallback_session: bool,
        bundle: ChannelPolicyBundle,
        pinned_doc_writer: Callable[..., dict[str, Any]] | None,
        pdf_exporter: Callable[[str, Path], bool] | None,
        config_path: Path | None,
        staging_root: Path | None,
    ) -> OutboundFormatPlan:
        """Compile ``chat`` (对话气泡模式) plan: 2–4 natural bubbles, intact structured blocks,
        overflow preservation, attachments after last bubble, decision card anchored last."""
        cap = bundle.capability
        pol = bundle.format_policy
        has_images = any(str(a.get("kind") or "") == "image" for a in att_list)

        # Attachment-only delivery (e.g. body sent via frago reply, final_text empty)
        if not clean_text and decision_card is None and att_list:
            params: dict[str, Any] = {"text": "", "clean_local_paths": False}
            if reply_to_message_id:
                params["reply_to_message_id"] = reply_to_message_id
            return OutboundFormatPlan(
                reply_params=params,
                attachments=att_list,
                requested_format="image" if has_images else "file",
                reply_style="chat",
                bubble_segments=[],
                overflow_mode="none",
                sanitize_result=san,
            )

        # Decision card only (no leading text)
        if not clean_text and decision_card is not None:
            dc_params: dict[str, Any] = {
                "text": "",
                "decision_card": dict(decision_card),
                "clean_local_paths": False,
                "_is_decision_card_anchor": True,
            }
            if reply_to_message_id:
                dc_params["reply_to_message_id"] = reply_to_message_id
            return OutboundFormatPlan(
                reply_params={k: v for k, v in dc_params.items() if not k.startswith("_")},
                attachments=att_list,
                requested_format="decision_card",
                reply_style="chat",
                bubble_segments=[dc_params],
                overflow_mode="none",
                sanitize_result=san,
            )

        # Tier 2 Overflow preservation (> comfortable_read_chars or > card_overflow_bytes)
        est_bytes = cls._estimate_card_bytes(clean_text, card_title=card_title, action_links=action_links)
        is_overflow = (
            len(clean_text) > cap.comfortable_read_chars
            or est_bytes > cap.card_overflow_bytes
        )
        if is_overflow:
            effective_title = card_title.strip()
            working_body = clean_text
            if not effective_title:
                h1_title, body_without_h1 = _extract_leading_h1(clean_text)
                if h1_title:
                    effective_title = h1_title
                    working_body = body_without_h1 or clean_text

            summary = _build_overflow_summary(
                working_body, max_chars=cap.overflow_summary_max_chars
            )
            doc_title = effective_title or "完整回复档案"
            staging_dirs: list[Path] = []
            overflow_mode = "none"
            overflow_att_fmt: str | None = None
            degraded = False
            degrade_reason: str | None = None
            links = list(action_links)

            if not is_fallback_session:
                chat_id = str((reply_context or {}).get("chat_id") or "").strip()
                pinned_binding = resolve_pinned_doc_binding(
                    channel, chat_id, config_path=config_path
                )
                doc_attempted = False
                if pinned_binding is not None or (pinned_doc_writer is not None and chat_id):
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
                        links.append(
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
                            "Chat overflow pinned_doc write failed (channel=%s, chat_id=%s); "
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

            segments: list[dict[str, Any]] = []
            if overflow_mode == "pinned_doc" and links:
                card_summary = compile_feishu_at_tags(summary, "card_v2")
                card_seg: dict[str, Any] = {
                    "text": card_summary,
                    "render_mode": "card",
                    "action_links": links,
                    "clean_local_paths": False,
                }
                if effective_title:
                    card_seg["card_title"] = effective_title
                    card_seg["card_theme"] = (card_theme or cap.default_card_theme or "wathet").strip().lower()
                if reply_to_message_id:
                    card_seg["reply_to_message_id"] = reply_to_message_id
                segments.append(card_seg)
                primary_params = dict(card_seg)
                req_fmt = "card_v2"
            else:
                sum_bubbles = _split_prose_into_chat_bubbles(
                    summary,
                    min_chunks=pol.chat_bubble_min_chunks,
                    max_chunks=pol.chat_bubble_max_chunks,
                    target_max_chars=pol.chat_bubble_target_max_chars,
                    short_single_max_chars=cap.short_text_max_chars,
                )
                for idx, chunk in enumerate(sum_bubbles):
                    seg: dict[str, Any] = {
                        "text": compile_feishu_at_tags(chunk, "plain_text"),
                        "render_mode": "text",
                        "clean_local_paths": False,
                    }
                    if idx == 0 and reply_to_message_id:
                        seg["reply_to_message_id"] = reply_to_message_id
                    segments.append(seg)
                primary_params = {
                    "text": compile_feishu_at_tags(summary, "plain_text"),
                    "render_mode": "text",
                    "clean_local_paths": False,
                }
                req_fmt = "plain_text"

            if decision_card is not None:
                segments.append(
                    {
                        "text": "",
                        "decision_card": dict(decision_card),
                        "clean_local_paths": False,
                        "_is_decision_card_anchor": True,
                    }
                )
                req_fmt = "decision_card"

            return OutboundFormatPlan(
                reply_params=primary_params,
                attachments=att_list,
                requested_format=req_fmt,
                reply_style="chat",
                bubble_segments=segments,
                overflow_mode=overflow_mode,
                overflow_attachment_format=overflow_att_fmt,
                degraded=degraded,
                degrade_reason=degrade_reason,
                staging_dirs=staging_dirs,
                sanitize_result=san,
            )

        # Standard chat mode: parse atomic blocks -> preserve table/mermaid/long_code as intact cards,
        # split prose deterministically into 2-4 short text bubbles, anchor decision_card LAST.
        blocks = _parse_chat_blocks(clean_text)
        segments = []
        prose_block_count = sum(1 for k, _ in blocks if k == "prose")
        has_structured = any(k != "prose" for k, _ in blocks)

        for kind, content in blocks:
            if kind == "prose":
                # Keep surrounding prose chunks concise when structured cards are interleaved
                max_for_group = (
                    pol.chat_bubble_max_chunks
                    if not has_structured
                    else max(2, pol.chat_bubble_max_chunks - min(2, prose_block_count - 1))
                )
                bubbles = _split_prose_into_chat_bubbles(
                    content,
                    min_chunks=pol.chat_bubble_min_chunks,
                    max_chunks=max_for_group,
                    target_max_chars=pol.chat_bubble_target_max_chars,
                    short_single_max_chars=cap.short_text_max_chars,
                )
                for chunk in bubbles:
                    segments.append(
                        {
                            "text": compile_feishu_at_tags(chunk, "plain_text"),
                            "render_mode": "text",
                            "clean_local_paths": False,
                        }
                    )
            else:
                # table | mermaid | long_code -> keep 100% whole as a clean card bubble
                segments.append(
                    {
                        "text": compile_feishu_at_tags(content, "card_v2"),
                        "render_mode": "card",
                        "clean_local_paths": False,
                        "_structured_kind": kind,
                    }
                )

        if not segments and clean_text:
            fallback_chat_text = _strip_heading_hashes_for_chat_text(clean_text) or clean_text
            segments.append(
                {
                    "text": compile_feishu_at_tags(fallback_chat_text, "plain_text"),
                    "render_mode": "text",
                    "clean_local_paths": False,
                }
            )

        if segments and reply_to_message_id:
            segments[0]["reply_to_message_id"] = reply_to_message_id

        if decision_card is not None:
            segments.append(
                {
                    "text": "",
                    "decision_card": dict(decision_card),
                    "clean_local_paths": False,
                    "_is_decision_card_anchor": True,
                }
            )

        primary_text = "\n\n".join(
            str(s.get("text") or "").strip()
            for s in segments
            if not s.get("_is_decision_card_anchor") and str(s.get("text") or "").strip()
        ) or clean_text
        primary_params = {
            "text": primary_text,
            "render_mode": "card" if has_structured else "text",
            "clean_local_paths": False,
        }
        if decision_card is not None:
            primary_params["decision_card"] = dict(decision_card)
        if reply_to_message_id:
            primary_params["reply_to_message_id"] = reply_to_message_id

        req_fmt = (
            "decision_card"
            if decision_card is not None
            else ("card_v2" if has_structured else "plain_text")
        )
        return OutboundFormatPlan(
            reply_params=primary_params,
            attachments=att_list,
            requested_format=req_fmt,
            reply_style="chat",
            bubble_segments=segments,
            overflow_mode="none",
            sanitize_result=san,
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
        reply_style: str = "card",
        is_fallback_session: bool = False,
        policy_bundle: ChannelPolicyBundle | None = None,
        pinned_doc_writer: Callable[..., dict[str, Any]] | None = None,
        pdf_exporter: Callable[[str, Path], bool] | None = None,
        config_path: Path | None = None,
        staging_root: Path | None = None,
    ) -> OutboundFormatPlan:
        bundle = policy_bundle if policy_bundle is not None else get_channel_policy(channel)
        cap = bundle.capability
        eff_style = str(reply_style or "card").strip().lower()
        if eff_style not in ("card", "chat"):
            eff_style = "card"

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
                reply_style=eff_style,
                overflow_mode="none",
                sanitize_result=san,
            )

        # Native Chat Bubble Mode (Step 2 of PM-RELEASE-20261230-FEISHU-OUTBOUND-UNIFY-1)
        if eff_style == "chat":
            return cls._route_chat_style(
                channel=channel,
                clean_text=clean_text,
                san=san,
                att_list=att_list,
                decision_card=decision_card,
                reply_context=reply_context,
                card_title=card_title,
                card_theme=card_theme,
                action_links=[dict(x) for x in action_links],
                reply_to_message_id=reply_to_message_id,
                is_fallback_session=is_fallback_session,
                bundle=bundle,
                pinned_doc_writer=pinned_doc_writer,
                pdf_exporter=pdf_exporter,
                config_path=config_path,
                staging_root=staging_root,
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

        # Attachment-only delivery (e.g. body already sent via `frago reply` and final_text left empty)
        if not clean_text and att_list:
            params = {
                "text": "",
                "clean_local_paths": False,
            }
            if reply_to_message_id:
                params["reply_to_message_id"] = reply_to_message_id
            return OutboundFormatPlan(
                reply_params=params,
                attachments=att_list,
                requested_format="image" if has_images else "file",
                overflow_mode="none",
                sanitize_result=san,
            )

        # Scenario B: Tier 0 — Lightweight plain text (ALL 4 C2 conditions must hold)
        non_empty_lines = [ln for ln in clean_text.splitlines() if ln.strip()]
        is_tier0_plain = (
            feishu_visual_text_len(clean_text) <= cap.short_text_max_chars
            and len(non_empty_lines) <= cap.short_text_max_lines
            and not has_markdown_structure(clean_text)
            and not card_title.strip()
            and not has_images
            and not links_list
            and not extra_collapsible
        )
        if is_tier0_plain:
            params = {
                "text": compile_feishu_at_tags(clean_text, "plain_text"),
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
            format_policy=bundle.format_policy,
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
                "text": compile_feishu_at_tags(summary, "card_v2"),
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
        compiled_collapsible: list[dict[str, Any]] = []
        for sec in all_collapsible:
            sec_copy = dict(sec)
            if isinstance(sec_copy.get("content"), str):
                sec_copy["content"] = compile_feishu_at_tags(sec_copy["content"], "card_v2")
            compiled_collapsible.append(sec_copy)

        params = {
            "text": compile_feishu_at_tags(card_body or clean_text, "card_v2"),
            "render_mode": "card",
            "clean_local_paths": False,
        }
        if effective_title:
            params["card_title"] = effective_title
            params["card_theme"] = effective_theme or cap.default_card_theme
        if links_list:
            params["action_links"] = links_list
        if compiled_collapsible:
            params["collapsible_sections"] = compiled_collapsible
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
    reply_style: str = "card",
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
        reply_style=reply_style,
        is_fallback_session=is_fallback_session,
        pinned_doc_writer=pinned_doc_writer,
        pdf_exporter=pdf_exporter,
        config_path=config_path,
        staging_root=staging_root,
    )
