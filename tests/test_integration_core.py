"""LT-06 Core Integration Tests: Data Layer -> Risk Sizing -> Walk-Forward Backtest."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from src.backtest import run_walk_forward
from src.config import DataSettings
from src.data.client import CoinGeckoAnalystClient
from src.data.errors import TailGuardDataError
from src.risk import quote_risk
from src.schemas import BacktestRequest, BacktestResult, RiskRequest, RiskResult
from tests.conftest import FrozenClock


def _assert_strict_json_and_attribution(model: RiskResult | BacktestResult | Any) -> dict[str, Any]:
    """Serialize via Pydantic JSON mode and verify strict RFC 8259 JSON + CoinGecko attribution."""
    payload = model.model_dump(mode="json")
    raw = json.dumps(payload, allow_nan=False)
    decoded = json.loads(raw)
    assert decoded["source"]["mode"] == "fixture"
    assert decoded["source"]["attribution"] == "Data by Coingecko API"
    return decoded


async def _fetch_archetype_bundle(
    client: CoinGeckoAnalystClient,
    *,
    pool_addr: str,
    mint_addr: str,
    search_query: str,
    scan_view: str,
    as_of_utc: datetime,
) -> tuple[Any, Any]:
    """Fetch scan, pool detail, and completed daily OHLCV strictly through CoinGeckoAnalystClient."""
    if scan_view == "search":
        scan = await client.scan_pools(view="search", query=search_query)
    elif scan_view == "mint":
        scan = await client.scan_pools(view="mint", mint=mint_addr)
    else:
        scan = await client.scan_pools(view=scan_view)  # type: ignore[arg-type]

    assert scan.source.mode == "fixture"
    assert scan.source.attribution == "Data by Coingecko API"
    json.dumps(scan.model_dump(mode="json"), allow_nan=False)

    detail = await client.get_pool(pool_addr, selected_mint=mint_addr)
    assert detail.pool.pool_address == pool_addr
    assert detail.pool.selected_mint == mint_addr
    assert detail.source.mode == "fixture"
    assert detail.source.attribution == "Data by Coingecko API"

    series = await client.get_daily_ohlcv(
        pool_addr,
        selected_mint=mint_addr,
        start_date=date(2026, 4, 1),
        end_date=as_of_utc.date(),
    )
    assert series.source.mode == "fixture"
    assert series.source.attribution == "Data by Coingecko API"
    # Verify today's unclosed UTC candle is excluded, and bars are strictly ascending & deduplicated.
    assert all(c.day_utc < as_of_utc.date() for c in series.candles)
    days = [c.day_utc for c in series.candles]
    assert days == sorted(set(days))
    return detail.pool, series


async def test_integration_thin_micro_pool_e2e(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """E2E THIN_MICRO_USDC: client -> quote_risk (OUTSIDE_IMPACT_DOMAIN) -> run_walk_forward."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    pool_addr = fixture_manifest["pools"]["THIN_MICRO_USDC"]
    mint_addr = fixture_manifest["mints"]["TGMICRO"]
    as_of = frozen_clock.now_utc()

    async with CoinGeckoAnalystClient(settings, clock_fn=frozen_clock.now_utc) as client:
        snapshot, series = await _fetch_archetype_bundle(
            client,
            pool_addr=pool_addr,
            mint_addr=mint_addr,
            search_query="TGMICRO",
            scan_view="new",
            as_of_utc=as_of,
        )

    assert len(series.candles) == 245

    # Proposed $500 exceeds D_live = 0.10 * 1850 = $185 -> OUTSIDE_IMPACT_DOMAIN, safe_max <= 0.02 * D_live
    risk_req = RiskRequest(
        pool_address=pool_addr,
        selected_mint=mint_addr,
        capital_usd=Decimal("10000"),
        proposed_usd=Decimal("500"),
        spread_bps=Decimal("50"),
    )
    risk_res = quote_risk(risk_req, snapshot, series.candles, as_of_utc=as_of)
    assert risk_res.depth_proxy_usd == Decimal("185")
    assert risk_res.proposed_impact_bps is None
    assert "OUTSIDE_IMPACT_DOMAIN" in risk_res.data_flags
    assert risk_res.safe_max_usd <= Decimal("3.70")
    assert risk_res.recommended_usd == min(risk_req.proposed_usd, risk_res.safe_max_usd)
    _assert_strict_json_and_attribution(risk_res)

    bt_req = BacktestRequest(
        pool_address=pool_addr,
        selected_mint=mint_addr,
        start_date=date(2026, 9, 1),
        end_date=as_of.date(),
        initial_capital_usd=Decimal("10000"),
        train_bars=60,
        test_bars=20,
    )
    bt_res = run_walk_forward(bt_req, series, as_of_utc=as_of)
    assert len(bt_res.points) == (as_of.date() - date(2026, 9, 1)).days
    assert bt_res.counts.baseline_executed > 0
    _assert_strict_json_and_attribution(bt_res)


async def test_integration_mid_longtail_nvdax_e2e(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """E2E MID_NVDAX_USDC_ORCA: mint dispersion + client -> quote_risk (OK) -> walk-forward."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    mint_addr = fixture_manifest["mints"]["NVDAX_PRIMARY"]
    as_of = frozen_clock.now_utc()

    async with CoinGeckoAnalystClient(settings, clock_fn=frozen_clock.now_utc) as client:
        mint_scan = await client.scan_pools(view="mint", mint=mint_addr)
        assert mint_scan.items[0].dispersion_pool_count == 3
        assert mint_scan.items[0].dispersion_bps is not None

        snapshot, series = await _fetch_archetype_bundle(
            client,
            pool_addr=pool_addr,
            mint_addr=mint_addr,
            search_query="NVDAx",
            scan_view="search",
            as_of_utc=as_of,
        )

    assert len(series.candles) == 245

    risk_req = RiskRequest(
        pool_address=pool_addr,
        selected_mint=mint_addr,
        capital_usd=Decimal("10000"),
        proposed_usd=Decimal("500"),
        spread_bps=Decimal("50"),
    )
    risk_res = quote_risk(risk_req, snapshot, series.candles, as_of_utc=as_of)
    assert risk_res.status == "OK"
    assert risk_res.safe_max_usd > Decimal("0")
    assert risk_res.recommended_usd == min(risk_req.proposed_usd, risk_res.safe_max_usd)
    assert risk_res.proposed_impact_bps is not None
    _assert_strict_json_and_attribution(risk_res)

    bt_req = BacktestRequest(
        pool_address=pool_addr,
        selected_mint=mint_addr,
        start_date=date(2026, 8, 1),
        end_date=as_of.date(),
        initial_capital_usd=Decimal("10000"),
        train_bars=60,
        test_bars=20,
    )
    bt_res = run_walk_forward(bt_req, series, as_of_utc=as_of)
    assert bt_res.counts.baseline_executed > 0
    assert bt_res.counts.guard_executed > 0
    assert bt_res.folds[0].n_test_days == 20
    _assert_strict_json_and_attribution(bt_res)


async def test_integration_rwa_spyx_e2e(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """E2E RWA_SPYX_USDC: client -> quote_risk (OK) -> run_walk_forward."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    pool_addr = fixture_manifest["pools"]["RWA_SPYX_USDC"]
    mint_addr = fixture_manifest["mints"]["SPYX_RWA"]
    as_of = frozen_clock.now_utc()

    async with CoinGeckoAnalystClient(settings, clock_fn=frozen_clock.now_utc) as client:
        snapshot, series = await _fetch_archetype_bundle(
            client,
            pool_addr=pool_addr,
            mint_addr=mint_addr,
            search_query="SPYx",
            scan_view="top",
            as_of_utc=as_of,
        )

    assert len(series.candles) == 245

    # At default 50 bps spread + 15 bps pool fee (80 bps round-trip), SPYx's ~65 bps mean
    # has non-positive edge -> 0 size; at tighter 10 bps spread (40 bps round-trip), status is OK.
    risk_req_default = RiskRequest(
        pool_address=pool_addr,
        selected_mint=mint_addr,
        capital_usd=Decimal("25000"),
        proposed_usd=Decimal("1500"),
        spread_bps=Decimal("50"),
    )
    risk_res_default = quote_risk(risk_req_default, snapshot, series.candles, as_of_utc=as_of)
    assert risk_res_default.status == "NON_POSITIVE_EDGE"
    assert risk_res_default.recommended_usd == Decimal("0")
    _assert_strict_json_and_attribution(risk_res_default)

    risk_req = RiskRequest(
        pool_address=pool_addr,
        selected_mint=mint_addr,
        capital_usd=Decimal("25000"),
        proposed_usd=Decimal("1500"),
        spread_bps=Decimal("10"),
    )
    risk_res = quote_risk(risk_req, snapshot, series.candles, as_of_utc=as_of)
    assert risk_res.status == "OK"
    assert risk_res.recommended_usd > Decimal("0")
    _assert_strict_json_and_attribution(risk_res)

    bt_req = BacktestRequest(
        pool_address=pool_addr,
        selected_mint=mint_addr,
        start_date=date(2026, 8, 1),
        end_date=as_of.date(),
        initial_capital_usd=Decimal("25000"),
        train_bars=60,
        test_bars=20,
        spread_bps=Decimal("10"),
    )
    bt_res = run_walk_forward(bt_req, series, as_of_utc=as_of)
    assert bt_res.counts.baseline_executed > 0
    assert bt_res.counts.guard_executed > 0
    _assert_strict_json_and_attribution(bt_res)


async def test_integration_dirty_gappy_zerovol_pool_e2e(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """E2E DIRTY_GAPPY_ZEROVOL: no fillna(0), NO_VOLUME blocks risk, backtest counts gaps & zero-vol."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    pool_addr = fixture_manifest["pools"]["DIRTY_GAPPY_ZEROVOL"]
    mint_addr = fixture_manifest["mints"]["GAPPY"]
    as_of = frozen_clock.now_utc()

    async with CoinGeckoAnalystClient(settings, clock_fn=frozen_clock.now_utc) as client:
        snapshot, series = await _fetch_archetype_bundle(
            client,
            pool_addr=pool_addr,
            mint_addr=mint_addr,
            search_query="GAPPY",
            scan_view="top",
            as_of_utc=as_of,
        )

    # Fixture omits missing days and preserves explicit zero-volume bars (no synthetic fill).
    assert len(series.candles) == 196
    assert any(c.volume_usd == Decimal("0") for c in series.candles)
    assert snapshot.volume_24h_usd == Decimal("0")
    assert "ZERO_VOLUME_24H" in snapshot.data_flags

    risk_req = RiskRequest(
        pool_address=pool_addr,
        selected_mint=mint_addr,
        capital_usd=Decimal("10000"),
        proposed_usd=Decimal("100"),
    )
    risk_res = quote_risk(risk_req, snapshot, series.candles, as_of_utc=as_of)
    assert risk_res.status == "NO_VOLUME"
    assert risk_res.safe_max_usd == Decimal("0")
    assert risk_res.recommended_usd == Decimal("0")
    _assert_strict_json_and_attribution(risk_res)

    # Use GAPPY's own real gappy history with train_bars=30 over [2026-08-01, 2026-12-02)
    bt_req = BacktestRequest(
        pool_address=pool_addr,
        selected_mint=mint_addr,
        start_date=date(2026, 8, 1),
        end_date=as_of.date(),
        initial_capital_usd=Decimal("10000"),
        train_bars=30,
        test_bars=20,
    )
    bt_res = run_walk_forward(bt_req, series, as_of_utc=as_of)
    assert bt_res.counts.no_candle_days > 0
    assert bt_res.counts.zero_volume_days > 0

    for pt in bt_res.points:
        if pt.skip_reason in ("NO_CANDLE", "ZERO_VOLUME", "NO_PRIOR_SIGNAL"):
            assert pt.baseline_position_usd == Decimal("0")
            assert pt.guard_position_usd == Decimal("0")

    _assert_strict_json_and_attribution(bt_res)


async def test_integration_stale_snapshot_crossing_120s_blocks_risk_to_zero(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """Snapshot fetched at t0 and evaluated at t0 + 121s must fail closed with STALE_DATA and 0 size."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    mint_addr = fixture_manifest["mints"]["NVDAX_PRIMARY"]

    async with CoinGeckoAnalystClient(settings, clock_fn=frozen_clock.now_utc) as client:
        detail = await client.get_pool(pool_addr, selected_mint=mint_addr)
        series = await client.get_daily_ohlcv(
            pool_addr,
            selected_mint=mint_addr,
            start_date=date(2026, 4, 1),
            end_date=frozen_clock.now_utc().date(),
        )

    assert detail.pool.is_stale is False
    frozen_clock.advance(121.0)
    assert detail.pool.with_evaluated_age(frozen_clock.now_utc()).is_stale is True

    risk_req = RiskRequest(
        pool_address=pool_addr,
        selected_mint=mint_addr,
        capital_usd=Decimal("10000"),
        proposed_usd=Decimal("500"),
    )
    risk_res = quote_risk(
        risk_req,
        detail.pool,
        series.candles,
        as_of_utc=frozen_clock.now_utc(),
    )
    assert risk_res.status == "STALE_DATA"
    assert risk_res.safe_max_usd == Decimal("0")
    assert risk_res.recommended_usd == Decimal("0")
    assert "STALE_DATA" in risk_res.data_flags
    _assert_strict_json_and_attribution(risk_res)


async def test_integration_live_missing_key_fixed_error_envelope_zero_leak() -> None:
    """Synthetic live mode without key returns 503 UPSTREAM_NOT_CONFIGURED envelope with zero leak."""
    settings = DataSettings.from_env({"DATA_MODE": "live"}, load_dotenv_file=False)
    async with CoinGeckoAnalystClient(settings) as client:
        health = client.health_status()
        assert health.status == "degraded"
        assert health.mode == "live"
        assert health.key_configured is False

        with pytest.raises(TailGuardDataError) as exc_info:
            await client.get_top_pools()

        err = exc_info.value
        assert err.http_status == 503
        assert err.code == "UPSTREAM_NOT_CONFIGURED"
        body = err.to_dict()
        assert set(body.keys()) == {"error"}
        assert set(body["error"].keys()) == {"code", "message", "retry_after_s"}
        assert body["error"]["code"] == "UPSTREAM_NOT_CONFIGURED"
        assert body["error"]["retry_after_s"] is None
        raw = json.dumps(body, allow_nan=False)
        assert "x-cg-pro-api-key" not in raw.lower()


async def test_regression_zero_leakage_dual_keys_fragments_encoding_and_non_ascii_auth(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """LT-06 Batch-1 #1: Dual keys, >=8-char fragments, URL encoding, 200 reflection, and non-ASCII auth."""
    primary = "CG-PRIMARY-SYNTH-ALPHA99"
    fallback = "CG-FALLBACK-SYNTH-BETA88"
    fallback_frag = fallback[3:15]  # "FALLBACK-SYN" (12 chars)
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    mint_addr = fixture_manifest["mints"]["NVDAX_PRIMARY"]

    settings = DataSettings.from_env(
        {
            "DATA_MODE": "live",
            "COINGECKO_API_KEY": primary,
            "COINGECKO_PRO_API_KEY": fallback,
        },
        load_dotenv_file=False,
    )
    assert settings.key_source == "COINGECKO_API_KEY"
    assert fallback not in repr(settings)
    assert primary not in repr(settings)
    assert settings.model_dump() == {
        k: v for k, v in settings.model_dump().items() if "key" not in k or k == "key_source"
    }

    transport_calls = 0

    def _echo_or_ok(request: httpx.Request) -> httpx.Response:
        nonlocal transport_calls
        transport_calls += 1
        # Only primary key should be sent in auth header
        assert request.headers.get("x-cg-pro-api-key") == primary
        # Simulate 200 /onchain/networks reflecting a fragment of the fallback key
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "solana",
                        "type": "network",
                        "attributes": {"name": f"Solana-{fallback_frag}"},
                    }
                ]
            },
        )

    async with CoinGeckoAnalystClient(
        settings,
        transport=httpx.MockTransport(_echo_or_ok),
        clock_fn=frozen_clock.now_utc,
    ) as client:
        # 1. Fallback key (full, fragment, or URL-encoded) in search_pools blocked before transport/cache
        for bad_query in (fallback, fallback_frag, "CG%2DFALLBACK%2DSYNTH"):
            with pytest.raises(TailGuardDataError) as exc_q:
                await client.search_pools(bad_query)
            assert exc_q.value.http_status == 422
            assert exc_q.value.code == "VALIDATION_ERROR"
            assert fallback_frag not in str(exc_q.value.to_dict())
        assert transport_calls == 0

        # 2. Invalid token_side carrying secret/fragment does NOT echo repr into error or JSON
        with pytest.raises(TailGuardDataError) as exc_side:
            await client.get_daily_ohlcv(
                pool_addr,
                selected_mint=mint_addr,
                token_side=f"bad_{primary[:12]}",  # type: ignore[arg-type]
            )
        assert exc_side.value.http_status == 422
        assert primary[:12] not in str(exc_side.value)
        assert primary[:12] not in json.dumps(exc_side.value.to_dict())

        # 3. 200 payload reflecting secret fragment is rejected before caching or returning NetworkResult
        with pytest.raises(TailGuardDataError) as exc_net:
            await client.verify_solana_network()
        assert exc_net.value.http_status == 503
        assert exc_net.value.code == "UPSTREAM_BAD_DATA"
        assert fallback_frag not in json.dumps(exc_net.value.to_dict())
        assert client.cache.namespace_size("live") == 0

    # 4. Non-ASCII auth key causing header encoding error yields structured 503 UPSTREAM_AUTH with zero leak
    non_ascii_key = "CG-非ASCII-KEY-12345"
    bad_auth_settings = DataSettings.from_env(
        {"DATA_MODE": "live", "COINGECKO_API_KEY": non_ascii_key},
        load_dotenv_file=False,
    )
    async with CoinGeckoAnalystClient(
        bad_auth_settings,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data": []})),
        clock_fn=frozen_clock.now_utc,
    ) as bad_client:
        with pytest.raises(TailGuardDataError) as exc_auth:
            await bad_client.verify_solana_network()
        assert exc_auth.value.http_status == 503
        assert exc_auth.value.code == "UPSTREAM_AUTH"
        assert non_ascii_key not in json.dumps(exc_auth.value.to_dict())


async def test_regression_ohlcv_side_verification_and_pool_address_mismatch(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """LT-06 Batch-1 #2: get_daily_ohlcv verifies token_side vs selected_mint; get_pool rejects mismatched address."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    usdc_mint = fixture_manifest["mints"]["USDC"]
    other_pool_addr = fixture_manifest["pools"]["RWA_SPYX_USDC"]

    # 1. Passing token_side='base' when selected_mint is quote (USDC) must raise 422 MINT_MISMATCH
    async with CoinGeckoAnalystClient(settings, clock_fn=frozen_clock.now_utc) as client:
        with pytest.raises(TailGuardDataError) as exc_side:
            await client.get_daily_ohlcv(
                pool_addr,
                selected_mint=usdc_mint,
                token_side="base",
            )
        assert exc_side.value.http_status == 422
        assert exc_side.value.code == "MINT_MISMATCH"

    # 2. Upstream pool detail returning a different pool_address than requested -> 503 UPSTREAM_BAD_DATA
    live_settings = DataSettings.from_env(
        {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-pool-mismatch"},
        load_dotenv_file=False,
    )
    fixture_other = client.fixtures.dispatch(f"/onchain/networks/solana/pools/{other_pool_addr}")
    async with CoinGeckoAnalystClient(
        live_settings,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=fixture_other)),
        clock_fn=frozen_clock.now_utc,
    ) as live_client:
        with pytest.raises(TailGuardDataError) as exc_pool:
            await live_client.get_pool(pool_addr)
        assert exc_pool.value.http_status == 503
        assert exc_pool.value.code == "UPSTREAM_BAD_DATA"


async def test_regression_ohlcv_cutoff_before_validation_and_huge_epoch(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """LT-06 Batch-1 #3: Bars >= cutoff (incl. end_date < today) skip value validation; huge epoch -> 503."""
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    mint_addr = fixture_manifest["mints"]["NVDAX_PRIMARY"]
    live_settings = DataSettings.from_env(
        {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-cutoff-key"},
        load_dotenv_file=False,
    )
    pool_doc = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    async with CoinGeckoAnalystClient(pool_doc, clock_fn=frozen_clock.now_utc) as fix_c:
        pool_payload = fix_c.fixtures.dispatch(f"/onchain/networks/solana/pools/{pool_addr}")

    def _epoch(d: date) -> int:
        return int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp())

    # 1. Bars at >= end_date (2026-11-30) and today (2026-12-02) have corrupt prices ("0" / "-5"),
    # but must be filtered by UTC cutoff BEFORE numeric validation!
    def _cutoff_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/pools/{pool_addr}"):
            return httpx.Response(200, json=pool_payload)
        bars = [
            [_epoch(date(2026, 12, 2)), "0", "0", "0", "0", "-1"],
            [_epoch(date(2026, 11, 30)), "0", "0", "0", "0", "0"],
            [_epoch(date(2026, 11, 29)), "100", "105", "99", "103", "50000"],
            [_epoch(date(2026, 11, 28)), "98", "102", "97", "100", "45000"],
        ]
        return httpx.Response(
            200,
            json={"data": {"id": "ohlcv", "type": "ohlcv", "attributes": {"ohlcv_list": bars}}},
        )

    async with CoinGeckoAnalystClient(
        live_settings,
        transport=httpx.MockTransport(_cutoff_handler),
        clock_fn=frozen_clock.now_utc,
    ) as client1:
        series = await client1.get_daily_ohlcv(
            pool_addr,
            selected_mint=mint_addr,
            start_date=date(2026, 11, 28),
            end_date=date(2026, 11, 30),
        )
        assert [c.day_utc for c in series.candles] == [date(2026, 11, 28), date(2026, 11, 29)]

    # 2. Huge aligned epoch timestamp returns 503 UPSTREAM_BAD_DATA instead of OverflowError
    huge_aligned_ts = 86400 * (10**12)

    def _huge_ts_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/pools/{pool_addr}"):
            return httpx.Response(200, json=pool_payload)
        return httpx.Response(
            200,
            json={
                "data": {
                    "id": "ohlcv",
                    "type": "ohlcv",
                    "attributes": {"ohlcv_list": [[huge_aligned_ts, "1", "1", "1", "1", "10"]]},
                }
            },
        )

    async with CoinGeckoAnalystClient(
        live_settings,
        transport=httpx.MockTransport(_huge_ts_handler),
        clock_fn=frozen_clock.now_utc,
    ) as client2:
        with pytest.raises(TailGuardDataError) as exc_ts:
            await client2.get_daily_ohlcv(pool_addr, selected_mint=mint_addr)
        assert exc_ts.value.http_status == 503
        assert exc_ts.value.code == "UPSTREAM_BAD_DATA"


async def test_regression_ohlcv_15m_vs_24h_ttl_and_no_120s_stale_on_history_or_networks(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """LT-06 Batch-1 #4: Recent OHLCV uses 15m TTL, older uses 24h TTL; >120s never marks history/networks stale."""
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    mint_addr = fixture_manifest["mints"]["NVDAX_PRIMARY"]
    live_settings = DataSettings.from_env(
        {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-ttl-key"},
        load_dotenv_file=False,
    )
    async with CoinGeckoAnalystClient(
        DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False),
        clock_fn=frozen_clock.now_utc,
    ) as fix_c:
        pool_payload = fix_c.fixtures.dispatch(f"/onchain/networks/solana/pools/{pool_addr}")
        net_payload = fix_c.fixtures.dispatch("/onchain/networks")
        ohlcv_payload = fix_c.fixtures.dispatch(
            f"/onchain/networks/solana/pools/{pool_addr}/ohlcv/day",
            {"token": "base", "limit": 10},
        )

    calls = {"networks": 0, "ohlcv": 0}

    def _ttl_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/onchain/networks"):
            calls["networks"] += 1
            return httpx.Response(200, json=net_payload)
        if request.url.path.endswith(f"/pools/{pool_addr}"):
            return httpx.Response(200, json=pool_payload)
        calls["ohlcv"] += 1
        return httpx.Response(200, json=ohlcv_payload)

    async with CoinGeckoAnalystClient(
        live_settings,
        transport=httpx.MockTransport(_ttl_handler),
        clock_fn=frozen_clock.now_utc,
        monotonic_fn=frozen_clock.monotonic,
        sleep_fn=frozen_clock.async_sleep,
    ) as client:
        # Populate networks, recent OHLCV (up to today), and older OHLCV (ended 5 days ago)
        net1 = await client.verify_solana_network()
        recent1 = await client.get_daily_ohlcv(
            pool_addr,
            selected_mint=mint_addr,
            start_date=date(2026, 11, 25),
            end_date=date(2026, 12, 2),
        )
        old1 = await client.get_daily_ohlcv(
            pool_addr,
            selected_mint=mint_addr,
            start_date=date(2026, 11, 10),
            end_date=date(2026, 11, 20),
        )
        assert net1.source.stale is False
        assert recent1.source.stale is False
        assert old1.source.stale is False
        assert calls == {"networks": 1, "ohlcv": 2}

        # Advance 200s (>120s pool snapshot gate, <900s 15m TTL): neither networks nor OHLCV is stale!
        frozen_clock.advance(200.0)
        net2 = await client.verify_solana_network()
        recent2 = await client.get_daily_ohlcv(
            pool_addr,
            selected_mint=mint_addr,
            start_date=date(2026, 11, 25),
            end_date=date(2026, 12, 2),
        )
        assert net2.source.stale is False
        assert recent2.source.stale is False
        assert calls == {"networks": 1, "ohlcv": 2}

        # Advance +710s (total 910s > 15m TTL, < 24h TTL): recent OHLCV re-fetches, older OHLCV & networks stay cached!
        frozen_clock.advance(710.0)
        await client.get_daily_ohlcv(
            pool_addr,
            selected_mint=mint_addr,
            start_date=date(2026, 11, 25),
            end_date=date(2026, 12, 2),
        )
        old2 = await client.get_daily_ohlcv(
            pool_addr,
            selected_mint=mint_addr,
            start_date=date(2026, 11, 10),
            end_date=date(2026, 11, 20),
        )
        net3 = await client.verify_solana_network()
        assert old2.source.stale is False
        assert net3.source.stale is False
        assert calls == {"networks": 1, "ohlcv": 3}


async def test_regression_stale_fallback_under_120s_via_503_blocks_quote_risk(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """Cross-module stale fallback: ~45s cached live snapshot -> 503 fallback -> quote_risk STALE_DATA & 0."""
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    mint_addr = fixture_manifest["mints"]["NVDAX_PRIMARY"]

    fix_settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    async with CoinGeckoAnalystClient(fix_settings, clock_fn=frozen_clock.now_utc) as fix_client:
        pool_payload = fix_client.fixtures.dispatch(f"/onchain/networks/solana/pools/{pool_addr}")
        ohlcv_payload = fix_client.fixtures.dispatch(
            f"/onchain/networks/solana/pools/{pool_addr}/ohlcv/day",
            {"token": "base", "limit": 250},
        )

    upstream_503 = False

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/ohlcv/day"):
            return httpx.Response(200, json=ohlcv_payload)
        if upstream_503:
            return httpx.Response(503, json={"error": "upstream maintenance"})
        return httpx.Response(200, json=pool_payload)

    live_settings = DataSettings.from_env(
        {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-stale-fallback-key"},
        load_dotenv_file=False,
    )
    async with CoinGeckoAnalystClient(
        live_settings,
        transport=httpx.MockTransport(_handler),
        clock_fn=frozen_clock.now_utc,
        monotonic_fn=frozen_clock.monotonic,
        sleep_fn=frozen_clock.async_sleep,
        jitter_fn=lambda _: 0.0,
    ) as live_client:
        initial = await live_client.get_pool(pool_addr, selected_mint=mint_addr)
        series = await live_client.get_daily_ohlcv(
            pool_addr,
            selected_mint=mint_addr,
            start_date=date(2026, 4, 1),
            end_date=frozen_clock.now_utc().date(),
        )
        t0 = initial.pool.source.fetched_at_utc
        assert initial.pool.source.mode == "live"
        assert initial.pool.source.stale is False

        # Advance ~45s (> 30s snapshot TTL, < 120s risk age cutoff) and trigger 503 stale fallback
        frozen_clock.advance(45.0)
        upstream_503 = True
        fallback = await live_client.get_pool(pool_addr, selected_mint=mint_addr)

    assert fallback.pool.source.stale is True
    assert fallback.pool.snapshot_age_s < 120.0
    assert fallback.pool.source.fetched_at_utc == t0
    assert fallback.pool.source.mode == "live"
    assert fallback.pool.source.attribution == "Data by Coingecko API"

    risk_req = RiskRequest(
        pool_address=pool_addr,
        selected_mint=mint_addr,
        capital_usd=Decimal("10000"),
        proposed_usd=Decimal("500"),
    )
    risk_res = quote_risk(
        risk_req,
        fallback.pool,
        series.candles,
        as_of_utc=frozen_clock.now_utc(),
    )
    assert risk_res.status == "STALE_DATA"
    assert risk_res.safe_max_usd == Decimal("0")
    assert risk_res.recommended_usd == Decimal("0")
    assert "STALE_DATA" in risk_res.data_flags

    raw = json.dumps(risk_res.model_dump(mode="json"), allow_nan=False)
    decoded = json.loads(raw)
    assert decoded["source"]["mode"] == "live"
    assert decoded["source"]["stale"] is True
    assert decoded["source"]["attribution"] == "Data by Coingecko API"
    assert decoded["source"]["fetched_at_utc"] == "2026-12-02T08:00:00Z"
