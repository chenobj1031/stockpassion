"""退市股全量数据管线测试：重整转增、股本 as-of、TTM、存储与校验抽样。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from stockpassion.actions_parse import ActionParseError, parse_announcement_text  # noqa: E402
from stockpassion.value_pilot import collect, store  # noqa: E402
from stockpassion.value_pilot.collect import _events_from_parsed  # noqa: E402
import collect_value_full as cvf  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "announcements"


def parse_fixture(name: str, announcement_date: str | None = None) -> dict:
    return parse_announcement_text(
        (FIX / name).read_text(encoding="utf-8"),
        prefer_a_share=True, announcement_date=announcement_date)


def test_restructuring_transfer_without_ex_date_is_non_applicable(monkeypatch, tmp_path):
    text = (FIX / "300362_2021_restructure_1210183340.txt").read_text(encoding="utf-8")
    with pytest.raises(ActionParseError, match="未找到除权除息日"):
        parse_announcement_text(text, prefer_a_share=True, announcement_date="2021-06-07")

    def fake_search(code, org_id):
        return ([{
            "announcement_id": "1210183340", "date": "2021-06-07",
            "title": "成都天翔环境股份有限公司关于重整计划中资本公积转增股本实施的公告",
            "url": "https://static.cninfo.com.cn/finalpage/2021-06-07/1210183340.PDF",
        }], {"实施公告": 1}, False)

    monkeypatch.setattr(collect, "search_stock_announcements", fake_search)
    monkeypatch.setattr(collect, "fetch_announcement_text", lambda *a, **k: text)
    res = collect.fetch_actions_for_stock("300362.SZ", "org", tmp_path)
    assert res["status"] == "non_applicable"
    assert res["events"] == []
    assert "重整转增不向原股东分配" in res["detail"]

    # 600306：公告有除权日，事件入库但 share_ratio 置空（不调股数）
    p = parse_fixture("600306_2023_restructure_1218665810.txt", "2023-12-20")
    assert p["transfer_share_ratio_entitlement"] == 0.85
    events = _events_from_parsed(
        "600306.SH", p,
        {"date": "2023-12-20", "announcement_id": "1218665810",
         "url": "https://static.cninfo.com.cn/finalpage/2023-12-20/1218665810.PDF",
         "title": "沈阳商业城股份有限公司关于公司重整计划资本公积金转增股本事项实施的公告"})
    assert len(events) == 1
    assert events[0]["share_ratio"] is None
    assert events[0]["verification_json"]["non_applicable"] == "restructuring_transfer_not_to_existing_shareholders"
    assert events[0]["verification_json"]["announced_share_ratio"] == 0.85


def test_delisted_valuation_uses_announced_shares_asof_and_ttm():
    raw_rows = [
        {"trade_date": d, "close": 10.0}
        for d in ("2020-01-02", "2020-01-03", "2020-01-06", "2020-01-07", "2020-09-01", "2020-09-02")
    ]
    shares = [
        {"end_date": "2019-12-31", "notice_date": "2020-01-02", "total_shares": 100.0, "float_shares": 80.0},
        {"end_date": "2020-01-03", "notice_date": "2020-01-04", "total_shares": 200.0, "float_shares": 150.0},
        {"end_date": "2020-01-06", "notice_date": "2020-01-06", "total_shares": 300.0, "float_shares": 250.0},
    ]
    reports = [
        {"report_date": "2019-06-30", "notice_date": "2019-08-30",
         "parent_net_profit": 40.0, "total_parent_equity": 900.0},
        {"report_date": "2019-12-31", "notice_date": "2020-01-02",
         "parent_net_profit": 100.0, "total_parent_equity": 1000.0},
        {"report_date": "2020-06-30", "notice_date": "2020-08-30",
         "parent_net_profit": 60.0, "total_parent_equity": 1050.0},
    ]
    res = cvf.build_delisted_valuation("TEST.SZ", "深主板", raw_rows, shares, reports)
    assert res["status"][0] == "ok"
    by_date = {r["trade_date"]: r for r in res["rows"]}
    # 01-03 的 200 股方案 01-04 才公告，不能用；01-06 起才切到 300 股
    assert by_date["2020-01-02"]["total_shares"] == 100.0
    assert by_date["2020-01-03"]["total_shares"] == 100.0
    assert by_date["2020-01-06"]["total_shares"] == 300.0
    assert by_date["2020-01-07"]["total_shares"] == 300.0
    assert by_date["2020-01-02"]["total_market_cap"] == 1000.0
    assert by_date["2020-01-03"]["total_market_cap"] == 1000.0
    assert by_date["2020-01-06"]["total_market_cap"] == 3000.0
    # 2020-01-02 只有 2019 中报生效（TTM 缺 2018 同期→PE 空；PB=1000/900）
    # 公告日 T+1 生效：2019 年报 2020-01-02 公告，2020-01-03 起可用；PE=1000/100=10，PB=1000/1000=1
    assert by_date["2020-01-02"]["pe_ttm"] is None
    assert by_date["2020-01-02"]["pb_mrq"] == pytest.approx(1000.0 / 900.0)
    assert by_date["2020-01-03"]["pe_ttm"] == pytest.approx(10.0)
    assert by_date["2020-01-03"]["pb_mrq"] == pytest.approx(1.0)
    # 2020 中报 2020-09-01 生效：TTM=100+60-40=120，PE=3000/120=25；PB=3000/1050
    assert by_date["2020-09-01"]["pe_ttm"] == pytest.approx(25.0)
    assert by_date["2020-09-01"]["pb_mrq"] == pytest.approx(3000.0 / 1050.0)

    # 缺上年同期中报时 TTM 查不到，PE 留空；PB 仍可用归母权益
    only_semi = [{"report_date": "2020-06-30", "notice_date": "2020-08-30",
                  "parent_net_profit": 60.0, "total_parent_equity": 500.0}]
    res2 = cvf.build_delisted_valuation("TEST2.SZ", "深主板", raw_rows, shares, only_semi)
    r2 = {r["trade_date"]: r for r in res2["rows"]}
    assert r2["2020-09-01"]["pe_ttm"] is None
    assert r2["2020-09-01"]["pb_mrq"] == pytest.approx(3000.0 / 500.0)

    # 股本查不到：整只标 unavailable，不估算
    res3 = cvf.build_delisted_valuation("TEST3.SZ", "深主板", raw_rows, [], reports)
    assert res3["status"][0] == "unavailable"
    assert "东财 F10 股本为空" in res3["status"][1]
    assert res3["rows"] == []


def test_store_share_capital_upsert_primary_key(tmp_path):
    conn = store.connect(tmp_path / "t.db")
    store.init_schema(conn)
    rows = [{"code": "300362.SZ", "end_date": "2021-06-15", "notice_date": "2021-06-07",
             "total_shares": 1551466951.0, "float_shares": 396658551.0, "source": "eastmoney_f10_equity"}]
    store.upsert_share_capital(conn, rows)
    store.upsert_share_capital(conn, [{**rows[0], "total_shares": 1551466952.0}])
    got = conn.execute("SELECT total_shares FROM share_capital WHERE code='300362.SZ'").fetchall()
    assert len(got) == 1 and got[0][0] == 1551466952.0
    conn.close()


def test_validate_announcement_dates_only_samples_pre_delist_reports(monkeypatch, tmp_path):
    conn = store.connect(tmp_path / "v.db")
    store.init_schema(conn)
    store.upsert_stock_life(conn, [{
        "code": "000502.SZ", "list_date": "1991-01-01", "delist_date": "2022-06-27",
        "board": "深主板", "status": "delisted", "source": "pit"}])
    store.upsert_reports(conn, [
        {"code": "000502.SZ", "report_date": "2021-12-31", "notice_date": "2022-04-29",
         "source": "f10"},
        {"code": "000502.SZ", "report_date": "2024-12-31", "notice_date": "2025-04-29",
         "source": "f10"},
    ])
    calls: list[tuple] = []

    def fake_query(code, org_id, keyword, date_from, date_to, page_size=30):
        calls.append((code, org_id, keyword, date_from, date_to))
        return [{"date": "2022-04-29", "title": "2021年年度报告"}]

    monkeypatch.setattr(collect.sources, "cninfo_query", fake_query)
    sample = {"stocks": [{"code": "000502.SZ"}]}
    res = collect.validate_announcement_dates(
        conn, sample, {"000502": {"org_id": "gssz0000502"}}, sample_every=1)
    assert len(calls) == 1
    assert calls[0][3] == "2022-01-01" and calls[0][4] == "2022-12-31"
    assert res["n"] == 1 and res["match"] == 1 and res["mismatch"] == 0 and res["missing"] == 0
    conn.close()


def test_share_asof_audit_classifies_action_and_restructuring(tmp_path):
    conn = store.connect(tmp_path / "a.db")
    store.init_schema(conn)
    store.upsert_stock_life(conn, [
        {"code": "000001.SZ", "list_date": "1991-01-01", "delist_date": "2024-01-01",
         "board": "深主板", "status": "delisted", "source": "pit"},
        {"code": "000002.SZ", "list_date": "1991-01-01", "delist_date": "2024-01-01",
         "board": "深主板", "status": "delisted", "source": "pit"},
        {"code": "000003.SZ", "list_date": "1991-01-01", "delist_date": "2024-01-01",
         "board": "深主板", "status": "delisted", "source": "pit"},
    ])
    store.upsert_share_capital(conn, [
        {"code": "000001.SZ", "end_date": "2020-01-01", "notice_date": "2020-01-01",
         "total_shares": 100.0, "float_shares": None, "source": "f10"},
        {"code": "000001.SZ", "end_date": "2020-06-02", "notice_date": "2020-06-01",
         "total_shares": 150.0, "float_shares": None, "source": "f10"},
        {"code": "000002.SZ", "end_date": "2020-01-01", "notice_date": "2020-01-01",
         "total_shares": 100.0, "float_shares": None, "source": "f10"},
        {"code": "000002.SZ", "end_date": "2020-06-02", "notice_date": "2020-06-01",
         "total_shares": 120.0, "float_shares": None, "source": "f10"},
        {"code": "000003.SZ", "end_date": "2020-01-01", "notice_date": "2020-01-01",
         "total_shares": 100.0, "float_shares": None, "source": "f10"},
        {"code": "000003.SZ", "end_date": "2020-06-02", "notice_date": "2020-06-01",
         "total_shares": 180.0, "float_shares": None, "source": "f10"},
    ])
    store.upsert_valuation(conn, [
        {"code": "000001.SZ", "trade_date": "2020-06-01", "close_price": 10.0, "total_shares": 100.0,
         "source": "x"},
        {"code": "000001.SZ", "trade_date": "2020-06-02", "close_price": 10.0, "total_shares": 150.0,
         "source": "x"},
        {"code": "000002.SZ", "trade_date": "2020-06-01", "close_price": 10.0, "total_shares": 100.0,
         "source": "x"},
        {"code": "000002.SZ", "trade_date": "2020-06-02", "close_price": 10.0, "total_shares": 120.0,
         "source": "x"},
        {"code": "000003.SZ", "trade_date": "2020-06-01", "close_price": 10.0, "total_shares": 100.0,
         "source": "x"},
        {"code": "000003.SZ", "trade_date": "2020-06-02", "close_price": 10.0, "total_shares": 180.0,
         "source": "x"},
    ])
    store.upsert_actions(conn, [
        {"code": "000001.SZ", "ex_date": "2020-06-02", "action_type": "bonus_share",
         "share_ratio": 0.5, "source": "cninfo",
         "verification_json": json.dumps({"ex_rights": {"bonus_ratio": 0.5}})},
        {"code": "000003.SZ", "ex_date": "2020-06-02", "action_type": "transfer_share",
         "share_ratio": None, "source": "cninfo",
         "verification_json": json.dumps({
             "non_applicable": "restructuring_transfer_not_to_existing_shareholders",
             "ex_rights": {"transfer_ratio": None}})},
    ])
    res = cvf.validate_share_asof(conn)
    assert res["rows_checked"] == 6 and res["matched"] == 6 and res["mismatched"] == 0
    assert res["share_changes"] == 3
    assert res["action_adjusted"] == 1
    assert res["restructuring_non_applicable"] == 1
    assert res["other_share_change"] == 1
    conn.close()
