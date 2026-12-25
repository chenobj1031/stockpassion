"""v2 试运行信号（非调仓日、仅试算；不下单、不改规则）。

按规则卡 R2-47/R2-48 的信号口径，在指定 T-1 信号日与 T 收盘虚拟价上做一次
“若当天调仓”的截面试算，供前向跟踪上线前核对。数据缺失时明确返回“查不到”，
绝不使用旧交易日数据替代，也不估算/回填。
"""

from __future__ import annotations

import csv
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from stockpassion import judgment_gate as JG
from stockpassion.value_v2.data import (
    ConsolidationEvent, MarketData, StockInfo, load_exclusions,
)
from stockpassion.value_v2.engine import V2BacktestEngine

from . import config as C
from .common import sha256_file

EXPECTED_VALUE_DB_SHA256 = "21cff7943a51d541ee38096c647397641981e0f5dae880472f15da13ae214e5e"
EXPECTED_INPUTS_DB_SHA256 = "d8b0bbc30d5accbd75b008b700f53d38ede5c94be584e6c574d7216563c26f05"


def _table_range(conn: sqlite3.Connection, table: str, col: str) -> tuple[str | None, str | None]:
    try:
        row = conn.execute(f"SELECT MIN({col}), MAX({col}) FROM {table}").fetchone()
        return (row[0], row[1]) if row else (None, None)
    except sqlite3.Error:
        return None, None


def _count_on(conn: sqlite3.Connection, table: str, day: str) -> int:
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table} WHERE trade_date = ?", (day,)).fetchone()[0])
    except sqlite3.Error:
        return 0


def inspect_v2_db_coverage(
    *,
    value_db: Path | str,
    inputs_db: Path | str,
    exclusions_csv: Path | str,
    signal_date: str,
    trade_date: str,
    value_db_sha256: str | None = None,
    inputs_db_sha256: str | None = None,
) -> dict[str, Any]:
    """检查指定信号日/成交日是否具备 v2 信号所需数据，并记录库覆盖范围与哈希。"""
    value_path, inputs_path = Path(value_db), Path(inputs_db)
    missing_files = [str(p) for p in (value_path, inputs_path) if not p.exists()]
    exclusions, exclusions_detail = load_exclusions(exclusions_csv)
    result: dict[str, Any] = {
        "signal_date": signal_date,
        "trade_date": trade_date,
        "value_db": str(value_path),
        "inputs_db": str(inputs_path),
        "value_db_exists": value_path.exists(),
        "inputs_db_exists": inputs_path.exists(),
        "value_db_size_bytes": value_path.stat().st_size if value_path.exists() else None,
        "inputs_db_size_bytes": inputs_path.stat().st_size if inputs_path.exists() else None,
        "value_db_sha256_expected": EXPECTED_VALUE_DB_SHA256,
        "inputs_db_sha256_expected": EXPECTED_INPUTS_DB_SHA256,
        "value_db_sha256_actual": value_db_sha256,
        "inputs_db_sha256_actual": inputs_db_sha256,
        "value_db_sha256_match": (value_db_sha256 == EXPECTED_VALUE_DB_SHA256)
        if value_db_sha256 is not None else None,
        "inputs_db_sha256_match": (inputs_db_sha256 == EXPECTED_INPUTS_DB_SHA256)
        if inputs_db_sha256 is not None else None,
        "exclusions_count": len(exclusions),
        "exclusions_codes": sorted(exclusions),
        "missing_files": missing_files,
    }
    if missing_files:
        gate = JG.gate_primary_missing(
            "主指标缺失：数据库文件缺失（查不到）" + "、".join(missing_files),
            scope="v2_signal", missing_files=missing_files)
        result.update({
            "ready": False,
            "status": "查不到（数据库文件缺失）",
            "reason_code": gate.reason_code,
            "reason": gate.reason,
            "judgment_gate": gate.to_dict(),
            "missing": [{"item": "db_file", "detail": p} for p in missing_files],
        })
        return result

    conn = sqlite3.connect(f"file:{value_path}?mode=ro", uri=True)
    try:
        coverage = {
            "stocks": int(conn.execute("SELECT COUNT(*) FROM stocks").fetchone()[0]),
            "raw_bars_min": _table_range(conn, "raw_bars", "trade_date")[0],
            "raw_bars_max": _table_range(conn, "raw_bars", "trade_date")[1],
            "valuation_daily_min": _table_range(conn, "valuation_daily", "trade_date")[0],
            "valuation_daily_max": _table_range(conn, "valuation_daily", "trade_date")[1],
            "raw_bars_at_signal_date": _count_on(conn, "raw_bars", signal_date),
            "raw_bars_at_trade_date": _count_on(conn, "raw_bars", trade_date),
            "valuation_daily_at_signal_date": _count_on(conn, "valuation_daily", signal_date),
            "valuation_daily_at_trade_date": _count_on(conn, "valuation_daily", trade_date),
        }
    finally:
        conn.close()

    missing: list[dict[str, str]] = []
    if coverage["valuation_daily_at_signal_date"] == 0:
        missing.append({"item": "valuation_daily", "date": signal_date,
                        "detail": f"信号日 T-1={signal_date} 无估值/收盘/总股本数据（查不到）"})
    if coverage["raw_bars_at_signal_date"] == 0:
        missing.append({"item": "raw_bars", "date": signal_date,
                        "detail": f"信号日 T-1={signal_date} 无日线（查不到）"})
    if coverage["raw_bars_at_trade_date"] == 0:
        missing.append({"item": "raw_bars", "date": trade_date,
                        "detail": f"成交日 T={trade_date} 无收盘虚拟价（查不到）"})
    ready = not missing
    # 统一闸门：字段起始日优先；其次主指标（信号日估值/日线）缺失
    field_gate = JG.check_field_start("valuation", signal_date, scope="v2_signal")
    if field_gate.cannot_judge:
        gate = field_gate
    elif missing:
        gate = JG.gate_primary_missing(
            "主指标缺失：" + "；".join(m["detail"] for m in missing),
            scope="v2_signal", missing=missing)
    else:
        gate = JG.ok(scope="v2_signal")
    result.update({
        "coverage": coverage,
        "missing": missing,
        "ready": ready,
        "status": "ok" if ready else "查不到（指定日期数据缺失，未计算信号；不使用旧交易日替代）",
        "reason_code": gate.reason_code,
        "reason": gate.reason,
        "judgment_gate": gate.to_dict(),
        "inputs_table_counts": {},
    })
    iconn = sqlite3.connect(f"file:{inputs_path}?mode=ro", uri=True)
    try:
        for t in ("delist_consolidation", "stock_industry_current"):
            try:
                result["inputs_table_counts"][t] = int(
                    iconn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            except sqlite3.Error:
                result["inputs_table_counts"][t] = None
    finally:
        iconn.close()
    return result


def load_trial_signal_market_data(
    *,
    value_db: Path | str,
    inputs_db: Path | str,
    exclusions_csv: Path | str,
    signal_date: str,
    trade_date: str,
) -> MarketData:
    """只读加载试运行信号所需截面（signal_date 估值/财务/风险 + T 收盘行情）。"""
    conn = sqlite3.connect(f"file:{value_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        action_status = {
            r["code"]: r["status"]
            for r in conn.execute("SELECT code, status FROM corporate_action_status")
        }
        stocks: dict[str, StockInfo] = {}
        for r in conn.execute(
                "SELECT code, name, board, list_date, delist_date, status, is_financial, industry "
                "FROM stocks ORDER BY code"):
            stocks[r["code"]] = StockInfo(
                code=r["code"], name=r["name"], board=r["board"] or "",
                list_date=r["list_date"], delist_date=r["delist_date"],
                status=r["status"] or "", is_financial=bool(r["is_financial"]),
                industry=(r["industry"] or "").strip() or None,
                action_status=action_status.get(r["code"]),
            )
        risk: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in conn.execute("SELECT code, start_date, end_date, type FROM risk_status "
                              "ORDER BY code, start_date"):
            risk[r["code"]].append({"start_date": r["start_date"], "end_date": r["end_date"],
                                    "type": r["type"]})
        reports: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in conn.execute(
                "SELECT code, report_date, report_type, notice_date, effective_date, "
                "parent_net_profit, netcash_operate, total_assets, total_liabilities, "
                "total_parent_equity, roe_weighted, debt_ratio, free_cash_flow "
                "FROM financial_reports ORDER BY code, report_date"):
            reports[r["code"]].append(dict(r))
        actions: dict[str, list[dict[str, Any]]] = defaultdict(list)
        actions_by_ex_date: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
        for r in conn.execute(
                "SELECT code, ex_date, action_type, cash_per_share, share_ratio, rights_price, "
                "rights_ratio, description, announcement_date, announcement_id "
                "FROM corporate_actions ORDER BY code, ex_date, action_type"):
            row = dict(r)
            actions[row["code"]].append(row)
            actions_by_ex_date[row["ex_date"]].append((row["code"], row))
        valuation: dict[str, dict[str, dict[str, Any]]] = {signal_date: {}}
        for r in conn.execute(
                "SELECT code, close_price, total_shares, total_market_cap, pe_ttm, pb_mrq "
                "FROM valuation_daily WHERE trade_date = ? ORDER BY code", (signal_date,)):
            valuation[signal_date][r["code"]] = {
                "close_price": r["close_price"], "total_shares": r["total_shares"],
                "total_market_cap": r["total_market_cap"],
                "pe_ttm": r["pe_ttm"], "pb_mrq": r["pb_mrq"],
            }
        raw: dict[str, dict[str, tuple[float | None, float | None, int | None]]] = defaultdict(dict)
        for r in conn.execute(
                "SELECT code, trade_date, open, close, volume FROM raw_bars "
                "WHERE trade_date IN (?, ?) ORDER BY code, trade_date", (signal_date, trade_date)):
            vol = int(r["volume"]) if r["volume"] is not None else None
            raw[r["code"]][r["trade_date"]] = (r["open"], r["close"], vol)
        calendar = sorted({
            r["trade_date"] for r in conn.execute(
                "SELECT DISTINCT trade_date FROM benchmark_h00985 ORDER BY trade_date")
        } | {signal_date, trade_date})
    finally:
        conn.close()

    consolidation: dict[str, ConsolidationEvent] = {}
    iconn = sqlite3.connect(f"file:{inputs_db}?mode=ro", uri=True)
    iconn.row_factory = sqlite3.Row
    try:
        for r in iconn.execute("SELECT * FROM delist_consolidation ORDER BY code"):
            delist = stocks.get(r["code"]).delist_date if r["code"] in stocks else None
            eff = None
            if r["status"] == "entered" and r["announcement_date"]:
                eff = next((d for d in calendar if d > r["announcement_date"]), None)
            consolidation[r["code"]] = ConsolidationEvent(
                code=r["code"], status=r["status"],
                announcement_date=r["announcement_date"], effective_date=eff,
                start_date=r["start_date"], end_date=r["end_date"],
                actual_last_trade_date=r["actual_last_trade_date"],
                delist_date=delist, announcement_id=r["announcement_id"],
                announcement_title=r["announcement_title"],
            )
    finally:
        iconn.close()
    exclusions, exclusions_detail = load_exclusions(exclusions_csv)
    return MarketData(
        stocks=stocks, risk=dict(risk), consolidation=consolidation,
        reports=dict(reports), actions=dict(actions),
        actions_by_ex_date=dict(actions_by_ex_date), raw=dict(raw),
        valuation=valuation, calendar=calendar,
        cal_index={d: i for i, d in enumerate(calendar)},
        benchmark_h00300={}, benchmark_h00922={},
        exclusions=exclusions, exclusions_detail=exclusions_detail,
    )


def compute_v2_trial_signal(
    data: MarketData,
    *,
    signal_date: str,
    trade_date: str,
    initial_cash: float = C.V2_LEG_CAPITAL,
) -> dict[str, Any]:
    """按规则卡做一次“若当天调仓”的试算；不执行任何成交。"""
    engine = V2BacktestEngine(data)
    ev = engine._evaluate_all(signal_date)
    evals = ev["evals"]
    ranked = ev["ranked"]
    entry_candidates = ev["entry_candidates"]

    candidates = []
    for item in entry_candidates:
        code = item["code"]
        row = dict(item)
        info = evals[code]["info"]
        row["industry"] = info.industry or "未分类"
        candidates.append(row)
    day_gate = ev.get("judgment_gate") or JG.ok(scope="v2_signal").to_dict()
    stock_gates = list(ev.get("stock_gates") or [])
    applicability_gates = [JG.pit_industry_history_gate().to_dict()]
    if day_gate.get("status") == JG.STATUS_CANNOT_JUDGE:
        return {
            "status": "cannot_judge",
            "reason_code": day_gate.get("reason_code"),
            "reason": day_gate.get("reason"),
            "judgment_gate": day_gate,
            "stock_judgment_gates": stock_gates,
            "applicability_gates": applicability_gates,
            "non_rebalance_dry_run": True,
            "note": "不能判：不评分、不产出目标名单与数量；非调仓日、只做试算，0 笔模拟成交、0 笔真实委托。",
            "signal_date": signal_date,
            "trade_date": trade_date,
            "n_pool": 0, "hard_pass_n": 0, "threshold_fail": {},
            "score_ge_60_n": 0, "top30_n": 0, "top30": [],
            "entry_candidates_n": 0, "selected_n": 0,
            "target_weight": None, "target_list": [],
            "industry_weights": {}, "industry_cap": 0.25, "single_weight_cap": 0.05,
            "constraints_ok": False, "cash_ratio": None,
            "excluded_top": [], "initial_cash": initial_cash,
            "trades_executed": 0, "real_orders": 0,
        }
    selected, weight = V2BacktestEngine._select_with_industry(candidates)

    def _bar(code: str, day: str):
        return data.raw.get(code, {}).get(day)

    target_list = []
    industry_weights: dict[str, float] = defaultdict(float)
    for item in selected:
        code = item["code"]
        info = evals[code]["info"]
        ind = info.industry or "未分类"
        bar_t = _bar(code, trade_date)
        bar_s = _bar(code, signal_date)
        prev_close = float(bar_s[1]) if bar_s is not None and bar_s[1] is not None else None
        tradable = True
        block_reason = ""
        if bar_t is None or bar_t[1] is None:
            tradable, block_reason = False, "T 日收盘价查不到"
        else:
            ok, why = engine._tradable(code, trade_date, prev_close, "buy")
            tradable, block_reason = ok, why
        t_close = float(bar_t[1]) if bar_t is not None and bar_t[1] is not None else None
        target_list.append({
            "code": code, "name": info.name or "查不到", "industry": ind,
            "rank": item.get("rank"), "score": item.get("score"),
            "target_weight": weight,
            "target_value": round(initial_cash * weight, 2),
            "signal_close": prev_close,
            "t_close": t_close,
            "tradable_at_t": tradable,
            "buy_blocked_reason": block_reason or None,
        })
        industry_weights[ind] += weight

    top30 = []
    for item in ranked[:30]:
        code = item["code"]
        info = evals[code]["info"]
        top30.append({
            "rank": item.get("rank"), "code": code, "name": info.name or "查不到",
            "industry": info.industry or "未分类", "score": item.get("score"),
            "hard_pass": item.get("hard", {}).get("hard_pass"),
        })
    cash_ratio = 1.0 - weight * len(selected) if selected else 1.0
    return {
        "status": "ok",
        "reason_code": None,
        "reason": None,
        "judgment_gate": day_gate,
        "stock_judgment_gates": stock_gates,
        "applicability_gates": applicability_gates,
        "non_rebalance_dry_run": True,
        "note": "非调仓日、仅试算；v2 季度调仓规则（3/6/9/12 月最后交易日）未改变；0 笔模拟成交、0 笔真实委托。",
        "signal_date": signal_date,
        "trade_date": trade_date,
        "n_pool": ev["n_pool"],
        "hard_pass_n": ev["hard_pass"],
        "threshold_fail": ev["threshold_fail"],
        "score_ge_60_n": ev["score_ge_60"],
        "top30_n": len(top30),
        "top30": top30,
        "entry_candidates_n": len(entry_candidates),
        "selected_n": len(selected),
        "target_weight": weight,
        "target_list": target_list,
        "industry_weights": {k: round(v, 6) for k, v in sorted(industry_weights.items())},
        "industry_cap": 0.25,
        "single_weight_cap": 0.05,
        "constraints_ok": bool(
            all(t["target_weight"] <= 0.05 + 1e-12 for t in target_list)
            and all(v <= 0.25 + 1e-12 for v in industry_weights.values())
        ),
        "cash_ratio": round(cash_ratio, 6),
        "excluded_top": ev["excluded"].most_common(20),
        "initial_cash": initial_cash,
        "trades_executed": 0,
        "real_orders": 0,
    }
