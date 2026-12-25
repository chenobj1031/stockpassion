"""价投 v2 回测引擎（规则卡 v2.0 已批准冻结 corrected 版）。

只做研究回测：不接实盘、不下单、不建三仓。
实现要点（均对应规则卡条款）：
* R2-10~R2-17：全 A 含退市股；T-1 PIT 排除 ST/*ST、退市整理期、金融（当前分类非 PIT）、
  负 PE/PB、上市不足 36 个月/财务不足 3 年、19 只 v2_exclusions；
* R2-20~R2-23：4 条硬门槛；R2-30~R2-38：估值 40/质量 30/红利 30 百分位综合分，
  前 30 中 S>=60，保留排序<=50 且 S>=55，20-30 只，单票 min(1/N,5%)，行业 25%；
* R2-47~R2-49：季末最后交易日 T 调仓，T-1 信号，T 收盘成交，先卖后买，
  佣金/印花税/过户费/滑点/分红及红利税 FIFO/送转/退市；
* R2-51~R2-58：卖出触发与缓冲；退市整理期即时卖出，未卖出按 0 计值；
* 不做价格止损、不做 70% 分位减半、不做盘中交易、不做回撤熔断。
"""

from __future__ import annotations

import calendar as _calendar
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from math import sqrt
from statistics import mean, pstdev
from typing import Any, Mapping

from stockpassion import judgment_gate as JG
from stockpassion.value_v2 import config as C
from stockpassion.value_v2 import rules
from stockpassion.value_v2.data import MarketData, rebalance_dates

D = Decimal
Q2 = D("0.01")
Q4 = D("0.0001")


def _dec(value: Any) -> Decimal:
    if value is None:
        return D("0")
    if isinstance(value, Decimal):
        return value
    return D(str(value))


def _money(value: Decimal) -> Decimal:
    return value.quantize(Q2, rounding=ROUND_HALF_UP)


def _price(value: Decimal) -> Decimal:
    return value.quantize(Q4, rounding=ROUND_HALF_UP)


def add_months(day: date, months: int) -> date:
    total = day.year * 12 + (day.month - 1) + months
    year, month = divmod(total, 12)
    month += 1
    last = _calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


def min_lot(code: str) -> int:
    body = code.split(".")[0]
    return 200 if body.startswith(("688", "689")) else 100


def round_buy_shares(code: str, shares: int) -> int:
    if shares <= 0:
        return 0
    rounded = (int(shares) // 100) * 100
    return rounded if rounded >= min_lot(code) else 0


def held_months(buy_date: str | date, signal_day: str | date) -> int:
    b = rules.parse_day(buy_date)
    s = rules.parse_day(signal_day)
    if b is None or s is None or s < b:
        return 0
    n = (s.year - b.year) * 12 + (s.month - b.month)
    if add_months(b, n) > s:
        n -= 1
    return max(0, n)


@dataclass
class Lot:
    buy_date: str
    shares: int
    dividend_per_share: float = 0.0


@dataclass
class Position:
    code: str
    lots: list[Lot]
    last_price: float
    pending_sell_shares: int | None = None
    pending_sell_reason: str | None = None
    pending_since: str | None = None

    @property
    def shares(self) -> int:
        return sum(lot.shares for lot in self.lots)

    @property
    def earliest_buy_date(self) -> str:
        return min(lot.buy_date for lot in self.lots if lot.shares > 0)


@dataclass
class V2BacktestResult:
    daily: list[dict[str, Any]]
    trades: list[dict[str, Any]]
    events: list[dict[str, Any]]
    rebalance_stats: list[dict[str, Any]]
    pnl_ledger: dict[str, float]
    metrics: dict[str, Any]
    data: MarketData
    config: dict[str, Any] = field(default_factory=dict)


class V2BacktestEngine:
    def __init__(self, data: MarketData, rolling_segments: list[dict[str, str]] | None = None):
        self.data = data
        self.rolling_segments = rolling_segments
        self.cash = _dec(C.INITIAL_CASH)
        self.positions: dict[str, Position] = {}
        self.trades: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.rebalance_stats: list[dict[str, Any]] = []
        self.daily: list[dict[str, Any]] = []
        self.pnl_ledger: dict[str, Decimal] = defaultdict(lambda: D("0"))
        self.last_close: dict[str, float] = {}
        self.calendar = [d for d in data.calendar if C.WINDOW_START <= d <= C.WINDOW_END]
        self.cal_index = {d: i for i, d in enumerate(self.calendar)}
        self.rebalance_set = set(rebalance_dates(self.calendar))

    # ---------- 行情/交易状态 ----------

    def _bar(self, code: str, day: str) -> tuple[float | None, float | None, int | None] | None:
        return self.data.raw.get(code, {}).get(day)

    def _price_on(self, code: str, day: str) -> float | None:
        bar = self._bar(code, day)
        if bar is not None and bar[1] is not None:
            return float(bar[1])
        return None

    def _is_st(self, code: str, day: str) -> bool:
        return rules.is_st_on(self.data.risk.get(code, []), day)

    def _limit_rate(self, code: str, day: str) -> Decimal:
        info = self.data.stocks.get(code)
        board = info.board if info else ""
        if board in ("创业板", "科创板"):
            return D("0.20")
        return D("0.05") if self._is_st(code, day) else D("0.10")

    def _limit_prices(self, code: str, day: str, prev_close: float | None) -> tuple[Decimal | None, Decimal | None]:
        if prev_close is None or prev_close <= 0:
            return None, None
        rate = self._limit_rate(code, day)
        base = _dec(prev_close)
        up = (base * (D("1") + rate)).quantize(Q2, rounding=ROUND_HALF_UP)
        down = (base * (D("1") - rate)).quantize(Q2, rounding=ROUND_HALF_UP)
        return up, down

    def _tradable(self, code: str, day: str, prev_close: float | None, side: str) -> tuple[bool, str]:
        bar = self._bar(code, day)
        if bar is None:
            return False, "停牌/无行情"
        open_p, close_p, volume = bar
        if volume is None or int(volume) <= 0:
            return False, "停牌/无成交量"
        if close_p is None or float(close_p) <= 0:
            return False, "价格异常"
        open_val = float(open_p) if open_p is not None else float(close_p)
        up, down = self._limit_prices(code, day, prev_close)
        if side == "buy" and up is not None and _dec(open_val) >= up - D("0.001"):
            return False, "一字涨停（开盘价=涨停价）"
        if side == "sell" and down is not None and _dec(open_val) <= down + D("0.001"):
            return False, "一字跌停（开盘价=跌停价）"
        return True, ""

    def _fees(self, amount: Decimal, side: str, day: str) -> tuple[Decimal, Decimal, Decimal]:
        if amount <= 0:
            return D("0"), D("0"), D("0")
        commission = max(_money(amount * _dec(C.COMMISSION_RATE)), _dec(C.COMMISSION_MIN))
        transfer_rate = (C.TRANSFER_FEE_RATE_AFTER if day >= C.TRANSFER_FEE_CHANGE_DATE
                         else C.TRANSFER_FEE_RATE_BEFORE)
        transfer = _money(amount * _dec(transfer_rate))
        stamp = D("0")
        if side == "sell":
            stamp_rate = (C.STAMP_DUTY_RATE_AFTER if day >= C.STAMP_DUTY_CHANGE_DATE
                          else C.STAMP_DUTY_RATE_BEFORE)
            stamp = _money(amount * _dec(stamp_rate))
        return commission, transfer, stamp

    def _exec_price(self, close: float, side: str) -> Decimal:
        base = _dec(close)
        if side == "buy":
            return _price(base * (D("1") + _dec(C.SLIPPAGE)))
        return _price(base * (D("1") - _dec(C.SLIPPAGE)))

    @staticmethod
    def _dividend_tax_rate(buy_date: str, sell_date: str) -> float:
        b = rules.parse_day(buy_date)
        s = rules.parse_day(sell_date)
        if b is None or s is None:
            return 0.0
        if s <= add_months(b, 1):
            return 0.20
        if s <= add_months(b, 12):
            return 0.10
        return 0.0

    # ---------- 交易执行 ----------

    def _schedule_pending(self, pos: Position, shares: int | None, reason: str, day: str) -> None:
        if pos.pending_sell_reason is None:
            pos.pending_sell_reason = reason
            pos.pending_sell_shares = shares
            pos.pending_since = day
            return
        # 全额卖出优先于部分减仓
        if shares is None or pos.pending_sell_shares is not None:
            pos.pending_sell_reason = reason
            pos.pending_sell_shares = shares
            pos.pending_since = day

    def _try_sell(self, code: str, shares: int | None, day: str,
                  prev_close: float | None, reason: str) -> tuple[int, str]:
        pos = self.positions.get(code)
        if pos is None or pos.shares <= 0:
            return 0, "无持仓"
        requested = pos.shares if shares is None else min(pos.shares, shares)
        if requested <= 0:
            return 0, "卖出数量为 0"
        ok, why = self._tradable(code, day, prev_close, "sell")
        if not ok:
            return 0, why
        bar = self._bar(code, day)
        assert bar is not None and bar[1] is not None
        close = float(bar[1])
        price = self._exec_price(close, "sell")
        amount = _money(price * D(requested))
        commission, transfer, stamp = self._fees(amount, "sell", day)
        # FIFO 批次：红利税按先进先出在卖出时补扣（R2-49）
        remaining = requested
        dividend_tax = D("0")
        new_lots: list[Lot] = []
        for lot in pos.lots:
            if lot.shares <= 0:
                continue
            take = min(lot.shares, remaining) if remaining > 0 else 0
            if take > 0:
                rate = self._dividend_tax_rate(lot.buy_date, day)
                if rate > 0 and lot.dividend_per_share > 0:
                    dividend_tax += _money(D(take) * _dec(lot.dividend_per_share) * _dec(rate))
                remaining -= take
                left = lot.shares - take
                if left > 0:
                    new_lots.append(Lot(lot.buy_date, left, lot.dividend_per_share))
            else:
                new_lots.append(lot)
        pos.lots = new_lots
        fees = commission + transfer + stamp
        self.cash = _money(self.cash + amount - fees - dividend_tax)
        self.pnl_ledger[code] += amount - fees - dividend_tax
        pos.last_price = close
        self.trades.append({
            "date": day, "code": code, "side": "sell", "shares": requested,
            "close": close, "price": float(price), "amount": float(amount),
            "commission": float(commission), "transfer": float(transfer),
            "stamp": float(stamp), "dividend_tax": float(dividend_tax),
            "fees": float(fees), "total_cost": float(fees + dividend_tax),
            "reason": reason,
        })
        if pos.shares <= 0:
            self.positions.pop(code, None)
        return requested, ""

    def _execute_or_schedule_sell(self, code: str, shares: int | None, day: str,
                                  prev_close: float | None, reason: str) -> int:
        pos = self.positions.get(code)
        if pos is None:
            return 0
        filled, why = self._try_sell(code, shares, day, prev_close, reason)
        if filled > 0:
            if code in self.positions:
                pos = self.positions[code]
                if pos.pending_sell_reason == reason:
                    pos.pending_sell_reason = None
                    pos.pending_sell_shares = None
                    pos.pending_since = None
            return filled
        if why not in ("无持仓", "卖出数量为 0"):
            self._schedule_pending(pos, shares, reason, day)
            self.events.append({
                "date": day, "code": code, "type": "sell_blocked",
                "reason": reason, "detail": why,
            })
        return 0

    def _try_buy(self, code: str, shares: int, day: str, prev_close: float | None,
                 reason: str) -> int:
        shares = round_buy_shares(code, shares)
        if shares <= 0:
            return 0
        ok, why = self._tradable(code, day, prev_close, "buy")
        if not ok:
            self.events.append({
                "date": day, "code": code, "type": "buy_blocked",
                "reason": reason, "detail": why,
            })
            return 0
        bar = self._bar(code, day)
        assert bar is not None and bar[1] is not None
        close = float(bar[1])
        price = self._exec_price(close, "buy")
        lot_min = min_lot(code)
        while shares >= lot_min:
            amount = _money(price * D(shares))
            commission, transfer, _ = self._fees(amount, "buy", day)
            if amount + commission + transfer <= self.cash:
                break
            shares -= 100
        if shares < lot_min:
            self.events.append({
                "date": day, "code": code, "type": "buy_skipped_cash",
                "reason": reason, "detail": f"现金不足（cash={float(self.cash):.2f}）",
            })
            return 0
        amount = _money(price * D(shares))
        commission, transfer, _ = self._fees(amount, "buy", day)
        fees = commission + transfer
        self.cash = _money(self.cash - amount - fees)
        self.pnl_ledger[code] -= amount + fees
        pos = self.positions.get(code)
        if pos is None:
            pos = Position(code=code, lots=[Lot(day, shares, 0.0)], last_price=close)
            self.positions[code] = pos
        else:
            pos.lots.append(Lot(day, shares, 0.0))
            pos.last_price = close
        self.trades.append({
            "date": day, "code": code, "side": "buy", "shares": shares,
            "close": close, "price": float(price), "amount": float(amount),
            "commission": float(commission), "transfer": float(transfer),
            "stamp": 0.0, "dividend_tax": 0.0, "fees": float(fees),
            "total_cost": float(fees), "reason": reason,
        })
        return shares

    # ---------- 公司行为/退市 ----------

    def _apply_actions(self, day: str) -> None:
        for code, action in self.data.actions_by_ex_date.get(day, []):
            pos = self.positions.get(code)
            if pos is None or pos.shares <= 0:
                continue
            atype = action.get("action_type")
            if atype == "cash_dividend":
                amount = rules.num(action.get("cash_per_share"))
                if amount is not None and amount > 0:
                    cash_add = _money(D(pos.shares) * _dec(amount))
                    self.cash = _money(self.cash + cash_add)
                    self.pnl_ledger[code] += cash_add
                    for lot in pos.lots:
                        lot.dividend_per_share += amount
                    self.events.append({
                        "date": day, "code": code, "type": "cash_dividend",
                        "shares": pos.shares, "per_share": amount, "cash": float(cash_add),
                    })
            elif atype in ("bonus_share", "transfer_share"):
                # 陆核口径：5 条重整计划资本公积金转增股本按“不调股数”处理
                desc = str(action.get("description") or "")
                if "重整计划" in desc:
                    self.events.append({
                        "date": day, "code": code, "type": "restructure_transfer_skipped",
                        "description": desc,
                    })
                    continue
                ratio = rules.num(action.get("share_ratio"))
                if ratio is not None and ratio > 0:
                    added = int(D(pos.shares) * _dec(ratio))
                    if added > 0:
                        pos.lots.append(Lot(pos.earliest_buy_date, added, 0.0))
                        self.events.append({
                            "date": day, "code": code, "type": f"{atype}_shares",
                            "ratio": ratio, "added_shares": added, "shares": pos.shares,
                        })
            elif atype == "rights_issue":
                ratio = rules.num(action.get("rights_ratio"))
                price = rules.num(action.get("rights_price"))
                if ratio is not None and ratio > 0 and price is not None and price > 0:
                    added = int(D(pos.shares) * _dec(ratio))
                    cost = _money(D(added) * _dec(price))
                    if added > 0 and cost <= self.cash:
                        self.cash = _money(self.cash - cost)
                        self.pnl_ledger[code] -= cost
                        pos.lots.append(Lot(day, added, 0.0))
                        self.events.append({
                            "date": day, "code": code, "type": "rights_issue",
                            "ratio": ratio, "price": price, "added_shares": added,
                            "cost": float(cost),
                        })

    def _check_held_events(self, day: str, prev_close_map: dict[str, float]) -> None:
        for code, pos in list(self.positions.items()):
            if pos.shares <= 0:
                continue
            info = self.data.stocks.get(code)
            if info is None:
                continue
            # R2-55 退市整理期：公告日 T+1 生效，首个可成交交易日收盘全额卖出
            cons = self.data.consolidation.get(code)
            if rules.in_consolidation_on(
                    {"effective_date": cons.effective_date if cons else None,
                     "delist_date": info.delist_date}, day):
                if not (pos.pending_sell_reason == "R2-55" and pos.pending_sell_shares is None):
                    self._execute_or_schedule_sell(
                        code, None, day, prev_close_map.get(code), "R2-55")
                # 若已卖出则 position 已移除
                if code not in self.positions:
                    continue
            # 退市日仍持仓：按 0 计值（R2-55）
            if info.delist_date and day >= info.delist_date and code in self.positions:
                pos = self.positions[code]
                loss = float(D(pos.shares) * _dec(pos.last_price))
                self.events.append({
                    "date": day, "code": code, "type": "delist_writeoff",
                    "shares": pos.shares, "last_price": pos.last_price, "loss": loss,
                    "delist_date": info.delist_date,
                })
                self.positions.pop(code, None)

    def _process_pending_sells(self, day: str, prev_close_map: dict[str, float]) -> None:
        for code, pos in list(self.positions.items()):
            if pos.pending_sell_reason is None:
                continue
            if pos.pending_since == day:
                continue
            reason = pos.pending_sell_reason
            shares = pos.pending_sell_shares
            filled, why = self._try_sell(code, shares, day, prev_close_map.get(code), reason)
            if filled > 0:
                if code in self.positions:
                    pos = self.positions[code]
                    if pos.pending_sell_reason == reason:
                        pos.pending_sell_reason = None
                        pos.pending_sell_shares = None
                        pos.pending_since = None
            elif why not in ("无持仓", "卖出数量为 0"):
                self.events.append({
                    "date": day, "code": code, "type": "sell_blocked",
                    "reason": reason, "detail": why,
                })

    # ---------- 估值/评估 ----------

    def _equity(self) -> Decimal:
        value = self.cash
        for pos in self.positions.values():
            value += D(pos.shares) * _dec(pos.last_price)
        return _money(value)

    def _stock_value(self) -> Decimal:
        value = D("0")
        for pos in self.positions.values():
            value += D(pos.shares) * _dec(pos.last_price)
        return _money(value)

    def _blocked_eval(self, gate: JG.JudgmentGate) -> dict[str, Any]:
        return {
            "evals": {}, "n_pool": 0, "hard_pass": 0, "ranked": [],
            "entry_candidates": [], "excluded": Counter(),
            "threshold_fail": {"G1": 0, "G2": 0, "G3": 0, "G4": 0},
            "score_ge_60": 0, "judgment_gate": gate.to_dict(),
            "stock_gates": [],
        }

    def _evaluate_all(self, signal_day: str) -> dict[str, Any]:
        # 闸门 1：落在估值字段起始日之前 -> 不能判，不评分、不产目标
        day_gate = JG.check_field_start("valuation", signal_day, scope="v2_signal")
        if day_gate.cannot_judge:
            return self._blocked_eval(day_gate)
        # 闸门 2：信号日主指标（估值）缺失 -> 不能判，不得用空池默认值冒充结论
        valuation_rows = self.data.valuation.get(signal_day, {})
        if self.data.stocks and (signal_day not in self.data.valuation or not valuation_rows):
            day_gate = JG.gate_primary_missing(
                f"主指标缺失：信号日 {signal_day} 估值数据查不到（无估值行）",
                scope="v2_signal", field="valuation", signal_date=signal_day)
            return self._blocked_eval(day_gate)
        pool_items: list[dict[str, Any]] = []
        excluded: Counter = Counter()
        evals: dict[str, dict[str, Any]] = {}
        stock_gates: list[dict[str, Any]] = []
        for code in sorted(self.data.stocks):
            info = self.data.stocks[code]
            fund = rules.build_fundamentals(
                self.data.reports.get(code, []), self.data.actions.get(code, []),
                signal_day, action_status=info.action_status)
            val_row = valuation_rows.get(code)
            close = rules.num(val_row.get("close_price")) if val_row else None
            total_shares = rules.num(val_row.get("total_shares")) if val_row else None
            fund = rules.attach_dividend_yield(fund, close, total_shares)
            elig = rules.check_eligibility(
                code=code,
                stock={
                    "status": info.status, "list_date": info.list_date,
                    "delist_date": info.delist_date, "is_financial": info.is_financial,
                    "board": info.board,
                },
                signal_day=signal_day, valuation_row=val_row, fund=fund,
                risk_intervals=self.data.risk.get(code, []),
                consolidation_event=(
                    {"effective_date": self.data.consolidation[code].effective_date,
                     "delist_date": self.data.consolidation[code].delist_date}
                    if code in self.data.consolidation else None),
                exclusions=self.data.exclusions,
            )
            ev: dict[str, Any] = {
                "code": code, "info": info, "fund": fund, "eligible": elig["eligible"],
                "eligibility_reason": elig.get("reason"), "metrics": elig if elig["eligible"] else None,
                "hard": {"G1": False, "G2": False, "G3": False, "G4": False, "hard_pass": False},
                "score": None, "rank": None, "scores": None,
                "judgment_gate": elig.get("judgment_gate"),
            }
            if elig.get("judgment_gate"):
                stock_gates.append({
                    **elig["judgment_gate"], "code": code,
                    "name": info.name,
                })
            if elig["eligible"]:
                metrics = elig
                hard = rules.hard_thresholds(fund, metrics)
                ev["hard"] = hard
                ev["pe_ttm"] = metrics["pe_ttm"]
                ev["pb"] = metrics["pb"]
                pool_items.append({
                    "code": code,
                    "ep": metrics["ep"], "bp": metrics["bp"],
                    "roe_ttm": fund.get("roe_ttm"),
                    "cash_conversion": fund.get("cash_conversion"),
                    "cum_profit": fund.get("cum_profit"),
                    "debt_ratio": fund.get("debt_ratio"),
                    "div_yield": fund.get("div_yield"),
                    "div_years": fund.get("div_years"),
                    "sustainability_score": fund.get("sustainability_score"),
                    "list_date": info.list_date,
                    "fund": fund, "metrics": metrics, "hard": hard,
                })
            else:
                excluded[elig.get("reason") or "其他"] += 1
            evals[code] = ev
        scored = rules.score_pool(pool_items)
        for item in scored:
            ev = evals[item["code"]]
            ev["score"] = item["score"]
            ev["scores"] = item["scores"]
            ev["hard"] = item["hard"]
        hard_pass_scored = [it for it in scored if it["hard"]["hard_pass"]]
        ranked = rules.rank_candidates(hard_pass_scored)
        for item in ranked:
            evals[item["code"]]["rank"] = item["rank"]
        threshold_fail = {
            g: sum(1 for it in scored if not it["hard"][g]) for g in ("G1", "G2", "G3", "G4")
        }
        entry_candidates = [it for it in ranked[:C.BUY_TOP_N]
                            if it["score"] >= C.ENTRY_SCORE_MIN]
        return {
            "evals": evals, "n_pool": len(pool_items),
            "hard_pass": len(hard_pass_scored), "ranked": ranked,
            "entry_candidates": entry_candidates,
            "excluded": excluded, "threshold_fail": threshold_fail,
            "score_ge_60": sum(1 for it in ranked if it["score"] >= C.ENTRY_SCORE_MIN),
            "judgment_gate": JG.ok(scope="v2_signal").to_dict(),
            "stock_gates": stock_gates,
        }

    # ---------- 调仓 ----------

    @staticmethod
    def _select_with_industry(candidates: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], float]:
        """R2-41/R2-43：按排名贪心选入，行业 25% 上限；若只数减少则以实际只数重算 w。"""
        if not candidates:
            return [], 0.0
        target_n = min(len(candidates), C.MAX_HOLDINGS)
        selected: list[dict[str, Any]] = []
        weight = 0.0
        while True:
            weight = min(1.0 / target_n, C.SINGLE_WEIGHT_CAP) if target_n > 0 else 0.0
            selected = []
            industry_weight: dict[str, float] = defaultdict(float)
            for item in candidates:
                if len(selected) >= target_n:
                    break
                ind = item.get("industry") or "未分类"
                if industry_weight[ind] + weight > C.INDUSTRY_WEIGHT_CAP + 1e-12:
                    continue
                selected.append(item)
                industry_weight[ind] += weight
            n = len(selected)
            if n == target_n or n == 0:
                break
            target_n = n
        weight = min(1.0 / len(selected), C.SINGLE_WEIGHT_CAP) if selected else 0.0
        return selected, weight

    def _rebalance(self, trade_day: str, signal_day: str,
                   prev_close_map: dict[str, float]) -> None:
        # 清掉上一轮未成交的再平衡减仓单（本轮重算）；全额卖出单保留
        for pos in self.positions.values():
            if pos.pending_sell_reason == "rebalance_trim":
                pos.pending_sell_reason = None
                pos.pending_sell_shares = None
                pos.pending_since = None
        pending_full = {
            code for code, pos in self.positions.items()
            if pos.pending_sell_reason is not None and pos.pending_sell_shares is None
        }
        result = self._evaluate_all(signal_day)
        day_gate = result.get("judgment_gate") or {}
        if day_gate.get("status") == JG.STATUS_CANNOT_JUDGE:
            self.events.append({
                "date": trade_day, "signal_date": signal_day,
                "type": "cannot_judge", "status": "cannot_judge",
                "reason_code": day_gate.get("reason_code"),
                "reason": day_gate.get("reason"),
                "judgment_gate": day_gate,
                "detail": (f"{day_gate.get('reason_label')}：{day_gate.get('reason')}；"
                           "不评目标、不产出数量、不交易"),
            })
            equity_after = self._equity()
            stock_value = self._stock_value()
            self.rebalance_stats.append({
                "trade_date": trade_day, "signal_date": signal_day,
                "status": "cannot_judge", "judgment_gate": day_gate,
                "n_pool": 0, "hard_pass": 0, "score_ge_60": 0,
                "entry_candidates": 0, "retained": 0, "new_candidates": 0,
                "selected": 0, "selected_codes": [], "target_weight": None,
                "target_total_weight": None, "actual_holdings": len(self.positions),
                "actual_stock_weight": float(stock_value / equity_after) if equity_after > 0 else 0.0,
                "cash_weight": float(self.cash / equity_after) if equity_after > 0 else 0.0,
                "industry_weights": {}, "turnover": 0.0, "costs": 0.0,
                "utilization_insufficient": False, "threshold_fail": {},
                "excluded_top": [], "sell_plan": {},
                "blocked": {"cannot_judge": day_gate.get("reason_code")},
            })
            return
        for sg in result.get("stock_gates") or []:
            self.events.append({
                "date": trade_day, "signal_date": signal_day,
                "type": "cannot_judge", "status": "cannot_judge",
                "code": sg.get("code"), "name": sg.get("name"),
                "reason_code": sg.get("reason_code"),
                "reason": sg.get("reason"),
                "judgment_gate": sg,
                "detail": (f"{sg.get('reason_label')}：{sg.get('reason')}；"
                           "该标的不入选、不产出数量"),
            })
        evals = result["evals"]
        ranked_by_code = {it["code"]: it for it in result["ranked"]}

        # 1) 持仓卖出判定
        sell_plan: dict[str, str] = {}
        retained_candidates: list[dict[str, Any]] = []
        held_codes = set(self.positions)
        for code, pos in list(self.positions.items()):
            ev = evals.get(code)
            fund = ev["fund"] if ev else {}
            metrics = ev.get("metrics") if ev else None
            eligible = bool(ev and ev["eligible"])
            hard_pass = bool(ev and ev["hard"]["hard_pass"])
            rank = ev.get("rank") if ev else None
            score = ev.get("score") if ev else None
            pe = metrics.get("pe_ttm") if metrics else None
            pb = metrics.get("pb") if metrics else None
            div_yield = fund.get("div_yield") if fund else None
            st_flag = self._is_st(code, signal_day)
            logic_events: list[str] = []
            for le in self.data.logic_events.get(code, []):
                eff = le.get("effective_date") or le.get("announcement_date")
                if eff is not None and eff <= signal_day:
                    logic_events.append(str(le.get("type") or "R2-53"))
            cons = self.data.consolidation.get(code)
            if cons and rules.in_consolidation_on(
                    {"effective_date": cons.effective_date, "delist_date": cons.delist_date},
                    signal_day):
                logic_events.append("R2-55_consolidation")
            if code in pending_full:
                sell_plan[code] = pos.pending_sell_reason or "R2-52"
                continue
            triggers = rules.evaluate_sell_triggers(
                fund=fund, pe=pe, pb=pb, div_yield=div_yield, rank=rank, score=score,
                eligible=eligible, hard_pass=hard_pass,
                held_months=held_months(pos.earliest_buy_date, signal_day),
                st_flag=st_flag, logic_event_types=logic_events,
            )
            if triggers["sell"]:
                sell_plan[code] = triggers["reasons"][0]
                continue
            if code in ranked_by_code:
                item = dict(ranked_by_code[code])
                item["industry"] = ev["info"].industry or "未分类"
                item["retained"] = True
                retained_candidates.append(item)
            else:
                sell_plan[code] = "R2-52_threshold"

        # 2) 新买入候选（前 30 中 S>=60；排除当前持仓与 19 只排除）
        new_candidates: list[dict[str, Any]] = []
        for item in result["entry_candidates"]:
            code = item["code"]
            if code in held_codes:
                continue
            ev = evals[code]
            row = dict(item)
            row["industry"] = ev["info"].industry or "未分类"
            row["retained"] = False
            new_candidates.append(row)

        # 3) 保留 + 新买合并，按排名取前 30
        combined = sorted(retained_candidates + new_candidates,
                          key=lambda it: (it["rank"], it["code"]))
        cap30 = combined[:C.MAX_HOLDINGS]
        cap30_codes = {it["code"] for it in cap30}
        for it in retained_candidates:
            if it["code"] not in cap30_codes and it["code"] not in sell_plan:
                sell_plan[it["code"]] = "R2-37_cap30"
        selected, weight = self._select_with_industry(cap30)
        selected_codes = {it["code"] for it in selected}
        for it in cap30:
            if it["code"] not in selected_codes and it["code"] not in sell_plan:
                sell_plan[it["code"]] = "R2-43_industry_cap"
        # 持仓但不在最终目标：卖出
        for code in held_codes:
            if code not in selected_codes and code not in sell_plan:
                sell_plan[code] = "R2-37_not_retained"

        # 4) T 日收盘先卖后买
        equity_pre = self._equity()
        for code, reason in sell_plan.items():
            self._execute_or_schedule_sell(code, None, trade_day, prev_close_map.get(code), reason)
        # 保留持仓向目标权重重置（超配减仓；R2-42 下一调仓日重置）
        for it in selected:
            code = it["code"]
            pos = self.positions.get(code)
            if pos is None or pos.shares <= 0:
                continue
            bar = self._bar(code, trade_day)
            if bar is None or bar[1] is None:
                continue
            close = float(bar[1])
            target_value = equity_pre * _dec(weight)
            current_value = D(pos.shares) * _dec(close)
            excess = current_value - target_value
            if excess <= D("1"):
                continue
            trim = int(excess / _dec(close)) // 100 * 100
            keep_min = min_lot(code)
            trim = min(trim, max(0, pos.shares - keep_min))
            if trim > 0:
                self._execute_or_schedule_sell(
                    code, trim, trade_day, prev_close_map.get(code), "rebalance_trim")
        # 买入
        for it in selected:
            code = it["code"]
            ev = evals[code]
            bar = self._bar(code, trade_day)
            if bar is None or bar[1] is None:
                continue
            close = float(bar[1])
            pos = self.positions.get(code)
            current_shares = pos.shares if pos else 0
            target_value = equity_pre * _dec(weight)
            current_value = D(current_shares) * _dec(close)
            budget = target_value - current_value
            if budget <= D("0"):
                continue
            price = self._exec_price(close, "buy")
            max_shares = int(budget / price)
            max_shares = (max_shares // 100) * 100
            if max_shares <= 0:
                continue
            self._try_buy(code, max_shares, trade_day, prev_close_map.get(code), "rebalance_buy")

        # 5) 调仓统计
        equity_after = self._equity()
        stock_value = self._stock_value()
        holdings = len(self.positions)
        weights = {
            code: (float(D(pos.shares) * _dec(pos.last_price) / equity_after) if equity_after > 0 else 0.0)
            for code, pos in self.positions.items()
        }
        industry_weights: dict[str, float] = defaultdict(float)
        for code, w in weights.items():
            info = self.data.stocks.get(code)
            ind = (info.industry if info else None) or "未分类"
            industry_weights[ind] += w
        buy_amt = sum(t["amount"] for t in self.trades if t["date"] == trade_day and t["side"] == "buy")
        sell_amt = sum(t["amount"] for t in self.trades if t["date"] == trade_day and t["side"] == "sell")
        cost_amt = sum(t["total_cost"] for t in self.trades if t["date"] == trade_day)
        blocked = Counter(e["type"] + ":" + str(e.get("detail") or e.get("reason") or "")
                          for e in self.events if e.get("date") == trade_day
                          and e.get("type") in ("buy_blocked", "sell_blocked", "buy_skipped_cash"))
        self.rebalance_stats.append({
            "trade_date": trade_day, "signal_date": signal_day,
            "n_pool": result["n_pool"], "hard_pass": result["hard_pass"],
            "score_ge_60": result["score_ge_60"],
            "entry_candidates": len(result["entry_candidates"]),
            "retained": len(retained_candidates), "new_candidates": len(new_candidates),
            "selected": len(selected), "target_weight": weight,
            "target_total_weight": weight * len(selected),
            "actual_holdings": holdings,
            "actual_stock_weight": float(stock_value / equity_after) if equity_after > 0 else 0.0,
            "cash_weight": float(self.cash / equity_after) if equity_after > 0 else 0.0,
            "industry_weights": {k: round(v, 6) for k, v in sorted(industry_weights.items())},
            "turnover": float((D(str(buy_amt)) + D(str(sell_amt))) / equity_pre) if equity_pre > 0 else 0.0,
            "costs": cost_amt,
            "utilization_insufficient": len(selected) < 16,
            "threshold_fail": result["threshold_fail"],
            "excluded_top": result["excluded"].most_common(10),
            "sell_plan": sell_plan,
            "blocked": dict(blocked),
            "selected_codes": sorted(selected_codes),
        })

    # ---------- 主循环 ----------

    def run(self) -> V2BacktestResult:
        prev_equity = _dec(C.INITIAL_CASH)
        for idx, day in enumerate(self.calendar):
            prev_close_map = dict(self.last_close)
            self._apply_actions(day)
            for code, bars in self.data.raw.items():
                bar = bars.get(day)
                if bar is not None and bar[1] is not None:
                    self.last_close[code] = float(bar[1])
            for pos in self.positions.values():
                bar = self._bar(pos.code, day)
                if bar is not None and bar[1] is not None:
                    pos.last_price = float(bar[1])
            self._check_held_events(day, prev_close_map)
            self._process_pending_sells(day, prev_close_map)
            if day in self.rebalance_set and idx > 0:
                self._rebalance(day, self.calendar[idx - 1], prev_close_map)
            equity = self._equity()
            stock_value = self._stock_value()
            self.daily.append({
                "date": day, "equity": float(equity), "cash": float(self.cash),
                "stock_value": float(stock_value), "holdings": len(self.positions),
                "benchmark_h00300": self.data.benchmark_h00300.get(day),
                "benchmark_h00922": self.data.benchmark_h00922.get(day),
                "daily_return": float(equity / prev_equity - 1) if prev_equity > 0 else 0.0,
            })
            prev_equity = equity
        self.events.sort(key=lambda e: e.get("date") or "")
        # 期末持仓按最后收盘价计入贡献台账
        ledger = {code: float(v) for code, v in self.pnl_ledger.items()}
        for code, pos in self.positions.items():
            ledger[code] = ledger.get(code, 0.0) + pos.shares * pos.last_price
        metrics = self._compute_metrics(ledger)
        return V2BacktestResult(
            daily=self.daily, trades=self.trades, events=self.events,
            rebalance_stats=self.rebalance_stats, pnl_ledger=ledger,
            metrics=metrics, data=self.data,
            config={
                "initial_cash": C.INITIAL_CASH, "window": [C.WINDOW_START, C.WINDOW_END],
                "rule_card_sha256": C.RULE_CARD_SHA256,
            },
        )

    def _compute_metrics(self, ledger: dict[str, float]) -> dict[str, Any]:
        if not self.daily:
            return {}
        start = self.daily[0]["date"]
        end = self.daily[-1]["date"]
        start_d = rules.parse_day(start)
        end_d = rules.parse_day(end)
        years = (end_d - start_d).days / 365.25 if start_d and end_d else 0.0
        end_equity = self.daily[-1]["equity"]
        total_return = end_equity / C.INITIAL_CASH - 1.0
        annual_return = ((1 + total_return) ** (1 / years) - 1) if years > 0 and 1 + total_return > 0 else -1.0
        peak = C.INITIAL_CASH
        max_dd = 0.0
        for row in self.daily:
            eq = row["equity"]
            if eq > peak:
                peak = eq
            dd = 1.0 - eq / peak if peak > 0 else 0.0
            if dd > max_dd:
                max_dd = dd
        avg_pos = mean([row["stock_value"] / row["equity"] for row in self.daily if row["equity"] > 0])
        daily_returns = [row["daily_return"] for row in self.daily[1:]]
        sharpe = 0.0
        if len(daily_returns) > 1:
            sd = pstdev(daily_returns)
            if sd > 0:
                sharpe = mean(daily_returns) / sd * sqrt(252)
        # 基准
        def bench_stats(bench: dict[str, float]) -> dict[str, Any]:
            vals = [(d, bench[d]) for d in self.calendar if d in bench]
            if not vals:
                return {"total_return": None, "annual_return": None, "max_drawdown": None}
            b0, b1 = vals[0][1], vals[-1][1]
            tr = b1 / b0 - 1.0
            ann = ((1 + tr) ** (1 / years) - 1) if years > 0 and 1 + tr > 0 else -1.0
            peak_b = b0
            dd = 0.0
            for _, b in vals:
                if b > peak_b:
                    peak_b = b
                dd = max(dd, 1.0 - b / peak_b)
            return {"total_return": tr, "annual_return": ann, "max_drawdown": dd}

        b_h00300 = bench_stats(self.data.benchmark_h00300)
        b_h00922 = bench_stats(self.data.benchmark_h00922)
        total_pnl = sum(ledger.values())
        contribution = None
        top3_share = single_share = None
        top_contributors: list[dict[str, Any]] = []
        if total_pnl > 0:
            ranked_contrib = sorted(ledger.items(), key=lambda kv: kv[1], reverse=True)
            contribution = {k: v / total_pnl for k, v in ledger.items()}
            top3_share = sum(v for _, v in ranked_contrib[:3]) / total_pnl
            single_share = ranked_contrib[0][1] / total_pnl if ranked_contrib else 0.0
            top_contributors = [
                {"code": k, "pnl": v, "share": v / total_pnl}
                for k, v in ranked_contrib[:10]
            ]
        # 3 年滚动（默认按每年首个交易日起 36 个自然月；精确日期待陆核开跑前冻结）
        segments = self.rolling_segments if self.rolling_segments is not None else default_rolling_segments(self.calendar)
        rolling = []
        for seg in segments:
            window = [r for r in self.daily if seg["start"] <= r["date"] <= seg["end"]]
            if len(window) < 2:
                continue
            w_start, w_end = window[0]["date"], window[-1]["date"]
            sd, ed = rules.parse_day(w_start), rules.parse_day(w_end)
            w_years = (ed - sd).days / 365.25 if sd and ed else 0.0
            e0, e1 = window[0]["equity"], window[-1]["equity"]
            w_tr = e1 / e0 - 1.0
            w_ann = ((1 + w_tr) ** (1 / w_years) - 1) if w_years > 0 and 1 + w_tr > 0 else -1.0
            # 基准同期
            def bench_window(bench: dict[str, float]) -> tuple[float | None, float | None]:
                bv = [(d, bench[d]) for d in self.calendar if w_start <= d <= w_end and d in bench]
                if len(bv) < 2:
                    return None, None
                tr = bv[-1][1] / bv[0][1] - 1.0
                ann = ((1 + tr) ** (1 / w_years) - 1) if w_years > 0 and 1 + tr > 0 else -1.0
                return tr, ann
            b_tr, b_ann = bench_window(self.data.benchmark_h00300)
            rolling.append({
                "start": w_start, "end": w_end, "n_days": len(window),
                "portfolio_total_return": w_tr, "portfolio_annual_return": w_ann,
                "h00300_total_return": b_tr, "h00300_annual_return": b_ann,
                "excess_annual_pp": ((w_ann - b_ann) * 100.0) if b_ann is not None else None,
            })
        # 机械对照：36% H00922 + 64% 现金
        mechanical = None
        if b_h00922.get("total_return") is not None:
            m_tr = C.MECHANICAL_DIVIDEND_WEIGHT * b_h00922["total_return"]
            m_ann = ((1 + m_tr) ** (1 / years) - 1) if years > 0 and 1 + m_tr > 0 else -1.0
            mechanical = {"total_return": m_tr, "annual_return": m_ann}
        return {
            "start_date": start, "end_date": end, "trading_days": len(self.daily),
            "years": years,
            "total_return": total_return, "annual_return": annual_return,
            "max_drawdown": max_dd, "sharpe": sharpe, "avg_stock_position": avg_pos,
            "benchmark_h00300": b_h00300, "benchmark_h00922": b_h00922,
            "mechanical_36div_64cash": mechanical,
            "top3_contribution": top3_share, "single_contribution": single_share,
            "top_contributors": top_contributors,
            "rolling_3y": rolling,
            "total_pnl": total_pnl,
            "trades": len(self.trades),
            "events": dict(Counter(e["type"] for e in self.events)),
        }


def default_rolling_segments(calendar_days: list[str]) -> list[dict[str, str]]:
    """默认 3 年滚动 3 段：每年首个交易日起，至 36 个自然月前最后一个交易日。

    规则卡 R2-03：精确起止交易日由陆核在开跑前写死并冻结；本函数为默认实现，
    开跑前须由陆核确认/替换。
    """
    yearly_first: dict[int, str] = {}
    for d in calendar_days:
        yearly_first.setdefault(int(d[:4]), d)
    segments: list[dict[str, str]] = []
    for year in sorted(yearly_first):
        start = yearly_first[year]
        start_d = rules.parse_day(start)
        if start_d is None:
            continue
        end_limit = date(year + 3, start_d.month, start_d.day).isoformat()
        candidates = [d for d in calendar_days if d < end_limit]
        if not candidates:
            continue
        end = candidates[-1]
        if end <= start:
            continue
        segments.append({"start": start, "end": end})
    return segments[:3]


def run_v2_backtest(data: MarketData,
                    rolling_segments: list[dict[str, str]] | None = None) -> V2BacktestResult:
    return V2BacktestEngine(data, rolling_segments=rolling_segments).run()
