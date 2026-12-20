"""PIT 库（data/pit.db）表结构与查询：stock_life / risk_status。

只建两张表、只做加法；不改 raw 库。
日期语义：
* stock_life：list_date <= day 且 (delist_date IS NULL 或 day < delist_date) 视为上市；
* risk_status：start_date <= day 且 (end_date IS NULL 或 day < end_date) 视为风险警示。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Iterable, Mapping

PIT_SCHEMA_VERSION = 1

_DATE_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"

_STOCK_LIFE_DDL = f"""
CREATE TABLE IF NOT EXISTS stock_life (
    code        TEXT PRIMARY KEY CHECK (length(code) = 6),
    list_date   TEXT CHECK (list_date IS NULL OR list_date GLOB '{_DATE_GLOB}'),
    delist_date TEXT CHECK (delist_date IS NULL OR delist_date GLOB '{_DATE_GLOB}'),
    board       TEXT NOT NULL CHECK (board IN ('沪主板', '深主板', '创业板', '科创板')),
    status      TEXT NOT NULL CHECK (status IN ('listed', 'delisted')),
    source      TEXT NOT NULL,
    CHECK (delist_date IS NULL OR list_date IS NULL OR delist_date >= list_date)
)
"""

_RISK_STATUS_DDL = f"""
CREATE TABLE IF NOT EXISTS risk_status (
    code       TEXT NOT NULL CHECK (length(code) = 6),
    start_date TEXT NOT NULL CHECK (start_date GLOB '{_DATE_GLOB}'),
    end_date   TEXT CHECK (end_date IS NULL OR end_date GLOB '{_DATE_GLOB}'),
    type       TEXT NOT NULL CHECK (type IN ('ST', '*ST')),
    source     TEXT NOT NULL,
    PRIMARY KEY (code, start_date, type),
    CHECK (end_date IS NULL OR end_date >= start_date)
)
"""

_META_DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""

_STOCK_LIFE_COLUMNS = ("code", "list_date", "delist_date", "board", "status", "source")
_RISK_COLUMNS = ("code", "start_date", "end_date", "type", "source")


def open_pit_db(path: str | Path, *, create: bool = True) -> sqlite3.Connection:
    path = Path(path)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    if create:
        init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute(_STOCK_LIFE_DDL)
        conn.execute(_RISK_STATUS_DDL)
        conn.execute(_META_DDL)
        conn.execute(
            "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(PIT_SCHEMA_VERSION),),
        )


def upsert_stock_life(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    payload = [
        (
            str(r["code"]),
            r.get("list_date"),
            r.get("delist_date"),
            str(r["board"]),
            str(r["status"]),
            str(r["source"]),
        )
        for r in rows
    ]
    if not payload:
        return 0
    sql = (
        f"INSERT INTO stock_life ({', '.join(_STOCK_LIFE_COLUMNS)}) "
        f"VALUES ({', '.join('?' for _ in _STOCK_LIFE_COLUMNS)}) "
        "ON CONFLICT(code) DO UPDATE SET "
        + ", ".join(f"{c} = excluded.{c}" for c in _STOCK_LIFE_COLUMNS[1:])
    )
    with conn:
        conn.executemany(sql, payload)
    return len(payload)


def upsert_risk_status(conn: sqlite3.Connection, rows: Iterable[Mapping[str, Any]]) -> int:
    payload = [
        (
            str(r["code"]),
            str(r["start_date"]),
            r.get("end_date"),
            str(r["type"]),
            str(r["source"]),
        )
        for r in rows
    ]
    if not payload:
        return 0
    sql = (
        f"INSERT INTO risk_status ({', '.join(_RISK_COLUMNS)}) "
        f"VALUES ({', '.join('?' for _ in _RISK_COLUMNS)}) "
        "ON CONFLICT(code, start_date, type) DO UPDATE SET "
        + ", ".join(f"{c} = excluded.{c}" for c in _RISK_COLUMNS[2:])
    )
    with conn:
        conn.executemany(sql, payload)
    return len(payload)


def query_stock_life(
    conn: sqlite3.Connection, *, code: str | None = None, status: str | None = None
) -> list[dict[str, Any]]:
    clauses, params = [], []
    if code is not None:
        clauses.append("code = ?")
        params.append(code)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT {', '.join(_STOCK_LIFE_COLUMNS)} FROM stock_life{where} ORDER BY code",
        params,
    )
    return [dict(row) for row in rows]


def query_risk_status(
    conn: sqlite3.Connection, *, code: str | None = None
) -> list[dict[str, Any]]:
    where, params = (" WHERE code = ?", [code]) if code is not None else ("", [])
    rows = conn.execute(
        f"SELECT {', '.join(_RISK_COLUMNS)} FROM risk_status{where} "
        "ORDER BY code, start_date, type",
        params,
    )
    return [dict(row) for row in rows]


def is_listed(conn: sqlite3.Connection, code: str, day: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM stock_life WHERE code = ? AND list_date IS NOT NULL "
        "AND list_date <= ? AND (delist_date IS NULL OR ? < delist_date) LIMIT 1",
        (code, day, day),
    ).fetchone()
    return row is not None


def is_risk_warning(conn: sqlite3.Connection, code: str, day: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM risk_status WHERE code = ? AND start_date <= ? "
        "AND (end_date IS NULL OR ? < end_date) LIMIT 1",
        (code, day, day),
    ).fetchone()
    return row is not None


def listed_codes_on(conn: sqlite3.Connection, day: str) -> set[str]:
    rows = conn.execute(
        "SELECT code FROM stock_life WHERE list_date IS NOT NULL AND list_date <= ? "
        "AND (delist_date IS NULL OR ? < delist_date)",
        (day, day),
    )
    return {row[0] for row in rows}


def risk_codes_on(conn: sqlite3.Connection, day: str) -> set[str]:
    rows = conn.execute(
        "SELECT DISTINCT code FROM risk_status WHERE start_date <= ? "
        "AND (end_date IS NULL OR ? < end_date)",
        (day, day),
    )
    return {row[0] for row in rows}


def validate_pit(conn: sqlite3.Connection) -> dict[str, Any]:
    """输出行数、覆盖数与缺口清单（只读查询）。"""
    total = int(conn.execute("SELECT COUNT(*) FROM stock_life").fetchone()[0])
    listed = int(conn.execute(
        "SELECT COUNT(*) FROM stock_life WHERE status = 'listed'").fetchone()[0])
    delisted = int(conn.execute(
        "SELECT COUNT(*) FROM stock_life WHERE status = 'delisted'").fetchone()[0])
    list_missing = [
        row[0] for row in conn.execute(
            "SELECT code FROM stock_life WHERE list_date IS NULL ORDER BY code")
    ]
    delist_missing = [
        row[0] for row in conn.execute(
            "SELECT code FROM stock_life WHERE status = 'delisted' AND delist_date IS NULL ORDER BY code")
    ]
    boards = {
        row[0]: int(row[1])
        for row in conn.execute("SELECT board, COUNT(*) FROM stock_life GROUP BY board ORDER BY board")
    }
    risk_rows = int(conn.execute("SELECT COUNT(*) FROM risk_status").fetchone()[0])
    risk_codes = int(conn.execute(
        "SELECT COUNT(DISTINCT code) FROM risk_status").fetchone()[0])
    risk_open = int(conn.execute(
        "SELECT COUNT(*) FROM risk_status WHERE end_date IS NULL").fetchone()[0])
    risk_by_type = {
        row[0]: int(row[1])
        for row in conn.execute("SELECT type, COUNT(*) FROM risk_status GROUP BY type ORDER BY type")
    }
    bad_delist = int(conn.execute(
        "SELECT COUNT(*) FROM stock_life WHERE delist_date IS NOT NULL "
        "AND delist_date < COALESCE(list_date, '0000-01-01')").fetchone()[0])
    return {
        "stock_life_rows": total,
        "listed_rows": listed,
        "delisted_rows": delisted,
        "boards": boards,
        "list_date_covered": total - len(list_missing),
        "list_date_missing": list_missing,
        "delist_date_covered": delisted - len(delist_missing),
        "delist_date_missing": delist_missing,
        "bad_delist_before_list": bad_delist,
        "risk_status_rows": risk_rows,
        "risk_status_codes": risk_codes,
        "risk_status_open": risk_open,
        "risk_status_closed": risk_rows - risk_open,
        "risk_status_by_type": risk_by_type,
    }
