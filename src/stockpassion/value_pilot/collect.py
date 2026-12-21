"""300 只价投小回测数据采集：财务/估值/公司行为/raw/基准/校验。

约束：
* raw 库 data/stockpassion.db 与 pit.db 全程只读；
* 只写 data/value_pilot300.db；
* 取不到的数据标“查不到/缺失”，不估算、不回填；
* 公司行为以巨潮实施公告原文解析为准（东财仅用于核对/补缺时不替代公告口径）。
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
import urllib.parse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from stockpassion import http as http_client
from stockpassion.actions_parse import (
    ActionParseError,
    compact_announcement_text,
    extract_ex_date,
    extract_record_date,
    parse_announcement_text,
    parse_rights_announcement_text,
)
from stockpassion.sources import tencent
from stockpassion.value_poc import rules as poc_rules
from stockpassion.value_poc import sources

VALUATION_START = "2016-01-01"
VALUATION_END = "2026-12-18"
RAW_START = "2021-01-04"
RAW_END = "2026-12-18"
ACTIONS_START = "2018-01-01"
ACTIONS_END = "2026-12-18"
ANNUAL_DATES = tuple(f"{y}-12-31" for y in range(2018, 2026))
SEMI_DATES = tuple(f"{y}-06-30" for y in range(2021, 2027))
REPORT_DATES = tuple(sorted(ANNUAL_DATES + SEMI_DATES))
TENCENT_YEARS_LISTED = tuple(range(2016, 2021))
TENCENT_YEARS_DELISTED = tuple(range(2016, 2027))

CNINFO_TITLE_INCLUDE = (
    "权益分派", "分红", "派息", "利润分配", "利润分派", "转增", "送股", "配股",
    "股息", "红利", "现金红利",
)
CNINFO_TITLE_EXCLUDE = (
    "调整", "预案", "说明会", "规划", "法律意见", "核查意见", "回购",
    "变更", "更正", "摘要", "提示", "进展", "终止", "取消", "延期", "暂缓",
    "股东大会", "董事会", "监事会", "独立董事", "问询", "回复", "业绩",
    "增持", "减持", "激励", "上市公告书", "发行股份", "优先股",
    "英文", "English",
)
RIGHTS_HINTS = (
    "配股发行公告", "配股提示性公告", "配股股份变动", "配股上市", "配股缴款",
    "配股说明书", "配股结果",
)
CNINFO_KEYWORDS = ("实施公告", "权益分派", "配股")
CNINFO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.cninfo.com.cn/",
}
CN_ZONE = timezone(timedelta(hours=8))


def enrich_sample_with_life(sample: dict[str, Any], pit_db: Path) -> dict[str, Any]:
    """为选样 JSON 补齐采集/回测所需的上市/退市/状态元数据（只读 pit.db）。

    选样脚本本身不读 pit.db；这里是数据采集阶段补齐股票生命周期，不影响已冻结名单。
    """
    codes = [s["code"].split(".")[0] for s in sample["stocks"]]
    conn = sqlite3.connect(f"file:{pit_db}?mode=ro", uri=True)
    placeholders = ",".join("?" for _ in codes)
    life = {
        r[0]: {"list_date": r[1], "delist_date": r[2], "board": r[3], "status": r[4]}
        for r in conn.execute(
            f"SELECT code, list_date, delist_date, board, status FROM stock_life WHERE code IN ({placeholders})",
            codes)
    }
    conn.close()
    for item in sample["stocks"]:
        info = life.get(item["code"].split(".")[0])
        if not info:
            continue
        for key in ("list_date", "delist_date", "board", "status"):
            if not item.get(key):
                item[key] = info[key]
    return sample


def load_calendar(raw_db: Path) -> list[str]:
    conn = sqlite3.connect(f"file:{raw_db}?mode=ro", uri=True)
    days = [row[0] for row in conn.execute("SELECT day FROM trading_days ORDER BY day")]
    conn.close()
    return days


def copy_base_tables(conn: sqlite3.Connection, sample: Mapping[str, Any], pit_db: Path, raw_db: Path) -> dict[str, int]:
    """复制 stock_life / risk_status / 基准 H00985，并写 stocks 主表骨架。"""
    codes = [s["code"] for s in sample["stocks"]]
    code6 = [c.split(".")[0] for c in codes]
    pit = sqlite3.connect(f"file:{pit_db}?mode=ro", uri=True)
    pit.row_factory = sqlite3.Row
    placeholders = ",".join("?" for _ in code6)
    life_rows = [dict(r) for r in pit.execute(
        f"SELECT code, list_date, delist_date, board, status, source FROM stock_life "
        f"WHERE code IN ({placeholders})", code6)]
    risk_rows = [dict(r) for r in pit.execute(
        f"SELECT code, start_date, end_date, type, source FROM risk_status "
        f"WHERE code IN ({placeholders})", code6)]
    pit.close()
    board_by_code6 = {r["code"]: r["board"] for r in life_rows}

    def canon(code6_value: str) -> str:
        board = board_by_code6.get(code6_value)
        return f"{code6_value}.SH" if board in ("沪主板", "科创板") else f"{code6_value}.SZ"

    for row in life_rows:
        row["code"] = canon(row["code"])
    for row in risk_rows:
        row["code"] = canon(row["code"])
    raw = sqlite3.connect(f"file:{raw_db}?mode=ro", uri=True)
    raw.row_factory = sqlite3.Row
    bench_rows = [dict(r) for r in raw.execute(
        "SELECT trade_date, close, change_pct, source FROM benchmark_h00985 "
        "WHERE trade_date BETWEEN ? AND ? ORDER BY trade_date", (RAW_START, RAW_END))]
    raw.close()

    from stockpassion.value_pilot import store
    store.upsert_stock_life(conn, life_rows)
    store.upsert_risk_status(conn, risk_rows)
    store.upsert_benchmark(conn, bench_rows)
    return {"stock_life": len(life_rows), "risk_status": len(risk_rows), "benchmark": len(bench_rows)}


def fetch_zyzb_recent(code: str) -> list[dict[str, Any]]:
    url = (
        f"{sources.EASTMONEY_F10}/NewFinanceAnalysis/ZYZBAjaxNew?"
        f"type=0&code={sources._f10_prefix(code)}"
    )
    payload = sources._get_json(url)
    return sources.parse_zyzb_rows(payload)


def _merge_zyzb(annual_rows: Iterable[Mapping[str, Any]], recent_rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for row in recent_rows:
        rd = row.get("report_date")
        if rd:
            merged[rd] = dict(row)
    for row in annual_rows:
        rd = row.get("report_date")
        if not rd:
            continue
        if rd in merged:
            base = dict(merged[rd])
            for key, value in row.items():
                if value is not None:
                    base[key] = value
            merged[rd] = base
        else:
            merged[rd] = dict(row)
    return [merged[k] for k in sorted(merged)]


def _dedupe_statements(statements: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for key, rows in statements.items():
        by_date: dict[str, dict[str, Any]] = {}
        for row in rows:
            rd = row.get("report_date")
            if rd:
                by_date[rd] = dict(row)
        out[key] = [by_date[d] for d in sorted(by_date)]
    return out


def fetch_financial_for_stock(
    code: str,
    calendar_days: list[str],
    *,
    annual_dates: tuple[str, ...] = ANNUAL_DATES,
    semi_dates: tuple[str, ...] = SEMI_DATES,
    report_dates: tuple[str, ...] = REPORT_DATES,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "survey": None, "reports": [], "status": {}, "org_type": None,
    }
    try:
        result["survey"] = sources.fetch_company_survey(code)
        result["status"]["survey"] = ("ok", "")
    except Exception as exc:
        result["status"]["survey"] = ("unavailable", f"查不到: {exc}")

    annual_rows: list[dict[str, Any]] = []
    try:
        annual_rows = sources.fetch_zyzb(code)
        result["status"]["f10_zyzb"] = ("ok", f"rows={len(annual_rows)}")
    except Exception as exc:
        result["status"]["f10_zyzb"] = ("unavailable", f"查不到: {exc}")
    recent_rows: list[dict[str, Any]] = []
    try:
        recent_rows = fetch_zyzb_recent(code)
        result["status"]["f10_zyzb_recent"] = ("ok", f"rows={len(recent_rows)}")
    except Exception as exc:
        result["status"]["f10_zyzb_recent"] = ("unavailable", f"查不到: {exc}")
    zyzb_rows = _merge_zyzb(annual_rows, recent_rows)
    org_type = next((row.get("org_type") for row in zyzb_rows if row.get("org_type")), None)
    result["org_type"] = org_type

    statements: dict[str, list[dict[str, Any]]] = {"income": [], "balance": [], "cashflow": []}
    errors: list[str] = []
    # 单次 dates 上限实测为 5 个；按 4 个一批请求，避免被源截断
    all_dates = list(annual_dates) + list(semi_dates)
    for i in range(0, len(all_dates), 4):
        batch = all_dates[i:i + 4]
        try:
            part = sources.fetch_statements(code, org_type, batch)
            for key in statements:
                statements[key].extend(part.get(key) or [])
        except Exception as exc:
            errors.append(f"statements batch {batch[0]}~{batch[-1]}: {exc}")
    statements = _dedupe_statements(statements)
    counts = {k: len(v) for k, v in statements.items()}
    if any(counts.values()):
        result["status"]["f10_statements"] = (
            "ok" if not errors else "partial",
            f"rows={counts}" + (f"; errors={errors[:2]}" if errors else ""),
        )
    else:
        result["status"]["f10_statements"] = (
            "unavailable",
            "查不到" + (f": {errors[:2]}" if errors else ""),
        )

    if zyzb_rows or any(statements.values()):
        rows = sources.build_financial_reports(
            code, zyzb_rows=zyzb_rows, statements=statements,
            calendar_days=calendar_days, report_dates=report_dates)
        # 公告日早于日历起点（2021-01-04）时，按窗口首交易日可得处理并标注；
        # 实测仅 2018/2019 年报触发；2020 年报公告日全在 2021 年，按 T+1 正常生效
        for row in rows:
            notice = row.get("notice_date")
            if notice and not row.get("effective_date"):
                if calendar_days and notice < calendar_days[0]:
                    row["effective_date"] = calendar_days[0]
                    consistency = row.get("notice_consistency") or ""
                    row["notice_consistency"] = (
                        consistency + f"; effective={calendar_days[0]}(公告日早于日历起点)"
                    ).strip("; ")
            rd = str(row.get("report_date") or "")
            if rd.endswith("-06-30"):
                row["report_type"] = "中报"
            elif rd.endswith("-12-31"):
                row["report_type"] = "年报"
            # 只要窗口内年报/中报（2018-2025 年报 + 2021-2026 中报）
            if row.get("report_date") not in report_dates:
                continue
        result["reports"] = [r for r in rows if r.get("report_date") in report_dates]
    return result


def fetch_valuation_for_stock(
    code: str, start: str = VALUATION_START, end: str = VALUATION_END
) -> dict[str, Any]:
    try:
        rows = sources.fetch_valuation_history(code, start, end)
        if rows:
            return {"status": ("ok", f"rows={len(rows)}"), "rows": rows}
        return {
            "status": ("empty", "查不到：东财 RPT_VALUEANALYSIS_DET 返回数据为空"),
            "rows": [],
        }
    except Exception as exc:
        return {"status": ("unavailable", f"查不到: {exc}"), "rows": []}


def fetch_tencent_raw(code: str, years: Iterable[int]) -> dict[str, Any]:
    rows: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for year in years:
        url = tencent.url_for(
            code, "raw", date(year, 1, 1), date(year, 12, 31), count=640)
        try:
            text = http_client.fetch_text(
                url, headers={"Referer": "https://gu.qq.com/"}, timeout=30,
                retries=4, backoff=1.0)
            bars = tencent.parse_payload(text, code=code, adjust="raw", source="tencent_proxy")
            for bar in bars:
                if date(year, 1, 1) <= bar.trade_date <= date(year, 12, 31):
                    rows[bar.trade_date.isoformat()] = {
                        "code": code,
                        "trade_date": bar.trade_date.isoformat(),
                        "open": bar.open,
                        "high": bar.high,
                        "low": bar.low,
                        "close": bar.close,
                        "volume": bar.volume,
                        "amount": bar.amount,
                        "source": "tencent_proxy",
                    }
        except Exception as exc:
            errors.append(f"{year}: {exc}")
    ordered = [rows[k] for k in sorted(rows)]
    if ordered:
        return {"status": ("ok" if not errors else "partial", f"rows={len(ordered)}" + (f"; errors={errors[:2]}" if errors else "")), "rows": ordered}
    return {"status": ("unavailable", "查不到：" + "; ".join(errors[:3])), "rows": []}


def fetch_share_capital_history(code: str) -> list[dict[str, Any]]:
    """东财 F10 股本变动历史（含 END_DATE/NOTICE_DATE/TOTAL_SHARES/LISTED_A_SHARES）。"""
    body = code.split(".")[0]
    out: list[dict[str, Any]] = []
    page = 1
    while page <= 5:
        params = {
            "reportName": "RPT_F10_EH_EQUITY", "columns": "ALL",
            "filter": f'(SECURITY_CODE="{body}")', "pageNumber": page,
            "pageSize": 200, "sortColumns": "END_DATE", "sortTypes": -1,
        }
        url = "https://datacenter-web.eastmoney.com/api/data/v1/get?" + urllib.parse.urlencode(params)
        payload = sources._get_json(url)
        rows = (payload.get("result") or {}).get("data") or []
        if not rows:
            break
        for row in rows:
            end_date = str(row.get("END_DATE") or "")[:10]
            notice_date = str(row.get("NOTICE_DATE") or "")[:10]
            shares = row.get("TOTAL_SHARES")
            if not end_date or not notice_date or shares is None or float(shares) <= 0:
                continue
            float_shares = row.get("LISTED_A_SHARES")
            out.append({
                "code": code,
                "end_date": end_date,
                "notice_date": notice_date,
                "total_shares": float(shares),
                "float_shares": float(float_shares) if float_shares is not None else None,
                "source": "eastmoney_f10_equity",
            })
        if len(rows) < 200:
            break
        page += 1
    out.sort(key=lambda r: (r["end_date"], r["notice_date"]))
    return out


def read_raw_db_bars(raw_db: Path, code: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f"file:{raw_db}?mode=ro", uri=True)
    rows = [{
        "code": code,
        "trade_date": r[0],
        "open": r[1],
        "high": r[2],
        "low": r[3],
        "close": r[4],
        "volume": r[5],
        "amount": r[6],
        "source": "raw_db",
    } for r in conn.execute(
        "SELECT trade_date, open, high, low, close, volume, amount FROM bars "
        "WHERE code=? AND adjust='raw' AND trade_date BETWEEN ? AND ? ORDER BY trade_date",
        (code, RAW_START, RAW_END))]
    conn.close()
    return rows


def is_implementation_title(title: str) -> bool:
    if "实施公告" not in title and "实施的公告" not in title:
        return False
    if re.search(r"优\d", title) or "优先股" in title:
        return False
    if any(word in title for word in CNINFO_TITLE_EXCLUDE):
        return False
    return any(word in title for word in CNINFO_TITLE_INCLUDE)


def is_rights_title(title: str) -> bool:
    if "配股" not in title:
        return False
    return any(word in title for word in RIGHTS_HINTS)


def is_correction_title(title: str) -> bool:
    """权益分派/分红类实施公告的更正公告（排除回购、减持等无关更正）。"""
    if "更正" not in title:
        return False
    if not any(w in title for w in (
            "权益分派", "分红", "派息", "利润分配", "利润分派", "转增", "送股", "现金红利")):
        return False
    if any(w in title for w in (
            "回购", "注销", "减持", "增持", "激励", "债券", "重组", "业绩",
            "上市公告书", "配股", "优先股", "股东大会")):
        return False
    return True


def is_adjustment_title(title: str) -> bool:
    """权益分派实施日期/比例调整、延期、取消类公告（不是新的实施方案）。"""
    if not any(w in title for w in ("调整", "延期", "推迟", "取消", "暂缓")):
        return False
    if not any(w in title for w in (
            "权益分派", "分红", "派息", "利润分配", "利润分派", "转增", "送股", "现金红利")):
        return False
    if any(w in title for w in (
            "激励", "减持", "增持", "债券", "转债", "重组", "业绩", "股东大会",
            "法律意见", "英文", "English", "配股", "优先股", "注销",
            "发行价格", "发行数量", "发行股份", "购买资产", "非公开发行",
            "回购价格", "回购股份价格", "价格上限", "转股价格", "开盘参考价",
            "参考价", "换股", "吸收合并", "限价", "股份价格",
            "不实施除权", "已取消")):
        return False
    if "回购" in title and "权益分派实施公告" not in title:
        return False
    return True


_ADJUST_LABELS = (
    "股权登记日", "权益登记日", "除权除息日", "除权（息）日", "除权(息)日",
    "除权日", "除息日", "红利发放日", "现金红利发放日", "派息日", "到账日",
)


def _adjustment_window(compact: str, end: int) -> str:
    window = compact[end:end + 140]
    for sep in ("。", "；", ";"):
        idx = window.find(sep)
        if idx >= 0:
            window = window[:idx]
    for label in _ADJUST_LABELS:
        idx = window.find(label)
        if idx > 0:
            window = window[:idx]
    return window


def _adjustment_date_pairs(text: str) -> dict[str, tuple[str, str]]:
    """从调整公告表格/正文中取（调整前日期, 调整后日期）。"""
    compact = compact_announcement_text(text)
    out: dict[str, tuple[str, str]] = {}
    for key, labels in (
        ("record_date", ("股权登记日", "权益登记日")),
        ("ex_date", ("除权除息日", "除权（息）日", "除权(息)日", "除权日", "除息日")),
    ):
        for label in labels:
            hit = None
            for m in re.finditer(re.escape(label), compact):
                window = _adjustment_window(compact, m.end())
                dates = re.findall(r"(\d{4})年(\d{1,2})月(\d{1,2})日", window)
                uniq: list[str] = []
                for y, mo, d in dates:
                    value = f"{int(y):04d}-{int(mo):02d}-{int(d):02d}"
                    if value not in uniq:
                        uniq.append(value)
                if len(uniq) >= 2:
                    hit = (uniq[0], uniq[-1])
                    break
            if hit:
                out[key] = hit
                break
    return out


def _adjustment_old_ex_dates(text: str) -> set[str]:
    compact = compact_announcement_text(text)
    dates: set[str] = set()
    for label in ("除权除息日", "除权（息）日", "除权(息)日", "除权日", "除息日"):
        for m in re.finditer(re.escape(label), compact):
            window = _adjustment_window(compact, m.end())
            mm = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", window)
            if mm:
                y, mo, d = mm.groups()
                dates.add(f"{int(y):04d}-{int(mo):02d}-{int(d):02d}")
    return dates


def _correction_segment(text: str) -> str:
    markers = (
        "补充更正后公告全文如下", "更正后公告全文如下", "更正后的公告全文如下",
        "更正后", "现更正为", "更正为",
    )
    best = -1
    for marker in markers:
        idx = text.rfind(marker)
        if idx >= 0:
            best = max(best, idx + len(marker))
    return text[best:] if best >= 0 else text


def _fallback_dates(text: str) -> tuple[str | None, str | None]:
    compact = compact_announcement_text(text)
    spaced = re.sub(r"\s+", " ", "\n".join(
        line for line in text.splitlines()
        if not re.fullmatch(r"\s*\d{1,3}\s*", line)
    ))
    try:
        ex = extract_ex_date(compact, spaced)
        rec = extract_record_date(compact, spaced)
        if ex:
            return ex, rec
    except Exception:
        pass
    compact_ns = re.sub(r"\s+", "", text)
    rec_m = re.search(
        r"(?:股权|权益)登记日[为：:]*((?:19|20)\d{2})[年/\-](\d{1,2})[月/\-](\d{1,2})", compact_ns)
    ex_m = re.search(
        r"除权(?:除息)?(?:日)?[为：:]*((?:19|20)\d{2})[年/\-](\d{1,2})[月/\-](\d{1,2})", compact_ns)
    rec = f"{rec_m.group(1)}-{int(rec_m.group(2)):02d}-{int(rec_m.group(3)):02d}" if rec_m else None
    ex = f"{ex_m.group(1)}-{int(ex_m.group(2)):02d}-{int(ex_m.group(3)):02d}" if ex_m else None
    return ex, rec


def _match_original_item(correction: Mapping[str, Any], impl_items: list[dict[str, Any]]) -> dict[str, Any] | None:
    title = str(correction.get("title") or "")
    year_m = re.search(r"(20\d{2})\s*年", title)
    year = year_m.group(1) if year_m else None
    is_semi = "半年度" in title
    cands = []
    for item in impl_items:
        it_title = str(item.get("title") or "")
        if year and year not in it_title:
            continue
        if is_semi and "半年度" not in it_title:
            continue
        cands.append(item)
    if not cands:
        return None
    corr_date = str(correction.get("date") or "")
    before = [it for it in cands if str(it.get("date") or "") <= corr_date]
    pool = before or cands
    return sorted(pool, key=lambda x: (str(x.get("date") or ""), x.get("announcement_id", "")))[-1]


def _cninfo_json(url: str, data: bytes | None = None, *, timeout: int = 30) -> dict:
    last: Exception | None = None
    for attempt in range(6):
        try:
            req = urllib.request.Request(url, data=data, headers=CNINFO_HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            last = exc
            time.sleep((2.0 if "403" in str(exc) else 0.4) * (attempt + 1))
    raise RuntimeError(f"CNINFO 请求失败: {last!r}")


def search_stock_announcements(code: str, org_id: str) -> tuple[list[dict[str, Any]], dict[str, int], bool]:
    column, plate = ("sse", "sh") if code.startswith("6") else ("szse", "sz")
    all_items: dict[str, dict[str, Any]] = {}
    keyword_hits: dict[str, int] = {}
    truncated = False
    for keyword in CNINFO_KEYWORDS:
        time.sleep(0.05)
        page = 1
        while True:
            body = urllib.parse.urlencode({
                "pageNum": page, "pageSize": 30, "column": column,
                "tabName": "fulltext", "plate": plate,
                "stock": f"{code[:6]},{org_id}", "searchkey": keyword,
                "secDate": "", "tdate": "", "type": "", "category": "",
                "trade": "", "seDate": f"{ACTIONS_START}~{ACTIONS_END}",
            }).encode()
            payload = _cninfo_json("https://www.cninfo.com.cn/new/hisAnnouncement/query", body)
            if page == 1:
                keyword_hits[keyword] = int(payload.get("totalAnnouncement") or 0)
            announcements = payload.get("announcements") or []
            for item in announcements:
                ann_id = str(item.get("announcementId"))
                if ann_id in all_items:
                    continue
                ts = item.get("announcementTime")
                day = datetime.fromtimestamp(
                    int(ts) / 1000, tz=CN_ZONE).date().isoformat() if ts else None
                adjunct = item.get("adjunctUrl") or ""
                all_items[ann_id] = {
                    "announcement_id": ann_id,
                    "title": (item.get("announcementTitle") or "").strip(),
                    "date": day,
                    "adjunct_url": adjunct,
                    "url": "https://static.cninfo.com.cn/" + adjunct if adjunct else None,
                }
            if not payload.get("hasMore"):
                break
            page += 1
            if page > 10:
                truncated = True
                break
    return list(all_items.values()), keyword_hits, truncated


def fetch_announcement_text(ann_id: str, url: str, cache_dir: Path) -> str:
    cache_dir.mkdir(parents=True, exist_ok=True)
    txt = cache_dir / f"{ann_id}.txt"
    if txt.exists() and txt.stat().st_size > 0:
        return txt.read_text(encoding="utf-8", errors="replace")
    pdf = cache_dir / f"{ann_id}.pdf"
    last: Exception | None = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers=CNINFO_HEADERS)
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = resp.read()
            if len(data) < 500:
                raise RuntimeError(f"PDF 过小: {len(data)}")
            pdf.write_bytes(data)
            break
        except Exception as exc:
            last = exc
            time.sleep(0.5 * (attempt + 1))
    else:
        raise RuntimeError(f"下载公告失败 {ann_id}: {last!r}")
    try:
        import subprocess
        result = subprocess.run(
            ["pdftotext", "-layout", str(pdf), str(txt)],
            capture_output=True, text=True, timeout=60)
        if result.returncode != 0 or not txt.exists():
            raise RuntimeError(f"pdftotext 失败 {ann_id}: {result.stderr[:120]}")
    finally:
        pdf.unlink(missing_ok=True)
    return txt.read_text(encoding="utf-8", errors="replace")


def _events_from_parsed(code: str, parsed: Mapping[str, Any], meta: Mapping[str, Any]) -> list[dict[str, Any]]:
    base = {
        "code": code,
        "ex_date": parsed["ex_date"],
        "record_date": parsed.get("record_date"),
        "announcement_date": meta["date"],
        "announcement_id": meta["announcement_id"],
        "announcement_url": meta["url"],
        "description": meta["title"],
        "source": "cninfo",
        "verification_json": {
            "sources": parsed.get("sources", {}),
            "notes": parsed.get("notes", []),
            "ex_rights": {
                "cash_per_share": parsed.get("cash_dividend_per_share_ex_rights"),
                "share_ratio": parsed.get("share_ratio_ex_rights"),
                "bonus_ratio": parsed.get("bonus_share_ratio_ex_rights"),
                "transfer_ratio": parsed.get("transfer_share_ratio_ex_rights"),
            },
            "entitlement": {
                "cash_per_share": parsed.get("cash_dividend_per_share_entitlement"),
                "bonus_ratio": parsed.get("bonus_share_ratio_entitlement"),
                "transfer_ratio": parsed.get("transfer_share_ratio_entitlement"),
            },
        },
    }
    events: list[dict[str, Any]] = []
    if parsed.get("cash_dividend_per_share_entitlement") is not None:
        events.append({
            **base, "action_type": "cash_dividend",
            "cash_per_share": parsed["cash_dividend_per_share_entitlement"],
            "share_ratio": None, "rights_price": None, "rights_ratio": None,
        })
    if parsed.get("bonus_share_ratio_entitlement") is not None:
        events.append({
            **base, "action_type": "bonus_share",
            "cash_per_share": None,
            "share_ratio": parsed["bonus_share_ratio_entitlement"],
            "rights_price": None, "rights_ratio": None,
        })
    if parsed.get("transfer_share_ratio_entitlement") is not None:
        title = str(meta.get("title") or "")
        is_restructure_transfer = ("重整" in title and "转增" in title)
        verification = dict(base["verification_json"])
        share_ratio = parsed["transfer_share_ratio_entitlement"]
        if is_restructure_transfer:
            verification["non_applicable"] = "restructuring_transfer_not_to_existing_shareholders"
            verification["announced_share_ratio"] = share_ratio
            if isinstance(verification.get("ex_rights"), dict):
                verification["ex_rights"]["transfer_ratio"] = None
            share_ratio = None
        events.append({
            **base, "action_type": "transfer_share",
            "cash_per_share": None,
            "share_ratio": share_ratio,
            "rights_price": None, "rights_ratio": None,
            "verification_json": verification,
        })
    return events


def fetch_actions_for_stock(code: str, org_id: str | None, cache_dir: Path) -> dict[str, Any]:
    if not org_id:
        return {
            "status": "unavailable", "detail": "查不到：CNINFO orgId 缺失", "events": [],
            "search_log": {"code": code, "keywords": list(CNINFO_KEYWORDS)},
        }
    search_log: dict[str, Any] = {
        "code": code, "batch": "value_pilot300", "keywords": ",".join(CNINFO_KEYWORDS),
        "date_from": ACTIONS_START, "date_to": ACTIONS_END,
        "raw_hits": 0, "implementation_hits": 0, "rights_hits": 0,
        "keyword_hits": {}, "checked_on": "2026-12-20", "note": None,
    }
    cache_dir.mkdir(parents=True, exist_ok=True)
    search_cache = cache_dir / f"search_{code[:6]}.json"
    items = keyword_hits = None
    truncated = False
    if search_cache.exists():
        try:
            payload = json.loads(search_cache.read_text(encoding="utf-8"))
            if payload.get("org_id") == org_id and isinstance(payload.get("items"), list):
                items = payload["items"]
                keyword_hits = payload.get("keyword_hits") or {}
                truncated = bool(payload.get("truncated"))
        except Exception:
            items = None
    if items is None:
        try:
            items, keyword_hits, truncated = search_stock_announcements(code[:6], org_id)
        except Exception as exc:
            return {
                "status": "unavailable", "detail": f"查不到：CNINFO 检索失败 {exc}",
                "events": [], "search_log": search_log,
            }
        try:
            search_cache.write_text(json.dumps({
                "org_id": org_id, "items": items, "keyword_hits": keyword_hits,
                "truncated": truncated,
            }, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    search_log["keyword_hits"] = keyword_hits
    search_log["raw_hits"] = len(items)
    impl_items = sorted(
        [item for item in items if is_implementation_title(item["title"])],
        key=lambda x: (x["date"] or "", x["announcement_id"]))
    rights_items = sorted(
        [item for item in items if is_rights_title(item["title"])],
        key=lambda x: (x["date"] or "", x["announcement_id"]))
    correction_items = sorted(
        [item for item in items if is_correction_title(item["title"])],
        key=lambda x: (x["date"] or "", x["announcement_id"]))
    adjustment_items = sorted(
        [item for item in items if is_adjustment_title(item["title"])],
        key=lambda x: (x["date"] or "", x["announcement_id"]))
    search_log["implementation_hits"] = len(impl_items)
    search_log["rights_hits"] = len(rights_items)
    if truncated:
        search_log["note"] = "检索结果超过 10 页已截断"

    events: list[dict[str, Any]] = []
    errors: list[str] = []
    non_applicable: list[str] = []
    skipped_out: list[dict[str, str]] = []
    for item in impl_items:
        if not item.get("url"):
            errors.append(f"{item['announcement_id']}: 无 URL")
            continue
        text = ""
        try:
            text = fetch_announcement_text(item["announcement_id"], item["url"], cache_dir)
            parsed = parse_announcement_text(
                text, prefer_a_share=True, announcement_date=item["date"])
            for ev in _events_from_parsed(code, parsed, item):
                exd = date.fromisoformat(ev["ex_date"])
                if date.fromisoformat(ACTIONS_START) <= exd <= date.fromisoformat(ACTIONS_END):
                    events.append(ev)
                else:
                    skipped_out.append({"ex_date": ev["ex_date"], "announcement_id": item["announcement_id"]})
        except Exception as exc:
            title = str(item.get("title") or "")
            is_restructure_no_exrights = (
                "重整" in title and ("转增" in title or "转增" in text)
                and any(w in text for w in (
                    "不向原股东分配", "不向原股东进行分配", "不向原股东进行分配",
                    "不实施除权", "不进行除权", "不除权", "不调整除权",
                    "不享有本次转增", "不享有转增", "原股东不参与"))
            )
            if is_restructure_no_exrights:
                # 重整转增不向原股东分配且公告明示不除权：不调股数，记入非适用清单而非解析失败
                non_applicable.append(f"{item['announcement_id']} {title}")
            else:
                errors.append(f"{item['announcement_id']} {title}: {type(exc).__name__}: {exc}")

    # 更正公告：解析更正后内容并覆盖同一除权日的原事件（如取消转增、改比例、改除权口径）
    correction_notes: list[str] = []
    if correction_items:
        for citem in correction_items:
            if not citem.get("url"):
                continue
            try:
                ctext = fetch_announcement_text(citem["announcement_id"], citem["url"], cache_dir)
            except Exception:
                continue
            original = _match_original_item(citem, impl_items)
            corr_events: list[dict[str, Any]] = []
            try:
                parsed_c = parse_announcement_text(
                    ctext, prefer_a_share=True, announcement_date=citem["date"])
                for ev in _events_from_parsed(code, parsed_c, citem):
                    exd = date.fromisoformat(ev["ex_date"])
                    if date.fromisoformat(ACTIONS_START) <= exd <= date.fromisoformat(ACTIONS_END):
                        corr_events.append(ev)
            except Exception:
                # 更正公告只有“更正后”段落、没有日期：拼回原公告的股权登记日/除权日再解析
                segment = _correction_segment(ctext)
                orig_ex = orig_rec = None
                if original and original.get("url"):
                    try:
                        otext = fetch_announcement_text(
                            original["announcement_id"], original["url"], cache_dir)
                        try:
                            oparsed = parse_announcement_text(
                                otext, prefer_a_share=True, announcement_date=original["date"])
                            orig_ex = oparsed.get("ex_date")
                            orig_rec = oparsed.get("record_date")
                        except Exception:
                            orig_ex, orig_rec = _fallback_dates(otext)
                    except Exception:
                        pass
                if orig_ex:
                    combined = (
                        segment
                        + f"\n本次权益分派股权登记日为：{orig_rec or orig_ex}，除权除息日为：{orig_ex}。\n"
                    )
                    try:
                        parsed_s = parse_announcement_text(
                            combined, prefer_a_share=True, announcement_date=citem["date"])
                        for ev in _events_from_parsed(code, parsed_s, citem):
                            exd = date.fromisoformat(ev["ex_date"])
                            if date.fromisoformat(ACTIONS_START) <= exd <= date.fromisoformat(ACTIONS_END):
                                corr_events.append(ev)
                    except Exception:
                        corr_events = []
            if not corr_events:
                continue
            # 用更正事件覆盖同一除权日的原事件
            by_ex: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for ev in corr_events:
                by_ex[ev["ex_date"]].append(ev)
            for exd, cevs in by_ex.items():
                events = [ev for ev in events if ev["ex_date"] != exd]
                events.extend(cevs)
                if original:
                    oid = str(original["announcement_id"])
                    errors = [e for e in errors if not e.startswith(oid)]
                correction_notes.append(
                    f"{citem['announcement_id']} 更正覆盖 {exd}（{len(cevs)} 条）")

    # 调整/延期/取消公告：调整除权日与比例，或撤销被延期/取消的原实施公告事件
    adjustment_notes: list[str] = []
    for aitem in adjustment_items:
        if not aitem.get("url"):
            continue
        try:
            atext = fetch_announcement_text(aitem["announcement_id"], aitem["url"], cache_dir)
        except Exception:
            continue
        pairs = _adjustment_date_pairs(atext)
        ex_pair = pairs.get("ex_date")
        rec_pair = pairs.get("record_date")
        adate = str(aitem.get("date") or "")
        if ex_pair:
            old_ex, new_ex = ex_pair
            new_rec = rec_pair[1] if rec_pair else None
            old_events = [
                ev for ev in events
                if ev["ex_date"] in (old_ex, new_ex)
                and str(ev.get("announcement_date") or "") <= adate
            ]
            events = [ev for ev in events if ev not in old_events]
            new_events: list[dict[str, Any]] = []
            try:
                parsed_a = parse_announcement_text(
                    atext, prefer_a_share=True, announcement_date=aitem.get("date"))
                parsed_a["ex_date"] = new_ex
                if new_rec:
                    parsed_a["record_date"] = new_rec
                new_events = _events_from_parsed(code, parsed_a, aitem)
            except Exception:
                new_events = []
            if new_events:
                events.extend(new_events)
                adjustment_notes.append(
                    f"{aitem['announcement_id']} 调整覆盖 {old_ex}->{new_ex}（{len(new_events)} 条）")
            else:
                shifted = [
                    {
                        **ev, "ex_date": new_ex,
                        "record_date": new_rec or ev.get("record_date"),
                        "announcement_id": aitem["announcement_id"],
                        "announcement_date": aitem.get("date"),
                        "announcement_url": aitem.get("url"),
                        "description": aitem.get("title"),
                    }
                    for ev in old_events if ev["ex_date"] == old_ex
                ]
                if shifted:
                    events.extend(shifted)
                    adjustment_notes.append(
                        f"{aitem['announcement_id']} 调整除权日 {old_ex}->{new_ex}（{len(shifted)} 条）")
        else:
            old_dates = _adjustment_old_ex_dates(atext)
            removed_events = [
                ev for ev in events
                if ev["ex_date"] in old_dates and str(ev.get("announcement_date") or "") <= adate
            ]
            if removed_events and (
                    any(w in atext for w in ("另行确定", "延期", "推迟", "取消", "暂缓"))
                    or "日期" in str(aitem.get("title") or "")):
                events = [ev for ev in events if ev not in removed_events]
                adjustment_notes.append(
                    f"{aitem['announcement_id']} 调整/延期撤销原事件 {sorted(old_dates)}"
                    f"（{len(removed_events)} 条）")
            elif removed_events:
                # 仅调整比例/金额、除权日不变：用调整公告的解析结果替换同日原事件
                try:
                    parsed_a = parse_announcement_text(
                        atext, prefer_a_share=True, announcement_date=aitem.get("date"))
                    new_events = _events_from_parsed(code, parsed_a, aitem)
                except Exception:
                    new_events = []
                if new_events:
                    events = [ev for ev in events if ev not in removed_events]
                    events.extend(new_events)
                    adjustment_notes.append(
                        f"{aitem['announcement_id']} 调整比例覆盖 {sorted(old_dates)}"
                        f"（{len(new_events)} 条）")

    actual_rights = [
        item for item in rights_items
        if not any(w in item["title"] for w in ("申报稿", "说明书摘要"))
        and any(w in item["title"] for w in (
            "配股发行公告", "配股股份变动", "获配股票上市", "配股结果", "配股上市",
        ))
    ]
    if actual_rights:
        chosen = sorted(
            actual_rights,
            key=lambda x: (0 if "配股发行公告" in x["title"] else 1, x["date"] or "", x["announcement_id"]))[0]
        if not chosen.get("url"):
            errors.append(f"{chosen['announcement_id']}: 无 URL")
        else:
            try:
                rtext = fetch_announcement_text(chosen["announcement_id"], chosen["url"], cache_dir)
                rparsed = parse_rights_announcement_text(rtext)
                if date.fromisoformat(ACTIONS_START) <= date.fromisoformat(rparsed["ex_date"]) <= date.fromisoformat(ACTIONS_END):
                    events.append({
                        "code": code,
                        "ex_date": rparsed["ex_date"],
                        "record_date": rparsed.get("record_date"),
                        "announcement_date": chosen["date"],
                        "announcement_id": chosen["announcement_id"],
                        "announcement_url": chosen["url"],
                        "description": chosen["title"],
                        "source": "cninfo",
                        "action_type": "rights_issue",
                        "cash_per_share": None,
                        "share_ratio": None,
                        "rights_price": rparsed["rights_price"],
                        "rights_ratio": rparsed["rights_ratio"],
                        "verification_json": {
                            "sources": {"rights": "announcement"}, "notes": [],
                        },
                    })
                else:
                    skipped_out.append({"ex_date": rparsed["ex_date"], "announcement_id": chosen["announcement_id"]})
            except Exception as exc:
                errors.append(f"{chosen['announcement_id']} {chosen['title']}: {type(exc).__name__}: {exc}")

    dedup: dict[tuple[str, str, str], dict[str, Any]] = {}
    for ev in events:
        key = (ev["code"], ev["ex_date"], ev["action_type"])
        if key in dedup:
            old = dedup[key]
            compare = ("cash_per_share", "share_ratio", "rights_price", "rights_ratio")
            if any(old.get(f) != ev.get(f) for f in compare):
                errors.append(f"重复事件冲突 {key}")
            continue
        dedup[key] = ev
    ordered = sorted(dedup.values(), key=lambda x: (x["ex_date"], x["action_type"]))

    if errors:
        status = "partial" if ordered else "unverifiable"
        detail = f"解析/去重失败 {len(errors)} 条: {errors[:3]}"
    elif ordered:
        status = "covered"
        detail = f"实施公告 {len(impl_items)} 份，事件 {len(ordered)} 条"
        if non_applicable:
            detail += f"；重整转增不向原股东分配（不调股数）{len(non_applicable)} 份"
        if correction_notes:
            detail += "；更正公告：" + "；".join(correction_notes[:3])
        if adjustment_notes:
            detail += "；调整公告：" + "；".join(adjustment_notes[:3])
        if skipped_out:
            detail += f"；区间外事件跳过 {len(skipped_out)} 条"
    elif non_applicable:
        status = "non_applicable"
        detail = (
            f"重整转增不向原股东分配、公告明示不除权，不适用调股数 "
            f"{len(non_applicable)} 份（无适用事件）")
    elif impl_items:
        status = "unverifiable"
        detail = f"有实施公告 {len(impl_items)} 份但未解析出区间内事件"
    else:
        status = "no_event"
        detail = f"检索 {len(CNINFO_KEYWORDS)} 个关键词、区间 {ACTIONS_START}~{ACTIONS_END}，无实施公告；原始公告 {len(items)} 条"
    search_log["status"] = status
    return {
        "status": status, "detail": detail, "events": ordered, "search_log": search_log,
    }


# ---------- 校验 ----------


def validate_announcement_dates(
    conn: sqlite3.Connection,
    sample: Mapping[str, Any],
    cninfo_map: Mapping[str, Mapping[str, str]],
    *,
    sample_every: int = 5,
) -> dict[str, Any]:
    codes = sorted(s["code"] for s in sample["stocks"])
    picked = codes[::sample_every]
    checked = match = mismatch = missing = 0
    examples: list[str] = []
    mismatch_examples: list[str] = []
    for code in picked:
        org = (cninfo_map.get(code.split(".")[0]) or {}).get("org_id")
        life = conn.execute(
            "SELECT delist_date FROM stock_life WHERE code=?", (code,)).fetchone()
        delist_date = life[0] if life else None
        # 取该股退市前（仍在 A 股上市期间）最近两期年报做核对；退市后 F10 仍可能有老三板
        # 报告，但巨潮不收录，不能作为上市期间公告日校验样本。
        params: list[Any] = [code]
        cond = "code=? AND report_date LIKE '%-12-31' AND notice_date IS NOT NULL"
        if delist_date:
            cond += " AND notice_date <= ?"
            params.append(delist_date)
        annual_reports = [dict(r) for r in conn.execute(
            f"SELECT report_date, notice_date FROM financial_reports WHERE {cond} "
            "ORDER BY report_date DESC LIMIT 2", params)]
        for report in reversed(annual_reports):
            year = int(str(report["report_date"])[:4])
            if not org:
                missing += 1
                examples.append(f"{code} {year} CNINFO orgId 缺失")
                continue
            try:
                items = sources.cninfo_query(
                    code, org, "年度报告",
                    date_from=f"{year + 1}-01-01", date_to=f"{year + 1}-12-31", page_size=30)
                dates = sources.parse_cninfo_annual_dates(items, year)
            except Exception as exc:
                missing += 1
                examples.append(f"{code} {year} 巨潮查不到: {exc}")
                continue
            if not dates:
                missing += 1
                examples.append(f"{code} {year} 巨潮未检索到年报公告")
                continue
            checked += 1
            cn_dates = sorted({d for d, _ in dates})
            if report["notice_date"] in cn_dates:
                match += 1
            else:
                mismatch += 1
                msg = f"{code} {year} F10={report['notice_date']} 巨潮={','.join(cn_dates)}"
                mismatch_examples.append(msg)
                if len(examples) < 20:
                    examples.append(msg)
            time.sleep(0.03)
    return {
        "sampled_stocks": len(picked), "n": checked, "match": match,
        "mismatch": mismatch, "missing": missing, "examples": examples[:20],
        "mismatch_examples": mismatch_examples[:20],
    }


def validate_valuation_vs_raw(
    conn: sqlite3.Connection,
    raw_start: str | None = None,
    pre2021_raw_db: Path | str | None = None,
) -> dict[str, Any]:
    pairs = match = mismatch = 0
    mismatch_examples: list[str] = []
    valuation_dates = 0
    missing_raw = 0
    unchecked_pre_raw = 0
    unchecked_pre_raw_stocks: set[str] = set()
    stocks_compared = 0
    raw_missing_stocks: list[str] = []
    pre2021_pairs = pre2021_match = pre2021_mismatch = 0
    pre2021_missing_raw = 0
    pre2021_stocks_checked = 0
    pre_conn = None
    pre_path = Path(pre2021_raw_db) if pre2021_raw_db else None
    if pre_path and pre_path.exists():
        pre_conn = sqlite3.connect(f"file:{pre_path}?mode=ro", uri=True)
        pre_conn.row_factory = sqlite3.Row
    codes = [r[0] for r in conn.execute("SELECT code FROM stocks ORDER BY code")]
    for code in codes:
        val_rows = list(conn.execute(
            "SELECT trade_date, close_price FROM valuation_daily WHERE code=? ORDER BY trade_date", (code,)))
        raw_close = {
            r[0]: r[1] for r in conn.execute(
                "SELECT trade_date, close FROM raw_bars WHERE code=?", (code,))
        }
        pre_close = {}
        if pre_conn is not None:
            pre_close = {
                r[0]: r[1] for r in pre_conn.execute(
                    "SELECT trade_date, close FROM raw_bars WHERE code=? AND trade_date < ?",
                    (code, raw_start or "2021-01-04"))
            }
        if not val_rows:
            continue
        if not raw_close and not pre_close:
            raw_missing_stocks.append(code)
            continue
        stocks_compared += 1
        if pre_close:
            pre2021_stocks_checked += 1
        for trade_date, close_price in val_rows:
            valuation_dates += 1
            if raw_start and str(trade_date)[:10] < raw_start:
                if pre_close:
                    raw_value = pre_close.get(trade_date)
                    if raw_value is None:
                        pre2021_missing_raw += 1
                        missing_raw += 1
                        continue
                    pre2021_pairs += 1
                    pairs += 1
                    if close_price is not None and abs(float(close_price) - float(raw_value)) <= 1e-6:
                        pre2021_match += 1
                        match += 1
                    else:
                        pre2021_mismatch += 1
                        mismatch += 1
                        if len(mismatch_examples) < 10:
                            mismatch_examples.append(
                                f"{code} {trade_date} 估值={close_price} raw(2018-2020)={raw_value}")
                    continue
                unchecked_pre_raw += 1
                unchecked_pre_raw_stocks.add(code)
                continue
            raw_value = raw_close.get(trade_date)
            if raw_value is None:
                missing_raw += 1
                continue
            pairs += 1
            if close_price is not None and abs(float(close_price) - float(raw_value)) <= 1e-6:
                match += 1
            else:
                mismatch += 1
                if len(mismatch_examples) < 10:
                    mismatch_examples.append(f"{code} {trade_date} 估值={close_price} raw={raw_value}")
    if pre_conn is not None:
        pre_conn.close()
    removed = conn.execute("SELECT COUNT(*), COUNT(DISTINCT code) FROM valuation_suspension_removed").fetchone()
    return {
        "raw_start": raw_start,
        "pre2021_raw_db": str(pre_path) if pre_path else None,
        "stocks_compared": stocks_compared, "valuation_dates": valuation_dates,
        "n": pairs, "match": match, "mismatch": mismatch, "missing_raw": missing_raw,
        "unchecked_pre_raw": unchecked_pre_raw,
        "unchecked_pre_raw_stocks": len(unchecked_pre_raw_stocks),
        "pre2021_stocks_checked": pre2021_stocks_checked,
        "pre2021_n": pre2021_pairs, "pre2021_match": pre2021_match,
        "pre2021_mismatch": pre2021_mismatch, "pre2021_missing_raw": pre2021_missing_raw,
        "raw_unavailable_stocks": raw_missing_stocks,
        "suspension_removed": removed[0], "suspension_removed_stocks": removed[1],
        "examples": mismatch_examples,
    }


def validate_dividend_vs_raw(
    conn: sqlite3.Connection, raw_start: str | None = None
) -> dict[str, Any]:
    rows = list(conn.execute(
        "SELECT code, ex_date, action_type, cash_per_share, share_ratio, rights_price, rights_ratio, "
        "verification_json FROM corporate_actions ORDER BY code, ex_date, action_type"))
    grouped: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        grouped[(row["code"], row["ex_date"])].append(row)
    total_events = len(rows)
    checked = 0
    ex_missing_raw = 0
    prev_missing_raw = 0
    reference_unavailable = 0
    unchecked_pre_raw = 0
    gaps: list[float] = []
    examples: list[str] = []
    for (code, ex_date), actions in sorted(grouped.items()):
        if raw_start and str(ex_date)[:10] < raw_start:
            unchecked_pre_raw += len(actions)
            continue
        raw_rows = list(conn.execute(
            "SELECT trade_date, open, close FROM raw_bars WHERE code=? AND trade_date<=? "
            "ORDER BY trade_date DESC LIMIT 2", (code, ex_date)))
        if not raw_rows or raw_rows[0]["trade_date"] != ex_date:
            ex_missing_raw += len(actions)
            if len(examples) < 10:
                examples.append(f"{code} {ex_date} raw 无除权日行情")
            continue
        prev_close = None
        for row in raw_rows:
            if row["trade_date"] < ex_date:
                prev_close = row["close"]
                break
        if prev_close is None or prev_close <= 0:
            prev_missing_raw += len(actions)
            continue
        def _ex_rights(a: sqlite3.Row) -> dict[str, Any]:
            try:
                return (json.loads(a["verification_json"] or "{}").get("ex_rights") or {})
            except (TypeError, ValueError):
                return {}

        cash = 0.0
        share_ratio = 0.0
        for a in actions:
            exr = _ex_rights(a)
            if a["action_type"] == "cash_dividend":
                value = exr.get("cash_per_share")
                cash += float(value if value is not None else (a["cash_per_share"] or 0.0))
            elif a["action_type"] in ("bonus_share", "transfer_share"):
                key = "bonus_ratio" if a["action_type"] == "bonus_share" else "transfer_ratio"
                value = exr.get(key)
                share_ratio += float(value if value is not None else (a["share_ratio"] or 0.0))
        rights = [a for a in actions if a["action_type"] == "rights_issue"]
        rights_ratio = sum(float(a["rights_ratio"] or 0.0) for a in rights)
        rights_cost = sum(float(a["rights_ratio"] or 0.0) * float(a["rights_price"] or 0.0) for a in rights)
        denom = 1.0 + share_ratio + rights_ratio
        if denom <= 0:
            reference_unavailable += len(actions)
            continue
        reference = (float(prev_close) - cash + rights_cost) / denom
        if reference <= 0:
            reference_unavailable += len(actions)
            continue
        raw_open = raw_rows[0]["open"]
        if raw_open is None:
            reference_unavailable += len(actions)
            continue
        gap = (float(raw_open) - reference) / reference
        gaps.append(gap)
        checked += len(actions)
        if abs(gap) > 0.2 and len(examples) < 10:
            examples.append(
                f"{code} {ex_date} 前收={prev_close} 理论参考={reference:.4f} raw开={raw_open} 偏离={gap:.2%}")
    abs_sorted = sorted(abs(g) for g in gaps)
    signed_sorted = sorted(gaps)
    mean_abs_gap = (sum(abs(g) for g in gaps) / len(gaps)) if gaps else None
    median_abs_gap = abs_sorted[len(abs_sorted) // 2] if abs_sorted else None
    median_signed_gap = signed_sorted[len(signed_sorted) // 2] if signed_sorted else None
    return {
        "raw_start": raw_start,
        "events": total_events, "ex_dates": len(grouped), "checked": checked,
        "ex_date_missing_raw": ex_missing_raw, "prev_close_missing_raw": prev_missing_raw,
        "reference_unavailable": reference_unavailable, "unchecked_pre_raw": unchecked_pre_raw,
        "mean_abs_gap": mean_abs_gap,
        "median_abs_gap": median_abs_gap,
        "median_signed_gap": median_signed_gap,
        "max_abs_gap": max((abs(g) for g in gaps), default=None),
        "examples": examples,
    }
