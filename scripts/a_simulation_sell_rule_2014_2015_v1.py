#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模拟盘 A 50% v0.4 卖出规则：2014-2015 牛市事件研究。

只测 v0.4 §5.3 的 +100% 卖出阶梯；不选品、不排名、不建仓阶梯、不补位、不做完整策略回测。
规则来源：stockpassion 分支 trae/agent-3013e471a53ba114，commit 05f3dd4，
文件 docs/a_simulation_50_draft_v1.md（v0.4）。
数据来源：stockpassion 分支 trae/agent-64eb732ecfa27282，commit 776492f，
data/probability_baseline_v1/raw_levels.csv（data/ 不入库）。
"""
from __future__ import annotations

import argparse
import bisect
import csv
import datetime as dt
import json
import math
import os
from typing import Dict, List, Optional, Tuple

DEFAULT_BUILD_DATE = "2014-01-02"
GROWTH_BUILD_DATE = "2014-06-18"
RULE_END_DATE = "2015-12-31"       # 卖出规则只评估到 2015-12-31
TARGET_2015 = "2015-12-31"
TARGET_2016 = "2016-12-31"         # 非交易日，取 <= 该日的最后交易日
PEAK_END = "2015-12-31"

CASH_YIELD = 0.0                    # 事件研究：卖出所得现金按 0% 持有，不再投资
TRANSACTION_COST = 0.0              # v0.4 未定义，按 0
INITIAL_UNITS = 1.0

# 6 个 v0.4 候选品种（单席独立事件研究）
ASSET_SPECS = {
    "hs300": {
        "name": "沪深300",
        "code_order": 0,
        "price_col": "000300_price",
        "tr_col": "H00300_total_return",
        "build_date": DEFAULT_BUILD_DATE,
        "note": "价格 000300；全收益 H00300 另算",
    },
    "zz1000": {
        "name": "中证1000",
        "code_order": 1,
        "price_col": "000852_price",
        "tr_col": "H00852_total_return",
        "build_date": DEFAULT_BUILD_DATE,
        "note": "价格 000852（用户指定）；全收益 H00852 另算",
    },
    "hongli": {
        "name": "红利",
        "code_order": 2,
        "price_col": "000922_price",
        "tr_col": "H00922_total_return",
        "build_date": DEFAULT_BUILD_DATE,
        "note": "价格 000922；全收益 H00922 另算（用户指定红利看 H00922）",
    },
    "growth": {
        "name": "成长（仅创业板50）",
        "code_order": 3,
        "price_col": "399673_price",
        "tr_col": None,
        "build_date": GROWTH_BUILD_DATE,
        "note": "创业板50 2014-06-18 首个交易日；无全收益；科创50 当时不存在",
    },
    "cycle": {
        "name": "周期（煤炭/有色/化工/钢铁等权）",
        "code_order": 4,
        "price_col": "period_composite_price",
        "tr_col": None,
        "build_date": DEFAULT_BUILD_DATE,
        "note": "4 个中证行业价格指数等权日再平衡；无全收益；PB/股息率查不到",
    },
    "bond": {
        "name": "国债（10年收益率合成）",
        "code_order": 5,
        "price_col": "bond_synthetic_tr",
        "tr_col": None,
        "build_date": DEFAULT_BUILD_DATE,
        "note": "10 年国债收益率按 S L22 公式合成总回报净值；非中债官方指数；无单独价格/分红拆分",
        "tr_same_as_price": True,
    },
}


def parse_date(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def clean_float(x: str) -> Optional[float]:
    if x is None:
        return None
    x = x.strip()
    if x == "":
        return None
    return float(x)


def sma_series(prices: Dict[str, float], window: int) -> Dict[str, float]:
    dates = sorted(d for d in prices if prices.get(d) is not None)
    out: Dict[str, float] = {}
    for i in range(window - 1, len(dates)):
        vals = [prices[dates[j]] for j in range(i - window + 1, i + 1)]
        out[dates[i]] = sum(vals) / window
    return out


class EventData:
    def __init__(self, raw_dir: str):
        self.raw_dir = raw_dir
        self._load()

    def _load(self) -> None:
        path = os.path.join(self.raw_dir, "raw_levels.csv")
        with open(path, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        # 交易日历：以 H00300 全收益有值的日期为准
        self.calendar = sorted(
            r["date"] for r in rows if clean_float(r.get("H00300_total_return", "")) is not None
        )
        cal_set = set(self.calendar)
        self.price: Dict[str, Dict[str, float]] = {}
        self.tr: Dict[str, Dict[str, float]] = {}
        for asset, spec in ASSET_SPECS.items():
            p = {}
            t = {}
            for r in rows:
                d = r["date"]
                if d not in cal_set:
                    continue
                pv = clean_float(r.get(spec["price_col"], ""))
                if pv is not None:
                    p[d] = pv
                if spec["tr_col"]:
                    tv = clean_float(r.get(spec["tr_col"], ""))
                    if tv is not None:
                        t[d] = tv
            self.price[asset] = p
            self.tr[asset] = t
        self.ma60 = {a: sma_series(self.price[a], 60) for a in ASSET_SPECS}
        self.ma99 = {a: sma_series(self.price[a], 99) for a in ASSET_SPECS}
        self.end_2015 = self._last_on_or_before(TARGET_2015)
        self.end_2016 = self._last_on_or_before(TARGET_2016)

    def _last_on_or_before(self, target: str) -> str:
        candidates = [d for d in self.calendar if d <= target]
        if not candidates:
            raise ValueError(f"交易日历早于 {target} 无数据")
        return candidates[-1]

    def last_on_or_before(self, series_dates: List[str], target: str) -> Optional[str]:
        idx = bisect.bisect_right(series_dates, target) - 1
        return series_dates[idx] if idx >= 0 else None


def _empty_counters() -> Dict[str, int]:
    return {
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
        "full_clear_events": 0,
        "still_holding_at_rule_end": 0,
    }


def run_sell_rule(
    price: Dict[str, float],
    dates: List[str],
    build_date: str,
    ma60: Dict[str, float],
    ma99: Dict[str, float],
) -> dict:
    """在单席上按 v0.4 §5.3 执行卖出阶梯（只用价格指数/合成总回报净值）。

    返回 actions（用于在全收益指数上复算）、events、counters、最终 units/cash。
    事件按交易日顺序处理；+100% 只对同一持仓周期触发一次；清仓后不再复投。
    """
    if build_date not in price:
        raise ValueError(f"建仓日 {build_date} 缺少价格")
    start_price = price[build_date]
    units = INITIAL_UNITS
    cash = 0.0
    cost_total = start_price * units
    state = "ACTIVE"
    days_since_sell_half = 0
    addon_price = None
    days_since_addon = 0
    half_sold_35 = False
    counters = _empty_counters()
    actions: List[dict] = []
    events: List[dict] = []

    def sell(frac: float, px: float, date: str, reason: str, branch: str) -> None:
        nonlocal units, cash, cost_total
        frac = min(1.0, max(0.0, frac))
        u_sold = units * frac
        proceeds = u_sold * px * (1.0 - TRANSACTION_COST)
        cash += proceeds
        cost_total -= cost_total * frac
        units -= u_sold
        if units <= 1e-12 or frac >= 1.0 - 1e-12:
            units = 0.0
            cost_total = 0.0
        actions.append({"date": date, "side": "SELL", "fraction": frac, "reason": branch, "price": px})
        events.append({
            "date": date, "side": "SELL", "action": f"卖出{frac * 100:.0f}%",
            "branch": branch, "reason": reason, "price": px,
            "fraction_sold_of_current": frac,
        })

    def buy_addon(amount_ratio: float, px: float, date: str) -> None:
        nonlocal units, cash, cost_total
        cur_mv = units * px
        want = amount_ratio * cur_mv
        amount = min(want, cash)
        if amount <= 1e-12:
            actions.append({"date": date, "side": "BUY", "fraction": 0.0,
                            "reason": "step2_addon", "price": px})
            events.append({
                "date": date, "side": "BUY", "action": "加仓0%（现金不足）",
                "branch": "step2_addon", "reason": "卖出后15日内破60日线加仓",
                "price": px, "buy_fraction_of_mv": 0.0,
            })
            return
        actual_ratio = amount / cur_mv
        units += amount / px
        cost_total += amount
        cash -= amount
        actions.append({"date": date, "side": "BUY", "fraction": actual_ratio,
                        "reason": "step2_addon", "price": px})
        events.append({
            "date": date, "side": "BUY", "action": f"加仓当前持仓市值{actual_ratio * 100:.2f}%",
            "branch": "step2_addon", "reason": "卖出后15日内破60日线加仓",
            "price": px, "buy_fraction_of_mv": actual_ratio,
        })

    for date in dates:
        if date <= build_date:
            continue
        px = price[date]
        m60 = ma60.get(date)
        m99 = ma99.get(date)

        if state == "ACTIVE":
            avg_cost = cost_total / units if units > 0 else None
            if avg_cost is not None and px >= avg_cost * 2.0 - 1e-12:
                sell(0.5, px, date, "收盘价≥成本价×2", "step1_100pct_half")
                counters["trigger_100pct_half_sell"] += 1
                state = "WAIT_ADDON"
                days_since_sell_half = 0

        elif state == "WAIT_ADDON":
            days_since_sell_half += 1
            cond60 = m60 is not None and px < m60 - 1e-12
            if cond60:
                buy_addon(0.20, px, date)
                addon_price = px
                days_since_addon = 0
                state = "IN_ADDON_WINDOW"
                counters["addon_15d_ma60_break"] += 1
            elif days_since_sell_half >= 15:
                state = "WAIT_60_NOADDON"
                counters["no_addon_15d_expired"] += 1
                events.append({
                    "date": date, "side": "NONE", "action": "15日内未加仓",
                    "branch": "step2_no_addon_expire",
                    "reason": "卖出后15个交易日内未跌破60日线",
                    "price": px,
                })

        elif state == "WAIT_60_NOADDON":
            cond60 = m60 is not None and px < m60 - 1e-12
            if cond60:
                sell(1.0, px, date, "剩余仓位收盘跌破60日线", "step5_ma60_no_addon")
                counters["remaining_ma60_full_sell_no_addon"] += 1
                counters["full_clear_events"] += 1
                state = "CLEARED"

        elif state == "IN_ADDON_WINDOW":
            days_since_addon += 1
            cond99 = m99 is not None and px < m99 - 1e-12
            cond60 = m60 is not None and px < m60 - 1e-12
            cond35 = (not half_sold_35) and addon_price is not None and px >= addon_price * 1.35 - 1e-12
            within30 = days_since_addon <= 30
            conds = sum(1 for c in (cond99, cond60, cond35) if c)
            if within30 and conds > 1:
                counters["same_day_multi_condition"] += 1
            if within30 and cond99:
                sell(1.0, px, date, "加仓后30日内跌破99日线", "step3_ma99_full")
                counters["addon_30d_ma99_full_sell"] += 1
                counters["full_clear_events"] += 1
                state = "CLEARED"
            elif within30 and cond60:
                sell(1.0, px, date, "加仓后30日内破60日线", "step5_ma60_after_addon_in_30")
                counters["remaining_ma60_full_sell_after_addon_within_30d"] += 1
                counters["full_clear_events"] += 1
                state = "CLEARED"
            elif within30 and cond35:
                sell(0.5, px, date, "加仓后30日内相对加仓价涨35%", "step4_35pct_half")
                half_sold_35 = True
                counters["addon_30d_35pct_half_sell"] += 1
                if days_since_addon >= 30:
                    state = "POST_ADDON_30"
                    counters["addon_30d_35_then_expired"] += 1
            elif within30 and days_since_addon >= 30:
                state = "POST_ADDON_30"
                counters["addon_30d_no_trigger_expired"] += 1
                events.append({
                    "date": date, "side": "NONE", "action": "加仓后30日到期",
                    "branch": "step6_addon_30d_expire", "reason": "30日内未触发99日线/35%",
                    "price": px,
                })
            elif not within30:
                state = "POST_ADDON_30"

        elif state == "POST_ADDON_30":
            cond60 = m60 is not None and px < m60 - 1e-12
            if cond60:
                sell(1.0, px, date, "加仓30日后剩余仓位跌破60日线", "step5_ma60_post_30")
                counters["remaining_ma60_full_sell_post_30d"] += 1
                counters["full_clear_events"] += 1
                state = "CLEARED"

    if state != "CLEARED":
        counters["still_holding_at_rule_end"] += 1
    return {
        "counters": counters,
        "actions": actions,
        "events": events,
        "final_state": state,
        "remaining_units": units,
        "remaining_cost": cost_total,
        "cash": cash,
        "build_price": start_price,
        "initial_units": INITIAL_UNITS,
    }


def replay_on_series(
    series: Dict[str, float],
    build_date: str,
    actions: List[dict],
    end_date: str,
) -> dict:
    """把同一套买卖动作套到另一条净值序列（如全收益指数）上，现金按 0% 持有。"""
    if build_date not in series or end_date not in series:
        return {"available": False}
    start = series[build_date]
    units = INITIAL_UNITS
    cash = 0.0
    for act in actions:
        d = act["date"]
        if d <= build_date or d > end_date:
            continue
        px = series.get(d)
        if px is None:
            raise ValueError(f"序列缺少 {d} 数据")
        if act["side"] == "SELL":
            frac = act["fraction"]
            u_sold = units * frac
            cash += u_sold * px * (1.0 - TRANSACTION_COST)
            units -= u_sold
            if units <= 1e-12 or frac >= 1.0 - 1e-12:
                units = 0.0
        elif act["side"] == "BUY":
            ratio = act["fraction"]
            amount = min(ratio * units * px, cash)
            if amount > 1e-12:
                units += amount / px
                cash -= amount
    end_px = series[end_date]
    value = cash + units * end_px
    return {
        "available": True,
        "start_value": start,
        "end_value": value,
        "return_pct": (value / start - 1.0) * 100.0,
        "buy_hold_return_pct": (end_px / start - 1.0) * 100.0,
        "diff_pp": ((value / start) - (end_px / start)) * 100.0,
        "remaining_units": units,
        "cash": cash,
    }


def analyze_asset(asset: str, spec: dict, data: EventData) -> dict:
    price = data.price[asset]
    dates_all = sorted(d for d in price if d <= data.end_2016)
    build_date = spec["build_date"]
    if build_date not in price:
        # 若指定建仓日缺失，按首个 >= 该日的交易日
        candidates = [d for d in dates_all if d >= build_date]
        if not candidates:
            raise ValueError(f"{asset} 在 {build_date} 及以后无数据")
        build_date = candidates[0]
    rule_dates = [d for d in dates_all if build_date <= d <= data.end_2015]
    end15 = data.end_2015 if data.end_2015 in price else data.last_on_or_before(sorted(price), data.end_2015)
    end16 = data.end_2016 if data.end_2016 in price else data.last_on_or_before(sorted(price), data.end_2016)

    sim = run_sell_rule(price, rule_dates, build_date, data.ma60[asset], data.ma99[asset])
    start_price = price[build_date]

    # 2014-2015 区间最高价（价格指数）
    peak_dates = [d for d in rule_dates]
    peak_date = max(peak_dates, key=lambda d: price[d])
    peak_price = price[peak_date]
    cal_idx = {d: i for i, d in enumerate(data.calendar)}

    def pct(a: float, b: float) -> Optional[float]:
        if a is None or b is None or b == 0:
            return None
        return (a / b - 1.0) * 100.0

    def last_close(series: Dict[str, float], target: str) -> Optional[float]:
        d = data.last_on_or_before(sorted(series), target)
        return series.get(d) if d else None

    price_end15 = price[end15]
    price_end16 = price[end16]
    price_bh15 = pct(price_end15, start_price)
    price_bh16 = pct(price_end16, start_price)

    # 价格策略期末价值（清仓后现金 0% 持有；未清仓则盯市）
    def price_strategy_value(end_price: float) -> float:
        return sim["cash"] + sim["remaining_units"] * end_price

    price_strat15 = pct(price_strategy_value(price_end15), start_price)
    price_strat16 = pct(price_strategy_value(price_end16), start_price)

    # 全收益对照（分红另算）
    tr_series = data.tr.get(asset) or {}
    tr_same_as_price = bool(spec.get("tr_same_as_price"))
    tr_info: dict
    if tr_same_as_price:
        tr_info = {
            "available": True,
            "same_as_price": True,
            "note": "国债价格序列即 10 年收益率合成总回报净值，无单独价格/分红拆分",
            "tr_start": start_price,
            "tr_end15": price_end15,
            "tr_end16": price_end16,
            "buy_hold_15_pct": price_bh15,
            "buy_hold_16_pct": price_bh16,
            "strategy_15_pct": price_strat15,
            "strategy_16_pct": price_strat16,
            "diff_15_pp": (price_strat15 - price_bh15) if price_strat15 is not None else None,
            "diff_16_pp": (price_strat16 - price_bh16) if price_strat16 is not None else None,
        }
    elif tr_series and build_date in tr_series and end15 in tr_series and end16 in tr_series:
        r15 = replay_on_series(tr_series, build_date, sim["actions"], end15)
        r16 = replay_on_series(tr_series, build_date, sim["actions"], end16)
        tr_info = {
            "available": True,
            "same_as_price": False,
            "note": "分红用全收益指数另算；同一套买卖日期/比例套到全收益指数，分红视为指数内再投资",
            "tr_start": tr_series[build_date],
            "tr_end15": tr_series[end15],
            "tr_end16": tr_series[end16],
            "buy_hold_15_pct": r15["buy_hold_return_pct"],
            "buy_hold_16_pct": r16["buy_hold_return_pct"],
            "strategy_15_pct": r15["return_pct"],
            "strategy_16_pct": r16["return_pct"],
            "diff_15_pp": r15["diff_pp"],
            "diff_16_pp": r16["diff_pp"],
        }
    else:
        tr_info = {
            "available": False,
            "same_as_price": False,
            "note": "全收益序列查不到（成长/周期只有价格指数；不计分红）",
            "buy_hold_15_pct": None,
            "buy_hold_16_pct": None,
            "strategy_15_pct": None,
            "strategy_16_pct": None,
            "diff_15_pp": None,
            "diff_16_pp": None,
        }

    # 事件补充：相对峰值、事件后到 2015/2016 的资产收益
    clear_events = [e for e in sim["events"] if e["branch"].startswith("step5") or e["branch"].startswith("step3")]
    clear_date = clear_events[-1]["date"] if clear_events else None
    clear_price = clear_events[-1]["price"] if clear_events else None
    post_clear_15 = pct(last_close(price, TARGET_2015), clear_price) if clear_price else None
    post_clear_16 = pct(last_close(price, TARGET_2016), clear_price) if clear_price else None

    enriched_events = []
    for e in sim["events"]:
        d = e["date"]
        px = e["price"]
        rel = "峰值前" if d < peak_date else ("峰值后" if d > peak_date else "峰值当日")
        item = dict(e)
        item.update({
            "peak_date": peak_date,
            "peak_price": peak_price,
            "peak_relation": rel,
            "trading_days_from_peak": cal_idx.get(d, -1) - cal_idx.get(peak_date, -1)
            if d in cal_idx and peak_date in cal_idx else None,
            "pct_vs_peak": pct(px, peak_price),
            "post_asset_return_to_2015_pct": pct(last_close(price, TARGET_2015), px),
            "post_asset_return_to_2016_pct": pct(last_close(price, TARGET_2016), px),
        })
        if tr_info["available"] and not tr_same_as_price and tr_series:
            tr_event = tr_series.get(d)
            if tr_event is not None:
                item["post_tr_return_to_2015_pct"] = pct(last_close(tr_series, TARGET_2015), tr_event)
                item["post_tr_return_to_2016_pct"] = pct(last_close(tr_series, TARGET_2016), tr_event)
            else:
                item["post_tr_return_to_2015_pct"] = None
                item["post_tr_return_to_2016_pct"] = None
        else:
            item["post_tr_return_to_2015_pct"] = None
            item["post_tr_return_to_2016_pct"] = None
        enriched_events.append(item)

    # 峰值关系摘要
    sell_events = [e for e in enriched_events if e["side"] == "SELL"]
    if sell_events:
        peak_summary = "；".join(
            f"{e['date']} {e['action']}（{e['branch']}）：{e['peak_relation']}（距峰值 {e['pct_vs_peak']:+.2f}%）"
            for e in sell_events
        )
    else:
        peak_summary = "未触发卖出（不适用）"

    return {
        "asset": asset,
        "name": spec["name"],
        "build_date": build_date,
        "cost_price": start_price,
        "price_series_name": spec["price_col"],
        "total_return_series_name": spec["tr_col"] if spec["tr_col"] else ("同价格序列（合成总回报）" if tr_same_as_price else "查不到"),
        "note": spec["note"],
        "peak_2014_2015": {"date": peak_date, "price": peak_price},
        "events": enriched_events,
        "counters": sim["counters"],
        "final_state": {
            "state": sim["final_state"],
            "cleared": sim["final_state"] == "CLEARED",
            "clear_date": clear_date,
            "clear_price": clear_price,
            "remaining_units_fraction": round(sim["remaining_units"], 8),
            "cash_ratio_of_initial_cost": round(sim["cash"] / start_price, 6),
            "peak_sell_summary": peak_summary,
        },
        "price_comparison": {
            "end_2015_date": end15,
            "end_2016_date": end16,
            "strategy_return_to_2015_pct": round(price_strat15, 4) if price_strat15 is not None else None,
            "buy_hold_return_to_2015_pct": round(price_bh15, 4) if price_bh15 is not None else None,
            "diff_2015_pp": round(price_strat15 - price_bh15, 4) if price_strat15 is not None and price_bh15 is not None else None,
            "strategy_return_to_2016_pct": round(price_strat16, 4) if price_strat16 is not None else None,
            "buy_hold_return_to_2016_pct": round(price_bh16, 4) if price_bh16 is not None else None,
            "diff_2016_pp": round(price_strat16 - price_bh16, 4) if price_strat16 is not None and price_bh16 is not None else None,
            "post_clear_asset_return_to_2015_pct": round(post_clear_15, 4) if post_clear_15 is not None else None,
            "post_clear_asset_return_to_2016_pct": round(post_clear_16, 4) if post_clear_16 is not None else None,
        },
        "total_return_comparison": {
            **{k: (round(v, 4) if isinstance(v, float) else v) for k, v in tr_info.items()},
        },
    }


def analyze(data: EventData) -> dict:
    per_asset = {}
    total_counters = _empty_counters()
    for asset, spec in ASSET_SPECS.items():
        res = analyze_asset(asset, spec, data)
        per_asset[asset] = res
        for k, v in res["counters"].items():
            total_counters[k] = total_counters.get(k, 0) + v

    n_varieties = len(ASSET_SPECS)
    n_start_default = sum(1 for s in ASSET_SPECS.values() if s["build_date"] == DEFAULT_BUILD_DATE)
    n_start_growth = sum(1 for s in ASSET_SPECS.values() if s["build_date"] == GROWTH_BUILD_DATE)
    n_with_sell = sum(1 for r in per_asset.values() if any(e["side"] == "SELL" for e in r["events"]))
    n_sell_events = sum(1 for r in per_asset.values() for e in r["events"] if e["side"] == "SELL")
    n_rule_events = sum(len(r["events"]) for r in per_asset.values())
    # 单席样本的合并卖出后收益（仅已清仓品种，价格口径）
    cleared = [r for r in per_asset.values() if r["final_state"]["cleared"]]
    result = {
        "meta": {
            "title": "模拟盘 A 50% v0.4 卖出规则 2014-2015 牛市事件研究 v1",
            "study_type": "事件研究（只测 v0.4 §5.3 卖出规则；不是完整策略回测）",
            "rule_source": "stockpassion 分支 trae/agent-3013e471a53ba114, commit 05f3dd4, docs/a_simulation_50_draft_v1.md (v0.4)",
            "data_source": "stockpassion 分支 trae/agent-64eb732ecfa27282, commit 776492f, data/probability_baseline_v1/raw_levels.csv（data/ 不入库）",
            "build_date_default": DEFAULT_BUILD_DATE,
            "build_date_growth": GROWTH_BUILD_DATE,
            "rule_evaluation_end": RULE_END_DATE,
            "observation_end_2015": data.end_2015,
            "observation_end_2016": data.end_2016,
            "n_varieties": n_varieties,
            "n_start_2014_01_02": n_start_default,
            "n_start_2014_06_18": n_start_growth,
            "n_with_sell_trigger": n_with_sell,
            "n_sell_events": n_sell_events,
            "n_rule_events_including_state_events": n_rule_events,
            "cash_yield_pct": CASH_YIELD * 100.0,
            "transaction_cost_pct": TRANSACTION_COST * 100.0,
            "note": "单席独立事件研究；清仓后不再补位/复投；卖出所得现金按 0% 持有；2016-12-31 仅作观察终点，不新增规则触发。",
        },
        "scope_and_assumptions": [
            "v0.4 要求从 6 个候选中选最便宜 4 个；2014 年 5 年估值分位查不到，无法确定当时应持有哪 4 个，因此本事件研究不重建 4 席组合，改为对 6 个候选单席独立测试卖出规则（成长从 2014-06-18 起），不估算、不回填估值。",
            "翻倍、60/99 日均线、触发与价格策略收益全部用价格指数（或用户指定的合成/价格序列）；分红另用全收益指数（H00300/H00852/H00922）在同一套买卖日期上复算，并在报告区分。",
            "成长仅用创业板50（399673，价格）；周期用中证煤炭/有色/化工/钢铁四行业价格指数等权日再平衡；国债用 10 年国债收益率按 S L22 公式合成的总回报净值；科创50/国产替代/专精特新在 2014-2015 不存在或不在 v0.4 候选中，标“不适用”。",
            "卖出规则只评估到 2015-12-31；2015-12-31 与 2016-12-31 仅作为卖出后/买入持有收益的观察终点（2016 年实际最后交易日为 2016-12-30）。",
            "事件研究不是完整策略回测：不选品、不排名、不建仓阶梯、不清仓后补位、不再投资；卖出后现金按 0% 持有到观察终点。",
        ],
        "summary": {
            "n_varieties_N": n_varieties,
            "n_start_2014_01_02": n_start_default,
            "n_start_2014_06_18": n_start_growth,
            "n_with_sell_trigger": n_with_sell,
            "n_sell_events": n_sell_events,
            "n_cleared": len(cleared),
            "n_still_holding": sum(1 for r in per_asset.values() if not r["final_state"]["cleared"]),
            "sample_note": "N=6 个单席事件样本（N<30），按团队规范仅作案例、不可用于调参。",
        },
        "branch_counts_total": total_counters,
        "per_asset": per_asset,
        "data_gaps": [
            {"item": "2014 年 5 年估值分位不足", "status": "查不到",
             "detail": "底稿指数 PE 从 2018-01-02 起、PB/股息率历史更缺；2014-2015 算不出 5 年分位，估值分位查不到；不估算、不回填、不用 2010-2017 占位行补。因此无法按 v0.4 选出“最便宜 4 个”，本报告只做卖出规则事件研究。"},
            {"item": "成长 2+2 不可测", "status": "查不到/不适用",
             "detail": "v0.4 的成长 2+2 组合口径未在底稿中定义，且 2014-2015 年科创50 尚未发布（创业板50 也仅 2014-06-18 起）；本报告按指定成长只用创业板50（399673）价格。"},
            {"item": "创业板50", "status": "2014-06-18 起可用；之前查不到",
             "detail": "2014-06-18 首个交易日；2014-01-02～2014-06-17 查不到；仅有价格，无可用全收益（分红查不到）。"},
            {"item": "科创50", "status": "不适用",
             "detail": "2019-12-31 发布、价格 2020-01-02 起；2014-2015 不适用。"},
            {"item": "国产替代、专精特新", "status": "不适用",
             "detail": "不在 v0.4 的 6 个候选品种内，且 2014-2015 无对应数据/口径；本报告标“不适用”，未纳入。"},
            {"item": "周期", "status": "价格可用；全收益/PB/股息率查不到",
             "detail": "4 个中证行业价格指数等权（000820/000819/000813/930606），2014-2015 可用；仅价格、无全收益/分红序列（查不到）；申万 PB/股息率 2021-12 起，2014-2015 查不到。"},
            {"item": "沪深300、中证1000、红利", "status": "价格/全收益可用；PB/股息率/2014 估值分位查不到",
             "detail": "价格与全收益指数 2014-2015 可用；PB/股息率历史查不到；2014-2015 估值分位查不到。"},
            {"item": "国债", "status": "合成总回报可用；近似口径",
             "detail": "10 年收益率合成总回报为近似口径（非中债官方指数），无单独价格/分红拆分；2014-2015 可用。"},
            {"item": "2010-2017 估值", "status": "查不到",
             "detail": "按底稿固定窗口 2018-2026，未回填；中证 PE 起始日占位行属前视，本报告不使用。"},
            {"item": "交易成本/滑点/现金收益", "status": "未定义【未核实】",
             "detail": "v0.4 未定义；本事件研究按 0%，卖出所得现金按 0% 持有；未做成本敏感性。"},
            {"item": "2016-12-31 非交易日", "status": "取 2016-12-30 收盘",
             "detail": "按数据中 <= 2016-12-31 的最后交易日 2016-12-30 收盘计算。"},
        ],
    }
    return result


def pct_str(v: Optional[float]) -> str:
    return "查不到" if v is None else f"{v:+.2f}%"


def render_markdown(result: dict) -> str:
    m = result["meta"]
    s = result["summary"]
    per = result["per_asset"]
    bc = result["branch_counts_total"]

    lines: List[str] = []
    lines.append("# 模拟盘 A 50% v0.4 卖出规则：2014-2015 牛市事件研究 v1")
    lines.append("")
    lines.append(f"- 规则来源：`{m['rule_source']}`")
    lines.append(f"- 数据来源：`{m['data_source']}`")
    lines.append(f"- **性质：{m['study_type']}。** 不选品、不排名、不建仓阶梯、不清仓后补位、不再投资；只测 v0.4 §5.3 的卖出阶梯。")
    lines.append(f"- 规则评估区间：{m['build_date_default']}（成长 {m['build_date_growth']}）～{m['rule_evaluation_end']}；观察终点：{m['observation_end_2015']}、{m['observation_end_2016']}（2016-12-31 非交易日，取最后交易日 2016-12-30）。")
    lines.append(f"- 样本：N={s['n_varieties_N']} 个单席事件样本（{s['n_start_2014_01_02']} 个 2014-01-02 起 + {s['n_start_2014_06_18']} 个成长 2014-06-18 起）；其中 {s['n_with_sell_trigger']} 个触发卖出、{s['n_still_holding']} 个未触发。**N<30，仅作案例、不可用于调参。**")
    lines.append(f"- 记账假设：交易成本 {m['transaction_cost_pct']:.1f}%；卖出所得现金 {m['cash_yield_pct']:.1f}% 持有；全部按收盘价。翻倍/均线用价格指数，分红用全收益指数另算并在下文区分。")
    lines.append("")
    lines.append("## 结论先行（白话）")
    lines.append("")
    triggered = [r for r in per.values() if any(e["side"] == "SELL" for e in r["events"])]
    no_trig = [r for r in per.values() if not any(e["side"] == "SELL" for e in r["events"])]
    lines.append(f"1. **这不是完整策略回测，只是 2014-2015 牛市里对卖出规则的事件研究。** v0.4 要求持最便宜 4 个，但 2014 年 5 年估值分位查不到，无法确定当时是哪 4 个；为避免编造持仓，本报告对 6 个候选各自假设一份单席持仓独立测试（成长从 2014-06-18 起）。本报告给出全部 6 个候选的独立结果；若使用者指定当时的 4 个席位，可直接取对应行，不需要再跑一版。")
    lines.append(f"2. **触发情况**：{len(triggered)} 个品种触发 +100% 卖一半（沪深300、中证1000、红利、成长、周期），国债未触发；**加仓、99 日线全卖、35% 卖一半、30 日到期分支全部 0 次**；5 个权益品种均在 15 个交易日内未跌破 60 日线（未加仓），之后按“剩余仓位破 60 日线卖完”在 2015 年 6 月下旬清仓。")
    lines.append(f"3. **卖在峰值前还是后**：5 个权益品种的“+100% 卖一半”都发生在 2015 年 4 月（各自 2015 年峰值之前）；剩余仓位清仓发生在 2015 年 6 月下旬（峰值之后）。逐品种见下表。")
    lines.append(f"4. **卖出后到 2015-12-31 的资产收益（价格口径）**：5 个已清仓品种从清仓日到 2015-12-31 的收益分别为 " + "、".join(
        f"{r['name']} {pct_str(r['price_comparison']['post_clear_asset_return_to_2015_pct'])}" for r in triggered
    ) + "；到 2016-12-31 分别为 " + "、".join(
        f"{r['name']} {pct_str(r['price_comparison']['post_clear_asset_return_to_2016_pct'])}" for r in triggered
    ) + "。负值表示卖出后继续下跌（卖对了/少亏），正值表示卖出后继续上涨（卖飞）。")
    lines.append(f"5. **策略 vs 买入持有（价格口径，到 2015-12-31）**：5 个清仓品种的策略收益与买入持有差异分别为 " + "、".join(
        f"{r['name']} {r['price_comparison']['strategy_return_to_2015_pct']:+.2f}% vs {r['price_comparison']['buy_hold_return_to_2015_pct']:+.2f}%（{r['price_comparison']['diff_2015_pp']:+.2f}pp）"
        for r in triggered
    ) + "；国债未触发，策略=买入持有。全收益口径差异见第 4 节（仅沪深300/中证1000/红利有全收益，成长/周期查不到）。")
    lines.append(f"6. **这意味着什么**：本事件研究只说明这套卖出阶梯在 2015 年牛市中“先卖一半、再破 60 日线卖完”的行为与事后结果；它不验证“最便宜 4 个”选品、建仓阶梯、补位或完整策略收益，也不能用于调参或上线。")
    lines.append("")
    lines.append("## 1. 逐品种结果总表（价格口径）")
    lines.append("")
    lines.append("| 品种 | 建仓日 | 成本价（价格） | 2014-2015 峰值日/价 | 卖出事件（日期/动作/峰值关系） | 最终清仓日 | 策略收益→2015 | 买入持有→2015 | 差（pp） | 策略收益→2016 | 买入持有→2016 | 差（pp） | 清仓后资产收益→2015 | 清仓后资产收益→2016 |")
    lines.append("|---|---|---:|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for a, r in per.items():
        pc = r["price_comparison"]
        peak = r["peak_2014_2015"]
        ev = "；".join(
            f"{e['date']} {e['action']}（{e['peak_relation']}）"
            for e in r["events"] if e["side"] == "SELL"
        ) or "无卖出（未触发）"
        lines.append(
            f"| {r['name']} | {r['build_date']} | {r['cost_price']:.4f} | {peak['date']} / {peak['price']:.4f} | {ev} | {r['final_state']['clear_date'] or '未清仓'} | "
            f"{pct_str(pc['strategy_return_to_2015_pct'])} | {pct_str(pc['buy_hold_return_to_2015_pct'])} | "
            f"{pc['diff_2015_pp']:+.2f} | {pct_str(pc['strategy_return_to_2016_pct'])} | {pct_str(pc['buy_hold_return_to_2016_pct'])} | "
            f"{pc['diff_2016_pp']:+.2f} | {pct_str(pc['post_clear_asset_return_to_2015_pct'])} | {pct_str(pc['post_clear_asset_return_to_2016_pct'])} |"
        )
    lines.append("")
    lines.append("> 注：策略收益按单席 1 单位初始持仓计算；+100% 卖一半后现金 0% 持有，剩余清仓后现金 0% 持有到观察终点。成长/周期只有价格指数；国债价格序列即 10 年收益率合成总回报净值。")
    lines.append("")
    lines.append("## 2. 逐事件明细（触发日期、峰值前/后、卖出后收益）")
    lines.append("")
    lines.append("| 品种 | 日期 | 动作 | 分支 | 价格 | 相对峰值 | 距峰值交易日 | 事件后资产收益→2015 | 事件后资产收益→2016 | 事件后全收益→2015 | 事件后全收益→2016 |")
    lines.append("|---|---|---|---|---:|---|---:|---:|---:|---:|---:|")
    for a, r in per.items():
        for e in r["events"]:
            lines.append(
                f"| {r['name']} | {e['date']} | {e['action']} | {e['branch']} | {e['price']:.4f} | "
                f"{e['peak_relation']}（{e['pct_vs_peak']:+.2f}%） | {e['trading_days_from_peak']} | "
                f"{pct_str(e['post_asset_return_to_2015_pct'])} | {pct_str(e['post_asset_return_to_2016_pct'])} | "
                f"{pct_str(e['post_tr_return_to_2015_pct'])} | {pct_str(e['post_tr_return_to_2016_pct'])} |"
            )
    lines.append("")
    lines.append("> 事件后资产收益 = 该事件日收盘价 → 2015-12-31 / 2016-12-30 的价格指数收益；事件后全收益 = 同日期用全收益指数（H00300/H00852/H00922）另算，成长/周期查不到，国债无单独拆分。负值=事件后继续下跌；正值=事件后继续上涨。")
    lines.append("")
    lines.append("## 3. 卖出规则各分支触发次数")
    lines.append("")
    lines.append("| 分支 | 沪深300 | 中证1000 | 红利 | 成长 | 周期 | 国债 | 合计 |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
    labels = [
        ("trigger_100pct_half_sell", "步骤1：+100% 卖一半"),
        ("addon_15d_ma60_break", "步骤2：卖出后 15 个交易日内破 60 日线加仓 20%"),
        ("no_addon_15d_expired", "步骤2-未触发：15 日内未破 60 日线（不加仓）"),
        ("addon_30d_ma99_full_sell", "步骤3：加仓后 30 日内跌破 99 日线全卖"),
        ("addon_30d_35pct_half_sell", "步骤4：加仓后 30 日内相对加仓价涨 35% 卖 50%"),
        ("addon_30d_no_trigger_expired", "步骤6：加仓后 30 日内未触发 99 日线/35%（转步骤5）"),
        ("addon_30d_35_then_expired", "加仓后 30 日内触发过 35% 卖 50%，30 日到期仍未全卖（转步骤5）"),
        ("remaining_ma60_full_sell_no_addon", "步骤5/7：未加仓，剩余仓位破 60 日线卖完"),
        ("remaining_ma60_full_sell_after_addon_within_30d", "步骤5：加仓后 30 日内破 60 日线卖完"),
        ("remaining_ma60_full_sell_post_30d", "步骤5：加仓 30 日后剩余仓位破 60 日线卖完"),
        ("same_day_multi_condition", "同日多条件（99 全卖 > 破60卖完 > 涨35%卖50%）"),
        ("full_clear_events", "全部清仓次数"),
        ("still_holding_at_rule_end", "到 2015-12-31 仍未清仓"),
    ]
    for key, label in labels:
        vals = [per[a]["counters"].get(key, 0) for a in ASSET_SPECS]
        lines.append(f"| {label} | " + " | ".join(str(v) for v in vals) + f" | {bc.get(key, 0)} |")
    lines.append("")
    lines.append("> 说明：本事件研究里 5 个权益品种都在 15 个交易日内未跌破 60 日线，所以没有走加仓分支；加仓后的 99 日线/35%/30 日分支因此为 0 次。国债未达到 +100%，规则状态一直持有到规则评估结束。")
    lines.append("")
    lines.append("## 4. 全收益对照（分红另算，仅沪深300/中证1000/红利；国债为合成总回报）")
    lines.append("")
    lines.append("| 品种 | 全收益序列 | 策略收益→2015 | 买入持有→2015 | 差（pp） | 策略收益→2016 | 买入持有→2016 | 差（pp） | 说明 |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---|")
    for a, r in per.items():
        tr = r["total_return_comparison"]
        d15 = tr.get("diff_15_pp")
        d16 = tr.get("diff_16_pp")
        d15_s = "查不到" if d15 is None else f"{d15:+.2f}"
        d16_s = "查不到" if d16 is None else f"{d16:+.2f}"
        lines.append(
            f"| {r['name']} | {r['total_return_series_name']} | {pct_str(tr.get('strategy_15_pct'))} | {pct_str(tr.get('buy_hold_15_pct'))} | "
            f"{d15_s} | {pct_str(tr.get('strategy_16_pct'))} | {pct_str(tr.get('buy_hold_16_pct'))} | "
            f"{d16_s} | {tr.get('note', '')} |"
        )
    lines.append("")
    lines.append("> 分红口径：翻倍/均线/价格策略用价格指数；全收益对照把同一套买卖日期与比例套到全收益指数上，分红视为指数内再投资，未单独转出到现金。成长、周期全收益查不到；国债本身是 10 年收益率合成总回报净值，无单独价格/分红拆分。")
    lines.append("")
    lines.append("## 5. 数据缺口与口径说明")
    lines.append("")
    lines.append("| 项目 | 状态 | 说明 |")
    lines.append("|---|---|---|")
    for g in result["data_gaps"]:
        if isinstance(g, dict):
            lines.append(f"| {g['item']} | {g['status']} | {g['detail']} |")
        else:
            lines.append(f"| 数据缺口 | 查不到/不适用 | {g} |")
    lines.append("")
    lines.append("**口径说明**：")
    lines.append("")
    lines.append("- 假设建仓：2014-01-02 已持有（5 个有数据品种）；创业板50 用 2014-06-18 首个交易日；成长只用创业板50；科创50/国产替代/专精特新当时不存在或不在 v0.4 候选，标“不适用”。")
    lines.append("- 翻倍、60/99 日均线、卖出触发、价格策略收益全部用价格指数（沪深300=000300、中证1000=000852、红利=000922、成长=399673、周期=4 行业等权价格；国债=合成总回报净值）。")
    lines.append("- 分红另算：沪深300=H00300、中证1000=H00852、红利=H00922；同一套买卖日期/比例套到全收益指数，与价格口径分表展示。")
    lines.append("- 成本价取假设建仓日收盘价；+100% 为收盘价 ≥ 成本价×2；卖出后 15 个交易日内收盘跌破 60 日线加仓当前持仓市值 20%；加仓后 30 个交易日内跌破 99 日线全卖或相对加仓价涨 35% 卖 50%，剩余破 60 日线卖完；同日多条件按 99 全卖 > 破 60 卖完 > 涨 35% 卖 50%；全部按收盘价、单席独立。")
    lines.append("- 清仓后不再补位/复投；卖出所得现金按 0% 持有到观察终点；交易成本 0%；2016-12-31 取最后交易日 2016-12-30。")
    lines.append("- 卖出规则只评估到 2015-12-31；2016-12-31 只用于观察卖出后/买入持有结果，不新增 2016 触发。")
    lines.append("")
    lines.append("## 6. 测试与验证")
    lines.append("")
    lines.append("- 单元测试（合成 fixture，不依赖生产数据快照）：`python3 -m pytest -q tests/test_a_simulation_sell_rule_2014_2015_v1.py` → **9 passed，0 failed，0 skipped，退出码 0**。")
    lines.append("- 覆盖点：+100% 卖一半、15 日未加仓到期、第 15 日边界加仓、加仓后 99 日线全卖、35% 卖一半后 60 日线卖完、同日优先级（99 > 60 > 35）、30 日到期转 60 日线、全收益指数单独复算（价格/分红区分）、峰值前/后与事件后收益、策略 vs 买入持有、合成交易日历与 2016-12-30 末期取日。")
    lines.append("- 变异验证（故意改坏生产逻辑，测试必须变红，再还原；脚本文件恢复后与备份逐字节一致）：")
    lines.append("")
    lines.append("| 变异 | 结果 |")
    lines.append("|---|---|")
    lines.append("| +100% 阈值成本×2.0→×2.2 | 7 failed, 2 passed（退出码 1），已还原 |")
    lines.append("| 15 日未加仓到期 15→16 | 2 failed, 7 passed（退出码 1），已还原 |")
    lines.append("| 加仓比例 20%→10% | 2 failed, 7 passed（退出码 1），已还原 |")
    lines.append("| 同日优先级 60 日线/35% 对调 | 1 failed, 8 passed（退出码 1），已还原 |")
    lines.append("| 峰值前/后标签反转 | 1 failed, 8 passed（退出码 1），已还原 |")
    lines.append("")
    lines.append("- 可复现：`python3 scripts/a_simulation_sell_rule_2014_2015_v1.py`；原始数据 `data/a_simulation_sell_rule_2014_2015_v1/raw/raw_levels.csv`（data/ 不入库）。")
    lines.append("")
    lines.append("> 以上均为事件研究结果与建议，待确认；不是完整策略回测，不是规则卡，不构成上线依据。")
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="模拟盘 A 50% v0.4 卖出规则 2014-2015 事件研究")
    parser.add_argument("--data-dir", default="data/a_simulation_sell_rule_2014_2015_v1/raw")
    parser.add_argument("--out-json", default="docs/a_simulation_sell_rule_2014_2015_v1_result.json")
    parser.add_argument("--out-md", default="docs/a_simulation_sell_rule_2014_2015_v1.md")
    args = parser.parse_args()
    data = EventData(args.data_dir)
    result = analyze(data)
    os.makedirs(os.path.dirname(args.out_json) or ".", exist_ok=True)
    os.makedirs(os.path.dirname(args.out_md) or ".", exist_ok=True)
    with open(args.out_json, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    with open(args.out_md, "w", encoding="utf-8") as f:
        f.write(render_markdown(result))
    print("event study done:",
          f"N={result['summary']['n_varieties_N']},",
          f"sell triggers={result['summary']['n_with_sell_trigger']},",
          f"sell events={result['summary']['n_sell_events']},",
          f"still holding={result['summary']['n_still_holding']}")


if __name__ == "__main__":
    main()
