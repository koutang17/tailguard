"""Unified CoinGecko Analyst Solana Onchain client with rate limiting, cache, and offline fixtures."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx

from src.config import COINGECKO_PRO_BASE_URL, SOLANA_NETWORK_ID, DataSettings
from src.data.cache import CacheKey, ModeIsolatedCache
from src.data.errors import SecretRedactingFilter, TailGuardDataError, contains_secret_or_fragment
from src.data.fixture import FixtureDataSource
from src.data.parser import (
    parse_networks_payload,
    parse_ohlcv_page_payload,
    parse_pool_list_payload,
    parse_single_pool_payload,
)
from src.data.rate_limiter import AsyncRateLimiter, parse_retry_after_seconds
from src.data.validators import ensure_utc_datetime, validate_solana_address
from src.schemas import (
    Candle,
    HealthStatus,
    NetworksResult,
    OhlcvSeriesResult,
    PoolDetailResult,
    PoolScanResult,
    ScanView,
    SourceMeta,
    TokenSide,
)

logger = logging.getLogger("tailguard.data")

DEFAULT_POOL_INCLUDES = "base_token,quote_token,dex"
MAX_OHLCV_PAGES = 8
MAX_AUTO_RETRY_SLEEP_S = 30.0


async def _scrub_http_trace(event: str, fields: dict[str, Any]) -> None:
    # HTTP Core logs completion/failure metadata after this hook runs.
    if event.endswith((".complete", ".failed")):
        fields.clear()


class _SafeLoggingTransport(httpx.AsyncBaseTransport):
    def __init__(self, transport: httpx.AsyncBaseTransport | None) -> None:
        self._transport = (
            transport if transport is not None else httpx.AsyncHTTPTransport(trust_env=False)
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._transport.handle_async_request(request)
        # HTTPX logs the reason phrase before hooks can redact it.
        response.extensions.pop("reason_phrase", None)
        return response

    async def aclose(self) -> None:
        await self._transport.aclose()


class ForbiddenNetworkTransport(httpx.AsyncBaseTransport):
    """Physical HTTP transport guard blocking any outbound network access in fixture mode."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise RuntimeError(
            f"Physical network guard: outbound HTTP to {request.url.host!r} is forbidden in DATA_MODE=fixture."
        )


def _reject_nonfinite_json_constant(token: str) -> Any:
    raise TailGuardDataError(
        code="UPSTREAM_BAD_DATA",
        http_status=503,
        message=f"Non-finite JSON constant {token!r} is forbidden in upstream payload.",
    )


def _strict_json_loads(raw_text: str) -> Any:
    try:
        return json.loads(raw_text, parse_float=Decimal, parse_constant=_reject_nonfinite_json_constant)
    except TailGuardDataError:
        raise
    except (ValueError, ArithmeticError, RecursionError):
        raise TailGuardDataError(
            code="UPSTREAM_BAD_DATA",
            http_status=503,
            message="Upstream returned invalid JSON.",
        ) from None


def _validate_page(page: int) -> int:
    if isinstance(page, bool) or not isinstance(page, int) or page < 1 or page > 10:
        raise TailGuardDataError(
            code="VALIDATION_ERROR",
            http_status=422,
            message="Query parameter 'page' must be an integer between 1 and 10.",
        )
    return page


def _validate_solana_param(value: Any, field_name: str) -> str:
    try:
        return validate_solana_address(value, field_name)
    except ValueError as exc:
        raise TailGuardDataError(
            code="VALIDATION_ERROR",
            http_status=422,
            message=str(exc),
        ) from None


def _payload_contains_secret(value: Any, secrets: tuple[str, ...]) -> bool:
    """Recursively check parsed JSON strings for any credential or recognizable fragment."""
    if not secrets:
        return False
    if isinstance(value, str):
        return contains_secret_or_fragment(value, secrets)
    if isinstance(value, Mapping):
        return any(
            _payload_contains_secret(k, secrets) or _payload_contains_secret(v, secrets)
            for k, v in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(_payload_contains_secret(item, secrets) for item in value)
    return False


class CoinGeckoAnalystClient:
    """Async CoinGecko Analyst Solana data client supporting `live` and `fixture` modes."""

    def __init__(
        self,
        settings: DataSettings | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock_fn: Callable[[], datetime] | None = None,
        monotonic_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter_fn: Callable[[float], float] | None = None,
        cache: ModeIsolatedCache | None = None,
        rate_limiter: AsyncRateLimiter | None = None,
        base_backoff_s: float = 0.5,
    ) -> None:
        self.settings: DataSettings = settings or DataSettings.from_env()
        self._clock_fn: Callable[[], datetime] = clock_fn or (lambda: datetime.now(UTC))
        self._sleep_fn = sleep_fn
        self._base_backoff_s = base_backoff_s
        self._jitter_fn: Callable[[float], float] = jitter_fn or (
            lambda base: random.uniform(0.0, 0.25 * base)
        )

        # Install zero-leakage log filter bound to all configured secrets (primary + fallback).
        self._log_filter = SecretRedactingFilter(self.settings.get_known_secrets)
        logger.addFilter(self._log_filter)

        self.cache: ModeIsolatedCache = cache or ModeIsolatedCache(clock_fn=self._clock_fn)
        self.rate_limiter: AsyncRateLimiter = rate_limiter or AsyncRateLimiter(
            requests_per_minute=self.settings.requests_per_minute,
            burst_size=self.settings.burst_size,
            max_concurrency=self.settings.max_concurrency,
            monotonic_fn=monotonic_fn,
            sleep_fn=sleep_fn,
        )
        self.fixtures = FixtureDataSource(self.settings.fixture_dir)

        self._http_client: httpx.AsyncClient | None
        if self.settings.data_mode == "fixture":
            # Physical network lock: do not even construct an HTTP client in fixture mode.
            self._http_client = None
        else:
            self._http_client = httpx.AsyncClient(
                base_url=COINGECKO_PRO_BASE_URL,
                timeout=httpx.Timeout(self.settings.timeout_s),
                transport=_SafeLoggingTransport(transport),
                follow_redirects=False,
                trust_env=False,
            )
        self._last_live_reachable: bool | None = None

    def now_utc(self) -> datetime:
        """Return current UTC timestamp from the injected clock."""
        return ensure_utc_datetime(self._clock_fn())

    async def aclose(self) -> None:
        """Close underlying HTTP client resources."""
        logger.removeFilter(self._log_filter)
        if self._http_client is not None:
            await self._http_client.aclose()

    async def __aenter__(self) -> CoinGeckoAnalystClient:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    def health_status(self) -> HealthStatus:
        """Return current configuration/health state without triggering upstream calls or exposing keys."""
        if self.settings.data_mode == "fixture":
            return HealthStatus(
                status="ok",
                mode="fixture",
                key_configured=self.settings.key_configured,
                provider_reachable=None,
            )

        if not self.settings.key_configured:
            return HealthStatus(
                status="degraded",
                mode="live",
                key_configured=False,
                provider_reachable=None,
            )

        status = "degraded" if self._last_live_reachable is False else "ok"
        return HealthStatus(
            status=status,
            mode="live",
            key_configured=True,
            provider_reachable=self._last_live_reachable,
        )

    def _ensure_ready_for_mode(self) -> None:
        """Fail closed in `live` mode if API key is missing; never downgrade to `fixture`."""
        if self.settings.data_mode == "live":
            self.settings.require_live_api_key()

    def _build_source_meta(self, fetched_at_utc: datetime, *, stale: bool = False) -> SourceMeta:
        now = self.now_utc()
        age_s = max(0.0, (now - fetched_at_utc).total_seconds())
        return SourceMeta(
            provider="coingecko",
            mode=self.settings.data_mode,
            fetched_at_utc=fetched_at_utc,
            stale=stale or (age_s > self.settings.risk_max_snapshot_age_s),
            snapshot_age_s=age_s,
        )

    def _secrets_tuple(self) -> tuple[str, ...]:
        return self.settings.get_known_secrets()

    def _map_http_error_response(self, response: httpx.Response) -> TailGuardDataError:
        status = response.status_code
        secrets = self._secrets_tuple()
        retry_wait = parse_retry_after_seconds(
            response.headers.get("Retry-After"),
            now_utc=self.now_utc(),
        )
        retry_after_s = math.ceil(retry_wait) if retry_wait is not None else None

        if status == 404:
            return TailGuardDataError(
                code="POOL_NOT_FOUND",
                http_status=404,
                message="Requested Solana pool or token was not found upstream.",
                secrets_to_redact=secrets,
            )
        if status in (400, 422):
            return TailGuardDataError(
                code="VALIDATION_ERROR",
                http_status=422,
                message=f"Upstream rejected query parameters (HTTP {status}).",
                secrets_to_redact=secrets,
            )
        if status == 401:
            self._last_live_reachable = False
            return TailGuardDataError(
                code="UPSTREAM_AUTH",
                http_status=503,
                message="CoinGecko Pro API authentication failed (HTTP 401).",
                secrets_to_redact=secrets,
            )
        if status in (402, 403):
            self._last_live_reachable = False
            body_preview = response.text[:300].lower() if response.text else ""
            is_plan_error = status == 402 or any(
                kw in body_preview for kw in ("plan", "tier", "upgrade", "subscription", "analyst")
            )
            return TailGuardDataError(
                code="UPSTREAM_PLAN" if is_plan_error else "UPSTREAM_AUTH",
                http_status=503,
                message=(
                    "CoinGecko API plan does not permit this on-chain endpoint."
                    if is_plan_error
                    else "CoinGecko Pro API access forbidden (HTTP 403)."
                ),
                secrets_to_redact=secrets,
            )
        if status == 429:
            return TailGuardDataError(
                code="UPSTREAM_RATE_LIMIT",
                http_status=503,
                message="CoinGecko upstream rate limit exceeded (HTTP 429).",
                retry_after_s=retry_after_s,
                secrets_to_redact=secrets,
            )

        self._last_live_reachable = False
        return TailGuardDataError(
            code="UPSTREAM_UNAVAILABLE",
            http_status=503,
            message=f"CoinGecko upstream unavailable (HTTP {status}).",
            retry_after_s=retry_after_s,
            secrets_to_redact=secrets,
        )

    async def _request_live_json(
        self,
        path: str,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute rate-limited live GET with Retry-After / exponential backoff and zero key leakage."""
        if self.settings.data_mode == "fixture" or self._http_client is None:
            raise RuntimeError(
                "Physical network guard: outbound HTTP is strictly forbidden in DATA_MODE=fixture."
            )
        headers = self.settings.build_upstream_headers()
        clean_params = {k: str(v) for k, v in (params or {}).items() if v is not None}
        secrets = self._secrets_tuple()
        max_attempts = 1 + self.settings.max_retries

        for attempt in range(max_attempts):
            has_next_attempt = (attempt + 1) < max_attempts
            retry_delay_s: float | None = None
            last_error: TailGuardDataError | None = None

            async with self.rate_limiter.slot():
                try:
                    response = await self._http_client.get(
                        path,
                        params=clean_params,
                        headers=headers,
                        extensions={"trace": _scrub_http_trace},
                    )
                except (UnicodeError, httpx.LocalProtocolError):
                    self._last_live_reachable = False
                    raise TailGuardDataError(
                        code="UPSTREAM_AUTH",
                        http_status=503,
                        message="Invalid or non-ASCII upstream authentication header.",
                        secrets_to_redact=secrets,
                    ) from None
                except httpx.TimeoutException:
                    self._last_live_reachable = False
                    last_error = TailGuardDataError(
                        code="UPSTREAM_UNAVAILABLE",
                        http_status=503,
                        message="Timed out waiting for CoinGecko upstream response.",
                        secrets_to_redact=secrets,
                    )
                    if has_next_attempt:
                        retry_delay_s = self._compute_backoff(attempt)
                except httpx.HTTPError as exc:
                    self._last_live_reachable = False
                    last_error = TailGuardDataError(
                        code="UPSTREAM_UNAVAILABLE",
                        http_status=503,
                        message=f"CoinGecko transport failure: {type(exc).__name__}.",
                        secrets_to_redact=secrets,
                    )
                    if has_next_attempt:
                        retry_delay_s = self._compute_backoff(attempt)
                else:
                    if response.status_code == 200:
                        self._last_live_reachable = True
                        if contains_secret_or_fragment(response.text, secrets):
                            raise TailGuardDataError(
                                code="UPSTREAM_BAD_DATA",
                                http_status=503,
                                message="Upstream payload rejected due to credential reflection.",
                                secrets_to_redact=secrets,
                            )
                        parsed = _strict_json_loads(response.text)
                        if not isinstance(parsed, dict):
                            raise TailGuardDataError(
                                code="UPSTREAM_BAD_DATA",
                                http_status=503,
                                message="Upstream top-level JSON payload must be an object.",
                                secrets_to_redact=secrets,
                            )
                        if _payload_contains_secret(parsed, secrets):
                            raise TailGuardDataError(
                                code="UPSTREAM_BAD_DATA",
                                http_status=503,
                                message="Upstream payload rejected due to credential reflection.",
                                secrets_to_redact=secrets,
                            )
                        return parsed

                    mapped_err = self._map_http_error_response(response)
                    is_retryable = response.status_code == 429 or response.status_code >= 500
                    if not (is_retryable and has_next_attempt):
                        raise mapped_err

                    last_error = mapped_err
                    header_wait = parse_retry_after_seconds(
                        response.headers.get("Retry-After"),
                        now_utc=self.now_utc(),
                    )
                    if header_wait is not None:
                        if header_wait > MAX_AUTO_RETRY_SLEEP_S:
                            raise mapped_err
                        retry_delay_s = header_wait
                    else:
                        retry_delay_s = self._compute_backoff(attempt)

            if retry_delay_s is not None and has_next_attempt:
                logger.warning(
                    "Retrying CoinGecko request %s after %.2fs (attempt %d/%d).",
                    path,
                    retry_delay_s,
                    attempt + 1,
                    max_attempts,
                )
                await self._sleep_fn(retry_delay_s)
                continue

            if last_error is not None:
                raise last_error

        raise TailGuardDataError(
            code="UPSTREAM_UNAVAILABLE",
            http_status=503,
            message="Exhausted CoinGecko retry attempts.",
            secrets_to_redact=secrets,
        )

    def _compute_backoff(self, attempt: int) -> float:
        exp = self._base_backoff_s * (2**attempt)
        jitter = max(0.0, float(self._jitter_fn(self._base_backoff_s)))
        return min(exp + jitter, MAX_AUTO_RETRY_SLEEP_S)

    async def _fetch_cached_json(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        ttl_s: float,
        max_stale_s: float | None = None,
        allow_stale_on_error: bool = True,
        apply_snapshot_age_gate: bool = True,
    ) -> tuple[dict[str, Any], SourceMeta]:
        """Fetch raw JSON payload through mode-isolated single-flight cache."""
        self._ensure_ready_for_mode()
        secrets = self._secrets_tuple()
        if contains_secret_or_fragment(path, secrets) or any(
            contains_secret_or_fragment(str(key), secrets)
            or contains_secret_or_fragment(str(value), secrets)
            for key, value in (params or {}).items()
            if value is not None
        ):
            raise TailGuardDataError(
                code="VALIDATION_ERROR",
                message="Request parameters cannot contain configured credentials.",
            )
        try:
            cache_key = CacheKey.build(
                mode=self.settings.data_mode,
                path=path,
                params=params,
            )
        except ValueError:
            raise TailGuardDataError(
                code="VALIDATION_ERROR", message="Invalid request path or query parameters."
            ) from None

        async def _load() -> dict[str, Any]:
            if self.settings.data_mode == "fixture":
                return self.fixtures.dispatch(path, params)
            return await self._request_live_json(path, params)

        payload, meta = await self.cache.get_or_fetch(
            cache_key,
            ttl_s=ttl_s,
            max_stale_s=max_stale_s,
            allow_stale_on_error=allow_stale_on_error,
            fetcher=_load,
        )
        source = SourceMeta(
            provider="coingecko",
            mode=self.settings.data_mode,
            fetched_at_utc=meta.fetched_at_utc,
            stale=meta.stale_fallback
            or (apply_snapshot_age_gate and meta.age_s > self.settings.risk_max_snapshot_age_s),
            snapshot_age_s=meta.age_s,
        )
        return payload, source

    # ------------------------------------------------------------------
    # Public SPEC §2.1 Endpoints
    # ------------------------------------------------------------------

    async def verify_solana_network(self) -> NetworksResult:
        """Validate `solana` network availability via `/onchain/networks` (24h cache)."""
        payload, source = await self._fetch_cached_json(
            "/onchain/networks",
            params={"page": 1},
            ttl_s=self.settings.networks_ttl_s,
            max_stale_s=self.settings.networks_ttl_s,
            allow_stale_on_error=False,
            apply_snapshot_age_gate=False,
        )
        return parse_networks_payload(payload, source=source)

    async def get_top_pools(
        self,
        *,
        page: int = 1,
        sort: str = "h24_volume_usd_desc",
    ) -> PoolScanResult:
        """Fetch Solana top pools (`/onchain/networks/solana/pools`)."""
        valid_page = _validate_page(page)
        if sort not in ("h24_volume_usd_desc", "h24_tx_count_desc"):
            raise TailGuardDataError(
                code="VALIDATION_ERROR",
                http_status=422,
                message="Unsupported pool sort order.",
            )
        payload, source = await self._fetch_cached_json(
            f"/onchain/networks/{SOLANA_NETWORK_ID}/pools",
            params={
                "include": DEFAULT_POOL_INCLUDES,
                "page": valid_page,
                "sort": sort,
            },
            ttl_s=self.settings.snapshot_ttl_s,
            max_stale_s=self.settings.snapshot_max_stale_s,
            allow_stale_on_error=True,
        )
        result = parse_pool_list_payload(payload, view="top", page=valid_page, source=source)
        return result.with_evaluated_age(self.now_utc(), mark_stale=source.stale)

    async def get_new_pools(self, *, page: int = 1) -> PoolScanResult:
        """Fetch latest Solana pools (`/onchain/networks/solana/new_pools`)."""
        valid_page = _validate_page(page)
        payload, source = await self._fetch_cached_json(
            f"/onchain/networks/{SOLANA_NETWORK_ID}/new_pools",
            params={
                "include": DEFAULT_POOL_INCLUDES,
                "page": valid_page,
            },
            ttl_s=self.settings.snapshot_ttl_s,
            max_stale_s=self.settings.snapshot_max_stale_s,
            allow_stale_on_error=True,
        )
        result = parse_pool_list_payload(payload, view="new", page=valid_page, source=source)
        return result.with_evaluated_age(self.now_utc(), mark_stale=source.stale)

    async def search_pools(self, query: str, *, page: int = 1) -> PoolScanResult:
        """Search Solana pools by name, symbol, or address (`/onchain/search/pools`)."""
        valid_page = _validate_page(page)
        cleaned_query = query.strip() if isinstance(query, str) else ""
        if len(cleaned_query) < 2 or len(cleaned_query) > 80:
            raise TailGuardDataError(
                code="VALIDATION_ERROR",
                http_status=422,
                message="Search 'query' must be between 2 and 80 characters.",
            )
        payload, source = await self._fetch_cached_json(
            "/onchain/search/pools",
            params={
                "query": cleaned_query,
                "network": SOLANA_NETWORK_ID,
                "include": DEFAULT_POOL_INCLUDES,
                "page": valid_page,
            },
            ttl_s=self.settings.snapshot_ttl_s,
            max_stale_s=self.settings.snapshot_max_stale_s,
            allow_stale_on_error=True,
        )
        result = parse_pool_list_payload(payload, view="search", page=valid_page, source=source)
        return result.with_evaluated_age(self.now_utc(), mark_stale=source.stale)

    async def get_token_pools(self, mint: str, *, page: int = 1) -> PoolScanResult:
        """Fetch pools for a Solana token mint (`/onchain/networks/solana/tokens/{mint}/pools`)."""
        valid_page = _validate_page(page)
        valid_mint = _validate_solana_param(mint, "mint")
        payload, source = await self._fetch_cached_json(
            f"/onchain/networks/{SOLANA_NETWORK_ID}/tokens/{valid_mint}/pools",
            params={
                "include": DEFAULT_POOL_INCLUDES,
                "page": valid_page,
            },
            ttl_s=self.settings.snapshot_ttl_s,
            max_stale_s=self.settings.snapshot_max_stale_s,
            allow_stale_on_error=True,
        )
        result = parse_pool_list_payload(
            payload,
            view="mint",
            page=valid_page,
            source=source,
            requested_mint=valid_mint,
        )
        return result.with_evaluated_age(self.now_utc(), mark_stale=source.stale)

    async def scan_pools(
        self,
        *,
        view: ScanView = "top",
        page: int = 1,
        query: str | None = None,
        mint: str | None = None,
    ) -> PoolScanResult:
        """Unified dispatcher for SPEC §4.1 `GET /api/pools`."""
        if view == "top":
            return await self.get_top_pools(page=page)
        if view == "new":
            return await self.get_new_pools(page=page)
        if view == "search":
            if query is None:
                raise TailGuardDataError(
                    code="VALIDATION_ERROR",
                    http_status=422,
                    message="Parameter 'query' is required when view='search'.",
                )
            return await self.search_pools(query, page=page)
        if view == "mint":
            if mint is None:
                raise TailGuardDataError(
                    code="VALIDATION_ERROR",
                    http_status=422,
                    message="Parameter 'mint' is required when view='mint'.",
                )
            return await self.get_token_pools(mint, page=page)
        raise TailGuardDataError(
            code="VALIDATION_ERROR",
            http_status=422,
            message="Unsupported scan view; expected 'top', 'new', 'search', or 'mint'.",
        )

    async def get_pool(
        self,
        pool_address: str,
        *,
        selected_mint: str | None = None,
    ) -> PoolDetailResult:
        """Fetch single Solana pool detail (`/onchain/networks/solana/pools/{pool_address}`)."""
        valid_pool = _validate_solana_param(pool_address, "pool_address")
        valid_mint = (
            _validate_solana_param(selected_mint, "selected_mint")
            if selected_mint is not None
            else None
        )
        payload, source = await self._fetch_cached_json(
            f"/onchain/networks/{SOLANA_NETWORK_ID}/pools/{valid_pool}",
            params={"include": DEFAULT_POOL_INCLUDES},
            ttl_s=self.settings.snapshot_ttl_s,
            max_stale_s=self.settings.snapshot_max_stale_s,
            allow_stale_on_error=True,
        )
        detail = parse_single_pool_payload(
            payload,
            source=source,
            selected_mint=valid_mint,
            expected_pool_address=valid_pool,
        )
        return detail.with_evaluated_age(self.now_utc(), mark_stale=source.stale)

    async def get_daily_ohlcv(
        self,
        pool_address: str,
        *,
        selected_mint: str,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int = 1000,
        token_side: TokenSide | None = None,
    ) -> OhlcvSeriesResult:
        """Fetch completed daily UTC OHLCV bars with backward pagination and zero incomplete bars.

        Enforces SPEC §2.1 & §4.1 rules:
        - Resolves `token=base|quote` strictly from `selected_mint`'s side in the pool.
        - Caps per-request `limit <= 1000` and sets initial `before_timestamp` to at most
          `UTC today 00:00:00 - 1s` (never including today's in-progress candle).
        - Pages backward via `before_timestamp = earliest_ts - 1` across 6-month windows,
          deduplicates by `day_utc`, filters `[start_date, end_date)`, and sorts ascending.
        """
        self._ensure_ready_for_mode()
        valid_pool = _validate_solana_param(pool_address, "pool_address")
        valid_mint = _validate_solana_param(selected_mint, "selected_mint")

        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > 1000:
            raise TailGuardDataError(
                code="VALIDATION_ERROR",
                http_status=422,
                message="OHLCV 'limit' must be an integer between 1 and 1000.",
            )

        now_dt = self.now_utc()
        today_utc = now_dt.date()

        if end_date is not None and end_date > today_utc:
            raise TailGuardDataError(
                code="VALIDATION_ERROR",
                http_status=422,
                message="end_date must not be later than current UTC date.",
            )
        if start_date is not None and end_date is not None:
            if end_date <= start_date:
                raise TailGuardDataError(
                    code="VALIDATION_ERROR",
                    http_status=422,
                    message="end_date must be strictly after start_date.",
                )
            if (end_date - start_date).days > 730:
                raise TailGuardDataError(
                    code="VALIDATION_ERROR",
                    http_status=422,
                    message="Requested OHLCV date range cannot exceed 730 days.",
                )

        if token_side is not None and token_side not in ("base", "quote"):
            raise TailGuardDataError(
                code="VALIDATION_ERROR",
                http_status=422,
                message="Invalid token_side; expected 'base' or 'quote'.",
            )

        pool_detail = await self.get_pool(valid_pool, selected_mint=valid_mint)
        resolved_side: TokenSide = pool_detail.pool.selected_side
        if token_side is not None and token_side != resolved_side:
            raise TailGuardDataError(
                code="MINT_MISMATCH",
                http_status=422,
                message="Requested token_side does not match selected_mint side in the pool.",
            )

        today_midnight_ts = int(
            datetime(today_utc.year, today_utc.month, today_utc.day, tzinfo=UTC).timestamp()
        )
        max_completed_cutoff_ts = today_midnight_ts - 1
        recent_day_start_ts = today_midnight_ts - 86400

        if end_date is not None:
            end_midnight_ts = int(
                datetime(end_date.year, end_date.month, end_date.day, tzinfo=UTC).timestamp()
            )
            cursor_before_ts = min(max_completed_cutoff_ts, end_midnight_ts - 1)
        else:
            cursor_before_ts = max_completed_cutoff_ts

        by_day: dict[date, Candle] = {}
        earliest_fetched_at: datetime | None = None
        any_stale = False
        per_page_limit = min(limit, 1000)

        for _ in range(MAX_OHLCV_PAGES):
            if cursor_before_ts <= 0:
                break

            page_ttl_s = (
                self.settings.recent_ohlcv_ttl_s
                if cursor_before_ts >= recent_day_start_ts
                else self.settings.ohlcv_ttl_s
            )

            payload, page_source = await self._fetch_cached_json(
                f"/onchain/networks/{SOLANA_NETWORK_ID}/pools/{valid_pool}/ohlcv/day",
                params={
                    "aggregate": 1,
                    "currency": "usd",
                    "token": resolved_side,
                    "limit": per_page_limit,
                    "before_timestamp": cursor_before_ts,
                    "include_empty_intervals": "false",
                },
                ttl_s=page_ttl_s,
                max_stale_s=self.settings.ohlcv_ttl_s * 7,
                allow_stale_on_error=True,
                apply_snapshot_age_gate=False,
            )

            if earliest_fetched_at is None or page_source.fetched_at_utc < earliest_fetched_at:
                earliest_fetched_at = page_source.fetched_at_utc
            if page_source.stale:
                any_stale = True

            page_candles, earliest_ts, raw_count = parse_ohlcv_page_payload(
                payload,
                today_utc=today_utc,
                cutoff_day=end_date,
            )

            for candle in page_candles:
                if candle.day_utc not in by_day:
                    by_day[candle.day_utc] = candle

            if raw_count == 0 or earliest_ts is None:
                break

            earliest_day = datetime.fromtimestamp(earliest_ts, tz=UTC).date()
            if start_date is not None and earliest_day <= start_date:
                break
            if start_date is None and len(by_day) >= limit:
                break

            next_before_ts = earliest_ts - 1
            if next_before_ts >= cursor_before_ts:
                break
            cursor_before_ts = next_before_ts

        sorted_candles = sorted(by_day.values(), key=lambda c: c.day_utc)
        if start_date is not None:
            sorted_candles = [c for c in sorted_candles if c.day_utc >= start_date]
        if end_date is not None:
            sorted_candles = [c for c in sorted_candles if c.day_utc < end_date]
        if start_date is None and len(sorted_candles) > limit:
            sorted_candles = sorted_candles[-limit:]

        final_fetched_at = earliest_fetched_at or now_dt
        age_s = max(0.0, (self.now_utc() - final_fetched_at).total_seconds())
        final_source = SourceMeta(
            provider="coingecko",
            mode=self.settings.data_mode,
            fetched_at_utc=final_fetched_at,
            stale=any_stale,
            snapshot_age_s=age_s,
        )

        return OhlcvSeriesResult(
            pool_address=valid_pool,
            selected_mint=valid_mint,
            token_side=resolved_side,
            candles=sorted_candles,
            source=final_source,
        )
