# TailGuard

TailGuard helps traders size hypothetical orders in Solana long-tail DEX pools and compare them with pools for tokenized stocks such as SPYx or NVDAx. Full exposure can incur substantial price impact, and naïve Kelly sizing can overstate the edge by ignoring trading costs. TailGuard estimates round-trip costs before applying Quarter Kelly, then tests the resulting exposure rule against a full-exposure baseline.

[GitHub](https://github.com/koutang17/tailguard) · **[Live Demo](https://tailguard-production.up.railway.app)** · **[Demo Video](https://github.com/koutang17/tailguard/releases/tag/v1.0.0)** ([MP4](https://github.com/koutang17/tailguard/releases/download/v1.0.0/tailguard-demo.mp4), [Watch on X](https://x.com/haidiyue88/status/2131453206547059115)) · [Architecture and protocol](.collab/SPEC.md) · [External audit](.collab/AUDIT.md) · [Judging matrix](docs/JUDGING_MATRIX.md)

Built for the Trading & Financial Markets track of the Long Tail CoinGecko API Hackathon on Solana.

## What to inspect

1. **Pool scanner and Kelly quote.** Browse top and new pools, search, or look up a mint. Inspect reserves, 24-hour volume, and cross-pool price dispersion. Select an exact pool and token side to see the proposed impact, cost assumptions, binding limits, and recommended USD size.
2. **Walk-forward and high-water-mark (HWM) backtest.** Compare full exposure with TailGuard on the same pool and fee assumptions. Inspect daily equity and planned positions, global maximum drawdown, Sharpe, fold windows, cooldowns, execution counts, and baseline extrapolation counts. Actual daily positions are available in the API response.
3. **Tokenized-stock and long-tail comparison.** Try SPYx or NVDAx alongside TGMICRO or GAPPY under a shared configuration. When sample symbols cannot be resolved in live mode, the dashboard can show an explicitly labeled liquidity comparison. Verify the pool address and mint before interpreting a symbol match.

## Architecture

```text
Browser at / (vanilla HTML, CSS, JavaScript and SVG)
  -> FastAPI (OpenAPI /openapi.json, interactive docs /docs)
       GET  /api/health
       GET  /api/pools
       GET  /api/pools/{pool_address}
       POST /api/risk/quote
       POST /api/backtests/walk-forward
     -> pool / OHLCV client -> CoinGecko Analyst Onchain API or local fixtures
     -> cost-aware risk engine and causal backtest engine
```

The dashboard serves its own assets without a CDN or frontend build. It renders the backend's risk and backtest results. The server handles upstream credentials, rate limits, caching, and data validation.

### How the model works

- **Depth and impact.** For live reserves `R`, modeled depth is `D_live = 0.10R`. A backtest uses `D_t = 0.10V_t`, with completed day `t` volume `V_t`. For USD order size `q`, one-way impact is `q/D` and round-trip cost is `c(q,D) = 2q/D + 2f + s`, where `f` is the one-way fee and `s` is the assumed round-trip spread, both expressed as rates. Proposed live impact is unavailable for `q > D_live`. Executed baseline orders with `q > 0.20D_t` are counted as extrapolations.
- **Cost-aware size.** The live estimate uses the last 60 qualifying completed candles, with mean intraday return `mu` and sample variance `sigma²`. With `rho = 0.25`, a candidate must satisfy `q/E ≤ min(0.10, rho × max(0, mu − c(q,D))/sigma²)` and `q ≤ min(E, 0.10E, 0.02D, 0.01V24)`. The solver uses 60 bisection steps over whole cents and recommends the smaller of the requested amount and the feasible maximum. A stale cache fallback or snapshot older than 120 seconds yields `STALE_DATA` and zero recommended size.
- **Causal comparison.** The backtest takes an explicit `as_of_utc`. Completed information through day `t` fixes the next day's order before the engine reads day `t+1` prices or volume. The future-candle Canary tests verify that mutating those candles cannot rewrite earlier decisions. A 15% drawdown from the Guard's risk high-water mark freezes new exposure for the next five UTC calendar days. Equity at zero enters permanent `BANKRUPT` status.

Reserves and volume are depth proxies. Orders, fees, and results are simulated, and the model does not capture executable pool depth, price routing, network fees, or overnight risk. The [judging matrix](docs/JUDGING_MATRIX.md) gives the exact calculations and verification commands.

## Run locally

From the repository root, use Python 3.12 and a new virtual environment. Installation needs access to the dependency packages. The fixture server and tests can run offline after installation.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
DATA_MODE=fixture TAILGUARD_DISABLE_DOTENV=1 python -m uvicorn src.api.asgi:app --host 127.0.0.1 --port 8000
```

Open [the dashboard](http://127.0.0.1:8000/) or [API docs](http://127.0.0.1:8000/docs).

PowerShell equivalent for fixture mode:

```powershell
py -3.12 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -e '.[dev]'
$env:DATA_MODE = 'fixture'
$env:TAILGUARD_DISABLE_DOTENV = '1'
& .\.venv\Scripts\python.exe -m uvicorn src.api.asgi:app --host 127.0.0.1 --port 8000
```

**Live mode.** In a separate terminal, provision a CoinGecko Analyst credential in the backend environment as `COINGECKO_API_KEY`. For local development you can copy [`.env.example`](.env.example) to a new ignored `.env` file and replace its placeholder privately. When using that file, leave `TAILGUARD_DISABLE_DOTENV` unset. The backend also accepts `COINGECKO_PRO_API_KEY` as a fallback.

```sh
DATA_MODE=live python -m uvicorn src.api.asgi:app --host 127.0.0.1 --port 8000
```

A missing live credential makes data requests return 503 with `UPSTREAM_NOT_CONFIGURED`. The health route remains readable and reports configuration state without contacting CoinGecko.

### A short fixture walkthrough

In the scanner, search for **TGMICRO** and turn off the long-tail display filter if needed to reveal its thin pool. Open the pool's detail row, then use the Kelly quote at **$10,000 capital**, **$500 proposed size**, and **50 bps spread**. Inspect the thin depth, the `OUTSIDE_IMPACT_DOMAIN` flag, and the size recommendation.

Open the second tab with the selected pool. Use **Aug 1, 2026 to Dec 2, 2026 UTC**, with the end excluded, and **30 training bars / 20 test days**. Inspect planned sizes, execution counts, the fold results, and the HWM band. In the third tab, compare **SPYx and TGMICRO**, then switch the long-tail example to **GAPPY** to see missing and zero-volume history. The dates refer to fixed demo fixtures.

## Docker and hosted deployment

```sh
docker build -t tailguard .
docker run --rm -p 8000:8000 -e DATA_MODE=fixture tailguard
```

- **Railway:** Create a service from the repository with the root [Dockerfile](Dockerfile). Set service variables `DATA_MODE=live` and the CoinGecko credential, and configure `/api/health` as the health check. The image entrypoint honors the platform's `PORT`. [Railway Dockerfile setup](https://docs.railway.com/builds/dockerfiles) · [Railway health checks](https://docs.railway.com/deployments/healthchecks).
- **Render:** Deploy the [Blueprint](render.yaml), which declares a Docker web service, live mode, and `/api/health`. Supply the credential in the service dashboard. The Blueprint marks it `sync: false`. [Render Blueprint reference](https://render.com/docs/blueprint-spec).

Keep credentials in the provider's server-side variables. To host a fixture-only demo, set the service to `DATA_MODE=fixture` and omit credentials. `GET /api/health` checks process readiness, and a successful live `GET /api/pools?view=top` verifies upstream access.

## Reproducibility and live data limits

```sh
DATA_MODE=fixture TAILGUARD_DISABLE_DOTENV=1 python -B -m pytest -v -p no:cacheprovider
```

- **Offline evidence:** 144 passing tests on the release baseline, including 25 resilience cases and 7 deployment cases. The independent external audit recorded **PASS · LT-10** with **Blocker 0 / Major 0 / Minor 0**. [Audit findings](.collab/AUDIT.md#latest-verdict).
- **Historical smoke:** One local live-mode FastAPI `TestClient` run recorded HTTP 200 on all five business routes. Its cold-to-warm cache sample was **769 ms → 3.8 ms**, a **202.4× latency ratio** in that run. These local measurements do not establish hosted latency or throughput.
- **Historical data:** CoinGecko's pool OHLCV endpoint permits up to 1,000 bars and a maximum six-month span per call, with older data paged via `before_timestamp`. Analyst and higher plans can reach back to September 2021 for pools tracked that far back. Start with roughly four months of out-of-sample dates on an established pool and allow earlier warmup history. A valid date range can still return **422 `INSUFFICIENT_HISTORY`** when the required usable history or sample size is missing. Invalid dates or a submitted span over 730 days return **422 `VALIDATION_ERROR`**. [CoinGecko Pool OHLCV API](https://docs.coingecko.com/reference/pool-ohlcv-contract-address).

## Repository map

```text
src/api/                 FastAPI routes and ASGI entrypoint
src/data/                upstream client, parser, rate limiter and cache
src/risk.py              impact and Fractional Kelly sizing
src/backtest.py          walk-forward simulator and HWM state
src/web/                 offline-capable dashboard
fixtures/                reproducible pool and OHLCV datasets
tests/                   contract, integration, and failure-path coverage
docs/JUDGING_MATRIX.md    judge walkthrough and evidence
.collab/
  SPEC.md                architecture, formulas and protocol contract
  AUDIT.md               external audit record
```

## Credits

[Data by Coingecko API](https://www.coingecko.com/en/api) ·
[On-chain data powered by GeckoTerminal](https://www.geckoterminal.com)

Author: Nico ([@koutang17](https://github.com/koutang17)).
