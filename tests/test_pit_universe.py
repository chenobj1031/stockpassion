"""PIT 股票池测试：表结构、日期边界、ST 区间闭合、退市股保留与真实报文解析。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from stockpassion.pit import parsers, store

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pit"


def read_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8", errors="replace")


def read_json(name: str) -> dict:
    return json.loads(read_fixture(name))


@pytest.fixture()
def conn(tmp_path):
    connection = store.open_pit_db(tmp_path / "pit.db", create=True)
    yield connection
    connection.close()


# ---------- 表结构 ----------


def test_pit_schema_columns_and_constraints(conn):
    life_cols = [row[1] for row in conn.execute("PRAGMA table_info(stock_life)")]
    risk_cols = [row[1] for row in conn.execute("PRAGMA table_info(risk_status)")]
    assert life_cols == ["code", "list_date", "delist_date", "board", "status", "source"]
    assert risk_cols == ["code", "start_date", "end_date", "type", "source"]
    meta = dict(conn.execute("SELECT key, value FROM schema_meta").fetchall())
    assert meta["schema_version"] == str(store.PIT_SCHEMA_VERSION)

    store.upsert_stock_life(conn, [{
        "code": "600000", "list_date": "1999-11-10", "delist_date": None,
        "board": "沪主板", "status": "listed", "source": "test",
    }])
    store.upsert_risk_status(conn, [{
        "code": "600000", "start_date": "2024-01-02", "end_date": "2024-06-03",
        "type": "ST", "source": "test",
    }])
    with pytest.raises(sqlite3.IntegrityError):
        store.upsert_stock_life(conn, [{
            "code": "600000", "list_date": "1999-11-10", "delist_date": None,
            "board": "北交所", "status": "listed", "source": "test",
        }])
    with pytest.raises(sqlite3.IntegrityError):
        store.upsert_stock_life(conn, [{
            "code": "600000", "list_date": "2020-01-02", "delist_date": "2019-01-02",
            "board": "沪主板", "status": "delisted", "source": "test",
        }])
    with pytest.raises(sqlite3.IntegrityError):
        store.upsert_risk_status(conn, [{
            "code": "600000", "start_date": "2024-06-03", "end_date": "2024-01-02",
            "type": "ST", "source": "test",
        }])
    with pytest.raises(sqlite3.IntegrityError):
        store.upsert_risk_status(conn, [{
            "code": "600000", "start_date": "2024-01-02", "end_date": None,
            "type": "退市", "source": "test",
        }])


# ---------- 真实报文 fixture：上市日 ----------


def test_real_eastmoney_survey_and_datacenter_and_sina():
    assert parsers.parse_listing_date_from_eastmoney_survey(
        read_json("eastmoney_survey_600000.json")) == {
        "name": "浦发银行", "list_date": "1999-11-10"}
    assert parsers.parse_listing_date_from_eastmoney_survey(
        read_json("eastmoney_survey_600837.json")) == {
        "name": "海通证券", "list_date": "1994-02-24"}
    # 688287 东财公司概况缺 LISTING_DATE：不得猜，返回 None
    assert parsers.parse_listing_date_from_eastmoney_survey(
        read_json("eastmoney_survey_688287.json"))["list_date"] is None
    # 东财数据中心给出科创板上市日 2022-05-25
    assert parsers.parse_listing_date_from_eastmoney_datacenter(
        read_json("eastmoney_datacenter_688287.json")) == "2022-05-25"
    # 新浪公司资料为原挂牌日 2020-07-27（与科创板上市日不同，仅作兜底并披露差异）
    sina_html = (FIXTURES / "sina_corpinfo_688287.html").read_bytes().decode(
        "gb18030", errors="replace")
    assert parsers.parse_listing_date_from_sina(sina_html) == "2020-07-27"
    assert parsers.parse_listing_date_from_eastmoney_survey(
        read_json("eastmoney_survey_000005.json")) == {
        "name": "ST星源", "list_date": "1990-12-10"}
    assert parsers.parse_listing_date_from_eastmoney_survey(
        read_json("eastmoney_survey_600086.json")) == {
        "name": "退市金钰", "list_date": "1997-06-06"}


# ---------- 真实报文 fixture：退市日 ----------


def test_real_delist_announcement_texts():
    assert parsers.parse_delist_date(
        read_fixture("delist_600146_1213804029.txt")) == "2022-06-30"
    assert parsers.parse_delist_date(
        read_fixture("delist_600086_1209365262.txt")) == "2021-03-17"
    assert parsers.parse_delist_date(
        read_fixture("delist_300362_1210897780.txt")) == "2021-08-30"
    assert parsers.parse_delist_date(
        read_fixture("delist_688086_1217182444.txt")) == "2023-07-07"
    # 000038 巨潮只有终止上市决定公告，未单列摘牌日：解析不到就返回 None
    decision_text = read_fixture("delist_000038_1217029890.txt")
    assert parsers.parse_delist_date(decision_text) is None
    assert parsers.parse_last_trading_day(decision_text) == "2023-07-11"
    compact = "".join(decision_text.split())
    assert "退市整理期届满的次一交易日" in compact and "摘牌" in compact


def test_real_cninfo_search_payloads_are_used():
    payload = read_json("cninfo_search_600837_delist.json")
    titles = [item["announcementTitle"] for item in payload["announcements"]]
    assert any("终止上市的公告" in title for title in titles)
    risk = read_json("cninfo_search_600287_risk.json")
    classified = [
        (item["announcementTitle"], parsers.classify_risk_title(item["announcementTitle"]))
        for item in risk["announcements"]
    ]
    assert sum(1 for _, cls in classified if cls) == 2
    titles_cls = dict(classified)
    assert titles_cls["江苏舜天关于股票被实施其他风险警示暨股票停牌的公告"]["implement_type"] == "ST"
    assert titles_cls["江苏舜天关于撤销其他风险警示暨停牌的公告"]["revoke_types"] == ("ST",)


# ---------- 真实报文 fixture：ST 生效日与标题分类 ----------


def test_real_risk_effective_dates():
    assert parsers.parse_risk_effective_date(
        read_fixture("risk_600287_impl_1220540316.txt"),
        "江苏舜天关于股票被实施其他风险警示暨股票停牌的公告") == "2024-07-09"
    assert parsers.parse_risk_effective_date(
        read_fixture("risk_600287_revoke_1224164831.txt"),
        "江苏舜天关于撤销其他风险警示暨停牌的公告") == "2025-07-16"
    # 给出公告日期时，撤销公告正文里的历史实施日（2024-07-09）不得被误取
    assert parsers.parse_risk_effective_date(
        read_fixture("risk_600287_revoke_1224164831.txt"),
        "江苏舜天关于撤销其他风险警示暨停牌的公告",
        "2025-07-15") == "2025-07-16"
    assert parsers.parse_risk_effective_date(
        read_fixture("risk_002198_impl_1225265919.txt"),
        "关于公司股票将被实施其他风险警示暨停复牌的公告") == "2026-05-06"
    assert parsers.parse_risk_effective_date(
        read_fixture("risk_000005_impl_1209866899.txt"),
        "关于股票交易实施其他风险警示暨公司股票停牌的提示性公告") == "2021-05-06"
    assert parsers.parse_risk_effective_date(
        read_fixture("risk_600086_impl_1207951341.txt"),
        "关于公司股票被实施退市风险警示暨停牌的公告") == "2020-06-24"


def test_classify_risk_title_real_variants():
    assert parsers.classify_risk_title(
        "关于公司股票交易被实施退市风险警示并继续被实施其他风险警示暨股票停牌的公告"
    ) == {"revoke_types": (), "implement_type": "*ST"}
    assert parsers.classify_risk_title(
        "关于撤销退市风险警示并继续实施其他风险警示暨停牌的公告"
    ) == {"revoke_types": ("*ST",), "implement_type": "ST"}
    assert parsers.classify_risk_title(
        "关于撤销其他风险警示并继续被实施退市风险警示的公告"
    ) == {"revoke_types": ("ST",), "implement_type": "*ST"}
    assert parsers.classify_risk_title(
        "关于公司股票被叠加实施其他风险警示的公告"
    ) == {"revoke_types": (), "implement_type": "ST"}
    assert parsers.classify_risk_title(
        "关于撤销公司股票退市风险警示及实施其他风险警示的公告"
    ) == {"revoke_types": ("*ST",), "implement_type": "ST"}
    assert parsers.classify_risk_title(
        "关于公司股票撤销退市风险警示及被实施其他风险警示的公告"
    ) == {"revoke_types": ("*ST",), "implement_type": "ST"}
    assert parsers.classify_risk_title(
        "关于撤销公司股票因重整而被实施退市风险警示暨继续实施财务类退市风险警示及其他风险警示的公告"
    ) == {"revoke_types": ("*ST",), "implement_type": "*ST"}
    assert parsers.classify_risk_title(
        "关于公司股票被实施退市风险警示及其他风险警示的提示性公告"
    ) == {"revoke_types": (), "implement_type": "*ST"}
    # 提示、申请、进展、继续实施（非新实施）不得当成实施/撤销事件
    for title in (
        "关于股票存在被实施退市风险警示及暂停上市风险的提示性公告",
        "关于公司股票可能被实施退市风险警示的提示性公告",
        "关于申请撤销公司股票其他风险警示的公告",
        "关于公司股票被实施其他风险警示相关事项的进展公告",
        "关于公司股票继续实施其他风险警示的公告",
        "关于公司股票交易其他风险警示情形的进展公告",
    ):
        assert parsers.classify_risk_title(title) is None, title


# ---------- 区间闭合 ----------


def test_st_interval_closed_by_revocation_and_open_when_active():
    events = [
        {
            "date": parsers.parse_risk_effective_date(read_fixture("risk_600287_impl_1220540316.txt")),
            "announcement_id": "1220540316", "title": "impl",
            "source": "cninfo_risk_warning:1220540316",
            **parsers.classify_risk_title("江苏舜天关于股票被实施其他风险警示暨股票停牌的公告"),
        },
        {
            "date": parsers.parse_risk_effective_date(read_fixture("risk_600287_revoke_1224164831.txt")),
            "announcement_id": "1224164831", "title": "revoke",
            "source": "cninfo_risk_warning:1224164831",
            **parsers.classify_risk_title("江苏舜天关于撤销其他风险警示暨停牌的公告"),
        },
    ]
    intervals = parsers.build_risk_intervals(events)
    assert intervals == [{
        "start_date": "2024-07-09", "end_date": "2025-07-16",
        "type": "ST", "source": "cninfo_risk_warning:1220540316",
    }]

    open_events = [{
        "date": "2026-05-06", "announcement_id": "1225265919", "title": "impl",
        "source": "cninfo_risk_warning:1225265919",
        "revoke_types": (), "implement_type": "ST",
    }]
    open_intervals = parsers.build_risk_intervals(open_events)
    assert open_intervals[0]["start_date"] == "2026-05-06"
    assert open_intervals[0]["end_date"] is None


def test_st_interval_transition_and_multiple_cycles():
    events = [
        {"date": "2022-01-04", "announcement_id": "1", "source": "a1",
         "revoke_types": (), "implement_type": "ST"},
        {"date": "2023-05-05", "announcement_id": "2", "source": "a2",
         "revoke_types": ("ST",), "implement_type": None},
        {"date": "2024-04-30", "announcement_id": "3", "source": "a3",
         "revoke_types": (), "implement_type": "*ST"},
        {"date": "2025-06-03", "announcement_id": "4", "source": "a4",
         "revoke_types": ("*ST",), "implement_type": "ST"},
        {"date": "2026-07-01", "announcement_id": "5", "source": "a5",
         "revoke_types": ("ST",), "implement_type": None},
    ]
    intervals = parsers.build_risk_intervals(events)
    assert [(i["start_date"], i["end_date"], i["type"]) for i in intervals] == [
        ("2022-01-04", "2023-05-05", "ST"),
        ("2024-04-30", "2025-06-03", "*ST"),
        ("2025-06-03", "2026-07-01", "ST"),
    ]


def test_st_interval_closed_at_delist_date():
    events = [{
        "date": "2020-06-24", "announcement_id": "1207951341", "title": "impl",
        "source": "cninfo_risk_warning:1207951341",
        "revoke_types": (), "implement_type": "*ST",
    }]
    intervals = parsers.build_risk_intervals(events, delist_date="2021-03-17")
    assert intervals == [{
        "start_date": "2020-06-24", "end_date": "2021-03-17", "type": "*ST",
        "source": "cninfo_risk_warning:1207951341;delist_date",
    }]


def test_st_interval_rejects_end_before_start():
    events = [
        {"date": "2024-05-01", "announcement_id": "1", "source": "a1",
         "revoke_types": ("ST",), "implement_type": None},
    ]
    # 无起始记录时撤销事件被忽略，不生成倒挂区间
    assert parsers.build_risk_intervals(events) == []


# ---------- 日期边界与退市股保留 ----------


def test_stock_life_date_boundaries_and_delisted_retention(conn):
    store.upsert_stock_life(conn, [
        {"code": "600000", "list_date": "1999-11-10", "delist_date": None,
         "board": "沪主板", "status": "listed", "source": "list:eastmoney_f10_company_survey"},
        {"code": "000038", "list_date": "1994-08-08", "delist_date": "2023-07-12",
         "board": "深主板", "status": "delisted",
         "source": "list:eastmoney_f10_company_survey;delist:cninfo_termination_decision+calendar_next_trading_day"},
        {"code": "688086", "list_date": "2020-02-26", "delist_date": "2023-07-07",
         "board": "科创板", "status": "delisted",
         "source": "list:eastmoney_f10_company_survey;delist:cninfo_termination_announcement"},
    ])
    # 上市日当天起已上市，前一天不在
    assert not store.is_listed(conn, "600000", "1999-11-09")
    assert store.is_listed(conn, "600000", "1999-11-10")
    # 退市日（摘牌日）当天起不再上市，最后交易日前一天仍在
    assert store.is_listed(conn, "000038", "2023-07-11")
    assert not store.is_listed(conn, "000038", "2023-07-12")
    assert store.is_listed(conn, "688086", "2023-07-06")
    assert not store.is_listed(conn, "688086", "2023-07-07")
    # 退市股保留在 stock_life，不被当前池覆盖或删除
    delisted = store.query_stock_life(conn, status="delisted")
    assert [row["code"] for row in delisted] == ["000038", "688086"]
    assert {row["code"]: row["delist_date"] for row in delisted} == {
        "000038": "2023-07-12", "688086": "2023-07-07"}
    assert store.listed_codes_on(conn, "2023-07-11") == {"600000", "000038"}
    assert store.listed_codes_on(conn, "2023-07-12") == {"600000"}
    # 幂等：重复 upsert 不产生重复行
    store.upsert_stock_life(conn, [{
        "code": "000038", "list_date": "1994-08-08", "delist_date": "2023-07-12",
        "board": "深主板", "status": "delisted", "source": "again",
    }])
    assert len(store.query_stock_life(conn)) == 3
    assert store.query_stock_life(conn, code="000038")[0]["source"] == "again"


def test_risk_status_date_boundaries_in_db(conn):
    store.upsert_risk_status(conn, [
        {"code": "600287", "start_date": "2024-07-09", "end_date": "2025-07-16",
         "type": "ST", "source": "cninfo_risk_warning:1220540316"},
        {"code": "002198", "start_date": "2026-05-06", "end_date": None,
         "type": "ST", "source": "cninfo_risk_warning:1225265919"},
    ])
    assert not store.is_risk_warning(conn, "600287", "2024-07-08")
    assert store.is_risk_warning(conn, "600287", "2024-07-09")
    assert store.is_risk_warning(conn, "600287", "2025-07-15")
    assert not store.is_risk_warning(conn, "600287", "2025-07-16")
    assert store.is_risk_warning(conn, "002198", "2026-05-06")
    assert store.is_risk_warning(conn, "002198", "2026-12-20")
    assert store.risk_codes_on(conn, "2024-07-08") == set()
    assert store.risk_codes_on(conn, "2024-07-09") == {"600287"}
    assert store.risk_codes_on(conn, "2025-07-16") == set()
    assert store.risk_codes_on(conn, "2026-05-05") == set()
    assert store.risk_codes_on(conn, "2026-05-06") == {"002198"}


def test_validate_pit_reports_coverage_and_gaps(conn):
    store.upsert_stock_life(conn, [
        {"code": "600000", "list_date": "1999-11-10", "delist_date": None,
         "board": "沪主板", "status": "listed", "source": "x"},
        {"code": "000038", "list_date": "1994-08-08", "delist_date": "2023-07-12",
         "board": "深主板", "status": "delisted", "source": "x"},
        {"code": "688999", "list_date": None, "delist_date": None,
         "board": "科创板", "status": "listed", "source": "list:查不到"},
    ])
    store.upsert_risk_status(conn, [
        {"code": "600287", "start_date": "2024-07-09", "end_date": "2025-07-16",
         "type": "ST", "source": "x"},
        {"code": "002198", "start_date": "2026-05-06", "end_date": None,
         "type": "ST", "source": "x"},
    ])
    stats = store.validate_pit(conn)
    assert stats["stock_life_rows"] == 3
    assert stats["listed_rows"] == 2 and stats["delisted_rows"] == 1
    assert stats["list_date_covered"] == 2
    assert stats["list_date_missing"] == ["688999"]
    assert stats["delist_date_covered"] == 1
    assert stats["delist_date_missing"] == []
    assert stats["risk_status_rows"] == 2
    assert stats["risk_status_closed"] == 1
    assert stats["risk_status_open"] == 1
    assert stats["risk_status_codes"] == 2
