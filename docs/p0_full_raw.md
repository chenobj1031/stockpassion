# P0 修复 + 全量 raw + 增量 + 公司行为第一批 报告

日期：2026-12-19（Asia/Shanghai）  
运行期库：`data/stockpassion.db`（未提交；真实生产库未触碰）  
基线分支：`trae/agent-fae018ce64e06990`

## 1. 结论

| 项目 | 结果 |
| --- | --- |
| P0 修复 | 5 项全部完成，每项有改前/改后测试；变异验证 2/1/2/1 失败（见 `docs/mutation_p0.txt`） |
| 全量 raw | 沪深 A 股 **5222 只**（不含北交所）、日历 **960 天**（2023-01-03 ~ 2026-12-18）；raw **4,841,059 行**；失败 0、跳过 0；三轮累计约 367.8s；指纹 `17508d66…` |
| 增量 | 2026-12-19 非交易日，连续两次 `--mode incremental` 均 no-op；行数 4,841,059、指纹 `17508d66…` 两次不变 |
| 覆盖台账 | 全市场 5222 只：covered 41 / no_event 9 / uncollected 5172 / unverifiable 0 |
| 公司行为第一批（50 只） | covered 41、no_event 9、unverifiable 0；事件 155 条；耗时 122.9s |
| qfq | 只对 50 只 covered/no_event 计算：50 只、47,211 行、失败 0；门禁外代码 qfq=0；指纹 `c0f6b003…` |
| 003011 用例 | qfq(2024-01-02, basis=2026-12-18)=**19.67**；qfq(2024-01-02, basis=2024-01-02)=**21.50**（=raw） |
| 测试 | **224 用例，224 通过，0 失败，0 跳过，退出码 0**（不联网） |
| 未覆盖 | 5172 只股票标 `uncollected`（未覆盖），不写 qfq；未按“没有分红”处理 |
| 后续批次 | 沪深 300 / 中证 500 / 全市场公司行为尚未采集（本阶段只做 50 只试点） |

## 2. P0 修复（改前 → 改后）

| # | 改前 | 改后 | 测试 |
| --- | --- | --- | --- |
| 1 | `stage0_ingest.py`/`run_pilot.py`/`pilot` 默认写 forward；`bars` 可写 forward | 脚本与 `pilot.fetch_and_store` 默认且只允许 raw；`upsert_bars` 拒绝非 raw；`init_db` 把旧非 raw 行移入 `bars_legacy`（不再作真值/qfq 输入） | `test_raw_ingest.py`、`test_db.py::test_non_raw_upsert_is_rejected`、`test_pilot.py::test_run_pilot_defaults_to_raw_and_rejects_forward`、`test_db_b1.py::test_migration_v1_to_v3_moves_legacy_forward_and_is_idempotent` |
| 2 | 没有覆盖台账，任何票都可能被当“无事件” | 新增 `corporate_action_coverage`（covered/no_event/uncollected/unverifiable）；只有 covered/no_event 能算 qfq；uncollected/unverifiable/无台账不写 qfq 并清理陈旧 qfq | `test_recompute.py`（门禁/无台账/covered 无事件/撤销覆盖清理） |
| 3 | 无增量重算；旧基准日 qfq 不会清 | `refresh_qfq_for_code` 按基准日整只重算并替换，删除旧基准日/陈旧行；支持基准日推进、新事件、修正事件、迟到 raw、重复执行；库内结果集与 `compute_qfq` 一致 | `test_recompute.py`（基准推进/新事件/修正事件/迟到 raw/幂等/陈旧清理） |
| 4 | 事件前收用 `raw 日期 < ex_date` 的最近一天，缺失时会回退更早日期（003011 缺 2024-05-30 会拿 2024-05-29 的 15.16） | 必须用交易日历上的前一交易日 raw 收盘价；缺失直接抛 `FormulaError`，禁止回退 | `test_adjust.py::test_strict_prev_trading_day_no_fallback`、`test_adjust_003011.py::test_missing_prev_trading_day_raw_raises` |
| 5 | 文档未声明信号基准 | 明确写：当前无信号/回测模块；历史信号基准日接线未验证；不得宣称已无未来函数；本次不接信号 | 文档（`docs/architecture.md` 第 12 节） |

## 3. 全量 raw（沪深 A 股，不含北交所）

* 股票池：`pilot/universe_snapshot_20261219.csv` 中沪主板 1700 / 深主板 1494 /
  创业板 1411 / 科创板 617 = **5222 只**（北交所 360 只剔除）。
* 交易日历：**960 天**，2023-01-03 ~ 2026-12-18。
* 数据源：同花顺 `00/0.js` 不复权全历史报文（一只票一次请求；已验证 600000 的
  2024 年 242 根与分年 raw 报文逐根相等）；12 线程、每线程节流、限流退避、断点续跑。

| 轮次 | 本次待抓 | 完成累计 | 失败 | 本次落库行数 | 耗时 | 限流 |
| --- | --- | --- | --- | --- | --- | --- |
| 第 1 轮 | 5222 | 5197 | 25 | 4,817,665 | 358.9s | 0 |
| 第 2 轮（续跑） | 25 | 5219 | 3 | 20,514 | 2.9s | 0 |
| 第 3 轮（续跑） | 3 | 5222 | 0 | 2,880 | 6.0s | 0 |
| 合计 | — | **5222** | **0** | **4,841,059** | **约 367.8s** | **0** |

* 第 1 轮 25 只失败原因：502/网络重试耗尽；第 2 轮剩 3 只失败原因：`0.js` 含 2000 年
  历史行 OHLC 不自洽（如 000529 2000-10-16 high<close），解析器原先校验全历史；
  已给 `ths.parse_payload` 增加 `date_from/date_to`（先按区间过滤再校验），第 3 轮全部成功。
* 最终核对：
  * raw 行数 **4,841,059**；`bars` 非 raw 行 0；`bars_legacy` 0；不同代码 5222；
  * 日期范围 2023-01-03 ~ 2026-12-18；非交易日 raw 行 0；
  * 每只票行数 min 9 / 中位 960 / max 960；3850 只满 960 天（其余为区间内上市/停牌）；
  * 指纹 `17508d660f675f1a5edc5ec001244f0c955644c5467313fca516df78e18940ee`；
  * 请求 7748 次、重试 2498 次、限流 0。
* 增量：`--mode incremental` 以 2026-12-19（非交易日）为 as-of，库内已覆盖到
  2026-12-18 → no-op；连续两次输出行数 4,841,059、指纹 `17508d66…` 均不变。

## 4. 公司行为第一批（50 只试点）

* 来源：巨潮资讯网公告检索（关键词：权益分派 / 利润分配 / 利润分派 / 分红派息 /
  分派 / 实施 / 转增股本 / 送股 / 配股）+ PDF 原文 `pdftotext` 抽取；结果固化在
  `pilot/actions_pilot50_20261219.json`（含每只状态、公告 ID/URL、事件字段）。
* 结果：**50 只：covered 41、no_event 9、unverifiable 0；事件 155 条**；耗时 122.9s。
  * 003011：6 条现金分红，与 B1 已核实 fixture 逐字段一致；
  * 001268：现金 + 转增（按公告明示每股转增 0.3962569 股）；
  * 600941 中国移动：8 条现金分红，公告标题为“利润分派A股实施公告”（旧关键词会漏判，
    已补“利润分派/分派/实施”关键词与标题规则）；A 股实施公告未披露总股本 →
    `total_shares=None`，只记录披露的 A 股股数 902,767,867，不猜；
  * no_event 9 只：600227、600877、000701、002291、300359、300080、300204、688595、688260，
    均用扩展关键词复核无实施公告（多数为“不进行利润分配”或检索 0 条）。
* 覆盖台账（全市场 5222 只）：**covered 41 / no_event 9 / uncollected 5172 /
  unverifiable 0**；台账 code 全部为标准代码（如 003011.SZ），已清理误写入的 6 位代码行。
* 查不到清单：003011 2026 年半年度权益分派公告（巨潮未检索到）；其余股票未逐一列出
  公告级“查不到”项；未覆盖的 5172 只统一标 `uncollected`（未采集），不写 qfq。

## 5. qfq 计算与 003011 验证

* 门禁：只对 covered/no_event 计算；uncollected/unverifiable/无台账不写并清理陈旧 qfq。
* 结果：basis=2026-12-18，**50 只 / 47,211 行**，失败 0，`ineligible_with_qfq=0`；
  指纹 `c0f6b003638e32cf23a4ea362360f5b3de7fa0ef3ad34b4720e9f38e0f3e73fc`。
* 003011 两个用例（`scripts/refresh_qfq.py` 实测通过）：
  * qfq(2024-01-02, basis=2026-12-18) = **19.67**（期望 19.67）；
  * qfq(2024-01-02, basis=2024-01-02) = **21.50**（当天基准 = raw，期望 21.50）。

## 6. 测试与变异验证

* 全量测试：**224 用例，224 通过，0 失败，0 跳过，退出码 0**，耗时约 3.5 秒，不联网。
* P0 变异（全量套件，日志 `docs/mutation_p0.txt`）：
  * bars 允许非 raw → 2 failed, 222 passed；
  * 取消 legacy forward 迁移 → 1 failed, 223 passed；
  * 前收缺失回退旧日期 → 2 failed, 222 passed；
  * 覆盖门禁失效 → 1 failed, 223 passed。
* B1 公式变异（全量套件，日志 `docs/mutation_b1.txt`）：
  * 忽略送转/配股比例 → 5 failed, 219 passed；
  * 多事件改加法 → 6 failed, 218 passed；
  * 忽略现金红利 → 12 failed, 212 passed；
  * 除权日当天也乘因子 → 7 failed, 217 passed。
* 所有变异均已还原，还原后 224 通过。

## 7. 复现命令

```bash
./.venv/bin/python scripts/full_raw_ingest.py --mode full --workers 12 --interval 0.03 \
    --max-retries 4 --backoff-base 0.5 --fresh
./.venv/bin/python scripts/full_raw_ingest.py --mode full   # 断点续跑
./.venv/bin/python scripts/collect_actions_pilot.py
./.venv/bin/python scripts/refresh_qfq.py --db data/stockpassion.db
./.venv/bin/python scripts/full_raw_ingest.py --mode incremental --db data/stockpassion.db
./.venv/bin/python -m pytest
```

运行期产物（未提交）：`data/stockpassion.db`、`data/full_raw_checkpoint.json`、
`data/reports/*`。
