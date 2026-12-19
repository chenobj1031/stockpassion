"""落库层测试：建表幂等、唯一键、指纹与读取。"""

from __future__ import annotations

import datetime as dt

import pytest

from stockpassion import db
from stockpassion.calendar import TradingCalendar
from stockpassion.models import BarValidationError, DailyBar

CODE = "600000.SH"


def make_bar(day: str = "2024-01-02", *, close: float = 5.45, adjust: str = "raw") -> DailyBar:
    return DailyBar(
        code=CODE,
        trade_date=dt.date.fromisoformat(day),
        open=5.48,
        high=5.50,
        low=5.44,
        close=close,
        volume=1_000,
        amount=5_000.0,
        turnover_rate=0.01,
        adjust=adjust,
        source="test",
    )


@pytest.fixture()
def conn(tmp_path):
    connection = db.connect(tmp_path / "t.db")
    db.init_db(connection)
    yield connection
    connection.close()


def test_init_db_is_idempotent(tmp_path):
    connection = db.connect(tmp_path / "x.db")
    db.init_db(connection)
    db.init_db(connection)
    version = connection.execute(
        "SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()[0]
    assert version == str(db.SCHEMA_VERSION)
    tables = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert {"bars", "trading_days", "schema_meta"} <= tables
    connection.close()


def test_bars_primary_key_blocks_duplicates(conn):
    assert db.upsert_bars(conn, [make_bar()]) == 1
    assert db.count_bars(conn) == 1
    first = db.bars_digest(conn)

    # 同一天同一口径再写一次：行数不变，内容指纹不变
    assert db.upsert_bars(conn, [make_bar()]) == 1
    assert db.count_bars(conn) == 1
    assert db.bars_digest(conn) == first


def test_digest_changes_when_value_changes(conn):
    db.upsert_bars(conn, [make_bar()])
    before = db.bars_digest(conn)
    db.upsert_bars(conn, [make_bar(close=5.46)])
    after = db.bars_digest(conn)
    assert before != after
    assert db.count_bars(conn) == 1


def test_non_raw_upsert_is_rejected(conn):
    """P0-1：bars 只收 raw 真值，forward 写入直接拒绝。"""
    with pytest.raises(ValueError):
        db.upsert_bars(conn, [make_bar(adjust="forward")])
    assert db.count_bars(conn) == 0
    db.upsert_bars(conn, [make_bar(adjust="raw")])
    assert db.count_bars(conn) == 1


def test_query_filters(conn):
    bars = [
        make_bar("2024-01-02"),
        make_bar("2024-01-03"),
        make_bar("2024-01-04"),
    ]
    db.upsert_bars(conn, bars)

    picked = db.query_bars(
        conn, code=CODE, adjust="raw",
        start=dt.date(2024, 1, 3), end=dt.date(2024, 1, 4))
    assert [b.trade_date.day for b in picked] == [3, 4]
    assert db.query_bars(conn, code="000001.SZ") == []
    with pytest.raises(ValueError):
        db.query_bars(conn, adjust="sideways")


def test_invalid_bar_is_rejected_and_not_written(conn):
    broken = DailyBar(
        code=CODE,
        trade_date=dt.date(2024, 1, 2),
        open=5.48,
        high=5.40,  # 低于开盘价，非法
        low=5.30,
        close=5.45,
        volume=1,
        amount=1.0,
        turnover_rate=0.0,
        adjust="raw",
        source="test",
    )
    with pytest.raises(BarValidationError):
        db.upsert_bars(conn, [broken])
    assert db.count_bars(conn) == 0


def test_trading_days_roundtrip(conn, calendar_path, ths_forward_text):
    calendar = TradingCalendar.from_json(calendar_path)
    assert db.save_trading_days(conn, calendar) == len(calendar)

    loaded = db.load_trading_days(conn)
    assert loaded.days() == calendar.days()
    assert loaded.coverage == calendar.coverage

    # 保存两次不产生重复
    db.save_trading_days(conn, calendar)
    total = conn.execute("SELECT COUNT(*) FROM trading_days").fetchone()[0]
    assert total == len(calendar)


def test_load_trading_days_without_data(tmp_path):
    connection = db.connect(tmp_path / "empty.db")
    db.init_db(connection)
    with pytest.raises(LookupError):
        db.load_trading_days(connection)
    connection.close()
