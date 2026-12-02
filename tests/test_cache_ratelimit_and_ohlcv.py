"""Tests for single-flight caching, mode isolation, >120s staleness guard, 429 Retry-After, concurrency, and OHLCV."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime
from typing import Any

import httpx
import pytest

from src.config import DataSettings
from src.data.cache import ModeIsolatedCache
from src.data.client import CoinGeckoAnalystClient
from src.data.errors import TailGuardDataError
from src.data.rate_limiter import parse_retry_after_seconds
from tests.conftest import FrozenClock


def _sample_pool_payload(pool_addr: str, base_mint: str, quote_mint: str, price: str = "138.50") -> dict[str, Any]:
    return {
        "data": {
            "id": f"solana_{pool_addr}",
            "type": "pool",
            "attributes": {
                "address": pool_addr,
                "name": "NVDAx / USDC",
                "base_token_price_usd": price,
                "quote_token_price_usd": "1.0000",
                "pool_fee_percentage": "0.30",
                "reserve_in_usd": "185000.00",
                "volume_usd": {"h24": "96400.00"},
            },
            "relationships": {
                "base_token": {"data": {"id": f"solana_{base_mint}", "type": "token"}},
                "quote_token": {"data": {"id": f"solana_{quote_mint}", "type": "token"}},
                "dex": {"data": {"id": "orca", "type": "dex"}},
            },
        },
        "included": [
            {
                "id": f"solana_{base_mint}",
                "type": "token",
                "attributes": {"address": base_mint, "symbol": "NVDAx", "name": "NVDAx"},
            },
            {
                "id": f"solana_{quote_mint}",
                "type": "token",
                "attributes": {"address": quote_mint, "symbol": "USDC", "name": "USD Coin"},
            },
        ],
    }


async def test_cache_hit_and_singleflight(
    frozen_clock: FrozenClock,
    fixture_manifest: dict,
) -> None:
    """SPEC #15: Concurrent and repeated same-key queries within 30s TTL invoke upstream only once."""
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    base_mint = fixture_manifest["mints"]["NVDAX_PRIMARY"]
    quote_mint = fixture_manifest["mints"]["USDC"]

    upstream_calls = 0

    async def _slow_handler(request: httpx.Request) -> httpx.Response:
        nonlocal upstream_calls
        upstream_calls += 1
        await asyncio.sleep(0.01)
        return httpx.Response(200, json=_sample_pool_payload(pool_addr, base_mint, quote_mint))

    settings = DataSettings.from_env(
        {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-sf-key"},
        load_dotenv_file=False,
    )
    async with CoinGeckoAnalystClient(
        settings,
        transport=httpx.MockTransport(_slow_handler),
        clock_fn=frozen_clock.now_utc,
        monotonic_fn=frozen_clock.monotonic,
    ) as client:
        # Fire 8 concurrent identical pool requests -> single-flight must coalesce to 1 call
        results = await asyncio.gather(
            *[client.get_pool(pool_addr, selected_mint=base_mint) for _ in range(8)]
        )
        assert upstream_calls == 1
        assert all(r.pool.price_usd == Decimal("138.5") for r in results)

        # Advance 20s (< 30s TTL) -> still hits fresh cache and tracks snapshot_age_s == 20
        frozen_clock.advance(20.0)
        cached = await client.get_pool(pool_addr, selected_mint=base_mint)
        assert upstream_calls == 1
        assert cached.pool.snapshot_age_s == pytest.approx(20.0)
        assert cached.pool.is_stale is False
        assert cached.source.stale is False


async def test_cache_expiry_and_mode_isolation(
    frozen_clock: FrozenClock,
    fixture_manifest: dict,
) -> None:
    """SPEC #16: TTL expiry triggers re-fetch; fixture and live caches never cross-contaminate."""
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    base_mint = fixture_manifest["mints"]["NVDAX_PRIMARY"]
    quote_mint = fixture_manifest["mints"]["USDC"]

    shared_cache = ModeIsolatedCache(clock_fn=frozen_clock.now_utc)
    live_calls = 0

    def _live_handler(request: httpx.Request) -> httpx.Response:
        nonlocal live_calls
        live_calls += 1
        if request.url.path == "/api/v3/onchain/networks":
            return httpx.Response(200, json={"data": [{"id": "solana", "type": "network"}]})
        price = "200.00" if live_calls == 1 else "205.00"
        return httpx.Response(200, json=_sample_pool_payload(pool_addr, base_mint, quote_mint, price=price))

    fix_settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    live_settings = DataSettings.from_env(
        {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-iso-key"},
        load_dotenv_file=False,
    )

    async with (
        CoinGeckoAnalystClient(
            fix_settings,
            cache=shared_cache,
            clock_fn=frozen_clock.now_utc,
            monotonic_fn=frozen_clock.monotonic,
            sleep_fn=frozen_clock.async_sleep,
        ) as fix_client,
        CoinGeckoAnalystClient(
            live_settings,
            transport=httpx.MockTransport(_live_handler),
            cache=shared_cache,
            clock_fn=frozen_clock.now_utc,
            monotonic_fn=frozen_clock.monotonic,
            sleep_fn=frozen_clock.async_sleep,
        ) as live_client,
    ):
        # Populate fixture cache first (fixture price is 138.50)
        fix_res = await fix_client.get_pool(pool_addr, selected_mint=base_mint)
        assert fix_res.pool.price_usd == Decimal("138.5")
        assert fix_res.source.mode == "fixture"
        assert shared_cache.namespace_size("fixture") == 1
        assert shared_cache.namespace_size("live") == 0

        # Live client sharing the exact same ModeIsolatedCache MUST NOT hit fixture entry!
        live_res1 = await live_client.get_pool(pool_addr, selected_mint=base_mint)
        assert live_calls == 1
        assert live_res1.pool.price_usd == Decimal("200")
        assert live_res1.source.mode == "live"
        assert shared_cache.namespace_size("live") == 1

        # Advance 31s (> 30s snapshot TTL) -> live client re-fetches and gets 205.00
        frozen_clock.advance(31.0)
        live_res2 = await live_client.get_pool(pool_addr, selected_mint=base_mint)
        assert live_calls == 2
        assert live_res2.pool.price_usd == Decimal("205")

        # Verify 24h (86400s) TTL for /onchain/networks
        await live_client.verify_solana_network()
        assert live_calls == 3
        frozen_clock.advance(3600.0)  # 1 hour < 24h -> still cached
        await live_client.verify_solana_network()
        assert live_calls == 3
        frozen_clock.advance(86400.0)  # Past 24h -> re-fetches
        await live_client.verify_solana_network()
        assert live_calls == 4


async def test_429_retry_after_and_stale_and_120s_freshness_guard(
    frozen_clock: FrozenClock,
    fixture_manifest: dict,
) -> None:
    """SPEC #17 & LT-03 §3.3: 429 respects Retry-After (max 1 retry), marks fallback stale, and flags >120s."""
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    base_mint = fixture_manifest["mints"]["NVDAX_PRIMARY"]
    quote_mint = fixture_manifest["mints"]["USDC"]

    # Verify HTTP-date Retry-After parsing as well as numeric seconds
    http_date_header = format_datetime(frozen_clock.now_utc() + timedelta(seconds=6), usegmt=True)
    assert parse_retry_after_seconds(http_date_header, now_utc=frozen_clock.now_utc()) == pytest.approx(6.0)

    # Case A: No prior cache, two consecutive 429s -> exactly 2 attempts (1 retry), sleeps Retry-After=4s, raises 503 with retry_after_s=9
    attempts = 0
    slept_durations: list[float] = []

    async def _recording_sleep(sec: float) -> None:
        slept_durations.append(sec)
        await frozen_clock.async_sleep(sec)

    def _always_429(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        header_val = "4" if attempts == 1 else "9"
        return httpx.Response(429, headers={"Retry-After": header_val}, json={"error": "rate limited"})

    settings = DataSettings.from_env(
        {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-429-key"},
        load_dotenv_file=False,
    )
    async with CoinGeckoAnalystClient(
        settings,
        transport=httpx.MockTransport(_always_429),
        clock_fn=frozen_clock.now_utc,
        monotonic_fn=frozen_clock.monotonic,
        sleep_fn=_recording_sleep,
        jitter_fn=lambda _: 0.0,
    ) as client_fail:
        with pytest.raises(TailGuardDataError) as exc_429:
            await client_fail.get_pool(pool_addr, selected_mint=base_mint)
        assert attempts == 2  # Initial + at most 1 retry
        assert slept_durations == [4.0]
        assert exc_429.value.http_status == 503
        assert exc_429.value.code == "UPSTREAM_RATE_LIMIT"
        assert exc_429.value.retry_after_s == 9

    # Case B: Snapshot cached at t=0; upstream later returns 503/429:
    # - At t=45s (>30s TTL, <=120s): served with source.stale=True, is_stale=False
    # - At t=130s (>120s, <=300s): served with source.stale=True, is_stale=True, "STALE_DATA" in data_flags
    # - At t=310s (>300s max stale): raises 503 UPSTREAM_UNAVAILABLE
    should_fail = False

    def _flaky_handler(request: httpx.Request) -> httpx.Response:
        if should_fail:
            return httpx.Response(503, json={"error": "maintenance"})
        return httpx.Response(200, json=_sample_pool_payload(pool_addr, base_mint, quote_mint))

    clock2 = FrozenClock(datetime(2026, 12, 2, 9, 0, 0, tzinfo=UTC))
    async with CoinGeckoAnalystClient(
        settings,
        transport=httpx.MockTransport(_flaky_handler),
        clock_fn=clock2.now_utc,
        monotonic_fn=clock2.monotonic,
        sleep_fn=clock2.async_sleep,
        jitter_fn=lambda _: 0.0,
    ) as client_stale:
        fresh = await client_stale.get_pool(pool_addr, selected_mint=base_mint)
        assert fresh.source.stale is False
        assert fresh.pool.is_stale is False
        t0 = fresh.source.fetched_at_utc

        should_fail = True
        clock2.advance(45.0)  # Retry backoff adds +0.5s -> age ~45.5s
        stale_scan_ok = await client_stale.get_pool(pool_addr, selected_mint=base_mint)
        assert stale_scan_ok.source.fetched_at_utc == t0
        assert stale_scan_ok.source.stale is True
        assert 45.0 <= stale_scan_ok.pool.snapshot_age_s <= 46.0
        assert stale_scan_ok.pool.is_stale is False
        assert "STALE_DATA" not in stale_scan_ok.pool.data_flags

        clock2.advance(85.0)  # Total age ~131s (> 120s risk cutoff!)
        expired_for_risk = await client_stale.get_pool(pool_addr, selected_mint=base_mint)
        assert expired_for_risk.source.fetched_at_utc == t0
        assert expired_for_risk.source.stale is True
        assert expired_for_risk.pool.snapshot_age_s > 120.0
        assert expired_for_risk.pool.is_stale is True
        assert "STALE_DATA" in expired_for_risk.pool.data_flags

        clock2.advance(200.0)  # Total age > 300s max stale retention -> must fail 503
        with pytest.raises(TailGuardDataError) as exc_unavail:
            await client_stale.get_pool(pool_addr, selected_mint=base_mint)
        assert exc_unavail.value.http_status == 503
        assert exc_unavail.value.code == "UPSTREAM_UNAVAILABLE"


async def test_rate_limiter_enforces_30rpm_burst5_and_max_concurrency_2(
    frozen_clock: FrozenClock,
) -> None:
    """LT-03 §3.3: Proactive client limiter caps concurrency <= 2 and throttles past burst 5 at 30 req/min."""
    in_flight = 0
    max_in_flight = 0

    async def _concurrent_handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.005)
        in_flight -= 1
        return httpx.Response(200, json={"data": [], "included": []})

    settings = DataSettings.from_env(
        {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-rl-key"},
        load_dotenv_file=False,
    )
    async with CoinGeckoAnalystClient(
        settings,
        transport=httpx.MockTransport(_concurrent_handler),
        clock_fn=frozen_clock.now_utc,
        monotonic_fn=frozen_clock.monotonic,
        sleep_fn=frozen_clock.async_sleep,
    ) as client:
        # Distinct queries prevent single-flight coalescing so all 7 hit the rate limiter
        queries = [f"token_{i}" for i in range(7)]
        await asyncio.gather(*[client.search_pools(q) for q in queries])

        assert max_in_flight <= 2
        assert client.rate_limiter.max_observed_concurrency <= 2
        assert client.rate_limiter.total_acquired == 7
        # Burst of 5 needed 0 bucket sleeps; 6th and 7th each waited 2.0s (30 req/min = 0.5/s)
        assert len(client.rate_limiter.sleep_History_s) == 2
        assert all(w == pytest.approx(2.0) for w in client.rate_limiter.sleep_History_s)


async def test_ohlcv_pagination_dedup_ascending_and_incomplete_candle_excluded(
    frozen_clock: FrozenClock,
    fixture_manifest: dict,
) -> None:
    """SPEC #18 & #19: Backward pagination via earliest_ts - 1, dedup ascending, and strict exclusion of UTC today."""
    pool_addr = fixture_manifest["pools"]["BLUECHIP_SOL_USDC"]
    sol_mint = fixture_manifest["mints"]["SOL"]
    usdc_mint = fixture_manifest["mints"]["USDC"]

    # 1. Verify quote-side token selection + multi-page (>180d) pagination in fixture mode
    fix_settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    async with CoinGeckoAnalystClient(fix_settings, clock_fn=frozen_clock.now_utc) as fix_client:
        quote_series = await fix_client.get_daily_ohlcv(
            pool_addr,
            selected_mint=usdc_mint,
            start_date=date(2026, 4, 10),
            end_date=date(2026, 12, 2),
        )
        assert quote_series.token_side == "quote"
        assert quote_series.candles[0].day_utc == date(2026, 4, 10)
        assert quote_series.candles[-1].day_utc == date(2026, 12, 1)  # 2026-12-02 excluded!
        assert all(
            quote_series.candles[i].day_utc < quote_series.candles[i + 1].day_utc
            for i in range(len(quote_series.candles) - 1)
        )

    # 2. Verify live MockTransport query params (`before_timestamp = earliest_ts - 1`) AND defense-in-depth
    # filtering even if upstream erroneously returns today's incomplete candle (2026-12-02 00:00:00Z)!
    today_midnight_ts = int(datetime(2026, 12, 2, 0, 0, 0, tzinfo=UTC).timestamp())
    seen_ohlcv_params: list[dict[str, str]] = []

    def _day_epoch(d: date) -> int:
        return int(datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=UTC).timestamp())

    def _paged_ohlcv_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/pools/{pool_addr}"):
            return httpx.Response(200, json=_sample_pool_payload(pool_addr, sol_mint, usdc_mint, price="186.40"))

        params = dict(request.url.params)
        seen_ohlcv_params.append(params)
        before_ts = int(params["before_timestamp"])

        if len(seen_ohlcv_params) == 1:
            # First page: deliberately inject today's incomplete bar (2026-12-02) + Dec 1 + Nov 30
            bars = [
                [today_midnight_ts, "190.0", "195.0", "188.0", "192.0", "50000"],
                [_day_epoch(date(2026, 12, 1)), "185.0", "191.0", "184.0", "190.0", "120000"],
                [_day_epoch(date(2026, 11, 30)), "180.0", "186.0", "179.0", "185.0", "110000"],
            ]
        else:
            assert before_ts == _day_epoch(date(2026, 11, 30)) - 1
            # Second page: includes overlapping Nov 30 (to test dedup) + Nov 29 + Nov 28
            bars = [
                [_day_epoch(date(2026, 11, 30)), "180.0", "186.0", "179.0", "185.0", "110000"],
                [_day_epoch(date(2026, 11, 29)), "178.0", "182.0", "177.0", "180.0", "95000"],
                [_day_epoch(date(2026, 11, 28)), "175.0", "179.0", "174.0", "178.0", "90000"],
            ]

        return httpx.Response(
            200,
            json={"data": {"id": "ohlcv_test", "type": "ohlcv", "attributes": {"ohlcv_list": bars}}},
        )

    live_settings = DataSettings.from_env(
        {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-ohlcv-key"},
        load_dotenv_file=False,
    )
    async with CoinGeckoAnalystClient(
        live_settings,
        transport=httpx.MockTransport(_paged_ohlcv_handler),
        clock_fn=frozen_clock.now_utc,
        monotonic_fn=frozen_clock.monotonic,
        sleep_fn=frozen_clock.async_sleep,
    ) as live_client:
        series = await live_client.get_daily_ohlcv(
            pool_addr,
            selected_mint=sol_mint,
            start_date=date(2026, 11, 28),
            end_date=date(2026, 12, 2),
        )

    # First page cutoff must be 2026-12-02 00:00:00 UTC minus 1 second!
    assert int(seen_ohlcv_params[0]["before_timestamp"]) == today_midnight_ts - 1
    assert seen_ohlcv_params[0]["token"] == "base"
    assert seen_ohlcv_params[0]["include_empty_intervals"] == "false"
    assert len(seen_ohlcv_params) == 2

    # Incomplete 2026-12-02 bar excluded, duplicate 2026-11-30 deduped, sorted ascending!
    returned_days = [c.day_utc for c in series.candles]
    assert returned_days == [
        date(2026, 11, 28),
        date(2026, 11, 29),
        date(2026, 11, 30),
        date(2026, 12, 1),
    ]
