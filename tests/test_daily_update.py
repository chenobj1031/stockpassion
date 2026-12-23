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
