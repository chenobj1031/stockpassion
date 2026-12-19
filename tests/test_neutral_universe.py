"""中性股票池可行性测试：成分日期边界、上市前/退市后不出现、ST 生效日。

只验证能从真实公告/日历核实的部分；不运行回测、不代表完整历史成分已获取。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from stockpassion.calendar import TradingCalendar
from stockpassion.research.neutral_universe import (
    IndexAdjustment,
    apply_adjustments,
    eligible_codes_on,
    is_listed_on,
    risk_warning_on,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"
SAMPLE = FIXTURE_DIR / "neutral_universe_sample_202512.json"
CALENDAR = FIXTURE_DIR / "calendar_ths_1A0001_2023_2026.json"


def load_sample() -> dict:
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


def build_adjustments(payload: dict) -> list[IndexAdjustment]:
    return [
        IndexAdjustment(
            index_code=item["index_code"],
            effective_date=date.fromisoformat(item["effective_date"]),
            added=tuple(item["added"]),
            removed=tuple(item["removed"]),
            source=item.get("source"),
            note=item.get("note"),
        )
        for item in payload["adjustments"]
    ]


def test_index_membership_effective_date_boundary():
    payload = load_sample()
    base = payload["sample_base_members"]
    adjustments = build_adjustments(payload)

    # 2025-12-12 收市后生效 → 2025-12-12 仍是旧名单，2025-12-15 起新名单
    before = date(2025, 12, 12)
    after = date(2025, 12, 15)
    csi300_before = apply_adjustments(base["000300.SH"], adjustments, "000300.SH", before)
    csi300_after = apply_adjustments(base["000300.SH"], adjustments, "000300.SH", after)
    assert "000800" in csi300_before and "002384" not in csi300_before
    assert "000800" not in csi300_after and "002384" in csi300_after
    csi500_before = apply_adjustments(base["000905.SH"], adjustments, "000905.SH", before)
    csi500_after = apply_adjustments(base["000905.SH"], adjustments, "000905.SH", after)
    assert "000066" in csi500_before and "000088" not in csi500_before
    assert "000066" not in csi500_after and "000088" in csi500_after

    # 2026-10-19 临时调整（退市日）：10-16 旧名单，10-19 起换入/换出
    day_before = date(2026, 10, 16)
    day_of = date(2026, 10, 19)
    assert "601059" in apply_adjustments(base["000300.SH"], adjustments, "000300.SH", day_before)
    assert "002294" not in apply_adjustments(base["000300.SH"], adjustments, "000300.SH", day_before)
    assert "601059" not in apply_adjustments(base["000300.SH"], adjustments, "000300.SH", day_of)
    assert "002294" in apply_adjustments(base["000300.SH"], adjustments, "000300.SH", day_of)
    assert "601198" in apply_adjustments(base["000905.SH"], adjustments, "000905.SH", day_before)
    assert "601198" not in apply_adjustments(base["000905.SH"], adjustments, "000905.SH", day_of)
    assert "603083" in apply_adjustments(base["000905.SH"], adjustments, "000905.SH", day_of)


def test_listing_before_after_not_included():
    payload = load_sample()
    listing = date.fromisoformat(payload["listing_dates"]["688458"])
    assert listing == date(2023, 5, 22)
    assert not is_listed_on(date(2023, 5, 19), listing)
    assert is_listed_on(date(2023, 5, 22), listing)
    # 即使因任何原因被放进成分集合，上市前也不进入可交易域
    members = frozenset({"688458", "000800"})
    listings = {
        "688458": listing,
        "000800": date.fromisoformat(payload["listing_dates"]["000800"]),
    }
    before = eligible_codes_on(members, date(2023, 5, 19), listings)
    on_day = eligible_codes_on(members, date(2023, 5, 22), listings)
    assert before == frozenset({"000800"})
    assert on_day == frozenset({"688458", "000800"})


def test_delisting_after_not_included():
    payload = load_sample()
    delisting = {
        code: date.fromisoformat(day)
        for code, day in payload["delisting_dates"].items()
    }
    assert delisting["601059"] == delisting["601198"] == date(2026, 10, 19)
    listings = {code: date(1990, 1, 1) for code in ("601059", "601198", "000800")}
    # 退市前最后一个交易日 2026-10-16 仍在；终止上市首日 2026-10-19 起不再出现
    assert is_listed_on(date(2026, 10, 16), listings["601059"], delisting["601059"])
    assert not is_listed_on(date(2026, 10, 19), listings["601059"], delisting["601059"])
    members = frozenset({"601059", "601198", "000800"})
    before = eligible_codes_on(members, date(2026, 10, 16), listings, delisting)
    after = eligible_codes_on(members, date(2026, 10, 19), listings, delisting)
    assert "601059" in before and "601198" in before
    assert "601059" not in after and "601198" not in after
    assert "000800" in after


def test_st_effective_dates_not_inferred_from_name():
    payload = load_sample()
    entries_002198 = [(date.fromisoformat(d), st) for d, st in payload["risk_status"]["002198"]]
    assert not risk_warning_on(entries_002198, date(2026, 4, 28))
    assert not risk_warning_on(entries_002198, date(2026, 5, 5))
    assert risk_warning_on(entries_002198, date(2026, 5, 6))
    entries_600287 = [(date.fromisoformat(d), st) for d, st in payload["risk_status"]["600287"]]
    assert not risk_warning_on(entries_600287, date(2024, 7, 8))
    assert risk_warning_on(entries_600287, date(2024, 7, 9))
    assert risk_warning_on(entries_600287, date(2025, 7, 15))
    assert not risk_warning_on(entries_600287, date(2025, 7, 16))
    # 函数没有任何“当前简称”输入：不会用 2026 年名称倒推历史
    assert not risk_warning_on([], date(2026, 4, 28))


def test_regular_adjustment_schedule_effective_next_trading_day():
    payload = load_sample()
    calendar = TradingCalendar.from_json(CALENDAR)
    days = calendar.trading_days(date(2023, 1, 3), date(2026, 12, 18))
    day_set = set(days)
    rows = payload["regular_adjustments_2023_2026"]
    assert len(rows) == 8
    for row in rows:
        close = date.fromisoformat(row["effective_close"])
        effective = date.fromisoformat(row["effective_trading_day"])
        assert close in day_set and effective in day_set
        idx = days.index(close)
        assert days[idx + 1] == effective  # 收市后生效 → 下一交易日
        assert row["csi500_changes"] == 50
        assert 7 <= row["csi300_changes"] <= 30
