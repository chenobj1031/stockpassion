"""趋势过滤单规则测试：MA 无未来、空仓现金、过滤切换、成本、指标与通过标准。"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from stockpassion import db
from stockpassion.calendar import TradingCalendar
from stockpassion.models import DailyBar
from stockpassion.research import DEFAULT_CONFIG, MarketData
from stockpassion.research.csi300 import (
    CSI300_CONFIG,
    load_csi300_market_data,
)
from stockpassion.research.engine import run_engine
from stockpassion.research.trend_filter import (
    evaluate_trend_filter,
    load_prewarm_index,
    ma_states,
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
        codes=tuple(codes),
        coverage={c: "no_event" for c in codes},
        names={c: c for c in codes},
        bars={c: {b.trade_date: b for b in bars[c]} for c in codes},
        actions={c: () for c in codes},
        calendar=calendar,
        input_digest="test-input-digest",
        risk_status={},
        membership_eligible=membership_eligible,
    )


def _days(n: int) -> list[date]:
    start = date(2024, 1, 1)
    return [start + timedelta(days=i) for i in range(n)]


def test_ma_states_prewarm_and_no_lookahead():
    days = _days(10)
    closes = {d: Decimal("100") + Decimal(i) for i, d in enumerate(days)}
    prewarm = {
        date(2022, 1, 1) + timedelta(days=i): Decimal("90") for i in range(199)
    }
    info = ma_states(closes, prewarm, days, 200)
    assert info["prewarm_days"] == 199
    assert info["undefined_days"] == []
    # 首日：199 个预热 90 + 当日 100 => 均值 90.05，100 > 90.05 -> True
    assert info["states"][days[0]] is True
    assert info["ma_values"][days[0]] == Decimal("90.05")
    # 未来收盘改变不影响此前状态
    cut = 4
    changed = dict(closes)
    for d in days[cut + 1:]:
        changed[d] = Decimal("1")
    info2 = ma_states(changed, prewarm, days, 200)
    for d in days[:cut + 1]:
        assert info2["states"][d] == info["states"][d]
        assert info2["ma_values"][d] == info["ma_values"][d]
    # 无预热：前 199 日 undefined，状态为 False（空仓）
    long_days = _days(205)
    long_closes = {d: Decimal("100") + Decimal(i) for i, d in enumerate(long_days)}
    no_prewarm = ma_states(long_closes, None, long_days, 200)
    assert len(no_prewarm["undefined_days"]) == 199
    assert all(no_prewarm["states"][d] is False for d in long_days[:199])
    assert no_prewarm["defined"][long_days[199]] is True


def test_filter_off_is_cash_and_switches_on_off():
    days = _days(65)
    codes = ["000001.SZ", "000002.SZ"]
    bars = {
        "000001.SZ": [make_bar("000001.SZ", d, 10 + i * 0.2) for i, d in enumerate(days)],
        "000002.SZ": [make_bar("000002.SZ", d, 10 + i * 0.1) for i, d in enumerate(days)],
    }
    membership = {d: tuple(codes) for d in days}
    data = make_market(codes, bars, days, membership)
    config = DEFAULT_CONFIG.__class__(
        start=days[0], end=days[-1], lookback_days=20, rebalance_every=20,
        top_n=1, initial_cash=Decimal("100000"))
    filter_states = {d: False for d in days}
    filter_states[days[40]] = True  # 只在下一次调仓日打开
    result = run_engine(
        data, config, signal_mode="raw", membership=membership,
        market_filter=filter_states)
    assert result.rebalances[0].filter_state is False
    assert result.rebalances[0].targets == ()
    assert result.rebalances[1].filter_state is True
    assert len(result.rebalances[1].targets) == 1
    assert result.rebalances[2].filter_state is False
    assert result.rebalances[2].targets == ()
    # 空仓期间（首个信号/执行日 20/21 之后到 40/41 之前）无成交、全现金
    assert [f for f in result.trades if f.date < days[41]] == []
    assert result.daily[30].holdings_count == 0
    assert result.daily[30].cash == Decimal("100000")
    # 打开后第 41 天开盘买入；第 61 天开盘清仓回现金
    assert any(f.date == days[41] and f.side == "buy" for f in result.trades)
    assert any(f.date == days[61] and f.side == "sell" for f in result.trades)
    assert result.daily[-1].holdings_count == 0
    assert result.daily[-1].cash == result.daily[-1].nav
    # 成本与毛利口径：毛利净值 = 净净值 + 累计成本
    from stockpassion.research.breakdown import total_gross_net_cost
    g = total_gross_net_cost(result)
    assert g["gross_profit"] - g["cost"] == pytest.approx(g["net_profit"], abs=0.01)
    assert g["cost"] == pytest.approx(sum(float(f.total_cost) for f in result.trades))


def test_filter_day_alignment_uses_signal_day_only():
    days = _days(25)
    codes = ["000001.SZ"]
    bars = {codes[0]: [make_bar(codes[0], d, 10 + i * 0.2) for i, d in enumerate(days)]}
    membership = {d: tuple(codes) for d in days}
    data = make_market(codes, bars, days, membership)
    config = DEFAULT_CONFIG.__class__(
        start=days[0], end=days[-1], lookback_days=20, rebalance_every=20,
        top_n=1, initial_cash=Decimal("100000"))
    # 信号日 days[20] 为 False，执行日 days[21] 为 True：必须按信号日空仓
    states = {d: True for d in days}
    states[days[20]] = False
    result = run_engine(
        data, config, signal_mode="raw", membership=membership, market_filter=states)
    assert result.rebalances[0].signal_date == days[20]
    assert result.rebalances[0].filter_state is False
    assert result.rebalances[0].targets == ()
    assert result.trades == ()


def test_load_prewarm_fixture_real():
    if not PREWARM_FIXTURE.exists():
        pytest.skip("2022 预热 fixture 不存在")
    prewarm = load_prewarm_index(PREWARM_FIXTURE)
    assert len(prewarm) == 242
    assert min(prewarm) == date(2022, 1, 4)
    assert max(prewarm) == date(2022, 12, 30)
    assert prewarm[date(2022, 12, 30)] == Decimal("3871.63")


@pytest.mark.skipif(not RESEARCH_DB.exists(), reason="运行期研究库未生成")
def test_real_trend_filter_suite_and_pass_criteria():
    conn = sqlite3.connect(f"file:{RESEARCH_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        calendar = db.load_trading_days(conn)
        data = load_csi300_market_data(conn, calendar, CSI300_CONFIG, INDEX_FIXTURE)
    finally:
        conn.close()
    prewarm = load_prewarm_index(PREWARM_FIXTURE)
    report = evaluate_trend_filter(data, CSI300_CONFIG, prewarm)
    # 源结果（第一步）指纹不变：只新增过滤对照，不改旧规则/旧结果
    assert report["source_result_digest"] == (
        "e638b63626fc34756ea08b6604e87c09278e840e5e5a8d247a387ea4c365169b")
    f = report["filter"]
    assert f["prewarm_used"] is True
    assert f["prewarm_days"] == 242
    assert f["undefined_days"] == 0
    assert f["up_days"] == 537 and f["down_days"] == 423
    assert f["signal_days_up"] == 29 and f["signal_days_down"] == 18
    assert f["rebalance_off_days"] == 18
    rows = report["rows"]
    # 四行对照保持第一步数值
    assert rows["momentum_raw"]["metrics"]["total_return"] == pytest.approx(0.047136)
    assert rows["momentum_qfq_pit"]["metrics"]["total_return"] == pytest.approx(0.031184)
    assert rows["equal_weight_pit"]["metrics"]["total_return"] == pytest.approx(0.133645)
    assert rows["csi300_price_index"]["metrics"]["total_return"] == pytest.approx(0.026441)
    # 过滤 raw
    tr = rows["trend_raw"]
    assert tr["metrics"]["total_return"] == pytest.approx(1.144457)
    assert tr["metrics"]["max_drawdown"] == pytest.approx(0.437761)
    assert tr["metrics"]["sharpe"] == pytest.approx(0.713635)
    assert tr["gross_net_cost"]["gross_return"] == pytest.approx(1.224918)
    assert tr["gross_net_cost"]["cost_ratio_initial"] == pytest.approx(0.080461)
    assert tr["metrics"]["turnover"] == pytest.approx(56.503597)
    assert tr["extended"]["average_cash_weight"] == pytest.approx(0.404524)
    assert tr["extended"]["average_holdings_count"] == pytest.approx(2.979167)
    assert tr["extended"]["max_single_stock_weight"] == pytest.approx(0.316168)
    assert tr["n"] == {
        "daily_returns": 960, "fills": 266, "buy_fills": 133,
        "sell_fills": 133, "rebalances": 47, "filter_off_rebalances": 18,
    }
    # 过滤 qfq
    tq = rows["trend_qfq_pit"]
    assert tq["metrics"]["total_return"] == pytest.approx(1.141993)
    assert tq["gross_net_cost"]["gross_return"] == pytest.approx(1.222869)
    assert tq["metrics"]["max_drawdown"] == pytest.approx(0.438506)
    assert tq["metrics"]["sharpe"] == pytest.approx(0.710357)
    # 事前写死通过标准：3 项过、成本 8.0461% > 5% 不过 -> 总体不通过
    pc = report["pass_criteria"]
    assert pc["raw"]["checks"] == {
        "gross_gt_equal_gross": True,
        "max_drawdown_lt_47pct": True,
        "cost_lt_5pct_initial": False,
        "sharpe_ge_equal_sharpe": True,
    }
    assert pc["raw"]["passed"] is False
    assert pc["raw"]["failed"] == ["cost_lt_5pct_initial"]
    assert pc["qfq_pit"]["passed"] is False
    assert pc["qfq_pit"]["failed"] == ["cost_lt_5pct_initial"]
    assert pc["passed"] is False
    # 分年 4 年、阶段两张定义齐全、毛利-成本=净利
    for rid in report["row_order"]:
        assert [y["year"] for y in report["annual"][rid]] == [2023, 2024, 2025, 2026]
        g = rows[rid]["gross_net_cost"]
        assert g["gross_profit"] - g["cost"] == pytest.approx(g["net_profit"], abs=0.01)
    assert report["market_phases"]["ma200"]["phase_days"] == {
        "up": 469, "down": 292, "undefined": 199}
    assert report["market_phases"]["ret60"]["phase_days"] == {
        "up": 392, "down": 508, "undefined": 60}
