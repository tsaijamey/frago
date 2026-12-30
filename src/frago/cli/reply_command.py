"""Reply command — authoritative channel outbound reply CLI.

Implements PM-RELEASE-20261230-FEISHU-OUTBOUND-UNIFY-1 (Step 1):
1. Default zero-param in-session reply (no manual FRAGO_CONV_KEY parsing or
   secret_profile/chat_id wiring):
       frago reply "正在帮你核查日志，约 2 分钟后回报结果。"
       frago reply --text "已完成初筛" --quote
2. Explicit cross-context proactive send (blocked for external_client / unclassified):
       frago reply --to-channel feishu:cli_ops --to-chat oc_xxx "巡检正常"
3. Backward-compatible legacy signature (preserves existing scripts/tests while
   enforcing cross-tenant lock, multi-bot secret_profile auto-completion, and
   Ring 3 guardrails):
       frago reply --channel email --params '{"status": "completed"}'
"""

from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import click

from .agent_friendly import AgentFriendlyCommand

CONFIG_FILE = Path.home() / ".frago" / "config.json"


def _collect_caller_context() -> dict[str, str]:
    from frago.env_registry import session_identity_env

    out: dict[str, str] = {}
    for key in session_identity_env():
        if not key.startswith("FRAGO_"):
            continue
        val = os.environ.get(key)
        if val is not None and val.strip():
            out[key] = val.strip()
    return out


def _resolve_server_base_url(server_url: str | None) -> str:
    explicit = (server_url or os.environ.get("FRAGO_BUS_URL") or "").strip().rstrip("/")
    if explicit:
        return explicit
    # In pytest or when caller monkeypatched CONFIG_FILE away from default home,
    # execute in-process so isolated tests never hit a host daemon.
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return ""
    if CONFIG_FILE != Path.home() / ".frago" / "config.json":
        return ""
    try:
        from frago.server.daemon import get_server_port, is_server_running

        running, _pid = is_server_running()
        if running:
            return f"http://127.0.0.1:{get_server_port()}"
    except Exception:  # noqa: BLE001
        return ""
    return ""


def _post_channel_reply(base_url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    url = f"{base_url}/api/channels/reply"
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    token = (os.environ.get("FRAGO_BUS_TOKEN") or "").strip()
    if not token:
        try:
            from frago.server.security import read_token

            token = read_token() or ""
        except Exception:  # noqa: BLE001
            token = ""
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status_code = int(resp.status)
            body = json.loads(resp.read().decode("utf-8") or "{}")
            return status_code, body if isinstance(body, dict) else {"ok": False, "error": "invalid response"}
    except urllib.error.HTTPError as exc:
        status_code = int(exc.code)
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"ok": False, "error": raw or f"HTTP {status_code}"}
        if isinstance(parsed, dict) and "error" not in parsed and "detail" in parsed:
            parsed["error"] = str(parsed["detail"])
        return status_code, parsed if isinstance(parsed, dict) else {"ok": False, "error": raw}
    except urllib.error.URLError as exc:
        raise click.ClickException(f"Failed to reach {url}: {exc}") from exc


@click.command(name="reply", cls=AgentFriendlyCommand)
@click.argument("message", required=False, default=None)
@click.option(
    "--text",
    "text_opt",
    default=None,
    help="回复正文（也可直接作为位置参数传入，免填通道与会话号）",
)
@click.option(
    "--mode",
    "render_mode",
    type=click.Choice(["auto", "text", "card", "post"], case_sensitive=False),
    default=None,
    help="可选渲染模式（auto / text / card / post）",
)
@click.option(
    "--quote",
    is_flag=True,
    default=False,
    help="引用当轮入站消息发送回复（自动从服务端权威上下文读取 message_id）",
)
@click.option(
    "--to-channel",
    "to_channel",
    default=None,
    help="跨会话主动发送目标通道名（受限外部客户/未分类会话物理禁止跨通道发信）",
)
@click.option(
    "--to-chat",
    "to_chat",
    default=None,
    help="跨会话主动发送目标 chat_id（受限外部客户/未分类会话物理禁止跨会话发信）",
)
@click.option(
    "--channel",
    default=None,
    help="兼容旧版参数：显式指定通道名（须匹配已配置进件通道；仍受跨租户锁死与防静默回落约束）",
)
@click.option(
    "--params",
    "params_str",
    default=None,
    help="兼容旧版参数：透传给通知配方的 JSON 参数对象",
)
@click.option(
    "--server-url",
    default=None,
    help="可选 Frago 服务基址（默认优先 FRAGO_BUS_URL 或本机运行中服务，离线回退进程内权威执行）",
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="以 JSON 结构输出投递回执",
)
def reply_cmd(
    message: str | None,
    text_opt: str | None,
    render_mode: str | None,
    quote: bool,
    to_channel: str | None,
    to_chat: str | None,
    channel: str | None,
    params_str: str | None,
    server_url: str | None,
    as_json: bool,
) -> None:
    """Send an authoritative reply to the current channel session (or an explicit target)."""
    if message and text_opt:
        raise click.ClickException("请不要同时传入位置正文参数与 --text。")

    effective_text = (text_opt if text_opt is not None else (message or ""))

    params: dict[str, Any] = {}
    if params_str is not None:
        try:
            decoded = json.loads(params_str)
        except json.JSONDecodeError as e:
            raise click.ClickException(f"Invalid params JSON: {e}") from e
        if not isinstance(decoded, dict):
            raise click.ClickException("Invalid params JSON: expected a JSON object")
        params = decoded

    legacy_compat = bool(channel is not None or params_str is not None)
    if to_channel and channel and to_channel.strip() != channel.strip():
        raise click.ClickException("--to-channel 与 --channel 不能同时指定不同通道。")

    explicit_channel = (to_channel or channel or "").strip() or None
    explicit_chat = (to_chat or "").strip() or None

    if to_channel or to_chat:
        scope = "cross_context"
    elif legacy_compat and explicit_channel:
        # Legacy --channel may be same-session or cross-context; guard validates against source
        caller_ctx = _collect_caller_context()
        cur_inst = caller_ctx.get("FRAGO_CHANNEL_INSTANCE", "")
        scope = "in_session" if (cur_inst and explicit_channel == cur_inst and not explicit_chat) else "cross_context"
    else:
        scope = "in_session"

    if not legacy_compat and not effective_text.strip() and not params.get("decision_card"):
        raise click.ClickException(
            '请提供回复正文，例如：`frago reply "正在核查日志，稍后同步进展"`。'
        )

    payload: dict[str, Any] = {
        "text": effective_text,
        "scope": scope,
        "conv_key": os.environ.get("FRAGO_CONV_KEY") or None,
        "session_id": os.environ.get("FRAGO_SESSION_ID") or None,
        "channel": explicit_channel,
        "chat_id": explicit_chat,
        "render_mode": render_mode.lower() if render_mode else None,
        "quote": bool(quote),
        "legacy_compat": legacy_compat,
        "params": params,
        "caller_context": _collect_caller_context(),
    }

    target_base = _resolve_server_base_url(server_url)
    if target_base:
        status_code, result = _post_channel_reply(target_base, payload)
    else:
        from frago.server.services.channel_reply_service import handle_channel_reply

        status_code, result = asyncio.run(
            handle_channel_reply(payload, config_path=CONFIG_FILE)
        )

    if status_code >= 400 or not result.get("ok"):
        err_detail = str(result.get("error") or result.get("detail") or "unknown error")
        raise click.ClickException(err_detail)

    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False))
    else:
        ch_out = result.get("channel") or explicit_channel or "channel"
        click.echo(f"Reply sent via {ch_out}")
