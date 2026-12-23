"""抓取全市场 5,438 只股票当前行业分类（东财 F10 CompanySurvey，非 PIT）。

只用于 v2 的行业 25% 上限与金融排除（规则卡 R2-12/R2-43/R2-70），报告必须标注非 PIT。
写入 data/v2_inputs.db 的 stock_industry_current 表，并输出覆盖率报告 JSON。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
from paper_trading import config as PC  # noqa: E402

from stockpassion.value_poc import sources  # noqa: E402

DEFAULT_DB = PC.VALUE_MARKET_DB_PATH
DEFAULT_OUT_DB = PC.V2_INPUTS_DB_PATH
DEFAULT_REPORT = ROOT / "data" / "reports" / "v2_industry_coverage.json"

DDL = """
CREATE TABLE IF NOT EXISTS stock_industry_current (
    code TEXT PRIMARY KEY,
    name TEXT,
    industry_raw TEXT,
    industry_l1 TEXT,
    industry_csrc_raw TEXT,
    industry_csrc_l1 TEXT,
    source TEXT NOT NULL,
    fetched_on TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT
);
"""


def _first_level(value: str | None) -> str | None:
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    for sep in ("-", "/", "—"):
        if sep in text:
            text = text.split(sep, 1)[0]
            break
    return text.strip() or None


def fetch_one(code: str) -> dict:
    try:
        r = sources.fetch_company_survey(code)
        return {
            "code": code,
            "name": r.get("name"),
            "industry_raw": r.get("industry"),
            "industry_l1": _first_level(r.get("industry")),
            "industry_csrc_raw": r.get("industry_csrc"),
            "industry_csrc_l1": _first_level(r.get("industry_csrc")),
            "source": "eastmoney_f10_company_survey.EM2016(当前分类,非PIT)",
            "status": "ok",
            "error": None,
        }
    except Exception as exc:
        return {
            "code": code, "name": None, "industry_raw": None, "industry_l1": None,
            "industry_csrc_raw": None, "industry_csrc_l1": None,
            "source": "eastmoney_f10_company_survey.EM2016(当前分类,非PIT)",
            "status": "unavailable", "error": f"{type(exc).__name__}: {exc}",
        }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out-db", type=Path, default=DEFAULT_OUT_DB)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    stocks = [r[0] for r in conn.execute("SELECT code FROM stocks ORDER BY code")]
    conn.close()
    if args.limit:
        stocks = stocks[: args.limit]
    print(f"[industry] stocks N={len(stocks)}", flush=True)

    args.out_db.parent.mkdir(parents=True, exist_ok=True)
    out = sqlite3.connect(str(args.out_db))
    out.executescript(DDL)
    existing = {r[0]: r[1] for r in out.execute(
        "SELECT code, status FROM stock_industry_current")}
    todo = [c for c in stocks if existing.get(c) != "ok"]
    print(f"[industry] 待抓 {len(todo)} 只（已完成 {len(stocks)-len(todo)} 只）", flush=True)

    t0 = time.perf_counter()
    fetched_on = date.today().isoformat()
    done = 0
    rows = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futures = {ex.submit(fetch_one, c): c for c in todo}
        for fut in as_completed(futures):
            r = fut.result()
            rows.append((
                r["code"], r["name"], r["industry_raw"], r["industry_l1"],
                r["industry_csrc_raw"], r["industry_csrc_l1"], r["source"],
                fetched_on, r["status"], r["error"],
            ))
            done += 1
            if done % 500 == 0:
                with out:
                    out.executemany(
                        "INSERT OR REPLACE INTO stock_industry_current VALUES (?,?,?,?,?,?,?,?,?,?)",
                        rows)
                rows.clear()
                print(f"  [进度] {done}/{len(todo)} 耗时 {time.perf_counter()-t0:.1f}s", flush=True)
    if rows:
        with out:
            out.executemany(
                "INSERT OR REPLACE INTO stock_industry_current VALUES (?,?,?,?,?,?,?,?,?,?)",
                rows)

    stats = {
        "total": len(stocks),
        "status_counts": dict(out.execute(
            "SELECT status, COUNT(*) FROM stock_industry_current GROUP BY status")),
        "industry_l1_nonnull": out.execute(
            "SELECT COUNT(*) FROM stock_industry_current WHERE industry_l1 IS NOT NULL AND TRIM(industry_l1)!=''"
        ).fetchone()[0],
        "industry_l1_distinct": [list(r) for r in out.execute(
            "SELECT industry_l1, COUNT(*) FROM stock_industry_current "
            "GROUP BY industry_l1 ORDER BY COUNT(*) DESC")],
        "missing_codes": [r[0] for r in out.execute(
            "SELECT code FROM stock_industry_current WHERE status!='ok' OR industry_l1 IS NULL ORDER BY code")],
        "fetched_on": fetched_on,
        "source": "eastmoney_f10_company_survey.EM2016(当前分类,非PIT)",
        "elapsed_s": round(time.perf_counter() - t0, 2),
    }
    out.commit()
    out.close()
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[industry] 状态={stats['status_counts']} l1有值={stats['industry_l1_nonnull']}/{stats['total']} "
          f"缺失={len(stats['missing_codes'])} 耗时={stats['elapsed_s']}s")
    print(f"[industry] 报告={args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
