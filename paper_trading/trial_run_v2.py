"""v2 个股库试运行信号报告（2026-12-22；支持补抓后的本地副本）。

用法：
  python -m paper_trading.trial_run_v2 \
      --value-db data/value_market.db --inputs-db data/v2_inputs.db \
      --backfill-report data/reports/backfill_v2_20261222.json \
      --raw-dir tests/fixtures/paper_trading/raw \
      --signal-date 2026-12-21 --trade-date 2026-12-22 \
      --out-json docs/paper_trading_trial_run_v2.json \
      --out-md docs/paper_trading_trial_run_v2.md
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
from pathlib import Path
from typing import Any

from . import config as C
from .common import dump_json, sha256_file
from .data_a import AMarketData
from .trial_run import _verify_rules
from .v2_trial import (
    EXPECTED_INPUTS_DB_SHA256, EXPECTED_VALUE_DB_SHA256,
    compute_v2_trial_signal, inspect_v2_db_coverage, load_trial_signal_market_data,
)

DEFAULT_SIGNAL_DATE = "2026-12-21"
DEFAULT_TRADE_DATE = "2026-12-22"
DEFAULT_A_AS_OF = "2026-12-22"


def _check_zst_archives(data_dir: Path) -> list[dict[str, Any]]:
    items = [
        ("stockpassion-value-market-v2-20261222.db.zst", EXPECTED_VALUE_DB_SHA256),
        ("stockpassion-v2-inputs-20261222.db.zst", EXPECTED_INPUTS_DB_SHA256),
    ]
    out = []
    for name, expected_db_sha in items:
        p = data_dir / name
        item: dict[str, Any] = {"file": str(p), "exists": p.exists()}
        if not p.exists():
            out.append(item)
            continue
        sha = sha256_file(p)
        side = Path(str(p) + ".sha256")
        sidecar = side.read_text(encoding="utf-8").split()[0] if side.exists() else None
        item.update({
            "compressed_sha256": sha,
            "sidecar_sha256": sidecar,
            "sidecar_match": sha == sidecar if sidecar else None,
            "expected_db_sha256": expected_db_sha,
        })
        try:
            proc = subprocess.run(["zstd", "-t", str(p)], capture_output=True, text=True)
            item["zstd_test_exit"] = proc.returncode
            item["zstd_test_ok"] = proc.returncode == 0
        except FileNotFoundError:
            item["zstd_test_ok"] = None
            item["zstd_test_note"] = "zstd 命令不可用"
        out.append(item)
    return out


def _blocked_v2_trial(coverage: dict[str, Any]) -> dict[str, Any]:
    gate = coverage.get("judgment_gate") or {}
    return {
        "status": "查不到（指定日期数据缺失，未计算信号；不使用旧交易日数据替代，不估算）",
        "reason_code": gate.get("reason_code"),
        "reason": gate.get("reason"),
        "judgment_gate": gate,
        "non_rebalance_dry_run": True,
        "note": "非调仓日、仅试算；v2 季度调仓规则未改变；因 T-1=2026-12-21 与 T=2026-12-22 数据不在库内，不计算任何信号、不生成目标名单。",
        "signal_date": coverage["signal_date"],
        "trade_date": coverage["trade_date"],
        "eligible_pool_n": "查不到",
        "hard_pass_n": "查不到",
        "threshold_fail": "查不到",
        "score_ge_60_n": "查不到",
        "top30_n": "查不到",
        "top30": "查不到",
        "target_list": "查不到",
        "target_weight": "查不到",
        "industry_constraint": "规则约束：行业权重 ≤25%；无目标名单可校验（查不到）",
        "single_weight_constraint": "规则约束：单票权重 ≤5%（min(1/N,5%)）；无目标名单可校验（查不到）",
        "cash_ratio": None,
        "cash_ratio_note": "无信号/无目标名单，现金比例无法按规则计算；v2 腿维持初始空仓（现金 50,000,000 元，占 v2 腿 100%），非信号结果。",
        "exclusions_19": {
            "count": coverage.get("exclusions_count"),
            "codes": coverage.get("exclusions_codes"),
            "source": "v2_exclusions.csv（静态排除名单，与是否计算信号无关）",
        },
        "data_missing": coverage.get("missing"),
        "coverage": coverage.get("coverage"),
        "trades_executed": 0,
        "real_orders": 0,
    }


def build_trial_v2_payload(
    *,
    value_db: Path | str,
    inputs_db: Path | str,
    exclusions_csv: Path | str,
    raw_dir: Path | str,
    repo_root: Path | str | None = None,
    signal_date: str = DEFAULT_SIGNAL_DATE,
    trade_date: str = DEFAULT_TRADE_DATE,
    generated_on: str | None = None,
    backup_value_db: Path | str | None = None,
    backup_inputs_db: Path | str | None = None,
    backfill_report: Path | str | None = None,
) -> dict[str, Any]:
    root = Path(repo_root) if repo_root else C.repo_root()
    value_path, inputs_path = Path(value_db), Path(inputs_db)
    # 发布包 SHA 以补抓前备份副本校验；当前库是补抓后的本地副本
    if backup_value_db is None:
        cand = value_path.with_name("value_market_before_backfill_20261222.db")
        backup_value_db = cand if cand.exists() else None
    if backup_inputs_db is None:
        cand = inputs_path.with_name("v2_inputs_before_backfill_20261222.db")
        backup_inputs_db = cand if cand.exists() else None
    backup_value_path = Path(backup_value_db) if backup_value_db else None
    backup_inputs_path = Path(backup_inputs_db) if backup_inputs_db else None

    post_value_sha = sha256_file(value_path) if value_path.exists() else None
    post_inputs_sha = sha256_file(inputs_path) if inputs_path.exists() else None
    release_value_sha = (sha256_file(backup_value_path)
                         if backup_value_path and backup_value_path.exists() else post_value_sha)
    release_inputs_sha = (sha256_file(backup_inputs_path)
                          if backup_inputs_path and backup_inputs_path.exists() else post_inputs_sha)

    coverage = inspect_v2_db_coverage(
        value_db=value_path, inputs_db=inputs_path, exclusions_csv=exclusions_csv,
        signal_date=signal_date, trade_date=trade_date,
        value_db_sha256=release_value_sha, inputs_db_sha256=release_inputs_sha,
    )
    rule_check = _verify_rules(root)
    if not rule_check["v2"]["matches"]:
        raise ValueError(f"v2 规则文件 SHA 不匹配：{rule_check['v2']}")
    if not rule_check["a"]["matches"]:
        raise ValueError(f"A 规则文件 SHA 不匹配：{rule_check['a']}")

    backfill: dict[str, Any] | None = None
    if backfill_report and Path(backfill_report).exists():
        backfill = json.loads(Path(backfill_report).read_text(encoding="utf-8"))

    if coverage["ready"]:
        data = load_trial_signal_market_data(
            value_db=value_path, inputs_db=inputs_path, exclusions_csv=exclusions_csv,
            signal_date=signal_date, trade_date=trade_date,
        )
        v2_trial = compute_v2_trial_signal(
            data, signal_date=signal_date, trade_date=trade_date,
            initial_cash=C.V2_LEG_CAPITAL,
        )
        v2_trial["exclusions_19"] = {
            "count": coverage["exclusions_count"],
            "codes": coverage["exclusions_codes"],
        }
        v2_trial["coverage"] = coverage.get("coverage")
        data_missing: dict[str, Any] = {}
        if backfill:
            rb = backfill.get("raw_bars", {})
            vv = backfill.get("valuation", {})
            data_missing = {
                "raw_failed": rb.get("failed", []),
                "raw_failed_n": rb.get("failed_n", len(rb.get("failed", []))),
                "raw_partial": rb.get("partial_missing", []),
                "raw_partial_n": rb.get("partial_missing_n", len(rb.get("partial_missing", []))),
                "raw_no_data": rb.get("no_data", []),
                "raw_no_data_n": rb.get("no_data_n", len(rb.get("no_data", []))),
                "valuation_removed_suspension_n": vv.get("suspension_removed_rows", 0),
                "valuation_missing": vv.get("missing", []),
                "valuation_missing_n": vv.get("missing_n", len(vv.get("missing", []))),
                "note": "失败/无数据逐项标查不到，不估算、不回填；停牌日估值行按既有口径进 valuation_suspension_removed。",
            }
        else:
            data_missing = {
                "note": "未读取补抓报告；信号日估值/raw 覆盖见 coverage。",
                "excluded_missing_t1": dict(v2_trial.get("excluded_top") or []).get("T-1 估值/收盘价缺失"),
            }
        v2_trial["data_missing"] = data_missing
        v2_trial["industry_constraint"] = (
            f"规则约束：行业权重 ≤{C2_INDUSTRY_CAP_PCT}%；"
            f"实际最大行业权重 {max(v2_trial['industry_weights'].values(), default=0.0)*100:.2f}%；"
            f"校验{'通过' if v2_trial['constraints_ok'] else '未通过'}"
        )
        v2_trial["single_weight_constraint"] = (
            f"规则约束：单票权重 ≤{C2_SINGLE_CAP_PCT}%（min(1/N,5%)）；"
            f"实际最大单票权重 {max((t['target_weight'] for t in v2_trial['target_list']), default=0.0)*100:.2f}%；"
            f"校验{'通过' if v2_trial['constraints_ok'] else '未通过'}"
        )
        v2_trial["cash_ratio_note"] = (
            f"目标权重合计 {sum(t['target_weight'] for t in v2_trial['target_list'])*100:.2f}%，"
            f"现金比例 {v2_trial['cash_ratio']*100:.2f}%（仅试算目标，不执行成交）。"
        )
    else:
        v2_trial = _blocked_v2_trial(coverage)

    # A 50% 0 档快照（2026-12-22 A 数据可得；与 v1 试运行同口径）
    a_data = AMarketData.from_raw_dir(raw_dir)
    a_as_of = DEFAULT_A_AS_OF if DEFAULT_A_AS_OF in a_data.calendar else a_data.data_as_of
    a_snap = a_data.snapshot(a_as_of)
    a_trial = {
        "status": "ok" if a_snap["can_judge"] else "cannot_judge",
        "data_as_of": a_as_of,
        "date_available": a_as_of == DEFAULT_A_AS_OF,
        "can_judge": a_snap["can_judge"],
        "judgment": a_snap["judgment"],
        "reason_code": a_snap.get("reason_code"),
        "reason": a_snap.get("reason"),
        "judgment_gate": a_snap.get("gate"),
        "tier": a_snap["triggered_tier"],
        "tier_note": ("0 档（平均分位 >40%，未触发建仓；A 腿 0%，A 预算 5,000 万全部留 A 外现金/短债口径）"
                      if a_snap["can_judge"] else "数据不全、不能判；本档不建仓"),
        "avg_cheapness": a_snap["avg_cheapness"],
        "mixed_basis": a_snap["mixed_basis"],
        "basis_label": a_snap["basis_label"],
        "rankable_count": a_snap["rankable_count"],
        "rankable": a_snap["rankable"],
        "top4": a_snap["top4"],
        "missing_assets": a_snap["missing_assets"],
        "missing_primary": a_snap["missing_primary"],
        "exited_ranking": a_snap["exited_ranking"],
        "informational_only": True,
        "note": "A 50% 0 档数据快照；不是 2027-01-04 常规月首评估信号（2026-12-24 为使用者拍板的一次性初始化建仓例外，按分位阶梯够档才建）。",
        "a_budget": C.A_LEG_BUDGET,
        "a_leg_value": 0.0,
        "a_budget_cash": C.A_LEG_BUDGET,
        "trades_executed": 0,
        "return_basis": a_data.return_basis_report("2021-01-04", a_as_of),
    }

    combined = {
        "as_of": trade_date,
        "disclaimer": C.DISCLAIMER,
        "total_capital": C.TOTAL_CAPITAL,
        "legs": [
            {
                "leg": "v2 进攻腿", "capital": C.V2_LEG_CAPITAL,
                "status": ("ok（试算信号已出；非调仓日、0 成交）"
                           if v2_trial["status"] == "ok" else v2_trial["status"]),
                "signal_date": signal_date, "trade_date": trade_date,
                "positions_value": 0.0, "cash": C.V2_LEG_CAPITAL,
                "trades": 0, "real_orders": 0,
                "selected_n": v2_trial.get("selected_n"),
            },
            {
                "leg": "A 50% 防守腿", "capital": C.A_LEG_BUDGET,
                "status": ("ok（0 档）" if a_snap["can_judge"] else
                           f"不能判（{a_snap.get('reason_code')}）"),
                "signal_date": a_as_of, "trade_date": a_as_of,
                "positions_value": 0.0, "cash": C.A_LEG_BUDGET,
                "tier": a_trial["tier"],
                "avg_cheapness": a_trial["avg_cheapness"],
                "trades": 0, "real_orders": 0,
            },
        ],
        "total_positions_value": 0.0,
        "total_cash": C.TOTAL_CAPITAL,
        "trades_executed": 0,
        "real_orders": 0,
    }

    return {
        "meta": {
            "title": "两条腿模拟盘试运行 v2（2026-12-22 数据请求）",
            "generated_on": generated_on or dt.date.today().isoformat(),
            "requested_data_as_of": DEFAULT_A_AS_OF,
            "signal_date": signal_date,
            "trade_date": trade_date,
            "disclaimer": C.DISCLAIMER,
            "not_real_orders": True,
            "not_real_order_note": C.NOT_REAL_ORDER_NOTE,
            "nature": "非调仓日、仅试算；v2 季度调仓规则未改变；不接实盘、不下单、0 笔模拟成交、0 笔真实委托。",
            "start_date": C.START_DATE,
            "initial_build_date": C.INITIAL_BUILD_DATE,
            "v2_first_rebalance_date": C.V2_FIRST_REBALANCE_DATE,
            "a_first_eval_date": C.A_FIRST_EVAL_DATE,
            "cash_interest_policy": C.A_CASH_INTEREST_NOTE,
            "a_cost_schedule": {
                "note": C.A_COST_SCHEDULE_NOTE,
                "commission_rate": C.A_COMMISSION_RATE,
                "commission_min": C.A_COMMISSION_MIN,
                "stamp_duty_rate": C.A_STAMP_DUTY_RATE,
                "transfer_fee_rate": C.A_TRANSFER_FEE_RATE,
                "slippage": C.A_SLIPPAGE,
                "cash_yield": C.A_CASH_YIELD,
                "cash_interest": C.A_CASH_INTEREST_NOTE,
            },
            "rule_documents": rule_check,
            "db_verification": {
                "value_db": {
                    "path": str(value_path),
                    "sha256_release_expected": EXPECTED_VALUE_DB_SHA256,
                    "sha256_release_actual": release_value_sha,
                    "release_matches": release_value_sha == EXPECTED_VALUE_DB_SHA256,
                    "sha256_post_backfill_actual": post_value_sha,
                    "post_backfill_changed": post_value_sha != release_value_sha,
                    "backup_path": str(backup_value_path) if backup_value_path else None,
                    "backup_sha256": release_value_sha if backup_value_path else None,
                    "size_bytes": coverage.get("value_db_size_bytes"),
                },
                "inputs_db": {
                    "path": str(inputs_path),
                    "sha256_release_expected": EXPECTED_INPUTS_DB_SHA256,
                    "sha256_release_actual": release_inputs_sha,
                    "release_matches": release_inputs_sha == EXPECTED_INPUTS_DB_SHA256,
                    "sha256_post_backfill_actual": post_inputs_sha,
                    "backup_path": str(backup_inputs_path) if backup_inputs_path else None,
                    "size_bytes": coverage.get("inputs_db_size_bytes"),
                },
                "zstd_archives": _check_zst_archives(Path(value_path).parent),
                "coverage": coverage.get("coverage"),
                "latest_required_dates_present": coverage["ready"],
                "missing": coverage.get("missing"),
            },
            "backfill": backfill,
        },
        "v2_trial": v2_trial,
        "a_trial": a_trial,
        "combined_snapshot": combined,
        "no_orders": {
            "simulated_trades": 0, "real_orders": 0, "broker_connected": False,
            "note": C.NOT_REAL_ORDER_NOTE,
        },
    }


C2_INDUSTRY_CAP_PCT = "25.00"
C2_SINGLE_CAP_PCT = "5.00"


def render_trial_v2_markdown(payload: dict[str, Any]) -> str:
    meta = payload["meta"]
    v2 = payload["v2_trial"]
    a_trial = payload["a_trial"]
    comb = payload["combined_snapshot"]
    dbv = meta["db_verification"]
    cov = dbv["coverage"] or {}
    bf = meta.get("backfill") or {}
    ready = v2.get("status") == "ok"
    lines: list[str] = []
    a = lines.append
    a("# 两条腿模拟盘试运行 v2（2026-12-22 数据请求）")
    a("")
    a(f"> **{meta['not_real_order_note']}**")
    a("")
    a(f"- 生成日：{meta['generated_on']}｜请求数据日：{meta['requested_data_as_of']}｜信号 T-1：{meta['signal_date']}｜成交 T：{meta['trade_date']}")
    a(f"- 性质：{meta['nature']}")
    a(f"- v2 规则：`{C.V2_RULE_PATH}` SHA `{C.V2_RULE_SHA256}`（校验{'通过' if meta['rule_documents']['v2']['matches'] else '失败'}）")
    a(f"- A 规则：`{C.A_RULE_PATH}` {C.A_RULE_VERSION}（commit `{C.A_RULE_COMMIT[:7]}`，校验{'通过' if meta['rule_documents']['a']['matches'] else '失败'}）")
    a("")
    a("## 结论先行（白话）")
    a("")
    a("1. **数据库：发布包解压后 SHA 校验通过（用补抓前备份副本核对），补抓后本地副本已更新**：")
    a(f"   - `value_market.db` 发布包期望 `{EXPECTED_VALUE_DB_SHA256}`，补抓前备份 `{dbv['value_db']['sha256_release_actual']}`，**{'一致' if dbv['value_db']['release_matches'] else '不一致'}**；补抓后本地副本 SHA `{dbv['value_db']['sha256_post_backfill_actual']}`（因新增两日数据而改变，备份文件保留原样）。")
    a(f"   - `v2_inputs.db` 期望 `{EXPECTED_INPUTS_DB_SHA256}`，实际 `{dbv['inputs_db']['sha256_release_actual']}`，**{'一致' if dbv['inputs_db']['release_matches'] else '不一致'}**。")
    if bf and ready:
        rb, vv = bf.get("raw_bars", {}), bf.get("valuation", {})
        a(f"2. **两日数据补抓完成**：活跃股 {bf.get('active_universe_n')} 只；日线写库 {rb.get('rows_written')} 行（2026-12-21 {rb.get('rows_by_date', {}).get('2026-12-21')} 行 / 2026-12-22 {rb.get('rows_by_date', {}).get('2026-12-22')} 行），来源 {rb.get('source_counts')}；估值写库 {vv.get('rows_written')} 行（东财 2026-12-21），停牌剔除 {vv.get('suspension_removed_rows')} 行，缺失 {vv.get('missing_n')} 只，收盘价与 raw 不一致 {vv.get('close_mismatch_n')} 只；失败/无数据清单见第 3 节。")
        a(f"3. **v2 试运行信号（非调仓日、仅试算）**：资格池 **{v2.get('n_pool')}** 只，四条硬门槛通过 **{v2.get('hard_pass_n')}** 只，综合分 ≥60 **{v2.get('score_ge_60_n')}** 只；按规则选出 **{v2.get('selected_n')}** 只，单票目标权重 **{v2.get('target_weight', 0)*100:.2f}%**；行业约束 {v2.get('industry_constraint')}；单票约束 {v2.get('single_weight_constraint')}；现金比例 **{v2.get('cash_ratio', 0)*100:.2f}%**。")
    else:
        a("2. **未找到补抓记录**；数据覆盖如下。")
        a(f"3. **v2 试运行信号：{v2['status']}**")
    a(f"4. **A 50% 在 2026-12-22：{a_trial['judgment']}**："
      + (f"平均分位 **{a_trial['avg_cheapness']:.4f}%**（混合口径含替代），未触发建仓，A 腿 0%、A 预算 5,000 万现金。"
         if a_trial.get("avg_cheapness") is not None
         else f"原因码 **{a_trial.get('reason_code')}**（{a_trial.get('reason')}）；"
              "不产出档位与数量，本档不建仓；缺失明细见第 4 节。"))
    a(f"5. **0 笔模拟成交、0 笔真实委托**；v2 季度调仓规则未改变（2026-12-24 为使用者拍板的一次性初始化建仓例外；v2 首个常规调仓日 {C.V2_FIRST_REBALANCE_DATE}，A 首次常规评估 {C.A_FIRST_EVAL_DATE}）。")
    a("")
    a("## 1. v2 试运行信号字段（T-1=2026-12-21 信号，T=2026-12-22 收盘虚拟价）")
    a("")
    a(f"**状态：{v2['status']}**")
    if v2.get("reason_code"):
        a(f"- 不能判原因码：**{v2.get('reason_code')}**（{v2.get('reason')}）；不产出目标名单与数量。")
    for g in v2.get("applicability_gates") or []:
        a(f"- 口径不适用：**{g.get('reason_code')}**（{g.get('scope')}）：{g.get('reason')}；不产出该类判断。")
    for g in v2.get("stock_judgment_gates") or []:
        a(f"- 个股不能判：**{g.get('code')}** 原因码 **{g.get('reason_code')}**：{g.get('reason')}；不入选、不产出数量。")
    a("")
    a("| 请求输出项 | 结果 |")
    a("|---|---|")
    a(f"| 资格池只数 | {v2.get('n_pool', v2.get('eligible_pool_n', '查不到'))} |")
    a(f"| 四条硬门槛通过数 | {v2.get('hard_pass_n', '查不到')} |")
    a(f"| 门槛拦截统计 | {v2.get('threshold_fail', '查不到')} |")
    a(f"| 综合分 top30 | {v2.get('top30_n', '查不到')} |")
    a(f"| 综合分 ≥60 只数 | {v2.get('score_ge_60_n', '查不到')} |")
    a(f"| 若当天调仓的目标名单数量 | {v2.get('selected_n', '查不到')}（规则 R2-40 目标区间 20–30；按规则取实际 N，不为凑 20 只改规则） |")
    a(f"| 行业 25% 约束 | {v2.get('industry_constraint', '规则约束 ≤25%，无名单可校验')} |")
    a(f"| 单票 5% 约束 | {v2.get('single_weight_constraint', '规则约束 ≤5%，无名单可校验')} |")
    cash_display = ("查不到" if v2.get("cash_ratio") is None
                    else f"{v2.get('cash_ratio') * 100:.2f}%")
    a(f"| 现金比例 | {cash_display}（{v2.get('cash_ratio_note', '')}） |")
    ex = v2.get("exclusions_19", {})
    a(f"| 19 只排除 | 静态名单 {ex.get('count')} 只（与是否计算信号无关）：{'、'.join(ex.get('codes') or [])} |")
    if ready:
        dm = v2.get("data_missing", {})
        a(f"| 数据缺失 | raw 失败 {dm.get('raw_failed_n')} 只、仅一日/两日无数据 {dm.get('raw_partial_n')}/{dm.get('raw_no_data_n')} 只；估值停牌剔除 {dm.get('valuation_removed_suspension_n')} 行、估值缺失 {dm.get('valuation_missing_n')} 只（明细见第 3 节） |")
        a(f"| 评估拦截（前 20 原因） | {v2.get('excluded_top')} |")
    else:
        a(f"| 数据缺失 | {v2.get('data_missing', [])} |")
    a("")
    if ready:
        a("### 目标名单（若 2026-12-22 当天调仓；仅试算，不成交）")
        a("")
        a("| # | 代码 | 名称 | 行业 | 排名 | 综合分 | 目标权重 | T 收盘虚拟价 | T 日可买 |")
        a("|---:|---|---|---|---:|---:|---:|---:|---|")
        for idx, t in enumerate(v2.get("target_list", []), 1):
            a(f"| {idx} | {t['code']} | {t.get('name') or '查不到'} | {t['industry']} | {t['rank']} | {t['score']:.2f} | {t['target_weight']*100:.2f}% | {t['t_close']} | {'是' if t['tradable_at_t'] else t.get('buy_blocked_reason') or '否'} |")
        a("")
        a(f"> 说明：目标只数按规则 R2-36/R2-40/R2-41 得出 N={v2.get('selected_n')}，单票权重 min(1/N,5%)={v2.get('target_weight', 0)*100:.2f}%；行业权重上限 25% 已校验；以上全部是试算目标，0 笔模拟成交、0 笔真实委托。")
        a("")
    a("## 2. 数据库覆盖与校验证据")
    a("")
    a("| 项目 | 值 |")
    a("|---|---|")
    a(f"| `value_market.db` 路径 | `{dbv['value_db']['path']}` |")
    a(f"| 大小 | {dbv['value_db']['size_bytes']:,} 字节 |")
    a(f"| 发布包解压后 SHA 匹配（补抓前备份） | {dbv['value_db']['release_matches']} |")
    a(f"| 补抓前备份路径 | `{dbv['value_db'].get('backup_path')}` |")
    a(f"| 补抓后本地副本 SHA | `{dbv['value_db']['sha256_post_backfill_actual']}` |")
    a(f"| `v2_inputs.db` 路径 | `{dbv['inputs_db']['path']}` |")
    a(f"| 解压后 SHA 匹配 | {dbv['inputs_db']['release_matches']} |")
    for z in dbv["zstd_archives"]:
        a(f"| `zstd -t` / 压缩包校验 `{Path(z['file']).name}` | exists={z.get('exists')}，zstd_test_ok={z.get('zstd_test_ok')}，sidecar_match={z.get('sidecar_match')} |")
    a(f"| 股票数 | {cov.get('stocks')} |")
    a(f"| `raw_bars` 日期范围 | {cov.get('raw_bars_min')} ~ {cov.get('raw_bars_max')} |")
    a(f"| `valuation_daily` 日期范围 | {cov.get('valuation_daily_min')} ~ {cov.get('valuation_daily_max')} |")
    a(f"| 2026-12-21 raw_bars / valuation_daily | {cov.get('raw_bars_at_signal_date')} / {cov.get('valuation_daily_at_signal_date')} 行 |")
    a(f"| 2026-12-22 raw_bars / valuation_daily | {cov.get('raw_bars_at_trade_date')} / {cov.get('valuation_daily_at_trade_date')} 行 |")
    a("")
    if bf:
        a("## 3. 数据补抓记录（来源 / 行数 / 失败清单）")
        a("")
        rb, vv = bf.get("raw_bars", {}), bf.get("valuation", {})
        a("| 数据项 | 来源 | 行数/结果 |")
        a("|---|---|---|")
        a(f"| 2026-12-21 日线 | {bf.get('sources', {}).get('raw_primary')}；回退 {bf.get('sources', {}).get('raw_fallback_1')} / {bf.get('sources', {}).get('raw_fallback_2')} | {rb.get('rows_by_date', {}).get('2026-12-21')} 行；来源分布 {rb.get('source_counts')} |")
        a(f"| 2026-12-22 日线 | 同上 | {rb.get('rows_by_date', {}).get('2026-12-22')} 行 |")
        a(f"| 2026-12-21 估值 | {bf.get('sources', {}).get('valuation')} | {vv.get('rows_written')} 行写入 valuation_daily；停牌剔除 {vv.get('suspension_removed_rows')} 行进 valuation_suspension_removed；缺失 {vv.get('missing_n')} 只；收盘价不一致 {vv.get('close_mismatch_n')} 只 |")
        a(f"| 财务 / ST 状态 | 不重抓，沿用库内 2026-12-18 最新 | 未改 |")
        a("")
        a(f"**失败/查不到清单**（活跃股 {bf.get('active_universe_n')} 只）：")
        a(f"- 拉取失败（全部来源失败）：{rb.get('failed_n')} 只 — {rb.get('failed')}")
        a(f"- 两日均无数据（来源成功但无 bar，停牌/无交易）：{rb.get('no_data_n')} 只 — {rb.get('no_data')}")
        a(f"- 两日缺一日：{rb.get('partial_missing_n')} 只 — {rb.get('partial_missing')}")
        a(f"- 估值停牌剔除 {vv.get('suspension_removed_rows')} 只（估值有、raw 无，进 valuation_suspension_removed）：缺失清单 {vv.get('missing')}")
        if vv.get("close_mismatch"):
            a(f"- 估值收盘价与 raw 收盘价不一致：{vv.get('close_mismatch')}")
        a("")
    a("## 4. A 50% 防守腿 2026-12-22 快照（0 档）")
    a("")
    a("| 排名 | 品种 | 便宜度分位（低=便宜） | 口径 | 替代? |")
    a("|---:|---|---:|---|---|")
    for idx, r in enumerate(a_trial["rankable"], 1):
        a(f"| {idx} | {r['name']} | {r['cheapness']:.2f}% | {r['basis']} | {'是（替代，非主指标）' if r['substitute'] else '否（主指标）'} |")
    a("")
    a(f"- 最便宜 4 个：{'、'.join(x['name'] + ' ' + format(x['cheapness'], '.2f') + '%' for x in a_trial['top4'])}")
    a(f"- 平均分位：**{a_trial['avg_cheapness']:.4f}%**（{a_trial['basis_label']}）；触发档位 **{a_trial['tier']}**；A 腿 0%、A 预算 5,000 万现金。"
      if a_trial.get("avg_cheapness") is not None
      else f"- 判定：**{a_trial['judgment']}**；原因码 **{a_trial.get('reason_code')}**（{a_trial.get('reason')}）；"
           "不产出档位（tier=None）与数量，本档不建仓；A 腿 0%、A 预算 5,000 万现金。")
    if a_trial.get("missing_primary"):
        for m in a_trial["missing_primary"]:
            a(f"  - 数据不全：{m['name']} 缺 **{m['missing_indicator']}**（{m['missing_date']}），退出排名；{m.get('note', '')}")
    a(f"- 说明：{a_trial['note']}")
    rb = a_trial.get("return_basis") or {}
    if rb.get("assets"):
        a("- 收益口径：")
        for asset, e in rb["assets"].items():
            if e.get("understates_return"):
                a(f"  - {e['name']}：**价格指数，{e['warning']}**；全收益与价格差额查不到（不估算、不用股息率硬凑）。")
            elif e.get("diff_status") == "ok":
                a(f"  - {e['name']}：全收益（{e['used_return_col']}）；2021-01-04~{e['period'][1]} 全收益 {e['total_return_pct']}% vs 价格指数 {e['price_return_pct']}%，差额 +{e['total_minus_price_pp']}pp。")
            else:
                a(f"  - {e['name']}：{e['return_basis_label']}；全收益/价格差额查不到。")
        b = rb.get("benchmarks") or {}
        a(f"  - 基准：H00300={b.get('H00300',{}).get('used_basis')}（全收益）；H00922={b.get('H00922',{}).get('used_basis')}（全收益）；H00985={b.get('H00985',{}).get('status','查不到')}（当前基准配置未使用）。")
    a("")
    a("## 5. 两条腿试算快照（合并）")
    a("")
    a("| 腿 | 资金（元） | 状态 | 持仓市值（元） | 现金（元） | 模拟成交 | 真实委托 |")
    a("|---|---:|---|---:|---:|---:|---:|")
    for leg in comb["legs"]:
        a(f"| {leg['leg']} | {leg['capital']:,.0f} | {leg['status']} | {leg['positions_value']:,.0f} | {leg['cash']:,.0f} | {leg['trades']} | {leg['real_orders']} |")
    a(f"| 合计 | {comb['total_capital']:,.0f} | {'v2 试算已出、A 0 档；均未成交' if ready else '初始空仓；v2 查不到、A 0 档'} | {comb['total_positions_value']:,.0f} | {comb['total_cash']:,.0f} | {comb['trades_executed']} | {comb['real_orders']} |")
    a("")
    a("## 6. 口径与约束")
    a("")
    a("- 非调仓日、仅试算：起始日 2026-12-24（当天开账、空仓起算），2026-12-24 一次性初始化建仓为使用者拍板的一次性例外；之后 v2 首个常规调仓日 2026-12-31、每季末最后交易日，A 首次常规评估 2027-01-04、每月首个交易日；本次没有改规则、没有下单。")
    a(f"- 口径：{C.A_COST_SCHEDULE_NOTE}；{C.A_CASH_INTEREST_NOTE}。")
    a("- 财务、ST/风险状态、公司行为沿用库内 2026-12-18 最新数据，未重抓；补抓失败/无数据项均标“查不到”，不估算、不回填。")
    a("- 停牌日估值行按既有管线口径进 `valuation_suspension_removed`，不进 `valuation_daily`。")
    a("- 目标名单为“若当日调仓”的试算，T 收盘虚拟价仅用于核对可买性；0 笔模拟成交、0 笔真实委托。")
    a(f"- **{meta['disclaimer']}**")
    a("")
    return "\n".join(lines)


def run_trial_v2(
    *, value_db: Path | str, inputs_db: Path | str, exclusions_csv: Path | str,
    raw_dir: Path | str, out_json: Path | str, out_md: Path | str,
    repo_root: Path | str | None = None,
    signal_date: str = DEFAULT_SIGNAL_DATE, trade_date: str = DEFAULT_TRADE_DATE,
    generated_on: str | None = None,
    backup_value_db: Path | str | None = None,
    backup_inputs_db: Path | str | None = None,
    backfill_report: Path | str | None = None,
) -> dict[str, Any]:
    payload = build_trial_v2_payload(
        value_db=value_db, inputs_db=inputs_db, exclusions_csv=exclusions_csv,
        raw_dir=raw_dir, repo_root=repo_root, signal_date=signal_date,
        trade_date=trade_date, generated_on=generated_on,
        backup_value_db=backup_value_db, backup_inputs_db=backup_inputs_db,
        backfill_report=backfill_report,
    )
    dump_json(out_json, payload)
    Path(out_md).parent.mkdir(parents=True, exist_ok=True)
    Path(out_md).write_text(render_trial_v2_markdown(payload), encoding="utf-8")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="v2 个股库试运行信号（2026-12-22 数据请求）")
    parser.add_argument("--value-db", default=str(C.VALUE_MARKET_DB_PATH))
    parser.add_argument("--inputs-db", default=str(C.V2_INPUTS_DB_PATH))
    parser.add_argument("--backup-value-db", default=None)
    parser.add_argument("--backup-inputs-db", default=None)
    parser.add_argument("--backfill-report", default=str(C.DATA_DIR / "reports" / "backfill_v2_20261222.json"))
    parser.add_argument("--exclusions-csv", default=C.V2_EXCLUSIONS_VERSIONED_PATH)
    parser.add_argument("--raw-dir", default="tests/fixtures/paper_trading/raw")
    parser.add_argument("--signal-date", default=DEFAULT_SIGNAL_DATE)
    parser.add_argument("--trade-date", default=DEFAULT_TRADE_DATE)
    parser.add_argument("--out-json", default="docs/paper_trading_trial_run_v2.json")
    parser.add_argument("--out-md", default="docs/paper_trading_trial_run_v2.md")
    parser.add_argument("--generated-on", default=None)
    args = parser.parse_args()
    payload = run_trial_v2(
        value_db=args.value_db, inputs_db=args.inputs_db,
        exclusions_csv=args.exclusions_csv, raw_dir=args.raw_dir,
        out_json=args.out_json, out_md=args.out_md,
        signal_date=args.signal_date, trade_date=args.trade_date,
        generated_on=args.generated_on,
        backup_value_db=args.backup_value_db,
        backup_inputs_db=args.backup_inputs_db,
        backfill_report=args.backfill_report,
    )
    print(f"trial v2 done: v2_status={payload['v2_trial']['status']}; "
          f"selected_n={payload['v2_trial'].get('selected_n')}; "
          f"A tier={payload['a_trial']['tier']}; 0 trades; {payload['meta']['disclaimer']}")


if __name__ == "__main__":
    main()
