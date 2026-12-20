"""PIT 300 只样本选样测试：只读 ≤2021-01-04 数据，2026 市值替换必须改变结果。"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

import pytest

from stockpassion.value_pilot import collect

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "pilot" / "universe_20210104.csv"
SAMPLE = ROOT / "pilot" / "value_pilot300_pit.json"
SNAPSHOT_2026 = ROOT / "data" / "universe_snapshot_20261220.csv"
SELECT_SCRIPT = ROOT / "scripts" / "build_value_pilot300_pit.py"

import sys
sys.path.insert(0, str(ROOT / "scripts"))
import build_value_pilot300_pit as pit_select  # noqa: E402


def load_snapshot() -> list[dict]:
    with SNAPSHOT.open(encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def frozen_sample() -> dict:
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


def test_pit_snapshot_only_2021_01_04_fields():
    rows = load_snapshot()
    assert len(rows) == 4140
    assert {r["trade_date"] for r in rows} == {"2021-01-04"}
    fields = list(rows[0].keys())
    assert fields == [
        "code", "board", "trade_date", "close_20210104",
        "total_shares_20210104", "mktcap_20210104", "mktcap_source",
    ]
    assert not any(k in fields for k in ("delist_date", "status", "name", "mktcap_2026"))
    assert all(float(r["mktcap_20210104"]) > 0 for r in rows)
    assert all(r["board"] in ("沪主板", "深主板", "创业板", "科创板") for r in rows)


def test_pit_sample_frozen_300_and_no_future_fields():
    sample = frozen_sample()
    assert sample["frozen_before_fetch"] is True
    assert sample["as_of"] == "2021-01-04"
    assert sample["seed"] == 20210104
    assert sample["selection_input"]["trade_date_max"] == "2021-01-04"
    assert sample["selection_input"]["sha256"] == hashlib.sha256(SNAPSHOT.read_bytes()).hexdigest()
    stocks = sample["stocks"]
    assert len(stocks) == 300
    assert len({s["code"] for s in stocks}) == 300
    assert sample["counts"]["board"] == {"沪主板": 114, "深主板": 105, "创业板": 65, "科创板": 16}
    assert sum(sample["counts"]["market_cap_bucket"].values()) == 300
    for s in stocks:
        # 选样结果不携带未来退市/ST/名称/收益字段，无法用 2026 状态做剔除
        assert not ({"delist_date", "status", "name", "mktcap_2026", "return"} & set(s.keys()))
        assert s["mktcap_20210104"] > 0
        assert s["board"] in ("沪主板", "深主板", "创业板", "科创板")


def test_selection_matches_frozen_sample_and_reads_only_2021_data():
    rows = load_snapshot()
    selected = pit_select.select_sample(rows)
    codes = sorted(s["code"] for s in selected)
    frozen = sorted(s["code"] for s in frozen_sample()["stocks"])
    assert codes == frozen
    # 选样脚本只读 2021-01-04 快照；select_sample 函数体内不出现未来字段/文件
    import inspect
    source = SELECT_SCRIPT.read_text(encoding="utf-8")
    assert "universe_snapshot_20261220" not in source
    assert "risk_status" not in source
    assert "sqlite3" not in source
    func_src = inspect.getsource(pit_select.select_sample)
    for forbidden in ("delist_date", "risk_status", "2026", "pit.db", "universe_snapshot"):
        assert forbidden not in func_src
    # 传入未来日期必须报错
    future_rows = [dict(r) for r in rows[:5]]
    future_rows[0]["trade_date"] = "2026-12-20"
    with pytest.raises(ValueError, match="未来日期"):
        pit_select.select_sample(future_rows)


def test_replacing_2021_mktcap_with_2026_mktcap_changes_selection():
    rows = load_snapshot()
    frozen = sorted(s["code"] for s in frozen_sample()["stocks"])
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
    selected = pit_select.select_sample(replaced)
    codes = sorted(s["code"] for s in selected)
    # 把 2021 市值换成 2026 市值后，分层结果必须改变（若测试仍绿说明选样没用市值/用了错误数据）
    assert codes != frozen


def test_enrich_sample_with_life_reads_pit_metadata(tmp_path):
    sample = {"stocks": [{"code": "000001.SZ", "board": "深主板"}]}
    pit = tmp_path / "pit.db"
    import sqlite3
    conn = sqlite3.connect(pit)
    conn.execute(
        "CREATE TABLE stock_life (code TEXT PRIMARY KEY, list_date TEXT, delist_date TEXT, board TEXT, status TEXT)")
    conn.execute(
        "INSERT INTO stock_life VALUES ('000001','1991-04-03',NULL,'深主板','listed')")
    conn.commit()
    conn.close()
    enriched = collect.enrich_sample_with_life(sample, pit)
    item = enriched["stocks"][0]
    assert item["list_date"] == "1991-04-03"
    assert item["delist_date"] is None
    assert item["status"] == "listed"
