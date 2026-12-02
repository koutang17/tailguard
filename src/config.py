"""Fail-closed configuration and zero-leakage API key loading for TailGuard."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from src.data.errors import TailGuardDataError
from src.schemas import DataMode

COINGECKO_PRO_BASE_URL: str = "https://pro-api.coingecko.com/api/v3"
COINGECKO_AUTH_HEADER: str = "x-cg-pro-api-key"
SOLANA_NETWORK_ID: str = "solana"

# Known placeholder values in .env.example that must never be treated as valid live keys.
_PLACEHOLDER_KEYS: frozenset[str] = frozenset(
    {
        "replace_with_your_coingecko_analyst_key",
        "your_api_key_here",
    }
)

PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent
DEFAULT_FIXTURE_DIR: Path = PROJECT_ROOT / "fixtures"
DEFAULT_DOTENV_PATH: Path = PROJECT_ROOT / ".env"


def _normalize_key(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() in _PLACEHOLDER_KEYS:
        return None
    return cleaned


class DataSettings(BaseModel):
    """Immutable runtime settings for the TailGuard CoinGecko Analyst data layer.

    Security invariants:
    - API key is read strictly from environment / local `.env` (`COINGECKO_API_KEY` primary,
      `COINGECKO_PRO_API_KEY` fallback). Never hardcoded.
    - API key is wrapped in `SecretStr` and excluded from model dumps, repr, and errors.
    - `DATA_MODE=live` without a configured key fails closed with HTTP 503
      `UPSTREAM_NOT_CONFIGURED` and NEVER silently downgrades to `fixture`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    data_mode: DataMode = "live"
    base_url: str = COINGECKO_PRO_BASE_URL
    network_id: Literal["solana"] = "solana"
    api_tier: str = "analyst"
    api_key: SecretStr | None = Field(default=None, exclude=True, repr=False)
    primary_api_key: SecretStr | None = Field(default=None, exclude=True, repr=False)
    fallback_api_key: SecretStr | None = Field(default=None, exclude=True, repr=False)
    key_source: Literal["COINGECKO_API_KEY", "COINGECKO_PRO_API_KEY", "none"] = "none"
    fixture_dir: Path = DEFAULT_FIXTURE_DIR

    # Rate limit, concurrency, retry, and cache TTL parameters per SPEC §2.2
    requests_per_minute: int = Field(default=30, ge=1, le=500)
    burst_size: int = Field(default=5, ge=1, le=50)
    max_concurrency: int = Field(default=2, ge=1, le=2)
    max_retries: int = Field(default=1, ge=0, le=5)
    timeout_s: float = Field(default=10.0, gt=0.0, le=60.0)
    snapshot_ttl_s: float = Field(default=30.0, gt=0.0)
    snapshot_max_stale_s: float = Field(default=300.0, gt=0.0)
    risk_max_snapshot_age_s: float = Field(default=120.0, gt=0.0)
    recent_ohlcv_ttl_s: float = Field(default=900.0, gt=0.0)
    ohlcv_ttl_s: float = Field(default=86400.0, gt=0.0)
    networks_ttl_s: float = Field(default=86400.0, gt=0.0)

    @property
    def key_configured(self) -> bool:
        """Return True iff a non-empty API key is loaded (without exposing the secret)."""
        return self.api_key is not None and bool(self.api_key.get_secret_value())

    def get_secret_api_key(self) -> str | None:
        """Internal accessor returning raw key string or None."""
        if self.api_key is None:
            return None
        return self.api_key.get_secret_value()

    def get_known_secrets(self) -> tuple[str, ...]:
        """Return all distinct non-empty credentials held in this settings instance."""
        seen: list[str] = []
        for holder in (self.api_key, self.primary_api_key, self.fallback_api_key):
            if holder is not None:
                val = holder.get_secret_value()
                if val and val not in seen:
                    seen.append(val)
        return tuple(seen)

    def require_live_api_key(self) -> str:
        """Return the live API key or fail closed with 503 UPSTREAM_NOT_CONFIGURED."""
        secret = self.get_secret_api_key()
        if not secret:
            raise TailGuardDataError(
                code="UPSTREAM_NOT_CONFIGURED",
                http_status=503,
                message=(
                    "CoinGecko Analyst API key is not configured for DATA_MODE=live. "
                    "Set COINGECKO_API_KEY (or COINGECKO_PRO_API_KEY) in the backend environment."
                ),
            )
        return secret

    def build_upstream_headers(self) -> dict[str, str]:
        """Construct CoinGecko Pro auth headers (for backend HTTP transport only)."""
        key = self.require_live_api_key()
        return {
            "Accept": "application/json",
            COINGECKO_AUTH_HEADER: key,
        }

    def __repr__(self) -> str:
        return (
            f"DataSettings(data_mode={self.data_mode!r}, base_url={self.base_url!r}, "
            f"network_id={self.network_id!r}, key_configured={self.key_configured!r}, "
            f"key_source={self.key_source!r})"
        )

    __str__ = __repr__

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        load_dotenv_file: bool | None = None,
        dotenv_path: Path | None = None,
        fixture_dir: Path | None = None,
        **overrides: object,
    ) -> DataSettings:
        """Load settings from process environment and optional `.env` file.

        Priority:
        1. Explicit `overrides` keyword arguments
        2. `environ` mapping (defaults to `os.environ`)
        3. Local `.env` file values (only when `environ is None` and `load_dotenv_file` is enabled)

        Key fallback rule (SPEC §2.1):
        `COINGECKO_API_KEY` > `COINGECKO_PRO_API_KEY`.
        """
        merged: dict[str, str] = {}
        env_source = os.environ if environ is None else environ

        should_load_dotenv = (
            load_dotenv_file
            if load_dotenv_file is not None
            else (environ is None and env_source.get("TAILGUARD_DISABLE_DOTENV") != "1")
        )
        if should_load_dotenv:
            target_dotenv = dotenv_path or DEFAULT_DOTENV_PATH
            if target_dotenv.is_file():
                for k, v in dotenv_values(target_dotenv, interpolate=False).items():
                    if v is not None:
                        merged[k] = v

        for k, v in env_source.items():
            if v is not None:
                merged[k] = v

        raw_mode = str(overrides.pop("data_mode", merged.get("DATA_MODE", "live"))).strip().lower()
        if raw_mode not in ("live", "fixture"):
            raise TailGuardDataError(
                code="VALIDATION_ERROR",
                http_status=422,
                message="DATA_MODE must be 'live' or 'fixture'.",
            )

        primary_key = _normalize_key(merged.get("COINGECKO_API_KEY"))
        fallback_key = _normalize_key(merged.get("COINGECKO_PRO_API_KEY"))

        selected_key: str | None
        key_source: Literal["COINGECKO_API_KEY", "COINGECKO_PRO_API_KEY", "none"]
        if primary_key is not None:
            selected_key = primary_key
            key_source = "COINGECKO_API_KEY"
        elif fallback_key is not None:
            selected_key = fallback_key
            key_source = "COINGECKO_PRO_API_KEY"
        else:
            selected_key = None
            key_source = "none"

        resolved_fixture_dir = (
            fixture_dir
            if fixture_dir is not None
            else Path(merged["TAILGUARD_FIXTURE_DIR"])
            if merged.get("TAILGUARD_FIXTURE_DIR")
            else DEFAULT_FIXTURE_DIR
        )
        api_tier = merged.get("COINGECKO_API_TIER", "analyst").strip() or "analyst"

        return cls(
            data_mode=raw_mode,  # type: ignore[arg-type]
            api_tier=api_tier,
            api_key=SecretStr(selected_key) if selected_key is not None else None,
            primary_api_key=SecretStr(primary_key) if primary_key is not None else None,
            fallback_api_key=SecretStr(fallback_key) if fallback_key is not None else None,
            key_source=key_source,
            fixture_dir=resolved_fixture_dir,
            **overrides,  # type: ignore[arg-type]
        )
