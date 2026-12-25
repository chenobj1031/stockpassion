"""系统级“不能判”闸门测试：四类原因码可证伪 + 判定/页面/日报透传 + 温度隔离。

每一类都构造“旧逻辑会被默认值/替代值/空池带过去”的场景，断言：
- 状态是 cannot_judge；
- 原因码正确；
- 不产出档位/数量/目标（tier/quantity/target_each/output 均为 None）。
"""

from __future__ import annotations

import csv
import json
import sqlite3
import sys
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from paper_trading import config as C  # noqa: E402
from paper_trading import market_temperature as MT  # noqa: E402
from paper_trading import site_generator as SG  # noqa: E402
from paper_trading.a_leg import ALeg  # noqa: E402
from paper_trading.benchmarks import (  # noqa: E402
    evaluate_a_failure_criteria, evaluate_v2_failure_criteria,
)
from paper_trading.data_a import AMarketData, ASSET_SPECS  # noqa: E402
from paper_trading.v2_leg import V2PaperLeg  # noqa: E402
from paper_trading.v2_trial import compute_v2_trial_signal  # noqa: E402
from stockpassion import judgment_gate as JG  # noqa: E402
from stockpassion.value_v2.data import MarketData, StockInfo  # noqa: E402


# ---------------------------------------------------------------------------
# 公共构造器
# ---------------------------------------------------------------------------

def _a_data(calendar, *, cheap_by_date, levels=None):
    levels_full = {a: {d: 100.0 for d in calendar} for a in ASSET_SPECS}
    for a, mapping in (levels or {}).items():
        levels_full[a].update(mapping)
    cheap: dict[str, dict[str, float]] = {}
    for d, vals in cheap_by_date.items():
        for asset, v in vals.items():
            key = {"hs300": "hs300", "zz1000": "zz1000", "hongli": "hongli",
                   "growth": "growth_dd", "cycle": "cycle_pb", "bond": "bond"}[asset]
            cheap.setdefault(key, {})[d] = v
    return AMarketData.from_parts(
        calendar=calendar, levels=levels_full, cheapness=cheap,
        ma60={a: {d: 1.0 for d in calendar} for a in ASSET_SPECS},
        ma99={a: {d: 1.0 for d in calendar} for a in ASSET_SPECS},
    )


def _report(report_date: str, effective_date: str) -> dict:
    return {
        "report_date": report_date, "report_type": "年报",
        "notice_date": effective_date, "effective_date": effective_date,
        "parent_net_profit": 100.0, "netcash_operate": 80.0,
        "total_parent_equity": 1000.0, "total_assets": 2000.0,
        "total_liabilities": 500.0,
    }


def _v2_market(*, calendar, stocks_extra=None, valuation_dates=None,
               full_data=True):
    """最小 v2 市场：可指定北交所标的、估值日期缺失、或整体无数据。"""
    signal_date = calendar[0]
    trade_date = calendar[-1]
    stocks: dict[str, StockInfo] = {}
    reports, actions, actions_by_ex, raw = {}, {}, {}, {}
    for i in range(5):
        code = f"{i + 1:06d}.SZ"
        stocks[code] = StockInfo(
            code=code, name=f"股票{i + 1}", board="沪主板", list_date="2010-01-01",
            delist_date=None, status="listed", is_financial=False,
            industry=f"行业{i + 1}", action_status="covered",
        )
        reports[code] = [_report("2022-12-31", "2023-04-01"),
                         _report("2023-12-31", "2024-04-01"),
                         _report("2024-12-31", "2025-04-01")]
        actions[code] = [{"action_type": "cash_dividend", "ex_date": "2026-06-01",
                          "cash_per_share": 0.2}]
        actions_by_ex.setdefault("2026-06-01", []).append((code, actions[code][0]))
        raw[code] = {d: (10.0, 11.0 if d == trade_date else 10.0, 1000) for d in calendar}
    for code, board in (stocks_extra or {}).items():
        stocks[code] = StockInfo(
            code=code, name=code, board=board, list_date="2010-01-01",
            delist_date=None, status="listed", is_financial=False,
            industry="行业X", action_status="covered",
        )
        reports[code] = [_report("2022-12-31", "2023-04-01"),
                         _report("2023-12-31", "2024-04-01"),
                         _report("2024-12-31", "2025-04-01")]
        actions[code] = [{"action_type": "cash_dividend", "ex_date": "2026-06-01",
                          "cash_per_share": 0.2}]
        actions_by_ex.setdefault("2026-06-01", []).append((code, actions[code][0]))
        raw[code] = {d: (10.0, 10.0, 1000) for d in calendar}
    valuation = {}
    if full_data:
        v_dates = valuation_dates if valuation_dates is not None else [signal_date]
        for d in v_dates:
            valuation[d] = {
                code: {"close_price": 10.0, "total_shares": 100.0,
                       "total_market_cap": 1000.0, "pe_ttm": 10.0, "pb_mrq": 1.0}
                for code in stocks
            }
    return MarketData(
        stocks=stocks, risk={}, consolidation={}, reports=reports, actions=actions,
        actions_by_ex_date=actions_by_ex, raw=raw, valuation=valuation,
        calendar=calendar, cal_index={d: i for i, d in enumerate(calendar)},
        benchmark_h00300={d: 100.0 for d in calendar},
        benchmark_h00922={d: 100.0 for d in calendar}, exclusions=set(),
    )


def _tiny_db_with_tiny_history(tmp_path: Path) -> tuple[Path, Path]:
    db = tmp_path / "value_market.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE raw_bars(code TEXT, trade_date TEXT, open REAL, high REAL, "
        "low REAL, close REAL, volume REAL, amount REAL, source TEXT, "
        "PRIMARY KEY(code, trade_date))")
    conn.execute(
        "INSERT INTO raw_bars VALUES ('000001.SZ','2021-01-04',10,10,10,10,1000,1e8,'test')")
    conn.commit()
    conn.close()
    bench = tmp_path / "raw_levels.csv"
    with bench.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "H00300_total_return"])
        w.writerow(["2021-01-04", "1000.0"])
    return db, bench


def _ledger_state_with_gate(gate_dict: dict) -> dict:
    return {
        "snapshot_type": "start", "snapshot_date": "2026-12-24",
        "disclaimer": C.DISCLAIMER, "total_capital": 100_000_000.0,
        "v2_leg": {"initial_cash": 50_000_000.0, "cash": 50_000_000.0, "positions": {}},
        "a_leg": {"a_budget": 50_000_000.0, "a_budget_cash": 50_000_000.0,
                  "a_leg_value": 0.0, "tier": 0, "positions": []},
        "daily": [{
            "date": "2026-12-24", "data_as_of": "2026-12-24",
            "v2": {"cash": 50_000_000.0, "positions_value": 0.0,
                   "total_nav": 50_000_000.0, "positions": []},
            "a": {
                "can_judge": False, "judgment": "数据不全、不能判",
                "reason_code": gate_dict["reason_code"],
                "reason": gate_dict["reason"],
                "judgment_gate": gate_dict,
                "tier": 0, "avg_cheapness": None, "top4": [],
                "a_budget": 50_000_000.0, "a_budget_cash": 50_000_000.0,
                "a_leg_value": 0.0, "positions": [],
                "missing_primary": [{
                    "asset": "hs300", "name": "沪深300",
                    "status": "数据不全、不能判",
                    "missing_indicator": "PE_TTM 5年分位",
                    "missing_date": "2017-12-29", "exit_ranking": True,
                    "note": gate_dict["reason"],
                }],
                "exited_ranking": ["hs300"],
                "next_eval_date": "2027-01-04",
            },
            "combined": {"total_capital": 100_000_000.0,
                         "total_positions_value": 0.0, "total_cash": 100_000_000.0,
                         "total_nav": 100_000_000.0, "cumulative_return_pct": 0.0},
        }],
        "combined": {"total_capital": 100_000_000.0, "total_positions_value": 0.0,
                     "total_cash": 100_000_000.0, "total_nav": 100_000_000.0,
                     "cumulative_return_pct": 0.0, "legs": []},
        "disclosures": [],
    }


# ---------------------------------------------------------------------------
# 0. 统一状态、原因码与“不产生产出”不变量
# ---------------------------------------------------------------------------

def test_gate_defines_four_reason_codes_and_no_output_invariant():
    assert set(JG.REASON_CODES) == {
        "primary_indicator_missing", "before_field_start",
        "not_applicable", "insufficient_sample",
    }
    gates = [
        JG.gate_primary_missing("主指标缺失：测试"),
        JG.check_field_start("valuation", "2017-12-29"),
        JG.pit_industry_history_gate(),
        JG.check_sample_size(29),
    ]
    assert [g.reason_code for g in gates] == list(JG.REASON_CODES)
    for g in gates:
        d = g.to_dict()
        assert d["status"] == "cannot_judge" and d["can_judge"] is False
        assert d["reason_code"] in JG.REASON_CODES and d["reason"]
        assert d["tier"] is None and d["quantity"] is None
        assert d["target_each"] is None and d["output"] is None
        JG.assert_cannot_judge_has_no_output(d)
    # 边界：恰好到起始日/样本量 30 判为可判
    assert JG.check_field_start("valuation", "2018-01-02").can_judge
    assert JG.check_field_start("stock_amount", "2021-01-04").can_judge
    assert JG.check_sample_size(30).can_judge
    # 不能判却带档位 -> 断言必须报错（可证伪）
    bad = {**JG.check_sample_size(29).to_dict(), "tier": 0}
    with pytest.raises(AssertionError):
        JG.assert_cannot_judge_has_no_output(bad)


# ---------------------------------------------------------------------------
# 1. 主指标缺失 -> primary_indicator_missing
# ---------------------------------------------------------------------------

def test_primary_missing_a_snapshot_and_decision_produce_no_tier_or_quantity():
    cal = ["2026-12-23", "2026-12-24"]
    cheap = {"2026-12-23": {"zz1000": 10, "hongli": 10, "growth": 10,
                            "cycle": 10, "bond": 10},
             "2026-12-24": {a: 95 for a in ASSET_SPECS}}
    data = _a_data(cal, cheap_by_date=cheap)
    assert data.indicator("hs300", "2026-12-23") is None
    snap = data.snapshot("2026-12-23")
    assert snap["can_judge"] is False and snap["judgment"] == "数据不全、不能判"
    assert snap["reason_code"] == "primary_indicator_missing"
    assert snap["gate"]["reason_code"] == "primary_indicator_missing"
    assert snap["triggered_tier"] is None
    assert snap["avg_cheapness"] is None and snap["top4"] == []
    assert snap["exited_ranking"] == ["hs300"]
    JG.assert_cannot_judge_has_no_output(snap["gate"])

    res = ALeg(data, start_date="2026-12-24", initial_build_date="2026-12-24",
               initial_budget=50_000_000.0).run()
    assert res.trades == [] and res.final_positions == []
    assert res.daily[-1]["tier"] == 0
    ev = next(e for e in res.events if e["type"] == "initial_build")
    assert ev["status"] == "cannot_judge"
    assert ev["reason_code"] == "primary_indicator_missing"
    assert ev["triggered_tier"] is None and ev["target_each"] is None
    assert ev["assets"] == [] and ev["actions"] == []


def test_primary_missing_a_addon_ma_missing_is_cannot_judge_and_no_buy():
    cal = ["2026-12-31", "2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07", "2027-01-08"]
    cheap = {d: {"hs300": 35, "zz1000": 35, "hongli": 35, "growth": 35,
                 "cycle": 80, "bond": 90} for d in cal}
    levels = {a: {d: 100.0 for d in cal} for a in ASSET_SPECS}
    levels["hs300"].update({
        "2027-01-04": 100.0, "2027-01-05": 201.0, "2027-01-06": 202.0,
        "2027-01-07": 90.0, "2027-01-08": 88.0,
    })
    data = _a_data(cal, cheap_by_date=cheap, levels=levels)
    data.ma60["hs300"].pop("2027-01-06")  # 加仓判定所需 60 日均线在信号日缺失
    res = ALeg(data, start_date="2027-01-04", initial_build_date="2027-01-04",
               initial_budget=50_000_000.0).run()
    assert any(t["date"] == "2027-01-06" and t["asset"] == "hs300"
               and t["side"] == "SELL" for t in res.trades)
    ev = [e for e in res.events
          if e["type"] == "data_missing" and e.get("date") == "2027-01-07"
          and e.get("asset") == "hs300"]
    assert ev, "加仓判定缺 60 日均线必须显式记录，不得静默当作未触发"
    assert ev[0]["status"] == "cannot_judge"
    assert ev[0]["reason_code"] == "primary_indicator_missing"
    assert "60日均线" in ev[0]["detail"]
    assert not any(t["date"] == "2027-01-07" and t["asset"] == "hs300"
                   for t in res.trades)


def test_primary_missing_v2_missing_valuation_is_cannot_judge_not_empty_pool():
    cal = ["2026-12-23", "2026-12-24"]
    data = _v2_market(calendar=cal, full_data=False)
    res = V2PaperLeg(data, start_date="2026-12-24",
                     initial_build_date="2026-12-24",
                     initial_cash=50_000_000.0).run()
    assert res.trades == [] and res.final_positions == []
    ev = next(e for e in res.events if e["type"] == "cannot_judge")
    assert ev["reason_code"] == "primary_indicator_missing"
    assert ev["judgment_gate"]["status"] == "cannot_judge"
    assert ev["judgment_gate"]["output"] is None
    stat = res.rebalance_stats[-1]
    assert stat["status"] == "cannot_judge"
    assert stat["selected_codes"] == [] and stat["target_weight"] is None
    JG.assert_cannot_judge_has_no_output(ev["judgment_gate"])


# ---------------------------------------------------------------------------
# 2. 落在字段起始日之前 -> before_field_start
# ---------------------------------------------------------------------------

def test_before_field_start_a_snapshot_blocks_even_when_values_exist():
    # 2017-12-29 早于估值起始日 2018-01-02；故意塞入便宜度值，旧逻辑会据此算出 3 档
    cal = ["2017-12-29", "2018-01-02"]
    cheap_before = {a: 10 for a in ASSET_SPECS}
    data = _a_data(
        cal,
        cheap_by_date={"2017-12-29": cheap_before,
                       "2018-01-02": cheap_before},
        levels={a: {"2017-12-29": 100.0, "2018-01-02": 100.0} for a in ASSET_SPECS},
    )
    snap = data.snapshot("2017-12-29")
    assert snap["can_judge"] is False
    assert snap["reason_code"] == "before_field_start"
    assert snap["gate"]["field"] == "valuation"
    assert snap["gate"]["field_start"] == "2018-01-02"
    assert snap["triggered_tier"] is None and snap["top4"] == []
    assert snap["avg_cheapness"] is None

    res = ALeg(data, start_date="2018-01-02", initial_build_date="2018-01-02",
               initial_budget=50_000_000.0).run()
    assert res.trades == [] and res.final_positions == []
    ev = next(e for e in res.events if e["type"] == "initial_build")
    assert ev["status"] == "cannot_judge"
    assert ev["reason_code"] == "before_field_start"
    assert ev["triggered_tier"] is None and ev["target_each"] is None


def test_before_field_start_market_temperature_20210104_and_page_reason_code(tmp_path):
    db, bench = _tiny_db_with_tiny_history(tmp_path)
    doc = MT.compute_market_temperature("2020-12-31", db_path=db, benchmark_path=bench)
    t = doc["temperature"]
    assert t["available"] is False and t["value"] is None
    assert t["reason_code"] == "before_field_start"
    assert t["judgment_gate"]["field"] == "stock_amount"
    assert t["judgment_gate"]["field_start"] == "2021-01-04"
    assert "2021-01-04" in t["reason"]
    v = doc["volume"]
    assert v["available"] is False and v["ma20_yuan"] is None
    assert v["reason_code"] == "before_field_start"
    JG.assert_cannot_judge_has_no_output(t["judgment_gate"])
    JG.assert_cannot_judge_has_no_output(v["judgment_gate"])

    card = SG.render_market_temperature({"market_temperature": doc,
                                         "market_temperature_err": None})
    assert "before_field_start" in card
    assert "2021-01-04" in card
    assert "不能判" in SG.visible_plain_text(card)
    assert SG.market_temperature_plain_problems(card) == []


def test_before_field_start_v2_signal_blocks_before_valuation_start():
    cal = ["2017-12-28", "2017-12-29"]
    data = _v2_market(calendar=cal, valuation_dates=["2017-12-28"])
    res = V2PaperLeg(data, start_date="2017-12-28",
                     initial_build_date="2017-12-29",
                     initial_cash=50_000_000.0).run()
    assert res.trades == [] and res.final_positions == []
    ev = next(e for e in res.events if e["type"] == "cannot_judge")
    assert ev["reason_code"] == "before_field_start"
    assert ev["judgment_gate"]["field"] == "valuation"
    assert ev["judgment_gate"]["field_start"] == "2018-01-02"
    assert res.rebalance_stats[-1]["target_weight"] is None


# ---------------------------------------------------------------------------
# 3. 口径不适用 -> not_applicable（无 PIT 历史行业分类、无北交所覆盖）
# ---------------------------------------------------------------------------

def test_not_applicable_pit_industry_history_returns_no_output():
    gate = JG.pit_industry_history_gate()
    d = gate.to_dict()
    assert d["status"] == "cannot_judge"
    assert d["reason_code"] == "not_applicable"
    assert d["scope"] == "pit_industry_history"
    assert "PIT" in d["reason"]
    assert d["output"] is None and d["tier"] is None and d["quantity"] is None
    JG.assert_cannot_judge_has_no_output(d)


def test_not_applicable_bse_stock_is_not_selected_or_traded():
    cal = ["2026-12-23", "2026-12-24"]
    bse_code = "830799.BJ"
    data = _v2_market(calendar=cal, stocks_extra={bse_code: "北交所"})
    res = V2PaperLeg(data, start_date="2026-12-24",
                     initial_build_date="2026-12-24",
                     initial_cash=50_000_000.0).run()
    buys = [t for t in res.trades if t["side"] == "buy"]
    assert len(buys) == 5, "北交所标的不得被当成普通标的买入"
    assert not any(t["code"] == bse_code for t in res.trades)
    assert not any(p["code"] == bse_code for p in res.final_positions)
    ev = next(e for e in res.events
              if e["type"] == "cannot_judge" and e.get("code") == bse_code)
    assert ev["reason_code"] == "not_applicable"
    assert ev["judgment_gate"]["scope"] == "bse_coverage"
    assert ev["judgment_gate"]["output"] is None
    stat = res.rebalance_stats[-1]
    assert bse_code not in stat["selected_codes"]
    JG.assert_cannot_judge_has_no_output(ev["judgment_gate"])


def test_not_applicable_pit_industry_surfaced_in_v2_trial_report():
    cal = ["2026-12-21", "2026-12-22"]
    data = _v2_market(calendar=cal, valuation_dates=["2026-12-21"])
    res = compute_v2_trial_signal(data, signal_date="2026-12-21",
                                  trade_date="2026-12-22",
                                  initial_cash=50_000_000.0)
    assert res["status"] == "ok"
    pit_gates = [g for g in res["applicability_gates"]
                 if g.get("scope") == "pit_industry_history"]
    assert len(pit_gates) == 1
    assert pit_gates[0]["status"] == "cannot_judge"
    assert pit_gates[0]["reason_code"] == "not_applicable"
    assert pit_gates[0]["output"] is None
    assert res["judgment_gate"]["status"] == "ok"


# ---------------------------------------------------------------------------
# 4. 样本不足 N<30 -> insufficient_sample
# ---------------------------------------------------------------------------

def test_insufficient_sample_gate_n_lt_30_cannot_judge():
    g29 = JG.check_sample_size(29)
    assert g29.status == "cannot_judge"
    assert g29.reason_code == "insufficient_sample"
    assert g29.n == 29 and g29.min_n == 30
    JG.assert_cannot_judge_has_no_output(g29.to_dict())
    assert JG.check_sample_size(30).can_judge


def test_insufficient_sample_benchmarks_gate_and_temperature_validation(tmp_path):
    # A 失败判据：61 个月末只凑出 N=1 个 5 年窗口 <30 -> 样本闸门不能判、不产出可用结论
    dates = []
    y, m = 2027, 1
    for _ in range(61):
        dates.append(f"{y:04d}-{m:02d}-28")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    daily = [{"date": d, "a_budget": 50_000_000.0 * (1.05 ** (i / 12))}
             for i, d in enumerate(dates)]
    bench = {d: 100.0 * (1.08 ** (i / 12)) for i, d in enumerate(dates)}
    a_res = evaluate_a_failure_criteria(daily, bench)
    sg = a_res["sample_gate"]
    assert sg["status"] == "cannot_judge"
    assert sg["reason_code"] == "insufficient_sample"
    assert sg["n"] == 1 and sg["min_n"] == 30
    assert sg["output"] is None
    JG.assert_cannot_judge_has_no_output(sg)

    # v2 失败判据：完整 3 年滚动段 N=0 <30
    v2_res = evaluate_v2_failure_criteria([], 50_000_000.0, {}, {})
    vg = v2_res["sample_gate"]
    assert vg["status"] == "cannot_judge" and vg["reason_code"] == "insufficient_sample"
    assert vg["output"] is None

    # 市场体温验证六格最大 N=16 <30 -> 验证闸门不能判，不产出可用于仓位的结论
    db, bench_path = _tiny_db_with_tiny_history(tmp_path)
    doc = MT.compute_market_temperature("2021-01-04", db_path=db,
                                        benchmark_path=bench_path)
    val_gate = doc["validation_gate"]
    assert val_gate["status"] == "cannot_judge"
    assert val_gate["reason_code"] == "insufficient_sample"
    assert val_gate["n"] == 16 and val_gate["min_n"] == 30
    assert val_gate["output"] is None
    assert doc["validated"] is False
    JG.assert_cannot_judge_has_no_output(val_gate)


# ---------------------------------------------------------------------------
# 5. 下游：页面 / 日报 / 账本如实显示，不被替代值顶掉
# ---------------------------------------------------------------------------

def test_a_page_shows_gate_reason_code_and_never_falls_back_to_trial_avg(tmp_path):
    gate = JG.check_field_start("valuation", "2017-12-29", scope="a_leg_snapshot")
    state = _ledger_state_with_gate(gate.to_dict())
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    view = SG.normalize_state(state, path, None)
    assert view["a"]["reason_code"] == "before_field_start"
    assert view["a"]["gate"]["status"] == "cannot_judge"
    ctx = {
        "state": view,
        "trial": {"a_trial": {"avg_cheapness": 10.0,
                              "top4": [{"asset": "hs300", "name": "沪深300",
                                        "cheapness": 10.0}]}},
        "trial_err": None, "abt": {},
        "as_of": "2026-12-25", "next_a_event": "2027-01-04", "a_signal": "2026-12-31",
        "next_v2_event": "2026-12-31", "v2_signal": "2026-12-30",
    }
    plain = SG._plain_a(ctx)
    assert "数据不全、不能判" in plain
    assert "这一天早于该数据开始提供的日期" in plain
    assert "before_field_start" not in plain  # 原因码只放折叠技术区
    assert "10.00%" not in plain  # 不许被试算快照的替代值顶掉
    assert "分位" not in SG.visible_plain_text(plain)
    full = SG.render_a(ctx)
    assert "before_field_start" in full
    assert "落在字段起始日之前" in full
    assert "不产出档位与数量" in full


def test_daily_report_gate_helper_propagates_all_four_categories():
    sys.path.insert(0, str(ROOT / "scripts"))
    import daily_update as du  # noqa: PLC0415
    early = du.evaluate_judgment_gates(
        "2017-12-29", active_n=10, raw_rows=10, valuation_rows=10,
    )
    codes = set(early["cannot_judge_codes"])
    assert {"before_field_start", "not_applicable", "insufficient_sample"} <= codes
    assert early["status"] == "cannot_judge"
    for g in early["gates"]:
        assert g["status"] == "cannot_judge"
        assert g["reason_code"] in JG.REASON_CODES
        assert g["output"] is None and g["tier"] is None and g["quantity"] is None
    # 字段起始日边界：2018-01-02 估值已可用，但个股成交额仍未到 2021-01-04
    boundary = du.evaluate_judgment_gates(
        "2018-01-02", active_n=40, raw_rows=40, valuation_rows=40,
    )
    fields = {g.get("field") for g in boundary["gates"]
              if g.get("reason_code") == "before_field_start"}
    assert fields == {"stock_amount"}
    # 主指标缺失：活跃股/日线/估值整日 0 行
    missing = du.evaluate_judgment_gates(
        "2026-12-22", active_n=40, raw_rows=0, valuation_rows=0,
    )
    assert "primary_indicator_missing" in missing["cannot_judge_codes"]
    # 北交所无覆盖：活跃股含北交所代码 -> not_applicable 且带代码
    bse = du.evaluate_judgment_gates(
        "2026-12-22", active_n=40, raw_rows=40, valuation_rows=40,
        active_codes=["000001.SZ", "830799.BJ"], boards={},
    )
    bse_gates = [g for g in bse["gates"] if g.get("scope") == "bse_coverage"]
    assert len(bse_gates) == 1
    assert bse_gates[0]["reason_code"] == "not_applicable"
    assert "830799.BJ" in bse_gates[0]["codes"]
    assert bse_gates[0]["output"] is None


def test_site_health_shows_daily_report_gate_reason_code():
    report = {
        "date": "2017-12-29", "status": "ok", "exit_code": 0,
        "generated_at": "2017-12-29T23:00:00", "failure_list": [],
        "fetched": {"active_n": 10, "raw_rows": 10, "raw_coverage": 1.0,
                    "raw_missing_rate": 0.0, "valuation_rows": 10,
                    "valuation_missing_n": 0, "valuation_removed_n": 0,
                    "raw_no_data": []},
        "db_post": {"integrity_check": "ok", "raw_bars_date": 10,
                    "valuation_daily_date": 10, "raw_duplicate_rows": 0,
                    "valuation_duplicate_rows": 0},
        "judgment_gate": {
            "status": "cannot_judge",
            "cannot_judge_codes": ["before_field_start", "insufficient_sample",
                                   "not_applicable"],
            "blocking_codes": ["before_field_start", "insufficient_sample"],
            "gates": [
                {"status": "cannot_judge", "reason_code": "before_field_start",
                 "reason_label": "落在字段起始日之前", "field": "valuation",
                 "reason": "估值自 2018-01-02 起才有值"},
                {"status": "cannot_judge", "reason_code": "insufficient_sample",
                 "reason_label": "样本不足", "scope": "daily_update:active_universe",
                 "reason": "样本不足：N=10 < 30"},
            ],
        },
    }
    ctx = {"report": report, "report_path": Path("/tmp/x.json"),
           "report_err": None, "repair": {}, "timer": {"crontab_bin": None,
                                                      "note": "测试桩"},
           "return_placeholder": None}
    html = SG.render_health(ctx)
    assert "before_field_start" in html and "insufficient_sample" in html
    visible = SG.visible_plain_text(html)
    assert "不能判" in visible
    assert "样本数量太少" in visible
    assert "pp" not in visible.lower()
    assert "not_applicable" not in visible  # 原因码只放折叠技术区
    assert "not_applicable" in html


def test_visible_plain_text_never_contains_pp_when_not_applicable_gate(tmp_path):
    """钉住：可见白话正文不出现 pp（not_applicable 等原因码只能放折叠技术区）。"""
    gate = JG.pit_industry_history_gate().to_dict()
    state = _ledger_state_with_gate(gate)
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    view = SG.normalize_state(state, path, None)
    ctx_a = {
        "state": view, "trial": {}, "trial_err": None, "abt": {},
        "as_of": "2026-12-25", "next_a_event": "2027-01-04", "a_signal": "2026-12-31",
        "next_v2_event": "2026-12-31", "v2_signal": "2026-12-30",
    }
    plain_a = SG._plain_a(ctx_a)
    assert "pp" not in SG.visible_plain_text(plain_a).lower()
    assert "not_applicable" not in SG.visible_plain_text(plain_a)
    full_a = SG.render_a(ctx_a)
    assert "pp" not in SG.visible_plain_text(full_a).lower()
    assert "not_applicable" in full_a
    report = {
        "date": "2026-12-25", "status": "ok", "exit_code": 0,
        "generated_at": "2026-12-25T23:00:00", "failure_list": [],
        "fetched": {"active_n": 100, "raw_rows": 100, "raw_coverage": 1.0,
                    "raw_missing_rate": 0.0, "valuation_rows": 100,
                    "valuation_missing_n": 0, "valuation_removed_n": 0,
                    "raw_no_data": []},
        "db_post": {"integrity_check": "ok", "raw_bars_date": 100,
                    "valuation_daily_date": 100, "raw_duplicate_rows": 0,
                    "valuation_duplicate_rows": 0},
        "judgment_gate": {
            "status": "cannot_judge",
            "cannot_judge_codes": ["not_applicable"],
            "blocking_codes": [],
            "gates": [{"status": "cannot_judge", "reason_code": "not_applicable",
                       "reason_label": "口径不适用", "scope": "pit_industry_history",
                       "reason": "口径不适用：无 PIT 历史行业分类"}],
        },
    }
    ctx_h = {"report": report, "report_path": Path("/tmp/x.json"),
             "report_err": None, "repair": {}, "timer": {"crontab_bin": None,
                                                        "note": "测试桩"}}
    health = SG.render_health(ctx_h)
    visible_h = SG.visible_plain_text(health)
    assert "pp" not in visible_h.lower()
    assert "not_applicable" not in visible_h
    assert "not_applicable" in health
    assert "历史资料不适用" in visible_h


# ---------------------------------------------------------------------------
# 6. 温度不得影响仓位：代码级断言
# ---------------------------------------------------------------------------

def test_temperature_isolation_code_assertion_passes_and_catches_wiring():
    # 现有判定/仓位模块干净
    JG.assert_temperature_not_affecting_positions()
    # 故意加入温度导入/变量：扫描器必须能抓到（可证伪；变异验证也会真改源码测）
    refs_import = JG.find_temperature_references({
        "paper_trading.a_leg": "from . import market_temperature as MT\n",
    })
    assert any("market_temperature" in r for r in refs_import)
    refs_var = JG.find_temperature_references({
        "paper_trading.a_leg": "def f(temperature=None):\n    return temperature\n",
    })
    assert refs_var
    refs_attr = JG.find_temperature_references({
        "paper_trading.a_leg": "x = ctx.get('market_temperature')\n",
    })
    assert refs_attr
