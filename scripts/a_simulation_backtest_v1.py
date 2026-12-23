#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模拟盘 A 50% v0.4 历史回测（只读原始数据、单版本、不调参）。

规则来源：stockpassion 分支 trae/agent-3013e471a53ba114，commit 05f3dd4，
文件 docs/a_simulation_50_draft_v1.md（v0.4）。

本脚本只做回测与结果导出，不写生产库、不改生产代码。
"""
from __future__ import annotations

import argparse
import bisect
import csv
import datetime as dt
import json
import math
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# 常量与口径
# ---------------------------------------------------------------------------

BACKTEST_START = "2021-01-04"  # 五个可排名品种的 PE/收益率分位最早同时可算的月初交易日
BACKTEST_END = "2026-12-22"    # 原始数据最后一日

INITIAL_TOTAL = 100.0
INITIAL_A_BUDGET = 50.0
OTHER_CASH = 50.0
CASH_ANNUAL_YIELD = 0.0  # v0.4：现金/短债收益序列查不到；本版按 0% 记账（保守下限）

# 建仓阶梯累计单席权重（占总资金）
CUM_WEIGHTS = {0: 0.0, 1: 0.05, 2: 0.0875, 3: 0.125}
TIER_THRESHOLDS = ((20.0, 3), (30.0, 2), (40.0, 1))  # 平均分位 <= 阈值 -> 档位

# 费用：v0.4 未定义，本版按 0 处理
TRANSACTION_COST = 0.0

# 6 个品种
ASSET_SPECS = {
    "hs300": {
        "name": "沪深300",
        "code_order": 0,
        "return_col": "H00300_total_return",
        "price_col": "000300_price",
        "pe_col": "H00300_PE_TTM",
        "pb_col": None,
        "main_name": "PE_TTM 5年分位",
    },
    "zz1000": {
        "name": "中证1000",
        "code_order": 1,
        "return_col": "H00852_total_return",
        "price_col": "000852_price",
        "pe_col": "H00852_PE_TTM",
        "pb_col": None,
        "main_name": "PE_TTM 5年分位",
    },
    "hongli": {
        "name": "红利",
        "code_order": 2,
        "return_col": "H00922_total_return",
        "price_col": "000922_price",
        "pe_col": "H00922_PE_TTM",
        "pb_col": None,
        "main_name": "股息率分位（高=便宜）",
    },
    "growth": {
        "name": "成长",
        "code_order": 3,
        "return_col": "growth_composite_price",
        "price_col": "growth_composite_price",
        "pe_col": None,
        "pb_col": None,
        "main_name": "PS/估值分位",
    },
    "cycle": {
        "name": "周期",
        "code_order": 4,
        "return_col": "period_composite_price",
        "price_col": "period_composite_price",
        "pe_col": "period_composite_PE_TTM",
        "pb_col": "period_composite_PB",
        "main_name": "PB 5年分位",
    },
    "bond": {
        "name": "国债",
        "code_order": 5,
        "return_col": "bond_synthetic_tr",
        "price_col": "bond_synthetic_tr",
        "pe_col": None,
        "pb_col": None,
        "main_name": "10年国债收益率5年分位（高=便宜）",
    },
}


# ---------------------------------------------------------------------------
# 日期与分位工具
# ---------------------------------------------------------------------------

def parse_date(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def shift_years(d: dt.date, years: int) -> dt.date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 2月29日
        return d.replace(year=d.year + years, day=28)


def _clean_float(x: str) -> Optional[float]:
    if x is None:
        return None
    x = x.strip()
    if x == "":
        return None
    return float(x)


def percentile_series(
    values: Dict[str, float],
    invert: bool = False,
    min_years: int = 3,
    min_obs: int = 500,
    max_years: int = 5,
) -> Dict[str, float]:
    """按 v0.4/S 的事前口径计算日度分位。

    窗口：过去 5 个自然年；不足 5 年用已有，但至少 3 个自然年且窗口内
    有效观测 >= 500。分位 = 窗口内 <= 当日值的观测数 / 窗口观测总数 * 100%。
    invert=True 时返回 100 - 分位（用于“高=便宜”指标，统一成越低越便宜）。
    """
    dates = sorted(values)
    out: Dict[str, float] = {}
    if not dates:
        return out
    first = parse_date(dates[0])
    for i, d in enumerate(dates):
        t = parse_date(d)
        if t < shift_years(first, min_years):
            continue
        start = shift_years(t, -max_years)
        lo = bisect.bisect_left(dates, start.isoformat())
        window = [values[dates[j]] for j in range(lo, i + 1) if values.get(dates[j]) is not None]
        if len(window) < min_obs:
            continue
        cur = values[d]
        cnt = sum(1 for v in window if v <= cur)
        pct = 100.0 * cnt / len(window)
        out[d] = 100.0 - pct if invert else pct
    return out


def drawdown_3y_series(prices: Dict[str, float]) -> Dict[str, float]:
    """回撤_t = 1 - 价格_t / 过去 3 个自然年最高价_t；至少需要 3 年价格历史。"""
    dates = sorted(prices)
    out: Dict[str, float] = {}
    if not dates:
        return out
    first = parse_date(dates[0])
    for i, d in enumerate(dates):
        t = parse_date(d)
        if t < shift_years(first, 3):
            continue
        start = shift_years(t, -3)
        lo = bisect.bisect_left(dates, start.isoformat())
        window = [prices[dates[j]] for j in range(lo, i + 1) if prices.get(dates[j]) is not None]
        if not window:
            continue
        mx = max(window)
        if mx <= 0:
            continue
        out[d] = 1.0 - prices[d] / mx
    return out


def sma_series(prices: Dict[str, float], window: int) -> Dict[str, float]:
    """该席位自身日线序列的简单移动平均（需要 window 个有效观测）。"""
    dates = sorted(d for d in prices if prices.get(d) is not None)
    out: Dict[str, float] = {}
    for i in range(window - 1, len(dates)):
        vals = [prices[dates[j]] for j in range(i - window + 1, i + 1)]
        out[dates[i]] = sum(vals) / window
    return out


# ---------------------------------------------------------------------------
# 数据加载
# ---------------------------------------------------------------------------

class MarketData:
    def __init__(self, raw_dir: str):
        self.raw_dir = raw_dir
        self.gaps: List[dict] = []
        self._load()

    def _read_csv(self, name: str) -> List[dict]:
        path = os.path.join(self.raw_dir, name)
        with open(path, encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    def _load(self) -> None:
        levels_rows = self._read_csv("raw_levels.csv")
        # 交易日历：以中证 H00300 全收益有值的日期为准
        self.calendar = sorted(
            r["date"] for r in levels_rows if _clean_float(r.get("H00300_total_return", "")) is not None
        )
        cal_set = set(self.calendar)

        self.levels: Dict[str, Dict[str, float]] = {asset: {} for asset in ASSET_SPECS}
        self.prices: Dict[str, Dict[str, float]] = {asset: {} for asset in ASSET_SPECS}
        self.drawdowns: Dict[str, Dict[str, float]] = {}
        for asset, spec in ASSET_SPECS.items():
            rc = spec["return_col"]
            pc = spec["price_col"]
            for r in levels_rows:
                d = r["date"]
                if d not in cal_set:
                    continue
                rv = _clean_float(r.get(rc, ""))
                if rv is not None:
                    self.levels[asset][d] = rv
                pv = _clean_float(r.get(pc, ""))
                if pv is not None:
                    self.prices[asset][d] = pv

        # 中证 PE：对齐全收益指数交易日历；非交易日行剔除并记录
        pe_rows = self._read_csv("raw_valuation_pe_ttm.csv")
        pe_aligned = {a: {} for a in ASSET_SPECS}
        pe_non_trading = 0
        pe_missing_trading = 0
        pe_dates = set()
        for r in pe_rows:
            d = r["date"]
            pe_dates.add(d)
            if d not in cal_set:
                pe_non_trading += 1
                continue
            for asset, spec in ASSET_SPECS.items():
                col = spec.get("pe_col")
                if not col:
                    continue
                v = _clean_float(r.get(col, ""))
                if v is not None:
                    pe_aligned[asset][d] = v
        for d in self.calendar:
            if d < "2018-01-02" or d > "2026-12-22":
                continue
            if d not in pe_dates:
                pe_missing_trading += 1
        self.pe = pe_aligned
        self.data_notes = {
            "pe_raw_rows": len(pe_rows),
            "pe_non_trading_rows_removed": pe_non_trading,
            "pe_trading_days_in_range": sum(1 for d in self.calendar if "2018-01-02" <= d <= "2026-12-22"),
            "pe_missing_trading_days_after_align": pe_missing_trading,
        }
        if pe_non_trading:
            self.gaps.append({
                "item": "中证 PE_TTM 非交易日行",
                "period": "2018-01-02～2026-12-22",
                "detail": f"原始 {len(pe_rows)} 行含 {pe_non_trading} 个非中证交易日行；已按 H00300 交易日历剔除，未插值。对齐后缺失交易日 {pe_missing_trading} 日。",
                "impact": "分位窗口只使用交易日观测。",
            })

        # 周期 PB（申万口径组合）
        pb_rows = self._read_csv("raw_valuation_period_composite_sw.csv")
        self.pb = {"cycle": {}}
        for r in pb_rows:
            d = r["date"]
            if d not in cal_set:
                continue
            v = _clean_float(r.get("period_composite_PB", ""))
            if v is not None:
                self.pb["cycle"][d] = v

        # 10 年国债收益率：对齐交易日历
        yield_rows = self._read_csv("raw_yield_10y.csv")
        self.yield_10y: Dict[str, float] = {}
        for r in yield_rows:
            d = r["date"]
            if d not in cal_set:
                continue
            v = _clean_float(r.get("china_10y_yield_pct", ""))
            if v is not None:
                self.yield_10y[d] = v
        missing_yield = [d for d in self.calendar if d >= "2005-01-04" and d not in self.yield_10y]
        if missing_yield:
            self.gaps.append({
                "item": "10 年国债收益率缺失交易日",
                "period": ",".join(missing_yield[:5]),
                "detail": f"对齐中证交易日后缺失 {len(missing_yield)} 日（2018-06-18），当日不参与分位窗口；本回测起点 2021-01-04 之后无缺失。",
                "impact": "分位窗口跳过该日，不插值。",
            })

        # 回撤与均线
        for asset in ASSET_SPECS:
            self.drawdowns[asset] = drawdown_3y_series(self.prices[asset])
        self.ma60 = {a: sma_series(self.prices[a], 60) for a in ASSET_SPECS}
        self.ma99 = {a: sma_series(self.prices[a], 99) for a in ASSET_SPECS}

        # 分位（便宜度，统一越低越便宜）
        self.cheapness: Dict[str, Dict[str, float]] = {}
        self.cheapness["hs300"] = percentile_series(self.pe["hs300"], invert=False)
        self.cheapness["zz1000"] = percentile_series(self.pe["zz1000"], invert=False)
        self.cheapness["hongli"] = percentile_series(self.pe["hongli"], invert=False)
        self.cheapness["cycle"] = percentile_series(self.pe["cycle"], invert=False)  # PE 替代
        self.cheapness["cycle_pb"] = percentile_series(self.pb["cycle"], invert=False)  # PB 主指标
        self.cheapness["bond"] = percentile_series(self.yield_10y, invert=True)
        self.cheapness["growth_dd"] = percentile_series(self.drawdowns["growth"], invert=True)
        self.cheapness["hongli_dd"] = percentile_series(self.drawdowns["hongli"], invert=True)
        self.cheapness["cycle_dd"] = percentile_series(self.drawdowns["cycle"], invert=True)
        self.cheapness["hs300_dd"] = percentile_series(self.drawdowns["hs300"], invert=True)
        self.cheapness["zz1000_dd"] = percentile_series(self.drawdowns["zz1000"], invert=True)

        # 回测区间交易日
        self.backtest_dates = [d for d in self.calendar if BACKTEST_START <= d <= BACKTEST_END]

    def month_first_dates(self, start: str, end: str) -> List[str]:
        months: Dict[str, str] = {}
        for d in self.calendar:
            if d < start or d > end:
                continue
            months.setdefault(d[:7], d)
        return [months[m] for m in sorted(months)]

    def month_end_dates(self, start: str, end: str) -> List[str]:
        months: Dict[str, str] = {}
        for d in self.calendar:
            if d < start or d > end:
                continue
            months[d[:7]] = d
        return [months[m] for m in sorted(months)]

    def indicator(self, asset: str, date: str, held: Optional[set] = None) -> Optional[dict]:
        """返回某品种当日便宜度（统一低=便宜）及口径标注。"""
        if asset == "hs300":
            v = self.cheapness["hs300"].get(date)
            if v is not None:
                return {"cheapness": v, "basis": "PE_TTM 5年分位", "substitute": False, "main": True}
            v = self.cheapness["hs300_dd"].get(date)
            if v is not None:
                return {"cheapness": v, "basis": "替代:3年回撤5年分位", "substitute": True, "main": False}
            return None
        if asset == "zz1000":
            v = self.cheapness["zz1000"].get(date)
            if v is not None:
                return {"cheapness": v, "basis": "PE_TTM 5年分位", "substitute": False, "main": True}
            v = self.cheapness["zz1000_dd"].get(date)
            if v is not None:
                return {"cheapness": v, "basis": "替代:3年回撤5年分位", "substitute": True, "main": False}
            return None
        if asset == "hongli":
            # 主指标股息率历史查不到；替代顺序 ① PE/PB（PB 缺，实际 PE_TTM）→ ② 3年回撤
            v = self.cheapness["hongli"].get(date)
            if v is not None:
                return {"cheapness": v, "basis": "替代:PE_TTM 5年分位", "substitute": True, "main": False}
            v = self.cheapness["hongli_dd"].get(date)
            if v is not None:
                return {"cheapness": v, "basis": "替代:3年回撤5年分位", "substitute": True, "main": False}
            return None
        if asset == "growth":
            # 主指标 PS/估值查不到；替代 3 年回撤（其分位需 3 年回撤历史）
            v = self.cheapness["growth_dd"].get(date)
            if v is not None:
                return {"cheapness": v, "basis": "替代:3年回撤5年分位", "substitute": True, "main": False}
            return None
        if asset == "cycle":
            # 主指标 PB（2024-12-13 起可算）；之前替代 ① PE_TTM → ② 3年回撤
            v = self.cheapness["cycle_pb"].get(date)
            if v is not None:
                return {"cheapness": v, "basis": "PB 5年分位", "substitute": False, "main": True}
            v = self.cheapness["cycle"].get(date)
            if v is not None:
                return {"cheapness": v, "basis": "替代:PE_TTM 5年分位", "substitute": True, "main": False}
            v = self.cheapness["cycle_dd"].get(date)
            if v is not None:
                return {"cheapness": v, "basis": "替代:3年回撤5年分位", "substitute": True, "main": False}
            return None
        if asset == "bond":
            v = self.cheapness["bond"].get(date)
            if v is not None:
                return {"cheapness": v, "basis": "10年收益率5年分位(高=便宜)", "substitute": False, "main": True}
            return None
        raise KeyError(asset)

    def ranking(self, date: str, held: Optional[set] = None) -> List[dict]:
        rows = []
        for asset, spec in ASSET_SPECS.items():
            ind = self.indicator(asset, date, held)
            if ind is None:
                continue
            rows.append({
                "asset": asset,
                "name": spec["name"],
                "code_order": spec["code_order"],
                "cheapness": ind["cheapness"],
                "basis": ind["basis"],
                "substitute": ind["substitute"],
                "main": ind["main"],
                "held": bool(held and asset in held),
            })
        rows.sort(key=lambda r: (
            r["cheapness"],
            r["cheapness"],  # 主指标分位更低优先（同值时等价兜底）
            0 if r["held"] else 1,  # 维持原持有
            r["code_order"],
        ))
        return rows


# ---------------------------------------------------------------------------
# 回测引擎
# ---------------------------------------------------------------------------

@dataclass
class Position:
    asset: str
    units: float = 0.0
    cost_total: float = 0.0
    state: str = "ACTIVE"  # ACTIVE / WAIT_ADDON / WAIT_60_NOADDON / IN_ADDON_WINDOW / POST_ADDON_30
    sell_half_date: Optional[str] = None
    days_since_sell_half: int = 0
    addon_date: Optional[str] = None
    addon_price: Optional[float] = None
    days_since_addon: int = 0
    half_sold_35: bool = False
    total_bought: float = 0.0
    total_sold: float = 0.0
    realized_pnl: float = 0.0
    buy_count: int = 0
    sell_count: int = 0
    first_buy_date: Optional[str] = None

    def avg_cost(self) -> Optional[float]:
        if self.units <= 1e-12:
            return None
        return self.cost_total / self.units


class Backtest:
    def __init__(self, data: MarketData):
        self.data = data
        self.a_cash = INITIAL_A_BUDGET
        self.other_cash = OTHER_CASH
        self.slots: List[Optional[Position]] = [None, None, None, None]
        self.seats_initialized = False
        self.current_tier = 0
        self.events: List[dict] = []
        self.trades: List[dict] = []
        self.daily: List[dict] = []
        self.monthly_checks: List[dict] = []
        self.counters: Dict[str, int] = {
            "trigger_100pct_half_sell": 0,
            "addon_15d_ma60_break": 0,
            "no_addon_15d_expired": 0,
            "addon_30d_ma99_full_sell": 0,
            "addon_30d_35pct_half_sell": 0,
            "addon_30d_no_trigger_expired": 0,
            "addon_30d_35_then_expired": 0,
            "remaining_ma60_full_sell_no_addon": 0,
            "remaining_ma60_full_sell_after_addon_within_30d": 0,
            "remaining_ma60_full_sell_post_30d": 0,
            "same_day_multi_condition": 0,
            "refill_events": 0,
            "staircase_build_events": 0,
            "staircase_add_events": 0,
            "full_clear_events": 0,
        }
        self.contrib: Dict[str, float] = {a: 0.0 for a in ASSET_SPECS}
        self.per_asset: Dict[str, dict] = {
            a: {
                "name": spec["name"],
                "total_bought": 0.0,
                "total_sold": 0.0,
                "realized_pnl": 0.0,
                "buy_count": 0,
                "sell_count": 0,
                "contribution_pp": 0.0,
                "first_buy": None,
                "last_sell": None,
                "clears": 0,
            }
            for a, spec in ASSET_SPECS.items()
        }
        self.held_since: Dict[str, str] = {}
        self._prev_prices: Dict[str, float] = {}
        self._prev_a_budget: Optional[float] = None
        self._prev_units: Dict[str, float] = {a: 0.0 for a in ASSET_SPECS}
        self.leg_twr = 1.0  # A 腿（风险资产组合）时间加权净值
        self.counterfactual_cash_in_leg = INITIAL_A_BUDGET  # 若 A 预算内现金也按 A 腿日收益投资
        self.leg_prev_value = 0.0

    # ---- 记账 ----
    def position_value(self, prices: Dict[str, float]) -> float:
        total = 0.0
        for pos in self.slots:
            if pos is not None and pos.units > 0:
                total += pos.units * prices[pos.asset]
        return total

    def total_nav(self, prices: Dict[str, float]) -> float:
        return self.a_cash + self.other_cash + self.position_value(prices)

    def held_assets(self) -> set:
        return {p.asset for p in self.slots if p is not None and p.units > 1e-12}

    def _record_trade(self, date: str, asset: str, side: str, amount: float, price: float,
                      reason: str, units: Optional[float] = None) -> None:
        self.trades.append({
            "date": date,
            "asset": asset,
            "name": ASSET_SPECS[asset]["name"],
            "side": side,
            "amount": round(amount, 6),
            "price": round(price, 6),
            "units": round(units if units is not None else (amount / price if price else 0.0), 10),
            "reason": reason,
        })

    def _buy(self, date: str, pos: Position, amount: float, price: float, reason: str) -> float:
        amount = max(0.0, amount)
        amount = min(amount, self.a_cash)
        amount *= (1.0 - TRANSACTION_COST)
        if amount <= 1e-9:
            return 0.0
        units = amount / price
        pos.units += units
        pos.cost_total += amount
        pos.total_bought += amount
        pos.buy_count += 1
        if pos.first_buy_date is None:
            pos.first_buy_date = date
        self.a_cash -= amount
        self.per_asset[pos.asset]["total_bought"] += amount
        self.per_asset[pos.asset]["buy_count"] += 1
        if self.per_asset[pos.asset]["first_buy"] is None:
            self.per_asset[pos.asset]["first_buy"] = date
        self._record_trade(date, pos.asset, "BUY", amount, price, reason, units)
        return amount

    def _sell(self, date: str, pos: Position, fraction: float, price: float, reason: str) -> float:
        if pos.units <= 1e-12:
            return 0.0
        fraction = min(1.0, max(0.0, fraction))
        units_sold = pos.units * fraction
        proceeds = units_sold * price * (1.0 - TRANSACTION_COST)
        cost_removed = pos.cost_total * fraction
        realized = proceeds - cost_removed
        pos.units -= units_sold
        pos.cost_total -= cost_removed
        if pos.units <= 1e-12 or fraction >= 1.0 - 1e-12:
            pos.units = 0.0
            pos.cost_total = 0.0
        pos.total_sold += proceeds
        pos.realized_pnl += realized
        pos.sell_count += 1
        self.a_cash += proceeds
        self.per_asset[pos.asset]["total_sold"] += proceeds
        self.per_asset[pos.asset]["realized_pnl"] += realized
        self.per_asset[pos.asset]["sell_count"] += 1
        self.per_asset[pos.asset]["last_sell"] = date
        self._record_trade(date, pos.asset, "SELL", proceeds, price, reason, units_sold)
        return proceeds

    def _clear_slot(self, idx: int, date: str, reason: str) -> None:
        pos = self.slots[idx]
        if pos is None:
            return
        asset = pos.asset
        self.counters["full_clear_events"] += 1
        self.per_asset[asset]["clears"] += 1
        self.events.append({
            "date": date,
            "type": "full_clear",
            "asset": asset,
            "name": ASSET_SPECS[asset]["name"],
            "reason": reason,
            "realized_pnl": round(pos.realized_pnl, 6),
            "total_sold": round(pos.total_sold, 6),
        })
        self.slots[idx] = None
        self.held_since.pop(asset, None)

    # ---- 月度：阶梯与补位 ----
    def _month_first_routine(self, date: str, prices: Dict[str, float]) -> None:
        rank = self.data.ranking(date, self.held_assets())
        avail = rank
        top4 = avail[:4]
        avg = sum(x["cheapness"] for x in top4) / len(top4) if top4 else None
        mixed = any(x["substitute"] for x in top4) if top4 else False
        triggered = 0
        if avg is not None:
            for threshold, tier in TIER_THRESHOLDS:
                if avg <= threshold + 1e-9:
                    triggered = tier
                    break
        new_tier = max(self.current_tier, triggered)
        total_nav = self.total_nav(prices)
        check = {
            "date": date,
            "rankable_assets": [x["asset"] for x in avail],
            "top4": [
                {"asset": x["asset"], "name": x["name"], "cheapness": round(x["cheapness"], 4),
                 "basis": x["basis"], "substitute": x["substitute"]}
                for x in top4
            ],
            "avg_cheapness": round(avg, 4) if avg is not None else None,
            "mixed_basis": mixed,
            "triggered_tier": triggered,
            "new_tier": new_tier,
            "actions": [],
        }

        if not self.seats_initialized:
            if new_tier > 0 and top4:
                chosen = top4[:min(4, len(top4))]
                for i, item in enumerate(chosen):
                    self.slots[i] = Position(asset=item["asset"])
                    self.held_since[item["asset"]] = date
                self.seats_initialized = True
                self.current_tier = new_tier
                self.counters["staircase_build_events"] += 1
                target_each = CUM_WEIGHTS[new_tier] * total_nav
                for i, item in enumerate(chosen):
                    bought = self._buy(date, self.slots[i], target_each, prices[item["asset"]],
                                       f"首次建仓-档位{new_tier}")
                    check["actions"].append({"type": "build", "asset": item["asset"],
                                             "target": round(target_each, 4),
                                             "bought": round(bought, 4)})
                self.events.append({
                    "date": date,
                    "type": "staircase_build",
                    "tier": new_tier,
                    "avg_cheapness": round(avg, 4) if avg is not None else None,
                    "mixed_basis": mixed,
                    "assets": [x["asset"] for x in chosen],
                    "target_each": round(target_each, 4),
                })
            else:
                self.monthly_checks.append(check)
                return

        # 已有席位：先补空席（清仓后的空席/早期可排名不足留下的空席）至当前档位目标
        refilled_indices = set()
        if new_tier > 0:
            target_each = CUM_WEIGHTS[new_tier] * total_nav
            held_now = self.held_assets()
            unheld = [x for x in avail if x["asset"] not in held_now]
            for idx, slot in enumerate(self.slots):
                if slot is not None:
                    continue
                if not unheld:
                    break
                item = unheld.pop(0)
                amount = min(target_each, self.a_cash)
                if amount <= 1e-9:
                    break
                pos = Position(asset=item["asset"])
                self.slots[idx] = pos
                self.held_since[item["asset"]] = date
                bought = self._buy(date, pos, amount, prices[item["asset"]], "补位/填空席")
                refilled_indices.add(idx)
                self.counters["refill_events"] += 1
                check["actions"].append({"type": "refill", "asset": item["asset"],
                                         "target": round(target_each, 4), "bought": round(bought, 4)})
                self.events.append({
                    "date": date,
                    "type": "refill",
                    "asset": item["asset"],
                    "name": ASSET_SPECS[item["asset"]]["name"],
                    "target": round(target_each, 4),
                    "bought": round(bought, 4),
                })

        # 再按阶梯升级：给已有非空席位等额加仓（新补入席位已按新档位目标买入）
        if new_tier > self.current_tier:
            inc = CUM_WEIGHTS[new_tier] - CUM_WEIGHTS[self.current_tier]
            add_each = inc * total_nav
            for idx, pos in enumerate(self.slots):
                if idx in refilled_indices:
                    continue
                if pos is None or pos.units <= 1e-12:
                    continue
                bought = self._buy(date, pos, add_each, prices[pos.asset], f"阶梯加仓-档位{new_tier}")
                self.counters["staircase_add_events"] += 1
                check["actions"].append({"type": "staircase_add", "asset": pos.asset,
                                         "target": round(add_each, 4), "bought": round(bought, 4)})
            self.events.append({
                "date": date,
                "type": "staircase_add",
                "from_tier": self.current_tier,
                "to_tier": new_tier,
                "add_each": round(add_each, 4),
                "assets": [p.asset for p in self.slots if p is not None and p.units > 1e-12],
            })
            self.current_tier = new_tier
        else:
            self.current_tier = new_tier

        self.monthly_checks.append(check)

    # ---- 日度：+100% 卖出阶梯 ----
    def _daily_sell_routine(self, date: str, prices: Dict[str, float]) -> None:
        for idx, pos in enumerate(list(self.slots)):
            if pos is None or pos.units <= 1e-12:
                continue
            asset = pos.asset
            px = prices[asset]
            m60 = self.data.ma60[asset].get(date)
            m99 = self.data.ma99[asset].get(date)
            avg_cost = pos.avg_cost()
            if avg_cost is None:
                continue

            if pos.state == "ACTIVE":
                if px >= avg_cost * 2.0 - 1e-12:
                    self._sell(date, pos, 0.5, px, "牛市+100%卖一半")
                    pos.state = "WAIT_ADDON"
                    pos.sell_half_date = date
                    pos.days_since_sell_half = 0
                    self.counters["trigger_100pct_half_sell"] += 1
                    self.events.append({
                        "date": date, "type": "trigger_100pct", "asset": asset,
                        "name": ASSET_SPECS[asset]["name"], "price": round(px, 6),
                        "avg_cost": round(avg_cost, 6),
                    })

            elif pos.state == "WAIT_ADDON":
                pos.days_since_sell_half += 1
                cond60 = m60 is not None and px < m60 - 1e-12
                if cond60:
                    cur_mv = pos.units * px
                    want = 0.20 * cur_mv
                    bought = self._buy(date, pos, want, px, "卖出后15日内破60日线加仓20%")
                    pos.addon_price = px
                    pos.addon_date = date
                    pos.days_since_addon = 0
                    pos.state = "IN_ADDON_WINDOW"
                    self.counters["addon_15d_ma60_break"] += 1
                    self.events.append({
                        "date": date, "type": "addon_20pct", "asset": asset,
                        "name": ASSET_SPECS[asset]["name"], "price": round(px, 6),
                        "bought": round(bought, 4), "day_after_sell": pos.days_since_sell_half,
                    })
                elif pos.days_since_sell_half >= 15:
                    pos.state = "WAIT_60_NOADDON"
                    self.counters["no_addon_15d_expired"] += 1
                    self.events.append({
                        "date": date, "type": "no_addon_15d_expired", "asset": asset,
                        "name": ASSET_SPECS[asset]["name"],
                    })

            elif pos.state == "WAIT_60_NOADDON":
                cond60 = m60 is not None and px < m60 - 1e-12
                if cond60:
                    self._sell(date, pos, 1.0, px, "剩余仓位破60日线卖完(未加仓)")
                    self.counters["remaining_ma60_full_sell_no_addon"] += 1
                    self._clear_slot(idx, date, "未加仓-破60日线卖完")

            elif pos.state == "IN_ADDON_WINDOW":
                pos.days_since_addon += 1
                cond99 = m99 is not None and px < m99 - 1e-12
                cond60 = m60 is not None and px < m60 - 1e-12
                cond35 = (not pos.half_sold_35) and pos.addon_price is not None and px >= pos.addon_price * 1.35 - 1e-12
                within30 = pos.days_since_addon <= 30
                conds = sum(1 for c in (cond99, cond60, cond35) if c)
                if within30 and conds > 1:
                    self.counters["same_day_multi_condition"] += 1
                if within30 and cond99:
                    self._sell(date, pos, 1.0, px, "加仓后30日内跌破99日线全卖")
                    self.counters["addon_30d_ma99_full_sell"] += 1
                    self._clear_slot(idx, date, "加仓后30日内跌破99日线全卖")
                elif within30 and cond60:
                    self._sell(date, pos, 1.0, px, "加仓后30日内破60日线卖完")
                    self.counters["remaining_ma60_full_sell_after_addon_within_30d"] += 1
                    self._clear_slot(idx, date, "加仓后30日内破60日线卖完")
                elif within30 and cond35:
                    self._sell(date, pos, 0.5, px, "加仓后30日内相对加仓价涨35%卖50%")
                    pos.half_sold_35 = True
                    self.counters["addon_30d_35pct_half_sell"] += 1
                    self.events.append({
                        "date": date, "type": "sell_35pct_half", "asset": asset,
                        "name": ASSET_SPECS[asset]["name"], "price": round(px, 6),
                        "addon_price": round(pos.addon_price, 6) if pos.addon_price else None,
                        "day_after_addon": pos.days_since_addon,
                    })
                    if pos.days_since_addon >= 30:
                        pos.state = "POST_ADDON_30"
                        self.counters["addon_30d_35_then_expired"] += 1
                elif within30 and pos.days_since_addon >= 30:
                    pos.state = "POST_ADDON_30"
                    self.counters["addon_30d_no_trigger_expired"] += 1
                    self.events.append({
                        "date": date, "type": "addon_30d_expired", "asset": asset,
                        "name": ASSET_SPECS[asset]["name"],
                    })
                elif not within30:
                    pos.state = "POST_ADDON_30"

            elif pos.state == "POST_ADDON_30":
                cond60 = m60 is not None and px < m60 - 1e-12
                if cond60:
                    self._sell(date, pos, 1.0, px, "剩余仓位破60日线卖完(加仓30日后)")
                    self.counters["remaining_ma60_full_sell_post_30d"] += 1
                    self._clear_slot(idx, date, "剩余仓位破60日线卖完(加仓30日后)")

    # ---- 主循环 ----
    def run(self) -> None:
        dates = self.data.backtest_dates
        month_first = set(self.data.month_first_dates(BACKTEST_START, BACKTEST_END))
        for date in dates:
            prices = {a: self.data.levels[a].get(date) for a in ASSET_SPECS}
            for a, px in prices.items():
                if px is None:
                    raise ValueError(f"缺少 {a} 在 {date} 的价格/净值")
            a_budget_prev = self._prev_a_budget
            # 归因与 A 腿 TWR：用上一交易日收盘持仓 × 当日价格变动 / 上一日 A 预算
            if a_budget_prev and a_budget_prev > 0:
                for asset in ASSET_SPECS:
                    units_prev = self._prev_units.get(asset, 0.0)
                    if units_prev > 0 and asset in self._prev_prices:
                        contrib = units_prev * (prices[asset] - self._prev_prices[asset]) / a_budget_prev
                        self.contrib[asset] += contrib
                        self.per_asset[asset]["contribution_pp"] += contrib * 100.0
            if self._prev_a_budget is not None:
                # 上一交易日已建仓的 A 腿市值
                leg_prev_value = sum(
                    self._prev_units.get(a, 0.0) * self._prev_prices.get(a, prices[a])
                    for a in ASSET_SPECS
                )
                if leg_prev_value > 1e-12:
                    leg_change = sum(
                        self._prev_units.get(a, 0.0) * (prices[a] - self._prev_prices[a])
                        for a in ASSET_SPECS
                    )
                    leg_ret = leg_change / leg_prev_value
                    self.leg_twr *= (1.0 + leg_ret)
                    self.counterfactual_cash_in_leg *= (1.0 + leg_ret)

            # 月度（月初第一个交易日收盘后）：阶梯与补位
            if date in month_first:
                self._month_first_routine(date, prices)

            # 日度卖出阶梯
            self._daily_sell_routine(date, prices)

            pos_val = self.position_value(prices)
            a_budget = self.a_cash + pos_val
            total_nav = a_budget + self.other_cash
            self.daily.append({
                "date": date,
                "a_budget": round(a_budget, 6),
                "a_leg": round(pos_val, 6),
                "a_cash": round(self.a_cash, 6),
                "other_cash": round(self.other_cash, 6),
                "total_nav": round(total_nav, 6),
                "tier": self.current_tier,
                "a_leg_util_total": (pos_val / total_nav) if total_nav > 0 else 0.0,
                "a_leg_util_a_budget": (pos_val / a_budget) if a_budget > 0 else 0.0,
                "positions": {
                    p.asset: round(p.units * prices[p.asset], 4)
                    for p in self.slots if p is not None and p.units > 1e-12
                },
                "states": {
                    p.asset: p.state
                    for p in self.slots if p is not None and p.units > 1e-12
                },
            })
            self._prev_prices = prices
            self._prev_a_budget = a_budget
            self._prev_units = {
                p.asset: p.units for p in self.slots if p is not None
            }


# ---------------------------------------------------------------------------
# 指标计算与报告
# ---------------------------------------------------------------------------

def compute_drawdown(navs: List[float]) -> dict:
    peak = -1e18
    peak_idx = 0
    mdd = 0.0
    mdd_peak = 0
    mdd_trough = 0
    for i, v in enumerate(navs):
        if v > peak:
            peak = v
            peak_idx = i
        dd = v / peak - 1.0
        if dd < mdd:
            mdd = dd
            mdd_peak = peak_idx
            mdd_trough = i
    return {"mdd": mdd, "peak_idx": mdd_peak, "trough_idx": mdd_trough}


def annualized(start_val: float, end_val: float, years: float) -> float:
    if start_val <= 0 or years <= 0:
        return 0.0
    return (end_val / start_val) ** (1.0 / years) - 1.0


def rolling_five_year_windows(
    obs_dates: List[str],
    daily_dates: List[str],
    a_budgets: List[float],
    bench: List[float],
) -> List[dict]:
    """月末滚动 5 年窗口：年化 = (期末/期初)^(1/5) - 1；A < H00300 即 fail。"""
    idx_by_date = {d: i for i, d in enumerate(daily_dates)}
    obs = [d for d in obs_dates if d in idx_by_date]
    rolling = []
    for i in range(60, len(obs)):
        d_end = obs[i]
        d_base = obs[i - 60]
        ie = idx_by_date[d_end]
        ib = idx_by_date[d_base]
        a_ann = (a_budgets[ie] / a_budgets[ib]) ** (1.0 / 5.0) - 1.0
        b_ann = (bench[ie] / bench[ib]) ** (1.0 / 5.0) - 1.0
        rolling.append({
            "end_date": d_end,
            "base_date": d_base,
            "a_budget_ann_pct": round(a_ann * 100, 4),
            "h00300_ann_pct": round(b_ann * 100, 4),
            "diff_pp": round((a_ann - b_ann) * 100, 4),
            "verdict": "fail" if a_ann < b_ann else "pass",
        })
    return rolling


def analyze(data: MarketData, bt: Backtest) -> dict:
    daily = bt.daily
    dates = [d["date"] for d in daily]
    a_budgets = [d["a_budget"] for d in daily]
    totals = [d["total_nav"] for d in daily]
    a_legs = [d["a_leg"] for d in daily]
    a_cashes = [d["a_cash"] for d in daily]
    bench = [data.levels["hs300"][d] for d in dates]

    n_days = len(dates)
    total_years = (parse_date(dates[-1]) - parse_date(dates[0])).days / 365.25

    # 净值收益
    a_budget_total_return = a_budgets[-1] / a_budgets[0] - 1.0
    total_account_total_return = totals[-1] / totals[0] - 1.0
    bench_total_return = bench[-1] / bench[0] - 1.0
    a_budget_ann = annualized(a_budgets[0], a_budgets[-1], total_years)
    total_account_ann = annualized(totals[0], totals[-1], total_years)
    bench_ann = annualized(bench[0], bench[-1], total_years)

    # A 腿 TWR（仅风险资产组合，按上一交易日收盘持仓的当日收益复利）
    leg_twr = bt.leg_twr

    # 现金拖累 = A 腿 TWR 总收益 - A 预算总收益（正值=现金拖累/少赚；负值=现金缓冲/少亏）
    a_budget_geom = a_budgets[-1] / a_budgets[0] - 1.0
    leg_geom = leg_twr - 1.0
    cash_drag_cum = leg_geom - a_budget_geom
    a_budget_ann2 = annualized(a_budgets[0], a_budgets[-1], total_years)
    leg_ann = annualized(1.0, leg_twr, total_years)
    cash_drag_ann = leg_ann - a_budget_ann2
    cash_benefit_cum = a_budget_geom - leg_geom
    avg_a_cash_weight = sum(
        (d["a_cash"] / d["a_budget"]) for d in daily if d["a_budget"] > 0
    ) / n_days
    avg_total_cash_weight = sum(
        ((d["a_cash"] + d["other_cash"]) / d["total_nav"]) for d in daily if d["total_nav"] > 0
    ) / n_days

    # 最大回撤
    dd_ab = compute_drawdown(a_budgets)
    dd_total = compute_drawdown(totals)
    dd_bench = compute_drawdown(bench)

    # 分年
    years = sorted({d[:4] for d in dates})
    yearly = []
    prev_ab = a_budgets[0]
    prev_total = totals[0]
    prev_bench = bench[0]
    for y in years:
        idxs = [i for i, d in enumerate(dates) if d.startswith(y)]
        if not idxs:
            continue
        end_i = idxs[-1]
        yearly.append({
            "year": y,
            "start_date": dates[idxs[0]] if y == years[0] else dates[idxs[0] - 1] if idxs[0] > 0 else dates[0],
            "end_date": dates[end_i],
            "a_budget_return_pct": round((a_budgets[end_i] / prev_ab - 1.0) * 100, 4),
            "total_account_return_pct": round((totals[end_i] / prev_total - 1.0) * 100, 4),
            "h00300_return_pct": round((bench[end_i] / prev_bench - 1.0) * 100, 4),
        })
        prev_ab = a_budgets[end_i]
        prev_total = totals[end_i]
        prev_bench = bench[end_i]

    # 5 年滚动（月末观察）
    month_ends = data.month_end_dates(BACKTEST_START, BACKTEST_END)
    rolling = rolling_five_year_windows(month_ends, dates, a_budgets, bench)
    fail_windows = [w for w in rolling if w["verdict"] == "fail"]
    failure_verdict = {
        "criterion": "A 预算 5 年滚动年化收益率 < H00300 同期 5 年滚动年化收益率",
        "observation_count_N": len(rolling),
        "fail_window_count": len(fail_windows),
        "overall": "FAIL（触发失败判据）" if fail_windows else "未触发失败判据（不判成功）",
        "cash_yield_assumption_pct": CASH_ANNUAL_YIELD * 100.0,
        "cash_yield_gap_note": "v0.4 所需的现金/短债收益序列查不到；本版按 0% 记账，是 A 预算收益的保守下限。若现金收益>0，A 预算收益只会更高，本版 12 个 pass 不会变成 fail，因此“未触发失败判据”的结论对该缺口稳健；但收益绝对水平会被低估。",
        "windows": rolling,
    }

    # 换手
    total_bought = sum(t["amount"] for t in bt.trades if t["side"] == "BUY")
    total_sold = sum(t["amount"] for t in bt.trades if t["side"] == "SELL")
    avg_total_nav = sum(totals) / n_days
    avg_a_budget = sum(a_budgets) / n_days
    turnover = {
        "definition": "总买入+总卖出的一半 / 平均总资金 / 年数（年化单边换手，交易成本按 0）",
        "total_bought": round(total_bought, 4),
        "total_sold": round(total_sold, 4),
        "trade_count": len(bt.trades),
        "buy_count": sum(1 for t in bt.trades if t["side"] == "BUY"),
        "sell_count": sum(1 for t in bt.trades if t["side"] == "SELL"),
        "avg_total_nav": round(avg_total_nav, 4),
        "avg_a_budget": round(avg_a_budget, 4),
        "annualized_one_way_turnover_on_total": round(((total_bought + total_sold) / 2.0) / avg_total_nav / total_years, 4),
        "annualized_one_way_turnover_on_a_budget": round(((total_bought + total_sold) / 2.0) / avg_a_budget / total_years, 4),
        "total_traded_over_avg_total_nav_per_year": round((total_bought + total_sold) / avg_total_nav / total_years, 4),
    }

    # A 腿利用率
    util_total = [d["a_leg_util_total"] for d in daily]
    util_ab = [d["a_leg_util_a_budget"] for d in daily]
    tier_days = {}
    for d in daily:
        tier_days[str(d["tier"])] = tier_days.get(str(d["tier"]), 0) + 1
    utilization = {
        "a_leg_over_total_nav": {
            "avg_pct": round(sum(util_total) / n_days * 100, 4),
            "min_pct": round(min(util_total) * 100, 4),
            "max_pct": round(max(util_total) * 100, 4),
        },
        "a_leg_over_a_budget": {
            "avg_pct": round(sum(util_ab) / n_days * 100, 4),
            "min_pct": round(min(util_ab) * 100, 4),
            "max_pct": round(max(util_ab) * 100, 4),
        },
        "days_by_tier": tier_days,
        "first_build_date": next((e["date"] for e in bt.events if e["type"] == "staircase_build"), None),
    }

    # 分品种
    per_asset = {}
    for asset, spec in ASSET_SPECS.items():
        pa = bt.per_asset[asset]
        pos_val = 0.0
        unrealized = 0.0
        for p in bt.slots:
            if p is not None and p.asset == asset and p.units > 0:
                px = data.levels[asset][dates[-1]]
                pos_val += p.units * px
                unrealized += p.units * px - p.cost_total
        full_ret = data.levels[asset][dates[-1]] / data.levels[asset][dates[0]] - 1.0
        per_asset[asset] = {
            "name": spec["name"],
            "full_period_return_pct": round(full_ret * 100, 4),
            "total_bought": round(pa["total_bought"], 4),
            "total_sold": round(pa["total_sold"], 4),
            "realized_pnl": round(pa["realized_pnl"], 4),
            "unrealized_pnl": round(unrealized, 4),
            "end_position_value": round(pos_val, 4),
            "buy_count": pa["buy_count"],
            "sell_count": pa["sell_count"],
            "clear_count": pa["clears"],
            "first_buy": pa["first_buy"],
            "last_sell": pa["last_sell"],
            "contribution_pp_arithmetic": round(pa["contribution_pp"], 4),
        }

    # 月度检查摘要
    monthly_summary = []
    for c in bt.monthly_checks:
        monthly_summary.append({
            "date": c["date"],
            "avg_cheapness": c["avg_cheapness"],
            "mixed_basis": c["mixed_basis"],
            "triggered_tier": c["triggered_tier"],
            "new_tier": c["new_tier"],
            "top4": c["top4"],
            "actions": c["actions"],
        })

    result = {
        "meta": {
            "rule_source": "stockpassion 分支 trae/agent-3013e471a53ba114, commit 05f3dd4, docs/a_simulation_50_draft_v1.md (v0.4)",
            "backtest_start": dates[0],
            "backtest_end": dates[-1],
            "trading_days_N": n_days,
            "years": round(total_years, 4),
            "initial_total": INITIAL_TOTAL,
            "initial_a_budget": INITIAL_A_BUDGET,
            "other_cash": OTHER_CASH,
            "cash_yield_pct": CASH_ANNUAL_YIELD * 100,
            "transaction_cost_pct": TRANSACTION_COST * 100,
            "note": "单版本回测，未调参、未换样本、未调阈值。替代指标混用已标注“混合口径（含替代，非主指标）”。",
        },
        "summary": {
            "a_budget_total_return_pct": round(a_budget_total_return * 100, 4),
            "a_budget_annualized_pct": round(a_budget_ann * 100, 4),
            "total_account_total_return_pct": round(total_account_total_return * 100, 4),
            "total_account_annualized_pct": round(total_account_ann * 100, 4),
            "h00300_total_return_pct": round(bench_total_return * 100, 4),
            "h00300_annualized_pct": round(bench_ann * 100, 4),
            "cash_drag_definition": "现金拖累 = A 腿时间加权收益 − A 预算收益；正值=现金/未满仓拖累（少赚），负值=现金缓冲（少亏）",
            "a_budget_cash_drag_cumulative_pct": round(cash_drag_cum * 100, 4),
            "a_budget_cash_drag_annualized_pct": round(cash_drag_ann * 100, 4),
            "a_budget_minus_a_leg_twr_cumulative_pct": round(cash_benefit_cum * 100, 4),
            "a_leg_twr_cumulative_pct": round(leg_geom * 100, 4),
            "a_leg_twr_annualized_pct": round(leg_ann * 100, 4),
            "avg_a_cash_weight_in_a_budget_pct": round(avg_a_cash_weight * 100, 4),
            "avg_total_cash_weight_pct": round(avg_total_cash_weight * 100, 4),
        },
        "drawdown": {
            "a_budget": {
                "mdd_pct": round(dd_ab["mdd"] * 100, 4),
                "peak_date": dates[dd_ab["peak_idx"]],
                "trough_date": dates[dd_ab["trough_idx"]],
            },
            "total_account": {
                "mdd_pct": round(dd_total["mdd"] * 100, 4),
                "peak_date": dates[dd_total["peak_idx"]],
                "trough_date": dates[dd_total["trough_idx"]],
            },
            "h00300": {
                "mdd_pct": round(dd_bench["mdd"] * 100, 4),
                "peak_date": dates[dd_bench["peak_idx"]],
                "trough_date": dates[dd_bench["trough_idx"]],
            },
        },
        "yearly": yearly,
        "failure_criterion": failure_verdict,
        "sell_branch_counts": dict(bt.counters),
        "turnover": turnover,
        "utilization": utilization,
        "per_asset": per_asset,
        "monthly_checks": monthly_summary,
        "events": bt.events,
        "trades": bt.trades,
        "data_notes": data.data_notes,
        "data_gaps": data.gaps,
    }
    return result


def _compute_leg_twr(data: MarketData, bt: Backtest) -> float:
    """A 腿（风险资产组合）时间加权净值：按上一交易日收盘持仓的当日收益复利。"""
    dates = [d["date"] for d in bt.daily]
    units_prev = {a: 0.0 for a in ASSET_SPECS}
    prev_px = None
    twr = 1.0
    trade_by_date: Dict[str, List[dict]] = {}
    for t in bt.trades:
        trade_by_date.setdefault(t["date"], []).append(t)
    # 用与 run 相同的日度顺序：先日收益，再当日收盘交易
    # 重新模拟持仓数量（仅用于计算风险资产组合日收益）
    pos_units = {a: 0.0 for a in ASSET_SPECS}
    for i, d in enumerate(dates):
        px = {a: data.levels[a][d] for a in ASSET_SPECS}
        leg_prev = sum(pos_units[a] * prev_px[a] for a in ASSET_SPECS) if prev_px else 0.0
        if prev_px and leg_prev > 1e-12:
            leg_ret = sum(pos_units[a] * (px[a] - prev_px[a]) for a in ASSET_SPECS) / leg_prev
            twr *= (1.0 + leg_ret)
        # 应用当日交易（收盘价成交，不影响当日收益）
        for t in trade_by_date.get(d, []):
            if t["side"] == "BUY":
                pos_units[t["asset"]] += t["units"]
            else:
                pos_units[t["asset"]] -= t["units"]
        prev_px = px
    return twr


def render_markdown(result: dict) -> str:
    m = result["meta"]
    s = result["summary"]
    fc = result["failure_criterion"]
    dd = result["drawdown"]
    util = result["utilization"]
    to = result["turnover"]
    sc = result["sell_branch_counts"]

    def pct(x):
        return f"{x:+.2f}%"

    lines: List[str] = []
    lines.append("# 模拟盘 A 50% v0.4 历史回测 v1")
    lines.append("")
    lines.append(f"- 规则来源：`{m['rule_source']}`")
    lines.append(f"- 回测区间：{m['backtest_start']} ～ {m['backtest_end']}（{m['trading_days_N']} 个交易日，约 {m['years']} 年）")
    lines.append(f"- 性质：单版本历史回测；只跑一版、不调参、不换样本、不调阈值；不是规则卡，不构成上线依据。")
    lines.append(f"- 记账假设：交易成本 {m['transaction_cost_pct']:.1f}%；现金/短债收益 {m['cash_yield_pct']:.1f}%（v0.4 要求该数据但查不到，本版按 0% 记账，见缺口与口径说明）。")
    lines.append("")
    lines.append("## 结论先行（白话）")
    lines.append("")
    verdict = fc["overall"]
    lines.append(f"1. **失败判据结论：{verdict}**。判据是“A 预算 5 年滚动年化收益率 < 沪深300全收益 H00300 同期 5 年滚动年化收益率 即失败”；本版共有 **N={fc['observation_count_N']}** 个月末 5 年滚动观察窗口，其中 **{fc['fail_window_count']} 个 fail、{fc['observation_count_N']-fc['fail_window_count']} 个 pass**。")
    if fc["fail_window_count"] > 0:
        diffs = [w["diff_pp"] for w in fc["windows"]]
        lines.append(f"   - 跑输幅度（A 年化 − H00300 年化）：最差 {min(diffs):+.2f} 个百分点，最好 {max(diffs):+.2f} 个百分点，平均 {sum(diffs)/len(diffs):+.2f} 个百分点。")
    lines.append(f"2. **收益对比**：A 预算区间累计 {pct(s['a_budget_total_return_pct'])}（年化 {pct(s['a_budget_annualized_pct'])}），总模拟账户累计 {pct(s['total_account_total_return_pct'])}（年化 {pct(s['total_account_annualized_pct'])}），同期 H00300 累计 {pct(s['h00300_total_return_pct'])}（年化 {pct(s['h00300_annualized_pct'])}）。")
    lines.append(f"3. **A 腿利用率**：A 腿平均占总资金 {util['a_leg_over_total_nav']['avg_pct']:.2f}%（最低 {util['a_leg_over_total_nav']['min_pct']:.2f}%，最高 {util['a_leg_over_total_nav']['max_pct']:.2f}%）；平均占 A 预算 {util['a_leg_over_a_budget']['avg_pct']:.2f}%。首次建仓日：{util['first_build_date']}。")
    lines.append(f"4. **现金拖累**：现金拖累 = A 腿时间加权收益 − A 预算收益（正值=拖累/少赚，负值=现金缓冲/少亏）；本版累计 {pct(s['a_budget_cash_drag_cumulative_pct'])}（年化 {pct(s['a_budget_cash_drag_annualized_pct'])}），即 A 预算比“A 腿始终满仓”{'少赚' if s['a_budget_cash_drag_cumulative_pct'] > 0 else '少亏'} {abs(s['a_budget_cash_drag_cumulative_pct']):.2f} 个百分点。A 预算内现金平均权重 {s['avg_a_cash_weight_in_a_budget_pct']:.2f}%，全账户现金平均权重 {s['avg_total_cash_weight_pct']:.2f}%。")
    lines.append(f"5. **最大回撤**：A 预算 {dd['a_budget']['mdd_pct']:.2f}%（{dd['a_budget']['peak_date']} → {dd['a_budget']['trough_date']}）；总模拟账户 {dd['total_account']['mdd_pct']:.2f}%；H00300 {dd['h00300']['mdd_pct']:.2f}%。")
    lines.append(f"6. **这意味着什么**：在“现金收益按 0% 记账”的保守口径下，结论如上；由于现金/短债收益、交易成本、2010-2017 估值等数据查不到，这不是对 v0.4 完整数据条件下的终局判定，也不能据此调参或上线。")
    lines.append("")
    lines.append("> 样本量提示：5 年滚动观察窗口 N=12（<30），按团队规范仅作案例、不可用于调参；失败判据按 v0.4 照常逐条给出 pass/fail。")
    lines.append("")
    lines.append("## 1. 失败判据逐条 pass/fail（5 年滚动，月末观察）")
    lines.append("")
    lines.append("| 窗口 | 期末日 | 基期日 | A 预算年化 | H00300 年化 | 差（百分点） | 判定 |")
    lines.append("|---|---|---|---:|---:|---:|---|")
    for w in fc["windows"]:
        lines.append(f"| {w['base_date']}～{w['end_date']} | {w['end_date']} | {w['base_date']} | {w['a_budget_ann_pct']:+.2f}% | {w['h00300_ann_pct']:+.2f}% | {w['diff_pp']:+.2f} | {w['verdict']} |")
    lines.append("")
    lines.append(f"- 判定口径：年化 = `(期末/期初)^(1/5) - 1`；按月末收盘观察；A 按 A 预算口径（A 腿 + 归属 A 的 A 外现金，本版现金收益按 0%）。")
    lines.append(f"- 只判失败不判成功：{'触发失败判据' if fc['fail_window_count'] else '未触发失败判据，不宣布成功'}。")
    lines.append(f"- **现金收益缺口影响**：{fc['cash_yield_gap_note']}")
    lines.append("")
    lines.append("## 2. 分年收益")
    lines.append("")
    lines.append("| 年份 | 区间 | A 预算 | 总模拟账户 | H00300 全收益 | A 预算 − H00300（百分点） |")
    lines.append("|---|---|---:|---:|---:|---:|")
    for y in result["yearly"]:
        diff = y["a_budget_return_pct"] - y["h00300_return_pct"]
        lines.append(f"| {y['year']} | {y['start_date']}～{y['end_date']} | {y['a_budget_return_pct']:+.2f}% | {y['total_account_return_pct']:+.2f}% | {y['h00300_return_pct']:+.2f}% | {diff:+.2f} |")
    lines.append("")
    lines.append("## 3. 分品种收益与贡献")
    lines.append("")
    lines.append("| 品种 | 区间涨跌 | 买入总额 | 卖出总额 | 已实现盈亏 | 期末持仓 | 未实现盈亏 | 买/卖次数 | 清仓次数 | 对 A 预算日度算术贡献（pp） |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for a, v in result["per_asset"].items():
        lines.append(f"| {v['name']} | {v['full_period_return_pct']:+.2f}% | {v['total_bought']:.2f} | {v['total_sold']:.2f} | {v['realized_pnl']:+.2f} | {v['end_position_value']:.2f} | {v['unrealized_pnl']:+.2f} | {v['buy_count']}/{v['sell_count']} | {v['clear_count']} | {v['contribution_pp_arithmetic']:+.2f} |")
    lines.append("")
    lines.append("> 注：区间涨跌为各品种在回测区间的自身序列涨跌；成长/周期为价格指数（不含分红），沪深300/中证1000/红利为全收益指数，国债为合成总回报净值。贡献为日度算术贡献加总，不等于复利收益拆分。")
    lines.append("")
    lines.append("## 4. 卖出规则各分支触发次数")
    lines.append("")
    lines.append("| 分支 | 次数 |")
    lines.append("|---|---:|")
    labels = [
        ("trigger_100pct_half_sell", "步骤1：+100% 卖一半"),
        ("addon_15d_ma60_break", "步骤2：卖出后 15 个交易日内破 60 日线加仓 20%"),
        ("no_addon_15d_expired", "步骤2-未触发：15 日内未破 60 日线（不加仓）"),
        ("addon_30d_ma99_full_sell", "步骤3：加仓后 30 日内跌破 99 日线全卖"),
        ("addon_30d_35pct_half_sell", "步骤4：加仓后 30 日内相对加仓价涨 35% 卖 50%"),
        ("addon_30d_no_trigger_expired", "步骤6：加仓后 30 日内未触发 99 日线/35%（转步骤5 破 60 日线卖完）"),
        ("addon_30d_35_then_expired", "加仓后 30 日内触发过 35% 卖 50%，30 日到期仍未全卖（转步骤5）"),
        ("remaining_ma60_full_sell_no_addon", "步骤5/7：未加仓，剩余仓位破 60 日线卖完"),
        ("remaining_ma60_full_sell_after_addon_within_30d", "步骤5：加仓后 30 日内破 60 日线卖完"),
        ("remaining_ma60_full_sell_post_30d", "步骤5：加仓 30 日后剩余仓位破 60 日线卖完"),
        ("same_day_multi_condition", "同日多条件（按 99 全卖 > 破60卖完 > 涨35%卖50% 优先级执行）"),
        ("refill_events", "清仓后次月第一个交易日补位/填空席次数"),
        ("full_clear_events", "全部清仓次数"),
    ]
    for k, label in labels:
        lines.append(f"| {label} | {sc.get(k, 0)} |")
    lines.append("")
    lines.append("> 说明：本版 4 个持仓（红利、周期、沪深300、中证1000）自建仓至期末均未出现收盘价 ≥ 加权平均成本×2，因此 +100% 卖出阶梯一次也没有触发；12 笔交易全部是建仓/阶梯加仓买入，卖出与补位均为 0 次。")
    lines.append("")
    lines.append("## 5. 换手、回撤、A 腿利用率、现金拖累")
    lines.append("")
    lines.append(f"- **换手**：买入总额 {to['total_bought']:.2f}、卖出总额 {to['total_sold']:.2f}，总交易 {to['trade_count']} 笔（买 {to['buy_count']} / 卖 {to['sell_count']}）；平均总资金 {to['avg_total_nav']:.2f}；年化单边换手（按总资金）{to['annualized_one_way_turnover_on_total']:.2f} 倍，按 A 预算 {to['annualized_one_way_turnover_on_a_budget']:.2f} 倍。口径：{to['definition']}。")
    lines.append(f"- **最大回撤**：A 预算 {dd['a_budget']['mdd_pct']:.2f}%（{dd['a_budget']['peak_date']}→{dd['a_budget']['trough_date']}）；总模拟账户 {dd['total_account']['mdd_pct']:.2f}%（{dd['total_account']['peak_date']}→{dd['total_account']['trough_date']}）；H00300 {dd['h00300']['mdd_pct']:.2f}%（{dd['h00300']['peak_date']}→{dd['h00300']['trough_date']}）。")
    lines.append(f"- **A 腿利用率**：占总资金平均 {util['a_leg_over_total_nav']['avg_pct']:.2f}%（范围 {util['a_leg_over_total_nav']['min_pct']:.2f}%～{util['a_leg_over_total_nav']['max_pct']:.2f}%）；占 A 预算平均 {util['a_leg_over_a_budget']['avg_pct']:.2f}%（范围 {util['a_leg_over_a_budget']['min_pct']:.2f}%～{util['a_leg_over_a_budget']['max_pct']:.2f}%）；各档位天数 {util['days_by_tier']}。")
    lines.append(f"- **现金拖累**：口径 = A 腿（风险资产组合）时间加权累计收益 − A 预算累计收益；正值=拖累（少赚），负值=现金缓冲（少亏）。本版累计 {s['a_budget_cash_drag_cumulative_pct']:+.2f}%，年化 {s['a_budget_cash_drag_annualized_pct']:+.2f}%；A 预算内现金平均权重 {s['avg_a_cash_weight_in_a_budget_pct']:.2f}%，全账户现金平均权重 {s['avg_total_cash_weight_pct']:.2f}%。现金收益按 0% 记账。未建仓期（档位 0）共 {util['days_by_tier'].get('0', 0)} 个交易日，A 预算全部为现金，未计入上述“已建仓后现金权重拖累”。")
    lines.append("")
    lines.append("## 6. 建仓阶梯与补位记录")
    lines.append("")
    lines.append("| 日期 | 触发档位 | 平均分位 | 口径 | 动作 |")
    lines.append("|---|---:|---:|---|---|")
    prev_tier = 0
    for c in result["monthly_checks"]:
        if c["actions"] or c["new_tier"] != prev_tier:
            acts = "; ".join(
                f"{x['type']}:{x['asset']} 目标 {x['target']:.2f} 实买 {x['bought']:.2f}"
                for x in c["actions"]
            ) or "档位变化但无交易"
            basis = "混合口径（含替代，非主指标）" if c["mixed_basis"] else "主指标平均分位"
            lines.append(f"| {c['date']} | 触发档位 {c['triggered_tier']}，执行后档位 {c['new_tier']} | {c['avg_cheapness'] if c['avg_cheapness'] is not None else '—'} | {basis} | {acts} |")
        prev_tier = c["new_tier"]
    lines.append("")
    lines.append("> 建仓触发按 v0.4：平均分位 ≤40% 建 20%（每席 5%）、≤30% 加 15%（每席 3.75%）、≤20% 加 15%（每席 3.75%）；每月第一个交易日收盘后检查；同日满足多档按累计档位一次补足。替代指标混用时平均分位为混合口径（含替代，非主指标）。")
    lines.append("")
    lines.append("## 7. 分月平均分位与最便宜 4 个（核对面板）")
    lines.append("")
    lines.append("| 日期 | 最便宜 4 个（分位） | 平均分位 | 口径 |")
    lines.append("|---|---|---:|---|")
    for c in result["monthly_checks"]:
        top = "、".join(f"{x['name']} {x['cheapness']:.1f}" for x in c["top4"])
        basis = "混合口径" if c["mixed_basis"] else "主指标"
        lines.append(f"| {c['date']} | {top} | {c['avg_cheapness'] if c['avg_cheapness'] is not None else '—'} | {basis} |")
    lines.append("")
    lines.append("## 8. 数据缺口清单")
    lines.append("")
    n = result["data_notes"]
    lines.append(f"- 中证 PE 数据对齐：原始 {n['pe_raw_rows']} 行，剔除 {n['pe_non_trading_rows_removed']} 个非中证交易日行；2018-01-02～2026-12-22 中证交易日 {n['pe_trading_days_in_range']} 日，对齐后缺失 {n['pe_missing_trading_days_after_align']} 日（不插值）。")
    lines.append("")
    lines.append("| 项目 | 区间/日期 | 说明 | 对本回测的影响 |")
    lines.append("|---|---|---|---|")
    lines.extend(render_gap_rows())
    for g in result["data_gaps"]:
        lines.append(f"| {g['item']} | {g['period']} | {g['detail']} | {g['impact']} |")
    lines.append("")
    lines.append("## 9. 口径落地说明与已知歧义（未调参、未改口径）")
    lines.append("")
    lines.append("- **回测起点 2021-01-04**：沪深300/中证1000/红利（替代 PE）/周期（替代 PE）的 5 年分位按“至少 3 个自然年且 ≥500 观测”最早在该日可算；国债更早可算。成长按严格口径（回撤序列自身也需至少 3 年历史）要到 2026-01-05 才有分位，见下条。")
    lines.append("- **成长的替代指标分位**：v0.4 写“成长 3 年价格回撤最早 2023-01-03”，但排名/阶梯需要“便宜度 5 年分位”。本版严格按 §2.2.1 窗口规则对回撤序列计算分位（至少 3 年回撤历史、≥500 观测、高回撤=便宜后取反），因此成长首次可排名为 2026-01-05；没有把回撤百分比直接当分位，也没有放宽窗口。**对结果的敏感性**：本版 2022-05-05 已到第三档满档，且全期没有任何清仓/补位（卖出阶梯触发 0 次），所以成长即使按 2023-01-03 起可排名，也不会改变任何一笔交易和净值；只影响 2023 年后核对面板里“最便宜 4 个”的名单。")
    lines.append("- **分红/利息记账**：v0.4 写“分红/利息全部放 A 外现金/短债”，但底稿只提供全收益指数/合成总回报净值，未提供可单独拆分到现金的分红/利息序列（成长/周期为价格指数、无分红；国债为收益率合成总回报，非中债官方指数）。本版直接用全收益指数/合成总回报净值作为席位净值，分红/利息视为指数内再投资，未单独转出到 A 外现金；这会使 A 腿略高、A 外现金略低，已在缺口清单标注。")
    lines.append("- **周期主/替代切换**：PB 5 年分位最早 2024-12-13；此前按 v0.4 替代顺序用 PE_TTM 5 年分位，2024-12-13 起用 PB 主指标，并标注来源差异（PB 申万、PE/价格中证）。")
    lines.append("- **席位自身日线序列**：持仓估值、成本、+100%/±35% 触发与 60/99 日均线统一用该席位自身日线序列：沪深300=H00300、中证1000=H00852、红利=H00922（全收益），成长/周期=组合价格，国债=合成总回报净值。")
    lines.append("- **时间顺序**：每个交易日收盘先按当日收盘价盯市，再做月初第一个交易日的阶梯/补位，最后检查当日卖出阶梯；当日卖出/清仓的席位在下一个自然月的第一个交易日补位。+100% 卖出后的 15 日、加仓后的 30 日均指随后 15/30 个交易日；同日多条件按 99 日线全卖 > 破 60 日线卖完 > 涨 35% 卖 50% 执行。")
    lines.append("- **现金收益与交易成本**：v0.4 均标【未核实】；本版现金按 0%、交易成本按 0%，无滑点，全部按收盘价成交。未做第二版或敏感性调参。")
    lines.append("- **强弱过滤**：v0.4 列为候选参数、角色未定且无基线证据，本版未纳入（不属于八项已拍板口径）。")
    lines.append("")
    lines.append("## 10. 可复现性")
    lines.append("")
    lines.append("- 脚本：`scripts/a_simulation_backtest_v1.py`；测试：`tests/test_a_simulation_backtest_v1.py`。")
    lines.append("- 原始数据：`data/a_simulation_backtest_v1/raw/`（来自分支 `trae/agent-64eb732ecfa27282` commit `776492f` 的 `data/probability_baseline_v1/`；`data/` 不入库）。")
    lines.append("- 结果 JSON：`docs/a_simulation_backtest_v1_result.json`。")
    lines.append("- 记账口径补充：JSON 中 `a_cash` 指“归属 A 的 A 外现金/短债”，不是 A 内现金（A 内现金始终 0%）；`other_cash` 是另一个 50% 的现金/短债；`total_nav = a_budget + other_cash`。")
    lines.append("")
    lines.append("## 11. 测试与验证结果")
    lines.append("")
    lines.append("- 单元测试（合成 fixture，不依赖生产数据快照）：`python3 -m pytest -q tests/test_a_simulation_backtest_v1.py` → **20 passed，0 failed，0 skipped，退出码 0**。")
    lines.append("- 覆盖点：分位窗口（至少 3 自然年、≥500 观测、≤ 当日值口径、高=便宜反向）、3 年回撤与方向、均线与闰年日期、建仓阶梯阈值边界/跨档/不降档/不足 4 席 S0、补位时点与不足资金、卖出阶梯全分支（+100% 半卖、15 日未加仓到期、第 15 日边界加仓、99 日线全卖、35% 半卖、30 日到期转 60 日线、同日优先级）、买卖成本与已实现盈亏、净值恒等式与日度归因、5 年滚动窗口与 pass/fail、中证 PE 非交易日行剔除。")
    lines.append("- 变异验证（故意改坏生产逻辑，测试必须变红，再还原；脚本文件恢复后与备份逐字节一致）：")
    lines.append("")
    lines.append("| 变异 | 结果 |")
    lines.append("|---|---|")
    lines.append("| 阶梯阈值 40.0→39.0 | 1 failed, 19 passed（退出码 1），已还原 |")
    lines.append("| 15 日未加仓到期 15→16 | 1 failed, 19 passed（退出码 1），已还原 |")
    lines.append("| 同日优先级 60 日线卖完 / 35% 卖 50% 对调 | 2 failed, 18 passed（退出码 1），已还原 |")
    lines.append("| 补位后对新席位重复加仓 | 1 failed, 19 passed（退出码 1），已还原 |")
    lines.append("| 5 年滚动年化指数 1/5→1/4 | 1 failed, 19 passed（退出码 1），已还原 |")
    lines.append("")
    lines.append("> 以上均为回测结果与建议，待确认；不是规则卡，不构成上线依据。")
    lines.append("")
    return "\n".join(lines)


def render_gap_rows() -> List[str]:
    return [
        "| 2010-2017 估值 | 2010-01-04～2017-12-29 | 2010-2016-12-22 PB/股息率免费源查不到；2016-12-23～2017-12-29 仅 250 日第三方 PB/股息率；2010 年 PE 也查不到；中证 PE 起始日占位行为前视，已剔除不使用 | 估值窗口按 v0.4 固定从 2018 起，不回填、不估算 |",
        "| 沪深300/中证1000 PB、股息率 | 2018-2026 | 中证历史接口仅返 PE_TTM；PB/股息率历史查不到 | 主指标只用 PE_TTM 分位；PB/股息率不参与 |",
        "| 红利股息率 | 2018-2026 | 全缺；仅 2016-12-23～2017-12-29 250 天第三方数据，无法算 5 年分位 | 主指标股息率查不到；按 v0.4 替代顺序用 PE_TTM 5 年分位（替代，非主指标） |",
        "| 创业板50 估值 | 全部历史 | 中证官网无 399673；国证/深证官网无历史估值；仅韭圈儿 250 天第三方数据 | 成长组合估值/PS 查不到；不用科创50 PE 单独替代 |",
        "| 成长价格历史 | 2010-01-01～2019-12-31 | 创业板50 从 2014-06-18 起、科创50 从 2020-01-02 起；成长组合共同起点 2020-01-02；无全收益序列 | 成长仅 2020-01-02 起有价格；收益为价格口径不含分红；3 年回撤最早 2023-01-03，回撤 5 年分位按严格口径最早 2026-01-05 |",
        "| 周期 PB/股息率 | 2018-01-01～2021-12-10 | 申万 4 行业日度估值四只齐全从 2021-12-13 起 | PB 5 年分位最早 2024-12-13；此前用中证 4 行业 PE_TTM 5 年分位（替代，非主指标） |",
        "| 周期 PB 与 PE/价格来源差异 | 2021-12-13 起 | PB 用申万 801950/801050/801030/801040；PE 与价格用中证 000820/000819/000813/930606 | 已标注来源不同；不把申万 PB 与中证 PE 拼成一条连续序列 |",
        "| 周期收益口径 | 2009-01-05 起 | 4 个中证行业价格指数等权日再平衡，不含分红；无全收益 | 周期收益按价格口径，可能低估总回报 |",
        "| 国债合成总回报 | 2005-01-04～2026-12-22 | 10 年国债收益率按平价债券修正久期合成，年化约 4.79%、最大回撤约 -10.04%；非中债官方指数 | 近似口径，与真实可投资债券指数有差异 |",
        "| 现金/短债收益序列 | 全区间 | 三份底稿均未提供；具体品种/收益基准未定义【未核实】 | 本版按 0% 记账；A 预算口径 5 年滚动年化和失败判据结论受此影响（保守下限） |",
        "| 交易成本/滑点 | 全区间 | v0.4 未定义【未核实】 | 本版按 0%，按收盘价成交；实际成本未评估 |",
        "| 现金分红/利息处理 | 全区间 | 全收益指数内含分红再投资；成长/周期价格为不含分红口径；国债为合成总回报；v0.4 要求分红/利息放 A 外现金，但底稿未提供可单独拆分的分红/利息现金流序列 | 本版把分红/利息视为指数内再投资，未单独转出到 A 外现金（A 腿略高、A 外现金略低）；成长/周期无分红数据 |",
        "| PS 数据 | 全部历史 | 本轮底稿未提供、未核实 | 成长主指标 PS 查不到；按替代规则用 3 年回撤 |",
    ]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="模拟盘 A 50% v0.4 历史回测")
    parser.add_argument("--data-dir", default="data/a_simulation_backtest_v1/raw")
    parser.add_argument("--out-json", default="docs/a_simulation_backtest_v1_result.json")
    parser.add_argument("--out-md", default="docs/a_simulation_backtest_v1.md")
    args = parser.parse_args()

    data = MarketData(args.data_dir)
    bt = Backtest(data)
    bt.run()
    result = analyze(data, bt)
    os.makedirs(os.path.dirname(args.out_json) or ".", exist_ok=True)
    os.makedirs(os.path.dirname(args.out_md) or ".", exist_ok=True)
    with open(args.out_json, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    md = render_markdown(result)
    with open(args.out_md, "w", encoding="utf-8") as f:
        f.write(md)
    print(f"backtest done: {result['meta']['backtest_start']}..{result['meta']['backtest_end']}, "
          f"A budget total {result['summary']['a_budget_total_return_pct']}%, "
          f"H00300 {result['summary']['h00300_total_return_pct']}%, "
          f"failure: {result['failure_criterion']['overall']}")


if __name__ == "__main__":
    main()
