#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用 v2_inputs.db.stock_industry_current 的名称补 value_market.db.stocks.name。

- 不新增表、不改 schema；只 UPDATE stocks.name。
- 写前自动备份到 data/value_market_before_name_fill_20261223.db（已存在则复用不覆盖）。
- 核对：填写行数、NULL 行数、代码↔名称一对一、重名/错配。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from paper_trading import config as PC  # noqa: E402
DEFAULT_DB = PC.VALUE_MARKET_DB_PATH
DEFAULT_INPUTS = PC.V2_INPUTS_DB_PATH
DEFAULT_BACKUP = PC.DATA_DIR / "value_market_before_name_fill_20261223.db"
DEFAULT_REPORT = ROOT / "data" / "reports" / "name_fill_20261223.json"


def load_source_names(inputs_db: Path) -> dict[str, str]:
    conn = sqlite3.connect(f"file:{inputs_db}?mode=ro", uri=True)
    rows = list(conn.execute(
        "SELECT code, name FROM stock_industry_current ORDER BY code"))
    conn.close()
    names: dict[str, str] = {}
    for code, name in rows:
        text = (name or "").strip()
        if not text:
            raise ValueError(f"来源名称为空：{code}")
        names[code] = text
    return names


def fill_names(db: Path, inputs_db: Path, backup: Path, *, apply: bool) -> dict:
    source_names = load_source_names(inputs_db)
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    target_codes = [r[0] for r in conn.execute("SELECT code FROM stocks ORDER BY code")]
    before_names = dict(conn.execute("SELECT code, name FROM stocks"))
    conn.close()

    missing_source = sorted(set(target_codes) - set(source_names))
    extra_source = sorted(set(source_names) - set(target_codes))
    if missing_source:
        raise ValueError(f"来源缺少 {len(missing_source)} 个代码：{missing_source[:10]}")
    if extra_source:
        raise ValueError(f"来源多出 {len(extra_source)} 个代码：{extra_source[:10]}")

    planned = {code: source_names[code] for code in target_codes}
    pending = sum(1 for code in target_codes if before_names.get(code) != planned[code])
    if apply and pending:
        backup.parent.mkdir(parents=True, exist_ok=True)
        if not backup.exists():
            shutil.copy2(db, backup)
        wconn = sqlite3.connect(str(db))
        with wconn:
            wconn.executemany(
                "UPDATE stocks SET name=? WHERE code=?",
                [(planned[code], code) for code in target_codes],
            )
        wconn.close()

    # 核对（只读重开）
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = list(conn.execute("SELECT code, name FROM stocks"))
    conn.close()
    total = len(rows)
    null_rows = [c for c, n in rows if n is None]
    empty_rows = [c for c, n in rows if n is not None and str(n).strip() == ""]
    after = {c: n for c, n in rows}
    mismatched = [c for c in target_codes if after.get(c) != planned[c]]
    by_name: dict[str, list[str]] = {}
    for c, n in rows:
        by_name.setdefault(n, []).append(c)
    duplicate_names = {n: cs for n, cs in by_name.items() if n is not None and len(cs) > 1}
    return {
        "apply": apply,
        "db": str(db),
        "inputs_db": str(inputs_db),
        "backup": str(backup) if backup.exists() else None,
        "source_rows": len(source_names),
        "target_rows": total,
        "planned_update_rows": pending,
        "filled_rows": sum(1 for c in target_codes if after.get(c) == planned[c] and after.get(c) is not None),
        "null_rows_after": len(null_rows),
        "empty_rows_after": len(empty_rows),
        "mismatched_rows": len(mismatched),
        "mismatch_examples": mismatched[:10],
        "code_name_one_to_one": len(mismatched) == 0 and len(by_name) == total,
        "duplicate_name_rows": len(duplicate_names),
        "duplicate_name_examples": {k: v for k, v in list(duplicate_names.items())[:5]},
        "sample": [{"code": c, "name": after.get(c)} for c in target_codes[:3]],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="补 value_market.db.stocks.name")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--inputs-db", type=Path, default=DEFAULT_INPUTS)
    parser.add_argument("--backup", type=Path, default=DEFAULT_BACKUP)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    res = fill_names(args.db, args.inputs_db, args.backup, apply=args.apply)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
