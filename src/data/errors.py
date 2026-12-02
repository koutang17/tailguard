"""Structured error types and secret-redaction safeguards for the TailGuard data layer."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from typing import Any

from src.schemas import ErrorCode, ErrorDetail, ErrorResponse

_HEADER_PATTERNS = (
    re.compile(r"(x-cg-pro-api-key\s*[:=]\s*)([^\s,;\"'}\]]+)", re.IGNORECASE),
    re.compile(r"(x_cg_pro_api_key\s*[:=]\s*)([^\s&\"'}\]]+)", re.IGNORECASE),
    re.compile(r"(coingecko(?:_pro)?_api_key\s*[:=]\s*)([^\s,;\"'}\]]+)", re.IGNORECASE),
)

DEFAULT_HTTP_STATUS_BY_CODE: dict[ErrorCode, int] = {
    "VALIDATION_ERROR": 422,
    "POOL_NOT_FOUND": 404,
    "MINT_MISMATCH": 422,
    "INSUFFICIENT_HISTORY": 422,
    "UPSTREAM_NOT_CONFIGURED": 503,
    "UPSTREAM_AUTH": 503,
    "UPSTREAM_PLAN": 503,
    "UPSTREAM_RATE_LIMIT": 503,
    "UPSTREAM_UNAVAILABLE": 503,
    "UPSTREAM_BAD_DATA": 503,
}


def redact_secrets(text: str, secrets: Iterable[str | None] = ()) -> str:
    """Scrub any API key values or CoinGecko auth header tokens from text."""
    if not text:
        return text
    sanitized = text
    for secret in secrets:
        if secret:
            sanitized = sanitized.replace(secret, "[REDACTED]")
    for pattern in _HEADER_PATTERNS:
        sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
    return sanitized


class SecretRedactingFilter(logging.Filter):
    """Logging filter ensuring no API keys or upstream auth headers leak into log records."""

    def __init__(self, secret_provider: callable | None = None) -> None:
        super().__init__()
        self._secret_provider = secret_provider

    def _current_secrets(self) -> tuple[str, ...]:
        if self._secret_provider is None:
            return ()
        secret = self._secret_provider()
        if not secret:
            return ()
        if isinstance(secret, str):
            return (secret,)
        return tuple(s for s in secret if s)

    def filter(self, record: logging.LogRecord) -> bool:
        secrets = self._current_secrets()
        rendered = record.getMessage()
        scrubbed = redact_secrets(rendered, secrets)
        record.msg = scrubbed
        record.args = ()
        return True


class TailGuardDataError(Exception):
    """Canonical error raised by the data layer, mapping cleanly to SPEC ErrorResponse."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        http_status: int | None = None,
        retry_after_s: int | None = None,
        secrets_to_redact: Iterable[str | None] = (),
    ) -> None:
        safe_message = redact_secrets(message, secrets_to_redact)
        super().__init__(safe_message)
        self.code: ErrorCode = code
        self.message: str = safe_message
        self.http_status: int = (
            http_status if http_status is not None else DEFAULT_HTTP_STATUS_BY_CODE[code]
        )
        self.retry_after_s: int | None = retry_after_s

    def __str__(self) -> str:
        return f"[{self.code}] (HTTP {self.http_status}) {self.message}"

    def __repr__(self) -> str:
        return (
            f"TailGuardDataError(code={self.code!r}, http_status={self.http_status!r}, "
            f"message={self.message!r}, retry_after_s={self.retry_after_s!r})"
        )

    def to_error_response(self) -> ErrorResponse:
        """Build the SPEC-compliant Pydantic ErrorResponse object."""
        return ErrorResponse(
            error=ErrorDetail(
                code=self.code,
                message=self.message,
                retry_after_s=self.retry_after_s,
            )
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize to `{error: {code, message, retry_after_s}}` JSON-compatible dict."""
        return self.to_error_response().model_dump(mode="json")
