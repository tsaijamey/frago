"""Authoritative cross-tenant outbound lock & multi-bot secret_profile guard.

Implements PM-RELEASE-20261230-FEISHU-OUTBOUND-UNIFY-1 (Step 1) grounded in
ontology class ``ChannelTenantTrustTier`` (~R, bearer=``CommunicationChannel``).

Layer: lower shared guard — imports only stdlib, ``frago.ontology.runtime``,
and lazy config/employee/session store readers. NEVER imports ``frago.server``
or ``frago.cli``.

Security boundary (honest statement aligned with P1):
This module enforces deterministic machine hard blocks at the CLI
(``frago reply``), server outbound API (``POST /api/channels/reply``), and
recipe execution (``RecipeRunner``) boundaries to prevent accidental cross-bot
fallback and prompt-injection cross-tenant spoofing. It does NOT replace an
OS/container filesystem sandbox.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from frago.ontology.runtime import (
    DEFAULT_CHANNEL_TENANT_TRUST_TIER,
    effective_tenant_trust_tier,
    is_restricted_tenant_tier,
    normalize_tenant_trust_tier,
)

_KNOWN_EXTERNAL_CHANNEL_PREFIXES: frozenset[str] = frozenset(
    {"feishu", "lark", "slack", "email", "voice", "teams", "wechat"}
)
_EXPLICIT_CHAT_TYPES: frozenset[str] = frozenset(
    {"p2p", "group", "private", "direct", "topic"}
)
_GEN_SLOT_SUFFIX_RE = re.compile(r"#g\d+$")

# Built-in outbound/channel messaging recipes always covered even without config.json.
_BUILTIN_OUTBOUND_SEND_RECIPES: frozenset[str] = frozenset(
    {"feishu_send_message", "feishu_broadcast_message"}
)
_BUILTIN_BROADCAST_RECIPES: frozenset[str] = frozenset({"feishu_broadcast_message"})
_BUILTIN_CHANNEL_READ_RECIPES: frozenset[str] = frozenset({"feishu_stream_messages"})


class TenantOutboundLockError(PermissionError):
    """Raised when a restricted tenant session attempts cross-channel/profile/chat outbound access."""


class MultiBotSecretProfileRequiredError(ValueError):
    """Raised when a multi-bot environment omits secret_profile instead of silent default fallback."""


def default_config_path() -> Path:
    return Path.home() / ".frago" / "config.json"


def default_recipes_local_path() -> Path:
    override = (os.environ.get("FRAGO_RECIPES_LOCAL_PATH") or "").strip()
    if override:
        return Path(override)
    return Path.home() / ".frago" / "recipes.local.json"


def strip_generation_suffix(conv_key: str) -> str:
    return _GEN_SLOT_SUFFIX_RE.sub("", str(conv_key or "").strip())


def normalize_channel_family_id(channel: str | None) -> str:
    raw = str(channel or "").strip().lower()
    if not raw:
        return ""
    base = raw.split(":", 1)[0].strip()
    if base in {"feishu", "lark"} or base.startswith("feishu"):
        return "feishu"
    return base


def load_channels_from_config(config_path: Path | None = None) -> list[dict[str, Any]]:
    """Read ``task_ingestion.channels`` dicts from config.json (read-only, zero-config safe)."""
    path = config_path if config_path is not None else default_config_path()
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(raw, dict):
        return []
    channels = (raw.get("task_ingestion") or {}).get("channels") or []
    return [dict(ch) for ch in channels if isinstance(ch, dict)]


def find_channel_dict(
    channels: list[dict[str, Any]], channel_name: str | None
) -> dict[str, Any] | None:
    target = str(channel_name or "").strip()
    if not target:
        return None
    for ch in channels:
        if str(ch.get("name") or "").strip() == target:
            return ch
    return None


def derive_channel_and_target_from_conv_key(
    conv_key: str,
    known_channels: list[str] | tuple[str, ...] | set[str] | None = None,
) -> tuple[str, str, str]:
    """Deterministically parse ``(channel_name, native_target_id, chat_type)`` from ``conv_key``.

    Supports:
    - 2-part single-bot: ``feishu:oc_123``
    - 3-part multi-bot: ``feishu:cli_xxx:oc_123``
    - secret_profile containing ``:`` via longest-prefix match against ``known_channels``
    - L1 reply-ref keys: ``feishu:cli_xxx:ref:om_123`` (returns ``native_target_id=""``)
    - Explicit chat_type legacy keys: ``feishu:group:oc_123`` (returns ``chat_type="group"``)
    - Generation suffix ``#g<N>`` stripped cleanly first
    """
    key = strip_generation_suffix(conv_key)
    if not key or ":" not in key:
        return "", "", ""

    if known_channels:
        sorted_known = sorted(
            (str(c).strip() for c in known_channels if c and str(c).strip()),
            key=len,
            reverse=True,
        )
        for ch in sorted_known:
            prefix = f"{ch}:"
            if key.startswith(prefix):
                rest = key[len(prefix) :].strip()
                if not rest or rest.startswith("ref:"):
                    return ch, "", ""
                if ":" in rest:
                    maybe_type, maybe_id = rest.split(":", 1)
                    if maybe_type.strip().lower() in _EXPLICIT_CHAT_TYPES and maybe_id.strip():
                        return ch, maybe_id.strip(), maybe_type.strip().lower()
                return ch, rest, ""

    if ":ref:" in key:
        ch_part = key.split(":ref:", 1)[0].strip()
        return ch_part, "", ""

    parts = key.split(":")
    family = parts[0].strip().lower()
    if family in _KNOWN_EXTERNAL_CHANNEL_PREFIXES:
        if len(parts) == 2:
            return parts[0].strip(), parts[1].strip(), ""
        if len(parts) >= 3:
            middle = parts[1].strip()
            if middle.lower() in _EXPLICIT_CHAT_TYPES and len(parts) == 3:
                return parts[0].strip(), parts[2].strip(), middle.lower()
            return ":".join(parts[:-1]).strip(), parts[-1].strip(), ""

    return parts[0].strip(), ":".join(parts[1:]).strip(), ""


def resolve_employee_audience(employee_id: str | None) -> str | None:
    """Read ``reporting_profile.audience`` for an employee post (zero-config safe)."""
    emp_id = str(employee_id or "").strip()
    if not emp_id:
        return None
    try:
        from frago.employee.store import get_post

        post = get_post(emp_id)
        if post is None:
            return None
        rp = getattr(post, "reporting_profile", None)
        if isinstance(rp, Mapping):
            aud = str(rp.get("audience") or "").strip().lower()
            return aud or None
        aud = str(getattr(rp, "audience", "") or "").strip().lower()
        return aud or None
    except Exception:  # noqa: BLE001
        return None


def _lookup_persisted_conv_route(conv_key: str) -> dict[str, Any] | None:
    """Read persisted outbound route from SQLite ``channel_conversations`` (best-effort read-only)."""
    clean_conv = strip_generation_suffix(conv_key)
    if not clean_conv or clean_conv == "__fallback__":
        return None
    try:
        from frago.session.service import resolve_persisted_outbound_route
        from frago.session.store import get_default_session_store

        store = get_default_session_store()
        row = store.get_channel_conversation(clean_conv)
        if isinstance(row, Mapping):
            return resolve_persisted_outbound_route(row)
    except Exception:  # noqa: BLE001
        return None
    return None


def _extract_channel_secret_profile(ch_dict: Mapping[str, Any] | None) -> str | None:
    if not isinstance(ch_dict, Mapping):
        return None
    prof = str(ch_dict.get("secret_profile") or "").strip()
    return prof or None


def resolve_channel_secret_profile(
    channel_name: str | None,
    ch_dict: Mapping[str, Any] | None = None,
    *,
    explicit_secret_profile: str | None = None,
) -> tuple[str | None, bool]:
    """Single source of truth for channel ``(secret_profile, allow_default_slot)`` resolution.

    Rules (PM-RELEASE-20261230-FEISHU-OUTBOUND-UNIFY-1 / DEF-02):
    1. Explicit ``secret_profile`` (via argument or ``ch_dict['secret_profile']``) always wins,
       and ``allow_default_slot`` is ``False``.
    2. For multi-instance channel names carrying a ``:`` suffix (e.g. ``feishu:<slug>`` or
       ``feishu:corp:bot``), omit-field derivation deterministically extracts ``<slug>`` (excluding
       non-instance literals like ``group`` / ``p2p`` / ``ref``), and ``allow_default_slot`` is
       ALWAYS ``False`` — NEVER silently fall back to the unprefixed default slot.
    3. ``allow_default_slot`` is ``True`` ONLY when ``channel_name`` is a non-empty bare channel
       name without ``:`` (e.g. ``"feishu"``) AND no ``secret_profile`` is configured.
    """
    clean_name = str(
        channel_name
        or (ch_dict.get("name") if isinstance(ch_dict, Mapping) else "")
        or ""
    ).strip()
    explicit = str(explicit_secret_profile or "").strip()
    if not explicit:
        explicit = _extract_channel_secret_profile(ch_dict) or ""
    if explicit:
        return explicit, False

    if not clean_name:
        return None, False

    if ":" in clean_name:
        suffix = clean_name.split(":", 1)[1].strip()
        low = suffix.lower()
        if suffix and low not in _EXPLICIT_CHAT_TYPES and low != "ref" and not low.startswith("ref:"):
            return suffix, False
        # Multi-instance syntax without a derivable profile MUST NOT fall back to default slot.
        return None, False

    return None, True


@dataclass(frozen=True)
class CallerOutboundContext:
    """Resolved outbound security & routing snapshot for the current caller."""

    is_channel_context: bool
    is_locked: bool
    effective_tier: str
    env_tier: str | None
    config_tier: str | None
    employee_audience: str | None
    conv_key: str
    channel_family: str
    source_channel: str
    source_secret_profile: str | None
    source_chat_id: str
    source_open_id: str
    source_channel_id: str
    source_sender_id: str
    source_employee_id: str | None
    persisted_reply_context: dict[str, Any]
    source_message_id: str = ""


def resolve_caller_outbound_context(
    env: Mapping[str, str] | None = None,
    *,
    conv_key: str | None = None,
    channel_instance: str | None = None,
    session_id: str | None = None,  # noqa: ARG001
    employee_id: str | None = None,
    config_path: Path | None = None,
) -> CallerOutboundContext:
    """Resolve caller's tenant trust tier, lock status, and bound source conversation.

    Fail-Closed guarantees:
    - Any external channel signal with missing/empty/invalid ``FRAGO_TENANT_TRUST_TIER``
      evaluates to ``unclassified`` (locked).
    - Strictest intersection of ``env_tier``, ``config_tier`` (when channel matched),
      and ``employee_audience == 'external_client'``.
    """
    src_env = env if env is not None else os.environ
    origin = str(src_env.get("FRAGO_SESSION_ORIGIN") or "").strip().lower()
    env_channel_family = str(src_env.get("FRAGO_CHANNEL") or "").strip().lower()
    env_channel_instance = str(
        channel_instance or src_env.get("FRAGO_CHANNEL_INSTANCE") or ""
    ).strip()
    eff_conv_key = strip_generation_suffix(
        str(conv_key or src_env.get("FRAGO_CONV_KEY") or "").strip()
    )
    raw_env_tier = str(src_env.get("FRAGO_TENANT_TRUST_TIER") or "").strip()
    eff_emp_id = str(employee_id or src_env.get("FRAGO_EMPLOYEE_ID") or "").strip() or None

    channels = load_channels_from_config(config_path=config_path)
    known_names = [str(c.get("name") or "").strip() for c in channels if c.get("name")]

    derived_ch, derived_target, _derived_chat_type = (
        derive_channel_and_target_from_conv_key(eff_conv_key, known_channels=known_names)
        if eff_conv_key
        else ("", "", "")
    )
    persisted_route = _lookup_persisted_conv_route(eff_conv_key) if eff_conv_key else None
    persisted_ctx = (
        dict(persisted_route.get("reply_context") or {})
        if isinstance(persisted_route, Mapping)
        else {}
    )
    persisted_ch = (
        str(persisted_route.get("channel") or "").strip()
        if isinstance(persisted_route, Mapping)
        else ""
    )
    if not eff_emp_id and isinstance(persisted_route, Mapping):
        eff_emp_id = str(persisted_route.get("employee_id") or "").strip() or None

    # Resolve concrete source channel instance name
    source_channel = (
        env_channel_instance
        or persisted_ch
        or derived_ch
        or ""
    ).strip()
    if not source_channel and env_channel_family:
        # Only fall back to bare family if a channel with that exact name exists or single match
        exact = find_channel_dict(channels, env_channel_family)
        if exact is not None:
            source_channel = env_channel_family
        else:
            family_matches = [
                str(c.get("name") or "").strip()
                for c in channels
                if normalize_channel_family_id(c.get("name")) == normalize_channel_family_id(env_channel_family)
            ]
            if len(family_matches) == 1:
                source_channel = family_matches[0]
            else:
                source_channel = env_channel_family

    matched_ch = find_channel_dict(channels, source_channel)
    if not eff_emp_id and matched_ch is not None:
        eff_emp_id = str(matched_ch.get("default_employee_id") or "").strip() or None

    emp_audience = resolve_employee_audience(eff_emp_id)

    # Determine channel family
    channel_family = (
        normalize_channel_family_id(source_channel)
        or normalize_channel_family_id(env_channel_family)
        or normalize_channel_family_id(derived_ch)
    )

    conv_looks_external = bool(
        eff_conv_key
        and ":" in eff_conv_key
        and eff_conv_key.split(":", 1)[0].strip().lower() in _KNOWN_EXTERNAL_CHANNEL_PREFIXES
    )
    is_channel_context = bool(
        origin == "channel"
        or env_channel_family
        or env_channel_instance
        or raw_env_tier
        or conv_looks_external
        or emp_audience == "external_client"
    )

    # Compute strictest tenant trust tier (Fail-Closed)
    env_tier_val: str | None = None
    cfg_tier_val: str | None = None
    tier_inputs: list[object] = []

    if is_channel_context:
        # Missing, empty, or invalid env tier -> unclassified (Fail-Closed)
        env_tier_val = normalize_tenant_trust_tier(raw_env_tier)
        tier_inputs.append(env_tier_val)
        if matched_ch is not None:
            cfg_tier_val = normalize_tenant_trust_tier(matched_ch.get("tenant_trust_tier"))
            tier_inputs.append(cfg_tier_val)
        effective_tier = effective_tenant_trust_tier(
            *tier_inputs,
            employee_audience=emp_audience,
        )
        is_locked = is_restricted_tenant_tier(effective_tier) or (
            emp_audience == "external_client"
        )
    else:
        effective_tier = "owner_internal"
        is_locked = False

    # Resolve source secret_profile via single-source-of-truth channel slot resolver
    source_secret_profile, _allow_default_slot = resolve_channel_secret_profile(
        source_channel,
        matched_ch,
    )
    if source_secret_profile is None:
        p_prof = str(persisted_ctx.get("secret_profile") or "").strip()
        if p_prof:
            source_secret_profile = p_prof

    # Resolve bound source target identifiers (strictly from authoritative persisted/conv context)
    source_chat_id = str(persisted_ctx.get("chat_id") or "").strip()
    source_open_id = str(persisted_ctx.get("open_id") or "").strip()
    source_channel_id = str(persisted_ctx.get("channel_id") or "").strip()
    source_sender_id = str(
        persisted_ctx.get("sender_id") or persisted_ctx.get("sender") or ""
    ).strip()
    source_message_id = str(persisted_ctx.get("message_id") or "").strip()

    if derived_target:
        if channel_family in {"feishu", "wechat", ""}:
            if not source_chat_id:
                source_chat_id = derived_target
        elif channel_family == "slack":
            if not source_channel_id:
                source_channel_id = derived_target
        elif channel_family in {"email", "voice"}:
            if not source_sender_id:
                source_sender_id = derived_target
        elif not source_chat_id:
            source_chat_id = derived_target

    return CallerOutboundContext(
        is_channel_context=is_channel_context,
        is_locked=is_locked,
        effective_tier=effective_tier,
        env_tier=env_tier_val,
        config_tier=cfg_tier_val,
        employee_audience=emp_audience,
        conv_key=eff_conv_key,
        channel_family=channel_family,
        source_channel=source_channel,
        source_secret_profile=source_secret_profile,
        source_chat_id=source_chat_id,
        source_open_id=source_open_id,
        source_channel_id=source_channel_id,
        source_sender_id=source_sender_id,
        source_employee_id=eff_emp_id,
        persisted_reply_context=persisted_ctx,
        source_message_id=source_message_id,
    )


def is_outbound_messaging_recipe(
    recipe_name: str, *, config_path: Path | None = None
) -> bool:
    """Return True if ``recipe_name`` is a channel outbound send recipe."""
    name = str(recipe_name or "").strip()
    if not name:
        return False
    if name in _BUILTIN_OUTBOUND_SEND_RECIPES:
        return True
    for ch in load_channels_from_config(config_path=config_path):
        if str(ch.get("notify_recipe") or "").strip() == name:
            return True
    return False


def is_channel_read_recipe(
    recipe_name: str, *, config_path: Path | None = None
) -> bool:
    """Return True if ``recipe_name`` is a channel inbound/poll recipe."""
    name = str(recipe_name or "").strip()
    if not name:
        return False
    if name in _BUILTIN_CHANNEL_READ_RECIPES:
        return True
    for ch in load_channels_from_config(config_path=config_path):
        if str(ch.get("poll_recipe") or "").strip() == name:
            return True
    return False


def is_multi_bot_environment_for_recipe(
    recipe_name: str,
    *,
    config_path: Path | None = None,
    secrets_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Detect whether multiple bot instances or profiled accounts exist for ``recipe_name``."""
    name = str(recipe_name or "").strip()
    if not name:
        return False

    channels = load_channels_from_config(config_path=config_path)
    matched = [
        ch
        for ch in channels
        if str(ch.get("notify_recipe") or "").strip() == name
        or str(ch.get("poll_recipe") or "").strip() == name
    ]
    if len(matched) >= 2:
        return True
    for ch in matched:
        if _extract_channel_secret_profile(ch):
            return True
        if ":" in str(ch.get("name") or ""):
            return True

    sec_file = secrets_path if secrets_path is not None else default_recipes_local_path()
    if sec_file.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            all_sec = json.loads(sec_file.read_text(encoding="utf-8"))
            if isinstance(all_sec, dict):
                prefix = f"{name}:"
                if any(isinstance(k, str) and k.startswith(prefix) for k in all_sec):
                    return True

    src_env = env if env is not None else os.environ
    ch_inst = str(src_env.get("FRAGO_CHANNEL_INSTANCE") or "").strip()
    if ":" in ch_inst and (
        name in _BUILTIN_OUTBOUND_SEND_RECIPES
        or name in _BUILTIN_CHANNEL_READ_RECIPES
        or any(str(c.get("name") or "").strip() == ch_inst for c in matched)
    ):
        return True

    conv_key = strip_generation_suffix(str(src_env.get("FRAGO_CONV_KEY") or "").strip())
    if conv_key and ":" in conv_key and (
        name in _BUILTIN_OUTBOUND_SEND_RECIPES or name in _BUILTIN_CHANNEL_READ_RECIPES
    ):
        ch_part, _tid, _ctype = derive_channel_and_target_from_conv_key(
            conv_key,
            known_channels=[str(c.get("name") or "").strip() for c in channels if c.get("name")],
        )
        if ":" in ch_part:
            return True

    return False


def _parse_nested_reply_context(
    params: Mapping[str, Any] | None,
    *,
    strict: bool = False,
) -> Mapping[str, Any]:
    if not isinstance(params, Mapping):
        return {}
    raw_rc = params.get("reply_context")
    if raw_rc is None:
        return {}
    if isinstance(raw_rc, Mapping):
        return raw_rc
    if isinstance(raw_rc, str):
        text = raw_rc.strip()
        if not text:
            return {}
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError as exc:
            if strict:
                raise TenantOutboundLockError(
                    "受限会话禁止传入不可解析的 reply_context 字符串，已按 Fail-Closed 拦截。"
                ) from exc
            return {}
        if isinstance(decoded, Mapping):
            return decoded
        if strict:
            raise TenantOutboundLockError(
                "受限会话的 reply_context 必须为 JSON 对象，已按 Fail-Closed 拦截。"
            )
        return {}
    if strict:
        raise TenantOutboundLockError(
            "受限会话的 reply_context 类型非法，已按 Fail-Closed 拦截。"
        )
    return {}


def _extract_requested_profiles(
    *,
    secret_profile: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> list[str]:
    rc = _parse_nested_reply_context(params, strict=False)
    vals: list[str] = []
    for raw in (
        secret_profile,
        (params or {}).get("secret_profile") if isinstance(params, Mapping) else None,
        rc.get("secret_profile"),
    ):
        s = str(raw or "").strip()
        if s and s not in vals:
            vals.append(s)
    return vals


_LOCKED_DISALLOWED_EXTRA_TARGET_KEYS: tuple[str, ...] = (
    "email",
    "user_id",
    "union_id",
    "chat_ids",
    "open_ids",
    "receive_ids",
    "targets",
)


def _validate_locked_targets(
    ctx: CallerOutboundContext,
    params: Mapping[str, Any] | None,
    *,
    explicit_chat_id: str | None = None,
    allow_empty_target: bool = False,
    authoritative_message_id: str | None = None,
    is_send_operation: bool = True,
) -> None:
    p = params if isinstance(params, Mapping) else {}
    rc = _parse_nested_reply_context(p, strict=True)
    effective_auth_msg_id = str(
        authoritative_message_id or ctx.source_message_id or ""
    ).strip()

    has_any_source_target = bool(
        ctx.source_chat_id
        or ctx.source_open_id
        or ctx.source_channel_id
        or ctx.source_sender_id
    )
    if not has_any_source_target and not allow_empty_target:
        raise TenantOutboundLockError(
            f"租户信任分级为 '{ctx.effective_tier}'（仅允许回复当前来源会话），"
            "但当前上下文无法唯一解析来源会话目标，按 Fail-Closed 拒绝外发。"
        )

    # DEF-01: Physically block non-send modes/actions (recall, patch_card, etc.) in locked sessions.
    # Both `mode` and its legacy alias `action` (plus nested reply_context variants) are inspected.
    if is_send_operation:
        for field_name, raw_val in (
            ("mode", p.get("mode")),
            ("action", p.get("action")),
            ("reply_context.mode", rc.get("mode")),
            ("reply_context.action", rc.get("action")),
        ):
            val = str(raw_val or "").strip().lower()
            if val and val != "send":
                raise TenantOutboundLockError(
                    f"租户信任分级为 '{ctx.effective_tier}'（仅允许回复当前来源会话），"
                    f"物理禁止通过 {field_name}={val!r} 执行撤回/篡改卡片或非发送操作。"
                )

        # DEF-01: Block unverified `reply_to_message_id` (Feishu message.reply ignores chat_id and
        # delivers directly to the target message's room!) across top-level & nested reply_context.
        for field_name, raw_rtm in (
            ("reply_to_message_id", p.get("reply_to_message_id")),
            ("reply_context.reply_to_message_id", rc.get("reply_to_message_id")),
        ):
            rtm = str(raw_rtm or "").strip()
            if rtm:
                if not effective_auth_msg_id or rtm != effective_auth_msg_id:
                    raise TenantOutboundLockError(
                        f"租户信任分级为 '{ctx.effective_tier}'（仅允许回复当前来源会话），"
                        f"禁止传入未经当前权威来源信封核验的 {field_name}={rtm!r}；"
                        "如需引用当前入站消息，请使用 `frago reply --quote`。"
                    )

        # DEF-01: Block unverified `message_id` (used by recall/patch_card or reply_context quote spoofing).
        for field_name, raw_mid in (
            ("message_id", p.get("message_id")),
            ("reply_context.message_id", rc.get("message_id")),
        ):
            mid = str(raw_mid or "").strip()
            if mid:
                if not effective_auth_msg_id or mid != effective_auth_msg_id:
                    raise TenantOutboundLockError(
                        f"租户信任分级为 '{ctx.effective_tier}'（仅允许回复当前来源会话），"
                        f"禁止传入未经当前权威来源信封核验的 {field_name}={mid!r}。"
                    )

    # Check chat_id targets
    for raw_cid in (explicit_chat_id, p.get("chat_id"), rc.get("chat_id")):
        cid = str(raw_cid or "").strip()
        if cid:
            if not ctx.source_chat_id or cid != ctx.source_chat_id:
                raise TenantOutboundLockError(
                    f"租户信任分级为 '{ctx.effective_tier}'（仅允许回复当前来源会话），"
                    f"禁止向跨会话目标 chat_id={cid!r} 发信。"
                )

    # Check open_id targets
    for raw_oid in (p.get("open_id"), rc.get("open_id")):
        oid = str(raw_oid or "").strip()
        if oid:
            allowed_oids = {x for x in (ctx.source_open_id, ctx.source_chat_id) if x}
            if oid not in allowed_oids:
                raise TenantOutboundLockError(
                    f"租户信任分级为 '{ctx.effective_tier}'（仅允许回复当前来源会话），"
                    f"禁止向跨用户目标 open_id={oid!r} 发信。"
                )

    # Check receive_id / receive_id_type (top-level AND nested reply_context)
    for container_name, container in (("params", p), ("reply_context", rc)):
        raw_rid = str(container.get("receive_id") or "").strip()
        if raw_rid:
            rid_type = str(container.get("receive_id_type") or p.get("receive_id_type") or "chat_id").strip().lower()
            if rid_type == "chat_id":
                if not ctx.source_chat_id or raw_rid != ctx.source_chat_id:
                    raise TenantOutboundLockError(
                        f"租户信任分级为 '{ctx.effective_tier}'，禁止向跨会话目标 {container_name}.receive_id={raw_rid!r} 发信。"
                    )
            elif rid_type == "open_id":
                if not ctx.source_open_id or raw_rid != ctx.source_open_id:
                    raise TenantOutboundLockError(
                        f"租户信任分级为 '{ctx.effective_tier}'，禁止向跨用户目标 {container_name}.receive_id={raw_rid!r} 发信。"
                    )
            else:
                raise TenantOutboundLockError(
                    f"租户信任分级为 '{ctx.effective_tier}'，禁止使用跨目标类型 receive_id_type={rid_type!r} 发信。"
                )

    # Check Slack channel_id / Email sender_id
    for raw_sc in (p.get("channel_id"), rc.get("channel_id")):
        sc = str(raw_sc or "").strip()
        if sc and (not ctx.source_channel_id or sc != ctx.source_channel_id):
            raise TenantOutboundLockError(
                f"租户信任分级为 '{ctx.effective_tier}'，禁止向跨频道目标 channel_id={sc!r} 发信。"
            )
    for raw_sd in (p.get("sender_id"), p.get("sender"), rc.get("sender_id"), rc.get("sender")):
        sd = str(raw_sd or "").strip()
        if sd and (not ctx.source_sender_id or sd != ctx.source_sender_id):
            raise TenantOutboundLockError(
                f"租户信任分级为 '{ctx.effective_tier}'，禁止向跨发件人目标 sender_id={sd!r} 发信。"
            )

    # Block extra cross-user/batch target fields (email, user_id, union_id, chat_ids, etc.)
    for extra_key in _LOCKED_DISALLOWED_EXTRA_TARGET_KEYS:
        for container_name, container in (("params", p), ("reply_context", rc)):
            extra_val = container.get(extra_key)
            if extra_val is not None and str(extra_val).strip() and extra_val != []:
                raise TenantOutboundLockError(
                    f"租户信任分级为 '{ctx.effective_tier}'（仅允许回复当前来源会话），"
                    f"禁止通过 {container_name}.{extra_key} 指定外部或批量目标。"
                )


def enforce_channel_reply_guard(
    ctx: CallerOutboundContext,
    *,
    scope: str,
    target_channel: str,
    target_secret_profile: str | None,
    notify_recipe: str,
    params: Mapping[str, Any] | None = None,
    explicit_chat_id: str | None = None,
    allow_default_secret_profile: bool = False,
    authoritative_message_id: str | None = None,
    config_path: Path | None = None,
    secrets_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Enforce cross-tenant lock and multi-bot anti-fallback rules for ``frago reply`` / API.

    Returns the validated effective ``secret_profile`` (or ``None`` only when explicitly authorized).
    """
    requested_profiles = _extract_requested_profiles(params=params)
    if len(requested_profiles) > 1:
        raise TenantOutboundLockError(
            f"参数中存在冲突的 secret_profile 取值：{requested_profiles}，已拒绝发送。"
        )
    explicit_req_profile = requested_profiles[0] if requested_profiles else None

    if ctx.is_locked:
        if not ctx.source_channel:
            raise TenantOutboundLockError(
                f"租户信任分级为 '{ctx.effective_tier}'（仅允许回复当前来源会话），"
                "但当前会话缺少可核验的来源通道标识，按 Fail-Closed 拒绝外发。"
            )
        clean_target_ch = str(target_channel or "").strip()
        if clean_target_ch and clean_target_ch != ctx.source_channel:
            raise TenantOutboundLockError(
                f"租户信任分级为 '{ctx.effective_tier}'（仅允许回复当前来源会话），"
                f"禁止跨通道发送：当前来源通道为 {ctx.source_channel!r}，目标通道为 {clean_target_ch!r}。"
            )
        if scope == "cross_context":
            # Cross-context flag is only permitted if it still resolves strictly to current source
            if explicit_chat_id and (
                not ctx.source_chat_id or explicit_chat_id.strip() != ctx.source_chat_id
            ):
                raise TenantOutboundLockError(
                    f"租户信任分级为 '{ctx.effective_tier}'（仅允许回复当前来源会话），"
                    f"禁止跨会话主动发送至 {explicit_chat_id!r}。"
                )

        # Profile MUST match bound source_secret_profile
        src_prof = (ctx.source_secret_profile or "").strip()
        if explicit_req_profile is not None and explicit_req_profile != src_prof:
            raise TenantOutboundLockError(
                f"租户信任分级为 '{ctx.effective_tier}'（仅允许回复当前来源会话），"
                f"禁止指定他岗机器人槽位 secret_profile={explicit_req_profile!r}（当前来源槽位：{src_prof or '<default>'}）。"
            )
        tgt_prof = (target_secret_profile or "").strip()
        if tgt_prof != src_prof:
            raise TenantOutboundLockError(
                f"租户信任分级为 '{ctx.effective_tier}'，目标槽位 {tgt_prof or '<default>'} "
                f"与当前来源槽位 {src_prof or '<default>'} 不一致，已拦截。"
            )

        # Target chat/user/message_id/reply_to_message_id/mode MUST match bound source
        _validate_locked_targets(
            ctx,
            params,
            explicit_chat_id=explicit_chat_id,
            authoritative_message_id=authoritative_message_id,
            is_send_operation=True,
        )

    # Even in non-locked (owner_internal / local) mode, reject conflicting secret_profile
    clean_target_prof = (target_secret_profile or "").strip() or None
    if explicit_req_profile is not None:
        if clean_target_prof is not None and explicit_req_profile != clean_target_prof:
            raise TenantOutboundLockError(
                f"显式参数 secret_profile={explicit_req_profile!r} 与目标通道 {target_channel!r} "
                f"绑定的 secret_profile={clean_target_prof!r} 冲突，已拒绝发送。"
            )
        effective_profile: str | None = explicit_req_profile
    else:
        effective_profile = clean_target_prof

    # Multi-bot forbid silent fallback to unprefixed default slot
    if effective_profile is None and not allow_default_secret_profile:
        if is_multi_bot_environment_for_recipe(
            notify_recipe,
            config_path=config_path,
            secrets_path=secrets_path,
            env=env,
        ):
            raise MultiBotSecretProfileRequiredError(
                f"检测到多机器人环境，禁止对配方 '{notify_recipe}' 静默回落无前缀默认凭证槽位。"
                "当前会话回复请直接使用 `frago reply \"<正文>\"`；跨通道发信请指定精确通道名与匹配 secret_profile。"
            )

    return effective_profile


def enforce_recipe_outbound_guard(
    recipe_name: str,
    *,
    params: Mapping[str, Any] | None = None,
    secret_profile: str | None = None,
    allow_default_secret_profile: bool = False,
    env: Mapping[str, str] | None = None,
    config_path: Path | None = None,
    secrets_path: Path | None = None,
) -> str | None:
    """Enforce cross-tenant lock & multi-bot anti-fallback on direct ``RecipeRunner`` invocations.

    Covers both outbound send recipes (``feishu_send_message``, ``feishu_broadcast_message``,
    and any configured channel ``notify_recipe``) and channel poll recipes (blocking
    cross-bot ``secret_profile`` snooping in locked sessions).
    """
    is_send = is_outbound_messaging_recipe(recipe_name, config_path=config_path)
    is_read = is_channel_read_recipe(recipe_name, config_path=config_path)
    if not is_send and not is_read:
        return (secret_profile or "").strip() or None

    requested_profiles = _extract_requested_profiles(
        secret_profile=secret_profile, params=params
    )
    if len(requested_profiles) > 1:
        raise TenantOutboundLockError(
            f"调用配方 '{recipe_name}' 时存在冲突的 secret_profile：{requested_profiles}，已拦截。"
        )
    effective_profile: str | None = requested_profiles[0] if requested_profiles else None

    ctx = resolve_caller_outbound_context(env=env, config_path=config_path)
    multi_bot = is_multi_bot_environment_for_recipe(
        recipe_name,
        config_path=config_path,
        secrets_path=secrets_path,
        env=env,
    )

    if ctx.is_locked:
        if recipe_name in _BUILTIN_BROADCAST_RECIPES:
            raise TenantOutboundLockError(
                f"租户信任分级为 '{ctx.effective_tier}'（仅允许回复当前来源会话），"
                f"禁止调用群发配方 '{recipe_name}'。"
            )

        src_prof = (ctx.source_secret_profile or "").strip()
        req_prof = (effective_profile or "").strip()
        if req_prof != src_prof:
            if not req_prof and src_prof:
                raise MultiBotSecretProfileRequiredError(
                    f"多机器人受限会话（信任分级 '{ctx.effective_tier}'）直调 '{recipe_name}' "
                    f"缺少必填 secret_profile（应为 {src_prof!r}），严禁静默回落默认槽位。"
                )
            raise TenantOutboundLockError(
                f"租户信任分级为 '{ctx.effective_tier}'（仅允许回复当前来源会话），"
                f"禁止在 '{recipe_name}' 中指定他岗/越权机器人槽位 secret_profile={req_prof or '<default>'!r}"
                f"（当前来源槽位：{src_prof or '<default>'}）。"
            )

        if is_send:
            _validate_locked_targets(
                ctx,
                params,
                allow_empty_target=False,
                is_send_operation=True,
            )
        elif is_read:
            # For read recipes like feishu_stream_messages, if chat_id is specified it must match source
            p = params if isinstance(params, Mapping) else {}
            if p.get("chat_id") or p.get("open_id") or p.get("reply_context"):
                _validate_locked_targets(
                    ctx,
                    params,
                    allow_empty_target=True,
                    is_send_operation=False,
                )

    # Multi-bot environment MUST NOT silently fall back to unprefixed default slot
    if is_send and effective_profile is None and not allow_default_secret_profile and multi_bot:
        raise MultiBotSecretProfileRequiredError(
            f"检测到多机器人环境，禁止直调 '{recipe_name}' 时漏传 secret_profile 并静默回落无前缀默认槽位。"
            "回复当前会话请直接使用 `frago reply \"<正文>\"`；如确需指定机器人请显式传入匹配的 secret_profile。"
        )

    return effective_profile


def snapshot_caller_tenant_context(
    env: Mapping[str, str] | None = None,
    *,
    config_path: Path | None = None,
) -> dict[str, str | None]:
    """Capture caller's tenant isolation metadata for AsyncDispatchJob persistence."""
    ctx = resolve_caller_outbound_context(env=env, config_path=config_path)
    if not ctx.is_channel_context:
        return {
            "caller_conv_key": ctx.conv_key or None,
            "caller_channel": None,
            "caller_channel_instance": None,
            "caller_tenant_trust_tier": None,
            "caller_session_origin": None,
        }
    return {
        "caller_conv_key": ctx.conv_key or None,
        "caller_channel": ctx.channel_family or None,
        "caller_channel_instance": ctx.source_channel or None,
        "caller_tenant_trust_tier": ctx.effective_tier,
        "caller_session_origin": "channel",
    }


def extract_locked_tenant_env(
    source_env: Mapping[str, str] | None = None,
    *,
    config_path: Path | None = None,
    inherited_tier: str | None = None,
    inherited_channel_instance: str | None = None,
    inherited_channel: str | None = None,
    inherited_conv_key: str | None = None,
    inherited_session_origin: str | None = None,
) -> dict[str, str]:
    """Return mandatory unidirectional lock env vars for child workers spawned from a locked session."""
    src_ctx = resolve_caller_outbound_context(env=source_env, config_path=config_path)

    inherited_has_channel = bool(
        (inherited_session_origin or "").strip().lower() == "channel"
        or (inherited_tier or "").strip()
        or (inherited_channel_instance or "").strip()
        or (inherited_channel or "").strip()
        or (
            inherited_conv_key
            and ":" in inherited_conv_key
            and inherited_conv_key.split(":", 1)[0].strip().lower() in _KNOWN_EXTERNAL_CHANNEL_PREFIXES
        )
    )

    if not src_ctx.is_locked and not inherited_has_channel:
        return {}

    tiers_to_intersect: list[object] = []
    if src_ctx.is_channel_context:
        tiers_to_intersect.append(src_ctx.effective_tier)
    if inherited_has_channel:
        tiers_to_intersect.append(normalize_tenant_trust_tier(inherited_tier))

    if not tiers_to_intersect:
        return {}

    strictest_tier = effective_tenant_trust_tier(
        *tiers_to_intersect,
        employee_audience=src_ctx.employee_audience,
    )
    if not is_restricted_tenant_tier(strictest_tier):
        return {}

    locked: dict[str, str] = {
        "FRAGO_TENANT_TRUST_TIER": strictest_tier,
        "FRAGO_SESSION_ORIGIN": "channel",
    }
    ch_inst = (
        src_ctx.source_channel
        or str(inherited_channel_instance or "").strip()
    )
    if ch_inst:
        locked["FRAGO_CHANNEL_INSTANCE"] = ch_inst
    ch_fam = (
        src_ctx.channel_family
        or normalize_channel_family_id(inherited_channel)
        or normalize_channel_family_id(ch_inst)
    )
    if ch_fam:
        locked["FRAGO_CHANNEL"] = ch_fam
    ck = src_ctx.conv_key or strip_generation_suffix(str(inherited_conv_key or "").strip())
    if ck:
        locked["FRAGO_CONV_KEY"] = ck
    return locked


def propagate_locked_tenant_env(
    target_env: dict[str, str],
    source_env: Mapping[str, str] | None = None,
    *,
    config_path: Path | None = None,
    inherited_tier: str | None = None,
    inherited_channel_instance: str | None = None,
    inherited_channel: str | None = None,
    inherited_conv_key: str | None = None,
    inherited_session_origin: str | None = None,
) -> dict[str, str]:
    """Unidirectionally tighten ``target_env`` with locked tenant env vars (cannot escalate privilege)."""
    locked = extract_locked_tenant_env(
        source_env=source_env,
        config_path=config_path,
        inherited_tier=inherited_tier,
        inherited_channel_instance=inherited_channel_instance,
        inherited_channel=inherited_channel,
        inherited_conv_key=inherited_conv_key,
        inherited_session_origin=inherited_session_origin,
    )
    if locked:
        target_env.update(locked)
    return target_env
