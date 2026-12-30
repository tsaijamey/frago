#!/usr/bin/env python3
"""
Frago CLI command implementations

Implements all CDP functionality CLI subcommands, maintaining compatibility with original shell scripts.
"""

import atexit
import functools
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from ..browser.cdp.exceptions import CDPError, ChromeCommandError
from .agent_friendly import AgentFriendlyCommand, validate_cdp_port

if TYPE_CHECKING:
    from ..browser.cdp.session import CDPSession


def get_logger():
    from ..browser.cdp.logger import get_logger as _get_logger

    return _get_logger()


def is_landing_page(url: str, title: str = "") -> bool:
    from ..browser.cdp.landing import is_landing_page as _is_landing_page

    return _is_landing_page(url, title)


def create_session(*args, **kwargs):
    from ..browser.cdp.tab_group_manager import create_session as _create_session

    return _create_session(*args, **kwargs)


def route_tab_for_navigate(*args, **kwargs):
    from ..browser.cdp.tab_group_manager import (
        route_tab_for_navigate as _route_tab_for_navigate,
    )

    return _route_tab_for_navigate(*args, **kwargs)

# =============================================================================
# Command usage examples (Agent-friendly output)
# =============================================================================

COMMAND_EXAMPLES = {
    # Chrome subcommands — all tab-operating commands require --group (or FRAGO_CURRENT_RUN env)
    "navigate": [
        "frago browser navigate <url> --group <name>          # reuse the group's current tab",
        "frago browser navigate <url> --group <name> --new    # open another tab in the group",
        "frago browser navigate https://example.com --group research",
        "frago browser navigate https://example.com --group research --wait-for '.content-loaded'",
    ],
    "click": [
        "frago browser click --group <name> <selector>",
        "frago browser click --group research 'button.submit'",
        "frago browser click --group research '#login-btn' --wait-timeout 15",
    ],
    "screenshot": [
        "frago browser screenshot --group <name> <output_file>",
        "frago browser screenshot --group research page.png",
        "frago browser screenshot --group research full.png --full-page --quality 90",
    ],
    "exec-js": [
        "frago browser exec-js --group <name> <script>",
        "frago browser exec-js --group research 'document.title'",
        "frago browser exec-js --group research 'return window.scrollY' --return-value",
        "frago browser exec-js --group research ./script.js  # Load from file",
    ],
    "get-title": [
        "frago browser get-title --group <name>",
        "frago browser get-title --group research",
    ],
    "get-content": [
        "frago browser get-content --group <name> [selector]",
        "frago browser get-content --group research",
        "frago browser get-content --group research 'article.main' --desc 'article-content'",
    ],
    "scroll": [
        "frago browser scroll --group <name> <distance>",
        "frago browser scroll --group research 500",
        "frago browser scroll --group research down",
        "frago browser scroll --group research up",
    ],
    "scroll-to": [
        "frago browser scroll-to --group <name> <selector>",
        "frago browser scroll-to --group research 'article'",
        "frago browser scroll-to --group research --text 'Section Title'",
    ],
    "wait": [
        "frago browser wait --group <name> <seconds>",
        "frago browser wait --group research 2",
    ],
    "zoom": [
        "frago browser zoom --group <name> <factor>",
        "frago browser zoom --group research 1.5",
        "frago browser zoom --group research 1     # Reset to original size",
    ],
    "clear-effects": [
        "frago browser clear-effects --group <name>",
        "frago browser clear-effects --group research",
    ],
    "highlight": [
        "frago browser highlight --group <name> <selector>",
        "frago browser highlight --group research 'button.primary'",
        "frago browser highlight --group research '#target' --color red --width 5",
    ],
    "pointer": [
        "frago browser pointer --group <name> <selector>",
        "frago browser pointer --group research 'button.submit'",
    ],
    "spotlight": [
        "frago browser spotlight --group <name> <selector>",
        "frago browser spotlight --group research '.highlight-me'",
    ],
    "annotate": [
        "frago browser annotate --group <name> <selector> <text>",
        "frago browser annotate --group research 'button' 'Click here'",
        "frago browser annotate --group research '#form' 'Fill this' --position bottom",
    ],
    "underline": [
        "frago browser underline --group <name> <selector>",
        "frago browser underline --group research 'article p'",
        "frago browser underline --group research --text 'Important text'",
    ],
    "groups": [
        "frago browser groups",
        "frago browser groups --json",
    ],
    "start": [
        "frago browser start",
        "frago browser start --headless",
        "frago browser start --keep-alive",
        "frago browser start --width 1920 --height 1080",
    ],
    "stop": [
        "frago browser stop",
    ],
    "list-tabs": [
        "frago browser list-tabs --group <name>",
        "frago browser list-tabs --group research --json",
    ],
    "switch-tab": [
        "frago browser switch-tab --group <name> <tab_id>",
        "frago browser switch-tab --group research ABC123             # point the group at that tab",
        "frago browser switch-tab --group research ABC123 --activate  # and bring it on screen",
    ],
    # Top-level commands
    "status": [
        "frago status",
        "frago browser status  # Equivalent",
    ],
    "init": [
        "frago init",
        "frago init --force",
    ],
    # Chrome command group itself (showing subcommand overview)
    "chrome": [
        "frago browser <command>",
        "frago browser start      # Start browser",
        "frago browser navigate   # Navigate to URL",
        "frago browser groups     # List tab groups",
        "frago browser click      # Click element",
        "frago browser screenshot # Take screenshot",
    ],
    # Frago top-level commands
    "frago": [
        "frago <command>",
        "frago browser start      # Start browser",
        "frago status            # Check CDP connection status",
        "frago server            # Start web server",
    ],
    # Chrome additional
    "close-tab": [
        "frago browser close-tab --group <name> <tab_id>",
    ],
    "detect": [
        "frago browser detect",
    ],
    "group-info": [
        "frago browser group-info <group_name>",
    ],
    "group-close": [
        "frago browser group-close <group_name>",
    ],
    "group-cleanup": [
        "frago browser group-cleanup",
    ],
    "reset": [
        "frago browser reset",
    ],
    # App - built-in session UI components and delivery capabilities
    "app": [
        "frago app list",
        "frago app ask single-choice -q \"问题\" -o \"A|短名|点了会发生什么\"",
        "frago app image /path/to/a.png https://example.com/b.png",
        "frago app mermaid '<mermaid 文本>'",
    ],
    "app/list": [
        "frago app list",
        "frago app list --format json",
    ],
    "app/ask": [
        "frago app ask single-choice -q \"问题\" -o \"A|短名|点了会发生什么\"",
        "frago app ask multi-choice -q \"问题\" -o \"A|短名|点了会发生什么\"",
        "frago app ask text-answer -q \"问题\"",
        "frago app ask choice-and-text -q \"问题\" -o \"A|短名|点了会发生什么\"",
    ],
    "app/image": [
        "frago app image /path/to/1.png /path/to/2.png",
        "frago app image --title \"方案对比\" -i \"/path/to/1.png|图 1\" -i \"https://example.com/2.png|图 2\"",
    ],
    "app/mermaid": [
        "frago app mermaid 'flowchart TD\\n  A --> B'",
        "frago app mermaid --output out.svg 'flowchart TD\\n  A --> B'",
    ],
    "app/use": [
        "frago app use <app> '<输入>'",
        "frago app use mermaid 'flowchart TD\\n  A --> B'",
        "frago app use mermaid --output out.svg 'flowchart TD\\n  A --> B'",
    ],
    # Server
    "server": [
        "frago server",
        "frago server start",
        "frago server --debug",
    ],
    "server/start": [
        "frago server start",
        "frago server start --debug",
    ],
    "server/stop": [
        "frago server stop",
        "frago server stop --force",
    ],
    "server/restart": [
        "frago server restart",
        "frago server restart --force",
    ],
    "server/status": [
        "frago server status",
    ],
    # Recipe
    "recipe": [
        "frago recipe <command>",
        "frago recipe list",
        "frago recipe run <name> --params '{...}'",
        "frago recipe plan <name> --prompt '...'",
        "frago recipe create <name>",
    ],
    "recipe/list": [
        "frago recipe list",
        "frago recipe list --source user --format json",
    ],
    "recipe/info": [
        "frago recipe info <name>",
    ],
    "recipe/run": [
        "frago recipe run <name> --params '{\"key\": \"value\"}'",
        "frago recipe run <name> --params '{...}' --async",
    ],
    "recipe/validate": [
        "frago recipe validate <path>",
        "frago recipe validate ./my-recipe.yaml --strict",
    ],
    "recipe/plan": [
        "frago recipe plan <name> --prompt '<requirement>'",
        "frago recipe plan <name> --prompt-file requirements.txt",
        "frago recipe plan <name> --prompt '...' --type atomic --runtime python",
    ],
    "recipe/create": [
        "frago recipe create <name>",
        "frago recipe create <name> --prompt '<requirement>'",
        "frago recipe create <name> --spec /path/to/spec.md",
    ],
    "recipe/install": [
        "frago recipe install <url>",
    ],
    "recipe/uninstall": [
        "frago recipe uninstall <name>",
        "frago recipe uninstall <name> --source user",
    ],
    "recipe/search": [
        "frago recipe search <query>",
    ],
    "recipe/schedule": [
        "frago recipe schedule <name> --every 1h",
        "frago recipe schedule <name> --cron '0 9 * * *'",
    ],
    "recipe/executions": [
        "frago recipe executions <name>",
    ],
    "recipe/execution": [
        "frago recipe execution <execution_id>",
    ],
    "recipe/cancel": [
        "frago recipe cancel <execution_id>",
    ],
    "recipe/update": [
        "frago recipe update <name>",
    ],
    "recipe/share": [
        "frago recipe share <name>",
    ],
    # Run
    "run": [
        "frago run <command>",
        "frago run list",
        "frago run init '<description>'",
    ],
    "run/init": [
        "frago run init '<description>'",
        "frago run init 'research web scraping'",
    ],
    "run/set-context": [
        "frago run set-context <run_id>",
    ],
    "run/release": [
        "frago run release",
    ],
    "run/list": [
        "frago run list",
        "frago run list --status active --format json",
    ],
    "run/info": [
        "frago run info <run_id>",
    ],
    "run/log": [
        "frago run log --step 'step description' --status success",
    ],
    "run/export": [
        "frago run export <run_id> --format markdown --output report.md",
    ],
    "run/archive": [
        "frago run archive <run_id>",
    ],
    "run/delete": [
        "frago run delete <run_id> --force",
    ],
    "run/discover": [
        "frago run discover",
    ],
    "run/insights": [
        "# READ-ONLY: insight 写入已退役，沉淀改用 frago <域名> save",
        "frago run insights                                   # list current domain",
        "frago run insights --domain twitter --query 'API'     # search payloads",
    ],
    "run/find": [
        "frago run find <keyword>",
        "frago run find twitter --limit 5",
    ],
    # Session
    "session": [
        "frago session <command>",
        "frago session list",
        "frago session show <id>",
    ],
    "session/self": [
        "frago session self",
        "frago session self --json",
        'frago todo add "..." --session "$(frago session self)"',
    ],
    "session/list": [
        "frago session list",
        "frago session list --status running --limit 10",
    ],
    "session/show": [
        "frago session show <session_id>",
        "frago session show <id> --format timeline",
    ],
    "session/watch": [
        "frago session watch <session_id> --follow",
    ],
    "session/clean": [
        "frago session clean --before 7d --dry-run",
    ],
    "session/delete": [
        "frago session delete <session_id> --force",
    ],
    "session/sync": [
        "frago session sync",
    ],
    # Agent
    "agent": [
        "frago agent '<prompt>'",
        "frago agent 'fix the login bug' --model sonnet",
    ],
    "agent-status": [
        "frago agent-status",
    ],
    # Schedule
    "schedule": [
        "frago schedule <command>",
        "frago schedule list",
    ],
    "schedule/add": [
        "frago schedule add <recipe> --every 1h",
        "frago schedule add --cron '0 9 * * *' --prompt 'daily check'",
    ],
    "schedule/list": [
        "frago schedule list",
    ],
    "schedule/remove": [
        "frago schedule remove <schedule_id>",
    ],
    "schedule/toggle": [
        "frago schedule toggle <schedule_id>",
    ],
    "schedule/history": [
        "frago schedule history <schedule_id>",
    ],
    "schedule/run": [
        "frago schedule run <schedule_id>",
    ],
    # Autostart
    "autostart": [
        "frago autostart <command>",
    ],
    "autostart/enable": [
        "frago autostart enable",
    ],
    "autostart/disable": [
        "frago autostart disable",
    ],
    "autostart/status": [
        "frago autostart status",
    ],
    # Workspace
    "workspace": [
        "frago workspace <command>",
    ],
    "workspace/list": [
        "frago workspace list",
    ],
    "workspace/set-scan-roots": [
        "frago workspace set-scan-roots ~/repos ~/projects",
    ],
    "workspace/collect": [
        "frago workspace collect",
        "frago workspace collect --dry-run",
    ],
    "workspace/pending": [
        "frago workspace pending",
    ],
    # Other top-level
    "update": [
        "frago update",
        "frago update --check",
    ],
    "view": [
        "frago view <file>",
        "frago view report.md --theme dark",
    ],
    "book": [
        "frago book",
        "frago book <topic>",
        "frago book chrome-usage --brief",
    ],
    "reply": [
        'frago reply "正在核查日志，约 2 分钟后同步结果"',
        'frago reply --text "已完成初筛" --quote',
        'frago reply --to-channel feishu:<app_id> --to-chat oc_xxx "巡检正常"',
    ],
    # Channel (task ingestion channel CRUD)
    "channel": [
        "frago channel <command>",
        "frago channel list",
    ],
    "channel/list": [
        "frago channel list",
    ],
    "channel/add": [
        "frago channel add <name> --poll <recipe> --notify <recipe>",
        "frago channel add feishu --poll feishu_stream_messages --notify feishu_send_message --interval 10",
    ],
    "channel/rm": [
        "frago channel rm <name>",
    ],
    "channel/edit": [
        "frago channel edit <name> --interval 300",
        "frago channel edit <name> --notify new_notify_recipe",
    ],
    "channel/enable": [
        "frago channel enable",
    ],
    "channel/disable": [
        "frago channel disable",
    ],
    "channel/recipes": [
        "frago channel recipes  # list installed recipes usable for channels",
    ],
    "serve": [
        "frago serve  # deprecated, use 'frago server'",
    ],
    # Cloud
    "login": [
        "frago login",
    ],
    "logout": [
        "frago logout",
    ],
    "whoami": [
        "frago whoami",
        "frago whoami --refresh",
    ],
    "config": [
        "frago config <command>",
    ],
    "config/get": [
        "frago config get <key>",
    ],
    "config/set": [
        "frago config set <key> <value>",
    ],
    "config/list": [
        "frago config list",
    ],
    "market": [
        "frago market <command>",
    ],
    "market/search": [
        "frago market search <query>",
    ],
    "market/info": [
        "frago market info <name>",
    ],
    "market/install": [
        "frago market install <name>",
    ],
    "market/list": [
        "frago market list",
    ],
    "market/uninstall": [
        "frago market uninstall <name>",
    ],
    "install": [
        "frago install <command>",
    ],
    "install/claude-code": [
        "frago install claude-code",
    ],
    "install/check-update": [
        "frago install check-update",
    ],
    # Def
    "def": [
        "frago def <command>",
        "frago def list",
    ],
    "def/add": [
        "frago def add <name> --purpose '...' --schema '{...}'",
    ],
    "def/list": [
        "frago def list",
    ],
    "def/remove": [
        "frago def remove <name>",
    ],
    # Hook-rules — frago-core routing rules engine (spec 20260419-hook-rules-engine)
    "hook-rules": [
        "frago hook-rules <command>",
        "frago hook-rules list",
        "frago hook-rules list --source=agent",
    ],
    "hook-rules/list": [
        "frago hook-rules list",
        "frago hook-rules list --source=agent --show-disabled",
        "frago hook-rules list --event=PreToolUse",
    ],
    "hook-rules/add": [
        "frago hook-rules add --rule='{\"id\":\"agent-<name>\",\"event\":\"UserPromptSubmit\",\"match\":{\"type\":\"prompt_contains\",\"value\":\"<kw>\"},\"action\":{\"type\":\"inject_book_topic\",\"topic\":\"<topic>\"}}'",
        "See `frago book hook-rules-authoring` for schema and examples.",
    ],
    "hook-rules/show": [
        "frago hook-rules show <rule_id>",
    ],
    "hook-rules/remove": [
        "frago hook-rules remove <rule_id>",
    ],
    "hook-rules/disable": [
        "frago hook-rules disable <rule_id>",
    ],
    "hook-rules/enable": [
        "frago hook-rules enable <rule_id>",
    ],
    "hook-rules/validate": [
        "frago hook-rules validate",
    ],
    # agy lifecycle hook shim — called by agy's hooks.json, not by hand
    "agy-hook": [
        'echo \'{"conversationId":"test","workspacePaths":["/tmp"]}\' | frago agy-hook --event SessionStart',
        'echo \'{"toolCall":{"name":"run_command","args":{"CommandLine":"ls"}}}\' | frago agy-hook --event PreToolUse',
    ],
    # Skill
    "skill": [
        "frago skill <command>",
    ],
    "skill/list": [
        "frago skill list",
    ],
    # Thread — timeline thread organization (spec 20260418-thread-organization)
    "thread": [
        "frago thread <command>",
        "frago thread list",
        "frago thread info <thread_id>",
    ],
    "thread/list": [
        "frago thread list",
        "frago thread list --status active --limit 10",
    ],
    "thread/search": [
        "frago thread search <query>",
        "frago thread search 报销",
        "frago thread search \"\" --task-id t_123",
    ],
    "thread/info": [
        "frago thread info <thread_id>",
        "frago thread info 01HW001 --json",
    ],
    "thread/peek": [
        "frago thread peek <thread_id>",
        "frago thread peek 01HW001",
    ],
    "thread/close": [
        "frago thread close <thread_id>",
    ],
    "thread/open": [
        "frago thread open <thread_id>",
    ],
    "thread/bind-run": [
        "frago thread bind-run <thread_id> <run_instance_id>",
    ],
    "thread/tag": [
        "frago thread tag <thread_id> <tag>",
    ],
    "thread/set-summary": [
        "frago thread set-summary <thread_id> <summary>",
    ],
    # Timeline — unified event timeline (spec 20260418-timeline-event-coverage)
    "timeline": [
        "frago timeline <command>",
        "frago timeline tail --thread <thread_id>",
        "frago timeline view --recent 24h",
    ],
    "timeline/tail": [
        "frago timeline tail --thread <thread_id> --limit 20",
        "frago timeline tail --data-type task_state --task-id <id>",
        "frago timeline tail --origin internal",
    ],
    "timeline/trace": [
        "frago timeline trace <entry_id>",
    ],
    "timeline/search": [
        "frago timeline search --task-id <id>",
        "frago timeline search --data-type thought --subkind reflection",
    ],
    "timeline/view": [
        "frago timeline view --recent 24h",
        "frago timeline view --recent 1h --full",
    ],
    "timeline/task-status": [
        "frago timeline task-status <task_id>",
    ],
    "timeline/append": [
        "frago timeline append --origin internal --subkind pa --data-type thought --thread <id> --event \"...\"",
        "frago timeline append --origin internal --subkind observation --data-type os_event --data '{\"kind\":\"state_change\"}'",
    ],
    # Task — hand-adjust task state via timeline-aware override
    "task": [
        "frago task <command>",
        "frago task mark <task_id> <status>",
    ],
    "task/mark": [
        "frago task mark <task_id> completed --reason \"manual cleanup\"",
        "frago task mark <task_id> failed --error \"zombie killed\"",
    ],
    # init-dirs — user-level directory bootstrap (distinct from top-level `init`)
    "init-dirs": [
        "frago init-dirs",
        "frago init-dirs --force",
    ],
    # Agent subcommands (the bare `agent` group default runs a one-shot prompt)
    "agent/start": [
        "frago agent start <agent_type>",
        "frago agent start claude --name my-session",
    ],
    "agent/stop": [
        "frago agent stop <name>",
    ],
    "agent/attach": [
        "frago agent attach",
        "frago agent attach --conv-key <key> --files a.py,b.py",
    ],
    "agent/send": [
        "frago agent send <name> '<prompt>'",
        "frago agent send my-session 'continue the task'",
    ],
    "agent/peek": [
        "frago agent peek <name>",
    ],
    "agent/ls": [
        "frago agent ls",
    ],
    # Daemon — supervised long-lived recipes
    "daemon": [
        "frago daemon <command>",
        "frago daemon ls",
        "frago daemon status",
    ],
    "daemon/enable": [
        "frago daemon enable <recipe>",
        "frago daemon enable <recipe> --restart-policy on-failure --max-backoff 60",
    ],
    "daemon/disable": [
        "frago daemon disable <recipe>",
    ],
    "daemon/restart": [
        "frago daemon restart <recipe>",
    ],
    "daemon/ls": [
        "frago daemon ls",
    ],
    "daemon/status": [
        "frago daemon status",
    ],
    # Todo — local todo store
    "todo": [
        "frago todo <command>",
        "frago todo list",
        "frago todo add '<title>'",
        "frago todo --how-to",
    ],
    "todo/add": [
        "frago todo add '<title>'",
        "frago todo add 'fix bug' --priority high --tag work",
        "frago todo add '<title>' --context '<背景/停在哪>' --done-when '<可判定的完成条件>'",
    ],
    "todo/log": [
        "frago todo log <ref> '<这次做了什么、卡在哪、下一步>'",
        "frago todo log <ref> '<进展>' --status doing",
    ],
    "todo/how-to": [
        "frago todo --how-to",
    ],
    "todo/done": [
        "frago todo done <ref>",
    ],
    "todo/edit": [
        "frago todo edit <ref> --priority high",
        "frago todo edit <ref> --status doing --tag urgent",
    ],
    "todo/rm": [
        "frago todo rm <ref>",
    ],
    "todo/show": [
        "frago todo show <ref>",
    ],
    "todo/list": [
        "frago todo list",
        "frago todo list --status active --priority high --tag work",
    ],
    "todo/next": [
        "frago todo next",
    ],
    "todo/schema": [
        "frago todo schema",
    ],
    # Extension — native messaging bridge internals (MVP aliases live under chrome)
    "extension": [
        "frago extension <command>",
        "frago extension status",
        "frago extension install",
    ],
    "extension/daemon": [
        "frago extension daemon",
        "frago extension daemon --sock /path/to/bridge.sock",
    ],
    "extension/native-host": [
        "frago extension native-host",
        "frago extension native-host --sock /path/to/bridge.sock",
    ],
    # Hook-rules additional maintenance subcommands
    "hook-rules/prune": [
        "frago hook-rules prune",
        "frago hook-rules prune --dry-run",
    ],
    "hook-rules/stats": [
        "frago hook-rules stats",
        "frago hook-rules stats --source agent",
    ],
}


def print_usage(func):
    """
    Decorator: Print usage examples before command execution

    Helps AI Agents understand correct command usage when tracking output.
    """
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        # Infer command name from function name (underscore to hyphen)
        cmd_name = func.__name__.replace('_', '-')
        # Special mappings
        name_map = {
            "click-element": "click",
            "execute-javascript": "exec-js",
            "browser-start": "browser",
            "init-dirs": "init",
        }
        cmd_name = name_map.get(cmd_name, cmd_name)

        examples = COMMAND_EXAMPLES.get(cmd_name)
        if examples:
            click.echo(f"[Usage] {examples[0]}")
            for ex in examples[1:]:
                click.echo(f"        {ex}")
            click.echo("")  # Empty line separator

        return func(*args, **kwargs)
    return wrapper

# =============================================================================
# Custom parameter types (with friendly error messages and usage examples)
# =============================================================================


class ScrollDistanceType(click.ParamType):
    """Scroll distance parameter type, supports pixel values or up/down aliases"""
    name = "distance"

    def convert(self, value, param, ctx):
        # Support up/down aliases
        aliases = {"up": -500, "down": 500, "page-up": -800, "page-down": 800}
        if isinstance(value, str) and value.lower() in aliases:
            return aliases[value.lower()]

        try:
            return int(value)
        except (ValueError, TypeError):
            self.fail(
                f"'{value}' is not a valid scroll distance.\n\n"
                "Correct usage:\n"
                "  frago scroll 500       # Scroll down 500 pixels\n"
                "  frago scroll -300      # Scroll up 300 pixels\n"
                "  frago scroll down      # Scroll down 500 pixels (alias)\n"
                "  frago scroll up        # Scroll up 500 pixels (alias)\n"
                "  frago scroll-to 'selector'  # Scroll to element",
                param,
                ctx,
            )


class ZoomFactorType(click.ParamType):
    """Zoom factor parameter type"""
    name = "factor"

    def convert(self, value, param, ctx):
        try:
            factor = float(value)
            if factor <= 0:
                raise ValueError("Must be greater than 0")
            return factor
        except (ValueError, TypeError):
            self.fail(
                f"'{value}' is not a valid zoom factor.\n\n"
                "Correct usage:\n"
                "  frago zoom 1.5    # Zoom to 150%\n"
                "  frago zoom 0.8    # Zoom to 80%\n"
                "  frago zoom 1      # Reset to original size",
                param,
                ctx,
            )


class WaitSecondsType(click.ParamType):
    """Wait seconds parameter type"""
    name = "seconds"

    def convert(self, value, param, ctx):
        try:
            seconds = float(value)
            if seconds < 0:
                raise ValueError("Cannot be negative")
            return seconds
        except (ValueError, TypeError):
            self.fail(
                f"'{value}' is not a valid wait time.\n\n"
                "Correct usage:\n"
                "  frago wait 2      # Wait 2 seconds\n"
                "  frago wait 0.5    # Wait 0.5 seconds",
                param,
                ctx,
            )


# Instantiate custom types
SCROLL_DISTANCE = ScrollDistanceType()
ZOOM_FACTOR = ZoomFactorType()
WAIT_SECONDS = WaitSecondsType()


# Global options default configuration
GLOBAL_OPTIONS = {
    'debug': False,
    'timeout': 30,
    'host': '127.0.0.1',
    'port': 9222
}


def _format_ts() -> str:
    """Format current timestamp"""
    return datetime.now().strftime("%Y-%m-%d:%H-%M-%S")


def _get_projects_dir() -> Path:
    """
    Get projects directory

    Uses ~/.frago/projects/
    """
    return Path.home() / ".frago" / "projects"


def _get_run_dir() -> Path:
    """
    Get current run directory

    Uses active run context if available, otherwise uses projects/.tmp/
    """
    frago_home = Path.home() / ".frago"
    projects_dir = _get_projects_dir()

    try:
        from ..run.context import ContextManager
        ctx_mgr = ContextManager(frago_home, projects_dir)
        context = ctx_mgr.get_current_run()
        return projects_dir / context.run_id
    except Exception:
        # No run context, use .tmp directory
        tmp_dir = projects_dir / ".tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        return tmp_dir


def _print_msg(
    status: str,
    message: str,
    action_type: str = "other",
    log_data: dict[str, Any] | None = None
) -> None:
    """
    Print formatted message and automatically write to run log

    Args:
        status: Status (success/error/warning/debug)
        message: Message content
        action_type: Action type (navigation/interaction/screenshot/extraction/other)
        log_data: Additional log data
    """
    # JS-side UTF-16 truncation can leave lone surrogates in extracted text;
    # they crash utf-8 encoding on echo and on log write, so sanitize here.
    message = message.encode("utf-8", errors="replace").decode("utf-8")
    click.echo(f"{_format_ts()}, {status}, {message}")

    # Auto write to run log
    from ..run import run_log_adapter

    run_log_adapter.write_run_log(_get_run_dir(), message, status, action_type, log_data)


def group_option(fn):
    """Shared --group/-g option for all tab-operating commands."""
    return click.option(
        '--group', '-g',
        type=str,
        default=None,
        help='Tab group name (also reads FRAGO_CURRENT_RUN env)',
    )(fn)


def _print_dom_features(features: dict) -> None:
    """Print DOM features summary"""
    if not features:
        return

    # Build feature summary
    body_attrs = []
    if features.get('body_class'):
        body_attrs.append(f"class=\"{features['body_class']}\"")
    if features.get('body_id'):
        body_attrs.append(f"id=\"{features['body_id']}\"")
    body_str = ', '.join(body_attrs) if body_attrs else '(none)'

    elements = f"{features.get('forms', 0)} forms, {features.get('buttons', 0)} buttons, {features.get('links', 0)} links, {features.get('inputs', 0)} inputs"

    _print_msg("success", f"Page title: {features.get('title', '(none)')}")
    _print_msg("success", f"Body attrs: {body_str}")
    _print_msg("success", f"Element stats: {elements}")

    # Output scroll position and visible content
    scroll_y = features.get('scroll_y', 0)
    _print_msg("success", f"Scroll position: scrollY={scroll_y}px")

    if features.get('visible_content'):
        _print_msg("success", f"Visible content: {features['visible_content']}")


# Post-action perception lives in run/perception.py; the CLI only injects
# its output renderer.  Call sites keep using _do_perception(session, desc).
def _do_perception(*args, **kwargs):
    from ..run import perception

    return perception.do_perception(*args, printer=_print_dom_features, **kwargs)


def _get_run_screenshots_dir() -> Path:
    """Get screenshots directory (run context or .tmp)"""
    run_dir = _get_run_dir()
    screenshots_dir = run_dir / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    return screenshots_dir


# =============================================================================
# Tab management helpers
# =============================================================================

def _get_current_target_id(session: "CDPSession") -> str | None:
    """Extract target ID from the current WebSocket connection URL."""
    ws_url = getattr(session, '_ws_url', None)
    if ws_url:
        # ws URL format: ws://host:port/devtools/page/TARGET_ID
        parts = ws_url.rstrip('/').split('/')
        if parts:
            return parts[-1]
    return None


def _group_occupancy(ctx, group_name: str) -> str:
    """"3/5 tabs" for a group — how close it is to its ceiling.

    Printed on every navigate so an agent sees the ceiling coming
    instead of being surprised by it on the call that fails.
    """
    try:
        from ..browser.cdp.tab_group_manager import TabGroupManager
        tgm = TabGroupManager(host=ctx.obj['HOST'], port=ctx.obj['PORT'])
        g = tgm.get_group(group_name)
        if not g:
            return "new group"
        return f"{len(g.tabs)}/{g.max_tabs} tabs"
    except Exception:
        return "?"


def _handle_chrome_command_error(e: ChromeCommandError) -> None:
    """Format and print a ChromeCommandError, then exit.

    The context is printed, not just logged: for GROUP_TAB_LIMIT it
    carries the list of tabs that are in the way and the exact commands
    that clear it. An error an agent cannot act on is a dead end.
    """
    _print_msg("error", f"{e.code}: {e.message}", "chrome", e.context)
    for tab in e.context.get("tabs", []):
        if isinstance(tab, dict):
            mark = "*" if tab.get("current") else " "
            tid = str(tab.get("tab_id", ""))
            click.echo(f"  {mark} [{tid[:12]}] {tab.get('title') or tab.get('url', '')}")
    for line in e.context.get("remedies", []):
        click.echo(f"  → {line}")
    sys.exit(1)


def _check_landing_page_protection(session: "CDPSession", ctx=None) -> None:
    """Block operations on the landing page tab.

    Compares the session's current target_id against the landing page.
    Raises ChromeCommandError with LANDING_PAGE_PROTECTED if matched.
    """
    # Landing page must exist for protection comparison (cheap check)
    if ctx:
        _ensure_landing_page(ctx.obj['HOST'], ctx.obj['PORT'])

    try:
        current_id = _get_current_target_id(session)
        if not current_id:
            return
        landing_id = session.get_landing_page_target_id()
        if landing_id and current_id == landing_id:
            raise ChromeCommandError(
                code="LANDING_PAGE_PROTECTED",
                message="landing page is protected and cannot be operated on",
            )
    except ChromeCommandError:
        raise
    except Exception:
        pass  # Best-effort — don't block if detection fails


def _ensure_landing_page(host: str, port: int) -> None:
    """Ensure the landing page tab exists (auto-restore if missing). Best-effort."""
    try:
        from ..browser.cdp.tab_group_manager import TabGroupManager
        TabGroupManager(host=host, port=port).ensure_landing_page()
    except Exception:
        get_logger().warning("Failed to ensure landing page", exc_info=True)


# Fallback sweep throttle: at most one expired-group scan per minute.
EXPIRY_SWEEP_THROTTLE_SECONDS = 60

_expiry_sweep_registered = False


def _register_expiry_sweep(host: str, port: int) -> None:
    """Register the end-of-process expired-group fallback sweep (once)."""
    global _expiry_sweep_registered
    if _expiry_sweep_registered:
        return
    _expiry_sweep_registered = True
    atexit.register(_maybe_sweep_expired_groups, host, port)


def _maybe_sweep_expired_groups(host: str, port: int) -> None:
    """Reclaim expired groups at process exit, throttled to once per minute.

    Fallback for when the frago server (whose TabCleanupService normally
    handles this) is not running. Throttle marker is a file next to the
    group state file; reading its mtime is cheaper than any HTTP call.
    """
    from ..browser.cdp import tab_group_manager as tgm_mod

    marker = tgm_mod.STATE_FILE.parent / "last_expiry_sweep"
    try:
        if time.time() - marker.stat().st_mtime < EXPIRY_SWEEP_THROTTLE_SECONDS:
            return
    except OSError:
        pass  # No marker yet — proceed with the sweep

    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except Exception:
        # Better to over-scan than to skip: sweep anyway, but leave a trace.
        get_logger().warning("Failed to update expiry sweep marker", exc_info=True)

    try:
        tgm_mod.TabGroupManager(host=host, port=port).cleanup_expired_groups_http()
    except Exception:
        get_logger().warning("Expired group sweep failed", exc_info=True)


def _touch_active_tab(session: "CDPSession", host: str, port: int) -> None:
    """Update last_activity timestamp for the currently connected tab."""
    try:
        from ..browser.cdp.tab_manager import TabManager
        tab_id = _get_current_target_id(session)
        if tab_id:
            tab_mgr = TabManager(host=host, port=port)
            tab_mgr.touch_tab(tab_id)
            tab_mgr._save_state()
    except Exception:
        get_logger().warning("Failed to touch active tab", exc_info=True)


@click.command('navigate', cls=AgentFriendlyCommand)
@click.argument('url')
@click.option(
    '--group', '-g',
    type=str,
    default=None,
    help='Tab group name for agent isolation (also reads FRAGO_CURRENT_RUN env)'
)
@click.option(
    '--wait-for',
    type=str,
    help='Wait for selector to appear before returning'
)
@click.option(
    '--load-timeout',
    type=float,
    default=30,
    help='Page load timeout in seconds, default 30'
)
@click.option(
    '--no-border',
    is_flag=True,
    default=False,
    help='Disable viewport border indicator (for interactive UIs)'
)
@click.option(
    '--new', '-n', 'open_new',
    is_flag=True,
    default=False,
    help="Open another tab inside this group instead of reusing its "
         "current one. A group holds at most 5 tabs; past that the "
         "command fails and lists what is open so you can close one."
)
@click.pass_context
@print_usage
def navigate(ctx, url: str, group: str | None = None, wait_for: str | None = None, load_timeout: float = 30, no_border: bool = False, open_new: bool = False):
    """Navigate to URL and get page features after loading

    \b
    Without --new the group's *current* tab is reused — the last tab this
    group navigated or switched to, not whatever tab the browser happens
    to be showing. A person may be looking at their own page while the
    agent works; that page is never the one that gets replaced.
    """
    try:
        # navigate does its own tab routing, so skip group enforcement here
        with create_session(ctx, require_group=False) as session:
            # Landing page must exist before tab routing (cheap check)
            _ensure_landing_page(ctx.obj['HOST'], ctx.obj['PORT'])

            # Disable viewport border if requested
            if no_border:
                session.auto_viewport_border = False

            # Tab routing: reuse the group's current tab, or open a new
            # one in the same group (group enforced here)
            resolved_group = None
            if not ctx.obj.get('TARGET_ID'):
                target_id, resolved_group = route_tab_for_navigate(
                    ctx, session, url, group=group, new=open_new)
                if target_id:
                    current_id = _get_current_target_id(session)
                    if target_id != current_id:
                        session.disconnect()
                        session.config.target_id = target_id
                        session.connect()

            # 1. Navigate
            session.navigate(url)
            _print_msg("success", f"Navigated to {url}", "navigation", {"url": url})

            # Persist current target_id for non-navigate commands
            if resolved_group:
                try:
                    from ..browser.cdp.tab_group_manager import TabGroupManager
                    tgm = TabGroupManager(host=ctx.obj['HOST'], port=ctx.obj['PORT'])
                    actual_target = _get_current_target_id(session)
                    if actual_target:
                        tgm.set_current_target(resolved_group, actual_target)
                except Exception:
                    pass

            # Print group context (always present — enforced by _route_tab_for_navigate)
            if resolved_group:
                _print_msg("success",
                           f"Tab group: {resolved_group} "
                           f"({_group_occupancy(ctx, resolved_group)})",
                           "navigation", {"group": resolved_group})

            # 2. Wait for page load
            session.wait_for_load(timeout=load_timeout)
            _print_msg("success", "Page load complete", "navigation")

            # 3. If selector specified, wait for it
            if wait_for:
                session.wait_for_selector(wait_for)
                _print_msg("success", f"Selector ready: {wait_for}", "navigation", {"selector": wait_for})

            # 4. Perception: get DOM features (delay 2s for dynamic content)
            _do_perception(session, f"navigate-{url}", delay=2.0)

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Navigation failed: {e}", "navigation", {"url": url, "error": str(e)})
        sys.exit(1)


@click.command('click', cls=AgentFriendlyCommand)
@click.argument('selector')
@click.option(
    '--wait-timeout',
    type=int,
    default=10,
    help='Wait timeout for element to appear (seconds)'
)
@click.option(
    '--precise',
    is_flag=True,
    default=False,
    help='Use coordinate-based click (dispatchMouseEvent) instead of JS click'
)
@group_option
@click.pass_context
@print_usage
def click_element(ctx, selector: str, wait_timeout: int, precise: bool, group: str | None = None):
    """Click element by selector and get page features"""
    try:
        with create_session(ctx, group=group) as session:
            _check_landing_page_protection(session, ctx)
            _touch_active_tab(session, ctx.obj['HOST'], ctx.obj['PORT'])
            if precise:
                session.click_precise(selector, wait_timeout=wait_timeout)
            else:
                session.click(selector, wait_timeout=wait_timeout)
            _print_msg("success", f"Clicked element: {selector}", "interaction", {"selector": selector})

            # Brief wait for page response after click
            time.sleep(0.5)

            # Perception: get DOM features
            _do_perception(session, f"click-{selector}")

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Click failed: {e}", "interaction", {"selector": selector, "error": str(e)})


@click.command('screenshot', cls=AgentFriendlyCommand)
@click.argument('output_file')
@click.option(
    '--full-page',
    is_flag=True,
    help='Capture full page (including scroll area)'
)
@click.option(
    '--quality',
    type=int,
    default=80,
    help='Image quality (1-100), default 80'
)
@group_option
@click.pass_context
@print_usage
def screenshot(ctx, output_file: str, full_page: bool, quality: int, group: str | None = None):
    """
    Capture page screenshot

    If there's an active run context, screenshot will be saved to run's screenshots directory,
    OUTPUT_FILE will be used as description for filename generation (auto-numbered).

    If no run context, OUTPUT_FILE is used as complete file path.
    """
    try:
        # Check for active run context
        actual_output_file = output_file
        try:
            from slugify import slugify

            from ..run.screenshot import get_next_screenshot_number

            screenshots_dir = _get_run_screenshots_dir()
            run_dir = _get_run_dir()

            # Check if .tmp directory (no run context)
            if run_dir.name != ".tmp":
                # Has run context, use output_file as description for filename
                # Remove possible extension as description
                description = Path(output_file).stem
                seq = get_next_screenshot_number(screenshots_dir)
                desc_slug = slugify(description or 'screenshot', max_length=40)
                filename = f"{seq:03d}_{desc_slug}.png"
                actual_output_file = str(screenshots_dir / filename)
        except Exception:
            # Get run context failed, use original path
            pass

        with create_session(ctx, group=group) as session:
            _check_landing_page_protection(session, ctx)
            _touch_active_tab(session, ctx.obj['HOST'], ctx.obj['PORT'])
            session.screenshot.capture(actual_output_file, full_page=full_page, quality=quality)
            _print_msg("success", f"Screenshot saved to: {actual_output_file}", "screenshot", {"file": actual_output_file, "full_page": full_page})
    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Screenshot failed: {e}", "screenshot", {"file": output_file, "error": str(e)})


_JS_FILE_SUFFIXES = (".js", ".mjs")
_INLINE_JS_MARKERS = ("\n", "\r", ";", "(", ")", "{", "}", "[", "]", "'", '"', "`")
_JS_PATH_PREFIXES = ("./", "../", "/", "~/", ".\\", "..\\")
_JS_OPERATOR_CHARS = ("=", "+", "*", "%", "<", ">", "&", "|", "!", "?", ":", ",")


class ExecJsScriptError(Exception):
    """Raised when an exec-js script file cannot be found or read."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _looks_like_js_file_path(script: str) -> bool:
    """Return True when ``script`` looks like a .js/.mjs file path rather than inline JS."""
    if not script:
        return False
    if any(ch in script for ch in _INLINE_JS_MARKERS):
        return False
    if not script.lower().endswith(_JS_FILE_SUFFIXES):
        return False
    has_drive_prefix = len(script) >= 3 and script[0].isalpha() and script[1:3] in (":\\", ":/")
    if script.startswith(_JS_PATH_PREFIXES) or has_drive_prefix:
        return True
    if any(ch.isspace() for ch in script):
        return False
    return not any(op in script for op in _JS_OPERATOR_CHARS)


def resolve_exec_js_script(script: str) -> str:
    """Resolve ``script`` for ``exec-js``: read UTF-8 content if it is a file path.

    Shared by both extension and CDP backends so file-mode behavior and
    missing-file error boundaries stay identical across backends.
    """
    try:
        is_existing_file = os.path.exists(script) and os.path.isfile(script)
    except (OSError, ValueError):
        is_existing_file = False

    if is_existing_file:
        try:
            with open(script, encoding="utf-8") as f:
                return f.read()
        except PermissionError as e:
            raise ExecJsScriptError(
                "script-file-permission-denied",
                f"Permission denied reading JavaScript file '{script}': {e}",
            ) from e
        except UnicodeDecodeError as e:
            raise ExecJsScriptError(
                "script-file-encoding-error",
                f"JavaScript file '{script}' is not valid UTF-8 text: {e}",
            ) from e
        except OSError as e:
            raise ExecJsScriptError(
                "script-file-read-error",
                f"Failed to read JavaScript file '{script}': {e}",
            ) from e

    try:
        is_dir = os.path.isdir(script)
    except (OSError, ValueError):
        is_dir = False

    if _looks_like_js_file_path(script):
        if is_dir:
            raise ExecJsScriptError(
                "script-path-is-directory",
                f"JavaScript script path is a directory, not a file: {script}",
            )
        raise ExecJsScriptError(
            "script-file-not-found",
            f"JavaScript file not found: {script}",
        )

    return script


@click.command('exec-js', cls=AgentFriendlyCommand)
@click.argument('script')
@click.option(
    '--return-value',
    is_flag=True,
    help='Return JavaScript execution result'
)
@group_option
@click.pass_context
@print_usage
def execute_javascript(ctx, script: str, return_value: bool, group: str | None = None):
    """
    Execute JavaScript code and automatically capture page features

    The SCRIPT argument can be either direct JavaScript code or a file path containing the code.
    """
    try:
        try:
            resolved_script = resolve_exec_js_script(script)
        except ExecJsScriptError as e:
            _print_msg("error", e.message, "interaction", {"code": e.code, "error": e.message})
            sys.exit(1)

        if (ctx.obj or {}).get('DEBUG') and resolved_script != script:
            _print_msg("debug", f"Loaded script from file: {script}", "interaction")
        script = resolved_script

        with create_session(ctx, group=group) as session:
            _check_landing_page_protection(session, ctx)
            _touch_active_tab(session, ctx.obj['HOST'], ctx.obj['PORT'])
            result = session.evaluate(script, return_by_value=return_value)
            if return_value:
                _print_msg("success", f"Execution result: {result}", "interaction", {"result": str(result)})
            else:
                _print_msg("success", "JavaScript execution completed", "interaction")

            # Brief wait after JS execution
            time.sleep(0.3)

            # Perception: capture DOM features
            _do_perception(session, "exec-js")

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"JavaScript execution failed: {e}", "interaction", {"error": str(e)})


@click.command('get-title', cls=AgentFriendlyCommand)
@group_option
@click.pass_context
@print_usage
def get_title(ctx, group: str | None = None):
    """Get page title"""
    try:
        with create_session(ctx, group=group) as session:
            _check_landing_page_protection(session, ctx)
            title = session.get_title()
            _print_msg("success", f"Page title: {title}", "extraction", {"title": title})
    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Failed to get title: {e}", "extraction", {"error": str(e)})


def _get_run_outputs_dir() -> Path:
    """Get outputs directory (run context or .tmp)"""
    run_dir = _get_run_dir()
    outputs_dir = run_dir / "outputs"
    outputs_dir.mkdir(parents=True, exist_ok=True)
    return outputs_dir


def _get_next_output_number(outputs_dir: Path, ext: str = ".txt") -> int:
    """Get next output file sequence number"""
    import re
    max_num = 0
    for file in outputs_dir.glob(f"*{ext}"):
        match = re.match(r"^(\d{3})_", file.name)
        if match:
            num = int(match.group(1))
            max_num = max(max_num, num)
    return max_num + 1


@click.command('get-content', cls=AgentFriendlyCommand)
@click.argument('selector', default='body')
@click.option(
    '--desc',
    type=str,
    default=None,
    help='Content description (used for filename generation)'
)
@group_option
@click.pass_context
@print_usage
def get_content(ctx, selector: str, desc: str | None, group: str | None = None):
    """
    Get text content from page or element

    Output includes:
    - Source URL (current page address)
    - Text content
    - Hyperlinks contained in the content

    If an active run context exists, the content will be automatically saved to the run's outputs directory.
    """
    import json as json_module

    try:
        with create_session(ctx, group=group) as session:
            _check_landing_page_protection(session, ctx)
            _touch_active_tab(session, ctx.obj['HOST'], ctx.obj['PORT'])
            script = f"""
            (function() {{
                var el = document.querySelector('{selector}');
                if (!el) return JSON.stringify({{error: 'Element not found'}});

                // Get text content
                var textContent = el.innerText || el.textContent || '';

                // Get source URL
                var sourceUrl = window.location.href;

                // Get all hyperlinks within the element
                var links = [];
                var anchors = el.querySelectorAll('a[href]');
                anchors.forEach(function(a) {{
                    var href = a.href;
                    var text = (a.innerText || a.textContent || '').trim();
                    if (href && !href.startsWith('javascript:')) {{
                        links.push({{
                            url: href,
                            text: text.substring(0, 100)  // Limit text length
                        }});
                    }}
                }});

                return JSON.stringify({{
                    source_url: sourceUrl,
                    content: textContent,
                    links: links
                }});
            }})()
            """
            result_str = session.evaluate(script, return_by_value=True)

            try:
                result = json_module.loads(result_str)
            except (json_module.JSONDecodeError, TypeError):
                _print_msg("error", f"Failed to parse result: {result_str}", "extraction", {"selector": selector})
                return

            if result.get('error'):
                _print_msg("error", f"Element not found: {selector}", "extraction", {"selector": selector})
                return

            source_url = result.get('source_url', '')
            content = result.get('content', '')
            links = result.get('links', [])

            # Format output content
            formatted_output = f"Source: {source_url}\n\n"
            formatted_output += "--- Content ---\n"
            formatted_output += content
            if links:
                formatted_output += "\n\n--- Included Links ---\n"
                for link in links:
                    link_text = link.get('text', '')
                    link_url = link.get('url', '')
                    if link_text:
                        formatted_output += f"- [{link_text}] {link_url}\n"
                    else:
                        formatted_output += f"- {link_url}\n"

            # Try to save to run outputs directory
            saved_file = None
            try:
                from slugify import slugify

                outputs_dir = _get_run_outputs_dir()
                run_dir = _get_run_dir()

                if run_dir.name != ".tmp":
                    seq = _get_next_output_number(outputs_dir)
                    description = desc or selector.replace(" ", "-")[:30]
                    desc_slug = slugify(description, max_length=40)
                    filename = f"{seq:03d}_{desc_slug}.txt"
                    file_path = outputs_dir / filename
                    file_path.write_text(formatted_output, encoding="utf-8")
                    saved_file = str(file_path)
            except Exception:
                pass

            # Output results (always print content so agent can see it)
            log_data = {
                "selector": selector,
                "source_url": source_url,
                "links_count": len(links)
            }
            if saved_file:
                log_data["file"] = saved_file
                _print_msg("success", f"Content retrieved ({selector}), saved to: {saved_file}\n{formatted_output}", "extraction", log_data)
            else:
                _print_msg("success", f"Content retrieved ({selector}):\n{formatted_output}", "extraction", log_data)
    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Failed to get content: {e}", "extraction", {"selector": selector, "error": str(e)})


@click.command('status', cls=AgentFriendlyCommand)
@click.pass_context
@print_usage
def status(ctx):
    """Check CDP connection status"""
    try:
        with create_session(ctx, require_group=False) as session:
            # Perform health check
            is_healthy = session.status.health_check()
            if is_healthy:
                # Get Chrome status information
                chrome_status = session.status.check_chrome_status()
                _print_msg("success", "CDP connection OK")
                _print_msg("success", f"Browser: {chrome_status.get('Browser', 'unknown')}")
                _print_msg("success", f"Protocol-Version: {chrome_status.get('Protocol-Version', 'unknown')}")
                _print_msg("success", f"WebKit-Version: {chrome_status.get('WebKit-Version', 'unknown')}")
            else:
                _print_msg("error", "CDP connection failed")
                sys.exit(1)
    except CDPError as e:
        _print_msg("error", f"Status check failed: {e}")
        sys.exit(1)


@click.command('scroll', cls=AgentFriendlyCommand)
@click.argument('distance', type=SCROLL_DISTANCE)
@group_option
@click.option('--activate', is_flag=True, default=False,
              help="Allow bringing the target tab to front inside its "
                   "own window when the page renders nothing while "
                   "hidden (x.com's timeline does). Off by default: "
                   "scrolling never changes what a person sees on "
                   "screen, it just reports that it could not move.")
@click.pass_context
@print_usage
def scroll(ctx, distance: int, group: str | None = None,
           activate: bool = False):
    """
    Scroll page and automatically capture page features

    \b
    DISTANCE can be:
      - Pixel value: positive for down, negative for up
      - Alias: down, up, page-down, page-up

    \b
    Returns the measured movement, not the requested one: `scrolled` is
    how far the page actually went, `at_bottom` says there is nothing
    left, `hidden` says the page considers itself invisible — a
    visibility-gated site (x.com's timeline) renders nothing there, so
    there is nothing to scroll. Scrolling never changes what is on
    screen unless you ask for it with --activate.
    """
    # CDP 驱动的 tab 没有"窗口当前 tab"这回事，无从置前，参数只为
    # 与 extension 后端签名对齐。
    del activate
    try:
        with create_session(ctx, group=group) as session:
            _check_landing_page_protection(session, ctx)
            _touch_active_tab(session, ctx.obj['HOST'], ctx.obj['PORT'])
            r = session.scroll.scroll(distance)
            moved = r.get("scrolled")
            if moved == 0:
                msg = (f"Requested {distance}px but the page did not move"
                       + (" (already at the bottom)" if r.get("at_bottom")
                          else "")
                       + (" — page reports itself hidden, so a "
                          "visibility-gated site renders nothing here"
                          if r.get("hidden") else ""))
                _print_msg("warning", msg, "interaction", r)
            else:
                _print_msg("success",
                           f"Scrolled {moved} pixels (requested {distance})",
                           "interaction", r)

            # Perception: capture DOM features
            _do_perception(session, f"scroll-{distance}px")

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Scroll failed: {e}", "interaction", {"distance": distance, "error": str(e)})


@click.command('scroll-to', cls=AgentFriendlyCommand)
@click.argument('selector', required=False)
@click.option(
    '--text',
    type=str,
    help='Find element by text content (supports partial matching)'
)
@click.option(
    '--block',
    type=click.Choice(['start', 'center', 'end', 'nearest']),
    default='center',
    help='Vertical alignment (default: center)'
)
@group_option
@click.option('--activate', is_flag=True, default=False,
              help='Allow bringing the target tab to front when the '
                   'element is missing only because the page renders '
                   'nothing while hidden. Off by default.')
@click.pass_context
@print_usage
def scroll_to(ctx, selector: str | None, text: str | None, block: str,
              group: str | None = None, activate: bool = False):
    """
    Scroll to specified element

    You can find elements by CSS selector or text content:

    \b
    Examples:
      frago scroll-to "article"                    # CSS selector
      frago scroll-to --text "Just canceled"       # Find by text
    """
    import json

    del activate  # CDP path has no tab to bring to front

    if not selector and not text:
        click.echo("Error: must provide SELECTOR or --text parameter", err=True)
        return

    try:
        with create_session(ctx, group=group) as session:
            _check_landing_page_protection(session, ctx)
            if text:
                # Find element by text content
                js_code = f'''
                (function() {{
                    const searchText = {json.dumps(text)};
                    const block = {json.dumps(block)};

                    // Use TreeWalker to traverse all text nodes
                    const walker = document.createTreeWalker(
                        document.body,
                        NodeFilter.SHOW_TEXT,
                        {{
                            acceptNode: function(node) {{
                                if (node.textContent.includes(searchText)) {{
                                    return NodeFilter.FILTER_ACCEPT;
                                }}
                                return NodeFilter.FILTER_REJECT;
                            }}
                        }}
                    );

                    const textNode = walker.nextNode();
                    if (textNode && textNode.parentElement) {{
                        textNode.parentElement.scrollIntoView({{behavior: 'smooth', block: block}});
                        return 'success';
                    }}
                    return 'element not found';
                }})()
                '''
                display_target = f"text: {text}"
            else:
                # CSS selector lookup
                js_code = f'''
                (function() {{
                    const el = document.querySelector({repr(selector)});
                    if (el) {{
                        el.scrollIntoView({{behavior: 'smooth', block: '{block}'}});
                        return 'success';
                    }} else {{
                        return 'element not found';
                    }}
                }})()
                '''
                display_target = selector

            result = session.evaluate(js_code, return_by_value=True)

            if result == 'success':
                _print_msg("success", f"Scrolled to element: {display_target}", "interaction", {"selector": selector, "text": text, "block": block})
                time.sleep(0.5)  # Wait for scroll animation to complete
                _do_perception(session, f"scroll-to-{(text or selector)}")
            else:
                _print_msg("error", f"Element not found: {display_target}", "interaction", {"selector": selector, "text": text})
                return

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Failed to scroll to element: {e}", "interaction", {"selector": selector, "text": text, "error": str(e)})


@click.command('wait', cls=AgentFriendlyCommand)
@click.argument('seconds', type=WAIT_SECONDS)
@group_option
@click.pass_context
@print_usage
def wait(ctx, seconds: float, group: str | None = None):
    """Wait for specified seconds (supports decimals, e.g., 0.5)"""
    try:
        with create_session(ctx, group=group) as session:
            session.wait.wait(seconds)
            _print_msg("success", f"Waited {seconds} seconds")
    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Wait failed: {e}")


@click.command('zoom', cls=AgentFriendlyCommand)
@click.argument('factor', type=ZOOM_FACTOR)
@group_option
@click.pass_context
@print_usage
def zoom(ctx, factor: float, group: str | None = None):
    """
    Set page zoom level and automatically capture page features

    \b
    FACTOR examples: 1.5 (150%), 0.8 (80%), 1 (original size)
    """
    try:
        with create_session(ctx, group=group) as session:
            _check_landing_page_protection(session, ctx)
            session.zoom(factor)
            _print_msg("success", f"Page zoom set to: {factor}", "interaction", {"zoom_factor": factor})

            # Brief wait after zoom
            time.sleep(0.2)

            # Perception: capture DOM features
            _do_perception(session, f"zoom-{factor}x")

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Zoom failed: {e}", "interaction", {"zoom_factor": factor, "error": str(e)})


@click.command('clear-effects', cls=AgentFriendlyCommand)
@group_option
@click.pass_context
@print_usage
def clear_effects(ctx, group: str | None = None):
    """Clear all visual effects"""
    try:
        with create_session(ctx, group=group) as session:
            _check_landing_page_protection(session, ctx)
            session.clear_effects()
            _print_msg("success", "Visual effects cleared", "interaction")

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Failed to clear effects: {e}", "interaction", {"error": str(e)})


@click.command('highlight', cls=AgentFriendlyCommand)
@click.argument('selector')
@click.option(
    '--color',
    type=str,
    default='magenta',
    help='Highlight color, default magenta'
)
@click.option(
    '--width',
    type=int,
    default=3,
    help='Highlight border width (pixels), default 3'
)
@click.option(
    '--life-time',
    type=int,
    default=5,
    help='Effect duration (seconds), default 5 seconds'
)
@click.option(
    '--longlife',
    is_flag=True,
    help='Show permanently until manually cleared'
)
@group_option
@click.pass_context
@print_usage
def highlight(ctx, selector: str, color: str, width: int, life_time: int, longlife: bool, group: str | None = None):
    """Highlight specified element"""
    lifetime_ms = 0 if longlife else life_time * 1000
    try:
        with create_session(ctx, group=group) as session:
            _check_landing_page_protection(session, ctx)
            session.highlight(selector, color=color, border_width=width, lifetime=lifetime_ms)
            _print_msg("success", f"Highlighted element: {selector} (color: {color}, width: {width}px, duration: {'permanent' if longlife else f'{life_time}s'})", "interaction", {"selector": selector, "color": color, "width": width})

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Highlight failed: {e}", "interaction", {"selector": selector, "error": str(e)})


@click.command('pointer', cls=AgentFriendlyCommand)
@click.argument('selector')
@click.option(
    '--life-time',
    type=int,
    default=5,
    help='Effect duration (seconds), default 5 seconds'
)
@click.option(
    '--longlife',
    is_flag=True,
    help='Show permanently until manually cleared'
)
@group_option
@click.pass_context
@print_usage
def pointer(ctx, selector: str, life_time: int, longlife: bool, group: str | None = None):
    """Show mouse pointer on element"""
    lifetime_ms = 0 if longlife else life_time * 1000
    try:
        with create_session(ctx, group=group) as session:
            _check_landing_page_protection(session, ctx)
            session.pointer(selector, lifetime=lifetime_ms)
            _print_msg("success", f"Pointer shown: {selector} (duration: {'permanent' if longlife else f'{life_time}s'})", "interaction", {"selector": selector})

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Failed to show pointer: {e}", "interaction", {"selector": selector, "error": str(e)})


@click.command('spotlight', cls=AgentFriendlyCommand)
@click.argument('selector')
@click.option(
    '--life-time',
    type=int,
    default=5,
    help='Effect duration (seconds), default 5 seconds'
)
@click.option(
    '--longlife',
    is_flag=True,
    help='Show permanently until manually cleared'
)
@group_option
@click.pass_context
@print_usage
def spotlight(ctx, selector: str, life_time: int, longlife: bool, group: str | None = None):
    """Show element with spotlight effect"""
    lifetime_ms = 0 if longlife else life_time * 1000
    try:
        with create_session(ctx, group=group) as session:
            _check_landing_page_protection(session, ctx)
            session.spotlight(selector, lifetime=lifetime_ms)
            _print_msg("success", f"Spotlight shown: {selector} (duration: {'permanent' if longlife else f'{life_time}s'})", "interaction", {"selector": selector})

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Spotlight failed: {e}", "interaction", {"selector": selector, "error": str(e)})


@click.command('annotate', cls=AgentFriendlyCommand)
@click.argument('selector')
@click.argument('text')
@click.option(
    '--position',
    type=click.Choice(['top', 'bottom', 'left', 'right']),
    default='top',
    help='Annotation position'
)
@click.option(
    '--life-time',
    type=int,
    default=5,
    help='Effect duration (seconds), default 5 seconds'
)
@click.option(
    '--longlife',
    is_flag=True,
    help='Show permanently until manually cleared'
)
@group_option
@click.pass_context
@print_usage
def annotate(ctx, selector: str, text: str, position: str, life_time: int, longlife: bool, group: str | None = None):
    """Add annotation on element"""
    lifetime_ms = 0 if longlife else life_time * 1000
    try:
        with create_session(ctx, group=group) as session:
            _check_landing_page_protection(session, ctx)
            session.annotate(selector, text, position=position, lifetime=lifetime_ms)
            _print_msg("success", f"Annotation added: {text} ({selector}) (duration: {'permanent' if longlife else f'{life_time}s'})", "interaction", {"selector": selector, "text": text, "position": position})

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Failed to add annotation: {e}", "interaction", {"selector": selector, "text": text, "error": str(e)})


@click.command('underline', cls=AgentFriendlyCommand)
@click.argument('selector', required=False)
@click.option(
    '--text',
    type=str,
    help='Find element by text content (supports partial matching)'
)
@click.option(
    '--color',
    type=str,
    default='magenta',
    help='Line color, default magenta'
)
@click.option(
    '--width',
    type=int,
    default=3,
    help='Line width (pixels), default 3'
)
@click.option(
    '--duration',
    type=int,
    default=1000,
    help='Total animation duration (milliseconds), default 1000'
)
@click.option(
    '--life-time',
    type=int,
    default=5,
    help='Effect duration (seconds), default 5 seconds'
)
@click.option(
    '--longlife',
    is_flag=True,
    help='Show permanently until manually cleared'
)
@group_option
@click.pass_context
@print_usage
def underline(ctx, selector: str | None, text: str | None, color: str, width: int, duration: int, life_time: int, longlife: bool, group: str | None = None):
    """
    Draw line animation under element text line by line

    \b
    Examples:
      frago underline "article"                    # CSS selector
      frago underline --text "Just canceled"       # Find by text
    """
    import json

    if not selector and not text:
        click.echo("Error: must provide SELECTOR or --text parameter", err=True)
        return

    lifetime_ms = 0 if longlife else life_time * 1000
    display_target = f"text: {text}" if text else selector

    # JS code: supports selector or text lookup
    js_code = """
(function(selector, searchText, color, width, duration, lifetime) {
    let elements = [];

    if (searchText) {
        // Find by text
        const walker = document.createTreeWalker(
            document.body,
            NodeFilter.SHOW_TEXT,
            {
                acceptNode: function(node) {
                    if (node.textContent.includes(searchText)) {
                        return NodeFilter.FILTER_ACCEPT;
                    }
                    return NodeFilter.FILTER_REJECT;
                }
            }
        );
        const textNode = walker.nextNode();
        if (textNode && textNode.parentElement) {
            elements = [textNode.parentElement];
        }
    } else {
        elements = Array.from(document.querySelectorAll(selector));
    }

    if (elements.length === 0) return 'element not found';

    elements.forEach(el => {
        const range = document.createRange();
        range.selectNodeContents(el);
        const allRects = Array.from(range.getClientRects());

        const lineMap = new Map();
        allRects.forEach(rect => {
            if (rect.width <= 0 || rect.height <= 0) return;
            const topKey = Math.round(rect.top);
            if (lineMap.has(topKey)) {
                const existing = lineMap.get(topKey);
                existing.left = Math.min(existing.left, rect.left);
                existing.right = Math.max(existing.right, rect.right);
                existing.bottom = Math.max(existing.bottom, rect.bottom);
            } else {
                lineMap.set(topKey, { left: rect.left, right: rect.right, bottom: rect.bottom });
            }
        });

        const lines = Array.from(lineMap.values())
            .map(l => ({ left: l.left, top: l.bottom, width: l.right - l.left }))
            .sort((a, b) => a.top - b.top);

        if (lines.length === 0) return;

        const createdElements = [];
        lines.forEach((line, index) => {
            const u = document.createElement('div');
            u.className = 'frago-underline';
            u.style.position = 'fixed';
            u.style.left = line.left + 'px';
            u.style.top = line.top + 'px';
            u.style.width = line.width + 'px';
            u.style.height = width + 'px';
            u.style.backgroundColor = color;
            u.style.zIndex = '999999';
            u.style.pointerEvents = 'none';
            document.body.appendChild(u);
            createdElements.push(u);
        });
        if (lifetime > 0) {
            setTimeout(() => createdElements.forEach(el => el.remove()), lifetime);
        }
    });
    return 'success';
})(""" + json.dumps(selector) + "," + json.dumps(text) + "," + json.dumps(color) + "," + str(width) + "," + str(duration) + "," + str(lifetime_ms) + ")"

    try:
        with create_session(ctx, group=group) as session:
            _check_landing_page_protection(session, ctx)
            result = session.evaluate(js_code, return_by_value=True)

            if result == 'element not found':
                _print_msg("error", f"Element not found: {display_target}", "interaction", {"selector": selector, "text": text})
                return

            _print_msg("success", f"Underlined element: {display_target} (color: {color}, width: {width}px, duration: {'permanent' if longlife else f'{life_time}s'})", "interaction", {"selector": selector, "text": text, "color": color, "width": width, "duration": duration})

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        _print_msg("error", f"Underline failed: {e}", "interaction", {"selector": selector, "text": text, "error": str(e)})


@click.command('init', cls=AgentFriendlyCommand)
@click.option(
    '--force',
    is_flag=True,
    help='Force recreate existing directories'
)
@print_usage
def init(force: bool):
    """
    Initialize Frago user-level directory structure

    Creates ~/.frago/recipes/ directory and subdirectories:
    - atomic/chrome/: Recipes for Chrome CDP operations
    - atomic/system/: Recipes for system operations
    - workflows/: Workflows that orchestrate multiple Recipes
    """
    from pathlib import Path

    user_home = Path.home()
    frago_dir = user_home / '.frago'
    recipes_dir = frago_dir / 'recipes'

    # List of directories to create
    directories = [
        recipes_dir / 'atomic' / 'chrome',
        recipes_dir / 'atomic' / 'system',
        recipes_dir / 'workflows'
    ]

    created = []
    skipped = []

    for directory in directories:
        if directory.exists() and not force:
            skipped.append(str(directory))
            continue

        try:
            directory.mkdir(parents=True, exist_ok=True)
            created.append(str(directory))
        except Exception as e:
            click.echo(f"Failed to create directory {directory}: {e}", err=True)
            return

    # Output results
    if created:
        click.echo("Created the following directories:")
        for dir_path in created:
            click.echo(f"  [OK] {dir_path}")

    if skipped:
        click.echo("\nThe following directories already exist (use --force to recreate):")
        for dir_path in skipped:
            click.echo(f"  - {dir_path}")

    if not created and not skipped:
        click.echo("All directories already exist")

    click.echo(f"\nUser-level Recipe directory: {recipes_dir}")
    click.echo("Use 'frago recipe copy <name>' to copy sample Recipes to this directory")


# ============================================================
# Chrome Browser Management Commands
# ============================================================


@click.command('chrome', cls=AgentFriendlyCommand)
@click.option(
    '--browser',
    type=click.Choice(['chrome', 'edge', 'chromium', 'cft'], case_sensitive=False),
    help='CDP backend only. Under the default extension backend this does '
         'NOT pick the browser (the picker still decides) — it only '
         'redirects the profile directory, so you drive one browser '
         "against another's profile. Leave it unset. "
         'Long flag only: -b at the browser group level means --backend.'
)
@click.option(
    '--headless',
    is_flag=True,
    help='Headless mode: run without window'
)
@click.option(
    '--void',
    is_flag=True,
    hidden=True,
    help='Removed 2026-08-23. Kept only so old callers get a real reason.'
)
@click.option(
    '--app',
    'app_mode',
    is_flag=True,
    help='App mode: borderless window (requires --app-url)'
)
@click.option(
    '--app-url',
    type=str,
    help='Initial URL for app mode'
)
@click.option(
    '--port',
    type=int,
    default=9222,
    callback=validate_cdp_port,
    help='CDP debug port. Only 9222 (default) and 9223 (agent_os recorder) are allowed.'
)
@click.option(
    '--width',
    type=int,
    default=1280,
    help='Window width, default 1280'
)
@click.option(
    '--height',
    type=int,
    default=960,
    help='Window height, default 960'
)
@click.option(
    '--window-x',
    type=int,
    help='Window X position (app mode only)'
)
@click.option(
    '--window-y',
    type=int,
    help='Window Y position (app mode only)'
)
@click.option(
    '--profile-dir',
    type=click.Path(),
    help='Chrome user data directory (default ~/.frago/profiles/<browser>/<port>)'
)
@click.option(
    '--no-kill',
    is_flag=True,
    help='Do not kill existing CDP Chrome processes'
)
@click.option(
    '--keep-alive',
    is_flag=True,
    help='Keep running after launch until Ctrl+C'
)
@click.option(
    '--reseed-profile',
    is_flag=True,
    help='Obsolete: the extension backend now drives the browser\'s own '
         'profile directly; this flag is ignored'
)
@print_usage
def browser_start(browser: str, headless: bool, void: bool, app_mode: bool, app_url: str,
                 port: int, width: int, height: int, window_x: int, window_y: int,
                 profile_dir: str, no_kill: bool, keep_alive: bool,
                 reseed_profile: bool):
    """
    Launch the agent browser and bring up the extension bridge

    \b
    Default (extension backend) — just run it with no options:
      frago browser start

    \b
    It picks a browser automatically, in this fixed order, taking the
    first one available:
      Chrome for Testing > Edge > Edge Beta > Edge Dev > Chromium
        > Chrome Beta > Chrome Dev > Chrome Canary > Brave > Vivaldi
    Chrome for Testing is frago's own browser, kept at
    ~/.frago/tools/chrome-for-testing. It wins because it is never the
    user's daily browser and carries no vendor sign-in or update service.
    Everything after it is a browser the user installed, used only when
    frago has no CfT of its own. When CfT is missing, start fetches it
    first (same as `frago browser install`) and falls back to that list
    only if the fetch fails.
    Chrome Stable is excluded on purpose: since v137 it silently ignores
    --load-extension. Use `frago browser check` to see what's available.

    \b
    Options below are CDP-backend options. Under the default extension
    backend they are silently dropped and do nothing:
      --headless --port --profile-dir
      --width --height --window-x --window-y --no-kill --keep-alive
    They take effect only when you explicitly select CDP:
      frago browser -b cdp start --headless
    --app --app-url work on both backends: the browser opens that page
    as a borderless app window instead of a blank tab.

    \b
    Do NOT pass --browser. Under the default backend it does not change
    which browser launches (the picker still decides) — it only changes
    which profile directory is used, so you end up driving one browser
    against another browser's profile. --browser chrome is the worst
    case: that is the user's everyday Chrome profile.

    CDP port defaults to 9222. Only 9222 and 9223 (the agent_os recorder)
    are whitelisted; any other value is rejected. Regular browsing needs no
    --port at all. Note the agent_os stage actor also lives on 9222, so a
    start there replaces it — check `frago desktop status` first.
    See: frago book browser-backend-choice
    """
    from pathlib import Path

    from ..browser.cdp.launcher import ChromeLauncher

    if reseed_profile:
        click.echo("Warning: --reseed-profile is obsolete — the extension "
                   "backend drives the browser's own profile; ignored", err=True)

    # --void was removed on 2026-08-23. Fail loudly with the reason: a bare
    # "no such option" would send the caller looking for a typo, when the real
    # answer is that the mode is gone and there is a decision to make.
    if void:
        click.echo(
            "Error: --void was removed on 2026-08-23 and is no longer supported.\n"
            "  Why: it only parked the window at -32000,-32000. macOS honours that\n"
            "  for the first window a process opens and nothing after it, so the\n"
            "  window came back on screen — the flag promised an invisible browser\n"
            "  and did not deliver one. There was never a separate rendering path.\n"
            "  Replace it with one of:\n"
            "    (drop the flag)  ordinary window — real GPU/WebGL, visible\n"
            "    --headless       no window — but --disable-gpu, so no WebGL",
            err=True,
        )
        raise SystemExit(2)

    # Every failure below exits non-zero. It used to `return`, which click
    # turns into exit 0 — the command said "Error: ..." on stderr and told the
    # shell it had succeeded. Callers that gate on the exit code (the agent_os
    # broker does: `if proc.returncode != 0: raise`) sailed straight past a
    # browser that never launched, and only found out 30s later via a
    # misleading "browser came up but CDP never answered". --void below already
    # got this right; the rest did not.

    # Mode exclusivity check
    if headless and app_mode:
        click.echo("Error: --headless and --app are mutually exclusive", err=True)
        raise SystemExit(2)

    # App mode requires URL
    if app_mode and not app_url:
        click.echo("Error: --app mode requires --app-url to be specified", err=True)
        click.echo("Example: frago browser start --app --app-url http://localhost:8093/viewer/...", err=True)
        raise SystemExit(2)

    # Window position only used for app mode
    if (window_x is not None or window_y is not None) and not app_mode:
        click.echo("Warning: --window-x and --window-y are only used in --app mode", err=True)

    profile_path = Path(profile_dir) if profile_dir else None

    launcher = ChromeLauncher(
        headless=headless,
        app_mode=app_mode,
        app_url=app_url,
        port=port,
        width=width,
        height=height,
        window_x=window_x,
        window_y=window_y,
        profile_dir=profile_path,
        browser=browser,
    )

    # Check if browser exists
    if not launcher.browser_path:
        if browser:
            click.echo(f"Error: {browser.title()} browser not found", err=True)
        else:
            click.echo("Error: No supported browser found (Chrome, Edge, or Chromium)", err=True)
        click.echo("Please install Google Chrome, Microsoft Edge, or Chromium browser", err=True)
        raise SystemExit(1)

    click.echo(f"Browser: {launcher.browser_type.value.title()} ({launcher.browser_path})")
    click.echo(f"Profile directory: {launcher.profile_dir}")
    click.echo(f"CDP port: {port}")

    mode_str = 'app' if app_mode else 'headless' if headless else 'normal window'
    click.echo(f"Mode: {mode_str}")

    if app_mode:
        click.echo(f"App URL: {app_url}")
        if window_x is not None and window_y is not None:
            click.echo(f"Window position: ({window_x}, {window_y})")

    # Launch browser
    if launcher.launch(kill_existing=not no_kill):
        click.echo(f"\n[OK] Browser launched, CDP listening on port: {port}")

        # Get and display status
        status_info = launcher.get_status()
        if status_info.get("running"):
            click.echo(f"Version: {status_info.get('browser', 'unknown')}")

        if keep_alive:
            click.echo("\nPress Ctrl+C to stop browser...")

            import signal

            def signal_handler(_signum, _frame):
                click.echo("\nClosing browser...")
                launcher.stop()
                sys.exit(0)

            signal.signal(signal.SIGINT, signal_handler)

            try:
                while True:
                    time.sleep(30)
                    # Periodically check status
                    st = launcher.get_status()
                    if not st.get("running"):
                        click.echo("Browser process has exited")
                        break
            except KeyboardInterrupt:
                pass
            finally:
                launcher.stop()
    else:
        click.echo("[X] Failed to launch browser", err=True)
        click.echo(
            f"  The browser process was started but CDP never answered on port {port}.\n"
            f"  Check: lsof -nP -iTCP:{port} -sTCP:LISTEN",
            err=True,
        )
        raise SystemExit(1)


@click.command('browser-stop', cls=AgentFriendlyCommand)
@click.option(
    '--port',
    type=int,
    default=9222,
    callback=validate_cdp_port,
    help='CDP debug port. Only 9222 (default) and 9223 (agent_os recorder) are allowed.'
)
@print_usage
def browser_stop(port: int):
    """
    Stop the agent browser

    Under the default extension backend: closes the browser, stops the
    native-messaging daemon and clears the socket. Under -b cdp: closes
    the CDP instance running on the given port.
    """
    from ..browser.cdp.launcher import ChromeLauncher
    from ..browser.cdp.process import kill_existing_chrome

    launcher = ChromeLauncher(port=port)
    killed = kill_existing_chrome(launcher.debugging_port)

    if killed > 0:
        click.echo(f"[OK] Closed {killed} Chrome CDP process(es) (port {port})")
    else:
        click.echo(f"No Chrome CDP process found running on port {port}")


# =============================================================================
# Tab group commands
# =============================================================================

@click.command('groups', cls=AgentFriendlyCommand)
@click.option('--json', 'as_json', is_flag=True, default=False, help='Output as JSON')
@click.pass_context
@print_usage
def tab_groups(ctx, as_json: bool):
    """List all tab groups, how full they are and when they expire"""
    import json as _json

    from ..browser.cdp.tab_group_manager import (
        GROUP_TIMEOUT_SECONDS,
        TabGroupManager,
    )

    host = ctx.obj.get('HOST', '127.0.0.1')
    port = ctx.obj.get('PORT', 9222)
    tgm = TabGroupManager(host=host, port=port)
    tgm.reconcile()

    now = time.time()
    groups = tgm.list_groups()
    if as_json:
        out = {
            name: {
                "tabs": len(g.tabs),
                "limit": g.max_tabs,
                "current": g.current_target_id,
                "created_at": g.created_at,
                "last_activity": g.last_activity,
                "idle_seconds": int(now - g.last_activity),
                "expires_in_seconds": max(
                    0, int(g.last_activity + GROUP_TIMEOUT_SECONDS - now)),
                "agent_session": g.agent_session,
            }
            for name, g in groups.items()
        }
        click.echo(_json.dumps(out, indent=2))
        return

    if not groups:
        click.echo("No active tab groups")
        return

    for name, g in groups.items():
        left = max(0, int(g.last_activity + GROUP_TIMEOUT_SECONDS - now))
        click.echo(f"  {name}  ({len(g.tabs)}/{g.max_tabs} tabs, "
                   f"auto-closes in {left // 60}m if left alone)")


@click.command('group-info', cls=AgentFriendlyCommand)
@click.argument('group_name')
@click.pass_context
@print_usage
def tab_group_info(ctx, group_name: str):
    """Show details of a tab group"""
    from datetime import datetime

    from ..browser.cdp.tab_group_manager import (
        GROUP_TIMEOUT_SECONDS,
        TabGroupManager,
    )

    host = ctx.obj.get('HOST', '127.0.0.1')
    port = ctx.obj.get('PORT', 9222)
    tgm = TabGroupManager(host=host, port=port)
    tgm.reconcile()

    group = tgm.get_group(group_name)
    if not group:
        click.echo(f"Group '{group_name}' not found", err=True)
        sys.exit(1)

    now = time.time()
    created = datetime.fromtimestamp(group.created_at).strftime("%Y-%m-%d %H:%M:%S")
    left = max(0, int(group.last_activity + GROUP_TIMEOUT_SECONDS - now))
    click.echo(f"Group: {group_name}")
    click.echo(f"Agent session: {group.agent_session}")
    click.echo(f"Created: {created}")
    click.echo(f"Idle: {int(now - group.last_activity)}s "
               f"(auto-closes after {GROUP_TIMEOUT_SECONDS // 60}m of "
               f"silence — {left // 60}m left)")
    click.echo(f"Tabs ({len(group.tabs)}/{group.max_tabs}):")

    for tab in sorted(group.tabs.values(), key=lambda t: t.last_activity, reverse=True):
        title = tab.title or tab.url
        mark = "*" if tab.target_id == group.current_target_id else " "
        click.echo(f" {mark} [{tab.target_id[:8]}] {title}  ({tab.origin})")
    if group.tabs:
        click.echo("  (* = current tab: where this group's commands land)")


@click.command('group-close', cls=AgentFriendlyCommand)
@click.argument('group_name')
@click.pass_context
@print_usage
def tab_group_close(ctx, group_name: str):
    """Close a tab group and all its tabs"""
    from ..browser.cdp.tab_group_manager import TabGroupManager

    host = ctx.obj.get('HOST', '127.0.0.1')
    port = ctx.obj.get('PORT', 9222)
    tgm = TabGroupManager(host=host, port=port)

    with create_session(ctx, require_group=False) as session:
        if tgm.close_group(group_name, session):
            click.echo(f"Closed group '{group_name}'")
        else:
            click.echo(f"Group '{group_name}' not found", err=True)
            sys.exit(1)


@click.command('group-cleanup', cls=AgentFriendlyCommand)
@click.pass_context
@print_usage
def tab_group_cleanup(ctx):
    """Remove stale groups whose tabs no longer exist"""
    from ..browser.cdp.tab_group_manager import TabGroupManager

    host = ctx.obj.get('HOST', '127.0.0.1')
    port = ctx.obj.get('PORT', 9222)
    tgm = TabGroupManager(host=host, port=port)
    count = tgm.cleanup_stale_groups()
    click.echo(f"Cleaned up {count} stale group(s)")


@click.command('reset', cls=AgentFriendlyCommand)
@click.pass_context
@print_usage
def browser_reset(ctx):
    """Close all tabs except the landing page

    With FRAGO_CURRENT_RUN set: only closes that agent's group.
    Without: closes all groups and ungrouped non-landing tabs.
    """
    import os as _os

    import requests as _requests

    from ..browser.cdp.tab_group_manager import TabGroupManager

    host = ctx.obj.get('HOST', '127.0.0.1')
    port = ctx.obj.get('PORT', 9222)
    tgm = TabGroupManager(host=host, port=port)

    agent_run = _os.environ.get("FRAGO_CURRENT_RUN")
    click.echo(f"Group context: {agent_run or '(none — global reset)'}")

    with create_session(ctx, require_group=False) as session:
        if agent_run:
            # Only close the current agent's group
            if tgm.close_group(agent_run, session):
                click.echo(f"Reset: closed group '{agent_run}'")
            else:
                click.echo(f"No group '{agent_run}' to reset")
        else:
            # Close all groups
            groups = list(tgm.list_groups().keys())
            for name in groups:
                tgm.close_group(name, session)
                click.echo(f"  Closed group: {name}")

            # Close ungrouped non-landing tabs
            ungrouped_closed = 0
            try:
                resp = _requests.get(f"http://{host}:{port}/json/list", timeout=5)
                for t in resp.json():
                    if t.get("type") != "page":
                        continue
                    url = t.get("url", "")
                    title = t.get("title", "")
                    if is_landing_page(url, title) or url.startswith("data:text/html"):
                        continue
                    try:
                        session.target.close_target(t["id"])
                        ungrouped_closed += 1
                    except Exception:
                        pass
            except Exception:
                pass

            click.echo(f"Reset: closed {len(groups)} group(s) and {ungrouped_closed} ungrouped tab(s)")


@click.command('list-tabs', cls=AgentFriendlyCommand)
@group_option
@click.option('--json', 'as_json', is_flag=True, default=False, help='Output as JSON for programmatic use')
@click.pass_context
@print_usage
def list_tabs(ctx, as_json: bool, group: str | None = None):
    """
    List the tabs of one group

    \b
    Only this group's tabs — other agents' pages and the person's own
    pages are none of its business. The tab marked ``*`` is the current
    one: where this group's next command lands.

    Use the printed IDs with switch-tab and close-tab (also --group).
    """
    import json

    from ..browser.cdp.tab_group_manager import (
        CHROME_ERRORS,
        TabGroupManager,
    )

    host = ctx.obj.get('HOST', '127.0.0.1')
    port = ctx.obj.get('PORT', 9222)

    try:
        group_name = TabGroupManager.resolve_group_name(group)
        if not group_name:
            raise ChromeCommandError("NO_GROUP", CHROME_ERRORS["NO_GROUP"])

        tgm = TabGroupManager(host=host, port=port)
        tgm.reconcile()
        g = tgm.get_group(group_name)
        if not g:
            raise ChromeCommandError(
                "NO_TAB_IN_GROUP",
                f"group '{group_name}' does not exist — navigate first: "
                f"frago browser navigate <url> --group {group_name}",
                {"group": group_name},
            )
        tgm.touch_group(group_name)

        tabs = [
            {"tab_id": t.target_id, "title": t.title or "", "url": t.url,
             "origin": t.origin, "last_activity": t.last_activity,
             "current": t.target_id == g.current_target_id}
            for t in tgm.get_group_tabs(group_name)
        ]

        if as_json:
            click.echo(json.dumps({
                "group": group_name, "tabs": tabs,
                "current": g.current_target_id,
                "count": len(tabs), "limit": g.max_tabs,
            }, ensure_ascii=False, indent=2))
            return

        click.echo(f"Group {group_name}: {len(tabs)}/{g.max_tabs} tabs")
        for i, item in enumerate(tabs):
            mark = "*" if item["current"] else " "
            age = int(time.time() - item["last_activity"])
            age_part = (f"{age}s ago" if age < 60
                        else f"{age // 60}m ago" if age < 3600
                        else f"{age // 3600}h ago")
            click.echo(f"{i}.{mark}[{item['tab_id'][:8]}...] "
                       f"({age_part}) {item['title'][:50]}")
            click.echo(f"    {item['url']}")
        if tabs:
            click.echo("(* = current tab: where this group's commands land)")

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except Exception as e:
        click.echo(f"Failed to get tabs list: {e}", err=True)
        sys.exit(1)


@click.command('switch-tab', cls=AgentFriendlyCommand)
@click.argument('tab_id')
@group_option
@click.option('--activate', is_flag=True, default=False,
              help="Also bring the tab on screen. Off by default: "
                   "switching says where this group's commands land, "
                   "not what the person is looking at.")
@click.pass_context
@print_usage
def switch_tab(ctx, tab_id: str, group: str | None = None,
               activate: bool = False):
    """
    Point the group at one of its own tabs

    \b
    TAB_ID is the full target ID or a unique prefix (list-tabs prints
    them). The tab must belong to this group — a group can only reach
    its own tabs.

    By default this only changes which tab subsequent commands act on.
    Pass --activate to also bring it to front.
    """
    from ..browser.cdp.tab_group_manager import (
        CHROME_ERRORS,
        TabGroupManager,
    )

    host = ctx.obj.get('HOST', '127.0.0.1')
    port = ctx.obj.get('PORT', 9222)

    try:
        group_name = TabGroupManager.resolve_group_name(group)
        if not group_name:
            raise ChromeCommandError("NO_GROUP", CHROME_ERRORS["NO_GROUP"])

        tgm = TabGroupManager(host=host, port=port)
        tgm.reconcile()
        full_id = tgm.switch_tab(group_name, tab_id)

        if activate:
            import json

            import requests
            import websocket
            targets = requests.get(
                f'http://{host}:{port}/json/list', timeout=5).json()
            target = next((t for t in targets if t.get('id') == full_id), None)
            ws_url = target.get('webSocketDebuggerUrl') if target else None
            if ws_url:
                ws = websocket.create_connection(ws_url)
                ws.send(json.dumps({'id': 1, 'method': 'Page.bringToFront',
                                    'params': {}}))
                ws.recv()
                ws.close()

        grp = tgm.get_group(group_name)
        entry = grp.tabs.get(full_id) if grp else None
        _print_msg("success",
                   f"Group '{group_name}' now acts on tab "
                   f"{full_id[:8]}: {entry.title or entry.url if entry else ''}"
                   + (" (brought to front)" if activate else ""),
                   "tab_switch",
                   {"tab_id": full_id, "group": group_name,
                    "activated": activate})

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except Exception as e:
        click.echo(f"Failed to switch tab: {e}", err=True)
        sys.exit(1)


@click.command('close-tab', cls=AgentFriendlyCommand)
@click.argument('tab_id')
@group_option
@click.pass_context
@print_usage
def close_tab(ctx, tab_id: str, group: str | None = None):
    """
    Close one of the group's own tabs

    \b
    TAB_ID is the full target ID or a unique prefix (list-tabs prints
    them). A group may only close its own tabs — closing someone else's
    page, agent or person, is never this command's business.

    This is how you make room when a group hits its 5-tab ceiling.
    """
    from ..browser.cdp.tab_group_manager import (
        CHROME_ERRORS,
        TabGroupManager,
    )

    host = ctx.obj.get('HOST', '127.0.0.1')
    port = ctx.obj.get('PORT', 9222)

    try:
        group_name = TabGroupManager.resolve_group_name(group)
        if not group_name:
            raise ChromeCommandError("NO_GROUP", CHROME_ERRORS["NO_GROUP"])

        tgm = TabGroupManager(host=host, port=port)
        tgm.reconcile()

        with create_session(ctx, require_group=False) as session:
            full_id = tgm.close_tab(group_name, tab_id, session)

        # Keep TabManager's own bookkeeping from pointing at a dead tab.
        try:
            from ..browser.cdp.tab_manager import TabManager
            tab_mgr = TabManager(host=host, port=port)
            tab_mgr.untrack_tab(full_id)
            tab_mgr._save_state()
        except Exception:
            get_logger().warning("Failed to untrack closed tab", exc_info=True)

        grp = tgm.get_group(group_name)
        remaining = len(grp.tabs) if grp else 0
        _print_msg("success",
                   f"Closed tab {full_id[:8]} from group '{group_name}' "
                   f"({remaining}/{grp.max_tabs if grp else 0} tabs left)",
                   "tab_close",
                   {"tab_id": full_id, "group": group_name,
                    "remaining": remaining})

    except ChromeCommandError as e:
        _handle_chrome_command_error(e)
    except CDPError as e:
        click.echo(f"Failed to close tab: {e}", err=True)
        sys.exit(1)
    except Exception as e:
        click.echo(f"Failed to close tab: {e}", err=True)
        sys.exit(1)


def __getattr__(name: str) -> Any:
    """Lazy attribute fallback for tests/callers accessing sunk heavy imports."""
    if name == "run_log_adapter":
        from ..run import run_log_adapter as _run_log_adapter

        globals()[name] = _run_log_adapter
        return _run_log_adapter
    if name == "perception":
        from ..run import perception as _perception

        globals()[name] = _perception
        return _perception
    if name == "CDPSession":
        from ..browser.cdp.session import CDPSession as _cdp_session

        globals()[name] = _cdp_session
        return _cdp_session
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
