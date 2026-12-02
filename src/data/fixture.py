"""Deterministic local JSON:API fixture backend with strict offline guarantees."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from src.data.errors import TailGuardDataError

# CoinGecko Onchain OHLCV endpoint covers at most ~6 months (~180 daily bars) per request.
FIXTURE_OHLCV_MAX_WINDOW_BARS = 180
FIXTURE_SEARCH_PAGE_SIZE = 20
FIXTURE_LIST_PAGE_SIZE = 20


class FixtureDataSource:
    """Serves official-shaped CoinGecko Onchain JSON:API payloads strictly from local files."""

    def __init__(self, fixture_dir: Path) -> None:
        self.fixture_dir = Path(fixture_dir)
        self._json_cache: dict[Path, Any] = {}

    def _read_json(self, relative_path: str) -> Any:
        target = self.fixture_dir / relative_path
        if not target.is_file():
            return None
        if target not in self._json_cache:
            try:
                self._json_cache[target] = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise TailGuardDataError(
                    code="UPSTREAM_BAD_DATA",
                    http_status=503,
                    message=f"Failed to parse local fixture {relative_path}: {exc}",
                ) from None
        return copy.deepcopy(self._json_cache[target])

    def _require_json(self, relative_path: str) -> dict[str, Any]:
        doc = self._read_json(relative_path)
        if not isinstance(doc, dict):
            raise TailGuardDataError(
                code="UPSTREAM_UNAVAILABLE",
                http_status=503,
                message=f"Required offline fixture file {relative_path} is missing.",
            )
        return doc

    def manifest(self) -> dict[str, Any]:
        """Return deterministic pool and mint address manifest for tests and demos."""
        return self._require_json("manifest.json")

    def dispatch(self, path: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Route an upstream-equivalent path & query to local fixture JSON."""
        query = dict(params or {})
        norm_path = "/" + path.strip("/")

        if norm_path == "/onchain/networks":
            return self._require_json("networks.json")

        if norm_path == "/onchain/networks/solana/pools":
            doc = self._require_json("top_pools.json")
            return self._paginate_list_doc(doc, page=int(query.get("page", 1)))

        if norm_path == "/onchain/networks/solana/new_pools":
            doc = self._require_json("new_pools.json")
            return self._paginate_list_doc(doc, page=int(query.get("page", 1)))

        if norm_path == "/onchain/search/pools":
            raw_q = str(query.get("query", "")).strip().lower()
            page = int(query.get("page", 1))
            catalog = self._require_json("pools_catalog.json")
            included = catalog.get("included", [])
            token_lookup = {
                item["id"]: item.get("attributes", {})
                for item in included
                if isinstance(item, Mapping) and item.get("type") == "token" and "id" in item
            }
            matched: list[dict[str, Any]] = []
            for pool in catalog.get("data", []):
                attrs = pool.get("attributes", {})
                rels = pool.get("relationships", {})
                base_id = rels.get("base_token", {}).get("data", {}).get("id", "")
                quote_id = rels.get("quote_token", {}).get("data", {}).get("id", "")
                base_meta = token_lookup.get(base_id, {})
                quote_meta = token_lookup.get(quote_id, {})
                haystack = " ".join(
                    str(part or "")
                    for part in (
                        attrs.get("address"),
                        attrs.get("name"),
                        base_meta.get("address"),
                        base_meta.get("symbol"),
                        base_meta.get("name"),
                        quote_meta.get("address"),
                        quote_meta.get("symbol"),
                        quote_meta.get("name"),
                    )
                ).lower()
                if raw_q and raw_q in haystack:
                    matched.append(pool)
            return self._paginate_rows(matched, included, page=page, page_size=FIXTURE_SEARCH_PAGE_SIZE)

        parts = norm_path.strip("/").split("/")
        # /onchain/networks/solana/tokens/{mint}/pools
        if len(parts) == 6 and parts[:4] == ["onchain", "networks", "solana", "tokens"] and parts[5] == "pools":
            mint = parts[4]
            page = int(query.get("page", 1))
            target_token_id = f"solana_{mint}"
            catalog = self._require_json("pools_catalog.json")
            included = catalog.get("included", [])
            matched = []
            for pool in catalog.get("data", []):
                rels = pool.get("relationships", {})
                base_id = rels.get("base_token", {}).get("data", {}).get("id")
                quote_id = rels.get("quote_token", {}).get("data", {}).get("id")
                if target_token_id in (base_id, quote_id):
                    cloned = copy.deepcopy(pool)
                    attrs = cloned.setdefault("attributes", {})
                    attrs["token_price_usd"] = (
                        attrs.get("base_token_price_usd")
                        if base_id == target_token_id
                        else attrs.get("quote_token_price_usd")
                    )
                    matched.append(cloned)
            return self._paginate_rows(matched, included, page=page, page_size=FIXTURE_LIST_PAGE_SIZE)

        # /onchain/networks/solana/pools/{pool_address}
        if len(parts) == 5 and parts[:4] == ["onchain", "networks", "solana", "pools"]:
            pool_address = parts[4]
            catalog = self._require_json("pools_catalog.json")
            for pool in catalog.get("data", []):
                if pool.get("attributes", {}).get("address") == pool_address:
                    return {
                        "data": pool,
                        "included": catalog.get("included", []),
                    }
            raise TailGuardDataError(
                code="POOL_NOT_FOUND",
                http_status=404,
                message=f"Pool {pool_address} not found in Solana fixture catalog.",
            )

        # /onchain/networks/solana/pools/{pool_address}/ohlcv/day
        if (
            len(parts) == 7
            and parts[:4] == ["onchain", "networks", "solana", "pools"]
            and parts[5:] == ["ohlcv", "day"]
        ):
            pool_address = parts[4]
            token_side = str(query.get("token", "base")).strip().lower()
            if token_side not in ("base", "quote"):
                raise TailGuardDataError(
                    code="VALIDATION_ERROR",
                    http_status=422,
                    message=f"Unsupported OHLCV token parameter {token_side!r}; expected 'base' or 'quote'.",
                )
            doc = self._read_json(f"ohlcv/{pool_address}_{token_side}.json")
            if doc is None:
                # Check if pool exists at all; if not, 404, else empty OHLCV list
                catalog = self._require_json("pools_catalog.json")
                exists = any(
                    p.get("attributes", {}).get("address") == pool_address
                    for p in catalog.get("data", [])
                )
                if not exists:
                    raise TailGuardDataError(
                        code="POOL_NOT_FOUND",
                        http_status=404,
                        message=f"Pool {pool_address} not found in Solana fixture catalog.",
                    )
                return {
                    "data": {
                        "id": f"solana_{pool_address}_day_{token_side}",
                        "type": "ohlcv",
                        "attributes": {"ohlcv_list": []},
                    }
                }

            raw_bars: list[list[Any]] = doc["data"]["attributes"]["ohlcv_list"]
            limit = min(int(query.get("limit", 1000)), 1000, FIXTURE_OHLCV_MAX_WINDOW_BARS)
            before_ts_raw = query.get("before_timestamp")
            if before_ts_raw is not None:
                before_ts = int(before_ts_raw)
                # CoinGecko `before_timestamp` includes the candle whose interval contains `before_ts`
                # (i.e. bar open timestamp `bar[0] <= before_ts`)!
                filtered = [bar for bar in raw_bars if int(bar[0]) <= before_ts]
            else:
                filtered = list(raw_bars)

            sliced = filtered[:limit]
            doc["data"]["attributes"]["ohlcv_list"] = sliced
            return doc

        raise TailGuardDataError(
            code="VALIDATION_ERROR",
            http_status=422,
            message=f"Unsupported fixture endpoint path: {norm_path}",
        )

    @staticmethod
    def _paginate_list_doc(doc: dict[str, Any], *, page: int) -> dict[str, Any]:
        rows = doc.get("data", [])
        included = doc.get("included", [])
        return FixtureDataSource._paginate_rows(rows, included, page=page, page_size=FIXTURE_LIST_PAGE_SIZE)

    @staticmethod
    def _paginate_rows(
        rows: list[dict[str, Any]],
        included: list[dict[str, Any]],
        *,
        page: int,
        page_size: int,
    ) -> dict[str, Any]:
        start = max(0, (page - 1) * page_size)
        end = start + page_size
        return {
            "data": rows[start:end],
            "included": included,
        }
