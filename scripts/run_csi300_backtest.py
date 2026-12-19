"""CSI 300 第一步回测：市场基准 / 等权基准 / raw & qfq 动量三张表。

用法：
    python scripts/run_csi300_backtest.py --db data/research_v1.db \
        --out data/reports/csi300_backtest_v1

只读研究库；不联网；不跑实盘；不扩中证 500。
"""

from __future__ import annotations

import argparse
import csv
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
    run_csi300_backtest,
    strip_runtime,
)

DEFAULT_DB = ROOT / "data" / "research_v1.db"
DEFAULT_OUT = ROOT / "data" / "reports" / "csi300_backtest_v1"
DEFAULT_INDEX_FIXTURE = ROOT / "tests" / "fixtures" / "index_ths_000300_000905_2023_2026.json"


def _open_readonly(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise SystemExit(f"输入库不存在: {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _write_csv(path: Path, rows: list[dict], columns: tuple[str, ...]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(columns))
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k) for k in columns})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--index-fixture", type=Path, default=DEFAULT_INDEX_FIXTURE)
    args = parser.parse_args()

    config = CSI300_CONFIG
    conn = _open_readonly(args.db)
    try:
        calendar = db.load_trading_days(conn)
        data = load_csi300_market_data(conn, calendar, config, args.index_fixture)
    finally:
        conn.close()

    payload1 = run_csi300_backtest(data, config)
    payload2 = run_csi300_backtest(data, config)
    same_twice = payload1["result_digest"] == payload2["result_digest"]
    if not same_twice:
        print("[失败] 同一输入两次运行指纹不一致")
        return 3
    payload1["repeat_check"] = {
        "run1": payload1["result_digest"],
        "run2": payload2["result_digest"],
        "same": same_twice,
    }
    report = strip_runtime(payload1)

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    reports = payload1["reports"]
    for key, report_obj in reports.items():
        _write_csv(
            args.out / f"trades_{key}.csv", report_obj["trades"],
            ("date", "code", "side", "quantity", "open_price", "price", "gross_amount",
             "commission", "stamp_duty", "transfer_fee", "slippage_cost", "total_fees",
             "total_cost", "cash_flow", "realized_pnl", "reason", "shares_after"))
        _write_csv(
            args.out / f"nav_{key}.csv", report_obj["daily_nav"],
            ("date", "cash", "positions_value", "nav", "holdings_count"))
    index_result = payload1["result_objects"]["index"]
    _write_csv(
        args.out / "nav_csi300_price_index.csv",
        [{"date": d.date.isoformat(), "nav": f"{d.nav:.2f}"} for d in index_result.daily],
        ("date", "nav"))

    print("=== CSI300 第一步三张表 ===")
    print(f"区间：{config.start} ~ {config.end}；"
          f"交易日 N={len(data.calendar.trading_days(config.start, config.end))}")
    print(f"回测域：{data.metadata['eligible_codes']}/415（排除 {len(data.metadata['excluded_codes'])} 只）")
    print(f"成分：{data.metadata['membership_days']} 天 × "
          f"{data.metadata['membership_per_day_min']}~{data.metadata['membership_per_day_max']} 只；"
          f"与回测域交集 {data.metadata['eligible_membership_per_day_min']}~"
          f"{data.metadata['eligible_membership_per_day_max']} 只/天")
    print(f"缺口审计：成分日无 raw {data.metadata['missing_member_days']} 天"
          f"（均有前后 raw，非边界缺口；无独立停牌表，按无日线不交易处理）；"
          f"上市前/退市后仍留成分=0")
    print(f"输入指纹：{payload1['input_digest']}")
    print(f"结果指纹：{payload1['result_digest']}")
    for key, row in report["rows"].items():
        m = row["metrics"]
        rel = row["relative_to_csi300"]
        n = row["n"]
        print(f"\n[{key}] {row['name']}")
        print(f"  总收益={m['total_return']:.4%} 年化={m['annualized_return']:.4%} "
              f"最大回撤={m['max_drawdown']:.4%} 夏普={m['sharpe']}")
        print(f"  相对沪深300：超额={rel['excess_return']:.4%} "
              f"相对回撤={rel['relative_drawdown']:.4%} 超额夏普={rel['excess_sharpe']}")
        print(f"  换手={m['turnover']:.4f} 成本={m['total_cost']:.2f} "
              f"成本占成交额={m['cost_ratio_of_turnover']:.4%}")
        print(f"  N：日收益={n['daily_returns']} 成交={n['fills']} "
              f"卖出={n['sell_fills']} 调仓={n['rebalances']}")
    print("\n验收检查：")
    for key, value in report["checks"].items():
        print(f"  {key}={value}")
    print(f"重复运行指纹一致={same_twice}")
    print(f"输出：{args.out / 'report.json'}")
    return 0 if report["checks"]["all_passed"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
