"""v2 冻结规则卡入库完整性测试（不改规则卡内容）。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_frozen_rule_card_and_falsification_hashes():
    assert _sha256(ROOT / "rules" / "value_investing_v2.md") == (
        "f9170a90958e03d6b4aab63a8c3b1ba817e83ad7f142978b09f63dbb6498e0cc")
    assert _sha256(ROOT / "rules" / "value_investing_v2_falsification_onepager.md") == (
        "c93390dd246bfa769f99b7e0b153c4b88e007a236efa7dd42243e8fa11310c13")


def test_official_index_data_files_shape_and_returns():
    for code, expected_ret in (("H00300", -0.122883), ("H00922", 0.622842)):
        doc = json.loads((ROOT / "docs" / "v2_data" / f"{code}_2021_2026.json").read_text(encoding="utf-8"))
        rows = doc["rows"]
        assert len(rows) == 1445
        assert rows[0]["trade_date"] == "2021-01-04"
        assert rows[-1]["trade_date"] == "2026-12-18"
        assert doc["source"] == "csindex_official_perf"
        assert abs(rows[-1]["close"] / rows[0]["close"] - 1.0 - expected_ret) < 1e-6
