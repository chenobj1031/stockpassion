"""CSI 300 第一步回测：三张表（市场基准 / 等权基准 / raw & qfq 动量）。

口径全部事前写死，不做参数搜索：
* 范围：index_membership 的 000300.SH point-in-time 成分（每日 300 只），
  与 backtest_eligible=1 的 410 只回测域取交集；
* 表 1：沪深 300 价格指数 000300.SH（同花顺 fixture，不含分红）；
* 表 2：410 只合格成分，每个调仓日按当日 point-in-time 成分等权，20 日调仓、
  次日开盘、先卖后买，成本与约束同策略；
* 表 3：raw 20 日动量前 5 与 qfq 时点动量前 5（basis_date=信号日，只用
  ex_date <= 信号日的事件），20 日调仓、次日开盘、先卖后买；
* 成本/约束沿用 research 引擎（T+1、整手、佣金万三最低 5、印花税
  2023-08-28 前千一后万五、过户费十万分之一、滑点单边 5bp、涨跌停、
  新股前 5 日无涨跌幅、停牌不交易、现金不足不买、被拒委托记录）。
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

from stockpassion import db
from stockpassion.calendar import TradingCalendar
from stockpassion.models import (
    ADJUST_RAW,
    COVERAGE_COVERED,
    COVERAGE_NO_EVENT,
    QFQ_ELIGIBLE_STATUSES,
    CorporateAction,
    DailyBar,
)

from .compare import load_index_fixture, relative_metrics
from .config import DEFAULT_CONFIG, BacktestConfig
from .data import MarketData, _digest_market_data
from .engine import (
    BacktestResult,
    build_qfq_factors,
    run_engine,
    run_equal_weight_rebalance,
    select_targets,
)
from .metrics import compute_metrics, compute_yearly
from .portfolio import DailySnapshot
from .report import build_report, canonical_json, sha256_text

CSI300_INDEX_CODE = "000300.SH"
CSI300_BATCH = "csi300"
CSI300_INITIAL_CASH = Decimal("100000000.00")
CSI300_CONFIG = replace(DEFAULT_CONFIG, initial_cash=CSI300_INITIAL_CASH)


def load_csi300_market_data(
    conn,
    calendar: TradingCalendar,
    config: BacktestConfig,
    index_fixture: Path,
) -> MarketData:
    """只读加载 CSI300 回测域（410 只）、PIT 成分与沪深 300 指数 fixture。"""
    all_entries = db.query_coverage(conn, batch=CSI300_BATCH)
    if len(all_entries) != 415:
        raise ValueError(f"CSI300 覆盖台账应为 415 只，实际 {len(all_entries)}")
    eligible_entries = [e for e in all_entries if e.backtest_eligible]
    excluded_entries = [e for e in all_entries if not e.backtest_eligible]
    if len(eligible_entries) != 410:
        raise ValueError(f"回测域应为 410 只，实际 {len(eligible_entries)}")
    if len(excluded_entries) != 5:
        raise ValueError(f"排除清单应为 5 只，实际 {len(excluded_entries)}")
    for entry in eligible_entries:
        if entry.status not in QFQ_ELIGIBLE_STATUSES:
            raise ValueError(f"{entry.code} 状态 {entry.status} 不属于 covered/no_event")

    codes: list[str] = []
    coverage: dict[str, str] = {}
    names: dict[str, str] = {}
    bars: dict[str, dict[date, DailyBar]] = {}
    actions: dict[str, tuple[CorporateAction, ...]] = {}
    life = {row["code"]: row for row in db.query_stock_life(conn)}
    for entry in sorted(eligible_entries, key=lambda item: item.code):
        code = entry.code
        codes.append(code)
        coverage[code] = entry.status
        names[code] = (life.get(code) or {}).get("name") or entry.note or ""
        code_bars = db.query_bars(
            conn, code=code, adjust=ADJUST_RAW, start=config.start, end=config.end)
        if not code_bars:
            raise ValueError(f"{code} 在 {config.start} ~ {config.end} 无 raw 日线")
        by_date: dict[date, DailyBar] = {}
        for bar in code_bars:
            if bar.adjust != ADJUST_RAW:
                raise ValueError(f"{code} {bar.trade_date} 非 raw 日线: {bar.adjust!r}")
            if bar.trade_date in by_date:
                raise ValueError(f"{code} {bar.trade_date} raw 日线重复")
            bar.validate()
            by_date[bar.trade_date] = bar
        bars[code] = by_date
        code_actions = tuple(db.query_corporate_actions(conn, code=code))
        for action in code_actions:
            action.validate()
            if action.code != code:
                raise ValueError(f"公司行为代码 {action.code} 与 {code} 不一致")
        if entry.status == COVERAGE_COVERED and not code_actions:
            raise ValueError(f"{code} 状态为 covered 但无公司行为")
        if entry.status == COVERAGE_NO_EVENT and code_actions:
            raise ValueError(f"{code} 状态为 no_event 但存在公司行为")
        actions[code] = tuple(sorted(code_actions, key=lambda a: (a.ex_date, a.action_type)))

    risk_status: dict[str, tuple[tuple[date, bool], ...]] = {}
    by_code: dict[str, list[tuple[date, bool]]] = {}
    for entry in db.query_risk_status(conn):
        entry.validate()
        by_code.setdefault(entry.code, []).append((entry.effective_date, entry.is_st))
    for code, items in by_code.items():
        risk_status[code] = tuple(sorted(items))

    days = list(calendar.trading_days(config.start, config.end))
    if len(days) != 960:
        raise ValueError(f"交易日应为 960 天，实际 {len(days)}")
    day_set = set(days)
    membership: dict[date, tuple[str, ...]] = {}
    rows = conn.execute(
        "SELECT trade_date, code FROM index_membership WHERE index_code = ? "
        "ORDER BY trade_date, code", (CSI300_INDEX_CODE,)
    ).fetchall()
    grouped: dict[date, list[str]] = {}
    for row in rows:
        day = date.fromisoformat(row["trade_date"])
        if day not in day_set:
            raise ValueError(f"成分日期 {day} 不在交易日历窗口内")
        grouped.setdefault(day, []).append(row["code"])
    for day in days:
        members = grouped.get(day)
        if not members or len(members) != 300:
            raise ValueError(f"{day} 成分数量应为 300，实际 {len(members or [])}")
        membership[day] = tuple(sorted(members))
    if set(grouped) != day_set:
        raise ValueError("成分表日期与交易日历不逐日对齐")
    union = {code for members in membership.values() for code in members}
    if len(union) != 415:
        raise ValueError(f"成分并集应为 415 只，实际 {len(union)}")
    eligible_set = set(codes)
    membership_eligible: dict[date, tuple[str, ...]] = {}
    for day in days:
        eligible_members = tuple(c for c in membership[day] if c in eligible_set)
        if not eligible_members:
            raise ValueError(f"{day} 无回测域内成分")
        membership_eligible[day] = eligible_members

    # 无隐藏缺口审计：每个回测域成分在指数成分期内都应有 raw 覆盖，
    # 缺 raw 的日子必须是停牌（前后都有 raw），不能是上市前/退市后仍留在成分。
    before_first = 0
    after_last = 0
    missing_member_days = 0
    missing_member_by_code: dict[str, int] = {}
    missing_boundary: list[tuple[str, str]] = []
    for day in days:
        for code in membership_eligible[day]:
            code_dates = bars[code]
            if day in code_dates:
                continue
            missing_member_days += 1
            missing_member_by_code[code] = missing_member_by_code.get(code, 0) + 1
            earlier = [d for d in code_dates if d < day]
            later = [d for d in code_dates if d > day]
            if not earlier:
                before_first += 1
                missing_boundary.append((code, day.isoformat()))
            if not later:
                after_last += 1
                missing_boundary.append((code, day.isoformat()))
    if before_first or after_last:
        raise ValueError(
            f"成分期与 raw 覆盖边界存在隐藏缺口: before_first={before_first} "
            f"after_last={after_last} examples={missing_boundary[:5]}")

    all_days_set = set(days)
    raw_missing_total = 0
    raw_missing_codes = 0
    first_bar_after_start = 0
    for code in codes:
        missing = [day for day in days if day not in bars[code]]
        if missing:
            raw_missing_codes += 1
            raw_missing_total += len(missing)
        if min(bars[code]) > days[0]:
            first_bar_after_start += 1

    index_closes_all, index_digest = load_index_fixture(
        index_fixture, calendar, config.start, config.end)
    index_closes = index_closes_all[CSI300_INDEX_CODE]
    if list(index_closes) != days:
        raise ValueError("沪深300指数 fixture 与交易日历未对齐")

    membership_digest = db.index_membership_digest(conn, CSI300_INDEX_CODE)
    data_digest = _digest_market_data(
        sorted(eligible_entries, key=lambda item: item.code), bars, actions, risk_status)
    excluded = [
        {
            "code": e.code,
            "status": e.status,
            "exclusion_code": e.backtest_exclusion_code,
            "reason": e.backtest_exclusion_reason,
        }
        for e in sorted(excluded_entries, key=lambda item: item.code)
    ]
    metadata = {
        "total_codes": len(all_entries),
        "eligible_codes": len(eligible_entries),
        "excluded_codes": excluded,
        "membership_days": len(membership),
        "membership_per_day_min": min(len(v) for v in membership.values()),
        "membership_per_day_max": max(len(v) for v in membership.values()),
        "membership_union": len(union),
        "eligible_membership_per_day_min": min(len(v) for v in membership_eligible.values()),
        "eligible_membership_per_day_max": max(len(v) for v in membership_eligible.values()),
        "eligible_membership_days_total": sum(len(v) for v in membership_eligible.values()),
        "missing_member_days": missing_member_days,
        "missing_member_days_by_code": dict(sorted(missing_member_by_code.items())),
        "missing_member_days_before_first_bar": before_first,
        "missing_member_days_after_last_bar": after_last,
        "missing_member_days_note": (
            "成分日无 raw 的 220 天均有前后 raw，非上市前/退市后边界缺口；"
            "无独立停牌表，无法逐日证明是停牌还是源缺口，按无日线不交易、估值沿用最后收盘价处理，不补不猜。"
        ),
        "raw_missing_days_total": raw_missing_total,
        "raw_missing_codes": raw_missing_codes,
        "first_bar_after_start_codes": first_bar_after_start,
        "membership_digest": membership_digest,
        "index_digest": index_digest,
    }
    input_digest = sha256_text(canonical_json({
        "stage": "csi300_backtest_v1",
        "config": config.to_dict(),
        "window": [config.start.isoformat(), config.end.isoformat()],
        "eligible_codes": codes,
        "excluded_codes": excluded,
        "data_digest": data_digest,
        "membership_digest": membership_digest,
        "index_digest": index_digest,
    }))
    return MarketData(
        codes=tuple(codes),
        coverage=coverage,
        names=names,
        bars=bars,
        actions=actions,
        calendar=calendar,
        input_digest=input_digest,
        risk_status=risk_status,
        membership=membership,
        membership_eligible=membership_eligible,
        index_closes=index_closes,
        metadata=metadata,
    )


def _index_result(data: MarketData, config: BacktestConfig) -> tuple[BacktestResult, BacktestConfig]:
    days = tuple(data.calendar.trading_days(config.start, config.end))
    first_close = data.index_closes[days[0]]
    idx_config = replace(config, initial_cash=first_close)
    daily = tuple(
        DailySnapshot(day, Decimal("0"), data.index_closes[day], data.index_closes[day], 0)
        for day in days
    )
    result = BacktestResult(
        config=idx_config,
        codes=(CSI300_INDEX_CODE,),
        coverage={CSI300_INDEX_CODE: "index"},
        trading_days=days,
        trades=(),
        daily=daily,
        corporate_actions=(),
        rejected=(),
        rebalances=(),
        open_positions=(),
        no_limit_days=(),
        input_digest=data.input_digest,
    )
    return result, idx_config


def check_no_lookahead(data: MarketData, config: BacktestConfig) -> dict:
    """截断未来数据/未来除权后，信号日目标名单与收益必须完全一致。"""
    days = tuple(data.calendar.trading_days(config.start, config.end))
    signal_indices = [config.lookback_days, len(days) // 2, len(days) - 20]
    factors_full = build_qfq_factors(data)
    checks = []
    for index in signal_indices:
        signal_day = days[index]
        lookback_day = days[index - config.lookback_days]
        trunc_bars = {
            code: {d: bar for d, bar in code_bars.items() if d <= signal_day}
            for code, code_bars in data.bars.items()
        }
        trunc_actions = {
            code: tuple(a for a in acts if a.ex_date <= signal_day)
            for code, acts in data.actions.items()
        }
        trunc_data = replace(
            data, bars=trunc_bars, actions=trunc_actions, input_digest=data.input_digest)
        factors_trunc = build_qfq_factors(trunc_data)
        universe = set(data.membership_eligible.get(signal_day, ()))
        for mode in ("raw", "qfq_pit"):
            full_targets, full_returns = select_targets(
                data, days, index, config, signal_mode=mode,
                factors_by_code=factors_full if mode == "qfq_pit" else None,
                universe=universe)
            trunc_targets, trunc_returns = select_targets(
                trunc_data, days, index, config, signal_mode=mode,
                factors_by_code=factors_trunc if mode == "qfq_pit" else None,
                universe=universe)
            # 窗口内是否有除权事件（仅作审计说明）
            event_codes = sorted(
                code for code, acts in data.actions.items()
                if any(lookback_day < a.ex_date <= signal_day for a in acts)
            )
            ok = full_targets == trunc_targets and full_returns == trunc_returns
            checks.append({
                "signal_date": signal_day.isoformat(),
                "lookback_day": lookback_day.isoformat(),
                "mode": mode,
                "targets": list(full_targets),
                "same_after_truncation": ok,
                "event_codes_in_window": event_codes,
            })
            if not ok:
                raise AssertionError(
                    f"未来数据检查失败: {signal_day} {mode} full={full_targets} "
                    f"trunc={trunc_targets}")
    return {"checks": checks, "all_passed": all(c["same_after_truncation"] for c in checks)}


def _row_payload(
    row_id: str,
    name: str,
    kind: str,
    result: BacktestResult,
    report: dict,
    index_result: BacktestResult,
    index_metrics: dict,
) -> dict:
    metrics = dict(report["metrics"])
    metrics["daily_returns"] = metrics["trading_days"]
    buys = sum(1 for fill in result.trades if fill.side == "buy")
    sells = sum(1 for fill in result.trades if fill.side == "sell")
    relative = relative_metrics(result.daily, metrics, index_result.daily, index_metrics)
    return {
        "id": row_id,
        "name": name,
        "kind": kind,
        "result_digest": report["result_digest"],
        "metrics": metrics,
        "relative_to_csi300": relative,
        "yearly": report["yearly"],
        "sample_sizes": report["sample_sizes"],
        "sample_warnings": report["sample_warnings"],
        "rejected_counts": report["rejected_counts"],
        "n": {
            "daily_returns": len(result.daily),
            "fills": len(result.trades),
            "buy_fills": buys,
            "sell_fills": sells,
            "rebalances": len(result.rebalances),
        },
        "open_positions": report["open_positions"],
    }


def run_csi300_backtest(data: MarketData, config: BacktestConfig) -> dict:
    """跑三张表并返回不含运行期对象的结果 payload。"""
    raw_result = run_engine(
        data, config, signal_mode="raw", membership=data.membership_eligible)
    raw_report = build_report(raw_result, config, extra={"signal_mode": "raw"})
    qfq_result = run_engine(
        data, config, signal_mode="qfq_pit", membership=data.membership_eligible)
    qfq_report = build_report(qfq_result, config, extra={"signal_mode": "qfq_pit"})
    ew_result = run_equal_weight_rebalance(
        data, config, membership=data.membership_eligible)
    ew_report = build_report(
        ew_result, config, extra={
            "benchmark": "csi300_equal_weight_pit_rebalance20d",
            "membership": "point_in_time_daily_300_intersect_eligible_410",
        })

    index_result, idx_config = _index_result(data, config)
    index_metrics = compute_metrics(index_result, idx_config)
    index_metrics["daily_returns"] = index_metrics["trading_days"]
    index_yearly = compute_yearly(index_result, idx_config)
    for item in index_yearly:
        item["sample_note"] = ""  # 指数无成交，不适用成交笔数样本提示
    index_digest = sha256_text(canonical_json({
        "row": "csi300_price_index",
        "input_digest": data.input_digest,
        "metrics": index_metrics,
        "yearly": index_yearly,
        "daily": [[d.date.isoformat(), str(d.nav)] for d in index_result.daily],
    }))
    index_relative = relative_metrics(
        index_result.daily, index_metrics, index_result.daily, index_metrics)
    index_row = {
        "id": "csi300_price_index",
        "name": "市场基准：沪深 300 价格指数 000300.SH（不含分红）",
        "kind": "index",
        "result_digest": index_digest,
        "metrics": index_metrics,
        "relative_to_csi300": index_relative,
        "yearly": index_yearly,
        "sample_sizes": {
            "universe_stocks": 0,
            "trading_days": len(index_result.daily),
            "daily_obs": len(index_result.daily),
            "fills": 0,
            "buy_fills": 0,
            "sell_fills": 0,
            "rebalances": 0,
        },
        "sample_warnings": [],
        "rejected_counts": {},
        "n": {
            "daily_returns": len(index_result.daily),
            "fills": 0,
            "buy_fills": 0,
            "sell_fills": 0,
            "rebalances": 0,
        },
        "open_positions": [],
    }
    rows = {
        "csi300_price_index": index_row,
        "equal_weight_pit": _row_payload(
            "equal_weight_pit",
            "表2 等权基准：410 只回测域内 PIT 成分等权（20 日调仓，次日开盘）",
            "strategy", ew_result, ew_report, index_result, index_metrics),
        "momentum_raw": _row_payload(
            "momentum_raw", "表3 动量（raw 20 日）前 5（20 日调仓，次日开盘）",
            "strategy", raw_result, raw_report, index_result, index_metrics),
        "momentum_qfq_pit": _row_payload(
            "momentum_qfq_pit",
            "表3 动量（qfq 时点，basis_date=信号日）前 5（20 日调仓，次日开盘）",
            "strategy", qfq_result, qfq_report, index_result, index_metrics),
    }
    lookahead = check_no_lookahead(data, config)
    meta = data.metadata
    checks = {
        "daily_n_960": all(r["n"]["daily_returns"] == 960 for r in rows.values()),
        "membership_300_every_day": (
            meta["membership_per_day_min"] == 300 and meta["membership_per_day_max"] == 300),
        "membership_days_960": meta["membership_days"] == 960,
        "backtest_domain_410": meta["eligible_codes"] == 410,
        "excluded_5": len(meta["excluded_codes"]) == 5,
        "sell_n_ge_30": all(
            rows[k]["n"]["sell_fills"] >= 30
            for k in ("equal_weight_pit", "momentum_raw", "momentum_qfq_pit")),
        "no_lookahead_all_passed": lookahead["all_passed"],
        "hidden_gap_boundary_zero": (
            meta["missing_member_days_before_first_bar"] == 0
            and meta["missing_member_days_after_last_bar"] == 0),
    }
    checks["all_passed"] = all(checks.values())
    payload = {
        "version": 1,
        "stage": "csi300_backtest_v1",
        "window": [config.start.isoformat(), config.end.isoformat()],
        "config": config.to_dict(),
        "input_digest": data.input_digest,
        "data_meta": meta,
        "universe": {
            "total": meta["total_codes"],
            "eligible": meta["eligible_codes"],
            "excluded": meta["excluded_codes"],
            "membership_days": meta["membership_days"],
            "eligible_membership_per_day": [
                meta["eligible_membership_per_day_min"],
                meta["eligible_membership_per_day_max"],
            ],
        },
        "index_benchmark": {
            "code": CSI300_INDEX_CODE,
            "name": "沪深 300 价格指数",
            "source": "同花顺指数日线 fixture（不复权价格指数）",
            "includes_dividends": False,
            "note": "价格指数不含分红；不是全收益指数。",
        },
        "rows": rows,
        "checks": checks,
        "lookahead_checks": lookahead,
        "initial_cash": str(config.initial_cash),
        "result_objects": {
            "index": index_result,
            "equal_weight": ew_result,
            "momentum_raw": raw_result,
            "momentum_qfq": qfq_result,
        },
        "reports": {
            "equal_weight": ew_report,
            "momentum_raw": raw_report,
            "momentum_qfq": qfq_report,
        },
    }
    payload["result_digest"] = compute_suite_digest(payload)
    return payload


def compute_suite_digest(payload: dict) -> str:
    """整包结果指纹：只含确定性字段（不含运行期对象/耗时）。"""
    digest_rows = {}
    for key, row in payload["rows"].items():
        digest_rows[key] = {
            "result_digest": row["result_digest"],
            "metrics": row["metrics"],
            "relative_to_csi300": row["relative_to_csi300"],
            "yearly": row["yearly"],
            "n": row["n"],
            "rejected_counts": row["rejected_counts"],
        }
    return sha256_text(canonical_json({
        "version": 1,
        "stage": payload["stage"],
        "window": payload["window"],
        "config": payload["config"],
        "input_digest": payload["input_digest"],
        "data_meta": payload["data_meta"],
        "index_benchmark": payload["index_benchmark"],
        "rows": digest_rows,
        "checks": payload["checks"],
    }))


def strip_runtime(payload: dict) -> dict:
    """去掉不可 JSON 序列化的运行期对象，保留报告所需全部字段。"""
    return {k: v for k, v in payload.items() if k not in ("result_objects", "reports")}
