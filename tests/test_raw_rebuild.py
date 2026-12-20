"""从源重建 raw 2021-2026 + H00985：schema、真实报文、补缺、幂等与边界测试（不联网）。"""

from __future__ import annotations

import importlib.util
import json
from datetime import date
from pathlib import Path

from stockpassion import db
from stockpassion.calendar import TradingCalendar
from stockpassion.models import ADJUST_RAW
from stockpassion.sources import sina, tencent, ths

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"


def _load_rebuild():
    spec = importlib.util.spec_from_file_location(
        "rebuild_raw_2021_2026", ROOT / "scripts" / "rebuild_raw_2021_2026.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _calendar_days() -> list[date]:
    payload = json.loads(
        (FIXTURES / "calendar_ths_1A0001_2021_2026.json").read_text(encoding="utf-8"))
    return [date.fromisoformat(d) for d in payload["days"]]


def test_schema_v8_and_benchmark_idempotent(tmp_path):
    conn = db.connect(tmp_path / "rebuild.db")
    db.init_db(conn)
    assert db.get_schema_version(conn) == "8"
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"bars", "trading_days", "benchmark_h00985",
            "corporate_action_coverage"} <= tables
    # v8 加法列仍在
    cols = {row[1] for row in conn.execute("PRAGMA table_info(corporate_action_coverage)")}
    assert {"backtest_eligible", "backtest_exclusion_code"} <= cols

    calendar = TradingCalendar.from_json(
        FIXTURES / "calendar_ths_1A0001_2021_2026.json")
    db.save_trading_days(conn, calendar)
    db.save_trading_days(conn, calendar)
    assert conn.execute("SELECT COUNT(*) FROM trading_days").fetchone()[0] == 1445

    rows = [
        {"trade_date": "2021-01-04", "close": 7024.55, "change_pct": 1.61,
         "source": "csindex_h00985"},
        {"trade_date": "2021-01-05", "close": 7150.10, "change_pct": 1.79,
         "source": "csindex_h00985"},
    ]
    db.upsert_benchmark(conn, rows)
    digest1 = db.benchmark_digest(conn)
    db.upsert_benchmark(conn, rows)
    assert db.count_benchmark(conn) == 2
    assert db.benchmark_digest(conn) == digest1
    assert db.query_benchmark(conn)[0]["trade_date"] == "2021-01-04"
    conn.close()


def test_calendar_and_real_payload_boundaries():
    days = _calendar_days()
    assert len(days) == 1445
    assert days[0] == date(2021, 1, 4) and days[-1] == date(2026, 12, 18)
    by_year = {}
    for d in days:
        by_year[d.year] = by_year.get(d.year, 0) + 1
    assert by_year == {2021: 243, 2022: 242, 2023: 242, 2024: 242, 2025: 243, 2026: 233}
    assert date(2021, 1, 3) not in set(days)

    ths_text = _fixture("ths_hs_600000_00_0.js")
    bars_21_22 = ths.parse_payload(
        ths_text, code="600000.SH", adjust=ADJUST_RAW,
        date_from=date(2021, 1, 4), date_to=date(2022, 12, 30),
        include_turnover_rate=False)
    assert len(bars_21_22) == 485
    assert bars_21_22[0].trade_date == date(2021, 1, 4)
    assert bars_21_22[0].close == 9.69
    assert bars_21_22[-1].trade_date == date(2022, 12, 30)
    assert bars_21_22[-1].close == 7.28
    assert all(b.source == "ths" and b.turnover_rate is None for b in bars_21_22)
    assert min(b.trade_date for b in bars_21_22) >= date(2021, 1, 4)
    assert max(b.trade_date for b in bars_21_22) <= date(2022, 12, 30)
    # 0.js 含 1999 以来历史，但过滤后不得带出 2020-12-31 或 2023-01-03
    assert date(2020, 12, 31) not in {b.trade_date for b in bars_21_22}
    assert date(2023, 1, 3) not in {b.trade_date for b in bars_21_22}

    ths_2021 = {
        b.trade_date: b for b in bars_21_22 if b.trade_date.year == 2021
    }
    tencent_bars = [
        b for b in tencent.parse_payload(
            _fixture("tencent_proxy_sh600000_raw_2021.json"),
            code="600000.SH", adjust=ADJUST_RAW)
        if date(2021, 1, 1) <= b.trade_date <= date(2021, 12, 31)
    ]
    assert len(tencent_bars) == 243
    assert {b.trade_date for b in tencent_bars} == set(ths_2021)
    assert all(abs(b.close - ths_2021[b.trade_date].close) < 1e-9 for b in tencent_bars)

    sina_bars = [
        b for b in sina.parse_payload(
            _fixture("sina_sh600000_raw_2000.json"), code="600000.SH")
        if date(2021, 1, 4) <= b.trade_date <= date(2022, 12, 30)
    ]
    assert len(sina_bars) == 485
    ths_map = {b.trade_date: b for b in bars_21_22}
    assert {b.trade_date for b in sina_bars} == set(ths_map)
    assert all(abs(b.close - ths_map[b.trade_date].close) < 1e-9 for b in sina_bars)


def test_sina_placeholder_rows_are_skipped_real_fixture():
    """真实 600095 报文：2025-03-17/18 为 volume=0 的停牌占位行，不得当有效日线。"""
    bars = sina.parse_payload(
        _fixture("sina_sh600095_raw_2000.json"), code="600095.SH")
    dates = {b.trade_date for b in bars}
    assert date(2025, 3, 17) not in dates
    assert date(2025, 3, 18) not in dates
    assert date(2025, 3, 14) in dates
    assert all((b.volume or 0) > 0 for b in bars)
    assert all(min(b.open, b.high, b.low, b.close) > 0 for b in bars)


def test_process_code_real_fixtures_and_sina_fallback():
    mod = _load_rebuild()
    cal = _calendar_days()
    texts_600000 = {
        "ths": _fixture("ths_hs_600000_00_0.js"),
        "tencent": _fixture("tencent_proxy_sh600000_raw_2021.json"),
        "sina": _fixture("sina_sh600000_raw_2000.json"),
    }
    full = mod.process_code(
        "600000.SH", cal,
        ths_fetcher=lambda url: texts_600000["ths"],
        tencent_fetcher=lambda url: texts_600000["tencent"],
        sina_fetcher=lambda url: texts_600000["sina"],
    )
    assert full["rows"] == 1445
    assert full["ths_rows"] == 1445
    assert full["tencent_filled"] == 0 and full["sina_filled"] == 0
    assert full["three_missing"] == []
    assert all(b.source == "ths" for b in full["bars"])
    assert full["bars"][0].trade_date == date(2021, 1, 4)
    assert full["bars"][-1].trade_date == date(2026, 12, 18)

    texts_002647 = {
        "ths": _fixture("ths_hs_002647_00_0.js"),
        "tencent": _fixture("tencent_proxy_sz002647_raw_2025.json"),
        "sina": _fixture("sina_sz002647_raw_2000.json"),
    }
    filled = mod.process_code(
        "002647.SZ", cal,
        ths_fetcher=lambda url: texts_002647["ths"],
        tencent_fetcher=lambda url: texts_002647["tencent"],
        sina_fetcher=lambda url: texts_002647["sina"],
    )
    assert filled["rows"] == 1438
    assert filled["ths_rows"] == 1437
    assert filled["tencent_filled"] == 0 and filled["sina_filled"] == 1
    assert filled["fallback_errors"] == []
    assert "2025-03-12" not in filled["three_missing"]
    assert "2021-03-09" in filled["three_missing"]
    by_date = {b.trade_date: b for b in filled["bars"]}
    assert by_date[date(2025, 3, 12)].source == "sina"
    assert by_date[date(2025, 3, 12)].close == 5.96
    assert by_date[date(2025, 3, 11)].source == "ths"
    assert by_date[date(2025, 3, 13)].source == "ths"
    assert filled["rows"] == filled["expected_days"] - len(filled["three_missing"])


def test_db_upsert_idempotent_and_date_boundary(tmp_path):
    mod = _load_rebuild()
    conn = db.connect(tmp_path / "idem.db")
    db.init_db(conn)
    calendar = TradingCalendar.from_json(
        FIXTURES / "calendar_ths_1A0001_2021_2026.json")
    db.save_trading_days(conn, calendar)
    ths_text = _fixture("ths_hs_600000_00_0.js")
    bars = ths.parse_payload(
        ths_text, code="600000.SH", adjust=ADJUST_RAW,
        date_from=mod.START, date_to=date(2022, 12, 30),
        include_turnover_rate=False)
    assert len(bars) == 485
    db.upsert_bars(conn, bars)
    digest1 = db.bars_digest(conn, adjust=ADJUST_RAW)
    # 重复跑 + 同一批内重复日期：不增行、指纹不变
    db.upsert_bars(conn, bars)
    db.upsert_bars(conn, bars + bars)
    assert db.count_bars(conn, adjust=ADJUST_RAW) == 485
    assert db.bars_digest(conn, adjust=ADJUST_RAW) == digest1
    rows = conn.execute(
        "SELECT trade_date FROM bars WHERE adjust='raw' ORDER BY trade_date").fetchall()
    dates = [r[0] for r in rows]
    assert len(dates) == len(set(dates)) == 485
    assert min(dates) == "2021-01-04" and max(dates) == "2022-12-30"
    assert "2021-01-03" not in dates
    assert conn.execute(
        "SELECT COUNT(*) FROM bars WHERE trade_date < '2021-01-04' "
        "OR trade_date > '2026-12-18'").fetchone()[0] == 0
    conn.close()
