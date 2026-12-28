"""HTTP API routes for `frago whisper` (serverless GitHub Gist encrypted channel).

Exposes the Phase 1 `frago.whisper` backend and `frago.ontology` shadow projection
for the WebUI (`#/whisper`) under the default `token` access zone (owner-only).

Design invariants (`PM-RELEASE-20261227-WHISPER-UI-1`):
- Zero rollback / zero intrusion on `src/frago/whisper/**` and `src/frago/team/**`.
- Every route touching GitHub HTTP APIs, `gh` subprocesses, or local channel files
  runs via `asyncio.to_thread(...)` so the FastAPI event loop is never blocked.
- Channel mutating / syncing routes serialize with `WhisperSyncService._sync_lock`
  to prevent concurrent writes against the background 10-second sync loop.
- Strict field whitelisting via `project_serverless_channel`: ZERO secret keys
  (`github_token`, `hs_key`, `a_eph_priv`, `b_eph_priv`, `k_a2b`, `k_b2a`, etc.)
  ever appear in any response, error detail, or log entry.

Layer: route layer (`frago.server.routes`).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from frago.ontology.contracts import ActionContractError
from frago.ontology.projectors import (
    SERVERLESS_CHANNEL_FORBIDDEN_FIELDS,
    project_serverless_channel,
)
from frago.server.services.whisper_sync_service import WhisperSyncService, deliver_to
from frago.whisper import auth as whisper_auth
from frago.whisper import service as whisper_service
from frago.whisper import state as whisper_state
from frago.whisper.exceptions import (
    WhisperAuthError,
    WhisperAuthRequiredError,
    WhisperCryptoError,
    WhisperError,
    WhisperGistNotFoundError,
    WhisperNetworkError,
    WhisperPermissionError,
    WhisperRateLimitError,
    WhisperRefusedError,
)
from frago.whisper.gist_client import GistClient

logger = logging.getLogger(__name__)

router = APIRouter()

_MIN_TTL_SECONDS = 60
_MAX_TTL_SECONDS = 30 * 86400

_MESSAGE_PUBLIC_FIELDS: tuple[str, ...] = (
    "direction",
    "seq",
    "sender_role",
    "sender_login",
    "text",
    "message_kind",
    "guidance_topic",
    "sent_at",
    "recorded_at",
)

_ALERT_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "handshake_rejected_unauthorized",
        "sequence_gap_detected",
        "frame_rejected",
    }
)

_ALERT_DETAIL_PUBLIC_FIELDS: tuple[str, ...] = (
    "comment_author",
    "reason",
    "error_code",
    "expected_seq",
    "observed_seq",
    "seq",
)


class WhisperHTTPException(HTTPException):
    """Structured whisper route error carrying top-level `detail`, `trouble`, and `error_code`."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        trouble: str,
        *,
        error_code: str | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=detail)
        body: dict[str, Any] = {"detail": detail, "trouble": trouble}
        if error_code:
            body["error_code"] = error_code
        self.payload = body


class SetTokenRequest(BaseModel):
    token: str


class UpdatePolicyRequest(BaseModel):
    read: str | None = None
    change: str | None = None


class OpenChannelRequest(BaseModel):
    session_id: str = ""
    expected_peer: str = ""
    ttl_seconds: int = 86400


class JoinChannelRequest(BaseModel):
    invite_token: str
    session_id: str = ""


class SendMessageRequest(BaseModel):
    text: str
    sender_role: str = "human"
    message_kind: str = "chat"
    guidance_topic: str = ""


class UpdateProfileRequest(BaseModel):
    display_name: str | None = None
    specialties: list[str] | None = None
    bio: str | None = None


class UpdateChannelMetaRequest(BaseModel):
    friend_alias: str | None = None
    friend_tags: list[str] | None = None
    friend_note: str | None = None
    session_id: str | None = None


class AdoptGuidanceRequest(BaseModel):
    text: str
    target_type: str = "session"  # "session" | "employee"
    session_id: str = ""
    employee_id: str = ""
    note: str = ""
    cwd: str = ""


def _to_http_error(err: Exception) -> WhisperHTTPException:
    """Translate whisper & ontology contract exceptions into structured UI errors."""
    if isinstance(err, WhisperHTTPException):
        return err
    if isinstance(err, WhisperAuthRequiredError):
        return WhisperHTTPException(401, str(err), "auth_required")
    if isinstance(err, WhisperAuthError):
        return WhisperHTTPException(401, str(err), "auth_invalid")
    if isinstance(err, WhisperPermissionError):
        return WhisperHTTPException(403, str(err), "permission_denied")
    if isinstance(err, WhisperRateLimitError):
        return WhisperHTTPException(429, str(err), "rate_limited")
    if isinstance(err, WhisperGistNotFoundError):
        return WhisperHTTPException(404, str(err), "gist_not_found")
    if isinstance(err, WhisperNetworkError):
        return WhisperHTTPException(503, str(err), "network_error")
    if isinstance(err, WhisperCryptoError):
        return WhisperHTTPException(400, str(err), "crypto_error", error_code=err.error_code)
    if isinstance(err, (WhisperRefusedError, ActionContractError, WhisperError)):
        return WhisperHTTPException(400, str(err), "refused")
    return WhisperHTTPException(500, "隔空私语操作发生未预期错误，请稍后重试。", "refused")


def _channel_summary(ch: whisper_state.WhisperChannel) -> dict[str, Any]:
    """Project a `WhisperChannel` strictly through ontology whitelist + safe UI counters."""
    proj = project_serverless_channel(ch.to_dict())
    public = proj.to_public_dict()
    public["pending_deliveries"] = len(ch.pending_deliveries)
    public["delivered_count"] = len(ch.delivered_seqs)
    public["message_count"] = len(ch.messages)
    public["unacked_cloud_frames"] = len(ch.own_frames)
    public["peer_acked_own_seq"] = ch.peer_acked_own_seq
    public["unread_inbound_count"] = sum(
        1
        for m in ch.messages
        if m.get("direction") == "inbound" and int(m.get("seq", 0)) > ch.last_read_peer_seq
    )
    public["rejected_unauthorized_count"] = sum(
        1 for evt in ch.events if evt.get("event_type") == "handshake_rejected_unauthorized"
    )
    public["has_gap_warning"] = any(
        evt.get("event_type") == "sequence_gap_detected" for evt in ch.events
    )
    if ch.messages:
        last_msg = ch.messages[-1]
        preview = " ".join(str(last_msg.get("text") or "").split())
        public["last_message_preview"] = preview[:120] + ("…" if len(preview) > 120 else "")
        public["last_message_at"] = int(
            last_msg.get("sent_at") or last_msg.get("recorded_at") or ch.updated_at or 0
        )
    else:
        public["last_message_preview"] = ""
        public["last_message_at"] = int(ch.updated_at or ch.created_at or 0)
    for forbidden in SERVERLESS_CHANNEL_FORBIDDEN_FIELDS:
        public.pop(forbidden, None)
    return public


def _sanitize_message(raw: dict[str, Any]) -> dict[str, Any]:
    """Whitelist public message fields for API output."""
    out = {field: raw.get(field) for field in _MESSAGE_PUBLIC_FIELDS if field in raw}
    out.setdefault("message_kind", "chat")
    out.setdefault("guidance_topic", "")
    return out


def _extract_security_alerts(ch: whisper_state.WhisperChannel) -> list[dict[str, Any]]:
    """Extract strictly whitelisted security alert events for UI banners."""
    alerts: list[dict[str, Any]] = []
    for evt in ch.events:
        etype = str(evt.get("event_type") or "")
        if etype not in _ALERT_EVENT_TYPES:
            continue
        item: dict[str, Any] = {
            "event_type": etype,
            "occurred_at": int(evt.get("occurred_at") or 0),
        }
        detail = evt.get("detail")
        if isinstance(detail, dict):
            for key in _ALERT_DETAIL_PUBLIC_FIELDS:
                if key in detail and detail[key] is not None:
                    item[key] = detail[key]
        alerts.append(item)
    return alerts


def _serialize_outcome(out: whisper_service.WhisperSyncOutcome) -> dict[str, Any]:
    return {
        "channel_id": out.channel_id,
        "state": out.state,
        "not_modified": out.not_modified,
        "activated": out.activated,
        "rejected_unauthorized": out.rejected_unauthorized,
        "received": out.received,
        "delivered": out.delivered,
        "waiting": out.waiting,
        "swept_acked_frames": out.swept_acked_frames,
        "gap_detected": out.gap_detected,
        "errors": list(out.errors or []),
    }


def _serialize_check_report(raw: dict[str, Any]) -> dict[str, Any]:
    unread = [
        _sanitize_message(m)
        for m in (raw.get("unread_messages") or [])
        if isinstance(m, dict)
    ]
    return {
        "channel_id": raw.get("channel_id"),
        "state": raw.get("state"),
        "not_modified": bool(raw.get("not_modified")),
        "activated": bool(raw.get("activated")),
        "received": int(raw.get("received") or 0),
        "swept_acked_frames": int(raw.get("swept_acked_frames") or 0),
        "gap_detected": bool(raw.get("gap_detected")),
        "unread_messages": unread,
        "errors": list(raw.get("errors") or []),
    }


# ── Auth routes ─────────────────────────────────────────────────────────


@router.get("/friends/auth/status")
@router.get("/whisper/auth/status")
async def whisper_auth_status() -> dict[str, Any]:
    """Offline credential discovery status (never exposes secret token value)."""
    return await asyncio.to_thread(whisper_auth.auth_status)


@router.get("/friends/auth/check")
@router.get("/whisper/auth/check")
async def whisper_auth_check() -> dict[str, Any]:
    """Online verification of active GitHub token, login, and `gist` scope."""
    try:
        return await asyncio.to_thread(whisper_auth.check_auth)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.post("/friends/auth/token")
@router.post("/whisper/auth/token")
async def whisper_auth_set_token(body: SetTokenRequest) -> dict[str, Any]:
    """Validate, persist (`0600`), and live-verify a Classic PAT (never echoes token)."""
    cleaned = (body.token or "").strip()
    if not cleaned:
        raise WhisperHTTPException(
            400,
            "令牌不能为空，请粘贴仅勾选 gist 权限的 GitHub 经典令牌（ghp_ 开头）。",
            "refused",
        )
    token_type = whisper_auth.classify_token_type(cleaned)
    if token_type == "fine_grained_pat":
        raise WhisperHTTPException(
            400,
            whisper_auth.FINE_GRAINED_PAT_WARNING,
            "fine_grained_pat",
        )

    def _save_and_verify() -> dict[str, Any]:
        token_path = whisper_auth.resolve_token_path()
        prior_token: str | None = None
        if token_path.exists():
            try:
                prior_token = token_path.read_text(encoding="utf-8").strip() or None
            except OSError:
                prior_token = None

        whisper_auth.set_token(cleaned)
        try:
            viewer = GistClient(token=cleaned).get_viewer()
        except Exception:
            if prior_token is not None:
                whisper_auth.set_token(prior_token)
            else:
                whisper_auth.clear_token()
            raise

        scopes = list(viewer.oauth_scopes)
        warnings: list[str] = []
        has_gist_scope: bool | None
        if viewer.oauth_scopes_header_present:
            has_gist_scope = "gist" in scopes
            if not has_gist_scope:
                warnings.append(
                    "当前令牌缺少 `gist` 权限范围（X-OAuth-Scopes 未包含 gist）。"
                    "请在 GitHub 重新生成仅勾选 `gist` 权限的 Classic PAT，或运行 `gh auth refresh -s gist`。"
                )
        else:
            has_gist_scope = None

        check_res: dict[str, Any] = {
            "ok": has_gist_scope is not False,
            "login": viewer.login,
            "user_id": viewer.user_id,
            "source": "file",
            "token_type": token_type,
            "scopes": scopes,
            "has_gist_scope": has_gist_scope,
            "fine_grained_warning": None,
            "warnings": warnings,
        }
        return {
            "saved": True,
            "check": check_res,
            "status": whisper_auth.auth_status(),
        }

    try:
        return await asyncio.to_thread(_save_and_verify)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.delete("/friends/auth/token")
@router.delete("/whisper/auth/token")
async def whisper_auth_clear_token() -> dict[str, Any]:
    """Remove local `~/.frago/whisper/github_token` without exposing filesystem paths."""

    def _clear() -> dict[str, Any]:
        res = whisper_auth.clear_token()
        return {
            "cleared_local_file": bool(res.get("cleared_local_file")),
            "env_still_active": bool(res.get("env_still_active")),
            "status": whisper_auth.auth_status(),
        }

    return await asyncio.to_thread(_clear)


# ── State & policy routes ───────────────────────────────────────────────


@router.get("/friends/state")
@router.get("/whisper/state")
async def whisper_get_state() -> dict[str, Any]:
    """Offline initial state snapshot for `#/friends` (and `#/whisper`) first paint (zero GitHub calls)."""

    def _load() -> dict[str, Any]:
        auth_info = whisper_auth.auth_status()
        st = whisper_state.load_state()
        channels = [_channel_summary(ch) for ch in whisper_state.list_channels()]
        return {
            "auth": auth_info,
            "policy": {
                "read": st.security_policy.read,
                "change": st.security_policy.change,
            },
            "legacy_unsafe_change": st.security_policy.legacy_unsafe_change,
            "ui_allowed_change": list(whisper_state.UI_ALLOWED_CHANGE_CHOICES),
            "my_profile": st.my_profile.to_dict(),
            "interval_seconds": st.interval_seconds,
            "channels": channels,
        }

    return await asyncio.to_thread(_load)


@router.put("/friends/profile")
@router.put("/whisper/profile")
async def whisper_update_profile(body: UpdateProfileRequest) -> dict[str, Any]:
    """Update local user's non-sensitive expertise profile card."""

    def _update() -> dict[str, Any]:
        with WhisperSyncService._sync_lock:
            prof = whisper_service.update_my_profile(
                display_name=body.display_name,
                specialties=body.specialties,
                bio=body.bio,
            )
        return {"my_profile": prof.to_dict()}

    try:
        return await asyncio.to_thread(_update)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.put("/friends/policy")
@router.put("/whisper/policy")
async def whisper_update_policy(body: UpdatePolicyRequest) -> dict[str, Any]:
    """Update local low-privilege inbound security policy (UI permits `change` in `deny | ask` only)."""
    if body.read is None and body.change is None:
        raise WhisperHTTPException(
            400,
            "请至少提供 read 或 change 中的一项策略设置。",
            "refused",
        )

    def _update() -> dict[str, Any]:
        with WhisperSyncService._sync_lock:
            updated = whisper_service.update_policy(
                read=body.read,
                change=body.change,
                allow_unsafe_change=False,
            )
        return {
            "policy": {
                "read": updated.security_policy.read,
                "change": updated.security_policy.change,
            },
            "legacy_unsafe_change": updated.security_policy.legacy_unsafe_change,
            "ui_allowed_change": list(whisper_state.UI_ALLOWED_CHANGE_CHOICES),
        }

    try:
        return await asyncio.to_thread(_update)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


# ── Channel lifecycle routes ────────────────────────────────────────────


@router.post("/friends/channels/open")
@router.post("/whisper/channels/open")
async def whisper_open_channel(body: OpenChannelRequest) -> dict[str, Any]:
    """Create a private Gist and issue a one-time `fgw1_` invite ciphertext."""
    if body.ttl_seconds < _MIN_TTL_SECONDS or body.ttl_seconds > _MAX_TTL_SECONDS:
        raise WhisperHTTPException(
            400,
            f"邀请有效期需在 {_MIN_TTL_SECONDS} 秒至 {_MAX_TTL_SECONDS} 秒（30 天）之间。",
            "refused",
        )
    expected_peer = (body.expected_peer or "").strip().lstrip("@").strip()
    session_id = (body.session_id or "").strip()

    def _open() -> dict[str, Any]:
        with WhisperSyncService._sync_lock:
            res = whisper_service.open_channel(
                session_id=session_id,
                expected_peer=expected_peer,
                ttl_seconds=body.ttl_seconds,
            )
            return {
                "channel": _channel_summary(res.channel),
                "invite_token": res.invite_token,
                "a_pub_fingerprint": res.a_pub_fingerprint,
                "expires_at": res.expires_at,
            }

    try:
        return await asyncio.to_thread(_open)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.post("/friends/channels/join")
@router.post("/whisper/channels/join")
async def whisper_join_channel(body: JoinChannelRequest) -> dict[str, Any]:
    """Accept a one-time `fgw1_` invite ciphertext and publish encrypted handshake reply."""
    cleaned_invite = "".join((body.invite_token or "").split())
    if not cleaned_invite:
        raise WhisperHTTPException(
            400,
            "请粘贴对方发来的 `fgw1_` 一次性添加密文。",
            "refused",
        )
    session_id = (body.session_id or "").strip()

    def _join() -> dict[str, Any]:
        with WhisperSyncService._sync_lock:
            res = whisper_service.join_channel(cleaned_invite, session_id=session_id)
            return {
                "channel": _channel_summary(res.channel),
                "sas_code": res.sas_code,
            }

    try:
        return await asyncio.to_thread(_join)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.get("/friends/channels/{channel_id}")
@router.get("/whisper/channels/{channel_id}")
async def whisper_get_channel(channel_id: str) -> dict[str, Any]:
    """Offline channel detail projection + whitelisted security alerts."""

    def _get() -> dict[str, Any]:
        ch = whisper_state.require_channel(channel_id)
        return {
            "channel": _channel_summary(ch),
            "security_alerts": _extract_security_alerts(ch),
        }

    try:
        return await asyncio.to_thread(_get)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.patch("/friends/channels/{channel_id}/meta")
@router.patch("/whisper/channels/{channel_id}/meta")
async def whisper_update_channel_meta(
    channel_id: str,
    body: UpdateChannelMetaRequest,
) -> dict[str, Any]:
    """Update non-sensitive friend metadata (alias, expertise tags, note, optional bound session)."""

    def _update() -> dict[str, Any]:
        with WhisperSyncService._sync_lock:
            ch = whisper_service.update_channel_meta(
                channel_id,
                friend_alias=body.friend_alias,
                friend_tags=body.friend_tags,
                friend_note=body.friend_note,
                session_id=body.session_id,
            )
            return {"channel": _channel_summary(ch)}

    try:
        return await asyncio.to_thread(_update)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.post("/friends/channels/{channel_id}/confirm")
@router.post("/whisper/channels/{channel_id}/confirm")
async def whisper_confirm_channel(channel_id: str) -> dict[str, Any]:
    """Confirm an open-mode handshake after verifying peer login & 6-digit security code."""

    def _confirm() -> dict[str, Any]:
        with WhisperSyncService._sync_lock:
            ch = whisper_service.confirm_channel(channel_id)
            return {"channel": _channel_summary(ch)}

    try:
        return await asyncio.to_thread(_confirm)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.post("/friends/channels/{channel_id}/reject")
@router.post("/whisper/channels/{channel_id}/reject")
async def whisper_reject_channel(channel_id: str) -> dict[str, Any]:
    """Reject a pending handshake or cancel an unused invite and wipe secrets."""

    def _reject() -> dict[str, Any]:
        with WhisperSyncService._sync_lock:
            ch = whisper_service.reject_channel(channel_id)
            return {"channel": _channel_summary(ch)}

    try:
        return await asyncio.to_thread(_reject)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.post("/friends/channels/{channel_id}/close")
@router.post("/whisper/channels/{channel_id}/close")
async def whisper_close_channel(channel_id: str) -> dict[str, Any]:
    """Delete own secret Gist, wipe all local keys, and transition channel to `closed`."""

    def _close() -> dict[str, Any]:
        with WhisperSyncService._sync_lock:
            ch = whisper_service.close_channel(channel_id)
            return {"channel": _channel_summary(ch)}

    try:
        return await asyncio.to_thread(_close)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


# ── Messaging & sync routes ─────────────────────────────────────────────


@router.get("/friends/channels/{channel_id}/messages")
@router.get("/whisper/channels/{channel_id}/messages")
async def whisper_get_messages(
    channel_id: str,
    limit: int = Query(default=100, ge=0, le=500),
    unread_only: bool = False,
    mark_read: bool = False,
) -> dict[str, Any]:
    """Read decrypted local message archive (optionally marking inbound messages read)."""

    def _read() -> dict[str, Any]:
        if mark_read:
            with WhisperSyncService._sync_lock:
                msgs = whisper_service.get_channel_messages(
                    channel_id,
                    limit=limit,
                    unread_only=unread_only,
                    mark_read=True,
                )
                ch = whisper_state.require_channel(channel_id)
        else:
            msgs = whisper_service.get_channel_messages(
                channel_id,
                limit=limit,
                unread_only=unread_only,
                mark_read=False,
            )
            ch = whisper_state.require_channel(channel_id)

        summary = _channel_summary(ch)
        return {
            "channel_id": ch.channel_id,
            "messages": [_sanitize_message(m) for m in msgs],
            "unread_inbound_count": summary["unread_inbound_count"],
            "peer_acked_own_seq": summary["peer_acked_own_seq"],
            "unacked_cloud_frames": summary["unacked_cloud_frames"],
        }

    try:
        return await asyncio.to_thread(_read)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.post("/friends/channels/{channel_id}/send")
@router.post("/whisper/channels/{channel_id}/send")
async def whisper_send_message(channel_id: str, body: SendMessageRequest) -> dict[str, Any]:
    """Encrypt and publish a message (or agent guidance card) to own secret Gist."""

    def _send() -> dict[str, Any]:
        with WhisperSyncService._sync_lock:
            res = whisper_service.send_message(
                channel_id,
                body.text,
                sender_role=body.sender_role,
                message_kind=body.message_kind,
                guidance_topic=body.guidance_topic,
            )
            ch = whisper_state.require_channel(channel_id)
            return {
                "channel_id": res.channel_id,
                "seq": res.seq,
                "sender_role": res.sender_role,
                "message_kind": res.message_kind,
                "guidance_topic": res.guidance_topic,
                "sent_at": res.sent_at,
                "channel": _channel_summary(ch),
            }

    try:
        return await asyncio.to_thread(_send)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.post("/friends/channels/{channel_id}/send-profile")
@router.post("/whisper/channels/{channel_id}/send-profile")
async def whisper_send_profile(channel_id: str) -> dict[str, Any]:
    """Send local user's expertise profile card to a connected friend."""

    def _send() -> dict[str, Any]:
        with WhisperSyncService._sync_lock:
            res = whisper_service.send_my_profile(channel_id)
            ch = whisper_state.require_channel(channel_id)
            return {
                "channel_id": res.channel_id,
                "seq": res.seq,
                "message_kind": res.message_kind,
                "sent_at": res.sent_at,
                "channel": _channel_summary(ch),
            }

    try:
        return await asyncio.to_thread(_send)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.post("/friends/channels/{channel_id}/adopt")
@router.post("/whisper/channels/{channel_id}/adopt")
async def whisper_adopt_guidance(
    channel_id: str,
    body: AdoptGuidanceRequest,
) -> dict[str, Any]:
    """Owner-confirmed handoff of a friend's advice/guidance to a local session or Digital Employee."""
    ch = await asyncio.to_thread(whisper_state.require_channel, channel_id)
    cleaned_text = (body.text or "").strip()
    if not cleaned_text:
        raise WhisperHTTPException(400, "采纳转交的内容不能为空。", "refused")

    peer_label = ch.friend_alias or (f"@{ch.peer_login}" if ch.peer_login else "好友")
    extra_note = (body.note or "").strip()
    prompt_parts = [f"【我采纳了好友 {peer_label} 的专业建议，请按以下内容处理】", cleaned_text]
    if extra_note:
        prompt_parts.append(f"我的补充要求：{extra_note}")
    composed_prompt = "\n\n".join(prompt_parts)

    target_type = (body.target_type or "session").strip().lower()
    from frago.server.routes import workbench as workbench_routes

    if target_type == "session":
        sid = (body.session_id or "").strip()
        if not sid:
            raise WhisperHTTPException(400, "请选择要接收该建议的本机会话。", "refused")
        result = await workbench_routes.send_to_session(
            sid,
            workbench_routes.SendRequest(text=composed_prompt),
        )
        return {
            "ok": True,
            "target_type": "session",
            "session_id": sid,
            "result": result if isinstance(result, dict) else {"status": "sent"},
        }

    if target_type == "employee":
        emp_id = (body.employee_id or "").strip()
        if not emp_id:
            raise WhisperHTTPException(400, "请选择要接收该建议的数字员工。", "refused")
        result = await workbench_routes.create_workbench_session(
            workbench_routes.CreateSessionRequest(
                cwd=(body.cwd or "").strip(),
                text=composed_prompt,
                employee=emp_id,
            )
        )
        return {
            "ok": True,
            "target_type": "employee",
            "employee_id": emp_id,
            "session_id": result.get("session_id") if isinstance(result, dict) else None,
            "handle": result.get("handle") if isinstance(result, dict) else None,
            "result": result,
        }

    raise WhisperHTTPException(
        400,
        f"不支持的转交目标类型：{body.target_type!r}（仅支持 session 或 employee）。",
        "refused",
    )


@router.get("/friends/sessions/{session_id}/snippet")
@router.get("/whisper/sessions/{session_id}/snippet")
async def whisper_session_snippet(
    session_id: str,
    turns: int = Query(default=3, ge=1, le=5),
) -> dict[str, Any]:
    """Return a redacted 1–3 turn summary snippet of a local session for owner review before asking a friend."""

    def _build() -> dict[str, Any]:
        return whisper_service.build_session_snippet(session_id, max_turns=turns)

    try:
        return await asyncio.to_thread(_build)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.post("/friends/channels/{channel_id}/sync")
@router.post("/whisper/channels/{channel_id}/sync")
async def whisper_sync_channel(channel_id: str) -> dict[str, Any]:
    """Run one ETag sync pass for a single channel and deliver pending messages."""

    def _sync() -> dict[str, Any]:
        with WhisperSyncService._sync_lock:
            existing = whisper_state.require_channel(channel_id)
            deliver = deliver_to(existing.session_id) if existing.session_id else None
            outcome = whisper_service.sync_channel(channel_id, deliver=deliver)
            ch = whisper_state.require_channel(channel_id)
            return {
                "outcome": _serialize_outcome(outcome),
                "channel": _channel_summary(ch),
            }

    try:
        return await asyncio.to_thread(_sync)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.post("/friends/channels/{channel_id}/check")
@router.post("/whisper/channels/{channel_id}/check")
async def whisper_check_channel(
    channel_id: str,
    mark_read: bool = True,
) -> dict[str, Any]:
    """Actively poll ETag, sweep peer-acked frames, and return unread inbound messages."""

    def _check() -> dict[str, Any]:
        with WhisperSyncService._sync_lock:
            reports = whisper_service.check_new_messages(
                channel_id,
                deliver_factory=deliver_to,
                mark_read=mark_read,
            )
            ch = whisper_state.require_channel(channel_id)
            raw_report = reports[0] if reports else {
                "channel_id": ch.channel_id,
                "state": ch.state,
                "not_modified": True,
                "activated": False,
                "received": 0,
                "swept_acked_frames": 0,
                "gap_detected": False,
                "unread_messages": [],
                "errors": [],
            }
            return {
                "report": _serialize_check_report(raw_report),
                "channel": _channel_summary(ch),
            }

    try:
        return await asyncio.to_thread(_check)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err


@router.post("/friends/sync")
@router.post("/whisper/sync")
async def whisper_sync_all() -> dict[str, Any]:
    """Refresh all active and handshake-pending channels in one pass."""

    def _sync_all() -> dict[str, Any]:
        with WhisperSyncService._sync_lock:
            outcomes = whisper_service.sync_all(deliver_factory=deliver_to)
            channels = [_channel_summary(ch) for ch in whisper_state.list_channels()]
            return {
                "outcomes": [_serialize_outcome(o) for o in outcomes],
                "channels": channels,
            }

    try:
        return await asyncio.to_thread(_sync_all)
    except Exception as err:  # noqa: BLE001
        raise _to_http_error(err) from err
