"""Comprehensive offline tests for LT-05 strict causal walk-forward backtest engine."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any

import pytest

import src.backtest as backtest
from src.backtest import run_walk_forward
from src.config import DataSettings
from src.data.client import CoinGeckoAnalystClient
from src.data.errors import TailGuardDataError
from src.risk import round_trip_cost_rate
from src.schemas import BacktestRequest, BaselineDepthCheck, Candle, OhlcvSeriesResult, SourceMeta
from tests.conftest import FrozenClock

POOL_ADDR = "Dc8Mbhfku6gpPt5udLMhteLAsdmeh3PdmWdK53YWkb4g"
MINT_ADDR = "4FndqypZ1eBKPRkFyTT4TKJY74RZdSw8Joaq4Z2ir31m"
AS_OF_UTC = datetime(2026, 12, 2, 12, 0, 0, tzinfo=UTC)


def _make_source(fetched_at: datetime = AS_OF_UTC) -> SourceMeta:
    return SourceMeta(
        provider="coingecko",
        mode="fixture",
        fetched_at_utc=fetched_at,
        stale=False,
        snapshot_age_s=0.0,
    )


def _make_candle(
    day: date,
    open_p: str = "100",
    high_p: str = "110",
    low_p: str = "90",
    close_p: str = "102",
    volume: str = "500000",
) -> Candle:
    return Candle(
        day_utc=day,
        open_usd=Decimal(open_p),
        high_usd=Decimal(high_p),
        low_usd=Decimal(low_p),
        close_usd=Decimal(close_p),
        volume_usd=Decimal(volume),
    )


def _build_positive_edge_candles(
    start_day: date,
    num_days: int,
    *,
    volume: str = "1000000",
) -> list[Candle]:
    """Generate deterministic oscillating positive-edge daily candles."""
    candles: list[Candle] = []
    for i in range(num_days):
        d = start_day + timedelta(days=i)
        # Alternating +3% and +1% -> mean +2% > 0.8% fixed cost, non-zero variance
        close_p = "103" if i % 2 == 0 else "101"
        candles.append(
            _make_candle(d, open_p="100", high_p="105", low_p="98", close_p=close_p, volume=volume)
        )
    return candles


def _make_series(candles: list[Candle]) -> OhlcvSeriesResult:
    return OhlcvSeriesResult(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        token_side="base",
        candles=candles,
        source=_make_source(),
    )


def _strict_json_loads(raw: str) -> Any:
    def _reject(token: str) -> Any:
        raise AssertionError(f"Non-standard JSON token {token!r} found in BacktestResult")

    return json.loads(raw, parse_constant=_reject)


def test_future_mutation_and_deletion_do_not_change_prior_signals() -> None:
    """SPEC #21 Canary: Mutating or deleting t+1 OHLCV never changes prior points or t+1 sealed plan."""
    train_start = date(2026, 8, 1)
    oos_start = date(2026, 9, 1)  # 31 prior days (>= 30 train_bars)
    oos_end = date(2026, 9, 11)   # 10 OOS days (>= 5 test_bars)
    candles_a = _build_positive_edge_candles(train_start, (oos_end - train_start).days)

    target_day = date(2026, 9, 5)
    candles_mutated = [
        _make_candle(
            c.day_utc,
            open_p="100",
            high_p="150",
            low_p="40",
            close_p="50",  # Crash -50% on t+1!
            volume="25000",
        )
        if c.day_utc == target_day
        else c
        for c in candles_a
    ]
    candles_deleted = [c for c in candles_a if c.day_utc != target_day]

    req = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=oos_start,
        end_date=oos_end,
        initial_capital_usd=Decimal("10000"),
        train_bars=30,
        test_bars=5,
        spread_bps=Decimal("50"),
        fee_bps=Decimal("30"),
    )

    res_a = run_walk_forward(req, _make_series(candles_a), as_of_utc=AS_OF_UTC)
    res_mut = run_walk_forward(req, _make_series(candles_mutated), as_of_utc=AS_OF_UTC)
    res_del = run_walk_forward(req, _make_series(candles_deleted), as_of_utc=AS_OF_UTC)

    target_idx = (target_day - oos_start).days
    # All points strictly before target_day must be 100% identical field-for-field
    assert res_a.points[:target_idx] == res_mut.points[:target_idx]
    assert res_a.points[:target_idx] == res_del.points[:target_idx]

    # On target_day (t+1), planned positions & training metadata sealed at t close are ALSO identical!
    pt_a = res_a.points[target_idx]
    for pt_other in (res_mut.points[target_idx], res_del.points[target_idx]):
        assert pt_a.baseline_planned_position_usd == pt_other.baseline_planned_position_usd
        assert pt_a.guard_planned_position_usd == pt_other.guard_planned_position_usd
        assert pt_a.signal_asof_day == pt_other.signal_asof_day
        assert pt_a.train_start_day == pt_other.train_start_day
        assert pt_a.train_end_day == pt_other.train_end_day

    # Realized P&L / equity on target_day DOES change when t+1 is mutated or deleted
    assert pt_a.baseline_equity_usd != res_mut.points[target_idx].baseline_equity_usd
    assert pt_a.guard_equity_usd != res_mut.points[target_idx].guard_equity_usd
    assert res_del.points[target_idx].skip_reason == "NO_CANDLE"
    assert res_del.points[target_idx].baseline_position_usd == Decimal("0")
    assert res_del.points[target_idx].guard_position_usd == Decimal("0")


def test_canary_plan_access_order_and_out_of_window_never_read() -> None:
    """Canary: Day d's OHLCV is read strictly after prior days, and >= end_date bars are never read."""
    access_log: list[tuple[date, str]] = []

    class SpyCandle(Candle):
        def __getattribute__(self, name: str) -> Any:
            if name in ("open_usd", "high_usd", "low_usd", "close_usd", "volume_usd"):
                d = object.__getattribute__(self, "day_utc")
                access_log.append((d, name))
            return super().__getattribute__(name)

    train_start = date(2026, 8, 1)
    oos_start = date(2026, 9, 1)
    oos_end = date(2026, 9, 7)

    # Generate extra out-of-window candles (>= oos_end) to prove they are never touched!
    raw_candles = _build_positive_edge_candles(train_start, (oos_end - train_start).days + 4)
    spy_candles: list[Candle] = [
        SpyCandle.model_construct(**c.model_dump()) for c in raw_candles
    ]

    req = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=oos_start,
        end_date=oos_end,
        initial_capital_usd=Decimal("10000"),
        train_bars=30,
        test_bars=5,
    )

    series = OhlcvSeriesResult.model_construct(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        token_side="base",
        candles=spy_candles,
        source=_make_source(),
    )

    res = run_walk_forward(req, series, as_of_utc=AS_OF_UTC)
    assert len(res.points) == 6

    # Out-of-window candles (>= oos_end) must have ZERO OHLCV field reads
    assert all(d < oos_end for d, _field in access_log)

    # For every OOS day d, all reads of days < d (including d-1 plan) strictly precede any read of day d
    first_read_index: dict[date, int] = {}
    for idx, (d, _field) in enumerate(access_log):
        if d >= oos_start and d not in first_read_index:
            first_read_index[d] = idx

    for offset in range(1, 6):
        prev_day = oos_start + timedelta(days=offset - 1)
        curr_day = oos_start + timedelta(days=offset)
        assert first_read_index[prev_day] < first_read_index[curr_day]


def test_next_day_execution_alignment_and_incomplete_candle_excluded() -> None:
    """SPEC #19 & #22: Mutating t close does not alter t's executed qty; UTC today bar is excluded."""
    train_start = date(2026, 10, 1)
    oos_start = date(2026, 11, 25)
    oos_end = date(2026, 12, 2)  # Today is 2026-12-02 (excluded)
    as_of = datetime(2026, 12, 2, 14, 0, 0, tzinfo=UTC)

    # Include an in-progress candle for 2026-12-02 and a future candle for 2026-12-03
    candles = _build_positive_edge_candles(train_start, (oos_end - train_start).days + 2)
    mutated = [
        _make_candle(c.day_utc, open_p="100", high_p="120", low_p="95", close_p="115", volume="1000000")
        if c.day_utc == date(2026, 11, 28)
        else c
        for c in candles
    ]

    req = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=oos_start,
        end_date=oos_end,
        initial_capital_usd=Decimal("10000"),
        train_bars=30,
        test_bars=5,
    )

    res_base = run_walk_forward(req, _make_series(candles), as_of_utc=as_of)
    res_mut = run_walk_forward(req, _make_series(mutated), as_of_utc=as_of)

    idx_nov28 = (date(2026, 11, 28) - oos_start).days
    assert res_base.points[idx_nov28].baseline_position_usd == res_mut.points[idx_nov28].baseline_position_usd
    assert res_base.points[idx_nov28].guard_position_usd == res_mut.points[idx_nov28].guard_position_usd
    assert all(p.day_utc < date(2026, 12, 2) for p in res_base.points)


def test_missing_candle_and_zero_volume_no_synthetic_trade() -> None:
    """SPEC #20: Missing and zero-volume days do not trade, keep cash, and block next-day signal."""
    train_start = date(2026, 8, 1)
    oos_start = date(2026, 9, 1)
    oos_end = date(2026, 9, 11)
    candles = _build_positive_edge_candles(train_start, (oos_end - train_start).days)

    missing_day = date(2026, 9, 3)
    zero_vol_day = date(2026, 9, 7)

    filtered: list[Candle] = []
    for c in candles:
        if c.day_utc == missing_day:
            continue
        if c.day_utc == zero_vol_day:
            filtered.append(_make_candle(c.day_utc, volume="0"))
        else:
            filtered.append(c)

    req = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=oos_start,
        end_date=oos_end,
        initial_capital_usd=Decimal("10000"),
        train_bars=30,
        test_bars=5,
    )
    res = run_walk_forward(req, _make_series(filtered), as_of_utc=AS_OF_UTC)

    assert res.counts.no_candle_days == 1
    assert res.counts.zero_volume_days == 1

    # On missing_day and missing_day + 1 (no prior signal): zero positions, equity unchanged
    idx_miss = (missing_day - oos_start).days
    assert res.points[idx_miss].skip_reason == "NO_CANDLE"
    assert res.points[idx_miss].baseline_position_usd == Decimal("0")
    assert res.points[idx_miss].guard_position_usd == Decimal("0")
    assert res.points[idx_miss].guard_equity_usd == res.points[idx_miss - 1].guard_equity_usd

    assert res.points[idx_miss + 1].skip_reason == "NO_PRIOR_SIGNAL"
    assert res.points[idx_miss + 1].baseline_planned_position_usd == Decimal("0")
    assert res.points[idx_miss + 1].guard_planned_position_usd == Decimal("0")
    assert res.points[idx_miss + 1].signal_asof_day is None

    # On zero_vol_day and zero_vol_day + 1: zero positions, equity unchanged
    idx_zv = (zero_vol_day - oos_start).days
    assert res.points[idx_zv].skip_reason == "ZERO_VOLUME"
    assert res.points[idx_zv].baseline_position_usd == Decimal("0")
    assert res.points[idx_zv].guard_position_usd == Decimal("0")
    assert res.points[idx_zv + 1].skip_reason == "NO_PRIOR_SIGNAL"
    assert res.points[idx_zv + 1].baseline_position_usd == Decimal("0")


def test_missing_and_invalid_candles_count_once_and_zero_volume_requires_valid_prices() -> None:
    start = date(2026, 9, 1)
    request = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=start,
        end_date=start + timedelta(days=14),
        initial_capital_usd=Decimal(10000),
        train_bars=30,
        test_bars=5,
    )
    bars = {
        candle.day_utc: candle
        for candle in _build_positive_edge_candles(start - timedelta(days=30), 44)
    }
    missing_day = start + timedelta(days=1)
    duplicate_day = start + timedelta(days=3)
    negative_volume_day = start + timedelta(days=5)
    invalid_price_day = start + timedelta(days=7)
    invalid_zero_volume_day = start + timedelta(days=9)
    zero_volume_day = start + timedelta(days=11)

    del bars[missing_day]
    conflict = bars[duplicate_day].model_copy(update={"volume_usd": Decimal(3000)})
    bars[negative_volume_day] = bars[negative_volume_day].model_copy(update={"volume_usd": Decimal(-1)})
    bars[invalid_price_day] = bars[invalid_price_day].model_copy(update={"open_usd": Decimal(-1)})
    bars[invalid_zero_volume_day] = bars[invalid_zero_volume_day].model_copy(
        update={"open_usd": Decimal(0), "volume_usd": Decimal(0)}
    )
    bars[zero_volume_day] = bars[zero_volume_day].model_copy(update={"volume_usd": Decimal(0)})
    # Bypass normalization to exercise rejection inside the simulation itself.
    series = _make_series([]).model_copy(update={"candles": [*bars.values(), conflict, bars[start]]})
    result = run_walk_forward(request, series, as_of_utc=AS_OF_UTC)

    assert result.counts.no_candle_days == 5
    assert result.counts.zero_volume_days == 1
    assert result.points[0].baseline_position_usd == request.initial_capital_usd
    for day, reason in (
        (missing_day, "NO_CANDLE"),
        (duplicate_day, "INVALID_CANDLE"),
        (negative_volume_day, "INVALID_CANDLE"),
        (invalid_price_day, "INVALID_CANDLE"),
        (invalid_zero_volume_day, "INVALID_CANDLE"),
        (zero_volume_day, "ZERO_VOLUME"),
    ):
        offset = (day - start).days
        previous, skipped, following = result.points[offset - 1 : offset + 2]
        assert skipped.skip_reason == reason
        assert following.skip_reason == "NO_PRIOR_SIGNAL"
        assert skipped.baseline_position_usd == skipped.guard_position_usd == 0
        assert following.baseline_planned_position_usd == following.guard_planned_position_usd == 0
        assert skipped.baseline_equity_usd == following.baseline_equity_usd == previous.baseline_equity_usd
        assert skipped.guard_equity_usd == following.guard_equity_usd == previous.guard_equity_usd

    non_finite = bars[duplicate_day].model_copy(update={"close_usd": Decimal("Infinity")})
    with pytest.raises(TailGuardDataError) as exc_info:
        run_walk_forward(
            request,
            series.model_copy(update={"candles": [*bars.values(), conflict, non_finite]}),
            as_of_utc=AS_OF_UTC,
        )
    assert exc_info.value.code == "UPSTREAM_BAD_DATA"
    assert exc_info.value.http_status == 503


def test_baseline_same_cost_model_and_depth_threshold_equality() -> None:
    """SPEC #23 & LT-05: Same cost formula as risk.py; q == 0.20*D meets threshold without extrapolation."""
    train_start = date(2026, 8, 1)
    oos_start = date(2026, 9, 1)
    oos_end = date(2026, 9, 6)  # 5 OOS days

    # Prior day volume = 500,000 -> D_t = 50,000 -> 0.20 * D_t = 10,000 (exact equality with E_0!)
    candles: list[Candle] = []
    for i in range((oos_end - train_start).days):
        d = train_start + timedelta(days=i)
        if d == date(2026, 8, 31):
            # Day before first OOS day: V_t = 500,000 -> D_t = 50,000 -> 0.20*D_t = 10,000
            candles.append(_make_candle(d, close_p="103", volume="500000"))
        elif d == date(2026, 9, 1):
            # First OOS day: close=105 (+5%), V = 10,000 -> next day D_t = 1,000 (so E_base > 0.20*D_t!)
            candles.append(_make_candle(d, close_p="105", volume="10000"))
        else:
            close_p = "103" if i % 2 == 0 else "101"
            candles.append(_make_candle(d, close_p=close_p, volume="1000000"))

    req = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=oos_start,
        end_date=oos_end,
        initial_capital_usd=Decimal("10000"),
        train_bars=30,
        test_bars=5,
        spread_bps=Decimal("50"),
        fee_bps=Decimal("30"),
    )
    res = run_walk_forward(req, _make_series(candles), as_of_utc=AS_OF_UTC)

    # Day 0 (2026-09-01): baseline_exec == 10,000 == 0.20 * 50,000
    day0 = res.points[0]
    assert day0.baseline_position_usd == Decimal("10000")
    assert day0.baseline_depth_usd == Decimal("50000")
    assert day0.baseline_at_or_above_depth_threshold is True

    # Verify exact cost parity with src/risk.py round_trip_cost_rate
    expected_cost_rate = round_trip_cost_rate(
        Decimal("10000"), Decimal("50000"), Decimal("30"), Decimal("50")
    )
    expected_day0_eq = Decimal("10000") + Decimal("10000") * (Decimal("0.05") - expected_cost_rate)
    assert day0.baseline_equity_usd == pytest.approx(expected_day0_eq)

    # Day 1 (2026-09-02): D_t = 1,000, baseline_exec > 200 -> strictly extrapolated!
    day1 = res.points[1]
    assert day1.baseline_depth_usd == Decimal("1000")
    assert day1.baseline_at_or_above_depth_threshold is True

    # Only Day 1 had q > 0.20*D_t (Day 0 had q == 0.20*D_t, so not strictly >)
    assert res.counts.baseline_extrapolated == 1
    assert res.baseline_depth_check.threshold_met is (
        res.baseline_depth_check.executed_notional_usd
        >= Decimal("0.20") * res.baseline_depth_check.available_depth_usd
    )


def _equity_return(before: Decimal, after: Decimal) -> Fraction:
    return Fraction(after) / Fraction(before) - 1 if before else Fraction()


def _assert_depth_check(check: BaselineDepthCheck, notional: Fraction, depth: Fraction) -> None:
    assert Fraction(check.executed_notional_usd) == notional
    assert Fraction(check.available_depth_usd) == depth
    assert check.threshold_met is (depth > 0 and notional * 5 >= depth)


def test_signed_excess_and_depth_totals_match_daily_and_fold_accounting() -> None:
    start = date(2026, 9, 1)
    request = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=start,
        end_date=start + timedelta(days=10),
        initial_capital_usd=Decimal(10000),
        train_bars=30,
        test_bars=5,
        fee_bps=Decimal(0),
        spread_bps=Decimal(0),
    )
    bars = {
        candle.day_utc: candle
        for candle in _build_positive_edge_candles(start - timedelta(days=30), 40, volume="10000000")
    }
    bars[start] = _make_candle(start, high_p="112", close_p="111", volume="10000000")
    day_1 = start + timedelta(days=1)
    bars[day_1] = _make_candle(day_1, close_p="91", volume="2500000")
    del bars[start + timedelta(days=3)]
    no_trade = start + timedelta(days=7)
    bars[no_trade] = _make_candle(no_trade, volume="0")
    result = run_walk_forward(request, _make_series(list(bars.values())), as_of_utc=AS_OF_UTC)

    initial = request.initial_capital_usd
    prev_base = prev_guard = initial
    fold_open_base = fold_open_guard = initial
    fold_notional = fold_depth = total_notional = total_depth = Fraction()
    executed = 0
    for point in result.points:
        base, guard = point.baseline_equity_usd, point.guard_equity_usd
        daily = _equity_return(prev_guard, guard) - _equity_return(prev_base, base)
        cumulative = (Fraction(guard) - Fraction(base)) / Fraction(initial)
        assert point.excess_daily_return == pytest.approx(float(daily), rel=1e-12)
        assert point.excess_total_return == pytest.approx(float(cumulative), rel=1e-12)

        previous_bar = bars.get(point.day_utc - timedelta(days=1))
        current_bar = bars.get(point.day_utc)
        if prev_base and previous_bar and previous_bar.volume_usd and current_bar and current_bar.volume_usd:
            notional = Fraction(prev_base)
            depth = Fraction(previous_bar.volume_usd) / 10
            assert point.baseline_position_usd == prev_base
            assert point.baseline_depth_usd == depth
            assert point.baseline_at_or_above_depth_threshold is (notional * 5 >= depth)
            fold_notional += notional
            fold_depth += depth
            total_notional += notional
            total_depth += depth
            executed += 1
        else:
            assert point.baseline_position_usd == 0
            assert point.baseline_depth_usd is None
            assert not point.baseline_at_or_above_depth_threshold

        fold = result.folds[point.fold_id - 1]
        if point.day_utc == fold.test_end:
            assert fold.baseline_close_equity_usd == base
            assert fold.guard_close_equity_usd == guard
            base_return = _equity_return(fold_open_base, base)
            guard_return = _equity_return(fold_open_guard, guard)
            assert fold.baseline_return == pytest.approx(float(base_return))
            assert fold.guard_return == pytest.approx(float(guard_return))
            assert fold.excess_return == pytest.approx(float(guard_return - base_return))
            assert 0 < fold_notional < fold_depth
            _assert_depth_check(fold.baseline_depth_check, fold_notional, fold_depth)
            fold_open_base, fold_open_guard = base, guard
            fold_notional = fold_depth = Fraction()
        prev_base, prev_guard = base, guard

    assert result.points[0].excess_daily_return < 0 < result.points[1].excess_daily_return
    assert result.points[0].excess_total_return < 0 < result.points[1].excess_total_return
    assert result.metrics.excess_return == pytest.approx(float((Fraction(prev_guard) - Fraction(prev_base)) / Fraction(initial)))
    assert result.counts.baseline_executed == executed == 6
    _assert_depth_check(result.baseline_depth_check, total_notional, total_depth)


@pytest.mark.parametrize(
    ("volume", "threshold_met", "extrapolated"),
    [
        ("500000", True, 0),
        ("500000.01", False, 0),
        ("499999.99", True, 1),
        ("500000." + "0" * 60 + "1", False, 0),
        ("499999." + "9" * 61, True, 1),
    ],
)
def test_depth_check_uses_inclusive_threshold_on_actual_trades_only(
    volume: str, threshold_met: bool, extrapolated: int
) -> None:
    start = date(2026, 9, 1)
    initial = Decimal(10000)
    request = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=start,
        end_date=start + timedelta(days=10),
        initial_capital_usd=initial,
        train_bars=30,
        test_bars=5,
    )
    warmup = _build_positive_edge_candles(start - timedelta(days=30), 29)
    bars = warmup + [
        _make_candle(start - timedelta(days=1), volume=volume),
        _make_candle(start),
        _make_candle(start + timedelta(days=2)),
    ]
    result = run_walk_forward(request, _make_series(bars), as_of_utc=AS_OF_UTC)

    assert result.counts.baseline_executed == 1
    assert result.counts.baseline_extrapolated == extrapolated
    assert result.points[0].baseline_at_or_above_depth_threshold is threshold_met
    assert result.points[1].baseline_planned_position_usd > 0
    assert result.points[1].baseline_position_usd == 0
    for depth_check in (result.folds[0].baseline_depth_check, result.baseline_depth_check):
        assert depth_check.executed_notional_usd == initial
        assert Fraction(depth_check.available_depth_usd) == Fraction(Decimal(volume)) / 10
        assert depth_check.threshold_met is threshold_met
    empty_fold = result.folds[1].baseline_depth_check
    assert empty_fold.executed_notional_usd == empty_fold.available_depth_usd == 0
    assert empty_fold.threshold_met is False


def test_depth_totals_preserve_reported_precision_after_multiple_trades() -> None:
    start = date(2026, 9, 1)
    request = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=start,
        end_date=start + timedelta(days=5),
        initial_capital_usd=Decimal(10000),
        train_bars=30,
        test_bars=5,
        fee_bps=Decimal(0),
        spread_bps=Decimal(0),
    )
    # The first trade has q=$10,000, D=$50,000 and a 40% gross return,
    # exactly offsetting cost. The second q is therefore also $10,000.
    second_volume = "500000." + "0" * 60 + "1"
    bars = _build_positive_edge_candles(start - timedelta(days=30), 29) + [
        _make_candle(start - timedelta(days=1), volume="500000"),
        _make_candle(start, high_p="145", close_p="140", volume=second_volume),
        _make_candle(start + timedelta(days=1)),
    ]
    result = run_walk_forward(request, _make_series(bars), as_of_utc=AS_OF_UTC)

    assert result.counts.baseline_executed == 2
    assert result.points[0].baseline_at_or_above_depth_threshold is True
    assert result.points[1].baseline_at_or_above_depth_threshold is False
    total_depth = Fraction(50000) + Fraction(Decimal(second_volume)) / 10
    for check in (result.folds[0].baseline_depth_check, result.baseline_depth_check):
        _assert_depth_check(check, Fraction(20000), total_depth)
        assert check.threshold_met is False
    dumped = _strict_json_loads(result.model_dump_json())
    assert Fraction(dumped["baseline_depth_check"]["available_depth_usd"]) == total_depth


def test_hwm_trigger_cooldown_reset() -> None:
    """SPEC #24: >=15% drawdown triggers 5-day cooldown (incl. missing days), resets H_risk, keeps H_global."""
    # Use high-return training window so Kelly sizes up to 10% portfolio cap,
    # then a sharp crash on OOS day 2 so 10% position loses >15%... wait:
    # A 10% position can lose at most 10% of equity unless price drops >150% (impossible since C>0).
    # Wait: how can Guard lose >=15% in one or more days?
    # Over multiple days of small losses (e.g. -6% per day for several days on 10% position = -0.6%... still small)
    # UNLESS Guard has ~10% position AND price drops ~80% per day? No, 10% * (-0.80) = -8% equity.
    # Over 3 consecutive -80% days: (1-0.08)^3 = 0.7787 -> drawdown = 22.1% >= 15%!
    train_start = date(2026, 8, 1)
    oos_start = date(2026, 9, 1)
    oos_end = date(2026, 9, 16)  # 15 OOS days

    candles: list[Candle] = []
    # 31 training days with strong positive edge (+10% / +2% alternating)
    for i in range(31):
        d = train_start + timedelta(days=i)
        close_p = "110" if i % 2 == 0 else "102"
        candles.append(
            _make_candle(d, open_p="100", high_p="112", low_p="98", close_p=close_p, volume="50000000")
        )

    # OOS days:
    # Days 0..2 (Sep 1..3): -85% intraday crashes -> 10% cap loses ~8.5%/day -> cumulative dd >= 15% on Sep 2 or Sep 3!
    # Include a missing candle on Sep 5 (during cooldown) to verify missing days still count toward 5-day cooldown!
    for offset in range(15):
        d = oos_start + timedelta(days=offset)
        if offset == 4:  # Sep 5 missing candle
            continue
        if offset in (0, 1, 2):
            candles.append(
                _make_candle(d, open_p="100", high_p="101", low_p="14", close_p="15", volume="50000000")
            )
        else:
            close_p = "112" if offset % 2 == 0 else "104"
            candles.append(
                _make_candle(d, open_p="100", high_p="115", low_p="98", close_p=close_p, volume="50000000")
            )

    req = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=oos_start,
        end_date=oos_end,
        initial_capital_usd=Decimal("10000"),
        train_bars=30,
        test_bars=5,
        spread_bps=Decimal("10"),
        fee_bps=Decimal("10"),
    )
    res = run_walk_forward(req, _make_series(candles), as_of_utc=AS_OF_UTC)

    # Find first day where cooldown starts
    cooldown_indices = [i for i, p in enumerate(res.points) if p.guard_state == "COOLDOWN"]
    assert len(cooldown_indices) == 5
    first_cd = cooldown_indices[0]
    assert cooldown_indices == list(range(first_cd, first_cd + 5))

    # Trigger day itself remained ACTIVE
    assert res.points[first_cd - 1].guard_state == "ACTIVE"
    assert res.points[first_cd - 1].guard_position_usd > Decimal("0")

    # All 5 cooldown days (including missing candle day if inside) have 0 guard position;
    # non-missing-prior days still record signal_asof_day == d - 1 for baseline plan!
    for idx in cooldown_indices:
        pt = res.points[idx]
        assert pt.guard_planned_position_usd == Decimal("0")
        assert pt.guard_position_usd == Decimal("0")
        assert pt.train_start_day is None
        assert pt.train_end_day is None
        if pt.baseline_planned_position_usd > Decimal("0"):
            assert pt.signal_asof_day == pt.day_utc - timedelta(days=1)
        else:
            assert pt.signal_asof_day is None

    # Day 6 after trigger restores ACTIVE and can trade again (H_risk was reset!)
    assert res.points[first_cd + 5].guard_state == "ACTIVE"
    assert res.counts.cooldown_days == 5
    # Global max_drawdown still reflects full-period drawdown against H_global
    assert res.metrics.guard.max_drawdown >= 0.15


def _override_first_guard_close(monkeypatch: pytest.MonkeyPatch, ending_equity: Decimal) -> None:
    execute_bar = backtest._execute_strategy_bar
    replaced = False

    def close_once(**kwargs: Any) -> Decimal:
        nonlocal replaced
        # The baseline places its whole equity. The guard always places less.
        if not replaced and 0 < kwargs["planned_qty"] < kwargs["equity"]:
            replaced = True
            return ending_equity
        return execute_bar(**kwargs)

    monkeypatch.setattr(backtest, "_execute_strategy_bar", close_once)


@pytest.mark.parametrize(("first_close", "triggers"), [("8500", True), ("8500.1", False)])
def test_hwm_exact_threshold_and_missing_last_cooldown_day(
    monkeypatch: pytest.MonkeyPatch, first_close: str, triggers: bool
) -> None:
    start = date(2026, 9, 1)
    request = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=start,
        end_date=start + timedelta(days=9),
        initial_capital_usd=Decimal(10000),
        train_bars=30,
        test_bars=5,
        fee_bps=Decimal(0),
        spread_bps=Decimal(0),
    )
    last_cooldown_day = start + timedelta(days=5)
    bars = [
        candle
        for candle in _build_positive_edge_candles(
            start - timedelta(days=30), 39, volume="50000000"
        )
        if candle.day_utc != last_cooldown_day
    ]
    _override_first_guard_close(monkeypatch, Decimal(first_close))
    result = run_walk_forward(request, _make_series(bars), as_of_utc=AS_OF_UTC)

    assert result.points[0].guard_equity_usd == Decimal(first_close)
    assert result.points[0].guard_state == "ACTIVE"
    assert result.points[0].guard_position_usd > 0
    cooldown = [i for i, point in enumerate(result.points) if point.guard_state == "COOLDOWN"]
    assert result.counts.cooldown_days == (5 if triggers else 0)
    assert cooldown == ([1, 2, 3, 4, 5] if triggers else [])
    assert result.counts.no_candle_days == 1
    assert result.points[5].day_utc == last_cooldown_day
    assert result.points[5].guard_position_usd == 0
    for offset in cooldown:
        point = result.points[offset]
        assert point.guard_planned_position_usd == point.guard_position_usd == 0
        assert point.guard_equity_usd == Decimal(first_close)
    assert result.points[6].guard_state == "ACTIVE"
    assert result.points[6].guard_planned_position_usd == 0  # The missing prior day cannot signal.
    assert result.points[7].guard_position_usd > 0
    assert result.metrics.guard.max_drawdown == pytest.approx(0.15 if triggers else 0.14999)


def test_guard_bankrupt_from_first_zero_close_and_never_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = date(2026, 9, 1)
    request = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=start,
        end_date=start + timedelta(days=8),
        initial_capital_usd=Decimal(10000),
        train_bars=30,
        test_bars=5,
    )
    bars = _build_positive_edge_candles(start - timedelta(days=30), 38, volume="50000000")
    _override_first_guard_close(monkeypatch, Decimal(0))
    result = run_walk_forward(request, _make_series(bars), as_of_utc=AS_OF_UTC)

    assert result.points[0].guard_planned_position_usd == result.points[0].guard_position_usd > 0
    assert all(point.guard_state == "BANKRUPT" and point.guard_equity_usd == 0 for point in result.points)
    assert all(
        point.guard_planned_position_usd == point.guard_position_usd == 0 for point in result.points[1:]
    )
    assert result.counts.guard_executed == 1
    assert result.counts.cooldown_days == 0
    assert result.metrics.guard.total_return == -1
    assert result.metrics.guard.max_drawdown == 1
    assert result.metrics.baseline.final_equity_usd > 0
    _strict_json_loads(result.model_dump_json())


def test_bankrupt_and_sharpe_drawdown_edge_cases() -> None:
    """SPEC #25: Constant equity -> sharpe=None, MDD=0; Bankruptcy -> BANKRUPT day, equity=0, MDD=1."""
    train_start = date(2026, 8, 1)
    oos_start = date(2026, 9, 1)
    oos_end = date(2026, 9, 11)

    # 1. Constant negative-edge history -> guard never trades -> constant equity -> sharpe=None, mdd=0
    flat_candles = [
        _make_candle(
            train_start + timedelta(days=i),
            open_p="100",
            high_p="101",
            low_p="99",
            close_p="100",
            volume="1000000",
        )
        for i in range((oos_end - train_start).days)
    ]
    req = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=oos_start,
        end_date=oos_end,
        initial_capital_usd=Decimal("10000"),
        train_bars=30,
        test_bars=5,
    )
    flat_res = run_walk_forward(req, _make_series(flat_candles), as_of_utc=AS_OF_UTC)
    assert flat_res.metrics.guard.sharpe is None
    assert flat_res.metrics.guard.max_drawdown == 0.0
    assert flat_res.metrics.guard.final_equity_usd == Decimal("10000")

    # 2. Baseline bankruptcy via huge extrapolation cost (tiny volume -> huge 2q/D_t -> E_base = 0)
    crash_candles = _build_positive_edge_candles(train_start, (oos_end - train_start).days)
    # Make 2026-08-31 have tiny volume (100 -> D_t=10 -> cost = 2*10000/10 = 2000 = 200,000% -> E_base=0!)
    crash_candles = [
        _make_candle(c.day_utc, close_p="103", volume="100")
        if c.day_utc == date(2026, 8, 31)
        else c
        for c in crash_candles
    ]
    bankrupt_res = run_walk_forward(req, _make_series(crash_candles), as_of_utc=AS_OF_UTC)
    assert bankrupt_res.points[0].baseline_equity_usd == Decimal("0")
    assert bankrupt_res.points[1].baseline_planned_position_usd == Decimal("0")
    assert bankrupt_res.points[1].baseline_position_usd == Decimal("0")
    assert bankrupt_res.metrics.baseline.final_equity_usd == Decimal("0")
    assert bankrupt_res.metrics.baseline.max_drawdown == 1.0
    assert bankrupt_res.metrics.baseline.total_return == -1.0


async def test_20_day_folds_excess_returns_and_fixture_e2e(frozen_clock: FrozenClock) -> None:
    """LT-05 E2E: Run walk-forward on 245d NVDAx fixture with 20d UTC folds and strict JSON check."""
    settings = DataSettings.from_env({"DATA_MODE": "fixture"}, load_dotenv_file=False)
    async with CoinGeckoAnalystClient(settings, clock_fn=frozen_clock.now_utc) as client:
        manifest = client.fixtures.manifest()
        pool_addr = manifest["pools"]["MID_NVDAX_USDC_ORCA"]
        mint_addr = manifest["mints"]["NVDAX_PRIMARY"]
        series = await client.get_daily_ohlcv(
            pool_addr,
            selected_mint=mint_addr,
            start_date=date(2026, 4, 1),
            end_date=date(2026, 12, 2),
        )

    req = BacktestRequest(
        pool_address=pool_addr,
        selected_mint=mint_addr,
        start_date=date(2026, 10, 1),
        end_date=date(2026, 11, 15),  # 45 OOS days -> 20 + 20 + 5 = 3 folds
        initial_capital_usd=Decimal("10000"),
        train_bars=60,
        test_bars=20,
    )
    res = run_walk_forward(req, series, as_of_utc=frozen_clock.now_utc())

    assert len(res.points) == 45
    assert [f.n_test_days for f in res.folds] == [20, 20, 5]
    assert res.folds[0].test_start == date(2026, 10, 1)
    assert res.folds[0].test_end == date(2026, 10, 20)
    assert res.folds[0].train_start is not None
    assert res.folds[0].train_end == date(2026, 9, 30)
    assert res.folds[2].test_end == date(2026, 11, 14)

    # Check excess return identity
    assert res.metrics.excess_return == pytest.approx(
        res.metrics.guard.total_return - res.metrics.baseline.total_return
    )
    for fold in res.folds:
        assert fold.excess_return == pytest.approx(fold.guard_return - fold.baseline_return)

    # Strict JSON serialization check (Decimal as strings, finite numbers, attribution preserved)
    dumped = _strict_json_loads(res.model_dump_json())
    assert isinstance(dumped["metrics"]["guard"]["final_equity_usd"], str)
    assert dumped["source"]["attribution"] == "Data by Coingecko API"
    assert dumped["assumptions"]["depth_basis"] == "historical_volume"


def test_insufficient_history_and_validation_errors() -> None:
    """SPEC §3.3 & #27: Insufficient prior/OOS history raises 422 INSUFFICIENT_HISTORY."""
    train_start = date(2026, 8, 15)
    oos_start = date(2026, 9, 1)  # Only 17 prior days (< 30 train_bars)
    oos_end = date(2026, 9, 10)
    candles = _build_positive_edge_candles(train_start, (oos_end - train_start).days)

    req = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=oos_start,
        end_date=oos_end,
        initial_capital_usd=Decimal("10000"),
        train_bars=30,
        test_bars=5,
    )
    with pytest.raises(TailGuardDataError) as exc_info:
        run_walk_forward(req, _make_series(candles), as_of_utc=AS_OF_UTC)
    assert exc_info.value.http_status == 422
    assert exc_info.value.code == "INSUFFICIENT_HISTORY"


def test_bypassed_validation_bounds_negative_volume_and_nonfinite_candle() -> None:
    """Verify model_construct bypasses for test_bars=0, negative volume, and NaN candle fail safely."""
    train_start = date(2026, 8, 1)
    oos_start = date(2026, 9, 1)
    oos_end = date(2026, 9, 11)
    base_candles = _build_positive_edge_candles(train_start, (oos_end - train_start).days)

    # 1. Bypass Pydantic on test_bars=0 -> must return 422 VALIDATION_ERROR (never zero-step loop)
    bad_req = BacktestRequest.model_construct(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=oos_start,
        end_date=oos_end,
        initial_capital_usd=Decimal("10000"),
        train_bars=30,
        test_bars=0,
        spread_bps=Decimal("50"),
        fee_bps=Decimal("30"),
    )
    with pytest.raises(TailGuardDataError) as exc_bounds:
        run_walk_forward(bad_req, _make_series(base_candles), as_of_utc=AS_OF_UTC)
    assert exc_bounds.value.http_status == 422
    assert exc_bounds.value.code == "VALIDATION_ERROR"

    valid_req = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=oos_start,
        end_date=oos_end,
        initial_capital_usd=Decimal("10000"),
        train_bars=30,
        test_bars=5,
    )

    # 2. Explicit negative volume on an OOS day must NEVER execute
    neg_vol_day = date(2026, 9, 4)
    neg_vol_candles = [
        Candle.model_construct(
            day_utc=c.day_utc,
            open_usd=c.open_usd,
            high_usd=c.high_usd,
            low_usd=c.low_usd,
            close_usd=c.close_usd,
            volume_usd=Decimal("-500"),
        )
        if c.day_utc == neg_vol_day
        else c
        for c in base_candles
    ]
    neg_series = OhlcvSeriesResult.model_construct(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        token_side="base",
        candles=neg_vol_candles,
        source=_make_source(),
    )
    neg_res = run_walk_forward(valid_req, neg_series, as_of_utc=AS_OF_UTC)
    idx_neg = (neg_vol_day - oos_start).days
    assert neg_res.points[idx_neg].skip_reason == "INVALID_CANDLE"
    assert neg_res.points[idx_neg].baseline_position_usd == Decimal("0")
    assert neg_res.points[idx_neg].guard_position_usd == Decimal("0")

    # 3. Non-finite Decimal (NaN) on an OOS day -> 503 UPSTREAM_BAD_DATA
    nan_candles = [
        Candle.model_construct(
            day_utc=c.day_utc,
            open_usd=Decimal("NaN"),
            high_usd=c.high_usd,
            low_usd=c.low_usd,
            close_usd=c.close_usd,
            volume_usd=c.volume_usd,
        )
        if c.day_utc == neg_vol_day
        else c
        for c in base_candles
    ]
    nan_series = OhlcvSeriesResult.model_construct(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        token_side="base",
        candles=nan_candles,
        source=_make_source(),
    )
    with pytest.raises(TailGuardDataError) as exc_nan:
        run_walk_forward(valid_req, nan_series, as_of_utc=AS_OF_UTC)
    assert exc_nan.value.http_status == 503
    assert exc_nan.value.code == "UPSTREAM_BAD_DATA"


def test_max_span_730_days_37_folds_completes_with_finite_sharpe() -> None:
    """Regression: Full 730-day OOS window (37 folds, last fold 10 days) produces finite metrics & strict JSON."""
    oos_end = date(2026, 12, 2)
    oos_start = oos_end - timedelta(days=730)
    train_start = oos_start - timedelta(days=65)
    candles = _build_positive_edge_candles(
        train_start,
        (oos_end - train_start).days,
        volume="50000000",
    )

    req = BacktestRequest(
        pool_address=POOL_ADDR,
        selected_mint=MINT_ADDR,
        start_date=oos_start,
        end_date=oos_end,
        initial_capital_usd=Decimal("10000"),
        train_bars=60,
        test_bars=20,
        spread_bps=Decimal("50"),
        fee_bps=Decimal("30"),
    )
    res = run_walk_forward(req, _make_series(candles), as_of_utc=AS_OF_UTC)

    assert len(res.points) == 730
    assert len(res.folds) == 37
    assert res.folds[0].n_test_days == 20
    assert res.folds[-1].n_test_days == 10
    assert res.metrics.baseline.sharpe is not None
    assert res.metrics.guard.sharpe is not None

    dumped = _strict_json_loads(res.model_dump_json())
    assert isinstance(dumped["metrics"]["guard"]["sharpe"], float)
    assert isinstance(dumped["metrics"]["baseline"]["sharpe"], float)
