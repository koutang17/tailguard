"""Mode-isolated TTL + stale-window cache with single-flight request deduplication."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Generic, TypeVar

from src.data.errors import TailGuardDataError
from src.data.validators import ensure_utc_datetime
from src.schemas import DataMode

T = TypeVar("T")

_FORBIDDEN_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "x-cg-pro-api-key",
        "x_cg_pro_api_key",
        "coingecko_api_key",
        "coingecko_pro_api_key",
        "api_key",
    }
)


def canonicalize_query(params: Mapping[str, Any] | None) -> tuple[tuple[str, str], ...]:
    """Build a deterministic sorted query tuple while forbidding any API key parameters."""
    if not params:
        return ()
    items: list[tuple[str, str]] = []
    for raw_k, raw_v in params.items():
        if raw_v is None:
            continue
        key = str(raw_k).strip()
        if key.lower() in _FORBIDDEN_QUERY_KEYS:
            raise ValueError(f"Secret parameter {key!r} is strictly forbidden in URLs/cache keys.")
        items.append((key, str(raw_v)))
    items.sort(key=lambda pair: (pair[0], pair[1]))
    return tuple(items)


@dataclass(frozen=True)
class CacheKey:
    """Strictly mode-isolated cache key (`mode + path + canonical_sorted_query`)."""

    mode: DataMode
    path: str
    query: tuple[tuple[str, str], ...]

    @classmethod
    def build(
        cls,
        *,
        mode: DataMode,
        path: str,
        params: Mapping[str, Any] | None = None,
    ) -> CacheKey:
        normalized_path = "/" + path.lstrip("/")
        return cls(mode=mode, path=normalized_path, query=canonicalize_query(params))


@dataclass(frozen=True)
class CacheEntry(Generic[T]):
    value: T
    fetched_at_utc: datetime
    ttl_s: float
    max_stale_s: float


@dataclass(frozen=True)
class CacheResultMeta:
    from_cache: bool
    stale_fallback: bool
    fetched_at_utc: datetime
    age_s: float


class ModeIsolatedCache:
    """In-memory cache with physically isolated `live` / `fixture` namespaces and single-flight."""

    def __init__(self, *, clock_fn: Callable[[], datetime]) -> None:
        self._clock_fn = clock_fn
        self._namespaces: dict[DataMode, dict[tuple[str, tuple[tuple[str, str], ...]], CacheEntry[Any]]] = {
            "live": {},
            "fixture": {},
        }
        self._inflight: dict[CacheKey, asyncio.Task[tuple[Any, datetime]]] = {}
        self._lock = asyncio.Lock()

    def _now_utc(self) -> datetime:
        return ensure_utc_datetime(self._clock_fn())

    def _finish_fetch(self, key: CacheKey, task: asyncio.Task[tuple[Any, datetime]]) -> None:
        # Runs on the owning event loop, with no suspension between check and removal.
        if self._inflight.get(key) is task:
            self._inflight.pop(key)
        if not task.cancelled():
            # No waiter may remain after cancellation. Retrieve any exception
            # here to prevent an unhandled task error while preserving awaiters' results.
            task.exception()

    def namespace_size(self, mode: DataMode) -> int:
        return len(self._namespaces[mode])

    def keys_for_mode(self, mode: DataMode) -> list[CacheKey]:
        return [
            CacheKey(mode=mode, path=p, query=q)
            for (p, q) in self._namespaces[mode].keys()
        ]

    def clear(self, mode: DataMode | None = None) -> None:
        if mode is None:
            self._namespaces["live"].clear()
            self._namespaces["fixture"].clear()
        else:
            self._namespaces[mode].clear()

    def peek(self, key: CacheKey) -> tuple[Any, CacheResultMeta] | None:
        """Inspect cached item in `key.mode` namespace without triggering a fetch."""
        bucket = self._namespaces[key.mode]
        entry = bucket.get((key.path, key.query))
        if entry is None:
            return None
        now_utc = self._now_utc()
        age_s = max(0.0, (now_utc - entry.fetched_at_utc).total_seconds())
        if age_s < entry.ttl_s:
            return entry.value, CacheResultMeta(
                from_cache=True,
                stale_fallback=False,
                fetched_at_utc=entry.fetched_at_utc,
                age_s=age_s,
            )
        if age_s <= entry.max_stale_s:
            return entry.value, CacheResultMeta(
                from_cache=True,
                stale_fallback=True,
                fetched_at_utc=entry.fetched_at_utc,
                age_s=age_s,
            )
        return None

    async def get_or_fetch(
        self,
        key: CacheKey,
        *,
        ttl_s: float,
        max_stale_s: float | None = None,
        allow_stale_on_error: bool = True,
        fetcher: Callable[[], Awaitable[T]],
    ) -> tuple[T, CacheResultMeta]:
        """Return fresh cached value, coalesce concurrent callers, or fall back to bounded stale cache."""
        effective_max_stale = max_stale_s if max_stale_s is not None else ttl_s
        now_utc = self._now_utc()
        bucket = self._namespaces[key.mode]
        subkey = (key.path, key.query)

        existing = bucket.get(subkey)
        if existing is not None:
            age_s = max(0.0, (now_utc - existing.fetched_at_utc).total_seconds())
            if age_s < existing.ttl_s:
                return existing.value, CacheResultMeta(
                    from_cache=True,
                    stale_fallback=False,
                    fetched_at_utc=existing.fetched_at_utc,
                    age_s=age_s,
                )

        leader = False
        async with self._lock:
            # Re-check cache after acquiring lock in case a concurrent leader just populated it.
            now_utc = self._now_utc()
            existing = bucket.get(subkey)
            if existing is not None:
                age_s = max(0.0, (now_utc - existing.fetched_at_utc).total_seconds())
                if age_s < existing.ttl_s:
                    return existing.value, CacheResultMeta(
                        from_cache=True,
                        stale_fallback=False,
                        fetched_at_utc=existing.fetched_at_utc,
                        age_s=age_s,
                    )

            task = self._inflight.get(key)
            if task is not None and task.done():
                # A caller can arrive after task completion but before its
                # callback runs. Only a pending fetch should be shared.
                self._finish_fetch(key, task)
                task = None
            if task is None:
                leader = True

                async def _run() -> tuple[T, datetime]:
                    value = await fetcher()
                    fetched_ts = self._now_utc()
                    bucket[subkey] = CacheEntry(
                        value=value,
                        fetched_at_utc=fetched_ts,
                        ttl_s=ttl_s,
                        max_stale_s=effective_max_stale,
                    )
                    return value, fetched_ts

                task = asyncio.create_task(_run())
                self._inflight[key] = task
                task.add_done_callback(lambda done: self._finish_fetch(key, done))

        try:
            value, fetched_ts = await asyncio.shield(task)
            current_now = self._now_utc()
            age_s = max(0.0, (current_now - fetched_ts).total_seconds())
            return value, CacheResultMeta(
                from_cache=not leader,
                stale_fallback=False,
                fetched_at_utc=fetched_ts,
                age_s=age_s,
            )
        except TailGuardDataError as exc:
            if allow_stale_on_error and exc.code in ("UPSTREAM_RATE_LIMIT", "UPSTREAM_UNAVAILABLE"):
                fallback_entry = bucket.get(subkey)
                if fallback_entry is not None:
                    current_now = self._now_utc()
                    age_s = max(0.0, (current_now - fallback_entry.fetched_at_utc).total_seconds())
                    if age_s <= fallback_entry.max_stale_s:
                        return fallback_entry.value, CacheResultMeta(
                            from_cache=True,
                            stale_fallback=True,
                            fetched_at_utc=fallback_entry.fetched_at_utc,
                            age_s=age_s,
                        )
            raise
