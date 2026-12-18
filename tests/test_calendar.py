"""交易日历测试。

预期值全部来自真实指数日线（见 tests/fixtures/calendar_ths_1A0001_2023_2026.json），
不是手写假期表，因此断言可被真实休市事实证伪。
"""

from __future__ import annotations

import datetime as dt

import pytest

from stockpassion.calendar import CalendarCoverageError, TradingCalendar


@pytest.fixture()
def calendar(calendar_path) -> TradingCalendar:
    return TradingCalendar.from_json(calendar_path)


def test_coverage_and_size(calendar, calendar_payload):
    assert len(calendar) == calendar_payload["count"] == 960
    assert calendar.coverage == (dt.date(2023, 1, 3), dt.date(2026, 12, 18))


def test_days_are_sorted_and_unique(calendar):
    days = calendar.days()
    assert list(days) == sorted(days)
    assert len(days) == len(set(days))


def test_2024_trading_day_count(calendar):
    days = calendar.trading_days(dt.date(2024, 1, 1), dt.date(2024, 12, 31))
    assert len(days) == 242
    assert days[0] == dt.date(2024, 1, 2)
    assert days[-1] == dt.date(2024, 12, 31)


@pytest.mark.parametrize(
    "day",
    [
        "2024-01-02",  # 元旦后首个交易日
        "2024-02-08",  # 春节前最后交易日
        "2024-02-19",  # 春节后首个交易日
        "2024-06-07",  # 端午前最后交易日
        "2024-10-08",  # 国庆后首个交易日
        "2025-01-02",
        "2026-12-18",  # 抓取当日
    ],
)
def test_known_trading_days(calendar, day):
    assert calendar.is_trading_day(dt.date.fromisoformat(day)) is True


@pytest.mark.parametrize(
    "day",
    [
        "2024-01-06",  # 周六
        "2024-02-09",  # 除夕起休市
        "2024-02-12",  # 春节
        "2024-02-16",
        "2024-04-04",  # 清明
        "2024-05-01",  # 劳动节
        "2024-06-10",  # 端午
        "2024-09-17",  # 中秋
        "2024-10-01",  # 国庆
        "2024-10-07",
        "2025-01-01",  # 元旦
        "2026-10-01",
    ],
)
def test_known_holidays_are_not_trading_days(calendar, day):
    assert calendar.is_trading_day(dt.date.fromisoformat(day)) is False


def test_next_trading_day_skips_spring_festival(calendar):
    assert calendar.next_trading_day(dt.date(2024, 2, 8)) == dt.date(2024, 2, 19)


def test_prev_trading_day_skips_spring_festival(calendar):
    assert calendar.prev_trading_day(dt.date(2024, 2, 19)) == dt.date(2024, 2, 8)


def test_next_and_prev_from_holiday_inside_break(calendar):
    """假期中间查询，前后交易日都应跨过整个休市区间。"""
    inside = dt.date(2024, 10, 3)
    assert calendar.next_trading_day(inside) == dt.date(2024, 10, 8)
    assert calendar.prev_trading_day(inside) == dt.date(2024, 9, 30)


def test_inclusive_flag(calendar):
    trading_day = dt.date(2024, 6, 7)
    assert calendar.next_trading_day(trading_day, inclusive=True) == trading_day
    assert calendar.prev_trading_day(trading_day, inclusive=True) == trading_day
    assert calendar.next_trading_day(trading_day, inclusive=False) > trading_day
    assert calendar.prev_trading_day(trading_day, inclusive=False) < trading_day


def test_coverage_errors_are_explicit(calendar):
    before = dt.date(2022, 12, 30)
    after = dt.date(2026, 12, 19)
    with pytest.raises(CalendarCoverageError):
        calendar.is_trading_day(before)
    with pytest.raises(CalendarCoverageError):
        calendar.is_trading_day(after)
    with pytest.raises(CalendarCoverageError):
        calendar.next_trading_day(dt.date(2026, 12, 18))
    with pytest.raises(CalendarCoverageError):
        calendar.prev_trading_day(dt.date(2023, 1, 3))
    with pytest.raises(CalendarCoverageError):
        calendar.trading_days(before, dt.date(2024, 1, 5))
    with pytest.raises(CalendarCoverageError):
        calendar.trading_days(dt.date(2024, 1, 5), after)


def test_trading_days_bounds_are_inclusive(calendar):
    days = calendar.trading_days(dt.date(2024, 1, 2), dt.date(2024, 1, 5))
    assert days == (
        dt.date(2024, 1, 2),
        dt.date(2024, 1, 3),
        dt.date(2024, 1, 4),
        dt.date(2024, 1, 5),
    )


def test_empty_and_bad_ranges(calendar):
    with pytest.raises(ValueError):
        calendar.trading_days(dt.date(2024, 1, 5), dt.date(2024, 1, 2))
    with pytest.raises(ValueError):
        TradingCalendar.from_dates([], source="x")


def test_json_roundtrip(calendar, tmp_path):
    target = tmp_path / "calendar.json"
    calendar.save(target)
    reloaded = TradingCalendar.from_json(target)
    assert reloaded.days() == calendar.days()
    assert reloaded.coverage == calendar.coverage
    assert reloaded.source == calendar.source
    assert reloaded.fetched_on == calendar.fetched_on
