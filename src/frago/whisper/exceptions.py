"""Exceptions for the `frago.whisper` serverless encrypted Gist channel."""

from __future__ import annotations


class WhisperError(RuntimeError):
    """Base error raised by `frago.whisper` operations with user-actionable Chinese messages."""


class WhisperCryptoError(WhisperError):
    """Raised when `frago-core whisper-crypto` is missing, tampered data fails, or crypto returns ok=false."""

    def __init__(self, message: str, *, error_code: str = "crypto_error") -> None:
        super().__init__(message)
        self.error_code = error_code


class WhisperAuthRequiredError(WhisperError):
    """Raised when no GitHub Gist token is configured across env / gh CLI / local token file."""


class WhisperAuthError(WhisperError):
    """Raised when the configured GitHub token is invalid or expired (HTTP 401)."""


class WhisperPermissionError(WhisperError):
    """Raised when GitHub rejects access due to missing `gist` scope or Fine-grained PAT limits (HTTP 403)."""


class WhisperRateLimitError(WhisperError):
    """Raised when GitHub API rate limit is exceeded (HTTP 403/429)."""


class WhisperGistNotFoundError(WhisperError):
    """Raised when target Gist or comment is missing or inaccessible (HTTP 404)."""


class WhisperNetworkError(WhisperError):
    """Raised when GitHub Gist API cannot be reached due to network/TLS/timeout errors."""


class WhisperRefusedError(WhisperError):
    """Raised when a whisper operation is refused by business or protocol rules."""
