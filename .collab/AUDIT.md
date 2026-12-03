# Audit Log

> 唯一写入者：DeepSeek。

## Latest Verdict

**PASS · LT-09 · 2026-12-03**

**Blocker 0 / Major 0 / Minor 0。** Codex 内部独立审计角色完成。Agent HUD 未监听，本项未由外部 DeepSeek Harness 执行。复验使用冻结源码、`.venv` 离线 TestClient 和 Node 内存 DOM，真实浏览器由 Trae 独立验真。

冻结工作树（非提交）基于 `406df2551511a53e7b0dff94a0bdbf8c5a2974f3`。SHA256 如下。

- `src/web/index.html` `89A8EC843273A9FDFBA6258361D9E68AB8CA9E0F947E09C8D2DB1C9289EC3A1B`
- `src/web/styles.css` `1B5389B682B9AE91931D783A300EEDD10DA17393BFC6EE4A4435AC10180C527C`
- `src/web/app.js` `D3678F3E6F8167444B32F9FACD214561ECE10366D9E6B52BD150DFC98B8B34C1`
- `tests/test_web.py` `0A58EDAEEDA685E9F971378A7BEB4C9636D1455171F9BB77F3A213C662FD2708`
- `.collab/SPEC.md` `B9DD213565EE59A867F3509EEA2CEC95D2F18225DCE2DFA9F7D09CD20A346512`（未改）
- `src/api/app.py` `24794E81417E132F4EAF7C7B3043A12A2F1803DD1D72EF565B194DE19A91F028`（未改）

项目 `.venv` 全量离线 **112/112**，耗时 7.98 秒，保留 1 条既有 Starlette 弃用提示。`node --check src/web/app.js`、内存 DOM 复验和 `git diff --check` 通过。全程未读真实 `.env`、未使用真实凭据或外网、未操作浏览器、未提交。

### LT-09 四项红线复核

| 红线 | 证据 |
|---|---|
| 密钥与 DOM 安全 | 冻结四文件和 9 个可达提交、81 个唯一 blob 完成定向扫描，未见已跟踪敏感文件或未解释候选。网页只向本站 API 发请求。Node 注入被动 HTML 标记后，warning 与池符号只产生文本，错误消息映射为固定文案。 |
| 因果与前端公式 | OpenAPI 仍仅 5 个 `/api/*` 路径。回测只提交 `initial_capital_usd`，别名返回 422。图表、HWM 状态、聚合回撤、冷却天数及严格外推计数均直接读后端字段，页面只做视觉坐标和格式转换。Tab3 同参调用两个不同池的后端接口并展示其直接返回值。 |
| 有限数与边界 | 四个真实 fixture 池同参均为 200，每池 123 个 UTC 日点、7 折。DIRTY 第 6 折的训练起止日期同时为 `null`。日/折结果、Sharpe `null`、缺 K 与 HWM 分类按字段渲染。404、422、503 使用固定错误信封，Retry-After 仅提示手动重试。 |
| 可见署名 | 页签、图表、状态、动态对照卡和错误模板保留 `Data by Coingecko API`，链上数据区域同时保留 GeckoTerminal 署名。fixture 显示“模拟数据”，live 样例缺失时回退为按储备对照，不把备选显示成 RWA 样例。真实浏览器可见性由 Trae 独立验真。 |

### LT-09 缺陷关闭与复验

| 级别 | 缺陷与确认 | 状态 |
|---|---|---|
| Major | 初版健康请求晚返回 `fixture` 时会重写 Tab2/Tab3 的日期默认值，旧运行仍可写回，造成表单日期与结果不符。最终版锁定两页已提交或从对照继承的日期。内存 DOM 复验覆盖两页各自在运行中和成功后收到健康响应，共 4/4，Tab2 重置仍返回 fixture 默认区间。另验证旧 503 乱序返回不覆盖新结果。 | 已修复 |

另复验 live 流动性双侧同参、四柱、STALE 与从对照卡转入回测台时的 pool/mint 和参数继承。无开放问题。

## History — LT-08（保留）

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
