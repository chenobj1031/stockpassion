"""Stage N2：沪深300并集公司行为采集测试（真实公告 fixture + 已提交数据，不联网）。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from stockpassion import db
from stockpassion.actions_parse import (
    ActionParseError,
    parse_announcement_text,
    parse_rights_announcement_text,
)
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
    assert mod.is_implementation_title("中国光大银行股份有限公司2022年度光大优3股息发放实施公告") is False
    assert mod.is_implementation_title("中国光大银行股份有限公司2025年度光大优3股息发放实施公告") is False
    assert mod.is_implementation_title("2025年年度利润分配方案公告") is False
    assert mod.is_implementation_title("2025年年度权益分派实施后调整回购价格上限的公告") is False


def test_committed_actions_coverage_and_dedupe():
    payload = json.loads(ACTIONS_JSON.read_text(encoding="utf-8"))
    summary = payload["coverage"]
    assert summary == {"covered": 394, "no_event": 18, "uncollected": 3, "unverifiable": 0}
    assert sum(summary.values()) == 415
    assert sorted(payload["delisted"]) == ["600837.SH", "601059.SH", "601989.SH"]
    assert payload["event_counts"] == {
        "cash_dividend": 1979, "transfer_share": 94, "bonus_share": 1,
        "rights_issue": 1, "total": 2075}

    events = payload["events"]
    keys = [(e["code"], e["ex_date"], e["action_type"]) for e in events]
    assert len(keys) == len(set(keys)) == 2075  # 无重复
    for e in events:
        assert date(2023, 1, 3) <= date.fromisoformat(e["ex_date"]) <= date(2026, 12, 18)
        assert e["announcement_id"] and e["announcement_url"] and e["announcement_date"]
        if e["action_type"] == "cash_dividend":
            assert e["cash_dividend_per_share_ex_rights"] is not None
            assert e["cash_dividend_per_share_entitlement"] is not None
        elif e["action_type"] == "rights_issue":
            assert e["rights_price"] is not None and e["rights_ratio"] is not None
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
    assert unverifiable_codes == set()
    assert payload["unverifiable"] == []

    # 复核后 49 条同值已全部按 总额÷总股本 精确化；600989 差异化分红按公告口径单列
    review = payload["same_value_review"]
    assert review == {
        "same_value_total": 49, "same_value_exactified": 49,
        "same_value_kept_rounded": 0, "same_value_value_changed": 49,
        "new_covered_cash_events": 329, "new_covered_exactified": 41,
        "new_covered_transfer_exactified": 1,
    }
    repurchase = [
        e for e in events
        if e["action_type"] == "cash_dividend" and e.get("total_shares")
        and e.get("dividend_base_shares") and e["dividend_base_shares"] < e["total_shares"]
    ]
    differing = [e for e in repurchase if abs(e["cash_dividend_per_share_ex_rights"] - e["cash_dividend_per_share_entitlement"]) > 1e-12]
    equal = [e for e in repurchase if abs(e["cash_dividend_per_share_ex_rights"] - e["cash_dividend_per_share_entitlement"]) <= 1e-12]
    assert len(repurchase) == 572
    assert len(differing) == 569 and len(equal) == 3
    # 仅 600989 三份单一口径（虚拟分派四舍五入后=中小股东每股）出现同值
    assert {(e["code"], e["ex_date"]) for e in equal} == {
        ("600989.SH", "2023-05-30"), ("600989.SH", "2025-09-08"),
        ("600989.SH", "2026-09-01")}
    assert all(
        e.get("ex_rights_note") in (
            None, "exactified_total_div_total_shares",
            "exactified_total_transfer_div_total_shares")
        for e in events
    )
    # 49 条中的典型样本：600009.SH 2025-08-08 公告值 0.30 → 精确值 0.2999826
    by_key = {(e["code"], e["ex_date"], e["action_type"]): e for e in events}
    sample49 = by_key[("600009.SH", "2025-08-08", "cash_dividend")]
    assert sample49["cash_dividend_per_share_ex_rights"] == pytest.approx(0.2999826)
    assert sample49["ex_rights_note"] == "exactified_total_div_total_shares"
    # 新增配股事件（浙商银行）
    rights = by_key[("601916.SH", "2023-06-27", "rights_issue")]
    assert rights["rights_price"] == pytest.approx(2.02)
    assert rights["rights_ratio"] == pytest.approx(0.3)
    assert rights["record_date"] == "2023-06-14"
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
    excluded_map = {
        x["code"]: x for x in payload["backtest_domain"]["excluded_codes"]
    }
    coverage = [
        CoverageEntry(
            code=code, status=status, batch="csi300", checked_on=date(2026, 12, 19),
            backtest_eligible=code not in excluded_map,
            backtest_exclusion_code=excluded_map.get(code, {}).get("exclusion_code"),
            backtest_exclusion_reason=excluded_map.get(code, {}).get("reason"),
        )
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
    assert len(eligible) == 412  # 394 covered + 18 no_event
    assert sum(1 for s in status_map.values() if s == COVERAGE_UNCOLLECTED) == 3
    assert sum(1 for s in status_map.values() if s == COVERAGE_UNVERIFIABLE) == 0
    assert "600837.SH" not in eligible and "601059.SH" not in eligible
    assert "600989.SH" in eligible
    assert "600027.SH" in eligible and "601916.SH" in eligible
    # 600027/601916 覆盖状态仍 covered，但 qfq 与回测域按约定排除并披露
    assert {x["code"] for x in payload["qfq_excluded_codes"]} == {"600027.SH", "601916.SH"}
    assert all(
        x["exclusion_code"] == "excluded_suspension_no_prev_close"
        for x in payload["qfq_excluded_codes"])
    # 回测域：412 非退市 - 2 停牌排除 = 410；排除清单 5（3 退市 + 2 停牌）
    assert payload["backtest_domain"]["total"] == 415
    assert payload["backtest_domain"]["non_delisted"] == 412
    assert payload["backtest_domain"]["eligible"] == 410
    assert payload["backtest_domain"]["excluded"] == 5
    assert payload["backtest_domain"]["eligible_rate_pct"] == "99.51%"
    excluded = {x["code"]: x for x in payload["backtest_domain"]["excluded_codes"]}
    assert set(excluded) == {"600027.SH", "601916.SH", "600837.SH", "601059.SH", "601989.SH"}
    assert excluded["600027.SH"]["exclusion_code"] == "excluded_suspension_no_prev_close"
    assert excluded["601916.SH"]["exclusion_code"] == "excluded_suspension_no_prev_close"
    assert excluded["600837.SH"]["exclusion_code"] == "excluded_delisted_missing_history"
    # 库表 coverage 回测标记与回测域一致
    flags = {
        row["code"]: (row["backtest_eligible"], row["backtest_exclusion_code"])
        for row in conn.execute(
            "SELECT code, backtest_eligible, backtest_exclusion_code FROM corporate_action_coverage")
    }
    assert sum(1 for v in flags.values() if v[0] == 1) == 410
    assert flags["600027.SH"] == (0, "excluded_suspension_no_prev_close")
    assert flags["601916.SH"] == (0, "excluded_suspension_no_prev_close")
    assert flags["600989.SH"] == (1, None)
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


def test_review_61_split_and_remaining_unverifiable():
    payload = json.loads(ACTIONS_JSON.read_text(encoding="utf-8"))
    assert payload["coverage_before"] == {
        "covered": 393, "no_event": 18, "uncollected": 3, "unverifiable": 1}
    assert payload["coverage_after"] == {
        "covered": 394, "no_event": 18, "uncollected": 3, "unverifiable": 0}
    assert payload["newly_covered_codes"] == ["600989.SH"]
    assert payload["remaining_unverifiable_codes"] == []
    assert len(payload["unverifiable"]) == 0

    review = json.loads((ROOT / "pilot" / "csi300_actions_review_20261219.json").read_text(encoding="utf-8"))
    assert review["reviewed_stocks"] == 61
    assert review["newly_covered"] == 61
    assert review["remaining_unverifiable"] == 0
    assert review["remaining_unverifiable_codes"] == []
    assert review["baseline_failed_announcements"] == 93
    assert review["preferred_share_announcements_ignored"] == 4
    by_code = {s["code"]: s for s in review["stocks"]}
    assert by_code["600989.SH"]["status_after"] == "covered"
    assert len(by_code["600989.SH"]["errors_before"]) == 3
    assert len(by_code["600989.SH"]["final_events"]) == 6
    assert all(a["conclusion"] == "covered" for a in by_code["600989.SH"]["announcements"])
    assert by_code["601916.SH"]["status_after"] == "covered"
    assert any(r["conclusion"] == "covered_rights_issue" for r in by_code["601916.SH"]["rights_review"])
    assert by_code["601998.SH"]["status_after"] == "covered"
    assert by_code["601818.SH"]["status_after"] == "covered"
    assert all(
        a["conclusion"] == "ignored_preferred_share"
        for a in by_code["601818.SH"]["announcements"]
        if "优3" in a["title"]
    )
    # 60 只新增 covered 每只都有修正后事件与除权日/登记日
    for code, stock in by_code.items():
        if stock["status_after"] == "covered":
            assert stock["final_events"], code
            for ev in stock["final_events"]:
                assert ev["ex_date"] and ev["announcement_id"] and ev["announcement_url"], code


def test_exactification_helper_behavior():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "collect_csi300_actions", ROOT / "scripts" / "collect_csi300_actions.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    prev = {
        "events": [{
            "code": "600009.SH", "ex_date": "2025-08-08", "action_type": "cash_dividend",
            "cash_dividend_per_share_ex_rights": 0.30,
            "cash_dividend_per_share_entitlement": 0.30,
            "total_shares": 1000, "dividend_base_shares": 900,
            "total_cash_dividend": 270.0,
        }]
    }
    active = [dict(prev["events"][0])]
    stats = mod._apply_exactification(active, prev, {"600009.SH"})
    assert active[0]["cash_dividend_per_share_ex_rights"] == pytest.approx(0.27)
    assert active[0]["ex_rights_note"] == "exactified_total_div_total_shares"
    assert stats["same_value_total"] == 1 and stats["same_value_exactified"] == 1
    assert stats["same_value_value_changed"] == 1 and stats["same_value_kept_rounded"] == 0

    # 只有 2 位小数且无总额：保留公告值并标注 rounded_same_as_entitlement
    prev2 = {"events": [{
        "code": "600009.SH", "ex_date": "2025-08-08", "action_type": "cash_dividend",
        "cash_dividend_per_share_ex_rights": 0.30,
        "cash_dividend_per_share_entitlement": 0.30,
        "total_shares": 1000, "dividend_base_shares": 900,
        "total_cash_dividend": None,
    }]}
    active2 = [dict(prev2["events"][0])]
    stats2 = mod._apply_exactification(active2, prev2, {"600009.SH"})
    assert active2[0]["cash_dividend_per_share_ex_rights"] == 0.30
    assert active2[0]["ex_rights_note"] == "rounded_same_as_entitlement"
    assert stats2["same_value_kept_rounded"] == 1


def test_600027_source_check_and_exclusion():
    evidence_path = ROOT / "pilot" / "csi300_600027_source_check_20261219.json"
    ev = json.loads(evidence_path.read_text(encoding="utf-8"))
    assert ev["code"] == "600027.SH" and ev["target_date"] == "2024-07-24"
    assert ev["target_is_trading_day"] is True
    assert ev["has_target_by_source"] == {"ths": False, "tencent": False, "sina": False}
    assert all(v is False for v in ev["has_target_by_source"].values())
    assert len(ev["adjacent_available_check"]) == 2
    assert all(r["price_match"] is True for r in ev["adjacent_available_check"])
    assert all(r["volume_max_diff"] <= 10 for r in ev["adjacent_available_check"])
    assert ev["validation_passed"] is False
    assert ev["raw_inserted"] is False
    assert ev["qfq_rows_600027_before"] == 0 and ev["qfq_rows_600027_after"] == 0
    assert "停牌" in ev["conclusion"] and "剔除" in ev["conclusion"]
    payload = json.loads(ACTIONS_JSON.read_text(encoding="utf-8"))
    excluded = {x["code"]: x["reason"] for x in payload["qfq_excluded_codes"]}
    assert "600027.SH" in excluded and "2024-07-24" in excluded["600027.SH"]
    assert "601916.SH" in excluded and "停牌" in excluded["601916.SH"]


def test_real_announcement_fixtures_review_cases():
    p = parse_announcement_text(
        (FIXTURES / "600690_2025_annual_1225474603.txt").read_text(encoding="utf-8"),
        prefer_a_share=True)
    assert p["ex_date"] == "2026-08-21" and p["record_date"] == "2026-08-20"
    assert p["cash_dividend_per_share_entitlement"] == pytest.approx(0.89151, abs=1e-9)
    assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(0.8737335, abs=1e-7)
    assert p["total_shares"] == 6_253_028_411 and p["dividend_base_shares"] == 6_128_344_725
    assert p["repurchase_shares"] == 124_683_686
    assert p["total_cash_dividend"] == pytest.approx(5_463_480_605.78, abs=0.01)

    p = parse_announcement_text(
        (FIXTURES / "688065_2023_annual_1220663799.txt").read_text(encoding="utf-8"),
        prefer_a_share=True)
    assert p["ex_date"] == "2024-07-24" and p["record_date"] == "2024-07-23"
    assert p["cash_dividend_per_share_entitlement"] == pytest.approx(0.19001, abs=1e-9)
    assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(0.1893314, abs=1e-7)
    assert p["total_shares"] == 583_378_039 and p["dividend_base_shares"] == 581_294_540
    assert p["repurchase_shares"] == 2_083_499
    assert p["total_cash_dividend"] == pytest.approx(110_451_775.55, abs=0.01)

    p = parse_announcement_text(
        (FIXTURES / "601236_2025_annual_1225317028.txt").read_text(encoding="utf-8"),
        prefer_a_share=True)
    assert p["ex_date"] == "2026-05-28" and p["record_date"] == "2026-05-27"
    assert p["cash_dividend_per_share_entitlement"] == pytest.approx(0.16, abs=1e-9)
    assert p["total_shares"] == 4_716_787_742 and p["dividend_base_shares"] == 4_693_233_706
    assert p["repurchase_shares"] == 23_554_036
    assert p["total_cash_dividend"] == pytest.approx(750_917_392.96, abs=0.01)

    p = parse_announcement_text(
        (FIXTURES / "600196_2024_annual_1224282793.txt").read_text(encoding="utf-8"),
        prefer_a_share=True)
    assert p["ex_date"] == "2025-08-04" and p["record_date"] == "2025-08-01"
    assert p["cash_dividend_per_share_entitlement"] == pytest.approx(0.32, abs=1e-9)
    assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(0.3169931, abs=1e-7)
    assert p["total_shares"] == 2_118_488_825 and p["dividend_base_shares"] == 2_098_582_573
    assert p["repurchase_shares"] == 19_906_252
    assert p["total_cash_dividend"] == pytest.approx(671_546_423.36, abs=0.01)

    p = parse_announcement_text(
        (FIXTURES / "300751_2026_half_1225563180.txt").read_text(encoding="utf-8"),
        prefer_a_share=True)
    assert p["cash_dividend_per_share_entitlement"] == pytest.approx(0.5, abs=1e-9)
    assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(0.4990941, abs=1e-7)
    assert p["total_shares"] == 278_901_752 and p["dividend_base_shares"] == 278_396_492
    assert p["repurchase_shares"] == 505_260

    p = parse_announcement_text(
        (FIXTURES / "601818_2024_annual_1224202498.txt").read_text(encoding="utf-8"),
        prefer_a_share=True)
    assert p["cash_dividend_per_share_entitlement"] == pytest.approx(0.085, abs=1e-9)
    assert p["total_shares"] == 46_406_815_561
    assert p["total_cash_dividend"] == pytest.approx(3_944_579_322.69, abs=0.01)

    rights = parse_rights_announcement_text(
        (FIXTURES / "601916_rights_2023_1217034932.txt").read_text(encoding="utf-8"))
    assert rights == {
        "ex_date": "2023-06-27", "record_date": "2023-06-14",
        "rights_price": 2.02, "rights_ratio": 0.3,
    }

    # 600989 差异化分红：ex-rights 用公告虚拟分派，entitlement 用中小股东每股
    expected_600989 = {
        "600989_2022_annual_1216886494.txt": ("2023-05-30", "2023-05-29", 0.14, 0.14, 1216886494),
        "600989_2023_annual_1220664181.txt": ("2024-07-24", "2024-07-23", 0.28, 0.3158, 1220664181),
        "600989_2024_annual_1223476469.txt": ("2025-05-13", "2025-05-12", 0.41, 0.4598, 1223476469),
        "600989_2025_half_1224631685.txt": ("2025-09-08", "2025-09-05", 0.28, 0.28, 1224631685),
        "600989_2025_annual_1225136155.txt": ("2026-04-28", "2026-04-27", 0.42, 0.4921, 1225136155),
        "600989_2026_half_1225506148.txt": ("2026-09-01", "2026-08-31", 0.42, 0.42, 1225506148),
    }
    for filename, (ex_date, record_date, exr, ent, aid) in expected_600989.items():
        p = parse_announcement_text(
            (FIXTURES / filename).read_text(encoding="utf-8"), prefer_a_share=True)
        assert p["ex_date"] == ex_date
        assert p["record_date"] == record_date
        assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(exr, abs=1e-9)
        assert p["cash_dividend_per_share_entitlement"] == pytest.approx(ent, abs=1e-9)
        assert p["sources"]["cash_ex_rights"] == "announcement_virtual_distribution"


def test_600989_six_events_in_committed_data():
    payload = json.loads(ACTIONS_JSON.read_text(encoding="utf-8"))
    events = sorted(
        [e for e in payload["events"] if e["code"] == "600989.SH"],
        key=lambda e: e["ex_date"])
    expected = [
        ("2023-05-30", "2023-05-29", 0.14, 0.14, "1216886494"),
        ("2024-07-24", "2024-07-23", 0.28, 0.3158, "1220664181"),
        ("2025-05-13", "2025-05-12", 0.41, 0.4598, "1223476469"),
        ("2025-09-08", "2025-09-05", 0.28, 0.28, "1224631685"),
        ("2026-04-28", "2026-04-27", 0.42, 0.4921, "1225136155"),
        ("2026-09-01", "2026-08-31", 0.42, 0.42, "1225506148"),
    ]
    assert len(events) == 6
    for ev, (ex_date, rec, exr, ent, aid) in zip(events, expected):
        assert ev["action_type"] == "cash_dividend"
        assert ev["ex_date"] == ex_date and ev["record_date"] == rec
        assert ev["announcement_id"] == aid
        assert ev["announcement_url"].endswith(f"/{aid}.PDF")
        assert ev["cash_dividend_per_share_ex_rights"] == pytest.approx(exr, abs=1e-9)
        assert ev["cash_dividend_per_share_entitlement"] == pytest.approx(ent, abs=1e-9)
        assert ev["verification"]["sources"]["cash_ex_rights"] == "announcement_virtual_distribution"
    # 两份两分类公告：entitlement 必须是中小股东每股，不是加权平均
    by_date = {e["ex_date"]: e for e in events}
    assert by_date["2024-07-24"]["cash_dividend_per_share_entitlement"] == pytest.approx(0.3158)
    assert by_date["2025-05-13"]["cash_dividend_per_share_entitlement"] == pytest.approx(0.4598)
    assert by_date["2026-04-28"]["cash_dividend_per_share_entitlement"] == pytest.approx(0.4921)
    # 加权平均（总额/股本）分别为 0.28/0.41/0.42，不得作为现金入账
    for d, weighted in (("2024-07-24", 0.28), ("2025-05-13", 0.41), ("2026-04-28", 0.42)):
        assert by_date[d]["cash_dividend_per_share_entitlement"] != pytest.approx(weighted)


def test_backtest_domain_helper_and_file():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "collect_csi300_actions", ROOT / "scripts" / "collect_csi300_actions.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    codes = sorted(
        r["code"] for r in json.loads(
            (ROOT / "pilot" / "csi300_stock_life_20261218.json").read_text(encoding="utf-8")
        )["stocks"]
    )
    assert len(codes) == 415
    rows, summary = mod._build_backtest_domain(codes, {"600837.SH", "601059.SH", "601989.SH"})
    assert summary["total"] == 415 and summary["non_delisted"] == 412
    assert summary["eligible"] == 410 and summary["excluded"] == 5
    assert summary["eligible_rate_pct"] == "99.51%"
    excluded = {r["code"]: r for r in rows if not r["backtest_eligible"]}
    assert set(excluded) == {"600027.SH", "601916.SH", "600837.SH", "601059.SH", "601989.SH"}
    assert excluded["600027.SH"]["exclusion_code"] == "excluded_suspension_no_prev_close"
    assert excluded["601916.SH"]["exclusion_code"] == "excluded_suspension_no_prev_close"
    assert all(excluded[c]["exclusion_code"] == "excluded_delisted_missing_history"
               for c in ("600837.SH", "601059.SH", "601989.SH"))
    domain_file = json.loads(
        (ROOT / "pilot" / "csi300_backtest_domain_20261219.json").read_text(encoding="utf-8"))
    assert domain_file["summary"]["eligible"] == 410
    assert domain_file["summary"]["excluded"] == 5
    assert len(domain_file["rows"]) == 415
