# P0 修复 + 全量 raw + 增量 + 公司行为第一批 报告（含第二轮复查修复）

日期：2026-12-19（Asia/Shanghai）  
运行期库：`data/stockpassion.db`（610MB，未提交；未触碰任何真实生产库）  
基线分支：`trae/agent-fae018ce64e06990`

## 1. 结论

| 项目 | 结果 |
| --- | --- |
| P0 修复（第一轮） | 5 项完成，每项有改前/改后测试 |
| P0 修复（第二轮：增量 bug） | 改为按每只票判断 + `ingest_state`/`qfq_state`；raw 与 qfq 两阶段独立；回归测试 6 个 |
| 全量 raw | 沪深 A 股 **5222 只**（不含北交所）、日历 **960 天**（2023-01-03 ~ 2026-12-18）；raw **4,841,059 行**；失败 0、跳过 0；指纹 `bd529eea…`（见第 3 节指纹更正说明） |
| 独立复核（/tmp 新库） | 5222 只 / 4,841,059 行 / 失败 0 / 跳过 0（首轮 3 只 502 瞬时失败，续跑 1.5s 补齐）/ 指纹 `bd529eea51e39ff28d9c3faef45b8f7562fd90c008bd4aed0e9b3c57d79a1939`，与正式库一致 |
| 增量 | 按每只票判断；2026-12-19 非交易日 raw no-op，qfq 独立判断（无变化时 computed=0/skipped=50）；连续运行行数/指纹不变 |
| 覆盖台账 | 全市场 5222 只：covered 41 / no_event 9 / uncollected 5172 / unverifiable 0 |
| 公司行为第一批（50 只） | covered 41、no_event 9、unverifiable 0；事件 155 条；耗时 122.9s |
| qfq | 只对 50 只 covered/no_event 计算：50 只、47,211 行、失败 0；门禁外代码 qfq=0；指纹 `c0f6b003…` |
| 003011 用例 | qfq(2024-01-02, basis=2026-12-18)=**19.67**；qfq(2024-01-02, basis=2024-01-02)=**21.50**（=raw） |
| 测试 | **230 用例，230 通过，0 失败，0 跳过，退出码 0**（不联网） |
| 未覆盖 | 5172 只股票标 `uncollected`（未覆盖），不写 qfq；未按“没有分红”处理 |
| 后续批次 | 沪深 300 / 中证 500 / 全市场公司行为尚未采集（本阶段只做 50 只试点） |

## 2. P0 修复（改前 → 改后）

### 2.1 第一轮修复

| # | 改前 | 改后 | 测试 |
| --- | --- | --- | --- |
| 1 | `stage0_ingest.py`/`run_pilot.py`/`pilot` 默认写 forward；`bars` 可写 forward | 脚本与 `pilot.fetch_and_store` 默认且只允许 raw；`upsert_bars` 拒绝非 raw；`init_db` 把旧非 raw 行移入 `bars_legacy` | `test_raw_ingest.py`、`test_db.py`、`test_pilot.py`、`test_db_b1.py` |
| 2 | 没有覆盖台账 | 新增 `corporate_action_coverage`（covered/no_event/uncollected/unverifiable）；只有 covered/no_event 能算 qfq | `test_recompute.py` |
| 3 | 无增量重算 | `refresh_qfq_for_code` 整只重算并替换；支持基准日推进/新事件/修正/迟到 raw/重复执行/陈旧清理 | `test_recompute.py` |
| 4 | 前收缺失会回退更早日期（003011 缺 05-30 会拿 05-29 的 15.16） | 必须取交易日历前一交易日 raw；缺失抛 `FormulaError` | `test_adjust.py`、`test_adjust_003011.py` |
| 5 | 未声明信号基准 | 文档写明：无信号/回测模块；历史信号基准日接线未验证；不得宣称已无未来函数 | 文档 |

### 2.2 第二轮修复：增量按票判断（`scripts/full_raw_ingest.py`）

**改前 bug**：`run_incremental` 用全库 `MAX(trade_date)` 判断整体 no-op。股票 A 到 12-18、
股票 B 停在 12-17 时整体 no-op，B 漏补；部分股票失败后重试也会被跳过；raw no-op 时
qfq 重算不执行。

**改后**：

* schema v4 只加两张表：
  * `ingest_state(code PK, raw_checked_through)`：每只票 raw 已检查到的目标交易日；
    空数据/停牌检查成功也记录；**失败不记录**（下次重试）。
  * `qfq_state(code PK, basis_date, raw_digest, actions_digest, formula_version)`：
    每只票 qfq 上次计算时的输入指纹。
* `plan_incremental_raw` 按每只票最后 raw 日期 / `raw_checked_through` 决定待抓清单，
  不再看全库 MAX；全量完成时也会为全部 5222 只写入 `raw_checked_through=2026-12-18`。
* raw 阶段与 qfq 阶段完全独立：即使 raw no-op / 非交易日，`refresh_qfq_changed` 仍按
  `qfq_state` 判断是否重算；因此非交易日只修公司行为时 qfq 仍能刷新。
* 回归测试（`tests/test_incremental.py`）：
  1. 一只最新一只落后 → 只补落后的 B；
  2. 部分成功/部分失败/空数据 → 失败下次重试，成功与空数据不被重复抓；
  3. 非交易日 no-op → 不请求、行数/指纹不变；
  4. 空数据/停牌记录 `raw_checked_through=目标日`，下次跳过；
  5. 非交易日修正公司行为 → raw 不抓但 qfq 重算并变化，再跑则跳过；
  6. 增量写入同样不落不稳定的 turnover_rate。

## 3. 全量 raw（沪深 A 股，不含北交所）

* 股票池：沪主板 1700 / 深主板 1494 / 创业板 1411 / 科创板 617 = **5222 只**；日历 **960 天**。
* 数据源：同花顺 `00/0.js` 不复权全历史（一只票一次请求）。
* 三轮（第一轮 12 线程）：第 1 轮完成 5197、失败 25（502/网络重试耗尽）、4,817,665 行、
  358.9s；第 2 轮续跑剩 3 只失败（0.js 含 2000 年历史脏行，已改为按目标区间先过滤再校验）；
  第 3 轮 3 只全部成功。最终 **失败 0、跳过 0、4,841,059 行**，三轮累计约 367.8s，限流 0。

### 3.1 指纹更正（独立复核发现 turnover_rate 不稳定）

第一次 `/tmp` 独立复跑得到行数 4,841,059、失败 0，但指纹为 `81335741…`，与正式库
`17508d66…` 不一致。逐只比对后确认：**两个库除 `turnover_rate` 外所有字段逐行完全一致**
（去掉换手率的指纹两边都是 `f45524e9fcc64ec17f2605d0a8733c275a38491d0a7aed7417b918f8a1795d9b`），
只有 347 只票的换手率列不同（main 非空 4,638,373 行 vs tmp 4,649,654 行）。

根因：同花顺 `0.js` 的第 8 列换手率在不同请求间随机有值/空值（实测 000070 连续三次请求：
两次有值 4.403、一次为空；价格/成交量/成交额三次完全一致）。

修复：全量 raw 与增量 raw 统一不落这个不稳定列（`turnover_rate=NULL`，按“查不到/不稳定”
处理），使全量 raw 内容可复现。修正后正式库与 `/tmp` 新库指纹均为：

```
bd529eea51e39ff28d9c3faef45b8f7562fd90c008bd4aed0e9b3c57d79a1939
```

* 最终核对：raw 行数 4,841,059；`bars` 非 raw 0；`bars_legacy` 0；不同代码 5222；
  日期范围 2023-01-03 ~ 2026-12-18；非交易日 raw 行 0；turnover_rate 非空 0 行；
  每只票行数 min 9 / 中位 960 / max 960，3850 只满 960 天。
* 增量：2026-12-19 非交易日，`--mode incremental` raw 待抓 0 只（5222 只已最新/已检查）；
  qfq 独立判断：raw 指纹变化后的首轮重算 50 只（状态初始化），再次运行
  `raw_noop=True、qfq computed=0/skipped_unchanged=50、noop=True`；行数 4,841,059、
  raw 指纹 `bd529eea…`、qfq 行数 47,211、qfq 指纹 `c0f6b003…` 均不变。

## 4. 公司行为第一批（50 只试点）

* 来源：巨潮资讯网公告检索（关键词：权益分派 / 利润分配 / 利润分派 / 分红派息 /
  分派 / 实施 / 转增股本 / 送股 / 配股）+ PDF 原文 `pdftotext` 抽取；结果固化在
  `pilot/actions_pilot50_20261219.json`。
* 结果：**50 只：covered 41、no_event 9、unverifiable 0；事件 155 条**；耗时 122.9s。
  * 003011：6 条现金分红，与 B1 fixture 逐字段一致；
  * 001268：现金 + 转增（公告明示每股转增 0.3962569 股）；
  * 600941 中国移动：8 条现金分红（“利润分派A股实施公告”表述已纳入；A 股实施公告未披露
    总股本 → total_shares=None，只记录披露的 A 股股数 902,767,867，不猜）；
  * no_event 9 只：600227、600877、000701、002291、300359、300080、300204、688595、688260，
    均用扩展关键词复核无实施公告。
* 覆盖台账（5222 只）：**covered 41 / no_event 9 / uncollected 5172 / unverifiable 0**；
  code 全部标准代码；未覆盖 5172 只不写 qfq。
* 查不到清单：003011 2026 年半年度权益分派公告（巨潮未检索到）；中国移动等未披露总股本；
  送股、配股目前仍只有合成算例，未经真实数据验证（转增已有 001268 等真实公告样本）。

## 5. qfq 计算与 003011 验证

* 门禁：只对 covered/no_event 计算；uncollected/unverifiable/无台账不写并清理陈旧 qfq。
* 结果：basis=2026-12-18，**50 只 / 47,211 行**，失败 0，`ineligible_with_qfq=0`；
  指纹 `c0f6b003638e32cf23a4ea362360f5b3de7fa0ef3ad34b4720e9f38e0f3e73fc`。
* 003011 两个用例（`scripts/refresh_qfq.py` 实测通过）：
  * qfq(2024-01-02, basis=2026-12-18) = **19.67**；
  * qfq(2024-01-02, basis=2024-01-02) = **21.50**（当天基准 = raw）。

## 6. 测试与变异验证

* 全量测试：**230 用例，230 通过，0 失败，0 跳过，退出码 0**，约 4.5 秒，不联网。
* P0 变异（全量套件，日志 `docs/mutation_p0.txt`）：
  * bars 允许非 raw → 2 failed, 228 passed；
  * 取消 legacy forward 迁移 → 1 failed, 229 passed；
  * 前收缺失回退旧日期 → 2 failed, 228 passed；
  * 覆盖门禁失效 → 1 failed, 229 passed。
* 增量变异（全量套件，日志 `docs/mutation_incremental.txt`）：
  * 退回全库 MAX 整体 no-op → 2 failed, 228 passed；
  * 失败也记录已检查到目标日 → 1 failed, 229 passed；
  * raw no-op 时跳过 qfq → 1 failed, 229 passed；
  * 空数据不记录已检查到目标日 → 2 failed, 228 passed。
* B1 公式变异（全量套件，日志 `docs/mutation_b1.txt`）：
  * 忽略送转/配股比例 → 5 failed, 225 passed；
  * 多事件改加法 → 6 failed, 224 passed；
  * 忽略现金红利 → 13 failed, 217 passed；
  * 除权日当天也乘因子 → 7 failed, 223 passed。
* 所有变异均已还原，还原后 230 通过。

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

## 8. 独立复核路径（给严真；不提交 610MB 库）

在 `/tmp` 全新库重跑全量 raw：

```bash
./.venv/bin/python scripts/full_raw_ingest.py --mode full --workers 12 --interval 0.03 \
    --max-retries 4 --backoff-base 0.5 --max-rate-limit-hits 5 \
    --max-total-rate-limit-hits 15 --fresh \
    --db /tmp/verify_full2.db --checkpoint /tmp/verify_full2_checkpoint.json \
    --report /tmp/verify_full2_report.json
```

2026-12-19 实测结果（2026-12-19 13:23 起跑，日志 `/tmp/verify_full2.log` 与
`/tmp/verify_full2_resume.log`，报告 `/tmp/verify_full2_report.json`）：

首轮（5222 只一次跑）：

| 字段 | 结果 |
| --- | --- |
| attempted / completed_total / failed_total | 5222 / 5219 / 3 |
| 失败明细 | 002516.SZ、300463.SZ、300597.SZ（HTTP 502 重试耗尽，瞬时失败） |
| rows_written_this_run / db_rows_raw | 4,838,184 / 4,838,184 |
| elapsed_s | 197.611 |
| digest（缺 3 只时） | `9653a45e71a839b8791d8c8aa83299c6dc70a0288163860ecbbb5cecae1bbc02` |

续跑（同库同断点，去掉 `--fresh`，只重试 3 只失败）：

```bash
./.venv/bin/python scripts/full_raw_ingest.py --mode full --workers 4 --interval 0.05 \
    --max-retries 5 --backoff-base 1.0 --max-rate-limit-hits 5 \
    --max-total-rate-limit-hits 15 \
    --db /tmp/verify_full2.db --checkpoint /tmp/verify_full2_checkpoint.json \
    --report /tmp/verify_full2_report.json
```

| 字段 | 结果 |
| --- | --- |
| planned_this_run / completed_total / failed_total | 3 / 5222 / 0 |
| skipped_empty | 0 |
| rows_written_this_run | 2,875（补齐 3 只） |
| db_rows_raw | 4,841,059 |
| elapsed_s | 1.462（首轮 + 续跑合计约 199.1s） |
| digest | `bd529eea51e39ff28d9c3faef45b8f7562fd90c008bd4aed0e9b3c57d79a1939` |
| 与正式库对比 | 一致（5222 只 / 4,841,059 行 / 指纹逐位相同） |
| ingest_state_rows | 5222 |

说明：第一次独立复跑（换手率归一化前）行数一致但指纹不同，原因与修复见第 3.1 节；
归一化后重新在 `/tmp` 新库跑一遍。首轮有 3 只遇到同花顺 502 瞬时失败（非代码问题，
脚本按设计不跳过失败），同库断点续跑后 3 只补齐、失败 0，指纹与正式库一致。
