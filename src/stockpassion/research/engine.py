"""日线研究/回测引擎：信号只用 raw 收盘价，执行在下一交易日开盘。

时间线（每个交易日 d）：
1. 日初：清空"当日买入"计数（T+1 解锁前一日买入）；
2. 盘前：对持仓应用除权除息日 == d 的公司行为（现金分红进现金、送转调股数）；
3. 开盘：执行前一交易日收盘产生的调仓信号（先卖后买，受涨跌停/停牌/整手/现金约束）；
4. 收盘：用当日 raw 收盘价（停牌用最后已知收盘价）估值，记录每日净值；
5. 收盘后：若 d 是调仓信号日，用截至 d 的 raw 收盘价排名，生成下一交易日执行的目标名单。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_DOWN, Decimal

from stockpassion.models import CorporateAction

from .config import BacktestConfig
from .data import MarketData
from .portfolio import (
    CENT,
    CorporateActionEntry,
    DailySnapshot,
    Fill,
    OpenPosition,
    Portfolio,
    RejectedOrder,
)

_ONE = Decimal("1")


@dataclass(frozen=True, slots=True)
class RebalanceRecord:
    signal_date: date
    exec_date: date
    targets: tuple[str, ...]
    returns: tuple[tuple[str, Decimal], ...]  # 按目标顺序：20 日 raw 涨跌幅


@dataclass(frozen=True, slots=True)
class BacktestResult:
    config: BacktestConfig
    codes: tuple[str, ...]
    coverage: dict[str, str]
    trading_days: tuple[date, ...]
    trades: tuple[Fill, ...]
    daily: tuple[DailySnapshot, ...]
    corporate_actions: tuple[CorporateActionEntry, ...]
    rejected: tuple[RejectedOrder, ...]
    rebalances: tuple[RebalanceRecord, ...]
    open_positions: tuple[OpenPosition, ...]
    input_digest: str


def select_targets(
    data: MarketData,
    days: tuple[date, ...],
    signal_index: int,
    config: BacktestConfig,
) -> tuple[tuple[str, ...], tuple[tuple[str, Decimal], ...]]:
    """在信号日收盘后按 20 日 raw 涨跌幅选前 N（并列按代码升序）。

    只使用信号日及之前的 raw 收盘价；上市不足 lookback 个交易日（20 日前无日线）
    或信号日停牌（无日线）的股票不参与排名。
    """
    if signal_index < config.lookback_days:
        raise ValueError(f"信号日索引 {signal_index} 不足回看窗口 {config.lookback_days}")
    signal_day = days[signal_index]
    lookback_day = days[signal_index - config.lookback_days]
    scored: list[tuple[Decimal, str]] = []
    for code in data.codes:
        code_bars = data.bars[code]
        bar_t = code_bars.get(signal_day)
        bar_l = code_bars.get(lookback_day)
        if bar_t is None or bar_l is None:
            continue
        close_t = Decimal(str(bar_t.close))
        close_l = Decimal(str(bar_l.close))
        if close_l <= 0:
            continue
        ret = close_t / close_l - _ONE
        scored.append((ret, code))
    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen = scored[: config.top_n]
    return (
        tuple(code for _, code in chosen),
        tuple((code, ret) for ret, code in chosen),
    )


def _execute_rebalance(
    portfolio: Portfolio,
    data: MarketData,
    day: date,
    targets: tuple[str, ...],
    config: BacktestConfig,
    reported_odd_lot: set[str],
) -> None:
    target_set = set(targets)

    # 1) 卖出不在目标名单中的持仓（先卖，释放现金）
    for code in sorted(list(portfolio.positions)):
        if code in target_set:
            continue
        position = portfolio.positions[code]
        bar = data.bars[code].get(day)
        if bar is None:
            portfolio.reject(day, code, "sell", "suspension", position.shares,
                             "执行日无日线（停牌/退市），无法卖出")
            continue
        sellable = position.shares - position.bought_today
        qty = (sellable // config.lot_size) * config.lot_size
        if qty <= 0:
            # 送转产生的零股不足 1 手，按整手规则无法卖出；每只票只记录一次
            if code not in reported_odd_lot:
                reported_odd_lot.add(code)
                portfolio.reject(day, code, "sell", "odd_lot_only", sellable,
                                 f"可卖 {sellable} 股不足 1 手（零股），按整手规则无法卖出，留至期末")
            continue
        prev_close = portfolio.last_price.get(code)
        portfolio.sell(code, qty, day, bar, prev_close, reason="rebalance_sell")

    # 2) 用可用现金等额买入尚未持有的目标股票
    candidates = [code for code in targets if code not in portfolio.positions]
    if not candidates:
        return
    budget_each = (portfolio.cash / Decimal(len(candidates))).quantize(
        CENT, rounding=ROUND_DOWN)
    for code in candidates:
        bar = data.bars[code].get(day)
        if bar is None:
            portfolio.reject(day, code, "buy", "suspension", None,
                             "执行日无日线（停牌），无法买入")
            continue
        prev_close = portfolio.last_price.get(code)
        portfolio.buy_max(code, budget_each, day, bar, prev_close, reason="rebalance_buy")


def run_engine(data: MarketData, config: BacktestConfig) -> BacktestResult:
    """按固定基线规则跑完整回测；不读取任何 qfq 数据。"""
    days = data.calendar.trading_days(config.start, config.end)
    if len(days) < config.lookback_days + 2:
        raise ValueError(
            f"交易日数 {len(days)} 不足以形成信号（需 > {config.lookback_days + 1}）")

    actions_by_date: dict[date, dict[str, list[CorporateAction]]] = {}
    for code in data.codes:
        for action in data.actions.get(code, ()):
            actions_by_date.setdefault(action.ex_date, {}).setdefault(code, []).append(action)

    portfolio = Portfolio(config, data.names)
    daily: list[DailySnapshot] = []
    rebalances: list[RebalanceRecord] = []
    signal_indices = set(
        range(config.lookback_days, len(days) - 1, config.rebalance_every))
    pending_targets: tuple[str, ...] | None = None
    reported_odd_lot: set[str] = set()

    for index, day in enumerate(days):
        portfolio.begin_day()

        # 盘前：除权除息日当天入账（只影响此前已持有的股数）
        for code in sorted(actions_by_date.get(day, {})):
            portfolio.apply_actions(code, day, actions_by_date[day][code])

        # 开盘：执行前一交易日收盘生成的调仓目标
        if pending_targets is not None:
            _execute_rebalance(
                portfolio, data, day, pending_targets, config, reported_odd_lot)
            pending_targets = None

        # 收盘：更新最新价（停牌日不更新，估值沿用最后已知收盘价）
        for code in data.codes:
            bar = data.bars[code].get(day)
            if bar is not None:
                portfolio.update_price(code, bar.close)

        daily.append(portfolio.snapshot(day))

        # 收盘后：信号日生成下一交易日目标
        if index in signal_indices:
            targets, returns = select_targets(data, days, index, config)
            rebalances.append(RebalanceRecord(
                signal_date=day,
                exec_date=days[index + 1],
                targets=targets,
                returns=returns,
            ))
            pending_targets = targets

    return BacktestResult(
        config=config,
        codes=data.codes,
        coverage=dict(data.coverage),
        trading_days=days,
        trades=tuple(portfolio.fills),
        daily=tuple(daily),
        corporate_actions=tuple(portfolio.action_entries),
        rejected=tuple(portfolio.rejected),
        rebalances=tuple(rebalances),
        open_positions=tuple(portfolio.open_positions()),
        input_digest=data.input_digest,
    )
