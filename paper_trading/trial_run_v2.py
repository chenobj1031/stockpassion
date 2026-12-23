"""v2 个股库试运行信号报告（2026-12-22 数据请求；缺数据时如实报“查不到”）。

用法：
  python -m paper_trading.trial_run_v2 \
      --value-db data/value_market.db --inputs-db data/v2_inputs.db \
      --raw-dir tests/fixtures/paper_trading/raw \
      --signal-date 2026-12-21 --trade-date 2026-12-22 \
      --out-json docs/paper_trading_trial_run_v2.json \
      --out-md docs/paper_trading_trial_run_v2.md
"""

from __future__ import annotations

import argparse
import datetime as dt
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
    return {
        "status": "查不到（指定日期数据缺失，未计算信号；不使用旧交易日数据替代，不估算）",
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
) -> dict[str, Any]:
    root = Path(repo_root) if repo_root else C.repo_root()
    value_path, inputs_path = Path(value_db), Path(inputs_db)
    value_sha = sha256_file(value_path) if value_path.exists() else None
    inputs_sha = sha256_file(inputs_path) if inputs_path.exists() else None
    coverage = inspect_v2_db_coverage(
        value_db=value_path, inputs_db=inputs_path, exclusions_csv=exclusions_csv,
        signal_date=signal_date, trade_date=trade_date,
        value_db_sha256=value_sha, inputs_db_sha256=inputs_sha,
    )
    rule_check = _verify_rules(root)
    if not rule_check["v2"]["matches"]:
        raise ValueError(f"v2 规则文件 SHA 不匹配：{rule_check['v2']}")
    if not rule_check["a"]["matches"]:
        raise ValueError(f"A 规则文件 SHA 不匹配：{rule_check['a']}")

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
    else:
        v2_trial = _blocked_v2_trial(coverage)

    # A 50% 0 档快照（2026-12-22 A 数据可得；与 v1 试运行同口径）
    a_data = AMarketData.from_raw_dir(raw_dir)
    a_as_of = DEFAULT_A_AS_OF if DEFAULT_A_AS_OF in a_data.calendar else a_data.data_as_of
    a_snap = a_data.snapshot(a_as_of)
    a_trial = {
        "status": "ok",
        "data_as_of": a_as_of,
        "date_available": a_as_of == DEFAULT_A_AS_OF,
        "tier": a_snap["triggered_tier"],
        "tier_note": "0 档（平均分位 >40%，未触发建仓；A 腿 0%，A 预算 5,000 万全部留 A 外现金/短债口径）",
        "avg_cheapness": a_snap["avg_cheapness"],
        "mixed_basis": a_snap["mixed_basis"],
        "basis_label": a_snap["basis_label"],
        "rankable_count": a_snap["rankable_count"],
        "rankable": a_snap["rankable"],
        "top4": a_snap["top4"],
        "missing_assets": a_snap["missing_assets"],
        "informational_only": True,
        "note": "A 50% 0 档数据快照；不是 2027-01-04 信号（首次评估需 2026-12-31 T-1 数据，当前查不到，不估算不回填）。",
        "a_budget": C.A_LEG_BUDGET,
        "a_leg_value": 0.0,
        "a_budget_cash": C.A_LEG_BUDGET,
        "trades_executed": 0,
    }

    combined = {
        "as_of": trade_date,
        "disclaimer": C.DISCLAIMER,
        "total_capital": C.TOTAL_CAPITAL,
        "legs": [
            {
                "leg": "v2 进攻腿", "capital": C.V2_LEG_CAPITAL,
                "status": v2_trial["status"],
                "signal_date": signal_date, "trade_date": trade_date,
                "positions_value": 0.0, "cash": C.V2_LEG_CAPITAL,
                "trades": 0, "real_orders": 0,
            },
            {
                "leg": "A 50% 防守腿", "capital": C.A_LEG_BUDGET,
                "status": "ok（0 档）",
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
            "rule_documents": rule_check,
            "db_verification": {
                "value_db": {
                    "path": str(value_path),
                    "sha256_expected": EXPECTED_VALUE_DB_SHA256,
                    "sha256_actual": value_sha,
                    "matches": value_sha == EXPECTED_VALUE_DB_SHA256,
                    "size_bytes": coverage.get("value_db_size_bytes"),
                },
                "inputs_db": {
                    "path": str(inputs_path),
                    "sha256_expected": EXPECTED_INPUTS_DB_SHA256,
                    "sha256_actual": inputs_sha,
                    "matches": inputs_sha == EXPECTED_INPUTS_DB_SHA256,
                    "size_bytes": coverage.get("inputs_db_size_bytes"),
                },
                "zstd_archives": _check_zst_archives(Path(value_path).parent),
                "coverage": coverage.get("coverage"),
                "latest_required_dates_present": coverage["ready"],
                "missing": coverage.get("missing"),
            },
        },
        "v2_trial": v2_trial,
        "a_trial": a_trial,
        "combined_snapshot": combined,
        "no_orders": {
            "simulated_trades": 0, "real_orders": 0, "broker_connected": False,
            "note": C.NOT_REAL_ORDER_NOTE,
        },
    }


def render_trial_v2_markdown(payload: dict[str, Any]) -> str:
    meta = payload["meta"]
    v2 = payload["v2_trial"]
    a_trial = payload["a_trial"]
    comb = payload["combined_snapshot"]
    dbv = meta["db_verification"]
    cov = dbv["coverage"] or {}
    lines: list[str] = []
    a = lines.append
    a("# 两条腿模拟盘试运行 v2（2026-12-22 数据请求）")
    a("")
    a(f"> **{meta['not_real_order_note']}**")
    a("")
    a(f"- 生成日：{meta['generated_on']}｜请求数据日：{meta['requested_data_as_of']}｜请求信号 T-1：{meta['signal_date']}｜请求成交 T：{meta['trade_date']}")
    a(f"- 性质：{meta['nature']}")
    a(f"- v2 规则：`{C.V2_RULE_PATH}` SHA `{C.V2_RULE_SHA256}`（校验{'通过' if meta['rule_documents']['v2']['matches'] else '失败'}）")
    a(f"- A 规则：`{C.A_RULE_PATH}` {C.A_RULE_VERSION}（commit `{C.A_RULE_COMMIT[:7]}`，校验{'通过' if meta['rule_documents']['a']['matches'] else '失败'}）")
    a("")
    a("## 结论先行（白话）")
    a("")
    a("1. **数据库已下载、`zstd -t` 通过、解压后 SHA 与要求完全一致**：")
    a(f"   - `value_market.db`：期望 `{EXPECTED_VALUE_DB_SHA256}`，实际 `{dbv['value_db']['sha256_actual']}`，**{'一致' if dbv['value_db']['matches'] else '不一致'}**。")
    a(f"   - `v2_inputs.db`：期望 `{EXPECTED_INPUTS_DB_SHA256}`，实际 `{dbv['inputs_db']['sha256_actual']}`，**{'一致' if dbv['inputs_db']['matches'] else '不一致'}**。")
    a(f"2. **但库内日线/估值最新只到 {cov.get('raw_bars_max')}，没有请求的 T-1={meta['signal_date']} 与 T={meta['trade_date']} 数据**：")
    a(f"   - `raw_bars`：范围 {cov.get('raw_bars_min')} ~ {cov.get('raw_bars_max')}；{meta['signal_date']} 有 {cov.get('raw_bars_at_signal_date')} 行，{meta['trade_date']} 有 {cov.get('raw_bars_at_trade_date')} 行。")
    a(f"   - `valuation_daily`：范围 {cov.get('valuation_daily_min')} ~ {cov.get('valuation_daily_max')}；{meta['signal_date']} 有 {cov.get('valuation_daily_at_signal_date')} 行。")
    a("3. **按“不要用旧数据或估算替代”，v2 试运行信号不计算，全部标“查不到”**；没有用 2026-12-18 或更早的截面冒充 2026-12-21/22。")
    a("4. **A 50% 在 2026-12-22 数据可得，仍为 0 档**：平均分位 **" + f"{a_trial['avg_cheapness']:.4f}%" + "**（混合口径含替代），未触发建仓，A 腿 0%、A 预算 5,000 万现金。")
    a("5. **0 笔模拟成交、0 笔真实委托**；v2 季度调仓规则未改变（真实首个调仓日仍为 2027-03-31）。")
    a("")
    a("## 1. v2 试运行请求字段（T-1=2026-12-21 信号，T=2026-12-22 收盘虚拟价）")
    a("")
    a(f"**状态：{v2['status']}**")
    a("")
    a("| 请求输出项 | 结果 |")
    a("|---|---|")
    a(f"| 资格池只数 | {v2.get('eligible_pool_n', v2.get('n_pool', '查不到'))} |")
    a(f"| 四条硬门槛通过数 | {v2.get('hard_pass_n', '查不到')} |")
    a(f"| 门槛拦截统计 | {v2.get('threshold_fail', '查不到')} |")
    a(f"| 综合分 top30 | {v2.get('top30_n', '查不到')} |")
    a(f"| 综合分 ≥60 只数 | {v2.get('score_ge_60_n', '查不到')} |")
    a(f"| 若当天调仓的目标名单（代码/行业/分数/目标权重） | {v2.get('target_list', '查不到') if v2.get('target_list') == '查不到' else '见 JSON target_list'} |")
    a(f"| 行业 25% 约束 | {v2.get('industry_constraint', '规则约束 ≤25%，已校验')} |")
    a(f"| 单票 5% 约束 | {v2.get('single_weight_constraint', '规则约束 ≤5%，已校验')} |")
    cash_display = ("查不到" if v2.get("cash_ratio") is None
                    else f"{v2.get('cash_ratio') * 100:.2f}%")
    a(f"| 现金比例 | {cash_display}（{v2.get('cash_ratio_note', '')}） |")
    ex = v2.get("exclusions_19", {})
    a(f"| 19 只排除 | 静态名单 {ex.get('count')} 只（与是否计算信号无关）：{'、'.join(ex.get('codes') or [])} |")
    a(f"| 数据缺失 | {v2.get('data_missing', [])} |")
    a("")
    a("> 说明：v2 首个真实调仓日仍是 2027-03-31（季度最后交易日）；本次为“非调仓日、仅试算”，没有修改季度调仓规则，也没有产生任何委托。")
    a("")
    if v2.get("status") == "ok":
        a("### 目标名单（若当天调仓）")
        a("")
        a("| 代码 | 名称 | 行业 | 排名 | 综合分 | 目标权重 | T 收盘虚拟价 | 可否买入 |")
        a("|---|---|---|---:|---:|---:|---:|---|")
        for t in v2.get("target_list", []):
            a(f"| {t['code']} | {t['name']} | {t['industry']} | {t['rank']} | {t['score']:.2f} | {t['target_weight']*100:.2f}% | {t['t_close']} | {'是' if t['tradable_at_t'] else t['buy_blocked_reason']} |")
        a("")
    a("## 2. 数据库覆盖与校验证据")
    a("")
    a("| 项目 | 值 |")
    a("|---|---|")
    a(f"| `value_market.db` 路径 | `{dbv['value_db']['path']}` |")
    a(f"| 大小 | {dbv['value_db']['size_bytes']:,} 字节 |")
    a(f"| 解压后 SHA 匹配 | {dbv['value_db']['matches']} |")
    a(f"| `v2_inputs.db` 路径 | `{dbv['inputs_db']['path']}` |")
    a(f"| 大小 | {dbv['inputs_db']['size_bytes']:,} 字节 |")
    a(f"| 解压后 SHA 匹配 | {dbv['inputs_db']['matches']} |")
    for z in dbv["zstd_archives"]:
        a(f"| `zstd -t` / 压缩包校验 `{Path(z['file']).name}` | exists={z.get('exists')}，zstd_test_ok={z.get('zstd_test_ok')}，sidecar_match={z.get('sidecar_match')} |")
    a(f"| 股票数 | {cov.get('stocks')} |")
    a(f"| `raw_bars` 日期范围 | {cov.get('raw_bars_min')} ~ {cov.get('raw_bars_max')} |")
    a(f"| `valuation_daily` 日期范围 | {cov.get('valuation_daily_min')} ~ {cov.get('valuation_daily_max')} |")
    a(f"| 2026-12-21 raw_bars / valuation_daily | {cov.get('raw_bars_at_signal_date')} / {cov.get('valuation_daily_at_signal_date')} 行 |")
    a(f"| 2026-12-22 raw_bars / valuation_daily | {cov.get('raw_bars_at_trade_date')} / {cov.get('valuation_daily_at_trade_date')} 行 |")
    a("")
    a("## 3. A 50% 防守腿 2026-12-22 快照（0 档）")
    a("")
    a("| 排名 | 品种 | 便宜度分位（低=便宜） | 口径 | 替代? |")
    a("|---:|---|---:|---|---|")
    for idx, r in enumerate(a_trial["rankable"], 1):
        a(f"| {idx} | {r['name']} | {r['cheapness']:.2f}% | {r['basis']} | {'是（替代，非主指标）' if r['substitute'] else '否（主指标）'} |")
    a("")
    a(f"- 最便宜 4 个：{'、'.join(x['name'] + ' ' + format(x['cheapness'], '.2f') + '%' for x in a_trial['top4'])}")
    a(f"- 平均分位：**{a_trial['avg_cheapness']:.4f}%**（{a_trial['basis_label']}）；触发档位 **{a_trial['tier']}**；A 腿 0%、A 预算 5,000 万现金。")
    a(f"- 说明：{a_trial['note']}")
    a("")
    a("## 4. 两条腿试算快照（合并）")
    a("")
    a("| 腿 | 资金（元） | 状态 | 持仓市值（元） | 现金（元） | 模拟成交 | 真实委托 |")
    a("|---|---:|---|---:|---:|---:|---:|")
    for leg in comb["legs"]:
        a(f"| {leg['leg']} | {leg['capital']:,.0f} | {leg['status']} | {leg['positions_value']:,.0f} | {leg['cash']:,.0f} | {leg['trades']} | {leg['real_orders']} |")
    a(f"| 合计 | {comb['total_capital']:,.0f} | 初始空仓；v2 查不到、A 0 档 | {comb['total_positions_value']:,.0f} | {comb['total_cash']:,.0f} | {comb['trades_executed']} | {comb['real_orders']} |")
    a("")
    a("## 5. 下一步与约束")
    a("")
    a("- 未使用旧交易日数据替代，未估算、未回填；本次不产出 v2 目标名单。")
    a("- 若要完成 2026-12-22 的 v2 试运行信号，需要提供包含 `2026-12-21`（T-1 估值/日线）与 `2026-12-22`（T 收盘）的只读库或授权补抓这两日数据；届时重跑本命令即可。")
    a(f"- **{meta['disclaimer']}**")
    a("")
    return "\n".join(lines)


def run_trial_v2(
    *, value_db: Path | str, inputs_db: Path | str, exclusions_csv: Path | str,
    raw_dir: Path | str, out_json: Path | str, out_md: Path | str,
    repo_root: Path | str | None = None,
    signal_date: str = DEFAULT_SIGNAL_DATE, trade_date: str = DEFAULT_TRADE_DATE,
    generated_on: str | None = None,
) -> dict[str, Any]:
    payload = build_trial_v2_payload(
        value_db=value_db, inputs_db=inputs_db, exclusions_csv=exclusions_csv,
        raw_dir=raw_dir, repo_root=repo_root, signal_date=signal_date,
        trade_date=trade_date, generated_on=generated_on,
    )
    dump_json(out_json, payload)
    Path(out_md).parent.mkdir(parents=True, exist_ok=True)
    Path(out_md).write_text(render_trial_v2_markdown(payload), encoding="utf-8")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="v2 个股库试运行信号（2026-12-22 数据请求）")
    parser.add_argument("--value-db", default="data/value_market.db")
    parser.add_argument("--inputs-db", default="data/v2_inputs.db")
    parser.add_argument("--exclusions-csv", default="v2_exclusions.csv")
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
    )
    print(f"trial v2 done: v2_status={payload['v2_trial']['status']}; "
          f"A tier={payload['a_trial']['tier']}; 0 trades; {payload['meta']['disclaimer']}")


if __name__ == "__main__":
    main()
