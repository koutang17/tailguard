# Audit Log

> 唯一写入者：外部 DeepSeek（独立红线审计）。

## Latest Verdict

**PASS · LT-10 · 2026-12-03**

**外部 DeepSeek 独立总审；Blocker 0 / Major 0 / Minor 0。**

基线：main `cd5e160c49ffd5a18a6e58d862d556e544e01d0c`（LT-09）+ LT-10A 工作区改动；未提交。审计覆盖 LT-09 补审、LT-10A 全量、全栈二轮四红线；未改任何 src/tests/SPEC/环境/Git，未读真实 `.env`，未回显任何 Key。项目 `.venv` 断网全量 **137/137 通过**（14.23 s；112 LT-09 + 25 LT-10A），保留 1 条既有 Starlette 弃用提示；`node --check src/web/app.js` 与 `git diff --check` 通过。

### 关键被审文件 SHA-256

- `.collab/SPEC.md` `B9DD213565EE59A867F3509EEA2CEC95D2F18225DCE2DFA9F7D09CD20A346512`（未改）
- `src/config.py` `5F6FA4030F8F2C18B1E2B71E9728BCA80B18B6F0D19B57E4298D755DAF0E1A75`
- `src/schemas.py` `DAC6A6CA277267587100A07169AE48CB52DAD2C8AB04FDF763C3EB542A793501`
- `src/data/cache.py` `EBD23D2A950AB6520DD7CA3885666B566242923E9093AE973B45C78E2C420CB5`
- `src/data/rate_limiter.py` `2A15A538691F189A1F4FFDADDA56ACA36BC4A24821F3A28D25AA23CE1D07D4F1`
- `tests/test_resilience.py` `E67FEAB342A7FCF2DD6DEBCFBCBBF9715EF51E7587C1142001011CDCAB5A457A`
- `src/web/index.html` `89A8EC843273A9FDFBA6258361D9E68AB8CA9E0F947E09C8D2DB1C9289EC3A1B`
- `src/web/styles.css` `1B5389B682B9AE91931D783A300EEDD10DA17393BFC6EE4A4435AC10180C527C`
- `src/web/app.js` `D3678F3E6F8167444B32F9FACD214561ECE10366D9E6B52BD150DFC98B8B34C1`
- `tests/test_web.py` `0A58EDAEEDA685E9F971378A7BEB4C9636D1455171F9BB77F3A213C662FD2708`
- `src/api/app.py` `24794E81417E132F4EAF7C7B3043A12A2F1803DD1D72EF565B194DE19A91F028`
- `src/risk.py` `20463ADE86594E987CB2C8C3D2BD17BA65CC3A8866B84A28734469D7D2396720`
- `src/backtest.py` `029D76895DA1C75E526072C75C34D53AAEB4153103EE179A5EE34C0B0438AE73`
- `src/data/client.py` `5B1FF02EA8D8B792651D96CC87546B95D617B917BED53135070DBAD34321C0F0`
- `src/data/parser.py` `1957A5DA1665695802D434C897D6F524DE71B16741F88C3B3123BAEC8AA81116`
- `src/data/errors.py` `E54FFB7219E08EF45304C525BC6390A98AB634A08DB63A46E9E1D4BA6B3F6CD4`

### LT-09 补审结论

逐文件复核冻结 `index.html`、`styles.css`、`app.js`、`test_web.py`：

- **零前端重算**：净值、收益、回撤、Sharpe、HWM 状态/时间带、逐折和严格外推计数均直接读取后端字段；页面只做百分比展示、SVG 坐标/柱宽等视觉转换，未复制风险、Kelly、滑点、回测或 HWM 公式。Tab3 同参调用两个池的后端 risk/walk-forward 并直接显示返回值。
- **零 XSS sink**：web 资产无 `innerHTML`/`outerHTML`/`insertAdjacentHTML`/`document.write`/`eval(`/`new Function`；API 错误、池/符号/mint、flags、limits、warning 及动态对照卡全部 `textContent`；错误消息不会执行 HTML。
- **零外网依赖**：只有静态本地 CSS/JS 与本站相对 `/api/*` fetch；无 CDN、远程字体、远程脚本或第三方运行时。外链仅作为规范要求的 CoinGecko/GeckoTerminal 署名链接。
- **null/有限数**：`fmtScalar/fmtUsd/fmtBps/fmtPct` 对 null/undefined/NaN/Infinity 统一 “—”；Sharpe null 显示“不可定义”；缺 K、null 训练日期、null impact 点均安全跳过或显示占位。
- **三页签全状态**：正常、加载、空态、STALE_DATA 降级、4xx/5xx 错误、fixture 态均保留精确 `Data by Coingecko API`，链上数据区域保留 GeckoTerminal 署名；Tab1 扫描/Kelly、Tab2 Walk-Forward/HWM、Tab3 RWA 对照均符合。浏览器可见性已由 Codex/Trae 实证，本次静态与 TestClient 复验一致。
- **OpenAPI/后端零变动**：`src/api/app.py` 仍 5 个 `/api/*` 路径，`GET /` 不在 OpenAPI；LT-09 未改 risk/backtest/schemas。
- **SPEC 说明**：Tab3 RWA 对照专题来自 `.collab/TRAE_QUEUE.md` 的 LT-09 总控完成项；冻结 SPEC 的 API/公式/错误契约未改，未发现实现层面的 SPEC 冲突。

### LT-10A 审校结论

逐行复核 `cache.py`、`rate_limiter.py`、`test_resilience.py`：

- **并发/取消安全**：`ModeIsolatedCache` 仅共享 pending task；`_finish_fetch` 按 identity 清理 inflight，`shield` 保证 leader/follower 取消不取消共享上游，done callback 取得 orphan exception，无 unhandled task error；线程并发同 key 只打一次上游。
- **30 req/min 滑窗守恒**：新增 60s deque，连同 burst 5 与最多 2 并发；token 与窗口双约束；重试尝试也计入 30/min；测试验证 40 次尝试的 `starts[i+30]-starts[i] >= 60`。
- **缓存防穿透/降级**：single-flight 合并并发；fresh TTL 不重复请求；429/503/超时最多重试一次；无快照时 503，有 300s 内旧快照时 200 `STALE_DATA` 且零仓位；超过 120s 风险门槛归零；301s 后无缓存正确 503。
- **认证脱敏**：401/403/计划限制结构化 503；请求头带 Key、URL 不带 Key；响应/日志/错误体不含完整 synthetic secret 或片段；fixture/live 隔离。
- **测试**：`test_resilience.py` 9 个用例（参数化共 25 条）覆盖线程 single-flight/并发上限、取消、orphan 异常回收、滑窗、429/503/超时、malformed/nonfinite、stale 300s、认证脱敏、OpenAPI/静态入口。

### 全栈二轮四红线

| # | 结论 |
|---|---|
| 1 密钥 | 主/备 Key 只从环境读取并包 SecretStr；源码静态扫描未见硬编码 Key/令牌；URL 无 Key；OpenAPI/错误信封/静态页无 Key；`.env` 被 gitignore 且未跟踪；本次未读真实 `.env`。 |
| 2 未来函数 | `run_walk_forward` 显式接收 `as_of_utc`，先验证 end_date 与训练/决策窗口；回测测试覆盖未来 mutation、t+1 执行、缺 K/零量；前端不生成信号。未发现 look-ahead。 |
| 3 有限/JSON | API 默认 `StrictJSONResponse(allow_nan=False)`；schemas 拒绝非有限 Float；risk/backtest/错误信封均统一三字段错误形状；无除零/NaN/Infinity；429/503 Retry-After 受限。 |
| 4 署名 | API success/cache/stale/backtest JSON `source.attribution` 精确；前端页首、三页签、图表/表格、动态对照卡、错误盒、fixture/空/加载/STALE 状态均可见精确 `Data by Coingecko API`。 |

### Open Items

| 级别 | 状态 | 说明 |
|---|---|---|
| Blocker | 0 | 无 |
| Major | 0 | 无 |
| Minor | 0 | 无 |

## History — LT-09（前次 PASS，保留，Codex 内部身份）

**PASS · LT-09 · 2026-12-03**；基于 406df25；112/112；冻结四文件与 OpenAPI 5 路径通过；前端公式零重算、DOM 安全、全状态署名、Tab3 对照及 late fixture health 日期修复均复验；开放 0/0/0。该项此前由 Codex 内部角色完成，本轮外部 DeepSeek 已补审。

## History — LT-08（保留）

**PASS · LT-08 · 2026-12-03**；main f34f75e；105/105；GET / + static + 五路由/OpenAPI、XSS 安全 DOM、全状态署名、真实 backend impact、0.009 边界、无 LT-09 越界；开放 0/0/0。

## History — LT-07（保留）

**PASS · LT-07 · 2026-12-03**；main 17d7723；102/102；五路由 + OpenAPI + docs、429/503 Retry-After、ASGI/校验 raw input、500 INTERNAL_ERROR、stale 45/120s、稀疏/730 回测、lifespan、严格 JSON、attribution；0/0/0。

## History — LT-06（保留）

**PASS · LT-06 · 2026-12-03**；main 14a7a76；94/94；双 Key/片段/反射、token_side/mint、cutoff/huge epoch、缓存、四池 E2E、严格 JSON、attribution；0/0/0。

## History — LT-05-SPEC-CLOSE（保留）

**PASS · LT-05-SPEC-CLOSE · 2026-12-02**；SPEC CECEDE… 与 b27a59b 基线对齐，EquityPoint 17、FoldSummary 12（train 可空）、BacktestResult 8 等；83/83，0/0/0。

## History — LT-05-FIX（保留）

**PASS · LT-05-FIX · 2026-12-02**；三项 Minor 关闭，高精度 Σq/ΣD Major 修复；730 日 37 折 0.612–0.645 s；LT-04 1,163 quote/180 cost/14,400 Kelly 与 b27a59b 0 diff。

## History — LT-05（保留）

原审计 `src/backtest.py`（7FF7…）、`tests/test_backtest.py`（7C02…）等；72/72。730 日 OOS、37 折（末折 10 日）0.874–0.957 s；因果/成本/超额/20%/HWM/破产/严格 JSON 复验；3 项 Minor 由 LT-05-FIX 关闭。

## History — LT-04（保留）

**PASS · LT-04 · 2026-12-02**；61/61。滑点/冲击/Kelly 精确有理数、60 次二分与向下美分、stale 拒仓、署名通过；回测/HTTP/UI 留后续。无未解决 Blocker/Major/Minor；后续逐折可见性、入场时序与 UI 署名已在 LT-05–LT-09 续验。
