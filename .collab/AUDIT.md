# Audit Log

> 唯一写入者：DeepSeek。

## Latest Verdict

**PASS · LT-05-SPEC-CLOSE · 2026-12-02**

**引擎/测试/SPEC 契约全对齐；开放计数：Blocker 0 / Major 0 / Minor 0。**

冻结工作树（非提交）：HEAD `b27a59b2a701d610e30a7468863887e7bce428b1`，SHA256：

- `.collab/SPEC.md` `CECEDE467ACC3DDB3E56BCC82D4BD6FAE1B80F14209716D09A14A7C285E566C8`
- `src/backtest.py` `029D76895DA1C75E526072C75C34D53AAEB4153103EE179A5EE34C0B0438AE73`
- `src/risk.py` `20463ADE86594E987CB2C8C3D2BD17BA65CC3A8866B84A28734469D7D2396720`
- `src/schemas.py` `1234326E60A3DB6312C05AD33FB382A336489980EFE77C1416862EA4F2D80513`
- `tests/test_backtest.py` `23EAE6D69E3945614B1CB8B8FEA6A347EB668101C0248E740CFA305E29EA09DA`

本轮只做 SPEC 文档差量复审。四个只读代码/测试哈希与 LT-05-FIX 冻结入口完全一致；`git status` 仅有允许的 `.collab/SPEC.md`、`.collab/AUDIT.md` 与既有 `src/risk.py`/`src/schemas.py` 修改，及 `src/backtest.py`/`tests/test_backtest.py` 未跟踪；44 个 tracked 文件未见其他变化，fixtures clean。未改其他文件、未提交、未读真实 `.env`。

本轮无代码/测试变更；复跑 83/83 通过（4.77 s）。Codex 收尾仍可按任务命令复跑确认。

## LT-05-SPEC-CLOSE 文档差量复审

新 SPEC 对 b27a59b 的差异为 41 行新增、7 行删除，覆盖以下契约：

| 节 | 新 SPEC 内容 | 与冻结实现对齐 |
|---|---|---|
| §2.3 `SourceMeta` | 新增 `snapshot_age_s: float = 0.0 (ge=0)`；§2.3 不变量说明它是评估时相对 `fetched_at_utc` 的非负秒数。 | 当前 schema 有该字段（FiniteFloat，默认 0，非负），实现/序列化一致。 |
| §2.3 `EquityPoint` | 17 字段；新增 6 项计划/超额/深度字段：`guard_planned_position_usd`、`baseline_planned_position_usd`、`excess_daily_return`、`excess_total_return`、`baseline_depth_usd`、`baseline_at_or_above_depth_threshold`。 | 当前 schema 17 字段，名称/顺序/类型一致；有限 float、Decimal 字符串、可空深度均匹配。 |
| §2.3 `FoldSummary` | 12 字段；`train_start/train_end: date | None`，首日无训练窗时两项 null；新增两组折末权益、两组折收益、折超额、折内 `baseline_depth_check`。 | 当前 schema 12 字段，train 注解为 `date | None`，其余字段一致。 |
| §2.3 `BacktestMetrics` | 3 字段：baseline、guard、`excess_return`。 | 当前 schema 3 字段。 |
| §2.3 `BaselineDepthCheck` | 3 字段：`executed_notional_usd`、`available_depth_usd`（均非负 Decimal）、`threshold_met`。 | 当前类 3 字段，DecimalStr ge=0，布尔值。 |
| §2.3 `BacktestResult` | 8 字段：points、metrics、folds、counts、`baseline_depth_check`、assumptions、warnings、source。 | 当前 schema 8 字段。b27a59b 基线实际为 **7** 字段；上轮报告写“8→9”是计数错误，实际为 **7→8**，新增字段只有 `baseline_depth_check`，没有造新字段。 |
| §3.3 切折 | Solana 24/7 UTC 日历；每 `test_bars`（默认 20）个日历日一折，缺 K 日照计，尾段不足一折保留；`test_start/test_end` 含首尾；`train_start/train_end` 取该折首个测试日的 Guard 训练窗，首日无窗则 null（含首折）。 | 引擎按日历日切折、含尾段、首日训练窗可空；与冻结 tests 的 20 日折、首折 null 语义一致。 |
| §3.3 因果/计划 | 信号只读 t 日及以前；先封存两组计划名义额再读执行日 OHLCV；逐点 `*_planned_position_usd` 保存计划（执行日不可交易也保留）；执行日 K 有效才成交，`*_position_usd` 为实际成交。 | 引擎相位顺序、planned/actual 字段与 canary/future-mutation 测试一致。 |
| §3.3 深度核验 | 实成交日点级 `baseline_depth_usd=D_t` 与 `baseline_at_or_above_depth_threshold=(q≥0.20D)`；未成交日 null/false；折/全期汇总实成交 `Σq`、`ΣD`；`threshold_met=(ΣD>0 且 Σq≥0.20ΣD)`；`baseline_extrapolated` 仍为严格 `q>0.20D` 的实成交日数。 | 引擎与 tests 已覆盖点/折/全期、等号达标与严格 > 计数；高精度 Σ 累计修复后仍一致。 |
| §3.4 超额 | 逐日 `excess_daily_return=g_guard−g_baseline`；逐点 `excess_total_return=(E_guard−E_baseline)/E_0`；逐折两组折末权益/折收益（分母为各自折前权益，0→0）及折超额；全期 `metrics.excess_return=(E_guard,end−E_baseline,end)/E_0`；触发日 ACTIVE，归零当天及以后 BANKRUPT。 | 引擎与 signed-excess/fold tests 一致。 |
| §4.1 API | `source.snapshot_age_s`；`BacktestResult` 8 字段；points 计划/成交/超额/深度/20% 布尔；metrics 三字段；folds 12 字段；折/全 `baseline_depth_check`；counts 的 no_candle/zero_volume 互斥且可与冷却重叠；assumptions 键。 | 当前 schema/引擎/测试对齐；HTTP 路由实现仍属后续，本轮只确认契约文本。 |

**对齐核验：** 直接检查 `src/schemas.py` 的 Pydantic 字段：SourceMeta 6、EquityPoint 17、FoldSummary 12（train 可空）、BacktestMetrics 3、BaselineDepthCheck 3、BacktestResult 8，均与新 SPEC §2.3 字段一致；API §4.1 字段名与 `BacktestResult` 一致。未发现新的字段/规则矛盾。

## Open Items

| 级别 | 状态 | 说明 |
|---|---|---|
| Blocker | 0 | 无 |
| Major | 0 | 前次唯一开放 Major（§2.3/§3.3–3.4/§4.1 文档契约差异）已由本次 SPEC 更新关闭。 |
| Minor | 0 | 三项原 Minor 与高精度累计问题均已在 LT-05-FIX 关闭。 |

## History — LT-05-FIX（前次 PASS；开放 Major 已由 SPEC-CLOSE 关闭）

原复审针对冻结实现，核心证据保留：

- 83/83 离线通过；三项原 Minor 关闭：逐点 signed excess/折与全窗 Σq、ΣD/阈值反算及 M6–M9 变异；精确 15%/14.999%、第 5 冷却日缺 K、第 6 日恢复、Guard 归零当天及以后；缺失/冲突/有限无效 K 计 no_candle_days，有效价零量计 zero_volume_days，非有限 503（M12–M14 变异均被杀死）。
- 新发现高精度 Σq/ΣD 累计问题（Decimal 默认精度丢失 1e-61 尾数）已修复：`_add_usd_exact` 精确累加；单/多笔 61 位、JSON 原值、5,000 组随机加法与 37 项序列均精确；M10 变异被杀死；730 日 37 折 0.612–0.645 s，Sharpe 有限。
- LT-04 等价：1,163 组 quote_risk、180 组成本、14,400 组 Kelly（60 步/向下美分）与 b27a59b 0 diff；`tests/test_risk.py` 34/34。此前 730 日修复前 72.996 s → 修复后 0.874–0.957 s。
- 当时唯一开放项为 SPEC/API 文档契约差异；本次 SPEC 新增 §2.3/§3.3/§3.4/§4.1 后关闭。

## History — LT-05（原 PASS，已被 LT-05-FIX 与 SPEC-CLOSE 取代）

原审计核对 `src/backtest.py`（7FF7…）、`tests/test_backtest.py`（7C02…）、`src/risk.py`、`src/schemas.py` 与当次 LT-05 SPEC；72/72 通过。730 日 OOS、37 折（末折 10 日）修复后 0.874–0.957 s，修复前 72.996 s；交易因果/同口径成本/分折超额/20% 边界/双水位冷却/破产/严格 JSON 均经独立复验。当时开放的测试覆盖（逐点 excess、折内 depth）、精确 15%/guard BANKRUPT/第 5 冷却日缺 K、防御性无效日计数共 3 项 Minor，已由 LT-05-FIX 关闭。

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

LT-04 无未解决 Blocker、Major 或 Minor；后续回测的逐折可见性、入场时序与 UI 署名已在 LT-05 及页面阶段续验。
