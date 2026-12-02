"""TailGuard data-layer exports, loaded only when requested.

Keeping package import side-effect free lets src.config depend on error types
without pulling the client (and its configuration) back into the import chain.
"""

from importlib import import_module

_EXPORT_MODULES = {
    "AsyncRateLimiter": "src.data.rate_limiter",
    "COINGECKO_AUTH_HEADER": "src.config",
    "COINGECKO_PRO_BASE_URL": "src.config",
    "CacheKey": "src.data.cache",
    "CoinGeckoAnalystClient": "src.data.client",
    "DEFAULT_DOTENV_PATH": "src.config",
    "DEFAULT_FIXTURE_DIR": "src.config",
    "DataSettings": "src.config",
    "FixtureDataSource": "src.data.fixture",
    "ForbiddenNetworkTransport": "src.data.client",
    "ModeIsolatedCache": "src.data.cache",
    "PROJECT_ROOT": "src.config",
    "SOLANA_NETWORK_ID": "src.config",
    "SecretRedactingFilter": "src.data.errors",
    "TailGuardDataError": "src.data.errors",
    "compute_cross_pool_dispersion": "src.data.parser",
    "ensure_utc_datetime": "src.data.validators",
    "format_decimal_plain": "src.data.validators",
    "format_utc_iso_z": "src.data.validators",
    "is_valid_solana_address": "src.data.validators",
    "parse_finite_decimal": "src.data.validators",
    "parse_networks_payload": "src.data.parser",
    "parse_ohlcv_page_payload": "src.data.parser",
    "parse_pool_list_payload": "src.data.parser",
    "parse_retry_after_seconds": "src.data.rate_limiter",
    "parse_single_pool_payload": "src.data.parser",
    "redact_secrets": "src.data.errors",
    "validate_solana_address": "src.data.validators",
}

__all__ = list(_EXPORT_MODULES)


def __getattr__(name: str):
    module_name = _EXPORT_MODULES.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_EXPORT_MODULES))
