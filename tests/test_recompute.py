"""P0-2 / P0-3：覆盖台账门禁与 qfq 增量重算回归测试（合成数据）。"""

from __future__ import annotations

import datetime as dt

import pytest

from stockpassion import db
from stockpassion.adjust import compute_qfq
from stockpassion.calendar import TradingCalendar
from stockpassion.models import (
    ACTION_CASH_DIVIDEND,
    COVERAGE_COVERED,
    COVERAGE_NO_EVENT,
    COVERAGE_UNCOLLECTED,
    COVERAGE_UNVERIFIABLE,
    ADJUST_RAW,
    CorporateAction,
    CoverageEntry,
    CoverageValidationError,
    DailyBar,
)
from stockpassion.recompute import (
    latest_trading_day,
    purge_ineligible_qfq,
    refresh_all_qfq,
    refresh_qfq_for_code,
)

DATES = [
    dt.date(2024, 1, 2), dt.date(2024, 1, 3), dt.date(2024, 1, 4),
    dt.date(2024, 1, 5), dt.date(2024, 1, 8), dt.date(2024, 1, 9),
]
CLOSES = [10.00, 10.20, 10.10, 9.90, 9.80, 9.70]
CALENDAR = TradingCalendar.from_dates(DATES, source="test")
BASIS = dt.date(2024, 1, 9)

COVERED = "000001.SZ"
NO_EVENT = "000002.SZ"
UNCOLLECTED = "000003.SZ"
UNVERIFIABLE = "000004.SZ"


def raw_bars(code=COVERED, dates=DATES, closes=CLOSES):
    return [
        DailyBar(
            code=code, trade_date=day, open=close, high=close + 0.1,
            low=close - 0.1, close=close, volume=1000, amount=1000.0,
            turnover_rate=0.1, adjust=ADJUST_RAW, source="test",
        )
        for day, close in zip(dates, closes)
    ]


def action(day, cash, code=COVERED, action_id="A1"):
    return CorporateAction(
        code=code, ex_date=day, action_type=ACTION_CASH_DIVIDEND,
        cash_dividend_per_share=cash, announcement_id=action_id,
        announcement_source="test",
    )


def setup_db(tmp_path, *, with_actions=True):
    conn = db.connect(tmp_path / "recompute.db")
    db.init_db(conn)
    db.upsert_bars(conn, raw_bars(COVERED))
    db.upsert_bars(conn, raw_bars(NO_EVENT))
    db.upsert_bars(conn, raw_bars(UNCOLLECTED))
    db.upsert_bars(conn, raw_bars(UNVERIFIABLE))
    db.upsert_coverage(conn, [
        CoverageEntry(COVERED, COVERAGE_COVERED, batch="pilot_50", note="test"),
        CoverageEntry(NO_EVENT, COVERAGE_NO_EVENT, batch="pilot_50", note="test"),
        CoverageEntry(UNCOLLECTED, COVERAGE_UNCOLLECTED),
        CoverageEntry(UNVERIFIABLE, COVERAGE_UNVERIFIABLE, batch="pilot_50"),
    ])
    if with_actions:
        db.upsert_corporate_actions(conn, [action(dt.date(2024, 1, 5), 0.50)])
    return conn


def test_coverage_gate_only_eligible_computed(tmp_path):
    conn = setup_db(tmp_path)
    # 预先塞一条未覆盖股票的陈旧 qfq，验证会被清理
    from stockpassion.models import AdjustedBar

    db.upsert_bars_qfq(conn, [AdjustedBar(
        code=UNCOLLECTED, trade_date=DATES[0], basis_date=BASIS, adjust="forward",
        open=10.0, high=10.1, low=9.9, close=10.0, formula_version="old")])

    summary = refresh_all_qfq(conn, basis_date=BASIS, calendar=CALENDAR)
    assert summary["computed"] == 2  # covered + no_event
    assert summary["failed"] == 0
    assert summary["purged_ineligible_rows"] == 1

    covered_rows = db.query_bars_qfq(conn, code=COVERED, basis_date=BASIS)
    expected = compute_qfq(
        db.query_bars(conn, code=COVERED, adjust="raw"),
        db.query_corporate_actions(conn, code=COVERED),
        basis_date=BASIS, calendar=CALENDAR,
    )
    assert covered_rows == expected

    no_event_rows = db.query_bars_qfq(conn, code=NO_EVENT, basis_date=BASIS)
    assert len(no_event_rows) == len(DATES)
    assert [bar.close for bar in no_event_rows] == CLOSES  # no_event: qfq = raw

    assert db.count_bars_qfq(conn, code=UNCOLLECTED) == 0
    assert db.count_bars_qfq(conn, code=UNVERIFIABLE) == 0
    conn.close()


def test_absent_coverage_treated_uncollected(tmp_path):
    conn = db.connect(tmp_path / "x.db")
    db.init_db(conn)
    db.upsert_bars(conn, raw_bars("000005.SZ"))
    result = refresh_qfq_for_code(
        conn, "000005.SZ", basis_date=BASIS, calendar=CALENDAR)
    assert result["action"] == "skipped_uncovered"
    assert result["status"] == COVERAGE_UNCOLLECTED
    assert db.count_bars_qfq(conn, code="000005.SZ") == 0
    conn.close()


def test_covered_without_actions_fails_and_cleans_stale(tmp_path):
    conn = setup_db(tmp_path, with_actions=False)
    result = refresh_qfq_for_code(
        conn, COVERED, basis_date=BASIS, calendar=CALENDAR)
    assert result["action"] == "failed"
    assert "corporate_actions 为空" in result["error"]
    assert db.count_bars_qfq(conn, code=COVERED) == 0
    conn.close()


def test_basis_advance_replaces_old_basis_and_is_idempotent(tmp_path):
    conn = setup_db(tmp_path)
    first = refresh_qfq_for_code(
        conn, COVERED, basis_date=dt.date(2024, 1, 5), calendar=CALENDAR)
    assert first["action"] == "computed"
    assert db.count_bars_qfq(conn, code=COVERED, basis_date=dt.date(2024, 1, 5)) == 4

    second = refresh_qfq_for_code(
        conn, COVERED, basis_date=BASIS, calendar=CALENDAR)
    assert second["action"] == "computed"
    assert second["deleted"] == 4  # 旧基准日行被清理
    assert db.count_bars_qfq(conn, code=COVERED, basis_date=dt.date(2024, 1, 5)) == 0
    rows = db.query_bars_qfq(conn, code=COVERED, basis_date=BASIS)
    assert len(rows) == len(DATES)
    expected = compute_qfq(
        db.query_bars(conn, code=COVERED, adjust="raw"),
        db.query_corporate_actions(conn, code=COVERED),
        basis_date=BASIS, calendar=CALENDAR,
    )
    assert rows == expected

    digest = db.bars_qfq_digest(conn, code=COVERED)
    third = refresh_qfq_for_code(
        conn, COVERED, basis_date=BASIS, calendar=CALENDAR)
    assert third["action"] == "computed"
    assert db.bars_qfq_digest(conn, code=COVERED) == digest
    assert db.query_bars_qfq(conn, code=COVERED, basis_date=BASIS) == expected
    conn.close()


def test_new_event_recompute(tmp_path):
    conn = setup_db(tmp_path)
    refresh_qfq_for_code(conn, COVERED, basis_date=BASIS, calendar=CALENDAR)
    before = db.query_bars_qfq(conn, code=COVERED, basis_date=BASIS)
    before_digest = db.bars_qfq_digest(conn, code=COVERED)

    db.upsert_corporate_actions(conn, [action(dt.date(2024, 1, 9), 0.20, action_id="A2")])
    result = refresh_qfq_for_code(conn, COVERED, basis_date=BASIS, calendar=CALENDAR)
    assert result["action"] == "computed"
    after = db.query_bars_qfq(conn, code=COVERED, basis_date=BASIS)
    assert db.bars_qfq_digest(conn, code=COVERED) != before_digest
    assert after != before
    expected = compute_qfq(
        db.query_bars(conn, code=COVERED, adjust="raw"),
        db.query_corporate_actions(conn, code=COVERED),
        basis_date=BASIS, calendar=CALENDAR,
    )
    assert after == expected
    # 2024-01-08 在 01-09 事件之前，应被新事件因子调整
    by_date = {bar.trade_date: bar for bar in after}
    assert by_date[dt.date(2024, 1, 8)].close != 9.80
    conn.close()


def test_corrected_event_recompute(tmp_path):
    conn = setup_db(tmp_path)
    refresh_qfq_for_code(conn, COVERED, basis_date=BASIS, calendar=CALENDAR)
    before = db.query_bars_qfq(conn, code=COVERED, basis_date=BASIS)

    # 同一 (code, ex_date, action_type) 修正每股现金红利
    db.upsert_corporate_actions(conn, [action(dt.date(2024, 1, 5), 0.60)])
    result = refresh_qfq_for_code(conn, COVERED, basis_date=BASIS, calendar=CALENDAR)
    assert result["action"] == "computed"
    after = db.query_bars_qfq(conn, code=COVERED, basis_date=BASIS)
    assert after != before
    expected = compute_qfq(
        db.query_bars(conn, code=COVERED, adjust="raw"),
        [action(dt.date(2024, 1, 5), 0.60)],
        basis_date=BASIS, calendar=CALENDAR,
    )
    assert after == expected
    conn.close()


def test_late_raw_bar_recompute(tmp_path):
    conn = setup_db(tmp_path, with_actions=False)
    db.upsert_coverage(conn, [CoverageEntry(COVERED, COVERAGE_NO_EVENT, batch="pilot_50")])
    # 去掉 01-04 模拟迟到 raw
    db.upsert_bars(conn, raw_bars(COVERED))  # 先清掉重写？用单独代码更清晰
    conn.execute("DELETE FROM bars WHERE code = ? AND trade_date = ?",
                 (COVERED, "2024-01-04"))
    conn.commit()
    assert db.count_bars(conn, code=COVERED, adjust="raw") == 5

    refresh_qfq_for_code(conn, COVERED, basis_date=BASIS, calendar=CALENDAR)
    assert db.count_bars_qfq(conn, code=COVERED) == 5

    # 迟到 raw 补进来后重算
    db.upsert_bars(conn, [raw_bars(COVERED)[2]])  # 2024-01-04
    result = refresh_qfq_for_code(conn, COVERED, basis_date=BASIS, calendar=CALENDAR)
    assert result["action"] == "computed"
    rows = db.query_bars_qfq(conn, code=COVERED, basis_date=BASIS)
    assert len(rows) == 6
    expected = compute_qfq(
        db.query_bars(conn, code=COVERED, adjust="raw"),
        [],
        basis_date=BASIS, calendar=CALENDAR,
    )
    assert rows == expected
    conn.close()


def test_stale_qfq_cleaned_when_coverage_revoked(tmp_path):
    conn = setup_db(tmp_path)
    refresh_qfq_for_code(conn, COVERED, basis_date=BASIS, calendar=CALENDAR)
    assert db.count_bars_qfq(conn, code=COVERED) == 6

    db.upsert_coverage(conn, [
        CoverageEntry(COVERED, COVERAGE_UNVERIFIABLE, batch="pilot_50", note="复核失败")
    ])
    result = refresh_qfq_for_code(conn, COVERED, basis_date=BASIS, calendar=CALENDAR)
    assert result["action"] == "skipped_uncovered"
    assert result["deleted"] == 6
    assert db.count_bars_qfq(conn, code=COVERED) == 0
    conn.close()


def test_purge_ineligible_qfq(tmp_path):
    conn = setup_db(tmp_path)
    refresh_all_qfq(conn, basis_date=BASIS, calendar=CALENDAR)
    assert db.count_bars_qfq(conn) == 12  # 2 eligible × 6

    db.upsert_coverage(conn, [
        CoverageEntry(NO_EVENT, COVERAGE_UNCOLLECTED, batch="none")
    ])
    purged = purge_ineligible_qfq(conn)
    assert purged == 6
    assert db.count_bars_qfq(conn, code=NO_EVENT) == 0
    assert db.count_bars_qfq(conn, code=COVERED) == 6
    conn.close()


def test_latest_trading_day_handles_non_trading_day():
    calendar = TradingCalendar.from_dates(
        [dt.date(2024, 6, 6), dt.date(2024, 6, 7), dt.date(2024, 6, 11)],
        source="test")
    assert latest_trading_day(calendar, dt.date(2024, 6, 7)) == dt.date(2024, 6, 7)
    assert latest_trading_day(calendar, dt.date(2024, 6, 8)) == dt.date(2024, 6, 7)
    assert latest_trading_day(calendar, dt.date(2024, 6, 10)) == dt.date(2024, 6, 7)
    assert latest_trading_day(calendar, dt.date(2024, 6, 11)) == dt.date(2024, 6, 11)
    assert latest_trading_day(calendar, dt.date(2024, 6, 12)) == dt.date(2024, 6, 11)


def test_incremental_noop_reason(calendar_path):
    """P0 增量：非交易日且已覆盖最新交易日 -> no-op；有新交易日 -> 需要更新。"""
    import importlib.util
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "full_raw_ingest", root / "scripts" / "full_raw_ingest.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calendar = TradingCalendar.from_json(calendar_path)
    latest = calendar.coverage[1]  # 2026-12-18
    assert latest == dt.date(2026, 12, 18)

    reason = module.incremental_noop_reason(calendar, dt.date(2026, 12, 19), latest)
    assert reason is not None and "非交易日" in reason
    reason = module.incremental_noop_reason(calendar, latest, latest)
    assert reason is not None and "已覆盖" in reason
    assert module.incremental_noop_reason(
        calendar, dt.date(2026, 12, 19), dt.date(2026, 12, 17)) is None


def test_coverage_ledger_helpers(tmp_path):
    conn = db.connect(tmp_path / "cov.db")
    db.init_db(conn)
    assert db.ensure_uncollected(conn, ["A.SZ", "B.SZ"], note="初始") == 2
    assert db.ensure_uncollected(conn, ["B.SZ", "C.SZ"]) == 1  # 只补缺失
    assert db.count_coverage(conn, status=COVERAGE_UNCOLLECTED) == 3

    db.upsert_coverage(conn, [
        CoverageEntry("A.SZ", COVERAGE_COVERED, batch="pilot_50", note="已核对")
    ])
    assert db.query_coverage(conn, code="A.SZ")[0].status == COVERAGE_COVERED
    assert db.count_coverage(conn, status=COVERAGE_COVERED) == 1
    assert db.count_coverage(conn, batch="pilot_50") == 1
    with pytest.raises(CoverageValidationError):
        db.upsert_coverage(conn, [CoverageEntry("X.SZ", "bad")])
    with pytest.raises(CoverageValidationError):
        CoverageEntry("X.SZ", COVERAGE_COVERED, batch="none").validate()
    conn.close()
