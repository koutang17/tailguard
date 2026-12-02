"""Shared offline pytest fixtures and hard socket-level network firewall."""

from __future__ import annotations

import json
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.config import DEFAULT_FIXTURE_DIR

_REAL_SOCKET_CONNECT = socket.socket.connect


class FrozenClock:
    """Deterministic controllable clock for both UTC wall time and monotonic seconds."""

    def __init__(self, initial_utc: datetime | None = None) -> None:
        self._utc = initial_utc or datetime(2026, 12, 2, 8, 0, 0, tzinfo=UTC)
        self._mono = 1000.0

    def now_utc(self) -> datetime:
        return self._utc

    def monotonic(self) -> float:
        return self._mono

    def advance(self, seconds: float) -> None:
        self._utc = self._utc + timedelta(seconds=seconds)
        self._mono += seconds

    async def async_sleep(self, seconds: float) -> None:
        self.advance(max(0.0, seconds))


@pytest.fixture(autouse=True)
def isolate_offline_env_and_block_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guarantee 100% offline execution and isolate tests from any local .env keys."""
    monkeypatch.setenv("TAILGUARD_DISABLE_DOTENV", "1")
    monkeypatch.setenv("DATA_MODE", "fixture")
    monkeypatch.delenv("COINGECKO_API_KEY", raising=False)
    monkeypatch.delenv("COINGECKO_PRO_API_KEY", raising=False)

    def _blocked_http_transport(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(
            "Real HTTP network transport is strictly forbidden during offline unit tests!"
        )

    def _guarded_socket_connect(sock: socket.socket, address: Any) -> Any:
        # Windows asyncio ProactorEventLoop uses socket.socketpair() over 127.0.0.1 loopback
        # for its internal self-pipe wakeup; block all non-loopback socket connections.
        if isinstance(address, tuple) and len(address) >= 2 and address[0] in ("127.0.0.1", "::1"):
            return _REAL_SOCKET_CONNECT(sock, address)
        raise AssertionError(
            f"Outbound network socket connection to {address!r} is strictly forbidden during offline unit tests!"
        )

    def _blocked_create_connection(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(
            "Outbound socket.create_connection is strictly forbidden during offline unit tests!"
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _blocked_http_transport)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _blocked_http_transport)
    monkeypatch.setattr(socket.socket, "connect", _guarded_socket_connect)
    monkeypatch.setattr(socket, "create_connection", _blocked_create_connection)


@pytest.fixture
def frozen_clock() -> FrozenClock:
    return FrozenClock(datetime(2026, 12, 2, 8, 0, 0, tzinfo=UTC))


@pytest.fixture(scope="session")
def fixture_manifest() -> dict[str, Any]:
    manifest_path: Path = DEFAULT_FIXTURE_DIR / "manifest.json"
    return json.loads(manifest_path.read_text(encoding="utf-8"))
