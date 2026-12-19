"""50 只研究/回测底座回归测试（合成算例 + 003011 真实样本）。

覆盖：无未来函数、股票池上市/退市、T+1、涨跌停、成本、整手、现金约束、
可复现（同输入两次同指纹）、qfq 不参与回测、指标/分年口径、样本量 N<30 提示。
"""

from __future__ import annotations

import math
import statistics
from datetime import date, timedelta
from decimal import Decimal

import pytest

from stockpassion import db
from stockpassion.adjust import actions_from_records, compute_qfq
from stockpassion.calendar import TradingCalendar
from stockpassion.models import (
    ACTION_CASH_DIVIDEND,
    ACTION_RIGHTS_ISSUE,
    ACTION_TRANSFER_SHARE,
    ADJUST_FORWARD,
    AdjustedBar,
    CorporateAction,
    CoverageEntry,
    DailyBar,
)
from stockpassion.research import (
    BacktestConfig,
    BacktestResult,
    DailySnapshot,
    Fill,
    MarketData,
    Portfolio,
    build_report,
    compute_metrics,
    compute_sample_sizes,
    compute_sample_warnings,
    compute_yearly,
    load_market_data,
    load_universe,
    run_engine,
)
from stockpassion.research.portfolio import round_money
from stockpassion.sources import ths

DAYS12 = [date(2024, 1, 1) + timedelta(days=i) for i in range(12)]


def make_bar(code: str, day: date, open_: float | str, close: float | str | None = None,
             volume: int = 100_000) -> DailyBar:
    open_val = float(open_)
    close_val = float(close) if close is not None else open_val
    bar = DailyBar(
        code=code, trade_date=day, open=open_val,
        high=max(open_val, close_val), low=min(open_val, close_val),
        close=close_val, volume=volume, amount=None, turnover_rate=None,
        adjust="raw", source="test",
    )
    bar.validate()
    return bar


def make_market(
    codes: list[str],
    bars: dict[str, list[DailyBar]],
    *,
    actions: dict[str, list[CorporateAction]] | None = None,
    days: list[date] | None = None,
    coverage: dict[str, str] | None = None,
    names: dict[str, str] | None = None,
) -> MarketData:
    if days is None:
        all_days = sorted({bar.trade_date for code_bars in bars.values() for bar in code_bars})
        days = all_days
    calendar = TradingCalendar.from_dates(days, source="test")
    bars_by_code = {
        code: {bar.trade_date: bar for bar in bars.get(code, [])}
        for code in codes
    }
    actions_by_code = {
        code: tuple(actions.get(code, [])) if actions else ()
        for code in codes
    }
    return MarketData(
        codes=tuple(codes),
        coverage=coverage or {code: "no_event" for code in codes},
        names=names or {},
        bars=bars_by_code,
        actions=actions_by_code,
        calendar=calendar,
        input_digest="test-input-digest",
    )


def cash_action(code: str, day: date, cash: float, action_id: str = "A1") -> CorporateAction:
    return CorporateAction(
        code=code, ex_date=day, action_type=ACTION_CASH_DIVIDEND,
        cash_dividend_per_share=cash, announcement_id=action_id,
        announcement_source="test",
    )


def transfer_action(code: str, day: date, ratio: float, action_id: str = "T1") -> CorporateAction:
    return CorporateAction(
        code=code, ex_date=day, action_type=ACTION_TRANSFER_SHARE,
        share_ratio=ratio, announcement_id=action_id, announcement_source="test",
    )


# ---------- 股票池：上市前不出现、退市/停牌按规则处理 ----------

def test_universe_listing_and_delisting():
    code_a, code_b, code_c = "000001.SZ", "000002.SZ", "000003.SZ"
    bars = {code_a: [], code_b: [], code_c: []}
    # A：第 3 个交易日（DAYS12[2]）才上市，之后每日涨 0.5
    for i in range(2, 12):
        price = 10.0 + 0.5 * (i - 2)
        bars[code_a].append(make_bar(code_a, DAYS12[i], price))
    # B：前 6 个交易日有数据（强势上涨），之后停牌/退市无日线
    for i, price in enumerate([10.0, 10.5, 11.0, 11.5, 13.0, 14.0]):
        bars[code_b].append(make_bar(code_b, DAYS12[i], price))
    # C：全程横盘
    for i in range(12):
        bars[code_c].append(make_bar(code_c, DAYS12[i], 10.0))

    data = make_market([code_a, code_b, code_c], bars, days=DAYS12)
    config = BacktestConfig(
        start=DAYS12[0], end=DAYS12[-1], initial_cash=Decimal("100000"),
        lookback_days=2, rebalance_every=2, top_n=1,
    )
    result = run_engine(data, config)

    # 上市前（DAYS12[2] 之前）A 不出现于任何成交或目标
    assert all(fill.date >= DAYS12[2] for fill in result.trades if fill.code == code_a)
    for record in result.rebalances:
        if code_a in record.targets:
            # 需要回看日 >= 上市日
            idx = DAYS12.index(record.signal_date)
            assert DAYS12[idx - config.lookback_days] >= DAYS12[2]
    # 首次信号（回看日 DAYS12[0]）A 尚未上市，不在目标里
    assert code_a not in result.rebalances[0].targets
    assert result.rebalances[0].targets == (code_b,)

    # B 退市/停牌后没有成交；持仓按最后已知收盘价 14.00 估值
    assert all(fill.date <= DAYS12[5] for fill in result.trades if fill.code == code_b)
    assert any(r.code == code_b and r.reason == "suspension" for r in result.rejected)
    b_positions = [p for p in result.open_positions if p.code == code_b]
    assert len(b_positions) == 1
    assert b_positions[0].shares > 0
    assert b_positions[0].last_price == Decimal("14.0")
    assert b_positions[0].market_value == Decimal(b_positions[0].shares) * Decimal("14.0")
    # 退市后目标名单不再包含 B
    for record in result.rebalances[2:]:
        assert code_b not in record.targets


# ---------- T+1 ----------

def test_t_plus_one_blocks_same_day_sell():
    config = BacktestConfig(initial_cash=Decimal("100000"))
    portfolio = Portfolio(config)
    day1, day2 = DAYS12[0], DAYS12[1]
    bar1 = make_bar("600000.SH", day1, 10.00)
    bar2 = make_bar("600000.SH", day2, 10.00)

    portfolio.begin_day()
    buy_fill = portfolio.buy("600000.SH", 1000, day1, bar1, Decimal("10.00"))
    assert buy_fill is not None
    # 当日卖出必须被 T+1 拒绝
    sell_same_day = portfolio.sell("600000.SH", 1000, day1, bar1, Decimal("10.00"))
    assert sell_same_day is None
    assert any(r.reason == "t_plus_one" and r.date == day1 for r in portfolio.rejected)
    assert portfolio.positions["600000.SH"].shares == 1000

    # 下一交易日解锁后可卖
    portfolio.begin_day()
    sell_next_day = portfolio.sell("600000.SH", 1000, day2, bar2, Decimal("10.00"))
    assert sell_next_day is not None
    assert sell_next_day.quantity == 1000
    assert "600000.SH" not in portfolio.positions


# ---------- 涨跌停 ----------

def test_limit_up_no_buy_and_limit_down_no_sell():
    config = BacktestConfig(initial_cash=Decimal("100000"))
    day1, day2 = DAYS12[0], DAYS12[1]

    # 主板 10%：前收 10.00，涨停 11.00，跌停 9.00
    p = Portfolio(config)
    p.begin_day()
    limit_up_bar = make_bar("600000.SH", day1, 11.00)
    assert p.buy("600000.SH", 100, day1, limit_up_bar, Decimal("10.00")) is None
    assert any(r.reason == "limit_up" for r in p.rejected)
    assert "600000.SH" not in p.positions

    # 未到涨停价可买；次日跌停开盘不能卖
    normal_bar = make_bar("600000.SH", day1, 10.99)
    assert p.buy("600000.SH", 100, day1, normal_bar, Decimal("10.00")) is not None
    p.begin_day()
    limit_down_bar = make_bar("600000.SH", day2, 9.00)
    assert p.sell("600000.SH", 100, day2, limit_down_bar, Decimal("10.00")) is None
    assert any(r.reason == "limit_down" for r in p.rejected)
    assert p.positions["600000.SH"].shares == 100

    # 创业板 20%：前收 10.00，涨停 12.00；11.00 不是涨停可买，12.00 不可买
    p2 = Portfolio(config)
    p2.begin_day()
    assert p2.buy("300001.SZ", 100, day1, make_bar("300001.SZ", day1, 11.00),
                  Decimal("10.00")) is not None
    p2.begin_day()
    assert p2.buy("300001.SZ", 100, day2, make_bar("300001.SZ", day2, 12.00),
                  Decimal("10.00")) is None
    assert any(r.reason == "limit_up" and r.code == "300001.SZ" for r in p2.rejected)

    # ST 主板 5%：名称含 ST 时涨停 10.50
    p3 = Portfolio(config, names={"600337.SH": "ST美克"})
    p3.begin_day()
    assert p3.buy("600337.SH", 100, day1, make_bar("600337.SH", day1, 10.50),
                  Decimal("10.00")) is None
    assert any(r.reason == "limit_up" and r.code == "600337.SH" for r in p3.rejected)

    # 302 开头（中航成飞，实测 2023 年连续 20% 涨跌）按 20% 处理：11.00 可买，12.00 不可买
    p4 = Portfolio(config)
    p4.begin_day()
    assert p4.buy("302132.SZ", 100, day1, make_bar("302132.SZ", day1, 11.00),
                  Decimal("10.00")) is not None
    p4.begin_day()
    assert p4.buy("302132.SZ", 100, day2, make_bar("302132.SZ", day2, 12.00),
                  Decimal("10.00")) is None
    assert any(r.reason == "limit_up" and r.code == "302132.SZ" for r in p4.rejected)


# ---------- 整手与现金约束 ----------

def test_board_lot_and_cash_constraint():
    config = BacktestConfig(initial_cash=Decimal("100000"))
    day1, day2 = DAYS12[0], DAYS12[1]
    bar = make_bar("600000.SH", day1, 10.00)

    p = Portfolio(config)
    p.begin_day()
    # 非 100 股整数倍直接拒绝
    assert p.buy("600000.SH", 150, day1, bar, Decimal("10.00")) is None
    assert any(r.reason == "not_board_lot" for r in p.rejected)

    # 预算不足 1 手：拒绝且现金不变
    p2 = Portfolio(BacktestConfig(initial_cash=Decimal("1000")))
    p2.begin_day()
    assert p2.buy_max("600000.SH", Decimal("2000"), day1, bar, Decimal("10.00")) is None
    assert any(r.reason == "insufficient_cash" for r in p2.rejected)
    assert p2.cash == Decimal("1000")
    assert not p2.positions

    # 预算 2000：只能买 100 股（100 股成本 1006.01 <= 2000，200 股不够）
    p3 = Portfolio(BacktestConfig(initial_cash=Decimal("100000")))
    p3.begin_day()
    fill = p3.buy_max("600000.SH", Decimal("2000"), day1, bar, Decimal("10.00"))
    assert fill is not None
    assert fill.quantity == 100
    assert fill.quantity % 100 == 0
    assert fill.total_cost == Decimal("6.01")  # 费用 5.01 + 滑点 1.00
    assert fill.cash_flow == Decimal("-1006.01")
    assert p3.cash == Decimal("100000") - Decimal("1006.01")

    # 显式买入超过现金：拒绝
    p4 = Portfolio(BacktestConfig(initial_cash=Decimal("5000")))
    p4.begin_day()
    assert p4.buy("600000.SH", 1000, day1, bar, Decimal("10.00")) is None
    assert any(r.reason == "insufficient_cash" for r in p4.rejected)
    assert p4.cash == Decimal("5000")

    # 送转产生零股：卖出仍必须 100 股整手，零股只能留账
    p5 = Portfolio(BacktestConfig(initial_cash=Decimal("100000")))
    p5.begin_day()
    assert p5.buy("600000.SH", 100, day1, bar, Decimal("10.00")) is not None
    p5.apply_actions("600000.SH", day2, [transfer_action("600000.SH", day2, 0.3)])
    assert p5.positions["600000.SH"].shares == 130
    p5.begin_day()
    assert p5.sell("600000.SH", 130, day2, bar, Decimal("10.00")) is None
    assert any(r.reason == "not_board_lot" for r in p5.rejected)
    sold = p5.sell("600000.SH", 100, day2, bar, Decimal("10.00"))
    assert sold is not None and sold.quantity == 100
    assert p5.positions["600000.SH"].shares == 30
    p5.begin_day()
    assert p5.sell("600000.SH", 30, day2, bar, Decimal("10.00")) is None


# ---------- 成本逐项核对 ----------

def test_costs_exact_buy_sell_and_stamp_change():
    config = BacktestConfig(initial_cash=Decimal("200000"))
    day = date(2023, 8, 25)  # 印花税调整（2023-08-28）前：卖出 0.1%
    bar = make_bar("600000.SH", day, 100.00)
    p = Portfolio(config)
    p.begin_day()
    buy_fill = p.buy("600000.SH", 1000, day, bar, Decimal("100.00"))
    assert buy_fill is not None
    # 买入：滑点 5bp -> 100.05；佣金 100050*0.03%=30.015 -> 30.02；过户费 1.0005 -> 1.00
    assert buy_fill.open_price == Decimal("100.00")
    assert buy_fill.price == Decimal("100.05")
    assert buy_fill.gross_amount == Decimal("100050.00")
    assert buy_fill.commission == Decimal("30.02")
    assert buy_fill.transfer_fee == Decimal("1.00")
    assert buy_fill.stamp_duty == Decimal("0.00")
    assert buy_fill.slippage_cost == Decimal("50.00")
    assert buy_fill.total_fees == Decimal("31.02")
    assert buy_fill.total_cost == Decimal("81.02")  # 费用 31.02 + 滑点 50.00
    assert buy_fill.cash_flow == Decimal("-100081.02")  # 成交额 100050 + 费用 31.02
    assert p.cash == Decimal("200000") - Decimal("100081.02")

    sell_day = date(2023, 8, 25)
    p.begin_day()
    sell_fill = p.sell("600000.SH", 1000, sell_day, make_bar("600000.SH", sell_day, 100.00),
                       Decimal("100.00"))
    assert sell_fill is not None
    # 卖出：滑点 5bp -> 99.95；佣金 99950*0.03%=29.985 -> 29.99；
    # 印花税 99950*0.1%=99.95；过户费 0.9995 -> 1.00
    assert sell_fill.price == Decimal("99.95")
    assert sell_fill.gross_amount == Decimal("99950.00")
    assert sell_fill.commission == Decimal("29.99")
    assert sell_fill.stamp_duty == Decimal("99.95")
    assert sell_fill.transfer_fee == Decimal("1.00")
    assert sell_fill.total_fees == Decimal("130.94")
    assert sell_fill.cash_flow == Decimal("99819.06")
    assert sell_fill.slippage_cost == Decimal("50.00")
    assert sell_fill.realized_pnl == Decimal("99819.06") - Decimal("100081.02")

    # 2023-08-28 起印花税 0.05%
    after_day = date(2023, 8, 28)
    p.begin_day()
    assert p.buy("600000.SH", 1000, after_day, make_bar("600000.SH", after_day, 100.00),
                 Decimal("100.00")) is not None
    next_day = date(2023, 8, 29)
    p.begin_day()
    sell_after = p.sell("600000.SH", 1000, next_day,
                        make_bar("600000.SH", next_day, 100.00), Decimal("100.00"))
    assert sell_after is not None
    assert sell_after.stamp_duty == Decimal("49.98")
    assert sell_after.total_fees == Decimal("80.97")

    # 最低佣金 5 元：小额成交佣金按 5 元收
    p2 = Portfolio(BacktestConfig(initial_cash=Decimal("10000")))
    p2.begin_day()
    small = p2.buy("600000.SH", 100, DAYS12[0], make_bar("600000.SH", DAYS12[0], 10.00),
                   Decimal("10.00"))
    assert small is not None
    assert small.gross_amount == Decimal("1001.00")
    assert small.commission == Decimal("5.00")


# ---------- 公司行为入账 ----------

def test_corporate_actions_cash_dividend_transfer_and_rights():
    config = BacktestConfig(initial_cash=Decimal("100000"))
    day1, day2, day3 = DAYS12[0], DAYS12[1], DAYS12[2]
    p = Portfolio(config)
    p.begin_day()
    assert p.buy("600000.SH", 1000, day1, make_bar("600000.SH", day1, 10.00),
                 Decimal("10.00")) is not None
    cash_before = p.cash

    # 同日现金分红 0.5 + 转增 0.3：先按旧股数分红，再增加股数
    entry = p.apply_actions("600000.SH", day2, [
        cash_action("600000.SH", day2, 0.50),
        transfer_action("600000.SH", day2, 0.30),
    ])
    assert entry is not None
    assert entry.shares_before == 1000
    assert entry.shares_after == 1300
    assert entry.cash_delta == Decimal("500.00")
    assert p.cash == cash_before + Decimal("500.00")
    assert p.positions["600000.SH"].shares == 1300
    assert p.positions["600000.SH"].dividends_received == Decimal("500.00")
    assert entry.action_types == ("cash_dividend", "transfer_share")

    # 不足 1 股舍去：100 股 × 1.3962569 = 139.62569 -> 139 股
    p2 = Portfolio(config)
    p2.begin_day()
    assert p2.buy("000001.SZ", 100, day1, make_bar("000001.SZ", day1, 10.00),
                  Decimal("10.00")) is not None
    entry2 = p2.apply_actions("000001.SZ", day2, [
        transfer_action("000001.SZ", day2, 0.3962569)])
    assert entry2 is not None
    assert entry2.shares_after == 139

    # 配股：不参与、不扣款
    p3 = Portfolio(config)
    p3.begin_day()
    assert p3.buy("600000.SH", 1000, day1, make_bar("600000.SH", day1, 10.00),
                  Decimal("10.00")) is not None
    cash3 = p3.cash
    rights = CorporateAction(
        code="600000.SH", ex_date=day2, action_type=ACTION_RIGHTS_ISSUE,
        rights_price=5.0, rights_ratio=0.3, announcement_id="R1",
        announcement_source="test",
    )
    entry3 = p3.apply_actions("600000.SH", day2, [rights])
    assert entry3 is not None
    assert entry3.shares_after == 1000
    assert entry3.cash_delta == Decimal("0.00")
    assert p3.cash == cash3
    assert "配股不参与" in entry3.note

    # 未持有不产生账务
    assert p.apply_actions("000002.SZ", day2, [cash_action("000002.SZ", day2, 1.0)]) is None


# ---------- 无未来函数（003011 真实样本） ----------

def test_no_lookahead_003011_cannot_see_2024_05_31_dividend(
    ths_003011_raw_texts, corporate_actions_003011_payload, calendar_path
):
    code = "003011.SZ"
    raw_bars: list[DailyBar] = []
    for year in sorted(ths_003011_raw_texts):
        raw_bars.extend(ths.parse_payload(ths_003011_raw_texts[year], code=code, adjust="raw"))
    raw_bars.sort(key=lambda bar: bar.trade_date)
    actions = actions_from_records(corporate_actions_003011_payload["events"])
    calendar = TradingCalendar.from_json(calendar_path)
    by_date = {bar.trade_date: bar for bar in raw_bars}

    # 1) 组合账本：2024-01-02 买入并持有，2024-05-31 之前现金不因该次分红变化
    config = BacktestConfig(initial_cash=Decimal("100000"))
    portfolio = Portfolio(config)
    buy_day = date(2024, 1, 2)
    prev_close = Decimal(str(by_date[date(2023, 12, 29)].close))
    portfolio.begin_day()
    buy_fill = portfolio.buy(code, 1000, buy_day, by_date[buy_day], prev_close)
    assert buy_fill is not None
    cash_after_buy = portfolio.cash

    actions_by_date: dict[date, list[CorporateAction]] = {}
    for action in actions:
        actions_by_date.setdefault(action.ex_date, []).append(action)
    for day in calendar.trading_days(date(2024, 1, 3), date(2024, 5, 30)):
        portfolio.begin_day()
        if day in actions_by_date:
            portfolio.apply_actions(code, day, actions_by_date[day])
        portfolio.update_price(code, by_date[day].close)
        assert portfolio.cash == cash_after_buy
        assert not portfolio.action_entries

    # 2024-05-31 除权日当天才入账：1000 × 0.5941625 = 594.1625 -> 594.16
    ex_day = date(2024, 5, 31)
    portfolio.begin_day()
    entry = portfolio.apply_actions(code, ex_day, actions_by_date[ex_day])
    assert entry is not None
    assert entry.cash_delta == Decimal("594.16")
    assert portfolio.cash == cash_after_buy + Decimal("594.16")
    assert portfolio.positions[code].shares == 1000

    # 2) 引擎级：截至 2024-01-02 的结果，不因传入未来日线与未来公司行为而变化
    config_engine = BacktestConfig(
        start=date(2023, 1, 3), end=date(2024, 1, 2),
        initial_cash=Decimal("100000"), lookback_days=20,
        rebalance_every=20, top_n=1,
    )
    full_bars = {code: list(raw_bars)}
    truncated_bars = {code: [bar for bar in raw_bars if bar.trade_date <= date(2024, 1, 2)]}
    full_actions = {code: list(actions)}
    truncated_actions = {
        code: [action for action in actions if action.ex_date <= date(2024, 1, 2)]
    }
    days = list(calendar.trading_days(date(2023, 1, 3), date(2024, 1, 2)))
    full_data = make_market(
        [code], full_bars, actions=full_actions, days=days,
        coverage={code: "covered"})
    truncated_data = make_market(
        [code], truncated_bars, actions=truncated_actions, days=days,
        coverage={code: "covered"})
    full_report = build_report(run_engine(full_data, config_engine), config_engine)
    truncated_report = build_report(run_engine(truncated_data, config_engine), config_engine)
    assert full_report["result_digest"] == truncated_report["result_digest"]
    assert full_report["trades"] == truncated_report["trades"]
    assert full_report["daily_nav"] == truncated_report["daily_nav"]
    # 2024-01-02 当天净值里没有 2024-05-31 分红（只有此前的 2023 年分红）
    nav_rows = {row["date"]: row for row in full_report["daily_nav"]}
    assert "2024-05-31" not in nav_rows
    applied_dates = [item["date"] for item in full_report["corporate_actions_applied"]]
    assert all(day <= "2024-01-02" for day in applied_dates)
    assert "2024-05-31" not in applied_dates
    # 展示/对照 qfq 必须显式传 basis_date
    same_day = {bar.trade_date: bar for bar in compute_qfq(
        raw_bars, actions, basis_date=date(2024, 1, 2), calendar=calendar)}
    latest = {bar.trade_date: bar for bar in compute_qfq(
        raw_bars, actions, basis_date=date(2026, 12, 18), calendar=calendar)}
    assert same_day[date(2024, 1, 2)].close == 21.50
    assert latest[date(2024, 1, 2)].close == 19.67


# ---------- 信号在收盘、执行在次日开盘 ----------

def test_signal_uses_close_and_executes_next_open():
    code = "000001.SZ"
    days = DAYS12[:6]
    closes = [10.0, 10.0, 12.0, 13.0, 13.0, 13.0]
    opens = [10.0, 10.0, 10.5, 13.0, 13.0, 13.0]
    bars = [make_bar(code, days[i], opens[i], closes[i]) for i in range(6)]
    data = make_market([code], {code: bars}, days=days)
    config = BacktestConfig(
        start=days[0], end=days[-1], initial_cash=Decimal("100000"),
        lookback_days=2, rebalance_every=10, top_n=1,
    )
    result = run_engine(data, config)
    assert len(result.rebalances) == 1
    record = result.rebalances[0]
    assert record.signal_date == days[2]
    assert record.exec_date == days[3]
    assert record.targets == (code,)
    assert record.returns[0][1] == Decimal("12.0") / Decimal("10.0") - Decimal("1")
    assert len(result.trades) == 1
    fill = result.trades[0]
    assert fill.date == days[3]  # 次日开盘，不是信号日
    assert fill.open_price == Decimal("13.00")
    assert fill.price == Decimal("13.01")  # 13 * 1.0005 = 13.0065 -> 13.01
    # 信号日当天没有成交
    assert all(trade.date != days[2] for trade in result.trades)


# ---------- 可复现（同输入两次同指纹） ----------

def _simple_market() -> MarketData:
    codes = ["000001.SZ", "000002.SZ"]
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(30)]
    bars = {codes[0]: [], codes[1]: []}
    for i, day in enumerate(days):
        bars[codes[0]].append(make_bar(codes[0], day, 10.0 + 0.1 * i))
        bars[codes[1]].append(make_bar(codes[1], day, 20.0 - 0.05 * i))
    return make_market(codes, bars, days=days)


def test_reproducibility_same_input_same_digest():
    config = BacktestConfig(
        start=date(2024, 1, 1), end=date(2024, 1, 30),
        initial_cash=Decimal("100000"), lookback_days=5,
        rebalance_every=5, top_n=1,
    )
    data = _simple_market()
    report1 = build_report(run_engine(data, config), config)
    report2 = build_report(run_engine(data, config), config)
    assert report1["result_digest"] == report2["result_digest"]
    assert report1["trades"] == report2["trades"]
    assert report1["daily_nav"] == report2["daily_nav"]

    # 改动一个价格，指纹必须变化（可证伪）
    data2 = _simple_market()
    changed_bar = make_bar("000001.SZ", date(2024, 1, 20), 15.0)
    data2.bars["000001.SZ"][date(2024, 1, 20)] = changed_bar
    report3 = build_report(run_engine(data2, config), config)
    assert report3["result_digest"] != report1["result_digest"]


# ---------- qfq 不参与回测 ----------

def test_qfq_not_used_by_backtest(tmp_path):
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(30)]
    calendar = TradingCalendar.from_dates(days, source="test")
    conn = db.connect(tmp_path / "research.db")
    db.init_db(conn)
    db.save_trading_days(conn, calendar)
    code_covered, code_no_event = "000001.SZ", "000002.SZ"
    db.upsert_coverage(conn, [
        CoverageEntry(code_covered, "covered", batch="pilot_50", note="测试"),
        CoverageEntry(code_no_event, "no_event", batch="pilot_50", note="测试"),
    ])
    bars = []
    for i, day in enumerate(days):
        bars.append(make_bar(code_covered, day, 10.0 + 0.1 * i))
        bars.append(make_bar(code_no_event, day, 20.0 - 0.05 * i))
    db.upsert_bars(conn, bars)
    db.upsert_corporate_actions(conn, [cash_action(code_covered, days[15], 0.5)])

    config = BacktestConfig(
        start=days[0], end=days[-1], initial_cash=Decimal("100000"),
        lookback_days=5, rebalance_every=5, top_n=1,
    )
    data1 = load_market_data(conn, calendar, config, batch="pilot_50")
    report1 = build_report(run_engine(data1, config), config)

    # 塞入与 raw 完全不同的 qfq 行；回测结果必须不变
    bogus_qfq = [
        AdjustedBar(
            code=code_covered, trade_date=day, basis_date=days[-1], adjust=ADJUST_FORWARD,
            open=9999.0, high=9999.0, low=9999.0, close=9999.0, formula_version="bogus",
        )
        for day in days
    ]
    db.upsert_bars_qfq(conn, bogus_qfq)
    data2 = load_market_data(conn, calendar, config, batch="pilot_50")
    report2 = build_report(run_engine(data2, config), config)
    assert report1["result_digest"] == report2["result_digest"]
    assert report1["trades"] == report2["trades"]
    conn.close()


# ---------- 覆盖台账门禁与输入校验 ----------

def test_loader_coverage_gate_and_validation(tmp_path):
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(25)]
    calendar = TradingCalendar.from_dates(days, source="test")
    config = BacktestConfig(start=days[0], end=days[-1], lookback_days=5, rebalance_every=5)

    conn = db.connect(tmp_path / "gate.db")
    db.init_db(conn)
    codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
    db.upsert_coverage(conn, [
        CoverageEntry("000001.SZ", "covered", batch="pilot_50"),
        CoverageEntry("000002.SZ", "no_event", batch="pilot_50"),
        CoverageEntry("000003.SZ", "uncollected"),
    ])
    db.upsert_bars(conn, [
        make_bar(code, day, 10.0 + 0.1 * i)
        for code in codes for i, day in enumerate(days)
    ])
    db.upsert_corporate_actions(conn, [cash_action("000001.SZ", days[10], 0.2)])
    universe = load_universe(conn, batch="pilot_50")
    assert [entry.code for entry in universe] == ["000001.SZ", "000002.SZ"]
    data = load_market_data(conn, calendar, config, batch="pilot_50")
    assert data.codes == ("000001.SZ", "000002.SZ")
    conn.close()

    # covered 但没有公司行为：拒绝按无事件回测
    conn2 = db.connect(tmp_path / "bad_covered.db")
    db.init_db(conn2)
    db.upsert_coverage(conn2, [CoverageEntry("000001.SZ", "covered", batch="pilot_50")])
    db.upsert_bars(conn2, [make_bar("000001.SZ", day, 10.0) for day in days])
    with pytest.raises(ValueError, match="covered 但无公司行为"):
        load_market_data(conn2, calendar, config, batch="pilot_50")
    conn2.close()

    # no_event 但存在公司行为：台账矛盾
    conn3 = db.connect(tmp_path / "bad_no_event.db")
    db.init_db(conn3)
    db.upsert_coverage(conn3, [CoverageEntry("000001.SZ", "no_event", batch="pilot_50")])
    db.upsert_bars(conn3, [make_bar("000001.SZ", day, 10.0) for day in days])
    db.upsert_corporate_actions(conn3, [cash_action("000001.SZ", days[10], 0.2)])
    with pytest.raises(ValueError, match="no_event 但存在公司行为"):
        load_market_data(conn3, calendar, config, batch="pilot_50")
    conn3.close()


# ---------- 指标、分年与样本量口径 ----------

def _fill(day: date, side: str, gross: str, fees: str, slip: str,
          pnl: str | None) -> Fill:
    gross_d = Decimal(gross)
    fees_d = Decimal(fees)
    slip_d = Decimal(slip)
    pnl_d = Decimal(pnl) if pnl is not None else None
    return Fill(
        date=day, code="000001.SZ", side=side, quantity=1000,
        open_price=Decimal("10.00"), price=Decimal("10.00"),
        gross_amount=gross_d, commission=fees_d, stamp_duty=Decimal("0.00"),
        transfer_fee=Decimal("0.00"), slippage_cost=slip_d,
        total_fees=fees_d, total_cost=fees_d + slip_d,
        cash_flow=gross_d if side == "sell" else -gross_d,
        realized_pnl=pnl_d, reason="test", shares_after=0,
    )


def test_metrics_yearly_and_sample_size_warning():
    config = BacktestConfig(initial_cash=Decimal("1000"), annualization_days=252)
    daily = (
        DailySnapshot(date(2023, 12, 29), Decimal("0"), Decimal("1100"),
                      Decimal("1100"), 1),
        DailySnapshot(date(2024, 1, 2), Decimal("0"), Decimal("990"),
                      Decimal("990"), 1),
        DailySnapshot(date(2024, 1, 3), Decimal("0"), Decimal("1200"),
                      Decimal("1200"), 1),
    )
    trades = (
        _fill(date(2023, 12, 29), "buy", "1000", "1", "0", None),
        _fill(date(2024, 1, 2), "sell", "1000", "1", "0", "100"),
        _fill(date(2024, 1, 3), "sell", "1000", "1", "0", "-50"),
    )
    result = BacktestResult(
        config=config, codes=("000001.SZ",), coverage={"000001.SZ": "covered"},
        trading_days=(date(2023, 12, 29), date(2024, 1, 2), date(2024, 1, 3)),
        trades=trades, daily=daily, corporate_actions=(), rejected=(),
        rebalances=(), open_positions=(), input_digest="test",
    )
    metrics = compute_metrics(result, config)
    assert metrics["total_return"] == pytest.approx(0.2)
    expected_annualized = (1.2 ** (252 / 3)) - 1
    assert metrics["annualized_return"] == pytest.approx(expected_annualized, rel=1e-6)
    assert metrics["max_drawdown"] == pytest.approx(0.1)
    assert metrics["max_drawdown_peak_date"] == "2023-12-29"
    assert metrics["max_drawdown_trough_date"] == "2024-01-02"
    returns = [1100 / 1000 - 1, 990 / 1100 - 1, 1200 / 990 - 1]
    expected_sharpe = statistics.fmean(returns) / statistics.stdev(returns) * math.sqrt(252)
    assert metrics["sharpe"] == pytest.approx(expected_sharpe, rel=1e-6)
    assert metrics["win_rate"] == pytest.approx(0.5)
    assert metrics["profit_loss_ratio"] == pytest.approx(2.0)
    assert metrics["sell_count"] == 2
    avg_nav = (Decimal("1100") + Decimal("990") + Decimal("1200")) / Decimal(3)
    expected_turnover = float(Decimal("3000") / avg_nav)
    assert metrics["turnover"] == pytest.approx(expected_turnover, rel=1e-6)
    # 成本：3 笔 × 费用 1 = 3（买入 1 + 卖出 1 + 卖出 1），滑点 0
    assert metrics["total_fees"] == pytest.approx(3.0)
    assert metrics["total_cost"] == pytest.approx(3.0)
    assert metrics["cost_ratio_of_turnover"] == pytest.approx(3.0 / 3000.0)

    yearly = compute_yearly(result, config)
    assert [item["year"] for item in yearly] == [2023, 2024]
    assert yearly[0]["return"] == pytest.approx(0.1)
    assert yearly[0]["max_drawdown"] == pytest.approx(0.0)
    assert yearly[1]["start_nav"] == pytest.approx(1100.0)
    assert yearly[1]["end_nav"] == pytest.approx(1200.0)
    assert yearly[1]["return"] == pytest.approx(1200 / 1100 - 1)
    assert yearly[1]["max_drawdown"] == pytest.approx(0.1)
    assert "样本不足，不可用于调参" in yearly[0]["sample_note"]
    assert "样本不足，不可用于调参" in yearly[1]["sample_note"]

    samples = compute_sample_sizes(result)
    assert samples["universe_stocks"] == 1
    assert samples["total_fills"] == 3
    assert samples["sell_fills"] == 2
    warnings = compute_sample_warnings(samples)
    assert any("股票池 N=1 < 30" in warning for warning in warnings)
    assert any("卖出笔数 N=2 < 30" in warning for warning in warnings)
    assert any("样本不足，不可用于调参" in warning for warning in warnings)
