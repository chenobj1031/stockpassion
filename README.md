# stockpassion

A 股量化研究底座（Stage 0 + 阶段 A 试跑 + B1 复权模型）。

目标只有一个：**能稳定拿到可复现的 A 股日线数据，并留下可验证的骨架**。
本阶段不包含选股、评分、仓位、交易接口，也不从旧仓搬任何三仓逻辑。

## 现状（2026-12-19）

| 项目 | 结果 |
| --- | --- |
| 测试 | 186 个用例，186 通过，0 失败，退出码 0（不联网，全部用真实抓取样本） |
| 数据源 | 同花顺 `d.10jqka.com.cn` 日线（主源）；腾讯 `proxy.finance.qq.com`（校验源备用入口） |
| Stage 0 落库样本 | 3 只票 × 2024 全年 × 前复权 = 726 行（每只 242 个交易日） |
| 阶段 A 试跑 | 50 只 × 2024 全年 × 前复权 = 11,945 行；50/50 成功；总耗时 18.5s，单只平均 0.37s；请求 51 次、重试 1 次、限流 0 次 |
| 阶段 A 幂等 | 11,945 行原样重写后行数不变，指纹 `a18ed95e4489…` 不变 |
| 阶段 A 交叉核对 | 腾讯源抽 5 只：4 只通过；003011 因前复权 1 分钱取整差超过事前 0.05% 阈值判未通过（不复权两源完全一致，详见 [阶段 A 报告](docs/stage_a_pilot.md)） |
| B1 复权模型 | raw 为真值（`bars`），新增 `corporate_actions` / `bars_qfq`，schema v1→v2 只加表；官方公式见 [B1 报告](docs/b1_003011.md) |
| B1 003011 验证 | 2023-2026 共 6 次现金分红（巨潮公告）；2024-01-02 raw 21.50 → 本公式 19.67（腾讯 20.01、同花顺 20.00，口径差异）；2024 全年 N=242 逐日差异见报告 |
| 交易日历 | 960 个交易日，覆盖 2023-01-03 ~ 2026-12-18（由上证指数日线日期集合生成） |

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

# 重新生成交易日历 fixture（联网）
./.venv/bin/python scripts/build_calendar_fixture.py --start-year 2023 --end-year 2026
```

运行期产物（`data/*.db`、`data/reports/`、`.venv/`）不入库，见 `.gitignore`。
试跑名单与股票池快照已落盘并提交：`pilot/universe_snapshot_20261219.csv`、`pilot/pilot_50.json`。
B1 样本（真实抓取/公告整理）已提交：`tests/fixtures/ths_hs_003011_*`、
`tests/fixtures/corporate_actions_003011_2023_2026.json`。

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
* Stage 0 与阶段 A 实际落库均为 `forward`，未落 `raw`；B1 只为 003011 落了 raw（960 行），
  其余 49 只尚未回补 raw。
* 查不到：腾讯适配器未启用成交额与换手率（字段为 NULL）；北交所 360 只未纳入阶段 A。
* B1 查不到清单：003011 2026 年半年度权益分派公告（未检索到）、送股/配股（0 条）、
  转增（仅 2021 年方案，不在 2023-2026 区间）。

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
  adjust.py            官方除权参考价公式 -> 前复权/后复权（比例连乘，Decimal）
  sources/ths.py       同花顺日线适配器（主源）
  sources/tencent.py   腾讯日线适配器（校验源，备用入口）
scripts/
  build_calendar_fixture.py  从真实指数日线生成日历 fixture
  stage0_ingest.py           3 只票抓取落库 + 交叉核对 + 幂等自检
  fetch_universe_snapshot.py 全 A 快照抓取落盘
  select_pilot.py            确定性选 50 只试跑名单
  run_pilot.py               固定名单抓取落库 + 校验 + 报告
  b1_003011_validate.py      003011 迁移 + raw/公告落库 + 复权比对
pilot/
  universe_snapshot_20261219.csv / .meta.json   全 A 快照（5582 只）
  pilot_50.json                                 固定 50 只名单 + 选法 + 跳过记录
tests/                 186 个用例，样本全部为真实抓取报文/公告整理
docs/
  architecture.md      模块边界、表结构、不变量、选样规则、阶段 A 与 B1 实测记录
  stage_a_pilot.md     阶段 A 试跑报告（50 只逐只 N、耗时、校验、交叉核对）
  b1_003011.md         B1 报告（官方公式、003011 六次分红、算例、逐日差异、迁移）
```
