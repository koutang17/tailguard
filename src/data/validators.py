"""Validation and serialization helpers for Solana addresses, finite decimals, and UTC timestamps."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

# Base58 alphabet used by Solana public keys (excludes 0, O, I, l).
_SOLANA_BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def is_valid_solana_address(value: Any) -> bool:
    """Return True iff value has valid Solana base58 address syntax (32-44 base58 chars)."""
    return isinstance(value, str) and bool(_SOLANA_BASE58_RE.fullmatch(value))


def validate_solana_address(value: Any, field_name: str = "address") -> str:
    """Validate Solana base58 syntax before constructing any upstream path.

    Prevents URL path traversal, query injection, and symbol-as-mint misuse.
    Raises ValueError on invalid input.
    """
    if not is_valid_solana_address(value):
        raise ValueError(f"Invalid Solana base58 {field_name}.")
    return value


def parse_finite_decimal(raw: Any, field_name: str = "value") -> Decimal:
    """Parse raw numeric/string input into a finite Decimal without float distortion.

    Rejects booleans, None, empty strings, NaN, Infinity, -Infinity, and malformed strings.
    """
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"{field_name} must be a finite decimal number, got {type(raw).__name__}.")

    if isinstance(raw, Decimal):
        dec = raw
    elif isinstance(raw, int):
        dec = Decimal(raw)
    elif isinstance(raw, float):
        if not math.isfinite(raw):
            raise ValueError(f"{field_name} must be finite.")
        dec = Decimal(str(raw))
    elif isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            raise ValueError(f"{field_name} cannot be empty.")
        try:
            dec = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValueError(f"{field_name} is not a valid decimal string.") from exc
    else:
        raise ValueError(f"Unsupported type for {field_name}: {type(raw).__name__}.")

    if not dec.is_finite():
        raise ValueError(f"{field_name} must be a finite decimal.")
    return dec


def format_decimal_plain(value: Decimal) -> str:
    """Format a finite Decimal as a plain base-10 string without scientific notation."""
    if not value.is_finite():
        raise ValueError("Cannot serialize non-finite Decimal to JSON.")
    # Normalize -0.0 to 0 while preserving explicit scale when reasonable.
    if value.is_zero():
        return "0"
    rendered = format(value, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered or "0"


def ensure_utc_datetime(value: datetime | str) -> datetime:
    """Parse or normalize a datetime into timezone-aware UTC."""
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise ValueError(f"Expected datetime or ISO8601 string, got {type(value).__name__}.")

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Datetime must be timezone-aware UTC.")
    return parsed.astimezone(UTC)


def format_utc_iso_z(value: datetime) -> str:
    """Format a datetime as UTC ISO 8601 ending with 'Z'."""
    utc_dt = ensure_utc_datetime(value)
    if utc_dt.microsecond == 0:
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
