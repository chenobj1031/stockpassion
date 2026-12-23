"""v2 进攻腿测试：T-1/T、季度调仓、先卖后买、涨停/跌停、成本红利税、两条腿分开记账。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from paper_trading import config as C  # noqa: E402
from paper_trading.a_leg import ALeg  # noqa: E402
from paper_trading.data_a import AMarketData, ASSET_SPECS  # noqa: E402
from paper_trading.v2_leg import V2PaperLeg  # noqa: E402
from stockpassion.value_v2 import config as C2  # noqa: E402
from stockpassion.value_v2.data import MarketData, StockInfo  # noqa: E402


def _report(report_date: str, effective_date: str, *, notice_date: str | None = None,
            profit: float = 100.0, ocf: float = 80.0, equity: float = 1000.0,
            assets: float = 2000.0, liab: float = 500.0) -> dict:
    return {
        "report_date": report_date,
        "report_type": "年报" if report_date.endswith("12-31") else "中报",
        "notice_date": notice_date or effective_date,
        "effective_date": effective_date,
        "parent_net_profit": profit,
        "netcash_operate": ocf,
        "total_parent_equity": equity,
        "total_assets": assets,
        "total_liabilities": liab,
    }


def _annual_series(base_year: int = 2023, count: int = 3) -> list[dict]:
    out = []
    for i in range(count):
        y = base_year + i
        out.append(_report(f"{y}-12-31", f"{y + 1}-04-01", notice_date=f"{y + 1}-03-30"))
    return out


def _stock(code: str, industry: str) -> StockInfo:
    return StockInfo(
        code=code, name=code, board="沪主板", list_date="2010-01-01",
        delist_date=None, status="listed", is_financial=False,
        industry=industry, action_status="covered",
    )


def _build_market(
    n: int = 22,
    *,
    limit_up_code: str | None = None,
    remove_val_at_t2: str | None = None,
    limit_down_at_t2: str | None = None,
    st_code_at_t2: str | None = None,
):
    calendar = [
        "2027-01-04", "2027-03-30", "2027-03-31",
        "2027-04-30", "2027-05-31", "2027-06-29", "2027-06-30", "2027-07-01",
    ]
    raw: dict[str, dict[str, tuple]] = {}
    stocks: dict[str, StockInfo] = {}
    reports: dict[str, list] = {}
    actions: dict[str, list] = {}
    actions_by_ex_date: dict[str, list] = {}
    for i in range(n):
        code = f"{i + 1:06d}.SZ"
        stocks[code] = _stock(code, f"行业{i + 1}")
        reports[code] = _annual_series(2023, 3)
        actions[code] = [{
            "action_type": "cash_dividend", "ex_date": "2027-01-15", "cash_per_share": 0.2,
        }]
        actions_by_ex_date.setdefault("2027-01-15", []).append((code, actions[code][0]))
        bars = {}
        for d in calendar:
            if d == "2027-03-31" and code == limit_up_code:
                bars[d] = (11.0, 11.0, 1000)  # 一字涨停（前收 10 -> 涨停 11）
            elif d == "2027-06-30" and code == limit_down_at_t2:
                bars[d] = (9.0, 9.0, 1000)    # 一字跌停（前收 10 -> 跌停 9）
            else:
                bars[d] = (10.0, 10.0, 1000)
        raw[code] = bars

    valuation = {"2027-03-30": {}, "2027-06-29": {}}
    for i in range(n):
        code = f"{i + 1:06d}.SZ"
        row = {"close_price": 10.0, "total_shares": 100.0,
               "total_market_cap": 1000.0, "pe_ttm": 10.0, "pb_mrq": 1.0}
        valuation["2027-03-30"][code] = row
        if code != remove_val_at_t2:
            valuation["2027-06-29"][code] = row
    bench300 = {d: 100.0 + idx * 0.1 for idx, d in enumerate(calendar)}
    bench922 = {d: 100.0 + idx * 0.2 for idx, d in enumerate(calendar)}
    risk = {}
    if st_code_at_t2:
        risk[st_code_at_t2] = [{"start_date": "2027-06-01", "end_date": None, "type": "ST"}]
    return MarketData(
        stocks=stocks, risk=risk, consolidation={}, reports=reports, actions=actions,
        actions_by_ex_date=actions_by_ex_date, raw=raw, valuation=valuation,
        calendar=calendar, cal_index={d: i for i, d in enumerate(calendar)},
        benchmark_h00300=bench300, benchmark_h00922=bench922, exclusions=set(),
    )


def test_v2_initial_50m_empty_and_first_rebalance_20270331_quarter_end():
    data = _build_market(22)
    leg = V2PaperLeg(data, start_date="2027-01-04", initial_cash=50_000_000.0)
    res = leg.run()
    assert res.initial_cash == 50_000_000.0
    assert res.daily[0]["date"] == "2027-01-04"
    assert res.daily[0]["equity"] == 50_000_000.0 and res.daily[0]["holdings"] == 0
    # 首个调仓日 2027-03-31，信号日 T-1=2027-03-30；2027-01-04 与 3/30 不得成交
    assert res.rebalance_stats[0]["trade_date"] == "2027-03-31"
    assert res.rebalance_stats[0]["signal_date"] == "2027-03-30"
    first_day_trades = [t for t in res.trades if t["date"] == "2027-03-31"]
    assert first_day_trades and all(t["side"] == "buy" for t in first_day_trades)
    assert not any(t["date"] in ("2027-01-04", "2027-03-30", "2027-04-30", "2027-05-31")
                   for t in res.trades)
    assert all(r["trade_date"] in ("2027-03-31", "2027-06-30") for r in res.rebalance_stats)
    assert len(res.rebalance_stats) == 2
    # 22 只等权，单票 <= 5% 硬顶；买入为 100 股整数倍
    buys = [t for t in res.trades if t["date"] == "2027-03-31"]
    assert len(buys) == 22
    assert all(t["shares"] % 100 == 0 for t in buys)
    st = res.rebalance_stats[0]
    assert st["target_weight"] == pytest.approx(1 / 22, abs=1e-9)
    assert st["target_weight"] <= C2.SINGLE_WEIGHT_CAP + 1e-12
    assert st["actual_holdings"] == 22
    assert st["signal_date"] == "2027-03-30"


def test_v2_limit_up_buy_blocked_and_not_chased():
    data = _build_market(22, limit_up_code="000001.SZ")
    res = V2PaperLeg(data, start_date="2027-01-04", initial_cash=50_000_000.0).run()
    buys = [t for t in res.trades if t["date"] == "2027-03-31"]
    assert len(buys) == 21
    assert not any(t["code"] == "000001.SZ" for t in buys)
    assert any(e["type"] == "buy_blocked" and e["code"] == "000001.SZ"
               for e in res.events)
    # 不顺延追买：T1 之后的非调仓日不买入该标的（下一调仓日 T2 才可重新入选）
    reb_dates = {r["trade_date"] for r in res.rebalance_stats}
    assert not any(t["code"] == "000001.SZ" and t["side"] == "buy"
                   and t["date"] not in reb_dates for t in res.trades)


def test_v2_sell_before_buy_and_proceeds_fund_buys():
    data = _build_market(22, remove_val_at_t2="000001.SZ")
    res = V2PaperLeg(data, start_date="2027-01-04", initial_cash=50_000_000.0).run()
    t2 = [t for t in res.trades if t["date"] == "2027-06-30"]
    sells = [t for t in t2 if t["side"] == "sell"]
    buys = [t for t in t2 if t["side"] == "buy"]
    assert any(t["code"] == "000001.SZ" for t in sells)
    assert sells and buys
    # 先卖后买：所有卖单排在所有买单之前；同一标的不同时买卖
    sides = [t["side"] for t in t2]
    last_sell = max(i for i, s in enumerate(sides) if s == "sell")
    first_buy = min(i for i, s in enumerate(sides) if s == "buy")
    assert last_sell < first_buy
    sell_codes = {t["code"] for t in sells}
    buy_codes = {t["code"] for t in buys}
    assert not (sell_codes & buy_codes)
    # 买单金额超过 T2 前现金，说明买盘依赖先卖回款
    row_prev = next(r for r in res.daily if r["date"] == "2027-06-29")
    sell_amt = sum(t["amount"] for t in sells)
    buy_amt = sum(t["amount"] for t in buys)
    assert buy_amt > row_prev["cash"] - 1.0
    assert buy_amt <= row_prev["cash"] + sell_amt + 1.0


def test_v2_limit_down_sell_deferred_to_next_tradable_close():
    data = _build_market(22, remove_val_at_t2="000001.SZ",
                         limit_down_at_t2="000001.SZ")
    res = V2PaperLeg(data, start_date="2027-01-04", initial_cash=50_000_000.0).run()
    t2_sells = [t for t in res.trades if t["date"] == "2027-06-30" and t["side"] == "sell"]
    assert not any(t["code"] == "000001.SZ" for t in t2_sells)
    assert any(e["type"] == "sell_blocked" and e["code"] == "000001.SZ"
               and e["date"] == "2027-06-30" for e in res.events)
    deferred = [t for t in res.trades if t["date"] == "2027-07-01"
                and t["code"] == "000001.SZ" and t["side"] == "sell"]
    assert len(deferred) == 1
    assert deferred[0]["reason"].startswith("R2-52")


def test_v2_sell_rule_r2_53_st_sold_at_next_rebalance_close():
    data = _build_market(22, st_code_at_t2="000002.SZ")
    res = V2PaperLeg(data, start_date="2027-01-04", initial_cash=50_000_000.0).run()
    # 2027-06-29 信号日已处于 ST -> 2027-06-30 调仓日收盘全额卖出（R2-53）
    sells = [t for t in res.trades if t["date"] == "2027-06-30"
             and t["code"] == "000002.SZ" and t["side"] == "sell"]
    assert len(sells) == 1
    assert sells[0]["reason"] == "R2-53"
    # 不会在 T-1 信号日提前成交
    assert not any(t["date"] == "2027-06-29" and t["code"] == "000002.SZ" for t in res.trades)


def test_v2_costs_dividend_tax_fifo_stamp_transfer_and_slippage():
    cal = ["2027-01-04", "2027-01-10", "2027-01-20"]
    raw = {"000001.SZ": {d: (10.0, 12.0 if d == "2027-01-20" else 10.0, 1000) for d in cal}}
    data = MarketData(
        stocks={"000001.SZ": _stock("000001.SZ", "机械")}, risk={}, consolidation={},
        reports={}, actions={}, actions_by_ex_date={
            "2027-01-10": [("000001.SZ", {
                "action_type": "cash_dividend", "cash_per_share": 1.0})],
        },
        raw=raw, valuation={}, calendar=cal,
        cal_index={d: i for i, d in enumerate(cal)},
        benchmark_h00300={d: 100.0 for d in cal},
        benchmark_h00922={d: 100.0 for d in cal}, exclusions=set(),
    )
    eng = V2PaperLeg(data, start_date="2027-01-04", initial_cash=50_000_000.0)
    from decimal import Decimal
    # 2027 年适用：佣金 0.025% 最低 5 元；过户费 0.001%；印花税卖出 0.05%
    comm, trans, stamp = eng._fees(Decimal("10000"), "buy", "2027-01-04")
    assert float(comm) == pytest.approx(5.0)
    assert float(trans) == pytest.approx(0.10)
    assert float(stamp) == 0.0
    comm, trans, stamp = eng._fees(Decimal("100000"), "sell", "2027-01-04")
    assert float(comm) == pytest.approx(25.0)
    assert float(trans) == pytest.approx(1.0)
    assert float(stamp) == pytest.approx(50.0)
    assert eng._exec_price(10.0, "buy") == Decimal("10.0100")
    assert eng._exec_price(10.0, "sell") == Decimal("9.9900")
    assert eng._dividend_tax_rate("2027-01-04", "2027-01-20") == 0.20
    assert eng._dividend_tax_rate("2027-01-04", "2027-06-01") == 0.10
    assert eng._dividend_tax_rate("2027-01-04", "2028-02-01") == 0.0

    assert eng._try_buy("000001.SZ", 1000, "2027-01-04", 10.0, "test") == 1000
    assert float(eng.cash) == pytest.approx(50_000_000 - 10010.0 - 5.0 - 0.10)
    eng._apply_actions("2027-01-10")
    assert float(eng.cash) == pytest.approx(50_000_000 - 10015.10 + 1000.0)
    filled, _ = eng._try_sell("000001.SZ", 500, "2027-01-20", 10.0, "test")
    assert filled == 500
    trade = eng.trades[-1]
    assert trade["dividend_tax"] == pytest.approx(100.0)  # 500*1.0*20%
    assert trade["stamp"] == pytest.approx(trade["amount"] * 0.0005, abs=0.02)


def test_two_legs_separate_ledgers_no_cross_funding():
    # v2 腿：5,000 万，只买股票
    v2_data = _build_market(22)
    v2_res = V2PaperLeg(v2_data, start_date="2027-01-04", initial_cash=50_000_000.0).run()
    # A 腿：5,000 万，只买 6 个指数品种
    cal = ["2026-12-31", "2027-01-04", "2027-01-05"]
    levels = {a: {d: 100.0 for d in cal} for a in ASSET_SPECS}
    cheap = {}
    for d in cal:
        for asset, key in (("hs300", "hs300"), ("zz1000", "zz1000"), ("hongli", "hongli"),
                           ("growth", "growth_dd"), ("cycle", "cycle_pb"), ("bond", "bond")):
            cheap.setdefault(key, {})[d] = 35.0 if asset in ("hs300", "zz1000", "hongli", "growth") else 90.0
    a_data = AMarketData.from_parts(calendar=cal, levels=levels, cheapness=cheap,
                                    ma60={}, ma99={})
    a_res = ALeg(a_data, start_date="2027-01-04", initial_budget=50_000_000.0).run()
    assert v2_res.initial_cash + a_res.initial_budget == 100_000_000.0
    # 账本隔离：交易标的、现金、净值互不重叠
    assert {t["code"] for t in v2_res.trades} and all(t["code"].endswith(".SZ") for t in v2_res.trades)
    assert {t["asset"] for t in a_res.trades} <= set(ASSET_SPECS)
    assert v2_res.daily[0]["equity"] == 50_000_000.0
    assert a_res.daily[0]["a_budget"] == pytest.approx(49_994_000.0)  # 建仓佣金 4×1,500
    total0 = v2_res.daily[0]["equity"] + a_res.daily[0]["a_budget"]
    assert total0 == pytest.approx(99_994_000.0)  # A 腿 4×1,500 佣金计入现金
    # 合并总资产 = 两腿各自账本之和（不互相补钱）
    last_v2 = v2_res.daily[-1]["equity"]
    last_a = a_res.daily[-1]["a_budget"]
    assert last_v2 <= 50_000_000.0 + 1e-6  # 只有交易成本，无跨腿注入
    assert last_a <= 50_000_000.0 and last_a > 49_900_000.0
    assert last_v2 + last_a < 100_000_000.0 + 1e-6
