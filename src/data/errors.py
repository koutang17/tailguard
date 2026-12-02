"""Structured error types and secret-redaction safeguards for the TailGuard data layer."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import quote, quote_plus, unquote_plus

from src.schemas import ErrorCode, ErrorDetail, ErrorResponse

_MIN_SECRET_FRAGMENT_LEN = 8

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
    "INTERNAL_ERROR": 500,
}


def _iter_secret_tokens(secret: str) -> Iterable[str]:
    """Yield full secret, URL-encoded forms, and recognizable >=8-char fragments."""
    yield secret
    encoded_pct = quote(secret, safe="")
    if encoded_pct != secret:
        yield encoded_pct
    encoded_plus = quote_plus(secret)
    if encoded_plus not in (secret, encoded_pct):
        yield encoded_plus

    if len(secret) >= _MIN_SECRET_FRAGMENT_LEN:
        for i in range(len(secret) - _MIN_SECRET_FRAGMENT_LEN + 1):
            frag = secret[i : i + _MIN_SECRET_FRAGMENT_LEN]
            yield frag
            frag_pct = quote(frag, safe="")
            if frag_pct != frag:
                yield frag_pct


def contains_secret_or_fragment(text: str, secrets: Iterable[str | None] = ()) -> bool:
    """Return True if text (raw or URL-decoded) contains any secret or >=8-char fragment."""
    if not text:
        return False
    decoded = unquote_plus(text)
    for secret in secrets:
        if not secret:
            continue
        for token in _iter_secret_tokens(secret):
            if token in text or token in decoded:
                return True
    return False


def redact_secrets(text: str, secrets: Iterable[str | None] = ()) -> str:
    """Scrub any API key values, URL-encoded forms, >=8-char fragments, or auth headers."""
    if not text:
        return text
    sanitized = text
    for secret in secrets:
        if not secret:
            continue
        for token in (secret, quote(secret, safe=""), quote_plus(secret)):
            if token in sanitized:
                sanitized = sanitized.replace(token, "[REDACTED]")
        if len(secret) >= _MIN_SECRET_FRAGMENT_LEN:
            for i in range(len(secret) - _MIN_SECRET_FRAGMENT_LEN + 1):
                frag = secret[i : i + _MIN_SECRET_FRAGMENT_LEN]
                if frag in sanitized:
                    sanitized = sanitized.replace(frag, "[REDACTED]")
                frag_pct = quote(frag, safe="")
                if frag_pct in sanitized:
                    sanitized = sanitized.replace(frag_pct, "[REDACTED]")
    for pattern in _HEADER_PATTERNS:
        sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
    return sanitized


class SecretRedactingFilter(logging.Filter):
    """Logging filter ensuring no API keys or upstream auth headers leak into log records."""

    def __init__(self, secret_provider: Callable[[], Any] | None = None) -> None:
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
