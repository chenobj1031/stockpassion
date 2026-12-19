"""B1 schema 迁移与新增表（corporate_actions / bars_qfq）测试。"""

from __future__ import annotations

import datetime as dt

import pytest

from stockpassion import db
from stockpassion.models import (
    ACTION_CASH_DIVIDEND,
    ACTION_TRANSFER_SHARE,
    ADJUST_BACKWARD,
    ADJUST_FORWARD,
    ADJUST_RAW,
    AdjustedBar,
    CorporateAction,
    CorporateActionValidationError,
    DailyBar,
    RiskStatusEntry,
)

CODE = "003011.SZ"

_V1_DDL = [
    """
    CREATE TABLE bars (
        code TEXT NOT NULL, trade_date TEXT NOT NULL, adjust TEXT NOT NULL,
        open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL, close REAL NOT NULL,
        volume INTEGER, amount REAL, turnover_rate REAL, adj_factor REAL,
        source TEXT NOT NULL, PRIMARY KEY (code, trade_date, adjust)
    )
    """,
    "CREATE TABLE trading_days (day TEXT PRIMARY KEY, source TEXT NOT NULL)",
    "CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
]


def make_v1_db(path):
    """构造一个 Stage 0/A 形态的 v1 库（含一条 legacy forward 行）。"""
    conn = db.connect(path)
    with conn:
        for ddl in _V1_DDL:
            conn.execute(ddl)
        conn.execute(
            "INSERT INTO bars(code, trade_date, adjust, open, high, low, close, "
            "volume, amount, turnover_rate, adj_factor, source) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (CODE, "2024-01-02", "forward", 19.65, 20.18, 19.65, 20.00,
             1645100, 32600000.0, 0.8, None, "ths"),
        )
        conn.execute("INSERT INTO schema_meta(key, value) VALUES('schema_version', '1')")
    return conn


def action(day="2024-05-31", *, action_type=ACTION_CASH_DIVIDEND, **kwargs):
    if "cash_dividend_per_share" in kwargs:
        kwargs["cash_dividend_per_share_ex_rights"] = kwargs.pop("cash_dividend_per_share")
        kwargs.setdefault("cash_dividend_per_share_entitlement", kwargs.get("cash_dividend_per_share_ex_rights"))
    if "share_ratio" in kwargs:
        ratio = kwargs.pop("share_ratio")
        kwargs.setdefault("share_ratio_ex_rights", ratio)
        kwargs.setdefault("share_ratio_entitlement", ratio)
    base = dict(
        code=CODE,
        ex_date=dt.date.fromisoformat(day),
        action_type=action_type,
        cash_dividend_per_share_ex_rights=0.5941625,
        cash_dividend_per_share_entitlement=0.60,
        share_ratio_ex_rights=None,
        share_ratio_entitlement=None,
        announcement_date=dt.date(2024, 5, 23),
        announcement_id="1220133343",
        announcement_source="cninfo",
        announcement_url="https://static.cninfo.com.cn/finalpage/2024-05-23/1220133343.PDF",
        total_shares=102_676_000,
        repurchase_shares=998_950,
        dividend_base_shares=101_677_050,
        total_cash_dividend=61_006_230.0,
    )
    base.update(kwargs)
    return CorporateAction(**base)


def qfq_bar(day="2024-01-02", *, basis="2026-12-18", close=19.67, adjust=ADJUST_FORWARD):
    return AdjustedBar(
        code=CODE,
        trade_date=dt.date.fromisoformat(day),
        basis_date=dt.date.fromisoformat(basis),
        adjust=adjust,
        open=close,
        high=round(close + 0.1, 2),
        low=round(close - 0.1, 2),
        close=close,
        formula_version="szse_2026_4.4.2_ratio_v1",
    )


def test_migration_v1_to_v3_moves_legacy_forward_and_is_idempotent(tmp_path):
    conn = make_v1_db(tmp_path / "legacy.db")
    assert db.count_bars(conn) == 1
    assert db.get_schema_version(conn) == "1"

    db.init_db(conn)

    assert db.get_schema_version(conn) == "8"
    tables = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert {
        "bars", "trading_days", "schema_meta", "corporate_actions",
        "bars_qfq", "bars_legacy", "corporate_action_coverage",
        "ingest_state", "qfq_state", "risk_status",
        "index_membership", "index_adjustments", "stock_life", "action_search_log",
    } <= tables
    # 旧 forward 行移入 bars_legacy：bars 只剩 raw（此时为空），旧行仍可查
    assert db.count_bars(conn) == 0
    assert db.count_legacy_bars(conn) == 1
    legacy = db.query_legacy_bars(conn, code=CODE, adjust="forward")
    assert len(legacy) == 1
    assert legacy[0]["close"] == 20.00
    assert legacy[0]["legacy_reason"] == "legacy_non_raw_not_truth"
    legacy_digest = db.bars_legacy_digest(conn)

    # 再跑一次幂等：不再新增、legacy 指纹不变
    db.init_db(conn)
    assert db.get_schema_version(conn) == "8"
    assert db.count_bars(conn) == 0
    assert db.count_legacy_bars(conn) == 1
    assert db.bars_legacy_digest(conn) == legacy_digest
    conn.close()


def test_corporate_actions_upsert_is_idempotent(tmp_path):
    conn = db.connect(tmp_path / "a.db")
    db.init_db(conn)
    first = action()
    second = action(
        "2023-05-26", cash_dividend_per_share=0.2945836,
        announcement_id="1216854802", total_shares=102_676_000,
        repurchase_shares=1_853_780, dividend_base_shares=100_822_220,
        total_cash_dividend=30_246_666.0,
    )
    assert db.upsert_corporate_actions(conn, [first, second]) == 2
    assert db.count_corporate_actions(conn) == 2
    digest = db.corporate_actions_digest(conn)

    # 同主键重写：不新增行、指纹不变
    assert db.upsert_corporate_actions(conn, [first, second]) == 2
    assert db.count_corporate_actions(conn) == 2
    assert db.corporate_actions_digest(conn) == digest

    # 同主键改值：仍是覆盖，不新增行，指纹变化
    changed = action(cash_dividend_per_share=0.5941625, note="覆盖测试")
    db.upsert_corporate_actions(conn, [changed])
    assert db.count_corporate_actions(conn) == 2
    assert db.corporate_actions_digest(conn) != digest
    fetched = db.query_corporate_actions(conn, code=CODE)
    target = [item for item in fetched if item.ex_date == dt.date(2024, 5, 31)][0]
    assert target.cash_dividend_per_share_ex_rights == 0.5941625
    assert target.note == "覆盖测试"
    conn.close()


def test_corporate_actions_requires_cash_value(tmp_path):
    conn = db.connect(tmp_path / "a.db")
    db.init_db(conn)
    bad = action(cash_dividend_per_share_ex_rights=None, cash_dividend_per_share_entitlement=None)
    with pytest.raises(CorporateActionValidationError):
        db.upsert_corporate_actions(conn, [bad])
    assert db.count_corporate_actions(conn) == 0
    conn.close()


def test_corporate_actions_query_filters(tmp_path):
    conn = db.connect(tmp_path / "a.db")
    db.init_db(conn)
    db.upsert_corporate_actions(conn, [
        action("2023-05-26", cash_dividend_per_share=0.2945836),
        action("2024-05-31", cash_dividend_per_share=0.5941625),
        action(
            "2024-06-01", action_type=ACTION_TRANSFER_SHARE, share_ratio=0.5,
            cash_dividend_per_share=None, total_cash_dividend=None,
        ),
    ])
    picked = db.query_corporate_actions(
        conn, code=CODE, start=dt.date(2024, 1, 1), end=dt.date(2024, 12, 31))
    assert [item.ex_date.isoformat() for item in picked] == ["2024-05-31", "2024-06-01"]
    assert db.query_corporate_actions(conn, code="000001.SZ") == []
    conn.close()


def test_bars_qfq_upsert_is_idempotent_and_basis_scoped(tmp_path):
    conn = db.connect(tmp_path / "q.db")
    db.init_db(conn)
    bars = [
        qfq_bar("2024-01-02", close=19.67),
        qfq_bar("2024-01-03", close=19.66),
    ]
    assert db.upsert_bars_qfq(conn, bars) == 2
    assert db.count_bars_qfq(conn, code=CODE) == 2
    digest = db.bars_qfq_digest(conn, code=CODE)

    db.upsert_bars_qfq(conn, bars)
    assert db.count_bars_qfq(conn, code=CODE) == 2
    assert db.bars_qfq_digest(conn, code=CODE) == digest

    # 不同基准日单独存行
    other_basis = qfq_bar("2024-01-02", basis="2024-12-31", close=20.65)
    db.upsert_bars_qfq(conn, [other_basis])
    assert db.count_bars_qfq(conn, code=CODE) == 3
    assert db.count_bars_qfq(
        conn, code=CODE, basis_date=dt.date(2026, 12, 18)) == 2
    picked = db.query_bars_qfq(
        conn, code=CODE, basis_date=dt.date(2024, 12, 31))
    assert len(picked) == 1 and picked[0].close == 20.65
    assert picked[0].basis_date == dt.date(2024, 12, 31)
    conn.close()


def test_bars_qfq_rejects_backward(tmp_path):
    conn = db.connect(tmp_path / "q.db")
    db.init_db(conn)
    with pytest.raises(ValueError):
        db.upsert_bars_qfq(conn, [qfq_bar(adjust=ADJUST_BACKWARD)])
    conn.close()


def test_forward_rejected_and_raw_stored(tmp_path):
    conn = db.connect(tmp_path / "raw.db")
    db.init_db(conn)
    raw = DailyBar(
        code=CODE, trade_date=dt.date(2024, 1, 2), open=21.15, high=21.50,
        low=21.00, close=21.50, volume=1_645_100, amount=34_000_000.0,
        turnover_rate=0.8, adjust=ADJUST_RAW, source="ths",
    )
    forward = DailyBar(
        code=CODE, trade_date=dt.date(2024, 1, 2), open=19.65, high=20.18,
        low=19.65, close=20.00, volume=1_645_100, amount=34_000_000.0,
        turnover_rate=0.8, adjust=ADJUST_FORWARD, source="ths",
    )
    db.upsert_bars(conn, [raw])
    with pytest.raises(ValueError):
        db.upsert_bars(conn, [forward])
    assert db.count_bars(conn, code=CODE) == 1
    assert db.count_bars(conn, code=CODE, adjust=ADJUST_RAW) == 1
    got = db.query_bars(conn, code=CODE, adjust=ADJUST_RAW)
    assert got[0].close == 21.50
    assert db.count_legacy_bars(conn) == 0
    conn.close()


def test_risk_status_roundtrip_and_digest(tmp_path):
    conn = db.connect(tmp_path / "risk.db")
    db.init_db(conn)
    entries = [
        RiskStatusEntry("600287.SH", dt.date(2024, 7, 9), True, label="ST舜天",
                        reason="其他风险警示", announcement_id="1220540316"),
        RiskStatusEntry("600287.SH", dt.date(2025, 7, 16), False, label="江苏舜天",
                        reason="撤销其他风险警示", announcement_id="1224164831"),
        RiskStatusEntry("002198.SZ", dt.date(2026, 5, 6), True, label="ST嘉应",
                        reason="其他风险警示", announcement_id="1225265919"),
    ]
    assert db.upsert_risk_status(conn, entries) == 3
    digest = db.risk_status_digest(conn)
    fetched = db.query_risk_status(conn, code="600287.SH")
    assert [(e.effective_date.isoformat(), e.is_st) for e in fetched] == [
        ("2024-07-09", True), ("2025-07-16", False)]
    # 幂等
    assert db.upsert_risk_status(conn, entries) == 3
    assert db.risk_status_digest(conn) == digest
    conn.close()


def test_v4_to_v5_migration_backfills_ex_rights_not_entitlement(tmp_path):
    """旧库只补 ex-rights；entitlement 旧库没有，保持 NULL（不猜）。"""
    conn = db.connect(tmp_path / "v4.db")
    with conn:
        conn.execute(db._CORPORATE_ACTIONS_DDL.replace(
            "cash_dividend_per_share_ex_rights   REAL,\n"
            "    cash_dividend_per_share_entitlement REAL,\n"
            "    share_ratio_ex_rights               REAL,\n"
            "    share_ratio_entitlement             REAL,\n", "").replace(
            "total_transfer_shares   INTEGER,\n", ""))
        conn.execute(
            "INSERT INTO corporate_actions(code, ex_date, action_type, cash_dividend_per_share, "
            "announcement_id, announcement_source) VALUES(?,?,?,?,?,?)",
            ("003011.SZ", "2024-05-31", "cash_dividend", 0.5941625, "1220133343", "cninfo"))
    db.init_db(conn)
    assert db.get_schema_version(conn) == "8"
    cols = {row[1] for row in conn.execute("PRAGMA table_info(corporate_actions)")}
    assert {
        "cash_dividend_per_share_ex_rights", "cash_dividend_per_share_entitlement",
        "share_ratio_ex_rights", "share_ratio_entitlement", "total_transfer_shares",
    } <= cols
    actions = db.query_corporate_actions(conn, code="003011.SZ")
    assert len(actions) == 1
    assert actions[0].cash_dividend_per_share_ex_rights == 0.5941625
    assert actions[0].cash_dividend_per_share_entitlement is None
    # 旧库行 entitlement 为空，校验必须报错（不静默当正确）
    with pytest.raises(CorporateActionValidationError):
        actions[0].validate()
    conn.close()
