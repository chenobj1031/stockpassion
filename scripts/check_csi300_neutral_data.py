"""第二步中性化数据可得性核查（只读研究库，不联网、不硬做）。

检查：
* 研究库是否存在行业分类、每日总股本/市值字段或表；
* corporate_actions.total_shares 的覆盖与密度（是否足以构造每日 PIT 总股本）；
* 回测域 410 只、960 个交易日的总股票日数，与可用总股本快照数对比。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "research_v1.db"
DEFAULT_OUT = ROOT / "data" / "reports" / "csi300_neutral_v1" / "data_check.json"


def check(db_path: Path) -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = [
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        ]
        columns: dict[str, list[str]] = {}
        for table in tables:
            columns[table] = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
        keyword_hits = []
        for table, cols in columns.items():
            for col in cols:
                low = col.lower()
                if any(k in low for k in ("industry", "market_cap", "mktcap", "share_capital")):
                    keyword_hits.append(f"{table}.{col}")

        eligible = conn.execute(
            "SELECT COUNT(*) FROM corporate_action_coverage "
            "WHERE batch='csi300' AND backtest_eligible=1"
        ).fetchone()[0]
        status_counts = {
            row[0]: row[1] for row in conn.execute(
                "SELECT status, COUNT(*) FROM corporate_action_coverage "
                "WHERE batch='csi300' AND backtest_eligible=1 GROUP BY status")
        }
        total_days = conn.execute("SELECT COUNT(*) FROM trading_days").fetchone()[0]
        ts_codes = conn.execute(
            "SELECT COUNT(DISTINCT ca.code) FROM corporate_actions ca "
            "JOIN corporate_action_coverage cc ON cc.code=ca.code "
            "AND cc.batch='csi300' AND cc.backtest_eligible=1 "
            "WHERE ca.total_shares IS NOT NULL"
        ).fetchone()[0]
        ts_rows = conn.execute(
            "SELECT COUNT(*), MIN(ca.ex_date), MAX(ca.ex_date) FROM corporate_actions ca "
            "JOIN corporate_action_coverage cc ON cc.code=ca.code "
            "AND cc.batch='csi300' AND cc.backtest_eligible=1 "
            "WHERE ca.total_shares IS NOT NULL"
        ).fetchone()
        per_code = [
            {"code": row[0], "snapshots": row[1]} for row in conn.execute(
                "SELECT ca.code, COUNT(*) FROM corporate_actions ca "
                "JOIN corporate_action_coverage cc ON cc.code=ca.code "
                "AND cc.batch='csi300' AND cc.backtest_eligible=1 "
                "WHERE ca.total_shares IS NOT NULL GROUP BY ca.code ORDER BY ca.code")
        ]
        no_event_codes = [
            row[0] for row in conn.execute(
                "SELECT code FROM corporate_action_coverage "
                "WHERE batch='csi300' AND backtest_eligible=1 AND status='no_event' "
                "ORDER BY code")
        ]
        total_share_days = eligible * total_days
        return {
            "db": str(db_path),
            "tables": tables,
            "industry_or_market_cap_columns": keyword_hits,
            "eligible_codes": eligible,
            "status_counts": status_counts,
            "trading_days": total_days,
            "eligible_stock_days": total_share_days,
            "total_shares_field": {
                "codes_with_snapshot": ts_codes,
                "snapshot_rows": ts_rows[0],
                "first_date": ts_rows[1],
                "last_date": ts_rows[2],
                "snapshots_per_code_min": min((x["snapshots"] for x in per_code), default=0),
                "snapshots_per_code_max": max((x["snapshots"] for x in per_code), default=0),
                "no_event_codes_without_snapshot": len(no_event_codes),
                "no_event_codes": no_event_codes,
                "note": (
                    "total_shares 只出现在权益分派实施公告对应的事件日，是事件日快照，"
                    "不是每日总股本，也不是全部股本变动事件；不能用它构造每日 PIT 总股本。"
                ),
            },
            "industry_available": bool(keyword_hits),
            "market_cap_pit_available": False,
            "can_run_neutralization": False,
            "stop_reason": (
                "历史 point-in-time 行业分类查不到；每日 point-in-time 总股本/市值查不到。"
                "按用户约定不硬做、不用今天数据倒推、不用代理变量硬凑，第二步停止。"
            ),
        }
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    result = check(args.db)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
