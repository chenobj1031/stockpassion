"""价投线 v1：50 只跨板块数据 PoC 主流程。

只做数据链路与规则可计算性验证：
* 名单：pilot/value_poc50.json（事前固定，不按数据好坏替换）；
* 临时库：data/value_poc.db（只做加法建表；data/stockpassion.db 只读检查，不写、不建）；
* 不做全市场、不做组合回测、不给收益结论；所有阈值标注“候选，未批准”。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion.value_poc import db, rules, sources  # noqa: E402

DEFAULT_LIST = ROOT / "pilot" / "value_poc50.json"
DEFAULT_DB = ROOT / "data" / "value_poc.db"
DEFAULT_CALENDAR = ROOT / "tests" / "fixtures" / "calendar_ths_1A0001_2023_2026.json"
PRODUCTION_DB = ROOT / "data" / "stockpassion.db"
PILOT_RISK_REF = ROOT / "pilot" / "risk_status_20261219.json"

AS_OF = "2026-12-18"
REPORT_DATES = ("2022-12-31", "2023-12-31", "2024-12-31", "2025-12-31")
VALUATION_START = "2021-12-18"
VALUATION_END = "2026-12-18"
RAW_START = "2021-12-18"
RAW_END = "2026-12-18"
RAW_YEARS = (2021, 2022, 2023, 2024, 2025, 2026)

SKIP_RISK_WORDS = ("申请撤销", "可能", "进展", "提示", "回复", "问询", "法律意见", "核查")
SKIP_RIGHTS_WORDS = ("H股", "持续督导", "法律意见", "募集资金", "核查意见", "问询")


def log(message: str = "") -> None:
    print(message, flush=True)


def load_calendar_days(path: Path) -> list[str]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    days = payload.get("days") or payload.get("dates")
    if not days:
        raise SystemExit(f"日历 fixture 缺少 days: {path}")
    return [str(d)[:10] for d in days]


def risk_title_candidate(title: str) -> bool:
    if "风险警示" not in title:
        return False
    if any(word in title for word in SKIP_RISK_WORDS):
        return False
    return "实施" in title or "撤销" in title


def rights_title_candidate(title: str) -> bool:
    if "配股" not in title:
        return False
    if any(word in title for word in SKIP_RIGHTS_WORDS):
        return False
    return any(key in title for key in (
        "A股配股发行公告", "配股股份变动及获配股票上市公告书", "A股配股发行结果公告", "配股发行公告"))


def delisting_title_candidate(title: str) -> bool:
    if "终止上市的公告" not in title:
        return False
    return not any(word in title for word in ("可能", "风险提示", "受理", "申请", "说明"))


def fetch_risk_entries(code: str, org_id: str | None, cache_dir: Path) -> tuple[list[dict[str, Any]], str]:
    if not org_id:
        return [], "查不到：CNINFO orgId 缺失"
    items = sources.cninfo_query(code, org_id, "风险警示")
    candidates = [item for item in items if risk_title_candidate(str(item.get("title") or ""))]
    entries: dict[str, dict[str, Any]] = {}
    failures: list[str] = []
    for item in candidates:
        url = item.get("url")
        if not url:
            failures.append(f"{item.get('announcement_id')}: 无 URL")
            continue
        try:
            text = sources.fetch_pdf_text(url, cache_dir=cache_dir, name=f"risk_{item['announcement_id']}")
            parsed = sources.parse_risk_announcement(str(item["title"]), text)
        except Exception as exc:
            failures.append(f"{item.get('announcement_id')}: {exc}")
            continue
        if parsed is None:
            continue
        entries[parsed["effective_date"]] = {
            "code": code,
            "effective_date": parsed["effective_date"],
            "is_st": parsed["is_st"],
            "label": None,
            "reason": f"{parsed['reason']}（公告日 {item.get('date')}）",
            "announcement_id": item.get("announcement_id"),
            "announcement_url": url,
            "source": sources.SOURCE_CNINFO,
        }
    ordered = [entries[key] for key in sorted(entries)]
    if failures:
        return ordered, f"部分公告解析失败: {'; '.join(failures[:3])}"
    if not candidates:
        return ordered, "已检索，无实施/撤销风险警示公告（按非ST记录）"
    return ordered, f"命中公告 {len(candidates)} 条，解析生效日 {len(ordered)} 条"


def fetch_rights_entries(code: str, org_id: str | None, cache_dir: Path) -> tuple[list[dict[str, Any]], str]:
    if not org_id:
        return [], "查不到：CNINFO orgId 缺失"
    items = sources.cninfo_query(code, org_id, "配股", date_from="2022-01-01")
    candidates = [item for item in items if rights_title_candidate(str(item.get("title") or ""))]
    found: dict[str, dict[str, Any]] = {}
    failures: list[str] = []
    for item in candidates[:4]:
        url = item.get("url")
        if not url:
            continue
        try:
            text = sources.fetch_pdf_text(url, cache_dir=cache_dir, name=f"rights_{item['announcement_id']}")
            action = sources.extract_rights_action(text, code, item)
        except Exception as exc:
            failures.append(f"{item.get('announcement_id')}: {exc}")
            continue
        if action and action.get("ex_date"):
            found[action["ex_date"]] = action
    ordered = [found[key] for key in sorted(found)]
    if failures:
        return ordered, f"配股公告解析失败: {'; '.join(failures[:2])}"
    if not candidates:
        return ordered, "已检索，无配股公告"
    return ordered, f"配股候选公告 {len(candidates)} 条，解析出配股事件 {len(ordered)} 条"


def fetch_delisting_info(code: str, org_id: str | None, cache_dir: Path) -> dict[str, Any]:
    if not org_id:
        return {"delisting_date": None, "delisting_reason": None, "delisting_source": None,
                "status": "查不到：CNINFO orgId 缺失"}
    items = sources.cninfo_query(code, org_id, "终止上市")
    candidates = [item for item in items if delisting_title_candidate(str(item.get("title") or ""))]
    failures: list[str] = []
    for item in candidates:
        url = item.get("url")
        if not url:
            continue
        try:
            text = sources.fetch_pdf_text(url, cache_dir=cache_dir, name=f"delist_{item['announcement_id']}")
            parsed = sources.parse_delisting_date(text)
        except Exception as exc:
            failures.append(str(exc))
            continue
        if parsed:
            return {
                "delisting_date": parsed,
                "delisting_reason": item.get("title"),
                "delisting_source": url,
                "status": "ok",
            }
    if failures:
        return {"delisting_date": None, "delisting_reason": None, "delisting_source": None,
                "status": f"查不到：公告解析失败 {'; '.join(failures[:2])}"}
    return {"delisting_date": None, "delisting_reason": None, "delisting_source": None,
            "status": "查不到：CNINFO 未检索到终止上市公告"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--list", type=Path, default=DEFAULT_LIST)
    parser.add_argument("--calendar", type=Path, default=DEFAULT_CALENDAR)
    parser.add_argument("--fresh", action="store_true", help="仅对本次临时库 data/value_poc.db 重新开始")
    args = parser.parse_args()

    spec = json.loads(args.list.read_text(encoding="utf-8"))
    stocks = spec["stocks"]
    codes = [s["code"] for s in stocks]
    assert len(stocks) == 50 and len(set(codes)) == 50, "名单必须是 50 只且不重复"
    calendar_days = load_calendar_days(args.calendar)
    assert len(calendar_days) == 960, f"日历应为 960 天，实际 {len(calendar_days)}"
    assert AS_OF in calendar_days, f"as_of {AS_OF} 不在日历内"

    log("=" * 78)
    log("价投线 v1 50 只跨板块数据 PoC（只验数据链路与规则可计算性）")
    log(f"名单: {args.list.relative_to(ROOT)}  股票数 N={len(stocks)}  日历 N={len(calendar_days)}  as_of={AS_OF}")
    production_exists = PRODUCTION_DB.exists()
    log(
        "生产库 data/stockpassion.db："
        + ("存在（全程只读，不写入）" if production_exists else "查不到（本环境不存在；未创建、未写入、未回填）"))
    log("临时库: " + str(args.db.relative_to(ROOT) if args.db.is_relative_to(ROOT) else args.db))
    log("=" * 78)

    if args.fresh and args.db.exists():
        args.db.unlink()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    conn = db.connect(args.db)
    db.init_schema(conn)

    cache_dir = Path(tempfile.gettempdir()) / "value_poc_cache"

    # CNINFO orgId 映射（当前与退市股票均在列表中）
    try:
        cninfo_map = sources.fetch_cninfo_stock_list()
        cninfo_ok = True
        log(f"CNINFO 股票列表 N={len(cninfo_map)}")
    except Exception as exc:
        cninfo_map = {}
        cninfo_ok = False
        log(f"CNINFO 股票列表查不到: {exc}")

    states: dict[str, dict[str, Any]] = {}
    source_status_rows: list[dict[str, Any]] = []
    stock_rows: list[dict[str, Any]] = []

    for index, item in enumerate(stocks, 1):
        code = item["code"]
        body = code.split(".")[0]
        org_id = (cninfo_map.get(body) or {}).get("org_id")
        state: dict[str, Any] = {
            "spec": item,
            "code": code,
            "name": item.get("name"),
            "board": item.get("board"),
            "group": item.get("group"),
            "org_id": org_id,
            "status": {},
        }

        def mark(source: str, status: str, detail: str = "") -> None:
            state["status"][source] = {"status": status, "detail": detail}
            source_status_rows.append({"code": code, "source": source, "status": status, "detail": detail})

        # 1) 公司资料（上市日/行业）
        survey: dict[str, Any] = {}
        try:
            survey = sources.fetch_company_survey(code)
            if survey.get("name"):
                state["name"] = survey["name"]
            mark("company_survey", "ok", "")
        except Exception as exc:
            mark("company_survey", "unavailable", f"查不到: {exc}")
        state["survey"] = survey

        # 2) F10 主要指标（ROE/ROIC/负债率 + ORG_TYPE）
        zyzb_rows: list[dict[str, Any]] = []
        try:
            zyzb_rows = sources.fetch_zyzb(code)
            mark("f10_zyzb", "ok", f"rows={len(zyzb_rows)}")
        except Exception as exc:
            mark("f10_zyzb", "unavailable", f"查不到: {exc}")
        state["zyzb_rows"] = zyzb_rows
        org_type = next((row.get("org_type") for row in zyzb_rows if row.get("org_type")), None)
        is_financial, subtype = rules.classify_financial(
            survey.get("industry"), survey.get("industry_csrc"), org_type)
        state["org_type"] = org_type
        state["is_financial"] = is_financial
        state["financial_subtype"] = subtype

        # 3) F10 三表 + 合并 PIT 年报事实
        reports: list[dict[str, Any]] = []
        try:
            statements = sources.fetch_statements(code, org_type, REPORT_DATES)
            report_rows = sources.build_financial_reports(
                code, zyzb_rows=zyzb_rows, statements=statements,
                calendar_days=calendar_days, report_dates=REPORT_DATES)
            reports = report_rows
            counts = {k: len(v) for k, v in statements.items()}
            status = "ok" if any(counts.values()) else "empty"
            mark("f10_statements", status, f"rows={counts}")
            if report_rows:
                db.upsert_financial_reports(conn, report_rows)
        except Exception as exc:
            mark("f10_statements", "unavailable", f"查不到: {exc}")
        state["reports"] = reports

        # 4) 日频估值
        valuation_rows: list[dict[str, Any]] = []
        try:
            valuation_rows = sources.fetch_valuation_history(code, VALUATION_START, VALUATION_END)
            if valuation_rows:
                mark("valuation", "ok", f"rows={len(valuation_rows)}")
            else:
                mark("valuation", "empty", "查不到：东财 RPT_VALUEANALYSIS_DET 返回数据为空")
        except Exception as exc:
            mark("valuation", "unavailable", f"查不到: {exc}")
        state["valuation_raw"] = valuation_rows

        # 5) 同花顺 raw（交易日对照/停牌填充判定）
        raw_result = sources.fetch_ths_raw(
            code, RAW_YEARS,
            date_from=date.fromisoformat(RAW_START) if RAW_START else None,
            date_to=date.fromisoformat(RAW_END) if RAW_END else None,
        )
        raw_rows = raw_result.get("rows") or []
        state["raw_rows"] = raw_rows
        state["raw_status"] = raw_result.get("status")
        if raw_result.get("status") == "ok":
            mark("ths_raw", "ok", f"rows={len(raw_rows)}")
            db.upsert_raw_bars(conn, raw_rows)
        else:
            mark("ths_raw", "unavailable", f"查不到: {raw_result.get('detail')}")

        # 6) 停牌填充行剔除
        raw_dates = {row["trade_date"] for row in raw_rows} if raw_result.get("status") == "ok" else None
        filtered = rules.filter_suspension_fills(valuation_rows, raw_dates)
        valuation_kept = filtered["kept"]
        removed = filtered["removed"]
        state["valuation_kept"] = valuation_kept
        state["removed"] = removed
        state["suspension_status"] = filtered["status"]
        if filtered["checked"]:
            mark("suspension_filter", "ok", f"kept={len(valuation_kept)} removed={len(removed)}")
            removed_db = [{
                "code": code,
                "trade_date": row["trade_date"],
                "close_price": row.get("close_price"),
                "pe_ttm": row.get("pe_ttm"),
                "pb_mrq": row.get("pb_mrq"),
                "total_market_cap": row.get("total_market_cap"),
                "source": row.get("source") or sources.SOURCE_VALUATION,
                "reason": row.get("fill_reason") or "停牌日填充行",
            } for row in removed]
            if removed_db:
                db.insert_removed(conn, removed_db)
        else:
            mark("suspension_filter", "unavailable", "查不到：同花顺 raw 不可用，无法判定停牌填充")
        if valuation_kept:
            db.upsert_valuation(conn, valuation_kept)

        # 7) 公司行为：分红/送转（东财）+ 配股（巨潮）
        actions: list[dict[str, Any]] = []
        actions_available = True
        is_delisted_stock = item.get("group") == "退市" or "退市" in (item.get("tags") or [])
        try:
            sharebonus_actions = sources.fetch_sharebonus(code)
            if sharebonus_actions:
                actions.extend(sharebonus_actions)
                mark("sharebonus", "ok", f"events={len(sharebonus_actions)}")
            elif is_delisted_stock:
                actions_available = False
                mark("sharebonus", "unavailable", "查不到：退市股东财分红送转返回数据为空")
            else:
                mark("sharebonus", "no_event", "已查询，无分红送转记录（返回数据为空）")
        except Exception as exc:
            actions_available = False
            mark("sharebonus", "unavailable", f"查不到: {exc}")
        rights_actions, rights_detail = fetch_rights_entries(code, org_id, cache_dir)
        actions.extend(rights_actions)
        if rights_detail.startswith("查不到"):
            mark("rights", "unavailable", rights_detail)
        else:
            mark("rights", "ok", rights_detail)
        # 只保留 PoC 相关窗口（含 3 年股息率窗口前 12 个月）的事件；更早历史不入本轮库
        actions = [a for a in actions if str(a.get("ex_date") or "") >= "2020-12-01"]
        state["actions"] = actions
        state["actions_available"] = actions_available
        if actions:
            db.upsert_actions(conn, actions)

        # 8) ST / 风险警示生效日
        risk_entries, risk_detail = fetch_risk_entries(code, org_id, cache_dir)
        state["risk_entries"] = risk_entries
        if risk_detail.startswith("查不到"):
            mark("risk_status", "unavailable", risk_detail)
        else:
            mark("risk_status", "ok", risk_detail)
        if risk_entries:
            db.upsert_risk_status(conn, risk_entries)

        # 9) 退市日期（仅退市组逐只查公告）
        tags = set(item.get("tags") or [])
        delisting = {"delisting_date": None, "delisting_reason": None, "delisting_source": None, "status": "非退市组"}
        if item.get("group") == "退市" or "退市" in tags:
            delisting = fetch_delisting_info(code, org_id, cache_dir)
            mark("delisting", "ok" if delisting.get("delisting_date") else "unavailable",
                 delisting.get("status") or "")
        state["delisting"] = delisting

        # 10) 股票主表
        stock_row = {
            "code": code,
            "name": state["name"],
            "board": item.get("board"),
            "group_name": item.get("group"),
            "tags_json": item.get("tags") or [],
            "listing_date": survey.get("listing_date"),
            "listing_source": survey.get("listing_source"),
            "delisting_date": delisting.get("delisting_date"),
            "delisting_reason": delisting.get("delisting_reason"),
            "delisting_source": delisting.get("delisting_source"),
            "industry": survey.get("industry"),
            "industry_csrc": survey.get("industry_csrc"),
            "is_financial": is_financial,
            "financial_subtype": subtype,
            "org_type": org_type,
            "org_id": org_id,
            "note": item.get("note"),
        }
        stock_rows.append(stock_row)
        state["stock_row"] = stock_row

        # 11) 候选规则计算（金融先排除）
        results = rules.evaluate_stock_rules(
            code=code,
            as_of=AS_OF,
            valuation_kept=valuation_kept,
            financial_reports=reports,
            corporate_actions=actions,
            is_financial=is_financial,
            financial_subtype=subtype,
            actions_available=actions_available,
            industry_available=False,
        )
        state["rule_results"] = results
        db.upsert_rule_results(conn, [{
            "code": code,
            "as_of": AS_OF,
            "rule_name": r["rule_name"],
            "status": r["status"],
            "value_json": r.get("value"),
            "threshold": r.get("threshold"),
            "threshold_label": r.get("threshold_label"),
            "detail": r.get("detail"),
            "missing_reason": r.get("missing_reason"),
        } for r in results])

        # 进度
        rule_pass = sum(1 for r in results if r["status"] == rules.PASS)
        rule_fail = sum(1 for r in results if r["status"] == rules.FAIL)
        rule_missing = sum(1 for r in results if r["status"] == rules.MISSING)
        rule_excluded = sum(1 for r in results if r["status"] == rules.EXCLUDED)
        log(
            f"[{index:02d}/50] {code} {state['name'] or '':8s} "
            f"估值={len(valuation_kept):4d} 剔除填充={len(removed):2d} "
            f"raw={'OK' if raw_result.get('status') == 'ok' else '查不到'} "
            f"年报={len(reports)} 公司行为={len(actions)} ST={len(risk_entries)} "
            f"规则(通过/不通过/缺失/排除)={rule_pass}/{rule_fail}/{rule_missing}/{rule_excluded}"
        )
        states[code] = state

    db.upsert_stocks(conn, stock_rows)
    db.upsert_source_status(conn, source_status_rows)

    # ================= H00985 基准 =================
    log("-" * 78)
    log("【基准 H00985 中证全指全收益】")
    h00985 = sources.fetch_h00985(calendar_days, start_date="20230101", end_date="20261231")
    benchmark_rows = h00985.get("rows") or []
    if h00985.get("status") == "ok":
        db.upsert_benchmark(conn, benchmark_rows)
        log(
            f"来源=中证指数官网 index-perf（不是 000985 价格指数）；接口原始行 N={h00985.get('raw_rows')}，"
            f"按交易日历过滤后 N={len(benchmark_rows)}（日历 N={len(calendar_days)}），"
            f"区间 {benchmark_rows[0]['trade_date']} ~ {benchmark_rows[-1]['trade_date']}")
        log(f"指数名称: {h00985.get('index_name')}；口径提示：中证全指样本规则与沪深全A（含ST/新股、不含北交所）不同")
    else:
        log(f"查不到: {h00985.get('detail')}")
    db.upsert_validation(conn, [{
        "check_name": "benchmark_h00985",
        "n": len(benchmark_rows),
        "summary_json": {
            "status": h00985.get("status"),
            "rows": len(benchmark_rows),
            "raw_rows": h00985.get("raw_rows"),
            "calendar": len(calendar_days),
            "detail": h00985.get("detail"),
        },
    }])

    # ================= 校验与打印 =================
    log("-" * 78)
    log("【校验 1：公告日与巨潮抽样核对（F10 NOTICE_DATE vs 巨潮年度报告公告日）】")
    ann_checked = ann_match = ann_mismatch = ann_missing = 0
    ann_examples: list[str] = []
    for code in codes:
        state = states[code]
        org_id = state.get("org_id")
        report_by_date = {r["report_date"]: r for r in state.get("reports", [])}
        for year in (2024, 2025):
            report_date = f"{year}-12-31"
            report = report_by_date.get(report_date)
            if not report or not report.get("notice_date"):
                continue
            if not org_id:
                ann_missing += 1
                continue
            try:
                items = sources.cninfo_query(
                    code, org_id, "年度报告",
                    date_from=f"{year+1}-01-01", date_to=f"{year+1}-07-31", page_size=30)
                dates = sources.parse_cninfo_annual_dates(items, year)
            except Exception as exc:
                ann_missing += 1
                ann_examples.append(f"{code} {year} 巨潮查不到: {exc}")
                continue
            if not dates:
                ann_missing += 1
                ann_examples.append(f"{code} {year} 巨潮未检索到年报公告")
                continue
            ann_checked += 1
            cn_dates = sorted({d for d, _ in dates})
            if report["notice_date"] in cn_dates:
                ann_match += 1
            else:
                ann_mismatch += 1
                ann_examples.append(
                    f"{code} {year} F10={report['notice_date']} 巨潮={','.join(cn_dates)}")
            time.sleep(0.03)
    log(
        f"N={ann_checked} 对（50只×2024/2025年报，取到双方日期才算）；一致={ann_match}，"
        f"不一致={ann_mismatch}，查不到/缺公告={ann_missing}")
    for example in ann_examples[:8]:
        log("  - " + example)
    db.upsert_validation(conn, [{
        "check_name": "announcement_vs_cninfo",
        "n": ann_checked,
        "summary_json": {"match": ann_match, "mismatch": ann_mismatch, "missing": ann_missing,
                         "examples": ann_examples[:20]},
    }])

    log("-" * 78)
    log("【校验 2：估值日期与同花顺 raw 价格对照 / 停牌填充剔除】")
    total_pairs = 0
    total_match = 0
    total_mismatch = 0
    stocks_compared = 0
    raw_missing_stocks: list[str] = []
    mismatch_examples: list[str] = []
    total_removed = 0
    removed_stocks: list[str] = []
    removed_examples: list[str] = []
    raw_dates_missing = 0
    for code in codes:
        state = states[code]
        raw_rows = state.get("raw_rows") or []
        valuation_kept = state.get("valuation_kept") or []
        removed = state.get("removed") or []
        total_removed += len(removed)
        if removed:
            removed_stocks.append(f"{code}({len(removed)})")
            for row in removed[:2]:
                removed_examples.append(f"{code} {row['trade_date']} 收盘={row.get('close_price')}")
        if state.get("raw_status") != "ok":
            raw_missing_stocks.append(code)
            raw_dates_missing += 1
            continue
        stocks_compared += 1
        raw_close = {row["trade_date"]: row["close"] for row in raw_rows}
        for row in valuation_kept:
            raw_value = raw_close.get(row["trade_date"])
            if raw_value is None:
                continue
            total_pairs += 1
            close_price = row.get("close_price")
            if close_price is not None and abs(float(close_price) - float(raw_value)) <= 1e-6:
                total_match += 1
            else:
                total_mismatch += 1
                if len(mismatch_examples) < 8:
                    mismatch_examples.append(
                        f"{code} {row['trade_date']} 估值={close_price} raw={raw_value}")
    log(
        f"估值-raw 同日收盘价对照：可比股票 N={stocks_compared}，同日样本 N={total_pairs}，"
        f"一致={total_match}，不一致={total_mismatch}；raw 查不到股票 N={len(raw_missing_stocks)}"
        + (f"（{'、'.join(raw_missing_stocks)}）" if raw_missing_stocks else ""))
    for example in mismatch_examples:
        log("  - 不一致: " + example)
    log(
        f"停牌日填充行剔除：剔除 N={total_removed} 条，涉及股票 N={len(removed_stocks)}"
        + (f"（{'、'.join(removed_stocks)}）" if removed_stocks else "")
        + f"；raw 查不到、无法判定 N={raw_dates_missing} 只")
    if removed_examples:
        log("  - 样例: " + "；".join(removed_examples[:6]))
    db.upsert_validation(conn, [{
        "check_name": "valuation_vs_raw",
        "n": total_pairs,
        "summary_json": {
            "stocks_compared": stocks_compared,
            "match": total_match,
            "mismatch": total_mismatch,
            "mismatch_examples": mismatch_examples,
            "raw_missing_stocks": raw_missing_stocks,
        },
    }])
    db.upsert_validation(conn, [{
        "check_name": "suspension_fills",
        "n": total_removed,
        "summary_json": {
            "removed": total_removed,
            "stocks_with_removed": removed_stocks,
            "examples": removed_examples[:20],
            "raw_unavailable": raw_dates_missing,
        },
    }])

    log("-" * 78)
    log("【校验 3：ST / 风险警示生效日】")
    all_risk = [(code, entry) for code in codes for entry in states[code].get("risk_entries", [])]
    risk_unavailable = sum(
        1 for code in codes
        if (states[code]["status"].get("risk_status") or {}).get("status") != "ok")
    log(
        f"50 只均已检索风险警示公告（查不到 N={risk_unavailable}）；"
        f"命中并解析生效日 N={len(all_risk)} 条，涉及股票 N={len({c for c, _ in all_risk})} 只")
    for code, entry in all_risk:
        log(
            f"  - {code} {entry['effective_date']} {'ST' if entry['is_st'] else '撤销'} "
            f"公告={entry['announcement_id']} {entry['reason']}")
    ref_payload = json.loads(PILOT_RISK_REF.read_text(encoding="utf-8")) if PILOT_RISK_REF.exists() else {}
    ref_entries = ref_payload.get("entries") or []
    ref_map: dict[str, set[tuple[str, bool]]] = defaultdict(set)
    for entry in ref_entries:
        ref_map[entry["code"]].add((entry["effective_date"], bool(entry["is_st"])))
    ref_checked = ref_matched = ref_mismatched = 0
    for code in ("600287.SH", "600337.SH", "002198.SZ"):
        ours = {(e["effective_date"], bool(e["is_st"])) for e in states[code].get("risk_entries", [])}
        expected = ref_map.get(code, set())
        if expected:
            ref_checked += 1
            if ours == expected:
                ref_matched += 1
            else:
                ref_mismatched += 1
                log(f"  - 与既有 risk_status 不一致: {code} ours={sorted(ours)} ref={sorted(expected)}")
    log(
        f"与已提交 pilot/risk_status_20261219.json 核对：N={ref_checked} 只，一致={ref_matched}，"
        f"不一致={ref_mismatched}")
    st_checks = []
    for code in codes:
        if states[code]["group"] == "ST":
            st_now = rules.is_st_on(states[code].get("risk_entries", []), AS_OF)
            st_checks.append((code, st_now))
    log(
        "as_of 2026-12-18 ST 状态（按公告生效日，不用简称倒推）："
        + "、".join(f"{code}={'ST' if flag else '非ST'}" for code, flag in st_checks))
    db.upsert_validation(conn, [{
        "check_name": "st_dates",
        "n": len(all_risk),
        "summary_json": {
            "entries": len(all_risk),
            "stocks": len({c for c, _ in all_risk}),
            "ref_checked": ref_checked,
            "ref_matched": ref_matched,
            "as_of": [{"code": c, "is_st": f} for c, f in st_checks],
        },
    }])

    log("-" * 78)
    log("【校验 4：退市日期 / 上市日期】")
    delist_entries = [(code, states[code]["delisting"]) for code in codes if states[code]["group"] == "退市"]
    parsed_delist = sum(1 for _, d in delist_entries if d.get("delisting_date"))
    log(f"退市组 N={len(delist_entries)}，终止上市日期解析成功 N={parsed_delist}，查不到 N={len(delist_entries) - parsed_delist}")
    for code, info in delist_entries:
        valuation_raw = states[code].get("valuation_raw") or []
        last_val = valuation_raw[-1]["trade_date"] if valuation_raw else None
        log(
            f"  - {code} 上市日={states[code]['survey'].get('listing_date') or '查不到'} "
            f"退市日={info.get('delisting_date') or '查不到'} "
            f"估值最后日={last_val or '查不到'} raw={'OK' if states[code].get('raw_status') == 'ok' else '查不到'}")
    listed_with_date = sum(1 for code in codes if states[code]["survey"].get("listing_date"))
    log(f"全部 50 只上市日期：可得 N={listed_with_date}，查不到 N={50 - listed_with_date}")
    db.upsert_validation(conn, [{
        "check_name": "delisting_and_listing",
        "n": len(delist_entries),
        "summary_json": {
            "delisted": len(delist_entries),
            "parsed": parsed_delist,
            "listing_dates_available": listed_with_date,
            "details": [
                {"code": code, "listing_date": states[code]["survey"].get("listing_date"),
                 "delisting_date": info.get("delisting_date")}
                for code, info in delist_entries
            ],
        },
    }])

    log("-" * 78)
    log("【校验 5：公司行为覆盖（分红/送转/配股）】")
    covered = no_event = unavailable_actions = 0
    action_type_counts: Counter[str] = Counter()
    action_stocks_with_events = 0
    action_ranges: list[str] = []
    action_missing: list[str] = []
    for code in codes:
        state = states[code]
        actions = state.get("actions") or []
        if not state.get("actions_available"):
            unavailable_actions += 1
            action_missing.append(f"{code}(sharebonus查不到)")
            continue
        if actions:
            covered += 1
            action_stocks_with_events += 1
            action_type_counts.update(a["action_type"] for a in actions)
            action_ranges.extend(a["ex_date"] for a in actions)
        else:
            no_event += 1
    log(
        f"股票覆盖 N=50：covered={covered}（有事件，股票数={action_stocks_with_events}），"
        f"no_event={no_event}，查不到={unavailable_actions}")
    log(
        "事件条数："
        f"现金分红={action_type_counts['cash_dividend']}，"
        f"送股={action_type_counts['bonus_share']}，"
        f"转增={action_type_counts['transfer_share']}，"
        f"配股={action_type_counts['rights_issue']}"
        + (f"；除权除息日区间 {min(action_ranges)} ~ {max(action_ranges)}" if action_ranges else ""))
    samples = []
    for code in ("300274.SZ", "688036.SH", "601916.SH"):
        for action in states[code].get("actions") or []:
            if action["action_type"] in ("transfer_share", "rights_issue"):
                samples.append(
                    f"{code} {action['ex_date']} {action['action_type']} "
                    f"ratio={action.get('share_ratio') or action.get('rights_ratio')} "
                    f"price={action.get('rights_price')} 来源={action['source']}")
    for sample in samples[:6]:
        log("  - 样例: " + sample)
    if action_missing:
        log("  - 查不到: " + "、".join(action_missing[:10]))
    db.upsert_validation(conn, [{
        "check_name": "corporate_actions",
        "n": 50,
        "summary_json": {
            "covered": covered,
            "no_event": no_event,
            "unavailable": unavailable_actions,
            "type_counts": dict(action_type_counts),
            "ex_date_range": [min(action_ranges), max(action_ranges)] if action_ranges else None,
        },
    }])

    log("-" * 78)
    log("【校验 6：PIT 财务覆盖与公告日一致性】")
    stocks_with_reports = sum(1 for code in codes if states[code].get("reports"))
    total_reports = sum(len(states[code].get("reports", [])) for code in codes)
    by_year: Counter[str] = Counter()
    notice_mismatch: list[str] = []
    notice_missing: list[str] = []
    for code in codes:
        for report in states[code].get("reports", []):
            by_year[report["report_date"]] += 1
            if not report.get("notice_date"):
                notice_missing.append(f"{code} {report['report_date']}")
            elif report.get("notice_consistency", "").startswith("mismatch"):
                notice_mismatch.append(f"{code} {report['report_date']} {report['notice_consistency']}")
    log(
        f"有年报事实的股票 N={stocks_with_reports}，年报行数 N={total_reports}；"
        f"分年：{dict(sorted(by_year.items()))}")
    log(
        f"公告日来源一致性：三表/指标不一致 N={len(notice_mismatch)}，公告日缺失 N={len(notice_missing)}")
    for item in notice_mismatch[:6]:
        log("  - 不一致: " + item)
    db.upsert_validation(conn, [{
        "check_name": "financial_pit",
        "n": total_reports,
        "summary_json": {
            "stocks": stocks_with_reports,
            "by_year": dict(by_year),
            "notice_mismatch": len(notice_mismatch),
            "notice_missing": len(notice_missing),
        },
    }])

    log("-" * 78)
    log(f"【规则可计算性汇总（as_of={AS_OF}，样本 N=50；阈值一律：{rules.THRESHOLD_LABEL}）】")
    rule_order = [
        "financial_exclusion", "pe_pb_percentile", "dividend_yield", "fcf_yield",
        "roe_3y", "roic", "ocf_to_netprofit", "debt_ratio",
    ]
    rule_summary: dict[str, Any] = {}
    for rule_name in rule_order:
        counts = Counter()
        missing_reasons = Counter()
        for code in codes:
            result = next(r for r in states[code]["rule_results"] if r["rule_name"] == rule_name)
            counts[result["status"]] += 1
            if result["status"] == rules.MISSING:
                missing_reasons[result.get("missing_reason") or "未注明"] += 1
        rule_summary[rule_name] = {
            "pass": counts[rules.PASS],
            "fail": counts[rules.FAIL],
            "missing": counts[rules.MISSING],
            "excluded": counts[rules.EXCLUDED],
            "missing_reasons": dict(missing_reasons),
        }
        log(
            f"{rule_name:18s} {rules.RULES[rule_name]['label']}："
            f"通过={counts[rules.PASS]} 不通过={counts[rules.FAIL]} "
            f"缺失={counts[rules.MISSING]} 排除={counts[rules.EXCLUDED]} ｜阈值：{rules.RULES[rule_name]['threshold']}")
        for reason, count in missing_reasons.most_common(4):
            log(f"    缺失原因 N={count}: {reason}")
    financial_codes = [code for code in codes if states[code].get("is_financial")]
    log(
        f"金融排除核对：识别为银行/保险/券商 N={len(financial_codes)}（"
        + "、".join(financial_codes) + "）")
    log(f"非金融进入选股规则 N={50 - len(financial_codes)}")
    db.upsert_validation(conn, [{
        "check_name": "rules_summary",
        "n": 50,
        "summary_json": {"as_of": AS_OF, "rules": rule_summary},
    }])

    # 写校验日志 & 输出临时库概况
    conn.commit()
    tables = [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    log("-" * 78)
    log(f"临时库 {args.db.name} 表 N={len(tables)}: {', '.join(tables)}")
    for table in ("stocks", "valuation_daily", "valuation_suspension_removed", "raw_bars",
                  "financial_reports", "corporate_actions", "risk_status", "benchmark_h00985",
                  "rule_results", "validation_log"):
        count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        log(f"  {table}: N={count}")
    if not production_exists:
        log("data/stockpassion.db：查不到（本环境不存在）；未创建、未写入、未回填")
    log("完成：本轮只验数据链路与规则可计算性，未做全市场、未做组合回测、未给收益结论。")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
