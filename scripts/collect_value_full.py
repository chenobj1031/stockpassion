"""全市场价投数据采集：216 只退市（value_delisted.db）与 5,222 只活跃（value_full.db）。

约束：
- raw 库 data/stockpassion.db 与 pit.db 只读；不重抓 active raw（用 raw 库 2021-2026）；
- 退市股行情用腾讯备用入口；财务/股本用东财 F10（NOTICE_DATE）；分红送转配股用巨潮实施公告；
- 退市股估值不用东财退市估值表，按 不复权收盘 × 当时已公告股本 计算市值，PE/PB 用 F10 财务算；
- 取不到标查不到，不回填、不估算；支持断点续跑与 --force。
"""

from __future__ import annotations

import argparse
import bisect
import concurrent.futures
import json
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion.value_pilot import collect, store  # noqa: E402
from stockpassion.value_poc import rules as poc_rules  # noqa: E402
from stockpassion.value_poc import sources  # noqa: E402

RAW_DB = ROOT / "data" / "stockpassion.db"
PIT_DB = ROOT / "data" / "pit.db"
DELISTED_DB = ROOT / "data" / "value_delisted.db"
FULL_DB = ROOT / "data" / "value_full.db"
DELISTED_SAMPLE = ROOT / "pilot" / "value_delisted216.json"
ACTIVE_SAMPLE = ROOT / "pilot" / "value_active5222.json"
CACHE_DIR = Path(tempfile.gettempdir()) / "value_full_ann_txt"

ANNUAL_FULL = tuple(f"{y}-12-31" for y in range(2018, 2026))
SEMI_FULL = tuple(f"{y}-06-30" for y in range(2018, 2027))
REPORT_FULL = tuple(sorted(ANNUAL_FULL + SEMI_FULL))
VAL_START = "2018-01-01"
VAL_END = "2026-12-18"


def log(msg: str = "") -> None:
    print(msg, flush=True)


def code_suffix(code6: str, board: str) -> str:
    return f"{code6}.{'SH' if board in ('沪主板', '科创板') else 'SZ'}"


def load_universe(mode: str) -> dict[str, Any]:
    conn = sqlite3.connect(f"file:{PIT_DB}?mode=ro", uri=True)
    status = "delisted" if mode == "delisted" else "listed"
    rows = list(conn.execute(
        "SELECT code, list_date, delist_date, board, status FROM stock_life WHERE status=? ORDER BY code",
        (status,)))
    conn.close()
    stocks = []
    for code6, list_date, delist_date, board, st in rows:
        stocks.append({
            "code": code_suffix(code6, board), "code6": code6, "name": None,
            "board": board, "list_date": list_date, "delist_date": delist_date,
            "status": st, "strata": ["退市"] if mode == "delisted" else ["全市场活跃"],
            "notes": [],
        })
    payload = {
        "version": 1, "mode": mode, "source": "data/pit.db stock_life",
        "count": len(stocks), "stocks": stocks,
    }
    out = DELISTED_SAMPLE if mode == "delisted" else ACTIVE_SAMPLE
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def copy_reference_tables(conn: sqlite3.Connection, sample: dict[str, Any]) -> None:
    codes = [s["code"] for s in sample["stocks"]]
    placeholders = ",".join("?" * len(codes))
    pit = sqlite3.connect(f"file:{PIT_DB}?mode=ro", uri=True)
    pit.row_factory = sqlite3.Row
    life = []
    risk = []
    for code6, list_date, delist_date, board, status, source in pit.execute(
        f"SELECT code, list_date, delist_date, board, status, source FROM stock_life WHERE code IN ({placeholders})",
        [c.split(".")[0] for c in codes]):
        life.append({"code": code_suffix(code6, board), "list_date": list_date,
                     "delist_date": delist_date, "board": board, "status": status, "source": source})
    for r in pit.execute(
        f"SELECT code, start_date, end_date, type, source FROM risk_status WHERE code IN ({placeholders})",
        [c.split(".")[0] for c in codes]):
        risk.append({"code": code_suffix(r["code"], next(s["board"] for s in sample["stocks"] if s["code6"] == r["code"])),
                     "start_date": r["start_date"], "end_date": r["end_date"],
                     "type": r["type"], "source": r["source"]})
    pit.close()
    if life:
        store.upsert_stock_life(conn, life)
    if risk:
        store.upsert_risk_status(conn, risk)
    # 基准 H00985 从 raw 库复制（只读）
    raw = sqlite3.connect(f"file:{RAW_DB}?mode=ro", uri=True)
    bench = [{
        "trade_date": r[0], "close": r[1], "change_pct": r[2], "source": r[3],
    } for r in raw.execute("SELECT trade_date, close, change_pct, source FROM benchmark_h00985")]
    raw.close()
    if bench:
        store.upsert_benchmark(conn, bench)
    # stocks 骨架：不得用骨架里的空名称覆盖已有 stocks.name（如 F10 已写入的名称）
    existing_names = {row[0]: row[1] for row in conn.execute("SELECT code, name FROM stocks")}

    def _preserved_name(code: str, fallback: str | None) -> str | None:
        current = existing_names.get(code)
        if current is not None and str(current).strip():
            return current
        return fallback

    stock_rows = [{
        "code": s["code"], "name": _preserved_name(s["code"], s.get("name")), "board": s["board"],
        "list_date": s["list_date"], "delist_date": s["delist_date"], "status": s["status"],
        "is_financial": 0, "financial_subtype": None, "industry": None, "industry_csrc": None,
        "org_type": None, "org_id": None, "strata_json": s["strata"], "notes_json": s["notes"],
        "source": "data/pit.db stock_life",
    } for s in sample["stocks"]]
    store.upsert_stocks(conn, stock_rows)


def _ttm_net_profit(report: dict[str, Any], by_rd: dict[str, dict[str, Any]]) -> float | None:
    rd = str(report.get("report_date") or "")
    profit = report.get("parent_net_profit")
    if profit is None:
        return None
    if rd.endswith("12-31"):
        return float(profit)
    if rd.endswith("06-30"):
        y = int(rd[:4])
        prev_ann = by_rd.get(f"{y - 1}-12-31")
        prev_semi = by_rd.get(f"{y - 1}-06-30")
        if not prev_ann or not prev_semi:
            return None
        pa = prev_ann.get("parent_net_profit")
        ps = prev_semi.get("parent_net_profit")
        if pa is None or ps is None:
            return None
        return float(pa) + float(profit) - float(ps)
    return float(profit)


def build_delisted_valuation(
    code: str, board: str, raw_rows: list[dict[str, Any]],
    shares_rows: list[dict[str, Any]], reports: list[dict[str, Any]],
) -> dict[str, Any]:
    if not raw_rows:
        return {"rows": [], "removed": [], "status": ("unavailable", "查不到：腾讯日线为空")}
    if not shares_rows:
        return {"rows": [], "removed": [], "status": ("unavailable", "查不到：东财 F10 股本为空")}
    trade_dates = [r["trade_date"] for r in raw_rows]
    raw_by_date = {r["trade_date"]: r for r in raw_rows}
    shares_sorted = sorted(shares_rows, key=lambda r: (r["end_date"], r["notice_date"]))
    # 股本 as-of：END_DATE<=d 且 NOTICE_DATE<=d，取最新
    def shares_asof(d: str) -> tuple[float | None, float | None]:
        for row in reversed(shares_sorted):
            if row["end_date"] <= d and row["notice_date"] <= d:
                return row["total_shares"], row.get("float_shares")
        return None, None

    reports_by_rd = {str(r.get("report_date")): r for r in reports if r.get("report_date")}
    effective_reports: list[tuple[str, dict[str, Any]]] = []
    for rep in reports:
        notice = str(rep.get("notice_date") or "")
        if not notice:
            continue
        idx = bisect.bisect_right(trade_dates, notice)
        if idx >= len(trade_dates):
            continue
        eff = trade_dates[idx]
        if eff > VAL_END:
            continue
        effective_reports.append((eff, rep))
    effective_reports.sort(key=lambda x: x[0])
    eff_dates = [x[0] for x in effective_reports]

    rows: list[dict[str, Any]] = []
    skipped_no_shares = 0
    prev_close = None
    for d in trade_dates:
        bar = raw_by_date[d]
        close = bar.get("close")
        if close is None or close <= 0:
            continue
        change_rate = (close / prev_close - 1.0) if prev_close and prev_close > 0 else None
        prev_close = close
        if d < VAL_START or d > VAL_END:
            continue
        total_shares, float_shares = shares_asof(d)
        if total_shares is None:
            skipped_no_shares += 1
            continue
        mktcap = close * total_shares
        idx = bisect.bisect_right(eff_dates, d) - 1
        pe = pb = None
        if idx >= 0:
            rep = effective_reports[idx][1]
            ttm = _ttm_net_profit(rep, reports_by_rd)
            if ttm is not None and ttm != 0:
                pe = mktcap / ttm
            eq = rep.get("total_parent_equity")
            if eq is None:
                eq = rep.get("total_equity")
            if eq is not None and eq != 0:
                pb = mktcap / eq
        rows.append({
            "code": code, "trade_date": d, "close_price": close,
            "pe_ttm": pe, "pb_mrq": pb, "total_market_cap": mktcap,
            "float_market_cap": close * float_shares if float_shares else None,
            "total_shares": total_shares, "free_shares_a": float_shares,
            "change_rate": change_rate, "board_name": board,
            "source": "computed_raw_close_x_f10_shares",
        })
    detail = f"rows={len(rows)} shares_asof_missing={skipped_no_shares} reports_effective={len(effective_reports)}"
    status = ("ok", detail) if rows else ("unavailable", "查不到：无可用估值行 " + detail)
    return {"rows": rows, "removed": [], "status": status}


def filter_active_valuation(
    val_rows: list[dict[str, Any]], raw_rows: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, tuple[str, str]]:
    """活跃股估值停牌过滤：2021-01-04 起按 raw 交易日剔除停牌填充；2018-2020 raw 未重抓，保留并计未核对。"""
    raw_dates = {r["trade_date"] for r in raw_rows} if raw_rows else None
    kept: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    unchecked_pre2021 = 0
    if raw_dates is None:
        return list(val_rows), removed, unchecked_pre2021, (
            "unavailable", "查不到：raw 不可用，无法剔除停牌填充")
    for row in val_rows:
        d = str(row.get("trade_date"))[:10]
        if d < collect.RAW_START:
            kept.append(row)
            unchecked_pre2021 += 1
        elif d in raw_dates:
            kept.append(row)
        else:
            removed.append({**row, "fill_reason": "估值表有、raw库无（停牌日填充行）"})
    return kept, removed, unchecked_pre2021, (
        "ok", f"kept={len(kept)} removed={len(removed)} unchecked_pre2021={unchecked_pre2021}")


def base_worker(item: dict[str, Any], calendar_days: list[str], mode: str) -> dict[str, Any]:
    code = item["code"]
    fin = collect.fetch_financial_for_stock(
        code, calendar_days, annual_dates=ANNUAL_FULL,
        semi_dates=SEMI_FULL, report_dates=REPORT_FULL)
    statuses: dict[str, tuple[str, str]] = dict(fin["status"])
    result: dict[str, Any] = {"code": code, "item": item, "fin": fin, "statuses": statuses}
    if mode == "delisted":
        raw = collect.fetch_tencent_raw(code, collect.TENCENT_YEARS_DELISTED)
        raw_rows = raw["rows"]
        statuses["raw_tencent"] = raw["status"]
        statuses["raw_combined"] = raw["status"]
        try:
            shares_rows = collect.fetch_share_capital_history(code)
            statuses["share_capital"] = ("ok", f"rows={len(shares_rows)}") if shares_rows else ("unavailable", "查不到：东财 F10 股本为空")
        except Exception as exc:
            shares_rows = []
            statuses["share_capital"] = ("unavailable", f"查不到: {exc}")
        val = build_delisted_valuation(code, item["board"], raw_rows, shares_rows, fin.get("reports") or [])
        statuses["valuation_computed"] = val["status"]
        result.update({
            "raw_rows": raw_rows, "shares_rows": shares_rows,
            "val_rows": val["rows"], "removed": val["removed"],
        })
    else:
        raw_rows = collect.read_raw_db_bars(RAW_DB, code)
        statuses["raw_db"] = ("ok", f"rows={len(raw_rows)}") if raw_rows else ("unavailable", "查不到：raw 库无该股 2021-2026 日线")
        statuses["raw_combined"] = statuses["raw_db"]
        val = collect.fetch_valuation_for_stock(code, VAL_START, VAL_END)
        statuses["valuation"] = val["status"]
        val_rows = val["rows"]
        kept, removed, unchecked_pre2021, filter_status = filter_active_valuation(val_rows, raw_rows)
        statuses["suspension_filter"] = filter_status
        result.update({
            "raw_rows": raw_rows, "val_rows": kept, "removed": removed,
            "unchecked_pre2021": unchecked_pre2021,
        })
    return result


def run_base(args: argparse.Namespace, conn: sqlite3.Connection, sample: dict[str, Any], mode: str) -> None:
    calendar_days = collect.load_calendar(RAW_DB)
    log(f"[base:{mode}] 交易日历 N={len(calendar_days)}（{calendar_days[0]}~{calendar_days[-1]}）")
    done = {r[0] for r in conn.execute("SELECT code FROM source_status WHERE source='base' AND status='ok'")}
    items = [s for s in sample["stocks"] if args.force or s["code"] not in done]
    log(f"[base:{mode}] 总 N={len(sample['stocks'])}，待采集 N={len(items)}（已完成跳过 {len(sample['stocks']) - len(items)}）")
    if not items:
        return
    started = time.time()
    completed = 0
    futures: dict[concurrent.futures.Future, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        for item in items:
            futures[pool.submit(base_worker, item, calendar_days, mode)] = item
        while futures:
            done_set, _ = concurrent.futures.wait(futures, return_when=concurrent.futures.FIRST_COMPLETED)
            for future in done_set:
                item = futures.pop(future)
                code = item["code"]
                try:
                    res = future.result()
                except Exception as exc:
                    store.upsert_source_status(conn, [{
                        "code": code, "source": "base", "status": "error",
                        "detail": f"{type(exc).__name__}: {exc}",
                    }])
                    log(f"[base:{mode}] {code} 异常: {type(exc).__name__}: {exc}")
                    completed += 1
                    continue
                fin = res["fin"]
                survey = fin.get("survey") or {}
                org_type = fin.get("org_type")
                is_fin, subtype = poc_rules.classify_financial(
                    survey.get("industry"), survey.get("industry_csrc"), org_type)
                store.upsert_stocks(conn, [{
                    "code": code, "name": survey.get("name") or item.get("name"),
                    "board": item["board"], "list_date": item.get("list_date"),
                    "delist_date": item.get("delist_date"), "status": item.get("status"),
                    "is_financial": 1 if is_fin else 0, "financial_subtype": subtype,
                    "industry": survey.get("industry"), "industry_csrc": survey.get("industry_csrc"),
                    "org_type": org_type, "org_id": None,
                    "strata_json": item.get("strata", []), "notes_json": item.get("notes", []),
                    "source": "data/pit.db stock_life",
                }])
                if fin.get("reports"):
                    store.upsert_reports(conn, fin["reports"])
                if res.get("shares_rows"):
                    store.upsert(conn, "share_capital",
                                 ["code", "end_date", "notice_date", "total_shares", "float_shares", "source"],
                                 res["shares_rows"])
                if res.get("val_rows"):
                    store.upsert_valuation(conn, res["val_rows"])
                if res.get("removed"):
                    store.insert_removed(conn, [{
                        "code": code, "trade_date": row["trade_date"],
                        "close_price": row.get("close_price"), "pe_ttm": row.get("pe_ttm"),
                        "pb_mrq": row.get("pb_mrq"), "total_market_cap": row.get("total_market_cap"),
                        "source": row.get("source") or sources.SOURCE_VALUATION,
                        "reason": row.get("fill_reason") or "停牌日填充行",
                    } for row in res["removed"]])
                if res.get("raw_rows"):
                    store.upsert_raw_bars(conn, res["raw_rows"])
                status_rows = [{
                    "code": code, "source": source, "status": st, "detail": detail,
                } for source, (st, detail) in res["statuses"].items()]
                status_rows.append({
                    "code": code, "source": "base", "status": "ok",
                    "detail": f"reports={len(fin.get('reports') or [])} val={len(res.get('val_rows') or [])} raw={len(res.get('raw_rows') or [])}",
                })
                store.upsert_source_status(conn, status_rows)
                completed += 1
                if completed % 20 == 0 or completed == len(items):
                    elapsed = time.time() - started
                    log(f"[base:{mode}] {completed}/{len(items)} {code} val={len(res.get('val_rows') or [])} "
                        f"raw={len(res.get('raw_rows') or [])} 用时={elapsed:.1f}s")


def run_actions(args: argparse.Namespace, conn: sqlite3.Connection, sample: dict[str, Any], mode: str) -> None:
    try:
        cninfo_map = sources.fetch_cninfo_stock_list()
        log(f"[actions:{mode}] CNINFO 股票列表 N={len(cninfo_map)}")
    except Exception as exc:
        cninfo_map = {}
        log(f"[actions:{mode}] CNINFO 股票列表查不到: {exc}")
    status_map = dict(conn.execute("SELECT code, status FROM corporate_action_status"))
    codes_arg = getattr(args, "codes", None)
    if codes_arg:
        wanted = {c.strip() for c in codes_arg.split(",") if c.strip()}
        items = [s for s in sample["stocks"] if s["code"] in wanted]
    elif getattr(args, "retry_unavailable", False):
        items = [s for s in sample["stocks"] if status_map.get(s["code"]) == "unavailable"]
    elif getattr(args, "retry_problem", False):
        items = [
            s for s in sample["stocks"]
            if s["code"] not in status_map
            or status_map.get(s["code"]) in ("partial", "unverifiable", "unavailable")
        ]
    else:
        items = [s for s in sample["stocks"] if args.force or s["code"] not in status_map]
    log(f"[actions:{mode}] 总 N={len(sample['stocks'])}，待采集 N={len(items)}（已完成跳过 {len(sample['stocks']) - len(items)}）")
    if not items:
        return
    started = time.time()
    completed = 0
    futures: dict[concurrent.futures.Future, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        for item in items:
            org_id = (cninfo_map.get(item["code6"]) or {}).get("org_id")
            futures[pool.submit(collect.fetch_actions_for_stock, item["code"], org_id, CACHE_DIR)] = item
        while futures:
            done_set, _ = concurrent.futures.wait(futures, return_when=concurrent.futures.FIRST_COMPLETED)
            for future in done_set:
                item = futures.pop(future)
                code = item["code"]
                try:
                    res = future.result()
                except Exception as exc:
                    res = {"status": "unavailable", "detail": f"采集异常 {type(exc).__name__}: {exc}",
                           "events": [], "search_log": {"code": code, "error": str(exc)}}
                if (args.force or getattr(args, "retry_problem", False)
                        or getattr(args, "retry_unavailable", False)
                        or getattr(args, "codes", None)):
                    conn.execute("DELETE FROM corporate_actions WHERE code=?", (code,))
                if res.get("events"):
                    store.upsert_actions(conn, res["events"])
                store.upsert_action_status(conn, [{
                    "code": code, "status": res["status"], "detail": res.get("detail"),
                    "events_n": len(res.get("events") or []),
                    "search_log_json": res.get("search_log"), "checked_on": "2026-12-21",
                }])
                completed += 1
                if completed % 20 == 0 or completed == len(items):
                    elapsed = time.time() - started
                    log(f"[actions:{mode}] {completed}/{len(items)} {code} status={res['status']} "
                        f"events={len(res.get('events') or [])} 用时={elapsed:.1f}s")


def validate_share_asof(conn: sqlite3.Connection) -> dict[str, Any]:
    """退市股独立核对：估值股本 = 当时已公告股本（END_DATE<=d 且 NOTICE_DATE<=d），并审计股本跳变。"""
    codes = [r[0] for r in conn.execute(
        "SELECT code FROM stock_life WHERE status='delisted' ORDER BY code")]
    rows_checked = matched = mismatched = 0
    mismatch_examples: list[str] = []
    change_total = change_stocks = action_adjusted = restructuring = other = 0
    review_needed: list[str] = []
    restructuring_codes = {
        r[0] for r in conn.execute(
            "SELECT code FROM corporate_action_status WHERE detail LIKE '%重整转增不向原股东分配%'")
    }
    for code in codes:
        shares_rows = [dict(r) for r in conn.execute(
            "SELECT end_date, notice_date, total_shares FROM share_capital WHERE code=? "
            "ORDER BY end_date, notice_date", (code,))]
        val_rows = list(conn.execute(
            "SELECT trade_date, total_shares FROM valuation_daily WHERE code=? ORDER BY trade_date",
            (code,)))
        for trade_date, total_shares in val_rows:
            rows_checked += 1
            expected = None
            for sr in reversed(shares_rows):
                if sr["end_date"] <= trade_date and sr["notice_date"] <= trade_date:
                    expected = sr["total_shares"]
                    break
            if expected is not None and total_shares is not None and abs(expected - total_shares) <= 1e-6:
                matched += 1
            else:
                mismatched += 1
                if len(mismatch_examples) < 10:
                    mismatch_examples.append(f"{code} {trade_date} 估值股本={total_shares} 当时已公告={expected}")
        for i in range(1, len(val_rows)):
            d0, s0 = val_rows[i - 1]
            d1, s1 = val_rows[i]
            if s0 is None or s1 is None or abs(s1 - s0) <= 1e-6:
                continue
            change_total += 1
            change_stocks += 1
            acts = list(conn.execute(
                "SELECT action_type, share_ratio, rights_ratio, verification_json FROM corporate_actions "
                "WHERE code=? AND ex_date>? AND ex_date<=? "
                "AND action_type IN ('bonus_share','transfer_share','rights_issue')",
                (code, d0, d1)))
            ratio = 0.0
            for a in acts:
                if a["action_type"] == "rights_issue":
                    ratio += float(a["rights_ratio"] or 0)
                    continue
                exr = {}
                try:
                    exr = (json.loads(a["verification_json"] or "{}").get("ex_rights") or {})
                except (TypeError, ValueError):
                    exr = {}
                key = "bonus_ratio" if a["action_type"] == "bonus_share" else "transfer_ratio"
                value = exr.get(key)
                ratio += float(value if value is not None else (a["share_ratio"] or 0))
            if abs(s0 * (1 + ratio) - s1) <= max(1.0, s0 * 0.002):
                action_adjusted += 1
                continue
            has_nonapp = any("non_applicable" in (a["verification_json"] or "") for a in acts)
            if has_nonapp or code in restructuring_codes:
                restructuring += 1
                continue
            other += 1
            if abs(s1 / s0 - 1) > 0.05:
                bars = list(conn.execute(
                    "SELECT trade_date, open, close FROM raw_bars WHERE code=? AND trade_date<=? "
                    "ORDER BY trade_date DESC LIMIT 2", (code, d1)))
                gap = None
                if bars and bars[0]["trade_date"] == d1 and len(bars) > 1 and bars[1]["close"]:
                    gap = bars[0]["open"] / bars[1]["close"] - 1
                if gap is not None and gap <= -0.15:
                    review_needed.append(
                        f"{code} {d0}->{d1} 股本 {int(s0)}->{int(s1)} (x{s1 / s0:.3f}) 开盘跳空 {gap:.2%}")
    return {
        "rows_checked": rows_checked, "matched": matched, "mismatched": mismatched,
        "mismatch_examples": mismatch_examples,
        "share_changes": change_total, "share_change_stocks": change_stocks,
        "action_adjusted": action_adjusted, "restructuring_non_applicable": restructuring,
        "other_share_change": other, "review_needed": review_needed,
    }


def run_validate(args: argparse.Namespace, conn: sqlite3.Connection, sample: dict[str, Any], mode: str) -> None:
    try:
        cninfo_map = sources.fetch_cninfo_stock_list()
    except Exception as exc:
        cninfo_map = {}
        log(f"[validate:{mode}] CNINFO 股票列表查不到: {exc}")
    ann = collect.validate_announcement_dates(conn, sample, cninfo_map, sample_every=args.sample_every)
    log(f"[validate:{mode}] 公告日 vs 巨潮：抽样股票 N={ann['sampled_stocks']}，可比对 N={ann['n']}，"
        f"一致={ann['match']}，不一致={ann['mismatch']}，缺={ann['missing']}")
    store.upsert_validation(conn, [{"check_name": "announcement_vs_cninfo", "n": ann["n"], "summary_json": ann}])
    raw_start = collect.RAW_START if mode == "active" else None
    pre2021_raw_db = getattr(args, "pre2021_raw_db", None)
    if pre2021_raw_db is None and mode == "active":
        default_pre = ROOT / "data" / "raw_2018_2020.db"
        if default_pre.exists():
            pre2021_raw_db = default_pre
    val = collect.validate_valuation_vs_raw(
        conn, raw_start=raw_start,
        pre2021_raw_db=pre2021_raw_db if mode == "active" else None)
    log(f"[validate:{mode}] 估值 vs raw：可比股票 N={val['stocks_compared']}，估值行 N={val['valuation_dates']}，"
        f"同日对照 N={val['n']}，一致={val['match']}，不一致={val['mismatch']}，估值有raw无={val['missing_raw']}，"
        f"2018-2020 已核对 N={val.get('pre2021_n', 0)}（一致 {val.get('pre2021_match', 0)}，"
        f"不一致 {val.get('pre2021_mismatch', 0)}），未核对={val.get('unchecked_pre_raw', 0)} 行/"
        f"{val.get('unchecked_pre_raw_stocks', 0)} 只")
    log(f"[validate:{mode}] 停牌填充剔除 N={val['suspension_removed']} 条 / {val['suspension_removed_stocks']} 只；"
        f"raw 整只查不到 N={len(val['raw_unavailable_stocks'])}")
    store.upsert_validation(conn, [{"check_name": "valuation_vs_raw", "n": val["n"], "summary_json": val}])
    div = collect.validate_dividend_vs_raw(conn, raw_start=raw_start)
    log(f"[validate:{mode}] 分红除权 vs raw：事件 N={div['events']}，除权日 N={div['ex_dates']}，"
        f"可核对 N={div['checked']}，除权日缺 raw={div['ex_date_missing_raw']}，"
        f"区间外/未核对={div.get('unchecked_pre_raw', 0)}，"
        f"平均绝对偏离={div['mean_abs_gap']}，绝对中位={div['median_abs_gap']}，最大={div['max_abs_gap']}")
    store.upsert_validation(conn, [{"check_name": "dividend_vs_raw", "n": div["checked"], "summary_json": div}])
    if mode == "delisted":
        sh = validate_share_asof(conn)
        log(f"[validate:{mode}] 股本 as-of：核对行 N={sh['rows_checked']}，一致={sh['matched']}，不一致={sh['mismatched']}；"
            f"股本跳变 {sh['share_changes']} 次/{sh['share_change_stocks']} 只：送转配股调整={sh['action_adjusted']}，"
            f"重整转增不适用={sh['restructuring_non_applicable']}，其他股本变动={sh['other_share_change']}，"
            f"疑似漏除权需复核={len(sh['review_needed'])}")
        for item in sh["review_needed"][:10]:
            log(f"[validate:{mode}] 复核：{item}")
        store.upsert_validation(conn, [{"check_name": "delisted_share_asof", "n": sh["rows_checked"], "summary_json": sh}])
    # 覆盖汇总
    counts = dict(conn.execute("SELECT status, COUNT(*) FROM source_status WHERE source='base' GROUP BY status").fetchall())
    act = dict(conn.execute("SELECT status, COUNT(*) FROM corporate_action_status GROUP BY status").fetchall())
    val_range = conn.execute("SELECT MIN(trade_date), MAX(trade_date), COUNT(*), COUNT(DISTINCT code) FROM valuation_daily").fetchone()
    fin_range = conn.execute("SELECT MIN(report_date), MAX(report_date), COUNT(*), COUNT(DISTINCT code) FROM financial_reports").fetchone()
    summary = {
        "mode": mode, "stocks": len(sample["stocks"]), "base_status": counts,
        "action_status": act, "valuation": list(val_range), "financial": list(fin_range),
        "announcement_vs_cninfo": {k: ann.get(k) for k in (
            "sampled_stocks", "n", "match", "mismatch", "missing", "mismatch_examples")},
        "valuation_vs_raw": {k: val.get(k) for k in (
            "stocks_compared", "valuation_dates", "n", "match", "mismatch", "missing_raw",
            "unchecked_pre_raw", "unchecked_pre_raw_stocks", "pre2021_stocks_checked",
            "pre2021_n", "pre2021_match", "pre2021_mismatch", "pre2021_missing_raw",
            "suspension_removed", "suspension_removed_stocks")},
        "dividend_vs_raw": {k: div.get(k) for k in ("events", "ex_dates", "checked", "ex_date_missing_raw", "prev_close_missing_raw", "unchecked_pre_raw", "mean_abs_gap", "median_abs_gap", "max_abs_gap")},
    }
    if mode == "delisted":
        summary["delisted_share_asof"] = {k: sh.get(k) for k in (
            "rows_checked", "matched", "mismatched", "share_changes", "share_change_stocks",
            "action_adjusted", "restructuring_non_applicable", "other_share_change")}
        summary["delisted_share_asof"]["review_needed"] = sh["review_needed"]
    store.upsert_validation(conn, [{"check_name": "coverage_summary", "n": len(sample["stocks"]), "summary_json": summary}])
    log(f"[validate:{mode}] 覆盖：base={counts}；actions={act}；估值={list(val_range)}；财务={list(fin_range)}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("delisted", "active"), required=True)
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--step", choices=("base", "actions", "validate", "all"), default="all")
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--sample-every", type=int, default=20)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--retry-problem", action="store_true",
                        help="仅重采公司行为状态为 partial/unverifiable/unavailable 或未采集的股票")
    parser.add_argument("--retry-unavailable", action="store_true",
                        help="仅重采公司行为状态为 unavailable 的股票")
    parser.add_argument("--codes", default=None,
                        help="仅重采指定代码（逗号分隔）")
    parser.add_argument("--pre2021-raw-db", type=Path, default=None,
                        help="活跃股 2018-2020 raw 库路径（默认 data/raw_2018_2020.db，存在则用于估值核对）")
    args = parser.parse_args()
    args.db = args.db or (DELISTED_DB if args.mode == "delisted" else FULL_DB)
    sample = load_universe(args.mode)
    conn = store.connect(args.db)
    store.init_schema(conn)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    copy_reference_tables(conn, sample)
    if args.step in ("base", "all"):
        run_base(args, conn, sample, args.mode)
    if args.step in ("actions", "all"):
        run_actions(args, conn, sample, args.mode)
    if args.step in ("validate", "all"):
        run_validate(args, conn, sample, args.mode)
    conn.close()
    log(f"[done:{args.mode}] DB={args.db}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
