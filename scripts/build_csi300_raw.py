"""Stage N2 前置：抓取沪深300并集 412 只有行情股票的同花顺 raw 全历史日线。

* 3 只退市股（price_data_available=0）按约定整只剔除，不抓；
* 区间 2023-01-03 ~ 2026-12-18；只写 raw（不落不稳定换手率）；
* 分批 + 断点续跑（checkpoint）+ 限流/失败记录；只写研究库，不碰生产库。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.models import ADJUST_RAW  # noqa: E402
from stockpassion.sources import ths  # noqa: E402
from stockpassion.throttle import ThrottledFetcher  # noqa: E402

DEFAULT_DB = ROOT / "data" / "research_v1.db"
DEFAULT_CHECKPOINT = ROOT / "data" / "csi300_raw_checkpoint.json"
DEFAULT_REPORT = ROOT / "data" / "reports" / "csi300_raw_v1" / "report.json"
START = date(2023, 1, 3)
END = date(2026, 12, 18)
THS_HEADERS = {"Referer": "https://stockpage.10jqka.com.cn/"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--checkpoint", type=Path, default=DEFAULT_CHECKPOINT)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--interval", type=float, default=0.05)
    parser.add_argument("--max-retries", type=int, default=4)
    parser.add_argument("--backoff-base", type=float, default=0.5)
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    conn = db.connect(args.db)
    db.init_db(conn)
    life = db.query_stock_life(conn)
    codes = [item["code"] for item in life if item["price_data_available"]]
    excluded = [item["code"] for item in life if not item["price_data_available"]]
    if len(codes) + len(excluded) != 415 or len(excluded) != 3:
        print(f"[拒绝] 范围锁死：要求 415 并集/3 只退市，实际 {len(codes)+len(excluded)}/{len(excluded)}")
        return 2

    checkpoint = {"completed": [], "failed": {}}
    if args.checkpoint.exists() and not args.fresh:
        loaded = json.loads(args.checkpoint.read_text(encoding="utf-8"))
        checkpoint = {
            "completed": list(loaded.get("completed", [])),
            "failed": dict(loaded.get("failed", {})),
        }
    completed = set(checkpoint["completed"])
    failed = dict(checkpoint["failed"])
    todo = [code for code in codes if code not in completed]
    if args.limit is not None:
        todo = todo[: args.limit]
    print(f"沪深300 raw：有行情 N={len(codes)}，退市剔除 N={len(excluded)}；"
          f"本次待抓 {len(todo)}，断点跳过 {len(codes) - len(todo)}")

    thread_local = threading.local()
    fetchers: list[ThrottledFetcher] = []
    lock = threading.Lock()

    def get_fetcher() -> ThrottledFetcher:
        fetcher = getattr(thread_local, "fetcher", None)
        if fetcher is None:
            fetcher = ThrottledFetcher(
                min_interval=args.interval, max_retries=args.max_retries,
                backoff_base=args.backoff_base, headers=THS_HEADERS)
            thread_local.fetcher = fetcher
            with lock:
                fetchers.append(fetcher)
        return fetcher

    def fetch_one(code: str):
        try:
            text = get_fetcher()(ths.full_history_url(code))
            bars = ths.parse_payload(
                text, code=code, adjust=ADJUST_RAW,
                date_from=START, date_to=END, include_turnover_rate=False)
            return code, bars, None
        except Exception as exc:
            return code, None, f"{type(exc).__name__}: {exc}"

    started = time.perf_counter()
    pending_bars = []
    pending_codes = []
    rows_written = 0
    failed_this_run = []
    empty_codes = []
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
        args.checkpoint.write_text(
            json.dumps(checkpoint, ensure_ascii=False, indent=1), encoding="utf-8")
        elapsed = time.perf_counter() - started
        print(f"  [批完成] {len(completed)}/{len(codes)}，本轮落库 {rows_written} 行，"
              f"失败 {len(failed)}，耗时 {elapsed:.1f}s", flush=True)
        pending_bars = []
        pending_codes = []
        last_flush = time.perf_counter()

    executor = ThreadPoolExecutor(max_workers=args.workers)
    try:
        futures = {executor.submit(fetch_one, code): code for code in todo}
        for future in as_completed(futures):
            code, bars, error = future.result()
            if error is not None:
                failed[code] = error
                failed_this_run.append({"code": code, "error": error})
            elif not bars:
                failed[code] = "empty_payload"
                empty_codes.append(code)
            else:
                pending_bars.extend(bars)
                pending_codes.append(code)
            if len(pending_codes) >= 20 or (time.perf_counter() - last_flush) > 15:
                flush()
        flush()
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
        checkpoint["completed"] = sorted(completed)
        checkpoint["failed"] = failed
        args.checkpoint.parent.mkdir(parents=True, exist_ok=True)
        args.checkpoint.write_text(
            json.dumps(checkpoint, ensure_ascii=False, indent=1), encoding="utf-8")

    elapsed = time.perf_counter() - started
    total_rows = db.count_bars(conn, adjust=ADJUST_RAW)
    digest = db.bars_digest(conn, adjust=ADJUST_RAW)
    summary = {
        "scope": "csi300_union_excluding_delisted",
        "window": [START.isoformat(), END.isoformat()],
        "codes_total": len(codes),
        "excluded_delisted": excluded,
        "completed_total": len(completed),
        "failed_total": len(failed),
        "failed_this_run": failed_this_run[:50],
        "empty_codes": empty_codes,
        "rows_written_this_run": rows_written,
        "db_rows_raw": total_rows,
        "elapsed_s": round(elapsed, 3),
        "raw_digest": digest,
        "aborted": aborted,
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    conn.close()
    print(f"完成：有行情完成 {len(completed)}/{len(codes)}，失败 {len(failed)}，"
          f"本轮落库 {rows_written} 行，耗时 {elapsed:.1f}s，raw 指纹={digest}")
    return 0 if len(completed) == len(codes) and not failed else 2


if __name__ == "__main__":
    raise SystemExit(main())
