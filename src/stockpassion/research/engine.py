"""日线研究/回测引擎：信号只用 raw 收盘价，执行在下一交易日开盘。

时间线（每个交易日 d）：
1. 日初：清空"当日买入"计数（T+1 解锁前一日买入）；
2. 盘前：对持仓应用除权除息日 == d 的公司行为（只用 entitlement 口径）；
3. 开盘：执行前一交易日收盘产生的调仓信号；除权除息日涨跌停价以当日除权参考价
   （ex-rights 口径）为基准；新股上市前 5 个交易日无涨跌幅限制单列；
4. 收盘：用当日 raw 收盘价（停牌用最后已知收盘价）估值，记录每日净值；
5. 收盘后：若 d 是调仓信号日，用截至 d 的 raw 收盘价排名，生成下一交易日执行的目标。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_DOWN, ROUND_FLOOR, Decimal

from stockpassion.adjust import (
    aggregate_actions,
    compute_event_factors,
    ex_rights_reference_price,
    round_price,
)
from stockpassion.models import ADJUST_FORWARD, CorporateAction

from .config import BacktestConfig
from .data import MarketData
from .portfolio import (
    STAR_MIN_BUY,
    STAR_PREFIXES,
    CorporateActionEntry,
    DailySnapshot,
    Fill,
    OpenPosition,
    Portfolio,
    RejectedOrder,
)

_ONE = Decimal("1")
IPO_NO_LIMIT_DAYS = 5


@dataclass(frozen=True, slots=True)
class RebalanceRecord:
    signal_date: date
    exec_date: date
    targets: tuple[str, ...]
    returns: tuple[tuple[str, Decimal], ...]
    filter_state: bool | None = None


@dataclass(frozen=True, slots=True)
class NoLimitRecord:
    date: date
    code: str
    reason: str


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
    no_limit_days: tuple[NoLimitRecord, ...]
    input_digest: str


def build_qfq_factors(data: MarketData) -> dict[str, tuple[tuple[date, Decimal], ...]]:
    """预计算每只票的 ex-rights 除权因子（事件 ex_date, factor）。

    这些因子只依赖事件与 raw 前收，与基准日无关；信号日 t 只取 ex_date ≤ t 的因子，
    等价于每个信号日单独调用 compute_qfq(..., basis_date=t)，不引入未来事件。
    """
    factors_by_code: dict[str, tuple[tuple[date, Decimal], ...]] = {}
    for code in data.codes:
        actions = list(data.actions.get(code, ()))
        if not actions:
            factors_by_code[code] = ()
            continue
        code_bars = data.bars.get(code, {})
        if not code_bars:
            factors_by_code[code] = ()
            continue
        raw_bars = [code_bars[day] for day in sorted(code_bars)]
        events = compute_event_factors(
            raw_bars, actions, basis_date=raw_bars[-1].trade_date,
            direction=ADJUST_FORWARD, calendar=data.calendar)
        factors_by_code[code] = tuple((event.ex_date, event.factor) for event in events)
    return factors_by_code


def point_in_time_qfq_ratio(
    factors: tuple[tuple[date, Decimal], ...],
    lookback_day: date,
    signal_day: date,
    raw_t: Decimal,
    raw_l: Decimal,
) -> Decimal:
    """point-in-time qfq：只用 lookback_day < ex_date <= signal_day 的因子。"""
    factor = _ONE
    for ex_date, value in factors:
        if ex_date <= lookback_day:
            continue
        if ex_date > signal_day:
            break
        factor *= value
    return raw_t / (raw_l * factor)


def select_targets(
    data: MarketData,
    days: tuple[date, ...],
    signal_index: int,
    config: BacktestConfig,
    *,
    signal_mode: str = "raw",
    factors_by_code: dict[str, tuple[tuple[date, Decimal], ...]] | None = None,
    universe: set[str] | frozenset[str] | None = None,
) -> tuple[tuple[str, ...], tuple[tuple[str, Decimal], ...]]:
    """在信号日收盘后按 20 日涨跌幅选前 N（并列按代码升序）。

    signal_mode='raw'：用 raw 收盘价（现基线）；
    signal_mode='qfq_pit'：每个信号日 t 用 basis_date=t 的 point-in-time qfq
    （只含 ex_date ≤ t 的事件），执行仍用 raw；
    universe 非空时只在当日 point-in-time 成分（且属于回测域）内排名。
    """
    if signal_index < config.lookback_days:
        raise ValueError(f"信号日索引 {signal_index} 不足回看窗口 {config.lookback_days}")
    if signal_mode not in ("raw", "qfq_pit"):
        raise ValueError(f"未知信号模式: {signal_mode!r}")
    signal_day = days[signal_index]
    lookback_day = days[signal_index - config.lookback_days]
    scored: list[tuple[Decimal, str]] = []
    for code in data.codes:
        if universe is not None and code not in universe:
            continue
        code_bars = data.bars[code]
        bar_t = code_bars.get(signal_day)
        bar_l = code_bars.get(lookback_day)
        if bar_t is None or bar_l is None:
            continue
        close_t = Decimal(str(bar_t.close))
        close_l = Decimal(str(bar_l.close))
        if close_l <= 0:
            continue
        if signal_mode == "qfq_pit":
            factors = (factors_by_code or {}).get(code, ())
            qfq_l = close_l * _factor_product(factors, lookback_day, signal_day)
            ret = close_t / qfq_l - _ONE
        else:
            ret = close_t / close_l - _ONE
        scored.append((ret, code))
    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen = scored[: config.top_n]
    return (
        tuple(code for _, code in chosen),
        tuple((code, ret) for ret, code in chosen),
    )


def _factor_product(
    factors: tuple[tuple[date, Decimal], ...], lookback_day: date, signal_day: date
) -> Decimal:
    factor = _ONE
    for ex_date, value in factors:
        if ex_date <= lookback_day:
            continue
        if ex_date > signal_day:
            break
        factor *= value
    return factor


def _ex_date_reference(
    code: str,
    day: date,
    prev_close: Decimal | None,
    actions: list[CorporateAction],
) -> Decimal | None:
    """除权除息日参考价（只用 ex-rights 口径）；无前收或公式失败返回 None。"""
    if prev_close is None or not actions:
        return None
    try:
        events = aggregate_actions(actions)
        if len(events) != 1:
            return None
        event = events[0]
        ref = ex_rights_reference_price(
            prev_close,
            cash_dividend_per_share=event.cash_dividend_per_share,
            share_ratio=event.share_ratio,
            rights_price=event.rights_price,
            rights_ratio=event.rights_ratio,
        )
        return round_price(ref)
    except Exception:
        return None


def _execute_rebalance(
    portfolio: Portfolio,
    data: MarketData,
    day: date,
    targets: tuple[str, ...],
    config: BacktestConfig,
    actions_today: dict[str, list[CorporateAction]],
    no_limit_codes: set[str],
) -> None:
    target_set = set(targets)

    def limit_context(code: str) -> tuple[Decimal | None, bool]:
        exempt = code in no_limit_codes
        if exempt:
            return None, True
        prev_close = portfolio.last_price.get(code)
        reference = _ex_date_reference(
            code, day, prev_close, actions_today.get(code, []))
        return reference, False

    # 1) 卖出不在目标名单中的持仓（先卖，释放现金）；清仓可含零股一次性卖出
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
        if sellable <= 0:
            portfolio.reject(day, code, "sell", "t_plus_one", position.shares,
                             "可卖数量为 0（T+1 或当日买入）")
            continue
        prev_close = portfolio.last_price.get(code)
        reference, exempt = limit_context(code)
        portfolio.sell(
            code, sellable, day, bar, prev_close, reason="rebalance_sell",
            limit_reference=reference, limit_exempt=exempt)

    # 2) 用可用现金等额买入尚未持有的目标股票
    candidates = [code for code in targets if code not in portfolio.positions]
    if not candidates:
        return
    budget_each = (portfolio.cash / Decimal(len(candidates))).quantize(
        Decimal("0.01"), rounding="ROUND_DOWN")
    for code in candidates:
        bar = data.bars[code].get(day)
        if bar is None:
            portfolio.reject(day, code, "buy", "suspension", None,
                             "执行日无日线（停牌），无法买入")
            continue
        prev_close = portfolio.last_price.get(code)
        reference, exempt = limit_context(code)
        portfolio.buy_max(
            code, budget_each, day, bar, prev_close, reason="rebalance_buy",
            limit_reference=reference, limit_exempt=exempt)


def run_engine(
    data: MarketData,
    config: BacktestConfig,
    *,
    signal_mode: str = "raw",
    membership: dict[date, tuple[str, ...]] | None = None,
    market_filter: dict[date, bool] | None = None,
) -> BacktestResult:
    """按固定基线规则跑完整回测；signal_mode='qfq_pit' 仅改变信号口径。

    执行、成本、涨跌停、公司行为入账、估值始终使用 raw 与 entitlement，不读取 bars_qfq。
    membership 非空时，每个信号日只在该日 point-in-time 成分（且属于 data.codes）内选股。
    market_filter 非空时，仅当信号日状态为 True 才持有目标；否则目标为空（空仓现金）。
    """
    if signal_mode not in ("raw", "qfq_pit"):
        raise ValueError(f"未知信号模式: {signal_mode!r}")
    effective_membership = (
        membership if membership is not None
        else (data.membership_eligible or None)
    )
    days = data.calendar.trading_days(config.start, config.end)
    if len(days) < config.lookback_days + 2:
        raise ValueError(
            f"交易日数 {len(days)} 不足以形成信号（需 > {config.lookback_days + 1}）")

    actions_by_date: dict[date, dict[str, list[CorporateAction]]] = {}
    for code in data.codes:
        for action in data.actions.get(code, ()):
            actions_by_date.setdefault(action.ex_date, {}).setdefault(code, []).append(action)

    # 新股上市前 5 个交易日无涨跌幅限制（单列；不参与涨跌停判断）
    first_bar_date = {code: min(data.bars[code]) for code in data.codes if data.bars[code]}
    no_limit_lookup: dict[date, set[str]] = {}
    no_limit_records: list[NoLimitRecord] = []
    day_set = set(days)
    for code, first_day in first_bar_date.items():
        if first_day <= config.start:
            continue  # 区间开始前已上市，首根日线不是上市日
        listed_days = data.calendar.trading_days(first_day, days[-1])
        for day in listed_days[:IPO_NO_LIMIT_DAYS]:
            if day in day_set:
                no_limit_lookup.setdefault(day, set()).add(code)
                no_limit_records.append(NoLimitRecord(day, code, "ipo_first_5_days"))
    no_limit_records.sort(key=lambda item: (item.date, item.code))

    factors_by_code = build_qfq_factors(data) if signal_mode == "qfq_pit" else None
    portfolio = Portfolio(config, data.names, risk_status=data.risk_status)
    daily: list[DailySnapshot] = []
    rebalances: list[RebalanceRecord] = []
    signal_indices = set(
        range(config.lookback_days, len(days) - 1, config.rebalance_every))
    pending_targets: tuple[str, ...] | None = None

    for index, day in enumerate(days):
        portfolio.begin_day()
        actions_today = actions_by_date.get(day, {})

        # 盘前：除权除息日当天入账（entitlement 口径，只影响此前已持有的股数）
        for code in sorted(actions_today):
            portfolio.apply_actions(code, day, actions_today[code])

        # 开盘：执行前一交易日收盘生成的调仓目标
        if pending_targets is not None:
            _execute_rebalance(
                portfolio, data, day, pending_targets, config,
                actions_today, no_limit_lookup.get(day, set()))
            pending_targets = None

        # 收盘：更新最新价（停牌日不更新，估值沿用最后已知收盘价）
        for code in data.codes:
            bar = data.bars[code].get(day)
            if bar is not None:
                portfolio.update_price(code, bar.close)

        daily.append(portfolio.snapshot(day))

        # 收盘后：信号日生成下一交易日目标
        if index in signal_indices:
            universe = (
                set(effective_membership[day]) if effective_membership else None
            )
            filter_state = (
                market_filter.get(day, False) if market_filter is not None else None
            )
            if filter_state is False:
                targets, returns = (), ()
            else:
                targets, returns = select_targets(
                    data, days, index, config, signal_mode=signal_mode,
                    factors_by_code=factors_by_code, universe=universe)
            rebalances.append(RebalanceRecord(
                signal_date=day,
                exec_date=days[index + 1],
                targets=targets,
                returns=returns,
                filter_state=filter_state,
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
        no_limit_days=tuple(no_limit_records),
        input_digest=data.input_digest,
    )


def _target_shares(code: str, raw_qty: int, lot_size: int) -> int:
    """按板块规则把目标股数向下取整为可申报数量（与 Portfolio 约束一致）。"""
    if raw_qty <= 0:
        return 0
    if code[:3] in STAR_PREFIXES:
        return raw_qty if raw_qty >= STAR_MIN_BUY else 0
    return (raw_qty // lot_size) * lot_size


def _sellable_excess(code: str, excess: int, total_shares: int, lot_size: int) -> int:
    """可申报的减仓数量：整手/科创板规则；不足一手且非清仓则不减。"""
    if excess <= 0:
        return 0
    if excess >= total_shares:
        return total_shares
    if code[:3] in STAR_PREFIXES:
        return excess if excess >= STAR_MIN_BUY else 0
    return (excess // lot_size) * lot_size


def _execute_equal_weight_rebalance(
    portfolio: Portfolio,
    data: MarketData,
    day: date,
    targets: tuple[str, ...],
    config: BacktestConfig,
    actions_today: dict[str, list[CorporateAction]],
    no_limit_codes: set[str],
) -> None:
    """等权定期再平衡：先卖后买，按开盘价把每个成分调整到总权益/N。"""
    target_set = set(targets)
    if not targets:
        return

    def limit_context(code: str) -> tuple[Decimal | None, bool]:
        exempt = code in no_limit_codes
        if exempt:
            return None, True
        prev_close = portfolio.last_price.get(code)
        reference = _ex_date_reference(
            code, day, prev_close, actions_today.get(code, []))
        return reference, False

    # 1) 卖出已不在当日成分内的持仓（先卖，释放现金）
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
        if sellable <= 0:
            portfolio.reject(day, code, "sell", "t_plus_one", position.shares,
                             "可卖数量为 0（T+1 或当日买入）")
            continue
        prev_close = portfolio.last_price.get(code)
        reference, exempt = limit_context(code)
        portfolio.sell(
            code, sellable, day, bar, prev_close, reason="equal_weight_sell",
            limit_reference=reference, limit_exempt=exempt)

    # 2) 计算调仓时点总权益与每只目标金额（用开盘价；停牌用最后已知价）
    equity = portfolio.cash
    for code, position in portfolio.positions.items():
        bar = data.bars[code].get(day)
        if bar is not None:
            price = Decimal(str(bar.open))
        else:
            price = portfolio.last_price.get(code)
        if price is None:
            portfolio.reject(day, code, "sell", "no_prev_close", position.shares,
                             "调仓时缺少价格，无法估值")
            continue
        equity += Decimal(position.shares) * price
    target_value = (equity / Decimal(len(targets))).quantize(
        Decimal("0.01"), rounding=ROUND_DOWN)
    if target_value <= 0:
        return

    desired: dict[str, int] = {}
    for code in targets:
        bar = data.bars[code].get(day)
        if bar is None:
            continue
        price = Decimal(str(bar.open))
        if price <= 0:
            continue
        raw_qty = int((target_value / price).to_integral_value(rounding=ROUND_FLOOR))
        desired[code] = _target_shares(code, raw_qty, config.lot_size)

    # 3) 对超配的成分先减仓
    for code in sorted(list(portfolio.positions)):
        if code not in target_set:
            continue
        position = portfolio.positions[code]
        bar = data.bars[code].get(day)
        if bar is None:
            continue
        want = desired.get(code, 0)
        if position.shares <= want:
            continue
        qty = _sellable_excess(
            code, position.shares - want, position.shares, config.lot_size)
        if qty <= 0:
            continue
        prev_close = portfolio.last_price.get(code)
        reference, exempt = limit_context(code)
        portfolio.sell(
            code, qty, day, bar, prev_close, reason="equal_weight_trim",
            limit_reference=reference, limit_exempt=exempt)

    # 4) 用可用现金补足低配/新进成分
    for code in targets:
        bar = data.bars[code].get(day)
        if bar is None:
            continue
        want = desired.get(code, 0)
        current = portfolio.positions[code].shares if code in portfolio.positions else 0
        if current >= want:
            continue
        current_value = Decimal(current) * Decimal(str(bar.open))
        budget = target_value - current_value
        if budget <= 0:
            continue
        prev_close = portfolio.last_price.get(code)
        reference, exempt = limit_context(code)
        portfolio.buy_max(
            code, budget, day, bar, prev_close, reason="equal_weight_buy",
            limit_reference=reference, limit_exempt=exempt)


def run_equal_weight_rebalance(
    data: MarketData,
    config: BacktestConfig,
    *,
    membership: dict[date, tuple[str, ...]] | None = None,
) -> BacktestResult:
    """CSI300 等权基准：每个调仓信号日收盘取当日 point-in-time 成分，
    下一交易日开盘按总权益/N 再平衡（先卖后买，同一成本与 A 股约束）。

    首个信号日为窗口首日收盘（执行在次日开盘），此后每 rebalance_every 个交易日一次。
    """
    effective_membership = (
        membership if membership is not None
        else (data.membership_eligible or None)
    )
    if not effective_membership:
        raise ValueError("等权基准缺少 point-in-time 成分表")
    days = data.calendar.trading_days(config.start, config.end)
    if len(days) < 2:
        raise ValueError("交易日数不足")

    actions_by_date: dict[date, dict[str, list[CorporateAction]]] = {}
    for code in data.codes:
        for action in data.actions.get(code, ()):
            actions_by_date.setdefault(action.ex_date, {}).setdefault(code, []).append(action)

    first_bar_date = {code: min(data.bars[code]) for code in data.codes if data.bars[code]}
    no_limit_lookup: dict[date, set[str]] = {}
    no_limit_records: list[NoLimitRecord] = []
    day_set = set(days)
    for code, first_day in first_bar_date.items():
        if first_day <= config.start:
            continue
        for day in data.calendar.trading_days(first_day, days[-1])[:IPO_NO_LIMIT_DAYS]:
            if day in day_set:
                no_limit_lookup.setdefault(day, set()).add(code)
                no_limit_records.append(NoLimitRecord(day, code, "ipo_first_5_days"))
    no_limit_records.sort(key=lambda item: (item.date, item.code))

    portfolio = Portfolio(config, data.names, risk_status=data.risk_status)
    daily: list[DailySnapshot] = []
    rebalances: list[RebalanceRecord] = []
    signal_indices = set(range(0, len(days) - 1, config.rebalance_every))
    pending_targets: tuple[str, ...] | None = None

    for index, day in enumerate(days):
        portfolio.begin_day()
        actions_today = actions_by_date.get(day, {})
        for code in sorted(actions_today):
            portfolio.apply_actions(code, day, actions_today[code])
        if pending_targets is not None:
            _execute_equal_weight_rebalance(
                portfolio, data, day, pending_targets, config,
                actions_today, no_limit_lookup.get(day, set()))
            pending_targets = None
        for code in data.codes:
            bar = data.bars[code].get(day)
            if bar is not None:
                portfolio.update_price(code, bar.close)
        daily.append(portfolio.snapshot(day))
        if index in signal_indices:
            targets = tuple(sorted(effective_membership.get(day, ())))
            rebalances.append(RebalanceRecord(
                signal_date=day,
                exec_date=days[index + 1],
                targets=targets,
                returns=(),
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
        no_limit_days=tuple(no_limit_records),
        input_digest=data.input_digest,
    )
