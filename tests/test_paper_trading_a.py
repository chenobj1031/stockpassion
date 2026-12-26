"""A 50% 防守腿测试：T-1/T 成交、阶梯、只补位不调仓、牛市卖出阶梯、分位口径。"""

from __future__ import annotations

import csv
import math
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from paper_trading import config as C  # noqa: E402
from paper_trading.a_leg import ALeg  # noqa: E402
from paper_trading.data_a import (  # noqa: E402
    AMarketData, ASSET_SPECS, drawdown_3y_series, percentile_series, sma_series,
)

FIXTURE_RAW = ROOT / "tests" / "fixtures" / "paper_trading" / "raw"
CHEAPNESS_KEY = {
    "hs300": "hs300", "zz1000": "zz1000", "hongli": "hongli",
    "growth": "growth_dd", "cycle": "cycle_pb", "bond": "bond",
}


def _business_days(start: str, end: str) -> list[str]:
    d = date.fromisoformat(start)
    e = date.fromisoformat(end)
    out = []
    while d <= e:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _make_data(calendar, *, levels=None, cheapness_by_date=None, ma60=None, ma99=None):
    assets = list(ASSET_SPECS)
    levels = levels or {}
    full_levels = {a: {d: 100.0 for d in calendar} for a in assets}
    for a, mapping in levels.items():
        full_levels[a].update(mapping)
    cheapness: dict[str, dict[str, float]] = {}
    for d, vals in (cheapness_by_date or {}).items():
        for asset, v in vals.items():
            key = CHEAPNESS_KEY[asset]
            cheapness.setdefault(key, {})[d] = v
    m60 = {a: {d: 1.0 for d in calendar} for a in assets}
    m99 = {a: {d: 1.0 for d in calendar} for a in assets}
    for a, mapping in (ma60 or {}).items():
        m60[a].update(mapping)
    for a, mapping in (ma99 or {}).items():
        m99[a].update(mapping)
    return AMarketData.from_parts(
        calendar=calendar, levels=full_levels, cheapness=cheapness, ma60=m60, ma99=m99,
    )


def _all_dates_top4(calendar, value):
    return {d: {a: value for a in ("hs300", "zz1000", "hongli", "growth")} | {"cycle": 80.0, "bond": 90.0}
            for d in calendar}


# ---------- T-1 信号 / T 收盘成交 ----------


def test_a_monthly_signal_is_t_minus_1_and_fills_at_t_close():
    cal = ["2026-12-31", "2027-01-04", "2027-01-05"]
    # T-1（2026-12-31）便宜 -> 平均分位 35 触发档位 1；T 日快照故意改贵，不能反过来影响信号
    cheap = {
        "2026-12-31": {"hs300": 35, "zz1000": 35, "hongli": 35, "growth": 35, "cycle": 80, "bond": 90},
        "2027-01-04": {a: 95 for a in ASSET_SPECS},
        "2027-01-05": {a: 95 for a in ASSET_SPECS},
    }
    levels = {a: {"2026-12-31": 100.0, "2027-01-04": 110.0, "2027-01-05": 112.0}
              for a in ASSET_SPECS}
    data = _make_data(cal, levels=levels, cheapness_by_date=cheap)
    res = ALeg(data, start_date="2027-01-04", initial_budget=50_000_000.0).run()
    assert res.end_date == "2027-01-05"
    buys = [t for t in res.trades if t["side"] == "BUY"]
    assert len(buys) == 4
    assert {t["date"] for t in buys} == {"2027-01-04"}
    assert {t["signal_date"] for t in buys} == {"2026-12-31"}
    assert all(t["price"] == pytest.approx(110.0) for t in buys)
    assert all(t["amount"] == 5_000_000.0 for t in buys)  # 档位1：A 预算 10%/席
    assert res.daily[0]["a_cash"] == pytest.approx(29_994_000.0)  # 4×(5,000,000+佣金1,500)


def test_a_does_not_use_t_day_data_as_signal():
    cal = ["2026-12-31", "2027-01-04", "2027-01-05"]
    cheap = {
        "2026-12-31": {a: 95 for a in ASSET_SPECS},
        "2027-01-04": {"hs300": 10, "zz1000": 10, "hongli": 10, "growth": 10, "cycle": 90, "bond": 90},
        "2027-01-05": {"hs300": 10, "zz1000": 10, "hongli": 10, "growth": 10, "cycle": 90, "bond": 90},
    }
    data = _make_data(cal, cheapness_by_date=cheap)
    res = ALeg(data, start_date="2027-01-04", initial_budget=50_000_000.0).run()
    assert res.trades == []
    assert res.daily[0]["tier"] == 0
    assert res.daily[0]["a_budget"] == 50_000_000.0


# ---------- 建仓阶梯 ----------


def test_a_ladder_20_35_50_and_equal_four_seats():
    cal = _business_days("2026-12-31", "2027-04-05")
    mf = set()
    # 找每月初交易日及其 T-1 信号日
    seen = set()
    month_first = []
    for d in cal:
        if d >= "2027-01-04" and d[:7] not in seen:
            seen.add(d[:7])
            month_first.append(d)
    # 信号日为月初交易日的前一交易日
    idx = {d: i for i, d in enumerate(cal)}
    sig_for = {d: cal[idx[d] - 1] for d in month_first if idx[d] > 0}
    cheap = _all_dates_top4(cal, 35.0)
    cheap[sig_for["2027-02-01"]] = {"hs300": 25, "zz1000": 25, "hongli": 25, "growth": 25, "cycle": 80, "bond": 90}
    cheap[sig_for["2027-03-01"]] = {"hs300": 15, "zz1000": 15, "hongli": 15, "growth": 15, "cycle": 80, "bond": 90}
    cheap[sig_for["2027-04-01"]] = {"hs300": 10, "zz1000": 10, "hongli": 10, "growth": 10, "cycle": 80, "bond": 90}
    data = _make_data(cal, cheapness_by_date=cheap)
    res = ALeg(data, start_date="2027-01-04", initial_budget=50_000_000.0).run()
    buy_dates = sorted({t["date"] for t in res.trades})
    assert buy_dates == ["2027-01-04", "2027-02-01", "2027-03-01"]
    jan = [t for t in res.trades if t["date"] == "2027-01-04"]
    feb = [t for t in res.trades if t["date"] == "2027-02-01"]
    mar = [t for t in res.trades if t["date"] == "2027-03-01"]
    assert len(jan) == len(feb) == len(mar) == 4
    assert all(t["amount"] == 5_000_000.0 for t in jan)       # 20% / 4
    assert all(t["amount"] == pytest.approx(3_749_550.0) for t in feb)  # 49,994,000×7.5%
    assert all(3_700_000.0 <= t["amount"] <= 3_750_000.0 for t in mar)   # 含费用后按可用现金略调
    # 每席累计 12.5% 总资金；4 席约 5,000 万（费用计入现金与持仓成本）
    assert res.daily[-1]["tier"] == 3
    assert res.daily[-1]["a_cash"] == pytest.approx(0.34, abs=0.01)
    assert res.daily[-1]["a_leg"] == pytest.approx(49_985_004.15, abs=1.0)
    # 非月初交易日不交易
    assert all(t["date"] in {"2027-01-04", "2027-02-01", "2027-03-01"} for t in res.trades)
    assert res.monthly_checks[-1]["avg_cheapness"] == pytest.approx(10.0)


# ---------- 只在清仓后补位；不做再平衡 ----------


def test_a_no_rebalance_on_drift_and_refill_only_after_full_clear_next_month():
    cal = _business_days("2026-12-31", "2027-04-05")
    idx = {d: i for i, d in enumerate(cal)}
    cheap = _all_dates_top4(cal, 35.0)
    # 2 月信号（1 月最后一个交易日）：hs300 贵、周期最便宜，补位应选周期
    cheap["2027-01-29"] = {
        "hs300": 95, "zz1000": 60, "hongli": 60, "growth": 60, "cycle": 5, "bond": 95,
    }
    # hs300 价格路径：100 -> 201(信号卖半) -> 202(成交) -> 90(信号破60) -> 88(加仓) -> 80(信号破99) -> 78(全卖)
    levels = {"hs300": {
        "2027-01-04": 100.0, "2027-01-05": 201.0, "2027-01-06": 202.0,
        "2027-01-07": 90.0, "2027-01-08": 88.0,
        "2027-01-11": 80.0, "2027-01-12": 78.0,
    }}
    ma60 = {"hs300": {"2027-01-07": 95.0}}
    ma99 = {"hs300": {"2027-01-11": 85.0}}
    data = _make_data(cal, levels=levels, cheapness_by_date=cheap, ma60=ma60, ma99=ma99)
    res = ALeg(data, start_date="2027-01-04", initial_budget=50_000_000.0).run()

    # 1/12 全清仓之前只有部分卖出，不应产生 pending refill
    events_before = [e for e in res.events if e["date"] <= "2027-01-12"]
    assert any(e["type"] == "full_clear" for e in events_before)
    assert any(e["type"] == "trigger_100pct_half_sell" for e in events_before)
    assert any(e["type"] == "addon_20pct" for e in events_before)
    assert res.events.index([e for e in res.events if e["type"] == "full_clear"][0]) > \
        res.events.index([e for e in res.events if e["type"] == "trigger_100pct_half_sell"][0])

    # 1/12 之后到 2/1 之前不得有交易（不因价格漂移再平衡）
    between = [t for t in res.trades if "2027-01-12" < t["date"] < "2027-02-01"]
    assert between == []
    # 2/1 补位买入周期，且不动其他 3 个持仓
    feb = [t for t in res.trades if t["date"] == "2027-02-01"]
    assert len(feb) == 1 and feb[0]["side"] == "BUY"
    assert feb[0]["asset"] == "cycle"
    assert feb[0]["amount"] == pytest.approx(5_239_000.0, rel=0.01)  # 档位1 单席 10% × A 净值
    other_assets = {"zz1000", "hongli", "growth"}
    other_trades = [t for t in res.trades if t["asset"] in other_assets and t["date"] != "2027-01-04"]
    assert other_trades == []
    assert res.daily[-1]["tier"] == 1
    assert len(res.final_positions) == 4
    # 清仓日在前半月、补位日在下月第一个交易日
    assert feb[0]["date"] == "2027-02-01"


def test_a_sell_before_buy_same_day_on_month_first():
    cal = _business_days("2026-12-31", "2027-02-05")
    cheap = _all_dates_top4(cal, 35.0)
    # 2 月首个交易日信号（1/29）：平均分位 25 -> 档位升到 2
    cheap["2027-01-29"] = {
        "hs300": 25, "zz1000": 25, "hongli": 25, "growth": 25, "cycle": 80, "bond": 90,
    }
    # hs300：1/5 信号翻倍 -> 1/6 卖半仓；15 日内不加仓；1/29 信号破 60 日线 -> 2/1 清仓
    levels = {"hs300": {"2027-01-04": 100.0, "2027-01-05": 201.0, "2027-01-06": 202.0}}
    ma60 = {"hs300": {"2027-01-29": 120.0}}
    data = _make_data(cal, levels=levels, cheapness_by_date=cheap, ma60=ma60)
    res = ALeg(data, start_date="2027-01-04", initial_budget=50_000_000.0).run()
    feb = [t for t in res.trades if t["date"] == "2027-02-01"]
    assert feb, "2/1 应有清仓卖出和阶梯加仓买入"
    assert feb[0]["side"] == "SELL" and feb[0]["asset"] == "hs300"
    assert all(t["side"] == "BUY" for t in feb[1:])
    # 清仓后空席不在同一天补位，等 3 月第一个交易日
    assert len([t for t in feb[1:] if t["side"] == "BUY"]) == 3
    assert res.daily[-1]["tier"] == 2


def test_a_missing_price_is_marked_not_traded_no_imputation():
    cal = ["2026-12-31", "2027-01-04"]
    cheap = {"hs300": {"2026-12-31": 35}, "zz1000": {"2026-12-31": 35},
             "hongli": {"2026-12-31": 35}, "growth_dd": {"2026-12-31": 35},
             "cycle_pb": {"2026-12-31": 80}, "bond": {"2026-12-31": 90}}
    levels = {a: {"2026-12-31": 100.0, "2027-01-04": 100.0} for a in ASSET_SPECS}
    levels["hs300"].pop("2027-01-04")  # 成交日价格查不到
    data = AMarketData.from_parts(calendar=cal, levels=levels, cheapness=cheap)
    res = ALeg(data, start_date="2027-01-04", initial_budget=50_000_000.0).run()
    # 缺价品种不买、不估算价格；其余 3 个仍按规则买入
    assert not any(t["asset"] == "hs300" for t in res.trades)
    assert any(e["type"] == "data_missing" and e["asset"] == "hs300" for e in res.events)
    assert any(t["asset"] == "zz1000" for t in res.trades)


def test_a_partial_sell_does_not_trigger_refill():
    cal = _business_days("2026-12-31", "2027-03-05")
    cheap = _all_dates_top4(cal, 35.0)
    # 2 月信号让未持有品种最便宜，若错误地在部分卖出后补位就会发生交易
    cheap["2027-01-29"] = {
        "hs300": 10, "zz1000": 60, "hongli": 60, "growth": 60, "cycle": 5, "bond": 95,
    }
    levels = {"hs300": {"2027-01-04": 100.0, "2027-01-05": 201.0, "2027-01-06": 202.0}}
    # 卖出后半仓，MA60 一直低于价格，不触发加仓/卖完
    data = _make_data(cal, levels=levels, cheapness_by_date=cheap)
    res = ALeg(data, start_date="2027-01-04", initial_budget=50_000_000.0).run()
    assert [t["side"] for t in res.trades if t["date"] == "2027-01-06"] == ["SELL"]
    assert any(e["type"] == "trigger_100pct_half_sell" for e in res.events)
    assert not any(e["type"] == "full_clear" for e in res.events)
    feb = [t for t in res.trades if t["date"] == "2027-02-01"]
    assert feb == []


# ---------- 牛市卖出阶梯各分支 ----------


def test_a_bull_sell_plus35_half_then_break60_full():
    cal = _business_days("2026-12-31", "2027-01-20")
    cheap = _all_dates_top4(cal, 35.0)
    levels = {"hs300": {
        "2027-01-04": 100.0, "2027-01-05": 201.0, "2027-01-06": 202.0,
        "2027-01-07": 95.0, "2027-01-08": 94.0,
        "2027-01-11": 127.0, "2027-01-12": 128.0,
        "2027-01-13": 90.0, "2027-01-14": 89.0,
    }}
    ma60 = {"hs300": {"2027-01-07": 96.0, "2027-01-13": 95.0}}
    data = _make_data(cal, levels=levels, cheapness_by_date=cheap, ma60=ma60)
    res = ALeg(data, start_date="2027-01-04", initial_budget=50_000_000.0).run()
    hs = [t for t in res.trades if t["asset"] == "hs300"]
    assert [(t["date"], t["side"], t["reason"]) for t in hs[1:]] == [
        ("2027-01-06", "SELL", "牛市+100%卖一半"),
        ("2027-01-08", "BUY", "卖出后15日内破60日线加仓20%"),
        ("2027-01-12", "SELL", "加仓后30日内相对加仓价涨35%卖50%"),
        ("2027-01-14", "SELL", "加仓后30日内破60日线卖完"),
    ]
    # 加仓价为 1/8 的 T 收盘 94；1/11 信号 127 >= 94*1.35=126.9 -> 1/12 卖 50%
    assert hs[2]["price"] == pytest.approx(94.0)
    assert hs[3]["price"] == pytest.approx(128.0)
    assert res.counters["addon_30d_35pct_half_sell"] == 1
    assert any(e["type"] == "full_clear" for e in res.events)


def test_a_same_day_priority_full_sell_over_plus35():
    cal = _business_days("2026-12-31", "2027-01-15")
    cheap = _all_dates_top4(cal, 35.0)
    levels = {"hs300": {
        "2027-01-04": 100.0, "2027-01-05": 201.0, "2027-01-06": 202.0,
        "2027-01-07": 95.0, "2027-01-08": 94.0,
        "2027-01-11": 127.0, "2027-01-12": 128.0,
    }}
    # 1/11 信号日同时满足：跌破 99 日线（130 > 127）且相对加仓价涨 35%（127 >= 126.9）
    ma60 = {"hs300": {"2027-01-07": 96.0}}
    ma99 = {"hs300": {"2027-01-11": 130.0}}
    data = _make_data(cal, levels=levels, cheapness_by_date=cheap, ma60=ma60, ma99=ma99)
    res = ALeg(data, start_date="2027-01-04", initial_budget=50_000_000.0).run()
    hs = [t for t in res.trades if t["asset"] == "hs300"]
    assert [(t["date"], t["side"], t["reason"]) for t in hs[1:]] == [
        ("2027-01-06", "SELL", "牛市+100%卖一半"),
        ("2027-01-08", "BUY", "卖出后15日内破60日线加仓20%"),
        ("2027-01-12", "SELL", "加仓后30日内跌破99日线全卖"),
    ]
    assert res.counters["same_day_multi_condition"] == 1
    assert res.counters["addon_30d_ma99_full_sell"] == 1
    assert res.counters["addon_30d_35pct_half_sell"] == 0


def test_a_no_addon_15d_expired_then_break60_full_sell():
    cal = _business_days("2026-12-31", "2027-02-10")
    cheap = _all_dates_top4(cal, 35.0)
    levels = {"hs300": {"2027-01-04": 100.0, "2027-01-05": 201.0, "2027-01-06": 202.0}}
    # 卖出半仓后 15 个交易日内 MA60 都在价格下方（不加仓）；第 15 日之后某信号日破 60 日线
    # sell_half_date = 2027-01-06；第 15 个交易日 = 2027-01-27
    ma60 = {"hs300": {"2027-01-28": 250.0}}
    data = _make_data(cal, levels=levels, cheapness_by_date=cheap, ma60=ma60)
    res = ALeg(data, start_date="2027-01-04", initial_budget=50_000_000.0).run()
    hs = [t for t in res.trades if t["asset"] == "hs300" and t["date"] <= "2027-01-29"]
    assert [(t["date"], t["side"], t["reason"]) for t in hs[1:]] == [
        ("2027-01-06", "SELL", "牛市+100%卖一半"),
        ("2027-01-29", "SELL", "剩余仓位破60日线卖完(未加仓)"),
    ]
    assert res.counters["no_addon_15d_expired"] == 1
    assert res.counters["addon_20pct"] == 0
    assert res.counters["remaining_ma60_full_sell_no_addon"] == 1


# ---------- 排名/替代/缺失/分位 ----------


def test_a_indicator_substitute_and_ranking_tie_rules():
    cal = ["2026-12-31"]
    cheap = {
        "hs300": {"2026-12-31": 99}, "zz1000": {"2026-12-31": 99},
        "hongli": {"2026-12-31": 30}, "growth_dd": {"2026-12-31": 30},
        "cycle": {"2026-12-31": 99},  # 替代 PE（99），应被 PB 主指标（30）覆盖
        "cycle_pb": {"2026-12-31": 30}, "bond": {"2026-12-31": 30},
    }
    data = AMarketData.from_parts(
        calendar=cal, levels={a: {d: 100.0 for d in cal} for a in ASSET_SPECS},
        cheapness=cheap,
    )
    assert data.indicator("hongli", "2026-12-31")["basis"] == "替代:PE_TTM 5年分位"
    assert data.indicator("hongli", "2026-12-31")["substitute"] is True
    assert data.indicator("growth", "2026-12-31")["basis"] == "替代:3年回撤5年分位"
    assert data.indicator("cycle", "2026-12-31")["basis"] == "PB 5年分位"
    assert data.indicator("cycle", "2026-12-31")["main"] is True
    assert data.indicator("bond", "2026-12-31")["basis"].startswith("10年收益率")
    rank = data.ranking("2026-12-31")
    # 同为 30 分位：主指标（cycle/bond）排在替代指标（hongli/growth）前
    assert [r["asset"] for r in rank[:2]] == ["cycle", "bond"]
    assert [r["asset"] for r in rank[2:4]] == ["hongli", "growth"]
    # 同为替代指标时：维持原持有（growth）优先于代码顺序（hongli）
    rank2 = data.ranking("2026-12-31", held={"growth"})
    assert [r["asset"] for r in rank2 if r["cheapness"] == 30] == ["cycle", "bond", "growth", "hongli"]
    assert next(r for r in rank2 if r["asset"] == "growth")["held"] is True


def test_a_snapshot_missing_asset_marked_cannot_judge_and_no_tier():
    cal = ["2026-12-31"]
    cheap = {
        "hs300": {"2026-12-31": 20}, "zz1000": {"2026-12-31": 20},
        "hongli": {"2026-12-31": 20}, "growth_dd": {"2026-12-31": 20},
        "cycle_pb": {"2026-12-31": 20},
        # bond 缺
    }
    data = AMarketData.from_parts(
        calendar=cal, levels={a: {d: 100.0 for d in cal} for a in ASSET_SPECS},
        cheapness=cheap,
    )
    snap = data.snapshot("2026-12-31")
    assert snap["can_judge"] is False
    assert snap["judgment"] == "数据不全、不能判"
    assert snap["rankable_count"] == 5
    assert [m["asset"] for m in snap["missing_assets"]] == ["bond"]
    assert snap["missing_assets"][0]["status"] == "数据不全、不能判"
    assert snap["missing_assets"][0]["missing_indicator"] == "10年国债收益率5年分位"
    assert snap["missing_assets"][0]["missing_date"] == "2026-12-31"
    assert snap["exited_ranking"] == ["bond"]
    # 不能判：不产出档位（None，不是默认 0），不拿缺主指标的残缺排名算平均分位
    assert snap["top4"] == []
    assert snap["avg_cheapness"] is None
    assert snap["triggered_tier"] is None
    assert snap["reason_code"] == "primary_indicator_missing"
    assert snap["gate"]["status"] == "cannot_judge"


def _primary_missing_data():
    """沪深300 主指标 PE 缺失、但 3 年回撤序列存在：旧行为会静默降级算出 3 档。"""
    cal = ["2026-12-23", "2026-12-24"]
    cheap = {
        "hs300_dd": {"2026-12-23": 10},  # 未批准候选替代：旧代码会拿它当沪深300
        "zz1000": {"2026-12-23": 10},
        "hongli": {"2026-12-23": 10},
        "growth_dd": {"2026-12-23": 10},
        "cycle": {"2026-12-23": 10},
        "bond": {"2026-12-23": 10},
    }
    return AMarketData.from_parts(
        calendar=cal, levels={a: {d: 100.0 for d in cal} for a in ASSET_SPECS},
        cheapness=cheap,
    )


def test_a_primary_indicator_missing_is_cannot_judge_not_silent_fallback():
    data = _primary_missing_data()
    assert data.indicator("hs300", "2026-12-23") is None
    snap = data.snapshot("2026-12-23")
    assert snap["can_judge"] is False
    assert snap["judgment"] == "数据不全、不能判"
    assert snap["triggered_tier"] is None
    assert snap["reason_code"] == "primary_indicator_missing"
    assert snap["gate"]["reason_code"] == "primary_indicator_missing"
    assert snap["gate"]["output"] is None
    assert snap["avg_cheapness"] is None
    assert snap["top4"] == []
    assert snap["exited_ranking"] == ["hs300"]
    m = snap["missing_primary"][0]
    assert (m["asset"], m["status"]) == ("hs300", "数据不全、不能判")
    assert m["missing_indicator"] == "PE_TTM 5年分位"
    assert m["missing_date"] == "2026-12-23"
    assert m["exit_ranking"] is True

    res = ALeg(data, start_date="2026-12-24", initial_budget=50_000_000.0,
               initial_build_date="2026-12-24").run()
    assert res.trades == [] and res.final_positions == []
    assert res.daily[-1]["tier"] == 0
    assert res.daily[-1]["a_leg"] == 0.0
    assert res.daily[-1]["a_cash"] == 50_000_000.0
    ev = [e for e in res.events if e["type"] == "initial_build"]
    assert len(ev) == 1
    assert ev[0]["status"] == "cannot_judge"
    assert ev[0]["judgment"] == "数据不全、不能判"
    assert ev[0]["triggered_tier"] is None and ev[0]["avg_cheapness"] is None
    assert ev[0]["target_each"] is None and ev[0]["assets"] == []
    assert ev[0]["reason_code"] == "primary_indicator_missing"
    assert ev[0]["exited_ranking"] == ["hs300"]
    assert "PE_TTM 5年分位" in ev[0]["detail"]
    assert "2026-12-23" in ev[0]["detail"] and "hs300" in ev[0]["detail"]


def test_a_monthly_check_missing_primary_does_not_build_or_add():
    cal = ["2026-12-23", "2026-12-24", "2026-12-31", "2027-01-04"]
    cheap = {
        "hs300": {"2026-12-23": 30},
        "zz1000": {"2026-12-23": 30, "2026-12-31": 10},
        "hongli": {"2026-12-23": 30, "2026-12-31": 10},
        "growth_dd": {"2026-12-23": 30, "2026-12-31": 10},
        "cycle_pb": {"2026-12-23": 30, "2026-12-31": 10},
        "bond": {"2026-12-23": 30, "2026-12-31": 10},
        # 月首评估信号日：hs300 主指标缺失，只剩未批准的回撤序列
        "hs300_dd": {"2026-12-31": 10},
    }
    data = AMarketData.from_parts(
        calendar=cal, levels={a: {d: 100.0 for d in cal} for a in ASSET_SPECS},
        cheapness=cheap,
    )
    res = ALeg(data, start_date="2026-12-24", initial_budget=50_000_000.0,
               initial_build_date="2026-12-24").run()
    assert len(res.final_positions) == 4  # 12-24 初始化建仓仍正常
    assert res.daily[0]["tier"] == 2
    assert [t for t in res.trades if t["date"] == "2027-01-04"] == []
    assert res.daily[-1]["tier"] == 2  # 数据不全不能判，不升级、不加仓
    assert len(res.final_positions) == 4
    mc = res.monthly_checks[-1]
    assert mc["trade_date"] == "2027-01-04"
    assert mc["can_judge"] is False and mc["judgment"] == "数据不全、不能判"
    assert mc["triggered_tier"] is None and mc["new_tier"] is None
    assert mc["current_tier_unchanged"] == 2
    assert mc["reason_code"] == "primary_indicator_missing"
    assert mc["gate"]["status"] == "cannot_judge" and mc["gate"]["output"] is None
    assert mc["exited_ranking"] == ["hs300"]
    assert mc["actions"] and mc["actions"][0]["reason"] == "数据不全、不能判"
    assert mc["actions"][0]["reason_code"] == "primary_indicator_missing"
    ev = [e for e in res.events if e["type"] == "data_incomplete"]
    assert len(ev) == 1 and ev[0]["status"] == "cannot_judge"
    assert ev[0]["exited_ranking"] == ["hs300"]


def test_a_approved_active_substitutions_unchanged():
    cal = ["2026-12-23"]
    cheap = {
        "hs300": {"2026-12-23": 50}, "zz1000": {"2026-12-23": 50},
        "hongli": {"2026-12-23": 50}, "growth_dd": {"2026-12-23": 20},
        "cycle": {"2026-12-23": 40},  # 周期 PB 缺 → 已批准替代 PE
        "bond": {"2026-12-23": 50},
    }
    data = AMarketData.from_parts(
        calendar=cal, levels={a: {d: 100.0 for d in cal} for a in ASSET_SPECS},
        cheapness=cheap,
    )
    assert data.indicator("growth", "2026-12-23")["basis"] == "替代:3年回撤5年分位"
    cy = data.indicator("cycle", "2026-12-23")
    assert cy["basis"] == "替代:PE_TTM 5年分位" and cy["substitute"] is True
    snap = data.snapshot("2026-12-23")
    assert snap["can_judge"] is True and snap["judgment"] == "ok"
    # top4: growth 20, cycle 40, hs300 50, zz1000 50 -> avg 40 -> tier 1
    assert snap["triggered_tier"] == 1 and snap["avg_cheapness"] == pytest.approx(40.0)
    # 周期 PE 也缺时，按已批准顺序退到 3 年回撤
    cheap2 = dict(cheap)
    cheap2.pop("cycle")
    cheap2["cycle_dd"] = {"2026-12-23": 35}
    data2 = AMarketData.from_parts(
        calendar=cal, levels={a: {d: 100.0 for d in cal} for a in ASSET_SPECS},
        cheapness=cheap2,
    )
    cy2 = data2.indicator("cycle", "2026-12-23")
    assert cy2["basis"] == "替代:3年回撤5年分位" and cy2["substitute"] is True
    assert data2.snapshot("2026-12-23")["can_judge"] is True


def test_a_percentile_drawdown_sma_formula():
    vals = {"2020-01-01": 1.0, "2020-01-02": 2.0, "2020-01-03": 3.0, "2020-01-04": 2.0}
    p = percentile_series(vals, min_years=0, min_obs=3, max_years=1)
    assert p["2020-01-03"] == pytest.approx(100.0)
    assert p["2020-01-04"] == pytest.approx(75.0)
    pi = percentile_series(vals, invert=True, min_years=0, min_obs=3, max_years=1)
    assert pi["2020-01-04"] == pytest.approx(25.0)
    sma = sma_series({"2020-01-01": 1.0, "2020-01-02": 2.0, "2020-01-03": 3.0}, 3)
    assert sma == {"2020-01-03": pytest.approx(2.0)}
    # 回撤：至少 3 年价格历史
    dd = drawdown_3y_series({
        "2020-01-02": 100.0, "2022-12-30": 100.0, "2023-01-03": 80.0, "2023-06-01": 120.0,
    }, years=3)
    assert dd["2023-01-03"] == pytest.approx(0.2)
    assert dd["2023-06-01"] == pytest.approx(0.0)


def test_a_real_20261222_fixture_snapshot_matches_production_data():
    data = AMarketData.from_raw_dir(FIXTURE_RAW)
    # 截止日从夹具数据本身读取，不写死具体日期；并校验截止日当天数据存在且完整。
    with (FIXTURE_RAW / "raw_levels.csv").open("r", encoding="utf-8-sig", newline="") as fh:
        level_rows = list(csv.DictReader(fh))
    previous_day = level_rows[-2]["date"]
    last_row = level_rows[-1]
    last_day = last_row["date"]
    assert last_day > previous_day, "raw_levels 截止日必须晚于前一行"
    assert last_day == max(r["date"] for r in level_rows), "raw_levels 最后一行必须是最新日期"
    # 截止日当天 raw_levels 的每一列都必须有值且为有限数值（不能缺列/留空行）
    for col, raw in last_row.items():
        assert col == "date" or (raw or "").strip(), f"raw_levels {last_day} 缺列 {col}"
        if col != "date":
            value = float(raw)
            assert math.isfinite(value), f"raw_levels {last_day} 列 {col} 不是有限数值：{raw!r}"
    # 数值管线读出的截止日与夹具最后一行一致，且 6 个品种在截止日当天都有序列值
    assert data.data_as_of == last_day
    assert data.calendar[-1] == last_day
    for asset, spec in ASSET_SPECS.items():
        assert last_day in data.levels[asset], f"{asset} 缺截止日 {last_day} 的 levels 值"
        assert data.levels[asset][last_day] == pytest.approx(float(last_row[spec["return_col"]]))
    # 截止日国债收益率夹具也必须存在且非空
    with (FIXTURE_RAW / "raw_yield_10y.csv").open("r", encoding="utf-8-sig", newline="") as fh:
        yield_rows = list(csv.DictReader(fh))
    assert yield_rows[-1]["date"] == last_day
    assert (yield_rows[-1]["china_10y_yield_pct"] or "").strip()
    assert math.isfinite(float(yield_rows[-1]["china_10y_yield_pct"]))
    snap = data.snapshot("2026-12-22")
    assert snap["rankable_count"] == 6
    assert snap["avg_cheapness"] == pytest.approx(45.966047, abs=1e-4)
    assert snap["triggered_tier"] == 0
    assert snap["mixed_basis"] is True
    assert [x["asset"] for x in snap["top4"]] == ["growth", "cycle", "zz1000", "hs300"]
    assert next(x for x in snap["rankable"] if x["asset"] == "growth")["substitute"] is True
    assert next(x for x in snap["rankable"] if x["asset"] == "cycle")["basis"] == "PB 5年分位"
    # 与历史回测核对面板 2026-12-01 平均分位 48.3532 一致（口径未变）
    lmf = data.snapshot("2026-12-01")
    assert lmf["avg_cheapness"] == pytest.approx(48.3532, abs=1e-4)
    assert data.file_hashes and all(len(v) == 64 for v in data.file_hashes.values())


def test_a_real_20261223_snapshot_uses_official_pe_and_is_tier0():
    """2026-12-23 主指标 PE_TTM 已由中证官网补齐；平均分位 47.88% 未达 40% 一档。"""
    data = AMarketData.from_raw_dir(FIXTURE_RAW)
    snap = data.snapshot("2026-12-23")
    assert snap["rankable_count"] == 6
    assert snap["avg_cheapness"] == pytest.approx(47.880168, abs=1e-4)
    assert snap["triggered_tier"] == 0
    assert snap["mixed_basis"] is True
    assert [x["asset"] for x in snap["top4"]] == ["growth", "zz1000", "cycle", "hs300"]
    by_asset = {x["asset"]: x for x in snap["rankable"]}
    assert by_asset["hs300"]["basis"] == "PE_TTM 5年分位" and by_asset["hs300"]["substitute"] is False
    assert by_asset["zz1000"]["basis"] == "PE_TTM 5年分位" and by_asset["zz1000"]["substitute"] is False
    assert by_asset["cycle"]["basis"] == "替代:PE_TTM 5年分位" and by_asset["cycle"]["substitute"] is True
    assert by_asset["hongli"]["basis"] == "替代:PE_TTM 5年分位" and by_asset["hongli"]["substitute"] is True
    assert by_asset["growth"]["basis"] == "替代:3年回撤5年分位" and by_asset["growth"]["substitute"] is True
    assert by_asset["bond"]["basis"] == "10年收益率5年分位(高=便宜)" and by_asset["bond"]["substitute"] is False
