"""全市场合并库与回测费用汇总测试。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from stockpassion.value_pilot import store  # noqa: E402
import merge_value_market_db as merge  # noqa: E402
import run_value_backtest_full as full  # noqa: E402


def _mini_db(path: Path, code: str, status: str, delist_date: str | None, close: float) -> None:
    conn = store.connect(path)
    store.init_schema(conn)
    store.upsert_stock_life(conn, [{
        "code": code, "list_date": "2010-01-01", "delist_date": delist_date,
        "board": "深主板", "status": status, "source": "pit"}])
    store.upsert_stocks(conn, [{
        "code": code, "name": code, "board": "深主板", "list_date": "2010-01-01",
        "delist_date": delist_date, "status": status, "is_financial": 0,
        "strata_json": "[]", "notes_json": "[]", "source": "pit"}])
    store.upsert_raw_bars(conn, [{
        "code": code, "trade_date": "2021-01-04", "open": close, "high": close,
        "low": close, "close": close, "volume": 100, "amount": 100.0, "source": "raw_db"}])
    store.upsert_valuation(conn, [{
        "code": code, "trade_date": "2021-01-04", "close_price": close,
        "pe_ttm": 10.0, "pb_mrq": 1.0, "source": "x"}])
    store.upsert_benchmark(conn, [{
        "trade_date": "2021-01-04", "close": 1000.0, "change_pct": 0.0, "source": "raw"}])
    store.upsert_validation(conn, [{
        "check_name": "valuation_vs_raw", "n": 1,
        "summary_json": json.dumps({"code": code})}])
    conn.close()


def test_merge_databases_combines_active_and_delisted(tmp_path):
    active = tmp_path / "active.db"
    delisted = tmp_path / "delisted.db"
    out = tmp_path / "market.db"
    _mini_db(active, "000001.SZ", "listed", None, 10.0)
    _mini_db(delisted, "600001.SH", "delisted", "2021-08-30", 2.0)
    res = merge.merge_databases(active, delisted, out)
    assert res["counts"]["stocks"] == 2
    assert res["counts"]["stock_life"] == 2
    assert res["counts"]["valuation_daily"] == 2
    assert res["counts"]["raw_bars"] == 2
    assert res["stock_life_status"] == {"listed": 1, "delisted": 1}
    conn = store.connect(out, readonly=True)
    codes = {r[0] for r in conn.execute("SELECT code FROM stocks")}
    assert codes == {"000001.SZ", "600001.SH"}
    checks = {r[0] for r in conn.execute("SELECT check_name FROM validation_log")}
    assert "valuation_vs_raw" in checks and "delisted_valuation_vs_raw" in checks
    conn.close()


def test_compact_loader_matches_engine_loader(tmp_path):
    from stockpassion.value_pilot import engine

    db = tmp_path / "mini.db"
    conn = store.connect(db)
    store.init_schema(conn)
    store.upsert_stock_life(conn, [
        {"code": "000001.SZ", "list_date": "2010-01-01", "delist_date": None,
         "board": "深主板", "status": "listed", "source": "pit"},
        {"code": "600001.SH", "list_date": "2010-01-01", "delist_date": "2021-06-01",
         "board": "沪主板", "status": "delisted", "source": "pit"},
    ])
    store.upsert_stocks(conn, [
        {"code": "000001.SZ", "name": "A", "board": "深主板", "list_date": "2010-01-01",
         "delist_date": None, "status": "listed", "is_financial": 0,
         "strata_json": "[]", "notes_json": "[]", "source": "pit"},
        {"code": "600001.SH", "name": "B", "board": "沪主板", "list_date": "2010-01-01",
         "delist_date": "2021-06-01", "status": "delisted", "is_financial": 0,
         "strata_json": "[]", "notes_json": "[]", "source": "pit"},
    ])
    store.upsert_raw_bars(conn, [
        {"code": "000001.SZ", "trade_date": "2021-01-04", "open": 10.0, "high": 11.0,
         "low": 9.0, "close": 10.5, "volume": 1000, "amount": 10500.0, "source": "raw"},
        {"code": "600001.SH", "trade_date": "2021-01-04", "open": 2.0, "high": 2.1,
         "low": 1.9, "close": 2.0, "volume": 500, "amount": 1000.0, "source": "raw"},
    ])
    store.upsert_valuation(conn, [
        {"code": "000001.SZ", "trade_date": "2021-01-04", "close_price": 10.5,
         "pe_ttm": 10.0, "pb_mrq": 1.0, "total_market_cap": 1e9, "source": "x"},
    ])
    store.upsert_actions(conn, [{
        "code": "000001.SZ", "ex_date": "2021-06-02", "action_type": "cash_dividend",
        "cash_per_share": 0.1, "source": "cninfo", "verification_json": "{}"}])
    store.upsert_action_status(conn, [{
        "code": "000001.SZ", "status": "covered", "detail": "", "events_n": 1,
        "search_log_json": "{}", "checked_on": "2026-12-21"}])
    store.upsert_benchmark(conn, [{
        "trade_date": "2021-01-04", "close": 1000.0, "change_pct": 0.0, "source": "raw"}])
    conn.close()

    engine_data = engine.load_market_data(db)
    compact = full.load_market_data_compact(db)
    assert set(compact.stocks) == set(engine_data.stocks) == {"000001.SZ", "600001.SH"}
    assert compact.calendar == engine_data.calendar
    assert compact.benchmark == engine_data.benchmark
    assert compact.last_bar_before_delist == engine_data.last_bar_before_delist
    fv = engine_data.valuation["000001.SZ"][0]
    cv = compact.valuation["000001.SZ"][0]
    for key in ("trade_date", "close_price", "pe_ttm", "pb_mrq", "total_market_cap"):
        assert cv.get(key) == fv.get(key)
        assert cv[key] == fv[key]
    assert compact.raw["000001.SZ"]["2021-01-04"].get("close") == 10.5
    assert compact.raw["000001.SZ"]["2021-01-04"]["close"] == 10.5
    assert compact.raw["000001.SZ"]["2021-01-04"].get("volume") == 1000
    assert compact.actions["000001.SZ"] == engine_data.actions["000001.SZ"]
    assert compact.reports == engine_data.reports
    assert compact.stocks["000001.SZ"].action_status == "covered"


def test_summarize_costs_sums_trades_and_events():
    result = SimpleNamespace(
        trades=[
            {"side": "buy", "amount": 1000.0, "fees": 5.0, "commission": 5.0, "transfer": 0.0, "stamp": 0.0},
            {"side": "sell", "amount": 1200.0, "fees": 6.2, "commission": 5.0, "transfer": 0.0, "stamp": 1.2},
        ],
        events=[
            {"type": "cash_dividend", "cash": 30.0},
            {"type": "rights_issue", "cost": 20.0},
            {"type": "st_review", "cash": 999.0},
        ],
    )
    out = full.summarize_costs(result)
    assert out["trades"] == 2.0
    assert out["fees"] == 11.2
    assert out["commission"] == 10.0
    assert out["stamp"] == 1.2
    assert out["buy_amount"] == 1000.0 and out["sell_amount"] == 1200.0
    assert out["dividends"] == 30.0
    assert out["rights_cost"] == 20.0
