"""三张对照表：raw 动量 / point-in-time qfq 动量 / 基准（等权 B&H、沪深300、中证500）。

约束：
* 不调参、不扩股票池；三组共用同一 50 只、同一窗口、同一执行/成本/公司行为规则；
* qfq 动量只在信号计算处使用 point-in-time qfq（每个信号日 t 用 basis_date=t，
  只用 ex_date ≤ t 的事件），执行/估值仍用 raw；
* 基准第三表：同 50 只中首日已上市的等权买入持有（晚上市 3 只不纳入、不补买），
  以及沪深 300（000300.SH）、中证 500（000905.SH）买入持有；指数数据来自同花顺
  指数日线 1B0300 / 1B0905（不复权价格指数），不使用 ETF 代理。
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal, ROUND_DOWN
from pathlib import Path

from .config import BacktestConfig
from .data import MarketData
from .engine import (
    BacktestResult,
    build_qfq_factors,
    point_in_time_qfq_ratio,
    run_engine,
)
from .metrics import compute_metrics, compute_yearly
from .portfolio import DailySnapshot, Portfolio
from .report import build_report, canonical_json, sha256_text

INDEX_CODES = ("000300.SH", "000905.SH")
EQUAL_WEIGHT_INITIAL_CASH = Decimal("2000000.00")
RELATIVE_DECIMALS = 6


def _round(value: float | Decimal | None, digits: int = RELATIVE_DECIMALS) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def load_index_fixture(
    path: str | Path,
    calendar,
    start: date,
    end: date,
) -> tuple[dict[str, dict[date, Decimal]], str]:
    """读取指数 fixture，严格校验与交易日历逐日对齐（无缺失/无多余）。"""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    days = list(calendar.trading_days(start, end))
    day_set = set(days)
    closes: dict[str, dict[date, Decimal]] = {}
    canonical_indices: dict[str, list[list[str]]] = {}
    for code in INDEX_CODES:
        rows = payload["indices"].get(code)
        if not rows:
            raise ValueError(f"指数 fixture 缺少 {code}")
        by_date: dict[date, Decimal] = {}
        for row in rows:
            day = date.fromisoformat(row["date"])
            if day in by_date:
                raise ValueError(f"{code} 日期重复: {day}")
            close = Decimal(str(row["close"]))
            if close <= 0:
                raise ValueError(f"{code} {day} 收盘非正: {close}")
            by_date[day] = close
        missing = [day.isoformat() for day in days if day not in by_date]
        extra = sorted(day.isoformat() for day in by_date if day not in day_set)
        if missing or extra:
            raise ValueError(
                f"{code} 与交易日历不对齐: 缺失 {len(missing)} 天 {missing[:5]}，"
                f"多余 {len(extra)} 天 {extra[:5]}")
        closes[code] = by_date
        canonical_indices[code] = [[day.isoformat(), str(by_date[day])] for day in days]
    digest = sha256_text(canonical_json({
        "source": payload.get("source"),
        "urls": payload.get("urls"),
        "window": [days[0].isoformat(), days[-1].isoformat()],
        "indices": canonical_indices,
    }))
    return closes, digest


def _index_result(
    code: str,
    closes: dict[date, Decimal],
    calendar,
    config: BacktestConfig,
    input_digest: str,
) -> BacktestResult:
    days = tuple(calendar.trading_days(config.start, config.end))
    first_close = closes[days[0]]
    idx_config = replace(config, initial_cash=first_close)
    daily = tuple(
        DailySnapshot(day, Decimal("0"), closes[day], closes[day], 0)
        for day in days
    )
    return BacktestResult(
        config=idx_config,
        codes=(code,),
        coverage={code: "index"},
        trading_days=days,
        trades=(),
        daily=daily,
        corporate_actions=(),
        rejected=(),
        rebalances=(),
        open_positions=(),
        no_limit_days=(),
        input_digest=input_digest,
    )


def run_equal_weight_benchmark(
    data: MarketData,
    config: BacktestConfig,
    *,
    initial_cash: Decimal = EQUAL_WEIGHT_INITIAL_CASH,
) -> tuple[BacktestResult, tuple[str, ...], tuple[str, ...]]:
    """首日已上市的股票等权买入持有（不调仓、不补买晚上市股票），公司行为入账。"""
    days = tuple(data.calendar.trading_days(config.start, config.end))
    first_day = days[0]
    listed = tuple(code for code in data.codes if first_day in data.bars[code])
    excluded = tuple(code for code in data.codes if first_day not in data.bars[code])
    if not listed:
        raise ValueError("首日没有已上市股票，无法构建等权基准")
    bench_config = replace(config, initial_cash=initial_cash)
    portfolio = Portfolio(bench_config, data.names, risk_status=data.risk_status)
    actions_by_date: dict[date, dict[str, list]] = {}
    for code in listed:
        for action in data.actions.get(code, ()):
            actions_by_date.setdefault(action.ex_date, {}).setdefault(code, []).append(action)
    budget_each = (initial_cash / Decimal(len(listed))).quantize(
        Decimal("0.01"), rounding=ROUND_DOWN)

    daily: list[DailySnapshot] = []
    for index, day in enumerate(days):
        portfolio.begin_day()
        for code in sorted(actions_by_date.get(day, {})):
            portfolio.apply_actions(code, day, actions_by_date[day][code])
        if index == 0:
            for code in listed:
                bar = data.bars[code].get(day)
                if bar is None:
                    continue
                # 窗口首日没有区间内前收盘价，初始建仓不做涨跌停判断
                portfolio.buy_max(
                    code, budget_each, day, bar, prev_close=None,
                    reason="equal_weight_initial_buy", limit_exempt=True)
        for code in listed:
            bar = data.bars[code].get(day)
            if bar is not None:
                portfolio.update_price(code, bar.close)
        daily.append(portfolio.snapshot(day))

    result = BacktestResult(
        config=bench_config,
        codes=listed,
        coverage={code: data.coverage.get(code, "") for code in listed},
        trading_days=days,
        trades=tuple(portfolio.fills),
        daily=tuple(daily),
        corporate_actions=tuple(portfolio.action_entries),
        rejected=tuple(portfolio.rejected),
        rebalances=(),
        open_positions=tuple(portfolio.open_positions()),
        no_limit_days=(),
        input_digest=data.input_digest,
    )
    return result, listed, excluded


def relative_metrics(
    row_daily: tuple[DailySnapshot, ...] | list[tuple[date, Decimal]],
    row_metrics: dict,
    index_daily: tuple[DailySnapshot, ...] | list[tuple[date, Decimal]],
    index_metrics: dict,
) -> dict:
    """超额收益、相对回撤（相对净值最大回撤）、超额夏普。"""
    row_pairs = [
        (item.date, item.nav) if isinstance(item, DailySnapshot) else item
        for item in row_daily
    ]
    idx_pairs = [
        (item.date, item.nav) if isinstance(item, DailySnapshot) else item
        for item in index_daily
    ]
    if [d for d, _ in row_pairs] != [d for d, _ in idx_pairs]:
        raise ValueError("相对指标：日期未对齐")
    row_first = row_pairs[0][1]
    idx_first = idx_pairs[0][1]
    rel_nav = [
        (row_nav / row_first) / (idx_nav / idx_first)
        for (_, row_nav), (_, idx_nav) in zip(row_pairs, idx_pairs)
    ]
    peak = Decimal("1")
    worst = Decimal("0")
    for value in rel_nav:
        if value > peak:
            peak = value
        dd = value / peak - Decimal("1")
        if dd < worst:
            worst = dd
    row_total = row_metrics.get("total_return")
    idx_total = index_metrics.get("total_return")
    row_sharpe = row_metrics.get("sharpe")
    idx_sharpe = index_metrics.get("sharpe")
    row_dd = row_metrics.get("max_drawdown")
    idx_dd = index_metrics.get("max_drawdown")
    return {
        "excess_return": _round(row_total - idx_total)
        if row_total is not None and idx_total is not None else None,
        "relative_drawdown": _round(abs(worst)),
        "excess_sharpe": _round(row_sharpe - idx_sharpe)
        if row_sharpe is not None and idx_sharpe is not None else None,
        "max_drawdown_diff": _round(row_dd - idx_dd)
        if row_dd is not None and idx_dd is not None else None,
    }


def raw_vs_qfq_diagnostics(
    data: MarketData,
    config: BacktestConfig,
    raw_result: BacktestResult,
    qfq_result: BacktestResult,
    raw_metrics: dict,
    qfq_metrics: dict,
) -> dict:
    """对比 raw 与 qfq 的目标名单、换手、收益差异，并归因除权缺口。"""
    days = tuple(data.calendar.trading_days(config.start, config.end))
    day_index = {day: idx for idx, day in enumerate(days)}
    events_by_code = {
        code: tuple(sorted(a.ex_date for a in data.actions.get(code, ())))
        for code in data.codes
    }
    factors_by_code = build_qfq_factors(data)

    def signal_return(code: str, lookback_day: date, signal_day: date, qfq: bool):
        code_bars = data.bars.get(code, {})
        bar_t = code_bars.get(signal_day)
        bar_l = code_bars.get(lookback_day)
        if bar_t is None or bar_l is None:
            return None
        raw_t = Decimal(str(bar_t.close))
        raw_l = Decimal(str(bar_l.close))
        if not qfq:
            return raw_t / raw_l - Decimal("1")
        return point_in_time_qfq_ratio(
            factors_by_code.get(code, ()), lookback_day, signal_day,
            raw_t, raw_l) - Decimal("1")
    raw_by_date = {item.signal_date: item for item in raw_result.rebalances}
    qfq_by_date = {item.signal_date: item for item in qfq_result.rebalances}
    details = []
    same_set_count = 0
    changed_rebalance_count = 0
    total_changed_slots = 0
    total_changed_with_event = 0
    total_event_stocks_in_window = 0
    changed_rebalances_with_event = 0
    rebalances_with_event = 0
    overlap_sum = 0
    for signal_date in sorted(set(raw_by_date) | set(qfq_by_date)):
        raw_rec = raw_by_date[signal_date]
        qfq_rec = qfq_by_date[signal_date]
        idx = day_index[signal_date]
        lookback_day = days[idx - config.lookback_days]
        event_stocks = sorted(
            code for code, ex_dates in events_by_code.items()
            if any(lookback_day < ex_date <= signal_date for ex_date in ex_dates)
        )
        raw_targets = set(raw_rec.targets)
        qfq_targets = set(qfq_rec.targets)
        overlap = len(raw_targets & qfq_targets)
        changed = sorted(raw_targets ^ qfq_targets)
        changed_with_event = sorted(code for code in changed if code in event_stocks)
        same_set = raw_targets == qfq_targets
        overlap_sum += overlap
        total_event_stocks_in_window += len(event_stocks)
        if event_stocks:
            rebalances_with_event += 1
        if same_set:
            same_set_count += 1
        else:
            changed_rebalance_count += 1
            if event_stocks:
                changed_rebalances_with_event += 1
        total_changed_slots += len(changed)
        total_changed_with_event += len(changed_with_event)
        raw_returns = {code: str(ret) for code, ret in raw_rec.returns}
        qfq_returns = {code: str(ret) for code, ret in qfq_rec.returns}
        changed_detail = []
        for code in changed:
            raw_ret = signal_return(code, lookback_day, signal_date, qfq=False)
            qfq_ret = signal_return(code, lookback_day, signal_date, qfq=True)
            changed_detail.append({
                "code": code,
                "raw_return_20d": _round(raw_ret),
                "qfq_return_20d": _round(qfq_ret),
                "had_ex_rights_in_window": code in event_stocks,
                "event_dates_in_window": [
                    ex_date.isoformat() for ex_date in events_by_code.get(code, ())
                    if lookback_day < ex_date <= signal_date
                ],
            })
        details.append({
            "signal_date": signal_date.isoformat(),
            "exec_date": raw_rec.exec_date.isoformat(),
            "lookback_day": lookback_day.isoformat(),
            "raw_targets": list(raw_rec.targets),
            "qfq_targets": list(qfq_rec.targets),
            "overlap": overlap,
            "changed": changed,
            "changed_with_event": changed_with_event,
            "event_stocks_in_window": event_stocks,
            "raw_returns": raw_returns,
            "qfq_returns": qfq_returns,
            "changed_detail": changed_detail,
            "same_target_set": same_set,
        })
    n = len(details)
    return {
        "rebalances": n,
        "same_target_set_rebalances": same_set_count,
        "changed_rebalances": changed_rebalance_count,
        "avg_overlap": _round(overlap_sum / n) if n else None,
        "total_changed_slots": total_changed_slots,
        "total_changed_with_event": total_changed_with_event,
        "total_event_stocks_in_window": total_event_stocks_in_window,
        "rebalances_with_event_in_window": rebalances_with_event,
        "changed_rebalances_with_event_in_window": changed_rebalances_with_event,
        "turnover_raw": raw_metrics.get("turnover"),
        "turnover_qfq": qfq_metrics.get("turnover"),
        "turnover_diff": _round(
            (qfq_metrics.get("turnover") or 0) - (raw_metrics.get("turnover") or 0)),
        "traded_gross_raw": raw_metrics.get("total_traded_gross"),
        "traded_gross_qfq": qfq_metrics.get("total_traded_gross"),
        "total_return_raw": raw_metrics.get("total_return"),
        "total_return_qfq": qfq_metrics.get("total_return"),
        "total_return_diff": _round(
            (qfq_metrics.get("total_return") or 0) - (raw_metrics.get("total_return") or 0)),
        "final_nav_raw": raw_metrics.get("final_nav"),
        "final_nav_qfq": qfq_metrics.get("final_nav"),
        "fills_raw": len(raw_result.trades),
        "fills_qfq": len(qfq_result.trades),
        "details": details,
    }


def _row_payload(
    row_id: str,
    name: str,
    kind: str,
    report: dict,
    relative: dict,
) -> dict:
    return {
        "id": row_id,
        "name": name,
        "kind": kind,
        "result_digest": report["result_digest"],
        "metrics": report["metrics"],
        "yearly": report["yearly"],
        "sample_sizes": report.get("sample_sizes"),
        "sample_warnings": report.get("sample_warnings"),
        "relative": relative,
    }


def run_comparison(
    data: MarketData,
    config: BacktestConfig,
    index_closes: dict[str, dict[date, Decimal]],
    *,
    index_digest: str,
    equal_weight_initial_cash: Decimal = EQUAL_WEIGHT_INITIAL_CASH,
) -> dict:
    """跑三张对照表并返回可复现报告（含输入/结果指纹）。"""
    # 1) 现基线（raw 动量）；沿用原基线结果指纹
    raw_result = run_engine(data, config, signal_mode="raw")
    raw_report = build_report(raw_result, config)
    # 2) point-in-time qfq 动量（只改信号）
    qfq_result = run_engine(data, config, signal_mode="qfq_pit")
    qfq_report = build_report(
        qfq_result, config, extra={"signal_mode": "qfq_pit"})
    # 3a) 同 50 只首日已上市等权买入持有
    ew_result, listed, excluded = run_equal_weight_benchmark(
        data, config, initial_cash=equal_weight_initial_cash)
    ew_report = build_report(
        ew_result, ew_result.config,
        extra={
            "benchmark": "equal_weight_buy_and_hold",
            "listed_codes": list(listed),
            "excluded_late_codes": list(excluded),
            "equal_weight_initial_cash": str(equal_weight_initial_cash),
        })
    # 3b) 指数买入持有
    index_results: dict[str, BacktestResult] = {}
    index_reports: dict[str, dict] = {}
    index_daily: dict[str, list[tuple[date, Decimal]]] = {}
    for code in sorted(index_closes):
        closes = index_closes[code]
        idx_result = _index_result(code, closes, data.calendar, config, index_digest)
        index_results[code] = idx_result
        idx_metrics = compute_metrics(idx_result, idx_result.config)
        idx_yearly = compute_yearly(idx_result, idx_result.config)
        idx_digest = sha256_text(canonical_json({
            "benchmark": "index_buy_and_hold",
            "code": code,
            "window": [config.start.isoformat(), config.end.isoformat()],
            "metrics": idx_metrics,
            "yearly": idx_yearly,
            "daily": [[d.isoformat(), str(closes[d])]
                      for d in data.calendar.trading_days(config.start, config.end)],
        }))
        index_reports[code] = {
            "result_digest": idx_digest,
            "metrics": idx_metrics,
            "yearly": idx_yearly,
            "sample_sizes": {
                "universe_stocks": 0,
                "trading_days": idx_metrics["trading_days"],
                "daily_obs": len(idx_result.daily),
                "daily_returns": len(idx_result.daily),
                "fills": 0,
            },
            "sample_warnings": [],
        }
        index_daily[code] = [(day, closes[day])
                             for day in data.calendar.trading_days(config.start, config.end)]

    # 相对指标
    def rel_for(row_daily, row_metrics):
        return {
            code: relative_metrics(
                row_daily, row_metrics,
                index_daily[code], index_reports[code]["metrics"])
            for code in sorted(index_reports)
        }

    rows = {
        "raw_momentum": _row_payload(
            "raw_momentum", "现基线：raw 20 日动量前 5（50 只）", "strategy",
            raw_report, rel_for(raw_result.daily, raw_report["metrics"])),
        "qfq_momentum": _row_payload(
            "qfq_momentum", "对照：point-in-time qfq 20 日动量前 5（50 只）", "strategy",
            qfq_report, rel_for(qfq_result.daily, qfq_report["metrics"])),
        "equal_weight_50": _row_payload(
            "equal_weight_50", "基准：同 50 只首日已上市等权买入持有（47 只）", "benchmark",
            ew_report, rel_for(ew_result.daily, ew_report["metrics"])),
        "csi300": {
            "id": "csi300", "name": "基准：沪深 300（000300.SH）买入持有", "kind": "index",
            **index_reports.get("000300.SH", {}),
            "relative": rel_for(index_daily.get("000300.SH", []),
                                index_reports.get("000300.SH", {}).get("metrics", {})),
        },
        "csi500": {
            "id": "csi500", "name": "基准：中证 500（000905.SH）买入持有", "kind": "index",
            **index_reports.get("000905.SH", {}),
            "relative": rel_for(index_daily.get("000905.SH", []),
                                index_reports.get("000905.SH", {}).get("metrics", {})),
        },
    }
    diagnostics = raw_vs_qfq_diagnostics(
        data, config, raw_result, qfq_result,
        raw_report["metrics"], qfq_report["metrics"])
    input_digest = sha256_text(canonical_json({
        "data_input_digest": data.input_digest,
        "index_digest": index_digest,
        "config": config.to_dict(),
        "equal_weight_initial_cash": str(equal_weight_initial_cash),
        "equal_weight_listed_codes": list(listed),
        "equal_weight_excluded_late_codes": list(excluded),
    }))
    result_payload = {
        "version": 1,
        "window": [config.start.isoformat(), config.end.isoformat()],
        "config": config.to_dict(),
        "input_digest": input_digest,
        "data_input_digest": data.input_digest,
        "index_digest": index_digest,
        "rows": rows,
        "raw_vs_qfq": diagnostics,
        "universe": {
            "N": len(data.codes),
            "covered": sum(1 for v in data.coverage.values() if v == "covered"),
            "no_event": sum(1 for v in data.coverage.values() if v == "no_event"),
            "equal_weight_listed": list(listed),
            "equal_weight_excluded_late": list(excluded),
        },
    }
    result_digest = sha256_text(canonical_json(result_payload))
    return {
        **result_payload,
        "result_digest": result_digest,
        "raw_result": raw_result,
        "qfq_result": qfq_result,
        "equal_weight_result": ew_result,
        "index_results": index_results,
        "raw_report": raw_report,
        "qfq_report": qfq_report,
        "equal_weight_report": ew_report,
    }
