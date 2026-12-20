"""Shared filesystem path safety policy for Frago server routes.

Single source of truth reused by both:
- ``routes/workbench.py`` (session-scoped file preview & edit sandbox)
- ``routes/workspace.py`` (``GET/POST /api/file`` and ``GET /api/file/view``)

Keeping sensitive-path classification in one module prevents the two routes
from maintaining diverging deny-lists.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

SENSITIVE_DIR_NAMES = frozenset({".ssh", ".gnupg", ".aws", ".kube", ".docker"})

SENSITIVE_FILENAMES = frozenset(
    {
        ".env",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "authorized_keys",
        "known_hosts",
        "credentials",
        "secrets.json",
        "auth.json",
    }
)

SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks")

_SHELL_STARTUP_FILENAMES = frozenset(
    {
        ".bashrc",
        ".bash_profile",
        ".bash_login",
        ".bash_logout",
        ".profile",
        ".zshrc",
        ".zprofile",
        ".zshenv",
        ".zlogin",
        ".zlogout",
        ".cshrc",
        ".tcshrc",
        ".kshrc",
        ".shrc",
        ".login",
        ".gitconfig",
    }
)

# Relative subtrees under the user's home directory that grant persistence or
# shell/git command execution if overwritten.
_HOME_PERSISTENCE_SUBDIRS: tuple[tuple[str, ...], ...] = (
    (".config", "fish"),
    (".config", "autostart"),
    (".config", "systemd", "user"),
    (".config", "git"),
    ("library", "launchagents"),
    ("library", "launchdaemons"),
    ("documents", "powershell"),
    ("documents", "windowspowershell"),
    (
        "appdata",
        "roaming",
        "microsoft",
        "windows",
        "start menu",
        "programs",
        "startup",
    ),
)

_POSIX_SYSTEM_ROOTS = (
    Path("/etc"),
    Path("/private/etc"),
    Path("/usr"),
    Path("/bin"),
    Path("/sbin"),
    Path("/System"),
    Path("/Library"),
    Path("/boot"),
    Path("/lib"),
    Path("/lib64"),
    Path("/proc"),
    Path("/sys"),
    Path("/dev"),
)

_WINDOWS_SYSTEM_PREFIXES = (
    "c:\\windows",
    "c:\\program files",
    "c:\\program files (x86)",
    "c:\\programdata",
)

_FRAGO_CORE_SECRET_FILENAMES = frozenset(
    {
        "server-token",
        "users.json",
        "users.json.lock",
    }
)


def frago_home_root() -> Path:
    """Resolve the active ``FRAGO_HOME`` directory (default ``~/.frago``)."""
    raw = os.environ.get("FRAGO_HOME")
    base = Path(os.path.expanduser(raw)) if raw else (Path.home() / ".frago")
    return base.resolve()


def frago_data_root() -> Path:
    """Resolve ``FRAGO_HOME/data``."""
    return (frago_home_root() / "data").resolve()


def is_internal_frago_non_data_path(target: Path) -> bool:
    """Return True if ``target`` falls inside ``FRAGO_HOME`` outside ``data/``.

    Covers ``server-token``, ``users.json``, ``config.json``, ``config.yaml``,
    ``published.json``, ``hooks/``, ``rules/``, ``bin/``, ``sessions/``,
    ``employees/``, ``dispatches/``, ``login-sessions/``, ``secrets/``, etc.
    """
    try:
        resolved = target.resolve(strict=False)
        frago_home = frago_home_root()
        if not (resolved == frago_home or resolved.is_relative_to(frago_home)):
            return False
        data_root = frago_data_root()
        return not (resolved == data_root or resolved.is_relative_to(data_root))
    except OSError:
        return True


def is_frago_core_secret_path(target: Path) -> bool:
    """Return True for Frago's own server secret/auth store files.

    Used on the read side (``GET /api/file`` & ``GET /api/file/view``) so
    ordinary workspace/project previews keep working while core server secrets
    (``server-token``, ``users.json``, ``login-sessions/*``) cannot be read.
    """
    try:
        resolved = target.resolve(strict=False)
        frago_home = frago_home_root()
        if not resolved.is_relative_to(frago_home):
            return False
        rel_parts = [p.lower() for p in resolved.relative_to(frago_home).parts]
        if not rel_parts:
            return False
        if len(rel_parts) == 1 and rel_parts[0] in _FRAGO_CORE_SECRET_FILENAMES:
            return True
        if rel_parts[0] == "login-sessions":
            return True
    except OSError:
        return True
    return False


def is_sensitive_credential_path(target: Path, raw_path: str = "") -> bool:
    """Return True if ``target`` (or its unexpanded ``raw_path``) is a credential/key."""
    candidates: list[Path] = [target]
    if raw_path:
        with contextlib.suppress(OSError):
            candidates.append(Path(os.path.expanduser(raw_path)))
    for candidate in candidates:
        parts_lower = [p.lower() for p in candidate.parts]
        if any(p in SENSITIVE_DIR_NAMES for p in parts_lower):
            return True
        name_lower = candidate.name.lower()
        if (
            name_lower in SENSITIVE_FILENAMES
            or name_lower.startswith(".env.")
            or name_lower.endswith(SENSITIVE_SUFFIXES)
        ):
            return True
    resolved_str = str(target).lower()
    if resolved_str in {
        "/etc/shadow",
        "/etc/gshadow",
        "/etc/passwd",
        "/etc/sudoers",
        "/private/etc/shadow",
        "/private/etc/gshadow",
        "/private/etc/passwd",
        "/private/etc/sudoers",
    }:
        return True
    if is_frago_core_secret_path(target):
        return True
    try:
        frago_home = frago_home_root()
        if target.is_relative_to(frago_home):
            rel_parts = [p.lower() for p in target.relative_to(frago_home).parts]
            if rel_parts and (
                rel_parts[0].startswith("secret")
                or rel_parts[0].startswith("auth")
                or rel_parts[0].startswith("token")
            ):
                return True
    except OSError:
        pass
    return False


def _is_shell_or_persistence_path(target: Path) -> bool:
    """Return True if ``target`` hits shell startup files or OS autostart locations."""
    try:
        home = Path.home().resolve()
    except OSError:
        home = None

    if home is not None and target.is_relative_to(home):
        rel = [p.lower() for p in target.relative_to(home).parts]
        if len(rel) == 1 and rel[0] in _SHELL_STARTUP_FILENAMES:
            return True
        for prefix in _HOME_PERSISTENCE_SUBDIRS:
            if len(rel) >= len(prefix) and tuple(rel[: len(prefix)]) == prefix:
                return True

    # Also catch Windows Startup path even when HOME differs from UserProfile.
    lower_parts = tuple(p.lower() for p in target.parts)
    startup_marker = (
        "appdata",
        "roaming",
        "microsoft",
        "windows",
        "start menu",
        "programs",
        "startup",
    )
    marker_len = len(startup_marker)
    for i in range(len(lower_parts) - marker_len + 1):
        if lower_parts[i : i + marker_len] == startup_marker:
            return True

    return False


def _is_git_hook_or_config_path(target: Path) -> bool:
    """Return True if ``target`` is inside ``.git/hooks`` or targets ``.git/config``."""
    parts_lower = [p.lower() for p in target.parts]
    for i in range(len(parts_lower) - 1):
        if parts_lower[i] == ".git":
            nxt = parts_lower[i + 1]
            if nxt == "hooks":
                return True
            if nxt == "config" and i + 2 == len(parts_lower):
                return True
    return False


def _is_system_directory_path(target: Path) -> bool:
    """Return True if ``target`` lands inside an OS system directory."""
    for root in _POSIX_SYSTEM_ROOTS:
        if target == root or target.is_relative_to(root):
            return True
    norm_win = str(target).replace("/", "\\").lower()
    for prefix in _WINDOWS_SYSTEM_PREFIXES:
        if norm_win == prefix or norm_win.startswith(prefix + "\\"):
            return True
    return False


def file_write_roots() -> list[Path]:
    """Parse optional ``FRAGO_FILE_WRITE_ROOTS`` strict allowlist roots.

    Accepts ``os.pathsep`` (``:`` on POSIX, ``;`` on Windows) or comma-separated
    absolute directories. Empty / unset means allowlist mode is off.
    """
    raw = os.environ.get("FRAGO_FILE_WRITE_ROOTS", "").strip()
    if not raw:
        return []
    tokens: list[str] = []
    for chunk in raw.split(os.pathsep):
        for item in chunk.split(","):
            cleaned = item.strip()
            if cleaned:
                tokens.append(cleaned)
    roots: list[Path] = []
    for token in tokens:
        with contextlib.suppress(OSError):
            roots.append(Path(os.path.expanduser(token)).resolve(strict=False))
    return roots


def check_workspace_write_path(raw_path: str) -> tuple[Path, str | None]:
    """Resolve ``raw_path`` (following symlinks) and enforce Layer 3 write rules.

    Returns ``(resolved_path, deny_reason)``. ``deny_reason`` is ``None`` when
    the write is permitted; otherwise the route must reject with HTTP 403.
    """
    file_path = Path(raw_path)
    resolved = file_path.resolve(strict=False)

    roots = file_write_roots()
    if roots and not any(resolved == root or resolved.is_relative_to(root) for root in roots):
        return (
            resolved,
            f"Refused: {raw_path} resolves outside FRAGO_FILE_WRITE_ROOTS",
        )

    if is_internal_frago_non_data_path(resolved):
        return (
            resolved,
            f"Refused: {raw_path} targets internal FRAGO_HOME outside data/",
        )

    if is_sensitive_credential_path(resolved, raw_path):
        return (
            resolved,
            f"Refused: {raw_path} targets a sensitive credential or key path",
        )

    if _is_shell_or_persistence_path(resolved):
        return (
            resolved,
            f"Refused: {raw_path} targets a shell startup or system persistence path",
        )

    if _is_git_hook_or_config_path(resolved):
        return (
            resolved,
            f"Refused: {raw_path} targets a .git/hooks or .git/config path",
        )

    if _is_system_directory_path(resolved):
        return (
            resolved,
            f"Refused: {raw_path} targets a protected system directory",
        )

    return resolved, None
