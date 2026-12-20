"""价投 PoC 免费数据源适配与解析。

数据源（全部免费、本环境实测）：
* 东方财富 datacenter-web：RPT_VALUEANALYSIS_DET（日频估值）、RPT_SHAREBONUS_DET（分红送转）。
  不使用 RPT_DMSK_FN_* 的 NOTICE_DATE（用户明确要求，该字段整体晚约一年）。
* 东方财富 F10（emweb）：CompanySurvey（上市日/行业）、ZYZBAjaxNew（主要指标/ROE/ROIC）、
  lrb/zcfzb/xjllb AjaxNew（三表 + NOTICE_DATE）。
* 巨潮资讯网 CNINFO：风险警示、终止上市、配股公告 PDF 原文；年度报告公告日抽样核对。
* 同花顺 d.10jqka.com.cn：raw 日线（停牌填充判定、估值收盘价对照）。
* 中证指数官网 csindex：中证全指全收益 H00985。本环境 urllib 报 SSL EOF，
  实测需 curl --http1.1 + 重试；不退回 000985 价格指数。
"""

from __future__ import annotations

import ast
import gzip
import json
import re
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from stockpassion import http as http_client
from stockpassion.actions_parse import parse_rights_announcement_text
from stockpassion.sources import ths
from stockpassion.value_poc.rules import effective_trading_day

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

EASTMONEY_DATACENTER = "https://datacenter-web.eastmoney.com/api/data/v1/get"
EASTMONEY_F10 = "https://emweb.securities.eastmoney.com/PC_HSF10"
CNINFO_QUERY = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
CNINFO_STOCK_LIST = "https://www.cninfo.com.cn/new/data/szse_stock.json"
CSINDEX_H00985 = "https://www.csindex.com.cn/csindex-home/perf/index-perf"

SOURCE_VALUATION = "eastmoney_rpt_valueanalysis_det"
SOURCE_SHAREBONUS = "eastmoney_rpt_sharebonus_det"
SOURCE_F10_SURVEY = "eastmoney_f10_company_survey"
SOURCE_F10_ZYRB = "eastmoney_f10_zyzb"
SOURCE_F10_STATEMENTS = "eastmoney_f10_three_statements"
SOURCE_CNINFO = "cninfo"
SOURCE_THS = "ths_raw"
SOURCE_CSINDEX = "csindex_h00985"

CN_ZONE = timezone(timedelta(hours=8))


class SourceFetchError(RuntimeError):
    """外部来源抓取失败；调用方必须记录为查不到，不得静默换源。"""


def _get_json(
    url: str,
    *,
    data: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 30.0,
    retries: int = 4,
    backoff: float = 0.8,
) -> Any:
    request_headers = {"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "gzip"}
    if data is not None:
        request_headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    if headers:
        request_headers.update(headers)
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=request_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
            return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code in (400, 404):
                break
            if attempt + 1 < retries:
                time.sleep(backoff * (attempt + 1))
        except Exception as exc:  # 网络/TLS/JSON 统一重试
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(backoff * (attempt + 1))
    raise SourceFetchError(f"抓取失败({retries}次): {url} 最后错误: {last_error!r}")


def _to_float(value: Any) -> float | None:
    if value is None or value == "" or value == "-":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _date10(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if len(text) < 10:
        return None
    return text[:10]


# ---------- 东方财富 datacenter：分页抓取 ----------


def fetch_datacenter_report(
    report_name: str,
    filter_expr: str,
    *,
    page_size: int = 500,
    sort_columns: str | None = None,
    sort_types: int | None = None,
    max_pages: int = 40,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    page = 1
    while page <= max_pages:
        params: dict[str, Any] = {
            "reportName": report_name,
            "columns": "ALL",
            "filter": filter_expr,
            "pageNumber": page,
            "pageSize": page_size,
        }
        if sort_columns:
            params["sortColumns"] = sort_columns
            params["sortTypes"] = sort_types if sort_types is not None else 1
        url = f"{EASTMONEY_DATACENTER}?{urllib.parse.urlencode(params)}"
        payload = _get_json(url)
        if not payload.get("success"):
            message = str(payload.get("message") or "")
            if message == "返回数据为空" or payload.get("code") == 9201:
                return rows  # 来源明确无记录（例如无分红历史/退市股无估值），按空结果处理
            raise SourceFetchError(
                f"datacenter {report_name} 返回失败: {payload.get('message')!r} filter={filter_expr}")
        result = payload.get("result") or {}
        data = result.get("data") or []
        rows.extend(data)
        pages = int(result.get("pages") or 0)
        if page >= pages or not data:
            break
        page += 1
        time.sleep(0.08)
    return rows


# ---------- 估值 / 分红送转 ----------


def parse_valuation_row(row: Mapping[str, Any], code: str) -> dict[str, Any]:
    return {
        "code": code,
        "trade_date": _date10(row.get("TRADE_DATE")),
        "close_price": _to_float(row.get("CLOSE_PRICE")),
        "pe_ttm": _to_float(row.get("PE_TTM")),
        "pb_mrq": _to_float(row.get("PB_MRQ")),
        "total_market_cap": _to_float(row.get("TOTAL_MARKET_CAP")),
        "float_market_cap": _to_float(row.get("NOTLIMITED_MARKETCAP_A")),
        "total_shares": _to_float(row.get("TOTAL_SHARES")),
        "free_shares_a": _to_float(row.get("FREE_SHARES_A")),
        "change_rate": _to_float(row.get("CHANGE_RATE")),
        "board_name": row.get("BOARD_NAME"),
        "source": SOURCE_VALUATION,
    }


def fetch_valuation_history(code: str, start_date: str, end_date: str) -> list[dict[str, Any]]:
    body = code.split(".")[0]
    filter_expr = (
        f'(SECURITY_CODE="{body}")'
        f"(TRADE_DATE>='{start_date}')(TRADE_DATE<='{end_date}')"
    )
    raw = fetch_datacenter_report(
        "RPT_VALUEANALYSIS_DET", filter_expr,
        page_size=500, sort_columns="TRADE_DATE", sort_types=1)
    by_date: dict[str, dict[str, Any]] = {}
    for item in raw:
        parsed = parse_valuation_row(item, code)
        if parsed["trade_date"]:
            by_date[parsed["trade_date"]] = parsed
    return [by_date[key] for key in sorted(by_date)]


def parse_sharebonus_rows(rows: Iterable[Mapping[str, Any]], code: str) -> list[dict[str, Any]]:
    """把东财 RPT_SHAREBONUS_DET 解析为公司行为事件。

    单位：PRETAX_BONUS_RMB / BONUS_RATIO / IT_RATIO 均为“每 10 股”口径，
    入库时换算为每股（除以 10）。只保留已实施且有除权除息日的记录。
    """
    actions: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        progress = str(row.get("ASSIGN_PROGRESS") or "")
        if "实施" not in progress:
            continue
        ex_date = _date10(row.get("EX_DIVIDEND_DATE"))
        if not ex_date:
            continue
        cash10 = _to_float(row.get("PRETAX_BONUS_RMB"))
        bonus10 = _to_float(row.get("BONUS_RATIO"))
        transfer10 = _to_float(row.get("IT_RATIO"))
        base = {
            "code": code,
            "ex_date": ex_date,
            "record_date": _date10(row.get("EQUITY_RECORD_DATE")),
            "plan_notice_date": _date10(row.get("PLAN_NOTICE_DATE")),
            "announcement_date": _date10(row.get("NOTICE_DATE")),
            "description": row.get("IMPL_PLAN_PROFILE"),
            "announcement_id": None,
            "announcement_url": None,
            "source": SOURCE_SHAREBONUS,
        }
        if cash10 is not None and cash10 > 0:
            actions[(ex_date, "cash_dividend")] = {
                **base,
                "action_type": "cash_dividend",
                "cash_per_share": round(cash10 / 10.0, 10),
                "share_ratio": None,
                "rights_price": None,
                "rights_ratio": None,
            }
        if bonus10 is not None and bonus10 > 0:
            actions[(ex_date, "bonus_share")] = {
                **base,
                "action_type": "bonus_share",
                "cash_per_share": None,
                "share_ratio": round(bonus10 / 10.0, 10),
                "rights_price": None,
                "rights_ratio": None,
            }
        if transfer10 is not None and transfer10 > 0:
            actions[(ex_date, "transfer_share")] = {
                **base,
                "action_type": "transfer_share",
                "cash_per_share": None,
                "share_ratio": round(transfer10 / 10.0, 10),
                "rights_price": None,
                "rights_ratio": None,
            }
    return [actions[key] for key in sorted(actions)]


def fetch_sharebonus(code: str) -> list[dict[str, Any]]:
    body = code.split(".")[0]
    raw = fetch_datacenter_report(
        "RPT_SHAREBONUS_DET", f'(SECURITY_CODE="{body}")',
        page_size=100, sort_columns="REPORT_DATE", sort_types=-1)
    return parse_sharebonus_rows(raw, code)


# ---------- 东方财富 F10：公司资料 / 指标 / 三表 ----------


def _f10_prefix(code: str) -> str:
    body, exchange = code.split(".")
    return f"{exchange.upper()}{body}"


def parse_company_survey(payload: Mapping[str, Any], code: str) -> dict[str, Any]:
    jbzl = (payload.get("jbzl") or [{}])[0]
    fxxg = (payload.get("fxxg") or [{}])[0]
    return {
        "code": code,
        "name": jbzl.get("SECURITY_NAME_ABBR"),
        "org_name": jbzl.get("ORG_NAME"),
        "industry": jbzl.get("EM2016"),
        "industry_csrc": jbzl.get("INDUSTRYCSRC1"),
        "listing_date": _date10(fxxg.get("LISTING_DATE")),
        "listing_source": f"{SOURCE_F10_SURVEY}.fxxg.LISTING_DATE",
    }


def fetch_company_survey(code: str) -> dict[str, Any]:
    url = f"{EASTMONEY_F10}/CompanySurvey/PageAjax?code={_f10_prefix(code)}"
    payload = _get_json(url)
    parsed = parse_company_survey(payload, code)
    if not parsed.get("name"):
        raise SourceFetchError(f"公司资料为空: {code}")
    return parsed


def parse_zyzb_rows(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for row in payload.get("data") or []:
        report_date = _date10(row.get("REPORT_DATE"))
        report_type = str(row.get("REPORT_TYPE") or "")
        rows.append({
            "report_date": report_date,
            "report_type": report_type,
            "notice_date": _date10(row.get("NOTICE_DATE")),
            "org_type": row.get("ORG_TYPE"),
            "roe_weighted": _to_float(row.get("ROEJQ")),
            "roic": _to_float(row.get("ROIC")),
            "debt_ratio": _to_float(row.get("ZCFZL")),
            "revenue": _to_float(row.get("TOTALOPERATEREVE")),
            "parent_net_profit": _to_float(row.get("PARENTNETPROFIT")),
        })
    return rows


def fetch_zyzb(code: str) -> list[dict[str, Any]]:
    url = (
        f"{EASTMONEY_F10}/NewFinanceAnalysis/ZYZBAjaxNew?"
        f"type=1&code={_f10_prefix(code)}"
    )
    payload = _get_json(url)
    rows = parse_zyzb_rows(payload)
    if not rows:
        raise SourceFetchError(f"主要指标为空: {code}")
    return rows


def company_type_for(org_type: str | None) -> int:
    mapping = {"银行": 3, "保险": 2, "证券": 1}
    return mapping.get(org_type or "", 4)


_STATEMENT_ENDPOINT = {
    "income": "lrbAjaxNew",
    "balance": "zcfzbAjaxNew",
    "cashflow": "xjllbAjaxNew",
}


def parse_statement_rows(payload: Mapping[str, Any], statement: str) -> list[dict[str, Any]]:
    parsed = []
    for row in payload.get("data") or []:
        report_date = _date10(row.get("REPORT_DATE"))
        base = {
            "report_date": report_date,
            "notice_date": _date10(row.get("NOTICE_DATE")),
            "report_type": str(row.get("REPORT_TYPE") or ""),
        }
        if statement == "income":
            base.update({
                "revenue": _to_float(row.get("TOTAL_OPERATE_INCOME")) or _to_float(row.get("OPERATE_INCOME")),
                "parent_net_profit": _to_float(row.get("PARENT_NETPROFIT")),
                "total_profit": _to_float(row.get("TOTAL_PROFIT")),
                "income_tax": _to_float(row.get("INCOME_TAX")),
            })
        elif statement == "balance":
            base.update({
                "total_assets": _to_float(row.get("TOTAL_ASSETS")),
                "total_liabilities": _to_float(row.get("TOTAL_LIABILITIES")),
                "total_equity": _to_float(row.get("TOTAL_EQUITY")),
                "total_parent_equity": _to_float(row.get("TOTAL_PARENT_EQUITY")),
            })
        elif statement == "cashflow":
            base.update({
                "netcash_operate": _to_float(row.get("NETCASH_OPERATE")),
                "construct_long_asset": _to_float(row.get("CONSTRUCT_LONG_ASSET")),
            })
        else:
            raise ValueError(f"未知报表: {statement}")
        parsed.append(base)
    return parsed


def fetch_statements(
    code: str,
    org_type: str | None,
    report_dates: Iterable[str],
) -> dict[str, list[dict[str, Any]]]:
    dates = ",".join(report_dates)
    company_type = company_type_for(org_type)
    result: dict[str, list[dict[str, Any]]] = {}
    for statement, endpoint in _STATEMENT_ENDPOINT.items():
        url = (
            f"{EASTMONEY_F10}/NewFinanceAnalysis/{endpoint}?"
            f"companyType={company_type}&reportDateType=0&reportType=1"
            f"&dates={dates}&code={_f10_prefix(code)}"
        )
        payload = _get_json(url)
        result[statement] = parse_statement_rows(payload, statement)
    return result


def build_financial_reports(
    code: str,
    *,
    zyzb_rows: Iterable[Mapping[str, Any]],
    statements: Mapping[str, list[Mapping[str, Any]]],
    calendar_days: list[str],
    report_dates: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """合并 F10 主要指标与三表为 PIT 年报事实；公告日取最晚可得并记一致性。"""
    target_dates = set(report_dates or ("2022-12-31", "2023-12-31", "2024-12-31", "2025-12-31"))
    zyzb_by_date = {r["report_date"]: r for r in zyzb_rows if r.get("report_date") in target_dates}
    stmt_by_date: dict[str, dict[str, Mapping[str, Any]]] = {}
    for statement in ("income", "balance", "cashflow"):
        for row in statements.get(statement, []):
            rd = row.get("report_date")
            if rd in target_dates:
                stmt_by_date.setdefault(rd, {})[statement] = row

    rows: list[dict[str, Any]] = []
    for report_date in sorted(target_dates):
        zyzb = zyzb_by_date.get(report_date)
        stmts = stmt_by_date.get(report_date, {})
        if zyzb is None and not stmts:
            continue
        income = stmts.get("income", {})
        balance = stmts.get("balance", {})
        cashflow = stmts.get("cashflow", {})
        notices = {
            "zyzb": (zyzb or {}).get("notice_date"),
            "income": income.get("notice_date"),
            "balance": balance.get("notice_date"),
            "cashflow": cashflow.get("notice_date"),
        }
        non_null = [(k, v) for k, v in notices.items() if v]
        if not non_null:
            notice_date = None
            consistency = "notice_date查不到"
            effective = None
        else:
            notice_date = max(v for _, v in non_null)
            distinct = sorted(set(v for _, v in non_null))
            if len(distinct) == 1:
                consistency = f"consistent({distinct[0]}; 来源={','.join(k for k,_ in non_null)})"
            else:
                detail = ",".join(f"{k}={v}" for k, v in non_null)
                consistency = f"mismatch({detail}; 取最晚={notice_date})"
            effective = effective_trading_day(notice_date, calendar_days)
        ocf = cashflow.get("netcash_operate")
        capex = cashflow.get("construct_long_asset")
        fcf = (ocf - capex) if (ocf is not None and capex is not None) else None
        rows.append({
            "code": code,
            "report_date": report_date,
            "report_type": (zyzb or {}).get("report_type") or "年报",
            "notice_date": notice_date,
            "effective_date": effective,
            "notice_consistency": consistency,
            "org_type": (zyzb or {}).get("org_type"),
            "roe_weighted": (zyzb or {}).get("roe_weighted"),
            "roic": (zyzb or {}).get("roic"),
            "debt_ratio": (zyzb or {}).get("debt_ratio"),
            "revenue": (zyzb or {}).get("revenue") or income.get("revenue"),
            "parent_net_profit": income.get("parent_net_profit") if income else (zyzb or {}).get("parent_net_profit"),
            "total_profit": income.get("total_profit"),
            "income_tax": income.get("income_tax"),
            "total_assets": balance.get("total_assets"),
            "total_liabilities": balance.get("total_liabilities"),
            "total_equity": balance.get("total_equity"),
            "total_parent_equity": balance.get("total_parent_equity"),
            "netcash_operate": ocf,
            "construct_long_asset": capex,
            "free_cash_flow": fcf,
            "source": f"{SOURCE_F10_STATEMENTS}+{SOURCE_F10_ZYRB}",
        })
    return rows


# ---------- 巨潮 CNINFO ----------


def fetch_cninfo_stock_list() -> dict[str, dict[str, str]]:
    payload = _get_json(CNINFO_STOCK_LIST)
    return {
        str(row.get("code")): {
            "org_id": str(row.get("orgId") or ""),
            "name": str(row.get("zwjc") or ""),
        }
        for row in payload.get("stockList", [])
        if row.get("code") and row.get("orgId")
    }


def cninfo_query(
    code: str,
    org_id: str,
    keyword: str,
    *,
    date_from: str = "2023-01-01",
    date_to: str = "2026-12-20",
    page_size: int = 30,
) -> list[dict[str, Any]]:
    column, plate = ("sse", "sh") if code.startswith("6") else ("szse", "sz")
    items: list[dict[str, Any]] = []
    page = 1
    while page <= 10:
        body = urllib.parse.urlencode({
            "pageNum": page,
            "pageSize": page_size,
            "column": column,
            "tabName": "fulltext",
            "plate": plate,
            "stock": f"{code.split('.')[0]},{org_id}",
            "searchkey": keyword,
            "secDate": "",
            "tdate": "",
            "type": "",
            "category": "",
            "trade": "",
            "seDate": f"{date_from}~{date_to}",
        }).encode()
        payload = _get_json(CNINFO_QUERY, data=body)
        items.extend(parse_cninfo_announcement_items(payload))
        if not payload.get("hasMore"):
            break
        page += 1
        time.sleep(0.1)
    return items


def parse_cninfo_announcement_items(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for item in payload.get("announcements") or []:
        ts = item.get("announcementTime")
        if ts:
            day = datetime.fromtimestamp(int(ts) / 1000, tz=CN_ZONE).date().isoformat()
        else:
            day = None
        adjunct = item.get("adjunctUrl") or ""
        items.append({
            "announcement_id": str(item.get("announcementId")),
            "title": str(item.get("announcementTitle") or "").strip(),
            "date": day,
            "url": "https://static.cninfo.com.cn/" + adjunct if adjunct else None,
        })
    return items


def fetch_pdf_text(url: str, *, cache_dir: Path | None = None, name: str | None = None) -> str:
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / f"{name or url.rsplit('/', 1)[-1]}.txt"
        if cache_file.exists() and cache_file.stat().st_size > 0:
            return cache_file.read_text(encoding="utf-8", errors="replace")
    headers = {"User-Agent": UA, "Accept": "*/*"}
    last_error: Exception | None = None
    pdf_bytes = b""
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=45) as resp:
                pdf_bytes = resp.read()
            if len(pdf_bytes) > 500:
                break
            last_error = RuntimeError(f"PDF 过小({len(pdf_bytes)} bytes)")
        except Exception as exc:
            last_error = exc
        time.sleep(0.6 * (attempt + 1))
    else:
        raise SourceFetchError(f"公告下载失败: {url} 最后错误: {last_error!r}")
    with tempfile.TemporaryDirectory() as tmpdir:
        pdf_path = Path(tmpdir) / "ann.pdf"
        txt_path = Path(tmpdir) / "ann.txt"
        pdf_path.write_bytes(pdf_bytes)
        result = subprocess.run(
            ["pdftotext", "-layout", str(pdf_path), str(txt_path)],
            capture_output=True, text=True, timeout=60)
        if result.returncode != 0 or not txt_path.exists():
            raise SourceFetchError(f"pdftotext 失败: {url} {result.stderr[:120]}")
        text = txt_path.read_text(encoding="utf-8", errors="replace")
    if cache_dir is not None:
        cache_file = cache_dir / f"{name or url.rsplit('/', 1)[-1]}.txt"
        cache_file.write_text(text, encoding="utf-8")
    return text


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text)


def parse_risk_announcement(title: str, text: str) -> dict[str, Any] | None:
    """解析 ST/风险警示实施或撤销公告的生效日；申请/进展/提示类返回 None。"""
    if "风险警示" not in title:
        return None
    if any(word in title for word in ("申请撤销", "可能", "进展", "提示", "回复", "问询", "法律意见", "核查")):
        return None
    is_revoke = "撤销" in title
    is_impl = ("实施" in title) and not is_revoke
    if not (is_revoke or is_impl):
        return None
    compact = _compact(text)
    effective = None
    patterns = (
        r"(?:起始日|生效日)[^0-9]{0,16}(\d{4})年(\d{1,2})月(\d{1,2})日",
        r"自(\d{4})年(\d{1,2})月(\d{1,2})日起(?:被)?(?:实施|撤销)",
        r"(\d{4})年(\d{1,2})月(\d{1,2})日起(?:被)?(?:实施|撤销)其他风险警示",
    )
    for pattern in patterns:
        match = re.search(pattern, compact)
        if match:
            year, month, day = (int(x) for x in match.groups())
            effective = date(year, month, day).isoformat()
            break
    if effective is None:
        return None
    return {
        "effective_date": effective,
        "is_st": not is_revoke,
        "reason": title,
    }


def parse_delisting_date(text: str) -> str | None:
    compact = _compact(text)
    patterns = (
        r"终止上市日期为(\d{4})年(\d{1,2})月(\d{1,2})日",
        r"终止上市暨摘牌日为(\d{4})年(\d{1,2})月(\d{1,2})日",
        r"将于(\d{4})年(\d{1,2})月(\d{1,2})日终止上市",
        r"自(\d{4})年(\d{1,2})月(\d{1,2})日起(?:终止上市|不再)",
        r"(\d{4})年(\d{1,2})月(\d{1,2})日起终止上市",
    )
    for pattern in patterns:
        match = re.search(pattern, compact)
        if match:
            year, month, day = (int(x) for x in match.groups())
            return date(year, month, day).isoformat()
    return None


def extract_rights_action(text: str, code: str, meta: Mapping[str, Any]) -> dict[str, Any] | None:
    try:
        parsed = parse_rights_announcement_text(text)
    except Exception:
        return None
    return {
        "code": code,
        "ex_date": parsed["ex_date"],
        "action_type": "rights_issue",
        "cash_per_share": None,
        "share_ratio": None,
        "rights_price": parsed["rights_price"],
        "rights_ratio": parsed["rights_ratio"],
        "record_date": parsed.get("record_date"),
        "plan_notice_date": None,
        "announcement_date": meta.get("date"),
        "description": meta.get("title"),
        "announcement_id": meta.get("announcement_id"),
        "announcement_url": meta.get("url"),
        "source": SOURCE_CNINFO,
    }


def parse_cninfo_annual_dates(items: Iterable[Mapping[str, Any]], year: int) -> list[tuple[str, str]]:
    """从 CNINFO 公告列表筛出目标年度报告正文（排除摘要/英文/问询/更正/回复/补充）。"""
    out = []
    for item in items:
        title = str(item.get("title") or "")
        if "年度报告" not in title:
            continue
        if f"{year}年年度报告" not in title and f"{year}年度报告" not in title:
            continue
        if any(word in title for word in (
                "摘要", "英文", "问询", "更正", "回复", "补充", "说明", "披露监管", "H股", "债券")):
            continue
        if item.get("date"):
            out.append((str(item["date"]), title))
    return out


# ---------- 同花顺 raw 日线 ----------


def fetch_ths_raw(
    code: str,
    years: Iterable[int],
    *,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[str, Any]:
    headers = {"Referer": "https://stockpage.10jqka.com.cn/"}
    # 优先用全历史 0.js（一只票一次请求）；失败再退回分年同源请求。
    full_url = ths.full_history_url(code)
    try:
        full_text = http_client.fetch_text(full_url, headers=headers, timeout=30, retries=4, backoff=1.2)
        bars = ths.parse_payload(
            full_text, code=code, adjust="raw",
            date_from=date_from or date(2022, 1, 1),
            date_to=date_to or date(2026, 12, 31),
            include_turnover_rate=False,
        )
        if bars:
            rows = [{
                "code": code,
                "trade_date": bar.trade_date.isoformat(),
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
                "amount": bar.amount,
                "source": SOURCE_THS,
            } for bar in bars]
            return {"status": "ok", "rows": rows, "errors": []}
        full_error = "同花顺 0.js 返回空（可能已退市或尚未上市）"
    except http_client.NotFoundError:
        full_error = "同花顺 0.js 404（可能已退市）"
    except Exception as full_exc:
        full_error = str(full_exc)

    rows: list[dict[str, Any]] = []
    errors: list[str] = [f"0.js: {full_error}"]
    for year in years:
        url = ths.url_for(code, "raw", year)
        try:
            text = http_client.fetch_text(url, headers=headers, timeout=25, retries=4, backoff=1.2)
        except http_client.NotFoundError:
            continue  # 未上市/退市年份无数据
        except Exception as exc:
            errors.append(f"{year}: {exc}")
            continue
        try:
            bars = ths.parse_payload(
                text, code=code, adjust="raw",
                date_from=date_from or date(year, 1, 1),
                date_to=date_to or date(year, 12, 31),
                include_turnover_rate=False,
            )
        except Exception as exc:
            errors.append(f"{year}: 解析失败 {exc}")
            continue
        for bar in bars:
            rows.append({
                "code": code,
                "trade_date": bar.trade_date.isoformat(),
                "open": bar.open,
                "high": bar.high,
                "low": bar.low,
                "close": bar.close,
                "volume": bar.volume,
                "amount": bar.amount,
                "source": SOURCE_THS,
            })
    if rows:
        return {"status": "ok", "rows": rows, "errors": errors}
    reason = "; ".join(errors) if errors else "同花顺 raw 返回空/404（可能已退市）"
    return {"status": "unavailable", "rows": [], "errors": errors, "detail": reason}


# ---------- 中证全指全收益 H00985 ----------


def fetch_h00985(calendar_days: Iterable[str], *, start_date: str = "20230101", end_date: str = "20261231") -> dict[str, Any]:
    """抓取 H00985 并按交易日历过滤，返回 960 行。"""
    url = (
        f"{CSINDEX_H00985}?indexCode=H00985"
        f"&startDate={start_date.replace('-', '')}&endDate={end_date.replace('-', '')}"
    )
    last_error: str | None = None
    payload: dict[str, Any] | None = None
    for attempt in range(20):
        try:
            proc = subprocess.run(
                ["curl", "-s", "--http1.1", "-m", "40", "-A", UA, url],
                capture_output=True, text=True, timeout=55)
            body = proc.stdout or ""
            if proc.returncode == 0 and body.startswith("{") and len(body) > 1000:
                payload = json.loads(body)
                break
            last_error = f"curl rc={proc.returncode} stderr={proc.stderr[:120]!r} bytes={len(body)}"
        except Exception as exc:
            last_error = repr(exc)
        time.sleep(1.0)
    if payload is None:
        return {"status": "unavailable", "detail": f"csindex 直连失败（curl --http1.1 重试20次）: {last_error}", "rows": []}
    if str(payload.get("code")) != "200":
        return {"status": "unavailable", "detail": f"csindex 返回 code={payload.get('code')} msg={payload.get('msg')}", "rows": []}
    parsed = parse_h00985_payload(payload, calendar_days)
    return {
        "status": "ok",
        "rows": parsed["rows"],
        "raw_rows": parsed["raw_rows"],
        "source_url": url,
        "index_name": parsed["index_name"],
    }


def parse_h00985_payload(payload: Mapping[str, Any], calendar_days: Iterable[str]) -> dict[str, Any]:
    """解析中证指数 index-perf 返回，并按交易日历过滤掉节假日重复行。"""
    calendar_set = {str(day)[:10] for day in calendar_days}
    by_day: dict[str, dict[str, Any]] = {}
    raw_rows = payload.get("data") or []
    for row in raw_rows:
        raw_date = str(row.get("tradeDate") or "")
        if len(raw_date) != 8:
            continue
        iso_date = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}"
        if iso_date not in calendar_set:
            continue
        close = _to_float(row.get("close"))
        if close is None:
            continue
        by_day[iso_date] = {
            "trade_date": iso_date,
            "close": close,
            "change_pct": _to_float(row.get("changePct")),
            "source": SOURCE_CSINDEX,
        }
    return {
        "rows": [by_day[key] for key in sorted(by_day)],
        "raw_rows": len(raw_rows),
        "index_name": next((r.get("indexNameCnAll") for r in raw_rows if r.get("indexNameCnAll")), None),
    }
