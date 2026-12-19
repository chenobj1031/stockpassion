"""研究/回测输入加载：只读 raw 日线 + 公司行为 + 覆盖台账。

* 股票池来自覆盖台账（batch=pilot_50 且 status 为 covered/no_event），
  不使用"今天全市场名单"代表历史；
* 只读 ``bars`` 中 adjust='raw' 的行，不读 ``bars_qfq``；
* covered 必须有公司行为、no_event 必须没有公司行为，否则拒绝运行。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from stockpassion import db
from stockpassion.calendar import TradingCalendar
from stockpassion.models import (
    ADJUST_RAW,
    COVERAGE_COVERED,
    COVERAGE_NO_EVENT,
    QFQ_ELIGIBLE_STATUSES,
    CorporateAction,
    DailyBar,
    CoverageEntry,
)

from .config import BacktestConfig


@dataclass(frozen=True, slots=True)
class MarketData:
    codes: tuple[str, ...]
    coverage: dict[str, str]
    names: dict[str, str]
    bars: dict[str, dict[date, DailyBar]]
    actions: dict[str, tuple[CorporateAction, ...]]
    calendar: TradingCalendar
    input_digest: str
    risk_status: dict[str, tuple[tuple[date, bool], ...]] = field(default_factory=dict)
    # 仅 CSI300 point-in-time 使用：每日 300 只原始成分与 410 只回测域交集
    membership: dict[date, tuple[str, ...]] = field(default_factory=dict)
    membership_eligible: dict[date, tuple[str, ...]] = field(default_factory=dict)
    index_closes: dict[date, Decimal] = field(default_factory=dict)
    metadata: dict = field(default_factory=dict)


def load_universe(conn, *, batch: str = "pilot_50") -> list[CoverageEntry]:
    """读取覆盖台账中可回测的股票（covered/no_event），按代码升序。"""
    entries = [
        entry for entry in db.query_coverage(conn, batch=batch)
        if entry.status in QFQ_ELIGIBLE_STATUSES
    ]
    if not entries:
        raise ValueError(f"覆盖台账 batch={batch} 中没有 covered/no_event 股票")
    return sorted(entries, key=lambda entry: entry.code)


def _digest_market_data(
    entries: list[CoverageEntry],
    bars: dict[str, dict[date, DailyBar]],
    actions: dict[str, tuple[CorporateAction, ...]],
    risk_status: dict[str, tuple[tuple[date, bool], ...]],
) -> str:
    hasher = hashlib.sha256()
    for entry in entries:
        hasher.update(f"COVERAGE|{entry.code}|{entry.status}|{entry.batch}\n".encode())
    for code in sorted(bars):
        for day in sorted(bars[code]):
            bar = bars[code][day]
            line = "|".join(repr(value) for value in (
                bar.code, bar.trade_date.isoformat(), bar.open, bar.high, bar.low,
                bar.close, bar.volume, bar.amount, bar.turnover_rate, bar.adjust,
                bar.source, bar.adj_factor,
            ))
            hasher.update(f"BAR|{line}\n".encode())
    for code in sorted(actions):
        for action in actions[code]:
            line = "|".join(repr(value) for value in (
                action.code, action.ex_date.isoformat(), action.action_type,
                action.cash_dividend_per_share_ex_rights,
                action.cash_dividend_per_share_entitlement,
                action.share_ratio_ex_rights, action.share_ratio_entitlement,
                action.rights_price, action.rights_ratio,
                action.announcement_date.isoformat() if action.announcement_date else None,
                action.announcement_id, action.announcement_source,
                action.announcement_url, action.total_shares, action.repurchase_shares,
                action.dividend_base_shares, action.total_cash_dividend,
                action.total_transfer_shares, action.note,
            ))
            hasher.update(f"ACTION|{line}\n".encode())
    for code in sorted(risk_status):
        for effective_date, is_st in risk_status[code]:
            hasher.update(f"RISK|{code}|{effective_date.isoformat()}|{is_st}\n".encode())
    return hasher.hexdigest()


def load_market_data(
    conn,
    calendar: TradingCalendar,
    config: BacktestConfig,
    *,
    batch: str = "pilot_50",
) -> MarketData:
    """按覆盖台账加载 50 只试点 raw 日线与公司行为（只读）。"""
    entries = load_universe(conn, batch=batch)
    codes: list[str] = []
    coverage: dict[str, str] = {}
    names: dict[str, str] = {}
    bars: dict[str, dict[date, DailyBar]] = {}
    actions: dict[str, tuple[CorporateAction, ...]] = {}

    for entry in entries:
        code = entry.code
        codes.append(code)
        coverage[code] = entry.status
        names[code] = entry.note or ""
        code_bars = db.query_bars(
            conn, code=code, adjust=ADJUST_RAW, start=config.start, end=config.end)
        if not code_bars:
            raise ValueError(f"{code} 在 {config.start} ~ {config.end} 无 raw 日线，拒绝回测")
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
            raise ValueError(f"{code} 状态为 covered 但无公司行为，拒绝按无事件回测")
        if entry.status == COVERAGE_NO_EVENT and code_actions:
            raise ValueError(f"{code} 状态为 no_event 但存在公司行为，台账矛盾")
        actions[code] = tuple(sorted(code_actions, key=lambda a: (a.ex_date, a.action_type)))

    risk_entries = db.query_risk_status(conn)
    risk_status: dict[str, tuple[tuple[date, bool], ...]] = {}
    by_code: dict[str, list[tuple[date, bool]]] = {}
    for entry in risk_entries:
        entry.validate()
        by_code.setdefault(entry.code, []).append((entry.effective_date, entry.is_st))
    for code, items in by_code.items():
        risk_status[code] = tuple(sorted(items))
    digest = _digest_market_data(entries, bars, actions, risk_status)
    return MarketData(
        codes=tuple(codes),
        coverage=coverage,
        names=names,
        bars=bars,
        actions=actions,
        calendar=calendar,
        input_digest=digest,
        risk_status=risk_status,
    )
