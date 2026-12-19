"""研究/回测基线配置：所有参数事前写死，不做参数扫描或优化。

基线规则（固定，不随行情调整）：
* 股票池：公司行为覆盖台账 batch=pilot_50 且状态为 covered/no_event 的 50 只；
  某只票在上市（首根 raw 日线）之前不进入候选，停牌/退市按组合规则处理。
* 信号：每 20 个交易日收盘后，用**不复权 raw 收盘价**计算过去 20 个交易日的涨跌幅
  （close_t / close_{t-20} - 1），只在信号日与 20 日前都有 raw 日线的股票中排名，
  取前 5 名（并列按代码升序）。
* 执行：信号日下一个交易日开盘执行；先卖出不在目标名单里的持仓（100 股整手），
  再用可用现金等额买入尚未持有的目标股票（100 股整手）；已持有的目标股票不加减仓。
* 成本：佣金万三（最低 5 元，双向）、印花税卖出（2023-08-28 前千一，之后万五）、
  过户费十万分之一（双向）、滑点单边 5bp；全部写死在配置里并逐笔记账。
* 公司行为：只在除权除息日当天入账——现金分红进现金，送股/转增按比例增加股数
  （不足 1 股舍去），配股不参与（50 只样本内配股事件为 0 条）。
* qfq 不参与信号、执行和估值；只在报告里按显式 basis_date 展示/对照。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

BASELINE_ID = "baseline_momentum_top5_20d_rebalance20d_v1"
BASELINE_NAME = "20 日动量前 5 等权（20 交易日调仓）"
DISCLAIMER = "基线冒烟，不是策略结论，不构成投资建议。"


@dataclass(frozen=True, slots=True)
class BacktestConfig:
    """固定基线参数；冻结对象，运行期不可改。"""

    start: date = date(2023, 1, 3)
    end: date = date(2026, 12, 18)
    initial_cash: Decimal = Decimal("1000000.00")
    lookback_days: int = 20
    rebalance_every: int = 20
    top_n: int = 5
    lot_size: int = 100

    # 交易成本（写死并逐笔记账）
    commission_rate: Decimal = Decimal("0.0003")  # 佣金 0.03%（双向）
    min_commission: Decimal = Decimal("5.00")  # 单笔最低佣金 5 元
    transfer_fee_rate: Decimal = Decimal("0.00001")  # 过户费 0.001%（双向）
    stamp_duty_rate_before: Decimal = Decimal("0.001")  # 2023-08-28 前印花税 0.1%（卖出）
    stamp_duty_rate_after: Decimal = Decimal("0.0005")  # 2023-08-28 起印花税 0.05%（卖出）
    stamp_duty_change_date: date = date(2023, 8, 28)
    slippage_rate: Decimal = Decimal("0.0005")  # 单边滑点 5bp

    annualization_days: int = 252
    risk_free_rate: Decimal = Decimal("0")  # 夏普计算中无风险利率按 0

    def stamp_duty_rate(self, day: date) -> Decimal:
        """按卖出日返回印花税率（写死的官方调整时点）。"""
        if day < self.stamp_duty_change_date:
            return self.stamp_duty_rate_before
        return self.stamp_duty_rate_after

    def to_dict(self) -> dict:
        """供报告与指纹使用的纯字符串/整数表示（避免浮点差异）。"""
        return {
            "baseline_id": BASELINE_ID,
            "baseline_name": BASELINE_NAME,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "initial_cash": str(self.initial_cash),
            "lookback_days": self.lookback_days,
            "rebalance_every": self.rebalance_every,
            "top_n": self.top_n,
            "lot_size": self.lot_size,
            "commission_rate": str(self.commission_rate),
            "min_commission": str(self.min_commission),
            "transfer_fee_rate": str(self.transfer_fee_rate),
            "stamp_duty_rate_before": str(self.stamp_duty_rate_before),
            "stamp_duty_rate_after": str(self.stamp_duty_rate_after),
            "stamp_duty_change_date": self.stamp_duty_change_date.isoformat(),
            "slippage_rate": str(self.slippage_rate),
            "annualization_days": self.annualization_days,
            "risk_free_rate": str(self.risk_free_rate),
        }


DEFAULT_CONFIG = BacktestConfig()
