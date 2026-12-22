"""2018-2020 raw 补抓与真实停牌日估值清洗测试（不联网，使用真实报文 fixture）。"""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import date
from pathlib import Path

from stockpassion.calendar import TradingCalendar
from stockpassion.models import ADJUST_RAW
from stockpassion.sources import sina, tencent, ths
from stockpassion.value_pilot import store

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fixture(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def _calendar_days() -> list[date]:
    cal = TradingCalendar.from_json(FIX / "calendar_ths_1A0001_2018_2020.json")
    return list(cal.days())


def test_calendar_2018_2020_and_ths_payload_filter():
    days = _calendar_days()
    assert len(days) == 730
    assert days[0] == date(2018, 1, 2) and days[-1] == date(2020, 12, 31)
    assert {y: sum(1 for d in days if d.year == y) for y in (2018, 2019, 2020)} == {
        2018: 243, 2019: 244, 2020: 243}
    bars = ths.parse_payload(
        _fixture("ths_hs_600000_00_0.js"), code="600000.SH", adjust=ADJUST_RAW,
        date_from=date(2018, 1, 2), date_to=date(2020, 12, 31),
        include_turnover_rate=False)
    assert len(bars) == 730
    assert bars[0].trade_date == date(2018, 1, 2)
    assert bars[-1].trade_date == date(2020, 12, 31)
    assert bars[0].close == 12.72
    assert date(2021, 1, 4) not in {b.trade_date for b in bars}
    assert all(b.source == "ths" and b.turnover_rate is None for b in bars)


def test_process_code_ths_and_fallback_paths():
    mod = _load_script("fetch_raw_2018_2020")
    cal = _calendar_days()
    ths_text = _fixture("ths_hs_600000_00_0.js")
    tx = {y: _fixture(f"tencent_proxy_sh600000_raw_{y}.json") for y in (2018, 2019, 2020)}
    sina_text = _fixture("sina_sh600000_raw_3000.json")

    def ths_ok(url: str) -> str:
        return ths_text

    res = mod.process_code(
        "600000.SH", "1999-11-10", cal,
        ths_fetcher=ths_ok, tencent_fetcher=lambda u: tx[2018], sina_fetcher=lambda u: sina_text)
    assert res["status"] == "ok"
    assert res["rows"] == 730
    assert res["expected_days"] == 730
    assert res["missing_days"] == 0
    assert res["ths_rows"] == 730
    assert res["ths_error"] is None

    def ths_fail(url: str) -> str:
        raise RuntimeError("模拟同花顺不可用")

    def tx_by_year(url: str) -> str:
        for y in (2018, 2019, 2020):
            if f",{y}-01-01,{y}-12-31," in url:
                return tx[y]
        raise AssertionError(url)

    res2 = mod.process_code(
        "600000.SH", "1999-11-10", cal,
        ths_fetcher=ths_fail, tencent_fetcher=tx_by_year,
        sina_fetcher=lambda u: sina_text)
    assert res2["status"] == "ok_fallback"
    assert res2["rows"] == 730
    assert res2["base_tencent_rows"] == 730
    assert res2["ths_error"] and "模拟同花顺不可用" in res2["ths_error"]

    # 同花顺失败且腾讯/新浪均失败：标 unavailable，不估算
    def all_fail(url: str) -> str:
        raise RuntimeError("无数据")

    res3 = mod.process_code(
        "600000.SH", "1999-11-10", cal,
        ths_fetcher=all_fail, tencent_fetcher=all_fail, sina_fetcher=all_fail)
    assert res3["status"] == "unavailable"
    assert res3["rows"] == 0
    assert res3["expected_days"] == 730
    assert res3["bars"] == []

    # 2021 年才上市：2018-2020 自然无行情，标 not_listed
    res4 = mod.process_code(
        "600000.SH", "2021-01-04", cal,
        ths_fetcher=all_fail, tencent_fetcher=all_fail, sina_fetcher=all_fail)
    assert res4["status"] == "not_listed"
    assert res4["rows"] == 0
    assert res4["expected_days"] == 0


def test_clean_valuation_by_real_raw_dates_and_idempotent(tmp_path):
    clean = _load_script("clean_value_valuation_2018_2020")
    value_db = tmp_path / "value.db"
    raw_db = tmp_path / "raw.db"
    conn = store.connect(value_db)
    store.init_schema(conn)
    store.upsert_stocks(conn, [
        {"code": "000001.SZ", "name": "A", "board": "深主板", "list_date": "1991-04-03",
         "delist_date": None, "status": "listed", "is_financial": 0, "source": "test"},
        {"code": "000002.SZ", "name": "B", "board": "深主板", "list_date": "1991-01-29",
         "delist_date": None, "status": "listed", "is_financial": 0, "source": "test"},
    ])
    store.upsert_valuation(conn, [
        {"code": "000001.SZ", "trade_date": "2018-01-02", "close_price": 10.0,
         "pe_ttm": 10.0, "pb_mrq": 1.0, "total_market_cap": 1e9, "source": "test"},
        {"code": "000001.SZ", "trade_date": "2018-01-03", "close_price": 10.0,
         "pe_ttm": 10.0, "pb_mrq": 1.0, "total_market_cap": 1e9, "source": "test"},
        {"code": "000001.SZ", "trade_date": "2018-01-04", "close_price": 10.0,
         "pe_ttm": 10.0, "pb_mrq": 1.0, "total_market_cap": 1e9, "source": "test"},
        {"code": "000002.SZ", "trade_date": "2018-01-02", "close_price": 20.0,
         "pe_ttm": 20.0, "pb_mrq": 2.0, "total_market_cap": 2e9, "source": "test"},
    ])
    conn.commit()
    conn.close()

    rconn = sqlite3.connect(raw_db)
    rconn.executescript("""
        CREATE TABLE raw_bars (code TEXT, trade_date TEXT, open REAL, high REAL, low REAL,
            close REAL, volume INTEGER, amount REAL, source TEXT, PRIMARY KEY(code, trade_date));
        CREATE TABLE stock_coverage (code TEXT PRIMARY KEY, status TEXT, rows INTEGER,
            expected_days INTEGER, missing_days INTEGER, first_date TEXT, last_date TEXT,
            ths_error TEXT, fallback_errors TEXT);
        CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT);
    """)
    rconn.executemany(
        "INSERT INTO raw_bars VALUES (?,?,?,?,?,?,?,?,?)",
        [("000001.SZ", "2018-01-02", 10, 10, 10, 10, 100, None, "ths"),
         ("000001.SZ", "2018-01-03", 10, 10, 10, 10, 100, None, "ths")])
    rconn.executemany(
        "INSERT INTO stock_coverage VALUES (?,?,?,?,?,?,?,?,?)",
        [("000001.SZ", "ok", 2, 3, 1, "2018-01-02", "2018-01-03", None, "[]"),
         ("000002.SZ", "unavailable", 0, 3, 3, None, None, "查不到", "[]")])
    rconn.execute("INSERT INTO schema_meta VALUES ('raw_2018_2020_digest', 'abc')")
    rconn.commit()
    rconn.close()

    report_path = tmp_path / "report.json"
    cal_db = tmp_path / "calendar.db"
    cconn = sqlite3.connect(cal_db)
    cconn.execute("CREATE TABLE trading_days (day TEXT PRIMARY KEY)")
    cconn.executemany(
        "INSERT INTO trading_days VALUES (?)",
        [("2021-04-30",), ("2021-05-06",)])
    cconn.commit()
    cconn.close()
    import subprocess, sys, os
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), PYTHONDONTWRITEBYTECODE="1")
    cmd = [sys.executable, str(ROOT / "scripts" / "clean_value_valuation_2018_2020.py"),
           "--value-db", str(value_db), "--raw-db", str(raw_db),
           "--report", str(report_path), "--calendar-db", str(cal_db)]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    rep = json.loads(report_path.read_text(encoding="utf-8"))
    assert rep["removed_this_run_rows"] == 1
    assert rep["removed_this_run_stocks"] == 1
    assert rep["removed_table_total_rows_2018_2020"] == 1
    assert rep["unavailable_stocks"] == ["000002.SZ"]
    assert rep["unavailable_valuation_rows_2018_2020"] == 1
    assert rep["pre2021_remaining_rows"] == 3
    assert rep["affected_review_dates"]
    assert all(item["signal_date"] <= "2025-10-31" for item in rep["affected_review_dates"])
    conn = sqlite3.connect(value_db)
    conn.row_factory = sqlite3.Row
    dates = [r[0] for r in conn.execute(
        "SELECT trade_date FROM valuation_daily WHERE code='000001.SZ' ORDER BY trade_date")]
    assert dates == ["2018-01-02", "2018-01-03"]
    removed = conn.execute(
        "SELECT trade_date, reason FROM valuation_suspension_removed WHERE code='000001.SZ'"
    ).fetchall()
    assert [(r[0], r[1]) for r in removed] == [
        ("2018-01-04", "估值表有、2018-2020 raw库无（停牌日填充行）")]
    conn.close()
    # 第二次执行幂等：不再删除
    r2 = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert r2.returncode == 0, r2.stderr
    rep2 = json.loads(report_path.read_text(encoding="utf-8"))
    assert rep2["removed_this_run_rows"] == 0
    assert rep2["removed_table_total_rows_2018_2020"] == 1


def test_validate_valuation_vs_raw_uses_pre2021_raw(tmp_path):
    from stockpassion.value_pilot import collect
    value_db = tmp_path / "value.db"
    raw_db = tmp_path / "raw.db"
    conn = store.connect(value_db)
    store.init_schema(conn)
    store.upsert_stocks(conn, [{
        "code": "000001.SZ", "name": "A", "board": "深主板", "list_date": "1991-04-03",
        "delist_date": None, "status": "listed", "is_financial": 0, "source": "test"}])
    store.upsert_valuation(conn, [
        {"code": "000001.SZ", "trade_date": "2018-01-02", "close_price": 10.0,
         "pe_ttm": 10.0, "pb_mrq": 1.0, "total_market_cap": 1e9, "source": "test"},
        {"code": "000001.SZ", "trade_date": "2021-01-04", "close_price": 12.0,
         "pe_ttm": 12.0, "pb_mrq": 1.2, "total_market_cap": 1.2e9, "source": "test"},
    ])
    store.upsert_raw_bars(conn, [
        {"code": "000001.SZ", "trade_date": "2021-01-04", "open": 12, "high": 12, "low": 12,
         "close": 12, "volume": 100, "amount": None, "source": "ths"}])
    conn.commit()
    rconn = sqlite3.connect(raw_db)
    rconn.executescript("""
        CREATE TABLE raw_bars (code TEXT, trade_date TEXT, close REAL,
            PRIMARY KEY(code, trade_date));
    """)
    rconn.execute("INSERT INTO raw_bars VALUES ('000001.SZ', '2018-01-02', 10.0)")
    rconn.commit(); rconn.close()
    res = collect.validate_valuation_vs_raw(
        conn, raw_start="2021-01-04", pre2021_raw_db=raw_db)
    assert res["pre2021_n"] == 1
    assert res["pre2021_match"] == 1
    assert res["pre2021_mismatch"] == 0
    assert res["unchecked_pre_raw"] == 0
    assert res["n"] == 2 and res["match"] == 2
    conn.close()


def test_merge_copies_raw_2018_2020_as_new_tables_without_touching_raw_bars(tmp_path):
    from scripts.merge_value_market_db import merge_databases
    active = tmp_path / "active.db"
    delisted = tmp_path / "delisted.db"
    out = tmp_path / "market.db"
    raw18 = tmp_path / "raw18.db"
    for path, code in ((active, "000001.SZ"), (delisted, "600001.SH")):
        conn = store.connect(path)
        store.init_schema(conn)
        store.upsert_stocks(conn, [{
            "code": code, "name": code, "board": "深主板", "list_date": "1991-01-01",
            "delist_date": None, "status": "listed" if code.startswith("000") else "delisted",
            "is_financial": 0, "source": "test"}])
        store.upsert_raw_bars(conn, [{
            "code": code, "trade_date": "2021-01-04", "open": 1, "high": 1, "low": 1,
            "close": 1, "volume": 1, "amount": None, "source": "ths"}])
        conn.commit(); conn.close()
    rconn = sqlite3.connect(raw18)
    rconn.executescript("""
        CREATE TABLE raw_bars (code TEXT, trade_date TEXT, open REAL, high REAL, low REAL,
            close REAL, volume INTEGER, amount REAL, source TEXT, PRIMARY KEY(code, trade_date));
        CREATE TABLE stock_coverage (code TEXT PRIMARY KEY, status TEXT, rows INTEGER,
            expected_days INTEGER, missing_days INTEGER, first_date TEXT, last_date TEXT,
            list_date TEXT, ths_rows INTEGER, ths_error TEXT, base_tencent_rows INTEGER,
            base_sina_rows INTEGER, tencent_filled INTEGER, sina_filled INTEGER,
            fallback_errors TEXT, fetched_on TEXT);
        CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT);
    """)
    rconn.execute(
        "INSERT INTO raw_bars VALUES ('000001.SZ','2018-01-02',10,10,10,10,100,NULL,'ths')")
    rconn.execute(
        "INSERT INTO stock_coverage VALUES ('000001.SZ','ok',1,1,0,'2018-01-02','2018-01-02',"
        "'1991-01-01',1,NULL,0,0,0,0,'[]','2026-12-21')")
    rconn.execute("INSERT INTO schema_meta VALUES ('raw_2018_2020_digest','abc')")
    rconn.commit(); rconn.close()
    res = merge_databases(active, delisted, out, raw18)
    assert res["counts"]["raw_bars"] == 2
    assert res["counts"]["raw_bars_2018_2020"] == 1
    conn = sqlite3.connect(out)
    assert conn.execute("SELECT COUNT(*) FROM raw_2018_2020_coverage").fetchone()[0] == 1
    assert conn.execute(
        "SELECT value FROM schema_meta WHERE key='raw_2018_2020_raw_2018_2020_digest'"
    ).fetchone()[0] == "abc"
    # 现有 raw_bars 只保留 2021+ 两行，不被 2018-2020 行污染
    assert conn.execute(
        "SELECT COUNT(*) FROM raw_bars WHERE trade_date < '2021-01-04'").fetchone()[0] == 0
    conn.close()
