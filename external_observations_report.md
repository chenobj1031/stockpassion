# 外部环境观测接入交付说明

生成日期：2026-12-27；页面数据日：2026-12-25；代码分支：`trae/paper-trading-v1`（工作仓库 `/home/trae/stockpassion/repo`）。

## 一、数据可得性核查表（逐项实测）

| 项目 | 数据源（接口/页面） | 历史起点 | 更新频率 | 当前最新值 / 上一期 | 能否稳定取到 |
|---|---|---|---|---|---|
| 制造业 PMI | 东方财富数据中心 `RPT_ECONOMY_PMI`，字段 `MAKE_INDEX`（页面 data.eastmoney.com/cjsj/pmi.html） | 2008-01（实测 227 期） | 月度 | 2026-11 = 49.4；2026-10 = 49.3 | 能。实测 200，返回真实字段 |
| 社会融资规模增量 | 人民银行调查统计司年度统计表 → 2026年统计数据 → 社会融资规模 → 附件《社会融资规模增量统计表》（htm），取表内“社会融资规模增量”列 | 年度页面最早可查 2012 年（2011 及更早无该子栏）；本模块只读当年+上一年表 | 月度 | 2026-11 = 15,998 亿元；2026-10 = 11,487 亿元 | 能。2026-01～11 合计 302,145 亿元 = 30.21 万亿元，与央行 2026 年 11 月金融统计数据报告一致 |
| 企业中长期贷款新增 | 人民银行《金融机构人民币信贷收支表》→ 企（事）业单位贷款 → （2）中长期贷款月末余额；当月新增 = 本月末余额 − 上月末余额 | 同上（年度页面 2012 年起；本次实测 2025、2026 表） | 月度 | 2026-11 = 4,602.61 亿元；2026-10 = 1,626.01 亿元 | 能。累计校验：2025-12 余额 1,180,722.19 → 2026-11 1,252,242.74，增加 71,520.55 亿元 = 7.15 万亿元，与央行 2026 年 11 月报告“前十一个月……中长期贷款增加 7.15 万亿元”一致 |
| 美国 10 年期国债收益率 | 美国财政部 Daily Treasury Par Yield Curve Rates CSV，字段 `10 Yr` | 官方年度 CSV 实测 1995、2000、2010、2025、2026 均可取 | 日度（美国交易日） | 2026-12-24 = 5.04%；2026-12-23 = 5.03% | 能。实测 200 |
| 预付款项 / 应收账款 / 存货 | 东方财富 F10 `zcfzbAjaxNew`，字段 `PREPAYMENT` / `ACCOUNTS_RECE` / `INVENTORY`（另有 `TOTAL_CURRENT_ASSETS`、`CONTRACT_LIAB`、`ADVANCE_RECEIVABLES`、`GOODWILL`） | F10 可取多期季报/年报；本次请求最近 8 个季末，返回 2025-12～2026-09 共 5 期 | 季度（随公告更新） | 30/30 只持仓取到 2026 三季报（公告日 2026-10-23～10-31） | 能。东财 F10 现有采集通道 `fetch_statements` 同为该接口，只是此前未把这些列写入数据库 |
| 经营现金流 | 东方财富 F10 `xjllbAjaxNew`，字段 `NETCASH_OPERATE`；收入用 `lrbAjaxNew` 的 `TOTAL_OPERATE_INCOME` | 同上 | 季度 | 30/30 取到 2026 三季报累计值 | 能 |
| 前五大客户占比 | 东财 F10 结构化接口**没有**该字段（`BusinessAnalysis/PageAjax` 只有 zyfw/zygcfx/jyps）；改从同花顺 F10 经营分析页 `https://basic.10jqka.com.cn/{code}/operate.html` 取页面文本“前5大客户：共销售了…占营业收入的…%” | 页面可显示多期（通常为年报/中报），最新披露期因股票而异 | 通常半年/年度披露 | 30/30 取到；例如 000404 = 38.92%（2025-12-31）；9 只披露期早于 2025-01-01（2014–2024），页面标注“披露较旧” | 能，但属 HTML 页面解析，非 JSON 字段；披露期可能较旧，已按披露期展示 |
| 扣非净利润 / 商誉（背景项，未接入页面） | 东财 F10 `ZYZBAjaxNew.KCFJCXSYJLR`（扣非净利）、`zcfzbAjaxNew.GOODWILL`（商誉） | 同上 | 季度/年度 | 未回填数据库 | 接口可取得；本次未接入展示、未改 database 表 |

补充：`value_market.db` 的 `financial_reports` 表现有 22 列中没有 `PREPAYMENT`、`ACCOUNTS_RECE`、`INVENTORY`、`CONTRACT_LIAB`、`ADVANCE_RECEIVABLES`、`GOODWILL`、`KCFJCXSYJLR` 等字段；本次只读正式库，未改表、未回填。

## 二、改了哪些文件

1. `paper_trading/external_observations.py`（新增）：四类宏观/美债抓取解析、东财 F10 + 同花顺 F10 财报取数、缓存读写、TTL 按项过期、单项失败降级。
2. `paper_trading/config.py`：新增 `EXTERNAL_OBSERVATIONS_CACHE_PATH = data/external_observations.json`。
3. `paper_trading/site_generator.py`：新增 `render_external_environment` 区块、导航项、页面专用白话检查函数、上下文读取缓存；不联网。
4. `scripts/daily_update.py`：数据更新成功后按 TTL 刷新外部缓存；任何异常只记录降级，不改变每日更新退出码。
5. `src/stockpassion/judgment_gate.py`：新增 `find_external_observation_references` / `assert_external_observations_not_affecting_positions` AST 断言。
6. `paper_trading/a_leg.py`、`paper_trading/v2_leg.py`：在 `run()` 启动时执行上述断言（各加 1 行）。
7. `tests/test_external_observations.py`（新增 19 个用例）+ `tests/fixtures/external_observations/`（真实抓取样本 16 个文件）。
8. `docs/mutation_external_observations.txt`：变异验证记录。

## 三、页面改前 / 改后（2026-12-25 数据）

- 改前：`index_before.html`（112,461 字节）只有 7 个区块：市场体温、数据可信吗、进攻策略、防守策略、总账、明天安排、查不到的信息。
- 改后：`index.html`（174,843 字节）在「市场体温」之后新增「外部环境」区块（导航也新增入口），包含：
  - 四项外部指标卡片：当前值、上一期值、更新时间、白话含义；
  - 30 只持仓的财报排雷提示表 + 需要留意的提示清单；
  - 折叠技术区：来源、原始字段、缓存策略、未采清单与补采工作量、判定隔离说明；
  - 可见免责声明：“外部环境只做参考展示，不参与任何买卖判断。”
- 页面自检通过：必需字符串齐全、无 None 泄漏、HTML 可解析、原文核对 12/12、白话违禁词检查 PASS。
- 本次外部数据：PMI 49.4 / 49.3；社融 15,998 / 11,487 亿元；企业中长期贷款新增 4,602.61 / 1,626.01 亿元；美债 10Y 5.04% / 5.03%；财报 30/30 只取到，13 只股票共 16 条提示，其中 4 只预收（合同负债）查不到，9 只客户披露期较旧。

## 四、测试与变异验证

- 全量测试：608 passed, 5 skipped, exit 0（基线 589 passed, 5 skipped；新增 19 个用例）。
- 隔离的 AST 断言：扫描 `DECISION_MODULES`（a_leg/v2_leg/data_a/data_v2/benchmarks/trial_run/trial_run_v2/value_v2 engine/rules/config），发现外部观测引用即抛 AssertionError；真实模块扫描通过。
- 变异验证：在 `paper_trading/a_leg.py` 的 `_monthly_routine` 加入 `_pmi_observation = 49.4` 并让 `_pmi_observation < 50` 作为产出新档位的附加条件：
  - AST 用例 `test_decision_modules_do_not_reference_external_observations`：exit=1（变红）；
  - A 腿行为用例 `test_a_ladder_20_35_50_and_equal_four_seats`：exit=1（变红）；
  - 还原后 sha256 与备份一致，两条用例 exit=0。
- 缓存实测：第二次按同一日期运行 CLI 时 5 项全部 skipped_fresh；TTL 为月度/财报 168 小时、美债 20 小时；单项抓取失败只标该项 refresh_error 并保留上次成功数据，缓存为空则标查不到。

## 五、查不到 / 未做清单

1. `value_market.db` 全市场应收账款、存货、预付款、合同负债、商誉、扣非净利未落库（数据未采）；本次不改表、不回填。补采工作量：schema 加法补列 7 个字段（副本验证幂等）→ 扩展 `collect_value_full.py` 的 `parse_statement_rows` / `build_financial_reports` → 重抓 5,222 只 × 3 张表 ≈ 15,666 次请求并补 PIT 公告日核对；客户集中度需 5,222 只 × 1 次同花顺经营分析页请求或改洗巨潮年报全文。
2. 000690.SZ、002215.SZ、002758.SZ、603365.SH 的合同负债/预收两期都未列示，页面标“查不到”，不填 0。
3. 9 只持仓的同花顺客户集中度披露期早于 2025-01-01（最早 2014 年），页面保留披露期并标“披露较旧”，不估算、不更新。
4. 人民银行 2012 年社会融资规模子栏页面存在，但更早年份未逐一验证格式兼容性；本模块只读当年+上一年表，不拉全历史。
5. 本次未改 v2 四条门槛、评分权重、top30≥S60、单票 5%/行业 25%、佣金、A 腿参数、2026-12-31 调仓链路。
