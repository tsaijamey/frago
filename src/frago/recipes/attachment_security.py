"""Controlled attachment security policy & safe directory zip packer.

Single source of truth for:
1. Path normalization, control-character / SBPL-injection rejection, symlink &
   special-file (FIFO/socket/device) checks.
2. Hard sensitive-file outbound blacklist (Frago secrets/config/profiles/sessions,
   personal/cloud credentials, CLI agent homes, cross-directory credential
   filenames, OS sensitive trees), evaluated case-insensitively on both the
   normalized input path and its fully resolved realpath.
3. Safe directory zip packing (no symlink following, per-member blacklist check,
   file-count / uncompressed-size / archive-size / depth caps, 0700 isolated
   staging directory under ``~/.frago/tmp/outbox-staging/``, reliable cleanup).
"""

from __future__ import annotations

import contextlib
import fnmatch
import logging
import os
import re
import shutil
import stat
import time
import unicodedata
import uuid
import zipfile
from pathlib import Path

logger = logging.getLogger(__name__)

# Hard limits for safe directory attachment packing (SEC-B03).
MAX_DIR_FILES = 2000
MAX_DIR_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MiB
MAX_DIR_ZIP_BYTES = 30 * 1024 * 1024  # 30 MiB (Feishu file limit)
MAX_DIR_DEPTH = 16

# Cross-directory sensitive filename / extension rules (casefolded).
_ENV_ALLOWLIST = frozenset({".env.example", ".env.sample", ".env.template"})
_SENSITIVE_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx", ".jks", ".kdbx"})
_SENSITIVE_EXACT_NAMES = frozenset({
    "credentials.json",
    "secrets.yaml",
    "secrets.yml",
    "secrets.json",
    ".htpasswd",
})
_SENSITIVE_GLOB_PATTERNS = (
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "id_dsa*",
    "service-account*.json",
)

# OS sensitive roots (casefolded POSIX strings).
_OS_SENSITIVE_ROOTS = (
    "/etc",
    "/private/etc",
    "/proc",
    "/sys",
    "/dev",
    "/var/db",
    "/private/var/db",
    "/var/run",
    "/private/var/run",
)

# Relative sensitive directories/files under the user's home directory.
_HOME_SENSITIVE_PATHS = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".docker",
    ".azure",
    ".config/gcloud",
    ".config/gh",
    ".claude",
    ".codex",
    ".opencode",
    ".gemini",
    "Library/Keychains",
    "Library/Cookies",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Microsoft Edge",
    "Library/Application Support/Firefox",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    ".bash_history",
    ".zsh_history",
)

# Relative sensitive files/directories directly under ~/.frago.
_FRAGO_SENSITIVE_SUBPATHS = (
    "profiles.json",
    "recipes.local.json",
    "config.json",
    "identity.json",
    "certs",
    "profiles",
    "sessions",
    "outbox",
)


class AttachmentSecurityError(ValueError):
    """Raised when an attachment path violates sandbox/outbound security rules."""

    def __init__(self, reason: str, *, path: str = "", code: str = "SENSITIVE_PATH_BLOCKED") -> None:
        self.reason = reason
        self.path = path
        self.code = code
        super().__init__(reason)


def has_unsafe_path_chars(raw: str) -> bool:
    """Reject NUL, CR/LF, and any ASCII control characters (prevents SBPL injection)."""
    for ch in raw:
        o = ord(ch)
        if o < 0x20 or o == 0x7F:
            return True
    return False


def _norm_key(path_str: str) -> str:
    """Unicode NFC + casefolded normalized POSIX string without trailing slash."""
    nfc = unicodedata.normalize("NFC", path_str)
    folded = nfc.casefold()
    if folded != "/" and folded.endswith("/"):
        folded = folded.rstrip("/")
    return folded


def _is_same_or_under(target_key: str, root_key: str) -> bool:
    return target_key == root_key or target_key.startswith(root_key + "/")


def _candidate_homes(home: Path | None = None) -> list[Path]:
    """Return deduplicated home spellings (logical + resolved) for blacklist matching."""
    base = home if home is not None else Path.home()
    out: list[Path] = []
    for p in (base,):
        if p not in out:
            out.append(p)
        with contextlib.suppress(OSError):
            rp = p.resolve()
            if rp not in out:
                out.append(rp)
    return out


def _blacklist_reason_for_normalized_path(norm_path: str, homes: list[Path]) -> str | None:
    """Return a human-readable block reason if ``norm_path`` hits any blacklist rule."""
    key = _norm_key(norm_path)

    # 1. Root directory itself.
    if key == "/":
        return "根目录不允许作为外部附件放行"

    # 2. OS sensitive directories.
    for os_root in _OS_SENSITIVE_ROOTS:
        if _is_same_or_under(key, os_root):
            return f"路径命中系统敏感目录黑名单 ({os_root})，禁止作为外部附件放行"

    # 3. Cross-directory sensitive filename & extension rules.
    basename = _norm_key(os.path.basename(norm_path))
    if basename:
        if (basename == ".env" or basename.startswith(".env.")) and basename not in _ENV_ALLOWLIST:
            return f"文件名 {os.path.basename(norm_path)!r} 命中敏感环境配置文件黑名单，禁止作为外部附件放行"
        if basename in _SENSITIVE_EXACT_NAMES:
            return f"文件名 {os.path.basename(norm_path)!r} 命中敏感凭据文件名黑名单，禁止作为外部附件放行"
        for suffix in _SENSITIVE_SUFFIXES:
            if basename.endswith(suffix):
                return f"文件后缀 {suffix!r} 命中私钥/证书黑名单，禁止作为外部附件放行"
        for pat in _SENSITIVE_GLOB_PATTERNS:
            if fnmatch.fnmatch(basename, pat):
                return f"文件名 {os.path.basename(norm_path)!r} 命中敏感密钥/凭据模式 ({pat})，禁止作为外部附件放行"

    # 4. Home-relative sensitive zones & Frago platform sensitive zones.
    for h in homes:
        home_key = _norm_key(str(h))
        if key == home_key:
            return "用户主目录本身不允许作为外部附件放行"

        for rel in _HOME_SENSITIVE_PATHS:
            sens_key = _norm_key(str(h / rel))
            if _is_same_or_under(key, sens_key):
                return f"路径命中敏感安全黑名单 (~/{rel})，禁止作为外部附件放行"

        frago_root = _norm_key(str(h / ".frago"))
        if key == frago_root:
            return "路径命中敏感安全黑名单 (~/.frago)，禁止作为外部附件放行"
        if key.startswith(frago_root + "/"):
            rel_inside = key[len(frago_root) + 1 :]
            top_seg = rel_inside.split("/", 1)[0]

            # ~/.frago/secrets*, ~/.frago/auth*, ~/.frago/*token*
            if top_seg.startswith("secrets") or top_seg.startswith("auth") or "token" in top_seg:
                return f"路径命中平台凭据黑名单 (~/.frago/{top_seg})，禁止作为外部附件放行"

            for sub in _FRAGO_SENSITIVE_SUBPATHS:
                sub_key = _norm_key(str(h / ".frago" / sub))
                if _is_same_or_under(key, sub_key):
                    return f"路径命中平台敏感区黑名单 (~/.frago/{sub})，禁止作为外部附件放行"

            # ~/.frago/recipe-data/*/grants.json
            parts = rel_inside.split("/")
            if len(parts) >= 3 and parts[0] == "recipe-data" and parts[-1] == "grants.json":
                return "路径命中平台命令放行审计账本黑名单 (~/.frago/recipe-data/*/grants.json)，禁止作为外部附件放行"

    return None


def check_sensitive_path(path: str | Path, *, home: Path | None = None) -> None:
    """Validate that ``path`` does not hit the outbound sensitive-file blacklist.

    Checks both the normalized lexical path (after ``~`` expansion and ``..``
    collapse, before following symlinks) and, if resolvable, its ``realpath``.
    Raises :class:`AttachmentSecurityError` on any violation.
    """
    raw = str(path)
    if not raw or not raw.strip():
        raise AttachmentSecurityError("路径不能为空", path=raw, code="INVALID_PATH")
    if has_unsafe_path_chars(raw):
        raise AttachmentSecurityError(
            "路径包含非法控制字符或换行符，已前置拒绝",
            path=raw,
            code="UNSAFE_PATH_CHARS",
        )

    homes = _candidate_homes(home)
    expanded = os.path.expanduser(raw)
    lexical = os.path.normpath(os.path.abspath(expanded))
    reason = _blacklist_reason_for_normalized_path(lexical, homes)
    if reason is not None:
        raise AttachmentSecurityError(reason, path=raw, code="SENSITIVE_PATH_BLOCKED")

    with contextlib.suppress(OSError):
        real = os.path.realpath(expanded)
        if has_unsafe_path_chars(real):
            raise AttachmentSecurityError(
                "解析后的真实路径包含非法控制字符，已前置拒绝",
                path=raw,
                code="UNSAFE_PATH_CHARS",
            )
        real_reason = _blacklist_reason_for_normalized_path(real, homes)
        if real_reason is not None:
            raise AttachmentSecurityError(real_reason, path=raw, code="SENSITIVE_PATH_BLOCKED")


def validate_controlled_file_path(
    raw_path: str | Path,
    *,
    home: Path | None = None,
    allow_dir: bool = False,
    reject_hardlinks: bool = True,
) -> Path:
    """Validate a candidate attachment / declarative ``read_file`` path.

    Returns the fully resolved canonical realpath :class:`Path` on success.
    Raises :class:`AttachmentSecurityError` on:
    - empty / control-char / SBPL-injection paths
    - missing paths or dangling symlinks
    - non-regular files (FIFO, socket, char/block device) or directories when
      ``allow_dir=False``
    - multi-hardlink regular files (``st_nlink > 1``) when ``reject_hardlinks=True``
    - any sensitive blacklist match on either lexical path or resolved realpath
    """
    raw = str(raw_path or "")
    if not raw or not raw.strip():
        raise AttachmentSecurityError("附件路径不能为空", path=raw, code="INVALID_PATH")
    if has_unsafe_path_chars(raw):
        raise AttachmentSecurityError(
            "路径包含非法控制字符或换行符，禁止放行",
            path=raw,
            code="UNSAFE_PATH_CHARS",
        )

    # First check lexical path (catches symlinks placed inside sensitive dirs and
    # explicit sensitive paths even if target is missing).
    check_sensitive_path(raw, home=home)

    expanded = Path(os.path.expanduser(raw))
    if not expanded.is_absolute():
        expanded = Path(os.path.abspath(str(expanded)))

    # Detect dangling symlink explicitly before exists().
    try:
        lst = os.lstat(expanded)
    except FileNotFoundError as exc:
        raise AttachmentSecurityError(
            f"文件不存在：{raw}", path=raw, code="NOT_FOUND"
        ) from exc
    except OSError as exc:
        raise AttachmentSecurityError(
            f"无法访问路径：{raw} ({exc})", path=raw, code="ACCESS_ERROR"
        ) from exc

    if stat.S_ISLNK(lst.st_mode) and not expanded.exists():
        raise AttachmentSecurityError(
            f"路径为悬空软链接，禁止放行：{raw}", path=raw, code="DANGLING_SYMLINK"
        )

    real_str = os.path.realpath(str(expanded))
    if has_unsafe_path_chars(real_str):
        raise AttachmentSecurityError(
            "解析后的真实路径包含非法控制字符，禁止放行",
            path=raw,
            code="UNSAFE_PATH_CHARS",
        )

    # Check resolved realpath against sensitive blacklist (blocks symlink escape
    # & parent-dir symlink escape).
    check_sensitive_path(real_str, home=home)

    real_path = Path(real_str)
    try:
        st = os.lstat(real_path)
    except OSError as exc:
        raise AttachmentSecurityError(
            f"无法读取解析后真实路径：{real_str} ({exc})",
            path=raw,
            code="ACCESS_ERROR",
        ) from exc

    mode = st.st_mode
    if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
        raise AttachmentSecurityError(
            f"路径为非常规特殊文件（管道/套接字/设备），禁止放行：{raw}",
            path=raw,
            code="SPECIAL_FILE_BLOCKED",
        )

    if stat.S_ISDIR(mode):
        if not allow_dir:
            raise AttachmentSecurityError(
                f"单文件放行接口不允许放行目录：{raw}",
                path=raw,
                code="DIRECTORY_NOT_ALLOWED",
            )
        return real_path

    if not stat.S_ISREG(mode):
        raise AttachmentSecurityError(
            f"路径不是常规文件，禁止放行：{raw}",
            path=raw,
            code="NON_REGULAR_FILE",
        )

    if reject_hardlinks and st.st_nlink > 1:
        raise AttachmentSecurityError(
            f"检测到多硬链接文件（st_nlink={st.st_nlink}），为防硬链接篡改/绕过已拒绝放行：{raw}",
            path=raw,
            code="HARDLINK_BLOCKED",
        )

    return real_path


def outbox_staging_root() -> Path:
    """Isolated staging root for directory attachment zip archives (mode 0700)."""
    override = (os.environ.get("FRAGO_OUTBOX_STAGING_DIR") or "").strip()
    base = Path(override).expanduser() if override else (Path.home() / ".frago" / "tmp" / "outbox-staging")
    base.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(base, 0o700)
    return base


def _safe_archive_stem(name: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f/\\]+", "_", (name or "").strip())
    cleaned = cleaned.strip(". ")
    return cleaned or "archive"


def cleanup_orphan_staging_dirs(max_age_seconds: float = 3600.0) -> int:
    """Remove leftover outbox staging directories older than ``max_age_seconds``."""
    root = outbox_staging_root()
    now = time.time()
    removed = 0
    with contextlib.suppress(OSError):
        for child in root.iterdir():
            if not child.is_dir():
                continue
            try:
                age = now - child.stat().st_mtime
            except OSError:
                continue
            if age >= max_age_seconds:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
    return removed


def pack_directory_safely(
    dir_path: str | Path,
    *,
    home: Path | None = None,
    staging_root: Path | None = None,
    max_files: int = MAX_DIR_FILES,
    max_uncompressed_bytes: int = MAX_DIR_UNCOMPRESSED_BYTES,
    max_zip_bytes: int = MAX_DIR_ZIP_BYTES,
    max_depth: int = MAX_DIR_DEPTH,
) -> tuple[Path, Path]:
    """Pack a directory into a zip inside an isolated 0700 staging directory.

    Enforces:
    - Top-level directory validated against sensitive blacklist (never ``/`` or ``~``).
    - ``lstat`` inspection without following symlinks: rejects ANY symlink or
      special file (FIFO/socket/device) inside the directory.
    - Every regular file checked against the full sensitive blacklist (e.g.
      nested ``.env`` or ``id_ed25519`` aborts the whole pack with an explicit
      error naming the offending member).
    - Hard limits on file count, uncompressed bytes, compressed zip bytes, and
      nesting depth.
    - Opens each regular file with ``O_NOFOLLOW`` when available to close TOCTOU.
    - Cleans up the staging directory automatically if packing fails.

    Returns ``(staging_dir, zip_path)`` — caller MUST remove ``staging_dir`` in
    a ``finally`` block after delivery finishes.
    """
    real_dir = validate_controlled_file_path(dir_path, home=home, allow_dir=True)
    if not real_dir.is_dir():
        raise AttachmentSecurityError(
            f"目录附件路径不是目录：{dir_path}",
            path=str(dir_path),
            code="NOT_A_DIRECTORY",
        )

    root = staging_root if staging_root is not None else outbox_staging_root()
    root.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(root, 0o700)

    run_staging = root / f"dir-{uuid.uuid4().hex[:12]}"
    run_staging.mkdir(mode=0o700, parents=True, exist_ok=False)
    with contextlib.suppress(OSError):
        os.chmod(run_staging, 0o700)

    zip_name = f"{_safe_archive_stem(real_dir.name)}.zip"
    zip_path = (run_staging / zip_name).resolve()

    file_count = 0
    total_uncompressed = 0
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_flags = os.O_RDONLY | o_nofollow

    try:
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            stack: list[tuple[Path, int]] = [(real_dir, 0)]
            while stack:
                current_dir, depth = stack.pop()
                if depth > max_depth:
                    raise AttachmentSecurityError(
                        f"目录嵌套深度超过上限（>{max_depth} 层），已拒绝打包：{dir_path}",
                        path=str(current_dir),
                        code="DIR_DEPTH_EXCEEDED",
                    )

                with os.scandir(current_dir) as entries:
                    sorted_entries = sorted(entries, key=lambda e: e.name)

                for entry in sorted_entries:
                    entry_path = Path(entry.path)
                    rel_display = str(entry_path.relative_to(real_dir))
                    if has_unsafe_path_chars(entry.name):
                        raise AttachmentSecurityError(
                            f"目录内存在含非法控制字符的文件名，已中止打包：{rel_display}",
                            path=str(entry_path),
                            code="UNSAFE_PATH_CHARS",
                        )

                    try:
                        st = os.lstat(entry_path)
                    except OSError as exc:
                        raise AttachmentSecurityError(
                            f"无法读取目录成员状态：{rel_display} ({exc})",
                            path=str(entry_path),
                            code="ACCESS_ERROR",
                        ) from exc

                    mode = st.st_mode
                    if stat.S_ISLNK(mode):
                        raise AttachmentSecurityError(
                            f"目录打包禁止包含符号链接，已拦截：{rel_display}",
                            path=str(entry_path),
                            code="SYMLINK_IN_DIR_BLOCKED",
                        )

                    if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
                        raise AttachmentSecurityError(
                            f"目录内包含非常规特殊文件（管道/套接字/设备），已快速中止打包：{rel_display}",
                            path=str(entry_path),
                            code="SPECIAL_FILE_BLOCKED",
                        )

                    if stat.S_ISDIR(mode):
                        check_sensitive_path(entry_path, home=home)
                        if depth + 1 > max_depth:
                            raise AttachmentSecurityError(
                                f"目录嵌套深度超过上限（>{max_depth} 层），已拒绝打包：{rel_display}",
                                path=str(entry_path),
                                code="DIR_DEPTH_EXCEEDED",
                            )
                        stack.append((entry_path, depth + 1))
                        continue

                    if not stat.S_ISREG(mode):
                        raise AttachmentSecurityError(
                            f"目录内包含非普通文件，已中止打包：{rel_display}",
                            path=str(entry_path),
                            code="NON_REGULAR_FILE",
                        )

                    if st.st_nlink > 1:
                        raise AttachmentSecurityError(
                            f"目录内包含多硬链接文件（st_nlink={st.st_nlink}），已中止打包：{rel_display}",
                            path=str(entry_path),
                            code="HARDLINK_BLOCKED",
                        )

                    # Sensitive blacklist check on every member.
                    try:
                        check_sensitive_path(entry_path, home=home)
                    except AttachmentSecurityError as exc:
                        raise AttachmentSecurityError(
                            f"目录内违规敏感文件导致打包中止（{rel_display}）：{exc.reason}",
                            path=str(entry_path),
                            code=exc.code,
                        ) from exc

                    file_count += 1
                    if file_count > max_files:
                        raise AttachmentSecurityError(
                            f"目录文件数超过上限（>{max_files} 个），已中止打包：{dir_path}",
                            path=str(dir_path),
                            code="DIR_FILE_COUNT_EXCEEDED",
                        )

                    total_uncompressed += st.st_size
                    if total_uncompressed > max_uncompressed_bytes:
                        raise AttachmentSecurityError(
                            f"目录未压缩总大小超过上限（>{max_uncompressed_bytes // (1024 * 1024)} MB），已中止打包：{dir_path}",
                            path=str(dir_path),
                            code="DIR_SIZE_EXCEEDED",
                        )

                    # Stream file content using O_NOFOLLOW to close TOCTOU window.
                    fd = os.open(str(entry_path), o_flags)
                    try:
                        fst = os.fstat(fd)
                        if not stat.S_ISREG(fst.st_mode):
                            raise AttachmentSecurityError(
                                f"打开时检测到非普通文件，已中止打包：{rel_display}",
                                path=str(entry_path),
                                code="SPECIAL_FILE_BLOCKED",
                            )
                        arcname = rel_display.replace(os.sep, "/")
                        zinfo = zipfile.ZipInfo(arcname)
                        zinfo.compress_type = zipfile.ZIP_DEFLATED
                        with os.fdopen(fd, "rb") as src_fh:
                            fd = -1  # owned by src_fh now
                            with zf.open(zinfo, "w") as dst_fh:
                                while True:
                                    chunk = src_fh.read(65536)
                                    if not chunk:
                                        break
                                    dst_fh.write(chunk)
                    finally:
                        if fd >= 0:
                            with contextlib.suppress(OSError):
                                os.close(fd)

                    # Periodic compressed size guard to prevent disk exhaustion.
                    if zip_path.exists() and zip_path.stat().st_size > max_zip_bytes:
                        raise AttachmentSecurityError(
                            f"压缩产物大小超过上限（>{max_zip_bytes // (1024 * 1024)} MB），已中止打包：{dir_path}",
                            path=str(dir_path),
                            code="DIR_ZIP_SIZE_EXCEEDED",
                        )

        if zip_path.exists() and zip_path.stat().st_size > max_zip_bytes:
            raise AttachmentSecurityError(
                f"压缩产物大小超过上限（>{max_zip_bytes // (1024 * 1024)} MB），已中止打包：{dir_path}",
                path=str(dir_path),
                code="DIR_ZIP_SIZE_EXCEEDED",
            )
    except Exception:
        shutil.rmtree(run_staging, ignore_errors=True)
        raise

    return run_staging.resolve(), zip_path
