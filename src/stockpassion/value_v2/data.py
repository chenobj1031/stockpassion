"""价投 v2 数据加载（只读 SQLite + 官方指数 JSON + 排除名单 CSV）。

只读，不写库；数据限制（非 PIT 行业、19 只排除、818/5/4/7 等）由调用方写入报告。
"""

from __future__ import annotations

import csv
import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from stockpassion.value_v2 import config as C
from stockpassion.value_v2.rules import parse_day


@dataclass
class StockInfo:
    code: str
    name: str | None
    board: str
    list_date: str | None
    delist_date: str | None
    status: str
    is_financial: bool
    industry: str | None
    action_status: str | None = None


@dataclass
class ConsolidationEvent:
    code: str
    status: str
    announcement_date: str | None
    effective_date: str | None
    start_date: str | None
    end_date: str | None
    actual_last_trade_date: str | None
    delist_date: str | None
    announcement_id: str | None = None
    announcement_title: str | None = None


@dataclass
class MarketData:
    stocks: dict[str, StockInfo]
    risk: dict[str, list[dict[str, Any]]]
    consolidation: dict[str, ConsolidationEvent]
    reports: dict[str, list[dict[str, Any]]]
    actions: dict[str, list[dict[str, Any]]]
    actions_by_ex_date: dict[str, list[tuple[str, dict[str, Any]]]]
    raw: dict[str, dict[str, tuple[float | None, float | None, int | None]]]
    valuation: dict[str, dict[str, dict[str, Any]]]
    calendar: list[str]
    cal_index: dict[str, int]
    benchmark_h00300: dict[str, float]
    benchmark_h00922: dict[str, float]
    exclusions: set[str] = field(default_factory=set)
    exclusions_detail: dict[str, dict[str, str]] = field(default_factory=dict)
    last_bar_before_delist: dict[str, str] = field(default_factory=dict)
    benchmark_h20269: dict[str, float] = field(default_factory=dict)
    logic_events: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


def load_benchmark(path: Path | str) -> dict[str, float]:
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = doc.get("rows") or []
    out: dict[str, float] = {}
    for row in rows:
        day = str(row.get("trade_date") or "")[:10]
        close = row.get("close")
        if day and close is not None:
            out[day] = float(close)
    return dict(sorted(out.items()))


def rebalance_dates(calendar_days: list[str], start: str = C.WINDOW_START,
                    end: str = C.WINDOW_END) -> list[str]:
    """R2-47：每年 3/6/9/12 月最后一个交易日。"""
    last_by_month: dict[tuple[int, int], str] = {}
    for day in calendar_days:
        if day < start or day > end:
            continue
        d = parse_day(day)
        if d is None or d.month not in (3, 6, 9, 12):
            continue
        last_by_month[(d.year, d.month)] = day
    return [last_by_month[k] for k in sorted(last_by_month)]


def next_trading_day(calendar_days: list[str], day: str | None) -> str | None:
    if not day:
        return None
    for d in calendar_days:
        if d > day:
            return d
    return None


def load_exclusions(path: Path | str) -> tuple[set[str], dict[str, dict[str, str]]]:
    p = Path(path)
    if not p.exists():
        return set(), {}
    if p.suffix.lower() == ".json":
        # 版本化排除名单：取最新生效版本；未核实项原样保留 verification_status=查不到
        doc = json.loads(p.read_text(encoding="utf-8"))
        versions = sorted(doc.get("versions", []), key=lambda v: v.get("effective_date", ""))
        if not versions:
            return set(), {}
        ver = versions[-1]
        unresolved = {u["code"]: u for u in doc.get("unresolved", [])}
        detail: dict[str, dict[str, str]] = {}
        for e in ver.get("entries", []):
            code = str(e["code"])
            u = unresolved.get(code)
            detail[code] = {
                "代码": code,
                "类别": str(e.get("category", "")),
                "原因": str(e.get("reason", "")),
                "公告/证据": str(e.get("basis", "")),
                "effective_date": str(e.get("effective_date", ver.get("effective_date", ""))),
                "version": str(ver.get("version", "")),
                "verification_status": "查不到" if u else "confirmed",
                "unresolved_reason": str(u.get("reason", "")) if u else "",
            }
        return set(detail), detail
    with p.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        detail = {}
        for row in reader:
            code = (row.get("代码") or row.get("code") or "").strip()
            if not code:
                continue
            detail[code] = {k: (v or "") for k, v in row.items()}
    return set(detail), detail


def load_v2_market_data(
    *,
    value_db: Path | str,
    inputs_db: Path | str,
    h00300_json: Path | str,
    h00922_json: Path | str,
    exclusions_csv: Path | str,
    h20269_json: Path | str | None = None,
) -> MarketData:
    h00300 = load_benchmark(h00300_json)
    h00922 = load_benchmark(h00922_json)
    if not h00300:
        raise ValueError("H00300 为空，无法确定交易日历")
    calendar = sorted(d for d in h00300 if C.WINDOW_START <= d <= C.WINDOW_END)
    cal_index = {d: i for i, d in enumerate(calendar)}
    rb = rebalance_dates(calendar)
    signal_dates = sorted({calendar[cal_index[d] - 1] for d in rb if cal_index[d] > 0})

    conn = sqlite3.connect(f"file:{value_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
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
    for r in conn.execute(
            "SELECT code, start_date, end_date, type FROM risk_status "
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
            "ORDER BY code, trade_date"):
        vol = int(r["volume"]) if r["volume"] is not None else None
        raw[r["code"]][r["trade_date"]] = (r["open"], r["close"], vol)
    conn.close()

    # 退市整理期（v2_inputs）
    consolidation: dict[str, ConsolidationEvent] = {}
    iconn = sqlite3.connect(f"file:{inputs_db}?mode=ro", uri=True)
    iconn.row_factory = sqlite3.Row
    for r in iconn.execute("SELECT * FROM delist_consolidation ORDER BY code"):
        delist = stocks.get(r["code"]).delist_date if r["code"] in stocks else None
        eff = None
        if r["status"] == "entered":
            eff = next_trading_day(calendar, r["announcement_date"])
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
