"""PIT 池解析规则：退市日、上市日、ST/风险警示生效日与区间闭合。

所有解析只使用公告/公司资料原文，不根据股票简称或行情倒推；
解析不到就返回 None，由调用方标注“查不到”。
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Iterable, Mapping

_DATE_CN = r"(\d{4})年(\d{1,2})月(\d{1,2})日"
_DATE_SLASH = r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})"


def _to_iso(year: str, month: str, day: str) -> str | None:
    try:
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return None


def _search_date(compact: str, patterns: Iterable[str]) -> str | None:
    for pattern in patterns:
        match = re.search(pattern, compact)
        if match:
            iso = _to_iso(*match.groups()[:3])
            if iso:
                return iso
    return None


# ---------- 终止上市 / 摘牌 ----------

_DELIST_PATTERNS = (
    r"摘牌日(?:期)?[：:为]+" + _DATE_CN,
    r"终止上市(?:暨|并)?摘牌日(?:期)?[：:为]+" + _DATE_CN,
    r"终止上市日(?:期)?[：:为]+" + _DATE_CN,
    r"(?:将在|将于|于|自)" + _DATE_CN + r"起?(?:被[^。；]{0,40}?)?(?:终止上市|不再上市|摘牌)",
    r"(?:将在|将于|于)" + _DATE_CN + r"被[^。；]{0,40}?(?:终止上市|摘牌)",
    r"终止上市日期为" + _DATE_CN,
    r"终止上市暨摘牌日为" + _DATE_CN,
    r"终止上市并摘牌日为" + _DATE_CN,
    _DATE_CN + r"起终止上市",
    r"于" + _DATE_CN + r"终止上市",
    r"摘牌日(?:期)?[：:为]+" + _DATE_SLASH,
    r"终止上市日(?:期)?[：:为]+" + _DATE_SLASH,
)


def parse_delist_date(text: str) -> str | None:
    """从巨潮终止上市/摘牌公告正文解析终止上市日（摘牌日）。"""
    compact = re.sub(r"\s+", "", text or "")
    return _search_date(compact, _DELIST_PATTERNS)


def parse_last_trading_day(text: str) -> str | None:
    """从终止上市决定公告解析预计最后交易日（用于公告未单列摘牌日时的推导）。"""
    compact = re.sub(r"\s+", "", text or "")
    return _search_date(compact, (
        r"预计(?:的)?最后交易日期为" + _DATE_CN,
        r"最后交易日为" + _DATE_CN,
        r"预计(?:的)?最后交易日为" + _DATE_CN,
    ))


# ---------- 上市日 ----------


def parse_listing_date_from_eastmoney_survey(payload: Mapping[str, Any]) -> dict[str, Any]:
    """解析东财 F10 CompanySurvey（公司概况）里的上市日期。"""
    jbzl = (payload.get("jbzl") or [{}])[0]
    fxxg = (payload.get("fxxg") or [{}])[0]
    raw = str(fxxg.get("LISTING_DATE") or "").strip()
    list_date = raw[:10] if re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", raw) else None
    if list_date is not None:
        try:
            date.fromisoformat(list_date)
        except ValueError:
            list_date = None
    return {
        "name": jbzl.get("SECURITY_NAME_ABBR"),
        "list_date": list_date,
    }


def parse_listing_date_from_eastmoney_datacenter(payload: Mapping[str, Any]) -> str | None:
    """解析东财数据中心 RPT_F10_BASIC_ORGINFO 的 LISTING_DATE。"""
    rows = ((payload.get("result") or {}).get("data") or [])
    if not rows:
        return None
    raw = str(rows[0].get("LISTING_DATE") or "").strip()
    list_date = raw[:10] if re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", raw) else None
    if list_date is not None:
        try:
            date.fromisoformat(list_date)
        except ValueError:
            return None
    return list_date


def parse_listing_date_from_sina(html: str) -> str | None:
    """解析新浪公司资料（vCI_CorpInfo）的上市日期。"""
    match = re.search(
        r"上市日期：</td>\s*<td[^>]*>\s*<a[^>]*>\s*([^<]+?)\s*</a>",
        html or "",
    )
    if not match:
        return None
    raw = match.group(1).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        try:
            date.fromisoformat(raw)
        except ValueError:
            return None
        return raw
    return None


# ---------- ST / 风险警示公告分类与生效日 ----------

_RISK_SKIP_WORDS = (
    "可能",
    "存在",
    "申请",
    "进展",
    "回复",
    "问询",
    "法律意见",
    "核查",
    "事先告知",
    "听证",
    "复核",
    "更正",
    "不予",
    "不同意",
    "不能撤销",
    "暂不提交",
    "取消",
    "暂缓",
    "终止实施",
    "措施",
    "情况",
    "风险提示",
    "关注",
    "监管工作函",
    "债券",
    "专项说明",
    "会计师事务所",
)
_IMPL_RE = re.compile(
    r"(?:实施|实行|被实施|将被实施|叠加实施|继续实施|继续被实施)"
    r"[^。；]{0,8}?(?:退市风险警示|退市风险|其他风险警示|风险警示|其他特别处理|特别处理)"
)
_REVOKE_CUT_WORDS = (
    "继续", "并实施", "并实行", "及实施", "及实行", "暨实施", "暨继续",
    "并被实施", "并被实行", "及被实施", "及被实行", "暨被实施", "暨被实行",
    "并撤销", "及撤销", "并变更", "及变更", "暨变更", "和变更", "、变更",
    "并停牌", "暨停牌", "及停牌", "并申请", "暨申请", "，",
)


def _normalize_title(title: str) -> str:
    text = (title or "").replace(" ", "")
    for ch in "“”\"'‘’《》":
        text = text.replace(ch, "")
    text = text.replace("撤消", "撤销").replace("其它", "其他")
    text = text.replace("退市风险的警示", "退市风险警示")
    return text


def _split_revoke_impl(text: str) -> tuple[str, str]:
    """拆出“撤销”子句与随后的实施/继续子句，避免把被撤销对象当成新实施。"""
    index = text.find("撤销")
    if index < 0:
        return "", text
    rest = text[index + 2:]
    cut = len(rest)
    for word in _REVOKE_CUT_WORDS:
        pos = rest.find(word)
        if pos >= 0:
            cut = min(cut, pos)
    return rest[:cut], rest[cut:]


def classify_risk_title(title: str) -> dict[str, Any] | None:
    """把巨潮风险警示公告标题分类为实施/撤销事件；提示、申请、进展类返回 None。

    返回：{"revoke_types": tuple[str, ...], "implement_type": str | None}
    * revoke_types 里 "ALL" 表示撤销全部风险警示；
    * implement_type 为 "ST"（其他风险警示/特别处理）或 "*ST"（退市风险警示）。
    """
    text = _normalize_title(title)
    if "风险警示" not in text and "特别处理" not in text:
        return None
    if any(word in text for word in _RISK_SKIP_WORDS):
        return None
    if "撤销退市风险警示情形" in text and "继续" not in text:
        return None
    if ("将被实施" in text or "将被实行" in text) and "提示性公告" in text and "停牌" not in text and "复牌" not in text:
        return None
    if "提示性公告" in text and "停牌" not in text and "复牌" not in text and "次" in text:
        return None
    text_no_cont = text
    has_cont = False
    for word in ("继续实施", "继续被实施", "继续被叠加实施", "继续叠加实施", "继续被实行", "继续实行"):
        if word in text_no_cont:
            has_cont = True
            text_no_cont = text_no_cont.replace(word, "")
    if has_cont and "撤销" not in text and not _IMPL_RE.search(text_no_cont):
        return None
    is_revoke = "撤销" in text
    revoke_clause, impl_clause = _split_revoke_impl(text) if is_revoke else ("", text)
    impl_match = _IMPL_RE.search(impl_clause)
    if not is_revoke and impl_match is None:
        return None

    revoke_types: list[str] = []
    if is_revoke:
        has_delist = ("退市风险警示" in revoke_clause) or ("退市风险" in revoke_clause)
        has_other = (
            "其他风险警示" in revoke_clause
            or "其它风险警示" in revoke_clause
            or "特别处理" in revoke_clause
            or "其它特别" in revoke_clause
        )
        if has_delist:
            revoke_types.append("*ST")
        if has_other:
            revoke_types.append("ST")
        if not revoke_types and "风险警示" in revoke_clause:
            revoke_types = ["ALL"]

    implement_type: str | None = None
    if impl_match is not None:
        if re.search(
            r"(?:实施|实行|被实施|将被实施|叠加实施|继续实施|继续被实施)"
            r"[^。；]{0,8}?退市风险",
            impl_clause,
        ):
            implement_type = "*ST"
        elif re.search(
            r"(?:实施|实行|被实施|将被实施|叠加实施|继续实施|继续被实施)"
            r"[^。；]{0,8}?(?:其他风险警示|风险警示|其他特别处理|特别处理)",
            impl_clause,
        ):
            implement_type = "ST"
        elif "退市风险警示" in impl_clause:
            implement_type = "*ST"
        else:
            implement_type = "ST"

    if not revoke_types and implement_type is None:
        return None
    return {"revoke_types": tuple(revoke_types), "implement_type": implement_type}


_WEEKDAY = r"(?:[（(][^）)]{0,12}[）)])?"


def _verb_patterns(verbs: tuple[str, ...], *, bare_start: bool) -> tuple[str, ...]:
    """按公告动作（实施/实行/撤销）生成生效日模式，避免把历史回顾当本次生效日。"""
    verb = "(?:" + "|".join(verbs) + ")"
    patterns: list[str] = [
        verb + r"(?:退市风险警示|其他风险警示|风险警示)?(?:的)?起始日(?:期)?(?:为|是|：|:)(?:自|于)?" + _DATE_CN,
        r"(?:被|将被|被叠加|叠加)" + verb
        + r"(?:退市风险警示|其他风险警示|风险警示)?(?:的)?起始日(?:期)?(?:为|是|：|:)(?:自|于)?" + _DATE_CN,
        verb + r"[^。；]{0,60}?(?<!停牌)起始日(?:期)?[：:为]+(?:自|于)?" + _DATE_CN,
        r"(?:自|于|从)" + _DATE_CN + _WEEKDAY + r"(?:开市)?起(?:(?!停牌)[^。；]){0,20}?(?:被)?(?:叠加)?" + verb,
        r"(?:将于|于|自)" + _DATE_CN + _WEEKDAY + r"(?:开市)?(?:起)?复牌[^。；]{0,30}?(?:被)?(?:叠加)?" + verb,
        r"将于?" + _DATE_CN + _WEEKDAY + r"(?:开市)?(?:起)?(?:被)?(?:叠加)?" + verb,
    ]
    if bare_start:
        patterns.insert(
            1,
            r"(?:退市风险警示|其他风险警示|风险警示)(?:的)?起始日(?:期)?(?:为|是|：|:)(?:自|于)?" + _DATE_CN,
        )
    if "撤销" in verbs:
        patterns.append(
            r"(?:自|于|将于)" + _DATE_CN + _WEEKDAY + r"(?:起)?恢复上市"
        )
    return tuple(patterns)


def _candidate_dates(compact: str, patterns: Iterable[str]) -> list[str]:
    found: list[str] = []
    for pattern in patterns:
        for match in re.finditer(pattern, compact):
            iso = _to_iso(*match.groups()[:3])
            if iso and iso not in found:
                found.append(iso)
    return found


def _pick_date(candidates: list[str], announcement_date: str | None) -> str | None:
    if not candidates:
        return None
    if not announcement_date:
        return candidates[0]
    try:
        anchor = date.fromisoformat(announcement_date)
    except ValueError:
        return candidates[0]
    future: list[tuple[int, str]] = []
    past: list[tuple[int, str]] = []
    for iso in candidates:
        try:
            delta = (date.fromisoformat(iso) - anchor).days
        except ValueError:
            continue
        if 0 <= delta <= 45:
            future.append((delta, iso))
        elif -7 <= delta < 0:
            past.append((-delta, iso))
    if future:
        return min(future)[1]
    if past:
        return min(past)[1]
    return None


def parse_risk_effective_date(
    text: str, title: str = "", announcement_date: str | None = None
) -> str | None:
    """从风险警示实施/撤销公告正文解析生效日（起始日/复牌实施日）。

    按标题动作选择“实施/实行”或“撤销”语境；若给出公告日期，只在公告日期附近
    （-30 ~ +45 天）选候选，避免正文回顾历史实施/撤销日时误取。
    """
    compact = re.sub(r"\s+", "", text or "")
    if not compact:
        return None
    cls = classify_risk_title(title) if title else None
    impl_verbs = ("实施", "实行")
    revoke_verbs = ("撤销",)
    if cls and cls["revoke_types"] and not cls["implement_type"]:
        groups = [_verb_patterns(revoke_verbs, bare_start=False)]
        verbs = revoke_verbs
    elif cls and cls["implement_type"] and not cls["revoke_types"]:
        groups = [_verb_patterns(impl_verbs, bare_start=True)]
        verbs = impl_verbs
    elif cls and cls["revoke_types"] and cls["implement_type"]:
        groups = [
            _verb_patterns(revoke_verbs, bare_start=False),
            _verb_patterns(impl_verbs, bare_start=True),
        ]
        verbs = revoke_verbs + impl_verbs
    else:
        groups = [_verb_patterns(revoke_verbs + impl_verbs, bare_start=True)]
        verbs = revoke_verbs + impl_verbs

    for patterns in groups:
        iso = _pick_date(_candidate_dates(compact, patterns), announcement_date)
        if iso:
            return iso

    # 兜底：正文明确写“公司股票将于DATE起被实施/实行/撤销”等
    verb = "(?:" + "|".join(verbs) + ")"
    fallback = (
        r"公司股票(?:将于|于|自)" + _DATE_CN + _WEEKDAY + r"(?:开市)?(?:起)?(?:被)?(?:叠加)?" + verb,
        r"股票(?:将于|于|自)" + _DATE_CN + _WEEKDAY + r"(?:开市)?(?:起)?(?:被)?(?:叠加)?" + verb,
    )
    iso = _pick_date(_candidate_dates(compact, fallback), announcement_date)
    if iso:
        return iso
    # 实施/撤销公告只写“停牌一天，自/于DATE开市起复牌”时，复牌日即生效日
    if "停牌" in compact and any(w in compact for w in verbs):
        iso = _pick_date(_candidate_dates(compact, (
            r"复牌时间[：:为]?" + _DATE_CN,
            r"(?:自|于|将于)" + _DATE_CN + _WEEKDAY + r"(?:开市)?(?:起)?复牌",
        )), announcement_date)
        if iso:
            return iso
    return None


def build_risk_intervals(
    events: Iterable[Mapping[str, Any]],
    *,
    delist_date: str | None = None,
) -> list[dict[str, Any]]:
    """把按日期排序的实施/撤销事件合并为 [start_date, end_date) 区间。

    * 撤销生效日 = 区间结束日（当天起不再 ST）；
    * 退市时仍未撤销的区间，结束日 = 退市日（当天起不再交易）；
    * 仍处 ST 且未退市的区间 end_date 为 None；
    * 事件同日先撤销再实施（如 *ST 转 ST）时，旧区间结束、新区间从同日开始。
    """
    ordered = sorted(
        events,
        key=lambda e: (str(e.get("date") or ""), str(e.get("announcement_id") or ""), str(e.get("title") or "")),
    )
    intervals: list[dict[str, Any]] = []
    active_type: str | None = None
    active_start: str | None = None
    active_source: str | None = None

    def close(end_date: str | None, source_note: str | None = None) -> None:
        nonlocal active_type, active_start, active_source
        if active_type is None or active_start is None:
            return
        if end_date is not None and end_date < active_start:
            # 数据异常（结束早于开始）不静默闭合，交给调用方检查
            raise ValueError(f"risk interval end {end_date} < start {active_start}")
        source = active_source or ""
        if source_note:
            source = f"{source};{source_note}" if source else source_note
        intervals.append({
            "start_date": active_start,
            "end_date": end_date,
            "type": active_type,
            "source": source,
        })
        active_type = None
        active_start = None
        active_source = None

    for event in ordered:
        event_date = str(event.get("date") or "")
        if not event_date:
            continue
        source = str(event.get("source") or event.get("announcement_id") or "")
        revoke_types = set(event.get("revoke_types") or ())
        if active_type is not None and revoke_types:
            # 任一风险警示撤销公告先结束当前区间；若同日又实施其他类型，随后重新开区间
            close(event_date)
        impl_type = event.get("implement_type")
        if impl_type:
            if active_type is None:
                active_type = impl_type
                active_start = event_date
                active_source = source
            elif active_type == impl_type:
                continue
            elif active_type == "*ST" and impl_type == "ST":
                # 已处于退市风险警示时叠加其他风险警示，仍以 *ST 为主
                continue
            else:
                close(event_date)
                active_type = impl_type
                active_start = event_date
                active_source = source

    if active_type is not None:
        if delist_date and active_start is not None and delist_date > active_start:
            close(delist_date, "delist_date")
        else:
            close(None)
    return intervals
