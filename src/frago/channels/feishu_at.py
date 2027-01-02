"""Deterministic Feishu native ``<at>`` mention tag compiler and chunk-split guard.

Feishu uses DIFFERENT native mention syntaxes across message formats:
- ``plain_text`` (``msg_type="text"``): ``<at user_id="ou_xxx">Name</at>``
- ``card_v2`` (Card JSON 2.0 markdown) & ``rich_post`` (``post`` ``md`` tag):
  ``<at id=ou_xxx></at>``

Models emit a single canonical syntax (``<at user_id="ou_xxx">Name</at>`` or
``<at id=ou_xxx></at>``), and this module compiles it deterministically for the
actual delivery format while preserving fenced/inline code blocks untouched.
"""

from __future__ import annotations

import re

# Matches valid Feishu mention tags:
#   <at user_id="ou_xxx">Name</at>
#   <at id="ou_xxx">Name</at>
#   <at id=ou_xxx></at>
#   <at user_id="all">所有人</at>
FEISHU_AT_TAG_RE = re.compile(
    r"""<at\s+(?:user_id|id)\s*=\s*(?:"([^"\s<>]+)"|'([^'\s<>]+)'|([^\s>"']+))\s*>(.*?)</at>""",
    re.IGNORECASE | re.DOTALL,
)

# Restrict compiled IDs to Feishu open_id / union_id / user_id / app_id / "all"
_VALID_FEISHU_AT_ID_RE = re.compile(r"^(?:all|[A-Za-z0-9][A-Za-z0-9_-]{2,80})$")

# Split markdown into code spans/blocks vs normal prose so docs/examples stay untouched
_CODE_SEGMENT_RE = re.compile(
    r"(```[\s\S]*?```|`[^`\n]+`)",
)


def _extract_id_and_label(match: re.Match[str]) -> tuple[str, str]:
    uid = (match.group(1) or match.group(2) or match.group(3) or "").strip()
    label = (match.group(4) or "").strip()
    return uid, label


def compile_feishu_at_tags(text: str, target_format: str) -> str:
    """Compile Feishu ``<at>`` mention tags for ``target_format``.

    Args:
        text: Input text containing canonical ``<at ...>...</at>`` tags.
        target_format: One of ``plain_text`` / ``text``, ``card_v2`` / ``card``,
            or ``rich_post`` / ``post``.

    Returns:
        Text with mention tags compiled to the exact syntax required by Feishu
        for ``target_format``. Tags inside fenced or inline code blocks are left
        untouched.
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

    def _replace_match(m: re.Match[str]) -> str:
        uid, label = _extract_id_and_label(m)
        if not uid or not _VALID_FEISHU_AT_ID_RE.match(uid):
            return m.group(0)
        if mode == "plain_text":
            eff_label = label or ("所有人" if uid.lower() == "all" else "")
            return f'<at user_id="{uid}">{eff_label}</at>'
        # Card 2.0 markdown & post md tag require `<at id=ou_xxx></at>`
        return f"<at id={uid}></at>"

    parts = _CODE_SEGMENT_RE.split(src)
    for idx in range(0, len(parts), 2):
        if parts[idx] and "<at" in parts[idx].lower():
            parts[idx] = FEISHU_AT_TAG_RE.sub(_replace_match, parts[idx])
    return "".join(parts)


def feishu_visual_text_len(text: str) -> int:
    """Estimate visible character count after Feishu renders ``<at>`` tags.

    Prevents raw ``<at user_id="ou_...">Name</at>`` (~57 chars) from pushing a
    short confirmation over the Tier-0 120-char lightweight plain-text limit.
    """
    src = str(text or "")
    if "<at" not in src.lower():
        return len(src)

    def _visible(m: re.Match[str]) -> str:
        uid, label = _extract_id_and_label(m)
        if not uid or not _VALID_FEISHU_AT_ID_RE.match(uid):
            return m.group(0)
        return f"@{label or '对方'}"

    return len(FEISHU_AT_TAG_RE.sub(_visible, src))


def protect_feishu_at_tags(text: str) -> tuple[str, dict[str, str]]:
    """Replace ``<at>`` tags with atomic placeholders before text splitting."""
    src = str(text or "")
    if not src or "<at" not in src.lower():
        return src, {}

    mapping: dict[str, str] = {}

    def _stash(m: re.Match[str]) -> str:
        uid, _ = _extract_id_and_label(m)
        if not uid or not _VALID_FEISHU_AT_ID_RE.match(uid):
            return m.group(0)
        token = f"__FRAGO_FEISHU_AT_{len(mapping)}__"
        mapping[token] = m.group(0)
        return token

    protected = FEISHU_AT_TAG_RE.sub(_stash, src)
    return protected, mapping


def restore_feishu_at_tags(text: str, mapping: dict[str, str]) -> str:
    """Restore ``<at>`` tags protected by :func:`protect_feishu_at_tags`."""
    if not mapping or not text:
        return text
    out = text
    for token, raw in mapping.items():
        if token in out:
            out = out.replace(token, raw)
    return out
