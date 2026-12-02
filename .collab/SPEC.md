# TailGuard — Long Tail: Trading & Financial Markets MVP 规格

> LT-02，2026-12-02。唯一写入者：Codex；Antigravity 按此实现，DeepSeek 按此审计。本文中的阈值、成本和深度系数均为 MVP 建模假设，并非 CoinGecko 报价或收益承诺。

## 1. Product Scope

TailGuard 面向研究 Solana 长尾代币与代币化股票池子的交易者，依次回答：**哪里有可观察的流动性？拟单金额是否过大？明确成本假设下的历史风控模拟有何差别？** 项目从零实现，只用 CoinGecko Analyst API 的实时池子数据和历史池子 OHLCV、Python/FastAPI、原生 HTML/CSS/JS。标的身份以 Solana mint + pool 地址确定；NVDAx、SPYx 等符号仅是搜索词，不能证明发行方身份或法律关系。

单页应用仅有三个模块（可做页签）：

| 模块 | MVP 范围 |
| --- | --- |
| ① 长尾池子扫描 | 浏览 Solana top/new 池子，按名称、符号、地址搜索，按 mint 查候选池；显示 pool/mint、DEX、USD 价格、24h 成交量、`reserve_in_usd`、跨池价格差代理、数据时间与异常标记。长尾展示筛选默认 `10,000 ≤ reserve_in_usd ≤ 1,000,000` 且 `volume_usd.h24 ≥ 1,000`，前端可调；筛选不改变原始数据。 |
| ② Kelly 仓位计算器 | 输入本金和拟单 USD 金额，展示假设费率/点差、拟单冲击、历史样本净期望、Quarter Kelly、各道硬上限、建议仓位及拒绝原因。 |
| ③ Walk-Forward 台 | 指定单个 pool、UTC 日期范围和本金；并列绘制“拟满仓基准”与“TailGuard 动态仓位 + HWM 冷却”的逐日净值，展示 OOS Sharpe、最大回撤、交易/跳过次数、逐折区间和模型警告。 |

MVP 不连接钱包、不签名或下单、不验证代币真伪、不提供真实路由报价、不做全链历史选池、参数寻优或投资建议。不得导入旧实盘脚本、旧代码路径、私钥/签名/交易执行逻辑。10 天节奏：D1–2 数据契约/fixture，D3–4 provider/缓存/扫描，D5–6 风控计算，D7–8 回测与图表，D9 Pytest，D10 审计修复及离线演示。

**署名位置**：三个模块各自标题下，以及每张行情/净值图和表格附近，始终可见精确文本 `Data by Coingecko API`，链接到 `https://www.coingecko.com/en/api`；空态、错误态和 fixture 态也必须保留。链上数据旁再显示 `On-chain data powered by GeckoTerminal` 并链接到 `https://www.geckoterminal.com`。页脚重复数据来源及 `live / fixture / stale` 状态。参照 [CoinGecko 署名指南](https://brand.coingecko.com/resources/attribution-guide)；JSON 中的 attribution 字段不能代替可见署名。

**解释边界**：`reserve_in_usd` 是报告的总储备 USD 值，不是可执行单侧深度。官方池子接口没有逐档 bid/ask；扫描中的“跨池价格差”是同 mint 在多池的价格离散度，必须标为“非 bid/ask”，不能自动当交易点差。历史 OHLCV 没有逐日池子储备，回测只做以已知成交量估深度的**成本压力模拟**。当前选定 pool 的历史还带幸存者选择偏差；结果不能推广为历史长尾市场的可得收益。

## 2. CoinGecko Endpoints & Data Schema

### 2.1 Analyst/Pro 上游

根地址为 `https://pro-api.coingecko.com/api/v3`；只在后端通过 `x-cg-pro-api-key` 请求头读取环境变量：默认主用 `COINGECKO_API_KEY`（与 `.env.example` 一致），运行时兼容回退 `COINGECKO_PRO_API_KEY`（读取优先级 `COINGECKO_API_KEY` > `COINGECKO_PRO_API_KEY`）；不在 URL、浏览器、日志、fixture 或 Git 中出现密钥值。[官方鉴权说明](https://support.coingecko.com/articles/8054331895-quick-start-on-using-Coingecko-pro-api)。网络 ID 使用 `solana`，可在启动时通过 `/onchain/networks` 校验并缓存 24h；失败时显式报错，不能默默换链。[网络 ID 文档](https://docs.coingecko.com/reference/networks-list)。

| 用途 | `GET` 路径与参数 | 映射要点 |
| --- | --- | --- |
| Top 扫描 | `/onchain/networks/solana/pools?include=base_token,quote_token,dex&page=1&sort=h24_volume_usd_desc` | `data[].id/attributes.address/name/base_token_price_usd/quote_token_price_usd/volume_usd.h24/reserve_in_usd/relationships` 及 `included`；[文档](https://docs.coingecko.com/reference/top-pools-network) |
| New 扫描 | `/onchain/networks/solana/new_pools?include=base_token,quote_token,dex&page=1` | 同上；负数/空储备视为无效，不计算仓位；[文档](https://docs.coingecko.com/reference/latest-pools-network) |
| 搜索 | `/onchain/search/pools?query={q}&network=solana&include=base_token,quote_token,dex&page=1` | 不以 symbol 唯一化；每页最多 20 条；[文档](https://docs.coingecko.com/reference/search-pools) |
| 按 mint 查池子 | `/onchain/networks/solana/tokens/{mint}/pools?include=base_token,quote_token,dex&page=1` | `token_price_usd`、储备、24h 量与地址，供多池比较；[文档](https://docs.coingecko.com/reference/top-pools-contract-address) |
| 单池刷新 | `/onchain/networks/solana/pools/{pool_address}?include=base_token,quote_token,dex` | 同上，另读可空的 `pool_fee_percentage`；[文档](https://docs.coingecko.com/reference/pool-address) |
| 日 OHLCV | `/onchain/networks/solana/pools/{pool_address}/ohlcv/day?aggregate=1&currency=usd&token={base或quote}&limit=1000&before_timestamp={unix}&include_empty_intervals=false` | `data.attributes.ohlcv_list` 每项 `[UTC秒, open, high, low, close, volume]`；按所选 mint 所在侧确定 token，不默认 base；[文档](https://docs.coingecko.com/reference/pool-ohlcv-contract-address) |

OHLCV 每次最多 1,000 根且最多覆盖 6 个月；向前翻页用上页最早时间戳减 1 秒，去重并升序排列。`before_timestamp` 可返回其所在区间的**完整** K，所以当日完整数据的查询截止为“当前 UTC 日期 00:00:00 减 1 秒”，再按请求 `[start_date,end_date)` 过滤，绝不混入进行中 K。默认跳过无交易区间；官方 `include_empty_intervals=true` 会复制前收盘价、置量为 0，不能当作成交日。[时间及缺档规则](https://docs.coingecko.com/reference/pool-ohlcv-contract-address)。

**跨池价格差代理**：同 mint 的一次响应里，取最多 5 个 `reserve_in_usd ≥ 10,000`、24h 量大于 0、`token_price_usd > 0` 的池子。若少于 2 个则返回 `null`；否则 `dispersion_bps=10,000×(max(p_i)−min(p_i))/median(p_i)`，返回参与池数。标签固定“跨池价格差（非 bid/ask）”；此值不自动代入交易成本。

### 2.2 限频、缓存、降级

Analyst 公开限频示例为 **500 calls/min**，具体仍以账号配额为准；MVP 单实例主动上限 **30 上游请求/min、burst 5、最多 2 并发**。同一 `path + 排序后 query + DATA_MODE` 设 single-flight 和缓存；前端刷新不能绕过。4xx/5xx 请求也占限频；429 优先尊重 `Retry-After`，否则指数退避加抖动，最多重试一次。[付费限频](https://support.coingecko.com/articles/5624095574-what-is-the-rate-limit-for-the-paid-coingecko-api)、[错误码](https://docs.coingecko.com/docs/errors-and-rate-limits)。

| 数据 | TTL 与失联策略 |
| --- | --- |
| top/new/search、mint 池与单池 | TTL 30 秒。最多 5 分钟旧缓存仅供扫描展示，标 `stale=true` 与实际获取时间；**超过 120 秒的快照不得给非零仓位建议**。 |
| 已完成日 OHLCV | 通常 24 小时，最近完整日页 15 分钟；失联可用本地已完成历史并标 stale，不得补造今日 K。 |
| networks | 24 小时；无有效缓存且失联时 503。 |

`DATA_MODE=fixture` 时从确定性本地 JSON 读取与上游相同形状的数据，完全禁网，响应 `source.mode="fixture"`，UI 醒目标“模拟数据”；便于无网单测。`DATA_MODE=live` 缺 key 时行情/计算/回测返回 503，不自动切换 fixture。两种模式缓存严格隔离，不得混算。上游 401/403/计划限制、429、超时与 5xx 映射明确错误；不得把伪实时数据当成功返回。

fixture 的 `fetched_at_utc` 取加载时的注入时钟（测试可冻结），而非把历史 fixture 文件时间当成“当前行情”。列表中单条价格/量无效的池子应跳过并计入 `skipped_invalid_rows`，不让一条脏数据使整页失效；整页结构无法解析时返回 503 `UPSTREAM_BAD_DATA`。单池详情无效则返回 503，绝不伪造有效价格。

### 2.3 归一化 Pydantic v2 数据模型

以下声明是实现契约，不是业务源码。金额/价格在 JSON 中序列化为十进制**字符串**；比率/指标为有限 JSON number，未定义指标为 `null`。上游数值字符串必须校验有限性；价格 `>0`、成交量 `≥0`、K 线高低关系合法；`market_cap_usd`、`pool_fee_percentage` 等可空。无效上游值不能强制转换成 0 后伪装有效。

```python
from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from pydantic import BaseModel, Field

class SourceMeta(BaseModel):
    provider: Literal["coingecko"] = "coingecko"
    mode: Literal["live", "fixture"]
    fetched_at_utc: datetime
    stale: bool = False
    snapshot_age_s: float = Field(default=0.0, ge=0.0)
    attribution: Literal["Data by Coingecko API"] = "Data by Coingecko API"

class TokenRef(BaseModel):
    mint: str                         # Solana base58；不能用 symbol 作 ID
    symbol: str | None = None
    name: str | None = None

class PoolSnapshot(BaseModel):
    pool_address: str
    dex_id: str | None = None
    base: TokenRef
    quote: TokenRef
    selected_mint: str                # 必须等于 base.mint 或 quote.mint
    price_usd: Decimal = Field(gt=0)
    volume_24h_usd: Decimal = Field(ge=0)
    reserve_usd: Decimal | None = None # 上游 <=0 时为 None + data_flags
    fee_bps: Decimal | None = None
    fee_source: Literal["pool", "assumed"]
    dispersion_bps: Decimal | None = None
    dispersion_pool_count: int = 0
    data_flags: list[str] = Field(default_factory=list)
    source: SourceMeta

class Candle(BaseModel):
    day_utc: date                     # 原始秒时间戳须为 UTC 日起点
    open_usd: Decimal = Field(gt=0)
    high_usd: Decimal = Field(gt=0)
    low_usd: Decimal = Field(gt=0)
    close_usd: Decimal = Field(gt=0)
    volume_usd: Decimal = Field(ge=0)

class CostAssumptions(BaseModel):
    model_version: Literal["depth_proxy_v1"] = "depth_proxy_v1"
    depth_basis: Literal["live_reserve", "historical_volume"]
    depth_fraction: float = 0.10
    max_depth_fraction: float = 0.02
    max_volume_fraction: float = 0.01
    fractional_kelly: float = 0.25
    portfolio_cap: float = 0.10
    hwm_trigger: float = 0.15
    cooldown_days: int = 5
    fee_bps: Decimal
    fee_source: Literal["pool", "assumed", "override", "backtest_assumption"]
    spread_bps: Decimal
    spread_source: Literal["default", "user"]

class HardLimits(BaseModel):
    equity: Decimal
    portfolio: Decimal
    depth: Decimal
    volume: Decimal
    kelly: Decimal

class RiskRequest(BaseModel):
    pool_address: str
    selected_mint: str
    capital_usd: Decimal = Field(gt=0, le=1_000_000_000)
    proposed_usd: Decimal = Field(gt=0, le=1_000_000_000)
    spread_bps: Decimal = Field(default=50, ge=0, le=1000)
    fee_bps_override: Decimal | None = Field(default=None, ge=0, le=1000)

class RiskResult(BaseModel):
    status: Literal["OK", "NO_LIQUIDITY", "NO_VOLUME", "INSUFFICIENT_HISTORY",
                    "ZERO_VARIANCE", "NON_POSITIVE_EDGE", "STALE_DATA"]
    proposed_usd: Decimal
    safe_max_usd: Decimal
    recommended_usd: Decimal
    depth_proxy_usd: Decimal | None
    proposed_impact_bps: Decimal | None
    expected_gross_return: float | None
    expected_net_return_at_recommended: float | None
    kelly_fraction_at_recommended: float
    sample_mean: float | None
    sample_variance: float | None
    hard_limits_usd: HardLimits
    binding_limits: list[str]
    data_flags: list[str]
    assumptions: CostAssumptions
    source: SourceMeta

class BacktestRequest(BaseModel):
    pool_address: str
    selected_mint: str
    start_date: date                  # 含，UTC
    end_date: date                    # 不含，UTC；跨度 <= 730 天
    initial_capital_usd: Decimal = Field(gt=0, le=1_000_000_000)
    train_bars: int = Field(default=60, ge=30, le=180)
    test_bars: int = Field(default=20, ge=5, le=60)
    spread_bps: Decimal = Field(default=50, ge=0, le=1000)
    fee_bps: Decimal = Field(default=30, ge=0, le=1000)

class EquityPoint(BaseModel):
    day_utc: date
    baseline_equity_usd: Decimal
    guard_equity_usd: Decimal
    guard_state: Literal["ACTIVE", "COOLDOWN", "BANKRUPT"]
    guard_position_usd: Decimal
    baseline_position_usd: Decimal
    guard_planned_position_usd: Decimal
    baseline_planned_position_usd: Decimal
    excess_daily_return: float
    excess_total_return: float
    baseline_depth_usd: Decimal | None
    baseline_at_or_above_depth_threshold: bool
    signal_asof_day: date | None
    train_start_day: date | None
    train_end_day: date | None
    fold_id: int | None
    skip_reason: str | None

class StrategyMetrics(BaseModel):
    final_equity_usd: Decimal
    total_return: float
    sharpe: float | None
    max_drawdown: float

class BacktestMetrics(BaseModel):
    baseline: StrategyMetrics
    guard: StrategyMetrics
    excess_return: float

class BaselineDepthCheck(BaseModel):
    executed_notional_usd: Decimal = Field(ge=0)
    available_depth_usd: Decimal = Field(ge=0)
    threshold_met: bool

class FoldSummary(BaseModel):
    fold_id: int
    train_start: date | None      # 本折首个 OOS 日所用训练窗的起点
    train_end: date | None        # 首日无训练窗时两项均为 null
    test_start: date
    test_end: date
    n_test_days: int
    baseline_close_equity_usd: Decimal
    guard_close_equity_usd: Decimal
    baseline_return: float
    guard_return: float
    excess_return: float
    baseline_depth_check: BaselineDepthCheck

class BacktestCounts(BaseModel):
    baseline_executed: int
    guard_executed: int
    no_candle_days: int
    zero_volume_days: int
    cooldown_days: int
    baseline_extrapolated: int

class BacktestResult(BaseModel):
    points: list[EquityPoint]
    metrics: BacktestMetrics
    folds: list[FoldSummary]
    counts: BacktestCounts
    baseline_depth_check: BaselineDepthCheck
    assumptions: CostAssumptions
    warnings: list[str]
    source: SourceMeta

ErrorCode = Literal[
    "VALIDATION_ERROR", "POOL_NOT_FOUND", "MINT_MISMATCH", "INSUFFICIENT_HISTORY",
    "UPSTREAM_NOT_CONFIGURED", "UPSTREAM_AUTH", "UPSTREAM_PLAN",
    "UPSTREAM_RATE_LIMIT", "UPSTREAM_UNAVAILABLE", "UPSTREAM_BAD_DATA",
    "INTERNAL_ERROR",
]

class ErrorDetail(BaseModel):
    code: ErrorCode
    message: str
    retry_after_s: int | None = None

class ErrorResponse(BaseModel):
    error: ErrorDetail
```

不变量：`recommended_usd=min(proposed_usd,safe_max_usd)`；非 `OK` 时安全上限和建议均为 0；`selected_mint` 精确匹配 pool 一侧；K 线须 `low ≤ min(open,close) ≤ max(open,close) ≤ high`。`source.fetched_at_utc` 是本系统取得上游响应的 UTC 时间，不冒充交易所成交时间。`source.snapshot_age_s` 为评估时相对该时间的非负秒数，默认 0.0。

风险零仓位状态判定顺序固定为：`STALE_DATA` → `NO_LIQUIDITY` → `NO_VOLUME` → `INSUFFICIENT_HISTORY` → `ZERO_VARIANCE` → `NON_POSITIVE_EDGE` → `OK`。有旧快照但已超 120 秒时可返回 200 `STALE_DATA` + 0；无快照且上游不可用则返回 503。

## 3. Risk & Backtest Math

### 3.1 成本与冲击

`E`=当前本金/权益，`q`=单次买入 USD 名义额，`R`=当前池子 `reserve_in_usd`，`V24`=当前 24h USD 成交量。MVP 的可版本化假设名为 `depth_proxy_v1`：

1. 实时有效深度代理 `D_live=0.10R`。回测在 **t 日 K 完成后** 使用历史代理 `D_t=0.10V_t`，`V_t` 为 t 日已完成 K 的 USD 成交量；绝不把今日 R 回填历史。两种 D 的来源不同，必须分别标注。`D≤0`、R/V 缺失或非有限时不做仓位/成交计算。
2. 当 `D>0`，单边冲击压力值 `I(q,D)=q/D`，`q=0` 时为 0。这把 D 当作恒定乘积池的报价侧储备来近似买入均价冲击；Solana 集中流动性池与真实路由可能不同，**不是可执行报价**。
3. `f=fee_bps/10,000` 是单边费率；`s=spread_bps/10,000` 是**用户假设**的往返总价差；往返成本率 `c(q,D)=2I(q,D)+2f+s`，成本 USD 为 `q×c(q,D)`，日净收益 `r_net=r_gross−c(q,D)`。若当前 `pool_fee_percentage` 非空，`fee_bps=100×pool_fee_percentage`（例如 `0.3% = 30 bps`），否则实时默认 30 bps 且标 `assumed`；用户 override 优先。回测只能用请求中的**历史恒定费率假设**，不能把当前费率当成历史事实。网络费、税、MEV、路由失败和隔夜风险未被估计。
4. 实时硬护栏为 `q≤E`、`q≤0.10E`、`q≤0.02D_live`、`q≤0.01V24`。`V24=0/缺失` 或 `R≤0/缺失` 返回零建议。拟单 `q>D_live` 时 `proposed_impact_bps=null` 且 `data_flags` 含 `OUTSIDE_IMPACT_DOMAIN`；不画伪精确拟单报价，安全建议始终在 `0.02D_live` 内。拟单不超 D 时 `proposed_impact_bps=10,000×q/D_live`。

10%、2%、1%、默认费率和点差均为 TailGuard 假设，API `assumptions` 与 UI 必须展示。回测的历史 `V_t` 是交易流量而非深度，故结果只能解读为成本压力情景。

### 3.2 Fractional Kelly 仓位上限

实时计算器取所选 pool/mint 最近 **60 根已完成、有效、成交量大于 0 的日 K**，日内简单收益 `r_i=C_i/O_i−1`。至少 60 根且首尾跨度不超过 90 个 UTC 日，否则 `INSUFFICIENT_HISTORY`。`μ=mean(r_i)`，`σ²=Σ(r_i−μ)²/(n−1)`；若 `σ²≤10⁻¹²`，返回 `ZERO_VARIANCE`、建议 0。若 `μ−(2f+s)≤0`，返回 `NON_POSITIVE_EDGE`、建议 0。零方差优先于负期望判定，保证确定性。

固定 `ρ=0.25`（Quarter Kelly）。对任意候选 q，`μ_net(q)=μ−c(q,D_live)`，`F(q)=min(0.10,ρ×max(0,μ_net(q))/σ²)`。令 `B=min(E,0.10E,0.02D_live,0.01V24)`；`safe_max` 是区间 `[0,B]` 中满足 `q/E≤F(q)` 的最大 q。`F(q)` 非增，使用 60 次二分或精度 ≤ `$0.01` 的二分，最终**向下**取整到美分；`recommended=min(proposed,safe_max)`。返回每一道硬限值、绑定项、`μ`、`σ²`、建议 q 处的 `μ_net` 与 `F(q)`；建议为 0 时净期望字段为 `null`。历史均值仅是样本估计，负期望得 0 是合法结果。

### 3.3 严格因果 Walk-Forward

仅对用户当前选中的**单个 pool** 做日频模拟；`train_bars`、`test_bars`、成本参数在运行前固定，不按全期收益调参。UTC 日 d 有效 K 为 `(O_d,H_d,L_d,C_d,V_d)`，其中 `O,C>0`、`V>0`，日内收益 `r_d=C_d/O_d−1`。缺 K、零量或无效价的日子不可交易，权益保持现金并计数；不能以前收盘价填补成可交易日。若 t 日缺 K，则 t 收盘不能生成 t+1 的信号。

**信号**：在 t 日 K 完成后，仅用截至 t 的最近 `train_bars` 根有效日 K 的 `r_i` 估 `μ_t,σ²_t`；样本首尾跨度不得超过 `ceil(1.5×train_bars)` 个日历日。用已知 `V_t` 得 `D_t=0.10V_t`，以当时自身权益按 §3.2 同样的 Kelly 公式和硬护栏求 `q_t^guard`：回测以 `train_bars` 代替计算器固定的 60，以 `V_t` 代替 `V24`。历史不足、零量、零深度、负净期望或冷却期则 `q_t^guard=0`。有基准计划或 Guard 有效训练窗时，标 `signal_asof_day=t`；只有实际用于估计的训练窗才填写 `train_start_day` 和 `train_end_day=t`。信号只读取 t 日及以前的行情。

**执行**：t 收盘后预定 t+1 开盘买入、同日收盘卖出。先封存两组计划名义额，再读取执行日 OHLCV。逐点用 `baseline_planned_position_usd` 和 `guard_planned_position_usd` 保存封存计划，包括执行日不可交易的情况。执行日 K 完整有效时才模拟成交，`baseline_position_usd` 和 `guard_position_usd` 为实际成交名义额，未成交记 0。拟满仓基准 `q_t^base=E_t^base`，Guard 使用动态 `q_t^guard`，两者使用同一 `D_t`、费率、点差及成本函数。权益分别更新为

`E_(t+1)=max(0, E_t+q_t×[C_(t+1)/O_(t+1)−1−c(q_t,D_t)])`。

若 `D_t≤0`，两者都不成交、权益不变；权益归零后永久 `BANKRUPT`、仓位 0。基准 `q_t^base>0.20D_t` 时仍按公式计算**外推压力情景**，但计 `baseline_extrapolated` 并在图表标明“超出冲击模型可信区，不能解释为真实成交价格”。两条策略的回测成本必须同口径。其一日开盘买、收盘卖的假设会漏掉隔夜持仓风险，也须写在界面。

`[start_date,end_date)` 是 OOS 日期范围，provider 还须向前读取足够的训练 K；`end_date` 不得晚于当前 UTC 日期。按 Solana 的 **24/7 UTC 日历**顺序切折，每 `test_bars`（默认 20）个日历日一折，缺 K 日照计，保留不足一折的尾段。每个决策点向前滚动训练，前一折已经发生的行情可进入后一折训练。不得随机切分或用全期统计标准化。至少要有 `train_bars` 根先行有效 K、`test_bars` 个 OOS 日历日和 2 根有效 OOS K，否则返回 422 `INSUFFICIENT_HISTORY`。每折的 `test_start/test_end` 含首尾，`train_start/train_end` 取该折首个测试日所用的 Guard 训练窗。首个测试日无有效训练窗时，两项均为 `null`，包括首折的这种情况。

**基准深度核验**。实际基准成交日记录 `baseline_depth_usd=D_t` 和 `baseline_at_or_above_depth_threshold=(q_t^base≥0.20D_t)`，未成交日分别为 `null` 和 `false`。折内及全期 `baseline_depth_check` 分别汇总实成交名义额 `executed_notional_usd=Σq_t^base` 和对应深度 `available_depth_usd=ΣD_t`。`threshold_met` 在 `ΣD_t>0` 且 `Σq_t^base≥0.20ΣD_t` 时为真，等于阈值也达标。外推计数仍只累计实成交且严格 `q_t^base>0.20D_t` 的日期。

### 3.4 HWM 止损状态机与指标

Guard 有 `H_global`（全期回撤报告，永不重置）和 `H_risk`（触发暂停，可重置）。初始 `E_0=H_global=H_risk=initial_capital`，状态 `ACTIVE`。每个 OOS 日收盘先更新两水位为 `max(H,E)`，再算 `dd_risk=1−E/H_risk`。若 `ACTIVE` 且 `dd_risk≥0.15`，该日已发生亏损**不能倒改**；从下一 UTC 日起连续 5 个日历日 `COOLDOWN`、`q=0`。第 5 个冷却日收盘后重置 `H_risk=E`，下一日恢复 `ACTIVE`；`H_global` 不变。缺 K 日仍计入冷却日，但不生成新信号。若 `E=0`，永久 `BANKRUPT`；水位为 0 时不得做除法。基准无 HWM。

每日 OOS 权益序列包括无交易/冷却日。组合日收益 `g_d=E_d/E_(d−1)−1`；若上一日 E 已为 0，则后续 `g_d=0`。`Sharpe=√365×mean(g)/sample_std(g)`，无风险利率取 0；OOS 日少于 2 或标准差 `≤10⁻¹²` 时 Sharpe 为 JSON `null`，UI 显示“不可定义”。`max_drawdown=max_d[1−E_d/H_global,d]`，`H_global,d=max_{j≤d}E_j`。另报期末净值、总收益、交易/缺 K/零量/冷却日数及基准外推次数。所有中间量校验有限性；输入非有限/越界返回 422，上游无效值返回明确错误或零建议，任何输出不得包含 `NaN/Infinity`。

**超额收益**按 Guard 收益率减 Baseline 收益率。逐日 `excess_daily_return=g_guard,d−g_baseline,d`，逐点累计 `excess_total_return=(E_guard,d−E_baseline,d)/E_0`。逐折返回两组折末权益和 `baseline_return/guard_return`，每组折收益为折末权益除以该组折前权益再减 1，折前权益为 0 时该组折收益记 0。折级 `excess_return` 为这两组折收益之差，全期 `metrics.excess_return=(E_guard,end−E_baseline,end)/E_0`。`guard_state` 记录该日执行状态，回撤触发日仍为 `ACTIVE`，Guard 收盘归零当天及以后为 `BANKRUPT`。

## 4. API & Dashboard Contract

### 4.1 FastAPI 路由

LT-07 验收下表五个 `/api/*` 路由，以及 FastAPI 提供的 `/openapi.json` 和 `/docs`。`GET /` 的三页签页面在 LT-08 验收，见 §4.2。

业务 API 返回 `application/json`。金额为十进制字符串，UTC 时间为 ISO 8601 `Z`，指标为有限 JSON number 或 `null`。错误统一 `{ "error": { "code": "...", "message": "...", "retry_after_s": null } }`，其中 `retry_after_s` 为整数或 `null`，不得返回上游请求头或密钥。

| 路由 | 入参 | 200 返回结构 | 错误 |
| --- | --- | --- | --- |
| `GET /api/health` | 无 | `{status:"ok"或"degraded", mode:"live"或"fixture", key_configured:bool, provider_reachable:null或bool}`；不触发上游请求。 | 无 |
| `GET /api/pools` | `view=top\|new\|search\|mint`；search 时 `query` 必填 2–80 字符；mint 时 `mint` 必填；`page=1..10` | `{items:PoolSnapshot[],page:int,view:string,skipped_invalid_rows:int,source:SourceMeta}`；mint 视图计算跨池价格差。top/new/search 默认 selected mint 为 base，用户可在详情中改选；不能把 symbol 当唯一地址。 | 422 参数；404 mint 无池；503 上游 |
| `GET /api/pools/{pool_address}` | path pool；query `selected_mint` 必填 | `{pool:PoolSnapshot,source:SourceMeta}`；确认 mint 与 base/quote 地址精确匹配。 | 422 mint 不匹配；404 pool；503 上游 |
| `POST /api/risk/quote` | `RiskRequest`，`proposed_usd≤capital_usd` | `RiskResult`；零储备、零方差、负期望、过期快照等为 200 + 明确 status + 零仓位；`hard_limits_usd` 五项，所有假设带版本。 | 422 参数；404 pool；503 key/限频/上游且无快照 |
| `POST /api/backtests/walk-forward` | `BacktestRequest`，`end_date>start_date`、`end_date≤当前 UTC 日期` 且跨度≤730 日 | `BacktestResult`；至少 `train_bars` 根先行有效 K、`test_bars` 个 OOS 日历日和 2 根有效 OOS K。 | 422 参数/历史不足；404 pool；503 上游 |

下游 `ErrorDetail.code` 按 §2.3 的固定枚举返回。`VALIDATION_ERROR`、`MINT_MISMATCH`、`INSUFFICIENT_HISTORY` 对应 HTTP 422，`POOL_NOT_FOUND` 对应 HTTP 404，`UPSTREAM_NOT_CONFIGURED`、`UPSTREAM_AUTH`、`UPSTREAM_PLAN`、`UPSTREAM_RATE_LIMIT`、`UPSTREAM_UNAVAILABLE`、`UPSTREAM_BAD_DATA` 对应 HTTP 503。未捕获的服务端异常返回 HTTP 500 和 `INTERNAL_ERROR`，沿用原错误信封，使用固定安全消息，`retry_after_s` 为 `null`。上游 429 尽可能回传 `retry_after_s`。上游 401/403 的响应不回传 key。pool 和 mint 路径先校验 Solana base58 地址语法，再拼接固定 CoinGecko 根地址。

`source.snapshot_age_s` 按 §2.3 返回有限、非负的 JSON number。

`BacktestResult` 按 §2.3 返回 `points`、`metrics`、`folds`、`counts`、`baseline_depth_check`、`assumptions`、`warnings` 和 `source`。其中

- `points[]` 带计划仓位、实际成交名义额、逐日及累计超额、单日基准深度和 20% 阈值布尔值；每个 `fold_id` 对应 `folds[]` 中的一折。
- `metrics` 包含 `baseline` 和 `guard` 两组指标对象，每组有 `final_equity_usd`（十进制字符串）、`total_return`（有限 number）、`sharpe`（number/null）和 `max_drawdown`（0–1 number）；另含全期 `excess_return`。
- `folds[]` 包含折号、可空的训练起止日期、测试起止日期、测试日数、两组折末权益、两组折收益、折超额和折内 `baseline_depth_check`。
- 全期及每折的 `baseline_depth_check` 均返回 `executed_notional_usd`、`available_depth_usd` 两个非负十进制字符串及 `threshold_met` 布尔值，按 §3.3 在实成交日汇总。逐日阈值及聚合阈值包含等号，`baseline_extrapolated` 保持严格大于阈值的成交日计数。
- `counts` 包含 `baseline_executed`、`guard_executed`、`no_candle_days`、`zero_volume_days`、`cooldown_days` 和 `baseline_extrapolated` 六个非负整数。无可用 K 线，包括缺失、冲突重复和有限但无效的 K 线，计 `no_candle_days`；价格有效且成交量为零的 K 线计 `zero_volume_days`。两项互斥，均可与冷却日计数重叠。

`assumptions` 必含 `model_version="depth_proxy_v1"`、`depth_fraction=0.10`、`max_depth_fraction=0.02`、`max_volume_fraction=0.01`、`fractional_kelly=0.25`、`portfolio_cap=0.10`、`hwm_trigger=0.15`、`cooldown_days=5`、`fee_bps`、`spread_bps` 及 fee/spread 来源。风险响应同样返回其所用的这些键。

示例风险请求（占位地址不是可查询资产）：

```json
{
  "pool_address": "<pool-base58>",
  "selected_mint": "<mint-base58>",
  "capital_usd": "10000.00",
  "proposed_usd": "500.00",
  "spread_bps": "50"
}
```

### 4.2 单页交互

LT-08 的 `GET /` 返回单页 HTML，包含三个页签和 §1 规定的固定署名。

- 原生 HTML/CSS/JS 加 SVG 或本地静态图表库即可，无 Node/重型构建链。浏览器只调用本站 `/api/*`，绝不直连 CoinGecko。客户端做基本输入校验，服务端独立重复校验。
- 扫描选中 pool 后将 `pool_address + selected_mint` 传给计算器/回测；同 symbol 不同 mint 必须显示完整地址供选择。可直接粘贴 mint 查池子，但不能把 tokenized-stock 名称匹配写成官方认证。
- 计算器列出四道硬上限、Kelly 上限、费率来源、点差假设、`status` 和数据时间。拟单冲击超模型范围、快照过期或深度无效时用醒目原因代替“安全”提示。
- 回测提交防重复点击并有加载态；两线共用 UTC 日历轴，缺 K 日为平线并标缺口；指标旁展示折段、冷却日、成本假设、基准外推次数。Sharpe `null` 显示“不可定义”，不能显示 0 代替。
- 三模块在正常、空态、错误态和 fixture 态都执行 §1 的可见署名。`fixture` 页首必须醒目写“模拟数据”；格式化仅影响展示，不改变 API 精度。

## 5. Acceptance Tests

Antigravity 用注入的 provider/fixture 编写并运行以下 Pytest，默认 `pytest` 可**完全断网**。DeepSeek 对照结果审计四条红线：密钥及 Git 历史、未来函数、除零/非有限值、行情界面署名。用例名可调整，断言不可省略。

| # | 建议 Pytest 用例 | 可机测断言 |
| --- | --- | --- |
| 1 | `test_fixture_without_key_or_network` | fixture 模式无 key、网络被 monkeypatch 为失败时，三模块仍可调用，响应与 UI 标 `fixture`。 |
| 2 | `test_live_missing_key` | live 无 key 时行情请求 503 `UPSTREAM_NOT_CONFIGURED`；health 不暴露 key。 |
| 3 | `test_no_hardcoded_api_key` | 静态扫描业务源码与前端，无 key 值、私钥常量、`x_cg_pro_api_key` URL 参数；请求头值只能来自环境变量；DeepSeek 另扫 Git 历史。 |
| 4 | `test_scan_maps_official_schema` | 官方形状 fixture 精确映射 `volume_usd.h24`、`reserve_in_usd`、base/quote mint、pool 地址；单条脏数据被跳过并计数。 |
| 5 | `test_duplicate_symbol_separate_mints` | 相同 symbol 的不同 mint 不合并；所选 mint 必须属于所选 pool。 |
| 6 | `test_negative_or_missing_reserve` | 负/空储备标无效；risk 返回 `NO_LIQUIDITY` 和零仓位，不出现 NaN/除零。 |
| 7 | `test_dispersion_not_bid_ask` | 不足 2 个合格池为 null；多池按中位数公式算，且不自动代入 `spread_bps`。 |
| 8 | `test_pool_fee_fallback_override` | `pool_fee_percentage` 正确换算 bps，空值使用 30 bps 并标 assumed，override 优先；回测仅用请求费率。 |
| 9 | `test_zero_volume_blocks_position` | `V24=0` 或历史 `V_t=0` 时仓位 0、权益不变、计数正确。 |
| 10 | `test_zero_variance_blocks_kelly` | 60 个相同收益样本返回 `ZERO_VARIANCE`、零仓位、有限 JSON。 |
| 11 | `test_non_positive_edge_blocks_kelly` | `μ≤2f+s` 时返回 `NON_POSITIVE_EDGE`、建议 0。 |
| 12 | `test_kelly_root_and_hard_caps` | `safe_max/E≤F(safe_max)` 且满足四道硬限；未被硬限绑定时向上加 1 美分应违反 Kelly 不等式。 |
| 13 | `test_position_monotonicity` | 固定样本下增加费率/点差或降低 R 不会增加安全上限。 |
| 14 | `test_proposed_exceeds_depth` | 拟单 `q>D` 返回冲击 null 与 `OUTSIDE_IMPACT_DOMAIN`；建议仍≤`0.02D`。 |
| 15 | `test_cache_hit_and_singleflight` | TTL 内重复及并发同 key 查询均只调用上游一次。 |
| 16 | `test_cache_expiry_and_mode_isolation` | TTL 到期重取，fixture 与 live 缓存互不命中，query 不同不共用缓存。 |
| 17 | `test_429_retry_after_and_stale` | 429 最多重试一次；旧扫描快照标 stale；超过 120 秒的快照不产生非零风险建议。 |
| 18 | `test_ohlcv_page_boundary` | 用最早时间戳减 1 分页，去重升序；多页能覆盖请求日期。 |
| 19 | `test_incomplete_candle_excluded` | UTC 今日进行中 K 不进入训练和图表；`before_timestamp` 含完整区间的陷阱被过滤。 |
| 20 | `test_missing_candle_no_synthetic_trade` | 缺日/零量日无成交、权益保持并计数，不拿填空 K 生成信号。 |
| 21 | `test_future_mutation_does_not_change_prior_signals` | 只改 t+1 OHLCV，t 日信号、仓位、训练统计、历史深度和入场决策逐字段不变；t+1 已实现 P&L 可变化。 |
| 22 | `test_next_day_execution_alignment` | t 收盘特征只作用于 t+1 开盘至收盘；改 t 收盘不改 t 日已执行仓位。 |
| 23 | `test_baseline_same_cost_model` | 相同 q/D 时基准与 guard 成本一致；基准 q 等于自身当期权益，超过 `0.20D` 计外推。 |
| 24 | `test_hwm_trigger_cooldown_reset` | 首次 `dd_risk≥15%` 后仅从下一日起 5 个 UTC 日仓位 0，第 6 日可恢复；风险水位重置、全局水位不重置。 |
| 25 | `test_sharpe_drawdown_edge_cases` | 常数净值 Sharpe 为 null、MDD=0；归零后无负权益/NaN，MDD=1。 |
| 26 | `test_attribution_all_tabs_states` | 三模块在正常/空态/报错/fixture 均渲染精确 `Data by Coingecko API`；链上数据旁有 GeckoTerminal 署名。 |
| 27 | `test_input_upstream_json_finiteness` | NaN、Infinity、负价/负量、错 mint、日期倒置返回明确 422/503；所有 200 可由严格 JSON parser 解析。 |

验收门槛：上述用例全部通过；断网 fixture 模式三模块可操作；live key 仅在后端；DeepSeek 确认四条红线并记录模型假设。若实际端点字段或账号权限不符，先由 Codex 更新 SPEC，再由 Antigravity 调整实现，不得用静默 mock、删测试或改公式规避。
