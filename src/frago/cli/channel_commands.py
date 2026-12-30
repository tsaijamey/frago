"""Task-ingestion channel management commands.

Maps 1:1 to fields on `TaskIngestionConfig` in init/models.py. All mutations
go through `load_config()` / `save_config()` so the CLI, Web Settings panel,
and init wizard stay in sync on the same JSON file.

After any mutation the user is reminded to restart the server — the
IngestionScheduler only reads config at boot.
"""

from __future__ import annotations

import click

from frago.cli.agent_friendly import AgentFriendlyCommand, AgentFriendlyGroup
from frago.init.config_manager import load_config, save_config
from frago.init.models import Config, TaskIngestionChannel
from frago.recipes.lookup import list_recipe_names, validate_recipe_exists

_RESTART_HINT = (
    "Restart server for changes to take effect:\n  frago server restart"
)


def _find_channel(config: Config, name: str) -> TaskIngestionChannel | None:
    for ch in config.task_ingestion.channels:
        if ch.name == name:
            return ch
    return None


def _print_restart_hint() -> None:
    click.echo()
    click.secho(_RESTART_HINT, fg="cyan")


@click.group(name="channel", cls=AgentFriendlyGroup)
def channel_group() -> None:
    """Manage task ingestion channels (external task sources)."""


@channel_group.command(name="list", cls=AgentFriendlyCommand)
def channel_list() -> None:
    """List configured ingestion channels and global enabled state."""
    config = load_config()
    ti = config.task_ingestion

    state = "enabled" if ti.enabled else "disabled"
    click.secho(f"Task ingestion: {state}", fg="green" if ti.enabled else "yellow")

    if not ti.channels:
        click.echo("No channels configured.")
        click.echo("Add one with: frago channel add <name> --poll <recipe> --notify <recipe>")
        return

    click.echo()
    click.echo(f"{'NAME':<20} {'POLL RECIPE':<30} {'NOTIFY RECIPE':<30} {'INTERVAL':<10}")
    click.echo("-" * 95)
    for ch in ti.channels:
        click.echo(
            f"{ch.name:<20} {ch.poll_recipe:<30} {ch.notify_recipe:<30} {ch.poll_interval_seconds}s"
        )


@channel_group.command(name="add", cls=AgentFriendlyCommand)
@click.argument("name")
@click.option("--poll", "poll_recipe", required=True, help="Recipe that polls for new messages")
@click.option(
    "--notify", "notify_recipe", required=True, help="Recipe that sends replies back"
)
@click.option(
    "--interval",
    "interval",
    type=int,
    default=120,
    show_default=True,
    help="Poll interval in seconds",
)
@click.option(
    "--timeout",
    "timeout",
    type=int,
    default=20,
    show_default=True,
    help="Per-poll timeout in seconds",
)
def channel_add(
    name: str,
    poll_recipe: str,
    notify_recipe: str,
    interval: int,
    timeout: int,
) -> None:
    """Add a new ingestion channel."""
    config = load_config()

    if _find_channel(config, name) is not None:
        raise click.ClickException(f"Channel '{name}' already exists")

    try:
        validate_recipe_exists(poll_recipe)
        validate_recipe_exists(notify_recipe)
    except ValueError as e:
        raise click.ClickException(str(e)) from e

    try:
        new_channel = TaskIngestionChannel(
            name=name,
            poll_recipe=poll_recipe,
            notify_recipe=notify_recipe,
            poll_interval_seconds=interval,
            poll_timeout_seconds=timeout,
        )
    except ValueError as e:
        raise click.ClickException(str(e)) from e

    config.task_ingestion.channels.append(new_channel)
    save_config(config)

    click.secho(f"[OK] Added channel '{name}'", fg="green")
    _print_restart_hint()


@channel_group.command(name="rm", cls=AgentFriendlyCommand)
@click.argument("name")
def channel_rm(name: str) -> None:
    """Remove an ingestion channel."""
    config = load_config()

    channel = _find_channel(config, name)
    if channel is None:
        raise click.ClickException(
            f"Channel '{name}' not found. Use `frago channel list` to see available channels."
        )

    config.task_ingestion.channels = [
        c for c in config.task_ingestion.channels if c.name != name
    ]
    save_config(config)

    click.secho(f"[OK] Removed channel '{name}'", fg="green")
    _print_restart_hint()


@channel_group.command(name="edit", cls=AgentFriendlyCommand)
@click.argument("name")
@click.option("--poll", "poll_recipe", default=None, help="New poll recipe")
@click.option("--notify", "notify_recipe", default=None, help="New notify recipe")
@click.option("--interval", "interval", type=int, default=None, help="New poll interval (seconds)")
@click.option("--timeout", "timeout", type=int, default=None, help="New poll timeout (seconds)")
def channel_edit(
    name: str,
    poll_recipe: str | None,
    notify_recipe: str | None,
    interval: int | None,
    timeout: int | None,
) -> None:
    """Edit an existing channel. Only provided flags are changed."""
    config = load_config()

    channel = _find_channel(config, name)
    if channel is None:
        raise click.ClickException(
            f"Channel '{name}' not found. Use `frago channel list` to see available channels."
        )

    if all(v is None for v in (poll_recipe, notify_recipe, interval, timeout)):
        raise click.ClickException(
            "Nothing to update. Provide at least one of --poll / --notify / --interval / --timeout."
        )

    updates: dict[str, object] = {}
    if poll_recipe is not None:
        try:
            validate_recipe_exists(poll_recipe)
        except ValueError as e:
            raise click.ClickException(str(e)) from e
        updates["poll_recipe"] = poll_recipe
    if notify_recipe is not None:
        try:
            validate_recipe_exists(notify_recipe)
        except ValueError as e:
            raise click.ClickException(str(e)) from e
        updates["notify_recipe"] = notify_recipe
    if interval is not None:
        updates["poll_interval_seconds"] = interval
    if timeout is not None:
        updates["poll_timeout_seconds"] = timeout

    try:
        new_channel = channel.model_copy(update=updates)
        # Re-validate via model construction (catches bad interval/timeout values).
        TaskIngestionChannel.model_validate(new_channel.model_dump())
    except ValueError as e:
        raise click.ClickException(str(e)) from e

    config.task_ingestion.channels = [
        new_channel if c.name == name else c
        for c in config.task_ingestion.channels
    ]
    save_config(config)

    click.secho(f"[OK] Updated channel '{name}'", fg="green")
    _print_restart_hint()


@channel_group.command(name="enable", cls=AgentFriendlyCommand)
def channel_enable() -> None:
    """Enable task ingestion globally."""
    config = load_config()
    if config.task_ingestion.enabled:
        click.echo("Task ingestion is already enabled.")
        return
    config.task_ingestion.enabled = True
    save_config(config)
    click.secho("[OK] Task ingestion enabled", fg="green")
    _print_restart_hint()


@channel_group.command(name="disable", cls=AgentFriendlyCommand)
def channel_disable() -> None:
    """Disable task ingestion globally (channels remain configured)."""
    config = load_config()
    if not config.task_ingestion.enabled:
        click.echo("Task ingestion is already disabled.")
        return
    config.task_ingestion.enabled = False
    save_config(config)
    click.secho("[OK] Task ingestion disabled", fg="green")
    _print_restart_hint()


@channel_group.command(name="recipes", cls=AgentFriendlyCommand)
def channel_recipes() -> None:
    """List installed recipe names (candidates for --poll / --notify)."""
    names = list_recipe_names()
    if not names:
        click.echo("No recipes installed. Put recipes under ~/.frago/recipes/.")
        return
    for name in names:
        click.echo(name)


@channel_group.command(name="card-action", cls=AgentFriendlyCommand)
@click.option(
    "--payload-json",
    required=True,
    help="卡片动作回执 JSON 字符串（传 '-' 从标准输入读取）",
)
@click.option(
    "--server-url",
    default=None,
    help="可选 Frago 服务基址（默认读 FRAGO_BUS_URL；未设置时在本地进程内直接处理）",
)
def channel_card_action_cmd(payload_json: str, server_url: str | None) -> None:
    """Submit an inbound channel interactive card action payload."""
    import asyncio
    import json
    import os
    import sys
    import urllib.error
    import urllib.request

    raw_text = sys.stdin.read() if payload_json.strip() == "-" else payload_json
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise click.ClickException(f"Invalid --payload-json: {exc}") from exc
    if not isinstance(payload, dict):
        raise click.ClickException("--payload-json must decode to a JSON object")

    target_base = (server_url or os.environ.get("FRAGO_BUS_URL") or "").strip().rstrip("/")
    if target_base:
        url = f"{target_base}/api/channels/card-action"
        headers = {"Content-Type": "application/json"}
        token = (os.environ.get("FRAGO_BUS_TOKEN") or "").strip()
        if not token:
            from frago.server.security import read_token

            token = read_token() or ""
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                status_code = int(resp.status)
                result = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            status_code = int(exc.code)
            body_text = exc.read().decode("utf-8", errors="replace")
            try:
                result = json.loads(body_text)
            except json.JSONDecodeError:
                result = {"ok": False, "error_code": f"HTTP_{status_code}", "detail": body_text}
        except urllib.error.URLError as exc:
            raise click.ClickException(f"Failed to reach {url}: {exc}") from exc
    else:
        from frago.server.services.channel_card_coordinator import handle_card_action

        status_code, result = asyncio.run(handle_card_action(payload))

    click.echo(json.dumps(result, ensure_ascii=False))
    if status_code >= 400 or not result.get("ok"):
        sys.exit(1)


@channel_group.group(name="bindings", cls=AgentFriendlyGroup)
def channel_bindings_group() -> None:
    """Inspect or hot-reload channel session/employee/kernel bindings."""


@channel_bindings_group.command(name="get", cls=AgentFriendlyCommand)
@click.argument("channel_name")
@click.option("--json", "as_json", is_flag=True, help="Output JSON.")
def channel_bindings_get(channel_name: str, as_json: bool) -> None:
    """Show default bindings and per-conv/chat/sender rules for a channel."""
    import json

    from frago.server.services.routing.channel_route_resolver import (
        ChannelNotFoundError,
        get_channel_route_resolver,
    )

    resolver = get_channel_route_resolver()
    try:
        data = resolver.get_channel_bindings(channel_name)
    except ChannelNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
        return

    click.echo(f"Channel: {data['channel']}")
    click.echo(f"  default_employee_id : {data['default_employee_id'] or '-'}")
    click.echo(f"  default_agent_kernel: {data['default_agent_kernel'] or '-'}")
    click.echo(f"  default_profile_id  : {data['default_profile_id'] or '-'}")
    bindings = data.get("bindings") or []
    click.echo(f"  bindings ({len(bindings)}):")
    for idx, b in enumerate(bindings):
        click.echo(f"    [{idx}] {json.dumps(b, ensure_ascii=False)}")


@channel_bindings_group.command(name="set", cls=AgentFriendlyCommand)
@click.argument("channel_name")
@click.option("--default-employee", default=None, help="Default employee_id (pass '' to clear)")
@click.option("--default-kernel", default=None, help="Default agent_kernel (pass '' to clear)")
@click.option("--default-profile", default=None, help="Default profile_id (pass '' to clear)")
@click.option(
    "--bindings-json",
    default=None,
    help="JSON array string of binding rules (omit to keep existing bindings)",
)
@click.option("--json", "as_json", is_flag=True, help="Output JSON.")
def channel_bindings_set(
    channel_name: str,
    default_employee: str | None,
    default_kernel: str | None,
    default_profile: str | None,
    bindings_json: str | None,
    as_json: bool,
) -> None:
    """Validate and update channel bindings in config.json with hot reload."""
    import json

    from frago.server.services.routing.channel_route_resolver import (
        ChannelNotFoundError,
        ChannelRouteError,
        get_channel_route_resolver,
    )

    resolver = get_channel_route_resolver()
    try:
        current = resolver.get_channel_bindings(channel_name)
    except ChannelNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc

    if bindings_json is not None:
        try:
            parsed_bindings = json.loads(bindings_json)
        except json.JSONDecodeError as exc:
            raise click.ClickException(f"Invalid --bindings-json: {exc}") from exc
        if not isinstance(parsed_bindings, list):
            raise click.ClickException("--bindings-json must decode to a JSON array")
    else:
        parsed_bindings = current.get("bindings") or []

    next_emp = current["default_employee_id"] if default_employee is None else (default_employee or None)
    next_kernel = current["default_agent_kernel"] if default_kernel is None else (default_kernel or None)
    next_profile = current["default_profile_id"] if default_profile is None else (default_profile or None)

    try:
        updated = resolver.update_channel_bindings(
            channel_name,
            default_employee_id=next_emp,
            default_agent_kernel=next_kernel,
            default_profile_id=next_profile,
            bindings=parsed_bindings,
        )
    except (ChannelNotFoundError, ChannelRouteError) as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(json.dumps(updated, ensure_ascii=False, indent=2))
        return
    click.secho(f"[OK] Updated & hot-reloaded bindings for channel '{channel_name}'", fg="green")


# =============================================================================
# Auto-Inheriting Feishu Collaborative Decision Cloud Doc CLI (frago channel doc)
# =============================================================================


def _resolve_doc_cli_ctx(
    *,
    conv_key: str | None,
    channel: str | None,
    secret_profile: str | None,
    chat_id: str | None,
    chat_type: str | None,
    sender_open_id: str | None,
):
    from frago.channels.doc_cli_service import (
        ChannelDocContextError,
        CrossTenantAccessError,
        resolve_channel_doc_context,
    )

    try:
        return resolve_channel_doc_context(
            explicit_conv_key=conv_key,
            explicit_channel=channel,
            explicit_secret_profile=secret_profile,
            explicit_chat_id=chat_id,
            explicit_chat_type=chat_type,
            explicit_sender_open_id=sender_open_id,
        )
    except (CrossTenantAccessError, ChannelDocContextError) as exc:
        raise click.ClickException(str(exc)) from exc


@channel_group.group(name="doc", cls=AgentFriendlyGroup)
def channel_doc_group() -> None:
    """Create, read back, and surgically update Feishu multi-item decision cloud docs."""


@channel_doc_group.command(name="create", cls=AgentFriendlyCommand)
@click.option("--title", required=True, help="决策云文档标题")
@click.option(
    "--spec-json",
    required=True,
    help="看板 JSON 规格（支持内联 JSON、文件路径，或 '-' 从标准输入读取；需含 items 数组）",
)
@click.option(
    "--editors",
    default=None,
    help="可选：群聊收窄协作者编辑权限的 open_id 列表（逗号分隔）；留空默认全群可编辑勾选",
)
@click.option("--folder-token", default=None, help="可选：指定受管云盘文件夹 folder_token")
@click.option("--conv-key", default=None, help="可选：会话键（默认自动继承 FRAGO_CONV_KEY）")
@click.option("--channel", default=None, help="可选：飞书渠道名（默认自动继承）")
@click.option("--secret-profile", default=None, help="可选：机器人密钥槽位（外部租户禁止越权覆写）")
@click.option("--chat-id", default=None, help="可选：目标会话 chat_id（默认自动继承）")
@click.option("--chat-type", type=click.Choice(["p2p", "group"]), default=None, help="可选：会话形态（默认自动继承）")
@click.option("--sender-open-id", default=None, help="可选：1v1 私聊人类 open_id（默认自动继承）")
@click.option("--json", "as_json", is_flag=True, help="Output structured JSON.")
def channel_doc_create(
    title: str,
    spec_json: str,
    editors: str | None,
    folder_token: str | None,
    conv_key: str | None,
    channel: str | None,
    secret_profile: str | None,
    chat_id: str | None,
    chat_type: str | None,
    sender_open_id: str | None,
    as_json: bool,
) -> None:
    """Create a 3-section inverted-pyramid Feishu decision cloud doc."""
    import json
    import sys
    from pathlib import Path

    from frago.channels.doc_cli_service import run_channel_doc_operation

    raw_spec = spec_json.strip()
    if raw_spec == "-":
        spec_text = sys.stdin.read()
    elif Path(raw_spec).is_file():
        spec_text = Path(raw_spec).read_text(encoding="utf-8")
    else:
        spec_text = raw_spec

    try:
        spec = json.loads(spec_text)
    except json.JSONDecodeError as exc:
        raise click.ClickException(f"Invalid --spec-json: {exc}") from exc

    if isinstance(spec, list):
        spec_obj: dict[str, object] = {"items": spec}
    elif isinstance(spec, dict):
        spec_obj = dict(spec)
    else:
        raise click.ClickException("--spec-json must decode to a JSON object or items array")

    items = spec_obj.get("items")
    if not isinstance(items, list) or not items:
        raise click.ClickException("--spec-json must contain a non-empty 'items' array")

    ctx = _resolve_doc_cli_ctx(
        conv_key=conv_key,
        channel=channel,
        secret_profile=secret_profile,
        chat_id=chat_id,
        chat_type=chat_type,
        sender_open_id=sender_open_id,
    )

    params: dict[str, object] = {
        "title": title,
        "items": items,
    }
    if spec_obj.get("summary_window"):
        params["summary_window"] = str(spec_obj["summary_window"])
    if isinstance(spec_obj.get("overview_columns"), list):
        params["overview_columns"] = spec_obj["overview_columns"]
    if editors:
        params["editors"] = [e.strip() for e in editors.split(",") if e.strip()]
    if folder_token:
        params["folder_token"] = folder_token.strip()

    any_irrev = any(isinstance(it, dict) and bool(it.get("irreversible")) for it in items)
    try:
        res = run_channel_doc_operation("create", ctx=ctx, params=params, irreversible=any_irrev)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if not res.get("doc_available"):
        click.secho(
            f"[DEGRADED:{res.get('degrade_level')}] {res.get('message') or '云文档不可用'} "
            f"(missing_scopes={res.get('missing_scopes')})",
            fg="yellow",
        )
        return
    click.secho(f"[OK] {res.get('title')} ({res.get('degrade_level')})", fg="green")
    click.echo(f"  doc_token: {res.get('doc_token')}")
    click.echo(f"  doc_url  : {res.get('doc_url')}")
    if res.get("entry_message_preview"):
        click.echo("\n--- 建议飞书入口消息 ---")
        click.echo(res["entry_message_preview"])


@channel_doc_group.command(name="read-decisions", cls=AgentFriendlyCommand)
@click.option("--doc-token", default=None, help="目标文档 token（默认自动取当前会话最新活跃决策文档）")
@click.option("--include-comments/--no-comments", default=True, show_default=True, help="是否回读主/子文档评论")
@click.option("--conv-key", default=None, help="可选：会话键（默认自动继承 FRAGO_CONV_KEY）")
@click.option("--channel", default=None, help="可选：飞书渠道名（默认自动继承）")
@click.option("--secret-profile", default=None, help="可选：机器人密钥槽位（外部租户禁止越权覆写）")
@click.option("--chat-id", default=None, help="可选：目标会话 chat_id（默认自动继承）")
@click.option("--chat-type", type=click.Choice(["p2p", "group"]), default=None, help="可选：会话形态（默认自动继承）")
@click.option("--json", "as_json", is_flag=True, help="Output structured JSON.")
def channel_doc_read_decisions(
    doc_token: str | None,
    include_comments: bool,
    conv_key: str | None,
    channel: str | None,
    secret_profile: str | None,
    chat_id: str | None,
    chat_type: str | None,
    as_json: bool,
) -> None:
    """Read back human checkboxes, highlight annotations, edits, and comments."""
    import json

    from frago.channels.doc_cli_service import run_channel_doc_operation

    ctx = _resolve_doc_cli_ctx(
        conv_key=conv_key,
        channel=channel,
        secret_profile=secret_profile,
        chat_id=chat_id,
        chat_type=chat_type,
        sender_open_id=None,
    )
    params: dict[str, object] = {"include_comments": bool(include_comments)}
    if doc_token:
        params["doc_token"] = doc_token.strip()

    try:
        res = run_channel_doc_operation("read_decisions", ctx=ctx, params=params)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        return
    click.echo(
        f"Doc {res.get('doc_token')} (blocks={res.get('total_blocks')}): "
        f"clear={len(res.get('clear_decisions') or [])}, "
        f"strong_auth_required={len(res.get('strong_auth_required_items') or [])}, "
        f"ambiguous={len(res.get('ambiguous_items') or [])}, "
        f"pending={len(res.get('pending_items') or [])}"
    )


@channel_doc_group.command(name="update-item", cls=AgentFriendlyCommand)
@click.option("--item-key", required=True, help="事务编号（如 D1）")
@click.option(
    "--state",
    required=True,
    type=click.Choice(["pending_human", "in_progress", "blocked", "completed", "superseded"]),
    help="新流转状态（自动映射三栏分区）",
)
@click.option("--receipt", required=True, help="反写至事务下方的人话执行回执")
@click.option("--doc-token", default=None, help="目标文档 token（默认自动取当前会话最新活跃决策文档）")
@click.option("--conv-key", default=None, help="可选：会话键（默认自动继承 FRAGO_CONV_KEY）")
@click.option("--channel", default=None, help="可选：飞书渠道名（默认自动继承）")
@click.option("--secret-profile", default=None, help="可选：机器人密钥槽位（外部租户禁止越权覆写）")
@click.option("--chat-id", default=None, help="可选：目标会话 chat_id（默认自动继承）")
@click.option("--chat-type", type=click.Choice(["p2p", "group"]), default=None, help="可选：会话形态（默认自动继承）")
@click.option("--json", "as_json", is_flag=True, help="Output structured JSON.")
def channel_doc_update_item(
    item_key: str,
    state: str,
    receipt: str,
    doc_token: str | None,
    conv_key: str | None,
    channel: str | None,
    secret_profile: str | None,
    chat_id: str | None,
    chat_type: str | None,
    as_json: bool,
) -> None:
    """Non-destructively write an execution receipt and migrate item across the 3 sections."""
    import json

    from frago.channels.doc_cli_service import run_channel_doc_operation

    ctx = _resolve_doc_cli_ctx(
        conv_key=conv_key,
        channel=channel,
        secret_profile=secret_profile,
        chat_id=chat_id,
        chat_type=chat_type,
        sender_open_id=None,
    )
    params: dict[str, object] = {
        "item_key": item_key.strip(),
        "state": state,
        "receipt": receipt,
    }
    if doc_token:
        params["doc_token"] = doc_token.strip()

    try:
        res = run_channel_doc_operation("update_item", ctx=ctx, params=params)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        return
    click.secho(
        f"[OK] {res.get('item_key')} -> {res.get('new_state')} "
        f"(section={res.get('current_section')}, migrated={res.get('migrated')})",
        fg="green",
    )


@channel_doc_group.command(name="attach-subdoc", cls=AgentFriendlyCommand)
@click.option("--item-key", required=True, help="挂载目标事务编号（如 D1）")
@click.option("--title", required=True, help="子文档标题")
@click.option("--content", default=None, help="子文档 Markdown 正文")
@click.option("--content-file", default=None, help="从 Markdown 文件读取子文档正文")
@click.option("--doc-token", default=None, help="主文档 token（默认自动取当前会话最新活跃决策文档）")
@click.option("--conv-key", default=None, help="可选：会话键（默认自动继承 FRAGO_CONV_KEY）")
@click.option("--channel", default=None, help="可选：飞书渠道名（默认自动继承）")
@click.option("--secret-profile", default=None, help="可选：机器人密钥槽位（外部租户禁止越权覆写）")
@click.option("--chat-id", default=None, help="可选：目标会话 chat_id（默认自动继承）")
@click.option("--chat-type", type=click.Choice(["p2p", "group"]), default=None, help="可选：会话形态（默认自动继承）")
@click.option("--json", "as_json", is_flag=True, help="Output structured JSON.")
def channel_doc_attach_subdoc(
    item_key: str,
    title: str,
    content: str | None,
    content_file: str | None,
    doc_token: str | None,
    conv_key: str | None,
    channel: str | None,
    secret_profile: str | None,
    chat_id: str | None,
    chat_type: str | None,
    as_json: bool,
) -> None:
    """Create a linked child subdoc in the same folder with inherited collaborator permissions."""
    import json
    from pathlib import Path

    from frago.channels.doc_cli_service import run_channel_doc_operation

    body_text = ""
    if content_file:
        p = Path(content_file)
        if not p.is_file():
            raise click.ClickException(f"--content-file not found: {content_file}")
        body_text = p.read_text(encoding="utf-8")
    elif content:
        body_text = content
    else:
        raise click.ClickException("Provide either --content or --content-file")

    ctx = _resolve_doc_cli_ctx(
        conv_key=conv_key,
        channel=channel,
        secret_profile=secret_profile,
        chat_id=chat_id,
        chat_type=chat_type,
        sender_open_id=None,
    )
    params: dict[str, object] = {
        "item_key": item_key.strip(),
        "title": title.strip(),
        "content": body_text,
    }
    if doc_token:
        params["doc_token"] = doc_token.strip()

    try:
        res = run_channel_doc_operation("attach_subdoc", ctx=ctx, params=params)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        return
    click.secho(f"[OK] Attached subdoc to {res.get('item_key')}: {res.get('subdoc_url')}", fg="green")


@channel_doc_group.command(name="status", cls=AgentFriendlyCommand)
@click.option("--doc-token", default=None, help="可选：查询指定文档 token")
@click.option("--conv-key", default=None, help="可选：会话键（默认自动继承 FRAGO_CONV_KEY）")
@click.option("--channel", default=None, help="可选：飞书渠道名（默认自动继承）")
@click.option("--secret-profile", default=None, help="可选：机器人密钥槽位（外部租户禁止越权覆写）")
@click.option("--chat-id", default=None, help="可选：目标会话 chat_id（默认自动继承）")
@click.option("--json", "as_json", is_flag=True, help="Output structured JSON.")
def channel_doc_status(
    doc_token: str | None,
    conv_key: str | None,
    channel: str | None,
    secret_profile: str | None,
    chat_id: str | None,
    as_json: bool,
) -> None:
    """Read-only inspection of active decision cloud docs bound to the current channel/chat."""
    import json

    from frago.channels.doc_cli_service import run_channel_doc_operation

    ctx = _resolve_doc_cli_ctx(
        conv_key=conv_key,
        channel=channel,
        secret_profile=secret_profile,
        chat_id=chat_id,
        chat_type=None,
        sender_open_id=None,
    )
    params: dict[str, object] = {}
    if doc_token:
        params["doc_token"] = doc_token.strip()

    try:
        res = run_channel_doc_operation("status", ctx=ctx, params=params)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        return
    active = res.get("active_doc") or res.get("doc")
    if not active:
        click.echo("No active decision cloud doc found for current channel/chat.")
        return
    click.echo(f"Active decision doc: {active.get('title')} ({active.get('doc_token')})")
    click.echo(f"  url   : {active.get('doc_url')}")
    click.echo(f"  counts: {active.get('counts')}")

