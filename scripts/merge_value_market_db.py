"""合并活跃股库与退市股库，生成全市场研究库（供同一引擎回测）。

只读 data/value_full.db 与 data/value_delisted.db；写出 data/value_market.db（运行期产物）。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion.value_pilot import store  # noqa: E402

ACTIVE_DB = ROOT / "data" / "value_full.db"
DELISTED_DB = ROOT / "data" / "value_delisted.db"
MARKET_DB = ROOT / "data" / "value_market.db"

TABLES = (
    "stocks", "stock_life", "risk_status", "source_status", "share_capital",
    "financial_reports", "valuation_daily", "valuation_suspension_removed",
    "raw_bars", "corporate_actions", "corporate_action_status",
    "benchmark_h00985", "validation_log", "schema_meta",
)


def _table_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def merge_databases(active_db: Path, delisted_db: Path, out_db: Path) -> dict[str, Any]:
    if out_db.exists():
        out_db.unlink()
    out = store.connect(out_db)
    store.init_schema(out)
    out.execute("PRAGMA journal_mode=WAL")
    out.execute("PRAGMA synchronous=NORMAL")
    summary: dict[str, Any] = {}
    for label, src_path in (("active", active_db), ("delisted", delisted_db)):
        src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
        src.row_factory = sqlite3.Row
        src_tables = {r[0] for r in src.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for table in TABLES:
            if table not in src_tables:
                continue
            cols = _table_columns(src, table)
            out_cols = set(_table_columns(out, table))
            cols = [c for c in cols if c in out_cols]
            if not cols:
                continue
            col_sql = ",".join(cols)
            placeholders = ",".join("?" * len(cols))
            rows = src.execute(f"SELECT {col_sql} FROM {table}").fetchall()
            if table == "validation_log":
                # 两库校验同名：退市库改名保留，避免覆盖活跃库
                renamed = []
                for r in rows:
                    row = [r[c] for c in cols]
                    if label == "delisted":
                        idx = cols.index("check_name")
                        row[idx] = f"delisted_{row[idx]}"
                    renamed.append(tuple(row))
                rows = renamed
            if rows:
                out.executemany(
                    f"INSERT OR REPLACE INTO {table} ({col_sql}) VALUES ({placeholders})", rows)
            summary[f"{label}.{table}"] = len(rows)
        src.close()
    out.commit()
    counts = {}
    for table in ("stocks", "stock_life", "valuation_daily", "financial_reports",
                  "corporate_actions", "raw_bars", "benchmark_h00985"):
        counts[table] = out.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    status = dict(out.execute(
        "SELECT status, COUNT(*) FROM stock_life GROUP BY status").fetchall())
    out.close()
    return {"copied": summary, "counts": counts, "stock_life_status": status}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--active", type=Path, default=ACTIVE_DB)
    parser.add_argument("--delisted", type=Path, default=DELISTED_DB)
    parser.add_argument("--out", type=Path, default=MARKET_DB)
    args = parser.parse_args()
    res = merge_databases(args.active, args.delisted, args.out)
    print(f"[merge] out={args.out}")
    print(f"[merge] counts={res['counts']}")
    print(f"[merge] stock_life_status={res['stock_life_status']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
