"""CSI300 第一步结果拆解：分年、滚动 12 个月、市场阶段、毛利/成本、风险指标。

只对第一步已经产出的四行结果（沪深300价格指数、等权、raw 动量、qfq 动量）做统计拆解，
不改选股、调仓、成本、股票池，不做行业/市值中性化，不跑价投。
所有阶段定义只用当日及之前数据，窗口重叠明确标注“不能当独立样本”。
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from .engine import BacktestResult

ROW_ORDER = (
    "csi300_price_index",
    "equal_weight_pit",
    "momentum_raw",
    "momentum_qfq_pit",
)
ROW_NAMES = {
    "csi300_price_index": "沪深300价格指数",
    "equal_weight_pit": "410只等权基准",
    "momentum_raw": "raw 动量前5",
    "momentum_qfq_pit": "qfq 时点动量前5",
}
WINDOW_DAYS = 252
MA_DAYS = 200
RET_DAYS = 60
ANNUAL_DAYS = 252


def _round(value: float | None, digits: int = 6) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def _quantile(values: list[float], q: float) -> float | None:
    """线性插值分位数（与 numpy 默认 linear 口径一致）。"""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def _series_stats(values: list[float]) -> dict:
    if not values:
        return {
            "n": 0, "win_rate": None, "mean": None, "median": None,
            "p10": None, "p90": None, "worst": None, "best": None,
        }
    wins = sum(1 for v in values if v > 0)
    return {
        "n": len(values),
        "win_rate": _round(wins / len(values)),
        "mean": _round(statistics.fmean(values)),
        "median": _round(statistics.median(values)),
        "p10": _round(_quantile(values, 0.10)),
        "p90": _round(_quantile(values, 0.90)),
        "worst": _round(min(values)),
        "best": _round(max(values)),
    }


def _max_drawdown(navs: list[Decimal], start_nav: Decimal) -> float:
    peak = start_nav
    worst = Decimal("0")
    for nav in navs:
        if nav > peak:
            peak = nav
        if peak > 0:
            dd = nav / peak - Decimal("1")
            if dd < worst:
                worst = dd
    return abs(float(worst))


def daily_returns(result: BacktestResult) -> list[float]:
    """960 个日收益：首日以初始资金为起点，之后按前一日净值。"""
    initial = result.config.initial_cash
    navs = [initial] + [row.nav for row in result.daily]
    return [float(navs[i] / navs[i - 1] - Decimal("1")) for i in range(1, len(navs))]


def gross_nav_series(result: BacktestResult) -> list[Decimal]:
    """毛利净值 = 净净值 + 截至当日累计成本（成本加回，不再投资）。"""
    costs_by_date: dict[date, Decimal] = defaultdict(lambda: Decimal("0"))
    for fill in result.trades:
        costs_by_date[fill.date] += fill.total_cost
    cumulative = Decimal("0")
    series = []
    for row in result.daily:
        cumulative += costs_by_date.get(row.date, Decimal("0"))
        series.append(row.nav + cumulative)
    return series


def annual_breakdown(result: BacktestResult) -> list[dict]:
    """按自然年拆分：净收益、毛利、成本、最大回撤、夏普、换手、成交/卖出 N。"""
    initial = result.config.initial_cash
    gross_navs = gross_nav_series(result)
    by_year: dict[int, list[int]] = defaultdict(list)
    for idx, row in enumerate(result.daily):
        by_year[row.date.year].append(idx)
    fills_by_year: dict[int, list] = defaultdict(list)
    for fill in result.trades:
        fills_by_year[fill.date.year].append(fill)

    years: list[dict] = []
    prev_net = initial
    prev_gross = initial
    for year in sorted(by_year):
        idxs = by_year[year]
        rows = [result.daily[i] for i in idxs]
        net_end = rows[-1].nav
        gross_end = gross_navs[idxs[-1]]
        net_return = float(net_end / prev_net - Decimal("1"))
        gross_return = float(gross_end / prev_gross - Decimal("1"))
        net_profit = net_end - prev_net
        gross_profit = gross_end - prev_gross
        fills = fills_by_year.get(year, [])
        cost = sum((fill.total_cost for fill in fills), Decimal("0"))
        gross_traded = sum((fill.gross_amount for fill in fills), Decimal("0"))
        avg_nav = sum((row.nav for row in rows), Decimal("0")) / Decimal(len(rows))
        # 年内日收益：首日相对上年末净值（首年相对初始资金）
        returns = []
        prev = prev_net
        for row in rows:
            if prev > 0:
                returns.append(float(row.nav / prev - Decimal("1")))
            prev = row.nav
        sharpe = None
        if len(returns) >= 2:
            std = statistics.stdev(returns)
            if std > 0:
                sharpe = statistics.fmean(returns) / std * math.sqrt(ANNUAL_DAYS)
        years.append({
            "year": year,
            "start_nav": float(prev_net),
            "end_nav": float(net_end),
            "net_return": _round(net_return),
            "gross_return": _round(gross_return),
            "net_profit": float(net_profit),
            "gross_profit": float(gross_profit),
            "cost": float(cost),
            "gross_profit_minus_cost": float(gross_profit - cost),
            "gross_minus_net_profit": float(gross_profit - net_profit),
            "cost_ratio_initial": _round(float(cost / initial)),
            "cost_ratio_turnover": _round(
                float(cost / gross_traded) if gross_traded > 0 else 0.0),
            "turnover": _round(float(gross_traded / avg_nav) if avg_nav > 0 else 0.0),
            "max_drawdown": _round(_max_drawdown(
                [row.nav for row in rows], prev_net)),
            "sharpe": _round(sharpe),
            "fills": len(fills),
            "buy_fills": sum(1 for fill in fills if fill.side == "buy"),
            "sell_fills": sum(1 for fill in fills if fill.side == "sell"),
            "trading_days": len(rows),
        })
        prev_net = net_end
        prev_gross = gross_end
    return years


def rolling_stats(result: BacktestResult, window: int = WINDOW_DAYS) -> dict:
    """滚动窗口收益：nav[i+window]/nav[i]-1，起点 i=0..N-window-1。"""
    navs = [row.nav for row in result.daily]
    n = len(navs)
    if n <= window:
        return {"n_windows": 0, "window_days": window, "stats": _series_stats([])}
    values = [float(navs[i + window] / navs[i] - Decimal("1"))
              for i in range(0, n - window)]
    return {
        "n_windows": len(values),
        "window_days": window,
        "first_window": [result.daily[0].date.isoformat(),
                         result.daily[window].date.isoformat()],
        "last_window": [result.daily[n - window - 1].date.isoformat(),
                        result.daily[n - 1].date.isoformat()],
        "stats": _series_stats(values),
        "window_returns": values,
    }


def classify_ma200(closes: list[Decimal]) -> list[str]:
    """200 日均线：前 199 日未定义；当日收盘 > 200 日均线=up，否则 down。"""
    phases: list[str] = []
    for i, close in enumerate(closes):
        if i < MA_DAYS - 1:
            phases.append("undefined")
            continue
        ma = sum(closes[i - MA_DAYS + 1:i + 1], Decimal("0")) / Decimal(MA_DAYS)
        phases.append("up" if close > ma else "down")
    return phases


def classify_ret60(closes: list[Decimal]) -> list[str]:
    """60 日收益符号：前 60 日未定义；>0 up、<0 down、=0 flat（震荡）。"""
    phases: list[str] = []
    for i, close in enumerate(closes):
        if i < RET_DAYS:
            phases.append("undefined")
            continue
        base = closes[i - RET_DAYS]
        if base <= 0:
            phases.append("undefined")
            continue
        ret = close / base - Decimal("1")
        if ret > 0:
            phases.append("up")
        elif ret < 0:
            phases.append("down")
        else:
            phases.append("flat")
    return phases


def _phase_stats_for_row(returns: list[float], phases: list[str], label: str) -> dict:
    picked = [returns[i] for i, phase in enumerate(phases) if phase == label]
    if not picked:
        return {"n_days": 0, "return": None, "max_drawdown": None}
    curve = Decimal("1")
    peak = Decimal("1")
    worst = Decimal("0")
    for r in picked:
        curve *= (Decimal("1") + Decimal(str(r)))
        if curve > peak:
            peak = curve
        dd = curve / peak - Decimal("1")
        if dd < worst:
            worst = dd
    return {
        "n_days": len(picked),
        "return": _round(float(curve - Decimal("1"))),
        "max_drawdown": _round(abs(float(worst))),
    }


def phase_analysis(
    closes: list[Decimal],
    returns_by_row: dict[str, list[float]],
) -> dict:
    """两套机械阶段定义（均只用当日及之前数据）下四行表现。"""
    definitions = {
        "ma200": {
            "rule": "CSI300 收盘 > 200 日均线=up，否则 down；前 199 日 undefined",
            "phases": classify_ma200(closes),
        },
        "ret60": {
            "rule": "60 日收益 >0=up、<0=down、=0=flat；前 60 日 undefined",
            "phases": classify_ret60(closes),
        },
    }
    result = {}
    for def_name, info in definitions.items():
        phases = info["phases"]
        labels = []
        for label in ("up", "down", "flat", "undefined"):
            if label in phases:
                labels.append(label)
        per_label = {}
        for label in labels:
            per_row = {
                row_id: _phase_stats_for_row(returns, phases, label)
                for row_id, returns in returns_by_row.items()
            }
            idx_ret = per_row["csi300_price_index"]["return"]
            ew_ret = per_row["equal_weight_pit"]["return"]
            rows_out = {}
            for row_id, stat in per_row.items():
                rows_out[row_id] = {
                    **stat,
                    "excess_vs_index": _round(stat["return"] - idx_ret)
                    if stat["return"] is not None and idx_ret is not None else None,
                    "excess_vs_equal": _round(stat["return"] - ew_ret)
                    if stat["return"] is not None and ew_ret is not None else None,
                }
            per_label[label] = {
                "n_days": len([p for p in phases if p == label]),
                "rows": rows_out,
            }
        result[def_name] = {
            "rule": info["rule"],
            "phase_days": {label: len([p for p in phases if p == label]) for label in labels},
            "phases": per_label,
        }
    return result


def _mean(values: list[float]) -> float:
    return statistics.fmean(values) if values else 0.0


def beta_corr_capture(row_returns: list[float], bench_returns: list[float]) -> dict:
    """相对基准的 beta、相关系数、上行/下行捕获（日收益口径）。"""
    n = len(row_returns)
    if n != len(bench_returns) or n < 2:
        return {"beta": None, "correlation": None,
                "upside_capture": None, "downside_capture": None}
    mr = _mean(row_returns)
    mb = _mean(bench_returns)
    cov = sum((r - mr) * (b - mb) for r, b in zip(row_returns, bench_returns)) / (n - 1)
    var_r = sum((r - mr) ** 2 for r in row_returns) / (n - 1)
    var_b = sum((b - mb) ** 2 for b in bench_returns) / (n - 1)
    beta = cov / var_b if var_b > 0 else None
    corr = cov / math.sqrt(var_r * var_b) if var_r > 0 and var_b > 0 else None
    up_idx = [i for i, b in enumerate(bench_returns) if b > 0]
    down_idx = [i for i, b in enumerate(bench_returns) if b < 0]
    upside = None
    downside = None
    if up_idx:
        denom = _mean([bench_returns[i] for i in up_idx])
        if denom != 0:
            upside = _mean([row_returns[i] for i in up_idx]) / denom
    if down_idx:
        denom = _mean([bench_returns[i] for i in down_idx])
        if denom != 0:
            downside = _mean([row_returns[i] for i in down_idx]) / denom
    return {
        "beta": _round(beta),
        "correlation": _round(corr),
        "upside_capture": _round(upside),
        "downside_capture": _round(downside),
    }


def holding_stats(result: BacktestResult) -> dict:
    """持仓段（首次买入到清仓）的平均交易日数；未清仓段不计入均值。"""
    day_index = {row.date: i for i, row in enumerate(result.daily)}
    last_shares: dict[str, int] = {}
    entry_date: dict[str, date] = {}
    closed_days: list[int] = []
    for fill in result.trades:
        code = fill.code
        prev = last_shares.get(code, 0)
        if fill.side == "buy":
            if prev == 0:
                entry_date[code] = fill.date
            last_shares[code] = fill.shares_after
        else:
            last_shares[code] = fill.shares_after
            if fill.shares_after == 0 and prev > 0 and code in entry_date:
                closed_days.append(
                    day_index[fill.date] - day_index[entry_date[code]] + 1)
                del entry_date[code]
    open_episodes = sum(1 for code, shares in last_shares.items() if shares > 0)
    return {
        "closed_episodes": len(closed_days),
        "open_episodes": open_episodes,
        "avg_holding_days": _round(statistics.fmean(closed_days)) if closed_days else None,
        "median_holding_days": _round(statistics.median(closed_days)) if closed_days else None,
        "max_holding_days": max(closed_days) if closed_days else None,
    }


def total_gross_net_cost(result: BacktestResult) -> dict:
    initial = result.config.initial_cash
    final_nav = result.daily[-1].nav
    cost = sum((fill.total_cost for fill in result.trades), Decimal("0"))
    gross_traded = sum((fill.gross_amount for fill in result.trades), Decimal("0"))
    gross_nav = final_nav + cost
    net_profit = final_nav - initial
    gross_profit = gross_nav - initial
    return {
        "initial_cash": float(initial),
        "final_nav": float(final_nav),
        "gross_nav": float(gross_nav),
        "net_return": _round(float(final_nav / initial - Decimal("1"))),
        "gross_return": _round(float(gross_nav / initial - Decimal("1"))),
        "net_profit": float(net_profit),
        "gross_profit": float(gross_profit),
        "cost": float(cost),
        "gross_profit_minus_cost": float(gross_profit - cost),
        "gross_minus_net_profit": float(gross_profit - net_profit),
        "cost_ratio_initial": _round(float(cost / initial)),
        "cost_ratio_turnover": _round(
            float(cost / gross_traded) if gross_traded > 0 else 0.0),
        "turnover": _round(
            float(gross_traded / (sum((r.nav for r in result.daily), Decimal("0"))
                                  / Decimal(len(result.daily))))
            if result.daily else 0.0),
    }


def extended_metrics(result: BacktestResult, index_returns: list[float],
                     equal_returns: list[float]) -> dict:
    returns = daily_returns(result)
    vol = None
    if len(returns) >= 2:
        vol = statistics.stdev(returns) * math.sqrt(ANNUAL_DAYS)
    avg_cash = _mean([float(row.cash / row.nav) for row in result.daily if row.nav > 0])
    avg_holdings = _mean([float(row.holdings_count) for row in result.daily])
    weights = [row.max_position_weight for row in result.daily
               if row.max_position_weight is not None]
    max_weight = float(max(weights)) if weights else None
    return {
        "annualized_volatility": _round(vol),
        "beta_vs_index": beta_corr_capture(returns, index_returns),
        "beta_vs_equal": beta_corr_capture(returns, equal_returns),
        "average_cash_weight": _round(avg_cash),
        "average_holdings_count": _round(avg_holdings),
        "max_single_stock_weight": _round(max_weight),
        "holding": holding_stats(result),
    }


def build_breakdown(payload: dict) -> dict:
    """输入第一步 run_csi300_backtest 的 payload，输出完整拆解。"""
    results = {
        "csi300_price_index": payload["result_objects"]["index"],
        "equal_weight_pit": payload["result_objects"]["equal_weight"],
        "momentum_raw": payload["result_objects"]["momentum_raw"],
        "momentum_qfq_pit": payload["result_objects"]["momentum_qfq"],
    }
    days = [row.date for row in results["csi300_price_index"].daily]
    closes = [row.nav for row in results["csi300_price_index"].daily]
    returns_by_row = {row_id: daily_returns(result) for row_id, result in results.items()}

    yearly = {row_id: annual_breakdown(result) for row_id, result in results.items()}
    gross_net = {row_id: total_gross_net_cost(result) for row_id, result in results.items()}

    rolling = {}
    for row_id, result in results.items():
        base = rolling_stats(result)
        row_ret = base["window_returns"]
        idx_ret = rolling_stats(results["csi300_price_index"])["window_returns"]
        ew_ret = rolling_stats(results["equal_weight_pit"])["window_returns"]
        rolling[row_id] = {
            "n_windows": base["n_windows"],
            "window_days": base["window_days"],
            "first_window": base["first_window"],
            "last_window": base["last_window"],
            "absolute": base["stats"],
            "excess_vs_index": _series_stats(
                [a - b for a, b in zip(row_ret, idx_ret)]),
            "excess_vs_equal": _series_stats(
                [a - b for a, b in zip(row_ret, ew_ret)]),
        }
    window_count = rolling["csi300_price_index"]["n_windows"]

    phases = phase_analysis(closes, returns_by_row)
    extended = {
        row_id: extended_metrics(
            result, returns_by_row["csi300_price_index"],
            returns_by_row["equal_weight_pit"])
        for row_id, result in results.items()
    }
    return {
        "version": 1,
        "stage": "csi300_backtest_breakdown_v1",
        "window": [days[0].isoformat(), days[-1].isoformat()],
        "n_trading_days": len(days),
        "source_result_digest": payload["result_digest"],
        "source_input_digest": payload["input_digest"],
        "rows": list(ROW_ORDER),
        "row_names": ROW_NAMES,
        "annual": yearly,
        "rolling_12m": {
            "window_days": WINDOW_DAYS,
            "n_windows": window_count,
            "overlap_note": (
                f"相邻窗口重叠 {WINDOW_DAYS - 1} 个交易日，窗口高度重叠，不能当独立样本；"
                "仅作分布描述，不做显著性检验、不用于调参。"
            ),
            "rows": rolling,
        },
        "market_phases": phases,
        "gross_net_cost": gross_net,
        "extended_metrics": extended,
        "definitions": {
            "annual_return_chain": "分年净收益链式 (1+r2023)(1+r2024)(1+r2025)(1+r2026)-1 = 总收益",
            "rolling_window": "nav[i+252]/nav[i]-1，起点 i=0..N-252-1",
            "percentile": "线性插值（numpy linear 口径）",
            "ma200": "前 199 日 undefined；第 200 日起用含当日的 200 日均线",
            "ret60": "前 60 日 undefined；第 61 日起 close_t/close_{t-60}-1 的符号",
            "gross_net": "毛利净值=净净值+累计成本（成本加回、不再投资）；毛利-成本=净利",
            "beta": "cov(策略日收益,基准日收益)/var(基准日收益)，样本口径 n-1",
            "capture": "基准上涨日均策略收益 / 基准上涨日均基准收益；下跌同理",
            "holding_days": "首次买入到清仓的交易日数（含首尾）；未清仓段不计入均值",
        },
    }
