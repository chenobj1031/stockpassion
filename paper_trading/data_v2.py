"""v2 前向跟踪数据加载（只读 SQLite + 官方指数 JSON + 排除名单 CSV）。

与 src/stockpassion/value_v2/data.py 同一套表结构，但窗口不固定为 2021-2026：
按 start_date / end_date 取交易日历与季末信号日。只读，不写库；缺失即报错/披露，
不插值、不回填、不估算。
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from stockpassion.value_v2.data import (
    ConsolidationEvent, MarketData, StockInfo, load_benchmark, load_exclusions,
)

from .common import prev_trading_day, quarter_end_dates


def load_paper_v2_market_data(
    *,
    value_db: Path | str,
    inputs_db: Path | str,
    h00300_json: Path | str,
    h00922_json: Path | str,
    exclusions_csv: Path | str,
    start_date: str,
    end_date: str | None = None,
    h20269_json: Path | str | None = None,
    initial_build_date: str | None = None,
) -> MarketData:
    for label, p in (("value_db", value_db), ("inputs_db", inputs_db),
                     ("h00300_json", h00300_json), ("h00922_json", h00922_json)):
        if not Path(p).exists():
            raise FileNotFoundError(f"{label} 查不到：{p}")
    h00300 = load_benchmark(h00300_json)
    h00922 = load_benchmark(h00922_json)
    if not h00300:
        raise ValueError("H00300 为空，无法确定交易日历")
    end = end_date or max(h00300)
    all_dates = sorted(h00300)
    window_calendar = sorted(d for d in all_dates if start_date <= d <= end)
    window_index = {d: i for i, d in enumerate(window_calendar)}
    init_signal = prev_trading_day(all_dates, initial_build_date) if initial_build_date else None
    calendar = sorted(set(window_calendar) | ({init_signal} if init_signal else set()))
    cal_index = {d: i for i, d in enumerate(calendar)}
    rb = quarter_end_dates(window_calendar, start=start_date, end=end)
    signal_dates = sorted({window_calendar[window_index[d] - 1]
                           for d in rb if window_index[d] > 0})
    if init_signal:
        signal_dates = sorted(set(signal_dates) | {init_signal})

    conn = sqlite3.connect(f"file:{value_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    action_status = {
        r["code"]: r["status"] for r in conn.execute("SELECT code, status FROM corporate_action_status")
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
    for r in conn.execute(
            "SELECT code, start_date, end_date, type FROM risk_status ORDER BY code, start_date"):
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
    valuation: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    if signal_dates:
        ph = ",".join("?" * len(signal_dates))
        for r in conn.execute(
                "SELECT code, trade_date, close_price, total_shares, total_market_cap, "
                "pe_ttm, pb_mrq FROM valuation_daily "
                f"WHERE trade_date IN ({ph}) ORDER BY trade_date, code", signal_dates):
            valuation[r["trade_date"]][r["code"]] = {
                "close_price": r["close_price"], "total_shares": r["total_shares"],
                "total_market_cap": r["total_market_cap"],
                "pe_ttm": r["pe_ttm"], "pb_mrq": r["pb_mrq"],
            }
    raw: dict[str, dict[str, tuple[float | None, float | None, int | None]]] = defaultdict(dict)
    for r in conn.execute(
            "SELECT code, trade_date, open, close, volume FROM raw_bars "
            "WHERE trade_date >= ? ORDER BY code, trade_date",
            (min(calendar) if calendar else start_date,)):
        vol = int(r["volume"]) if r["volume"] is not None else None
        raw[r["code"]][r["trade_date"]] = (r["open"], r["close"], vol)
    conn.close()

    consolidation: dict[str, ConsolidationEvent] = {}
    iconn = sqlite3.connect(f"file:{inputs_db}?mode=ro", uri=True)
    iconn.row_factory = sqlite3.Row
    for r in iconn.execute("SELECT * FROM delist_consolidation ORDER BY code"):
        delist = stocks.get(r["code"]).delist_date if r["code"] in stocks else None
        eff = None
        if r["status"] == "entered" and r["announcement_date"]:
            for d in calendar:
                if d > r["announcement_date"]:
                    eff = d
                    break
        consolidation[r["code"]] = ConsolidationEvent(
            code=r["code"], status=r["status"],
            announcement_date=r["announcement_date"], effective_date=eff,
            start_date=r["start_date"], end_date=r["end_date"],
            actual_last_trade_date=r["actual_last_trade_date"],
            delist_date=delist, announcement_id=r["announcement_id"],
            announcement_title=r["announcement_title"],
        )
    iconn.close()

    exclusions, exclusions_detail = load_exclusions(exclusions_csv)
    last_bar_before_delist: dict[str, str] = {}
    for code, info in stocks.items():
        if not info.delist_date:
            continue
        candidates = [d for d in raw.get(code, {}) if d < info.delist_date]
        if candidates:
            last_bar_before_delist[code] = max(candidates)
    h20269 = load_benchmark(h20269_json) if h20269_json and Path(h20269_json).exists() else {}
    return MarketData(
        stocks=stocks, risk=dict(risk), consolidation=consolidation,
        reports=dict(reports), actions=dict(actions),
        actions_by_ex_date=dict(actions_by_ex_date), raw=dict(raw),
        valuation=dict(valuation), calendar=calendar, cal_index=cal_index,
        benchmark_h00300=h00300, benchmark_h00922=h00922,
        exclusions=exclusions, exclusions_detail=exclusions_detail,
        last_bar_before_delist=last_bar_before_delist,
        benchmark_h20269=h20269,
    )
