"""Liquidity impact and Fractional Kelly sizing for TailGuard."""

from collections.abc import Iterable
from datetime import date, datetime
from decimal import Context, Decimal, DecimalException, ROUND_FLOOR, localcontext
from fractions import Fraction
from math import isfinite
from sys import int_info
from typing import Literal

from src.data.errors import TailGuardDataError
from src.data.validators import ensure_utc_datetime, parse_finite_decimal
from src.schemas import Candle, CostAssumptions, HardLimits, PoolSnapshot, RiskRequest, RiskResult

_ZERO = Decimal(0)
_CENT = Decimal("0.01")
_BPS = Decimal(10_000)
_DEFAULT_FEE_BPS = Decimal(30)
_DEPTH_FRACTION = Decimal("0.10")
_PORTFOLIO_CAP = Decimal("0.10")
_DEPTH_CAP = Decimal("0.02")
_VOLUME_CAP = Decimal("0.01")
_KELLY_FRACTION = Decimal("0.25")
_VARIANCE_FLOOR = Decimal("1e-12")
_HISTORY_COUNT = 60
_HISTORY_SPAN_DAYS = 90
_BISECTION_STEPS = 60
_MAX_EQUITY_USD = Decimal(1_000_000_000)
_DISPLAY_CONTEXT = Context(prec=60)
_CENTS_PER_DOLLAR = 100
_MAX_EXTRA_DECIMAL_DIGITS = int_info.default_max_str_digits
_EXACT_VARIANCE_FLOOR = Fraction(_VARIANCE_FLOOR)
_EXACT_KELLY_FRACTION = Fraction(_KELLY_FRACTION)
_EXACT_PORTFOLIO_CAP = Fraction(_PORTFOLIO_CAP)

RiskStatus = Literal[
    "OK", "NO_LIQUIDITY", "NO_VOLUME", "INSUFFICIENT_HISTORY",
    "ZERO_VARIANCE", "NON_POSITIVE_EDGE", "STALE_DATA",
]


def _check_decimal_expansion(value: Decimal) -> None:
    # A compact exponent must not allocate unbounded integers or plain USD strings.
    # Explicit input digits are retained, including precision above the display context.
    _, digits, exponent = value.as_tuple()
    if not value.is_zero() and abs(exponent) > len(digits) + _MAX_EXTRA_DECIMAL_DIGITS:
        raise OverflowError("Decimal exponent exceeds the supported expansion range.")


def exact_fraction(value: Decimal | Fraction) -> Fraction:
    if isinstance(value, Fraction):
        return value
    _check_decimal_expansion(value)
    return Fraction(value)


def _scale_exact(value: Decimal, factor: Decimal) -> Decimal:
    if value.is_zero():
        return _ZERO
    _check_decimal_expansion(value)
    with localcontext(_DISPLAY_CONTEXT) as context:
        context.prec = len(value.as_tuple().digits) + len(factor.as_tuple().digits)
        return value * factor


def fraction_to_decimal(value: Fraction, *, round_down: bool = False) -> Decimal:
    with localcontext(_DISPLAY_CONTEXT) as context:
        if round_down:
            context.rounding = ROUND_FLOOR
        decimal = Decimal(value.numerator) / Decimal(value.denominator)
    _check_decimal_expansion(decimal)
    return decimal


def _fixed_cost_rate(fee_bps: Decimal, spread_bps: Decimal) -> Fraction:
    return (2 * exact_fraction(fee_bps) + exact_fraction(spread_bps)) / int(_BPS)


def _round_trip_cost_exact(
    order_usd: Decimal, depth_usd: Decimal, fee_bps: Decimal, spread_bps: Decimal
) -> Fraction:
    return 2 * exact_fraction(order_usd) / exact_fraction(depth_usd) + _fixed_cost_rate(fee_bps, spread_bps)


def round_trip_cost_fraction(
    order_usd: Decimal, depth_usd: Decimal, fee_bps: Decimal, spread_bps: Decimal
) -> Fraction:
    """Return the exact simulated round trip cost per unit of order notional."""
    if not all(x.is_finite() for x in (order_usd, depth_usd, fee_bps, spread_bps)):
        raise ValueError("Cost inputs must be finite.")
    if order_usd < 0 or depth_usd <= 0 or fee_bps < 0 or spread_bps < 0:
        raise ValueError("Cost inputs require positive depth and nonnegative order, fee, and spread.")
    return _round_trip_cost_exact(order_usd, depth_usd, fee_bps, spread_bps)


def round_trip_cost_rate(
    order_usd: Decimal, depth_usd: Decimal, fee_bps: Decimal, spread_bps: Decimal
) -> Decimal:
    """Return the simulated round trip cost as a Decimal rate."""
    return fraction_to_decimal(round_trip_cost_fraction(order_usd, depth_usd, fee_bps, spread_bps))


def liquidity_depth_usd(liquidity_usd: Decimal) -> Decimal:
    """Scale the observed pool reserve or prior-day volume to its depth proxy."""
    return _scale_exact(liquidity_usd, _DEPTH_FRACTION)


def _hard_limits(
    equity: Decimal, depth: Decimal | None, volume: Decimal | None, kelly: Decimal = _ZERO
) -> HardLimits:
    return HardLimits(
        equity=equity,
        portfolio=_scale_exact(equity, _PORTFOLIO_CAP),
        depth=_scale_exact(depth, _DEPTH_CAP) if depth is not None else _ZERO,
        volume=_scale_exact(volume, _VOLUME_CAP) if volume is not None else _ZERO,
        kelly=kelly,
    )


def solve_fractional_kelly(
    *,
    equity_usd: Decimal,
    depth_usd: Decimal,
    volume_usd: Decimal,
    mean_return: Decimal | Fraction,
    sample_variance: Decimal | Fraction,
    fee_bps: Decimal,
    spread_bps: Decimal,
) -> tuple[Decimal, HardLimits]:
    """Return the largest feasible whole-cent order and its five sizing limits.

    Depth and volume are supplied by the caller, so historical replay can pass its
    causal liquidity proxies through the same solver.
    """
    amount, limits, _ = _solve_fractional_kelly(
        equity_usd, depth_usd, volume_usd, mean_return, sample_variance, fee_bps, spread_bps
    )
    return amount, limits


def _solve_fractional_kelly(
    equity: Decimal,
    depth: Decimal,
    volume: Decimal,
    mean_return: Decimal | Fraction,
    sample_variance: Decimal | Fraction,
    fee_bps: Decimal,
    spread_bps: Decimal,
) -> tuple[Decimal, HardLimits, list[str]]:
    values = (equity, depth, volume, mean_return, sample_variance, fee_bps, spread_bps)
    if not all(isinstance(value, Fraction) or value.is_finite() for value in values):
        raise ValueError("Kelly sizing inputs must be finite.")
    if equity < 0 or min(depth, volume, sample_variance, fee_bps, spread_bps) < 0:
        raise ValueError("Kelly sizing inputs other than mean return must be nonnegative.")

    limits = _hard_limits(equity, depth, volume)
    variance = exact_fraction(sample_variance)
    edge = exact_fraction(mean_return) - _fixed_cost_rate(fee_bps, spread_bps)
    if equity == 0 or depth == 0 or volume == 0 or variance <= _EXACT_VARIANCE_FLOOR or edge <= 0:
        return _ZERO, limits, []

    equity_exact, depth_exact = exact_fraction(equity), exact_fraction(depth)
    # For positive q under the portfolio cap, q/E <= F(q) is equivalent to
    # q*(variance/E + 2*rho/D) <= rho*(mean - fixed costs).
    slope = variance * depth_exact + 2 * _EXACT_KELLY_FRACTION * equity_exact
    intercept = _EXACT_KELLY_FRACTION * edge * equity_exact * depth_exact
    kelly_limit = intercept / slope

    caps = {name: exact_fraction(getattr(limits, name)) for name in ("equity", "portfolio", "depth", "volume")}
    lower = 0
    upper = int(min(caps.values()) * _CENTS_PER_DOLLAR) + 1
    if upper > 1 << _BISECTION_STEPS:
        raise ValueError("Order range exceeds the fixed precision of the Kelly solver.")
    # Compare exact integers in each of 60 bisection steps, without rounding
    # either a whole-cent candidate or the boundary before deciding feasibility.
    kelly_cents_numerator = kelly_limit.numerator * _CENTS_PER_DOLLAR
    for _ in range(_BISECTION_STEPS):
        midpoint = (lower + upper) // 2
        if midpoint * kelly_limit.denominator <= kelly_cents_numerator:
            lower = midpoint
        else:
            upper = midpoint

    caps["kelly"] = kelly_limit
    smallest_cap = min(caps.values())
    binding = [name for name, cap in caps.items() if cap == smallest_cap]
    limits.kelly = fraction_to_decimal(kelly_limit, round_down=True)
    return _scale_exact(Decimal(lower), _CENT), limits, binding


def _finite_positive(value: object) -> Decimal | None:
    try:
        amount = parse_finite_decimal(value)
    except ValueError:
        return None
    return amount if amount > 0 else None


def _sample_statistics(
    candles: Iterable[Candle], as_of_day: date
) -> tuple[Fraction, Fraction] | None:
    by_day: dict[date, Candle] = {}
    conflicts: set[date] = set()
    for candle in candles:
        day = candle.day_utc
        if type(day) is not date or day >= as_of_day:
            continue
        if not candle_has_valid_prices(candle):
            continue
        if _finite_positive(candle.volume_usd) is None:
            continue
        if day in by_day and candle != by_day[day]:
            conflicts.add(day)
        by_day[day] = candle

    days = sorted(by_day.keys() - conflicts, reverse=True)[:_HISTORY_COUNT]
    if len(days) < _HISTORY_COUNT or (days[0] - days[-1]).days > _HISTORY_SPAN_DAYS:
        return None
    return sample_return_statistics(candle_return(by_day[day]) for day in days)


def candle_has_valid_prices(candle: Candle) -> bool:
    """Check finite positive OHLC prices and their high/low bounds."""
    low, opened, closed, high = candle.low_usd, candle.open_usd, candle.close_usd, candle.high_usd
    return (
        all(isinstance(value, Decimal) and value.is_finite() and value > 0 for value in (low, opened, closed, high))
        and low <= min(opened, closed) <= max(opened, closed) <= high
    )


def sample_return_statistics(values: Iterable[Fraction]) -> tuple[Fraction, Fraction]:
    """Compute the exact sample mean and unbiased variance for at least two returns."""
    returns = list(values)
    if len(returns) < 2:
        raise ValueError("At least two returns are required for sample statistics.")
    mean = sum(returns, Fraction()) / len(returns)
    variance = sum(((value - mean) ** 2 for value in returns), Fraction()) / (len(returns) - 1)
    return mean, variance


def candle_return(candle: Candle) -> Fraction:
    """Return close/open - 1 for a validated candle."""
    opening, closing = candle.open_usd.as_tuple(), candle.close_usd.as_tuple()
    # Cancel the common decimal power before expanding either price to integers.
    common_exponent = min(opening.exponent, closing.exponent)
    numerator = Decimal((closing.sign, closing.digits, closing.exponent - common_exponent))
    denominator = Decimal((opening.sign, opening.digits, opening.exponent - common_exponent))
    return exact_fraction(numerator) / exact_fraction(denominator) - 1


def _cost_assumptions(request: RiskRequest, pool_fee_bps: Decimal | None) -> CostAssumptions:
    if request.fee_bps_override is not None:
        fee_bps, fee_source = request.fee_bps_override, "override"
    elif pool_fee_bps is not None:
        fee_bps, fee_source = pool_fee_bps, "pool"
    else:
        fee_bps, fee_source = _DEFAULT_FEE_BPS, "assumed"
    if not isinstance(fee_bps, Decimal) or not fee_bps.is_finite() or fee_bps < 0:
        raise TailGuardDataError("UPSTREAM_BAD_DATA", "Pool fee must be finite and nonnegative.")
    _check_decimal_expansion(fee_bps)
    return CostAssumptions(
        depth_basis="live_reserve",
        depth_fraction=float(_DEPTH_FRACTION),
        max_depth_fraction=float(_DEPTH_CAP),
        max_volume_fraction=float(_VOLUME_CAP),
        fractional_kelly=float(_KELLY_FRACTION),
        portfolio_cap=float(_PORTFOLIO_CAP),
        fee_bps=fee_bps,
        fee_source=fee_source,
        spread_bps=request.spread_bps,
        spread_source="user" if "spread_bps" in request.model_fields_set else "default",
    )


def _finite_metric(value: Fraction | None) -> float | None:
    if value is None:
        return None
    try:
        numeric = float(value)
    except OverflowError:
        raise TailGuardDataError("UPSTREAM_BAD_DATA", "Risk statistics exceed the finite output range.") from None
    if not isfinite(numeric):
        raise TailGuardDataError("UPSTREAM_BAD_DATA", "Risk statistics exceed the finite output range.")
    return numeric


def _validate_request(request: RiskRequest, snapshot: PoolSnapshot) -> None:
    amount = request.proposed_usd
    equity = request.capital_usd
    spread = request.spread_bps
    override = request.fee_bps_override
    if (
        any(not isinstance(x, Decimal) or not x.is_finite() for x in (amount, equity, spread))
        or not 0 < amount <= equity <= _MAX_EQUITY_USD
        or not 0 <= spread <= 1000
        or (
            override is not None
            and (not isinstance(override, Decimal) or not override.is_finite() or not 0 <= override <= 1000)
        )
    ):
        raise TailGuardDataError("VALIDATION_ERROR", "Invalid order, capital, fee override, or spread.")
    try:
        for number in (amount, equity, spread, override):
            if number is not None:
                _check_decimal_expansion(number)
    except OverflowError:
        raise TailGuardDataError("VALIDATION_ERROR", "Risk request exceeds the supported calculation range.") from None
    if request.pool_address != snapshot.pool_address:
        raise TailGuardDataError("POOL_NOT_FOUND", "The supplied snapshot is for a different pool.")
    if (
        request.selected_mint != snapshot.selected_mint
        or request.selected_mint not in (snapshot.base.mint, snapshot.quote.mint)
    ):
        raise TailGuardDataError("MINT_MISMATCH", "The supplied snapshot is for a different token side.")


def _quote(
    request: RiskRequest, snapshot: PoolSnapshot, candles: Iterable[Candle], as_of_utc: datetime
) -> RiskResult:
    future_snapshot = snapshot.source.fetched_at_utc > as_of_utc
    stale_at_input = snapshot.source.stale or snapshot.is_stale
    snapshot = snapshot.with_evaluated_age(as_of_utc, mark_stale=future_snapshot or stale_at_input)
    stale = future_snapshot or stale_at_input or snapshot.is_stale
    flags = list(snapshot.data_flags)
    if stale and "STALE_DATA" not in flags:
        flags.append("STALE_DATA")

    # A future snapshot may identify the requested pool but cannot provide
    # liquidity, volume, or fee inputs at the requested evaluation time.
    reserve = _finite_positive(snapshot.reserve_usd) if not future_snapshot else None
    volume = _finite_positive(snapshot.volume_24h_usd) if not future_snapshot else None
    depth = liquidity_depth_usd(reserve) if reserve is not None else None
    if depth == 0:
        depth = None
    reported_fee = snapshot.fee_bps if not future_snapshot and snapshot.fee_source == "pool" else None
    assumptions = _cost_assumptions(request, reported_fee)

    impact = None
    if depth is not None:
        if request.proposed_usd > depth:
            if "OUTSIDE_IMPACT_DOMAIN" not in flags:
                flags.append("OUTSIDE_IMPACT_DOMAIN")
        else:
            impact = fraction_to_decimal(int(_BPS) * exact_fraction(request.proposed_usd) / exact_fraction(depth))

    equity = request.capital_usd
    limits = _hard_limits(equity, depth, volume)
    amount = recommendation = _ZERO
    kelly_at_recommendation = Fraction()
    mean = variance = net_at_recommendation = None
    binding: list[str] = []
    status: RiskStatus
    if stale:
        status = "STALE_DATA"
    elif depth is None:
        status = "NO_LIQUIDITY"
    elif volume is None:
        status = "NO_VOLUME"
    else:
        stats = _sample_statistics(candles, as_of_utc.date())
        if stats is None:
            status = "INSUFFICIENT_HISTORY"
        else:
            mean, variance = stats
            fixed_cost = _fixed_cost_rate(assumptions.fee_bps, assumptions.spread_bps)
            if variance <= _EXACT_VARIANCE_FLOOR:
                status = "ZERO_VARIANCE"
            elif mean <= fixed_cost:
                status = "NON_POSITIVE_EDGE"
            else:
                status = "OK"
                amount, limits, binding = _solve_fractional_kelly(
                    equity, depth, volume, mean, variance, assumptions.fee_bps, assumptions.spread_bps
                )
                recommendation = min(request.proposed_usd, amount)
                net = mean - _round_trip_cost_exact(
                    recommendation, depth, assumptions.fee_bps, assumptions.spread_bps
                )
                if recommendation > 0:
                    net_at_recommendation = net
                kelly_at_recommendation = min(
                    _EXACT_PORTFOLIO_CAP, _EXACT_KELLY_FRACTION * max(0, net) / variance
                )

    mean_metric = _finite_metric(mean)
    return RiskResult(
        status=status,
        proposed_usd=request.proposed_usd,
        safe_max_usd=amount,
        recommended_usd=recommendation,
        depth_proxy_usd=depth,
        proposed_impact_bps=impact,
        expected_gross_return=mean_metric,
        expected_net_return_at_recommended=_finite_metric(net_at_recommendation),
        kelly_fraction_at_recommended=float(kelly_at_recommendation),
        sample_mean=mean_metric,
        sample_variance=_finite_metric(variance),
        hard_limits_usd=limits,
        binding_limits=binding,
        data_flags=flags,
        assumptions=assumptions,
        source=snapshot.source,
    )


def quote_risk(
    request: RiskRequest,
    snapshot: PoolSnapshot,
    candles: Iterable[Candle],
    *,
    as_of_utc: datetime,
) -> RiskResult:
    """Size a proposed order from a pool snapshot and completed day bars."""
    _validate_request(request, snapshot)
    try:
        as_of = ensure_utc_datetime(as_of_utc)
    except (ValueError, OverflowError):
        raise TailGuardDataError("VALIDATION_ERROR", "Risk evaluation requires an aware UTC time.") from None
    try:
        return _quote(request, snapshot, candles, as_of)
    except (DecimalException, OverflowError):
        raise TailGuardDataError("UPSTREAM_BAD_DATA", "Risk inputs exceed the finite calculation range.") from None
