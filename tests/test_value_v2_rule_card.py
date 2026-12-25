"""v2 冻结规则卡（corrected）与开跑前数据前提的完整性测试。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import apply_v2_data_fixes as apply_fixes  # noqa: E402
import fetch_v2_delisted_events as delisted_events  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "announcements"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_frozen_rule_card_and_falsification_hashes_corrected():
    assert _sha256(ROOT / "rules" / "value_investing_v2.md") == (
        "22df12c929ee2aec06ae98ccf5d3dfc502ab75d6d2b147e12ed163d3112d77a0")
    assert _sha256(ROOT / "rules" / "value_investing_v2_falsification_onepager.md") == (
        "0f0c4219e2c2913086847a4eed4e019a63a627567015dc7e04b9169c81d5ef66")
    text = (ROOT / "rules" / "value_investing_v2.md").read_text(encoding="utf-8")
    assert "-12.29%" in text and "+62.28%" in text
    assert "2021-01-04→2026-12-18" in text
    assert "`rules/value_investing_v2_falsification_onepager.md`" in text
    onepager = (ROOT / "rules" / "value_investing_v2_falsification_onepager.md").read_text(
        encoding="utf-8")
    assert "当前缺" not in onepager
    assert "【未核实】" not in onepager


def test_official_index_data_files_shape_and_returns():
    # 2026-12-25 用中证官网 index-perf 追加 12-21~12-24 四行；冻结窗口 2021-01-04~2026-12-18
    # 的 1445 行与区间收益断言保持不变，并额外校验追加后的总行数与新增行收盘。
    tail = {
        "H00300": [6015.69, 5969.06, 5928.25, 5928.32],
        "H00922": [12080.23, 12158.47, 12221.27, 12152.73],
    }
    for code, expected_ret in (("H00300", -0.122883), ("H00922", 0.622842)):
        doc = json.loads((ROOT / "docs" / "v2_data" / f"{code}_2021_2026.json").read_text(encoding="utf-8"))
        rows = doc["rows"]
        frozen = [r for r in rows if r["trade_date"] <= "2026-12-18"]
        assert len(frozen) == 1445
        assert frozen[0]["trade_date"] == "2021-01-04"
        assert frozen[-1]["trade_date"] == "2026-12-18"
        assert doc["source"] == "csindex_official_perf"
        assert abs(frozen[-1]["close"] / frozen[0]["close"] - 1.0 - expected_ret) < 1e-6
        assert len(rows) == 1449
        assert [r["trade_date"] for r in rows[-4:]] == [
            "2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24"]
        assert [r["close"] for r in rows[-4:]] == tail[code]
        assert doc["window"] == ["2021-01-04", "2026-12-24"]
        assert doc["calendar_days"] == 1449


def test_industry_backfill_summary_matches_luhe_requirements():
    doc = json.loads((ROOT / "docs" / "v2_data" / "industry_backfill_v1.json").read_text(encoding="utf-8"))
    ind = doc["industry"]
    assert ind["total_stocks"] == 5438
    assert ind["industry_nonnull"] == 5438
    assert ind["industry_l1_distinct"] == 27
    assert ind["is_financial_total"] == 123
    assert ind["is_financial_listed"] == 114
    assert ind["is_financial_delisted"] == 9
    assert ind["is_pit"] is False
    assert "EM2016" in ind["source"]


def test_delisted_data_policies_counts_and_details():
    doc = json.loads((ROOT / "docs" / "v2_data" / "delisted_data_policies_v1.json").read_text(encoding="utf-8"))
    p = doc["policies"]
    counts = p["post_delist_reports"]["counts"]
    assert counts["notice_date_gt_delist"] == 816
    assert counts["notice_date_null"] == 2
    assert counts["total_truncated"] == 818
    assert len(p["post_delist_reports"]["rows"]) == 818
    null_rows = [r for r in p["post_delist_reports"]["rows"] if r["notice_date"] is None]
    assert {(r["code"], r["report_date"]) for r in null_rows} == {
        ("600485.SH", "2022-06-30"), ("600485.SH", "2023-06-30")}
    assert p["restructuring_transfer_share"]["count"] == 5
    assert {r["code"] for r in p["restructuring_transfer_share"]["rows"]} == {
        "600225.SH", "600306.SH", "601258.SH", "603555.SH", "603603.SH"}
    assert p["interim_missing_balance_sheet"]["count"] == 4
    assert p["interim_missing_balance_sheet"]["codes"] == [
        "600896.SH", "601059.SH", "688121.SH", "688555.SH"]
    interim_policy = p["interim_missing_balance_sheet"]["policy"]
    assert "最新一期" in interim_policy and "不永久拉黑" in interim_policy
    assert p["annual_reports_lt3"]["count"] == 7
    assert {r["code"] for r in p["annual_reports_lt3"]["rows"]} == {
        "000662.SZ", "600086.SH", "600247.SH", "600317.SH",
        "600677.SH", "600687.SH", "600978.SH"}


def test_delisted_events_summary_and_consistency():
    doc = json.loads((ROOT / "docs" / "v2_data" / "delisted_events_v1.json").read_text(encoding="utf-8"))
    cons = doc["delist_consolidation"]
    assert cons["total"] == 216
    assert cons["status_counts"] == {
        "entered": 120, "not_applicable_confirmed": 87, "no_announcement_found": 9}
    for row in cons["rows"]:
        if row["status"] != "entered":
            continue
        assert row["start_date"] and row["end_date"]
        assert row["announcement_date"] <= row["start_date"] <= row["end_date"]
        assert row["end_date"] <= row["delist_date"]
    st = doc["st_supplement"]
    assert st["total"] == 18
    assert st["status_counts"] == {"parsed_intervals": 3, "no_announcement_found": 15}
    parsed = {r["code"]: json.loads(r["intervals_json"]) for r in st["rows"]
              if r["status"] == "parsed_intervals"}
    assert set(parsed) == {"600145.SH", "600321.SH", "600705.SH"}
    # 600145.SH 在 2021 年仍处于 *ST，直至退市
    assert any(iv["type"] == "*ST" and iv["start_date"] <= "2021-01-04"
               and iv["end_date"] == "2022-04-28" for iv in parsed["600145.SH"])
    notes = {n["code"]: n for n in st["pre_2021_merged_notes"]}
    assert set(notes) == {"600145.SH", "600705.SH"}
    assert notes["600145.SH"]["actual_transition"]["date"] == "2011-10-28"
    assert notes["600705.SH"]["actual_transition"]["date"] == "2012-08-30"
    assert "pre-2021 合并记法" in notes["600145.SH"]["notation"]
    assert "pre-2021 合并记法" in notes["600705.SH"]["notation"]


def test_db_verification_report_matches_actual_counts():
    doc = json.loads((ROOT / "docs" / "v2_data" / "db_verification_v1.json").read_text(encoding="utf-8"))
    actual = doc["actual_db"]["counts"]
    assert actual["stocks_total"] == 5438
    assert actual["industry_nonnull"] == 5438
    assert actual["industry_l1_distinct"] == 27
    assert actual["is_financial_total"] == 123
    assert actual["is_financial_listed"] == 114
    assert actual["is_financial_delisted"] == 9
    assert actual["st_delisted_covered"] == 201
    assert actual["post_delist_notice_gt"] == 816
    assert actual["post_delist_notice_null"] == 2
    assert actual["post_delist_total"] == 818
    assert actual["restructuring_transfer_share"] == 5
    assert actual["interim_missing_bs"] == 4
    assert actual["annual_lt3"] == 7
    v2 = doc["actual_db"]["v2_inputs_counts"]
    assert v2["cons_entered"] == 120
    assert v2["cons_not_applicable_confirmed"] == 87
    assert v2["cons_no_announcement_found"] == 9
    assert v2["st_parsed_intervals"] == 3
    assert v2["st_no_announcement_found"] == 15
    release = doc["release_backup"]["counts"]
    assert release["industry_nonnull"] == 0
    assert release["is_financial_total"] == 0
    assert release["st_delisted_covered"] == 198
    assert doc["actual_db"]["sha256"] != doc["release_backup"]["sha256"]


def test_transfer_fee_and_cost_schedule():
    doc = json.loads((ROOT / "docs" / "v2_data" / "transfer_fee_schedule_v1.json").read_text(encoding="utf-8"))
    assert doc["backtest_window_rules"] == [
        {"start": "2021-01-01", "end": "2022-04-28", "rate_both_sides": 0.00002},
        {"start": "2022-04-29", "end": "2026-12-18", "rate_both_sides": 0.00001},
    ]
    costs = doc["other_costs_per_rule_card_R2_49"]
    assert costs["commission"] == {"rate_both_sides": 0.00025, "min_yuan": 5.0}
    assert costs["stamp_duty"][0]["rate_sell"] == 0.001
    assert costs["stamp_duty"][1]["rate_sell"] == 0.0005


def test_parse_consolidation_dates_with_real_announcement_samples():
    cases = [
        ("600145_2022_consolidation_1212644112.txt", "2022-03-23", "2022-03-30", "2022-04-21"),
        ("300362_2021_consolidation_1210501643.txt", "2021-07-16", "2021-07-19", "2021-08-27"),
        ("600146_2022_consolidation_1213501853.txt", "2022-05-26", "2022-06-02", "2022-06-23"),
        # 正文笔误写成 2025 年，按公告日 2026-05-23 锚定到 2026 年
        ("600421_2026_consolidation_1225327963.txt", "2026-05-23", "2026-06-01", "2026-06-22"),
    ]
    for name, ann_date, start, end in cases:
        text = (FIXTURES / name).read_text(encoding="utf-8")
        parsed = delisted_events.parse_consolidation_dates(text, ann_date)
        assert parsed == {"start_date": start, "end_date": end}, name


def test_parse_no_consolidation_evidence_with_real_sample():
    text = (FIXTURES / "600297_2024_no_consolidation_1220939004.txt").read_text(encoding="utf-8")
    evidence = delisted_events.parse_no_consolidation_evidence(text)
    assert evidence and "退市整理期" in evidence
    assert "不进入" in evidence or "不适用" in evidence


def test_parse_st_effective_fallback_with_real_samples():
    cases = [
        ("600145_2012_revoke_61491831.txt", "关于撤消股票交易其他风险警示的公告",
         "2012-08-28", "2012-08-29"),
        ("600145_2014_impl_63954393.txt", "关于公司股票实施退市风险警示的公告",
         "2014-04-30", "2014-05-05"),
        ("600705_2006_impl_16869136.txt", "关于股票交易实行退市风险警示特别处理的公告",
         "2006-04-10", "2006-04-11"),
        ("600705_2013_revoke_62108740.txt", "关于撤销公司股票其他风险警示的公告",
         "2013-02-05", "2013-02-06"),
    ]
    for name, title, ann_date, expected in cases:
        text = (FIXTURES / name).read_text(encoding="utf-8")
        assert delisted_events.parse_st_effective_fallback(text, title, ann_date) == expected, name


def test_apply_industry_and_risk_intervals_on_temp_db():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        "CREATE TABLE stocks (code TEXT PRIMARY KEY, status TEXT, industry TEXT, is_financial INTEGER DEFAULT 0);"
        "CREATE TABLE risk_status (code TEXT, start_date TEXT, end_date TEXT, type TEXT, source TEXT, "
        "PRIMARY KEY (code, start_date, type));"
    )
    conn.executemany(
        "INSERT INTO stocks (code, status) VALUES (?,?)",
        [("000001.SZ", "listed"), ("000002.SZ", "listed"), ("000003.SZ", "delisted")],
    )
    stats = apply_fixes.apply_industry(conn, [
        ("000001.SZ", "金融"), ("000002.SZ", "房地产"), ("000003.SZ", "机械设备"),
    ])
    assert stats == {"updated": 3, "filled": 3, "l1_distinct": 3, "financial_total": 1}
    rows = conn.execute(
        "SELECT code, industry, is_financial FROM stocks ORDER BY code").fetchall()
    assert rows == [
        ("000001.SZ", "金融", 1), ("000002.SZ", "房地产", 0), ("000003.SZ", "机械设备", 0)]
    n = apply_fixes.apply_risk_intervals(conn, [{
        "code": "000003.SZ", "start_date": "2021-01-04", "end_date": "2022-04-28",
        "type": "*ST", "source": "cninfo_risk_warning:test",
    }])
    assert n == 1
    assert conn.execute("SELECT COUNT(*) FROM risk_status").fetchone()[0] == 1
    conn.close()
