"""运行 1,000 只 PIT 样本回测并生成 docs/value_pilot1000_pit_v1.md。

只读 data/value_pilot1000.db、data/pit.db；不写数据库；不改规则卡/引擎逻辑。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from stockpassion.value_pilot import engine  # noqa: E402
from stockpassion.value_pilot.engine import BacktestConfig  # noqa: E402
from run_value_backtest_pit import (  # noqa: E402
    annual_returns,
    delisted_coverage,
    load_validation,
    pct,
    pp,
)

DEFAULT_DB = ROOT / "data" / "value_pilot1000.db"
PIT_DB = ROOT / "data" / "pit.db"
SAMPLE_1000 = ROOT / "pilot" / "value_pilot1000_pit.json"
SAMPLE_300 = ROOT / "pilot" / "value_pilot300_pit.json"
SNAPSHOT_META = ROOT / "pilot" / "universe_20210104_v2.meta.json"
OUT = ROOT / "docs" / "value_pilot1000_pit_v1.md"
TESTS_JSON = Path("/tmp/value_pilot1000_tests.json")

OLD300 = {
    "total_return": 0.1366, "annual_return": 0.0226, "max_drawdown": -0.1104,
    "sharpe": 0.35, "benchmark_total_return": -0.0316, "excess_total": 0.1682,
    "trades": 111, "avg_holdings": 6.78, "max_holdings": 13,
    "avg_cash_weight": 0.7445, "avg_leg_weight": 0.2555,
    "joint_pass": 52, "evaluated": 3351,
    "seven": {
        "valuation_percentile": (2018, 1333, 0),
        "fcf_yield": (1132, 2219, 0),
        "dividend": (1796, 1525, 30),
        "roe_3y": (554, 2775, 22),
        "roic": (1219, 2132, 0),
        "ocf_to_netprofit_3y": (1338, 2005, 8),
        "debt_ratio": (2631, 720, 0),
    },
    "delisted": {"later": 15, "with_val": 0, "eval": 0, "pass": 0, "bought": 0},
    "st": {"later": 37, "with_val": 26, "eval": 23, "pass": 0, "bought": 0},
    "rolling": [
        ("2021-01-04~2024-01-04", 0.0566, -0.2009, 0.2575),
        ("2022-01-04~2025-01-03", 0.0810, -0.1949, 0.2759),
        ("2023-01-03~2025-12-31", 0.2053, 0.3062, -0.1008),
    ],
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--sample", type=Path, default=SAMPLE_1000)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--tests-json", type=Path, default=TESTS_JSON)
    args = parser.parse_args()

    sample = json.loads(args.sample.read_text(encoding="utf-8"))
    sample300 = json.loads(SAMPLE_300.read_text(encoding="utf-8"))
    codes_1000 = {s["code"] for s in sample["stocks"]}
    codes_300 = {s["code"] for s in sample300["stocks"]}
    overlap = sorted(codes_300 & codes_1000)
    snapshot_meta = json.loads(SNAPSHOT_META.read_text(encoding="utf-8"))

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    validation = load_validation(conn)
    coverage = validation.get("coverage_summary", {}).get("summary", {})
    action_status = {
        r["code"]: {"status": r["status"], "detail": r["detail"], "events_n": r["events_n"]}
        for r in conn.execute("SELECT code, status, detail, events_n FROM corporate_action_status")
    }
    conn.close()

    t0 = time.time()
    data = engine.load_market_data(args.db)
    base_cfg = BacktestConfig()
    base = engine.run_backtest(data, base_cfg)
    sens_configs = [
        ("基准（含退市、缺失分红按缺失处理）", base_cfg),
        ("不含退市股", BacktestConfig(include_delisted=False)),
        ("剔除公司行为缺失/不可核对（unavailable/unverifiable）", BacktestConfig(exclude_missing_actions=True)),
        ("再剔除公司行为部分缺失（partial）", BacktestConfig(exclude_missing_actions=True, exclude_partial_actions=True)),
    ]
    sens_results = [("基准（含退市、缺失分红按缺失处理）", base)]
    for name, cfg in sens_configs[1:]:
        sens_results.append((name, engine.run_backtest(data, cfg)))
    elapsed = time.time() - t0
    m = base.metrics
    cond = base.condition_summary
    info = delisted_coverage(data, sample, base, base_cfg, PIT_DB)
    annual = annual_returns(base.daily)
    first_trade_day = base.trades[0]["date"] if base.trades else None
    post = [r for r in base.daily if first_trade_day and r["date"] >= first_trade_day]
    min_h_post = min((r["holdings"] for r in post), default=0)
    post_reb_leg = []
    for stat in base.rebalance_stats:
        row = next((r for r in base.daily if r["date"] == stat["trade_date"]), None)
        if row and row["equity"]:
            post_reb_leg.append(row["leg_value"] / row["equity"])
    sell_reasons = Counter()
    for stat in base.rebalance_stats:
        sell_reasons.update(stat["sell_reasons"])

    lines: list[str] = []
    add = lines.append
    add("# 价投规则卡 v1.3：1,000 只 PIT 样本回测报告（2021-2026）")
    add("")
    add("日期：2026-12-20（Asia/Shanghai）  ")
    add("规则卡：[rules/value_investing_v1.md](../rules/value_investing_v1.md)（未改动，status=frozen-backtest-only）  ")
    add("样本：[pilot/value_pilot1000_pit.json](../pilot/value_pilot1000_pit.json)（2021-01-04 可用清单 4140 只 + 2021 市值/板块分层，种子 20210104，抓数前冻结）  ")
    add("选样快照：[pilot/universe_20210104_v2.csv](../pilot/universe_20210104_v2.csv)（fallback 股本已加 NOTICE_DATE<=2021-01-04 过滤）  ")
    add("研究库：`data/value_pilot1000.db`（运行期产物，不入库）；raw 库与 `data/pit.db` 只读。  ")
    add("范围：只做研究回测，不接实盘、不下单、不建三仓；未改规则卡、未改引擎逻辑、未调参、未扩全市场。")
    add("")
    add("---")
    add("")
    add("## 1. 结论先行（白话）")
    add("")
    add(f"1. **公告日过滤已修**：190 只后来退市股的 F10 股本现在必须同时满足 `END_DATE<=2021-01-04` 且 `NOTICE_DATE<=2021-01-04`；"
        f"旧快照有 8 只股本因用了公告日晚于基准日的行而偏大/偏小，v2 已回退到基准日前可用股本（例如 000671 从 2020-12-31 回退到 2020-12-15/公告 2020-12-22）。")
    add(f"2. **1,000 只 PIT 样本冻结**：从 2021-01-04 当天存在的 4,140 只中按板块 + 2021-01-04 市值五等分位分层，固定种子 **20210104** 无放回抽 1,000；"
        f"板块 {sample['counts']['board']}；不含名称/退市/ST/收益字段；后来退市 **{len(info['later_delisted'])} 只**、后来曾 ST **{len(info['later_st'])} 只**自然保留。")
    add(f"3. **与 300 只 PIT 样本对照**：重叠 **{len(overlap)} 只**；旧 300 只总收益 {pct(OLD300['total_return'])}（年化 {pct(OLD300['annual_return'])}），"
        f"新 1,000 只总收益 **{pct(m['total_return'])}**（年化 {pct(m['annual_return'])}），最大回撤 **{pct(m['max_drawdown'])}**，夏普 {m['sharpe']:.2f}；"
        f"同期 H00985 基准 {pct(m['benchmark_total_return'])}，超额 **{pp(m['excess_total'])}**（旧 300 超额 {pp(OLD300['excess_total'])}）。")
    add(f"4. **仓位与现金**：平均持仓 {m['avg_holdings']:.2f} 只（最高 {m['max_holdings']} 只），平均现金 {pct(m['avg_cash_weight'])}，"
        f"平均价投腿 {pct(m['avg_leg_weight'])}（调仓后最高 {pct(max(post_reb_leg) if post_reb_leg else None)}，日间最高 {pct(m['max_leg_weight'])}）；"
        f"成交 {m['trades']} 笔（买 {m['buys']} / 卖 {m['sells']}），换手 {m['turnover_total']:.2f}x。")
    add(f"5. **七条联合通过**：{cond['evaluated']:,} 个“股票×复核日”评估中，七条全过 **{cond['joint_pass']}** 个"
        f"（{cond['joint_pass'] / cond['evaluated'] * 100:.2f}%）；旧 300 为 {OLD300['joint_pass']}/{OLD300['evaluated']}。")
    add(f"6. **退市/ST 覆盖**：后来退市 {len(info['later_delisted'])} 只中，有估值 {len(info['with_val'])} 只、被评估 {len(info['evaluated'])} 只、"
        f"七条通过 {len(info['passed'])} 只、买入 {len(info['bought'])} 只；后来曾 ST {len(info['later_st'])} 只中，"
        f"有估值 {len(info['st_with_val'])} 只、被评估 {len(info['st_evaluated'])} 只、通过 {len(info['st_passed'])} 只、买入 {len(info['st_bought'])} 只。")
    add("7. **缺失逐只标注、不回填**：估值/公司行为缺失、公告日异常、退市股无估值等全部列在本报告第 3、4.5、6 节。")
    add("")
    add("---")
    add("")
    add("## 2. 选样与公告日过滤修复")
    add("")
    add(f"- 可用清单：`pit.db stock_life` 中 2021-01-04 当天存在 **N={snapshot_meta['universe_n']}** 只（沪主板 {snapshot_meta['board_counts']['沪主板']}、深主板 {snapshot_meta['board_counts']['深主板']}、创业板 {snapshot_meta['board_counts']['创业板']}、科创板 {snapshot_meta['board_counts']['科创板']}）。")
    add(f"- 2021-01-04 市值：东财当日覆盖 {snapshot_meta['mktcap_source_counts']['eastmoney']} 只；190 只后来退市股用腾讯 2021-01-04（或之前最后收盘）× 东财 F10 股本补齐；覆盖 4140/4140，无缺口。")
    add("- 公告日过滤修复：`pick_equity_row` 只接受 `END_DATE<=2021-01-04` 且 `NOTICE_DATE<=2021-01-04` 的股本行；公告日晚于基准日的行不使用。")
    add(f"- 分层：板块配额 + 板块内 2021-01-04 总市值五等分位配额（最大余数法）；`random.Random(20210104)` 无放回抽 1,000；"
        f"板块配额 {sample['counts']['board_quotas']}；市值五等分位 {sample['counts']['market_cap_bucket']}。")
    add(f"- 与旧 300 只 PIT 样本重叠 **{len(overlap)} 只**；旧 300 只含 **15 只 fallback 股本股**（均为后来退市股），"
        f"本次 NOTICE_DATE 过滤未改变这 15 只的 2021-01-04 股本，故旧样本代码未受本次 fallback 修复影响。")
    add("- 未另跑退市压力样本；本轮主样本自然包含后来退市/ST 股票，压力样本如需要另跑并标“压力样本”。")
    add("")
    add("---")
    add("")
    add("## 3. 数据采集与校验（N=1,000，只写 data/value_pilot1000.db）")
    add("")
    add("| 数据 | 覆盖 | 缺口 |")
    add("| --- | --- | --- |")
    fin_by = coverage.get("financial_by_period", [])
    add(f"| 财务 2018-2026（年报+中报） | {sum(r[2] for r in fin_by):,} 行 | 2018/2019 年报生效日按 2021-01-04 记；2020 年报按公告日 T+1；2026 年报未披露 |")
    val_range = coverage.get("valuation_range", [None, None, 0])
    add(f"| 估值 2016-2026 | {len(data.valuation)}/1000 只有数据，{val_range[2]:,} 行 | {len(coverage.get('valuation_missing_stocks', []))} 只整只查不到；2016-2017 源返回空 |")
    add(f"| raw 日线 | {len(data.raw)}/1000 只 | 退市股用腾讯备用入口；raw 库无退市股 |")
    act_counts = coverage.get("action_status_counts", {})
    add(f"| 分红/送转/配股 2018-2026 | covered {act_counts.get('covered', 0)} / no_event {act_counts.get('no_event', 0)}；事件 {sum(coverage.get('action_type_counts', {}).values()):,} 条 | partial {act_counts.get('partial', 0)}、unverifiable {act_counts.get('unverifiable', 0)} |")
    add("| ST/上市/退市 | pit.db | 退市整理期无单独字段 |")
    bench = coverage.get("benchmark", [0, None, None])
    add(f"| 基准 H00985 | {bench[0]} 行 | 基准含北交所、组合不含 |")
    add("")
    ann = validation.get("announcement_vs_cninfo", {})
    ann_s = ann.get("summary", {})
    val = validation.get("valuation_vs_raw", {})
    val_s = val.get("summary", {})
    div = validation.get("dividend_vs_raw", {})
    div_s = div.get("summary", {})
    add(f"- 公告日 vs 巨潮抽样：**N={ann.get('n', 0)} 对**，一致 {ann_s.get('match', 0)}，不一致 {ann_s.get('mismatch', 0)}，缺 {ann_s.get('missing', 0)}。")
    add(f"- 估值 vs raw：**N={val.get('n', 0):,} 对**，一致 {val_s.get('match', 0):,}，不一致 {val_s.get('mismatch', 0)}；"
        f"剔除停牌填充 {val_s.get('suspension_removed', 0):,} 条 / {val_s.get('suspension_removed_stocks', 0)} 只；估值有但 raw 无 {val_s.get('missing_raw', 0)}。")
    add(f"- 分红除权 vs raw：可核对 **N={div.get('n', 0):,}**；除权日 raw 缺行情 {div_s.get('ex_date_missing_raw', 0)} 条；"
        f"平均绝对偏离 {pct(div_s.get('mean_abs_gap'))}、绝对中位偏离 {pct(div_s.get('median_abs_gap'))}（原 0.20% 为带符号中位数，已更正）。")
    add(f"- 估值整只查不到 N={len(coverage.get('valuation_missing_stocks', []))}：" + "、".join(coverage.get("valuation_missing_stocks", [])) + "。")
    missing_actions = [(c, st) for c, st in sorted(action_status.items()) if st["status"] not in ("covered", "no_event")]
    add(f"- 公司行为缺失/部分缺失 N={len(missing_actions)}：" + "、".join(f"{c}({st['status']})" for c, st in missing_actions) + "。")
    add("")
    add("---")
    add("")
    add("## 4. 回测结果（同一引擎/规则）")
    add("")
    add(f"- 样本股票 N={len(data.stocks)}；交易日 N={m['trading_days']}（{m['start_date']}~{m['end_date']}，{m['years']:.2f} 年）；"
        f"成交 N={m['trades']} 笔（买 {m['buys']} / 卖 {m['sells']}）；持仓平均 {m['avg_holdings']:.2f} 只、最高 {m['max_holdings']} 只、首次建仓后最低 {min_h_post} 只。")
    add("")
    add("| 指标 | 1,000 只 PIT | 300 只 PIT（上一轮） | H00985 基准 |")
    add("| --- | ---: | ---: | ---: |")
    add(f"| 总收益 | **{pct(m['total_return'])}** | {pct(OLD300['total_return'])} | {pct(m['benchmark_total_return'])} |")
    add(f"| 年化收益 | {pct(m['annual_return'])} | {pct(OLD300['annual_return'])} | {pct(m['benchmark_annual_return'])} |")
    add(f"| 最大回撤 | {pct(m['max_drawdown'])} | {pct(OLD300['max_drawdown'])} | {pct(m['benchmark_max_drawdown'])} |")
    add(f"| 夏普 | {m['sharpe']:.2f} | {OLD300['sharpe']:.2f} | {m['benchmark_sharpe']:.2f} |")
    add(f"| 超额（总） | {pp(m['excess_total'])} | {pp(OLD300['excess_total'])} | — |")
    add(f"| 成交笔数 | {m['trades']} | {OLD300['trades']} | — |")
    add(f"| 平均 / 最高持仓 | {m['avg_holdings']:.2f} / {m['max_holdings']} | {OLD300['avg_holdings']} / {OLD300['max_holdings']} | — |")
    add(f"| 平均现金 | {pct(m['avg_cash_weight'])} | {pct(OLD300['avg_cash_weight'])} | — |")
    add(f"| 平均 / 最高腿位 | {pct(m['avg_leg_weight'])} / {pct(m['max_leg_weight'])} | {pct(OLD300['avg_leg_weight'])} / — | — |")
    add(f"| 换手（累计） | {m['turnover_total']:.2f}x | — | — |")
    add("")
    add("### 4.1 买入七条各自通过数与联合通过数")
    add("")
    add(f"评估口径：N={cond['evaluated']:,} 个“股票×复核日”；七条全过 **N={cond['joint_pass']}**（300 只：{OLD300['joint_pass']}/{OLD300['evaluated']}）。")
    add("")
    add("| 条件 | 1,000 通过/不通过/缺失 | 300 通过/不通过/缺失 |")
    add("| --- | ---: | ---: |")
    labels = {
        "valuation_percentile": "① PE/PB 近5年分位 <=30%（或）",
        "fcf_yield": "② FCF收益率 >=3%",
        "dividend": "③+④ 分红（股息率>=近3年中位数 且 近3年至少一次现金分红）",
        "roe_3y": "⑤ ROE>=10% 连续3年",
        "roic": "⑥ ROIC>=8%",
        "ocf_to_netprofit_3y": "⑦ 经营现金流/净利润>=0.8 连续3年",
        "debt_ratio": "⑧ 非金融负债率<=60%",
    }
    for key in ("valuation_percentile", "fcf_yield", "dividend", "roe_3y", "roic", "ocf_to_netprofit_3y", "debt_ratio"):
        c = cond["seven"].get(key, {})
        old = OLD300["seven"][key]
        add(f"| {labels[key]} | {c.get('pass', 0)} / {c.get('fail', 0)} / {c.get('missing', 0)} | {old[0]} / {old[1]} / {old[2]} |")
    add(f"| **七条联合通过** | **{cond['joint_pass']}** | {OLD300['joint_pass']} |")
    add("")
    add("### 4.2 各复核日持仓只数与现金")
    add("")
    add("| 复核日 | 持仓 | 现金 | 目标单票权重 | 锁定票 |")
    add("| --- | ---: | ---: | ---: | --- |")
    for stat in base.rebalance_stats:
        add(f"| {stat['trade_date']} | {stat['holdings_after']} | {stat['cash_after']:,.2f} | "
            f"{pct(stat['target_weight'])} | {','.join(stat['locked_codes']) or '—'} |")
    add("")
    add("### 4.3 年度与 3 年滚动")
    add("")
    add("| 年度 | 交易日 N | 组合收益 | H00985 收益 |")
    add("| --- | ---: | ---: | ---: |")
    for row in annual:
        add(f"| {row['year']} | {row['n_days']} | {pct(row['return'])} | {pct(row['benchmark_return'])} |")
    add("")
    add("| 3 年滚动窗口（仅满 3 年；股票 N=1000） | 交易日 N | 组合收益 | 基准收益 | 超额 | 夏普 |")
    add("| --- | ---: | ---: | ---: | ---: | ---: |")
    for row in m["rolling_3y"]:
        add(f"| {row['start']}~{row['end']} | {row['n_days']} | {pct(row['return'])} | "
            f"{pct(row['benchmark_return'])} | {pp(row['excess'])} | {row['sharpe']:.2f} |")
    add("")
    add("3 年滚动对照（300 只）：" + "；".join(
        f"{w}: 组合 {pct(r)} / 基准 {pct(b)} / 超额 {pp(e)}" for w, r, b, e in OLD300["rolling"]) + "。")
    add("")
    add("### 4.4 事件与卖出")
    add("")
    add(f"- 事件计数：{m['event_counts']}；卖出原因（调仓日）：{dict(sell_reasons)}。")
    add(f"- 现金分红 {m['event_counts'].get('cash_dividend', 0)} 次；送转调股数 {m['event_counts'].get('transfer_share_shares', 0) + m['event_counts'].get('bonus_share_shares', 0)} 次；"
        f"配股 {m['event_counts'].get('rights_issue', 0)} 次；估值修复减半锁定 {m['event_counts'].get('valuation_repair_lock', 0)} 次；ST 清仓 {m['event_counts'].get('st_cleared', 0)} 次；"
        f"退市清仓 {m['event_counts'].get('delist_cleared', 0)} 次、未成交 {m['event_counts'].get('delist_unsold', 0)} 次。")
    add("")
    add("### 4.5 退市/ST 覆盖（后来退市/曾 ST 股票）")
    add("")
    add(f"- 后来退市 **N={len(info['later_delisted'])}** 只：有估值 **{len(info['with_val'])}** 只、无估值 **{len(info['without_val'])}** 只；"
        f"被评估 **{len(info['evaluated'])}** 只（{info['eval_stock_rebalance']} 个股票×复核日）；七条通过 **{len(info['passed'])}** 只（{info['pass_stock_rebalance']} 次）；买入 **{len(info['bought'])}** 只。")
    add(f"- 后来曾 ST **N={len(info['later_st'])}** 只：有估值 **{len(info['st_with_val'])}** 只；被评估 **{len(info['st_evaluated'])}** 只；"
        f"七条通过 **{len(info['st_passed'])}** 只；买入 **{len(info['st_bought'])}** 只。")
    add("")
    add("| 后来退市代码 | 有估值 | 被评估次数 | 通过次数 | 买入 |")
    add("| --- | --- | ---: | ---: | --- |")
    for row in info["details"]:
        add(f"| {row['code']} | {'是' if row['has_val'] else '否'} | {row['eval']} | {row['pass']} | {'是' if row['bought'] else '否'} |")
    add("")
    add("### 4.6 敏感性")
    add("")
    add("| 口径 | 总收益 | 年化 | 最大回撤 | 夏普 | 超额(总) | 成交笔数 | 平均持仓 | 平均现金 | 七条全过 |")
    add("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name, res in sens_results:
        mm = res.metrics
        add(f"| {name} | {pct(mm['total_return'])} | {pct(mm['annual_return'])} | {pct(mm['max_drawdown'])} | "
            f"{mm['sharpe']:.2f} | {pp(mm['excess_total'])} | {mm['trades']} | {mm['avg_holdings']:.2f} | "
            f"{pct(mm['avg_cash_weight'])} | {res.condition_summary['joint_pass']} |")
    add("")
    add("---")
    add("")
    add("## 5. 与 300 只 PIT 样本对照")
    add("")
    add("| 项目 | 300 只 PIT（上一轮） | 1,000 只 PIT |")
    add("| --- | --- | --- |")
    add(f"| 样本数 | 300 | 1000 |")
    add(f"| 代码重叠 | — | {len(overlap)} 只 |")
    add(f"| 总收益 | {pct(OLD300['total_return'])} | **{pct(m['total_return'])}** |")
    add(f"| 年化 | {pct(OLD300['annual_return'])} | {pct(m['annual_return'])} |")
    add(f"| 最大回撤 | {pct(OLD300['max_drawdown'])} | {pct(m['max_drawdown'])} |")
    add(f"| 夏普 | {OLD300['sharpe']:.2f} | {m['sharpe']:.2f} |")
    add(f"| 超额(总) | {pp(OLD300['excess_total'])} | {pp(m['excess_total'])} |")
    add(f"| 七条联合通过 | {OLD300['joint_pass']}/{OLD300['evaluated']} | {cond['joint_pass']}/{cond['evaluated']} |")
    add(f"| 平均现金 | {pct(OLD300['avg_cash_weight'])} | {pct(m['avg_cash_weight'])} |")
    add(f"| 后来退市（有估值/被评估/通过/买入） | {OLD300['delisted']['later']}（0/0/0/0） | {len(info['later_delisted'])}（{len(info['with_val'])}/{len(info['evaluated'])}/{len(info['passed'])}/{len(info['bought'])}） |")
    add(f"| 后来曾 ST（有估值/被评估/通过/买入） | {OLD300['st']['later']}（26/23/0/0） | {len(info['later_st'])}（{len(info['st_with_val'])}/{len(info['st_evaluated'])}/{len(info['st_passed'])}/{len(info['st_bought'])}） |")
    add("")
    add(f"- 重叠代码清单（N={len(overlap)}）：" + "、".join(overlap))
    add("- 说明：上一轮 300 只 PIT 样本是 4,140 只池子中的 300 只子样本；本轮 1,000 只按同一种子/分层重新抽样，二者独立，重叠 100 只。")
    add("")
    add("---")
    add("")
    add("## 6. 缺口与未验证项")
    add("")
    add("1. 选样快照 190 只后来退市股的 F10 股本已按 `END_DATE<=2021-01-04` 且 `NOTICE_DATE<=2021-01-04` 过滤；2 只 2021-01-04 停牌股（002260、002450）用停牌前最后收盘价。")
    add("2. 估值 2016-2017 查不到；早期复核日 5 年分位用 3~5 年可得窗口并标注 truncated；部分退市股估值整只查不到。")
    add("3. 公司行为 partial/unverifiable 逐只见第 3 节；审计非标/违规担保占款未建模；逻辑破坏按规则卡回测不建模。")
    add("4. ST/退市整理期来自 pit.db；退市整理期无单独字段；基准 H00985 含北交所、组合不含。")
    add("5. 样本 N=1,000 是分层小样本，不是全市场 5222 只；阈值仍为“候选，未批准”，不得据此直接上线或调参。")
    add("6. 本轮未另跑退市压力样本；如需要将另跑并标“压力样本”，不混入本结果。")
    add("")
    add("## 7. 复现")
    add("")
    add("```bash")
    add("PYTHONPATH=src python3 scripts/build_universe_20210104.py --workers 8  # 生成 v2 快照（含 NOTICE_DATE 过滤）")
    add("python3 scripts/build_value_pilot1000_pit.py                         # 固定种子选 1000 只")
    add("PYTHONPATH=src python3 scripts/collect_value_pilot300.py --sample pilot/value_pilot1000_pit.json --db data/value_pilot1000.db --step all --workers 10")
    add("PYTHONPATH=src python3 scripts/run_value_backtest_pit1000.py         # 回测并生成本报告")
    add("PYTHONPATH=src python3 -m pytest -o addopts=\"\" -q                  # 全量测试")
    add("```")
    add("")
    if args.tests_json.exists():
        tests = json.loads(args.tests_json.read_text(encoding="utf-8"))
        add(f"全量测试：**{tests.get('passed')} passed, {tests.get('failed')} failed, {tests.get('skipped')} skipped，退出码 {tests.get('exit_code')}**；"
            f"变异验证：{tests.get('mutation', '')}")
    add("")
    add(f"运行耗时约 {elapsed:.1f}s；`data/value_pilot1000.db` 等运行期产物不入库。")
    add("")
    add("边界声明：未改规则卡、未改引擎逻辑、未调参、未扩全市场；未碰趋势线文件与结论；main 未动。")
    add("")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines), encoding="utf-8")
    print(f"写入 {args.out.relative_to(ROOT)}；总收益={pct(m['total_return'])}，七条全过={cond['joint_pass']}/{cond['evaluated']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
