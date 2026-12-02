"""Tests for deterministic offline fixture mode, Solana pool archetypes, schema normalization, and dispersion."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
import pytest

from src.config import PROJECT_ROOT, DataSettings
from src.data.client import CoinGeckoAnalystClient, ForbiddenNetworkTransport
from src.data.errors import TailGuardDataError
from src.data.parser import compute_cross_pool_dispersion
from tests.conftest import FrozenClock


def test_config_imports_in_clean_interpreter() -> None:
    """The public config and data exports must load without a circular import."""
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import src.config; from src.data import DataSettings; "
            "assert src.config.DataSettings is DataSettings",
        ],
        cwd=PROJECT_ROOT,
        check=True,
    )


async def test_fixture_without_key_or_network(
    frozen_clock: FrozenClock,
    fixture_manifest: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SPEC #1: fixture mode works with zero API key, zero network, frozen clock, and marks mode='fixture'."""
    def _forbid_http_client(*args: object, **kwargs: object) -> None:
        pytest.fail("httpx client must never be constructed or invoked in DATA_MODE=fixture")

    monkeypatch.setattr(httpx.AsyncClient, "__init__", _forbid_http_client)
    monkeypatch.setattr(httpx.Client, "__init__", _forbid_http_client)

    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    assert settings.key_configured is False

    async with CoinGeckoAnalystClient(
        settings,
        clock_fn=frozen_clock.now_utc,
        monotonic_fn=frozen_clock.monotonic,
        sleep_fn=frozen_clock.async_sleep,
    ) as client:
        # Prove HTTP client is None and direct live call is physically blocked
        assert client._http_client is None
        with pytest.raises(RuntimeError, match="forbidden in DATA_MODE=fixture"):
            await client._request_live_json("/onchain/networks")

        # Also verify ForbiddenNetworkTransport guard class directly
        transport_guard = ForbiddenNetworkTransport()
        with pytest.raises(RuntimeError, match="forbidden in DATA_MODE=fixture"):
            await transport_guard.handle_async_request(
                httpx.Request("GET", "https://pro-api.coingecko.com/api/v3/onchain/networks")
            )

        health = client.health_status()
        assert health.status == "ok"
        assert health.mode == "fixture"

        net = await client.verify_solana_network()
        assert net.solana_supported is True
        assert net.source.mode == "fixture"
        assert net.source.fetched_at_utc == datetime(2026, 12, 2, 8, 0, 0, tzinfo=UTC)
        assert net.source.attribution == "Data by Coingecko API"

        top = await client.get_top_pools()
        assert top.source.mode == "fixture"
        assert len(top.items) >= 8

        pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
        mint_addr = fixture_manifest["mints"]["NVDAX_PRIMARY"]
        detail = await client.get_pool(pool_addr, selected_mint=mint_addr)
        assert detail.source.mode == "fixture"
        assert detail.pool.source.fetched_at_utc == frozen_clock.now_utc()

        ohlcv = await client.get_daily_ohlcv(pool_addr, selected_mint=mint_addr)
        assert ohlcv.source.mode == "fixture"
        assert len(ohlcv.candles) == 245


async def test_fixture_dataset_covers_all_required_archetypes(
    frozen_clock: FrozenClock,
    fixture_manifest: dict,
) -> None:
    """LT-03 §3.4: Verify thin-liquidity, >=180d mid long-tail, >=180d bluechip/RWA, and dirty boundary pools."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    pools = fixture_manifest["pools"]
    mints = fixture_manifest["mints"]

    async with CoinGeckoAnalystClient(settings, clock_fn=frozen_clock.now_utc) as client:
        # 1. Ultra-thin liquidity pool
        thin = await client.get_pool(pools["THIN_MICRO_USDC"], selected_mint=mints["TGMICRO"])
        assert thin.pool.reserve_usd == Decimal("1850")
        assert thin.pool.fee_bps == Decimal("100")
        thin_ohlcv = await client.get_daily_ohlcv(
            pools["THIN_MICRO_USDC"], selected_mint=mints["TGMICRO"]
        )
        assert len(thin_ohlcv.candles) >= 180

        # 2. Active mid-liquidity long-tail pool (>= 180 consecutive daily candles)
        mid = await client.get_pool(pools["MID_NVDAX_USDC_ORCA"], selected_mint=mints["NVDAX_PRIMARY"])
        assert Decimal("10000") <= mid.pool.reserve_usd <= Decimal("1000000")
        assert mid.pool.volume_24h_usd >= Decimal("1000")
        mid_ohlcv = await client.get_daily_ohlcv(
            pools["MID_NVDAX_USDC_ORCA"], selected_mint=mints["NVDAX_PRIMARY"]
        )
        assert len(mid_ohlcv.candles) == 245
        # Verify consecutive calendar days without gaps from 2026-04-01 through 2026-12-01
        assert mid_ohlcv.candles[0].day_utc == date(2026, 4, 1)
        assert mid_ohlcv.candles[-1].day_utc == date(2026, 12, 1)
        assert (mid_ohlcv.candles[-1].day_utc - mid_ohlcv.candles[0].day_utc).days == 244

        # 3. High-liquidity blue-chip & Solana RWA benchmark pools (>= 180 daily candles)
        sol_pool = await client.get_pool(pools["BLUECHIP_SOL_USDC"], selected_mint=mints["SOL"])
        assert sol_pool.pool.reserve_usd == Decimal("28500000")
        assert sol_pool.pool.fee_bps == Decimal("5")
        sol_ohlcv = await client.get_daily_ohlcv(
            pools["BLUECHIP_SOL_USDC"], selected_mint=mints["SOL"]
        )
        assert len(sol_ohlcv.candles) == 245

        rwa_pool = await client.get_pool(pools["RWA_SPYX_USDC"], selected_mint=mints["SPYX_RWA"])
        assert rwa_pool.pool.reserve_usd == Decimal("820000")
        rwa_ohlcv = await client.get_daily_ohlcv(
            pools["RWA_SPYX_USDC"], selected_mint=mints["SPYX_RWA"]
        )
        assert len(rwa_ohlcv.candles) == 245

        # 4. Dirty / extreme boundary pools (zero/neg/null reserve, zero volume, gapped OHLCV)
        zero_res = await client.get_pool(pools["DIRTY_ZERO_RESERVE"], selected_mint=mints["DEADLP"])
        assert zero_res.pool.reserve_usd is None
        assert "NON_POSITIVE_RESERVE" in zero_res.pool.data_flags

        neg_res = await client.get_pool(pools["DIRTY_NEG_RESERVE"], selected_mint=mints["NEGLP"])
        assert neg_res.pool.reserve_usd is None
        assert "NON_POSITIVE_RESERVE" in neg_res.pool.data_flags

        null_res = await client.get_pool(pools["DIRTY_NULL_RESERVE"], selected_mint=mints["NULLLP"])
        assert null_res.pool.reserve_usd is None
        assert "MISSING_RESERVE" in null_res.pool.data_flags
        assert null_res.pool.fee_bps == Decimal("30")
        assert null_res.pool.fee_source == "assumed"

        gappy_pool = await client.get_pool(pools["DIRTY_GAPPY_ZEROVOL"], selected_mint=mints["GAPPY"])
        assert gappy_pool.pool.volume_24h_usd == Decimal("0")
        assert "ZERO_VOLUME_24H" in gappy_pool.pool.data_flags
        gappy_ohlcv = await client.get_daily_ohlcv(
            pools["DIRTY_GAPPY_ZEROVOL"], selected_mint=mints["GAPPY"]
        )
        # Gappy series intentionally omits missing days (no fillna(0)) and keeps explicit zero-volume bars
        assert 150 <= len(gappy_ohlcv.candles) < 220
        assert any(c.volume_usd == Decimal("0") for c in gappy_ohlcv.candles)


async def test_scan_maps_official_schema_and_skips_single_corrupt_row(
    frozen_clock: FrozenClock,
    fixture_manifest: dict,
) -> None:
    """SPEC #4: Official JSON:API schema maps accurately, skips corrupt row, and serializes Decimals as strings."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    async with CoinGeckoAnalystClient(settings, clock_fn=frozen_clock.now_utc) as client:
        top = await client.scan_pools(view="top", page=1)
        assert top.skipped_invalid_rows == 1
        assert len(top.items) == 8

        first = top.items[0]
        assert first.pool_address == fixture_manifest["pools"]["BLUECHIP_SOL_USDC"]
        assert first.base.mint == fixture_manifest["mints"]["SOL"]
        assert first.quote.mint == fixture_manifest["mints"]["USDC"]
        assert first.dex_id == "raydium"
        assert first.price_usd == Decimal("186.4")
        assert first.volume_24h_usd == Decimal("64200000")
        assert first.reserve_usd == Decimal("28500000")

        dumped = json.loads(top.model_dump_json())
        assert isinstance(dumped["items"][0]["price_usd"], str)
        assert dumped["items"][0]["price_usd"] == "186.4"
        assert dumped["items"][0]["reserve_usd"] == "28500000"
        assert dumped["source"]["fetched_at_utc"] == "2026-12-02T08:00:00Z"


async def test_duplicate_symbol_separate_mints_and_mint_mismatch(
    frozen_clock: FrozenClock,
    fixture_manifest: dict,
) -> None:
    """SPEC #5: Duplicate symbols with distinct mints are never merged; mismatched selected_mint raises 422."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    async with CoinGeckoAnalystClient(settings, clock_fn=frozen_clock.now_utc) as client:
        search_res = await client.scan_pools(view="search", query="NVDAx")
        nvdax_mints = {item.base.mint for item in search_res.items if item.base.symbol == "NVDAx"}
        assert fixture_manifest["mints"]["NVDAX_PRIMARY"] in nvdax_mints
        assert fixture_manifest["mints"]["NVDAX_DUPLICATE"] in nvdax_mints
        assert len(nvdax_mints) == 2

        with pytest.raises(TailGuardDataError) as exc_info:
            await client.get_pool(
                fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"],
                selected_mint=fixture_manifest["mints"]["NVDAX_DUPLICATE"],
            )
        assert exc_info.value.http_status == 422
        assert exc_info.value.code == "MINT_MISMATCH"


async def test_dispersion_not_bid_ask(
    frozen_clock: FrozenClock,
    fixture_manifest: dict,
) -> None:
    """SPEC #7: Cross-pool dispersion uses median formula for >=2 qualifying pools and null for <2."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    async with CoinGeckoAnalystClient(settings, clock_fn=frozen_clock.now_utc) as client:
        # NVDAx primary mint has 3 qualifying pools (138.10, 138.50, 139.05 -> median 138.50)
        mint_scan = await client.scan_pools(
            view="mint",
            mint=fixture_manifest["mints"]["NVDAX_PRIMARY"],
        )
        assert len(mint_scan.items) == 3
        expected_bps = Decimal("10000") * (Decimal("139.05") - Decimal("138.10")) / Decimal("138.50")
        for snap in mint_scan.items:
            assert snap.dispersion_pool_count == 3
            assert snap.dispersion_bps == expected_bps

        # Single-pool mint returns dispersion_bps=None and dispersion_pool_count=0
        single_mint_scan = await client.scan_pools(
            view="mint",
            mint=fixture_manifest["mints"]["SPYX_RWA"],
        )
        assert len(single_mint_scan.items) == 1
        assert single_mint_scan.items[0].dispersion_bps is None
        assert single_mint_scan.items[0].dispersion_pool_count == 0

        # Pool whose reserve < 10,000 does not qualify even if paired
        thin_scan = await client.scan_pools(
            view="mint",
            mint=fixture_manifest["mints"]["TGMICRO"],
        )
        assert thin_scan.items[0].dispersion_bps is None
        assert compute_cross_pool_dispersion(thin_scan.items) == (None, 0)


async def test_input_and_upstream_json_finiteness(
    frozen_clock: FrozenClock,
    fixture_manifest: dict,
) -> None:
    """SPEC #27: NaN/Infinity, negative price/volume, inverted OHLC or dates return explicit 422/503."""
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    mint_addr = fixture_manifest["mints"]["NVDAX_PRIMARY"]

    # 1. Bare NaN in upstream JSON -> 503 UPSTREAM_BAD_DATA
    def _nan_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b'{"data": {"price": NaN}}')

    live_settings = DataSettings.from_env(
        {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-live-key"},
        load_dotenv_file=False,
    )
    async with CoinGeckoAnalystClient(
        live_settings,
        transport=httpx.MockTransport(_nan_handler),
        clock_fn=frozen_clock.now_utc,
    ) as live_client:
        with pytest.raises(TailGuardDataError) as exc_nan:
            await live_client.get_pool(pool_addr, selected_mint=mint_addr)
        assert exc_nan.value.http_status == 503
        assert exc_nan.value.code == "UPSTREAM_BAD_DATA"

    # 2. Corrupt single-pool negative volume or string Infinity -> 503 UPSTREAM_BAD_DATA
    def _inf_pool_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "id": f"solana_{pool_addr}",
                    "type": "pool",
                    "attributes": {
                        "address": pool_addr,
                        "base_token_price_usd": "Infinity",
                        "quote_token_price_usd": "1.0",
                        "reserve_in_usd": "50000",
                        "volume_usd": {"h24": "1000"},
                    },
                    "relationships": {
                        "base_token": {"data": {"id": f"solana_{mint_addr}", "type": "token"}},
                        "quote_token": {
                            "data": {"id": f"solana_{fixture_manifest['mints']['USDC']}", "type": "token"}
                        },
                    },
                }
            },
        )

    async with CoinGeckoAnalystClient(
        live_settings,
        transport=httpx.MockTransport(_inf_pool_handler),
        clock_fn=frozen_clock.now_utc,
    ) as inf_client:
        with pytest.raises(TailGuardDataError) as exc_inf:
            await inf_client.get_pool(pool_addr, selected_mint=mint_addr)
        assert exc_inf.value.http_status == 503
        assert exc_inf.value.code == "UPSTREAM_BAD_DATA"

    # 3. Date inversion / future end_date / >730d span -> 422 VALIDATION_ERROR
    fix_settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    async with CoinGeckoAnalystClient(fix_settings, clock_fn=frozen_clock.now_utc) as fix_client:
        with pytest.raises(TailGuardDataError) as exc_inv:
            await fix_client.get_daily_ohlcv(
                pool_addr,
                selected_mint=mint_addr,
                start_date=date(2026, 11, 10),
                end_date=date(2026, 11, 1),
            )
        assert exc_inv.value.http_status == 422
        assert exc_inv.value.code == "VALIDATION_ERROR"

        with pytest.raises(TailGuardDataError) as exc_future:
            await fix_client.get_daily_ohlcv(
                pool_addr,
                selected_mint=mint_addr,
                start_date=date(2026, 11, 1),
                end_date=date(2026, 12, 3),  # Later than frozen 2026-12-02 UTC
            )
        assert exc_future.value.http_status == 422

        with pytest.raises(TailGuardDataError) as exc_span:
            await fix_client.get_daily_ohlcv(
                pool_addr,
                selected_mint=mint_addr,
                start_date=date(2024, 1, 1),
                end_date=date(2026, 12, 1),  # > 730 days
            )
        assert exc_span.value.http_status == 422
