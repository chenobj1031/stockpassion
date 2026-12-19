"""增量更新回归测试（P0 第二轮复查：按票判断、失败重试、空数据记录、qfq 独立刷新）。"""

from __future__ import annotations

import dataclasses
import datetime as dt
import importlib.util
from pathlib import Path
from types import SimpleNamespace

from stockpassion import db
from stockpassion.adjust import compute_qfq
from stockpassion.calendar import TradingCalendar
from stockpassion.models import (
    ACTION_CASH_DIVIDEND,
    ADJUST_RAW,
    COVERAGE_COVERED,
    CorporateAction,
    CoverageEntry,
    DailyBar,
)
from stockpassion.universe import UniverseEntry

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "full_raw_ingest", ROOT / "scripts" / "full_raw_ingest.py")
module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(module)

DATES = [dt.date(2024, 1, 2), dt.date(2024, 1, 3), dt.date(2024, 1, 4), dt.date(2024, 1, 5)]
TARGET = dt.date(2024, 1, 5)
NON_TRADING_DAY = dt.date(2024, 1, 6)  # 周六，日历最后交易日为 01-05
CALENDAR = TradingCalendar.from_dates(DATES, source="test")

A = "000001.SZ"
B = "000002.SZ"
C = "000003.SZ"


def entry(symbol: str) -> UniverseEntry:
    return UniverseEntry(
        symbol=symbol, code=symbol[2:], name=f"测试{symbol}", board="深主板", mktcap_wan=1.0)


UNIVERSE = [entry("sz000001"), entry("sz000002"), entry("sz000003")]
UNIVERSE_AB = UNIVERSE[:2]


def make_args(as_of: dt.date):
    return SimpleNamespace(
        as_of=as_of, start=DATES[0], workers=1, interval=0.0, max_retries=0,
        backoff_base=0.1, max_rate_limit_hits=3, max_total_rate_limit_hits=10,
    )


def make_db(tmp_path):
    conn = db.connect(tmp_path / "inc.db")
    db.init_db(conn)
    db.save_trading_days(conn, CALENDAR)
    return conn


def bar(code: str, day: dt.date, close: float = 10.0) -> DailyBar:
    return DailyBar(
        code=code, trade_date=day, open=close, high=close + 0.1, low=close - 0.1,
        close=close, volume=1000, amount=1000.0, turnover_rate=0.1,
        adjust=ADJUST_RAW, source="test",
    )


def add_raw(conn, code: str, dates, closes: dict | None = None):
    closes = closes or {}
    db.upsert_bars(conn, [bar(code, day, closes.get(day, 10.0)) for day in dates])


def test_one_latest_one_lagging_updates_lagging(tmp_path):
    """旧逻辑用全库 MAX 会整体 no-op；现在必须只补落后的 B。"""
    conn = make_db(tmp_path)
    add_raw(conn, A, DATES)  # A 已到 01-05
    add_raw(conn, B, DATES[:3])  # B 停在 01-04
    calls = []

    def fetch(code, start, end):
        calls.append((code, start, end))
        return [bar(code, TARGET, 11.0)]

    result = module.run_incremental(
        make_args(TARGET), UNIVERSE_AB, CALENDAR, conn, fetch_bars=fetch)

    assert calls == [(B, TARGET, TARGET)]
    assert result["raw_noop"] is False
    assert result["planned"] == 1
    assert result["updated"] == 1
    assert result["failure_count"] == 0
    assert db.count_bars(conn, code=A, adjust="raw") == 4
    assert db.count_bars(conn, code=B, adjust="raw") == 4
    state = db.query_ingest_state(conn)
    assert state[B] == TARGET
    assert A not in state  # A 因 last>=target 跳过，无需额外状态
    conn.close()


def test_partial_failure_retry_and_empty_recorded(tmp_path):
    """部分成功/失败/空数据：成功的记状态，失败的必须下次重试，空数据记已检查。"""
    conn = make_db(tmp_path)
    for code in (A, B, C):
        add_raw(conn, code, DATES[:3])  # 都停在 01-04

    first_calls = []

    def fetch1(code, start, end):
        first_calls.append(code)
        if code == A:
            return [bar(A, TARGET, 11.0)]
        if code == B:
            raise RuntimeError("HTTP 502")
        return []  # C：空数据/停牌

    r1 = module.run_incremental(
        make_args(TARGET), UNIVERSE, CALENDAR, conn, fetch_bars=fetch1)
    assert set(first_calls) == {A, B, C}
    assert r1["planned"] == 3
    assert r1["updated"] == 1
    assert r1["skipped_empty"] == 1
    assert r1["skipped_empty_codes"] == [C]
    assert r1["failure_count"] == 1
    assert r1["failures"][0]["code"] == B
    state = db.query_ingest_state(conn)
    assert state[A] == TARGET and state[C] == TARGET and B not in state
    assert db.count_bars(conn, code=A, adjust="raw") == 4
    assert db.count_bars(conn, code=B, adjust="raw") == 3

    second_calls = []

    def fetch2(code, start, end):
        second_calls.append((code, start, end))
        return [bar(code, TARGET, 12.0)]

    r2 = module.run_incremental(
        make_args(TARGET), UNIVERSE, CALENDAR, conn, fetch_bars=fetch2)
    assert second_calls == [(B, TARGET, TARGET)]  # A/C 不被重复抓
    assert r2["planned"] == 1
    assert r2["updated"] == 1
    assert r2["failure_count"] == 0
    state = db.query_ingest_state(conn)
    assert state[B] == TARGET
    assert db.count_bars(conn, code=B, adjust="raw") == 4

    third_calls = []
    r3 = module.run_incremental(
        make_args(TARGET), UNIVERSE, CALENDAR, conn,
        fetch_bars=lambda code, start, end: third_calls.append(code) or [])
    assert third_calls == []
    assert r3["raw_noop"] is True
    assert r3["noop"] is True
    conn.close()


def test_non_trading_day_noop(tmp_path):
    """非交易日且所有票已到目标日：raw 不抓、行数/指纹不变。"""
    conn = make_db(tmp_path)
    add_raw(conn, A, DATES)
    add_raw(conn, B, DATES)
    before = (db.count_bars(conn), db.bars_digest(conn))
    calls = []

    result = module.run_incremental(
        make_args(NON_TRADING_DAY), UNIVERSE_AB, CALENDAR, conn,
        fetch_bars=lambda code, start, end: calls.append(code) or [])

    assert calls == []
    assert result["trading_day"] is False
    assert result["raw_noop"] is True
    assert result["planned"] == 0
    assert result["noop"] is True
    assert (db.count_bars(conn), db.bars_digest(conn)) == before
    conn.close()


def test_empty_data_records_checked_through_and_not_retried(tmp_path):
    """空数据/停牌也要记“已检查到目标日”，下次不再重复抓。"""
    conn = make_db(tmp_path)
    add_raw(conn, B, DATES[:3])
    universe = [entry("sz000002")]

    r1 = module.run_incremental(
        make_args(TARGET), universe, CALENDAR, conn,
        fetch_bars=lambda code, start, end: [])
    assert r1["skipped_empty"] == 1
    assert r1["failure_count"] == 0
    assert r1["updated"] == 0
    assert db.query_ingest_state(conn)[B] == TARGET

    called = []
    r2 = module.run_incremental(
        make_args(TARGET), universe, CALENDAR, conn,
        fetch_bars=lambda code, start, end: called.append(code) or [])
    assert called == []
    assert r2["raw_noop"] is True
    assert r2["planned"] == 0
    conn.close()


def test_incremental_strips_unstable_turnover(tmp_path):
    """与全量 raw 口径一致：增量写入也不落不稳定的 turnover_rate。"""
    conn = make_db(tmp_path)
    add_raw(conn, B, DATES[:3])

    def fetch(code, start, end):
        return [dataclasses.replace(bar(code, TARGET, 11.0), turnover_rate=0.5)]

    result = module.run_incremental(
        make_args(TARGET), [entry("sz000002")], CALENDAR, conn, fetch_bars=fetch)
    assert result["updated"] == 1
    got = db.query_bars(conn, code=B, adjust="raw", start=TARGET, end=TARGET)
    assert len(got) == 1
    assert got[0].turnover_rate is None
    conn.close()


def test_actions_correction_refreshes_qfq_on_non_trading_day(tmp_path):
    """非交易日 raw 不抓，但公司行为修正后 qfq 必须仍能刷新。"""
    conn = make_db(tmp_path)
    add_raw(conn, A, DATES, {
        dt.date(2024, 1, 2): 10.0, dt.date(2024, 1, 3): 10.2,
        dt.date(2024, 1, 4): 9.9, dt.date(2024, 1, 5): 9.8,
    })
    db.upsert_coverage(conn, [
        CoverageEntry(A, COVERAGE_COVERED, batch="pilot_50", note="test")
    ])

    def action(cash):
        return CorporateAction(
            code=A, ex_date=dt.date(2024, 1, 4), action_type=ACTION_CASH_DIVIDEND,
            cash_dividend_per_share_ex_rights=cash, cash_dividend_per_share_entitlement=cash, announcement_id="A1", announcement_source="test",
        )

    db.upsert_corporate_actions(conn, [action(0.50)])
    universe = [entry("sz000001")]

    r1 = module.run_incremental(
        make_args(TARGET), universe, CALENDAR, conn,
        fetch_bars=lambda code, start, end: [])
    assert r1["raw_noop"] is True
    assert r1["qfq"]["computed"] == 1
    qfq_before = db.query_bars_qfq(conn, code=A, basis_date=TARGET)
    expected_before = compute_qfq(
        db.query_bars(conn, code=A, adjust="raw"),
        db.query_corporate_actions(conn, code=A),
        basis_date=TARGET, calendar=CALENDAR,
    )
    assert qfq_before == expected_before
    assert len(qfq_before) == 4

    # 修正公司行为（0.50 -> 0.60），在非交易日跑增量
    db.upsert_corporate_actions(conn, [action(0.60)])
    calls = []
    r2 = module.run_incremental(
        make_args(NON_TRADING_DAY), universe, CALENDAR, conn,
        fetch_bars=lambda code, start, end: calls.append(code) or [])
    assert calls == []  # raw 阶段 no-op
    assert r2["trading_day"] is False
    assert r2["raw_noop"] is True
    assert r2["qfq"]["computed"] == 1
    assert r2["qfq"]["skipped_unchanged"] == 0
    qfq_after = db.query_bars_qfq(conn, code=A, basis_date=TARGET)
    assert qfq_after != qfq_before
    expected_after = compute_qfq(
        db.query_bars(conn, code=A, adjust="raw"),
        db.query_corporate_actions(conn, code=A),
        basis_date=TARGET, calendar=CALENDAR,
    )
    assert qfq_after == expected_after

    # 再跑一次无变化：qfq 跳过、整体 noop
    r3 = module.run_incremental(
        make_args(NON_TRADING_DAY), universe, CALENDAR, conn,
        fetch_bars=lambda code, start, end: [])
    assert r3["qfq"]["computed"] == 0
    assert r3["qfq"]["skipped_unchanged"] == 1
    assert r3["noop"] is True
    conn.close()
