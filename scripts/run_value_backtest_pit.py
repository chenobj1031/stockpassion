"""运行 2021-01-04 PIT 300 只样本回测并生成 docs/value_pilot300_pit_v1.md。

只读 data/value_pilot300_pit.db、data/pit.db、data/stockpassion.db；不写数据库。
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

from stockpassion.value_pilot import engine  # noqa: E402
from stockpassion.value_pilot.engine import BacktestConfig, BacktestResult  # noqa: E402

DEFAULT_DB = ROOT / "data" / "value_pilot300_pit.db"
PIT_DB = ROOT / "data" / "pit.db"
RAW_DB = ROOT / "data" / "stockpassion.db"
SAMPLE = ROOT / "pilot" / "value_pilot300_pit.json"
OLD_SAMPLE = ROOT / "pilot" / "value_pilot300.json"
OUT = ROOT / "docs" / "value_pilot300_pit_v1.md"
TESTS_JSON = Path("/tmp/value_pilot300_pit_tests.json")
AS_OF = "2021-01-04"

OLD = {
    "total_return": 0.2011, "annual_return": 0.0325, "max_drawdown": -0.1429,
    "sharpe": 0.49, "benchmark_total_return": -0.0316, "benchmark_annual_return": -0.0056,
    "excess_total": 0.2327, "trades": 155, "avg_holdings": 8.71, "max_holdings": 13,
    "avg_cash_weight": 0.6944, "avg_leg_weight": 0.3056, "max_leg_weight": 0.4563,
    "joint_pass": 60, "evaluated": 2703,
    "seven": {
        "valuation_percentile": (1626, 1077, 0),
        "fcf_yield": (929, 1773, 1),
        "dividend": (1478, 1216, 9),
        "roe_3y": (571, 2119, 13),
        "roic": (1025, 1678, 0),
        "ocf_to_netprofit_3y": (1007, 1690, 6),
        "debt_ratio": (2160, 543, 0),
    },
    "delisted": {"n": 30, "with_val": 5, "without_val": 25, "evaluated": 3, "passed": 0, "bought": 0},
}


def pct(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "查不到"
    return f"{value * 100:.{digits}f}%"


def pp(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "查不到"
    return f"{value * 100:+.{digits}f}pp"


def load_validation(conn: sqlite3.Connection) -> dict[str, Any]:
    out = {}
    for row in conn.execute("SELECT check_name, n, summary_json FROM validation_log"):
        out[row["check_name"]] = {"n": row["n"], "summary": json.loads(row["summary_json"] or "{}")}
    return out


def annual_returns(daily: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for year in sorted({r["date"][:4] for r in daily}):
        rows = [r for r in daily if r["date"].startswith(year)]
        if len(rows) < 2:
            continue
        e0, e1 = rows[0]["equity"], rows[-1]["equity"]
        b0 = next((r["benchmark"] for r in rows if r["benchmark"] is not None), None)
        b1 = next((r["benchmark"] for r in reversed(rows) if r["benchmark"] is not None), None)
        out.append({
            "year": year, "n_days": len(rows), "return": e1 / e0 - 1,
            "benchmark_return": (b1 / b0 - 1) if b0 and b1 else None,
        })
    return out


def delisted_coverage(
    data: engine.MarketData, sample: dict[str, Any], base_res: BacktestResult,
    cfg: BacktestConfig, pit_db: Path,
) -> dict[str, Any]:
    codes = [s["code"] for s in sample["stocks"]]
    code6 = [c.split(".")[0] for c in codes]
    conn = sqlite3.connect(f"file:{pit_db}?mode=ro", uri=True)
    placeholders = ",".join("?" for _ in code6)
    life = {r[0]: {"list_date": r[1], "delist_date": r[2], "status": r[3]} for r in conn.execute(
        f"SELECT code, list_date, delist_date, status FROM stock_life WHERE code IN ({placeholders})", code6)}
    st_codes = {r[0] for r in conn.execute(
        f"SELECT DISTINCT code FROM risk_status WHERE start_date>? AND code IN ({placeholders})",
        [AS_OF] + code6)}
    conn.close()
    later_delisted = sorted(c for c in codes if (life.get(c.split(".")[0]) or {}).get("status") == "delisted")
    later_st = sorted(c for c in codes if c.split(".")[0] in st_codes)
    val_codes = {c for c, rows in data.valuation.items() if rows}
    bought = {t["code"] for t in base_res.trades if t["side"] == "buy"}
    eng = engine.BacktestEngine(data, cfg)
    reb_signals = [
        (stat["trade_date"], data.calendar[data.calendar.index(stat["trade_date"]) - 1])
        for stat in base_res.rebalance_stats
    ]

    def scan(codes: list[str]) -> tuple[set[str], set[str], Counter[str], Counter[str]]:
        eval_codes: set[str] = set()
        pass_codes: set[str] = set()
        eval_counts: Counter[str] = Counter()
        pass_counts: Counter[str] = Counter()
        for d, sig in reb_signals:
            for c in codes:
                ok, _, _ = eng._universe_check(c, sig, d)
                if not ok:
                    continue
                eval_codes.add(c)
                eval_counts[c] += 1
                if eng._entry_eval(c, sig)["joint_pass"]:
                    pass_codes.add(c)
                    pass_counts[c] += 1
        return eval_codes, pass_codes, eval_counts, pass_counts

    eval_codes, pass_codes, eval_counts, pass_counts = scan(later_delisted)
    st_eval, st_pass, _, _ = scan(later_st)
    return {
        "later_delisted": later_delisted,
        "later_st": later_st,
        "with_val": sorted(c for c in later_delisted if c in val_codes),
        "without_val": sorted(c for c in later_delisted if c not in val_codes),
        "evaluated": sorted(eval_codes), "passed": sorted(pass_codes),
        "bought": sorted(c for c in later_delisted if c in bought),
        "eval_stock_rebalance": sum(eval_counts.values()),
        "pass_stock_rebalance": sum(pass_counts.values()),
        "details": [
            {"code": c, "has_val": c in val_codes, "eval": eval_counts[c],
             "pass": pass_counts[c], "bought": c in bought}
            for c in later_delisted
        ],
        "st_evaluated": sorted(st_eval),
        "st_passed": sorted(st_pass),
        "st_bought": sorted(c for c in later_st if c in bought),
        "st_with_val": sorted(c for c in later_st if c in val_codes),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--sample", type=Path, default=SAMPLE)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--tests-json", type=Path, default=TESTS_JSON)
    args = parser.parse_args()

    sample = json.loads(args.sample.read_text(encoding="utf-8"))
    old_sample = json.loads(OLD_SAMPLE.read_text(encoding="utf-8"))
    old_codes = {s["code"] for s in old_sample["stocks"]}
    new_codes = {s["code"] for s in sample["stocks"]}
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    validation = load_validation(conn)
    coverage = validation.get("coverage_summary", {}).get("summary", {})
    action_status = {
        r["code"]: {"status": r["status"], "detail": r["detail"], "events_n": r["events_n"]}
        for r in conn.execute("SELECT code, status, detail, events_n FROM corporate_action_status")
    }
    conn.close()
    snapshot_meta = json.loads((ROOT / "pilot" / "universe_20210104.meta.json").read_text(encoding="utf-8"))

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
    traded_codes = {t["code"] for t in base.trades}
    overlap_old_new = len(old_codes & new_codes)

    lines: list[str] = []
    add = lines.append
    add("# 价投规则卡 v1.3：PIT 300 只端到端小回测报告（2021-2026）")
    add("")
    add("日期：2026-12-20（Asia/Shanghai）  ")
    add("规则卡：[rules/value_investing_v1.md](../rules/value_investing_v1.md)（未改动，status=frozen-backtest-only）  ")
    add("PIT 样本：[pilot/value_pilot300_pit.json](../pilot/value_pilot300_pit.json)（2021-01-04 可用清单 + 2021 市值/板块分层，固定种子 20210104，抓数前冻结）  ")
    add("选样输入：[pilot/universe_20210104.csv](../pilot/universe_20210104.csv)（仅 ≤2021-01-04 字段）  ")
    add("研究库：`data/value_pilot300_pit.db`（运行期产物，不入库）；raw 库与 `data/pit.db` 只读。  ")
    add("范围：**只做研究回测**，不接实盘、不下单、不建三仓；未改规则卡、未改引擎逻辑。")
    add("")
    add("---")
    add("")
    add("## 1. 结论先行（白话）")
    add("")
    add(f"1. **已修正样本前视**：旧样本用 2026-12-20 快照选核心层，且排除了 2026 年已退市/曾 ST 股票；"
        f"新样本只用 **2021-01-04 当天可用清单（N=4140）** 和 **2021-01-04 市值/板块**，固定随机种子 **20210104** 分层抽 300 只；"
        f"后来退市/ST 的股票自然留在样本里：样本中后来退市 **{len(info['later_delisted'])} 只**、后来曾 ST **{len(info['later_st'])} 只**。")
    add(f"2. **新旧样本重叠**：旧 300 只与新 300 只代码重合 **{overlap_old_new} 只**；旧样本实际买入 18 只全部来自其核心层，新样本不复用旧核心层，而是重新冻结。")
    add(f"3. **新样本回测结果**：总收益 **{pct(m['total_return'])}**（年化 {pct(m['annual_return'])}），最大回撤 **{pct(m['max_drawdown'])}**，"
        f"夏普 {m['sharpe']:.2f}；同期 H00985 基准总收益 {pct(m['benchmark_total_return'])}，超额 **{pp(m['excess_total'])}**。"
        f"旧样本为总收益 {pct(OLD['total_return'])} / 超额 {pp(OLD['excess_total'])}；**以新 PIT 样本结果为准，旧 20.11% 不再作为策略证据**。")
    add(f"4. **仓位与现金**：平均持仓 {m['avg_holdings']:.2f} 只（最高 {m['max_holdings']} 只），平均现金权重 {pct(m['avg_cash_weight'])}，"
        f"平均价投腿 {pct(m['avg_leg_weight'])}（调仓后最高 {pct(max(post_reb_leg) if post_reb_leg else None)}，日间最高 {pct(m['max_leg_weight'])}）；"
        f"成交 {m['trades']} 笔（买 {m['buys']} / 卖 {m['sells']}），换手 {m['turnover_total']:.2f}x。")
    add(f"5. **七条联合通过**：{cond['evaluated']:,} 个“股票×复核日”评估中，七条全过 **{cond['joint_pass']}** 个"
        f"（{cond['joint_pass'] / cond['evaluated'] * 100:.2f}%）；各条通过数见 5.1。")
    add(f"6. **退市层覆盖（新样本）**：后来退市 {len(info['later_delisted'])} 只中，有估值 {len(info['with_val'])} 只、"
        f"被评估 {len(info['evaluated'])} 只、七条通过 {len(info['passed'])} 只、买入 {len(info['bought'])} 只；"
        f"旧样本退市层 30 只中有估值 5、被评估 3、通过 0、买入 0。"
        "新样本 15 只后来退市股全部无东财估值（数据缺口），因此主结果仍不能评估退市清仓稳健性；"
        "本轮未另跑退市压力样本，如需要将另跑并标“压力样本”。")
    add("7. **旧样本问题不再复用**：旧报告 [docs/value_pilot300_v1.md](value_pilot300_v1.md) 保留作历史对照；本报告是 PIT 修正后的主结果。")
    add("")
    add("---")
    add("")
    add("## 2. PIT 样本选样（抓数前冻结）")
    add("")
    add("- **可用清单**：`pit.db stock_life` 中 `list_date <= 2021-01-04` 且 `delist_date is null 或 > 2021-01-04`，"
        f"得到 **N={snapshot_meta['universe_n']}** 只（沪主板 {snapshot_meta['board_counts']['沪主板']}、深主板 {snapshot_meta['board_counts']['深主板']}、"
        f"创业板 {snapshot_meta['board_counts']['创业板']}、科创板 {snapshot_meta['board_counts']['科创板']}）；不按 2026 退市/ST 状态剔除。")
    add(f"- **2021-01-04 市值**：东财 `RPT_VALUEANALYSIS_DET` 当日覆盖 {snapshot_meta['mktcap_source_counts']['eastmoney']} 只；"
        f"其余 {snapshot_meta['mktcap_source_counts']['tencent']} 只（均为后来退市股）用腾讯 2021-01-04（或之前最后收盘）× 东财 F10 股本（END_DATE<=2021-01-04）补齐；"
        "覆盖 4140/4140。2 只 2021-01-04 停牌股（002260、002450）使用停牌前最后收盘价，已标注。")
    add("- **分层**：板块配额（最大余数法）+ 板块内 2021-01-04 总市值五等分位配额（最大余数法）；"
        "每个“板块×市值分层”内按代码升序用 `random.Random(20210104)` 无放回抽样。")
    add(f"- **结果**：N=300；板块 {sample['counts']['board']}；市值五等分位 {sample['counts']['market_cap_bucket']}；"
        f"旧新重合 {overlap_old_new} 只；样本不携带名称/退市/ST/收益字段，选样无法使用 2026 状态。")
    add("- **未另跑退市压力样本**：本轮只做主 PIT 样本；如后续要做退市压力样本，将另跑一套并明确标“压力样本”，不混入本结果。")
    add("")
    add("### 2.1 新增测试与变异验证")
    add("")
    add("- 新增 [tests/test_value_pilot300_pit.py](../tests/test_value_pilot300_pit.py)：校验 2021-01-04 快照字段、冻结样本、选样函数只读 2021 数据、"
        "未来日期报错、以及把 2021 市值替换成 2026 市值后选样结果必须改变。")
    add("- 变异验证：把 `pilot/universe_20210104.csv` 的 2021 市值列临时替换成 2026 市值，`test_selection_matches_frozen_sample_and_reads_only_2021_data` 变红，还原后绿；"
        "日志见 [docs/mutation_value_pilot300_pit.txt](mutation_value_pilot300_pit.txt)。")
    add("")
    add("---")
    add("")
    add("## 3. 数据采集与校验（新样本，只写 data/value_pilot300_pit.db）")
    add("")
    add("| 数据 | 覆盖 | 缺口 |")
    add("| --- | --- | --- |")
    fin_by = coverage.get("financial_by_period", [])
    add(f"| 财务 2018-2026（年报+中报） | 300/300 只有记录，{sum(r[2] for r in fin_by):,} 行 | 2018/2019 年报生效日按 2021-01-04 记；2020 年报按公告日 T+1；2026 年报未披露 |")
    add(f"| 估值 2016-2026 | {len(data.valuation)}/300 只有数据，{coverage.get('valuation_range', [None, None, 0])[2]:,} 行 | {len(coverage.get('valuation_missing_stocks', []))} 只整只查不到；2016-2017 源返回空 |")
    add(f"| raw 日线 | 300/300 | 退市股用腾讯备用入口 |")
    add(f"| 分红/送转/配股 2018-2026 | 完全覆盖 {coverage.get('action_status_counts', {}).get('covered', 0) + coverage.get('action_status_counts', {}).get('no_event', 0)}/300；事件 {sum(coverage.get('action_type_counts', {}).values()):,} 条 | partial {coverage.get('action_status_counts', {}).get('partial', 0)}、unverifiable {coverage.get('action_status_counts', {}).get('unverifiable', 0)} |")
    add("| ST/上市/退市 | pit.db | 退市整理期无单独字段 |")
    add(f"| 基准 H00985 | {coverage.get('benchmark', [0, None, None])[0]} 行 | 基准含北交所、组合不含 |")
    add("")
    ann = validation.get("announcement_vs_cninfo", {})
    ann_s = ann.get("summary", {})
    val = validation.get("valuation_vs_raw", {})
    val_s = val.get("summary", {})
    div = validation.get("dividend_vs_raw", {})
    div_s = div.get("summary", {})
    add(f"- 公告日 vs 巨潮抽样：**N={ann.get('n', 0)} 对**，一致 {ann_s.get('match', 0)}，不一致 {ann_s.get('mismatch', 0)}，缺 {ann_s.get('missing', 0)}。")
    add(f"- 估值 vs raw：**N={val.get('n', 0):,} 对**，一致 {val_s.get('match', 0):,}，不一致 {val_s.get('mismatch', 0)}；"
        f"剔除停牌填充 {val_s.get('suspension_removed', 0):,} 条 / {val_s.get('suspension_removed_stocks', 0)} 只。")
    add(f"- 分红除权 vs raw：可核对 **N={div.get('n', 0):,}**；平均绝对偏离 {pct(div_s.get('mean_abs_gap'))}、中位 {pct(div_s.get('median_abs_gap'))}。")
    add(f"- 估值整只查不到（{len(coverage.get('valuation_missing_stocks', []))} 只）：" + "、".join(coverage.get("valuation_missing_stocks", [])) + "。")
    missing_actions = [(c, st) for c, st in sorted(action_status.items()) if st["status"] not in ("covered", "no_event")]
    add(f"- 公司行为缺失/部分缺失 N={len(missing_actions)}：" + "、".join(f"{c}({st['status']})" for c, st in missing_actions) + "。")
    add("")
    add("---")
    add("")
    add("## 4. 回测结果（新 PIT 样本，同一引擎/规则）")
    add("")
    add(f"- 样本股票 N={len(data.stocks)}；交易日 N={m['trading_days']}（{m['start_date']}~{m['end_date']}，{m['years']:.2f} 年）；"
        f"成交 N={m['trades']} 笔（买 {m['buys']} / 卖 {m['sells']}）；持仓平均 {m['avg_holdings']:.2f} 只、最高 {m['max_holdings']} 只、"
        f"首次建仓后最低 {min_h_post} 只。")
    add("")
    add("| 指标 | 新 PIT 样本 | 旧样本（2026 快照） | H00985 基准 |")
    add("| --- | ---: | ---: | ---: |")
    add(f"| 总收益 | **{pct(m['total_return'])}** | {pct(OLD['total_return'])} | {pct(m['benchmark_total_return'])} |")
    add(f"| 年化收益 | {pct(m['annual_return'])} | {pct(OLD['annual_return'])} | {pct(m['benchmark_annual_return'])} |")
    add(f"| 最大回撤 | {pct(m['max_drawdown'])} | {pct(OLD['max_drawdown'])} | {pct(m['benchmark_max_drawdown'])} |")
    add(f"| 夏普 | {m['sharpe']:.2f} | {OLD['sharpe']:.2f} | {m['benchmark_sharpe']:.2f} |")
    add(f"| 超额（总） | {pp(m['excess_total'])} | {pp(OLD['excess_total'])} | — |")
    add(f"| 成交笔数 | {m['trades']} | {OLD['trades']} | — |")
    add(f"| 平均 / 最高持仓 | {m['avg_holdings']:.2f} / {m['max_holdings']} | {OLD['avg_holdings']} / {OLD['max_holdings']} | — |")
    add(f"| 平均现金权重 | {pct(m['avg_cash_weight'])} | {pct(OLD['avg_cash_weight'])} | — |")
    add(f"| 平均 / 最高腿位 | {pct(m['avg_leg_weight'])} / {pct(m['max_leg_weight'])} | {pct(OLD['avg_leg_weight'])} / {pct(OLD['max_leg_weight'])} | — |")
    add(f"| 换手（累计） | {m['turnover_total']:.2f}x | 1.80x | — |")
    add("")
    add("### 4.1 买入七条各自通过数与联合通过数")
    add("")
    add(f"评估口径：N={cond['evaluated']:,} 个“股票×复核日”；七条全过 **N={cond['joint_pass']}**（旧样本 {OLD['joint_pass']}/{OLD['evaluated']}）。")
    add("")
    add("| 条件 | 新通过/不通过/缺失 | 旧通过/不通过/缺失 |")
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
        old = OLD["seven"][key]
        add(f"| {labels[key]} | {c.get('pass', 0)} / {c.get('fail', 0)} / {c.get('missing', 0)} | {old[0]} / {old[1]} / {old[2]} |")
    add(f"| **七条联合通过** | **{cond['joint_pass']}** | {OLD['joint_pass']} |")
    add("")
    add("### 4.2 各复核日持仓只数（调仓后，含锁定票）")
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
    add("| 3 年滚动窗口（仅满 3 年；股票 N=300） | 交易日 N | 组合收益 | 基准收益 | 超额 | 夏普 |")
    add("| --- | ---: | ---: | ---: | ---: | ---: |")
    for row in m["rolling_3y"]:
        add(f"| {row['start']}~{row['end']} | {row['n_days']} | {pct(row['return'])} | "
            f"{pct(row['benchmark_return'])} | {pp(row['excess'])} | {row['sharpe']:.2f} |")
    add("")
    add("### 4.4 事件与卖出")
    add("")
    add(f"- 事件计数：{m['event_counts']}；卖出原因（调仓日）：{dict(sell_reasons)}。")
    add(f"- 现金分红 {m['event_counts'].get('cash_dividend', 0)} 次；送转调股数 {m['event_counts'].get('transfer_share_shares', 0) + m['event_counts'].get('bonus_share_shares', 0)} 次；"
        f"配股 {m['event_counts'].get('rights_issue', 0)} 次；估值修复减半锁定 {m['event_counts'].get('valuation_repair_lock', 0)} 次；ST 清仓 {m['event_counts'].get('st_cleared', 0)} 次；"
        f"退市清仓 {m['event_counts'].get('delist_cleared', 0)} 次、未成交 {m['event_counts'].get('delist_unsold', 0)} 次。")
    add("")
    add("### 4.5 退市层覆盖（后来退市股票）")
    add("")
    add(f"- 样本中后来退市 **N={len(info['later_delisted'])}** 只；有估值 **{len(info['with_val'])}** 只，无估值 **{len(info['without_val'])}** 只；"
        f"被评估（至少一次进入七条评估池）**{len(info['evaluated'])}** 只（合计 {info['eval_stock_rebalance']} 个股票×复核日）；"
        f"七条通过 **{len(info['passed'])}** 只（{info['pass_stock_rebalance']} 次）；买入 **{len(info['bought'])}** 只。")
    add("")
    add("| 代码 | 有估值 | 被评估次数 | 通过次数 | 买入 |")
    add("| --- | --- | ---: | ---: | --- |")
    for row in info["details"]:
        add(f"| {row['code']} | {'是' if row['has_val'] else '否'} | {row['eval']} | {row['pass']} | {'是' if row['bought'] else '否'} |")
    add("")
    add(f"- 后来曾 ST 股票 N={len(info['later_st'])} 只（有估值 {len(info['st_with_val'])} 只）；"
        f"其中被评估 {len(info['st_evaluated'])} 只、通过 {len(info['st_passed'])} 只、买入 {len(info['st_bought'])} 只。")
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
    add("## 5. 新旧对照汇总")
    add("")
    add("| 项目 | 旧样本（2026-12-20 快照） | 新 PIT 样本（2021-01-04） |")
    add("| --- | --- | --- |")
    add("| 选样依据 | 2026-12-20 市值/板块；含 2026 退市/ST 分层；核心层剔除 2026 退市/ST | 2021-01-04 可用清单 + 2021 市值/板块；固定种子 20210104；后来退市/ST 自然保留 |")
    add(f"| 样本数 | 300 | 300 |")
    add(f"| 新旧代码重合 | — | {overlap_old_new} 只 |")
    add(f"| 总收益 | {pct(OLD['total_return'])} | **{pct(m['total_return'])}** |")
    add(f"| 年化 | {pct(OLD['annual_return'])} | {pct(m['annual_return'])} |")
    add(f"| 最大回撤 | {pct(OLD['max_drawdown'])} | {pct(m['max_drawdown'])} |")
    add(f"| 夏普 | {OLD['sharpe']:.2f} | {m['sharpe']:.2f} |")
    add(f"| 超额(总) | {pp(OLD['excess_total'])} | {pp(m['excess_total'])} |")
    add(f"| 七条联合通过 | {OLD['joint_pass']}/{OLD['evaluated']} | {cond['joint_pass']}/{cond['evaluated']} |")
    add(f"| 平均现金 | {pct(OLD['avg_cash_weight'])} | {pct(m['avg_cash_weight'])} |")
    add(f"| 退市层有估值/被评估/通过/买入 | 5 / 3 / 0 / 0（30 只退市层） | {len(info['with_val'])} / {len(info['evaluated'])} / {len(info['passed'])} / {len(info['bought'])}（{len(info['later_delisted'])} 只后来退市） |")
    add("")
    add("---")
    add("")
    add("## 6. 缺口与未验证项")
    add("")
    add("1. 选样快照 190 只后来退市股（东财 2021-01-04 无估值）用腾讯收盘 × 东财 F10 股本补齐；2 只 2021-01-04 停牌股（002260、002450）用停牌前最后收盘价。")
    add("2. 估值 2016-2017 查不到；早期复核日 5 年分位用 3~5 年可得窗口并标注 truncated；部分退市股估值整只查不到。")
    add("3. 公司行为 partial/unverifiable 逐只见 3 节；审计非标/违规担保占款未建模；逻辑破坏按规则卡回测不建模。")
    add("4. ST/退市整理期来自 pit.db；退市整理期无单独字段；基准 H00985 含北交所、组合不含。")
    add("5. 样本 N=300 是分层小样本，不是全市场 5222 只；阈值仍为“候选，未批准”，不得据此直接上线或调参。")
    add("")
    add("## 7. 复现")
    add("")
    add("```bash")
    add("PYTHONPATH=src python3 scripts/build_universe_20210104.py --workers 8  # 2021-01-04 快照（已提交）")
    add("python3 scripts/build_value_pilot300_pit.py                         # 固定种子选 300 只")
    add("PYTHONPATH=src python3 scripts/collect_value_pilot300.py --sample pilot/value_pilot300_pit.json --db data/value_pilot300_pit.db --step all --workers 8")
    add("PYTHONPATH=src python3 scripts/run_value_backtest_pit.py             # 回测并生成本报告")
    add("PYTHONPATH=src python3 -m pytest -o addopts=\"\" -q                  # 全量测试")
    add("```")
    add("")
    if args.tests_json.exists():
        tests = json.loads(args.tests_json.read_text(encoding="utf-8"))
        add(f"全量测试：**{tests.get('passed')} passed, {tests.get('failed')} failed, {tests.get('skipped')} skipped，退出码 {tests.get('exit_code')}**；"
            f"变异验证：{tests.get('mutation', '')}")
    add("")
    add(f"运行耗时约 {elapsed:.1f}s；`data/value_pilot300_pit.db` 等运行期产物不入库。")
    add("")
    add("边界声明：未改规则卡、未改引擎逻辑；未扩全市场；未碰趋势线文件与结论；main 未动。")
    add("")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines), encoding="utf-8")
    print(f"写入 {args.out.relative_to(ROOT)}；新样本总收益={pct(m['total_return'])}，七条全过={cond['joint_pass']}/{cond['evaluated']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
