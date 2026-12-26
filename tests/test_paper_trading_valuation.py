"""模拟盘持仓每日收盘价重估（mark-to-market）测试。

覆盖验收要求：
1. “旧账本 + 新收盘价”：持仓数量不变、无新成交、市值/净值按新收盘价变化，
   差额可由个股（及 A 腿品种）价格变动合计解释；
2. “某只缺当日收盘价”：该只标查不到、不入市值，按不能判闸门记录原因码与缺失日期，
   其他持仓照常重估，页面与账本给出缺口只数；
3. 非交易日：回退到最近交易日收盘，记录下一交易日，不用当天没有的价格硬算；
4. 幂等重复执行不重复写账本、不改历史 daily/成交/现金/成本。
"""

from __future__ import annotations

import csv
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from paper_trading import config as C  # noqa: E402
from paper_trading import valuation as PV  # noqa: E402
from paper_trading.store import load_state, save_state  # noqa: E402
from stockpassion import judgment_gate as JG  # noqa: E402


def _make_raw_db(path: Path, rows: list[tuple[str, str, float | None]]) -> None:
    conn = sqlite3.connect(path)
    conn.executescript("""
    CREATE TABLE raw_bars (
        code TEXT NOT NULL, trade_date TEXT NOT NULL,
        open REAL, high REAL, low REAL, close REAL,
        volume INTEGER, amount REAL, source TEXT NOT NULL,
        PRIMARY KEY (code, trade_date)
    );
    """)
    conn.executemany(
        "INSERT INTO raw_bars(code, trade_date, open, high, low, close, volume, amount, source) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        [(code, day, close, close, close, close, 1000, 10000.0, "test")
         for code, day, close in rows],
    )
    conn.commit()
    conn.close()


def _make_raw_levels(raw_dir: Path, rows: list[tuple[str, float, float]]) -> None:
    raw_dir.mkdir(parents=True, exist_ok=True)
    header = [
        "date", "H00300_total_return", "000300_price", "H00852_total_return", "000852_price",
        "H00922_total_return", "000922_price", "399673_price", "000688_price",
        "growth_composite_price", "000820_price", "000819_price", "000813_price", "930606_price",
        "period_composite_price", "bond_synthetic_tr",
    ]
    with (raw_dir / "raw_levels.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        for day, h00300, _growth in rows:
            w.writerow([day, h00300, 1000.0, 1000.0, 1000.0, 1000.0, 1000.0, 1000.0,
                        1000.0, 1000.0, 1000.0, 1000.0, 1000.0, 1000.0, 1000.0, 1000.0])


def _old_state(*, with_a: bool = False) -> dict:
    v2_positions = [
        {"code": "000001.SZ", "name": "甲股票", "industry": "行业A", "shares": 1000,
         "last_price": 10.0, "price": 10.0, "market_value": 10000.0, "mv": 10000.0,
         "weight": 0.001, "target_weight": 0.001, "avg_cost": 9.0},
        {"code": "000002.SZ", "name": "乙股票", "industry": "行业B", "shares": 2000,
         "last_price": 20.0, "price": 20.0, "market_value": 40000.0, "mv": 40000.0,
         "weight": 0.004, "target_weight": 0.001, "avg_cost": 18.0},
    ]
    a_positions = []
    a_leg_value = 0.0
    a_nav = 50_000_000.0
    if with_a:
        a_positions = [{
            "asset": "hs300", "name": "沪深300", "units": 100000.0,
            "cost_total": 9_900_000.0, "avg_cost": 99.0,
            "market_value": 10_000_000.0, "mv": 10_000_000.0, "weight": 0.2,
        }]
        a_leg_value = 10_000_000.0
        a_nav = 50_000_000.0
    daily_row = {
        "date": "2026-12-24", "data_as_of": "2026-12-24", "signal_date": "2026-12-23",
        "v2": {
            "cash": 1000.0, "positions_value": 50000.0, "stock_value": 50000.0,
            "total_nav": 51000.0, "equity": 51000.0, "holdings": 2,
            "cumulative_return_pct": 2.0, "total_return_pct": 2.0,
            "positions": v2_positions, "benchmarks": {},
            "trades": [{"date": "2026-12-24", "code": "000001.SZ", "side": "buy",
                        "shares": 1000, "price": 10.0}],
        },
        "a": {
            "tier": 0, "a_budget": a_nav, "a_budget_cash": 50_000_000.0 - a_leg_value,
            "a_cash": 50_000_000.0 - a_leg_value, "a_leg_value": a_leg_value,
            "a_leg": a_leg_value, "a_budget_nav": a_nav, "total_nav": a_nav,
            "cumulative_return_pct": 0.0, "budget_return_pct": 0.0,
            "positions": a_positions, "trades": [], "benchmarks": {},
        },
        "combined": {
            "total_capital": 100_000_000.0,
            "total_positions_value": 50000.0 + a_leg_value,
            "total_cash": 50001_000.0 - a_leg_value,
            "total_nav": (50000.0 + a_leg_value) + (50001_000.0 - a_leg_value),
            "cumulative_return_pct": 0.0,
        },
    }
    return {
        "snapshot_type": "start", "snapshot_date": "2026-12-24",
        "total_capital": 100_000_000.0,
        "v2_leg": {"initial_cash": 50_000_000.0, "cash": 1000.0, "positions": {}},
        "a_leg": {"a_budget": 50_000_000.0, "a_budget_cash": 50_000_000.0 - a_leg_value,
                  "a_leg_value": a_leg_value, "tier": 0, "positions": a_positions},
        "data_as_of": "2026-12-24", "snapshot_date": "2026-12-24",
        "initial_build": {
            "date": "2026-12-24", "signal_date": "2026-12-23",
            "v2": {"trades": [{"date": "2026-12-24", "code": "000001.SZ", "side": "buy",
                               "shares": 1000, "price": 10.0}]},
            "a": {"trades": []},
        },
        "daily": [daily_row],
        "journal": [{"date": "2026-12-24", "leg": "v2", "action": "v2_initial_build",
                     "trades_executed": 1, "real_orders": 0}],
        "combined": {
            "total_capital": 100_000_000.0,
            "total_positions_value": 50000.0 + a_leg_value,
            "total_cash": 50001_000.0 - a_leg_value,
            "total_nav": (50000.0 + a_leg_value) + (50001_000.0 - a_leg_value),
            "cumulative_return_pct": 0.0, "real_orders": 0,
            "legs": [
                {"leg": "v2 进攻腿", "capital": 50_000_000.0, "status": "已初始化建仓",
                 "positions_value": 50000.0, "cash": 1000.0, "nav": 51000.0,
                 "trades": 1, "real_orders": 0, "cumulative_return_pct": 2.0},
                {"leg": "A 50% 防守腿", "capital": 50_000_000.0, "status": "档位0，未建仓",
                 "positions_value": a_leg_value, "cash": 50_000_000.0 - a_leg_value,
                 "nav": 50_000_000.0, "trades": 0, "real_orders": 0,
                 "cumulative_return_pct": 0.0},
            ],
        },
        "disclosures": [],
    }


def _daily_snapshot(state: dict) -> str:
    return json.dumps(
        {"daily": state.get("daily"), "initial_build": state.get("initial_build"),
         "journal": state.get("journal")}, ensure_ascii=False, sort_keys=True)


def test_resolve_valuation_date_trading_and_weekend():
    cal_dir = ROOT / "paper_trading"
    fri = PV.resolve_valuation_date("2026-12-25", calendar_dir=cal_dir)
    assert fri["valuation_date"] == "2026-12-25"
    assert fri["is_trading_day"] is True and fri["is_non_trading_day"] is False
    assert fri["next_trading_day"] == "2026-12-28"
    sat = PV.resolve_valuation_date("2026-12-26", calendar_dir=cal_dir)
    assert sat["valuation_date"] == "2026-12-25"
    assert sat["is_trading_day"] is False and sat["is_non_trading_day"] is True
    assert sat["next_trading_day"] == "2026-12-28"
    sun = PV.resolve_valuation_date("2026-12-27", calendar_dir=cal_dir)
    assert sun["valuation_date"] == "2026-12-25" and sun["next_trading_day"] == "2026-12-28"


def test_old_ledger_plus_new_close_updates_market_value_only(tmp_path):
    state = _old_state(with_a=True)
    daily_before = _daily_snapshot(state)
    old_combined = json.loads(json.dumps(state["combined"]))
    db = tmp_path / "value_market.db"
    _make_raw_db(db, [
        ("000001.SZ", "2026-12-25", 11.0),
        ("000002.SZ", "2026-12-25", 19.0),
    ])
    raw_dir = tmp_path / "raw"
    _make_raw_levels(raw_dir, [("2026-12-24", 100.0, 100.0), ("2026-12-25", 101.0, 101.0)])

    new_state, report = PV.revalue_state(
        state, valuation_date="2026-12-25", db_path=db, raw_dir=raw_dir,
        requested_date="2026-12-25", is_trading_day=True, is_non_trading_day=False,
        next_trading_day="2026-12-28",
    )

    # 1) 数量、成本、成交、现金、历史 daily 一律不动
    assert _daily_snapshot(new_state) == daily_before
    assert new_state["initial_build"] == state["initial_build"]
    assert new_state["journal"] == state["journal"]
    v2_positions = new_state["valuation"]["v2"]["positions"]
    assert [p["shares"] for p in v2_positions] == [1000, 2000]
    assert [p["avg_cost"] for p in v2_positions] == [9.0, 18.0]
    assert new_state["valuation"]["v2"]["cash"] == 1000.0
    assert new_state["valuation"]["trades_added"] == 0
    assert new_state["valuation"]["real_orders_added"] == 0
    assert new_state["valuation"]["no_new_trades"] is True
    # 历史 daily 里的旧市值仍保留（不改历史产物）；新市值只写进 valuation 与 combined
    assert new_state["daily"][-1]["v2"]["positions_value"] == 50000.0

    # 2) 市值按新收盘价变化：1000*11=11000，2000*19=38000；合计 49000
    assert [p["price"] for p in v2_positions] == [11.0, 19.0]
    assert [p["market_value"] for p in v2_positions] == [11000.0, 38000.0]
    assert new_state["valuation"]["v2"]["positions_value"] == 49000.0
    assert new_state["valuation"]["v2"]["total_nav"] == 50000.0
    assert new_state["valuation"]["v2"]["positions_value_change_amount"] == -1000.0
    assert new_state["valuation"]["v2"]["price_change_sum"] == -1000.0
    assert new_state["valuation"]["v2"]["explained_by_price_change"] is True

    # 3) A 腿也按品种序列重估：100000*101=10,100,000
    a_pos = new_state["valuation"]["a"]["positions"]
    assert [p["units"] for p in a_pos] == [100000.0]
    assert [p["avg_cost"] for p in a_pos] == [99.0]
    assert a_pos[0]["price"] == 101.0
    assert a_pos[0]["market_value"] == 10_100_000.0
    assert new_state["valuation"]["a"]["positions_value"] == 10_100_000.0
    assert new_state["valuation"]["a"]["positions_value_change_amount"] == 100_000.0
    assert new_state["valuation"]["a"]["price_change_sum"] == 100_000.0
    assert new_state["valuation"]["a"]["explained_by_price_change"] is True

    # 4) 组合汇总：99000 持仓 + 现金 50,000,000 = 50,099,000；差额 +99,000 = -1,000 + 100,000
    comb = new_state["valuation"]["combined"]
    assert comb["total_positions_value"] == 49_000.0 + 10_100_000.0
    assert comb["total_cash"] == old_combined["total_cash"]
    assert comb["total_nav"] == comb["total_positions_value"] + comb["total_cash"]
    assert comb["total_nav_change_amount"] == 99_000.0
    assert comb["price_change_sum"] == 99_000.0
    assert comb["explained_by_price_change"] is True

    # 5) 估值日与最后成交日分别记账
    assert new_state["valuation_date"] == "2026-12-25"
    assert new_state["last_trade_date"] == "2026-12-24"
    assert new_state["valuation"]["missing_count"] == 0
    assert new_state["valuation"]["judgment_gate"]["status"] == "ok"
    assert report["status"] == "ok"


def test_missing_close_is_cannot_judge_and_does_not_block_others(tmp_path):
    state = _old_state()
    db = tmp_path / "value_market.db"
    # 000002.SZ 缺 2026-12-25 收盘价（只有 000001.SZ 有）
    _make_raw_db(db, [("000001.SZ", "2026-12-25", 11.0)])
    raw_dir = tmp_path / "raw"
    _make_raw_levels(raw_dir, [("2026-12-24", 100.0, 100.0), ("2026-12-25", 101.0, 101.0)])

    new_state, report = PV.revalue_state(
        state, valuation_date="2026-12-25", db_path=db, raw_dir=raw_dir,
        requested_date="2026-12-25", is_trading_day=True, is_non_trading_day=False,
        next_trading_day="2026-12-28",
    )

    v2 = new_state["valuation"]["v2"]
    positions = {p["code"]: p for p in v2["positions"]}
    # 有收盘价的那只照常重估
    assert positions["000001.SZ"]["price"] == 11.0
    assert positions["000001.SZ"]["market_value"] == 11000.0
    assert positions["000001.SZ"]["price_unavailable"] is False
    # 缺价的那只标查不到：当前价与市值都为 None，不用旧价 20.0 / 旧市值 40000 顶上；数量不变
    missing_pos = positions["000002.SZ"]
    assert missing_pos["shares"] == 2000
    assert missing_pos["price"] is None and missing_pos["last_price"] is None
    assert missing_pos["market_value"] is None and missing_pos["mv"] is None
    assert missing_pos["previous_price"] == 20.0
    assert missing_pos["previous_market_value"] == 40000.0
    assert missing_pos["missing_date"] == "2026-12-25"
    assert missing_pos["status"] == "cannot_judge"
    assert missing_pos["reason_code"] == JG.REASON_PRIMARY_INDICATOR_MISSING
    # 缺口明细写清哪只、哪一天
    assert v2["missing_count"] == 1
    assert v2["missing"][0]["code"] == "000002.SZ"
    assert v2["missing"][0]["name"] == "乙股票"
    assert v2["missing"][0]["missing_date"] == "2026-12-25"
    assert v2["missing"][0]["reason_code"] == JG.REASON_PRIMARY_INDICATOR_MISSING
    # 不能判闸门：该腿和组合总市值/净值标查不到，不产生产出；其他只的已知市值仍算出
    assert v2["positions_value"] is None and v2["total_nav"] is None
    assert v2["known_positions_value"] == 11000.0
    assert v2["judgment_gate"]["status"] == "cannot_judge"
    assert v2["judgment_gate"]["reason_code"] == JG.REASON_PRIMARY_INDICATOR_MISSING
    assert v2["judgment_gate"]["tier"] is None and v2["judgment_gate"]["output"] is None
    comb = new_state["valuation"]["combined"]
    assert comb["missing_count"] == 1 and comb["total_positions_value"] is None
    assert comb["total_nav"] is None
    assert comb["known_total_positions_value"] == 11000.0
    assert comb["judgment_gate"]["status"] == "cannot_judge"
    assert new_state["combined"]["total_nav"] is None
    assert report["status"] == "ok_cannot_judge"
    assert report["missing_count"] == 1


def test_weekend_uses_latest_trading_day_and_revalue_ledger_is_idempotent(tmp_path):
    state = _old_state()
    state_path = tmp_path / "state.json"
    save_state(state, state_path)
    db = tmp_path / "value_market.db"
    _make_raw_db(db, [
        ("000001.SZ", "2026-12-25", 11.0),
        ("000002.SZ", "2026-12-25", 19.0),
    ])
    raw_dir = tmp_path / "raw"
    _make_raw_levels(raw_dir, [("2026-12-24", 100.0, 100.0), ("2026-12-25", 101.0, 101.0)])

    # 周六 2026-12-26 请求：回退到最近交易日 12-25 收盘，不能用 12-26 不存在的价格
    first = PV.revalue_ledger(
        requested_date="2026-12-26", state_path=state_path, db_path=db, raw_dir=raw_dir,
        apply=True, backup=True,
    )
    assert first["status"] == "ok"
    assert first["valuation_date"] == "2026-12-25"
    assert first["is_non_trading_day"] is True
    assert first["next_trading_day"] == "2026-12-28"
    assert first["applied"] is True
    assert Path(first["backup_path"]).exists()
    saved = load_state(state_path)
    assert saved["valuation_date"] == "2026-12-25"
    assert saved["last_trade_date"] == "2026-12-24"
    assert saved["valuation"]["v2"]["positions_value"] == 49000.0
    assert saved["combined"]["total_nav"] == saved["valuation"]["combined"]["total_nav"]

    before_text = state_path.read_text(encoding="utf-8")
    second = PV.revalue_ledger(
        requested_date="2026-12-26", state_path=state_path, db_path=db, raw_dir=raw_dir,
        apply=True, backup=True,
    )
    assert second["status"] == "noop" and second["applied"] is False
    assert state_path.read_text(encoding="utf-8") == before_text

    # 不允许回退到更早日期覆盖已有估值
    stale = PV.revalue_ledger(
        requested_date="2026-12-24", state_path=state_path, db_path=db, raw_dir=raw_dir,
        apply=True, backup=True,
    )
    assert stale["status"] == "skipped_stale"
    assert state_path.read_text(encoding="utf-8") == before_text
