"""Offline acceptance tests for liquidity impact and Fractional Kelly sizing."""

import json
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from src.data.errors import TailGuardDataError
from src.risk import quote_risk, round_trip_cost_rate, solve_fractional_kelly
from src.schemas import Candle, PoolSnapshot, RiskRequest, SourceMeta, TokenRef

_AS_OF = datetime(2026, 12, 2, 23, 30, tzinfo=UTC)
_POOL = "A" * 32
_BASE = "B" * 32
_QUOTE = "C" * 32


def _snapshot(
    *,
    reserve: str | None = "100000",
    volume: str = "500000",
    fee_bps: str | None = None,
    fetched_at: datetime = _AS_OF,
) -> PoolSnapshot:
    return PoolSnapshot(
        pool_address=_POOL,
        base=TokenRef(mint=_BASE),
        quote=TokenRef(mint=_QUOTE),
        selected_mint=_BASE,
        price_usd="100",
        volume_24h_usd=volume,
        reserve_usd=reserve,
        fee_bps=fee_bps,
        fee_source="pool" if fee_bps is not None else "assumed",
        source=SourceMeta(mode="fixture", fetched_at_utc=fetched_at),
    )


def _request(*, proposed: str = "100", capital: str = "10000", **kwargs) -> RiskRequest:
    return RiskRequest(
        pool_address=_POOL,
        selected_mint=_BASE,
        capital_usd=capital,
        proposed_usd=proposed,
        **kwargs,
    )


def _candle(day: date, gross_return: str, volume: str = "5000") -> Candle:
    opened = Decimal(100)
    closed = opened * (1 + Decimal(gross_return))
    return Candle(
        day_utc=day,
        open_usd=opened,
        high_usd=max(opened, closed),
        low_usd=min(opened, closed),
        close_usd=closed,
        volume_usd=volume,
    )


def _history(
    low: str = "0.15", high: str = "0.25", count: int = 60, gap: int = 0
) -> list[Candle]:
    return [
        _candle(
            _AS_OF.date() - timedelta(days=index + 1 + (gap if index == count - 1 else 0)),
            low if index % 2 == 0 else high,
        )
        for index in range(count)
    ]


@pytest.mark.parametrize("reserve", [None, Decimal("0"), Decimal("-1"), Decimal("NaN")])
def test_negative_or_missing_reserve(reserve: Decimal | None) -> None:
    snapshot = _snapshot().model_copy(update={"reserve_usd": reserve})
    result = quote_risk(_request(), snapshot, _history(), as_of_utc=_AS_OF)
    assert result.status == "NO_LIQUIDITY"
    assert result.depth_proxy_usd is None
    assert result.proposed_impact_bps is None
    assert result.safe_max_usd == result.recommended_usd == result.hard_limits_usd.depth == 0


@pytest.mark.parametrize("volume", [None, Decimal("0"), Decimal("Infinity"), Decimal("-1")])
def test_zero_volume_blocks_position(volume: Decimal | None) -> None:
    snapshot = _snapshot().model_copy(update={"volume_24h_usd": volume})
    result = quote_risk(_request(), snapshot, _history(), as_of_utc=_AS_OF)
    assert result.status == "NO_VOLUME"
    assert result.safe_max_usd == result.recommended_usd == result.hard_limits_usd.volume == 0


@pytest.mark.parametrize(
    ("pool_fee", "override", "expected", "source"),
    [(None, None, 30, "assumed"), ("42", None, 42, "pool"), ("0", None, 0, "pool"), ("42", "0", 0, "override")],
)
def test_pool_fee_fallback_override(pool_fee, override, expected, source) -> None:
    request = _request() if override is None else _request(fee_bps_override=override)
    result = quote_risk(request, _snapshot(fee_bps=pool_fee), _history(), as_of_utc=_AS_OF)
    assert result.assumptions.fee_bps == expected
    assert result.assumptions.fee_source == source
    assert result.assumptions.spread_bps == 50
    assert result.assumptions.spread_source == "default"


def test_data_layer_prefilled_fee_stays_assumed() -> None:
    snapshot = _snapshot().model_copy(
        update={"fee_bps": Decimal("30"), "data_flags": ["ASSUMED_POOL_FEE"]}
    )
    result = quote_risk(_request(), snapshot, _history(), as_of_utc=_AS_OF)
    assert result.assumptions.fee_bps == 30
    assert result.assumptions.fee_source == "assumed"
    assert "ASSUMED_POOL_FEE" in result.data_flags


def test_impact_cost_and_risk_result_contract() -> None:
    result = quote_risk(_request(spread_bps="50"), _snapshot(), _history(), as_of_utc=_AS_OF)
    assert result.status == "OK"
    assert result.depth_proxy_usd == Decimal("10000")
    assert result.proposed_impact_bps == Decimal("100")
    assert round_trip_cost_rate(Decimal(100), Decimal(10000), Decimal(30), Decimal(50)) == Decimal("0.031")
    assert result.expected_gross_return == result.sample_mean == pytest.approx(0.2)
    assert result.sample_variance == pytest.approx(60 * 0.05**2 / 59)
    assert result.expected_net_return_at_recommended == pytest.approx(0.169)
    assert result.kelly_fraction_at_recommended == pytest.approx(0.1)
    assert result.assumptions.spread_source == "user"
    assert result.source.attribution == "Data by Coingecko API"
    assert result.recommended_usd == 100
    assert result.safe_max_usd == 200
    assert result.binding_limits == ["depth"]
    payload = json.loads(result.model_dump_json())
    assert payload["safe_max_usd"] == "200"
    assert payload["expected_net_return_at_recommended"] == pytest.approx(0.169)


def test_zero_variance_blocks_kelly_before_negative_edge() -> None:
    result = quote_risk(_request(), _snapshot(), _history("0", "0"), as_of_utc=_AS_OF)
    assert result.status == "ZERO_VARIANCE"
    assert result.sample_variance == 0
    assert result.safe_max_usd == result.recommended_usd == 0
    assert result.expected_net_return_at_recommended is None
    assert result.kelly_fraction_at_recommended == 0


def test_non_positive_edge_blocks_kelly_at_exact_break_even() -> None:
    result = quote_risk(_request(), _snapshot(), _history("0.001", "0.021"), as_of_utc=_AS_OF)
    assert result.status == "NON_POSITIVE_EDGE"
    assert result.sample_mean == pytest.approx(0.011)
    assert result.sample_variance > 0
    assert result.safe_max_usd == result.recommended_usd == 0


def test_kelly_root_and_hard_caps() -> None:
    equity = depth = Decimal(1000)
    variance = Decimal("0.01")
    mean = Decimal("0.0204")
    safe, limits = solve_fractional_kelly(
        equity_usd=equity, depth_usd=depth, volume_usd=Decimal(10000),
        mean_return=mean, sample_variance=variance, fee_bps=Decimal(0), spread_bps=Decimal(0),
    )
    assert safe == limits.kelly == Decimal("10.00")
    assert (limits.equity, limits.portfolio, limits.depth, limits.volume) == (1000, 100, 20, 100)
    for candidate, feasible in ((safe, True), (safe + Decimal("0.01"), False)):
        rhs = min(Decimal("0.1"), Decimal("0.25") * (mean - 2 * candidate / depth) / variance)
        assert (candidate / equity <= rhs) is feasible
    assert all(safe <= cap for cap in limits.model_dump().values())


def test_kelly_root_just_below_a_cent_remains_infeasible() -> None:
    safe, limits = solve_fractional_kelly(
        equity_usd=Decimal(1000),
        depth_usd=Decimal(1000),
        volume_usd=Decimal(10000),
        mean_return=Decimal("0.0203" + "9" * 67),
        sample_variance=Decimal("0.01"),
        fee_bps=Decimal(0),
        spread_bps=Decimal(0),
    )
    assert safe == Decimal("9.99")
    assert safe <= limits.kelly < Decimal("10")


def test_exact_candle_statistics_are_used_before_rounding_the_kelly_root() -> None:
    # Balanced returns about .020001416 with half-width .0059 have a sample
    # variance of .0000354. That mean would put the Kelly root exactly at $10.
    # The input closes lower both returns by the same amount below display precision.
    low = Decimal("1.014101415" + "9" * 70)
    high = Decimal("1.025901415" + "9" * 70)
    candles = [
        Candle(
            day_utc=_AS_OF.date() - timedelta(days=index + 1),
            open_usd=Decimal(1),
            high_usd=close,
            low_usd=Decimal(1),
            close_usd=close,
            volume_usd=Decimal(5000),
        )
        for index, close in enumerate([low, high] * 30)
    ]
    result = quote_risk(
        _request(capital="1000", fee_bps_override="0", spread_bps="0"),
        _snapshot(reserve="10000"),
        candles,
        as_of_utc=_AS_OF,
    )
    assert result.sample_mean == pytest.approx(0.020001416)
    assert result.sample_variance == pytest.approx(0.0000354)
    assert result.binding_limits == ["kelly"]
    assert result.safe_max_usd == Decimal("9.99")


@pytest.mark.parametrize(
    ("reserve", "volume", "cap"),
    [
        ("100000", "0." + "9" * 70, "volume"),
        ("4." + "9" * 70, "500000", "depth"),
    ],
)
def test_exact_hard_cap_just_below_one_cent_never_rounds_up(reserve, volume, cap) -> None:
    result = quote_risk(_request(), _snapshot(reserve=reserve, volume=volume), _history(), as_of_utc=_AS_OF)
    assert result.status == "OK"
    assert result.binding_limits == [cap]
    assert Decimal(0) < getattr(result.hard_limits_usd, cap) < Decimal("0.01")
    assert result.safe_max_usd == result.recommended_usd == 0


def test_rounding_down_at_subcent_and_fractional_hard_caps() -> None:
    base = _request()
    history = _history()
    subcent = quote_risk(base, _snapshot(reserve="4.999"), history, as_of_utc=_AS_OF)
    capped = quote_risk(base, _snapshot(volume="617.9"), history, as_of_utc=_AS_OF)
    assert subcent.status == "OK"
    assert Decimal("0") < subcent.hard_limits_usd.depth < Decimal("0.01")
    assert subcent.recommended_usd == 0
    assert subcent.expected_net_return_at_recommended is None
    assert capped.hard_limits_usd.volume == Decimal("6.179")
    assert capped.safe_max_usd == Decimal("6.17")
    assert capped.binding_limits == ["volume"]


def test_position_monotonicity_when_kelly_binds() -> None:
    snapshot = _snapshot()
    history = _history("0.015", "0.045")
    base = quote_risk(_request(), snapshot, history, as_of_utc=_AS_OF)
    higher_fee = quote_risk(_request(fee_bps_override="60"), snapshot, history, as_of_utc=_AS_OF)
    higher_spread = quote_risk(_request(spread_bps="100"), snapshot, history, as_of_utc=_AS_OF)
    lower_depth = quote_risk(_request(), _snapshot(reserve="50000"), history, as_of_utc=_AS_OF)
    assert base.binding_limits == ["kelly"]
    for stressed in (higher_fee, higher_spread, lower_depth):
        assert 0 < stressed.safe_max_usd < base.safe_max_usd


def test_proposed_exceeds_depth_and_equals_depth_boundary() -> None:
    snapshot = _snapshot(reserve="1000")
    at_boundary = quote_risk(_request(proposed="100"), snapshot, _history(), as_of_utc=_AS_OF)
    outside = quote_risk(_request(proposed="100.01"), snapshot, _history(), as_of_utc=_AS_OF)
    assert at_boundary.proposed_impact_bps == 10000
    assert "OUTSIDE_IMPACT_DOMAIN" not in at_boundary.data_flags
    assert outside.proposed_impact_bps is None
    assert outside.data_flags.count("OUTSIDE_IMPACT_DOMAIN") == 1
    assert outside.safe_max_usd == outside.recommended_usd == 2


def test_utc_today_future_duplicates_and_zero_volume_are_not_samples() -> None:
    history = _history(count=59)
    extra = [
        history[0],
        _candle(_AS_OF.date() - timedelta(days=60), "0.9", "0"),
        _candle(_AS_OF.date(), "9"),
        _candle(_AS_OF.date() + timedelta(days=1), "9"),
    ]
    local_time = _AS_OF.astimezone(timezone(timedelta(hours=8)))
    snapshot = _snapshot()
    insufficient = quote_risk(_request(), snapshot, history + extra, as_of_utc=local_time)
    assert insufficient.status == "INSUFFICIENT_HISTORY"
    assert insufficient.sample_mean is None
    last = _candle(_AS_OF.date() - timedelta(days=61), "0.25")
    expected = quote_risk(_request(), snapshot, history + [last], as_of_utc=_AS_OF)
    actual = quote_risk(_request(), snapshot, reversed(history + extra + [last]), as_of_utc=local_time)
    assert actual == expected
    assert actual.sample_mean == pytest.approx(0.2)


def test_history_span_accepts_90_days_and_declines_91() -> None:
    request = _request()
    snapshot = _snapshot()
    exactly_90 = quote_risk(request, snapshot, _history(gap=31), as_of_utc=_AS_OF)
    over_90 = quote_risk(request, snapshot, _history(gap=32), as_of_utc=_AS_OF)
    assert exactly_90.status == "OK"
    assert over_90.status == "INSUFFICIENT_HISTORY"


def test_stale_and_future_snapshots_fail_closed_in_status_order() -> None:
    fresh = _snapshot(fetched_at=_AS_OF - timedelta(seconds=120))
    stale = _snapshot(reserve=None, volume="0", fetched_at=_AS_OF - timedelta(seconds=120, microseconds=1))
    future = _snapshot(fee_bps="95", fetched_at=_AS_OF + timedelta(microseconds=1))
    assert quote_risk(_request(), fresh, _history(), as_of_utc=_AS_OF).status == "OK"
    for blocked in (stale, future):
        result = quote_risk(_request(), blocked, (), as_of_utc=_AS_OF)
        assert result.status == "STALE_DATA"
        assert result.safe_max_usd == result.recommended_usd == 0
        assert result.source.stale
        assert "STALE_DATA" in result.data_flags
        assert result.depth_proxy_usd is None
        assert result.assumptions.fee_source == "assumed"
    invalid = _snapshot(reserve=None, volume="0")
    assert quote_risk(_request(), invalid, (), as_of_utc=_AS_OF).status == "NO_LIQUIDITY"


def test_stale_cache_fallback_under_120_seconds_is_scan_only() -> None:
    snapshot = _snapshot(fetched_at=_AS_OF - timedelta(seconds=45))
    request, history = _request(), _history()
    fresh_result = quote_risk(request, snapshot, history, as_of_utc=_AS_OF)
    fallback = snapshot.model_copy(update={"source": snapshot.source.model_copy(update={"stale": True})})
    fallback_result = quote_risk(request, fallback, history, as_of_utc=_AS_OF)
    assert fresh_result.status == "OK"
    assert fresh_result.recommended_usd > 0
    assert fallback_result.status == "STALE_DATA"
    assert fallback_result.source.stale
    assert fallback_result.source.snapshot_age_s == 45
    assert fallback_result.safe_max_usd == fallback_result.recommended_usd == 0
    assert "STALE_DATA" in fallback_result.data_flags


@pytest.mark.parametrize(
    ("kind", "code"),
    [("capital", "VALIDATION_ERROR"), ("pool", "POOL_NOT_FOUND"), ("mint", "MINT_MISMATCH"), ("clock", "VALIDATION_ERROR")],
)
def test_invalid_request_rejected_before_sizing(kind: str, code: str) -> None:
    request = _request()
    as_of = _AS_OF
    if kind == "capital":
        request = _request(proposed="101", capital="100")
    elif kind == "pool":
        request = request.model_copy(update={"pool_address": "D" * 32})
    elif kind == "mint":
        request = request.model_copy(update={"selected_mint": _QUOTE})
    else:
        as_of = as_of.replace(tzinfo=None)
    with pytest.raises(TailGuardDataError) as exc_info:
        quote_risk(request, _snapshot(), _history(), as_of_utc=as_of)
    assert exc_info.value.code == code


def test_extreme_history_cannot_serialize_infinite_metrics() -> None:
    extreme = _history("0.15", "1e400")
    with pytest.raises(TailGuardDataError, match="finite output range") as exc_info:
        quote_risk(_request(), _snapshot(), extreme, as_of_utc=_AS_OF)
    assert exc_info.value.code == "UPSTREAM_BAD_DATA"


def test_compact_huge_reserve_exponent_is_rejected_before_expansion() -> None:
    with pytest.raises(TailGuardDataError) as exc_info:
        quote_risk(_request(), _snapshot(reserve="1e100000000"), _history(), as_of_utc=_AS_OF)
    assert exc_info.value.code == "UPSTREAM_BAD_DATA"
