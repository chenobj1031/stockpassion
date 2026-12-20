"""用 2021-01-04 当天可用快照 + 固定随机种子选 300 只 PIT 样本。

只读 pilot/universe_20210104.csv（≤2021-01-04 字段）；不读 2026 市值/退市/ST/收益。
输出：pilot/value_pilot300_pit.json（抓数前冻结）。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import random
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = ROOT / "pilot" / "universe_20210104.csv"
OUTPUT = ROOT / "pilot" / "value_pilot300_pit.json"
AS_OF = "2021-01-04"
SEED = 20210104
TOTAL = 300
CAP_BUCKETS = 5
BOARD_ORDER = ("沪主板", "深主板", "创业板", "科创板")


def allocate_quotas(total: int, weights: dict[str, int]) -> dict[str, int]:
    weight_sum = sum(weights.values())
    if weight_sum == 0 or total == 0:
        return {k: 0 for k in weights}
    raw = {k: total * v / weight_sum for k, v in weights.items()}
    quotas = {k: int(math.floor(v)) for k, v in raw.items()}
    remainder = total - sum(quotas.values())
    keys = list(weights)
    order = sorted(keys, key=lambda k: (-(raw[k] - quotas[k]), keys.index(k)))
    for key in order[:remainder]:
        quotas[key] += 1
    return quotas


def select_sample(rows: list[dict[str, Any]], *, seed: int = SEED, total: int = TOTAL) -> list[dict[str, Any]]:
    """纯函数：只使用行内 ≤2021-01-04 的 board / mktcap_20210104 / trade_date。

    若出现 trade_date > 2021-01-04 或缺少 2021-01-04 市值，直接报错（不静默使用未来数据）。
    """
    if not rows:
        raise ValueError("空快照")
    for row in rows:
        trade_date = str(row.get("trade_date") or "")
        if not trade_date or trade_date > AS_OF:
            raise ValueError(f"选样快照含未来日期: {row.get('code')} trade_date={trade_date!r}")
        if row.get("board") not in BOARD_ORDER:
            raise ValueError(f"未知板块: {row}")
        mktcap = row.get("mktcap_20210104")
        try:
            mktcap_value = float(mktcap)
        except (TypeError, ValueError):
            raise ValueError(f"市值缺失/非法: {row.get('code')} {mktcap!r}") from None
        if mktcap_value <= 0:
            raise ValueError(f"市值<=0: {row.get('code')} {mktcap_value}")
    boards = [b for b in BOARD_ORDER if any(r["board"] == b for r in rows)]
    board_weights = {b: sum(1 for r in rows if r["board"] == b) for b in boards}
    board_quotas = allocate_quotas(total, board_weights)
    rng = random.Random(seed)
    picked: list[dict[str, Any]] = []
    for board in boards:
        board_rows = sorted(
            (dict(r) for r in rows if r["board"] == board),
            key=lambda r: (float(r["mktcap_20210104"]), str(r["code"])))
        quota = board_quotas.get(board, 0)
        buckets: dict[int, list[dict[str, Any]]] = {b: [] for b in range(1, CAP_BUCKETS + 1)}
        n = len(board_rows)
        for i, row in enumerate(board_rows):
            bucket = min(CAP_BUCKETS, i * CAP_BUCKETS // n + 1)
            buckets[bucket].append(row)
        bucket_quotas = allocate_quotas(
            quota, {str(b): len(buckets[b]) for b in range(1, CAP_BUCKETS + 1)})
        for b in range(1, CAP_BUCKETS + 1):
            rows_b = buckets[b]
            q = bucket_quotas.get(str(b), 0)
            if q <= 0:
                continue
            codes = [str(r["code"]) for r in rows_b]
            chosen_codes = set(rng.sample(codes, q))
            for row in rows_b:
                if str(row["code"]) not in chosen_codes:
                    continue
                picked.append({
                    "code": f"{row['code']}.{'SH' if board in ('沪主板', '科创板') else 'SZ'}",
                    "board": board,
                    "mktcap_20210104": float(row["mktcap_20210104"]),
                    "close_20210104": float(row["close_20210104"]) if row.get("close_20210104") not in (None, "") else None,
                    "total_shares_20210104": float(row["total_shares_20210104"]) if row.get("total_shares_20210104") not in (None, "") else None,
                    "market_cap_bucket": b,
                    "board_quota": quota,
                    "bucket_n": len(rows_b),
                    "bucket_quota": q,
                    "strata": ["PIT2021随机分层"],
                    "notes": [
                        f"PIT2021选样：2021-01-04 可用清单，{board} 2021市值第{b}/5分位，"
                        f"随机种子 {seed} 无放回抽中"
                    ],
                })
    if len(picked) != total or len({r["code"] for r in picked}) != total:
        raise ValueError(f"选样数量异常: {len(picked)} / 去重 {len({r['code'] for r in picked})}")
    return sorted(picked, key=lambda r: r["code"])


def load_snapshot(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", type=Path, default=SNAPSHOT)
    parser.add_argument("--out", type=Path, default=OUTPUT)
    args = parser.parse_args()
    rows = load_snapshot(args.snapshot)
    if any(str(r.get("trade_date") or "") > AS_OF for r in rows):
        raise SystemExit("快照含 >2021-01-04 数据，拒绝选样")
    stocks = select_sample(rows)
    board_counts = Counter(s["board"] for s in stocks)
    bucket_counts = Counter(s["market_cap_bucket"] for s in stocks)
    payload = {
        "version": 1,
        "created_on": date.today().isoformat(),
        "frozen_before_fetch": True,
        "purpose": "2021-01-04 PIT 分层随机样本（300只）；仅用 2021-01-04 当天可用清单与 2021 市值/板块，不用 2026 市值/退市/ST/未来收益；后来退市/ST 自然留在样本。",
        "as_of": AS_OF,
        "seed": SEED,
        "rule_card": "rules/value_investing_v1.md",
        "selection_input": {
            "file": str(args.snapshot.relative_to(ROOT)) if args.snapshot.is_relative_to(ROOT) else str(args.snapshot),
            "sha256": hashlib.sha256(args.snapshot.read_bytes()).hexdigest(),
            "universe_n": len(rows),
            "fields": list(rows[0].keys()) if rows else [],
            "trade_date_max": max(str(r["trade_date"]) for r in rows),
        },
        "selection": {
            "universe": "2021-01-04 当天存在（pit.db stock_life list_date<=2021-01-04 且 delist_date is null 或 >2021-01-04）",
            "stratify": "板块配额（最大余数法）+ 板块内 2021-01-04 总市值五等分位配额（最大余数法）",
            "random": f"random.Random({SEED}) 在每个板块×市值分层内按代码升序无放回抽样",
            "future_fields_used": [],
        },
        "counts": {
            "total_unique": len(stocks),
            "board": dict(sorted(board_counts.items())),
            "market_cap_bucket": dict(sorted(bucket_counts.items())),
            "universe_board": dict(Counter(r["board"] for r in rows)),
        },
        "stocks": stocks,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"写入 {args.out.relative_to(ROOT) if args.out.is_relative_to(ROOT) else args.out}：N={len(stocks)}")
    print(f"板块分布: {payload['counts']['board']}")
    print(f"市值五等分位分布: {payload['counts']['market_cap_bucket']}")
    print(f"随机种子: {SEED}；输入快照 {len(rows)} 只；最大 trade_date={payload['selection_input']['trade_date_max']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
