"""价投 PoC 临时库 schema 与写入（只做加法：CREATE TABLE IF NOT EXISTS）。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Mapping

SCHEMA_VERSION = 1

_DDL = [
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stocks (
        code TEXT PRIMARY KEY,
        name TEXT,
        board TEXT,
        group_name TEXT,
        tags_json TEXT,
        listing_date TEXT,
        listing_source TEXT,
        delisting_date TEXT,
        delisting_reason TEXT,
        delisting_source TEXT,
        industry TEXT,
        industry_csrc TEXT,
        is_financial INTEGER NOT NULL DEFAULT 0,
        financial_subtype TEXT,
        org_type TEXT,
        org_id TEXT,
        note TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS source_status (
        code TEXT NOT NULL,
        source TEXT NOT NULL,
        status TEXT NOT NULL,
        detail TEXT,
        PRIMARY KEY (code, source)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS valuation_daily (
        code TEXT NOT NULL,
        trade_date TEXT NOT NULL,
        close_price REAL,
        pe_ttm REAL,
        pb_mrq REAL,
        total_market_cap REAL,
        float_market_cap REAL,
        total_shares REAL,
        free_shares_a REAL,
        change_rate REAL,
        board_name TEXT,
        source TEXT NOT NULL,
        PRIMARY KEY (code, trade_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS valuation_suspension_removed (
        code TEXT NOT NULL,
        trade_date TEXT NOT NULL,
        close_price REAL,
        pe_ttm REAL,
        pb_mrq REAL,
        total_market_cap REAL,
        source TEXT NOT NULL,
        reason TEXT NOT NULL,
        PRIMARY KEY (code, trade_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS raw_bars (
        code TEXT NOT NULL,
        trade_date TEXT NOT NULL,
        open REAL,
        high REAL,
        low REAL,
        close REAL,
        volume INTEGER,
        amount REAL,
        source TEXT NOT NULL,
        PRIMARY KEY (code, trade_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS financial_reports (
        code TEXT NOT NULL,
        report_date TEXT NOT NULL,
        report_type TEXT,
        notice_date TEXT,
        effective_date TEXT,
        notice_consistency TEXT,
        org_type TEXT,
        roe_weighted REAL,
        roic REAL,
        debt_ratio REAL,
        revenue REAL,
        parent_net_profit REAL,
        total_profit REAL,
        income_tax REAL,
        total_assets REAL,
        total_liabilities REAL,
        total_equity REAL,
        total_parent_equity REAL,
        netcash_operate REAL,
        construct_long_asset REAL,
        free_cash_flow REAL,
        source TEXT NOT NULL,
        PRIMARY KEY (code, report_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS corporate_actions (
        code TEXT NOT NULL,
        ex_date TEXT NOT NULL,
        action_type TEXT NOT NULL CHECK (
            action_type IN ('cash_dividend', 'bonus_share', 'transfer_share', 'rights_issue')),
        cash_per_share REAL,
        share_ratio REAL,
        rights_price REAL,
        rights_ratio REAL,
        record_date TEXT,
        plan_notice_date TEXT,
        announcement_date TEXT,
        description TEXT,
        announcement_id TEXT,
        announcement_url TEXT,
        source TEXT NOT NULL,
        PRIMARY KEY (code, ex_date, action_type)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS risk_status (
        code TEXT NOT NULL,
        effective_date TEXT NOT NULL,
        is_st INTEGER NOT NULL CHECK (is_st IN (0, 1)),
        label TEXT,
        reason TEXT,
        announcement_id TEXT,
        announcement_url TEXT,
        source TEXT NOT NULL,
        PRIMARY KEY (code, effective_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS benchmark_h00985 (
        trade_date TEXT PRIMARY KEY,
        close REAL NOT NULL,
        change_pct REAL,
        source TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rule_results (
        code TEXT NOT NULL,
        as_of TEXT NOT NULL,
        rule_name TEXT NOT NULL,
        status TEXT NOT NULL,
        value_json TEXT,
        threshold TEXT,
        threshold_label TEXT NOT NULL,
        detail TEXT,
        missing_reason TEXT,
        PRIMARY KEY (code, as_of, rule_name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS validation_log (
        check_name TEXT PRIMARY KEY,
        n INTEGER,
        summary_json TEXT
    )
    """,
]


def connect(path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=DELETE")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """只做加法建表；重复执行幂等，不删表、不重建。"""
    for ddl in _DDL:
        conn.execute(ddl)
    conn.execute(
        "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()


_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    "stocks": ("code",),
    "source_status": ("code", "source"),
    "valuation_daily": ("code", "trade_date"),
    "valuation_suspension_removed": ("code", "trade_date"),
    "raw_bars": ("code", "trade_date"),
    "financial_reports": ("code", "report_date"),
    "corporate_actions": ("code", "ex_date", "action_type"),
    "risk_status": ("code", "effective_date"),
    "benchmark_h00985": ("trade_date",),
    "rule_results": ("code", "as_of", "rule_name"),
    "validation_log": ("check_name",),
}


def _upsert(conn: sqlite3.Connection, table: str, columns: tuple[str, ...], rows: Iterable[Mapping[str, Any]]) -> int:
    placeholders = ",".join("?" for _ in columns)
    keys = _PRIMARY_KEYS[table]
    updating = [c for c in columns if c not in keys]
    conflict = ""
    if updating:
        conflict = " ON CONFLICT(" + ",".join(keys) + ") DO UPDATE SET " + ",".join(
            f"{c}=excluded.{c}" for c in updating)
    else:
        conflict = " ON CONFLICT(" + ",".join(keys) + ") DO NOTHING"
    sql = (
        f"INSERT INTO {table} ({','.join(columns)}) VALUES ({placeholders}){conflict}"
    )
    count = 0
    for row in rows:
        values = [_adapt(row.get(col)) for col in columns]
        conn.execute(sql, values)
        count += 1
    conn.commit()
    return count


def _adapt(value: Any) -> Any:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return value


STOCK_COLUMNS = (
    "code", "name", "board", "group_name", "tags_json", "listing_date", "listing_source",
    "delisting_date", "delisting_reason", "delisting_source", "industry", "industry_csrc",
    "is_financial", "financial_subtype", "org_type", "org_id", "note",
)
SOURCE_STATUS_COLUMNS = ("code", "source", "status", "detail")
VALUATION_COLUMNS = (
    "code", "trade_date", "close_price", "pe_ttm", "pb_mrq", "total_market_cap",
    "float_market_cap", "total_shares", "free_shares_a", "change_rate", "board_name", "source",
)
REMOVED_COLUMNS = (
    "code", "trade_date", "close_price", "pe_ttm", "pb_mrq", "total_market_cap", "source", "reason",
)
RAW_COLUMNS = ("code", "trade_date", "open", "high", "low", "close", "volume", "amount", "source")
REPORT_COLUMNS = (
    "code", "report_date", "report_type", "notice_date", "effective_date", "notice_consistency",
    "org_type", "roe_weighted", "roic", "debt_ratio", "revenue", "parent_net_profit",
    "total_profit", "income_tax", "total_assets", "total_liabilities", "total_equity",
    "total_parent_equity", "netcash_operate", "construct_long_asset", "free_cash_flow", "source",
)
ACTION_COLUMNS = (
    "code", "ex_date", "action_type", "cash_per_share", "share_ratio", "rights_price",
    "rights_ratio", "record_date", "plan_notice_date", "announcement_date", "description",
    "announcement_id", "announcement_url", "source",
)
RISK_COLUMNS = (
    "code", "effective_date", "is_st", "label", "reason", "announcement_id",
    "announcement_url", "source",
)
BENCHMARK_COLUMNS = ("trade_date", "close", "change_pct", "source")
RULE_COLUMNS = (
    "code", "as_of", "rule_name", "status", "value_json", "threshold",
    "threshold_label", "detail", "missing_reason",
)
VALIDATION_COLUMNS = ("check_name", "n", "summary_json")


def upsert_stocks(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    return _upsert(conn, "stocks", STOCK_COLUMNS, rows)


def upsert_source_status(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    return _upsert(conn, "source_status", SOURCE_STATUS_COLUMNS, rows)


def upsert_valuation(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    return _upsert(conn, "valuation_daily", VALUATION_COLUMNS, rows)


def insert_removed(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    return _upsert(conn, "valuation_suspension_removed", REMOVED_COLUMNS, rows)


def upsert_raw_bars(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    return _upsert(conn, "raw_bars", RAW_COLUMNS, rows)


def upsert_financial_reports(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    return _upsert(conn, "financial_reports", REPORT_COLUMNS, rows)


def upsert_actions(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    return _upsert(conn, "corporate_actions", ACTION_COLUMNS, rows)


def upsert_risk_status(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    return _upsert(conn, "risk_status", RISK_COLUMNS, rows)


def upsert_benchmark(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    return _upsert(conn, "benchmark_h00985", BENCHMARK_COLUMNS, rows)


def upsert_rule_results(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    return _upsert(conn, "rule_results", RULE_COLUMNS, rows)


def upsert_validation(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    return _upsert(conn, "validation_log", VALIDATION_COLUMNS, rows)


def reset_poc_db(path: Path) -> sqlite3.Connection:
    """仅用于临时 PoC 库：删掉重建是用户明确要求“全部写入临时库”的本次产物。"""
    if path.exists():
        path.unlink()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    init_schema(conn)
    return conn
