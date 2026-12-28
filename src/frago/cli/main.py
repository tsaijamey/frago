#!/usr/bin/env python3
"""
Frago CLI - agent OS command-line interface

Provides backward-compatible CLI interface supporting all original shell script features.
All top-level subcommands are registered lazily via ``AgentFriendlyGroupedGroup`` so
importing ``frago.cli.main`` and running high-frequency commands avoids eager-loading
heavy optional subsystems (FastAPI, agent_driver, CDP, etc.).
"""

import importlib
import sys
from collections import OrderedDict

import click

from frago import __version__

from .agent_friendly import AgentFriendlyGroup, validate_cdp_port

# Command group definitions (by user role)
COMMAND_GROUPS = OrderedDict([
    ("Daily Use", ["start", "calendar", "browser", "desktop", "recipe", "skill", "book", "def", "todo", "context", "view", "server", "serve", "app"]),
    ("Files", ["cp", "mv", "rm"]),
    ("Session & Intelligence", ["session", "agent", "agent-status", "employee", "model-ranking", "usage", "reply", "channel", "daemon", "remote", "assist", "team"]),
    ("Cloud", ["login", "logout", "whoami", "config", "market", "install"]),
    ("Environment", ["init", "doctor", "status", "workspace", "update", "autostart"]),
    ("Developer", ["dev", "init-dirs"]),
])

# Command groups to expand subcommands when already loaded
EXPAND_SUBCOMMANDS = ["browser", "calendar", "recipe", "dev", "session", "app", "usage"]

# Silent aliases: accepted on the command line, absent from --help. The session
# group reads naturally in the plural ("search my sessions"), and an agent that
# guesses `frago sessions search` should land on the command rather than on an
# error page.
COMMAND_ALIASES = {
    "sessions": "session",
}

# Dormant/internal lazy subcommands: accepted when invoked directly, omitted
# from --help, shell completion, and typo-suggestion listings.
HIDDEN_LAZY_SUBCOMMANDS: frozenset[str] = frozenset({"friends", "whisper"})

# Chrome subcommand groups
BROWSER_SUBGROUPS = OrderedDict([
    ("Lifecycle", ["start", "stop", "status"]),
    ("Tab Management", ["list-tabs", "switch-tab", "close-tab"]),
    ("Tab Groups", ["groups", "group-info", "group-close", "group-cleanup", "reset"]),
    ("Page Control", ["navigate", "scroll", "scroll-to", "zoom", "wait"]),
    ("Element Interaction", ["click", "exec-js", "get-title", "get-content"]),
    ("Visual Effects", ["screenshot", "highlight", "pointer", "spotlight", "annotate", "underline", "clear-effects"]),
])

# Lazy top-level subcommand specs: (cmd_name, module_path, attr_name, short_help)
# Kept as a sequence so duplicate names are caught at import time rather than
# silently shadowed by a dict literal or repeated add_command().
_LAZY_COMMAND_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("start", "frago.cli.start_command", "start", "Start frago and open the Web UI in your browser."),
    ("init", "frago.cli.init_command", "init", "Initialize Frago environment"),
    ("init-dirs", "frago.cli.commands", "init", "Initialize Frago user-level directory structure"),
    ("status", "frago.cli.commands", "status", "Check CDP connection status"),
    ("update", "frago.cli.update_command", "update", "Update frago to the latest version"),
    ("cp", "frago.cli.file_commands", "cp_command", "Copy files and directories."),
    ("mv", "frago.cli.file_commands", "mv_command", "Move or rename files and directories."),
    ("rm", "frago.cli.file_commands", "rm_command", "Delete into the system trash instead of destroying the file."),
    ("browser", "frago.cli.browser_commands", "browser_group", "Browser automation"),
    ("desktop", "frago.cli.desktop_commands", "desktop_group", "Drive the virtual desktop stage (recording / demo)."),
    ("extension", "frago.cli.extension_commands", "extension_group", "Browser extension bridge management."),
    ("recipe", "frago.cli.recipe_commands", "recipe_group", "Recipe management command group"),
    ("skill", "frago.cli.skill_commands", "skill_group", "Skill management command group"),
    ("app", "frago.cli.apps_commands", "apps_group", "Built-in session UI components and delivery capabilities (ask, image, ...)"),
    ("agent", "frago.cli.agent_command", "agent", "Intelligent Agent: Execute tasks via a cli-agent session."),
    ("agent-status", "frago.cli.agent_command", "agent_status", "Check Claude CLI authentication status"),
    ("session", "frago.cli.session_commands", "session_group", "Session Management Command Group"),
    ("usage", "frago.cli.usage_commands", "usage_group", "Token 用量账本：日报、覆盖情况、回填。"),
    ("agy-hook", "frago.cli.agy_hook", "agy_hook", "agy 生命周期 hook 的垫片——由 agy 的 hooks.json 调用，不由人直接敲。"),
    ("context", "frago.cli.context_commands", "context_command", "Find where a keyword lives: ``frago context data:<keyword>``."),
    ("view", "frago.cli.view_command", "view", "Content viewer: Markdown / PDF / Code highlighting"),
    ("serve", "frago.cli.serve_command", "serve", "Start the Frago web service GUI."),
    ("server", "frago.cli.server_command", "server_group", "Manage the Frago web service."),
    ("autostart", "frago.cli.autostart_command", "autostart_group", "Manage frago server autostart on system boot."),
    ("workspace", "frago.cli.workspace_commands", "workspace_group", "Manage workspace resources"),
    ("reply", "frago.cli.reply_command", "reply_cmd", "Send a reply through an ingestion channel's notify recipe."),
    ("channel", "frago.cli.channel_commands", "channel_group", "Manage task ingestion channels (external task sources)."),
    ("remote", "frago.cli.remote_commands", "remote_group", "Drive another frago — usually one deployed on a server."),
    ("friends", "frago.cli.whisper_commands", "friends_group", "好友（Friends）：加懂行的朋友，1 对 1 交流请教、指导彼此的代理干活。"),
    ("assist", "frago.cli.team_commands", "assist_group", "远程协助（Remote Assist）：用 10 位协助码连上对方 Frago，手把手代操与排障。"),
    ("team", "frago.cli.team_commands", "team_group", "远程协助兼容别名（同 frago assist）：跟另一个 frago 用户的会话建立远程协助。"),
    ("whisper", "frago.cli.whisper_commands", "whisper_group", "好友兼容别名（同 frago friends）：无服务器 GitHub 私密 Gist 端到端加密通道。"),
    ("daemon", "frago.cli.daemon_commands", "daemon_group", "Manage supervised recipe daemons (long-lived background recipes)."),
    ("user", "frago.cli.user_commands", "user_group", "People who signed in to this server's published pages."),
    ("book", "frago.cli.book_commands", "book_command", "frago built-in knowledge book."),
    ("def", "frago.cli.def_commands", "def_group", "Manage structured knowledge domains."),
    ("calendar", "frago.cli.calendar_commands", "calendar_group", "Manage completed daily affairs in the calendar."),
    ("todo", "frago.cli.todo_commands", "todo_group", "Manage local todos (~/.frago/todo/, one JSON per todo)."),
    ("employee", "frago.cli.employee_commands", "employee_group", "Manage domain employee posts (+R) and role bindings (~R)."),
    ("hook-rules", "frago.cli.hook_rules_commands", "hook_rules_group", "Manage data-driven routing rules for the frago-core engine."),
    ("schedule", "frago.cli.schedule_commands", "schedule_group", "Manage scheduled tasks."),
    ("doctor", "frago.cli.doctor_command", "doctor", "Run read-only bare-machine environment diagnostics."),
    ("login", "frago.cli.cloud_commands", "login_cmd", "登录到 frago Cloud"),
    ("logout", "frago.cli.cloud_commands", "logout_cmd", "退出登录"),
    ("whoami", "frago.cli.cloud_commands", "whoami_cmd", "显示当前登录用户信息"),
    ("profile", "frago.cli.profile_commands", "profile_group", "连接查看与角色绑定。增删改走 WebUI 设置。"),
    ("model-ranking", "frago.cli.model_ranking_commands", "model_ranking_group", "查看本机 Harness 官方订阅实况、每日模型能力效能比排名与分身推荐。"),
    ("config", "frago.cli.cloud_commands", "config_group", "配置管理"),
    ("market", "frago.cli.cloud_commands", "market_group", "Recipe 市场"),
    ("install", "frago.cli.cloud_commands", "install_group", "安装工具"),
)


def _build_lazy_tables() -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    lazy: dict[str, tuple[str, str]] = {}
    helps: dict[str, str] = {}
    for cmd_name, mod_path, attr_name, short_help in _LAZY_COMMAND_SPECS:
        if cmd_name in lazy:
            raise ValueError(f"Duplicate lazy CLI command registration: {cmd_name!r}")
        lazy[cmd_name] = (mod_path, attr_name)
        helps[cmd_name] = short_help
    return lazy, helps


LAZY_SUBCOMMANDS, LAZY_SHORT_HELP = _build_lazy_tables()


class AgentFriendlyGroupedGroup(AgentFriendlyGroup):
    """Agent-friendly lazy grouped command group.

    Combines:
    - LazyGroup: Imports heavy top-level subcommands on demand
    - AgentFriendlyGroup: Enhanced error messages
    - Grouped display: Organize commands by category without triggering full imports
    - Dynamic domain commands: registered def domains become top-level commands
    """

    def __init__(
        self,
        *args,
        lazy_subcommands: dict[str, tuple[str, str]] | None = None,
        lazy_short_help: dict[str, str] | None = None,
        hidden_lazy_subcommands: frozenset[str] | set[str] | None = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.lazy_subcommands: dict[str, tuple[str, str]] = dict(lazy_subcommands or {})
        self.lazy_short_help: dict[str, str] = dict(lazy_short_help or {})
        self.hidden_lazy_subcommands: frozenset[str] = frozenset(
            hidden_lazy_subcommands or ()
        )

    def _builtin_command_names(self) -> list[str]:
        names: list[str] = []
        seen: set[str] = set()
        for name, cmd in self.commands.items():
            if cmd.hidden or name in self.hidden_lazy_subcommands:
                continue
            names.append(name)
            seen.add(name)
        for name in self.lazy_subcommands:
            if name in self.hidden_lazy_subcommands or name in seen:
                continue
            names.append(name)
            seen.add(name)
        return sorted(names)

    def _load_lazy_command(self, cmd_name: str) -> click.Command | None:
        spec = self.lazy_subcommands.get(cmd_name)
        if spec is None:
            return None
        mod_path, attr_name = spec
        module = importlib.import_module(mod_path)
        cmd = getattr(module, attr_name)
        if not isinstance(cmd, click.Command):
            raise TypeError(
                f"Lazy CLI target {mod_path}.{attr_name} is not a click.Command"
            )
        # Cache under the registered name so repeated lookups and introspection
        # against ``self.commands`` observe the resolved command.
        self.commands[cmd_name] = cmd
        return cmd

    def list_commands(self, ctx: click.Context) -> list[str]:
        builtin = self._builtin_command_names()
        try:
            from frago.def_.registry import load_registry
            registered = sorted(load_registry().keys())
            # Exclude names that collide with built-in commands (including hidden)
            builtin_set = set(builtin) | set(self.lazy_subcommands) | set(self.commands)
            dynamic = [n for n in registered if n not in builtin_set]
            return builtin + dynamic
        except Exception:
            return builtin

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        # 1. Built-in commands (already loaded or lazy)
        cmd = super().get_command(ctx, cmd_name)
        if cmd is not None:
            return cmd
        if cmd_name in self.lazy_subcommands:
            return self._load_lazy_command(cmd_name)

        # 2. Silent aliases (out of list_commands / --help)
        alias = COMMAND_ALIASES.get(cmd_name)
        if alias:
            aliased = super().get_command(ctx, alias)
            if aliased is not None:
                return aliased
            if alias in self.lazy_subcommands:
                return self._load_lazy_command(alias)

        # 3. Dynamic registered knowledge domains
        try:
            from frago.def_.registry import load_registry
            registry = load_registry()
            if cmd_name in registry:
                from frago.cli.def_commands import build_command_group
                return build_command_group(cmd_name, registry[cmd_name])
        except Exception:
            pass
        return None

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter):
        """Format command list by groups without eagerly importing all lazy subcommands."""
        # Collect (name, short_help, loaded_cmd_or_none) without triggering imports
        # for unloaded lazy commands so `frago --help` stays fast (<150ms).
        entries: list[tuple[str, str, click.Command | None]] = []
        for subcommand in self.list_commands(ctx):
            loaded = self.commands.get(subcommand)
            if loaded is not None:
                if loaded.hidden:
                    continue
                entries.append(
                    (subcommand, loaded.get_short_help_str(limit=formatter.width), loaded)
                )
            elif subcommand in self.lazy_subcommands:
                if subcommand in self.hidden_lazy_subcommands:
                    continue
                help_str = self.lazy_short_help.get(subcommand, "")
                if len(help_str) > formatter.width:
                    help_str = help_str[: max(0, formatter.width - 3)] + "..."
                entries.append((subcommand, help_str, None))
            else:
                # Dynamic def domain: render lightweight help without importing heavy modules
                entries.append((subcommand, f"Knowledge domain '{subcommand}'", None))

        if not entries:
            return

        # Organize commands by groups
        grouped: OrderedDict[str, list[tuple[str, str, click.Command | None]]] = OrderedDict()
        ungrouped: list[tuple[str, str, click.Command | None]] = []

        for name, help_str, cmd in entries:
            found = False
            for group_name, group_cmds in COMMAND_GROUPS.items():
                if name in group_cmds:
                    grouped.setdefault(group_name, []).append((name, help_str, cmd))
                    found = True
                    break
            if not found:
                ungrouped.append((name, help_str, cmd))

        # Output grouped commands in COMMAND_GROUPS order
        for group_name in COMMAND_GROUPS:
            if group_name not in grouped:
                continue
            group_cmds = grouped[group_name]
            with formatter.section(group_name):
                rows = []
                for name, help_str, cmd in sorted(
                    group_cmds,
                    key=lambda x: COMMAND_GROUPS[group_name].index(x[0]),
                ):
                    if name in EXPAND_SUBCOMMANDS and isinstance(cmd, click.Group):
                        rows.append((name, help_str))
                        rows.extend(self._get_subcommand_rows(ctx, name, cmd))
                    else:
                        rows.append((name, help_str))
                formatter.write_dl(rows)

        # Output ungrouped commands
        if ungrouped:
            with formatter.section("Other"):
                formatter.write_dl([(name, help_str) for name, help_str, _ in ungrouped])

    def _get_subcommand_rows(
        self,
        ctx: click.Context,
        group_name: str,
        group_cmd: click.Group
    ) -> list[tuple[str, str]]:
        """Get subcommand rows for a command group (with indent prefix)"""
        rows = []

        # Create sub-context to get subcommand list
        with ctx.scope() as sub_ctx:
            sub_ctx.info_name = group_name

            # Get all subcommands
            subcmds = {}
            for subcmd_name in group_cmd.list_commands(sub_ctx):
                subcmd = group_cmd.get_command(sub_ctx, subcmd_name)
                if subcmd is None or subcmd.hidden:
                    continue
                subcmds[subcmd_name] = subcmd

            # Chrome command group uses grouped display
            if group_name == "browser" and BROWSER_SUBGROUPS:
                for subgroup_name, subgroup_cmds in BROWSER_SUBGROUPS.items():
                    # Add group label
                    rows.append((f"  [{subgroup_name}]", ""))
                    for subcmd_name in subgroup_cmds:
                        if subcmd_name in subcmds:
                            subcmd = subcmds[subcmd_name]
                            full_name = f"    {group_name} {subcmd_name}"
                            help_str = subcmd.get_short_help_str(limit=55)
                            rows.append((full_name, help_str))
            else:
                # Other command groups use flat display
                for subcmd_name, subcmd in subcmds.items():
                    full_name = f"  {group_name} {subcmd_name}"
                    help_str = subcmd.get_short_help_str(limit=60)
                    rows.append((full_name, help_str))

        return rows


@click.group(
    cls=AgentFriendlyGroupedGroup,
    lazy_subcommands=LAZY_SUBCOMMANDS,
    lazy_short_help=LAZY_SHORT_HELP,
    hidden_lazy_subcommands=HIDDEN_LAZY_SUBCOMMANDS,
    invoke_without_command=True,
)
@click.version_option(version=__version__, prog_name="frago")
@click.option(
    '--gui',
    is_flag=True,
    help='[DEPRECATED] Use "frago server start" instead'
)
@click.option(
    '--gui-background',
    is_flag=True,
    hidden=True,
    help='Internal option: Launch GUI in background mode (for subprocess calls)'
)
@click.option(
    '--debug',
    is_flag=True,
    help='Enable debug mode with verbose logging'
)
@click.option(
    '--timeout',
    type=int,
    default=30,
    help='Set operation timeout in seconds, default 30'
)
@click.option(
    '--host',
    type=str,
    default='127.0.0.1',
    help='Chrome DevTools Protocol host address, default 127.0.0.1'
)
@click.option(
    '--port',
    type=int,
    default=9222,
    callback=validate_cdp_port,
    help='Chrome DevTools Protocol port. Only 9222 (default) and 9223 (agent_os recorder) are allowed.'
)
@click.option(
    '--proxy-host',
    type=str,
    help='Proxy server host (supports HTTP_PROXY/HTTPS_PROXY env vars)'
)
@click.option(
    '--proxy-port',
    type=int,
    help='Proxy server port'
)
@click.option(
    '--proxy-username',
    type=str,
    help='Proxy authentication username'
)
@click.option(
    '--proxy-password',
    type=str,
    help='Proxy authentication password'
)
@click.option(
    '--no-proxy',
    is_flag=True,
    help='Bypass proxy (ignore env vars and proxy config)'
)
@click.option(
    '--target-id',
    type=str,
    help='Specify target tab ID for precise control in multi-tab environments'
)
@click.pass_context
def cli(ctx, gui: bool, gui_background: bool, debug: bool, timeout: int, host: str, port: int,
        proxy_host: str | None, proxy_port: int | None,
        proxy_username: str | None, proxy_password: str | None,
        no_proxy: bool, target_id: str | None):
    """
    Frago - agent OS: the environment your CLI agent runs in

    \b
    Any core plugs in (Claude Code / codex / opencode / agy). On top of it,
    five pillars for the agent:
      - Session companion  hook rules + LightAgent keep it on track (hook-rules, book)
      - Hands & eyes       act in the real environment (browser, desktop, apps, view)
      - Memory & recall    def, context, session search, todo
      - Recipes            once it works, it freezes into code (recipe, daemon, market)
      - Boundaries         beyond this session: agent, channel/reply, remote, schedule
    The Web UI, profiles and market are for people.

    \b
    GUI Mode (deprecated):
      frago --gui    Use 'frago server start' instead
    """
    # Ensure Windows console can emit CJK / symbols in every subcommand,
    # including when invoked via `frago.exe` (whose entry point is `cli`,
    # not `main`, so the wrapper in main() is bypassed).
    _force_utf8_stdio_on_windows()

    # Every subcommand passes through here, which is the only place a single
    # check can cover all of them: the repo venv's frago must not run anything
    # but the packaging path (`server`). See frago.server.launch_guard.
    from frago.server.launch_guard import assert_cli_not_source_checkout
    assert_cli_not_source_checkout(ctx.invoked_subcommand)

    ctx.ensure_object(dict)
    ctx.obj['DEBUG'] = debug
    ctx.obj['TIMEOUT'] = timeout
    ctx.obj['HOST'] = host
    ctx.obj['PORT'] = port
    ctx.obj['PROXY_HOST'] = proxy_host
    ctx.obj['PROXY_PORT'] = proxy_port
    ctx.obj['PROXY_USERNAME'] = proxy_username
    ctx.obj['PROXY_PASSWORD'] = proxy_password
    ctx.obj['NO_PROXY'] = no_proxy
    ctx.obj['TARGET_ID'] = target_id

    # Handle --gui option (deprecated, show migration notice)
    if gui:
        from frago.server.port import resolve_server_port

        server_port = resolve_server_port()
        click.echo("⚠️  The --gui option is deprecated.")
        click.echo("")
        click.echo("Please use the web-based interface instead:")
        click.echo("  frago server            # Start the web server")
        click.echo("  frago server stop       # Stop the web server")
        click.echo("  frago server status     # Check server status")
        click.echo("")
        click.echo(f"Then open http://127.0.0.1:{server_port} in your browser.")
        return

    # Handle --gui-background option (deprecated)
    if gui_background:
        click.echo("⚠️  The --gui-background option is deprecated.")
        click.echo("Please use 'frago server start' instead.")
        return

    # If no subcommand is invoked, enter chat mode
    if ctx.invoked_subcommand is None:
        from frago.cli.chat import start_chat
        start_chat()
        return

    if debug:
        click.echo(f"Debug mode enabled - Host: {host}:{port}, Timeout: {timeout}s")
        if no_proxy:
            click.echo("Proxy disabled (--no-proxy)")
        elif proxy_host and proxy_port:
            click.echo(f"Proxy config: {proxy_host}:{proxy_port}")


# 若回退路径使用 TextIOWrapper 重新包装了外部非 UTF-8 流，保留旧流对象引用，
# 防止旧包装器立即被 GC 析构而关闭共享底层 buffer。
_RETAINED_STDIO_STREAMS: list[object] = []


def _force_utf8_stdio_on_windows() -> None:
    """Ensure sys.stdout/stderr emit UTF-8 on Windows idempotently.

    Japanese/Chinese/Korean Windows editions default console codepage to
    cp932/cp936/cp949, which can't encode the CJK text and box-drawing
    characters frago CLI emits (recipe list tables, def find output, book
    content). English Windows uses cp1252, equally CJK-unfriendly.

    Prefer in-place ``reconfigure()`` so repeated calls (``main()`` followed
    by ``cli()``) never construct a second ``TextIOWrapper`` over the same
    underlying buffer — doing so causes the first wrapper's GC finalizer to
    close the shared buffer, raising ``ValueError: I/O operation on closed
    file.`` on the next write.
    """
    import contextlib
    import io
    import platform
    if platform.system() != "Windows":
        return
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        encoding = (getattr(stream, "encoding", "") or "").lower().replace("_", "-")
        if encoding == "utf-8":
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(OSError, ValueError):
                reconfigure(
                    encoding="utf-8",
                    errors="replace",
                    line_buffering=True,
                    write_through=True,
                )
                new_enc = (getattr(stream, "encoding", "") or "").lower().replace("_", "-")
                if new_enc == "utf-8":
                    continue
        if getattr(stream, "_frago_utf8_wrapped", False):
            continue
        buffer = getattr(stream, "buffer", None)
        if buffer is None:
            continue
        with contextlib.suppress(OSError, ValueError):
            wrapped = io.TextIOWrapper(
                buffer,
                encoding="utf-8",
                errors="replace",
                line_buffering=True,
                write_through=True,
            )
            setattr(wrapped, "_frago_utf8_wrapped", True)
            _RETAINED_STDIO_STREAMS.append(stream)
            setattr(sys, name, wrapped)


def main():
    """CLI entry point"""
    _force_utf8_stdio_on_windows()
    try:
        cli()
    except KeyboardInterrupt:
        click.echo("\nOperation cancelled", err=True)
        sys.exit(1)
    except Exception as e:
        click.echo(f"Error: {e}", err=True)
        sys.exit(1)


if __name__ == '__main__':
    main()
