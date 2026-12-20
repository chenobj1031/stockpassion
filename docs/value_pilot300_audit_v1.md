# 价投 300 只小回测独立复核报告 v1

日期：2026-12-20（Asia/Shanghai）  
审计对象：分支 `trae/agent-fae018ce64e06990`，HEAD `a868b4d891ee08842934170456483810f9173a66`  
审计方式：Release 数据解压到 `/tmp`，只读查询；代码单独克隆到 `/tmp/value300_audit_a868/src`；未修改生产代码、未写原库、未重跑历史采集任务、未提交。

## 1. 结论先行

1. **先停下：发现足以影响收益解释的样本前视。** 核心层用 **2026-12-20 的市值快照**排序、分桶和等距抽样，同时剔除了截至 2026 年已退市的股票以及 `risk_status` 中有过风险警示的股票。最终实际发生买入的 **18 只全部来自这个核心层**。因此，“名单在抓数前冻结”只能证明先定名单、后抓数据，**不能证明名单在 2021 年可事先构建**。20.11% 的账面收益可以复现，但不能据此声称策略在 2021 年可实施，也不能把超额解释成无偏的选股能力。按任务要求，发现前视后已停止扩展审计，没有自行修复或重算剔除前视后的收益。
2. **报告数字本身可复现。** 使用提交代码和三个 Release 库，总收益 **20.1138%**、年化 **3.2477%**、最大回撤 **-14.2913%**、夏普 **0.4946**、基准 **-3.1555%**、总超额 **+23.2693pp**、成交 **155 笔**、评估 **2,703 次/通过 60 次**、平均持仓 **8.7114 只**、平均现金 **69.4354%**、换手 **1.7992x**，与作者四舍五入后的报告一致。
3. **已查到的 PIT 边界没有发现 2020 年报提前使用。** 2021-01-04 可用的 2020 年报为 **0**；公告日为 2021-04-30 的 **20 只**全部在 2021-05-06 生效，在 2021-04-30 信号日可用数为 **0**。前三个复核日 2020 年报可用数 **252/279/281**，与报告一致。估值窗口代码只取 `trade_date <= signal_day`，未发现直接读取信号日之后估值的表达式；但历史财务数值是否保留了最初披露版本，现有字段不能证明，仍属“查不到”。
4. **不能写“选股没有超额”。** 按用户指定的平均投资比例 **30.5646%** 配 H00985、其余现金，静态线性对照总收益约 **-0.9645%**：低仓位在基准下跌中相对全基准少亏约 **2.1910pp**，剩余组合收益差约 **21.0783pp**。换成每日固定 30.5646% 再平衡，选股及组合效应残差约 **18.6509pp**；按组合前一日实际仓位路径配基准，残差约 **13.6730pp**。三种口径残差都为正，但它仍是“选股 + 仓位变化 + 分红处理 + 费用 + 样本偏差”的混合残差，**不是纯 alpha**。
5. **全量测试数量真实，但没有挡住样本前视。** 独立运行结果为 **363 passed、0 failed、5 skipped，退出码 0**。其中样本测试直接断言 JSON 的 `frozen_before_fetch is True`，这只是文件自我声明；测试没有检查市值、退市状态和 ST 历史是否在 2021 年已知。按任务要求应做的 **5–8 处独立变异尚未执行**，作者日志中的 12 处变异本轮只阅读、未重跑，不能算作本轮独立验证。

**建议使用者做什么：** 先不要把 20.11% 或 +23.27pp 当成策略有效证据，也不需要操作实盘。下一步若要继续，应先由生产代码负责人把样本改成 2021 年可构建的 PIT 股票池，再在临时副本重跑；本轮没有改代码。

---

## 2. 数据下载、校验与隔离

### 2.1 Release 校验

三个附件均从 `https://github.com/chenobj1031/stockpassion/releases/download/<tag>/` 下载，SHA256 与附件 `.sha256` 文件一致。pilot 压缩包大小和完整 SHA256 也与任务给定值一致。

| 库 | Release tag | 压缩包 bytes | SHA256 |
| --- | --- | ---: | --- |
| raw | `data-raw-20261220` | 178,559,825 | `26382581d890ae6e6d0af6149b1124f0266ae6d122260ddbe01e80f2740af73c` |
| pit | `data-pit-20261220` | 81,992 | `80b220556e103364ce56a6f58ed0bf9fd82be70515d494db9a14a097a24cc63c` |
| pilot | `data-value-pilot300-20261220` | **37,752,767** | **`c1c87a6afb88fccebe9b96571b1add9f4ef31730b9faa58e06113a7d7bf602f8`** |

解压位置：

- `/tmp/value300_audit_a868/dbs/raw.db`
- `/tmp/value300_audit_a868/dbs/pit.db`
- `/tmp/value300_audit_a868/dbs/pilot.db`

解压后 SHA256 分别为：

- raw：`8cea9281caa8a2b5463764262118694c3667411f24cba4bfd372e37211cc0c58`
- pit：`555fe31163c2bbbc36187cd929d4b69118a540fbcc291fd82b837e84e77cb216`
- pilot：`18b0ecccfbb638a3117ed62fd4ad1e13461fd8c84ec60e27f4f2d16ca73a588a`

### 2.2 规模核对

以下均直接查 `/tmp` 副本：

| 项目 | 要求/报告 | 独立查询结果 |
| --- | ---: | ---: |
| raw `bars` 行数 | 6,959,413 | **6,959,413** |
| raw 股票数 | 5,222 | **5,222** |
| raw 日期范围 | 2021-01-04~2026-12-18 | **一致** |
| `pit.stock_life` | 5,438 | **5,438** |
| listed / delisted | 5,222 / 216 | **5,222 / 216** |
| H00985 | 1,445 行 | **1,445** |
| pilot `stocks` | 300 | **300** |
| pilot `valuation_daily` | 526,743 | **526,743** |
| pilot `raw_bars` | 647,078 | **647,078** |
| pilot `financial_reports` | 4,068 | **4,068** |
| pilot `corporate_actions` | 2,110 | **2,110** |
| 停牌填充剔除表 | 2,235 | **2,235** |

可复现命令：

```bash
sqlite3 -readonly /tmp/value300_audit_a868/dbs/raw.db \
"SELECT COUNT(*), COUNT(DISTINCT code), MIN(trade_date), MAX(trade_date) FROM bars;
 SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM benchmark_h00985;"

sqlite3 -readonly /tmp/value300_audit_a868/dbs/pit.db \
"SELECT COUNT(*), SUM(status='listed'), SUM(status='delisted') FROM stock_life;"

sqlite3 -readonly /tmp/value300_audit_a868/dbs/pilot.db \
"SELECT (SELECT COUNT(*) FROM stocks),
        (SELECT COUNT(*) FROM valuation_daily),
        (SELECT COUNT(*) FROM raw_bars),
        (SELECT COUNT(*) FROM financial_reports),
        (SELECT COUNT(*) FROM corporate_actions),
        (SELECT COUNT(*) FROM valuation_suspension_removed);"
```

---

## 3. 危害分级发现

### 3.1 【高】核心层存在终点市值、退市状态和历史 ST 前视，且所有买入都来自该层

**结论：** 这不是“财务公告日提前”那类前视，而是**构建样本池时使用了回测终点才知道的信息**。它会让分层样本偏向终点仍上市、未曾被风险警示、并按终点市值选出的公司。实际交易又全部来自这一层，因此足以影响 20.11% 收益的可实施性和代表性。未量化剔除影响，不能估算“修正后还剩多少”。

**证据链：**

1. 选股输入快照是 2026-12-20 文件，样本 `as_of` 为 2026-12-18：
   - [pilot/value_pilot300.json](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/pilot/value_pilot300.json)
   - 快照 SHA256 与 JSON 记录一致：`98b4bbcec552f72a3115336065f61ff612a4d9a81382ad219a967fd8e62fbe61`。
2. 核心池明确要求 `info["status"] == "listed"`，并排除 `code in risk`。这里的 `status` 和 `risk` 来自含 2026 年状态的 `pit.db`；`risk` 是全部风险警示区间，不是 2021 年之前的区间：
   - [scripts/build_value_pilot300.py:287-308](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/scripts/build_value_pilot300.py#L287-L308)
3. 核心层按 `mktcap_wan` 排序、分市值五档并等距抽取；该字段来自上述 2026-12-20 快照：
   - [scripts/build_value_pilot300.py:105-144](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/scripts/build_value_pilot300.py#L105-L144)
   - [scripts/build_value_pilot300.py:163-173](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/scripts/build_value_pilot300.py#L163-L173)
4. 独立读取冻结 JSON：核心层 **206 只**，其中 `status=delisted` **0 只**、带 ST 层说明 **0 只**；206 只均有终点市值。
5. 从复现交易记录提取买入代码并与样本层连接：**18 只买入股票全部含“核心”层标签**，没有一只来自退市、ST、金融或 2021 后上市层。

可用以下 Python 在已复现的 `/tmp` 结果上核对：

```bash
python - <<'PY'
import json
from pathlib import Path
A=Path('/tmp/value300_audit_a868')
sample=json.loads((A/'src/pilot/value_pilot300.json').read_text())['stocks']
core=[s for s in sample if '核心' in s['strata']]
r=json.loads((A/'work/base_result.json').read_text())
buys={t['code'] for t in r['trades'] if t['side']=='buy'}
print('core',len(core),'delisted',sum(s['status']=='delisted' for s in core),
      'ST-tagged',sum('ST' in s['strata'] for s in core))
print('buy N',len(buys),'all core',all(c in {s['code'] for s in core} for c in buys))
print(sorted(buys))
PY
```

**“冻结”能证明到什么程度：** `dd284dc` 先加入样本文件，后续提交才加入采集器、引擎和报告；样本 blob 从 `dd284dc` 到 `a868b4d` 未变化。这支持“提交顺序上先冻结名单”。但 `frozen_before_fetch: true` 是 JSON 自我声明，Git 时间也不能单独证明实际联网抓数时刻。更重要的是，**冻结时间早于财务/估值抓数，不等于选股输入具备 2021 年 PIT 性**。

**补充代表性限制：** 退市 30、ST 20、新股 30 等是按未来结果分层的刻意 oversample。即使核心层修正，这个 300 只样本仍不是 2021 年全市场可投资组合，和 H00985 的全市场比较只能叫“该分层研究样本结果 vs 基准”。报告已披露部分缺口，但没有明确写出核心池的终点状态和终点市值前视。

### 3.2 【低/报告准确性】“中位绝对偏离”实际用了带符号偏离

**证据：** [src/stockpassion/value_pilot/collect.py:727-735](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/collect.py#L727-L735) 中 `gap = (raw_open - reference) / reference`，随后 `gaps_sorted = sorted(gaps)`，`median_abs_gap = gaps_sorted[len(gaps_sorted)//2]`。这里没有对 `gap` 取绝对值；变量名和报告第 4.2 节“中位绝对偏离 0.17%”因此不准确。均值使用了 `abs(g)`，最大值也使用了绝对值。

**影响：** 0.17% 只能称“带符号偏离的中位数”，不能直接说明绝对误差中位水平。真正的绝对偏离中位数本轮未重算；按停止条款未继续扩展数据核验，因此**不给出修正值，也不猜测**。这不影响回测收益计算，因为它只是数据质量汇总指标。

### 3.3 【低/复现体验】指定仓库外 `--out` 时，报告已写完但进程退出码为 1

**证据：** [scripts/run_value_backtest.py:624-626](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/scripts/run_value_backtest.py#L624-L626) 先写报告，再执行 `args.out.relative_to(ROOT)`。本轮把输出放在 `/tmp/value300_audit_a868/work/reproduced_report.md`，触发：

```text
ValueError: '/tmp/value300_audit_a868/work/reproduced_report.md'
is not in the subpath of '/tmp/value300_audit_a868/src'
```

实测退出码 **1**，耗时约 **82 秒**，但 32,633 bytes 的报告已完整生成。使用仓库内输出路径或直接调用 `engine.run_backtest` 不受影响。作者正常复现命令未指定仓库外 `--out`，所以这不是收益数字不一致。

---

## 4. 复现结果逐项对照

复现使用 `PYTHONPATH=src`，只读打开 pilot/raw/pit。完整结果另存于本轮 `/tmp/value300_audit_a868/work/base_result.json`，终端摘要在 `base_metrics.log`。

| 指标 | 报告值 | 本轮复现值 | 差异/结论 |
| --- | ---: | ---: | --- |
| 总收益 | 20.11% | **20.11384473%** | 四舍五入一致 |
| 年化收益 | 3.25% | **3.24774865%** | 一致；年化为 N/252 的 5.7341 年 |
| 最大回撤 | -14.29% | **-14.29132321%** | 一致 |
| 夏普 | 0.49 | **0.49461681** | 一致；日收益总体标准差 × √252，无风险利率 0 |
| H00985 总收益 | -3.16% | **-3.15550462%** | 一致 |
| H00985 年化 | -0.56% | **-0.55761157%** | 一致 |
| 超额（收益差） | +23.27pp | **+23.26934935pp** | 一致 |
| 成交笔数 | 155（买 83/卖 72） | **155（83/72）** | 一致 |
| 评估数/通过数 | 2,703 / 60 | **2,703 / 60** | 一致 |
| 平均持仓 | 8.71 只 | **8.71141869** | 一致 |
| 最高持仓 | 13 只 | **13** | 一致 |
| 平均现金权重 | 69.44% | **69.43539975%** | 一致 |
| 平均价投腿 | 30.56% | **30.56460025%** | 一致 |
| 日间最高腿位 | 45.63% | **45.62847033%** | 一致 |
| 累计换手 | 1.80x | **1.79923306x** | 一致；买卖成交额/平均权益 |
| 年化换手 | 0.31x | **0.31377629x** | 一致 |

复现还得到：期末权益 **120,113,844.73 元**，期末现金 **72,037,667.83 元**，期末持仓市值 **48,076,176.90 元**。

### 4.1 独立现金/持仓账本核对

没有采用引擎自己的 `metrics` 自证，而是逐笔读取交易、分红、送转/配股事件，独立累计现金，并用 pilot 最后交易日收盘价计算期末持仓：

```text
初始资金                         100,000,000.00
期末现金（独立累计）              72,037,667.83
引擎期末现金                      72,037,667.83
现金差                                 0.00
期末持仓市值（独立股数×最后收盘）  48,076,176.90
引擎期末 leg_value                48,076,176.90
持仓市值差                             0.00
按股票现金流 + 期末市值汇总净利润  20,113,844.73
引擎期末权益 - 初始资金            20,113,844.73
汇总差                                 < 0.01
```

**这证明什么：** 在已记录的交易、公司行为和价格序列内，现金、股数和期末市值能够闭合，没有发现“收益汇总与账本相差一笔钱”的错误。  
**这不证明什么：** 不证明成交价格可实现、公司行为事件完整、样本无未来信息，也不证明退市/ST 路径在真实市场可成交。

---

## 5. PIT 独立核查

### 5.1 前三个复核日可用年报数

查询直接使用 `financial_reports.effective_date <= signal_date`，与引擎口径一致；总数为该报告期在 pilot 中的记录数。

| 复核日 T | 信号日 T-1 | 报告期 | 可用/总记录 |
| --- | --- | --- | ---: |
| 2021-05-06 | 2021-04-30 | 2018 年报 | 277/286 |
| 2021-05-06 | 2021-04-30 | 2019 年报 | 277/293 |
| 2021-05-06 | 2021-04-30 | 2020 年报 | **252/296** |
| 2021-09-01 | 2021-08-31 | 2018 年报 | 281/286 |
| 2021-09-01 | 2021-08-31 | 2019 年报 | 281/293 |
| 2021-09-01 | 2021-08-31 | 2020 年报 | **279/296** |
| 2021-11-01 | 2021-10-29 | 2018 年报 | 283/286 |
| 2021-11-01 | 2021-10-29 | 2019 年报 | 283/293 |
| 2021-11-01 | 2021-10-29 | 2020 年报 | **281/296** |

2020 年报可用公告日/生效日范围：

- 2021-04-30 信号：公告日 2021-02-02~2021-04-29；生效日 2021-02-03~2021-04-30。
- 2021-08-31 信号：公告日至 2021-08-24；生效日至 2021-08-25。
- 2021-10-29 信号：公告日至 2021-10-20；生效日至 2021-10-21。

### 5.2 两个关键边界

```sql
-- 2021-01-04 是否已有 2020 年报生效：结果 0
SELECT COUNT(*)
FROM financial_reports
WHERE report_date='2020-12-31'
  AND effective_date<='2021-01-04';

-- 公告日 2021-04-30 的 2020 年报：20 条，全部 2021-05-06 生效，
-- 在 2021-04-30 已生效：0
SELECT COUNT(*) AS N,
       SUM(effective_date='2021-05-06') AS eff_may6,
       SUM(effective_date<='2021-04-30') AS used_at_sig
FROM financial_reports
WHERE report_date='2020-12-31'
  AND notice_date='2021-04-30';
```

实测结果：第一查 **0**；第二查 **20 / 20 / 0**。这 20 只代码为：

`000005.SZ, 000023.SZ, 000040.SZ, 000425.SZ, 000502.SZ, 000627.SZ, 002131.SZ, 002329.SZ, 002345.SZ, 002795.SZ, 002830.SZ, 300362.SZ, 600077.SH, 600078.SH, 600090.SH, 600112.SH, 600193.SH, 601208.SH, 688013.SH, 688086.SH`。

生效日函数取“严格晚于公告日的下一交易日”，见 [src/stockpassion/value_poc/rules.py:79-94](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_poc/rules.py#L79-L94)。因此，公告日当天不可用，与报告 T+1 口径一致。

### 5.3 估值分位是否用未来数据

[src/stockpassion/value_pilot/rules.py:107-143](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/rules.py#L107-L143) 先过滤 `trade_date <= signal_day`，再取信号日前 5 年窗口；[同文件:152-190](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/rules.py#L152-L190) 用该窗口计算 PE/PB 分位。代码阅读未发现未来日期进入窗口。

**仍不能证明的事项：**

- 历史财务报告的**数值版本**是否为当时最初披露值。当前数据库只有公告日/生效日和合并后的财务字段，没有保留每次公告原始版本；无法排除后续更正或追溯调整。此项标为**查不到**，不把 `effective_date` 正确等同于完整财务 vintage PIT。
- ST/退市日期与原始公告的逐条独立核对尚未完成。引擎确实通过 `exists_on` 和风险区间判断历史状态，但本轮只核对了 `pit.stock_life` 总数和代码路径，未完成全量日期外部核验。
- T-1 信号/T 收盘成交的代码路径已读：主循环在交易日 `day` 把前一交易日作为 `signal_day` 传入调仓，见 [engine.py:850-852](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/engine.py#L850-L852)；估值/财务按该信号日截取。未做独立变异证伪。

---

## 6. 样本与数据复核

### 6.1 已核实的样本数量

从 `pilot/value_pilot300.json` 独立读取：

- 去重总数 **300**，代码唯一数 **300**。
- 分层成员数：**退市 30、ST 20、金融 20、2021 后上市 30、核心 206**。
- 状态：**listed 269 / delisted 31**。
- 重叠 **6** 只：5 只 ST×退市，1 只金融×退市（`600837.SH`）。
- `300274.SZ`、`601916.SH`、`600837.SH` 均在名单。

“核心 nominal 200、重叠后补足到 206”与 JSON 计算字段一致。数量符合任务要求，但第 3.1 节的 PIT 问题使“核心 206”不能视为无偏的 2021 年核心池。

### 6.2 估值缺失、公司行为和停牌填充

直接查询结果：

- `valuation_daily` 日期范围 **2018-01-02~2026-12-18**，274 只代码，2018 年以前行數 **0**。这与“2016-2017 查不到、源最早 2018-01-02”一致；本轮没有重新联网请求东财，所以只确认**Release 库中没有**，不把它扩展证明为供应商永久不存在。
- 公司行为状态：`covered=251`（1,973 个事件）、`no_event=27`（0）、`partial=19`（137）、`unverifiable=3`（0），合计 **300 只**。
- `valuation_suspension_removed`：**2,235 行 / 109 只**，原因均为“估值表有、同花顺 raw 无（停牌日填充行）”。
- 复现报告中的退市层统计仍为：30 只中 5 只有估值、25 只无估值；只有 3 只进入评估、0 只通过、0 只买入。该统计来自引擎路径，和复现报告一致；它说明“不含退市收益相同”几乎没有区分力。

### 6.3 估值 vs raw 机械抽查

在 raw 库上 ATTACH pilot，取按 code 排序的前 40 只，每只按日期序号每 37 行抽 1 行并连接 `raw.bars`：

```sql
ATTACH DATABASE '/tmp/value300_audit_a868/dbs/pilot.db' AS p;
WITH sample(code) AS (
  SELECT code FROM p.stocks ORDER BY code LIMIT 40
), cmp AS (
  SELECT v.code, v.trade_date, v.close_price AS pprice, r.close AS raw_close,
         ROW_NUMBER() OVER(PARTITION BY v.code ORDER BY v.trade_date) AS rn
  FROM p.valuation_daily v
  JOIN sample s ON s.code=v.code
  JOIN bars r ON r.code=v.code AND r.trade_date=v.trade_date
)
SELECT COUNT(*),
       SUM(ABS(pprice-raw_close)<=0.000001),
       SUM(ABS(pprice-raw_close)>0.000001)
FROM cmp WHERE rn%37=0;
```

结果：**N=1,049，一致 1,049，不一致 0**。这是机械等距抽查，不是随机抽样，也不是作者声称的全量 526,743 对独立重算；只能说明被抽到的估值收盘价与 raw 一致。

### 6.4 尚未完成的数据核验

因第 3.1 节前视触发停止，以下项目**没有完成，不能写通过**：

- 分红、送转、配股事件与 raw 的独立抽样核对；
- 公司行为 `covered/partial/unverifiable` 的公告原文逐只复核；
- 2016-2017 供应商原始响应的重新抓取；
- ST/退市日期与外部公告的逐条核对；
- 25 只无估值退市股的原始返回独立重查。

---

## 7. 引擎规则复核状态

以下代码路径已阅读，且复现结果与报告数字一致；“未见与报告直接相反”不等于已经通过独立变异证伪。

| 项目 | 代码位置 | 本轮状态 |
| --- | --- | --- |
| 每年 5/9/11 月首个交易日 | [engine.py:199-213](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/engine.py#L199-L213) | 已读；复现 18 个调仓日 |
| T-1 信号、T 日收盘成交 | [engine.py:850-852](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/engine.py#L850-L852) | 已读；未独立变异 |
| 等权、单票 5%、腿位 40%、N<8 不补位 | [engine.py:661-680](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/engine.py#L661-L680) | 已读；目标权重 `min(0.40/N,0.05)`，候选不足时不造候选 |
| 锁定票占名额、不参与换出 | [engine.py:596-627](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/engine.py#L596-L627) | 已读；未独立变异 |
| 现金分红、送转、配股 | [engine.py:742-780](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/engine.py#L742-L780) | 已读；现金账本闭合，实际事件 71 次分红、2 次送转、0 次配股 |
| 退市与未成交记账 | [engine.py:804-849](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/engine.py#L804-L849) | 已读；真实组合无买入退市股，退市路径主要由作者合成测试覆盖 |
| 3/5 年与 12 个月冷却 | [engine.py:568-589](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/engine.py#L568-L589), [engine.py:639-644](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/engine.py#L639-L644) | 已读；实际 3 年复核失败卖出 4 次、5 年卖出 0 次 |
| 减半锁定与解锁 | [engine.py:590-595](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/engine.py#L590-L595), [engine.py:645-659](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/engine.py#L645-L659) | 已读；实际锁定事件 11 次 |
| 基本面恶化 | [rules.py:534-583](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/rules.py#L534-L583) | 已读；实际卖出 2 次；审计非标/违规担保未建模 |
| ST 事件 | [engine.py:793-803](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/engine.py#L793-L803) | 已读；真实持仓 ST 事件 0 次，未做独立日期核验 |
| 逻辑破坏不建模 | [engine.py:1-5](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/src/stockpassion/value_pilot/engine.py#L1-L5), [rules/value_investing_v1.md:24-32](https://github.com/chenobj1031/stockpassion/blob/a868b4d891ee08842934170456483810f9173a66/rules/value_investing_v1.md#L24-L32) | 与报告“未建模”披露一致；事件 0 是未建模，不是实际发生 0 次 |

**披露是否如实：** 审计非标、违规担保占款、逻辑破坏未建模，H00985 与组合范围差异、静态金融分类、TTM 净利润近似、配股全额认购、腿位日间最高 45.63% 等，在作者报告第 5、7 节有明确披露。  
**新发现未充分披露：** 核心层终点市值/退市/历史 ST 筛选前视，没有在报告第 3 节和“所有缺口”中明确写出。

---

## 8. 超额归因（重点）

### 8.1 先给结论

原始收益差：

```text
20.11384473% - (-3.15550462%) = +23.26934935pp
```

这个差同时包含“平均只有约 30.56% 资金承担股票风险”和“这 30.56% 买了特定 18 只股票/如何交易”两部分。

设：

- `Rp = 20.11384473%`：组合总收益；
- `Rb = -3.15550462%`：H00985 总收益；
- `w = 30.56460025%`：复现的平均价投腿权重；
- 现金收益按 0，与引擎一致。

### 8.2 同一平均投资比例静态对照：30.5646% H00985 + 69.4354% 现金

线性对照：

```text
R_static = w × Rb + (1-w) × 0
         = -0.96446737%
```

因此：

```text
低股票仓位/少亏的现金贡献
= R_static - Rb
= +2.19103725pp

扣除该部分后的组合残差
= Rp - R_static
= +21.07831210pp

合计：2.19103725 + 21.07831210 = 23.26934935pp
```

**白话：** 基准本身跌了 3.16%，只拿约三成资金买基准、其余现金，会只跌约 0.96%，所以“轻仓”本身解释约 **2.19pp** 的相对收益；剩余约 **21.08pp** 不能被这个静态现金对照解释。**因此，若问“选股是否完全没有超额”，答案是：在这个口径下不能这么说，残差为正。**

但这里的 `w` 是全期实际平均权重，静态公式把它作为线性敞口参数；它不是“每一天都保持 30.5646%”的严格组合回测，也没有计利息和基准交易费用。

### 8.3 另外两个更严格的仓位路径对照

为避免只用一个静态乘法，本轮又独立计算：

| 对照口径 | 基准对照总收益 | 仓位/现金部分相对全基准 | 剩余组合收益差 |
| --- | ---: | ---: | ---: |
| 上述静态线性 `w×Rb` | **-0.9645%** | **+2.1910pp** | **+21.0783pp** |
| 每日固定 `w=30.5646%`，按 H00985 日收益再平衡 | **+1.4629%** | **+4.6184pp** | **+18.6509pp** |
| 按组合前一日实际腿位权重投 H00985，逐日再平衡 | **+6.4409%** | **+9.5964pp** | **+13.6730pp** |

第三个口径的前一日实际平均权重为 **30.5580%**。它反映真实仓位升降路径与基准日收益的配合，不能简单称“纯现金贡献”，还包含择时/仓位变化和逐日再平衡效应。

计算式（每日再平衡口径）：

```text
NAV0 = 1
NAVt = NAV(t-1) × (1 + w × benchmark_return_t)
```

实际权重路径口径把 `w` 换成前一交易日 `leg_value / equity`。所有基准日收益直接由 pilot 的 H00985 收盘点位计算，首日组合收益按引擎口径为 0。

### 8.4 这些残差为什么还不能叫“选股 alpha”

1. **样本前视未修正**：18 只买入全部来自第 3.1 节的核心层，残差可能包含终点市值、存续和历史 ST 筛选偏差。
2. **基准范围不一致**：H00985 是全收益指数且范围更广，报告自己注明含北交所；组合只有 300 只分层样本且不含北交所。
3. **分红再投资口径不同**：H00985 为全收益口径，指数成分分红再投资；组合现金分红入账但不自动再投资。
4. **残差是混合项**：包含选股、买卖时点、权重变化、止损/退出、费用、滑点、公司行为及以上口径差，不是 Brinson 或因子模型意义上的纯选股贡献。
5. 区间只有约 5.73 年，且 2023–2026 滚动窗口跑输，不能据此作稳定能力结论。

### 8.5 投入资金口径收益率

这里把“投入资金”明确理解为**实际持仓占用资金**，不是初始总权益。根据独立账本和每日持仓市值：

| 分母 | 金额 | 净利润/该分母 | 说明 |
| --- | ---: | ---: | --- |
| 平均每日持仓市值 | **33,342,210.92 元** | **60.33%** | 全期累计利润/平均实际投资占用；不是 NAV 总收益 |
| 最高单日持仓市值 | **50,600,099.50 元** | **39.75%** | 利润/历史最高持仓市值 |
| 平均每日总权益 | **107,422,477.67 元** | **18.72%** | 仅作另一分母参照 |

计算：

```text
20,113,844.73 / 33,342,210.92 = 60.3255%
20,113,844.73 / 50,600,099.50 = 39.7506%
```

若再按引擎的 5.7341 年简单平均，`60.3255% / 5.7341 ≈ 10.52%/年`。**这只是“利润÷平均占用资金÷年数”的资金效率指标，不是时间加权年化收益，也不是可直接与 3.25% 比较的复利年化。** 平均持仓市值会随价格和买卖变化，且存在空仓期，不能把它理解为一笔固定本金的到期收益率。

另一种常见的“按平均仓位放大”写法是：

```text
总收益 / 平均腿位权重 = 20.11384473% / 30.56460025% = 65.8076%
年化收益 / 平均腿位权重 = 3.24774865% / 30.56460025% = 10.6259%/年
```

**65.81% 与 60.33% 的分母不同**：前者是把整个初始组合的 NAV 收益除以平均仓位比例，后者是累计净利润除以平均每日实际持仓市值；两者都不是严格的固定本金内部收益率，不能混用。若使用者所说“投入资金”特指初始总账户资金，则投入资金收益率就是 **20.11%**；若指实际承担股票敞口的资金，以上 **60.33%** 和 **65.81%** 是两种不同近似口径。

---

## 9. 全量测试、断言与独立变异

### 9.1 全量测试

在 `/tmp/value300_audit_a868/src`、提交 `a868b4d` 上执行：

```bash
PYTHONPATH=src PYTHONDONTWRITEBYTECODE=1 \
python -m pytest -o addopts='' -q
```

原始结果：

```text
363 passed, 5 skipped in 18.88s
退出码：0
```

即 **全量 368 项（363 通过 + 5 跳过 + 0 失败），失败 0，跳过 5，退出码 0**。5 个 skip 的具体原因本轮未逐项展开核实。

### 9.2 断言可证伪性检查

已重点阅读 `tests/test_value_pilot300.py`：

- 样本数量与分层使用字面预期，如 300、分层 30/20/20/30/206，能被数量改坏触发；但 `assert SAMPLE["frozen_before_fetch"] is True`（第 204 行）只能验证自我声明，**不能证明抓数时间或 PIT 选样**。
- 仓位测试检查 `target_weight≈0.02/0.05/0.04`、腿位区间和现金下限，不是恒真断言。
- 分红测试检查 `per_share`、现金=股数×每股金额以及除权日权益增量，改坏分红入账有理由变红。
- 送转/配股测试检查新增股数和配股成本；退市、ST、3/5 年、冷却、减半锁定均有具体事件或卖出原因断言。
- 真实公告测试读取 tracked 的公告文本并检查除权日、配股价/比例，未见用 mock 替换该解析层；但本轮没有重新联网证明所有 fixture 的采集真实性。
- 从 `tests/conftest.py` 和价投测试看，上述测试使用 tracked fixture、规则卡和显式合成数值序列，没有直接读取三个 Release 生产库，也没有依赖作者报告中的收益快照来断言收益。其他历史测试文件未逐一行级审查，因此不对全套 363 项作“全部无生产快照依赖”的绝对保证。

**关键缺口：** 现有测试验证了“按给定名单执行时，引擎是否按规则做事”，没有验证“名单本身在历史时点是否可构建”。因此全绿与第 3.1 节前视可以同时成立。

### 9.3 独立变异：未完成

任务要求“自己选 5–8 处关键逻辑改坏，确认测试变红再还原”。**本轮实际执行 0 处，未达到该项要求。** 原因是发现第 3.1 节样本前视后按用户“立即停下，不要自行修复”的指令停止扩展审计。

作者 `docs/mutation_value_pilot300.txt` 列有 12 处变异及 Red 结果，本轮只阅读日志，**没有重跑，不把它计作独立验证**。工作区生产代码未做任何变异修改，也不存在未还原的变异。

---

## 10. 完成项与未完成项清单

### 已完成

- 指定分支/HEAD 核对，三个 Release 下载、大小和 SHA256 校验，全部解压 `/tmp`。
- raw/pit/pilot 行数、日期、状态数量核对。
- 用提交代码和三个库复现全部指定收益、交易、评估、持仓、现金和换手指标。
- 独立现金/股数/期末市值账本闭合。
- 前三个复核日 2018/2019/2020 年报可用数，重点核实 2020 年报两个边界。
- 估值窗口未来数据代码检查。
- 样本分层数量、估值/公司行为/停牌剔除规模和 1,049 条估值-raw 机械抽查。
- 核心层样本前视证据及实际买入影响范围。
- 三种现金/仓位对照和投入资金口径收益。
- 全量测试及核心断言可读性检查。

### 因停止条款未完成，不能视为通过

- 独立 5–8 处生产逻辑变异及还原验证。
- 分红除权、送转配股与 raw/公告的独立抽样。
- ST/退市日期的外部逐条核验。
- 财务历史数值是否为原始披露版本的 vintage 核验。
- 引擎全部边界场景的独立证伪。
- 修正样本前视后的收益、超额、归因重算。
- 5 个 skipped 的逐项原因审计。

---

## 11. 复现材料位置

本轮临时材料均在 `/tmp/value300_audit_a868/`，未放入交付工作区：

- 代码：`/tmp/value300_audit_a868/src`
- 数据库：`/tmp/value300_audit_a868/dbs`
- 完整复现指标、交易、事件、每日权益：`/tmp/value300_audit_a868/work/base_result.json`
- 原回测入口生成的报告：`/tmp/value300_audit_a868/work/reproduced_report.md`
- 归因结果：`/tmp/value300_audit_a868/work/attribution.json`
- 全量测试日志：`/tmp/value300_audit_a868/work/full_tests_initial.log`
- 回测退出码和耗时：`repro_exit_code.txt`、`repro_seconds.txt`

当前交付工作区只新增本报告，没有 Git 提交，没有改动原仓库分支或生产代码。
