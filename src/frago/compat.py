"""Cross-platform compatibility utilities"""
import os
import platform
import re
import shutil
import sys
import urllib.parse

# 误带前导斜杠的 Windows 盘符路径（例如从 RFC 8089 的 file:///C:/Users/...
# 简单切掉 "file://" 得到的 "/C:/Users/..."，或 urlsplit().path 直接返回的 "/C:/..."）。
# 严格限定为单字母盘符 + 冒号，随后必须紧跟路径分隔符或字符串结束，
# 绝不误伤 macOS/Linux 绝对路径（/Users/...）、MSYS 路径（/c/Users/...）或 UNC（//host/share）。
_WIN_DRIVE_LEADING_SLASH_RE = re.compile(r"^/([A-Za-z]:)(?=[\\/]|$)")
_WIN_DRIVE_NETLOC_RE = re.compile(r"^[A-Za-z]:$")


def strip_windows_drive_leading_slash(path: str) -> str:
    """剥掉误加在 Windows 盘符前的单个前导斜杠（``/C:/foo`` → ``C:/foo``）。

    对合法的 Windows 路径（``C:\\foo``、``C:/foo``）、UNC（``\\\\host\\share`` /
    ``//host/share``）、MSYS 路径（``/c/foo``）与 POSIX 绝对路径（``/Users/foo``）
    均保持原样不变。
    """
    if not path:
        return path
    return _WIN_DRIVE_LEADING_SLASH_RE.sub(r"\1", path, count=1)


def file_uri_to_path(uri: str) -> str:
    """将 ``file://`` URI 无损转换为本机文件系统路径；非 ``file://`` 原样返回。

    兼容：
    - POSIX 绝对路径：``file:///Users/frago/a%20b`` → ``/Users/frago/a b``
    - Windows 盘符（含百分号编码）：``file:///C:/Users/11744`` / ``file:///C%3A/Users/11744``
      / ``file://localhost/C:/Users/11744`` → ``C:/Users/11744``
    - 非标准双斜杠 Windows 盘符容错：``file://C:/Users/11744`` → ``C:/Users/11744``
    - Windows UNC 共享路径：``file://host/share/dir`` → ``//host/share/dir``
    """
    if not uri or not uri[:7].lower() == "file://":
        return uri
    parsed = urllib.parse.urlsplit(uri)
    netloc = urllib.parse.unquote(parsed.netloc or "")
    path = urllib.parse.unquote(parsed.path or "")
    if netloc and netloc.lower() != "localhost":
        if _WIN_DRIVE_NETLOC_RE.fullmatch(netloc):
            return f"{netloc}{path}"
        return f"//{netloc}{path}"
    return strip_windows_drive_leading_slash(path)


def _supports_unicode() -> bool:
    """Check if current terminal supports Unicode output"""
    if platform.system() != "Windows":
        return True

    # Must have UTF-8 stdout encoding to output Unicode
    try:
        encoding = sys.stdout.encoding or ""
        if encoding.lower() not in ("utf-8", "utf8"):
            return False
    except Exception:
        return False

    # Windows Terminal and modern consoles support Unicode
    return bool(os.environ.get("WT_SESSION") or os.environ.get("TERM_PROGRAM"))


# Cross-platform symbols with fallback
_UNICODE_SUPPORTED = _supports_unicode()

SYMBOLS = {
    "clipboard": "📋" if _UNICODE_SUPPORTED else "[i]",
    "package": "📦" if _UNICODE_SUPPORTED else "[*]",
    "check": "✓" if _UNICODE_SUPPORTED else "[OK]",
    "cross": "✗" if _UNICODE_SUPPORTED else "[X]",
    "arrow": "→" if _UNICODE_SUPPORTED else "->",
    "info": "ℹ" if _UNICODE_SUPPORTED else "[i]",
}


def prepare_command_for_windows(cmd: list[str]) -> list[str]:
    """Adjust command format for Windows platform

    npm globally installed commands are .CMD batch files on Windows.
    Execute using full path directly instead of via cmd.exe /c (which truncates arguments at newlines).

    Args:
        cmd: Original command list

    Returns:
        Adjusted command list
    """
    if platform.system() != "Windows":
        return cmd

    if not cmd:
        return cmd

    # Find the full path to the executable
    executable = shutil.which(cmd[0])
    if executable:
        # Replace command name with full path
        # This allows subprocess to execute .CMD files directly without cmd.exe /c
        # Important: cmd.exe /c truncates arguments at newlines, losing multi-line prompts
        return [executable] + cmd[1:]

    return cmd


def _search_node_version_dirs(base_dir: str, subpath: str, executable: str) -> str | None:
    """Search for executable in Node version manager directories.

    Args:
        base_dir: Base directory containing version subdirectories
        subpath: Path within each version directory (e.g., "bin", "installation/bin")
        executable: Name of the executable to find

    Returns:
        Full path to executable if found, None otherwise
    """
    if not os.path.isdir(base_dir):
        return None
    try:
        for version in os.listdir(base_dir):
            if version.startswith("."):
                continue
            candidate = os.path.join(base_dir, version, subpath, executable)
            if os.path.isfile(candidate):
                return candidate
    except OSError:
        pass
    return None


_AGENT_BINARY = {
    "claude": "claude",
    "opencode": "opencode",
    "codex": "codex",
    "agy": "agy",
}


def find_agy_cli() -> str | None:
    """Find Antigravity (agy) CLI executable path.

    agy's own installer places the binary under ``~/.local/bin/agy`` which is
    often absent from non-interactive server PATHs, so check it before
    falling back to PATH and standard system/Homebrew locations.
    """
    from pathlib import Path

    local = Path.home() / ".local" / "bin" / "agy"
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)

    path = shutil.which("agy")
    if path:
        return path

    if platform.system() != "Windows":
        for base in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
            candidate = os.path.join(base, "agy")
            if os.path.isfile(candidate):
                return candidate
    return None


def find_agent_cli(agent_type: str) -> str | None:
    """Find a cli-agent executable path by agent type.

    claude keeps its deep Node-version-manager search (npm-installed); agy
    checks ``~/.local/bin/agy`` first; other agents fall back to PATH plus
    common system/Homebrew locations. Returns the full path, or None if not
    found (or temporarily disabled via ontology killswitch).
    """
    from frago.ontology.runtime import is_kernel_disabled

    if is_kernel_disabled(agent_type):
        return None
    if agent_type == "claude":
        return find_claude_cli()
    if agent_type == "agy":
        return find_agy_cli()

    binary = _AGENT_BINARY.get(agent_type, agent_type)
    path = shutil.which(binary)
    if path:
        return path

    if platform.system() != "Windows":
        for base in ("/usr/local/bin", "/usr/bin", "/opt/homebrew/bin"):
            candidate = os.path.join(base, binary)
            if os.path.isfile(candidate):
                return candidate
    return None


def find_claude_cli() -> str | None:
    """Find claude CLI executable path.

    Returns full path to claude executable, or None if not found (or temporarily disabled).
    Searches common npm global install locations if not in PATH,
    including Node version managers (nvm, fnm, volta, asdf) and pnpm.
    """
    from frago.ontology.runtime import is_kernel_disabled

    if is_kernel_disabled("claude"):
        return None
    # Try PATH first
    path = shutil.which("claude")
    if path:
        return path

    home = os.path.expanduser("~")

    # Windows: try common npm global locations and Node version managers
    if platform.system() == "Windows":
        appdata = os.environ.get("APPDATA", "")
        localappdata = os.environ.get("LOCALAPPDATA", "")

        candidates = [
            # Standard npm global paths
            os.path.join(appdata, "npm", "claude.cmd"),
            os.path.join(localappdata, "npm", "claude.cmd"),
            # pnpm global path
            os.path.join(localappdata, "pnpm", "claude.cmd"),
        ]

        # Check environment variable hints for pnpm
        pnpm_home = os.environ.get("PNPM_HOME", "")
        if pnpm_home:
            candidates.append(os.path.join(pnpm_home, "claude.cmd"))

        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate

        # fnm: search in node-versions directory
        fnm_dir = os.environ.get("FNM_DIR", os.path.join(appdata, "fnm"))
        result = _search_node_version_dirs(
            os.path.join(fnm_dir, "node-versions"), "installation", "claude.cmd"
        )
        if result:
            return result

        # nvm-windows: search in nvm directory
        nvm_home = os.environ.get("NVM_HOME", os.path.join(appdata, "nvm"))
        if os.path.isdir(nvm_home):
            try:
                for version in os.listdir(nvm_home):
                    if version.startswith(".") or not version.startswith("v"):
                        continue
                    candidate = os.path.join(nvm_home, version, "claude.cmd")
                    if os.path.isfile(candidate):
                        return candidate
            except OSError:
                pass

        # volta: search in tools/image/node directory
        volta_home = os.environ.get("VOLTA_HOME", os.path.join(localappdata, "Volta"))
        volta_node_dir = os.path.join(volta_home, "tools", "image", "node")
        result = _search_node_version_dirs(volta_node_dir, "", "claude.cmd")
        if result:
            return result

    # macOS/Linux: try common npm global locations and Node version managers
    else:
        candidates = [
            # Standard system paths
            "/usr/local/bin/claude",
            "/usr/bin/claude",
            # Homebrew paths (macOS)
            "/opt/homebrew/bin/claude",  # Apple Silicon
            # pnpm global path
            os.path.join(home, ".local", "share", "pnpm", "claude"),
        ]

        # Check environment variable hints for pnpm
        pnpm_home = os.environ.get("PNPM_HOME", "")
        if pnpm_home:
            candidates.append(os.path.join(pnpm_home, "claude"))

        # volta shim (takes priority as it's a shim that handles version switching)
        volta_home = os.environ.get("VOLTA_HOME", os.path.join(home, ".volta"))
        candidates.append(os.path.join(volta_home, "bin", "claude"))

        # asdf shim
        asdf_dir = os.environ.get("ASDF_DATA_DIR", os.path.join(home, ".asdf"))
        candidates.append(os.path.join(asdf_dir, "shims", "claude"))

        for candidate in candidates:
            if os.path.isfile(candidate):
                return candidate

        # nvm: search in versions/node directory
        nvm_dir = os.environ.get("NVM_DIR", os.path.join(home, ".nvm"))
        result = _search_node_version_dirs(
            os.path.join(nvm_dir, "versions", "node"), "bin", "claude"
        )
        if result:
            return result

        # fnm: search in node-versions directory
        fnm_dir = os.environ.get("FNM_DIR", os.path.join(home, ".fnm"))
        result = _search_node_version_dirs(
            os.path.join(fnm_dir, "node-versions"), "installation/bin", "claude"
        )
        if result:
            return result

        # n: search in n/versions/node directory
        n_prefix = os.environ.get("N_PREFIX", "/usr/local")
        result = _search_node_version_dirs(
            os.path.join(n_prefix, "n", "versions", "node"), "bin", "claude"
        )
        if result:
            return result

    return None


def get_windows_subprocess_kwargs(detach: bool = False) -> dict:
    """Get Windows-specific subprocess kwargs to hide console window.

    On Windows, subprocess calls to .CMD files or console applications
    can flash a console window. This function returns kwargs that prevent
    the window from appearing.

    Args:
        detach: If True, also detach process from parent (for daemons/background tasks)

    Returns:
        dict with creationflags and startupinfo for subprocess calls.
        Empty dict on non-Windows platforms.

    Example:
        subprocess.run(cmd, **get_windows_subprocess_kwargs())
        subprocess.Popen(cmd, **get_windows_subprocess_kwargs(detach=True))
    """
    if platform.system() != "Windows":
        return {}

    import subprocess

    CREATE_NO_WINDOW = 0x08000000
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    kwargs: dict = {}

    if detach:
        # CREATE_NO_WINDOW and DETACHED_PROCESS are mutually exclusive in Win32
        # CreateProcess; combine CREATE_NO_WINDOW with CREATE_NEW_PROCESS_GROUP
        # for background windowless daemons.
        kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["creationflags"] = CREATE_NO_WINDOW

    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE
    kwargs["startupinfo"] = startupinfo

    return kwargs
