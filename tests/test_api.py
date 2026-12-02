"""LT-07 FastAPI route, OpenAPI, strict JSON, error-envelope, and lifecycle tests."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config import PROJECT_ROOT, DataSettings
from src.data.client import CoinGeckoAnalystClient
from tests.conftest import FrozenClock


def _strict_json(response: httpx.Response) -> Any:
    def _reject(token: str) -> Any:
        raise AssertionError(f"Non-standard JSON token {token!r} in HTTP response")

    return json.loads(response.text, parse_constant=_reject)


def test_openapi_exact_routes_docs_and_zero_secrets(frozen_clock: FrozenClock) -> None:
    """Verify /openapi.json exposes exactly the 5 SPEC routes, error schemas, /docs, and zero secrets."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    app = create_app(settings=settings, clock_fn=frozen_clock.now_utc)

    with TestClient(app) as client:
        openapi_resp = client.get("/openapi.json")
        assert openapi_resp.status_code == 200
        spec = _strict_json(openapi_resp)

        assert set(spec["paths"].keys()) == {
            "/api/health",
            "/api/pools",
            "/api/pools/{pool_address}",
            "/api/risk/quote",
            "/api/backtests/walk-forward",
        }
        assert "get" in spec["paths"]["/api/health"]
        assert "get" in spec["paths"]["/api/pools"]
        assert "get" in spec["paths"]["/api/pools/{pool_address}"]
        assert "post" in spec["paths"]["/api/risk/quote"]
        assert "post" in spec["paths"]["/api/backtests/walk-forward"]
        assert "ErrorResponse" in spec["components"]["schemas"]
        assert "CG-" not in openapi_resp.text

        docs_resp = client.get("/docs")
        assert docs_resp.status_code == 200
        assert "text/html" in docs_resp.headers["content-type"]
        assert client.get("/redoc").status_code == 404


def test_import_does_not_load_keys_and_lifespan_shares_single_client(
    frozen_clock: FrozenClock,
) -> None:
    """Importing src.api.app must not load keys; lifespan creates, shares, and closes one client."""
    # 1. Subprocess check: importing src.api.app does not read .env or instantiate DataSettings
    probe = (
        "from src.api import app; "
        "assert app.state.client is None; "
        "print('IMPORT_OK')"
    )
    env = dict(os.environ)
    env["DATA_MODE"] = "live"
    env["COINGECKO_API_KEY"] = "CG-IMPORT-PROBE-KEY"
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "IMPORT_OK" in proc.stdout

    # 2. Lifespan shares single client instance & closes it on exit
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    app = create_app(settings=settings, clock_fn=frozen_clock.now_utc)
    with TestClient(app) as tc:
        c1 = tc.app.state.client
        assert isinstance(c1, CoinGeckoAnalystClient)
        r1 = tc.get("/api/pools?view=top&page=1")
        r2 = tc.get("/api/pools?view=top&page=1")
        assert r1.status_code == 200
        assert r2.status_code == 200
        assert tc.app.state.client is c1
        assert c1.cache.namespace_size("fixture") == 1
    assert app.state.client is None


def test_health_endpoint_fixture_and_live_no_key_never_calls_upstream() -> None:
    """GET /api/health returns SPEC structure without source field and never calls upstream."""
    fix_app = create_app(settings=DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False))
    with TestClient(fix_app) as tc:
        res = tc.get("/api/health")
        assert res.status_code == 200
        body = _strict_json(res)
        assert body == {
            "status": "ok",
            "mode": "fixture",
            "key_configured": False,
            "provider_reachable": None,
        }
        assert "source" not in body

    live_app = create_app(settings=DataSettings.from_env({"DATA_MODE": "live"}, load_dotenv_file=False))
    with TestClient(live_app) as tc:
        res = tc.get("/api/health")
        assert res.status_code == 200
        body = _strict_json(res)
        assert body == {
            "status": "degraded",
            "mode": "live",
            "key_configured": False,
            "provider_reachable": None,
        }


def test_pools_scan_detail_and_validation_errors(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """GET /api/pools & /api/pools/{pool_address} handle all views, dispersion, 404, and 422."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    app = create_app(settings=settings, clock_fn=frozen_clock.now_utc)
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    mint_addr = fixture_manifest["mints"]["NVDAX_PRIMARY"]
    dup_mint = fixture_manifest["mints"]["NVDAX_DUPLICATE"]

    with TestClient(app) as tc:
        for url in (
            "/api/pools?view=top&page=1",
            "/api/pools?view=new&page=1",
            "/api/pools?view=search&query=NVDAx&page=1",
            f"/api/pools?view=mint&mint={mint_addr}&page=1",
        ):
            r = tc.get(url)
            assert r.status_code == 200
            data = _strict_json(r)
            assert data["source"]["mode"] == "fixture"
            assert data["source"]["attribution"] == "Data by Coingecko API"
            assert isinstance(data["items"][0]["price_usd"], str)
            if "view=mint" in url:
                assert data["items"][0]["dispersion_pool_count"] == 3
                assert data["items"][0]["dispersion_bps"] is not None

        detail_r = tc.get(f"/api/pools/{pool_addr}?selected_mint={mint_addr}")
        assert detail_r.status_code == 200
        detail_data = _strict_json(detail_r)
        assert detail_data["pool"]["pool_address"] == pool_addr
        assert detail_data["source"]["attribution"] == "Data by Coingecko API"

        # 422 on mint mismatch, missing selected_mint, short query, bad page (no raw input echo!)
        secret_probe = "CG-VALIDATION-PROBE-999"
        for bad_url in (
            f"/api/pools/{pool_addr}?selected_mint={dup_mint}",
            f"/api/pools/{pool_addr}",
            "/api/pools?view=search&query=a",
            f"/api/pools?view=search&query={secret_probe}&page=99",
        ):
            bad_r = tc.get(bad_url)
            assert bad_r.status_code == 422
            err_body = _strict_json(bad_r)
            assert set(err_body.keys()) == {"error"}
            assert set(err_body["error"].keys()) == {"code", "message", "retry_after_s"}
            assert err_body["error"]["code"] in ("VALIDATION_ERROR", "MINT_MISMATCH")
            assert secret_probe not in bad_r.text

        # 404 on unknown valid base58 pool
        not_found_r = tc.get(f"/api/pools/11111111111111111111111111111111?selected_mint={mint_addr}")
        assert not_found_r.status_code == 404
        assert _strict_json(not_found_r)["error"]["code"] == "POOL_NOT_FOUND"


def test_risk_quote_e2e_stale_fallback_45s_and_over_120s(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """POST /api/risk/quote works on fixture, handles 45s 503 stale fallback & >120s rejection."""
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    mint_addr = fixture_manifest["mints"]["NVDAX_PRIMARY"]
    dirty_pool = fixture_manifest["pools"]["DIRTY_GAPPY_ZEROVOL"]
    dirty_mint = fixture_manifest["mints"]["GAPPY"]

    # 1. Fixture E2E
    fix_app = create_app(
        settings=DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False),
        clock_fn=frozen_clock.now_utc,
    )
    with TestClient(fix_app) as tc:
        ok_r = tc.post(
            "/api/risk/quote",
            json={
                "pool_address": pool_addr,
                "selected_mint": mint_addr,
                "capital_usd": "10000.00",
                "proposed_usd": "500.00",
                "spread_bps": "50",
            },
        )
        assert ok_r.status_code == 200
        ok_data = _strict_json(ok_r)
        assert ok_data["status"] == "OK"
        assert float(ok_data["recommended_usd"]) > 0
        assert ok_data["source"]["attribution"] == "Data by Coingecko API"
        assert ok_data["assumptions"]["model_version"] == "depth_proxy_v1"

        dirty_r = tc.post(
            "/api/risk/quote",
            json={
                "pool_address": dirty_pool,
                "selected_mint": dirty_mint,
                "capital_usd": "10000.00",
                "proposed_usd": "100.00",
            },
        )
        assert dirty_r.status_code == 200
        dirty_data = _strict_json(dirty_r)
        assert dirty_data["status"] == "NO_VOLUME"
        assert dirty_data["recommended_usd"] == "0"

    # 2. Live MockTransport: 45s 503 stale fallback -> 200 STALE_DATA & 0, and >120s -> 200 STALE_DATA & 0
    fix_settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    from src.data.fixture import FixtureDataSource

    fds = FixtureDataSource(fix_settings.fixture_dir)
    pool_payload = fds.dispatch(f"/onchain/networks/solana/pools/{pool_addr}")
    ohlcv_payload = fds.dispatch(
        f"/onchain/networks/solana/pools/{pool_addr}/ohlcv/day",
        {"token": "base", "limit": 100},
    )

    fail_pool = False

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/ohlcv/day"):
            if fail_pool:
                return httpx.Response(503, json={"error": "history also down"})
            return httpx.Response(200, json=ohlcv_payload)
        if fail_pool:
            return httpx.Response(503, json={"error": "maintenance"})
        return httpx.Response(200, json=pool_payload)

    live_app = create_app(
        settings=DataSettings.from_env(
            {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-api-stale-key"},
            load_dotenv_file=False,
        ),
        transport=httpx.MockTransport(_handler),
        clock_fn=frozen_clock.now_utc,
        monotonic_fn=frozen_clock.monotonic,
        sleep_fn=frozen_clock.async_sleep,
    )
    with TestClient(live_app) as tc:
        r_fresh = tc.post(
            "/api/risk/quote",
            json={
                "pool_address": pool_addr,
                "selected_mint": mint_addr,
                "capital_usd": "10000",
                "proposed_usd": "500",
            },
        )
        assert r_fresh.status_code == 200
        assert _strict_json(r_fresh)["status"] == "OK"

        # Advance 45s (> 30s TTL) & trigger 503 stale fallback -> must return 200 STALE_DATA & 0
        frozen_clock.advance(45.0)
        fail_pool = True
        r_stale = tc.post(
            "/api/risk/quote",
            json={
                "pool_address": pool_addr,
                "selected_mint": mint_addr,
                "capital_usd": "10000",
                "proposed_usd": "500",
            },
        )
        assert r_stale.status_code == 200
        stale_data = _strict_json(r_stale)
        assert stale_data["status"] == "STALE_DATA"
        assert stale_data["recommended_usd"] == "0"
        assert stale_data["source"]["stale"] is True
        assert stale_data["source"]["attribution"] == "Data by Coingecko API"

        # Advance +80s (total 125s > 120s cutoff) -> still 200 STALE_DATA & 0 size
        frozen_clock.advance(80.0)
        r_over120 = tc.post(
            "/api/risk/quote",
            json={
                "pool_address": pool_addr,
                "selected_mint": mint_addr,
                "capital_usd": "10000",
                "proposed_usd": "500",
            },
        )
        assert r_over120.status_code == 200
        over120_data = _strict_json(r_over120)
        assert over120_data["status"] == "STALE_DATA"
        assert over120_data["recommended_usd"] == "0"
        assert over120_data["source"]["snapshot_age_s"] > 120.0


def test_backtest_walk_forward_e2e_and_730_day_split_fetch(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """POST /api/backtests/walk-forward works on fixture and splits train+OOS for 730-day requests."""
    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    mint_addr = fixture_manifest["mints"]["NVDAX_PRIMARY"]

    fix_app = create_app(
        settings=DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False),
        clock_fn=frozen_clock.now_utc,
    )
    with TestClient(fix_app) as tc:
        r = tc.post(
            "/api/backtests/walk-forward",
            json={
                "pool_address": pool_addr,
                "selected_mint": mint_addr,
                "start_date": "2026-08-01",
                "end_date": "2026-12-02",
                "initial_capital_usd": "10000.00",
                "train_bars": 60,
                "test_bars": 20,
            },
        )
        assert r.status_code == 200
        data = _strict_json(r)
        assert len(data["points"]) == (date(2026, 12, 2) - date(2026, 8, 1)).days
        assert data["source"]["mode"] == "fixture"
        assert data["source"]["attribution"] == "Data by Coingecko API"
        assert data["assumptions"]["depth_basis"] == "historical_volume"

        bad_r = tc.post(
            "/api/backtests/walk-forward",
            json={
                "pool_address": pool_addr,
                "selected_mint": mint_addr,
                "start_date": "2026-12-01",
                "end_date": "2026-11-01",
                "initial_capital_usd": "10000.00",
            },
        )
        assert bad_r.status_code == 422
        assert _strict_json(bad_r)["error"]["code"] == "VALIDATION_ERROR"

    # Verify 730-day OOS + 60-bar training splits fetch without hitting 730d OHLCV limit!
    from src.data.fixture import FixtureDataSource

    fds = FixtureDataSource(DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False).fixture_dir)
    pool_payload = fds.dispatch(f"/onchain/networks/solana/pools/{pool_addr}")
    oos_end = date(2026, 12, 2)
    total_days = 840
    start_gen = oos_end - timedelta(days=total_days)
    all_bars_desc = []
    for i in range(total_days - 1, -1, -1):
        d = start_gen + timedelta(days=i)
        ts = int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp())
        close_p = "103" if i % 2 == 0 else "101"
        all_bars_desc.append([ts, "100", "105", "98", close_p, "5000000"])

    def _long_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/pools/{pool_addr}"):
            return httpx.Response(200, json=pool_payload)
        before_ts = int(request.url.params["before_timestamp"])
        limit = int(request.url.params["limit"])
        filtered = [b for b in all_bars_desc if b[0] <= before_ts][: min(limit, 180)]
        return httpx.Response(
            200,
            json={"data": {"id": "ohlcv", "type": "ohlcv", "attributes": {"ohlcv_list": filtered}}},
        )

    long_app = create_app(
        settings=DataSettings.from_env(
            {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-730d-split-key"},
            load_dotenv_file=False,
        ),
        transport=httpx.MockTransport(_long_handler),
        clock_fn=frozen_clock.now_utc,
        monotonic_fn=frozen_clock.monotonic,
        sleep_fn=frozen_clock.async_sleep,
    )
    with TestClient(long_app) as tc:
        r_730 = tc.post(
            "/api/backtests/walk-forward",
            json={
                "pool_address": pool_addr,
                "selected_mint": mint_addr,
                "start_date": (oos_end - timedelta(days=730)).isoformat(),
                "end_date": oos_end.isoformat(),
                "initial_capital_usd": "10000",
                "train_bars": 60,
                "test_bars": 20,
            },
        )
        assert r_730.status_code == 200
        d_730 = _strict_json(r_730)
        assert len(d_730["points"]) == 730
        assert len(d_730["folds"]) == 37
        assert math.isfinite(d_730["metrics"]["guard"]["sharpe"])


def test_error_envelope_429_retry_after_and_unhandled_500_internal_error(
    frozen_clock: FrozenClock,
) -> None:
    """Upstream 429 preserves retry_after_s; unhandled exception returns 500 INTERNAL_ERROR without raising."""
    # 1. Missing key in live mode -> 503 UPSTREAM_NOT_CONFIGURED
    no_key_app = create_app(
        settings=DataSettings.from_env({"DATA_MODE": "live"}, load_dotenv_file=False),
        clock_fn=frozen_clock.now_utc,
    )
    with TestClient(no_key_app) as tc:
        r = tc.get("/api/pools?view=top")
        assert r.status_code == 503
        assert "Retry-After" not in r.headers
        assert _strict_json(r) == {
            "error": {
                "code": "UPSTREAM_NOT_CONFIGURED",
                "message": "CoinGecko Analyst API key is not configured for live mode.",
                "retry_after_s": None,
            }
        }

    # 2. Upstream 429 with Retry-After: 42 -> 503 UPSTREAM_RATE_LIMIT with retry_after_s: 42 + Retry-After header
    rate_app = create_app(
        settings=DataSettings.from_env(
            {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-429-api-key"},
            load_dotenv_file=False,
        ),
        transport=httpx.MockTransport(
            lambda req: httpx.Response(429, headers={"Retry-After": "42"}, json={"error": "slow down"})
        ),
        clock_fn=frozen_clock.now_utc,
    )
    with TestClient(rate_app) as tc:
        r = tc.get("/api/pools?view=top")
        assert r.status_code == 503
        assert r.headers.get("Retry-After") == "42"
        err = _strict_json(r)["error"]
        assert err["code"] == "UPSTREAM_RATE_LIMIT"
        assert err["retry_after_s"] == 42

    # 3. Upstream 503 with Retry-After: 12 -> 503 UPSTREAM_UNAVAILABLE with retry_after_s: 12 + Retry-After header
    unavail_app = create_app(
        settings=DataSettings.from_env(
            {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-503-api-key"},
            load_dotenv_file=False,
        ),
        transport=httpx.MockTransport(
            lambda req: httpx.Response(503, headers={"Retry-After": "12"}, json={"error": "busy"})
        ),
        clock_fn=frozen_clock.now_utc,
        monotonic_fn=frozen_clock.monotonic,
        sleep_fn=frozen_clock.async_sleep,
    )
    with TestClient(unavail_app) as tc:
        r = tc.get("/api/pools?view=top")
        assert r.status_code == 503
        assert r.headers.get("Retry-After") == "12"
        err = _strict_json(r)["error"]
        assert err["code"] == "UPSTREAM_UNAVAILABLE"
        assert err["retry_after_s"] == 12

    # 4. Injected unredacted TailGuardDataError(UPSTREAM_RATE_LIMIT, secret+path, retry_after_s=7) -> safe fixed msg + Retry-After: 7
    leaked_cred = "CG-INJECTED-SECRET-777"
    leaked_path = "D:\\internal\\secret\\module.py"
    from src.data.errors import TailGuardDataError

    class _InjectedErrorClient(CoinGeckoAnalystClient):
        async def scan_pools(self, **kwargs: Any) -> Any:
            raise TailGuardDataError(
                "UPSTREAM_RATE_LIMIT",
                f"upstream rejected {leaked_cred} at {leaked_path}",
                retry_after_s=7,
            )

    injected_app = create_app(
        client=_InjectedErrorClient(DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False))
    )
    with TestClient(injected_app) as tc:
        r = tc.get("/api/pools?view=top")
        assert r.status_code == 503
        assert r.headers.get("Retry-After") == "7"
        body = _strict_json(r)
        assert body == {
            "error": {
                "code": "UPSTREAM_RATE_LIMIT",
                "message": "CoinGecko upstream rate limit exceeded.",
                "retry_after_s": 7,
            }
        }
        assert leaked_cred not in r.text
        assert leaked_path not in r.text

    # 5. Internal server-side Pydantic ValidationError & unhandled RuntimeError -> HTTP 500 INTERNAL_ERROR without leak
    boom_secret = "CG-SECRET-SHOULD-NEVER-APPEAR"

    class _InternalValidationBoomClient(CoinGeckoAnalystClient):
        async def scan_pools(self, **kwargs: Any) -> Any:
            from src.schemas import HealthStatus

            return HealthStatus(status="invalid-status", mode="fixture", key_configured=False)  # type: ignore[arg-type]

    val_boom_app = create_app(
        client=_InternalValidationBoomClient(
            DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
        )
    )
    with TestClient(val_boom_app) as tc:
        r = tc.get("/api/pools?view=top")
        assert r.status_code == 500
        assert _strict_json(r)["error"]["code"] == "INTERNAL_ERROR"

    class _BoomClient(CoinGeckoAnalystClient):
        async def scan_pools(self, **kwargs: Any) -> Any:
            raise RuntimeError(f"unexpected crash leaking {boom_secret}")

    boom_client = _BoomClient(DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False))
    boom_app = create_app(client=boom_client)
    with TestClient(boom_app) as tc:
        r = tc.get("/api/pools?view=top")
        assert r.status_code == 500
        body = _strict_json(r)
        assert body == {
            "error": {
                "code": "INTERNAL_ERROR",
                "message": "An unexpected internal server error occurred.",
                "retry_after_s": None,
            }
        }
        assert boom_secret not in r.text


def test_backtest_sparse_prior_history_parity_between_core_and_api(
    frozen_clock: FrozenClock,
    fixture_manifest: dict[str, Any],
) -> None:
    """Sparse prior history (24 bars at start-130..-107 + 6 bars at start-6..-1) matches direct core."""
    from decimal import Decimal

    from src.backtest import run_walk_forward
    from src.data.fixture import FixtureDataSource
    from src.schemas import BacktestRequest, Candle, OhlcvSeriesResult, SourceMeta

    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    mint_addr = fixture_manifest["mints"]["NVDAX_PRIMARY"]
    oos_start = date(2026, 11, 1)
    oos_end = date(2026, 11, 21)  # 20 valid OOS days

    prior_days = (
        [oos_start - timedelta(days=d) for d in range(130, 106, -1)]
        + [oos_start - timedelta(days=d) for d in range(6, 0, -1)]
    )
    oos_days = [oos_start + timedelta(days=i) for i in range(20)]
    all_days = prior_days + oos_days

    candles: list[Candle] = []
    bars_desc: list[list[Any]] = []
    for idx, d in enumerate(all_days):
        close_p = "103" if idx % 2 == 0 else "101"
        candles.append(
            Candle(
                day_utc=d,
                open_usd=Decimal("100"),
                high_usd=Decimal("105"),
                low_usd=Decimal("98"),
                close_usd=Decimal(close_p),
                volume_usd=Decimal("5000000"),
            )
        )
        ts = int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp())
        bars_desc.append([ts, "100", "105", "98", close_p, "5000000"])
    bars_desc.reverse()

    # Direct core execution
    bt_req = BacktestRequest(
        pool_address=pool_addr,
        selected_mint=mint_addr,
        start_date=oos_start,
        end_date=oos_end,
        initial_capital_usd=Decimal("10000"),
        train_bars=30,
        test_bars=20,
    )
    core_series = OhlcvSeriesResult(
        pool_address=pool_addr,
        selected_mint=mint_addr,
        token_side="base",
        candles=candles,
        source=SourceMeta(
            provider="coingecko",
            mode="live",
            fetched_at_utc=frozen_clock.now_utc(),
            stale=False,
        ),
    )
    core_res = run_walk_forward(bt_req, core_series, as_of_utc=frozen_clock.now_utc())
    assert len(core_res.points) == 20

    # API execution over MockTransport
    fds = FixtureDataSource(
        DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False).fixture_dir
    )
    pool_payload = fds.dispatch(f"/onchain/networks/solana/pools/{pool_addr}")

    def _sparse_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(f"/pools/{pool_addr}"):
            return httpx.Response(200, json=pool_payload)
        before_ts = int(request.url.params["before_timestamp"])
        limit = int(request.url.params["limit"])
        filtered = [b for b in bars_desc if b[0] <= before_ts][: min(limit, 180)]
        return httpx.Response(
            200,
            json={"data": {"id": "ohlcv", "type": "ohlcv", "attributes": {"ohlcv_list": filtered}}},
        )

    app = create_app(
        settings=DataSettings.from_env(
            {"DATA_MODE": "live", "COINGECKO_API_KEY": "test-sparse-key"},
            load_dotenv_file=False,
        ),
        transport=httpx.MockTransport(_sparse_handler),
        clock_fn=frozen_clock.now_utc,
        monotonic_fn=frozen_clock.monotonic,
        sleep_fn=frozen_clock.async_sleep,
    )
    with TestClient(app) as tc:
        resp = tc.post(
            "/api/backtests/walk-forward",
            json={
                "pool_address": pool_addr,
                "selected_mint": mint_addr,
                "start_date": oos_start.isoformat(),
                "end_date": oos_end.isoformat(),
                "initial_capital_usd": "10000",
                "train_bars": 30,
                "test_bars": 20,
            },
        )
        assert resp.status_code == 200
        api_json = _strict_json(resp)
        core_json = core_res.model_dump(mode="json")

        assert len(api_json["points"]) == 20
        assert api_json["points"] == core_json["points"]
        assert api_json["metrics"] == core_json["metrics"]
        assert api_json["folds"] == core_json["folds"]
        assert api_json["counts"] == core_json["counts"]
