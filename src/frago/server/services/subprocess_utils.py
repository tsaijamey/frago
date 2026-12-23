"""Base service utilities.

Provides common functionality for all services including:
- Cross-platform subprocess execution with Windows compatibility
- UTF-8 environment variable setup
- Logging configuration
"""

import logging
import os
import platform
import shutil
import subprocess
from pathlib import Path
from typing import Any

from frago.compat import get_windows_subprocess_kwargs

logger = logging.getLogger(__name__)

# Where frago unpacks the GitHub CLI when the machine has no package manager to
# do it. Nothing puts this on the shell PATH, so every lookup of `gh` has to
# check here as well or a freshly installed binary looks missing.
GH_MANAGED_BIN_DIR = Path.home() / ".frago" / "tools" / "gh" / "bin"


def get_extra_bin_dirs() -> list[str]:
    """Common user and package-manager bin dirs omitted from minimal service PATHs."""
    dirs = [str(Path.home() / ".local" / "bin")]
    system = platform.system()
    if system == "Darwin":
        dirs.extend(["/opt/homebrew/bin", "/usr/local/bin"])
    elif system == "Linux":
        dirs.extend(["/usr/local/bin", "/usr/bin"])
    elif system == "Windows":
        program_files = os.environ.get("ProgramFiles")
        local_app = os.environ.get("LOCALAPPDATA")
        if program_files:
            dirs.append(str(Path(program_files) / "GitHub CLI"))
        if local_app:
            dirs.append(str(Path(local_app) / "Programs" / "GitHub CLI"))
    dirs.append(str(GH_MANAGED_BIN_DIR))
    return dirs


def find_gh_binary() -> str | None:
    """Locate the gh executable across PATH, standard install dirs, and frago's managed dir.

    Returns the full path, or None when gh is genuinely absent.
    """
    found = shutil.which("gh")
    if found:
        return found

    extra_path = os.pathsep.join(get_extra_bin_dirs())
    found = shutil.which("gh", path=extra_path)
    if found:
        return found

    managed = GH_MANAGED_BIN_DIR / ("gh.exe" if platform.system() == "Windows" else "gh")
    if managed.exists():
        return str(managed)

    return None


def get_agent_command(agent_type: str = "claude") -> list[str]:
    """Get the command to run a cli-agent without console window flash on Windows.

    On Windows, claude is installed as a .CMD file which causes console window flash;
    this returns the direct node.exe + cli.js command to avoid that. Other agents
    return their bare binary name (Windows flash workaround is claude-specific).

    Args:
        agent_type: which cli-agent ("claude" / "opencode" / "codex")

    Returns:
        Command list to execute the agent CLI
    """
    if agent_type != "claude":
        return [agent_type]

    if platform.system() != "Windows":
        return ["claude"]

    # Find claude.cmd location
    claude_cmd = shutil.which("claude")
    if not claude_cmd:
        return ["claude"]

    claude_path = Path(claude_cmd)

    # Check if it's a .cmd file
    if claude_path.suffix.lower() != ".cmd":
        return ["claude"]

    # Look for the cli.js file relative to claude.cmd
    cli_js = claude_path.parent / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
    if not cli_js.exists():
        return ["claude"]

    # Find node.exe
    node_exe = claude_path.parent / "node.exe"
    if not node_exe.exists():
        node_exe_path = shutil.which("node")
        if not node_exe_path:
            return ["claude"]
        node_exe = Path(node_exe_path)

    return [str(node_exe), str(cli_js)]


def get_claude_command() -> list[str]:
    """Thin backward-compatible wrapper over get_agent_command("claude")."""
    return get_agent_command("claude")


def get_gh_command() -> list[str]:
    """Get the command to run gh CLI without console window flash on Windows.

    On Windows, gh might be installed as a .CMD file which causes console window flash.
    This function returns the direct executable path to avoid that.

    Returns:
        Command list to execute gh CLI
    """
    gh_path = find_gh_binary()

    if platform.system() != "Windows":
        # Bare "gh" keeps error messages readable when it is on PATH anyway;
        # when discovered only in fallback/managed dirs (minimal daemon PATH),
        # return the resolved full path so subprocesses can execute it.
        if gh_path and not shutil.which("gh"):
            return [gh_path]
        return ["gh"]

    if not gh_path:
        return ["gh"]

    gh_path_obj = Path(gh_path)

    # If it's a .cmd file, look for gh.exe in the same directory
    if gh_path_obj.suffix.lower() == ".cmd":
        gh_exe = gh_path_obj.with_suffix(".exe")
        if gh_exe.exists():
            return [str(gh_exe)]
        # Try parent directory (common for scoop installs)
        gh_exe = gh_path_obj.parent / "gh.exe"
        if gh_exe.exists():
            return [str(gh_exe)]

    return [str(gh_path_obj)]


def resolve_command_path(cmd: list[str]) -> list[str]:
    """Resolve command to full path on all platforms.

    Ensures subprocess can find the executable regardless of PATH inheritance issues.

    Args:
        cmd: Command and arguments as list

    Returns:
        Command list with first element resolved to full path if found
    """
    if not cmd:
        return cmd

    executable = shutil.which(cmd[0])
    if executable:
        return [executable] + cmd[1:]

    if cmd[0] == "gh":
        gh_path = find_gh_binary()
        if gh_path:
            return [gh_path] + cmd[1:]

    return cmd


def get_utf8_env() -> dict[str, str]:
    """Get environment variables with UTF-8 encoding for Windows compatibility.

    Returns:
        Copy of os.environ with PYTHONIOENCODING and PYTHONUTF8 set to utf-8/1.
    """
    from frago.env_registry import nested_cli_marker_env

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    # Strip nested-session CLI markers registered in env_registry
    for key in nested_cli_marker_env():
        env.pop(key, None)
    return env


def run_subprocess(
    cmd: list[str],
    timeout: int = 30,
    capture_output: bool = True,
    check: bool = False,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    """Run subprocess with Windows compatibility.

    Wraps subprocess.run with:
    - Windows command path resolution via prepare_command_for_windows
    - UTF-8 encoding for output
    - Configurable timeout
    - Hidden console window on Windows

    Args:
        cmd: Command and arguments as list
        timeout: Timeout in seconds (default 30)
        capture_output: Whether to capture stdout/stderr (default True)
        check: Whether to raise on non-zero return code (default False)
        cwd: Working directory for the subprocess
        env: Environment variables (if None, uses get_utf8_env())

    Returns:
        CompletedProcess instance with returncode, stdout, stderr

    Raises:
        subprocess.TimeoutExpired: If command exceeds timeout
        subprocess.CalledProcessError: If check=True and command fails
    """
    if env is None:
        env = get_utf8_env()

    effective_timeout = timeout if (timeout is not None and timeout > 0) else 30
    kwargs: dict[str, Any] = {
        "capture_output": capture_output,
        "text": True,
        "encoding": "utf-8",
        "env": env,
        "check": check,
        "cwd": cwd,
        **get_windows_subprocess_kwargs(),
    }

    return subprocess.run(resolve_command_path(cmd), timeout=effective_timeout, **kwargs)


def run_subprocess_background(
    cmd: list[str],
    stdout: Any | None = subprocess.DEVNULL,
    stderr: Any | None = subprocess.DEVNULL,
    stdin: Any | None = subprocess.DEVNULL,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    start_new_session: bool = True,
) -> subprocess.Popen:
    """Start a subprocess in background (non-blocking).

    Used for long-running processes like agent tasks.
    On Windows, uses CREATE_NO_WINDOW flag to prevent console window popup.

    Args:
        cmd: Command and arguments as list
        stdout: stdout handling (default DEVNULL)
        stderr: stderr handling (default DEVNULL)
        stdin: stdin handling (default DEVNULL)
        cwd: Working directory for the subprocess
        env: Environment variables (if None, uses get_utf8_env())
        start_new_session: Whether to start in new session (default True, Unix only)

    Returns:
        Popen instance for the background process
    """
    if env is None:
        env = get_utf8_env()

    kwargs: dict[str, Any] = {
        "stdout": stdout,
        "stderr": stderr,
        "stdin": stdin,
        "cwd": cwd,
        "env": env,
        **get_windows_subprocess_kwargs(),
    }

    if platform.system() != "Windows":
        # Unix: use start_new_session to detach from terminal
        kwargs["start_new_session"] = start_new_session

    return subprocess.Popen(resolve_command_path(cmd), **kwargs)


def run_subprocess_interactive(
    cmd: list[str],
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.Popen:
    """Start an interactive subprocess with stdin/stdout/stderr pipes.

    Used for interactive processes like Claude CLI console sessions.
    On Windows, uses CREATE_NO_WINDOW flag to prevent console window popup.

    Args:
        cmd: Command and arguments as list
        cwd: Working directory for the subprocess
        env: Environment variables (if None, uses get_utf8_env())

    Returns:
        Popen instance with stdin, stdout, stderr pipes
    """
    if env is None:
        env = get_utf8_env()

    kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "bufsize": 1,
        "cwd": cwd,
        "env": env,
        **get_windows_subprocess_kwargs(),
    }

    return subprocess.Popen(resolve_command_path(cmd), **kwargs)
