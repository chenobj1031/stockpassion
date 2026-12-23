"""名称补填与骨架覆盖防护测试（临时库，不碰 data/ 真实副本）。"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from stockpassion.value_pilot import store  # noqa: E402
import collect_value_full as cvf  # noqa: E402
import fill_stock_names as fsn  # noqa: E402


def _minimal_pit_raw(tmp_path: Path):
    pit = tmp_path / "pit.db"
    c = sqlite3.connect(pit)
    c.executescript("""
        CREATE TABLE stock_life(code TEXT PRIMARY KEY, list_date TEXT, delist_date TEXT,
            board TEXT, status TEXT, source TEXT);
        CREATE TABLE risk_status(code TEXT, start_date TEXT, end_date TEXT, type TEXT, source TEXT);
    """)
    c.execute("INSERT INTO stock_life VALUES ('000001','2010-01-01',NULL,'深主板','listed','test')")
    c.commit(); c.close()
    raw = tmp_path / "raw.db"
    c = sqlite3.connect(raw)
    c.execute("CREATE TABLE benchmark_h00985(trade_date TEXT, close REAL, change_pct REAL, source TEXT)")
    c.commit(); c.close()
    return pit, raw


def test_copy_reference_tables_preserves_existing_name(tmp_path, monkeypatch):
    pit, raw = _minimal_pit_raw(tmp_path)
    monkeypatch.setattr(cvf, "PIT_DB", pit)
    monkeypatch.setattr(cvf, "RAW_DB", raw)
    target = tmp_path / "target.db"
    conn = store.connect(target)
    store.init_schema(conn)
    store.upsert_stocks(conn, [{
        "code": "000001.SZ", "name": "平安银行", "board": "深主板",
        "list_date": "2010-01-01", "status": "listed", "is_financial": 1,
        "industry": "金融", "source": "existing",
    }])
    sample = {"stocks": [{
        "code": "000001.SZ", "code6": "000001", "name": None, "board": "深主板",
        "list_date": "2010-01-01", "delist_date": None, "status": "listed",
        "strata": ["全市场活跃"], "notes": [],
    }]}
    cvf.copy_reference_tables(conn, sample)
    row = conn.execute("SELECT code, name FROM stocks WHERE code='000001.SZ'").fetchone()
    conn.close()
    assert tuple(row) == ("000001.SZ", "平安银行")


def test_fill_stock_names_fills_names_and_verifies_one_to_one(tmp_path):
    db = tmp_path / "value_market.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE stocks(code TEXT PRIMARY KEY, name TEXT, board TEXT, status TEXT);
        INSERT INTO stocks VALUES ('000001.SZ', NULL, '深主板', 'listed');
        INSERT INTO stocks VALUES ('000002.SZ', NULL, '深主板', 'listed');
    """)
    conn.commit(); conn.close()
    inputs = tmp_path / "v2_inputs.db"
    c = sqlite3.connect(inputs)
    c.executescript("""
        CREATE TABLE stock_industry_current(code TEXT PRIMARY KEY, name TEXT);
        INSERT INTO stock_industry_current VALUES ('000001.SZ', '平安银行');
        INSERT INTO stock_industry_current VALUES ('000002.SZ', '万科A');
    """)
    c.commit(); c.close()
    backup = tmp_path / "backup.db"
    dry = fsn.fill_names(db, inputs, backup, apply=False)
    assert dry["planned_update_rows"] == 2 and dry["null_rows_after"] == 2
    assert not backup.exists()
    res = fsn.fill_names(db, inputs, backup, apply=True)
    assert res["filled_rows"] == 2
    assert res["null_rows_after"] == 0
    assert res["mismatched_rows"] == 0
    assert res["duplicate_name_rows"] == 0
    assert res["code_name_one_to_one"] is True
    assert backup.exists()
    conn = sqlite3.connect(db)
    got = dict(conn.execute("SELECT code, name FROM stocks"))
    conn.close()
    assert got == {"000001.SZ": "平安银行", "000002.SZ": "万科A"}
