# stockpassion 架构（Stage 0）

本文件只描述**已经存在且被测过**的东西。没有实现的能力不写进来。

## 1. 模块边界

依赖方向单向向下，上层可以依赖下层，下层不知道上层存在。

```
scripts/            CLI 入口：抓取、生成 fixture、冒烟自检
  ├── build_calendar_fixture.py
  └── stage0_ingest.py
        │
        ▼
stockpassion.sources.*      来源适配：HTTP -> list[DailyBar]
  ├── ths.py                同花顺（主源，含成交额/换手率）
  └── tencent.py            腾讯（校验源，仅 OHLCV）
        │
        ▼
stockpassion.models         DailyBar 数据结构 + 不变量校验
stockpassion.symbols        代码标准化
stockpassion.http           标准库 HTTP（超时/重试/UA）
        │
        ▼
stockpassion.db             SQLite 落库、查询、内容指纹
stockpassion.calendar       交易日历（独立于 db，可单独使用）
```

职责划分：

| 模块 | 只做 | 不做 |
| --- | --- | --- |
| `sources/*` | 抓取、解析、逐根校验、按区间过滤排序 | 不落库、不推导复权因子、不补缺失字段 |
| `models` | 定义字段、校验单根日线 | 不碰网络、不碰数据库 |
| `calendar` | 由真实日期集合回答「是否交易日」「前后交易日」 | 不内置手工假期表、不对覆盖区间外做任何推断 |
| `db` | 建表、幂等写入、按条件读、算内容指纹 | 不抓数据、不做业务口径判断 |

## 2. 数据表结构

SQLite，`data/*.db`。只做加法（`CREATE TABLE IF NOT EXISTS`），不重建表。

### bars —— 日线

| 列 | 类型 | 含义 | 备注 |
| --- | --- | --- | --- |
| `code` | TEXT | 标准代码，如 `600000.SH` | 主键之一 |
| `trade_date` | TEXT | 交易日 `YYYY-MM-DD` | 主键之一 |
| `adjust` | TEXT | 复权口径：`raw`/`forward`/`backward` | 主键之一，CHECK 约束 |
| `open` `high` `low` `close` | REAL | 开高低收（源精度 0.01 元） | NOT NULL |
| `volume` | INTEGER | 成交量，单位**股** | 可空 |
| `amount` | REAL | 成交额，单位**元** | 可空（腾讯口径为 NULL） |
| `turnover_rate` | REAL | 换手率，单位 **%** | 可空（腾讯口径为 NULL） |
| `adj_factor` | REAL | 复权因子 | **恒为 NULL：查不到**，见第 5 节 |
| `source` | TEXT | 来源标识 `ths`/`tencent` | NOT NULL |

主键 `(code, trade_date, adjust)`。表内**不存抓取时间**，抓取时间只出现在
`trading_days.source` 与文档里，目的是让「同一段数据两次落库」内容完全一致。

### trading_days —— 交易日历

| 列 | 类型 | 含义 |
| --- | --- | --- |
| `day` | TEXT | 交易日 `YYYY-MM-DD`，主键 |
| `source` | TEXT | 日期集合的来源说明（含抓取日期） |

### schema_meta

| 列 | 类型 | 含义 |
| --- | --- | --- |
| `key` | TEXT | 主键 |
| `value` | TEXT | 当前为 `schema_version` = `1` |

## 3. 不变量

入库前（`DailyBar.validate`）强制校验，违反即抛错，不做修正：

1. `adjust ∈ {raw, forward, backward}`
2. `open/high/low/close` 均为正数
3. `high >= max(open, close)`，`low <= min(open, close)`，`high >= low`
4. `volume >= 0`，`amount >= 0`，`turnover_rate >= 0`（可空，空表示查不到）

落库层保证：

5. `(code, trade_date, adjust)` 唯一；重复写入是覆盖而不是新增行
6. 内容指纹 `bars_digest` 只由行内容决定，与写入次数、插入顺序无关
7. 日历覆盖区间外查询抛 `CalendarCoverageError`，返回「查不到」而不是 `False`

数据源层保证：

8. 同一次抓取内同一日期出现两次即抛 `SourceError`，不允许静默覆盖
9. 返回结果按 `trade_date` 升序且去重
10. 源没有的字段一律 `None`，不估算、不用别的字段凑

## 4. 数据源契约

适配器只实现一个方法：

```python
def fetch_bars(code, start, end, *, adjust="forward") -> list[DailyBar]
```

* `code` 接受 `600000` / `600000.SH` / `sh600000`，内部统一标准化
* 北交所代码直接抛 `UnsupportedSymbolError`（Stage 0 未验证该板块数据源）
* 区间内没有数据返回空列表；网络/解析失败抛 `FetchError` / `SourceError`

已验证来源：

| 来源 | 复权能力 | 成交额 | 换手率 | 复权因子 |
| --- | --- | --- | --- | --- |
| 同花顺 | 不复权/前复权/后复权 | 有 | 有 | 无 |
| 腾讯 | 不复权/前复权 | 无 | 无 | 无 |

## 5. 已知限制（如实记录，不掩盖）

1. **复权因子查不到**。两个源都不发布。用同源「不复权 ÷ 前复权」收盘价比值反推时，
   因源价格只有 0.01 元精度，实测 600000.SH 2024 年前 25 个交易日比值在
   0.8231~0.8333 间漂移（1.24%），远大于真实因子应有的分段常数特征，
   故不填充该列，改为同时保存 `raw` 与 `forward` 两套价格序列。
2. 同花顺返回行的末 3 个字段（第 9~11 位）语义查不到，解析时忽略且不入库。
3. 同花顺前复权基准随最新交易日滚动，因此历史区间在不同时间抓取会有整体缩放差异；
   同一次抓取的区间内结果稳定。
4. 腾讯成交量按整手取整（100 股），与同花顺逐股数据存在 ≤100 股的差。
5. 交易日历范围受抓取年份限制（当前 2023-2026）；范围外一律报错，不推测。

## 6. 可复现性定义

「同一段数据跑两次结果一致」的口径：

* 同库重写：行数不变、`bars_digest` 不变
* 两个独立库各跑一次：`bars_digest` 相同
* 插入顺序反转：`bars_digest` 相同
* 上述三条都在 `tests/test_reproducibility.py` 里被断言，且已做变异验证
  （把指纹改成忽略 `close` 后测试立刻变红）
