"""CSI300 第一步结果拆解回归测试：分年、滚动、阶段无未来、毛利成本、beta/捕获。"""

from __future__ import annotations

import math
import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from stockpassion import db
from stockpassion.research import DEFAULT_CONFIG
from stockpassion.research.breakdown import (
    annual_breakdown,
    beta_corr_capture,
    build_breakdown,
    classify_ma200,
    classify_ret60,
    gross_nav_series,
    rolling_stats,
    total_gross_net_cost,
)
from stockpassion.research.csi300 import (
    CSI300_CONFIG,
    load_csi300_market_data,
    run_csi300_backtest,
)
from stockpassion.research.engine import BacktestResult
from stockpassion.research.portfolio import DailySnapshot

ROOT = Path(__file__).resolve().parents[1]
RESEARCH_DB = ROOT / "data" / "research_v1.db"
INDEX_FIXTURE = ROOT / "tests" / "fixtures" / "index_ths_000300_000905_2023_2026.json"


def _make_result(days, navs, fills=(), initial=Decimal("100"), start=None, end=None):
    config = DEFAULT_CONFIG.__class__(
        start=start or days[0], end=end or days[-1], initial_cash=initial)
    daily = tuple(
        DailySnapshot(day, Decimal("0"), nav, nav, 0) for day, nav in zip(days, navs)
    )
    return BacktestResult(
        config=config, codes=("000001.SZ",), coverage={"000001.SZ": "no_event"},
        trading_days=tuple(days), trades=tuple(fills), daily=daily,
        corporate_actions=(), rejected=(), rebalances=(), open_positions=(),
        no_limit_days=(), input_digest="test",
    )


def _fill(day, total_cost, gross_amount=100, side="buy", code="000001.SZ",
          shares_after=100):
    return SimpleNamespace(
        date=day, total_cost=Decimal(str(total_cost)),
        gross_amount=Decimal(str(gross_amount)), side=side, code=code,
        shares_after=shares_after,
    )


def test_annual_boundary_and_chain_equals_total_return():
    days = [date(2023, 12, 29), date(2024, 1, 2)]
    result = _make_result(days, [Decimal("110"), Decimal("120")], initial=Decimal("100"))
    years = annual_breakdown(result)
    assert [item["year"] for item in years] == [2023, 2024]
    assert years[0]["net_return"] == pytest.approx(0.10)
    assert years[1]["net_return"] == pytest.approx(120 / 110 - 1)
    chain = (1 + years[0]["net_return"]) * (1 + years[1]["net_return"]) - 1
    assert chain == pytest.approx(120 / 100 - 1)


def test_gross_profit_minus_cost_equals_net_profit():
    days = [date(2024, 1, 2), date(2024, 1, 3)]
    fills = [_fill(date(2024, 1, 3), total_cost=1, gross_amount=50, side="sell")]
    result = _make_result(days, [Decimal("110"), Decimal("120")], fills=fills)
    total = total_gross_net_cost(result)
    assert total["gross_profit"] - total["cost"] == pytest.approx(total["net_profit"])
    assert total["gross_profit_minus_cost"] == pytest.approx(total["net_profit"])
    assert total["gross_return"] - total["net_return"] == pytest.approx(
        total["cost_ratio_initial"])
    years = annual_breakdown(result)
    y2024 = years[0]
    assert y2024["gross_profit"] - y2024["cost"] == pytest.approx(y2024["net_profit"])
    assert y2024["gross_return"] - y2024["net_return"] == pytest.approx(0.01)
    # 成本漏计：把成本加回去掉后，毛利应等于净利，恒等式被破坏
    assert gross_nav_series(result)[-1] == Decimal("121.00")


def test_rolling_window_count_and_bounds():
    start = date(2023, 1, 1)
    days = [start + timedelta(days=i) for i in range(260)]
    navs = [Decimal("100") + Decimal(i) for i in range(260)]
    result = _make_result(days, navs)
    rolling = rolling_stats(result, window=252)
    assert rolling["n_windows"] == 260 - 252
    assert rolling["n_windows"] == 8
    assert rolling["first_window"] == [days[0].isoformat(), days[252].isoformat()]
    assert rolling["last_window"] == [days[7].isoformat(), days[259].isoformat()]
    assert rolling["stats"]["n"] == 8


def test_phase_definitions_no_lookahead_and_boundaries():
    n = 260
    closes = [Decimal("100") + Decimal(i) for i in range(n)]
    phases_a = classify_ma200(closes)
    phases_b = classify_ret60(closes)
    assert phases_a[:199] == ["undefined"] * 199
    assert phases_a[199] in ("up", "down")
    assert phases_b[:60] == ["undefined"] * 60
    assert phases_b[60] in ("up", "down")
    # 未来价格改变不影响此前任何一天的阶段
    cut = 230
    changed = list(closes)
    for i in range(cut + 1, n):
        changed[i] = Decimal("9999")
    assert classify_ma200(changed)[:cut + 1] == phases_a[:cut + 1]
    assert classify_ret60(changed)[:cut + 1] == phases_b[:cut + 1]
    # 平坦序列下更严格：cut 日为 down，把 cut 之后的未来价改成 9999 后 cut 日必须仍为 down
    flat_closes = [Decimal("100")] * n
    flat_changed = list(flat_closes)
    for i in range(cut + 1, n):
        flat_changed[i] = Decimal("9999")
    assert classify_ma200(flat_closes)[cut] == "down"
    assert classify_ma200(flat_changed)[cut] == "down"
    # 60 日收益恰为 0 -> flat（震荡）；200 日均线相等按规则归 down
    flat = [Decimal("100")] * 61
    assert classify_ret60(flat)[60] == "flat"
    assert classify_ma200([Decimal("100")] * 200)[199] == "down"


def test_beta_and_capture_formula():
    bench = [0.01, -0.02, 0.03, -0.04, 0.02, -0.01]
    row = [2 * x for x in bench]
    stats = beta_corr_capture(row, bench)
    assert stats["beta"] == pytest.approx(2.0)
    assert stats["correlation"] == pytest.approx(1.0)
    assert stats["upside_capture"] == pytest.approx(2.0)
    assert stats["downside_capture"] == pytest.approx(2.0)
    # 常数基准方差为 0 -> beta/corr 查不到，不硬算
    none_stats = beta_corr_capture([0.01, 0.02], [0.0, 0.0])
    assert none_stats["beta"] is None and none_stats["correlation"] is None


@pytest.mark.skipif(not RESEARCH_DB.exists(), reason="运行期研究库未生成")
def test_real_breakdown_integration_and_identities():
    conn = sqlite3.connect(f"file:{RESEARCH_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        calendar = db.load_trading_days(conn)
        data = load_csi300_market_data(conn, calendar, CSI300_CONFIG, INDEX_FIXTURE)
    finally:
        conn.close()
    payload = run_csi300_backtest(data, CSI300_CONFIG)
    # 拆解不改第一步规则：源结果指纹保持第一步的 e638b636…
    assert payload["result_digest"] == (
        "e638b63626fc34756ea08b6604e87c09278e840e5e5a8d247a387ea4c365169b")
    breakdown = build_breakdown(payload)
    assert breakdown["source_result_digest"] == payload["result_digest"]
    assert breakdown["n_trading_days"] == 960
    assert breakdown["rolling_12m"]["n_windows"] == 708
    for row_id in breakdown["rows"]:
        annual = breakdown["annual"][row_id]
        assert [item["year"] for item in annual] == [2023, 2024, 2025, 2026]
        chain_net = math.prod(1 + item["net_return"] for item in annual) - 1
        chain_gross = math.prod(1 + item["gross_return"] for item in annual) - 1
        g = breakdown["gross_net_cost"][row_id]
        assert chain_net == pytest.approx(g["net_return"], abs=2e-6)
        assert chain_gross == pytest.approx(g["gross_return"], abs=2e-6)
        assert g["gross_profit"] - g["cost"] == pytest.approx(g["net_profit"], abs=0.01)
        assert g["gross_return"] - g["net_return"] == pytest.approx(
            g["cost_ratio_initial"], abs=2e-6)
        for item in annual:
            assert item["gross_profit"] - item["cost"] == pytest.approx(
                item["net_profit"], abs=0.01)
        roll = breakdown["rolling_12m"]["rows"][row_id]
        assert roll["n_windows"] == 708
        assert roll["absolute"]["n"] == 708
        assert roll["excess_vs_index"]["n"] == 708
        assert roll["excess_vs_equal"]["n"] == 708
        ext = breakdown["extended_metrics"][row_id]
        assert ext["annualized_volatility"] is not None
        assert ext["average_cash_weight"] is not None
    # 阶段天数合计 960，且边界天数正确
    for def_name in ("ma200", "ret60"):
        info = breakdown["market_phases"][def_name]
        assert sum(info["phase_days"].values()) == 960
        for phase, pdata in info["phases"].items():
            assert pdata["n_days"] > 0
            assert all(row["n_days"] == pdata["n_days"]
                       for row in pdata["rows"].values())
    assert breakdown["market_phases"]["ma200"]["phase_days"]["undefined"] == 199
    assert breakdown["market_phases"]["ret60"]["phase_days"]["undefined"] == 60
    # 自身对自身 beta/相关/捕获 = 1
    idx_ext = breakdown["extended_metrics"]["csi300_price_index"]["beta_vs_index"]
    assert idx_ext == {"beta": 1.0, "correlation": 1.0,
                       "upside_capture": 1.0, "downside_capture": 1.0}
    ew_ext = breakdown["extended_metrics"]["equal_weight_pit"]["beta_vs_equal"]
    assert ew_ext == {"beta": 1.0, "correlation": 1.0,
                      "upside_capture": 1.0, "downside_capture": 1.0}
    # 动量成本与第一步报告一致
    assert breakdown["gross_net_cost"]["momentum_raw"]["cost"] == pytest.approx(9146036.28)
    assert breakdown["extended_metrics"]["momentum_raw"]["holding"]["avg_holding_days"] > 0
    assert breakdown["extended_metrics"]["equal_weight_pit"]["max_single_stock_weight"] < 0.05
