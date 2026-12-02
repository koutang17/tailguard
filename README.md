# longtail-solana-risk

Solana Long Tail Trading & Risk Analytics MVP — Long Tail: CoinGecko API Hackathon on Solana（Trading & Financial Markets 赛道）。

## 项目定位

面向 Solana 长尾资产的交易与风险分析最小可行产品（MVP）：基于 CoinGecko API 的行情与流动性数据，提供回测、滑点 / 流动性冲击建模与 Kelly 仓位风险管理，并以 Dashboard 呈现结果。

## 协作总线

多端协作约定见 `.collab/`：

- `ROLE_RULES.md` — 五方协作边界
- `SPEC.md` — 架构 / 公式 / 接口规格（Codex 唯一写入）
- `AUDIT.md` — 代码与逻辑审计（DeepSeek 唯一写入）
- `TRAE_QUEUE.md` — 浏览器任务队列（Trae 维护）

## 配置

复制 `.env.example` 为 `.env` 并填入自己的 CoinGecko 密钥；`.env` 已被 `.gitignore` 忽略，禁止提交任何密钥。

## 许可与署名

Data by Coingecko API
