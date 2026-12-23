"""A 腿分红/全收益口径核查与报告标注测试（使用真实抓取的 raw_levels.csv fixture）。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from paper_trading.a_leg import ALeg  # noqa: E402
from paper_trading.data_a import AMarketData  # noqa: E402

RAW = ROOT / "tests" / "fixtures" / "paper_trading" / "raw"


@pytest.fixture(scope="module")
def data():
    return AMarketData.from_raw_dir(RAW)


def test_asset_return_basis_and_differences(data):
    rep = data.return_basis_report("2021-01-04", "2026-12-22")
    a = rep["assets"]
    # 三个指数持仓与基准统一用全收益
    for asset, col, tr, pv, diff in [
        ("hs300", "H00300_total_return", -13.04, -24.89, 11.85),
        ("zz1000", "H00852_total_return", -3.58, -9.8, 6.22),
        ("hongli", "H00922_total_return", 62.26, 20.67, 41.59),
    ]:
        assert a[asset]["return_basis"] == "total_return"
        assert a[asset]["used_return_col"] == col
        assert a[asset]["total_return_pct"] == pytest.approx(tr, abs=0.01)
        assert a[asset]["price_return_pct"] == pytest.approx(pv, abs=0.01)
        assert a[asset]["total_minus_price_pp"] == pytest.approx(diff, abs=0.01)
        assert a[asset]["understates_return"] is False
    # 成长/周期无全收益序列 -> 价格指数，必须显式标注“不含分红、收益被低估”，差额查不到
    for asset in ("growth", "cycle"):
        assert a[asset]["return_basis"] == "price_index"
        assert a[asset]["understates_return"] is True
        assert a[asset]["warning"] == "不含分红、收益被低估"
        assert a[asset]["total_return_pct"] is None
        assert a[asset]["price_return_pct"] is not None
        assert a[asset]["total_minus_price_pp"] is None
        assert a[asset]["diff_status"] == "查不到"
    # 国债为合成总回报
    assert a["bond"]["return_basis"] == "synthetic_total_return"
    assert a["bond"]["total_return_pct"] == pytest.approx(32.79, abs=0.02)
    # 基准口径：H00300/H00922 全收益；H00985 查不到且当前基准配置未使用
    b = rep["benchmarks"]
    assert b["H00300"]["used_basis"] == "total_return"
    assert b["H00922"]["used_basis"] == "total_return"
    assert b["H00985"]["status"] == "查不到"
    assert b["H00985"]["total_return_available"] is None


def test_data_gaps_explicit_understatement_warning(data):
    warnings = [g for g in data.data_gaps if "不含分红、收益被低估" in g["status"]]
    assert {g["item"].split("收益口径")[0] for g in warnings} == {"成长", "周期"}
    assert any("H00300" in g["item"] and "全收益" in g["status"] for g in data.data_gaps)
    assert any("H00985" in g["item"] and g["status"] == "查不到" for g in data.data_gaps)
    # data_notes 也保留口径审计
    assert data.data_notes["return_basis"]["warning_phrase"] == "不含分红、收益被低估"
    assert data.data_notes["return_basis"]["assets"]["growth"]["warning"] == "不含分红、收益被低估"


def test_a_leg_uses_total_return_for_available_asset(data):
    # 持仓成交/净值用 levels；hs300 levels 即 H00300_total_return
    leg = ALeg(data, start_date="2021-01-04", initial_budget=50_000_000.0,
               initial_build_date=None)
    day = "2026-12-22"
    assert leg._price("hs300", day) == data.levels["hs300"][day]
    assert leg._price("hs300", day) == data.levels["hs300"].get(day)
    assert data.levels["hs300"][day] != data.prices["hs300"][day]
