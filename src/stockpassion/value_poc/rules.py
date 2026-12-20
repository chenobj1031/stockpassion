"""价投 PoC 的可计算性规则与数据清洗（纯函数，便于单测与变异验证）。

口径（v1，用户 2026-12-20 拍板；所有阈值均为“候选，未批准”）：
* PIT 财务：公告日 T+1 生效——取公告日之后的下一个交易日；公告日当天不可用。
* 停牌填充行：以同花顺 raw 日线日期为真值，估值表中存在、raw 中不存在的日期视为填充行剔除。
* 金融排除：银行/保险/券商在全部选股规则之前直接排除，不参与通过/不通过统计。
* ST：按带生效日期的状态表切换，不使用当前简称倒推。
* 股息率：近 12 个月已实施现金分红（除权除息日）÷ 当日收盘价；与近 3 年该序列中位数比较。
* PE/PB 分位：当前值在自身近 5 年（剔除停牌填充行）分布中的分位；PE≤0 视为亏损不通过。
"""

from __future__ import annotations

from datetime import date, timedelta
from statistics import median
from typing import Any, Iterable, Mapping, Sequence

THRESHOLD_LABEL = "候选，未批准"

RULES: dict[str, dict[str, str]] = {
    "financial_exclusion": {
        "label": "金融排除",
        "threshold": "银行/保险/券商直接排除（不进入选股规则）",
    },
    "pe_pb_percentile": {
        "label": "PE/PB 自身近5年分位",
        "threshold": "PE_TTM 与 PB_MRQ 各自近5年分位均 ≤30%（候选，未批准）",
    },
    "dividend_yield": {
        "label": "股息率不低于近3年中位数",
        "threshold": "股息率 ≥ 近3年股息率中位数（候选，未批准）",
    },
    "fcf_yield": {
        "label": "FCF收益率",
        "threshold": "FCF收益率 ≥ 3%（候选，未批准）",
    },
    "roe_3y": {
        "label": "ROE连续3年",
        "threshold": "ROE ≥ 10% 连续3年（候选，未批准）",
    },
    "roic": {
        "label": "ROIC",
        "threshold": "ROIC ≥ 8%（候选，未批准）",
    },
    "ocf_to_netprofit": {
        "label": "经营现金流/净利润",
        "threshold": "经营现金流/归母净利润 ≥ 0.8（候选，未批准）",
    },
    "debt_ratio": {
        "label": "非金融负债率",
        "threshold": "非金融负债率 ≤ 60% 或低于行业中位（行业数据取不到标查不到）（候选，未批准）",
    },
}

PASS = "pass"
FAIL = "fail"
MISSING = "missing"
EXCLUDED = "excluded"


def parse_day(value: str | date | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    text = str(value).strip()[:10]
    if not text:
        return None
    return date.fromisoformat(text)


def iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


# ---------- PIT：公告日 T+1 生效 ----------


def effective_trading_day(
    notice_date: str | date,
    calendar_days: Sequence[str | date],
) -> str | None:
    """公告日之后的下一个交易日（严格大于公告日）；日历未覆盖返回 None。

    公告日当天不可用；公告日在非交易日（周末/节假日）时，取其后的第一个交易日。
    """
    notice = parse_day(notice_date)
    if notice is None:
        return None
    for raw_day in calendar_days:
        day = parse_day(raw_day)
        if day is not None and day > notice:
            return day.isoformat()
    return None


def select_latest_report(
    reports: Iterable[Mapping[str, Any]],
    as_of: str | date,
    *,
    require_annual: bool = True,
) -> Mapping[str, Any] | None:
    """按 T+1 生效日选 as_of 当时可得的最新一期财报（默认只认年报）。"""
    day = parse_day(as_of)
    if day is None:
        return None
    candidates: list[tuple[date, date, Mapping[str, Any]]] = []
    for row in reports:
        eff = parse_day(row.get("effective_date"))
        report_date = parse_day(row.get("report_date"))
        if eff is None or report_date is None or eff > day:
            continue
        if require_annual and not str(row.get("report_type") or "").startswith("年报") and not (
            report_date.month == 12 and report_date.day == 31
        ):
            continue
        candidates.append((eff, report_date, row))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[1], item[0]))
    return candidates[-1][2]


def select_annual_series(
    reports: Iterable[Mapping[str, Any]],
    as_of: str | date,
    years: int = 3,
) -> tuple[list[Mapping[str, Any]], str | None]:
    """选 as_of 当时已生效的最近 years 期连续年报；不连续或不足返回缺失原因。"""
    day = parse_day(as_of)
    if day is None:
        return [], "as_of 非法"
    by_year: dict[int, Mapping[str, Any]] = {}
    for row in reports:
        eff = parse_day(row.get("effective_date"))
        report_date = parse_day(row.get("report_date"))
        if eff is None or report_date is None or eff > day:
            continue
        if not (report_date.month == 12 and report_date.day == 31):
            continue
        if str(row.get("report_type") or "") and "年报" not in str(row.get("report_type")):
            continue
        # 同一财年若有多条，保留生效日最晚的一条
        prev = by_year.get(report_date.year)
        if prev is None or (parse_day(prev.get("effective_date")) or date.min) <= eff:
            by_year[report_date.year] = row
    if not by_year:
        return [], "年报查不到"
    years_sorted = sorted(by_year, reverse=True)
    latest_year = years_sorted[0]
    picked: list[Mapping[str, Any]] = []
    for offset in range(years):
        year = latest_year - offset
        if year not in by_year:
            return [], f"连续{years}年年报不足（缺{year}年）"
        picked.append(by_year[year])
    return picked, None


# ---------- 停牌填充行剔除 ----------


def filter_suspension_fills(
    valuation_rows: Sequence[Mapping[str, Any]],
    raw_trade_dates: set[str] | None,
) -> dict[str, Any]:
    """剔除停牌日填充行。

    raw_trade_dates 为同花顺 raw 日线日期集合；为 None 表示 raw 查不到，
    此时无法判定停牌填充，原样保留并明确标记 checked=False（不声称已剔除）。
    """
    if raw_trade_dates is None:
        return {
            "kept": list(valuation_rows),
            "removed": [],
            "checked": False,
            "status": "raw_unavailable",
        }
    kept: list[Mapping[str, Any]] = []
    removed: list[Mapping[str, Any]] = []
    for row in valuation_rows:
        trade_date = str(row.get("trade_date"))[:10]
        if trade_date in raw_trade_dates:
            kept.append(row)
        else:
            removed.append({**row, "fill_reason": "估值表有、同花顺raw无（停牌日填充行）"})
    return {
        "kept": kept,
        "removed": removed,
        "checked": True,
        "status": "checked",
    }


# ---------- 金融排除 ----------


FINANCIAL_SUBTYPES = ("银行", "保险", "券商")


def classify_financial(
    industry: str | None,
    industry_csrc: str | None = None,
    org_type: str | None = None,
) -> tuple[bool, str | None]:
    """判断是否属于需排除的金融股（银行/保险/券商）。"""
    for text in (org_type or "",):
        if text in ("银行", "保险", "证券"):
            return True, {"证券": "券商"}.get(text, text)
    for text in (industry or "", industry_csrc or ""):
        if not text:
            continue
        is_fin = text.startswith("金融") or text.startswith("金融业")
        if not is_fin:
            continue
        # “非银行金融-保险/证券”里含“银行”二字，必须先排除“非银行”再判银行
        if "银行" in text and "非银行" not in text:
            return True, "银行"
        if "保险" in text:
            return True, "保险"
        if "证券" in text:
            return True, "券商"
    return False, None


# ---------- ST 生效日 ----------


def is_st_on(entries: Iterable[Mapping[str, Any]], day: str | date) -> bool:
    """按带生效日期的状态表判断 day 当天是否 ST；无记录按非 ST（不倒推）。"""
    target = parse_day(day)
    if target is None:
        return False
    ordered = sorted(entries, key=lambda item: str(item.get("effective_date") or ""))
    state = False
    for entry in ordered:
        eff = parse_day(entry.get("effective_date"))
        if eff is None or eff > target:
            continue
        state = bool(entry.get("is_st"))
    return state


# ---------- 规则计算 ----------


def _result(
    rule_name: str,
    status: str,
    *,
    value: Any = None,
    detail: str = "",
    missing_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "rule_name": rule_name,
        "status": status,
        "value": value,
        "threshold": RULES[rule_name]["threshold"],
        "threshold_label": THRESHOLD_LABEL,
        "detail": detail,
        "missing_reason": missing_reason,
    }


def _year_shift(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year - years)
    except ValueError:  # 2月29日
        return day.replace(year=day.year - years, day=28)


def _coverage_ok(rows: Sequence[Mapping[str, Any]], start: date, tolerance_days: int = 15) -> bool:
    if not rows:
        return False
    first = parse_day(rows[0].get("trade_date"))
    return first is not None and first <= start + timedelta(days=tolerance_days)


def compute_pe_pb_percentile(
    valuation_rows: Sequence[Mapping[str, Any]],
    as_of: str | date,
) -> dict[str, Any]:
    day = parse_day(as_of)
    if day is None:
        return _result("pe_pb_percentile", MISSING, missing_reason="as_of 非法")
    rows = sorted(
        (r for r in valuation_rows if str(r.get("trade_date"))[:10] <= day.isoformat()),
        key=lambda r: str(r.get("trade_date")),
    )
    if not rows:
        return _result("pe_pb_percentile", MISSING, missing_reason="估值序列查不到（可能已退市）")
    by_day = {str(r.get("trade_date"))[:10]: r for r in rows}
    current = by_day.get(day.isoformat())
    if current is None:
        return _result(
            "pe_pb_percentile", MISSING,
            missing_reason=f"as_of {day.isoformat()} 无估值记录（可能已退市或尚未上市）")
    window_start = _year_shift(day, 5)
    window = [r for r in rows if (parse_day(r.get("trade_date")) or date.min) >= window_start]
    if not _coverage_ok(window, window_start):
        first = parse_day(window[0].get("trade_date")) if window else None
        return _result(
            "pe_pb_percentile", MISSING,
            missing_reason=(
                f"上市不足5年，近5年估值历史不足（区间起点 {window_start.isoformat()}，"
                f"最早可得 {iso(first) or '查不到'}，N={len(window)}）"))

    pe_now = current.get("pe_ttm")
    pb_now = current.get("pb_mrq")
    if pe_now is None or pb_now is None:
        return _result("pe_pb_percentile", MISSING, missing_reason="PE_TTM 或 PB_MRQ 查不到")
    if pe_now <= 0:
        return _result(
            "pe_pb_percentile", FAIL, value={"pe_ttm": pe_now, "pb_mrq": pb_now},
            detail="PE_TTM ≤ 0（亏损），不满足低估值分位")
    if pb_now <= 0:
        return _result(
            "pe_pb_percentile", FAIL, value={"pe_ttm": pe_now, "pb_mrq": pb_now},
            detail="PB_MRQ ≤ 0，分位无意义")

    pe_hist = [float(r["pe_ttm"]) for r in window if r.get("pe_ttm") is not None and float(r["pe_ttm"]) > 0]
    pb_hist = [float(r["pb_mrq"]) for r in window if r.get("pb_mrq") is not None and float(r["pb_mrq"]) > 0]
    if not pe_hist or not pb_hist:
        return _result("pe_pb_percentile", MISSING, missing_reason="近5年 PE/PB 有效样本不足")
    pe_rank = sum(1 for v in pe_hist if v <= float(pe_now)) / len(pe_hist)
    pb_rank = sum(1 for v in pb_hist if v <= float(pb_now)) / len(pb_hist)
    passed = pe_rank <= 0.30 and pb_rank <= 0.30
    return _result(
        "pe_pb_percentile",
        PASS if passed else FAIL,
        value={
            "pe_ttm": round(float(pe_now), 6),
            "pe_pct": round(pe_rank, 6),
            "pe_n": len(pe_hist),
            "pb_mrq": round(float(pb_now), 6),
            "pb_pct": round(pb_rank, 6),
            "pb_n": len(pb_hist),
            "window_start": window_start.isoformat(),
        },
        detail=(
            f"PE={pe_now:.4f} 分位={pe_rank:.2%}（N={len(pe_hist)}）；"
            f"PB={pb_now:.4f} 分位={pb_rank:.2%}（N={len(pb_hist)}）；"
            "两者均≤30% 才通过"),
    )


def compute_dividend_yield_rule(
    valuation_rows: Sequence[Mapping[str, Any]],
    actions: Sequence[Mapping[str, Any]],
    as_of: str | date,
    *,
    actions_available: bool = True,
) -> dict[str, Any]:
    day = parse_day(as_of)
    if day is None:
        return _result("dividend_yield", MISSING, missing_reason="as_of 非法")
    if not actions_available:
        return _result("dividend_yield", MISSING, missing_reason="公司行为数据查不到")
    rows = sorted(
        (r for r in valuation_rows if str(r.get("trade_date"))[:10] <= day.isoformat()),
        key=lambda r: str(r.get("trade_date")),
    )
    if not rows:
        return _result("dividend_yield", MISSING, missing_reason="估值序列查不到（可能已退市）")
    by_day = {str(r.get("trade_date"))[:10]: r for r in rows}
    if day.isoformat() not in by_day:
        return _result(
            "dividend_yield", MISSING,
            missing_reason=f"as_of {day.isoformat()} 无估值记录（可能已退市或尚未上市）")
    window_start = _year_shift(day, 3)
    window = [r for r in rows if (parse_day(r.get("trade_date")) or date.min) >= window_start]
    if not _coverage_ok(window, window_start):
        first = parse_day(window[0].get("trade_date")) if window else None
        return _result(
            "dividend_yield", MISSING,
            missing_reason=(
                f"上市不足3年，近3年估值历史不足（区间起点 {window_start.isoformat()}，"
                f"最早可得 {iso(first) or '查不到'}，N={len(window)}）"))

    cash_events: list[tuple[date, float]] = []
    for action in actions:
        if action.get("action_type") != "cash_dividend":
            continue
        ex_date = parse_day(action.get("ex_date"))
        amount = action.get("cash_per_share")
        if ex_date is None or amount is None or float(amount) <= 0:
            continue
        cash_events.append((ex_date, float(amount)))
    cash_events.sort()

    def trailing_dps(target: date) -> float:
        start = target - timedelta(days=365)
        return sum(amount for ex_date, amount in cash_events if start < ex_date <= target)

    yields: list[tuple[str, float]] = []
    for row in window:
        trade_date = parse_day(row.get("trade_date"))
        price = row.get("close_price")
        if trade_date is None or price is None or float(price) <= 0:
            continue
        yields.append((trade_date.isoformat(), trailing_dps(trade_date) / float(price)))
    if not yields:
        return _result("dividend_yield", MISSING, missing_reason="窗口内无有效收盘价")
    current_yield = yields[-1][1]
    med = median(v for _, v in yields)
    passed = current_yield >= med
    return _result(
        "dividend_yield",
        PASS if passed else FAIL,
        value={
            "current_yield": round(current_yield, 8),
            "median_3y": round(med, 8),
            "n": len(yields),
            "cash_events_used": len(cash_events),
        },
        detail=(
            f"当前股息率={current_yield:.4%}，近3年中位数={med:.4%}，"
            f"样本天数 N={len(yields)}，现金分红事件 N={len(cash_events)}"
            + ("（近3年无现金分红，当前与中位均为0）"
               if current_yield == 0 and med == 0 else "")),
    )


def compute_latest_annual_metrics(
    reports: Sequence[Mapping[str, Any]],
    as_of: str | date,
) -> Mapping[str, Any] | None:
    return select_latest_report(reports, as_of, require_annual=True)


def compute_fcf_yield(
    reports: Sequence[Mapping[str, Any]],
    valuation_asof: Mapping[str, Any] | None,
    as_of: str | date,
) -> dict[str, Any]:
    report = compute_latest_annual_metrics(reports, as_of)
    if report is None:
        return _result("fcf_yield", MISSING, missing_reason="as_of 当时无已生效年报")
    ocf = report.get("netcash_operate")
    capex = report.get("construct_long_asset")
    if ocf is None or capex is None:
        return _result("fcf_yield", MISSING, missing_reason="经营现金流或购建长期资产现金查不到")
    if valuation_asof is None:
        return _result("fcf_yield", MISSING, missing_reason="as_of 无估值/总市值（可能已退市）")
    mktcap = valuation_asof.get("total_market_cap")
    if mktcap is None or float(mktcap) <= 0:
        return _result("fcf_yield", MISSING, missing_reason="总市值查不到或≤0")
    fcf = float(ocf) - float(capex)
    yield_value = fcf / float(mktcap)
    passed = yield_value >= 0.03
    return _result(
        "fcf_yield",
        PASS if passed else FAIL,
        value={
            "fcf": round(fcf, 2),
            "market_cap": round(float(mktcap), 2),
            "fcf_yield": round(yield_value, 8),
            "report_date": str(report.get("report_date")),
        },
        detail=(
            f"FCF=经营现金流({float(ocf):,.0f})-购建长期资产({float(capex):,.0f})={fcf:,.0f}；"
            f"总市值={float(mktcap):,.0f}；FCF收益率={yield_value:.4%}"),
    )


def compute_roe_3y(reports: Sequence[Mapping[str, Any]], as_of: str | date) -> dict[str, Any]:
    series, reason = select_annual_series(reports, as_of, years=3)
    if reason:
        return _result("roe_3y", MISSING, missing_reason=reason)
    values = [row.get("roe_weighted") for row in series]
    if any(v is None for v in values):
        return _result("roe_3y", MISSING, missing_reason="加权ROE字段缺失")
    passed = all(float(v) >= 10.0 for v in values)
    ordered = sorted(series, key=lambda r: str(r.get("report_date")))
    return _result(
        "roe_3y",
        PASS if passed else FAIL,
        value={
            "years": [
                {"report_date": str(r.get("report_date")), "roe": float(r["roe_weighted"])}
                for r in ordered
            ]
        },
        detail="连续3年加权ROE：" + "、".join(
            f"{str(r.get('report_date'))[:4]}={float(r['roe_weighted']):.2f}%"
            for r in ordered
        ),
    )


def compute_roic(reports: Sequence[Mapping[str, Any]], as_of: str | date) -> dict[str, Any]:
    report = compute_latest_annual_metrics(reports, as_of)
    if report is None:
        return _result("roic", MISSING, missing_reason="as_of 当时无已生效年报")
    roic = report.get("roic")
    if roic is None:
        return _result("roic", MISSING, missing_reason="ROIC字段查不到")
    passed = float(roic) >= 8.0
    return _result(
        "roic",
        PASS if passed else FAIL,
        value={"roic": float(roic), "report_date": str(report.get("report_date"))},
        detail=f"{str(report.get('report_date'))[:4]}年 ROIC={float(roic):.2f}%",
    )


def compute_ocf_to_netprofit(
    reports: Sequence[Mapping[str, Any]],
    as_of: str | date,
) -> dict[str, Any]:
    report = compute_latest_annual_metrics(reports, as_of)
    if report is None:
        return _result("ocf_to_netprofit", MISSING, missing_reason="as_of 当时无已生效年报")
    ocf = report.get("netcash_operate")
    profit = report.get("parent_net_profit")
    if ocf is None or profit is None:
        return _result("ocf_to_netprofit", MISSING, missing_reason="经营现金流或归母净利润查不到")
    if float(profit) <= 0:
        return _result(
            "ocf_to_netprofit", FAIL,
            value={"ocf": float(ocf), "parent_net_profit": float(profit)},
            detail="归母净利润≤0，经营现金流/净利润无经济意义，按不通过处理")
    ratio = float(ocf) / float(profit)
    passed = ratio >= 0.8
    return _result(
        "ocf_to_netprofit",
        PASS if passed else FAIL,
        value={
            "ocf": round(float(ocf), 2),
            "parent_net_profit": round(float(profit), 2),
            "ratio": round(ratio, 6),
            "report_date": str(report.get("report_date")),
        },
        detail=(
            f"经营现金流={float(ocf):,.0f}；归母净利润={float(profit):,.0f}；"
            f"比值={ratio:.3f}"),
    )


def compute_debt_ratio(
    reports: Sequence[Mapping[str, Any]],
    as_of: str | date,
    *,
    industry_available: bool = False,
) -> dict[str, Any]:
    report = compute_latest_annual_metrics(reports, as_of)
    if report is None:
        return _result("debt_ratio", MISSING, missing_reason="as_of 当时无已生效年报")
    debt_ratio = report.get("debt_ratio")
    if debt_ratio is None:
        assets = report.get("total_assets")
        liabilities = report.get("total_liabilities")
        if assets is None or liabilities is None or float(assets) <= 0:
            return _result("debt_ratio", MISSING, missing_reason="负债率/资产负债字段查不到")
        debt_ratio = float(liabilities) / float(assets) * 100.0
    if float(debt_ratio) <= 60.0:
        return _result(
            "debt_ratio", PASS,
            value={"debt_ratio_pct": round(float(debt_ratio), 4), "report_date": str(report.get("report_date"))},
            detail=f"负债率={float(debt_ratio):.2f}% ≤60%",
        )
    if not industry_available:
        return _result(
            "debt_ratio", MISSING,
            value={"debt_ratio_pct": round(float(debt_ratio), 4), "report_date": str(report.get("report_date"))},
            missing_reason=(
                f"负债率={float(debt_ratio):.2f}%>60%，但全市场同行业中位数查不到"
                "（仅有样本内当前行业标签，不能代表行业中位）"),
        )
    return _result("debt_ratio", FAIL, detail="负债率>60% 且不低于行业中位")


def evaluate_stock_rules(
    *,
    code: str,
    as_of: str,
    valuation_kept: Sequence[Mapping[str, Any]],
    financial_reports: Sequence[Mapping[str, Any]],
    corporate_actions: Sequence[Mapping[str, Any]],
    is_financial: bool,
    financial_subtype: str | None,
    actions_available: bool,
    industry_available: bool = False,
) -> list[dict[str, Any]]:
    """对单只股票跑全部候选规则；金融股只输出金融排除，不进入选股规则。"""
    if is_financial:
        excluded = {
            "financial_exclusion": _result(
                "financial_exclusion", EXCLUDED,
                value={"financial_subtype": financial_subtype},
                detail=f"金融股（{financial_subtype}）直接排除，不参与选股规则",
            )
        }
        for rule_name in RULES:
            if rule_name == "financial_exclusion":
                continue
            excluded[rule_name] = _result(
                rule_name, EXCLUDED,
                value={"financial_subtype": financial_subtype},
                detail=f"金融股（{financial_subtype}）直接排除，不计算该规则",
            )
        return [excluded[name] for name in RULES]
    as_of_day = parse_day(as_of)
    by_day = {str(r.get("trade_date"))[:10]: r for r in valuation_kept}
    valuation_asof = by_day.get(as_of) if as_of_day else None
    results = [
        _result("financial_exclusion", PASS, value={"is_financial": False}, detail="非金融，不触发排除"),
        compute_pe_pb_percentile(valuation_kept, as_of),
        compute_dividend_yield_rule(
            valuation_kept, corporate_actions, as_of, actions_available=actions_available),
        compute_fcf_yield(financial_reports, valuation_asof, as_of),
        compute_roe_3y(financial_reports, as_of),
        compute_roic(financial_reports, as_of),
        compute_ocf_to_netprofit(financial_reports, as_of),
        compute_debt_ratio(financial_reports, as_of, industry_available=industry_available),
    ]
    return results
