"""运行价投 v2 全市场回测（按冻结规则卡 v2.0 corrected；只读、不写库）。

注意：本脚本只应在陆核确认数据前提通过且 9+15 口径/滚动窗口冻结后运行；
本轮只实现与测试，不执行最终全市场回测。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
from paper_trading import config as PC  # noqa: E402

from stockpassion.value_v2 import config as C  # noqa: E402
from stockpassion.value_v2.acceptance import evaluate_acceptance  # noqa: E402
from stockpassion.value_v2.data import load_v2_market_data  # noqa: E402
from stockpassion.value_v2.engine import run_v2_backtest  # noqa: E402
from stockpassion.value_v2.report import build_v2_report  # noqa: E402

DEFAULT_VALUE_DB = PC.VALUE_MARKET_DB_PATH
DEFAULT_INPUTS_DB = PC.V2_INPUTS_DB_PATH
DEFAULT_H00300 = ROOT / "docs" / "v2_data" / "H00300_2021_2026.json"
DEFAULT_H00922 = ROOT / "docs" / "v2_data" / "H00922_2021_2026.json"
DEFAULT_EXCLUSIONS = ROOT / "v2_exclusions.csv"
DEFAULT_REPORT = ROOT / "docs" / "value_v2_backtest_report.md"
DEFAULT_JSON = ROOT / "docs" / "v2_data" / "v2_backtest_result.json"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--value-db", type=Path, default=DEFAULT_VALUE_DB)
    parser.add_argument("--inputs-db", type=Path, default=DEFAULT_INPUTS_DB)
    parser.add_argument("--h00300", type=Path, default=DEFAULT_H00300)
    parser.add_argument("--h00922", type=Path, default=DEFAULT_H00922)
    parser.add_argument("--exclusions", type=Path, default=DEFAULT_EXCLUSIONS)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--json", type=Path, default=DEFAULT_JSON)
    parser.add_argument("--segments-json", type=Path, default=None,
                        help="陆核冻结的 3 年滚动 3 段起止交易日 JSON：[{start,end},...]")
    args = parser.parse_args()

    rule_path = ROOT / "rules" / "value_investing_v2.md"
    actual_sha = _sha256(rule_path)
    if actual_sha != C.RULE_CARD_SHA256:
        raise SystemExit(f"规则卡 SHA 不一致：{actual_sha} != {C.RULE_CARD_SHA256}")

    segments = None
    if args.segments_json:
        segments = json.loads(args.segments_json.read_text(encoding="utf-8"))

    t0 = time.perf_counter()
    data = load_v2_market_data(
        value_db=args.value_db, inputs_db=args.inputs_db,
        h00300_json=args.h00300, h00922_json=args.h00922,
        exclusions_csv=args.exclusions,
    )
    print(f"[v2] 样本={len(data.stocks)} 日历={len(data.calendar)} "
          f"排除名单={len(data.exclusions)} 加载={time.perf_counter()-t0:.1f}s", flush=True)
    if len(data.exclusions) != C.EXCLUSION_UNION_COUNT:
        raise SystemExit(f"排除名单数量 {len(data.exclusions)} != {C.EXCLUSION_UNION_COUNT}")
    result = run_v2_backtest(data, rolling_segments=segments)
    acceptance = evaluate_acceptance(result.metrics)
    report = build_v2_report(result, acceptance)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(report, encoding="utf-8")
    args.json.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "rule_card_sha256": C.RULE_CARD_SHA256,
        "metrics": result.metrics,
        "acceptance": acceptance,
        "rebalance_stats": result.rebalance_stats,
        "trades_n": len(result.trades),
        "events": result.events,
        "pnl_ledger": result.pnl_ledger,
    }
    args.json.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[v2] overall_passed={acceptance['overall_passed']} "
          f"annual={result.metrics.get('annual_return')} "
          f"report={args.report} json={args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
