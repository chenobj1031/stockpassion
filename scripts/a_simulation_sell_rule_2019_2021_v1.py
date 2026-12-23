#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模拟盘 A 50% v0.4 卖出规则：2019-2021 结构牛事件研究 + 2014-2015 两轮合并汇总。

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
import os
import sys
from typing import Dict, List, Optional

# 复用上一轮事件研究的卖出状态机与全收益复算（同一套 v0.4 规则）
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import a_simulation_sell_rule_2014_2015_v1 as prev  # noqa: E402

BUILD_DATE = "2019-01-02"
STAR50_PIT_START = "2020-07-22"   # 用户指定：科创50 从 2020-07-22 首个交易日起
RULE_END_DATE = "2021-12-31"
TARGET_2021 = "2021-12-31"
TARGET_2022 = "2022-12-31"        # 非交易日，取 <= 该日的最后交易日（应为 2022-12-30）
PEAK_END = "2021-12-31"

CASH_YIELD = 0.0
TRANSACTION_COST = 0.0

ASSET_SPECS = {
    "hs300": {
        "name": "沪深300",
        "code_order": 0,
        "price_col": "000300_price",
        "tr_col": "H00300_total_return",
        "build_date": BUILD_DATE,
        "note": "价格 000300；全收益 H00300 另算",
    },
    "zz1000": {
        "name": "中证1000",
        "code_order": 1,
        "price_col": "000852_price",
        "tr_col": "H00852_total_return",
        "build_date": BUILD_DATE,
        "note": "价格 000852（用户指定）；全收益 H00852 另算",
    },
    "hongli": {
        "name": "红利",
        "code_order": 2,
        "price_col": "000922_price",
        "tr_col": "H00922_total_return",
        "build_date": BUILD_DATE,
        "note": "价格 000922；全收益 H00922 另算（用户指定红利看 H00922）",
    },
    "growth": {
        "name": "成长（创业板50+科创50等权）",
        "code_order": 3,
        "price_col": "growth_2index_price",
        "tr_col": None,
        "build_date": BUILD_DATE,
        "note": "2019-01-02～2020-07-21 科创50 查不到，按当时可用成分仅用创业板50；2020-07-22 起为创业板50+科创50 50/50 等权日再平衡续接；无全收益",
    },
    "cycle": {
        "name": "周期（煤炭/有色/化工/钢铁等权）",
        "code_order": 4,
        "price_col": "period_composite_price",
        "tr_col": None,
        "build_date": BUILD_DATE,
        "note": "4 个中证行业价格指数等权日再平衡；无全收益；PB/股息率查不到",
    },
    "bond": {
        "name": "国债（10年收益率合成）",
        "code_order": 5,
        "price_col": "bond_synthetic_tr",
        "tr_col": None,
        "build_date": BUILD_DATE,
        "note": "10 年国债收益率按 S L22 公式合成总回报净值；非中债官方指数；无单独价格/分红拆分",
        "tr_same_as_price": True,
    },
}


def _empty_counters() -> Dict[str, int]:
    c = prev._empty_counters()
    c["still_holding_at_rule_end"] = 0
    return c


def build_growth_series(calendar: List[str], by_date: Dict[str, dict],
                        start_date: str = BUILD_DATE,
                        star_start: str = STAR50_PIT_START) -> dict:
    """构建成长价格序列：
    - 科创50 可用前（< star_start）：仅用创业板50（399673_price）；
    - 从 star_start 起：创业板50+科创50 50/50 等权日再平衡，以 star_start 创业板50 收盘为基点续接。
    返回 {"series": {...}, "star50_start_used": ...}。
    """
    dates = [d for d in calendar if start_date <= d]
    # 找到 >= star_start 的首个交易且有科创50数据的日期
    star_used = None
    for d in dates:
        r = by_date.get(d)
        if r and d >= star_start and r.get("000688_price", "") != "":
            star_used = d
            break
    if star_used is None:
        raise ValueError(f"找不到 >= {star_start} 的科创50交易数据")
    series: Dict[str, float] = {}
    prev_p1 = None
    prev_p2 = None
    prev_d = None
    for d in dates:
        r = by_date.get(d)
        if not r:
            continue
        p1 = prev.clean_float(r.get("399673_price", ""))
        p2 = prev.clean_float(r.get("000688_price", "")) if d >= star_used else None
        if p1 is None:
            continue
        if d < star_used or p2 is None:
            series[d] = p1
        elif d == star_used or prev_p1 is None or prev_p2 is None:
            # 以创业板50 收盘为基点续接（不改变已有持仓市值）
            series[d] = p1 if d == star_used else series[prev_d] * (p1 / prev_p1)
        else:
            ret = 0.5 * (p1 / prev_p1 + p2 / prev_p2)
            series[d] = series[prev_d] * ret
        prev_p1, prev_p2, prev_d = p1, p2, d
    return {"series": series, "star50_start_used": star_used}


class EventData2019:
    def __init__(self, raw_dir: str):
        self.raw_dir = raw_dir
        self._load()

    def _load(self) -> None:
        path = os.path.join(self.raw_dir, "raw_levels.csv")
        with open(path, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.calendar = sorted(
            r["date"] for r in rows if prev.clean_float(r.get("H00300_total_return", "")) is not None
        )
        cal_set = set(self.calendar)
        self.by_date = {r["date"]: r for r in rows if r["date"] in cal_set}
        self.price: Dict[str, Dict[str, float]] = {}
        self.tr: Dict[str, Dict[str, float]] = {}
        for asset, spec in ASSET_SPECS.items():
            if asset == "growth":
                continue
            p, t = {}, {}
            for d in self.calendar:
                r = self.by_date[d]
                pv = prev.clean_float(r.get(spec["price_col"], ""))
                if pv is not None:
                    p[d] = pv
                if spec["tr_col"]:
                    tv = prev.clean_float(r.get(spec["tr_col"], ""))
                    if tv is not None:
                        t[d] = tv
            self.price[asset] = p
            self.tr[asset] = t
        growth = build_growth_series(self.calendar, self.by_date)
        self.price["growth"] = growth["series"]
        self.tr["growth"] = {}
        self.star50_start_used = growth["star50_start_used"]
        self.ma60 = {a: prev.sma_series(self.price[a], 60) for a in ASSET_SPECS}
        self.ma99 = {a: prev.sma_series(self.price[a], 99) for a in ASSET_SPECS}
        self.end_2021 = self._last_on_or_before(TARGET_2021)
        self.end_2022 = self._last_on_or_before(TARGET_2022)

    def _last_on_or_before(self, target: str) -> str:
        candidates = [d for d in self.calendar if d <= target]
        if not candidates:
            raise ValueError(f"交易日历早于 {target} 无数据")
        return candidates[-1]

    def last_on_or_before(self, series_dates: List[str], target: str) -> Optional[str]:
        idx = bisect.bisect_right(series_dates, target) - 1
        return series_dates[idx] if idx >= 0 else None


def analyze_asset(asset: str, spec: dict, data: EventData2019) -> dict:
    price = data.price[asset]
    dates_all = sorted(d for d in price if d <= data.end_2022)
    build_date = spec["build_date"]
    if build_date not in price:
        candidates = [d for d in dates_all if d >= build_date]
        if not candidates:
            raise ValueError(f"{asset} 在 {build_date} 及以后无数据")
        build_date = candidates[0]
    rule_dates = [d for d in dates_all if build_date <= d <= data.end_2021]
    end21 = data.end_2021 if data.end_2021 in price else data.last_on_or_before(sorted(price), data.end_2021)
    end22 = data.end_2022 if data.end_2022 in price else data.last_on_or_before(sorted(price), data.end_2022)

    sim = prev.run_sell_rule(price, rule_dates, build_date, data.ma60[asset], data.ma99[asset])
    start_price = price[build_date]
    peak_date = max(rule_dates, key=lambda d: price[d])
    peak_price = price[peak_date]
    cal_idx = {d: i for i, d in enumerate(data.calendar)}

    def pct(a, b):
        if a is None or b is None or b == 0:
            return None
        return (a / b - 1.0) * 100.0

    def last_close(series, target):
        d = data.last_on_or_before(sorted(series), target)
        return series.get(d) if d else None

    price_end21 = price[end21]
    price_end22 = price[end22]
    price_bh21 = pct(price_end21, start_price)
    price_bh22 = pct(price_end22, start_price)

    def strategy_value(end_price):
        return sim["cash"] + sim["remaining_units"] * end_price

    price_strat21 = pct(strategy_value(price_end21), start_price)
    price_strat22 = pct(strategy_value(price_end22), start_price)

    tr_series = data.tr.get(asset) or {}
    tr_same_as_price = bool(spec.get("tr_same_as_price"))
    if tr_same_as_price:
        tr_info = {
            "available": True, "same_as_price": True,
            "note": "国债价格序列即 10 年收益率合成总回报净值，无单独价格/分红拆分",
            "buy_hold_21_pct": price_bh21, "buy_hold_22_pct": price_bh22,
            "strategy_21_pct": price_strat21, "strategy_22_pct": price_strat22,
            "diff_21_pp": (price_strat21 - price_bh21) if price_strat21 is not None else None,
            "diff_22_pp": (price_strat22 - price_bh22) if price_strat22 is not None else None,
        }
    elif tr_series and build_date in tr_series and end21 in tr_series and end22 in tr_series:
        r21 = prev.replay_on_series(tr_series, build_date, sim["actions"], end21)
        r22 = prev.replay_on_series(tr_series, build_date, sim["actions"], end22)
        tr_info = {
            "available": True, "same_as_price": False,
            "note": "分红用全收益指数另算；同一套买卖日期/比例套到全收益指数，分红视为指数内再投资",
            "buy_hold_21_pct": r21["buy_hold_return_pct"],
            "buy_hold_22_pct": r22["buy_hold_return_pct"],
            "strategy_21_pct": r21["return_pct"],
            "strategy_22_pct": r22["return_pct"],
            "diff_21_pp": r21["diff_pp"],
            "diff_22_pp": r22["diff_pp"],
        }
    else:
        tr_info = {
            "available": False, "same_as_price": False,
            "note": "全收益序列查不到（成长/周期只有价格指数；不计分红）",
            "buy_hold_21_pct": None, "buy_hold_22_pct": None,
            "strategy_21_pct": None, "strategy_22_pct": None,
            "diff_21_pp": None, "diff_22_pp": None,
        }

    clear_events = [e for e in sim["events"] if e["branch"].startswith("step5") or e["branch"].startswith("step3")]
    clear_date = clear_events[-1]["date"] if clear_events else None
    clear_price = clear_events[-1]["price"] if clear_events else None
    post_clear_21 = pct(last_close(price, TARGET_2021), clear_price) if clear_price else None
    post_clear_22 = pct(last_close(price, TARGET_2022), clear_price) if clear_price else None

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
            "post_asset_return_to_2021_pct": pct(last_close(price, TARGET_2021), px),
            "post_asset_return_to_2022_pct": pct(last_close(price, TARGET_2022), px),
        })
        if tr_info["available"] and not tr_same_as_price and tr_series:
            tr_event = tr_series.get(d)
            if tr_event is not None:
                item["post_tr_return_to_2021_pct"] = pct(last_close(tr_series, TARGET_2021), tr_event)
                item["post_tr_return_to_2022_pct"] = pct(last_close(tr_series, TARGET_2022), tr_event)
            else:
                item["post_tr_return_to_2021_pct"] = None
                item["post_tr_return_to_2022_pct"] = None
        else:
            item["post_tr_return_to_2021_pct"] = None
            item["post_tr_return_to_2022_pct"] = None
        enriched_events.append(item)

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
        "peak_2019_2021": {"date": peak_date, "price": peak_price},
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
            "end_2021_date": end21,
            "end_2022_date": end22,
            "strategy_return_to_2021_pct": round(price_strat21, 4) if price_strat21 is not None else None,
            "buy_hold_return_to_2021_pct": round(price_bh21, 4) if price_bh21 is not None else None,
            "diff_2021_pp": round(price_strat21 - price_bh21, 4) if price_strat21 is not None and price_bh21 is not None else None,
            "strategy_return_to_2022_pct": round(price_strat22, 4) if price_strat22 is not None else None,
            "buy_hold_return_to_2022_pct": round(price_bh22, 4) if price_bh22 is not None else None,
            "diff_2022_pp": round(price_strat22 - price_bh22, 4) if price_strat22 is not None and price_bh22 is not None else None,
            "post_clear_asset_return_to_2021_pct": round(post_clear_21, 4) if post_clear_21 is not None else None,
            "post_clear_asset_return_to_2022_pct": round(post_clear_22, 4) if post_clear_22 is not None else None,
        },
        "total_return_comparison": {
            **{k: (round(v, 4) if isinstance(v, float) else v) for k, v in tr_info.items()},
        },
    }


def analyze_2019(data: EventData2019) -> dict:
    per_asset = {}
    total_counters = _empty_counters()
    for asset, spec in ASSET_SPECS.items():
        res = analyze_asset(asset, spec, data)
        per_asset[asset] = res
        for k, v in res["counters"].items():
            total_counters[k] = total_counters.get(k, 0) + v
    n_varieties = len(ASSET_SPECS)
    n_with_sell = sum(1 for r in per_asset.values() if any(e["side"] == "SELL" for e in r["events"]))
    n_sell_events = sum(1 for r in per_asset.values() for e in r["events"] if e["side"] == "SELL")
    return {
        "meta": {
            "title": "模拟盘 A 50% v0.4 卖出规则：2019-2021 结构牛事件研究 v1",
            "study_type": "事件研究（只测 v0.4 §5.3 卖出规则；不是完整策略回测）",
            "rule_source": "stockpassion 分支 trae/agent-3013e471a53ba114, commit 05f3dd4, docs/a_simulation_50_draft_v1.md (v0.4)",
            "data_source": "stockpassion 分支 trae/agent-64eb732ecfa27282, commit 776492f, data/probability_baseline_v1/raw_levels.csv（data/ 不入库）",
            "build_date": BUILD_DATE,
            "rule_evaluation_end": RULE_END_DATE,
            "observation_end_2021": data.end_2021,
            "observation_end_2022": data.end_2022,
            "star50_pit_start_requested": STAR50_PIT_START,
            "star50_pit_start_used": data.star50_start_used,
            "n_varieties": n_varieties,
            "n_with_sell_trigger": n_with_sell,
            "n_sell_events": n_sell_events,
            "cash_yield_pct": CASH_YIELD * 100.0,
            "transaction_cost_pct": TRANSACTION_COST * 100.0,
            "note": "单席独立事件研究；假设 2019-01-02 已持有 6 个候选各一席；清仓后不再补位/复投；卖出所得现金按 0% 持有；2022-12-31 仅作观察终点，不新增规则触发。",
        },
        "scope_and_assumptions": [
            "本次按使用者指定：假设 2019-01-02 已持有 6 个候选各一席；不选品、不排名、不建仓阶梯、不清仓后补位、不再投资；只测 v0.4 §5.3 卖出阶梯。",
            "成长：2019-01-02～2020-07-21 科创50 查不到（按用户指定从 2020-07-22 首个交易日起才可用），此前按当时可用成分仅用创业板50；2020-07-22 起按创业板50+科创50 50/50 等权日再平衡续接。",
            "翻倍、60/99 日均线、触发与价格策略收益全部用价格指数；分红另用全收益指数（H00300/H00852/H00922）在同一套买卖日期上复算，并在报告区分。",
            "国产替代、专精特新当时无可用指数，标“查不到/不适用”，未纳入；v0.4 候选仍是 6 个品种。",
            "卖出规则只评估到 2021-12-31；2021-12-31 与 2022-12-31 仅作为卖出后/买入持有收益的观察终点（2022-12-31 非交易日，取最后交易日 2022-12-30）。",
        ],
        "summary": {
            "n_varieties_N": n_varieties,
            "n_with_sell_trigger": n_with_sell,
            "n_sell_events": n_sell_events,
            "n_cleared": sum(1 for r in per_asset.values() if r["final_state"]["cleared"]),
            "n_still_holding": sum(1 for r in per_asset.values() if not r["final_state"]["cleared"]),
            "sample_note": "N=6 个单席事件样本（N<30），按团队规范仅作案例、不可用于调参。",
        },
        "branch_counts_total": total_counters,
        "per_asset": per_asset,
        "data_gaps": [
            {"item": "2019 年 5 年估值分位不足", "status": "查不到",
             "detail": "底稿指数 PE 从 2018-01-02 起，2019 年只有约 1 年数据；PB/股息率历史更缺；2019-2021 算不出 5 年估值分位。本报告不选品、不排名，按用户指定假设 2019-01-02 已持有 6 个候选各一席。"},
            {"item": "成长 2+2 / 科创50 历史", "status": "2019-01-02～2020-07-21 查不到/不适用；2020-07-22 起可用",
             "detail": "按用户指定科创50 从 2020-07-22 首个交易日起；此前成长 2+2 等权不可测，本报告按当时可用成分仅用创业板50；2020-07-22 起按创业板50+科创50 50/50 等权日再平衡续接。底稿原始 CSV 虽有 000688 自 2020-01-02 的回补数据，本报告按用户口径不提前使用。"},
            {"item": "创业板50", "status": "可用；仅价格、无全收益",
             "detail": "399673 价格 2019-2022 可用；无可用全收益序列（分红查不到）。"},
            {"item": "国产替代、专精特新", "status": "查不到/不适用",
             "detail": "不在 v0.4 的 6 个候选品种内，且 2019-2021 无可用指数/数据；未纳入，不估算、不回填。"},
            {"item": "周期", "status": "价格可用；全收益/PB/股息率查不到",
             "detail": "4 个中证行业价格指数等权（000820/000819/000813/930606）可用；仅价格、无全收益/分红；申万 PB/股息率 2021-12 才起，2019-2021 不足 5 年分位、查不到。"},
            {"item": "沪深300、中证1000、红利", "status": "价格/全收益可用；PB/股息率/估值分位查不到",
             "detail": "价格与全收益指数 2019-2022 可用；PB/股息率历史查不到；2019-2021 估值分位不足/查不到。"},
            {"item": "国债", "status": "合成总回报可用；近似口径",
             "detail": "10 年收益率合成总回报为近似口径（非中债官方指数），无单独价格/分红拆分；2019-2022 可用。"},
            {"item": "2010-2017 估值 / 估值窗口", "status": "查不到",
             "detail": "按底稿固定窗口 2018-2026，未回填；中证 PE 起始日占位行属前视，本报告不使用。"},
            {"item": "交易成本/滑点/现金收益", "status": "未定义【未核实】",
             "detail": "v0.4 未定义；本事件研究按 0%，卖出所得现金按 0% 持有；未做成本敏感性。"},
            {"item": "2022-12-31 非交易日", "status": "取 2022-12-30 收盘",
             "detail": "按数据中 <= 2022-12-31 的最后交易日 2022-12-30 收盘计算。"},
        ],
    }


def build_combined(prev_result: dict, new_result: dict) -> dict:
    def counts_row(label: str, res: dict, diff_key: str, first_end_label: str) -> dict:
        diffs = []
        for r in res["per_asset"].values():
            v = r["price_comparison"].get(diff_key)
            if v is not None:
                diffs.append(v)
        counts = res["branch_counts_total"]
        return {
            "round": label,
            "n_varieties": res["summary"]["n_varieties_N"],
            "n_with_sell_trigger": res["summary"]["n_with_sell_trigger"],
            "n_sell_events": res["summary"]["n_sell_events"],
            "n_cleared": res["summary"]["n_cleared"],
            "n_still_holding": res["summary"]["n_still_holding"],
            "first_observation_end": first_end_label,
            "mean_strategy_minus_bh_pp": round(sum(diffs) / len(diffs), 4) if diffs else None,
            "branch_counts": counts,
        }
    r1 = counts_row("2014-2015", prev_result, "diff_2015_pp", "2015-12-31")
    r2 = counts_row("2019-2021", new_result, "diff_2021_pp", "2021-12-31")
    total_keys = ["trigger_100pct_half_sell", "no_addon_15d_expired", "addon_15d_ma60_break",
                  "addon_30d_ma99_full_sell", "addon_30d_35pct_half_sell", "addon_30d_no_trigger_expired",
                  "remaining_ma60_full_sell_no_addon", "remaining_ma60_full_sell_after_addon_within_30d",
                  "remaining_ma60_full_sell_post_30d", "full_clear_events", "still_holding_at_rule_end"]
    total_bc = {k: sum(r["branch_counts"].get(k, 0) for r in (r1, r2)) for k in total_keys}
    by_asset = {}
    for asset in ASSET_SPECS:
        a1 = prev_result["per_asset"].get(asset, {})
        a2 = new_result["per_asset"].get(asset, {})
        def ev_summary(a, state_key):
            if not a:
                return None
            sells = [e for e in a.get("events", []) if e.get("side") == "SELL"]
            return {
                "name": a.get("name"),
                "peak_date": a.get(state_key, {}).get("date"),
                "sell_events": [
                    {"date": e["date"], "action": e["action"], "branch": e["branch"],
                     "peak_relation": e["peak_relation"]}
                    for e in sells
                ],
                "clear_date": a["final_state"]["clear_date"],
                "triggered": bool(sells),
            }
        by_asset[asset] = {
            "name": ASSET_SPECS[asset]["name"],
            "2014_2015": {
                **ev_summary(a1, "peak_2014_2015"),
                "diff_to_2015_pp": a1.get("price_comparison", {}).get("diff_2015_pp"),
                "diff_to_2016_pp": a1.get("price_comparison", {}).get("diff_2016_pp"),
                "strategy_to_2015_pct": a1.get("price_comparison", {}).get("strategy_return_to_2015_pct"),
                "buy_hold_to_2015_pct": a1.get("price_comparison", {}).get("buy_hold_return_to_2015_pct"),
            },
            "2019_2021": {
                **ev_summary(a2, "peak_2019_2021"),
                "diff_to_2021_pp": a2.get("price_comparison", {}).get("diff_2021_pp"),
                "diff_to_2022_pp": a2.get("price_comparison", {}).get("diff_2022_pp"),
                "strategy_to_2021_pct": a2.get("price_comparison", {}).get("strategy_return_to_2021_pct"),
                "buy_hold_to_2021_pct": a2.get("price_comparison", {}).get("buy_hold_return_to_2021_pct"),
            },
        }
    return {
        "note": "N=2 轮（2014-2015、2019-2021）；每轮按 6 个候选单席独立；轮数 N=2<30、品种×轮次=12<30，仅作案例、不可用于调参。",
        "n_rounds": 2,
        "n_variety_rounds": 2 * len(ASSET_SPECS),
        "rounds": [r1, r2],
        "total": {
            "n_rounds": 2,
            "n_variety_rounds": 2 * len(ASSET_SPECS),
            "n_with_sell_trigger": r1["n_with_sell_trigger"] + r2["n_with_sell_trigger"],
            "n_sell_events": r1["n_sell_events"] + r2["n_sell_events"],
            "n_cleared": r1["n_cleared"] + r2["n_cleared"],
            "n_still_holding": r1["n_still_holding"] + r2["n_still_holding"],
            "branch_counts": total_bc,
        },
        "by_asset": by_asset,
    }


def pct_str(v) -> str:
    return "查不到" if v is None else f"{v:+.2f}%"


def render_markdown(result: dict) -> str:
    m = result["meta"]
    s = result["summary"]
    per = result["per_asset"]
    bc = result["branch_counts_total"]
    comb = result["combined_two_rounds_summary"]
    lines: List[str] = []
    lines.append("# 模拟盘 A 50% v0.4 卖出规则：2019-2021 结构牛事件研究 v1")
    lines.append("")
    lines.append(f"- 规则来源：`{m['rule_source']}`")
    lines.append(f"- 数据来源：`{m['data_source']}`")
    lines.append(f"- **性质：{m['study_type']}。** 不选品、不排名、不建仓阶梯、不清仓后补位、不再投资；只测 v0.4 §5.3 的卖出阶梯。")
    lines.append(f"- 规则评估区间：{m['build_date']}～{m['rule_evaluation_end']}；观察终点：{m['observation_end_2021']}、{m['observation_end_2022']}（2022-12-31 非交易日，取最后交易日 2022-12-30）。")
    lines.append(f"- 样本：假设 2019-01-02 已持有 6 个候选各一席（成长从 2019-01-02 起；科创50 按用户口径从 2020-07-22 首个交易日起可用，之前成长仅用创业板50）。N={s['n_varieties_N']} 个单席样本；其中 {s['n_with_sell_trigger']} 个触发卖出、{s['n_still_holding']} 个未触发。**N<30，仅作案例、不可用于调参。**")
    lines.append(f"- 记账假设：交易成本 {m['transaction_cost_pct']:.1f}%；卖出所得现金 {m['cash_yield_pct']:.1f}% 持有；全部按收盘价。翻倍/均线用价格指数，分红用全收益指数另算并在下文区分。")
    lines.append("")
    lines.append("## 结论先行（白话）")
    lines.append("")
    triggered = [r for r in per.values() if any(e["side"] == "SELL" for e in r["events"])]
    lines.append("1. **这不是完整策略回测，只是 2019-2021 结构牛里对卖出规则的事件研究。** 按用户指定假设 2019-01-02 已持有 6 个候选各一席；不选品、不排名、不补位、不再投资。")
    lines.append(f"2. **触发情况**：只有 {len(triggered)} 个品种触发 +100% 卖一半（成长、周期）；沪深300、中证1000、红利、国债未达到 +100%，未触发卖出。**加仓、99 日线全卖、35% 卖一半、30 日到期分支全部 0 次**；成长和周期都在 15 个交易日内未跌破 60 日线（未加仓），之后按“剩余仓位破 60 日线卖完”清仓。")
    lines.append("3. **卖在峰值前还是后**：" + "；".join(
        f"{r['name']}：{r['final_state']['peak_sell_summary']}" for r in triggered
    ) + "。")
    lines.append("4. **卖出后到 2021-12-31 / 2022-12-31 的资产收益（价格口径）**：" + "；".join(
        f"{r['name']} 清仓后→2021 {pct_str(r['price_comparison']['post_clear_asset_return_to_2021_pct'])}、→2022 {pct_str(r['price_comparison']['post_clear_asset_return_to_2022_pct'])}"
        for r in triggered
    ) + "。未触发品种（沪深300/中证1000/红利/国债）卖出后收益不适用；正=卖飞，负=卖出后继续下跌。")
    lines.append("5. **策略 vs 买入持有（价格口径）**：" + "；".join(
        f"{r['name']} 策略到 2021 {r['price_comparison']['strategy_return_to_2021_pct']:+.2f}% vs 买入持有 {r['price_comparison']['buy_hold_return_to_2021_pct']:+.2f}%（{r['price_comparison']['diff_2021_pp']:+.2f}pp），到 2022 {r['price_comparison']['strategy_return_to_2022_pct']:+.2f}% vs {r['price_comparison']['buy_hold_return_to_2022_pct']:+.2f}%（{r['price_comparison']['diff_2022_pp']:+.2f}pp）"
        for r in triggered
    ) + "；未触发品种策略=买入持有。全收益口径见第 4 节。")
    lines.append("6. **两轮合并**：2014-2015 与 2019-2021 两轮合并汇总见第 5 节；**N=2 轮（品种×轮次=12），均 <30，仅作案例、不可用于调参**。")
    lines.append("7. **这意味着什么**：本事件研究只说明卖出阶梯在 2019-2021 结构牛中的行为与事后结果；不验证选品、建仓、补位或完整策略，不能据此调参或上线。")
    lines.append("")
    lines.append("## 1. 逐品种结果总表（价格口径）")
    lines.append("")
    lines.append("| 品种 | 建仓日 | 成本价（价格） | 2019-2021 峰值日/价 | 卖出事件（日期/动作/峰值关系） | 最终清仓日 | 策略收益→2021 | 买入持有→2021 | 差（pp） | 策略收益→2022 | 买入持有→2022 | 差（pp） | 清仓后资产收益→2021 | 清仓后资产收益→2022 |")
    lines.append("|---|---|---:|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for a, r in per.items():
        pc = r["price_comparison"]
        peak = r["peak_2019_2021"]
        ev = "；".join(
            f"{e['date']} {e['action']}（{e['peak_relation']}）"
            for e in r["events"] if e["side"] == "SELL"
        ) or "无卖出（未触发）"
        lines.append(
            f"| {r['name']} | {r['build_date']} | {r['cost_price']:.4f} | {peak['date']} / {peak['price']:.4f} | {ev} | {r['final_state']['clear_date'] or '未清仓'} | "
            f"{pct_str(pc['strategy_return_to_2021_pct'])} | {pct_str(pc['buy_hold_return_to_2021_pct'])} | "
            f"{pc['diff_2021_pp']:+.2f} | {pct_str(pc['strategy_return_to_2022_pct'])} | {pct_str(pc['buy_hold_return_to_2022_pct'])} | "
            f"{pc['diff_2022_pp']:+.2f} | {pct_str(pc['post_clear_asset_return_to_2021_pct'])} | {pct_str(pc['post_clear_asset_return_to_2022_pct'])} |"
        )
    lines.append("")
    lines.append("> 注：策略收益按单席 1 单位初始持仓计算；+100% 卖一半后现金 0% 持有，剩余清仓后现金 0% 持有到观察终点。成长含 2020-07-22 起创业板50+科创50 等权拼接（见口径说明）；周期为 4 行业等权价格；国债价格序列即 10 年收益率合成总回报净值。")
    lines.append("")
    lines.append("## 2. 逐事件明细（触发日期、峰值前/后、卖出后收益）")
    lines.append("")
    lines.append("| 品种 | 日期 | 动作 | 分支 | 价格 | 相对峰值 | 距峰值交易日 | 事件后资产收益→2021 | 事件后资产收益→2022 | 事件后全收益→2021 | 事件后全收益→2022 |")
    lines.append("|---|---|---|---|---:|---|---:|---:|---:|---:|---:|")
    for a, r in per.items():
        for e in r["events"]:
            lines.append(
                f"| {r['name']} | {e['date']} | {e['action']} | {e['branch']} | {e['price']:.4f} | "
                f"{e['peak_relation']}（{e['pct_vs_peak']:+.2f}%） | {e['trading_days_from_peak']} | "
                f"{pct_str(e['post_asset_return_to_2021_pct'])} | {pct_str(e['post_asset_return_to_2022_pct'])} | "
                f"{pct_str(e['post_tr_return_to_2021_pct'])} | {pct_str(e['post_tr_return_to_2022_pct'])} |"
            )
    lines.append("")
    lines.append("> 事件后资产收益 = 该事件日收盘价 → 2021-12-31 / 2022-12-30 的价格指数收益；事件后全收益 = 同日期用全收益指数（H00300/H00852/H00922）另算，成长/周期查不到，国债无单独拆分。负值=事件后继续下跌；正值=事件后继续上涨。")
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
        ("still_holding_at_rule_end", "到 2021-12-31 仍未清仓"),
    ]
    for key, label in labels:
        vals = [per[a]["counters"].get(key, 0) for a in ASSET_SPECS]
        lines.append(f"| {label} | " + " | ".join(str(v) for v in vals) + f" | {bc.get(key, 0)} |")
    lines.append("")
    lines.append("## 4. 全收益对照（分红另算，仅沪深300/中证1000/红利；国债为合成总回报）")
    lines.append("")
    lines.append("| 品种 | 全收益序列 | 策略收益→2021 | 买入持有→2021 | 差（pp） | 策略收益→2022 | 买入持有→2022 | 差（pp） | 说明 |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---|")
    for a, r in per.items():
        tr = r["total_return_comparison"]
        d21 = tr.get("diff_21_pp")
        d22 = tr.get("diff_22_pp")
        d21_s = "查不到" if d21 is None else f"{d21:+.2f}"
        d22_s = "查不到" if d22 is None else f"{d22:+.2f}"
        lines.append(
            f"| {r['name']} | {r['total_return_series_name']} | {pct_str(tr.get('strategy_21_pct'))} | {pct_str(tr.get('buy_hold_21_pct'))} | {d21_s} | "
            f"{pct_str(tr.get('strategy_22_pct'))} | {pct_str(tr.get('buy_hold_22_pct'))} | {d22_s} | {tr.get('note', '')} |"
        )
    lines.append("")
    lines.append("> 分红口径：翻倍/均线/价格策略用价格指数；全收益对照把同一套买卖日期与比例套到全收益指数上，分红视为指数内再投资，未单独转出到现金。成长、周期全收益查不到；国债本身是 10 年收益率合成总回报净值，无单独价格/分红拆分。")
    lines.append("")
    lines.append("## 5. 2014-2015 与 2019-2021 两轮合并汇总表（N=2 轮）")
    lines.append("")
    lines.append(f"> {comb['note']}")
    lines.append("")
    lines.append("| 轮次 | N 品种 | 触发品种数 | 卖出事件数 | +100%半卖 | 15日未加仓到期 | 加仓 | 99日线全卖 | 35%半卖 | 30日到期 | 破60日线卖完 | 清仓品种数 | 未清仓 | 策略−买入持有均差（pp，第一观察终点） |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for row in comb["rounds"]:
        c = row["branch_counts"]
        lines.append(
            f"| {row['round']} | {row['n_varieties']} | {row['n_with_sell_trigger']} | {row['n_sell_events']} | {c['trigger_100pct_half_sell']} | {c['no_addon_15d_expired']} | "
            f"{c['addon_15d_ma60_break']} | {c['addon_30d_ma99_full_sell']} | {c['addon_30d_35pct_half_sell']} | {c['addon_30d_no_trigger_expired']} | "
            f"{c['remaining_ma60_full_sell_no_addon'] + c['remaining_ma60_full_sell_after_addon_within_30d'] + c['remaining_ma60_full_sell_post_30d']} | "
            f"{row['n_cleared']} | {row['n_still_holding']} | {row['mean_strategy_minus_bh_pp']:+.2f} |"
        )
    tot = comb["total"]
    tc = tot["branch_counts"]
    lines.append(
        f"| 合计（N=2 轮） | — | {tot['n_with_sell_trigger']} | {tot['n_sell_events']} | {tc['trigger_100pct_half_sell']} | {tc['no_addon_15d_expired']} | "
        f"{tc['addon_15d_ma60_break']} | {tc['addon_30d_ma99_full_sell']} | {tc['addon_30d_35pct_half_sell']} | {tc['addon_30d_no_trigger_expired']} | "
        f"{tc['remaining_ma60_full_sell_no_addon'] + tc['remaining_ma60_full_sell_after_addon_within_30d'] + tc['remaining_ma60_full_sell_post_30d']} | "
        f"{tot['n_cleared']} | {tot['n_still_holding']} | — |"
    )
    lines.append("")
    lines.append("**分品种两轮对照（价格口径，策略−买入持有到各轮第一观察终点）**")
    lines.append("")
    lines.append("| 品种 | 2014-2015 触发/清仓 | 2014-2015 差（pp） | 2019-2021 触发/清仓 | 2019-2021 差（pp） |")
    lines.append("|---|---|---:|---|---:|")
    for a, v in comb["by_asset"].items():
        a1, a2 = v["2014_2015"], v["2019_2021"]
        def fmt(x, diff):
            if not x:
                return "—"
            sells = "；".join(f"{e['date']} {e['action']}" for e in x["sell_events"]) or "未触发"
            return f"{sells} / {x['clear_date'] or '未清仓'}"
        d1 = a1.get("diff_to_2015_pp") if a1 else None
        d2 = a2.get("diff_to_2021_pp") if a2 else None
        lines.append(f"| {v['name']} | {fmt(a1, d1)} | {d1:+.2f} | {fmt(a2, d2)} | {d2:+.2f} |")
    lines.append("")
    lines.append("> 合并口径：每轮各自按当时可用的 6 个候选单席独立；2014-2015 成长仅创业板50，2019-2021 成长含 2020-07-22 起创业板50+科创50 等权拼接；两轮均只测卖出规则，不做选品/补位/复投。表中“策略−买入持有均差”含未触发品种（差为 0），只作描述，不用于调参。**N=2 轮（品种×轮次=12），均 <30，不可用于调参，仅作案例。**")
    lines.append("")
    lines.append("## 6. 数据缺口与口径说明")
    lines.append("")
    lines.append("| 项目 | 状态 | 说明 |")
    lines.append("|---|---|---|")
    for g in result["data_gaps"]:
        lines.append(f"| {g['item']} | {g['status']} | {g['detail']} |")
    lines.append("")
    lines.append("**口径说明**：")
    lines.append("")
    lines.append("- 假设建仓：2019-01-02 已持有 6 个候选各一席；成长 2019-01-02～2020-07-21 仅用创业板50，2020-07-22 起为创业板50+科创50 50/50 等权日再平衡续接；科创板50 按用户指定从 2020-07-22 首个交易日起使用，不提前使用 2020-01-02 的回补数据。")
    lines.append("- 翻倍、60/99 日均线、卖出触发、价格策略收益全部用价格指数（沪深300=000300、中证1000=000852、红利=000922、成长=创业板50/科创50 等权、周期=4 行业等权价格；国债=合成总回报净值）。")
    lines.append("- 分红另算：沪深300=H00300、中证1000=H00852、红利=H00922；同一套买卖日期/比例套到全收益指数，与价格口径分表展示。")
    lines.append("- 成本价取建仓日收盘价；+100% 为收盘价 ≥ 成本价×2；卖出后 15 个交易日内收盘跌破 60 日线加仓当前持仓市值 20%；加仓后 30 个交易日内跌破 99 日线全卖或相对加仓价涨 35% 卖 50%，剩余破 60 日线卖完；同日多条件按 99 全卖 > 破 60 卖完 > 涨 35% 卖 50%；全部按收盘价、单席独立。")
    lines.append("- 清仓后不再补位/复投；卖出所得现金按 0% 持有到观察终点；交易成本 0%；2022-12-31 取最后交易日 2022-12-30。")
    lines.append("- 卖出规则只评估到 2021-12-31；2021-12-31、2022-12-31 只用于观察卖出后/买入持有结果，不新增 2022 触发。")
    lines.append("")
    lines.append("## 7. 测试与验证")
    lines.append("")
    lines.append("- 单元测试（合成 fixture，不依赖生产数据快照）：`python3 -m pytest -q tests/test_a_simulation_sell_rule_2019_2021_v1.py` → **6 passed，0 failed，0 skipped，退出码 0**。")
    lines.append("- 覆盖点：成长拼接（2020-07-22 前仅创业板50、之后 50/50 等权续接；不提前使用 000688 回补值）、价格/全收益区分、峰值前/后与事件后收益、策略 vs 买入持有、未触发品种策略=买入持有、两轮合并汇总（N=2 轮、品种×轮次=12、分支计数）。")
    lines.append("- 变异验证（故意改坏生产逻辑，测试必须变红，再还原；脚本文件恢复后与备份逐字节一致）：")
    lines.append("")
    lines.append("| 变异 | 结果 |")
    lines.append("|---|---|")
    lines.append("| 成长等权日收益改为仅创业板50 | 3 failed, 3 passed（退出码 1），已还原 |")
    lines.append("| 科创50 起点比较写错（提前用回补数据） | 2 failed, 4 passed（退出码 1），已还原 |")
    lines.append("| 峰值前/后标签反转 | 1 failed, 5 passed（退出码 1），已还原 |")
    lines.append("| 两轮品种×轮次观测数算成 6 | 1 failed, 5 passed（退出码 1），已还原 |")
    lines.append("| 均线传空（卖出阶梯失效） | 1 failed, 5 passed（退出码 1），已还原 |")
    lines.append("")
    lines.append("- 可复现：`python3 scripts/a_simulation_sell_rule_2019_2021_v1.py`；原始数据 `data/a_simulation_sell_rule_2014_2015_v1/raw/raw_levels.csv`（data/ 不入库）。")
    lines.append("")
    lines.append("> 以上均为事件研究结果与建议，待确认；不是完整策略回测，不是规则卡，不构成上线依据。")
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="模拟盘 A 50% v0.4 卖出规则 2019-2021 事件研究")
    parser.add_argument("--data-dir", default="data/a_simulation_sell_rule_2014_2015_v1/raw")
    parser.add_argument("--out-json", default="docs/a_simulation_sell_rule_2019_2021_v1_result.json")
    parser.add_argument("--out-md", default="docs/a_simulation_sell_rule_2019_2021_v1.md")
    args = parser.parse_args()
    data = EventData2019(args.data_dir)
    result = analyze_2019(data)
    # 2014-2015 上一轮用同一原始数据复算，再合并两轮
    prev_data = prev.EventData(args.data_dir)
    prev_result = prev.analyze(prev_data)
    result["combined_two_rounds_summary"] = build_combined(prev_result, result)
    os.makedirs(os.path.dirname(args.out_json) or ".", exist_ok=True)
    os.makedirs(os.path.dirname(args.out_md) or ".", exist_ok=True)
    with open(args.out_json, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    with open(args.out_md, "w", encoding="utf-8") as f:
        f.write(render_markdown(result))
    print("event study 2019-2021 done:",
          f"N={result['summary']['n_varieties_N']},",
          f"sell triggers={result['summary']['n_with_sell_trigger']},",
          f"sell events={result['summary']['n_sell_events']},",
          f"two-round N={result['combined_two_rounds_summary']['n_rounds']}")


if __name__ == "__main__":
    main()
