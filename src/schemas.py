"""Normalized Pydantic v2 data schemas aligned with .collab/SPEC.md §2.3 & §4.1."""

from __future__ import annotations

import math
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
     AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    model_validator,
)

from src.data.validators import (
    ensure_utc_datetime,
    format_decimal_plain,
    format_utc_iso_z,
    parse_finite_decimal,
    validate_solana_address,
)

DataMode = Literal["live", "fixture"]
ScanView = Literal["top", "new", "search", "mint"]
TokenSide = Literal["base", "quote"]

ErrorCode = Literal[
    "VALIDATION_ERROR",
    "POOL_NOT_FOUND",
    "MINT_MISMATCH",
    "INSUFFICIENT_HISTORY",
    "UPSTREAM_NOT_CONFIGURED",
    "UPSTREAM_AUTH",
    "UPSTREAM_PLAN",
    "UPSTREAM_RATE_LIMIT",
    "UPSTREAM_UNAVAILABLE",
    "UPSTREAM_BAD_DATA",
    "INTERNAL_ERROR",
]

MAX_RISK_SNAPSHOT_AGE_S: float = 120.0


def _validate_finite_float(value: float) -> float:
    if isinstance(value, bool) or not math.isfinite(value):
        raise ValueError("Float value must be finite (NaN/Infinity forbidden).")
    return float(value)


DecimalStr = Annotated[
    Decimal,
    BeforeValidator(lambda v: parse_finite_decimal(v, "decimal")),
    PlainSerializer(format_decimal_plain, return_type=str, when_used="json"),
]

UtcDatetime = Annotated[
    datetime,
    BeforeValidator(ensure_utc_datetime),
    PlainSerializer(format_utc_iso_z, return_type=str, when_used="json"),
]

FiniteFloat = Annotated[
    float,
    AfterValidator(_validate_finite_float),
]

SolanaAddress = Annotated[
    str,
    AfterValidator(lambda v: validate_solana_address(v, "solana_address")),
]


class SourceMeta(BaseModel):
    """Provenance, freshness, and CoinGecko attribution metadata."""

    model_config = ConfigDict(extra="forbid")

    provider: Literal["coingecko"] = "coingecko"
    mode: DataMode
    fetched_at_utc: UtcDatetime
    stale: bool = False
    snapshot_age_s: FiniteFloat = Field(default=0.0, ge=0.0)
    attribution: Literal["Data by Coingecko API"] = "Data by Coingecko API"

    @property
    def is_stale(self) -> bool:
        """True when explicitly stale or older than the 120s risk cutoff."""
        return self.stale or self.snapshot_age_s > MAX_RISK_SNAPSHOT_AGE_S


class TokenRef(BaseModel):
    """Solana SPL token reference identified strictly by base58 mint address."""

    model_config = ConfigDict(extra="forbid")

    mint: SolanaAddress
    symbol: str | None = None
    name: str | None = None


class PoolSnapshot(BaseModel):
    """Normalized Solana liquidity pool snapshot."""

    model_config = ConfigDict(extra="forbid")

    pool_address: SolanaAddress
    dex_id: str | None = None
    base: TokenRef
    quote: TokenRef
    selected_mint: SolanaAddress
    price_usd: DecimalStr = Field(gt=Decimal("0"))
    volume_24h_usd: DecimalStr = Field(ge=Decimal("0"))
    reserve_usd: DecimalStr | None = Field(default=None, gt=Decimal("0"))
    fee_bps: DecimalStr | None = Field(default=None, ge=Decimal("0"))
    fee_source: Literal["pool", "assumed"]
    dispersion_bps: DecimalStr | None = Field(default=None, ge=Decimal("0"))
    dispersion_pool_count: int = Field(default=0, ge=0)
    data_flags: list[str] = Field(default_factory=list)
    source: SourceMeta

    @model_validator(mode="after")
    def _validate_selected_mint_belongs_to_pool(self) -> PoolSnapshot:
        if self.selected_mint not in (self.base.mint, self.quote.mint):
            raise ValueError("selected_mint must equal base.mint or quote.mint.")
        return self

    @property
    def snapshot_age_s(self) -> float:
        """Age of this snapshot in seconds at retrieval time."""
        return self.source.snapshot_age_s

    @property
    def is_stale(self) -> bool:
        """Hard freshness flag for risk gating: True when snapshot_age_s > 120s."""
        return self.source.snapshot_age_s > MAX_RISK_SNAPSHOT_AGE_S or "STALE_DATA" in self.data_flags

    @property
    def selected_side(self) -> TokenSide:
        """Return 'base' or 'quote' matching selected_mint."""
        return "base" if self.selected_mint == self.base.mint else "quote"

    def with_evaluated_age(self, now_utc: datetime, *, mark_stale: bool = False) -> PoolSnapshot:
        """Return a copy with recomputed snapshot_age_s and >120s STALE_DATA protection."""
        utc_now = ensure_utc_datetime(now_utc)
        age_s = max(0.0, (utc_now - self.source.fetched_at_utc).total_seconds())
        exceeded_risk_age = age_s > MAX_RISK_SNAPSHOT_AGE_S
        flags = list(self.data_flags)
        if exceeded_risk_age and "STALE_DATA" not in flags:
            flags.append("STALE_DATA")
        updated_source = self.source.model_copy(
            update={
                "snapshot_age_s": age_s,
                "stale": bool(self.source.stale or mark_stale or exceeded_risk_age),
            }
        )
        return self.model_copy(update={"source": updated_source, "data_flags": flags})


class Candle(BaseModel):
    """Completed daily UTC OHLCV bar."""

    model_config = ConfigDict(extra="forbid")

    day_utc: date
    open_usd: DecimalStr = Field(gt=Decimal("0"))
    high_usd: DecimalStr = Field(gt=Decimal("0"))
    low_usd: DecimalStr = Field(gt=Decimal("0"))
    close_usd: DecimalStr = Field(gt=Decimal("0"))
    volume_usd: DecimalStr = Field(ge=Decimal("0"))

    @model_validator(mode="after")
    def _validate_ohlc_bounds(self) -> Candle:
        low_oc = min(self.open_usd, self.close_usd)
        high_oc = max(self.open_usd, self.close_usd)
        if self.low_usd > low_oc or high_oc > self.high_usd:
            raise ValueError("Candle violates low <= min(open, close) <= max(open, close) <= high.")
        return self


class CostAssumptions(BaseModel):
    """Versioned cost & depth assumptions per SPEC §2.3."""

    model_config = ConfigDict(extra="forbid")

    model_version: Literal["depth_proxy_v1"] = "depth_proxy_v1"
    depth_basis: Literal["live_reserve", "historical_volume"]
    depth_fraction: FiniteFloat = 0.10
    max_depth_fraction: FiniteFloat = 0.02
    max_volume_fraction: FiniteFloat = 0.01
    fractional_kelly: FiniteFloat = 0.25
    portfolio_cap: FiniteFloat = 0.10
    hwm_trigger: FiniteFloat = 0.15
    cooldown_days: int = 5
    fee_bps: DecimalStr
    fee_source: Literal["pool", "assumed", "override", "backtest_assumption"]
    spread_bps: DecimalStr
    spread_source: Literal["default", "user"]


class HardLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    equity: DecimalStr
    portfolio: DecimalStr
    depth: DecimalStr
    volume: DecimalStr
    kelly: DecimalStr


class RiskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pool_address: SolanaAddress
    selected_mint: SolanaAddress
    capital_usd: DecimalStr = Field(gt=Decimal("0"), le=Decimal("1000000000"))
    proposed_usd: DecimalStr = Field(gt=Decimal("0"), le=Decimal("1000000000"))
    spread_bps: DecimalStr = Field(default=Decimal("50"), ge=Decimal("0"), le=Decimal("1000"))
    fee_bps_override: DecimalStr | None = Field(default=None, ge=Decimal("0"), le=Decimal("1000"))


class RiskResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal[
        "OK",
        "NO_LIQUIDITY",
        "NO_VOLUME",
        "INSUFFICIENT_HISTORY",
        "ZERO_VARIANCE",
        "NON_POSITIVE_EDGE",
        "STALE_DATA",
    ]
    proposed_usd: DecimalStr
    safe_max_usd: DecimalStr
    recommended_usd: DecimalStr
    depth_proxy_usd: DecimalStr | None
    proposed_impact_bps: DecimalStr | None
    expected_gross_return: FiniteFloat | None
    expected_net_return_at_recommended: FiniteFloat | None
    kelly_fraction_at_recommended: FiniteFloat
    sample_mean: FiniteFloat | None
    sample_variance: FiniteFloat | None
    hard_limits_usd: HardLimits
    binding_limits: list[str]
    data_flags: list[str]
    assumptions: CostAssumptions
    source: SourceMeta


class BacktestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pool_address: SolanaAddress
    selected_mint: SolanaAddress
    start_date: date
    end_date: date
    initial_capital_usd: DecimalStr = Field(gt=Decimal("0"), le=Decimal("1000000000"))
    train_bars: int = Field(default=60, ge=30, le=180)
    test_bars: int = Field(default=20, ge=5, le=60)
    spread_bps: DecimalStr = Field(default=Decimal("50"), ge=Decimal("0"), le=Decimal("1000"))
    fee_bps: DecimalStr = Field(default=Decimal("30"), ge=Decimal("0"), le=Decimal("1000"))


class EquityPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    day_utc: date
    baseline_equity_usd: DecimalStr
    guard_equity_usd: DecimalStr
    guard_state: Literal["ACTIVE", "COOLDOWN", "BANKRUPT"]
    guard_position_usd: DecimalStr
    baseline_position_usd: DecimalStr
    guard_planned_position_usd: DecimalStr
    baseline_planned_position_usd: DecimalStr
    excess_daily_return: FiniteFloat
    excess_total_return: FiniteFloat
    baseline_depth_usd: DecimalStr | None
    baseline_at_or_above_depth_threshold: bool
    signal_asof_day: date | None
    train_start_day: date | None
    train_end_day: date | None
    fold_id: int | None
    skip_reason: str | None


class StrategyMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid")

    final_equity_usd: DecimalStr
    total_return: FiniteFloat
    sharpe: FiniteFloat | None
    max_drawdown: FiniteFloat


class BacktestMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid")

    baseline: StrategyMetrics
    guard: StrategyMetrics
    excess_return: FiniteFloat


class BaselineDepthCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")

    executed_notional_usd: DecimalStr = Field(ge=0)
    available_depth_usd: DecimalStr = Field(ge=0)
    threshold_met: bool


class FoldSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fold_id: int
    train_start: date | None
    train_end: date | None
    test_start: date
    test_end: date
    n_test_days: int
    baseline_close_equity_usd: DecimalStr
    guard_close_equity_usd: DecimalStr
    baseline_return: FiniteFloat
    guard_return: FiniteFloat
    excess_return: FiniteFloat
    baseline_depth_check: BaselineDepthCheck


class BacktestCounts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    baseline_executed: int = Field(ge=0)
    guard_executed: int = Field(ge=0)
    no_candle_days: int = Field(ge=0)
    zero_volume_days: int = Field(ge=0)
    cooldown_days: int = Field(ge=0)
    baseline_extrapolated: int = Field(ge=0)


class BacktestResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    points: list[EquityPoint]
    metrics: BacktestMetrics
    folds: list[FoldSummary]
    counts: BacktestCounts
    baseline_depth_check: BaselineDepthCheck
    assumptions: CostAssumptions
    warnings: list[str]
    source: SourceMeta


class ErrorDetail(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: ErrorCode
    message: str
    retry_after_s: int | None = None


class ErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    error: ErrorDetail


class PoolScanResult(BaseModel):
    """Normalized result for /api/pools views (top, new, search, mint)."""

    model_config = ConfigDict(extra="forbid")

    items: list[PoolSnapshot]
    page: int = Field(ge=1, le=10)
    view: ScanView
    skipped_invalid_rows: int = Field(default=0, ge=0)
    source: SourceMeta

    def with_evaluated_age(self, now_utc: datetime, *, mark_stale: bool = False) -> PoolScanResult:
        utc_now = ensure_utc_datetime(now_utc)
        age_s = max(0.0, (utc_now - self.source.fetched_at_utc).total_seconds())
        exceeded_risk_age = age_s > MAX_RISK_SNAPSHOT_AGE_S
        updated_items = [
            item.with_evaluated_age(utc_now, mark_stale=mark_stale) for item in self.items
        ]
        updated_source = self.source.model_copy(
            update={
                "snapshot_age_s": age_s,
                "stale": bool(self.source.stale or mark_stale or exceeded_risk_age),
            }
        )
        return self.model_copy(update={"items": updated_items, "source": updated_source})


class PoolDetailResult(BaseModel):
    """Normalized result for /api/pools/{pool_address}."""

    model_config = ConfigDict(extra="forbid")

    pool: PoolSnapshot
    source: SourceMeta

    def with_evaluated_age(
        self, now_utc: datetime, *, mark_stale: bool = False
    ) -> PoolDetailResult:
        updated_pool = self.pool.with_evaluated_age(now_utc, mark_stale=mark_stale)
        return self.model_copy(update={"pool": updated_pool, "source": updated_pool.source})


class OhlcvSeriesResult(BaseModel):
    """Normalized completed daily OHLCV series for a pool and selected token side."""

    model_config = ConfigDict(extra="forbid")

    pool_address: SolanaAddress
    selected_mint: SolanaAddress
    token_side: TokenSide
    candles: list[Candle]
    source: SourceMeta

    def with_evaluated_age(
        self, now_utc: datetime, *, mark_stale: bool = False
    ) -> OhlcvSeriesResult:
        utc_now = ensure_utc_datetime(now_utc)
        age_s = max(0.0, (utc_now - self.source.fetched_at_utc).total_seconds())
        updated_source = self.source.model_copy(
            update={
                "snapshot_age_s": age_s,
                "stale": bool(self.source.stale or mark_stale),
            }
        )
        return self.model_copy(update={"source": updated_source})


class NetworksResult(BaseModel):
    """Normalized /onchain/networks verification result."""

    model_config = ConfigDict(extra="forbid")

    network_ids: list[str]
    solana_supported: bool
    source: SourceMeta


class HealthStatus(BaseModel):
    """Health check payload per SPEC §4.1 (never triggers upstream requests or exposes keys)."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["ok", "degraded"]
    mode: DataMode
    key_configured: bool
    provider_reachable: bool | None = None
