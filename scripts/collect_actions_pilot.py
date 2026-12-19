"""公司行为第一批（50 只试点）：巨潮公告检索 + PDF 原文抽取 + 覆盖台账。

用法：
    python scripts/collect_actions_pilot.py                 # 跑 50 只试点
    python scripts/collect_actions_pilot.py --codes 003011.SZ 001268.SZ 600630.SH  # 小批调试

规则：
* 覆盖状态：covered（有已核对事件）/ no_event（2023-2026 检索无实施公告）/
  unverifiable（公告取不到或字段无法从原文确认）；其余全市场股票由调用方标 uncollected。
* 每只票至少核对公告原文（下载 PDF -> pdftotext -> 正则抽取关键字段并留存原文摘录）；
  任何必需字段抽取失败即标 unverifiable，不猜、不写入该票事件。
* 只把 covered 的事件写入 corporate_actions；qfq 由 recompute 模块按台账门禁计算。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.actions_parse import ActionParseError, parse_announcement_text  # noqa: E402
from stockpassion.models import (  # noqa: E402
    ACTION_BONUS_SHARE,
    ACTION_CASH_DIVIDEND,
    ACTION_RIGHTS_ISSUE,
    ACTION_TRANSFER_SHARE,
    COVERAGE_COVERED,
    COVERAGE_NO_EVENT,
    COVERAGE_UNVERIFIABLE,
    CorporateAction,
    CoverageEntry,
)

CNINFO_STOCK_LIST_URL = "https://www.cninfo.com.cn/new/data/szse_stock.json"
CNINFO_QUERY_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
CNINFO_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://www.cninfo.com.cn/",
}
KEYWORDS = ("权益分派", "利润分配", "利润分派", "分红派息", "分派", "实施",
            "转增股本", "送股", "配股")
AS_OF = date(2026, 12, 19)
WINDOW_START = date(2023, 1, 1)
TZ = timezone(timedelta(hours=8))

TITLE_INCLUDE = ("权益分派", "分红派息", "利润分配", "利润分派", "分派", "转增股本", "送股")
TITLE_EXCLUDE = ("调整", "方案", "预案", "说明会", "规划", "法律意见", "核查意见",
                 "回购", "变更", "更正", "摘要", "提示")


class CollectError(RuntimeError):
    pass


class ParseError(ValueError):
    pass


_last_request = 0.0


def polite_wait(min_interval: float = 0.25) -> None:
    global _last_request
    delta = time.monotonic() - _last_request
    if delta < min_interval:
        time.sleep(min_interval - delta)
    _last_request = time.monotonic()


def http_get(url: str, *, timeout: float = 30.0, retries: int = 3, binary: bool = False):
    last_error = None
    for attempt in range(retries):
        polite_wait()
        try:
            request = urllib.request.Request(url, headers=CNINFO_HEADERS)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = response.read()
            return payload if binary else payload.decode("utf-8", errors="replace")
        except Exception as exc:
            last_error = exc
            time.sleep(1.5 * (attempt + 1))
    raise CollectError(f"GET 失败({retries}次): {url} 最后错误: {last_error!r}")


def http_post_form(url: str, data: dict, *, timeout: float = 30.0, retries: int = 3) -> str:
    last_error = None
    body = urllib.parse.urlencode(data).encode("utf-8")
    for attempt in range(retries):
        polite_wait()
        try:
            headers = dict(CNINFO_HEADERS)
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
            request = urllib.request.Request(url, data=body, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8", errors="replace")
        except Exception as exc:
            last_error = exc
            time.sleep(1.5 * (attempt + 1))
    raise CollectError(f"POST 失败({retries}次): {url} 最后错误: {last_error!r}")


def load_org_ids() -> dict[str, str]:
    payload = json.loads(http_get(CNINFO_STOCK_LIST_URL))
    rows = payload.get("stockList", payload if isinstance(payload, list) else [])
    return {row["code"]: row["orgId"] for row in rows if row.get("code") and row.get("orgId")}


def announcement_id_from_url(url: str) -> str | None:
    match = re.search(r"/([0-9]+)\.(?:PDF|pdf|html|HTML)$", url or "")
    return match.group(1) if match else None


def query_stock_announcements(code: str, org_id: str) -> tuple[list[dict], list[str], dict]:
    six = code[:6]
    column, plate = ("sse", "sh") if code.endswith(".SH") else ("szse", "sz")
    found: dict[str, dict] = {}
    errors: list[str] = []
    counts: dict[str, int] = {}
    for keyword in KEYWORDS:
        page = 1
        total_for_kw = 0
        while page <= 3:
            try:
                text = http_post_form(
                    CNINFO_QUERY_URL,
                    {
                        "pageNum": page, "pageSize": 30, "column": column,
                        "tabName": "fulltext", "plate": plate,
                        "stock": f"{six},{org_id}", "searchkey": keyword,
                        "secDate": "", "tdate": "", "type": "", "category": "", "trade": "",
                    },
                )
                payload = json.loads(text)
            except Exception as exc:
                errors.append(f"{keyword} page{page}: {type(exc).__name__}: {exc}")
                break
            announcements = payload.get("announcements") or []
            total_for_kw = max(total_for_kw, int(payload.get("totalRecordNum") or 0))
            for item in announcements:
                ann_id = announcement_id_from_url(item.get("adjunctUrl", ""))
                if ann_id:
                    found.setdefault(ann_id, item)
            if not payload.get("hasMore") or len(announcements) < 30:
                break
            page += 1
        counts[keyword] = total_for_kw
    return list(found.values()), errors, counts


def announcement_date(item: dict) -> date | None:
    timestamp = item.get("announcementTime")
    if timestamp is None:
        return None
    return datetime.fromtimestamp(int(timestamp) / 1000, tz=TZ).date()


def is_implementation_title(title: str) -> bool:
    if "实施公告" not in title:
        return False
    if any(word in title for word in TITLE_EXCLUDE):
        return False
    return any(word in title for word in TITLE_INCLUDE)


def parse_number(text: str) -> float:
    return float(text.replace(",", ""))


def parse_shares(text: str) -> int:
    return int(round(parse_number(text)))


def extract_excerpt(text: str, keyword: str, radius: int = 60) -> str:
    compact = re.sub(r"\s+", "", text)
    index = compact.find(keyword)
    if index < 0:
        return ""
    return compact[max(0, index - 20): index + radius]


_DATE_CN = r"(\d{4})年(\d{1,2})月(\d{1,2})日"
_DATE_SLASH = r"(?<!\d)(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?!\d)"
_SHARES = r"([0-9][0-9,]*(?:\.[0-9]+)?)股"
_SHARES_LARGE = r"([0-9][0-9,]{5,}(?:\.[0-9]+)?)股"
_SHARES_MID = r"([0-9][0-9,]{3,}(?:\.[0-9]+)?)股"


def extract_ex_date(compact: str, spaced: str) -> date:
    matches = re.findall(r"除权除息日[为：:]*" + _DATE_CN, compact)
    if matches:
        year, month, day = (int(x) for x in matches[0])
        return date(year, month, day)
    matches = re.findall(r"除权[（(]息[）)]日[为：:]*" + _DATE_CN, compact)
    if matches:
        year, month, day = (int(x) for x in matches[0])
        return date(year, month, day)
    # 上交所常见写法：表格 "除权（息）日 现金红利发放日 Ａ股 2024/7/4 － 2024/7/5 2024/7/5"
    # 用保留空格的文本解析，避免相邻日期粘连；表头可能换行成 "除权（息） ... 日"。
    for marker in ("除权（息）日", "除权(息)日", "除权（息）", "除权(息)"):
        index = spaced.find(marker)
        if index >= 0:
            window = spaced[index: index + 220]
            dates = re.findall(_DATE_SLASH, window) or re.findall(_DATE_CN, window)
            parsed = [date(int(y), int(m), int(d)) for y, m, d in dates]
            if len(parsed) >= 2:
                return parsed[1]  # 表头顺序：股权登记日、除权（息）日、现金红利发放日
            if len(parsed) == 1:
                return parsed[0]
    raise ParseError("未找到除权除息日")


def extract_total_shares_candidates(compact: str) -> list[int]:
    candidates: list[int] = []
    for match in re.finditer(
            r"((?:总股本|股本总数)[^0-9]{0,12})" + _SHARES_LARGE, compact):
        prefix = compact[max(0, match.start() - 8): match.start()]
        gap = match.group(1)
        if any(word in prefix for word in ("转增后", "分红后", "变更后", "增至", "变更为", "增加至")):
            continue
        # 跳过“总股本剔除/扣除已回购股份 X 股”“总股本由 A 股变更为 B 股”等误匹配
        if any(word in gap for word in ("剔除", "扣除", "回购", "后的", "减少", "由")):
            continue
        value = parse_shares(match.group(2))
        if value not in candidates:
            candidates.append(value)
    return candidates


def extract_total_shares(compact: str) -> int | None:
    candidates = extract_total_shares_candidates(compact)
    if candidates:
        return candidates[0]
    # 公告公式里常写 "现金分红总额/总股本*10=27,520,260.00/139,280,000*10=..."
    match = re.search(
        r"现金分红总额/总股本\*?10=[0-9.,]+/([0-9][0-9,]{5,})\*?10", compact)
    if match:
        return parse_shares(match.group(1))
    # 万股表述
    match = re.search(r"(?:总股本|股本总数)[^0-9]{0,8}([0-9][0-9,.]*)万股", compact)
    if match:
        return int(round(parse_number(match.group(1)) * 10000))
    return None


def extract_last_shares(compact: str, patterns: list[str]) -> int | None:
    values = []
    for pattern in patterns:
        for match in re.finditer(pattern, compact):
            values.append((match.start(), parse_shares(match.group(1))))
    if not values:
        return None
    values.sort()
    return values[-1][1]


def extract_last_amount(compact: str, patterns: list[str]) -> float | None:
    values = []
    for pattern in patterns:
        for match in re.finditer(pattern, compact):
            values.append((match.start(), parse_number(match.group(1))))
    if not values:
        return None
    values.sort()
    return values[-1][1]


def _legacy_parse_announcement_text(text: str) -> dict:
    """（旧版解析器，仅保留历史参考；当前使用 actions_parse.parse_announcement_text）"""
    compact = re.sub(r"\s+", "", text)
    spaced = re.sub(r"\s+", " ", text)
    notes: list[str] = []

    ex_date = extract_ex_date(compact, spaced)

    repurchase_shares = extract_last_shares(compact, [
        r"(?:回购专户中?已回购股份|已回购股份|回购专用证券账户中?已回购股份|"
        r"回购专用证券账户中的股份|回购专户中的股份)[^0-9]{0,8}" + _SHARES,
    ])
    base_shares = extract_last_shares(compact, [
        r"后的(?:股本总数|股本|总股本)?" + _SHARES_LARGE,
        r"扣除[^。]{0,40}?后的(?:股本总数|股本|总股本)?" + _SHARES_LARGE,
        r"(?:A股股数|A股股本|A股股份总数)" + _SHARES_LARGE,
    ])

    total_cash = None
    cash_matches = []
    for pattern, scale in (
        (r"(?:合计|共计)派发现金红利(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)万元", 10000.0),
        (r"(?:合计|共计)派发现金红利(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)元", 1.0),
        (r"(?:合计|共计)派发(?:A股)?现金红利(?:约)?(?:人民币)?([0-9][0-9,]*(?:\.[0-9]+)?)元", 1.0),
        (r"实际派发现金分红总额[^。]{0,120}?([0-9][0-9,]{3,}\.[0-9]{2})元", 1.0),
        (r"现金分红总额[^。]{0,80}?([0-9][0-9,]{3,}\.[0-9]{2})元", 1.0),
        (r"分红总额[^。]{0,40}?([0-9][0-9,]{3,}\.[0-9]{2})元", 1.0),
    ):
        for match in re.finditer(pattern, compact):
            cash_matches.append((match.start(), parse_number(match.group(1)) * scale))
    if cash_matches:
        cash_matches.sort()
        total_cash = cash_matches[-1][1]

    # 每 10 股派现（仅在没有总额/每股明示时用于推算）
    per10_match = re.search(
        r"每10股派(?:发现金红利|发现金股利|发现金|派息)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元", compact)
    per10 = float(per10_match.group(1)) if per10_match else None

    # 公告直接给出"按总股本折算"的每 10 股口径（已含回购稀释），除以 10 即每股
    effective_per10_cash = re.search(
        r"每10股现金分红(?:金额)?(?:为|[=＝:])?([0-9]+(?:\.[0-9]+)?)元", compact)
    effective_cash = (
        round(float(effective_per10_cash.group(1)) / 10.0, 7)
        if effective_per10_cash else None
    )

    # 每股现金红利明示值（可能在正文/公式里出现多次，取最后一次）
    explicit_cash_values = []
    for pattern in (
        r"每股现金红利(?:为|是|[=＝:])?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每股派发现金红利(?:为|[=＝:])?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每股现金分红(?:的比例)?(?:为|[=＝:])?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
        r"每1股派(?:发现金红利|发现金)?(?:人民币)?([0-9]+(?:\.[0-9]+)?)元",
    ):
        for match in re.finditer(pattern, compact):
            explicit_cash_values.append((match.start(), float(match.group(1))))
    explicit_cash_values.sort()
    explicit_cash = explicit_cash_values[-1][1] if explicit_cash_values else None
    if explicit_cash is None and effective_cash is not None:
        explicit_cash = effective_cash

    # 总股本：若出现多个候选（如“总股本由 A 变更为 B”），优先选与 总额/明示每股 一致的那个
    candidates = extract_total_shares_candidates(compact)
    if candidates and total_cash and explicit_cash:
        best = min(candidates, key=lambda value: abs(total_cash / value - explicit_cash))
        if abs(total_cash / best - explicit_cash) <= 1e-4:
            candidates = [best] + [c for c in candidates if c != best]
    if candidates:
        total_shares = candidates[0]
    else:
        total_shares = extract_total_shares(compact)

    if total_cash is None and per10 is not None:
        base = base_shares or total_shares
        if base:
            total_cash = round(base * per10 / 10.0, 2)
            notes.append(f"分红总额按 {base}股 × {per10}元/10股 计算 -> {total_cash}")

    computed_cash = None
    if total_cash is not None and total_shares:
        computed_cash = round(total_cash / total_shares, 7)
    elif base_shares and total_shares and per10 is not None:
        computed_cash = round(base_shares * per10 / 10.0 / total_shares, 7)
    elif per10 is not None and not repurchase_shares:
        computed_cash = round(per10 / 10.0, 7)

    if computed_cash is not None:
        if explicit_cash is not None and abs(explicit_cash - computed_cash) <= 1e-5:
            cash_per_share = explicit_cash
        elif explicit_cash is not None:
            notes.append(
                f"公告明示每股现金红利 {explicit_cash} 与 计算值 {computed_cash} 不一致，采用计算值")
            cash_per_share = computed_cash
        else:
            cash_per_share = computed_cash
            notes.append(f"每股现金红利按公告数据计算 -> {computed_cash}")
    else:
        cash_per_share = explicit_cash

    # 送股 / 转增：优先用公告明示的每股比例；没有则按公告数据折算
    bonus_ratio = None
    transfer_ratio = None
    if "不送红股" not in compact and "不送股" not in compact:
        explicit_bonus = re.search(
            r"每股送股(?:比例)?(?:为|[=＝:])?([0-9]+(?:\.[0-9]+)?)股", compact)
        per10_bonus = re.search(r"每10股送(?:红股)?([0-9]+(?:\.[0-9]+)?)股", compact)
        if explicit_bonus:
            bonus_ratio = float(explicit_bonus.group(1))
        elif per10_bonus:
            raw_ratio = float(per10_bonus.group(1))
            if raw_ratio <= 0:
                bonus_ratio = None
            else:
                ratio = raw_ratio / 10.0
                if not repurchase_shares and not base_shares:
                    bonus_ratio = round(ratio, 7)
                elif base_shares and total_shares:
                    bonus_ratio = round(base_shares * ratio / total_shares, 7)
                    notes.append(f"每股送股按参与分配股本折算: {base_shares}*{ratio}/{total_shares}={bonus_ratio}")
                else:
                    raise ParseError("检测到送股但缺每股比例/总股本，无法核对")
        if bonus_ratio is not None and bonus_ratio <= 0:
            bonus_ratio = None

    if ("不转增" not in compact and "不以资本公积金转增" not in compact
            and "不进行资本公积金转增" not in compact and "也不进行资本公积金转增" not in compact):
        explicit_transfer_matches = re.findall(
            r"每股转增(?:股份|股本)?(?:数量|比例)?(?:为|[=＝:])?([0-9]+(?:\.[0-9]+)?)股", compact)
        explicit_transfer = float(explicit_transfer_matches[-1]) if explicit_transfer_matches else None
        effective_per10_transfer = re.search(
            r"每10股转增股份(?:数)?(?:为|[=＝:])?([0-9]+(?:\.[0-9]+)?)股", compact)
        per10_transfer = re.search(r"每10股转增(?:股本)?([0-9]+(?:\.[0-9]+)?)股", compact)
        if explicit_transfer is not None:
            transfer_ratio = explicit_transfer
        elif effective_per10_transfer:
            value = float(effective_per10_transfer.group(1))
            transfer_ratio = round(value / 10.0, 7) if value > 0 else None
        elif per10_transfer:
            raw_ratio = float(per10_transfer.group(1))
            if raw_ratio <= 0:
                transfer_ratio = None
            else:
                ratio = raw_ratio / 10.0
                if not repurchase_shares and not base_shares:
                    transfer_ratio = round(ratio, 7)
                elif base_shares and total_shares:
                    transfer_ratio = round(base_shares * ratio / total_shares, 7)
                    notes.append(f"每股转增按参与分配股本折算: {base_shares}*{ratio}/{total_shares}={transfer_ratio}")
                else:
                    raise ParseError("检测到转增但缺每股比例/总股本，无法核对")
        if transfer_ratio is not None and transfer_ratio <= 0:
            transfer_ratio = None

    if cash_per_share is None and bonus_ratio is None and transfer_ratio is None:
        raise ParseError("未识别出现金红利/送股/转增比例")

    if "配股价格" in compact or "配股比例" in compact:
        raise ParseError("检测到配股条款，需人工核对")

    return {
        "ex_date": ex_date.isoformat(),
        "cash_dividend_per_share": cash_per_share,
        "bonus_share_ratio": bonus_ratio,
        "transfer_share_ratio": transfer_ratio,
        "total_shares": total_shares,
        "repurchase_shares": repurchase_shares,
        "dividend_base_shares": base_shares,
        "total_cash_dividend": total_cash,
        "notes": notes,
        "evidence": {
            "ex_date": extract_excerpt(text, "除权除息日") or extract_excerpt(text, "除权（息）日"),
            "cash": extract_excerpt(text, "每股现金红利") or extract_excerpt(text, "合计派发现金红利"),
            "transfer": extract_excerpt(text, "每股转增") or extract_excerpt(text, "每10股转增"),
        },
    }


def pdf_text_for(url: str, ann_id: str, cache_dir: Path) -> str:
    txt_path = cache_dir / f"{ann_id}.txt"
    if txt_path.exists() and txt_path.stat().st_size > 0:
        return txt_path.read_text(encoding="utf-8", errors="replace")
    pdf_path = cache_dir / f"{ann_id}.pdf"
    if not pdf_path.exists():
        pdf_path.write_bytes(http_get(url, binary=True))
    result = subprocess.run(
        ["pdftotext", "-layout", str(pdf_path), str(txt_path)],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0 or not txt_path.exists():
        raise CollectError(f"pdftotext 失败: {result.stderr[:120]}")
    return txt_path.read_text(encoding="utf-8", errors="replace")


def collect_stock(code: str, name: str, org_id: str, cache_dir: Path) -> dict:
    record = {
        "code": code, "name": name, "status": COVERAGE_UNVERIFIABLE,
        "announcement_ids": [], "events": [], "query_counts": {}, "errors": [], "notes": [],
    }
    try:
        announcements, errors, counts = query_stock_announcements(code, org_id)
    except Exception as exc:
        record["errors"].append(f"公告检索失败: {type(exc).__name__}: {exc}")
        return record
    record["query_counts"] = counts
    record["errors"].extend(errors)
    if errors:
        record["notes"].append("公告检索存在失败请求，按 unverifiable 处理")
        return record

    in_range = []
    for item in announcements:
        title = (item.get("announcementTitle") or "").strip()
        ann_date = announcement_date(item)
        if ann_date is None or not (WINDOW_START <= ann_date <= AS_OF):
            continue
        if is_implementation_title(title):
            in_range.append((ann_date, item, title))
    in_range.sort(key=lambda x: (x[0], x[1].get("adjunctUrl", "")))

    # 区间内若出现配股/送股/转增实施公告但不在权益分派实施公告里，先标记需要人工核对
    rights_like = [
        (item.get("announcementTitle") or "").strip()
        for item in announcements
        if "配股" in (item.get("announcementTitle") or "")
        and announcement_date(item) and WINDOW_START <= announcement_date(item) <= AS_OF
        and "实施" in (item.get("announcementTitle") or "")
        and not any(w in (item.get("announcementTitle") or "") for w in TITLE_EXCLUDE)
    ]
    if rights_like:
        record["notes"].append(f"发现配股类实施公告需人工核对: {rights_like[:3]}")
        return record

    if not in_range:
        record["status"] = COVERAGE_NO_EVENT
        record["notes"].append(
            f"2023-01-01~{AS_OF} 巨潮检索（关键词 {'/'.join(KEYWORDS)}）未发现权益分派实施公告")
        return record

    parsed_events = []
    parse_failed = False
    for ann_date, item, title in in_range:
        ann_id = announcement_id_from_url(item.get("adjunctUrl", ""))
        if not ann_id:
            record["errors"].append(f"公告缺少 ID: {title}")
            parse_failed = True
            continue
        record["announcement_ids"].append(ann_id)
        url = "https://static.cninfo.com.cn/" + item["adjunctUrl"]
        try:
            text = pdf_text_for(url, ann_id, cache_dir)
            parsed = parse_announcement_text(text)
        except Exception as exc:
            record["errors"].append(f"{ann_id} {title}: {type(exc).__name__}: {exc}")
            parse_failed = True
            continue
        ex_date = date.fromisoformat(parsed["ex_date"])
        if not (WINDOW_START <= ex_date <= AS_OF):
            record["notes"].append(f"{ann_id} 除权除息日 {ex_date} 不在 2023-2026 区间，忽略")
            continue
        base_fields = dict(
            code=code,
            ex_date=ex_date,
            announcement_date=ann_date,
            announcement_id=ann_id,
            announcement_source="cninfo",
            announcement_url=url,
            total_shares=parsed["total_shares"],
            repurchase_shares=parsed["repurchase_shares"],
            dividend_base_shares=parsed["dividend_base_shares"],
            total_cash_dividend=parsed["total_cash_dividend"],
            total_transfer_shares=parsed["total_transfer_shares"],
            note="; ".join([title, *parsed["notes"]]) if parsed["notes"] else title,
        )
        try:
            if parsed["cash_dividend_per_share_entitlement"] is not None:
                parsed_events.append((CorporateAction(
                    action_type=ACTION_CASH_DIVIDEND,
                    cash_dividend_per_share_ex_rights=parsed["cash_dividend_per_share_ex_rights"],
                    cash_dividend_per_share_entitlement=parsed["cash_dividend_per_share_entitlement"],
                    **base_fields,
                ), parsed))
            if parsed["bonus_share_ratio_entitlement"] is not None:
                parsed_events.append((CorporateAction(
                    action_type=ACTION_BONUS_SHARE,
                    share_ratio_ex_rights=parsed["bonus_share_ratio_ex_rights"],
                    share_ratio_entitlement=parsed["bonus_share_ratio_entitlement"],
                    **base_fields,
                ), parsed))
            if parsed["transfer_share_ratio_entitlement"] is not None:
                parsed_events.append((CorporateAction(
                    action_type=ACTION_TRANSFER_SHARE,
                    share_ratio_ex_rights=parsed["transfer_share_ratio_ex_rights"],
                    share_ratio_entitlement=parsed["transfer_share_ratio_entitlement"],
                    **base_fields,
                ), parsed))
        except Exception as exc:
            record["errors"].append(f"{ann_id} 事件构造失败: {exc}")
            parse_failed = True

    if parse_failed:
        record["status"] = COVERAGE_UNVERIFIABLE
        record["notes"].append("存在无法从公告原文核对的实施公告，按 unverifiable 处理，不写事件")
        return record

    # 同一除权日同类型去重（不同公告重复披露时保留最后一条并记录）
    unique = {}
    for action, parsed in parsed_events:
        key = (action.ex_date, action.action_type)
        if key in unique:
            record["notes"].append(f"重复事件覆盖: {key}")
        unique[key] = (action, parsed)
    actions = [item[0] for item in sorted(unique.values(), key=lambda x: (x[0].ex_date, x[0].action_type))]
    for action in actions:
        action.validate()
    record["events"] = [
        {
            "code": action.code,
            "ex_date": action.ex_date.isoformat(),
            "action_type": action.action_type,
            "cash_dividend_per_share_ex_rights": action.cash_dividend_per_share_ex_rights,
            "cash_dividend_per_share_entitlement": action.cash_dividend_per_share_entitlement,
            "share_ratio_ex_rights": action.share_ratio_ex_rights,
            "share_ratio_entitlement": action.share_ratio_entitlement,
            "rights_price": action.rights_price,
            "rights_ratio": action.rights_ratio,
            "announcement_date": action.announcement_date.isoformat() if action.announcement_date else None,
            "announcement_id": action.announcement_id,
            "announcement_source": action.announcement_source,
            "announcement_url": action.announcement_url,
            "total_shares": action.total_shares,
            "repurchase_shares": action.repurchase_shares,
            "dividend_base_shares": action.dividend_base_shares,
            "total_cash_dividend": action.total_cash_dividend,
            "total_transfer_shares": action.total_transfer_shares,
            "note": action.note,
            "verification": {
                "sources": parsed.get("sources", {}),
                "notes": parsed.get("notes", []),
            },
        }
        for action, parsed in unique.values()
    ]
    if not actions:
        record["status"] = COVERAGE_NO_EVENT
        record["notes"].append("实施公告均不在 2023-2026 除权区间或无可用事件")
        return record
    record["status"] = COVERAGE_COVERED
    return record


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pilot", type=Path, default=ROOT / "pilot" / "pilot_50.json")
    parser.add_argument("--out", type=Path, default=ROOT / "pilot" / "actions_pilot50_20261219_v2.json")
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "stockpassion.db")
    parser.add_argument("--cache-dir", type=Path, default=Path("/tmp/cninfo_cache"))
    parser.add_argument("--codes", nargs="*", default=None, help="只跑指定代码（调试）")
    parser.add_argument("--batch", default="pilot_50")
    args = parser.parse_args()

    payload = json.loads(args.pilot.read_text(encoding="utf-8"))
    stocks = payload["stocks"]
    if args.codes:
        wanted = {c.upper() for c in args.codes}
        stocks = [s for s in stocks if s["code"] in wanted]
        missing = wanted - {s["code"] for s in stocks}
        if missing:
            print(f"指定代码不在 50 只名单内: {sorted(missing)}")
            return 2

    args.cache_dir.mkdir(parents=True, exist_ok=True)
    org_ids = load_org_ids()

    conn = db.connect(args.db)
    db.init_db(conn)
    # 全市场先确保有 uncollected 台账（不覆盖已有状态）；统一使用标准代码
    all_codes = [s["code"] for s in json.loads(args.pilot.read_text(encoding="utf-8"))["stocks"]]
    snapshot_path = ROOT / "pilot" / "universe_snapshot_20261219.csv"
    if snapshot_path.exists():
        from stockpassion.universe import BOARDS, load_snapshot, standard_code

        all_codes = [
            standard_code(e.symbol)
            for e in load_snapshot(snapshot_path) if e.board in BOARDS
        ]
    # 清理历史误写入的 6 位非标准代码台账行（仅本次 P0 运行期修复）
    with conn:
        conn.execute(
            "DELETE FROM corporate_action_coverage "
            "WHERE code NOT LIKE '%.SH' AND code NOT LIKE '%.SZ' AND code NOT LIKE '%.BJ'")
    db.ensure_uncollected(conn, all_codes, note="尚未采集公司行为（未覆盖）")

    records = []
    started = time.perf_counter()
    for index, stock in enumerate(stocks, 1):
        code = stock["code"]
        org_id = org_ids.get(code[:6])
        if not org_id:
            record = {
                "code": code, "name": stock["name"], "status": COVERAGE_UNVERIFIABLE,
                "announcement_ids": [], "events": [], "query_counts": {}, "errors": ["巨潮股票列表无 orgId"],
                "notes": [],
            }
        else:
            record = collect_stock(code, stock["name"], org_id, args.cache_dir)
        record["board"] = stock["board"]
        records.append(record)
        print(f"  [{index}/{len(stocks)}] {code} {stock['name']}: {record['status']} "
              f"公告={len(record['announcement_ids'])} 事件={len(record['events'])} "
              f"错误={len(record['errors'])}", flush=True)

    # 落库：只把 covered 的事件写入 corporate_actions；台账记录 50 只状态
    covered_actions = []
    coverage_entries = []
    for record in records:
        if record["status"] == COVERAGE_COVERED:
            for event in record["events"]:
                covered_actions.append(CorporateAction(
                    code=event["code"],
                    ex_date=date.fromisoformat(event["ex_date"]),
                    action_type=event["action_type"],
                    cash_dividend_per_share_ex_rights=event["cash_dividend_per_share_ex_rights"],
                    cash_dividend_per_share_entitlement=event["cash_dividend_per_share_entitlement"],
                    share_ratio_ex_rights=event["share_ratio_ex_rights"],
                    share_ratio_entitlement=event["share_ratio_entitlement"],
                    rights_price=event["rights_price"],
                    rights_ratio=event["rights_ratio"],
                    announcement_date=(
                        date.fromisoformat(event["announcement_date"])
                        if event["announcement_date"] else None),
                    announcement_id=event["announcement_id"],
                    announcement_source=event["announcement_source"],
                    announcement_url=event["announcement_url"],
                    total_shares=event["total_shares"],
                    repurchase_shares=event["repurchase_shares"],
                    dividend_base_shares=event["dividend_base_shares"],
                    total_cash_dividend=event["total_cash_dividend"],
                    total_transfer_shares=event.get("total_transfer_shares"),
                    note=event["note"],
                ))
        note = f"batch={args.batch}; announcements={','.join(record['announcement_ids'][:8])}"
        if record["errors"]:
            note += f"; errors={len(record['errors'])}"
        coverage_entries.append(CoverageEntry(
            code=record["code"], status=record["status"], batch=args.batch,
            checked_on=AS_OF, note=note[:500],
        ))
    db.upsert_corporate_actions(conn, covered_actions)
    db.upsert_coverage(conn, coverage_entries)
    conn.close()

    from collections import Counter

    status_counts = Counter(r["status"] for r in records)
    summary = {
        "stocks": len(records),
        "covered": status_counts.get(COVERAGE_COVERED, 0),
        "no_event": status_counts.get(COVERAGE_NO_EVENT, 0),
        "unverifiable": status_counts.get(COVERAGE_UNVERIFIABLE, 0),
        "events": len(covered_actions),
        "elapsed_s": round(time.perf_counter() - started, 1),
    }
    output = {
        "version": 2,
        "batch": args.batch,
        "collected_on": AS_OF.isoformat(),
        "source": "巨潮资讯网 cninfo 公告检索 + PDF 原文抽取（pdftotext）",
        "keywords": list(KEYWORDS),
        "summary": summary,
        "stocks": records,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("\n=== 汇总 ===")
    print(json.dumps(summary, ensure_ascii=False))
    print(f"已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
