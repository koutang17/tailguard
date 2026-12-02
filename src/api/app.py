"""FastAPI application factory, DI/lifespan, strict JSON, and 5 TailGuard API routes."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Receive, Scope, Send

from src.backtest import run_walk_forward
from src.config import DataSettings
from src.data.client import CoinGeckoAnalystClient
from src.data.errors import DEFAULT_HTTP_STATUS_BY_CODE, TailGuardDataError
from src.risk import quote_risk
from src.schemas import (
    BacktestRequest,
    BacktestResult,
    ErrorCode,
    ErrorDetail,
    ErrorResponse,
    HealthStatus,
    OhlcvSeriesResult,
    PoolDetailResult,
    PoolScanResult,
    RiskRequest,
    RiskResult,
    ScanView,
)

_SAFE_VALIDATION_MSG = "Request validation failed. Check path, query, or JSON body parameters."
_SAFE_INTERNAL_MSG = "An unexpected internal server error occurred."
_SAFE_NOT_FOUND_MSG = "Requested resource was not found."
_SAFE_HTTP_MSG = "Request could not be processed."
_WEB_DIR = Path(__file__).resolve().parent.parent / "web"

_SAFE_MESSAGE_BY_CODE: dict[ErrorCode, str] = {
    "VALIDATION_ERROR": _SAFE_VALIDATION_MSG,
    "POOL_NOT_FOUND": "Requested Solana pool or token was not found.",
    "MINT_MISMATCH": "Selected mint does not match the requested pool or token side.",
    "INSUFFICIENT_HISTORY": "Insufficient completed historical OHLCV candles for the requested window.",
    "UPSTREAM_NOT_CONFIGURED": "CoinGecko Analyst API key is not configured for live mode.",
    "UPSTREAM_AUTH": "CoinGecko upstream authentication failed.",
    "UPSTREAM_PLAN": "CoinGecko API plan does not permit this endpoint.",
    "UPSTREAM_RATE_LIMIT": "CoinGecko upstream rate limit exceeded.",
    "UPSTREAM_UNAVAILABLE": "CoinGecko upstream service is temporarily unavailable.",
    "UPSTREAM_BAD_DATA": "CoinGecko upstream returned invalid or malformed data.",
    "INTERNAL_ERROR": _SAFE_INTERNAL_MSG,
}

_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Pool or mint not found"},
    422: {"model": ErrorResponse, "description": "Validation, mint mismatch, or history error"},
    500: {"model": ErrorResponse, "description": "Unexpected internal error"},
    503: {"model": ErrorResponse, "description": "Upstream CoinGecko unavailable or unconfigured"},
}


class StrictJSONResponse(JSONResponse):
    """JSONResponse enforcing strict RFC 8259 JSON (`allow_nan=False`)."""

    def render(self, content: Any) -> bytes:
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")


def _error_json_response(
    *,
    status_code: int,
    code: ErrorCode,
    message: str,
    retry_after_s: int | None = None,
) -> StrictJSONResponse:
    safe_retry_after = (
        retry_after_s
        if isinstance(retry_after_s, int) and not isinstance(retry_after_s, bool)
        else None
    )
    headers: dict[str, str] | None = None
    if safe_retry_after is not None and safe_retry_after > 0:
        headers = {"Retry-After": str(safe_retry_after)}
    payload = ErrorResponse(
        error=ErrorDetail(
            code=code,
            message=message,
            retry_after_s=safe_retry_after,
        )
    ).model_dump(mode="json")
    return StrictJSONResponse(status_code=status_code, content=payload, headers=headers)


class _InternalErrorGuardMiddleware:
    """Inner ASGI guard catching unhandled exceptions before ServerErrorMiddleware can re-raise."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def _guarded_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, _guarded_send)
        except Exception:
            if response_started:
                raise
            response = _error_json_response(
                status_code=500,
                code="INTERNAL_ERROR",
                message=_SAFE_INTERNAL_MSG,
                retry_after_s=None,
            )
            await response(scope, receive, send)


def create_app(
    *,
    settings: DataSettings | None = None,
    client: CoinGeckoAnalystClient | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    clock_fn: Callable[[], datetime] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] | None = None,
) -> FastAPI:
    """Create a configured TailGuard FastAPI instance without loading `.env` at import time."""

    def _build_client() -> tuple[CoinGeckoAnalystClient, bool]:
        if client is not None:
            return client, False
        effective_settings = settings if settings is not None else DataSettings.from_env()
        kwargs: dict[str, Any] = {}
        if transport is not None:
            kwargs["transport"] = transport
        if clock_fn is not None:
            kwargs["clock_fn"] = clock_fn
        if monotonic_fn is not None:
            kwargs["monotonic_fn"] = monotonic_fn
        if sleep_fn is not None:
            kwargs["sleep_fn"] = sleep_fn
        return CoinGeckoAnalystClient(effective_settings, **kwargs), True

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI):
        if getattr(fastapi_app.state, "client", None) is None:
            instance, owns = _build_client()
            fastapi_app.state.client = instance
            fastapi_app.state.owns_client = owns
        try:
            yield
        finally:
            if getattr(fastapi_app.state, "owns_client", False):
                existing = getattr(fastapi_app.state, "client", None)
                if existing is not None:
                    await existing.aclose()
            fastapi_app.state.client = None
            fastapi_app.state.owns_client = False

    def get_client(request: Request) -> CoinGeckoAnalystClient:
        existing = getattr(request.app.state, "client", None)
        if existing is None:
            instance, owns = _build_client()
            request.app.state.client = instance
            request.app.state.owns_client = owns
            return instance
        return existing

    fastapi_app = FastAPI(
        title="TailGuard — Solana Long-Tail Risk & Backtest API",
        version="0.1.0",
        description="Solana long-tail pool scanner, Fractional Kelly risk sizing, and causal walk-forward backtester. Data by Coingecko API.",
        default_response_class=StrictJSONResponse,
        lifespan=lifespan,
        redoc_url=None,
        swagger_ui_oauth2_redirect_url=None,
    )
    fastapi_app.state.client = None
    fastapi_app.state.owns_client = False

    fastapi_app.add_middleware(_InternalErrorGuardMiddleware)

    @fastapi_app.exception_handler(TailGuardDataError)
    async def _handle_data_error(_request: Request, exc: TailGuardDataError) -> StrictJSONResponse:
        safe_code: ErrorCode = exc.code if exc.code in _SAFE_MESSAGE_BY_CODE else "INTERNAL_ERROR"
        status_code = DEFAULT_HTTP_STATUS_BY_CODE.get(safe_code, exc.http_status)
        safe_message = _SAFE_MESSAGE_BY_CODE[safe_code]
        return _error_json_response(
            status_code=status_code,
            code=safe_code,
            message=safe_message,
            retry_after_s=exc.retry_after_s,
        )

    @fastapi_app.exception_handler(RequestValidationError)
    async def _handle_request_validation_error(
        _request: Request, _exc: RequestValidationError
    ) -> StrictJSONResponse:
        return _error_json_response(
            status_code=422,
            code="VALIDATION_ERROR",
            message=_SAFE_VALIDATION_MSG,
        )

    @fastapi_app.exception_handler(StarletteHTTPException)
    async def _handle_http_exception(
        _request: Request, exc: StarletteHTTPException
    ) -> StrictJSONResponse:
        if exc.status_code == 404:
            return _error_json_response(
                status_code=404,
                code="POOL_NOT_FOUND",
                message=_SAFE_NOT_FOUND_MSG,
            )
        if exc.status_code in (400, 405, 422):
            return _error_json_response(
                status_code=422 if exc.status_code in (400, 422) else exc.status_code,
                code="VALIDATION_ERROR",
                message=_SAFE_VALIDATION_MSG,
            )
        return _error_json_response(
            status_code=exc.status_code if exc.status_code >= 500 else 500,
            code="INTERNAL_ERROR",
            message=_SAFE_HTTP_MSG,
        )

    @fastapi_app.exception_handler(Exception)
    async def _handle_unexpected_error(_request: Request, _exc: Exception) -> StrictJSONResponse:
        return _error_json_response(
            status_code=500,
            code="INTERNAL_ERROR",
            message=_SAFE_INTERNAL_MSG,
        )

    @fastapi_app.get(
        "/api/health",
        response_model=HealthStatus,
        summary="Service health and mode status (no upstream call)",
    )
    async def get_health(
        data_client: CoinGeckoAnalystClient = Depends(get_client),
    ) -> HealthStatus:
        return data_client.health_status()

    @fastapi_app.get(
        "/api/pools",
        response_model=PoolScanResult,
        responses=_ERROR_RESPONSES,
        summary="Scan Solana top, new, search, or mint-specific liquidity pools",
    )
    async def get_pools(
        view: ScanView = Query(default="top"),
        query: str | None = Query(default=None),
        mint: str | None = Query(default=None),
        page: int = Query(default=1, ge=1, le=10),
        data_client: CoinGeckoAnalystClient = Depends(get_client),
    ) -> PoolScanResult:
        return await data_client.scan_pools(view=view, page=page, query=query, mint=mint)

    @fastapi_app.get(
        "/api/pools/{pool_address}",
        response_model=PoolDetailResult,
        responses=_ERROR_RESPONSES,
        summary="Fetch single Solana pool snapshot for a selected token mint",
    )
    async def get_pool_detail(
        pool_address: str,
        selected_mint: str = Query(...),
        data_client: CoinGeckoAnalystClient = Depends(get_client),
    ) -> PoolDetailResult:
        return await data_client.get_pool(pool_address, selected_mint=selected_mint)

    @fastapi_app.post(
        "/api/risk/quote",
        response_model=RiskResult,
        responses=_ERROR_RESPONSES,
        summary="Compute liquidity impact and Fractional Kelly position sizing",
    )
    async def post_risk_quote(
        body: RiskRequest,
        data_client: CoinGeckoAnalystClient = Depends(get_client),
    ) -> RiskResult:
        detail = await data_client.get_pool(body.pool_address, selected_mint=body.selected_mint)
        pre_eval_now = data_client.now_utc()
        pre_result = quote_risk(body, detail.pool, (), as_of_utc=pre_eval_now)
        if pre_result.status != "INSUFFICIENT_HISTORY":
            return pre_result

        series = await data_client.get_daily_ohlcv(
            body.pool_address,
            selected_mint=body.selected_mint,
            limit=100,
        )
        eval_now = data_client.now_utc()
        return quote_risk(body, detail.pool, series.candles, as_of_utc=eval_now)

    @fastapi_app.post(
        "/api/backtests/walk-forward",
        response_model=BacktestResult,
        responses=_ERROR_RESPONSES,
        summary="Run strictly causal walk-forward backtest with HWM cooldown",
    )
    async def post_backtest_walk_forward(
        body: BacktestRequest,
        data_client: CoinGeckoAnalystClient = Depends(get_client),
    ) -> BacktestResult:
        eval_now = data_client.now_utc()
        today_utc = eval_now.date()

        if body.end_date <= body.start_date:
            raise TailGuardDataError(
                code="VALIDATION_ERROR",
                http_status=422,
                message="end_date must be strictly after start_date.",
            )
        if body.end_date > today_utc:
            raise TailGuardDataError(
                code="VALIDATION_ERROR",
                http_status=422,
                message="end_date must not be later than current UTC date.",
            )
        if (body.end_date - body.start_date).days > 730:
            raise TailGuardDataError(
                code="VALIDATION_ERROR",
                http_status=422,
                message="Backtest date range cannot exceed 730 days.",
            )

        train_series = await data_client.get_daily_ohlcv(
            body.pool_address,
            selected_mint=body.selected_mint,
            end_date=body.start_date,
            limit=1000,
        )
        oos_series = await data_client.get_daily_ohlcv(
            body.pool_address,
            selected_mint=body.selected_mint,
            start_date=body.start_date,
            end_date=body.end_date,
        )

        combined_source = oos_series.source.model_copy(
            update={
                "fetched_at_utc": min(
                    train_series.source.fetched_at_utc,
                    oos_series.source.fetched_at_utc,
                ),
                "stale": train_series.source.stale or oos_series.source.stale,
            }
        )
        combined_series = OhlcvSeriesResult(
            pool_address=oos_series.pool_address,
            selected_mint=oos_series.selected_mint,
            token_side=oos_series.token_side,
            candles=train_series.candles + oos_series.candles,
            source=combined_source,
        )
        return run_walk_forward(body, combined_series, as_of_utc=data_client.now_utc())

    if _WEB_DIR.is_dir():
        fastapi_app.mount(
            "/static/tailguard",
            StaticFiles(directory=str(_WEB_DIR)),
            name="tailguard-static",
        )

    @fastapi_app.get("/", include_in_schema=False)
    async def get_dashboard() -> FileResponse:
        index_path = _WEB_DIR / "index.html"
        if not index_path.is_file():
            raise StarletteHTTPException(status_code=500, detail="Dashboard assets missing.")
        return FileResponse(path=str(index_path), media_type="text/html; charset=utf-8")

    return fastapi_app


app: FastAPI = create_app()
