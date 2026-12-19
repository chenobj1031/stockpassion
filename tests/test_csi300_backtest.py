"""CSI300 第一步三张表回归测试：PIT 成分、等权再平衡、相对指标、真实数据验收。"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from stockpassion import db
from stockpassion.calendar import TradingCalendar
from stockpassion.models import (
    ACTION_CASH_DIVIDEND,
    CorporateAction,
    DailyBar,
)
from stockpassion.research import DEFAULT_CONFIG, MarketData
from stockpassion.research.csi300 import (
    CSI300_CONFIG,
    check_no_lookahead,
    load_csi300_market_data,
    run_csi300_backtest,
)
from stockpassion.research.engine import (
    run_engine,
    run_equal_weight_rebalance,
    select_targets,
)

ROOT = Path(__file__).resolve().parents[1]
INDEX_FIXTURE = ROOT / "tests" / "fixtures" / "index_ths_000300_000905_2023_2026.json"
RESEARCH_DB = ROOT / "data" / "research_v1.db"


def make_bar(code: str, day: date, open_: float, close: float | None = None) -> DailyBar:
    open_val = float(open_)
    close_val = float(close) if close is not None else open_val
    bar = DailyBar(
        code=code, trade_date=day, open=open_val,
        high=max(open_val, close_val), low=min(open_val, close_val),
        close=close_val, volume=100_000, amount=None, turnover_rate=None,
        adjust="raw", source="test",
    )
    bar.validate()
    return bar


def make_market(codes, bars, *, days, membership=None, membership_eligible=None,
                actions=None, coverage=None) -> MarketData:
    calendar = TradingCalendar.from_dates(days, source="test")
    return MarketData(
        codes=tuple(codes),
        coverage=coverage or {c: "no_event" for c in codes},
        names={c: c for c in codes},
        bars={c: {b.trade_date: b for b in bars.get(c, [])} for c in codes},
        actions={c: tuple((actions or {}).get(c, [])) for c in codes},
        calendar=calendar,
        input_digest="test-input-digest",
        risk_status={},
        membership=membership or {},
        membership_eligible=membership_eligible or {},
    )


def _days(n: int) -> list[date]:
    start = date(2024, 1, 1)
    return [start + timedelta(days=i) for i in range(n)]


def test_select_targets_respects_pit_membership():
    days = _days(25)
    # C 动量最高但不在信号日成分内，不得入选
    bars = {
        "000001.SZ": [make_bar("000001.SZ", d, 10 + i * 0.1) for i, d in enumerate(days)],
        "000002.SZ": [make_bar("000002.SZ", d, 10 + i * 0.05) for i, d in enumerate(days)],
        "000003.SZ": [make_bar("000003.SZ", d, 10 + i * 0.5) for i, d in enumerate(days)],
    }
    data = make_market(
        sorted(bars), bars, days=days,
        membership_eligible={days[20]: ("000001.SZ", "000002.SZ")})
    config = DEFAULT_CONFIG.__class__(
        start=days[0], end=days[-1], lookback_days=20, top_n=5,
        rebalance_every=20, initial_cash=Decimal("100000"))
    targets, returns = select_targets(
        data, tuple(days), 20, config, signal_mode="raw",
        universe=set(data.membership_eligible[days[20]]))
    assert "000003.SZ" not in targets
    assert set(targets) == {"000001.SZ", "000002.SZ"}
    # 无成分过滤时 C 会入选
    all_targets, _ = select_targets(data, tuple(days), 20, config, signal_mode="raw")
    assert "000003.SZ" in all_targets
    assert dict(returns)["000002.SZ"] > 0


def test_run_engine_uses_membership_and_no_lookahead():
    days = _days(45)
    bars = {
        code: [make_bar(code, d, 10 + (i * (idx + 1)) * 0.1) for i, d in enumerate(days)]
        for idx, code in enumerate(("000001.SZ", "000002.SZ", "000003.SZ"))
    }
    membership = {
        days[20]: ("000001.SZ", "000002.SZ"),
        days[40]: ("000002.SZ", "000003.SZ"),
    }
    data = make_market(
        sorted(bars), bars, days=days, membership_eligible=membership)
    config = DEFAULT_CONFIG.__class__(
        start=days[0], end=days[-1], lookback_days=20, top_n=5,
        rebalance_every=20, initial_cash=Decimal("100000"))
    result = run_engine(data, config, signal_mode="raw")
    assert set(result.rebalances[0].targets) == {"000001.SZ", "000002.SZ"}
    assert result.rebalances[0].targets == ("000002.SZ", "000001.SZ")
    assert set(result.rebalances[1].targets) == {"000002.SZ", "000003.SZ"}
    assert result.rebalances[1].targets == ("000003.SZ", "000002.SZ")
    # 截断未来数据后，信号日 20 的目标不变
    trunc = make_market(
        sorted(bars), {c: [b for b in bs if b.trade_date <= days[20]] for c, bs in bars.items()},
        days=days[:21], membership_eligible=membership)
    trunc_config = config.__class__(
        start=days[0], end=days[20], lookback_days=20, top_n=5,
        rebalance_every=20, initial_cash=Decimal("100000"))
    targets, returns = select_targets(
        trunc, tuple(days[:21]), 20, trunc_config, signal_mode="raw",
        universe=set(membership[days[20]]))
    full_targets, full_returns = select_targets(
        data, tuple(days), 20, config, signal_mode="raw",
        universe=set(membership[days[20]]))
    assert targets == full_targets and returns == full_returns


def test_equal_weight_rebalance_trims_and_uses_pit_membership():
    days = _days(45)
    # A 先涨后跌，B 平稳，C 在后段加入
    bars = {
        "000001.SZ": [make_bar("000001.SZ", d, 10.0 if i <= 20 else 18.0) for i, d in enumerate(days)],
        "000002.SZ": [make_bar("000002.SZ", d, 10.0) for i, d in enumerate(days)],
        "000003.SZ": [make_bar("000003.SZ", d, 10.0) for i, d in enumerate(days)],
    }
    membership = {
        days[0]: ("000001.SZ", "000002.SZ"),
        days[20]: ("000001.SZ", "000002.SZ"),
        days[40]: ("000002.SZ", "000003.SZ"),
    }
    data = make_market(
        sorted(bars), bars, days=days, membership_eligible=membership)
    config = DEFAULT_CONFIG.__class__(
        start=days[0], end=days[-1], rebalance_every=20, initial_cash=Decimal("100000"))
    result = run_equal_weight_rebalance(data, config)
    assert len(result.rebalances) == 3
    assert result.rebalances[0].targets == ("000001.SZ", "000002.SZ")
    assert result.rebalances[2].targets == ("000002.SZ", "000003.SZ")
    # 第二次调仓（days[21] 开盘）应减仓 A、加仓 B，而不是买入持有
    day2 = days[21]
    fills_day2 = [f for f in result.trades if f.date == day2]
    assert any(f.code == "000001.SZ" and f.side == "sell" for f in fills_day2)
    assert any(f.code == "000002.SZ" and f.side == "buy" for f in fills_day2)
    # 第三次调仓清仓 A（已不在成分），买入 C
    day3 = days[41]
    fills_day3 = [f for f in result.trades if f.date == day3]
    assert any(f.code == "000001.SZ" and f.side == "sell" for f in fills_day3)
    assert any(f.code == "000003.SZ" and f.side == "buy" for f in fills_day3)
    # 所有成交数量都满足整手规则（非科创板 100 股整数倍）
    for fill in result.trades:
        assert fill.quantity % 100 == 0


def test_qfq_pit_signal_ignores_future_ex_date():
    days = _days(25)
    bars = {
        "000001.SZ": [make_bar("000001.SZ", d, 10.0 if i < 20 else 9.0) for i, d in enumerate(days)],
        "000002.SZ": [make_bar("000002.SZ", d, 10.0 + i * 0.05) for i, d in enumerate(days)],
    }
    action_future = CorporateAction(
        code="000001.SZ", ex_date=days[22], action_type=ACTION_CASH_DIVIDEND,
        cash_dividend_per_share_ex_rights=1.0,
        cash_dividend_per_share_entitlement=1.0,
        announcement_id="FUTURE", announcement_source="test")
    data_without = make_market(
        ["000001.SZ", "000002.SZ"], bars, days=days, actions={})
    data_with = make_market(
        ["000001.SZ", "000002.SZ"], bars, days=days,
        actions={"000001.SZ": [action_future]})
    config = DEFAULT_CONFIG.__class__(
        start=days[0], end=days[-1], lookback_days=20, top_n=1,
        rebalance_every=100, initial_cash=Decimal("100000"))
    from stockpassion.research.engine import build_qfq_factors
    t1, r1 = select_targets(
        data_without, tuple(days), 20, config, signal_mode="qfq_pit",
        factors_by_code=build_qfq_factors(data_without))
    t2, r2 = select_targets(
        data_with, tuple(days), 20, config, signal_mode="qfq_pit",
        factors_by_code=build_qfq_factors(data_with))
    assert t1 == t2 and r1 == r2


def test_csi300_config_costs_and_constraints_frozen():
    cfg = CSI300_CONFIG
    assert cfg.lookback_days == 20
    assert cfg.rebalance_every == 20
    assert cfg.top_n == 5
    assert cfg.lot_size == 100
    assert cfg.commission_rate == Decimal("0.0003")
    assert cfg.min_commission == Decimal("5.00")
    assert cfg.transfer_fee_rate == Decimal("0.00001")
    assert cfg.stamp_duty_rate(date(2023, 8, 27)) == Decimal("0.001")
    assert cfg.stamp_duty_rate(date(2023, 8, 28)) == Decimal("0.0005")
    assert cfg.slippage_rate == Decimal("0.0005")
    assert cfg.start == date(2023, 1, 3) and cfg.end == date(2026, 12, 18)


@pytest.mark.skipif(not RESEARCH_DB.exists(), reason="运行期研究库未生成")
def test_real_csi300_loader_and_suite_acceptance():
    conn = sqlite3.connect(f"file:{RESEARCH_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        calendar = db.load_trading_days(conn)
        data = load_csi300_market_data(conn, calendar, CSI300_CONFIG, INDEX_FIXTURE)
    finally:
        conn.close()
    assert len(data.codes) == 410
    assert data.metadata["total_codes"] == 415
    assert data.metadata["membership_days"] == 960
    assert data.metadata["membership_per_day_min"] == 300
    assert data.metadata["membership_per_day_max"] == 300
    assert data.metadata["membership_union"] == 415
    assert data.metadata["eligible_membership_per_day_min"] >= 295
    assert data.metadata["eligible_membership_per_day_max"] <= 300
    assert {x["code"] for x in data.metadata["excluded_codes"]} == {
        "600027.SH", "601916.SH", "600837.SH", "601059.SH", "601989.SH"}
    assert data.metadata["missing_member_days_before_first_bar"] == 0
    assert data.metadata["missing_member_days_after_last_bar"] == 0
    assert len(data.index_closes) == 960

    payload = run_csi300_backtest(data, CSI300_CONFIG)
    assert payload["checks"]["all_passed"] is True
    assert payload["checks"]["daily_n_960"] is True
    assert payload["checks"]["sell_n_ge_30"] is True
    assert payload["index_benchmark"]["includes_dividends"] is False
    for key in ("csi300_price_index", "equal_weight_pit", "momentum_raw", "momentum_qfq_pit"):
        row = payload["rows"][key]
        assert row["n"]["daily_returns"] == 960
        for field in ("total_return", "annualized_return", "max_drawdown", "sharpe",
                      "turnover", "total_cost"):
            assert field in row["metrics"]
        for field in ("excess_return", "relative_drawdown", "excess_sharpe"):
            assert field in row["relative_to_csi300"]
        assert len(row["yearly"]) == 4
    assert payload["rows"]["csi300_price_index"]["metrics"]["total_return"] == pytest.approx(
        3990.7 / 3887.9 - 1, abs=1e-6)
    assert payload["lookahead_checks"]["all_passed"] is True
    # 同一输入两次结果指纹一致
    payload2 = run_csi300_backtest(data, CSI300_CONFIG)
    assert payload["result_digest"] == payload2["result_digest"]
