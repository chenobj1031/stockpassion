"""核验价投 v2（冻结版）开跑前的数据前提（v2：按陆核 2026-12-22 复核意见补齐后）。

只读，不改库、不跑回测。输出：
* docs/v2_data/prereq_audit_v2.json
* docs/v2_data/delisted_data_policies_v1.json

剩余“查不到”项单列并说明对 R2-11/R2-53/R2-55 的影响；最终开跑前需陆核复核通过。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from paper_trading import config as PC  # noqa: E402
VALUE_DB = PC.VALUE_MARKET_DB_PATH
V2_INPUTS_DB = PC.V2_INPUTS_DB_PATH
INDICES_DIR = ROOT / "docs" / "v2_data"
OUT = ROOT / "docs" / "v2_data" / "prereq_audit_v2.json"
POLICY_OUT = ROOT / "docs" / "v2_data" / "delisted_data_policies_v1.json"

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


def _ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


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
    v2 = _ro(V2_INPUTS_DB)
    total = v2.execute("SELECT COUNT(*) FROM stock_industry_current").fetchone()[0]
    status_counts = dict(v2.execute(
        "SELECT status, COUNT(*) FROM stock_industry_current GROUP BY status").fetchall())
    nonnull = v2.execute(
        "SELECT COUNT(*) FROM stock_industry_current "
        "WHERE industry_l1 IS NOT NULL AND TRIM(industry_l1)!=''").fetchone()[0]
    missing = [r[0] for r in v2.execute(
        "SELECT code FROM stock_industry_current "
        "WHERE status!='ok' OR industry_l1 IS NULL ORDER BY code")]
    finance = v2.execute(
        "SELECT COUNT(*) FROM stock_industry_current WHERE industry_l1='金融'").fetchone()[0]
    l1 = [list(r) for r in v2.execute(
        "SELECT industry_l1, COUNT(*) FROM stock_industry_current "
        "GROUP BY industry_l1 ORDER BY COUNT(*) DESC")]
    source = v2.execute(
        "SELECT source FROM stock_industry_current LIMIT 1").fetchone()[0]
    v2.close()

    db = _ro(VALUE_DB)
    stocks = {
        "total": db.execute("SELECT COUNT(*) FROM stocks").fetchone()[0],
        "industry_nonnull": db.execute(
            "SELECT COUNT(*) FROM stocks WHERE industry IS NOT NULL AND TRIM(industry)!=''"
        ).fetchone()[0],
        "industry_l1_distinct": db.execute(
            "SELECT COUNT(DISTINCT industry) FROM stocks "
            "WHERE industry IS NOT NULL AND TRIM(industry)!=''").fetchone()[0],
        "is_financial_total": db.execute(
            "SELECT COUNT(*) FROM stocks WHERE is_financial=1").fetchone()[0],
        "is_financial_listed": db.execute(
            "SELECT COUNT(*) FROM stocks WHERE is_financial=1 AND status='listed'").fetchone()[0],
        "is_financial_delisted": db.execute(
            "SELECT COUNT(*) FROM stocks WHERE is_financial=1 AND status='delisted'").fetchone()[0],
        "is_financial_nonempty": db.execute(
            "SELECT COUNT(*) FROM stocks WHERE is_financial IS NOT NULL").fetchone()[0],
    }
    # 与 v2_inputs 逐只核对（不依赖附加表）
    db_stocks = {r[0]: (r[1], r[2]) for r in db.execute(
        "SELECT code, industry, is_financial FROM stocks")}
    db.close()
    v2 = _ro(V2_INPUTS_DB)
    mismatch = 0
    for code, l1_val in v2.execute("SELECT code, industry_l1 FROM stock_industry_current"):
        got = db_stocks.get(code)
        want = (l1_val, 1 if l1_val == "金融" else 0)
        if got != want:
            mismatch += 1
    v2.close()

    ok = (
        nonnull == total == 5438
        and len(missing) == 0
        and len(l1) == 27
        and finance == 123
        and stocks["industry_nonnull"] == 5438
        and stocks["industry_l1_distinct"] == 27
        and stocks["is_financial_total"] == 123
        and stocks["is_financial_listed"] == 114
        and stocks["is_financial_delisted"] == 9
        and mismatch == 0
    )
    return {
        "total": total,
        "status_counts": status_counts,
        "industry_l1_nonnull": nonnull,
        "coverage_pct": round(nonnull / total * 100, 2) if total else None,
        "missing_codes": missing,
        "industry_l1_distinct_count": len(l1),
        "industry_l1_distribution": l1,
        "financial_l1_count": finance,
        "stocks_table": stocks,
        "mismatch_with_v2_inputs": mismatch,
        "source": source,
        "is_pit": False,
        "status": "ok" if ok else "incomplete",
    }


def audit_delisted_policies() -> dict:
    db = _ro(VALUE_DB)
    codes = [r[0] for r in db.execute(
        "SELECT code FROM stocks WHERE status='delisted' ORDER BY code")]
    ph = ",".join("?" * len(codes))

    # 1) 退市后报告：notice_date > delist_date 的 816 条 + notice_date 为空的 2 条 = 818 条
    post_delist_rows = db.execute(
        "SELECT f.code, s.delist_date, f.report_date, f.report_type, f.notice_date, f.effective_date "
        "FROM financial_reports f JOIN stocks s ON s.code=f.code "
        "WHERE s.status='delisted' AND (f.notice_date > s.delist_date OR f.notice_date IS NULL) "
        "ORDER BY f.code, f.report_date"
    ).fetchall()
    post_counts = {
        "notice_date_gt_delist": db.execute(
            "SELECT COUNT(*) FROM financial_reports f JOIN stocks s ON s.code=f.code "
            "WHERE s.status='delisted' AND f.notice_date > s.delist_date").fetchone()[0],
        "notice_date_null": db.execute(
            "SELECT COUNT(*) FROM financial_reports f JOIN stocks s ON s.code=f.code "
            "WHERE s.status='delisted' AND f.notice_date IS NULL").fetchone()[0],
        "total_truncated": len(post_delist_rows),
        "report_date_gt_delist": db.execute(
            "SELECT COUNT(*) FROM financial_reports f JOIN stocks s ON s.code=f.code "
            "WHERE s.status='delisted' AND f.report_date > s.delist_date").fetchone()[0],
        "effective_date_gt_delist": db.execute(
            "SELECT COUNT(*) FROM financial_reports f JOIN stocks s ON s.code=f.code "
            "WHERE s.status='delisted' AND f.effective_date > s.delist_date").fetchone()[0],
        "report_le_delist_but_notice_gt_delist": db.execute(
            "SELECT COUNT(*) FROM financial_reports f JOIN stocks s ON s.code=f.code "
            "WHERE s.status='delisted' AND f.report_date <= s.delist_date "
            "AND f.notice_date > s.delist_date").fetchone()[0],
    }

    # 2) 重整计划资本公积金转增股本（不调股数）：5 条
    restructure_rows = db.execute(
        "SELECT f.code, s.delist_date, f.ex_date, f.action_type, f.share_ratio, "
        "f.description, f.announcement_date, f.announcement_id, f.source "
        "FROM corporate_actions f JOIN stocks s ON s.code=f.code "
        "WHERE s.status='delisted' AND f.action_type='transfer_share' "
        "AND f.description LIKE '%重整计划%' ORDER BY f.code, f.ex_date"
    ).fetchall()

    # 3) 中报缺资产负债表字段（report_date <= delist_date）：4 条
    interim_missing_rows = db.execute(
        "SELECT f.code, s.delist_date, f.report_date, f.report_type, f.notice_date, f.effective_date, "
        "f.total_assets, f.total_liabilities, f.total_parent_equity, f.parent_net_profit, f.netcash_operate "
        "FROM financial_reports f JOIN stocks s ON s.code=f.code "
        "WHERE s.status='delisted' AND f.report_date <= s.delist_date AND f.report_type='中报' "
        "AND (f.total_assets IS NULL OR f.total_liabilities IS NULL OR f.total_parent_equity IS NULL) "
        "ORDER BY f.code, f.report_date"
    ).fetchall()

    # 4) 不足 3 份年报（notice_date <= delist_date）：7 只
    annual_counts = db.execute(
        "SELECT f.code, COUNT(*) AS n FROM financial_reports f JOIN stocks s ON s.code=f.code "
        "WHERE s.status='delisted' AND f.report_type='年报' AND f.notice_date <= s.delist_date "
        "GROUP BY f.code"
    ).fetchall()
    annual_map = {r["code"]: r["n"] for r in annual_counts}
    lt3 = [{"code": c, "annual_reports_n": annual_map.get(c, 0)} for c in codes
           if annual_map.get(c, 0) < 3]
    annual_detail = {}
    for item in lt3:
        years = [r[0] for r in db.execute(
            "SELECT report_date FROM financial_reports WHERE code=? AND report_type='年报' "
            "AND notice_date <= (SELECT delist_date FROM stocks WHERE code=?) "
            "ORDER BY report_date", (item["code"], item["code"]))]
        annual_detail[item["code"]] = years
    for item in lt3:
        item["report_dates"] = annual_detail[item["code"]]

    # 5) 原始财务缺失字段（未截断）：15 条 / 12 只
    missing_rows = db.execute(
        "SELECT f.code, s.delist_date, f.report_date, f.report_type, f.notice_date, f.effective_date, "
        "f.parent_net_profit, f.total_parent_equity, f.netcash_operate, f.total_assets, f.total_liabilities "
        "FROM financial_reports f JOIN stocks s ON s.code=f.code "
        "WHERE s.status='delisted' AND (f.parent_net_profit IS NULL OR f.total_parent_equity IS NULL "
        "OR f.netcash_operate IS NULL OR f.total_assets IS NULL OR f.total_liabilities IS NULL "
        "OR f.notice_date IS NULL OR f.effective_date IS NULL) "
        "ORDER BY f.code, f.report_date"
    ).fetchall()

    db.close()
    return {
        "delisted_count": len(codes),
        "post_delist_reports": {
            "policy": "按 delist_date 截断：仅使用 notice_date 非空且 <= delist_date 的报告；"
                      "notice_date > delist_date 的 816 条 + notice_date 为空的 2 条"
                      "（600485.SH 2022-06-30、2023-06-30）= 818 条不参与选股/财务口径",
            "counts": post_counts,
            "codes_affected": len({r["code"] for r in post_delist_rows}),
            "rows": [dict(r) for r in post_delist_rows],
        },
        "restructuring_transfer_share": {
            "policy": "5 条重整计划资本公积金转增股本按“不调股数”处理（转增股份用于清偿债务/投资人，"
                      "不按普通送转调整原股东股数）",
            "count": len(restructure_rows),
            "rows": [dict(r) for r in restructure_rows],
        },
        "interim_missing_balance_sheet": {
            "policy": "4 条中报缺资产负债表字段按缺字段处理，不补、不估算；"
                      "仅当该期为 T-1 最新一期已生效报告时不满足硬门槛，"
                      "后续有完整报告生效后按新报告判断，不永久拉黑 4 只股票（R2-17/R2-33）",
            "count": len(interim_missing_rows),
            "codes": sorted({r["code"] for r in interim_missing_rows}),
            "rows": [dict(r) for r in interim_missing_rows],
        },
        "annual_reports_lt3": {
            "policy": "按 notice_date <= delist_date 截断后不足 3 份年报的 7 只，按资格不通过（R2-14/R2-17）",
            "count": len(lt3),
            "rows": lt3,
        },
        "financial_missing_raw": {
            "count_rows": len(missing_rows),
            "codes": sorted({r["code"] for r in missing_rows}),
            "rows": [dict(r) for r in missing_rows],
        },
    }


def audit_delisted_events() -> dict:
    v2 = _ro(V2_INPUTS_DB)
    cons = [dict(r) for r in v2.execute(
        "SELECT * FROM delist_consolidation ORDER BY code")]
    st = [dict(r) for r in v2.execute(
        "SELECT * FROM delisted_st_supplement ORDER BY code")]
    v2.close()

    cons_counts: dict[str, int] = {}
    for r in cons:
        cons_counts[r["status"]] = cons_counts.get(r["status"], 0) + 1
    st_counts: dict[str, int] = {}
    for r in st:
        st_counts[r["status"]] = st_counts.get(r["status"], 0) + 1

    entered = [r for r in cons if r["status"] == "entered"]
    entered_bad = [
        r["code"] for r in entered
        if not r["start_date"] or not r["end_date"]
        or (r["announcement_date"] and r["announcement_date"] > r["start_date"])
        or (r["end_date"] < r["start_date"])
        or (r["delist_date"] and r["end_date"] > r["delist_date"])
    ]
    no_cons = [r for r in cons if r["status"] == "no_announcement_found"]
    not_app = [r for r in cons if r["status"] == "not_applicable_confirmed"]
    no_st = [r for r in st if r["status"] == "no_announcement_found"]
    events_path = INDICES_DIR / "delisted_events_v1.json"
    pre_notes = []
    if events_path.exists():
        pre_notes = json.loads(events_path.read_text(encoding="utf-8")).get(
            "st_supplement", {}).get("pre_2021_merged_notes", [])

    return {
        "delist_consolidation": {
            "total": len(cons),
            "status_counts": cons_counts,
            "entered": len(entered),
            "entered_inconsistent_codes": entered_bad,
            "not_applicable_confirmed": len(not_app),
            "no_announcement_found_codes": [r["code"] for r in no_cons],
            "no_announcement_found_detail": [
                {"code": r["code"], "delist_date": r["delist_date"],
                 "termination_announcement_date": r["announcement_date"],
                 "termination_announcement_title": r["announcement_title"]}
                for r in no_cons
            ],
            "impact": (
                "R2-53/R2-55：120 只可执行“进入退市整理期公告日 T+1 → 首个可成交日收盘卖出”；"
                "87 只终止上市公告明确不进入退市整理期，不适用 R2-55；"
                "9 只查不到（巨潮无“进入退市整理期”公告且终止上市公告未明确不进入），"
                "无法判定是否触发整理期卖出，按 R2-17 缺陷数据保守处理并单列只数。"
            ),
            "status": "ok_with_residual_gaps" if not entered_bad else "inconsistent",
        },
        "st_supplement": {
            "missing_before": len(st),
            "status_counts": st_counts,
            "parsed_codes": [r["code"] for r in st if r["status"] == "parsed_intervals"],
            "no_announcement_found_codes": [r["code"] for r in no_st],
            "pre_2021_merged_notes": pre_notes,
            "impact": (
                "R2-11/R2-53：3 只（600145.SH、600321.SH、600705.SH）已从巨潮公告补齐 ST/*ST 区间"
                "（其中 600145.SH 在 2021-2026 为 *ST；600321.SH/600705.SH 区间在 2021 年前已结束）；"
                "600145.SH 2011-10-28 *ST→ST、600705.SH 2012-08-30 *ST→ST 采用 pre-2021 合并记法注明，"
                "不影响 2021-2026；其余 15 只巨潮全历史检索“风险警示/特别处理”无实施或撤销公告，"
                "标“查不到”；不能证明其从未 ST，按 R2-17 缺陷数据不买入处理并在报告列出影响只数；"
                "9+15 口径待使用者拍板。"
            ),
            "status": "ok_with_residual_gaps" if no_st else "ok",
        },
    }


def audit_transfer_fee() -> dict:
    return {
        "status": "ok_confirmed_by_luhe",
        "schedule": [
            {
                "start": "2021-01-01", "end": "2022-04-28",
                "rate_both_sides": 0.00002,
                "rate_text": "成交金额 0.002%（0.02‰）双向",
                "source": "上海证券交易所《沪、深证券交易所和中国证券登记结算公司负责人就降低A股交易结算收费标准答记者问》 http://www.sse.com.cn/aboutus/mediacenter/hotandd/c/c_20150912_3988866.shtml",
            },
            {
                "start": "2022-04-29", "end": "2026-12-18",
                "rate_both_sides": 0.00001,
                "rate_text": "成交金额 0.001%（0.01‰）双向",
                "source": "中国结算《关于降低股票交易过户费收费标准的通知》（2022-04-28）；新华社报道 http://www.news.cn/fortune/2022-04/28/c_1128605983.htm",
            },
        ],
        "other_costs_per_rule_card_R2_49": {
            "commission_both_sides": 0.00025,
            "commission_min_yuan": 5.0,
            "stamp_duty_sell": [
                {"start": "2021-01-01", "end": "2023-08-27", "rate": 0.001},
                {"start": "2023-08-28", "end": "2026-12-18", "rate": 0.0005},
            ],
            "slippage": {"buy_multiplier": 1.001, "sell_multiplier": 0.999},
        },
        "note": "陆核 2026-12-22 复核确认过户费两段；印花税/佣金按规则卡 R2-49。",
    }


DB_VERIFY_OUT = ROOT / "docs" / "v2_data" / "db_verification_v1.json"
RELEASE_BACKUP = ROOT / "data" / "backups" / "value_market_before_v2_data_fixes_20261222.db"


def _db_counts(path: Path) -> dict:
    conn = _ro(path)
    q = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
    counts = {
        "stocks_total": q("SELECT COUNT(*) FROM stocks"),
        "industry_nonnull": q(
            "SELECT COUNT(*) FROM stocks WHERE industry IS NOT NULL AND TRIM(industry)!=''"),
        "industry_l1_distinct": q(
            "SELECT COUNT(DISTINCT industry) FROM stocks "
            "WHERE industry IS NOT NULL AND TRIM(industry)!=''"),
        "is_financial_total": q("SELECT COUNT(*) FROM stocks WHERE is_financial=1"),
        "is_financial_listed": q(
            "SELECT COUNT(*) FROM stocks WHERE is_financial=1 AND status='listed'"),
        "is_financial_delisted": q(
            "SELECT COUNT(*) FROM stocks WHERE is_financial=1 AND status='delisted'"),
        "delisted_total": q("SELECT COUNT(*) FROM stocks WHERE status='delisted'"),
        "st_delisted_covered": q(
            "SELECT COUNT(DISTINCT r.code) FROM risk_status r JOIN stocks s ON s.code=r.code "
            "WHERE s.status='delisted'"),
        "risk_rows_delisted": q(
            "SELECT COUNT(*) FROM risk_status r JOIN stocks s ON s.code=r.code "
            "WHERE s.status='delisted'"),
        "risk_types_star": q("SELECT COUNT(*) FROM risk_status WHERE type='*ST'"),
        "risk_types_st": q("SELECT COUNT(*) FROM risk_status WHERE type='ST'"),
        "post_delist_notice_gt": q(
            "SELECT COUNT(*) FROM financial_reports f JOIN stocks s ON s.code=f.code "
            "WHERE s.status='delisted' AND f.notice_date > s.delist_date"),
        "post_delist_notice_null": q(
            "SELECT COUNT(*) FROM financial_reports f JOIN stocks s ON s.code=f.code "
            "WHERE s.status='delisted' AND f.notice_date IS NULL"),
        "post_delist_total": q(
            "SELECT COUNT(*) FROM financial_reports f JOIN stocks s ON s.code=f.code "
            "WHERE s.status='delisted' AND (f.notice_date > s.delist_date OR f.notice_date IS NULL)"),
        "restructuring_transfer_share": q(
            "SELECT COUNT(*) FROM corporate_actions f JOIN stocks s ON s.code=f.code "
            "WHERE s.status='delisted' AND f.action_type='transfer_share' "
            "AND f.description LIKE '%重整计划%'"),
        "interim_missing_bs": q(
            "SELECT COUNT(*) FROM financial_reports f JOIN stocks s ON s.code=f.code "
            "WHERE s.status='delisted' AND f.report_date <= s.delist_date "
            "AND f.report_type='中报' AND (f.total_assets IS NULL OR f.total_liabilities IS NULL "
            "OR f.total_parent_equity IS NULL)"),
        "annual_lt3": q(
            "SELECT COUNT(*) FROM (SELECT f.code FROM financial_reports f "
            "JOIN stocks s ON s.code=f.code WHERE s.status='delisted' AND f.report_type='年报' "
            "AND f.notice_date <= s.delist_date GROUP BY f.code HAVING COUNT(*) < 3)"),
    }
    conn.close()
    return counts


def audit_db_verification() -> dict:
    v2 = _ro(V2_INPUTS_DB)
    v2_counts = {
        "cons_entered": v2.execute(
            "SELECT COUNT(*) FROM delist_consolidation WHERE status='entered'").fetchone()[0],
        "cons_not_applicable_confirmed": v2.execute(
            "SELECT COUNT(*) FROM delist_consolidation "
            "WHERE status='not_applicable_confirmed'").fetchone()[0],
        "cons_no_announcement_found": v2.execute(
            "SELECT COUNT(*) FROM delist_consolidation "
            "WHERE status='no_announcement_found'").fetchone()[0],
        "st_parsed_intervals": v2.execute(
            "SELECT COUNT(*) FROM delisted_st_supplement "
            "WHERE status='parsed_intervals'").fetchone()[0],
        "st_no_announcement_found": v2.execute(
            "SELECT COUNT(*) FROM delisted_st_supplement "
            "WHERE status='no_announcement_found'").fetchone()[0],
    }
    v2.close()
    actual_counts = _db_counts(VALUE_DB)
    actual = {
        "path": str(VALUE_DB),
        "size_bytes": VALUE_DB.stat().st_size,
        "sha256": _sha256(VALUE_DB),
        "counts": actual_counts,
        "v2_inputs_counts": v2_counts,
    }
    release = None
    diffs = {}
    if RELEASE_BACKUP.exists():
        rel_counts = _db_counts(RELEASE_BACKUP)
        diffs = {
            k: {"actual": actual_counts[k], "release": rel_counts[k],
                "diff": actual_counts[k] - rel_counts[k]}
            for k in actual_counts
            if actual_counts[k] != rel_counts[k]
        }
        release = {
            "path": str(RELEASE_BACKUP),
            "size_bytes": RELEASE_BACKUP.stat().st_size,
            "sha256": _sha256(RELEASE_BACKUP),
            "note": "与 Release data-value-market-stale-fix-20261221.db.zst 解压后一致（写前备份）",
            "counts": rel_counts,
        }
    return {
        "actual_db": actual,
        "release_backup": release,
        "diff_actual_vs_release": diffs,
        "note": "JSON 由实际 data/value_market.db 与 data/v2_inputs.db 只读生成；"
                "与 Release 副本的差异仅来自本轮 v2 数据补齐（行业/is_financial、risk_status 补 5 条）",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--policy-out", type=Path, default=POLICY_OUT)
    parser.add_argument("--db-verify-out", type=Path, default=DB_VERIFY_OUT)
    args = parser.parse_args()
    indices = audit_indices()
    industry = audit_industry()
    policies = audit_delisted_policies()
    events = audit_delisted_events()
    fee = audit_transfer_fee()
    dbv = audit_db_verification()

    residual_gaps = []
    if events["delist_consolidation"]["no_announcement_found_codes"]:
        residual_gaps.append(
            f"退市整理期查不到 {len(events['delist_consolidation']['no_announcement_found_codes'])} 只："
            + ",".join(events["delist_consolidation"]["no_announcement_found_codes"]))
    if events["st_supplement"]["no_announcement_found_codes"]:
        residual_gaps.append(
            f"ST 历史查不到 {len(events['st_supplement']['no_announcement_found_codes'])} 只："
            + ",".join(events["st_supplement"]["no_announcement_found_codes"]))

    blockers = []
    if any(v["status"] != "ok" for v in indices.values()):
        blockers.append("H00300/H00922 官方数据不完整")
    if industry["status"] != "ok":
        blockers.append("行业当前分类或 stocks.industry/is_financial 回填不完整")
    if events["delist_consolidation"]["status"] == "inconsistent":
        blockers.append("退市整理期已解析记录存在日期不一致")
    if policies["post_delist_reports"]["counts"]["total_truncated"] != 818:
        blockers.append("退市后报告截断条数与陆核核实值 818 不一致")
    if policies["post_delist_reports"]["counts"]["notice_date_gt_delist"] != 816:
        blockers.append("退市后报告 notice_date > delist_date 条数与 816 不一致")
    if policies["post_delist_reports"]["counts"]["notice_date_null"] != 2:
        blockers.append("退市后报告 notice_date 为空条数与 2 不一致")
    if policies["restructuring_transfer_share"]["count"] != 5:
        blockers.append("重整转增条数与陆核核实值 5 不一致")
    if policies["interim_missing_balance_sheet"]["count"] != 4:
        blockers.append("中报缺资产负债表字段条数与陆核核实值 4 不一致")
    if policies["annual_reports_lt3"]["count"] != 7:
        blockers.append("不足 3 份年报只数与陆核核实值 7 不一致")

    result = {
        "rule_card": "rules/value_investing_v2.md",
        "rule_card_sha256": _sha256(ROOT / "rules" / "value_investing_v2.md"),
        "falsification_sha256": _sha256(
            ROOT / "rules" / "value_investing_v2_falsification_onepager.md"),
        "prerequisites": {
            "H00300_H00922_official": {
                "status": "ok" if all(v["status"] == "ok" for v in indices.values()) else "incomplete",
                "detail": indices,
                "note": "官方中证指数 perf 接口，冻结窗口 2021-01-04~2026-12-18："
                        "H00300 -12.29%、H00922 +62.28%（corrected 规则卡引用一致）",
            },
            "industry_current_coverage": industry,
            "delisted_events": events,
            "delisted_data_policies": {
                "post_delist_reports_count": policies["post_delist_reports"]["counts"]["total_truncated"],
                "post_delist_notice_gt_delist": policies["post_delist_reports"]["counts"]["notice_date_gt_delist"],
                "post_delist_notice_null": policies["post_delist_reports"]["counts"]["notice_date_null"],
                "restructuring_transfer_share_count": policies["restructuring_transfer_share"]["count"],
                "interim_missing_balance_sheet_count": policies["interim_missing_balance_sheet"]["count"],
                "annual_reports_lt3_count": policies["annual_reports_lt3"]["count"],
                "detail_file": str(POLICY_OUT),
            },
            "transfer_fee_history": fee,
        },
        "db_verification": dbv,
        "blockers": blockers,
        "residual_gaps": residual_gaps,
        "review_gate": "陆核“有条件通过”4 条修复已完成；9+15 口径待使用者拍板；复核通过且口径拍板后再跑最终全市场 v2 回测",
        "conclusion": (
            "4 条修复已完成，9+15 口径待使用者拍板；按指示不跑最终回测"
            if not blockers else "证据不足，不能判：存在硬缺口，停机"
        ),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.policy_out.parent.mkdir(parents=True, exist_ok=True)
    args.policy_out.write_text(
        json.dumps({
            "generated_on": "2026-12-22",
            "rule_card": "rules/value_investing_v2.md",
            "policies": policies,
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    args.db_verify_out.parent.mkdir(parents=True, exist_ok=True)
    args.db_verify_out.write_text(
        json.dumps({
            "generated_on": "2026-12-22",
            "rule_card_sha256": result["rule_card_sha256"],
            **dbv,
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "blockers": blockers,
        "residual_gaps": residual_gaps,
        "conclusion": result["conclusion"],
        "industry_status": industry["status"],
        "st_counts": events["st_supplement"]["status_counts"],
        "cons_counts": events["delist_consolidation"]["status_counts"],
        "policy_counts": result["prerequisites"]["delisted_data_policies"],
        "db_sha256": dbv["actual_db"]["sha256"],
        "release_backup_sha256": (dbv["release_backup"] or {}).get("sha256"),
        "db_diffs": {k: v["diff"] for k, v in dbv["diff_actual_vs_release"].items()},
    }, ensure_ascii=False, indent=2))
    print(f"out={args.out}")
    print(f"policy_out={args.policy_out}")
    print(f"db_verify_out={args.db_verify_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
