"""`frago whisper` CLI commands — serverless GitHub Gist encrypted channel.

Supports both human operators and AI agents via unified commands and `--json` output.
Layer: CLI layer (may import `frago.whisper`, `frago.session`, `frago.server.services`, `frago.ontology`).
"""

from __future__ import annotations

import json as jsonlib
import os
import re
import sys
from collections.abc import Callable
from typing import NoReturn

import click

from frago.ontology.contracts import ActionContractError
from frago.whisper import auth as whisper_auth
from frago.whisper import service as whisper_service
from frago.whisper.exceptions import WhisperError
from frago.whisper.state import WhisperState, load_state

_TTL_RE = re.compile(r"^\s*(\d+)\s*([smhdSMHD]?)\s*$")
_TTL_UNITS: dict[str, int] = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def _fail(message: str) -> NoReturn:
    raise click.ClickException(message)


def _guard[T](fn: Callable[[], T]) -> T:
    try:
        return fn()
    except WhisperError as err:
        _fail(str(err))
    except ActionContractError as err:
        _fail(f"操作被安全契约拒绝：{err}")


def _parse_ttl(raw: str) -> int:
    match = _TTL_RE.match(raw or "")
    if not match:
        raise click.BadParameter(
            f"无效的有效期格式 {raw!r}，请使用如 24h、30m、600s 或整数秒。"
        )
    amount = int(match.group(1))
    unit = match.group(2).lower()
    return amount * _TTL_UNITS[unit]


def _resolve_optional_session(given: str | None) -> str:
    if given is not None and given.strip():
        return given.strip()
    try:
        from frago.session.self_id import resolve_self

        me = resolve_self()
        if me is not None and me.certain:
            return me.session_id
    except Exception:  # noqa: BLE001
        pass
    return ""


def _read_hook_stdin_json() -> dict[str, object]:
    """Fault-tolerant read of Hook stdin JSON payload (never throws on empty/invalid/TTY)."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        raw = sys.stdin.read()
    except Exception:  # noqa: BLE001
        return {}
    if not raw or not raw.strip():
        return {}
    try:
        parsed = jsonlib.loads(raw)
    except jsonlib.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_prompt_from_payload(payload: dict[str, object]) -> str | None:
    for key in ("prompt", "user_prompt", "userPrompt", "text"):
        val = payload.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _extract_session_id_from_payload(payload: dict[str, object]) -> str | None:
    for key in ("session_id", "sessionId", "conversationId"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


@click.group(name="whisper", hidden=True)
def whisper_group() -> None:
    """隔空加密私语：基于 GitHub 私密 Gist 的无服务器端到端加密通道。

    与中心化中继的 `frago team` 完全独立。双方各自向自己的 GitHub 私密 Gist
    写入密文帧、互读对方的私密 Gist；建交密文经 `frago-core` 闭源二进制加密且仅能
    使用一次，激活后自动删评锁仓并销毁握手密钥。
    """


# ── auth ────────────────────────────────────────────────────────────────


@whisper_group.group(name="auth")
def auth_group() -> None:
    """管理 GitHub Gist 访问凭证（仅用于隔空加密通道，不落盘复制 gh 令牌）。"""


@auth_group.command("status")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def auth_status_cmd(as_json: bool) -> None:
    """查看本机凭证发现状态（离线，不输出令牌明文）。"""
    info = whisper_auth.auth_status()
    if as_json:
        click.echo(jsonlib.dumps(info, ensure_ascii=False, indent=2))
        return
    if not info["configured"]:
        click.echo(info["guidance"])
        return
    click.echo(f"凭证来源：{info['source']}")
    click.echo(f"令牌类型：{info['token_type']}")
    if info.get("fine_grained_warning"):
        click.echo("")
        click.echo(f"警告：{info['fine_grained_warning']}")


@auth_group.command("set")
@click.option("--token", default=None, help="GitHub Token（建议改用 --stdin 避免写入 shell 历史）")
@click.option("--stdin", "use_stdin", is_flag=True, help="从标准输入安全读取令牌")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def auth_set_cmd(token: str | None, use_stdin: bool, as_json: bool) -> None:
    """将 GitHub Classic PAT（仅需 gist 权限）安全写入 ~/.frago/whisper/github_token（0600）。"""
    raw = token
    if use_stdin:
        raw = sys.stdin.read()
    elif raw is None:
        if sys.stdin is not None and not sys.stdin.isatty():
            raw = sys.stdin.read()
        else:
            raw = click.prompt("请输入 GitHub Token（仅需 gist 权限）", hide_input=True)

    path = _guard(lambda: whisper_auth.set_token(str(raw or "")))
    token_type = whisper_auth.classify_token_type(str(raw or ""))
    payload = {
        "ok": True,
        "token_path": str(path),
        "token_type": token_type,
        "warning": (
            whisper_auth.FINE_GRAINED_PAT_WARNING
            if token_type == "fine_grained_pat"
            else None
        ),
    }
    if as_json:
        click.echo(jsonlib.dumps(payload, ensure_ascii=False, indent=2))
        return
    click.echo(f"已安全保存 GitHub 令牌到 {path}（权限 0600）")
    if payload["warning"]:
        click.echo(f"警告：{payload['warning']}")


@auth_group.command("check")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def auth_check_cmd(as_json: bool) -> None:
    """联网核验当前 GitHub 凭证、登录账号、gist 权限及 Fine-grained PAT 限制。"""
    res = _guard(lambda: whisper_auth.check_auth())
    if as_json:
        click.echo(jsonlib.dumps(res, ensure_ascii=False, indent=2))
        return
    click.echo(f"GitHub 账号：@{res['login']}")
    click.echo(f"凭证来源：  {res['source']}")
    click.echo(f"令牌类型：  {res['token_type']}")
    if res["scopes"]:
        click.echo(f"权限范围：  {', '.join(res['scopes'])}")
    click.echo(f"体检结果：  {'通过' if res['ok'] else '存在限制或风险'}")
    for warn in res.get("warnings") or []:
        click.echo("")
        click.echo(f"提示：{warn}")


@auth_group.command("clear")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def auth_clear_cmd(as_json: bool) -> None:
    """清除本机保存的 ~/.frago/whisper/github_token。"""
    res = whisper_auth.clear_token()
    if as_json:
        click.echo(jsonlib.dumps(res, ensure_ascii=False, indent=2))
        return
    if res["cleared_local_file"]:
        click.echo(f"已删除本机令牌文件：{res['token_path']}")
    else:
        click.echo("本机未保存令牌文件，无需删除。")
    if res["env_still_active"]:
        click.echo("注意：环境变量 FRAGO_GIST_TOKEN 仍处于设置状态。")


# ── open / join / confirm / reject ──────────────────────────────────────


@whisper_group.command("open")
@click.option("--session", "session_id", default=None, help="绑定接收消息的本地会话编号")
@click.option("--peer", "expected_peer", default="", help="可选：锁定对方 GitHub 登录名（防止抢注）")
@click.option("--ttl", "ttl_raw", default="24h", show_default=True, help="邀请有效期（如 24h、30m、600s）")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def open_cmd(
    session_id: str | None, expected_peer: str, ttl_raw: str, as_json: bool
) -> None:
    """发起隔空加密通道，生成一次性 `fgw1_` 建交密文。"""
    ttl_seconds = _parse_ttl(ttl_raw)
    sid = _resolve_optional_session(session_id)
    res = _guard(
        lambda: whisper_service.open_channel(
            session_id=sid,
            expected_peer=expected_peer,
            ttl_seconds=ttl_seconds,
        )
    )
    if as_json:
        click.echo(
            jsonlib.dumps(
                {
                    "channel_id": res.channel.channel_id,
                    "state": res.channel.state,
                    "own_login": res.channel.own_login,
                    "own_gist_id": res.channel.own_gist_id,
                    "expected_peer": res.channel.expected_peer,
                    "session_id": res.channel.session_id,
                    "invite_token": res.invite_token,
                    "a_pub_fingerprint": res.a_pub_fingerprint,
                    "expires_at": res.expires_at,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    click.echo(f"通道编号：  {res.channel.channel_id}")
    click.echo(f"己方账号：  @{res.channel.own_login}")
    click.echo(f"私密 Gist： {res.channel.own_gist_id}")
    if res.channel.expected_peer:
        click.echo(f"锁定对手：  @{res.channel.expected_peer}")
    else:
        click.echo("模式：      开放模式（对方应答后需先核对 6 位 SAS 再 confirm）")
    if res.channel.session_id:
        click.echo(f"绑定会话：  {res.channel.session_id}")
    click.echo("")
    click.echo("一次性建交密文（请安全发给对方，仅可使用一次）：")
    click.echo(res.invite_token)
    click.echo("")
    click.echo(
        f"对方应答后运行：frago whisper sync {res.channel.channel_id}"
    )


@whisper_group.command("join")
@click.argument("invite_token", required=False)
@click.option("--invite-stdin", is_flag=True, help="从标准输入读取建交密文（避免出现在命令行参数）")
@click.option("--session", "session_id", default=None, help="绑定接收消息的本地会话编号")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def join_cmd(
    invite_token: str | None,
    invite_stdin: bool,
    session_id: str | None,
    as_json: bool,
) -> None:
    """使用对方发来的一次性 `fgw1_` 建交密文加入隔空通道。"""
    raw_token = invite_token
    if invite_stdin or (raw_token is None and sys.stdin is not None and not sys.stdin.isatty()):
        raw_token = sys.stdin.read()
    if not raw_token or not raw_token.strip():
        _fail("缺少建交密文。用法：frago whisper join <fgw1_...> 或使用 --invite-stdin")

    sid = _resolve_optional_session(session_id)
    res = _guard(lambda: whisper_service.join_channel(str(raw_token), session_id=sid))
    if as_json:
        click.echo(
            jsonlib.dumps(
                {
                    "channel_id": res.channel.channel_id,
                    "state": res.channel.state,
                    "own_login": res.channel.own_login,
                    "peer_login": res.channel.peer_login,
                    "own_gist_id": res.channel.own_gist_id,
                    "peer_gist_id": res.channel.peer_gist_id,
                    "session_id": res.channel.session_id,
                    "sas_code": res.sas_code,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    click.echo(f"已提交握手应答，通道编号：{res.channel.channel_id}")
    click.echo(f"对方账号：  @{res.channel.peer_login}")
    click.echo(f"当前状态：  {res.channel.state}（等待对方确认激活）")
    click.echo(f"6 位短校验码（SAS）：{res.sas_code}")
    click.echo("")
    click.echo(f"核验对方确认后运行：frago whisper sync {res.channel.channel_id}")


@whisper_group.command("confirm")
@click.argument("channel_id")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def confirm_cmd(channel_id: str, as_json: bool) -> None:
    """开放模式下，主人核对对方 GitHub 登录名与 6 位 SAS 后确认激活通道。"""
    ch = _guard(lambda: whisper_service.confirm_channel(channel_id))
    if as_json:
        click.echo(
            jsonlib.dumps(
                whisper_service.get_channel_status(ch.channel_id),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    click.echo(f"通道 {ch.channel_id} 已激活（对方：@{ch.peer_login}，SAS：{ch.sas_code}）")
    click.echo("已写入激活确认帧、删除握手评论并销毁临时握手密钥。")


@whisper_group.command("reject")
@click.argument("channel_id")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def reject_cmd(channel_id: str, as_json: bool) -> None:
    """拒绝并作废待握手或待确认通道，删除评论与己方 Gist 并清空密钥。"""
    ch = _guard(lambda: whisper_service.reject_channel(channel_id))
    if as_json:
        click.echo(
            jsonlib.dumps(
                whisper_service.get_channel_status(ch.channel_id),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    click.echo(f"通道 {ch.channel_id} 已拒收作废，相关评论、私密 Gist 与密钥均已清除。")


# ── send / sync / messages ──────────────────────────────────────────────


@whisper_group.command("send")
@click.argument("channel_id")
@click.argument("text", required=False)
@click.option("--text", "text_opt", default=None, help="要加密发送的明文内容（与位置参数二选一）")
@click.option("--stdin", "use_stdin", is_flag=True, help="从标准输入读取多行/长文本明文")
@click.option(
    "--role",
    "sender_role",
    type=click.Choice(["human", "agent"]),
    default="human",
    show_default=True,
    help="发件身份标记（human 或 agent）",
)
@click.option(
    "--kind",
    "message_kind",
    type=click.Choice(["chat", "agent_guidance"]),
    default="chat",
    show_default=True,
    help="消息类型：chat 普通交流，agent_guidance 代理指导建议卡",
)
@click.option(
    "--topic",
    "guidance_topic",
    type=click.Choice(["prompt", "employee", "debug", "general"]),
    default="general",
    show_default=True,
    help="代理指导主题（仅 --kind agent_guidance 生效）",
)
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def send_cmd(
    channel_id: str,
    text: str | None,
    text_opt: str | None,
    use_stdin: bool,
    sender_role: str,
    message_kind: str,
    guidance_topic: str,
    as_json: bool,
) -> None:
    """人机共用发送指令：向好友发送加密消息或代理指导建议（不发公开 @ 评论）。"""
    if text_opt is not None:
        body = text_opt
    elif text is not None:
        body = text
    elif use_stdin or (sys.stdin is not None and not sys.stdin.isatty()):
        body = sys.stdin.read()
    else:
        _fail(f"未提供消息内容。用法：frago friends send {channel_id} \"<正文>\" 或 --stdin")
        return

    if not body.strip():
        _fail("消息正文不能为空。")

    res = _guard(
        lambda: whisper_service.send_message(
            channel_id,
            body,
            sender_role=sender_role,
            message_kind=message_kind,
            guidance_topic=guidance_topic if message_kind == "agent_guidance" else "",
        )
    )
    if as_json:
        click.echo(
            jsonlib.dumps(
                {
                    "ok": True,
                    "channel_id": res.channel_id,
                    "seq": res.seq,
                    "sender_role": res.sender_role,
                    "message_kind": res.message_kind,
                    "guidance_topic": res.guidance_topic,
                    "sent_at": res.sent_at,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    click.echo(
        f"已加密发布至己方私密 Gist（通道 {res.channel_id}，序号 seq={res.seq}，身份 {res.sender_role}）。"
    )


def _sync_deliver_factory() -> Callable[[str], whisper_service.Deliver] | None:
    try:
        from frago.server.services.whisper_sync_service import deliver_to

        return deliver_to
    except Exception:  # noqa: BLE001
        return None


@whisper_group.command("sync")
@click.argument("channel_id", required=False)
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def sync_cmd(channel_id: str | None, as_json: bool) -> None:
    """手动执行一轮 ETag 增量同步（握手推进、拉取解密并投递绑定会话）。"""
    deliver_factory = _sync_deliver_factory()
    if channel_id:
        from frago.whisper.state import load_channel

        ch = load_channel(channel_id)
        deliver = (
            deliver_factory(ch.session_id)
            if (deliver_factory and ch and ch.session_id)
            else None
        )
        outcomes = [_guard(lambda: whisper_service.sync_channel(channel_id, deliver=deliver))]
    else:
        outcomes = _guard(lambda: whisper_service.sync_all(deliver_factory=deliver_factory))

    if as_json:
        click.echo(
            jsonlib.dumps(
                [
                    {
                        "channel_id": o.channel_id,
                        "state": o.state,
                        "not_modified": o.not_modified,
                        "activated": o.activated,
                        "rejected_unauthorized": o.rejected_unauthorized,
                        "received": o.received,
                        "delivered": o.delivered,
                        "waiting": o.waiting,
                        "swept_acked_frames": o.swept_acked_frames,
                        "gap_detected": o.gap_detected,
                        "errors": o.errors or [],
                    }
                    for o in outcomes
                ],
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if not outcomes:
        click.echo("本机当前没有活跃或待握手的隔空通道。")
        return
    for o in outcomes:
        parts = [f"状态={o.state}"]
        if o.not_modified:
            parts.append("304 无变更")
        if o.activated:
            parts.append("已激活")
        if o.rejected_unauthorized:
            parts.append(f"拦截非法评论 {o.rejected_unauthorized} 条")
        if o.received:
            parts.append(f"解密新来信 {o.received} 条")
        if o.swept_acked_frames:
            parts.append(f"已覆写清空已签收云端帧 {o.swept_acked_frames} 条")
        if o.gap_detected:
            parts.append("警告：检测到序号跳号")
        if o.delivered:
            parts.append(f"已投递会话 {o.delivered} 条")
        if o.waiting:
            parts.append(f"待投递 {o.waiting} 条")
        if o.errors:
            parts.append(f"错误：{'; '.join(o.errors)}")
        click.echo(f"{o.channel_id}：{', '.join(parts)}")


@whisper_group.command("check")
@click.argument("channel_id", required=False)
@click.option("--no-mark-read", is_flag=True, help="仅查看未读新消息，不推进本机已读游标")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def check_cmd(channel_id: str | None, no_mark_read: bool, as_json: bool) -> None:
    """一键查新：ETag 增量拉取新消息入本机归档、覆写清空对方已签收云端帧并展示未读来信。"""
    deliver_factory = _sync_deliver_factory()
    items = _guard(
        lambda: whisper_service.check_new_messages(
            channel_id,
            deliver_factory=deliver_factory,
            mark_read=not no_mark_read,
        )
    )
    if as_json:
        click.echo(jsonlib.dumps(items, ensure_ascii=False, indent=2))
        return
    if not items:
        click.echo("本机当前没有活跃或待握手的隔空通道。")
        return
    for item in items:
        cid = item["channel_id"]
        msgs = item.get("unread_messages") or []
        flags: list[str] = [f"状态={item['state']}"]
        if item.get("not_modified"):
            flags.append("304 无变更")
        if item.get("swept_acked_frames"):
            flags.append(f"清空云端已签收帧 {item['swept_acked_frames']} 条")
        if item.get("gap_detected"):
            flags.append("警告：检测到序号跳号")
        click.echo(f"{cid}：{', '.join(flags)}，未读新消息 {len(msgs)} 条")
        for m in msgs:
            who = f"@{m.get('sender_login') or '?'}"
            role = m.get("sender_role") or "human"
            click.echo(f"  [seq={m.get('seq')} ← {who}({role})] {m.get('text')}")


@whisper_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def list_cmd(as_json: bool) -> None:
    """列出本机所有隔空通道（纯本地只读，不联网）。"""
    items = whisper_service.list_channel_statuses()
    if as_json:
        click.echo(jsonlib.dumps(items, ensure_ascii=False, indent=2))
        return
    if not items:
        click.echo("本机还没有隔空加密通道。可用 `frago whisper open` 发起。")
        return
    for one in items:
        peer = f"@{one['peer_login']}" if one.get("peer_login") else (
            f"锁定 @{one['expected_peer']}" if one.get("expected_peer") else "待对方加入"
        )
        sas = f" SAS={one['sas_code']}" if one.get("sas_code") else ""
        sess = f" 会话={one['session_id']}" if one.get("session_id") else ""
        click.echo(
            f"{one['channel_id']}  {one['role']}  {one['local_state']}  "
            f"对方={peer}{sas}{sess}  收/发={one['last_peer_seq']}/{one['last_own_seq']}"
        )


@whisper_group.command("status")
@click.argument("channel_id")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def status_cmd(channel_id: str, as_json: bool) -> None:
    """查看指定隔空通道的详细状态与本体白名单投影（绝不含密钥）。"""
    info = _guard(lambda: whisper_service.get_channel_status(channel_id))
    if as_json:
        click.echo(jsonlib.dumps(info, ensure_ascii=False, indent=2))
        return
    click.echo(f"通道编号：  {info['channel_id']}")
    click.echo(f"本机角色：  {info['role']}")
    click.echo(f"状态：      {info['local_state']}（本体态：{info['state']}）")
    click.echo(f"己方账号：  @{info.get('own_login') or '-'}")
    click.echo(f"对方账号：  @{info.get('peer_login') or '-'}")
    if info.get("expected_peer"):
        click.echo(f"锁定对手：  @{info['expected_peer']}")
    if info.get("sas_code"):
        click.echo(f"6 位 SAS：  {info['sas_code']}")
    click.echo(f"己方 Gist： {info.get('own_gist_id') or '-'}")
    click.echo(f"对方 Gist： {info.get('peer_gist_id') or '-'}")
    if info.get("session_id"):
        click.echo(f"绑定会话：  {info['session_id']}")
    click.echo(
        f"序号游标：  已收 seq={info['last_peer_seq']} / 已发 seq={info['last_own_seq']} / "
        f"对方已签收 seq={info['peer_acked_own_seq']} / 云端待签收帧={info['unacked_cloud_frames']} / "
        f"本机未读={info['unread_inbound_count']}"
    )
    click.echo(
        f"投递统计：  待投 {info['pending_deliveries']} 条 / 已投 {info['delivered_count']} 条 / "
        f"拦截越权 {info['rejected_unauthorized_count']} 次"
    )


@whisper_group.command("messages")
@click.argument("channel_id")
@click.option("--limit", type=int, default=50, show_default=True, help="显示最近几条解密消息")
@click.option("--unread", is_flag=True, help="仅显示尚未读取的入站新消息")
@click.option("--mark-read", is_flag=True, help="查看后将已展示的入站消息标记为已读")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def messages_cmd(
    channel_id: str, limit: int, unread: bool, mark_read: bool, as_json: bool
) -> None:
    """查看本机已解密的隔空通信归档记录（纯本地只读，不联网）。"""
    msgs = _guard(
        lambda: whisper_service.get_channel_messages(
            channel_id, limit=limit, unread_only=unread, mark_read=mark_read
        )
    )
    if as_json:
        click.echo(jsonlib.dumps(msgs, ensure_ascii=False, indent=2))
        return
    if not msgs:
        click.echo(f"通道 {channel_id} 还没有已解密消息。")
        return
    for m in msgs:
        arrow = "→" if m.get("direction") == "outbound" else "←"
        who = f"@{m.get('sender_login') or '?'}"
        role = m.get("sender_role") or "human"
        click.echo(f"[seq={m.get('seq')} {arrow} {who}({role})] {m.get('text')}")


# ── policy / verify / close ─────────────────────────────────────────────


@whisper_group.command("profile")
@click.option("--name", "display_name", default=None, help="对外称呼")
@click.option(
    "--specialties",
    "specialties_raw",
    default=None,
    help="擅长领域标签（逗号分隔，最多 6 个）",
)
@click.option("--bio", default=None, help="一句话介绍你能帮朋友解决什么问题")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def profile_cmd(
    display_name: str | None,
    specialties_raw: str | None,
    bio: str | None,
    as_json: bool,
) -> None:
    """查看或更新我的好友专家名片（非敏感资料）。"""
    specs = (
        [s.strip() for s in re.split(r"[,，、/]+", specialties_raw) if s.strip()]
        if specialties_raw is not None
        else None
    )
    prof = (
        _guard(
            lambda: whisper_service.update_my_profile(
                display_name=display_name,
                specialties=specs,
                bio=bio,
            )
        )
        if (display_name is not None or specs is not None or bio is not None)
        else load_state().my_profile
    )
    if as_json:
        click.echo(jsonlib.dumps(prof.to_dict(), ensure_ascii=False, indent=2))
        return
    click.echo(f"称呼：  {prof.display_name or '（未设置）'}")
    click.echo(f"擅长：  {'、'.join(prof.specialties) if prof.specialties else '（未设置）'}")
    click.echo(f"简介：  {prof.bio or '（未设置）'}")


@whisper_group.command("policy")
@click.option(
    "--read",
    "read_policy",
    type=click.Choice(["allow", "ask"]),
    default=None,
    help="只读请求策略：allow 直接做，ask 先问主人",
)
@click.option(
    "--change",
    "change_policy",
    type=click.Choice(["deny", "ask", "allow"]),
    default=None,
    help="改动请求策略：deny 一律拒绝（默认），ask 先问主人（如需 allow 须加 --allow-unsafe-change）",
)
@click.option(
    "--allow-unsafe-change",
    is_flag=True,
    help="显式确认开启高危改动放行（仅限兼容旧脚本；日常远程操作请用 frago assist）",
)
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def policy_cmd(
    read_policy: str | None,
    change_policy: str | None,
    allow_unsafe_change: bool,
    as_json: bool,
) -> None:
    """查看或修改好友来信的低权安全处理策略。"""
    state: WhisperState = (
        _guard(
            lambda: whisper_service.update_policy(
                read=read_policy,
                change=change_policy,
                allow_unsafe_change=allow_unsafe_change,
            )
        )
        if (read_policy is not None or change_policy is not None)
        else load_state()
    )
    if as_json:
        click.echo(
            jsonlib.dumps(
                {
                    "read": state.security_policy.read,
                    "change": state.security_policy.change,
                    "legacy_unsafe_change": state.security_policy.legacy_unsafe_change,
                    "tier3_redline": "unconditionally_denied",
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    words = {"allow": "直接做", "ask": "先问主人", "deny": "拒绝"}
    click.echo(f"只读请求：  {words[state.security_policy.read]}（{state.security_policy.read}）")
    click.echo(f"改动请求：  {words[state.security_policy.change]}（{state.security_policy.change}）")
    if state.security_policy.legacy_unsafe_change:
        click.echo("警告：当前为旧版高危改动放行态（change=allow），建议改回 deny。")
    click.echo("秘密·删除·绕宪：永远拒绝（不可更改）")


@whisper_group.command("verify")
@click.option("--channel", "channel_id", default=None, help="通道编号")
@click.option("--seq", type=int, default=None, help="消息序号")
@click.option("--for-hook", is_flag=True, help="供 UserPromptSubmit 钩子调用并注入三档安全指令")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出（仅非 --for-hook 模式）")
def verify_cmd(
    channel_id: str | None,
    seq: int | None,
    for_hook: bool,
    as_json: bool,
) -> None:
    """核实一条隔空加密来信是否来自本机独立投递账（离线，不联网）。"""
    state = load_state()
    if for_hook:
        # 显式同时传入 --channel 与 --seq 时跳过读 stdin，防止非交互子进程阻塞
        stdin_payload = {} if (channel_id and seq is not None) else _read_hook_stdin_json()
        effective_prompt = (
            _extract_prompt_from_payload(stdin_payload)
            or os.environ.get("FRAGO_HOOK_PROMPT")
            or None
        )
        mine: str | None = (
            _extract_session_id_from_payload(stdin_payload)
            or (os.environ.get("FRAGO_SESSION_ID") or "").strip()
            or None
        )
        if not mine:
            try:
                from frago.session.self_id import resolve_self

                me = resolve_self()
                mine = me.session_id if me and me.certain else None
            except Exception:  # noqa: BLE001
                mine = None
        click.echo(
            whisper_service.verify_for_hook(
                state,
                channel_id=channel_id,
                seq=seq,
                prompt=effective_prompt,
                session_id=mine,
            )
        )
        return

    if not channel_id or seq is None:
        raise click.UsageError("需要同时传 --channel 与 --seq（或使用 --for-hook）")

    verdict = whisper_service.verify_message(state, channel_id, seq)
    if as_json:
        click.echo(
            jsonlib.dumps(
                {
                    "genuine": verdict.genuine,
                    "reason": verdict.reason,
                    "channel_id": channel_id,
                    "seq": seq,
                    "session_id": verdict.session_id,
                    "peer_login": verdict.peer_login,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        raise SystemExit(0 if verdict.genuine else 1)

    click.echo(("核实通过：" if verdict.genuine else "核实没通过：") + verdict.reason)
    if verdict.genuine:
        click.echo("")
        click.echo(state.security_policy.directive())
    raise SystemExit(0 if verdict.genuine else 1)


@whisper_group.command("close")
@click.argument("channel_id")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def close_cmd(channel_id: str, as_json: bool) -> None:
    """关闭通道、删除己方私密 Gist 并永久清零本地全部密钥。"""
    ch = _guard(lambda: whisper_service.close_channel(channel_id))
    if as_json:
        click.echo(
            jsonlib.dumps(
                whisper_service.get_channel_status(ch.channel_id),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    click.echo(f"通道 {ch.channel_id} 已关闭，己方私密 Gist 已删除，全部密钥已清零。")


# 在 `frago whisper` 兼容组上也提供 `add` / `accept` 别名
whisper_group.add_command(open_cmd, name="add")
whisper_group.add_command(join_cmd, name="accept")


@click.group(name="friends", hidden=True)
def friends_group() -> None:
    """好友（Friends）：加懂行的朋友，1 对 1 交流请教、指导彼此的代理干活。

    底层沿用零服务器 GitHub 私密 Gist 端到端加密通道（兼容旧命令 `frago whisper`）。
    """


for _sub_name, _sub_cmd in whisper_group.commands.items():
    friends_group.add_command(_sub_cmd, name=_sub_name)
