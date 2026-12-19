"""全量 raw（不复权）+ 增量更新（P0-1 / 全量 raw）。

范围：沪深 A 股（不含北交所，5222 只），日历覆盖 2023-01-03 ~ 最新交易日（960 天）。
数据：同花顺 ``00/0.js`` 不复权全历史报文（一只票一次请求），过滤到区间后只写 raw。

用法：
    python scripts/full_raw_ingest.py --mode full
    python scripts/full_raw_ingest.py --mode full --limit 50   # 小批冒烟
    python scripts/full_raw_ingest.py --mode incremental       # 非交易日 no-op

特性：
* 8 线程抓取（每线程独立节流），限流退避；累计限流达到阈值即中止并保留断点；
* 每 20 只落库一次并写断点文件（data/full_raw_checkpoint.json），可断点续跑；
* 每批记录成功/失败/跳过；失败写入报告与断点，不静默；
* 初始化覆盖台账：全部 5222 只先标 uncollected（未覆盖），不写 qfq。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.calendar import CalendarCoverageError, TradingCalendar  # noqa: E402
from stockpassion.models import ADJUST_RAW  # noqa: E402
from stockpassion.recompute import latest_trading_day, refresh_all_qfq  # noqa: E402
from stockpassion.sources import ths  # noqa: E402
from stockpassion.throttle import ThrottledFetcher  # noqa: E402
from stockpassion.universe import BOARDS, load_snapshot, standard_code  # noqa: E402

DEFAULT_START = date(2023, 1, 3)
DEFAULT_SNAPSHOT = ROOT / "pilot" / "universe_snapshot_20261219.csv"
DEFAULT_CALENDAR = ROOT / "tests" / "fixtures" / "calendar_ths_1A0001_2023_2026.json"
DEFAULT_DB = ROOT / "data" / "stockpassion.db"
DEFAULT_CHECKPOINT = ROOT / "data" / "full_raw_checkpoint.json"
DEFAULT_REPORT = ROOT / "data" / "reports" / "full_raw_report.json"
THS_HEADERS = {"Referer": "https://stockpage.10jqka.com.cn/"}


def load_universe(snapshot_path: Path):
    entries = load_snapshot(snapshot_path)
    return [entry for entry in entries if entry.board in BOARDS]


def incremental_noop_reason(calendar: TradingCalendar, as_of: date, max_db_date: date | None) -> str | None:
    """返回非 None 表示增量应 no-op。"""
    target = latest_trading_day(calendar, as_of)
    if max_db_date is not None and max_db_date >= target:
        try:
            trading = calendar.is_trading_day(as_of)
        except CalendarCoverageError:
            trading = False  # 超出日历覆盖（如最新交易日之后的周末），按非交易日处理
        if not trading:
            return f"非交易日 {as_of}，库内已覆盖到最新交易日 {target}，no-op"
        return f"库内已覆盖到最新交易日 {target}，no-op"
    return None


def run_full(args, universe, calendar, conn) -> dict:
    start, end = args.start, args.end
    std_by_raw = {entry.code: standard_code(entry.symbol) for entry in universe}
    codes = [standard_code(entry.symbol) for entry in universe]
    db.ensure_uncollected(conn, codes, note="全量 raw 入库初始：未采集公司行为")

    checkpoint = {"version": 1, "mode": "full", "window": [start.isoformat(), end.isoformat()],
                  "completed": [], "failed": {}}
    if args.checkpoint.exists() and not args.fresh:
        loaded = json.loads(args.checkpoint.read_text(encoding="utf-8"))
        if loaded.get("window") == checkpoint["window"]:
            checkpoint = loaded
            print(f"断点续跑：已完成 {len(checkpoint['completed'])} 只，"
                  f"待重试失败 {len(checkpoint['failed'])} 只")
    # 兼容旧断点里的 6 位代码，统一成标准代码
    completed = {std_by_raw.get(code, code) for code in checkpoint["completed"]}
    failed = {std_by_raw.get(code, code): err for code, err in checkpoint["failed"].items()}
    todo = [code for code in codes if code not in completed]
    if args.limit is not None:
        todo = todo[: args.limit]
    print(f"全量 raw：股票池 N={len(codes)}，日历 N={len(calendar)} "
          f"({calendar.coverage[0]} ~ {calendar.coverage[1]})，区间 {start} ~ {end}")
    print(f"本次待抓 {len(todo)} 只（断点跳过 {len(codes) - len(todo)} 只），"
          f"线程 {args.workers}，限流上限 {args.max_total_rate_limit_hits} 次")

    thread_local = threading.local()
    fetchers: list[ThrottledFetcher] = []
    lock = threading.Lock()

    def get_fetcher() -> ThrottledFetcher:
        fetcher = getattr(thread_local, "fetcher", None)
        if fetcher is None:
            fetcher = ThrottledFetcher(
                min_interval=args.interval,
                max_retries=args.max_retries,
                backoff_base=args.backoff_base,
                max_rate_limit_hits=args.max_rate_limit_hits,
                headers=THS_HEADERS,
            )
            thread_local.fetcher = fetcher
            with lock:
                fetchers.append(fetcher)
        return fetcher

    def fetch_one(code: str):
        fetcher = get_fetcher()
        try:
            text = fetcher(ths.full_history_url(code))
            bars = ths.parse_payload(
                text, code=code, adjust=ADJUST_RAW, date_from=start, date_to=end)
            return code, bars, None
        except Exception as exc:  # 单只失败不拖垮全局，记录后继续
            return code, None, f"{type(exc).__name__}: {exc}"

    started = time.perf_counter()
    pending_bars = []
    pending_codes = []
    rows_written = 0
    attempted = 0
    failed_this_run = []
    skipped_empty = []
    aborted = None
    last_flush = time.perf_counter()

    def flush():
        nonlocal pending_bars, pending_codes, rows_written, last_flush
        if not pending_codes:
            return
        db.upsert_bars(conn, pending_bars)
        rows_written += len(pending_bars)
        for code in pending_codes:
            completed.add(code)
            failed.pop(code, None)
        checkpoint["completed"] = sorted(completed)
        checkpoint["failed"] = failed
        args.checkpoint.parent.mkdir(parents=True, exist_ok=True)
        args.checkpoint.write_text(json.dumps(checkpoint, ensure_ascii=False, indent=1), encoding="utf-8")
        elapsed = time.perf_counter() - started
        print(f"  [批完成] 累计 {len(completed)}/{len(codes)} 只，"
              f"本轮落库 {rows_written} 行，失败 {len(failed)}，耗时 {elapsed:.1f}s", flush=True)
        pending_bars = []
        pending_codes = []
        last_flush = time.perf_counter()

    executor = ThreadPoolExecutor(max_workers=args.workers)
    try:
        futures = {executor.submit(fetch_one, code): code for code in todo}
        for future in as_completed(futures):
            code, bars, error = future.result()
            attempted += 1
            if error is not None:
                failed[code] = error
                failed_this_run.append({"code": code, "error": error})
            elif not bars:
                skipped_empty.append(code)
                completed.add(code)  # 空数据（如区间内未上市）不是失败，记录为跳过
                pending_codes.append(code)  # 触发断点记录（无行可写）
            else:
                pending_bars.extend(bars)
                pending_codes.append(code)
            if len(pending_codes) >= args.flush_every or (time.perf_counter() - last_flush) > 30:
                flush()
            total_rate_limits = sum(f.stats.rate_limit_hits for f in fetchers)
            if total_rate_limits >= args.max_total_rate_limit_hits:
                aborted = f"累计限流 {total_rate_limits} 次，达到中止阈值 {args.max_total_rate_limit_hits}"
                for pending_future in futures:
                    pending_future.cancel()
                break
            if args.max_seconds is not None and (time.perf_counter() - started) > args.max_seconds:
                aborted = f"耗时超过 --max-seconds {args.max_seconds}"
                for pending_future in futures:
                    pending_future.cancel()
                break
        flush()
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
        checkpoint["completed"] = sorted(completed)
        checkpoint["failed"] = failed
        args.checkpoint.parent.mkdir(parents=True, exist_ok=True)
        args.checkpoint.write_text(
            json.dumps(checkpoint, ensure_ascii=False, indent=1), encoding="utf-8")

    elapsed = time.perf_counter() - started
    stats = {
        "requests": sum(f.stats.requests for f in fetchers),
        "retries": sum(f.stats.retries for f in fetchers),
        "rate_limit_hits": sum(f.stats.rate_limit_hits for f in fetchers),
        "transient_errors": sum(f.stats.transient_errors for f in fetchers),
        "sleep_seconds": round(sum(f.stats.sleep_seconds for f in fetchers), 3),
    }
    total_rows = db.count_bars(conn, adjust=ADJUST_RAW)
    digest = db.bars_digest(conn, adjust=ADJUST_RAW)
    summary = {
        "mode": "full",
        "window": [start.isoformat(), end.isoformat()],
        "universe": len(codes),
        "calendar_days": len(calendar),
        "planned_this_run": len(todo),
        "attempted": attempted,
        "completed_total": len(completed),
        "failed_total": len(failed),
        "failed_this_run": failed_this_run[:50],
        "failed_count_this_run": len(failed_this_run),
        "skipped_empty": len(skipped_empty),
        "skipped_resume": len(codes) - len(todo),
        "rows_written_this_run": rows_written,
        "db_rows_raw": total_rows,
        "elapsed_s": round(elapsed, 3),
        "digest": digest,
        "stats": stats,
        "aborted": aborted,
    }
    return summary


def run_incremental(args, universe, calendar, conn) -> dict:
    as_of = args.as_of or date.today()
    target = latest_trading_day(calendar, as_of)
    row = conn.execute(
        "SELECT MAX(trade_date) FROM bars WHERE adjust = 'raw'").fetchone()
    max_db_date = date.fromisoformat(row[0]) if row[0] else None
    reason = incremental_noop_reason(calendar, as_of, max_db_date)
    digest = db.bars_digest(conn, adjust=ADJUST_RAW)
    total_rows = db.count_bars(conn, adjust=ADJUST_RAW)
    if reason is not None:
        print(f"[增量] {reason}")
        print(f"[增量] 行数 {total_rows}，指纹 {digest}")
        return {
            "mode": "incremental", "as_of": as_of.isoformat(), "target": target.isoformat(),
            "noop": True, "reason": reason, "rows": total_rows, "digest": digest,
        }

    # 每只票最后日期 -> 需要补的区间
    last_rows = conn.execute(
        "SELECT code, MAX(trade_date) FROM bars WHERE adjust = 'raw' GROUP BY code").fetchall()
    last_by_code = {row[0]: date.fromisoformat(row[1]) for row in last_rows}
    codes = [standard_code(entry.symbol) for entry in universe]
    todo = []
    for code in codes:
        last = last_by_code.get(code)
        if last is not None and last >= target:
            continue
        todo.append((code, (last + timedelta(days=1)) if last else args.start))
    print(f"[增量] as_of={as_of} 目标最新交易日={target}；需更新 {len(todo)} 只")

    thread_local = threading.local()
    fetchers: list[ThrottledFetcher] = []
    lock = threading.Lock()

    def get_fetcher():
        fetcher = getattr(thread_local, "fetcher", None)
        if fetcher is None:
            fetcher = ThrottledFetcher(
                min_interval=args.interval, max_retries=args.max_retries,
                backoff_base=args.backoff_base, max_rate_limit_hits=args.max_rate_limit_hits,
                headers=THS_HEADERS)
            thread_local.fetcher = fetcher
            with lock:
                fetchers.append(fetcher)
        return fetcher

    def fetch_one(item):
        code, start = item
        fetcher = get_fetcher()
        try:
            source = ths.ThsDailyBarSource(fetcher=fetcher)
            bars = source.fetch_bars(code, start, target, adjust=ADJUST_RAW)
            return code, bars, None
        except Exception as exc:
            return code, None, f"{type(exc).__name__}: {exc}"

    started = time.perf_counter()
    failures = []
    updated = 0
    rows_written = 0
    aborted = None
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = [executor.submit(fetch_one, item) for item in todo]
        for future in as_completed(futures):
            code, bars, error = future.result()
            if error is not None:
                failures.append({"code": code, "error": error})
                continue
            if bars:
                db.upsert_bars(conn, bars)
                rows_written += len(bars)
            updated += 1
            if sum(f.stats.rate_limit_hits for f in fetchers) >= args.max_total_rate_limit_hits:
                aborted = "累计限流达到中止阈值"
                for pending_future in futures:
                    pending_future.cancel()
                break

    qfq_summary = refresh_all_qfq(conn, basis_date=target, calendar=calendar)
    elapsed = time.perf_counter() - started
    total_rows = db.count_bars(conn, adjust=ADJUST_RAW)
    digest = db.bars_digest(conn, adjust=ADJUST_RAW)
    print(f"[增量] 更新 {updated} 只，写入 {rows_written} 行，失败 {len(failures)}，耗时 {elapsed:.1f}s")
    print(f"[增量] qfq 重算：computed={qfq_summary['computed']} failed={qfq_summary['failed']} "
          f"purged_ineligible={qfq_summary['purged_ineligible_rows']}")
    print(f"[增量] 行数 {total_rows}，指纹 {digest}")
    return {
        "mode": "incremental", "as_of": as_of.isoformat(), "target": target.isoformat(),
        "noop": False, "updated": updated, "rows_written": rows_written,
        "failures": failures[:50], "failure_count": len(failures),
        "rows": total_rows, "digest": digest, "elapsed_s": round(elapsed, 3),
        "qfq": qfq_summary, "aborted": aborted,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("full", "incremental"), default="full")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--snapshot", type=Path, default=DEFAULT_SNAPSHOT)
    parser.add_argument("--calendar", type=Path, default=DEFAULT_CALENDAR)
    parser.add_argument("--start", type=date.fromisoformat, default=DEFAULT_START)
    parser.add_argument("--end", type=date.fromisoformat, default=None)
    parser.add_argument("--as-of", type=date.fromisoformat, default=None)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--interval", type=float, default=0.05)
    parser.add_argument("--max-retries", type=int, default=3)
    parser.add_argument("--backoff-base", type=float, default=1.0)
    parser.add_argument("--max-rate-limit-hits", type=int, default=3)
    parser.add_argument("--max-total-rate-limit-hits", type=int, default=10)
    parser.add_argument("--flush-every", type=int, default=20)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--max-seconds", type=float, default=None)
    parser.add_argument("--checkpoint", type=Path, default=DEFAULT_CHECKPOINT)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--fresh", action="store_true")
    args = parser.parse_args()

    calendar = TradingCalendar.from_json(args.calendar)
    args.end = args.end or calendar.coverage[1]
    universe = load_universe(args.snapshot)
    conn = db.connect(args.db)
    db.init_db(conn)
    db.save_trading_days(conn, calendar)

    if args.mode == "full":
        summary = run_full(args, universe, calendar, conn)
    else:
        summary = run_incremental(args, universe, calendar, conn)
    conn.close()

    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("\n=== 汇总 ===")
    for key in ("mode", "universe", "calendar_days", "completed_total", "failed_total",
                "skipped_empty", "rows_written_this_run", "db_rows_raw", "elapsed_s",
                "digest", "aborted", "noop", "reason", "updated", "rows", "failure_count"):
        if key in summary:
            print(f"  {key}: {summary[key]}")
    if summary.get("stats"):
        print(f"  stats: {summary['stats']}")
    print(f"报告已写入 {args.report}")
    ok = summary.get("aborted") is None and summary.get("failed_total", 0) == 0 \
        and summary.get("failure_count", 0) == 0
    return 0 if ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
