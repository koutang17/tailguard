"""Tests for configuration precedence, fail-closed live mode, base58 guards, and zero secret leakage."""

from __future__ import annotations

import logging
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

import httpx
import pytest

from src.config import COINGECKO_AUTH_HEADER, COINGECKO_PRO_BASE_URL, PROJECT_ROOT, DataSettings
from src.data.cache import CacheKey
from src.data.client import CoinGeckoAnalystClient
from src.data.errors import TailGuardDataError


def test_schemas_can_be_imported_before_the_data_package() -> None:
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from src.schemas import PoolSnapshot; "
            "from src.data import CoinGeckoAnalystClient, DataSettings, TailGuardDataError",
        ],
        cwd=PROJECT_ROOT,
        check=True,
    )


def test_api_key_priority_and_fallback() -> None:
    """COINGECKO_API_KEY takes precedence; COINGECKO_PRO_API_KEY is used as fallback."""
    both = DataSettings.from_env(
        {
            "DATA_MODE": "live",
            "COINGECKO_API_KEY": "primary-analyst-key",
            "COINGECKO_PRO_API_KEY": "fallback-pro-key",
        },
        load_dotenv_file=False,
    )
    assert both.key_configured is True
    assert both.key_source == "COINGECKO_API_KEY"
    assert both.require_live_api_key() == "primary-analyst-key"

    fallback_when_missing = DataSettings.from_env(
        {
            "DATA_MODE": "live",
            "COINGECKO_PRO_API_KEY": "fallback-pro-key",
        },
        load_dotenv_file=False,
    )
    assert fallback_when_missing.key_configured is True
    assert fallback_when_missing.key_source == "COINGECKO_PRO_API_KEY"
    assert fallback_when_missing.require_live_api_key() == "fallback-pro-key"

    fallback_when_blank_or_placeholder = DataSettings.from_env(
        {
            "DATA_MODE": "live",
            "COINGECKO_API_KEY": "   ",
            "COINGECKO_PRO_API_KEY": "fallback-after-blank",
        },
        load_dotenv_file=False,
    )
    assert fallback_when_blank_or_placeholder.require_live_api_key() == "fallback-after-blank"

    placeholder_only = DataSettings.from_env(
        {
            "DATA_MODE": "live",
            "COINGECKO_API_KEY": "replace_with_your_coingecko_analyst_key",
        },
        load_dotenv_file=False,
    )
    assert placeholder_only.key_configured is False
    assert placeholder_only.key_source == "none"


def test_dotenv_file_loading_and_env_override(tmp_path: Path) -> None:
    dotenv_file = tmp_path / ".env"
    dotenv_file.write_text(
        "COINGECKO_API_KEY=dotenv-secret-key\nCOINGECKO_API_TIER=analyst\n",
        encoding="utf-8",
    )

    from_dotenv = DataSettings.from_env(
        {},
        load_dotenv_file=True,
        dotenv_path=dotenv_file,
    )
    assert from_dotenv.require_live_api_key() == "dotenv-secret-key"

    overridden = DataSettings.from_env(
        {"COINGECKO_API_KEY": "runtime-override-key"},
        load_dotenv_file=True,
        dotenv_path=dotenv_file,
    )
    assert overridden.require_live_api_key() == "runtime-override-key"


async def test_live_missing_key(fixture_manifest: dict) -> None:
    """SPEC #2: DATA_MODE=live without key fails closed with 503 UPSTREAM_NOT_CONFIGURED and never downgrades."""
    settings = DataSettings.from_env({"DATA_MODE": "live", "COINGECKO_API_KEY": ""}, load_dotenv_file=False)
    assert settings.data_mode == "live"
    assert settings.key_configured is False

    pool_addr = fixture_manifest["pools"]["MID_NVDAX_USDC_ORCA"]
    mint_addr = fixture_manifest["mints"]["NVDAX_PRIMARY"]

    transport_called = False

    def _unexpected_handler(request: httpx.Request) -> httpx.Response:
        nonlocal transport_called
        transport_called = True
        return httpx.Response(200, json={"data": []})

    async with CoinGeckoAnalystClient(
        settings,
        transport=httpx.MockTransport(_unexpected_handler),
    ) as client:
        health = client.health_status()
        assert health.status == "degraded"
        assert health.mode == "live"
        assert health.key_configured is False
        assert health.provider_reachable is None
        assert "key" not in health.model_dump_json().lower() or "key_configured" in health.model_dump_json()

        calls = [
            client.verify_solana_network(),
            client.get_top_pools(),
            client.get_new_pools(),
            client.search_pools("NVDAx"),
            client.get_token_pools(mint_addr),
            client.get_pool(pool_addr, selected_mint=mint_addr),
            client.get_daily_ohlcv(
                pool_addr,
                selected_mint=mint_addr,
                start_date=date(2026, 9, 1),
                end_date=date(2026, 11, 1),
            ),
        ]
        for coro in calls:
            with pytest.raises(TailGuardDataError) as exc_info:
                await coro
            err = exc_info.value
            assert err.http_status == 503
            assert err.code == "UPSTREAM_NOT_CONFIGURED"
            body = err.to_dict()
            assert set(body.keys()) == {"error"}
            assert set(body["error"].keys()) == {"code", "message", "retry_after_s"}
            assert body["error"]["code"] == "UPSTREAM_NOT_CONFIGURED"
            assert body["error"]["retry_after_s"] is None

    assert transport_called is False


def test_no_hardcoded_api_key() -> None:
    """SPEC #3: Static scan of src/ and fixtures/ ensures zero hardcoded keys or URL key params."""
    suspicious_patterns = [
        re.compile(r"CG-[A-Za-z0-9]{16,}"),
        re.compile(r"x_cg_pro_api_key\s*="),
        re.compile(r"https?://[^\s\"']*\?[^\s\"']*x[-_]cg[-_]pro[-_]api[-_]key", re.IGNORECASE),
        re.compile(r"BEGIN (?:RSA |EC )?PRIVATE KEY"),
    ]
    scanned_files = 0
    for folder in (PROJECT_ROOT / "src", PROJECT_ROOT / "fixtures"):
        for path in folder.rglob("*"):
            if not path.is_file() or path.suffix not in {".py", ".json"}:
                continue
            # errors.py & cache.py intentionally list forbidden key names for redaction/blocking
            content = path.read_text(encoding="utf-8")
            scanned_files += 1
            for pat in suspicious_patterns:
                if path.name in {"errors.py", "cache.py"} and "x_cg_pro_api_key" in pat.pattern:
                    continue
                assert not pat.search(content), f"Suspicious secret pattern {pat.pattern} found in {path}"
    assert scanned_files >= 8


async def test_zero_secret_leakage_in_headers_logs_errors_and_cache(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify API key is sent strictly via x-cg-pro-api-key header and never leaks into URLs, logs, errors, or cache."""
    secret_key = "CG-SUPER-SECRET-ANALYST-KEY-998877"
    settings = DataSettings.from_env(
        {
            "DATA_MODE": "live",
            "COINGECKO_API_KEY": secret_key,
        },
        load_dotenv_file=False,
    )

    assert secret_key not in repr(settings)
    assert secret_key not in str(settings)
    assert secret_key not in settings.model_dump_json()
    assert "api_key" not in settings.model_dump()
    assert settings.base_url == COINGECKO_PRO_BASE_URL

    # CacheKey must reject secret query parameters
    with pytest.raises(ValueError, match="forbidden"):
        CacheKey.build(mode="live", path="/onchain/networks", params={"x_cg_pro_api_key": secret_key})
    with pytest.raises(ValueError, match="forbidden"):
        CacheKey.build(mode="live", path="/onchain/networks", params={"x-cg-pro-api-key": secret_key})

    seen_requests: list[httpx.Request] = []

    def _mock_401_echoing_secret(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        # Even if upstream maliciously echoes the key in the response body, client must never leak it!
        return httpx.Response(
            401,
            json={"error": f"Invalid key {secret_key} in x-cg-pro-api-key={secret_key}"},
            extensions={"reason_phrase": secret_key.encode("ascii")},
        )

    caplog.set_level(logging.INFO, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="tailguard.data")
    async with CoinGeckoAnalystClient(
        settings,
        transport=httpx.MockTransport(_mock_401_echoing_secret),
    ) as client:
        logger = logging.getLogger("tailguard.data")
        logger.warning("Diagnostic header check x-cg-pro-api-key: %s", secret_key)

        with pytest.raises(TailGuardDataError) as invalid_query:
            await client.search_pools(secret_key)
        assert invalid_query.value.code == "VALIDATION_ERROR"
        assert secret_key not in str(invalid_query.value)
        assert not seen_requests

        with pytest.raises(TailGuardDataError) as exc_info:
            await client.verify_solana_network()

        err = exc_info.value
        assert err.http_status == 503
        assert err.code == "UPSTREAM_AUTH"
        assert err.__cause__ is None  # Raw httpx error with .request.headers must be detached!
        assert secret_key not in str(err)
        assert secret_key not in repr(err)
        assert secret_key not in str(err.to_dict())

    assert len(seen_requests) == 1
    req = seen_requests[0]
    assert req.headers.get(COINGECKO_AUTH_HEADER) == secret_key
    assert secret_key not in str(req.url)
    assert "api_key" not in str(req.url).lower()
    assert secret_key not in caplog.text


@pytest.mark.parametrize(("status", "code"), [(429, "UPSTREAM_RATE_LIMIT"), (503, "UPSTREAM_UNAVAILABLE")])
async def test_long_retry_after_is_preserved_without_retrying_early(status: int, code: str) -> None:
    settings = DataSettings.from_env(
        {"DATA_MODE": "live", "COINGECKO_API_KEY": "synthetic-test-credential"},
        load_dotenv_file=False,
    )
    requests = []

    def unavailable(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, headers={"Retry-After": "90"})

    async def fail_on_sleep(delay: float) -> None:
        pytest.fail(f"Must not retry early after {delay}s")

    async with CoinGeckoAnalystClient(
        settings, transport=httpx.MockTransport(unavailable), sleep_fn=fail_on_sleep
    ) as client:
        with pytest.raises(TailGuardDataError) as raised:
            await client.verify_solana_network()

    assert len(requests) == 1
    assert raised.value.code == code
    assert raised.value.retry_after_s == 90


async def test_solana_base58_validation_blocks_injection() -> None:
    """Symbols, path traversal, and invalid base58 characters fail with 422 VALIDATION_ERROR."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    invalid_inputs = [
        "SOL",
        "NVDAx",
        "../networks/eth/pools",
        "So11111111111111111111111111111111111111112?x=1",
        "0OIl111111111111111111111111111111111111111",  # Contains forbidden 0, O, I, l
        "",
    ]
    async with CoinGeckoAnalystClient(settings) as client:
        for bad in invalid_inputs:
            with pytest.raises(TailGuardDataError) as exc_info:
                await client.get_pool(bad)
            assert exc_info.value.http_status == 422
            assert exc_info.value.code == "VALIDATION_ERROR"

            with pytest.raises(TailGuardDataError) as exc_info2:
                await client.get_token_pools(bad)
            assert exc_info2.value.http_status == 422
            assert exc_info2.value.code == "VALIDATION_ERROR"
