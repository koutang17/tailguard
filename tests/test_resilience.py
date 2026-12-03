"""Offline resilience tests for the public API and shared upstream coordination."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from src.api.app import create_app
from src.config import DEFAULT_FIXTURE_DIR, DataSettings
from src.data.cache import CacheKey, ModeIsolatedCache
from src.data.errors import TailGuardDataError
from src.data.fixture import FixtureDataSource
from tests.conftest import FrozenClock

_SYNTHETIC_SECRET = "fixture-only-resilience-auth-73xm"
_ATTRIBUTION = "Data by Coingecko API"
_POOL_PATH = "/onchain/networks/solana/pools/"
_WAIT_SECONDS = 5


def _strict_json(response: httpx.Response) -> Any:
    def reject(token: str) -> Any:
        raise AssertionError(f"Nonstandard JSON token returned: {token}")

    return json.loads(response.text, parse_constant=reject)


def _error(response: httpx.Response, code: str, retry_after: int | None = None) -> None:
    assert response.status_code == 503
    body = _strict_json(response)
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "retry_after_s"}
    assert body["error"]["code"] == code
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    assert body["error"]["retry_after_s"] == retry_after


def _mock_live_app(clock: FrozenClock, handler, *, credential: str | None = _SYNTHETIC_SECRET):
    environ = {"DATA_MODE": "live"}
    if credential is not None:
        environ["COINGECKO_API_KEY"] = credential
    return create_app(
        settings=DataSettings.from_env(environ, load_dotenv_file=False),
        transport=httpx.MockTransport(handler),
        clock_fn=clock.now_utc,
        monotonic_fn=clock.monotonic,
        sleep_fn=clock.async_sleep,
    )


@pytest.mark.parametrize("distinct", (1, 3), ids=("one-shared-key", "three-distinct-keys"))
def test_resilience_threaded_pool_reads_coalesce_and_respect_concurrency(
    frozen_clock: FrozenClock, fixture_manifest: dict[str, Any], distinct: int
) -> None:
    pairs = [
        (fixture_manifest["pools"][pool], fixture_manifest["mints"][mint])
        for pool, mint in (
            ("MID_NVDAX_USDC_ORCA", "NVDAX_PRIMARY"),
            ("RWA_SPYX_USDC", "SPYX_RWA"),
            ("THIN_MICRO_USDC", "TGMICRO"),
        )[:distinct]
    ]
    requests = pairs * (9 // distinct)
    gate = Barrier(len(requests) + 1, timeout=_WAIT_SECONDS)
    release = Event()
    overlap = Event()
    all_arrived = Event()
    upstream_calls: Counter[str] = Counter()
    active = peak = arrived = 0
    source = FixtureDataSource(DEFAULT_FIXTURE_DIR)
    payloads = {pool: source.dispatch(_POOL_PATH + pool) for pool, _mint in pairs}

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        pool = request.url.path.rsplit("/", 1)[-1]
        upstream_calls[pool] += 1
        active += 1
        peak = max(peak, active)
        if active == min(2, distinct):
            overlap.set()
        try:
            if not await asyncio.to_thread(release.wait, _WAIT_SECONDS):
                raise httpx.ReadTimeout("Mock upstream gate timed out.", request=request)
            return httpx.Response(200, json=payloads[pool])
        finally:
            active -= 1

    app = _mock_live_app(frozen_clock, handler)

    async def bounded_app(scope, receive, send):
        nonlocal arrived
        if scope["type"] == "http":
            arrived += 1
            if arrived == len(requests):
                all_arrived.set()
            async with asyncio.timeout(_WAIT_SECONDS * 2):
                await app(scope, receive, send)
        else:
            await app(scope, receive, send)

    with TestClient(bounded_app) as client, ThreadPoolExecutor(max_workers=len(requests)) as workers:
        def fetch(target: tuple[str, str]) -> httpx.Response:
            pool, mint = target
            gate.wait()
            return client.get(f"/api/pools/{pool}", params={"selected_mint": mint})

        futures = [workers.submit(fetch, key) for key in requests]
        try:
            gate.wait()
            assert all_arrived.wait(_WAIT_SECONDS), "HTTP requests did not reach the same app"
            assert overlap.wait(_WAIT_SECONDS), "Expected independent upstream requests to overlap"
            assert sum(upstream_calls.values()) == min(2, distinct)
        finally:
            release.set()
        responses = [future.result(timeout=_WAIT_SECONDS * 2) for future in futures]
        for response, (pool, mint) in zip(responses, requests, strict=True):
            assert response.status_code == 200
            body = _strict_json(response)
            assert body["pool"]["pool_address"] == pool
            assert body["pool"]["selected_mint"] == mint
            assert body["source"]["attribution"] == _ATTRIBUTION

    assert upstream_calls == Counter({pool: 1 for pool, _mint in pairs})
    assert peak == min(2, distinct)


def test_resilience_rolling_sixty_seconds_counts_retry_attempts(frozen_clock: FrozenClock) -> None:
    starts: list[float] = []
    attempts: Counter[str] = Counter()
    origin = frozen_clock.monotonic()

    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        starts.append(frozen_clock.monotonic() - origin)
        attempts[query] += 1
        if attempts[query] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"data": [], "included": []})

    with TestClient(_mock_live_app(frozen_clock, handler)) as client:
        for index in range(20):
            response = client.get("/api/pools", params={"view": "search", "query": f"load-{index}"})
            assert response.status_code == 200
            assert _strict_json(response)["source"]["attribution"] == _ATTRIBUTION

    assert len(attempts) == 20 and set(attempts.values()) == {2}
    assert len(starts) == 40
    assert starts[:5] == [0.0] * 5
    assert starts[5] == 2.0
    assert all(starts[i + 30] - starts[i] >= 60 for i in range(len(starts) - 30))


@pytest.mark.parametrize("cancel_leader", (True, False), ids=("leader", "follower"))
async def test_resilience_cancelled_waiters_keep_one_inflight_upstream(
    frozen_clock: FrozenClock, cancel_leader: bool
) -> None:
    cache = ModeIsolatedCache(clock_fn=frozen_clock.now_utc)
    key = CacheKey.build(mode="live", path="/onchain/networks/solana/pools")
    first_started, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def fetch() -> str:
        nonlocal calls
        calls += 1
        first_started.set()
        await release.wait()
        return "market data"

    def read():
        return asyncio.create_task(cache.get_or_fetch(key, ttl_s=30, fetcher=fetch))

    leader = read()
    tasks = [leader]
    try:
        await asyncio.wait_for(first_started.wait(), 1)
        if cancel_leader:
            cancelled = leader
        else:
            cancelled = read()
            tasks.append(cancelled)
            await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        joining = read()
        tasks.append(joining)
        # Both new waiter and its potential fetch task get a turn before release.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert calls == 1
        release.set()
        value, meta = await asyncio.wait_for(joining, 1)
        assert value == "market data"
        assert meta.from_cache and not meta.stale_fallback
        assert meta.fetched_at_utc == frozen_clock.now_utc()
        assert (await read())[1].from_cache
        assert calls == 1
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 1)


async def test_resilience_orphaned_failed_fetch_is_reaped_and_retryable(frozen_clock: FrozenClock) -> None:
    cache = ModeIsolatedCache(clock_fn=frozen_clock.now_utc)
    key = CacheKey.build(mode="live", path="/onchain/networks/solana/pools")
    started, release, failing = asyncio.Event(), asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    prior_handler = loop.get_exception_handler()
    unhandled: list[dict[str, Any]] = []

    async def unavailable() -> str:
        started.set()
        await release.wait()
        failing.set()
        raise TailGuardDataError("UPSTREAM_UNAVAILABLE", "Synthetic orphaned fetch failure.")

    async def recovered() -> str:
        return "new upstream data"

    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    try:
        waiter = asyncio.create_task(cache.get_or_fetch(key, ttl_s=30, fetcher=unavailable))
        await asyncio.wait_for(started.wait(), 1)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        del waiter
        release.set()
        await asyncio.wait_for(failing.wait(), 1)
        value, meta = await asyncio.wait_for(cache.get_or_fetch(key, ttl_s=30, fetcher=recovered), 1)
        assert value == "new upstream data"
        assert not meta.from_cache and not meta.stale_fallback
        gc.collect()
        await asyncio.sleep(0)
        assert unhandled == []
    finally:
        release.set()
        loop.set_exception_handler(prior_handler)


@pytest.mark.parametrize(("retry_after", "expected", "attempt_count"), [
    ("7", 7, 2), (None, None, 2), ("90", 90, 1),
])
def test_resilience_public_429_response_preserves_retry_hint(
    frozen_clock: FrozenClock, retry_after: str | None, expected: int | None, attempt_count: int
) -> None:
    starts: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        starts.append(frozen_clock.monotonic())
        headers = {"Retry-After": retry_after} if retry_after is not None else {}
        return httpx.Response(429, headers=headers)

    with TestClient(_mock_live_app(frozen_clock, handler)) as client:
        _error(client.get("/api/pools"), "UPSTREAM_RATE_LIMIT", expected)

    assert len(starts) == attempt_count
    if retry_after == "7":
        assert starts[1] - starts[0] == 7
    elif retry_after is None:
        assert 0.5 <= starts[1] - starts[0] <= 0.625


@pytest.mark.parametrize("fault", [
    "connect-timeout", "read-timeout", "connect-error", 500, 502, 503, 504,
    "malformed-json", "missing-data", "nonfinite",
])
def test_resilience_failed_upstream_is_never_converted_to_fixture_or_success(
    frozen_clock: FrozenClock, fault: int | str
) -> None:
    attempts = 0
    transport_errors = {
        "connect-timeout": httpx.ConnectTimeout,
        "read-timeout": httpx.ReadTimeout,
        "connect-error": httpx.ConnectError,
    }
    invalid_payloads = {
        "malformed-json": b'{"data": []',
        "missing-data": b'{"included": []}',
        "nonfinite": b'{"data": [NaN]}',
    }

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if fault in transport_errors:
            raise transport_errors[fault]("Synthetic offline transport failure.", request=request)
        if isinstance(fault, int):
            return httpx.Response(fault, headers={"Retry-After": "0"}, json={"error": "Mock origin failure."})
        return httpx.Response(200, content=invalid_payloads[fault])

    with TestClient(_mock_live_app(frozen_clock, handler)) as client:
        if fault in invalid_payloads:
            _error(client.get("/api/pools"), "UPSTREAM_BAD_DATA")
            assert attempts == 1
        else:
            _error(client.get("/api/pools"), "UPSTREAM_UNAVAILABLE", 0 if isinstance(fault, int) else None)
            assert attempts == 2


def test_resilience_fresh_ttl_and_stale_quote_expires_after_three_hundred_seconds(
    frozen_clock: FrozenClock, fixture_manifest: dict[str, Any]
) -> None:
    fixture = FixtureDataSource(DEFAULT_FIXTURE_DIR)
    pool = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    mint = fixture_manifest["mints"]["NVDAX_PRIMARY"]
    origin = frozen_clock.now_utc()
    calls: Counter[str] = Counter()
    fail = False

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v3")
        calls[path] += 1
        if fail:
            return httpx.Response(503, headers={"Retry-After": "0"})
        return httpx.Response(200, json=fixture.dispatch(path, dict(request.url.params)))

    body = {
        "pool_address": pool,
        "selected_mint": mint,
        "capital_usd": "10000",
        "proposed_usd": "500",
        "spread_bps": "50",
    }
    with TestClient(_mock_live_app(frozen_clock, handler)) as client:
        first = client.post("/api/risk/quote", json=body)
        assert first.status_code == 200
        fresh = _strict_json(first)
        assert fresh["status"] == "OK" and fresh["recommended_usd"] != "0"
        assert fresh["source"]["mode"] == "live"
        assert fresh["source"]["attribution"] == _ATTRIBUTION
        assert not fresh["source"]["stale"]
        assert calls[_POOL_PATH + pool] == 1
        warm_calls = calls.copy()
        fail = True

        frozen_clock.advance(29)
        cached = client.post("/api/risk/quote", json=body)
        assert cached.status_code == 200
        assert _strict_json(cached)["status"] == "OK"
        assert calls == warm_calls

        for age, fail_count in [(45, 2), (121, 4), (300, 6), (301, 8)]:
            frozen_clock.advance(age - (frozen_clock.now_utc() - origin).total_seconds())
            response = client.post("/api/risk/quote", json=body)
            if age <= 300:
                assert response.status_code == 200
                quote = _strict_json(response)
                assert quote["status"] == "STALE_DATA"
                assert quote["recommended_usd"] == quote["safe_max_usd"] == "0"
                assert quote["source"]["attribution"] == _ATTRIBUTION
                assert quote["source"]["stale"] is True
                assert quote["source"]["snapshot_age_s"] == age
                assert quote["source"]["fetched_at_utc"] == fresh["source"]["fetched_at_utc"]
            else:
                _error(response, "UPSTREAM_UNAVAILABLE", 0)
            assert calls[_POOL_PATH + pool] == warm_calls[_POOL_PATH + pool] + fail_count
            assert sum(calls.values()) == sum(warm_calls.values()) + fail_count


@pytest.mark.parametrize(("upstream", "message", "code"), [
    (None, "", "UPSTREAM_NOT_CONFIGURED"),
    (401, "Invalid credentials.", "UPSTREAM_AUTH"),
    (403, "Forbidden for this origin.", "UPSTREAM_AUTH"),
    (403, "Upgrade your subscription plan.", "UPSTREAM_PLAN"),
])
def test_resilience_live_authentication_is_fail_closed_and_sanitized(
    frozen_clock: FrozenClock,
    caplog: pytest.LogCaptureFixture,
    upstream: int | None,
    message: str,
    code: str,
) -> None:
    requests: list[httpx.Request] = []
    fragment = _SYNTHETIC_SECRET[13:24]

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert upstream is not None
        return httpx.Response(
            upstream,
            json={"error": message + " " + _SYNTHETIC_SECRET},
            extensions={"reason_phrase": fragment.encode("ascii")},
        )

    with caplog.at_level(logging.DEBUG), TestClient(
        _mock_live_app(frozen_clock, handler, credential=_SYNTHETIC_SECRET if upstream else None)
    ) as client:
        response = client.get("/api/pools")
        _error(response, code)

    assert len(requests) == int(upstream is not None)
    if requests:
        assert requests[0].headers["x-cg-pro-api-key"] == _SYNTHETIC_SECRET
        assert _SYNTHETIC_SECRET not in str(requests[0].url)
    for exposed in (response.text, caplog.text):
        assert _SYNTHETIC_SECRET not in exposed
        assert fragment not in exposed


def test_resilience_dashboard_assets_stay_local_and_openapi_has_five_routes(
    frozen_clock: FrozenClock,
) -> None:
    with TestClient(_mock_live_app(frozen_clock, lambda _request: pytest.fail("Unexpected upstream"))) as client:
        spec = _strict_json(client.get("/openapi.json"))
        assert set(spec["paths"]) == {
            "/api/health", "/api/pools", "/api/pools/{pool_address}", "/api/risk/quote",
            "/api/backtests/walk-forward",
        }
        for path in ("/", "/static/tailguard/app.js", "/static/tailguard/styles.css"):
            response = client.get(path)
            assert response.status_code == 200
            assert _SYNTHETIC_SECRET not in response.text
            assert not any(host in response.text for host in (
                "jsdelivr.net", "unpkg.com", "cdnjs.cloudflare.com", "fonts.googleapis.com",
            ))
