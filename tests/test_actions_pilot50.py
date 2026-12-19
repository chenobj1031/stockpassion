"""50 只试点公司行为采集结果测试（读取已提交的真实采集 JSON）。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from stockpassion.models import CorporateAction

ROOT = Path(__file__).resolve().parents[1]
PILOT_ACTIONS = ROOT / "pilot" / "actions_pilot50_20261219.json"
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
    assert len(payload["stocks"]) == 50
    assert len({item["code"] for item in payload["stocks"]}) == 50

    allowed = {"covered", "no_event", "unverifiable", "uncollected"}
    for stock in payload["stocks"]:
        assert stock["status"] in allowed
        if stock["status"] == "covered":
            assert stock["events"]
        elif stock["status"] == "no_event":
            assert stock["events"] == []
            assert "未发现" in " ".join(stock["notes"])
        assert stock["errors"] == []


def test_all_events_validate(payload):
    total = 0
    for stock in payload["stocks"]:
        for event in stock["events"]:
            action = CorporateAction(
                code=event["code"],
                ex_date=date.fromisoformat(event["ex_date"]),
                action_type=event["action_type"],
                cash_dividend_per_share=event["cash_dividend_per_share"],
                share_ratio=event["share_ratio"],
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
            "cash_dividend_per_share", "total_shares", "repurchase_shares",
            "dividend_base_shares", "total_cash_dividend", "announcement_id",
        ):
            a, b = got[field], exp[field]
            if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                assert a == pytest.approx(b, abs=1e-9)
            else:
                assert a == b


def test_china_mobile_profit_distribution_wording_covered(payload):
    """中国移动用“利润分派A股实施公告”表述，不能被误判为 no_event。"""
    stock = [item for item in payload["stocks"] if item["code"] == "600941.SH"][0]
    assert stock["status"] == "covered"
    assert len(stock["events"]) == 8
    first = stock["events"][0]
    assert first["cash_dividend_per_share"] == pytest.approx(1.9796, abs=1e-9)
    assert first["dividend_base_shares"] == 902_767_867
    assert first["total_shares"] is None  # A股实施公告未披露总股本，不猜
