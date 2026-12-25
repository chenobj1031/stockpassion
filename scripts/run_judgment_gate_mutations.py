#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""不能判闸门变异验证：在临时副本上故意改坏闸门，对应测试必须变红，再还原。

不修改工作区文件；每次变异前从原始副本覆盖，变异后运行定向测试并记录。
用法：PYTHONPATH=src:. python3 scripts/run_judgment_gate_mutations.py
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
GATE_TESTS = ["tests/test_judgment_gate.py"]


def mutate_a_leg_temperature_import(src: str) -> str:
    marker = "from .data_a import AMarketData, ASSET_SPECS\n"
    if marker not in src:
        raise ValueError("未找到 a_leg 导入锚点，温度隔离变异定位失败")
    return src.replace(
        marker, marker + "from . import market_temperature as _MT_MUTATION\n", 1)


def build_mutations() -> list[dict]:
    return [
        {
            "id": "JG-M1",
            "category": "主指标缺失",
            "desc": "A 快照把主指标缺失改回静默兜底继续算档位（data_a.py snapshot）",
            "file": "paper_trading/data_a.py",
            "replacements": [(
                "        if not missing_primary:\n",
                "        if not missing_primary or True:\n",
            )],
            "test": "tests/test_judgment_gate.py::test_primary_missing_a_snapshot_and_decision_produce_no_tier_or_quantity",
        },
        {
            "id": "JG-M1b",
            "category": "主指标缺失（加仓判定）",
            "desc": "A 加仓判定去掉 60 日均线缺失闸门（把缺失当作未跌破）",
            "file": "paper_trading/a_leg.py",
            "replacements": [(
                '                if m60 is None:\n'
                '                    self._log_missing(trade_day, signal_day, asset, "60日均线")\n'
                '                    continue\n'
                '                elapsed = self._elapsed_days(pos.sell_half_date or trade_day, trade_day)\n',
                '                elapsed = self._elapsed_days(pos.sell_half_date or trade_day, trade_day)\n',
            )],
            "test": "tests/test_judgment_gate.py::test_primary_missing_a_addon_ma_missing_is_cannot_judge_and_no_buy",
        },
        {
            "id": "JG-M2",
            "category": "字段起始日之前",
            "desc": "A 快照去掉估值起始日 2018-01-02 闸门（改回按主指标缺失兜底）",
            "file": "paper_trading/data_a.py",
            "replacements": [(
                'before_gate = JG.check_field_start("valuation", day, scope="a_leg_snapshot")',
                "before_gate = JG.ok()",
            )],
            "test": "tests/test_judgment_gate.py::test_before_field_start_a_snapshot_blocks_even_when_values_exist",
        },
        {
            "id": "JG-M3",
            "category": "字段起始日之前",
            "desc": "市场体温去掉成交额 2021-01-04 起始日闸门（改回普通查不到）",
            "file": "paper_trading/market_temperature.py",
            "replacements": [(
                '        if day < HISTORY_START:\n'
                '            gate = JG.check_field_start("stock_amount", day, scope="market_temperature")\n',
                '        if False:\n'
                '            gate = JG.check_field_start("stock_amount", day, scope="market_temperature")\n',
            )],
            "test": "tests/test_judgment_gate.py::test_before_field_start_market_temperature_20210104_and_page_reason_code",
        },
        {
            "id": "JG-M4",
            "category": "口径不适用",
            "desc": "v2 放行北交所标的（去掉 bse_coverage 不适用闸门）",
            "file": "src/stockpassion/value_v2/rules.py",
            "replacements": [(
                'if JG.is_bse_stock(code, stock.get("board")):',
                'if False and JG.is_bse_stock(code, stock.get("board")):',
            )],
            "test": "tests/test_judgment_gate.py::test_not_applicable_bse_stock_is_not_selected_or_traded",
        },
        {
            "id": "JG-M5",
            "category": "样本不足 N<30",
            "desc": "样本量闸门把 N<30 改回可判（check_sample_size 不再拦截）",
            "file": "src/stockpassion/judgment_gate.py",
            "replacements": [(
                "    if n is None or n < min_n:\n",
                "    if False and (n is None or n < min_n):\n",
            )],
            "test": "tests/test_judgment_gate.py::test_insufficient_sample_gate_n_lt_30_cannot_judge",
        },
        {
            "id": "JG-M6",
            "category": "不能判不产生产出",
            "desc": "不能判结论偷偷带上默认档位 0（to_dict 输出 tier=0）",
            "file": "src/stockpassion/judgment_gate.py",
            "replacements": [(
                '            "tier": None,\n',
                '            "tier": 0,\n',
            )],
            "test": "tests/test_judgment_gate.py::test_gate_defines_four_reason_codes_and_no_output_invariant",
        },
        {
            "id": "JG-M7",
            "category": "温度不得影响仓位",
            "desc": "在 A 腿判定模块偷偷接入市场温度（加一行 import）",
            "file": "paper_trading/a_leg.py",
            "mutator": mutate_a_leg_temperature_import,
            "test": "tests/test_judgment_gate.py::test_temperature_isolation_code_assertion_passes_and_catches_wiring",
        },
        {
            "id": "JG-M8",
            "category": "白话正文不出现 pp",
            "desc": "把原因码 not_applicable 塞回可见白话正文（含字母 pp 的缩写）",
            "file": "paper_trading/site_generator.py",
            "replacements": [(
                "            '<p class=\"story\">还有一项历史资料不适用，已如实记录，'\n",
                "            '<p class=\"story\">还有一项历史资料不适用（原因码 not_applicable），已如实记录，'\n",
            )],
            "test": "tests/test_judgment_gate.py::test_visible_plain_text_never_contains_pp_when_not_applicable_gate",
        },
    ]


def prepare_sandbox(sandbox: Path) -> None:
    shutil.copytree(ROOT / "paper_trading", sandbox / "paper_trading",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(ROOT / "src", sandbox / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copytree(ROOT / "scripts", sandbox / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (sandbox / "tests").mkdir(parents=True, exist_ok=True)
    for name in GATE_TESTS:
        shutil.copy2(ROOT / name, sandbox / name)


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
    parser.add_argument("--out", default="docs/mutation_judgment_gate.txt")
    args = parser.parse_args()
    mutations = build_mutations()
    lines: list[str] = []
    summary: list[tuple[str, str, str, str, str]] = []
    with tempfile.TemporaryDirectory(prefix="jg_mutation_") as td:
        sandbox = Path(td)
        prepare_sandbox(sandbox)
        base_rc, base_out = run_pytest(sandbox, GATE_TESTS)
        lines.append("==== 不能判闸门变异验证（临时副本执行，不改工作区） ====")
        lines.append(f"基线（未变异）定向测试：exit={base_rc}")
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
            summary.append((m["id"], m["category"], m["desc"], m["test"], result))
            lines.append(f"==== {m['id']} [{m['category']}] {m['desc']} ====")
            lines.append(f"定向测试：{m['test']}")
            lines.append(f"结果：exit={rc} -> {result}")
            lines.append(out.strip())
            lines.append("")
        restored_rc, restored_out = run_pytest(sandbox, GATE_TESTS)
        lines.append(f"==== 还原后定向测试：exit={restored_rc} ====")
        lines.append(restored_out.strip())
        lines.append("")
        lines.append("==== 变异汇总 ====")
        for mid, cat, desc, test, result in summary:
            lines.append(f"{mid} | {cat} | {result} | {desc} | {test}")
        captured = sum(1 for *_, r in summary if r.startswith("RED"))
        lines.append(f"基线 exit={base_rc}；还原后 exit={restored_rc}；变异总数={len(mutations)}；"
                     f"被捕获={captured}")
        output = "\n".join(lines) + "\n"
        out_path = ROOT / args.out
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(output, encoding="utf-8")
        print(f"mutation verification done: {len(mutations)} mutations, "
              f"captured={captured}, baseline_rc={base_rc}, restored_rc={restored_rc}, out={out_path}")
        if restored_rc != 0 or captured != len(mutations):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
