"""复权公式单元测试（合成算例，不依赖外部数据）。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from stockpassion.adjust import (
    FORMULA_VERSION,
    FormulaError,
    compute_event_factors,
    compute_hfq,
    compute_qfq,
    ex_rights_reference_price,
    round_price,
)
from stockpassion.models import (
    ACTION_BONUS_SHARE,
    ACTION_CASH_DIVIDEND,
    ACTION_RIGHTS_ISSUE,
    ACTION_TRANSFER_SHARE,
    ADJUST_BACKWARD,
    ADJUST_FORWARD,
    ADJUST_RAW,
    CorporateAction,
    CorporateActionValidationError,
    DailyBar,
)

CODE = "000001.SZ"


def make_bar(day: date, close: float, *, code: str = CODE) -> DailyBar:
    return DailyBar(
        code=code,
        trade_date=day,
        open=close,
        high=close + 0.10,
        low=close - 0.10,
        close=close,
        volume=1000,
        amount=1000.0,
        turnover_rate=0.1,
        adjust=ADJUST_RAW,
        source="test",
    )


def make_action(day: date, **kwargs) -> CorporateAction:
    action_type = kwargs.pop("action_type")
    return CorporateAction(
        code=kwargs.pop("code", CODE),
        ex_date=day,
        action_type=action_type,
        announcement_id="TEST-1",
        announcement_source="test",
        **kwargs,
    )


def cash(day: date, amount: float, **kwargs) -> CorporateAction:
    return make_action(
        day, action_type=ACTION_CASH_DIVIDEND, cash_dividend_per_share=amount, **kwargs)


def bonus(day: date, ratio: float, **kwargs) -> CorporateAction:
    return make_action(day, action_type=ACTION_BONUS_SHARE, share_ratio=ratio, **kwargs)


def transfer(day: date, ratio: float, **kwargs) -> CorporateAction:
    return make_action(day, action_type=ACTION_TRANSFER_SHARE, share_ratio=ratio, **kwargs)


def rights(day: date, price: float, ratio: float, **kwargs) -> CorporateAction:
    return make_action(
        day, action_type=ACTION_RIGHTS_ISSUE, rights_price=price, rights_ratio=ratio, **kwargs)


def closes(bars) -> list[float]:
    return [bar.close for bar in bars]


def test_round_price_uses_half_up():
    assert round_price(Decimal("9.025")) == Decimal("9.03")
    assert round_price(Decimal("9.015")) == Decimal("9.02")
    assert round_price(Decimal("9.024")) == Decimal("9.02")
    assert round_price(Decimal("9.026")) == Decimal("9.03")


def test_no_actions_is_identity():
    bars = [
        make_bar(date(2024, 1, 2), 10.00),
        make_bar(date(2024, 1, 3), 10.50),
        make_bar(date(2024, 1, 4), 10.20),
    ]
    qfq = compute_qfq(bars, [], basis_date=date(2024, 1, 4))
    assert closes(qfq) == [10.00, 10.50, 10.20]
    assert all(bar.adjust == ADJUST_FORWARD for bar in qfq)
    assert all(bar.basis_date == date(2024, 1, 4) for bar in qfq)
    assert all(bar.formula_version == FORMULA_VERSION for bar in qfq)

    hfq = compute_hfq(bars, [], basis_date=date(2024, 1, 2))
    assert closes(hfq) == [10.00, 10.50, 10.20]
    assert all(bar.adjust == ADJUST_BACKWARD for bar in hfq)


def test_single_cash_dividend_qfq_and_hfq():
    bars = [
        make_bar(date(2024, 5, 29), 9.50),
        make_bar(date(2024, 5, 30), 10.00),
        make_bar(date(2024, 5, 31), 9.50),
        make_bar(date(2024, 6, 3), 9.60),
    ]
    actions = [cash(date(2024, 5, 31), 0.50)]
    # 因子 = (10.00 - 0.50) / 10.00 = 0.95
    qfq = compute_qfq(bars, actions, basis_date=date(2024, 6, 3))
    # 05-29: 9.50*0.95=9.025 -> 9.03（半进位）；05-30: 9.50；除权日及之后不乘因子
    assert closes(qfq) == [9.03, 9.50, 9.50, 9.60]
    # 基准日当天 qfq == raw
    assert qfq[-1].close == 9.60

    hfq = compute_hfq(bars, actions, basis_date=date(2024, 5, 30))
    # 05-31: 9.50/0.95=10.00；06-03: 9.60/0.95=10.1053 -> 10.11
    assert closes(hfq) == [10.00, 10.00, 10.11]
    assert hfq[0].close == bars[1].close  # 基准日 hfq == raw


def test_transfer_share_formula():
    bars = [
        make_bar(date(2024, 6, 3), 10.00),
        make_bar(date(2024, 6, 4), 6.70),
        make_bar(date(2024, 6, 5), 6.80),
    ]
    actions = [transfer(date(2024, 6, 4), 0.5)]  # 每股转增 0.5 股
    factors = compute_event_factors(
        bars, actions, basis_date=date(2024, 6, 5), direction=ADJUST_FORWARD)
    assert len(factors) == 1
    assert factors[0].ex_rights_reference == pytest.approx(Decimal("6.6666666667"), abs=Decimal("1e-9"))
    assert factors[0].factor == pytest.approx(Decimal("0.6666666667"), abs=Decimal("1e-9"))

    qfq = compute_qfq(bars, actions, basis_date=date(2024, 6, 5))
    assert closes(qfq) == [6.67, 6.70, 6.80]
    hfq = compute_hfq(bars, actions, basis_date=date(2024, 6, 3))
    assert closes(hfq) == [10.00, 10.05, 10.20]


def test_bonus_share_with_cash():
    bars = [
        make_bar(date(2024, 6, 3), 10.00),
        make_bar(date(2024, 6, 4), 6.70),
    ]
    actions = [
        cash(date(2024, 6, 4), 0.20),
        bonus(date(2024, 6, 4), 0.45),
    ]
    # 同一除权日合并：ex_ref = (10 - 0.20) / (1 + 0.45) = 6.75862069
    factors = compute_event_factors(
        bars, actions, basis_date=date(2024, 6, 4), direction=ADJUST_FORWARD)
    assert len(factors) == 1  # 同日现金+送股合并为一个事件
    assert factors[0].ex_rights_reference == pytest.approx(Decimal("6.75862069"), abs=Decimal("1e-8"))
    qfq = compute_qfq(bars, actions, basis_date=date(2024, 6, 4))
    assert qfq[0].close == 6.76  # 10 * 6.75862069/10 -> 6.76
    assert qfq[1].close == 6.70  # 除权日不乘因子


def test_rights_issue_formula():
    bars = [
        make_bar(date(2024, 6, 3), 10.00),
        make_bar(date(2024, 6, 4), 8.90),
    ]
    actions = [rights(date(2024, 6, 4), 5.0, 0.3)]
    # ex_ref = (10 + 5*0.3) / (1 + 0.3) = 11.5 / 1.3 = 8.846153846
    factors = compute_event_factors(
        bars, actions, basis_date=date(2024, 6, 4), direction=ADJUST_FORWARD)
    assert factors[0].ex_rights_reference == pytest.approx(Decimal("8.846153846"), abs=Decimal("1e-8"))
    assert factors[0].factor == pytest.approx(Decimal("0.8846153846"), abs=Decimal("1e-9"))

    qfq = compute_qfq(bars, actions, basis_date=date(2024, 6, 4))
    assert qfq[0].close == 8.85
    hfq = compute_hfq(bars, actions, basis_date=date(2024, 6, 3))
    assert hfq[1].close == 10.06  # 8.90 / 0.8846153846 = 10.0609


def test_combined_cash_bonus_transfer_rights():
    prev_close = Decimal("20")
    reference = ex_rights_reference_price(
        prev_close,
        cash_dividend_per_share=Decimal("0.50"),
        share_ratio=Decimal("0.30"),  # 送 0.10 + 转 0.20
        rights_price=Decimal("8"),
        rights_ratio=Decimal("0.30"),
    )
    # (20 - 0.5 + 8*0.3) / (1 + 0.1 + 0.2 + 0.3) = 21.9 / 1.6 = 13.6875
    assert reference == Decimal("13.6875")


def test_multi_event_accumulation_is_multiplicative():
    bars = [
        make_bar(date(2024, 1, 2), 30.00),
        make_bar(date(2024, 5, 30), 20.00),
        make_bar(date(2024, 5, 31), 19.50),
        make_bar(date(2024, 11, 29), 10.00),
        make_bar(date(2024, 12, 2), 9.70),
        make_bar(date(2024, 12, 3), 9.80),
    ]
    actions = [
        cash(date(2024, 5, 31), 0.50),  # f1 = 19.5/20 = 0.975
        cash(date(2024, 12, 2), 0.30),  # f2 = 9.7/10 = 0.97
    ]
    qfq = compute_qfq(bars, actions, basis_date=date(2024, 12, 3))
    by_date = {bar.trade_date: bar for bar in qfq}
    # 30 * 0.975 * 0.97 = 28.3725 -> 28.37；减法口径会是 30 - 0.8 = 29.20
    assert by_date[date(2024, 1, 2)].close == 28.37
    assert by_date[date(2024, 1, 2)].close != 29.20
    # 05-31 除权日：只受后面的事件影响：19.50 * 0.97 = 18.915 -> 18.92
    assert by_date[date(2024, 5, 31)].close == 18.92
    assert by_date[date(2024, 12, 2)].close == 9.70
    assert by_date[date(2024, 12, 3)].close == 9.80

    hfq = compute_hfq(bars, actions, basis_date=date(2024, 1, 2))
    hfq_by_date = {bar.trade_date: bar for bar in hfq}
    assert hfq_by_date[date(2024, 1, 2)].close == 30.00
    assert hfq_by_date[date(2024, 5, 31)].close == 20.00  # 19.50 / 0.975
    assert hfq_by_date[date(2024, 12, 2)].close == 10.26  # 9.70 / (0.975*0.97)


def test_basis_date_controls_which_events_apply():
    bars = [
        make_bar(date(2024, 6, 3), 10.00),
        make_bar(date(2024, 6, 4), 6.70),
        make_bar(date(2024, 6, 5), 6.80),
    ]
    actions = [transfer(date(2024, 6, 4), 0.5)]

    # 前复权基准日 06-03：只输出到基准日；除权日在基准日之后，不纳入 -> 等于 raw
    qfq_before = compute_qfq(bars, actions, basis_date=date(2024, 6, 3))
    assert closes(qfq_before) == [10.00]
    # 前复权基准日 06-05：纳入事件
    qfq_after = compute_qfq(bars, actions, basis_date=date(2024, 6, 5))
    assert closes(qfq_after) == [6.67, 6.70, 6.80]

    # 后复权基准日 06-03：纳入事件
    hfq_before = compute_hfq(bars, actions, basis_date=date(2024, 6, 3))
    assert closes(hfq_before) == [10.00, 10.05, 10.20]
    # 后复权基准日 06-04（恰为除权日）：事件在基准日当天，不再调整
    hfq_on_ex = compute_hfq(bars, actions, basis_date=date(2024, 6, 4))
    assert closes(hfq_on_ex) == [6.70, 6.80]


def test_qfq_and_hfq_are_consistent():
    """同一组事件下，hfq(t)/qfq(t) 应恒定（只差四舍五入误差）。"""
    bars = [
        make_bar(date(2024, 1, 2), 30.00),
        make_bar(date(2024, 5, 30), 20.00),
        make_bar(date(2024, 5, 31), 19.50),
        make_bar(date(2024, 11, 29), 10.00),
        make_bar(date(2024, 12, 2), 9.70),
        make_bar(date(2024, 12, 3), 9.80),
    ]
    actions = [
        cash(date(2024, 5, 31), 0.50),
        cash(date(2024, 12, 2), 0.30),
    ]
    qfq = compute_qfq(bars, actions, basis_date=date(2024, 12, 3))
    hfq = compute_hfq(bars, actions, basis_date=date(2024, 1, 2))
    ratios = [h.close / q.close for h, q in zip(hfq, qfq)]
    assert max(ratios) - min(ratios) < 0.002 * sum(ratios) / len(ratios)


def test_missing_prev_close_raises():
    bars = [make_bar(date(2024, 1, 2), 10.00), make_bar(date(2024, 1, 3), 9.50)]
    actions = [cash(date(2024, 1, 2), 0.50)]
    with pytest.raises(FormulaError) as excinfo:
        compute_hfq(bars, actions, basis_date=date(2024, 1, 1))
    assert "前收盘价" in str(excinfo.value)


def test_basis_out_of_range_raises():
    bars = [make_bar(date(2024, 1, 2), 10.00), make_bar(date(2024, 1, 3), 9.50)]
    with pytest.raises(FormulaError):
        compute_qfq(bars, [], basis_date=date(2024, 1, 1))
    with pytest.raises(FormulaError):
        compute_hfq(bars, [], basis_date=date(2024, 1, 4))


def test_invalid_inputs_raise():
    bars = [make_bar(date(2024, 1, 2), 10.00)]
    with pytest.raises(FormulaError):
        compute_qfq([], [], basis_date=date(2024, 1, 2))
    with pytest.raises(FormulaError):
        compute_qfq(
            [make_bar(date(2024, 1, 2), 10.00, code="000002.SZ")],
            [cash(date(2024, 1, 3), 0.5)],
            basis_date=date(2024, 1, 3),
        )
    with pytest.raises(FormulaError):
        compute_qfq(
            [make_bar(date(2024, 1, 2), 10.00), make_bar(date(2024, 1, 2), 10.10)],
            [],
            basis_date=date(2024, 1, 2),
        )
    with pytest.raises(FormulaError):
        ex_rights_reference_price(Decimal("10"), cash_dividend_per_share=Decimal("-1"))
    with pytest.raises(CorporateActionValidationError):
        cash(date(2024, 1, 2), -0.1).validate()
    with pytest.raises(CorporateActionValidationError):
        make_action(date(2024, 1, 2), action_type=ACTION_BONUS_SHARE).validate()
    with pytest.raises(CorporateActionValidationError):
        make_action(date(2024, 1, 2), action_type=ACTION_RIGHTS_ISSUE, rights_price=5.0).validate()
