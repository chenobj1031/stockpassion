"""从源重建 data/stockpassion.db：只做 raw 日线（2021-01-04 ~ 2026-12-18）+ H00985 基准。

范围与口径：
* schema 使用现有 v8（db.init_db；benchmark_h00985 表为 v8 内加法表）；
* 股票池：当前沪深 A（不含北交所、不含退市股），由新浪快照重新取并与旧快照核对；
* raw 主源：同花顺 ``00/0.js`` 全历史一次请求后过滤到区间，换手率列统一置 NULL；
* 补缺：腾讯（按缺失年份分段）+ 新浪（datalen=2000 一次取全区间），只补缺失日，
  不覆盖同花顺已有行；三源同缺的日期逐条记录并标「原因查不到」；
* 基准：中证 H00985 全收益，只存 2021-01-04 起并与交易日历对齐；
* 不建公司行为/qfq，不写财务/估值，不碰生产库。

用法：
    python scripts/rebuild_raw_2021_2026.py --fresh
    python scripts/rebuild_raw_2021_2026.py --fresh --limit 20   # 小批冒烟
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.calendar import TradingCalendar  # noqa: E402
from stockpassion.models import ADJUST_RAW  # noqa: E402
from stockpassion.sources import sina, tencent, ths  # noqa: E402
from stockpassion.throttle import ThrottledFetcher  # noqa: E402
from stockpassion.universe import BOARDS, load_snapshot, standard_code  # noqa: E402
from stockpassion.value_poc import sources as poc_sources  # noqa: E402

START = date(2021, 1, 4)
END = date(2026, 12, 18)
DEFAULT_DB = ROOT / "data" / "stockpassion.db"
DEFAULT_SNAPSHOT = ROOT / "data" / "universe_snapshot_20261220.csv"
OLD_SNAPSHOT = ROOT / "pilot" / "universe_snapshot_20261219.csv"
DEFAULT_CALENDAR = ROOT / "tests" / "fixtures" / "calendar_ths_1A0001_2021_2026.json"
DEFAULT_CHECKPOINT = ROOT / "data" / "raw_rebuild_checkpoint.json"
DEFAULT_REPORT = ROOT / "data" / "reports" / "raw_rebuild_2021_2026_report.json"
DEFAULT_GAPS = ROOT / "data" / "reports" / "raw_rebuild_2021_2026_three_source_missing.csv"
THS_HEADERS = {"Referer": "https://stockpage.10jqka.com.cn/"}
TENCENT_HEADERS = {"Referer": "https://gu.qq.com/"}
SINA_HEADERS = {"Referer": "https://finance.sina.com.cn/"}


def expected_days(first_date: date, calendar_days: list[date]) -> list[date]:
    """从首个可得日（上市/数据首日）起，到区间末尾的应有交易日。"""
    for index, day in enumerate(calendar_days):
        if day >= first_date:
            return calendar_days[index:]
    return []


def fetch_ths_history(code: str, fetcher, start: date = START, end: date = END):
    """同花顺 0.js 一次取全历史后过滤；返回 (bars, full_dates, error)。"""
    try:
        text = fetcher(ths.full_history_url(code))
        full_dates = ths.dates_from_payload(text)
        bars = ths.parse_payload(
            text, code=code, adjust=ADJUST_RAW, date_from=start, date_to=end,
            include_turnover_rate=False)
        return bars, full_dates, None
    except Exception as exc:
        return [], [], f"{type(exc).__name__}: {exc}"


def fetch_tencent_year(code: str, year: int, fetcher) -> dict[date, object]:
    url = tencent.url_for(code, ADJUST_RAW, date(year, 1, 1), date(year, 12, 31))
    bars = tencent.parse_payload(fetcher(url), code=code, adjust=ADJUST_RAW)
    return {
        bar.trade_date: bar for bar in bars
        if bar.trade_date.year == year and START <= bar.trade_date <= END
    }


def fetch_sina_range(code: str, fetcher, start: date = START, end: date = END) -> dict[date, object]:
    bars = sina.parse_payload(fetcher(sina.url_for(code, 2000)), code=code)
    return {
        bar.trade_date: bar for bar in bars
        if start <= bar.trade_date <= end
    }


def process_code(
    code: str,
    calendar_days: list[date],
    *,
    ths_fetcher,
    tencent_fetcher,
    sina_fetcher,
    start: date = START,
    end: date = END,
) -> dict:
    """单只股票：THS 全历史 → 识别缺口 → 腾讯/新浪补缺 → 汇总。

    纯抓取/解析/合并逻辑；不写库，便于测试注入真实报文 fixture。
    """
    cal_range = [d for d in calendar_days if start <= d <= end]
    ths_error = None
    full_dates: list[date] = []
    ths_by: dict[date, object] = {}
    bars, full_dates, ths_error = fetch_ths_history(code, ths_fetcher, start, end)
    for bar in bars:
        ths_by[bar.trade_date] = bar

    base_tencent = base_sina = 0
    base_by = dict(ths_by)
    if not base_by:
        # 同花顺整只不可用：先用腾讯分年、再用新浪兜底；仍无数据则如实记空
        tencent_all: dict[date, object] = {}
        for year in range(start.year, end.year + 1):
            try:
                for d, bar in fetch_tencent_year(code, year, tencent_fetcher).items():
                    if start <= d <= end:
                        tencent_all[d] = bar
            except Exception:
                continue
        for d, bar in tencent_all.items():
            base_by[d] = bar
            base_tencent += 1
        if not base_by:
            try:
                for d, bar in fetch_sina_range(code, sina_fetcher, start, end).items():
                    base_by[d] = bar
                    base_sina += 1
            except Exception:
                pass
        if base_by:
            full_dates = sorted(base_by)

    if full_dates:
        first_date = min(full_dates)
    elif base_by:
        first_date = min(base_by)
    else:
        first_date = start
    expected = expected_days(first_date, cal_range)
    missing = [d for d in expected if d not in base_by]

    fill_tencent: dict[date, object] = {}
    fill_sina: dict[date, object] = {}
    three_missing: list[str] = []
    fallback_errors: list[str] = []
    if missing:
        tencent_by: dict[date, object] = {}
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
        sina_ok = False
        sina_by: dict[date, object] = {}
        if remaining:
            try:
                sina_by = fetch_sina_range(code, sina_fetcher, start, end)
                sina_ok = True
            except Exception as exc:
                fallback_errors.append(f"sina: {type(exc).__name__}: {exc}")
        for d in remaining:
            if d in sina_by:
                fill_sina[d] = sina_by[d]
            elif sina_ok:
                three_missing.append(d.isoformat())

    merged = {**base_by, **fill_tencent, **fill_sina}
    merged_bars = [merged[d] for d in sorted(merged)]
    return {
        "code": code,
        "bars": merged_bars,
        "rows": len(merged_bars),
        "ths_rows": len(ths_by),
        "expected_days": len(expected),
        "first_expected": expected[0].isoformat() if expected else None,
        "tencent_filled": len(fill_tencent),
        "sina_filled": len(fill_sina),
        "base_tencent_rows": base_tencent,
        "base_sina_rows": base_sina,
        "three_missing": three_missing,
        "ths_error": ths_error,
        "fallback_errors": fallback_errors,
    }


def _summary_without_bars(result: dict) -> dict:
    return {k: v for k, v in result.items() if k != "bars"}


def _make_fetcher(kind: str, args) -> ThrottledFetcher:
    headers = {"ths": THS_HEADERS, "tencent": TENCENT_HEADERS, "sina": SINA_HEADERS}[kind]
    return ThrottledFetcher(
        min_interval=args.interval, max_retries=args.max_retries,
        backoff_base=args.backoff_base, max_rate_limit_hits=args.max_rate_limit_hits,
        headers=headers, timeout=30.0)


def _compare_snapshots(new_path: Path, old_path: Path) -> dict | None:
    if not new_path.exists() or not old_path.exists():
        return None
    def load(path):
        entries = load_snapshot(path)
        return {e.symbol: e for e in entries if e.board in BOARDS}, len(entries)
    new, new_total = load(new_path)
    old, old_total = load(old_path)
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    renamed = sorted(k for k in set(new) & set(old) if new[k].name != old[k].name)
    return {
        "new_snapshot": str(new_path), "old_snapshot": str(old_path),
        "new_total_all_boards": new_total, "old_total_all_boards": old_total,
        "new_shsz": len(new), "old_shsz": len(old),
        "added": len(added), "removed": len(removed),
        "added_examples": added[:20], "removed_examples": removed[:20],
        "renamed": len(renamed),
    }


def _sample_codes(entries, summaries: dict, conn) -> list[dict]:
    """确定性抽 12 只：3 科创、3 ST、3 创业板、3 沪主板（优先有 raw 行）。"""
    has_rows = {
        row[0] for row in conn.execute(
            "SELECT DISTINCT code FROM bars WHERE adjust='raw'")
    }
    picked: list[dict] = []
    used: set[str] = set()

    def add(group: str, predicate, n: int):
        for e in sorted(entries, key=lambda x: x.symbol):
            code = standard_code(e.symbol)
            if len([p for p in picked if p["group"] == group]) >= n:
                break
            if code in used or code not in has_rows or not predicate(e):
                continue
            picked.append({"group": group, "code": code, "name": e.name, "board": e.board})
            used.add(code)

    add("科创板", lambda e: e.board == "科创板", 3)
    add("ST", lambda e: "ST" in e.name.upper(), 3)
    add("创业板", lambda e: e.board == "创业板", 3)
    add("沪主板", lambda e: e.board == "沪主板", 3)
    # 不足 12 时用其余有数据股票补齐
    if len(picked) < 12:
        for e in sorted(entries, key=lambda x: x.symbol):
            code = standard_code(e.symbol)
            if len(picked) >= 12:
                break
            if code in used or code not in has_rows:
                continue
            picked.append({"group": "补充", "code": code, "name": e.name, "board": e.board})
            used.add(code)
    return picked


def cross_check_samples(conn, entries, summaries, fetchers: dict) -> list[dict]:
    """抽 12 只：腾讯分年 + 新浪全区间，与库内 raw 收盘逐日比对。"""
    out = []
    for sample in _sample_codes(entries, summaries, conn):
        code = sample["code"]
        db_rows = {
            row["trade_date"]: row["close"]
            for row in conn.execute(
                "SELECT trade_date, close FROM bars WHERE code=? AND adjust='raw' "
                "ORDER BY trade_date", (code,))
        }
        rec = {**sample, "db_rows": len(db_rows), "sources": {}}
        for source_name in ("tencent", "sina"):
            try:
                if source_name == "tencent":
                    rows = {}
                    for year in range(START.year, END.year + 1):
                        for d, bar in fetch_tencent_year(
                                code, year, fetchers["tencent"]).items():
                            if START <= d <= END:
                                rows[d.isoformat()] = bar.close
                else:
                    rows = {
                        d.isoformat(): bar.close
                        for d, bar in fetch_sina_range(
                            code, fetchers["sina"], START, END).items()
                    }
                common = sorted(set(db_rows) & set(rows))
                diffs = [abs(float(db_rows[d]) - float(rows[d])) for d in common]
                rec["sources"][source_name] = {
                    "status": "ok",
                    "common_dates": len(common),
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
    args.db.parent.mkdir(parents=True, exist_ok=True)
    calendar = TradingCalendar.from_json(args.calendar)
    calendar_days = list(calendar.days())
    entries = [e for e in load_snapshot(args.snapshot) if e.board in BOARDS]
    codes = [standard_code(e.symbol) for e in entries]
    if len(codes) != len(set(codes)):
        raise SystemExit("股票池代码重复")
    conn = db.connect(args.db)
    db.init_db(conn)
    db.save_trading_days(conn, calendar)

    # ---------- H00985 基准 ----------
    h00985 = poc_sources.fetch_h00985(
        [d.isoformat() for d in calendar_days],
        start_date=START.strftime("%Y%m%d"), end_date=END.strftime("%Y%m%d"))
    if h00985.get("status") == "ok":
        db.upsert_benchmark(conn, h00985["rows"])
    bench_rows = db.query_benchmark(conn)
    bench_dates = {r["trade_date"] for r in bench_rows}
    cal_iso = [d.isoformat() for d in calendar_days]
    bench_missing = [d for d in cal_iso if d not in bench_dates]
    print(f"[基准] H00985 status={h00985.get('status')} 接口原始行={h00985.get('raw_rows')} "
          f"落库={len(bench_rows)} 日历={len(cal_iso)} 缺失={len(bench_missing)} "
          f"区间={bench_rows[0]['trade_date'] if bench_rows else None}~"
          f"{bench_rows[-1]['trade_date'] if bench_rows else None}")

    # ---------- 断点 ----------
    checkpoint = {"version": 1, "window": [START.isoformat(), END.isoformat()],
                  "completed": {}}
    if args.checkpoint.exists() and not args.fresh:
        loaded = json.loads(args.checkpoint.read_text(encoding="utf-8"))
        if loaded.get("window") == checkpoint["window"]:
            checkpoint = loaded
    completed: dict[str, dict] = checkpoint.get("completed", {})
    todo = [code for code in codes if code not in completed]
    if args.limit is not None:
        todo = todo[: args.limit]
    print(f"[raw] 股票池 N={len(codes)}，日历 N={len(calendar_days)} "
          f"({calendar.coverage[0]}~{calendar.coverage[1]})，区间 {START}~{END}")
    print(f"[raw] 本次待抓 {len(todo)} 只（断点跳过 {len(codes) - len(todo)} 只），"
          f"线程 {args.workers}")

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
                code, calendar_days,
                ths_fetcher=get_fetcher("ths"),
                tencent_fetcher=get_fetcher("tencent"),
                sina_fetcher=get_fetcher("sina"),
                start=START, end=END,
            )
        except Exception as exc:
            return {"code": code, "bars": [], "rows": 0, "ths_rows": 0,
                    "expected_days": 0, "first_expected": None,
                    "tencent_filled": 0, "sina_filled": 0,
                    "base_tencent_rows": 0, "base_sina_rows": 0,
                    "three_missing": [], "ths_error": f"{type(exc).__name__}: {exc}",
                    "fallback_errors": []}

    written_rows = 0
    done_this_run = 0
    executor = ThreadPoolExecutor(max_workers=max(1, args.workers))
    try:
        futures = {executor.submit(work, code): code for code in todo}
        for future in as_completed(futures):
            result = future.result()
            code = result["code"]
            bars = result.get("bars") or []
            if bars:
                db.upsert_bars(conn, bars)
                written_rows += len(bars)
            completed[code] = _summary_without_bars(result)
            done_this_run += 1
            if done_this_run % args.progress_every == 0:
                checkpoint["completed"] = completed
                args.checkpoint.parent.mkdir(parents=True, exist_ok=True)
                args.checkpoint.write_text(
                    json.dumps(checkpoint, ensure_ascii=False, indent=1), encoding="utf-8")
                print(f"  [进度] {done_this_run}/{len(todo)} 只，"
                      f"本轮落库 {written_rows} 行，"
                      f"耗时 {time.perf_counter() - started:.1f}s", flush=True)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
        checkpoint["completed"] = completed
        args.checkpoint.parent.mkdir(parents=True, exist_ok=True)
        args.checkpoint.write_text(
            json.dumps(checkpoint, ensure_ascii=False, indent=1), encoding="utf-8")

    # ---------- 统计 ----------
    raw_rows = db.count_bars(conn, adjust=ADJUST_RAW)
    raw_digest = db.bars_digest(conn, adjust=ADJUST_RAW)
    actual_stocks = conn.execute(
        "SELECT COUNT(DISTINCT code) FROM bars WHERE adjust='raw'").fetchone()[0]
    per_year = {
        row[0]: row[1] for row in conn.execute(
            "SELECT substr(trade_date,1,4), COUNT(*) FROM bars WHERE adjust='raw' "
            "GROUP BY 1 ORDER BY 1")
    }
    year_days = {}
    for day in calendar_days:
        year_days[str(day.year)] = year_days.get(str(day.year), 0) + 1
    max_rows = len(codes) * len(calendar_days)
    gap_by_year = {
        y: len(codes) * year_days[y] - per_year.get(y, 0) for y in sorted(year_days)
    }
    summaries = {code: completed[code] for code in codes if code in completed}
    zero_row_codes = sorted(c for c in codes if summaries.get(c, {}).get("rows", 0) == 0)
    ths_errors = sorted(
        (c for c in codes if summaries.get(c, {}).get("ths_error")), key=str)
    fallback_error_codes = sorted(
        c for c in codes if summaries.get(c, {}).get("fallback_errors"))
    three_missing_rows = []
    for c in sorted(summaries):
        for d in summaries[c].get("three_missing", []):
            three_missing_rows.append({"code": c, "trade_date": d, "reason": "原因查不到"})
    args.gaps_csv.parent.mkdir(parents=True, exist_ok=True)
    with args.gaps_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["code", "trade_date", "reason"])
        writer.writeheader()
        writer.writerows(three_missing_rows)
    three_missing_by_year = {}
    for row in three_missing_rows:
        y = row["trade_date"][:4]
        three_missing_by_year[y] = three_missing_by_year.get(y, 0) + 1
    missing_stock_days = sum(
        max(0, summaries[c].get("expected_days", 0) - summaries[c].get("rows", 0))
        for c in summaries)
    fallback_totals = {
        "tencent_filled_rows": sum(s.get("tencent_filled", 0) for s in summaries.values()),
        "sina_filled_rows": sum(s.get("sina_filled", 0) for s in summaries.values()),
        "base_tencent_rows": sum(s.get("base_tencent_rows", 0) for s in summaries.values()),
        "base_sina_rows": sum(s.get("base_sina_rows", 0) for s in summaries.values()),
    }

    # 抽 12 只核对（使用真实网络；--skip-sample-check 可跳过）
    sample_check = []
    if not args.skip_sample_check and summaries:
        sample_fetchers = {
            "tencent": _make_fetcher("tencent", args),
            "sina": _make_fetcher("sina", args),
        }
        sample_check = cross_check_samples(conn, entries, summaries, sample_fetchers)
        for rec in sample_check:
            t = rec["sources"].get("tencent", {})
            s = rec["sources"].get("sina", {})
            print(f"  [抽样] {rec['code']} {rec['name']} 腾讯={t.get('status')} "
                  f"共同{ t.get('common_dates')} 差{t.get('mismatch_close')} | "
                  f"新浪={s.get('status')} 共同{s.get('common_dates')} 差{s.get('mismatch_close')}")

    db_size = args.db.stat().st_size if args.db.exists() else 0
    benchmark_digest = db.benchmark_digest(conn)
    benchmark_count = db.count_benchmark(conn)
    trading_days_count = conn.execute("SELECT COUNT(*) FROM trading_days").fetchone()[0]
    elapsed = time.perf_counter() - started
    stats = {
        kind: {
            "requests": sum(f.stats.requests for f in fl),
            "retries": sum(f.stats.retries for f in fl),
            "rate_limit_hits": sum(f.stats.rate_limit_hits for f in fl),
            "transient_errors": sum(f.stats.transient_errors for f in fl),
        } for kind, fl in fetchers.items()
    }
    report = {
        "window": [START.isoformat(), END.isoformat()],
        "calendar_days": len(calendar_days),
        "calendar_by_year": year_days,
        "universe": {
            "shsz_count": len(codes),
            "comparison": _compare_snapshots(args.snapshot, args.compare_snapshot),
        },
        "raw": {
            "rows": raw_rows,
            "written_this_run": written_rows,
            "actual_stocks": actual_stocks,
            "by_year": per_year,
            "upper_bound_rows": max_rows,
            "upper_bound_gap": max_rows - raw_rows,
            "gap_by_year": gap_by_year,
            "missing_stock_days_after_listing": missing_stock_days,
            "zero_row_codes": zero_row_codes,
            "ths_error_codes": ths_errors,
            "fallback_error_codes": fallback_error_codes,
            "fallback_totals": fallback_totals,
            "three_source_missing": {
                "count": len(three_missing_rows),
                "by_year": three_missing_by_year,
                "csv": str(args.gaps_csv),
            },
            "digest": raw_digest,
            "schema_version": db.get_schema_version(conn),
            "db_size_bytes": db_size,
            "db_size_mb": round(db_size / 1024 / 1024, 2),
            "elapsed_s": round(elapsed, 3),
        },
        "benchmark": {
            "code": "H00985",
            "status": h00985.get("status"),
            "raw_rows_from_api": h00985.get("raw_rows"),
            "rows": benchmark_count,
            "missing_calendar_days": bench_missing,
            "aligned": len(bench_missing) == 0 and benchmark_count == len(cal_iso),
            "first": bench_rows[0]["trade_date"] if bench_rows else None,
            "last": bench_rows[-1]["trade_date"] if bench_rows else None,
            "digest": benchmark_digest,
        },
        "trading_days_rows": trading_days_count,
        "sample_check": sample_check,
        "stats": stats,
        "completed_total": len(completed),
        "todo_this_run": len(todo),
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    conn.close()

    print("\n=== 汇总 ===")
    print(f"raw 行数={raw_rows}（本次写入 {written_rows}），实际股票数={actual_stocks}/{len(codes)}")
    print(f"上限 {len(codes)}×{len(calendar_days)}={max_rows}，差 {max_rows - raw_rows}")
    print(f"按年行数={per_year}")
    print(f"按年缺口(对上限)={gap_by_year}")
    print(f"上市后缺失股票日={missing_stock_days}，三源同缺={len(three_missing_rows)} "
          f"(按年 {three_missing_by_year})")
    print(f"补缺：腾讯 {fallback_totals['tencent_filled_rows']} 行，"
          f"新浪 {fallback_totals['sina_filled_rows']} 行；"
          f"整只兜底 腾讯 {fallback_totals['base_tencent_rows']} / 新浪 {fallback_totals['base_sina_rows']} 行")
    print(f"同花顺失败={len(ths_errors)}，补缺失败股票={len(fallback_error_codes)}，"
          f"零行股票={len(zero_row_codes)}")
    print(f"基准 H00985 行数={benchmark_count}，缺失日历日={len(bench_missing)}，"
          f"对齐={report['benchmark']['aligned']}，指纹={benchmark_digest}")
    print(f"raw 指纹={raw_digest}")
    print(f"schema={report['raw']['schema_version']}，trading_days={trading_days_count}，"
          f"DB 大小={report['raw']['db_size_mb']} MB，耗时={elapsed:.1f}s")
    print(f"报告: {args.report}")
    print(f"三源同缺明细: {args.gaps_csv}")
    return 0 if not zero_row_codes and not fallback_error_codes and h00985.get("status") == "ok" else 2


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--snapshot", type=Path, default=DEFAULT_SNAPSHOT)
    parser.add_argument("--compare-snapshot", type=Path, default=OLD_SNAPSHOT)
    parser.add_argument("--calendar", type=Path, default=DEFAULT_CALENDAR)
    parser.add_argument("--checkpoint", type=Path, default=DEFAULT_CHECKPOINT)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--gaps-csv", type=Path, default=DEFAULT_GAPS)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--interval", type=float, default=0.03)
    parser.add_argument("--max-retries", type=int, default=4)
    parser.add_argument("--backoff-base", type=float, default=0.5)
    parser.add_argument("--max-rate-limit-hits", type=int, default=8)
    parser.add_argument("--progress-every", type=int, default=100)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument("--skip-sample-check", action="store_true")
    args = parser.parse_args()
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
