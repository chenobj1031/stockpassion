"""v2 进攻腿模拟记账引擎（规则卡 v2.0 已批准冻结 corrected）。

复用 src/stockpassion/value_v2/engine.py 的规则/执行实现，仅改三处配置：
- 初始资金 5,000 万（总模拟资金 1 亿的 v2 进攻腿）；
- 记录起点 2027-01-04（初始空仓）；
- 季度调仓日按当前日历取 3/6/9/12 月最后一个交易日（首个 2027-03-31）。
规则阈值、权重、成本、红利税、停牌/涨跌停、先卖后买全部沿用冻结规则卡与既有引擎，
不在此文件重写或放宽任何参数。
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from stockpassion import judgment_gate as JG
from stockpassion.value_v2 import config as C2
from stockpassion.value_v2.data import MarketData
from stockpassion.value_v2.engine import V2BacktestEngine, _dec

from . import config as C
from .common import prev_trading_day, quarter_end_dates


@dataclass
class V2PaperResult:
    daily: list[dict[str, Any]]
    trades: list[dict[str, Any]]
    events: list[dict[str, Any]]
    rebalance_stats: list[dict[str, Any]]
    pnl_ledger: dict[str, float]
    initial_cash: float
    start_date: str
    end_date: str | None
    final_positions: list[dict[str, Any]]
    config: dict[str, Any] = field(default_factory=dict)


class V2PaperLeg(V2BacktestEngine):
    def __init__(self, data: MarketData, *, start_date: str = C.START_DATE,
                 initial_cash: float = C.V2_LEG_CAPITAL,
                 initial_build_date: str | None = C.INITIAL_BUILD_DATE):
        # 不调用父类 __init__：父类固定 100 万初始资金与 2021-2026 窗口。
        self.data = data
        self.rolling_segments = None
        self.initial_cash = _dec(initial_cash)
        self.cash = self.initial_cash
        self.positions = {}
        self.trades = []
        self.events = []
        self.rebalance_stats = []
        self.daily = []
        self.pnl_ledger = defaultdict(lambda: _dec("0"))
        self.last_close = {}
        self.full_calendar = sorted(data.calendar)
        self.calendar = [d for d in self.full_calendar if d >= start_date]
        self.cal_index = {d: i for i, d in enumerate(self.calendar)}
        self.rebalance_set = set(quarter_end_dates(self.calendar, start=start_date))
        self.start_date = start_date
        self.initial_build_date = initial_build_date

    def run(self) -> V2PaperResult:
        JG.assert_temperature_not_affecting_positions()
        prev_equity = self.initial_cash
        for idx, day in enumerate(self.calendar):
            prev_close_map = dict(self.last_close)
            self._apply_actions(day)
            for code, bars in self.data.raw.items():
                bar = bars.get(day)
                if bar is not None and bar[1] is not None:
                    self.last_close[code] = float(bar[1])
            for pos in self.positions.values():
                bar = self._bar(pos.code, day)
                if bar is not None and bar[1] is not None:
                    pos.last_price = float(bar[1])
            self._check_held_events(day, prev_close_map)
            self._process_pending_sells(day, prev_close_map)
            if self.initial_build_date and day == self.initial_build_date:
                signal_day = prev_trading_day(self.full_calendar, day)
                if signal_day is None:
                    self.events.append({
                        "date": day, "type": "initial_build_skipped",
                        "detail": "缺少 T-1 交易日，环境不允许",
                    })
                else:
                    self._rebalance(day, signal_day, prev_close_map)
                    if self.rebalance_stats:
                        self.rebalance_stats[-1]["kind"] = "initial_build"
                    self.events.append({
                        "date": day, "type": "initial_build",
                        "signal_date": signal_day,
                        "detail": "2026-12-24 一次性初始化建仓（使用者拍板一次性例外，不改变后续规则）",
                    })
            elif day in self.rebalance_set and idx > 0:
                signal_day = prev_trading_day(self.full_calendar, day) or self.calendar[idx - 1]
                self._rebalance(day, signal_day, prev_close_map)
            equity = self._equity()
            stock_value = self._stock_value()
            self.daily.append({
                "date": day, "equity": float(equity), "cash": float(self.cash),
                "stock_value": float(stock_value), "holdings": len(self.positions),
                "benchmark_h00300": self.data.benchmark_h00300.get(day),
                "benchmark_h00922": self.data.benchmark_h00922.get(day),
                "daily_return": float(equity / prev_equity - 1) if prev_equity > 0 else 0.0,
            })
            prev_equity = equity
        self.events.sort(key=lambda e: e.get("date") or "")
        ledger = {code: float(v) for code, v in self.pnl_ledger.items()}
        for code, pos in self.positions.items():
            ledger[code] = ledger.get(code, 0.0) + pos.shares * pos.last_price
        final_positions = []
        for code, pos in sorted(self.positions.items()):
            final_positions.append({
                "code": code, "shares": pos.shares, "last_price": pos.last_price,
                "market_value": round(pos.shares * pos.last_price, 2),
                "lots": [
                    {"buy_date": lot.buy_date, "shares": lot.shares,
                     "dividend_per_share": lot.dividend_per_share}
                    for lot in pos.lots if lot.shares > 0
                ],
                "pending_sell_reason": pos.pending_sell_reason,
                "pending_sell_shares": pos.pending_sell_shares,
            })
        return V2PaperResult(
            daily=self.daily, trades=self.trades, events=self.events,
            rebalance_stats=self.rebalance_stats, pnl_ledger=ledger,
            initial_cash=float(self.initial_cash), start_date=self.start_date,
            end_date=self.daily[-1]["date"] if self.daily else None,
            final_positions=final_positions,
            config={
                "rule_path": C.V2_RULE_PATH, "rule_sha256": C.V2_RULE_SHA256,
                "rule_approved_date": C.V2_RULE_APPROVED_DATE,
                "initial_cash": float(self.initial_cash),
                "start_date": self.start_date,
                "initial_build_date": self.initial_build_date,
                "cash_interest_note": C.A_CASH_INTEREST_NOTE,
                "rebalance_dates": sorted(self.rebalance_set),
                "thresholds_from_rule_card": {
                    "entry_score_min": C2.ENTRY_SCORE_MIN,
                    "retain_score_min": C2.RETAIN_SCORE_MIN,
                    "buy_top_n": C2.BUY_TOP_N,
                    "retain_rank_max": C2.RETAIN_RANK_MAX,
                    "max_holdings": C2.MAX_HOLDINGS,
                    "single_weight_cap": C2.SINGLE_WEIGHT_CAP,
                    "industry_weight_cap": C2.INDUSTRY_WEIGHT_CAP,
                    "valuation_weight": C2.VALUATION_WEIGHT,
                    "quality_weight": C2.QUALITY_WEIGHT,
                    "dividend_weight": C2.DIVIDEND_WEIGHT,
                },
            },
        )
