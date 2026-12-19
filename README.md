# stockpassion

A 股量化研究底座（Stage 0 + 阶段 A 试跑 + B1 复权模型 + P0/全量 raw）。

目标只有一个：**能稳定拿到可复现的 A 股日线数据，并留下可验证的骨架**。
本阶段不包含选股、评分、仓位、交易接口，也不从旧仓搬任何三仓逻辑。

## 现状（2026-12-19）

| 项目 | 结果 |
| --- | --- |
| 测试 | 261 个用例，261 通过，0 失败，退出码 0（不联网；行情解析与 003011 事件核对用真实抓取样本，公式/DB/部分流程用合成算例或 FakeSource） |
| 数据源 | 同花顺 `d.10jqka.com.cn` 日线（主源，`00/0.js` 全历史 raw 一只票一次请求）；腾讯 `proxy.finance.qq.com`（校验源备用入口） |
| Stage 0 / 阶段 A（历史记录） | 3 只票 726 行 / 50 只 11,945 行，当时落的是 `forward`；P0 起旧 forward 行迁移到 `bars_legacy`，不再作真值 |
| B1 复权模型 | raw 为真值（`bars`），新增 `corporate_actions` / `bars_qfq`；官方单次除权参考价公式 + 本项目比例连乘历史复权构造；003011 2024-01-02 raw 21.50 → 19.67（腾讯 20.01、同花顺 20.00，口径差异），见 [B1 报告](docs/b1_003011.md) |
| **全量 raw（P0）** | 沪深 A 股 **5222 只**（不含北交所）、日历 **960 天**（2023-01-03 ~ 2026-12-18）、**4,841,059 行**、失败 0、跳过 0、限流 0、指纹 `bd529eea…`；`/tmp` 新库独立复跑一致（原 `17508d66…` 含不稳定换手率列，已统一置 NULL，见报告 3.1 节） |
| **增量（P0 修复）** | 按每只票最后日期/`ingest_state` 判断 raw；`qfq_state` 独立判断 qfq 重算；2026-12-19 非交易日 raw no-op，无变化时 qfq 跳过；行数 4,841,059、指纹 `bd529eea…` 不变 |
| **覆盖台账（P0）** | 全市场 5222 只：covered 41 / no_event 9 / uncollected（未覆盖）5172 / unverifiable 0；未覆盖不写 qfq |
| **公司行为第一批（P0）** | 50 只试点：covered 41、no_event 9、unverifiable 0；155 条事件；巨潮公告原文核对；qfq 50 只 / 47,211 行；003011 19.67 与当天基准 21.50 均通过 |
| 交易日历 | 960 个交易日，覆盖 2023-01-03 ~ 2026-12-18（由上证指数日线日期集合生成） |
| 信号基准 | **当前无信号/回测模块；历史信号基准日接线未验证，不得宣称已无未来函数；本次不接信号** |

## 快速开始

```bash
python3 -m venv .venv
./.venv/bin/pip install -e ".[dev]"

# 全量测试（不联网）
./.venv/bin/python -m pytest

# Stage 0：真实抓取 3 只票的日线并落库（联网）
./.venv/bin/python scripts/stage0_ingest.py --db data/stockpassion.db

# 阶段 A：全 A 快照 -> 选 50 只 -> 试跑落库（联网，三步分别约 13s / 15s / 19s）
./.venv/bin/python scripts/fetch_universe_snapshot.py
./.venv/bin/python scripts/select_pilot.py
./.venv/bin/python scripts/run_pilot.py --fresh

# B1：003011 单票验证（离线，样本已固化在 tests/fixtures；在 pilot_a.db 副本上迁移）
./.venv/bin/python scripts/b1_003011_validate.py --fresh

# P0：全量 raw（5222 只，约 6 分钟；支持断点续跑）-> 50 只公司行为 -> qfq -> 增量 no-op
./.venv/bin/python scripts/full_raw_ingest.py --mode full --workers 12 --interval 0.03 \
    --max-retries 4 --backoff-base 0.5 --fresh
./.venv/bin/python scripts/collect_actions_pilot.py
./.venv/bin/python scripts/refresh_qfq.py --db data/stockpassion.db
./.venv/bin/python scripts/full_raw_ingest.py --mode incremental --db data/stockpassion.db

# 重新生成交易日历 fixture（联网）
./.venv/bin/python scripts/build_calendar_fixture.py --start-year 2023 --end-year 2026
```

运行期产物（`data/*.db`、`data/*.json`、`data/reports/`、`.venv/`）不入库，见 `.gitignore`。
试跑名单与股票池快照已落盘并提交：`pilot/universe_snapshot_20261219.csv`、`pilot/pilot_50.json`。
B1 样本（真实抓取/公告整理）已提交：`tests/fixtures/ths_hs_003011_*`、
`tests/fixtures/corporate_actions_003011_2023_2026.json`。
50 只试点公司行为采集结果已提交：`pilot/actions_pilot50_20261219.json`。

## 数据源实测结论

2026-12-18 在本环境逐个体测过，不是照文档假设：

| 来源 | 结论 | 证据 |
| --- | --- | --- |
| 同花顺 `d.10jqka.com.cn` | **可用**，带成交额/换手率 | 200，242 根/年，成交额与换手率字段齐全 |
| 腾讯 `web.ifzq.gtimg.cn` | 2026-12-18 可用；**2026-12-19 起对本环境整体 501（WAF）** | 连昨日可取的 600000 也返回 501 |
| 腾讯 `proxy.finance.qq.com`（备用官方入口） | **可用**，仅用 OHLCV 做校验 | 200，按结束日期往前给 320 根，按区间过滤后 242 根/年 |
| 新浪列表 `vip.stock.finance.sina.com.cn` | **可用**，用于全 A 快照（含 mktcap） | 200，5582 只，分 56 页 |
| 新浪 `quotes.sina.cn` | 可用但只有 OHLCV | 200，6 个字段 |
| 东方财富 `push2his.eastmoney.com` | **不可用** | TLS 握手被中断：`SSL routines::unexpected eof while reading` |
| baostock | **不可用** | 10030 端口连接超时，登录报 10002007 |
| 网易 `quotes.money.163.com` | **不可用** | HTTP 502（http 与 https 均 502） |
| 雪球 `stock.xueqiu.com` | **不可用** | 需登录态，返回 `error_code 400016` |

因此主源取同花顺、校验源取腾讯备用入口。阶段 A 实测差异：
* 成交量：腾讯非科创板按整手取整（≤100 股差）；科创板（688/689）备用入口直接给股，适配器已按板块换算。
* 前复权价：003011 腾讯整体比同花顺高 0.01 元（1 个最小价位，242 天全部 +0.01），两源不复权价完全一致。
* 跳过 2 只科创板新股（688806、688785）：2024/2025 年接口 404、2026 年有数据，推断为 2026 年上市。

## 字段可得性

* 可得：日期、代码、开、高、低、收、成交量（股）、成交额（元）、换手率（%）
* **查不到：第三方复权因子**。两个行情源都不发布；用「前复权/不复权收盘价比值」反推，
  实测 600000.SH 2024 年前 25 个交易日比值漂移达 1.24%（源价格只有 0.01 元精度），
  噪声大于信号，故 `adj_factor` 列保留但填 NULL。B1 起复权改为：raw 为真值 +
  公司行为按深交所官方公式自算 qfq（`bars_qfq`），不再依赖该列。
* Stage 0 与阶段 A 当时落的是 `forward`（旧行迁移到 `bars_legacy`，不作真值）；P0 起
  `bars` 只存 raw，全量 5222 只已回补 raw（4,841,059 行）。
* 查不到：腾讯适配器未启用成交额与换手率（字段为 NULL）；北交所 360 只未纳入全量范围。
* B1 查不到清单：003011 2026 年半年度权益分派公告（未检索到）、送股/配股（0 条）、
  转增（仅 2021 年方案，不在 2023-2026 区间）。
* 覆盖台账：5172 只未采集公司行为，标 `uncollected`（未覆盖），不写 qfq；
  沪深 300 / 中证 500 / 全市场公司行为批次尚未开始。

## 目录

```
src/stockpassion/
  calendar.py          交易日历（覆盖区间外报错，不猜）
  db.py                SQLite 建表/幂等写入/内容指纹
  models.py            DailyBar 与入库前不变量校验
  symbols.py           代码标准化（600000 -> 600000.SH）
  http.py              标准库 HTTP 客户端（UA/超时/重试；404 抛 NotFoundError）
  throttle.py          节流 + 指数退避 + 限流计数 + 中止阈值
  universe.py          全 A 快照解析、分层、确定性选样
  pilot.py             Stage A 试跑：覆盖/OHLC 校验、幂等、交叉核对、报告
  adjust.py            官方除权参考价公式 -> 前复权/后复权（比例连乘，Decimal；前收严格校验）
  recompute.py         覆盖台账门禁 + qfq 整只重算/陈旧清理 + 增量判定
  sources/ths.py       同花顺日线适配器（主源；00/0.js 全历史）
  sources/tencent.py   腾讯日线适配器（校验源，备用入口）
scripts/
  build_calendar_fixture.py  从真实指数日线生成日历 fixture
  stage0_ingest.py           3 只票抓取落库（只写 raw）+ 交叉核对 + 幂等自检
  fetch_universe_snapshot.py 全 A 快照抓取落盘
  select_pilot.py            确定性选 50 只试跑名单
  run_pilot.py               固定名单抓取落库（只写 raw）+ 校验 + 报告
  b1_003011_validate.py      003011 迁移 + raw/公告落库 + 复权比对
  full_raw_ingest.py         全量 raw（断点续跑/限流退避）+ 增量 no-op
  collect_actions_pilot.py   50 只试点公告采集 + PDF 原文核对 + 覆盖台账
  refresh_qfq.py             按覆盖门禁重算 qfq
pilot/
  universe_snapshot_20261219.csv / .meta.json   全 A 快照（5582 只）
  pilot_50.json                                 固定 50 只名单 + 选法 + 跳过记录
  actions_pilot50_20261219.json                 修复前公司行为快照（旧单值口径）
  actions_pilot50_20261219_v2.json              修复后公司行为（双口径 ex-rights / entitlement，155 条）
  actions_pilot50_diff_20261219.json            与修复前逐条差异（55 条受影响事件）
  risk_status_20261219.json                     带生效日期的 ST/风险警示状态表（3 只、4 条）
tests/                 261 个用例；行情解析与 003011/公告核对用真实抓取样本，公式/DB/部分流程用合成算例或 FakeSource
docs/
  architecture.md      模块边界、表结构、不变量、选样规则、阶段 A / B1 / P0 实测记录
  stage_a_pilot.md     阶段 A 试跑报告（50 只逐只 N、耗时、校验、交叉核对）
  b1_003011.md         B1 报告（官方公式、003011 六次分红、算例、逐日差异、迁移）
  p0_full_raw.md       P0 修复 + 全量 raw + 增量 + 公司行为第一批报告（含独立复核路径）
  mutation_b1.txt      B1 公式变异验证原始日志
  mutation_p0.txt      P0 修复变异验证原始日志
  mutation_incremental.txt  增量修复变异验证原始日志
  research_v1.md       50 只研究/回测基线 v1 报告（第二轮复查修复版）
  actions_verify_pilot50.md  50 只公司行为双口径重核报告（全部差异清单）
  mutation_research.txt      研究底座第一轮变异验证日志
  mutation_research_round2.txt  研究底座第二轮复查变异验证日志
```
