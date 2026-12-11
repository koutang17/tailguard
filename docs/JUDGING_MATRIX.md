# TailGuard judging matrix

[GitHub](https://github.com/koutang17/tailguard) · [Quick start](../README.md#run-locally) · [Architecture and protocol](../.collab/SPEC.md) · [External audit](../.collab/AUDIT.md) · **[Live Demo](https://tailguard-production.up.railway.app)** · **[Demo Video](https://github.com/koutang17/tailguard/releases/tag/v1.0.0)** ([MP4](https://github.com/koutang17/tailguard/releases/download/v1.0.0/tailguard-demo.mp4), [Watch on X](https://x.com/haidiyue88/status/2131453206547059115))

| What to judge | What to check | Code and reproducible evidence |
| --- | --- | --- |
| CoinGecko and GeckoTerminal data depth | Follow Solana top and new pools, pool search, pools by mint, pool detail, and side-specific daily OHLCV. Select a pool and mint explicitly. The app shows reserve and 24-hour volume, and labels cross-pool price dispersion separately from the assumed spread. | [Upstream client](../src/data/client.py), [typed decoding](../src/data/parser.py), [fixture manifest](../fixtures/manifest.json). Run `python -m pytest -q tests/test_data_client.py tests/test_integration_core.py`. [CoinGecko Onchain API reference](https://docs.coingecko.com/reference/onchain-pools-overview). |
| Trade risk utility | Change proposed size and inspect the cost-adjusted recommendation, USD caps, assumptions, and reasons for zero exposure. Compare full exposure with TailGuard and use the same inputs across the tokenized-stock and long-tail pools. | [Risk engine](../src/risk.py), [dashboard](../src/web/app.js). Run `python -m pytest -q tests/test_risk.py tests/test_web.py`. |
| Math and avoidance of look-ahead | Follow `signal_asof_day`, the training window, and the sealed plans on the next execution day. Check the same cost function on both strategies, inclusive 20% depth checks, strict extrapolation counts, and the difference between the two high-water marks. | [Backtest](../src/backtest.py), [Canary and accounting tests](../tests/test_backtest.py). Run `python -m pytest -q tests/test_backtest.py -k "canary or future or hwm or depth"`. |
| Engineering and security | Confirm a rolling 30-request limit per minute including retries, a burst of 5, up to two concurrent upstream attempts, and pooling of duplicate requests. Observe cache freshness, bounded stale fallback and zero risk when stale. Verify structured errors, no credential exposure, strict JSON, and dashboard attribution. | [Limiter](../src/data/rate_limiter.py), [cache](../src/data/cache.py), [API](../src/api/app.py), [external audit](../.collab/AUDIT.md). Run `python -m pytest -q tests/test_resilience.py tests/test_config_and_security.py tests/test_api.py`. |
| Live demo and reproducibility | Run the keyless fixture walkthrough or use your own Analyst credential for live data. Compare cold and warm responses for the same request. The fixture path reproduces results without upstream access. | [Deployment files](../Dockerfile), [render.yaml](../render.yaml), [service entrypoint](../start.sh). Run `python -m pytest -q tests/test_deploy.py tests/test_web.py`, then try the smoke commands below. |

## Two to three minute walkthrough

1. In **Pool Scanner and Kelly**, search for **TGMICRO**. Turn off the long-tail display filter to expose the thin sample. Select its pool and mint, then quote **$500** against **$10,000** capital and **50 bps** spread. Check `OUTSIDE_IMPACT_DOMAIN` in the flags, the binding caps, and the recommendation. **NVDAx** demonstrates a deeper sample and the importance of choosing the correct mint.
2. In **Walk-Forward and HWM**, carry the same pool into **[2026-08-01, 2026-12-02) UTC** with **30 training bars, 20 test days**, **30 bps fee**, and **50 bps spread**. Move through the equity chart with the mouse or arrow keys to see planned positions and Guard state. Check execution counts and fold dates below the chart, and use the API for actual positions by day. Large simulated baseline orders can incur substantial modeled impact. The UI flags this as a stress extrapolation.
3. In **Solana RWA Comparison**, choose **SPYx** or **NVDAx** and **TGMICRO** or **GAPPY** with the same fixture window and costs. Inspect both the risk status and the baseline-versus-Guard metrics. GAPPY has missing and zero-volume days and can show null training dates. The dashboard displays the backend's results for both sides and can preserve one side's result if the other side fails.

The symbols and dates above refer to fixed data in the bundled fixtures. In live mode, check the actual pool and token identities, then use a well-tracked pool and an out-of-sample window of roughly four months with earlier training data. CoinGecko limits each pool OHLCV call to 1,000 bars and a six-month span. Analyst and higher plans can access older tracked history going back to September 2021 where available. Actual coverage depends on the pool and plan. [CoinGecko Pool OHLCV API](https://docs.coingecko.com/reference/pool-ohlcv-contract-address).

## Reference math and guards

### A. Execution cost and Quarter Kelly

```text
R         = pool reserve in USD
V24       = current pool 24h volume in USD
V_t       = volume in USD on completed day t
D_live    = 0.10 × R
D_t       = 0.10 × V_t
f         = one-way fee bps / 10,000
s         = round-trip spread bps / 10,000
I(q,D)    = q / D
c(q,D)    = 2I(q,D) + 2f + s
cost USD  = q × c(q,D)
r_i       = close_i / open_i − 1
mu        = mean(r_i)
sigma²    = sum((r_i − mu)²) / (n − 1)
mu_net(q) = mu − c(q,D)
F(q)      = min(0.10, 0.25 × max(0, mu_net(q)) / sigma²)
B         = min(E, 0.10 × E, 0.02 × D, 0.01 × V)
safe_max  = largest whole-cent q in [0,B] with q/E ≤ F(q)
recommended = min(proposed_usd, safe_max)
```

`E` is current equity and `V` is `V24` live or `V_t` in the backtest. Proposed impact is `10,000 × I(q,D)` in bps when within the proxy domain. If `q > D_live`, proposed impact is null and the result includes `OUTSIDE_IMPACT_DOMAIN`. This flag can accompany a valid sizing result. Fee overrides take precedence over the pool fee, then the 30 bps fallback. Historical simulation uses the configured historical fee and spread. The model's output describes hypothetical costs.

Live quotes use the 60 most recent completed valid candles with positive volume and a date span of at most 90 UTC days. When applicable, the unrounded Kelly boundary before portfolio, depth and volume caps is `0.25 × (mu − 2f − s) × E × D / (sigma² × D + 2 × 0.25 × E)`. The implementation compares exact quantities in 60 whole-cent bisection steps and returns the binding limits. With zero recommended size, expected net return at that size is null.

The zero-size status priority is `STALE_DATA` → `NO_LIQUIDITY` → `NO_VOLUME` → `INSUFFICIENT_HISTORY` → `ZERO_VARIANCE` → `NON_POSITIVE_EDGE` → `OK`. A stale cache fallback, a future snapshot, or a snapshot older than 120 seconds fails closed. Missing or invalid reserve gives no usable depth, and missing or nonpositive 24-hour volume blocks sizing. An unusable `D` prevents impact division and sizing, and zero equity prevents a new position. Variance at or below `1e-12` blocks the variance division, and `mu − (2f + s) ≤ 0` also yields zero.

### B. Causal execution and depth checks

- At close of UTC day `t`, use completed observations through `t` only. Guard uses the latest `train_bars` valid candles within `ceil(1.5 × train_bars)` days, with `D_t`, `V_t`, and its own equity. Baseline plans its own full equity. Both plans are sealed before reading day `t+1` OHLCV.
- On valid day `t+1`, simulate open-to-close execution against the same depth and cost function. For each strategy, `E_(t+1) = max(0, E_t + q_t × [close_(t+1)/open_(t+1) − 1 − c(q_t,D_t)])`. A missing or unusable candle, zero execution volume, or unusable prior-day depth prevents execution. The engine records planned and executed sizes separately. Missing data is not forward-filled.
- For actual baseline trades, the daily flag is `q ≥ 0.20D_t`. The baseline extrapolation count uses strictly `q > 0.20D_t`. The fold and full-run depth check uses executed days only and is true when `sum(D_t) > 0` and `sum(q) ≥ 0.20 × sum(D_t)`, including equality. No trades means the check is false.
- OOS dates are `[start_date,end_date)` on a 24/7 UTC calendar, partitioned into sequential `test_bars`-day folds (default 20), with a shorter last fold permitted. Displayed fold start and end are inclusive. Train through the prior day and keep the final result out of its own decision path. Require at least `train_bars` eligible warmup candles, `test_bars` OOS calendar days, and two valid OOS candles. Missing, conflicting or finite invalid candles count toward `no_candle_days`. Valid price bars with zero volume count toward `zero_volume_days`.

### C. High-water marks and reporting

Guard starts `ACTIVE`, with global and risk peaks equal to initial equity. At each close update each peak to the maximum of its prior value and current equity. When `1 − E/H_risk ≥ 0.15` while active, that day's return stays in the results. The next five UTC calendar days are `COOLDOWN` with zero Guard exposure, including days without candles. At the fifth close reset `H_risk` to current equity and resume `ACTIVE` the next day. Keep `H_global` throughout. Reaching zero equity causes permanent `BANKRUPT`; the baseline remains at zero once bankrupt and has no HWM cooldown.

For each strategy, daily equity return is `g_d = E_d/E_(d−1) − 1`, with zero for days after equity is already zero. Annualized Sharpe is `sqrt(365) × mean(g)/sample_std(g)` at a zero risk-free rate, or null with fewer than two observations or standard deviation at most `1e-12`. Maximum drawdown is `max(1 − E/H_global)` over the OOS dates. The positive starting capital keeps the global drawdown denominator valid. The bankruptcy path stops risk-peak and equity divisions when their denominators would be zero. Daily excess is `g_guard − g_baseline`, and cumulative normalized equity difference is `(E_guard − E_baseline)/E_0`. Fold excess is Guard's return minus baseline's return, each calculated using that strategy's equity entering the fold. A zero fold-entry equity gives that strategy a fold return of zero.

## Public API error contract

The server returns an error envelope with a fixed safe message. For example:

```json
{
  "error": {
    "code": "UPSTREAM_RATE_LIMIT",
    "message": "CoinGecko upstream rate limit exceeded.",
    "retry_after_s": 12
  }
}
```

| HTTP | Exact codes |
| --- | --- |
| 404 | `POOL_NOT_FOUND` |
| 422 | `VALIDATION_ERROR`, `MINT_MISMATCH`, `INSUFFICIENT_HISTORY` |
| 500 | `INTERNAL_ERROR` |
| 503 | `UPSTREAM_NOT_CONFIGURED`, `UPSTREAM_AUTH`, `UPSTREAM_PLAN`, `UPSTREAM_RATE_LIMIT`, `UPSTREAM_UNAVAILABLE`, `UPSTREAM_BAD_DATA` |

`retry_after_s` is an integer or null. A positive value is also returned in the HTTP `Retry-After` header. A successful **HTTP 200** risk result can carry a zero-size `status`, including `STALE_DATA` or `INSUFFICIENT_HISTORY`. A backtest that cannot meet minimum history or sample requirements receives **422 `INSUFFICIENT_HISTORY`**. Invalid user inputs, including non-finite values, reversed dates, an end beyond the current UTC date, or a date span over 730 days, receive **422 `VALIDATION_ERROR`**. Malformed or non-finite upstream data, when rejected, returns **503 `UPSTREAM_BAD_DATA`**. The server serializes JSON with `allow_nan=False`. Numeric outputs are finite or null, USD amounts are decimal strings, and timestamps are UTC.

## Shortest reproduction

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
DATA_MODE=fixture TAILGUARD_DISABLE_DOTENV=1 python -B -m pytest -v -p no:cacheprovider
DATA_MODE=fixture TAILGUARD_DISABLE_DOTENV=1 python -m uvicorn src.api.asgi:app --host 127.0.0.1 --port 8000
```

Open [the local dashboard](http://127.0.0.1:8000/). In a second terminal the following commands verify process mode and fetch a pool list:

```sh
curl -fsS http://127.0.0.1:8000/api/health
curl -fsS 'http://127.0.0.1:8000/api/pools?view=top'
```

For live reproduction, load your own Analyst credential through the backend environment. Stop the fixture server, activate the same virtual environment, and run:

```sh
DATA_MODE=live python -m uvicorn src.api.asgi:app --host 127.0.0.1 --port 8000
```

Repeat the two requests. `/api/health` does not contact CoinGecko. Check source mode and attribution on the pool result to verify live data access. [README deployment instructions](../README.md#docker-and-hosted-deployment) cover Docker, Railway and Render.

The release baseline passed **144 offline tests** (including 25 resilience cases and 7 deployment cases). The independent external audit recorded **PASS · LT-10** with **Blocker 0 / Major 0 / Minor 0**. In one historical local live-mode `TestClient` smoke, the five business routes all returned HTTP 200. A cold/warm cache sample in that run was **769 ms / 3.8 ms**, about **202.4×** for the ratio of those two local timings. This is a historical observation from a local process and does not measure hosted performance. [Audit findings](../.collab/AUDIT.md#latest-verdict).

[Data by Coingecko API](https://www.coingecko.com/en/api) · [On-chain data powered by GeckoTerminal](https://www.geckoterminal.com)
