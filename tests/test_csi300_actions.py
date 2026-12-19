"""Stage N2：沪深300并集公司行为采集测试（真实公告 fixture + 已提交数据，不联网）。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from stockpassion import db
from stockpassion.actions_parse import ActionParseError, parse_announcement_text
from stockpassion.adjust import actions_from_records, compute_qfq
from stockpassion.calendar import TradingCalendar
from stockpassion.models import (
    COVERAGE_COVERED,
    COVERAGE_NO_EVENT,
    COVERAGE_UNCOLLECTED,
    COVERAGE_UNVERIFIABLE,
    CoverageEntry,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "announcements"
CALENDAR = ROOT / "tests" / "fixtures" / "calendar_ths_1A0001_2023_2026.json"
ACTIONS_JSON = ROOT / "pilot" / "csi300_actions_20261218.json"
SEARCH_JSON = ROOT / "pilot" / "csi300_action_search_log_20261218.json"
SAMPLE_JSON = ROOT / "pilot" / "csi300_actions_sample_20261218.json"
PILOT_ACTIONS = ROOT / "pilot" / "actions_pilot50_20261219_v2.json"


def parse_fixture(name: str) -> dict:
    return parse_announcement_text((FIXTURES / name).read_text(encoding="utf-8"))


def test_real_announcement_fixtures_dual_fields_and_record_date():
    p = parse_fixture("600941_2022_annual_1216958267.txt")
    assert p["ex_date"] == "2023-06-07" and p["record_date"] == "2023-06-06"
    assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(1.9796, abs=1e-9)
    assert p["cash_dividend_per_share_entitlement"] == pytest.approx(1.9796, abs=1e-9)

    p = parse_fixture("601059_2022_annual_1217510865.txt")
    assert p["ex_date"] == "2023-08-18" and p["record_date"] == "2023-08-17"
    assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(0.044, abs=1e-9)
    assert p["cash_dividend_per_share_entitlement"] == pytest.approx(0.044, abs=1e-9)
    assert p["total_shares"] == 3_243_000_000

    # A+H + 回购：ex-rights（摊薄）与 entitlement 必须不同
    p = parse_fixture("601318_2022_annual_1217002481.txt")
    assert p["ex_date"] == "2023-06-14" and p["record_date"] == "2023-06-13"
    assert p["cash_dividend_per_share_entitlement"] == pytest.approx(1.50, abs=1e-9)
    assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(1.4761, abs=1e-9)
    assert p["total_shares"] == 10_832_664_498
    assert p["dividend_base_shares"] == 10_660_065_083
    assert p["total_cash_dividend"] == pytest.approx(15_990_097_624.50, abs=1e-2)

    # 每10股派发现金分红 + 回购：entitlement=5.028，ex-rights=5.0147305
    p = parse_fixture("300750_2023_annual_1219767154.txt")
    assert p["ex_date"] == "2024-04-30" and p["record_date"] == "2024-04-29"
    assert p["cash_dividend_per_share_entitlement"] == pytest.approx(5.028, abs=1e-9)
    assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(5.0147305, abs=1e-6)
    assert p["total_shares"] == 4_399_041_236
    assert p["dividend_base_shares"] == 4_387_431_606
    assert p["total_cash_dividend"] == pytest.approx(22_060_006_114.97, abs=1e-2)

    # 每10股派送现金股利 + 差异化
    p = parse_fixture("002555_2022_annual_1216920282.txt")
    assert p["ex_date"] == "2023-06-02" and p["record_date"] == "2023-06-01"
    assert p["cash_dividend_per_share_entitlement"] == pytest.approx(0.45, abs=1e-9)
    assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(0.448993, abs=1e-9)

    # A+H 银行：A股每股派发现金股息
    p = parse_fixture("601398_2022_annual_1217264076.txt")
    assert p["ex_date"] == "2023-07-17" and p["record_date"] == "2023-07-14"
    assert p["cash_dividend_per_share_entitlement"] == pytest.approx(0.3035, abs=1e-9)
    assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(0.3035, abs=1e-9)
    assert p["total_shares"] == 356_406_257_089


def test_preferred_share_announcements_excluded_by_title_filter():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "collect_csi300_actions", ROOT / "scripts" / "collect_csi300_actions.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.is_implementation_title("2025年年度权益分派实施公告") is True
    assert mod.is_implementation_title("关于2025年度权益分派实施的公告") is True
    assert mod.is_implementation_title("2025年度利润分配方案实施公告") is True
    assert mod.is_implementation_title("2023年A股末期股息分派实施公告") is True
    assert mod.is_implementation_title("2025年年度末期现金红利实施公告") is True
    assert mod.is_implementation_title("平安银行优先股股息发放实施公告") is False
    assert mod.is_implementation_title("2025年年度利润分配方案公告") is False
    assert mod.is_implementation_title("2025年年度权益分派实施后调整回购价格上限的公告") is False


def test_committed_actions_coverage_and_dedupe():
    payload = json.loads(ACTIONS_JSON.read_text(encoding="utf-8"))
    summary = payload["coverage"]
    assert summary == {"covered": 333, "no_event": 18, "uncollected": 3, "unverifiable": 61}
    assert sum(summary.values()) == 415
    assert sorted(payload["delisted"]) == ["600837.SH", "601059.SH", "601989.SH"]
    assert payload["event_counts"] == {
        "cash_dividend": 1650, "transfer_share": 79, "bonus_share": 1, "total": 1730}

    events = payload["events"]
    keys = [(e["code"], e["ex_date"], e["action_type"]) for e in events]
    assert len(keys) == len(set(keys)) == 1730  # 无重复
    for e in events:
        assert date(2023, 1, 3) <= date.fromisoformat(e["ex_date"]) <= date(2026, 12, 18)
        assert e["announcement_id"] and e["announcement_url"] and e["announcement_date"]
        if e["action_type"] == "cash_dividend":
            assert e["cash_dividend_per_share_ex_rights"] is not None
            assert e["cash_dividend_per_share_entitlement"] is not None
        else:
            assert e["share_ratio_ex_rights"] is not None
            assert e["share_ratio_entitlement"] is not None
    missing_record = [e for e in events if not e.get("record_date")]
    assert len(missing_record) == 3
    assert {e["code"] for e in missing_record} <= {"600426.SH", "600795.SH"}

    # 退市股事件只作完整性核对，不进 active events
    completeness = payload["delisted_completeness_events"]
    assert completeness and all(e["code"] in payload["delisted"] for e in completeness)
    assert not (set(e["code"] for e in events) & set(payload["delisted"]))
    unverifiable_codes = {x["code"] for x in payload["unverifiable"]}
    assert len(unverifiable_codes) == 61
    assert not (set(e["code"] for e in events) & unverifiable_codes)

    # 有回购/差异化样本：ex-rights 与 entitlement 必须不同（公告四舍五入同值的除外并计数披露）
    repurchase = [
        e for e in events
        if e["action_type"] == "cash_dividend" and e.get("total_shares")
        and e.get("dividend_base_shares") and e["dividend_base_shares"] < e["total_shares"]
    ]
    differing = [e for e in repurchase if abs(e["cash_dividend_per_share_ex_rights"] - e["cash_dividend_per_share_entitlement"]) > 1e-12]
    equal = [e for e in repurchase if abs(e["cash_dividend_per_share_ex_rights"] - e["cash_dividend_per_share_entitlement"]) <= 1e-12]
    assert len(repurchase) == 433
    assert len(differing) == 384 and len(equal) == 49
    # 典型有回购/A+H 样本必须不同
    by_key = {(e["code"], e["ex_date"], e["action_type"]): e for e in events}
    assert by_key[("000002.SZ", "2023-08-25", "cash_dividend")]["cash_dividend_per_share_ex_rights"] != \
        by_key[("000002.SZ", "2023-08-25", "cash_dividend")]["cash_dividend_per_share_entitlement"]
    assert by_key[("002555.SZ", "2023-06-02", "cash_dividend")]["cash_dividend_per_share_ex_rights"] == pytest.approx(0.448993)


def test_search_log_reproducible_no_event_records():
    payload = json.loads(SEARCH_JSON.read_text(encoding="utf-8"))
    rows = payload["rows"]
    assert len(rows) == 415
    assert payload["keywords"] == ["实施公告", "权益分派", "配股"]
    assert payload["date_range"] == "2023-01-03~2026-12-18"
    for row in rows:
        assert row["keywords"] and row["date_from"] == "2023-01-03" and row["date_to"] == "2026-12-18"
        assert set(row["keyword_hits"]) == set(payload["keywords"])
    no_event = [r for r in rows if r["status"] == "no_event"]
    assert len(no_event) == 18
    for row in no_event:
        assert row["implementation_hits"] == 0 and row["rights_hits"] == 0
        assert row["raw_hits"] >= 0
    # 未检索到公告也要有 0 计数记录
    assert all("keywords" in r for r in rows)


def test_sample_25_includes_required_and_matches_actions():
    sample_payload = json.loads(SAMPLE_JSON.read_text(encoding="utf-8"))
    samples = sample_payload["samples"]
    assert 20 <= len(samples) <= 30
    assert sample_payload["sample_size"] == len(samples) == 25
    required = {"003011.SZ", "002225.SZ", "002560.SZ", "688213.SH", "600941.SH", "601059.SH"}
    assert required <= {s["code"] for s in samples}
    assert len({s["code"] for s in samples}) >= 20
    assert all(s["record_date"] for s in samples)
    actions = json.loads(ACTIONS_JSON.read_text(encoding="utf-8"))
    active = {(e["code"], e["ex_date"], e["action_type"]): e for e in actions["events"]}
    completeness = {(e["code"], e["ex_date"], e["action_type"]): e for e in actions["delisted_completeness_events"]}
    pilot = json.loads(PILOT_ACTIONS.read_text(encoding="utf-8"))
    pilot_by = {}
    for stock in pilot["stocks"]:
        for ev in stock["events"]:
            pilot_by[(ev["code"], ev["ex_date"], ev["action_type"])] = ev
    for s in samples:
        key = (s["code"], s["ex_date"], s["action_type"])
        if s["source"] == "csi300":
            assert key in active
        elif s["source"] == "csi300_completeness_only":
            assert key in completeness
        else:
            assert key in pilot_by
        # 算术一致性（现金：总额≈参与分配股本×entitlement；送转：总数≈股本×entitlement）
        if s["action_type"] == "cash_dividend" and s["total_cash_dividend"] and s["dividend_base_shares"]:
            expected = s["dividend_base_shares"] * s["cash_dividend_per_share_entitlement"]
            # 公告可能以“亿元”两位小数披露（如 600919 约 86.25 亿元），允许 0.01% 舍入
            assert abs(s["total_cash_dividend"] - expected) <= max(1.0, abs(expected) * 1e-4)
        if s["action_type"] == "transfer_share" and s["total_transfer_shares"] and s["dividend_base_shares"]:
            expected = s["dividend_base_shares"] * s["share_ratio_entitlement"]
            assert abs(s["total_transfer_shares"] - expected) <= 2
    # 必须样本的具体口径
    by_key = {(s["code"], s["ex_date"], s["action_type"]): s for s in samples}
    assert by_key[("003011.SZ", "2024-05-31", "cash_dividend")]["cash_dividend_per_share_entitlement"] == pytest.approx(0.60)
    assert by_key[("002225.SZ", "2024-06-20", "cash_dividend")]["cash_dividend_per_share_entitlement"] == pytest.approx(0.07)
    assert by_key[("002560.SZ", "2026-05-13", "cash_dividend")]["cash_dividend_per_share_entitlement"] == pytest.approx(0.10)
    assert by_key[("002560.SZ", "2026-05-13", "transfer_share")]["share_ratio_entitlement"] == pytest.approx(0.40)
    assert by_key[("688213.SH", "2026-05-21", "cash_dividend")]["cash_dividend_per_share_entitlement"] == pytest.approx(0.88)
    assert by_key[("600941.SH", "2023-06-07", "cash_dividend")]["cash_dividend_per_share_entitlement"] == pytest.approx(1.9796)
    assert by_key[("601059.SH", "2023-08-18", "cash_dividend")]["cash_dividend_per_share_entitlement"] == pytest.approx(0.044)


def test_db_write_idempotent_and_coverage_gate():
    payload = json.loads(ACTIONS_JSON.read_text(encoding="utf-8"))
    search = json.loads(SEARCH_JSON.read_text(encoding="utf-8"))
    conn = db.connect(":memory:")
    db.init_db(conn)
    actions = actions_from_records(payload["events"])
    # 用真实 JSON 覆盖状态（去重）
    status_map = {}
    for x in payload["events"]:
        status_map[x["code"]] = COVERAGE_COVERED
    for row in search["rows"]:
        status_map[row["code"]] = row["status"]
    coverage = [
        CoverageEntry(code=code, status=status, batch="csi300", checked_on=date(2026, 12, 19))
        for code, status in sorted(status_map.items())
    ]
    db.upsert_corporate_actions(conn, actions)
    digest1 = db.corporate_actions_digest(conn)
    db.upsert_coverage(conn, coverage)
    db.upsert_action_search_log(conn, search["rows"])
    cov_digest1 = db.coverage_digest(conn)
    log_digest1 = db.action_search_log_digest(conn)
    # 第二次写入幂等
    db.upsert_corporate_actions(conn, actions)
    db.upsert_coverage(conn, coverage)
    db.upsert_action_search_log(conn, search["rows"])
    assert db.corporate_actions_digest(conn) == digest1
    assert db.coverage_digest(conn) == cov_digest1
    assert db.action_search_log_digest(conn) == log_digest1
    assert db.count_corporate_actions(conn) == len(actions)
    assert len(db.query_action_search_log(conn)) == 415
    # 门禁：只有 covered/no_event 可 qfq；uncollected/unverifiable 不可
    eligible = {c for c, s in status_map.items() if s in (COVERAGE_COVERED, COVERAGE_NO_EVENT)}
    assert len(eligible) == 351  # 333 covered + 18 no_event
    assert sum(1 for s in status_map.values() if s == COVERAGE_UNCOLLECTED) == 3
    assert sum(1 for s in status_map.values() if s == COVERAGE_UNVERIFIABLE) == 61
    assert "600837.SH" not in eligible and "601059.SH" not in eligible
    assert "600027.SH" in eligible
    conn.close()


def test_003011_qfq_2024_01_02_no_lookahead():
    import json as _json
    from stockpassion.sources import ths
    fixtures = ROOT / "tests" / "fixtures"
    texts = {y: (fixtures / f"ths_hs_003011_00_{y}.js").read_text(encoding="utf-8") for y in (2023, 2024, 2025, 2026)}
    raw = []
    for y in sorted(texts):
        raw.extend(ths.parse_payload(texts[y], code="003011.SZ", adjust="raw"))
    raw.sort(key=lambda b: b.trade_date)
    actions = actions_from_records(_json.loads((fixtures / "corporate_actions_003011_2023_2026.json").read_text(encoding="utf-8"))["events"])
    cal = TradingCalendar.from_json(CALENDAR)
    latest = {b.trade_date: b for b in compute_qfq(raw, actions, basis_date=date(2026, 12, 18), calendar=cal)}
    pit = {b.trade_date: b for b in compute_qfq(raw, actions, basis_date=date(2024, 1, 2), calendar=cal)}
    assert latest[date(2024, 1, 2)].close == 19.67
    assert pit[date(2024, 1, 2)].close == 21.50  # 当天基准，不偷看 2024-05-31 分红
