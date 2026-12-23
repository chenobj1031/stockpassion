#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""2014-2015 卖出规则事件研究单元测试（合成 fixture，不依赖生产数据快照）。"""
import bisect
import csv
import datetime as dt
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import a_simulation_sell_rule_2014_2015_v1 as m  # noqa: E402


def weekdays(start: str, n: int):
    d = dt.date.fromisoformat(start)
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


# ---------------------------------------------------------------------------
# 卖出状态机
# ---------------------------------------------------------------------------

def test_no_addon_15d_then_ma60_full_sell():
    dates = weekdays("2014-01-02", 20)
    build = dates[0]
    price = {d: 100.0 for d in dates}
    price[dates[1]] = 200.0  # 第1个交易日 +100%
    for d in dates[2:17]:
        price[d] = 200.0
    price[dates[17]] = 170.0  # 15日窗口后跌破60日线
    ma60 = {d: 180.0 for d in dates[2:17]}
    ma60[dates[17]] = 180.0
    ma99 = {d: 150.0 for d in dates}
    res = m.run_sell_rule(price, dates, build, ma60, ma99)
    c = res["counters"]
    assert c["trigger_100pct_half_sell"] == 1
    assert c["no_addon_15d_expired"] == 1
    assert c["addon_15d_ma60_break"] == 0
    assert c["remaining_ma60_full_sell_no_addon"] == 1
    assert c["full_clear_events"] == 1
    assert res["final_state"] == "CLEARED"
    assert res["remaining_units"] == 0.0
    assert res["cash"] == pytest.approx(0.5 * 200.0 + 0.5 * 170.0)
    assert len(res["actions"]) == 2
    assert res["actions"][0]["fraction"] == pytest.approx(0.5)
    assert res["actions"][1]["fraction"] == pytest.approx(1.0)


def test_addon_on_day15_boundary_triggers_not_expire():
    dates = weekdays("2014-01-02", 20)
    build = dates[0]
    price = {d: 100.0 for d in dates}
    price[dates[1]] = 200.0
    for d in dates[2:17]:
        price[d] = 200.0
    # 第 15 个交易日跌破 60 日线 -> 触发加仓，不算到期
    price[dates[16]] = 190.0
    for d in dates[17:]:
        price[d] = 200.0
    ma60 = {d: 180.0 for d in dates[2:16]}
    ma60[dates[16]] = 195.0
    for d in dates[17:]:
        ma60[d] = 180.0
    ma99 = {d: 150.0 for d in dates}
    res = m.run_sell_rule(price, dates, build, ma60, ma99)
    assert res["counters"]["addon_15d_ma60_break"] == 1
    assert res["counters"]["no_addon_15d_expired"] == 0
    assert res["final_state"] == "IN_ADDON_WINDOW"


def test_addon_then_99ma_full_sell_and_units():
    dates = weekdays("2014-01-02", 6)
    build = dates[0]
    price = {dates[0]: 100.0, dates[1]: 200.0, dates[2]: 190.0,
             dates[3]: 175.0, dates[4]: 175.0, dates[5]: 175.0}
    ma60 = {dates[1]: 210.0, dates[2]: 195.0, dates[3]: 170.0, dates[4]: 170.0, dates[5]: 170.0}
    ma99 = {dates[1]: 220.0, dates[2]: 180.0, dates[3]: 180.0, dates[4]: 180.0, dates[5]: 180.0}
    res = m.run_sell_rule(price, dates, build, ma60, ma99)
    c = res["counters"]
    assert c["trigger_100pct_half_sell"] == 1
    assert c["addon_15d_ma60_break"] == 1
    assert c["addon_30d_ma99_full_sell"] == 1
    assert c["full_clear_events"] == 1
    # 半卖后 0.5 单位；加仓 20% 当前市值 = 0.2*0.5*190 = 19（现金扣除）-> +0.1 单位 = 0.6；175 全卖
    assert res["cash"] == pytest.approx(0.5 * 200.0 - 19.0 + 0.6 * 175.0)
    assert res["actions"][1]["side"] == "BUY"
    assert res["actions"][1]["fraction"] == pytest.approx(0.20)


def test_35pct_half_then_ma60_remaining():
    dates = weekdays("2014-01-02", 6)
    build = dates[0]
    price = {dates[0]: 100.0, dates[1]: 200.0, dates[2]: 190.0,
             dates[3]: 190.0 * 1.35, dates[4]: 180.0, dates[5]: 180.0}
    ma60 = {dates[1]: 210.0, dates[2]: 195.0, dates[3]: 200.0, dates[4]: 250.0, dates[5]: 250.0}
    ma99 = {dates[1]: 220.0, dates[2]: 180.0, dates[3]: 250.0, dates[4]: 100.0, dates[5]: 100.0}
    res = m.run_sell_rule(price, dates, build, ma60, ma99)
    c = res["counters"]
    assert c["addon_15d_ma60_break"] == 1
    assert c["addon_30d_35pct_half_sell"] == 1
    assert c["remaining_ma60_full_sell_after_addon_within_30d"] == 1
    assert c["full_clear_events"] == 1
    # 加仓后 0.6 单位；加仓扣现金 19；35% 卖一半 -> 0.3；剩 0.3 在 180 卖完
    expected = 0.5 * 200.0 - 19.0 + 0.3 * (190.0 * 1.35) + 0.3 * 180.0
    assert res["cash"] == pytest.approx(expected)


def test_same_day_priority_99_over_60_over_35():
    dates = weekdays("2014-01-02", 5)
    build = dates[0]
    price = {dates[0]: 100.0, dates[1]: 200.0, dates[2]: 190.0,
             dates[3]: 190.0 * 1.35, dates[4]: 190.0 * 1.35}
    # 99、60、35 同日触发 -> 99 全卖
    ma60 = {dates[1]: 210.0, dates[2]: 195.0, dates[3]: 300.0, dates[4]: 300.0}
    ma99 = {dates[1]: 220.0, dates[2]: 180.0, dates[3]: 300.0, dates[4]: 300.0}
    res = m.run_sell_rule(price, dates, build, ma60, ma99)
    assert res["counters"]["addon_30d_ma99_full_sell"] == 1
    assert res["counters"]["addon_30d_35pct_half_sell"] == 0
    assert res["counters"]["same_day_multi_condition"] == 1
    assert res["final_state"] == "CLEARED"


def test_addon_30d_expiry_then_ma60_post30():
    dates = weekdays("2014-01-02", 40)
    build = dates[0]
    price = {d: 100.0 for d in dates}
    price[dates[1]] = 200.0
    # dates[2]=加仓日 190 < MA60 195
    price[dates[2]] = 190.0
    for d in dates[3:33]:
        price[d] = 195.0  # 30 个交易日内不破 MA60/MA99，也不到 35%
    price[dates[33]] = 170.0  # 30 日后首次破 MA60
    ma60 = {dates[1]: 210.0, dates[2]: 195.0}
    ma99 = {dates[1]: 220.0, dates[2]: 180.0}
    for d in dates[3:33]:
        ma60[d] = 150.0
        ma99[d] = 100.0
    ma60[dates[33]] = 180.0
    ma99[dates[33]] = 180.0
    res = m.run_sell_rule(price, dates, build, ma60, ma99)
    c = res["counters"]
    assert c["addon_15d_ma60_break"] == 1
    assert c["addon_30d_no_trigger_expired"] == 1
    assert c["remaining_ma60_full_sell_post_30d"] == 1
    assert c["full_clear_events"] == 1


# ---------------------------------------------------------------------------
# 全收益对照（分红另算）
# ---------------------------------------------------------------------------

def test_replay_total_return_separates_dividends_from_price():
    dates = weekdays("2014-01-02", 3)
    build = dates[0]
    actions = [
        {"date": dates[1], "side": "SELL", "fraction": 0.5, "reason": "step1_100pct_half", "price": 200.0},
        {"date": dates[2], "side": "SELL", "fraction": 1.0, "reason": "step5_ma60_no_addon", "price": 170.0},
    ]
    # 价格策略：半卖 200、剩余 170 -> 185，收益 +85%
    price_cash = 0.5 * 200.0 + 0.5 * 170.0
    assert price_cash == pytest.approx(185.0)
    tr = {dates[0]: 100.0, dates[1]: 210.0, dates[2]: 190.0}
    res_tr = m.replay_on_series(tr, build, actions, dates[2])
    assert res_tr["return_pct"] == pytest.approx(100.0)  # 0.5*210+0.5*190=200 -> +100%
    assert res_tr["buy_hold_return_pct"] == pytest.approx(90.0)
    assert res_tr["return_pct"] != pytest.approx((price_cash / 100.0 - 1.0) * 100.0)


# ---------------------------------------------------------------------------
# 单品种分析：峰值前/后、卖出后收益、策略 vs 买入持有
# ---------------------------------------------------------------------------

class StubData:
    def __init__(self, price, tr, ma60, ma99, calendar, end15, end16):
        self.price = {"hs300": price}
        self.tr = {"hs300": tr}
        self.ma60 = {"hs300": ma60}
        self.ma99 = {"hs300": ma99}
        self.calendar = calendar
        self.end_2015 = end15
        self.end_2016 = end16

    def last_on_or_before(self, dates, target):
        idx = bisect.bisect_right(dates, target) - 1
        return dates[idx] if idx >= 0 else None


def test_analyze_asset_peak_relation_post_sell_and_tr():
    ds = weekdays("2014-01-02", 20)
    end15, end16 = "2015-12-31", "2016-12-30"
    calendar = ds + [end15, end16]
    price = {d: 180.0 for d in ds}
    price[ds[0]] = 100.0
    price[ds[1]] = 200.0
    for d in ds[2:10]:
        price[d] = 220.0
    price[ds[10]] = 240.0  # 峰值日
    for d in ds[11:17]:
        price[d] = 210.0
    price[ds[17]] = 180.0  # 15日窗口后破60日线清仓
    price[end15] = 150.0
    price[end16] = 140.0
    ma60 = {d: 150.0 for d in ds[1:16]}
    ma60[ds[16]] = 150.0
    ma60[ds[17]] = 200.0
    ma99 = {d: 100.0 for d in ds}
    tr = {d: 180.0 for d in ds}
    tr[ds[0]] = 100.0
    tr[ds[1]] = 205.0
    tr[ds[17]] = 185.0
    tr[end15] = 160.0
    tr[end16] = 150.0
    data = StubData(price, tr, ma60, ma99, calendar, end15, end16)
    spec = dict(m.ASSET_SPECS["hs300"])
    spec["build_date"] = ds[0]
    res = m.analyze_asset("hs300", spec, data)
    sells = [e for e in res["events"] if e["side"] == "SELL"]
    assert len(sells) == 2
    assert sells[0]["date"] == ds[1]
    assert sells[0]["peak_relation"] == "峰值前"
    assert sells[1]["date"] == ds[17]
    assert sells[1]["peak_relation"] == "峰值后"
    assert res["peak_2014_2015"]["date"] == ds[10]
    assert res["final_state"]["clear_date"] == ds[17]
    pc = res["price_comparison"]
    assert pc["strategy_return_to_2015_pct"] == pytest.approx(90.0)  # 0.5*200+0.5*180=190
    assert pc["buy_hold_return_to_2015_pct"] == pytest.approx(50.0)
    assert pc["diff_2015_pp"] == pytest.approx(40.0)
    assert pc["post_clear_asset_return_to_2015_pct"] == pytest.approx((150 / 180 - 1) * 100, abs=1e-4)
    assert pc["post_clear_asset_return_to_2016_pct"] == pytest.approx((140 / 180 - 1) * 100, abs=1e-4)
    trc = res["total_return_comparison"]
    assert trc["available"] is True
    assert trc["strategy_15_pct"] == pytest.approx(95.0)  # 0.5*205+0.5*185=195
    assert trc["buy_hold_15_pct"] == pytest.approx(60.0)
    assert trc["diff_15_pp"] == pytest.approx(35.0)


# ---------------------------------------------------------------------------
# 数据加载：日历、缺值、末期交易日
# ---------------------------------------------------------------------------

def test_eventdata_loader_calendar_and_end_dates(tmp_path):
    cols = ["date", "H00300_total_return", "000300_price", "H00852_total_return",
            "000852_price", "H00922_total_return", "000922_price",
            "399673_price", "period_composite_price", "bond_synthetic_tr"]
    rows = [
        # 2014-01-01 非交易日：H00300 为空，应被日历排除
        {"date": "2014-01-01", "H00300_total_return": "", "000300_price": "100",
         "H00852_total_return": "", "000852_price": "100", "H00922_total_return": "",
         "000922_price": "100", "399673_price": "", "period_composite_price": "100",
         "bond_synthetic_tr": "100"},
        {"date": "2014-01-02", "H00300_total_return": "100", "000300_price": "100",
         "H00852_total_return": "100", "000852_price": "100", "H00922_total_return": "100",
         "000922_price": "100", "399673_price": "100", "period_composite_price": "100",
         "bond_synthetic_tr": "100"},
        {"date": "2014-01-03", "H00300_total_return": "101", "000300_price": "101",
         "H00852_total_return": "101", "000852_price": "101", "H00922_total_return": "101",
         "000922_price": "101", "399673_price": "101", "period_composite_price": "101",
         "bond_synthetic_tr": "101"},
        {"date": "2015-12-31", "H00300_total_return": "110", "000300_price": "110",
         "H00852_total_return": "110", "000852_price": "110", "H00922_total_return": "110",
         "000922_price": "110", "399673_price": "110", "period_composite_price": "110",
         "bond_synthetic_tr": "110"},
        {"date": "2016-12-30", "H00300_total_return": "120", "000300_price": "120",
         "H00852_total_return": "120", "000852_price": "120", "H00922_total_return": "120",
         "000922_price": "120", "399673_price": "120", "period_composite_price": "120",
         "bond_synthetic_tr": "120"},
        # 2016-12-31 非交易日
        {"date": "2016-12-31", "H00300_total_return": "", "000300_price": "121",
         "H00852_total_return": "", "000852_price": "121", "H00922_total_return": "",
         "000922_price": "121", "399673_price": "121", "period_composite_price": "121",
         "bond_synthetic_tr": "121"},
    ]
    with open(tmp_path / "raw_levels.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    data = m.EventData(str(tmp_path))
    assert data.calendar == ["2014-01-02", "2014-01-03", "2015-12-31", "2016-12-30"]
    assert data.end_2015 == "2015-12-31"
    assert data.end_2016 == "2016-12-30"
    assert data.price["hs300"]["2014-01-02"] == pytest.approx(100.0)
    assert data.tr["hs300"]["2014-01-03"] == pytest.approx(101.0)
    assert data.price["growth"]["2014-01-02"] == pytest.approx(100.0)
    assert "2016-12-31" not in data.price["hs300"]
