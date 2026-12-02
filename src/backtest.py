"""Strict causal walk-forward backtest engine with HWM cooldown for TailGuard."""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from decimal import Context, Decimal, DecimalException, localcontext
from fractions import Fraction
from typing import Literal

from src.data.errors import TailGuardDataError
from src.data.validators import ensure_utc_datetime
from src.risk import (
    _DEPTH_CAP,
    _DEPTH_FRACTION,
    _KELLY_FRACTION,
    _MAX_EQUITY_USD,
    _PORTFOLIO_CAP,
    _VARIANCE_FLOOR,
    _VOLUME_CAP,
    candle_has_valid_prices,
    candle_return,
    exact_fraction,
    fraction_to_decimal,
    liquidity_depth_usd,
    round_trip_cost_fraction,
    sample_return_statistics,
    solve_fractional_kelly,
)
from src.schemas import (
    BacktestCounts,
    BacktestMetrics,
    BacktestRequest,
    BacktestResult,
    BaselineDepthCheck,
    Candle,
    CostAssumptions,
    EquityPoint,
    FoldSummary,
    OhlcvSeriesResult,
    StrategyMetrics,
)

_ZERO = Decimal("0")
_MAX_SPAN_DAYS = 730
_MIN_TRAIN_BARS = 30
_MAX_TRAIN_BARS = 180
_MIN_TEST_BARS = 5
_MAX_TEST_BARS = 60
_HWM_TRIGGER = Fraction(15, 100)
_COOLDOWN_DAYS = 5
_DEPTH_THRESHOLD_FRACTION = Fraction(1, 5)
_SHARPE_CONTEXT = Context(prec=60)
_SHARPE_VARIANCE_FLOOR = Decimal("1e-24")
_SHARPE_STD_FLOOR = Decimal("1e-12")
_ANNUALIZATION_DAYS = Decimal(365)

GuardState = Literal["ACTIVE", "COOLDOWN", "BANKRUPT"]


def _to_finite_float(value: Fraction | Decimal) -> float:
    """Convert an exact Fraction or Decimal to a finite float, raising UPSTREAM_BAD_DATA on overflow."""
    try:
        numeric = float(value)
    except OverflowError:
        raise TailGuardDataError(
            "UPSTREAM_BAD_DATA",
            "Backtest metric exceeds finite floating-point range.",
        ) from None
    if not math.isfinite(numeric):
        raise TailGuardDataError(
            "UPSTREAM_BAD_DATA",
            "Backtest metric evaluated to a non-finite number.",
        )
    return numeric


def _validate_backtest_inputs(
    request: BacktestRequest,
    series: OhlcvSeriesResult,
    as_of_utc: datetime,
) -> datetime:
    """Validate request bounds, pool/mint identity, and UTC clock before simulation."""
    try:
        as_of = ensure_utc_datetime(as_of_utc)
    except (ValueError, OverflowError):
        raise TailGuardDataError(
            "VALIDATION_ERROR",
            "Backtest evaluation requires a timezone-aware UTC timestamp.",
        ) from None

    if request.pool_address != series.pool_address:
        raise TailGuardDataError(
            "POOL_NOT_FOUND",
            "The supplied OHLCV series belongs to a different pool.",
        )
    if request.selected_mint != series.selected_mint:
        raise TailGuardDataError(
            "MINT_MISMATCH",
            "The supplied OHLCV series belongs to a different token mint.",
        )

    if (
        type(request.train_bars) is not int
        or not _MIN_TRAIN_BARS <= request.train_bars <= _MAX_TRAIN_BARS
        or type(request.test_bars) is not int
        or not _MIN_TEST_BARS <= request.test_bars <= _MAX_TEST_BARS
    ):
        raise TailGuardDataError(
            "VALIDATION_ERROR",
            "train_bars must be in [30, 180] and test_bars must be in [5, 60].",
        )

    if request.end_date <= request.start_date:
        raise TailGuardDataError(
            "VALIDATION_ERROR",
            "end_date must be strictly after start_date.",
        )
    if request.end_date > as_of.date():
        raise TailGuardDataError(
            "VALIDATION_ERROR",
            "end_date must not be later than current UTC date.",
        )
    if (request.end_date - request.start_date).days > _MAX_SPAN_DAYS:
        raise TailGuardDataError(
            "VALIDATION_ERROR",
            f"Backtest date range cannot exceed {_MAX_SPAN_DAYS} days.",
        )

    cap = request.initial_capital_usd
    spread = request.spread_bps
    fee = request.fee_bps
    if (
        any(not isinstance(x, Decimal) or not x.is_finite() for x in (cap, spread, fee))
        or not _ZERO < cap <= _MAX_EQUITY_USD
        or not _ZERO <= spread <= Decimal(1000)
        or not _ZERO <= fee <= Decimal(1000)
    ):
        raise TailGuardDataError(
            "VALIDATION_ERROR",
            "Invalid initial capital, spread_bps, or fee_bps.",
        )
    try:
        for num in (cap, spread, fee):
            exact_fraction(num)
    except OverflowError:
        raise TailGuardDataError(
            "VALIDATION_ERROR",
            "Backtest request numeric precision exceeds supported range.",
        ) from None

    return as_of


def _validate_candle_finiteness(candle: Candle, day: date) -> None:
    """Validate finiteness and Decimal expansion range of a single candle on observation."""
    fields = (
        candle.open_usd,
        candle.high_usd,
        candle.low_usd,
        candle.close_usd,
        candle.volume_usd,
    )
    if any(not isinstance(v, Decimal) or not v.is_finite() for v in fields):
        raise TailGuardDataError(
            "UPSTREAM_BAD_DATA",
            f"Non-finite OHLCV values encountered on {day.isoformat()}.",
        )
    try:
        for v in fields:
            exact_fraction(v)
    except OverflowError:
        raise TailGuardDataError(
            "UPSTREAM_BAD_DATA",
            f"OHLCV numeric exponent out of range on {day.isoformat()}.",
        ) from None


def _candles_equal(a: Candle, b: Candle) -> bool:
    return (
        a.day_utc == b.day_utc
        and a.open_usd == b.open_usd
        and a.high_usd == b.high_usd
        and a.low_usd == b.low_usd
        and a.close_usd == b.close_usd
        and a.volume_usd == b.volume_usd
    )


def _group_candles_by_day_causal(
    series: OhlcvSeriesResult,
    cutoff_day_excl: date,
) -> dict[date, list[Candle]]:
    """Group candles strictly by `day_utc < cutoff_day_excl` without reading OHLCV values."""
    grouped: dict[date, list[Candle]] = {}
    for candle in series.candles:
        day = candle.day_utc
        if type(day) is not date or day >= cutoff_day_excl:
            continue
        grouped.setdefault(day, []).append(candle)
    return grouped


def _resolve_day_candle(day: date, candidates: list[Candle] | None) -> tuple[Candle | None, bool]:
    """Resolve candidate candles for a single day on observation.

    Returns `(resolved_candle, has_conflict)`.
    Raises `TailGuardDataError(UPSTREAM_BAD_DATA, 503)` if any field is non-finite.
    """
    if not candidates:
        return None, False
    first = candidates[0]
    _validate_candle_finiteness(first, day)
    has_conflict = False
    for other in candidates[1:]:
        _validate_candle_finiteness(other, day)
        if not _candles_equal(first, other):
            has_conflict = True
    return (None, True) if has_conflict else (first, False)


def _is_tradable_candle(candle: Candle | None) -> bool:
    """True iff candle exists, has valid positive OHLC bounds, and has volume_usd > 0."""
    if candle is None:
        return False
    return candle_has_valid_prices(candle) and candle.volume_usd > _ZERO


def _build_training_window(
    prior_valid_days: list[date],
    asof_day: date,
    train_bars: int,
) -> tuple[date, date, list[date]] | None:
    """Return `(train_start, train_end, window_days)` using only days `<= asof_day`."""
    eligible = [d for d in prior_valid_days if d <= asof_day]
    if len(eligible) < train_bars:
        return None
    window = eligible[-train_bars:]
    max_span = math.ceil(1.5 * train_bars)
    if (window[-1] - window[0]).days > max_span:
        return None
    return window[0], window[-1], window


def _compute_strategy_metrics(
    initial_capital: Decimal,
    daily_equities: list[Decimal],
    daily_returns: list[Fraction],
) -> StrategyMetrics:
    """Compute final equity, total return, annualized Sharpe (or null), and max drawdown."""
    final_equity = daily_equities[-1]
    cap_exact = exact_fraction(initial_capital)
    total_ret_exact = (exact_fraction(final_equity) - cap_exact) / cap_exact

    h_peak = initial_capital
    max_dd = Fraction(0)
    for eq in daily_equities:
        if eq > h_peak:
            h_peak = eq
        if h_peak > _ZERO:
            dd = (exact_fraction(h_peak) - exact_fraction(eq)) / exact_fraction(h_peak)
            if dd > max_dd:
                max_dd = dd

    sharpe: float | None = None
    if len(daily_returns) >= 2:
        with localcontext(_SHARPE_CONTEXT):
            dec_returns = [
                Decimal(r.numerator) / Decimal(r.denominator) for r in daily_returns
            ]
            n_dec = Decimal(len(dec_returns))
            mean_dec = sum(dec_returns, _ZERO) / n_dec
            var_dec = sum(((r - mean_dec) ** 2 for r in dec_returns), _ZERO) / Decimal(
                len(dec_returns) - 1
            )
            if var_dec > _SHARPE_VARIANCE_FLOOR:
                std_dec = var_dec.sqrt()
                if std_dec > _SHARPE_STD_FLOOR:
                    sharpe_dec = (_ANNUALIZATION_DAYS.sqrt() * mean_dec) / std_dec
                    sharpe = _to_finite_float(sharpe_dec)

    return StrategyMetrics(
        final_equity_usd=final_equity,
        total_return=_to_finite_float(total_ret_exact),
        sharpe=sharpe,
        max_drawdown=min(1.0, max(0.0, _to_finite_float(max_dd))),
    )


def _make_depth_check(executed_notional: Decimal, available_depth: Decimal) -> BaselineDepthCheck:
    threshold_met = (
        available_depth > _ZERO
        and exact_fraction(executed_notional)
        >= _DEPTH_THRESHOLD_FRACTION * exact_fraction(available_depth)
    )
    return BaselineDepthCheck(
        executed_notional_usd=executed_notional,
        available_depth_usd=available_depth,
        threshold_met=threshold_met,
    )


def _add_usd_exact(left: Decimal, right: Decimal) -> Decimal:
    """Add two finite nonnegative USD values without rounding the depth threshold."""
    if left.is_zero():
        return right
    if right.is_zero():
        return left
    smallest_place = min(left.as_tuple().exponent, right.as_tuple().exponent)
    largest_place = max(left.adjusted(), right.adjusted())
    # Retain every aligned digit plus one possible carry.
    with localcontext(Context(prec=largest_place - smallest_place + 2)):
        return left + right


def _execute_strategy_bar(
    *,
    equity: Decimal,
    planned_qty: Decimal,
    depth_t: Decimal,
    gross_return_d: Fraction,
    fee_bps: Decimal,
    spread_bps: Decimal,
) -> Decimal:
    """Apply `E_{t+1} = max(0, E_t + q_t * [r_{t+1} - c(q_t, D_t)])` using exact Fractions."""
    cost_frac = round_trip_cost_fraction(planned_qty, depth_t, fee_bps, spread_bps)
    pnl_frac = exact_fraction(planned_qty) * (gross_return_d - cost_frac)
    new_eq_frac = exact_fraction(equity) + pnl_frac
    if new_eq_frac <= 0:
        return _ZERO
    return fraction_to_decimal(new_eq_frac)


def _run_simulation(
    request: BacktestRequest,
    series: OhlcvSeriesResult,
    as_of: datetime,
) -> BacktestResult:
    """Execute strict causal walk-forward simulation over `[start_date, end_date)`."""
    cutoff_day_excl = min(request.end_date, as_of.date())
    grouped_by_day = _group_candles_by_day_causal(series, cutoff_day_excl)

    oos_days_count = (request.end_date - request.start_date).days
    if oos_days_count < request.test_bars:
        raise TailGuardDataError(
            "INSUFFICIENT_HISTORY",
            (
                f"Insufficient OOS calendar days: oos_calendar_days={oos_days_count} "
                f"(need {request.test_bars})."
            ),
        )

    # Validate & index only historical candles strictly before `start_date`.
    observed_candles: dict[date, Candle] = {}
    prior_valid_days: list[date] = []
    for day in sorted(d for d in grouped_by_day if d < request.start_date):
        resolved, has_conflict = _resolve_day_candle(day, grouped_by_day[day])
        if has_conflict or resolved is None:
            continue
        observed_candles[day] = resolved
        if _is_tradable_candle(resolved):
            prior_valid_days.append(day)

    if len(prior_valid_days) < request.train_bars:
        raise TailGuardDataError(
            "INSUFFICIENT_HISTORY",
            (
                f"Insufficient prior valid candles: prior_valid={len(prior_valid_days)} "
                f"(need {request.train_bars})."
            ),
        )

    # Pre-build fold ranges over the 24/7 UTC OOS calendar.
    fold_ranges: list[tuple[int, date, date]] = []
    fold_idx = 1
    offset = 0
    while offset < oos_days_count:
        f_start = request.start_date + timedelta(days=offset)
        f_end_excl = min(request.end_date, f_start + timedelta(days=request.test_bars))
        f_end_incl = f_end_excl - timedelta(days=1)
        fold_ranges.append((fold_idx, f_start, f_end_incl))
        fold_idx += 1
        offset += request.test_bars

    # Causal state initialized at E_0 before start_date
    e_base = request.initial_capital_usd
    e_guard = request.initial_capital_usd
    e0_exact = exact_fraction(request.initial_capital_usd)
    h_risk = request.initial_capital_usd
    guard_status: GuardState = "ACTIVE"
    cooldown_remaining = 0

    known_valid_days: list[date] = list(prior_valid_days)
    oos_valid_count = 0

    points: list[EquityPoint] = []
    folds: list[FoldSummary] = []

    base_equities: list[Decimal] = []
    guard_equities: list[Decimal] = []
    base_daily_returns: list[Fraction] = []
    guard_daily_returns: list[Fraction] = []

    total_base_executed_notional = _ZERO
    total_base_available_depth = _ZERO

    cnt_base_exec = 0
    cnt_guard_exec = 0
    cnt_no_candle = 0
    cnt_zero_vol = 0
    cnt_cooldown = 0
    cnt_base_extrapolated = 0

    for fold_id, fold_start, fold_end in fold_ranges:
        fold_open_base = e_base
        fold_open_guard = e_guard
        fold_base_exec_notional = _ZERO
        fold_base_avail_depth = _ZERO
        fold_train_start: date | None = None
        fold_train_end: date | None = None

        n_fold_days = (fold_end - fold_start).days + 1
        for day_offset in range(n_fold_days):
            d = fold_start + timedelta(days=day_offset)
            t_prior = d - timedelta(days=1)

            # ------------------------------------------------------------------
            # PHASE 1: Seal planned positions using ONLY information known at t_prior close
            # (NEVER touch day `d`'s OHLCV fields before this phase completes!)
            # ------------------------------------------------------------------
            entering_state: GuardState
            if guard_status == "BANKRUPT" or e_guard == _ZERO:
                entering_state = "BANKRUPT"
                guard_status = "BANKRUPT"
            elif cooldown_remaining > 0:
                entering_state = "COOLDOWN"
            else:
                entering_state = "ACTIVE"

            prior_candle = observed_candles.get(t_prior)
            prior_tradable = _is_tradable_candle(prior_candle)

            depth_t: Decimal | None = None
            base_planned = _ZERO
            guard_planned = _ZERO
            signal_asof_day: date | None = None
            train_start_day: date | None = None
            train_end_day: date | None = None
            plan_block_reason: str | None = None

            if not prior_tradable:
                plan_block_reason = "NO_PRIOR_SIGNAL"
            else:
                assert prior_candle is not None
                vol_t = prior_candle.volume_usd
                depth_t = liquidity_depth_usd(vol_t)
                if depth_t <= _ZERO:
                    depth_t = None
                    plan_block_reason = "NO_PRIOR_SIGNAL"
                else:
                    if e_base > _ZERO:
                        base_planned = e_base
                        signal_asof_day = t_prior

                    if entering_state == "BANKRUPT":
                        plan_block_reason = "BANKRUPT"
                    elif entering_state == "COOLDOWN":
                        plan_block_reason = "COOLDOWN"
                    else:
                        win = _build_training_window(known_valid_days, t_prior, request.train_bars)
                        if win is None:
                            plan_block_reason = "INSUFFICIENT_HISTORY"
                        else:
                            w_start, w_end, w_days = win
                            mean_t, var_t = sample_return_statistics(
                                candle_return(observed_candles[wd]) for wd in w_days
                            )
                            signal_asof_day = t_prior
                            train_start_day = w_start
                            train_end_day = w_end

                            fixed_cost = round_trip_cost_fraction(
                                _ZERO, depth_t, request.fee_bps, request.spread_bps
                            )
                            if var_t <= exact_fraction(_VARIANCE_FLOOR):
                                plan_block_reason = "ZERO_VARIANCE"
                            elif mean_t <= fixed_cost:
                                plan_block_reason = "NON_POSITIVE_EDGE"
                            else:
                                q_guard, _ = solve_fractional_kelly(
                                    equity_usd=e_guard,
                                    depth_usd=depth_t,
                                    volume_usd=vol_t,
                                    mean_return=mean_t,
                                    sample_variance=var_t,
                                    fee_bps=request.fee_bps,
                                    spread_bps=request.spread_bps,
                                )
                                guard_planned = q_guard
                                if guard_planned == _ZERO:
                                    plan_block_reason = "ZERO_KELLY_SIZE"

            if d == fold_start:
                fold_train_start = train_start_day
                fold_train_end = train_end_day

            # ------------------------------------------------------------------
            # PHASE 2: Observe day `d` OHLCV and execute sealed plans
            # ------------------------------------------------------------------
            prev_e_base = e_base
            prev_e_guard = e_guard

            if entering_state == "COOLDOWN":
                cnt_cooldown += 1

            today_candle, has_conflict = _resolve_day_candle(d, grouped_by_day.get(d))
            base_exec = _ZERO
            guard_exec = _ZERO
            point_base_depth: Decimal | None = None
            point_at_or_above_thresh = False
            skip_reason: str | None = None

            # No usable candle includes genuine gaps and finite but invalid or
            # conflicting bars. Only a valid price bar may count as zero volume.
            if has_conflict:
                cnt_no_candle += 1
                skip_reason = "INVALID_CANDLE"
            elif today_candle is None:
                cnt_no_candle += 1
                skip_reason = "COOLDOWN" if entering_state == "COOLDOWN" else "NO_CANDLE"
            elif today_candle.volume_usd < _ZERO or not candle_has_valid_prices(today_candle):
                cnt_no_candle += 1
                skip_reason = "INVALID_CANDLE"
            elif today_candle.volume_usd == _ZERO:
                observed_candles[d] = today_candle
                cnt_zero_vol += 1
                skip_reason = "COOLDOWN" if entering_state == "COOLDOWN" else "ZERO_VOLUME"
            else:
                # Day d is valid and tradable
                observed_candles[d] = today_candle
                oos_valid_count += 1
                known_valid_days.append(d)

                if depth_t is None or depth_t <= _ZERO:
                    skip_reason = "COOLDOWN" if entering_state == "COOLDOWN" else "NO_PRIOR_SIGNAL"
                else:
                    gross_ret_d = candle_return(today_candle)

                    if base_planned > _ZERO:
                        base_exec = base_planned
                        e_base = _execute_strategy_bar(
                            equity=e_base,
                            planned_qty=base_exec,
                            depth_t=depth_t,
                            gross_return_d=gross_ret_d,
                            fee_bps=request.fee_bps,
                            spread_bps=request.spread_bps,
                        )
                        cnt_base_exec += 1
                        point_base_depth = depth_t
                        fold_base_exec_notional = _add_usd_exact(fold_base_exec_notional, base_exec)
                        fold_base_avail_depth = _add_usd_exact(fold_base_avail_depth, depth_t)
                        total_base_executed_notional = _add_usd_exact(total_base_executed_notional, base_exec)
                        total_base_available_depth = _add_usd_exact(total_base_available_depth, depth_t)

                        threshold_exact = _DEPTH_THRESHOLD_FRACTION * exact_fraction(depth_t)
                        base_exec_exact = exact_fraction(base_exec)
                        point_at_or_above_thresh = base_exec_exact >= threshold_exact
                        if base_exec_exact > threshold_exact:
                            cnt_base_extrapolated += 1

                    if guard_planned > _ZERO:
                        guard_exec = guard_planned
                        e_guard = _execute_strategy_bar(
                            equity=e_guard,
                            planned_qty=guard_exec,
                            depth_t=depth_t,
                            gross_return_d=gross_ret_d,
                            fee_bps=request.fee_bps,
                            spread_bps=request.spread_bps,
                        )
                        cnt_guard_exec += 1
                        skip_reason = None
                    else:
                        skip_reason = plan_block_reason

            # ------------------------------------------------------------------
            # PHASE 3: End-of-day HWM stop-loss state machine & daily accounting
            # ------------------------------------------------------------------
            reported_state: GuardState = entering_state
            if e_guard == _ZERO:
                guard_status = "BANKRUPT"
                reported_state = "BANKRUPT"
                cooldown_remaining = 0
            else:
                if e_guard > h_risk:
                    h_risk = e_guard

                if entering_state == "ACTIVE":
                    if h_risk > _ZERO:
                        dd_risk = (exact_fraction(h_risk) - exact_fraction(e_guard)) / exact_fraction(
                            h_risk
                        )
                        if dd_risk >= _HWM_TRIGGER:
                            cooldown_remaining = _COOLDOWN_DAYS
                elif entering_state == "COOLDOWN":
                    cooldown_remaining -= 1
                    if cooldown_remaining <= 0:
                        cooldown_remaining = 0
                        h_risk = e_guard
                        guard_status = "ACTIVE"

            g_base = (
                (exact_fraction(e_base) - exact_fraction(prev_e_base)) / exact_fraction(prev_e_base)
                if prev_e_base > _ZERO
                else Fraction(0)
            )
            g_guard = (
                (exact_fraction(e_guard) - exact_fraction(prev_e_guard)) / exact_fraction(prev_e_guard)
                if prev_e_guard > _ZERO
                else Fraction(0)
            )
            excess_daily = g_guard - g_base
            excess_total = (exact_fraction(e_guard) - exact_fraction(e_base)) / e0_exact

            base_equities.append(e_base)
            guard_equities.append(e_guard)
            base_daily_returns.append(g_base)
            guard_daily_returns.append(g_guard)

            points.append(
                EquityPoint(
                    day_utc=d,
                    baseline_equity_usd=e_base,
                    guard_equity_usd=e_guard,
                    guard_state=reported_state,
                    guard_position_usd=guard_exec,
                    baseline_position_usd=base_exec,
                    guard_planned_position_usd=guard_planned,
                    baseline_planned_position_usd=base_planned,
                    excess_daily_return=_to_finite_float(excess_daily),
                    excess_total_return=_to_finite_float(excess_total),
                    baseline_depth_usd=point_base_depth,
                    baseline_at_or_above_depth_threshold=point_at_or_above_thresh,
                    signal_asof_day=signal_asof_day,
                    train_start_day=train_start_day,
                    train_end_day=train_end_day,
                    fold_id=fold_id,
                    skip_reason=skip_reason,
                )
            )

        fold_base_ret = (
            (exact_fraction(e_base) - exact_fraction(fold_open_base)) / exact_fraction(fold_open_base)
            if fold_open_base > _ZERO
            else Fraction(0)
        )
        fold_guard_ret = (
            (exact_fraction(e_guard) - exact_fraction(fold_open_guard)) / exact_fraction(fold_open_guard)
            if fold_open_guard > _ZERO
            else Fraction(0)
        )
        fold_excess_ret = fold_guard_ret - fold_base_ret

        folds.append(
            FoldSummary(
                fold_id=fold_id,
                train_start=fold_train_start,
                train_end=fold_train_end,
                test_start=fold_start,
                test_end=fold_end,
                n_test_days=n_fold_days,
                baseline_close_equity_usd=e_base,
                guard_close_equity_usd=e_guard,
                baseline_return=_to_finite_float(fold_base_ret),
                guard_return=_to_finite_float(fold_guard_ret),
                excess_return=_to_finite_float(fold_excess_ret),
                baseline_depth_check=_make_depth_check(
                    fold_base_exec_notional, fold_base_avail_depth
                ),
            )
        )

    if oos_valid_count < 2:
        raise TailGuardDataError(
            "INSUFFICIENT_HISTORY",
            f"Insufficient valid OOS candles: oos_valid={oos_valid_count} (need 2).",
        )

    baseline_metrics = _compute_strategy_metrics(
        request.initial_capital_usd, base_equities, base_daily_returns
    )
    guard_metrics = _compute_strategy_metrics(
        request.initial_capital_usd, guard_equities, guard_daily_returns
    )
    total_excess_return = _to_finite_float(
        (exact_fraction(e_guard) - exact_fraction(e_base)) / e0_exact
    )

    assumptions = CostAssumptions(
        depth_basis="historical_volume",
        depth_fraction=float(_DEPTH_FRACTION),
        max_depth_fraction=float(_DEPTH_CAP),
        max_volume_fraction=float(_VOLUME_CAP),
        fractional_kelly=float(_KELLY_FRACTION),
        portfolio_cap=float(_PORTFOLIO_CAP),
        hwm_trigger=float(_HWM_TRIGGER),
        cooldown_days=_COOLDOWN_DAYS,
        fee_bps=request.fee_bps,
        fee_source="backtest_assumption",
        spread_bps=request.spread_bps,
        spread_source="user" if "spread_bps" in request.model_fields_set else "default",
    )

    warnings = [
        "Historical depth proxy D_t = 0.10 * V_t uses prior-day trading volume, not executable orderbook depth.",
        "Intraday open-to-close execution omits overnight holding risk, MEV, gas, and routing failures.",
        "Single-pool history carries survivorship selection bias and cannot be generalized to the full market.",
    ]
    if cnt_base_extrapolated > 0:
        warnings.append(
            f"Baseline order exceeded 0.20 * D_t on {cnt_base_extrapolated} day(s): "
            "extrapolated impact stress scenario, not executable fill prices."
        )

    evaluated_source = series.with_evaluated_age(as_of).source

    return BacktestResult(
        points=points,
        metrics=BacktestMetrics(
            baseline=baseline_metrics,
            guard=guard_metrics,
            excess_return=total_excess_return,
        ),
        folds=folds,
        counts=BacktestCounts(
            baseline_executed=cnt_base_exec,
            guard_executed=cnt_guard_exec,
            no_candle_days=cnt_no_candle,
            zero_volume_days=cnt_zero_vol,
            cooldown_days=cnt_cooldown,
            baseline_extrapolated=cnt_base_extrapolated,
        ),
        baseline_depth_check=_make_depth_check(
            total_base_executed_notional, total_base_available_depth
        ),
        assumptions=assumptions,
        warnings=warnings,
        source=evaluated_source,
    )


def run_walk_forward(
    request: BacktestRequest,
    series: OhlcvSeriesResult,
    *,
    as_of_utc: datetime,
) -> BacktestResult:
    """Run strictly causal walk-forward simulation for baseline vs TailGuard."""
    as_of = _validate_backtest_inputs(request, series, as_of_utc)
    try:
        return _run_simulation(request, series, as_of)
    except (DecimalException, OverflowError):
        raise TailGuardDataError(
            "UPSTREAM_BAD_DATA",
            "Backtest inputs exceed the finite calculation range.",
        ) from None
