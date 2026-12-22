"""核验价投 v2（冻结版）开跑前的数据前提；只读，不改库、不跑回测。

输出：docs/v2_data/prereq_audit_v1.json（同时打印摘要）。
若任一项缺失，结论为“证据不足，不能判”，按规则卡停机。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VALUE_DB = ROOT / "data" / "value_market.db"
V2_INPUTS_DB = ROOT / "data" / "v2_inputs.db"
INDICES_DIR = ROOT / "docs" / "v2_data"
OUT = ROOT / "docs" / "v2_data" / "prereq_audit_v1.json"

DELISTED_FIN_FIELDS = (
    "parent_net_profit", "total_parent_equity", "netcash_operate",
    "total_assets", "total_liabilities",
)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def audit_indices() -> dict:
    out = {}
    for code in ("H00300", "H00922"):
        path = INDICES_DIR / f"{code}_2021_2026.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        rows = doc["rows"]
        first, last = rows[0], rows[-1]
        total_ret = last["close"] / first["close"] - 1.0
        out[code] = {
            "path": str(path),
            "sha256": _sha256(path),
            "index_name": doc.get("index_name"),
            "source": doc.get("source"),
            "fetched_on": doc.get("fetched_on"),
            "window": [first["trade_date"], last["trade_date"]],
            "rows": len(rows),
            "first_close": first["close"],
            "last_close": last["close"],
            "total_return": round(total_ret, 6),
            "total_return_pct": round(total_ret * 100, 2),
            "status": "ok" if len(rows) == 1445 else "incomplete",
        }
    return out


def audit_industry() -> dict:
    conn = sqlite3.connect(f"file:{V2_INPUTS_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    total = conn.execute("SELECT COUNT(*) FROM stock_industry_current").fetchone()[0]
    status_counts = dict(conn.execute(
        "SELECT status, COUNT(*) FROM stock_industry_current GROUP BY status").fetchall())
    nonnull = conn.execute(
        "SELECT COUNT(*) FROM stock_industry_current "
        "WHERE industry_l1 IS NOT NULL AND TRIM(industry_l1)!=''").fetchone()[0]
    missing = [r[0] for r in conn.execute(
        "SELECT code FROM stock_industry_current "
        "WHERE status!='ok' OR industry_l1 IS NULL ORDER BY code")]
    finance = conn.execute(
        "SELECT COUNT(*) FROM stock_industry_current WHERE industry_l1='金融'").fetchone()[0]
    l1 = [list(r) for r in conn.execute(
        "SELECT industry_l1, COUNT(*) FROM stock_industry_current "
        "GROUP BY industry_l1 ORDER BY COUNT(*) DESC")]
    source = conn.execute(
        "SELECT source FROM stock_industry_current LIMIT 1").fetchone()[0]
    conn.close()
    return {
        "total": total,
        "status_counts": status_counts,
        "industry_l1_nonnull": nonnull,
        "coverage_pct": round(nonnull / total * 100, 2) if total else None,
        "missing_codes": missing,
        "financial_l1_count": finance,
        "industry_l1_distribution": l1,
        "source": source,
        "is_pit": False,
        "status": "ok" if nonnull == total else "incomplete",
    }


def audit_delisted() -> dict:
    conn = sqlite3.connect(f"file:{VALUE_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    codes = [r[0] for r in conn.execute(
        "SELECT code FROM stocks WHERE status='delisted' ORDER BY code")]
    ph = ",".join("?" * len(codes))
    meta = {r["code"]: dict(r) for r in conn.execute(
        f"SELECT code,list_date,delist_date,board FROM stocks WHERE code IN ({ph})", codes)}
    raw = {r[0]: r[1:] for r in conn.execute(
        f"SELECT code,COUNT(*),MIN(trade_date),MAX(trade_date) FROM raw_bars "
        f"WHERE code IN ({ph}) GROUP BY code", codes)}
    val = {r[0]: r[1:] for r in conn.execute(
        f"SELECT code,COUNT(*),MIN(trade_date),MAX(trade_date) FROM valuation_daily "
        f"WHERE code IN ({ph}) GROUP BY code", codes)}
    fin_codes = {r[0] for r in conn.execute(
        f"SELECT DISTINCT code FROM financial_reports WHERE code IN ({ph})", codes)}
    action_status = dict(conn.execute(
        f"SELECT status, COUNT(*) FROM corporate_action_status WHERE code IN ({ph}) "
        f"GROUP BY status", codes).fetchall())
    action_rows = conn.execute(
        f"SELECT COUNT(*), SUM(CASE WHEN announcement_date IS NULL OR TRIM(announcement_date)='' "
        f"THEN 1 ELSE 0 END), SUM(CASE WHEN ex_date IS NULL OR TRIM(ex_date)='' THEN 1 ELSE 0 END) "
        f"FROM corporate_actions WHERE code IN ({ph})", codes).fetchone()
    st_codes = {r[0] for r in conn.execute(
        f"SELECT DISTINCT code FROM risk_status WHERE code IN ({ph})", codes)}
    st_types = dict(conn.execute(
        "SELECT type, COUNT(*) FROM risk_status GROUP BY type").fetchall())
    # 退市整理期字段（现有库只有 ST/*ST 类型）
    delist_period_rows = conn.execute(
        "SELECT COUNT(*) FROM risk_status WHERE type LIKE '%退市整理%'").fetchone()[0]
    no_st = [c for c in codes if c not in st_codes]
    # 财务缺失
    missing_fin = []
    for code in codes:
        rows = list(conn.execute(
            f"SELECT report_date,report_type,notice_date,effective_date,"
            f"{','.join(DELISTED_FIN_FIELDS)} FROM financial_reports "
            f"WHERE code=? ORDER BY report_date", (code,)))
        missing_fields = []
        missing_notice = []
        for r in rows:
            for f in DELISTED_FIN_FIELDS:
                if r[f] is None:
                    missing_fields.append({"report_date": r["report_date"], "field": f})
            if not r["notice_date"] or not r["effective_date"]:
                missing_notice.append(r["report_date"])
        if missing_fields or missing_notice:
            missing_fin.append({
                "code": code, "missing_fields": missing_fields[:8],
                "missing_notice_dates": missing_notice,
                "rows": len(rows),
            })
    conn.close()
    return {
        "delisted_count": len(codes),
        "list_delist_dates_complete": all(m.get("list_date") and m.get("delist_date")
                                          for m in meta.values()),
        "raw_covered": len(raw), "valuation_covered": len(val),
        "financial_covered": len(fin_codes),
        "financial_missing_required": missing_fin,
        "financial_missing_stocks_count": len(missing_fin),
        "action_status_counts": action_status,
        "action_rows": action_rows[0],
        "action_missing_announcement_date": action_rows[1],
        "action_missing_ex_date": action_rows[2],
        "st_covered_stocks": len(st_codes),
        "st_missing_stocks_count": len(no_st),
        "st_missing_stocks": no_st,
        "risk_status_types": st_types,
        "delisting_period_rows_in_db": delist_period_rows,
        "delisting_period_data": "查不到（现有库 risk_status 仅有 ST/*ST，无退市整理期起止日字段）",
        "status": "incomplete" if (no_st or delist_period_rows == 0 or missing_fin) else "ok",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    indices = audit_indices()
    industry = audit_industry()
    delisted = audit_delisted()
    # 财务行数单独统计，避免上面结构复杂
    conn = sqlite3.connect(f"file:{VALUE_DB}?mode=ro", uri=True)
    delisted["financial_rows"] = conn.execute(
        "SELECT COUNT(*) FROM financial_reports WHERE code IN "
        "(SELECT code FROM stocks WHERE status='delisted')").fetchone()[0]
    conn.close()

    prereqs = {
        "H00300_H00922_official": {
            "status": "ok" if all(v["status"] == "ok" for v in indices.values()) else "incomplete",
            "detail": indices,
            "note": "官方中证指数 perf 接口；H00300 实测总收益 -12.29%，H00922 +62.28%"
                    "（规则卡转引约 -11.41%/+61.77%，差异待陆核核对）",
        },
        "industry_current_coverage": industry,
        "delisted216_completeness": delisted,
        "transfer_fee_history": {
            "status": "ok_with_source_pending_luhe",
            "schedule": [
                {"start": "2015-08-01", "end": "2022-04-28", "rate_both_sides": 0.00002,
                 "rate_text": "成交金额 0.02‰ 双向",
                 "source": "上海证券交易所《沪、深证券交易所和中国证券登记结算公司负责人就降低A股交易结算收费标准答记者问》 http://www.sse.com.cn/aboutus/mediacenter/hotandd/c/c_20150912_3988866.shtml"},
                {"start": "2022-04-29", "end": "2026-12-18", "rate_both_sides": 0.00001,
                 "rate_text": "成交金额 0.01‰ 双向",
                 "source": "中国结算《关于降低股票交易过户费收费标准的通知》（2022-04-28），新华社报道 http://www.news.cn/fortune/2022-04/28/c_1128605983.htm；上交所收费说明 https://one.sse.com.cn/onething/gptz/"},
            ],
            "note": "2021-01-04~2022-04-28 适用 0.02‰；2022-04-29 起 0.01‰；需陆核按交易所历史公告独立复核",
        },
    }
    blockers = []
    if prereqs["H00300_H00922_official"]["status"] != "ok":
        blockers.append("H00300/H00922 官方数据不完整")
    if industry["status"] != "ok":
        blockers.append("行业当前分类覆盖不全")
    if delisted["st_missing_stocks_count"] > 0:
        blockers.append(f"216 只退市股中 {delisted['st_missing_stocks_count']} 只无 ST/*ST 历史记录")
    if delisted["delisting_period_rows_in_db"] == 0:
        blockers.append("216 只退市股无退市整理期起止日（现有库无该字段，R2-55 无法执行）")
    if delisted["financial_missing_stocks_count"] > 0:
        blockers.append(f"216 只退市股中 {delisted['financial_missing_stocks_count']} 只财务字段有缺")
    result = {
        "rule_card": "rules/value_investing_v2.md",
        "rule_card_sha256": _sha256(ROOT / "rules" / "value_investing_v2.md"),
        "falsification_sha256": _sha256(ROOT / "rules" / "value_investing_v2_falsification_onepager.md"),
        "prerequisites": prereqs,
        "blockers": blockers,
        "conclusion": "证据不足，不能判：按规则卡停机，未开跑 v2 回测" if blockers else "前置数据齐备，可进入实现与回测",
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"blockers": blockers, "conclusion": result["conclusion"]}, ensure_ascii=False, indent=2))
    print(f"out={args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
