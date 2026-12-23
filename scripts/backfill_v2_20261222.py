#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""补抓 2026-12-21 / 2026-12-22 活跃股日线与 2026-12-21 估值到本地 value_market.db 副本。

- 日线：同花顺 2026 年线主源（沿用 stockpassion.sources.ths 适配器），失败依次回退
  腾讯 proxy、新浪（沿用现有适配器）；失败/无数据逐项记录，标“查不到”。
- 估值：东方财富 RPT_VALUEANALYSIS_DET（沿用 value_poc.sources 的抓取与解析），
  按 TRADE_DATE=2026-12-21 分页拉取；沿用活跃股停牌过滤（无 raw 的估值行进
  valuation_suspension_removed，不进 valuation_daily）。
- 只写本地 data/value_market.db 副本；不写生产库，data/ 不入库。
- 财务、ST/风险状态、公司行为不重抓，沿用库内 2026-12-18 最新数据。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
from paper_trading import config as PC  # noqa: E402

from stockpassion import http as http_client  # noqa: E402
from stockpassion.models import ADJUST_RAW  # noqa: E402
from stockpassion.sources import sina, tencent, ths  # noqa: E402
from stockpassion.throttle import ThrottledFetcher  # noqa: E402
from stockpassion.value_poc import sources as em_sources  # noqa: E402

THS_HEADERS = {"Referer": "https://stockpage.10jqka.com.cn/"}
TENCENT_HEADERS = {"Referer": "https://gu.qq.com/"}
SINA_HEADERS = {"Referer": "https://finance.sina.com.cn/"}
SOURCE_THS = "ths_2026_year"
SOURCE_TENCENT = "tencent_proxy"
SOURCE_SINA = "sina_kline"
SOURCE_VALUATION = em_sources.SOURCE_VALUATION


def log(msg: str) -> None:
    print(msg, flush=True)


def fetch_raw_one(code: str, start: dt.date, end: dt.date, fetcher: ThrottledFetcher) -> dict[str, Any]:
    errors: list[str] = []
    source_ok: str | None = None
    bars = []
    # 1) 同花顺 2026 年线
    try:
        txt = fetcher(ths.url_for(code, ADJUST_RAW, 2026))
        bars = ths.parse_payload(
            txt, code=code, adjust=ADJUST_RAW, date_from=start, date_to=end,
            include_turnover_rate=False,
        )
        source_ok = SOURCE_THS
    except Exception as exc:
        errors.append(f"ths:{type(exc).__name__}:{exc}")
    # 2) 腾讯 proxy 回退
    if not bars:
        try:
            txt = http_client.fetch_text(
                tencent.url_for(code, ADJUST_RAW, start, end),
                headers=TENCENT_HEADERS, timeout=20, retries=2, backoff=0.5,
            )
            parsed = tencent.parse_payload(txt, code=code, adjust=ADJUST_RAW)
            bars = [b for b in parsed if start <= b.trade_date <= end]
            if bars:
                source_ok = SOURCE_TENCENT
        except Exception as exc:
            errors.append(f"tencent:{type(exc).__name__}:{exc}")
    # 3) 新浪回退
    if not bars:
        try:
            txt = http_client.fetch_text(
                sina.url_for(code, datalen=20),
                headers=SINA_HEADERS, timeout=20, retries=2, backoff=0.5,
            )
            parsed = sina.parse_payload(txt, code=code)
            bars = [b for b in parsed if start <= b.trade_date <= end]
            if bars:
                source_ok = SOURCE_SINA
        except Exception as exc:
            errors.append(f"sina:{type(exc).__name__}:{exc}")
    return {
        "code": code,
        "bars": [
            {
                "code": b.code, "trade_date": b.trade_date.isoformat(),
                "open": b.open, "high": b.high, "low": b.low, "close": b.close,
                "volume": b.volume, "amount": b.amount,
            }
            for b in bars
        ],
        "source": source_ok if bars else None,
        "errors": errors,
        "fetched_any": source_ok is not None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="补抓 2026-12-21/22 两日数据到本地 value_market.db 副本")
    parser.add_argument("--db", default=str(PC.VALUE_MARKET_DB_PATH))
    parser.add_argument("--start", default="2026-12-21")
    parser.add_argument("--end", default="2026-12-22")
    parser.add_argument("--valuation-date", default="2026-12-21")
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--interval", type=float, default=0.02)
    parser.add_argument("--limit", type=int, default=None, help="仅冒烟前 N 只（不用于正式全量）")
    parser.add_argument("--dry-run", action="store_true", help="只抓取不写库")
    parser.add_argument("--out-report", default=str(ROOT / "data" / "reports" / "backfill_v2_20261222.json"))
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.exists():
        raise SystemExit(f"数据库不存在：{db_path}")
    start, end = dt.date.fromisoformat(args.start), dt.date.fromisoformat(args.end)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    active_codes = [r["code"] for r in conn.execute(
        "SELECT code FROM stocks WHERE status='listed' ORDER BY code")]
    if args.limit:
        active_codes = active_codes[:args.limit]
    log(f"[backfill] 活跃股 N={len(active_codes)}，区间 {start} ~ {end}，库={db_path}")

    pre = {
        "raw_bars_min": conn.execute("SELECT MIN(trade_date) FROM raw_bars").fetchone()[0],
        "raw_bars_max": conn.execute("SELECT MAX(trade_date) FROM raw_bars").fetchone()[0],
        "valuation_daily_min": conn.execute("SELECT MIN(trade_date) FROM valuation_daily").fetchone()[0],
        "valuation_daily_max": conn.execute("SELECT MAX(trade_date) FROM valuation_daily").fetchone()[0],
        "raw_bars_existing_window": conn.execute(
            "SELECT COUNT(*) FROM raw_bars WHERE trade_date IN (?,?)",
            (start.isoformat(), end.isoformat())).fetchone()[0],
        "valuation_existing_signal_date": conn.execute(
            "SELECT COUNT(*) FROM valuation_daily WHERE trade_date=?",
            (args.valuation_date,)).fetchone()[0],
    }

    # ---------- 1) 日线补抓 ----------
    thread_local = threading.local()
    fetchers: list[ThrottledFetcher] = []
    lock = threading.Lock()

    def get_fetcher() -> ThrottledFetcher:
        f = getattr(thread_local, "fetcher", None)
        if f is None:
            f = ThrottledFetcher(
                min_interval=args.interval, max_retries=2, backoff_base=0.5,
                max_rate_limit_hits=20, timeout=20, headers=THS_HEADERS,
            )
            thread_local.fetcher = f
            with lock:
                fetchers.append(f)
        return f

    started = time.perf_counter()
    raw_results: list[dict[str, Any]] = []
    completed = 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(fetch_raw_one, code, start, end, get_fetcher()): code
                   for code in active_codes}
        for fut in as_completed(futures):
            code = futures[fut]
            try:
                res = fut.result()
            except Exception as exc:
                res = {"code": code, "bars": [], "source": None,
                       "errors": [f"worker:{type(exc).__name__}:{exc}"], "fetched_any": False}
            raw_results.append(res)
            completed += 1
            if completed % 200 == 0 or completed == len(active_codes):
                log(f"[backfill:raw] {completed}/{len(active_codes)} 用时={time.perf_counter()-started:.1f}s")

    raw_rows_to_write: list[tuple] = []
    raw_by_code_date: dict[tuple[str, str], dict[str, Any]] = {}
    raw_source_counts: Counter = Counter()
    raw_rows_by_date: Counter = Counter()
    raw_no_data: list[dict[str, Any]] = []
    raw_failed: list[dict[str, Any]] = []
    raw_partial: list[dict[str, Any]] = []
    for res in sorted(raw_results, key=lambda x: x["code"]):
        code = res["code"]
        bars = res["bars"]
        dates = {b["trade_date"] for b in bars}
        if not bars:
            if res["errors"]:
                raw_failed.append({"code": code, "errors": res["errors"]})
            else:
                raw_no_data.append({"code": code, "detail": "来源成功但两日均无数据（停牌/无交易，查不到）"})
            continue
        for b in bars:
            d = b["trade_date"]
            raw_by_code_date[(code, d)] = b
            raw_rows_by_date[d] += 1
            raw_source_counts[res["source"] or "unknown"] += 1
            raw_rows_to_write.append((
                code, d, b["open"], b["high"], b["low"], b["close"],
                b["volume"], b["amount"], res["source"] or "unknown",
            ))
        for d in (start.isoformat(), end.isoformat()):
            if d not in dates:
                raw_partial.append({"code": code, "missing_date": d, "source": res["source"]})

    log(f"[backfill:raw] 抓取完成：rows={len(raw_rows_to_write)} "
        f"by_date={dict(raw_rows_by_date)} sources={dict(raw_source_counts)} "
        f"no_data={len(raw_no_data)} partial={len(raw_partial)} failed={len(raw_failed)}")

    # ---------- 2) 2026-12-21 估值补抓（东财，沿用现有解析） ----------
    val_fetch_error: str | None = None
    val_rows_all: list[dict[str, Any]] = []
    try:
        raw_val = em_sources.fetch_datacenter_report(
            "RPT_VALUEANALYSIS_DET", f"(TRADE_DATE='{args.valuation_date}')",
            page_size=500, sort_columns="SECURITY_CODE", sort_types=1,
        )
        active_set = set(active_codes)
        by_code: dict[str, dict[str, Any]] = {}
        for row in raw_val:
            code = str(row.get("SECUCODE") or "").upper()
            if not code or code not in active_set:
                continue
            parsed = em_sources.parse_valuation_row(row, code)
            if parsed.get("trade_date") == args.valuation_date:
                by_code[code] = parsed
        val_rows_all = [by_code[c] for c in sorted(by_code)]
        log(f"[backfill:valuation] 东财返回 {len(raw_val)} 行，匹配活跃股 {len(val_rows_all)} 只")
    except Exception as exc:
        val_fetch_error = f"{type(exc).__name__}: {exc}"
        log(f"[backfill:valuation] 抓取失败：{val_fetch_error}")

    val_rows_to_write: list[tuple] = []
    val_removed_to_write: list[tuple] = []
    val_missing_codes: list[dict[str, Any]] = []
    val_mismatch_close: list[dict[str, Any]] = []
    if val_fetch_error is None:
        val_by_code = {r["code"]: r for r in val_rows_all}
        for code in active_codes:
            row = val_by_code.get(code)
            if row is None:
                val_missing_codes.append({"code": code, "detail": f"{args.valuation_date} 估值查不到"})
                continue
            raw_bar = raw_by_code_date.get((code, args.valuation_date))
            if raw_bar is None:
                # 停牌/无 raw：按现有管线口径进 removed，不进 valuation_daily
                val_removed_to_write.append((
                    code, args.valuation_date, row.get("close_price"), row.get("pe_ttm"),
                    row.get("pb_mrq"), row.get("total_market_cap"),
                    row.get("source") or SOURCE_VALUATION,
                    "停牌日填充行（2026-12-21 补抓：估值有、raw无）",
                ))
                continue
            close = row.get("close_price")
            if close is None or close <= 0:
                val_missing_codes.append({"code": code, "detail": "估值收盘价无效，查不到"})
                continue
            if raw_bar.get("close") is not None and abs(float(close) - float(raw_bar["close"])) > max(0.02, abs(float(raw_bar["close"])) * 0.002):
                val_mismatch_close.append({
                    "code": code, "valuation_close": close, "raw_close": raw_bar["close"],
                })
            val_rows_to_write.append((
                code, args.valuation_date, row.get("close_price"), row.get("pe_ttm"),
                row.get("pb_mrq"), row.get("total_market_cap"), row.get("float_market_cap"),
                row.get("total_shares"), row.get("free_shares_a"), row.get("change_rate"),
                row.get("board_name"), row.get("source") or SOURCE_VALUATION,
            ))
        log(f"[backfill:valuation] 写 valuation_daily={len(val_rows_to_write)} "
            f"removed={len(val_removed_to_write)} missing={len(val_missing_codes)} "
            f"close_mismatch={len(val_mismatch_close)}")

    # ---------- 3) 写库（事务） ----------
    if not args.dry_run:
        with conn:
            if raw_rows_to_write:
                conn.executemany(
                    "INSERT OR REPLACE INTO raw_bars "
                    "(code, trade_date, open, high, low, close, volume, amount, source) "
                    "VALUES (?,?,?,?,?,?,?,?,?)", raw_rows_to_write)
            if val_rows_to_write:
                conn.executemany(
                    "INSERT OR REPLACE INTO valuation_daily "
                    "(code, trade_date, close_price, pe_ttm, pb_mrq, total_market_cap, "
                    " float_market_cap, total_shares, free_shares_a, change_rate, board_name, source) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", val_rows_to_write)
            if val_removed_to_write:
                conn.executemany(
                    "INSERT OR REPLACE INTO valuation_suspension_removed "
                    "(code, trade_date, close_price, pe_ttm, pb_mrq, total_market_cap, source, reason) "
                    "VALUES (?,?,?,?,?,?,?,?)", val_removed_to_write)

    post = {
        "raw_bars_min": conn.execute("SELECT MIN(trade_date) FROM raw_bars").fetchone()[0],
        "raw_bars_max": conn.execute("SELECT MAX(trade_date) FROM raw_bars").fetchone()[0],
        "valuation_daily_min": conn.execute("SELECT MIN(trade_date) FROM valuation_daily").fetchone()[0],
        "valuation_daily_max": conn.execute("SELECT MAX(trade_date) FROM valuation_daily").fetchone()[0],
        "raw_bars_start": conn.execute(
            "SELECT COUNT(*) FROM raw_bars WHERE trade_date=?", (start.isoformat(),)).fetchone()[0],
        "raw_bars_end": conn.execute(
            "SELECT COUNT(*) FROM raw_bars WHERE trade_date=?", (end.isoformat(),)).fetchone()[0],
        "valuation_daily_signal_date": conn.execute(
            "SELECT COUNT(*) FROM valuation_daily WHERE trade_date=?",
            (args.valuation_date,)).fetchone()[0],
        "valuation_removed_signal_date": conn.execute(
            "SELECT COUNT(*) FROM valuation_suspension_removed WHERE trade_date=?",
            (args.valuation_date,)).fetchone()[0],
    }
    conn.close()

    report = {
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "db_path": str(db_path),
        "db_backup": str(db_path.with_name("value_market_before_backfill_20261222.db")),
        "window": [start.isoformat(), end.isoformat()],
        "valuation_date": args.valuation_date,
        "active_universe_n": len(active_codes),
        "dry_run": args.dry_run,
        "sources": {
            "raw_primary": "ths 2026 year line (stockpassion.sources.ths.url_for/parse_payload)",
            "raw_fallback_1": "tencent proxy (stockpassion.sources.tencent)",
            "raw_fallback_2": "sina kline (stockpassion.sources.sina)",
            "valuation": "eastmoney RPT_VALUEANALYSIS_DET (stockpassion.value_poc.sources)",
        },
        "raw_bars": {
            "rows_written": len(raw_rows_to_write),
            "rows_by_date": dict(sorted(raw_rows_by_date.items())),
            "source_counts": dict(raw_source_counts),
            "no_data": raw_no_data,
            "no_data_n": len(raw_no_data),
            "partial_missing": raw_partial,
            "partial_missing_n": len(raw_partial),
            "failed": raw_failed,
            "failed_n": len(raw_failed),
        },
        "valuation": {
            "fetch_error": val_fetch_error,
            "rows_written": len(val_rows_to_write),
            "source_counts": {SOURCE_VALUATION: len(val_rows_to_write)},
            "suspension_removed_rows": len(val_removed_to_write),
            "missing": val_missing_codes,
            "missing_n": len(val_missing_codes),
            "close_mismatch": val_mismatch_close,
            "close_mismatch_n": len(val_mismatch_close),
        },
        "db_counts_pre": pre,
        "db_counts_post": post,
        "not_refetched": ["financial_reports", "risk_status(ST)", "corporate_actions", "share_capital"],
    }
    out = Path(args.out_report)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    log(f"[backfill] done report={out}")
    log(f"[backfill] raw rows={len(raw_rows_to_write)} failed={len(raw_failed)} "
        f"no_data={len(raw_no_data)} partial={len(raw_partial)}; "
        f"valuation rows={len(val_rows_to_write)} missing={len(val_missing_codes)} "
        f"removed={len(val_removed_to_write)}")
    log(f"[backfill] db post: {post}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
