"""Granular edge-case tests for upstream error mapping, OHLCV/networks cache, and schema invariants."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest
from pydantic import ValidationError

from src.config import DataSettings
from src.data.cache import CacheKey
from src.data.client import CoinGeckoAnalystClient
from src.data.errors import TailGuardDataError
from src.schemas import Candle
from tests.conftest import FrozenClock


async def test_upstream_status_code_mapping_403_plan_404_and_timeout(
    frozen_clock: FrozenClock,
    fixture_manifest: dict,
) -> None:
    """Verify 403 plan restriction -> UPSTREAM_PLAN, 404 -> POOL_NOT_FOUND, timeout -> UPSTREAM_UNAVAILABLE."""
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    secret_key = "CG-TEST-PLAN-SECRET-KEY"
    settings = DataSettings.from_env(
        {"DATA_MODE": "live", "COINGECKO_API_KEY": secret_key},
        load_dotenv_file=False,
    )

    # 1. HTTP 403 mentioning plan/upgrade -> 503 UPSTREAM_PLAN (non-retryable)
    calls_403 = 0

    def _plan_403(request: httpx.Request) -> httpx.Response:
        nonlocal calls_403
        calls_403 += 1
        return httpx.Response(403, json={"status": {"error_message": "Upgrade your Analyst plan tier"}})

    async with CoinGeckoAnalystClient(
        settings,
        transport=httpx.MockTransport(_plan_403),
        clock_fn=frozen_clock.now_utc,
    ) as client_403:
        with pytest.raises(TailGuardDataError) as exc_plan:
            await client_403.get_top_pools()
        assert calls_403 == 1
        assert exc_plan.value.http_status == 503
        assert exc_plan.value.code == "UPSTREAM_PLAN"
        assert secret_key not in str(exc_plan.value.to_dict())

    # 2. HTTP 404 -> 404 POOL_NOT_FOUND (non-retryable)
    calls_404 = 0

    def _not_found_404(request: httpx.Request) -> httpx.Response:
        nonlocal calls_404
        calls_404 += 1
        return httpx.Response(404, json={"errors": [{"title": "Pool not found"}]})

    async with CoinGeckoAnalystClient(
        settings,
        transport=httpx.MockTransport(_not_found_404),
        clock_fn=frozen_clock.now_utc,
    ) as client_404:
        with pytest.raises(TailGuardDataError) as exc_404:
            await client_404.get_pool(pool_addr)
        assert calls_404 == 1
        assert exc_404.value.http_status == 404
        assert exc_404.value.code == "POOL_NOT_FOUND"

    # 3. Timeout -> retries once, raises 503 UPSTREAM_UNAVAILABLE with zero key leak
    calls_timeout = 0

    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls_timeout
        calls_timeout += 1
        raise httpx.ReadTimeout(f"Read timed out for {request.url}", request=request)

    async with CoinGeckoAnalystClient(
        settings,
        transport=httpx.MockTransport(_timeout_handler),
        clock_fn=frozen_clock.now_utc,
        monotonic_fn=frozen_clock.monotonic,
        sleep_fn=frozen_clock.async_sleep,
        jitter_fn=lambda _: 0.0,
    ) as client_to:
        with pytest.raises(TailGuardDataError) as exc_to:
            await client_to.get_new_pools()
        assert calls_timeout == 2
        assert exc_to.value.http_status == 503
        assert exc_to.value.code == "UPSTREAM_UNAVAILABLE"
        assert exc_to.value.__cause__ is None
        assert secret_key not in str(exc_to.value)
        assert client_to.health_status().status == "degraded"
        assert client_to.health_status().provider_reachable is False


async def test_networks_missing_solana_fails_closed(frozen_clock: FrozenClock) -> None:
    """SPEC §2.1: If /onchain/networks omits 'solana', raise 503 UPSTREAM_BAD_DATA (never switch chain)."""
    settings = DataSettings.from_env(
        {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-net-key"},
        load_dotenv_file=False,
    )

    def _eth_only(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "eth", "type": "network"}]})

    async with CoinGeckoAnalystClient(
        settings,
        transport=httpx.MockTransport(_eth_only),
        clock_fn=frozen_clock.now_utc,
    ) as client:
        with pytest.raises(TailGuardDataError) as exc_info:
            await client.verify_solana_network()
        assert exc_info.value.http_status == 503
        assert exc_info.value.code == "UPSTREAM_BAD_DATA"


async def test_pool_fee_conversion_and_assumed_fallback(
    frozen_clock: FrozenClock,
    fixture_manifest: dict,
) -> None:
    """SPEC #8 (data layer): pool_fee_percentage converts to bps (0.30% -> 30 bps); null defaults to 30 bps 'assumed'."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    pools = fixture_manifest["pools"]
    mints = fixture_manifest["mints"]

    async with CoinGeckoAnalystClient(settings, clock_fn=frozen_clock.now_utc) as client:
        explicit_fee = await client.get_pool(
            pools["MID_NVDAX_USDC_ORCA"], selected_mint=mints["NVDAX_PRIMARY"]
        )
        assert explicit_fee.pool.fee_bps == Decimal("30")
        assert explicit_fee.pool.fee_source == "pool"
        assert "ASSUMED_POOL_FEE" not in explicit_fee.pool.data_flags

        assumed_fee = await client.get_pool(
            pools["MID_NVDAX_SOL_RAYDIUM"], selected_mint=mints["NVDAX_PRIMARY"]
        )
        assert assumed_fee.pool.fee_bps == Decimal("30")
        assert assumed_fee.pool.fee_source == "assumed"
        assert "ASSUMED_POOL_FEE" in assumed_fee.pool.data_flags


def test_cache_key_query_canonicalization_and_distinct_query_separation() -> None:
    """Reordered identical query params share a CacheKey; distinct params or modes never collide."""
    k1 = CacheKey.build(mode="live", path="/onchain/search/pools", params={"page": 1, "query": "NVDAx"})
    k2 = CacheKey.build(mode="live", path="/onchain/search/pools", params={"query": "NVDAx", "page": "1"})
    k_diff_query = CacheKey.build(
        mode="live", path="/onchain/search/pools", params={"query": "SPYx", "page": 1}
    )
    k_diff_mode = CacheKey.build(
        mode="fixture", path="/onchain/search/pools", params={"page": 1, "query": "NVDAx"}
    )

    assert k1 == k2
    assert k1 != k_diff_query
    assert k1 != k_diff_mode


def test_candle_ohlc_invariant_and_strict_json_serialization() -> None:
    """Candle enforces low <= min(open, close) <= max(open, close) <= high and finite Decimal strings."""
    valid = Candle(
        day_utc=date(2026, 11, 30),
        open_usd=Decimal("10.00"),
        high_usd=Decimal("12.50"),
        low_usd=Decimal("9.80"),
        close_usd=Decimal("11.25"),
        volume_usd=Decimal("0"),
    )
    parsed = json.loads(valid.model_dump_json())
    assert parsed["open_usd"] == "10"
    assert parsed["close_usd"] == "11.25"
    assert parsed["volume_usd"] == "0"

    with pytest.raises(ValidationError):
        Candle(
            day_utc=date(2026, 11, 30),
            open_usd=Decimal("10.00"),
            high_usd=Decimal("10.50"),
            low_usd=Decimal("10.20"),  # Invalid: low > open!
            close_usd=Decimal("10.40"),
            volume_usd=Decimal("100"),
        )


async def test_fixture_unknown_pool_and_mint_return_404(frozen_clock: FrozenClock) -> None:
    """Unknown valid base58 pool or mint returns 404 POOL_NOT_FOUND in fixture mode."""
    unknown_base58 = "11111111111111111111111111111111"
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    async with CoinGeckoAnalystClient(settings, clock_fn=frozen_clock.now_utc) as client:
        with pytest.raises(TailGuardDataError) as exc_pool:
            await client.get_pool(unknown_base58)
        assert exc_pool.value.http_status == 404
        assert exc_pool.value.code == "POOL_NOT_FOUND"

        with pytest.raises(TailGuardDataError) as exc_mint:
            await client.get_token_pools(unknown_base58)
        assert exc_mint.value.http_status == 404
        assert exc_mint.value.code == "POOL_NOT_FOUND"
