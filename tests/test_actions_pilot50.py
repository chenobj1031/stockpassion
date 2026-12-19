"""50 只试点公司行为双口径核验结果测试（读取已提交的真实公告核验 JSON）。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from stockpassion.models import CorporateAction

ROOT = Path(__file__).resolve().parents[1]
PILOT_ACTIONS = ROOT / "pilot" / "actions_pilot50_20261219_v2.json"
PILOT_DIFF = ROOT / "pilot" / "actions_pilot50_diff_20261219.json"
FIXTURE_003011 = ROOT / "tests" / "fixtures" / "corporate_actions_003011_2023_2026.json"


@pytest.fixture(scope="module")
def payload() -> dict:
    return json.loads(PILOT_ACTIONS.read_text(encoding="utf-8"))


def test_summary_and_statuses(payload):
    summary = payload["summary"]
    assert summary["stocks"] == 50
    assert summary["covered"] == 41
    assert summary["no_event"] == 9
    assert summary["unverifiable"] == 0
    assert summary["events"] == 155
    assert summary["old_events"] == 155
    assert len(payload["stocks"]) == 50
    assert len({item["code"] for item in payload["stocks"]}) == 50

    for stock in payload["stocks"]:
        assert stock["status"] in {"covered", "no_event"}
        if stock["status"] == "covered":
            assert stock["events"]
        else:
            assert stock["events"] == []
        assert stock["errors"] == []


def test_all_events_validate(payload):
    total = 0
    for stock in payload["stocks"]:
        for event in stock["events"]:
            action = CorporateAction(
                code=event["code"],
                ex_date=date.fromisoformat(event["ex_date"]),
                action_type=event["action_type"],
                cash_dividend_per_share_ex_rights=event["cash_dividend_per_share_ex_rights"],
                cash_dividend_per_share_entitlement=event["cash_dividend_per_share_entitlement"],
                share_ratio_ex_rights=event["share_ratio_ex_rights"],
                share_ratio_entitlement=event["share_ratio_entitlement"],
                rights_price=event["rights_price"],
                rights_ratio=event["rights_ratio"],
                announcement_date=(
                    date.fromisoformat(event["announcement_date"])
                    if event["announcement_date"] else None),
                announcement_id=event["announcement_id"],
                announcement_source=event["announcement_source"],
                announcement_url=event["announcement_url"],
                total_shares=event["total_shares"],
                repurchase_shares=event["repurchase_shares"],
                dividend_base_shares=event["dividend_base_shares"],
                total_cash_dividend=event["total_cash_dividend"],
                total_transfer_shares=event["total_transfer_shares"],
                note=event["note"],
            )
            action.validate()
            total += 1
    assert total == 155


def test_003011_matches_verified_fixture(payload):
    fixture = json.loads(FIXTURE_003011.read_text(encoding="utf-8"))
    expected = {
        (event["ex_date"], event["action_type"]): event for event in fixture["events"]
    }
    stock = [item for item in payload["stocks"] if item["code"] == "003011.SZ"][0]
    assert stock["status"] == "covered"
    actual = {(event["ex_date"], event["action_type"]): event for event in stock["events"]}
    assert set(actual) == set(expected)
    for key, exp in expected.items():
        got = actual[key]
        for field in (
            "cash_dividend_per_share_ex_rights",
            "cash_dividend_per_share_entitlement",
            "share_ratio_ex_rights", "share_ratio_entitlement",
            "total_shares", "repurchase_shares",
            "dividend_base_shares", "total_cash_dividend", "announcement_id",
        ):
            a, b = got[field], exp[field]
            if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                assert a == pytest.approx(b, abs=1e-9)
            else:
                assert a == b


def test_key_entitlement_fixes(payload):
    by_key = {}
    for stock in payload["stocks"]:
        for event in stock["events"]:
            by_key[(event["code"], event["ex_date"], event["action_type"])] = event

    e = by_key[("002225.SZ", "2024-06-20", "cash_dividend")]
    assert e["cash_dividend_per_share_entitlement"] == pytest.approx(0.07, abs=1e-9)
    assert e["cash_dividend_per_share_ex_rights"] == pytest.approx(0.0688559, abs=1e-9)

    e = by_key[("002560.SZ", "2026-05-13", "cash_dividend")]
    assert e["cash_dividend_per_share_entitlement"] == pytest.approx(0.10, abs=1e-9)
    assert e["cash_dividend_per_share_ex_rights"] == pytest.approx(0.0996374, abs=1e-9)
    t = by_key[("002560.SZ", "2026-05-13", "transfer_share")]
    assert t["share_ratio_entitlement"] == pytest.approx(0.40, abs=1e-9)
    assert t["share_ratio_ex_rights"] == pytest.approx(0.3985499, abs=1e-9)

    e = by_key[("688213.SH", "2026-05-21", "cash_dividend")]
    assert e["total_cash_dividend"] == pytest.approx(353_557_514.64, abs=1e-6)
    assert e["cash_dividend_per_share_entitlement"] == pytest.approx(0.88, abs=1e-9)
    assert e["cash_dividend_per_share_ex_rights"] == pytest.approx(0.879, abs=1e-9)

    e = by_key[("003011.SZ", "2024-05-31", "cash_dividend")]
    assert e["cash_dividend_per_share_entitlement"] == pytest.approx(0.60, abs=1e-9)
    assert e["cash_dividend_per_share_ex_rights"] == pytest.approx(0.5941625, abs=1e-9)


def test_diff_report_lists_all_changed_events():
    diff = json.loads(PILOT_DIFF.read_text(encoding="utf-8"))
    summary = diff["summary"]
    assert summary["events"] == 155
    assert summary["ex_rights_changed_events"] == 33
    assert summary["entitlement_differs_from_old_events"] == 37
    assert len(diff["differences"]) == 155
    changed = [
        item for item in diff["differences"]
        if item["ex_rights_changed"] or item["entitlement_differs_from_old"]
    ]
    assert len(changed) == 55
    keys = {(item["code"], item["ex_date"], item["action_type"]) for item in changed}
    assert ("002225.SZ", "2024-06-20", "cash_dividend") in keys
    assert ("002560.SZ", "2026-05-13", "transfer_share") in keys
    assert ("688213.SH", "2026-05-21", "cash_dividend") in keys
    assert ("688273.SH", "2024-06-25", "cash_dividend") in keys


def test_china_mobile_profit_distribution_wording_covered(payload):
    """中国移动用“利润分派A股实施公告”表述，不能被误判为 no_event。"""
    stock = [item for item in payload["stocks"] if item["code"] == "600941.SH"][0]
    assert stock["status"] == "covered"
    assert len(stock["events"]) == 8
    first = stock["events"][0]
    assert first["cash_dividend_per_share_ex_rights"] == pytest.approx(1.9796, abs=1e-9)
    assert first["cash_dividend_per_share_entitlement"] == pytest.approx(1.9796, abs=1e-9)
    assert first["dividend_base_shares"] == 902_767_867
    assert first["total_shares"] is None  # A股实施公告未披露总股本，不猜
