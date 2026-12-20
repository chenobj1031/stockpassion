"""真实公告 fixture 测试：除权日年份/表格、每股派送红股、差异化转增、重整转增不适用。"""

from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion.actions_parse import parse_announcement_text  # noqa: E402
from stockpassion.value_pilot.collect import _events_from_parsed  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "announcements"


def parse_fixture(name: str) -> dict:
    return parse_announcement_text((FIX / name).read_text(encoding="utf-8"), prefer_a_share=True)


def test_ex_date_year_typo_corrected_against_record_date():
    # 002940 公告正文把 2023 年写成 2022 年；登记日 2023-05-18，实际除权 2023-05-19
    p = parse_fixture("002940_2022_impl_1216798982.txt")
    assert p["record_date"] == "2023-05-18"
    assert p["ex_date"] == "2023-05-19"
    assert p["cash_dividend_per_share_entitlement"] == 0.3
    assert p["transfer_share_ratio_entitlement"] == 0.45
    # 300723 公告正文把 2021 年写成 2020 年；登记日 2021-04-28，实际除权 2021-04-29
    p2 = parse_fixture("300723_2020_impl_1209774233.txt")
    assert p2["record_date"] == "2021-04-28"
    assert p2["ex_date"] == "2021-04-29"
    assert p2["transfer_share_ratio_entitlement"] == 0.8
    assert abs(p2["transfer_share_ratio_ex_rights"] - 0.7844836) < 1e-7


def test_ex_date_table_uses_a_share_row_not_shifted_column():
    # 600848 表格列错位：登记日 2021/6/21，除权（息）日 2021/6/22（不是 6/23）
    p = parse_fixture("600848_2020_impl_1210216957.txt")
    assert p["record_date"] == "2021-06-21"
    assert p["ex_date"] == "2021-06-22"
    assert p["cash_dividend_per_share_entitlement"] == 0.3
    assert p["transfer_share_ratio_entitlement"] == 0.2


def test_announcement_date_repairs_legacy_year_typos():
    # 002115 公告日期 2019-06-25，正文登记日/除权日年份误写 2018
    p = parse_announcement_text(
        (FIX / "002115_2018_impl_1206383851.txt").read_text(encoding="utf-8"),
        prefer_a_share=True, announcement_date="2019-06-25")
    assert p["record_date"] == "2019-06-28"
    assert p["ex_date"] == "2019-07-01"
    assert p["cash_dividend_per_share_entitlement"] == 0.1
    assert p["transfer_share_ratio_entitlement"] == 0.3
    # 002863 公告日期 2021-06-29，正文除权日年份误写 2020（且 7/5 为周一）
    p2 = parse_announcement_text(
        (FIX / "002863_2020_impl_1210355232.txt").read_text(encoding="utf-8"),
        prefer_a_share=True, announcement_date="2021-06-29")
    assert p2["record_date"] == "2021-07-02"
    assert p2["ex_date"] == "2021-07-05"
    assert p2["cash_dividend_per_share_entitlement"] == 0.013


def test_per_share_bonus_share_phrase_parsed():
    # 600763 2023 年度：每股派送红股 0.400595 股（不是转增）
    p = parse_fixture("600763_2023_impl_1220505721.txt")
    assert p["ex_date"] == "2024-07-05"
    assert p["cash_dividend_per_share_entitlement"] == 0.43565
    assert p["bonus_share_ratio_entitlement"] == 0.400595
    assert p["transfer_share_ratio_entitlement"] is None
    # 603158 2021 年度：每股派送红股 0.4 股
    p2 = parse_fixture("603158_2021_impl_1213704816.txt")
    assert p2["ex_date"] == "2022-06-21"
    assert p2["cash_dividend_per_share_entitlement"] == 0.1
    assert p2["bonus_share_ratio_entitlement"] == 0.4


def test_differential_transfer_uses_adjusted_total_cash_and_keeps_transfer():
    # 688618：调整后总额 38,767,944.28 元；同句后半出现“本年度公司现金分红总额”不应丢弃
    p = parse_fixture("688618_2023_impl_1220245868.txt")
    assert p["ex_date"] == "2024-06-11"
    assert p["cash_dividend_per_share_entitlement"] == 0.52
    assert abs(p["cash_dividend_per_share_ex_rights"] - 0.5153) < 1e-4
    assert round(p["cash_dividend_per_share_ex_rights"], 4) == 0.5153
    assert p["transfer_share_ratio_entitlement"] == 0.48
    assert abs(p["transfer_share_ratio_ex_rights"] - 0.4756215) < 1e-7


def test_bonus_after_cash_clause_and_differential_transfer_are_both_kept():
    # 300122：每10股派5元，送红股4股，转增1股（送红股省略“每10股”前缀）
    p = parse_fixture("300122_2022_impl_1217028943.txt")
    assert p["ex_date"] == "2023-06-16"
    assert p["cash_dividend_per_share_entitlement"] == 0.5
    assert p["bonus_share_ratio_entitlement"] == 0.4
    assert p["transfer_share_ratio_entitlement"] == 0.1
    # 603037：差异化分红，虚拟比例约 0.2988，正文列表序号不应粘成 0.29883 导致核验失败
    p2 = parse_fixture("603037_2022_impl_1217133046.txt")
    assert p2["ex_date"] == "2023-06-30"
    assert p2["cash_dividend_per_share_entitlement"] == 0.6
    assert p2["transfer_share_ratio_entitlement"] == 0.3
    assert p2["cash_dividend_per_share_ex_rights"] == 0.5975404
    assert p2["transfer_share_ratio_ex_rights"] == 0.29883
    # 603776：可转债转股后实际参与分配股本 188,772,759；总股本 192,389,259
    p3 = parse_fixture("603776_2020_impl_1210172130.txt")
    assert p3["ex_date"] == "2021-06-11"
    assert p3["cash_dividend_per_share_entitlement"] == 0.6334
    assert p3["transfer_share_ratio_entitlement"] == 0.2
    assert p3["transfer_share_ratio_ex_rights"] == 0.1962404
    assert p3["total_shares"] == 192389259
    assert p3["dividend_base_shares"] == 188772759


def test_post_transfer_total_shares_not_used_as_ex_rights_denominator():
    # 002913：每10股派17元转增10股；公告只给转增后总股本，不能把除权比例算成 0.5
    p = parse_fixture("002913_2021_impl_1213357810.txt")
    assert p["ex_date"] == "2022-05-20"
    assert p["cash_dividend_per_share_entitlement"] == 1.7
    assert p["transfer_share_ratio_entitlement"] == 1.0
    assert p["cash_dividend_per_share_ex_rights"] == 1.7
    assert p["transfer_share_ratio_ex_rights"] == 1.0


def test_historical_prior_plan_section_is_not_parsed_as_current_plan():
    # 002912 2018 年度实施公告：后置“调整相关参数”引用 2017 年度每10股派7.5转6；
    # 本次实际为每10股派6.5元、不转增。
    p = parse_fixture("002912_2018_impl_1206333091.txt")
    assert p["ex_date"] == "2019-06-13"
    assert p["cash_dividend_per_share_entitlement"] == 0.65
    assert p["bonus_share_ratio_entitlement"] is None
    assert p["transfer_share_ratio_entitlement"] is None
    assert p["total_shares"] == 106720000
    assert p["dividend_base_shares"] == 106720000


def test_section_heading_truncation_does_not_break_early_formula_and_2020_history():
    # 300100：正文前部“计算调整相关参数”是公式说明，不是章节标题；除权日应为 2025-05-15
    p = parse_announcement_text(
        (FIX / "300100_2024_impl_1223495195.txt").read_text(encoding="utf-8"),
        prefer_a_share=True, announcement_date="2025-05-09")
    assert p["ex_date"] == "2025-05-15"
    assert p["record_date"] == "2025-05-14"
    assert p["cash_dividend_per_share_entitlement"] == 0.2
    assert p["transfer_share_ratio_entitlement"] == 0.4
    assert p["total_shares"] == 401724246
    assert p["dividend_base_shares"] == 398143243
    assert abs(p["cash_dividend_per_share_ex_rights"] - 0.1982172) < 1e-7
    assert abs(p["transfer_share_ratio_ex_rights"] - 0.3954835) < 1e-7
    # 002912 2019 年度：后置“八、相关参数调整情况”引用 2017/2018 年方案，不能覆盖本次 0.65/0.6
    p2 = parse_announcement_text(
        (FIX / "002912_2019_impl_1207949077.txt").read_text(encoding="utf-8"),
        prefer_a_share=True, announcement_date="2020-06-23")
    assert p2["ex_date"] == "2020-07-03"
    assert p2["cash_dividend_per_share_entitlement"] == 0.65
    assert p2["transfer_share_ratio_entitlement"] == 0.6
    assert p2["cash_dividend_per_share_ex_rights"] == 0.65
    assert p2["transfer_share_ratio_ex_rights"] == 0.6
    assert p2["total_shares"] == 109044400
    assert p2["dividend_base_shares"] == 109044400


def test_restructuring_transfer_is_recorded_but_not_applied_as_share_adjustment():
    p = parse_fixture("603555_2021_restructure_1210152060.txt")
    assert p["ex_date"] == "2021-06-09"
    assert p["transfer_share_ratio_entitlement"] == 1.5
    events = _events_from_parsed(
        "603555.SH", p,
        {"date": "2021-06-03", "announcement_id": "1210152060",
         "url": "https://static.cninfo.com.cn/finalpage/2021-06-03/1210152060.PDF",
         "title": "贵人鸟股份有限公司关于重整计划资本公积金转增股本事项实施的公告"},
    )
    assert len(events) == 1
    ev = events[0]
    assert ev["action_type"] == "transfer_share"
    assert ev["share_ratio"] is None
    assert ev["verification_json"]["non_applicable"] == "restructuring_transfer_not_to_existing_shareholders"
    assert ev["verification_json"]["announced_share_ratio"] == 1.5
