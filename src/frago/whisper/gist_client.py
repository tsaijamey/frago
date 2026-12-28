"""GitHub Gist REST API client with ETag 304 caching and plain-language errors."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import requests  # type: ignore[import-untyped]

from frago.whisper.auth import resolve_token
from frago.whisper.exceptions import (
    WhisperAuthError,
    WhisperError,
    WhisperGistNotFoundError,
    WhisperNetworkError,
    WhisperPermissionError,
    WhisperRateLimitError,
)

DEFAULT_GIST_API_BASE = "https://api.github.com"
ENV_GIST_API_BASE = "FRAGO_GIST_API_BASE"
DEFAULT_TIMEOUT_SECONDS = 20.0


@dataclass(frozen=True)
class ViewerInfo:
    """Authenticated GitHub viewer metadata."""

    login: str
    user_id: int | None
    oauth_scopes: tuple[str, ...]
    oauth_scopes_header_present: bool


@dataclass(frozen=True)
class GistRecord:
    """Normalized GitHub secret Gist representation."""

    gist_id: str
    owner_login: str
    public: bool
    description: str
    files: dict[str, str]
    html_url: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class GistFetchResult:
    """Result of `GET /gists/{id}` with conditional `If-None-Match` ETag support."""

    not_modified: bool
    etag: str | None
    gist: GistRecord | None


@dataclass(frozen=True)
class GistComment:
    """Normalized GitHub Gist comment."""

    comment_id: str
    author_login: str
    body: str
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class CommentListResult:
    """Result of `GET /gists/{id}/comments` with conditional `If-None-Match` ETag support."""

    not_modified: bool
    etag: str | None
    comments: tuple[GistComment, ...]


class GistClient:
    """Minimal GitHub Gist REST API client supporting custom sandbox base URLs and ETag 304."""

    def __init__(
        self,
        *,
        token: str | None = None,
        base_url: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        raw_token = token.strip() if token else resolve_token().token
        self._token = raw_token
        resolved_base = (
            base_url
            or os.environ.get(ENV_GIST_API_BASE)
            or DEFAULT_GIST_API_BASE
        ).strip().rstrip("/")
        self.base_url = resolved_base or DEFAULT_GIST_API_BASE
        self.timeout = float(timeout)
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "frago-whisper/1.0",
            }
        )

    def __repr__(self) -> str:
        return f"GistClient(base_url={self.base_url!r}, token='***')"

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        etag: str | None = None,
        gist_id: str | None = None,
    ) -> requests.Response:
        url = f"{self.base_url}{path}"
        headers: dict[str, str] = {"Authorization": f"Bearer {self._token}"}
        if etag:
            headers["If-None-Match"] = etag
        try:
            resp = self._session.request(
                method=method,
                url=url,
                json=dict(json_body) if json_body is not None else None,
                headers=headers,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise WhisperNetworkError(
                f"暂时无法连接 GitHub Gist 接口（{self.base_url}）：请检查网络或代理设置。"
            ) from exc

        if resp.status_code == 304:
            return resp
        if 200 <= resp.status_code < 300:
            return resp

        self._raise_http_error(resp, gist_id=gist_id)
        raise WhisperError(f"GitHub Gist 接口返回异常状态码 {resp.status_code}。")

    def _raise_http_error(self, resp: requests.Response, *, gist_id: str | None = None) -> None:
        status = resp.status_code
        msg_text = ""
        try:
            data = resp.json()
            if isinstance(data, dict):
                msg_text = str(data.get("message") or "")
        except (ValueError, json.JSONDecodeError):
            msg_text = ""

        if status == 401:
            raise WhisperAuthError(
                "GitHub 登录凭证已失效或未通过验证。请重新运行 `gh auth login`，"
                "或使用 `frago whisper auth set --stdin` 更新仅含 `gist` 权限的 Classic PAT。"
            )
        if status == 429 or (
            status == 403
            and (
                resp.headers.get("X-RateLimit-Remaining") == "0"
                or "rate limit" in msg_text.lower()
            )
        ):
            raise WhisperRateLimitError(
                "GitHub API 调用频次暂时达到上限，请稍后再试（同步循环会自动退避恢复）。"
            )
        if status == 403:
            raise WhisperPermissionError(
                "GitHub 拒绝了此次私密 Gist 访问（HTTP 403）。请确认令牌勾选了 `gist` 权限，"
                "且未使用无法跨账号评论他人私密 Gist 的 Fine-grained PAT（可跑 `frago whisper auth check` 排查）。"
            )
        if status == 404:
            target = f"（Gist {gist_id}）" if gist_id else ""
            raise WhisperGistNotFoundError(
                f"找不到目标私密 Gist{target}：它可能已被对方关闭删除，"
                "或者当前使用的 Fine-grained PAT 无权访问他人私密 Gist。"
            )
        detail = f"：{msg_text}" if msg_text else ""
        raise WhisperError(f"GitHub Gist 接口操作失败（HTTP {status}）{detail}")

    def get_viewer(self) -> ViewerInfo:
        """Fetch current authenticated GitHub user and `X-OAuth-Scopes` header."""
        resp = self._request("GET", "/user")
        data = resp.json()
        if not isinstance(data, dict) or not str(data.get("login") or "").strip():
            raise WhisperAuthError("未能从 GitHub 接口获取当前用户登录名，请检查令牌有效性。")
        raw_scopes = resp.headers.get("X-OAuth-Scopes")
        header_present = raw_scopes is not None
        scopes = tuple(
            s.strip()
            for s in (raw_scopes or "").split(",")
            if s.strip()
        )
        raw_uid = data.get("id")
        user_id = int(raw_uid) if isinstance(raw_uid, int) else None
        return ViewerInfo(
            login=str(data["login"]).strip(),
            user_id=user_id,
            oauth_scopes=scopes,
            oauth_scopes_header_present=header_present,
        )

    def get_viewer_login(self) -> str:
        """Return the authenticated GitHub login handle."""
        return self.get_viewer().login

    def create_secret_gist(
        self,
        description: str,
        files: Mapping[str, str],
    ) -> GistRecord:
        """Create a secret (`public: false`) GitHub Gist."""
        payload_files = {
            name: {"content": content if content else "\n"}
            for name, content in files.items()
        }
        resp = self._request(
            "POST",
            "/gists",
            json_body={
                "description": description,
                "public": False,
                "files": payload_files,
            },
        )
        record = self._parse_gist(resp.json())
        if record.public:
            raise WhisperError("安全拦截：新建 Gist 必须为私密（public=false）。")
        return record

    def get_gist(
        self,
        gist_id: str,
        *,
        etag: str | None = None,
    ) -> GistFetchResult:
        """Fetch a Gist with optional `If-None-Match` ETag header."""
        resp = self._request("GET", f"/gists/{gist_id}", etag=etag, gist_id=gist_id)
        if resp.status_code == 304:
            return GistFetchResult(not_modified=True, etag=etag, gist=None)
        record = self._parse_gist(resp.json())
        return GistFetchResult(
            not_modified=False,
            etag=resp.headers.get("ETag"),
            gist=record,
        )

    def patch_gist(
        self,
        gist_id: str,
        files: Mapping[str, str | None],
        *,
        description: str | None = None,
    ) -> GistRecord:
        """Patch files in an existing secret Gist."""
        payload_files: dict[str, Any] = {}
        for name, content in files.items():
            payload_files[name] = None if content is None else {"content": content}
        body: dict[str, Any] = {"files": payload_files}
        if description is not None:
            body["description"] = description
        resp = self._request("PATCH", f"/gists/{gist_id}", json_body=body, gist_id=gist_id)
        return self._parse_gist(resp.json())

    def delete_gist(self, gist_id: str) -> bool:
        """Delete a Gist; returns False cleanly if already absent (404)."""
        try:
            self._request("DELETE", f"/gists/{gist_id}", gist_id=gist_id)
            return True
        except WhisperGistNotFoundError:
            return False

    def list_comments(
        self,
        gist_id: str,
        *,
        etag: str | None = None,
    ) -> CommentListResult:
        """List Gist comments with optional `If-None-Match` ETag caching."""
        resp = self._request(
            "GET",
            f"/gists/{gist_id}/comments?per_page=100",
            etag=etag,
            gist_id=gist_id,
        )
        if resp.status_code == 304:
            return CommentListResult(not_modified=True, etag=etag, comments=())
        raw_items = resp.json()
        comments: list[GistComment] = []
        if isinstance(raw_items, list):
            for item in raw_items:
                if not isinstance(item, dict):
                    continue
                user = item.get("user") or {}
                author = str(user.get("login") or "").strip() if isinstance(user, dict) else ""
                comments.append(
                    GistComment(
                        comment_id=str(item.get("id") or ""),
                        author_login=author,
                        body=str(item.get("body") or ""),
                        created_at=str(item.get("created_at") or ""),
                        updated_at=str(item.get("updated_at") or ""),
                    )
                )
        return CommentListResult(
            not_modified=False,
            etag=resp.headers.get("ETag"),
            comments=tuple(comments),
        )

    def create_comment(self, gist_id: str, body: str) -> GistComment:
        """Create a comment on target Gist (used exclusively for encrypted handshake replies)."""
        resp = self._request(
            "POST",
            f"/gists/{gist_id}/comments",
            json_body={"body": body},
            gist_id=gist_id,
        )
        item = resp.json()
        if not isinstance(item, dict):
            raise WhisperError("GitHub Gist 创建评论返回格式异常。")
        user = item.get("user") or {}
        author = str(user.get("login") or "").strip() if isinstance(user, dict) else ""
        return GistComment(
            comment_id=str(item.get("id") or ""),
            author_login=author,
            body=str(item.get("body") or ""),
            created_at=str(item.get("created_at") or ""),
            updated_at=str(item.get("updated_at") or ""),
        )

    def delete_comment(self, gist_id: str, comment_id: int | str) -> bool:
        """Delete a comment on a Gist; returns False cleanly if already absent (404)."""
        try:
            self._request(
                "DELETE",
                f"/gists/{gist_id}/comments/{comment_id}",
                gist_id=gist_id,
            )
            return True
        except WhisperGistNotFoundError:
            return False

    def _parse_gist(self, raw: Any) -> GistRecord:
        if not isinstance(raw, dict):
            raise WhisperError("GitHub Gist 返回格式异常。")
        owner = raw.get("owner") or {}
        owner_login = str(owner.get("login") or "").strip() if isinstance(owner, dict) else ""
        files_map: dict[str, str] = {}
        raw_files = raw.get("files") or {}
        if isinstance(raw_files, dict):
            for fname, finfo in raw_files.items():
                if not isinstance(finfo, dict):
                    continue
                content = finfo.get("content")
                if content is None and finfo.get("raw_url"):
                    try:
                        raw_resp = self._session.get(
                            str(finfo["raw_url"]),
                            headers={"Authorization": f"Bearer {self._token}"},
                            timeout=self.timeout,
                        )
                        if 200 <= raw_resp.status_code < 300:
                            content = raw_resp.text
                    except requests.RequestException:
                        content = ""
                files_map[str(fname)] = str(content or "")
        return GistRecord(
            gist_id=str(raw.get("id") or ""),
            owner_login=owner_login,
            public=bool(raw.get("public", False)),
            description=str(raw.get("description") or ""),
            files=files_map,
            html_url=str(raw.get("html_url") or ""),
            updated_at=str(raw.get("updated_at") or ""),
        )
