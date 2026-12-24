"""每日更新脚本测试：非交易日/成功幂等/失败判定/备份与报告。"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import daily_update as du  # noqa: E402


def _make_db(path: Path, n: int = 100) -> None:
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE stocks(code TEXT PRIMARY KEY, status TEXT, name TEXT);
    CREATE TABLE raw_bars(code TEXT, trade_date TEXT, open REAL, high REAL, low REAL,
                          close REAL, volume REAL, amount REAL, source TEXT,
                          PRIMARY KEY(code, trade_date));
    CREATE TABLE valuation_daily(code TEXT, trade_date TEXT, close_price REAL, pe_ttm REAL,
        pb_mrq REAL, total_market_cap REAL, float_market_cap REAL, total_shares REAL,
        free_shares_a REAL, change_rate REAL, board_name TEXT, source TEXT,
        PRIMARY KEY(code, trade_date));
    CREATE TABLE valuation_suspension_removed(code TEXT, trade_date TEXT, close_price REAL,
        pe_ttm REAL, pb_mrq REAL, total_market_cap REAL, source TEXT, reason TEXT,
        PRIMARY KEY(code, trade_date));
    """)
    c.executemany("INSERT INTO stocks(code,status,name) VALUES(?,?,?)",
                  [(f"{i:06d}.SZ", "listed", f"股票{i}") for i in range(1, n + 1)])
    c.commit()
    c.close()


def _bar(day, code, price=10.0):
    return {"code": code, "source": "ths", "errors": [], "fetched_any": True, "bars": [{
        "trade_date": day, "open": price, "high": price + 0.5, "low": price - 0.5,
        "close": price, "volume": 1000.0, "amount": 10000.0,
    }]}


def _val(day, code, price=10.0):
    return {"code": code, "trade_date": day, "close_price": price, "pe_ttm": 10.0,
            "pb_mrq": 1.0, "total_market_cap": 1000.0, "float_market_cap": 800.0,
            "total_shares": 100.0, "free_shares_a": 80.0, "change_rate": 0.0,
            "board_name": "深主板", "source": "eastmoney"}


def _run(tmp_path, day="2026-12-22", raw_fn=None, val_fn=None):
    db = tmp_path / "value_market.db"
    _make_db(db)
    codes = [f"{i:06d}.SZ" for i in range(1, 101)]
    monkeypatch = None  # caller patches module functions via monkeypatch fixture
    return db, codes


def test_non_trading_day_exits_zero(tmp_path, monkeypatch):
    db = tmp_path / "value_market.db"; _make_db(db)
    monkeypatch.setattr(du, "resolve_trading_day",
                        lambda day, db_path: {"is_trading_day": False, "source": "test-calendar"})
    rc, rep = du.run_update("2027-01-01", db_path=db, report_dir=tmp_path / "reports",
                            log_dir=tmp_path / "logs")
    assert rc == 0 and rep["status"] == "non_trading_day"
    assert rep["is_trading_day"] is False and "非交易日" in rep["message"]
    assert rep["fetched"]["raw_rows"] == 0 and rep["failure_list"] == []
    assert (tmp_path / "reports" / "daily_update_2027-01-01.json").exists()
    assert "非交易日" in (tmp_path / "logs" / "daily_update_2027-01-01.log").read_text(encoding="utf-8")


def test_success_and_idempotent_repeat(tmp_path, monkeypatch):
    day = "2026-12-22"
    db = tmp_path / "value_market.db"; _make_db(db)
    codes = [f"{i:06d}.SZ" for i in range(1, 101)]
    monkeypatch.setattr(du, "resolve_trading_day",
                        lambda d, p: {"is_trading_day": True, "source": "test-calendar"})
    monkeypatch.setattr(du, "fetch_raw_for_day", lambda code, d, fetcher: _bar(day, code))
    monkeypatch.setattr(du, "fetch_valuation", lambda d, active: ([_val(day, c) for c in active], None))
    rc1, r1 = du.run_update(day, db_path=db, report_dir=tmp_path / "reports",
                            log_dir=tmp_path / "logs", workers=4)
    assert rc1 == 0 and r1["status"] == "ok" and r1["failure_list"] == []
    assert r1["fetched"]["raw_rows"] == 100 and r1["fetched"]["valuation_rows"] == 100
    assert Path(r1["backup_path"]).exists()
    # 第二次重复执行：不产生重复行，行数前后一致
    rc2, r2 = du.run_update(day, db_path=db, report_dir=tmp_path / "reports",
                            log_dir=tmp_path / "logs", workers=4)
    assert rc2 == 0
    assert r2["db_post"]["raw_bars_date"] == r1["db_post"]["raw_bars_date"] == 100
    assert r2["db_post"]["valuation_daily_date"] == r1["db_post"]["valuation_daily_date"] == 100
    assert r2["db_post"]["raw_duplicate_rows"] == 0 and r2["db_post"]["valuation_duplicate_rows"] == 0
    report = json.loads((tmp_path / "reports" / f"daily_update_{day}.json").read_text(encoding="utf-8"))
    for key in ("date", "is_trading_day", "fetched", "failure_list", "elapsed_sec", "exit_code"):
        assert key in report
    assert report["exit_code"] == 0 and report["is_trading_day"] is True


def test_fail_low_coverage_and_valuation_missing(tmp_path, monkeypatch):
    day = "2026-12-22"
    db = tmp_path / "value_market.db"; _make_db(db)
    codes = [f"{i:06d}.SZ" for i in range(1, 101)]
    monkeypatch.setattr(du, "resolve_trading_day",
                        lambda d, p: {"is_trading_day": True, "source": "test-calendar"})
    # 只有 90 只抓到日线/估值
    monkeypatch.setattr(du, "fetch_raw_for_day",
                        lambda code, d, fetcher: _bar(day, code) if int(code[:6]) <= 90
                        else {"code": code, "source": "ths", "errors": [], "fetched_any": True, "bars": []})
    monkeypatch.setattr(du, "fetch_valuation",
                        lambda d, active: ([_val(day, c) for c in active if int(c[:6]) <= 90], None))
    rc, rep = du.run_update(day, db_path=db, report_dir=tmp_path / "reports",
                            log_dir=tmp_path / "logs", workers=4)
    codes_hit = {f["code"] for f in rep["failure_list"]}
    assert rc == 1
    assert "raw_rows_below_95pct" in codes_hit
    assert "raw_missing_rate_exceeded" in codes_hit
    assert "valuation_missing_rate_exceeded" in codes_hit
    log_text = (tmp_path / "logs" / f"daily_update_{day}.log").read_text(encoding="utf-8")
    assert "FAIL" in log_text and "raw_rows_below_95pct" in log_text
    assert (tmp_path / "reports" / f"daily_update_{day}.json").exists()


def test_fail_db_validation_mismatch(tmp_path, monkeypatch):
    day = "2026-12-22"
    db = tmp_path / "value_market.db"; _make_db(db)
    monkeypatch.setattr(du, "resolve_trading_day",
                        lambda d, p: {"is_trading_day": True, "source": "test-calendar"})
    monkeypatch.setattr(du, "fetch_raw_for_day", lambda code, d, fetcher: _bar(day, code))
    monkeypatch.setattr(du, "fetch_valuation", lambda d, active: ([_val(day, c) for c in active], None))
    monkeypatch.setattr(du, "db_integrity", lambda conn: "corrupted")
    rc, rep = du.run_update(day, db_path=db, report_dir=tmp_path / "reports",
                            log_dir=tmp_path / "logs", workers=4)
    assert rc == 1
    assert any(f["code"] == "db_validation_mismatch" for f in rep["failure_list"])


def test_cross_check_deviation_triggers_tencent_switch(tmp_path, monkeypatch):
    day = "2026-12-22"
    db = tmp_path / "value_market.db"; _make_db(db)
    monkeypatch.setattr(du, "resolve_trading_day",
                        lambda d, p: {"is_trading_day": True, "source": "test-calendar"})
    monkeypatch.setattr(du, "fetch_raw_for_day", lambda code, d, fetcher: _bar(day, code, 10.0))
    monkeypatch.setattr(du, "fetch_valuation",
                        lambda d, active: ([_val(day, c, 10.1 if c == "000001.SZ" else 10.0)
                                            for c in active], None))
    monkeypatch.setattr(du, "fetch_tencent_raw_one",
                        lambda code, d: {"ok": True, "error": None, "bar": {
                            "trade_date": day, "open": 10.1, "high": 10.2, "low": 10.0,
                            "close": 10.1, "volume": 2000, "amount": 20200}})
    rc, rep = du.run_update(day, db_path=db, report_dir=tmp_path / "reports",
                            log_dir=tmp_path / "logs", workers=4)
    assert rc == 0
    cc = rep["cross_check"]
    assert cc["checked_ths_rows"] == 100 and cc["initial_deviation_n"] == 1
    assert cc["switched_to_tencent_n"] == 1 and cc["unresolved_n"] == 0
    assert cc["final_source_distribution"]["tencent_proxy"] == 1
    assert cc["switched"][0]["code"] == "000001.SZ"
    c = sqlite3.connect(db)
    row = c.execute("SELECT close,source FROM raw_bars WHERE code='000001.SZ' AND trade_date=?",
                    (day,)).fetchone()
    c.close()
    assert row == (10.1, "tencent_proxy")


def test_cross_check_tencent_still_mismatch_marks_not_found(tmp_path, monkeypatch):
    day = "2026-12-22"
    db = tmp_path / "value_market.db"; _make_db(db)
    monkeypatch.setattr(du, "resolve_trading_day",
                        lambda d, p: {"is_trading_day": True, "source": "test-calendar"})
    monkeypatch.setattr(du, "fetch_raw_for_day", lambda code, d, fetcher: _bar(day, code, 10.0))
    monkeypatch.setattr(du, "fetch_valuation",
                        lambda d, active: ([_val(day, c, 10.1 if c == "000001.SZ" else 10.0)
                                            for c in active], None))
    monkeypatch.setattr(du, "fetch_tencent_raw_one",
                        lambda code, d: {"ok": True, "error": None, "bar": {
                            "trade_date": day, "open": 10.3, "high": 10.4, "low": 10.2,
                            "close": 10.3, "volume": 2000, "amount": 20600}})
    rc, rep = du.run_update(day, db_path=db, report_dir=tmp_path / "reports",
                            log_dir=tmp_path / "logs", workers=4)
    assert rc == 1
    cc = rep["cross_check"]
    assert cc["switched_to_tencent_n"] == 0 and cc["unresolved_n"] == 1
    assert cc["unresolved"][0]["status"] == "查不到"
    assert any(f["code"] == "cross_check_unresolved" for f in rep["failure_list"])
    c = sqlite3.connect(db)
    assert c.execute("SELECT COUNT(*) FROM raw_bars WHERE code='000001.SZ' AND trade_date=?",
                     (day,)).fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM valuation_daily WHERE code='000001.SZ' AND trade_date=?",
                     (day,)).fetchone()[0] == 0
    c.close()


def test_cross_check_batch_deviation_exceeds_1pct_fails(tmp_path, monkeypatch):
    day = "2026-12-22"
    db = tmp_path / "value_market.db"; _make_db(db)
    monkeypatch.setattr(du, "resolve_trading_day",
                        lambda d, p: {"is_trading_day": True, "source": "test-calendar"})
    monkeypatch.setattr(du, "fetch_raw_for_day", lambda code, d, fetcher: _bar(day, code, 10.0))
    monkeypatch.setattr(du, "fetch_valuation",
                        lambda d, active: ([_val(day, c, 10.1 if c in ("000001.SZ", "000002.SZ") else 10.0)
                                            for c in active], None))
    monkeypatch.setattr(du, "fetch_tencent_raw_one",
                        lambda code, d: {"ok": True, "error": None, "bar": {
                            "trade_date": day, "open": 10.1, "high": 10.2, "low": 10.0,
                            "close": 10.1, "volume": 2000, "amount": 20200}})
    rc, rep = du.run_update(day, db_path=db, report_dir=tmp_path / "reports",
                            log_dir=tmp_path / "logs", workers=4)
    assert rc == 1
    cc = rep["cross_check"]
    assert cc["checked_ths_rows"] == 100 and cc["initial_deviation_n"] == 2
    assert cc["batch_deviation_rate"] == pytest.approx(0.02)
    assert cc["switched_to_tencent_n"] == 2 and cc["unresolved_n"] == 0
    assert any(f["code"] == "ths_batch_deviation_rate_exceeded" for f in rep["failure_list"])


def test_main_runs_site_generator_after_success(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(du, "run_update", lambda *a, **k: (0, {
        "report_path": str(tmp_path / "reports" / "daily_update_2026-12-22.json"),
        "log_path": str(tmp_path / "logs" / "daily_update_2026-12-22.log"),
        "status": "ok", "exit_code": 0,
    }))
    monkeypatch.setattr(du, "generate_site", lambda: (calls.append("gen") or 0, "site ok"))
    rc = du.main(["--date", "2026-12-22", "--report-dir", str(tmp_path / "reports"),
                  "--log-dir", str(tmp_path / "logs")])
    assert rc == 0 and calls == ["gen"]
    rep = json.loads((tmp_path / "reports" / "daily_update_2026-12-22.json").read_text(encoding="utf-8"))
    assert rep["site_generation"]["attempted"] is True and rep["site_generation"]["exit_code"] == 0


def test_main_does_not_run_site_generator_on_failure(tmp_path, monkeypatch):
    def _no_site():
        raise AssertionError("daily_update 失败时不应生成页面")
    monkeypatch.setattr(du, "run_update", lambda *a, **k: (1, {
        "report_path": str(tmp_path / "reports" / "daily_update_2026-12-22.json"),
        "log_path": str(tmp_path / "logs" / "daily_update_2026-12-22.log"),
        "status": "failed", "exit_code": 1,
    }))
    monkeypatch.setattr(du, "generate_site", _no_site)
    rc = du.main(["--date", "2026-12-22", "--report-dir", str(tmp_path / "reports"),
                  "--log-dir", str(tmp_path / "logs")])
    assert rc == 1
    rep = json.loads((tmp_path / "reports" / "daily_update_2026-12-22.json").read_text(encoding="utf-8"))
    assert rep["site_generation"]["attempted"] is False
