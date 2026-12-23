"""补齐 216 只退市股的 ST/风险警示记录与退市整理期公告信息（巨潮资讯网原文）。

背景（陆核 2026-12-22 复核）：
* 现有库 risk_status 仅覆盖 198/216 只退市股，18 只无 ST/*ST 记录；
* 现有库没有退市整理期公告日/起止日（0/216），R2-11/R2-53/R2-55 无法执行。

做法：
1. 对 18 只缺 ST 记录的退市股，检索巨潮“风险警示/特别处理”公告，解析实施/撤销
   生效日并闭合区间，写入 value_market.db 的 risk_status（只补缺失股票，不改已有记录）；
   检索不到实施/撤销公告的，标“查不到（巨潮检索无记录）”，不猜测、不倒推。
2. 对 216 只退市股，检索巨潮“退市整理”公告，解析公告日、进入整理期起始日、
   公告预计最后交易日；无“进入退市整理期”公告的，再查终止上市/摘牌公告正文：
   若正文明确“不进入退市整理期/不适用退市整理期”，标“不适用（公告明确）”，
   否则标“查不到”。
3. 结果写入 data/v2_inputs.db（delist_consolidation / delisted_st_supplement），
   并输出 docs/v2_data/delisted_events_v1.json 供陆核复核。

缓存落 data/v2_cninfo_cache/（运行期文件，不入库）。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import sqlite3
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Mapping

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
from paper_trading import config as PC  # noqa: E402

from stockpassion.pit import parsers  # noqa: E402
from stockpassion.value_poc import sources  # noqa: E402

DEFAULT_DB = PC.VALUE_MARKET_DB_PATH
DEFAULT_OUT_DB = PC.V2_INPUTS_DB_PATH
DEFAULT_CACHE = ROOT / "data" / "v2_cninfo_cache"
DEFAULT_JSON = ROOT / "docs" / "v2_data" / "delisted_events_v1.json"

DATE_FROM = "1990-01-01"
DATE_TO = "2026-12-31"
SOURCE = "cninfo_announcement"

# 陆核 2026-12-22 复核：两段 pre-2021 的 *ST→ST 未单独拆分，注明“pre-2021 合并记法”，
# 不影响 2021-2026 的 ST 判定。
PRE_2021_MERGED_NOTES = [
    {
        "code": "600145.SH",
        "merged_interval": {
            "start_date": "2010-05-04", "end_date": "2012-08-29", "type": "*ST",
        },
        "actual_transition": {
            "date": "2011-10-28", "from": "*ST", "to": "ST",
            "announcement_date": "2011-10-27", "announcement_id": "60121310",
            "title": "关于申请撤销股票交易退市风险警示并实行其他特别处理的提示性公告",
            "evidence": "经上海证券交易所审核批准，撤销退市风险警示同时实施其他特别处理；"
                        "公司股票于 2011-10-27 停牌一天，自 2011-10-28 起简称由 *ST国创 变更为 ST国创",
        },
        "notation": "pre-2021 合并记法（未拆分 2011-10-28 *ST→ST）",
        "impact": "不影响 2021-2026：2021 年起为 *ST 2014-05-05→2022-04-28",
    },
    {
        "code": "600705.SH",
        "merged_interval": {
            "start_date": "2006-04-11", "end_date": "2013-02-06", "type": "*ST",
        },
        "actual_transition": {
            "date": "2012-08-30", "from": "*ST", "to": "ST",
            "announcement_date": "2012-08-30", "announcement_id": "61506153",
            "title": "公告",
            "evidence": "公司股票被撤销“退市风险警示”，实行“其他风险警示”，"
                        "自 8 月 30 日起公司股票简称变更为“ST航投”",
        },
        "notation": "pre-2021 合并记法（未拆分 2012-08-30 *ST→ST）",
        "impact": "不影响 2021-2026：该区间已于 2013-02-06 结束",
    },
]

DDL = """
CREATE TABLE IF NOT EXISTS delist_consolidation (
    code TEXT PRIMARY KEY,
    delist_date TEXT,
    announcement_date TEXT,
    announcement_id TEXT,
    announcement_title TEXT,
    announcement_url TEXT,
    start_date TEXT,
    end_date TEXT,
    actual_last_trade_date TEXT,
    status TEXT NOT NULL,
    evidence_text TEXT,
    source TEXT NOT NULL,
    fetched_on TEXT NOT NULL,
    error TEXT
);
CREATE TABLE IF NOT EXISTS delisted_st_supplement (
    code TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    announcements_n INTEGER NOT NULL DEFAULT 0,
    parsed_events_n INTEGER NOT NULL DEFAULT 0,
    intervals_json TEXT,
    searched_keywords TEXT NOT NULL,
    source TEXT NOT NULL,
    fetched_on TEXT NOT NULL,
    error TEXT
);
"""


def log(message: str) -> None:
    print(message, flush=True)


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _iso(y: str, m: str, d: str) -> str | None:
    try:
        return date(int(y), int(m), int(d)).isoformat()
    except ValueError:
        return None


def _pick_near(
    candidates: Iterable[str], anchor: str | None, *, max_future: int = 45, max_past: int = 7
) -> str | None:
    """在公告日附近选日期：优先公告后 0~max_future 天，其次公告前 max_past 天内。"""
    items = sorted(set(candidates))
    if not items:
        return None
    if not anchor:
        return items[0]
    try:
        base = date.fromisoformat(anchor)
    except ValueError:
        return items[0]
    future: list[tuple[int, str]] = []
    past: list[tuple[int, str]] = []
    for iso in items:
        try:
            delta = (date.fromisoformat(iso) - base).days
        except ValueError:
            continue
        if 0 <= delta <= max_future:
            future.append((delta, iso))
        elif -max_past <= delta < 0:
            past.append((-delta, iso))
    if future:
        return min(future)[1]
    if past:
        return min(past)[1]
    return None


def _search_dates(compact: str, patterns: Iterable[str]) -> list[str]:
    out: list[str] = []
    for pattern in patterns:
        for match in re.finditer(pattern, compact):
            groups = match.groups()
            if len(groups) >= 3:
                iso = _iso(groups[0], groups[1], groups[2])
                if iso and iso not in out:
                    out.append(iso)
    return out


def parse_consolidation_dates(
    text: str, announcement_date: str | None = None
) -> dict[str, str | None]:
    """从“进入退市整理期”公告正文解析起始日与预计最后交易日。

    以公告日为锚点选日期，避免正文笔误写成往年（如 2026 年公告正文写成 2025 年）。
    """
    compact = _compact(text)
    start = _pick_near(
        _search_dates(compact, (
            r"将于(\d{4})年(\d{1,2})月(\d{1,2})日进入退市整理期",
            r"进入退市整理期(?:交易)?的?起始日为(\d{4})年(\d{1,2})月(\d{1,2})日",
            r"起始日为(\d{4})年(\d{1,2})月(\d{1,2})日",
            r"自(\d{4})年(\d{1,2})月(\d{1,2})日起进入退市整理期",
            r"于(\d{4})年(\d{1,2})月(\d{1,2})日起?进入退市整理期",
        )),
        announcement_date,
    )
    end = _pick_near(
        _search_dates(compact, (
            r"预计(?:的)?最后(?:的)?交易日期为(\d{4})年(\d{1,2})月(\d{1,2})日",
            r"预计(?:的)?最后(?:的)?交易日为(\d{4})年(\d{1,2})月(\d{1,2})日",
            r"最后交易日期为(\d{4})年(\d{1,2})月(\d{1,2})日",
            r"最后交易日为(\d{4})年(\d{1,2})月(\d{1,2})日",
        )),
        announcement_date,
        max_future=120,
    )
    return {"start_date": start, "end_date": end}


def parse_no_consolidation_evidence(text: str) -> str | None:
    compact = _compact(text)
    match = re.search(r".{0,40}不(?:进入|适用|设|进行)[^。；]{0,12}退市整理期.{0,40}", compact)
    return match.group(0) if match else None


def parse_st_effective_fallback(text: str, title: str, announcement_date: str | None) -> str | None:
    """补充解析旧公告常见写法（现有 parsers 未覆盖时的兜底，不猜日期）。"""
    compact = _compact(text).replace("撤消", "撤销")
    if not compact:
        return None
    norm_title = (title or "").replace("撤消", "撤销")
    is_revoke = "撤销" in norm_title
    is_impl = ("实施" in norm_title or "实行" in norm_title) and not is_revoke
    if is_revoke:
        candidates = _search_dates(compact, (
            r"(\d{4})年(\d{1,2})月(\d{1,2})日复牌",
            r"(?:自|于|将于)(\d{4})年(\d{1,2})月(\d{1,2})日起?(?:开市)?复牌",
            r"自(\d{4})年(\d{1,2})月(\d{1,2})日起[^。；]{0,20}(?:撤销|恢复)",
            r"(\d{4})年(\d{1,2})月(\d{1,2})日起撤销",
        ))
        return _pick_near(candidates, announcement_date)
    if is_impl:
        candidates = _search_dates(compact, (
            r"自(\d{4})年(\d{1,2})月(\d{1,2})日(?:开市时|开市|起)(?:起)?[^。；]{0,20}(?:实施|实行|被实施)",
            r"(?:于|将于)(\d{4})年(\d{1,2})月(\d{1,2})日(?:开市时|开市|起)(?:起)?(?:被)?(?:实施|实行)",
            r"(\d{4})年(\d{1,2})月(\d{1,2})日(?:开市时|开市)(?:起)?(?:被)?(?:实施|实行)",
        ))
        if not candidates:
            # 仅写“自4月11日起”的旧公告：年份取公告日所在年，若结果早于公告日 30 天以上则顺延一年
            m = re.search(r"自(\d{1,2})月(\d{1,2})日起[^。；]{0,30}(?:实施|实行|被实施)", compact)
            if m and announcement_date:
                year = int(announcement_date[:4])
                iso = _iso(str(year), m.group(1), m.group(2))
                if iso:
                    if (date.fromisoformat(announcement_date) - date.fromisoformat(iso)).days > 30:
                        iso2 = _iso(str(year + 1), m.group(1), m.group(2))
                        if iso2:
                            iso = iso2
                    candidates = [iso]
        return _pick_near(candidates, announcement_date)
    return None


def parse_st_effective(text: str, title: str, announcement_date: str | None) -> str | None:
    iso = parse_st_effective_fallback(text, title, announcement_date)
    if iso:
        return iso
    return parsers.parse_risk_effective_date(text, title, announcement_date)


def load_cninfo_map(cache: Path) -> dict[str, dict[str, str]]:
    path = cache / "cninfo_stock.json"
    if path.exists() and path.stat().st_size > 0:
        payload = json.loads(path.read_text(encoding="utf-8"))
    else:
        payload = sources._get_json(sources.CNINFO_STOCK_LIST)
        cache.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return {
        str(row.get("code")): {
            "org_id": str(row.get("orgId") or ""),
            "name": str(row.get("zwjc") or ""),
        }
        for row in payload.get("stockList", [])
        if row.get("code") and row.get("orgId")
    }


def query_cached(code: str, org_id: str, keyword: str, cache: Path, store: dict) -> list[dict]:
    key = f"{code}|{keyword}"
    if key in store:
        return store[key]
    items = sources.cninfo_query(code, org_id, keyword, date_from=DATE_FROM, date_to=DATE_TO)
    store[key] = items
    return items


def pdf_text_cached(code: str, ann: dict, cache: Path) -> str:
    code6 = code.split(".")[0]
    return sources.fetch_pdf_text(
        ann["url"], cache_dir=cache / "ann", name=f"{code6}_{ann['announcement_id']}")


def _load_json(path: Path, default: Any) -> Any:
    if path.exists() and path.stat().st_size > 0:
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def _save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def collect_consolidation(
    conn: sqlite3.Connection,
    cninfo: dict[str, dict[str, str]],
    cache: Path,
) -> list[dict[str, Any]]:
    codes = [r[0] for r in conn.execute(
        "SELECT code FROM stocks WHERE status='delisted' ORDER BY code")]
    delist_dates = {r[0]: r[1] for r in conn.execute(
        "SELECT code, delist_date FROM stocks WHERE status='delisted'")}
    last_trade = {r[0]: r[1] for r in conn.execute(
        "SELECT v.code, MAX(v.trade_date) FROM raw_bars v "
        "JOIN stocks s ON s.code=v.code "
        "WHERE s.status='delisted' AND v.trade_date <= s.delist_date GROUP BY v.code")}
    search_path = cache / "search" / "delist_consolidation.json"
    search_store = _load_json(search_path, {})
    today = date.today().isoformat()

    def work(code: str) -> dict[str, Any]:
        c6 = code.split(".")[0]
        org_id = cninfo[c6]["org_id"]
        base = {
            "code": code,
            "delist_date": delist_dates.get(code),
            "actual_last_trade_date": last_trade.get(code),
            "announcement_date": None,
            "announcement_id": None,
            "announcement_title": None,
            "announcement_url": None,
            "start_date": None,
            "end_date": None,
            "status": "no_announcement_found",
            "evidence_text": None,
            "source": SOURCE,
            "fetched_on": today,
            "error": None,
        }
        try:
            items = query_cached(c6, org_id, "退市整理", cache, search_store)
        except Exception as exc:
            base.update(status="search_failed", error=f"退市整理检索失败: {exc}")
            return base

        # 优先“进入退市整理期交易的公告”，其次最早的“进入退市整理期”公告
        candidates = [
            it for it in items
            if "进入退市整理期" in it.get("title", "")
            and "可能" not in it.get("title", "")
            and "存在" not in it.get("title", "")
        ]
        candidates.sort(key=lambda it: (
            0 if "提示" not in it.get("title", "") else 1,
            str(it.get("date") or ""),
            str(it.get("announcement_id") or ""),
        ))
        parse_errors: list[str] = []
        for ann in candidates[:6]:
            try:
                text = pdf_text_cached(code, ann, cache)
            except Exception as exc:
                parse_errors.append(f"{ann.get('announcement_id')}: PDF失败 {exc}")
                continue
            parsed = parse_consolidation_dates(text, ann.get("date"))
            if parsed["start_date"]:
                base.update({
                    "announcement_date": ann.get("date"),
                    "announcement_id": ann.get("announcement_id"),
                    "announcement_title": ann.get("title"),
                    "announcement_url": ann.get("url"),
                    "start_date": parsed["start_date"],
                    "end_date": parsed["end_date"],
                    "status": "entered",
                    "evidence_text": f"公告正文起始日={parsed['start_date']} 预计最后交易日={parsed['end_date']}",
                })
                return base
            parse_errors.append(f"{ann.get('announcement_id')}: 正文未解析出起始日")

        # 无“进入退市整理期”公告：查终止上市/摘牌公告正文是否明确“不进入退市整理期”
        try:
            term_items = query_cached(c6, org_id, "终止上市", cache, search_store)
        except Exception as exc:
            base.update(status="search_failed", error=f"终止上市检索失败: {exc}")
            return base
        term_items = sorted(
            [it for it in term_items if it.get("date")],
            key=lambda it: str(it.get("date")),
            reverse=True,
        )
        preferred = [
            it for it in term_items
            if ("摘牌" in it.get("title", "") or "终止上市" in it.get("title", ""))
            and not any(w in it.get("title", "") for w in (
                "可能", "提示", "申请", "受理", "决定", "监管", "问询", "回复",
                "法律意见", "财务顾问", "事先告知", "审核", "复核"))
        ]
        for ann in (preferred or term_items)[:4]:
            try:
                text = pdf_text_cached(code, ann, cache)
            except Exception as exc:
                parse_errors.append(f"{ann.get('announcement_id')}: PDF失败 {exc}")
                continue
            evidence = parse_no_consolidation_evidence(text)
            if evidence:
                base.update({
                    "announcement_date": ann.get("date"),
                    "announcement_id": ann.get("announcement_id"),
                    "announcement_title": ann.get("title"),
                    "announcement_url": ann.get("url"),
                    "status": "not_applicable_confirmed",
                    "evidence_text": evidence,
                })
                return base
            # 终止上市公告若提到进入整理期，也尝试解析
            parsed = parse_consolidation_dates(text, ann.get("date"))
            if parsed["start_date"]:
                base.update({
                    "announcement_date": ann.get("date"),
                    "announcement_id": ann.get("announcement_id"),
                    "announcement_title": ann.get("title"),
                    "announcement_url": ann.get("url"),
                    "start_date": parsed["start_date"],
                    "end_date": parsed["end_date"],
                    "status": "entered",
                    "evidence_text": f"终止上市公告正文起始日={parsed['start_date']}",
                })
                return base

        # 查不到：保留终止上市公告线索，但不猜测
        if preferred:
            ann = preferred[0]
            base.update({
                "announcement_date": ann.get("date"),
                "announcement_id": ann.get("announcement_id"),
                "announcement_title": ann.get("title"),
                "announcement_url": ann.get("url"),
            })
        base["error"] = "; ".join(parse_errors[:5]) if parse_errors else "巨潮检索无“进入退市整理期”公告，终止上市公告正文未明确不进入退市整理期"
        return base

    rows: list[dict[str, Any]] = []
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for i, res in enumerate(ex.map(work, codes), 1):
            rows.append(res)
            if i % 30 == 0:
                log(f"  [退市整理期] {i}/{len(codes)} 用时 {time.time()-t0:.1f}s")
    _save_json(search_path, search_store)
    log(f"[退市整理期] 完成 {len(rows)} 只，用时 {time.time()-t0:.1f}s")
    return rows


def collect_st_supplement(
    conn: sqlite3.Connection,
    cninfo: dict[str, dict[str, str]],
    cache: Path,
    out_db: Path | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    delisted = [r[0] for r in conn.execute(
        "SELECT code FROM stocks WHERE status='delisted' ORDER BY code")]
    ph = ",".join("?" * len(delisted))
    covered = {r[0] for r in conn.execute(
        f"SELECT DISTINCT code FROM risk_status WHERE code IN ({ph})", delisted)}
    # 幂等：已写入 risk_status 的补充区间也要保留在补录清单里（首次补录的 18 只）
    existing_supplement: set[str] = set()
    if out_db is not None and out_db.exists():
        try:
            oc = sqlite3.connect(f"file:{out_db}?mode=ro", uri=True)
            existing_supplement = {
                r[0] for r in oc.execute("SELECT code FROM delisted_st_supplement")
            }
            oc.close()
        except sqlite3.Error:
            existing_supplement = set()
    if existing_supplement:
        missing = sorted(c for c in delisted if c not in covered or c in existing_supplement)
    else:
        missing = sorted(c for c in delisted if c not in covered)
    delist_dates = {r[0]: r[1] for r in conn.execute(
        "SELECT code, delist_date FROM stocks WHERE status='delisted'")}
    search_path = cache / "search" / "st_supplement.json"
    search_store = _load_json(search_path, {})
    today = date.today().isoformat()
    keywords = ("风险警示", "特别处理")

    def work(code: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        c6 = code.split(".")[0]
        org_id = cninfo[c6]["org_id"]
        base = {
            "code": code,
            "status": "no_announcement_found",
            "announcements_n": 0,
            "parsed_events_n": 0,
            "intervals_json": None,
            "searched_keywords": ",".join(keywords),
            "source": f"{SOURCE}:{c6}",
            "fetched_on": today,
            "error": None,
        }
        items: list[dict] = []
        try:
            for kw in keywords:
                items.extend(query_cached(c6, org_id, kw, cache, search_store))
        except Exception as exc:
            base.update(status="search_failed", error=str(exc))
            return base, []
        seen: set[str] = set()
        uniq: list[dict] = []
        for it in items:
            aid = str(it.get("announcement_id"))
            if aid not in seen:
                seen.add(aid)
                uniq.append(it)
        base["announcements_n"] = len(uniq)
        events: list[dict[str, Any]] = []
        parse_errors: list[str] = []
        for ann in sorted(uniq, key=lambda x: str(x.get("date") or "")):
            cls = parsers.classify_risk_title(ann.get("title", ""))
            if not cls:
                continue
            try:
                text = pdf_text_cached(code, ann, cache)
            except Exception as exc:
                parse_errors.append(f"{ann.get('announcement_id')}: PDF失败 {exc}")
                continue
            eff = parse_st_effective(text, ann.get("title", ""), ann.get("date"))
            if not eff:
                if "继续" in ann.get("title", ""):
                    continue  # 继续实施类公告不改变当前状态，不单独起区间
                parse_errors.append(f"{ann.get('announcement_id')}: 生效日解析失败")
                continue
            events.append({
                "date": eff,
                "announcement_date": ann.get("date"),
                "announcement_id": ann.get("announcement_id"),
                "title": ann.get("title"),
                "source": f"cninfo_risk_warning:{ann.get('announcement_id')}",
                "revoke_types": cls["revoke_types"],
                "implement_type": cls["implement_type"],
            })
        intervals = parsers.build_risk_intervals(events, delist_date=delist_dates.get(code))
        base["parsed_events_n"] = len(events)
        base["intervals_json"] = json.dumps(intervals, ensure_ascii=False)
        if intervals:
            base["status"] = "parsed_intervals"
        elif uniq:
            base["status"] = "parse_failed"
            base["error"] = "; ".join(parse_errors[:5]) or "有风险警示公告但未形成有效区间"
        else:
            base["status"] = "no_announcement_found"
            base["error"] = "巨潮全历史检索“风险警示/特别处理”无实施或撤销公告"
        out_rows = []
        for iv in intervals:
            out_rows.append({
                "code": code,
                "start_date": iv["start_date"],
                "end_date": iv["end_date"],
                "type": iv["type"],
                "source": iv["source"],
            })
        return base, out_rows

    supplement: list[dict[str, Any]] = []
    risk_rows: list[dict[str, Any]] = []
    t0 = time.time()
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        for res, rows in ex.map(work, missing):
            supplement.append(res)
            risk_rows.extend(rows)
    _save_json(search_path, search_store)
    log(f"[ST 补齐] 缺失 {len(missing)} 只，补齐区间 {len(risk_rows)} 条，用时 {time.time()-t0:.1f}s")
    return supplement, risk_rows


def write_outputs(
    out_db: Path,
    consolidation: list[dict[str, Any]],
    st_supplement: list[dict[str, Any]],
    risk_rows: list[dict[str, Any]],
    json_path: Path,
) -> None:
    out_db.parent.mkdir(parents=True, exist_ok=True)
    out = sqlite3.connect(str(out_db))
    out.executescript(DDL)
    with out:
        out.executemany(
            "INSERT OR REPLACE INTO delist_consolidation VALUES "
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(
                r["code"], r["delist_date"], r["announcement_date"], r["announcement_id"],
                r["announcement_title"], r["announcement_url"], r["start_date"], r["end_date"],
                r["actual_last_trade_date"], r["status"], r["evidence_text"], r["source"],
                r["fetched_on"], r["error"],
            ) for r in consolidation],
        )
        out.executemany(
            "INSERT OR REPLACE INTO delisted_st_supplement VALUES (?,?,?,?,?,?,?,?,?)",
            [(
                r["code"], r["status"], r["announcements_n"], r["parsed_events_n"],
                r["intervals_json"], r["searched_keywords"], r["source"],
                r["fetched_on"], r["error"],
            ) for r in st_supplement],
        )
    out.close()

    doc = {
        "generated_on": date.today().isoformat(),
        "source": SOURCE,
        "scope": "216 只退市股：退市整理期公告 + 18 只缺 ST 记录补充",
        "delist_consolidation": {
            "total": len(consolidation),
            "status_counts": _counts(r["status"] for r in consolidation),
            "rows": consolidation,
        },
        "st_supplement": {
            "total": len(st_supplement),
            "status_counts": _counts(r["status"] for r in st_supplement),
            "rows": st_supplement,
            "pre_2021_merged_notes": PRE_2021_MERGED_NOTES,
        },
        "risk_status_inserted_rows": risk_rows,
    }
    _save_json(json_path, doc)


def _counts(values: Iterable[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out-db", type=Path, default=DEFAULT_OUT_DB)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--json", type=Path, default=DEFAULT_JSON)
    parser.add_argument("--apply-risk", action="store_true",
                        help="把补出的 ST 区间写入 value_market.db 的 risk_status")
    args = parser.parse_args()

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    cninfo = load_cninfo_map(args.cache)
    log(f"[cninfo] 股票列表 N={len(cninfo)}")
    consolidation = collect_consolidation(conn, cninfo, args.cache)
    st_supplement, risk_rows = collect_st_supplement(conn, cninfo, args.cache, args.out_db)
    conn.close()
    write_outputs(args.out_db, consolidation, st_supplement, risk_rows, args.json)

    if args.apply_risk and risk_rows:
        rw = sqlite3.connect(str(args.db))
        with rw:
            rw.executemany(
                "INSERT OR REPLACE INTO risk_status (code, start_date, end_date, type, source) "
                "VALUES (?,?,?,?,?)",
                [(r["code"], r["start_date"], r["end_date"], r["type"], r["source"])
                 for r in risk_rows],
            )
        rw.close()
        log(f"[ST 补齐] 已写入 risk_status {len(risk_rows)} 条")

    log(f"[summary] 退市整理期状态={_counts(r['status'] for r in consolidation)}")
    log(f"[summary] ST 补齐状态={_counts(r['status'] for r in st_supplement)}")
    log(f"[out] db={args.out_db} json={args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
