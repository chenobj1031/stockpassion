"""可复现性测试：同一段数据跑两次，结果必须完全一致。

不看文件字节（SQLite 页面布局可能不同），看内容指纹——指纹覆盖 bars 全部字段。
"""

from __future__ import annotations

import datetime as dt

import pytest

from stockpassion import db
from stockpassion.sources import tencent, ths

CODE = "600000.SH"
START = dt.date(2024, 1, 1)
END = dt.date(2024, 12, 31)


@pytest.fixture()
def ths_source(ths_forward_text, ths_raw_text):
    payloads = {
        ths.url_for(CODE, "forward", 2024): ths_forward_text,
        ths.url_for(CODE, "raw", 2024): ths_raw_text,
    }
    return ths.ThsDailyBarSource(fetcher=lambda url: payloads[url])


def build_db(path, source, adjust="forward"):
    conn = db.connect(path)
    db.init_db(conn)
    bars = source.fetch_bars(CODE, START, END, adjust=adjust)
    db.upsert_bars(conn, bars)
    return conn


def test_two_runs_produce_identical_content(tmp_path, ths_source):
    conn_a = build_db(tmp_path / "a.db", ths_source)
    conn_b = build_db(tmp_path / "b.db", ths_source)

    assert db.count_bars(conn_a) == db.count_bars(conn_b) == 242
    assert db.bars_digest(conn_a) == db.bars_digest(conn_b)
    conn_a.close()
    conn_b.close()


def test_reingest_is_idempotent(tmp_path, ths_source):
    conn = build_db(tmp_path / "c.db", ths_source)
    first_digest = db.bars_digest(conn)
    first_count = db.count_bars(conn)

    bars = ths_source.fetch_bars(CODE, START, END, adjust="forward")
    db.upsert_bars(conn, bars)
    db.upsert_bars(conn, bars)

    assert db.count_bars(conn) == first_count
    assert db.bars_digest(conn) == first_digest
    conn.close()


def test_insertion_order_does_not_change_digest(tmp_path, ths_source):
    bars = ths_source.fetch_bars(CODE, START, END, adjust="forward")
    forward_db = tmp_path / "forward.db"
    reverse_db = tmp_path / "reverse.db"

    conn_a = db.connect(forward_db)
    db.init_db(conn_a)
    db.upsert_bars(conn_a, bars)

    conn_b = db.connect(reverse_db)
    db.init_db(conn_b)
    db.upsert_bars(conn_b, list(reversed(bars)))

    assert db.bars_digest(conn_a) == db.bars_digest(conn_b)
    conn_a.close()
    conn_b.close()


def test_two_fetches_return_equal_objects(ths_source):
    first = ths_source.fetch_bars(CODE, START, END, adjust="forward")
    second = ths_source.fetch_bars(CODE, START, END, adjust="forward")
    assert first == second
    assert len(first) == 242


def test_cross_source_agreement(ths_source, tencent_forward_text):
    """同花顺与腾讯两个独立来源对同一段前复权日线应一致。

    实测差异来源（2026-12-18 抓样）：
    * 价格：同花顺精度 0.01 元，腾讯 0.001 元 → 允许 0.01 的取整差
    * 成交量：腾讯按整手取整（例：2024-01-03 同花顺 18,203,654 股 vs 腾讯 18,203,700 股，
      差 46 股），因此容差取 100 股（1 手）
    """
    mine = ths_source.fetch_bars(CODE, START, END, adjust="forward")
    other = tencent.parse_payload(tencent_forward_text, code=CODE, adjust="forward")

    assert [b.trade_date for b in mine] == [b.trade_date for b in other]
    for left, right in zip(mine, other):
        assert abs(left.volume - right.volume) <= 100
        assert abs(left.open - right.open) <= 0.01
        assert abs(left.high - right.high) <= 0.01
        assert abs(left.low - right.low) <= 0.01
        assert abs(left.close - right.close) <= 0.01
