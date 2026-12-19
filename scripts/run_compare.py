"""三张对照表：现基线 raw 动量 / point-in-time qfq 动量 / 基准（等权、沪深300、中证500）。

用法：
    python scripts/run_compare.py --db data/research_v1.db \
        --index tests/fixtures/index_ths_000300_000905_2023_2026.json \
        --out data/reports/research_compare_v1

不调参、不扩股票池；输入/结果指纹写入 report.json；同输入两次结果一致。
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
from stockpassion.research import DEFAULT_CONFIG, load_market_data  # noqa: E402
from stockpassion.research.compare import (  # noqa: E402
    load_index_fixture,
    run_comparison,
)

DEFAULT_DB = ROOT / "data" / "research_v1.db"
DEFAULT_INDEX = ROOT / "tests" / "fixtures" / "index_ths_000300_000905_2023_2026.json"
DEFAULT_OUT = ROOT / "data" / "reports" / "research_compare_v1"
BASELINE_EXPECTED_DIGEST = "46a79ea959f00aa76061913703a7f2b521849531f92b48d8b9a18fc77b19a856"


def _open_readonly(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise SystemExit(f"输入库不存在: {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _fmt_pct(value) -> str:
    return "查不到" if value is None else f"{value * 100:.4f}%"


def _fmt_num(value, digits: int = 4) -> str:
    return "查不到" if value is None else f"{value:.{digits}f}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--index", type=Path, default=DEFAULT_INDEX)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    config = DEFAULT_CONFIG
    conn = _open_readonly(args.db)
    try:
        calendar = db.load_trading_days(conn)
        data = load_market_data(conn, calendar, config, batch="pilot_50")
    finally:
        conn.close()
    covered = sum(1 for v in data.coverage.values() if v == "covered")
    no_event = sum(1 for v in data.coverage.values() if v == "no_event")
    if len(data.codes) != 50 or covered != 41 or no_event != 9:
        print(f"[拒绝] 范围锁死：要求 50 只（41/9），实际 N={len(data.codes)} "
              f"covered={covered} no_event={no_event}")
        return 2
    index_closes, index_digest = load_index_fixture(
        args.index, calendar, config.start, config.end)

    result = run_comparison(
        data, config, index_closes, index_digest=index_digest)
    serializable = {
        key: value for key, value in result.items()
        if key not in {
            "raw_result", "qfq_result", "equal_weight_result", "index_results",
            "raw_report", "qfq_report", "equal_weight_report", "index_reports",
        }
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(
        json.dumps(serializable, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8")

    baseline_digest = result["raw_report"]["result_digest"]
    print("=== 50 只研究对照 v1（不调参；基线冒烟，不是策略结论） ===")
    print(f"输入指纹={result['input_digest']}")
    print(f"结果指纹={result['result_digest']}")
    print(f"基线结果指纹={baseline_digest}"
          + ("（与 46a79ea9… 一致）" if baseline_digest == BASELINE_EXPECTED_DIGEST
             else "（与 46a79ea9… 不一致！）"))

    def print_row(key: str):
        row = result["rows"][key]
        print(f"\n[{row['name']}]")
        for view_key, view_label in (("actual_view", "实际建仓视图"),
                                     ("unified_view", "统一比较视图")):
            view = row[view_key]
            m = view["metrics"]
            yearly = {item["year"]: item["return"] for item in view["yearly"]}
            rel300 = view["relative"].get("000300.SH", {})
            rel500 = view["relative"].get("000905.SH", {})
            fills = (row.get("sample_sizes") or {}).get("total_fills")
            if fills is None:
                fills = (row.get("sample_sizes") or {}).get("fills", 0)
            print(f"  {view_label}: 总收益={_fmt_pct(m['total_return'])} "
                  f"年化={_fmt_pct(m['annualized_return'])} "
                  f"最大回撤={_fmt_pct(m['max_drawdown'])} 夏普={_fmt_num(m['sharpe'], 6)} "
                  f"N日收益={m.get('daily_returns')}/成交={fills}")
            print("    分年：" + "，".join(
                f"{y}={_fmt_pct(v)}" for y, v in sorted(yearly.items())))
            print(f"    超额收益 vs300/500={_fmt_pct(rel300.get('excess_return'))}/"
                  f"{_fmt_pct(rel500.get('excess_return'))}；"
                  f"相对回撤={_fmt_pct(rel300.get('relative_drawdown'))}/"
                  f"{_fmt_pct(rel500.get('relative_drawdown'))}；"
                  f"超额夏普={_fmt_num(rel300.get('excess_sharpe'), 6)}/"
                  f"{_fmt_num(rel500.get('excess_sharpe'), 6)}")
            if row["kind"] == "strategy":
                print(f"    胜率={_fmt_pct(m.get('win_rate'))} "
                      f"盈亏比={_fmt_num(m.get('profit_loss_ratio'), 6)} "
                      f"换手={_fmt_num(m.get('turnover'))} 成本={m.get('total_cost')} 元 "
                      f"（占成交额 {_fmt_pct(m.get('cost_ratio_of_turnover'))}）")
            if row["kind"] == "index":
                print(f"    参考：960 首日补零口径 夏普={_fmt_num(m.get('sharpe_960_zero_padded'), 6)} "
                      f"年化={_fmt_pct(m.get('annualized_960_zero_padded'))}")

    for key in ("raw_momentum", "qfq_momentum", "equal_weight_50", "csi300", "csi500"):
        print_row(key)
    raw_u = result["rows"]["raw_momentum"]["unified_view"]["metrics"]["total_return"]
    qfq_u = result["rows"]["qfq_momentum"]["unified_view"]["metrics"]["total_return"]
    ew_u = result["rows"]["equal_weight_50"]["unified_view"]["metrics"]["total_return"]
    print("\n[统一比较视图下的动量增量（唯一口径）]")
    print(f"  同50等权={_fmt_pct(ew_u)}；raw−等权={(raw_u - ew_u) * 100:+.4f}pp；"
          f"qfq−等权={(qfq_u - ew_u) * 100:+.4f}pp")
    diag = result["raw_vs_qfq"]
    print("\n[raw vs qfq 差异]")
    print(f"  目标名单：同名单 {diag['same_target_set_rebalances']}/{diag['rebalances']} 次，"
          f"变化 {diag['changed_rebalances']} 次，平均重合 {diag['avg_overlap']} 只，"
          f"变化席位合计 {diag['total_changed_slots']}（其中回看窗内该股有除权事件 "
          f"{diag['total_changed_with_event']}）")
    print(f"  换手：raw={diag['turnover_raw']} qfq={diag['turnover_qfq']} 差={diag['turnover_diff']}")
    print(f"  收益：raw={_fmt_pct(diag['total_return_raw'])} "
          f"qfq={_fmt_pct(diag['total_return_qfq'])} 差={_fmt_pct(diag['total_return_diff'])}")
    print(f"  输出：{args.out / 'report.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
