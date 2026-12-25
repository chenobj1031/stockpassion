"""A 50% 防守腿模拟记账引擎（v0.4 口径，T-1 信号、T 收盘虚拟成交、先卖后买）。

规则来源：docs/a_simulation_50_draft_v1.md v0.4（分支 trae/agent-3013e471a53ba114, commit 05f3dd4）。
- 6 个候选品种，只持最便宜的 4 个；国债正常参与排名；
- 建仓阶梯：最便宜 4 个平均 5 年分位 <=40% 建 20%、<=30% 加 15%、<=20% 加 15%；
  四席等权（初始 A 预算 5,000 万 -> 单席累计 500/875/1250 万）；
- 只在某品种被全部卖出（清仓）后补位，补位时点为下一个月第一个交易日；部分卖出不补位；
  不做定期调仓/再平衡；
- 牛市卖出：+100% 卖一半；卖出后 15 个交易日内破 60 日线加仓 20%；加仓后 30 个交易日内
  跌破 99 日线全卖 / 相对加仓价涨 35% 卖 50%；剩余破 60 日线卖完；未加仓剩余破 60 日线卖完；
- 全部 T-1 收盘出信号、T 收盘虚拟成交；同日先卖后买；交易成本 v0.4 未定义（按 0 记账并披露）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from stockpassion import judgment_gate as JG

from . import config as C
from .trading_calendar import month_first_trading_dates as official_month_first_dates
from .common import (
    D, ZERO, dec, money, units as q_units, parse_day,
    next_month, prev_trading_day, trading_day_index, a_fees,
)
from .data_a import AMarketData, ASSET_SPECS

EPS = 1e-12

STATE_ACTIVE = "ACTIVE"
STATE_WAIT_ADDON = "WAIT_ADDON"
STATE_WAIT_60_NOADDON = "WAIT_60_NOADDON"
STATE_IN_ADDON_WINDOW = "IN_ADDON_WINDOW"
STATE_POST_ADDON_30 = "POST_ADDON_30"


@dataclass
class ASeat:
    asset: str
    units: Decimal = ZERO
    cost_total: Decimal = ZERO
    state: str = STATE_ACTIVE
    sell_half_date: str | None = None
    addon_date: str | None = None
    addon_price: Decimal | None = None
    half_sold_35: bool = False
    first_buy_date: str | None = None
    last_price: Decimal | None = None
    total_bought: Decimal = ZERO
    total_sold: Decimal = ZERO
    realized_pnl: Decimal = ZERO
    buy_count: int = 0
    sell_count: int = 0

    @property
    def avg_cost(self) -> Decimal | None:
        if self.units <= dec("1e-8"):
            return None
        return self.cost_total / self.units


@dataclass
class ALegResult:
    daily: list[dict[str, Any]]
    trades: list[dict[str, Any]]
    events: list[dict[str, Any]]
    monthly_checks: list[dict[str, Any]]
    initial_budget: float
    start_date: str
    end_date: str | None
    final_positions: list[dict[str, Any]]
    counters: dict[str, int]
    data_as_of: str | None = None
    config: dict[str, Any] = field(default_factory=dict)


class ALeg:
    def __init__(self, data: AMarketData, *, start_date: str = C.START_DATE,
                 initial_budget: float = C.A_LEG_BUDGET,
                 initial_build_date: str | None = C.INITIAL_BUILD_DATE):
        self.data = data
        self.start_date = start_date
        self.initial_build_date = initial_build_date
        self._initial_build_done = False
        self.initial_budget = money(initial_budget)
        self.cash = self.initial_budget
        self.full_calendar = list(data.calendar)
        self.cal_idx = trading_day_index(self.full_calendar)
        self.trade_dates = [d for d in self.full_calendar if d >= start_date]
        # 每月首个交易日：2027 年使用官方来源交易日历（trading_calendar_2027.json）；
        # 未覆盖年份仅历史回测使用数据日历，不用于 2027 判定。
        self.month_first = set(official_month_first_dates(self.trade_dates, start_date))
        self.slots: list[ASeat | None] = [None] * C.A_SEAT_COUNT
        self.seats_initialized = False
        self.current_tier = 0
        self.pending_refills: list[dict[str, Any]] = []
        self.trades: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.monthly_checks: list[dict[str, Any]] = []
        self.daily: list[dict[str, Any]] = []
        self.counters: dict[str, int] = {
            "build_events": 0, "staircase_add_events": 0, "refill_events": 0,
            "trigger_100pct_half_sell": 0, "addon_20pct": 0,
            "no_addon_15d_expired": 0, "addon_30d_ma99_full_sell": 0,
            "addon_30d_ma60_full_sell": 0, "addon_30d_35pct_half_sell": 0,
            "addon_30d_expired": 0, "remaining_ma60_full_sell_no_addon": 0,
            "remaining_ma60_full_sell_post_30d": 0, "full_clear_events": 0,
            "same_day_multi_condition": 0, "missing_price_events": 0,
            "initial_build_events": 0, "initial_build_trades": 0,
            "data_incomplete_events": 0,
        }
        self.held_since: dict[str, str] = {}
        self._missing_logged: set[tuple[str, str, str]] = set()
        self._last_gate: dict[str, Any] | None = None

    # ---------- 辅助 ----------
    def _price(self, asset: str, day: str) -> float | None:
        return self.data.levels.get(asset, {}).get(day)

    def _ma(self, which: str, asset: str, day: str) -> float | None:
        table = self.data.ma60 if which == "ma60" else self.data.ma99
        return table.get(asset, {}).get(day)

    def _log_missing(self, day: str, signal_day: str, asset: str, what: str) -> None:
        key = (day, asset, what)
        if key in self._missing_logged:
            return
        self._missing_logged.add(key)
        self.counters["missing_price_events"] += 1
        self.events.append({
            "date": day, "signal_date": signal_day, "type": "data_missing",
            "status": "cannot_judge",
            "reason_code": JG.REASON_PRIMARY_INDICATOR_MISSING,
            "asset": asset, "name": ASSET_SPECS[asset]["name"],
            "detail": f"{what} 查不到，当日不交易/不估算",
        })

    def held_assets(self) -> set[str]:
        return {p.asset for p in self.slots if p is not None and p.units > dec("1e-8")}

    def _position_value(self, day: str) -> Decimal:
        total = ZERO
        for pos in self.slots:
            if pos is None or pos.units <= dec("1e-8"):
                continue
            px = self._price(pos.asset, day)
            if px is not None:
                pos.last_price = dec(px)
            last = pos.last_price if pos.last_price is not None else ZERO
            total += pos.units * last
        return money(total)

    def _a_equity(self, day: str) -> Decimal:
        return money(self.cash + self._position_value(day))

    def _record_trade(self, *, date: str, signal_date: str, asset: str, side: str,
                      amount: Decimal, px: Decimal, units_traded: Decimal,
                      reason: str, commission: Decimal = ZERO, transfer: Decimal = ZERO,
                      stamp: Decimal = ZERO, fees: Decimal = ZERO,
                      net_amount: Decimal | None = None) -> None:
        self.trades.append({
            "date": date, "signal_date": signal_date, "asset": asset,
            "name": ASSET_SPECS[asset]["name"], "side": side,
            "amount": float(money(amount)), "price": float(px), "units": float(units_traded),
            "commission": float(money(commission)), "transfer": float(money(transfer)),
            "stamp": float(money(stamp)), "fees": float(money(fees)),
            "net_amount": float(money(net_amount if net_amount is not None else amount)),
            "reason": reason,
        })

    def _buy(self, date: str, signal_date: str, pos: ASeat, target_amount: Decimal,
             px: Decimal, reason: str) -> Decimal:
        if target_amount <= ZERO or px <= ZERO:
            return ZERO
        notional = min(money(target_amount), self.cash)
        if notional <= ZERO:
            return ZERO
        # 费用计入现金与持仓成本：先解出含佣金后不超过现金的成交金额
        for _ in range(6):
            commission, transfer, stamp = a_fees(notional, "buy")
            fees = commission + transfer + stamp
            total = notional + fees
            if total <= self.cash:
                break
            notional = money(notional - (total - self.cash))
            if notional <= ZERO:
                return ZERO
        commission, transfer, stamp = a_fees(notional, "buy")
        fees = commission + transfer + stamp
        total_cash_out = money(notional + fees)
        if total_cash_out > self.cash or notional <= ZERO:
            return ZERO
        bought_units = q_units(notional / px)
        if bought_units <= dec("1e-8"):
            return ZERO
        pos.units = q_units(pos.units + bought_units)
        pos.cost_total = money(pos.cost_total + notional + fees)
        pos.total_bought = money(pos.total_bought + notional + fees)
        pos.buy_count += 1
        pos.last_price = px
        if pos.first_buy_date is None:
            pos.first_buy_date = date
        self.cash = money(self.cash - total_cash_out)
        self._record_trade(date=date, signal_date=signal_date, asset=pos.asset,
                           side="BUY", amount=notional, px=px,
                           units_traded=bought_units, reason=reason,
                           commission=commission, transfer=transfer, stamp=stamp,
                           fees=fees, net_amount=total_cash_out)
        return total_cash_out

    def _sell(self, date: str, signal_date: str, pos: ASeat, fraction: Decimal,
              px: Decimal, reason: str) -> Decimal:
        if pos.units <= dec("1e-8") or px <= ZERO:
            return ZERO
        frac = max(D("0"), min(D("1"), fraction))
        if frac >= D("1"):
            sold_units = pos.units
            cost_removed = pos.cost_total
        else:
            sold_units = q_units(pos.units * frac)
            cost_removed = money(pos.cost_total * frac)
        if sold_units <= dec("1e-8"):
            return ZERO
        gross = money(sold_units * px)
        commission, transfer, stamp = a_fees(gross, "sell")
        fees = commission + transfer + stamp
        net = money(gross - fees)
        realized = money(net - cost_removed)
        pos.units = q_units(pos.units - sold_units)
        pos.cost_total = money(pos.cost_total - cost_removed)
        if frac >= D("1") or pos.units <= dec("1e-8"):
            pos.units = ZERO
            pos.cost_total = ZERO
        pos.total_sold = money(pos.total_sold + net)
        pos.realized_pnl = money(pos.realized_pnl + realized)
        pos.sell_count += 1
        pos.last_price = px
        self.cash = money(self.cash + net)
        self._record_trade(date=date, signal_date=signal_date, asset=pos.asset,
                           side="SELL", amount=gross, px=px,
                           units_traded=sold_units, reason=reason,
                           commission=commission, transfer=transfer, stamp=stamp,
                           fees=fees, net_amount=net)
        return net

    def _clear_slot(self, idx: int, date: str, signal_date: str, reason: str) -> None:
        pos = self.slots[idx]
        if pos is None:
            return
        asset = pos.asset
        self.counters["full_clear_events"] += 1
        self.events.append({
            "date": date, "signal_date": signal_date, "type": "full_clear",
            "asset": asset, "name": ASSET_SPECS[asset]["name"], "reason": reason,
            "realized_pnl": float(money(pos.realized_pnl)),
            "total_sold": float(money(pos.total_sold)),
        })
        self.slots[idx] = None
        self.held_since.pop(asset, None)
        self.pending_refills.append({
            "cleared_asset": asset, "cleared_date": date,
            "earliest_month": next_month(date[:7]),
            "reason": reason,
        })

    def _elapsed_days(self, since_date: str, day: str) -> int:
        i0 = self.cal_idx.get(since_date)
        i1 = self.cal_idx.get(day)
        if i0 is None or i1 is None:
            return 0
        return i1 - i0

    # ---------- 日度卖出阶梯（T-1 信号，T 收盘成交） ----------
    def _daily_sell_routine(self, trade_day: str, signal_day: str) -> None:
        for idx, pos in enumerate(list(self.slots)):
            if pos is None or pos.units <= dec("1e-8"):
                continue
            asset = pos.asset
            sig_px = self._price(asset, signal_day)
            fill_px = self._price(asset, trade_day)
            if sig_px is None or fill_px is None:
                self._log_missing(trade_day, signal_day, asset,
                                  "信号日/成交日价格" if sig_px is None or fill_px is None else "")
                continue
            px_s = dec(sig_px)
            px_t = dec(fill_px)
            m60 = self._ma("ma60", asset, signal_day)
            m99 = self._ma("ma99", asset, signal_day)
            avg_cost = pos.avg_cost
            if avg_cost is None or avg_cost <= ZERO:
                continue

            if pos.state == STATE_ACTIVE:
                if px_s >= avg_cost * dec(C.A_BULL_SELL_GAIN_MULT):
                    self._sell(trade_day, signal_day, pos, D("0.5"), px_t, "牛市+100%卖一半")
                    pos.state = STATE_WAIT_ADDON
                    pos.sell_half_date = trade_day
                    self.counters["trigger_100pct_half_sell"] += 1
                    self.events.append({
                        "date": trade_day, "signal_date": signal_day,
                        "type": "trigger_100pct_half_sell", "asset": asset,
                        "name": ASSET_SPECS[asset]["name"],
                        "signal_price": float(px_s), "avg_cost": float(avg_cost),
                        "fill_price": float(px_t),
                    })

            elif pos.state == STATE_WAIT_ADDON:
                # 加仓判定依赖 60 日线；缺失即不能判，不得把缺失当作“未跌破”带过去
                if m60 is None:
                    self._log_missing(trade_day, signal_day, asset, "60日均线")
                    continue
                elapsed = self._elapsed_days(pos.sell_half_date or trade_day, trade_day)
                cond60 = px_s < dec(m60)
                if elapsed <= C.A_ADDON_WINDOW_DAYS and cond60:
                    cur_mv = pos.units * px_t
                    want = money(cur_mv * dec(C.A_ADDON_FRACTION))
                    bought = self._buy(trade_day, signal_day, pos, want, px_t,
                                       "卖出后15日内破60日线加仓20%")
                    pos.addon_date = trade_day
                    pos.addon_price = px_t
                    pos.state = STATE_IN_ADDON_WINDOW
                    self.counters["addon_20pct"] += 1
                    self.events.append({
                        "date": trade_day, "signal_date": signal_day, "type": "addon_20pct",
                        "asset": asset, "name": ASSET_SPECS[asset]["name"],
                        "signal_price": float(px_s), "ma60": m60,
                        "fill_price": float(px_t), "bought": float(bought),
                        "days_after_sell_half": elapsed,
                    })
                elif elapsed >= C.A_ADDON_WINDOW_DAYS:
                    pos.state = STATE_WAIT_60_NOADDON
                    self.counters["no_addon_15d_expired"] += 1
                    self.events.append({
                        "date": trade_day, "signal_date": signal_day,
                        "type": "no_addon_15d_expired", "asset": asset,
                        "name": ASSET_SPECS[asset]["name"],
                    })

            elif pos.state == STATE_WAIT_60_NOADDON:
                if m60 is None:
                    self._log_missing(trade_day, signal_day, asset, "60日均线")
                    continue
                if px_s < dec(m60):
                    self._sell(trade_day, signal_day, pos, D("1"), px_t,
                               "剩余仓位破60日线卖完(未加仓)")
                    self.counters["remaining_ma60_full_sell_no_addon"] += 1
                    self._clear_slot(idx, trade_day, signal_day, "未加仓-破60日线卖完")

            elif pos.state == STATE_IN_ADDON_WINDOW:
                elapsed = self._elapsed_days(pos.addon_date or trade_day, trade_day)
                within30 = elapsed <= C.A_POST_ADDON_WINDOW_DAYS
                if within30 and (m60 is None or m99 is None):
                    self._log_missing(trade_day, signal_day, asset, "60日/99日均线")
                    continue
                cond99 = m99 is not None and px_s < dec(m99)
                cond60 = m60 is not None and px_s < dec(m60)
                addon_px = pos.addon_price or px_t
                cond35 = (not pos.half_sold_35) and (
                    px_s >= addon_px * dec(C.A_POST_ADDON_GAIN_MULT))
                conds = sum(1 for c in (cond99, cond60, cond35) if c)
                if within30 and conds > 1:
                    self.counters["same_day_multi_condition"] += 1
                # 同日多条件：全卖（99日线）> 破60卖完 > 涨35%卖50%
                if within30 and cond99:
                    self._sell(trade_day, signal_day, pos, D("1"), px_t,
                               "加仓后30日内跌破99日线全卖")
                    self.counters["addon_30d_ma99_full_sell"] += 1
                    self._clear_slot(idx, trade_day, signal_day, "加仓后30日内跌破99日线全卖")
                elif within30 and cond60:
                    self._sell(trade_day, signal_day, pos, D("1"), px_t,
                               "加仓后30日内破60日线卖完")
                    self.counters["addon_30d_ma60_full_sell"] += 1
                    self._clear_slot(idx, trade_day, signal_day, "加仓后30日内破60日线卖完")
                elif within30 and cond35:
                    self._sell(trade_day, signal_day, pos, D("0.5"), px_t,
                               "加仓后30日内相对加仓价涨35%卖50%")
                    pos.half_sold_35 = True
                    self.counters["addon_30d_35pct_half_sell"] += 1
                    self.events.append({
                        "date": trade_day, "signal_date": signal_day,
                        "type": "sell_35pct_half", "asset": asset,
                        "name": ASSET_SPECS[asset]["name"],
                        "signal_price": float(px_s),
                        "addon_price": float(addon_px),
                        "fill_price": float(px_t), "days_after_addon": elapsed,
                    })
                    if elapsed >= C.A_POST_ADDON_WINDOW_DAYS:
                        pos.state = STATE_POST_ADDON_30
                        self.counters["addon_30d_expired"] += 1
                elif within30 and elapsed >= C.A_POST_ADDON_WINDOW_DAYS:
                    pos.state = STATE_POST_ADDON_30
                    self.counters["addon_30d_expired"] += 1
                    self.events.append({
                        "date": trade_day, "signal_date": signal_day,
                        "type": "addon_30d_expired", "asset": asset,
                        "name": ASSET_SPECS[asset]["name"],
                    })
                elif not within30:
                    pos.state = STATE_POST_ADDON_30

            elif pos.state == STATE_POST_ADDON_30:
                if m60 is None:
                    self._log_missing(trade_day, signal_day, asset, "60日均线")
                    continue
                if px_s < dec(m60):
                    self._sell(trade_day, signal_day, pos, D("1"), px_t,
                               "剩余仓位破60日线卖完(加仓30日后)")
                    self.counters["remaining_ma60_full_sell_post_30d"] += 1
                    self._clear_slot(idx, trade_day, signal_day, "剩余仓位破60日线卖完(加仓30日后)")

    # ---------- 月度：阶梯与补位（T-1 信号，T 收盘成交；先卖后买由主循环保证） ----------
    def _monthly_routine(self, trade_day: str, signal_day: str) -> None:
        snap = self.data.snapshot(signal_day, self.held_assets())
        gate = snap.get("gate") or {}
        can_judge = bool(snap["can_judge"]) and gate.get("status") != JG.STATUS_CANNOT_JUDGE
        rank = snap["rankable"]
        triggered = snap["triggered_tier"] if can_judge else None
        top4 = snap["top4"]
        avg = snap["avg_cheapness"]
        mixed = snap["mixed_basis"]
        # 遇到“不能判”停在这一步：不产出新档位（new_tier=None），不产出数量
        new_tier = max(self.current_tier, triggered) if can_judge and triggered is not None else None
        equity = self._a_equity(trade_day)
        self._last_gate = gate
        check: dict[str, Any] = {
            "trade_date": trade_day, "signal_date": signal_day,
            "can_judge": can_judge, "judgment": snap["judgment"],
            "reason_code": snap.get("reason_code"),
            "reason": snap.get("reason"),
            "gate": gate,
            "missing_primary": snap["missing_primary"],
            "exited_ranking": snap["exited_ranking"],
            "rankable_assets": [x["asset"] for x in rank],
            "top4": [{
                "asset": x["asset"], "name": x["name"],
                "cheapness": round(x["cheapness"], 4),
                "basis": x["basis"], "substitute": x["substitute"],
                "main": x["main"],
            } for x in top4],
            "avg_cheapness": round(avg, 6) if avg is not None else None,
            "mixed_basis": mixed,
            "basis_label": snap["basis_label"],
            "triggered_tier": triggered,
            "new_tier": new_tier,
            "current_tier_unchanged": self.current_tier,
            "a_equity_before": float(money(equity)),
            "actions": [],
        }
        if not can_judge:
            detail = self._missing_detail_text(snap) or snap.get("reason") or snap["judgment"]
            self.counters["data_incomplete_events"] = (
                self.counters.get("data_incomplete_events", 0) + 1)
            self.events.append({
                "date": trade_day, "signal_date": signal_day,
                "type": "data_incomplete", "status": "cannot_judge",
                "judgment": snap["judgment"],
                "reason_code": snap.get("reason_code"),
                "reason": snap.get("reason"),
                "gate": gate,
                "missing_primary": snap["missing_primary"],
                "exited_ranking": snap["exited_ranking"],
                "detail": f"{snap['judgment']}：{detail}；本档不建仓、不补位、不加仓",
            })
            check["actions"].append({
                "type": "blocked_by_rules", "reason": snap["judgment"],
                "reason_code": snap.get("reason_code"), "detail": detail,
            })
            self.monthly_checks.append(check)
            return

        def ref_price(asset: str) -> Decimal | None:
            px = self._price(asset, trade_day)
            if px is None:
                self._log_missing(trade_day, signal_day, asset, "成交日价格")
                return None
            return dec(px)

        if not self.seats_initialized:
            if new_tier > 0 and top4:
                chosen = top4[:min(C.A_SEAT_COUNT, len(top4))]
                for i, item in enumerate(chosen):
                    self.slots[i] = ASeat(asset=item["asset"])
                    self.held_since[item["asset"]] = trade_day
                self.seats_initialized = True
                self.current_tier = new_tier
                self.counters["build_events"] += 1
                target_each = money(equity * dec(C.A_CUM_SEAT_WEIGHT_OF_A_BUDGET[new_tier]))
                for i, item in enumerate(chosen):
                    pos = self.slots[i]
                    assert pos is not None
                    px = ref_price(item["asset"])
                    bought = self._buy(trade_day, signal_day, pos, target_each, px,
                                       f"首次建仓-档位{new_tier}") if px else ZERO
                    check["actions"].append({
                        "type": "build", "asset": item["asset"],
                        "target": float(target_each), "bought": float(money(bought)),
                    })
                self.events.append({
                    "date": trade_day, "signal_date": signal_day,
                    "type": "staircase_build", "tier": new_tier,
                    "avg_cheapness": round(avg, 6) if avg is not None else None,
                    "mixed_basis": mixed,
                    "assets": [x["asset"] for x in chosen],
                    "target_each": float(target_each),
                })
            else:
                self.monthly_checks.append(check)
                return

        refilled_indices: set[int] = set()
        target_each = money(equity * dec(C.A_CUM_SEAT_WEIGHT_OF_A_BUDGET[new_tier]))

        # 1) 仅对已清仓空席补位（下一个月第一个交易日；部分卖出不产生 pending）
        if self.pending_refills:
            held_now = self.held_assets()
            unheld = [x for x in rank if x["asset"] not in held_now]
            kept_pending: list[dict[str, Any]] = []
            for pending in self.pending_refills:
                if pending["earliest_month"] > trade_day[:7]:
                    kept_pending.append(pending)
                    continue
                empty_idx = next((i for i, s in enumerate(self.slots) if s is None), None)
                if empty_idx is None or not unheld:
                    kept_pending.append(pending)
                    check["actions"].append({
                        "type": "refill_skipped", "cleared_asset": pending["cleared_asset"],
                        "reason": "无空席或无可排名未持有品种",
                    })
                    continue
                item = unheld.pop(0)
                px = ref_price(item["asset"])
                if px is None:
                    kept_pending.append(pending)
                    continue
                pos = ASeat(asset=item["asset"])
                self.slots[empty_idx] = pos
                self.held_since[item["asset"]] = trade_day
                bought = self._buy(trade_day, signal_day, pos, target_each, px,
                                   "清仓后补位")
                if bought <= ZERO:
                    self.slots[empty_idx] = None
                    kept_pending.append(pending)
                    check["actions"].append({
                        "type": "refill_skipped", "asset": item["asset"],
                        "reason": "现金不足",
                    })
                    continue
                refilled_indices.add(empty_idx)
                self.counters["refill_events"] += 1
                check["actions"].append({
                    "type": "refill", "asset": item["asset"],
                    "target": float(target_each), "bought": float(money(bought)),
                    "from_cleared": pending["cleared_asset"],
                })
                self.events.append({
                    "date": trade_day, "signal_date": signal_day,
                    "type": "refill", "asset": item["asset"],
                    "name": ASSET_SPECS[item["asset"]]["name"],
                    "target": float(target_each), "bought": float(money(bought)),
                    "from_cleared": pending["cleared_asset"],
                })
            self.pending_refills = kept_pending

        # 2) 阶梯升级：给已有非空席位等额加仓
        if new_tier > self.current_tier:
            inc = (dec(C.A_CUM_SEAT_WEIGHT_OF_A_BUDGET[new_tier])
                   - dec(C.A_CUM_SEAT_WEIGHT_OF_A_BUDGET[self.current_tier]))
            add_each = money(equity * inc)
            for idx, pos in enumerate(self.slots):
                if idx in refilled_indices:
                    continue
                if pos is None or pos.units <= dec("1e-8"):
                    continue
                px = ref_price(pos.asset)
                bought = self._buy(trade_day, signal_day, pos, add_each, px,
                                   f"阶梯加仓-档位{new_tier}") if px else ZERO
                self.counters["staircase_add_events"] += 1
                check["actions"].append({
                    "type": "staircase_add", "asset": pos.asset,
                    "target": float(add_each), "bought": float(money(bought)),
                })
            self.events.append({
                "date": trade_day, "signal_date": signal_day,
                "type": "staircase_add", "from_tier": self.current_tier,
                "to_tier": new_tier, "add_each": float(add_each),
                "assets": [p.asset for p in self.slots
                           if p is not None and p.units > dec("1e-8")],
            })
            self.current_tier = new_tier

        self.monthly_checks.append(check)

    # ---------- 一次性初始化建仓（2026-12-24 使用者拍板例外） ----------
    def _missing_detail_text(self, snap: dict[str, Any]) -> str:
        bits = []
        for m in snap.get("missing_primary") or []:
            bits.append(
                f"{m['name']}缺{m['missing_indicator']}（{m['missing_date']}）"
                f"退出排名；{m.get('note', '')}"
            )
        exited = snap.get("exited_ranking") or []
        if exited:
            bits.append(f"退出排名品种：{'、'.join(exited)}")
        return "；".join(bits)

    def _initial_build_routine(self, trade_day: str, signal_day: str) -> None:
        """初始化建仓日事件：用 T-1 信号按 A 分位阶梯，够档才建；数据不全不能判时 0 建仓。"""
        snap = self.data.snapshot(signal_day, self.held_assets())
        gate = snap.get("gate") or {}
        can_judge = bool(snap["can_judge"]) and gate.get("status") != JG.STATUS_CANNOT_JUDGE
        rank = snap["rankable"]
        top4 = snap["top4"]
        avg = snap["avg_cheapness"]
        mixed = snap["mixed_basis"]
        triggered = snap["triggered_tier"] if can_judge else None
        equity = self._a_equity(trade_day)
        self._last_gate = gate
        self.counters["initial_build_events"] += 1
        base = {
            "date": trade_day, "signal_date": signal_day, "type": "initial_build",
            "can_judge": can_judge, "judgment": snap["judgment"],
            "reason_code": snap.get("reason_code"),
            "reason": snap.get("reason"),
            "gate": gate,
            "missing_primary": snap["missing_primary"],
            "exited_ranking": snap["exited_ranking"],
            "avg_cheapness": round(avg, 6) if avg is not None else None,
            "mixed_basis": mixed,
            "triggered_tier": triggered,
            "a_equity_before": float(money(equity)),
        }
        if not can_judge:
            detail = self._missing_detail_text(snap) or snap.get("reason") or snap["judgment"]
            self.counters["data_incomplete_events"] = (
                self.counters.get("data_incomplete_events", 0) + 1)
            self.events.append({
                **base, "status": "cannot_judge",
                "detail": f"{snap['judgment']}：{detail}；本档不建仓",
                "assets": [], "target_each": None, "actions": [],
            })
            return
        if avg is None:
            self.events.append({**base, "status": "blocked_by_rules",
                                "detail": "可排名品种查不到/无可用信号，不建仓", "actions": []})
            return
        if triggered == 0:
            self.events.append({**base, "status": "no_signal",
                                "detail": "最便宜 4 个平均分位 >40%，未达档位，0 建仓",
                                "assets": [], "target_each": 0.0, "actions": []})
            return
        chosen = top4[:min(C.A_SEAT_COUNT, len(top4))]
        if not chosen:
            self.events.append({**base, "status": "blocked_by_rules",
                                "detail": "无可建品种，0 建仓", "actions": []})
            return
        for i, item in enumerate(chosen):
            self.slots[i] = ASeat(asset=item["asset"])
            self.held_since[item["asset"]] = trade_day
        self.seats_initialized = True
        self.current_tier = triggered
        target_each = money(equity * dec(C.A_CUM_SEAT_WEIGHT_OF_A_BUDGET[triggered]))
        actions: list[dict[str, Any]] = []
        for i, item in enumerate(chosen):
            pos = self.slots[i]
            assert pos is not None
            px = self._price(item["asset"], trade_day)
            if px is None:
                self._log_missing(trade_day, signal_day, item["asset"], "初始化建仓成交日价格")
                bought = ZERO
            else:
                bought = self._buy(trade_day, signal_day, pos, target_each, dec(px),
                                   f"初始化建仓-档位{triggered}")
            if bought > ZERO:
                self.counters["initial_build_trades"] += 1
            actions.append({
                "type": "initial_build", "asset": item["asset"], "seat": i,
                "target": float(target_each), "bought": float(money(bought)),
            })
        self.counters["build_events"] += 1
        self.events.append({
            **base,
            "status": "built",
            "assets": [x["asset"] for x in chosen],
            "target_each": float(target_each),
            "actions": actions,
            "detail": "2026-12-24 一次性初始化建仓（使用者拍板一次性例外，不改变后续规则）",
        })

    # ---------- 主循环 ----------
    def run(self) -> ALegResult:
        JG.assert_temperature_not_affecting_positions()
        for trade_day in self.trade_dates:
            signal_day = prev_trading_day(self.full_calendar, trade_day)
            self._last_gate = None
            if signal_day is None:
                self.events.append({
                    "date": trade_day, "type": "no_signal_day",
                    "detail": "缺少 T-1 交易日数据，不交易",
                })
                continue

            # 1) 先卖：日度牛市卖出阶梯（T-1 信号 -> T 收盘）
            self._daily_sell_routine(trade_day, signal_day)
            # 2) 后买：初始化建仓日（一次性例外）优先；其后回到每月首个交易日评估
            if (self.initial_build_date and trade_day == self.initial_build_date
                    and not self._initial_build_done):
                self._initial_build_routine(trade_day, signal_day)
                self._initial_build_done = True
            elif trade_day in self.month_first:
                self._monthly_routine(trade_day, signal_day)

            a_leg = self._position_value(trade_day)
            a_budget = money(self.cash + a_leg)
            h00300 = self._price("hs300", trade_day)
            self.daily.append({
                "date": trade_day, "signal_date": signal_day,
                "a_budget": float(a_budget), "a_leg": float(a_leg),
                "a_cash": float(self.cash),
                "tier": self.current_tier,
                "a_leg_util_a_budget": float(a_leg / a_budget) if a_budget > ZERO else 0.0,
                "h00300": h00300,
                "positions": {
                    p.asset: float(money(p.units * (p.last_price or ZERO)))
                    for p in self.slots if p is not None and p.units > dec("1e-8")
                },
                "units": {
                    p.asset: float(p.units) for p in self.slots
                    if p is not None and p.units > dec("1e-8")
                },
                "states": {
                    p.asset: p.state for p in self.slots
                    if p is not None and p.units > dec("1e-8")
                },
                "pending_refills": len(self.pending_refills),
                "judgment_gate": self._last_gate,
            })

        final_positions = []
        for idx, pos in enumerate(self.slots):
            if pos is None:
                continue
            final_positions.append({
                "seat": idx, "asset": pos.asset, "name": ASSET_SPECS[pos.asset]["name"],
                "units": float(pos.units), "cost_total": float(money(pos.cost_total)),
                "avg_cost": float(pos.avg_cost) if pos.avg_cost is not None else None,
                "state": pos.state, "buy_count": pos.buy_count,
                "sell_count": pos.sell_count,
                "realized_pnl": float(money(pos.realized_pnl)),
                "pending_refills": list(self.pending_refills),
            })
        return ALegResult(
            daily=self.daily, trades=self.trades, events=self.events,
            monthly_checks=self.monthly_checks, initial_budget=float(self.initial_budget),
            start_date=self.start_date,
            end_date=self.daily[-1]["date"] if self.daily else None,
            final_positions=final_positions, counters=dict(self.counters),
            data_as_of=self.data.data_as_of,
            config={
                "rule_path": C.A_RULE_PATH, "rule_version": C.A_RULE_VERSION,
                "rule_commit": C.A_RULE_COMMIT, "rule_sha256": C.A_RULE_SHA256,
                "initial_build_date": self.initial_build_date,
                "a_commission_rate": C.A_COMMISSION_RATE,
                "a_commission_min": C.A_COMMISSION_MIN,
                "a_stamp_duty_rate": C.A_STAMP_DUTY_RATE,
                "a_transfer_fee_rate": C.A_TRANSFER_FEE_RATE,
                "a_slippage": C.A_SLIPPAGE,
                "cash_yield": C.A_CASH_YIELD,
                "cost_schedule_note": C.A_COST_SCHEDULE_NOTE,
                "cash_interest_note": C.A_CASH_INTEREST_NOTE,
                "cum_seat_weight_of_a_budget": C.A_CUM_SEAT_WEIGHT_OF_A_BUDGET,
                "tier_thresholds": C.A_LADDER_TIERS,
            },
        )
