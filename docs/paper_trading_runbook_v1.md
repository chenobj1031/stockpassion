# 两条腿模拟盘前向跟踪运行手册 v1

> **模拟盘、非实盘、不构成投资建议。** 全部为模拟记账：不接实盘、不接券商、不下单、不产生真实委托；不改生产库、不写真实库；`data/` 不入库。
>
> 本手册只写**运行流程与判据**，不记录任何具体交易日的结果；试运行/回测结果另见对应报告。
> 规则与设计依据：`rules/value_investing_v2.md`、`docs/a_simulation_50_draft_v1.md` v0.4、`docs/paper_trading_v1.md`、`docs/decision_log.md`。

---

## 0. 角色与目录约定

| 项目 | 约定 |
|---|---|
| v2 进攻腿 | 5,000 万元；规则 `rules/value_investing_v2.md`（冻结 corrected，SHA `22df12c9…`）；基准 H00300，硬失败对照 H00922 |
| A 50% 防守腿 | 5,000 万元；规则 `docs/a_simulation_50_draft_v1.md` v0.4；基准只对 H00300；失败判据只判失败不判成功 |
| 总模拟资金 | 1 亿元 = v2 5,000 万 + A 5,000 万，两条腿分开记账、分开对基准 |
| 现金计息口径 | **空仓现金不计利息**（现金收益按 0%） |
| A 腿成本口径 | 按场内 ETF 实际交易规则：佣金万三（0.03%）、单笔最低 5 元、买卖双边；印花税 0；过户费 0；不计滑点；现金不计息；费用计入现金与持仓成本 |
| 记录起点 | `2026-12-24`（当天开账、空仓起算）；2026-12-24 一次性初始化建仓为使用者拍板的一次性例外 |
| 账本状态目录 | `data/paper_trading/`（默认状态文件 `data/paper_trading/state.json`，由 `paper_trading/store.py::save_state` 写入；不入库） |
| 数据报告目录 | `data/reports/`（补抓/失败清单；不入库） |
| 对外试运行报告 | `docs/paper_trading_trial_run_v2.md` / `.json`（试运行与核对用途） |
| 交易日历口径 | 以中证全收益指数 H00300/官方交易日历对齐后的交易日为准；覆盖不到的日子报环境不允许，不猜日历 |
| 权限口径 | 全程只读规则/数据源；仅本地副本 `data/value_market.db` 可写（写前备份），真实库/生产库只读 |

**组合层口径（使用者 2026-12-23 拍板）**：两条腿各判各的失败；**组合层只记录，不设总判据**，不因一条腿失败自动调整另一条腿，不干预。组合层仅汇总两腿账本、基准与失败观察记录，供年度复盘时人工判断。

---

## 1. 时点与角色

| 时点 | 腿/角色 | 要做什么 | 信号/成交规则 |
|---|---|---|---|
| 每个交易日收盘后（所有交易日） | 数据/运行值守 | 更新并校验当日数据、跑收盘后日常流程、记每日快照与日志 | 不使用未来数据；数据只到 T-1 时只能做标记，不得假装有 T 日数据 |
| 每个交易日收盘后 | v2 进攻腿（日常） | 持仓估值、公司行为、即时类事件（退市整理期/退市/ST 等）、挂起卖单重试、挂账 | 不因非调仓日做选股调仓 |
| **2026-12-24（一次性初始化建仓例外）** | v2 + A | v2 用 T-1=2026-12-23 信号、T=2026-12-24 收盘虚拟成交建仓；A 按分位阶梯，够档才建 | 使用者拍板的一次性例外，不改变后续规则；之后回到原日历 |
| **季度调仓日**（每年 3/6/9/12 月最后一个交易日 T） | v2 进攻腿（调仓） | 用 T-1 信号构建资格池/门槛/综合分/目标名单；T 日收盘虚拟成交，**先卖后买** | T-1 信号、T 收盘虚拟成交；v2 首个常规调仓日为 `2026-12-31` |
| 每个交易日收盘后 | A 50% 防守腿（日常） | 用 T-1 收盘价与 60/99 日线检查牛市卖出阶梯；T 收盘虚拟成交；更新净值 | T-1 信号、T 收盘虚拟成交；按席位独立执行 |
| **每月第一个交易日 T** | A 50% 防守腿（月首评估） | 用 T-1 便宜度/排名检查 A 分位阶梯；处理上月清仓空席的补位；T 收盘虚拟成交，**先卖后买** | A 首次常规评估为 `2027-01-04`；只在有品种清仓后于次月首个交易日补位；不按季/月定期调仓、不做权重再平衡 |
| 试算/核对（非调仓日，可选） | v2 进攻腿 | 用指定 T-1/T 跑“若当天调仓”试算，只出信号报告 | 必须标注“非调仓日、仅试算”；不改变季度调仓规则、不成交 |

关键边界：

- v2 的选股、卖出判定与成交只在规则规定的时点发生：季度调仓日 + 即时类事件；非调仓日不得临时生成调仓单。
- A 的月首评估不等于调仓：没有清仓空席、没有阶梯升级时，不做任何买卖。
- 两条腿各自用各自现金与持仓，不跨腿补钱、不跨腿调仓；组合层只记录。

---

## 2. 每个动作的输入、入口、输出与判定分支

### 2.1 盘后数据更新与校验（每个交易日收盘后）

| 项目 | 内容 |
|---|---|
| 输入数据截止 | 当日 T 收盘（v2 信号需 T-1 估值/日线 + T 收盘虚拟价；A 需 T 日收盘数据；财务/ST/公司行为在规则允许范围内使用截至 T-1 已生效版本） |
| 执行入口 | 只读校验：`paper_trading/v2_trial.py::inspect_v2_db_coverage`（检查日期覆盖、行数、SHA）；v2 数据加载：`paper_trading/data_v2.py::load_paper_v2_market_data`；A 数据加载：`paper_trading/data_a.py::AMarketData.from_raw_dir`；本地补抓（如已获授权）：`scripts/backfill_v2_20261222.py`（沿用同花顺/腾讯/新浪与东财适配器，写前备份本地副本，失败逐项记录） |
| 输出路径 | 本地只读校验/覆盖记录写入当日运行日志（`state.json` 的 `journal` 或 `data/reports/backfill_*.json`）；补抓失败清单写 `data/reports/backfill_v2_20261222.json`（字段：`raw_bars.failed/partial_missing/no_data`、`valuation.missing/close_mismatch`）；所有运行期文件均在 `data/`，不入库 |
| 判定分支 | **环境不允许**：数据文件缺失、日期未覆盖、校验不过、交易日历未对齐、规则文件 SHA 不符 → 停该腿动作，记录 `env_not_allowed`，不估算、不用旧数据顶；**正常**：覆盖到 T（或仅到 T-1 时只做无需 T 的动作并在日志注明数据截止）；**数据部分缺失**：缺失项逐项标“查不到”并进入失败清单，相关标的按规则不通过/不交易 |

### 2.2 v2 日常检查（每个交易日收盘后，非调仓日也做）

| 项目 | 内容 |
|---|---|
| 输入数据截止 | T 日收盘（估值/行情/事件截至 T-1 可用数据；T 日仅用收盘虚拟价与可成交性检查） |
| 执行入口 | `paper_trading/v2_leg.py::V2PaperLeg(data, start_date="2026-12-24", initial_build_date="2026-12-24", initial_cash=50_000_000).run()`；输入 `data` 由 `paper_trading/data_v2.py` 加载；输出状态经 `paper_trading/store.py::save_state` 写入 `data/paper_trading/state.json` |
| 输出路径 | `data/paper_trading/state.json`（`daily`、`trades`、`events`、基准、失败判据观察）；运行日志/0 单分解字段见 §3 |
| 判定分支 | **有信号**：出现规则允许的即时卖出/挂起卖单成交（有成交记录）；**无信号**：非调仓日且无即时事件/无挂起卖单 → 记录 `no_signal`（非调仓日）；**被门槛挡掉**：挂了卖单但停牌/一字跌停无法成交等 → 记录 `blocked_by_rules` 并保留顺延；**环境不允许**：T 日数据缺失/日期不符/库不可读 → 不生成任何交易，记录 `env_not_allowed` |

### 2.3 v2 季度调仓（3/6/9/12 月最后一个交易日 T）

| 项目 | 内容 |
|---|---|
| 输入数据截止 | **信号日 T-1**：`valuation_daily`（T-1 收盘价/总股本）、财务/分红/风险/公司行为（PIT，公告日 T+1 生效）；**成交日 T**：`raw_bars`（T 收盘虚拟价、开盘价/成交量用于停牌/涨跌停判定） |
| 执行入口 | `paper_trading/v2_leg.py::V2PaperLeg`：`calendar` 从 `2026-12-24` 起（`2026-12-24` 初始化建仓例外），`rebalance_set` 取 `paper_trading/common.py::quarter_end_dates`（3/6/9/12 月最后交易日）；数据由 `paper_trading/data_v2.py::load_paper_v2_market_data(..., start_date=..., end_date=...)` 只读加载 |
| 输出路径 | `data/paper_trading/state.json`（`rebalance_stats`、`trades`、`events`、`daily`）；调仓核对报告沿用 `paper_trading/trial_run_v2.py` 口径输出到 `docs/`（试算报告）或约定运行日志 |
| 判定分支 | **有信号**：资格池→4 条硬门槛→综合分排序按 R2-36/R2-40/R2-41 选出非空目标，并完成先卖后买（或记录了被拦截/顺延的明确明细）；**无信号**：非季末调仓日，或当日为调仓日但规则上无任何买入/卖出计划（如持仓仍保留且无新买）；**被门槛挡掉**：调仓日有评估但全部候选/持仓被资格、4 条硬门槛、S<60、排名>50、S<55、行业 25%、单票 5%、停牌/一字涨停/资金不足、合格票不足等规则拦截，导致 0 单，必须按 R2 编号列出拦截原因统计；**环境不允许**：T-1 或 T 数据缺失、日期不对、库/规则文件校验失败 → 不计算目标、不生成委托，记 `env_not_allowed` |

> 试算命令（非调仓日仅核对信号，不成交）：
> `python -m paper_trading.trial_run_v2 --value-db data/value_market.db --inputs-db data/v2_inputs.db --backfill-report data/reports/backfill_v2_20261222.json --exclusions-csv paper_trading/v2_exclusions_versioned.json --raw-dir <A四份CSV目录> --signal-date <T-1> --trade-date <T> --out-json <试算JSON路径> --out-md <试算MD路径>`
> 必须在报告中写明“非调仓日、仅试算；0 笔模拟成交、0 笔真实委托”。规则季度调仓入口仍是 `V2PaperLeg`，试算不得替代真实调仓日流程。

### 2.4 A 50% 日度卖出检查（每个交易日收盘后）

| 项目 | 内容 |
|---|---|
| 输入数据截止 | **信号日 T-1**：各品种收盘/合成净值、60/99 日简单移动均线、成本/加仓价；**成交日 T**：收盘虚拟价；A 数据来自 `AMarketData.from_raw_dir` 的四份 CSV（数据截止到 T） |
| 执行入口 | `paper_trading/a_leg.py::ALeg(data, start_date="2026-12-24", initial_build_date="2026-12-24", initial_budget=50_000_000).run()` 内的 `_daily_sell_routine`（T-1 信号→T 收盘成交）；输出经 `store.save_state` |
| 输出路径 | `data/paper_trading/state.json`（A 腿 `daily`、`trades`、`events`、`monthly_checks`、席位状态/挂起补位）；缺数据事件 `data_missing` 同文件 |
| 判定分支 | **有信号**：触发 +100% 卖一半、15 日内破 60 日线加仓 20%、加仓后 30 日内破 99 日线全卖/涨 35% 卖 50%、剩余破 60 日线卖完等任一状态机分支，生成卖出/加仓；**无信号**：所有席位均未触发；**被门槛挡掉**：触发但价格/可排名/现金不足等导致未成交（A 为指数口径，无停牌涨跌停限制，主要是缺数据/无可排名/现金不足）；**环境不允许**：A 数据未覆盖 T-1/T、交易日历无法确认、规则文件校验失败 → 不计算不成交，记 `env_not_allowed` |

### 2.5 A 50% 月首评估（每月第一个交易日 T）

| 项目 | 内容 |
|---|---|
| 输入数据截止 | 信号日 T-1（便宜度分位、最便宜 4 个平均分位、排名/替代标注）与成交日 T 收盘价；A 数据四份 CSV 截止 T |
| 执行入口 | `paper_trading/a_leg.py::ALeg._monthly_routine`（由 `ALeg.run()` 在 `month_first` 交易日调用；先执行日度卖出，再执行月首评估，保证先卖后买）；便宜度/排名由 `paper_trading/data_a.py::AMarketData.snapshot/ranking` 计算 |
| 输出路径 | `data/paper_trading/state.json`（`monthly_checks`、`trades`、`events`、`pending_refills`）；缺数据标“查不到” |
| 判定分支 | **有信号**：平均分位触发新档位（≤40%/≤30%/≤20%）且未建仓或需升级加仓；或上月有清仓空席且存在可排名未持有品种、现金足够补位；**无信号**：平均分位 >40% 且未建仓、已满当前档位无升级、无清仓空席；**被门槛挡掉**：有触发/有补位需求但可排名不足 4 个、无可补品种、现金不足、部分卖出不触发补位、原品种未清仓等；**环境不允许**：T-1/T 数据缺失或日期不符、替代指标不可得且无同品种可排名、规则文件校验失败 → 不计算不成交，记 `env_not_allowed` |

### 2.6 组合层记录（每日/每次动作后）

| 项目 | 内容 |
|---|---|
| 输入数据截止 | 两腿各自当日 `state` 与基准收盘（H00300；v2 另记 H00922） |
| 执行入口 | 运行值守汇总 `data/paper_trading/state.json` 中两条腿账本；不做额外交易决策 |
| 输出路径 | `data/paper_trading/state.json` 的组合层汇总段（总净值=两腿净值之和、两腿各自基准对照、失败观察记录） |
| 判定分支 | **只记录**：按腿记录失败/通过/样本不足状态；**不设总判据**：不输出组合层通过/失败结论；**不干预**：一条腿失败不自动调整另一条腿 |

---

## 3. “0 单”三分解记录格式

每次动作（日度/调仓/月首评估）若成交单数为 0，必须同时落一条结构化记录，能事后分清原因。分类互斥、优先级为 **环境不允许 > 被门槛挡掉 > 无信号**（即先检查环境，再看规则拦截，最后才是规则未触发）：

```json
{
  "date": "YYYY-MM-DD",
  "leg": "v2|A",
  "action": "v2_daily|v2_rebalance|a_daily_sell|a_month_first|data_update",
  "data_cutoff": "YYYY-MM-DD",
  "signal_date": "YYYY-MM-DD",
  "trade_date": "YYYY-MM-DD",
  "orders": 0,
  "classification": "env_not_allowed | blocked_by_rules | no_signal",
  "zero_order_breakdown": {
    "env_not_allowed": [
      {"check": "数据日期未覆盖|规则SHA不符|库不可读|交易日历未确认", "detail": "查不到的具体项"}
    ],
    "blocked_by_rules": [
      {"scope": "候选代码/席位代码", "rule": "R2-xx|A§4/§5.1", "detail": "行业25%/单票5%/S<60/停牌/涨停/现金不足/可排名不足等"}
    ],
    "no_signal": [
      {"scope": "非调仓日|未触发卖出阶梯|平均分位>40%且未建仓|无清仓空席", "detail": "说明"}
    ]
  },
  "threshold_stats": {
    "eligible_pool_n": "数值或查不到",
    "hard_pass_n": "数值或查不到",
    "threshold_fail": "G1/G2/G3/G4 统计或查不到"
  },
  "note": "人工补充说明（可选）"
}
```

写法要求：

- 只填一个 `classification`，三分解中只填对应桶；其他桶保留空数组，便于统计。
- 同一动作如果既存在环境问题又存在规则拦截，只记 `env_not_allowed`，并在 detail 中注明“未进入信号计算/拦截统计不可用”。
- 被门槛挡掉必须能落到具体规则编号或规则条款；不得只写“没买”。
- 无信号必须能落到具体判据（如“非调仓日”“平均分位 >40%”“无清仓空席”）。
- 输出字段同时保留 `orders`、`trades_executed`、`real_orders`（恒 0）；写入 `data/paper_trading/state.json` 的 `journal` 段（每次运行追加，不得覆盖历史记录）。

---

## 4. 数据缺失与失败处理

1. **标记规则**：取不到的数据一律写“查不到”（报告/日志/状态使用同一词），不得猜测、插值、回填、跨品种/跨子指数拼凑。
2. **不得用旧数据顶**：指定信号日/成交日缺数据时，不得用更早交易日截面冒充；不得为了让流程跑通而退回旧日期。数据日期未覆盖到 T 即判环境不允许，停该腿动作。
3. **不得估算**：财务缺失、估值缺失、ST 状态查不到、停牌/涨跌停无法判定等，一律按规则“不满足/不买入/不交易”或标查不到处理。
4. **失败清单落盘**（至少以下位置）：
   - v2 补抓/数据校验失败：`data/reports/backfill_v2_20261222.json` → `raw_bars.failed`、`raw_bars.partial_missing`、`raw_bars.no_data`、`valuation.missing`、`valuation.close_mismatch`、`db_counts_*`；逐项代码与原因保留，不静默吞掉。
   - v2 试运行报告：`docs/paper_trading_trial_run_v2.json` → `meta.db_verification.missing`、`v2_trial.data_missing`、`v2_trial.excluded_top`（含 `T-1 估值/收盘价缺失` 等）。
   - 日常运行：`data/paper_trading/state.json` 的 `events` 中 `data_missing` / `buy_blocked` / `sell_blocked` / `buy_skipped_cash` 等事件；`journal` 中 0 单三分解的 `env_not_allowed` / `blocked_by_rules` / `no_signal`。
   - A 数据缺口：`AMarketData.snapshot` 的 `missing_assets`（状态“查不到”）；`ALeg` 事件的 `data_missing`。
5. **补抓前提**：只有使用者明确授权补抓且授权范围明确时才可补抓；使用现有适配器（同花顺/腾讯/新浪、东财管线），写前备份本地副本，压缩包 `zstd -t` + 解压 SHA 校验通过后才能入库；补抓失败立即停下报错，不用旧数据/估算替代。补抓数据仅写本地 `data/` 副本，不入库规则文件、不改历史已记账记录。
6. **失败停走**：数据下载/校验/日期覆盖任一关键项失败 → 本次动作停止并记录，等人工确认后再继续；不得跳过校验继续跑。

---

## 5. 账本与快照

### 5.1 起始快照固化

| 项目 | 口径 |
|---|---|
| 固化日期 | **2026-12-24**（当天开账、空仓起算；开盘前/首笔交易前固化；2026-12-24 收盘执行一次性初始化建仓例外） |
| 总模拟资金 | `100,000,000.00` 元 |
| v2 进攻腿 | `50,000,000.00` 元现金；初始空仓；基准：H00300（主）、H00922（硬失败对照）；空仓现金不计利息 |
| A 50% 防守腿 | 预算 `50,000,000.00` 元现金；A 腿 0；初始空仓；A 内现金 0%；档位 0；空仓现金不计利息；A 成本按 ETF 口径（佣金万三最低 5 元双边；印花 0；过户 0；不计滑点）；单席目标权重（占 A 预算）10%/17.5%/25%（初始对应 5%/8.75%/12.5% 总资金，满档单席 1,250 万）；基准：H00300 |
| 账本位置 | `data/paper_trading/state.json`（起始快照段固定保存，后续每日快照只追加，不覆盖起始快照） |
| 规则版本 | 记录 v2 规则 SHA `22df12c929ee2aec06ae98ccf5d3dfc502ab75d6d2b147e12ed163d3112d77a0`；A 规则 v0.4 commit `05f3dd4`、SHA `8f126459…` |
| 基准起点 | 2026-12-24 收盘归一为 1.0（两腿各自基准独立归一，不共用净值） |

起始快照必须包含字段：

```json
{
  "snapshot_type": "start",
  "snapshot_date": "2026-12-24",
  "disclaimer": "模拟盘、非实盘、不构成投资建议",
  "total_capital": 100000000.0,
  "v2_leg": {
    "initial_cash": 50000000.0, "cash": 50000000.0, "positions": {},
    "benchmarks": {"H00300": {"baseline_date": "2026-12-24", "baseline_value": null},
                   "H00922": {"baseline_date": "2026-12-24", "baseline_value": null}}
  },
  "a_leg": {
    "a_budget": 50000000.0, "a_budget_cash": 50000000.0, "a_leg_value": 0.0,
    "tier": 0, "positions": [],
    "benchmarks": {"H00300": {"baseline_date": "2026-12-24", "baseline_value": null}},
    "ladder_cum_seat_weight_of_a_budget": {"0": 0.0, "1": 0.10, "2": 0.175, "3": 0.25}
  },
  "rules": {
    "v2_rule_sha256": "22df12c929ee2aec06ae98ccf5d3dfc502ab75d6d2b147e12ed163d3112d77a0",
    "a_rule_version": "v0.4", "a_rule_commit": "05f3dd43b251ba1620947b3bb5a0a8264cf3e2b2"
  },
  "data_as_of": "2026-12-24",
  "real_orders": 0,
  "simulated_trades": 0
}
```

（`baseline_value` 在 2026-12-24 收盘数据到位后填入当日收盘值；缺数据填 `null` 并在日志标“查不到”。空仓现金不计利息；A 成本按 ETF 口径。2026-12-24 收盘如获批执行一次性初始化建仓，则追加初始化建仓事件与成交明细，起始快照本身保持不变。）

### 5.2 每日账本与快照

- 每日快照追加到 `data/paper_trading/state.json` 的 `daily`：日期、数据截止日、两腿各自现金/持仓市值/总净值、A 档位与席位、两腿基准值、当日成交与事件、0 单三分解记录。
- 账本必须可核对：`cash + 持仓市值 = 腿净值`；两腿净值之和 = 组合层总净值；成交记录带方向、数量、虚拟成交价、费用/税额（v2 按 R2-49；A 成本按 v0.4 未定义规则以 0 记账并披露）与原因。
- **组合层只记录**：记录两腿各自失败判据状态（v2 的 R2-60/60A/61/62/63/64；A 的 5 年滚动年化 vs H00300）；**不设总判据**、不输出组合层通过/失败；**不干预**、不自动调仓或调资金。单腿失败由年度复盘人工判断（见 `docs/decision_log.md`）。

---

## 6. 变更控制

### 6.1 规则冻结清单（未经批准不得改动）

| 类别 | 冻结内容/文件 |
|---|---|
| v2 规则卡 | `rules/value_investing_v2.md`（SHA `22df12c929ee2aec06ae98ccf5d3dfc502ab75d6d2b147e12ed163d3112d77a0`，2026-12-22 批准冻结）；连同其全部阈值、权重、资格/门槛、评分、排名、缓冲、行业 25%、单票 5%、成本/税费、卖出规则、验收/失败判据 R2-60/60A/61/62/63/64 |
| v2 参数文件 | `src/stockpassion/value_v2/config.py` 内全部常量（阈值、权重、成本费率、验收阈值等均不得改；模拟盘 5,000 万初始资金在 `paper_trading/config.py` 单独配置，不改该文件）、排除名单 `paper_trading/v2_exclusions_versioned.json`（带生效日期版本化名单，基线 19 只；每个调仓日前按 `scripts/refresh_v2_exclusions.py` 刷新并写变更日志；缺数据标查不到，不默认保留/剔除） |
| A 规则与参数 | `docs/a_simulation_50_draft_v1.md` v0.4（commit `05f3dd4`）及 `paper_trading/config.py` 中 A 的 6 品种、替代顺序、分位窗口/阈值、阶梯 20%/35%/50%、单席 5%/8.75%/12.5% 总资金（A 预算 10%/17.5%/25%）、牛市卖出阶梯（+100%、15日/60日、30日/99日/35%）、清仓后次月首日补位、5 年滚动失败判据 |
| 两条腿资金与基准 | 总 1 亿元、v2 5,000 万、A 5,000 万、A 满档 4 席各 1,250 万；v2 基准 H00300/H00922；A 基准 H00300；起始日 2026-12-24；2026-12-24 一次性初始化建仓例外（v2 T-1=2026-12-23、T=2026-12-24；A 按分位阶梯够档才建）；v2 首个常规调仓日 2026-12-31；A 首次常规评估 2027-01-04（之后每月首个交易日评估/只补位不调仓）；空仓现金不计利息；A 成本按 ETF 口径 |
| 规则冻结参数 | 不得改选股逻辑、评分权重、板块过滤、成本常量、入场阈值、仓位口径、出场规则、基准、失败判据、统计口径；不得改断言让测试变绿；不得为让数字好看回填历史/放宽口径/剔除样本/重算 |
| 组合层决策 | 两条腿各判各的失败、组合层只记录不设总判据、不干预（`docs/decision_log.md`） |

### 6.2 什么情况下允许改

- 仅在使用者明确批准后允许改：规则/参数升级（必须升版本、更新冻结记录，旧版本存档不覆盖）；经确认的口径修订；修复不影响口径的缺陷（需证明改前错、改后对且不改阈值/权重/判据）。
- 报告显示/工具类改动（如补名称、排版、把试运行报告生成路径调整）可做，但必须证明**不改变**实盘口径下的分数、排序、权重、仓位、基准与失败判据结果；新增数据只做加法、不重建表、不改写历史已记账记录；`data/` 始终不入库。
- 未获批准的“临时放宽/看情况调整/先跑出来再调参”一律不允许。

### 6.3 改前流程

1. 使用者在对话或决策记录中明确批准范围（改哪些文件/参数、为什么、代价）。
2. 记录决策：按 `docs/decision_log.md` 格式追加一条（日期、决策、理由、已知代价）。
3. 新开/使用工作分支，**main 不直接改**；先写设计/影响说明；涉及规则卡改动须同步更新版本号与 SHA，并记录旧版本。
4. 先在临时目录 + 数据库副本验证（写库前备份并报告备份路径；不改真实库）。
5. 改动后：
   - 代码/参数改动：跑定向 + 全量测试，给用例数、通过/失败/跳过、退出码；逻辑改动附“改前错、改后对”实测与变异验证（故意改坏→测试变红→还原）。
   - 报告/显示类改动：核对改前/改后分数、排序、权重、仓位、基准、失败判据完全一致，证明只改显示。
6. 只 `git add` 指定文件提交（禁用 `git add -A`/`git add .`/`git commit -a`）；按语义拆分 commit；不跳 hooks；推送工作分支，不改 main。
7. 变更完成后更新本手册/设计文档/决策记录；未验证通过不得对外使用。

---

## 7. 每日检查清单（逐条打勾）

**盘前/数据**
- [ ] 确认当前日期为交易日（或明确非交易日 no-op），使用对齐后的交易日历
- [ ] 确认 v2 数据只读副本可用，`valuation_daily`/`raw_bars` 覆盖到所需日期（至少 T-1；T 日需有收盘虚拟价）
- [ ] 确认 A 四份 CSV 更新到 T 日，数据无缺口；缺失项记录为“查不到”
- [ ] 校验规则文件 SHA 与版本：v2 `22df12c9…`、A v0.4 `8f126459…`
- [ ] 任何下载/校验/日期覆盖失败 → 记录环境不允许，停止本次动作，不用旧数据/不估算

**v2 进攻腿**
- [ ] 判断今日是否为季度调仓日（3/6/9/12 月最后一个交易日）
- [ ] 非调仓日：只做日常持仓估值/公司行为/即时事件/挂起卖单；记录 `no_signal`（非调仓日）或实际事件分支
- [ ] 调仓日：用 T-1 信号跑资格/门槛/评分/排序/目标名单，T 收盘虚拟成交，先卖后买
- [ ] 记录资格池只数、四条硬门槛通过数、各门槛拦截统计、S≥60、top30、目标只数与权重、行业 25%/单票 5% 校验
- [ ] 若 0 单：填 §3 三分解记录，确认落在 `no_signal`/`blocked_by_rules`/`env_not_allowed` 且原因可复核
- [ ] 更新 v2 失败判据观察记录（R2-60/60A/61/62/63/64；样本不足写“不能判”）

**A 50% 防守腿**
- [ ] 每个交易日：用 T-1 收盘价与 60/99 日线检查各席位牛市卖出阶梯，T 收盘虚拟成交
- [ ] 判断今日是否为每月第一个交易日；若是：先执行日度卖出，再用 T-1 便宜度/排名检查阶梯与清仓补位
- [ ] 只在有席位被全部清仓后、于下一个月第一个交易日补位；部分卖出不补位；不做定期调仓/权重再平衡
- [ ] 记录最便宜 4 个/平均分位/替代标注、触发档位、A 腿利用率、A 内现金 0%、A 预算现金
- [ ] 若 0 单：填 §3 三分解记录（不含糊写“没买”）
- [ ] 更新 A 5 年滚动失败观察记录（只判失败不判成功；样本不足写“不能判”）

**账本/快照/组合层**
- [ ] 校验两条腿各自 `cash + 持仓市值 = 腿净值`；总账户 = 两腿合计；无跨腿资金往来
- [ ] 追加当日快照到 `data/paper_trading/state.json`；起始快照（2026-12-24）未被覆盖；空仓现金不计利息已落实
- [ ] 记录两腿基准（v2：H00300、H00922；A：H00300）及归一值
- [ ] 组合层只记录两腿状态；不设组合层总判据、不自动干预另一条腿
- [ ] 所有报告/输出首页保留 **“模拟盘、非实盘、不构成投资建议”**
- [ ] `data/` 下运行产物未提交（`git status` 无 `data/` 文件）；不改 main

**收尾**
- [ ] 失败/数据缺失清单已落盘（`data/reports/`、`state.json` 的 events/journal、试运行 JSON 对应字段）
- [ ] 如有规则/代码/文档变更：按 §6 流程评审、测试、只 add 指定文件提交并推送工作分支
- [ ] 更新值守日志（日期、数据截止、两腿动作分支、0 单三分解、待人工事项）

---

> **模拟盘、非实盘、不构成投资建议。** 本手册仅用于内部运行值守与核对；不构成投资建议，不产生真实委托。

## 数据与账本位置、迁移步骤与回滚（2026-12-23）

### 位置（唯一配置项）

- 唯一配置项：`paper_trading.config.PERSISTENT_ROOT`（默认 `/home/trae/stockpassion`，可用环境变量 `STOCKPASSION_DATA_ROOT` 覆盖）。
- 由它派生的固定路径：
  - v2 个股库 `value_market.db`：`{PERSISTENT_ROOT}/data/value_market.db`
  - v2 输入库 `v2_inputs.db`：`{PERSISTENT_ROOT}/data/v2_inputs.db`
  - 模拟盘账本/状态：`{PERSISTENT_ROOT}/paper_trading/state.json`
- 代码中不再散落硬编码：`paper_trading/config.py` 导出 `VALUE_MARKET_DB_PATH`、`V2_INPUTS_DB_PATH`、`PAPER_STATE_PATH`；`store.py`、`trial_run_v2.py` 与 `scripts/` 下相关脚本统一引用。

### 迁移步骤

1. 先记录源文件清单：路径、SHA256、大小、SQLite 关键表行数（`stocks/raw_bars/valuation_daily/financial_reports/corporate_actions/risk_status/index_membership` 与 `stock_industry_current/delist_consolidation/delisted_st_supplement`）。
2. 运行 `python3 scripts/migrate_paper_data_to_persistent.py --apply`：复制到持久目录并逐项核对 SHA256、大小、可打开、关键表行数；报告写入 `docs/paper_data_migration_v1.json`。
3. 缺失文件（源路径不存在）如实记录“查不到/文件不存在”，不创建空库、不估算。
4. 旧副本保留，不自动删除；清理前列出清单并取得确认后再删（报告 `cleanup_candidates_old_copies`）。

### 回滚方式

- 旧副本保留期间：把程序路径指回环境变量 `STOCKPASSION_DATA_ROOT` 指向的旧目录，或直接把旧副本复制回原位置即可回滚；本次迁移未覆盖或删除旧文件。
- 确认新路径 SHA256 一致、能打开、关键表行数一致后再清理旧副本；清理前必须列出待删清单给使用者确认。


## 每日 23:00 自动更新执行与读结果

### 执行命令（定时器 23:00）

```bash
cd /workspace/stockpassion-zyuael0l
python3 scripts/daily_update.py --date "$(date +%F)" --workers 12
```

- 默认 `--date` 为今天；也可显式传 `--date YYYY-MM-DD`。
- 先查交易日历（`paper_trading/trading_calendar_{year}.json` 官方休市安排；缺年份回退库内 raw_bars 历史日期证据）：
  - 非交易日：退出码 **0**，不抓取、不写库，报告/日志写明“非交易日”。
  - 交易日历查不到：退出码非 0，原因写 `calendar_unavailable`。
- 交易日流程：读取活跃股（`stocks.status='listed'`）→ 同花顺主源/腾讯/新浪回退抓当日日线 → 东财抓当日估值 → 写库前备份到 `{PERSISTENT_ROOT}/data/value_market_before_daily_YYYYMMDD.db` → 事务 `INSERT OR REPLACE` 写 `raw_bars`/`valuation_daily`/`valuation_suspension_removed` → 库校验。
- 重复执行幂等：主键 `(code, trade_date)` + `INSERT OR REPLACE`，不产生重复行。
- 页面生成接线：`daily_update.py` 退出码为 0（更新成功）后自动执行 `python3 -m paper_trading.site_generator`，写出 `{PERSISTENT_ROOT}/data/site/index.html` 与 `research.html`；`daily_update.py` 退出码非 0 时跳过生成并在日志写明“跳过站点生成”，不生成看起来正常的页面；页面生成自身失败则退出码非 0。可用 `--skip-site` 临时跳过。

### 失败判定（任一命中即退出码非 0，原因写日志与报告，不静默跳过）

1. 日线抓取行数低于活跃股 **95%**（`raw_rows_below_95pct`）
2. 日线缺失率（失败+部分+无数据）/活跃股 > **5%**（`raw_missing_rate_exceeded`）
3. 估值缺失率 > **5%** 或估值抓取失败（`valuation_missing_rate_exceeded` / `valuation_fetch_failed`）
4. 同花顺来源日线与东财估值交叉校验：
   - 同花顺 403/429：每只有限退避重试最多 2 次（间隔 0.5s、1.0s 递增），仍失败才走腾讯/新浪回退；整轮累计限流达到预算（360 次）后本轮其余直接回退，避免被 403 拖住整晚；不使用旧数据顶替当日；
   - 同花顺来源行逐只与东财估值表收盘价比对，单只相对偏差 >0.5% → 自动用腾讯重抓一次；
   - 腾讯重抓后仍对不上（>0.5%）或东财估值查不到 → 记“查不到”并进失败清单 `cross_check_unresolved`，**不写入该只 raw/估值错价**；
   - 整批偏差率（同花顺来源行中偏差 >0.5% 的占比）>1% → 退出码非 0，原因 `ths_batch_deviation_rate_exceeded`。**该批闸门只在同花顺行数占当日日线总行数 ≥50% 时适用**；占比不足时只走逐只校验（对齐/换源/进查不到清单），单只 0.5% 阈值不变。
5. 库校验不一致：schema 不可读、当日行数与抓取/写入行数不符、存在重复行（`db_validation_mismatch`）

### 怎么读结果

- JSON 报告：`{PERSISTENT_ROOT}/data/reports/daily_update_YYYY-MM-DD.json`
  - 核心字段：`date`、`is_trading_day`、`calendar_source`、`status`（`ok`/`failed`/`non_trading_day`）、`exit_code`、`elapsed_sec`、`fetched`（活跃股数、日线行数/覆盖率/缺失率/来源、估值行数/缺失率）、`failure_list`、`backup_path`、`db_post`（integrity/当日行数/重复行/stocks 总数）。
  - 交叉校验（`cross_check`）：`checked_ths_rows`、`initial_deviation_n`、`batch_deviation_rate`（仅当 `batch_gate_applicable=true` 时有值）、`batch_gate_applicable`、`ths_source_share`、`observed_ths_deviation_rate`、**`switched_to_tencent_n`（换源只数）**、**`unresolved_n`（仍不一致只数，状态“查不到”）**、`unresolved` 明细、**`final_source_distribution`（最后采用的来源分布）**。
  - 同花顺限流策略（`ths_fetch_policy`）：`rate_limit_hits`、`retries_performed`、`budget_exhausted`、`skipped_after_budget`。
- 日志：`{PERSISTENT_ROOT}/data/logs/daily_update_YYYY-MM-DD.log`，失败行以 `FAIL <code>:` 开头。
- 退出码：`0` = 成功或非交易日；非 `0` = 有失败项，先看 `failure_list` 和日志的 `FAIL` 行，再看 `backup_path` 决定是否回滚。
