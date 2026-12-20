"""构建 2021-01-04 当天可用的 PIT 选样快照（只含 ≤2021-01-04 的信息）。

输出：pilot/universe_20210104_v2.csv（code, board, trade_date, close_20210104,
total_shares_20210104, mktcap_20210104, mktcap_source, share_notice_date, share_end_date）
与 _v2.meta.json。
v2 修正：fallback 的 F10 股本必须同时满足 NOTICE_DATE<=2021-01-04 且 END_DATE<=2021-01-04。
不写数据库、不写未来字段（不输出 2026 市值/退市/ST/名称/收益）。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import sqlite3
import sys
import time
import urllib.parse
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion.value_pilot import collect  # noqa: E402
from stockpassion.value_poc import sources  # noqa: E402

AS_OF = "2021-01-04"
PIT_DB = ROOT / "data" / "pit.db"
OUT = ROOT / "pilot" / "universe_20210104_v2.csv"
META = ROOT / "pilot" / "universe_20210104_v2.meta.json"


def fetch_eastmoney_20210104() -> dict[str, dict]:
    rows: dict[str, dict] = {}
    page = 1
    while page <= 30:
        params = {
            "reportName": "RPT_VALUEANALYSIS_DET", "columns": "ALL",
            "filter": f"(TRADE_DATE='{AS_OF}')", "pageNumber": page,
            "pageSize": 500, "sortColumns": "SECURITY_CODE", "sortTypes": 1,
        }
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode(params)
        payload = sources._get_json(url)
        data = (payload.get("result") or {}).get("data") or []
        for row in data:
            rows[str(row.get("SECURITY_CODE"))] = row
        pages = int((payload.get("result") or {}).get("pages") or 0)
        if page >= pages or not data:
            break
        page += 1
        time.sleep(0.1)
    return rows


def pick_equity_row(rows: list[dict], as_of: str = AS_OF) -> tuple[float | None, str | None, str | None]:
    """选择基准日可用的股本：END_DATE<=as_of 且 NOTICE_DATE<=as_of，取 END_DATE 最新。

    返回 (total_shares, end_date, notice_date)。公告日晚于基准日的行一律不可用。
    """
    eligible: list[tuple[str, str, float]] = []
    for row in rows:
        end_date = str(row.get("END_DATE") or "")[:10]
        notice_date = str(row.get("NOTICE_DATE") or "")[:10]
        shares = row.get("TOTAL_SHARES")
        if not end_date or not notice_date:
            continue
        if end_date > as_of or notice_date > as_of:
            continue
        if shares is None or float(shares) <= 0:
            continue
        eligible.append((end_date, notice_date, float(shares)))
    if not eligible:
        return None, None, None
    eligible.sort(key=lambda item: (item[0], item[1]))
    end_date, notice_date, shares = eligible[-1]
    return shares, end_date, notice_date


def fetch_equity_shares(code: str) -> tuple[float | None, str | None, str | None]:
    body = code.split(".")[0]
    params = {
        "reportName": "RPT_F10_EH_EQUITY", "columns": "ALL",
        "filter": f'(SECURITY_CODE="{body}")', "pageNumber": 1,
        "pageSize": 100, "sortColumns": "END_DATE", "sortTypes": -1,
    }
    url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode(params)
    payload = sources._get_json(url)
    rows = (payload.get("result") or {}).get("data") or []
    return pick_equity_row(rows, AS_OF)


def fetch_close_20210104(code: str) -> tuple[float | None, str | None]:
    for years in ([2020, 2021], [2018, 2019]):
        res = collect.fetch_tencent_raw(code, years)
        bars = [r for r in res["rows"] if r["trade_date"] <= AS_OF]
        if bars:
            last = bars[-1]
            return float(last["close"]), last["trade_date"]
    return None, None


def fallback_task(code: str) -> dict:
    try:
        shares, share_date, share_notice = fetch_equity_shares(code)
    except Exception as exc:
        shares, share_date, share_notice = None, f"err:{exc}", None
    try:
        close, close_date = fetch_close_20210104(code)
    except Exception as exc:
        close, close_date = None, f"err:{exc}"
    mktcap = close * shares if (close is not None and shares is not None) else None
    return {
        "code": code, "close": close, "close_date": close_date,
        "shares": shares, "share_date": share_date, "share_notice": share_notice,
        "mktcap": mktcap,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    pit = sqlite3.connect(f"file:{PIT_DB}?mode=ro", uri=True)
    universe = {
        row[0]: {"code": row[0], "board": row[1]}
        for row in pit.execute(
            "SELECT code, board FROM stock_life WHERE list_date<=? AND "
            "(delist_date IS NULL OR delist_date>?) ORDER BY code", (AS_OF, AS_OF))
    }
    pit.close()
    print(f"[universe] 2021-01-04 可用股票 N={len(universe)}，板块={dict(Counter(v['board'] for v in universe.values()))}")

    em = fetch_eastmoney_20210104()
    print(f"[universe] 东财 2021-01-04 估值行 N={len(em)}")
    rows: dict[str, dict] = {}
    missing: list[str] = []
    for code, info in universe.items():
        item = em.get(code)
        mktcap = None
        close = None
        shares = None
        if item:
            try:
                mktcap = float(item.get("TOTAL_MARKET_CAP"))
                close = float(item.get("CLOSE_PRICE"))
                shares = float(item.get("TOTAL_SHARES"))
            except (TypeError, ValueError):
                mktcap = close = shares = None
        if mktcap is not None and mktcap > 0:
            rows[code] = {
                "code": code, "board": info["board"], "trade_date": AS_OF,
                "close_20210104": close, "total_shares_20210104": shares,
                "mktcap_20210104": mktcap,
                "mktcap_source": "eastmoney_rpt_valueanalysis_det",
                "share_notice_date": None, "share_end_date": None,
            }
        else:
            missing.append(code)
    print(f"[universe] 东财直接覆盖 N={len(rows)}，待补 N={len(missing)}")

    if missing:
        started = time.time()
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = {pool.submit(fallback_task, code): code for code in missing}
            done = 0
            for future in concurrent.futures.as_completed(futures):
                code = futures[future]
                res = future.result()
                done += 1
                if res["mktcap"] is not None and res["mktcap"] > 0:
                    rows[code] = {
                        "code": code, "board": universe[code]["board"],
                        "trade_date": AS_OF,
                        "close_20210104": res["close"],
                        "total_shares_20210104": res["shares"],
                        "mktcap_20210104": res["mktcap"],
                        "mktcap_source": (
                            f"tencent_close_{res['close_date']}x_eastmoney_f10_equity_"
                            f"end{res['share_date']}_notice{res['share_notice']}"
                        ),
                        "share_notice_date": res["share_notice"],
                        "share_end_date": res["share_date"],
                    }
                if done % 20 == 0 or done == len(missing):
                    print(f"[universe] 补齐 {done}/{len(missing)}，用时 {time.time()-started:.1f}s")

    still_missing = sorted(set(universe) - set(rows))
    print(f"[universe] 最终覆盖 N={len(rows)}/{len(universe)}；仍缺 N={len(still_missing)}")
    if still_missing:
        print("  仍缺样例:", still_missing[:20])

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=[
            "code", "board", "trade_date", "close_20210104",
            "total_shares_20210104", "mktcap_20210104", "mktcap_source",
            "share_notice_date", "share_end_date",
        ])
        writer.writeheader()
        for code in sorted(rows):
            writer.writerow(rows[code])

    source_counts = Counter(r["mktcap_source"].split("_")[0] for r in rows.values())
    meta = {
        "as_of": AS_OF,
        "universe_rule": "pit.db stock_life: list_date<=2021-01-04 且 (delist_date is null or delist_date>2021-01-04)",
        "universe_n": len(universe),
        "covered_n": len(rows),
        "missing_n": len(still_missing),
        "missing_codes": still_missing,
        "board_counts": dict(Counter(v["board"] for v in universe.values())),
        "mktcap_source_counts": dict(source_counts),
        "fields": list(rows[next(iter(rows))].keys()) if rows else [],
        "note": "仅含 ≤2021-01-04 的选样字段；不含名称/未来退市/ST/收益；市值=2021-01-04 收盘×当日总股本，缺失时用腾讯 2021-01-04（或之前最后收盘）×东财 F10 股本（必须同时满足 END_DATE<=2021-01-04 且 NOTICE_DATE<=2021-01-04）",
    }
    META.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"写入 {OUT.relative_to(ROOT)} 与 {META.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
