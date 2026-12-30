"""
Hook binary deployment.

Detects the current OS/arch, locates the matching precompiled binary
shipped inside the frago package (site-packages/frago/bin/), and copies it
to ~/.frago/bin/. Also syncs hook event registration in settings.json based
on what the binary reports via --supported-events.

The binary lives in frago's own runtime dir (~/.frago/bin/) rather than
~/.claude/hooks/frago/ because frago-core is frago's runtime component, not
a Claude Code plugin. The wheel bundles all four platform binaries, so
upgrading frago-cli upgrades them automatically; deploy just syncs the
right one to the stable path settings.json points at.
"""

import contextlib
import filecmp
import json
import logging
import os
import platform
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

from frago.init.app_control import smart_app_control_warning

logger = logging.getLogger(__name__)


def get_platform_key() -> str:
    """Return the platform directory name matching the current OS and architecture.

    Returns:
        One of: linux-x86_64, darwin-arm64, darwin-x86_64, windows-x86_64

    Raises:
        RuntimeError: If the current platform is not supported.
    """
    system = platform.system().lower()
    machine = platform.machine().lower()

    arch_map = {
        ("linux", "x86_64"): "linux-x86_64",
        ("linux", "amd64"): "linux-x86_64",
        ("darwin", "arm64"): "darwin-arm64",
        ("darwin", "aarch64"): "darwin-arm64",
        ("darwin", "x86_64"): "darwin-x86_64",
        ("windows", "x86_64"): "windows-x86_64",
        ("windows", "amd64"): "windows-x86_64",
    }

    key = arch_map.get((system, machine))
    if not key:
        raise RuntimeError(f"Unsupported platform: {system}-{machine}")
    return key


def get_binary_name() -> str:
    """Return the binary filename for the current OS."""
    if platform.system().lower() == "windows":
        return "frago-core.exe"
    return "frago-core"


def get_engine_argv() -> list[str]:
    """Return the argv prefix that selects the hook (engine) entry.

    frago-core runs two entries in one binary: the default (no args) is the
    agentic kernel; ``--engine`` selects the hook router that Claude Code /
    opencode invoke per event. Every hook command must carry it, or a hook
    invocation would silently launch the kernel instead.
    """
    return ["--engine"]


def get_bundled_binary_path() -> Path:
    """Return the path to the bundled binary for the current platform.

    Raises:
        FileNotFoundError: If the binary for this platform is not bundled.
    """
    pkg_bin = Path(__file__).resolve().parent.parent / "bin"
    platform_key = get_platform_key()
    binary = pkg_bin / platform_key / get_binary_name()

    if not binary.exists():
        raise FileNotFoundError(f"No precompiled binary for {platform_key}. Expected at: {binary}")
    return binary


def get_hook_deploy_path() -> Path:
    """Return ~/.frago/bin/ without creating it (read-only path probe)."""
    return Path.home() / ".frago" / "bin"


def resolve_core_binary_readonly() -> tuple[Path | None, str, str | None]:
    """Read-only probe for the built-in frago-core binary without creating directories.

    Single source of truth shared by ``frago.init.checker.check_frago_core``
    and ``frago.agent_driver.startup_readiness.probe_coreagent_readiness`` so
    diagnostics never emit contradictory installation verdicts on a fresh
    machine.

    Returns:
        ``(path, source, error)`` where ``source`` is:
        - ``"deployed"``: binary exists at ``~/.frago/bin/frago-core(.exe)``;
        - ``"bundled"``: not yet deployed to ``~/.frago/bin``, but the bundled
          platform binary inside the installed package is available;
        - ``"missing"``: neither deployed nor bundled binary is available.
    """
    deployed = get_hook_deploy_path() / get_binary_name()
    if deployed.is_file():
        return deployed, "deployed", None

    try:
        bundled = get_bundled_binary_path()
        return bundled, "bundled", None
    except (FileNotFoundError, RuntimeError) as exc:
        return None, "missing", str(exc)


def get_hook_deploy_dir() -> Path:
    """Return ~/.frago/bin/, creating it if needed."""
    deploy_dir = get_hook_deploy_path()
    deploy_dir.mkdir(parents=True, exist_ok=True)
    return deploy_dir


def deploy_hook_binary(force: bool = False) -> Path:
    """Copy the platform-appropriate binary to ~/.frago/bin/.

    Also removes the legacy ~/.claude/hooks/frago/ copy so an upgraded
    install never runs a stale binary (the runtime path changed once;
    leftover copies there are dead weight and a drift hazard).

    Args:
        force: Overwrite even if the target already exists and has the same size.

    Returns:
        Path to the deployed binary.

    Raises:
        FileNotFoundError: If no binary is bundled for this platform.
        RuntimeError: If the platform is not supported.
    """
    # Say this before copying anything. A blocked hook binary produces no error
    # of its own — the deploy succeeds, the file is in place, and the routing
    # just never happens. Without this line the log gives no reason to suspect
    # the platform.
    warning = smart_app_control_warning()
    if warning:
        logger.warning("Hook binary may not load:\n%s", warning)

    src = get_bundled_binary_path()
    dst_dir = get_hook_deploy_dir()
    dst = dst_dir / get_binary_name()

    # Clean the legacy copy before the idempotency early-return: the cleanup
    # must happen on every deploy, not only when the binary actually changes.
    # Otherwise a second server start with an already-current binary would
    # skip it and leftover legacy copies would survive.
    cleanup_legacy_hook_copy()
    cleanup_retired_locked_copies(dst_dir, dst.name)

    if dst.exists() and not force and filecmp.cmp(src, dst, shallow=False):
        return dst

    # Write the new binary next to the old one, then swap it in with one rename.
    # Copying over the live file rewrites a program that hooks may be executing
    # at that very moment, and the first run right after (the supported-events
    # query below) is exactly when that shows. A rename leaves running
    # processes on the old file and every new one on the complete new file.
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tmp")
    shutil.copy2(src, tmp)
    if platform.system().lower() != "windows":
        tmp.chmod(tmp.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    try:
        os.replace(tmp, dst)
    except OSError:
        # Windows refuses to overwrite or delete an executable that is currently
        # running (e.g. a resident CoreAgent session in a tmux pane), raising
        # WinError 5 (Access is denied). However, Windows allows renaming a
        # running executable in the same directory. Move the locked dst aside
        # to a `.old.<pid>.<ts>` name, then swap `tmp` into `dst`.
        swapped = False
        if dst.exists():
            retired = dst.with_name(f".{dst.name}.old.{os.getpid()}.{int(time.time() * 1000)}")
            with contextlib.suppress(OSError):
                os.replace(dst, retired)
                try:
                    os.replace(tmp, dst)
                    swapped = True
                except OSError:
                    with contextlib.suppress(OSError):
                        os.replace(retired, dst)
        if not swapped:
            with contextlib.suppress(OSError):
                tmp.unlink()
            shutil.copy2(src, dst)

    return dst


def cleanup_retired_locked_copies(dst_dir: Path, binary_name: str) -> None:
    """Remove `.frago-core.exe.old.*` backups once their holding processes exit."""
    prefix = f".{binary_name}.old."
    with contextlib.suppress(OSError):
        for entry in dst_dir.iterdir():
            if entry.name.startswith(prefix):
                with contextlib.suppress(OSError):
                    entry.unlink()


def get_hook_binary_path() -> str:
    """Return the absolute path string to the deployed hook binary.

    Useful for generating settings.json hook commands.
    """
    deploy_dir = get_hook_deploy_dir()
    return str(deploy_dir / get_binary_name())


def get_legacy_hook_dir() -> Path:
    """Return the historical ~/.claude/hooks/frago/ directory, if present.

    Same directory ``retired_artifacts`` sweeps the leftover *scripts* out of;
    here it is only about binaries. Imported inside the function so the two
    modules can name one directory without importing each other at module load.
    """
    from frago.init.retired_artifacts import get_claude_dir

    return get_claude_dir() / "hooks" / "frago"


def cleanup_legacy_hook_copy() -> None:
    """Remove stale binaries left by previous deploy layouts.

    Two generations of leftovers can exist:
    - ~/.claude/hooks/frago/frago-hook (pre-1.2.x runtime location)
    - ~/.frago/bin/frago-hook (pre-renaming runtime copy)

    The current layout is ~/.frago/bin/frago-core. Stale copies are dead
    weight and, worse, a drift hazard: if a settings.json still points at one,
    an upgraded frago would keep running the stale binary. Deleting them
    forces any stale reference to surface loudly rather than silently run an
    old hook.

    The ``.exe`` suffix is part of the name on Windows. Omitting it made this
    function a no-op there, so ``~/.claude/hooks/frago/frago-hook.exe`` survived
    every deploy — and a settings.json still pointing at it kept running the
    pre-rename binary indefinitely, which is exactly the drift this is meant to
    prevent.

    Best-effort: missing copies are normal (fresh install). Scripts in that
    directory are a different kind of leftover — they are registered in
    settings.json and have to be unregistered before they are deleted, which is
    ``retired_artifacts``'s job, not this one's.
    """
    suffix = ".exe" if platform.system().lower() == "windows" else ""
    legacy_name = f"frago-hook{suffix}"
    candidates = [
        get_legacy_hook_dir() / legacy_name,
        get_hook_deploy_dir() / legacy_name,
    ]
    for stale in candidates:
        with contextlib.suppress(OSError):
            if stale.exists():
                stale.unlink()
                logger.info("Removed legacy hook binary: %s", stale)


# ---------------------------------------------------------------------------
# Hook event registration sync
# ---------------------------------------------------------------------------


QUERY_ATTEMPTS = 3
QUERY_RETRY_DELAY_SECONDS = 0.5


def _ask_supported_events(binary: str) -> tuple[list[dict[str, Any]], str]:
    """One ``--supported-events`` call. Returns the events, or ``[]`` and why not."""
    try:
        result = subprocess.run(
            [binary, "--supported-events"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=5,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        return [], f"{type(e).__name__}: {e}"
    if result.returncode != 0 or not result.stdout.strip():
        stderr = result.stderr.strip()[:300] or "(no stderr)"
        return [], f"exit {result.returncode}, stderr: {stderr}"
    try:
        events = json.loads(result.stdout.strip())
    except json.JSONDecodeError as e:
        return [], f"unreadable output: {e}"
    if isinstance(events, list) and all(
        isinstance(e, dict) and "event" in e and "matcher" in e for e in events
    ):
        return events, ""
    return [], "output is not an event list"


def query_supported_events(hook_path: str) -> list[dict[str, Any]]:
    """Ask frago-core which hook events it handles.

    Every hook registration (Claude Code, codex) is written from this answer,
    and an empty answer makes the caller skip the write — the machine then
    keeps its old registration with nothing to show for it but a log line.
    That happened on a real upgrade: the freshly deployed binary answered
    nothing on its first run and a whole release's registration changes never
    landed. So a failure is retried, each one is logged with its reason, and
    when the deployed copy keeps failing the binary bundled in the package —
    the same version, the source the deployed copy was made from — is asked
    instead.

    Returns:
        List of dicts like [{"event": "SessionStart", "matcher": ""}, ...].
        Empty only when neither copy answers.
    """
    candidates = [hook_path]
    with contextlib.suppress(FileNotFoundError, RuntimeError):
        bundled = str(get_bundled_binary_path())
        if bundled != hook_path:
            candidates.append(bundled)

    for binary in candidates:
        for attempt in range(1, QUERY_ATTEMPTS + 1):
            events, why = _ask_supported_events(binary)
            if events:
                if binary != hook_path or attempt > 1:
                    logger.warning("Supported events came from %s on attempt %d", binary, attempt)
                return events
            logger.warning(
                "frago-core --supported-events failed (%s, attempt %d/%d): %s",
                binary,
                attempt,
                QUERY_ATTEMPTS,
                why,
            )
            if attempt < QUERY_ATTEMPTS:
                time.sleep(QUERY_RETRY_DELAY_SECONDS)
    return []


def sync_hook_events(hook_path: str) -> None:
    """Ensure settings.json hook registrations match what frago-core supports.

    Only touches frago entries — other hooks are left untouched.
    Matcher values come from frago-core itself (source of truth).
    Skipped completely while Claude Code is disabled via ontology killswitch.
    """
    from frago.ontology.runtime import is_kernel_disabled

    if is_kernel_disabled("claude"):
        logger.debug("Skipping Claude Code hook sync (claude is temporarily disabled)")
        return

    from frago.init.configurator import CLAUDE_SETTINGS_PATH, load_claude_settings

    supported = query_supported_events(hook_path)
    if not supported:
        logger.warning("No supported events from frago-core, skipping sync")
        return

    # Claude Code on Windows launches hooks via Git Bash (/usr/bin/bash);
    # backslash paths get eaten as escape sequences. Forward slashes work
    # for both Windows APIs and bash, and are a no-op on POSIX.
    hook_path = hook_path.replace("\\", "/")

    supported_event_names = {desc["event"] for desc in supported}

    settings = load_claude_settings()
    hooks = settings.setdefault("hooks", {})

    # The hook command is "<binary> --engine": the default (no-arg) entry of
    # frago-core is the agentic kernel, and a bare path would launch that
    # instead of routing the event. The engine flag keeps hook invocations
    # on the hook entry no matter what the binary's default becomes.
    command = " ".join([hook_path, *get_engine_argv()])
    # 20s, not 10s. Matching rules answer in milliseconds, but the prompt-time
    # review pass calls a model, and measured against the live rule set its slow
    # tail reaches ten seconds. When the runtime kills the hook for running long
    # the agent loses everything the hook would have said — including the
    # instant, deterministic rule injections that had already been computed. The
    # review pass has its own, much shorter deadline and gives up on its own; the
    # headroom here exists so that giving up costs only the review pass.
    frago_entry = {
        "type": "command",
        "command": command,
        "timeout": 20,
    }

    changed = False

    # Ensure supported events are registered with correct matcher AND command
    for desc in supported:
        event = desc["event"]
        matcher = desc["matcher"]
        if not _has_frago_hook_with_matching_entry(hooks, event, matcher, frago_entry):
            # Stale entry (wrong matcher, command path, or timeout) → remove + re-add
            _remove_frago_hook(hooks, event)
            _ensure_frago_hook(hooks, event, matcher, frago_entry)
            changed = True

    # Remove frago from events it no longer supports
    for event in list(hooks.keys()):
        if event not in supported_event_names and _remove_frago_hook(hooks, event):
            changed = True
            if not hooks[event]:
                del hooks[event]

    if changed:
        CLAUDE_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(CLAUDE_SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2, ensure_ascii=False)
        logger.info("Hook events synced: %s", [d["event"] for d in supported])
    else:
        logger.debug("Hook events already in sync")


def _is_frago_hook(entry: dict[str, Any]) -> bool:
    """Check if a hook entry belongs to frago.

    Matches both the pre-renaming ``frago-hook`` (stale settings.json from an
    older install) and the current ``frago-core`` binary. A stale entry must
    still be recognised so the sync pass can replace it rather than leave a
    second copy of the event running.
    """
    return entry.get("type") == "command" and (
        "frago-core" in entry.get("command", "") or "frago-hook" in entry.get("command", "")
    )


def _has_frago_hook_with_matching_entry(
    hooks: dict[str, Any], event: str, matcher: str, entry: dict[str, Any]
) -> bool:
    """Is this event already registered exactly the way we want it?

    Compares the timeout as well as the matcher and command. It used to compare
    only the latter two, which meant a timeout changed in frago's code never
    reached a machine that already had the hook registered: the command was
    unchanged, so the whole entry was left alone and the new value silently never
    applied. The timeout is what stops the runtime from killing a hook mid-run,
    so a change to it has to propagate.
    """
    for group in hooks.get(event, []):
        if group.get("matcher", "") != matcher:
            continue
        for hook in group.get("hooks", []):
            if (
                _is_frago_hook(hook)
                and hook.get("command") == entry.get("command")
                and hook.get("timeout") == entry.get("timeout")
            ):
                return True
    return False


def _ensure_frago_hook(
    hooks: dict[str, Any], event: str, matcher: str, entry: dict[str, Any]
) -> None:
    """Add a frago entry to an event with the specified matcher."""
    if event not in hooks:
        hooks[event] = []
    hooks[event].append({"matcher": matcher, "hooks": [entry]})


def _remove_frago_hook(hooks: dict[str, Any], event: str) -> bool:
    """Remove frago entries from an event. Returns True if anything was removed."""
    if event not in hooks:
        return False
    removed = False
    groups = hooks[event]
    for group in groups[:]:
        original_len = len(group.get("hooks", []))
        group["hooks"] = [h for h in group.get("hooks", []) if not _is_frago_hook(h)]
        if len(group["hooks"]) < original_len:
            removed = True
        if not group["hooks"]:
            groups.remove(group)
    return removed


# ---------------------------------------------------------------------------
# agy —— 另一份 hooks.json，另一套方言
# ---------------------------------------------------------------------------
#
# Claude Code 从 ``~/.claude/settings.json`` 的 ``hooks`` 段读注册，事件名当键；agy 另起
# 一份 ``hooks.json``，顶层键是 **hook 名**（frago 只占名为 ``frago`` 的那一个），每个名字
# 底下再挂事件。两者的形状也不同：SessionStart / Stop 是平铺的 handler 列表，
# PreToolUse / PostToolUse 要拿 ``matcher`` 包一层（见 agy 自带的 agy-customizations 手册
# ``hooks.md``）。所以这一路单独写，不复用 claude 那几个私有函数。
#
# 命令走 ``frago agy-hook --event …`` 而非引擎二进制：agy 的入参是 camelCase、出参分三种
# 形状，引擎看不懂，中间那层垫片（``cli/agy_hook.py``）必须先过一道。

#: agy 的全局自定义根目录。项目内是 ``.agents/``，全局是 ``~/.gemini/config/``
#: （agy 手册 ``json_configs.md`` 写明）。
AGY_HOOKS_FILENAME = "hooks.json"
#: frago 在 agy 那份 hooks.json 里的条目名。顶层键就是 hook 名。
AGY_HOOK_NAME = "frago"
#: 平铺形状的事件（handler 直接是列表）。
#:
#: ``PreInvocation`` 是 agy 那一侧的 ``UserPromptSubmit``——轻量 ai 的每轮复核只挂在它上面。
#: 2026-10-14 之前这里没有它，那一版把"名字对不上"当成了"没有对端"，agy 会话因此从来没跑过
#: 轻量 ai，而表面上一切正常（开场注入与工具拦截都在）。
_AGY_FLAT_EVENTS = ("SessionStart", "PreInvocation", "Stop")
#: 要拿 matcher 包一层的事件。
_AGY_MATCHED_EVENTS = ("PreToolUse", "PostToolUse")
#: 与 claude 那份 settings.json 同一个值：规则答在毫秒级，20 秒是给意外留的余量。
_AGY_HOOK_TIMEOUT = 20


def get_agy_hooks_path() -> Path:
    """agy 的 hook 配置落点（``~/.gemini/config/hooks.json``）。"""
    return Path.home() / ".gemini" / "config" / AGY_HOOKS_FILENAME


def _agy_hook_command(event: str) -> str:
    """写进 agy hooks.json 的那条命令。

    用 frago 的**绝对路径**（与 claude 那份 settings.json 同一个做法）：hook 跑在 agy 拉起的
    shell 里，那份 PATH 未必有 frago，裸名字会静默失效。找不到就退回裸 ``frago``，至少留个
    能被人工排查的线索。
    """
    cli = shutil.which("frago") or "frago"
    return f"{cli} agy-hook --event {event}"


def _agy_hook_entry() -> dict[str, Any]:
    """frago 在 agy hooks.json 里那一整块（四个事件）。"""
    entry: dict[str, Any] = {}
    for event in _AGY_FLAT_EVENTS:
        entry[event] = [
            {"type": "command", "command": _agy_hook_command(event), "timeout": _AGY_HOOK_TIMEOUT}
        ]
    for event in _AGY_MATCHED_EVENTS:
        entry[event] = [
            {
                "matcher": "*",
                "hooks": [
                    {
                        "type": "command",
                        "command": _agy_hook_command(event),
                        "timeout": _AGY_HOOK_TIMEOUT,
                    }
                ],
            }
        ]
    return entry


def check_agy_hook_readiness() -> dict[str, Any]:
    """只读启动自检：核验 agy hooks.json 指向的 frago CLI 与 frago-core 引擎存在且可执行。"""
    issues: list[str] = []
    cli_path = shutil.which("frago")
    cli_ok = bool(cli_path and os.path.isfile(cli_path) and os.access(cli_path, os.X_OK))
    if not cli_ok:
        issues.append("frago_cli_not_executable")

    engine_path = str(get_hook_deploy_path() / get_binary_name())
    engine_ok = os.path.isfile(engine_path) and os.access(engine_path, os.X_OK)
    if not engine_ok:
        # 退查随包二进制（冷启动尚未 deploy 时给出明确告警）
        try:
            bundled = get_bundled_binary_path()
            if not (bundled.is_file() and os.access(bundled, os.X_OK)):
                issues.append("frago_core_engine_not_executable")
        except Exception:
            issues.append("frago_core_engine_missing")

    return {
        "ok": len(issues) == 0,
        "cli_path": cli_path,
        "cli_executable": cli_ok,
        "engine_path": engine_path,
        "engine_executable": engine_ok,
        "issues": issues,
    }


def sync_agy_hook_events() -> None:
    """把 frago 条目写进 agy 的 hooks.json，用户与别家插件的条目一个字节不动。

    与 claude 那份最大的不同：agy 的顶层键是 hook 名，不是事件名。frago 只占名为 ``frago``
    的那一个键，其余键原样保留。三处防御：agy 没装就不写（不凭空造 ``~/.gemini``）；文件
    格式坏就跳过并告警（NEVER 拿一份空表顶掉用户既有内容）；写盘走临时文件加原子替换
    （写到一半被杀不会留下半份 JSON）。
    """
    path = get_agy_hooks_path()
    if not path.parent.parent.exists():
        logger.debug("agy 没装（%s 不在），跳过 hook 登记", path.parent.parent)
        return

    from frago.server.launch_guard import source_checkout_root

    if source_checkout_root() is not None:
        logger.debug("源码仓虚拟环境内运行，跳过 agy hook 登记")
        return

    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                logger.warning("agy hooks.json 不是对象，跳过（不动用户内容）")
                return
        else:
            data = {}
    except (OSError, json.JSONDecodeError):
        logger.warning("agy hooks.json 读不动，跳过（不动用户内容）", exc_info=True)
        return

    entry = _agy_hook_entry()
    if data.get(AGY_HOOK_NAME) == entry:
        logger.debug("agy hooks.json 已是目标形状")
        readiness = check_agy_hook_readiness()
        if not readiness["ok"]:
            logger.warning("agy hook 自检发现异常：%s", readiness["issues"])
        return

    data[AGY_HOOK_NAME] = entry
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        logger.warning("agy hooks.json 写不动", exc_info=True)
        return
    logger.info("agy hook 已登记：%s", path)
    readiness = check_agy_hook_readiness()
    if not readiness["ok"]:
        logger.warning("agy hook 登记后自检发现异常：%s", readiness["issues"])
