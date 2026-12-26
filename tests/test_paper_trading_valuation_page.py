"""模拟盘持仓市值重估的页面呈现测试：估值日 vs 最后成交日、非交易日下一交易日、缺收盘价缺口只数。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from paper_trading import site_generator as SG  # noqa: E402
from paper_trading import valuation as PV  # noqa: E402
from paper_trading.store import save_state  # noqa: E402
from test_paper_trading_valuation import _make_raw_db, _make_raw_levels, _old_state  # noqa: E402


def test_page_shows_valuation_date_last_trade_date_and_missing_gate(tmp_path):
    state = _old_state()
    db = tmp_path / "value_market.db"
    _make_raw_db(db, [
        ("000001.SZ", "2026-12-25", 11.0),
        ("000002.SZ", "2026-12-25", 19.0),
    ])
    raw_dir = tmp_path / "raw"
    _make_raw_levels(raw_dir, [("2026-12-24", 100.0, 100.0), ("2026-12-25", 101.0, 101.0)])
    new_state, _ = PV.revalue_state(
        state, valuation_date="2026-12-25", db_path=db, raw_dir=raw_dir,
        requested_date="2026-12-26", is_trading_day=False, is_non_trading_day=True,
        next_trading_day="2026-12-28",
    )
    state_path = tmp_path / "state.json"
    save_state(new_state, state_path)
    view = SG.normalize_state(new_state, state_path, None)
    assert view["valuation_date"] == "2026-12-25"
    assert view["last_trade_date"] == "2026-12-24"
    assert view["v2"]["mv"] == 49000.0
    assert view["v2"]["previous_positions_value"] == 50000.0

    ctx = {
        "state": view, "trial": {}, "trial_err": None, "abt": {},
        "report": None, "timer": {"note": "测试桩"},
        "as_of": "2026-12-26", "tomorrow": "2026-12-27", "tomorrow_weekday": "日",
        "t_is_td": False, "tomorrow_v2_event": False, "tomorrow_a_event": False,
        "as_of_is_trading_day": False, "next_trading_day_from_as_of": "2026-12-28",
        "next_v2_event": "2026-12-31", "next_a_event": "2027-01-04",
        "v2_signal": "2026-12-30", "a_signal": "2026-12-31",
        "cal": None, "paths": {"state": str(tmp_path / "state.json")},
    }
    combo = SG.render_combo(ctx)
    plain_combo = SG.visible_plain_text(combo.split("<details", 1)[0])
    assert "12月25日收盘" in plain_combo
    assert "最后一笔成交在12月24日" in plain_combo
    assert "不是新交易" in plain_combo
    assert "休市" in plain_combo and "下一交易日是12月28日" in plain_combo
    assert "估值日" in combo and "最后成交日" in combo
    for term in SG.PLAIN_BANNED_TERMS:
        assert term.lower() not in plain_combo.lower(), f"可见正文出现禁用词 {term!r}"
    plain_v2 = SG._plain_v2(ctx)
    assert "12月25日收盘" in plain_v2 and "最后一笔成交在12月24日" in plain_v2
    assert "估值" not in SG.visible_plain_text(plain_v2)

    # 缺一只收盘价的账本：页面给出缺口只数和哪只缺，其他只仍显示新市值
    state2 = _old_state()
    db2 = tmp_path / "value_market_missing.db"
    _make_raw_db(db2, [("000001.SZ", "2026-12-25", 11.0)])
    new_state2, _ = PV.revalue_state(
        state2, valuation_date="2026-12-25", db_path=db2, raw_dir=raw_dir,
        requested_date="2026-12-25", is_trading_day=True, is_non_trading_day=False,
        next_trading_day="2026-12-28",
    )
    state_path2 = tmp_path / "state2.json"
    save_state(new_state2, state_path2)
    view2 = SG.normalize_state(new_state2, state_path2, None)
    ctx2 = dict(ctx, state=view2, as_of="2026-12-25", as_of_is_trading_day=True,
                next_trading_day_from_as_of="2026-12-28")
    plain_v2_missing = SG._plain_v2(ctx2)
    visible_missing = SG.visible_plain_text(plain_v2_missing)
    assert "有 1 只持仓查不到当天收盘价" in visible_missing
    assert "乙股票" in visible_missing and "000002.SZ" in visible_missing
    assert "12月25日" in visible_missing
    html_v2_missing = SG.render_v2(ctx2)
    assert "缺价只数" in html_v2_missing
    assert "缺 12月25日 收盘" in html_v2_missing
    assert "primary_indicator_missing" in html_v2_missing
    combo_missing = SG.render_combo(ctx2)
    assert "有 1 只持仓查不到当天收盘价" in SG.visible_plain_text(combo_missing)
    assert "查不到" in SG.visible_plain_text(combo_missing)
