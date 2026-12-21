"""value_pilot300.db 的 schema 与写入（只做加法建表；raw 库/pit.db 只读）。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Mapping

SCHEMA_VERSION = 1

_DDL = [
    "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """
    CREATE TABLE IF NOT EXISTS stocks (
        code TEXT PRIMARY KEY,
        name TEXT,
        board TEXT,
        list_date TEXT,
        delist_date TEXT,
        status TEXT,
        is_financial INTEGER NOT NULL DEFAULT 0,
        financial_subtype TEXT,
        industry TEXT,
        industry_csrc TEXT,
        org_type TEXT,
        org_id TEXT,
        strata_json TEXT,
        notes_json TEXT,
        source TEXT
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
    CREATE TABLE IF NOT EXISTS stock_life (
        code TEXT PRIMARY KEY,
        list_date TEXT,
        delist_date TEXT,
        board TEXT NOT NULL,
        status TEXT NOT NULL,
        source TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS risk_status (
        code TEXT NOT NULL,
        start_date TEXT NOT NULL,
        end_date TEXT,
        type TEXT NOT NULL,
        source TEXT NOT NULL,
        PRIMARY KEY (code, start_date, type)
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
    CREATE TABLE IF NOT EXISTS share_capital (
        code TEXT NOT NULL,
        end_date TEXT NOT NULL,
        notice_date TEXT NOT NULL,
        total_shares REAL NOT NULL,
        float_shares REAL,
        source TEXT NOT NULL,
        PRIMARY KEY (code, end_date, notice_date)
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
        announcement_date TEXT,
        announcement_id TEXT,
        announcement_url TEXT,
        description TEXT,
        source TEXT NOT NULL,
        verification_json TEXT,
        PRIMARY KEY (code, ex_date, action_type)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS corporate_action_status (
        code TEXT PRIMARY KEY,
        status TEXT NOT NULL,
        detail TEXT,
        events_n INTEGER NOT NULL DEFAULT 0,
        search_log_json TEXT,
        checked_on TEXT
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
    CREATE TABLE IF NOT EXISTS validation_log (
        check_name TEXT PRIMARY KEY,
        n INTEGER,
        summary_json TEXT
    )
    """,
]

_PK = {
    "stocks": ("code",),
    "source_status": ("code", "source"),
    "stock_life": ("code",),
    "risk_status": ("code", "start_date", "type"),
    "financial_reports": ("code", "report_date"),
    "share_capital": ("code", "end_date", "notice_date"),
    "valuation_daily": ("code", "trade_date"),
    "valuation_suspension_removed": ("code", "trade_date"),
    "raw_bars": ("code", "trade_date"),
    "corporate_actions": ("code", "ex_date", "action_type"),
    "corporate_action_status": ("code",),
    "benchmark_h00985": ("trade_date",),
    "validation_log": ("check_name",),
}


def connect(path: Path | str, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    else:
        conn = sqlite3.connect(str(path))
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA foreign_keys=ON")
    conn.row_factory = sqlite3.Row
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    for ddl in _DDL:
        conn.execute(ddl)
    conn.execute(
        "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()


def _adapt(value: Any) -> Any:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return value


def upsert(conn: sqlite3.Connection, table: str, columns: Iterable[str], rows: Iterable[Mapping[str, Any]]) -> int:
    cols = tuple(columns)
    placeholders = ",".join("?" for _ in cols)
    keys = _PK[table]
    updating = [c for c in cols if c not in keys]
    if updating:
        conflict = " ON CONFLICT(" + ",".join(keys) + ") DO UPDATE SET " + ",".join(
            f"{c}=excluded.{c}" for c in updating)
    else:
        conflict = " ON CONFLICT(" + ",".join(keys) + ") DO NOTHING"
    sql = f"INSERT INTO {table} ({','.join(cols)}) VALUES ({placeholders}){conflict}"
    count = 0
    for row in rows:
        conn.execute(sql, [_adapt(row.get(c)) for c in cols])
        count += 1
    conn.commit()
    return count


STOCK_COLS = (
    "code", "name", "board", "list_date", "delist_date", "status", "is_financial",
    "financial_subtype", "industry", "industry_csrc", "org_type", "org_id",
    "strata_json", "notes_json", "source",
)
SOURCE_STATUS_COLS = ("code", "source", "status", "detail")
STOCK_LIFE_COLS = ("code", "list_date", "delist_date", "board", "status", "source")
RISK_COLS = ("code", "start_date", "end_date", "type", "source")
REPORT_COLS = (
    "code", "report_date", "report_type", "notice_date", "effective_date",
    "notice_consistency", "org_type", "roe_weighted", "roic", "debt_ratio",
    "revenue", "parent_net_profit", "total_profit", "income_tax", "total_assets",
    "total_liabilities", "total_equity", "total_parent_equity", "netcash_operate",
    "construct_long_asset", "free_cash_flow", "source",
)
VALUATION_COLS = (
    "code", "trade_date", "close_price", "pe_ttm", "pb_mrq", "total_market_cap",
    "float_market_cap", "total_shares", "free_shares_a", "change_rate", "board_name", "source",
)
REMOVED_COLS = (
    "code", "trade_date", "close_price", "pe_ttm", "pb_mrq", "total_market_cap", "source", "reason",
)
RAW_COLS = ("code", "trade_date", "open", "high", "low", "close", "volume", "amount", "source")
ACTION_COLS = (
    "code", "ex_date", "action_type", "cash_per_share", "share_ratio", "rights_price",
    "rights_ratio", "record_date", "announcement_date", "announcement_id",
    "announcement_url", "description", "source", "verification_json",
)
ACTION_STATUS_COLS = ("code", "status", "detail", "events_n", "search_log_json", "checked_on")
BENCHMARK_COLS = ("trade_date", "close", "change_pct", "source")
VALIDATION_COLS = ("check_name", "n", "summary_json")
SHARE_CAPITAL_COLS = ("code", "end_date", "notice_date", "total_shares", "float_shares", "source")


def upsert_stocks(conn, rows): return upsert(conn, "stocks", STOCK_COLS, rows)
def upsert_source_status(conn, rows): return upsert(conn, "source_status", SOURCE_STATUS_COLS, rows)
def upsert_stock_life(conn, rows): return upsert(conn, "stock_life", STOCK_LIFE_COLS, rows)
def upsert_risk_status(conn, rows): return upsert(conn, "risk_status", RISK_COLS, rows)
def upsert_reports(conn, rows): return upsert(conn, "financial_reports", REPORT_COLS, rows)
def upsert_share_capital(conn, rows): return upsert(conn, "share_capital", SHARE_CAPITAL_COLS, rows)
def upsert_valuation(conn, rows): return upsert(conn, "valuation_daily", VALUATION_COLS, rows)
def insert_removed(conn, rows): return upsert(conn, "valuation_suspension_removed", REMOVED_COLS, rows)
def upsert_raw_bars(conn, rows): return upsert(conn, "raw_bars", RAW_COLS, rows)
def upsert_actions(conn, rows): return upsert(conn, "corporate_actions", ACTION_COLS, rows)
def upsert_action_status(conn, rows): return upsert(conn, "corporate_action_status", ACTION_STATUS_COLS, rows)
def upsert_benchmark(conn, rows): return upsert(conn, "benchmark_h00985", BENCHMARK_COLS, rows)
def upsert_validation(conn, rows): return upsert(conn, "validation_log", VALIDATION_COLS, rows)
