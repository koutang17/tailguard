# Audit Log

> 唯一写入者：DeepSeek。

## Latest Verdict

**PASS · LT-06 · 2026-12-03**

**引擎/数据/风控/回测/SPEC 全链路通过；开放计数：Blocker 0 / Major 0 / Minor 0。**

冻结工作树（非提交）：main `14a7a7603d8350ec9b28bb03bfadaa0b37a88153`，SHA256：

- `src/config.py` `5F6FA4030F8F2C18B1E2B71E9728BCA80B18B6F0D19B57E4298D755DAF0E1A75`
- `src/data/client.py` `5B1FF02EA8D8B792651D96CC87546B95D617B917BED53135070DBAD34321C0F0`
- `src/data/errors.py` `A27093CD1E0FA47DD3B1D20DF4E231B1CD4CEBCABA5D362D73D07DA22803F0A3`
- `src/data/parser.py` `1957A5DA1665695802D434C897D6F524DE71B16741F88C3B3123BAEC8AA81116`
- `tests/test_integration_core.py` `A0EC48345BF137BE80FC8DEAE41693DD6C2A0CAF2C096D35BA7A0F33B00A06AF`
- `.collab/SPEC.md` `CECEDE467ACC3DDB3E56BCC82D4BD6FAE1B80F14209716D09A14A7C285E566C8`

本轮只读审计；未改业务/测试/SPEC、未提交、未读真实 `.env`。项目 `.venv` 离线 fixture 全量 **94/94 通过**（4.50 s；83 旧 + 11 新）。仅上述四个运行时文件与新增集成测试相对 14a7a76 有变化；fixtures clean，`.env` 未跟踪，未回显任何真实或合成 Key 值。

## 4-Point Redline Checklist

| # | 红线 | 状态 | 证据 |
|---|------|------|------|
| 1 | 零 API Key / 密钥硬编码，日志/异常/缓存/响应无泄露 | 通过 | 主/备双 Key 均保留于 SecretStr 且从 dump/repr 排除；fallback 片段/URL 编码在发请求前拦截；token_side/sort/view 错误不再 repr 用户输入；200 payload 反射（NetworkResult、pool 字符串）在入缓存/返回前 503 拒绝；非 ASCII auth 结构化 503；静态扫描与 git 历史 CLEAN，未读 `.env`。 |
| 2 | 回测无未来函数泄露 | 通过 | 本轮未改 risk/backtest/schemas；LT-05 的相位封存、t+1 改价/删除、窗口外读取、跨折训练与 20% 边界仍由 83 旧用例覆盖；集成测试仅按时间顺序消费 OHLCV。 |
| 3 | 滑点/冲击/Kelly 无除零或 NaN | 通过 | LT-04/05 精确 Fraction/Decimal 路径未改；94/94 含全部旧风险/回测用例；集成风险与回测均严格 JSON、无 NaN/Infinity；错误 422/503 映射不变。 |
| 4 | 行情展示保留 `Data by Coingecko API` 署名 | 引擎/数据通过；UI 错误态留 LT-08 | 成功扫描、缓存命中、单池、OHLCV、networks、risk 与 backtest 的 `SourceMeta.attribution` 均为精确 `Data by Coingecko API`；结构化错误仅保留 `{error:{code,message,retry_after_s}}`，错误 UI 署名按约定延后。 |

## LT-06 Cross-Boundary Closure

| 标签 | 基线问题 | 冻结版复验 |
|---|---|---|
| A1 | 未选主 fallback Key 及其片段/URL 编码可进入 search query/URL/cache；双 Key redaction 不完整 | 已通过：主/备 Key 均纳入 secret 检查；合法请求只带主 Key header；fallback 全值/片段/URL 编码均在发请求前 422，cache 为空；非 ASCII auth 503。 |
| A2 | 用户输入 repr 进入结构化错误（token_side、sort、view） | 已通过：三者错误消息均改为固定文本；独立探针确认完整 Key 与前缀均不入 `to_dict()`。 |
| A3 | 200 成功 payload 可反射 Key 片段（NetworkResult 与 pool 字符串） | 已通过：响应文本/解析后 payload 统一检查所有 key 与 ≥8 字符片段；NetworkResult 与 pool symbol 反射均 503 `UPSTREAM_BAD_DATA`，不缓存、不返回。 |
| A4a | `token_side` 合法值绕过 `selected_mint` 所属边；pool 地址未核对 | 已通过：base mint + `token_side="quote"` → 422 `MINT_MISMATCH`；单池响应地址与请求不符 → 503 `UPSTREAM_BAD_DATA`。 |
| A4b | 今天无效 K 在 cutoff 前校验导致有效历史 503；超大整日 epoch 原生 `OverflowError` | 已通过：cutoff 先于数值校验，今天/end_date 外无效 K 不阻断有效历史；huge aligned epoch → 503 `UPSTREAM_BAD_DATA`；同页历史正确返回。 |
| 缓存 | OHLCV 121s 误 stale；最新完整页 901s 不刷新 | 已通过：OHLCV/networks 不再套用 120s 快照门槛；recent 页 900s TTL、历史页 86400s；910s 最新页重取、200s 不 stale；45s snapshot 503 fallback → quote_risk STALE_DATA 零仓位；121s 老化风险归零。 |

### 已验证的跨模块行为

- **4 池集成**：THIN_MICRO、MID_NVDAX、RWA_SPYX、DIRTY_GAPPY_ZEROVOL 均 client→risk→backtest 贯通；脏/缺/零量日无合成成交，risk 正确零仓位，backtest 计数正确。
- **严格 JSON**：risk/backtest 集成结果均 `json.dumps(..., allow_nan=False)`；金额十进制字符串、Sharpe null/有限、无 NaN/Infinity。
- **来源**：成功扫描、缓存命中、stale fallback、零仓位 risk、45 点 backtest 的 `SourceMeta.attribution` 均精确为 `Data by Coingecko API`；stale fallback 时间为 t0、mode=live。
- **错误模型**：仅 `{error:{code,message,retry_after_s}}`，无 key/header/上游 body；错误 UI 署名按任务约定留 LT-08。
- **冻结检查**：94/94；五个针对性回归用例通过；独立探针覆盖 A1/A2/A3/A4a/A4b 与缓存；SPEC/fixtures 未变。

## Open Items

| 级别 | 状态 | 说明 |
|---|---|---|
| Blocker | 0 | 无 |
| Major | 0 | 无 |
| Minor | 0 | 无 |

## History — LT-05-SPEC-CLOSE（前次 PASS，保留）

**PASS · LT-05-SPEC-CLOSE · 2026-12-02**；SPEC `CECEDE467ACC…` 与 b27a59b 基线字段/规则全对齐：SourceMeta.snapshot_age_s、EquityPoint 17、FoldSummary 12（train 可空）、BacktestMetrics 3、BaselineDepthCheck 3、BacktestResult 8（基线实际 7，前次 8→9 为计数误差）、§3.3/§3.4/§4.1 API 字段同步；83/83 通过，开放 0/0/0。本轮 LT-06 未改 SPEC。

## History — LT-05-FIX（前次 PASS，保留）

**PASS · LT-05-FIX · 2026-12-02**；原三项 Minor 关闭：逐点 signed excess/折与全窗 Σq、ΣD/阈值反算及 M6–M9 变异；精确 15%/14.999%、第 5 冷却日缺 K、第 6 日恢复、Guard 归零；缺失/冲突/无效 K 计数与 503。高精度 Σq/ΣD 累计 Major 已修复（`_add_usd_exact`，单/多笔 61 位、JSON 原值、5,000 组随机加法）；730 日 37 折 0.612–0.645 s；LT-04 1,163 quote/180 cost/14,400 Kelly 与 b27a59b 0 diff。当时唯一开放 Major 为 SPEC/API 契约差异，已由 LT-05-SPEC-CLOSE 关闭。

## History — LT-05（原 PASS，保留）

原审计核对 `src/backtest.py`（7FF7…）、`tests/test_backtest.py`（7C02…）等与当次 LT-05 SPEC；72/72 通过。730 日 OOS、37 折（末折 10 日）修复后 0.874–0.957 s，修复前 72.996 s；交易因果/同口径成本/分折超额/20% 边界/双水位冷却/破产/严格 JSON 均经独立复验；当时 3 项测试覆盖/防御计数 Minor 由 LT-05-FIX 关闭。

## History — LT-04（保留）

**PASS · LT-04 · 2026-12-02**

核对基线 `d7165dd`、`src/risk.py`、`tests/test_risk.py` 与 SPEC §2.2–2.3、§3.1–3.2、§4–5。项目虚拟环境离线复跑为 **61/61 通过**。本结论覆盖风控计算与数据契约，回测时序、HTTP 路由和页面展示留待各自阶段验收。

### 4-Point Redline Checklist（LT-04）

| # | 红线 | 状态 | 证据 |
|---|------|------|------|
| 1 | 零 API Key / 密钥硬编码，git 历史无泄露 | 通过（定向扫描） | 扫描 4 个可达提交、47 个唯一 blob 及 LT-04 两个文件。未发现已跟踪敏感文件或未解释的高置信密钥候选。未读取 `.env` 或回显候选值。 |
| 2 | 回测无未来函数泄露 | 风控采样通过；回测待验收 | `src/risk.py` 排除评估日及以后的日 K，也不使用未来快照生成仓位。用例验证未收盘 K、未来 K、重复日和零成交量不会污染 60 根样本。 |
| 3 | 滑点 / 流动性冲击与 Kelly 仓位无除零或 NaN | 通过 | 核对冲击、往返成本、样本方差和状态优先序。以精确有理数闭式上限复核 1,200 组输入，固定 60 次二分全部返回最大可行整分。极端非有限结果和紧凑巨指数走结构化错误。 |
| 4 | 行情界面保留 `Data by Coingecko API` 署名 | 数据署名通过；UI 待验收 | 用项目 fixture 跑通中等池、薄池和缺储备池，三份 `RiskResult` 严格 JSON 均保留该署名。LT-04 无页面。 |

### Findings（LT-04）

| 级别 | 问题与复验 | 状态 |
|---|---|---|
| Major | 旧实现对标记 `source.stale=True` 的 45 秒回退快照仍建议仓位。已将该标记纳入拒仓。复验 45 秒与 120 秒的标记和未标记快照，以及超过 120 秒 1 微秒的未标记快照，共 5/5 符合。 | 已修复 |
| Major | 固定 Decimal 精度曾把低于整分的硬上限或 Kelly 根向上推至整分。现用精确有理数判定并保留 60 次整分二分。复验量帽和深度帽严格低于 1 美分时均返回零，Kelly 根严格低于 10 美元时返回 9.99 美元；K 线生成的同类边界由测试覆盖。 | 已修复 |
| Minor | 数据层预填的 30 bps 曾被重新标为池费率。现保留 `assumed`，同时复验真实池费率和零费率 override。 | 已修复 |

LT-04 无未解决 Blocker、Major 或 Minor；后续回测的逐折可见性、入场时序与 UI 署名已在 LT-05/LT-06 及页面阶段续验。
