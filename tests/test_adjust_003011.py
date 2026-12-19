"""003011 海象新材真实数据复权验证（样本均为真实抓取/公告整理）。"""

from __future__ import annotations

import dataclasses
import statistics
from datetime import date
from decimal import Decimal

import pytest

from stockpassion.adjust import (
    FormulaError,
    actions_from_records,
    compute_event_factors,
    compute_hfq,
    compute_qfq,
    round_price,
)
from stockpassion.calendar import TradingCalendar
from stockpassion.models import ADJUST_BACKWARD, ADJUST_FORWARD
from stockpassion.sources import tencent, ths

CODE = "003011.SZ"
BASIS = date(2026, 12, 18)


@pytest.fixture(scope="session")
def raw_bars(ths_003011_raw_texts):
    bars = []
    for year in sorted(ths_003011_raw_texts):
        bars.extend(
            ths.parse_payload(ths_003011_raw_texts[year], code=CODE, adjust="raw"))
    bars.sort(key=lambda bar: bar.trade_date)
    return bars


@pytest.fixture(scope="session")
def actions(corporate_actions_003011_payload):
    return actions_from_records(corporate_actions_003011_payload["events"])


@pytest.fixture(scope="session")
def calendar(calendar_path):
    return TradingCalendar.from_json(calendar_path)


@pytest.fixture(scope="session")
def qfq_bars(raw_bars, actions, calendar):
    return compute_qfq(raw_bars, actions, basis_date=BASIS, calendar=calendar)


@pytest.fixture(scope="session")
def ths_forward_2024(ths_003011_forward_2024_text):
    bars = ths.parse_payload(
        ths_003011_forward_2024_text, code=CODE, adjust="forward")
    return {bar.trade_date: bar for bar in bars}


@pytest.fixture(scope="session")
def tencent_forward_2024(tencent_proxy_003011_text):
    bars = tencent.parse_payload(
        tencent_proxy_003011_text, code=CODE, adjust="forward")
    return {
        bar.trade_date: bar for bar in bars
        if date(2024, 1, 1) <= bar.trade_date <= date(2024, 12, 31)
    }


def test_raw_sample_size_and_calendar_coverage(raw_bars, calendar_path):
    assert len(raw_bars) == 960
    assert raw_bars[0].trade_date == date(2023, 1, 3)
    assert raw_bars[-1].trade_date == date(2026, 12, 18)
    calendar = TradingCalendar.from_json(calendar_path)
    expected = calendar.trading_days(date(2023, 1, 3), date(2026, 12, 18))
    assert {bar.trade_date for bar in raw_bars} == set(expected)
    assert len(expected) == 960


def test_actions_cover_2023_2026_and_dilution(actions, corporate_actions_003011_payload):
    assert len(actions) == 6
    assert all(action.action_type == "cash_dividend" for action in actions)
    assert [action.ex_date.isoformat() for action in actions] == [
        "2023-05-26", "2023-10-18", "2024-05-31",
        "2025-05-28", "2025-09-24", "2026-07-01",
    ]
    assert corporate_actions_003011_payload["not_found"]  # 查不到清单随数据落盘
    by_date = {action.ex_date: action for action in actions}
    event = by_date[date(2024, 5, 31)]
    assert event.total_shares == 102_676_000
    assert event.repurchase_shares == 998_950
    assert event.dividend_base_shares == 101_677_050
    assert event.total_cash_dividend == 61_006_230.0
    # 回购专户不参与分红：每股现金红利 = 分红总额 / 总股本，不是 每10股派6元 / 10 = 0.60
    assert event.cash_dividend_per_share_ex_rights == pytest.approx(0.5941625, abs=1e-9)
    assert event.cash_dividend_per_share_entitlement == pytest.approx(0.60, abs=1e-9)
    assert event.cash_dividend_per_share_ex_rights < 0.60
    assert event.cash_dividend_per_share_ex_rights == pytest.approx(
        61_006_230.0 / 102_676_000, abs=1e-7)

    # 6 次分红的公告每股现金红利都等于 分红总额 ÷ 总股本（公告披露值）
    for action in actions:
        derived = action.total_cash_dividend / action.total_shares
        assert action.cash_dividend_per_share_ex_rights == pytest.approx(derived, abs=1e-7)
        expected_entitlement = 0.60 if action.ex_date == date(2024, 5, 31) else 0.30
        assert action.cash_dividend_per_share_entitlement == pytest.approx(expected_entitlement, abs=1e-9)


def test_ex_rights_reference_matches_announcement(raw_bars, actions, calendar):
    """现金分红：除权参考价 = 前收盘价 - 每股现金红利（公告原文口径）。"""
    factors = compute_event_factors(
        raw_bars, actions, basis_date=BASIS, direction=ADJUST_FORWARD,
        calendar=calendar)
    assert [item.ex_date.isoformat() for item in factors] == [
        "2023-05-26", "2023-10-18", "2024-05-31",
        "2025-05-28", "2025-09-24", "2026-07-01",
    ]
    expected_prev = ["28.10", "23.35", "14.97", "17.76", "19.96", "18.17"]
    for item, prev in zip(factors, expected_prev):
        assert item.prev_close == Decimal(prev)
        assert item.ex_rights_reference == item.prev_close - item.cash_dividend_per_share
        assert item.factor == item.ex_rights_reference / item.prev_close

    by_date = {item.ex_date: item for item in factors}
    event = by_date[date(2024, 5, 31)]
    assert event.ex_rights_reference == Decimal("14.3758375")
    assert event.factor == pytest.approx(Decimal("0.9603097862"), abs=Decimal("1e-9"))


def test_manual_example_2024_01_02(qfq_bars, ths_forward_2024, tencent_forward_2024):
    by_date = {bar.trade_date: bar for bar in qfq_bars}
    bar = by_date[date(2024, 1, 2)]
    # 手工算例：raw 2024-01-02 收盘 21.50，公式连乘后 19.6719... -> 19.67
    assert bar.close == 19.67
    raw_close = Decimal("21.50")
    factors = [Decimal("0.96030978623914495658"), Decimal("0.98327245495495495495"),
               Decimal("0.98512017034068136273"), Decimal("0.98363401210787011558")]
    product = Decimal(1)
    for factor in factors:
        product *= factor
    assert round_price(raw_close * product) == Decimal("19.67")
    assert round_price(raw_close * product) == Decimal(str(bar.close))

    ths_close = ths_forward_2024[date(2024, 1, 2)].close
    tx_close = tencent_forward_2024[date(2024, 1, 2)].close
    assert ths_close == 20.00
    assert tx_close == 20.01
    assert round(bar.close - ths_close, 2) == -0.33
    assert round(bar.close - tx_close, 2) == -0.34


def test_daily_comparison_2024(qfq_bars, ths_forward_2024, tencent_forward_2024):
    qfq_2024 = {
        bar.trade_date: bar for bar in qfq_bars
        if date(2024, 1, 1) <= bar.trade_date <= date(2024, 12, 31)
    }
    assert len(qfq_2024) == 242
    assert len(ths_forward_2024) == 242
    assert len(tencent_forward_2024) == 242

    def stats(other):
        diffs = [
            float(Decimal(str(qfq_2024[day].close)) - Decimal(str(other[day].close)))
            for day in sorted(qfq_2024)
        ]
        abs_diffs = [abs(value) for value in diffs]
        return {
            "n": len(diffs),
            "min": round(min(diffs), 2),
            "max": round(max(diffs), 2),
            "median": round(statistics.median(diffs), 2),
            "abs_median": round(statistics.median(abs_diffs), 2),
            "over_001": sum(1 for value in abs_diffs if value > 0.01 + 1e-9),
            "within_001": sum(1 for value in abs_diffs if value <= 0.01 + 1e-9),
        }

    vs_ths = stats(ths_forward_2024)
    assert vs_ths == {
        "n": 242, "min": -0.33, "max": 0.54, "median": 0.21,
        "abs_median": 0.23, "over_001": 236, "within_001": 6,
    }

    vs_tx = stats(tencent_forward_2024)
    assert vs_tx == {
        "n": 242, "min": -0.34, "max": 0.53, "median": 0.20,
        "abs_median": 0.22, "over_001": 236, "within_001": 6,
    }


def test_repurchase_dilution_changes_result(raw_bars, actions, calendar):
    """若误用未折算的 0.60（每10股派6元÷10），结果会不同，证明回购专户折算生效。"""
    ours = compute_qfq(raw_bars, actions, basis_date=BASIS, calendar=calendar)
    ours_close = {bar.trade_date: bar.close for bar in ours}[date(2024, 1, 2)]

    alt_actions = [
        action if action.ex_date != date(2024, 5, 31)
        else dataclasses.replace(
            action, cash_dividend_per_share_ex_rights=0.60,
            cash_dividend_per_share_entitlement=0.60)
        for action in actions
    ]
    alt = compute_qfq(raw_bars, alt_actions, basis_date=BASIS, calendar=calendar)
    alt_close = {bar.trade_date: bar.close for bar in alt}[date(2024, 1, 2)]
    assert ours_close == 19.67
    assert alt_close != ours_close


def test_basis_date_changes_qfq(raw_bars, actions, calendar):
    qfq_2024_basis = {
        bar.trade_date: bar for bar in compute_qfq(
            raw_bars, actions, basis_date=date(2024, 12, 31), calendar=calendar)
    }
    # 以 2024-12-31 为基准：只含 2024-05-31 一次事件
    assert qfq_2024_basis[date(2024, 1, 2)].close == 20.65
    assert qfq_2024_basis[date(2024, 12, 31)].close == 15.20  # 基准日等于 raw
    # 以 2026-12-18 为基准：含 4 次事件
    qfq_latest = {
        bar.trade_date: bar for bar in compute_qfq(
            raw_bars, actions, basis_date=BASIS, calendar=calendar)
    }
    assert qfq_latest[date(2024, 1, 2)].close == 19.67
    assert qfq_latest[date(2026, 12, 18)].close == raw_bars[-1].close


def test_hfq_sample_and_consistency(raw_bars, actions, calendar):
    hfq = compute_hfq(raw_bars, actions, basis_date=date(2023, 1, 3), calendar=calendar)
    assert len(hfq) == 960
    assert all(bar.adjust == ADJUST_BACKWARD for bar in hfq)
    assert hfq[0].trade_date == date(2023, 1, 3)
    assert hfq[0].close == raw_bars[0].close  # 基准日 hfq == raw
    assert hfq[-1].close > raw_bars[-1].close

    factors = compute_event_factors(
        raw_bars, actions, basis_date=date(2023, 1, 3), direction=ADJUST_BACKWARD,
        calendar=calendar)
    assert len(factors) == 6
    product = Decimal(1)
    for item in factors:
        product *= item.factor
    expected_last = round_price(Decimal(str(raw_bars[-1].close)) / product)
    assert Decimal(str(hfq[-1].close)) == expected_last

    qfq = compute_qfq(raw_bars, actions, basis_date=BASIS, calendar=calendar)
    assert len(qfq) == 960
    assert all(bar.adjust == ADJUST_FORWARD for bar in qfq)
    ratios = [h.close / q.close for h, q in zip(hfq, qfq)]
    assert max(ratios) - min(ratios) < 0.002 * sum(ratios) / len(ratios)


def test_missing_prev_trading_day_raw_raises(raw_bars, actions, calendar):
    """P0-4：003011 缺 2024-05-30（2024-05-31 事件的前一交易日）必须失败。

    改前会回退到 2024-05-29 的 15.16 计算；改后严格报错，禁止回退。
    """
    raw_without_prev = [bar for bar in raw_bars if bar.trade_date != date(2024, 5, 30)]
    by_date = {bar.trade_date: bar for bar in raw_bars}
    assert by_date[date(2024, 5, 29)].close == 15.16  # 旧逻辑会误用这一天
    assert by_date[date(2024, 5, 30)].close == 14.97

    with pytest.raises(FormulaError) as excinfo:
        compute_event_factors(
            raw_without_prev, actions, basis_date=BASIS, direction=ADJUST_FORWARD,
            calendar=calendar)
    message = str(excinfo.value)
    assert "2024-05-30" in message
    assert "禁止回退" in message
