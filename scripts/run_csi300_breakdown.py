"""CSI300 第一步结果拆解入口：分年 / 滚动12个月 / 市场阶段 / 毛利成本 / 风险指标。

只读研究库；不调参、不改规则、不换 top N、不扩股票池、不做中性化、不跑价投。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.research.breakdown import build_breakdown  # noqa: E402
from stockpassion.research.csi300 import (  # noqa: E402
    CSI300_CONFIG,
    load_csi300_market_data,
    run_csi300_backtest,
)

DEFAULT_DB = ROOT / "data" / "research_v1.db"
DEFAULT_OUT = ROOT / "data" / "reports" / "csi300_breakdown_v1"
DEFAULT_INDEX_FIXTURE = ROOT / "tests" / "fixtures" / "index_ths_000300_000905_2023_2026.json"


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
    args = parser.parse_args()

    conn = _open_readonly(args.db)
    try:
        calendar = db.load_trading_days(conn)
        data = load_csi300_market_data(conn, calendar, CSI300_CONFIG, args.index_fixture)
    finally:
        conn.close()

    payload = run_csi300_backtest(data, CSI300_CONFIG)
    breakdown = build_breakdown(payload)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(
        json.dumps(breakdown, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("=== CSI300 第一步结果拆解 ===")
    print(f"源结果指纹={breakdown['source_result_digest']}")
    print(f"源输入指纹={breakdown['source_input_digest']}")
    print(f"滚动窗口 N={breakdown['rolling_12m']['n_windows']}（窗口 252 日，重叠，不可当独立样本）")
    print("\n分年净收益 / 毛利 / 成本：")
    for row_id in breakdown["rows"]:
        print(f"[{row_id}]")
        for item in breakdown["annual"][row_id]:
            print(f"  {item['year']}: 净={item['net_return']:.4%} 毛={item['gross_return']:.4%} "
                  f"成本={item['cost']:.2f} 回撤={item['max_drawdown']:.4%} 夏普={item['sharpe']} "
                  f"换手={item['turnover']:.4f} 成交={item['fills']} 卖出={item['sell_fills']}")
    print("\n市场阶段（A 200日均线 / B 60日收益）：")
    for def_name in ("ma200", "ret60"):
        print(f"  {def_name}: 阶段天数={breakdown['market_phases'][def_name]['phase_days']}")
    print("\n毛利/净利/成本总计：")
    for row_id in breakdown["rows"]:
        g = breakdown["gross_net_cost"][row_id]
        print(f"  {row_id}: 毛={g['gross_return']:.4%} 净={g['net_return']:.4%} "
              f"成本={g['cost']:.2f} 成本占初始={g['cost_ratio_initial']:.4%} "
              f"成本占成交额={g['cost_ratio_turnover']:.4%} 毛利-成本=净利={g['gross_profit_minus_cost']:.2f}")
    print(f"输出：{args.out / 'report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
