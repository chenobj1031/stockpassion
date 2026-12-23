"""基准归一、v2 失败判据 R2-60/60A/61~64、A 5 年滚动失败判据测试。"""

from __future__ import annotations

import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from paper_trading import config as C  # noqa: E402
from paper_trading.benchmarks import (  # noqa: E402
    compute_metrics, evaluate_a_failure_criteria, evaluate_v2_failure_criteria,
)


def _weekly_dates(start: str, end: str) -> list[str]:
    d = date.fromisoformat(start)
    e = date.fromisoformat(end)
    out = []
    while d <= e:
        out.append(d.isoformat())
        d += timedelta(days=7)
    return out


def _daily_from_curve(dates: list[str], start: str, growth: float,
                      initial: float = 50_000_000.0) -> list[dict]:
    d0 = date.fromisoformat(start)
    rows = []
    prev = initial
    for d in dates:
        years = (date.fromisoformat(d) - d0).days / 365.25
        eq = initial * ((1.0 + growth) ** years)
        rows.append({
            "date": d, "equity": eq, "cash": eq * 0.05, "stock_value": eq * 0.95,
            "daily_return": eq / prev - 1.0 if prev else 0.0,
        })
        prev = eq
    return rows


def _bench(dates: list[str], start: str, growth: float, base: float = 100.0) -> dict[str, float]:
    d0 = date.fromisoformat(start)
    return {
        d: base * ((1.0 + growth) ** ((date.fromisoformat(d) - d0).days / 365.25))
        for d in dates
    }


def test_compute_metrics_basic_and_benchmarks():
    dates = ["2027-01-04", "2028-01-04", "2029-01-04"]
    daily = [
        {"date": "2027-01-04", "equity": 100.0, "stock_value": 80.0},
        {"date": "2028-01-04", "equity": 120.0, "stock_value": 100.0},
        {"date": "2029-01-04", "equity": 110.0, "stock_value": 90.0},
    ]
    m = compute_metrics(
        daily, 100.0,
        benchmark_h00300={"2027-01-04": 100.0, "2028-01-04": 110.0, "2029-01-04": 120.0},
        benchmark_h00922={"2027-01-04": 100.0, "2028-01-04": 120.0, "2029-01-04": 140.0},
    )
    assert m["trading_days"] == 3
    assert m["total_return"] == pytest.approx(0.10)
    assert m["annual_return"] == pytest.approx(1.10 ** 0.5 - 1.0, abs=1e-3)
    assert m["max_drawdown"] == pytest.approx(1 - 110 / 120)
    assert m["avg_stock_position"] == pytest.approx((0.8 + 100 / 120 + 90 / 110) / 3)
    assert m["benchmark_h00300"]["total_return"] == pytest.approx(0.20)
    assert m["benchmark_h00922"]["total_return"] == pytest.approx(0.40)


def test_v2_failure_criteria_all_pass_with_three_3y_segments():
    dates = _weekly_dates("2027-01-04", "2033-01-04")
    daily = _daily_from_curve(dates, "2027-01-04", 0.08)
    h300 = _bench(dates, "2027-01-04", 0.01)
    h922 = _bench(dates, "2027-01-04", 0.02)
    pnl = {f"{i:06d}.SZ": 100.0 for i in range(1, 11)}
    res = evaluate_v2_failure_criteria(daily, 50_000_000.0, h300, h922, pnl)
    by = {it["rule_id"]: it for it in res["items"]}
    assert by["R2-60"]["status"] == "pass"
    assert by["R2-60A"]["status"] == "pass"
    assert by["R2-61"]["status"] == "pass"
    assert by["R2-62"]["status"] == "pass"
    assert by["R2-63"]["status"] == "pass"
    assert by["R2-64"]["status"] == "pass"
    assert res["overall"] == "pass"
    assert res["failed_rules"] == []
    assert len(res["rolling_segments"]) >= 3


def test_v2_failure_criteria_each_fail_rule():
    dates = _weekly_dates("2027-01-04", "2033-01-04")
    daily = _daily_from_curve(dates, "2027-01-04", 0.08)
    h300 = _bench(dates, "2027-01-04", 0.01)
    h922 = _bench(dates, "2027-01-04", 0.02)
    pnl = {f"{i:06d}.SZ": 100.0 for i in range(1, 11)}
    # R2-64：跑不赢 H00922 -> fail
    res = evaluate_v2_failure_criteria(daily, 50_000_000.0, h300,
                                       _bench(dates, "2027-01-04", 0.10), pnl)
    by = {it["rule_id"]: it for it in res["items"]}
    assert by["R2-64"]["status"] == "fail" and by["R2-64"]["failed"] is True
    assert "R2-64" in res["failed_rules"] and res["overall"] == "fail"
    # R2-60：基准差距只有 +2pp < +3pp -> fail
    res2 = evaluate_v2_failure_criteria(daily, 50_000_000.0,
                                        _bench(dates, "2027-01-04", 0.06), h922, pnl)
    by2 = {it["rule_id"]: it for it in res2["items"]}
    assert by2["R2-60"]["status"] == "fail"
    assert res2["overall"] == "fail"
    # R2-61：回撤超 35% -> fail
    daily_dd = [dict(r) for r in daily]
    daily_dd[100]["equity"] = daily_dd[100]["equity"] * 0.6
    res3 = evaluate_v2_failure_criteria(daily_dd, 50_000_000.0, h300, h922, pnl)
    by3 = {it["rule_id"]: it for it in res3["items"]}
    assert by3["R2-61"]["status"] == "fail"
    # R2-62：日均股票仓位 <80% -> fail
    daily_pos = [dict(r, stock_value=r["equity"] * 0.5) for r in daily]
    res4 = evaluate_v2_failure_criteria(daily_pos, 50_000_000.0, h300, h922, pnl)
    by4 = {it["rule_id"]: it for it in res4["items"]}
    assert by4["R2-62"]["status"] == "fail"
    # R2-63：单只贡献 >50% -> fail
    pnl_bad = {"000001.SZ": 900.0, **{f"{i:06d}.SZ": 10.0 for i in range(2, 11)}}
    res5 = evaluate_v2_failure_criteria(daily, 50_000_000.0, h300, h922, pnl_bad)
    by5 = {it["rule_id"]: it for it in res5["items"]}
    assert by5["R2-63"]["status"] == "fail"


def test_v2_failure_criteria_short_history_is_insufficient_not_fail():
    dates = _weekly_dates("2027-01-04", "2027-12-27")
    daily = _daily_from_curve(dates, "2027-01-04", 0.08)
    h300 = _bench(dates, "2027-01-04", 0.01)
    h922 = _bench(dates, "2027-01-04", 0.02)
    res = evaluate_v2_failure_criteria(daily, 50_000_000.0, h300, h922, {})
    by = {it["rule_id"]: it for it in res["items"]}
    assert by["R2-60"]["status"] == "insufficient_data"
    for rid in ("R2-60A", "R2-61", "R2-62", "R2-64"):
        assert by[rid]["status"] == "observing"
        assert by[rid]["failed"] is None
    assert res["overall"] == "insufficient_data"
    assert res["failed_rules"] == []
    # 完全无交易日
    empty = evaluate_v2_failure_criteria([], 50_000_000.0, {}, {})
    assert all(it["status"] == "insufficient_data" for it in empty["items"])
    assert empty["overall"] == "insufficient_data"


def _month_ends(n: int) -> list[str]:
    out = []
    y, m = 2027, 1
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}-28")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def test_a_failure_criterion_5y_rolling_only_judges_fail():
    dates = _month_ends(61)
    # A 5%/yr 跑输 H00300 8%/yr -> fail
    daily_fail = []
    bench = {}
    for i, d in enumerate(dates):
        daily_fail.append({"date": d, "a_budget": 50_000_000.0 * (1.05 ** (i / 12))})
        bench[d] = 100.0 * (1.08 ** (i / 12))
    res = evaluate_a_failure_criteria(daily_fail, bench)
    assert res["overall"] == "fail"
    assert res["n_windows"] == 1 and res["fail_count"] == 1
    assert res["windows"][0]["verdict"] == "fail"
    assert "跑输" in res["overall_label"]

    # A 9%/yr 跑赢 -> 只判“未触发失败”，不宣布成功
    daily_ok = [{"date": d, "a_budget": 50_000_000.0 * (1.09 ** (i / 12))}
                for i, d in enumerate(dates)]
    res2 = evaluate_a_failure_criteria(daily_ok, bench)
    assert res2["overall"] == "not_failed"
    assert "不判成功" in res2["overall_label"]

    # 不足 60 个月 -> 样本不足，不能判
    res3 = evaluate_a_failure_criteria(daily_fail[:30], bench)
    assert res3["overall"] == "insufficient_data"
    assert res3["n_windows"] == 0
    # 无数据
    assert evaluate_a_failure_criteria([], bench)["overall"] == "insufficient_data"


def test_config_constants_match_frozen_values():
    assert C.TOTAL_CAPITAL == 100_000_000.0
    assert C.V2_LEG_CAPITAL == 50_000_000.0
    assert C.A_LEG_BUDGET == 50_000_000.0
    assert C.A_FULL_SEAT_TARGET == 12_500_000.0
    assert C.START_DATE == "2026-12-24"
    assert C.INITIAL_BUILD_DATE == "2026-12-24"
    assert C.V2_FIRST_REBALANCE_DATE == "2026-12-31"
    assert C.A_FIRST_EVAL_DATE == "2027-01-04"
    assert (C.A_COMMISSION_RATE, C.A_COMMISSION_MIN, C.A_STAMP_DUTY_RATE, C.A_TRANSFER_FEE_RATE, C.A_SLIPPAGE, C.A_CASH_YIELD) == (0.0003, 5.0, 0.0, 0.0, 0.0, 0.0)
    assert C.A_CUM_SEAT_WEIGHT_OF_A_BUDGET == {0: 0.0, 1: 0.10, 2: 0.175, 3: 0.25}
    assert C.V2_BENCHMARKS == ("H00300", "H00922")
    assert C.A_BENCHMARKS == ("H00300",)
