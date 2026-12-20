"""采集 300 只价投小回测数据到 data/value_pilot300.db（raw 库只读）。

用法：
    python scripts/collect_value_pilot300.py --step base --workers 8
    python scripts/collect_value_pilot300.py --step actions --workers 6
    python scripts/collect_value_pilot300.py --step validate
    python scripts/collect_value_pilot300.py --step all --workers 8
"""

from __future__ import annotations

import argparse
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

DEFAULT_DB = ROOT / "data" / "value_pilot300.db"
RAW_DB = ROOT / "data" / "stockpassion.db"
PIT_DB = ROOT / "data" / "pit.db"
SAMPLE = ROOT / "pilot" / "value_pilot300.json"
CACHE_DIR = Path(tempfile.gettempdir()) / "value_pilot300_ann_txt"


def log(message: str = "") -> None:
    print(message, flush=True)


def prepare_stocks_skeleton(conn: sqlite3.Connection, sample: dict[str, Any]) -> None:
    rows = []
    for item in sample["stocks"]:
        rows.append({
            "code": item["code"],
            "name": item.get("name"),
            "board": item.get("board"),
            "list_date": item.get("list_date"),
            "delist_date": item.get("delist_date"),
            "status": item.get("status"),
            "is_financial": 1 if "金融" in item.get("strata", []) else 0,
            "financial_subtype": None,
            "industry": None,
            "industry_csrc": None,
            "org_type": None,
            "org_id": None,
            "strata_json": item.get("strata", []),
            "notes_json": item.get("notes", []),
            "source": "pilot/value_pilot300.json",
        })
    store.upsert_stocks(conn, rows)


def _base_worker(item: dict[str, Any], calendar_days: list[str], raw_db: Path, org_id: str | None) -> dict[str, Any]:
    code = item["code"]
    fin = collect.fetch_financial_for_stock(code, calendar_days)
    val = collect.fetch_valuation_for_stock(code)
    statuses: dict[str, tuple[str, str]] = {}
    statuses.update(fin["status"])
    statuses["valuation"] = val["status"]

    raw_rows: list[dict[str, Any]] = []
    raw_errors: list[str] = []
    if item.get("status") == "delisted":
        tencent_res = collect.fetch_tencent_raw(code, collect.TENCENT_YEARS_DELISTED)
        raw_rows = tencent_res["rows"]
        statuses["raw_tencent"] = tencent_res["status"]
    else:
        raw_db_rows = collect.read_raw_db_bars(raw_db, code)
        statuses["raw_db"] = ("ok", f"rows={len(raw_db_rows)}") if raw_db_rows else ("empty", "查不到：raw 库无该股 2021-2026 日线")
        tencent_res = collect.fetch_tencent_raw(code, collect.TENCENT_YEARS_LISTED)
        statuses["raw_tencent"] = tencent_res["status"]
        by_date = {r["trade_date"]: r for r in tencent_res["rows"]}
        for row in raw_db_rows:
            by_date[row["trade_date"]] = row  # 2021-2026 以 raw 库为准
        raw_rows = [by_date[d] for d in sorted(by_date)]
    if raw_rows:
        statuses["raw_combined"] = ("ok", f"rows={len(raw_rows)}")
    else:
        statuses["raw_combined"] = ("unavailable", "查不到：raw 库与腾讯备用入口均无日线")
    return {
        "code": code,
        "item": item,
        "fin": fin,
        "val": val,
        "raw_rows": raw_rows,
        "statuses": statuses,
        "org_id": org_id,
    }


def run_base(args: argparse.Namespace, conn: sqlite3.Connection, sample: dict[str, Any]) -> None:
    calendar_days = collect.load_calendar(RAW_DB)
    log(f"[base] 交易日历 N={len(calendar_days)}（{calendar_days[0]} ~ {calendar_days[-1]}）")
    try:
        cninfo_map = sources.fetch_cninfo_stock_list()
        log(f"[base] CNINFO 股票列表 N={len(cninfo_map)}")
    except Exception as exc:
        cninfo_map = {}
        log(f"[base] CNINFO 股票列表查不到: {exc}")

    done = {
        r[0] for r in conn.execute(
            "SELECT code FROM source_status WHERE source='base' AND status='ok'")
    }
    items = [s for s in sample["stocks"] if args.force or s["code"] not in done]
    log(f"[base] 待采集 N={len(items)}（已完成跳过 N={len(sample['stocks']) - len(items)}）")
    if not items:
        return
    started = time.time()
    completed = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(
                _base_worker, item, calendar_days, RAW_DB,
                (cninfo_map.get(item["code"].split(".")[0]) or {}).get("org_id")): item
            for item in items
        }
        for future in concurrent.futures.as_completed(futures):
            item = futures[future]
            code = item["code"]
            try:
                res = future.result()
            except Exception as exc:
                store.upsert_source_status(conn, [{
                    "code": code, "source": "base", "status": "error", "detail": f"{type(exc).__name__}: {exc}",
                }])
                log(f"[base] {code} 异常: {type(exc).__name__}: {exc}")
                completed += 1
                continue
            fin = res["fin"]
            survey = fin.get("survey") or {}
            org_type = fin.get("org_type")
            is_fin, subtype = poc_rules.classify_financial(
                survey.get("industry"), survey.get("industry_csrc"), org_type)
            if "金融" in item.get("strata", []):
                is_fin = True
            stock_row = {
                "code": code,
                "name": survey.get("name") or item.get("name"),
                "board": item.get("board"),
                "list_date": item.get("list_date"),
                "delist_date": item.get("delist_date"),
                "status": item.get("status"),
                "is_financial": 1 if is_fin else 0,
                "financial_subtype": subtype,
                "industry": survey.get("industry"),
                "industry_csrc": survey.get("industry_csrc"),
                "org_type": org_type,
                "org_id": res.get("org_id"),
                "strata_json": item.get("strata", []),
                "notes_json": item.get("notes", []),
                "source": "pilot/value_pilot300.json",
            }
            store.upsert_stocks(conn, [stock_row])
            if fin.get("reports"):
                store.upsert_reports(conn, fin["reports"])
            val_rows = res["val"]["rows"]
            raw_rows = res["raw_rows"]
            raw_dates = {r["trade_date"] for r in raw_rows} if raw_rows else None
            filtered = poc_rules.filter_suspension_fills(val_rows, raw_dates)
            if filtered["kept"]:
                store.upsert_valuation(conn, filtered["kept"])
            if filtered["removed"]:
                store.insert_removed(conn, [{
                    "code": code,
                    "trade_date": row["trade_date"],
                    "close_price": row.get("close_price"),
                    "pe_ttm": row.get("pe_ttm"),
                    "pb_mrq": row.get("pb_mrq"),
                    "total_market_cap": row.get("total_market_cap"),
                    "source": row.get("source") or sources.SOURCE_VALUATION,
                    "reason": row.get("fill_reason") or "停牌日填充行",
                } for row in filtered["removed"]])
            if raw_rows:
                store.upsert_raw_bars(conn, raw_rows)
            status_rows = [{
                "code": code, "source": source, "status": status, "detail": detail,
            } for source, (status, detail) in res["statuses"].items()]
            status_rows.append({
                "code": code, "source": "suspension_filter",
                "status": "ok" if filtered["checked"] else "unavailable",
                "detail": f"kept={len(filtered['kept'])} removed={len(filtered['removed'])}"
                if filtered["checked"] else "查不到：raw 不可用，无法判定停牌填充",
            })
            status_rows.append({
                "code": code, "source": "base", "status": "ok",
                "detail": f"reports={len(fin.get('reports') or [])} val={len(filtered['kept'])} raw={len(raw_rows)}",
            })
            store.upsert_source_status(conn, status_rows)
            completed += 1
            if completed % 10 == 0 or completed == len(items):
                elapsed = time.time() - started
                log(
                    f"[base] {completed}/{len(items)} {code} "
                    f"年报/中报={len(fin.get('reports') or [])} 估值={len(filtered['kept'])} "
                    f"剔填充={len(filtered['removed'])} raw={len(raw_rows)} 用时={elapsed:.1f}s")


def run_actions(args: argparse.Namespace, conn: sqlite3.Connection, sample: dict[str, Any]) -> None:
    try:
        cninfo_map = sources.fetch_cninfo_stock_list()
        log(f"[actions] CNINFO 股票列表 N={len(cninfo_map)}")
    except Exception as exc:
        cninfo_map = {}
        log(f"[actions] CNINFO 股票列表查不到: {exc}")
    done = {r[0] for r in conn.execute("SELECT code FROM corporate_action_status")}
    items = [s for s in sample["stocks"] if args.force or s["code"] not in done]
    log(f"[actions] 待采集 N={len(items)}（已完成跳过 N={len(sample['stocks']) - len(items)}）")
    if not items:
        return
    started = time.time()
    completed = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(
                collect.fetch_actions_for_stock, item["code"],
                (cninfo_map.get(item["code"].split(".")[0]) or {}).get("org_id"),
                CACHE_DIR): item
            for item in items
        }
        for future in concurrent.futures.as_completed(futures):
            item = futures[future]
            code = item["code"]
            try:
                res = future.result()
            except Exception as exc:
                res = {
                    "status": "unavailable", "detail": f"采集异常 {type(exc).__name__}: {exc}",
                    "events": [], "search_log": {"code": code, "error": str(exc)},
                }
            if res.get("events"):
                store.upsert_actions(conn, res["events"])
            store.upsert_action_status(conn, [{
                "code": code,
                "status": res["status"],
                "detail": res.get("detail"),
                "events_n": len(res.get("events") or []),
                "search_log_json": res.get("search_log"),
                "checked_on": "2026-12-20",
            }])
            completed += 1
            if completed % 10 == 0 or completed == len(items):
                elapsed = time.time() - started
                log(
                    f"[actions] {completed}/{len(items)} {code} status={res['status']} "
                    f"events={len(res.get('events') or [])} 用时={elapsed:.1f}s")


def _print_validation(conn: sqlite3.Connection, sample: dict[str, Any], cninfo_map: dict[str, Any], sample_every: int) -> None:
    log("-" * 78)
    log("【校验 1：公告日 vs 巨潮年度报告公告（抽样）】")
    ann = collect.validate_announcement_dates(conn, sample, cninfo_map, sample_every=sample_every)
    log(
        f"抽样股票 N={ann['sampled_stocks']}；可比对 N={ann['n']} 对（2024/2025 年报）；"
        f"一致={ann['match']}，不一致={ann['mismatch']}，查不到/缺公告={ann['missing']}")
    for example in ann["examples"][:8]:
        log("  - " + example)
    store.upsert_validation(conn, [{
        "check_name": "announcement_vs_cninfo",
        "n": ann["n"],
        "summary_json": ann,
    }])

    log("-" * 78)
    log("【校验 2：估值 vs raw 收盘 / 停牌填充剔除】")
    val = collect.validate_valuation_vs_raw(conn)
    log(
        f"可比股票 N={val['stocks_compared']}；估值行 N={val['valuation_dates']}；"
        f"同日对照 N={val['n']}；一致={val['match']}，不一致={val['mismatch']}；"
        f"估值有但 raw 无 N={val['missing_raw']}")
    log(
        f"停牌填充剔除 N={val['suspension_removed']} 条，涉及股票 N={val['suspension_removed_stocks']} 只；"
        f"raw 整只查不到 N={len(val['raw_unavailable_stocks'])}"
        + (f"（{'、'.join(val['raw_unavailable_stocks'][:10])}）" if val["raw_unavailable_stocks"] else ""))
    for example in val["examples"][:8]:
        log("  - 不一致: " + example)
    store.upsert_validation(conn, [{
        "check_name": "valuation_vs_raw",
        "n": val["n"],
        "summary_json": val,
    }])

    log("-" * 78)
    log("【校验 3：分红/送转/配股除权日 vs raw】")
    div = collect.validate_dividend_vs_raw(conn)
    log(
        f"公司行为事件 N={div['events']}，除权日 N={div['ex_dates']}；"
        f"可核对 N={div['checked']}（raw 有除权日与前收）；"
        f"除权日 raw 缺行情 N={div['ex_date_missing_raw']}，前收缺 N={div['prev_close_missing_raw']}，"
        f"参考价不可算 N={div['reference_unavailable']}")
    if div["mean_abs_gap"] is not None:
        log(
            f"raw 开盘 vs 理论除权参考价：平均绝对偏离={div['mean_abs_gap']:.2%}，"
            f"中位绝对偏离={div['median_abs_gap']:.2%}，"
            f"最大绝对偏离={div['max_abs_gap']:.2%}（N={div['checked']}）")
    for example in div["examples"][:8]:
        log("  - " + example)
    store.upsert_validation(conn, [{
        "check_name": "dividend_vs_raw",
        "n": div["checked"],
        "summary_json": div,
    }])

    log("-" * 78)
    log("【数据覆盖概况】")
    fin_counts = list(conn.execute(
        "SELECT report_date, report_type, COUNT(*) FROM financial_reports GROUP BY report_date, report_type ORDER BY report_date"))
    log("财务覆盖（按报告期）：" + "；".join(f"{r[0]}({r[1]})={r[2]}" for r in fin_counts))
    fin_notice_missing = conn.execute(
        "SELECT COUNT(*) FROM financial_reports WHERE notice_date IS NULL OR notice_date=''").fetchone()[0]
    fin_eff_missing = conn.execute(
        "SELECT COUNT(*) FROM financial_reports WHERE effective_date IS NULL OR effective_date=''").fetchone()[0]
    fin_mismatch = conn.execute(
        "SELECT COUNT(*) FROM financial_reports WHERE notice_consistency LIKE 'mismatch%'").fetchone()[0]
    log(
        f"财务公告日：缺失 N={fin_notice_missing}，生效日缺失 N={fin_eff_missing}，"
        f"三表/指标公告日不一致 N={fin_mismatch}；年报/中报行数 N={conn.execute('SELECT COUNT(*) FROM financial_reports').fetchone()[0]}")
    val_range = conn.execute(
        "SELECT MIN(trade_date), MAX(trade_date), COUNT(*), COUNT(DISTINCT code) FROM valuation_daily").fetchone()
    log(
        f"估值覆盖：{val_range[0]} ~ {val_range[1]}，行数 N={val_range[2]}，股票 N={val_range[3]}；"
        "2016-2017 东财 RPT_VALUEANALYSIS_DET 返回空（查不到）")
    val_missing_stocks = [r[0] for r in conn.execute(
        "SELECT s.code FROM stocks s LEFT JOIN valuation_daily v ON v.code=s.code "
        "WHERE v.code IS NULL ORDER BY s.code")]
    log(f"估值整只查不到 N={len(val_missing_stocks)}" + (f"（{'、'.join(val_missing_stocks[:15])}）" if val_missing_stocks else ""))
    raw_counts = conn.execute(
        "SELECT source, COUNT(*), COUNT(DISTINCT code) FROM raw_bars GROUP BY source").fetchall()
    log("raw 日线覆盖：" + "；".join(f"{r[0]} rows={r[1]} stocks={r[2]}" for r in raw_counts))
    status_counts = Counter(dict(conn.execute(
        "SELECT status, COUNT(*) FROM corporate_action_status GROUP BY status").fetchall()))
    log(f"公司行为覆盖（股票 N={sum(status_counts.values())}）：{dict(status_counts)}")
    type_counts = Counter(dict(conn.execute(
        "SELECT action_type, COUNT(*) FROM corporate_actions GROUP BY action_type").fetchall()))
    log(f"公司行为事件：{dict(type_counts)}")
    missing_action_stocks = [r[0] for r in conn.execute(
        "SELECT code FROM corporate_action_status WHERE status NOT IN ('covered','no_event') ORDER BY code")]
    log(f"公司行为缺失/不可核对股票 N={len(missing_action_stocks)}"
        + (f"（{'、'.join(missing_action_stocks[:20])}）" if missing_action_stocks else ""))
    life_count = conn.execute("SELECT COUNT(*) FROM stock_life").fetchone()[0]
    risk_count = conn.execute("SELECT COUNT(*) FROM risk_status").fetchone()[0]
    n_stocks = len(sample["stocks"])
    log(f"PIT：stock_life N={life_count}/{n_stocks}，risk_status 区间 N={risk_count}")
    bench = conn.execute("SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM benchmark_h00985").fetchone()
    log(f"基准 H00985：N={bench[0]}，{bench[1]} ~ {bench[2]}")
    store.upsert_validation(conn, [{
        "check_name": "coverage_summary",
        "n": n_stocks,
        "summary_json": {
            "financial_by_period": [list(r) for r in fin_counts],
            "financial_notice_missing": fin_notice_missing,
            "financial_effective_missing": fin_eff_missing,
            "financial_notice_mismatch": fin_mismatch,
            "valuation_range": list(val_range),
            "valuation_missing_stocks": val_missing_stocks,
            "raw_counts": [list(r) for r in raw_counts],
            "action_status_counts": dict(status_counts),
            "action_type_counts": dict(type_counts),
            "action_missing_stocks": missing_action_stocks,
            "stock_life": life_count,
            "risk_status": risk_count,
            "benchmark": list(bench),
        },
    }])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--sample", type=Path, default=SAMPLE)
    parser.add_argument("--step", choices=("base", "actions", "validate", "all"), default="all")
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--fresh", action="store_true", help="删除并重建 data/value_pilot300.db")
    parser.add_argument("--force", action="store_true", help="忽略已完成标记重采")
    parser.add_argument("--sample-every", type=int, default=5, help="公告日抽样步长")
    args = parser.parse_args()

    sample = json.loads(args.sample.read_text(encoding="utf-8"))
    assert sample["stocks"], "样本为空"
    collect.enrich_sample_with_life(sample, PIT_DB)

    if args.fresh and args.db.exists():
        args.db.unlink()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    conn = store.connect(args.db)
    store.init_schema(conn)
    if conn.execute("SELECT COUNT(*) FROM stocks").fetchone()[0] == 0:
        prepare_stocks_skeleton(conn, sample)
        copied = collect.copy_base_tables(conn, sample, PIT_DB, RAW_DB)
        log(f"[init] 复制 PIT/基准：{copied}")
    log(f"目标库: {args.db}；步骤={args.step}；workers={args.workers}")

    if args.step in ("base", "all"):
        run_base(args, conn, sample)
    if args.step in ("actions", "all"):
        run_actions(args, conn, sample)
    if args.step in ("validate", "all"):
        try:
            cninfo_map = sources.fetch_cninfo_stock_list()
        except Exception:
            cninfo_map = {}
        _print_validation(conn, sample, cninfo_map, args.sample_every)
    conn.close()
    log("完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
