"""1,000 只 PIT 样本测试：fallback 公告日过滤、2021 快照冻结、2026 市值替换变红。"""

from __future__ import annotations

import csv
import hashlib
import inspect
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_value_pilot300_pit as sel300  # noqa: E402
import build_universe_20210104 as univ  # noqa: E402

SNAPSHOT_V2 = ROOT / "pilot" / "universe_20210104_v2.csv"
SAMPLE_1000 = ROOT / "pilot" / "value_pilot1000_pit.json"
SAMPLE_300 = ROOT / "pilot" / "value_pilot300_pit.json"
SNAPSHOT_2026 = ROOT / "data" / "universe_snapshot_20261220.csv"
SELECT_SCRIPT = ROOT / "scripts" / "build_value_pilot300_pit.py"
SELECT_1000_SCRIPT = ROOT / "scripts" / "build_value_pilot1000_pit.py"


def load_snapshot_v2() -> list[dict]:
    with SNAPSHOT_V2.open(encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def sample_1000() -> dict:
    return json.loads(SAMPLE_1000.read_text(encoding="utf-8"))


def test_fallback_equity_requires_notice_and_end_le_asof():
    rows = [
        # 股本变动结束日更晚，但公告日晚于基准日 2021-01-04 -> 不可用
        {"END_DATE": "2020-12-31", "NOTICE_DATE": "2021-04-30", "TOTAL_SHARES": 200},
        {"END_DATE": "2020-09-30", "NOTICE_DATE": "2020-10-10", "TOTAL_SHARES": 100},
    ]
    shares, end_date, notice_date = univ.pick_equity_row(rows, as_of="2021-01-04")
    assert (shares, end_date, notice_date) == (100.0, "2020-09-30", "2020-10-10")

    # 把唯一可用行的 NOTICE_DATE 改到 2021-01-05 -> 不能使用
    rows[1]["NOTICE_DATE"] = "2021-01-05"
    assert univ.pick_equity_row(rows, as_of="2021-01-04") == (None, None, None)

    # 边界：NOTICE_DATE=2021-01-04 且 END_DATE=2021-01-04 可用
    rows[1]["NOTICE_DATE"] = "2021-01-04"
    rows[1]["END_DATE"] = "2021-01-04"
    assert univ.pick_equity_row(rows, as_of="2021-01-04") == (100.0, "2021-01-04", "2021-01-04")


def test_snapshot_v2_fallback_dates_not_after_asof():
    rows = load_snapshot_v2()
    assert len(rows) == 4140
    assert {r["trade_date"] for r in rows} == {"2021-01-04"}
    fallback = [r for r in rows if "tencent" in r["mktcap_source"]]
    assert len(fallback) == 190
    for r in fallback:
        assert r["share_notice_date"] and r["share_notice_date"] <= "2021-01-04"
        assert r["share_end_date"] and r["share_end_date"] <= "2021-01-04"
        assert r["share_notice_date"] in r["mktcap_source"]
        assert r["share_end_date"] in r["mktcap_source"]
    # 000671 的 2020-12-31 股本公告日 2021-04-29 晚于基准日，必须回退到 2020-12-15/公告 2020-12-22
    row_000671 = next(r for r in rows if r["code"] == "000671")
    assert row_000671["share_end_date"] == "2020-12-15"
    assert row_000671["share_notice_date"] == "2020-12-22"


def test_pilot1000_sample_frozen_and_no_future_fields():
    sample = sample_1000()
    assert sample["frozen_before_fetch"] is True
    assert sample["as_of"] == "2021-01-04"
    assert sample["seed"] == 20210104
    assert sample["selection_input"]["trade_date_max"] == "2021-01-04"
    assert sample["selection_input"]["sha256"] == hashlib.sha256(SNAPSHOT_V2.read_bytes()).hexdigest()
    stocks = sample["stocks"]
    assert len(stocks) == 1000
    assert len({s["code"] for s in stocks}) == 1000
    assert sample["counts"]["board"] == {"创业板": 215, "沪主板": 382, "深主板": 351, "科创板": 52}
    assert sum(sample["counts"]["market_cap_bucket"].values()) == 1000
    for s in stocks:
        assert not ({"delist_date", "status", "name", "mktcap_2026", "return"} & set(s.keys()))
        assert s["mktcap_20210104"] > 0
        assert s["board"] in ("沪主板", "深主板", "创业板", "科创板")


def test_pilot1000_selection_matches_frozen_and_reads_only_2021_data():
    rows = load_snapshot_v2()
    selected = sel300.select_sample(rows, seed=20210104, total=1000)
    codes = sorted(s["code"] for s in selected)
    frozen = sorted(s["code"] for s in sample_1000()["stocks"])
    assert codes == frozen
    source = SELECT_SCRIPT.read_text(encoding="utf-8")
    assert "universe_snapshot_20261220" not in source
    assert "risk_status" not in source
    assert "sqlite3" not in source
    func_src = inspect.getsource(sel300.select_sample)
    for forbidden in ("delist_date", "risk_status", "2026", "pit.db", "universe_snapshot"):
        assert forbidden not in func_src
    script_1000 = SELECT_1000_SCRIPT.read_text(encoding="utf-8")
    assert "universe_snapshot_20261220" not in script_1000
    assert "sqlite3" not in script_1000
    future_rows = [dict(r) for r in rows[:5]]
    future_rows[0]["trade_date"] = "2026-12-20"
    with pytest.raises(ValueError, match="未来日期"):
        sel300.select_sample(future_rows, seed=20210104, total=1000)


def test_replacing_2021_mktcap_with_2026_mktcap_changes_1000_selection():
    rows = load_snapshot_v2()
    frozen = sorted(s["code"] for s in sample_1000()["stocks"])
    snap_2026 = {}
    with SNAPSHOT_2026.open(encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            if r.get("mktcap_wan"):
                snap_2026[r["code"]] = float(r["mktcap_wan"]) * 10000.0
    replaced = []
    replaced_n = 0
    for r in rows:
        row = dict(r)
        if row["code"] in snap_2026:
            row["mktcap_20210104"] = snap_2026[row["code"]]
            replaced_n += 1
        replaced.append(row)
    assert replaced_n > 3800
    selected = sel300.select_sample(replaced, seed=20210104, total=1000)
    codes = sorted(s["code"] for s in selected)
    assert codes != frozen


def test_pilot1000_overlaps_old_300_and_keeps_later_events_naturally():
    old_codes = {s["code"] for s in json.loads(SAMPLE_300.read_text(encoding="utf-8"))["stocks"]}
    new_codes = {s["code"] for s in sample_1000()["stocks"]}
    assert len(old_codes & new_codes) == 100
    # 选样结果不含退市/ST 字段，后来退市/ST 不可能在选样阶段被剔除
    for s in sample_1000()["stocks"]:
        assert "status" not in s and "delist_date" not in s
