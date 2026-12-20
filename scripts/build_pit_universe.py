"""构建 PIT 股票池 data/pit.db（只读 raw 库，不修改 raw 库）。

流程：
1. 当前池：data/universe_snapshot_20261220.csv 中沪深 A 5,222 只（排除北交所）；
2. 退市池：巨潮 stockList（含历史退市 A 股）减当前池，按巨潮终止上市公告筛出
   2021-01-01 ~ 2026-12-20 退市的股票，解析摘牌日；
3. 上市日：东财 F10 公司概况（CompanySurvey）为主，缺字段时用东财数据中心
   RPT_F10_BASIC_ORGINFO，再退新浪公司资料；都查不到写 NULL 并标“查不到”；
4. ST/风险警示：对全市场逐只检索巨潮“风险警示”公告，命中的下载 PDF 解析实施/
   撤销生效日，按 [start_date, end_date) 闭合为区间；退市时仍未撤销的区间以退市日闭合；
5. 写 data/pit.db（stock_life / risk_status），打印行数、覆盖数、缺口。

运行期缓存与报告落 data/pit_cache/、data/reports/（均不入库）。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import gzip
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion.pit import parsers, store  # noqa: E402

SNAPSHOT = ROOT / "data" / "universe_snapshot_20261220.csv"
RAW_DB = ROOT / "data" / "stockpassion.db"
PIT_DB = ROOT / "data" / "pit.db"
DEFAULT_CACHE = ROOT / "data" / "pit_cache"
REPORT_JSON = ROOT / "data" / "reports" / "pit_universe_v1_report.json"

CNINFO_STOCK_LIST = "https://www.cninfo.com.cn/new/data/szse_stock.json"
CNINFO_QUERY = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
EASTMONEY_SURVEY = "https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax"
EASTMONEY_DATACENTER = "https://datacenter-web.eastmoney.com/api/data/v1/get"
SINA_CORP_INFO = "https://vip.stock.finance.sina.com.cn/corp/go.php/vCI_CorpInfo/stockid/{code}.phtml"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
CN_TZ = timezone(timedelta(hours=8))
DATE_FROM = "2021-01-01"
DATE_TO = "2026-12-20"
ST_SEARCH_FROM = "1990-01-01"

TERM_EXCLUDE = (
    "可能", "风险提示", "申请", "方案", "财务顾问", "法律意见", "核查", "保荐",
    "问询", "回复", "事先告知", "听证", "终止上市审核", "停牌", "距离", "余", "更正",
)


def log(message: str) -> None:
    print(message, flush=True)


def http_json(url: str, data: bytes | None = None, *, tries: int = 8, timeout: int = 30) -> dict:
    last: Exception | None = None
    headers = {"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "gzip", "Referer": "https://www.cninfo.com.cn/"}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as exc:  # 网络/403/JSON 统一重试
            last = exc
            code = getattr(exc, "code", None)
            time.sleep((0.8 + 0.4 * attempt) if code in (403, 429) else 0.3 * (attempt + 1))
    raise RuntimeError(f"HTTP/JSON 失败 {url}: {last!r}")


def query_cninfo(code: str, org_id: str, keyword: str, date_from: str, date_to: str,
                 *, max_pages: int = 15) -> list[dict]:
    column, plate = ("sse", "sh") if code.startswith("6") else ("szse", "sz")
    items: list[dict] = []
    page = 1
    while page <= max_pages:
        body = urllib.parse.urlencode({
            "pageNum": page, "pageSize": 30, "column": column,
            "tabName": "fulltext", "plate": plate,
            "stock": f"{code},{org_id}", "searchkey": keyword,
            "secDate": "", "tdate": "", "type": "", "category": "",
            "trade": "", "seDate": f"{date_from}~{date_to}",
        }).encode()
        payload = http_json(CNINFO_QUERY, body)
        for item in payload.get("announcements") or []:
            ts = item.get("announcementTime")
            day = datetime.fromtimestamp(int(ts) / 1000, tz=CN_TZ).date().isoformat() if ts else None
            items.append({
                "announcement_id": str(item.get("announcementId")),
                "title": (item.get("announcementTitle") or "").strip(),
                "date": day,
                "url": "https://static.cninfo.com.cn/" + (item.get("adjunctUrl") or ""),
            })
        if not payload.get("hasMore"):
            break
        page += 1
        time.sleep(0.08)
    return items


def load_or_fetch_stock_list(cache: Path) -> dict[str, dict]:
    path = cache / "cninfo_stock.json"
    if path.exists():
        payload = json.loads(path.read_text(encoding="utf-8"))
    else:
        payload = http_json(CNINFO_STOCK_LIST)
        cache.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return {
        str(row["code"]): row
        for row in payload.get("stockList", [])
        if row.get("code") and row.get("orgId")
    }


def pdf_text(code: str, ann: dict, cache: Path) -> str:
    ann_dir = cache / "ann"
    ann_dir.mkdir(parents=True, exist_ok=True)
    txt_path = ann_dir / f"{code}_{ann['announcement_id']}.txt"
    if txt_path.exists() and txt_path.stat().st_size > 0:
        return txt_path.read_text(encoding="utf-8", errors="replace")
    pdf_path = ann_dir / f"{code}_{ann['announcement_id']}.pdf"
    headers = {"User-Agent": UA, "Accept": "*/*", "Referer": "https://www.cninfo.com.cn/"}
    last: Exception | None = None
    for attempt in range(5):
        try:
            req = urllib.request.Request(ann["url"], headers=headers)
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = resp.read()
            if len(data) < 500:
                raise RuntimeError(f"PDF 过小({len(data)} bytes)")
            pdf_path.write_bytes(data)
            break
        except Exception as exc:
            last = exc
            time.sleep(0.6 * (attempt + 1))
    else:
        raise RuntimeError(f"公告下载失败 {ann['url']}: {last!r}")
    try:
        result = subprocess.run(
            ["pdftotext", "-layout", str(pdf_path), str(txt_path)],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode != 0 or not txt_path.exists():
            raise RuntimeError(f"pdftotext 失败 {ann['announcement_id']}: {result.stderr[:120]}")
    finally:
        pdf_path.unlink(missing_ok=True)
    return txt_path.read_text(encoding="utf-8", errors="replace")


def is_termination_title(title: str) -> bool:
    if any(word in title for word in TERM_EXCLUDE):
        return False
    return ("终止上市" in title) or ("摘牌" in title)


def _ann_preference(ann: dict) -> tuple[int, str]:
    title = ann["title"]
    score = 0
    if "摘牌" in title:
        score += 5
    if "终止上市的公告" in title or "终止上市公告" in title:
        score += 3
    if "决定" in title:
        score += 1
    return (score, str(ann.get("date") or ""))


def search_delisted(candidates: list[str], cninfo: dict[str, dict], cache: Path) -> dict[str, dict]:
    search_path = cache / "search" / "delist.json"
    search_path.parent.mkdir(parents=True, exist_ok=True)
    if search_path.exists():
        loaded = json.loads(search_path.read_text(encoding="utf-8"))
        for value in loaded.values():
            for item in value.get("items") or []:
                if "announcement_id" not in item:
                    item["announcement_id"] = str(item.get("id"))
        return loaded

    def work(code: str):
        try:
            items = query_cninfo(code, cninfo[code]["orgId"], "终止上市", "1990-01-01", DATE_TO)
            return code, {"name": cninfo[code]["zwjc"], "items": items, "error": None}
        except Exception as exc:
            return code, {"name": cninfo[code]["zwjc"], "items": [], "error": str(exc)}

    out: dict[str, dict] = {}
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        for code, res in ex.map(work, candidates):
            out[code] = res
    log(f"  终止上市公告检索 {len(out)} 只，用时 {time.time() - t0:.1f}s")
    search_path.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def search_extra_zhaipai(code: str, cninfo: dict[str, dict], cache: Path) -> list[dict]:
    extra_path = cache / "search" / "delist_zhaipai.json"
    extra_path.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(extra_path.read_text(encoding="utf-8")) if extra_path.exists() else {}
    if code in data:
        return data[code]
    try:
        items = query_cninfo(code, cninfo[code]["orgId"], "摘牌", "2019-01-01", DATE_TO)
    except Exception:
        items = []
    data[code] = items
    extra_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return items


def next_trading_day(raw_conn: sqlite3.Connection, day: str) -> str | None:
    row = raw_conn.execute(
        "SELECT day FROM trading_days WHERE day > ? ORDER BY day LIMIT 1", (day,)
    ).fetchone()
    return row[0] if row else None


def parse_last_trading_day(text: str) -> str | None:
    return parsers.parse_last_trading_day(text)


def resolve_delisted(candidates: list[str], cninfo: dict[str, dict], cache: Path,
                     raw_conn: sqlite3.Connection, search: dict[str, dict]) -> tuple[dict, dict]:
    delisted: dict[str, dict] = {}
    excluded: dict[str, dict] = {}
    for code in candidates:
        entry = search.get(code) or {"name": cninfo[code]["zwjc"], "items": [], "error": None}
        items = entry.get("items") or []
        term_items = [x for x in items if is_termination_title(x["title"]) and x.get("date")]
        if not term_items:
            excluded[code] = {"name": entry.get("name"), "reason": "无终止上市公告（代码变更/更名/未上市等）"}
            continue
        # 只保留 2020-12 之后公告（覆盖 2021-01-01 起退市），按摘牌公告优先
        recent = [x for x in term_items if x["date"] >= "2020-12-01"]
        if not recent:
            excluded[code] = {
                "name": entry.get("name"),
                "reason": "2021 前退市（终止上市公告早于 2020-12）",
                "latest_termination_announcement_date": max(x["date"] for x in term_items),
            }
            continue
        ordered = sorted(recent, key=_ann_preference, reverse=True)
        parsed = None
        tried: list[dict] = []
        for ann in ordered[:3]:
            try:
                text = pdf_text(code, ann, cache)
            except Exception as exc:
                tried.append({"id": ann["announcement_id"], "error": str(exc)})
                continue
            iso = parsers.parse_delist_date(text)
            tried.append({"id": ann["announcement_id"], "title": ann["title"], "date": iso})
            if iso:
                parsed = {"delist_date": iso, "ann": ann, "source": "cninfo_termination_announcement"}
                break
        # 终止上市公告不含摘牌日时，补查“摘牌”关键词公告
        if parsed is None and recent:
            for ann in search_extra_zhaipai(code, cninfo, cache):
                if not is_termination_title(ann["title"]):
                    continue
                try:
                    text = pdf_text(code, ann, cache)
                except Exception:
                    continue
                iso = parsers.parse_delist_date(text)
                if iso:
                    parsed = {"delist_date": iso, "ann": ann, "source": "cninfo_termination_announcement"}
                    break
        # 仅终止上市决定公告：按公告“退市整理期届满次一交易日摘牌”+最后交易日+交易日历推出
        if parsed is None and recent:
            ann = ordered[0]
            try:
                text = pdf_text(code, ann, cache)
            except Exception:
                text = ""
            last_day = parse_last_trading_day(text)
            compact = re.sub(r"\s+", "", text)
            if last_day and "次一交易日" in compact and "摘牌" in compact:
                next_day = next_trading_day(raw_conn, last_day)
                if next_day:
                    parsed = {
                        "delist_date": next_day,
                        "ann": ann,
                        "source": "cninfo_termination_decision+calendar_next_trading_day",
                        "derived_from": last_day,
                    }
        if parsed is None:
            excluded[code] = {
                "name": entry.get("name"),
                "reason": "终止上市公告存在但摘牌日解析失败（查不到）",
                "tried": tried,
            }
            continue
        delist_date = parsed["delist_date"]
        if not (DATE_FROM <= delist_date <= DATE_TO):
            excluded[code] = {
                "name": entry.get("name"),
                "reason": "终止上市日不在 2021-2026 窗口",
                "delist_date": delist_date,
                "ann_id": parsed["ann"]["announcement_id"],
            }
            continue
        delisted[code] = {
            "name": entry.get("name"),
            "delist_date": delist_date,
            "announcement_id": parsed["ann"]["announcement_id"],
            "announcement_title": parsed["ann"]["title"],
            "announcement_date": parsed["ann"]["date"],
            "source": parsed["source"],
            "derived_from_last_trading_day": parsed.get("derived_from"),
        }
    return delisted, excluded


def load_or_fetch_em(code: str, cache: Path) -> dict:
    path = cache / "em" / f"{code}.json"
    if path.exists() and path.stat().st_size > 0:
        return json.loads(path.read_text(encoding="utf-8"))
    prefix = ("SH" if code.startswith("6") else "SZ") + code
    url = f"{EASTMONEY_SURVEY}?code={prefix}"
    last: Exception | None = None
    for attempt in range(5):
        try:
            payload = http_json(url, tries=1)
            jbzl = (payload.get("jbzl") or [{}])[0]
            fxxg = (payload.get("fxxg") or [{}])[0]
            res = {
                "name": jbzl.get("SECURITY_NAME_ABBR"),
                "list_date": (fxxg.get("LISTING_DATE") or "")[:10] or None,
                "raw_listing": fxxg.get("LISTING_DATE"),
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
            return res
        except Exception as exc:
            last = exc
            time.sleep(0.4 * (attempt + 1))
    return {"error": str(last)}


def fetch_list_date_fallback(code: str, cache: Path) -> tuple[str | None, str | None]:
    # 东财数据中心 RPT_F10_BASIC_ORGINFO
    dc_path = cache / "em_dc" / f"{code}.json"
    if dc_path.exists():
        payload = json.loads(dc_path.read_text(encoding="utf-8"))
    else:
        url = (
            f"{EASTMONEY_DATACENTER}?reportName=RPT_F10_BASIC_ORGINFO"
            "&columns=SECURITY_CODE,SECURITY_NAME_ABBR,LISTING_DATE"
            f"&filter=(SECURITY_CODE%3D%22{code}%22)&pageSize=5&pageNumber=1"
        )
        try:
            payload = http_json(url, tries=3)
        except Exception:
            payload = {}
        dc_path.parent.mkdir(parents=True, exist_ok=True)
        dc_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    iso = parsers.parse_listing_date_from_eastmoney_datacenter(payload)
    if iso:
        return iso, "eastmoney_f10_basic_orginfo"
    # 新浪公司资料
    sina_path = cache / "sina" / f"{code}.html"
    if sina_path.exists():
        raw = sina_path.read_bytes()
    else:
        try:
            req = urllib.request.Request(
                SINA_CORP_INFO.format(code=code),
                headers={"User-Agent": UA, "Accept": "*/*"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
        except Exception:
            raw = b""
        sina_path.parent.mkdir(parents=True, exist_ok=True)
        sina_path.write_bytes(raw)
    html = raw.decode("gb18030", errors="replace") if raw else ""
    iso = parsers.parse_listing_date_from_sina(html)
    if iso:
        return iso, "sina_corp_info"
    return None, None


def collect_list_dates(codes: list[str], cache: Path) -> tuple[dict[str, str | None], dict[str, str]]:
    dates: dict[str, str | None] = {}
    sources: dict[str, str] = {}
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        em_results = dict(zip(codes, ex.map(lambda c: load_or_fetch_em(c, cache), codes)))
    for code in codes:
        res = em_results.get(code) or {}
        iso = res.get("list_date")
        if iso:
            try:
                date.fromisoformat(iso)
            except ValueError:
                iso = None
        if iso:
            dates[code] = iso
            sources[code] = "eastmoney_f10_company_survey"
            continue
        iso, src = fetch_list_date_fallback(code, cache)
        dates[code] = iso
        sources[code] = src or "查不到"
    log(f"  上市日采集 {len(codes)} 只，用时 {time.time() - t0:.1f}s")
    return dates, sources


def load_or_fetch_st_search(codes: list[str], cninfo: dict[str, dict], cache: Path) -> dict[str, dict]:
    search_path = cache / "search" / "st.json"
    search_path.parent.mkdir(parents=True, exist_ok=True)
    if search_path.exists():
        return json.loads(search_path.read_text(encoding="utf-8"))

    def work(code: str):
        try:
            items = query_cninfo(code, cninfo[code]["orgId"], "风险警示", ST_SEARCH_FROM, DATE_TO)
            return code, {"total": len(items), "items": items, "truncated": False, "error": None}
        except Exception as exc:
            return code, {"total": None, "items": [], "truncated": False, "error": str(exc)}

    out: dict[str, dict] = {}
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        for i, (code, res) in enumerate(ex.map(work, codes), 1):
            out[code] = res
            if i % 400 == 0:
                log(f"  风险警示检索 {i}/{len(codes)} 用时 {time.time() - t0:.1f}s")
    search_path.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def collect_risk_status(codes: list[str], delist_dates: dict[str, str], list_dates: dict[str, str | None],
                        cninfo: dict[str, dict], cache: Path, st_search: dict[str, dict]) -> tuple[list[dict], dict]:
    rows: list[dict] = []
    unparsed: list[dict] = []
    searched = 0
    hits = 0
    events_total = 0
    parsed_events = 0
    t0 = time.time()

    # 先收集需要解析的公告，再并发下载/抽取 PDF 文本（缓存命中则直接读）
    tasks: list[tuple[str, dict, dict]] = []
    for code in codes:
        entry = st_search.get(code) or {"items": [], "error": "未检索"}
        if entry.get("error") is None:
            searched += 1
        items = entry.get("items") or []
        if items:
            hits += 1
        for ann in items:
            cls = parsers.classify_risk_title(ann["title"])
            if cls:
                tasks.append((code, ann, cls))
    events_total = len(tasks)
    log(f"  风险警示事件公告 {events_total} 条，开始并发下载/抽取文本...")

    def fetch(task):
        code, ann, cls = task
        try:
            return task, pdf_text(code, ann, cache), None
        except Exception as exc:
            return task, None, str(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        fetched = list(ex.map(fetch, tasks))
    log(f"  文本准备完成，用时 {time.time() - t0:.1f}s")

    by_code: dict[str, list[dict]] = {code: [] for code in codes}
    for (code, ann, cls), text, err in fetched:
        if err is not None:
            unparsed.append({
                "code": code, "announcement_id": ann["announcement_id"],
                "title": ann["title"], "date": ann["date"], "error": err,
            })
            continue
        eff = parsers.parse_risk_effective_date(text, ann["title"], ann.get("date"))
        if not eff:
            unparsed.append({
                "code": code, "announcement_id": ann["announcement_id"],
                "title": ann["title"], "date": ann["date"], "error": "生效日解析失败",
            })
            continue
        parsed_events += 1
        by_code[code].append({
            "date": eff,
            "announcement_date": ann.get("date"),
            "announcement_id": ann["announcement_id"],
            "title": ann["title"],
            "source": f"cninfo_risk_warning:{ann['announcement_id']}",
            "revoke_types": cls["revoke_types"],
            "implement_type": cls["implement_type"],
        })

    for code in codes:
        ordered_events = sorted(
            by_code[code],
            key=lambda e: (str(e.get("announcement_date") or ""), str(e.get("announcement_id") or "")),
        )
        # PIT 窗口从 2021 起：以 2018 起事件为主；若 2018 起第一条是撤销公告
        # （说明 2018 前已处于风险警示），才补 2018 前最后一条实施事件作为起点。
        base = [e for e in ordered_events if str(e.get("announcement_date") or "") >= "2018-01-01"]
        if base and base[0].get("revoke_types") and not base[0].get("implement_type"):
            older = [e for e in ordered_events if str(e.get("announcement_date") or "") < "2018-01-01"]
            if older and older[-1].get("implement_type"):
                base = [older[-1]] + base
        intervals = parsers.build_risk_intervals(
            base, delist_date=delist_dates.get(code)
        )
        list_day = list_dates.get(code)
        for interval in intervals:
            # 重新上市股票：旧上市期间的区间不延续到当前上市期
            if list_day and interval["start_date"] < list_day:
                interval["start_date"] = list_day
            if interval["end_date"] is not None and interval["end_date"] <= interval["start_date"]:
                continue
            if interval["start_date"] > DATE_TO:
                continue
            if interval["end_date"] is not None and interval["end_date"] <= DATE_FROM:
                continue
            rows.append({"code": code, **interval})
    log(f"  风险警示公告解析 命中 {hits}/{len(codes)} 只，事件 {parsed_events}/{events_total}，"
        f"用时 {time.time() - t0:.1f}s")
    stats = {
        "codes_searched": searched,
        "codes_with_hits": hits,
        "event_announcements": events_total,
        "event_announcements_parsed": parsed_events,
        "unparsed_count": len(unparsed),
        "unparsed": unparsed,
    }
    return rows, stats


def board_of(code: str, current_board: dict[str, str]) -> str:
    if code in current_board:
        return current_board[code]
    if code.startswith(("688", "689")):
        return "科创板"
    if code.startswith(("300", "301")):
        return "创业板"
    if code.startswith("6"):
        return "沪主板"
    return "深主板"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache-dir", default=str(DEFAULT_CACHE))
    parser.add_argument("--pit-db", default=str(PIT_DB))
    parser.add_argument("--raw-db", default=str(RAW_DB))
    parser.add_argument("--snapshot", default=str(SNAPSHOT))
    parser.add_argument("--luhe-list", default=None, help="陆核 216 只退市清单（可选，CSV/JSON）")
    args = parser.parse_args()

    cache = Path(args.cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    raw_conn = sqlite3.connect(f"file:{args.raw_db}?mode=ro", uri=True)
    raw_conn.row_factory = sqlite3.Row

    snapshot_rows = list(csv.DictReader(open(args.snapshot, encoding="utf-8")))
    current_rows = [r for r in snapshot_rows if not r["code"].startswith(("4", "8", "9"))]
    current_codes = {r["code"] for r in current_rows}
    current_board = {r["code"]: r["board"] for r in current_rows}
    raw_codes = {str(row[0]).split(".")[0] for row in raw_conn.execute(
        "SELECT DISTINCT code FROM bars WHERE adjust='raw'")}
    log(f"当前池（沪深 A）: {len(current_rows)} 只；raw 库股票数: {len(raw_codes)}；"
        f"差异: {len(current_codes ^ raw_codes)}")
    if len(current_rows) != 5222 or current_codes != raw_codes:
        raise SystemExit("当前池与 raw 库不一致，停止")

    cninfo = load_or_fetch_stock_list(cache)
    cn_a = {code: row for code, row in cninfo.items() if row.get("category") == "A股"}
    candidates = sorted(
        code for code in cn_a
        if code not in current_codes and not code.startswith(("4", "8", "9"))
    )
    log(f"巨潮 stockList A 股: {len(cn_a)}；沪深候选（减当前池）: {len(candidates)}")

    search = search_delisted(candidates, cninfo, cache)
    delisted, excluded = resolve_delisted(candidates, cninfo, cache, raw_conn, search)
    log(f"2021-2026 退市: {len(delisted)} 只；排除候选: {len(excluded)} 只")
    pre2021 = sum(1 for v in excluded.values() if "2021 前退市" in v["reason"] or "不在 2021-2026" in v["reason"])
    no_term = sum(1 for v in excluded.values() if "无终止上市公告" in v["reason"])
    unparsed_delist = sum(1 for v in excluded.values() if "解析失败" in v["reason"])
    log(f"  排除构成: 2021 前退市 {pre2021}，无终止上市公告 {no_term}，摘牌日解析失败 {unparsed_delist}")

    all_codes = sorted(current_codes | set(delisted))
    list_dates, list_sources = collect_list_dates(all_codes, cache)
    log(f"  上市日覆盖: {sum(1 for c in all_codes if list_dates.get(c))}/{len(all_codes)}；"
        f"查不到: {[c for c in all_codes if not list_dates.get(c)]}")

    st_search = load_or_fetch_st_search(all_codes, cninfo, cache)
    delist_dates = {code: v["delist_date"] for code, v in delisted.items()}
    risk_rows, st_stats = collect_risk_status(
        all_codes, delist_dates, list_dates, cninfo, cache, st_search)

    stock_rows = []
    for code in all_codes:
        is_delisted = code in delisted
        d = delisted.get(code)
        list_src = list_sources.get(code, "查不到")
        if is_delisted:
            source = f"list:{list_src};delist:{d['source']}"
            status = "delisted"
            delist_date = d["delist_date"]
        else:
            source = f"list:{list_src}"
            status = "listed"
            delist_date = None
        stock_rows.append({
            "code": code,
            "list_date": list_dates.get(code),
            "delist_date": delist_date,
            "board": board_of(code, current_board),
            "status": status,
            "source": source,
        })

    pit_path = Path(args.pit_db)
    if pit_path.exists():
        pit_path.unlink()
    conn = store.open_pit_db(pit_path, create=True)
    store.upsert_stock_life(conn, stock_rows)
    store.upsert_risk_status(conn, risk_rows)
    stats = store.validate_pit(conn)

    # 陆核 216 只清单核对（若提供）
    luhe = {"provided": False, "note": "陆核 216 只逐只清单查不到（未提供文件）"}
    if args.luhe_list:
        path = Path(args.luhe_list)
        if path.exists():
            raw_text = path.read_text(encoding="utf-8")
            luhe_codes = set(re.findall(r"(?<!\d)(\d{6})(?!\d)", raw_text))
            ours = set(delisted)
            luhe = {
                "provided": True,
                "path": str(path),
                "count": len(luhe_codes),
                "only_in_ours": sorted(ours - luhe_codes),
                "only_in_luhe": sorted(luhe_codes - ours),
                "common": len(ours & luhe_codes),
            }
        else:
            luhe = {"provided": False, "note": f"文件不存在: {path}"}

    report = {
        "date": date.today().isoformat(),
        "window": [DATE_FROM, DATE_TO],
        "current_codes": len(current_codes),
        "delisted_count": len(delisted),
        "candidate_count": len(candidates),
        "excluded_breakdown": {"pre_2021": pre2021, "no_termination_announcement": no_term,
                               "unparsed": unparsed_delist},
        "excluded": excluded,
        "delisted": delisted,
        "list_sources": {
            src: sum(1 for c in all_codes if list_sources.get(c) == src)
            for src in sorted(set(list_sources.values()))
        },
        "st_search": st_stats,
        "validate": stats,
        "luhe": luhe,
    }
    REPORT_JSON.parent.mkdir(parents=True, exist_ok=True)
    REPORT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    log("")
    log("=== PIT 校验结果 ===")
    log(f"stock_life 行数: {stats['stock_life_rows']} = 当前 {stats['listed_rows']} + 退市 {stats['delisted_rows']}")
    log(f"板块分布: {stats['boards']}")
    log(f"上市日覆盖: {stats['list_date_covered']}/{stats['stock_life_rows']}；缺口: {stats['list_date_missing']}")
    log(f"退市日覆盖: {stats['delist_date_covered']}/{stats['delisted_rows']}；缺口: {stats['delist_date_missing']}")
    log(f"退市日早于上市日异常: {stats['bad_delist_before_list']}")
    log(f"risk_status 行数: {stats['risk_status_rows']}（覆盖 {stats['risk_status_codes']} 只；"
        f"已闭合 {stats['risk_status_closed']}，未闭合 {stats['risk_status_open']}）")
    log(f"risk_status 类型: {stats['risk_status_by_type']}")
    log(f"风险警示检索: {st_stats['codes_searched']}/{len(all_codes)} 只；命中 {st_stats['codes_with_hits']} 只；"
        f"事件公告解析 {st_stats['event_announcements_parsed']}/{st_stats['event_announcements']}；"
        f"未解析 {st_stats['unparsed_count']}")
    log(f"陆核 216 核对: {luhe}")
    log(f"报告: {REPORT_JSON}")
    conn.close()
    raw_conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
