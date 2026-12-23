"""2026-12-24 一次性初始化建仓、A ETF 费用手算、T-1/T 与权重校验测试。"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from paper_trading import config as C  # noqa: E402
from paper_trading.a_leg import ALeg, ASeat  # noqa: E402
from paper_trading.data_a import AMarketData, ASSET_SPECS  # noqa: E402
from paper_trading.v2_leg import V2PaperLeg  # noqa: E402
from stockpassion.value_v2.data import MarketData, StockInfo  # noqa: E402


def _a_data(calendar, *, cheapness_by_date, levels_by_asset):
    levels = {a: {d: 100.0 for d in calendar} for a in ASSET_SPECS}
    for a, m in levels_by_asset.items():
        levels[a].update(m)
    cheap = {}
    for d, vals in cheapness_by_date.items():
        for asset, key in (("hs300", "hs300"), ("zz1000", "zz1000"), ("hongli", "hongli"),
                           ("growth", "growth_dd"), ("cycle", "cycle_pb"), ("bond", "bond")):
            if asset in vals:
                cheap.setdefault(key, {})[d] = vals[asset]
    return AMarketData.from_parts(calendar=calendar, levels=levels, cheapness=cheap,
                                  ma60={a: {d: 1.0 for d in calendar} for a in ASSET_SPECS},
                                  ma99={a: {d: 1.0 for d in calendar} for a in ASSET_SPECS})


def test_a_etf_fees_hand_calculated_buy_and_sell():
    data = _a_data(["2026-12-24"], cheapness_by_date={}, levels_by_asset={})
    leg = ALeg(data, start_date="2026-12-24", initial_budget=50_000_000.0,
               initial_build_date=None)
    seat = ASeat(asset="hs300")
    # 一笔买入：成交金额 100,000 元、价 10 元；佣金 100000*0.03%=30 元（>最低5），印花0，过户0
    # 现金支出=100,030；持仓成本=100,030（含费用）；份额=10,000；均价=10.003
    out = leg._buy("2026-12-24", "2026-12-23", seat, Decimal("100000"), Decimal("10"), "test")
    assert float(out) == pytest.approx(100_030.0)
    assert float(leg.cash) == pytest.approx(50_000_000.0 - 100_030.0)
    assert float(seat.units) == pytest.approx(10_000.0)
    assert float(seat.cost_total) == pytest.approx(100_030.0)
    assert float(seat.avg_cost) == pytest.approx(10.003)
    buy = leg.trades[-1]
    assert buy["amount"] == pytest.approx(100_000.0)
    assert buy["commission"] == pytest.approx(30.0)
    assert buy["stamp"] == 0.0 and buy["transfer"] == 0.0
    assert buy["fees"] == pytest.approx(30.0)
    assert buy["net_amount"] == pytest.approx(100_030.0)

    # 一笔卖出：卖一半 5,000 份、价 12 元；成交金额 60,000；佣金 60,000*0.03%=18；印花0；过户0
    # 净回款=59,982；成本转出=100,030/2=50,015；已实现盈亏=59,982-50,015=9,967
    net = leg._sell("2026-12-24", "2026-12-23", seat, Decimal("0.5"), Decimal("12"), "test")
    assert float(net) == pytest.approx(59_982.0)
    assert float(leg.cash) == pytest.approx(50_000_000.0 - 100_030.0 + 59_982.0)
    sell = leg.trades[-1]
    assert sell["amount"] == pytest.approx(60_000.0)
    assert sell["commission"] == pytest.approx(18.0)
    assert sell["stamp"] == 0.0 and sell["transfer"] == 0.0
    assert sell["fees"] == pytest.approx(18.0)
    assert sell["net_amount"] == pytest.approx(59_982.0)
    assert float(seat.realized_pnl) == pytest.approx(9_967.0)

    # 最低 5 元佣金：成交金额 10,000 元 -> 佣金 max(3,5)=5
    seat2 = ASeat(asset="zz1000")
    leg._buy("2026-12-24", "2026-12-23", seat2, Decimal("10000"), Decimal("10"), "test_min")
    buy2 = leg.trades[-1]
    assert buy2["commission"] == pytest.approx(5.0)
    assert buy2["net_amount"] == pytest.approx(10_005.0)


def test_a_initial_build_below_tier_is_zero_no_error():
    cal = ["2026-12-23", "2026-12-24"]
    cheap = {"2026-12-23": {"hs300": 50, "zz1000": 50, "hongli": 50, "growth": 50,
                            "cycle": 90, "bond": 90}}
    data = _a_data(cal, cheapness_by_date=cheap, levels_by_asset={})
    res = ALeg(data, start_date="2026-12-24", initial_build_date="2026-12-24",
               initial_budget=50_000_000.0).run()
    assert res.trades == []
    assert res.final_positions == []
    assert res.daily[-1]["tier"] == 0
    assert res.daily[-1]["a_cash"] == pytest.approx(50_000_000.0)
    ev = [e for e in res.events if e["type"] == "initial_build"]
    assert len(ev) == 1 and ev[0]["status"] == "no_signal" and ev[0]["triggered_tier"] == 0


def test_a_initial_build_t_minus_1_signal_and_t_close_fill_with_fees():
    cal = ["2026-12-23", "2026-12-24"]
    cheap = {
        "2026-12-23": {"hs300": 35, "zz1000": 35, "hongli": 35, "growth": 35,
                       "cycle": 90, "bond": 90},
        "2026-12-24": {a: 95 for a in ASSET_SPECS},  # T 日变贵不能反过来影响 T-1 信号
    }
    levels = {a: {"2026-12-23": 100.0, "2026-12-24": 110.0} for a in ASSET_SPECS}
    data = _a_data(cal, cheapness_by_date=cheap, levels_by_asset=levels)
    res = ALeg(data, start_date="2026-12-24", initial_build_date="2026-12-24",
               initial_budget=50_000_000.0).run()
    buys = [t for t in res.trades if t["side"] == "BUY"]
    assert len(buys) == 4
    assert {t["date"] for t in buys} == {"2026-12-24"}
    assert {t["signal_date"] for t in buys} == {"2026-12-23"}
    assert all(t["price"] == pytest.approx(110.0) for t in buys)
    assert all(t["amount"] == pytest.approx(5_000_000.0) for t in buys)  # 成交金额
    assert all(t["commission"] == pytest.approx(1_500.0) for t in buys)
    # 每笔现金支出 5,001,500；4 笔后现金 50,000,000 - 20,006,000 = 29,994,000
    assert res.daily[-1]["a_cash"] == pytest.approx(29_994_000.0)
    ev = [e for e in res.events if e["type"] == "initial_build"]
    assert len(ev) == 1 and ev[0]["status"] == "built" and ev[0]["triggered_tier"] == 1


def _v2_data():
    signal_date, trade_date = "2026-12-23", "2026-12-24"
    calendar = [signal_date, trade_date]
    stocks, reports, actions, actions_by_ex, raw = {}, {}, {}, {}, {}
    for i in range(20):
        code = f"{i + 1:06d}.SZ"
        stocks[code] = StockInfo(
            code=code, name=f"股票{i + 1}", board="沪主板", list_date="2010-01-01",
            delist_date=None, status="listed", is_financial=False,
            industry=f"行业{i + 1}", action_status="covered",
        )
        reports[code] = [
            {"report_date": f"{y}-12-31", "report_type": "年报", "notice_date": f"{y + 1}-04-01",
             "effective_date": f"{y + 1}-04-01", "parent_net_profit": 100.0,
             "netcash_operate": 80.0, "total_parent_equity": 1000.0,
             "total_assets": 2000.0, "total_liabilities": 500.0}
            for y in (2022, 2023, 2024)
        ]
        actions[code] = [{"action_type": "cash_dividend", "ex_date": "2026-06-01",
                          "cash_per_share": 0.2}]
        actions_by_ex.setdefault("2026-06-01", []).append((code, actions[code][0]))
        raw[code] = {signal_date: (10.0, 10.0, 1000), trade_date: (10.5, 11.0, 1000)}
    valuation = {signal_date: {
        code: {"close_price": 10.0, "total_shares": 100.0, "total_market_cap": 1000.0,
               "pe_ttm": 10.0, "pb_mrq": 1.0}
        for code in stocks
    }}
    return MarketData(
        stocks=stocks, risk={}, consolidation={}, reports=reports, actions=actions,
        actions_by_ex_date=actions_by_ex, raw=raw, valuation=valuation,
        calendar=calendar, cal_index={d: i for i, d in enumerate(calendar)},
        benchmark_h00300={signal_date: 100.0, trade_date: 100.0},
        benchmark_h00922={signal_date: 100.0, trade_date: 100.0}, exclusions=set(),
    )


def test_v2_initial_build_t_minus_1_signal_t_close_and_weights_cash_sum():
    data = _v2_data()
    res = V2PaperLeg(data, start_date="2026-12-24", initial_build_date="2026-12-24",
                     initial_cash=50_000_000.0).run()
    stats = res.rebalance_stats[0]
    assert stats["kind"] == "initial_build"
    assert stats["signal_date"] == "2026-12-23"
    assert stats["trade_date"] == "2026-12-24"
    # T-1 信号、T 收盘虚拟成交（11*1.001=11.011）
    buys = [t for t in res.trades if t["side"] == "buy"]
    assert len(buys) == 20
    assert {t["date"] for t in buys} == {"2026-12-24"}
    assert all(t["price"] == pytest.approx(11.011) for t in buys)
    # 权重合计=100%，目标现金=0%；实际股票市值+现金=100%
    assert stats["target_total_weight"] == pytest.approx(1.0)
    assert stats["target_total_weight"] + (1 - stats["target_total_weight"]) == pytest.approx(1.0)
    assert stats["actual_stock_weight"] + stats["cash_weight"] == pytest.approx(1.0, abs=1e-9)
    assert stats["actual_stock_weight"] <= 1.0
    assert any(e["type"] == "initial_build" and e["signal_date"] == "2026-12-23"
               for e in res.events)
    assert C.INITIAL_BUILD_DATE == "2026-12-24"
    assert C.V2_FIRST_REBALANCE_DATE == "2026-12-31"
    assert C.A_FIRST_EVAL_DATE == "2027-01-04"
