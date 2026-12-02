# Audit Log

> 唯一写入者：DeepSeek。

## Latest Verdict

**PASS · LT-08 · 2026-12-03**

**单页前端 + 冻结 API 契约通过；开放计数：Blocker 0 / Major 0 / Minor 0。**

冻结工作树（非提交）：main `f34f75e58455a742059fe393dedbdff84626e19f`，SHA256：

- `.collab/SPEC.md` `B9DD213565EE59A867F3509EEA2CEC95D2F18225DCE2DFA9F7D09CD20A346512`（未改）
- `src/api/app.py` `24794E81417E132F4EAF7C7B3043A12A2F1803DD1D72EF565B194DE19A91F028`
- `src/web/index.html` `72FD9D08AF95ED6451B0F6BFCEEE1C9391999F539DC354D1E8AB849894EC1E38`
- `src/web/styles.css` `1C40CB856750766EBFC392DB1B811A2250386DBE26A0D1E5D33EC4FBE9A8E97D`
- `src/web/app.js` `0F8F5F4D99BA2328374CA88B1AB2B448790958C0851B89B97043682C0A408CD1`
- `tests/test_web.py` `6C2C5219A5FE015480319B624EB6FB13D0A30ADF58F5D9C39BF3EDAD495502F8`

项目 `.venv` 断网全量 **105/105 通过**（102 旧 + 3 web；18.94 s 见 Codex，本机复跑 14.05 s）。未改业务/测试/SPEC/环境/Git，未读真实 `.env`，未回显 Key。

## 4-Point Redline Checklist

| # | 红线 | 状态 | 证据 |
|---|------|------|------|
| 1 | 前端/API 无 Key 泄露、DOM XSS 安全 | 通过 | web 资产无 `innerHTML`/`outerHTML`/`insertAdjacentHTML`/`document.write`/`eval(`/`new Function`；API 错误/池字段/错误消息全部 `textContent`；错误文本即使含 HTML 也不执行；JS 仅相对 `fetch` 本站 API；OpenAPI/错误体无 Key。 |
| 2 | 无未来函数 / 无公式克隆 / 无 LT-09 | 通过 | 前端只提交 `/api/risk/quote` 并绘制后端 `proposed_impact_bps`；无本地点差/冲击/往返成本/20% 公式；采样 q 仍由后端逐个报价；Tab2/3 仅 `LT-09 占位`；OpenAPI paths 仍恰 5，risk/backtest/schemas 未改。 |
| 3 | null / 有限 JSON / 精度 | 通过 | `fmtScalar/fmtUsd/fmtBps/fmtPct` 对 null/undefined/NaN/Infinity 统一 “—”；`proposed_impact_bps=null` 不绘图；Sharpe null 显示不可定义；金额字符串原样提交，显示仅格式化；0.009 本金边界无采样四舍五入造超额 q。 |
| 4 | 行情/回测署名 | 通过（错误 UI 也含署名） | 页首、三模块、表格/图表、三个错误盒、Tab2/3、页脚均有精确 `Data by Coingecko API`；链上数据旁 `On-chain data powered by GeckoTerminal`；fixture 页首 “模拟数据”；STALE/空/加载/错误/fixture 均保留。 |

## UI / DOM / Contract Verification

| 项目 | 冻结版证据 |
|---|---|
| 入口/静态/OpenAPI | `GET /` 200 HTML；`/static/tailguard/styles.css`、`app.js` 200 且 content-type 正确；`/openapi.json` 200，paths 仍恰 5；`/docs` 200；`/redoc` 404。 |
| XSS | 静态扫描无危险 sink；错误 code/message/retry、pool/symbol/mint、flags、binding limits 全部 `textContent`；URL 用 `encodeURIComponent`/`URLSearchParams`；无外部脚本/字体/CSS。 |
| 页签/窄屏 | 3 个 ARIA tab 与 tabpanel 一一对应；Tab1 扫描+Kelly+SVG，Tab2/3 仅 LT-09 占位；640px 全页无横向滚动（Codex 浏览器实证 + CSS `overflow-x:clip`、table/tabs 局部滚动、KPI `min-width:0`/`overflow-wrap:anywhere`）；270.2703 bps 不溢出。 |
| 报价真实样本 | NVDAx 选中→同 Tab1 transfer；实际 API 返回 `proposed_impact_bps=270.270270…`，显示 `270.2703 bps`；main + recommended + 最多 4 个后端采样点；仅后端返回点绘制，null 点不补数；无 JS 重算。 |
| 采样冻结/清理 | `frozenBasePayload=Object.freeze(buildRiskPayload())`；采样用同一身份/费率/本金/点差；输入/选池变化 abort + seq + 清空旧图；超额拟单 422 后署名仍可见、旧图清空。 |
| 0.009 边界 | 采样只在 `cap>=0.01` 时启动；q 用 `Math.floor(v*100)` 向下取分、`floored>cap` 即弃、跳过与 proposed/recommended 重复点，不会因四舍五入产生 q>capital。 |
| 状态署名 | 加载（“正在加载…”）/空表/错误盒/STALE 徽标/fixture banner/health 状态均保留署名；三个模块和图表附近均可见精确文本。 |
| 错误/Retry | 4xx/5xx 使用统一 error 信封显示 code/message/retry_after_s；有限 retry 做倒计时但不自动重试；422/404/500/429/503 不泄露 raw input/key/path。 |
| API 未改写 | `src/api/app.py` 仅新增 `/static/tailguard` 与 `include_in_schema=False` 的 `GET /`；OpenAPI 5 paths、RiskResult/BacktestResult schema、risk/backtest 公式均未变；102 旧测试全过。 |
| 无 LT-09 | Tab2/3 只有占位 DOM 和 hook 地址，无 backtest/RWA 表单或 JS API 调用；无新增 OpenAPI 路由。 |

## Open Items

| 级别 | 状态 | 说明 |
|---|---|---|
| Blocker | 0 | 无 |
| Major | 0 | 无 |
| Minor | 0 | 无 |

## History — LT-07（前次 PASS，保留）

**PASS · LT-07 · 2026-12-03**；main 17d7723；102/102。FastAPI 五路由 + `/openapi.json` + `/docs` 全 200、paths 恰 5；429/503 Retry-After、ASGI/校验 raw input、500 INTERNAL_ERROR 不抛、45s stale 归零、稀疏/730 回测、lifespan 共享、严格 JSON、attribution 全部通过；开放 0/0/0。

## History — LT-06（保留）

**PASS · LT-06 · 2026-12-03**；main 14a7a76；94/94。双 Key/片段/反射、token_side/mint、cutoff/huge epoch、45s/121s/15m/24h 缓存、四池 E2E、严格 JSON、attribution；开放 0/0/0。

## History — LT-05-SPEC-CLOSE（保留）

**PASS · LT-05-SPEC-CLOSE · 2026-12-02**；SPEC CECEDE… 与 b27a59b 基线对齐，EquityPoint 17、FoldSummary 12（train 可空）、BacktestResult 8 等；83/83，开放 0/0/0。

## History — LT-05-FIX（保留）

**PASS · LT-05-FIX · 2026-12-02**；三项 Minor 关闭，高精度 Σq/ΣD Major 修复；730 日 37 折 0.612–0.645 s；LT-04 1,163 quote/180 cost/14,400 Kelly 与 b27a59b 0 diff。

## History — LT-05（保留）

原审计 `src/backtest.py`（7FF7…）、`tests/test_backtest.py`（7C02…）等；72/72。730 日 OOS、37 折（末折 10 日）0.874–0.957 s；因果/成本/超额/20%/HWM/破产/严格 JSON 复验；3 项 Minor 由 LT-05-FIX 关闭。

## History — LT-04（保留）

**PASS · LT-04 · 2026-12-02**；61/61。滑点/冲击/Kelly 精确有理数、60 次二分与向下美分、stale 拒仓、署名通过；回测/HTTP/UI 留后续。无未解决 Blocker/Major/Minor；后续逐折可见性、入场时序与 UI 署名已在 LT-05–LT-08 续验。
