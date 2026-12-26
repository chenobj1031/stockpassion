"""每日更新脚本测试：非交易日/成功幂等/失败判定/备份与报告。"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import daily_update as du  # noqa: E402
from stockpassion.throttle import RateLimitError  # noqa: E402


@pytest.fixture(autouse=True)
def _stub_index_daily_update(monkeypatch):
    """已有用例聚焦个股/闸门；默认把指数日更替换为成功桩，指数失败由专门用例覆盖。"""
    def _fake(day, **kwargs):
        return {"ok": True, "status": "already_up_to_date", "day": day,
                "previous_day": None, "updated": False, "raw_levels_changed": False,
                "raw_yield_changed": False, "values": {}, "failures": []}
    monkeypatch.setattr(du, "update_index_daily", _fake)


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
    assert r1["backup_path"] != r2["backup_path"], "同一天第二次写库必须生成独立备份"
    assert Path(r2["backup_path"]).exists()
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


def test_daily_report_includes_judgment_gate_and_bse_not_applicable(tmp_path, monkeypatch):
    """日报落盘统一不能判闸门：北交所无覆盖按 not_applicable 如实透传且不产生产出。"""
    day = "2026-12-22"
    db = tmp_path / "value_market.db"
    _make_db(db)
    c = sqlite3.connect(db)
    c.execute("ALTER TABLE stocks ADD COLUMN board TEXT")
    c.execute("DELETE FROM stocks WHERE code='000100.SZ'")
    c.execute("INSERT INTO stocks(code,status,name,board) VALUES('830799.BJ','listed','北交所测试','北交所')")
    c.commit()
    c.close()
    monkeypatch.setattr(du, "resolve_trading_day",
                        lambda d, p: {"is_trading_day": True, "source": "test-calendar"})
    monkeypatch.setattr(du, "fetch_raw_for_day", lambda code, d, fetcher: _bar(day, code))
    monkeypatch.setattr(du, "fetch_valuation",
                        lambda d, active: ([_val(day, c) for c in active], None))
    rc, rep = du.run_update(day, db_path=db, report_dir=tmp_path / "reports",
                            log_dir=tmp_path / "logs", workers=4)
    assert rc == 0 and rep["status"] == "ok"
    jg = rep["judgment_gate"]
    assert jg["status"] == "cannot_judge"
    assert "not_applicable" in jg["cannot_judge_codes"]
    bse = [g for g in jg["gates"] if g.get("scope") == "bse_coverage"]
    assert len(bse) == 1
    assert bse[0]["reason_code"] == "not_applicable"
    assert "830799.BJ" in bse[0]["codes"]
    assert bse[0]["output"] is None and bse[0]["tier"] is None and bse[0]["quantity"] is None
    saved = json.loads((tmp_path / "reports" / f"daily_update_{day}.json").read_text(encoding="utf-8"))
    assert "judgment_gate" in saved and saved["judgment_gate"]["cannot_judge_codes"]


def test_backup_db_same_day_second_write_creates_new_snapshot_without_overwrite(tmp_path):
    """同一天第二次写库（即使同一秒）也生成新备份文件，不覆盖前一份。"""
    import datetime as dt
    db = tmp_path / "value_market.db"
    _make_db(db)
    fixed = dt.datetime(2026, 12, 25, 23, 0, 0)
    b1 = du.backup_db(db, "2026-12-25", now=fixed)
    assert b1.exists() and b1.name == "value_market_before_daily_20261225_230000.db"
    # 第一次备份内容：100 只
    c = sqlite3.connect(b1)
    n1 = c.execute("SELECT COUNT(*) FROM stocks").fetchone()[0]
    c.close()
    # 改动当前库，再用同一秒第二次备份 -> 必须生成独立新文件且内容为当次写入前快照
    c = sqlite3.connect(db)
    c.execute("INSERT INTO stocks(code,status,name) VALUES('000999.SZ','listed','新增')")
    c.commit()
    c.close()
    b2 = du.backup_db(db, "2026-12-25", now=fixed)
    assert b2 != b1 and b2.exists()
    assert b2.name == "value_market_before_daily_20261225_230000_2.db"
    # 第一份备份未被覆盖
    c = sqlite3.connect(b1)
    assert c.execute("SELECT COUNT(*) FROM stocks").fetchone()[0] == n1
    c.close()
    # 第二份备份是第二次写入前的真实快照（含新增行）
    c = sqlite3.connect(b2)
    assert c.execute("SELECT COUNT(*) FROM stocks").fetchone()[0] == n1 + 1
    c.close()
    # 不同时间也要各自独立
    b3 = du.backup_db(db, "2026-12-25", now=fixed + dt.timedelta(seconds=1))
    assert b3.name == "value_market_before_daily_20261225_230001.db"
    assert len({b1, b2, b3}) == 3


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
    monkeypatch.setattr(du, "revalue_paper_ledger",
                        lambda *a, **k: {"status": "ok", "valuation_date": "2026-12-22",
                                         "applied": True})
    rc = du.main(["--date", "2026-12-22", "--report-dir", str(tmp_path / "reports"),
                  "--log-dir", str(tmp_path / "logs")])
    assert rc == 0 and calls == ["gen"]
    rep = json.loads((tmp_path / "reports" / "daily_update_2026-12-22.json").read_text(encoding="utf-8"))
    assert rep["site_generation"]["attempted"] is True and rep["site_generation"]["exit_code"] == 0
    assert rep["valuation"]["attempted"] is True
    assert rep["valuation"]["result"]["valuation_date"] == "2026-12-22"


def test_main_does_not_run_site_generator_on_failure(tmp_path, monkeypatch):
    def _no_site():
        raise AssertionError("daily_update 失败时不应生成页面")
    monkeypatch.setattr(du, "run_update", lambda *a, **k: (1, {
        "report_path": str(tmp_path / "reports" / "daily_update_2026-12-22.json"),
        "log_path": str(tmp_path / "logs" / "daily_update_2026-12-22.log"),
        "status": "failed", "exit_code": 1,
    }))
    monkeypatch.setattr(du, "generate_site", _no_site)
    monkeypatch.setattr(du, "revalue_paper_ledger", lambda *a, **k: {
        "status": "should_not_run"})
    rc = du.main(["--date", "2026-12-22", "--report-dir", str(tmp_path / "reports"),
                  "--log-dir", str(tmp_path / "logs")])
    assert rc == 1
    rep = json.loads((tmp_path / "reports" / "daily_update_2026-12-22.json").read_text(encoding="utf-8"))
    assert rep["site_generation"]["attempted"] is False
    assert rep["valuation"]["attempted"] is False


def _bar_source(day, code, *, price=10.0, source="ths_2026_year"):
    res = _bar(day, code, price)
    res["source"] = source
    return res


def test_cross_check_batch_gate_skipped_when_ths_share_low(tmp_path, monkeypatch):
    """同花顺占当日日线比例很低（12/100 <50%）时，批偏差率不触发退出；逐只校验照常。"""
    day = "2026-12-22"
    db = tmp_path / "value_market.db"
    _make_db(db)
    dev = {"000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"}

    def fake_raw(code, d, fetcher):
        src = "ths_2026_year" if int(code[:6]) <= 12 else "tencent_proxy"
        return _bar_source(day, code, price=10.0, source=src)

    monkeypatch.setattr(du, "resolve_trading_day",
                        lambda d, p: {"is_trading_day": True, "source": "test-calendar"})
    monkeypatch.setattr(du, "fetch_raw_for_day", fake_raw)
    monkeypatch.setattr(du, "fetch_valuation",
                        lambda d, active: ([_val(day, c, 10.1 if c in dev else 10.0)
                                            for c in active], None))
    monkeypatch.setattr(du, "fetch_tencent_raw_one",
                        lambda code, d: {"ok": True, "error": None, "bar": {
                            "trade_date": day, "open": 10.1, "high": 10.2, "low": 10.0,
                            "close": 10.1, "volume": 2000, "amount": 20200}})
    rc, rep = du.run_update(day, db_path=db, report_dir=tmp_path / "reports",
                            log_dir=tmp_path / "logs", workers=4)
    assert rc == 0 and rep["status"] == "ok" and rep["failure_list"] == []
    cc = rep["cross_check"]
    assert cc["ths_source_rows_before_check"] == 12
    assert cc["raw_rows_before_cross_check"] == 100
    assert cc["ths_source_share"] == pytest.approx(0.12)
    assert cc["batch_gate_applicable"] is False
    assert cc["batch_deviation_rate"] is None
    assert cc["checked_ths_rows"] == 12
    assert cc["initial_deviation_n"] == 4
    assert cc["observed_ths_deviation_rate"] == pytest.approx(4 / 12, abs=1e-6)
    assert cc["switched_to_tencent_n"] == 4 and cc["unresolved_n"] == 0
    # 逐只校验仍然生效：4 只偏的都已换成腾讯对齐，单只阈值没放宽
    assert cc["single_threshold"] == pytest.approx(0.005)
    assert "ths_batch_deviation_rate_exceeded" not in {f["code"] for f in rep["failure_list"]}


def test_index_daily_success_recorded_in_report(tmp_path, monkeypatch):
    day = "2026-12-22"
    db = tmp_path / "value_market.db"
    _make_db(db)
    monkeypatch.setattr(du, "resolve_trading_day",
                        lambda d, p: {"is_trading_day": True, "source": "test-calendar"})
    monkeypatch.setattr(du, "fetch_raw_for_day", lambda code, d, fetcher: _bar(day, code))
    monkeypatch.setattr(du, "fetch_valuation", lambda d, active: ([_val(day, c) for c in active], None))
    monkeypatch.setattr(du, "update_index_daily", lambda d, **kw: {
        "ok": True, "status": "ok", "day": d, "previous_day": "2026-12-21",
        "updated": True, "values": {"H00300_total_return": "5928.25"},
        "raw_levels_changed": True, "raw_yield_changed": True, "failures": []})
    rc, rep = du.run_update(day, db_path=db, report_dir=tmp_path / "reports",
                            log_dir=tmp_path / "logs", workers=4)
    assert rc == 0 and rep["status"] == "ok"
    assert rep["index_daily"]["ok"] is True
    assert rep["index_daily"]["values"]["H00300_total_return"] == "5928.25"
    saved = json.loads((tmp_path / "reports" / f"daily_update_{day}.json").read_text(encoding="utf-8"))
    assert saved["index_daily"]["status"] == "ok"


def test_index_daily_failure_enters_failure_list_and_marks_report(tmp_path, monkeypatch):
    day = "2026-12-22"
    db = tmp_path / "value_market.db"
    _make_db(db)
    monkeypatch.setattr(du, "resolve_trading_day",
                        lambda d, p: {"is_trading_day": True, "source": "test-calendar"})
    monkeypatch.setattr(du, "fetch_raw_for_day", lambda code, d, fetcher: _bar(day, code))
    monkeypatch.setattr(du, "fetch_valuation", lambda d, active: ([_val(day, c) for c in active], None))
    monkeypatch.setattr(du, "update_index_daily", lambda d, **kw: {
        "ok": False, "status": "failed", "day": d, "failures": [
            {"code": "index_daily_fetch_failed", "reason": "中证官网 H00300 缺少 2026-12-22 收盘价"}]})
    rc, rep = du.run_update(day, db_path=db, report_dir=tmp_path / "reports",
                            log_dir=tmp_path / "logs", workers=4)
    assert rc == 1 and rep["status"] == "failed"
    codes = {f["code"] for f in rep["failure_list"]}
    assert "index_daily_fetch_failed" in codes
    assert rep["index_daily"]["ok"] is False
    saved = json.loads((tmp_path / "reports" / f"daily_update_{day}.json").read_text(encoding="utf-8"))
    assert saved["status"] == "failed" and saved["exit_code"] == 1
    assert "index_daily_fetch_failed" in {f["code"] for f in saved["failure_list"]}


def test_cross_check_batch_gate_fires_when_ths_dominant(tmp_path, monkeypatch):
    """同花顺仍占主力（60/100 >=50%）且批偏差 4/60>1% 时必须仍退出 1。"""
    day = "2026-12-22"
    db = tmp_path / "value_market.db"
    _make_db(db)
    dev = {"000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"}

    def fake_raw(code, d, fetcher):
        src = "ths_2026_year" if int(code[:6]) <= 60 else "tencent_proxy"
        return _bar_source(day, code, price=10.0, source=src)

    monkeypatch.setattr(du, "resolve_trading_day",
                        lambda d, p: {"is_trading_day": True, "source": "test-calendar"})
    monkeypatch.setattr(du, "fetch_raw_for_day", fake_raw)
    monkeypatch.setattr(du, "fetch_valuation",
                        lambda d, active: ([_val(day, c, 10.1 if c in dev else 10.0)
                                            for c in active], None))
    monkeypatch.setattr(du, "fetch_tencent_raw_one",
                        lambda code, d: {"ok": True, "error": None, "bar": {
                            "trade_date": day, "open": 10.1, "high": 10.2, "low": 10.0,
                            "close": 10.1, "volume": 2000, "amount": 20200}})
    rc, rep = du.run_update(day, db_path=db, report_dir=tmp_path / "reports",
                            log_dir=tmp_path / "logs", workers=4)
    assert rc == 1
    cc = rep["cross_check"]
    assert cc["ths_source_rows_before_check"] == 60
    assert cc["ths_source_share"] == pytest.approx(0.60)
    assert cc["batch_gate_applicable"] is True
    assert cc["initial_deviation_n"] == 4 and cc["checked_ths_rows"] == 60
    assert cc["batch_deviation_rate"] == pytest.approx(4 / 60, abs=1e-6)
    assert cc["switched_to_tencent_n"] == 4 and cc["unresolved_n"] == 0
    assert "ths_batch_deviation_rate_exceeded" in {f["code"] for f in rep["failure_list"]}


def test_ths_retry_fetcher_403_retries_with_increasing_backoff_then_succeeds():
    sleeps: list[float] = []
    calls: list[str] = []

    class Inner:
        def __init__(self):
            self.n = 0

        def __call__(self, url):
            calls.append(url)
            self.n += 1
            if self.n <= 2:
                raise RateLimitError(f"限流重试耗尽（HTTP 403，{self.n} 次尝试）: {url}")
            return "payload"

    budget = du._ThsRateLimitBudget(10)
    fetcher = du.ThsRetryFetcher(Inner(), budget, sleeper=sleeps.append)
    assert fetcher("u") == "payload"
    assert len(calls) == 3
    assert sleeps == [0.5, 1.0]
    assert budget.hits == 2 and budget.retries == 2 and budget.skipped == 0


def test_ths_retry_then_tencent_fallback_and_budget_stops_rest(monkeypatch):
    calls: list[str] = []

    class Always403:
        def __call__(self, url):
            calls.append(url)
            raise RateLimitError(f"限流重试耗尽（HTTP 403）: {url}")

    budget = du._ThsRateLimitBudget(2)
    sleeps: list[float] = []
    fetcher = du.ThsRetryFetcher(Always403(), budget, sleeper=sleeps.append)
    # 重试有限次（共 3 次尝试、间隔 0.5s），预算 2 次用尽后抛错交给上层回退
    with pytest.raises(RateLimitError):
        fetcher("u")
    assert len(calls) == 2 and sleeps == [0.5] and budget.hits == 2
    # 预算用尽后本轮其余直接跳过同花顺（不再发请求）
    with pytest.raises(RateLimitError):
        fetcher("u2")
    assert len(calls) == 2 and budget.skipped == 1

    # 经 bf.fetch_raw_one：同花顺重试仍失败后才走腾讯回退，且取到当日真实样本
    fixture = (ROOT / "tests" / "fixtures" / "tencent_proxy_sh600000_raw_2024.json").read_text(
        encoding="utf-8")
    monkeypatch.setattr(du.bf.http_client, "fetch_text", lambda *a, **k: fixture)
    budget2 = du._ThsRateLimitBudget(100)
    sleeps2: list[float] = []
    wrapper = du.ThsRetryFetcher(Always403(), budget2, sleeper=sleeps2.append)
    res = du.bf.fetch_raw_one("600000.SH", date(2023, 9, 5), date(2023, 9, 5), wrapper)
    assert res["source"] == "tencent_proxy"
    assert len(res["bars"]) == 1 and res["bars"][0]["trade_date"] == "2023-09-05"
    assert len([e for e in res["errors"] if e.startswith("ths:")]) == 1
    assert sleeps2 == [0.5, 1.0]


def test_main_revalues_paper_ledger_after_success_without_new_trades(tmp_path, monkeypatch):
    """数据更新成功后自动做市值重估：只改市值/净值，不新增成交、不改数量与现金。"""
    day = "2026-12-25"
    db = tmp_path / "value_market.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
    CREATE TABLE raw_bars(code TEXT NOT NULL, trade_date TEXT NOT NULL, open REAL, high REAL,
        low REAL, close REAL, volume INTEGER, amount REAL, source TEXT NOT NULL,
        PRIMARY KEY(code, trade_date));
    """)
    conn.execute("INSERT INTO raw_bars VALUES('000001.SZ', ?, 11, 11, 11, 11, 1000, 11000, 'test')",
                 (day,))
    conn.commit()
    conn.close()
    old_state = {
        "snapshot_type": "start", "snapshot_date": "2026-12-24",
        "total_capital": 100_000_000.0,
        "v2_leg": {"initial_cash": 50_000_000.0, "cash": 1000.0, "positions": {}},
        "a_leg": {"a_budget": 50_000_000.0, "a_budget_cash": 50_000_000.0,
                  "a_leg_value": 0.0, "tier": 0, "positions": []},
        "initial_build": {"date": "2026-12-24", "v2": {"trades": [
            {"date": "2026-12-24", "code": "000001.SZ", "side": "buy", "shares": 1000, "price": 10.0}
        ]}, "a": {"trades": []}},
        "daily": [{
            "date": "2026-12-24", "data_as_of": "2026-12-24",
            "v2": {"cash": 1000.0, "positions_value": 10000.0, "total_nav": 11000.0,
                   "cumulative_return_pct": 0.0,
                   "positions": [{"code": "000001.SZ", "name": "甲股票", "shares": 1000,
                                  "price": 10.0, "market_value": 10000.0, "mv": 10000.0}],
                   "trades": [{"date": "2026-12-24", "code": "000001.SZ", "side": "buy",
                               "shares": 1000, "price": 10.0}]},
            "a": {"a_cash": 50_000_000.0, "a_leg_value": 0.0, "a_budget_nav": 50_000_000.0,
                  "a_budget": 50_000_000.0, "positions": [], "trades": []},
            "combined": {"total_capital": 100_000_000.0, "total_positions_value": 10000.0,
                         "total_cash": 50_001_000.0, "total_nav": 50_011_000.0,
                         "cumulative_return_pct": 0.0},
        }],
        "journal": [{"date": "2026-12-24", "leg": "v2", "trades_executed": 1}],
        "combined": {
            "total_capital": 100_000_000.0, "total_positions_value": 10000.0,
            "total_cash": 50_001_000.0, "total_nav": 50_011_000.0,
            "cumulative_return_pct": 0.0,
            "legs": [
                {"leg": "v2 进攻腿", "capital": 50_000_000.0, "positions_value": 10000.0,
                 "cash": 1000.0, "nav": 11000.0, "trades": 1, "real_orders": 0},
                {"leg": "A 50% 防守腿", "capital": 50_000_000.0, "positions_value": 0.0,
                 "cash": 50_000_000.0, "nav": 50_000_000.0, "trades": 0, "real_orders": 0},
            ],
        },
        "disclosures": [],
    }
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(old_state, ensure_ascii=False), encoding="utf-8")
    calls = []
    monkeypatch.setattr(du, "run_update", lambda *a, **k: (0, {
        "report_path": str(tmp_path / "reports" / f"daily_update_{day}.json"),
        "log_path": str(tmp_path / "logs" / f"daily_update_{day}.log"),
        "status": "ok", "exit_code": 0,
    }))
    monkeypatch.setattr(du, "generate_site", lambda: (calls.append("gen") or 0, "site ok"))
    rc = du.main(["--date", day, "--state", str(state_path), "--db", str(db),
                  "--report-dir", str(tmp_path / "reports"), "--log-dir", str(tmp_path / "logs")])
    assert rc == 0 and calls == ["gen"]
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["valuation_date"] == day and saved["last_trade_date"] == "2026-12-24"
    pos = saved["valuation"]["v2"]["positions"][0]
    assert pos["shares"] == 1000 and pos["price"] == 11.0 and pos["market_value"] == 11000.0
    assert saved["valuation"]["v2"]["cash"] == 1000.0
    assert saved["valuation"]["trades_added"] == 0 and saved["valuation"]["no_new_trades"] is True
    assert saved["daily"] == old_state["daily"]
    assert saved["initial_build"] == old_state["initial_build"]
    assert saved["journal"] == old_state["journal"]
    assert saved["combined"]["total_positions_value"] == 11000.0
    assert saved["combined"]["total_nav"] == 50_012_000.0
    rep = json.loads((tmp_path / "reports" / f"daily_update_{day}.json").read_text(encoding="utf-8"))
    assert rep["valuation"]["attempted"] is True
    assert rep["valuation"]["result"]["valuation_date"] == day
    assert Path(rep["valuation"]["result"]["backup_path"]).exists()
