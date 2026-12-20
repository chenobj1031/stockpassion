id: value-investing
version: v1.3
status: frozen-backtest-only
frozen_at: 2026-12-20
approved_by: null
scope: stockpassion 回测底座；不接实盘、不下单、不建三仓

universe:
  pool: 沪深全A（约5222只，不含北交所，含ST/新股，退市逐只补，免费源）
  exclude: [金融(当前分类静态名单,非PIT近似), ST/*ST/退市整理期, 上市不足3个完整会计年度, 估值历史不足3年, TTM净利润<=0或PE<=0, PB<0]
  delist: 保留计入；退市整理期最后交易日有量按收盘价清仓；无量或跌停顺延至整理期内首个可成交日收盘并记录天数；期末仍未成交按最后可得收盘价记账并标未成交

entry:
  valuation: [PE_TTM或PB自身近5年<=30%分位(仅正值), FCF收益率>=3%, 股息率>=自身近3年中位数, 近3年至少一次已实施现金分红]
  quality: [ROE>=10%连续3个完整年度, ROIC>=8%, 经营现金流/净利润>=0.8连续3年, 非金融资产负债率<=60%单阈值]
  disabled_branches: [低于行业中位数(待数据), 行业上限(待数据)]
  thresholds_status: 候选，未批准
  data_cutoff: 公告日<=复核日

realization:
  roe: 最近一个完整年度ROE>=10%
  and_any: [买入日次年起每个完整自然年至少一次已实施现金分红, PE_TTM>=自身近5年50%分位(复核日当日满足)]

exit:
  fundamental_deterioration: 连续2报告期ROE<8%或经营现金流/净利润<0.5、审计非标、违规担保占款 -> 清仓（调仓日）
  valuation_repair: PE>=自身近5年70%分位 -> 减半并锁定不补回；解锁条件分位<=30%或清仓
  logic_break: 清仓（调仓日；回测不建模）
  st_event: 持仓被实施ST/*ST -> 30个交易日内复核清仓
  delist_event: 按universe.delist
  time_stop: 计时钟=买入成交日；满3年未兑现强制复核；满5年仍未兑现清仓；不豁免
  price_stop: 无
  cooldown: 满5年清仓后12个月内不得再买同一只

holding:
  max_names: 20
  weighting: 等权；目标权重=min(40%/N,5%)，N=当次持有只数(含锁定票)
  single_name_cap: 0.05
  leg_cap: 0.40
  underfill: N<8不补位，差额留现金
  overfill: 现有持仓+全部达标候选统一按估值分位取前20；锁定票占名额不参与换出
  batch_entry: 取消
  locked_cash: 减半释放资金按当次排序分配，无新标的留现金

rebalance:
  dates: 每年5月、9月、11月首个交易日
  order: 事件类清仓(ST/退市) -> 调仓日清仓类(恶化/逻辑破坏/5年到期) -> 排序取前20 -> 等权建仓 -> 估值修复减半锁定
  offcycle: 3年复核、5年到期落在两次调仓之间的，顺延至下一调仓日

accounting:
  price: 不复权raw
  signal_cutoff: 复核日前一交易日(T-1)收盘可得
  trade_price: 调仓日(T)收盘价
  dividend: 现金入账、不自动再投资；除权除息日入账；税前不扣红利税
  dividend_year: 自然年；买入当年不计，自买入日次年起按完整自然年
  corporate_actions: 送转/配股/拆并股须调股数；缺失逐只标注

benchmark: H00985；报告注明基准含北交所、组合不含
window: 2021-2026
industry: 不设上限；只报最新一期行业分布
evaluation: 6年窗口、3年滚动；N<30标不可用于调参
unresolved: []
unverified_tagged: [5222只数量, H00985是否实际含北交所及样本范围, 财报披露截止日口径, 红利税规则, 0分红6只名单, 960行/8.20pp出处, 免费源送转配股事件是否齐全, 金融静态名单为当前分类非PIT, 免费源无历史行业分类, 50只PoC与陆核实测之外的其余数据可得性]
