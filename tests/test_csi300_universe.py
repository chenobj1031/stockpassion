"""Stage N1：沪深300 point-in-time 成分、上市退市、ST 生效史表测试（离线，真实公告数据）。

只验证已提交的真实锚点/调整公告/上市退市/风险警示数据；不跑回测、不采公司行为。
"""

from __future__ import annotations

import importlib.util
import json
from datetime import date
from pathlib import Path

import pytest

from stockpassion import db
from stockpassion.calendar import TradingCalendar
from stockpassion.research.neutral_universe import risk_warning_on

ROOT = Path(__file__).resolve().parents[1]
PILOT = ROOT / "pilot"
CALENDAR = ROOT / "tests" / "fixtures" / "calendar_ths_1A0001_2023_2026.json"

_spec = importlib.util.spec_from_file_location(
    "build_csi300_universe", ROOT / "scripts" / "build_csi300_universe.py")
builder = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(builder)


def load_json(name: str) -> dict:
    return json.loads((PILOT / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("csi300")
    conn = db.connect(tmp / "csi300.db")
    db.init_db(conn)
    calendar = TradingCalendar.from_json(CALENDAR)
    db.save_trading_days(conn, calendar)
    days = list(calendar.trading_days(date(2023, 1, 3), date(2026, 12, 18)))
    summary = builder.build_universe(
        conn, days,
        load_json("csi300_anchor_20261218.json"),
        load_json("csi300_adjustments_2023_2026.json"),
        load_json("csi300_stock_life_20261218.json"),
        load_json("csi300_risk_status_20261218.json"),
    )
    yield conn, summary, days
    conn.close()


def members_on(conn, day: str) -> set[str]:
    return set(db.query_index_membership(conn, trade_date=day))


def test_daily_300_no_duplicates(built):
    conn, summary, days = built
    dates = db.index_membership_dates(conn, "000300.SH")
    assert len(dates) == 960 == len(days)
    assert dates[0] == "2023-01-03" and dates[-1] == "2026-12-18"
    for day in dates:
        codes = db.query_index_membership(conn, trade_date=day)
        assert len(codes) == 300, day
        assert len(set(codes)) == 300, day
    assert summary["membership_rows"] == 288_000
    assert summary["daily_count_min"] == summary["daily_count_max"] == 300
    assert summary["checks"]["daily_300"] is True
    assert summary["checks"]["no_duplicates"] is True


def test_membership_effective_date_boundary_and_sample_dates(built):
    conn, summary, _ = built
    adjustments = load_json("csi300_adjustments_2023_2026.json")["adjustments"]
    # 逐条核对每个调整：生效日前一交易日旧名单，生效日新名单
    for adj in adjustments:
        eff = date.fromisoformat(adj["effective_date"])
        before_days = [d for d in db.index_membership_dates(conn) if d < adj["effective_date"]]
        before = members_on(conn, before_days[-1])
        after = members_on(conn, adj["effective_date"])
        removed = set(adj["removed"])
        added = set(adj["added"])
        assert removed <= before and not (removed & after), adj["announcement_id"]
        assert added <= after and not (added & before), adj["announcement_id"]
        assert (before - removed) == (after - added)
        assert len(before) == len(after) == 300

    # 抽样日期逐只核对（公告原文）
    # 2024-06-17 定期调整（公告 15267，更换 12 只）
    before = members_on(conn, "2024-06-14")
    after = members_on(conn, "2024-06-17")
    assert "000069.SZ" in before and "000069.SZ" not in after
    assert "000807.SZ" not in before and "000807.SZ" in after
    assert "000877.SZ" in before and "000877.SZ" not in after
    assert "001965.SZ" not in before and "001965.SZ" in after
    # 2025-12-15 定期调整（公告 3006000，更换 11 只）
    before = members_on(conn, "2025-12-12")
    after = members_on(conn, "2025-12-15")
    assert "000800.SZ" in before and "000800.SZ" not in after
    assert "002384.SZ" not in before and "002384.SZ" in after
    assert "688599.SH" in before and "688599.SH" not in after
    assert "603893.SH" not in before and "603893.SH" in after
    # 2026-10-19 临时调整（公告 3006227，信达证券退市日起）
    before = members_on(conn, "2026-10-16")
    after = members_on(conn, "2026-10-19")
    assert "601059.SH" in before and "601059.SH" not in after
    assert "002294.SZ" not in before and "002294.SZ" in after
    assert len(before) == len(after) == 300


def test_anchor_consistency_and_reverse_reconstruction(built):
    conn, summary, days = built
    anchor = load_json("csi300_anchor_20261218.json")
    anchor_codes = {row["code"] for row in anchor["rows"]}
    assert len(anchor_codes) == 300
    assert members_on(conn, "2026-12-18") == anchor_codes

    adjustments = load_json("csi300_adjustments_2023_2026.json")["adjustments"]
    # 倒推：从 2026-12-18 锚点逆序撤销全部调整，应得到 2023-01-03 名单
    members = set(anchor_codes)
    for adj in sorted(adjustments, key=lambda x: x["effective_date"], reverse=True):
        added = set(adj["added"]); removed = set(adj["removed"])
        assert added <= members and not (removed & members), adj["announcement_id"]
        members = (members - added) | removed
        assert len(members) == 300
    assert members == members_on(conn, "2023-01-03")

    # 每次定期调整数量与公告一致（8 次），临时调整各 1 只
    regular = [a for a in adjustments if a["event_type"] == "regular"]
    temporary = [a for a in adjustments if a["event_type"] == "temporary"]
    assert [len(a["removed"]) for a in regular] == [9, 14, 12, 16, 7, 11, 19, 30]
    assert all(len(a["removed"]) == len(a["added"]) for a in adjustments)
    assert [len(a["removed"]) for a in temporary] == [1, 1, 1]
    assert summary["adjustments"]["risk_warning_removals"] == 0


def test_no_member_before_listing(built):
    conn, summary, days = built
    life = {item["code"]: item for item in load_json("csi300_stock_life_20261218.json")["stocks"]}
    dates = db.index_membership_dates(conn)
    members_by_day = {d: set(db.query_index_membership(conn, trade_date=d)) for d in dates}
    for d in dates:
        day = date.fromisoformat(d)
        for code in members_by_day[d]:
            assert date.fromisoformat(life[code]["listing_date"]) <= day, (d, code)
    # 晚上市示例：688506 上市日 2023-01-06，2023-01-05 不得出现
    assert life["688506.SH"]["listing_date"] == "2023-01-06"
    assert "688506.SH" not in members_by_day["2023-01-05"]
    first_member_day = next(d for d in dates if "688506.SH" in members_by_day[d])
    assert first_member_day >= "2023-01-06"
    assert summary["checks"]["no_pre_listing"] is True


def test_no_member_after_delisting_and_life_table(built):
    conn, summary, _ = built
    life = {item["code"]: item for item in db.query_stock_life(conn)}
    # 3 只退市成分股：退市前仍是成分，退市日及之后不再出现
    assert life["600837.SH"]["delisting_date"] == "2025-03-04"
    assert "600837.SH" in members_on(conn, "2025-03-03")
    assert "600837.SH" not in members_on(conn, "2025-03-04")
    assert life["601989.SH"]["delisting_date"] == "2025-09-05"
    assert "601989.SH" in members_on(conn, "2025-09-04")
    assert "601989.SH" not in members_on(conn, "2025-09-05")
    assert life["601059.SH"]["delisting_date"] == "2026-10-19"
    assert "601059.SH" in members_on(conn, "2026-10-16")
    assert "601059.SH" not in members_on(conn, "2026-10-19")
    for code in ("600837.SH", "601989.SH", "601059.SH"):
        assert life[code]["price_data_available"] == 0
        assert life[code]["backtest_eligibility"] == "exclude_entire_stock_missing_history"
        assert life[code]["price_data_note"] == "同花顺 00/0.js 返回空；腾讯/新浪可取至停牌前最后交易日；按用户选择整只剔除并披露，不代表历史行情不存在。"
        assert life[code]["eligibility_reason"] == "同花顺源缺失、按约定剔除"
        assert "主动终止上市" in life[code]["delisting_reason"]
    assert set(summary["price_data_unavailable"]) == {"600837.SH", "601989.SH", "601059.SH"}
    assert summary["checks"]["no_post_delisting"] is True


def test_st_effective_dates_and_sampling(built):
    conn, summary, _ = built
    # 抽样 600287 / 600337 / 002198（非沪深300成分，保留为 ST 抽样核对样本）
    entries_600287 = [(e.effective_date, e.is_st) for e in db.query_risk_status(conn, code="600287.SH")]
    assert entries_600287 == [(date(2024, 7, 9), True), (date(2025, 7, 16), False)]
    assert not risk_warning_on(entries_600287, date(2024, 7, 8))
    assert risk_warning_on(entries_600287, date(2024, 7, 9))
    assert risk_warning_on(entries_600287, date(2025, 7, 15))
    assert not risk_warning_on(entries_600287, date(2025, 7, 16))

    entries_600337 = [(e.effective_date, e.is_st) for e in db.query_risk_status(conn, code="600337.SH")]
    assert entries_600337 == [(date(2026, 5, 6), True)]
    assert not risk_warning_on(entries_600337, date(2026, 5, 5))
    assert risk_warning_on(entries_600337, date(2026, 5, 6))

    entries_002198 = [(e.effective_date, e.is_st) for e in db.query_risk_status(conn, code="002198.SZ")]
    assert entries_002198 == [(date(2026, 5, 6), True)]
    assert not risk_warning_on(entries_002198, date(2026, 4, 28))
    assert risk_warning_on(entries_002198, date(2026, 5, 6))

    # 沪深300并集内的 ST 事件（均不落在成分期内）
    entries_002602 = [(e.effective_date, e.is_st) for e in db.query_risk_status(conn, code="002602.SZ")]
    assert entries_002602 == [(date(2024, 11, 8), True), (date(2025, 11, 12), False)]
    entries_603268 = [(e.effective_date, e.is_st) for e in db.query_risk_status(conn, code="603268.SH")]
    assert entries_603268 == [(date(2025, 4, 29), True), (date(2026, 4, 20), False)]
    entry_000877 = db.query_risk_status(conn, code="000877.SZ")
    assert [(e.effective_date, e.is_st) for e in entry_000877] == [(date(2026, 12, 4), True)]
    assert "仍为10%" in entry_000877[0].note
    assert entry_000877[0].announcement_id == "1225704616"
    assert summary["checks"]["no_st_overlap"] is True
    assert summary["risk_coverage"]["unverifiable"] == 0


def test_adjustment_records_have_source_fields(built):
    conn, _, _ = built
    adjustments = db.query_index_adjustments(conn, index_code="000300.SH")
    assert len(adjustments) == 11
    for item in adjustments:
        assert item["announcement_date"] and item["effective_date"]
        assert item["announcement_id"] and item["announcement_url"]
        assert item["attachment_url"] and item["reason"]
        assert item["removed"] and item["added"]
    assert db.index_adjustments_digest(conn)


# ---------- 校验器可证伪测试（合成 300 只最小样本） ----------

def _synthetic_inputs():
    all_codes = [f"{600001 + i:06d}.SH" for i in range(300)]
    new_code = "000001.SZ"
    days = [date(2024, 1, 1 + i) for i in range(5)]
    # 锚点是调整后名单：all_codes[0] 已调出、new_code 已调入
    anchor_codes = all_codes[1:] + [new_code]
    anchor = {"rows": [{"code": c, "name": c} for c in anchor_codes]}
    adjustments = {"index_code": "000300.SH", "adjustments": [{
        "announcement_date": "2023-12-20", "effective_date": "2024-01-04",
        "event_type": "regular", "announcement_id": "T1",
        "announcement_url": "u", "attachment_url": "a", "reason": "test",
        "removed": [all_codes[0]], "added": [new_code], "source_note": "test",
    }]}
    stocks = [
        {"code": c, "name": c, "listing_date": "2000-01-01", "delisting_date": None,
         "price_data_available": True, "backtest_eligibility": "include_if_in_index"}
        for c in all_codes
    ] + [
        {"code": new_code, "name": new_code, "listing_date": "2000-01-01",
         "delisting_date": None, "price_data_available": True,
         "backtest_eligibility": "include_if_in_index"}
    ]
    life = {"stocks": stocks}
    risk = {"entries": [], "coverage": {"unverifiable": 0}}
    return days, anchor, adjustments, life, risk


def _build_synthetic(tmp_path, name, *, mutate=None):
    days, anchor, adjustments, life, risk = _synthetic_inputs()
    if mutate:
        mutate(anchor, adjustments, life, risk)
    conn = db.connect(tmp_path / name)
    db.init_db(conn)
    try:
        return builder.build_universe(conn, days, anchor, adjustments, life, risk)
    finally:
        conn.close()


def test_builder_validation_rejects_pre_listing_post_delisting_and_st_overlap(tmp_path):
    summary = _build_synthetic(tmp_path, "ok.db")
    assert summary["membership_rows"] == 5 * 300
    assert summary["daily_count_min"] == summary["daily_count_max"] == 300

    def pre_listing(anchor, adjustments, life, risk):
        life["stocks"][1]["listing_date"] = "2024-01-04"
    with pytest.raises(ValueError, match="上市前出现"):
        _build_synthetic(tmp_path, "pre.db", mutate=pre_listing)

    def post_delisting(anchor, adjustments, life, risk):
        life["stocks"][1]["delisting_date"] = "2024-01-03"
    with pytest.raises(ValueError, match="退市后出现"):
        _build_synthetic(tmp_path, "post.db", mutate=post_delisting)

    def st_overlap(anchor, adjustments, life, risk):
        risk["entries"] = [{
            "code": anchor["rows"][1]["code"], "effective_date": "2024-01-02",
            "is_st": True, "label": "ST测试", "reason": "test",
            "announcement_id": "R1", "announcement_url": "u", "note": "",
        }]
    with pytest.raises(ValueError, match="成分内出现 ST"):
        _build_synthetic(tmp_path, "st.db", mutate=st_overlap)
