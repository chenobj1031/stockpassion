"""退市股真实公告 fixture 测试：调整后比例、差异化分红、页眉断行、单位误标。"""

from __future__ import annotations

import json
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


def test_a_b_and_a_h_share_announcements_use_a_share_base_and_cash():
    # 000030 A+B：A 股总股本 1,762,733,196；A 股参与分配 1,693,824,170；A 股现金 508,147,251
    p = parse_fixture("000030_2020_impl_1210210677.txt", "2021-06-11")
    assert p["ex_date"] == "2021-06-17"
    assert p["cash_dividend_per_share_entitlement"] == 0.3
    assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(0.288272, abs=1e-6)
    assert p["total_shares"] == 1762733196
    assert p["dividend_base_shares"] == 1693824170
    # 000002 A+H：A 股总股本 9,724,196,533；参与分配 9,651,240,541；A 股现金 9,420,823,928.95
    p2 = parse_fixture("000002_2021_impl_1214319792.txt", "2022-08-18")
    assert p2["ex_date"] == "2022-08-25"
    assert p2["cash_dividend_per_share_entitlement"] == 0.9761257
    assert p2["cash_dividend_per_share_ex_rights"] == pytest.approx(0.968802, abs=1e-6)
    assert p2["total_shares"] == 9724196533
    assert p2["dividend_base_shares"] == 9651240541
    # 000026 A+B：旧/新总股本与回购 B 股；总股本增加至 442,968,881，基数 436,968,881
    p3 = parse_fixture("000026_2018_impl_1206499599.txt", "2019-08-02")
    assert p3["ex_date"] == "2019-08-12"
    assert p3["cash_dividend_per_share_entitlement"] == 0.2008128
    assert p3["cash_dividend_per_share_ex_rights"] == pytest.approx(0.1980929, abs=1e-6)
    assert p3["total_shares"] == 442968881
    assert p3["dividend_base_shares"] == 436968881


def test_share_count_derivation_and_adjusted_plan_anchors():
    # 000048 只给“扣除回购 9,781,900 股后的 520,787,350 股为基数” → 总股本 = 530,569,250
    p = parse_fixture("000048_2024h1_impl_1221218026.txt", "2024-09-18")
    assert p["ex_date"] == "2024-09-24"
    assert p["cash_dividend_per_share_entitlement"] == 0.38
    assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(0.372994, abs=1e-6)
    assert p["total_shares"] == 530569250
    assert p["dividend_base_shares"] == 520787350
    # 000423 回购股份已注销：旧“含回购 654,021,537”被剔除，总股本 643,976,824
    p2 = parse_fixture("000423_2022_impl_1217066147.txt", "2023-06-30")
    assert p2["ex_date"] == "2023-06-21"
    assert p2["cash_dividend_per_share_entitlement"] == 1.1780936
    assert p2["cash_dividend_per_share_ex_rights"] == 1.1780936
    assert p2["total_shares"] == 643976824
    assert p2["dividend_base_shares"] == 643976824
    # 000555：除权除息价格=收盘价-0.0315756 元/股，按总股本折算 X
    p3 = parse_fixture("000555_2023_impl_1220271614.txt", "2024-06-05")
    assert p3["ex_date"] == "2024-06-14"
    assert p3["cash_dividend_per_share_entitlement"] == 0.0320519
    assert p3["cash_dividend_per_share_ex_rights"] == 0.0315756
    assert p3["total_shares"] == 975774437
    assert p3["dividend_base_shares"] == 961274873
    # 000925：总股本（681,812,558）括号写法
    p4 = parse_fixture("000925_2024h1_impl_1221330361.txt", "2024-09-27")
    assert p4["ex_date"] == "2024-10-14"
    assert p4["cash_dividend_per_share_entitlement"] == 0.015
    assert p4["cash_dividend_per_share_ex_rights"] == 0.0147291
    assert p4["total_shares"] == 681812558
    assert p4["dividend_base_shares"] == 669501511
    # 000636：调整后的最终方案（1.144385）优先于原方案（1.139）
    p5 = parse_fixture("000636_2022h1_impl_1215071130.txt", "2022-10-12")
    assert p5["ex_date"] == "2022-11-18"
    assert p5["cash_dividend_per_share_entitlement"] == 0.1144385
    assert p5["cash_dividend_per_share_ex_rights"] == pytest.approx(0.1139, abs=1e-6)
    assert p5["total_shares"] == 1157013211
    assert p5["dividend_base_shares"] == 1151568491
    # 000065：文末“转股价格调整为 8.65 元”不能把最终方案锚点带偏
    p6 = parse_fixture("000065_2020_impl_1210293132.txt", "2021-06-22")
    assert p6["ex_date"] == "2021-06-25"
    assert p6["cash_dividend_per_share_entitlement"] == 0.0973733
    assert p6["total_shares"] == 774468490
    assert p6["dividend_base_shares"] == 774468490


def test_differential_repurchase_transfer_keeps_entitlement_and_virtual_exrights():
    # 688606：回购 1,036,000 股不参与；基数 52,868,145；每股转增 0.48；虚拟流通变动 0.4708
    p = parse_fixture("688606_2022_impl_1216977536.txt", "2023-06-02")
    assert p["ex_date"] == "2023-06-09"
    assert p["cash_dividend_per_share_entitlement"] == 10.0
    assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(9.8078, abs=1e-4)
    assert p["transfer_share_ratio_entitlement"] == 0.48
    assert p["transfer_share_ratio_ex_rights"] == pytest.approx(0.4708, abs=1e-4)
    assert p["total_shares"] == 53904145
    assert p["dividend_base_shares"] == 52868145
    # 603237：142,655,772 - 3,611,384 = 139,044,388 股为基数；10派10元转4股
    p2 = parse_fixture("603237_2023_impl_1220512649.txt", "2024-07-01")
    assert p2["ex_date"] == "2024-07-08"
    assert p2["cash_dividend_per_share_entitlement"] == 1.0
    assert p2["transfer_share_ratio_entitlement"] == 0.4
    assert p2["transfer_share_ratio_ex_rights"] == 0.39
    assert p2["total_shares"] == 142655772
    assert p2["dividend_base_shares"] == 139044388


def test_cash_wording_date_variants_and_old_base_explained():
    # 000089：每10股分配现金股利 + （除…外）扣减 250,560,000 股
    p = parse_fixture("000089_2017_impl_1205041490.txt", "2018-06-08")
    assert p["ex_date"] == "2018-06-14"
    assert p["cash_dividend_per_share_entitlement"] == 0.11
    assert p["cash_dividend_per_share_ex_rights"] == pytest.approx(0.0965604, abs=1e-6)
    assert p["total_shares"] == 2050769509
    assert p["dividend_base_shares"] == 1800209509
    # 000550：每10股派现金红利 23.17 元；B 股非居民税后 20.853 不能当 A 股比例
    p2 = parse_fixture("000550_2017sp_impl_1204488117.txt", "2017-10-12")
    assert p2["ex_date"] == "2018-03-27"
    assert p2["cash_dividend_per_share_entitlement"] == 2.317
    assert p2["total_shares"] == 863214000
    # 000906：更新后 0.978021 用新总股本 522,291,804；旧方案 1.00 用旧总股本 510,812,469，非矛盾
    p3 = parse_fixture("000906_2017_impl_1205038323.txt", "2018-06-08")
    assert p3["ex_date"] == "2018-06-13"
    assert p3["cash_dividend_per_share_entitlement"] == 0.0978021
    assert p3["transfer_share_ratio_entitlement"] == 0.2934063
    assert p3["total_shares"] == 522291804
    assert p3["dividend_base_shares"] == 522291804
    # 000589：除权（除息）日 日期写法
    p4 = parse_fixture("000589_2021_impl_1212810815.txt", "2022-04-01")
    assert p4["ex_date"] == "2022-04-12"
    assert p4["cash_dividend_per_share_entitlement"] == 0.1
    assert p4["transfer_share_ratio_entitlement"] == 0.2


def test_date_table_base_and_cash_wording_variants():
    # 000930：特别提示表格 + 日期写法
    p = parse_fixture("000930_2025_impl_1225414926.txt", "2026-07-10")
    assert p["ex_date"] == "2026-07-16"
    assert p["cash_dividend_per_share_entitlement"] == 0.03
    assert p["total_shares"] == 1856442396
    assert p["dividend_base_shares"] == 1856442396
    # 000877：除权除息日、红利发放日
    p2 = parse_fixture("000877_2021_impl_1213548506.txt", "2022-06-01")
    assert p2["ex_date"] == "2022-06-08"
    assert p2["cash_dividend_per_share_entitlement"] == 0.33
    # 001230：除权除息日（红利发放日）
    p3 = parse_fixture("001230_2022_impl_1217044768.txt", "2023-06-15")
    assert p3["ex_date"] == "2023-06-21"
    assert p3["cash_dividend_per_share_entitlement"] == 0.2
    # 002298：以 668,723,620 股（总股本 691,505,915 扣除回购 22,782,295）为基数
    p4 = parse_fixture("002298_2018_impl_1206379219.txt", "2019-06-20")
    assert p4["ex_date"] == "2019-06-28"
    assert p4["cash_dividend_per_share_entitlement"] == 0.053
    assert p4["cash_dividend_per_share_ex_rights"] == pytest.approx(0.0512539, abs=1e-6)
    assert p4["total_shares"] == 691505915
    assert p4["dividend_base_shares"] == 668723620
    # 002241：按公司总股本 3,245,103,948 折算（数字后无“股”字）
    p5 = parse_fixture("002241_2018_impl_1206337244.txt", "2019-06-06")
    assert p5["ex_date"] == "2019-06-13"
    assert p5["cash_dividend_per_share_entitlement"] == 0.1
    assert p5["cash_dividend_per_share_ex_rights"] == pytest.approx(0.09848171, abs=1e-8)
    assert p5["total_shares"] == 3245103948
    assert p5["dividend_base_shares"] == 3195833848
    # 300531：“实施后除权除息价格计算时，以公司总股本 322,251,025 股（含回购）”仍取总股本
    p6 = parse_fixture("300531_2024_impl_1224145763.txt", "2025-07-11")
    assert p6["ex_date"] == "2025-07-18"
    assert p6["cash_dividend_per_share_entitlement"] == 0.05
    assert p6["cash_dividend_per_share_ex_rights"] == pytest.approx(0.0493266, abs=1e-7)
    assert p6["total_shares"] == 322251025
    assert p6["dividend_base_shares"] == 317911025
    # 301097：除权参考价 0.4964459（带空格）与总额/总股本一致，不能被公式中间值 0.5015983 误当除权口径
    p7 = parse_fixture("301097_2023_impl_1220122988.txt", "2024-05-22")
    assert p7["ex_date"] == "2024-05-28"
    assert p7["cash_dividend_per_share_entitlement"] == 0.5015983
    assert p7["cash_dividend_per_share_ex_rights"] == pytest.approx(0.4964459, abs=1e-7)


def _actions_cache(tmp_path: Path, code6: str, items: list[dict], fixture_by_id: dict[str, str]):
    cache = tmp_path / "ann"
    cache.mkdir(parents=True, exist_ok=True)
    (cache / f"search_{code6}.json").write_text(
        json.dumps({"org_id": "org", "items": items, "keyword_hits": {}, "truncated": False},
                   ensure_ascii=False), encoding="utf-8")
    for ann_id, fname in fixture_by_id.items():
        (cache / f"{ann_id}.txt").write_text(
            (FIX / fname).read_text(encoding="utf-8"), encoding="utf-8")
    return cache


def test_correction_overrides_same_ex_date(tmp_path):
    from stockpassion.value_pilot.collect import fetch_actions_for_stock
    items = [
        {"announcement_id": "1220186132", "title": "2023年年度利润分配实施公告",
         "date": "2024-05-29", "url": "https://example.invalid/1"},
        {"announcement_id": "1220194814", "title": "2023年年度利润分配实施公告的更正公告",
         "date": "2024-05-30", "url": "https://example.invalid/2"},
    ]
    cache = _actions_cache(tmp_path, "003041", items, {
        "1220186132": "003041_2023_impl_1220186132.txt",
        "1220194814": "003041_2023_correction_1220194814.txt",
    })
    res = fetch_actions_for_stock("003041.SZ", "org", cache)
    assert res["status"] == "covered"
    assert "更正公告" in res["detail"]
    ev_2024 = [e for e in res["events"] if e["ex_date"] == "2024-06-05"]
    assert {e["action_type"] for e in ev_2024} == {"cash_dividend"}
    cash = next(e for e in ev_2024 if e["action_type"] == "cash_dividend")
    assert cash["cash_per_share"] == pytest.approx(0.4, abs=1e-9)
    assert cash["share_ratio"] is None


def test_adjustment_postponement_and_date_change(tmp_path):
    from stockpassion.value_pilot.collect import (
        _adjustment_date_pairs, _adjustment_old_ex_dates, fetch_actions_for_stock,
    )
    # 002129：调整公告仅撤销原定 2023-05-26，保留新实施公告 2023-06-16
    assert _adjustment_date_pairs(
        (FIX / "002129_2023_adjust_1216865445.txt").read_text(encoding="utf-8")) == {}
    assert _adjustment_old_ex_dates(
        (FIX / "002129_2023_adjust_1216865445.txt").read_text(encoding="utf-8")) == {"2023-05-26"}
    items_2129 = [
        {"announcement_id": "1216854962", "title": "2022年度分红派息、转增股本实施公告",
         "date": "2023-05-19", "url": "https://example.invalid/1"},
        {"announcement_id": "1216865445", "title": "关于调整实施公司2022年度分红派息、转增股本日期的公告",
         "date": "2023-05-20", "url": "https://example.invalid/2"},
        {"announcement_id": "1217029620", "title": "2022年度分红派息、转增股本实施公告",
         "date": "2023-06-10", "url": "https://example.invalid/3"},
    ]
    cache = _actions_cache(tmp_path / "a", "002129", items_2129, {
        "1216854962": "002129_2023_impl_1216854962.txt",
        "1216865445": "002129_2023_adjust_1216865445.txt",
        "1217029620": "002129_2023_impl_1217029620.txt",
    })
    res = fetch_actions_for_stock("002129.SZ", "org", cache)
    assert res["status"] == "covered"
    assert "调整公告" in res["detail"]
    ex_dates = {e["ex_date"] for e in res["events"]}
    assert "2023-05-26" not in ex_dates
    ev = [e for e in res["events"] if e["ex_date"] == "2023-06-16"]
    assert {e["action_type"] for e in ev} == {"cash_dividend", "transfer_share"}
    tr = next(e for e in ev if e["action_type"] == "transfer_share")
    assert tr["share_ratio"] == pytest.approx(0.25, abs=1e-9)
    # 301097：调整公告把除权日 2026-06-02 改为 2026-06-08，并调整比例
    pairs = _adjustment_date_pairs(
        (FIX / "301097_2026_adjust_1225340135.txt").read_text(encoding="utf-8"))
    assert pairs["ex_date"] == ("2026-06-02", "2026-06-08")
    assert pairs["record_date"] == ("2026-06-01", "2026-06-05")
    items_1097 = [
        {"announcement_id": "1225329776", "title": "2025年年度权益分派实施公告",
         "date": "2026-05-26", "url": "https://example.invalid/1"},
        {"announcement_id": "1225340135",
         "title": "因权益分派实施期间回购导致《2025年年度权益分派实施公告》发生调整的公告",
         "date": "2026-05-29", "url": "https://example.invalid/2"},
    ]
    cache2 = _actions_cache(tmp_path / "b", "301097", items_1097, {
        "1225329776": "301097_2026_impl_1225329776.txt",
        "1225340135": "301097_2026_adjust_1225340135.txt",
    })
    res2 = fetch_actions_for_stock("301097.SZ", "org", cache2)
    assert res2["status"] == "covered"
    ex_dates2 = {e["ex_date"] for e in res2["events"]}
    assert ex_dates2 == {"2026-06-08"}
    cash = next(e for e in res2["events"] if e["action_type"] == "cash_dividend")
    tr2 = next(e for e in res2["events"] if e["action_type"] == "transfer_share")
    assert cash["cash_per_share"] == pytest.approx(0.5004425, abs=1e-9)
    assert tr2["share_ratio"] == pytest.approx(0.400354, abs=1e-9)
