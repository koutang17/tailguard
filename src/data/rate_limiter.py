"""Client-side burst and rolling-window rate limits, concurrency, and Retry-After."""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import AsyncIterator

from src.data.validators import ensure_utc_datetime

MonotonicClock = Callable[[], float]
AsyncSleep = Callable[[float], Awaitable[None]]
_WINDOW_S = 60.0


def parse_retry_after_seconds(
    header_value: str | None,
    *,
    now_utc: datetime | None = None,
) -> float | None:
    """Parse HTTP `Retry-After` (delta-seconds or HTTP-date) into non-negative seconds."""
    if header_value is None:
        return None
    raw = header_value.strip()
    if not raw:
        return None

    try:
        seconds = float(raw)
        if seconds >= 0.0 and seconds == seconds and seconds != float("inf"):
            return seconds
    except ValueError:
        pass

    try:
        retry_dt = parsedate_to_datetime(raw)
        if retry_dt.tzinfo is None:
            retry_dt = retry_dt.replace(tzinfo=UTC)
        ref_now = ensure_utc_datetime(now_utc) if now_utc is not None else datetime.now(UTC)
        delta = (retry_dt.astimezone(UTC) - ref_now).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return None


class AsyncRateLimiter:
    """Proactive client rate limiter enforcing 30 req/min, burst 5, and <=2 concurrency."""

    def __init__(
        self,
        *,
        requests_per_minute: int = 30,
        burst_size: int = 5,
        max_concurrency: int = 2,
        monotonic_fn: MonotonicClock = time.monotonic,
        sleep_fn: AsyncSleep = asyncio.sleep,
    ) -> None:
        if requests_per_minute <= 0:
            raise ValueError("requests_per_minute must be positive.")
        if burst_size <= 0:
            raise ValueError("burst_size must be positive.")
        if max_concurrency <= 0 or max_concurrency > 2:
            raise ValueError("max_concurrency must be between 1 and 2 per SPEC §2.2.")

        self.requests_per_minute = requests_per_minute
        self.burst_size = burst_size
        self.max_concurrency = max_concurrency
        self._refill_rate_per_s: float = requests_per_minute / _WINDOW_S
        self._capacity: float = float(burst_size)
        self._tokens: float = float(burst_size)
        self._monotonic = monotonic_fn
        self._sleep = sleep_fn
        self._last_refill_s: float = self._monotonic()
        self._recent_starts: deque[float] = deque()

        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._bucket_lock = asyncio.Lock()

        # Telemetry for deterministic unit-test assertions
        self._active_count: int = 0
        self.max_observed_concurrency: int = 0
        self.total_acquired: int = 0
        self.sleep_History_s: list[float] = []

    def _refill_locked(self, now_s: float) -> None:
        elapsed = max(0.0, now_s - self._last_refill_s)
        if elapsed > 0.0:
            self._tokens = min(self._capacity, self._tokens + elapsed * self._refill_rate_per_s)
            self._last_refill_s = now_s

    async def _consume_one_token(self) -> None:
        while True:
            async with self._bucket_lock:
                now_s = self._monotonic()
                self._refill_locked(now_s)
                while self._recent_starts and now_s - self._recent_starts[0] >= _WINDOW_S:
                    self._recent_starts.popleft()
                window_full = len(self._recent_starts) >= self.requests_per_minute
                if self._tokens >= 1.0 and not window_full:
                    self._tokens -= 1.0
                    self._recent_starts.append(now_s)
                    self.total_acquired += 1
                    return
                token_wait = max(0.0, 1.0 - self._tokens) / self._refill_rate_per_s
                window_wait = _WINDOW_S - (now_s - self._recent_starts[0]) if window_full else 0.0
                wait_s = max(token_wait, window_wait, math.ulp(now_s))
            self.sleep_History_s.append(wait_s)
            await self._sleep(wait_s)

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        """Acquire a concurrency slot and permission to start one upstream attempt."""
        async with self._semaphore:
            self._active_count += 1
            if self._active_count > self.max_observed_concurrency:
                self.max_observed_concurrency = self._active_count
            try:
                await self._consume_one_token()
                yield
            finally:
                self._active_count -= 1
