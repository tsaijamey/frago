"""Thin stdin/stdout JSON bridge to the closed-source `frago-core whisper-crypto` binary.

Security invariant (C-1):
- Python NEVER embeds outer fixed keys, bit-level interleaving, or AEAD/X25519 primitives.
- Secrets, invite tokens, keys, and message plaintexts ONLY traverse stdin/stdout JSON pipes,
  NEVER command-line argv, environment variables, logs, or exception tracebacks.
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from frago.whisper.exceptions import WhisperCryptoError

CORE_BIN_OVERRIDE_ENV = "FRAGO_WHISPER_CORE_BIN"
CRYPTO_TIMEOUT_SECONDS = 15

_ARCH_MAP: dict[tuple[str, str], str] = {
    ("linux", "x86_64"): "linux-x86_64",
    ("linux", "amd64"): "linux-x86_64",
    ("darwin", "arm64"): "darwin-arm64",
    ("darwin", "aarch64"): "darwin-arm64",
    ("darwin", "x86_64"): "darwin-x86_64",
    ("windows", "x86_64"): "windows-x86_64",
    ("windows", "amd64"): "windows-x86_64",
}

_ERROR_MESSAGES_ZH: dict[str, str] = {
    "invalid_invite": "建交密文格式无效或已被篡改，无法验证通过。",
    "invite_expired": "这份建交邀请已过期，请让对方重新生成新的建交密文。",
    "peer_mismatch": "当前 GitHub 账号与邀请锁定的对方账号不一致，无权加入该通道。",
    "unauthorized_peer": "收到非预期 GitHub 账号的握手评论，已拒绝激活并清除该评论。",
    "author_spoof": "握手评论中的自报账号与 GitHub 评论作者不一致，疑似伪造，已拒绝。",
    "invalid_handshake_reply": "握手评论密文损坏或无法通过认证解密，已拒绝并清除。",
    "direction_mismatch": "密文帧方向标记与当前通道接收方向不符，已拒绝。",
    "replay_rejected": "检测到序号回退或重放密文帧，已拒绝。",
    "decrypt_failed": "密文帧验签或解密失败，可能被篡改或密钥不匹配。",
    "invalid_input": "加密引擎输入参数格式不合法。",
}


def _platform_key() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    key = _ARCH_MAP.get((system, machine))
    if not key:
        raise WhisperCryptoError(
            f"当前平台不受支持（{system}-{machine}），无法定位加密引擎。",
            error_code="unsupported_platform",
        )
    return key


def _binary_name() -> str:
    return "frago-core.exe" if platform.system().lower() == "windows" else "frago-core"


def _bundled_binary_path() -> Path:
    pkg_bin = Path(__file__).resolve().parent.parent / "bin"
    return pkg_bin / _platform_key() / _binary_name()


def resolve_core_binary() -> Path:
    """Resolve `frago-core` executable path: env override -> ~/.frago/bin -> bundled package bin."""
    override = (os.environ.get(CORE_BIN_OVERRIDE_ENV) or "").strip()
    if override:
        override_path = Path(override).expanduser()
        if override_path.is_file():
            return override_path
        raise WhisperCryptoError(
            f"环境变量 {CORE_BIN_OVERRIDE_ENV} 指定的加密引擎不存在：{override_path}",
            error_code="binary_missing",
        )

    deployed = Path.home() / ".frago" / "bin" / _binary_name()
    if deployed.is_file():
        return deployed

    bundled = _bundled_binary_path()
    if bundled.is_file():
        return bundled

    raise WhisperCryptoError(
        "未找到 frago-core 加密引擎二进制文件，请先确认 frago 安装完整或执行服务初始化。",
        error_code="binary_missing",
    )


def _invoke_whisper_crypto(op: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Invoke `frago-core whisper-crypto <op>` strictly over stdin/stdout JSON."""
    binary = resolve_core_binary()
    raw_in = (json.dumps(dict(payload), ensure_ascii=False) + "\n").encode("utf-8")
    try:
        proc = subprocess.run(
            [str(binary), "whisper-crypto", op],
            input=raw_in,
            capture_output=True,
            timeout=CRYPTO_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise WhisperCryptoError(
            f"加密引擎操作 {op} 超时。",
            error_code="crypto_timeout",
        ) from exc
    except OSError as exc:
        raise WhisperCryptoError(
            f"无法启动加密引擎（{op}）：{type(exc).__name__}",
            error_code="crypto_exec_error",
        ) from exc

    stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
    parsed: dict[str, Any] | None = None
    if stdout_text:
        try:
            obj = json.loads(stdout_text)
            if isinstance(obj, dict):
                parsed = obj
        except json.JSONDecodeError:
            parsed = None

    if proc.returncode != 0 or not parsed or parsed.get("ok") is not True:
        code = str((parsed or {}).get("error_code") or "crypto_failed")
        detail = str((parsed or {}).get("error") or "").strip()
        friendly = _ERROR_MESSAGES_ZH.get(code)
        if friendly and detail:
            msg = f"{friendly}（{detail}）"
        elif friendly:
            msg = friendly
        elif detail:
            msg = detail
        else:
            msg = f"加密引擎操作 {op} 失败（退出码 {proc.returncode}）。"
        raise WhisperCryptoError(msg, error_code=code)

    return parsed


def init_invite(
    *,
    a_login: str,
    a_gist_id: str,
    expected_peer: str = "",
    ttl_seconds: int = 86400,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Generate a one-time `fgw1_` invite token and ephemeral A-side handshake materials."""
    payload: dict[str, Any] = {
        "a_login": a_login,
        "a_gist_id": a_gist_id,
        "expected_peer": expected_peer,
        "ttl_seconds": int(ttl_seconds),
    }
    if now_ts is not None:
        payload["now_ts"] = int(now_ts)
    return _invoke_whisper_crypto("init-invite", payload)


def unpack_invite(*, invite_token: str, now_ts: int | None = None) -> dict[str, Any]:
    """Unpack and authenticate a `fgw1_` invite token without exposing keys in argv."""
    payload: dict[str, Any] = {"invite_token": invite_token}
    if now_ts is not None:
        payload["now_ts"] = int(now_ts)
    return _invoke_whisper_crypto("unpack-invite", payload)


def build_handshake_reply(
    *,
    invite_token: str,
    b_login: str,
    b_gist_id: str,
    now_ts: int | None = None,
) -> dict[str, Any]:
    """Unpack invite, derive directional keys + SAS, and seal B's handshake reply comment."""
    payload: dict[str, Any] = {
        "invite_token": invite_token,
        "b_login": b_login,
        "b_gist_id": b_gist_id,
    }
    if now_ts is not None:
        payload["now_ts"] = int(now_ts)
    return _invoke_whisper_crypto("build-handshake-reply", payload)


def complete_handshake(
    *,
    channel_id: str,
    a_login: str,
    hs_key_b64: str,
    a_eph_priv_b64: str,
    comment_body: str,
    comment_author: str,
    expected_peer: str = "",
) -> dict[str, Any]:
    """Verify B's handshake comment and derive directional keys + 6-digit SAS on A side."""
    return _invoke_whisper_crypto(
        "complete-handshake",
        {
            "channel_id": channel_id,
            "a_login": a_login,
            "hs_key_b64": hs_key_b64,
            "a_eph_priv_b64": a_eph_priv_b64,
            "comment_body": comment_body,
            "comment_author": comment_author,
            "expected_peer": expected_peer,
        },
    )


def seal_frame(
    *,
    channel_id: str,
    direction: str,
    seq: int,
    key_b64: str,
    frame_type: str,
    sender_role: str,
    text: str,
    sent_at: int | None = None,
) -> dict[str, Any]:
    """Encrypt and authenticate an outbound frame for `frames.jsonl`."""
    payload: dict[str, Any] = {
        "channel_id": channel_id,
        "direction": direction,
        "seq": int(seq),
        "key_b64": key_b64,
        "frame_type": frame_type,
        "sender_role": sender_role,
        "text": text,
    }
    if sent_at is not None:
        payload["sent_at"] = int(sent_at)
    return _invoke_whisper_crypto("seal-frame", payload)


def open_frame(
    *,
    channel_id: str,
    expected_direction: str,
    min_seq: int,
    key_b64: str,
    frame: Mapping[str, Any],
) -> dict[str, Any]:
    """Verify and decrypt an inbound frame from peer's `frames.jsonl`."""
    return _invoke_whisper_crypto(
        "open-frame",
        {
            "channel_id": channel_id,
            "expected_direction": expected_direction,
            "min_seq": int(min_seq),
            "key_b64": key_b64,
            "frame": dict(frame),
        },
    )
