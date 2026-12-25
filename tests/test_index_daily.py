# -*- coding: utf-8 -*-
"""指数日线日更测试：真实抓取样本解析 + 回填公式/幂等/失败不写。"""

from __future__ import annotations

import csv
import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import index_daily as ID  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "index_daily"
PREV = "2026-12-22"
DAY = "2026-12-23"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_parse_real_csindex_payload():
    payload = json.loads((FIX / "csindex_H00300_20261215_20261224.json").read_text(encoding="utf-8"))
    closes = ID.parse_csindex_perf(payload, "H00300")
    assert closes["2026-12-22"] == pytest.approx(5969.06)
    assert closes["2026-12-23"] == pytest.approx(5928.25)
    assert closes["2026-12-24"] == pytest.approx(5928.32)


def test_parse_real_sina_and_yield_payloads():
    sina_payload = json.loads((FIX / "sina_399673_20261224.json").read_text(encoding="utf-8"))
    sina = ID.parse_sina_kline(sina_payload)
    assert sina["2026-12-24"] == pytest.approx(2178.449)
    assert sina["2026-12-23"] == pytest.approx(2172.789)

    yield_payload = json.loads((FIX / "eastmoney_yield_20261224.json").read_text(encoding="utf-8"))
    yld = ID.parse_eastmoney_yield(yield_payload)
    assert yld["2026-12-24"] == pytest.approx(1.5367)
    assert yld["2026-12-23"] == pytest.approx(1.5211)


def _write_mini_files(tmp_path: Path) -> tuple[Path, Path]:
    levels = tmp_path / "raw_levels.csv"
    prev_row = {
        "date": PREV,
        "H00300_total_return": "1000.0", "000300_price": "900.0",
        "H00852_total_return": "1100.0", "000852_price": "950.0",
        "H00922_total_return": "1200.0", "000922_price": "980.0",
        "399673_price": "2000.0", "000688_price": "1000.0",
        "growth_composite_price": "1500.0",
        "000820_price": "500.0", "000819_price": "600.0",
        "000813_price": "700.0", "930606_price": "800.0",
        "period_composite_price": "1600.0", "bond_synthetic_tr": "2500.0",
    }
    with levels.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=ID.RAW_LEVELS_HEADER, lineterminator="\n")
        w.writeheader(); w.writerow(prev_row)
    yld = tmp_path / "raw_yield_10y.csv"
    yld.write_text(f"date,china_10y_yield_pct\n{PREV},1.5\n", encoding="utf-8")
    return levels, yld


def _bundle() -> dict:
    csindex = {
        "H00300": {PREV: 1000.0, DAY: 1010.0},
        "000300": {PREV: 900.0, DAY: 909.0},
        "H00852": {PREV: 1100.0, DAY: 1111.0},
        "000852": {PREV: 950.0, DAY: 959.5},
        "H00922": {PREV: 1200.0, DAY: 1212.0},
        "000922": {PREV: 980.0, DAY: 989.8},
        "000688": {PREV: 1000.0, DAY: 1010.0},
        "000820": {PREV: 500.0, DAY: 505.0},
        "000819": {PREV: 600.0, DAY: 606.0},
        "000813": {PREV: 700.0, DAY: 707.0},
        "930606": {PREV: 800.0, DAY: 808.0},
    }
    return {
        "ok": True, "errors": [], "csindex": csindex,
        "sina_399673": {PREV: 2000.0, DAY: 2020.0},
        "yield_10y_pct": {PREV: 1.5, DAY: 1.6},
    }


def test_update_raw_levels_computes_row_and_is_idempotent(tmp_path):
    levels, yld = _write_mini_files(tmp_path)
    res = ID.update_raw_levels(DAY, raw_levels_path=levels, raw_yield_path=yld, bundle=_bundle())
    assert res["ok"] is True and res["status"] == "ok" and res["updated"] is True
    assert res["previous_day"] == PREV
    rows = list(csv.DictReader(levels.open(encoding="utf-8")))
    assert [r["date"] for r in rows] == [PREV, DAY]
    new = rows[-1]
    assert float(new["H00300_total_return"]) == pytest.approx(1010.0)
    assert float(new["000852_price"]) == pytest.approx(959.5)
    assert float(new["399673_price"]) == pytest.approx(2020.0)
    # 成长组合：两腿各 +1% -> 前值 ×1.01
    assert float(new["growth_composite_price"]) == pytest.approx(1500.0 * 1.01)
    # 周期组合：4 个指数各 +1% -> 前值 ×1.01
    assert float(new["period_composite_price"]) == pytest.approx(1600.0 * 1.01)
    # 国债合成总回报按历史公式递推
    y0, y1 = 0.015, 0.016
    duration = (1.0 - (1.0 + y0) ** -10) / y0
    expected_bond = 2500.0 * (1.0 + (y0 / 252.0 - duration * (y1 - y0)))
    assert float(new["bond_synthetic_tr"]) == pytest.approx(expected_bond)
    assert yld.read_text(encoding="utf-8").strip().endswith(f"{DAY},1.6")

    h_after_first = (_sha(levels), _sha(yld))
    res2 = ID.update_raw_levels(DAY, raw_levels_path=levels, raw_yield_path=yld, bundle=_bundle())
    assert res2["ok"] is True and res2["status"] == "already_up_to_date"
    assert res2["updated"] is False and res2["raw_levels_changed"] is False
    assert (_sha(levels), _sha(yld)) == h_after_first


def test_update_raw_levels_fetch_failure_does_not_write(tmp_path):
    levels, yld = _write_mini_files(tmp_path)
    before = (_sha(levels), _sha(yld))
    bad_bundle = {"ok": False, "errors": [{"series": "csindex:H00300", "reason": "curl rc=35"}],
                  "csindex": {}, "sina_399673": {}, "yield_10y_pct": {}}
    res = ID.update_raw_levels(DAY, raw_levels_path=levels, raw_yield_path=yld, bundle=bad_bundle)
    assert res["ok"] is False and res["status"] == "failed"
    assert res["failures"][0]["code"] == "index_daily_fetch_failed"
    assert "H00300" in res["failures"][0]["reason"]
    assert (_sha(levels), _sha(yld)) == before


def test_update_raw_levels_refuses_to_skip_missing_middle_day(tmp_path):
    levels, yld = _write_mini_files(tmp_path)
    before = (_sha(levels), _sha(yld))
    bundle = _bundle()
    # 假设目标日 12-24，但 raw_levels 上一行还是 12-22、官网返回里夹着 12-23
    bundle["csindex"]["H00300"] = {PREV: 1000.0, "2026-12-23": 1005.0, "2026-12-24": 1010.0}
    res = ID.update_raw_levels("2026-12-24", raw_levels_path=levels, raw_yield_path=yld, bundle=bundle)
    assert res["ok"] is False
    assert res["failures"][0]["code"] == "index_daily_prev_mismatch"
    assert "不能跳日递推" in res["failures"][0]["reason"]
    assert (_sha(levels), _sha(yld)) == before


def test_update_raw_levels_prev_day_mismatch_refuses_to_write(tmp_path):
    levels, yld = _write_mini_files(tmp_path)
    before = (_sha(levels), _sha(yld))
    bundle = _bundle()
    bundle["csindex"]["H00300"][PREV] = 1001.0  # 与 raw_levels 前值 1000 对不上
    res = ID.update_raw_levels(DAY, raw_levels_path=levels, raw_yield_path=yld, bundle=bundle)
    assert res["ok"] is False
    assert res["failures"][0]["code"] == "index_daily_prev_mismatch"
    assert (_sha(levels), _sha(yld)) == before
