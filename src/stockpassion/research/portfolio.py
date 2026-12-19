"""组合账本与 A 股执行约束（只使用 raw 价格与公司行为）。

硬约束落在这里：
* T+1：当日买入的股数当日不可卖；
* 100 股整手：买卖数量必须是 100 股整数倍（送转产生的零股只能留在账上）；
* 涨停不买、跌停不卖：以执行日开盘价对比前收盘价涨跌停价判断；
* 现金不足不买：买入总成本（含费用）不得超过可用现金；
* 成本写死：佣金、印花税、过户费、滑点逐笔计算并记录；
* 公司行为发生时入账：现金分红进现金、送转增加股数（不足 1 股舍去）、配股不参与。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_UP, Decimal

from stockpassion.models import (
    ACTION_BONUS_SHARE,
    ACTION_CASH_DIVIDEND,
    ACTION_RIGHTS_ISSUE,
    ACTION_TRANSFER_SHARE,
    CorporateAction,
    DailyBar,
)

from .config import BacktestConfig

CENT = Decimal("0.01")
_ONE = Decimal("1")


def round_money(value: Decimal) -> Decimal:
    """金额/价格四舍五入到 0.01 元（ROUND_HALF_UP）。"""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _dec(value) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


@dataclass(slots=True)
class Position:
    code: str
    shares: int
    cost_total: Decimal  # 累计买入成本（含买入费用）；卖出时按股数比例结转
    dividends_received: Decimal  # 持有期间收到的现金分红（卖出时按比例归入已实现盈亏）
    bought_today: int = 0  # 当日买入股数（T+1 约束）


@dataclass(frozen=True, slots=True)
class Fill:
    """一笔成交（逐笔记录）。"""

    date: date
    code: str
    side: str  # buy / sell
    quantity: int
    open_price: Decimal
    price: Decimal  # 含滑点成交价
    gross_amount: Decimal
    commission: Decimal
    stamp_duty: Decimal
    transfer_fee: Decimal
    slippage_cost: Decimal
    total_fees: Decimal
    total_cost: Decimal  # 费用 + 滑点
    cash_flow: Decimal  # 买入为负，卖出为正
    realized_pnl: Decimal | None  # 仅卖出有；含归属分红，扣成本与费用
    reason: str
    shares_after: int


@dataclass(frozen=True, slots=True)
class CorporateActionEntry:
    """公司行为入账记录（仅在除权除息日对持仓生效）。"""

    date: date
    code: str
    action_types: tuple[str, ...]
    shares_before: int
    shares_after: int
    cash_delta: Decimal
    note: str


@dataclass(frozen=True, slots=True)
class RejectedOrder:
    """被规则拒绝的委托（涨跌停、停牌、T+1、整手、现金不足等）。"""

    date: date
    code: str
    side: str
    reason: str
    requested_qty: int | None
    detail: str


@dataclass(frozen=True, slots=True)
class DailySnapshot:
    date: date
    cash: Decimal
    positions_value: Decimal
    nav: Decimal
    holdings_count: int


@dataclass(frozen=True, slots=True)
class OpenPosition:
    code: str
    shares: int
    last_price: Decimal
    market_value: Decimal
    cost_total: Decimal
    dividends_received: Decimal


class Portfolio:
    """现金 + 持仓账本；所有方法确定性、无外部状态。"""

    def __init__(self, config: BacktestConfig, names: dict[str, str] | None = None) -> None:
        self.config = config
        self.names = dict(names or {})
        self.cash: Decimal = config.initial_cash
        self.positions: dict[str, Position] = {}
        self.last_price: dict[str, Decimal] = {}
        self.fills: list[Fill] = []
        self.action_entries: list[CorporateActionEntry] = []
        self.rejected: list[RejectedOrder] = []
        self.traded_gross: Decimal = Decimal("0")
        self.total_fees: Decimal = Decimal("0")
        self.total_slippage: Decimal = Decimal("0")

    # ---------- 日初/行情 ----------

    def begin_day(self) -> None:
        """新交易日开始：清空当日买入计数（前一日买入的股票变为可卖）。"""
        for position in self.positions.values():
            position.bought_today = 0

    def update_price(self, code: str, close: float | Decimal) -> None:
        """收盘后更新最新价（停牌日不更新，估值沿用最后已知收盘价）。"""
        self.last_price[code] = _dec(close)

    # ---------- 公司行为 ----------

    def apply_actions(self, code: str, day: date, actions: list[CorporateAction]) -> CorporateActionEntry | None:
        """在除权除息日对持仓应用公司行为；未持有则无账务影响。"""
        if not actions:
            return None
        position = self.positions.get(code)
        if position is None or position.shares <= 0:
            return None
        if any(action.code != code or action.ex_date != day for action in actions):
            raise ValueError(f"公司行为日期/代码与入账日不一致: {code} {day}")

        action_types = tuple(sorted({action.action_type for action in actions}))
        cash_per_share = Decimal("0")
        share_ratio = Decimal("0")
        rights_ratio = Decimal("0")
        for action in actions:
            action.validate()
            if action.action_type == ACTION_CASH_DIVIDEND:
                cash_per_share += _dec(action.cash_dividend_per_share)
            elif action.action_type in (ACTION_BONUS_SHARE, ACTION_TRANSFER_SHARE):
                share_ratio += _dec(action.share_ratio)
            elif action.action_type == ACTION_RIGHTS_ISSUE:
                rights_ratio += _dec(action.rights_ratio)

        shares_before = position.shares
        cash_delta = Decimal("0")
        if cash_per_share > 0:
            cash_delta = round_money(Decimal(shares_before) * cash_per_share)
            self.cash += cash_delta
            position.dividends_received += cash_delta

        shares_after = shares_before
        if share_ratio > 0:
            exact = Decimal(shares_before) * (_ONE + share_ratio)
            shares_after = int(exact.to_integral_value(rounding=ROUND_FLOOR))
            position.shares = shares_after

        notes = []
        if cash_per_share > 0:
            notes.append(f"每股现金红利 {cash_per_share}")
        if share_ratio > 0:
            notes.append(f"每股送转 {share_ratio}，不足 1 股舍去")
        if rights_ratio > 0:
            notes.append("配股不参与（未缴款）")
        entry = CorporateActionEntry(
            date=day,
            code=code,
            action_types=action_types,
            shares_before=shares_before,
            shares_after=shares_after,
            cash_delta=cash_delta,
            note="；".join(notes),
        )
        self.action_entries.append(entry)
        return entry

    # ---------- 涨跌停 ----------

    def limit_rate(self, code: str) -> Decimal:
        """涨跌停幅度：创业板/科创板 20%，其余 ST 5%，其余 10%。

        ST 状态按 2026-12 试点名单名称静态判断（已知偏差，见报告）。
        """
        prefix = code[:3]
        if prefix in ("300", "301", "302", "688", "689"):
            return Decimal("0.20")
        if "ST" in self.names.get(code, "").upper():
            return Decimal("0.05")
        return Decimal("0.10")

    def limit_prices(self, code: str, prev_close: Decimal) -> tuple[Decimal, Decimal]:
        rate = self.limit_rate(code)
        down = round_money(prev_close * (_ONE - rate))
        up = round_money(prev_close * (_ONE + rate))
        return down, up

    # ---------- 拒绝记录 ----------

    def reject(self, day: date, code: str, side: str, reason: str,
               requested_qty: int | None, detail: str) -> None:
        """记录一笔被规则拒绝的委托。"""
        self.rejected.append(RejectedOrder(
            date=day, code=code, side=side, reason=reason,
            requested_qty=requested_qty, detail=detail,
        ))

    def _reject(self, day: date, code: str, side: str, reason: str,
                requested_qty: int | None, detail: str) -> None:
        self.reject(day, code, side, reason, requested_qty, detail)

    # ---------- 卖出 ----------

    def sell(
        self,
        code: str,
        qty: int,
        day: date,
        bar: DailyBar,
        prev_close: Decimal | None,
        reason: str = "rebalance_sell",
    ) -> Fill | None:
        position = self.positions.get(code)
        if position is None or position.shares <= 0:
            self._reject(day, code, "sell", "no_position", qty, "无持仓可卖")
            return None
        if qty <= 0:
            self._reject(day, code, "sell", "invalid_qty", qty, "卖出数量非正")
            return None
        if qty % self.config.lot_size != 0:
            self._reject(day, code, "sell", "not_board_lot", qty,
                         f"卖出数量 {qty} 不是 {self.config.lot_size} 股整数倍")
            return None
        sellable = position.shares - position.bought_today
        if sellable <= 0:
            self._reject(day, code, "sell", "t_plus_one", qty,
                         f"当日买入 {position.bought_today} 股，T+1 不可卖")
            return None
        if qty > sellable:
            self._reject(day, code, "sell", "insufficient_sellable", qty,
                         f"可卖 {sellable} 股（持仓 {position.shares}，当日买入 {position.bought_today}）")
            return None
        if prev_close is None:
            self._reject(day, code, "sell", "no_prev_close", qty, "无前收盘价，无法判断跌停")
            return None
        open_price = _dec(bar.open)
        limit_down, _ = self.limit_prices(code, prev_close)
        if open_price <= limit_down:
            self._reject(day, code, "sell", "limit_down", qty,
                         f"开盘 {open_price} <= 跌停价 {limit_down}")
            return None

        price = round_money(open_price * (_ONE - self.config.slippage_rate))
        if price <= 0:
            self._reject(day, code, "sell", "invalid_price", qty, f"滑点后价格非正: {price}")
            return None
        gross = round_money(price * qty)
        commission = max(
            self.config.min_commission,
            round_money(gross * self.config.commission_rate),
        )
        stamp_duty = round_money(gross * self.config.stamp_duty_rate(day))
        transfer_fee = round_money(gross * self.config.transfer_fee_rate)
        total_fees = commission + stamp_duty + transfer_fee
        net = gross - total_fees
        slippage_cost = round_money((open_price - price) * qty)

        if qty == position.shares:
            allocated_cost = position.cost_total
            allocated_dividends = position.dividends_received
        else:
            allocated_cost = round_money(position.cost_total * Decimal(qty) / Decimal(position.shares))
            allocated_dividends = round_money(
                position.dividends_received * Decimal(qty) / Decimal(position.shares))
        realized_pnl = round_money(net + allocated_dividends - allocated_cost)

        position.shares -= qty
        position.cost_total -= allocated_cost
        position.dividends_received -= allocated_dividends
        shares_after = position.shares
        if position.shares == 0:
            del self.positions[code]

        self.cash += net
        self.traded_gross += gross
        self.total_fees += total_fees
        self.total_slippage += slippage_cost
        fill = Fill(
            date=day, code=code, side="sell", quantity=qty,
            open_price=open_price, price=price, gross_amount=gross,
            commission=commission, stamp_duty=stamp_duty, transfer_fee=transfer_fee,
            slippage_cost=slippage_cost, total_fees=total_fees,
            total_cost=total_fees + slippage_cost, cash_flow=net,
            realized_pnl=realized_pnl, reason=reason, shares_after=shares_after,
        )
        self.fills.append(fill)
        return fill

    # ---------- 买入 ----------

    def buy(
        self,
        code: str,
        qty: int,
        day: date,
        bar: DailyBar,
        prev_close: Decimal | None,
        reason: str = "rebalance_buy",
    ) -> Fill | None:
        if qty <= 0:
            self._reject(day, code, "buy", "invalid_qty", qty, "买入数量非正")
            return None
        if qty % self.config.lot_size != 0:
            self._reject(day, code, "buy", "not_board_lot", qty,
                         f"买入数量 {qty} 不是 {self.config.lot_size} 股整数倍")
            return None
        if prev_close is None:
            self._reject(day, code, "buy", "no_prev_close", qty, "无前收盘价，无法判断涨停")
            return None
        open_price = _dec(bar.open)
        _, limit_up = self.limit_prices(code, prev_close)
        if open_price >= limit_up:
            self._reject(day, code, "buy", "limit_up", qty,
                         f"开盘 {open_price} >= 涨停价 {limit_up}")
            return None

        price = round_money(open_price * (_ONE + self.config.slippage_rate))
        gross = round_money(price * qty)
        commission = max(
            self.config.min_commission,
            round_money(gross * self.config.commission_rate),
        )
        transfer_fee = round_money(gross * self.config.transfer_fee_rate)
        total_fees = commission + transfer_fee
        total_cost = gross + total_fees
        if total_cost > self.cash:
            self._reject(day, code, "buy", "insufficient_cash", qty,
                         f"需 {total_cost}，可用现金 {self.cash}")
            return None
        slippage_cost = round_money((price - open_price) * qty)

        position = self.positions.get(code)
        if position is None:
            position = Position(code=code, shares=0, cost_total=Decimal("0"),
                                dividends_received=Decimal("0"))
            self.positions[code] = position
        position.shares += qty
        position.cost_total += total_cost
        position.bought_today += qty

        self.cash -= total_cost
        self.traded_gross += gross
        self.total_fees += total_fees
        self.total_slippage += slippage_cost
        fill = Fill(
            date=day, code=code, side="buy", quantity=qty,
            open_price=open_price, price=price, gross_amount=gross,
            commission=commission, stamp_duty=Decimal("0"), transfer_fee=transfer_fee,
            slippage_cost=slippage_cost, total_fees=total_fees,
            total_cost=total_fees + slippage_cost, cash_flow=-total_cost,
            realized_pnl=None, reason=reason, shares_after=position.shares,
        )
        self.fills.append(fill)
        return fill

    def buy_max(
        self,
        code: str,
        budget: Decimal,
        day: date,
        bar: DailyBar,
        prev_close: Decimal | None,
        reason: str = "rebalance_buy",
    ) -> Fill | None:
        """在预算与可用现金内，按 100 股整手买入能买的最大数量。"""
        if budget <= 0:
            self._reject(day, code, "buy", "insufficient_cash", 0, f"预算 {budget} <= 0")
            return None
        if prev_close is None:
            self._reject(day, code, "buy", "no_prev_close", None, "无前收盘价，无法判断涨停")
            return None
        open_price = _dec(bar.open)
        _, limit_up = self.limit_prices(code, prev_close)
        if open_price >= limit_up:
            self._reject(day, code, "buy", "limit_up", None,
                         f"开盘 {open_price} >= 涨停价 {limit_up}")
            return None
        price = round_money(open_price * (_ONE + self.config.slippage_rate))
        if price <= 0:
            self._reject(day, code, "buy", "invalid_price", None, f"滑点后价格非正: {price}")
            return None
        effective_budget = min(budget, self.cash)
        unit_cost = price * (_ONE + self.config.commission_rate + self.config.transfer_fee_rate)
        qty = int((effective_budget / unit_cost).to_integral_value(rounding=ROUND_FLOOR))
        qty = (qty // self.config.lot_size) * self.config.lot_size
        while qty > 0:
            gross = round_money(price * qty)
            commission = max(
                self.config.min_commission,
                round_money(gross * self.config.commission_rate),
            )
            transfer_fee = round_money(gross * self.config.transfer_fee_rate)
            total_cost = gross + commission + transfer_fee
            if total_cost <= budget and total_cost <= self.cash:
                break
            qty -= self.config.lot_size
        if qty <= 0:
            self._reject(day, code, "buy", "insufficient_cash", 0,
                         f"预算 {budget} 不足以买入 1 手（价格 {price}）")
            return None
        return self.buy(code, qty, day, bar, prev_close, reason=reason)

    # ---------- 估值 ----------

    def positions_value(self) -> Decimal:
        total = Decimal("0")
        for code, position in self.positions.items():
            if position.shares <= 0:
                continue
            if code not in self.last_price:
                raise ValueError(f"持仓 {code} 缺少最新价，无法估值")
            total += Decimal(position.shares) * self.last_price[code]
        return round_money(total)

    def snapshot(self, day: date) -> DailySnapshot:
        positions_value = self.positions_value()
        return DailySnapshot(
            date=day,
            cash=round_money(self.cash),
            positions_value=positions_value,
            nav=round_money(self.cash + positions_value),
            holdings_count=len([p for p in self.positions.values() if p.shares > 0]),
        )

    def open_positions(self) -> list[OpenPosition]:
        result = []
        for code in sorted(self.positions):
            position = self.positions[code]
            if position.shares <= 0:
                continue
            price = self.last_price.get(code, Decimal("0"))
            result.append(OpenPosition(
                code=code,
                shares=position.shares,
                last_price=price,
                market_value=round_money(Decimal(position.shares) * price),
                cost_total=round_money(position.cost_total),
                dividends_received=round_money(position.dividends_received),
            ))
        return result
