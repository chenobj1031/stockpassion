"""CSI300 趋势过滤单规则测试（只改一个规则：调仓日大盘过滤）。

规则（事前写死）：
* 每个调仓信号日，若沪深300收盘 > 当日 200 日均线（只用当日及之前数据），
  才持有与现基线相同的 raw 20 日动量前 5；否则空仓（现金）。
* 调仓频率仍 20 日、次日开盘、先卖后买；成本、约束、股票池、top N 全部不变。
* 200 日均线优先用 2022 年沪深300指数日线预热（预热数据不进入回测收益）；
  预热不足 200 日的前 199 天按未定义空仓。
* 同时跑 qfq 时点信号版本作对照，除信号口径外其余完全相同。

通过标准（事前写死，不达标就判不通过，不调参）：
1. 毛利 > 等权毛利（13.8622%）；
2. 最大回撤 < 47%（比 62% 至少低 15pp）；
3. 成本 < 初始资金 5%；
4. 夏普 ≥ 等权夏普（0.274329）。
"""

from __future__ import annotations

import hashlib
import json
from collections import deque
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

from stockpassion.calendar import TradingCalendar

from .breakdown import (
    annual_breakdown,
    daily_returns,
    extended_metrics,
    phase_analysis,
    total_gross_net_cost,
)
from .compare import relative_metrics
from .config import BacktestConfig
from .csi300 import run_csi300_backtest
from .data import MarketData
from .engine import run_engine
from .metrics import compute_metrics, compute_yearly
from .report import build_report, canonical_json, sha256_text

MA_DAYS = 200
PASS_MAX_DRAWDOWN = 0.47
PASS_MAX_COST_RATIO = 0.05


def load_prewarm_index(path: Path) -> dict[date, Decimal]:
    """读取 2022 年沪深300价格指数日线（只用于均线预热）。"""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = payload.get("indices", {}).get("000300.SH")
    if not rows:
        raise ValueError(f"预热 fixture 缺少 000300.SH: {path}")
    closes: dict[date, Decimal] = {}
    for row in rows:
        day = date.fromisoformat(row["date"])
        if day in closes:
            raise ValueError(f"预热指数日期重复: {day}")
        close = Decimal(str(row["close"]))
        if close <= 0:
            raise ValueError(f"预热指数收盘非正: {day} {close}")
        closes[day] = close
    if not closes:
        raise ValueError("预热指数为空")
    return closes


def ma_states(
    closes: dict[date, Decimal],
    prewarm: dict[date, Decimal] | None,
    days: list[date],
    ma_days: int = MA_DAYS,
) -> dict:
    """计算每个交易日的 200 日均线状态；只用当日及之前数据。

    返回 states: {day: bool}；未满 ma_days 定义为 False（空仓），
    并单列 undefined_days。预热日期严格早于回测首日才纳入。
    """
    first_day = days[0]
    prewarm_items = sorted(
        (d, c) for d, c in (prewarm or {}).items() if d < first_day
    )
    combined = prewarm_items + [(d, closes[d]) for d in days]
    combined.sort(key=lambda item: item[0])
    history: deque[Decimal] = deque(maxlen=ma_days)
    states: dict[date, bool] = {}
    defined: dict[date, bool] = {}
    ma_values: dict[date, Decimal | None] = {}
    undefined_days: list[date] = []
    idx = 0
    for day in days:
        while idx < len(combined) and combined[idx][0] <= day:
            history.append(combined[idx][1])
            idx += 1
        if len(history) < ma_days:
            states[day] = False
            defined[day] = False
            ma_values[day] = None
            undefined_days.append(day)
            continue
        ma = sum(history, Decimal("0")) / Decimal(ma_days)
        defined[day] = True
        ma_values[day] = ma
        states[day] = closes[day] > ma
    digest = sha256_text(canonical_json({
        "ma_days": ma_days,
        "prewarm_dates": [d.isoformat() for d, _ in prewarm_items],
        "states": [[d.isoformat(), states[d]] for d in days],
    }))
    return {
        "states": states,
        "defined": defined,
        "ma_values": ma_values,
        "undefined_days": undefined_days,
        "prewarm_days": len(prewarm_items),
        "prewarm_first": prewarm_items[0][0].isoformat() if prewarm_items else None,
        "prewarm_last": prewarm_items[-1][0].isoformat() if prewarm_items else None,
        "digest": digest,
    }


def evaluate_trend_filter(
    data: MarketData,
    config: BacktestConfig,
    prewarm_closes: dict[date, Decimal] | None,
) -> dict:
    """跑趋势过滤 raw/qfq + 四行对照，输出指标、分年、阶段、通过标准。"""
    base = run_csi300_backtest(data, config)
    results = base["result_objects"]
    reports = base["reports"]
    days = [row.date for row in results["index"].daily]
    closes = [row.nav for row in results["index"].daily]
    index_result = results["index"]
    index_metrics = base["rows"]["csi300_price_index"]["metrics"]
    equal_result = results["equal_weight"]

    filter_info = ma_states(data.index_closes, prewarm_closes, days, MA_DAYS)
    filtered_raw = run_engine(
        data, config, signal_mode="raw", membership=data.membership_eligible,
        market_filter=filter_info["states"])
    filtered_qfq = run_engine(
        data, config, signal_mode="qfq_pit", membership=data.membership_eligible,
        market_filter=filter_info["states"])
    raw_report = build_report(
        filtered_raw, config,
        extra={"signal_mode": "raw", "rule": "csi300_ma200_trend_filter"})
    qfq_report = build_report(
        filtered_qfq, config,
        extra={"signal_mode": "qfq_pit", "rule": "csi300_ma200_trend_filter"})

    all_results = {
        "csi300_price_index": index_result,
        "equal_weight_pit": equal_result,
        "momentum_raw": results["momentum_raw"],
        "momentum_qfq_pit": results["momentum_qfq"],
        "trend_raw": filtered_raw,
        "trend_qfq_pit": filtered_qfq,
    }
    row_names = {
        "csi300_price_index": "沪深300价格指数",
        "equal_weight_pit": "410只等权基准",
        "momentum_raw": "未过滤 raw 动量前5",
        "momentum_qfq_pit": "未过滤 qfq 动量前5",
        "trend_raw": "趋势过滤 raw 动量前5",
        "trend_qfq_pit": "趋势过滤 qfq 动量前5",
    }
    index_returns = daily_returns(index_result)
    equal_returns = daily_returns(equal_result)
    returns_by_row = {rid: daily_returns(res) for rid, res in all_results.items()}

    rows = {}
    for rid in ("csi300_price_index", "equal_weight_pit", "momentum_raw",
                "momentum_qfq_pit", "trend_raw", "trend_qfq_pit"):
        res = all_results[rid]
        if rid in base["rows"]:
            rep = {
                "metrics": base["rows"][rid]["metrics"],
                "result_digest": base["rows"][rid]["result_digest"],
                "yearly": base["rows"][rid]["yearly"],
                "rejected_counts": base["rows"][rid]["rejected_counts"],
                "sample_warnings": base["rows"][rid]["sample_warnings"],
            }
        elif rid == "trend_raw":
            rep = raw_report
        else:
            rep = qfq_report
        metrics = dict(rep["metrics"])
        metrics["daily_returns"] = metrics["trading_days"]
        buys = sum(1 for fill in res.trades if fill.side == "buy")
        sells = sum(1 for fill in res.trades if fill.side == "sell")
        off_rebalances = sum(
            1 for rec in res.rebalances if rec.filter_state is False)
        rows[rid] = {
            "id": rid,
            "name": row_names[rid],
            "result_digest": rep["result_digest"],
            "metrics": metrics,
            "relative_to_csi300": relative_metrics(
                res.daily, metrics, index_result.daily, index_metrics),
            "yearly": rep["yearly"],
            "gross_net_cost": total_gross_net_cost(res),
            "extended": extended_metrics(res, index_returns, equal_returns),
            "n": {
                "daily_returns": len(res.daily),
                "fills": len(res.trades),
                "buy_fills": buys,
                "sell_fills": sells,
                "rebalances": len(res.rebalances),
                "filter_off_rebalances": off_rebalances,
            },
            "rejected_counts": rep["rejected_counts"],
            "sample_warnings": rep["sample_warnings"],
        }

    annual = {rid: annual_breakdown(res) for rid, res in all_results.items()}
    phases = phase_analysis(closes, returns_by_row)

    equal_gross = rows["equal_weight_pit"]["gross_net_cost"]["gross_return"]
    equal_sharpe = rows["equal_weight_pit"]["metrics"]["sharpe"]
    criteria_def = {
        "gross_gt_equal_gross": f"毛利 > 等权毛利 {equal_gross:.6f}",
        "max_drawdown_lt_47pct": "最大回撤 < 47%",
        "cost_lt_5pct_initial": "成本 < 初始资金 5%",
        "sharpe_ge_equal_sharpe": f"夏普 >= 等权夏普 {equal_sharpe:.6f}",
    }

    def evaluate(rid: str) -> dict:
        g = rows[rid]["gross_net_cost"]
        m = rows[rid]["metrics"]
        checks = {
            "gross_gt_equal_gross": g["gross_return"] > equal_gross,
            "max_drawdown_lt_47pct": m["max_drawdown"] < PASS_MAX_DRAWDOWN,
            "cost_lt_5pct_initial": g["cost_ratio_initial"] < PASS_MAX_COST_RATIO,
            "sharpe_ge_equal_sharpe": m["sharpe"] >= equal_sharpe,
        }
        return {
            "checks": checks,
            "values": {
                "gross_return": g["gross_return"],
                "max_drawdown": m["max_drawdown"],
                "cost_ratio_initial": g["cost_ratio_initial"],
                "sharpe": m["sharpe"],
                "equal_gross_return": equal_gross,
                "equal_sharpe": equal_sharpe,
            },
            "passed": all(checks.values()),
            "failed": [key for key, ok in checks.items() if not ok],
        }

    pass_criteria = {
        "definitions": criteria_def,
        "thresholds": {
            "max_drawdown_lt": PASS_MAX_DRAWDOWN,
            "cost_ratio_initial_lt": PASS_MAX_COST_RATIO,
            "equal_gross_return": equal_gross,
            "equal_sharpe": equal_sharpe,
        },
        "raw": evaluate("trend_raw"),
        "qfq_pit": evaluate("trend_qfq_pit"),
        "primary": "raw",
        "passed": evaluate("trend_raw")["passed"],
    }

    signal_days = [rec.signal_date for rec in filtered_raw.rebalances]
    filter_stats = {
        "ma_days": MA_DAYS,
        "prewarm_used": filter_info["prewarm_days"] > 0,
        "prewarm_days": filter_info["prewarm_days"],
        "prewarm_first": filter_info["prewarm_first"],
        "prewarm_last": filter_info["prewarm_last"],
        "prewarm_note": "2022 年沪深300指数日线只用于计算 200 日均线，不进入回测收益",
        "undefined_days": len(filter_info["undefined_days"]),
        "undefined_days_note": "前 199 日（若预热不足）按未定义空仓；本次预热充足，undefined=0",
        "up_days": sum(1 for d in days if filter_info["states"][d]),
        "down_days": sum(1 for d in days if not filter_info["states"][d]),
        "signal_days_up": sum(1 for d in signal_days if filter_info["states"][d]),
        "signal_days_down": sum(1 for d in signal_days if not filter_info["states"][d]),
        "rebalance_off_days": sum(
            1 for rec in filtered_raw.rebalances if rec.filter_state is False),
        "filter_state_digest": filter_info["digest"],
    }

    return {
        "version": 1,
        "stage": "csi300_trend_filter_v1",
        "window": [days[0].isoformat(), days[-1].isoformat()],
        "n_trading_days": len(days),
        "config": config.to_dict(),
        "source_result_digest": base["result_digest"],
        "source_input_digest": base["input_digest"],
        "rows": rows,
        "row_order": list(rows),
        "annual": annual,
        "market_phases": phases,
        "pass_criteria": pass_criteria,
        "filter": filter_stats,
        "definitions": {
            "rule": "信号日沪深300收盘 > 当日200日均线才持有 raw 20日动量前5，否则空仓现金",
            "ma": "含当日 200 个收盘均值；只用当日及之前；2022 年预热不计入回测收益",
            "execution": "20日调仓、次日开盘、先卖后买；成本/约束/股票池/top5 与第一步相同",
            "gross": "毛利净值=净净值+累计成本（成本加回、不再投资）",
        },
    }


def evaluate_trend_filter_v2(
    data: MarketData,
    config: BacktestConfig,
    prewarm_closes: dict[date, Decimal] | None,
) -> dict:
    """趋势过滤 v2：只把调仓频率从 20 日改为 60 日，其余全部冻结。

    对照：20 日过滤版、未过滤 raw/qfq、410 只等权、沪深300。
    """
    base = run_csi300_backtest(data, config)
    results = base["result_objects"]
    days = [row.date for row in results["index"].daily]
    closes = [row.nav for row in results["index"].daily]
    index_result = results["index"]
    index_metrics = base["rows"]["csi300_price_index"]["metrics"]
    equal_result = results["equal_weight"]
    filter_info = ma_states(data.index_closes, prewarm_closes, days, MA_DAYS)

    # 20 日过滤版（v1 对照）
    filtered20_raw = run_engine(
        data, config, signal_mode="raw", membership=data.membership_eligible,
        market_filter=filter_info["states"])
    filtered20_qfq = run_engine(
        data, config, signal_mode="qfq_pit", membership=data.membership_eligible,
        market_filter=filter_info["states"])
    report20_raw = build_report(
        filtered20_raw, config,
        extra={"signal_mode": "raw", "rule": "csi300_ma200_trend_filter_20d"})
    report20_qfq = build_report(
        filtered20_qfq, config,
        extra={"signal_mode": "qfq_pit", "rule": "csi300_ma200_trend_filter_20d"})

    # 唯一改动：调仓频率 20 -> 60 日
    config60 = replace(config, rebalance_every=60)
    filtered60_raw = run_engine(
        data, config60, signal_mode="raw", membership=data.membership_eligible,
        market_filter=filter_info["states"])
    filtered60_qfq = run_engine(
        data, config60, signal_mode="qfq_pit", membership=data.membership_eligible,
        market_filter=filter_info["states"])
    report60_raw = build_report(
        filtered60_raw, config60,
        extra={"signal_mode": "raw", "rule": "csi300_ma200_trend_filter_60d"})
    report60_qfq = build_report(
        filtered60_qfq, config60,
        extra={"signal_mode": "qfq_pit", "rule": "csi300_ma200_trend_filter_60d"})

    all_results = {
        "csi300_price_index": index_result,
        "equal_weight_pit": equal_result,
        "momentum_raw": results["momentum_raw"],
        "momentum_qfq_pit": results["momentum_qfq"],
        "trend_raw": filtered20_raw,
        "trend_qfq_pit": filtered20_qfq,
        "trend60_raw": filtered60_raw,
        "trend60_qfq_pit": filtered60_qfq,
    }
    row_names = {
        "csi300_price_index": "沪深300价格指数",
        "equal_weight_pit": "410只等权基准",
        "momentum_raw": "未过滤 raw 动量前5（20日调仓）",
        "momentum_qfq_pit": "未过滤 qfq 动量前5（20日调仓）",
        "trend_raw": "20日过滤 raw 动量前5（对照）",
        "trend_qfq_pit": "20日过滤 qfq 动量前5（对照）",
        "trend60_raw": "60日过滤 raw 动量前5（本次测试）",
        "trend60_qfq_pit": "60日过滤 qfq 动量前5（本次测试）",
    }
    index_returns = daily_returns(index_result)
    equal_returns = daily_returns(equal_result)
    returns_by_row = {rid: daily_returns(res) for rid, res in all_results.items()}

    rows = {}
    for rid in all_results:
        res = all_results[rid]
        if rid in base["rows"]:
            rep = {
                "metrics": base["rows"][rid]["metrics"],
                "result_digest": base["rows"][rid]["result_digest"],
                "yearly": base["rows"][rid]["yearly"],
                "rejected_counts": base["rows"][rid]["rejected_counts"],
                "sample_warnings": base["rows"][rid]["sample_warnings"],
            }
        elif rid == "trend_raw":
            rep = report20_raw
        elif rid == "trend_qfq_pit":
            rep = report20_qfq
        elif rid == "trend60_raw":
            rep = report60_raw
        else:
            rep = report60_qfq
        metrics = dict(rep["metrics"])
        metrics["daily_returns"] = metrics["trading_days"]
        buys = sum(1 for fill in res.trades if fill.side == "buy")
        sells = sum(1 for fill in res.trades if fill.side == "sell")
        off_rebalances = sum(
            1 for rec in res.rebalances if rec.filter_state is False)
        rows[rid] = {
            "id": rid,
            "name": row_names[rid],
            "result_digest": rep["result_digest"],
            "metrics": metrics,
            "relative_to_csi300": relative_metrics(
                res.daily, metrics, index_result.daily, index_metrics),
            "yearly": rep["yearly"],
            "gross_net_cost": total_gross_net_cost(res),
            "extended": extended_metrics(res, index_returns, equal_returns),
            "n": {
                "daily_returns": len(res.daily),
                "fills": len(res.trades),
                "buy_fills": buys,
                "sell_fills": sells,
                "rebalances": len(res.rebalances),
                "filter_off_rebalances": off_rebalances,
            },
            "rejected_counts": rep["rejected_counts"],
            "sample_warnings": rep["sample_warnings"],
        }

    annual = {rid: annual_breakdown(res) for rid, res in all_results.items()}
    phases = phase_analysis(closes, returns_by_row)

    equal_gross = rows["equal_weight_pit"]["gross_net_cost"]["gross_return"]
    equal_sharpe = rows["equal_weight_pit"]["metrics"]["sharpe"]
    criteria_def = {
        "gross_gt_equal_gross": f"毛利 > 等权毛利 {equal_gross:.6f}",
        "max_drawdown_lt_47pct": "最大回撤 < 47%",
        "cost_lt_5pct_initial": "成本 < 初始资金 5%",
        "sharpe_ge_equal_sharpe": f"夏普 >= 等权夏普 {equal_sharpe:.6f}",
    }

    def evaluate(rid: str) -> dict:
        g = rows[rid]["gross_net_cost"]
        m = rows[rid]["metrics"]
        checks = {
            "gross_gt_equal_gross": g["gross_return"] > equal_gross,
            "max_drawdown_lt_47pct": m["max_drawdown"] < PASS_MAX_DRAWDOWN,
            "cost_lt_5pct_initial": g["cost_ratio_initial"] < PASS_MAX_COST_RATIO,
            "sharpe_ge_equal_sharpe": m["sharpe"] >= equal_sharpe,
        }
        return {
            "checks": checks,
            "values": {
                "gross_return": g["gross_return"],
                "max_drawdown": m["max_drawdown"],
                "cost_ratio_initial": g["cost_ratio_initial"],
                "sharpe": m["sharpe"],
                "equal_gross_return": equal_gross,
                "equal_sharpe": equal_sharpe,
            },
            "passed": all(checks.values()),
            "failed": [key for key, ok in checks.items() if not ok],
        }

    pass_criteria = {
        "definitions": criteria_def,
        "thresholds": {
            "max_drawdown_lt": PASS_MAX_DRAWDOWN,
            "cost_ratio_initial_lt": PASS_MAX_COST_RATIO,
            "equal_gross_return": equal_gross,
            "equal_sharpe": equal_sharpe,
        },
        "raw": evaluate("trend60_raw"),
        "qfq_pit": evaluate("trend60_qfq_pit"),
        "reference_20d_raw": evaluate("trend_raw"),
        "reference_20d_qfq_pit": evaluate("trend_qfq_pit"),
        "primary": "raw",
        "passed": evaluate("trend60_raw")["passed"],
    }

    signal_dates_60 = [rec.signal_date for rec in filtered60_raw.rebalances]
    exec_dates_60 = [rec.exec_date for rec in filtered60_raw.rebalances]
    signal_dates_20 = [rec.signal_date for rec in filtered20_raw.rebalances]
    filter_stats = {
        "ma_days": MA_DAYS,
        "rebalance_every": 60,
        "rebalance_every_reference": 20,
        "prewarm_used": filter_info["prewarm_days"] > 0,
        "prewarm_days": filter_info["prewarm_days"],
        "prewarm_first": filter_info["prewarm_first"],
        "prewarm_last": filter_info["prewarm_last"],
        "prewarm_note": "2022 年沪深300指数日线只用于计算 200 日均线，不进入回测收益",
        "undefined_days": len(filter_info["undefined_days"]),
        "up_days": sum(1 for d in days if filter_info["states"][d]),
        "down_days": sum(1 for d in days if not filter_info["states"][d]),
        "signal_days": len(signal_dates_60),
        "signal_dates": [d.isoformat() for d in signal_dates_60],
        "exec_dates": [d.isoformat() for d in exec_dates_60],
        "signal_days_up": sum(1 for d in signal_dates_60 if filter_info["states"][d]),
        "signal_days_down": sum(1 for d in signal_dates_60 if not filter_info["states"][d]),
        "rebalance_off_days": sum(
            1 for rec in filtered60_raw.rebalances if rec.filter_state is False),
        "reference_20d_signal_days": len(signal_dates_20),
        "filter_state_digest": filter_info["digest"],
    }

    return {
        "version": 2,
        "stage": "csi300_trend_filter_v2",
        "window": [days[0].isoformat(), days[-1].isoformat()],
        "n_trading_days": len(days),
        "config": config.to_dict(),
        "filter_config": config60.to_dict(),
        "changed_rule": "rebalance_every: 20 -> 60（仅此一项）",
        "source_result_digest": base["result_digest"],
        "source_input_digest": base["input_digest"],
        "rows": rows,
        "row_order": list(rows),
        "annual": annual,
        "market_phases": phases,
        "pass_criteria": pass_criteria,
        "filter": filter_stats,
        "definitions": {
            "rule": "信号日沪深300收盘 > 当日200日均线才持有 raw 20日动量前5，否则空仓现金；调仓频率60日",
            "ma": "含当日 200 个收盘均值；只用当日及之前；2022 年预热不计入回测收益",
            "execution": "60日调仓、次日开盘、先卖后买；成本/约束/股票池/top5 与第一步相同",
            "gross": "毛利净值=净净值+累计成本（成本加回、不再投资）",
        },
    }
