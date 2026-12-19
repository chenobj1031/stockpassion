# stockpassion 架构（Stage 0 + Stage A + B1）

本文件只描述**已经存在且被测过**的东西。没有实现的能力不写进来。

## 1. 模块边界

依赖方向单向向下，上层可以依赖下层，下层不知道上层存在。

```
scripts/            CLI 入口：抓取、生成 fixture、冒烟自检、阶段 A 试跑、B1 验证、全量 raw、公司行为
  ├── build_calendar_fixture.py
  ├── stage0_ingest.py
  ├── fetch_universe_snapshot.py   全 A 快照（新浪列表接口）
  ├── select_pilot.py              确定性选 50 只试跑名单
  ├── run_pilot.py                 固定名单抓取 + 校验 + 报告（只写 raw）
  ├── b1_003011_validate.py        003011 单票：迁移 + raw/公告落库 + 复权比对
  ├── full_raw_ingest.py           全量 raw（0.js，8/12 线程、断点续跑、增量 no-op）
  ├── collect_actions_pilot.py     50 只试点公司行为公告采集 + PDF 原文核对 + 台账
  └── refresh_qfq.py               按覆盖门禁重算 qfq（只算 covered/no_event）
        │
        ▼
stockpassion.sources.*      来源适配：HTTP -> list[DailyBar]
  ├── ths.py                同花顺（主源，含成交额/换手率）
  └── tencent.py            腾讯（校验源，仅 OHLCV；备用入口 proxy.finance.qq.com）
        │
        ▼
stockpassion.models         DailyBar / CorporateAction / AdjustedBar + 不变量校验
stockpassion.symbols        代码标准化
stockpassion.http           标准库 HTTP（超时/重试/UA；404 抛 NotFoundError）
stockpassion.throttle       节流 + 指数退避 + 限流计数 + 中止阈值
stockpassion.adjust         官方除权参考价公式 -> 前复权/后复权（纯计算；前收严格校验）
stockpassion.recompute      覆盖台账门禁 + qfq 整只重算/陈旧清理 + 增量判定
        │
        ▼
stockpassion.db             SQLite 落库、查询、内容指纹（v3：+corporate_actions / bars_qfq / bars_legacy / coverage）
stockpassion.calendar       交易日历（独立于 db，可单独使用）
stockpassion.universe       股票池快照、分层与确定性选样（纯逻辑，不抓行情）
stockpassion.pilot          Stage A 试跑：抓取统计、覆盖校验、幂等、交叉核对
```

职责划分：

| 模块 | 只做 | 不做 |
| --- | --- | --- |
| `sources/*` | 抓取、解析、逐根校验、按区间过滤排序 | 不落库、不推导复权因子、不补缺失字段 |
| `models` | 定义字段、校验单根日线 / 公司行为 / 派生复权价 | 不碰网络、不碰数据库 |
| `calendar` | 由真实日期集合回答「是否交易日」「前后交易日」 | 不内置手工假期表、不对覆盖区间外做任何推断 |
| `db` | 建表、幂等写入、按条件读、算内容指纹 | 不抓数据、不做业务口径判断 |
| `throttle` | 请求间隔、429/403 退避、5xx/网络重试、计数与中止 | 不解析业务报文、不落库 |
| `universe` | 快照解析、分层、配额、确定性排序、跳过记录 | 不直接抓网络（抓取由脚本注入 fetcher） |
| `pilot` | 固定名单抓取编排、覆盖/OHLC 校验、幂等、交叉核对、报告 | 不改变选样结果、不修数据 |
| `adjust` | 由 raw 日线 + 公司行为按官方公式算 qfq/hfq；事件前一交易日 raw 缺失必须报错 | 不抓公告、不落库、不猜缺失的前收盘价 |
| `recompute` | 按覆盖台账门禁重算 qfq；基准日推进/新事件/修正/迟到 raw 整只替换；清理陈旧与不合格 qfq | 不抓数据、不猜事件 |

## 2. 数据表结构

SQLite，`data/*.db`。只做加法（`CREATE TABLE IF NOT EXISTS`），不重建表。

### bars —— 日线（raw 为真值）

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

**B1 起口径**：`adjust='raw'` 的行是唯一真值；`adjust='forward'` 的旧行是 Stage 0/A
遗留，保留不删但不再写入、不作真值。派生前复权价统一放 `bars_qfq`。

### corporate_actions —— 除权除息事件（v2 新增）

| 列 | 类型 | 含义 |
| --- | --- | --- |
| `code`, `ex_date`, `action_type` | TEXT | 主键；类型 ∈ cash_dividend / bonus_share / transfer_share / rights_issue |
| `cash_dividend_per_share` | REAL | 每股现金红利（元/股，按总股本折算，税前） |
| `share_ratio` | REAL | 每股送股/转增比例（按总股本折算） |
| `rights_price` | REAL | 配股价格（元/股） |
| `rights_ratio` | REAL | 每股配股比例 |
| `announcement_date` | TEXT | 公告日期 |
| `announcement_id`, `announcement_source`, `announcement_url` | TEXT | 公告 ID / 来源 / PDF 地址 |
| `total_shares`, `repurchase_shares`, `dividend_base_shares` | INTEGER | 公告披露的总股本、回购专户股数、参与分配股本 |
| `total_cash_dividend` | REAL | 分红总额（元） |
| `note` | TEXT | 备注 |

唯一键 `(code, ex_date, action_type)`；同一天多种类型分多行，复权时按 ex_date 合并。
CHECK 约束要求各类型必填字段非空（现金→每股现金红利；送转→比例；配股→价格与比例）。

### bars_qfq —— 前复权派生价（v2 新增）

| 列 | 类型 | 含义 |
| --- | --- | --- |
| `code`, `trade_date`, `basis_date` | TEXT | 主键；基准日是派生结果的一部分 |
| `open` `high` `low` `close` | REAL | 前复权价（四舍五入到 0.01 元） |
| `formula_version` | TEXT | 公式版本（当前 `szse_2026_4.4.2_ratio_v1`） |

只存价格，不存成交量/成交额/换手率（这些用 `bars` 的 raw 行）。后复权由
`adjust.compute_hfq` 实现并测试，B1 未落表。

### trading_days —— 交易日历

| 列 | 类型 | 含义 |
| --- | --- | --- |
| `day` | TEXT | 交易日 `YYYY-MM-DD`，主键 |
| `source` | TEXT | 日期集合的来源说明（含抓取日期） |

### schema_meta

| 列 | 类型 | 含义 |
| --- | --- | --- |
| `key` | TEXT | 主键 |
| `value` | TEXT | 当前为 `schema_version` = `2` |

### 迁移方式

`db.init_db` 只做加法：`CREATE TABLE IF NOT EXISTS` 建新表，并把 `schema_version`
从 1 更新到 2、再更新到 3；不重建 `bars`。P0 起 v3 新增 `bars_legacy` 与
`corporate_action_coverage`，并把 `bars` 中非 raw 的旧行移入 `bars_legacy`
（`legacy_reason='legacy_non_raw_not_truth'`），`bars` 只保留 raw 真值。
迁移逻辑由 `tests/test_db_b1.py` 用合成 v1 库做回归测试（旧行移入 legacy、重复迁移幂等）。

B1 文档中记录的 11,945 行旧库迁移结果属**文档记录，未能独立复核**：源库
`data/pilot_a.db` 为运行期产物未提交，后续复现时环境重置后已不存在。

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

公司行为与复权（B1 新增）：

11. `CorporateAction.validate`：类型合法；各类型必填字段齐全且互斥（现金行不带送转/配股，
    送转行不带现金/配股，配股行不带现金/送转）；总股本为正；回购专户/参与分配股本
    不超过总股本；必须带公告来源与公告 ID
12. `AdjustedBar.validate`：派生口径只能是 forward/backward；价格为正；OHLC 不变量；
    必须有公式版本
13. 公式层：只接受 raw 日线；同一代码；日期不重复；事件前收盘价取不到就抛
    `FormulaError`（查不到），不猜；除权参考价必须为正
14. `bars_qfq` 只接受 `adjust='forward'`；主键 `(code, trade_date, basis_date)`
    保证幂等，不同基准日分行存放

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
| 腾讯（备用入口） | 不复权/前复权 | 本适配器未启用 | 本适配器未启用 | 无 |

## 5. 已知限制（如实记录，不掩盖）

1. **第三方复权因子查不到**。两个行情源都不发布；用「不复权 ÷ 前复权」收盘价比值
   反推时因源价格只有 0.01 元精度，实测 600000.SH 2024 年前 25 个交易日比值在
   0.8231~0.8333 间漂移（1.24%），噪声大于信号，故 `bars.adj_factor` 保持 NULL。
   B1 起复权不再依赖该列：以 raw 为真值、由公司行为按官方公式自行计算派生 qfq
   （`bars_qfq`）。Stage 0 与阶段 A 实际落库为 `forward` 口径，未落 `raw`；
   B1 只为 003011 落了 raw（960 行），其余 49 只尚未回补 raw。
2. 同花顺返回行的末 3 个字段（第 9~11 位）语义查不到，解析时忽略且不入库。
3. 同花顺前复权基准随最新交易日滚动，因此历史区间在不同时间抓取会有整体缩放差异；
   同一次抓取的区间内结果稳定。
4. 腾讯成交量按整手取整（非科创板 100 股/手），与同花顺逐股数据存在 ≤100 股的差；
   **科创板（688/689）备用接口直接给股**，适配器已按板块换算（见第 8 节）。
5. 交易日历范围受抓取年份限制（当前 2023-2026）；范围外一律报错，不推测。
6. 北交所 360 只未纳入阶段 A：`normalize_code` 明确拒绝北交所代码。实测同花顺
   `hs_920000` 能返回 2024 日线，但腾讯校验源不支持（501），本阶段不扩大改动面。
7. 腾讯原端点 `web.ifzq.gtimg.cn` 在 2026-12-19 对本环境整体返回 HTTP 501（WAF），
   已改用腾讯备用官方入口 `proxy.finance.qq.com`；该入口单次最多 320 根且按结束
   日期往前取，适配器按 `[start, end]` 过滤。行尾附加字段（换手率、成交额等）未启用。
8. B1 自行计算的 qfq 与腾讯/同花顺存在系统性差异，这是**口径不同**而非数据错误：
   深交所规则 4.4.2 只规定**单次除权（息）参考价**公式；本项目用
   `k_D = 除权参考价 / 前收盘价` 对历史价格**比例连乘**，是本项目采用的历史复权
   构造方法（等比复权），**不是交易所规定的唯一历史前复权公式**；腾讯/同花顺
   采用减法口径。详见第 10 节与 `docs/b1_003011.md`。未为对齐第三方改公式。
9. 深交所规则 4.4.2 只写"股份变动比例"，未展开定义；本实现按公告惯例映射为
   每股送股 + 每股转增 + 每股配股比例（送转采用按总股本折算口径）。该映射已在
   `docs/b1_003011.md` 标注为"按公告惯例"；P0 的 50 只试点中真实出现的送转
   （如 001268 转增）按公告明示的每股转增比例核对；配股真实样本尚未验证。
10. **信号基准未验证**：当前没有信号/回测模块；历史信号基准日接线未验证，
    不得宣称已无未来函数；本次范围内不接信号。
11. B1 只落了 003011 一只：raw 960 行、qfq 242 行（2024 窗口）、公司行为 6 条；
    后复权已实现并测试但未落表；其余 49 只与全市场尚未回补 raw / 重算 qfq。

## 6. 可复现性定义

「同一段数据跑两次结果一致」的口径：

* 同库重写：行数不变、`bars_digest` 不变
* 两个独立库各跑一次：`bars_digest` 相同
* 插入顺序反转：`bars_digest` 相同
* 上述三条都在 `tests/test_reproducibility.py` 里被断言，且已做变异验证
  （把指纹改成忽略 `close` 后测试立刻变红）

## 7. 阶段 A 试跑设计（固定写死）

### 7.1 固定名单选法

* 股票池：`pilot/universe_snapshot_20261219.csv`（新浪列表接口真实快照，5582 只，
  含沪主板 1700 / 深主板 1494 / 创业板 1411 / 科创板 617 / 北交所 360；市值字段
  `mktcap_wan` 为源值，单位万元）。北交所剔除，剩 5222 只。
* 分层：板块 × 板块内市值三等分档（`(mktcap_wan, symbol)` 升序后按
  `[0,n//3)`、`[n//3,2n//3)`、`[2n//3,n)` 切低/中/高）。
* 配额（合计 50）：沪主板 5/5/5、深主板 5/4/4、创业板 4/4/4、科创板 4/3/3。
* 层内顺序：`sha256("<seed>|<symbol>")` 升序，seed=`stockpassion-stageA-2024-v1`。
* 代码前缀多样性：层内优先取「该板块尚未出现过的 3 位前缀」中哈希最小者。
* 资格判定：按顺序逐只探测 2024 年日线（同花顺），非空且可解析才合格；
  空数据或来源数据异常记入 `skips` 并写原因，继续取下一只直到配额满。
* 产物：`pilot/pilot_50.json`（规则、种子、50 只明细、跳过清单、统计）。
  可复现性由测试 `test_committed_pilot_list_is_reproducible` 锁定：用同一快照
  + 记录在案的跳过集合重跑选样算法，必须得到完全相同的 50 只与顺序。

### 7.2 抓取与校验口径

* 区间：2024-01-01 ~ 2024-12-31，前复权；应到交易日 242 天（来自日历 fixture）。
* 节流：单只间隔 0.3s；重试最多 2 次，退避 2s→4s；429/403 计限流。
* 停止条件：失败 > 2 只（>5%）或 总耗时 > 300s 或 累计限流 ≥ 3 次 → 中止并报告。
* 覆盖：按日历交易日集合做差集算缺失天数；非交易日单独计数；原因查不到就写查不到。
* OHLC：解析时逐根强制不变量（`DailyBar.validate`），报告中再统计异常数。
* 幂等：本轮全部行原样重写一遍，要求行数与 `bars_digest` 都不变。
* 交叉核对：确定性挑 5 只（4 个板块各取 `sha256("crosscheck|<code>")` 最小者，
  再按全局哈希补 1 只）。口径事先写死：日期序列完全一致；成交量差 ≤100 股；
  价格相对差 ≤0.05%。

## 8. 阶段 A 实测记录（2026-12-19）

* 股票池快照：N=5582，耗时 12.9s，请求 57 次，重试 0，限流 0。
* 选样：探测 52 只，选中 50 只，跳过 2 只（688806 泰诺麦博、688785 恒运昌：
  2024/2025 年接口 404、2026 年有数据，**推断**为 2026 年上市，未核实公告），
  耗时 15.5s，请求 52 次，重试 0，限流 0。
* 试跑：50/50 成功，落库 11945 行，总耗时 18.5s，单只平均 0.37s，请求 51 次，
  重试 1 次（605138 盛泰集团 一次瞬时错误后重试成功），限流 0。
* 幂等：重写 11945 行后行数不变，指纹 `a18ed95e4489…` 前后一致。
* 覆盖：48 只满 242 天；2 只不足：
  * 600287 苏豪时尚 N=241，缺 2024-07-08；腾讯同日也缺（两源一致），原因查不到
    （推断可能停牌，未核实公告）。
  * 301571 国科天成 N=88，2024-08-21 起有数据；同花顺 2023 年 404、腾讯 2024 年
    同样 88 根（两源一致），推断为 2024-08-21 上市，未核实公告。
* OHLC 异常 0 天、非交易日 0 天、零成交量 0 天。
* 交叉核对 5 只（腾讯备用入口）：
  * 4 只通过（603266、300080、688213、301006）：日期一致，价格最大相对差 0%，
    成交量最大差 0~50 股。
  * 003011 海象新材：日期一致、成交量最大差 50 股，但价格最大相对差 0.1056%
    超过事前 0.05% 阈值，按事前口径判**未通过**。逐日核查：两源**不复权价
    242 天完全一致（最大差 0.0）**；差异仅在前复权，腾讯整体比同花顺高 0.01 元
    （1 个最小价位，242 天全部 +0.01），属复权取整差异。是否把容差改为
    「绝对差 ≤0.01 元或相对差 ≤0.05%」需使用者确认，本阶段未擅改口径。
* 腾讯成交量单位实测：科创板（688）备用接口直接给股（5 只 688 股票 ×242 天，
  源值÷同花顺股数恒为 1.000）；其他板块给手（×100）。适配器已按板块处理。

## 9. B1 复权公式（官方来源 + 推导）

### 9.1 官方公式

《深圳证券交易所交易规则（2026 年修订）》（2026-07-06 施行）第 4.4.2 条，PDF 第 26 页：

> 除权（息）参考价＝〔（前收盘价-现金红利）+配股价格×股份变动比例〕÷（1+股份变动比例）

官方 PDF：http://docs.static.szse.cn/www/lawrules/rule/trade/W020260424690713155663.pdf
（2023 年修订版 4.4.2 同文：http://docs.static.szse.cn/www/lawrules/rule/repeal/rules/W020230217564423808793.pdf）

变量口径：
* 前收盘价 = 除权除息日前一交易日的**不复权**收盘价；
* 现金红利 = **按总股本折算的每股现金红利** = 分红总额 ÷ 总股本（003011 公告明确此口径；
  回购专户不参与分红时，公告给出的正是按总股本折算值，如 0.5941625 而非 0.60）；
* 股份变动比例 = 每股送股 + 每股转增 + 每股配股比例（规则原文未展开；送转按公告
  "按总股本折算的每股转增比例"口径，例：维峰电子 2026-05-19 公告；配股按每股配股比例）。

### 9.2 前复权 / 后复权与基准日

* 事件因子 `k_D = 除权（息）参考价_D ÷ 前收盘价_D`。
* 前复权（基准日 B）：`qfq(t) = raw(t) × Π_{D: t < D ≤ B} k_D`，只输出 `t ≤ B`；
  基准日当天 qfq = raw；基准日之后的事件不纳入。
* 后复权（基准日 B）：`hfq(t) = raw(t) ÷ Π_{D: B < D ≤ t} k_D`，只输出 `t ≥ B`。
* 多事件累计：因子**连乘**（等比），不使用"raw − Σ现金红利"的减法口径。
* 取整：全程 Decimal，输出价 ROUND_HALF_UP 到 0.01 元；公式版本
  `szse_2026_4.4.2_ratio_v1`。

### 9.3 与第三方口径的差异（如实报告，未改公式对齐）

* 腾讯：`raw − Σ(按总股本折算的每股现金红利)`（减法）；
* 同花顺：`raw − Σ(每10股派现 ÷ 10)`（减法且未折算回购专户，如 0.60 而非 0.5941625）；
* 本公式：比例连乘（等比）。多次分红下与减法口径系统性不同，差异随历史价格水平变化。

## 10. B1 实测记录：003011（2026-12-19）

* 数据：raw 日线 2023-01-03 ~ 2026-12-18 N=960，覆盖日历 960/960 天（缺 0 多 0）；
  公司行为 2023-2026 共 6 次，全部为现金分红（无送股/转增/配股），公告来源巨潮，
  ID 与 PDF 地址见 `tests/fixtures/corporate_actions_003011_2023_2026.json`。
* 回购专户：2024-05-31 事件总股本 102,676,000、回购专户 998,950、参与分配
  101,677,050、分红总额 61,006,230，每股现金红利 0.5941625（< 0.60）。
* 手工算例 2024-01-02：raw 21.50 × 累计因子 0.9149723635 = 19.671906 → **19.67**；
  腾讯 20.01（减法、折算口径）；同花顺 20.00（减法、未折算口径）；差 -0.34 / -0.33。
* 逐日比对 2024（N=242，qfq 收盘 − 对方收盘）：
  * vs 同花顺：min -0.33 / max +0.54 / 中位 +0.21 / 绝对中位 0.23 / >0.01 元 236 天；
  * vs 腾讯：min -0.34 / max +0.53 / 中位 +0.20 / 绝对中位 0.22 / >0.01 元 236 天。
* 落库（B1 当时记录，**文档记录，未能独立复核**：`data/pilot_a.db` 为运行期产物
  未提交，后续复现时环境重置已不存在）：schema 1→2，旧 bars 11,945 行指纹不变；
  新增 corporate_actions 6 行、bars_qfq 242 行（basis=2026-12-18）、bars raw 960 行
  （003011），重写全部幂等；遗留 forward 242 行保留。
* 查不到：2026 半年度权益分派公告（未检索到）、送股/配股（0 条）、转增（仅 2021 年
  2020 年度方案，不在区间）。
* 测试：全量 186 通过、0 失败、退出码 0；新增 28 个用例；4 处公式变异验证全部变红后还原。
* 详细报告：`docs/b1_003011.md`。

## 11. P0 修复与全量 raw + 增量（2026-12-19）

### 11.1 P0 修复（每项都有改前/改后测试）

1. **统一 raw 入库**：`stage0_ingest.py`、`run_pilot.py`、`pilot.fetch_and_store` 默认且
   只允许 raw（旧脚本传 `--adjust forward` 会被 argparse 拒绝，退出码 2）；
   `db.upsert_bars` 拒绝非 raw；`init_db` 把旧 `bars` 中非 raw 行移入 `bars_legacy`
   （`legacy_reason='legacy_non_raw_not_truth'`），`bars` 只留 raw 真值，不作为 qfq 输入。
   测试：`test_raw_ingest.py`、`test_db.py::test_non_raw_upsert_is_rejected`、
   `test_pilot.py::test_run_pilot_defaults_to_raw_and_rejects_forward`、
   `test_db_b1.py::test_migration_v1_to_v3_moves_legacy_forward_and_is_idempotent`。
2. **覆盖台账**：新增 `corporate_action_coverage`（code PK，status ∈ covered/no_event/
   uncollected/unverifiable，batch，checked_on，note）。qfq 只对 covered/no_event 计算；
   uncollected/unverifiable 或无台账一律不写 qfq，已有陈旧 qfq 会被清理。
   测试：`test_recompute.py` 覆盖门禁/无台账/covered 无事件/撤销覆盖清理。
3. **增量重算**：`recompute.refresh_qfq_for_code` 按基准日整只重算并替换（旧基准日行删除），
   `refresh_all_qfq` 统一清理不合格 qfq；支持基准日推进、新事件、修正事件、迟到 raw、
   重复执行、陈旧清理；测试断言库内结果集与 `compute_qfq` 完全一致。
   测试：`test_recompute.py`（基准推进/新事件/修正事件/迟到 raw/幂等/陈旧清理/门禁）。
4. **前收严格校验**：`compute_event_factors` 必须使用交易日历上的前一交易日 raw 收盘价；
   该日缺失直接抛 `FormulaError`，禁止回退到更早日期。003011 缺 2024-05-30 场景测试：
   旧逻辑会拿 2024-05-29 的 15.16，新逻辑报错。
   测试：`test_adjust.py::test_strict_prev_trading_day_no_fallback`、
   `test_adjust_003011.py::test_missing_prev_trading_day_raw_raises`。
5. **信号基准**：当前没有信号/回测模块；**历史信号基准日接线未验证，不得宣称已无未来函数**；
   本次范围内不接信号。

### 11.2 全量 raw（沪深 A 股，不含北交所）

* 范围：`pilot/universe_snapshot_20261219.csv` 沪深 A 股 **N=5222** 只；交易日历
  **N=960** 天（2023-01-03 ~ 2026-12-18）；数据用同花顺 `00/0.js` 不复权全历史报文
  （一只票一次请求，已验证 600000 的 2024 年 242 根与分年 raw 报文逐根相等）。
* 断点续跑（`data/full_raw_checkpoint.json`）与限流退避：
  * 第 1 轮（12 线程）：完成 5197 只，失败 25 只（均为 502/网络重试耗尽），
    落库 4,817,665 行，耗时 358.9s，限流 0；
  * 第 2 轮续跑：完成 5219 只，失败 3 只（原因是 0.js 含 2000 年历史行 OHLC 不自洽，
    解析器校验了全历史；改为按目标区间先过滤再校验），落库 +20,514 行；
  * 第 3 轮续跑：完成 **5222 只，失败 0，跳过 0**，落库 +2,880 行。
* 最终：**股票数 5222，raw 行数 4,841,059，失败 0，跳过 0**，三轮累计耗时约 367.8s，
  请求 7748 次，重试 2498 次，限流 0。
* **指纹更正（第二轮独立复核发现）**：原记录的 `17508d66…` 无法跨次复现，原因已查明：
  同花顺 `0.js` 的 `turnover_rate`（第 8 列）在不同请求间随机有值/空值（000070 三次请求
  两次有值一次为空；两次全量 347 只票仅该列不同，其余 OHLCV/成交额/来源逐行一致，
  去换手率指纹两边均为 `f45524e9…`）。为保证全量 raw 可复现，全量/增量链路统一不落
  该不稳定列（turnover_rate=NULL，按“查不到/不稳定”处理）；重算后指纹为
  `bd529eea51e39ff28d9c3faef45b8f7562fd90c008bd4aed0e9b3c57d79a1939`。
* 完整性：全部 raw 行的交易日都在日历内（非交易日 0 行）；`bars` 非 raw 行 0；
  `bars_legacy` 0 行（新库无旧 forward）；每股行数 min 9 / 中位 960 / max 960，
  其中 3850 只满 960 天（其余为区间内上市或停牌）；turnover_rate 全为 NULL。
* 增量（第二轮修复后按每只票判断，见 11.5）：2026-12-19 为非交易日，raw 待抓 0 只
  （5222 只均为已最新/已检查）；首轮因 raw 指纹变化重算 50 只 qfq，再次运行
  raw_noop=True、qfq computed=0/skipped_unchanged=50、整体 noop=True；
  行数 4,841,059、raw 指纹 `bd529eea…`、qfq 行数 47,211、qfq 指纹 `c0f6b003…` 均不变。

### 11.3 公司行为第一批（50 只试点）

* 巨潮资讯网检索（关键词：权益分派/利润分配/利润分派/分红派息/分派/实施/转增股本/送股/配股）
  + 下载 PDF 原文 `pdftotext` 抽取，结果固化在 `pilot/actions_pilot50_20261219.json`。
* 50 只：**covered 41、no_event 9、unverifiable 0**，事件 **155** 条，耗时 122.9s。
  * covered 含 003011（6 条，与 B1 已核实 fixture 逐字段一致）、001268（现金+转增）、
    600941 中国移动（8 条，公告表述为“利润分派A股实施公告”，已纳入核对；A 股实施公告
    未披露总股本 → total_shares 为 None，不猜）；
  * no_event 9 只均用扩展关键词复核无实施公告（如厦门信达/遥望科技/全通教育等
    2023-2026 均为“不进行利润分配”或检索 0 条）；600941 曾被旧关键词漏判，已修正；
  * 其余 5172 只台账状态为 **uncollected（未覆盖）**，不写 qfq。
* 覆盖台账（全市场 5222 只）：covered 41 / no_event 9 / uncollected 5172 /
  unverifiable 0；所有 code 均为标准代码（如 003011.SZ），已清理误写入的 6 位代码行。
* qfq：只对 50 只 covered/no_event 计算，basis=2026-12-18，**50 只 / 47,211 行**，
  失败 0，门禁外代码 qfq 行数 0，指纹
  `c0f6b003638e32cf23a4ea362360f5b3de7fa0ef3ad34b4720e9f38e0f3e73fc`。
  003011 两个用例：qfq(2024-01-02, basis=2026-12-18)=**19.67**；
  qfq(2024-01-02, basis=2024-01-02)=**21.50**（=raw），均通过。

### 11.4 测试与变异验证

* 全量测试：**230 用例，230 通过，0 失败，0 跳过，退出码 0**（不联网）。
* 变异验证（全量套件实测，原始日志在 `docs/mutation_p0.txt` / `docs/mutation_b1.txt` /
  `docs/mutation_incremental.txt`）：
  * P0：bars 允许非 raw → 2 failed, 228 passed；取消 legacy 迁移 → 1 failed, 229 passed；
    前收缺失回退旧日期 → 2 failed, 228 passed；覆盖门禁失效 → 1 failed, 229 passed。
  * B1 公式：忽略送转比例 → 5 failed, 225 passed；多事件改加法 → 6 failed, 224 passed；
    忽略现金红利 → 13 failed, 217 passed；除权日当天也乘因子 → 7 failed, 223 passed。
  * 增量修复：退回全库 MAX 整体 no-op → 2 failed, 228 passed；失败也记已检查 → 1 failed, 229 passed；
    raw no-op 时跳过 qfq → 1 failed, 229 passed；空数据不记已检查 → 2 failed, 228 passed。
* 运行期产物（未提交）：`data/stockpassion.db`（610MB）、`data/full_raw_checkpoint.json`、
  `data/reports/*`。详见 `docs/p0_full_raw.md`。

### 11.5 第二轮复查修复：增量按票判断（2026-12-19）

**改前 bug**：`run_incremental` 用全库 `MAX(trade_date)` 判断整体 no-op。实测股票 A 到
12-18、股票 B 停在 12-17 时整体 no-op，B 漏补；部分股票失败后重试也会被跳过；
且 raw no-op 时 qfq 重算不执行。

**改后**（schema v4，只加两张表）：

* `ingest_state(code PK, raw_checked_through)`：按每只票记录 raw 已检查到的目标交易日；
  空数据/停牌检查成功也记录（下次不重复抓）；**失败不记录**（下次重试）。
* `qfq_state(code PK, basis_date, raw_digest, actions_digest, formula_version)`：
  记录每只票 qfq 上次计算时的输入指纹。
* `plan_incremental_raw` 按每只票最后 raw 日期 / `raw_checked_through` 决定是否抓取，
  不再看全库 MAX。
* raw 阶段与 qfq 阶段完全独立：即使 raw no-op / 非交易日，`refresh_qfq_changed` 仍会
  按 `qfq_state` 判断是否需要重算；因此非交易日只修公司行为时 qfq 仍能刷新。
* 回归测试：`tests/test_incremental.py`（一只最新一只落后、部分成功/失败重试、
  非交易日 no-op、空数据/停牌记录、公司行为修正触发 qfq 重算）。

### 11.6 全量数字独立复核路径

在 `/tmp` 新库重跑一遍全量 raw（不提交 610MB 库）：

```bash
./.venv/bin/python scripts/full_raw_ingest.py --mode full --workers 12 --interval 0.03 \
    --max-retries 4 --backoff-base 0.5 --max-rate-limit-hits 5 \
    --max-total-rate-limit-hits 15 --fresh \
    --db /tmp/verify_full2.db --checkpoint /tmp/verify_full2_checkpoint.json \
    --report /tmp/verify_full2_report.json
# 若首轮有瞬时失败（HTTP 502 等），同库同断点去掉 --fresh 续跑
```

独立复核结果（2026-12-19，新库 `/tmp/verify_full2.db`）：首轮 5222 只中 3 只遇到
同花顺 502 瞬时失败（002516.SZ、300463.SZ、300597.SZ），落库 4,838,184 行、耗时
197.6s；同库断点续跑 1.5s 补齐 3 只后：股票数 5222、日历 960 天、raw 行数 4,841,059、
失败 0、跳过 0、指纹 `bd529eea51e39ff28d9c3faef45b8f7562fd90c008bd4aed0e9b3c57d79a1939`，
与正式库一致。第一次独立复跑时发现原指纹 `17508d66…` 因换手率列不稳定无法复现，
已按 11.2 修正并重跑；详见 `docs/p0_full_raw.md` 第 8 节。

## 12. 信号基准声明

当前仓库**没有信号/回测模块**。历史信号的基准日接线**未验证**，不得宣称"已无未来函数"。
本次 P0 范围内不接信号；后续接信号时需单独验证基准日（basis_date）与可得数据时点，
并补相应回归测试。
