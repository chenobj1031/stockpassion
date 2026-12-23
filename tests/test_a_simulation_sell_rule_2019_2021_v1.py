#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""2019-2021 卖出规则事件研究单元测试（合成 fixture，不依赖生产数据快照）。"""
import bisect
import csv
import datetime as dt
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import a_simulation_sell_rule_2019_2021_v1 as m  # noqa: E402


def weekdays(start: str, n: int):
    d = dt.date.fromisoformat(start)
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


# ---------------------------------------------------------------------------
# 成长拼接：科创50 从 2020-07-22 起才纳入
# ---------------------------------------------------------------------------

def test_growth_series_uses_chinext_only_before_star50_start():
    cal = ["2019-01-02", "2019-01-03", "2020-07-21", "2020-07-22", "2020-07-23"]
    by_date = {
        "2019-01-02": {"399673_price": "100", "000688_price": ""},
        "2019-01-03": {"399673_price": "110", "000688_price": ""},
        # 2020-07-22 之前即使原始 CSV 有 000688 回补值，也不能使用
        "2020-07-21": {"399673_price": "200", "000688_price": "100"},
        "2020-07-22": {"399673_price": "250", "000688_price": "100"},
        "2020-07-23": {"399673_price": "275", "000688_price": "120"},  # +10% / +20%
    }
    g = m.build_growth_series(cal, by_date, start_date="2019-01-02", star_start="2020-07-22")
    s = g["series"]
    assert g["star50_start_used"] == "2020-07-22"
    assert s["2019-01-02"] == pytest.approx(100.0)
    assert s["2019-01-03"] == pytest.approx(110.0)
    assert s["2020-07-21"] == pytest.approx(200.0)  # 仅创业板50，不受 000688 影响
    assert s["2020-07-22"] == pytest.approx(250.0)  # 基点续接
    assert s["2020-07-23"] == pytest.approx(250.0 * 0.5 * (275 / 250 + 120 / 100))  # 250*1.15=287.5


def test_growth_series_finds_first_available_star50_after_start():
    cal = ["2019-01-02", "2020-07-22", "2020-07-23", "2020-07-24"]
    by_date = {
        "2019-01-02": {"399673_price": "100", "000688_price": ""},
        "2020-07-22": {"399673_price": "200", "000688_price": ""},  # 科创50 缺
        "2020-07-23": {"399673_price": "210", "000688_price": "100"},
        "2020-07-24": {"399673_price": "220", "000688_price": "110"},
    }
    g = m.build_growth_series(cal, by_date, start_date="2019-01-02", star_start="2020-07-22")
    assert g["star50_start_used"] == "2020-07-23"
    s = g["series"]
    assert s["2020-07-22"] == pytest.approx(200.0)
    assert s["2020-07-23"] == pytest.approx(210.0)
    assert s["2020-07-24"] == pytest.approx(210.0 * 0.5 * (220 / 210 + 110 / 100))


# ---------------------------------------------------------------------------
# 单品种分析：峰值、卖出后收益、价格/全收益区分
# ---------------------------------------------------------------------------

class StubData:
    def __init__(self, prices, trs, ma60, ma99, calendar, end21, end22):
        self.price = prices
        self.tr = trs
        self.ma60 = ma60
        self.ma99 = ma99
        self.calendar = calendar
        self.end_2021 = end21
        self.end_2022 = end22

    def last_on_or_before(self, dates, target):
        idx = bisect.bisect_right(dates, target) - 1
        return dates[idx] if idx >= 0 else None


def test_analyze_asset_peak_relation_post_sell_and_tr():
    ds = weekdays("2019-01-02", 20)
    end21, end22 = "2021-12-31", "2022-12-30"
    calendar = ds + [end21, end22]
    price = {d: 180.0 for d in ds}
    price[ds[0]] = 100.0
    price[ds[1]] = 200.0
    for d in ds[2:10]:
        price[d] = 220.0
    price[ds[10]] = 240.0  # 峰值
    for d in ds[11:17]:
        price[d] = 210.0
    price[ds[17]] = 180.0  # 15日窗口后破60日线
    price[end21] = 150.0
    price[end22] = 140.0
    ma60 = {d: 150.0 for d in ds[1:17]}
    ma60[ds[17]] = 200.0
    ma99 = {d: 100.0 for d in ds}
    tr = {d: 180.0 for d in ds}
    tr[ds[0]] = 100.0
    tr[ds[1]] = 205.0
    tr[ds[17]] = 185.0
    tr[end21] = 160.0
    tr[end22] = 150.0
    data = StubData({"hs300": price}, {"hs300": tr},
                    {"hs300": ma60}, {"hs300": ma99}, calendar, end21, end22)
    spec = dict(m.ASSET_SPECS["hs300"])
    res = m.analyze_asset("hs300", spec, data)
    sells = [e for e in res["events"] if e["side"] == "SELL"]
    assert len(sells) == 2
    assert sells[0]["peak_relation"] == "峰值前"
    assert sells[1]["peak_relation"] == "峰值后"
    assert res["peak_2019_2021"]["date"] == ds[10]
    assert res["final_state"]["clear_date"] == ds[17]
    pc = res["price_comparison"]
    assert pc["strategy_return_to_2021_pct"] == pytest.approx(90.0)
    assert pc["buy_hold_return_to_2021_pct"] == pytest.approx(50.0)
    assert pc["diff_2021_pp"] == pytest.approx(40.0)
    assert pc["strategy_return_to_2022_pct"] == pytest.approx(90.0)
    assert pc["buy_hold_return_to_2022_pct"] == pytest.approx(40.0)
    assert pc["diff_2022_pp"] == pytest.approx(50.0)
    assert pc["post_clear_asset_return_to_2021_pct"] == pytest.approx((150 / 180 - 1) * 100, abs=1e-4)
    trc = res["total_return_comparison"]
    assert trc["available"] is True
    assert trc["strategy_21_pct"] == pytest.approx(95.0)
    assert trc["buy_hold_21_pct"] == pytest.approx(60.0)
    assert trc["diff_21_pp"] == pytest.approx(35.0)


def test_analyze_asset_no_trigger_equals_buy_hold():
    ds = weekdays("2019-01-02", 10)
    end21, end22 = "2021-12-31", "2022-12-30"
    calendar = ds + [end21, end22]
    price = {d: 100.0 + i for i, d in enumerate(ds)}
    price[end21] = 130.0
    price[end22] = 120.0
    ma60 = {d: 50.0 for d in ds}
    ma99 = {d: 50.0 for d in ds}
    tr = {d: 100.0 for d in ds}
    tr[end21] = 100.0
    tr[end22] = 100.0
    data = StubData({"bond": price}, {"bond": tr},
                    {"bond": ma60}, {"bond": ma99}, calendar, end21, end22)
    spec = dict(m.ASSET_SPECS["bond"])
    res = m.analyze_asset("bond", spec, data)
    assert res["events"] == []
    assert res["final_state"]["cleared"] is False
    pc = res["price_comparison"]
    assert pc["strategy_return_to_2021_pct"] == pytest.approx(pc["buy_hold_return_to_2021_pct"])
    assert pc["diff_2021_pp"] == pytest.approx(0.0)
    assert pc["post_clear_asset_return_to_2021_pct"] is None
    # 国债价格序列即合成总回报，不应再把 tr 当另一条分红序列
    trc = res["total_return_comparison"]
    assert trc["same_as_price"] is True
    assert trc["diff_21_pp"] == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# 两轮合并汇总
# ---------------------------------------------------------------------------

def _fake_round_result(prefix, diff_keys, peak_key, triggered):
    per = {}
    bc = m._empty_counters()
    for asset, spec in m.ASSET_SPECS.items():
        events = []
        if asset in triggered:
            events = [{
                "date": f"{prefix}-sell", "side": "SELL", "action": "卖出100%",
                "branch": "step5_ma60_no_addon", "peak_relation": "峰值后",
            }]
            bc["trigger_100pct_half_sell"] += 1
            bc["no_addon_15d_expired"] += 1
            bc["remaining_ma60_full_sell_no_addon"] += 1
            bc["full_clear_events"] += 1
        else:
            bc["still_holding_at_rule_end"] += 1
        d_first, d_second = diff_keys
        per[asset] = {
            "name": spec["name"],
            peak_key: {"date": f"{prefix}-peak"},
            "events": events,
            "final_state": {"clear_date": f"{prefix}-clear" if events else None},
            "price_comparison": {
                d_first: 10.0 if events else 0.0,
                d_second: 20.0 if events else 0.0,
                d_first.replace("diff_", "strategy_return_to_").replace("_pp", "_pct"): 30.0,
                d_first.replace("diff_", "buy_hold_return_to_").replace("_pp", "_pct"): 20.0,
            },
        }
    return {
        "summary": {
            "n_varieties_N": len(m.ASSET_SPECS),
            "n_with_sell_trigger": len(triggered),
            "n_sell_events": len(triggered),
            "n_cleared": len(triggered),
            "n_still_holding": len(m.ASSET_SPECS) - len(triggered),
        },
        "branch_counts_total": bc,
        "per_asset": per,
    }


def test_build_combined_two_rounds_n2_and_totals():
    prev_res = _fake_round_result("2014", ("diff_2015_pp", "diff_2016_pp"),
                                  "peak_2014_2015", {"hs300", "zz1000"})
    new_res = _fake_round_result("2019", ("diff_2021_pp", "diff_2022_pp"),
                                 "peak_2019_2021", {"growth", "cycle"})
    comb = m.build_combined(prev_res, new_res)
    assert comb["n_rounds"] == 2
    assert comb["n_variety_rounds"] == 12
    assert [r["round"] for r in comb["rounds"]] == ["2014-2015", "2019-2021"]
    assert comb["total"]["n_with_sell_trigger"] == 4
    assert comb["total"]["n_sell_events"] == 4
    assert comb["total"]["branch_counts"]["trigger_100pct_half_sell"] == 4
    assert comb["total"]["branch_counts"]["still_holding_at_rule_end"] == 8
    # 每轮均差含未触发品种（差 0）：(2*10 + 4*0)/6
    assert comb["rounds"][0]["mean_strategy_minus_bh_pp"] == pytest.approx(20.0 / 6.0, abs=1e-4)
    # 分品种两轮 peak_date 两个 key 都要正确取出
    assert comb["by_asset"]["hs300"]["2014_2015"]["peak_date"] == "2014-peak"
    assert comb["by_asset"]["growth"]["2019_2021"]["peak_date"] == "2019-peak"
    assert comb["by_asset"]["bond"]["2014_2015"]["triggered"] is False
    assert comb["by_asset"]["bond"]["2019_2021"]["diff_to_2021_pp"] == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# 数据加载：科创50 PIT 起点、末期交易日
# ---------------------------------------------------------------------------

def test_eventdata_2019_loader_star50_pit_and_end_dates(tmp_path):
    cols = ["date", "H00300_total_return", "000300_price", "H00852_total_return",
            "000852_price", "H00922_total_return", "000922_price",
            "399673_price", "000688_price", "period_composite_price", "bond_synthetic_tr"]
    def row(d, p1, p2):
        return {"date": d, "H00300_total_return": "100", "000300_price": "100",
                "H00852_total_return": "100", "000852_price": "100", "H00922_total_return": "100",
                "000922_price": "100", "399673_price": str(p1), "000688_price": str(p2),
                "period_composite_price": "100", "bond_synthetic_tr": "100"}
    rows = [
        row("2019-01-02", 100, ""),
        row("2020-07-21", 200, 999),   # 原始回补值不能提前使用
        row("2020-07-22", 250, 100),
        row("2020-07-23", 275, 120),
        row("2021-12-31", 300, 130),
        row("2022-12-30", 280, 125),
        {"date": "2022-12-31", "H00300_total_return": "", "000300_price": "1",
         "H00852_total_return": "", "000852_price": "1", "H00922_total_return": "",
         "000922_price": "1", "399673_price": "1", "000688_price": "1",
         "period_composite_price": "1", "bond_synthetic_tr": "1"},
    ]
    with open(tmp_path / "raw_levels.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    data = m.EventData2019(str(tmp_path))
    assert data.star50_start_used == "2020-07-22"
    assert data.end_2021 == "2021-12-31"
    assert data.end_2022 == "2022-12-30"
    g = data.price["growth"]
    assert g["2019-01-02"] == pytest.approx(100.0)
    assert g["2020-07-21"] == pytest.approx(200.0)  # 不因 000688=999 受影响
    assert g["2020-07-22"] == pytest.approx(250.0)
    assert g["2020-07-23"] == pytest.approx(250.0 * 1.15)
    assert "2022-12-31" not in data.price["hs300"]
