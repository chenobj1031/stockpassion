"""2026-12-22 数据试运行（设计验证，不产生真实委托）。

用法：
  python -m paper_trading.trial_run --raw-dir /tmp/paper_trading_trial/raw \
      --out-json docs/paper_trading_trial_run_v1.json \
      --out-md docs/paper_trading_trial_run_v1.md
"""

from __future__ import annotations

import argparse
import datetime as dt
from pathlib import Path
from typing import Any

from . import config as C
from .a_leg import ALeg
from .benchmarks import evaluate_a_failure_criteria, evaluate_v2_failure_criteria
from .common import dump_json, sha256_file
from .data_a import AMarketData

DEFAULT_AS_OF = "2026-12-22"


def _verify_rules(root: Path) -> dict[str, Any]:
    v2_path = root / C.V2_RULE_PATH
    a_path = root / C.A_RULE_PATH
    v2_sha = sha256_file(v2_path) if v2_path.exists() else None
    a_sha = sha256_file(a_path) if a_path.exists() else None
    return {
        "v2": {
            "path": C.V2_RULE_PATH, "sha256_expected": C.V2_RULE_SHA256,
            "sha256_actual": v2_sha, "matches": v2_sha == C.V2_RULE_SHA256,
            "approved_date": C.V2_RULE_APPROVED_DATE,
        },
        "a": {
            "path": C.A_RULE_PATH, "version": C.A_RULE_VERSION,
            "branch": C.A_RULE_BRANCH, "commit": C.A_RULE_COMMIT,
            "sha256_expected": C.A_RULE_SHA256, "sha256_actual": a_sha,
            "matches": a_sha == C.A_RULE_SHA256,
        },
    }


def build_trial_payload(
    *,
    raw_dir: Path | str,
    repo_root: Path | str | None = None,
    as_of: str = DEFAULT_AS_OF,
    generated_on: str | None = None,
) -> dict[str, Any]:
    root = Path(repo_root) if repo_root else C.repo_root()
    data = AMarketData.from_raw_dir(raw_dir)
    if as_of not in data.calendar:
        raise ValueError(f"试运行日 {as_of} 不在 A 数据日历内（数据截止 {data.data_as_of}）")

    rule_check = _verify_rules(root)
    if not rule_check["v2"]["matches"]:
        raise ValueError(f"v2 规则文件 SHA 不匹配：{rule_check['v2']}")
    if not rule_check["a"]["matches"]:
        raise ValueError(f"A 规则文件 SHA 不匹配：{rule_check['a']}")

    snap = data.snapshot(as_of)
    # 最近一个月初交易日快照（信息性，供核对规则计算；不当作 2027-01-04 信号）
    month_firsts = data.month_first_dates(data.calendar[0], as_of)
    last_mf = month_firsts[-1] if month_firsts else None
    last_mf_snap = data.snapshot(last_mf) if last_mf else None

    # 起点 2027-01-04 晚于数据截止日：两条腿均为初始空仓现金
    a_engine = ALeg(data, start_date=C.START_DATE, initial_budget=C.A_LEG_BUDGET)
    a_result = a_engine.run()
    a_initial_equity = float(a_result.initial_budget)
    a_daily = a_result.daily  # 试运行期（数据截止 2026-12-22）尚无 2027 交易日

    h00300 = data.levels["hs300"]
    h00922 = data.levels["hongli"]

    v2_criteria = evaluate_v2_failure_criteria(
        [], C.V2_LEG_CAPITAL, h00300, h00922, pnl_ledger={},
    )
    a_criteria = evaluate_a_failure_criteria(a_daily, h00300)

    gaps = list(C.DATA_GAPS) + list(data.data_gaps)

    payload: dict[str, Any] = {
        "meta": {
            "title": "两条腿模拟盘前向跟踪试运行 v1",
            "generated_on": generated_on or dt.date.today().isoformat(),
            "data_as_of": as_of,
            "disclaimer": C.DISCLAIMER,
            "not_real_orders": True,
            "not_real_order_note": C.NOT_REAL_ORDER_NOTE,
            "trial_nature": f"起点 {C.START_DATE} 之前的启动前数据快照试运行；不是回测，不产生真实委托，不改变任何现有仓位。",
            "rule_documents": rule_check,
            "data_source": {
                "a_raw_dir": str(raw_dir),
                "a_source_branch": data.data_notes.get("source_branch"),
                "a_source_commit": data.data_notes.get("source_commit"),
                "a_data_start": data.data_notes.get("data_start"),
                "a_data_as_of": data.data_as_of,
                "a_calendar_days": data.data_notes.get("calendar_days"),
                "a_file_sha256": data.file_hashes,
                "v2_individual_db": "查不到（工作区无 value_market.db / v2_inputs.db；data/ 不入库）",
                "v2_official_index_json_in_repo": "docs/v2_data/H00300_2021_2026.json / H00922_2021_2026.json 截止 2026-12-18；2026-12-22 基准取 A 原始数据 raw_levels.csv 同日值并已列哈希",
            },
        },
        "a_return_basis": data.return_basis_report("2021-01-04", as_of),
        "capital_allocation": {
            "total": C.TOTAL_CAPITAL,
            "v2_leg": C.V2_LEG_CAPITAL,
            "a_leg_budget": C.A_LEG_BUDGET,
            "a_seat_count": C.A_SEAT_COUNT,
            "a_full_seat_target": C.A_FULL_SEAT_TARGET,
            "a_ladder_cum_seat_weight_of_a_budget": C.A_CUM_SEAT_WEIGHT_OF_A_BUDGET,
            "a_ladder_tiers": [
                {"avg_percentile_lte": t, "tier": tier,
                 "seat_target_of_a_budget": C.A_CUM_SEAT_WEIGHT_OF_A_BUDGET[tier],
                 "seat_target_initial_yuan": C.A_FULL_SEAT_TARGET * C.A_CUM_SEAT_WEIGHT_OF_A_BUDGET[tier] / 0.25,
                 "a_leg_total_initial_yuan": C.A_FULL_SEAT_TARGET * 4 * C.A_CUM_SEAT_WEIGHT_OF_A_BUDGET[tier] / 0.25}
                for t, tier in C.A_LADDER_TIERS
            ],
            "separate_ledgers": "v2 与 A 两条腿分开记账、分开对基准；A 阶梯按 A 自身预算净值计，初始与总资金口径 5%/8.75%/12.5% 一致。",
        },
        "start_plan": {
            "start_date": C.START_DATE,
            "initial_positions": "空仓",
            "v2_first_rebalance_date": C.V2_FIRST_REBALANCE_DATE,
            "v2_first_signal": f"{C.V2_FIRST_REBALANCE_DATE} 的上一交易日（T-1；以实际交易日历为准）",
            "v2_rebalance_rule": "每年 3/6/9/12 月最后一个交易日 T，T-1 信号，T 收盘虚拟成交，先卖后买",
            "a_evaluation_rule": "每月首个交易日评估（T-1 信号，T 收盘虚拟成交）；只在有品种清仓后于下一个月第一个交易日补位；不做定期调仓",
            "a_next_evaluation_date": C.A_FIRST_EVAL_DATE,
            "a_next_signal_date": f"{C.A_FIRST_EVAL_DATE} 的上一交易日（T-1）",
            "a_next_signal_status": "查不到：试运行数据截止 2026-12-22，无法计算 2027-01-04 的 T-1 信号；不用 2026-12-22 快照冒充，不估算不回填",
        },
        "accounts_as_of_data_cutoff": {
            "total": {
                "equity": C.TOTAL_CAPITAL, "cash": C.TOTAL_CAPITAL,
                "positions": [], "note": "两条腿合计；初始空仓，模拟记账",
            },
            "v2_leg": {
                "equity": C.V2_LEG_CAPITAL, "cash": C.V2_LEG_CAPITAL,
                "positions": [], "first_rebalance_date": C.V2_FIRST_REBALANCE_DATE,
                "note": f"起点 {C.START_DATE} 前为空仓现金；首个信号日未到",
            },
            "a_leg": {
                "a_budget": a_initial_equity, "a_budget_cash": a_initial_equity,
                "a_leg_value": 0.0, "positions": [], "tier": 0,
                "seats_initialized": False,
                "note": "A 腿 0%、A 内现金 0%；A 预算 5,000 万全部在 A 预算现金（v0.4 口径计入 A 外现金/短债）",
            },
        },
        "a_snapshot_20261222": {
            "informational_only": True,
            "note": f"仅 2026-12-22 数据快照，用于验证便宜度/排名/阶梯计算；不作为 {C.A_FIRST_EVAL_DATE} 信号。",
            **snap,
            "last_month_first_check": {
                "signal_date": last_mf,
                "snapshot": last_mf_snap,
            } if last_mf_snap else None,
        },
        "benchmarks": {
            "as_of": as_of,
            "H00300": h00300.get(as_of),
            "H00922": h00922.get(as_of),
            "source": "raw_levels.csv（2018-2026 与 H00300 日历对齐的同日值）",
            "v2_leg_benchmarks": list(C.V2_BENCHMARKS),
            "a_leg_benchmarks": list(C.A_BENCHMARKS),
            "note": f"基准起点净值待 {C.START_DATE} 实际数据到位后按当日收盘归一；当前仅登记 2026-12-22 水平。",
        },
        "failure_criteria": {
            "v2": {
                "rule_ids": ["R2-60", "R2-60A", "R2-61", "R2-62", "R2-63", "R2-64"],
                **v2_criteria,
            },
            "a": {
                "rule": "5 年滚动年化 < H00300 同期 5 年滚动年化 即失败；只判失败不判成功",
                **a_criteria,
            },
        },
        "data_gaps": gaps,
        "no_orders": {
            "real_orders": 0,
            "broker_connected": False,
            "note": C.NOT_REAL_ORDER_NOTE,
        },
    }
    return payload


def render_markdown(payload: dict[str, Any]) -> str:
    meta = payload["meta"]
    alloc = payload["capital_allocation"]
    plan = payload["start_plan"]
    acc = payload["accounts_as_of_data_cutoff"]
    snap = payload["a_snapshot_20261222"]
    bench = payload["benchmarks"]
    lines: list[str] = []
    a = lines.append
    a("# 两条腿模拟盘前向跟踪试运行 v1（2026-12-22 数据）")
    a("")
    a(f"> **{meta['not_real_order_note']}**")
    a("")
    a(f"- 生成日：{meta['generated_on']}｜数据截止：{meta['data_as_of']}")
    a(f"- 性质：{meta['trial_nature']}")
    a(f"- v2 规则：`{C.V2_RULE_PATH}` SHA256 `{C.V2_RULE_SHA256}`（{C.V2_RULE_APPROVED_DATE} 已批准冻结；文件校验 {'通过' if meta['rule_documents']['v2']['matches'] else '失败'}）")
    a(f"- A 规则：`{C.A_RULE_PATH}` {C.A_RULE_VERSION}（分支 `{C.A_RULE_BRANCH}`，commit `{C.A_RULE_COMMIT[:7]}`；文件校验 {'通过' if meta['rule_documents']['a']['matches'] else '失败'}）")
    a("")
    a("## 结论先行（白话）")
    a("")
    a(f"1. **启动前试运行，还没有产生任何模拟成交，更没有真实委托。** 起点 {C.START_DATE}；两条腿初始均空仓；当前总模拟资金 1 亿元：v2 进攻腿 5,000 万、A 50% 防守腿 5,000 万（满档 4 席各 1,250 万）。")
    a(f"2. **v2 首个动作在 {C.V2_FIRST_REBALANCE_DATE} 季末调仓日**（T-1 信号、T 收盘虚拟成交）；2026-12-22 尚未到首个信号日，且工作区查不到个股级原始库（value_market.db 不入库），故 v2 侧不做任何选股或估算。")
    a(f"3. **A 用 2026-12-22 数据算出的便宜度快照**：{snap['judgment']}"
      + (f"，可排名 {snap['rankable_count']} 个品种，最便宜 4 个平均分位 **{snap['avg_cheapness']:.2f}%**（{snap['basis_label']}），触发档位 **{snap['triggered_tier']}**。"
         if snap.get("avg_cheapness") is not None
         else "；主指标缺失，本档不建仓（缺失明细见第 3 节）。")
      + f" 这只是数据快照，**不是 {C.A_FIRST_EVAL_DATE} 的信号**；{C.A_FIRST_EVAL_DATE} 的信号要用 T-1（上一交易日）数据，当前查不到，不估算不回填。")
    a(f"4. **失败判据**：前向跟踪尚无交易日，v2 的 R2-60/60A/61/62/63/64 与 A 的 5 年滚动判据均为**样本不足，不能判**；没有宣布任何成功，也没有放宽容错。")
    a("")
    a("## 1. 资金分配与开始日")
    a("")
    a("| 项目 | 金额/口径 |")
    a("|---|---:|")
    a(f"| 总模拟资金 | {alloc['total']:,.0f} 元 |")
    a(f"| v2 进攻腿 | {alloc['v2_leg']:,.0f} 元 |")
    a(f"| A 50% 防守腿预算 | {alloc['a_leg_budget']:,.0f} 元 |")
    a(f"| A 满档单席 | {alloc['a_full_seat_target']:,.0f} 元 × 4 席 |")
    a(f"| 开始日 | {plan['start_date']}（初始空仓） |")
    a(f"| v2 首个调仓日 | {plan['v2_first_rebalance_date']}（季末最后交易日；T-1 信号，T 收盘成交） |")
    a(f"| A 评估时点 | {plan['a_evaluation_rule']} |")
    a("")
    a("A 建仓阶梯（单席为 A 预算净值比例；初始 5,000 万时等于总资金 5%/8.75%/12.5%）：")
    a("")
    a("| 最便宜 4 个平均分位 | 档位 | 单席累计（占 A 预算） | 单席初始金额（元） | A 腿初始合计（元） |")
    a("|---|---:|---:|---:|---:|")
    for row in alloc["a_ladder_tiers"]:
        a(f"| ≤{row['avg_percentile_lte']:.0f}% / 触发口径 | {row['tier']} | {row['seat_target_of_a_budget']*100:.1f}% | {row['seat_target_initial_yuan']:,.0f} | {row['a_leg_total_initial_yuan']:,.0f} |")
    a("")
    a("## 2. 两条腿账本（数据截止 2026-12-22）")
    a("")
    a("| 账户 | 净值（元） | 现金（元） | 持仓 |")
    a("|---|---:|---:|---|")
    a(f"| 总模拟账户 | {acc['total']['equity']:,.0f} | {acc['total']['cash']:,.0f} | 空仓 |")
    a(f"| v2 进攻腿 | {acc['v2_leg']['equity']:,.0f} | {acc['v2_leg']['cash']:,.0f} | 空仓；首个调仓日 {acc['v2_leg']['first_rebalance_date']} |")
    a(f"| A 50% 防守腿（A 预算） | {acc['a_leg']['a_budget']:,.0f} | {acc['a_leg']['a_budget_cash']:,.0f} | 空仓；档位 0；A 内现金 0% |")
    a("")
    a("## 3. A 腿 2026-12-22 便宜度快照（信息性，非交易信号）")
    a("")
    a("| 排名 | 品种 | 便宜度分位（低=便宜） | 口径 | 替代? |")
    a("|---:|---|---:|---|---|")
    for idx, r in enumerate(snap["rankable"], 1):
        a(f"| {idx} | {r['name']} | {r['cheapness']:.2f}% | {r['basis']} | {'是（替代，非主指标）' if r['substitute'] else '否（主指标）'} |")
    a("")
    a(f"- 最便宜 4 个：{'、'.join(x['name'] + ' ' + format(x['cheapness'], '.2f') + '%' for x in snap['top4']) if snap['top4'] else '无（数据不全、不能判）'}")
    a(f"- 平均分位：**{snap['avg_cheapness']:.4f}%**（{snap['basis_label']}）；触发档位 **{snap['triggered_tier']}**。"
      if snap.get("avg_cheapness") is not None
      else f"- 判定：**{snap['judgment']}**；触发档位 **0**（本档不建仓）。")
    if snap.get("missing_primary"):
        if snap.get("reason_code"):
            a(f"- 不能判原因码：**{snap['reason_code']}**（{snap.get('reason')}）；不产出档位与数量。")
        for m in snap["missing_primary"]:
            a(f"- 数据不全：{m['name']} 缺 **{m['missing_indicator']}**（{m['missing_date']}），退出排名；{m.get('note', '')}")
    elif snap.get("missing_assets"):
        a(f"- 查不到/不可排名品种：{'、'.join(x['name'] for x in snap['missing_assets'])}")
    a(f"- 说明：{snap['note']}")
    if snap.get("last_month_first_check"):
        lmc = snap["last_month_first_check"]
        ls = lmc["snapshot"]
        a(f"- 核对面板：最近一个月初交易日 {lmc['signal_date']} {ls['judgment']}"
          + (f"，平均分位 {ls['avg_cheapness']:.4f}%，触发档位 {ls['triggered_tier']}（{ls['basis_label']}）。"
             if ls.get("avg_cheapness") is not None else "，本档不建仓。"))
    a("")
    a("## 4. 基准与失败判据")
    a("")
    a(f"- 基准水平（{bench['as_of']}）：H00300 = {bench['H00300']}，H00922 = {bench['H00922']}（来源：{bench['source']}）。")
    a(f"- v2 对照：{'、'.join(bench['v2_leg_benchmarks'])}；A 对照：{'、'.join(bench['a_leg_benchmarks'])}。")
    a("")
    a("### v2 进攻腿失败判据（R2-60/60A/61/62/63/64）")
    a("")
    a("| 规则 | 阈值 | 实际 | 状态 | 说明 |")
    a("|---|---|---|---|---|")
    for it in payload["failure_criteria"]["v2"]["items"]:
        actual = it["actual"]
        if isinstance(actual, float):
            actual = f"{actual:.4f}"
        a(f"| {it['rule_id']} {it['name']} | {it['threshold']} | {actual} | {it['status']} | {it['note'] or ''} |")
    a("")
    a(f"- 综合：{payload['failure_criteria']['v2']['overall_label']}。")
    a("")
    a("### A 50% 防守腿失败判据（5 年滚动年化 vs H00300，只判失败不判成功）")
    a("")
    a(f"- 状态：**{payload['failure_criteria']['a']['overall_label']}**；月末 5 年窗口 N={payload['failure_criteria']['a']['n_windows']}。")
    a(f"- 说明：{payload['failure_criteria']['a']['note']}")
    a("")
    a("## 5. 数据缺口与披露清单")
    a("")
    a("| 项目 | 状态 | 说明 |")
    a("|---|---|---|")
    for g in payload["data_gaps"]:
        a(f"| {g['item']} | {g['status']} | {g['detail']} |")
    a("")
    a("## 6. 复现方式")
    a("")
    a("```bash")
    a("python -m paper_trading.trial_run --raw-dir <A四份原始CSV所在目录> \\")
    a("    --out-json docs/paper_trading_trial_run_v1.json \\")
    a("    --out-md docs/paper_trading_trial_run_v1.md")
    a("```")
    a("")
    ds = meta["data_source"]
    a(f"- A 原始数据来自分支 `{ds['a_source_branch']}` commit `{str(ds['a_source_commit'])[:7]}`，文件哈希见试运行 JSON 的 `meta.data_source.a_file_sha256`。")
    a(f"- **{meta['disclaimer']}**")
    a("")
    return "\n".join(lines)


def run_trial(*, raw_dir: Path | str, out_json: Path | str, out_md: Path | str,
              repo_root: Path | str | None = None, as_of: str = DEFAULT_AS_OF,
              generated_on: str | None = None) -> dict[str, Any]:
    payload = build_trial_payload(
        raw_dir=raw_dir, repo_root=repo_root, as_of=as_of, generated_on=generated_on,
    )
    dump_json(out_json, payload)
    Path(out_md).parent.mkdir(parents=True, exist_ok=True)
    Path(out_md).write_text(render_markdown(payload), encoding="utf-8")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="两条腿模拟盘 2026-12-22 数据试运行")
    parser.add_argument("--raw-dir", default="data/a_simulation_backtest_v1/raw")
    parser.add_argument("--out-json", default="docs/paper_trading_trial_run_v1.json")
    parser.add_argument("--out-md", default="docs/paper_trading_trial_run_v1.md")
    parser.add_argument("--as-of", default=DEFAULT_AS_OF)
    parser.add_argument("--generated-on", default=None)
    args = parser.parse_args()
    payload = run_trial(
        raw_dir=args.raw_dir, out_json=args.out_json, out_md=args.out_md,
        as_of=args.as_of, generated_on=args.generated_on,
    )
    print(f"trial run done: data_as_of={payload['meta']['data_as_of']}, "
          f"A snapshot judgment={payload['a_snapshot_20261222']['judgment']}, "
          f"avg={payload['a_snapshot_20261222']['avg_cheapness']}, "
          f"tier={payload['a_snapshot_20261222']['triggered_tier']}; "
          f"{payload['meta']['disclaimer']}")


if __name__ == "__main__":
    main()
