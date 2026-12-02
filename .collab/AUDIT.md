# Audit Log

> 唯一写入者：DeepSeek。

## Latest Verdict

**PASS · LT-07 · 2026-12-03**

**FastAPI 五路由 + OpenAPI 契约通过；开放计数：Blocker 0 / Major 0 / Minor 0。**

冻结工作树（非提交）：main `17d772367d66de75e7ed839d73262f2e6835d5cd`，SHA256：

- `.collab/SPEC.md` `B9DD213565EE59A867F3509EEA2CEC95D2F18225DCE2DFA9F7D09CD20A346512`
- `pyproject.toml` `750009EE52D8314B1181F005A45C0093D7B9B8672F50E0076B142033F789A295`
- `src/schemas.py` `DAC6A6CA277267587100A07169AE48CB52DAD2C8AB04FDF763C3EB542A793501`
- `src/data/errors.py` `E54FFB7219E08EF45304C525BC6390A98AB634A08DB63A46E9E1D4BA6B3F6CD4`
- `src/api/app.py` `230D8D63745538ED107ABDADDFF7E19EE724F0E1883C2028BA8D9533B71AAB43`
- `src/api/__init__.py` `9ADD62C782304444EAB53527C8A7CB00089FD3A0D869A6C4433C284E4865C254`
- `tests/test_api.py` `CD51043C32E89B3B4F7CC03AEC9CE7691C6732A67B4F58F882FD0415A91BAEB9`

项目 `.venv` 断网全量 **102/102 通过**（12.01 s；94 旧 + 8 API）。未改业务/配置/SPEC/Git/环境，未读真实 `.env`，未回显 Key。

## 4-Point Redline Checklist

| # | 红线 | 状态 | 证据 |
|---|------|------|------|
| 1 | 零 API Key / 密钥硬编码，日志/异常/校验/HTTP 响应无泄露 | 通过 | OpenAPI/错误体无 Key 或片段；请求校验统一固定消息；注入的未脱敏 `TailGuardDataError`（含 Key 与本地路径）被安全消息覆盖；未捕获异常固定 500 `INTERNAL_ERROR`；429/503 仅回传秒数与 `Retry-After`；未读真实 `.env`。 |
| 2 | 回测无未来函数泄露 / 无重复实现 | 通过 | API 直接调用冻结的 `run_walk_forward`，未复制公式；训练与 OOS 分两次按 K 根/日期取数；稀疏训练 parity 与 730 日 OOS 拆分用例通过；`GET /` 不存在，无 LT-08 页面。 |
| 3 | 除零 / NaN / 严格 JSON | 通过 | 五路由响应统一 `StrictJSONResponse(allow_nan=False)`；risk/backtest 输出与错误体均严格 JSON；500/422/404/503 信封仅 `{error:{code,message,retry_after_s}}`；`ErrorCode` 含 `INTERNAL_ERROR`。 |
| 4 | 行情/回测保留 `Data by Coingecko API` 署名 | 通过（UI 错误态留 LT-08） | 扫描、单池、risk、backtest 响应 `source.attribution` 精确；fixture 数据、缓存命中与 stale fallback 均保留；health 无 source；错误 UI 署名按任务约定留 LT-08。 |

## HTTP / Contract Verification

| 项目 | 冻结版证据 |
|---|---|
| 五路由 | `GET /api/health`、`GET /api/pools`、`GET /api/pools/{pool_address}`、`POST /api/risk/quote`、`POST /api/backtests/walk-forward` 全部 TestClient 200；无 `GET /` 页面。 |
| OpenAPI/Docs | `/openapi.json` 200、paths 恰为上述 5 条；`/docs` 200，`/redoc` 404；响应模型引用 RiskResult/BacktestResult/PoolScanResult/PoolDetailResult/HealthStatus；ErrorResponse 枚举含 `INTERNAL_ERROR`。 |
| 429/503 Retry-After | 上游 429 → 503 `UPSTREAM_RATE_LIMIT`，`retry_after_s:42` 且 `Retry-After:42`；上游 503 → 503 `UPSTREAM_UNAVAILABLE`，`retry_after_s:12` 且 `Retry-After:12`；缺失 Key 无 Retry-After。 |
| ASGI/异常 | 注入非脱敏 `TailGuardDataError` 不泄露 secret/path；内部 Pydantic 校验失败与 RuntimeError 均返回 500 `INTERNAL_ERROR`，TestClient 不再抛出；`_InternalErrorGuardMiddleware` 覆盖响应前异常。 |
| 校验/原始输入 | 422 统一固定消息；query/path/body 中 Key 片段不进入错误/日志/响应；缺失 `selected_mint`、坏 page、短 query、mint mismatch、未知 pool 均按 422/404 返回。 |
| lifespan/数据层 | 单 lifespan 共享同一 `CoinGeckoAnalystClient`，退出时关闭 owned client；导入 `src.api.app` 不实例化 settings/不读 Key；五端点全部走冻结 client/risk/backtest。 |
| 风险 stale | 45s 503 stale fallback → 200 `STALE_DATA` + 0，source.stale=true、attribution 精确；>120s 快照仍 `STALE_DATA` + 0，优先于历史不足。 |
| 回测取数 | 训练与 OOS 分开：训练 `end_date=start`、limit 1000；OOS `[start,end)`；稀疏 prior 与 direct core 完全 parity；730 日 OOS + 60 训练不触 730 日 OHLCV 上限，37 折、末折 10 日、Sharpe 有限。 |
| 四个 fixture 池 | THIN_MICRO、MID_NVDAX、RWA_SPYX、DIRTY_GAPPY_ZEROVOL 全链路 client→risk→backtest；脏/缺/零量无合成成交、零仓位/计数正确、严格 JSON、来源精确。 |
| 错误 500 | `INTERNAL_ERROR` 固定消息 `An unexpected internal server error occurred.`，`retry_after_s:null`，响应前异常由中间件兜底；无 raw input/path/key。 |

## Open Items

| 级别 | 状态 | 说明 |
|---|---|---|
| Blocker | 0 | 无 |
| Major | 0 | 无 |
| Minor | 0 | 无 |

## History — LT-06（前次 PASS，保留）

**PASS · LT-06 · 2026-12-03**；main 14a7a76；94/94。主/备 Key、片段、URL 编码、非 ASCII auth、200 payload 反射、token_side/mint/pool 地址、cutoff/huge epoch、45s fallback/121s 老化、15m/24h 缓存、四池 E2E、严格 JSON、attribution 全部通过；开放 0/0/0。

## History — LT-05-SPEC-CLOSE（保留）

**PASS · LT-05-SPEC-CLOSE · 2026-12-02**；SPEC CECEDE… 与 b27a59b 基线对齐：SourceMeta.snapshot_age_s、EquityPoint 17、FoldSummary 12（train 可空）、BacktestMetrics 3、BaselineDepthCheck 3、BacktestResult 8（基线实际 7，前次 8→9 为计数误差）、§3.3/§3.4/§4.1 API 字段同步；83/83，开放 0/0/0。

## History — LT-05-FIX（保留）

**PASS · LT-05-FIX · 2026-12-02**；三项 Minor 关闭（逐点/折/总 excess 与深度、精确 15%/guard 归零/缺 K 冷却、无效日计数）；高精度 Σq/ΣD 累计 Major 修复；730 日 37 折 0.612–0.645 s；LT-04 1,163 quote/180 cost/14,400 Kelly 与 b27a59b 0 diff。

## History — LT-05（保留）

原审计 `src/backtest.py`（7FF7…）、`tests/test_backtest.py`（7C02…）等；72/72。730 日 OOS、37 折（末折 10 日）0.874–0.957 s；交易因果/同口径成本/分折超额/20% 边界/双水位冷却/破产/严格 JSON 均复验；当时 3 项 Minor 由 LT-05-FIX 关闭。

## History — LT-04（保留）

**PASS · LT-04 · 2026-12-02**；核对基线 d7165dd、`src/risk.py`、`tests/test_risk.py` 与 SPEC §2.2–2.3、§3.1–3.2、§4–5；61/61 通过。滑点/冲击/Kelly 精确有理数、60 次二分与向下美分、stale 拒仓、署名均通过；回测/HTTP/UI 留后续阶段。

LT-04 无未解决 Blocker、Major 或 Minor；后续逐折可见性、入场时序与 UI 署名已在 LT-05/LT-06/LT-07 续验。
