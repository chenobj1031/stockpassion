"""腾讯日线适配器测试（交叉校验源，用真实抓取样本）。"""

from __future__ import annotations

import datetime as dt
import json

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


def test_amount_parsed_from_row8_wan_to_yuan(tencent_proxy_600000_text):
    """真实腾讯样本 2024-01-02 的 row[8]=14606.63 万元 → 146,066,300 元。"""
    bars = tencent.parse_payload(tencent_proxy_600000_text, code=CODE, adjust="forward")
    by_date = {bar.trade_date: bar for bar in bars}
    bar = by_date[dt.date(2024, 1, 2)]
    assert bar.amount == 146_066_300.0
    assert bar.turnover_rate is None
    assert bar.adj_factor is None


def test_amount_missing_or_non_numeric_is_none_not_zero(tencent_forward_text):
    # 旧 6 列真实样本没有 row[8] -> None，不填 0
    old_bars = tencent.parse_payload(tencent_forward_text, code=CODE, adjust="forward")
    assert old_bars[0].amount is None

    def payload(amount_value):
        row = ["2024-01-02", "5.48", "5.45", "5.50", "5.45", "220667.00", {},
               "0.08", amount_value, ""]
        return json.dumps({"code": 0, "data": {"sh600000": {"qfqday": [row]}}})

    for bad in ("", "abc", None, "--"):
        parsed = tencent.parse_payload(payload(bad), code=CODE, adjust="forward")
        assert parsed[0].amount is None

    # 非数字清空后：amount 仍为 None，而不是 0.0
    assert tencent.parse_payload(payload(""), code=CODE, adjust="forward")[0].amount is not 0.0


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


def test_url_uses_proxy_host():
    """2026-12-19 起原端点 501（WAF），改用腾讯备用官方入口。"""
    url = tencent.url_for(CODE, "forward", dt.date(2024, 1, 1), dt.date(2024, 12, 31))
    assert url.startswith("https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get?")


def test_proxy_payload_600000_range_filter(tencent_proxy_600000_text):
    """备用接口按结束日期往前给 320 根（含 2023），source 层必须过滤回 2024。"""
    payloads = {
        tencent.url_for(CODE, "forward", dt.date(2024, 1, 1), dt.date(2024, 12, 31)):
            tencent_proxy_600000_text,
    }
    source = tencent.TencentDailyBarSource(fetcher=lambda url: payloads[url])
    bars = source.fetch_bars(CODE, dt.date(2024, 1, 1), dt.date(2024, 12, 31), adjust="forward")

    assert len(bars) == 242
    assert bars[0].trade_date == dt.date(2024, 1, 2)
    assert bars[-1].trade_date == dt.date(2024, 12, 31)
    first = bars[0]
    assert (first.open, first.close, first.high, first.low) == (5.48, 5.45, 5.50, 5.45)
    assert first.volume == 22_066_700  # 220667 手 × 100


def test_proxy_payload_688213_volume_is_already_shares(tencent_proxy_688213_text):
    """科创板 688：源成交量直接是股，不能再 ×100（实测 2024-10-09 = 18,821,658 股）。"""
    bars = tencent.parse_payload(tencent_proxy_688213_text, code="688213.SH", adjust="forward")
    by_date = {bar.trade_date: bar for bar in bars}
    bar = by_date[dt.date(2024, 10, 9)]
    assert bar.volume == 18_821_658
    # 同花顺同日也是 18,821,658 股（见 pilot 落库数据）
    assert bar.close == 68.70


def test_proxy_payload_003011_forward_one_tick_off(tencent_proxy_003011_text):
    """003011 实测：腾讯前复权整体比同花顺高 0.01 元，此处锁定该已知差异。"""
    bars = tencent.parse_payload(tencent_proxy_003011_text, code="003011.SZ", adjust="forward")
    by_date = {bar.trade_date: bar for bar in bars}
    bar = by_date[dt.date(2024, 1, 2)]
    assert bar.close == 20.01  # 同花顺前复权 20.00；两源不复权均为 21.50
    assert bar.volume == 1_645_100  # 16451 手 × 100（非科创板按手换算）
