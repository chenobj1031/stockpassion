"""Stage A 试跑逻辑测试：用真实样本与假传输层，不联网。"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json

import pytest

from stockpassion import db
from stockpassion.calendar import TradingCalendar
from stockpassion.models import DailyBar
from stockpassion.pilot import (
    PilotListError,
    compare_bars,
    load_pilot_list,
    parse_pilot_stocks,
    pick_crosscheck,
    run_pilot,
)
from stockpassion.sources import tencent, ths
from stockpassion.sources.base import SourceError
from stockpassion.throttle import FetchFailedError, FetchStats, RateLimitAbort

START = dt.date(2024, 1, 1)
END = dt.date(2024, 12, 31)


@pytest.fixture(scope="session")
def calendar(calendar_path) -> TradingCalendar:
    return TradingCalendar.from_json(calendar_path)


@pytest.fixture(scope="session")
def pilot_stocks(pilot_payload):
    return parse_pilot_stocks(pilot_payload)


class FakeSource:
    """假传输层：用真实样本构造日线，可指定某只代码抛错或变更。"""

    def __init__(self, bars_fn, *, stats=None, fail_codes=None, rate_limit_codes=None,
                 retry_codes=None):
        self._bars_fn = bars_fn
        self._stats = stats
        self._fail_codes = set(fail_codes or ())
        self._rate_limit_codes = set(rate_limit_codes or ())
        self._retry_codes = set(retry_codes or ())
        self.calls: list[str] = []

    def fetch_bars(self, code, start, end, *, adjust="raw"):
        self.calls.append(code)
        if self._stats is not None:
            self._stats.requests += 1
            if code in self._retry_codes:
                self._stats.retries += 1
        if code in self._rate_limit_codes:
            raise RateLimitAbort(f"累计限流达到阈值: {code}")
        if code in self._fail_codes:
            raise FetchFailedError(f"HTTP 500: {code}")
        bars = self._bars_fn(code, adjust)
        return [b for b in bars if start <= b.trade_date <= end]


def ths_bars_factory(ths_raw_text):
    def make(code, adjust="raw"):
        return ths.parse_payload(ths_raw_text, code=code, adjust=adjust)
    return make


def tencent_bars_factory(tencent_proxy_600000_raw_text):
    base = tencent.parse_payload(
        tencent_proxy_600000_raw_text, code="600000.SH", adjust="raw")

    def make(code, adjust="raw"):
        return [dataclasses.replace(bar, code=code) for bar in base]
    return make


# ---------- 名单解析 ----------

def test_pilot_list_parses_50_stocks(pilot_stocks, pilot_payload):
    assert len(pilot_stocks) == 50
    assert len({s.code for s in pilot_stocks}) == 50
    assert {s.board for s in pilot_stocks} == {"沪主板", "深主板", "创业板", "科创板"}
    assert all(s.code == s.code.upper() and s.code.endswith((".SH", ".SZ")) for s in pilot_stocks)
    assert len(pilot_payload["skips"]) == 2


def test_parse_pilot_stocks_rejects_duplicates(pilot_payload):
    payload = json.loads(json.dumps(pilot_payload))
    payload["stocks"] = payload["stocks"][:2]
    payload["stocks"][1] = dict(payload["stocks"][0])
    with pytest.raises(PilotListError) as excinfo:
        parse_pilot_stocks(payload)
    assert "重复" in str(excinfo.value)


def test_parse_pilot_stocks_rejects_non_canonical_code(pilot_payload):
    payload = json.loads(json.dumps(pilot_payload))
    payload["stocks"][0]["code"] = "600000"
    with pytest.raises(PilotListError):
        parse_pilot_stocks(payload)


def test_load_pilot_list_missing_file(tmp_path):
    with pytest.raises(PilotListError):
        load_pilot_list(tmp_path / "nope.json")


# ---------- 交叉核对 ----------

def test_compare_bars_identical_passes(ths_raw_text, tencent_proxy_600000_raw_text):
    primary = ths.parse_payload(ths_raw_text, code="600000.SH", adjust="raw")
    other = tencent.parse_payload(
        tencent_proxy_600000_raw_text, code="600000.SH", adjust="raw")
    other = [b for b in other if START <= b.trade_date <= END]
    result = compare_bars(primary, other)
    assert result["dates_equal"] is True
    assert result["n_primary"] == result["n_other"] == 242
    assert result["max_price_rel_diff"] == 0.0
    # 腾讯按整手取整，实测最大差 50 股；口径为 ≤100 股（1 手）
    assert result["max_volume_diff"] <= 100
    assert result["volume_within_tolerance"] is True
    assert result["passed"] is True


def test_compare_bars_detects_price_shift(ths_raw_text, tencent_proxy_600000_raw_text):
    primary = ths.parse_payload(ths_raw_text, code="600000.SH", adjust="raw")
    other = [
        b for b in tencent.parse_payload(
            tencent_proxy_600000_raw_text, code="600000.SH", adjust="raw")
        if START <= b.trade_date <= END
    ]
    other[0] = dataclasses.replace(other[0], close=other[0].close * 1.001)
    result = compare_bars(primary, other)
    assert result["passed"] is False
    assert result["price_within_tolerance"] is False
    assert result["max_price_rel_diff"] > 0.0005


def test_compare_bars_detects_missing_date(ths_raw_text, tencent_proxy_600000_raw_text):
    primary = ths.parse_payload(ths_raw_text, code="600000.SH", adjust="raw")
    other = [
        b for b in tencent.parse_payload(
            tencent_proxy_600000_raw_text, code="600000.SH", adjust="raw")
        if START <= b.trade_date <= END
    ][1:]
    result = compare_bars(primary, other)
    assert result["dates_equal"] is False
    assert result["passed"] is False
    assert result["only_primary_dates"] == ["2024-01-02"]


def test_compare_bars_detects_volume_diff(ths_raw_text, tencent_proxy_600000_raw_text):
    primary = ths.parse_payload(ths_raw_text, code="600000.SH", adjust="raw")
    other = [
        b for b in tencent.parse_payload(
            tencent_proxy_600000_raw_text, code="600000.SH", adjust="raw")
        if START <= b.trade_date <= END
    ]
    other[0] = dataclasses.replace(other[0], volume=other[0].volume + 200)
    result = compare_bars(primary, other)
    assert result["passed"] is False
    assert result["volume_within_tolerance"] is False
    assert result["max_volume_diff"] == 200


def test_compare_bars_allows_one_lot_rounding(ths_raw_text, tencent_proxy_600000_raw_text):
    primary = ths.parse_payload(ths_raw_text, code="600000.SH", adjust="raw")
    other = [
        b for b in tencent.parse_payload(
            tencent_proxy_600000_raw_text, code="600000.SH", adjust="raw")
        if START <= b.trade_date <= END
    ]
    other[0] = dataclasses.replace(other[0], volume=other[0].volume + 50)
    result = compare_bars(primary, other)
    assert result["volume_within_tolerance"] is True
    assert result["passed"] is True


def test_pick_crosscheck_covers_boards_and_is_deterministic(pilot_stocks):
    first = pick_crosscheck(pilot_stocks, 5)
    second = pick_crosscheck(pilot_stocks, 5)
    assert [s.code for s in first] == [s.code for s in second]
    assert len(first) == 5
    assert len({s.code for s in first}) == 5
    assert {s.board for s in first} == {"沪主板", "深主板", "创业板", "科创板"}


def test_pick_crosscheck_handles_fewer_stocks(pilot_stocks):
    picked = pick_crosscheck(pilot_stocks[:2], 5)
    assert len(picked) == 2


# ---------- 试跑主流程 ----------

def test_run_pilot_end_to_end_all_50(tmp_path, calendar, pilot_stocks,
                                     ths_raw_text, tencent_proxy_600000_raw_text):
    stats = FetchStats()
    cross_stats = FetchStats()
    source = FakeSource(ths_bars_factory(ths_raw_text), stats=stats)
    tencent_source = FakeSource(tencent_bars_factory(tencent_proxy_600000_raw_text),
                                stats=cross_stats)
    report_path = tmp_path / "reports" / "report.json"

    report = run_pilot(
        pilot_stocks,
        source=source,
        tencent_source=tencent_source,
        calendar=calendar,
        db_path=tmp_path / "pilot.db",
        start=START,
        end=END,
        stats=stats,
        crosscheck_stats=cross_stats,
        report_path=report_path,
        crosscheck_n=5,
    )

    summary = report["summary"]
    assert summary["planned"] == 50
    assert summary["attempted"] == 50
    assert summary["ok"] == 50
    assert summary["failed"] == 0
    assert summary["not_attempted"] == 0
    assert summary["expected_trading_days"] == 242
    assert summary["rows_fetched"] == 50 * 242
    assert summary["db_rows_total"] == 50 * 242
    assert summary["full_coverage_stocks"] == 50
    assert summary["partial_coverage_stocks"] == 0
    assert summary["ohlc_anomalies"] == 0
    assert summary["out_of_calendar_days"] == 0
    assert summary["aborted"] is None
    assert summary["requests"] == 50
    assert summary["retries"] == 0
    assert summary["rate_limit_hits"] == 0

    assert report["idempotency"]["passed"] is True
    assert report["idempotency"]["rows_replayed"] == 50 * 242
    assert report["idempotency"]["count_before"] == report["idempotency"]["count_after"]
    assert report["idempotency"]["digest_before"] == report["idempotency"]["digest_after"]

    crosscheck = report["crosscheck"]
    assert crosscheck["all_passed"] is True
    assert len(crosscheck["items"]) == 5
    assert {item["board"] for item in crosscheck["items"]} == {
        "沪主板", "深主板", "创业板", "科创板"}
    assert all(item["passed"] for item in crosscheck["items"])
    assert crosscheck["stats"]["requests"] == 5

    assert len(report["results"]) == 50
    assert all(r["status"] == "ok" and r["n"] == 242 for r in report["results"])
    assert report["failures"] == []
    assert report["coverage_below_full"] == []

    written = json.loads(report_path.read_text(encoding="utf-8"))
    assert written["summary"]["ok"] == 50
    assert len(written["results"]) == 50

    # 再跑一次到同一个库：行数与内容指纹保持不变
    conn = db.connect(tmp_path / "pilot.db")
    digest_first = db.bars_digest(conn, adjust="raw")
    count_first = db.count_bars(conn, adjust="raw")
    conn.close()
    report2 = run_pilot(
        pilot_stocks[:2],
        source=FakeSource(ths_bars_factory(ths_raw_text)),
        tencent_source=FakeSource(tencent_bars_factory(tencent_proxy_600000_raw_text)),
        calendar=calendar,
        db_path=tmp_path / "pilot.db",
        start=START,
        end=END,
        crosscheck_n=1,
    )
    assert report2["idempotency"]["passed"] is True
    conn = db.connect(tmp_path / "pilot.db")
    assert db.count_bars(conn, adjust="raw") == count_first
    assert db.bars_digest(conn, adjust="raw") == digest_first
    conn.close()


def test_run_pilot_records_failure_without_abort(tmp_path, calendar, pilot_stocks,
                                                 ths_raw_text,
                                                 tencent_proxy_600000_raw_text):
    stocks = pilot_stocks[:4]
    failing = stocks[1].code
    source = FakeSource(ths_bars_factory(ths_raw_text), fail_codes={failing})
    report = run_pilot(
        stocks,
        source=source,
        tencent_source=FakeSource(tencent_bars_factory(tencent_proxy_600000_raw_text)),
        calendar=calendar,
        db_path=tmp_path / "p.db",
        start=START,
        end=END,
        max_failures=2,
        crosscheck_n=2,
    )
    summary = report["summary"]
    assert summary["attempted"] == 4
    assert summary["ok"] == 3
    assert summary["failed"] == 1
    assert summary["aborted"] is None
    assert [f["code"] for f in report["failures"]] == [failing]
    assert "FetchFailedError" in report["failures"][0]["error"]
    assert report["results"][1]["status"] == "failed"
    assert report["results"][1]["n"] == 0
    assert report["results"][1]["missing_days"] == 242


def test_run_pilot_aborts_when_failures_exceed_threshold(tmp_path, calendar, pilot_stocks,
                                                         ths_raw_text,
                                                         tencent_proxy_600000_raw_text):
    stocks = pilot_stocks[:4]
    source = FakeSource(ths_bars_factory(ths_raw_text), fail_codes={stocks[0].code})
    report = run_pilot(
        stocks,
        source=source,
        tencent_source=FakeSource(tencent_bars_factory(tencent_proxy_600000_raw_text)),
        calendar=calendar,
        db_path=tmp_path / "p.db",
        start=START,
        end=END,
        max_failures=0,
    )
    summary = report["summary"]
    assert summary["attempted"] == 1
    assert summary["failed"] == 1
    assert summary["not_attempted"] == 3
    assert "失败 1 只" in summary["aborted"]
    assert len(source.calls) == 1


def test_run_pilot_aborts_on_rate_limit(tmp_path, calendar, pilot_stocks,
                                        ths_raw_text, tencent_proxy_600000_raw_text):
    stocks = pilot_stocks[:4]
    source = FakeSource(
        ths_bars_factory(ths_raw_text), rate_limit_codes={stocks[0].code})
    report = run_pilot(
        stocks,
        source=source,
        tencent_source=FakeSource(tencent_bars_factory(tencent_proxy_600000_raw_text)),
        calendar=calendar,
        db_path=tmp_path / "p.db",
        start=START,
        end=END,
    )
    summary = report["summary"]
    assert summary["attempted"] == 1
    assert summary["failed"] == 1
    assert summary["not_attempted"] == 3
    assert "限流中止" in summary["aborted"]
    assert "RateLimitAbort" not in (report["failures"][0]["error"] or "")
    assert "累计限流" in report["failures"][0]["error"]


def test_run_pilot_aborts_on_time_threshold(tmp_path, calendar, pilot_stocks,
                                            ths_raw_text, tencent_proxy_600000_raw_text):
    report = run_pilot(
        pilot_stocks[:3],
        source=FakeSource(ths_bars_factory(ths_raw_text)),
        tencent_source=FakeSource(tencent_bars_factory(tencent_proxy_600000_raw_text)),
        calendar=calendar,
        db_path=tmp_path / "p.db",
        start=START,
        end=END,
        max_total_seconds=-1.0,
    )
    summary = report["summary"]
    assert summary["attempted"] == 0
    assert summary["not_attempted"] == 3
    assert "耗时" in summary["aborted"]


def test_run_pilot_detects_partial_coverage_and_out_of_calendar(
        tmp_path, calendar, pilot_stocks, ths_raw_text, tencent_proxy_600000_raw_text):
    stocks = pilot_stocks[:2]
    full = ths.parse_payload(ths_raw_text, code=stocks[0].code, adjust="raw")
    partial = full[10:]  # 少 10 个交易日

    def bars_fn(code, adjust):
        if code == stocks[0].code:
            return partial
        # 第二只把最后一根换到周六 2024-01-06（非交易日）
        swapped = list(full)
        swapped[-1] = dataclasses.replace(
            swapped[-1], trade_date=dt.date(2024, 1, 6), code=code)
        return [dataclasses.replace(b, code=code) for b in swapped]

    report = run_pilot(
        stocks,
        source=FakeSource(bars_fn),
        tencent_source=FakeSource(tencent_bars_factory(tencent_proxy_600000_raw_text)),
        calendar=calendar,
        db_path=tmp_path / "p.db",
        start=START,
        end=END,
        crosscheck_n=0,
    )
    by_code = {r["code"]: r for r in report["results"]}

    first = by_code[stocks[0].code]
    assert first["n"] == 232
    assert first["missing_days"] == 10
    assert first["coverage"] == pytest.approx(232 / 242, abs=1e-6)
    assert first["out_of_calendar_days"] == 0

    second = by_code[stocks[1].code]
    assert second["n"] == 242
    assert second["missing_days"] == 1  # 被换走的那一天
    assert second["out_of_calendar_days"] == 1

    assert report["summary"]["partial_coverage_stocks"] == 2
    assert report["summary"]["out_of_calendar_days"] == 1
    assert {item["code"] for item in report["coverage_below_full"]} == {
        stocks[0].code, stocks[1].code}


def test_run_pilot_records_per_stock_retries(tmp_path, calendar, pilot_stocks,
                                             ths_raw_text, tencent_proxy_600000_raw_text):
    stocks = pilot_stocks[:2]
    stats = FetchStats()
    source = FakeSource(
        ths_bars_factory(ths_raw_text), stats=stats, retry_codes={stocks[0].code})
    report = run_pilot(
        stocks,
        source=source,
        tencent_source=FakeSource(tencent_bars_factory(tencent_proxy_600000_raw_text)),
        calendar=calendar,
        db_path=tmp_path / "p.db",
        start=START,
        end=END,
        stats=stats,
        crosscheck_n=0,
    )
    assert report["results"][0]["retries"] == 1
    assert report["results"][0]["requests"] == 1
    assert report["results"][1]["retries"] == 0
    assert report["summary"]["retries"] == 1
    assert report["fetch_stats"]["requests"] == 2


def test_run_pilot_handles_crosscheck_fetch_failure(tmp_path, calendar, pilot_stocks,
                                                    ths_raw_text):
    stocks = pilot_stocks[:2]
    tencent_source = FakeSource(
        lambda code, adjust: [], fail_codes={stocks[0].code, stocks[1].code})
    report = run_pilot(
        stocks,
        source=FakeSource(ths_bars_factory(ths_raw_text)),
        tencent_source=tencent_source,
        calendar=calendar,
        db_path=tmp_path / "p.db",
        start=START,
        end=END,
        crosscheck_n=2,
    )
    assert report["summary"]["ok"] == 2
    assert report["crosscheck"]["all_passed"] is False
    assert len(report["crosscheck"]["items"]) == 2
    assert all("FetchFailedError" in item["error"] for item in report["crosscheck"]["items"])


def test_run_pilot_rejects_empty_stock_list(calendar):
    with pytest.raises(ValueError):
        run_pilot(
            [],
            source=FakeSource(lambda code, adjust: []),
            tencent_source=FakeSource(lambda code, adjust: []),
            calendar=calendar,
            db_path=":memory:",
            start=START,
            end=END,
        )


def test_run_pilot_defaults_to_raw_and_rejects_forward(
        tmp_path, calendar, pilot_stocks, ths_raw_text, tencent_proxy_600000_raw_text):
    """P0-1：run_pilot 默认只写 raw，旧 forward 口径直接拒绝。"""
    stocks = pilot_stocks[:2]
    db_path = tmp_path / "raw_only.db"
    report = run_pilot(
        stocks,
        source=FakeSource(ths_bars_factory(ths_raw_text)),
        tencent_source=FakeSource(tencent_bars_factory(tencent_proxy_600000_raw_text)),
        calendar=calendar,
        db_path=db_path,
        start=START,
        end=END,
        crosscheck_n=0,
    )
    assert report["summary"]["ok"] == 2
    conn = db.connect(db_path)
    assert db.count_bars(conn, adjust="raw") == 2 * 242
    assert db.count_bars(conn, adjust="forward") == 0
    assert db.count_legacy_bars(conn) == 0
    conn.close()

    with pytest.raises(ValueError):
        run_pilot(
            stocks,
            source=FakeSource(ths_bars_factory(ths_raw_text)),
            tencent_source=FakeSource(tencent_bars_factory(tencent_proxy_600000_raw_text)),
            calendar=calendar,
            db_path=tmp_path / "should_not_exist.db",
            start=START,
            end=END,
            adjust="forward",
        )


def test_fetch_and_store_defaults_raw_and_rejects_forward(tmp_path, ths_raw_text):
    from stockpassion.pilot import fetch_and_store

    conn = db.connect(tmp_path / "fs.db")
    db.init_db(conn)
    source = FakeSource(ths_bars_factory(ths_raw_text))
    bars = fetch_and_store(conn, source, "600000.SH", START, END)
    assert len(bars) == 242
    assert all(bar.adjust == "raw" for bar in bars)
    assert db.count_bars(conn, adjust="raw") == 242
    with pytest.raises(ValueError):
        fetch_and_store(conn, source, "600000.SH", START, END, adjust="forward")
    conn.close()
