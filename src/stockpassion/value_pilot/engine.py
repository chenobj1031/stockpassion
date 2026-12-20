"""价投规则卡 v1.3 回测引擎（PIT 池、T-1 信号、T 收盘成交、费用/整手/涨跌停）。

本引擎只做研究回测：不接实盘、不下单、不建三仓。
逻辑破坏（logic_break）按规则卡“回测不建模”，不参与任何自动卖出。
审计非标/违规担保占款因免费源未采集，标数据缺口、未建模。
"""

from __future__ import annotations

import calendar as _calendar
import json
import math
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path
from statistics import mean, pstdev
from typing import Any, Iterable, Mapping

from stockpassion.value_pilot import rules
from stockpassion.value_pilot import store

D = Decimal
Q2 = D("0.01")
ZERO = D("0")


def _dec(value: Any) -> Decimal:
    if value is None:
        return ZERO
    if isinstance(value, Decimal):
        return value
    return D(str(value))


def _money(value: Decimal) -> Decimal:
    return value.quantize(Q2, rounding=ROUND_HALF_UP)


def add_months(day: date, months: int) -> date:
    total = day.year * 12 + (day.month - 1) + months
    year, month = divmod(total, 12)
    month += 1
    last_day = _calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last_day))


def lot_size(code: str) -> int:
    return 100


def min_buy_shares(code: str) -> int:
    body = code.split(".")[0]
    return 200 if body.startswith(("688", "689")) else 100


def round_buy_shares(code: str, shares: int) -> int:
    if shares <= 0:
        return 0
    rounded = (shares // 100) * 100
    if rounded < min_buy_shares(code):
        return 0
    return rounded


def limit_rate(code: str, board: str, is_st: bool) -> Decimal:
    if board in ("创业板", "科创板"):
        return D("0.20")
    return D("0.05") if is_st else D("0.10")


@dataclass
class BacktestConfig:
    start_date: str = "2021-01-04"
    end_date: str = "2026-12-18"
    initial_cash: Decimal = D("100000000")
    max_names: int = 20
    leg_cap: Decimal = D("0.40")
    single_cap: Decimal = D("0.05")
    commission_rate: Decimal = D("0.0003")
    commission_min: Decimal = D("5")
    stamp_rate_before: Decimal = D("0.001")
    stamp_rate_after: Decimal = D("0.0005")
    stamp_change_date: str = "2023-08-28"
    transfer_rate: Decimal = D("0.00001")
    slippage: Decimal = D("0.0005")
    st_sell_trading_days: int = 30
    cooldown_months: int = 12
    include_delisted: bool = True
    exclude_missing_actions: bool = False
    exclude_partial_actions: bool = False
    st_sell_immediate: bool = True


@dataclass
class StockInfo:
    code: str
    name: str | None
    board: str
    list_date: str | None
    delist_date: str | None
    status: str
    is_financial: bool
    strata: list[str]
    action_status: str | None
    action_detail: str | None


@dataclass
class MarketData:
    stocks: dict[str, StockInfo]
    risk: dict[str, list[dict[str, Any]]]
    valuation: dict[str, list[dict[str, Any]]]
    reports: dict[str, list[dict[str, Any]]]
    actions: dict[str, list[dict[str, Any]]]
    raw: dict[str, dict[str, dict[str, Any]]]
    raw_dates: dict[str, list[str]]
    benchmark: dict[str, float]
    calendar: list[str]
    cal_index: dict[str, int]
    actions_by_ex_date: dict[str, list[tuple[str, dict[str, Any]]]]
    last_bar_before_delist: dict[str, str]


def load_market_data(db_path: Path | str) -> MarketData:
    conn = store.connect(db_path, readonly=True)
    action_status = {
        r["code"]: {"status": r["status"], "detail": r["detail"]}
        for r in conn.execute("SELECT code, status, detail FROM corporate_action_status")
    }
    stocks: dict[str, StockInfo] = {}
    for r in conn.execute("SELECT * FROM stocks ORDER BY code"):
        stocks[r["code"]] = StockInfo(
            code=r["code"], name=r["name"], board=r["board"], list_date=r["list_date"],
            delist_date=r["delist_date"], status=r["status"],
            is_financial=bool(r["is_financial"]),
            strata=json.loads(r["strata_json"] or "[]"),
            action_status=(action_status.get(r["code"]) or {}).get("status"),
            action_detail=(action_status.get(r["code"]) or {}).get("detail"),
        )
    risk: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in conn.execute("SELECT code, start_date, end_date, type FROM risk_status ORDER BY code, start_date"):
        risk[r["code"]].append({"start_date": r["start_date"], "end_date": r["end_date"], "type": r["type"]})
    valuation: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in conn.execute(
            "SELECT code, trade_date, close_price, pe_ttm, pb_mrq, total_market_cap, "
            "total_shares, source FROM valuation_daily ORDER BY code, trade_date"):
        valuation[r["code"]].append(dict(r))
    reports: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in conn.execute(
            "SELECT code, report_date, report_type, notice_date, effective_date, roe_weighted, "
            "roic, debt_ratio, parent_net_profit, netcash_operate, construct_long_asset, "
            "free_cash_flow, total_assets, total_liabilities, total_parent_equity "
            "FROM financial_reports ORDER BY code, report_date"):
        reports[r["code"]].append(dict(r))
    actions: dict[str, list[dict[str, Any]]] = defaultdict(list)
    actions_by_ex_date: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
    for r in conn.execute(
            "SELECT code, ex_date, action_type, cash_per_share, share_ratio, rights_price, "
            "rights_ratio FROM corporate_actions ORDER BY code, ex_date, action_type"):
        row = dict(r)
        actions[row["code"]].append(row)
        actions_by_ex_date[row["ex_date"]].append((row["code"], row))
    raw: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for r in conn.execute(
            "SELECT code, trade_date, open, high, low, close, volume, amount, source FROM raw_bars "
            "ORDER BY code, trade_date"):
        raw[r["code"]][r["trade_date"]] = dict(r)
    raw_dates = {code: sorted(bars) for code, bars in raw.items()}
    benchmark = {r["trade_date"]: float(r["close"]) for r in conn.execute(
        "SELECT trade_date, close FROM benchmark_h00985 ORDER BY trade_date")}
    if not benchmark:
        raise ValueError("benchmark_h00985 为空，无法确定交易日历")
    conn.close()
    # 交易日历：基准日 + 样本 raw 日期并集，限定在 2021-01-04 ~ 2026-12-18
    cal_set = set(benchmark)
    for dates in raw_dates.values():
        cal_set.update(dates)
    calendar_days = sorted(d for d in cal_set if "2021-01-04" <= d <= "2026-12-18")
    cal_index = {d: i for i, d in enumerate(calendar_days)}
    last_bar_before_delist: dict[str, str] = {}
    for code, info in stocks.items():
        if not info.delist_date:
            continue
        candidates = [d for d in raw_dates.get(code, []) if d < info.delist_date]
        if candidates:
            last_bar_before_delist[code] = candidates[-1]
    return MarketData(
        stocks=stocks, risk=dict(risk), valuation=dict(valuation), reports=dict(reports),
        actions=dict(actions), raw=dict(raw), raw_dates=raw_dates, benchmark=benchmark,
        calendar=calendar_days, cal_index=cal_index,
        actions_by_ex_date=dict(actions_by_ex_date),
        last_bar_before_delist=last_bar_before_delist,
    )


def rebalance_dates(calendar_days: list[str], start_date: str, end_date: str) -> list[str]:
    seen: set[tuple[int, int]] = set()
    out: list[str] = []
    for day in calendar_days:
        if day < start_date or day > end_date:
            continue
        d = date.fromisoformat(day)
        if d.month not in (5, 9, 11):
            continue
        key = (d.year, d.month)
        if key in seen:
            continue
        seen.add(key)
        out.append(day)
    return out


@dataclass
class Position:
    code: str
    shares: int
    buy_date: str
    locked: bool = False
    locked_today: int = 0
    realized: bool = False
    reviewed_3y: bool = False
    st_flagged: bool = False
    st_since: str | None = None
    pending_sell_shares: int | None = None
    pending_sell_reason: str | None = None
    pending_since: str | None = None
    unsold: bool = False
    last_price: Decimal = ZERO
    buy_price: Decimal = ZERO


PRIORITY = {
    "delist": 5,
    "st_event": 4,
    "fundamental_deterioration": 3,
    "time_stop_5y": 3,
    "time_stop_3y_review_fail": 3,
    "rebalance_not_selected": 2,
    "rebalance_trim": 1,
    "half_lock": 1,
}


@dataclass
class BacktestResult:
    config: BacktestConfig
    trades: list[dict[str, Any]]
    events: list[dict[str, Any]]
    daily: list[dict[str, Any]]
    rebalance_stats: list[dict[str, Any]]
    metrics: dict[str, Any]
    condition_summary: dict[str, Any]


class BacktestEngine:
    def __init__(self, data: MarketData, config: BacktestConfig | None = None):
        self.data = data
        self.config = config or BacktestConfig()
        self.cash = self.config.initial_cash
        self.positions: dict[str, Position] = {}
        self.trades: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.cooldowns: dict[str, str] = {}
        self.rebalance_stats: list[dict[str, Any]] = []
        self.rebalance_set = set(rebalance_dates(data.calendar, self.config.start_date, self.config.end_date))

    # ---------- 价格/涨跌停/费用 ----------

    def _is_st(self, code: str, day: str) -> bool:
        return rules.is_st_on(self.data.risk.get(code, []), day)

    def _limit_prices(self, code: str, day: str, prev_close: Decimal | None) -> tuple[Decimal | None, Decimal | None]:
        if prev_close is None or prev_close <= 0:
            return None, None
        info = self.data.stocks[code]
        rate = limit_rate(code, info.board, self._is_st(code, day))
        up = (prev_close * (D("1") + rate)).quantize(Q2, rounding=ROUND_HALF_UP)
        down = (prev_close * (D("1") - rate)).quantize(Q2, rounding=ROUND_HALF_UP)
        return up, down

    def _bar(self, code: str, day: str) -> dict[str, Any] | None:
        return self.data.raw.get(code, {}).get(day)

    def _tradable(self, code: str, day: str, prev_close: Decimal | None, side: str) -> tuple[bool, str]:
        bar = self._bar(code, day)
        if bar is None:
            return False, "停牌/无行情"
        volume = bar.get("volume")
        if volume is None or int(volume) <= 0:
            return False, "停牌/无成交量"
        close = _dec(bar.get("close"))
        if close <= 0:
            return False, "价格异常"
        up, down = self._limit_prices(code, day, prev_close)
        if side == "buy" and up is not None and close >= up - D("0.001"):
            return False, "涨停不成交"
        if side == "sell" and down is not None and close <= down + D("0.001"):
            return False, "跌停不成交"
        return True, ""

    def _fees(self, amount: Decimal, side: str, day: str) -> tuple[Decimal, Decimal, Decimal]:
        commission = max(_money(amount * self.config.commission_rate), self.config.commission_min)
        transfer = _money(amount * self.config.transfer_rate)
        stamp = ZERO
        if side == "sell":
            rate = self.config.stamp_rate_after if day >= self.config.stamp_change_date else self.config.stamp_rate_before
            stamp = _money(amount * rate)
        return commission, transfer, stamp

    def _exec_price(self, close: Decimal, side: str) -> Decimal:
        if side == "buy":
            return (close * (D("1") + self.config.slippage)).quantize(D("0.0001"), rounding=ROUND_HALF_UP)
        return (close * (D("1") - self.config.slippage)).quantize(D("0.0001"), rounding=ROUND_HALF_UP)

    def _available_shares(self, pos: Position) -> int:
        return max(0, pos.shares - pos.locked_today)

    def _schedule_sell(self, pos: Position, shares: int | None, reason: str, day: str) -> None:
        target = pos.shares if shares is None else min(pos.shares, shares)
        if target <= 0:
            return
        old_priority = PRIORITY.get(pos.pending_sell_reason or "", 0)
        new_priority = PRIORITY.get(reason, 0)
        if pos.pending_sell_reason is None or new_priority >= old_priority:
            pos.pending_sell_reason = reason
            pos.pending_sell_shares = None if target >= pos.shares else target
            pos.pending_since = day

    def _execute_sell(
        self, code: str, shares: int, day: str, prev_close: Decimal | None, reason: str,
        *, allow_partial_pending: bool = False,
    ) -> int:
        pos = self.positions.get(code)
        if pos is None or shares <= 0:
            return 0
        available = self._available_shares(pos)
        sell_shares = min(shares, available)
        if sell_shares <= 0:
            return 0
        tradable, why = self._tradable(code, day, prev_close, "sell")
        if not tradable:
            self._schedule_sell(pos, shares, reason, day)
            self.events.append({
                "date": day, "code": code, "type": "sell_blocked", "reason": reason, "detail": why,
            })
            return 0
        bar = self._bar(code, day)
        close = _dec(bar["close"])
        price = self._exec_price(close, "sell")
        amount = _money(price * D(sell_shares))
        commission, transfer, stamp = self._fees(amount, "sell", day)
        fees = commission + transfer + stamp
        self.cash = _money(self.cash + amount - fees)
        pos.shares -= sell_shares
        pos.last_price = close
        self.trades.append({
            "date": day, "code": code, "side": "sell", "shares": sell_shares,
            "close": float(close), "price": float(price), "amount": float(amount),
            "commission": float(commission), "transfer": float(transfer),
            "stamp": float(stamp), "fees": float(fees), "reason": reason,
        })
        if pos.shares <= 0:
            self.positions.pop(code, None)
        elif pos.pending_sell_shares is not None and reason == pos.pending_sell_reason:
            remaining = pos.pending_sell_shares - sell_shares
            if remaining <= 0:
                pos.pending_sell_shares = None
                pos.pending_sell_reason = None
                pos.pending_since = None
            else:
                pos.pending_sell_shares = remaining
        if reason == "st_event" and pos.shares <= 0 and pos.st_since:
            days = self.data.cal_index.get(day, 0) - self.data.cal_index.get(pos.st_since, 0)
            self.events.append({
                "date": day, "code": code, "type": "st_cleared",
                "trading_days": days, "violation": days > self.config.st_sell_trading_days,
            })
        return sell_shares

    def _execute_buy(
        self, code: str, shares: int, day: str, prev_close: Decimal | None, reason: str,
        *, existing: Position | None = None,
    ) -> int:
        shares = round_buy_shares(code, shares)
        if shares <= 0:
            return 0
        tradable, why = self._tradable(code, day, prev_close, "buy")
        if not tradable:
            self.events.append({
                "date": day, "code": code, "type": "buy_blocked", "reason": reason, "detail": why,
            })
            return 0
        bar = self._bar(code, day)
        close = _dec(bar["close"])
        price = self._exec_price(close, "buy")
        # 现金不足时按 100 股向下减
        while shares >= min_buy_shares(code):
            amount = _money(price * D(shares))
            commission, transfer, _ = self._fees(amount, "buy", day)
            if amount + commission + transfer <= self.cash:
                break
            shares -= 100
        if shares < min_buy_shares(code):
            self.events.append({
                "date": day, "code": code, "type": "buy_skipped_cash", "reason": reason,
                "detail": f"现金不足（cash={self.cash}）",
            })
            return 0
        amount = _money(price * D(shares))
        commission, transfer, _ = self._fees(amount, "buy", day)
        fees = commission + transfer
        self.cash = _money(self.cash - amount - fees)
        pos = existing or self.positions.get(code)
        if pos is None:
            pos = Position(
                code=code, shares=shares, buy_date=day, last_price=close, buy_price=price,
                locked_today=shares,
            )
            self.positions[code] = pos
        else:
            pos.shares += shares
            pos.locked_today += shares
            pos.last_price = close
        self.trades.append({
            "date": day, "code": code, "side": "buy", "shares": shares,
            "close": float(close), "price": float(price), "amount": float(amount),
            "commission": float(commission), "transfer": float(transfer),
            "stamp": 0.0, "fees": float(fees), "reason": reason,
        })
        return shares

    # ---------- 估值/数据访问 ----------

    def _valuation_row(self, code: str, day: str) -> dict[str, Any] | None:
        for row in reversed(self.data.valuation.get(code, [])):
            if row["trade_date"] == day:
                return row
            if row["trade_date"] < day:
                return None
        return None

    def _price(self, code: str, day: str) -> Decimal | None:
        bar = self._bar(code, day)
        if bar is not None and bar.get("close") is not None:
            return _dec(bar["close"])
        return None

    def _universe_check(
        self, code: str, signal_day: str, trade_day: str,
    ) -> tuple[bool, str | None, dict[str, Any] | None]:
        info = self.data.stocks.get(code)
        if info is None:
            return False, "不在样本", None
        if not self.config.include_delisted and info.status == "delisted":
            return False, "敏感性：不含退市", None
        if not rules.exists_on(info.list_date, info.delist_date, signal_day):
            return False, "信号日不存在（未上市/已退市）", None
        if not rules.exists_on(info.list_date, info.delist_date, trade_day):
            return False, "调仓日不存在", None
        if info.is_financial:
            return False, "金融排除", None
        if self._is_st(code, signal_day) or self._is_st(code, trade_day):
            return False, "ST/*ST 排除", None
        if not info.list_date:
            return False, "上市日查不到", None
        list_day = date.fromisoformat(info.list_date)
        limit_day = date(date.fromisoformat(signal_day).year - 3, 1, 1)
        if list_day > limit_day:
            return False, "上市不足3个完整会计年度", None
        if self.config.exclude_missing_actions and info.action_status in ("unavailable", "unverifiable", None):
            return False, "敏感性：公司行为缺失/不可核对剔除", None
        if self.config.exclude_partial_actions and info.action_status == "partial":
            return False, "敏感性：公司行为部分缺失剔除", None
        cooldown = self.cooldowns.get(code)
        if cooldown and trade_day < cooldown:
            return False, "5年清仓后12个月冷却", None
        val_cond = rules.compute_valuation_condition(self.data.valuation.get(code, []), signal_day)
        if val_cond["status"] == rules.EXCLUDED:
            return False, "PE<=0或PB<=0", None
        if val_cond["status"] == rules.MISSING:
            reason = val_cond.get("missing_reason") or ""
            if "不足3年" in reason:
                return False, "估值历史不足3年", None
            return False, "估值缺失（复核日无估值记录：停牌/未上市/已退市）", None
        return True, None, val_cond

    def _entry_eval(self, code: str, signal_day: str) -> dict[str, Any]:
        info = self.data.stocks[code]
        return rules.evaluate_entry(
            valuation_rows=self.data.valuation.get(code, []),
            financial_reports=self.data.reports.get(code, []),
            actions=self.data.actions.get(code, []),
            action_status=info.action_status,
            signal_day=signal_day,
        )

    def _position_price(self, pos: Position, day: str) -> Decimal:
        price = self._price(pos.code, day)
        if price is not None and not pos.unsold:
            pos.last_price = price
        return pos.last_price

    def _equity(self, day: str) -> Decimal:
        value = self.cash
        for pos in self.positions.values():
            value += pos.shares * self._position_price(pos, day)
        return _money(value)

    def _leg_value(self, day: str) -> Decimal:
        value = ZERO
        for pos in self.positions.values():
            value += pos.shares * self._position_price(pos, day)
        return _money(value)

    # ---------- 调仓 ----------

    def _rebalance(self, trade_day: str, signal_day: str, prev_close_map: dict[str, Decimal]) -> None:
        cfg = self.config
        info_list = self.data.stocks
        # 1) 评估全部样本：七条通过数/排除原因
        stats: dict[str, Any] = {
            "trade_date": trade_day, "signal_date": signal_day,
            "excluded": Counter(), "evaluated": 0,
            "seven": {k: Counter() for k in rules.ENTRY_SEVEN},
            "atomic": {k: Counter() for k in rules.ENTRY_ATOMIC},
            "joint_pass": 0, "joint_pass_codes": [],
            "candidates": [], "sell_reasons": Counter(), "buys": [], "sells": [],
            "blocked": [], "valuation_truncated": 0,
        }
        passing: dict[str, dict[str, Any]] = {}
        for code in sorted(info_list):
            ok, reason, val_cond = self._universe_check(code, signal_day, trade_day)
            if not ok:
                stats["excluded"][reason] += 1
                continue
            if (val_cond or {}).get("value", {}).get("truncated"):
                stats["valuation_truncated"] += 1
            entry = self._entry_eval(code, signal_day)
            stats["evaluated"] += 1
            for k in rules.ENTRY_SEVEN:
                stats["seven"][k][entry["seven"][k]] += 1
            for k in rules.ENTRY_ATOMIC:
                stats["atomic"][k][entry["atomic"][k]["status"]] += 1
            if entry["joint_pass"]:
                stats["joint_pass"] += 1
                stats["joint_pass_codes"].append(code)
                passing[code] = entry

        # 2) 持仓退出检查（事件类已在日循环处理）
        forced_sells: dict[str, str] = {}
        for code, pos in list(self.positions.items()):
            if pos.unsold:
                continue
            info = info_list.get(code)
            if info is None:
                continue
            reports = self.data.reports.get(code, [])
            val_rows = self.data.valuation.get(code, [])
            actions = self.data.actions.get(code, [])
            # 基本面恶化
            det = rules.compute_deterioration(reports, signal_day)
            if det.get("deteriorated"):
                forced_sells[code] = "fundamental_deterioration"
                continue
            # 3/5 年（计时钟=买入成交日；offcycle 顺延到下一调仓日）
            buy_day = date.fromisoformat(pos.buy_date)
            trade_d = date.fromisoformat(trade_day)
            anniversary5 = rules.add_years(buy_day, 5)
            anniversary3 = rules.add_years(buy_day, 3)
            realization = None
            if trade_d >= anniversary5 or (trade_d >= anniversary3 and not pos.reviewed_3y):
                realization = rules.compute_realization(
                    reports=reports, valuation_rows=val_rows, actions=actions,
                    action_status=info.action_status, buy_date=pos.buy_date, signal_day=signal_day)
                if realization["realized"]:
                    pos.realized = True
            if trade_d >= anniversary5 and not pos.realized:
                forced_sells[code] = "time_stop_5y"
                continue
            if trade_d >= anniversary3 and not pos.reviewed_3y:
                pos.reviewed_3y = True
                if not pos.realized:
                    entry = self._entry_eval(code, signal_day)
                    if not entry["joint_pass"]:
                        forced_sells[code] = "time_stop_3y_review_fail"
                        continue
            # 估值修复解锁（PE 分位<=30%）
            if pos.locked:
                repair = rules.compute_valuation_repair(val_rows, signal_day)
                if repair.get("unlock"):
                    pos.locked = False

        # 3) 排序取前20（锁定票占名额不参与换出）
        locked_codes = [c for c, p in self.positions.items() if p.locked and c not in forced_sells and not p.unsold]
        slots = max(0, cfg.max_names - len(locked_codes))
        pending_clear_reasons = {
            "fundamental_deterioration", "time_stop_5y", "time_stop_3y_review_fail",
            "rebalance_not_selected", "st_event", "delist",
        }
        for code, p in self.positions.items():
            if p.pending_sell_reason in pending_clear_reasons and code not in forced_sells:
                forced_sells[code] = p.pending_sell_reason
        existing_non_locked = [
            c for c, p in self.positions.items()
            if not p.locked and c not in forced_sells and not p.unsold
            and p.pending_sell_reason not in pending_clear_reasons
        ]
        pool: list[tuple[float, str, bool]] = []
        for code in existing_non_locked:
            vc = rules.compute_valuation_condition(self.data.valuation.get(code, []), signal_day)
            score = (vc.get("value") or {}).get("score")
            pool.append((float(score) if score is not None else 9.99, code, True))
        for code in passing:
            if code in self.positions or code in forced_sells:
                continue
            score = passing[code].get("valuation_score")
            pool.append((float(score) if score is not None else 9.99, code, False))
        pool.sort(key=lambda item: (item[0], item[1]))
        selected = {code for _, code, _ in pool[:slots]}
        selected_existing = {code for _, code, is_existing in pool[:slots] if is_existing}
        for code in existing_non_locked:
            if code not in selected_existing:
                forced_sells.setdefault(code, "rebalance_not_selected")

        # 4) 执行强制卖出/未入选卖出；估值修复减半锁定
        for code, reason in sorted(forced_sells.items()):
            pos = self.positions.get(code)
            if pos is None:
                continue
            shares = pos.shares
            filled = self._execute_sell(code, shares, trade_day, prev_close_map.get(code), reason)
            stats["sell_reasons"][reason] += 1
            remaining_pos = self.positions.get(code)
            if remaining_pos is not None and remaining_pos.shares > 0:
                self._schedule_sell(remaining_pos, None, reason, trade_day)
            if reason == "time_stop_5y" and remaining_pos is None:
                self.cooldowns[code] = add_months(date.fromisoformat(trade_day), cfg.cooldown_months).isoformat()
                self.events.append({
                    "date": trade_day, "code": code, "type": "cooldown_start",
                    "until": self.cooldowns[code],
                })
        # 估值修复减半（仅已有持仓且未被清仓；新买入当日受 T+1 不能卖）
        for code in list(self.positions):
            pos = self.positions.get(code)
            if pos is None or pos.locked or pos.unsold or code in forced_sells:
                continue
            repair = rules.compute_valuation_repair(self.data.valuation.get(code, []), signal_day)
            if repair.get("trigger"):
                sell_shares = ((pos.shares // 2) // 100) * 100
                if sell_shares > 0:
                    self._execute_sell(code, sell_shares, trade_day, prev_close_map.get(code), "half_lock")
                pos.locked = True
                self.events.append({
                    "date": trade_day, "code": code, "type": "valuation_repair_lock",
                    "pe_pct": repair.get("pe_pct"), "sell_shares": sell_shares,
                })

        # 5) 目标权重与建仓/调仓
        locked_now = [c for c, p in self.positions.items() if p.locked and not p.unsold]
        locked_set = set(locked_now)
        selected_non_locked = sorted(
            (c for c in selected if c not in locked_set),
            key=lambda c: next((s for s, code, _ in pool if code == c), 9.99))
        n_hold = len(locked_now) + len(selected_non_locked)
        equity = self._equity(trade_day)
        target_weight = min(cfg.leg_cap / D(n_hold), cfg.single_cap) if n_hold > 0 else ZERO
        locked_value = sum(
            (self.positions[c].shares * self._position_price(self.positions[c], trade_day)
             for c in locked_now), ZERO)
        desired_total = target_weight * equity * D(len(selected_non_locked))
        available_leg = max(ZERO, cfg.leg_cap * equity - locked_value)
        scale = D("1")
        if desired_total > 0 and desired_total > available_leg:
            scale = available_leg / desired_total
        targets: dict[str, Decimal] = {
            code: _money(target_weight * equity * scale) for code in selected_non_locked
        }
        # 先卖超配（非锁定已选）
        for code in selected_non_locked:
            pos = self.positions.get(code)
            if pos is None or pos.locked or pos.unsold:
                continue
            price = self._price(code, trade_day)
            if price is None:
                continue
            current_value = _money(D(pos.shares) * price)
            excess = current_value - targets[code]
            if excess > price * 100:
                sell_shares = int((excess / price) // 100) * 100
                sell_shares = min(sell_shares, self._available_shares(pos))
                if sell_shares > 0:
                    filled = self._execute_sell(code, sell_shares, trade_day, prev_close_map.get(code), "rebalance_trim")
                    if filled:
                        stats["sells"].append({"code": code, "shares": filled, "reason": "rebalance_trim"})
        # 买入/补足（按排序顺序）
        for code in selected_non_locked:
            pos = self.positions.get(code)
            if pos is not None and (pos.locked or pos.unsold):
                continue
            price = self._price(code, trade_day)
            if price is None:
                stats["blocked"].append({"code": code, "reason": "无调仓日行情"})
                continue
            current_value = _money(D(pos.shares) * price) if pos else ZERO
            need_value = targets[code] - current_value
            if need_value <= price * min_buy_shares(code):
                continue
            exec_price = self._exec_price(price, "buy")
            raw_shares = int(need_value / exec_price)
            shares = round_buy_shares(code, raw_shares)
            if shares <= 0:
                continue
            filled = self._execute_buy(
                code, shares, trade_day, prev_close_map.get(code), "rebalance_buy", existing=pos)
            if filled:
                stats["buys"].append({"code": code, "shares": filled})
            else:
                stats["blocked"].append({"code": code, "reason": "买入未成交/被涨跌停停牌阻挡"})
        stats["holdings_after"] = len(self.positions)
        stats["cash_after"] = float(self.cash)
        stats["n_selected"] = n_hold
        stats["target_weight"] = float(target_weight)
        stats["leg_cap_scale"] = float(scale)
        stats["locked_codes"] = locked_now
        stats["selected_codes"] = selected_non_locked
        self.rebalance_stats.append(stats)

    # ---------- 主循环 ----------

    def run(self) -> BacktestResult:
        cfg = self.config
        data = self.data
        calendar_days = [d for d in data.calendar if cfg.start_date <= d <= cfg.end_date]
        last_close: dict[str, Decimal] = {}
        daily: list[dict[str, Any]] = []
        prev_equity: Decimal | None = None
        for idx, day in enumerate(calendar_days):
            prev_close_map = dict(last_close)
            # 1) 企业行为（除权除息日入账；现金不自动再投资；送转/配股调股数）
            for code, action in data.actions_by_ex_date.get(day, []):
                pos = self.positions.get(code)
                if pos is None or pos.unsold:
                    continue
                atype = action["action_type"]
                if atype == "cash_dividend":
                    amount = _dec(action.get("cash_per_share"))
                    if amount > 0:
                        cash_add = _money(D(pos.shares) * amount)
                        self.cash = _money(self.cash + cash_add)
                        self.events.append({
                            "date": day, "code": code, "type": "cash_dividend",
                            "shares": pos.shares, "per_share": float(amount), "cash": float(cash_add),
                        })
                elif atype in ("bonus_share", "transfer_share"):
                    ratio = _dec(action.get("share_ratio"))
                    if ratio > 0:
                        added = int(D(pos.shares) * ratio)
                        if added > 0:
                            pos.shares += added
                            self.events.append({
                                "date": day, "code": code, "type": f"{atype}_shares",
                                "ratio": float(ratio), "added_shares": added, "shares": pos.shares,
                            })
                elif atype == "rights_issue":
                    ratio = _dec(action.get("rights_ratio"))
                    price = _dec(action.get("rights_price"))
                    added = int(D(pos.shares) * ratio)
                    if added > 0 and price > 0:
                        cost = _money(D(added) * price)
                        self.cash = _money(self.cash - cost)
                        pos.shares += added
                        self.events.append({
                            "date": day, "code": code, "type": "rights_issue",
                            "ratio": float(ratio), "price": float(price),
                            "added_shares": added, "cost": float(cost),
                            "shares": pos.shares, "cash_negative": self.cash < 0,
                        })
            # 2) 更新收盘价
            for code, bars in data.raw.items():
                bar = bars.get(day)
                if bar is not None and bar.get("close") is not None:
                    last_close[code] = _dec(bar["close"])
            for pos in self.positions.values():
                if pos.unsold:
                    continue
                if day in data.raw.get(pos.code, {}):
                    pos.last_price = _dec(data.raw[pos.code][day]["close"])
                if pos.locked_today:
                    pos.locked_today = 0  # 次日可卖（T+1）
            # 3) ST 事件（实施 ST/*ST -> 30 个交易日内复核清仓）
            for code, pos in list(self.positions.items()):
                if pos.unsold or pos.st_flagged:
                    continue
                if self._is_st(code, day):
                    pos.st_flagged = True
                    pos.st_since = day
                    self._schedule_sell(pos, None, "st_event", day)
                    self.events.append({
                        "date": day, "code": code, "type": "st_event", "action": "schedule_sell",
                    })
            # 4) 退市事件（最后交易日有量按收盘价清仓；无量/跌停顺延；期末未成交标未成交）
            for code, pos in list(self.positions.items()):
                if pos.unsold:
                    continue
                info = data.stocks.get(code)
                if info is None or not info.delist_date:
                    continue
                last_bar = data.last_bar_before_delist.get(code)
                if last_bar is None:
                    continue
                if day == last_bar and pos.pending_sell_reason != "delist":
                    self._schedule_sell(pos, None, "delist", day)
                    self.events.append({
                        "date": day, "code": code, "type": "delist_last_trading_day",
                        "delist_date": info.delist_date,
                    })
                if pos.pending_sell_reason == "delist" and day >= info.delist_date:
                    # 整理期内未成交：按最后可得收盘价记账并标未成交
                    pos.unsold = True
                    pos.pending_sell_reason = None
                    pos.pending_sell_shares = None
                    self.events.append({
                        "date": day, "code": code, "type": "delist_unsold",
                        "last_price": float(pos.last_price), "shares": pos.shares,
                    })
            # 5) 执行待卖单（ST/退市/前一日受阻卖单）
            for code, pos in list(self.positions.items()):
                if pos.unsold or pos.pending_sell_reason is None:
                    continue
                if day < (pos.pending_since or day) and pos.pending_sell_reason in ("rebalance_not_selected", "half_lock", "rebalance_trim"):
                    continue
                shares = pos.pending_sell_shares if pos.pending_sell_shares is not None else pos.shares
                reason = pos.pending_sell_reason
                if day == pos.pending_since and reason in ("st_event", "delist") and cfg.st_sell_immediate:
                    pass  # 当日收盘尝试
                filled = self._execute_sell(code, shares, day, prev_close_map.get(code), reason)
                if reason == "delist" and filled and pos.shares <= 0:
                    days = data.cal_index.get(day, 0) - data.cal_index.get(pos.pending_since or day, 0)
                    self.events.append({
                        "date": day, "code": code, "type": "delist_cleared",
                        "days_delayed": days,
                    })
                if filled and pos.shares <= 0 and pos.pending_sell_reason == reason:
                    pos.pending_sell_reason = None
                    pos.pending_sell_shares = None
                    pos.pending_since = None
            # 6) 调仓日
            if day in self.rebalance_set and idx > 0:
                self._rebalance(day, calendar_days[idx - 1], prev_close_map)
            # 7) 日终估值
            equity = self._equity(day)
            leg_value = self._leg_value(day)
            bench = data.benchmark.get(day)
            daily.append({
                "date": day, "equity": float(equity), "cash": float(self.cash),
                "leg_value": float(leg_value), "holdings": len(self.positions),
                "benchmark": bench,
                "daily_return": float(equity / prev_equity - 1) if prev_equity else 0.0,
                "benchmark_return": 0.0,
            })
            prev_equity = equity
        # 基准日收益
        prev_bench = None
        for row in daily:
            b = row["benchmark"]
            if b is not None and prev_bench:
                row["benchmark_return"] = b / prev_bench - 1
            if b is not None:
                prev_bench = b
        metrics = self._metrics(daily, calendar_days)
        condition_summary = self._condition_summary()
        return BacktestResult(
            config=cfg, trades=self.trades, events=self.events, daily=daily,
            rebalance_stats=self.rebalance_stats, metrics=metrics,
            condition_summary=condition_summary,
        )

    def _condition_summary(self) -> dict[str, Any]:
        seven = {k: Counter() for k in rules.ENTRY_SEVEN}
        atomic = {k: Counter() for k in rules.ENTRY_ATOMIC}
        excluded = Counter()
        evaluated = joint_pass = truncated = 0
        for stat in self.rebalance_stats:
            evaluated += stat["evaluated"]
            joint_pass += stat["joint_pass"]
            truncated += stat.get("valuation_truncated", 0)
            excluded.update(stat["excluded"])
            for k in rules.ENTRY_SEVEN:
                seven[k].update(stat["seven"][k])
            for k in rules.ENTRY_ATOMIC:
                atomic[k].update(stat["atomic"][k])
        return {
            "evaluated": evaluated, "joint_pass": joint_pass,
            "valuation_truncated": truncated,
            "seven": {k: dict(v) for k, v in seven.items()},
            "atomic": {k: dict(v) for k, v in atomic.items()},
            "excluded": dict(excluded),
        }

    def _metrics(self, daily: list[dict[str, Any]], calendar_days: list[str]) -> dict[str, Any]:
        if not daily:
            return {}
        equity0 = D(str(daily[0]["equity"]))
        # 初始日之前没有持仓，equity0 含初始现金；用配置初始资金作为起点更准确
        start_equity = self.config.initial_cash
        end_equity = D(str(daily[-1]["equity"]))
        total_return = float(end_equity / start_equity - 1)
        n_days = len(daily)
        years = n_days / 252.0
        annual_return = (float(end_equity / start_equity) ** (1 / years) - 1) if years > 0 else 0.0
        returns = [row["daily_return"] for row in daily[1:]]
        sharpe = 0.0
        if len(returns) > 1:
            sd = pstdev(returns)
            if sd > 0:
                sharpe = mean(returns) / sd * math.sqrt(252)
        peak = start_equity
        max_dd = 0.0
        for row in daily:
            eq = D(str(row["equity"]))
            if eq > peak:
                peak = eq
            dd = float(eq / peak - 1)
            if dd < max_dd:
                max_dd = dd
        # 基准
        bench_rows = [(r["date"], r["benchmark"]) for r in daily if r["benchmark"] is not None]
        bench_total = bench_ann = bench_dd = bench_sharpe = 0.0
        if bench_rows:
            b0 = bench_rows[0][1]
            b1 = bench_rows[-1][1]
            bench_total = b1 / b0 - 1
            bench_ann = (b1 / b0) ** (1 / years) - 1 if years > 0 else 0.0
            peak_b = b0
            for _, b in bench_rows:
                if b > peak_b:
                    peak_b = b
                dd = b / peak_b - 1
                if dd < bench_dd:
                    bench_dd = dd
            b_returns = [r["benchmark_return"] for r in daily[1:] if r["benchmark"] is not None]
            if len(b_returns) > 1:
                sd = pstdev(b_returns)
                if sd > 0:
                    bench_sharpe = mean(b_returns) / sd * math.sqrt(252)
        avg_cash_weight = mean([row["cash"] / row["equity"] for row in daily if row["equity"] > 0])
        avg_leg_weight = mean([row["leg_value"] / row["equity"] for row in daily if row["equity"] > 0])
        max_leg_weight = max([row["leg_value"] / row["equity"] for row in daily if row["equity"] > 0], default=0.0)
        total_traded = sum(t["amount"] for t in self.trades)
        avg_equity = mean([row["equity"] for row in daily])
        turnover_total = total_traded / avg_equity if avg_equity else 0.0
        turnover_annual = turnover_total / years if years > 0 else 0.0
        holdings = [row["holdings"] for row in daily]
        buys = sum(1 for t in self.trades if t["side"] == "buy")
        sells = sum(1 for t in self.trades if t["side"] == "sell")
        # 3 年滚动窗口
        rolling: list[dict[str, Any]] = []
        start_dates = [d for d in calendar_days if d.endswith("-01-04") or (d.endswith("-01-03") or d.endswith("-01-02"))]
        # 用每年首个交易日作为滚动窗口起点
        yearly_starts: dict[int, str] = {}
        for d in calendar_days:
            y = int(d[:4])
            yearly_starts.setdefault(y, d)
        for year in sorted(yearly_starts):
            start = yearly_starts[year]
            end_target = date(year + 3, int(start[5:7]), int(start[8:10]))
            if end_target.isoformat() > daily[-1]["date"]:
                continue  # 只保留满 3 年的滚动窗口
            window = [r for r in daily if start <= r["date"] <= end_target.isoformat()]
            if len(window) < 200:
                continue
            e0 = D(str(window[0]["equity"]))
            e1 = D(str(window[-1]["equity"]))
            b0 = next((r["benchmark"] for r in window if r["benchmark"]), None)
            b1 = next((r["benchmark"] for r in reversed(window) if r["benchmark"]), None)
            w_ret = float(e1 / e0 - 1)
            b_ret = (b1 / b0 - 1) if b0 and b1 else None
            w_returns = [r["daily_return"] for r in window[1:]]
            w_sharpe = 0.0
            if len(w_returns) > 1 and pstdev(w_returns) > 0:
                w_sharpe = mean(w_returns) / pstdev(w_returns) * math.sqrt(252)
            rolling.append({
                "start": window[0]["date"], "end": window[-1]["date"], "n_days": len(window),
                "return": w_ret, "sharpe": w_sharpe,
                "benchmark_return": b_ret,
                "excess": (w_ret - b_ret) if b_ret is not None else None,
            })
        event_counts = Counter(e["type"] for e in self.events)
        return {
            "start_date": daily[0]["date"], "end_date": daily[-1]["date"],
            "trading_days": n_days, "years": years,
            "total_return": total_return, "annual_return": annual_return,
            "max_drawdown": max_dd, "sharpe": sharpe,
            "benchmark_total_return": bench_total, "benchmark_annual_return": bench_ann,
            "benchmark_max_drawdown": bench_dd, "benchmark_sharpe": bench_sharpe,
            "excess_total": total_return - bench_total,
            "excess_annual": annual_return - bench_ann,
            "avg_cash_weight": avg_cash_weight, "avg_leg_weight": avg_leg_weight,
            "max_leg_weight": max_leg_weight,
            "turnover_total": turnover_total, "turnover_annual": turnover_annual,
            "avg_holdings": mean(holdings) if holdings else 0.0,
            "max_holdings": max(holdings) if holdings else 0,
            "min_holdings": min(holdings) if holdings else 0,
            "trades": len(self.trades), "buys": buys, "sells": sells,
            "event_counts": dict(event_counts),
            "rolling_3y": rolling,
        }


def run_backtest(data: MarketData, config: BacktestConfig | None = None) -> BacktestResult:
    return BacktestEngine(data, config).run()
