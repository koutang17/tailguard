"""CoinGecko Onchain (JSON:API) payload normalizer, cross-pool dispersion, and OHLCV parser."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from src.config import SOLANA_NETWORK_ID
from src.data.errors import TailGuardDataError
from src.data.validators import (
    is_valid_solana_address,
    parse_finite_decimal,
    validate_solana_address,
)
from src.schemas import (
    Candle,
    NetworksResult,
    PoolDetailResult,
    PoolScanResult,
    PoolSnapshot,
    ScanView,
    SourceMeta,
    TokenRef,
)

ASSUMED_DEFAULT_FEE_BPS = Decimal("30")
DISPERSION_MIN_RESERVE_USD = Decimal("10000")
DISPERSION_MAX_POOLS = 5


def _index_included(included: Any) -> dict[tuple[str, str], dict[str, Any]]:
    """Build `(type, id) -> attributes_and_meta` lookup from JSON:API `included` array."""
    index: dict[tuple[str, str], dict[str, Any]] = {}
    if not isinstance(included, list):
        return index
    for item in included:
        if not isinstance(item, Mapping):
            continue
        item_type = item.get("type")
        item_id = item.get("id")
        if isinstance(item_type, str) and isinstance(item_id, str):
            index[(item_type, item_id)] = dict(item)
    return index


def _extract_token_ref(
    rel_entry: Any,
    included_idx: dict[tuple[str, str], dict[str, Any]],
) -> TokenRef:
    """Resolve base/quote TokenRef strictly using Solana mint base58 address (never symbol)."""
    if not isinstance(rel_entry, Mapping):
        raise ValueError("Missing token relationship object.")
    rel_data = rel_entry.get("data")
    if not isinstance(rel_data, Mapping):
        raise ValueError("Missing token relationship data.")
    rel_id = rel_data.get("id")
    rel_type = rel_data.get("type", "token")
    if not isinstance(rel_id, str) or not rel_id:
        raise ValueError("Missing token relationship id.")

    inc_item = included_idx.get((str(rel_type), rel_id))
    mint: str | None = None
    symbol: str | None = None
    name: str | None = None

    if inc_item is not None:
        attrs = inc_item.get("attributes")
        if isinstance(attrs, Mapping):
            raw_addr = attrs.get("address")
            if isinstance(raw_addr, str) and raw_addr.strip():
                mint = raw_addr.strip()
            raw_symbol = attrs.get("symbol")
            if isinstance(raw_symbol, str) and raw_symbol.strip():
                symbol = raw_symbol.strip()
            raw_name = attrs.get("name")
            if isinstance(raw_name, str) and raw_name.strip():
                name = raw_name.strip()

    if mint is None and rel_id.startswith(f"{SOLANA_NETWORK_ID}_"):
        candidate = rel_id[len(SOLANA_NETWORK_ID) + 1 :]
        if is_valid_solana_address(candidate):
            mint = candidate

    if mint is None:
        raise ValueError(f"Could not resolve Solana mint address for token id {rel_id!r}.")

    validate_solana_address(mint, "token_mint")
    return TokenRef(mint=mint, symbol=symbol, name=name)


def _extract_dex_id(
    rel_entry: Any,
    included_idx: dict[tuple[str, str], dict[str, Any]],
) -> str | None:
    if not isinstance(rel_entry, Mapping):
        return None
    rel_data = rel_entry.get("data")
    if not isinstance(rel_data, Mapping):
        return None
    rel_id = rel_data.get("id")
    if not isinstance(rel_id, str) or not rel_id.strip():
        return None
    _ = included_idx.get(("dex", rel_id))
    return rel_id.strip()


def _parse_pool_object(
    raw_pool: Any,
    included_idx: dict[tuple[str, str], dict[str, Any]],
    *,
    source: SourceMeta,
    selected_mint: str | None = None,
    strict_mint_match: bool = False,
    allow_token_price_fallback: bool = False,
) -> PoolSnapshot:
    """Normalize one JSON:API `pool` item into `PoolSnapshot`.

    Raises:
    - `TailGuardDataError(MINT_MISMATCH, 422)` if `strict_mint_match=True` and `selected_mint`
      does not belong to this pool.
    - `ValueError` for invalid/corrupt row data (caller skips in list mode or raises 503 in detail mode).
    """
    if not isinstance(raw_pool, Mapping):
        raise ValueError("Pool entry must be a JSON object.")

    attrs = raw_pool.get("attributes")
    rels = raw_pool.get("relationships")
    if not isinstance(attrs, Mapping) or not isinstance(rels, Mapping):
        raise ValueError("Pool entry missing attributes or relationships.")

    raw_pool_addr = attrs.get("address")
    if not isinstance(raw_pool_addr, str) or not raw_pool_addr.strip():
        raw_id = raw_pool.get("id")
        if isinstance(raw_id, str) and raw_id.startswith(f"{SOLANA_NETWORK_ID}_"):
            raw_pool_addr = raw_id[len(SOLANA_NETWORK_ID) + 1 :]
    pool_address = validate_solana_address(raw_pool_addr, "pool_address")

    base_ref = _extract_token_ref(rels.get("base_token"), included_idx)
    quote_ref = _extract_token_ref(rels.get("quote_token"), included_idx)
    dex_id = _extract_dex_id(rels.get("dex"), included_idx)

    if selected_mint is None:
        target_mint = base_ref.mint
    else:
        target_mint = validate_solana_address(selected_mint, "selected_mint")
        if target_mint not in (base_ref.mint, quote_ref.mint):
            if strict_mint_match:
                raise TailGuardDataError(
                    code="MINT_MISMATCH",
                    http_status=422,
                    message=(
                        f"Selected mint {target_mint} does not match pool {pool_address} "
                        f"(base={base_ref.mint}, quote={quote_ref.mint})."
                    ),
                )
            raise ValueError("Pool does not contain requested mint.")

    # Resolve USD price for selected side (> 0, finite). Never coerce missing/zero to valid.
    side_price_field = (
        "base_token_price_usd" if target_mint == base_ref.mint else "quote_token_price_usd"
    )
    raw_price = attrs.get(side_price_field)
    if raw_price is None and allow_token_price_fallback:
        raw_price = attrs.get("token_price_usd")
    price_usd = parse_finite_decimal(raw_price, side_price_field)
    if price_usd <= Decimal("0"):
        raise ValueError(f"{side_price_field} must be > 0, got {price_usd}.")

    # Resolve 24h volume in USD (>= 0, finite). Never coerce null/negative to 0.
    vol_obj = attrs.get("volume_usd")
    if not isinstance(vol_obj, Mapping) or "h24" not in vol_obj:
        raise ValueError("Missing volume_usd.h24.")
    volume_24h_usd = parse_finite_decimal(vol_obj.get("h24"), "volume_usd.h24")
    if volume_24h_usd < Decimal("0"):
        raise ValueError(f"volume_usd.h24 must be >= 0, got {volume_24h_usd}.")

    data_flags: list[str] = []
    if volume_24h_usd == Decimal("0"):
        data_flags.append("ZERO_VOLUME_24H")

    # Resolve reserve_in_usd: null/missing/<=0 -> reserve_usd=None + explicit data_flags;
    # NaN/Infinity/corrupt string -> ValueError (rejected as bad upstream data).
    raw_reserve = attrs.get("reserve_in_usd")
    reserve_usd: Decimal | None
    if raw_reserve is None or (isinstance(raw_reserve, str) and not raw_reserve.strip()):
        reserve_usd = None
        data_flags.append("MISSING_RESERVE")
    else:
        parsed_reserve = parse_finite_decimal(raw_reserve, "reserve_in_usd")
        if parsed_reserve <= Decimal("0"):
            reserve_usd = None
            data_flags.append("NON_POSITIVE_RESERVE")
        else:
            reserve_usd = parsed_reserve

    # Resolve pool_fee_percentage -> fee_bps (100 * percentage) or 30 bps assumed fallback.
    raw_fee_pct = attrs.get("pool_fee_percentage")
    fee_bps: Decimal
    fee_source: str
    if raw_fee_pct is None or (isinstance(raw_fee_pct, str) and not raw_fee_pct.strip()):
        fee_bps = ASSUMED_DEFAULT_FEE_BPS
        fee_source = "assumed"
        data_flags.append("ASSUMED_POOL_FEE")
    else:
        parsed_fee_pct = parse_finite_decimal(raw_fee_pct, "pool_fee_percentage")
        if parsed_fee_pct < Decimal("0") or parsed_fee_pct > Decimal("100"):
            raise ValueError(f"pool_fee_percentage out of [0, 100] range: {parsed_fee_pct}.")
        fee_bps = parsed_fee_pct * Decimal("100")
        fee_source = "pool"

    if source.snapshot_age_s > 120.0 and "STALE_DATA" not in data_flags:
        data_flags.append("STALE_DATA")

    return PoolSnapshot(
        pool_address=pool_address,
        dex_id=dex_id,
        base=base_ref,
        quote=quote_ref,
        selected_mint=target_mint,
        price_usd=price_usd,
        volume_24h_usd=volume_24h_usd,
        reserve_usd=reserve_usd,
        fee_bps=fee_bps,
        fee_source=fee_source,  # type: ignore[arg-type]
        dispersion_bps=None,
        dispersion_pool_count=0,
        data_flags=data_flags,
        source=source,
    )


def compute_cross_pool_dispersion(
    pools: Sequence[PoolSnapshot],
) -> tuple[Decimal | None, int]:
    """Compute cross-pool price dispersion proxy per SPEC §2.1 (NOT bid/ask spread).

    Takes up to 5 pools in response order with `reserve_usd >= 10,000`, `volume_24h_usd > 0`,
    and `price_usd > 0`. Returns `(None, 0)` if fewer than 2 pools qualify; otherwise returns
    `(10_000 * (max(p) - min(p)) / median(p), qualifying_count)`.
    """
    qualifying: list[PoolSnapshot] = []
    for pool in pools:
        if (
            pool.reserve_usd is not None
            and pool.reserve_usd >= DISPERSION_MIN_RESERVE_USD
            and pool.volume_24h_usd > Decimal("0")
            and pool.price_usd > Decimal("0")
        ):
            qualifying.append(pool)
            if len(qualifying) >= DISPERSION_MAX_POOLS:
                break

    count = len(qualifying)
    if count < 2:
        return None, 0

    sorted_prices = sorted(p.price_usd for p in qualifying)
    mid = count // 2
    if count % 2 == 1:
        median_price = sorted_prices[mid]
    else:
        median_price = (sorted_prices[mid - 1] + sorted_prices[mid]) / Decimal("2")

    if median_price <= Decimal("0"):
        return None, 0

    dispersion_bps = Decimal("10000") * (sorted_prices[-1] - sorted_prices[0]) / median_price
    return dispersion_bps, count


def parse_networks_payload(payload: Any, *, source: SourceMeta) -> NetworksResult:
    """Validate `/onchain/networks` response and verify `solana` network presence."""
    if not isinstance(payload, Mapping) or not isinstance(payload.get("data"), list):
        raise TailGuardDataError(
            code="UPSTREAM_BAD_DATA",
            http_status=503,
            message="Malformed /onchain/networks payload: expected JSON object with data list.",
        )

    network_ids: list[str] = []
    for item in payload["data"]:
        if not isinstance(item, Mapping):
            continue
        net_id = item.get("id")
        if isinstance(net_id, str) and net_id.strip():
            network_ids.append(net_id.strip())

    solana_supported = SOLANA_NETWORK_ID in network_ids
    if not solana_supported:
        raise TailGuardDataError(
            code="UPSTREAM_BAD_DATA",
            http_status=503,
            message="Upstream /onchain/networks did not report 'solana' network support.",
        )

    return NetworksResult(
        network_ids=network_ids,
        solana_supported=True,
        source=source,
    )


def parse_pool_list_payload(
    payload: Any,
    *,
    view: ScanView,
    page: int,
    source: SourceMeta,
    requested_mint: str | None = None,
) -> PoolScanResult:
    """Parse pool list endpoints (`top`, `new`, `search`, `mint`), skipping invalid single rows."""
    if not isinstance(payload, Mapping) or not isinstance(payload.get("data"), list):
        raise TailGuardDataError(
            code="UPSTREAM_BAD_DATA",
            http_status=503,
            message="Malformed pool list response: expected JSON:API data array.",
        )

    included_idx = _index_included(payload.get("included"))
    raw_rows: list[Any] = payload["data"]

    items: list[PoolSnapshot] = []
    skipped_invalid_rows = 0

    for raw_row in raw_rows:
        try:
            snapshot = _parse_pool_object(
                raw_row,
                included_idx,
                source=source,
                selected_mint=requested_mint if view == "mint" else None,
                strict_mint_match=False,
                allow_token_price_fallback=(view == "mint"),
            )
            items.append(snapshot)
        except (ValueError, ValidationError):
            skipped_invalid_rows += 1

    if view == "mint":
        if not items:
            raise TailGuardDataError(
                code="POOL_NOT_FOUND",
                http_status=404,
                message=f"No valid Solana liquidity pools found for mint {requested_mint}.",
            )
        dispersion_bps, pool_count = compute_cross_pool_dispersion(items)
        items = [
            item.model_copy(
                update={
                    "dispersion_bps": dispersion_bps,
                    "dispersion_pool_count": pool_count,
                }
            )
            for item in items
        ]

    return PoolScanResult(
        items=items,
        page=page,
        view=view,
        skipped_invalid_rows=skipped_invalid_rows,
        source=source,
    )


def parse_single_pool_payload(
    payload: Any,
    *,
    source: SourceMeta,
    selected_mint: str | None = None,
    expected_pool_address: str | None = None,
) -> PoolDetailResult:
    """Parse `/onchain/networks/solana/pools/{pool_address}` response (fail-closed on bad data)."""
    if not isinstance(payload, Mapping) or not isinstance(payload.get("data"), Mapping):
        raise TailGuardDataError(
            code="UPSTREAM_BAD_DATA",
            http_status=503,
            message="Malformed single-pool response: expected JSON:API data object.",
        )

    included_idx = _index_included(payload.get("included"))
    try:
        pool = _parse_pool_object(
            payload["data"],
            included_idx,
            source=source,
            selected_mint=selected_mint,
            strict_mint_match=(selected_mint is not None),
            allow_token_price_fallback=False,
        )
    except TailGuardDataError:
        raise
    except (ValueError, ValidationError) as exc:
        raise TailGuardDataError(
            code="UPSTREAM_BAD_DATA",
            http_status=503,
            message=f"Single-pool upstream data failed validation: {exc}",
        ) from None

    if expected_pool_address is not None and pool.pool_address != expected_pool_address:
        raise TailGuardDataError(
            code="UPSTREAM_BAD_DATA",
            http_status=503,
            message="Upstream pool address does not match requested pool_address.",
        )

    return PoolDetailResult(pool=pool, source=source)


def parse_ohlcv_page_payload(
    payload: Any,
    *,
    today_utc: date,
    cutoff_day: date | None = None,
) -> tuple[list[Candle], int | None, int]:
    """Parse one `/ohlcv/day` response page and strictly exclude bars `>= effective_cutoff`.

    Filters by UTC date cutoff BEFORE validating OHLCV prices/volume so in-progress
    or out-of-window bars never trigger or leak into validation/signals.
    Returns `(completed_candles, earliest_raw_timestamp_s, raw_row_count)`.
    Raises `TailGuardDataError(UPSTREAM_BAD_DATA, 503)` on malformed structure, out-of-range
    epoch timestamps, or non-finite/invalid OHLCV on historical bars.
    """
    if not isinstance(payload, Mapping):
        raise TailGuardDataError(
            code="UPSTREAM_BAD_DATA",
            http_status=503,
            message="Malformed OHLCV payload: expected JSON object.",
        )
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise TailGuardDataError(
            code="UPSTREAM_BAD_DATA",
            http_status=503,
            message="Malformed OHLCV payload: missing data object.",
        )
    attrs = data.get("attributes")
    if not isinstance(attrs, Mapping) or not isinstance(attrs.get("ohlcv_list"), list):
        raise TailGuardDataError(
            code="UPSTREAM_BAD_DATA",
            http_status=503,
            message="Malformed OHLCV payload: missing attributes.ohlcv_list array.",
        )

    raw_list: list[Any] = attrs["ohlcv_list"]
    if not raw_list:
        return [], None, 0

    effective_cutoff = min(today_utc, cutoff_day) if cutoff_day is not None else today_utc
    completed: list[Candle] = []
    earliest_ts: int | None = None

    for row in raw_list:
        if not isinstance(row, (list, tuple)) or len(row) != 6:
            raise TailGuardDataError(
                code="UPSTREAM_BAD_DATA",
                http_status=503,
                message="Malformed OHLCV bar: expected [timestamp, open, high, low, close, volume].",
            )
        raw_ts, raw_o, raw_h, raw_l, raw_c, raw_v = row
        if isinstance(raw_ts, bool) or not isinstance(raw_ts, int):
            raise TailGuardDataError(
                code="UPSTREAM_BAD_DATA",
                http_status=503,
                message="OHLCV timestamp must be an integer Unix epoch second.",
            )
        if raw_ts <= 0 or raw_ts % 86400 != 0:
            raise TailGuardDataError(
                code="UPSTREAM_BAD_DATA",
                http_status=503,
                message=f"Daily OHLCV timestamp {raw_ts} is not aligned to 00:00:00 UTC.",
            )

        try:
            bar_day = datetime.fromtimestamp(raw_ts, tz=UTC).date()
        except (OverflowError, OSError, ValueError):
            raise TailGuardDataError(
                code="UPSTREAM_BAD_DATA",
                http_status=503,
                message="Daily OHLCV timestamp exceeds valid UTC date range.",
            ) from None

        if earliest_ts is None or raw_ts < earliest_ts:
            earliest_ts = raw_ts

        # Filter by UTC cutoff BEFORE validating or reading OHLCV numeric values.
        if bar_day >= effective_cutoff:
            continue

        try:
            open_usd = parse_finite_decimal(raw_o, "open")
            high_usd = parse_finite_decimal(raw_h, "high")
            low_usd = parse_finite_decimal(raw_l, "low")
            close_usd = parse_finite_decimal(raw_c, "close")
            volume_usd = parse_finite_decimal(raw_v, "volume")
            candle = Candle(
                day_utc=bar_day,
                open_usd=open_usd,
                high_usd=high_usd,
                low_usd=low_usd,
                close_usd=close_usd,
                volume_usd=volume_usd,
            )
        except (ValueError, ValidationError) as exc:
            raise TailGuardDataError(
                code="UPSTREAM_BAD_DATA",
                http_status=503,
                message=f"Invalid OHLCV candle on {bar_day.isoformat()}: {exc}",
            ) from None

        completed.append(candle)

    return completed, earliest_ts, len(raw_list)
