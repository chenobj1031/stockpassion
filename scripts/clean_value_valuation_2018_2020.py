"""用真实 2018-2020 raw 交易日清洗活跃股 2018-2020 估值表。

规则：
* 只处理 2018-01-02~2020-12-31 的 valuation_daily 行；
* raw 可用（status=ok/ok_fallback 且有 raw 行）的股票：估值表有、raw 无的日期视为
  停牌日填充行，从 valuation_daily 删除并写入 valuation_suspension_removed；
* raw 查不到（status=unavailable 或 raw 库无该股）的股票：保留原估值行、不清洗，
  标查不到，并统计会影响哪些复核日/多少股票；
* 未上市（list_date > 2020-12-31 / status=not_listed）：不处理，若估值表有行则记为异常；
* 支持 --dry-run（只统计不改库）；幂等（重复执行不重复删除/插入）。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion.value_pilot import store  # noqa: E402

START = "2018-01-02"
END = "2020-12-31"
DEFAULT_VALUE_DB = ROOT / "data" / "value_full.db"
DEFAULT_RAW_DB = ROOT / "data" / "raw_2018_2020.db"
DEFAULT_REPORT = ROOT / "data" / "reports" / "value_clean_2018_2020_report.json"
STOCKPASSION_DB = ROOT / "data" / "stockpassion.db"


def add_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:
        return day.replace(year=day.year + years, day=28)


def review_signals(calendar_db: Path | None = None) -> list[str]:
    db_path = calendar_db or STOCKPASSION_DB
    if not db_path.exists():
        return []
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    cal = [r[0] for r in conn.execute("SELECT day FROM trading_days ORDER BY day")]
    conn.close()
    seen: set[tuple[int, int]] = set()
    signals: list[str] = []
    for d in cal:
        if d < "2021-01-04" or d > "2026-12-18":
            continue
        dt = date.fromisoformat(d)
        if dt.month in (5, 9, 11) and (dt.year, dt.month) not in seen:
            seen.add((dt.year, dt.month))
            idx = cal.index(d)
            if idx > 0:
                signals.append(cal[idx - 1])
    return signals


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--value-db", type=Path, default=DEFAULT_VALUE_DB)
    parser.add_argument("--raw-db", type=Path, default=DEFAULT_RAW_DB)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--calendar-db", type=Path, default=None,
                        help="含 trading_days 表的交易日历库（默认 data/stockpassion.db）")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    raw_conn = sqlite3.connect(f"file:{args.raw_db}?mode=ro", uri=True)
    raw_conn.row_factory = sqlite3.Row
    coverage = {
        r["code"]: dict(r) for r in raw_conn.execute(
            "SELECT code, status, rows, expected_days, missing_days, first_date, last_date, "
            "ths_error, fallback_errors FROM stock_coverage")
    }
    raw_dates_by_code: dict[str, set[str]] = {}
    for code, trade_date in raw_conn.execute(
            "SELECT code, trade_date FROM raw_bars WHERE trade_date BETWEEN ? AND ?",
            (START, END)):
        raw_dates_by_code.setdefault(code, set()).add(trade_date)
    raw_meta = dict(raw_conn.execute("SELECT key, value FROM schema_meta").fetchall())
    raw_conn.close()

    conn = sqlite3.connect(str(args.value_db))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    codes = [r[0] for r in conn.execute("SELECT code FROM stocks ORDER BY code")]
    total_val_before = conn.execute("SELECT COUNT(*) FROM valuation_daily").fetchone()[0]

    checked_stocks = 0
    checked_rows = 0
    removed_this_run = 0
    removed_stocks_this_run = 0
    unavailable_codes: list[str] = []
    unavailable_val_rows = 0
    missing_coverage_codes: list[str] = []
    not_listed_val_rows = 0
    not_listed_codes_with_val: list[str] = []
    removed_by_stock: Counter[str] = Counter()
    kept_pre2021_rows = 0
    raw_only_dates = 0
    per_code_removed: dict[str, int] = {}
    pending_removed: list[tuple] = []
    pending_deletes: list[tuple] = []

    for idx, code in enumerate(codes, 1):
        info = coverage.get(code)
        raw_dates = raw_dates_by_code.get(code, set())
        val_rows = list(conn.execute(
            "SELECT code, trade_date, close_price, pe_ttm, pb_mrq, total_market_cap, source "
            "FROM valuation_daily WHERE code=? AND trade_date BETWEEN ? AND ? "
            "ORDER BY trade_date", (code, START, END)))
        if info is None:
            if val_rows:
                missing_coverage_codes.append(code)
                unavailable_codes.append(code)
                unavailable_val_rows += len(val_rows)
            continue
        status = info["status"]
        if status == "not_listed":
            if val_rows:
                not_listed_val_rows += len(val_rows)
                not_listed_codes_with_val.append(code)
            continue
        if status not in ("ok", "ok_fallback") or not raw_dates:
            if val_rows:
                unavailable_codes.append(code)
                unavailable_val_rows += len(val_rows)
            continue
        checked_stocks += 1
        checked_rows += len(val_rows)
        val_dates = {r["trade_date"] for r in val_rows}
        raw_only_dates += len([d for d in raw_dates if d not in val_dates])
        removed = [r for r in val_rows if r["trade_date"] not in raw_dates]
        kept_pre2021_rows += len(val_rows) - len(removed)
        if removed:
            removed_by_stock[code] = len(removed)
            per_code_removed[code] = len(removed)
            removed_this_run += len(removed)
            removed_stocks_this_run += 1
            for r in removed:
                pending_deletes.append((code, r["trade_date"]))
                pending_removed.append((
                    r["code"], r["trade_date"], r["close_price"], r["pe_ttm"], r["pb_mrq"],
                    r["total_market_cap"], r["source"],
                    "估值表有、2018-2020 raw库无（停牌日填充行）",
                ))
        if len(pending_deletes) >= 5000:
            if not args.dry_run:
                with conn:
                    conn.executemany(
                        "DELETE FROM valuation_daily WHERE code=? AND trade_date=?",
                        pending_deletes)
                    conn.executemany(
                        "INSERT OR REPLACE INTO valuation_suspension_removed "
                        "(code, trade_date, close_price, pe_ttm, pb_mrq, total_market_cap, "
                        "source, reason) VALUES (?,?,?,?,?,?,?,?)", pending_removed)
            pending_deletes.clear()
            pending_removed.clear()
        if idx % 500 == 0:
            print(f"  [clean] {idx}/{len(codes)} checked_rows={checked_rows} "
                  f"removed={removed_this_run} unavailable={len(unavailable_codes)}", flush=True)

    if pending_deletes and not args.dry_run:
        with conn:
            conn.executemany(
                "DELETE FROM valuation_daily WHERE code=? AND trade_date=?",
                pending_deletes)
            conn.executemany(
                "INSERT OR REPLACE INTO valuation_suspension_removed "
                "(code, trade_date, close_price, pe_ttm, pb_mrq, total_market_cap, "
                "source, reason) VALUES (?,?,?,?,?,?,?,?)", pending_removed)
    pending_deletes.clear()
    pending_removed.clear()

    total_val_after = conn.execute("SELECT COUNT(*) FROM valuation_daily").fetchone()[0]
    removed_table_total, removed_table_stocks = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code) FROM valuation_suspension_removed "
        "WHERE trade_date BETWEEN ? AND ?", (START, END)).fetchone()
    removed_by_year = dict(conn.execute(
        "SELECT substr(trade_date,1,4), COUNT(*) FROM valuation_suspension_removed "
        "WHERE trade_date BETWEEN ? AND ? GROUP BY 1 ORDER BY 1", (START, END)).fetchall())
    pre2021_remaining = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code) FROM valuation_daily "
        "WHERE trade_date BETWEEN ? AND ?", (START, END)).fetchone()
    removed_reason_counts = dict(conn.execute(
        "SELECT reason, COUNT(*) FROM valuation_suspension_removed "
        "WHERE trade_date BETWEEN ? AND ? GROUP BY reason", (START, END)).fetchall())

    # raw 查不到股票对复核日的影响（按 5 年窗口内 2018-2020 估值行计）
    signals = review_signals(args.calendar_db)
    affected_review_dates: list[dict[str, Any]] = []
    unavailable_set = set(unavailable_codes)
    for sig in signals:
        sig_date = date.fromisoformat(sig)
        ws = add_years(sig_date, -5).isoformat()
        lo = max(ws, START)
        hi = min(sig, END)
        if lo > hi:
            continue
        codes_aff = [c for c in unavailable_set
                     if conn.execute(
                         "SELECT 1 FROM valuation_daily WHERE code=? AND trade_date BETWEEN ? AND ? LIMIT 1",
                         (c, lo, hi)).fetchone()]
        if not codes_aff:
            continue
        rows_aff = 0
        for c in codes_aff:
            rows_aff += conn.execute(
                "SELECT COUNT(*) FROM valuation_daily WHERE code=? AND trade_date BETWEEN ? AND ?",
                (c, lo, hi)).fetchone()[0]
        affected_review_dates.append({
            "signal_date": sig, "window_start": ws, "window_end": sig,
            "unavailable_stocks": len(codes_aff), "unavailable_rows": rows_aff,
            "examples": codes_aff[:10],
        })

    report = {
        "window": [START, END],
        "value_db": str(args.value_db),
        "raw_db": str(args.raw_db),
        "dry_run": args.dry_run,
        "raw_2018_2020_meta": raw_meta,
        "stocks_total": len(codes),
        "raw_available_stocks": checked_stocks,
        "raw_checked_rows": checked_rows,
        "raw_only_dates_in_window": raw_only_dates,
        "removed_this_run_rows": removed_this_run,
        "removed_this_run_stocks": removed_stocks_this_run,
        "removed_table_total_rows_2018_2020": removed_table_total,
        "removed_table_total_stocks_2018_2020": removed_table_stocks,
        "removed_by_year": removed_by_year,
        "removed_reason_counts": removed_reason_counts,
        "kept_pre2021_rows": kept_pre2021_rows,
        "pre2021_remaining_rows": pre2021_remaining[0],
        "pre2021_remaining_stocks": pre2021_remaining[1],
        "valuation_rows_before": total_val_before,
        "valuation_rows_after": total_val_after,
        "unavailable_stocks_count": len(unavailable_codes),
        "unavailable_stocks": sorted(unavailable_codes),
        "unavailable_valuation_rows_2018_2020": unavailable_val_rows,
        "missing_coverage_stocks": sorted(missing_coverage_codes),
        "not_listed_stocks_with_val_rows": sorted(not_listed_codes_with_val),
        "not_listed_val_rows": not_listed_val_rows,
        "affected_review_dates": affected_review_dates,
        "top_removed_stocks": [
            {"code": c, "removed_rows": n}
            for c, n in removed_by_stock.most_common(20)
        ],
    }

    if not args.dry_run:
        with conn:
            store.upsert_validation(conn, [{
                "check_name": "valuation_clean_2018_2020",
                "n": removed_table_total,
                "summary_json": json.dumps(report, ensure_ascii=False),
            }])
            for key, value in {
                "raw_2018_2020_digest": raw_meta.get("raw_2018_2020_digest", ""),
                "valuation_clean_2018_2020_removed_rows": str(removed_table_total),
                "valuation_clean_2018_2020_removed_stocks": str(removed_table_stocks),
                "valuation_clean_2018_2020_done": date.today().isoformat(),
            }.items():
                conn.execute(
                    "INSERT INTO schema_meta(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
    conn.commit()
    conn.close()

    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[clean] 估值行 {total_val_before:,} -> {total_val_after:,}；"
          f"本次删除 {removed_this_run:,} 行/{removed_stocks_this_run} 只；"
          f"2018-2020 累计剔除 {removed_table_total:,} 行/{removed_table_stocks} 只")
    print(f"[clean] 2018-2020 剩余估值 {pre2021_remaining[0]:,} 行/{pre2021_remaining[1]} 只；"
          f"raw 查不到股票 {len(unavailable_codes)} 只 / 估值 {unavailable_val_rows} 行；"
          f"影响复核日 {len(affected_review_dates)} 个")
    print(f"[clean] 报告: {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
