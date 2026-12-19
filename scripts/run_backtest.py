"""50 只试点日线研究/回测基线（范围锁死 50 只；基线冒烟，不是策略结论）。

用法：
    python scripts/run_backtest.py --db data/research_v1.db --out data/reports/research_v1

输入：50 只（41 covered + 9 no_event）、2023-01-03 ~ 2026-12-18 的 raw 日线与公司行为。
输出：逐笔成交 trades.csv、每日净值 nav.csv、汇总 report.json（含指标、分年、指纹）。
qfq 只在报告里按显式 basis_date 做展示对照，不进入信号、执行与估值。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.adjust import FORMULA_VERSION, compute_qfq  # noqa: E402
from stockpassion.research import (  # noqa: E402
    DEFAULT_CONFIG,
    DISCLAIMER,
    build_report,
    load_market_data,
    run_engine,
    write_outputs,
)

DEFAULT_DB = ROOT / "data" / "research_v1.db"
DEFAULT_OUT = ROOT / "data" / "reports" / "research_v1"


def _open_readonly(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise SystemExit(f"输入库不存在: {path}（先运行 scripts/build_research_db.py）")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _display_qfq(conn, calendar, config) -> dict | None:
    """仅展示/对照：显式传当天 basis_date，不参与回测。"""
    code = "003011.SZ"
    raw_bars = db.query_bars(conn, code=code, adjust="raw")
    if not raw_bars:
        return None
    actions = db.query_corporate_actions(conn, code=code)
    target_day = date(2024, 1, 2)
    raw_close = next((bar.close for bar in raw_bars if bar.trade_date == target_day), None)
    same_day = {
        bar.trade_date: bar for bar in compute_qfq(
            raw_bars, actions, basis_date=target_day, calendar=calendar)
    }
    latest = {
        bar.trade_date: bar for bar in compute_qfq(
            raw_bars, actions, basis_date=config.end, calendar=calendar)
    }
    return {
        "note": "qfq 仅用于展示/对照，调用时显式传 basis_date；未参与信号、执行和估值",
        "code": code,
        "trade_date": target_day.isoformat(),
        "raw_close": raw_close,
        "same_day_basis": {
            "basis_date": target_day.isoformat(),
            "close": same_day[target_day].close if target_day in same_day else None,
        },
        "latest_basis": {
            "basis_date": config.end.isoformat(),
            "close": latest[target_day].close if target_day in latest else None,
        },
        "formula_version": FORMULA_VERSION,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    config = DEFAULT_CONFIG
    conn = _open_readonly(args.db)
    try:
        calendar = db.load_trading_days(conn)
        data = load_market_data(conn, calendar, config, batch="pilot_50")
        covered = sum(1 for status in data.coverage.values() if status == "covered")
        no_event = sum(1 for status in data.coverage.values() if status == "no_event")
        # 范围锁死：只允许 50 只试点（41 covered + 9 no_event）
        if len(data.codes) != 50 or covered != 41 or no_event != 9:
            print(
                f"[拒绝] 范围锁死：要求 50 只（covered=41，no_event=9），"
                f"实际 N={len(data.codes)}（covered={covered}，no_event={no_event}）")
            return 2

        result = run_engine(data, config)
        display_qfq = _display_qfq(conn, calendar, config)
    finally:
        conn.close()

    report = build_report(result, config, display_qfq=display_qfq)
    outputs = write_outputs(report, args.out)

    metrics = report["metrics"]
    samples = report["sample_sizes"]
    print(f"=== 50 只研究/回测基线 v1 ===")
    print(f"声明：{DISCLAIMER}")
    print(f"基线：{report['baseline_id']}（{report['baseline_name']}）")
    print(f"区间：{config.start} ~ {config.end}（交易日 N={samples['trading_days']}）")
    print(f"股票池 N={samples['universe_stocks']}（covered={samples['covered']}，"
          f"no_event={samples['no_event']}）")
    print(f"样本量：调仓信号 N={samples['rebalances']}，成交 N={samples['total_fills']}"
          f"（买 {samples['buy_fills']} / 卖 {samples['sell_fills']}），"
          f"每日净值 N={samples['daily_obs']}")
    print(f"总收益={metrics['total_return']:.4%}，年化={metrics['annualized_return']:.4%}，"
          f"最大回撤={metrics['max_drawdown']:.4%}"
          f"（{metrics['max_drawdown_peak_date']} → {metrics['max_drawdown_trough_date']}）")
    sharpe = metrics["sharpe"]
    print(f"夏普={sharpe if sharpe is not None else '查不到'}，"
          f"胜率={metrics['win_rate'] if metrics['win_rate'] is not None else '查不到'}"
          f"（卖出 N={metrics['sell_count']}，盈 {metrics['win_count']} / 亏 {metrics['loss_count']}），"
          f"盈亏比={metrics['profit_loss_ratio'] if metrics['profit_loss_ratio'] is not None else '查不到'}")
    print(f"换手={metrics['turnover']:.4f}，成本合计={metrics['total_cost']:.2f} 元，"
          f"成本占成交额={metrics['cost_ratio_of_turnover']:.4%}，"
          f"成本占平均净值={metrics['cost_ratio_of_avg_nav']:.4%}")
    print("分年：")
    for item in report["yearly"]:
        print(f"  {item['year']}：收益={item['return']:.4%}，最大回撤={item['max_drawdown']:.4%}，"
              f"成交 N={item['buy_count'] + item['sell_count']}，"
              f"换手={item['turnover']:.4f}，成本占成交额={item['cost_ratio_of_turnover']:.4%}"
              + (f"，{item['sample_note']}" if item["sample_note"] else ""))
    if report["sample_warnings"]:
        print("样本量提示：")
        for warning in report["sample_warnings"]:
            print(f"  - {warning}")
    if report["rejected_counts"]:
        print(f"被拒绝委托：{report['rejected_counts']}")
    print(f"输入指纹={report['input_digest']}")
    print(f"结果指纹={report['result_digest']}")
    print(f"输出：{outputs['report']}、{outputs['trades']}、{outputs['nav']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
