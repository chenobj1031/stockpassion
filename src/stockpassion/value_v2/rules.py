"""价投 v2 规则纯函数：PIT 财务/分红、资格、4 条硬门槛、综合分、卖出触发。

所有口径写死，不做参数搜索；缺失字段按规则卡 R2-17/R2-33 处理，不补、不估算。
"""

from __future__ import annotations

import calendar
from datetime import date, timedelta
from typing import Any, Iterable, Mapping, Sequence

from stockpassion import judgment_gate as JG
from stockpassion.value_v2 import config as C


# ---------- 日期/数值 ----------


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


def add_months(day: date, months: int) -> date:
    total = day.year * 12 + (day.month - 1) + months
    year, month = divmod(total, 12)
    month += 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


def add_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:
        return day.replace(year=day.year + years, day=28)


def num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ---------- 状态/存在 ----------


def is_st_on(intervals: Iterable[Mapping[str, Any]], day: str | date) -> bool:
    target = parse_day(day)
    if target is None:
        return False
    for item in intervals:
        typ = item.get("type")
        if typ is not None and str(typ) not in ("ST", "*ST"):
            continue
        start = parse_day(item.get("start_date"))
        end = parse_day(item.get("end_date"))
        if start is None:
            continue
        if start <= target and (end is None or target < end):
            return True
    return False


def exists_on(list_date: str | date | None, delist_date: str | date | None,
              day: str | date) -> bool:
    target = parse_day(day)
    if target is None:
        return False
    listed = parse_day(list_date)
    if listed is None or listed > target:
        return False
    delisted = parse_day(delist_date)
    if delisted is not None and target >= delisted:
        return False
    return True


def in_consolidation_on(event: Mapping[str, Any] | None, day: str | date) -> bool:
    """R2-11/R2-53/R2-55：以进入退市整理期公告日 T+1 生效，至退市日结束。"""
    if not event:
        return False
    target = parse_day(day)
    if target is None:
        return False
    effective = parse_day(event.get("effective_date"))
    delist = parse_day(event.get("delist_date"))
    if effective is None:
        return False
    if target < effective:
        return False
    if delist is not None and target >= delist:
        return False
    return True


# ---------- PIT 财务/分红 ----------


def _available_reports(reports: Sequence[Mapping[str, Any]], signal_day: date) -> list[Mapping[str, Any]]:
    """R2-16：只使用信号日 T-1 已生效的数据（effective_date <= T-1 且 notice_date < T-1）。"""
    out = []
    for r in reports:
        eff = parse_day(r.get("effective_date"))
        if eff is None or eff > signal_day:
            continue
        notice = parse_day(r.get("notice_date"))
        if notice is not None and notice >= signal_day:
            continue
        out.append(r)
    return out


def _report_kind(report_date: date) -> str | None:
    if (report_date.month, report_date.day) == (12, 31):
        return "annual"
    if (report_date.month, report_date.day) == (6, 30):
        return "interim"
    return None


def build_fundamentals(
    reports: Sequence[Mapping[str, Any]],
    actions: Sequence[Mapping[str, Any]],
    signal_day: str | date,
    *,
    action_status: str | None = None,
) -> dict[str, Any]:
    """在信号日 T-1 构建 PIT 财务/分红指标；缺字段标 missing_reason。"""
    signal = parse_day(signal_day)
    if signal is None:
        return {"valid": False, "missing_reason": "信号日非法"}
    avail = _available_reports(reports, signal)
    annual_by_year: dict[int, Mapping[str, Any]] = {}
    interim_by_date: dict[str, Mapping[str, Any]] = {}
    periodic: list[tuple[date, Mapping[str, Any]]] = []
    for r in avail:
        rd = parse_day(r.get("report_date"))
        if rd is None:
            continue
        kind = _report_kind(rd)
        if kind == "annual":
            annual_by_year[rd.year] = r
        elif kind == "interim":
            interim_by_date[rd.isoformat()] = r
        else:
            continue
        periodic.append((rd, r))
    periodic.sort(key=lambda x: x[0])
    if not periodic:
        return {"valid": False, "missing_reason": "T-1 前无已生效财报"}

    latest_rd, latest = periodic[-1]
    latest_kind = _report_kind(latest_rd)
    # 最新一期必需字段：归母净资产/总资产/总负债/归母净利（中报用于 TTM）
    latest_profit = num(latest.get("parent_net_profit"))
    latest_equity = num(latest.get("total_parent_equity"))
    latest_assets = num(latest.get("total_assets"))
    latest_liabilities = num(latest.get("total_liabilities"))
    latest_fields_ok = (
        latest_profit is not None and latest_equity is not None
        and latest_assets is not None and latest_liabilities is not None
        and latest_assets > 0
    )

    # TTM 归母净利润
    ttm_profit: float | None = None
    if latest_kind == "annual":
        ttm_profit = latest_profit
    elif latest_kind == "interim":
        prev_annual = annual_by_year.get(latest_rd.year - 1)
        prev_interim = interim_by_date.get(f"{latest_rd.year - 1}-06-30")
        p_annual = num(prev_annual.get("parent_net_profit")) if prev_annual else None
        p_interim = num(prev_interim.get("parent_net_profit")) if prev_interim else None
        if None not in (latest_profit, p_annual, p_interim):
            ttm_profit = p_annual + latest_profit - p_interim

    # 最近 3 个完整会计年度（必须连续、含现金流量表）
    annuals_sorted = [annual_by_year[y] for y in sorted(annual_by_year)]
    last3 = annuals_sorted[-3:] if len(annuals_sorted) >= 3 else []
    last3_ok = len(last3) == 3
    if last3_ok:
        years = [parse_day(r.get("report_date")).year for r in last3]
        last3_ok = all(b == a + 1 for a, b in zip(years, years[1:]))
    cum_profit: float | None = None
    cum_ocf: float | None = None
    if last3_ok:
        profits = [num(r.get("parent_net_profit")) for r in last3]
        ocfs = [num(r.get("netcash_operate")) for r in last3]
        if all(v is not None for v in profits) and all(v is not None for v in ocfs):
            cum_profit = sum(profits)  # type: ignore[arg-type]
            cum_ocf = sum(ocfs)        # type: ignore[arg-type]
        else:
            last3_ok = False
    cash_conversion: float | None = None
    if cum_profit is not None and cum_ocf is not None and cum_profit > 0:
        cash_conversion = cum_ocf / cum_profit

    # 最近 2 个完整年度归母净利（R2-51④）
    last_two_profits: list[float | None] = []
    if len(annuals_sorted) >= 2:
        last_two_profits = [num(r.get("parent_net_profit")) for r in annuals_sorted[-2:]]

    debt_ratio: float | None = None
    if latest_assets is not None and latest_liabilities is not None and latest_assets > 0:
        debt_ratio = latest_liabilities / latest_assets
    roe_ttm: float | None = None
    if ttm_profit is not None and latest_equity is not None and latest_equity > 0:
        roe_ttm = ttm_profit / latest_equity

    # 分红：按除权除息日（R2-74），不使用预案公告日
    cash_events: list[tuple[date, float]] = []
    for a in actions:
        if a.get("action_type") != "cash_dividend":
            continue
        ex = parse_day(a.get("ex_date"))
        amt = num(a.get("cash_per_share"))
        if ex is not None and amt is not None and amt > 0 and ex <= signal:
            cash_events.append((ex, amt))
    cash_events.sort()
    div_missing = action_status in (None, "unavailable", "unverifiable")
    window_start = add_years(signal, -1)
    div_ttm: float | None
    if div_missing:
        div_ttm = None
    else:
        div_ttm = sum(amt for ex, amt in cash_events if window_start < ex <= signal)
    # 连续分红年数：过去 3 个完整自然年（按 ex_date）
    year = signal.year
    div_years = 0
    if not div_missing:
        for y in (year - 3, year - 2, year - 1):
            if any(ex.year == y for ex, _ in cash_events):
                div_years += 1
    # 三年累计现金分红（同一 3 个自然年，按 ex_date）
    div_3y = None if div_missing else sum(
        amt for ex, amt in cash_events if ex.year in (year - 3, year - 2, year - 1))
    p_ratio = None
    # P = 三年累计现金分红 / 三年累计归母净利润；每股分红需乘总股本，由 attach_dividend_yield 用 T-1 总股本补齐
    c_ratio = cash_conversion
    sustainability = 0.0

    return {
        "valid": True,
        "latest_report_date": latest_rd.isoformat(),
        "latest_kind": latest_kind,
        "latest_fields_ok": latest_fields_ok,
        "missing_reason": None if latest_fields_ok and ttm_profit is not None and last3_ok else (
            "最新一期财务必需字段缺失" if not latest_fields_ok else
            "TTM 归母净利无法计算" if ttm_profit is None else "不足连续 3 个完整会计年度财务数据"
        ),
        "ttm_profit": ttm_profit,
        "latest_equity": latest_equity,
        "latest_assets": latest_assets,
        "latest_liabilities": latest_liabilities,
        "debt_ratio": debt_ratio,
        "roe_ttm": roe_ttm,
        "last3_ok": last3_ok,
        "cum_profit": cum_profit,
        "cum_ocf": cum_ocf,
        "cash_conversion": cash_conversion,
        "last_two_annual_profits": last_two_profits,
        "dividend_missing": div_missing,
        "div_ttm": div_ttm,
        "div_years": div_years,
        "div_3y": div_3y,
        "p_ratio": p_ratio,
        "c_ratio": c_ratio,
        "sustainability_score": sustainability,
    }


def sustainability_score(cum_profit: float | None, p_ratio: float | None,
                         c_ratio: float | None) -> float:
    """R2-31 查表制，不做插值。"""
    if cum_profit is None or cum_profit <= 0 or p_ratio is None or p_ratio <= 0:
        return 0.0
    if p_ratio > 0.7:
        return 30.0
    if c_ratio is None:
        return 0.0
    return 60.0 if c_ratio < 0.8 else 100.0


def attach_dividend_yield(fund: dict[str, Any], close_price: float | None,
                          total_shares: float | None = None) -> dict[str, Any]:
    """用 T-1 收盘价/总股本补股息率（R2-20）与分红可持续分 P（R2-31）。"""
    out = dict(fund)
    if out.get("div_ttm") is None or close_price is None or close_price <= 0:
        out["div_yield"] = None
    else:
        out["div_yield"] = out["div_ttm"] / close_price
    p_ratio = None
    cum_profit = out.get("cum_profit")
    div_3y = out.get("div_3y")
    if (div_3y is not None and cum_profit is not None and cum_profit > 0
            and total_shares is not None and total_shares > 0):
        p_ratio = div_3y * total_shares / cum_profit
    out["p_ratio"] = p_ratio
    out["sustainability_score"] = sustainability_score(
        cum_profit, p_ratio, out.get("c_ratio"))
    return out


# ---------- 资格/硬门槛 ----------


def check_eligibility(
    *,
    code: str,
    stock: Mapping[str, Any],
    signal_day: str | date,
    valuation_row: Mapping[str, Any] | None,
    fund: Mapping[str, Any],
    risk_intervals: Sequence[Mapping[str, Any]],
    consolidation_event: Mapping[str, Any] | None,
    exclusions: set[str],
) -> dict[str, Any]:
    """R2-10~R2-17：资格（第 2 节）检查；返回 ok/reason 及 T-1 估值派生值。"""
    signal = parse_day(signal_day)
    if signal is None:
        return {"eligible": False, "reason": "信号日非法"}
    # 闸门：北交所无覆盖（口径不适用）-> 不能判，不得被默认板块/默认规则带过去
    if JG.is_bse_stock(code, stock.get("board")):
        gate = JG.bse_coverage_gate(code)
        return {
            "eligible": False, "reason": gate.reason,
            "judgment_gate": {**gate.to_dict(), "code": code},
        }
    if code in exclusions:
        return {"eligible": False, "reason": "v2_exclusions 19 只排除"}
    if not exists_on(stock.get("list_date"), stock.get("delist_date"), signal):
        return {"eligible": False, "reason": "信号日不存在（未上市/已退市）"}
    if is_st_on(risk_intervals, signal):
        return {"eligible": False, "reason": "ST/*ST 排除"}
    if in_consolidation_on(consolidation_event, signal):
        return {"eligible": False, "reason": "退市整理期排除"}
    if bool(stock.get("is_financial")):
        return {"eligible": False, "reason": "金融排除（当前分类，非 PIT）"}
    list_day = parse_day(stock.get("list_date"))
    if list_day is None or list_day > add_months(signal, -C.MIN_LIST_MONTHS):
        return {"eligible": False, "reason": "上市不足 36 个自然月"}
    if (not fund.get("valid") or not fund.get("latest_fields_ok")
            or not fund.get("last3_ok") or fund.get("missing_reason")):
        return {"eligible": False, "reason": fund.get("missing_reason") or "财务数据不足"}
    if valuation_row is None:
        return {"eligible": False, "reason": "T-1 估值/收盘价缺失"}
    close = num(valuation_row.get("close_price"))
    shares = num(valuation_row.get("total_shares"))
    if close is None or close <= 0 or shares is None or shares <= 0:
        return {"eligible": False, "reason": "T-1 收盘价或总股本缺失"}
    mktcap = close * shares  # R2-13：总市值 = T-1 收盘价 × 总股本
    ttm_profit = fund.get("ttm_profit")
    equity = fund.get("latest_equity")
    if ttm_profit is None or equity is None or ttm_profit <= 0 or equity <= 0:
        return {"eligible": False, "reason": "PE/PB <= 0（归母净利或归母净资产非正）"}
    pe = mktcap / ttm_profit
    pb = mktcap / equity
    if pe <= 0 or pb <= 0:
        return {"eligible": False, "reason": "PE/PB <= 0"}
    return {
        "eligible": True, "reason": None,
        "close_price": close, "total_shares": shares, "market_cap": mktcap,
        "pe_ttm": pe, "pb": pb,
        "ep": ttm_profit / mktcap, "bp": equity / mktcap,
    }


def hard_thresholds(fund: Mapping[str, Any], metrics: Mapping[str, Any]) -> dict[str, Any]:
    """R2-20~R2-23 四条硬门槛；缺字段视为不满足。"""
    div_yield = fund.get("div_yield")
    div_ttm = fund.get("div_ttm")
    roe = fund.get("roe_ttm")
    cum_profit = fund.get("cum_profit")
    cash_conv = fund.get("cash_conversion")
    pe = metrics.get("pe_ttm")
    pb = metrics.get("pb")
    g1 = bool(div_ttm is not None and div_ttm > 0 and div_yield is not None
              and div_yield >= C.DIV_YIELD_MIN)
    g2 = bool(roe is not None and roe >= C.ROE_MIN)
    g3 = bool(cum_profit is not None and cum_profit > 0
              and cash_conv is not None and cash_conv >= C.CASH_CONVERSION_MIN)
    g4 = bool(pe is not None and pb is not None
              and 0 < pe <= C.PE_MAX and 0 < pb <= C.PB_MAX)
    return {"G1": g1, "G2": g2, "G3": g3, "G4": g4,
            "hard_pass": bool(g1 and g2 and g3 and g4)}


# ---------- 综合分 ----------


def _pct(values: Sequence[float | None], x: float | None, n_pool: int,
         *, reverse: bool = False) -> float:
    if x is None or n_pool <= 0:
        return 0.0
    if reverse:
        count = sum(1 for v in values if v is not None and v >= x - 1e-12)
    else:
        count = sum(1 for v in values if v is not None and v <= x + 1e-12)
    return 100.0 * count / n_pool


def score_pool(items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """R2-30~R2-32：在资格池 N_pool 内计算百分位与综合分 S（0-100）。

    items 每项需含：code, ep, bp, roe_ttm, cash_conversion, cum_profit,
    debt_ratio, div_yield, div_years, sustainability_score。
    """
    n_pool = len(items)
    ep_vals = [it.get("ep") for it in items]
    bp_vals = [it.get("bp") for it in items]
    roe_vals = [it.get("roe_ttm") for it in items]
    cash_vals = [it.get("cash_conversion") for it in items]
    debt_vals = [it.get("debt_ratio") for it in items]
    yield_vals = [it.get("div_yield") for it in items]
    years_vals = [it.get("div_years") for it in items]
    out: list[dict[str, Any]] = []
    for it in items:
        row = dict(it)
        ep_score = _pct(ep_vals, it.get("ep"), n_pool)
        bp_score = _pct(bp_vals, it.get("bp"), n_pool)
        roe_score = _pct(roe_vals, it.get("roe_ttm"), n_pool)
        cum_profit = it.get("cum_profit")
        if cum_profit is None or cum_profit <= 0:
            cash_score = 0.0
        else:
            cash_score = _pct(cash_vals, it.get("cash_conversion"), n_pool)
        leverage_score = _pct(debt_vals, it.get("debt_ratio"), n_pool, reverse=True)
        yield_score = _pct(yield_vals, it.get("div_yield"), n_pool)
        years_score = _pct(years_vals, it.get("div_years"), n_pool)
        sustain_score = float(it.get("sustainability_score") or 0.0)
        valuation = (C.VALUATION_EP_WEIGHT * ep_score
                     + C.VALUATION_BP_WEIGHT * bp_score)
        quality = (C.QUALITY_ROE_WEIGHT * roe_score
                   + C.QUALITY_CASH_WEIGHT * cash_score
                   + C.QUALITY_LEVERAGE_WEIGHT * leverage_score)
        dividend = (C.DIVIDEND_YIELD_WEIGHT * yield_score
                    + C.DIVIDEND_YEARS_WEIGHT * years_score
                    + C.DIVIDEND_SUSTAIN_WEIGHT * sustain_score)
        total = (C.VALUATION_WEIGHT * valuation
                 + C.QUALITY_WEIGHT * quality
                 + C.DIVIDEND_WEIGHT * dividend)
        row.update({
            "n_pool": n_pool,
            "scores": {
                "valuation": valuation, "quality": quality, "dividend": dividend,
                "ep": ep_score, "bp": bp_score, "roe": roe_score, "cash": cash_score,
                "leverage": leverage_score, "yield": yield_score, "years": years_score,
                "sustainability": sustain_score,
            },
            "score": total,
        })
        out.append(row)
    return out


def rank_candidates(scored: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """R2-34 排序：S 降序；并列依次比股息率、ROE、上市日期早、代码升序。"""
    ordered = sorted(
        scored,
        key=lambda it: (
            -float(it["score"]),
            -(float(it["div_yield"]) if it.get("div_yield") is not None else float("-inf")),
            -(float(it["roe_ttm"]) if it.get("roe_ttm") is not None else float("-inf")),
            str(it.get("list_date") or "9999-99-99"),
            str(it["code"]),
        ),
    )
    out = []
    for idx, it in enumerate(ordered, 1):
        row = dict(it)
        row["rank"] = idx
        out.append(row)
    return out


# ---------- 卖出触发 ----------


def evaluate_sell_triggers(
    *,
    fund: Mapping[str, Any] | None,
    pe: float | None,
    pb: float | None,
    div_yield: float | None,
    rank: int | None,
    score: float | None,
    eligible: bool,
    hard_pass: bool,
    held_months: int,
    st_flag: bool,
    logic_event_types: Sequence[str] = (),
) -> dict[str, Any]:
    """R2-51~R2-54 卖出判定；返回原因列表与是否卖出。"""
    reasons: list[str] = []
    if st_flag or logic_event_types:
        reasons.append("R2-53")
    # R2-54 满 5 年强制卖出
    if held_months >= C.FORCE_SELL_MONTHS:
        reasons.append("R2-54_force_5y")
    if fund:
        roe = fund.get("roe_ttm")
        cum_profit = fund.get("cum_profit")
        cash_conv = fund.get("cash_conversion")
        if roe is not None and roe < C.SELL_ROE_MIN:
            reasons.append("R2-51_roe")
        if cum_profit is not None:
            if cum_profit <= 0 or (cash_conv is not None
                                   and cash_conv < C.SELL_CASH_CONVERSION_MIN):
                reasons.append("R2-51_cash")
        if fund.get("div_ttm") is not None and fund.get("div_ttm") <= 0:
            reasons.append("R2-51_no_dividend")
        last2 = fund.get("last_two_annual_profits") or []
        if len(last2) == 2 and all(v is not None and v < 0 for v in last2):
            reasons.append("R2-51_two_year_loss")
        debt = fund.get("debt_ratio")
        if debt is not None and debt > C.SELL_DEBT_RATIO_MAX:
            reasons.append("R2-51_debt")
    # R2-52 估值修复/排名跌出/门槛失效
    if pe is not None and pe > C.SELL_PE_MAX:
        reasons.append("R2-52_pe")
    if pb is not None and pb > C.SELL_PB_MAX:
        reasons.append("R2-52_pb")
    if div_yield is not None and div_yield < C.SELL_DIV_YIELD_MIN:
        reasons.append("R2-52_yield")
    if rank is None or rank > C.RETAIN_RANK_MAX or score is None or score < C.RETAIN_SCORE_MIN:
        reasons.append("R2-52_rank_score")
    if not eligible or not hard_pass:
        reasons.append("R2-52_threshold")
    # R2-54 满 12 个月复核：须满足全部资格+4 门槛+S>=60
    if held_months >= C.REVIEW_MONTHS:
        if (not eligible) or (not hard_pass) or score is None or score < C.REVIEW_SCORE_MIN:
            reasons.append("R2-54_review_12m")
    # R2-37 保留缓冲（兜底）
    if not (eligible and hard_pass and rank is not None
            and rank <= C.RETAIN_RANK_MAX and score is not None
            and score >= C.RETAIN_SCORE_MIN):
        reasons.append("R2-37_not_retained")
    reasons = list(dict.fromkeys(reasons))
    return {"sell": bool(reasons), "reasons": reasons}
