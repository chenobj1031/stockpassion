"""50 只研究/回测底座回归测试（合成算例 + 003011 真实样本）。

覆盖：无未来函数、股票池上市/退市、T+1、涨跌停、成本、整手、现金约束、
可复现（同输入两次同指纹）、qfq 不参与回测、指标/分年口径、样本量 N<30 提示。
"""

from __future__ import annotations

import json
import math
import statistics
from datetime import date, timedelta
from pathlib import Path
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
from stockpassion.actions_parse import parse_announcement_text
from stockpassion.adjust import compute_qfq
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
    risk_status: dict[str, tuple[tuple[date, bool], ...]] | None = None,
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
        risk_status=risk_status or {},
    )


def cash_action(
    code: str, day: date, cash: float, action_id: str = "A1",
    *, entitlement: float | None = None,
) -> CorporateAction:
    return CorporateAction(
        code=code, ex_date=day, action_type=ACTION_CASH_DIVIDEND,
        cash_dividend_per_share_ex_rights=cash,
        cash_dividend_per_share_entitlement=cash if entitlement is None else entitlement,
        announcement_id=action_id, announcement_source="test",
    )


def transfer_action(
    code: str, day: date, ratio: float, action_id: str = "T1",
    *, entitlement: float | None = None,
) -> CorporateAction:
    return CorporateAction(
        code=code, ex_date=day, action_type=ACTION_TRANSFER_SHARE,
        share_ratio_ex_rights=ratio,
        share_ratio_entitlement=ratio if entitlement is None else entitlement,
        announcement_id=action_id, announcement_source="test",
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

    # ST 主板 5%：按带生效日期的风险警示表（day1 生效），涨停 10.50
    p3 = Portfolio(config, names={"600337.SH": "ST美克"},
                   risk_status={"600337.SH": ((day1, True),)})
    p3.begin_day()
    assert p3.buy("600337.SH", 100, day1, make_bar("600337.SH", day1, 10.50),
                  Decimal("10.00")) is None
    assert any(r.reason == "limit_up" and r.code == "600337.SH" for r in p3.rejected)
    # 只有 2026 年名称、没有生效日状态记录时不得倒推 5%：仍按 10%（10.50 可买）
    p3b = Portfolio(config, names={"600337.SH": "ST美克"})
    p3b.begin_day()
    assert p3b.buy("600337.SH", 100, day1, make_bar("600337.SH", day1, 10.50),
                   Decimal("10.00")) is not None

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
    # 非科创板：买入非 100 股整数倍直接拒绝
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

    # 非科创板零股：送转产生 130 股，清仓可一次性卖出全部 130 股（不再 odd_lot_only 卡死）
    p5 = Portfolio(BacktestConfig(initial_cash=Decimal("100000")))
    p5.begin_day()
    assert p5.buy("600000.SH", 100, day1, bar, Decimal("10.00")) is not None
    p5.apply_actions("600000.SH", day2, [transfer_action("600000.SH", day2, 0.3)])
    assert p5.positions["600000.SH"].shares == 130
    p5.begin_day()
    # 部分卖出 30 股（不足 1 手且非清仓）拒绝
    assert p5.sell("600000.SH", 30, day2, bar, Decimal("10.00")) is None
    # 清仓 130 股一次性申报允许
    sold = p5.sell("600000.SH", 130, day2, bar, Decimal("10.00"))
    assert sold is not None and sold.quantity == 130
    assert "600000.SH" not in p5.positions

    # 科创板：买入最低 200 股，超过 200 股可按 1 股递增；卖出余额不足 200 股可一次性卖出
    p6 = Portfolio(BacktestConfig(initial_cash=Decimal("100000")))
    p6.begin_day()
    assert p6.buy("688001.SH", 100, day1, bar, Decimal("10.00")) is None
    assert p6.buy("688001.SH", 200, day1, bar, Decimal("10.00")) is not None
    p6.begin_day()
    assert p6.buy("688001.SH", 201, day2, bar, Decimal("10.00")) is not None
    assert p6.positions["688001.SH"].shares == 401
    p6.begin_day()
    assert p6.sell("688001.SH", 401, day2, bar, Decimal("10.00")) is not None
    assert "688001.SH" not in p6.positions
    # 科创板买入预算自动按 1 股递增计算（>=200 股）
    p7 = Portfolio(BacktestConfig(initial_cash=Decimal("100000")))
    p7.begin_day()
    star_fill = p7.buy_max("688001.SH", Decimal("3000"), day1, bar, Decimal("10.00"))
    assert star_fill is not None
    assert star_fill.quantity >= 200
    assert star_fill.quantity % 100 != 0 or star_fill.quantity == 200  # 允许非整百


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

    # 回测入账只用 entitlement：ex_rights 现金 0.40/送转 0.2，entitlement 现金 0.50/送转 0.30
    entry = p.apply_actions("600000.SH", day2, [
        cash_action("600000.SH", day2, 0.40, entitlement=0.50),
        transfer_action("600000.SH", day2, 0.20, entitlement=0.30),
    ])
    assert entry is not None
    assert entry.shares_before == 1000
    assert entry.shares_after == 1300
    assert entry.cash_delta == Decimal("500.00")
    assert p.cash == cash_before + Decimal("500.00")
    assert p.positions["600000.SH"].shares == 1300
    assert p.positions["600000.SH"].dividends_received == Decimal("500.00")
    assert entry.action_types == ("cash_dividend", "transfer_share")

    # 不足 1 股舍去：100 股 × 1.3962569 = 139.62569 -> 139 股（entitlement）
    p2 = Portfolio(config)
    p2.begin_day()
    assert p2.buy("000001.SZ", 100, day1, make_bar("000001.SZ", day1, 10.00),
                  Decimal("10.00")) is not None
    entry2 = p2.apply_actions("000001.SZ", day2, [
        transfer_action("000001.SZ", day2, 0.3962569, entitlement=0.4)])
    assert entry2 is not None
    assert entry2.shares_after == 140  # 100 * 1.4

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

    # 2024-05-31 除权日当天才入账：entitlement 0.60 -> 1000 股应计 600.00 元（不是 594.16）
    ex_day = date(2024, 5, 31)
    portfolio.begin_day()
    entry = portfolio.apply_actions(code, ex_day, actions_by_date[ex_day])
    assert entry is not None
    assert entry.cash_delta == Decimal("600.00")
    assert portfolio.cash == cash_after_buy + Decimal("600.00")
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
        rebalances=(), open_positions=(), no_limit_days=(), input_digest="test",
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


# ---------- 第二轮复查：真实公告端到端（entitlement vs ex-rights） ----------

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"


def _action_from_parsed(parsed: dict, code: str, announcement_id: str) -> CorporateAction:
    base = dict(
        code=code,
        ex_date=date.fromisoformat(parsed["ex_date"]),
        announcement_id=announcement_id,
        announcement_source="cninfo",
        total_shares=parsed["total_shares"],
        repurchase_shares=parsed["repurchase_shares"],
        dividend_base_shares=parsed["dividend_base_shares"],
        total_cash_dividend=parsed["total_cash_dividend"],
        total_transfer_shares=parsed["total_transfer_shares"],
    )
    if parsed["cash_dividend_per_share_entitlement"] is not None:
        return CorporateAction(
            action_type=ACTION_CASH_DIVIDEND,
            cash_dividend_per_share_ex_rights=parsed["cash_dividend_per_share_ex_rights"],
            cash_dividend_per_share_entitlement=parsed["cash_dividend_per_share_entitlement"],
            **base,
        )
    return CorporateAction(
        action_type=ACTION_TRANSFER_SHARE,
        share_ratio_ex_rights=parsed["transfer_share_ratio_ex_rights"],
        share_ratio_entitlement=parsed["transfer_share_ratio_entitlement"],
        **base,
    )


def _load_bars_fixture(name: str) -> dict[date, DailyBar]:
    payload = json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))
    bars = {}
    for row in payload["bars"]:
        day = date.fromisoformat(row["trade_date"])
        bar = DailyBar(
            code=row["code"], trade_date=day, open=row["open"], high=row["high"],
            low=row["low"], close=row["close"], volume=row["volume"],
            amount=row["amount"], turnover_rate=None, adjust="raw", source=row["source"],
        )
        bar.validate()
        bars[day] = bar
    return bars


def test_real_announcement_003011_1000_shares_accrues_600_not_594():
    parsed = parse_announcement_text(
        (FIXTURE_DIR / "announcements" / "003011_2023_annual_1220133343.txt").read_text(encoding="utf-8"))
    action = _action_from_parsed(parsed, "003011.SZ", "1220133343")
    action.validate()
    assert action.cash_dividend_per_share_entitlement == pytest.approx(0.60, abs=1e-9)
    assert action.cash_dividend_per_share_ex_rights == pytest.approx(0.5941625, abs=1e-9)

    # 组合账本：1000 股在 2024-05-31 应计 600.00 元，不是 594.16
    config = BacktestConfig(initial_cash=Decimal("100000"))
    portfolio = Portfolio(config)
    day1 = date(2024, 1, 2)
    bar = make_bar("003011.SZ", day1, 21.15, 21.50)
    portfolio.begin_day()
    assert portfolio.buy("003011.SZ", 1000, day1, bar, Decimal("21.23")) is not None
    cash_before = portfolio.cash
    entry = portfolio.apply_actions("003011.SZ", date(2024, 5, 31), [action])
    assert entry is not None
    assert entry.cash_delta == Decimal("600.00")
    assert portfolio.cash == cash_before + Decimal("600.00")
    assert portfolio.positions["003011.SZ"].shares == 1000

    # qfq 仍只用 ex-rights：003011 2024-01-02 qfq(basis=2026-12-18) = 19.67
    texts = {
        year: (FIXTURE_DIR / f"ths_hs_003011_00_{year}.js").read_text(encoding="utf-8")
        for year in (2023, 2024, 2025, 2026)
    }
    raw_bars = []
    for year in sorted(texts):
        raw_bars.extend(ths.parse_payload(texts[year], code="003011.SZ", adjust="raw"))
    raw_bars.sort(key=lambda b: b.trade_date)
    calendar = TradingCalendar.from_json(FIXTURE_DIR / "calendar_ths_1A0001_2023_2026.json")
    fixture_actions = actions_from_records(
        json.loads((FIXTURE_DIR / "corporate_actions_003011_2023_2026.json").read_text(encoding="utf-8"))["events"])
    qfq = {b.trade_date: b for b in compute_qfq(
        raw_bars, fixture_actions, basis_date=date(2026, 12, 18), calendar=calendar)}
    assert qfq[date(2024, 1, 2)].close == 19.67


def test_real_announcement_holdings_fixes():
    def parse_fixture(name):
        return parse_announcement_text(
            (FIXTURE_DIR / "announcements" / name).read_text(encoding="utf-8"))

    def apply_to_holding(code: str, shares: int, actions: list[CorporateAction], day: date):
        config = BacktestConfig(initial_cash=Decimal("100000000"))
        p = Portfolio(config)
        buy_day = date(2024, 1, 2)
        p.begin_day()
        assert p.buy(code, shares, buy_day, make_bar(code, buy_day, 10.0), Decimal("10.0")) is not None
        cash_before = p.cash
        entries = [p.apply_actions(code, day, [action]) for action in actions]
        return p, cash_before, entries

    # 002225：50,800 股应 3,556.00（0.07/股），不是 3,497.88（0.068856）
    a = _action_from_parsed(parse_fixture("002225_2023_annual_1220346482.txt"), "002225.SZ", "1220346482")
    p, cash_before, entries = apply_to_holding("002225.SZ", 50_800, [a], date(2024, 6, 20))
    assert p.cash - cash_before == Decimal("3556.00")

    # 002560：16,600 股应 1,660.00 现金、23,240 股（不是 23,215 股）
    # 解析结果同时含现金+转增，分别构造两条事件
    p2 = Portfolio(BacktestConfig(initial_cash=Decimal("100000000")))
    buy_day = date(2024, 1, 2)
    p2.begin_day()
    assert p2.buy("002560.SZ", 16_600, buy_day, make_bar("002560.SZ", buy_day, 10.0), Decimal("10.0")) is not None
    cash_before = p2.cash
    parsed_002560 = parse_fixture("002560_2025_annual_1225274111.txt")
    cash_action_obj = CorporateAction(
        code="002560.SZ", ex_date=date(2026, 5, 13), action_type=ACTION_CASH_DIVIDEND,
        cash_dividend_per_share_ex_rights=parsed_002560["cash_dividend_per_share_ex_rights"],
        cash_dividend_per_share_entitlement=parsed_002560["cash_dividend_per_share_entitlement"],
        announcement_id="1225274111", announcement_source="cninfo",
    )
    transfer_action_obj = CorporateAction(
        code="002560.SZ", ex_date=date(2026, 5, 13), action_type=ACTION_TRANSFER_SHARE,
        share_ratio_ex_rights=parsed_002560["transfer_share_ratio_ex_rights"],
        share_ratio_entitlement=parsed_002560["transfer_share_ratio_entitlement"],
        announcement_id="1225274111", announcement_source="cninfo",
    )
    entry = p2.apply_actions("002560.SZ", date(2026, 5, 13), [cash_action_obj, transfer_action_obj])
    assert entry is not None
    assert entry.cash_delta == Decimal("1660.00")
    assert p2.cash == cash_before + Decimal("1660.00")
    assert p2.positions["002560.SZ"].shares == 23_240

    # 688213：2,600 股按本次年度 0.88 入账 = 2,288.00，不是累计口径 2,609.14
    parsed_688213 = parse_fixture("688213_2025_annual_1225306750.txt")
    assert parsed_688213["total_cash_dividend"] == pytest.approx(353_557_514.64, abs=1e-6)
    a = _action_from_parsed(parsed_688213, "688213.SH", "1225306750")
    p3, cash_before, entries = apply_to_holding("688213.SH", 2_600, [a], date(2026, 5, 21))
    assert p3.cash - cash_before == Decimal("2288.00")


def test_st_effective_dates_002198_and_600287():
    bars_002198 = _load_bars_fixture("ths_002198_raw_20260427_20260507.json")
    risk_002198 = {"002198.SZ": ((date(2026, 5, 6), True),)}
    config = BacktestConfig(initial_cash=Decimal("100000"))

    # 2026-04-28：ST 尚未生效（2026-05-06 起才 5%），按 10%：prev 6.59，limit_down 5.93
    p = Portfolio(config, risk_status=risk_002198)
    p.begin_day()
    assert p.buy("002198.SZ", 1000, date(2026, 4, 27), bars_002198[date(2026, 4, 27)], Decimal("7.15")) is not None
    p.begin_day()
    assert p.limit_rate("002198.SZ", date(2026, 4, 28)) == Decimal("0.10")
    sell = p.sell("002198.SZ", 1000, date(2026, 4, 28), bars_002198[date(2026, 4, 28)], Decimal("6.59"))
    assert sell is not None  # 开盘 6.17 > 10% 跌停价 5.93，不再错误拒单
    assert not any(r.reason == "limit_down" for r in p.rejected)

    # 2026-05-06 起 ST 5%：prev 5.84，limit_down 5.55，开盘 5.55 跌停不能卖
    p2 = Portfolio(config, risk_status=risk_002198)
    p2.begin_day()
    assert p2.buy("002198.SZ", 1000, date(2026, 4, 29), bars_002198[date(2026, 4, 29)], Decimal("6.59")) is not None
    p2.begin_day()
    assert p2.limit_rate("002198.SZ", date(2026, 5, 6)) == Decimal("0.05")
    down, up = p2.limit_prices("002198.SZ", Decimal("5.84"), date(2026, 5, 6))
    assert down == Decimal("5.55")
    assert up == Decimal("6.13")
    assert p2.sell("002198.SZ", 1000, date(2026, 5, 6), bars_002198[date(2026, 5, 6)], Decimal("5.84")) is None
    assert any(r.reason == "limit_down" for r in p2.rejected)

    # 600287：2024-07-09 起 5%，2025-07-16 起恢复 10%
    risk_600287 = {"600287.SH": ((date(2024, 7, 9), True), (date(2025, 7, 16), False))}
    p3 = Portfolio(config, risk_status=risk_600287)
    assert p3.limit_rate("600287.SH", date(2024, 7, 8)) == Decimal("0.10")
    assert p3.limit_rate("600287.SH", date(2024, 7, 9)) == Decimal("0.05")
    assert p3.limit_rate("600287.SH", date(2025, 7, 15)) == Decimal("0.05")
    assert p3.limit_rate("600287.SH", date(2025, 7, 16)) == Decimal("0.10")

    # 不得用 2026 年简称“ST嘉应”倒推历史：无状态表时 2026-04-28 仍 10%
    p4 = Portfolio(config, names={"002198.SZ": "ST嘉应"})
    assert p4.limit_rate("002198.SZ", date(2026, 4, 28)) == Decimal("0.10")


def test_ex_date_limit_price_uses_ex_rights_reference_002560():
    bars = _load_bars_fixture("ths_002560_raw_20260511_20260514.json")
    parsed = parse_announcement_text(
        (FIXTURE_DIR / "announcements" / "002560_2025_annual_1225274111.txt").read_text(encoding="utf-8"))
    cash = CorporateAction(
        code="002560.SZ", ex_date=date(2026, 5, 13), action_type=ACTION_CASH_DIVIDEND,
        cash_dividend_per_share_ex_rights=parsed["cash_dividend_per_share_ex_rights"],
        cash_dividend_per_share_entitlement=parsed["cash_dividend_per_share_entitlement"],
        announcement_id="1225274111", announcement_source="cninfo",
    )
    transfer = CorporateAction(
        code="002560.SZ", ex_date=date(2026, 5, 13), action_type=ACTION_TRANSFER_SHARE,
        share_ratio_ex_rights=parsed["transfer_share_ratio_ex_rights"],
        share_ratio_entitlement=parsed["transfer_share_ratio_entitlement"],
        announcement_id="1225274111", announcement_source="cninfo",
    )
    config = BacktestConfig(initial_cash=Decimal("100000"))
    p = Portfolio(config)
    p.begin_day()
    buy_day = date(2026, 5, 12)
    assert p.buy("002560.SZ", 1000, buy_day, bars[buy_day], Decimal("15.00")) is not None
    p.update_price("002560.SZ", bars[buy_day].close)
    prev_close = p.last_price["002560.SZ"]
    assert prev_close == Decimal("16.50")

    # 除权参考价 = (16.50 - 0.0996374) / (1 + 0.3985499) = 11.7266... -> 11.73
    from stockpassion.adjust import aggregate_actions, ex_rights_reference_price, round_price
    event = aggregate_actions([cash, transfer])[0]
    reference = round_price(ex_rights_reference_price(
        prev_close,
        cash_dividend_per_share=event.cash_dividend_per_share,
        share_ratio=event.share_ratio,
        rights_price=event.rights_price,
        rights_ratio=event.rights_ratio,
    ))
    assert reference == Decimal("11.73")
    # 主板 10%：涨停 12.90、跌停 10.56；开盘 12.12 在区间内，卖出可成交
    down, up = p.limit_prices("002560.SZ", prev_close, date(2026, 5, 13), reference=reference)
    assert (down, up) == (Decimal("10.56"), Decimal("12.90"))
    # 旧算法（用前收 16.50 算 10% 跌停 14.85）会把开盘 12.12 误判为跌停
    old_down, _ = p.limit_prices("002560.SZ", prev_close, date(2026, 5, 13))
    assert old_down == Decimal("14.85")
    p.begin_day()
    sell = p.sell(
        "002560.SZ", 1000, date(2026, 5, 13), bars[date(2026, 5, 13)], prev_close,
        limit_reference=reference)
    assert sell is not None
    assert sell.open_price == Decimal("12.12")
    assert not any(r.reason == "limit_down" for r in p.rejected)


def test_engine_uses_ex_date_limit_reference_and_no_limit_days():
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(12)]
    code = "000001.SZ"
    bars = []
    for i, day in enumerate(days):
        if i < 3:
            price = 10.0
        else:
            price = 9.95  # 除权日开盘 9.95
        bars.append(make_bar(code, day, price))
    action = CorporateAction(
        code=code, ex_date=days[3], action_type=ACTION_CASH_DIVIDEND,
        cash_dividend_per_share_ex_rights=1.0,
        cash_dividend_per_share_entitlement=1.0,
        announcement_id="A1", announcement_source="test",
    )
    data = make_market([code], {code: bars}, actions={code: [action]}, days=days)
    config = BacktestConfig(
        start=days[0], end=days[-1], initial_cash=Decimal("100000"),
        lookback_days=2, rebalance_every=2, top_n=1,
    )
    result = run_engine(data, config)
    # 信号日 days[2] -> 执行日 days[3] 恰为除权日：前收 10，现金 1 → 除权参考价 9.00，
    # 10% 涨停 9.90；开盘 9.95 应被拒（旧算法用前收 10*1.1=11 会放行）。
    assert not any(t.date == days[3] and t.code == code and t.side == "buy"
                   for t in result.trades)
    assert any(r.date == days[3] and r.code == code and r.reason == "limit_up"
               for r in result.rejected)
    # Portfolio 层同样验证：传 limit_reference=9.00 时开盘 9.95 被拒
    p = Portfolio(config)
    p.begin_day()
    assert p.buy(code, 100, days[0], bars[0], Decimal("10.00")) is not None
    p.update_price(code, Decimal("10.00"))
    p.begin_day()
    assert p.buy(code, 100, days[3], bars[3], Decimal("10.00"), limit_reference=Decimal("9.00")) is None
    assert any(r.reason == "limit_up" for r in p.rejected)

    # 新股上市前 5 个交易日无涨跌幅限制单列（仅晚上市股票）
    late = "000002.SZ"
    late_bars = [make_bar(late, days[i], 10.0 + i) for i in range(3, 12)]
    data2 = make_market(
        [code, late], {code: bars, late: late_bars},
        actions={code: [action], late: []}, days=days,
    )
    result2 = run_engine(data2, config)
    late_no_limit = [item for item in result2.no_limit_days if item.code == late]
    assert len(late_no_limit) == 5
    assert [item.date for item in late_no_limit] == days[3:8]
    assert all(item.reason == "ipo_first_5_days" for item in late_no_limit)
    # 区间开始前已上市的 code 不应被误标为新股无涨跌幅
    assert not any(item.code == code for item in result2.no_limit_days)


def test_engine_clears_odd_lot_residual_without_rejection():
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(10)]
    a, b = "000001.SZ", "000002.SZ"
    bars = {a: [], b: []}
    for i, day in enumerate(days):
        # A 先强后弱；B 先弱后强，使第 2 次调仓把 A 换出
        price_a = 10.0 + 0.5 * i if i < 4 else 8.0 - 0.2 * i
        price_b = 10.0 if i < 4 else 10.0 + 0.5 * (i - 4)
        bars[a].append(make_bar(a, day, price_a))
        bars[b].append(make_bar(b, day, price_b))
    action = transfer_action(a, days[5], 0.3962569)  # 100 股 -> 139 股零股
    data = make_market(
        [a, b], bars, actions={a: [action], b: []}, days=days,
        coverage={a: "covered", b: "no_event"},
    )
    config = BacktestConfig(
        start=days[0], end=days[-1], initial_cash=Decimal("3000"),
        lookback_days=2, rebalance_every=2, top_n=1,
    )
    result = run_engine(data, config)
    a_sells = [f for f in result.trades if f.code == a and f.side == "sell"]
    assert a_sells, "换出时 A 应被卖出"
    # 卖出数量可为 130 这类零股（清仓一次性申报），且不再出现 odd_lot_only 拒单
    assert any(f.quantity % 100 != 0 for f in a_sells)
    assert not any(r.reason == "odd_lot_only" for r in result.rejected)
    assert not any(p.code == a for p in result.open_positions)


def test_parser_and_engine_reject_unverifiable_entitlement():
    # 缺 entitlement 的动作在模型校验层即被拒绝，不进入回测
    bad = CorporateAction(
        code="000001.SZ", ex_date=date(2024, 5, 31), action_type=ACTION_CASH_DIVIDEND,
        cash_dividend_per_share_ex_rights=0.5941625,
        cash_dividend_per_share_entitlement=None,
        announcement_id="X", announcement_source="test",
    )
    with pytest.raises(Exception):
        bad.validate()
