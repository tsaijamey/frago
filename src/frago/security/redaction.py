"""Shared high-confidence secret redaction pipeline (PM-RELEASE-20261229-TOP2-SECURITY-GATE-1).

Single source of truth shared by:
- Remote assist relay outbound sanitization (`src/frago/team/sync.py#_push_records`)
- Security-gate & guard-block record scrubbing (`agy_records.py`, `claude_code_records.py`)
- Hook error log sanitization (`src/frago/cli/agy_hook.py`)

Design invariants:
- Only redacts high-confidence credential shapes (PEM blocks, known token prefixes,
  Bearer / x-api-key headers, explicit secret-named assignments / JSON fields).
- Zero false positives on 40-char Git SHAs, UUIDs, normal paths, or non-secret tokens.
- Preserves record structure, `seq`, keys, and non-sensitive text.
"""

from __future__ import annotations

import copy
import re
from typing import Any

# Public fixed sentinels that are intentionally non-secret and must never be redacted.
PUBLIC_SENTINEL_VALUES: frozenset[str] = frozenset(
    {
        "frago-sanctioned-daemon-spawn-v1",
    }
)

# Placeholder values that must not be treated as real secrets.
_PLACEHOLDER_VALUE_RE = re.compile(
    r"^(?:\[REDACTED:[^\]]+\]|<[^>]+>|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|\*+|x+|null|none|true|false|0|1|unset|empty|redacted|example|placeholder|your[_-]?key)$",
    re.IGNORECASE,
)

# Ordered most-specific first (aligned with report-risk-top2-proxy.md §1.6).
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----[\s\S]*?-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
)
_FRAGO_INTERNAL_TOKEN_RE = re.compile(
    r"\b(CLAUDE_CODE_MESSAGING_TOKEN|FRAGO_DAEMON_SPAWN_TOKEN|FRAGO_RELAY_TOKEN|FRAGO_SESSION_TOKEN)"
    r"(\s*[=:]\s*)(['\"]?)(?!\[REDACTED)([^\s'\"`;&|,}\]]+)\3"
)
_FEISHU_SECRET_RE = re.compile(
    r"(?i)\b(FEISHU_APP_SECRET|app_secret)(\s*[:=]\s*)(['\"]?)(?!\[REDACTED)([A-Za-z0-9_\-]{16,})\3"
)
_BEARER_AUTH_RE = re.compile(
    r"(?i)\b(Authorization\s*:\s*Bearer|Bearer)(\s+)(?!\[REDACTED)([A-Za-z0-9._~+/-]{12,}=*)"
)
_BASIC_AUTH_RE = re.compile(
    r"(?i)\b(Basic)(\s+)(?!\[REDACTED)([A-Za-z0-9+/=]{12,})"
)
_SENSITIVE_HEADER_KEY_RE = re.compile(
    r"(?i)\b((?:x-api-key|x-anthropic-api-key|x-auth-token|x-webui-password|x-goog-api-key)\s*:\s*)"
    r"(?!\[REDACTED)([^\s'\"`,}\]]{8,})"
)
_GOOGLE_OAUTH_ACCESS_RE = re.compile(r"\bya29\.[A-Za-z0-9._\-]{16,}")
_GOOGLE_OAUTH_REFRESH_RE = re.compile(r"(?<![A-Za-z0-9_/:])1//[0-9A-Za-z_\-]{20,}\b")
_GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_\-]{35,}\b")
_GITHUB_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"
)
_SLACK_TOKEN_RE = re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b")
_GROQ_KEY_RE = re.compile(r"\bgsk_[A-Za-z0-9]{20,}\b")
_AWS_ACCESS_KEY_RE = re.compile(r"\bA(?:K|S)IA[0-9A-Z]{16}\b")
_API_KEY_PREFIX_RE = re.compile(
    r"\bsk-(?:ant-|or-v1-|proj-|live-|test-)?[A-Za-z0-9._\-]{16,}"
)
_ENV_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b("
    r"CLAUDE_CODE_MESSAGING_TOKEN|ANTHROPIC_AUTH_TOKEN|ANTHROPIC_API_KEY|"
    r"OPENAI_API_KEY|OPENROUTER_API_KEY|DEEPSEEK_API_KEY|WEBUI_PASSWORD|"
    r"FEISHU_APP_SECRET|"
    r"[A-Z0-9_]*(?:API_KEY|SECRET_KEY|ACCESS_KEY|AUTH_TOKEN|ACCESS_TOKEN|"
    r"REFRESH_TOKEN|CLIENT_SECRET|APP_SECRET|PRIVATE_KEY|PASSWORD|PASSWD)"
    r")(\s*[:=]\s*)(['\"]?)(?!\[REDACTED)([^\s'\"`;&|,}\]]{8,})\3"
)
_JSON_SECRET_FIELD_RE = re.compile(
    r'(?i)("(?:api_key|apiKey|secret|app_secret|feishu_app_secret|client_secret|'
    r'token|auth_token|claude_code_messaging_token|password|passwd|webui_password|'
    r'private_key|privateKey|access_token|refresh_token|authorization|cookie|credential)"'
    r'\s*:\s*")([^"]{6,})(")'
)


def _is_placeholder(val: str) -> bool:
    s = val.strip()
    if not s:
        return True
    if s.lower() in PUBLIC_SENTINEL_VALUES:
        return True
    return _PLACEHOLDER_VALUE_RE.match(s) is not None


def _bump(counts: dict[str, int], category: str) -> None:
    counts[category] = counts.get(category, 0) + 1


def redact_text(text: str) -> tuple[str, int, dict[str, int]]:
    """Redact high-confidence credentials in ``text``.

    Returns ``(redacted_text, total_hits, category_counts)``.
    """
    if not text or not isinstance(text, str):
        return text, 0, {}

    counts: dict[str, int] = {}
    out = text

    def _sub_simple(pattern: re.Pattern[str], category: str, src: str) -> str:
        def _repl(_m: re.Match[str]) -> str:
            _bump(counts, category)
            return f"[REDACTED:{category}]"

        return pattern.sub(_repl, src)

    out = _sub_simple(_PEM_PRIVATE_KEY_RE, "pem_private_key", out)

    def _repl_frago_token(m: re.Match[str]) -> str:
        val = m.group(4)
        if _is_placeholder(val):
            return m.group(0)
        _bump(counts, "frago_token")
        return f"{m.group(1)}{m.group(2)}{m.group(3)}[REDACTED:frago_token]{m.group(3)}"

    out = _FRAGO_INTERNAL_TOKEN_RE.sub(_repl_frago_token, out)

    def _repl_feishu_secret(m: re.Match[str]) -> str:
        val = m.group(4)
        if _is_placeholder(val):
            return m.group(0)
        _bump(counts, "feishu_secret")
        return f"{m.group(1)}{m.group(2)}{m.group(3)}[REDACTED:feishu_secret]{m.group(3)}"

    out = _FEISHU_SECRET_RE.sub(_repl_feishu_secret, out)

    def _repl_bearer(m: re.Match[str]) -> str:
        val = m.group(3)
        if _is_placeholder(val):
            return m.group(0)
        _bump(counts, "bearer_token")
        return f"{m.group(1)}{m.group(2)}[REDACTED:bearer_token]"

    out = _BEARER_AUTH_RE.sub(_repl_bearer, out)

    def _repl_basic(m: re.Match[str]) -> str:
        val = m.group(3)
        if _is_placeholder(val):
            return m.group(0)
        _bump(counts, "basic_auth")
        return f"{m.group(1)}{m.group(2)}[REDACTED:basic_auth]"

    out = _BASIC_AUTH_RE.sub(_repl_basic, out)

    def _repl_header_key(m: re.Match[str]) -> str:
        val = m.group(2)
        if _is_placeholder(val):
            return m.group(0)
        _bump(counts, "api_key")
        return f"{m.group(1)}[REDACTED:api_key]"

    out = _SENSITIVE_HEADER_KEY_RE.sub(_repl_header_key, out)

    out = _sub_simple(_GOOGLE_OAUTH_ACCESS_RE, "google_oauth", out)
    out = _sub_simple(_GOOGLE_OAUTH_REFRESH_RE, "google_oauth", out)
    out = _sub_simple(_GOOGLE_API_KEY_RE, "google_api_key", out)
    out = _sub_simple(_GITHUB_TOKEN_RE, "github_token", out)
    out = _sub_simple(_SLACK_TOKEN_RE, "slack_token", out)
    out = _sub_simple(_GROQ_KEY_RE, "groq_key", out)
    out = _sub_simple(_AWS_ACCESS_KEY_RE, "aws_access_key", out)
    out = _sub_simple(_API_KEY_PREFIX_RE, "api_key", out)

    def _repl_env_assign(m: re.Match[str]) -> str:
        val = m.group(4)
        if _is_placeholder(val):
            return m.group(0)
        _bump(counts, "secret_assignment")
        return f"{m.group(1)}{m.group(2)}{m.group(3)}[REDACTED:secret_assignment]{m.group(3)}"

    out = _ENV_SECRET_ASSIGN_RE.sub(_repl_env_assign, out)

    def _repl_json_field(m: re.Match[str]) -> str:
        val = m.group(2)
        if _is_placeholder(val):
            return m.group(0)
        _bump(counts, "json_secret")
        return f"{m.group(1)}[REDACTED:json_secret]{m.group(3)}"

    out = _JSON_SECRET_FIELD_RE.sub(_repl_json_field, out)

    total = sum(counts.values())
    return out, total, counts


def redact_string(text: str) -> str:
    """Convenience wrapper returning only the redacted string."""
    redacted, _hits, _cats = redact_text(text)
    return redacted


def _merge_counts(target: dict[str, int], delta: dict[str, int]) -> None:
    for k, v in delta.items():
        target[k] = target.get(k, 0) + v


def redact_value(value: Any) -> tuple[Any, int, dict[str, int]]:
    """Recursively redact all string values inside nested dicts/lists/tuples."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        total_counts: dict[str, int] = {}
        out_dict: dict[Any, Any] = {}
        for k, v in value.items():
            rv, _h, c = redact_value(v)
            _merge_counts(total_counts, c)
            out_dict[k] = rv
        return out_dict, sum(total_counts.values()), total_counts
    if isinstance(value, list):
        total_counts = {}
        out_list = []
        for item in value:
            ri, _h, c = redact_value(item)
            _merge_counts(total_counts, c)
            out_list.append(ri)
        return out_list, sum(total_counts.values()), total_counts
    if isinstance(value, tuple):
        total_counts = {}
        out_items = []
        for item in value:
            ri, _h, c = redact_value(item)
            _merge_counts(total_counts, c)
            out_items.append(ri)
        return tuple(out_items), sum(total_counts.values()), total_counts
    return value, 0, {}


def redact_records_for_relay(
    records: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int, dict[str, int]]:
    """Sanitize a batch of serialized ``UnifiedRecord`` dicts before pushing to relay.

    Guarantees:
    - All high-confidence secrets across every string field are replaced with
      ``[REDACTED:<category>]``.
    - Paired ``tool.call`` arguments for any record carrying ``guard_block`` with
      ``hide_call_args=True`` are scrubbed so raw blocked commands never leave the host.
    - ``seq``, ``id``, ``kind``, ``ts``, and non-sensitive text are preserved intact.
    """
    copied = copy.deepcopy(records)
    total_counts: dict[str, int] = {}

    # Pass 1: identify call_ids whose guard_block mandates hiding call args.
    hidden_call_ids: set[str] = set()
    for rec in copied:
        payload = rec.get("payload")
        if not isinstance(payload, dict):
            continue
        gb = payload.get("guard_block")
        if isinstance(gb, dict) and (
            gb.get("hide_call_args") is True or gb.get("category") == "secret_leak_guard"
        ):
            cid = payload.get("call_id")
            if isinstance(cid, str) and cid:
                hidden_call_ids.add(cid)

    # Pass 2: scrub hidden tool.call args and recursively redact all strings.
    sanitized: list[dict[str, Any]] = []
    for rec in copied:
        kind = rec.get("kind")
        payload = rec.get("payload")
        if isinstance(payload, dict) and kind == "tool.call":
            cid = payload.get("call_id")
            if isinstance(cid, str) and cid in hidden_call_ids:
                if payload.get("args"):
                    payload["args"] = {}
                    _bump(total_counts, "guard_block_call_args")
                rec["raw_available"] = False
        cleaned, _hits, counts = redact_value(rec)
        _merge_counts(total_counts, counts)
        sanitized.append(cleaned)

    return sanitized, sum(total_counts.values()), total_counts
