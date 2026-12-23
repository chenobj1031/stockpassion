"""试运行报告/JSON 与落盘状态测试（2026-12-22 真实数据 fixture）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from paper_trading import config as C  # noqa: E402
from paper_trading.common import sha256_file  # noqa: E402
from paper_trading.store import load_state, save_state  # noqa: E402
from paper_trading.trial_run import build_trial_payload, render_markdown, run_trial  # noqa: E402

FIXTURE_RAW = ROOT / "tests" / "fixtures" / "paper_trading" / "raw"


def test_rule_documents_hashes_match_frozen_versions():
    assert sha256_file(ROOT / C.V2_RULE_PATH) == C.V2_RULE_SHA256
    assert sha256_file(ROOT / C.A_RULE_PATH) == C.A_RULE_SHA256


def test_trial_payload_20261222_initial_empty_no_real_orders():
    payload = build_trial_payload(
        raw_dir=FIXTURE_RAW, repo_root=ROOT, as_of="2026-12-22", generated_on="2026-12-23",
    )
    assert payload["meta"]["data_as_of"] == "2026-12-22"
    assert payload["meta"]["disclaimer"] == "模拟盘、非实盘、不构成投资建议"
    assert "不构成投资建议" in payload["meta"]["not_real_order_note"]
    assert payload["no_orders"]["real_orders"] == 0
    assert payload["no_orders"]["broker_connected"] is False
    assert payload["meta"]["rule_documents"]["v2"]["matches"] is True
    assert payload["meta"]["rule_documents"]["a"]["matches"] is True
    alloc = payload["capital_allocation"]
    assert alloc["total"] == 100_000_000.0
    assert alloc["v2_leg"] == 50_000_000.0
    assert alloc["a_leg_budget"] == 50_000_000.0
    assert alloc["a_full_seat_target"] == 12_500_000.0
    accounts = payload["accounts_as_of_data_cutoff"]
    assert accounts["total"]["equity"] == 100_000_000.0 and accounts["total"]["positions"] == []
    assert accounts["v2_leg"]["cash"] == 50_000_000.0 and accounts["v2_leg"]["positions"] == []
    assert accounts["a_leg"]["a_budget"] == 50_000_000.0 and accounts["a_leg"]["tier"] == 0
    assert payload["start_plan"]["start_date"] == "2026-12-24"
    assert payload["start_plan"]["v2_first_rebalance_date"] == "2026-12-31"
    assert payload["start_plan"]["a_next_evaluation_date"] == "2027-01-04"
    assert "查不到" in payload["start_plan"]["a_next_signal_status"]
    snap = payload["a_snapshot_20261222"]
    assert snap["rankable_count"] == 6
    assert snap["avg_cheapness"] == pytest.approx(45.966047, abs=1e-4)
    assert snap["triggered_tier"] == 0 and snap["mixed_basis"] is True
    assert snap["informational_only"] is True
    # 失败判据：无交易日 -> 全部样本不足，不能判
    v2 = payload["failure_criteria"]["v2"]
    assert [it["rule_id"] for it in v2["items"]] == [
        "R2-60", "R2-60A", "R2-61", "R2-62", "R2-63", "R2-64"]
    assert v2["overall"] == "insufficient_data"
    assert all(it["status"] == "insufficient_data" for it in v2["items"])
    a_fc = payload["failure_criteria"]["a"]
    assert a_fc["overall"] == "insufficient_data"
    assert "不判成功" in a_fc["note"]
    # 基准 2026-12-22
    assert payload["benchmarks"]["H00300"] == pytest.approx(5969.06)
    assert payload["benchmarks"]["H00922"] == pytest.approx(12158.47)
    # 数据缺口明确写查不到/未定义，不估算
    assert any("value_market.db" in g["item"] and g["status"] == "查不到"
               for g in payload["data_gaps"])
    assert any("交易成本" in g["item"] for g in payload["data_gaps"])


def test_trial_markdown_contains_disclaimer_and_no_orders(tmp_path):
    out_json = tmp_path / "trial.json"
    out_md = tmp_path / "trial.md"
    payload = run_trial(
        raw_dir=FIXTURE_RAW, out_json=out_json, out_md=out_md,
        repo_root=ROOT, as_of="2026-12-22", generated_on="2026-12-23",
    )
    loaded = json.loads(out_json.read_text(encoding="utf-8"))
    assert loaded["meta"]["disclaimer"] == C.DISCLAIMER
    md = out_md.read_text(encoding="utf-8")
    assert "模拟盘、非实盘、不构成投资建议" in md
    assert "不接实盘、不下单、不产生真实委托" in md
    assert "2026-12-24" in md and "2026-12-31" in md and "2027-01-04" in md
    assert "45.9660%" in md or "45.97%" in md
    # 渲染函数可重入且包含所有关键章节
    again = render_markdown(payload)
    assert again == md
    for section in ("结论先行", "资金分配与开始日", "两条腿账本", "失败判据",
                    "数据缺口与披露清单", "复现方式"):
        assert section in md


def test_store_save_and_load_roundtrip(tmp_path):
    path = tmp_path / "paper_state" / "state.json"
    state = {"meta": {"disclaimer": C.DISCLAIMER}, "total": 100_000_000.0,
             "legs": {"v2": {"cash": 50_000_000.0}, "a": {"cash": 50_000_000.0}}}
    saved = save_state(state, path)
    assert saved == path
    loaded = load_state(path)
    assert loaded == state
    assert load_state(tmp_path / "missing.json") == {}
