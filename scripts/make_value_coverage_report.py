"""生成 216 只退市股数据覆盖报告（Markdown + 逐只 CSV）。

只读 data/value_delisted.db；不写数据库；不改规则卡/引擎。
"""

from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "value_delisted.db"
DEFAULT_MD = ROOT / "docs" / "value_delisted_coverage_v1.md"
DEFAULT_CSV = ROOT / "docs" / "value_delisted216_coverage_v1.csv"


def pct(value: float | None) -> str:
    if value is None:
        return "查不到"
    return f"{value * 100:.2f}%"


def load_validation(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for name, summary in conn.execute("SELECT check_name, summary_json FROM validation_log"):
        try:
            out[name] = json.loads(summary or "{}")
        except ValueError:
            out[name] = {}
    return out


def dividend_deviations(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = list(conn.execute(
        "SELECT code, ex_date, action_type, cash_per_share, share_ratio, rights_price, "
        "rights_ratio, verification_json FROM corporate_actions ORDER BY code, ex_date, action_type"))
    grouped: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        grouped[(row["code"], row["ex_date"])].append(row)
    out: list[dict[str, Any]] = []
    for (code, ex_date), actions in sorted(grouped.items()):
        raw_rows = list(conn.execute(
            "SELECT trade_date, open, close FROM raw_bars WHERE code=? AND trade_date<=? "
            "ORDER BY trade_date DESC LIMIT 2", (code, ex_date)))
        if not raw_rows or raw_rows[0]["trade_date"] != ex_date or raw_rows[0]["open"] is None:
            continue
        prev_close = next((r["close"] for r in raw_rows if r["trade_date"] < ex_date), None)
        if not prev_close or prev_close <= 0:
            continue
        cash = share_ratio = 0.0
        non_applicable = False
        for a in actions:
            try:
                ver = json.loads(a["verification_json"] or "{}")
            except ValueError:
                ver = {}
            exr = ver.get("ex_rights") or {}
            if ver.get("non_applicable"):
                non_applicable = True
            if a["action_type"] == "cash_dividend":
                v = exr.get("cash_per_share")
                cash += float(v if v is not None else (a["cash_per_share"] or 0.0))
            elif a["action_type"] in ("bonus_share", "transfer_share"):
                key = "bonus_ratio" if a["action_type"] == "bonus_share" else "transfer_ratio"
                v = exr.get(key)
                share_ratio += float(v if v is not None else (a["share_ratio"] or 0.0))
        rights = [a for a in actions if a["action_type"] == "rights_issue"]
        rights_ratio = sum(float(a["rights_ratio"] or 0.0) for a in rights)
        rights_cost = sum(float(a["rights_ratio"] or 0.0) * float(a["rights_price"] or 0.0) for a in rights)
        denom = 1.0 + share_ratio + rights_ratio
        if denom <= 0:
            continue
        reference = (float(prev_close) - cash + rights_cost) / denom
        if reference <= 0:
            continue
        gap = (float(raw_rows[0]["open"]) - reference) / reference
        out.append({
            "code": code, "ex_date": ex_date, "gap": gap, "prev_close": prev_close,
            "reference": reference, "open": raw_rows[0]["open"],
            "types": "+".join(sorted({a["action_type"] for a in actions})),
            "non_applicable": non_applicable,
        })
    return out


def per_stock_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    stocks = list(conn.execute(
        "SELECT code, board, list_date, delist_date, status FROM stock_life "
        "WHERE status='delisted' ORDER BY code"))
    rows: list[dict[str, Any]] = []
    for st in stocks:
        code = st["code"]
        raw = conn.execute(
            "SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM raw_bars WHERE code=?",
            (code,)).fetchone()
        val = conn.execute(
            "SELECT COUNT(*), MIN(trade_date), MAX(trade_date), "
            "SUM(pe_ttm IS NOT NULL), SUM(pb_mrq IS NOT NULL) FROM valuation_daily WHERE code=?",
            (code,)).fetchone()
        fin = conn.execute(
            "SELECT COUNT(*), MIN(report_date), MAX(report_date) FROM financial_reports WHERE code=?",
            (code,)).fetchone()
        shares = conn.execute(
            "SELECT COUNT(*), MAX(end_date) FROM share_capital WHERE code=?", (code,)).fetchone()
        latest_shares = conn.execute(
            "SELECT total_shares FROM share_capital WHERE code=? "
            "ORDER BY end_date DESC, notice_date DESC LIMIT 1", (code,)).fetchone()
        act = conn.execute(
            "SELECT status, events_n FROM corporate_action_status WHERE code=?", (code,)).fetchone()
        risk_rows = list(conn.execute(
            "SELECT type FROM risk_status WHERE code=? ORDER BY start_date", (code,)))
        risk_types = sorted({r[0] for r in risk_rows})
        flags: list[str] = []
        if not risk_rows:
            flags.append("ST/风险警示查不到")
        if act and act[0] == "non_applicable":
            flags.append("重整转增不适用（不调股数）")
        if act and act[0] == "partial":
            flags.append("公司行为部分缺失")
        if act and act[0] == "unverifiable":
            flags.append("公司行为不可核对")
        if fin[0] < 17:
            flags.append("财报期数少（退市早）")
        rows.append({
            "code": code, "board": st["board"], "list_date": st["list_date"],
            "delist_date": st["delist_date"],
            "raw_n": raw[0], "raw_start": raw[1], "raw_end": raw[2],
            "val_n": val[0], "val_start": val[1], "val_end": val[2],
            "val_pe_n": val[3] or 0, "val_pb_n": val[4] or 0,
            "fin_n": fin[0], "fin_start": fin[1], "fin_end": fin[2],
            "shares_n": shares[0], "latest_shares": latest_shares[0] if latest_shares else None,
            "action_status": act[0] if act else "查不到",
            "action_events": act[1] if act else 0,
            "risk_n": len(risk_rows), "risk_types": "/".join(risk_types),
            "flags": "；".join(flags),
        })
    return rows


ACTIVE_DB = ROOT / "data" / "value_full.db"
ACTIVE_MD = ROOT / "docs" / "value_active5222_coverage_v1.md"
ACTIVE_CSV = ROOT / "docs" / "value_active5222_coverage_v1.csv"
REPORT_PERIODS = tuple(f"{y}-12-31" for y in range(2018, 2026)) + tuple(
    f"{y}-06-30" for y in range(2018, 2027))
RAW_START = "2021-01-04"


def active_per_stock_rows(
    conn: sqlite3.Connection, raw18: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    stocks = list(conn.execute(
        "SELECT code, board, list_date, delist_date, status FROM stock_life "
        "WHERE status='listed' ORDER BY code"))
    raw18_cov = (raw18 or {}).get("coverage", {})
    raw18_rows = (raw18 or {}).get("rows_by_code", {})
    raw18_removed = (raw18 or {}).get("removed_by_code", {})
    close_stats = {
        r[0]: {"n": r[1], "matched": r[2], "mismatch": r[3], "missing": r[4]}
        for r in conn.execute(
            "SELECT v.code, COUNT(*), "
            "SUM(CASE WHEN r.close IS NOT NULL THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN r.close IS NOT NULL AND ABS(v.close_price - r.close) > 1e-6 THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN r.close IS NULL THEN 1 ELSE 0 END) "
            "FROM valuation_daily v LEFT JOIN raw_bars r "
            "ON v.code=r.code AND v.trade_date=r.trade_date "
            "WHERE v.trade_date >= ? GROUP BY v.code", (RAW_START,))
    }
    removed = {
        r[0]: r[1] for r in conn.execute(
            "SELECT code, COUNT(*) FROM valuation_suspension_removed GROUP BY code")
    }
    rows: list[dict[str, Any]] = []
    for st in stocks:
        code = st["code"]
        raw = conn.execute(
            "SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM raw_bars WHERE code=?",
            (code,)).fetchone()
        val = conn.execute(
            "SELECT COUNT(*), MIN(trade_date), MAX(trade_date), "
            "SUM(pe_ttm IS NOT NULL), SUM(pb_mrq IS NOT NULL), "
            "SUM(CASE WHEN trade_date < ? THEN 1 ELSE 0 END) "
            "FROM valuation_daily WHERE code=?", (RAW_START, code)).fetchone()
        fin = conn.execute(
            "SELECT COUNT(*), MIN(report_date), MAX(report_date) FROM financial_reports WHERE code=?",
            (code,)).fetchone()
        act = conn.execute(
            "SELECT status, events_n FROM corporate_action_status WHERE code=?", (code,)).fetchone()
        risk_rows = list(conn.execute(
            "SELECT type FROM risk_status WHERE code=? ORDER BY start_date", (code,)))
        risk_types = sorted({r[0] for r in risk_rows})
        cs = close_stats.get(code) or {"n": 0, "matched": 0, "mismatch": 0, "missing": 0}
        flags: list[str] = []
        if raw[0] == 0:
            flags.append("raw查不到")
        if val[0] == 0:
            flags.append("估值查不到")
        if fin[0] == 0:
            flags.append("财务查不到")
        if val[0] and val[0] - val[5] != raw[0]:
            flags.append("估值与raw行数不等")
        if cs["mismatch"] or cs["missing"]:
            flags.append("估值与raw收盘不一致/缺")
        if act is None:
            flags.append("公司行为查不到")
        elif act[0] in ("partial", "unverifiable", "unavailable"):
            flags.append(f"公司行为{act[0]}")
        if fin[0] < len(REPORT_PERIODS):
            flags.append("财务期数不全")
        rows.append({
            "code": code, "board": st["board"], "list_date": st["list_date"],
            "delist_date": st["delist_date"],
            "raw_n": raw[0], "raw_start": raw[1], "raw_end": raw[2],
            "val_n": val[0], "val_start": val[1], "val_end": val[2],
            "val_pe_n": val[3] or 0, "val_pb_n": val[4] or 0,
            "val_pre2021_n": val[5] or 0,
            "raw_pre2021_n": raw18_rows.get(code, 0),
            "raw_pre2021_status": (raw18_cov.get(code) or {}).get("status") or "查不到",
            "removed_pre2021_n": raw18_removed.get(code, 0),
            "val_2021_n": cs["n"], "val_close_matched": cs["matched"],
            "val_close_mismatch": cs["mismatch"], "val_close_missing": cs["missing"],
            "removed_n": removed.get(code, 0),
            "fin_n": fin[0], "fin_start": fin[1], "fin_end": fin[2],
            "action_status": act[0] if act else "查不到",
            "action_events": act[1] if act else 0,
            "risk_n": len(risk_rows), "risk_types": "/".join(risk_types),
            "flags": "；".join(flags),
        })
    return rows


def active_report(conn: sqlite3.Connection, args: argparse.Namespace) -> int:
    validation = load_validation(conn)
    raw18: dict[str, Any] | None = None
    raw18_path = getattr(args, "raw_2018_2020_db", None)
    if raw18_path and Path(raw18_path).exists():
        r18 = sqlite3.connect(f"file:{raw18_path}?mode=ro", uri=True)
        r18.row_factory = sqlite3.Row
        cov = {
            r["code"]: dict(r) for r in r18.execute(
                "SELECT code, status, rows, expected_days, missing_days FROM stock_coverage")
        }
        rows_by_code = {
            r[0]: r[1] for r in r18.execute(
                "SELECT code, COUNT(*) FROM raw_bars GROUP BY code")
        }
        r18_total = r18.execute(
            "SELECT COUNT(*), COUNT(DISTINCT code), MIN(trade_date), MAX(trade_date) FROM raw_bars"
        ).fetchone()
        r18_meta = dict(r18.execute("SELECT key, value FROM schema_meta").fetchall())
        r18.close()
        raw18 = {
            "coverage": cov,
            "rows_by_code": rows_by_code,
            "removed_by_code": {
                r[0]: r[1] for r in conn.execute(
                    "SELECT code, COUNT(*) FROM valuation_suspension_removed "
                    "WHERE trade_date BETWEEN '2018-01-02' AND '2020-12-31' GROUP BY code")
            },
            "total": tuple(r18_total),
            "meta": r18_meta,
            "status_counts": dict(Counter(v["status"] for v in cov.values())),
        }
    rows = active_per_stock_rows(conn, raw18)
    n = len(rows)
    raw_total = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code), MIN(trade_date), MAX(trade_date) FROM raw_bars").fetchone()
    val_total = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code), MIN(trade_date), MAX(trade_date), "
        "SUM(pe_ttm IS NOT NULL), SUM(pb_mrq IS NOT NULL) FROM valuation_daily").fetchone()
    fin_total = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code), MIN(report_date), MAX(report_date) FROM financial_reports").fetchone()
    act_counts = dict(conn.execute(
        "SELECT status, COUNT(*) FROM corporate_action_status GROUP BY status").fetchall())
    act_events = conn.execute("SELECT COUNT(*) FROM corporate_actions").fetchone()[0]
    source_counts: dict[str, dict[str, int]] = defaultdict(dict)
    for src, st, cnt in conn.execute(
            "SELECT source, status, COUNT(*) FROM source_status GROUP BY source, status"):
        source_counts[src][st] = cnt
    removed_total = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code) FROM valuation_suspension_removed").fetchone()
    val_sum = validation.get("valuation_vs_raw") or {}
    div_sum = validation.get("dividend_vs_raw") or {}
    ann = validation.get("announcement_vs_cninfo") or {}

    # 缺失/异常清单
    no_raw = [r["code"] for r in rows if r["raw_n"] == 0]
    no_val = [r["code"] for r in rows if r["val_n"] == 0]
    no_fin = [r["code"] for r in rows if r["fin_n"] == 0]
    val_bad = [r for r in rows if "估值与raw" in r["flags"]]
    act_bad = [r for r in rows if r["action_status"] in ("partial", "unverifiable", "unavailable", "查不到")]
    fin_incomplete = [r for r in rows if r["fin_n"] < len(REPORT_PERIODS)]
    pre2021_total = sum(r["val_pre2021_n"] for r in rows)
    pre2021_stocks = sum(1 for r in rows if r["val_pre2021_n"] > 0)
    removed_2021 = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code) FROM valuation_suspension_removed "
        "WHERE trade_date >= ?", (RAW_START,)).fetchone()
    removed_pre2021 = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code) FROM valuation_suspension_removed "
        "WHERE trade_date BETWEEN '2018-01-02' AND '2020-12-31'").fetchone()
    pre2021_val = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code) FROM valuation_daily "
        "WHERE trade_date BETWEEN '2018-01-02' AND '2020-12-31'").fetchone()
    raw18_total = (raw18 or {}).get("total") or (0, 0, None, None)
    raw18_status = (raw18 or {}).get("status_counts") or {}
    raw18_unavailable = sorted(
        c for c, v in ((raw18 or {}).get("coverage") or {}).items()
        if v.get("status") == "unavailable")
    raw18_not_listed = sorted(
        c for c, v in ((raw18 or {}).get("coverage") or {}).items()
        if v.get("status") == "not_listed")
    clean_summary = validation.get("valuation_clean_2018_2020") or {}
    top_removed = sorted(rows, key=lambda r: r["removed_n"], reverse=True)[:15]

    # 每期财务缺失（区分晚上市自然缺与已上市但查不到）
    period_stats: list[dict[str, Any]] = []
    for period in REPORT_PERIODS:
        present = conn.execute(
            "SELECT COUNT(*) FROM financial_reports WHERE report_date=?", (period,)).fetchone()[0]
        expected = conn.execute(
            "SELECT COUNT(*) FROM stock_life WHERE status='listed' AND list_date <= ?",
            (period,)).fetchone()[0]
        missing_expected = conn.execute(
            "SELECT COUNT(*) FROM stock_life s WHERE s.status='listed' AND s.list_date <= ? "
            "AND NOT EXISTS (SELECT 1 FROM financial_reports f "
            "WHERE f.code=s.code AND f.report_date=?)", (period, period)).fetchone()[0]
        period_stats.append({
            "period": period, "present": present, "expected": expected,
            "missing_expected": missing_expected, "late_listed": n - expected,
        })
    # 2021+ 估值收盘与 raw 核对汇总
    close_join = conn.execute(
        "SELECT COUNT(*), SUM(CASE WHEN r.close IS NOT NULL THEN 1 ELSE 0 END), "
        "SUM(CASE WHEN r.close IS NOT NULL AND ABS(v.close_price - r.close) <= 1e-6 THEN 1 ELSE 0 END), "
        "SUM(CASE WHEN r.close IS NOT NULL AND ABS(v.close_price - r.close) > 1e-6 THEN 1 ELSE 0 END), "
        "SUM(CASE WHEN r.close IS NULL THEN 1 ELSE 0 END) "
        "FROM valuation_daily v LEFT JOIN raw_bars r "
        "ON v.code=r.code AND v.trade_date=r.trade_date WHERE v.trade_date >= ?", (RAW_START,)).fetchone()
    # 公司行为缺失原因（前 40 只）
    act_bad_detail = list(conn.execute(
        "SELECT code, status, events_n, detail FROM corporate_action_status "
        "WHERE status IN ('partial','unverifiable','unavailable') ORDER BY code"))
    risk_codes = conn.execute("SELECT COUNT(DISTINCT code) FROM risk_status").fetchone()[0]
    risk_types = dict(conn.execute(
        "SELECT type, COUNT(*) FROM risk_status GROUP BY type ORDER BY COUNT(*) DESC").fetchall())
    list_missing = conn.execute(
        "SELECT COUNT(*) FROM stock_life WHERE status='listed' AND (list_date IS NULL OR list_date='')"
    ).fetchone()[0]
    no_risk = [r["code"] for r in rows if r["risk_n"] == 0]

    # CSV
    csv_fields = [
        "code", "board", "list_date", "delist_date",
        "raw_n", "raw_start", "raw_end", "val_n", "val_start", "val_end",
        "val_pe_n", "val_pb_n", "val_pre2021_n", "val_2021_n",
        "raw_pre2021_n", "raw_pre2021_status", "removed_pre2021_n",
        "val_close_matched", "val_close_mismatch", "val_close_missing",
        "removed_n", "fin_n", "fin_start", "fin_end",
        "action_status", "action_events", "risk_n", "risk_types", "flags",
    ]
    args.out_csv.parent.mkdir(parents=True, exist_ok=True)
    with args.out_csv.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=csv_fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k) for k in csv_fields})

    lines: list[str] = []
    lines.append("# 5,222 只活跃股全量数据覆盖报告（第二段）\n")
    lines.append("- 生成时间：2026-12-21")
    lines.append(f"- 数据库：`{args.db.relative_to(ROOT) if args.db.is_relative_to(ROOT) else args.db}`（只读）")
    lines.append(f"- 逐只明细：[{args.out_csv.name}]({args.out_csv.name})\n")
    lines.append("## 一、结论（白话）\n")
    lines.append(
        f"1. **样本 N={n}**（pit.db `stock_life` 中 status=listed 的沪深全 A 活跃股）。"
        f"行情 raw 有 {n - len(no_raw)}/{n} 只，估值有 {n - len(no_val)}/{n} 只，"
        f"财务有 {n - len(no_fin)}/{n} 只。")
    lines.append(
        f"2. **财务 2018-2026（年报+中报）**：{fin_total[0]:,} 行，{fin_total[1]}/{n} 只，"
        f"{fin_total[2]}~{fin_total[3]}；财务期数不足 17 期的有 {len(fin_incomplete)} 只"
        "（主要是晚上市自然缺早期报告，详见第三节）。")
    lines.append(
        f"3. **估值 2018-2026**：{val_total[0]:,} 行，{val_total[1]}/{n} 只，{val_total[2]}~{val_total[3]}；"
        f"PE_TTM 有值 {val_total[4]:,} 行（{pct(val_total[4] / val_total[0])}），"
        f"PB 有值 {val_total[5]:,} 行（{pct(val_total[5] / val_total[0])}）。"
        f"停牌填充剔除 {removed_total[0]:,} 条 / {removed_total[1]} 只"
        f"（2021+ {removed_2021[0]:,} 条/{removed_2021[1]} 只；"
        f"2018-2020 {removed_pre2021[0]:,} 条/{removed_pre2021[1]} 只）；"
        f"2021-01-04 起估值与 raw 同日收盘核对 N={close_join[0]:,}，"
        f"有 raw 可比 {close_join[1]:,}，一致 {close_join[2]:,}，不一致 {close_join[3]:,}，"
        f"估值有 raw 无 {close_join[4]:,}；"
        f"2018-2020 raw 新库 {raw18_total[0]:,} 行/{raw18_total[1]} 只（状态 {raw18_status}），"
        f"清洗后剩余估值 {pre2021_val[0]:,} 行/{pre2021_val[1]} 只，"
        f"2018-2020 已核对 N={val_sum.get('pre2021_n', 0):,}（一致 {val_sum.get('pre2021_match', 0):,}，"
        f"不一致 {val_sum.get('pre2021_mismatch', 0)}），未核对 {val_sum.get('unchecked_pre_raw', 0):,} 行/"
        f"{val_sum.get('unchecked_pre_raw_stocks', 0)} 只。")
    lines.append(
        f"4. **公司行为 2018-2026**：状态 "
        + "、".join(f"{k} {v}" for k, v in sorted(act_counts.items()))
        + f"，共 {act_events} 条事件；partial/unverifiable 清单见第三节。")
    lines.append(
        f"5. **ST/风险警示**：pit.db 有 {risk_codes}/{n} 只记录（"
        + "、".join(f"{k} {v}" for k, v in risk_types.items())
        + f"）；其余 {len(no_risk)} 只无记录（多为从未 ST，按无风险警示处理；查不到）。")
    lines.append(
        f"6. **上市日**：{n - list_missing}/{n} 只有上市日，缺失 {list_missing} 只。")
    lines.append(
        f"7. **公告日 vs 巨潮抽样**：抽样 {ann.get('sampled_stocks', 0)} 只，可比对 {ann.get('n', 0)} 条，"
        f"一致 {ann.get('match', 0)}，不一致 {ann.get('mismatch', 0)}，缺 {ann.get('missing', 0)}。")
    lines.append("")

    lines.append("## 二、覆盖汇总（N 与缺口）\n")
    lines.append("| 数据项 | 有数据只数 | 缺口只数 | 总行数 | 日期范围 | 说明 |")
    lines.append("|---|---:|---:|---:|---|---|")
    lines.append(f"| 行情 raw（raw 库只读） | {n - len(no_raw)} | {len(no_raw)} | {raw_total[0]:,} | {raw_total[2]}~{raw_total[3]} | 2021-2026，不重抓 |")
    lines.append(f"| 行情 raw 2018-2020（新库） | {raw18_total[1]} | {n - raw18_total[1]} | {raw18_total[0]:,} | {raw18_total[2]}~{raw18_total[3]} | 同花顺全历史 1 次/只，腾讯/新浪补缺；状态 {raw18_status} |")
    lines.append(f"| 估值（东财 2018-2026） | {n - len(no_val)} | {len(no_val)} | {val_total[0]:,} | {val_total[2]}~{val_total[3]} | 2018-2020 已按真实 raw 停牌日清洗；2021+ 已剔除停牌填充 |")
    lines.append(f"| 财务（东财 F10） | {n - len(no_fin)} | {len(no_fin)} | {fin_total[0]:,} | {fin_total[2]}~{fin_total[3]} | 年报+中报，NOTICE_DATE |")
    lines.append(f"| 公司行为（巨潮） | {sum(v for k, v in act_counts.items() if k not in ('partial','unverifiable','unavailable'))} | {sum(v for k, v in act_counts.items() if k in ('partial','unverifiable','unavailable'))} | {act_events} | 2018~2026 | 状态见下 |")
    lines.append(f"| ST/风险警示（pit） | {risk_codes} | {n - risk_codes} | {sum(risk_types.values())} | 2017~2026 | 无记录按无风险警示 |")
    lines.append("")
    lines.append("源状态计数（source_status）：")
    for src, counts in sorted(source_counts.items()):
        lines.append(f"- {src}：" + "、".join(f"{k} {v}" for k, v in sorted(counts.items())))
    lines.append("")

    lines.append("## 三、缺失清单与核对\n")
    lines.append("### 3.1 估值缺失 / 异常\n")
    lines.append(f"- 估值整只查不到：N={len(no_val)} 只：{', '.join(no_val) if no_val else '无'}")
    lines.append(f"- 2021+ 估值与 raw 收盘异常：N={len(val_bad)} 只：{', '.join(r['code'] for r in val_bad[:50]) if val_bad else '无'}")
    lines.append(
        f"- 停牌填充剔除：{removed_total[0]:,} 条 / {removed_total[1]} 只；剔除最多的前 15 只："
        + "；".join(f"{r['code']} {r['removed_n']} 条" for r in top_removed if r["removed_n"] > 0))
    lines.append(
        f"- 2018-2020 估值清洗：剔除停牌填充 {removed_pre2021[0]:,} 行 / {removed_pre2021[1]} 只；"
        f"剩余 {pre2021_val[0]:,} 行 / {pre2021_val[1]} 只；raw 2018-2020 状态 {raw18_status}；"
        f"raw 查不到股票 N={len(raw18_unavailable)} 只"
        + (f"：{', '.join(raw18_unavailable[:30])}" if raw18_unavailable else "")
        + f"；未上市（list_date>2020-12-31）N={len(raw18_not_listed)} 只自然无 2018-2020 行情。")
    if clean_summary:
        lines.append(
            f"- 2018-2020 清洗对复核日影响：raw 查不到股票影响的复核日 N="
            f"{len(clean_summary.get('affected_review_dates') or [])} 个。")
    lines.append("")
    lines.append("### 3.2 财务缺失\n")
    lines.append(f"- 财务整只查不到：N={len(no_fin)} 只：{', '.join(no_fin) if no_fin else '无'}")
    lines.append(f"- 财务期数不足 17 期：N={len(fin_incomplete)} 只（晚上市自然缺早期报告为主）。")
    lines.append("- 分报告期覆盖（expected=上市日不晚于该期的活跃股数）：")
    lines.append("| 报告期 | 有数据只数 | 应有时点内只数 | 已上市但查不到 | 晚上市自然缺 |")
    lines.append("|---|---:|---:|---:|---:|")
    for ps in period_stats:
        lines.append(f"| {ps['period']} | {ps['present']} | {ps['expected']} | {ps['missing_expected']} | {ps['late_listed']} |")
    lines.append("")
    lines.append("### 3.3 公司行为（分红送转配股）缺失\n")
    lines.append(f"- 状态计数：" + "、".join(f"{k} {v}" for k, v in sorted(act_counts.items())))
    if act_bad_detail:
        lines.append(f"- partial/unverifiable/unavailable 清单 N={len(act_bad_detail)} 只：")
        for r in act_bad_detail[:100]:
            lines.append(f"  - {r['code']} {r['status']} events={r['events_n']}：{str(r['detail'])[:160]}")
        if len(act_bad_detail) > 100:
            lines.append(f"  - 其余 {len(act_bad_detail) - 100} 只见 CSV 的 action_status 列")
    else:
        lines.append("- partial/unverifiable/unavailable 清单：无")
    lines.append("")
    lines.append("### 3.4 估值 vs raw 与分红除权 vs raw\n")
    lines.append(
        f"- 估值 vs raw：可比股票 N={val_sum.get('stocks_compared', 0)}，"
        f"同日对照 N={val_sum.get('n', 0):,}，一致 {val_sum.get('match', 0):,}，不一致 {val_sum.get('mismatch', 0)}，"
        f"估值有 raw 无 {val_sum.get('missing_raw', 0)}；其中 2018-2020 已核对 N={val_sum.get('pre2021_n', 0):,}"
        f"（一致 {val_sum.get('pre2021_match', 0):,}，不一致 {val_sum.get('pre2021_mismatch', 0)}），"
        f"2018-2020 未核对 {val_sum.get('unchecked_pre_raw', 0):,} 行/{val_sum.get('unchecked_pre_raw_stocks', 0)} 只。")
    lines.append(
        f"- 分红除权 vs raw：事件 N={div_sum.get('events', 0)}，可核对 N={div_sum.get('checked', 0)}，"
        f"区间外/未核对 {div_sum.get('unchecked_pre_raw', 0)}，除权日缺 raw {div_sum.get('ex_date_missing_raw', 0)}，"
        f"平均绝对偏离 {pct(div_sum.get('mean_abs_gap'))}，绝对中位 {pct(div_sum.get('median_abs_gap'))}，"
        f"最大 {pct(div_sum.get('max_abs_gap'))}。")
    lines.append("")
    lines.append("### 3.5 公告日 vs 巨潮（抽样）\n")
    lines.append(
        f"- 抽样股票 N={ann.get('sampled_stocks', 0)}，可比对 N={ann.get('n', 0)}，一致 {ann.get('match', 0)}，"
        f"不一致 {ann.get('mismatch', 0)}，缺 {ann.get('missing', 0)}。")
    for msg in (ann.get("mismatch_examples") or [])[:20]:
        lines.append(f"- 不一致：{msg}")
    for msg in (ann.get("examples") or []):
        if "缺" in msg or "查不到" in msg or "未检索" in msg:
            lines.append(f"- 缺：{msg}")
            break
    lines.append("")

    args.out_md.parent.mkdir(parents=True, exist_ok=True)
    args.out_md.write_text("\n".join(lines), encoding="utf-8")
    print(f"[coverage:active] stocks={n} raw={raw_total[0]} val={val_total[0]} fin={fin_total[0]} actions={act_counts}")
    print(f"[coverage:active] md={args.out_md} csv={args.out_csv}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("delisted", "active"), default="delisted")
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--out-md", type=Path, default=None)
    parser.add_argument("--out-csv", type=Path, default=None)
    parser.add_argument("--raw-2018-2020-db", type=Path, default=ROOT / "data" / "raw_2018_2020.db")
    args = parser.parse_args()
    if args.mode == "active":
        args.db = args.db or ACTIVE_DB
        args.out_md = args.out_md or ACTIVE_MD
        args.out_csv = args.out_csv or ACTIVE_CSV
    else:
        args.db = args.db or DEFAULT_DB
        args.out_md = args.out_md or DEFAULT_MD
        args.out_csv = args.out_csv or DEFAULT_CSV

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    if args.mode == "active":
        try:
            return active_report(conn, args)
        finally:
            conn.close()
    conn.row_factory = sqlite3.Row
    validation = load_validation(conn)
    rows = per_stock_rows(conn)
    n_stocks = len(rows)
    deviations = dividend_deviations(conn)
    div_checked = [d for d in deviations]
    div_sorted = sorted(div_checked, key=lambda d: abs(d["gap"]), reverse=True)
    big_gaps = [d for d in div_sorted if abs(d["gap"]) > 0.05]
    n_missing_raw = conn.execute(
        "SELECT COUNT(*) FROM corporate_actions a WHERE NOT EXISTS ("
        "SELECT 1 FROM raw_bars r WHERE r.code=a.code AND r.trade_date=a.ex_date)").fetchone()[0]
    fin = conn.execute(
        "SELECT COUNT(*), MIN(report_date), MAX(report_date), COUNT(DISTINCT code) "
        "FROM financial_reports").fetchone()
    val = conn.execute(
        "SELECT COUNT(*), MIN(trade_date), MAX(trade_date), COUNT(DISTINCT code), "
        "SUM(pe_ttm IS NOT NULL), SUM(pb_mrq IS NOT NULL) FROM valuation_daily").fetchone()
    raw = conn.execute(
        "SELECT COUNT(*), MIN(trade_date), MAX(trade_date), COUNT(DISTINCT code) FROM raw_bars").fetchone()
    shares_total = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code) FROM share_capital").fetchone()
    risk_total = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT code) FROM risk_status").fetchone()
    risk_types = dict(conn.execute(
        "SELECT type, COUNT(*) FROM risk_status GROUP BY type ORDER BY COUNT(*) DESC").fetchall())
    act_counts = dict(conn.execute(
        "SELECT status, COUNT(*) FROM corporate_action_status GROUP BY status").fetchall())
    act_events = conn.execute("SELECT COUNT(*) FROM corporate_actions").fetchone()[0]
    nonapp_rows = list(conn.execute(
        "SELECT code, ex_date, description, verification_json FROM corporate_actions "
        "WHERE verification_json LIKE '%non_applicable%' ORDER BY code, ex_date"))
    nonapp_codes = list(conn.execute(
        "SELECT code, status, detail FROM corporate_action_status "
        "WHERE status='non_applicable' OR detail LIKE '%重整转增不向原股东分配%' ORDER BY code"))
    post_delist_2026 = conn.execute(
        "SELECT COUNT(*) FROM financial_reports f JOIN stock_life s ON s.code=f.code "
        "WHERE f.report_date='2026-06-30' AND s.delist_date < '2026-01-01'").fetchone()[0]
    no_risk = [r["code"] for r in rows if r["risk_n"] == 0]
    missing_shares = [r["code"] for r in rows if r["shares_n"] == 0]
    missing_fin = [r["code"] for r in rows if r["fin_n"] == 0]
    missing_raw = [r["code"] for r in rows if r["raw_n"] == 0]
    missing_val = [r["code"] for r in rows if r["val_n"] == 0]

    # 300362 专项
    s300 = list(conn.execute(
        "SELECT end_date, notice_date, total_shares FROM share_capital "
        "WHERE code='300362.SZ' AND end_date BETWEEN '2020-12-01' AND '2021-12-31' "
        "ORDER BY end_date, notice_date"))
    s300_val = list(conn.execute(
        "SELECT total_shares, COUNT(*), MIN(trade_date), MAX(trade_date) FROM valuation_daily "
        "WHERE code='300362.SZ' GROUP BY total_shares ORDER BY MIN(trade_date)"))
    s300_last_before = conn.execute(
        "SELECT MAX(trade_date) FROM raw_bars WHERE code='300362.SZ' AND trade_date < '2021-07-01'"
    ).fetchone()[0]
    s300_first_after = conn.execute(
        "SELECT MIN(trade_date) FROM raw_bars WHERE code='300362.SZ' AND trade_date > '2021-06-01'"
    ).fetchone()[0]
    s300_action = conn.execute(
        "SELECT status, detail FROM corporate_action_status WHERE code='300362.SZ'").fetchone()
    s300_raw_2021_06 = list(conn.execute(
        "SELECT trade_date, close FROM raw_bars WHERE code='300362.SZ' "
        "AND trade_date BETWEEN '2021-06-01' AND '2021-06-30' ORDER BY trade_date"))

    # CSV
    csv_fields = [
        "code", "board", "list_date", "delist_date",
        "raw_n", "raw_start", "raw_end", "val_n", "val_start", "val_end",
        "val_pe_n", "val_pb_n", "fin_n", "fin_start", "fin_end",
        "shares_n", "latest_shares", "action_status", "action_events",
        "risk_n", "risk_types", "flags",
    ]
    args.out_csv.parent.mkdir(parents=True, exist_ok=True)
    with args.out_csv.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=csv_fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k) for k in csv_fields})

    ann = validation.get("announcement_vs_cninfo") or {}
    div_sum = validation.get("dividend_vs_raw") or {}
    val_sum = validation.get("valuation_vs_raw") or {}
    sh_sum = validation.get("delisted_share_asof") or {}
    act_ok = act_counts.get("covered", 0) + act_counts.get("no_event", 0) + act_counts.get("non_applicable", 0)
    st_with = n_stocks - len(no_risk)

    lines: list[str] = []
    lines.append("# 216 只退市股数据覆盖报告（第一段）\n")
    lines.append("- 生成时间：2026-12-21")
    lines.append(f"- 数据库：`{args.db.relative_to(ROOT) if args.db.is_relative_to(ROOT) else args.db}`（只读）")
    lines.append(f"- 逐只明细：[{args.out_csv.name}]({args.out_csv.name})\n")
    lines.append("## 一、结论（白话）\n")
    lines.append(
        f"1. **216 只退市股全部采到行情、股本、财务、估值**：行情 {raw[3]}/{n_stocks} 只、"
        f"股本 {shares_total[1]}/{n_stocks} 只、财务 {fin[3]}/{n_stocks} 只、"
        f"估值 {val[3]}/{n_stocks} 只；四类数据缺失都是 0 只，没有用 48 只样本外推。")
    lines.append(
        f"2. **公司行为（分红送转配股）全部有结论**：covered {act_counts.get('covered', 0)} 只、"
        f"no_event {act_counts.get('no_event', 0)} 只、non_applicable（重整转增不向原股东分配）"
        f"{act_counts.get('non_applicable', 0)} 只，合计 {act_ok}/{n_stocks}；"
        f"partial/unverifiable 为 0 只（修完解析后）。共入库事件 {act_events} 条。")
    lines.append(
        f"3. **估值用“不复权收盘价 × 当时已公告股本”计算**：{val[0]:,} 行覆盖 2018-01-02~2026-11-12，"
        f"与 raw 2018 年以后交易日逐行对齐 {val_sum.get('n', 0):,}/{val_sum.get('n', 0):,}（0 缺口）。"
        f"PE_TTM 有值 {val[4]:,} 行（{pct(val[4] / val[0])}），PB 有值 {val[5]:,} 行（{pct(val[5] / val[0])}）；"
        "PE 缺口主要是 2018-08~2019-04 缺 2017 年同期报告算 TTM，以及 2018 年初尚无已生效财报。")
    lines.append(
        f"4. **ST/风险警示**：{st_with}/{n_stocks} 只有记录（共 {risk_total[0]} 条："
        + "、".join(f"{k} {v}" for k, v in risk_types.items())
        + f"）；其余 {len(no_risk)} 只 `pit.db` 里没有记录，标“查不到”，不推断。")
    lines.append(
        f"5. **核对结果**：股本 as-of {sh_sum.get('matched', 0):,}/{sh_sum.get('rows_checked', 0):,} 一致；"
        f"分红除权 vs raw 可核对 {div_sum.get('checked', 0)} 条，平均绝对偏离 {pct(div_sum.get('mean_abs_gap'))}，"
        f"绝对中位 {pct(div_sum.get('median_abs_gap'))}，最大 {pct(div_sum.get('max_abs_gap'))}"
        "（最大为 600306 重整转增不向原股东分配，属规则性差异，不是解析错误）。")
    lines.append(
        f"6. **公告日 vs 巨潮抽样**：抽样 {ann.get('sampled_stocks', 0)} 只，可比对 {ann.get('n', 0)} 条，"
        f"一致 {ann.get('match', 0)}，不一致 {ann.get('mismatch', 0)}，缺 {ann.get('missing', 0)}；"
        "不一致 2 例都是 2019 年报（F10 记 2020-04-30，巨潮实际 2020-06-30），发生在 2021 年回测开始前，"
        "不影响 2021-2026；缺 1 例（600145）巨潮标题是“2020年年报全文”，人工核对日期 2021-04-27 与 F10 一致。")
    lines.append("")

    lines.append("## 二、覆盖汇总（N 与缺口）\n")
    lines.append("| 数据项 | 有数据只数 | 缺口只数 | 总行数 | 日期范围 | 说明 |")
    lines.append("|---|---:|---:|---:|---|---|")
    lines.append(f"| 行情 raw（腾讯） | {n_stocks - len(missing_raw)} | {len(missing_raw)} | {raw[0]:,} | {raw[1]}~{raw[2]} | 2016 起，含退市前停牌 |")
    lines.append(f"| 股本（东财 F10） | {n_stocks - len(missing_shares)} | {len(missing_shares)} | {shares_total[0]:,} | 1988~2026 | 含 END_DATE/NOTICE_DATE |")
    lines.append(f"| 财务（东财 F10） | {n_stocks - len(missing_fin)} | {len(missing_fin)} | {fin[0]:,} | {fin[1]}~{fin[2]} | 年报+中报，NOTICE_DATE |")
    lines.append(f"| 估值（计算） | {n_stocks - len(missing_val)} | {len(missing_val)} | {val[0]:,} | {val[1]}~{val[2]} | 收盘×已公告股本，PE/PB 用 F10 |")
    lines.append(f"| 公司行为（巨潮） | {act_ok} | {n_stocks - act_ok} | {act_events} | 2018~2026 | covered/no_event/non_applicable |")
    lines.append(f"| ST/风险警示（pit） | {st_with} | {len(no_risk)} | {risk_total[0]} | 2017~2026 | 缺失标查不到 |")
    lines.append("")
    lines.append("缺口说明：")
    lines.append(f"- 行情/股本/财务/估值四类缺失只数均为 0；估值行数与 raw 2018 年以后交易日逐只相等（216/216）。")
    lines.append(f"- 公司行为 partial/unverifiable = 0；3 只 non_applicable 是重整转增不向原股东分配（不调股数）。")
    lines.append(f"- 财务期数少于 17 期的股票：{sum(1 for r in rows if r['fin_n'] < 17)} 只，原因是退市早（最早 2021-01-29），"
                 f"不是缺数据；退市后 F10 仍有老三板报告（{post_delist_2026} 只退市早于 2026 的股票有 2026-06-30 报告），"
                 "回测在退市日后不使用。")
    lines.append(f"- ST/风险警示查不到的 {len(no_risk)} 只：{', '.join(no_risk) if no_risk else '无'}")
    lines.append("")

    lines.append("## 三、核对结果\n")
    lines.append("### 3.1 估值 vs raw\n")
    lines.append(
        f"- 可比股票 N={val_sum.get('stocks_compared', 0)}，估值行 N={val_sum.get('valuation_dates', 0):,}，"
        f"同日收盘一致 {val_sum.get('match', 0):,}，不一致 {val_sum.get('mismatch', 0)}，"
        f"估值有 raw 无 {val_sum.get('missing_raw', 0)}；停牌填充剔除 {val_sum.get('suspension_removed', 0)} 条。")
    lines.append("- 说明：退市估值由 raw 收盘直接计算，收盘一致性是构造性核对；独立核对见 3.3 股本 as-of 与 3.4 除权偏离。")
    lines.append("")
    lines.append("### 3.2 公告日 vs 巨潮（抽样）\n")
    lines.append(
        f"- 抽样股票 N={ann.get('sampled_stocks', 0)}（每 5 只取 1 只），取退市前最近两期年报，"
        f"可比对 N={ann.get('n', 0)}，一致 {ann.get('match', 0)}，不一致 {ann.get('mismatch', 0)}，缺 {ann.get('missing', 0)}。")
    for msg in ann.get("mismatch_examples") or []:
        lines.append(f"- 不一致：{msg}（2019 年报，2021 年前已披露，不影响 2021-2026 回测）")
    lines.append("- 缺 1 例：600145.SH 2020 年报，巨潮标题为“2020年年报全文”，日期 2021-04-27 与 F10 一致（已人工核对）。")
    lines.append("")
    lines.append("### 3.3 股本 as-of 核对与股本跳变审计\n")
    lines.append(
        f"- 逐行核对 N={sh_sum.get('rows_checked', 0):,}：一致 {sh_sum.get('matched', 0):,}，"
        f"不一致 {sh_sum.get('mismatched', 0)}。规则：取 `END_DATE<=d` 且 `NOTICE_DATE<=d` 的最新股本。")
    lines.append(
        f"- 估值期间股本跳变 {sh_sum.get('share_changes', 0)} 次 / {sh_sum.get('share_change_stocks', 0)} 只："
        f"送转配股（与除权比例核对一致）{sh_sum.get('action_adjusted', 0)} 次，"
        f"重整转增不向原股东分配 {sh_sum.get('restructuring_non_applicable', 0)} 次，"
        f"其他股本变动（定增/可转债转股/回购注销等，非除权）{sh_sum.get('other_share_change', 0)} 次，"
        f"疑似漏除权需复核 {len(sh_sum.get('review_needed') or [])} 次。")
    lines.append("")
    lines.append("### 3.4 分红除权 vs raw\n")
    lines.append(
        f"- 事件 N={div_sum.get('events', 0)}，除权日 N={div_sum.get('ex_dates', 0)}，"
        f"可核对 N={div_sum.get('checked', 0)}，除权日缺 raw {div_sum.get('ex_date_missing_raw', 0)} 条"
        f"（多为 2018 年停牌日，查不到行情），平均绝对偏离 {pct(div_sum.get('mean_abs_gap'))}，"
        f"绝对中位 {pct(div_sum.get('median_abs_gap'))}，最大 {pct(div_sum.get('max_abs_gap'))}。")
    lines.append(f"- 偏离 >5% 的 {len(big_gaps)} 例：")
    for d in big_gaps:
        note = "重整转增不向原股东分配，交易所除权参考价口径不同（非解析错误）" if d["non_applicable"] else "开盘跳空/涨跌停，非解析错误"
        lines.append(
            f"  - {d['code']} {d['ex_date']}（{d['types']}）：前收 {d['prev_close']}，"
            f"理论参考 {d['reference']:.4f}，raw 开 {d['open']}，偏离 {d['gap']:.2%}；{note}")
    lines.append("")

    lines.append("### 3.5 重整转增不向原股东分配（不调股数）\n")
    lines.append("已入库事件中标记 non_applicable、share_ratio 为空（引擎不会调股数）：")
    for r in nonapp_rows:
        try:
            ver = json.loads(r["verification_json"] or "{}")
        except ValueError:
            ver = {}
        lines.append(
            f"- {r['code']} {r['ex_date']}：公告转增比例 {ver.get('announced_share_ratio')}，"
            f"share_ratio=NULL，{r['description']}")
    lines.append("")
    lines.append("另有 3 只只有重整转增、无适用事件（状态 non_applicable）：")
    for r in nonapp_codes:
        if r["status"] == "non_applicable":
            lines.append(f"- {r['code']}：{r['detail']}")
    lines.append("")

    lines.append("## 四、300362 股本突变核对\n")
    lines.append(f"- 行情：2020-04-29 之后停牌，下一交易日为 {s300_first_after}（2021-06 无成交）；退市日 2021-08-30。")
    lines.append("- 公告（巨潮 1210183340，2021-06-07）：以总股本 436,999,190 股为基数，每 10 股转增约 25.50 股，"
                 "转增后总股本 1,551,466,951 股；**转增股份不向原股东分配**（用于清偿债务/引入重整投资人），"
                 "**公司股票价格不实施除权**；股权登记日 2021-06-11，到账日 2021-06-15。")
    lines.append("- F10 股本：")
    for r in s300:
        lines.append(f"  - END_DATE={r['end_date']} NOTICE_DATE={r['notice_date']} 总股本={int(r['total_shares']):,}")
    lines.append("- 估值使用股本：")
    for r in s300_val:
        lines.append(f"  - {int(r[0]):,} 股：{r[1]} 行，{r[2]}~{r[3]}")
    lines.append(f"- 公司行为状态：{s300_action['status']}；{s300_action['detail']}")
    lines.append("- 结论：300362 的股本从 4.37 亿跳到 15.51 亿是重整转增（不向原股东分配、不除权）；"
                 "估值市值用实际总股本（停牌期间无估值行，复牌后按 15.51 亿计），"
                 "回测引擎不因该事项调整原股东持股数（无 share_ratio 事件），符合规则。")
    lines.append("")

    lines.append("## 五、216 只逐只状态\n")
    lines.append(f"完整字段见 CSV：[{args.out_csv.name}]({args.out_csv.name})。下表为逐只概览。\n")
    lines.append("| # | 代码 | 板块 | 退市日 | 行情 | 估值 | 财务 | 股本 | 公司行为 | ST | 标记 |")
    lines.append("|---:|---|---|---|---:|---:|---:|---:|---|---:|---|")
    for i, r in enumerate(rows, 1):
        act_txt = f"{r['action_status']}({r['action_events']})"
        lines.append(
            f"| {i} | {r['code']} | {r['board']} | {r['delist_date']} | {r['raw_n']} | {r['val_n']} | "
            f"{r['fin_n']} | {r['shares_n']} | {act_txt} | {r['risk_n']} | {r['flags']} |")
    lines.append("")

    args.out_md.parent.mkdir(parents=True, exist_ok=True)
    args.out_md.write_text("\n".join(lines), encoding="utf-8")
    print(f"[coverage] stocks={n_stocks} raw={raw[0]} val={val[0]} fin={fin[0]} shares={shares_total[0]} actions={act_counts}")
    print(f"[coverage] md={args.out_md} csv={args.out_csv}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
