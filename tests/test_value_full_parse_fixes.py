"""退市股真实公告 fixture 测试：调整后比例、差异化分红、页眉断行、单位误标。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion.actions_parse import (  # noqa: E402
    _extract_candidates, compact_announcement_text, parse_announcement_text,
)

FIX = ROOT / "tests" / "fixtures" / "announcements"


def parse_fixture(name: str, announcement_date: str | None = None) -> dict:
    return parse_announcement_text(
        (FIX / name).read_text(encoding="utf-8"),
        prefer_a_share=True, announcement_date=announcement_date)


def test_adjusted_ratio_announcements_use_final_plan_ratios():
    # 300630：非公开发行后按分配总额不变调整为 10派2.1287转5.32175（不是原方案 2.2/5.5）
    p = parse_fixture("300630_2019_impl_1207955126.txt", "2020-07-02")
    assert p["ex_date"] == "2020-07-03"
    assert p["cash_dividend_per_share_entitlement"] == 0.21287
    assert p["transfer_share_ratio_entitlement"] == 0.532175
    assert p["transfer_share_ratio_ex_rights"] == 0.532175
    assert p["total_shares"] == 283967745
    assert p["dividend_base_shares"] == 283967745
    # 000662：回购股份不参与分配，调整为 10派0.700136转3.000584
    p2 = parse_fixture("000662_2017_impl_1205044209.txt", "2018-06-08")
    assert p2["ex_date"] == "2018-06-15"
    assert p2["cash_dividend_per_share_entitlement"] == 0.0700136
    assert p2["transfer_share_ratio_entitlement"] == 0.3000584
    assert p2["transfer_share_ratio_ex_rights"] == 0.2999999
    assert p2["total_shares"] == 840844445
    assert p2["dividend_base_shares"] == 840680645
    # 300526：调整为 10派0.331055转2.006395
    p3 = parse_fixture("300526_2019_impl_1208016731.txt", "2020-07-13")
    assert p3["ex_date"] == "2020-07-16"
    assert p3["cash_dividend_per_share_entitlement"] == 0.0331055
    assert p3["transfer_share_ratio_entitlement"] == 0.2006395
    # 002776：调整为 10派1.008505转5.042526
    p4 = parse_fixture("002776_2017_impl_1205141581.txt", "2018-07-12")
    assert p4["ex_date"] == "2018-07-18"
    assert p4["cash_dividend_per_share_entitlement"] == 0.1008505
    assert p4["transfer_share_ratio_entitlement"] == 0.5042526
    assert p4["transfer_share_ratio_ex_rights"] == 0.5
    assert p4["dividend_base_shares"] == 238430304


def test_adjusted_cash_and_differential_dividend_fixtures():
    # 002002：可转债转股后 10派0.094591（原 0.11 是调整前）
    p = parse_fixture("002002_2020_impl_1210239268.txt", "2021-06-16")
    assert p["ex_date"] == "2021-06-22"
    assert p["cash_dividend_per_share_entitlement"] == 0.0094591
    assert p["cash_dividend_per_share_ex_rights"] == 0.0093909
    assert p["total_shares"] == 3009203978
    assert p["dividend_base_shares"] == 2987492278
    # 000961：总股份数 3,826,558,901 不能把“行权增加 1,127,500 股”当分配基数
    p2 = parse_fixture("000961_2020_impl_1210456064.txt", "2021-07-12")
    assert p2["ex_date"] == "2021-07-16"
    assert p2["cash_dividend_per_share_entitlement"] == 0.556
    assert p2["total_shares"] == 3826558901
    assert p2["dividend_base_shares"] == 3826558901
    cands_961 = _extract_candidates(compact_announcement_text(
        (FIX / "000961_2020_impl_1210456064.txt").read_text(encoding="utf-8")))
    bases_961 = {v for _, v in cands_961["base"]}
    assert 1127500 not in bases_961
    assert 3826558901 in bases_961
    # 600077：差异化分红，总股本在公式里 1,340,122,326，参与分配 1,263,552,301
    p3 = parse_fixture("600077_2020_impl_1210496641.txt", "2021-07-16")
    assert p3["ex_date"] == "2021-07-23"
    assert p3["cash_dividend_per_share_entitlement"] == 0.01
    assert p3["cash_dividend_per_share_ex_rights"] == 0.0094
    assert p3["total_shares"] == 1340122326
    assert p3["dividend_base_shares"] == 1263552301
    # 600636：回购专户 6,858,579 股不参与，基数 = 446,936,885 - 6,858,579
    p4 = parse_fixture("600636_2019_impl_1207956292.txt", "2020-06-22")
    assert p4["ex_date"] == "2020-07-03"
    assert p4["cash_dividend_per_share_entitlement"] == 0.1
    assert p4["cash_dividend_per_share_ex_rights"] == 0.0985
    assert p4["dividend_base_shares"] == 440078306
    cands_636 = _extract_candidates(compact_announcement_text(
        (FIX / "600636_2019_impl_1207956292.txt").read_text(encoding="utf-8")))
    assert 6858579 in {v for _, v in cands_636["rep"]}
    p5 = parse_fixture("600636_2020_impl_1210329086.txt", "2021-06-11")
    assert p5["ex_date"] == "2021-07-02"
    assert p5["cash_dividend_per_share_ex_rights"] == 0.108
    assert p5["dividend_base_shares"] == 438636802
    # 000671：公告把每 10 股口径 3.784084 误写成元/股，按总额/总股本纠正为 0.3784084
    p6 = parse_fixture("000671_2020_impl_1210341574.txt", "2021-06-18")
    assert p6["ex_date"] == "2021-07-05"
    assert p6["cash_dividend_per_share_entitlement"] == 0.3806425
    assert p6["cash_dividend_per_share_ex_rights"] == pytest.approx(0.3784084, abs=1e-6)
    assert p6["total_shares"] == 4140382950
    assert p6["dividend_base_shares"] == 4116082441
    # 002433：股东大会“已于”某日审议通过，不能当累计分红跳过本次方案
    p7 = parse_fixture("002433_2018_impl_1206285801.txt", "2019-05-20")
    assert p7["ex_date"] == "2019-05-27"
    assert p7["cash_dividend_per_share_entitlement"] == 0.0707
    p8 = parse_fixture("002433_2019_impl_1208016659.txt", "2020-07-10")
    assert p8["ex_date"] == "2020-07-17"
    assert p8["cash_dividend_per_share_entitlement"] == 0.0151


def test_page_header_split_in_ex_date_is_recovered():
    # 002731：PDF 页眉插在“2021 年 7”和“月 14 日”之间
    p = parse_fixture("002731_2020_impl_1210428736.txt", "2021-07-12")
    assert p["ex_date"] == "2021-07-14"
    assert p["record_date"] == "2021-07-13"
    assert p["cash_dividend_per_share_entitlement"] == 0.015
