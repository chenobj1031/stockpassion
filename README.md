# stockpassion

A 股量化研究底座（Stage 0）。

目标只有一个：**能稳定拿到可复现的 A 股日线数据，并留下可验证的骨架**。
本阶段不包含选股、评分、仓位、交易接口，也不从旧仓搬任何三仓逻辑。

## 现状（2026-12-18）

| 项目 | 结果 |
| --- | --- |
| 测试 | 91 个用例，91 通过，0 失败，退出码 0（不联网，全部用真实抓取样本） |
| 数据源 | 同花顺 `d.10jqka.com.cn` 日线（主源）；腾讯 `web.ifzq.gtimg.cn`（独立校验源） |
| 落库样本 | 3 只票 × 2024 全年 × 前复权 = 726 行（每只 242 个交易日） |
| 可复现 | 两次独立运行到两个库，内容指纹均为 `adbc3bd5d27a620522e5a241ab6529fc2a0e7e1040e7bdc819a3f6825ed18fa6` |
| 交易日历 | 960 个交易日，覆盖 2023-01-03 ~ 2026-12-18（由上证指数日线日期集合生成） |

## 快速开始

```bash
python3 -m venv .venv
./.venv/bin/pip install -e ".[dev]"

# 全量测试（不联网）
./.venv/bin/python -m pytest

# 真实抓取 3 只票的日线并落库（联网）
./.venv/bin/python scripts/stage0_ingest.py --db data/stockpassion.db

# 重新生成交易日历 fixture（联网）
./.venv/bin/python scripts/build_calendar_fixture.py --start-year 2023 --end-year 2026
```

运行期产物（`data/*.db`、`.venv/`）不入库，见 `.gitignore`。

## 数据源实测结论

2026-12-18 在本环境逐个体测过，不是照文档假设：

| 来源 | 结论 | 证据 |
| --- | --- | --- |
| 同花顺 `d.10jqka.com.cn` | **可用**，带成交额/换手率 | 200，242 根/年，成交额与换手率字段齐全 |
| 腾讯 `web.ifzq.gtimg.cn` | **可用**，仅 OHLCV | 200，242 根/年，无成交额/换手率 |
| 新浪 `quotes.sina.cn` | 可用但只有 OHLCV | 200，6 个字段 |
| 东方财富 `push2his.eastmoney.com` | **不可用** | TLS 握手被中断：`SSL routines::unexpected eof while reading` |
| baostock | **不可用** | 10030 端口连接超时，登录报 10002007 |
| 网易 `quotes.money.163.com` | **不可用** | HTTP 502（http 与 https 均 502） |
| 雪球 `stock.xueqiu.com` | **不可用** | 需登录态，返回 `error_code 400016` |

因此主源取同花顺、校验源取腾讯；两者对同一段前复权的差异：
600000.SH 价格最大差 0.001 元、000001.SZ 0.003 元、600519.SH 0.077 元（相对约 0.005%），
成交量最大差 50 股（腾讯按整手取整，同花顺精确到 1 股）。

## 字段可得性

* 可得：日期、代码、开、高、低、收、成交量（股）、成交额（元）、换手率（%）
* **查不到：复权因子**。两个源都不发布；用「前复权/不复权收盘价比值」反推，
  实测 600000.SH 2024 年前 25 个交易日比值漂移达 1.24%（源价格只有 0.01 元精度），
  噪声大于信号，故 `adj_factor` 列保留但填 NULL，并同时保存 `raw` 与 `forward` 两套价格。
* 查不到：腾讯口径的成交额与换手率（字段为 NULL）。

## 目录

```
src/stockpassion/
  calendar.py          交易日历（覆盖区间外报错，不猜）
  db.py                SQLite 建表/幂等写入/内容指纹
  models.py            DailyBar 与入库前不变量校验
  symbols.py           代码标准化（600000 -> 600000.SH）
  http.py              标准库 HTTP 客户端（UA/超时/重试）
  sources/ths.py       同花顺日线适配器（主源）
  sources/tencent.py   腾讯日线适配器（校验源）
scripts/
  build_calendar_fixture.py  从真实指数日线生成日历 fixture
  stage0_ingest.py           3 只票抓取落库 + 交叉核对 + 幂等自检
tests/                 91 个用例，样本全部为真实抓取报文
docs/architecture.md   模块边界、表结构、不变量
```
