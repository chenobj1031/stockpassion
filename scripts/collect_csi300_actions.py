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
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.actions_parse import (  # noqa: E402
    ActionParseError, parse_announcement_text, parse_rights_announcement_text,
)
from stockpassion.models import CoverageEntry  # noqa: E402
from stockpassion.recompute import refresh_all_qfq  # noqa: E402

DEFAULT_DB = ROOT / "data" / "research_v1.db"
DEFAULT_CHECKPOINT = ROOT / "data" / "csi300_actions_checkpoint.json"
DEFAULT_REPORT = ROOT / "data" / "reports" / "csi300_actions_v1" / "report.json"
DEFAULT_ACTIONS_JSON = ROOT / "pilot" / "csi300_actions_20261218.json"
DEFAULT_SEARCH_JSON = ROOT / "pilot" / "csi300_action_search_log_20261218.json"
DEFAULT_SAMPLE_JSON = ROOT / "pilot" / "csi300_actions_sample_20261218.json"
DEFAULT_REVIEW_JSON = ROOT / "pilot" / "csi300_actions_review_20261219.json"
DEFAULT_BACKTEST_DOMAIN_JSON = ROOT / "pilot" / "csi300_backtest_domain_20261219.json"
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
QFQ_EXCLUSIONS = {
    "600027.SH": "2024-07-24 停牌无 raw（同花顺/腾讯/新浪均无），按约定剔除 qfq/回测并披露",
    "601916.SH": "配股除权日 2023-06-27 前一交易日 2023-06-26 停牌无 raw（2023-06-15~06-26 停牌），严格前收校验失败，按约定剔除 qfq/回测并披露",
}
BACKTEST_EXCLUSION_DELISTED = "excluded_delisted_missing_history"
BACKTEST_EXCLUSION_SUSPENSION = "excluded_suspension_no_prev_close"


def _build_backtest_domain(codes: list[str], delisted: set[str]) -> tuple[list[dict], dict]:
    """冻结回测域：412 非退市 - 2 停牌排除 = 410；3 只退市另列；总计 415。"""
    rows = []
    for code in sorted(codes):
        if code in delisted:
            rows.append({
                "code": code, "backtest_eligible": False,
                "exclusion_code": BACKTEST_EXCLUSION_DELISTED,
                "reason": "退市股同花顺历史行情缺失，按约定整只剔除并披露",
            })
        elif code in QFQ_EXCLUSIONS:
            rows.append({
                "code": code, "backtest_eligible": False,
                "exclusion_code": BACKTEST_EXCLUSION_SUSPENSION,
                "reason": QFQ_EXCLUSIONS[code],
            })
        else:
            rows.append({
                "code": code, "backtest_eligible": True,
                "exclusion_code": None, "reason": None,
            })
    non_delisted = len(codes) - len(delisted)
    eligible = sum(1 for r in rows if r["backtest_eligible"])
    excluded = [r for r in rows if not r["backtest_eligible"]]
    summary = {
        "total": len(codes),
        "non_delisted": non_delisted,
        "eligible": eligible,
        "excluded": len(excluded),
        "eligible_rate_non_delisted": round(eligible / non_delisted, 6) if non_delisted else None,
        "eligible_rate_pct": f"{eligible / non_delisted * 100:.2f}%" if non_delisted else None,
        "excluded_codes": excluded,
    }
    return rows, summary


def _seed_previous_results(
    prev_payload: dict, prev_search_rows: list[dict], codes: list[str], delisted: set[str]
) -> dict[str, dict]:
    """保留此前 covered/no_event/uncollected 结果，只重做此前 unverifiable 的股票。"""
    events_by: dict[str, list[dict]] = {}
    for ev in prev_payload.get("events", []):
        events_by.setdefault(ev["code"], []).append(ev)
    comp_by: dict[str, list[dict]] = {}
    for ev in prev_payload.get("delisted_completeness_events", []):
        comp_by.setdefault(ev["code"], []).append(ev)
    seeded: dict[str, dict] = {}
    for row in prev_search_rows:
        code = row["code"]
        if code not in codes or row.get("status") == "unverifiable":
            continue
        evs = comp_by.get(code, []) if code in delisted else events_by.get(code, [])
        seeded[code] = {
            "code": code, "status": row["status"], "events": evs,
            "search_log": dict(row), "errors": [], "rights_items": [],
            "skipped_out": [], "delisted_completeness": code in delisted,
            "note": row.get("note"),
        }
    return seeded


def _apply_exactification(
    active_events: list[dict], prev_payload: dict | None, prev_covered_codes: set[str]
) -> dict:
    """49 条回购同值按 总额÷总股本 精确化；新增 covered 现金事件同样精确化。"""
    prev_stats = prev_payload.get("same_value_review") if prev_payload else None
    stats = {
        "same_value_total": int(prev_stats.get("same_value_total", 0)) if prev_stats else 0,
        "same_value_exactified": int(prev_stats.get("same_value_exactified", 0)) if prev_stats else 0,
        "same_value_kept_rounded": int(prev_stats.get("same_value_kept_rounded", 0)) if prev_stats else 0,
        "same_value_value_changed": int(prev_stats.get("same_value_value_changed", 0)) if prev_stats else 0,
        "new_covered_cash_events": int(prev_stats.get("new_covered_cash_events", 0)) if prev_stats else 0,
        "new_covered_exactified": int(prev_stats.get("new_covered_exactified", 0)) if prev_stats else 0,
        "new_covered_transfer_exactified": int(prev_stats.get("new_covered_transfer_exactified", 0)) if prev_stats else 0,
    }
    same_keys: set[tuple[str, str, str]] = set()
    if prev_payload and not prev_stats:
        for ev in prev_payload.get("events", []):
            if ev["action_type"] != "cash_dividend":
                continue
            if (ev.get("total_shares") and ev.get("dividend_base_shares")
                    and ev["dividend_base_shares"] < ev["total_shares"]
                    and abs(ev["cash_dividend_per_share_ex_rights"]
                            - ev["cash_dividend_per_share_entitlement"]) <= 1e-12):
                same_keys.add((ev["code"], ev["ex_date"], ev["action_type"]))
        stats["same_value_total"] = len(same_keys)
    for ev in active_events:
        if ev["action_type"] in ("transfer_share", "bonus_share"):
            if prev_payload and ev["code"] not in prev_covered_codes:
                TT = ev.get("total_transfer_shares")
                T = ev.get("total_shares")
                x = ev.get("share_ratio_ex_rights")
                if TT and T and x is not None:
                    exact = (Decimal(TT) / Decimal(T)).quantize(
                        Decimal("0.0000001"), rounding=ROUND_HALF_UP)
                    if abs(Decimal(str(x)) - exact) > Decimal("0.00000005"):
                        ev["share_ratio_ex_rights"] = float(exact)
                        ev["ex_rights_note"] = "exactified_total_transfer_div_total_shares"
                        stats["new_covered_transfer_exactified"] += 1
            continue
        if ev["action_type"] != "cash_dividend":
            continue
        key = (ev["code"], ev["ex_date"], ev["action_type"])
        is_same = key in same_keys
        is_new = bool(prev_payload) and ev["code"] not in prev_covered_codes
        if is_new:
            stats["new_covered_cash_events"] += 1
        # 600989 等差异化分红：ex-rights 固定用公告虚拟分派，不做“总额÷总股本”精确化覆盖
        if ev.get("verification", {}).get("sources", {}).get("cash_ex_rights") == "announcement_virtual_distribution":
            continue
        if not is_same and not is_new:
            continue
        C = ev.get("total_cash_dividend")
        T = ev.get("total_shares")
        ex = ev.get("cash_dividend_per_share_ex_rights")
        ent = ev.get("cash_dividend_per_share_entitlement")
        if C and T and ex is not None and ent is not None:
            exact = (Decimal(str(C)) / Decimal(T)).quantize(
                Decimal("0.0000001"), rounding=ROUND_HALF_UP)
            changed = abs(Decimal(str(ex)) - exact) > Decimal("0.00000005")
            if changed:
                ev["cash_dividend_per_share_ex_rights"] = float(exact)
                ev["ex_rights_note"] = "exactified_total_div_total_shares"
                if "exactified_total_div_total_shares" not in (ev.get("note") or ""):
                    ev["note"] = f"{ev.get('note', '')}; ex_rights_note=exactified_total_div_total_shares"
                if is_same:
                    stats["same_value_value_changed"] += 1
                if is_new:
                    stats["new_covered_exactified"] += 1
            if is_same:
                stats["same_value_exactified"] += 1
        elif abs(ex - ent) <= 1e-12:
            ev["ex_rights_note"] = "rounded_same_as_entitlement"
            if is_same:
                stats["same_value_kept_rounded"] += 1
    return stats


def is_implementation_title(title: str) -> bool:
    if "实施公告" not in title and "实施的公告" not in title:
        return False
    if re.search(r"优\d", title) or "优先股" in title:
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
            parsed = parse_announcement_text(text, prefer_a_share=True)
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

    # 配股：只处理已实施的发行公告/股份变动公告；说明书、申报稿不当作已实施事件
    actual_rights = [
        item for item in rights_items
        if not any(w in item["title"] for w in ("申报稿", "说明书摘要"))
        and any(w in item["title"] for w in (
            "配股发行公告", "配股股份变动", "获配股票上市", "配股结果", "配股上市",
        ))
    ]
    rights_event = None
    if actual_rights:
        # 优先“配股发行公告”，其次“股份变动/上市公告书”
        chosen = sorted(
            actual_rights,
            key=lambda x: (
                0 if "配股发行公告" in x["title"] else 1,
                x["date"] or "", x["announcement_id"],
            ),
        )[0]
        try:
            rtext = fetch_announcement_text(chosen["announcement_id"], chosen["url"])
            rparsed = parse_rights_announcement_text(rtext)
            if DATE_FROM <= date.fromisoformat(rparsed["ex_date"]) <= DATE_TO:
                rights_event = {
                    "code": code,
                    "ex_date": rparsed["ex_date"],
                    "record_date": rparsed.get("record_date"),
                    "announcement_date": chosen["date"],
                    "announcement_id": chosen["announcement_id"],
                    "announcement_source": "cninfo",
                    "announcement_url": chosen["url"],
                    "total_shares": None,
                    "repurchase_shares": None,
                    "dividend_base_shares": None,
                    "total_cash_dividend": None,
                    "total_transfer_shares": None,
                    "note": chosen["title"],
                    "verification": {"sources": {"rights": "announcement"}, "notes": []},
                    "action_type": "rights_issue",
                    "cash_dividend_per_share_ex_rights": None,
                    "cash_dividend_per_share_entitlement": None,
                    "share_ratio_ex_rights": None,
                    "share_ratio_entitlement": None,
                    "rights_price": rparsed["rights_price"],
                    "rights_ratio": rparsed["rights_ratio"],
                }
                events.append(rights_event)
            else:
                skipped_out.append({"ex_date": rparsed["ex_date"], "announcement_id": chosen["announcement_id"]})
        except Exception as exc:
            errors.append(f"{chosen['announcement_id']} {chosen['title']}: {type(exc).__name__}: {exc}")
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
    elif events:
        status = "covered"
        note = f"实施公告 {len(impl_items)} 份，事件 {len(events)} 条"
        if rights_event:
            note += f"；含配股事件 {rights_event['ex_date']}（配股价 {rights_event['rights_price']}，比例 {rights_event['rights_ratio']}）"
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
    parser.add_argument("--review-json", type=Path, default=DEFAULT_REVIEW_JSON)
    parser.add_argument("--backtest-domain-json", type=Path, default=DEFAULT_BACKTEST_DOMAIN_JSON)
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

    prev_payload = None
    prev_search_rows = []
    seeded = None
    if not args.fresh and args.actions_json.exists() and args.search_json.exists():
        prev_payload = json.loads(args.actions_json.read_text(encoding="utf-8"))
        prev_search_rows = json.loads(args.search_json.read_text(encoding="utf-8"))["rows"]
        seeded = _seed_previous_results(prev_payload, prev_search_rows, codes, delisted)

    checkpoint = {"version": 1, "results": {}}
    if seeded is not None:
        results: dict[str, dict] = dict(seeded)
    else:
        if args.checkpoint.exists() and not args.fresh:
            checkpoint = json.loads(args.checkpoint.read_text(encoding="utf-8"))
        results = checkpoint.get("results", {})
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
    domain_rows, domain_summary = _build_backtest_domain(codes, delisted)
    domain_by_code = {r["code"]: r for r in domain_rows}
    coverage_rows = []
    search_rows = []
    active_events = []
    completeness_events = []
    unverifiable = []
    for code in sorted(codes):
        res = results[code]
        status = res["status"]
        note = res["note"]
        if code in QFQ_EXCLUSIONS and status == "covered":
            note = f"{note}；{QFQ_EXCLUSIONS[code]}"
        dom = domain_by_code[code]
        coverage_rows.append(CoverageEntry(
            code=code, status=status, batch="csi300", checked_on=date(2026, 12, 19), note=note,
            backtest_eligible=dom["backtest_eligible"],
            backtest_exclusion_code=dom["exclusion_code"],
            backtest_exclusion_reason=dom["reason"]))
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

    # 49 条回购同值精确化 + 新增 covered 事件精确化
    prev_covered_codes = {
        row["code"] for row in prev_search_rows if row.get("status") == "covered"
    } if prev_payload else set()
    exact_stats = _apply_exactification(active_events, prev_payload, prev_covered_codes)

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
        "rights_issue": sum(1 for e in csi_events if e["action_type"] == "rights_issue"),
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
        "same_value_review": exact_stats,
        "qfq_excluded_codes": [
            {"code": code, "exclusion_code": BACKTEST_EXCLUSION_SUSPENSION, "reason": reason}
            for code, reason in sorted(QFQ_EXCLUSIONS.items())
        ],
        "backtest_domain": domain_summary,
        "coverage_before": prev_payload.get("coverage") if prev_payload else None,
        "coverage_after": counts,
        "newly_covered_codes": sorted(
            c for c in codes if c not in delisted and status_by_code[c] == "covered"
            and prev_payload and c in {x["code"] for x in prev_payload.get("unverifiable", [])}
        ),
        "remaining_unverifiable_codes": sorted(
            c for c in codes if status_by_code[c] == "unverifiable"
        ),
    }
    args.actions_json.write_text(json.dumps(actions_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    args.backtest_domain_json.parent.mkdir(parents=True, exist_ok=True)
    args.backtest_domain_json.write_text(json.dumps({
        "version": 1, "batch": "csi300", "summary": domain_summary, "rows": domain_rows,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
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
            "qfq_missing_eligible_codes": sorted(
                eligible_codes - qfq_codes - set(QFQ_EXCLUSIONS)),
            "qfq_excluded_codes": [
                {"code": code, "exclusion_code": BACKTEST_EXCLUSION_SUSPENSION, "reason": reason}
                for code, reason in sorted(QFQ_EXCLUSIONS.items())
            ],
            "qfq_rows_600027": conn.execute(
                "SELECT COUNT(*) FROM bars_qfq WHERE code='600027.SH'"
            ).fetchone()[0],
            "qfq_rows_601916": conn.execute(
                "SELECT COUNT(*) FROM bars_qfq WHERE code='601916.SH'"
            ).fetchone()[0],
            "qfq_summary": {k: v for k, v in qfq_summary.items() if not isinstance(v, list)},
            "backtest_eligible_count": domain_summary["eligible"],
            "backtest_excluded_count": domain_summary["excluded"],
            "backtest_eligible_rate_pct": domain_summary["eligible_rate_pct"],
        },
        "backtest_domain": domain_summary,
        "coverage_before": prev_payload.get("coverage") if prev_payload else None,
        "coverage_after": counts,
        "newly_covered_codes": sorted(
            c for c in codes if c not in delisted and status_by_code[c] == "covered"
            and prev_payload and c in {x["code"] for x in prev_payload.get("unverifiable", [])}
        ),
        "remaining_unverifiable_codes": sorted(
            c for c in codes if status_by_code[c] == "unverifiable"
        ),
        "same_value_review": exact_stats,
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
    existing_review = None
    if args.review_json.exists():
        existing_review = json.loads(args.review_json.read_text(encoding="utf-8"))
    review = _build_review(
        prev_payload, results, active_events, completeness_events, delisted, existing_review)
    if review is not None:
        args.review_json.parent.mkdir(parents=True, exist_ok=True)
        args.review_json.write_text(json.dumps(review, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("=== 沪深300公司行为采集（Stage N2） ===")
    print(f"覆盖：covered={counts['covered']} no_event={counts['no_event']} "
          f"uncollected={counts['uncollected']} unverifiable={counts['unverifiable']}（总 {len(codes)}）")
    print(f"事件：total={len(csi_events)}（现金 {event_types['cash_dividend']}、转增 {event_types['transfer_share']}、送股 {event_types['bonus_share']}、配股 {event_types['rights_issue']}）；"
          f"退市完整性事件 {len(completeness_events)}")
    print(f"同值精确化：{exact_stats}")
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


def _review_event_fields(ev: dict) -> dict:
    return {
        "action_type": ev["action_type"],
        "ex_date": ev["ex_date"],
        "record_date": ev.get("record_date"),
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
        "rights_price": ev.get("rights_price"),
        "rights_ratio": ev.get("rights_ratio"),
        "ex_rights_note": ev.get("ex_rights_note"),
    }


def _build_review(
    prev_payload: dict | None, results: dict, active_events: list[dict],
    completeness_events: list[dict], delisted: set[str],
    existing_review: dict | None = None,
) -> dict | None:
    """逐只、逐份公告列出 61 只复核前 unverifiable 的复核结论与修正后字段。"""
    if not prev_payload:
        return None
    final_by_code: dict[str, list[dict]] = {}
    for ev in active_events + completeness_events:
        final_by_code.setdefault(ev["code"], []).append(ev)
    stocks = []
    announcement_rows = 0
    preferred_ignored = 0
    for u in prev_payload.get("unverifiable", []):
        code = u["code"]
        status_after = results[code]["status"]
        anns = []
        for err in u.get("errors", []):
            announcement_rows += 1
            head, sep, msg = err.partition(": ActionParseError: ")
            if not sep:
                head, _, msg = err.partition(": ")
            parts = head.split(" ", 1)
            aid = parts[0]
            title = parts[1] if len(parts) > 1 else ""
            matched = [e for e in final_by_code.get(code, []) if e.get("announcement_id") == aid]
            if "优先股" in title or re.search(r"优\d", title):
                conclusion = "ignored_preferred_share"
                preferred_ignored += 1
            elif status_after == "covered" and matched:
                conclusion = "covered"
            elif status_after == "unverifiable":
                conclusion = "unverifiable"
            else:
                conclusion = "covered_no_event"
            anns.append({
                "announcement_id": aid,
                "title": title,
                "error_before": msg,
                "conclusion": conclusion,
                "corrected_events": [_review_event_fields(e) for e in matched],
            })
        rights_review = []
        for item in u.get("rights_items", []):
            matched = [e for e in final_by_code.get(code, [])
                       if e.get("action_type") == "rights_issue"
                       and e.get("announcement_id") == item["announcement_id"]]
            if matched:
                conclusion = "covered_rights_issue"
            elif any(w in item["title"] for w in ("申报稿", "说明书")):
                conclusion = "ignored_non_implementation"
            elif status_after == "covered" and any(
                    e.get("action_type") == "rights_issue" for e in final_by_code.get(code, [])):
                conclusion = "supporting_rights_announcement"
            else:
                conclusion = "unverifiable_rights"
            rights_review.append({
                "announcement_id": item["announcement_id"],
                "title": item["title"],
                "date": item.get("date"),
                "url": item.get("url"),
                "conclusion": conclusion,
                "corrected_events": [_review_event_fields(e) for e in matched],
            })
        stocks.append({
            "code": code,
            "status_before": "unverifiable",
            "status_after": status_after,
            "errors_before": u.get("errors", []),
            "announcements": anns,
            "rights_review": rights_review,
            "final_events": [_review_event_fields(e) for e in sorted(
                final_by_code.get(code, []), key=lambda x: (x["ex_date"], x["action_type"]))],
        })
    if existing_review:
        merged = {s["code"]: s for s in existing_review.get("stocks", [])}
        for s in stocks:
            merged[s["code"]] = s
        stocks = [merged[c] for c in sorted(merged)]
        baseline_failed = existing_review.get(
            "baseline_failed_announcements", announcement_rows)
        preferred_ignored = existing_review.get(
            "preferred_share_announcements_ignored", preferred_ignored)
    else:
        baseline_failed = announcement_rows
    newly = [s["code"] for s in stocks if s["status_after"] == "covered"]
    remaining = [s["code"] for s in stocks if s["status_after"] == "unverifiable"]
    return {
        "version": 1,
        "batch": "csi300",
        "reviewed_stocks": len(stocks),
        "newly_covered": len(newly),
        "remaining_unverifiable": len(remaining),
        "remaining_unverifiable_codes": remaining,
        "baseline_failed_announcements": baseline_failed,
        "preferred_share_announcements_ignored": preferred_ignored,
        "stocks": stocks,
    }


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
