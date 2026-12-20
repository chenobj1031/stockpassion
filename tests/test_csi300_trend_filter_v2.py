"""趋势过滤 v2 测试：仅调仓频率 20→60 日；边界、空仓、MA、成本、通过标准。"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from stockpassion import db
from stockpassion.calendar import TradingCalendar
from stockpassion.models import DailyBar
from stockpassion.research import DEFAULT_CONFIG, MarketData
from stockpassion.research.csi300 import CSI300_CONFIG, load_csi300_market_data
from stockpassion.research.engine import run_engine
from stockpassion.research.trend_filter import (
    evaluate_trend_filter_v2,
    load_prewarm_index,
)

ROOT = Path(__file__).resolve().parents[1]
RESEARCH_DB = ROOT / "data" / "research_v1.db"
INDEX_FIXTURE = ROOT / "tests" / "fixtures" / "index_ths_000300_000905_2023_2026.json"
PREWARM_FIXTURE = ROOT / "tests" / "fixtures" / "index_ths_000300_2022.json"


def make_bar(code: str, day: date, price: float) -> DailyBar:
    bar = DailyBar(
        code=code, trade_date=day, open=price, high=price, low=price,
        close=price, volume=100_000, amount=None, turnover_rate=None,
        adjust="raw", source="test",
    )
    bar.validate()
    return bar


def make_market(codes, bars, days, membership_eligible) -> MarketData:
    calendar = TradingCalendar.from_dates(days, source="test")
    return MarketData(
        codes=tuple(codes), coverage={c: "no_event" for c in codes},
        names={c: c for c in codes},
        bars={c: {b.trade_date: b for b in bars[c]} for c in codes},
        actions={c: () for c in codes}, calendar=calendar,
        input_digest="test-input-digest", risk_status={},
        membership_eligible=membership_eligible,
    )


def _days(n: int) -> list[date]:
    start = date(2024, 1, 1)
    return [start + timedelta(days=i) for i in range(n)]


def test_rebalance_60d_boundaries_and_filter_cash():
    days = _days(205)
    codes = [f"00000{i}.SZ" for i in range(1, 6)]
    bars = {
        code: [make_bar(code, d, 10 + i * (idx + 1) * 0.05)
               for i, d in enumerate(days)]
        for idx, code in enumerate(codes)
    }
    membership = {d: tuple(codes) for d in days}
    data = make_market(codes, bars, days, membership)
    config60 = DEFAULT_CONFIG.__class__(
        start=days[0], end=days[-1], lookback_days=20, rebalance_every=60,
        top_n=5, initial_cash=Decimal("100000"))
    # 60 日调仓：信号日 = 20,80,140,200；执行日 = 21,81,141,201
    result = run_engine(data, config60, signal_mode="raw", membership=membership)
    assert [r.signal_date for r in result.rebalances] == [
        days[20], days[80], days[140], days[200]]
    assert [r.exec_date for r in result.rebalances] == [
        days[21], days[81], days[141], days[201]]
    assert len(result.rebalances) == 4
    # 20 日调仓对照：信号日 20,40,60,... 边界不同
    config20 = replace(config60, rebalance_every=20)
    result20 = run_engine(data, config20, signal_mode="raw", membership=membership)
    assert result20.rebalances[1].signal_date == days[40]
    assert result.rebalances[1].signal_date == days[80]

    # 60 日过滤：信号日 20 关闭、80 打开 -> 81 开盘才买；140 关闭 -> 141 清仓
    states = {d: False for d in days}
    states[days[80]] = True
    filtered = run_engine(
        data, config60, signal_mode="raw", membership=membership,
        market_filter=states)
    assert [r.filter_state for r in filtered.rebalances] == [False, True, False, False]
    assert [f for f in filtered.trades if f.date < days[81]] == []
    assert filtered.daily[50].holdings_count == 0
    assert filtered.daily[50].cash == Decimal("100000")
    assert any(f.date == days[81] and f.side == "buy" for f in filtered.trades)
    assert any(f.date == days[141] and f.side == "sell" for f in filtered.trades)
    assert filtered.daily[-1].holdings_count == 0
    assert filtered.daily[-1].cash == filtered.daily[-1].nav


def test_v2_ma_no_future_and_cost_identity_synthetic():
    from stockpassion.research.breakdown import total_gross_net_cost
    from stockpassion.research.trend_filter import ma_states
    days = _days(10)
    closes = {d: Decimal("100") + Decimal(i) for i, d in enumerate(days)}
    prewarm = {date(2022, 1, 1) + timedelta(days=i): Decimal("90") for i in range(199)}
    info = ma_states(closes, prewarm, days, 200)
    changed = dict(closes)
    for d in days[5:]:
        changed[d] = Decimal("1")
    info2 = ma_states(changed, prewarm, days, 200)
    for d in days[:5]:
        assert info2["states"][d] == info["states"][d]
        assert info2["ma_values"][d] == info["ma_values"][d]
    # 成本恒等：毛利-成本=净利
    days2 = _days(65)
    codes = ["000001.SZ"]
    bars = {codes[0]: [make_bar(codes[0], d, 10 + i * 0.2) for i, d in enumerate(days2)]}
    membership = {d: tuple(codes) for d in days2}
    data = make_market(codes, bars, days2, membership)
    config60 = DEFAULT_CONFIG.__class__(
        start=days2[0], end=days2[-1], lookback_days=20, rebalance_every=60,
        top_n=1, initial_cash=Decimal("100000"))
    states = {d: False for d in days2}
    states[days2[20]] = True
    res = run_engine(data, config60, signal_mode="raw", membership=membership, market_filter=states)
    g = total_gross_net_cost(res)
    assert g["gross_profit"] - g["cost"] == pytest.approx(g["net_profit"], abs=0.01)
    assert g["cost"] == pytest.approx(sum(float(f.total_cost) for f in res.trades))


@pytest.mark.skipif(not RESEARCH_DB.exists(), reason="运行期研究库未生成")
def test_real_trend_filter_v2_suite_and_pass_criteria():
    conn = sqlite3.connect(f"file:{RESEARCH_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        calendar = db.load_trading_days(conn)
        data = load_csi300_market_data(conn, calendar, CSI300_CONFIG, INDEX_FIXTURE)
    finally:
        conn.close()
    prewarm = load_prewarm_index(PREWARM_FIXTURE)
    report = evaluate_trend_filter_v2(data, CSI300_CONFIG, prewarm)
    assert report["source_result_digest"] == (
        "e638b63626fc34756ea08b6604e87c09278e840e5e5a8d247a387ea4c365169b")
    assert report["changed_rule"] == "rebalance_every: 20 -> 60（仅此一项）"
    f = report["filter"]
    assert f["rebalance_every"] == 60
    assert f["signal_days"] == 16
    assert f["signal_dates"][0] == "2023-02-07"
    assert f["signal_dates"][-1] == "2026-10-26"
    assert f["exec_dates"][0] == "2023-02-08"
    assert f["exec_dates"][-1] == "2026-10-27"
    assert f["signal_days_up"] == 11 and f["signal_days_down"] == 5
    assert f["rebalance_off_days"] == 5
    assert f["prewarm_days"] == 242 and f["undefined_days"] == 0
    rows = report["rows"]
    # 对照保持原值
    assert rows["momentum_raw"]["metrics"]["total_return"] == pytest.approx(0.047136)
    assert rows["equal_weight_pit"]["metrics"]["total_return"] == pytest.approx(0.133645)
    assert rows["csi300_price_index"]["metrics"]["total_return"] == pytest.approx(0.026441)
    assert rows["trend_raw"]["gross_net_cost"]["cost_ratio_initial"] == pytest.approx(0.080461)
    # 60 日过滤 raw
    r = rows["trend60_raw"]
    assert r["metrics"]["total_return"] == pytest.approx(0.046706)
    assert r["gross_net_cost"]["gross_return"] == pytest.approx(0.064843)
    assert r["gross_net_cost"]["cost"] == pytest.approx(1813761.21)
    assert r["gross_net_cost"]["cost_ratio_initial"] == pytest.approx(0.018138)
    assert r["metrics"]["max_drawdown"] == pytest.approx(0.592751)
    assert r["metrics"]["sharpe"] == pytest.approx(0.200164)
    assert r["metrics"]["turnover"] == pytest.approx(20.682769)
    assert r["extended"]["average_cash_weight"] == pytest.approx(0.314817)
    assert r["extended"]["average_holdings_count"] == pytest.approx(3.4375)
    assert r["extended"]["max_single_stock_weight"] == pytest.approx(0.348716)
    assert r["n"] == {
        "daily_returns": 960, "fills": 108, "buy_fills": 54,
        "sell_fills": 54, "rebalances": 16, "filter_off_rebalances": 5,
    }
    # 60 日过滤 qfq
    q = rows["trend60_qfq_pit"]
    assert q["metrics"]["total_return"] == pytest.approx(0.005219)
    assert q["gross_net_cost"]["gross_return"] == pytest.approx(0.022974)
    assert q["gross_net_cost"]["cost_ratio_initial"] == pytest.approx(0.017755)
    assert q["metrics"]["max_drawdown"] == pytest.approx(0.608882)
    assert q["metrics"]["sharpe"] == pytest.approx(0.167207)
    # 事前通过标准：成本达标(1.81%<5%)，但毛利/回撤/夏普三项不达标 -> 总体不通过
    pc = report["pass_criteria"]
    assert pc["raw"]["checks"] == {
        "gross_gt_equal_gross": False,
        "max_drawdown_lt_47pct": False,
        "cost_lt_5pct_initial": True,
        "sharpe_ge_equal_sharpe": False,
    }
    assert pc["raw"]["passed"] is False
    assert pc["raw"]["failed"] == [
        "gross_gt_equal_gross", "max_drawdown_lt_47pct", "sharpe_ge_equal_sharpe"]
    assert pc["qfq_pit"]["passed"] is False
    assert pc["qfq_pit"]["failed"] == [
        "gross_gt_equal_gross", "max_drawdown_lt_47pct", "sharpe_ge_equal_sharpe"]
    assert pc["reference_20d_raw"]["passed"] is False
    assert pc["reference_20d_raw"]["failed"] == ["cost_lt_5pct_initial"]
    # 分年、阶段、毛利-成本恒等
    for rid in report["row_order"]:
        assert [y["year"] for y in report["annual"][rid]] == [2023, 2024, 2025, 2026]
        g = rows[rid]["gross_net_cost"]
        assert g["gross_profit"] - g["cost"] == pytest.approx(g["net_profit"], abs=0.01)
    assert report["market_phases"]["ma200"]["phase_days"] == {
        "up": 469, "down": 292, "undefined": 199}
