"""价投规则卡 v1.3 的纯函数实现（买入七条/八项原子条件、退出与兑现）。

口径说明（均写入报告）：
* PIT：财务/公司行为只用到复核日 T-1 已生效的数据（effective_date <= T-1）；
* 估值分位：近 5 年（不足 5 年但 >=3 年时用可得窗口并标注 truncated），仅正值入分布；
  买入估值条为 PE 分位<=30% 或 PB 分位<=30%（规则卡 v1.3 的“或”）；
* 股息率：近 12 个月已实施现金分红（除权除息日）÷ 当日收盘价，与近 3 年该序列中位数比较；
* 买入七条 = 估值分位 / FCF / 分红（股息率+近3年至少一次现金分红）/ ROE3年 / ROIC /
  经营现金流÷净利润3年 / 非金融负债率；另给出 8 项原子条件明细；
* realization = 最近完整年度 ROE>=10% 且（买入日次年起每个完整自然年有现金分红 或 PE>=近5年50%分位）；
* 基本面恶化 = 最近连续 2 个报告期（年报/中报）ROE<8% 或 OCF/净利润<0.5（审计非标/违规担保占款无数据，未建模）。
"""

from __future__ import annotations

from datetime import date, timedelta
from statistics import median
from typing import Any, Iterable, Mapping, Sequence

PASS = "pass"
FAIL = "fail"
MISSING = "missing"
EXCLUDED = "excluded"

ENTRY_ATOMIC = (
    "valuation_percentile",
    "fcf_yield",
    "dividend_yield",
    "dividend_in_3y",
    "roe_3y",
    "roic",
    "ocf_to_netprofit_3y",
    "debt_ratio",
)
ENTRY_SEVEN = (
    "valuation_percentile",
    "fcf_yield",
    "dividend",
    "roe_3y",
    "roic",
    "ocf_to_netprofit_3y",
    "debt_ratio",
)


def parse_day(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    text = str(value).strip()[:10]
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def add_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:
        return day.replace(year=day.year + years, day=28)


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def is_st_on(intervals: Iterable[Mapping[str, Any] | tuple], day: str | date) -> bool:
    target = parse_day(day)
    if target is None:
        return False
    for item in intervals:
        if isinstance(item, Mapping):
            start = parse_day(item.get("start_date"))
            end = parse_day(item.get("end_date"))
        else:
            start = parse_day(item[0])
            end = parse_day(item[1])
        if start is None:
            continue
        if start <= target and (end is None or target < end):
            return True
    return False


def exists_on(list_date: str | date | None, delist_date: str | date | None, day: str | date) -> bool:
    target = parse_day(day)
    if target is None:
        return False
    listed = parse_day(list_date)
    if listed is not None and listed > target:
        return False
    delisted = parse_day(delist_date)
    if delisted is not None and target >= delisted:
        return False
    return True


def _valuation_window(
    rows: Sequence[Mapping[str, Any]],
    signal_day: date,
    *,
    years: int = 5,
    min_years: int = 3,
    tolerance_days: int = 15,
) -> dict[str, Any]:
    ordered = sorted(
        (r for r in rows if parse_day(r.get("trade_date")) and parse_day(r.get("trade_date")) <= signal_day),
        key=lambda r: str(r.get("trade_date"))[:10])
    by_day = {str(r.get("trade_date"))[:10]: r for r in ordered}
    current = by_day.get(signal_day.isoformat())
    window_start = add_years(signal_day, -years)
    min_start = add_years(signal_day, -min_years)
    window = [r for r in ordered if parse_day(r.get("trade_date")) >= window_start]
    if not window:
        return {"current": current, "window": [], "missing_reason": "估值序列查不到"}
    first_day = parse_day(window[0].get("trade_date"))
    if first_day is None or first_day > min_start + timedelta(days=tolerance_days):
        return {
            "current": current,
            "window": window,
            "missing_reason": (
                f"估值历史不足{min_years}年（区间起点 {min_start.isoformat()}，"
                f"最早可得 {first_day.isoformat() if first_day else '查不到'}，N={len(window)}）"),
        }
    truncated = first_day > window_start + timedelta(days=tolerance_days)
    return {
        "current": current,
        "window": window,
        "window_start": window_start.isoformat(),
        "min_start": min_start.isoformat(),
        "truncated": truncated,
        "first_day": first_day.isoformat(),
        "missing_reason": None,
    }


def _pct(hist: Sequence[float], value: float) -> float:
    if not hist:
        return 0.0
    return sum(1 for v in hist if v <= value) / len(hist)


def compute_valuation_condition(
    valuation_rows: Sequence[Mapping[str, Any]], signal_day: str | date,
) -> dict[str, Any]:
    day = parse_day(signal_day)
    if day is None:
        return {"status": MISSING, "missing_reason": "复核日非法"}
    win = _valuation_window(valuation_rows, day)
    current = win.get("current")
    if current is None:
        return {"status": MISSING, "missing_reason": f"复核日 {day.isoformat()} 无估值记录（停牌/未上市/已退市）"}
    if win.get("missing_reason"):
        return {"status": MISSING, "missing_reason": win["missing_reason"]}
    pe_now = _num(current.get("pe_ttm"))
    pb_now = _num(current.get("pb_mrq"))
    if pe_now is None or pb_now is None:
        return {"status": MISSING, "missing_reason": "PE_TTM 或 PB_MRQ 查不到"}
    if pe_now <= 0 or pb_now <= 0:
        return {
            "status": EXCLUDED,
            "excluded_reason": "PE_TTM<=0 或 PB<=0（universe.exclude；PB=0 视为无意义）",
            "value": {"pe_ttm": pe_now, "pb_mrq": pb_now},
        }
    pe_hist = [v for r in win["window"] if (v := _num(r.get("pe_ttm"))) is not None and v > 0]
    pb_hist = [v for r in win["window"] if (v := _num(r.get("pb_mrq"))) is not None and v > 0]
    if not pe_hist or not pb_hist:
        return {"status": MISSING, "missing_reason": "近5年 PE/PB 正值样本不足"}
    pe_pct = _pct(pe_hist, pe_now)
    pb_pct = _pct(pb_hist, pb_now)
    passed = pe_pct <= 0.30 or pb_pct <= 0.30
    return {
        "status": PASS if passed else FAIL,
        "value": {
            "pe_ttm": round(pe_now, 6), "pe_pct": round(pe_pct, 6), "pe_n": len(pe_hist),
            "pb_mrq": round(pb_now, 6), "pb_pct": round(pb_pct, 6), "pb_n": len(pb_hist),
            "score": round(min(pe_pct, pb_pct), 6),
            "truncated": bool(win.get("truncated")),
            "first_day": win.get("first_day"),
        },
    }


def compute_dividend_conditions(
    valuation_rows: Sequence[Mapping[str, Any]],
    actions: Sequence[Mapping[str, Any]],
    signal_day: str | date,
    action_status: str | None,
) -> dict[str, Any]:
    day = parse_day(signal_day)
    if day is None:
        return {"yield_status": MISSING, "has_dividend_status": MISSING,
                "missing_reason": "复核日非法"}
    if action_status in (None, "unavailable", "unverifiable"):
        return {
            "yield_status": MISSING, "has_dividend_status": MISSING,
            "missing_reason": f"公司行为数据缺失/不可核对（status={action_status}）",
        }
    win = _valuation_window(valuation_rows, day, years=3, min_years=3)
    current = win.get("current")
    if current is None:
        return {"yield_status": MISSING, "has_dividend_status": MISSING,
                "missing_reason": f"复核日 {day.isoformat()} 无估值记录"}
    if win.get("missing_reason"):
        return {"yield_status": MISSING, "has_dividend_status": MISSING,
                "missing_reason": win["missing_reason"]}
    cash_events: list[tuple[date, float]] = []
    for action in actions:
        if action.get("action_type") != "cash_dividend":
            continue
        ex_date = parse_day(action.get("ex_date"))
        amount = _num(action.get("cash_per_share"))
        if ex_date is not None and amount is not None and amount > 0 and ex_date <= day:
            cash_events.append((ex_date, amount))
    cash_events.sort()
    three_years_ago = add_years(day, -3)
    has_dividend = any(three_years_ago < ex_date <= day for ex_date, _ in cash_events)

    def trailing_dps(target: date) -> float:
        start = target - timedelta(days=365)
        return sum(amount for ex_date, amount in cash_events if start < ex_date <= target)

    yields: list[float] = []
    current_yield: float | None = None
    for row in win["window"]:
        trade_date = parse_day(row.get("trade_date"))
        price = _num(row.get("close_price"))
        if trade_date is None or price is None or price <= 0:
            continue
        y = trailing_dps(trade_date) / price
        yields.append(y)
        if trade_date == day:
            current_yield = y
    if not yields or current_yield is None:
        return {"yield_status": MISSING, "has_dividend_status": MISSING,
                "missing_reason": "窗口内无有效收盘价"}
    med = median(yields)
    yield_ok = current_yield >= med - 1e-12
    partial = action_status == "partial"
    return {
        "yield_status": PASS if yield_ok else FAIL,
        "has_dividend_status": PASS if has_dividend else FAIL,
        "value": {
            "current_yield": round(current_yield, 8),
            "median_3y": round(med, 8),
            "n_days": len(yields),
            "cash_events": len(cash_events),
            "partial_actions": partial,
            "truncated": bool(win.get("truncated")),
        },
        "missing_reason": None,
    }


def _annual_reports(reports: Sequence[Mapping[str, Any]], signal_day: date | str) -> list[Mapping[str, Any]]:
    target = parse_day(signal_day)
    if target is None:
        return []
    picked: list[Mapping[str, Any]] = []
    for row in reports:
        rd = parse_day(row.get("report_date"))
        eff = parse_day(row.get("effective_date"))
        if rd is None or eff is None or eff > target:
            continue
        if not (rd.month == 12 and rd.day == 31):
            continue
        rtype = str(row.get("report_type") or "")
        if rtype and "年报" not in rtype:
            continue
        picked.append(row)
    picked.sort(key=lambda r: str(r.get("report_date")))
    return picked


def _consecutive_annual(reports: Sequence[Mapping[str, Any]], signal_day: date | str, count: int = 3) -> tuple[list[Mapping[str, Any]], str | None]:
    annuals = _annual_reports(reports, signal_day)
    if len(annuals) < count:
        return [], f"已生效年报不足{count}期（N={len(annuals)}）"
    latest = annuals[-count:]
    years = [parse_day(r.get("report_date")).year for r in latest]
    for prev, cur in zip(years, years[1:]):
        if cur != prev + 1:
            return [], f"连续{count}年年报不足（缺{prev + 1}年）"
    return latest, None


def _latest_annual(reports: Sequence[Mapping[str, Any]], signal_day: date | str) -> Mapping[str, Any] | None:
    annuals = _annual_reports(reports, signal_day)
    return annuals[-1] if annuals else None


def compute_fcf_yield(
    reports: Sequence[Mapping[str, Any]],
    valuation_row: Mapping[str, Any] | None,
    signal_day: str | date,
) -> dict[str, Any]:
    day = parse_day(signal_day)
    if day is None:
        return {"status": MISSING, "missing_reason": "复核日非法"}
    report = _latest_annual(reports, day)
    if report is None:
        return {"status": MISSING, "missing_reason": "复核日 T-1 前无已生效年报"}
    ocf = _num(report.get("netcash_operate"))
    capex = _num(report.get("construct_long_asset"))
    fcf = _num(report.get("free_cash_flow"))
    if fcf is None:
        if ocf is None or capex is None:
            return {"status": MISSING, "missing_reason": "经营现金流或购建长期资产现金查不到"}
        fcf = ocf - capex
    if valuation_row is None:
        return {"status": MISSING, "missing_reason": "复核日无估值/总市值"}
    mktcap = _num(valuation_row.get("total_market_cap"))
    if mktcap is None or mktcap <= 0:
        return {"status": MISSING, "missing_reason": "总市值查不到或<=0"}
    value = fcf / mktcap
    return {
        "status": PASS if value >= 0.03 else FAIL,
        "value": {
            "fcf": round(fcf, 2), "market_cap": round(mktcap, 2),
            "fcf_yield": round(value, 8), "report_date": str(report.get("report_date")),
        },
    }


def compute_quality_conditions(
    reports: Sequence[Mapping[str, Any]], signal_day: str | date,
) -> dict[str, dict[str, Any]]:
    day = parse_day(signal_day)
    out: dict[str, dict[str, Any]] = {}
    if day is None:
        return {k: {"status": MISSING, "missing_reason": "复核日非法"}
                for k in ("roe_3y", "roic", "ocf_to_netprofit_3y", "debt_ratio")}
    series, reason = _consecutive_annual(reports, day, 3)
    if reason:
        out["roe_3y"] = {"status": MISSING, "missing_reason": reason}
        out["ocf_to_netprofit_3y"] = {"status": MISSING, "missing_reason": reason}
    else:
        roe_values = [_num(r.get("roe_weighted")) for r in series]
        if any(v is None for v in roe_values):
            out["roe_3y"] = {"status": MISSING, "missing_reason": "加权ROE字段缺失"}
        else:
            out["roe_3y"] = {
                "status": PASS if all(v >= 10.0 for v in roe_values) else FAIL,
                "value": {"years": [
                    {"report_date": str(r.get("report_date")), "roe": v}
                    for r, v in zip(series, roe_values)
                ]},
            }
        ratios: list[float | None] = []
        for r in series:
            ocf = _num(r.get("netcash_operate"))
            profit = _num(r.get("parent_net_profit"))
            if ocf is None or profit is None:
                ratios.append(None)
            elif profit <= 0:
                ratios.append(float("-inf"))
            else:
                ratios.append(ocf / profit)
        if any(v is None for v in ratios):
            out["ocf_to_netprofit_3y"] = {"status": MISSING, "missing_reason": "经营现金流或归母净利润查不到"}
        else:
            passed = all(v != float("-inf") and v >= 0.8 for v in ratios)
            out["ocf_to_netprofit_3y"] = {
                "status": PASS if passed else FAIL,
                "value": {"ratios": [None if v == float("-inf") else round(v, 6) for v in ratios],
                          "profit_nonpositive": any(v == float("-inf") for v in ratios)},
            }
    latest = _latest_annual(reports, day)
    if latest is None:
        out["roic"] = {"status": MISSING, "missing_reason": "复核日 T-1 前无已生效年报"}
        out["debt_ratio"] = {"status": MISSING, "missing_reason": "复核日 T-1 前无已生效年报"}
        return out
    roic = _num(latest.get("roic"))
    if roic is None:
        out["roic"] = {"status": MISSING, "missing_reason": "ROIC字段查不到"}
    else:
        out["roic"] = {
            "status": PASS if roic >= 8.0 else FAIL,
            "value": {"roic": roic, "report_date": str(latest.get("report_date"))},
        }
    debt = _num(latest.get("debt_ratio"))
    if debt is None:
        assets = _num(latest.get("total_assets"))
        liabilities = _num(latest.get("total_liabilities"))
        if assets and liabilities is not None and assets > 0:
            debt = liabilities / assets * 100.0
    if debt is None:
        out["debt_ratio"] = {"status": MISSING, "missing_reason": "负债率/资产负债字段查不到"}
    else:
        out["debt_ratio"] = {
            "status": PASS if debt <= 60.0 else FAIL,
            "value": {"debt_ratio_pct": round(debt, 4), "report_date": str(latest.get("report_date"))},
        }
    return out


def evaluate_entry(
    *,
    valuation_rows: Sequence[Mapping[str, Any]],
    financial_reports: Sequence[Mapping[str, Any]],
    actions: Sequence[Mapping[str, Any]],
    action_status: str | None,
    signal_day: str | date,
) -> dict[str, Any]:
    day = parse_day(signal_day)
    val_cond = compute_valuation_condition(valuation_rows, day)
    valuation_row = None
    if day is not None:
        for row in valuation_rows:
            if str(row.get("trade_date"))[:10] == day.isoformat():
                valuation_row = row
                break
    fcf_cond = compute_fcf_yield(financial_reports, valuation_row, day)
    div_cond = compute_dividend_conditions(valuation_rows, actions, day, action_status)
    quality = compute_quality_conditions(financial_reports, day)

    atomic: dict[str, dict[str, Any]] = {
        "valuation_percentile": val_cond,
        "fcf_yield": fcf_cond,
        "dividend_yield": {
            "status": div_cond["yield_status"],
            "value": div_cond.get("value"),
            "missing_reason": div_cond.get("missing_reason"),
        },
        "dividend_in_3y": {
            "status": div_cond["has_dividend_status"],
            "value": div_cond.get("value"),
            "missing_reason": div_cond.get("missing_reason"),
        },
        **quality,
    }
    seven: dict[str, str] = {
        "valuation_percentile": atomic["valuation_percentile"]["status"],
        "fcf_yield": atomic["fcf_yield"]["status"],
        "dividend": (
            PASS if atomic["dividend_yield"]["status"] == PASS and atomic["dividend_in_3y"]["status"] == PASS
            else MISSING if MISSING in (atomic["dividend_yield"]["status"], atomic["dividend_in_3y"]["status"])
            else FAIL
        ),
        "roe_3y": atomic["roe_3y"]["status"],
        "roic": atomic["roic"]["status"],
        "ocf_to_netprofit_3y": atomic["ocf_to_netprofit_3y"]["status"],
        "debt_ratio": atomic["debt_ratio"]["status"],
    }
    joint = all(atomic[k]["status"] == PASS for k in ENTRY_ATOMIC)
    return {
        "atomic": atomic,
        "seven": seven,
        "joint_pass": joint,
        "valuation_score": (val_cond.get("value") or {}).get("score"),
        "excluded_reason": val_cond.get("excluded_reason"),
    }


def compute_valuation_repair(
    valuation_rows: Sequence[Mapping[str, Any]], signal_day: str | date,
) -> dict[str, Any]:
    day = parse_day(signal_day)
    if day is None:
        return {"trigger": False, "unlock": False, "missing_reason": "复核日非法"}
    win = _valuation_window(valuation_rows, day)
    current = win.get("current")
    if current is None or win.get("missing_reason"):
        return {"trigger": False, "unlock": False,
                "missing_reason": win.get("missing_reason") or "复核日无估值记录"}
    pe_now = _num(current.get("pe_ttm"))
    if pe_now is None or pe_now <= 0:
        return {"trigger": False, "unlock": False, "missing_reason": "PE_TTM 非正或查不到"}
    pe_hist = [v for r in win["window"] if (v := _num(r.get("pe_ttm"))) is not None and v > 0]
    if not pe_hist:
        return {"trigger": False, "unlock": False, "missing_reason": "近5年PE正值样本不足"}
    pct = _pct(pe_hist, pe_now)
    return {
        "trigger": pct >= 0.70,
        "unlock": pct <= 0.30,
        "pe_pct": pct,
        "pe_ttm": pe_now,
        "truncated": bool(win.get("truncated")),
        "missing_reason": None,
    }


def compute_realization(
    *,
    reports: Sequence[Mapping[str, Any]],
    valuation_rows: Sequence[Mapping[str, Any]],
    actions: Sequence[Mapping[str, Any]],
    action_status: str | None,
    buy_date: str | date,
    signal_day: str | date,
) -> dict[str, Any]:
    day = parse_day(signal_day)
    bought = parse_day(buy_date)
    if day is None or bought is None:
        return {"realized": False, "roe_ok": False, "dividend_ok": False, "pe_ok": False}
    latest = _latest_annual(reports, day)
    roe = _num(latest.get("roe_weighted")) if latest else None
    roe_ok = roe is not None and roe >= 10.0
    complete_years = list(range(bought.year + 1, day.year))
    dividend_ok = True
    if action_status in (None, "unavailable", "unverifiable"):
        dividend_ok = False if complete_years else False
    else:
        cash_dates = [
            parse_day(a.get("ex_date")) for a in actions
            if a.get("action_type") == "cash_dividend" and (_num(a.get("cash_per_share")) or 0) > 0
        ]
        cash_dates = [d for d in cash_dates if d is not None]
        if complete_years:
            dividend_ok = all(
                any(d.year == year for d in cash_dates) for year in complete_years
            )
        else:
            dividend_ok = True  # 尚无完整自然年
    repair = compute_valuation_repair(valuation_rows, day)
    pe_pct = repair.get("pe_pct")
    pe_ok = pe_pct is not None and pe_pct >= 0.50
    realized = bool(roe_ok and (dividend_ok or pe_ok))
    return {
        "realized": realized, "roe_ok": roe_ok, "dividend_ok": dividend_ok,
        "pe_ok": pe_ok, "pe_pct": pe_pct, "complete_years": complete_years,
    }


def compute_deterioration(
    reports: Sequence[Mapping[str, Any]], signal_day: str | date,
) -> dict[str, Any]:
    day = parse_day(signal_day)
    if day is None:
        return {"deteriorated": False, "missing_reason": "复核日非法"}
    periodic: list[Mapping[str, Any]] = []
    for row in reports:
        rd = parse_day(row.get("report_date"))
        eff = parse_day(row.get("effective_date"))
        if rd is None or eff is None or eff > day:
            continue
        if (rd.month, rd.day) not in ((6, 30), (12, 31)):
            continue
        rtype = str(row.get("report_type") or "")
        if rtype and not ("年报" in rtype or "中报" in rtype or "半年" in rtype):
            continue
        periodic.append(row)
    periodic.sort(key=lambda r: str(r.get("report_date")))
    if len(periodic) < 2:
        return {"deteriorated": False, "missing_reason": "连续2报告期不足"}
    latest = periodic[-1]
    prev = periodic[-2]
    latest_rd = parse_day(latest.get("report_date"))
    prev_rd = parse_day(prev.get("report_date"))
    consecutive = (
        (latest_rd.month == 6 and prev_rd == date(latest_rd.year - 1, 12, 31))
        or (latest_rd.month == 12 and prev_rd == date(latest_rd.year, 6, 30))
        or (latest_rd.month == 12 and prev_rd == date(latest_rd.year - 1, 12, 31))
    )
    if not consecutive:
        return {"deteriorated": False, "missing_reason": "最近两期报告不连续"}
    roe_flags = []
    ocf_flags = []
    for row in (prev, latest):
        roe = _num(row.get("roe_weighted"))
        if roe is not None:
            roe_flags.append(roe < 8.0)
        ocf = _num(row.get("netcash_operate"))
        profit = _num(row.get("parent_net_profit"))
        if ocf is not None and profit is not None:
            ocf_flags.append(True if profit <= 0 else (ocf / profit) < 0.5)
    roe_bad = len(roe_flags) == 2 and all(roe_flags)
    ocf_bad = len(ocf_flags) == 2 and all(ocf_flags)
    return {
        "deteriorated": bool(roe_bad or ocf_bad),
        "roe_bad": roe_bad, "ocf_bad": ocf_bad,
        "periods": [str(prev.get("report_date")), str(latest.get("report_date"))],
        "missing_reason": None,
    }
