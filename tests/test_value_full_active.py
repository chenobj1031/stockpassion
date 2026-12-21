"""活跃股全量管线测试：停牌过滤、断点续跑、raw 区间校验、活跃覆盖报告。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from stockpassion.value_pilot import collect, store  # noqa: E402
import collect_value_full as cvf  # noqa: E402
import make_value_coverage_report as mcr  # noqa: E402


def test_filter_active_valuation_removes_suspension_fill_after_raw_start():
    val_rows = [
        {"code": "000001.SZ", "trade_date": "2018-12-28", "close_price": 10.0},
        {"code": "000001.SZ", "trade_date": "2021-01-04", "close_price": 11.0},
        {"code": "000001.SZ", "trade_date": "2021-01-05", "close_price": 11.0},
        {"code": "000001.SZ", "trade_date": "2021-01-06", "close_price": 12.0},
    ]
    raw_rows = [
        {"trade_date": "2021-01-04"},
        {"trade_date": "2021-01-06"},
    ]
    kept, removed, unchecked, status = cvf.filter_active_valuation(val_rows, raw_rows)
    assert [r["trade_date"] for r in kept] == ["2018-12-28", "2021-01-04", "2021-01-06"]
    assert [r["trade_date"] for r in removed] == ["2021-01-05"]
    assert "停牌" in removed[0]["fill_reason"]
    assert unchecked == 1
    assert status[0] == "ok" and "removed=1" in status[1]

    # raw 整只不可用：不剔除，标查不到
    kept2, removed2, unchecked2, status2 = cvf.filter_active_valuation(val_rows, [])
    assert len(kept2) == 4 and removed2 == [] and unchecked2 == 0
    assert status2[0] == "unavailable"


def test_run_base_resume_skips_completed_stocks(monkeypatch, tmp_path):
    monkeypatch.setattr(cvf.collect, "load_calendar", lambda raw_db: ["2021-01-04"])
    conn = store.connect(tmp_path / "r.db")
    store.init_schema(conn)
    sample = {"stocks": [
        {"code": "000001.SZ", "code6": "000001", "name": None, "board": "深主板",
         "list_date": "1991-04-03", "delist_date": None, "status": "listed",
         "strata": ["全市场活跃"], "notes": []},
        {"code": "000002.SZ", "code6": "000002", "name": None, "board": "深主板",
         "list_date": "1991-01-29", "delist_date": None, "status": "listed",
         "strata": ["全市场活跃"], "notes": []},
    ]}
    store.upsert_source_status(conn, [
        {"code": "000001.SZ", "source": "base", "status": "ok", "detail": "done"}])
    called: list[str] = []

    def fake_worker(item, calendar_days, mode):
        called.append(item["code"])
        return {
            "code": item["code"], "item": item,
            "fin": {"reports": [], "survey": {}, "org_type": None},
            "statuses": {"raw_db": ("ok", "rows=1")},
            "raw_rows": [], "val_rows": [], "removed": [],
        }

    monkeypatch.setattr(cvf, "base_worker", fake_worker)
    args = argparse.Namespace(force=False, workers=1)
    cvf.run_base(args, conn, sample, "active")
    assert called == ["000002.SZ"]
    statuses = dict(conn.execute(
        "SELECT code, status FROM source_status WHERE source='base'").fetchall())
    assert statuses == {"000001.SZ": "ok", "000002.SZ": "ok"}
    conn.close()


def test_validate_valuation_vs_raw_skips_pre_raw_rows(tmp_path):
    conn = store.connect(tmp_path / "v.db")
    store.init_schema(conn)
    store.upsert_stocks(conn, [{"code": "000001.SZ", "board": "深主板", "is_financial": 0, "source": "x"}])
    store.upsert_raw_bars(conn, [{
        "code": "000001.SZ", "trade_date": "2021-01-04", "open": 10.0, "high": 10.0,
        "low": 10.0, "close": 10.5, "volume": 1, "amount": 1.0, "source": "raw_db"}])
    store.upsert_valuation(conn, [
        {"code": "000001.SZ", "trade_date": "2020-12-31", "close_price": 10.0, "source": "x"},
        {"code": "000001.SZ", "trade_date": "2021-01-04", "close_price": 10.5, "source": "x"},
    ])
    res = collect.validate_valuation_vs_raw(conn, raw_start="2021-01-04")
    assert res["n"] == 1 and res["match"] == 1 and res["mismatch"] == 0
    assert res["missing_raw"] == 0
    assert res["unchecked_pre_raw"] == 1 and res["unchecked_pre_raw_stocks"] == 1
    # 退市模式（raw_start=None）不做区间跳过：2020 行算“估值有 raw 无”
    res2 = collect.validate_valuation_vs_raw(conn)
    assert res2["unchecked_pre_raw"] == 0 and res2["missing_raw"] == 1
    conn.close()


def test_validate_dividend_vs_raw_skips_pre_raw_events(tmp_path):
    conn = store.connect(tmp_path / "d.db")
    store.init_schema(conn)
    store.upsert_raw_bars(conn, [
        {"code": "000001.SZ", "trade_date": "2021-06-01", "open": 10.0, "high": 10.0,
         "low": 10.0, "close": 10.0, "volume": 1, "amount": 1.0, "source": "raw_db"},
        {"code": "000001.SZ", "trade_date": "2021-06-02", "open": 9.9, "high": 10.0,
         "low": 9.9, "close": 10.0, "volume": 1, "amount": 1.0, "source": "raw_db"},
    ])
    exr = json.dumps({"ex_rights": {"cash_per_share": 0.1, "bonus_ratio": None,
                                    "transfer_ratio": None, "share_ratio": None}})
    store.upsert_actions(conn, [
        {"code": "000001.SZ", "ex_date": "2020-06-02", "action_type": "cash_dividend",
         "cash_per_share": 0.1, "source": "cninfo", "verification_json": exr},
        {"code": "000001.SZ", "ex_date": "2021-06-02", "action_type": "cash_dividend",
         "cash_per_share": 0.1, "source": "cninfo", "verification_json": exr},
    ])
    res = collect.validate_dividend_vs_raw(conn, raw_start="2021-01-04")
    assert res["events"] == 2
    assert res["unchecked_pre_raw"] == 1
    assert res["checked"] == 1
    assert res["ex_date_missing_raw"] == 0
    assert res["max_abs_gap"] < 1e-9
    conn.close()


def test_validate_announcement_dates_active_samples_latest_two(monkeypatch, tmp_path):
    conn = store.connect(tmp_path / "ann.db")
    store.init_schema(conn)
    store.upsert_stock_life(conn, [{
        "code": "000001.SZ", "list_date": "1991-04-03", "delist_date": None,
        "board": "深主板", "status": "listed", "source": "pit"}])
    store.upsert_reports(conn, [
        {"code": "000001.SZ", "report_date": "2023-12-31", "notice_date": "2024-04-29", "source": "f10"},
        {"code": "000001.SZ", "report_date": "2024-12-31", "notice_date": "2025-04-29", "source": "f10"},
        {"code": "000001.SZ", "report_date": "2025-12-31", "notice_date": "2026-04-29", "source": "f10"},
    ])
    calls: list[tuple] = []

    def fake_query(code, org_id, keyword, date_from, date_to, page_size=30):
        calls.append((date_from, date_to))
        if date_from.startswith("2025"):
            return [{"date": "2025-04-29", "title": "2024年年度报告"}]
        return [{"date": "2026-04-29", "title": "2025年年度报告"}]

    monkeypatch.setattr(collect.sources, "cninfo_query", fake_query)
    res = collect.validate_announcement_dates(
        conn, {"stocks": [{"code": "000001.SZ"}]},
        {"000001": {"org_id": "gssz0000001"}}, sample_every=1)
    assert [c[0] for c in calls] == ["2025-01-01", "2026-01-01"]
    assert res["n"] == 2 and res["match"] == 2 and res["mismatch"] == 0 and res["missing"] == 0
    conn.close()


def test_active_report_smoke(tmp_path):
    conn = store.connect(tmp_path / "a.db")
    store.init_schema(conn)
    store.upsert_stock_life(conn, [{
        "code": "000001.SZ", "list_date": "1991-04-03", "delist_date": None,
        "board": "深主板", "status": "listed", "source": "pit"}])
    store.upsert_raw_bars(conn, [{
        "code": "000001.SZ", "trade_date": "2021-01-04", "open": 10.0, "high": 10.0,
        "low": 10.0, "close": 10.5, "volume": 1, "amount": 1.0, "source": "raw_db"}])
    store.upsert_valuation(conn, [
        {"code": "000001.SZ", "trade_date": "2020-12-31", "close_price": 10.0,
         "pe_ttm": 10.0, "pb_mrq": 1.0, "source": "x"},
        {"code": "000001.SZ", "trade_date": "2021-01-04", "close_price": 10.5,
         "pe_ttm": 11.0, "pb_mrq": 1.1, "source": "x"},
    ])
    store.upsert_reports(conn, [{
        "code": "000001.SZ", "report_date": "2020-12-31", "notice_date": "2021-04-20",
        "source": "f10"}])
    store.upsert_actions(conn, [{
        "code": "000001.SZ", "ex_date": "2021-06-02", "action_type": "cash_dividend",
        "cash_per_share": 0.1, "source": "cninfo", "verification_json": "{}"}])
    store.upsert_action_status(conn, [{
        "code": "000001.SZ", "status": "covered", "detail": "ok", "events_n": 1,
        "search_log_json": "{}", "checked_on": "2026-12-21"}])
    store.upsert_source_status(conn, [
        {"code": "000001.SZ", "source": "valuation", "status": "ok", "detail": "rows=2"}])
    store.upsert_risk_status(conn, [{
        "code": "000001.SZ", "start_date": "2020-01-01", "end_date": None,
        "type": "ST", "source": "pit"}])
    store.upsert_validation(conn, [
        {"check_name": "valuation_vs_raw", "n": 1, "summary_json": json.dumps({
            "stocks_compared": 1, "valuation_dates": 2, "n": 1, "match": 1, "mismatch": 0,
            "missing_raw": 0, "unchecked_pre_raw": 1, "unchecked_pre_raw_stocks": 1,
            "suspension_removed": 0, "suspension_removed_stocks": 0})},
        {"check_name": "dividend_vs_raw", "n": 1, "summary_json": json.dumps({
            "events": 1, "ex_dates": 1, "checked": 0, "ex_date_missing_raw": 0,
            "prev_close_missing_raw": 0, "unchecked_pre_raw": 1, "mean_abs_gap": None,
            "median_abs_gap": None, "max_abs_gap": None})},
    ])
    args = argparse.Namespace(
        db=tmp_path / "a.db", out_md=tmp_path / "a.md", out_csv=tmp_path / "a.csv")
    assert mcr.active_report(conn, args) == 0
    md = (tmp_path / "a.md").read_text(encoding="utf-8")
    csv_text = (tmp_path / "a.csv").read_text(encoding="utf-8-sig")
    assert "样本 N=1" in md
    assert "000001.SZ" in csv_text
    assert "2018-2020 估值" in md
    conn.close()
