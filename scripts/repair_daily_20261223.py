#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只修 2026-12-23 报告中 485 只 raw_bars 异常行（只读核查后写库，写前备份）。

- 逐只用腾讯重抓 2026-12-23 行情，覆盖 raw_bars 对应行；
- 腾讯失败的再用东财估值表 12-23 收盘价补齐并标注来源（volume 查不到置空，不估算）；
- 记录每只改前值/改后值/来源；修完重跑全量估值价 vs raw价比对。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from paper_trading import config as PC  # noqa: E402

import backfill_v2_20261222 as bf  # noqa: E402
from stockpassion import http as http_client  # noqa: E402
from stockpassion.models import ADJUST_RAW  # noqa: E402
from stockpassion.sources import tencent  # noqa: E402

TENCENT_HEADERS = {"Referer": "https://gu.qq.com/"}


def fetch_tencent_day(code: str, day: str) -> dict:
    d = dt.date.fromisoformat(day)
    try:
        txt = http_client.fetch_text(
            tencent.url_for(code, ADJUST_RAW, d, d),
            headers=TENCENT_HEADERS, timeout=20, retries=2, backoff=0.5,
        )
        parsed = tencent.parse_payload(txt, code=code, adjust=ADJUST_RAW)
        bars = [b for b in parsed if b.trade_date == d]
        if not bars:
            return {"ok": False, "error": "腾讯返回无当日数据", "bar": None}
        b = bars[0]
        if b.close is None or b.close <= 0:
            return {"ok": False, "error": "腾讯收盘价无效", "bar": None}
        return {"ok": True, "error": None, "bar": {
            "open": float(b.open) if b.open is not None else None,
            "high": float(b.high) if b.high is not None else None,
            "low": float(b.low) if b.low is not None else None,
            "close": float(b.close),
            "volume": int(b.volume) if b.volume is not None else None,
            "amount": float(b.amount) if b.amount is not None else None,
        }}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "bar": None}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(PC.VALUE_MARKET_DB_PATH))
    ap.add_argument("--source-report", default="/home/trae/stockpassion/data/reports/daily_update_2026-12-23.json")
    ap.add_argument("--report", default=str(ROOT / "docs" / "daily_repair_20261223_v1.json"))
    ap.add_argument("--markdown", default=str(ROOT / "docs" / "daily_repair_20261223_v1.md"))
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args()
    day = "2026-12-23"
    db_path = Path(args.db)
    source = json.loads(Path(args.source_report).read_text(encoding="utf-8"))
    mismatch = source["fetched"]["valuation_close_mismatch"]
    codes = [x["code"] for x in mismatch]

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    old_rows = {}
    for code in codes:
        r = conn.execute(
            "SELECT code,trade_date,open,high,low,close,volume,amount,source "
            "FROM raw_bars WHERE code=? AND trade_date=?", (code, day)).fetchone()
        old_rows[code] = dict(r) if r else None
    vall = {}
    for code in codes:
        r = conn.execute(
            "SELECT close_price FROM valuation_daily WHERE code=? AND trade_date=?", (code, day)).fetchone()
        vall[code] = float(r["close_price"]) if r and r["close_price"] is not None else None
    conn.close()

    started = time.perf_counter()
    tx_results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(fetch_tencent_day, code, day): code for code in codes}
        done = 0
        for fut in as_completed(futs):
            code = futs[fut]
            try:
                tx_results[code] = fut.result()
            except Exception as exc:  # noqa: BLE001
                tx_results[code] = {"ok": False, "error": f"worker:{type(exc).__name__}:{exc}", "bar": None}
            done += 1
            if done % 100 == 0 or done == len(codes):
                print(f"[repair] fetched {done}/{len(codes)} elapsed={time.perf_counter()-started:.1f}s", flush=True)

    repairs = []
    updates = []
    for code in sorted(codes):
        old = old_rows.get(code)
        val_close = vall.get(code)
        tx = tx_results.get(code, {})
        entry = {
            "code": code,
            "old": old,
            "new": None,
            "source_used": None,
            "repair_status": None,
            "tencent_error": tx.get("error"),
            "valuation_close_2026_12_23": val_close,
        }
        if tx.get("ok"):
            b = tx["bar"]
            new = {
                "open": b["open"], "high": b["high"], "low": b["low"],
                "close": b["close"], "volume": b["volume"], "amount": b["amount"],
                "source": "tencent_proxy",
            }
            updates.append((new["open"], new["high"], new["low"], new["close"],
                            new["volume"], new["amount"], new["source"], code, day))
            entry.update(new=new, source_used="tencent_proxy", repair_status="repaired_tencent")
        elif val_close is not None and val_close > 0:
            new = {"open": None, "high": None, "low": None, "close": val_close,
                   "volume": None, "amount": None, "source": "eastmoney_valuation_close_fallback"}
            updates.append((None, None, None, val_close, None, None,
                            "eastmoney_valuation_close_fallback", code, day))
            entry.update(new=new, source_used="eastmoney_valuation_close_fallback",
                         repair_status="fallback_eastmoney_close_only")
        else:
            entry.update(new=old, source_used=None, repair_status="failed_no_source")
        repairs.append(entry)

    backup = db_path.with_name("value_market_before_repair_20261223.db")
    if not backup.exists():
        tmp = backup.with_suffix(".tmp")
        shutil.copy2(db_path, tmp)
        tmp.replace(backup)
    conn = sqlite3.connect(db_path)
    with conn:
        conn.executemany(
            "UPDATE raw_bars SET open=?,high=?,low=?,close=?,volume=?,amount=?,source=? "
            "WHERE code=? AND trade_date=?", updates)
    # post full comparison (active stocks, point lookups)
    active = [r[0] for r in conn.execute("SELECT code FROM stocks WHERE status='listed' ORDER BY code")]
    mismatch_post = []
    checked = 0
    for code in active:
        v = conn.execute("SELECT close_price FROM valuation_daily WHERE code=? AND trade_date=?",
                         (code, day)).fetchone()
        r = conn.execute("SELECT close,source FROM raw_bars WHERE code=? AND trade_date=?",
                         (code, day)).fetchone()
        if not v or not r or v[0] is None or r[0] is None:
            continue
        checked += 1
        vc, rc = float(v[0]), float(r[0])
        if abs(vc - rc) > max(0.02, abs(vc) * 0.002):
            mismatch_post.append({"code": code, "valuation_close": vc, "raw_close": rc,
                                  "raw_source": r[1]})
    final_source_counts = dict(conn.execute(
        "SELECT source, COUNT(*) FROM raw_bars WHERE trade_date=? GROUP BY source", (day,)).fetchall())
    conn.close()

    summary = {
        "total_to_repair": len(codes),
        "repaired_tencent": sum(1 for r in repairs if r["repair_status"] == "repaired_tencent"),
        "fallback_eastmoney": sum(1 for r in repairs if r["repair_status"] == "fallback_eastmoney_close_only"),
        "failed": sum(1 for r in repairs if r["repair_status"] == "failed_no_source"),
        "post_checked": checked,
        "post_mismatch_n": len(mismatch_post),
        "post_mismatch_rate_pct": round(len(mismatch_post) / checked * 100, 3) if checked else None,
        "target_threshold_pct": 1.0,
        "meets_target": (len(mismatch_post) / checked <= 0.01) if checked else False,
        "final_raw_source_counts": final_source_counts,
        "elapsed_sec": round(time.perf_counter() - started, 2),
    }
    report = {
        "date": day,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "backup_path": str(backup),
        "source_report": args.source_report,
        "summary": summary,
        "repairs": repairs,
        "post_mismatch_list": mismatch_post,
    }
    Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md = f"""# 2026-12-23 raw_bars 485 只异常行修复清单

> 只修 2026-12-23 这 485 行；未重抓其它历史日期、未改阈值。写库前备份：`{backup}`。

## 修复结果

| 项目 | 结果 |
|---|---:|
| 待修复 | {summary['total_to_repair']} 只 |
| 腾讯重抓修复 | **{summary['repaired_tencent']} 只** |
| 腾讯失败→东财估值价补齐（仅收盘价，volume 查不到置空） | **{summary['fallback_eastmoney']} 只** |
| 两源都失败 | {summary['failed']} 只 |
| 修后全量比对（活跃股） | 检查 {summary['post_checked']} 只，偏差超阈值 **{summary['post_mismatch_n']} 只（{summary['post_mismatch_rate_pct']}%）** |
| 是否达到 ≤1% 目标 | **{'是' if summary['meets_target'] else '否'}** |
| 最后采用来源分布（12-23 raw_bars 全部行） | {json.dumps(final_source_counts, ensure_ascii=False)} |

逐只改前值/改后值/来源见 JSON：`docs/daily_repair_20261223_v1.json` 的 `repairs`（共 {len(repairs)} 条）。
"""
    Path(args.markdown).write_text(md, encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["meets_target"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
