"""把 v2 开跑前数据补齐项写入 value_market.db（先备份、只做加法更新）。

写入内容（按陆核 2026-12-22 复核意见）：
1. stocks.industry / stocks.is_financial：用东财 F10 当前 EM2016 一级行业补 5,438/5,438
   （含 216 只退市股），27 个一级行业，金融 123 只（活跃 114 + 退市 9）；
   标注非 PIT。
2. risk_status：补写 18 只缺 ST 记录退市股中能从巨潮公告解析出的区间
   （600145.SH、600321.SH、600705.SH 共 5 条）；其余 15 只标查不到，不伪造。

写入前自动备份到 data/backups/，并输出 docs/v2_data/industry_backfill_v1.json。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
from datetime import date
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from paper_trading import config as PC  # noqa: E402
DEFAULT_DB = PC.VALUE_MARKET_DB_PATH
DEFAULT_INPUTS = PC.V2_INPUTS_DB_PATH
DEFAULT_BACKUP_DIR = ROOT / "data" / "backups"
DEFAULT_JSON = ROOT / "docs" / "v2_data" / "industry_backfill_v1.json"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def apply_industry(conn: sqlite3.Connection, rows: Iterable[tuple[str, str | None]]) -> dict:
    """按 (code, industry_l1) 更新 stocks.industry / is_financial；返回统计。"""
    updated = 0
    financial = 0
    industries: set[str] = set()
    with conn:
        for code, industry_l1 in rows:
            l1 = (industry_l1 or "").strip() or None
            is_fin = 1 if l1 == "金融" else 0
            cur = conn.execute(
                "UPDATE stocks SET industry=?, is_financial=? WHERE code=?",
                (l1, is_fin, code),
            )
            if cur.rowcount:
                updated += 1
            if is_fin:
                financial += 1
            if l1:
                industries.add(l1)
    return {
        "updated": updated,
        "filled": updated,
        "l1_distinct": len(industries),
        "financial_total": financial,
    }


def apply_risk_intervals(conn: sqlite3.Connection, rows: Iterable[dict]) -> int:
    """把补出的 ST/*ST 区间写入 risk_status（INSERT OR REPLACE）。"""
    rows = list(rows)
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO risk_status (code, start_date, end_date, type, source) "
            "VALUES (?,?,?,?,?)",
            [(r["code"], r["start_date"], r["end_date"], r["type"], r["source"]) for r in rows],
        )
    return len(rows)


def load_inputs(inputs_db: Path) -> tuple[list[tuple[str, str | None]], list[dict], dict]:
    conn = sqlite3.connect(f"file:{inputs_db}?mode=ro", uri=True)
    industry_rows = [
        (r[0], r[1]) for r in conn.execute(
            "SELECT code, industry_l1 FROM stock_industry_current ORDER BY code")
    ]
    risk_rows: list[dict] = []
    st_status: dict[str, int] = {}
    for code, status, intervals_json in conn.execute(
        "SELECT code, status, intervals_json FROM delisted_st_supplement ORDER BY code"
    ):
        st_status[status] = st_status.get(status, 0) + 1
        if intervals_json:
            for iv in json.loads(intervals_json):
                risk_rows.append({"code": code, **iv})
    meta = {
        "industry_source": conn.execute(
            "SELECT source FROM stock_industry_current LIMIT 1").fetchone()[0],
        "st_status_counts": st_status,
    }
    conn.close()
    return industry_rows, risk_rows, meta


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--inputs-db", type=Path, default=DEFAULT_INPUTS)
    parser.add_argument("--backup-dir", type=Path, default=DEFAULT_BACKUP_DIR)
    parser.add_argument("--json", type=Path, default=DEFAULT_JSON)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    industry_rows, risk_rows, meta = load_inputs(args.inputs_db)
    print(f"[inputs] industry rows={len(industry_rows)} risk intervals={len(risk_rows)} "
          f"st_status={meta['st_status_counts']}")

    if not args.apply:
        print("[dry-run] 未加 --apply，不写库")
        return 0

    args.backup_dir.mkdir(parents=True, exist_ok=True)
    backup = args.backup_dir / "value_market_before_v2_data_fixes_20261222.db"
    if not backup.exists():
        print(f"[backup] 复制 {args.db} -> {backup} ...")
        shutil.copy2(args.db, backup)
    backup_sha = _sha256(backup)
    print(f"[backup] path={backup} sha256={backup_sha}")

    conn = sqlite3.connect(str(args.db))
    ind_stats = apply_industry(conn, industry_rows)
    inserted = apply_risk_intervals(conn, risk_rows)
    conn.close()

    # 写后核对
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    check = {
        "total_stocks": conn.execute("SELECT COUNT(*) FROM stocks").fetchone()[0],
        "industry_nonnull": conn.execute(
            "SELECT COUNT(*) FROM stocks WHERE industry IS NOT NULL AND TRIM(industry)!=''"
        ).fetchone()[0],
        "industry_l1_distinct": conn.execute(
            "SELECT COUNT(DISTINCT industry) FROM stocks WHERE industry IS NOT NULL AND TRIM(industry)!=''"
        ).fetchone()[0],
        "is_financial_total": conn.execute(
            "SELECT COUNT(*) FROM stocks WHERE is_financial=1").fetchone()[0],
        "is_financial_listed": conn.execute(
            "SELECT COUNT(*) FROM stocks WHERE is_financial=1 AND status='listed'").fetchone()[0],
        "is_financial_delisted": conn.execute(
            "SELECT COUNT(*) FROM stocks WHERE is_financial=1 AND status='delisted'").fetchone()[0],
        "risk_status_delisted_covered": conn.execute(
            "SELECT COUNT(DISTINCT r.code) FROM risk_status r JOIN stocks s ON s.code=r.code "
            "WHERE s.status='delisted'").fetchone()[0],
        "risk_status_types": dict(conn.execute(
            "SELECT type, COUNT(*) FROM risk_status GROUP BY type").fetchall()),
    }
    conn.close()

    doc = {
        "applied_on": date.today().isoformat(),
        "backup_path": str(backup),
        "backup_sha256": backup_sha,
        "industry": {
            **ind_stats,
            **{k: check[k] for k in (
                "total_stocks", "industry_nonnull", "industry_l1_distinct",
                "is_financial_total", "is_financial_listed", "is_financial_delisted")},
            "source": meta["industry_source"],
            "is_pit": False,
            "standard": "东财 F10 EM2016 一级行业（27 个）",
        },
        "risk_status_supplement": {
            "inserted_rows": inserted,
            "codes": sorted({r["code"] for r in risk_rows}),
            "st_supplement_status_counts": meta["st_status_counts"],
            "delisted_covered_after": check["risk_status_delisted_covered"],
            "risk_status_types": check["risk_status_types"],
        },
    }
    args.json.parent.mkdir(parents=True, exist_ok=True)
    args.json.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(doc, ensure_ascii=False, indent=2))
    print(f"[out] {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
