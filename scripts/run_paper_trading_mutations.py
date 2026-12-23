#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模拟盘 v1 变异验证：在临时副本上故意改坏生产逻辑，对应测试必须变红，再还原。

不修改工作区文件；每次变异前从原始副本覆盖，变异后运行定向测试并记录。
用法：./.venv/bin/python scripts/run_paper_trading_mutations.py
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAPER_TESTS = [
    "tests/test_paper_trading_a.py",
    "tests/test_paper_trading_v2.py",
    "tests/test_paper_trading_benchmarks.py",
    "tests/test_paper_trading_trial.py",
    "tests/test_paper_trading_v2_trial.py",
]


def mutate_engine_sell_before_buy(src: str) -> str:
    start_marker = "        # 4) T 日收盘先卖后买\n"
    end_marker = "        # 5) 调仓统计\n"
    i = src.index(start_marker)
    j = src.index(end_marker)
    block = src[i + len(start_marker): j]
    k = block.index("        # 买入\n")
    pre, buy = block[:k], block[k:]
    lines = pre.splitlines(keepends=True)
    equity_line, rest = lines[0], "".join(lines[1:])
    if "equity_pre = self._equity()" not in equity_line:
        raise ValueError("未找到 equity_pre 行，变异定位失败")
    new_block = equity_line + buy + rest
    return src[:i + len(start_marker)] + new_block + src[j:]


def build_mutations() -> list[dict]:
    return [
        {
            "id": "PT-M1",
            "desc": "v2 把 T-1 信号改成 T 日信号（paper_trading/v2_leg.py）",
            "file": "paper_trading/v2_leg.py",
            "replacements": [(
                "signal_day = self.calendar[idx - 1]",
                "signal_day = self.calendar[idx]",
            )],
            "test": "tests/test_paper_trading_v2.py::test_v2_initial_50m_empty_and_first_rebalance_20270331_quarter_end",
        },
        {
            "id": "PT-M2",
            "desc": "v2 季度调仓日改成每月末（paper_trading/common.py）",
            "file": "paper_trading/common.py",
            "replacements": [(
                "if dt is None or dt.month not in (3, 6, 9, 12):",
                "if dt is None or dt.month not in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12):",
            )],
            "test": "tests/test_paper_trading_v2.py::test_v2_initial_50m_empty_and_first_rebalance_20270331_quarter_end",
        },
        {
            "id": "PT-M3",
            "desc": "v2 调仓把先卖后买改成先买后卖（src/stockpassion/value_v2/engine.py _rebalance）",
            "file": "src/stockpassion/value_v2/engine.py",
            "mutator": mutate_engine_sell_before_buy,
            "test": "tests/test_paper_trading_v2.py::test_v2_sell_before_buy_and_proceeds_fund_buys",
        },
        {
            "id": "PT-M4",
            "desc": "v2 红利税持股<=1月税率 20% 改成 10%（engine.py _dividend_tax_rate）",
            "file": "src/stockpassion/value_v2/engine.py",
            "replacements": [(
                "        if s <= add_months(b, 1):\n            return 0.20",
                "        if s <= add_months(b, 1):\n            return 0.10",
            )],
            "test": "tests/test_paper_trading_v2.py::test_v2_costs_dividend_tax_fifo_stamp_transfer_and_slippage",
        },
        {
            "id": "PT-M5",
            "desc": "v2 取消一字涨停买入拦截（engine.py _tradable）",
            "file": "src/stockpassion/value_v2/engine.py",
            "replacements": [(
                'if side == "buy" and up is not None and _dec(open_val) >= up - D("0.001"):',
                'if False and side == "buy" and up is not None and _dec(open_val) >= up - D("0.001"):',
            )],
            "test": "tests/test_paper_trading_v2.py::test_v2_limit_up_buy_blocked_and_not_chased",
        },
        {
            "id": "PT-M6",
            "desc": "A 月首评估把 T-1 信号改成 T 日信号（paper_trading/a_leg.py run）",
            "file": "paper_trading/a_leg.py",
            "replacements": [(
                "self._monthly_routine(trade_day, signal_day)",
                "self._monthly_routine(trade_day, trade_day)",
            )],
            "test": "tests/test_paper_trading_a.py::test_a_monthly_signal_is_t_minus_1_and_fills_at_t_close",
        },
        {
            "id": "PT-M7",
            "desc": "A 阶梯阈值顺序改回从宽到严匹配（paper_trading/a_leg.py _monthly_routine）",
            "file": "paper_trading/a_leg.py",
            "replacements": [(
                "for threshold, tier in sorted(C.A_LADDER_TIERS, key=lambda x: x[0]):",
                "for threshold, tier in C.A_LADDER_TIERS:",
            )],
            "test": "tests/test_paper_trading_a.py::test_a_ladder_20_35_50_and_equal_four_seats",
        },
        {
            "id": "PT-M8",
            "desc": "A 清仓后当月就补位（earliest_month 改为当月且每日跑月首流程）",
            "file": "paper_trading/a_leg.py",
            "replacements": [
                ('"earliest_month": next_month(date[:7]),', '"earliest_month": date[:7],'),
                ("if trade_day in self.month_first:", "if True:"),
            ],
            "test": "tests/test_paper_trading_a.py::test_a_no_rebalance_on_drift_and_refill_only_after_full_clear_next_month",
        },
        {
            "id": "PT-M9",
            "desc": "A 加仓后 +35% 阈值 1.35 改成 1.50（paper_trading/config.py）",
            "file": "paper_trading/config.py",
            "replacements": [(
                "A_POST_ADDON_GAIN_MULT = 1.35",
                "A_POST_ADDON_GAIN_MULT = 1.50",
            )],
            "test": "tests/test_paper_trading_a.py::test_a_bull_sell_plus35_half_then_break60_full",
        },
        {
            "id": "PT-M10",
            "desc": "A 5 年滚动失败判据方向反过来（paper_trading/benchmarks.py）",
            "file": "paper_trading/benchmarks.py",
            "replacements": [(
                "        fail = a_ann < b_ann",
                "        fail = a_ann > b_ann",
            )],
            "test": "tests/test_paper_trading_benchmarks.py::test_a_failure_criterion_5y_rolling_only_judges_fail",
        },
        {
            "id": "PT-M11",
            "desc": "v2 R2-64 比较方向改错（跑赢 H00922 反而判失败）",
            "file": "paper_trading/benchmarks.py",
            "replacements": [(
                '        or v["portfolio_annual"] <= v["h00922_annual"],',
                '        or v["portfolio_annual"] >= v["h00922_annual"],',
            )],
            "test": "tests/test_paper_trading_benchmarks.py::test_v2_failure_criteria_all_pass_with_three_3y_segments",
        },
    ]


def prepare_sandbox(sandbox: Path) -> None:
    shutil.copytree(ROOT / "paper_trading", sandbox / "paper_trading",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(ROOT / "src", sandbox / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (sandbox / "rules").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "rules" / "value_investing_v2.md", sandbox / "rules" / "value_investing_v2.md")
    (sandbox / "docs").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "docs" / "a_simulation_50_draft_v1.md",
                 sandbox / "docs" / "a_simulation_50_draft_v1.md")
    (sandbox / "tests").mkdir(parents=True, exist_ok=True)
    for name in ["conftest.py", *[Path(p).name for p in PAPER_TESTS]]:
        shutil.copy2(ROOT / "tests" / name, sandbox / "tests" / name)
    shutil.copy2(ROOT / "v2_exclusions.csv", sandbox / "v2_exclusions.csv")
    shutil.copytree(ROOT / "tests" / "fixtures" / "paper_trading",
                    sandbox / "tests" / "fixtures" / "paper_trading")


def run_pytest(sandbox: Path, targets: list[str]) -> tuple[int, str]:
    for cache in sandbox.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{sandbox / 'src'}:{sandbox}"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", *targets],
        cwd=str(sandbox), env=env, text=True, capture_output=True,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="docs/mutation_paper_trading_v1.txt")
    args = parser.parse_args()
    mutations = build_mutations()
    lines: list[str] = []
    summary: list[tuple[str, str, str, str]] = []
    with tempfile.TemporaryDirectory(prefix="pt_mutation_") as td:
        sandbox = Path(td)
        prepare_sandbox(sandbox)
        # 基线：全部模拟盘测试必须全绿
        base_rc, base_out = run_pytest(sandbox, PAPER_TESTS)
        lines.append("==== 模拟盘 v1 变异验证（临时副本执行，不改工作区） ====")
        lines.append(f"基线（未变异）全量模拟盘测试：exit={base_rc}")
        lines.append(base_out.strip())
        lines.append("")
        if base_rc != 0:
            raise SystemExit("基线测试未通过，变异验证中止")
        for m in mutations:
            target = sandbox / m["file"]
            original = target.read_text(encoding="utf-8")
            try:
                if "mutator" in m:
                    mutated = m["mutator"](original)
                else:
                    mutated = original
                    for old, new in m["replacements"]:
                        if old not in mutated:
                            raise ValueError(f"{m['id']} 未匹配到变异串：{old!r}")
                        mutated = mutated.replace(old, new, 1)
                target.write_text(mutated, encoding="utf-8")
                rc, out = run_pytest(sandbox, [m["test"]])
            finally:
                target.write_text(original, encoding="utf-8")
            result = "RED（符合预期）" if rc != 0 else "GREEN（变异未被测试捕获！）"
            summary.append((m["id"], m["desc"], m["test"], result))
            lines.append(f"==== {m['id']} {m['desc']} ====")
            lines.append(f"定向测试：{m['test']}")
            lines.append(f"结果：exit={rc} -> {result}")
            lines.append(out.strip())
            lines.append("")
        # 还原后再次全量，必须全绿
        restored_rc, restored_out = run_pytest(sandbox, PAPER_TESTS)
        lines.append(f"==== 还原后全量模拟盘测试：exit={restored_rc} ====")
        lines.append(restored_out.strip())
        lines.append("")
        lines.append("==== 变异汇总 ====")
        for mid, desc, test, result in summary:
            lines.append(f"{mid} | {result} | {desc} | {test}")
        lines.append(f"基线 exit={base_rc}；还原后 exit={restored_rc}；变异总数={len(mutations)}；"
                     f"被捕获={sum(1 for _, _, _, r in summary if r.startswith('RED'))}")
        output = "\n".join(lines) + "\n"
        out_path = ROOT / args.out
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(output, encoding="utf-8")
        print(f"mutation verification done: {len(mutations)} mutations, "
              f"captured={sum(1 for _, _, _, r in summary if r.startswith('RED'))}, "
              f"baseline_rc={base_rc}, restored_rc={restored_rc}, out={out_path}")
        if restored_rc != 0 or any(not r.startswith("RED") for _, _, _, r in summary):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
