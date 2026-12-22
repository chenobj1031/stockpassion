"""价投 v2 引擎与规则测试（合成数据 + 真实排除名单；不跑全市场）。"""

from __future__ import annotations

import csv
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from stockpassion.value_v2 import config as C  # noqa: E402
from stockpassion.value_v2 import rules  # noqa: E402
from stockpassion.value_v2.acceptance import evaluate_acceptance  # noqa: E402
from stockpassion.value_v2.data import (  # noqa: E402
    ConsolidationEvent, MarketData, StockInfo, load_v2_market_data,
)
from stockpassion.value_v2.engine import (  # noqa: E402
    Lot, Position, V2BacktestEngine, default_rolling_segments, held_months,
    run_v2_backtest,
)
from stockpassion.value_v2.report import build_v2_report  # noqa: E402


# ---------- 辅助 ----------


def _report(report_date: str, effective_date: str, *, notice_date: str | None = None,
            profit: float = 100.0, ocf: float = 80.0, equity: float = 1000.0,
            assets: float = 2000.0, liab: float = 500.0,
            report_type: str | None = None) -> dict:
    return {
        "report_date": report_date,
        "report_type": report_type or ("年报" if report_date.endswith("12-31") else "中报"),
        "notice_date": notice_date or effective_date,
        "effective_date": effective_date,
        "parent_net_profit": profit,
        "netcash_operate": ocf,
        "total_parent_equity": equity,
        "total_assets": assets,
        "total_liabilities": liab,
    }


def _annual_series(base_year: int = 2017, count: int = 3) -> list[dict]:
    out = []
    for i in range(count):
        y = base_year + i
        out.append(_report(f"{y}-12-31", f"{y + 1}-04-01", notice_date=f"{y + 1}-03-30"))
    return out


def _stock(code: str, industry: str = "机械", **kw) -> StockInfo:
    return StockInfo(
        code=code, name=code, board=kw.get("board", "沪主板"),
        list_date=kw.get("list_date", "2010-01-01"),
        delist_date=kw.get("delist_date"), status=kw.get("status", "listed"),
        is_financial=kw.get("is_financial", False),
        industry=industry, action_status=kw.get("action_status", "covered"),
    )


def _minimal_data(
    *, calendar: list[str], stocks: dict[str, StockInfo],
    raw: dict[str, dict[str, tuple]], actions_by_ex_date: dict | None = None,
    actions: dict | None = None, reports: dict | None = None,
    risk: dict | None = None, consolidation: dict | None = None,
    valuation: dict | None = None, exclusions: set[str] | None = None,
    benchmark: dict[str, float] | None = None,
) -> MarketData:
    bench = benchmark or {d: 100.0 for d in calendar}
    return MarketData(
        stocks=stocks, risk=risk or {}, consolidation=consolidation or {},
        reports=reports or {}, actions=actions or {},
        actions_by_ex_date=actions_by_ex_date or {}, raw=raw,
        valuation=valuation or {}, calendar=calendar,
        cal_index={d: i for i, d in enumerate(calendar)},
        benchmark_h00300=bench, benchmark_h00922=bench,
        exclusions=exclusions or set(),
    )


def _fund_good() -> dict:
    return {
        "valid": True, "latest_report_date": "2019-12-31", "latest_kind": "annual",
        "latest_fields_ok": True, "missing_reason": None,
        "ttm_profit": 100.0, "latest_equity": 1000.0,
        "latest_assets": 2000.0, "latest_liabilities": 500.0, "debt_ratio": 0.25,
        "roe_ttm": 0.10, "last3_ok": True, "cum_profit": 300.0, "cum_ocf": 240.0,
        "cash_conversion": 0.8, "last_two_annual_profits": [100.0, 100.0],
        "dividend_missing": False, "div_ttm": 0.2, "div_years": 2,
        "div_3y": 0.4, "p_ratio": 0.1333, "c_ratio": 0.8,
        "sustainability_score": 100.0, "div_yield": 0.02,
    }


def test_config_rule_card_sha_matches_file():
    import hashlib
    actual = hashlib.sha256((ROOT / "rules" / "value_investing_v2.md").read_bytes()).hexdigest()
    assert actual == C.RULE_CARD_SHA256


# ---------- 排除名单 ----------


def test_v2_exclusions_csv_matches_union_and_disclosure():
    events = json.loads((ROOT / "docs" / "v2_data" / "delisted_events_v1.json").read_text(encoding="utf-8"))
    st_no = {r["code"] for r in events["st_supplement"]["rows"] if r["status"] == "no_announcement_found"}
    cons_no = {r["code"] for r in events["delist_consolidation"]["rows"]
               if r["status"] == "no_announcement_found"}
    with (ROOT / "v2_exclusions.csv").open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert list(rows[0].keys()) == ["代码", "类别", "原因", "公告/证据"]
    assert len(rows) == C.EXCLUSION_UNION_COUNT == 19
    assert {r["代码"] for r in rows} == st_no | cons_no
    cats = {}
    for r in rows:
        cats[r["类别"]] = cats.get(r["类别"], 0) + 1
        assert r["原因"] and r["公告/证据"]
    assert cats == {
        "ST历史查不到+退市整理期查不到": 5,
        "退市整理期查不到": 4,
        "ST历史查不到": 10,
    }
    assert round(12 / 5438 * 100, 2) == 0.22


# ---------- 规则纯函数 ----------


def test_fundamentals_pit_ttm_dividends_and_sustainability():
    reports = [
        _report("2017-12-31", "2018-04-01", notice_date="2018-03-30", profit=100, ocf=80),
        _report("2018-12-31", "2019-04-01", notice_date="2019-03-30", profit=100, ocf=80),
        _report("2019-12-31", "2020-04-01", notice_date="2020-03-30", profit=100, ocf=80),
        _report("2019-06-30", "2019-08-30", notice_date="2019-08-29", profit=50),
        _report("2020-06-30", "2020-08-31", notice_date="2020-08-28", profit=60),
        # 信号日当天公告（effective 次日）不可用
        _report("2020-06-30", "2020-09-02", notice_date="2020-09-01", profit=999),
    ]
    actions = [
        {"action_type": "cash_dividend", "ex_date": "2018-06-01", "cash_per_share": 0.2},
        {"action_type": "cash_dividend", "ex_date": "2019-06-01", "cash_per_share": 0.2},
        {"action_type": "cash_dividend", "ex_date": "2020-06-01", "cash_per_share": 0.2},
    ]
    fund = rules.build_fundamentals(reports, actions, "2020-09-01", action_status="covered")
    assert fund["valid"] and fund["latest_report_date"] == "2020-06-30"
    # TTM = 2019 年报 100 + 2020 中报 60 - 2019 中报 50
    assert fund["ttm_profit"] == pytest.approx(110.0)
    assert fund["roe_ttm"] == pytest.approx(0.11)
    assert fund["cum_profit"] == pytest.approx(300.0)
    assert fund["cash_conversion"] == pytest.approx(0.8)
    assert fund["div_ttm"] == pytest.approx(0.2)
    assert fund["div_years"] == 2  # 2017/2018/2019 三个完整自然年，2018/2019 有分红
    fund = rules.attach_dividend_yield(fund, 10.0, 100.0)
    assert fund["div_yield"] == pytest.approx(0.02)
    assert fund["p_ratio"] == pytest.approx(0.4 * 100 / 300)
    assert fund["sustainability_score"] == 100.0  # 0<P<=0.7 且 C>=0.8

    # R2-31 查表
    assert rules.sustainability_score(100, None, 1.0) == 0.0
    assert rules.sustainability_score(100, 0.0, 1.0) == 0.0
    assert rules.sustainability_score(100, 0.8, 0.1) == 30.0
    assert rules.sustainability_score(100, 0.5, 0.79) == 60.0
    assert rules.sustainability_score(100, 0.5, 0.8) == 100.0
    assert rules.sustainability_score(-1, 0.5, 0.8) == 0.0


def test_latest_interim_missing_fields_not_eligible_but_later_report_recovers():
    reports = _annual_series(2017, 3) + [
        _report("2020-06-30", "2020-08-31", profit=60, equity=None, assets=None, liab=None),
    ]
    # 中报缺资产负债表字段
    fund_bad = rules.build_fundamentals(reports, [], "2020-09-01", action_status="covered")
    assert fund_bad["latest_fields_ok"] is False
    elig = rules.check_eligibility(
        code="000001.SZ", stock={"status": "listed", "list_date": "2010-01-01",
                                 "delist_date": None, "is_financial": False},
        signal_day="2020-09-01",
        valuation_row={"close_price": 10, "total_shares": 100},
        fund=fund_bad, risk_intervals=[], consolidation_event=None, exclusions=set())
    assert not elig["eligible"]
    # 后续完整年报生效后恢复
    reports2 = reports + [
        _report("2020-12-31", "2021-04-01", profit=120, ocf=90, equity=1100, assets=2200, liab=500),
    ]
    fund_ok = rules.build_fundamentals(reports2, [], "2021-05-01", action_status="covered")
    elig2 = rules.check_eligibility(
        code="000001.SZ", stock={"status": "listed", "list_date": "2010-01-01",
                                 "delist_date": None, "is_financial": False},
        signal_day="2021-05-01",
        valuation_row={"close_price": 10, "total_shares": 100},
        fund=fund_ok, risk_intervals=[], consolidation_event=None, exclusions=set())
    assert elig2["eligible"]


def test_eligibility_exclusions_and_hard_threshold_boundaries():
    fund = _fund_good()
    stock = {"status": "listed", "list_date": "2010-01-01", "delist_date": None, "is_financial": False}
    val = {"close_price": 10.0, "total_shares": 100.0}
    base = rules.check_eligibility(
        code="000001.SZ", stock=stock, signal_day="2021-03-30", valuation_row=val,
        fund=fund, risk_intervals=[], consolidation_event=None, exclusions=set())
    assert base["eligible"] and base["pe_ttm"] == pytest.approx(10.0)
    assert base["pb"] == pytest.approx(1.0)

    _unset = object()

    def reason(code="000001.SZ", stock_=None, val_=_unset, fund_=None, risk_=None, cons_=None, excl=None):
        return rules.check_eligibility(
            code=code, stock=stock_ if stock_ is not None else stock, signal_day="2021-03-30",
            valuation_row=val if val_ is _unset else val_,
            fund=fund_ if fund_ is not None else fund,
            risk_intervals=risk_ or [], consolidation_event=cons_,
            exclusions=excl or set())["reason"]

    assert "19 只排除" in reason(excl={"000001.SZ"})
    assert "ST" in reason(risk_=[{"start_date": "2021-01-01", "end_date": None, "type": "*ST"}])
    assert "退市整理期" in reason(cons_={"effective_date": "2021-03-01", "delist_date": "2021-06-01"})
    assert "金融" in reason(stock_={**stock, "is_financial": True})
    assert "36" in reason(stock_={**stock, "list_date": "2019-01-01"})
    assert "PE/PB" in reason(fund_={**fund, "ttm_profit": -1.0})
    assert "估值" in reason(val_=None)
    assert "总股本" in reason(val_={"close_price": 10.0, "total_shares": 0})

    good = {"pe_ttm": 10.0, "pb": 1.0}
    hard = rules.hard_thresholds({**fund, "div_yield": 0.015}, good)
    assert hard["hard_pass"]
    assert not rules.hard_thresholds({**fund, "div_yield": 0.0149}, good)["G1"]
    assert not rules.hard_thresholds({**fund, "roe_ttm": 0.0799}, good)["G2"]
    assert not rules.hard_thresholds({**fund, "cash_conversion": 0.5999}, good)["G3"]
    assert not rules.hard_thresholds({**fund, "cum_profit": 0.0}, good)["G3"]
    assert not rules.hard_thresholds(fund, {"pe_ttm": 25.01, "pb": 1.0})["G4"]
    assert not rules.hard_thresholds(fund, {"pe_ttm": 10.0, "pb": 4.01})["G4"]
    assert not rules.hard_thresholds(fund, {"pe_ttm": 0.0, "pb": 1.0})["G4"]


def test_score_pool_percentiles_weights_and_tie_break():
    items = [
        {"code": "000001.SZ", "ep": 0.10, "bp": 1.0, "roe_ttm": 0.10,
         "cash_conversion": 0.8, "cum_profit": 100, "debt_ratio": 0.20,
         "div_yield": 0.02, "div_years": 2, "sustainability_score": 100.0,
         "list_date": "2010-01-01"},
        {"code": "000002.SZ", "ep": 0.20, "bp": 2.0, "roe_ttm": 0.20,
         "cash_conversion": 0.9, "cum_profit": 100, "debt_ratio": 0.50,
         "div_yield": 0.04, "div_years": 3, "sustainability_score": 60.0,
         "list_date": "2011-01-01"},
        {"code": "000003.SZ", "ep": 0.15, "bp": 1.5, "roe_ttm": 0.15,
         "cash_conversion": -0.2, "cum_profit": -10, "debt_ratio": 0.80,
         "div_yield": 0.03, "div_years": 1, "sustainability_score": 0.0,
         "list_date": "2012-01-01"},
    ]
    scored = rules.score_pool(items)
    by = {r["code"]: r for r in scored}
    assert by["000002.SZ"]["scores"]["ep"] == pytest.approx(100.0)
    assert by["000001.SZ"]["scores"]["ep"] == pytest.approx(100.0 / 3)
    # 低杠杆反向百分位：0.20 最低 → 100；0.80 最高 → 33.33
    assert by["000001.SZ"]["scores"]["leverage"] == pytest.approx(100.0)
    assert by["000003.SZ"]["scores"]["leverage"] == pytest.approx(100.0 / 3)
    # 累计归母净利 <= 0 → 现金含量记 0 分
    assert by["000003.SZ"]["scores"]["cash"] == 0.0
    # 权重：S = .4*估值 + .3*质量 + .3*红利
    for r in scored:
        s = r["scores"]
        val = 0.5 * s["ep"] + 0.5 * s["bp"]
        q = 0.5 * s["roe"] + 0.3 * s["cash"] + 0.2 * s["leverage"]
        d = 0.6 * s["yield"] + 0.2 * s["years"] + 0.2 * s["sustainability"]
        assert r["score"] == pytest.approx(0.4 * val + 0.3 * q + 0.3 * d)
    # 并列：股息率高的排前
    tie = [
        {"code": "000002.SZ", "score": 70.0, "div_yield": 0.02, "roe_ttm": 0.1,
         "list_date": "2010-01-01"},
        {"code": "000001.SZ", "score": 70.0, "div_yield": 0.03, "roe_ttm": 0.1,
         "list_date": "2010-01-01"},
        {"code": "000003.SZ", "score": 70.0, "div_yield": 0.03, "roe_ttm": 0.2,
         "list_date": "2010-01-01"},
    ]
    ranked = rules.rank_candidates(tie)
    assert [r["code"] for r in ranked] == ["000003.SZ", "000001.SZ", "000002.SZ"]


def test_sell_triggers_r2_51_to_54():
    base = _fund_good()
    kwargs = dict(fund=base, pe=10.0, pb=1.0, div_yield=0.02, rank=10, score=70.0,
                  eligible=True, hard_pass=True, held_months=6, st_flag=False)
    assert not rules.evaluate_sell_triggers(**kwargs)["sell"]
    assert "R2-53" in rules.evaluate_sell_triggers(**{**kwargs, "st_flag": True})["reasons"]
    assert "R2-53" in rules.evaluate_sell_triggers(
        **{**kwargs, "logic_event_types": ["audit_qualified"]})["reasons"]
    assert "R2-54_force_5y" in rules.evaluate_sell_triggers(**{**kwargs, "held_months": 60})["reasons"]
    assert "R2-54_review_12m" in rules.evaluate_sell_triggers(
        **{**kwargs, "held_months": 12, "score": 58.0})["reasons"]
    assert "R2-51_roe" in rules.evaluate_sell_triggers(
        **{**kwargs, "fund": {**base, "roe_ttm": 0.04}})["reasons"]
    assert "R2-51_debt" in rules.evaluate_sell_triggers(
        **{**kwargs, "fund": {**base, "debt_ratio": 0.71}})["reasons"]
    assert "R2-51_cash" in rules.evaluate_sell_triggers(
        **{**kwargs, "fund": {**base, "cash_conversion": 0.29}})["reasons"]
    assert "R2-51_cash" in rules.evaluate_sell_triggers(
        **{**kwargs, "fund": {**base, "cum_profit": -1.0, "cash_conversion": None}})["reasons"]
    assert "R2-51_no_dividend" in rules.evaluate_sell_triggers(
        **{**kwargs, "fund": {**base, "div_ttm": 0.0}})["reasons"]
    assert "R2-51_two_year_loss" in rules.evaluate_sell_triggers(
        **{**kwargs, "fund": {**base, "last_two_annual_profits": [-1.0, -2.0]}})["reasons"]
    assert "R2-52_pe" in rules.evaluate_sell_triggers(**{**kwargs, "pe": 31.0})["reasons"]
    assert "R2-52_pb" in rules.evaluate_sell_triggers(**{**kwargs, "pb": 5.1})["reasons"]
    assert "R2-52_yield" in rules.evaluate_sell_triggers(**{**kwargs, "div_yield": 0.009})["reasons"]
    assert "R2-52_rank_score" in rules.evaluate_sell_triggers(**{**kwargs, "rank": 51})["reasons"]
    assert "R2-52_threshold" in rules.evaluate_sell_triggers(**{**kwargs, "hard_pass": False})["reasons"]


# ---------- 成本/红利税/公司行为/退市 ----------


def test_costs_transfer_fee_stamp_duty_and_slippage():
    data = _minimal_data(calendar=["2021-01-04"], stocks={"000001.SZ": _stock("000001.SZ")}, raw={})
    eng = V2BacktestEngine(data)
    from decimal import Decimal
    # 2021-01-04：过户费 0.002% 双向，印花税卖出 0.1%
    comm, trans, stamp = eng._fees(Decimal("10000"), "buy", "2021-01-04")
    assert float(comm) == pytest.approx(5.0)  # 2.5 低于最低 5 元
    assert float(trans) == pytest.approx(0.20)  # 10000 * 0.002%
    assert float(stamp) == 0.0
    comm, trans, stamp = eng._fees(Decimal("100000"), "sell", "2022-04-28")
    assert float(comm) == pytest.approx(25.0)
    assert float(trans) == pytest.approx(2.0)   # 0.002%
    assert float(stamp) == pytest.approx(100.0)  # 0.1%
    comm, trans, stamp = eng._fees(Decimal("100000"), "sell", "2022-04-29")
    assert float(trans) == pytest.approx(1.0)   # 0.001%
    comm, trans, stamp = eng._fees(Decimal("100000"), "sell", "2023-08-28")
    assert float(stamp) == pytest.approx(50.0)  # 0.05%
    assert eng._exec_price(10.0, "buy") == Decimal("10.0100")
    assert eng._exec_price(10.0, "sell") == Decimal("9.9900")


def test_dividend_tax_fifo_and_share_actions():
    cal = ["2021-01-04", "2021-01-10", "2021-01-20", "2021-06-01"]
    raw = {"000001.SZ": {d: (10.0, 12.0 if d == "2021-01-20" else 10.0, 1000) for d in cal}}
    data = _minimal_data(
        calendar=cal, stocks={"000001.SZ": _stock("000001.SZ")}, raw=raw,
        actions_by_ex_date={
            "2021-01-10": [("000001.SZ", {
                "action_type": "cash_dividend", "cash_per_share": 1.0})],
        },
    )
    eng = V2BacktestEngine(data)
    assert eng._try_buy("000001.SZ", 1000, "2021-01-04", 10.0, "test") == 1000
    # 买入价 10*1.001=10.01，佣金 min 5，过户费 10010*0.00002=0.20
    assert float(eng.cash) == pytest.approx(1_000_000 - 10010.0 - 5.0 - 0.20)
    eng._apply_actions("2021-01-10")
    assert float(eng.cash) == pytest.approx(1_000_000 - 10015.20 + 1000.0)
    assert eng.positions["000001.SZ"].lots[0].dividend_per_share == pytest.approx(1.0)
    # 持有 <=1 个月卖出：红利税 20%
    filled, _ = eng._try_sell("000001.SZ", 500, "2021-01-20", 10.0, "test")
    assert filled == 500
    sell_trade = eng.trades[-1]
    assert sell_trade["dividend_tax"] == pytest.approx(100.0)  # 500*1.0*20%
    assert sell_trade["amount"] == pytest.approx(500 * 12.0 * 0.999, abs=0.01)
    assert sell_trade["stamp"] == pytest.approx(sell_trade["amount"] * 0.001, abs=0.02)
    # 持有 1 个月~1 年：10%
    assert eng._dividend_tax_rate("2021-01-04", "2021-06-01") == 0.10
    assert eng._dividend_tax_rate("2021-01-04", "2022-01-05") == 0.0
    # 送转股调股数；重整计划转增不调股数
    pos = eng.positions["000001.SZ"]
    before = pos.shares
    eng._apply_actions("2021-06-01")
    # 无 action 当日，不变化
    assert pos.shares == before
    data.actions_by_ex_date["2021-06-01"] = [
        ("000001.SZ", {"action_type": "bonus_share", "share_ratio": 0.5,
                       "description": "年度送转"}),
        ("000001.SZ", {"action_type": "transfer_share", "share_ratio": 1.0,
                       "description": "重整计划资本公积金转增股本"}),
    ]
    eng._apply_actions("2021-06-01")
    assert pos.shares == before + int(before * 0.5)


def test_limit_up_buy_block_and_consolidation_delist_handling():
    cal = ["2021-03-31", "2021-04-01", "2021-04-02", "2021-04-06"]
    raw = {
        "000001.SZ": {
            "2021-03-31": (10.0, 10.0, 1000),
            "2021-04-01": (10.0, 10.0, 1000),
            "2021-04-02": (10.0, 10.0, 1000),
            "2021-04-06": (10.0, 10.0, 1000),
        },
        "000002.SZ": {
            "2021-03-31": (10.0, 10.0, 1000),
            "2021-04-01": (10.0, 10.0, 1000),
            # 一字涨停：开盘价=涨停价 11
            "2021-04-02": (11.0, 11.0, 1000),
        },
        "000003.SZ": {
            "2021-03-31": (10.0, 10.0, 1000),
            "2021-04-01": (10.0, 10.0, 1000),
            # 一字跌停：开盘价=跌停价 9
            "2021-04-02": (9.0, 9.0, 1000),
            "2021-04-06": (10.0, 10.0, 1000),
        },
    }
    stocks = {
        "000001.SZ": _stock("000001.SZ"),
        "000002.SZ": _stock("000002.SZ"),
        "000003.SZ": _stock("000003.SZ"),
    }
    cons = {"000003.SZ": ConsolidationEvent(
        code="000003.SZ", status="entered", announcement_date="2021-04-01",
        effective_date="2021-04-02", start_date="2021-04-06", end_date="2021-04-20",
        actual_last_trade_date="2021-04-20", delist_date="2021-04-22")}
    data = _minimal_data(calendar=cal, stocks=stocks, raw=raw, consolidation=cons)
    eng = V2BacktestEngine(data)
    # 一字涨停不买
    assert eng._try_buy("000002.SZ", 1000, "2021-04-02", 10.0, "test") == 0
    assert any(e["type"] == "buy_blocked" and e["code"] == "000002.SZ" for e in eng.events)
    # 退市整理期：一字跌停顺延，下一可成交日收盘卖出
    assert eng._try_buy("000003.SZ", 1000, "2021-03-31", 10.0, "test") == 1000
    eng._check_held_events("2021-04-02", {"000003.SZ": 10.0})
    assert "000003.SZ" in eng.positions
    assert eng.positions["000003.SZ"].pending_sell_reason == "R2-55"
    eng._process_pending_sells("2021-04-06", {"000003.SZ": 10.0})
    assert "000003.SZ" not in eng.positions
    assert eng.trades[-1]["reason"] == "R2-55"
    # 退市日仍未卖出按 0 计值
    eng2 = V2BacktestEngine(_minimal_data(
        calendar=cal, stocks={"000001.SZ": _stock("000001.SZ", delist_date="2021-04-02")},
        raw={"000001.SZ": raw["000001.SZ"]}))
    assert eng2._try_buy("000001.SZ", 1000, "2021-03-31", 10.0, "test") == 1000
    eng2._check_held_events("2021-04-02", {"000001.SZ": 10.0})
    assert "000001.SZ" not in eng2.positions
    assert any(e["type"] == "delist_writeoff" for e in eng2.events)


# ---------- 引擎集成 ----------


def _build_synthetic_market(n_stocks: int = 20, industries: dict[str, str] | None = None,
                            limit_up_code: str | None = None) -> MarketData:
    calendar = ["2021-01-04", "2021-03-30", "2021-03-31", "2021-04-01"]
    industries = industries or {}
    stocks = {}
    reports = {}
    actions = {}
    actions_by_ex_date: dict[str, list] = {}
    raw = {}
    valuation = {"2021-03-30": {}}
    for i in range(n_stocks):
        code = f"{i + 1:06d}.SZ"
        ind = industries.get(code, "机械")
        stocks[code] = _stock(code, industry=ind)
        reports[code] = _annual_series(2017, 3)
        actions[code] = [{
            "action_type": "cash_dividend", "ex_date": "2020-06-01",
            "cash_per_share": 0.2,
        }]
        actions_by_ex_date.setdefault("2020-06-01", []).append((code, actions[code][0]))
        raw[code] = {
            "2021-03-30": (10.0, 10.0, 1000),
            "2021-03-31": ((11.0, 11.0, 1000) if code == limit_up_code else (10.0, 10.0, 1000)),
            "2021-04-01": (10.0, 10.0, 1000),
        }
        valuation["2021-03-30"][code] = {
            "close_price": 10.0, "total_shares": 100.0, "total_market_cap": 1000.0,
        }
    return _minimal_data(
        calendar=calendar, stocks=stocks, raw=raw, reports=reports,
        actions=actions, actions_by_ex_date=actions_by_ex_date,
        valuation=valuation,
    )


def test_engine_rebalance_date_industry_cap_and_limit_block():
    industries = {}
    for i in range(20):
        code = f"{i + 1:06d}.SZ"
        if i < 6:
            industries[code] = "机械"
        elif i < 12:
            industries[code] = "电子设备"
        elif i < 16:
            industries[code] = "医药生物"
        else:
            industries[code] = "基础化工"
    data = _build_synthetic_market(20, industries, limit_up_code="000001.SZ")
    result = run_v2_backtest(data)
    # 只在 T=2021-03-31 成交，不在 T-1=2021-03-30 成交
    trade_dates = {t["date"] for t in result.trades}
    assert trade_dates == {"2021-03-31"}
    assert len(result.rebalance_stats) == 1
    st = result.rebalance_stats[0]
    assert st["signal_date"] == "2021-03-30" and st["trade_date"] == "2021-03-31"
    assert st["n_pool"] == 20
    # 行业 25%：每行业最多 5 只（w=5%），20 只候选最终 18 只（机械/电子各 5，医药/化工各 4）
    assert st["selected"] == 18
    assert st["target_weight"] == pytest.approx(0.05)
    assert st["actual_holdings"] == 17  # 000001.SZ 一字涨停未买入
    assert any(e["type"] == "buy_blocked" and e["code"] == "000001.SZ" for e in result.events)
    assert st["industry_weights"].get("机械", 0.0) <= 0.25 + 1e-9
    assert st["industry_weights"].get("电子设备", 0.0) <= 0.25 + 1e-9
    assert st["utilization_insufficient"] is False  # N=18 在 16~19 区间，目标 90%，非利用率不足
    assert st["target_total_weight"] == pytest.approx(0.90)
    # 单票权重 <= 5%（含价格漂移近似）
    buys = [t for t in result.trades if t["side"] == "buy"]
    assert buys and all(t["reason"] == "rebalance_buy" for t in buys)
    assert all(t["shares"] % 100 == 0 for t in buys)
    # 每日净值与贡献台账闭合
    assert result.daily[-1]["equity"] == pytest.approx(C.INITIAL_CASH + sum(result.pnl_ledger.values()), abs=0.05)


def test_engine_excludes_19_list_codes():
    data = _build_synthetic_market(20, {f"{i + 1:06d}.SZ": "机械" for i in range(20)})
    data.exclusions = {"000001.SZ"}
    result = run_v2_backtest(data)
    assert "000001.SZ" not in result.pnl_ledger
    assert all(t["code"] != "000001.SZ" for t in result.trades)


def test_engine_utilization_insufficient_when_n_lt_16():
    data = _build_synthetic_market(10, {f"{i + 1:06d}.SZ": "机械" for i in range(10)})
    result = run_v2_backtest(data)
    st = result.rebalance_stats[0]
    # 单一行业 25% 上限、单票 5%：最多 5 只，N=5 < 16 → 仓位利用率不足
    assert st["selected"] == 5
    assert st["target_total_weight"] == pytest.approx(0.25)
    assert st["utilization_insufficient"] is True


# ---------- 验收与报告 ----------


def _metrics_good():
    return {
        "annual_return": 0.05,
        "max_drawdown": 0.20,
        "avg_stock_position": 0.90,
        "top3_contribution": 0.50,
        "single_contribution": 0.30,
        "benchmark_h00300": {"total_return": 0.05, "annual_return": 0.01},
        "benchmark_h00922": {"total_return": 0.20, "annual_return": 0.04},
        "mechanical_36div_64cash": {"total_return": 0.072, "annual_return": 0.014},
        "rolling_3y": [
            {"start": "2021-01-04", "end": "2024-01-03",
             "portfolio_annual_return": 0.05, "h00300_annual_return": 0.01,
             "excess_annual_pp": 4.0},
            {"start": "2022-01-04", "end": "2025-01-03",
             "portfolio_annual_return": 0.06, "h00300_annual_return": 0.02,
             "excess_annual_pp": 4.0},
            {"start": "2023-01-03", "end": "2026-01-02",
             "portfolio_annual_return": 0.07, "h00300_annual_return": 0.03,
             "excess_annual_pp": 4.0},
        ],
    }


def test_acceptance_pass_and_fail_rules():
    acc = evaluate_acceptance(_metrics_good())
    assert acc["overall_passed"] is True
    assert acc["segment_n"] == 3 and "不可用于调参" in acc["segment_note"]
    # 任一段超额 <3pp → R2-60 fail
    m = _metrics_good()
    m["rolling_3y"][1]["excess_annual_pp"] = 2.99
    acc = evaluate_acceptance(m)
    assert not acc["overall_passed"] and "R2-60" in acc["failed_rules"]
    # 绝对年化 <0 → R2-60A
    m = _metrics_good()
    m["annual_return"] = -0.001
    assert "R2-60A" in evaluate_acceptance(m)["failed_rules"]
    # 回撤 >35%
    m = _metrics_good()
    m["max_drawdown"] = 0.351
    assert "R2-61" in evaluate_acceptance(m)["failed_rules"]
    # 仓位 <80%
    m = _metrics_good()
    m["avg_stock_position"] = 0.799
    assert "R2-62" in evaluate_acceptance(m)["failed_rules"]
    # 集中度
    m = _metrics_good()
    m["top3_contribution"] = 0.701
    assert "R2-63" in evaluate_acceptance(m)["failed_rules"]
    # 跑不赢 H00922（等于也失败）
    m = _metrics_good()
    m["annual_return"] = 0.04
    m["benchmark_h00922"]["annual_return"] = 0.04
    assert "R2-64" in evaluate_acceptance(m)["failed_rules"]
    # 机械对照警示（参照不停机）
    m = _metrics_good()
    m["annual_return"] = 0.01
    m["mechanical_36div_64cash"]["annual_return"] = 0.02
    acc = evaluate_acceptance(m)
    assert acc["mechanical_reference_warning"] is True


def test_report_contains_disclosure_and_pass_fail():
    result = SimpleNamespace(
        metrics={**_metrics_good(), "total_return": 0.30, "years": 5.95,
                 "trades": 2, "events": {}, "top_contributors": []},
        rebalance_stats=[{
            "trade_date": "2021-03-31", "signal_date": "2021-03-30",
            "n_pool": 100, "hard_pass": 30, "score_ge_60": 25, "entry_candidates": 20,
            "retained": 0, "new_candidates": 20, "selected": 20, "target_weight": 0.05,
            "actual_holdings": 20, "actual_stock_weight": 1.0, "cash_weight": 0.0,
            "turnover": 1.0, "costs": 100.0, "utilization_insufficient": False,
            "industry_weights": {"机械": 0.25},
        }],
        data=SimpleNamespace(exclusions_detail={
            "000016.SZ": {"代码": "000016.SZ", "类别": "退市整理期查不到", "原因": "测试原因"}}),
    )
    acc = evaluate_acceptance(_metrics_good())
    report = build_v2_report(result, acc)
    for text in ("19 只", "12 只", "0.22%", "方向未知", "R2-60", "R2-60A", "R2-64",
                 "PASS", "N=3", "非 PIT", "v2_exclusions.csv", "000016.SZ"):
        assert text in report


def test_loader_with_temp_db(tmp_path):
    value_db = tmp_path / "value.db"
    inputs_db = tmp_path / "inputs.db"
    con = sqlite3.connect(value_db)
    con.executescript("""
    CREATE TABLE stocks (code TEXT PRIMARY KEY, name TEXT, board TEXT, list_date TEXT,
        delist_date TEXT, status TEXT, is_financial INTEGER, industry TEXT);
    CREATE TABLE corporate_action_status (code TEXT PRIMARY KEY, status TEXT);
    CREATE TABLE risk_status (code TEXT, start_date TEXT, end_date TEXT, type TEXT, source TEXT);
    CREATE TABLE financial_reports (code TEXT, report_date TEXT, report_type TEXT,
        notice_date TEXT, effective_date TEXT, parent_net_profit REAL, netcash_operate REAL,
        total_assets REAL, total_liabilities REAL, total_parent_equity REAL,
        roe_weighted REAL, debt_ratio REAL, free_cash_flow REAL);
    CREATE TABLE corporate_actions (code TEXT, ex_date TEXT, action_type TEXT,
        cash_per_share REAL, share_ratio REAL, rights_price REAL, rights_ratio REAL,
        description TEXT, announcement_date TEXT, announcement_id TEXT);
    CREATE TABLE valuation_daily (code TEXT, trade_date TEXT, close_price REAL,
        total_shares REAL, total_market_cap REAL, pe_ttm REAL, pb_mrq REAL);
    CREATE TABLE raw_bars (code TEXT, trade_date TEXT, open REAL, close REAL, volume INTEGER);
    """)
    con.execute("INSERT INTO stocks VALUES ('000001.SZ','测试','沪主板','2010-01-01',NULL,'listed',0,'机械')")
    con.execute("INSERT INTO corporate_action_status VALUES ('000001.SZ','covered')")
    con.execute("INSERT INTO raw_bars VALUES ('000001.SZ','2021-03-30',10,10,100)")
    con.execute("INSERT INTO raw_bars VALUES ('000001.SZ','2021-03-31',10,10,100)")
    con.execute("INSERT INTO valuation_daily VALUES ('000001.SZ','2021-03-30',10,100,1000,10,1)")
    con.commit()
    con.close()
    icon = sqlite3.connect(inputs_db)
    icon.execute("""CREATE TABLE delist_consolidation (code TEXT PRIMARY KEY, delist_date TEXT,
        announcement_date TEXT, announcement_id TEXT, announcement_title TEXT,
        announcement_url TEXT, start_date TEXT, end_date TEXT, actual_last_trade_date TEXT,
        status TEXT, evidence_text TEXT, source TEXT, fetched_on TEXT, error TEXT)""")
    icon.execute("""INSERT INTO delist_consolidation VALUES
        ('000001.SZ',NULL,'2021-03-30','1','t','u','2021-03-31','2021-04-20','2021-04-20',
         'entered','e','s','2026-12-22',NULL)""")
    icon.commit()
    icon.close()
    h00300 = tmp_path / "h00300.json"
    h00922 = tmp_path / "h00922.json"
    h00300.write_text(json.dumps({"rows": [
        {"trade_date": "2021-03-30", "close": 100.0},
        {"trade_date": "2021-03-31", "close": 101.0},
    ]}), encoding="utf-8")
    h00922.write_text(json.dumps({"rows": [
        {"trade_date": "2021-03-30", "close": 200.0},
        {"trade_date": "2021-03-31", "close": 202.0},
    ]}), encoding="utf-8")
    excl = tmp_path / "excl.csv"
    excl.write_text("代码,类别,原因,公告/证据\n000002.SZ,ST历史查不到,测试,测试\n", encoding="utf-8-sig")
    data = load_v2_market_data(
        value_db=value_db, inputs_db=inputs_db, h00300_json=h00300,
        h00922_json=h00922, exclusions_csv=excl)
    assert data.calendar == ["2021-03-30", "2021-03-31"]
    assert data.exclusions == {"000002.SZ"}
    assert data.stocks["000001.SZ"].industry == "机械"
    assert data.valuation["2021-03-30"]["000001.SZ"]["close_price"] == 10.0
    assert data.consolidation["000001.SZ"].effective_date == "2021-03-31"
    assert data.raw["000001.SZ"]["2021-03-31"] == (10.0, 10.0, 100)


def test_default_rolling_segments_are_three_36_month_windows():
    cal = [f"{y}-01-0{d}" for y in range(2021, 2027) for d in (3, 4)]
    segs = default_rolling_segments(cal)
    assert len(segs) == 3
    assert segs[0]["start"] == "2021-01-03"
    assert segs[0]["end"] < "2024-01-03"
