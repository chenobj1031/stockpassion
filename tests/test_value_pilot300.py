"""价投规则卡 v1.3 300 只小回测：规则、引擎、样本与真实 fixture 测试。

说明：
* 外部报文/公告解析测试使用 tests/fixtures 下的真实抓取样本，不 mock 解析层；
* 回测引擎的仓位/费用/事件测试使用明确标注的合成数值序列（非外部报文），
  日期取自真实交易日历 fixture calendar_ths_1A0001_2021_2026.json。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from stockpassion.actions_parse import parse_announcement_text, parse_rights_announcement_text
from stockpassion.value_pilot import collect, engine, rules
from stockpassion.value_pilot.engine import BacktestConfig, MarketData, StockInfo

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"
CAL = json.loads((FIX / "calendar_ths_1A0001_2021_2026.json").read_text(encoding="utf-8"))
CAL_DAYS: list[str] = CAL["days"] if "days" in CAL else CAL["dates"]
CAL_SET = set(CAL_DAYS)
SAMPLE = json.loads((ROOT / "pilot" / "value_pilot300.json").read_text(encoding="utf-8"))
RULES_CARD = (ROOT / "rules" / "value_investing_v1.md").read_text(encoding="utf-8")


def _hist_days() -> list[str]:
    out = []
    day = date(2018, 1, 2)
    while day <= date(2020, 12, 31):
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


HIST_DAYS = _hist_days()


# ---------- 合成数值数据构造（非外部报文） ----------


_PE_BY_YEAR = {2021: 25.0, 2022: 20.0, 2023: 15.0, 2024: 12.0, 2025: 10.0, 2026: 8.0}
_PB_BY_YEAR = {2021: 2.5, 2022: 2.0, 2023: 1.5, 2024: 1.2, 2025: 1.0, 2026: 0.8}


def make_valuation(
    code: str, *, pe: float | None = None, pb: float | None = None,
    pe_hist: float = 30.0, pb_hist: float = 3.0,
    pe_override: dict[str, float] | None = None,
    pb_override: dict[str, float] | None = None,
    mcap: float = 1_000_000_000.0, close: float = 10.0,
) -> list[dict]:
    """合成估值序列：默认 PE/PB 逐年下行，使当前值处于自身历史低分位。"""
    pe_override = pe_override or {}
    pb_override = pb_override or {}
    rows = []
    for d in HIST_DAYS:
        rows.append({
            "code": code, "trade_date": d, "close_price": close,
            "pe_ttm": pe_hist, "pb_mrq": pb_hist,
            "total_market_cap": mcap, "total_shares": mcap / close,
            "source": "synthetic",
        })
    for d in CAL_DAYS:
        year = int(d[:4])
        base_pe = pe if pe is not None else _PE_BY_YEAR[year]
        base_pb = pb if pb is not None else _PB_BY_YEAR[year]
        rows.append({
            "code": code, "trade_date": d, "close_price": close,
            "pe_ttm": pe_override.get(d, base_pe), "pb_mrq": pb_override.get(d, base_pb),
            "total_market_cap": mcap, "total_shares": mcap / close,
            "source": "synthetic",
        })
    rows.sort(key=lambda r: r["trade_date"])
    return rows


def make_reports(
    code: str, *, roe: float = 15.0, roic: float = 12.0,
    ocf: float = 100_000_000.0, profit: float = 100_000_000.0,
    capex: float = 20_000_000.0, debt: float = 40.0,
    overrides: dict[str, dict] | None = None,
    extra: list[dict] | None = None,
) -> list[dict]:
    overrides = overrides or {}
    rows = []
    for year in range(2018, 2026):
        rd = f"{year}-12-31"
        base = {
            "code": code, "report_date": rd, "report_type": "年报",
            "notice_date": f"{year + 1}-03-31", "effective_date": f"{year + 1}-04-01",
            "roe_weighted": roe, "roic": roic, "debt_ratio": debt,
            "revenue": 500_000_000.0, "parent_net_profit": profit,
            "total_assets": 1_000_000_000.0, "total_liabilities": 400_000_000.0,
            "total_equity": 600_000_000.0, "total_parent_equity": 600_000_000.0,
            "netcash_operate": ocf, "construct_long_asset": capex,
            "free_cash_flow": ocf - capex,
        }
        base.update(overrides.get(rd, {}))
        rows.append(base)
    for row in extra or []:
        rows.append({**row, "code": code})
    rows.sort(key=lambda r: r["report_date"])
    return rows


def make_actions(code: str, years=(2018, 2019, 2020), cash: float = 1.0, month: int = 6, day: int = 15) -> list[dict]:
    return [{
        "code": code, "ex_date": f"{y}-{month:02d}-{day:02d}", "action_type": "cash_dividend",
        "cash_per_share": cash, "share_ratio": None, "rights_price": None, "rights_ratio": None,
    } for y in years]


def make_raw(
    code: str, *, dates: list[str] | None = None, close: float = 10.0,
    volume: int = 100_000, overrides: dict[str, dict] | None = None,
) -> dict[str, dict]:
    overrides = overrides or {}
    out = {}
    for d in (dates if dates is not None else CAL_DAYS):
        bar = {
            "code": code, "trade_date": d, "open": close, "high": close * 1.02,
            "low": close * 0.98, "close": close, "volume": volume,
            "amount": close * volume, "source": "synthetic",
        }
        bar.update(overrides.get(d, {}))
        out[d] = bar
    return out


def make_stock(
    code: str, *, board: str = "沪主板", list_date: str = "2010-01-01",
    delist_date: str | None = None, status: str = "listed", is_financial: bool = False,
    action_status: str | None = "covered", valuation=None, reports=None,
    actions=None, raw=None, risk=None, strata=None,
) -> dict:
    return {
        "code": code, "name": code, "board": board, "list_date": list_date,
        "delist_date": delist_date, "status": status, "is_financial": is_financial,
        "action_status": action_status, "valuation": valuation if valuation is not None else make_valuation(code),
        "reports": reports if reports is not None else make_reports(code),
        "actions": actions if actions is not None else make_actions(code),
        "raw": raw if raw is not None else make_raw(code),
        "risk": risk or [], "strata": strata or [],
    }


def make_market(specs: list[dict]) -> MarketData:
    stocks: dict[str, StockInfo] = {}
    risk: dict[str, list[dict]] = {}
    valuation: dict[str, list[dict]] = {}
    reports: dict[str, list[dict]] = {}
    actions: dict[str, list[dict]] = {}
    raw: dict[str, dict[str, dict]] = {}
    actions_by_ex_date: dict[str, list[tuple[str, dict]]] = {}
    last_bar_before_delist: dict[str, str] = {}
    for spec in specs:
        code = spec["code"]
        stocks[code] = StockInfo(
            code=code, name=spec["name"], board=spec["board"], list_date=spec["list_date"],
            delist_date=spec["delist_date"], status=spec["status"],
            is_financial=spec["is_financial"], strata=spec["strata"],
            action_status=spec["action_status"], action_detail=None,
        )
        risk[code] = spec["risk"]
        valuation[code] = sorted(spec["valuation"], key=lambda r: r["trade_date"])
        reports[code] = sorted(spec["reports"], key=lambda r: r["report_date"])
        actions[code] = spec["actions"]
        for action in spec["actions"]:
            actions_by_ex_date.setdefault(action["ex_date"], []).append((code, action))
        raw[code] = spec["raw"]
        if spec["delist_date"]:
            cands = [d for d in spec["raw"] if d < spec["delist_date"]]
            if cands:
                last_bar_before_delist[code] = max(cands)
    raw_dates = {code: sorted(bars) for code, bars in raw.items()}
    benchmark = {d: 1000.0 for d in CAL_DAYS}
    return MarketData(
        stocks=stocks, risk=risk, valuation=valuation, reports=reports, actions=actions,
        raw=raw, raw_dates=raw_dates, benchmark=benchmark, calendar=CAL_DAYS,
        cal_index={d: i for i, d in enumerate(CAL_DAYS)},
        actions_by_ex_date=actions_by_ex_date, last_bar_before_delist=last_bar_before_delist,
    )


def first_rebalance() -> str:
    return engine.rebalance_dates(CAL_DAYS, "2021-01-04", "2026-12-18")[0]


def first_signal() -> str:
    return CAL_DAYS[CAL_DAYS.index(first_rebalance()) - 1]


# ---------- 样本与规则卡 ----------


def test_sample_frozen_300_and_strata():
    assert SAMPLE["frozen_before_fetch"] is True
    stocks = SAMPLE["stocks"]
    assert len(stocks) == 300
    assert len({s["code"] for s in stocks}) == 300
    assert all("." in s["code"] for s in stocks)
    assert all(s["board"] in ("沪主板", "深主板", "创业板", "科创板") for s in stocks)
    strata = SAMPLE["counts"]["strata_memberships"]
    assert strata == {"退市": 30, "ST": 20, "金融": 20, "2021后上市": 30, "核心": 206}
    assert SAMPLE["counts"]["overlap_count"] == 6
    assert len(SAMPLE["overlaps"]) == 6
    for code in ("300274.SZ", "601916.SH", "600837.SH"):
        assert any(s["code"] == code for s in stocks)
    assert SAMPLE["counts"]["status"]["delisted"] == 31
    # 预指定样本在名单内且有说明
    assert any("预指定" in "；".join(s["notes"]) for s in stocks if s["code"] == "300274.SZ")
    assert any("预指定" in "；".join(s["notes"]) for s in stocks if s["code"] == "601916.SH")


def test_rules_card_v13_written_verbatim_status():
    assert RULES_CARD.startswith("id: value-investing\n")
    lines = RULES_CARD.splitlines()
    assert lines[1] == "version: v1.3"
    assert lines[2] == "status: frozen-backtest-only"
    assert lines[3] == "frozen_at: 2026-12-20"
    assert lines[4] == "approved_by: null"
    assert "entry:" in RULES_CARD and "exit:" in RULES_CARD and "holding:" in RULES_CARD
    assert "logic_break: 清仓（调仓日；回测不建模）" in RULES_CARD
    assert "unverified_tagged:" in RULES_CARD


# ---------- PIT / T+1 / 复核日 ----------


def test_pit_t_plus_1_with_real_f10_fixture_and_synthetic_boundary():
    fix = FIX / "value_poc"
    from stockpassion.value_poc import sources
    zyzb = sources.parse_zyzb_rows(json.loads((fix / "eastmoney_zyzb_SH600519.json").read_text(encoding="utf-8")))
    statements = {
        "income": sources.parse_statement_rows(
            json.loads((fix / "eastmoney_lrb_SH600519_annual.json").read_text(encoding="utf-8")), "income"),
        "balance": sources.parse_statement_rows(
            json.loads((fix / "eastmoney_zcfzb_SH600519_annual.json").read_text(encoding="utf-8")), "balance"),
        "cashflow": sources.parse_statement_rows(
            json.loads((fix / "eastmoney_xjllb_SH600519_annual.json").read_text(encoding="utf-8")), "cashflow"),
    }
    reports = sources.build_financial_reports(
        "600519.SH", zyzb_rows=zyzb, statements=statements,
        calendar_days=CAL_DAYS, report_dates=("2022-12-31", "2023-12-31", "2024-12-31", "2025-12-31"))
    r2025 = next(r for r in reports if r["report_date"] == "2025-12-31")
    assert r2025["notice_date"] == "2026-04-17"
    assert r2025["effective_date"] == "2026-04-20"
    assert rules._latest_annual(reports, "2026-04-17")["report_date"] == "2024-12-31"
    assert rules._latest_annual(reports, "2026-04-20")["report_date"] == "2025-12-31"

    # 合成边界：2020 年报生效日 2021-04-30；复核日 T-1=2021-04-29 不可用，2021-04-30 可用
    synthetic = make_reports("000001.SZ", overrides={
        "2020-12-31": {"notice_date": "2021-04-29", "effective_date": "2021-04-30"},
    })
    before = rules.compute_quality_conditions(synthetic, "2021-04-29")
    after = rules.compute_quality_conditions(synthetic, "2021-04-30")
    assert before["roe_3y"]["status"] == rules.MISSING
    assert after["roe_3y"]["status"] == rules.PASS


def test_rebalance_dates_first_trading_day_may_sep_nov():
    dates = engine.rebalance_dates(CAL_DAYS, "2021-01-04", "2026-12-18")
    assert len(dates) == 18
    assert [d[:4] for d in dates] == sorted(d[:4] for d in dates)
    for d in dates:
        month = int(d[5:7])
        assert month in (5, 9, 11)
        idx = CAL_DAYS.index(d)
        if idx > 0:
            prev = CAL_DAYS[idx - 1]
            assert prev[:7] != d[:7], f"{d} 不是当月首个交易日（前一日 {prev}）"
    # 2021-05 首个交易日
    first_may_2021 = next(d for d in CAL_DAYS if d.startswith("2021-05"))
    assert dates[0] == first_may_2021


# ---------- 规则条件 ----------


def test_entry_seven_and_atomic_conditions_synthetic():
    code = "000001.SZ"
    sig = first_signal()
    entry = rules.evaluate_entry(
        valuation_rows=make_valuation(code),
        financial_reports=make_reports(code),
        actions=make_actions(code),
        action_status="covered",
        signal_day=sig,
    )
    assert entry["joint_pass"] is True
    assert all(entry["seven"][k] == rules.PASS for k in rules.ENTRY_SEVEN)
    assert all(entry["atomic"][k]["status"] == rules.PASS for k in rules.ENTRY_ATOMIC)

    # PE/PB 分位是“或”：PE 分位高但 PB 分位低仍通过
    val_or = make_valuation(code, pe=50.0, pb=1.0, pe_hist=20.0, pb_hist=2.0)
    # 用显式当前 PB=1 低于历史 PB=2，确保 PB 分位低
    cond = rules.compute_valuation_condition(val_or, sig)
    assert cond["status"] == rules.PASS
    assert cond["value"]["pe_pct"] > 0.30 and cond["value"]["pb_pct"] <= 0.30

    # 负 PE 直接排除
    val_neg = make_valuation(code, pe=-5.0, pb=1.0)
    assert rules.compute_valuation_condition(val_neg, sig)["status"] == rules.EXCLUDED

    # 公司行为缺失 -> 分红条缺失，不静默当无事件
    div_missing = rules.compute_dividend_conditions(
        make_valuation(code), [], sig, "unavailable")
    assert div_missing["yield_status"] == rules.MISSING
    assert div_missing["has_dividend_status"] == rules.MISSING
    div_no_event = rules.compute_dividend_conditions(
        make_valuation(code), [], sig, "no_event")
    assert div_no_event["yield_status"] == rules.PASS  # 0 >= 0
    assert div_no_event["has_dividend_status"] == rules.FAIL


# ---------- 引擎：仓位、费用、分红、送转配股 ----------


def test_equal_weight_single_cap_leg_cap_20_names():
    specs = [make_stock(f"{i:06d}.SZ") for i in range(1, 21)]
    res = engine.run_backtest(make_market(specs), BacktestConfig())
    first = res.rebalance_stats[0]
    assert first["trade_date"] == first_rebalance()
    assert first["holdings_after"] == 20
    assert first["n_selected"] == 20
    assert first["target_weight"] == pytest.approx(0.02, abs=1e-9)
    assert first["leg_cap_scale"] == pytest.approx(1.0, abs=1e-9)
    day_row = next(r for r in res.daily if r["date"] == first["trade_date"])
    assert day_row["holdings"] == 20
    assert day_row["leg_value"] / day_row["equity"] <= 0.4005
    assert day_row["leg_value"] / day_row["equity"] >= 0.38
    assert day_row["cash"] / day_row["equity"] >= 0.59
    assert res.metrics["max_holdings"] == 20


def test_underfill_n_lt_8_and_single_cap():
    specs5 = [make_stock(f"{i:06d}.SZ") for i in range(1, 6)]
    res5 = engine.run_backtest(make_market(specs5), BacktestConfig())
    first5 = res5.rebalance_stats[0]
    assert first5["holdings_after"] == 5
    assert first5["target_weight"] == pytest.approx(0.05, abs=1e-9)
    row5 = next(r for r in res5.daily if r["date"] == first5["trade_date"])
    assert row5["leg_value"] / row5["equity"] <= 0.2505
    assert row5["cash"] / row5["equity"] >= 0.74

    specs10 = [make_stock(f"{i:06d}.SZ") for i in range(1, 11)]
    res10 = engine.run_backtest(make_market(specs10), BacktestConfig())
    first10 = res10.rebalance_stats[0]
    assert first10["holdings_after"] == 10
    assert first10["target_weight"] == pytest.approx(0.04, abs=1e-9)
    row10 = next(r for r in res10.daily if r["date"] == first10["trade_date"])
    assert row10["leg_value"] / row10["equity"] <= 0.4005


def test_dividend_cash_credited_on_ex_date_no_reinvest():
    actions = make_actions("000001.SZ", years=(2018, 2019, 2020, 2021), month=6, day=15)
    spec = make_stock("000001.SZ", actions=actions)
    res = engine.run_backtest(make_market([spec]), BacktestConfig())
    div_events = [e for e in res.events if e["type"] == "cash_dividend"]
    assert div_events
    first_div = next(e for e in div_events if e["date"] == "2021-06-15")
    assert first_div["per_share"] == pytest.approx(1.0)
    assert first_div["cash"] == pytest.approx(first_div["shares"] * 1.0, abs=0.01)
    # 除权日没有买入/卖出（不自动再投资）
    assert not any(t["date"] == "2021-06-15" for t in res.trades)
    day = next(r for r in res.daily if r["date"] == "2021-06-15")
    prev = next(r for r in res.daily if r["date"] == CAL_DAYS[CAL_DAYS.index("2021-06-15") - 1])
    # 价格恒为 10，权益增量应等于现金分红
    assert day["equity"] - prev["equity"] == pytest.approx(first_div["cash"], abs=1.0)


def test_bonus_transfer_and_rights_adjust_shares():
    actions = make_actions("000001.SZ", years=(2018, 2019, 2020)) + [
        {"code": "000001.SZ", "ex_date": "2021-06-15", "action_type": "transfer_share",
         "cash_per_share": None, "share_ratio": 0.4, "rights_price": None, "rights_ratio": None},
        {"code": "000001.SZ", "ex_date": "2021-06-16", "action_type": "bonus_share",
         "cash_per_share": None, "share_ratio": 0.1, "rights_price": None, "rights_ratio": None},
        {"code": "000001.SZ", "ex_date": "2021-06-17", "action_type": "rights_issue",
         "cash_per_share": None, "share_ratio": None, "rights_price": 2.0, "rights_ratio": 0.3},
    ]
    spec = make_stock("000001.SZ", actions=actions)
    res = engine.run_backtest(make_market([spec]), BacktestConfig())
    transfer = next(e for e in res.events if e["type"] == "transfer_share_shares")
    bonus = next(e for e in res.events if e["type"] == "bonus_share_shares")
    rights = next(e for e in res.events if e["type"] == "rights_issue")
    assert transfer["added_shares"] == int(transfer["shares"] / 1.4 * 0.4 + 1e-9)
    assert bonus["added_shares"] == int(bonus["shares"] / 1.1 * 0.1 + 1e-9)
    assert rights["added_shares"] == int(rights["shares"] / 1.3 * 0.3 + 1e-9)
    assert rights["cost"] == pytest.approx(rights["added_shares"] * 2.0, abs=0.01)
    # 最终持仓股数 > 初始买入股数
    buys = [t for t in res.trades if t["side"] == "buy"]
    assert buys
    last_holding = max(e["shares"] for e in res.events if "shares" in e and e["type"] in ("transfer_share_shares", "bonus_share_shares", "rights_issue"))
    assert last_holding > buys[0]["shares"]


def test_delisted_last_day_sell_and_unsold_and_limit_down():
    last_day = "2021-09-14"
    delist_date = "2021-09-15"
    dates = [d for d in CAL_DAYS if d <= last_day]
    # 1) 最后交易日有量 -> 收盘清仓
    raw_ok = make_raw("000001.SZ", dates=dates)
    spec_ok = make_stock("000001.SZ", delist_date=delist_date, status="delisted", raw=raw_ok)
    res_ok = engine.run_backtest(make_market([spec_ok]), BacktestConfig())
    sell = next(t for t in res_ok.trades if t["side"] == "sell" and t["reason"] == "delist")
    assert sell["date"] == last_day
    assert next(e for e in res_ok.events if e["type"] == "delist_cleared")["days_delayed"] == 0
    assert not any(e["type"] == "delist_unsold" for e in res_ok.events)

    # 2) 最后交易日无量 -> 顺延无果 -> 标未成交，按最后收盘价记账
    raw_zero = make_raw("000001.SZ", dates=dates, overrides={last_day: {"volume": 0}})
    spec_zero = make_stock("000001.SZ", delist_date=delist_date, status="delisted", raw=raw_zero)
    res_zero = engine.run_backtest(make_market([spec_zero]), BacktestConfig())
    assert not any(t["side"] == "sell" and t["reason"] == "delist" for t in res_zero.trades)
    unsold = next(e for e in res_zero.events if e["type"] == "delist_unsold")
    assert unsold["last_price"] == pytest.approx(10.0)

    # 3) 最后交易日跌停 -> 不成交 -> 标未成交
    raw_limit = make_raw("000001.SZ", dates=dates, overrides={last_day: {"close": 9.0}})
    spec_limit = make_stock("000001.SZ", delist_date=delist_date, status="delisted", raw=raw_limit)
    res_limit = engine.run_backtest(make_market([spec_limit]), BacktestConfig())
    assert not any(t["side"] == "sell" and t["reason"] == "delist" for t in res_limit.trades)
    assert any(e["type"] == "delist_unsold" for e in res_limit.events)


# ---------- 退出：ST、基本面恶化、3/5 年、冷却、减半锁定 ----------


def test_st_event_sells_within_30_trading_days_with_suspension():
    risk = [{"start_date": "2021-09-01", "end_date": None, "type": "ST"}]
    raw = make_raw("000001.SZ", overrides={"2021-09-01": {"volume": 0}})
    spec = make_stock("000001.SZ", risk=risk, raw=raw)
    res = engine.run_backtest(make_market([spec]), BacktestConfig())
    sell = next(t for t in res.trades if t["side"] == "sell" and t["reason"] == "st_event")
    assert sell["date"] == "2021-09-02"
    cleared = next(e for e in res.events if e["type"] == "st_cleared")
    assert cleared["trading_days"] == 1
    assert cleared["violation"] is False


def test_fundamental_deterioration_clears_on_rebalance():
    semis = [
        {"report_date": "2024-06-30", "report_type": "中报",
         "notice_date": "2024-08-20", "effective_date": "2024-08-21", "roe_weighted": 5.0,
         "roic": 4.0, "debt_ratio": 45.0, "parent_net_profit": 1e8, "netcash_operate": 1e8,
         "construct_long_asset": 2e7, "free_cash_flow": 8e7, "total_assets": 1e9,
         "total_liabilities": 4.5e8, "total_parent_equity": 6e8},
    ]
    reports = make_reports(
        "000001.SZ", overrides={"2024-12-31": {"roe_weighted": 5.0}}, extra=semis)
    actions = make_actions("000001.SZ", years=(2018, 2019, 2020, 2021, 2022, 2023))
    spec = make_stock("000001.SZ", reports=reports, actions=actions)
    res = engine.run_backtest(make_market([spec]), BacktestConfig())
    sell = next(t for t in res.trades if t["side"] == "sell" and t["reason"] == "fundamental_deterioration")
    assert sell["date"].startswith("2025-05")


def test_time_stop_3y_review_fail():
    reports = make_reports("000001.SZ", overrides={
        "2023-12-31": {"roe_weighted": 5.0},
    })
    actions = make_actions("000001.SZ", years=(2018, 2019, 2020, 2021, 2022, 2023))
    spec = make_stock("000001.SZ", reports=reports, actions=actions)
    res = engine.run_backtest(make_market([spec]), BacktestConfig())
    sell = next(t for t in res.trades if t["side"] == "sell" and t["reason"] == "time_stop_3y_review_fail")
    assert sell["date"].startswith("2024-05")


def test_time_stop_5y_and_cooldown():
    actions = make_actions("000001.SZ", years=(2018, 2019, 2020)) + make_actions(
        "000001.SZ", years=(2022, 2025))
    spec = make_stock("000001.SZ", actions=actions)
    res = engine.run_backtest(make_market([spec]), BacktestConfig())
    sells_5y = [t for t in res.trades if t["side"] == "sell" and t["reason"] == "time_stop_5y"]
    assert sells_5y and sells_5y[0]["date"].startswith("2026-05")
    cooldown = next(e for e in res.events if e["type"] == "cooldown_start")
    assert cooldown["date"] == sells_5y[0]["date"]
    assert cooldown["until"].startswith("2027-05")
    # 5年清仓后到窗口结束（2026-12-18）之间不得再买同一只
    later_buys = [t for t in res.trades if t["side"] == "buy" and t["date"] > sells_5y[0]["date"]]
    assert not later_buys


def test_valuation_repair_halve_lock_occupies_slot_and_unlock():
    # stock0 在 2022-05 估值修复触发（PE/PB 都高），其余 20 只保持低估值
    pe_override = {d: 50.0 for d in CAL_DAYS if d >= "2022-01-01"}
    pb_override = {d: 5.0 for d in CAL_DAYS if d >= "2022-01-01"}
    for d in CAL_DAYS:
        if d >= "2023-01-01":
            pe_override[d] = 5.0
            pb_override[d] = 0.5
    specs = []
    for i in range(1, 22):
        code = f"{i:06d}.SZ"
        if i == 1:
            val = make_valuation(code, pe_override=pe_override, pb_override=pb_override)
        else:
            val = make_valuation(code)
        specs.append(make_stock(code, valuation=val))
    res = engine.run_backtest(make_market(specs), BacktestConfig())
    lock_events = [e for e in res.events if e["type"] == "valuation_repair_lock"]
    assert lock_events
    lock_event = next(e for e in lock_events if e["code"] == "000001.SZ")
    assert lock_event["date"].startswith("2022-05")
    assert lock_event["sell_shares"] > 0
    # 锁定票占名额：2022-05 调仓后 20 只持仓中仍有 000001.SZ
    reb = next(s for s in res.rebalance_stats if s["trade_date"] == lock_event["date"])
    assert "000001.SZ" in reb["locked_codes"]
    assert reb["holdings_after"] == 20
    # 2023-05 分位<=30% 解锁
    reb2023 = next(s for s in res.rebalance_stats if s["trade_date"].startswith("2023-05"))
    assert "000001.SZ" not in reb2023["locked_codes"]


def test_real_action_fixtures_parse():
    rights_text = (FIX / "announcements" / "601916_rights_2023_1217034932.txt").read_text(encoding="utf-8")
    rights = parse_rights_announcement_text(rights_text)
    assert rights["ex_date"] == "2023-06-27"
    assert rights["rights_price"] == pytest.approx(2.02)
    assert rights["rights_ratio"] == pytest.approx(0.3)

    annual_text = (FIX / "announcements" / "300750_2023_annual_1219767154.txt").read_text(encoding="utf-8")
    parsed = parse_announcement_text(annual_text, prefer_a_share=True)
    assert parsed["ex_date"] == "2024-04-30"
    assert parsed["cash_dividend_per_share_entitlement"] == pytest.approx(5.028)
    events = collect._events_from_parsed("300750.SZ", parsed, {
        "date": "2024-04-20", "announcement_id": "1219767154", "url": "https://example.test/a.pdf",
        "title": "2023年年度权益分派实施公告",
    })
    assert any(e["action_type"] == "cash_dividend" and e["ex_date"] == "2024-04-30" for e in events)
