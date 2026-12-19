"""公司行为公告抽取测试（使用巨潮公告 PDF 的真实 pdftotext 文本样本）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ANNOUNCEMENTS = ROOT / "tests" / "fixtures" / "announcements"

_spec = importlib.util.spec_from_file_location(
    "collect_actions_pilot", ROOT / "scripts" / "collect_actions_pilot.py")
collector = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(collector)


def parse(name: str) -> dict:
    text = (ANNOUNCEMENTS / name).read_text(encoding="utf-8")
    return collector.parse_announcement_text(text)


def test_parse_003011_2023_annual():
    result = parse("003011_2023_annual_1220133343.txt")
    assert result["ex_date"] == "2024-05-31"
    assert result["cash_dividend_per_share"] == pytest.approx(0.5941625, abs=1e-9)
    assert result["total_shares"] == 102_676_000
    assert result["repurchase_shares"] == 998_950
    assert result["dividend_base_shares"] == 101_677_050
    assert result["total_cash_dividend"] == pytest.approx(61_006_230.0, abs=1e-6)
    assert result["bonus_share_ratio"] is None
    assert result["transfer_share_ratio"] is None


def test_parse_003011_2024_annual():
    result = parse("003011_2024_annual_1223627689.txt")
    assert result["ex_date"] == "2025-05-28"
    assert result["cash_dividend_per_share"] == pytest.approx(0.2970812, abs=1e-9)
    assert result["total_shares"] == 102_676_000
    assert result["repurchase_shares"] == 998_950
    assert result["dividend_base_shares"] == 101_677_050
    assert result["total_cash_dividend"] == pytest.approx(30_503_115.0, abs=1e-6)


def test_parse_003011_2025_half_uses_final_adjusted_values():
    """公告先写预案值（998,950 / 30,503,115），后写实施调整值；必须取最终值。"""
    result = parse("003011_2025_half_1224667186.txt")
    assert result["ex_date"] == "2025-09-24"
    assert result["cash_dividend_per_share"] == pytest.approx(0.2970014, abs=1e-9)
    assert result["total_shares"] == 102_676_000
    assert result["repurchase_shares"] == 1_026_250
    assert result["dividend_base_shares"] == 101_649_750
    assert result["total_cash_dividend"] == pytest.approx(30_494_925.0, abs=1e-6)


def test_parse_003011_2025_annual_uses_final_adjusted_values():
    result = parse("003011_2025_annual_1225383673.txt")
    assert result["ex_date"] == "2026-07-01"
    assert result["cash_dividend_per_share"] == pytest.approx(0.29737, abs=1e-9)
    assert result["total_shares"] == 102_676_000
    assert result["repurchase_shares"] == 900_100
    assert result["dividend_base_shares"] == 101_775_900
    assert result["total_cash_dividend"] == pytest.approx(30_532_770.0, abs=1e-6)


def test_parse_001268_cash_and_transfer():
    result = parse("001268_2025_annual_1225397160.txt")
    assert result["ex_date"] == "2026-07-07"
    assert result["cash_dividend_per_share"] == pytest.approx(0.2971927, abs=1e-9)
    assert result["transfer_share_ratio"] == pytest.approx(0.3962569, abs=1e-9)
    assert result["bonus_share_ratio"] is None
    assert result["total_shares"] == 107_933_334
    assert result["repurchase_shares"] == 1_010_000
    assert result["dividend_base_shares"] == 106_923_334
    assert result["total_cash_dividend"] == pytest.approx(32_077_000.20, abs=1e-6)


def test_parse_600630_sse_table_layout():
    """上交所公告用表格列“除权（息）日”，日期是 2024/7/5 斜杠格式。"""
    result = parse("600630_2023_annual_1220500891.txt")
    assert result["ex_date"] == "2024-07-05"
    assert result["cash_dividend_per_share"] == pytest.approx(0.012, abs=1e-9)
    assert result["total_shares"] == 424_861_597
    assert result["total_cash_dividend"] == pytest.approx(5_098_339.16, abs=1e-6)
    assert result["repurchase_shares"] is None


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
