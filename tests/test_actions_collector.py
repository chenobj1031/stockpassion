"""公司行为公告解析与双口径核验测试（真实公告 pdftotext 文本样本）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from stockpassion.actions_parse import ActionParseError, parse_announcement_text

ROOT = Path(__file__).resolve().parents[1]
ANNOUNCEMENTS = ROOT / "tests" / "fixtures" / "announcements"

_spec = importlib.util.spec_from_file_location(
    "collect_actions_pilot", ROOT / "scripts" / "collect_actions_pilot.py")
collector = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(collector)


def parse(name: str) -> dict:
    text = (ANNOUNCEMENTS / name).read_text(encoding="utf-8")
    return parse_announcement_text(text)


def test_parse_003011_2023_annual():
    result = parse("003011_2023_annual_1220133343.txt")
    assert result["ex_date"] == "2024-05-31"
    assert result["cash_dividend_per_share_ex_rights"] == pytest.approx(0.5941625, abs=1e-9)
    assert result["cash_dividend_per_share_entitlement"] == pytest.approx(0.60, abs=1e-9)
    assert result["total_shares"] == 102_676_000
    assert result["repurchase_shares"] == 998_950
    assert result["dividend_base_shares"] == 101_677_050
    assert result["total_cash_dividend"] == pytest.approx(61_006_230.0, abs=1e-6)
    assert result["bonus_share_ratio_entitlement"] is None
    assert result["transfer_share_ratio_entitlement"] is None


def test_parse_003011_2024_annual():
    result = parse("003011_2024_annual_1223627689.txt")
    assert result["ex_date"] == "2025-05-28"
    assert result["cash_dividend_per_share_ex_rights"] == pytest.approx(0.2970812, abs=1e-9)
    assert result["cash_dividend_per_share_entitlement"] == pytest.approx(0.30, abs=1e-9)
    assert result["total_shares"] == 102_676_000
    assert result["repurchase_shares"] == 998_950
    assert result["dividend_base_shares"] == 101_677_050
    assert result["total_cash_dividend"] == pytest.approx(30_503_115.0, abs=1e-6)


def test_parse_003011_2025_half_uses_final_adjusted_values():
    result = parse("003011_2025_half_1224667186.txt")
    assert result["ex_date"] == "2025-09-24"
    assert result["cash_dividend_per_share_ex_rights"] == pytest.approx(0.2970014, abs=1e-9)
    assert result["cash_dividend_per_share_entitlement"] == pytest.approx(0.30, abs=1e-9)
    assert result["total_shares"] == 102_676_000
    assert result["repurchase_shares"] == 1_026_250
    assert result["dividend_base_shares"] == 101_649_750
    assert result["total_cash_dividend"] == pytest.approx(30_494_925.0, abs=1e-6)


def test_parse_003011_2025_annual_uses_final_adjusted_values():
    result = parse("003011_2025_annual_1225383673.txt")
    assert result["ex_date"] == "2026-07-01"
    assert result["cash_dividend_per_share_ex_rights"] == pytest.approx(0.29737, abs=1e-9)
    assert result["cash_dividend_per_share_entitlement"] == pytest.approx(0.30, abs=1e-9)
    assert result["total_shares"] == 102_676_000
    assert result["repurchase_shares"] == 900_100
    assert result["dividend_base_shares"] == 101_775_900
    assert result["total_cash_dividend"] == pytest.approx(30_532_770.0, abs=1e-6)


def test_parse_001268_cash_and_transfer():
    result = parse("001268_2025_annual_1225397160.txt")
    assert result["ex_date"] == "2026-07-07"
    assert result["cash_dividend_per_share_ex_rights"] == pytest.approx(0.2971927, abs=1e-9)
    assert result["cash_dividend_per_share_entitlement"] == pytest.approx(0.30, abs=1e-9)
    assert result["transfer_share_ratio_ex_rights"] == pytest.approx(0.3962569, abs=1e-9)
    assert result["transfer_share_ratio_entitlement"] == pytest.approx(0.40, abs=1e-9)
    assert result["bonus_share_ratio_entitlement"] is None
    assert result["total_shares"] == 107_933_334
    assert result["repurchase_shares"] == 1_010_000
    assert result["dividend_base_shares"] == 106_923_334
    assert result["total_cash_dividend"] == pytest.approx(32_077_000.20, abs=1e-6)
    assert result["total_transfer_shares"] == 42_769_333


def test_parse_600630_sse_table_layout():
    result = parse("600630_2023_annual_1220500891.txt")
    assert result["ex_date"] == "2024-07-05"
    assert result["cash_dividend_per_share_ex_rights"] == pytest.approx(0.012, abs=1e-9)
    assert result["cash_dividend_per_share_entitlement"] == pytest.approx(0.012, abs=1e-9)
    assert result["total_shares"] == 424_861_597
    assert result["total_cash_dividend"] == pytest.approx(5_098_339.16, abs=1e-6)
    assert result["repurchase_shares"] == 0


def test_parse_002225_dual_fields():
    result = parse("002225_2023_annual_1220346482.txt")
    assert result["ex_date"] == "2024-06-20"
    assert result["cash_dividend_per_share_ex_rights"] == pytest.approx(0.0688559, abs=1e-9)
    assert result["cash_dividend_per_share_entitlement"] == pytest.approx(0.07, abs=1e-9)
    assert result["dividend_base_shares"] == 993_865_912
    assert result["total_cash_dividend"] == pytest.approx(69_570_613.84, abs=1e-6)


def test_parse_002560_dual_fields_and_transfer():
    result = parse("002560_2025_annual_1225274111.txt")
    assert result["ex_date"] == "2026-05-13"
    assert result["cash_dividend_per_share_ex_rights"] == pytest.approx(0.0996374, abs=1e-9)
    assert result["cash_dividend_per_share_entitlement"] == pytest.approx(0.10, abs=1e-9)
    assert result["transfer_share_ratio_ex_rights"] == pytest.approx(0.3985499, abs=1e-9)
    assert result["transfer_share_ratio_entitlement"] == pytest.approx(0.40, abs=1e-9)
    assert result["total_shares"] == 525_738_570
    assert result["dividend_base_shares"] == 523_832_763
    assert result["total_cash_dividend"] == pytest.approx(52_383_276.30, abs=1e-6)
    assert result["total_transfer_shares"] == 209_533_105


def test_parse_688213_annual_not_cumulative():
    result = parse("688213_2025_annual_1225306750.txt")
    assert result["ex_date"] == "2026-05-21"
    # 本次年度分配 353,557,514.64（0.88/股），不是全年累计 403,720,602.14，也不是 2025 中期 50,163,087.50
    assert result["total_cash_dividend"] == pytest.approx(353_557_514.64, abs=1e-6)
    assert result["cash_dividend_per_share_entitlement"] == pytest.approx(0.88, abs=1e-9)
    assert result["cash_dividend_per_share_ex_rights"] == pytest.approx(0.879, abs=1e-9)
    assert result["total_shares"] == 402_306_775
    assert result["repurchase_shares"] == 536_872
    assert result["dividend_base_shares"] == 401_769_903


def test_parse_688273_differentiated_dividend():
    result = parse("688273_2023_annual_1220390121.txt")
    assert result["ex_date"] == "2024-06-25"
    assert result["total_shares"] == 100_000_000
    assert result["repurchase_shares"] == 1_110_000
    assert result["dividend_base_shares"] == 98_890_000
    assert result["total_cash_dividend"] == pytest.approx(59_334_000.0, abs=1e-6)
    assert result["cash_dividend_per_share_entitlement"] == pytest.approx(0.60, abs=1e-9)
    assert result["cash_dividend_per_share_ex_rights"] == pytest.approx(0.59334, abs=1e-9)


def test_parse_600400_entitlement_vs_ex_rights():
    result = parse("600400_2023_annual_1220527411.txt")
    assert result["ex_date"] == "2024-07-10"
    assert result["cash_dividend_per_share_entitlement"] == pytest.approx(0.01, abs=1e-9)
    assert result["cash_dividend_per_share_ex_rights"] == pytest.approx(0.01, abs=1e-9)
    assert result["total_shares"] == 2_296_571_852
    assert result["repurchase_shares"] == 4_164_056
    assert result["dividend_base_shares"] == 2_292_407_796
    assert result["total_cash_dividend"] == pytest.approx(22_924_077.96, abs=1e-6)


def test_parse_688103_adjusted_entitlement_and_ex_rights():
    result = parse("688103_2024_annual_1223973339.txt")
    assert result["ex_date"] == "2025-07-02"
    assert result["total_shares"] == 95_315_536
    assert result["repurchase_shares"] == 213_143
    assert result["dividend_base_shares"] == 95_102_393
    assert result["total_cash_dividend"] == pytest.approx(20_016_200.65, abs=1e-6)
    assert result["cash_dividend_per_share_entitlement"] == pytest.approx(0.21047, abs=1e-9)
    assert result["cash_dividend_per_share_ex_rights"] == pytest.approx(0.21, abs=1e-9)


def test_parse_302132_truncated_ex_rights():
    result = parse("302132_2024_annual_1223836928.txt")
    assert result["ex_date"] == "2025-06-17"
    assert result["cash_dividend_per_share_entitlement"] == pytest.approx(0.014, abs=1e-9)
    assert result["cash_dividend_per_share_ex_rights"] == pytest.approx(0.0139754, abs=1e-9)
    assert result["total_shares"] == 2_676_782_376
    assert result["repurchase_shares"] == 4_691_000
    assert result["dividend_base_shares"] == 2_672_091_376


def test_parse_contradictory_numbers_raise_unverifiable():
    text = (
        "证券代码：600000 证券简称：测试\n"
        "2025年年度权益分派实施公告\n"
        "本次利润分配以公司总股本1,000,000股为基数，向全体股东每10股派发现金红利3.301元（含税），"
        "每股现金红利0.33元（含税），合计派发现金红利330,000.00元（含税）。\n"
        "除权除息日为：2026年5月6日。\n"
    )
    with pytest.raises(ActionParseError, match="矛盾|无法核对"):
        parse_announcement_text(text)


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("龙头股份2025年年度权益分派实施公告", True),
        ("2025年年度分红派息、转增股本实施公告", True),
        ("2026年半年度权益分派实施公告", True),
        ("关于2023年年度权益分派实施后调整回购股份价格上限的公告", False),
        ("2025年年度利润分配方案公告", False),
        ("2025年半年度利润分配预案的公告", False),
        ("关于召开2025年度现金分红说明会的公告", False),
    ],
)
def test_implementation_title_filter(title, expected):
    assert collector.is_implementation_title(title) is expected
