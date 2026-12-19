"""组合账本与 A 股执行约束（只使用 raw 价格与公司行为 entitlement 口径）。

硬约束落在这里：
* T+1：当日买入的股数当日不可卖；
* 整手/零股（分板块）：
  - 主板/创业板（非科创板）：买入 100 股整数倍；卖出 100 股整数倍，余额不足 100 股
    或清仓时可一次性申报卖出；
  - 科创板（688/689）：买入最低 200 股，超过 200 股可按 1 股递增；卖出余额不足 200 股
    或清仓时可一次性申报卖出；
* 涨停不买、跌停不卖：以执行日开盘价对比涨跌停价；除权除息日涨跌停价以当日除权参考价
  为基准；新股上市前 5 个交易日等无涨跌幅情形由引擎单列；
* 现金不足不买；成本写死逐笔记账；
* 公司行为发生时入账：只用 entitlement（现金分红进现金、送转增加股数，不足 1 股舍去）；
* 风险警示（ST）按带生效日期的状态表切换 5% 涨跌停，不用 2026 年名称倒推。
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
STAR_PREFIXES = ("688", "689")
STAR_MIN_BUY = 200


def round_money(value: Decimal) -> Decimal:
    """金额/价格四舍五入到 0.01 元（ROUND_HALF_UP）。"""
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _dec(value) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


@dataclass(slots=True)
class Position:
    code: str
    shares: int
    cost_total: Decimal
    dividends_received: Decimal
    bought_today: int = 0


@dataclass(frozen=True, slots=True)
class Fill:
    """一笔成交（逐笔记录）。"""

    date: date
    code: str
    side: str  # buy / sell
    quantity: int
    open_price: Decimal
    price: Decimal
    gross_amount: Decimal
    commission: Decimal
    stamp_duty: Decimal
    transfer_fee: Decimal
    slippage_cost: Decimal
    total_fees: Decimal
    total_cost: Decimal  # 费用 + 滑点（不含本金）
    cash_flow: Decimal  # 买入为负，卖出为正
    realized_pnl: Decimal | None
    reason: str
    shares_after: int


@dataclass(frozen=True, slots=True)
class CorporateActionEntry:
    date: date
    code: str
    action_types: tuple[str, ...]
    shares_before: int
    shares_after: int
    cash_delta: Decimal
    note: str


@dataclass(frozen=True, slots=True)
class RejectedOrder:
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
    max_position_weight: Decimal | None = None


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

    def __init__(
        self,
        config: BacktestConfig,
        names: dict[str, str] | None = None,
        risk_status: dict[str, tuple[tuple[date, bool], ...]] | None = None,
    ) -> None:
        self.config = config
        self.names = dict(names or {})
        # code -> 按生效日升序的 (effective_date, is_st)
        self.risk_status = {
            code: tuple(sorted(entries)) for code, entries in (risk_status or {}).items()
        }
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
        for position in self.positions.values():
            position.bought_today = 0

    def update_price(self, code: str, close: float | Decimal) -> None:
        self.last_price[code] = _dec(close)

    # ---------- 公司行为（只用 entitlement） ----------

    def apply_actions(self, code: str, day: date, actions: list[CorporateAction]) -> CorporateActionEntry | None:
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
                if action.cash_dividend_per_share_entitlement is None:
                    raise ValueError(f"{code} {day} 缺少 entitlement 现金红利，unverifiable 不入账")
                cash_per_share += _dec(action.cash_dividend_per_share_entitlement)
            elif action.action_type in (ACTION_BONUS_SHARE, ACTION_TRANSFER_SHARE):
                if action.share_ratio_entitlement is None:
                    raise ValueError(f"{code} {day} 缺少 entitlement 送转比例，unverifiable 不入账")
                share_ratio += _dec(action.share_ratio_entitlement)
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
            notes.append(f"每股现金红利(entitlement) {cash_per_share}")
        if share_ratio > 0:
            notes.append(f"每股送转(entitlement) {share_ratio}，不足 1 股舍去")
        if rights_ratio > 0:
            notes.append("配股不参与（未缴款）")
        entry = CorporateActionEntry(
            date=day, code=code, action_types=action_types,
            shares_before=shares_before, shares_after=shares_after,
            cash_delta=cash_delta, note="；".join(notes),
        )
        self.action_entries.append(entry)
        return entry

    # ---------- 涨跌停 ----------

    def is_star(self, code: str) -> bool:
        return code[:3] in STAR_PREFIXES

    def is_risk_warning(self, code: str, day: date | None) -> bool:
        """按带生效日期的风险警示表判断；查不到记录按非 ST（绝不用当前名称倒推）。"""
        if day is None:
            return False
        entries = self.risk_status.get(code, ())
        active = False
        for effective_date, is_st in entries:
            if effective_date <= day:
                active = is_st
            else:
                break
        return active

    def limit_rate(self, code: str, day: date | None = None) -> Decimal:
        """涨跌停幅度：创业板/科创板 20%；风险警示表 ST 5%；其余 10%。"""
        if code[:3] in ("300", "301", "302", "688", "689"):
            return Decimal("0.20")
        if self.is_risk_warning(code, day):
            return Decimal("0.05")
        return Decimal("0.10")

    def limit_prices(
        self,
        code: str,
        prev_close: Decimal,
        day: date | None = None,
        reference: Decimal | None = None,
    ) -> tuple[Decimal, Decimal]:
        """涨跌停价；除权除息日由调用方传 reference=除权参考价。"""
        base = reference if reference is not None else prev_close
        rate = self.limit_rate(code, day)
        down = round_money(base * (_ONE - rate))
        up = round_money(base * (_ONE + rate))
        return down, up

    def reject(self, day: date, code: str, side: str, reason: str,
               requested_qty: int | None, detail: str) -> None:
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
        *,
        limit_reference: Decimal | None = None,
        limit_exempt: bool = False,
    ) -> Fill | None:
        position = self.positions.get(code)
        if position is None or position.shares <= 0:
            self._reject(day, code, "sell", "no_position", qty, "无持仓可卖")
            return None
        if qty <= 0:
            self._reject(day, code, "sell", "invalid_qty", qty, "卖出数量非正")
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
        if self.is_star(code):
            # 科创板：余额不足 200 股或清仓可一次性卖出；其余卖出不少于 200 股
            if qty != position.shares and qty < STAR_MIN_BUY:
                self._reject(day, code, "sell", "not_board_lot", qty,
                             f"科创板卖出 {qty} 股不足 200 股（清仓/余额不足可一次性卖出）")
                return None
        else:
            if qty % self.config.lot_size != 0 and qty != position.shares:
                self._reject(day, code, "sell", "not_board_lot", qty,
                             f"卖出 {qty} 股不是 {self.config.lot_size} 股整数倍（清仓可含零股一次性卖出）")
                return None
        if not limit_exempt:
            if prev_close is None:
                self._reject(day, code, "sell", "no_prev_close", qty, "无前收盘价，无法判断跌停")
                return None
            open_price = _dec(bar.open)
            limit_down, _ = self.limit_prices(
                code, prev_close, day, reference=limit_reference)
            if open_price <= limit_down:
                self._reject(day, code, "sell", "limit_down", qty,
                             f"开盘 {open_price} <= 跌停价 {limit_down}")
                return None
        open_price = _dec(bar.open)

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
        *,
        limit_reference: Decimal | None = None,
        limit_exempt: bool = False,
    ) -> Fill | None:
        if qty <= 0:
            self._reject(day, code, "buy", "invalid_qty", qty, "买入数量非正")
            return None
        if self.is_star(code):
            if qty < STAR_MIN_BUY:
                self._reject(day, code, "buy", "not_board_lot", qty,
                             f"科创板买入最低 {STAR_MIN_BUY} 股（超过 200 股可按 1 股递增）")
                return None
        elif qty % self.config.lot_size != 0:
            self._reject(day, code, "buy", "not_board_lot", qty,
                         f"买入数量 {qty} 不是 {self.config.lot_size} 股整数倍")
            return None
        open_price = _dec(bar.open)
        if not limit_exempt:
            if prev_close is None:
                self._reject(day, code, "buy", "no_prev_close", qty, "无前收盘价，无法判断涨停")
                return None
            _, limit_up = self.limit_prices(
                code, prev_close, day, reference=limit_reference)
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
        *,
        limit_reference: Decimal | None = None,
        limit_exempt: bool = False,
    ) -> Fill | None:
        """在预算与可用现金内按板块规则买入最大数量。"""
        if budget <= 0:
            self._reject(day, code, "buy", "insufficient_cash", 0, f"预算 {budget} <= 0")
            return None
        open_price = _dec(bar.open)
        if not limit_exempt:
            if prev_close is None:
                self._reject(day, code, "buy", "no_prev_close", None, "无前收盘价，无法判断涨停")
                return None
            _, limit_up = self.limit_prices(
                code, prev_close, day, reference=limit_reference)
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
        if self.is_star(code):
            step = 1
            min_qty = STAR_MIN_BUY
        else:
            qty = (qty // self.config.lot_size) * self.config.lot_size
            step = self.config.lot_size
            min_qty = self.config.lot_size
        while qty >= min_qty:
            gross = round_money(price * qty)
            commission = max(
                self.config.min_commission,
                round_money(gross * self.config.commission_rate),
            )
            transfer_fee = round_money(gross * self.config.transfer_fee_rate)
            total_cost = gross + commission + transfer_fee
            if total_cost <= budget and total_cost <= self.cash:
                break
            qty -= step
        if qty < min_qty:
            self._reject(day, code, "buy", "insufficient_cash", 0,
                         f"预算 {budget} 不足以买入最小申报数量 {min_qty} 股（价格 {price}）")
            return None
        return self.buy(
            code, qty, day, bar, prev_close, reason=reason,
            limit_reference=limit_reference, limit_exempt=limit_exempt)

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
        nav = round_money(self.cash + positions_value)
        max_weight: Decimal | None = None
        if self.positions:
            weights = []
            for code, position in self.positions.items():
                if position.shares <= 0:
                    continue
                price = self.last_price.get(code)
                if price is None:
                    continue
                weights.append(Decimal(position.shares) * price)
            if weights and nav > 0:
                max_weight = (max(weights) / nav).quantize(
                    Decimal("0.000001"), rounding=ROUND_HALF_UP)
        return DailySnapshot(
            date=day,
            cash=round_money(self.cash),
            positions_value=positions_value,
            nav=nav,
            holdings_count=len([p for p in self.positions.values() if p.shares > 0]),
            max_position_weight=max_weight,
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
