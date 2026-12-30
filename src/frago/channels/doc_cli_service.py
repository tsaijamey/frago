"""Auto-inheriting context resolver & cross-tenant guard for ``frago channel doc``.

Responsibilities (PM-RELEASE-20261230-FEISHU-DOC-MULTISYNC-P1-1):
1. Resolve authoritative Feishu channel identity ``(channel_name, secret_profile,
   chat_id, chat_type, sender_open_id, tenant_trust_tier)`` automatically from the
   current session's ``FRAGO_CONV_KEY`` (persisted ``channel_conversations`` row +
   ``config.json`` ``task_ingestion.channels`` + injected channel env vars) so agents
   NEVER hand-parse conv keys or memorize secret profile slots.
2. Physically block cross-slot credential escalation and cross-chat exfiltration on
   ``external_client`` / ``unclassified`` channels via ontology contract
   ``sync_collaborative_decision_doc`` and ``is_cross_tenant_profile_override_allowed``.
3. Dispatch operations to the bundled Official recipe ``feishu_decision_doc`` with
   zero secret leakage.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from frago.init import config_manager
from frago.init.models import Config, TaskIngestionChannel
from frago.ontology.runtime import (
    CHANNEL_TENANT_TRUST_TIERS,
    COLLABORATIVE_DOC_OPERATIONS,
    build_sync_collaborative_decision_doc_contract,
    is_cross_tenant_profile_override_allowed,
)
from frago.server.services.channel_policy import normalize_channel_family
from frago.server.services.routing.conv_key import channel_from_conv_key

DECISION_DOC_RECIPE_NAME = "feishu_decision_doc"


class CrossTenantAccessError(PermissionError):
    """Raised when an external/unclassified channel attempts cross-slot or cross-chat access."""


class ChannelDocContextError(ValueError):
    """Raised when required Feishu channel context cannot be resolved."""


@dataclass(frozen=True)
class ResolvedChannelDocContext:
    """Authoritative resolved Feishu context for a ``frago channel doc`` invocation."""

    conv_key: str
    channel_name: str
    secret_profile: str
    chat_id: str
    chat_type: str
    sender_open_id: str
    tenant_trust_tier: str
    is_channel_session: bool


def _find_ingestion_channel(config: Config, channel_name: str) -> TaskIngestionChannel | None:
    clean = str(channel_name or "").strip()
    if not clean:
        return None
    for ch in config.task_ingestion.channels:
        if ch.name == clean:
            return ch
    return None


def _derive_profile_from_channel(
    ch: TaskIngestionChannel | None,
    channel_name: str,
    reply_context: Mapping[str, Any] | None = None,
) -> str:
    if ch is not None and ch.secret_profile:
        return str(ch.secret_profile).strip()
    if isinstance(reply_context, Mapping):
        rc_prof = str(reply_context.get("secret_profile") or "").strip()
        if rc_prof:
            return rc_prof
    if ":" in channel_name:
        return channel_name.split(":", 1)[1].strip()
    return ""


def _load_conv_row_safe(conv_key: str, session_store: Any | None = None) -> dict[str, Any] | None:
    clean = str(conv_key or "").strip()
    if not clean:
        return None
    try:
        if session_store is not None:
            row = session_store.get_channel_conversation(clean)
            return dict(row) if isinstance(row, Mapping) else None
        from frago.session.store import get_default_session_store

        row = get_default_session_store().get_channel_conversation(clean)
        return dict(row) if isinstance(row, Mapping) else None
    except Exception:
        return None


def _extract_chat_id_from_conv_key(conv_key: str) -> str:
    raw = str(conv_key or "").strip()
    if not raw or ":" not in raw:
        return ""
    tail = raw.rsplit(":", 1)[-1].strip()
    if tail.startswith(("oc_", "ou_")):
        return tail
    return ""


def resolve_channel_doc_context(
    *,
    env: Mapping[str, str] | None = None,
    config: Config | None = None,
    session_store: Any | None = None,
    explicit_conv_key: str | None = None,
    explicit_channel: str | None = None,
    explicit_secret_profile: str | None = None,
    explicit_chat_id: str | None = None,
    explicit_chat_type: str | None = None,
    explicit_sender_open_id: str | None = None,
) -> ResolvedChannelDocContext:
    """Resolve authoritative session context and enforce cross-tenant / cross-slot guards."""
    environ = env if env is not None else os.environ
    cfg = config if config is not None else config_manager.load_config()
    known_channels = [c.name for c in cfg.task_ingestion.channels if c.name]

    env_conv_key = str(environ.get("FRAGO_CONV_KEY") or "").strip()
    conv_key = str(explicit_conv_key or env_conv_key).strip()
    env_origin = str(environ.get("FRAGO_SESSION_ORIGIN") or "").strip().lower()
    env_channel_family = str(environ.get("FRAGO_CHANNEL") or "").strip().lower()
    env_channel_instance = str(environ.get("FRAGO_CHANNEL_INSTANCE") or "").strip()

    # Check whether this invocation runs inside an external channel session
    inferred_conv_channel = (
        channel_from_conv_key(env_conv_key or conv_key, known_channels=known_channels)
        if (env_conv_key or conv_key)
        else ""
    )
    is_channel_session = (
        env_origin == "channel"
        or bool(env_channel_family)
        or bool(env_channel_instance)
        or normalize_channel_family(inferred_conv_channel) == "feishu"
    )

    # Authoritative persisted DB row for the session's conv_key
    authoritative_conv = env_conv_key if (env_origin == "channel" and env_conv_key) else conv_key
    conv_row = _load_conv_row_safe(authoritative_conv, session_store=session_store)
    persisted_rc: dict[str, Any] = {}
    persisted_channel = ""
    persisted_chat_id = ""
    persisted_chat_type = ""
    if isinstance(conv_row, dict):
        persisted_channel = str(conv_row.get("outbound_channel") or "").strip()
        persisted_chat_id = str(conv_row.get("chat_id") or "").strip()
        persisted_chat_type = str(conv_row.get("chat_type") or "").strip().lower()
        raw_rc = conv_row.get("outbound_reply_context_json")
        if isinstance(raw_rc, str) and raw_rc.strip():
            try:
                parsed = json.loads(raw_rc)
                if isinstance(parsed, dict):
                    persisted_rc = parsed
            except json.JSONDecodeError:
                persisted_rc = {}

    # Resolve authoritative channel name (DB -> env instance -> conv_key -> explicit -> "feishu")
    auth_channel_name = (
        persisted_channel
        or env_channel_instance
        or inferred_conv_channel
        or str(explicit_channel or "").strip()
        or "feishu"
    )
    ch_cfg = _find_ingestion_channel(cfg, auth_channel_name)

    # Authoritative trust tier (config -> env -> safe default "unclassified" in channel sessions)
    raw_tier = (
        (getattr(ch_cfg, "tenant_trust_tier", None) if ch_cfg is not None else None)
        or str(environ.get("FRAGO_TENANT_TRUST_TIER") or "").strip().lower()
        or ("unclassified" if is_channel_session else "owner_internal")
    )
    tenant_trust_tier = raw_tier if raw_tier in CHANNEL_TENANT_TRUST_TIERS else "unclassified"

    # Authoritative secret_profile for this session
    auth_secret_profile = (
        _derive_profile_from_channel(ch_cfg, auth_channel_name, persisted_rc)
        or str(environ.get("FRAGO_SECRET_PROFILE") or "").strip()
    )

    # Authoritative chat_id / chat_type / sender_open_id
    auth_chat_id = (
        str(persisted_rc.get("chat_id") or "").strip()
        or persisted_chat_id
        or str(environ.get("FRAGO_CHAT_ID") or "").strip()
        or _extract_chat_id_from_conv_key(authoritative_conv)
    )
    auth_chat_type = (
        str(persisted_rc.get("chat_type") or "").strip().lower()
        or persisted_chat_type
        or str(environ.get("FRAGO_CHAT_TYPE") or "").strip().lower()
    )
    auth_sender_open_id = (
        str(persisted_rc.get("open_id") or persisted_rc.get("sender_id") or "").strip()
        or str(environ.get("FRAGO_SENDER_OPEN_ID") or "").strip()
    )

    # ── Hard Security Gate: Cross-Tenant & Cross-Slot Privilege Escalation Block ──
    # 1. Check explicit --channel targeting another bot channel/profile
    req_channel = str(explicit_channel or "").strip()
    req_profile_from_channel: str | None = None
    if req_channel and req_channel != auth_channel_name:
        req_ch_cfg = _find_ingestion_channel(cfg, req_channel)
        req_profile_from_channel = _derive_profile_from_channel(req_ch_cfg, req_channel)
        if is_channel_session and tenant_trust_tier != "owner_internal":
            raise CrossTenantAccessError(
                f"越权拒绝：当前通道 {auth_channel_name!r} 租户信任级为 {tenant_trust_tier!r}，"
                f"严禁跨通道切换至 {req_channel!r}。"
            )

    # 2. Check explicit --secret-profile (including empty-string attempt to escape named external bot to default bot!)
    effective_secret_profile = auth_secret_profile
    if explicit_secret_profile is not None:
        req_prof = str(explicit_secret_profile).strip()
        if is_channel_session:
            # Explicit empty string trying to drop a named external bot's profile -> BLOCKED!
            if auth_secret_profile and req_prof != auth_secret_profile and tenant_trust_tier != "owner_internal":
                raise CrossTenantAccessError(
                    f"越权拒绝：当前通道 {auth_channel_name!r}（信任级={tenant_trust_tier}）绑定密钥槽位 "
                    f"{auth_secret_profile!r}，严禁覆写为 {req_prof or '<default>'!r}。"
                )
            if not is_cross_tenant_profile_override_allowed(
                tenant_trust_tier, auth_secret_profile, req_prof
            ):
                raise CrossTenantAccessError(
                    f"越权拒绝：当前通道 {auth_channel_name!r}（信任级={tenant_trust_tier}）"
                    f"严禁跨槽位覆写 secret_profile={req_prof!r}。"
                )
        effective_secret_profile = req_prof
    elif req_profile_from_channel is not None:
        effective_secret_profile = req_profile_from_channel

    # 3. Check explicit --chat-id cross-chat exfiltration on external/unclassified channel sessions
    effective_chat_id = auth_chat_id
    if explicit_chat_id is not None and str(explicit_chat_id).strip():
        req_chat = str(explicit_chat_id).strip()
        if (
            is_channel_session
            and auth_chat_id
            and req_chat != auth_chat_id
            and tenant_trust_tier != "owner_internal"
        ):
            raise CrossTenantAccessError(
                f"越权拒绝：当前通道 {auth_channel_name!r}（信任级={tenant_trust_tier}）锁定会话 "
                f"{auth_chat_id!r}，严禁跨会话写入 {req_chat!r}。"
            )
        effective_chat_id = req_chat

    # 4. Check explicit --conv-key switching in external/unclassified channel session
    if (
        is_channel_session
        and env_conv_key
        and explicit_conv_key
        and str(explicit_conv_key).strip() != env_conv_key
        and tenant_trust_tier != "owner_internal"
    ):
        raise CrossTenantAccessError(
            f"越权拒绝：当前通道会话锁定 {env_conv_key!r}（信任级={tenant_trust_tier}），"
            f"严禁跨会话切换至 {explicit_conv_key!r}。"
        )

    effective_channel = req_channel or auth_channel_name
    if normalize_channel_family(effective_channel) != "feishu":
        raise ChannelDocContextError(
            f"当前渠道 {effective_channel!r} 不是飞书渠道，frago channel doc 仅支持飞书通道。"
        )

    effective_chat_type = (
        str(explicit_chat_type or "").strip().lower()
        or auth_chat_type
        or ("p2p" if (not effective_chat_id and auth_sender_open_id) else "group")
    )
    if effective_chat_type not in ("p2p", "group"):
        effective_chat_type = "group"

    effective_sender_open_id = (
        str(explicit_sender_open_id or "").strip() or auth_sender_open_id
    )

    return ResolvedChannelDocContext(
        conv_key=conv_key,
        channel_name=effective_channel,
        secret_profile=effective_secret_profile,
        chat_id=effective_chat_id,
        chat_type=effective_chat_type,
        sender_open_id=effective_sender_open_id,
        tenant_trust_tier=tenant_trust_tier,
        is_channel_session=is_channel_session,
    )


def run_channel_doc_operation(
    operation: str,
    *,
    ctx: ResolvedChannelDocContext,
    params: dict[str, Any],
    irreversible: bool = False,
    runner_fn: Callable[[str, dict[str, Any], str | None], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate ontological contract and execute ``feishu_decision_doc`` with auto-inherited context."""
    op = str(operation or "").strip()
    if op not in COLLABORATIVE_DOC_OPERATIONS:
        raise ChannelDocContextError(
            f"Unsupported operation '{operation}'; expected one of {list(COLLABORATIVE_DOC_OPERATIONS)}."
        )

    contract = build_sync_collaborative_decision_doc_contract()
    contract_args = {
        "operation": op,
        "channel_name": ctx.channel_name,
        "chat_id": ctx.chat_id,
        "chat_type": ctx.chat_type,
        "session_secret_profile": ctx.secret_profile,
        "requested_secret_profile": ctx.secret_profile,
        "tenant_trust_tier": ctx.tenant_trust_tier,
        "irreversible": bool(irreversible),
        "destructive_clear_requested": False,
    }
    contract.validate_call_arguments(contract_args)
    contract.check_preconditions(contract_args)

    merged_params: dict[str, Any] = {
        "mode": op,
        "channel_name": ctx.channel_name,
        "chat_id": ctx.chat_id,
        "chat_type": ctx.chat_type,
        "tenant_trust_tier": ctx.tenant_trust_tier,
        **params,
    }
    if ctx.sender_open_id and not merged_params.get("sender_open_id"):
        merged_params["sender_open_id"] = ctx.sender_open_id
    if ctx.secret_profile:
        merged_params["secret_profile"] = ctx.secret_profile

    if runner_fn is not None:
        raw_res = runner_fn(DECISION_DOC_RECIPE_NAME, merged_params, ctx.secret_profile or None)
    else:
        from frago.recipes import RecipeRunner

        runner = RecipeRunner()
        run_out = runner.run(
            DECISION_DOC_RECIPE_NAME,
            params=merged_params,
            secret_profile=ctx.secret_profile or None,
        )
        if not run_out.get("success"):
            raise RuntimeError(
                str(run_out.get("error") or run_out.get("detail") or "feishu_decision_doc execution failed")
            )
        raw_res = run_out.get("data") if isinstance(run_out.get("data"), dict) else run_out

    result = dict(raw_res) if isinstance(raw_res, dict) else {"result": raw_res}
    contract.check_postconditions(contract_args, result)
    return result
