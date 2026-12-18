"""腾讯日线适配器测试（交叉校验源，用真实抓取样本）。"""

from __future__ import annotations

import datetime as dt

import pytest

from stockpassion.sources import tencent
from stockpassion.sources.base import SourceError

CODE = "600000.SH"


@pytest.fixture()
def bars(tencent_forward_text):
    return tencent.parse_payload(tencent_forward_text, code=CODE, adjust="forward")


def test_sample_size_and_range(bars):
    assert len(bars) == 242
    assert bars[0].trade_date == dt.date(2024, 1, 2)
    assert bars[-1].trade_date == dt.date(2024, 12, 31)


def test_field_order_is_open_close_high_low(bars):
    """腾讯行格式是 [日期, 开, 收, 高, 低, 量]，字段顺序错位会被此断言抓住。"""
    bar = bars[0]
    assert (bar.open, bar.close, bar.high, bar.low) == (5.479, 5.449, 5.499, 5.449)


def test_volume_converted_from_lots_to_shares(bars):
    # 源给 220667 手 → 换算 22,066,700 股。注意腾讯按整手取整，
    # 与同花顺逐股数据的差异容差见 test_reproducibility.py
    assert bars[0].volume == 22_066_700


def test_unavailable_fields_are_none(bars):
    assert bars[0].amount is None
    assert bars[0].turnover_rate is None
    assert bars[0].adj_factor is None


def test_url_building():
    url = tencent.url_for(CODE, "forward", dt.date(2024, 1, 1), dt.date(2024, 12, 31))
    assert "param=sh600000,day,2024-01-01,2024-12-31,320,qfq" in url
    raw_url = tencent.url_for(CODE, "raw", dt.date(2024, 1, 1), dt.date(2024, 12, 31))
    assert raw_url.endswith(",320,")
    with pytest.raises(SourceError):
        tencent.url_for(CODE, "sideways", dt.date(2024, 1, 1), dt.date(2024, 12, 31))


@pytest.mark.parametrize(
    "bad_text",
    [
        "not json",
        '{"code": 1}',
        '{"code": 0, "data": {}}',
        '{"code": 0, "data": {"sh600000": {"qfqday": [["2024-01-02", 1]]}}}',
    ],
)
def test_malformed_payload_raises(bad_text):
    with pytest.raises(SourceError):
        tencent.parse_payload(bad_text, code=CODE, adjust="forward")
