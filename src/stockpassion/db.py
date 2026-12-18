"""SQLite 落库层：建表、幂等写入、读取与内容指纹。

设计要点：
* bars 表唯一键 (code, trade_date, adjust)，重复写入同一份数据不产生新行；
* 表里不放抓取时间戳，抓取时间放在 trading_days.source / 文档记录里，
  保证"同一段数据两次落库"后内容完全一致、可逐字节比对；
* 只做加法（CREATE TABLE IF NOT EXISTS），不做破坏性迁移。
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterable
from datetime import date
from pathlib import Path

from stockpassion.calendar import TradingCalendar
from stockpassion.models import VALID_ADJUST, DailyBar

SCHEMA_VERSION = 1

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
    """建表并记录 schema 版本；幂等。"""
    with conn:
        conn.execute(_BARS_DDL)
        conn.execute(_TRADING_DAYS_DDL)
        conn.execute(_SCHEMA_META_DDL)
        conn.execute(
            "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(SCHEMA_VERSION),),
        )


def upsert_bars(conn: sqlite3.Connection, bars: Iterable[DailyBar]) -> int:
    """幂等写入日线，返回本次写入（含覆盖）的行数。"""
    rows = []
    for bar in bars:
        bar.validate()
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
