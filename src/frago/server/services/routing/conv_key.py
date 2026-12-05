"""Per-channel conversation-key contract (spec 20260623 Phase 2).

A ``ConvKey`` is the stable identity of one content topic on a channel. The
classifier's L0 layer uses it to land follow-up messages on the same thread.

Each channel derives its native conversation handle differently (feishu uses
chat_id, email the sender address, slack the channel_id), so derivation lives
in a per-channel registry rather than a chain of ``if channel == ...`` blocks.
Channels not in the registry (scheduled / internal) have no conversation unit
and yield ``None``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class ConvKey:
    """Stable identifier of a conversation unit on a single channel."""

    channel: str
    native_id: str

    @property
    def tag(self) -> str:
        return f"conv:{self.channel}:{self.native_id}"


def _feishu(channel: str, reply_context: dict | None) -> ConvKey | None:
    if not reply_context:
        return None
    chat_id = reply_context.get("chat_id")
    return ConvKey(channel, str(chat_id)) if chat_id else None


def _email(channel: str, reply_context: dict | None) -> ConvKey | None:
    # 起步：按发件人——每个通信对象一个主 agent，用发件人地址作 native_id。
    # reply_context 的发件人字段沿用 ingestion 既有命名（sender_id，回落 sender）。
    if not reply_context:
        return None
    addr = reply_context.get("sender_id") or reply_context.get("sender")
    return ConvKey(channel, str(addr)) if addr else None


def _slack(channel: str, reply_context: dict | None) -> ConvKey | None:
    # 首版只用 channel_id（thread_ts 叠加留待后续）。
    if not reply_context:
        return None
    channel_id = reply_context.get("channel_id")
    return ConvKey(channel, str(channel_id)) if channel_id else None


def _voice(channel: str, reply_context: dict | None) -> ConvKey | None:
    # 桌面语音是单用户本机来源（reply_context.sender_id 固定 "local"）。给它一个稳定
    # conv_key 让它有自己的常驻会话——否则 conv_key=None 会落到 __fallback__，而转发器
    # 跳过 fallback（无 conv 归属），导致语音回复产出却永不投递。
    sid = (reply_context or {}).get("sender_id") or (reply_context or {}).get("sender") or "local"
    return ConvKey(channel, str(sid))


CONV_KEY_DERIVERS: dict[str, Callable[[str, dict | None], ConvKey | None]] = {
    "feishu": _feishu,
    "email": _email,
    "slack": _slack,
    "voice": _voice,
}


def base_channel_name(channel: str) -> str:
    """将多实例渠道名（如 ``feishu:cli_xxx``）归一为基础渠道类型（``feishu``）。"""
    ch = (channel or "").strip()
    return ch.split(":", 1)[0] if ":" in ch else ch


def channel_from_conv_key(
    conv_key: str, known_channels: tuple[str, ...] | list[str] | set[str] | None = None
) -> str:
    """从 ``conv_key`` 还原完整渠道名（兼容含冒号的多机器人渠道，如 ``feishu:cli_xxx:oc_1``）。"""
    key = (conv_key or "").strip()
    if not key or ":" not in key:
        return ""
    if known_channels:
        for ch in sorted((c.strip() for c in known_channels if c and c.strip()), key=len, reverse=True):
            if key.startswith(f"{ch}:"):
                return ch
    if ":ref:" in key:
        return key.split(":ref:", 1)[0]
    parts = key.split(":")
    if len(parts) >= 3 and parts[0] in CONV_KEY_DERIVERS:
        return ":".join(parts[:-1])
    return parts[0]


def derive_conv_key(channel: str, reply_context: dict | None) -> ConvKey | None:
    """Resolve the conversation key for ``channel`` from its reply_context.

    支持基础渠道名（如 ``feishu``）及带实例后缀的多机器人渠道名（如 ``feishu:cli_xxx``），
    并在生成的 ``ConvKey.channel`` 中保留完整渠道名，避免同群多机器人串会话。
    """
    deriver = CONV_KEY_DERIVERS.get(channel)
    if deriver is None and ":" in (channel or ""):
        deriver = CONV_KEY_DERIVERS.get(base_channel_name(channel))
    if deriver is None:
        return None
    return deriver(channel, reply_context)
