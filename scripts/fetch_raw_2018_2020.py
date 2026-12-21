"""补抓 5,222 只活跃股 2018-01-02~2020-12-31 的 raw 日线，写入独立新库。

约束：
* 只写 data/raw_2018_2020.db，不覆盖现有 raw 2021-2026（value_full.db raw_bars /
  stockpassion.db bars raw）；抓取前后记录现有 raw 指纹并核对未变化；
* 同花顺 0.js 全历史 1 次/只，按区间过滤到 2018-2020；同花顺整只失败时先用腾讯
  分年兜底、再用新浪（datalen=3000）；同花顺成功但个别日期缺失时用腾讯/新浪补缺；
* 取不到标 unavailable/查不到，不估算、不回填；未上市（list_date > 2020-12-31）
  标 not_listed；
* 不重抓 2021-2026；不碰 data/stockpassion.db 与 data/pit.db。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.calendar import TradingCalendar  # noqa: E402
from stockpassion.models import ADJUST_RAW  # noqa: E402
from stockpassion.sources import sina, tencent, ths  # noqa: E402
from stockpassion.throttle import ThrottledFetcher  # noqa: E402

START = date(2018, 1, 2)
END = date(2020, 12, 31)
DEFAULT_DB = ROOT / "data" / "raw_2018_2020.db"
DEFAULT_SAMPLE = ROOT / "pilot" / "value_active5222.json"
DEFAULT_CALENDAR = ROOT / "tests" / "fixtures" / "calendar_ths_1A0001_2018_2020.json"
DEFAULT_CHECKPOINT = ROOT / "data" / "raw_2018_2020_checkpoint.json"
DEFAULT_REPORT = ROOT / "data" / "reports" / "raw_2018_2020_report.json"
VALUE_FULL_DB = ROOT / "data" / "value_full.db"
STOCKPASSION_DB = ROOT / "data" / "stockpassion.db"
THS_HEADERS = {"Referer": "https://stockpage.10jqka.com.cn/"}
TENCENT_HEADERS = {"Referer": "https://gu.qq.com/"}
SINA_HEADERS = {"Referer": "https://finance.sina.com.cn/"}
SINA_DATALEN = 3000

_DDL = """
CREATE TABLE IF NOT EXISTS raw_bars (
    code        TEXT NOT NULL,
    trade_date  TEXT NOT NULL,
    open        REAL NOT NULL,
    high        REAL NOT NULL,
    low         REAL NOT NULL,
    close       REAL NOT NULL,
    volume      INTEGER,
    amount      REAL,
    source      TEXT NOT NULL,
    PRIMARY KEY (code, trade_date)
);
CREATE TABLE IF NOT EXISTS trading_days (
    day TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS stock_coverage (
    code                TEXT PRIMARY KEY,
    status              TEXT NOT NULL,
    rows                INTEGER NOT NULL,
    expected_days       INTEGER NOT NULL,
    missing_days        INTEGER NOT NULL,
    first_date          TEXT,
    last_date           TEXT,
    list_date           TEXT,
    ths_rows            INTEGER NOT NULL,
    ths_error           TEXT,
    base_tencent_rows   INTEGER NOT NULL,
    base_sina_rows      INTEGER NOT NULL,
    tencent_filled      INTEGER NOT NULL,
    sina_filled         INTEGER NOT NULL,
    fallback_errors     TEXT,
    fetched_on          TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _sha256_bars(conn: sqlite3.Connection, table: str = "raw_bars") -> tuple[str, int]:
    hasher = hashlib.sha256()
    count = 0
    for row in conn.execute(
            f"SELECT code, trade_date, open, high, low, close, volume, amount, source "
            f"FROM {table} ORDER BY code, trade_date"):
        line = "|".join(repr(v) for v in row) + "\n"
        hasher.update(line.encode("utf-8"))
        count += 1
    return hasher.hexdigest(), count


def _existing_raw_fingerprints() -> dict[str, Any]:
    out: dict[str, Any] = {}
    if VALUE_FULL_DB.exists():
        conn = sqlite3.connect(f"file:{VALUE_FULL_DB}?mode=ro", uri=True)
        digest, count = _sha256_bars(conn)
        first, last, stocks = conn.execute(
            "SELECT MIN(trade_date), MAX(trade_date), COUNT(DISTINCT code) FROM raw_bars"
        ).fetchone()
        conn.close()
        out["value_full_raw_bars"] = {
            "digest": digest, "rows": count, "first": first, "last": last, "stocks": stocks,
        }
    if STOCKPASSION_DB.exists():
        conn = sqlite3.connect(f"file:{STOCKPASSION_DB}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        digest = db.bars_digest(conn, adjust=ADJUST_RAW)
        row = conn.execute(
            "SELECT COUNT(*), MIN(trade_date), MAX(trade_date), COUNT(DISTINCT code) "
            "FROM bars WHERE adjust='raw'").fetchone()
        conn.close()
        out["stockpassion_bars_raw"] = {
            "digest": digest, "rows": row[0], "first": row[1], "last": row[2], "stocks": row[3],
        }
    return out


def expected_days(first_date: date, calendar_days: list[date]) -> list[date]:
    for index, day in enumerate(calendar_days):
        if day >= first_date:
            return calendar_days[index:]
    return []


def fetch_ths_history(code: str, fetcher, start: date = START, end: date = END):
    try:
        text = fetcher(ths.full_history_url(code))
        bars = ths.parse_payload(
            text, code=code, adjust=ADJUST_RAW, date_from=start, date_to=end,
            include_turnover_rate=False)
        return bars, None
    except Exception as exc:
        return [], f"{type(exc).__name__}: {exc}"


def fetch_tencent_year(code: str, year: int, fetcher) -> dict[date, Any]:
    url = tencent.url_for(code, ADJUST_RAW, date(year, 1, 1), date(year, 12, 31))
    bars = tencent.parse_payload(fetcher(url), code=code, adjust=ADJUST_RAW)
    return {
        bar.trade_date: bar for bar in bars
        if bar.trade_date.year == year and START <= bar.trade_date <= END
    }


def fetch_sina_range(code: str, fetcher, start: date = START, end: date = END) -> dict[date, Any]:
    bars = sina.parse_payload(fetcher(sina.url_for(code, SINA_DATALEN)), code=code)
    return {
        bar.trade_date: bar for bar in bars
        if start <= bar.trade_date <= end
    }


def process_code(
    code: str,
    list_date: str | None,
    calendar_days: list[date],
    *,
    ths_fetcher,
    tencent_fetcher,
    sina_fetcher,
    start: date = START,
    end: date = END,
) -> dict[str, Any]:
    """单只股票：THS 全历史一次 → 缺失日腾讯/新浪补缺；不写库，便于测试。"""
    cal_range = [d for d in calendar_days if start <= d <= end]
    listed = date.fromisoformat(list_date) if list_date else None
    if listed is not None and listed > end:
        expected: list[date] = []
    else:
        first = max(listed, start) if listed else start
        expected = expected_days(first, cal_range)

    bars, ths_error = fetch_ths_history(code, ths_fetcher, start, end)
    ths_by = {bar.trade_date: bar for bar in bars}

    base_by = dict(ths_by)
    base_tencent = base_sina = 0
    fallback_errors: list[str] = []
    if not base_by and expected:
        tencent_all: dict[date, Any] = {}
        for year in range(start.year, end.year + 1):
            try:
                for d, bar in fetch_tencent_year(code, year, tencent_fetcher).items():
                    if start <= d <= end:
                        tencent_all[d] = bar
            except Exception as exc:
                fallback_errors.append(f"tencent {year}: {type(exc).__name__}: {exc}")
        for d, bar in tencent_all.items():
            base_by[d] = bar
            base_tencent += 1
        if not base_by:
            try:
                for d, bar in fetch_sina_range(code, sina_fetcher, start, end).items():
                    base_by[d] = bar
                    base_sina += 1
            except Exception as exc:
                fallback_errors.append(f"sina: {type(exc).__name__}: {exc}")

    missing = [d for d in expected if d not in base_by]
    fill_tencent: dict[date, Any] = {}
    fill_sina: dict[date, Any] = {}
    if missing and base_by:
        tencent_by: dict[date, Any] = {}
        for year in sorted({d.year for d in missing}):
            try:
                for d, bar in fetch_tencent_year(code, year, tencent_fetcher).items():
                    tencent_by[d] = bar
            except Exception as exc:
                fallback_errors.append(f"tencent {year}: {type(exc).__name__}: {exc}")
        remaining = []
        for d in missing:
            if d in tencent_by:
                fill_tencent[d] = tencent_by[d]
            else:
                remaining.append(d)
        if remaining:
            try:
                sina_by = fetch_sina_range(code, sina_fetcher, start, end)
            except Exception as exc:
                fallback_errors.append(f"sina: {type(exc).__name__}: {exc}")
                sina_by = {}
            for d in remaining:
                if d in sina_by:
                    fill_sina[d] = sina_by[d]

    merged = {**base_by, **fill_tencent, **fill_sina}
    merged_bars = [merged[d] for d in sorted(merged)]
    if not expected:
        status = "not_listed"
    elif merged_bars:
        status = "ok" if not ths_error else "ok_fallback"
    else:
        status = "unavailable"
    return {
        "code": code,
        "status": status,
        "list_date": list_date,
        "bars": merged_bars,
        "rows": len(merged_bars),
        "expected_days": len(expected),
        "missing_days": len(missing),
        "first_date": merged_bars[0].trade_date.isoformat() if merged_bars else None,
        "last_date": merged_bars[-1].trade_date.isoformat() if merged_bars else None,
        "ths_rows": len(ths_by),
        "ths_error": ths_error,
        "base_tencent_rows": base_tencent,
        "base_sina_rows": base_sina,
        "tencent_filled": len(fill_tencent),
        "sina_filled": len(fill_sina),
        "fallback_errors": fallback_errors,
    }


def _make_fetcher(kind: str, args) -> ThrottledFetcher:
    headers = {"ths": THS_HEADERS, "tencent": TENCENT_HEADERS, "sina": SINA_HEADERS}[kind]
    return ThrottledFetcher(
        min_interval=args.interval, max_retries=args.max_retries,
        backoff_base=args.backoff_base, max_rate_limit_hits=args.max_rate_limit_hits,
        headers=headers, timeout=35.0)


def _init_new_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(_DDL)
    return conn


def _upsert_meta(conn: sqlite3.Connection, items: dict[str, Any]) -> None:
    with conn:
        for key, value in items.items():
            if not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False, sort_keys=True)
            conn.execute(
                "INSERT INTO schema_meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def _insert_bars(conn: sqlite3.Connection, bars: list[Any]) -> int:
    if not bars:
        return 0
    rows = [(
        bar.code, bar.trade_date.isoformat(), float(bar.open), float(bar.high),
        float(bar.low), float(bar.close), int(bar.volume) if bar.volume is not None else None,
        float(bar.amount) if bar.amount is not None else None, bar.source,
    ) for bar in bars]
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO raw_bars "
            "(code, trade_date, open, high, low, close, volume, amount, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    return len(rows)


def _upsert_coverage(conn: sqlite3.Connection, summary: dict[str, Any], fetched_on: str) -> None:
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO stock_coverage "
            "(code, status, rows, expected_days, missing_days, first_date, last_date, list_date, "
            "ths_rows, ths_error, base_tencent_rows, base_sina_rows, tencent_filled, "
            "sina_filled, fallback_errors, fetched_on) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                summary["code"], summary["status"], summary["rows"], summary["expected_days"],
                summary["missing_days"], summary["first_date"], summary["last_date"],
                summary.get("list_date"), summary["ths_rows"], summary.get("ths_error"),
                summary["base_tencent_rows"], summary["base_sina_rows"],
                summary["tencent_filled"], summary["sina_filled"],
                json.dumps(summary.get("fallback_errors") or [], ensure_ascii=False),
                fetched_on,
            ))


def _summary_without_bars(result: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in result.items() if k != "bars"}


def _sample_codes(codes: list[str], coverage: dict[str, dict[str, Any]]) -> list[str]:
    """确定性抽 12 只：有数据的优先，按代码均匀取 12 只。"""
    have = [c for c in codes if coverage.get(c, {}).get("rows", 0) > 0]
    if len(have) <= 12:
        return have
    step = len(have) / 12
    return [have[int(i * step)] for i in range(12)]


def cross_check_samples(codes: list[str], coverage: dict[str, dict[str, Any]], fetchers: dict) -> list[dict]:
    out = []
    for code in _sample_codes(codes, coverage):
        # 从已完成结果重建库内该股 close（仅 2018-2020 有数据股票）
        db_rows = coverage.get(code, {}).get("close_map") or {}
        rec = {"code": code, "db_rows": len(db_rows), "sources": {}}
        for source_name in ("tencent", "sina"):
            try:
                rows: dict[str, float] = {}
                if source_name == "tencent":
                    for year in range(START.year, END.year + 1):
                        for d, bar in fetch_tencent_year(code, year, fetchers["tencent"]).items():
                            rows[d.isoformat()] = float(bar.close)
                else:
                    for d, bar in fetch_sina_range(code, fetchers["sina"], START, END).items():
                        rows[d.isoformat()] = float(bar.close)
                common = sorted(set(db_rows) & set(rows))
                diffs = [abs(float(db_rows[d]) - rows[d]) for d in common]
                rec["sources"][source_name] = {
                    "status": "ok", "common_dates": len(common),
                    "mismatch_close": sum(1 for x in diffs if x > 1e-9),
                    "max_abs_diff": max(diffs) if diffs else None,
                    "first_common": common[0] if common else None,
                    "last_common": common[-1] if common else None,
                }
            except Exception as exc:
                rec["sources"][source_name] = {
                    "status": "error", "error": f"{type(exc).__name__}: {exc}"}
        out.append(rec)
    return out


def run(args) -> int:
    started = time.perf_counter()
    if args.fresh and args.db.exists():
        args.db.unlink()
    if args.fresh and args.checkpoint.exists():
        args.checkpoint.unlink()
    calendar = TradingCalendar.from_json(args.calendar)
    calendar_days = list(calendar.days())
    sample = json.loads(args.sample.read_text(encoding="utf-8"))
    stocks = sample["stocks"]
    codes = [s["code"] for s in stocks]
    list_dates = {s["code"]: s.get("list_date") for s in stocks}
    if args.codes:
        wanted = {c.strip() for c in args.codes.split(",") if c.strip()}
        codes = [c for c in codes if c in wanted]
    if args.limit is not None:
        codes = codes[: args.limit]

    print(f"[raw18] 股票池 N={len(codes)}，日历 N={len(calendar_days)} "
          f"({calendar.coverage[0]}~{calendar.coverage[1]})，区间 {START}~{END}")
    before_fp = _existing_raw_fingerprints()
    print(f"[raw18] 抓取前现有 raw 指纹: value_full={before_fp.get('value_full_raw_bars', {}).get('digest')} "
          f"stockpassion={before_fp.get('stockpassion_bars_raw', {}).get('digest')}", flush=True)

    conn = _init_new_db(args.db)
    with conn:
        conn.executemany(
            "INSERT OR IGNORE INTO trading_days(day) VALUES(?)",
            [(d.isoformat(),) for d in calendar_days])

    checkpoint = {"version": 1, "window": [START.isoformat(), END.isoformat()], "completed": {}}
    if args.checkpoint.exists() and not args.fresh:
        loaded = json.loads(args.checkpoint.read_text(encoding="utf-8"))
        if loaded.get("window") == checkpoint["window"]:
            checkpoint = loaded
    completed: dict[str, dict] = checkpoint.get("completed", {})
    todo = [c for c in codes if c not in completed]
    print(f"[raw18] 本次待抓 {len(todo)} 只（断点跳过 {len(codes) - len(todo)} 只），线程 {args.workers}", flush=True)

    thread_local = threading.local()
    fetchers: dict[str, list[ThrottledFetcher]] = {"ths": [], "tencent": [], "sina": []}
    lock = threading.Lock()

    def get_fetcher(kind: str):
        key = f"fetcher_{kind}"
        f = getattr(thread_local, key, None)
        if f is None:
            f = _make_fetcher(kind, args)
            setattr(thread_local, key, f)
            with lock:
                fetchers[kind].append(f)
        return f

    def work(code: str):
        try:
            return process_code(
                code, list_dates.get(code), calendar_days,
                ths_fetcher=get_fetcher("ths"),
                tencent_fetcher=get_fetcher("tencent"),
                sina_fetcher=get_fetcher("sina"),
                start=START, end=END,
            )
        except Exception as exc:
            return {
                "code": code, "status": "unavailable", "list_date": list_dates.get(code),
                "bars": [], "rows": 0, "expected_days": 0, "missing_days": 0,
                "first_date": None, "last_date": None, "ths_rows": 0,
                "ths_error": f"{type(exc).__name__}: {exc}",
                "base_tencent_rows": 0, "base_sina_rows": 0,
                "tencent_filled": 0, "sina_filled": 0, "fallback_errors": [],
            }

    written_rows = 0
    done = 0
    fetched_on = date.today().isoformat()
    executor = ThreadPoolExecutor(max_workers=max(1, args.workers))
    try:
        futures = {executor.submit(work, code): code for code in todo}
        for future in as_completed(futures):
            result = future.result()
            code = result["code"]
            bars = result.get("bars") or []
            written_rows += _insert_bars(conn, bars)
            summary = _summary_without_bars(result)
            completed[code] = summary
            _upsert_coverage(conn, summary, fetched_on)
            done += 1
            if done % args.progress_every == 0:
                checkpoint["completed"] = completed
                args.checkpoint.parent.mkdir(parents=True, exist_ok=True)
                args.checkpoint.write_text(
                    json.dumps(checkpoint, ensure_ascii=False, indent=1), encoding="utf-8")
                conn.commit()
                print(f"  [进度] {done}/{len(todo)} 只，本轮落库 {written_rows} 行，"
                      f"耗时 {time.perf_counter() - started:.1f}s", flush=True)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
        checkpoint["completed"] = completed
        args.checkpoint.parent.mkdir(parents=True, exist_ok=True)
        args.checkpoint.write_text(
            json.dumps(checkpoint, ensure_ascii=False, indent=1), encoding="utf-8")
        conn.commit()

    # 补齐断点跳过股票的 coverage（如果从 checkpoint 恢复但库内缺失）
    for code in codes:
        if code in completed and not conn.execute(
                "SELECT 1 FROM stock_coverage WHERE code=?", (code,)).fetchone():
            _upsert_coverage(conn, completed[code], fetched_on)

    raw_digest, raw_rows = _sha256_bars(conn)
    actual_stocks = conn.execute("SELECT COUNT(DISTINCT code) FROM raw_bars").fetchone()[0]
    per_year = {
        row[0]: row[1] for row in conn.execute(
            "SELECT substr(trade_date,1,4), COUNT(*) FROM raw_bars GROUP BY 1 ORDER BY 1")
    }
    source_counts = {
        row[0]: row[1] for row in conn.execute(
            "SELECT source, COUNT(*) FROM raw_bars GROUP BY source ORDER BY source")
    }
    status_counts = {
        row[0]: row[1] for row in conn.execute(
            "SELECT status, COUNT(*) FROM stock_coverage GROUP BY status ORDER BY status")
    }
    summaries = {c: completed[c] for c in codes if c in completed}
    unavailable = sorted(c for c, s in summaries.items() if s.get("status") == "unavailable")
    not_listed = sorted(c for c, s in summaries.items() if s.get("status") == "not_listed")
    ok_fallback = sorted(c for c, s in summaries.items() if s.get("status") == "ok_fallback")
    zero_expected = sum(1 for s in summaries.values() if s.get("expected_days", 0) == 0)
    missing_days_total = sum(s.get("missing_days", 0) for s in summaries.values())
    after_fp = _existing_raw_fingerprints()
    unchanged = {
        key: before_fp.get(key, {}).get("digest") == after_fp.get(key, {}).get("digest")
        for key in before_fp
    }

    sample_check = []
    if not args.skip_sample_check and summaries:
        sample_fetchers = {
            "tencent": _make_fetcher("tencent", args),
            "sina": _make_fetcher("sina", args),
        }
        # 给抽样股票准备 close_map（从新库查）
        for code in _sample_codes(codes, summaries):
            summaries[code] = {
                **summaries[code],
                "close_map": {
                    r[0]: r[1] for r in conn.execute(
                        "SELECT trade_date, close FROM raw_bars WHERE code=? ORDER BY trade_date",
                        (code,))
                },
            }
        sample_check = cross_check_samples(codes, summaries, sample_fetchers)
        for rec in sample_check:
            t = rec["sources"].get("tencent", {})
            s = rec["sources"].get("sina", {})
            print(f"  [抽样] {rec['code']} 腾讯={t.get('status')} 共同{t.get('common_dates')} "
                  f"差{t.get('mismatch_close')} | 新浪={s.get('status')} "
                  f"共同{s.get('common_dates')} 差{s.get('mismatch_close')}", flush=True)

    stats = {
        kind: {
            "requests": sum(f.stats.requests for f in fl),
            "retries": sum(f.stats.retries for f in fl),
            "rate_limit_hits": sum(f.stats.rate_limit_hits for f in fl),
            "transient_errors": sum(f.stats.transient_errors for f in fl),
        } for kind, fl in fetchers.items()
    }
    elapsed = time.perf_counter() - started
    report = {
        "window": [START.isoformat(), END.isoformat()],
        "calendar_days": len(calendar_days),
        "universe_codes": len(codes),
        "raw": {
            "rows": raw_rows,
            "written_this_run": written_rows,
            "actual_stocks": actual_stocks,
            "by_year": per_year,
            "source_counts": source_counts,
            "digest": raw_digest,
            "db_size_bytes": args.db.stat().st_size if args.db.exists() else 0,
            "elapsed_s": round(elapsed, 3),
        },
        "coverage": {
            "status_counts": status_counts,
            "unavailable_codes": unavailable,
            "not_listed_codes_count": len(not_listed),
            "ok_fallback_codes": ok_fallback,
            "missing_days_total": missing_days_total,
            "zero_expected": zero_expected,
            "ths_error_count": sum(1 for s in summaries.values() if s.get("ths_error")),
            "fallback_error_count": sum(1 for s in summaries.values() if s.get("fallback_errors")),
            "fallback_totals": {
                "base_tencent_rows": sum(s.get("base_tencent_rows", 0) for s in summaries.values()),
                "base_sina_rows": sum(s.get("base_sina_rows", 0) for s in summaries.values()),
                "tencent_filled": sum(s.get("tencent_filled", 0) for s in summaries.values()),
                "sina_filled": sum(s.get("sina_filled", 0) for s in summaries.values()),
            },
        },
        "existing_raw_fingerprints_before": before_fp,
        "existing_raw_fingerprints_after": after_fp,
        "existing_raw_unchanged": unchanged,
        "sample_check": sample_check,
        "stats": stats,
        "completed_total": len(completed),
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _upsert_meta(conn, {
        "window": report["window"],
        "calendar_source": calendar.source,
        "fetched_on": fetched_on,
        "raw_2018_2020_digest": raw_digest,
        "raw_2018_2020_rows": raw_rows,
        "raw_2018_2020_stocks": actual_stocks,
        "existing_raw_unchanged": unchanged,
        "existing_value_full_raw_digest_before": before_fp.get("value_full_raw_bars", {}).get("digest"),
        "existing_value_full_raw_digest_after": after_fp.get("value_full_raw_bars", {}).get("digest"),
        "existing_stockpassion_raw_digest_before": before_fp.get("stockpassion_bars_raw", {}).get("digest"),
        "existing_stockpassion_raw_digest_after": after_fp.get("stockpassion_bars_raw", {}).get("digest"),
    })
    conn.commit()
    conn.close()

    print("\n=== 汇总 ===")
    print(f"raw 行数={raw_rows}（本次写入 {written_rows}），实际股票数={actual_stocks}/{len(codes)}")
    print(f"按年={per_year}；来源={source_counts}")
    print(f"覆盖状态={status_counts}；unavailable={len(unavailable)}；not_listed={len(not_listed)}；"
          f"ok_fallback={len(ok_fallback)}；missing_days_total={missing_days_total}")
    print(f"现有 raw 指纹未变: {unchanged}")
    print(f"raw 指纹={raw_digest}，DB={report['raw']['db_size_bytes']} bytes，耗时={elapsed:.1f}s")
    print(f"报告: {args.report}")
    return 0 if not unavailable and all(unchanged.values()) else 2


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--sample", type=Path, default=DEFAULT_SAMPLE)
    parser.add_argument("--calendar", type=Path, default=DEFAULT_CALENDAR)
    parser.add_argument("--checkpoint", type=Path, default=DEFAULT_CHECKPOINT)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--interval", type=float, default=0.03)
    parser.add_argument("--max-retries", type=int, default=4)
    parser.add_argument("--backoff-base", type=float, default=0.5)
    parser.add_argument("--max-rate-limit-hits", type=int, default=8)
    parser.add_argument("--progress-every", type=int, default=100)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--codes", type=str, default=None)
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument("--skip-sample-check", action="store_true")
    args = parser.parse_args()
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
