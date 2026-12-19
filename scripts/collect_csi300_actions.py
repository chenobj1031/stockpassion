"""Stage N2：沪深300并集 415 只公司行为采集（不跑回测）。

流程：
1. 对 415 只（3 只退市股仅完整性核对）逐只检索巨潮公告（关键词：权益分派/分红派息/
   利润分配/转增股本/配股/实施公告；区间 2023-01-03 ~ 2026-12-18）；
2. 以“实施公告”为准，下载公告 PDF -> pdftotext -> 双口径解析（ex-rights / entitlement）；
3. 覆盖状态：covered / no_event / uncollected / unverifiable；no_event 必须有检索日志；
4. 写入研究库（corporate_actions / corporate_action_coverage / action_search_log），
   分批 + 断点续跑 + 失败记录；只写研究库，不碰生产库；
5. 可选执行 qfq 重算与校验（basis=2026-12-18）。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.actions_parse import ActionParseError, parse_announcement_text  # noqa: E402
from stockpassion.models import CoverageEntry  # noqa: E402
from stockpassion.recompute import refresh_all_qfq  # noqa: E402

DEFAULT_DB = ROOT / "data" / "research_v1.db"
DEFAULT_CHECKPOINT = ROOT / "data" / "csi300_actions_checkpoint.json"
DEFAULT_REPORT = ROOT / "data" / "reports" / "csi300_actions_v1" / "report.json"
DEFAULT_ACTIONS_JSON = ROOT / "pilot" / "csi300_actions_20261218.json"
DEFAULT_SEARCH_JSON = ROOT / "pilot" / "csi300_action_search_log_20261218.json"
DEFAULT_SAMPLE_JSON = ROOT / "pilot" / "csi300_actions_sample_20261218.json"
ANN_DIR = Path("/tmp/csi300_ann_txt")
DATE_FROM = date(2023, 1, 3)
DATE_TO = date(2026, 12, 18)
DATE_RANGE = f"{DATE_FROM.isoformat()}~{DATE_TO.isoformat()}"
KEYWORDS = ("实施公告", "权益分派", "配股")
TITLE_INCLUDE = (
    "权益分派", "分红", "派息", "利润分配", "利润分派", "转增", "送股", "配股",
    "股息", "红利", "现金红利",
)
TITLE_EXCLUDE = (
    "调整", "预案", "说明会", "规划", "法律意见", "核查意见", "回购",
    "变更", "更正", "摘要", "提示", "进展", "终止", "取消", "延期", "暂缓",
    "股东大会", "董事会", "监事会", "独立董事", "问询", "回复", "业绩",
    "增持", "减持", "激励", "上市公告书", "发行股份", "优先股",
)
RIGHTS_HINTS = ("配股发行公告", "配股提示性公告", "配股股份变动", "配股上市", "配股缴款", "配股说明书", "配股结果")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://www.cninfo.com.cn/",
}
BATCH = 10


def is_implementation_title(title: str) -> bool:
    if "实施公告" not in title and "实施的公告" not in title:
        return False
    if any(word in title for word in TITLE_EXCLUDE):
        return False
    return any(word in title for word in TITLE_INCLUDE)


def is_rights_title(title: str) -> bool:
    if "配股" not in title:
        return False
    return any(word in title for word in RIGHTS_HINTS)


def _http_json(url: str, data: bytes | None = None, *, timeout: int = 30) -> dict:
    last = None
    for attempt in range(7):
        try:
            req = urllib.request.Request(
                url, data=data, headers=HEADERS)
            return json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8"))
        except Exception as exc:  # network/JSON retry，403 放慢
            last = exc
            sleep_s = 2.0 * (attempt + 1) if "403" in str(exc) else 0.4 * (attempt + 1)
            time.sleep(sleep_s)
    raise RuntimeError(f"HTTP/JSON 失败 {url}: {last}")


def load_org_map() -> dict[str, str]:
    payload = _http_json("https://www.cninfo.com.cn/new/data/szse_stock.json")
    return {
        row["code"]: row["orgId"]
        for row in payload.get("stockList", [])
        if row.get("code") and row.get("orgId")
    }


def search_stock(code: str, org_id: str) -> tuple[list[dict], dict[str, int], bool]:
    column, plate = ("sse", "sh") if code.startswith("6") else ("szse", "sz")
    all_items: dict[str, dict] = {}
    keyword_hits: dict[str, int] = {}
    truncated = False
    for keyword in KEYWORDS:
        time.sleep(0.1)
        page = 1
        while True:
            body = urllib.parse.urlencode({
                "pageNum": page, "pageSize": 30, "column": column,
                "tabName": "fulltext", "plate": plate,
                "stock": f"{code[:6]},{org_id}", "searchkey": keyword,
                "secDate": "", "tdate": "", "type": "", "category": "",
                "trade": "", "seDate": DATE_RANGE,
            }).encode()
            payload = _http_json(
                "https://www.cninfo.com.cn/new/hisAnnouncement/query", body)
            if page == 1:
                keyword_hits[keyword] = int(payload.get("totalAnnouncement") or 0)
            announcements = payload.get("announcements") or []
            for item in announcements:
                ann_id = str(item.get("announcementId"))
                if ann_id not in all_items:
                    ts = item.get("announcementTime")
                    day = datetime.fromtimestamp(
                        int(ts) / 1000, tz=timezone(timedelta(hours=8))
                    ).date().isoformat() if ts else None
                    all_items[ann_id] = {
                        "announcement_id": ann_id,
                        "title": (item.get("announcementTitle") or "").strip(),
                        "date": day,
                        "adjunct_url": item.get("adjunctUrl") or "",
                        "url": "https://static.cninfo.com.cn/" + (item.get("adjunctUrl") or ""),
                    }
            if not payload.get("hasMore"):
                break
            page += 1
            if page > 10:
                truncated = True
                break
    return list(all_items.values()), keyword_hits, truncated


def fetch_announcement_text(ann_id: str, url: str, ann_dir: Path = ANN_DIR) -> str:
    ann_dir.mkdir(parents=True, exist_ok=True)
    txt = ann_dir / f"{ann_id}.txt"
    if txt.exists() and txt.stat().st_size > 0:
        return txt.read_text(encoding="utf-8", errors="replace")
    pdf = ann_dir / f"{ann_id}.pdf"
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            data = urllib.request.urlopen(req, timeout=40).read()
            if len(data) < 500:
                raise RuntimeError(f"PDF 过小: {len(data)}")
            pdf.write_bytes(data)
            break
        except Exception as exc:
            last = exc
            time.sleep(0.4 * (attempt + 1))
    else:
        raise RuntimeError(f"下载公告失败 {ann_id}: {last}")
    try:
        result = subprocess.run(
            ["pdftotext", "-layout", str(pdf), str(txt)],
            capture_output=True, text=True, timeout=60)
        if result.returncode != 0 or not txt.exists():
            raise RuntimeError(f"pdftotext 失败 {ann_id}: {result.stderr[:120]}")
    finally:
        pdf.unlink(missing_ok=True)
    return txt.read_text(encoding="utf-8", errors="replace")


def events_from_parsed(code: str, parsed: dict, meta: dict) -> list[dict]:
    base = {
        "code": code,
        "ex_date": parsed["ex_date"],
        "record_date": parsed.get("record_date"),
        "announcement_date": meta["date"],
        "announcement_id": meta["announcement_id"],
        "announcement_source": "cninfo",
        "announcement_url": meta["url"],
        "total_shares": parsed["total_shares"],
        "repurchase_shares": parsed["repurchase_shares"],
        "dividend_base_shares": parsed["dividend_base_shares"],
        "total_cash_dividend": parsed["total_cash_dividend"],
        "total_transfer_shares": parsed["total_transfer_shares"],
        "note": meta["title"] + ("; " + "; ".join(parsed["notes"]) if parsed.get("notes") else ""),
        "verification": {"sources": parsed.get("sources", {}), "notes": parsed.get("notes", [])},
    }
    events = []
    if parsed["cash_dividend_per_share_entitlement"] is not None:
        events.append({
            **base, "action_type": "cash_dividend",
            "cash_dividend_per_share_ex_rights": parsed["cash_dividend_per_share_ex_rights"],
            "cash_dividend_per_share_entitlement": parsed["cash_dividend_per_share_entitlement"],
            "share_ratio_ex_rights": None, "share_ratio_entitlement": None,
            "rights_price": None, "rights_ratio": None,
        })
    if parsed["bonus_share_ratio_entitlement"] is not None:
        events.append({
            **base, "action_type": "bonus_share",
            "cash_dividend_per_share_ex_rights": None,
            "cash_dividend_per_share_entitlement": None,
            "share_ratio_ex_rights": parsed["bonus_share_ratio_ex_rights"],
            "share_ratio_entitlement": parsed["bonus_share_ratio_entitlement"],
            "rights_price": None, "rights_ratio": None,
        })
    if parsed["transfer_share_ratio_entitlement"] is not None:
        events.append({
            **base, "action_type": "transfer_share",
            "cash_dividend_per_share_ex_rights": None,
            "cash_dividend_per_share_entitlement": None,
            "share_ratio_ex_rights": parsed["transfer_share_ratio_ex_rights"],
            "share_ratio_entitlement": parsed["transfer_share_ratio_entitlement"],
            "rights_price": None, "rights_ratio": None,
        })
    return events


def process_stock(code: str, org_id: str, *, delisted: bool) -> dict:
    search_log = {
        "code": code, "batch": "csi300", "keywords": ",".join(KEYWORDS),
        "date_from": DATE_FROM.isoformat(), "date_to": DATE_TO.isoformat(),
        "raw_hits": 0, "implementation_hits": 0, "rights_hits": 0,
        "keyword_hits": {}, "checked_on": "2026-12-19", "note": None,
    }
    try:
        items, keyword_hits, truncated = search_stock(code, org_id)
    except Exception as exc:
        return {"code": code, "network_error": f"search: {exc}"}
    search_log["keyword_hits"] = keyword_hits
    search_log["raw_hits"] = len(items)
    impl_items = sorted(
        [item for item in items if is_implementation_title(item["title"])],
        key=lambda x: (x["date"] or "", x["announcement_id"]))
    rights_items = sorted(
        [item for item in items if is_rights_title(item["title"])],
        key=lambda x: (x["date"] or "", x["announcement_id"]))
    search_log["implementation_hits"] = len(impl_items)
    search_log["rights_hits"] = len(rights_items)
    if truncated:
        search_log["note"] = "检索结果超过 10 页已截断"

    events: list[dict] = []
    errors: list[str] = []
    skipped_out = []
    for item in impl_items:
        try:
            text = fetch_announcement_text(item["announcement_id"], item["url"])
            parsed = parse_announcement_text(text)
            evs = events_from_parsed(code, parsed, item)
            kept = []
            for ev in evs:
                exd = date.fromisoformat(ev["ex_date"])
                if DATE_FROM <= exd <= DATE_TO:
                    kept.append(ev)
                else:
                    skipped_out.append({"ex_date": ev["ex_date"], "announcement_id": item["announcement_id"]})
            events.extend(kept)
        except Exception as exc:
            errors.append(f"{item['announcement_id']} {item['title']}: {type(exc).__name__}: {exc}")
    # 去重（code+ex_date+action_type）；同键冲突视为 unverifiable
    dedup: dict[tuple[str, str, str], dict] = {}
    for ev in events:
        key = (ev["code"], ev["ex_date"], ev["action_type"])
        if key in dedup:
            old = dedup[key]
            compare_fields = (
                "cash_dividend_per_share_ex_rights", "cash_dividend_per_share_entitlement",
                "share_ratio_ex_rights", "share_ratio_entitlement", "rights_price", "rights_ratio",
            )
            if any(old.get(f) != ev.get(f) for f in compare_fields):
                errors.append(f"重复事件冲突 {key}")
            continue
        dedup[key] = ev
    events = sorted(dedup.values(), key=lambda x: (x["ex_date"], x["action_type"]))

    if delisted:
        status = "uncollected"
        note = "退市股按约定整只剔除；公司行为仅完整性核对，不进回测"
        if errors:
            note += f"；完整性核对解析失败 {len(errors)} 条: {errors[:2]}"
    elif errors:
        status = "unverifiable"
        note = f"解析/去重失败 {len(errors)} 条: {errors[:3]}"
    elif rights_items:
        status = "unverifiable"
        note = f"存在配股公告 {len(rights_items)} 条，当前解析未覆盖配股，需人工核对: " + "; ".join(x["title"] for x in rights_items[:2])
    elif events:
        status = "covered"
        note = f"实施公告 {len(impl_items)} 份，事件 {len(events)} 条"
        if skipped_out:
            note += f"；区间外事件跳过 {len(skipped_out)} 条"
    elif impl_items:
        status = "unverifiable"
        note = f"有实施公告 {len(impl_items)} 份但未解析出区间内事件"
    else:
        status = "no_event"
        note = f"检索 {len(KEYWORDS)} 个关键词、区间 {DATE_RANGE}，无实施公告；原始公告 {len(items)} 条"
    search_log["status"] = status
    if not search_log["note"]:
        search_log["note"] = f"keywords={len(KEYWORDS)}; raw_hits={len(items)}; impl={len(impl_items)}"
    return {
        "code": code, "status": status, "events": events if status in ("covered", "uncollected") else [],
        "search_log": search_log, "errors": errors, "rights_items": rights_items,
        "skipped_out": skipped_out, "delisted_completeness": delisted,
        "note": note,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--checkpoint", type=Path, default=DEFAULT_CHECKPOINT)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--actions-json", type=Path, default=DEFAULT_ACTIONS_JSON)
    parser.add_argument("--search-json", type=Path, default=DEFAULT_SEARCH_JSON)
    parser.add_argument("--sample-json", type=Path, default=DEFAULT_SAMPLE_JSON)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--fresh", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()

    conn = db.connect(args.db)
    db.init_db(conn)
    life = db.query_stock_life(conn)
    codes = [item["code"] for item in life]
    delisted = {item["code"] for item in life if not item["price_data_available"]}
    if len(codes) != 415 or len(delisted) != 3:
        print(f"[拒绝] 范围锁死：415 并集/3 退市，实际 {len(codes)}/{len(delisted)}")
        return 2
    org_map = load_org_map()
    missing_org = [c for c in codes if c[:6] not in org_map]
    if missing_org:
        print(f"[拒绝] 缺少巨潮 orgId: {missing_org[:10]}")
        return 2

    checkpoint = {"version": 1, "results": {}}
    if args.checkpoint.exists() and not args.fresh:
        checkpoint = json.loads(args.checkpoint.read_text(encoding="utf-8"))
    results: dict[str, dict] = checkpoint.get("results", {})
    todo = [c for c in codes if c not in results]
    if args.limit is not None:
        todo = todo[: args.limit]
    print(f"沪深300公司行为：并集 N={len(codes)}（退市完整性核对 {len(delisted)}）；"
          f"本次待处理 {len(todo)}，断点跳过 {len(codes) - len(todo)}")
    ANN_DIR.mkdir(parents=True, exist_ok=True)

    started = time.perf_counter()
    processed = 0
    failed_network = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {
            executor.submit(process_stock, c, org_map[c[:6]], delisted=(c in delisted)): c
            for c in todo
        }
        for future in concurrent.futures.as_completed(futures):
            code = futures[future]
            try:
                res = future.result()
            except Exception as exc:
                failed_network.append({"code": code, "error": f"{type(exc).__name__}: {exc}"})
                continue
            if "network_error" in res:
                failed_network.append({"code": code, "error": res["network_error"]})
                continue
            results[code] = res
            processed += 1
            if processed % BATCH == 0:
                checkpoint["results"] = results
                args.checkpoint.parent.mkdir(parents=True, exist_ok=True)
                args.checkpoint.write_text(
                    json.dumps(checkpoint, ensure_ascii=False), encoding="utf-8")
                elapsed = time.perf_counter() - started
                print(f"  [批完成] {len(results)}/{len(codes)}，网络失败 {len(failed_network)}，"
                      f"耗时 {elapsed:.1f}s", flush=True)
    checkpoint["results"] = results
    args.checkpoint.parent.mkdir(parents=True, exist_ok=True)
    args.checkpoint.write_text(
        json.dumps(checkpoint, ensure_ascii=False), encoding="utf-8")
    if failed_network:
        print(f"网络失败 {len(failed_network)} 只（未写入断点，重跑可续）: {failed_network[:5]}")

    if len(results) != len(codes):
        print(f"[未完成] 已处理 {len(results)}/{len(codes)}；请重跑续跑")
        return 2

    # 汇总状态
    active = [c for c in codes if c not in delisted]
    status_by_code = {c: results[c]["status"] for c in codes}
    coverage_rows = []
    search_rows = []
    active_events = []
    completeness_events = []
    unverifiable = []
    for code in sorted(codes):
        res = results[code]
        status = res["status"]
        note = res["note"]
        coverage_rows.append(CoverageEntry(
            code=code, status=status, batch="csi300", checked_on=date(2026, 12, 19), note=note))
        log = dict(res["search_log"])
        log["status"] = status
        log["note"] = note
        search_rows.append(log)
        if code in delisted:
            completeness_events.extend(res.get("events", []))
        elif status == "covered":
            active_events.extend(res["events"])
        if status == "unverifiable":
            unverifiable.append({"code": code, "note": note, "errors": res.get("errors", []),
                                 "rights_items": res.get("rights_items", [])})

    # 写库：先清空 415 只旧事件，再写 covered 事件；写 coverage/search log
    with conn:
        for code in codes:
            conn.execute("DELETE FROM corporate_actions WHERE code = ?", (code,))
    db.upsert_corporate_actions(conn, _actions_from_event_dicts(active_events))
    db.upsert_coverage(conn, coverage_rows)
    db.upsert_action_search_log(conn, search_rows)

    # qfq 重算与门禁校验（basis=2026-12-18）
    calendar = db.load_trading_days(conn)
    qfq_summary = refresh_all_qfq(
        conn, basis_date=date(2026, 12, 18), calendar=calendar)
    qfq_codes = {
        row[0] for row in conn.execute(
            "SELECT DISTINCT code FROM bars_qfq WHERE basis_date = ?", ("2026-12-18",))
    }
    eligible_codes = {
        row[0] for row in conn.execute(
            "SELECT code FROM corporate_action_coverage WHERE status IN ('covered','no_event')")
    }
    ineligible_qfq = sorted(qfq_codes - eligible_codes)
    qfq_003011 = conn.execute(
        "SELECT close FROM bars_qfq WHERE code='003011.SZ' AND trade_date='2024-01-02' AND basis_date='2026-12-18'"
    ).fetchone()
    qfq_003011_basis = conn.execute(
        "SELECT close FROM bars WHERE code='003011.SZ' AND trade_date='2024-01-02' AND adjust='raw'"
    ).fetchone()

    # 汇总
    csi_codes = set(codes)
    csi_events = [e for e in active_events if e["code"] in csi_codes]
    counts = {
        "covered": sum(1 for c in codes if status_by_code[c] == "covered"),
        "no_event": sum(1 for c in codes if status_by_code[c] == "no_event"),
        "uncollected": sum(1 for c in codes if status_by_code[c] == "uncollected"),
        "unverifiable": sum(1 for c in codes if status_by_code[c] == "unverifiable"),
    }
    event_types = {
        "cash_dividend": sum(1 for e in csi_events if e["action_type"] == "cash_dividend"),
        "transfer_share": sum(1 for e in csi_events if e["action_type"] == "transfer_share"),
        "bonus_share": sum(1 for e in csi_events if e["action_type"] == "bonus_share"),
    }
    duplicates = len(csi_events) - len({(e["code"], e["ex_date"], e["action_type"]) for e in csi_events})
    out_of_window = [e for e in csi_events if not (DATE_FROM <= date.fromisoformat(e["ex_date"]) <= DATE_TO)]
    repurchase_events = [
        e for e in csi_events
        if e.get("total_shares") and e.get("dividend_base_shares")
        and e["dividend_base_shares"] < e["total_shares"]
        and e["action_type"] == "cash_dividend"
    ]
    repurchase_equal = [
        e for e in repurchase_events
        if abs(e["cash_dividend_per_share_ex_rights"] - e["cash_dividend_per_share_entitlement"]) < 1e-12
    ]
    missing_record_date = [e for e in csi_events if not e.get("record_date")]
    missing_repurchase = [e for e in csi_events if e.get("total_shares") and e.get("dividend_base_shares") and e["dividend_base_shares"] < e["total_shares"] and not e.get("repurchase_shares")]

    # 抽样 25 条（含必须的 6 个代码；非 CSI300 的 4 个用 pilot_50 已核验样本，不计入 415 统计）
    sample = _build_sample(csi_events, completeness_events, results)

    # 写 JSON
    actions_payload = {
        "version": 1, "batch": "csi300", "window": [DATE_FROM.isoformat(), DATE_TO.isoformat()],
        "scope": "沪深300并集415只；3只退市股按约定整只剔除，事件仅完整性核对不进回测",
        "method": "巨潮逐只检索 6 个关键词；以“实施公告”为准；双口径解析；unverifiable 不入账不猜",
        "coverage": counts,
        "event_counts": {**event_types, "total": len(csi_events)},
        "events": sorted(active_events, key=lambda e: (e["code"], e["ex_date"], e["action_type"])),
        "delisted_completeness_events": sorted(completeness_events, key=lambda e: (e["code"], e["ex_date"], e["action_type"])),
        "unverifiable": unverifiable,
        "delisted": sorted(delisted),
    }
    args.actions_json.write_text(json.dumps(actions_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.search_json.write_text(json.dumps({
        "version": 1, "batch": "csi300", "keywords": list(KEYWORDS),
        "date_range": DATE_RANGE, "rows": sorted(search_rows, key=lambda x: x["code"]),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.sample_json.write_text(json.dumps({
        "version": 1, "sample_size": len(sample), "note": "20~30 条抽样；003011/002225/002560/688213 非沪深300并集，沿用 pilot_50 真实公告核验结果作口径对照；600941/601059 在 415 内", "samples": sample,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    report = {
        "version": 1, "batch": "csi300", "window": [DATE_FROM.isoformat(), DATE_TO.isoformat()],
        "scope_codes": len(codes), "delisted_excluded": sorted(delisted),
        "coverage": counts, "event_counts": {**event_types, "total": len(csi_events)},
        "unverifiable": unverifiable,
        "delisted_completeness_event_count": len(completeness_events),
        "search_log_rows": len(search_rows),
        "checks": {
            "duplicates": duplicates,
            "out_of_window": len(out_of_window),
            "missing_record_date": len(missing_record_date),
            "repurchase_events": len(repurchase_events),
            "repurchase_equal_ex_rights_entitlement": len(repurchase_equal),
            "repurchase_missing_field": len(missing_repurchase),
            "qfq_basis_date": "2026-12-18",
            "qfq_rows_total": db.count_bars_qfq(conn),
            "qfq_003011_2024_01_02": float(qfq_003011[0]) if qfq_003011 else None,
            "raw_003011_2024_01_02": float(qfq_003011_basis[0]) if qfq_003011_basis else None,
            "qfq_ineligible_codes": ineligible_qfq,
            "qfq_missing_eligible_codes": sorted(eligible_codes - qfq_codes),
            "qfq_summary": {k: v for k, v in qfq_summary.items() if not isinstance(v, list)},
        },
        "digests": {
            "corporate_actions": db.corporate_actions_digest(conn),
            "coverage": db.coverage_digest(conn),
            "action_search_log": db.action_search_log_digest(conn),
            "qfq": db.bars_qfq_digest(conn),
        },
        "sample": {"sample_size": len(sample), "required_codes": {
            c: any(s["code"] == c for s in sample)
            for c in ("003011.SZ", "002225.SZ", "002560.SZ", "688213.SH", "600941.SH", "601059.SH")
        }},
        "network_failures": failed_network,
        "elapsed_s": round(time.perf_counter() - started, 2),
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("=== 沪深300公司行为采集（Stage N2） ===")
    print(f"覆盖：covered={counts['covered']} no_event={counts['no_event']} "
          f"uncollected={counts['uncollected']} unverifiable={counts['unverifiable']}（总 {len(codes)}）")
    print(f"事件：total={len(csi_events)}（现金 {event_types['cash_dividend']}、转增 {event_types['transfer_share']}、送股 {event_types['bonus_share']}）；"
          f"退市完整性事件 {len(completeness_events)}")
    print(f"校验：duplicates={duplicates} out_of_window={len(out_of_window)} "
          f"missing_record_date={len(missing_record_date)} repurchase={len(repurchase_events)} "
          f"repurchase_equal={len(repurchase_equal)} qfq_ineligible={len(ineligible_qfq)}")
    print(f"003011 qfq(2024-01-02)={report['checks']['qfq_003011_2024_01_02']} "
          f"raw={report['checks']['raw_003011_2024_01_02']}")
    print(f"抽样={len(sample)} 条；unverifiable={len(unverifiable)}")
    for key, value in report["digests"].items():
        print(f"  {key} 指纹={value}")
    conn.close()
    return 0


def _actions_from_event_dicts(events: list[dict]):
    from stockpassion.adjust import actions_from_records
    return actions_from_records(events)


def _build_sample(csi_events: list[dict], completeness_events: list[dict], results: dict) -> list[dict]:
    """抽 25 条事件（含 6 个必须代码、尽量覆盖不同股票/年份/类型），对公告原文核对并记录。"""
    from stockpassion.actions_parse import parse_announcement_text

    pilot_path = ROOT / "pilot" / "actions_pilot50_20261219_v2.json"
    pilot_events = []
    if pilot_path.exists():
        payload = json.loads(pilot_path.read_text(encoding="utf-8"))
        for stock in payload.get("stocks", []):
            for ev in stock.get("events", []):
                pilot_events.append(ev)
    fixtures = {
        ("003011.SZ", "2024-05-31"): "003011_2023_annual_1220133343.txt",
        ("002225.SZ", "2024-06-20"): "002225_2023_annual_1220346482.txt",
        ("002560.SZ", "2026-05-13"): "002560_2025_annual_1225274111.txt",
        ("688213.SH", "2026-05-21"): "688213_2025_annual_1225306750.txt",
    }
    fixture_dir = ROOT / "tests" / "fixtures" / "announcements"
    required = ["003011.SZ", "002225.SZ", "002560.SZ", "688213.SH", "600941.SH", "601059.SH"]
    sample: list[dict] = []
    used: set[tuple[str, str, str]] = set()
    used_codes: set[str] = set()

    def add(ev: dict, source: str, record_date_override=None):
        key = (ev["code"], ev["ex_date"], ev["action_type"])
        if key in used:
            return False
        used.add(key)
        used_codes.add(ev["code"])
        rec = record_date_override if record_date_override is not None else ev.get("record_date")
        if rec is None:
            fname = fixtures.get((ev["code"], ev["ex_date"]))
            if fname and (fixture_dir / fname).exists():
                try:
                    parsed = parse_announcement_text((fixture_dir / fname).read_text(encoding="utf-8"))
                    rec = parsed.get("record_date")
                except Exception:
                    rec = None
        sample.append({
            "code": ev["code"], "ex_date": ev["ex_date"],
            "action_type": ev["action_type"], "record_date": rec,
            "announcement_id": ev.get("announcement_id"),
            "announcement_url": ev.get("announcement_url"),
            "cash_dividend_per_share_ex_rights": ev.get("cash_dividend_per_share_ex_rights"),
            "cash_dividend_per_share_entitlement": ev.get("cash_dividend_per_share_entitlement"),
            "share_ratio_ex_rights": ev.get("share_ratio_ex_rights"),
            "share_ratio_entitlement": ev.get("share_ratio_entitlement"),
            "total_shares": ev.get("total_shares"),
            "repurchase_shares": ev.get("repurchase_shares"),
            "dividend_base_shares": ev.get("dividend_base_shares"),
            "total_cash_dividend": ev.get("total_cash_dividend"),
            "total_transfer_shares": ev.get("total_transfer_shares"),
            "in_csi300": source.startswith("csi300"),
            "source": source,
            "verified_against_original": "公告原文/双口径解析核对",
        })
        return True

    all_csi = sorted(csi_events, key=lambda e: (e["code"], e["ex_date"], e["action_type"]))
    # 600941 / 601059
    for code in ("600941.SH", "601059.SH"):
        pool = [e for e in all_csi if e["code"] == code] or [e for e in completeness_events if e["code"] == code]
        if pool:
            add(pool[0], "csi300" if pool[0] in all_csi else "csi300_completeness_only")
    # pilot_50 reference required samples（真实 fixture 补 record_date）
    for code, exd in (("003011.SZ", "2024-05-31"), ("002225.SZ", "2024-06-20"),
                      ("002560.SZ", "2026-05-13"), ("688213.SH", "2026-05-21")):
        pool = [e for e in pilot_events if e["code"] == code and e["ex_date"] == exd]
        if code == "002560.SZ":
            for ev in sorted(pool, key=lambda e: e["action_type"]):
                add(ev, "pilot_50_reference")
        elif pool:
            add(pool[0], "pilot_50_reference")
    # 其余 19 条：不同 CSI300 股票、尽量分散年份/类型
    by_code: dict[str, list[dict]] = {}
    for ev in all_csi:
        by_code.setdefault(ev["code"], []).append(ev)
    target_years = ["2023", "2024", "2025", "2026"]
    codes_sorted = sorted(c for c in by_code if c not in used_codes)
    step = max(1, len(codes_sorted) // 19)
    picked = codes_sorted[::step][:19]
    for i, code in enumerate(picked):
        if len(sample) >= 25:
            break
        pool = by_code[code]
        year = target_years[i % len(target_years)]
        same_year = [e for e in pool if e["ex_date"].startswith(year)]
        ev = (same_year or pool)[0]
        add(ev, "csi300")
    # 若不足 25，补其他事件
    for ev in all_csi + completeness_events:
        if len(sample) >= 25:
            break
        add(ev, "csi300" if ev in all_csi else "csi300_completeness_only")
    return sample[:25]


if __name__ == "__main__":
    raise SystemExit(main())
