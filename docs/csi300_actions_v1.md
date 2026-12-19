# 沪深 300 并集公司行为采集 v1（Stage N2，回测域冻结版）

> 本阶段只做“公司行为采集 + 人工复核 + 覆盖台账 + qfq 门禁 + 回测域冻结”。
> **不跑回测、不扩中证 500、不碰生产库。**

日期：2026-12-19（Asia/Shanghai）  
范围：沪深 300 并集 **415 只**（3 只退市股按约定整只剔除，仅作完整性核对）。  
区间：2023-01-03 ~ 2026-12-18；qfq 基准日：2026-12-18。  
数据源：巨潮资讯网公告；600027 补源核对使用同花顺/腾讯/新浪。  
研究库：`data/research_v1.db`（运行期产物，未提交）；schema v8（只做加法）：
`corporate_actions`、`corporate_action_coverage`（新增 `backtest_eligible`、
`backtest_exclusion_code`、`backtest_exclusion_reason`）、`action_search_log`。

## 1. 结论先行

1. **600989.SH 已纳入（6 条事件）**：按用户拍板口径写死：
   * `ex-rights` 用公告“虚拟分派的现金红利”；
   * `entitlement` 用中小股东每股（不是加权平均）；
   * 2024/2025/2026 三份两分类公告：ex-rights 0.28/0.41/0.42，entitlement 0.3158/0.4598/0.4921；
     2023/2025 中期/2026 中期三份单一口径：ex-rights = entitlement = 0.14/0.28/0.42。
   * 6 条公告 ID/URL、除权日、登记日已逐份核对，均与公告原文一致（见第 2 节）。
2. **覆盖（415 只）**：
   * 本轮前：covered **393** / no_event **18** / uncollected **3** / unverifiable **1**；合格 qfq **412**。
   * 本轮后：covered **394** / no_event **18** / uncollected **3** / unverifiable **0**；合格 qfq **412**。
   * 从 Stage N2 最初基线看：covered 333 → **394**，unverifiable 61 → **0**。
3. **回测域冻结**：412 非退市 - 2 停牌排除 = **410 只**；3 只退市另列；总计 415。
   回测合格率 **410/412 = 99.51%**；排除清单 **5 只**（3 只退市 + 2 只停牌）：
   * `excluded_delisted_missing_history`：600837.SH、601059.SH、601989.SH；
   * `excluded_suspension_no_prev_close`：600027.SH、601916.SH。
   `backtest_eligible` 标记已写入覆盖台账 `corporate_action_coverage`、动作 JSON 与
   `pilot/csi300_backtest_domain_20261219.json`（415 行逐只标记）。
4. **600027/601916 保持排除**：不新增停牌前收规则；qfq 不写（两股 qfq 行数均为 0）；回测域排除；
   覆盖状态仍为 covered（公司行为已核对），排除码 `excluded_suspension_no_prev_close`，
   报告列在 `qfq_excluded_codes` 与 `backtest_domain.excluded_codes`，**不算“合格但缺失”**
   （`qfq_missing_eligible_codes=[]`）。
5. **事件数**：2,069 → **2,075** 条（+6 条，全部为 600989 现金分红）：现金 **1,979**、转增 94、
   送股 1、配股 1；退市股完整性核对仍 10 条（单列，不进回测/qfq）。
6. **qfq**：总行数 **427,024 → 427,984**（+960 行，600989）；attempted 455、computed 453、
   failed 2（600027、601916，均已按约定排除）、`qfq_ineligible_codes=[]`、
   `qfq_missing_eligible_codes=[]`；003011 2024-01-02 后复权 **19.67**、当天基准 **21.50**。
7. **49 条同值处理保持**：精确化 49 条、保留标注 `rounded_same_as_entitlement` 0 条、数值变化 49 条；
   新增 covered 中 600989 的 6 条为差异化分红，按公告虚拟分派写 ex-rights，不做“总额÷总股本”覆盖。
8. **测试与变异**：全量 **295 通过 / 0 失败 / 0 跳过 / 退出码 0**；9 项变异全部变红后还原
   （含本轮要求的 4 项：600989 用 entitlement 算 qfq、用加权平均入账、600027/601916 被误纳入、410 计数错）。

## 2. 600989 六条事件（公告原文核对）

| 除权除息日 | 股权登记日 | 公告 ID / URL | ex-rights（虚拟分派） | entitlement（中小股东/单一） | 总股本 / 回购 / 参与分配股本 | 分红总额 |
| --- | --- | --- | ---: | ---: | --- | ---: |
| 2023-05-30 | 2023-05-29 | 1216886494 / https://static.cninfo.com.cn/finalpage/2023-05-24/1216886494.PDF | 0.14 | 0.14 | 7,333,360,000 / 19,543,506 / 7,313,816,494 | 1,023,934,309.16 |
| 2024-07-24 | 2024-07-23 | 1220664181 / https://static.cninfo.com.cn/finalpage/2024-07-18/1220664181.PDF | 0.28 | 0.3158 | 7,333,360,000 / 0 / 7,333,360,000 | 2,053,723,208.80 |
| 2025-05-13 | 2025-05-12 | 1223476469 / https://static.cninfo.com.cn/finalpage/2025-05-07/1223476469.PDF | 0.41 | 0.4598 | 7,333,360,000 / 0 / 7,333,360,000 | 3,006,627,791.21 |
| 2025-09-08 | 2025-09-05 | 1224631685 / https://static.cninfo.com.cn/finalpage/2025-09-02/1224631685.PDF | 0.28 | 0.28 | 7,333,360,000 / 60,593,400 / 7,272,766,600 | 2,036,374,648.00 |
| 2026-04-28 | 2026-04-27 | 1225136155 / https://static.cninfo.com.cn/finalpage/2026-04-22/1225136155.PDF | 0.42 | 0.4921 | 7,333,360,000 / 60,593,400 / 7,272,766,600 | 3,054,557,999.96 |
| 2026-09-01 | 2026-08-31 | 1225506148 / https://static.cninfo.com.cn/finalpage/2026-08-26/1225506148.PDF | 0.42 | 0.42 | 7,333,360,000 / 60,597,200 / 7,272,762,800 | 3,054,560,376.00 |

* 核对结论：6 条除权日、登记日、公告 ID/URL 与公告原文一致；无需按原文修正日期。
* 2024-07-24、2025-05-13、2026-04-28 三份公告为“中小股东/大股东”两分类：
  ex-rights 用公告虚拟分派 0.28/0.41/0.42，entitlement 用中小股东每股 0.3158/0.4598/0.4921；
  现金入账不使用加权平均（加权平均分别为 0.28/0.41/0.42）。
* 其余三份为单一口径：虚拟分派与每股现金红利同为 0.14/0.28/0.42。
* 事件来源标记：`cash_ex_rights=announcement_virtual_distribution`；
  两分类公告 `cash_entitlement=announcement_small_shareholder_per_share`、
  `cash_total=announcement_small_plus_large`；并写入 note 说明。

## 3. 覆盖与事件

| 类型 | 本轮前 | 本轮后 |
| --- | ---: | ---: |
| covered | 393 | 394 |
| no_event | 18 | 18 |
| uncollected（退市） | 3 | 3 |
| unverifiable | 1 | 0 |
| 合格 qfq（covered+no_event） | 412 | 412 |
| 回测合格（backtest_eligible） | — | **410**（410/412=99.51%） |
| 事件总数 | 2,069 | **2,075** |
| 现金分红 | 1,973 | 1,979 |
| 转增 | 94 | 94 |
| 送股 | 1 | 1 |
| 配股 | 1 | 1 |
| 退市完整性核对（单列） | 10 | 10 |

* 校验：重复 0；区间外 0；缺股权登记日 3 条（600426.SH 2 条、600795.SH 1 条，既有缺口）；
  有回购/差异化现金分红 572 条：双口径不同 569 条、相同 3 条（均为 600989 三份单一口径：
  虚拟分派四舍五入后 0.14/0.28/0.42 与每股现金红利同值）；回购字段缺失 0。
* 18 只 no_event、3 只退市完整性事件、检索日志 415 行保持不变。
* 复核清单 `pilot/csi300_actions_review_20261219.json`：61 只全部 covered、仍 unverifiable 0；
  93 份原失败公告全部有结论（86 份普通股 covered + 4 份优先股忽略 + 3 份 600989 现已 covered），
  601916 配股事件、601998 申报稿忽略并 7 份分派 covered 均保留。

## 4. 回测域冻结与排除清单

| 代码 | backtest_eligible | exclusion_code | 原因 |
| --- | --- | --- | --- |
| 600027.SH | false | excluded_suspension_no_prev_close | 2024-07-24 停牌无 raw（同花顺/腾讯/新浪均无），按约定剔除 qfq/回测并披露 |
| 601916.SH | false | excluded_suspension_no_prev_close | 配股除权日 2023-06-27 前一交易日 2023-06-26 停牌无 raw（2023-06-15~06-26 停牌），严格前收校验失败，按约定剔除 qfq/回测并披露 |
| 600837.SH | false | excluded_delisted_missing_history | 退市股同花顺历史行情缺失，按约定整只剔除并披露 |
| 601059.SH | false | excluded_delisted_missing_history | 退市股同花顺历史行情缺失，按约定整只剔除并披露 |
| 601989.SH | false | excluded_delisted_missing_history | 退市股同花顺历史行情缺失，按约定整只剔除并披露 |

* 其余 **410 只** `backtest_eligible=true`；非退市 412 只中合格率 410/412=99.51%。
* 逐只标记文件：`pilot/csi300_backtest_domain_20261219.json`（415 行 + 汇总）；
  库表 `corporate_action_coverage` 同步写入三列（v8 只做加法，旧库迁移幂等）。
* 600027 补源证据仍为 `pilot/csi300_600027_source_check_20261219.json`（三源均无 2024-07-24，
  相邻可用日一致，验证不通过，不补 raw）；600027/601916 的 qfq 行数均为 0。

## 5. qfq 与 49 条同值

* qfq 门禁：只对 covered/no_event 计算；600027/601916 覆盖状态 covered 但列入
  `qfq_excluded_codes`（排除码 `excluded_suspension_no_prev_close`），不算缺失；
  `qfq_missing_eligible_codes=[]`、`qfq_ineligible_codes=[]`。
* 本轮 qfq：attempted 455、computed 453、failed 2（即两只排除股）、rows_written **427,984**、
  清理旧行 427,024；600989 新增 960 行 qfq，ex-rights 按虚拟分派入公式。
* 49 条同值：精确化 49、保留并标注 `rounded_same_as_entitlement` 0、数值变化 49；
  新增 covered 累计现金精确化 41 条、转增精确化 1 条（600989 虚拟分派不参与覆盖）。

## 6. 测试与变异验证

* 全量测试：**295 用例，295 通过，0 失败，0 跳过，退出码 0**（不联网）。
  新增/更新测试：
  * 600989 六条事件逐条核对（除权日/登记日/公告 ID/URL/ex-rights/entitlement/source）；
  * 600989 真实公告 fixture 6 份逐份解析（ex-rights 虚拟分派、entitlement 中小股东/单一）；
  * 600027/601916 不写 qfq、不进回测、排除码 `excluded_suspension_no_prev_close`；
  * 回测域 415=410+5、410/412=99.51%、库表 `backtest_eligible` 标记、排除清单 5 只；
  * qfq 门禁、覆盖台账幂等、复核清单 61 只全 covered、49 条统计；
  * 精确化辅助函数（有总额精确化、无总额标注 `rounded_same_as_entitlement`）。
* 变异验证（全量 295 用例，日志 `docs/mutation_csi300_actions.txt`）：

| 变异 | 结果 |
| --- | --- |
| M1 解析器 ex-rights 误写 entitlement | exit=1，1 failed, 294 passed |
| M2 股权登记日解析失效 | exit=1，2 failed, 293 passed |
| M3 qfq 门禁允许 unverifiable | exit=1，3 failed, 292 passed |
| M4 标题过滤未排除优先股 | exit=1，1 failed, 294 passed |
| M5 49 条同值精确化失效 | exit=1，1 failed, 294 passed |
| M6 600989 用 entitlement 算 qfq | exit=1，1 failed, 294 passed |
| M7 600989 用加权平均入账 | exit=1，1 failed, 294 passed |
| M8 600027/601916 被误纳入回测域 | exit=1，1 failed, 294 passed |
| M9 回测域 410 只计数错 | exit=1，1 failed, 294 passed |

所有变异均已还原，还原后 295 通过，退出码 0。

## 7. 工作量与指纹

* 本轮重跑（保留原 414 只，仅处理 600989）：**20.62 秒**，网络失败 0。
* 指纹（运行期研究库）：
  * `corporate_actions`：`e0ed0a6effb26236e6ab1b1abab60bb95aa3827855a8f9d003c02b168c207a60`
  * `corporate_action_coverage`：`9a6e7f3965e7334d5e0cafcd25c16a2d87b7a240647a83eb2bbfc5aeeccd21f3`
  * `action_search_log`：`376cdbe17532be34c3ef7a1cd84f332516ff9dc7cffe82cb33b60e09cc0b1223`
  * `bars_qfq`：`ada28afae2ab01a83ad32eb0dcaab59653980ceab2607cc782c3c8a96193b9cc`
  * `bars`（raw）：`2eb1bd097a6dcd6e182769bcd9f92e04664858ecf6f82a4006474ad9a32d0990`（未变）
  * `stock_life`：`ed64bebbed2e6e5de2aff6d1c63b9d9d742739943d6646f71e2525f13934b853`（未变）
  * `risk_status`：`1e94e37c8ad8bdadcd917e26e44b2d87bde7ce38a1f559fe90766374e7ff03c2`（未变）
* 上一轮指纹保留为快照：`corporate_actions` `662dd681…`、`coverage` `6d392167…`、
  `action_search_log` `242db060…`、`bars_qfq` `1af0a0a6…`。

## 8. 缺口与下一步

1. 覆盖 unverifiable 已清零；600989 6 条已按拍板口径纳入。
2. 回测域已冻结：410 只合格；排除 5 只（3 退市 + 2 停牌），排除码与理由已落库/落报告。
3. 既有缺口保留：3 条缺股权登记日（600426.SH 2 条、600795.SH 1 条，留空披露）。
4. 下一步（需使用者另行授权）：进入回测；不扩中证 500、不碰生产库。

## 9. 代码与数据位置

* `src/stockpassion/actions_parse.py`：差异化分红（虚拟分派 ex-rights、中小股东 entitlement）、
  A 股口径、配股解析、优先股过滤、约数总额精确化；
* `src/stockpassion/models.py` / `src/stockpassion/db.py`：schema v8 只做加法，
  `corporate_action_coverage` 补 `backtest_eligible`/`backtest_exclusion_code`/`backtest_exclusion_reason`；
* `scripts/collect_csi300_actions.py`：采集、复核复用、49 条精确化、回测域冻结、qfq 重算、复核清单；
* `scripts/check_600027_source.py`：600027 三源补源核对；
* `pilot/csi300_actions_20261218.json`：最终覆盖/事件/回测域/qfq 剔除清单/49 条统计；
* `pilot/csi300_action_search_log_20261218.json`：415 行检索日志；
* `pilot/csi300_actions_sample_20261218.json`：25 条抽样；
* `pilot/csi300_actions_review_20261219.json`：61 只逐只逐份复核清单（全部 covered）；
* `pilot/csi300_backtest_domain_20261219.json`：415 只回测域标记与排除清单；
* `pilot/csi300_600027_source_check_20261219.json`：600027 三源核对证据；
* `tests/test_csi300_actions.py`、真实公告 fixture 18 个（`tests/fixtures/announcements/`）；
* 未运行任何回测，未扩中证 500，未触碰生产库。
