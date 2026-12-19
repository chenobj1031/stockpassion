"""绩效指标与分年拆分（全部由逐笔成交与每日净值确定性计算）。

口径写死：
* 总收益 = 期末净值 / 初始资金 - 1；
* 年化 = (1 + 总收益) ^ (252 / 交易日数) - 1；
* 最大回撤 = 净值序列相对历史峰值的最大跌幅（报告为正值），并给峰/谷日期；
* 夏普 = 日收益均值 / 日收益样本标准差 × sqrt(252)，无风险利率按 0；
  日收益序列以初始资金为起点（首个交易日收益 = 首日净值 / 初始资金 - 1）；
* 胜率 = 已实现盈亏 > 0 的卖出笔数 / 卖出总笔数（卖出盈亏含归属现金分红，扣成本与费用）；
* 盈亏比 = 盈利卖出平均盈亏 / 亏损卖出平均盈亏绝对值；无亏损或盈利时为 None（查不到）；
* 换手 = 期间买卖成交金额合计 / 期间平均净值（非年化）；
* 成本占比 = (佣金 + 印花税 + 过户费 + 滑点) / 成交金额合计；另给 / 平均净值口径；
* 分年收益按自然年切分，年初净值 = 上年末净值（首年为初始资金）。
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from datetime import date
from decimal import Decimal

from .config import BacktestConfig
from .engine import BacktestResult

SAMPLE_NOTE = "样本不足，不可用于调参"


def _r(value: float | Decimal | None, digits: int = 6) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def _max_drawdown(
    series: list[tuple[date, Decimal]],
    start_value: Decimal,
    start_date: date | None = None,
) -> tuple[float, str | None, str | None]:
    """返回 (最大回撤正值, 峰值日, 谷值日)。"""
    peak = start_value
    peak_date: date | None = start_date
    worst = 0.0
    worst_peak_date: date | None = None
    worst_trough_date: date | None = None
    for day, nav in series:
        if nav > peak:
            peak = nav
            peak_date = day
        if peak > 0:
            dd = float(nav / peak - Decimal("1"))
            if dd < worst:
                worst = dd
                worst_peak_date = peak_date
                worst_trough_date = day
    return abs(worst), (
        worst_peak_date.isoformat() if worst_peak_date else None
    ), (
        worst_trough_date.isoformat() if worst_trough_date else None
    )


def _trade_stats(fills) -> dict:
    sells = [fill for fill in fills if fill.side == "sell" and fill.realized_pnl is not None]
    wins = [fill.realized_pnl for fill in sells if fill.realized_pnl > 0]
    losses = [fill.realized_pnl for fill in sells if fill.realized_pnl < 0]
    win_rate = (len(wins) / len(sells)) if sells else None
    profit_loss_ratio = None
    if wins and losses:
        avg_win = sum(wins) / Decimal(len(wins))
        avg_loss = abs(sum(losses) / Decimal(len(losses)))
        if avg_loss > 0:
            profit_loss_ratio = float(avg_win / avg_loss)
    return {
        "sell_count": len(sells),
        "win_count": len(wins),
        "loss_count": len(losses),
        "win_rate": win_rate,
        "profit_loss_ratio": profit_loss_ratio,
    }


def compute_metrics(result: BacktestResult, config: BacktestConfig) -> dict:
    daily = result.daily
    if not daily:
        raise ValueError("每日净值为空，无法计算指标")
    initial = config.initial_cash
    final_nav = daily[-1].nav
    total_return = float(final_nav / initial - Decimal("1"))
    n_days = len(daily)
    if final_nav > 0:
        annualized = (float(final_nav / initial) ** (config.annualization_days / n_days)) - 1.0
    else:
        annualized = None

    max_dd, dd_peak, dd_trough = _max_drawdown(
        [(row.date, row.nav) for row in daily], initial)

    navs = [float(initial)] + [float(row.nav) for row in daily]
    returns = [navs[i] / navs[i - 1] - 1.0 for i in range(1, len(navs)) if navs[i - 1] > 0]
    sharpe = None
    if len(returns) >= 2:
        std = statistics.stdev(returns)
        if std > 0:
            sharpe = (statistics.fmean(returns) / std) * math.sqrt(config.annualization_days)

    total_gross = sum((fill.gross_amount for fill in result.trades), Decimal("0"))
    total_fees = sum((fill.total_fees for fill in result.trades), Decimal("0"))
    total_slippage = sum((fill.slippage_cost for fill in result.trades), Decimal("0"))
    total_cost = total_fees + total_slippage
    avg_nav = sum((row.nav for row in daily), Decimal("0")) / Decimal(len(daily))
    turnover = float(total_gross / avg_nav) if avg_nav > 0 else 0.0
    cost_ratio_of_turnover = float(total_cost / total_gross) if total_gross > 0 else 0.0
    cost_ratio_of_avg_nav = float(total_cost / avg_nav) if avg_nav > 0 else 0.0

    trade_stats = _trade_stats(result.trades)
    return {
        "initial_cash": _r(initial, 2),
        "final_nav": _r(final_nav, 2),
        "avg_nav": _r(avg_nav, 2),
        "total_return": _r(total_return),
        "annualized_return": _r(annualized),
        "max_drawdown": _r(max_dd),
        "max_drawdown_peak_date": dd_peak,
        "max_drawdown_trough_date": dd_trough,
        "sharpe": _r(sharpe),
        "win_rate": _r(trade_stats["win_rate"]),
        "profit_loss_ratio": _r(trade_stats["profit_loss_ratio"]),
        "sell_count": trade_stats["sell_count"],
        "win_count": trade_stats["win_count"],
        "loss_count": trade_stats["loss_count"],
        "turnover": _r(turnover),
        "total_traded_gross": _r(total_gross, 2),
        "total_fees": _r(total_fees, 2),
        "total_slippage_cost": _r(total_slippage, 2),
        "total_cost": _r(total_cost, 2),
        "cost_ratio_of_turnover": _r(cost_ratio_of_turnover),
        "cost_ratio_of_avg_nav": _r(cost_ratio_of_avg_nav),
        "trading_days": n_days,
    }


def compute_yearly(
    result: BacktestResult,
    config: BacktestConfig,
    *,
    initial_nav: Decimal | None = None,
    initial_date: date | None = None,
) -> list[dict]:
    by_year: dict[int, list] = defaultdict(list)
    for row in result.daily:
        by_year[row.date.year].append(row)
    fills_by_year: dict[int, list] = defaultdict(list)
    for fill in result.trades:
        fills_by_year[fill.date.year].append(fill)

    years: list[dict] = []
    prev_nav = config.initial_cash if initial_nav is None else initial_nav
    prev_date: date | None = initial_date
    for year in sorted(by_year):
        rows = by_year[year]
        start_nav = prev_nav
        end_nav = rows[-1].nav
        ret = float(end_nav / start_nav - Decimal("1")) if start_nav > 0 else None
        max_dd, dd_peak, dd_trough = _max_drawdown(
            [(row.date, row.nav) for row in rows], start_nav, prev_date)
        fills = fills_by_year.get(year, [])
        gross = sum((fill.gross_amount for fill in fills), Decimal("0"))
        fees = sum((fill.total_fees for fill in fills), Decimal("0"))
        slippage = sum((fill.slippage_cost for fill in fills), Decimal("0"))
        cost = fees + slippage
        avg_nav = sum((row.nav for row in rows), Decimal("0")) / Decimal(len(rows))
        stats = _trade_stats(fills)
        n_fills = len(fills)
        note = (
            f"{SAMPLE_NOTE}（成交笔数 N={n_fills} < 30）" if n_fills < 30 else ""
        )
        years.append({
            "year": year,
            "start_nav": _r(start_nav, 2),
            "end_nav": _r(end_nav, 2),
            "return": _r(ret),
            "max_drawdown": _r(max_dd),
            "max_drawdown_peak_date": dd_peak,
            "max_drawdown_trough_date": dd_trough,
            "buy_count": sum(1 for fill in fills if fill.side == "buy"),
            "sell_count": stats["sell_count"],
            "win_rate": _r(stats["win_rate"]),
            "profit_loss_ratio": _r(stats["profit_loss_ratio"]),
            "trading_days": len(rows),
            "traded_gross": _r(gross, 2),
            "total_cost": _r(cost, 2),
            "turnover": _r(float(gross / avg_nav) if avg_nav > 0 else 0.0),
            "cost_ratio_of_turnover": _r(float(cost / gross) if gross > 0 else 0.0),
            "sample_note": note,
        })
        prev_nav = end_nav
        prev_date = rows[-1].date
    return years


def compute_sample_sizes(result: BacktestResult) -> dict:
    buys = [fill for fill in result.trades if fill.side == "buy"]
    sells = [fill for fill in result.trades if fill.side == "sell"]
    covered = sum(1 for status in result.coverage.values() if status == "covered")
    no_event = sum(1 for status in result.coverage.values() if status == "no_event")
    yearly = []
    for year in sorted({row.date.year for row in result.daily}):
        fills = [fill for fill in result.trades if fill.date.year == year]
        yearly.append({
            "year": year,
            "fills": len(fills),
            "buy_fills": sum(1 for fill in fills if fill.side == "buy"),
            "sell_fills": sum(1 for fill in fills if fill.side == "sell"),
        })
    return {
        "universe_stocks": len(result.codes),
        "covered": covered,
        "no_event": no_event,
        "trading_days": len(result.trading_days),
        "daily_obs": len(result.daily),
        "rebalances": len(result.rebalances),
        "total_fills": len(result.trades),
        "buy_fills": len(buys),
        "sell_fills": len(sells),
        "win_samples": len(sells),
        "yearly": yearly,
    }


def compute_sample_warnings(sample_sizes: dict) -> list[str]:
    """任何样本量 N<30 一律标注"样本不足，不可用于调参"。"""
    warnings: list[str] = []
    if sample_sizes["universe_stocks"] < 30:
        warnings.append(
            f"股票池 N={sample_sizes['universe_stocks']} < 30：{SAMPLE_NOTE}")
    if sample_sizes["sell_fills"] < 30:
        warnings.append(
            f"卖出笔数 N={sample_sizes['sell_fills']} < 30：{SAMPLE_NOTE}（胜率/盈亏比不可用于调参）")
    if sample_sizes["total_fills"] < 30:
        warnings.append(
            f"总成交笔数 N={sample_sizes['total_fills']} < 30：{SAMPLE_NOTE}")
    for item in sample_sizes["yearly"]:
        if item["fills"] < 30:
            warnings.append(
                f"{item['year']} 年成交笔数 N={item['fills']} < 30：{SAMPLE_NOTE}")
    return warnings
