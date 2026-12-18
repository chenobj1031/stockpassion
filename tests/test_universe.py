"""股票池快照与试跑名单选法测试（使用真实快照与真实抓取样本）。"""

from __future__ import annotations

import datetime as dt
from collections import Counter

import pytest

from stockpassion.pilot import parse_pilot_stocks
from stockpassion.sources import ths
from stockpassion.sources.base import SourceError
from stockpassion.universe import (
    BOARDS,
    DEFAULT_QUOTAS,
    DEFAULT_SEED,
    TIERS,
    SelectionAborted,
    SelectionError,
    UniverseEntry,
    UniverseError,
    assign_tiers,
    board_counts,
    classify_board,
    fetch_universe,
    load_snapshot,
    parse_sina_rows,
    save_snapshot,
    select_pilot,
    selection_hash,
    standard_code,
    summarize_selection,
)

BARS_STUB = [object()]  # 选样只关心非空，不读行情内容


@pytest.fixture(scope="session")
def universe(universe_snapshot_path):
    return load_snapshot(universe_snapshot_path)


def test_snapshot_counts_and_meta(universe, universe_meta):
    assert len(universe) == 5582
    assert board_counts(universe) == {
        "沪主板": 1700,
        "深主板": 1494,
        "创业板": 1411,
        "科创板": 617,
        "北交所": 360,
    }
    assert universe_meta["count"] == 5582
    assert universe_meta["board_counts"] == board_counts(universe)
    assert universe_meta["source"]["name"] == "sina_market_center"
    assert all(entry.mktcap_wan > 0 for entry in universe)
    symbols = [entry.symbol for entry in universe]
    assert len(symbols) == len(set(symbols))


def test_default_quotas_sum_to_50():
    total = sum(sum(tiers.values()) for tiers in DEFAULT_QUOTAS.values())
    assert total == 50
    assert set(DEFAULT_QUOTAS) == set(BOARDS)


@pytest.mark.parametrize(
    ("symbol", "expected"),
    [
        ("sh600000", "沪主板"),
        ("sh601318", "沪主板"),
        ("sh688981", "科创板"),
        ("sh689009", "科创板"),
        ("sz000001", "深主板"),
        ("sz002594", "深主板"),
        ("sz300750", "创业板"),
        ("sz301006", "创业板"),
        ("bj920000", "北交所"),
    ],
)
def test_classify_board(symbol, expected):
    assert classify_board(symbol) == expected


def test_classify_board_rejects_unknown():
    with pytest.raises(UniverseError):
        classify_board("hk00700")


def test_standard_code():
    assert standard_code("sh600000") == "600000.SH"
    assert standard_code("sz300750") == "300750.SZ"
    assert standard_code("bj920000") == "920000.BJ"


def test_parse_sina_rows_real_page(sina_page1_payload):
    assert len(sina_page1_payload) == 100
    entries = parse_sina_rows(sina_page1_payload)
    assert len(entries) == 100
    first = entries[0]
    assert first.symbol == "bj920000"
    assert first.code == "920000"
    assert first.name == "安徽凤凰"
    assert first.board == "北交所"
    assert first.mktcap_wan == pytest.approx(88104.48)


@pytest.mark.parametrize(
    "bad_rows",
    [
        "not a list",
        [{"symbol": "sh600000", "code": "600000", "name": "x"}],  # 缺 mktcap
        [{"symbol": "sh600000", "code": "600000", "name": "x", "mktcap": 0}],
        [{"symbol": "sh600000", "code": "600000", "name": "x", "mktcap": "abc"}],
    ],
)
def test_parse_sina_rows_rejects_bad_input(bad_rows):
    with pytest.raises(UniverseError):
        parse_sina_rows(bad_rows)


def test_fetch_universe_stops_at_declared_count(sina_page1_payload):
    calls: list[str] = []
    rows = sina_page1_payload[:2]

    def fake_fetch(url: str) -> str:
        calls.append(url)
        if "getHQNodeStockCount" in url:
            return '"2"'
        if "page=1&" in url:
            import json

            return json.dumps(rows, ensure_ascii=False)
        return "[]"

    entries = fetch_universe(fake_fetch)
    assert len(entries) == 2
    assert len(calls) == 2  # 总数 + 第 1 页


def test_fetch_universe_incomplete_snapshot_raises(sina_page1_payload):
    import json

    def fake_fetch(url: str) -> str:
        if "getHQNodeStockCount" in url:
            return '"9999"'
        if "page=1&" in url:
            return json.dumps(sina_page1_payload[:2], ensure_ascii=False)
        return "[]"

    with pytest.raises(UniverseError) as excinfo:
        fetch_universe(fake_fetch)
    assert "快照不完整" in str(excinfo.value)


def test_assign_tiers_partitions_board(universe):
    for board in BOARDS:
        entries = [e for e in universe if e.board == board]
        tiers = assign_tiers(entries)
        total = sum(len(v) for v in tiers.values())
        assert total == len(entries)
        n = len(entries)
        assert len(tiers["low"]) == n // 3
        assert len(tiers["mid"]) == (2 * n) // 3 - n // 3
        assert len(tiers["high"]) == n - (2 * n) // 3
        low_max = max(e.mktcap_wan for e in tiers["low"])
        mid_min = min(e.mktcap_wan for e in tiers["mid"])
        mid_max = max(e.mktcap_wan for e in tiers["mid"])
        high_min = min(e.mktcap_wan for e in tiers["high"])
        assert low_max <= mid_min
        assert mid_max <= high_min


def test_selection_hash_deterministic_and_seed_sensitive():
    a = selection_hash(DEFAULT_SEED, "sh600000")
    b = selection_hash(DEFAULT_SEED, "sh600000")
    c = selection_hash("other-seed", "sh600000")
    assert a == b
    assert a != c
    assert len(a) == 64


def test_select_pilot_is_deterministic_with_quotas(universe):
    def probe(entry):
        return BARS_STUB

    first = select_pilot(universe, probe)
    second = select_pilot(universe, probe)

    assert [s.code for s in first.stocks] == [s.code for s in second.stocks]
    assert len(first.stocks) == 50
    assert len({s.code for s in first.stocks}) == 50
    assert first.probed == 50
    assert first.skips == []
    assert first.excluded_not_in_scope == 360  # 北交所被剔除

    summary = summarize_selection(first.stocks)
    assert summary["by_board"] == {"沪主板": 15, "深主板": 13, "创业板": 12, "科创板": 10}
    assert summary["by_board_tier"]["沪主板"] == {"低市值": 5, "中市值": 5, "高市值": 5}
    assert summary["by_board_tier"]["深主板"] == {"低市值": 5, "中市值": 4, "高市值": 4}
    assert summary["by_board_tier"]["创业板"] == {"低市值": 4, "中市值": 4, "高市值": 4}
    assert summary["by_board_tier"]["科创板"] == {"低市值": 4, "中市值": 3, "高市值": 3}

    prefixes = summary["by_board_prefix"]
    assert {"600", "601", "603", "605"} <= set(prefixes["沪主板"])
    assert {"000", "001", "002", "003"} <= set(prefixes["深主板"])
    assert {"300", "301"} <= set(prefixes["创业板"])
    assert {"688"} <= set(prefixes["科创板"])


def test_committed_pilot_list_is_reproducible(universe, pilot_payload):
    """固定名单 + 记录在案的跳过清单，重跑选样算法应得到完全相同的 50 只。"""
    committed = parse_pilot_stocks(pilot_payload)
    skip_codes = {skip["code"] for skip in pilot_payload["skips"]}

    def probe(entry):
        if standard_code(entry.symbol) in skip_codes:
            return []
        return BARS_STUB

    result = select_pilot(
        universe,
        probe,
        seed=pilot_payload["seed"],
        quotas=pilot_payload["rules"]["quotas"],
    )
    assert [s.code for s in result.stocks] == [s.code for s in committed]
    assert [s.selection_hash for s in result.stocks] == [s.selection_hash for s in committed]
    assert {skip["code"] for skip in result.skips} == skip_codes
    assert result.probed == 52
    assert len(result.skips) == 2


def _small_universe():
    # 沪主板 9 只（三档各 3 只），覆盖 4 个前缀
    codes = ["600001", "601001", "603001", "605001", "600002", "601002", "603002", "605002", "600003"]
    return [
        UniverseEntry(
            symbol=f"sh{code}",
            code=code,
            name=f"测试{code}",
            board="沪主板",
            mktcap_wan=float((i + 1) * 100),
        )
        for i, code in enumerate(codes)
    ]


def test_select_pilot_skips_empty_and_fills_quota():
    universe = _small_universe()
    calls = {"n": 0}

    def probe(entry):
        calls["n"] += 1
        if calls["n"] == 1:
            return []  # 第一只无 2024 数据
        return BARS_STUB

    quotas = {"沪主板": {"low": 1, "mid": 1, "high": 1}}
    result = select_pilot(universe, probe, quotas=quotas)

    assert len(result.stocks) == 3
    assert result.probed == 4
    assert len(result.skips) == 1
    skip = result.skips[0]
    assert skip["reason"].startswith("2024 年无日线")
    assert skip["board"] == "沪主板"
    assert skip["tier"] == "低市值"


def test_select_pilot_source_error_is_recorded_as_skip():
    universe = _small_universe()
    calls = {"n": 0}

    def probe(entry):
        calls["n"] += 1
        if calls["n"] == 1:
            raise SourceError("字段错位")
        return BARS_STUB

    result = select_pilot(universe, probe, quotas={"沪主板": {"low": 1, "mid": 0, "high": 0}})
    assert len(result.stocks) == 1
    assert len(result.skips) == 1
    assert "来源数据异常" in result.skips[0]["reason"]


def test_select_pilot_aborts_when_too_many_skips():
    universe = _small_universe()
    with pytest.raises(SelectionAborted) as excinfo:
        select_pilot(
            universe,
            lambda entry: [],
            quotas={"沪主板": {"low": 1, "mid": 1, "high": 1}},
            max_skips=1,
            max_consecutive_skips=10,
        )
    assert "停止条件" in str(excinfo.value)


def test_select_pilot_candidate_exhausted_raises():
    universe = _small_universe()
    with pytest.raises(SelectionError) as excinfo:
        select_pilot(
            universe,
            lambda entry: [],
            quotas={"沪主板": {"low": 5, "mid": 0, "high": 0}},
            max_skips=100,
            max_consecutive_skips=100,
        )
    assert "候选耗尽" in str(excinfo.value)


def test_snapshot_roundtrip(tmp_path, universe):
    subset = universe[:20]
    target = tmp_path / "snap.csv"
    save_snapshot(subset, target)
    reloaded = load_snapshot(target)
    assert reloaded == subset
