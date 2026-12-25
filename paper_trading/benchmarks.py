"""两条腿的基准对照与失败判据（v2: R2-60/60A/61~64；A: 5 年滚动跑输 H00300）。

红线：阈值全部引用冻结规则参数（stockpassion.value_v2.config / paper_trading.config），
不改阈值、不放宽口径；样本不足一律写“样本不足，不能判”，不估算、不回填。
"""

from __future__ import annotations

from datetime import date, timedelta
from statistics import mean, pstdev
from typing import Any, Mapping, Sequence

from stockpassion import judgment_gate as JG
from stockpassion.value_v2 import config as C2

from . import config as C
from .common import add_months, parse_day


def _years(start: str, end: str) -> float:
    a, b = parse_day(start), parse_day(end)
    if a is None or b is None or b <= a:
        return 0.0
    return (b - a).days / 365.25


def _annualized(total_return: float, years: float) -> float | None:
    if years <= 0:
        return None
    base = 1.0 + total_return
    if base <= 0:
        return -1.0
    return base ** (1.0 / years) - 1.0


def _benchmark_stats(series: Mapping[str, float], start: str, end: str,
                     years: float) -> dict[str, Any]:
    vals = [(d, series[d]) for d in sorted(series) if start <= d <= end]
    if len(vals) < 2:
        return {"total_return": None, "annual_return": None, "max_drawdown": None,
                "start_date": None, "end_date": None, "n": len(vals)}
    b0, b1 = vals[0][1], vals[-1][1]
    tr = b1 / b0 - 1.0
    peak = b0
    dd = 0.0
    for _, v in vals:
        if v > peak:
            peak = v
        dd = max(dd, 1.0 - v / peak if peak > 0 else 0.0)
    return {
        "total_return": tr, "annual_return": _annualized(tr, years),
        "max_drawdown": dd, "start_date": vals[0][0], "end_date": vals[-1][0],
        "n": len(vals), "start_value": b0, "end_value": b1,
    }


def compute_metrics(
    daily: Sequence[Mapping[str, Any]],
    initial_cash: float,
    *,
    equity_key: str = "equity",
    benchmark_h00300: Mapping[str, float] | None = None,
    benchmark_h00922: Mapping[str, float] | None = None,
    pnl_ledger: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    if not daily:
        return {
            "trading_days": 0, "start_date": None, "end_date": None, "years": 0.0,
            "initial_cash": float(initial_cash), "end_equity": float(initial_cash),
            "total_return": 0.0, "annual_return": None, "max_drawdown": 0.0,
            "sharpe": None, "avg_stock_position": None,
            "benchmark_h00300": {"total_return": None, "annual_return": None, "max_drawdown": None},
            "benchmark_h00922": {"total_return": None, "annual_return": None, "max_drawdown": None},
            "top3_contribution": None, "single_contribution": None,
        }
    start = str(daily[0]["date"])
    end = str(daily[-1]["date"])
    years = _years(start, end)
    end_equity = float(daily[-1][equity_key])
    total_return = end_equity / initial_cash - 1.0 if initial_cash > 0 else 0.0
    annual = _annualized(total_return, years)
    peak = float(initial_cash)
    max_dd = 0.0
    for row in daily:
        eq = float(row[equity_key])
        if eq > peak:
            peak = eq
        dd = 1.0 - eq / peak if peak > 0 else 0.0
        max_dd = max(max_dd, dd)
    pos_vals = []
    for row in daily:
        eq = float(row[equity_key])
        if eq <= 0:
            continue
        if "stock_value" in row:
            pos_vals.append(float(row["stock_value"]) / eq)
        elif "a_leg" in row:
            pos_vals.append(float(row["a_leg"]) / eq)
    avg_pos = mean(pos_vals) if pos_vals else None
    daily_returns = [float(row.get("daily_return", 0.0)) for row in daily[1:]]
    sharpe = None
    if len(daily_returns) > 1:
        sd = pstdev(daily_returns)
        if sd > 0:
            sharpe = mean(daily_returns) / sd * (252 ** 0.5)

    b300 = _benchmark_stats(benchmark_h00300 or {}, start, end, years)
    b922 = _benchmark_stats(benchmark_h00922 or {}, start, end, years)

    top3 = single = None
    total_pnl = None
    if pnl_ledger is not None:
        total_pnl = float(sum(pnl_ledger.values()))
        if total_pnl > 0:
            ranked = sorted(pnl_ledger.items(), key=lambda kv: kv[1], reverse=True)
            top3 = sum(max(0.0, v) for _, v in ranked[:3]) / total_pnl
            single = max(0.0, ranked[0][1]) / total_pnl if ranked else 0.0
    return {
        "trading_days": len(daily), "start_date": start, "end_date": end,
        "years": years, "initial_cash": float(initial_cash), "end_equity": end_equity,
        "total_return": total_return, "annual_return": annual,
        "max_drawdown": max_dd, "sharpe": sharpe,
        "avg_stock_position": avg_pos,
        "benchmark_h00300": b300, "benchmark_h00922": b922,
        "total_pnl": total_pnl,
        "top3_contribution": top3, "single_contribution": single,
    }


def rolling_3y_segments(
    daily: Sequence[Mapping[str, Any]],
    benchmark_h00300: Mapping[str, float],
    *,
    equity_key: str = "equity",
) -> list[dict[str, Any]]:
    """完整 3 年滚动段：每年首个交易日起，至 36 个自然月前最后交易日。"""
    dates = [str(r["date"]) for r in daily]
    if not dates:
        return []
    by_date = {str(r["date"]): r for r in daily}
    yearly_first: dict[int, str] = {}
    for d in dates:
        yearly_first.setdefault(int(d[:4]), d)
    out: list[dict[str, Any]] = []
    for year in sorted(yearly_first):
        start = yearly_first[year]
        sd = parse_day(start)
        if sd is None:
            continue
        end_limit = date(year + 3, sd.month, sd.day)
        candidates = [d for d in dates if d < end_limit.isoformat()]
        if not candidates:
            continue
        end = candidates[-1]
        ed = parse_day(end)
        if ed is None or ed < end_limit - timedelta(days=10):
            continue  # 未凑满 3 年的段不算
        w_years = _years(start, end)
        if w_years <= 0:
            continue
        e0 = float(by_date[start][equity_key])
        e1 = float(by_date[end][equity_key])
        p_tr = e1 / e0 - 1.0 if e0 > 0 else 0.0
        bvals = [(d, benchmark_h00300[d]) for d in benchmark_h00300
                 if start <= d <= end and benchmark_h00300[d] is not None]
        bvals.sort()
        b_tr = b_ann = None
        if len(bvals) >= 2 and bvals[0][1] > 0:
            b_tr = bvals[-1][1] / bvals[0][1] - 1.0
            b_ann = _annualized(b_tr, w_years)
        p_ann = _annualized(p_tr, w_years)
        out.append({
            "start": start, "end": end, "n_days": sum(1 for d in dates if start <= d <= end),
            "portfolio_total_return": p_tr, "portfolio_annual_return": p_ann,
            "h00300_total_return": b_tr, "h00300_annual_return": b_ann,
            "excess_annual_pp": (p_ann - b_ann) * 100.0
            if p_ann is not None and b_ann is not None else None,
        })
    return out


def _item(rule_id: str, name: str, threshold: str, actual: Any,
          failed: bool | None, status: str, note: str | None = None) -> dict[str, Any]:
    return {
        "rule_id": rule_id, "name": name, "threshold": threshold, "actual": actual,
        "failed": failed, "status": status, "note": note,
    }


def evaluate_v2_failure_criteria(
    daily: Sequence[Mapping[str, Any]],
    initial_cash: float,
    benchmark_h00300: Mapping[str, float],
    benchmark_h00922: Mapping[str, float],
    pnl_ledger: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """按规则卡第 6 节 R2-60/60A/61/62/63/64 逐条给出状态。

    状态：fail（命中失败判据）/ pass（满足且样本足够）/ observing（样本不足，不能判）/
    not_applicable（集中度不适用）/ insufficient_data（无数据）。
    """
    metrics = compute_metrics(
        daily, initial_cash, benchmark_h00300=benchmark_h00300,
        benchmark_h00922=benchmark_h00922, pnl_ledger=pnl_ledger,
    )
    years = metrics["years"]
    n_days = metrics["trading_days"]
    enough = n_days > 0 and years >= C.V2_MIN_FULL_EVAL_YEARS
    short_note = (f"前向跟踪仅 {years:.2f} 年 / {n_days} 个交易日，"
                  f"不足 {C.V2_MIN_FULL_EVAL_YEARS:.0f} 年，样本不足，不能判") if n_days > 0 and not enough else None

    # R2-60：3 年滚动年化超额
    segments = rolling_3y_segments(daily, benchmark_h00300)
    excesses = [s["excess_annual_pp"] for s in segments]
    if len(segments) < 3:
        r2_60 = _item(
            "R2-60", "3 年滚动年化超额（vs H00300）", "3 段全部 >= +3.00pp",
            excesses, None, "insufficient_data",
            f"完整 3 年滚动段 N={len(segments)} < 3，样本不足，不能判",
        )
    else:
        bad = [x for x in excesses if x is None or x < C2.ROLLING_EXCESS_MIN * 100.0]
        failed = bool(bad)
        r2_60 = _item(
            "R2-60", "3 年滚动年化超额（vs H00300）", "3 段全部 >= +3.00pp",
            excesses, failed, "fail" if failed else "pass",
            f"N={len(segments)}（样本重叠，不用于调参）",
        )

    def full_item(rule_id: str, name: str, threshold: str, actual: Any,
                  fail_fn, *, not_applicable_note: str | None = None) -> dict[str, Any]:
        if n_days == 0:
            return _item(rule_id, name, threshold, None, None, "insufficient_data",
                         "前向跟踪尚无交易日，样本不足，不能判")
        if not_applicable_note:
            return _item(rule_id, name, threshold, actual, None, "not_applicable",
                         not_applicable_note)
        if not enough:
            return _item(rule_id, name, threshold, actual, None, "observing", short_note)
        failed = bool(fail_fn(actual))
        return _item(rule_id, name, threshold, actual, failed,
                     "fail" if failed else "pass")

    r2_60a = full_item(
        "R2-60A", "全区间绝对年化收益", ">= 0.00%", metrics["annual_return"],
        lambda v: v is None or v < C2.ABSOLUTE_ANNUAL_MIN,
    )
    r2_61 = full_item(
        "R2-61", "全区间日频最大回撤", "<= 35.00%", metrics["max_drawdown"],
        lambda v: v is None or v > C2.MAX_DRAWDOWN_MAX,
    )
    r2_62 = full_item(
        "R2-62", "全区间日均股票仓位", ">= 80.00%", metrics["avg_stock_position"],
        lambda v: v is None or v < C2.AVG_POSITION_MIN,
    )
    top3, single = metrics["top3_contribution"], metrics["single_contribution"]
    r2_63_na = None
    if n_days > 0 and (metrics["total_pnl"] is not None and metrics["total_pnl"] <= 0):
        r2_63_na = "总收益<=0，集中度贡献占比不适用"
    r2_63 = full_item(
        "R2-63", "收益集中度（前三只/单只）", "前三只 <= 70% 且单只 <= 50%",
        {"top3": top3, "single": single},
        lambda v: v["top3"] is None or v["single"] is None
        or v["top3"] > C2.TOP3_CONTRIBUTION_MAX
        or v["single"] > C2.SINGLE_CONTRIBUTION_MAX,
        not_applicable_note=r2_63_na,
    )
    h922_ann = (metrics["benchmark_h00922"] or {}).get("annual_return")
    r2_64 = full_item(
        "R2-64", "跑赢 H00922 中证红利全收益（硬失败）",
        "全区间年化 > H00922 同期年化",
        {"portfolio_annual": metrics["annual_return"], "h00922_annual": h922_ann},
        lambda v: v["portfolio_annual"] is None or v["h00922_annual"] is None
        or v["portfolio_annual"] <= v["h00922_annual"],
    )
    if n_days > 0 and h922_ann is None:
        r2_64 = _item("R2-64", "跑赢 H00922 中证红利全收益（硬失败）",
                      "全区间年化 > H00922 同期年化",
                      {"portfolio_annual": metrics["annual_return"], "h00922_annual": None},
                      None, "insufficient_data", "H00922 同期数据查不到，不能判")

    items = [r2_60, r2_60a, r2_61, r2_62, r2_63, r2_64]
    failed_rules = [it["rule_id"] for it in items if it["failed"] is True]
    if failed_rules:
        overall = "fail"
    elif all(it["status"] in ("pass", "not_applicable") for it in items):
        overall = "pass"
    else:
        overall = "insufficient_data"
    sample_gate = JG.check_sample_size(
        len(segments), scope="v2_failure_criteria_3y_segments")
    return {
        "overall": overall,
        "overall_label": {
            "fail": "命中失败判据（未通过验收）",
            "pass": "全部硬判据通过",
            "insufficient_data": "样本不足/观测中，不能判",
        }[overall],
        "items": items,
        "failed_rules": failed_rules,
        "rolling_segments": segments,
        "metrics": metrics,
        "sample_n": len(segments),
        "sample_gate": sample_gate.to_dict(),
        "stop_rule": ("R2-65：未通过验收，不上线、不调参、不换样本，原样存档"
                      if overall == "fail" else None),
        "note": "前向跟踪只对号入座；样本重叠，N<30 不用于调参。",
    }


def evaluate_a_failure_criteria(
    daily: Sequence[Mapping[str, Any]],
    h00300_series: Mapping[str, float],
) -> dict[str, Any]:
    """A 唯一失败判据：5 年滚动年化 < H00300 同期 5 年滚动年化 -> 失败；只判失败不判成功。

    月末收盘观察；60 个月窗口差；数据不足写“样本不足，不能判”。
    """
    if not daily:
        sample_gate = JG.check_sample_size(0, scope="a_failure_criteria_windows")
        return {
            "overall": "insufficient_data",
            "overall_label": "样本不足，不能判（无交易日）",
            "n_windows": 0, "fail_count": 0, "windows": [],
            "sample_gate": sample_gate.to_dict(),
            "note": "只判失败不判成功；无月末观察窗口。",
        }
    month_last: dict[str, Mapping[str, Any]] = {}
    for row in daily:
        month_last[str(row["date"])[:7]] = row
    obs = [month_last[m] for m in sorted(month_last)]
    windows: list[dict[str, Any]] = []
    missing_bench = 0
    for i in range(C.A_FAIL_ROLLING_MONTHS, len(obs)):
        base, end = obs[i - C.A_FAIL_ROLLING_MONTHS], obs[i]
        b_date, e_date = str(base["date"]), str(end["date"])
        b0 = h00300_series.get(b_date)
        b1 = h00300_series.get(e_date)
        if b0 is None or b1 is None or float(base["a_budget"]) <= 0 or b0 <= 0:
            missing_bench += 1
            continue
        a_ann = (float(end["a_budget"]) / float(base["a_budget"])) ** (1.0 / C.A_FAIL_ROLLING_YEARS) - 1.0
        b_ann = (b1 / b0) ** (1.0 / C.A_FAIL_ROLLING_YEARS) - 1.0
        fail = a_ann < b_ann
        windows.append({
            "base_date": b_date, "end_date": e_date,
            "a_budget_ann_pct": round(a_ann * 100.0, 4),
            "h00300_ann_pct": round(b_ann * 100.0, 4),
            "diff_pp": round((a_ann - b_ann) * 100.0, 4),
            "verdict": "fail" if fail else "not_fail",
        })
    if not windows:
        sample_gate = JG.check_sample_size(0, scope="a_failure_criteria_windows")
        return {
            "overall": "insufficient_data",
            "overall_label": "样本不足，不能判",
            "n_windows": 0, "fail_count": 0, "windows": [],
            "missing_benchmark_days": missing_bench,
            "sample_gate": sample_gate.to_dict(),
            "note": "需月末收盘滚动 5 年（60 个月）窗口；当前窗口 N=0，只判失败不判成功。",
        }
    fail_count = sum(1 for w in windows if w["verdict"] == "fail")
    overall = "fail" if fail_count > 0 else "not_failed"
    sample_gate = JG.check_sample_size(
        len(windows), scope="a_failure_criteria_windows")
    return {
        "overall": overall,
        "overall_label": ("命中失败判据：5 年滚动年化跑输 H00300" if fail_count > 0
                          else "未触发失败判据（不判成功）"),
        "n_windows": len(windows), "fail_count": fail_count, "windows": windows,
        "missing_benchmark_days": missing_bench,
        "sample_gate": sample_gate.to_dict(),
        "note": f"月末窗口 N={len(windows)}（窗口重叠，<30 不可用于调参）；只判失败不判成功。",
    }
