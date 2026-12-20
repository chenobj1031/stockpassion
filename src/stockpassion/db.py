"""SQLite 落库层：建表、幂等写入、读取与内容指纹。

设计要点：
* bars 表唯一键 (code, trade_date, adjust)，重复写入同一份数据不产生新行；
* 表里不放抓取时间戳，抓取时间放在 trading_days.source / 文档记录里，
  保证"同一段数据两次落库"后内容完全一致、可逐字节比对；
* 只做加法（CREATE TABLE IF NOT EXISTS），不做破坏性迁移。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable
from datetime import date
from pathlib import Path

from stockpassion.calendar import TradingCalendar
from stockpassion.models import (
    ADJUST_FORWARD,
    ADJUST_RAW,
    COVERAGE_STATUSES,
    VALID_ADJUST,
    AdjustedBar,
    CorporateAction,
    CoverageEntry,
    DailyBar,
    RiskStatusEntry,
)

SCHEMA_VERSION = 8

_BARS_DDL = """
CREATE TABLE IF NOT EXISTS bars (
    code          TEXT NOT NULL,
    trade_date    TEXT NOT NULL,
    adjust        TEXT NOT NULL CHECK (adjust IN ('raw', 'forward', 'backward')),
    open          REAL NOT NULL,
    high          REAL NOT NULL,
    low           REAL NOT NULL,
    close         REAL NOT NULL,
    volume        INTEGER,
    amount        REAL,
    turnover_rate REAL,
    adj_factor    REAL,
    source        TEXT NOT NULL,
    PRIMARY KEY (code, trade_date, adjust)
)
"""

_TRADING_DAYS_DDL = """
CREATE TABLE IF NOT EXISTS trading_days (
    day    TEXT PRIMARY KEY,
    source TEXT NOT NULL
)
"""

_SCHEMA_META_DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""

# v2 新增（只做加法，不重建旧表）：
# corporate_actions 存除权除息事件；bars_qfq 存由 raw + 公司行为派生的前复权价。
_CORPORATE_ACTIONS_DDL = """
CREATE TABLE IF NOT EXISTS corporate_actions (
    code                    TEXT NOT NULL,
    ex_date                 TEXT NOT NULL,
    action_type             TEXT NOT NULL CHECK (
        action_type IN ('cash_dividend', 'bonus_share', 'transfer_share', 'rights_issue')),
    cash_dividend_per_share REAL,
    share_ratio             REAL,
    cash_dividend_per_share_ex_rights   REAL,
    cash_dividend_per_share_entitlement REAL,
    share_ratio_ex_rights               REAL,
    share_ratio_entitlement             REAL,
    rights_price            REAL,
    rights_ratio            REAL,
    record_date             TEXT,
    announcement_date       TEXT,
    announcement_id         TEXT NOT NULL,
    announcement_source     TEXT NOT NULL,
    announcement_url        TEXT,
    total_shares            INTEGER,
    repurchase_shares       INTEGER,
    dividend_base_shares    INTEGER,
    total_cash_dividend     REAL,
    total_transfer_shares   INTEGER,
    note                    TEXT,
    PRIMARY KEY (code, ex_date, action_type),
    CHECK (
        (action_type = 'cash_dividend' AND cash_dividend_per_share IS NOT NULL)
        OR (action_type IN ('bonus_share', 'transfer_share') AND share_ratio IS NOT NULL)
        OR (action_type = 'rights_issue' AND rights_price IS NOT NULL AND rights_ratio IS NOT NULL)
    )
)
"""

_BARS_QFQ_DDL = """
CREATE TABLE IF NOT EXISTS bars_qfq (
    code            TEXT NOT NULL,
    trade_date      TEXT NOT NULL,
    basis_date      TEXT NOT NULL,
    open            REAL NOT NULL,
    high            REAL NOT NULL,
    low             REAL NOT NULL,
    close           REAL NOT NULL,
    formula_version TEXT NOT NULL,
    PRIMARY KEY (code, trade_date, basis_date)
)
"""

# v3 新增（只做加法）：legacy 表收容旧 forward/backward 行；覆盖台账控制 qfq 门禁。
_BARS_LEGACY_DDL = """
CREATE TABLE IF NOT EXISTS bars_legacy (
    code          TEXT NOT NULL,
    trade_date    TEXT NOT NULL,
    adjust        TEXT NOT NULL,
    open          REAL NOT NULL,
    high          REAL NOT NULL,
    low           REAL NOT NULL,
    close         REAL NOT NULL,
    volume        INTEGER,
    amount        REAL,
    turnover_rate REAL,
    adj_factor    REAL,
    source        TEXT NOT NULL,
    legacy_reason TEXT NOT NULL,
    PRIMARY KEY (code, trade_date, adjust)
)
"""

_COVERAGE_DDL = """
CREATE TABLE IF NOT EXISTS corporate_action_coverage (
    code       TEXT PRIMARY KEY,
    status     TEXT NOT NULL CHECK (
        status IN ('covered', 'no_event', 'uncollected', 'unverifiable')),
    batch      TEXT NOT NULL DEFAULT 'none' CHECK (
        batch IN ('pilot_50', 'csi300', 'csi500', 'full_market', 'none')),
    checked_on TEXT,
    note       TEXT,
    backtest_eligible INTEGER NOT NULL DEFAULT 1 CHECK (backtest_eligible IN (0, 1)),
    backtest_exclusion_code TEXT,
    backtest_exclusion_reason TEXT
)
"""

_LEGACY_COLUMNS = (
    "code",
    "trade_date",
    "adjust",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "turnover_rate",
    "adj_factor",
    "source",
    "legacy_reason",
)

_COVERAGE_COLUMNS = (
    "code", "status", "batch", "checked_on", "note",
    "backtest_eligible", "backtest_exclusion_code", "backtest_exclusion_reason",
)

# v4 新增（只做加法）：
# ingest_state 记录每只票 raw 已检查到哪个目标交易日（空数据/停牌也记）；
# qfq_state 记录每只票 qfq 上次计算时的输入指纹，供增量独立判断是否需要重算。
_INGEST_STATE_DDL = """
CREATE TABLE IF NOT EXISTS ingest_state (
    code                TEXT PRIMARY KEY,
    raw_checked_through TEXT
)
"""

_QFQ_STATE_DDL = """
CREATE TABLE IF NOT EXISTS qfq_state (
    code            TEXT PRIMARY KEY,
    basis_date      TEXT NOT NULL,
    raw_digest      TEXT NOT NULL,
    actions_digest  TEXT NOT NULL,
    formula_version TEXT NOT NULL
)
"""

# v5 新增（只做加法）：公司行为双口径列（旧列保留为兼容镜像）与带生效日期的风险警示表。
_RISK_STATUS_DDL = """
CREATE TABLE IF NOT EXISTS risk_status (
    code            TEXT NOT NULL,
    effective_date  TEXT NOT NULL,
    is_st           INTEGER NOT NULL CHECK (is_st IN (0, 1)),
    label           TEXT,
    reason          TEXT,
    announcement_id TEXT,
    announcement_url TEXT,
    note            TEXT,
    PRIMARY KEY (code, effective_date)
)
"""

# v6 新增（只做加法）：沪深300 point-in-time 成分、调整事件、个股上市/退市与行情可得性
_INDEX_MEMBERSHIP_DDL = """
CREATE TABLE IF NOT EXISTS index_membership (
    index_code TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    code       TEXT NOT NULL,
    PRIMARY KEY (index_code, trade_date, code)
)
"""

_INDEX_ADJUSTMENTS_DDL = """
CREATE TABLE IF NOT EXISTS index_adjustments (
    index_code       TEXT NOT NULL,
    announcement_date TEXT NOT NULL,
    effective_date   TEXT NOT NULL,
    event_type       TEXT NOT NULL,
    announcement_id  TEXT NOT NULL,
    announcement_url TEXT,
    attachment_url   TEXT,
    reason           TEXT,
    removed_codes    TEXT NOT NULL,
    added_codes      TEXT NOT NULL,
    source_note      TEXT,
    PRIMARY KEY (index_code, effective_date, announcement_id)
)
"""

_STOCK_LIFE_DDL = """
CREATE TABLE IF NOT EXISTS stock_life (
    code                 TEXT PRIMARY KEY,
    name                 TEXT,
    listing_date         TEXT NOT NULL,
    delisting_date       TEXT,
    delisting_reason     TEXT,
    delisting_source     TEXT,
    price_data_available INTEGER NOT NULL CHECK (price_data_available IN (0, 1)),
    price_data_source    TEXT,
    price_data_note      TEXT,
    backtest_eligibility TEXT,
    eligibility_reason   TEXT,
    listing_source       TEXT
)
"""

_ACTION_SEARCH_LOG_DDL = """
CREATE TABLE IF NOT EXISTS action_search_log (
    code               TEXT PRIMARY KEY,
    batch              TEXT NOT NULL,
    keywords           TEXT NOT NULL,
    date_from          TEXT NOT NULL,
    date_to            TEXT NOT NULL,
    raw_hits           INTEGER NOT NULL,
    implementation_hits INTEGER NOT NULL,
    rights_hits        INTEGER NOT NULL DEFAULT 0,
    keyword_hits       TEXT,
    status             TEXT NOT NULL,
    checked_on         TEXT,
    note               TEXT
)
"""

# 基准指数日线（只做加法，沿用价投 PoC 的 benchmark_h00985 表结构）：
_BENCHMARK_H00985_DDL = """
CREATE TABLE IF NOT EXISTS benchmark_h00985 (
    trade_date TEXT PRIMARY KEY,
    close      REAL NOT NULL,
    change_pct REAL,
    source     TEXT NOT NULL
)
"""

# 规范列（模型/指纹使用）：ex-rights 与 entitlement 双口径
_ACTION_COLUMNS = (
    "code",
    "ex_date",
    "action_type",
    "cash_dividend_per_share_ex_rights",
    "cash_dividend_per_share_entitlement",
    "share_ratio_ex_rights",
    "share_ratio_entitlement",
    "rights_price",
    "rights_ratio",
    "record_date",
    "announcement_date",
    "announcement_id",
    "announcement_source",
    "announcement_url",
    "total_shares",
    "repurchase_shares",
    "dividend_base_shares",
    "total_cash_dividend",
    "total_transfer_shares",
    "note",
)

# 数据库实际列（含旧列镜像，满足旧表 CHECK 约束，只做加法）
_ACTION_DB_COLUMNS = (
    "code",
    "ex_date",
    "action_type",
    "cash_dividend_per_share",
    "share_ratio",
    "cash_dividend_per_share_ex_rights",
    "cash_dividend_per_share_entitlement",
    "share_ratio_ex_rights",
    "share_ratio_entitlement",
    "rights_price",
    "rights_ratio",
    "record_date",
    "announcement_date",
    "announcement_id",
    "announcement_source",
    "announcement_url",
    "total_shares",
    "repurchase_shares",
    "dividend_base_shares",
    "total_cash_dividend",
    "total_transfer_shares",
    "note",
)

_RISK_COLUMNS = (
    "code", "effective_date", "is_st", "label", "reason",
    "announcement_id", "announcement_url", "note",
)

_QFQ_COLUMNS = (
    "code",
    "trade_date",
    "basis_date",
    "open",
    "high",
    "low",
    "close",
    "formula_version",
)

_BAR_COLUMNS = (
    "code",
    "trade_date",
    "adjust",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "amount",
    "turnover_rate",
    "adj_factor",
    "source",
)


def connect(path: str | Path) -> sqlite3.Connection:
    """打开（必要时创建）数据库连接。"""
    target = Path(path)
    if target.parent and str(target.parent) not in ("", "."):
        target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target))
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """建表并记录 schema 版本；幂等、只做加法（v1->v2->v3 只新增表）。"""
    with conn:
        conn.execute(_BARS_DDL)
        conn.execute(_TRADING_DAYS_DDL)
        conn.execute(_SCHEMA_META_DDL)
        conn.execute(_CORPORATE_ACTIONS_DDL)
        conn.execute(_BARS_QFQ_DDL)
        conn.execute(_BARS_LEGACY_DDL)
        conn.execute(_COVERAGE_DDL)
        conn.execute(_INGEST_STATE_DDL)
        conn.execute(_QFQ_STATE_DDL)
        conn.execute(_RISK_STATUS_DDL)
        conn.execute(_INDEX_MEMBERSHIP_DDL)
        conn.execute(_INDEX_ADJUSTMENTS_DDL)
        conn.execute(_STOCK_LIFE_DDL)
        conn.execute(_ACTION_SEARCH_LOG_DDL)
        conn.execute(_BENCHMARK_H00985_DDL)
        conn.execute(
            "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(SCHEMA_VERSION),),
        )
    migrate_legacy_bars(conn)
    migrate_v5_columns(conn)
    migrate_v7_columns(conn)
    migrate_v8_columns(conn)


def get_schema_version(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
    return row[0] if row else None


def migrate_v5_columns(conn: sqlite3.Connection) -> None:
    """v4 -> v5 只做加法：补双口径列/转增总数列，旧列回填 ex-rights；entitlement 留空不猜。"""
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(corporate_actions)")
    }
    additions = (
        ("cash_dividend_per_share_ex_rights", "REAL"),
        ("cash_dividend_per_share_entitlement", "REAL"),
        ("share_ratio_ex_rights", "REAL"),
        ("share_ratio_entitlement", "REAL"),
        ("total_transfer_shares", "INTEGER"),
    )
    with conn:
        for name, ddl_type in additions:
            if name not in columns:
                conn.execute(f"ALTER TABLE corporate_actions ADD COLUMN {name} {ddl_type}")
        # 旧库旧列的值是 ex-rights 口径；entitlement 旧库没有，保持 NULL（不猜）
        conn.execute(
            "UPDATE corporate_actions SET cash_dividend_per_share_ex_rights = "
            "cash_dividend_per_share WHERE cash_dividend_per_share_ex_rights IS NULL "
            "AND cash_dividend_per_share IS NOT NULL")
        conn.execute(
            "UPDATE corporate_actions SET share_ratio_ex_rights = share_ratio "
            "WHERE share_ratio_ex_rights IS NULL AND share_ratio IS NOT NULL")


def upsert_bars(conn: sqlite3.Connection, bars: Iterable[DailyBar]) -> int:
    """幂等写入日线，返回本次写入（含覆盖）的行数。

    P0 起 bars 只接受 raw 真值；旧 forward/backward 行由 migrate_legacy_bars
    移入 bars_legacy，不再写入 bars。
    """
    rows = []
    for bar in bars:
        bar.validate()
        if bar.adjust != ADJUST_RAW:
            raise ValueError(
                f"bars 只接受 raw 真值，收到 adjust={bar.adjust!r}（{bar.code} {bar.trade_date}）")
        rows.append(
            (
                bar.code,
                bar.trade_date.isoformat(),
                bar.adjust,
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.volume,
                bar.amount,
                bar.turnover_rate,
                bar.adj_factor,
                bar.source,
            )
        )
    if not rows:
        return 0
    placeholders = ", ".join("?" for _ in _BAR_COLUMNS)
    sql = (
        f"INSERT INTO bars ({', '.join(_BAR_COLUMNS)}) VALUES ({placeholders}) "
        "ON CONFLICT(code, trade_date, adjust) DO UPDATE SET "
        + ", ".join(f"{col} = excluded.{col}" for col in _BAR_COLUMNS[3:])
    )
    with conn:
        conn.executemany(sql, rows)
    return len(rows)


def _where(
    *,
    code: str | None,
    adjust: str | None,
    start: date | None,
    end: date | None,
) -> tuple[str, list]:
    clauses: list[str] = []
    params: list = []
    if code is not None:
        clauses.append("code = ?")
        params.append(code)
    if adjust is not None:
        if adjust not in VALID_ADJUST:
            raise ValueError(f"未知复权口径: {adjust!r}")
        clauses.append("adjust = ?")
        params.append(adjust)
    if start is not None:
        clauses.append("trade_date >= ?")
        params.append(start.isoformat())
    if end is not None:
        clauses.append("trade_date <= ?")
        params.append(end.isoformat())
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def query_bars(
    conn: sqlite3.Connection,
    *,
    code: str | None = None,
    adjust: str | None = None,
    start: date | None = None,
    end: date | None = None,
) -> list[DailyBar]:
    """按条件读取日线，按 (code, trade_date, adjust) 升序返回。"""
    where, params = _where(code=code, adjust=adjust, start=start, end=end)
    sql = (
        f"SELECT {', '.join(_BAR_COLUMNS)} FROM bars{where} "
        "ORDER BY code, trade_date, adjust"
    )
    return [
        DailyBar(
            code=row["code"],
            trade_date=date.fromisoformat(row["trade_date"]),
            open=row["open"],
            high=row["high"],
            low=row["low"],
            close=row["close"],
            volume=row["volume"],
            amount=row["amount"],
            turnover_rate=row["turnover_rate"],
            adjust=row["adjust"],
            source=row["source"],
            adj_factor=row["adj_factor"],
        )
        for row in conn.execute(sql, params)
    ]


def count_bars(
    conn: sqlite3.Connection,
    *,
    code: str | None = None,
    adjust: str | None = None,
    start: date | None = None,
    end: date | None = None,
) -> int:
    where, params = _where(code=code, adjust=adjust, start=start, end=end)
    return int(conn.execute(f"SELECT COUNT(*) FROM bars{where}", params).fetchone()[0])


def bars_digest(conn: sqlite3.Connection, *, adjust: str | None = None) -> str:
    """整表内容指纹：与写入次数、插入顺序、抓取时间都无关。"""
    where, params = _where(code=None, adjust=adjust, start=None, end=None)
    sql = f"SELECT {', '.join(_BAR_COLUMNS)} FROM bars{where} ORDER BY code, trade_date, adjust"
    hasher = hashlib.sha256()
    for row in conn.execute(sql, params):
        line = "|".join(repr(row[col]) for col in _BAR_COLUMNS) + "\n"
        hasher.update(line.encode("utf-8"))
    return hasher.hexdigest()


def upsert_benchmark(conn: sqlite3.Connection, rows: Iterable[dict]) -> int:
    """幂等写入基准 H00985（按 trade_date 去重）。"""
    payload = []
    for row in rows:
        payload.append((
            str(row["trade_date"])[:10],
            float(row["close"]),
            float(row["change_pct"]) if row.get("change_pct") is not None else None,
            str(row.get("source") or "csindex"),
        ))
    if not payload:
        return 0
    with conn:
        conn.executemany(
            "INSERT INTO benchmark_h00985(trade_date, close, change_pct, source) "
            "VALUES(?, ?, ?, ?) ON CONFLICT(trade_date) DO UPDATE SET "
            "close=excluded.close, change_pct=excluded.change_pct, source=excluded.source",
            payload,
        )
    return len(payload)


def query_benchmark(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT trade_date, close, change_pct, source FROM benchmark_h00985 ORDER BY trade_date"
    ).fetchall()
    return [dict(row) for row in rows]


def count_benchmark(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM benchmark_h00985").fetchone()[0])


def benchmark_digest(conn: sqlite3.Connection) -> str:
    hasher = hashlib.sha256()
    for row in conn.execute(
        "SELECT trade_date, close, change_pct, source FROM benchmark_h00985 ORDER BY trade_date"
    ):
        line = "|".join(repr(row[col]) for col in ("trade_date", "close", "change_pct", "source"))
        hasher.update((line + "\n").encode("utf-8"))
    return hasher.hexdigest()


def save_trading_days(conn: sqlite3.Connection, calendar: TradingCalendar) -> int:
    rows = [(day.isoformat(), calendar.source) for day in calendar.days()]
    with conn:
        conn.executemany(
            "INSERT INTO trading_days(day, source) VALUES(?, ?) "
            "ON CONFLICT(day) DO UPDATE SET source = excluded.source",
            rows,
        )
    return len(rows)


def load_trading_days(conn: sqlite3.Connection) -> TradingCalendar:
    rows = conn.execute("SELECT day, source FROM trading_days ORDER BY day").fetchall()
    if not rows:
        raise LookupError("trading_days 表为空，日历未落库")
    sources = {row["source"] for row in rows}
    return TradingCalendar.from_dates(
        (date.fromisoformat(row["day"]) for row in rows),
        source=", ".join(sorted(sources)),
    )


# ---------- corporate_actions（v2） ----------

def migrate_v7_columns(conn: sqlite3.Connection) -> None:
    """v6 -> v7 只做加法：stock_life.eligibility_reason、corporate_actions.record_date。"""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(stock_life)")}
    action_columns = {row[1] for row in conn.execute("PRAGMA table_info(corporate_actions)")}
    with conn:
        if columns and "eligibility_reason" not in columns:
            conn.execute("ALTER TABLE stock_life ADD COLUMN eligibility_reason TEXT")
        if action_columns and "record_date" not in action_columns:
            conn.execute("ALTER TABLE corporate_actions ADD COLUMN record_date TEXT")


def migrate_v8_columns(conn: sqlite3.Connection) -> None:
    """v7 -> v8 只做加法：覆盖台账补回测域标记与排除原因（不回填历史、不重建表）。"""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(corporate_action_coverage)")}
    additions = (
        ("backtest_eligible", "INTEGER NOT NULL DEFAULT 1"),
        ("backtest_exclusion_code", "TEXT"),
        ("backtest_exclusion_reason", "TEXT"),
    )
    with conn:
        for name, ddl_type in additions:
            if columns and name not in columns:
                conn.execute(f"ALTER TABLE corporate_action_coverage ADD COLUMN {name} {ddl_type}")


def upsert_corporate_actions(
    conn: sqlite3.Connection, actions: Iterable[CorporateAction]) -> int:
    """幂等写入公司行为，唯一键 (code, ex_date, action_type)。

    新行同时写双口径列；旧列 cash_dividend_per_share / share_ratio 作为兼容镜像
    写入 ex-rights 值（满足旧表 CHECK 约束）。
    """
    rows = []
    for action in actions:
        action.validate()
        legacy_cash = (
            action.cash_dividend_per_share_ex_rights
            if action.action_type == "cash_dividend" else None
        )
        legacy_share = (
            action.share_ratio_ex_rights
            if action.action_type in ("bonus_share", "transfer_share") else None
        )
        rows.append(
            (
                action.code,
                action.ex_date.isoformat(),
                action.action_type,
                legacy_cash,
                legacy_share,
                action.cash_dividend_per_share_ex_rights,
                action.cash_dividend_per_share_entitlement,
                action.share_ratio_ex_rights,
                action.share_ratio_entitlement,
                action.rights_price,
                action.rights_ratio,
                action.record_date.isoformat() if action.record_date else None,
                action.announcement_date.isoformat() if action.announcement_date else None,
                action.announcement_id,
                action.announcement_source,
                action.announcement_url,
                action.total_shares,
                action.repurchase_shares,
                action.dividend_base_shares,
                action.total_cash_dividend,
                action.total_transfer_shares,
                action.note,
            )
        )
    if not rows:
        return 0
    placeholders = ", ".join("?" for _ in _ACTION_DB_COLUMNS)
    sql = (
        f"INSERT INTO corporate_actions ({', '.join(_ACTION_DB_COLUMNS)}) "
        f"VALUES ({placeholders}) "
        "ON CONFLICT(code, ex_date, action_type) DO UPDATE SET "
        + ", ".join(f"{col} = excluded.{col}" for col in _ACTION_DB_COLUMNS[3:])
    )
    with conn:
        conn.executemany(sql, rows)
    return len(rows)


def _action_where(
    *,
    code: str | None,
    start: date | None,
    end: date | None,
) -> tuple[str, list]:
    clauses: list[str] = []
    params: list = []
    if code is not None:
        clauses.append("code = ?")
        params.append(code)
    if start is not None:
        clauses.append("ex_date >= ?")
        params.append(start.isoformat())
    if end is not None:
        clauses.append("ex_date <= ?")
        params.append(end.isoformat())
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def query_corporate_actions(
    conn: sqlite3.Connection,
    *,
    code: str | None = None,
    start: date | None = None,
    end: date | None = None,
) -> list[CorporateAction]:
    where, params = _action_where(code=code, start=start, end=end)
    sql = (
        f"SELECT {', '.join(_ACTION_COLUMNS)} FROM corporate_actions{where} "
        "ORDER BY code, ex_date, action_type"
    )
    return [
        CorporateAction(
            code=row["code"],
            ex_date=date.fromisoformat(row["ex_date"]),
            action_type=row["action_type"],
            cash_dividend_per_share_ex_rights=row["cash_dividend_per_share_ex_rights"],
            cash_dividend_per_share_entitlement=row["cash_dividend_per_share_entitlement"],
            share_ratio_ex_rights=row["share_ratio_ex_rights"],
            share_ratio_entitlement=row["share_ratio_entitlement"],
            rights_price=row["rights_price"],
            rights_ratio=row["rights_ratio"],
            record_date=(
                date.fromisoformat(row["record_date"]) if row["record_date"] else None
            ),
            announcement_date=(
                date.fromisoformat(row["announcement_date"])
                if row["announcement_date"] else None
            ),
            announcement_id=row["announcement_id"],
            announcement_source=row["announcement_source"],
            announcement_url=row["announcement_url"],
            total_shares=row["total_shares"],
            repurchase_shares=row["repurchase_shares"],
            dividend_base_shares=row["dividend_base_shares"],
            total_cash_dividend=row["total_cash_dividend"],
            total_transfer_shares=row["total_transfer_shares"],
            note=row["note"],
        )
        for row in conn.execute(sql, params)
    ]


def count_corporate_actions(conn: sqlite3.Connection, *, code: str | None = None) -> int:
    where, params = _action_where(code=code, start=None, end=None)
    return int(conn.execute(
        f"SELECT COUNT(*) FROM corporate_actions{where}", params).fetchone()[0])


def corporate_actions_digest(conn: sqlite3.Connection, *, code: str | None = None) -> str:
    where, params = _action_where(code=code, start=None, end=None)
    sql = (
        f"SELECT {', '.join(_ACTION_COLUMNS)} FROM corporate_actions{where} "
        "ORDER BY code, ex_date, action_type"
    )
    hasher = hashlib.sha256()
    for row in conn.execute(sql, params):
        line = "|".join(repr(row[col]) for col in _ACTION_COLUMNS) + "\n"
        hasher.update(line.encode("utf-8"))
    return hasher.hexdigest()


# ---------- v5：风险警示状态（带生效日期） ----------

def upsert_risk_status(conn: sqlite3.Connection, entries: Iterable[RiskStatusEntry]) -> int:
    rows = []
    for entry in entries:
        entry.validate()
        rows.append((
            entry.code,
            entry.effective_date.isoformat(),
            1 if entry.is_st else 0,
            entry.label,
            entry.reason,
            entry.announcement_id,
            entry.announcement_url,
            entry.note,
        ))
    if not rows:
        return 0
    placeholders = ", ".join("?" for _ in _RISK_COLUMNS)
    sql = (
        f"INSERT INTO risk_status ({', '.join(_RISK_COLUMNS)}) VALUES ({placeholders}) "
        "ON CONFLICT(code, effective_date) DO UPDATE SET "
        + ", ".join(f"{col} = excluded.{col}" for col in _RISK_COLUMNS[2:])
    )
    with conn:
        conn.executemany(sql, rows)
    return len(rows)


def query_risk_status(
    conn: sqlite3.Connection, *, code: str | None = None
) -> list[RiskStatusEntry]:
    where = " WHERE code = ?" if code is not None else ""
    params = [code] if code is not None else []
    sql = (
        f"SELECT {', '.join(_RISK_COLUMNS)} FROM risk_status{where} "
        "ORDER BY code, effective_date"
    )
    return [
        RiskStatusEntry(
            code=row["code"],
            effective_date=date.fromisoformat(row["effective_date"]),
            is_st=bool(row["is_st"]),
            label=row["label"],
            reason=row["reason"],
            announcement_id=row["announcement_id"],
            announcement_url=row["announcement_url"],
            note=row["note"],
        )
        for row in conn.execute(sql, params)
    ]


def risk_status_digest(conn: sqlite3.Connection) -> str:
    sql = (
        f"SELECT {', '.join(_RISK_COLUMNS)} FROM risk_status "
        "ORDER BY code, effective_date"
    )
    hasher = hashlib.sha256()
    for row in conn.execute(sql):
        line = "|".join(repr(row[col]) for col in _RISK_COLUMNS) + "\n"
        hasher.update(line.encode("utf-8"))
    return hasher.hexdigest()


# ---------- bars_qfq（v2 派生表） ----------

def upsert_bars_qfq(conn: sqlite3.Connection, bars: Iterable[AdjustedBar]) -> int:
    """幂等写入前复权派生价，唯一键 (code, trade_date, basis_date)。"""
    rows = []
    for bar in bars:
        if bar.adjust != ADJUST_FORWARD:
            raise ValueError(f"bars_qfq 只接受前复权派生结果，收到 adjust={bar.adjust!r}")
        bar.validate()
        rows.append(
            (
                bar.code,
                bar.trade_date.isoformat(),
                bar.basis_date.isoformat(),
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                bar.formula_version,
            )
        )
    if not rows:
        return 0
    placeholders = ", ".join("?" for _ in _QFQ_COLUMNS)
    sql = (
        f"INSERT INTO bars_qfq ({', '.join(_QFQ_COLUMNS)}) VALUES ({placeholders}) "
        "ON CONFLICT(code, trade_date, basis_date) DO UPDATE SET "
        + ", ".join(f"{col} = excluded.{col}" for col in _QFQ_COLUMNS[3:])
    )
    with conn:
        conn.executemany(sql, rows)
    return len(rows)


def _qfq_where(
    *,
    code: str | None,
    basis_date: date | None,
    start: date | None,
    end: date | None,
) -> tuple[str, list]:
    clauses: list[str] = []
    params: list = []
    if code is not None:
        clauses.append("code = ?")
        params.append(code)
    if basis_date is not None:
        clauses.append("basis_date = ?")
        params.append(basis_date.isoformat())
    if start is not None:
        clauses.append("trade_date >= ?")
        params.append(start.isoformat())
    if end is not None:
        clauses.append("trade_date <= ?")
        params.append(end.isoformat())
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def query_bars_qfq(
    conn: sqlite3.Connection,
    *,
    code: str | None = None,
    basis_date: date | None = None,
    start: date | None = None,
    end: date | None = None,
) -> list[AdjustedBar]:
    where, params = _qfq_where(code=code, basis_date=basis_date, start=start, end=end)
    sql = (
        f"SELECT {', '.join(_QFQ_COLUMNS)} FROM bars_qfq{where} "
        "ORDER BY code, trade_date, basis_date"
    )
    return [
        AdjustedBar(
            code=row["code"],
            trade_date=date.fromisoformat(row["trade_date"]),
            basis_date=date.fromisoformat(row["basis_date"]),
            adjust=ADJUST_FORWARD,
            open=row["open"],
            high=row["high"],
            low=row["low"],
            close=row["close"],
            formula_version=row["formula_version"],
        )
        for row in conn.execute(sql, params)
    ]


def count_bars_qfq(
    conn: sqlite3.Connection,
    *,
    code: str | None = None,
    basis_date: date | None = None,
) -> int:
    where, params = _qfq_where(code=code, basis_date=basis_date, start=None, end=None)
    return int(conn.execute(
        f"SELECT COUNT(*) FROM bars_qfq{where}", params).fetchone()[0])


def bars_qfq_digest(
    conn: sqlite3.Connection,
    *,
    code: str | None = None,
    basis_date: date | None = None,
) -> str:
    where, params = _qfq_where(code=code, basis_date=basis_date, start=None, end=None)
    sql = (
        f"SELECT {', '.join(_QFQ_COLUMNS)} FROM bars_qfq{where} "
        "ORDER BY code, trade_date, basis_date"
    )
    hasher = hashlib.sha256()
    for row in conn.execute(sql, params):
        line = "|".join(repr(row[col]) for col in _QFQ_COLUMNS) + "\n"
        hasher.update(line.encode("utf-8"))
    return hasher.hexdigest()


# ---------- v3：legacy forward 迁移 ----------

def migrate_legacy_bars(conn: sqlite3.Connection) -> int:
    """把 bars 中非 raw 的旧行移到 bars_legacy（幂等）；返回移动行数。

    旧行保留可查，但不再位于 bars、不会被当作 qfq 输入。
    """
    with conn:
        rows = conn.execute(
            f"SELECT {', '.join(_BAR_COLUMNS)} FROM bars WHERE adjust != 'raw'"
        ).fetchall()
        if not rows:
            return 0
        payload = [
            tuple(row[col] for col in _BAR_COLUMNS) + ("legacy_non_raw_not_truth",)
            for row in rows
        ]
        placeholders = ", ".join("?" for _ in _LEGACY_COLUMNS)
        conn.executemany(
            f"INSERT INTO bars_legacy ({', '.join(_LEGACY_COLUMNS)}) "
            f"VALUES ({placeholders}) "
            "ON CONFLICT(code, trade_date, adjust) DO UPDATE SET "
            + ", ".join(f"{col} = excluded.{col}" for col in _LEGACY_COLUMNS[3:]),
            payload,
        )
        conn.execute("DELETE FROM bars WHERE adjust != 'raw'")
    return len(rows)


def query_legacy_bars(
    conn: sqlite3.Connection,
    *,
    code: str | None = None,
    adjust: str | None = None,
) -> list[dict]:
    clauses: list[str] = []
    params: list = []
    if code is not None:
        clauses.append("code = ?")
        params.append(code)
    if adjust is not None:
        clauses.append("adjust = ?")
        params.append(adjust)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = (
        f"SELECT {', '.join(_LEGACY_COLUMNS)} FROM bars_legacy{where} "
        "ORDER BY code, trade_date, adjust"
    )
    return [dict(row) for row in conn.execute(sql, params)]


def count_legacy_bars(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM bars_legacy").fetchone()[0])


def bars_legacy_digest(conn: sqlite3.Connection) -> str:
    sql = (
        f"SELECT {', '.join(_LEGACY_COLUMNS)} FROM bars_legacy "
        "ORDER BY code, trade_date, adjust"
    )
    hasher = hashlib.sha256()
    for row in conn.execute(sql):
        line = "|".join(repr(row[col]) for col in _LEGACY_COLUMNS) + "\n"
        hasher.update(line.encode("utf-8"))
    return hasher.hexdigest()


# ---------- v3：公司行为覆盖台账 ----------

def upsert_coverage(conn: sqlite3.Connection, entries: Iterable[CoverageEntry]) -> int:
    rows = []
    for entry in entries:
        entry.validate()
        rows.append(
            (
                entry.code,
                entry.status,
                entry.batch,
                entry.checked_on.isoformat() if entry.checked_on else None,
                entry.note,
                1 if entry.backtest_eligible else 0,
                entry.backtest_exclusion_code,
                entry.backtest_exclusion_reason,
            )
        )
    if not rows:
        return 0
    placeholders = ", ".join("?" for _ in _COVERAGE_COLUMNS)
    sql = (
        f"INSERT INTO corporate_action_coverage ({', '.join(_COVERAGE_COLUMNS)}) "
        f"VALUES ({placeholders}) "
        "ON CONFLICT(code) DO UPDATE SET "
        + ", ".join(f"{col} = excluded.{col}" for col in _COVERAGE_COLUMNS[1:])
    )
    with conn:
        conn.executemany(sql, rows)
    return len(rows)


def ensure_uncollected(conn: sqlite3.Connection, codes: Iterable[str], note: str | None = None) -> int:
    """为尚未在台账里的代码补 uncollected 行；不覆盖已有状态。"""
    before = count_coverage(conn)
    rows = [(code, "uncollected", "none", None, note) for code in codes]
    if rows:
        with conn:
            conn.executemany(
                "INSERT OR IGNORE INTO corporate_action_coverage "
                "(code, status, batch, checked_on, note) VALUES (?, ?, ?, ?, ?)",
                rows,
            )
    return count_coverage(conn) - before


def query_coverage(
    conn: sqlite3.Connection,
    *,
    code: str | None = None,
    status: str | None = None,
    batch: str | None = None,
) -> list[CoverageEntry]:
    clauses: list[str] = []
    params: list = []
    if code is not None:
        clauses.append("code = ?")
        params.append(code)
    if status is not None:
        if status not in COVERAGE_STATUSES:
            raise ValueError(f"未知覆盖状态: {status!r}")
        clauses.append("status = ?")
        params.append(status)
    if batch is not None:
        clauses.append("batch = ?")
        params.append(batch)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    sql = (
        f"SELECT {', '.join(_COVERAGE_COLUMNS)} FROM corporate_action_coverage{where} "
        "ORDER BY code"
    )
    return [
        CoverageEntry(
            code=row["code"],
            status=row["status"],
            batch=row["batch"],
            checked_on=(
                date.fromisoformat(row["checked_on"]) if row["checked_on"] else None),
            note=row["note"],
            backtest_eligible=bool(row["backtest_eligible"]),
            backtest_exclusion_code=row["backtest_exclusion_code"],
            backtest_exclusion_reason=row["backtest_exclusion_reason"],
        )
        for row in conn.execute(sql, params)
    ]


def count_coverage(
    conn: sqlite3.Connection,
    *,
    status: str | None = None,
    batch: str | None = None,
) -> int:
    clauses: list[str] = []
    params: list = []
    if status is not None:
        if status not in COVERAGE_STATUSES:
            raise ValueError(f"未知覆盖状态: {status!r}")
        clauses.append("status = ?")
        params.append(status)
    if batch is not None:
        clauses.append("batch = ?")
        params.append(batch)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return int(conn.execute(
        f"SELECT COUNT(*) FROM corporate_action_coverage{where}", params).fetchone()[0])


def coverage_digest(conn: sqlite3.Connection) -> str:
    sql = (
        f"SELECT {', '.join(_COVERAGE_COLUMNS)} FROM corporate_action_coverage "
        "ORDER BY code"
    )
    hasher = hashlib.sha256()
    for row in conn.execute(sql):
        line = "|".join(repr(row[col]) for col in _COVERAGE_COLUMNS) + "\n"
        hasher.update(line.encode("utf-8"))
    return hasher.hexdigest()


# ---------- v4：增量状态（ingest_state / qfq_state） ----------

def upsert_ingest_state(conn: sqlite3.Connection, pairs: Iterable[tuple[str, date]]) -> int:
    """记录每只票 raw 已检查到的目标交易日（空数据/停牌也记）。"""
    rows = [(code, day.isoformat()) for code, day in pairs]
    if not rows:
        return 0
    with conn:
        conn.executemany(
            "INSERT INTO ingest_state(code, raw_checked_through) VALUES(?, ?) "
            "ON CONFLICT(code) DO UPDATE SET raw_checked_through = excluded.raw_checked_through",
            rows,
        )
    return len(rows)


def query_ingest_state(conn: sqlite3.Connection) -> dict[str, date]:
    return {
        row[0]: date.fromisoformat(row[1])
        for row in conn.execute(
            "SELECT code, raw_checked_through FROM ingest_state "
            "WHERE raw_checked_through IS NOT NULL")
    }


def bars_code_digest(conn: sqlite3.Connection, code: str, *, adjust: str = ADJUST_RAW) -> str:
    """单只票 raw 日线内容指纹（用于判断 qfq 输入是否变化）。"""
    sql = (
        f"SELECT {', '.join(_BAR_COLUMNS)} FROM bars "
        "WHERE code = ? AND adjust = ? ORDER BY trade_date"
    )
    hasher = hashlib.sha256()
    for row in conn.execute(sql, (code, adjust)):
        line = "|".join(repr(row[col]) for col in _BAR_COLUMNS) + "\n"
        hasher.update(line.encode("utf-8"))
    return hasher.hexdigest()


def actions_code_digest(conn: sqlite3.Connection, code: str) -> str:
    """单只票公司行为内容指纹（用于判断 qfq 是否需要因事件修正而重算）。"""
    sql = (
        f"SELECT {', '.join(_ACTION_COLUMNS)} FROM corporate_actions "
        "WHERE code = ? ORDER BY ex_date, action_type"
    )
    hasher = hashlib.sha256()
    for row in conn.execute(sql, (code,)):
        line = "|".join(repr(row[col]) for col in _ACTION_COLUMNS) + "\n"
        hasher.update(line.encode("utf-8"))
    return hasher.hexdigest()


def upsert_qfq_state(
    conn: sqlite3.Connection,
    code: str,
    *,
    basis_date: date,
    raw_digest: str,
    actions_digest: str,
    formula_version: str,
) -> None:
    with conn:
        conn.execute(
            "INSERT INTO qfq_state(code, basis_date, raw_digest, actions_digest, formula_version) "
            "VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(code) DO UPDATE SET basis_date = excluded.basis_date, "
            "raw_digest = excluded.raw_digest, actions_digest = excluded.actions_digest, "
            "formula_version = excluded.formula_version",
            (code, basis_date.isoformat(), raw_digest, actions_digest, formula_version),
        )


def get_qfq_state(conn: sqlite3.Connection, code: str) -> dict | None:
    row = conn.execute(
        "SELECT code, basis_date, raw_digest, actions_digest, formula_version "
        "FROM qfq_state WHERE code = ?", (code,)).fetchone()
    if row is None:
        return None
    return {
        "code": row["code"],
        "basis_date": row["basis_date"],
        "raw_digest": row["raw_digest"],
        "actions_digest": row["actions_digest"],
        "formula_version": row["formula_version"],
    }


def delete_qfq_state(conn: sqlite3.Connection, code: str) -> None:
    with conn:
        conn.execute("DELETE FROM qfq_state WHERE code = ?", (code,))


def delete_qfq_state_not_in(conn: sqlite3.Connection, codes: set[str]) -> int:
    existing = [row[0] for row in conn.execute("SELECT code FROM qfq_state")]
    stale = [code for code in existing if code not in codes]
    if not stale:
        return 0
    with conn:
        conn.executemany("DELETE FROM qfq_state WHERE code = ?", [(c,) for c in stale])
    return len(stale)


# ---------- v6：沪深300 point-in-time 成分/调整/个股生命周期 ----------

def upsert_index_adjustments(conn: sqlite3.Connection, adjustments: Iterable[dict]) -> int:
    rows = []
    for item in adjustments:
        rows.append((
            item["index_code"],
            item["announcement_date"],
            item["effective_date"],
            item["event_type"],
            str(item["announcement_id"]),
            item.get("announcement_url"),
            item.get("attachment_url"),
            item.get("reason"),
            json.dumps(sorted(item.get("removed", [])), ensure_ascii=False),
            json.dumps(sorted(item.get("added", [])), ensure_ascii=False),
            item.get("source_note"),
        ))
    if not rows:
        return 0
    sql = (
        "INSERT INTO index_adjustments (index_code, announcement_date, effective_date, "
        "event_type, announcement_id, announcement_url, attachment_url, reason, "
        "removed_codes, added_codes, source_note) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(index_code, effective_date, announcement_id) DO UPDATE SET "
        "announcement_date=excluded.announcement_date, event_type=excluded.event_type, "
        "announcement_url=excluded.announcement_url, attachment_url=excluded.attachment_url, "
        "reason=excluded.reason, removed_codes=excluded.removed_codes, "
        "added_codes=excluded.added_codes, source_note=excluded.source_note"
    )
    with conn:
        conn.executemany(sql, rows)
    return len(rows)


def query_index_adjustments(
    conn: sqlite3.Connection, *, index_code: str | None = None
) -> list[dict]:
    where = " WHERE index_code = ?" if index_code is not None else ""
    params = [index_code] if index_code is not None else []
    sql = (
        "SELECT index_code, announcement_date, effective_date, event_type, announcement_id, "
        "announcement_url, attachment_url, reason, removed_codes, added_codes, source_note "
        f"FROM index_adjustments{where} ORDER BY index_code, effective_date, announcement_id"
    )
    out = []
    for row in conn.execute(sql, params):
        item = dict(row)
        item["removed"] = json.loads(item.pop("removed_codes"))
        item["added"] = json.loads(item.pop("added_codes"))
        out.append(item)
    return out


def upsert_stock_life(conn: sqlite3.Connection, stocks: Iterable[dict]) -> int:
    rows = [
        (
            item["code"], item.get("name"), item["listing_date"], item.get("delisting_date"),
            item.get("delisting_reason"), item.get("delisting_source"),
            1 if item.get("price_data_available") else 0,
            item.get("price_data_source"), item.get("price_data_note"),
            item.get("backtest_eligibility"), item.get("eligibility_reason"),
            item.get("listing_source"),
        )
        for item in stocks
    ]
    if not rows:
        return 0
    sql = (
        "INSERT INTO stock_life (code, name, listing_date, delisting_date, delisting_reason, "
        "delisting_source, price_data_available, price_data_source, price_data_note, "
        "backtest_eligibility, eligibility_reason, listing_source) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(code) DO UPDATE SET name=excluded.name, listing_date=excluded.listing_date, "
        "delisting_date=excluded.delisting_date, delisting_reason=excluded.delisting_reason, "
        "delisting_source=excluded.delisting_source, "
        "price_data_available=excluded.price_data_available, "
        "price_data_source=excluded.price_data_source, price_data_note=excluded.price_data_note, "
        "backtest_eligibility=excluded.backtest_eligibility, "
        "eligibility_reason=excluded.eligibility_reason, listing_source=excluded.listing_source"
    )
    with conn:
        conn.executemany(sql, rows)
    return len(rows)


def query_stock_life(
    conn: sqlite3.Connection, *, code: str | None = None
) -> list[dict]:
    where = " WHERE code = ?" if code is not None else ""
    params = [code] if code is not None else []
    sql = (
        "SELECT code, name, listing_date, delisting_date, delisting_reason, delisting_source, "
        "price_data_available, price_data_source, price_data_note, backtest_eligibility, "
        "eligibility_reason, listing_source "
        f"FROM stock_life{where} ORDER BY code"
    )
    return [dict(row) for row in conn.execute(sql, params)]


def replace_index_membership(
    conn: sqlite3.Connection, index_code: str, rows: Iterable[tuple[str, str]]
) -> int:
    """写入某指数每日成分（rows: (trade_date_iso, code)），先清空该指数旧行。"""
    data = [(index_code, day, code) for day, code in rows]
    with conn:
        conn.execute("DELETE FROM index_membership WHERE index_code = ?", (index_code,))
        conn.executemany(
            "INSERT INTO index_membership (index_code, trade_date, code) VALUES (?,?,?)",
            data,
        )
    return len(data)


def query_index_membership(
    conn: sqlite3.Connection,
    *,
    index_code: str = "000300.SH",
    trade_date: str | None = None,
    code: str | None = None,
) -> list[str]:
    clauses = ["index_code = ?"]
    params: list = [index_code]
    if trade_date is not None:
        clauses.append("trade_date = ?")
        params.append(trade_date)
    if code is not None:
        clauses.append("code = ?")
        params.append(code)
    sql = (
        "SELECT code FROM index_membership WHERE " + " AND ".join(clauses)
        + " ORDER BY trade_date, code"
    )
    return [row[0] for row in conn.execute(sql, params)]


def index_membership_dates(conn: sqlite3.Connection, index_code: str = "000300.SH") -> list[str]:
    return [row[0] for row in conn.execute(
        "SELECT DISTINCT trade_date FROM index_membership WHERE index_code = ? "
        "ORDER BY trade_date", (index_code,))]


def index_membership_digest(conn: sqlite3.Connection, index_code: str = "000300.SH") -> str:
    hasher = hashlib.sha256()
    for row in conn.execute(
        "SELECT trade_date, code FROM index_membership WHERE index_code = ? "
        "ORDER BY trade_date, code", (index_code,)
    ):
        hasher.update(f"{row[0]}|{row[1]}\n".encode())
    return hasher.hexdigest()


def index_adjustments_digest(conn: sqlite3.Connection) -> str:
    hasher = hashlib.sha256()
    for item in query_index_adjustments(conn):
        line = "|".join([
            item["index_code"], item["announcement_date"], item["effective_date"],
            item["event_type"], item["announcement_id"],
            ",".join(item["removed"]), ",".join(item["added"]),
        ])
        hasher.update((line + "\n").encode())
    return hasher.hexdigest()


def stock_life_digest(conn: sqlite3.Connection) -> str:
    hasher = hashlib.sha256()
    for item in query_stock_life(conn):
        line = "|".join(str(item[key]) for key in (
            "code", "listing_date", "delisting_date", "price_data_available",
            "backtest_eligibility", "eligibility_reason", "price_data_note",
            "listing_source"))
        hasher.update((line + "\n").encode())
    return hasher.hexdigest()


# ---------- v7：公司行为检索日志（no_event 可复现检索记录） ----------

_SEARCH_LOG_COLUMNS = (
    "code", "batch", "keywords", "date_from", "date_to", "raw_hits",
    "implementation_hits", "rights_hits", "keyword_hits", "status", "checked_on", "note",
)


def upsert_action_search_log(conn: sqlite3.Connection, rows: Iterable[dict]) -> int:
    data = []
    for item in rows:
        data.append((
            item["code"], item.get("batch", "csi300"), item["keywords"],
            item["date_from"], item["date_to"], int(item.get("raw_hits", 0)),
            int(item.get("implementation_hits", 0)), int(item.get("rights_hits", 0)),
            json.dumps(item.get("keyword_hits") or {}, ensure_ascii=False, sort_keys=True),
            item["status"], item.get("checked_on"), item.get("note"),
        ))
    if not data:
        return 0
    sql = (
        f"INSERT INTO action_search_log ({', '.join(_SEARCH_LOG_COLUMNS)}) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET "
        + ", ".join(f"{col}=excluded.{col}" for col in _SEARCH_LOG_COLUMNS[1:])
    )
    with conn:
        conn.executemany(sql, data)
    return len(data)


def query_action_search_log(
    conn: sqlite3.Connection, *, code: str | None = None
) -> list[dict]:
    where = " WHERE code = ?" if code is not None else ""
    params = [code] if code is not None else []
    sql = (
        f"SELECT {', '.join(_SEARCH_LOG_COLUMNS)} FROM action_search_log{where} "
        "ORDER BY code"
    )
    out = []
    for row in conn.execute(sql, params):
        item = dict(row)
        item["keyword_hits"] = json.loads(item["keyword_hits"]) if item["keyword_hits"] else {}
        out.append(item)
    return out


def action_search_log_digest(conn: sqlite3.Connection) -> str:
    hasher = hashlib.sha256()
    for row in conn.execute(
        f"SELECT {', '.join(_SEARCH_LOG_COLUMNS)} FROM action_search_log ORDER BY code"
    ):
        hasher.update(("|".join(str(v) for v in row) + "\n").encode())
    return hasher.hexdigest()
