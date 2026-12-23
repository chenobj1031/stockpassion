#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模拟盘 A 50% v0.4 回测核心规则单元测试（合成 fixture，不依赖生产数据快照）。"""
import csv
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import a_simulation_backtest_v1 as m  # noqa: E402


# ---------------------------------------------------------------------------
# 合成行情桩
# ---------------------------------------------------------------------------

ASSETS = list(m.ASSET_SPECS.keys())


def make_ranking(cheap: dict, held=None):
    held = held or set()
    rows = []
    for asset, spec in m.ASSET_SPECS.items():
        if asset not in cheap:
            continue
        rows.append({
            "asset": asset,
            "name": spec["name"],
            "code_order": spec["code_order"],
            "cheapness": float(cheap[asset]),
            "basis": "PE_TTM 5年分位",
            "substitute": False,
            "main": True,
            "held": asset in held,
        })
    rows.sort(key=lambda r: (r["cheapness"], r["cheapness"], 0 if r["held"] else 1, r["code_order"]))
    return rows


class StubData:
    def __init__(self, cheap=None, dates=None, month_first=None, levels=None):
        self.cheap = cheap or {a: 10.0 for a in ASSETS}
        self.dates = dates or ["2021-01-04"]
        self.backtest_dates = self.dates
        self.month_first = month_first or []
        self.levels = levels or {a: {d: 100.0 for d in self.dates} for a in ASSETS}
        self.ma60 = {a: {} for a in ASSETS}
        self.ma99 = {a: {} for a in ASSETS}

    def ranking(self, date, held=None):
        return make_ranking(self.cheap, held)

    def month_first_dates(self, start, end):
        return [d for d in self.month_first if start <= d <= end]


def all_prices(price=100.0, **overrides):
    p = {a: price for a in ASSETS}
    p.update(overrides)
    return p


# ---------------------------------------------------------------------------
# 分位、回撤、均线
# ---------------------------------------------------------------------------

def test_percentile_requires_3_years_and_500_obs_and_uses_le():
    dates = []
    d = m.parse_date("2018-01-02")
    while d <= m.parse_date("2021-06-30"):
        if d.weekday() < 5:
            dates.append(d.isoformat())
        d += m.dt.timedelta(days=1)
    values = {date: float(i + 1) for i, date in enumerate(dates)}
    out = m.percentile_series(values, invert=False)
    first_date = dates[0]
    # 3 个自然年之前不能出分位
    for date in dates:
        if m.parse_date(date) < m.shift_years(m.parse_date(first_date), 3):
            assert date not in out
    # 首次可用日期：>=3年且 >=500 观测，窗口内 <= 当日值数量 / 总数
    first_valid = min(out)
    assert m.parse_date(first_valid) >= m.shift_years(m.parse_date(first_date), 3)
    window = [values[x] for x in dates if x <= first_valid]
    assert len(window) >= 500
    expected = 100.0 * sum(1 for v in window if v <= values[first_valid]) / len(window)
    assert abs(out[first_valid] - expected) < 1e-9


def test_percentile_invert_high_is_cheap():
    values = {f"2020-01-{i:02d}": float(i) for i in range(1, 31)}
    normal = m.percentile_series(values, invert=False, min_years=0, min_obs=1, max_years=5)
    inv = m.percentile_series(values, invert=True, min_years=0, min_obs=1, max_years=5)
    last = "2020-01-30"
    assert abs(normal[last] - 100.0) < 1e-9
    assert abs(inv[last] - 0.0) < 1e-9  # 收益率最高 -> 便宜度最低


def test_drawdown_3y_formula_and_direction():
    prices = {}
    d = m.parse_date("2020-01-02")
    px = 100.0
    while d <= m.parse_date("2023-06-30"):
        if d.weekday() < 5:
            prices[d.isoformat()] = px
            px *= 1.0005
        d += m.dt.timedelta(days=1)
    dd = m.drawdown_3y_series(prices)
    first_price = m.parse_date(min(prices))
    assert min(dd) >= m.shift_years(first_price, 3).isoformat()
    sample_date = sorted(dd)[100]
    dates = sorted(prices)
    t = m.parse_date(sample_date)
    start = m.shift_years(t, -3)
    window = [prices[x] for x in dates if start.isoformat() <= x <= sample_date]
    expected = 1.0 - prices[sample_date] / max(window)
    assert abs(dd[sample_date] - expected) < 1e-12
    # 高回撤=便宜：回撤序列取反后，回撤越大 cheapness 越低
    points = sorted(dd)
    # 构造一个人为更高回撤的末尾点
    prices2 = dict(prices)
    last = points[-1]
    prices2[last] = prices[last] * 0.5
    dd2 = m.drawdown_3y_series(prices2)
    assert dd2[last] > dd[last]
    pct = m.percentile_series(dd2, invert=True, min_years=0, min_obs=10)
    pct_normal = m.percentile_series(dd2, invert=False, min_years=0, min_obs=10)
    assert abs((pct[last] + pct_normal[last]) - 100.0) < 1e-9


def test_sma_window():
    prices = {f"2021-01-{i:02d}": float(i) for i in range(1, 6)}
    out = m.sma_series(prices, 3)
    assert "2021-01-01" not in out and "2021-01-02" not in out
    assert abs(out["2021-01-03"] - 2.0) < 1e-12
    assert abs(out["2021-01-05"] - 4.0) < 1e-12


def test_shift_years_leap_day():
    assert m.shift_years(m.parse_date("2020-02-29"), 1) == m.parse_date("2021-02-28")
    assert m.shift_years(m.parse_date("2020-02-29"), -1) == m.parse_date("2019-02-28")


# ---------------------------------------------------------------------------
# 建仓阶梯
# ---------------------------------------------------------------------------

def test_staircase_threshold_boundaries():
    # 平均 40.00 -> 触发首档；40.01 -> 不建仓
    bt = m.Backtest(StubData(cheap={a: 40.0 for a in ASSETS}))
    bt._month_first_routine("2021-01-04", all_prices())
    assert bt.current_tier == 1
    assert bt.a_cash == pytest.approx(30.0)
    assert len([p for p in bt.slots if p is not None]) == 4
    assert all(p.units * 100 == pytest.approx(5.0) for p in bt.slots)

    bt2 = m.Backtest(StubData(cheap={a: 40.01 for a in ASSETS}))
    bt2._month_first_routine("2021-01-04", all_prices())
    assert bt2.current_tier == 0
    assert bt2.a_cash == pytest.approx(50.0)
    assert all(p is None for p in bt2.slots)


def test_staircase_jump_to_tier3_and_no_downgrade():
    bt = m.Backtest(StubData(cheap={a: 10.0 for a in ASSETS}))
    bt._month_first_routine("2021-01-04", all_prices())
    assert bt.current_tier == 3
    assert bt.a_cash == pytest.approx(0.0)
    assert all(p.units * 100 == pytest.approx(12.5) for p in bt.slots)
    # 之后分位变贵，不降档、不卖出
    bt.data.cheap = {a: 95.0 for a in ASSETS}
    bt._month_first_routine("2021-02-01", all_prices())
    assert bt.current_tier == 3
    assert all(p is not None and p.units > 0 for p in bt.slots)
    assert bt.a_cash == pytest.approx(0.0)


def test_staircase_fewer_than_4_rankable_s0():
    cheap = {a: 10.0 for a in ASSETS[:3]}
    bt = m.Backtest(StubData(cheap=cheap))
    bt._month_first_routine("2021-01-04", all_prices())
    assert bt.current_tier == 3
    assert len([p for p in bt.slots if p is not None]) == 3
    # 3 席 * 12.5% = 37.5%，第四席对应资金留 A 外现金
    assert bt.a_cash == pytest.approx(12.5)
    assert sum(p.units * 100 for p in bt.slots if p is not None) == pytest.approx(37.5)


def test_refill_to_new_tier_without_double_buying_refilled_slot():
    cheap1 = {ASSETS[0]: 20, ASSETS[1]: 30, ASSETS[2]: 40, ASSETS[3]: 45,
              ASSETS[4]: 50, ASSETS[5]: 60}
    bt = m.Backtest(StubData(cheap=cheap1))
    bt._month_first_routine("2021-01-04", all_prices())  # 平均 33.75 -> 档位1
    assert bt.current_tier == 1
    # 先制造一个清仓空席（按 100 卖出，现金增加 5）
    pos0 = bt.slots[0]
    bt._sell("2021-01-15", pos0, 1.0, 100.0, "测试清仓")
    bt.slots[0] = None
    a_cash_before = bt.a_cash
    # 次月：新最便宜未持有品种 ASSETS[4]=5 进入空席；平均 (5+25+30+35)/4=23.75 -> 仍是档位2
    bt.data.cheap = {ASSETS[0]: 25, ASSETS[1]: 30, ASSETS[2]: 35, ASSETS[3]: 40,
                     ASSETS[4]: 5, ASSETS[5]: 60}
    bt._month_first_routine("2021-02-01", all_prices())
    assert bt.slots[0] is not None and bt.slots[0].asset == ASSETS[4]
    # 新补席位按当前档位单席 8.75% 买入；其余三席各加 3.75%，不得给新席位再重复加仓
    assert bt.slots[0].units * 100 == pytest.approx(8.75)
    for i in (1, 2, 3):
        assert bt.slots[i].units * 100 == pytest.approx(8.75)
    spent = a_cash_before - bt.a_cash
    assert spent == pytest.approx(8.75 + 3 * 3.75)


def test_refill_insufficient_cash_buys_available():
    cheap = {ASSETS[0]: 10, ASSETS[1]: 20, ASSETS[2]: 30, ASSETS[3]: 40,
             ASSETS[4]: 50, ASSETS[5]: 60}
    bt = m.Backtest(StubData(cheap=cheap))
    bt._month_first_routine("2021-01-04", all_prices())
    bt._sell("2021-01-15", bt.slots[0], 1.0, 100.0, "测试清仓")
    bt.slots[0] = None
    bt.a_cash = 2.0  # 可用资金不足 8.75
    bt._month_first_routine("2021-02-01", all_prices())
    assert bt.slots[0] is not None
    assert bt.slots[0].units * 100 == pytest.approx(2.0)
    assert bt.a_cash == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# 卖出阶梯
# ---------------------------------------------------------------------------

def _new_bt_with_position(units=100.0, cost=100.0, cash=50.0):
    bt = m.Backtest(StubData())
    bt.a_cash = cash
    bt.slots[0] = m.Position(asset="hs300", units=units, cost_total=units * cost)
    return bt


def test_sell_100pct_then_addon_then_99ma_full_sell():
    bt = _new_bt_with_position()
    # 第1日：收盘 200 == 成本 100×2 -> 卖一半
    bt._daily_sell_routine("2021-01-04", all_prices(hs300=200.0))
    pos = bt.slots[0]
    assert pos is not None
    assert pos.units == pytest.approx(50.0)
    assert pos.state == "WAIT_ADDON"
    assert bt.a_cash == pytest.approx(50.0 + 50.0 * 200.0)
    assert bt.counters["trigger_100pct_half_sell"] == 1

    # 第2日：收盘 190 < MA60 195 -> 加仓当前持仓市值 20%
    bt.data.ma60["hs300"]["2021-01-05"] = 195.0
    bt._daily_sell_routine("2021-01-05", all_prices(hs300=190.0))
    pos = bt.slots[0]
    assert pos.state == "IN_ADDON_WINDOW"
    assert pos.addon_price == pytest.approx(190.0)
    assert pos.units == pytest.approx(50.0 + 0.20 * 50.0 * 190.0 / 190.0)
    assert pos.days_since_addon == 0
    assert bt.counters["addon_15d_ma60_break"] == 1

    # 第3日：收盘 175 < MA99 180（且未破 MA60 170）-> 全卖
    bt.data.ma60["hs300"]["2021-01-06"] = 170.0
    bt.data.ma99["hs300"]["2021-01-06"] = 180.0
    bt._daily_sell_routine("2021-01-06", all_prices(hs300=175.0))
    assert bt.slots[0] is None
    assert bt.counters["addon_30d_ma99_full_sell"] == 1
    assert bt.counters["full_clear_events"] == 1


def test_sell_no_addon_15d_expiry_then_60ma_full_sell():
    bt = _new_bt_with_position()
    bt._daily_sell_routine("2021-01-04", all_prices(hs300=200.0))
    dates = [f"2021-01-{i:02d}" for i in range(5, 20)]  # 15 个交易日
    for date in dates:
        bt.data.ma60["hs300"][date] = 180.0  # 收盘 200 在 60 日线上方
        bt._daily_sell_routine(date, all_prices(hs300=200.0))
    pos = bt.slots[0]
    assert pos.state == "WAIT_60_NOADDON"
    assert bt.counters["no_addon_15d_expired"] == 1
    assert bt.counters["addon_15d_ma60_break"] == 0
    # 第 16 个交易日后收盘跌破 60 日线 -> 剩余卖完
    bt.data.ma60["hs300"]["2021-01-20"] = 180.0
    bt._daily_sell_routine("2021-01-20", all_prices(hs300=170.0))
    assert bt.slots[0] is None
    assert bt.counters["remaining_ma60_full_sell_no_addon"] == 1


def test_sell_addon_on_day15_boundary_not_expired():
    bt = _new_bt_with_position()
    bt._daily_sell_routine("2021-01-04", all_prices(hs300=200.0))
    # 前 14 个交易日在 MA60 上方
    for i in range(1, 15):
        date = f"2021-02-{i:02d}"
        bt.data.ma60["hs300"][date] = 180.0
        bt._daily_sell_routine(date, all_prices(hs300=200.0))
    assert bt.slots[0].state == "WAIT_ADDON"
    # 第 15 个交易日收盘跌破 MA60 -> 触发加仓，不算 15 日到期
    date15 = "2021-02-16"
    bt.data.ma60["hs300"][date15] = 195.0
    bt._daily_sell_routine(date15, all_prices(hs300=190.0))
    assert bt.slots[0].state == "IN_ADDON_WINDOW"
    assert bt.counters["addon_15d_ma60_break"] == 1
    assert bt.counters["no_addon_15d_expired"] == 0


def test_sell_addon_35pct_half_then_60ma_remaining():
    bt = _new_bt_with_position()
    bt._daily_sell_routine("2021-01-04", all_prices(hs300=200.0))
    bt.data.ma60["hs300"]["2021-01-05"] = 195.0
    bt._daily_sell_routine("2021-01-05", all_prices(hs300=190.0))
    units_after_addon = bt.slots[0].units
    # 加仓后第1日涨 35%（收盘 = 190*1.35），未破 60/99 日线 -> 卖当时持仓 50%
    bt.data.ma60["hs300"]["2021-01-06"] = 200.0
    bt.data.ma99["hs300"]["2021-01-06"] = 250.0
    bt._daily_sell_routine("2021-01-06", all_prices(hs300=190.0 * 1.35))
    pos = bt.slots[0]
    assert pos.half_sold_35 is True
    assert pos.units == pytest.approx(units_after_addon * 0.5)
    assert bt.counters["addon_30d_35pct_half_sell"] == 1
    # 之后跌破 60 日线 -> 剩余卖完
    bt.data.ma60["hs300"]["2021-01-07"] = 250.0
    bt.data.ma99["hs300"]["2021-01-07"] = 100.0
    bt._daily_sell_routine("2021-01-07", all_prices(hs300=180.0))
    assert bt.slots[0] is None
    assert bt.counters["remaining_ma60_full_sell_after_addon_within_30d"] == 1


def test_sell_same_day_priority_99_over_60_over_35():
    # 99 与 60 与 35 同日：按 99 全卖，记多条件
    bt = _new_bt_with_position()
    bt._daily_sell_routine("2021-01-04", all_prices(hs300=200.0))
    bt.data.ma60["hs300"]["2021-01-05"] = 195.0
    bt._daily_sell_routine("2021-01-05", all_prices(hs300=190.0))
    bt.data.ma60["hs300"]["2021-01-06"] = 300.0
    bt.data.ma99["hs300"]["2021-01-06"] = 300.0
    bt._daily_sell_routine("2021-01-06", all_prices(hs300=190.0 * 1.35))
    assert bt.slots[0] is None
    assert bt.counters["addon_30d_ma99_full_sell"] == 1
    assert bt.counters["addon_30d_35pct_half_sell"] == 0
    assert bt.counters["same_day_multi_condition"] == 1

    # 60 与 35 同日（99 未触发）：破 60 全卖优先于 35% 卖 50%
    bt2 = _new_bt_with_position()
    bt2._daily_sell_routine("2021-01-04", all_prices(hs300=200.0))
    bt2.data.ma60["hs300"]["2021-01-05"] = 195.0
    bt2._daily_sell_routine("2021-01-05", all_prices(hs300=190.0))
    bt2.data.ma60["hs300"]["2021-01-06"] = 300.0
    bt2.data.ma99["hs300"]["2021-01-06"] = 100.0
    bt2._daily_sell_routine("2021-01-06", all_prices(hs300=190.0 * 1.35))
    assert bt2.slots[0] is None
    assert bt2.counters["remaining_ma60_full_sell_after_addon_within_30d"] == 1
    assert bt2.counters["addon_30d_35pct_half_sell"] == 0
    assert bt2.counters["same_day_multi_condition"] == 1


def test_sell_addon_30d_expiry_then_60ma_post30():
    bt = _new_bt_with_position()
    bt._daily_sell_routine("2021-01-04", all_prices(hs300=200.0))
    bt.data.ma60["hs300"]["2021-01-05"] = 195.0
    bt._daily_sell_routine("2021-01-05", all_prices(hs300=190.0))
    # 30 个交易日价格横盘 195：高于 MA60/MA99，未涨到 190*1.35
    for i in range(1, 31):
        date = f"2021-03-{i:02d}"
        bt.data.ma60["hs300"][date] = 150.0
        bt.data.ma99["hs300"][date] = 100.0
        bt._daily_sell_routine(date, all_prices(hs300=195.0))
    pos = bt.slots[0]
    assert pos.state == "POST_ADDON_30"
    assert bt.counters["addon_30d_no_trigger_expired"] == 1
    # 30 日后首次跌破 60 日线 -> 剩余卖完
    bt.data.ma60["hs300"]["2021-04-01"] = 180.0
    bt._daily_sell_routine("2021-04-01", all_prices(hs300=170.0))
    assert bt.slots[0] is None
    assert bt.counters["remaining_ma60_full_sell_post_30d"] == 1


# ---------------------------------------------------------------------------
# 记账与净值
# ---------------------------------------------------------------------------

def test_buy_sell_accounting_and_cost_basis():
    bt = m.Backtest(StubData())
    bt.a_cash = 50.0
    pos = m.Position(asset="hs300")
    bt._buy("2021-01-04", pos, 10.0, 100.0, "test")
    assert bt.a_cash == pytest.approx(40.0)
    assert pos.units == pytest.approx(0.1)
    assert pos.avg_cost() == pytest.approx(100.0)
    # 价格涨到 110，卖一半
    proceeds = bt._sell("2021-01-05", pos, 0.5, 110.0, "test")
    assert proceeds == pytest.approx(5.5)
    assert pos.units == pytest.approx(0.05)
    assert pos.avg_cost() == pytest.approx(100.0)
    assert pos.realized_pnl == pytest.approx(0.5)
    assert bt.a_cash == pytest.approx(45.5)
    # 全部卖完
    bt._sell("2021-01-06", pos, 1.0, 120.0, "test")
    assert pos.units == 0.0 and pos.cost_total == 0.0


def test_run_nav_identity_and_attribution_integration():
    dates = ["2021-01-04", "2021-01-05", "2021-01-06"]
    levels = {a: {d: 100.0 for d in dates} for a in ASSETS}
    levels["hs300"] = {"2021-01-04": 100.0, "2021-01-05": 110.0, "2021-01-06": 99.0}
    levels["hongli"] = {"2021-01-04": 100.0, "2021-01-05": 90.0, "2021-01-06": 108.0}
    data = StubData(cheap={a: 10.0 for a in ASSETS}, dates=dates,
                    month_first=["2021-01-04"], levels=levels)
    bt = m.Backtest(data)
    bt.run()
    assert len(bt.daily) == 3
    # 第1日：四席满档各 12.5，总资金 100
    d1 = bt.daily[0]
    assert d1["a_budget"] == pytest.approx(50.0)
    assert d1["a_leg"] == pytest.approx(50.0)
    assert d1["total_nav"] == pytest.approx(100.0)
    # 第2日：A 预算 = A 现金 + 持仓市值；总资金 = A 预算 + 50
    d2 = bt.daily[1]
    expected_leg = 12.5 * (110 / 100) + 12.5 * (90 / 100) + 12.5 + 12.5
    assert d2["a_leg"] == pytest.approx(expected_leg)
    assert d2["total_nav"] == pytest.approx(d2["a_budget"] + 50.0)
    # 日度归因算术贡献之和等于逐日 A 预算变动 / 前日 A 预算 的加总
    expected_sum = 0.0
    for prev, cur in zip(bt.daily[:-1], bt.daily[1:]):
        expected_sum += (cur["a_budget"] - prev["a_budget"]) / prev["a_budget"]
    assert expected_sum == pytest.approx(sum(bt.contrib.values()), rel=1e-9)
    # A 腿 TWR：第2日 +10%/-10% 各占 25% -> 0%；第3日按第2日收盘漂移后的权重
    # 沪深300 13.75×(-10%) + 红利 11.25×(+20%) = +0.875，除以 50 -> +1.75%
    expected_twr = (1 + 0.25 * 0.10 + 0.25 * -0.10) * (1 + 0.875 / 50.0)
    assert bt.leg_twr == pytest.approx(expected_twr)


# ---------------------------------------------------------------------------
# 5 年滚动失败判据
# ---------------------------------------------------------------------------

def test_rolling_five_year_window_and_verdict():
    obs = [f"2016-{i:02d}" for i in range(1, 13)] + [f"2017-{i:02d}" for i in range(1, 13)]
    obs += [f"2018-{i:02d}" for i in range(1, 13)] + [f"2019-{i:02d}" for i in range(1, 13)]
    obs += [f"2020-{i:02d}" for i in range(1, 13)] + ["2021-01"]
    assert len(obs) == 61
    a = [100.0] * 60 + [110.0]
    b = [100.0] * 60 + [100.0]
    rows = m.rolling_five_year_windows(obs, obs, a, b)
    assert len(rows) == 1
    w = rows[0]
    assert w["base_date"] == "2016-01" and w["end_date"] == "2021-01"
    assert w["verdict"] == "pass"
    assert w["a_budget_ann_pct"] == pytest.approx((110.0 / 100.0) ** 0.2 * 100 - 100, abs=1e-3)
    a_fail = [100.0] * 60 + [90.0]
    rows2 = m.rolling_five_year_windows(obs, obs, a_fail, b)
    assert rows2[0]["verdict"] == "fail"
    # 不足 60 个月不出窗口
    assert m.rolling_five_year_windows(obs[:60], obs[:60], a[:60], b[:60]) == []


# ---------------------------------------------------------------------------
# 数据加载：PE 非交易日行剔除、缺口记录
# ---------------------------------------------------------------------------

def test_marketdata_drops_pe_non_trading_rows(tmp_path):
    dates = ["2021-01-04", "2021-01-05", "2021-01-06", "2021-01-07", "2021-01-08"]
    level_cols = ["date"] + list(dict.fromkeys(
        [v for s in m.ASSET_SPECS.values() for v in (s["return_col"], s["price_col"])]
    ))
    with open(tmp_path / "raw_levels.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=level_cols)
        w.writeheader()
        for i, d in enumerate(dates):
            row = {"date": d}
            for c in level_cols[1:]:
                row[c] = str(100 + i)
            w.writerow(row)
    pe_cols = ["date", "H00300_PE_TTM", "H00852_PE_TTM", "H00922_PE_TTM",
               "000688_PE_TTM", "period_composite_PE_TTM"]
    with open(tmp_path / "raw_valuation_pe_ttm.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=pe_cols)
        w.writeheader()
        for i, d in enumerate(dates):
            w.writerow({"date": d, "H00300_PE_TTM": str(10 + i), "H00852_PE_TTM": str(20 + i),
                        "H00922_PE_TTM": str(8 + i), "000688_PE_TTM": "",
                        "period_composite_PE_TTM": str(15 + i)})
        # 非中证交易日行
        w.writerow({"date": "2021-01-09", "H00300_PE_TTM": "99", "H00852_PE_TTM": "99",
                    "H00922_PE_TTM": "99", "000688_PE_TTM": "", "period_composite_PE_TTM": "99"})
    with open(tmp_path / "raw_valuation_period_composite_sw.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["date", "period_composite_PB", "period_composite_DP"])
        w.writeheader()
        for i, d in enumerate(dates):
            w.writerow({"date": d, "period_composite_PB": str(2 + i * 0.01), "period_composite_DP": "2"})
    with open(tmp_path / "raw_yield_10y.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["date", "china_10y_yield_pct"])
        w.writeheader()
        for i, d in enumerate(dates):
            w.writerow({"date": d, "china_10y_yield_pct": str(3 + i * 0.01)})
    md = m.MarketData(str(tmp_path))
    assert md.calendar == dates
    assert md.data_notes["pe_raw_rows"] == 6
    assert md.data_notes["pe_non_trading_rows_removed"] == 1
    assert md.data_notes["pe_missing_trading_days_after_align"] == 0
    assert len(md.pe["hs300"]) == 5
    # 非交易日行的 99 不应进入序列
    assert all(v < 90 for v in md.pe["hs300"].values())
