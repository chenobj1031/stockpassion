"""同花顺日线适配器测试：用真实抓取样本，不 mock 解析层。"""

from __future__ import annotations

import datetime as dt

import pytest

from stockpassion.sources import ths
from stockpassion.sources.base import SourceError

CODE = "600000.SH"


@pytest.fixture()
def forward_bars(ths_forward_text):
    return ths.parse_payload(ths_forward_text, code=CODE, adjust="forward")


@pytest.fixture()
def raw_bars(ths_raw_text):
    return ths.parse_payload(ths_raw_text, code=CODE, adjust="raw")


def test_parse_forward_sample_size_and_range(forward_bars):
    assert len(forward_bars) == 242
    assert forward_bars[0].trade_date == dt.date(2024, 1, 2)
    assert forward_bars[-1].trade_date == dt.date(2024, 12, 31)


def test_parse_forward_first_bar_exact_values(forward_bars):
    bar = forward_bars[0]
    assert bar.code == "600000.SH"
    assert bar.adjust == "forward"
    assert bar.source == "ths"
    assert (bar.open, bar.high, bar.low, bar.close) == (5.48, 5.50, 5.45, 5.45)
    assert bar.volume == 22_066_700  # 股
    assert bar.amount == 146_066_300.0  # 元
    assert bar.turnover_rate == 0.075  # %
    assert bar.adj_factor is None  # 来源不提供，查不到


def test_parse_raw_first_bar_exact_values(raw_bars):
    bar = raw_bars[0]
    assert bar.adjust == "raw"
    assert (bar.open, bar.high, bar.low, bar.close) == (6.63, 6.65, 6.60, 6.60)


def test_dates_sorted_and_unique(forward_bars):
    days = [bar.trade_date for bar in forward_bars]
    assert days == sorted(days)
    assert len(days) == len(set(days))


def test_raw_and_forward_share_dates_and_volume(forward_bars, raw_bars):
    """复权只改价格，不改日期、成交量、成交额、换手率。"""
    assert [b.trade_date for b in raw_bars] == [b.trade_date for b in forward_bars]
    assert [b.volume for b in raw_bars] == [b.volume for b in forward_bars]
    assert [b.amount for b in raw_bars] == [b.amount for b in forward_bars]
    assert [b.turnover_rate for b in raw_bars] == [b.turnover_rate for b in forward_bars]


def test_forward_prices_are_scaled_but_ordered_consistently(raw_bars, forward_bars):
    """前复权价必须整体低于不复权价（该票 2024 年有分红除权），且逐日同序。"""
    assert all(f.close < r.close for r, f in zip(raw_bars, forward_bars))
    assert all(f.high >= f.low for f in forward_bars)


def test_every_bar_satisfies_ohlc_invariant(forward_bars, raw_bars):
    for bar in list(forward_bars) + list(raw_bars):
        assert bar.high >= max(bar.open, bar.close)
        assert bar.low <= min(bar.open, bar.close)
        assert bar.volume is not None and bar.volume > 0
        assert bar.amount is not None and bar.amount > 0


@pytest.mark.parametrize(
    "bad_text",
    [
        "not a wrapped callback",
        "cb({invalid json})",
        'cb({"novalue": 1})',
        'cb({"data": "20240102,1.0,1.0"})',
        'cb({"data": "20240102,9.00,9.50,9.60,9.40,100,100.0,0.1"})',  # low > close
        'cb({"data": "20240102,9.00,9.50,9.10,9.40,100,100.0,0.1"})',  # high < close
        'cb({"data": "2024-01-02,9.0,9.5,9.1,9.4,100,100.0,0.1"})',  # 日期格式错
    ],
)
def test_malformed_payload_raises(bad_text):
    with pytest.raises(SourceError):
        ths.parse_payload(bad_text, code=CODE, adjust="forward")


def test_empty_year_returns_no_bars():
    assert ths.parse_payload('cb({"data": ""})', code=CODE, adjust="forward") == []


def test_url_building():
    assert (
        ths.url_for("600000.SH", "forward", 2024)
        == "https://d.10jqka.com.cn/v6/line/hs_600000/01/2024.js"
    )
    assert (
        ths.url_for("000001.SZ", "raw", 2023)
        == "https://d.10jqka.com.cn/v6/line/hs_000001/00/2023.js"
    )
    assert (
        ths.index_url_for("hs_1A0001", "forward", 2024)
        == "https://d.10jqka.com.cn/v6/line/hs_1A0001/01/2024.js"
    )
    with pytest.raises(SourceError):
        ths.url_for("600000.SH", "sideways", 2024)


def test_fetch_bars_filters_range_and_orders(ths_forward_text, ths_raw_text):
    """只替换传输层：年份 URL -> 真实样本文本，解析层仍走生产代码。"""
    payloads = {
        ths.url_for(CODE, "forward", 2024): ths_forward_text,
        ths.url_for(CODE, "raw", 2024): ths_raw_text,
    }
    calls: list[str] = []

    def fake_fetch(url: str) -> str:
        calls.append(url)
        if url not in payloads:
            raise AssertionError(f"未预期的抓取地址: {url}")
        return payloads[url]

    source = ths.ThsDailyBarSource(fetcher=fake_fetch)
    bars = source.fetch_bars(CODE, dt.date(2024, 3, 1), dt.date(2024, 3, 15), adjust="forward")

    assert calls == [ths.url_for(CODE, "forward", 2024)]
    assert bars, "区间内应至少有一根日线"
    assert bars[0].trade_date >= dt.date(2024, 3, 1)
    assert bars[-1].trade_date <= dt.date(2024, 3, 15)
    assert [b.trade_date for b in bars] == sorted(b.trade_date for b in bars)
    assert all(b.adjust == "forward" for b in bars)


def test_fetch_bars_rejects_duplicate_dates(ths_forward_text):
    """同一日期出现两次说明来源异常，必须报错而不是覆盖。"""
    duplicated = ths_forward_text.replace(
        '"data":"', '"data":"20240102,5.48,5.50,5.45,5.45,1,1.0,0.1;', 1)

    source = ths.ThsDailyBarSource(fetcher=lambda _: duplicated)
    with pytest.raises(SourceError) as excinfo:
        source.fetch_bars(CODE, dt.date(2024, 1, 1), dt.date(2024, 1, 31), adjust="forward")
    assert "重复" in str(excinfo.value)


def test_parse_payload_date_range_filters_before_validation(ths_raw_text):
    """0.js 全历史报文只取目标区间：区间外的脏行不应阻断目标区间。"""
    june = ths.parse_payload(
        ths_raw_text, code=CODE, adjust="raw",
        date_from=dt.date(2024, 6, 1), date_to=dt.date(2024, 6, 30))
    assert june
    assert all(dt.date(2024, 6, 1) <= bar.trade_date <= dt.date(2024, 6, 30) for bar in june)
    assert len(june) == 19  # 2024 年 6 月交易日数

    # 区间外放一条 OHLC 不自洽的历史脏行，区间内仍可正常解析
    body = ths_raw_text.replace(
        '"data":"',
        '"data":"20001016,7.65,7.82,7.65,7.83,2814100,0.00,,,,0;', 1)
    bars = ths.parse_payload(
        body, code=CODE, adjust="raw",
        date_from=dt.date(2024, 1, 1), date_to=dt.date(2024, 12, 31))
    assert len(bars) == 242


def test_parse_payload_can_drop_unstable_turnover(ths_raw_text):
    """0.js 的换手率列在请求间不稳定；include_turnover_rate=False 统一置 None。"""
    kept = ths.parse_payload(ths_raw_text, code=CODE, adjust="raw")
    dropped = ths.parse_payload(
        ths_raw_text, code=CODE, adjust="raw", include_turnover_rate=False)
    assert len(kept) == len(dropped) == 242
    assert any(bar.turnover_rate is not None for bar in kept)
    assert all(bar.turnover_rate is None for bar in dropped)
    for left, right in zip(kept, dropped):
        assert left.trade_date == right.trade_date
        assert (left.open, left.high, left.low, left.close) == (
            right.open, right.high, right.low, right.close)
        assert left.volume == right.volume
        assert left.amount == right.amount


def test_fetch_bars_treats_404_year_as_empty():
    """未上市年份返回 404：按空年份处理并继续其他年份，不当中断。"""
    from stockpassion.http import NotFoundError

    calls: list[str] = []

    def fake_fetch(url: str) -> str:
        calls.append(url)
        raise NotFoundError(f"HTTP 404: {url}")

    source = ths.ThsDailyBarSource(fetcher=fake_fetch)
    bars = source.fetch_bars(
        "688806.SH", dt.date(2024, 1, 1), dt.date(2025, 12, 31), adjust="forward")

    assert bars == []
    assert calls == [
        ths.url_for("688806.SH", "forward", 2024),
        ths.url_for("688806.SH", "forward", 2025),
    ]


def test_fetch_bars_rejects_reversed_range():
    source = ths.ThsDailyBarSource(fetcher=lambda _: pytest.fail("不应发起抓取"))
    with pytest.raises(ValueError):
        source.fetch_bars(CODE, dt.date(2024, 2, 1), dt.date(2024, 1, 1))


def test_fetch_bars_rejects_unsupported_adjust():
    source = ths.ThsDailyBarSource(fetcher=lambda _: pytest.fail("不应发起抓取"))
    with pytest.raises(SourceError):
        source.fetch_bars(CODE, dt.date(2024, 1, 1), dt.date(2024, 1, 31), adjust="sideways")


def test_fetch_bars_crosses_year_boundary(ths_forward_text):
    """跨年区间要分别请求两个年份；2025 年样本返回空数据时不得报错。"""
    calls: list[str] = []
    payloads = {
        ths.url_for(CODE, "forward", 2024): ths_forward_text,
        ths.url_for(CODE, "forward", 2025): 'cb({"data": ""})',
    }

    def fake_fetch(url: str) -> str:
        calls.append(url)
        return payloads[url]

    source = ths.ThsDailyBarSource(fetcher=fake_fetch)
    bars = source.fetch_bars(
        CODE, dt.date(2024, 12, 20), dt.date(2025, 1, 10), adjust="forward")

    assert calls == [
        ths.url_for(CODE, "forward", 2024),
        ths.url_for(CODE, "forward", 2025),
    ]
    assert bars[0].trade_date == dt.date(2024, 12, 20)
    assert bars[-1].trade_date == dt.date(2024, 12, 31)
