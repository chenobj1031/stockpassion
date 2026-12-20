"""用 2021-01-04 修正快照（NOTICE_DATE 过滤）+ 固定种子 20210104 抽 1,000 只 PIT 样本。

只读 pilot/universe_20210104_v2.csv（≤2021-01-04 字段）；不读 2026 市值/退市/ST/收益。
输出：pilot/value_pilot1000_pit.json（抓数前冻结）。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from collections import Counter
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

from build_value_pilot300_pit import AS_OF, SEED, allocate_quotas, select_sample  # noqa: E402

SNAPSHOT = ROOT / "pilot" / "universe_20210104_v2.csv"
OUTPUT = ROOT / "pilot" / "value_pilot1000_pit.json"
TOTAL = 1000


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", type=Path, default=SNAPSHOT)
    parser.add_argument("--out", type=Path, default=OUTPUT)
    parser.add_argument("--total", type=int, default=TOTAL)
    parser.add_argument("--seed", type=int, default=SEED)
    args = parser.parse_args()
    with args.snapshot.open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    if any(str(r.get("trade_date") or "") > AS_OF for r in rows):
        raise SystemExit("快照含 >2021-01-04 数据，拒绝选样")
    stocks = select_sample(rows, seed=args.seed, total=args.total)
    board_counts = Counter(s["board"] for s in stocks)
    bucket_counts = Counter(s["market_cap_bucket"] for s in stocks)
    board_weights = {b: sum(1 for r in rows if r["board"] == b) for b in sorted({r["board"] for r in rows})}
    board_quotas = allocate_quotas(args.total, board_weights)
    payload = {
        "version": 1,
        "created_on": date.today().isoformat(),
        "frozen_before_fetch": True,
        "purpose": "2021-01-04 PIT 分层随机样本（1000只）；仅用 2021-01-04 当天可用清单与 2021 市值/板块，不用 2026 市值/退市/ST/未来收益；后来退市/ST 自然留在样本。",
        "as_of": AS_OF,
        "seed": args.seed,
        "rule_card": "rules/value_investing_v1.md",
        "selection_input": {
            "file": str(args.snapshot.relative_to(ROOT)) if args.snapshot.is_relative_to(ROOT) else str(args.snapshot),
            "sha256": hashlib.sha256(args.snapshot.read_bytes()).hexdigest(),
            "universe_n": len(rows),
            "fields": list(rows[0].keys()) if rows else [],
            "trade_date_max": max(str(r["trade_date"]) for r in rows),
            "fallback_filter": "东财 F10 股本必须同时满足 END_DATE<=2021-01-04 且 NOTICE_DATE<=2021-01-04",
        },
        "selection": {
            "universe": "2021-01-04 当天存在（pit.db stock_life list_date<=2021-01-04 且 delist_date is null 或 >2021-01-04）",
            "stratify": "板块配额（最大余数法）+ 板块内 2021-01-04 总市值五等分位配额（最大余数法）",
            "random": f"random.Random({args.seed}) 在每个板块×市值分层内按代码升序无放回抽样",
            "future_fields_used": [],
        },
        "counts": {
            "total_unique": len(stocks),
            "board": dict(sorted(board_counts.items())),
            "market_cap_bucket": dict(sorted(bucket_counts.items())),
            "board_quotas": board_quotas,
            "universe_board": dict(Counter(r["board"] for r in rows)),
        },
        "stocks": stocks,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"写入 {args.out.relative_to(ROOT)}：N={len(stocks)}；种子={args.seed}")
    print(f"板块分布: {payload['counts']['board']}；配额={board_quotas}")
    print(f"市值五等分位: {payload['counts']['market_cap_bucket']}")
    print(f"输入快照 {len(rows)} 只，sha256={payload['selection_input']['sha256'][:16]}…")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
