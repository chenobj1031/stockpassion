"""CSI300 趋势过滤单规则测试入口：只改大盘过滤，其余与第一步完全相同。"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.research.csi300 import (  # noqa: E402
    CSI300_CONFIG,
    load_csi300_market_data,
)
from stockpassion.research.trend_filter import (  # noqa: E402
    evaluate_trend_filter,
    load_prewarm_index,
)

DEFAULT_DB = ROOT / "data" / "research_v1.db"
DEFAULT_OUT = ROOT / "data" / "reports" / "csi300_trend_filter_v1"
DEFAULT_INDEX_FIXTURE = ROOT / "tests" / "fixtures" / "index_ths_000300_000905_2023_2026.json"
DEFAULT_PREWARM_FIXTURE = ROOT / "tests" / "fixtures" / "index_ths_000300_2022.json"


def _open_readonly(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise SystemExit(f"输入库不存在: {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--index-fixture", type=Path, default=DEFAULT_INDEX_FIXTURE)
    parser.add_argument("--prewarm-fixture", type=Path, default=DEFAULT_PREWARM_FIXTURE)
    args = parser.parse_args()

    conn = _open_readonly(args.db)
    try:
        calendar = db.load_trading_days(conn)
        data = load_csi300_market_data(conn, calendar, CSI300_CONFIG, args.index_fixture)
    finally:
        conn.close()

    prewarm = (
        load_prewarm_index(args.prewarm_fixture)
        if args.prewarm_fixture.exists() else None
    )
    report = evaluate_trend_filter(data, CSI300_CONFIG, prewarm)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("=== CSI300 趋势过滤单规则测试 ===")
    print(f"源结果指纹={report['source_result_digest']}")
    print(f"预热：{report['filter']['prewarm_days']} 天 "
          f"({report['filter']['prewarm_first']} ~ {report['filter']['prewarm_last']})；"
          f"undefined={report['filter']['undefined_days']}；"
          f"up={report['filter']['up_days']} down={report['filter']['down_days']}")
    print(f"调仓信号日：on={report['filter']['signal_days_up']} "
          f"off={report['filter']['signal_days_down']}")
    for rid in report["row_order"]:
        row = report["rows"][rid]
        m = row["metrics"]
        g = row["gross_net_cost"]
        rel = row["relative_to_csi300"]
        n = row["n"]
        print(f"[{rid}] 总={m['total_return']:.4%} 年化={m['annualized_return']:.4%} "
              f"回撤={m['max_drawdown']:.4%} 夏普={m['sharpe']:.4f} "
              f"毛利={g['gross_return']:.4%} 净利={g['net_return']:.4%} "
              f"成本={g['cost']:.2f}（占初始 {g['cost_ratio_initial']:.4%}） "
              f"换手={m['turnover']:.4f} 超额={rel['excess_return']:.4%} "
              f"现金={row['extended']['average_cash_weight']:.4%} "
              f"持仓={row['extended']['average_holdings_count']:.2f} "
              f"最大单票={row['extended']['max_single_stock_weight']} "
              f"N=日{n['daily_returns']}/成交{n['fills']}/卖{n['sell_fills']}/调仓{n['rebalances']}")
    print("\n通过标准：")
    for key in ("raw", "qfq_pit"):
        res = report["pass_criteria"][key]
        print(f"  {key}: passed={res['passed']} failed={res['failed']} values={res['values']}")
    print(f"输出：{args.out / 'report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
