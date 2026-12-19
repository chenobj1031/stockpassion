"""覆盖台账门禁与 qfq 增量重算（P0-2 / P0-3）。

规则：
* 只有覆盖状态为 ``covered`` 或 ``no_event`` 的票才计算 qfq；
* ``uncollected``（未覆盖）、``unverifiable``（公告取不到/无法核对）一律不写 qfq，
  已有的陈旧 qfq 会被清理；
* 同一 (code, basis_date) 重算后，库内结果集必须与 compute_qfq 的结果完全一致；
* 基准日推进、新事件、修正事件、迟到 raw、重复执行都通过"整只重算 + 替换"保证一致。
"""

from __future__ import annotations

from collections import Counter
from datetime import date

from stockpassion import db
from stockpassion.adjust import FORMULA_VERSION, compute_qfq
from stockpassion.calendar import TradingCalendar
from stockpassion.models import (
    COVERAGE_COVERED,
    COVERAGE_UNCOLLECTED,
    QFQ_ELIGIBLE_STATUSES,
    CoverageEntry,
)


def purge_qfq_for_code(conn, code: str) -> int:
    """删除某只票的全部 qfq 派生行（所有基准日）。"""
    with conn:
        cursor = conn.execute("DELETE FROM bars_qfq WHERE code = ?", (code,))
    return cursor.rowcount


def purge_ineligible_qfq(conn) -> int:
    """清理所有"不在 covered/no_event 台账内"的 qfq 行（含未覆盖/无法核实/无台账）。"""
    with conn:
        cursor = conn.execute(
            "DELETE FROM bars_qfq WHERE code NOT IN ("
            "SELECT code FROM corporate_action_coverage "
            "WHERE status IN ('covered', 'no_event'))"
        )
    return cursor.rowcount


def refresh_qfq_for_code(
    conn,
    code: str,
    *,
    basis_date: date,
    calendar: TradingCalendar,
    formula_version: str = FORMULA_VERSION,
) -> dict:
    """按覆盖台账门禁重算单只票 qfq，并替换库内该票全部旧 qfq 行。"""
    entries = db.query_coverage(conn, code=code)
    if not entries:
        deleted = purge_qfq_for_code(conn, code)
        db.delete_qfq_state(conn, code)
        return {
            "code": code,
            "status": COVERAGE_UNCOLLECTED,
            "action": "skipped_uncovered",
            "rows": 0,
            "deleted": deleted,
            "error": None,
        }
    entry: CoverageEntry = entries[0]
    if entry.status not in QFQ_ELIGIBLE_STATUSES:
        deleted = purge_qfq_for_code(conn, code)
        db.delete_qfq_state(conn, code)
        return {
            "code": code,
            "status": entry.status,
            "action": "skipped_uncovered",
            "rows": 0,
            "deleted": deleted,
            "error": None,
        }

    raw_bars = db.query_bars(conn, code=code, adjust="raw", end=basis_date)
    if not raw_bars:
        deleted = purge_qfq_for_code(conn, code)
        db.delete_qfq_state(conn, code)
        return {
            "code": code,
            "status": entry.status,
            "action": "failed",
            "rows": 0,
            "deleted": deleted,
            "error": f"覆盖状态 {entry.status} 但库内无 raw 日线（basis={basis_date}）",
        }
    actions = db.query_corporate_actions(conn, code=code)
    if entry.status == COVERAGE_COVERED and not actions:
        deleted = purge_qfq_for_code(conn, code)
        db.delete_qfq_state(conn, code)
        return {
            "code": code,
            "status": entry.status,
            "action": "failed",
            "rows": 0,
            "deleted": deleted,
            "error": "覆盖状态 covered 但 corporate_actions 为空，拒绝按无事件计算",
        }
    if entry.status != COVERAGE_COVERED:
        actions = []  # no_event：确实无事件，按空事件计算（qfq = raw）

    try:
        bars = compute_qfq(
            raw_bars, actions, basis_date=basis_date, calendar=calendar,
            formula_version=formula_version)
    except Exception as exc:  # 计算失败：清掉旧 qfq，避免陈旧结果继续被使用
        deleted = purge_qfq_for_code(conn, code)
        db.delete_qfq_state(conn, code)
        return {
            "code": code,
            "status": entry.status,
            "action": "failed",
            "rows": 0,
            "deleted": deleted,
            "error": f"{type(exc).__name__}: {exc}",
        }

    deleted = purge_qfq_for_code(conn, code)
    db.upsert_bars_qfq(conn, bars)
    db.upsert_qfq_state(
        conn,
        code,
        basis_date=basis_date,
        raw_digest=db.bars_code_digest(conn, code),
        actions_digest=db.actions_code_digest(conn, code),
        formula_version=formula_version,
    )
    return {
        "code": code,
        "status": entry.status,
        "action": "computed",
        "rows": len(bars),
        "deleted": deleted,
        "error": None,
        "digest": db.bars_qfq_digest(conn, code=code, basis_date=basis_date),
    }


def qfq_needs_refresh(
    conn,
    code: str,
    *,
    basis_date: date,
    formula_version: str = FORMULA_VERSION,
) -> bool:
    """独立判断某只票 qfq 是否需要重算（基准日/raw/公司行为/公式版本任一变化）。"""
    state = db.get_qfq_state(conn, code)
    if state is None:
        return True
    if state["basis_date"] != basis_date.isoformat():
        return True
    if state["formula_version"] != formula_version:
        return True
    if state["raw_digest"] != db.bars_code_digest(conn, code):
        return True
    if state["actions_digest"] != db.actions_code_digest(conn, code):
        return True
    if db.count_bars_qfq(conn, code=code, basis_date=basis_date) == 0:
        return True
    return False


def refresh_qfq_changed(
    conn,
    *,
    basis_date: date,
    calendar: TradingCalendar,
    formula_version: str = FORMULA_VERSION,
) -> dict:
    """增量 qfq 判断：只重算输入有变化的 eligible 票；与 raw 抓取是否 no-op 无关。"""
    purged = purge_ineligible_qfq(conn)
    entries = db.query_coverage(conn)
    eligible = [e for e in entries if e.status in QFQ_ELIGIBLE_STATUSES]
    eligible_codes = {e.code for e in eligible}
    state_deleted = db.delete_qfq_state_not_in(conn, eligible_codes)

    results = []
    skipped = 0
    for entry in eligible:
        if not qfq_needs_refresh(
                conn, entry.code, basis_date=basis_date, formula_version=formula_version):
            skipped += 1
            continue
        results.append(
            refresh_qfq_for_code(
                conn, entry.code, basis_date=basis_date, calendar=calendar,
                formula_version=formula_version))
    counts = Counter(item["action"] for item in results)
    failures = [item for item in results if item["action"] == "failed"]
    return {
        "basis_date": basis_date.isoformat(),
        "formula_version": formula_version,
        "purged_ineligible_rows": purged,
        "state_deleted": state_deleted,
        "attempted": len(eligible),
        "computed": counts.get("computed", 0),
        "skipped_unchanged": skipped,
        "failed": counts.get("failed", 0),
        "rows_written": sum(item["rows"] for item in results),
        "rows_deleted": sum(item["deleted"] for item in results) + purged,
        "failure_details": failures,
    }


def refresh_all_qfq(
    conn,
    *,
    basis_date: date,
    calendar: TradingCalendar,
    codes: list[str] | None = None,
    formula_version: str = FORMULA_VERSION,
) -> dict:
    """重算全部（或指定）代码的 qfq，并清理不满足门禁的陈旧 qfq。"""
    purged = purge_ineligible_qfq(conn)
    if codes is None:
        entries = db.query_coverage(conn)
        eligible = [e for e in entries if e.status in QFQ_ELIGIBLE_STATUSES]
        codes = [e.code for e in eligible]
    else:
        eligible = [e for e in db.query_coverage(conn) if e.code in set(codes)]
        codes = [e.code for e in eligible if e.status in QFQ_ELIGIBLE_STATUSES]
    all_eligible = {
        e.code for e in db.query_coverage(conn) if e.status in QFQ_ELIGIBLE_STATUSES
    }
    db.delete_qfq_state_not_in(conn, all_eligible)

    results = []
    for code in codes:
        results.append(
            refresh_qfq_for_code(
                conn, code, basis_date=basis_date, calendar=calendar,
                formula_version=formula_version))
    counts = Counter(item["action"] for item in results)
    failures = [item for item in results if item["action"] == "failed"]
    return {
        "basis_date": basis_date.isoformat(),
        "formula_version": formula_version,
        "purged_ineligible_rows": purged,
        "attempted": len(codes),
        "computed": counts.get("computed", 0),
        "failed": counts.get("failed", 0),
        "rows_written": sum(item["rows"] for item in results),
        "rows_deleted": sum(item["deleted"] for item in results) + purged,
        "failure_details": failures,
    }


def latest_trading_day(calendar: TradingCalendar, on_or_before: date) -> date:
    """返回 on_or_before 当天或之前最近的交易日；超出日历覆盖直接报错。"""
    first, last = calendar.coverage
    if on_or_before < first:
        raise ValueError(f"{on_or_before} 早于日历覆盖起点 {first}")
    if on_or_before >= last:
        return last
    return calendar.prev_trading_day(on_or_before, inclusive=True)
