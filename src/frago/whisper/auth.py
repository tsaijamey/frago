"""GitHub Gist credential discovery and diagnostics for zero-prior users (C-6).

Credential discovery order (strictly locked):
1. Environment variable ``FRAGO_GIST_TOKEN``
2. Runtime ``gh auth token`` invocation (NEVER copied onto disk)
3. Local token file ``~/.frago/whisper/github_token`` (``chmod 0o600``)
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from frago.whisper.exceptions import WhisperAuthRequiredError

if TYPE_CHECKING:
    from frago.whisper.gist_client import GistClient

_DEFAULT_WHISPER_DIR = Path.home() / ".frago" / "whisper"
TOKEN_PATH = _DEFAULT_WHISPER_DIR / "github_token"
_DEFAULT_TOKEN_PATH = TOKEN_PATH

ENV_GIST_TOKEN = "FRAGO_GIST_TOKEN"

THREE_STEP_AUTH_GUIDE = (
    "尚未配置 GitHub Gist 访问凭证，按以下 3 步即可开始：\n"
    "  1. 【推荐】安装并登录 GitHub CLI：运行 `gh auth login`（自动授予 gist 权限，免粘贴令牌）\n"
    "  2. 或在 GitHub → Settings → Developer settings → Personal access tokens (classic) "
    "生成一个「仅勾选 gist」的 Classic 令牌（不要用 Fine-grained PAT，它无法在他人私密 Gist 下发表握手评论）\n"
    "  3. 通过管道安全写入本机（不留命令历史）：`printf '%s' '<你的令牌>' | frago whisper auth set --stdin`"
)

FINE_GRAINED_PAT_WARNING = (
    "检测到当前使用的是 GitHub Fine-grained PAT（github_pat_ 前缀）。"
    "GitHub 平台限制 Fine-grained PAT 无法跨账号访问或评论对方的私密 Gist，建交将会失败；"
    "请改用 `gh auth login` 登录，或生成仅勾选 `gist` 权限的 Classic PAT（ghp_ 前缀）。"
)


def resolve_whisper_dir() -> Path:
    """Resolve `~/.frago/whisper` honoring `FRAGO_WHISPER_DIR` and `FRAGO_HOME`."""
    raw_whisper = (os.environ.get("FRAGO_WHISPER_DIR") or "").strip()
    if raw_whisper:
        return Path(raw_whisper).expanduser()
    raw_home = (os.environ.get("FRAGO_HOME") or "").strip()
    if raw_home:
        return Path(raw_home).expanduser() / "whisper"
    return _DEFAULT_WHISPER_DIR


def resolve_token_path() -> Path:
    """Resolve token file path, honoring test monkeypatches on `TOKEN_PATH`."""
    if TOKEN_PATH != _DEFAULT_TOKEN_PATH:
        return TOKEN_PATH
    return resolve_whisper_dir() / "github_token"


def classify_token_type(token: str) -> str:
    """Classify GitHub token prefix without exposing the token value."""
    s = token.strip()
    if s.startswith("github_pat_"):
        return "fine_grained_pat"
    if s.startswith("ghp_"):
        return "classic_pat"
    if s.startswith(("gho_", "ghu_", "ghs_")):
        return "oauth"
    return "unknown"


@dataclass(frozen=True)
class TokenResolution:
    """Resolved GitHub token and provenance; `__repr__` strictly masks the secret."""

    token: str
    source: str
    token_type: str

    def __repr__(self) -> str:
        return f"TokenResolution(source={self.source!r}, token_type={self.token_type!r}, token='***')"


def _read_gh_cli_token() -> str | None:
    """Read token dynamically via `gh auth token`; never writes to disk."""
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    val = proc.stdout.strip()
    return val or None


def _read_local_token_file() -> str | None:
    path = resolve_token_path()
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return raw or None


def resolve_token(*, allow_gh_cli: bool = True) -> TokenResolution:
    """Discover GitHub Gist token in strict priority order, or raise 3-step Chinese guidance."""
    env_token = (os.environ.get(ENV_GIST_TOKEN) or "").strip()
    if env_token:
        return TokenResolution(
            token=env_token,
            source="env:FRAGO_GIST_TOKEN",
            token_type=classify_token_type(env_token),
        )

    if allow_gh_cli:
        gh_token = _read_gh_cli_token()
        if gh_token:
            return TokenResolution(
                token=gh_token,
                source="gh_cli",
                token_type=classify_token_type(gh_token),
            )

    file_token = _read_local_token_file()
    if file_token:
        return TokenResolution(
            token=file_token,
            source="file",
            token_type=classify_token_type(file_token),
        )

    raise WhisperAuthRequiredError(THREE_STEP_AUTH_GUIDE)


def set_token(token: str) -> Path:
    """Persist a GitHub token atomically to `~/.frago/whisper/github_token` with mode 0600."""
    cleaned = token.strip()
    if not cleaned:
        raise WhisperAuthRequiredError("令牌不能为空。")
    path = resolve_token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(cleaned + "\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
    return path


def clear_token() -> dict[str, Any]:
    """Remove `~/.frago/whisper/github_token` if present."""
    path = resolve_token_path()
    removed = False
    if path.exists():
        path.unlink()
        removed = True
    still_env = bool((os.environ.get(ENV_GIST_TOKEN) or "").strip())
    return {
        "cleared_local_file": removed,
        "token_path": str(path),
        "env_still_active": still_env,
    }


def auth_status(*, allow_gh_cli: bool = True) -> dict[str, Any]:
    """Return offline credential status without exposing any secret token string."""
    has_env = bool((os.environ.get(ENV_GIST_TOKEN) or "").strip())
    has_file = bool(_read_local_token_file())
    try:
        resolved = resolve_token(allow_gh_cli=allow_gh_cli)
    except WhisperAuthRequiredError:
        return {
            "configured": False,
            "source": None,
            "token_type": None,
            "has_env": has_env,
            "has_file": has_file,
            "fine_grained_warning": None,
            "guidance": THREE_STEP_AUTH_GUIDE,
        }
    fg_warn = FINE_GRAINED_PAT_WARNING if resolved.token_type == "fine_grained_pat" else None
    return {
        "configured": True,
        "source": resolved.source,
        "token_type": resolved.token_type,
        "has_env": has_env,
        "has_file": has_file,
        "fine_grained_warning": fg_warn,
        "guidance": None,
    }


def check_auth(
    *,
    client: GistClient | None = None,
    allow_gh_cli: bool = True,
) -> dict[str, Any]:
    """Verify live GitHub token usability, `gist` scope, and Fine-grained PAT restrictions."""
    from frago.whisper.gist_client import GistClient as _GistClient

    resolved = resolve_token(allow_gh_cli=allow_gh_cli)
    active_client = client or _GistClient(token=resolved.token)
    viewer = active_client.get_viewer()

    warnings: list[str] = []
    if resolved.token_type == "fine_grained_pat":
        warnings.append(FINE_GRAINED_PAT_WARNING)

    scopes = list(viewer.oauth_scopes)
    has_gist_scope: bool | None
    if resolved.token_type == "fine_grained_pat":
        has_gist_scope = None
    elif viewer.oauth_scopes_header_present:
        has_gist_scope = "gist" in scopes
        if not has_gist_scope:
            warnings.append(
                "当前令牌缺少 `gist` 权限范围（X-OAuth-Scopes 未包含 gist）。"
                "请在 GitHub 重新生成仅勾选 `gist` 权限的 Classic PAT，或运行 `gh auth refresh -s gist`。"
            )
    else:
        has_gist_scope = True if resolved.source == "gh_cli" else None

    return {
        "ok": resolved.token_type != "fine_grained_pat" and (has_gist_scope is not False),
        "login": viewer.login,
        "user_id": viewer.user_id,
        "source": resolved.source,
        "token_type": resolved.token_type,
        "scopes": scopes,
        "has_gist_scope": has_gist_scope,
        "fine_grained_warning": FINE_GRAINED_PAT_WARNING
        if resolved.token_type == "fine_grained_pat"
        else None,
        "warnings": warnings,
    }
