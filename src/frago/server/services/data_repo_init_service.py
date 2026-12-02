"""Deterministic single-flight auto-initialization for the ~/.frago data repo.

When a running frago server sees a logged-in, online GitHub CLI (`gh`), this
service safely and idempotently prepares `~/.frago` as a private GitHub backup
repository (`{owner}/frago-working-dir`) without ever delegating first-time
repo creation to an LLM agent.

Hard safety invariants:
1. Authoritative `.gitignore` rules are written or safely merged BEFORE any
   `git init` or `git add`.
2. A deterministic pre-commit scan (credential path/filename blacklist + 50MB
   file size threshold) blocks staging/committing/creating a remote if tripped.
3. Public repos (`isPrivate == False`) and non-empty private repos are never
   pushed to or overwritten — both halt in `conflict`.
4. Existing local `.git` repos that already have an `origin` remote are never
   overwritten — they transition straight to `ready`.
5. Terminal states (`ready`, `conflict`, `needs_scope`, `error`) halt passive
   re-triggers until either the user triggers explicitly or auth identity
   changes.
"""

from __future__ import annotations

import importlib.resources
import json
import logging
import re
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from frago.server.services.data_repo_service import repo_path
from frago.server.services.github_service import DEFAULT_SYNC_REPO_NAME, GitHubService
from frago.server.services.subprocess_utils import get_gh_command, get_utf8_env, run_subprocess

logger = logging.getLogger(__name__)

# Single file threshold for pre-commit blocking (50 MB).
MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024

# Exact filenames / directory prefixes / extensions blocked unconditionally
# before any `git add` or `git commit`.
CREDENTIAL_EXACT_NAMES = frozenset(
    {
        "server-token",
        "remotes.json",
        "config.yaml",
        "users.json",
        "users.json.lock",
        "credentials.json",
    }
)
CREDENTIAL_DIR_PARTS = frozenset({"login-sessions", "certs"})
CREDENTIAL_EXTENSIONS = frozenset({".pem", ".key"})

VALID_STATES = frozenset({"idle", "initializing", "ready", "conflict", "needs_scope", "error"})
TERMINAL_STATES = frozenset({"ready", "conflict", "needs_scope", "error"})


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _git(repo: Path, *args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=get_utf8_env(),
        timeout=timeout,
        check=False,
    )


def load_gitignore_template() -> str:
    """Load the authoritative frago-home gitignore template."""
    try:
        resource = importlib.resources.files("frago.resources").joinpath(
            "frago-home-gitignore.template"
        )
        return resource.read_text(encoding="utf-8")
    except Exception:
        fallback = Path(__file__).resolve().parents[2] / "resources" / "frago-home-gitignore.template"
        return fallback.read_text(encoding="utf-8")


def ensure_gitignore(repo: Path) -> None:
    """Write or safely merge missing authoritative rules into ``repo/.gitignore``.

    Never overwrites or removes existing user rules and comments.
    """
    template = load_gitignore_template()
    gitignore_path = repo / ".gitignore"
    if not gitignore_path.exists():
        gitignore_path.write_text(template, encoding="utf-8")
        return

    existing_text = gitignore_path.read_text(encoding="utf-8")
    existing_rules = {
        line.strip()
        for line in existing_text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }

    missing_rules: list[str] = []
    seen_missing: set[str] = set()
    for raw_line in template.splitlines():
        rule = raw_line.strip()
        if not rule or rule.startswith("#"):
            continue
        if rule not in existing_rules and rule not in seen_missing:
            missing_rules.append(rule)
            seen_missing.add(rule)

    if not missing_rules:
        return

    prefix = ""
    if existing_text and not existing_text.endswith("\n"):
        prefix = "\n"
    block = "\n# Added by frago data-repo auto-init\n" + "\n".join(missing_rules) + "\n"
    gitignore_path.write_text(existing_text + prefix + block, encoding="utf-8")


def _parse_porcelain_z(output: str) -> list[tuple[str, str]]:
    """Parse ``git status --porcelain -uall -z`` into ``[(code, path), ...]``."""
    items: list[tuple[str, str]] = []
    entries = iter(output.split("\0"))
    for entry in entries:
        if not entry or len(entry) < 4:
            continue
        code, name = entry[:2], entry[3:]
        if not name:
            continue
        items.append((code, name))
        if "R" in code or "C" in code:
            # Rename/copy carries the source path as the next NUL field.
            next(entries, None)
    return items


def _credential_match_reason(rel_path: str) -> str | None:
    """Return a non-empty reason if ``rel_path`` matches the credential blacklist."""
    norm = rel_path.replace("\\", "/").lstrip("/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return None
    basename = parts[-1]
    lower_base = basename.lower()

    if lower_base in CREDENTIAL_EXACT_NAMES:
        return f"credential file blocked: {norm}"
    if any(part in CREDENTIAL_DIR_PARTS for part in parts):
        return f"credential directory blocked: {norm}"
    if lower_base == ".env" or lower_base.startswith(".env."):
        return f"env secret file blocked: {norm}"
    if any(lower_base.endswith(ext) for ext in CREDENTIAL_EXTENSIONS):
        return f"private key/certificate blocked: {norm}"
    return None


def scan_candidates_for_blocking_issues(
    repo: Path, entries: Iterable[tuple[str, str]], max_file_size: int = MAX_FILE_SIZE_BYTES
) -> list[str]:
    """Check candidate paths for credentials and oversized files (>50MB)."""
    violations: list[str] = []
    for code, rel_path in entries:
        # Deletions do not introduce file contents into git.
        if code.strip() == "D":
            continue

        cred_reason = _credential_match_reason(rel_path)
        if cred_reason:
            violations.append(cred_reason)
            continue

        full_path = repo / rel_path
        try:
            if full_path.is_file() and not full_path.is_symlink():
                size = full_path.stat().st_size
                if size > max_file_size:
                    mb = size / (1024 * 1024)
                    violations.append(f"file exceeds 50MB ({mb:.1f} MB): {rel_path}")
        except OSError:
            continue

    return violations


def _is_scope_or_sso_error(text: str) -> bool:
    lower = text.lower()
    markers = (
        "insufficient",
        "repo scope",
        "must have the repo",
        "saml",
        "sso",
        "http 403",
        "403 forbidden",
        "write access to repository not granted",
        "scope",
    )
    return any(marker in lower for marker in markers)


def _is_repo_not_found(text: str) -> bool:
    lower = text.lower()
    return (
        "could not resolve to a repository" in lower
        or "not found" in lower
        or "404" in lower
        or "does not exist" in lower
    )


def _missing_repo_scope_in_auth_status(output: str) -> bool:
    """Inspect ``gh auth status`` output for explicit ``Token scopes:`` lacking ``repo``."""
    match = re.search(r"Token scopes:\s*(.+)", output, re.IGNORECASE)
    if not match:
        return False
    scopes_line = match.group(1)
    scopes = set(re.findall(r"['\"]([^'\"]+)['\"]", scopes_line))
    if not scopes:
        return False
    return "repo" not in scopes


class DataRepoInitService:
    """Single-flight state machine for ~/.frago private repository auto-init."""

    _lock = threading.Lock()
    _state: str = "idle"
    _message: str = ""
    _error: str | None = None
    _remote_url: str | None = None
    _conflict_reason: str | None = None
    _recommended_command: str | None = None
    _updated_at: str | None = None

    _worker_thread: threading.Thread | None = None
    _last_identity: tuple[bool, bool, str | None] | None = None
    _halted_for_identity: tuple[bool, bool, str | None] | None = None
    _active_repo_path: str | None = None

    @classmethod
    def reset(cls) -> None:
        """Reset state machine (for unit tests)."""
        thread: threading.Thread | None = None
        with cls._lock:
            thread = cls._worker_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5)
        with cls._lock:
            cls._state = "idle"
            cls._message = ""
            cls._error = None
            cls._remote_url = None
            cls._conflict_reason = None
            cls._recommended_command = None
            cls._updated_at = None
            cls._worker_thread = None
            cls._last_identity = None
            cls._halted_for_identity = None
            cls._active_repo_path = None

    @classmethod
    def wait_for_idle(cls, timeout: float = 5.0) -> None:
        """Wait for any running background worker thread (for unit tests)."""
        with cls._lock:
            thread = cls._worker_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    @classmethod
    def _snapshot_locked(cls) -> dict[str, Any]:
        return {
            "state": cls._state,
            "message": cls._message,
            "error": cls._error,
            "remote_url": cls._remote_url,
            "conflict_reason": cls._conflict_reason,
            "recommended_command": cls._recommended_command,
            "updated_at": cls._updated_at,
        }

    @classmethod
    def _set_state_locked(
        cls,
        state: str,
        *,
        message: str = "",
        error: str | None = None,
        remote_url: str | None = None,
        conflict_reason: str | None = None,
        recommended_command: str | None = None,
        halted_for: tuple[bool, bool, str | None] | None = None,
        repo_dir: Path | None = None,
    ) -> dict[str, Any]:
        cls._state = state
        cls._message = message
        cls._error = error
        cls._remote_url = remote_url
        cls._conflict_reason = conflict_reason
        cls._recommended_command = recommended_command
        cls._updated_at = _now_iso()
        if halted_for is not None:
            cls._halted_for_identity = halted_for
        if repo_dir is not None:
            cls._active_repo_path = str(repo_dir)
        return cls._snapshot_locked()

    @classmethod
    def get_status(cls) -> dict[str, Any]:
        """Return current auto-init state payload."""
        current_repo = str(repo_path())
        with cls._lock:
            if (
                cls._active_repo_path is not None
                and cls._active_repo_path != current_repo
                and cls._state != "initializing"
            ):
                cls._set_state_locked("idle", repo_dir=Path(current_repo))
            return cls._snapshot_locked()

    @classmethod
    def mark_ready_if_configured(cls, remote_url: str | None) -> None:
        """Reflect an already-configured local repo with ``origin`` without touching it."""
        if not remote_url:
            return
        current_repo = repo_path()
        with cls._lock:
            if cls._state == "initializing":
                return
            if cls._state == "ready" and cls._active_repo_path == str(current_repo):
                return
            if cls._state == "idle" or cls._active_repo_path != str(current_repo):
                cls._set_state_locked(
                    "ready",
                    message="私有数据仓库已就绪",
                    remote_url=remote_url,
                    repo_dir=current_repo,
                )

    @staticmethod
    def _identity_of(gh_status: dict[str, Any]) -> tuple[bool, bool, str | None]:
        return (
            bool(gh_status.get("authenticated", False)),
            bool(gh_status.get("verified", False)),
            gh_status.get("username"),
        )

    @staticmethod
    def _is_gh_online_ready(gh_status: dict[str, Any]) -> bool:
        return bool(
            gh_status.get("installed")
            and gh_status.get("authenticated")
            and gh_status.get("verified")
        )

    @classmethod
    def maybe_start_async(cls, gh_status: dict[str, Any]) -> dict[str, Any]:
        """Passively start background initialization when gh is online and unconfigured.

        Halts cleanly after reaching any terminal state for the same auth identity.
        """
        repo = repo_path()
        identity = cls._identity_of(gh_status)

        with cls._lock:
            if (
                cls._active_repo_path is not None
                and cls._active_repo_path != str(repo)
                and cls._state != "initializing"
            ):
                cls._set_state_locked("idle", repo_dir=repo)
                cls._halted_for_identity = None

            if cls._last_identity != identity:
                cls._last_identity = identity
                cls._halted_for_identity = None

            if cls._state == "initializing":
                return cls._snapshot_locked()

            if not cls._is_gh_online_ready(gh_status):
                return cls._snapshot_locked()

            if cls._state in TERMINAL_STATES and cls._halted_for_identity == identity:
                return cls._snapshot_locked()

        # Check existing local origin outside lock to avoid holding lock on subprocess.
        if (repo / ".git").exists():
            remote_res = _git(repo, "remote", "get-url", "origin")
            if remote_res.returncode == 0 and remote_res.stdout.strip():
                with cls._lock:
                    return cls._set_state_locked(
                        "ready",
                        message="私有数据仓库已就绪",
                        remote_url=remote_res.stdout.strip(),
                        halted_for=identity,
                        repo_dir=repo,
                    )

        return cls._spawn_worker(gh_status, identity, repo)

    @classmethod
    def trigger(cls, force: bool = False, gh_status: dict[str, Any] | None = None) -> dict[str, Any]:
        """Explicitly trigger auto-init (e.g. from ``POST /api/data-repo/auto-init``)."""
        if gh_status is None:
            gh_status = GitHubService.check_gh_cli(force=force)

        repo = repo_path()
        identity = cls._identity_of(gh_status)

        with cls._lock:
            if (
                cls._active_repo_path is not None
                and cls._active_repo_path != str(repo)
                and cls._state != "initializing"
            ):
                cls._set_state_locked("idle", repo_dir=repo)

            if cls._state == "initializing":
                return cls._snapshot_locked()

        if (repo / ".git").exists():
            remote_res = _git(repo, "remote", "get-url", "origin")
            if remote_res.returncode == 0 and remote_res.stdout.strip():
                with cls._lock:
                    return cls._set_state_locked(
                        "ready",
                        message="私有数据仓库已就绪",
                        remote_url=remote_res.stdout.strip(),
                        halted_for=identity,
                        repo_dir=repo,
                    )

        if not cls._is_gh_online_ready(gh_status):
            with cls._lock:
                msg = (
                    "GitHub CLI 已登录但当前离线无法核验，网络恢复后再试。"
                    if gh_status.get("authenticated")
                    else "请先安装并登录 GitHub CLI。"
                )
                return cls._set_state_locked(
                    "idle",
                    message=msg,
                    repo_dir=repo,
                )

        with cls._lock:
            cls._last_identity = identity
            cls._halted_for_identity = None

        return cls._spawn_worker(gh_status, identity, repo)

    @classmethod
    def _spawn_worker(
        cls,
        gh_status: dict[str, Any],
        identity: tuple[bool, bool, str | None],
        repo: Path,
    ) -> dict[str, Any]:
        with cls._lock:
            if cls._state == "initializing":
                return cls._snapshot_locked()

            snapshot = cls._set_state_locked(
                "initializing",
                message="正在检查并初始化私有数据仓库…",
                repo_dir=repo,
            )

            def _worker() -> None:
                try:
                    cls.run_sync(gh_status, identity=identity, _from_worker=True)
                except Exception as exc:  # noqa: BLE001
                    logger.exception("Data repo auto-init worker crashed")
                    with cls._lock:
                        cls._set_state_locked(
                            "error",
                            message="自动初始化数据仓库失败",
                            error=str(exc),
                            halted_for=identity,
                            repo_dir=repo,
                        )

            thread = threading.Thread(target=_worker, name="data-repo-auto-init", daemon=True)
            cls._worker_thread = thread
            thread.start()
            return snapshot

    @classmethod
    def run_sync(
        cls,
        gh_status: dict[str, Any],
        *,
        identity: tuple[bool, bool, str | None] | None = None,
        _from_worker: bool = False,
    ) -> dict[str, Any]:
        """Run the deterministic auto-init workflow synchronously."""
        repo = repo_path()
        if identity is None:
            identity = cls._identity_of(gh_status)

        if not _from_worker:
            with cls._lock:
                cls._set_state_locked(
                    "initializing",
                    message="正在检查并初始化私有数据仓库…",
                    repo_dir=repo,
                )

        def finish(
            state: str,
            *,
            message: str = "",
            error: str | None = None,
            remote_url: str | None = None,
            conflict_reason: str | None = None,
            recommended_command: str | None = None,
        ) -> dict[str, Any]:
            with cls._lock:
                return cls._set_state_locked(
                    state,
                    message=message,
                    error=error,
                    remote_url=remote_url,
                    conflict_reason=conflict_reason,
                    recommended_command=recommended_command,
                    halted_for=identity,
                    repo_dir=repo,
                )

        if not cls._is_gh_online_ready(gh_status):
            return finish(
                "idle",
                message="GitHub CLI 尚未在线就绪，未启动自动初始化。",
            )

        repo.mkdir(parents=True, exist_ok=True)

        # 1. Preserve any existing local repository that already has an origin.
        if (repo / ".git").exists():
            remote_res = _git(repo, "remote", "get-url", "origin")
            if remote_res.returncode == 0 and remote_res.stdout.strip():
                return finish(
                    "ready",
                    message="私有数据仓库已就绪",
                    remote_url=remote_res.stdout.strip(),
                )

        # 2. Check token scopes & resolve owner login.
        owner = gh_status.get("username")
        try:
            auth_status_res = run_subprocess(get_gh_command() + ["auth", "status"], timeout=10)
            auth_output = (auth_status_res.stdout or "") + (auth_status_res.stderr or "")
            if _missing_repo_scope_in_auth_status(auth_output):
                return finish(
                    "needs_scope",
                    message="当前 GitHub 登录凭据缺少 repo 权限，请刷新权限后再试。",
                    error="Missing required GitHub token scope: repo",
                    recommended_command="gh auth refresh -s repo",
                )
            if not owner:
                match = re.search(
                    r"Logged in to github\.com (?:as|account) ([^\s(]+)",
                    auth_output,
                )
                if match:
                    owner = match.group(1)
        except Exception as exc:  # noqa: BLE001
            logger.debug("gh auth status check during auto-init failed: %s", exc)

        if not owner:
            user_res = run_subprocess(get_gh_command() + ["api", "user"], timeout=10)
            user_text = (user_res.stdout or "") + (user_res.stderr or "")
            if user_res.returncode != 0:
                if _is_scope_or_sso_error(user_text):
                    return finish(
                        "needs_scope",
                        message="当前 GitHub 凭据权限不足或受 SSO 限制，请刷新 repo 权限。",
                        error=user_text.strip(),
                        recommended_command="gh auth refresh -s repo",
                    )
                return finish(
                    "error",
                    message="无法获取当前 GitHub 账号信息",
                    error=user_text.strip() or "gh api user failed",
                )
            try:
                owner = json.loads(user_res.stdout).get("login")
            except json.JSONDecodeError:
                owner = None

        if not owner:
            return finish(
                "error",
                message="无法识别 GitHub 用户名",
                error="Missing GitHub username",
            )

        repo_slug = f"{owner}/{DEFAULT_SYNC_REPO_NAME}"
        target_remote_url = f"https://github.com/{repo_slug}.git"

        # 3. Probe {owner}/frago-working-dir before touching remote or committing.
        try:
            view_res = run_subprocess(
                get_gh_command()
                + ["repo", "view", repo_slug, "--json", "nameWithOwner,isPrivate,isEmpty,url"],
                timeout=15,
            )
        except Exception as exc:  # noqa: BLE001
            return finish(
                "error",
                message="探查远端数据仓库失败",
                error=str(exc),
            )

        repo_exists = False
        if view_res.returncode == 0:
            try:
                info = json.loads(view_res.stdout or "{}")
            except json.JSONDecodeError as exc:
                return finish(
                    "error",
                    message="解析远端仓库信息失败",
                    error=str(exc),
                )

            remote_web_url = info.get("url") or f"https://github.com/{repo_slug}"
            is_private = info.get("isPrivate")
            is_empty = info.get("isEmpty")

            if is_private is False:
                return finish(
                    "conflict",
                    message=f"检测到同名公开仓库 {repo_slug}，为防止隐私泄漏已阻断自动初始化。",
                    remote_url=remote_web_url,
                    conflict_reason="public_repo",
                )

            if is_empty is False:
                return finish(
                    "conflict",
                    message=f"远端私有仓库 {repo_slug} 已存在内容，为避免覆盖数据已停止自动同步。",
                    remote_url=remote_web_url,
                    conflict_reason="non_empty_remote",
                )

            repo_exists = True
        else:
            err_text = (view_res.stderr or "") + (view_res.stdout or "")
            if _is_scope_or_sso_error(err_text):
                return finish(
                    "needs_scope",
                    message="当前 GitHub 凭据缺少 repo 权限或受 SSO 限制，请先补充授权。",
                    error=err_text.strip(),
                    recommended_command="gh auth refresh -s repo",
                )
            if not _is_repo_not_found(err_text):
                return finish(
                    "error",
                    message="探查远端数据仓库失败",
                    error=err_text.strip() or "gh repo view failed",
                )

        # 4. Double Safety Net #1: write/merge authoritative .gitignore BEFORE git init/add.
        try:
            ensure_gitignore(repo)
        except Exception as exc:  # noqa: BLE001
            return finish(
                "error",
                message="写入 .gitignore 失败",
                error=str(exc),
            )

        # 5. Ensure local git repo & branch `main` + repo-local git identity fallback.
        if not (repo / ".git").exists():
            init_res = _git(repo, "init", "-b", "main")
            if init_res.returncode != 0:
                init_res = _git(repo, "init")
                if init_res.returncode != 0:
                    return finish(
                        "error",
                        message="初始化本地 Git 仓库失败",
                        error=init_res.stderr.strip() or init_res.stdout.strip(),
                    )
                _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")

        has_head = _git(repo, "rev-parse", "--verify", "HEAD").returncode == 0
        if not has_head:
            _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")

        cls._ensure_git_identity(repo, owner)

        # 6. Double Safety Net #2: deterministic pre-commit scan BEFORE staging,
        # committing, or creating the remote GitHub repo.
        status_res = _git(repo, "status", "--porcelain", "-uall", "-z")
        if status_res.returncode != 0:
            return finish(
                "error",
                message="扫描待提交文件失败",
                error=status_res.stderr.strip() or status_res.stdout.strip(),
            )

        candidates = _parse_porcelain_z(status_res.stdout)
        violations = scan_candidates_for_blocking_issues(repo, candidates)
        if violations:
            return finish(
                "error",
                message="安全扫描拦截到敏感凭据或超大文件，已中止提交与建仓。",
                error="; ".join(violations[:10]),
            )

        candidate_paths = [rel_path for _, rel_path in candidates]
        chunk_size = 200
        for i in range(0, len(candidate_paths), chunk_size):
            add_res = _git(repo, "add", "--", *candidate_paths[i : i + chunk_size])
            if add_res.returncode != 0:
                return finish(
                    "error",
                    message="暂存初始文件失败",
                    error=add_res.stderr.strip() or add_res.stdout.strip(),
                )

        has_staged = _git(repo, "diff", "--cached", "--quiet").returncode != 0
        if has_staged or not has_head:
            commit_args = ["commit", "-m", "chore: initialize frago data repository"]
            if not has_staged and not has_head:
                commit_args.insert(1, "--allow-empty")
            commit_res = _git(repo, *commit_args)
            if commit_res.returncode != 0:
                return finish(
                    "error",
                    message="创建初始基线提交失败",
                    error=commit_res.stderr.strip() or commit_res.stdout.strip(),
                )

        # 7. Create private repo if absent, bind origin, and push.
        if not repo_exists:
            try:
                create_res = run_subprocess(
                    get_gh_command() + ["repo", "create", DEFAULT_SYNC_REPO_NAME, "--private"],
                    timeout=30,
                )
            except Exception as exc:  # noqa: BLE001
                return finish(
                    "error",
                    message="创建 GitHub 私有仓库失败",
                    error=str(exc),
                )
            if create_res.returncode != 0:
                err_text = (create_res.stderr or "") + (create_res.stdout or "")
                if _is_scope_or_sso_error(err_text):
                    return finish(
                        "needs_scope",
                        message="创建私有仓库需要 repo 权限，请先在终端刷新权限。",
                        error=err_text.strip(),
                        recommended_command="gh auth refresh -s repo",
                    )
                return finish(
                    "error",
                    message="创建 GitHub 私有仓库失败",
                    error=err_text.strip() or "gh repo create failed",
                )

        existing_remote = _git(repo, "remote", "get-url", "origin")
        if existing_remote.returncode != 0 or not existing_remote.stdout.strip():
            add_remote_res = _git(repo, "remote", "add", "origin", target_remote_url)
            if add_remote_res.returncode != 0:
                return finish(
                    "error",
                    message="绑定 origin 远端地址失败",
                    error=add_remote_res.stderr.strip(),
                )
        else:
            target_remote_url = existing_remote.stdout.strip()

        branch_res = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
        branch_name = branch_res.stdout.strip() if branch_res.returncode == 0 else "main"
        if not branch_name or branch_name == "HEAD":
            branch_name = "main"

        try:
            push_res = _git(repo, "push", "-u", "origin", branch_name, timeout=60)
        except Exception as exc:  # noqa: BLE001
            return finish(
                "error",
                message="推送初始提交到私有仓库失败",
                error=str(exc),
                remote_url=target_remote_url,
            )

        if push_res.returncode != 0:
            err_text = (push_res.stderr or "") + (push_res.stdout or "")
            if _is_scope_or_sso_error(err_text):
                return finish(
                    "needs_scope",
                    message="推送失败：当前凭据缺少 repo 权限或受 SSO 限制。",
                    error=err_text.strip(),
                    remote_url=target_remote_url,
                    recommended_command="gh auth refresh -s repo",
                )
            return finish(
                "error",
                message="推送初始提交到私有仓库失败",
                error=err_text.strip() or "git push failed",
                remote_url=target_remote_url,
            )

        return finish(
            "ready",
            message="私有数据仓库已就绪",
            remote_url=target_remote_url,
        )

    @staticmethod
    def _ensure_git_identity(repo: Path, owner: str) -> None:
        """Populate repo-local git user.name / user.email if unset globally or locally."""
        name_res = _git(repo, "config", "--get", "user.name")
        email_res = _git(repo, "config", "--get", "user.email")
        has_name = name_res.returncode == 0 and bool(name_res.stdout.strip())
        has_email = email_res.returncode == 0 and bool(email_res.stdout.strip())
        if has_name and has_email:
            return

        gh_name = owner
        gh_email = f"{owner}@users.noreply.github.com"
        try:
            user_res = run_subprocess(get_gh_command() + ["api", "user"], timeout=10)
            if user_res.returncode == 0 and user_res.stdout.strip():
                info = json.loads(user_res.stdout)
                if info.get("name"):
                    gh_name = str(info["name"]).strip() or gh_name
                elif info.get("login"):
                    gh_name = str(info["login"]).strip() or gh_name
                if info.get("email"):
                    gh_email = str(info["email"]).strip() or gh_email
        except Exception:  # noqa: BLE001 - fallback to owner / noreply
            pass

        if not has_name:
            _git(repo, "config", "--local", "user.name", gh_name)
        if not has_email:
            _git(repo, "config", "--local", "user.email", gh_email)
