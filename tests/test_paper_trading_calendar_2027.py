"""2027 官方交易日历测试。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from paper_trading.trading_calendar import (  # noqa: E402
    CalendarUnavailableError,
    is_trading_day,
    load_official_calendar,
    month_first_trading_dates,
    trading_day_status,
)


def test_calendar_sources_and_status():
    doc = load_official_calendar()
    assert doc["calendar_year"] == 2027
    sc = doc["sources"]["state_council"]
    assert sc["publish_date"] == "2026-11-05"
    assert "gov.cn" in sc["url"] and "2027" in sc["title"]
    assert "国办发明电〔2026〕10号" in sc["doc_no"]
    # 交易所 2027 年休市公告尚未发布：必须如实标“查不到”，不伪造
    for key in ("sse_2027", "szse_2027"):
        assert doc["sources"][key]["status"] == "查不到"
        assert doc["sources"][key]["checked_on"] == "2026-12-23"
    assert doc["counts"]["trading_days"] == 243
    for h in doc["holidays"]:
        assert h["source_url"] and h["publish_date"] == "2026-11-05"


@pytest.mark.parametrize("day,expected", [
    ("2027-01-04", True),   # 元旦后首个交易日
    ("2027-01-01", False),  # 元旦
    ("2027-01-31", False),  # 周日（调休上班，但周末休市）
    ("2027-02-05", False),  # 春节
    ("2027-02-08", False),  # 春节
    ("2027-02-13", False),  # 春节最后一天（周六）
    ("2027-02-15", True),   # 春节后周一
    ("2027-04-05", False),  # 清明
    ("2027-05-05", False),  # 劳动节
    ("2027-06-09", False),  # 端午
    ("2027-09-15", False),  # 中秋
    ("2027-10-01", False),  # 国庆
    ("2027-10-08", True),   # 国庆后首个交易日
    ("2027-12-31", True),   # 年末最后交易日
])
def test_is_trading_day_2027(day, expected):
    assert is_trading_day(day) is expected


def test_uncovered_year_marks_not_found():
    st = trading_day_status("2026-12-31")
    assert st["status"] == "查不到" and st["is_trading_day"] is None
    with pytest.raises(CalendarUnavailableError):
        is_trading_day("2026-12-31")


def test_month_first_uses_official_calendar():
    days = ["2027-01-01", "2027-01-04", "2027-01-05", "2027-02-01", "2027-02-02"]
    assert month_first_trading_dates(days, "2027-01-01") == ["2027-01-04", "2027-02-01"]
    # A 腿使用同一官方日历判定每月首个交易日
    from paper_trading.a_leg import ALeg
    from paper_trading.data_a import AMarketData
    cal = ["2026-12-31", "2027-01-04", "2027-01-05", "2027-02-01"]
    data = AMarketData.from_parts(calendar=cal, levels={}, cheapness={})
    leg = ALeg(data, start_date="2027-01-04", initial_build_date=None)
    assert leg.month_first == {"2027-01-04", "2027-02-01"}
