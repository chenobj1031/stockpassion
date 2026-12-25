"""v2 试运行信号测试：缺数据拦截（查不到，不用旧数据替代）、有数据时按规则试算。"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from paper_trading import config as C  # noqa: E402
from paper_trading.trial_run_v2 import build_trial_v2_payload, render_trial_v2_markdown  # noqa: E402
from paper_trading.v2_trial import (  # noqa: E402
    compute_v2_trial_signal, inspect_v2_db_coverage,
)
from stockpassion.value_v2.data import MarketData, StockInfo  # noqa: E402

FIXTURE_RAW = ROOT / "tests" / "fixtures" / "paper_trading" / "raw"


def _make_dbs(tmp_path: Path, *, raw_dates=("2026-12-17", "2026-12-18"),
              valuation_dates=("2026-12-17", "2026-12-18")) -> tuple[Path, Path]:
    value_db = tmp_path / "value_market.db"
    inputs_db = tmp_path / "v2_inputs.db"
    conn = sqlite3.connect(value_db)
    conn.executescript("""
        CREATE TABLE stocks(code TEXT PRIMARY KEY, name TEXT, board TEXT, list_date TEXT,
            delist_date TEXT, status TEXT, is_financial INTEGER, industry TEXT);
        CREATE TABLE raw_bars(code TEXT, trade_date TEXT, open REAL, close REAL, volume INTEGER);
        CREATE TABLE valuation_daily(code TEXT, trade_date TEXT, close_price REAL,
            total_shares REAL, total_market_cap REAL, pe_ttm REAL, pb_mrq REAL);
    """)
    conn.executemany("INSERT INTO stocks VALUES (?,?,?,?,?,?,?,?)", [
        ("000001.SZ", "测试", "沪主板", "2010-01-01", None, "listed", 0, "机械"),
    ])
    for d in raw_dates:
        conn.execute("INSERT INTO raw_bars VALUES ('000001.SZ', ?, 10, 10, 1000)", (d,))
    for d in valuation_dates:
        conn.execute("INSERT INTO valuation_daily VALUES ('000001.SZ', ?, 10, 100, 1000, 10, 1)", (d,))
    conn.commit()
    conn.close()
    iconn = sqlite3.connect(inputs_db)
    iconn.executescript("""
        CREATE TABLE delist_consolidation(code TEXT);
        CREATE TABLE stock_industry_current(code TEXT);
    """)
    iconn.execute("INSERT INTO delist_consolidation VALUES ('000001.SZ')")
    iconn.execute("INSERT INTO stock_industry_current VALUES ('000001.SZ')")
    iconn.commit()
    iconn.close()
    return value_db, inputs_db


def test_inspect_coverage_blocks_missing_signal_and_trade_dates(tmp_path):
    value_db, inputs_db = _make_dbs(tmp_path)
    cov = inspect_v2_db_coverage(
        value_db=value_db, inputs_db=inputs_db,
        exclusions_csv=ROOT / "v2_exclusions.csv",
        signal_date="2026-12-21", trade_date="2026-12-22",
    )
    assert cov["ready"] is False
    assert "查不到" in cov["status"]
    assert cov["coverage"]["raw_bars_max"] == "2026-12-18"
    assert cov["coverage"]["valuation_daily_max"] == "2026-12-18"
    assert cov["coverage"]["raw_bars_at_signal_date"] == 0
    assert cov["coverage"]["raw_bars_at_trade_date"] == 0
    assert {(m["item"], m["date"]) for m in cov["missing"]} == {
        ("valuation_daily", "2026-12-21"),
        ("raw_bars", "2026-12-21"),
        ("raw_bars", "2026-12-22"),
    }
    assert cov["exclusions_count"] == 19


def test_inspect_coverage_ready_when_dates_present(tmp_path):
    value_db, inputs_db = _make_dbs(
        tmp_path, raw_dates=("2026-12-21", "2026-12-22"),
        valuation_dates=("2026-12-21", "2026-12-22"),
    )
    cov = inspect_v2_db_coverage(
        value_db=value_db, inputs_db=inputs_db,
        exclusions_csv=ROOT / "v2_exclusions.csv",
        signal_date="2026-12-21", trade_date="2026-12-22",
    )
    assert cov["ready"] is True and cov["missing"] == [] and cov["status"] == "ok"


def _report(report_date: str, effective_date: str) -> dict:
    return {
        "report_date": report_date, "report_type": "年报",
        "notice_date": effective_date, "effective_date": effective_date,
        "parent_net_profit": 100.0, "netcash_operate": 80.0,
        "total_parent_equity": 1000.0, "total_assets": 2000.0,
        "total_liabilities": 500.0,
    }


def _synthetic_market(n: int = 20, *, same_industry: bool = False):
    signal_date, trade_date = "2026-12-21", "2026-12-22"
    calendar = [signal_date, trade_date]
    stocks, reports, actions, actions_by_ex, raw = {}, {}, {}, {}, {}
    for i in range(n):
        code = f"{i + 1:06d}.SZ"
        ind = "机械" if same_industry else f"行业{i + 1}"
        stocks[code] = StockInfo(
            code=code, name=f"股票{i + 1}", board="沪主板", list_date="2010-01-01",
            delist_date=None, status="listed", is_financial=False,
            industry=ind, action_status="covered",
        )
        reports[code] = [
            _report("2022-12-31", "2023-04-01"),
            _report("2023-12-31", "2024-04-01"),
            _report("2024-12-31", "2025-04-01"),
        ]
        actions[code] = [{"action_type": "cash_dividend", "ex_date": "2026-06-01",
                          "cash_per_share": 0.2}]
        actions_by_ex.setdefault("2026-06-01", []).append((code, actions[code][0]))
        raw[code] = {
            signal_date: (10.0, 10.0, 1000),
            trade_date: (10.0, 10.5, 1000),
        }
    valuation = {signal_date: {
        code: {"close_price": 10.0, "total_shares": 100.0,
               "total_market_cap": 1000.0, "pe_ttm": 10.0, "pb_mrq": 1.0}
        for code in stocks
    }}
    return MarketData(
        stocks=stocks, risk={}, consolidation={}, reports=reports, actions=actions,
        actions_by_ex_date=actions_by_ex, raw=raw, valuation=valuation,
        calendar=calendar, cal_index={d: i for i, d in enumerate(calendar)},
        benchmark_h00300={}, benchmark_h00922={}, exclusions=set(),
    )


def test_compute_v2_trial_signal_20_names_weights_and_t_close():
    data = _synthetic_market(20)
    res = compute_v2_trial_signal(
        data, signal_date="2026-12-21", trade_date="2026-12-22",
        initial_cash=50_000_000.0,
    )
    assert res["status"] == "ok" and res["non_rebalance_dry_run"] is True
    assert res["n_pool"] == 20 and res["hard_pass_n"] == 20
    assert res["score_ge_60_n"] == 20 and res["top30_n"] == 20
    assert res["selected_n"] == 20
    assert res["target_weight"] == pytest.approx(0.05)
    assert res["cash_ratio"] == pytest.approx(0.0)
    assert res["constraints_ok"] is True
    assert len(res["target_list"]) == 20
    assert all(t["target_weight"] == pytest.approx(0.05) for t in res["target_list"])
    assert all(t["t_close"] == pytest.approx(10.5) for t in res["target_list"])
    assert all(t["target_value"] == pytest.approx(2_500_000.0) for t in res["target_list"])
    assert all(w <= 0.25 + 1e-12 for w in res["industry_weights"].values())
    assert res["trades_executed"] == 0 and res["real_orders"] == 0


def test_compute_v2_trial_signal_industry_cap_leaves_cash():
    data = _synthetic_market(20, same_industry=True)
    res = compute_v2_trial_signal(
        data, signal_date="2026-12-21", trade_date="2026-12-22",
        initial_cash=50_000_000.0,
    )
    # 单行业 25% 上限，单票 5% -> 最多 5 只，其余留现金
    assert res["selected_n"] == 5
    assert res["target_weight"] == pytest.approx(0.05)
    assert res["industry_weights"]["机械"] == pytest.approx(0.25)
    assert res["cash_ratio"] == pytest.approx(0.75)
    assert res["constraints_ok"] is True


def test_trial_v2_payload_blocked_reports_charkoudao_and_combines_a(tmp_path):
    value_db, inputs_db = _make_dbs(tmp_path)
    payload = build_trial_v2_payload(
        value_db=value_db, inputs_db=inputs_db,
        exclusions_csv=ROOT / "v2_exclusions.csv", raw_dir=FIXTURE_RAW,
        repo_root=ROOT, signal_date="2026-12-21", trade_date="2026-12-22",
        generated_on="2026-12-23",
    )
    assert payload["meta"]["disclaimer"] == C.DISCLAIMER
    assert "不构成投资建议" in payload["meta"]["not_real_order_note"]
    assert payload["no_orders"]["simulated_trades"] == 0
    assert payload["no_orders"]["real_orders"] == 0
    v2 = payload["v2_trial"]
    assert "查不到" in v2["status"]
    assert v2["reason_code"] == "primary_indicator_missing"
    assert v2["judgment_gate"]["status"] == "cannot_judge"
    assert v2["judgment_gate"]["output"] is None
    assert v2["eligible_pool_n"] == "查不到"
    assert v2["hard_pass_n"] == "查不到"
    assert v2["target_list"] == "查不到"
    assert v2["cash_ratio"] is None
    assert v2["exclusions_19"]["count"] == 19
    assert len(v2["data_missing"]) == 3
    a = payload["a_trial"]
    assert a["tier"] == 0
    assert a["avg_cheapness"] == pytest.approx(45.966047, abs=1e-4)
    comb = payload["combined_snapshot"]
    assert comb["total_capital"] == 100_000_000.0
    assert len(comb["legs"]) == 2
    assert comb["trades_executed"] == 0 and comb["real_orders"] == 0
    md = render_trial_v2_markdown(payload)
    assert "模拟盘、非实盘、不构成投资建议" in md
    assert "查不到" in md and "2026-12-21" in md and "2026-12-22" in md
    assert "不能判原因码：**primary_indicator_missing**" in md
    assert "0 笔模拟成交、0 笔真实委托" in md
