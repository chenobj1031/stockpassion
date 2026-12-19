"""按公司行为覆盖台账门禁重算 qfq（只对 covered / no_event）。

用法：
    python scripts/refresh_qfq.py --db data/stockpassion.db

验证：
* 003011 前复权（basis=最新交易日 2026-12-18）2024-01-02 收盘 = 19.67；
* 003011 当天基准（basis=2024-01-02）2024-01-02 收盘 = 21.50（=raw）。
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.adjust import compute_qfq  # noqa: E402
from stockpassion.calendar import TradingCalendar  # noqa: E402
from stockpassion.models import (  # noqa: E402
    COVERAGE_COVERED,
    COVERAGE_NO_EVENT,
    COVERAGE_UNCOLLECTED,
    COVERAGE_UNVERIFIABLE,
    QFQ_ELIGIBLE_STATUSES,
)
from stockpassion.recompute import refresh_all_qfq  # noqa: E402

DEFAULT_DB = ROOT / "data" / "stockpassion.db"
DEFAULT_CALENDAR = ROOT / "tests" / "fixtures" / "calendar_ths_1A0001_2023_2026.json"
DEFAULT_REPORT = ROOT / "data" / "reports" / "qfq_refresh_report.json"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--calendar", type=Path, default=DEFAULT_CALENDAR)
    parser.add_argument("--basis-date", type=date.fromisoformat, default=None)
    parser.add_argument("--codes", nargs="*", default=None)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    args = parser.parse_args()

    calendar = TradingCalendar.from_json(args.calendar)
    basis_date = args.basis_date or calendar.coverage[1]
    conn = db.connect(args.db)
    db.init_db(conn)

    coverage_counts = {
        status: db.count_coverage(conn, status=status)
        for status in (COVERAGE_COVERED, COVERAGE_NO_EVENT, COVERAGE_UNCOLLECTED, COVERAGE_UNVERIFIABLE)
    }
    print(f"覆盖台账：{coverage_counts}")
    summary = refresh_all_qfq(
        conn, basis_date=basis_date, calendar=calendar, codes=args.codes)
    print(f"[qfq] basis={basis_date} computed={summary['computed']} failed={summary['failed']} "
          f"rows_written={summary['rows_written']} rows_deleted={summary['rows_deleted']} "
          f"purged_ineligible={summary['purged_ineligible_rows']}")

    # 门禁核对：bars_qfq 中不能出现非 covered/no_event 的代码
    eligible = {
        e.code for e in db.query_coverage(conn)
        if e.status in QFQ_ELIGIBLE_STATUSES
    }
    qfq_codes = {
        row[0] for row in conn.execute("SELECT DISTINCT code FROM bars_qfq")
    }
    ineligible_with_qfq = sorted(qfq_codes - eligible)
    print(f"[门禁] bars_qfq 代码数={len(qfq_codes)}，其中不满足门禁的={len(ineligible_with_qfq)}")

    # 003011 两个用例
    validations = {}
    code = "003011.SZ"
    if db.count_bars_qfq(conn, code=code, basis_date=basis_date):
        db_rows = db.query_bars_qfq(conn, code=code, basis_date=basis_date)
        db_by_date = {bar.trade_date: bar for bar in db_rows}
        raw_bars = db.query_bars(conn, code=code, adjust="raw")
        raw_by_date = {bar.trade_date: bar for bar in raw_bars}
        actions = db.query_corporate_actions(conn, code=code)
        latest_bar = db_by_date.get(date(2024, 1, 2))
        same_day = compute_qfq(
            raw_bars, actions, basis_date=date(2024, 1, 2), calendar=calendar)
        same_day_bar = {bar.trade_date: bar for bar in same_day}.get(date(2024, 1, 2))
        validations = {
            "code": code,
            "basis_date": basis_date.isoformat(),
            "qfq_2024_01_02_close": latest_bar.close if latest_bar else None,
            "raw_2024_01_02_close": raw_by_date[date(2024, 1, 2)].close
            if date(2024, 1, 2) in raw_by_date else None,
            "qfq_2024_01_02_expected": 19.67,
            "qfq_2024_01_02_passed": bool(latest_bar and latest_bar.close == 19.67),
            "same_day_basis_2024_01_02_close": same_day_bar.close if same_day_bar else None,
            "same_day_basis_expected": 21.50,
            "same_day_basis_passed": bool(same_day_bar and same_day_bar.close == 21.50),
            "qfq_rows": len(db_rows),
            "actions": len(actions),
        }
        print(f"[003011] basis={basis_date} qfq(2024-01-02)={validations['qfq_2024_01_02_close']} "
              f"(期望 19.67, passed={validations['qfq_2024_01_02_passed']})；"
              f"当天基准 qfq(2024-01-02)={validations['same_day_basis_2024_01_02_close']} "
              f"(期望 21.50, passed={validations['same_day_basis_passed']})")

    total_qfq = db.count_bars_qfq(conn)
    digest = db.bars_qfq_digest(conn)
    report = {
        "version": 1,
        "basis_date": basis_date.isoformat(),
        "coverage_counts": coverage_counts,
        "refresh": summary,
        "qfq_codes": len(qfq_codes),
        "ineligible_with_qfq": ineligible_with_qfq,
        "total_qfq_rows": total_qfq,
        "qfq_digest": digest,
        "validations": validations,
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    conn.close()
    print(f"[qfq] 总行数={total_qfq}，指纹={digest}")
    print(f"报告已写入 {args.report}")

    ok = (
        summary["failed"] == 0
        and not ineligible_with_qfq
        and validations.get("qfq_2024_01_02_passed", True)
        and validations.get("same_day_basis_passed", True)
    )
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
