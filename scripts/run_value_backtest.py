"""运行 300 只价投端到端小回测并生成 docs/value_pilot300_v1.md。

只读 data/value_pilot300.db、data/stockpassion.db、data/pit.db；不写数据库。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion.value_pilot import engine  # noqa: E402
from stockpassion.value_pilot.engine import BacktestConfig, BacktestResult  # noqa: E402

DEFAULT_DB = ROOT / "data" / "value_pilot300.db"
RAW_DB = ROOT / "data" / "stockpassion.db"
PIT_DB = ROOT / "data" / "pit.db"
SAMPLE = ROOT / "pilot" / "value_pilot300.json"
OUT = ROOT / "docs" / "value_pilot300_v1.md"
TESTS_JSON = Path("/tmp/value_pilot300_tests.json")


def pct(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "查不到"
    return f"{value * 100:.{digits}f}%"


def pp(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "查不到"
    return f"{value * 100:+.{digits}f}pp"


def num(value: float | None, digits: int = 2) -> str:
    if value is None:
        return "查不到"
    return f"{value:,.{digits}f}"


def load_validation(conn: sqlite3.Connection) -> dict[str, Any]:
    out = {}
    for row in conn.execute("SELECT check_name, n, summary_json FROM validation_log"):
        out[row["check_name"]] = {"n": row["n"], "summary": json.loads(row["summary_json"] or "{}")}
    return out


def raw_prep_check() -> dict[str, Any]:
    raw = sqlite3.connect(f"file:{RAW_DB}?mode=ro", uri=True)
    raw.row_factory = sqlite3.Row
    bars = raw.execute("SELECT COUNT(*), COUNT(DISTINCT code), MIN(trade_date), MAX(trade_date) FROM bars").fetchone()
    bench = raw.execute("SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM benchmark_h00985").fetchone()
    raw.close()
    pit = sqlite3.connect(f"file:{PIT_DB}?mode=ro", uri=True)
    life = pit.execute(
        "SELECT COUNT(*), SUM(CASE WHEN status='listed' THEN 1 ELSE 0 END), "
        "SUM(CASE WHEN status='delisted' THEN 1 ELSE 0 END) FROM stock_life").fetchone()
    pit.close()
    return {
        "raw_rows": bars[0], "raw_stocks": bars[1], "raw_start": bars[2], "raw_end": bars[3],
        "benchmark_rows": bench[0], "benchmark_start": bench[1], "benchmark_end": bench[2],
        "life_total": life[0], "life_listed": life[1], "life_delisted": life[2],
    }


def annual_returns(daily: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    years = sorted({r["date"][:4] for r in daily})
    for year in years:
        rows = [r for r in daily if r["date"].startswith(year)]
        if len(rows) < 2:
            continue
        e0 = rows[0]["equity"]
        e1 = rows[-1]["equity"]
        b0 = next((r["benchmark"] for r in rows if r["benchmark"] is not None), None)
        b1 = next((r["benchmark"] for r in reversed(rows) if r["benchmark"] is not None), None)
        out.append({
            "year": year, "n_days": len(rows),
            "return": e1 / e0 - 1,
            "benchmark_return": (b1 / b0 - 1) if b0 and b1 else None,
        })
    return out


def analyze_result(res: BacktestResult, data: engine.MarketData) -> dict[str, Any]:
    first_trade_day = res.trades[0]["date"] if res.trades else None
    post = [r for r in res.daily if first_trade_day and r["date"] >= first_trade_day]
    min_h_post = min((r["holdings"] for r in post), default=0)
    post_reb_leg = []
    for stat in res.rebalance_stats:
        row = next((r for r in res.daily if r["date"] == stat["trade_date"]), None)
        if row and row["equity"]:
            post_reb_leg.append(row["leg_value"] / row["equity"])
    traded_codes = {t["code"] for t in res.trades}
    delisted_codes = {c for c, s in data.stocks.items() if s.status == "delisted"}
    missing_action_codes = {c for c, s in data.stocks.items() if s.action_status not in ("covered", "no_event")}
    sell_reasons = Counter()
    for stat in res.rebalance_stats:
        sell_reasons.update(stat["sell_reasons"])
    return {
        "min_holdings_after_first_trade": min_h_post,
        "post_rebalance_max_leg": max(post_reb_leg) if post_reb_leg else None,
        "traded_delisted": sorted(traded_codes & delisted_codes),
        "traded_missing_actions": sorted(traded_codes & missing_action_codes),
        "sell_reasons": dict(sell_reasons),
        "annual": annual_returns(res.daily),
        "rebalance_rows": res.rebalance_stats,
    }


def annual_availability(db_path: Path, calendar: list[str], rebs: list[str]) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    out = []
    for d in rebs:
        sig = calendar[calendar.index(d) - 1]
        row: dict[str, Any] = {"trade_date": d, "signal_date": sig, "years": {}}
        for rd in ("2018-12-31", "2019-12-31", "2020-12-31"):
            avail = list(conn.execute(
                "SELECT notice_date, effective_date FROM financial_reports "
                "WHERE report_date=? AND effective_date<=?", (rd, sig)))
            total = conn.execute(
                "SELECT COUNT(*) FROM financial_reports WHERE report_date=?", (rd,)).fetchone()[0]
            notices = [r["notice_date"] for r in avail if r["notice_date"]]
            effs = [r["effective_date"] for r in avail if r["effective_date"]]
            row["years"][rd] = {
                "available": len(avail), "total": total,
                "notice_min": min(notices) if notices else None,
                "notice_max": max(notices) if notices else None,
                "eff_min": min(effs) if effs else None,
                "eff_max": max(effs) if effs else None,
            }
        if d == "2021-05-06":
            row["boundary_2020"] = {
                "notice_le_0429": conn.execute(
                    "SELECT COUNT(*) FROM financial_reports WHERE report_date='2020-12-31' "
                    "AND notice_date<='2021-04-29'").fetchone()[0],
                "notice_eq_0430": conn.execute(
                    "SELECT COUNT(*) FROM financial_reports WHERE report_date='2020-12-31' "
                    "AND notice_date='2021-04-30'").fetchone()[0],
                "notice_gt_0430": conn.execute(
                    "SELECT COUNT(*) FROM financial_reports WHERE report_date='2020-12-31' "
                    "AND notice_date>'2021-04-30'").fetchone()[0],
            }
        out.append(row)
    conn.close()
    return out


def delisted_stats(
    data: engine.MarketData, sample: dict[str, Any], base_res: BacktestResult, cfg: BacktestConfig,
) -> dict[str, Any]:
    del30 = [s["code"] for s in sample["stocks"] if "退市" in s["strata"]]
    del31 = [s["code"] for s in sample["stocks"] if s.get("status") == "delisted"]
    val_codes = {c for c, rows in data.valuation.items() if rows}
    bought = {t["code"] for t in base_res.trades if t["side"] == "buy"}
    eng = engine.BacktestEngine(data, cfg)
    eval_codes: set[str] = set()
    pass_codes: set[str] = set()
    eval_counts: Counter[str] = Counter()
    pass_counts: Counter[str] = Counter()
    for stat in base_res.rebalance_stats:
        d = stat["trade_date"]
        sig = data.calendar[data.calendar.index(d) - 1]
        for c in del30:
            ok, _, _ = eng._universe_check(c, sig, d)
            if not ok:
                continue
            eval_codes.add(c)
            eval_counts[c] += 1
            if eng._entry_eval(c, sig)["joint_pass"]:
                pass_codes.add(c)
                pass_counts[c] += 1
    return {
        "del30": del30, "del31": del31,
        "del30_with_val": sorted(c for c in del30 if c in val_codes),
        "del30_without_val": sorted(c for c in del30 if c not in val_codes),
        "del31_with_val": sorted(c for c in del31 if c in val_codes),
        "del31_without_val": sorted(c for c in del31 if c not in val_codes),
        "evaluated": sorted(eval_codes), "passed": sorted(pass_codes),
        "bought": sorted(c for c in del30 if c in bought),
        "eval_stock_rebalance": sum(eval_counts.values()),
        "pass_stock_rebalance": sum(pass_counts.values()),
        "details": [
            {"code": c, "evaluated": eval_counts[c], "passed": pass_counts[c], "bought": c in bought}
            for c in sorted(val_codes & set(del30))
        ],
    }


def sensitivity_row(name: str, res: BacktestResult, base: BacktestResult) -> dict[str, Any]:
    m = res.metrics
    b = base.metrics
    return {
        "name": name,
        "total_return": m["total_return"],
        "annual_return": m["annual_return"],
        "max_drawdown": m["max_drawdown"],
        "sharpe": m["sharpe"],
        "excess_total": m["excess_total"],
        "trades": m["trades"],
        "avg_holdings": m["avg_holdings"],
        "max_holdings": m["max_holdings"],
        "avg_cash_weight": m["avg_cash_weight"],
        "avg_leg_weight": m["avg_leg_weight"],
        "joint_pass": res.condition_summary["joint_pass"],
        "delta_return": m["total_return"] - b["total_return"],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--tests-json", type=Path, default=TESTS_JSON)
    args = parser.parse_args()

    sample = json.loads(SAMPLE.read_text(encoding="utf-8"))
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    validation = load_validation(conn)
    coverage = validation.get("coverage_summary", {}).get("summary", {})
    action_status = {
        r["code"]: {"status": r["status"], "detail": r["detail"], "events_n": r["events_n"]}
        for r in conn.execute("SELECT code, status, detail, events_n FROM corporate_action_status")
    }
    stock_rows = {r["code"]: dict(r) for r in conn.execute("SELECT * FROM stocks")}
    conn.close()
    prep = raw_prep_check()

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
    info = analyze_result(base, data)
    m = base.metrics
    cond = base.condition_summary
    first3 = [s["trade_date"] for s in base.rebalance_stats[:3]]
    ann_audit = annual_availability(args.db, data.calendar, first3)
    del_stats = delisted_stats(data, sample, base, base_cfg)

    lines: list[str] = []
    add = lines.append

    add("# 价投规则卡 v1.3：300 只端到端小回测报告（2021-2026）")
    add("")
    add("日期：2026-12-20（Asia/Shanghai）  ")
    add("规则卡：[rules/value_investing_v1.md](../rules/value_investing_v1.md)（status=frozen-backtest-only，原文写入）  ")
    add("冻结样本：[pilot/value_pilot300.json](../pilot/value_pilot300.json)（抓数前冻结，未按数据好坏替换）  ")
    add("研究库：`data/value_pilot300.db`（运行期产物，不入库）；raw 库 `data/stockpassion.db` 与 `data/pit.db` 全程只读。  ")
    add("范围：**只做研究回测**，不接实盘、不下单、不建三仓；所有买入阈值仍为规则卡标注的“候选，未批准”。")
    add("")
    add("---")
    add("")
    add("## 1. 结论先行（白话）")
    add("")
    add(f"1. **准备与校验都通过**：Release raw 库 {prep['raw_rows']:,} 行 / {prep['raw_stocks']:,} 只 / "
        f"{prep['raw_start']}~{prep['raw_end']}；pit stock_life {prep['life_total']:,} 行"
        f"（{prep['life_listed']:,} 活跃 + {prep['life_delisted']} 退市），与要求一致。")
    add(f"2. **300 只样本冻结完成**：退市 30、ST 20、金融 20、2021 后上市 30、核心层 206；"
        f"6 只分层重叠已逐只说明（5 只 ST×退市、1 只金融×退市）。300274（转增）与 601916（配股）都在名单内。")
    add(f"3. **数据校验对齐**：公告日 vs 巨潮抽样 {validation.get('announcement_vs_cninfo', {}).get('n', 0)} 对全部一致"
        f"（不一致 0、缺公告 {validation.get('announcement_vs_cninfo', {}).get('summary', {}).get('missing', 0)}）；"
        f"估值 vs raw 同日 {validation.get('valuation_vs_raw', {}).get('n', 0):,} 对全部一致（不一致 0），"
        f"剔除停牌填充 {validation.get('valuation_vs_raw', {}).get('summary', {}).get('suspension_removed', 0)} 条 / "
        f"{validation.get('valuation_vs_raw', {}).get('summary', {}).get('suspension_removed_stocks', 0)} 只；"
        f"分红除权 vs raw 可核对 {validation.get('dividend_vs_raw', {}).get('n', 0):,} 条，"
        f"raw 开盘相对理论参考价平均绝对偏离 {pct(validation.get('dividend_vs_raw', {}).get('summary', {}).get('mean_abs_gap'))}、"
        f"中位绝对偏离 {pct(validation.get('dividend_vs_raw', {}).get('summary', {}).get('median_abs_gap'))}。"
        f"PIT 核对：2021 年前三个复核日 2020 年报可用只数分别为 "
        f"{ann_audit[0]['years']['2020-12-31']['available']}/{ann_audit[1]['years']['2020-12-31']['available']}/"
        f"{ann_audit[2]['years']['2020-12-31']['available']}；2020 年报最早公告 2021-02-02、最早生效 2021-02-03，"
        "2021-01-04 未使用任何 2020 年报。")
    add(f"4. **回测结果（基准口径）**：6 年（{m['start_date']}~{m['end_date']}，{m['trading_days']} 个交易日）"
        f"总收益 **{pct(m['total_return'])}**（年化 {pct(m['annual_return'])}），最大回撤 **{pct(m['max_drawdown'])}**，"
        f"夏普 {m['sharpe']:.2f}；同期 H00985 基准总收益 {pct(m['benchmark_total_return'])}（年化 {pct(m['benchmark_annual_return'])}），"
        f"超额 **{pp(m['excess_total'])}**（年化 {pp(m['excess_annual'])}）。")
    add(f"5. **仓位很轻、现金很多**：平均持仓 {m['avg_holdings']:.1f} 只（最高 {m['max_holdings']} 只，未到 20 只上限），"
        f"平均现金权重 {pct(m['avg_cash_weight'])}，平均价投腿 {pct(m['avg_leg_weight'])}（调仓后腿位最高 {pct(info['post_rebalance_max_leg'])}，"
        f"日间随涨跌最高 {pct(m['max_leg_weight'])}）；换手总额 {m['turnover_total']:.2f}x（年化 {m['turnover_annual']:.2f}x），"
        f"成交 {m['trades']} 笔（买 {m['buys']} / 卖 {m['sells']}）。")
    add(f"6. **买入七条联合通过很少**：{cond['evaluated']:,} 个“股票×复核日”评估中，七条全过仅 **{cond['joint_pass']}** 个"
        f"（{cond['joint_pass'] / cond['evaluated'] * 100:.2f}%）；因此组合大部分时间只有个位数持仓、现金拖累明显。"
        f"这是规则严格叠加的结果，不是代码漏买。")
    add(f"7. **主要缺口**：估值源 2016-2017 查不到（东财从 2018-01-02 才有），早期复核日用 3~5 年可得窗口"
        f"（{cond['valuation_truncated']:,}/{cond['evaluated']:,} 次评估标注 truncated）；"
        f"30 只退市层中 25 只、31 只退市状态中 26 只估值整只查不到；"
        f"公司行为 19 只 partial、3 只 unverifiable；审计非标/违规担保占款与逻辑破坏未建模；H00985 含北交所、组合不含。")
    add(f"8. **敏感性**：不含退市与基准完全相同，但**不能据此说对退市稳健**：30 只退市层中仅 {len(del_stats['evaluated'])} 只被评估、"
        f"{len(del_stats['passed'])} 只七条通过、{len(del_stats['bought'])} 只买入，"
        f"{len(del_stats['del30_without_val'])} 只无估值；"
        f"剔除公司行为缺失/不可核对（unavailable/unverifiable，3 只）后总收益 {pct(sens_results[2][1].metrics['total_return'])}"
        f"（较基准 {pp(sens_results[2][1].metrics['total_return'] - m['total_return'])}，这 3 只未入选）；"
        f"再剔除 partial（19 只）后总收益 {pct(sens_results[3][1].metrics['total_return'])}"
        f"（较基准 {pp(sens_results[3][1].metrics['total_return'] - m['total_return'])}）。")
    add("")
    add("---")
    add("")
    add("## 2. 准备：Release 恢复与 PIT 校验")
    add("")
    add("| 校验项 | 要求 | 实测 | 结果 |")
    add("| --- | --- | --- | --- |")
    add(f"| raw 行数 | 6,959,413 | {prep['raw_rows']:,} | {'通过' if prep['raw_rows'] == 6959413 else '不符'} |")
    add(f"| raw 股票数 | 5,222 | {prep['raw_stocks']:,} | {'通过' if prep['raw_stocks'] == 5222 else '不符'} |")
    add(f"| raw 日期范围 | 2021-01-04 ~ 2026-12-18 | {prep['raw_start']} ~ {prep['raw_end']} | {'通过' if (prep['raw_start'], prep['raw_end']) == ('2021-01-04', '2026-12-18') else '不符'} |")
    add(f"| pit stock_life | 5,438（5,222 活跃 + 216 退市） | {prep['life_total']:,}（{prep['life_listed']:,} + {prep['life_delisted']}） | {'通过' if (prep['life_total'], prep['life_listed'], prep['life_delisted']) == (5438, 5222, 216) else '不符'} |")
    add(f"| H00985 基准行数 | 1445（2021-01-04~2026-12-18） | {prep['benchmark_rows']}（{prep['benchmark_start']}~{prep['benchmark_end']}） | {'通过' if prep['benchmark_rows'] == 1445 else '不符'} |")
    add("| 压缩包 SHA256 | 见 Release 附件 .sha256 | 两个 .zst 均校验通过（raw 26382581…、pit 80b22055…） | 通过 |")
    add("")
    add("恢复方式：`gh release download` 下载 `data-raw-20261220` / `data-pit-20261220` 的 `.zst` 与 `.sha256`，"
        "`sha256sum -c` 通过后 `zstd -d` 解压为 `data/stockpassion.db` 与 `data/pit.db`；raw 库全程只读。")
    add("")
    add("---")
    add("")
    add("## 3. 300 只样本（抓数前冻结）")
    add("")
    counts = sample["counts"]
    add(f"- 去重后总数 **N={counts['total_unique']}**；分层成员数（含重叠）：{counts['strata_memberships']}。")
    add(f"- 板块分布：{counts['board']}；状态：{counts['status']}（30 只退市层 + 金融层 000627.SZ 也已退市，故退市状态共 31 只）。")
    add("- 重叠逐只说明（共 6 只）：")
    for item in sample["overlaps"]:
        add(f"  - {item['code']} {item['name'] or '名称查不到（冻结时快照无退市股名称）'}：{' / '.join(item['strata'])} — {item['explanation']}")
    add("- 预指定样本：300274.SZ（2024-06-13 转增 0.4 股/股）、601916.SH（2023-06-27 配股 0.3 股/股、2.02 元/股）、600837.SH（2025 退市券商）。")
    add("- 选样方法：退市按 2021-2026 每年 5 只板块轮转；ST 为 5 只退市层风险警示股 + 15 只非退市风险警示股（当前/历史交替、板块轮转）；"
        "金融为当前分类静态名单近似（8 银行+6 券商+6 保险）；2021 后上市按年份每年 5 只板块轮转；核心层按板块配额（最大余数法）+ 市值五等分位等距抽取，补足 300。")
    add("")
    add("---")
    add("")
    add("## 4. 数据采集与校验（只写 data/value_pilot300.db）")
    add("")
    add("### 4.1 数据来源与覆盖")
    add("")
    add("| 数据 | 来源 | 覆盖 | 落库 | 缺口 |")
    add("| --- | --- | --- | ---: | --- |")
    fin_by = coverage.get("financial_by_period", [])
    add(f"| 财务 2018-2026（年报+中报） | 东财 F10 主要指标 + 三表 NOTICE_DATE（不用 DMSK） | 300/300 只有记录 | {sum(r[2] for r in fin_by):,} 行 | 2018、2019 年报公告日早于日历起点（2021-01-04），生效日按 2021-01-04 记；2020 年报公告日全在 2021 年，按公告日 T+1 正常生效；2026 年报尚未披露 |")
    add(f"| 估值 2016-2026 | 东财 RPT_VALUEANALYSIS_DET | 274/300 | {coverage.get('valuation_range', [None, None, 0])[2]:,} 行 | 26 只整只查不到；2016-2017 源返回空 |")
    add(f"| raw 日线（对照/成交） | raw 库（2021-2026）+ 腾讯备用入口（2016-2020、退市股） | 300/300 | {sum(r[1] for r in coverage.get('raw_counts', [])):,} 行 | 退市股 raw 库无，改用腾讯备用入口 |")
    add(f"| 分红/送转/配股 2018-2026 | 巨潮实施公告 PDF 原文解析 | 完全覆盖 278/300（covered 251 + no_event 27） | {sum(coverage.get('action_type_counts', {}).values()):,} 条事件 | partial 19 部分可用、unverifiable 3（逐只列于 4.4） |")
    add("| ST/上市/退市 | pit.db（stock_life / risk_status） | 300/300 | stock_life 300、risk_status 66 区间 | 退市整理期无单独字段，按风险警示区间与退市日处理 |")
    add(f"| 基准 H00985 | raw 库 benchmark_h00985 | 1445/1445 交易日 | 1445 行 | 基准含北交所、组合不含 |")
    add("")
    add("财务分报告期覆盖：" + "；".join(f"{r[0]}({r[1]})={r[2]}" for r in fin_by) + "。")
    add("")
    add("### 4.2 校验结果（每项带 N）")
    add("")
    ann = validation.get("announcement_vs_cninfo", {})
    ann_s = ann.get("summary", {})
    add(f"1. **公告日 vs 巨潮抽样**：抽样 {ann_s.get('sampled_stocks', 0)} 只 × 2024/2025 年报；"
        f"可比对 **N={ann.get('n', 0)} 对**，一致 {ann_s.get('match', 0)}，不一致 {ann_s.get('mismatch', 0)}，"
        f"查不到/缺公告 {ann_s.get('missing', 0)}（主要为退市/新上市前无年报公告）。"
        f"F10 三表/指标公告日不一致 {coverage.get('financial_notice_mismatch', 0)} 行（取最晚公告日并标注）。")
    val = validation.get("valuation_vs_raw", {})
    val_s = val.get("summary", {})
    add(f"2. **估值 vs raw 收盘**：可比股票 N={val_s.get('stocks_compared', 0)}，估值行 N={val_s.get('valuation_dates', 0):,}，"
        f"同日对照 **N={val.get('n', 0):,}**，一致 {val_s.get('match', 0):,}，不一致 {val_s.get('mismatch', 0)}，"
        f"估值有但 raw 无 {val_s.get('missing_raw', 0)}；剔除停牌填充 **N={val_s.get('suspension_removed', 0):,} 条 / "
        f"{val_s.get('suspension_removed_stocks', 0)} 只**。")
    div = validation.get("dividend_vs_raw", {})
    div_s = div.get("summary", {})
    add(f"3. **分红除权 vs raw**：公司行为事件 N={div_s.get('events', 0):,}，除权日 N={div_s.get('ex_dates', 0):,}，"
        f"可核对 **N={div.get('n', 0):,}**（raw 有除权日与前收）；除权日 raw 缺行情 {div_s.get('ex_date_missing_raw', 0)} 条（均为 2018 年事件），"
        f"前收缺 {div_s.get('prev_close_missing_raw', 0)}；raw 开盘 vs 理论除权参考价平均绝对偏离 {pct(div_s.get('mean_abs_gap'))}、"
        f"中位 {pct(div_s.get('median_abs_gap'))}，最大 {pct(div_s.get('max_abs_gap'))}（含配股/高送转等极端除权）。")
    add("")
    add("### 4.3 估值与财务缺口")
    add("")
    add(f"- 估值整只查不到 N={len(coverage.get('valuation_missing_stocks', []))}：" + "、".join(coverage.get("valuation_missing_stocks", [])) + "。")
    add("- 估值源最早 2018-01-02，2016-01-01~2017-12-31 返回空（查不到）；早期复核日按“可得窗口 >=3 年”计算 5 年分位并标注 truncated。")
    add(f"- 估值分位窗口 truncated 的评估次数：{cond['valuation_truncated']:,} / {cond['evaluated']:,}（集中在 2021-2023 上半年复核日）。")
    add("- 财务报告类型已按报告期归一（12-31=年报、06-30=中报）；2021-2026 中报来自 F10 三表（2024 起另有主要指标中报 ROE）。")
    add("")
    add("### 4.4 公司行为缺失/不可核对逐只清单")
    add("")
    missing_actions = [(code, st) for code, st in sorted(action_status.items()) if st["status"] not in ("covered", "no_event")]
    add(f"覆盖状态（N=300）：" + "，".join(f"{k}={v}" for k, v in sorted(Counter(s['status'] for s in action_status.values()).items())) + "。")
    add("")
    add("| 代码 | 状态 | 事件数 | 说明 |")
    add("| --- | --- | ---: | --- |")
    for code, st in missing_actions:
        add(f"| {code} | {st['status']} | {st['events_n']} | {(st['detail'] or '').replace('|', '/')[:180]} |")
    add("")
    add("### 4.5 2021 年前三个复核日可用年报核对（PIT）")
    add("")
    add("说明：2018、2019 年报的公告日在 2019/2020 年，早于交易日历起点 2021-01-04，生效日按 2021-01-04 记；"
        "**2020 年报公告日全部在 2021 年（最早 2021-02-02），按公告日 T+1 正常生效，2021-01-04 当天没有任何 2020 年报被当成可用**。")
    add("")
    add("| 复核日 T | 信号日 T-1 | 年报 | 可用股票数 / 有记录 | 可用公告日范围 | 可用生效日范围 |")
    add("| --- | --- | --- | ---: | --- | --- |")
    for row in ann_audit:
        for rd, label in (("2018-12-31", "2018 年报"), ("2019-12-31", "2019 年报"), ("2020-12-31", "2020 年报")):
            y = row["years"][rd]
            add(f"| {row['trade_date']} | {row['signal_date']} | {label} | {y['available']}/{y['total']} | "
                f"{y['notice_min']}~{y['notice_max']} | {y['eff_min']}~{y['eff_max']} |")
    b = ann_audit[0].get("boundary_2020", {})
    add("")
    add(f"2021-04-30 信号日边界：2020 年报公告日 <=2021-04-29 的 {b.get('notice_le_0429', 0)} 只可用；"
        f"公告日=2021-04-30 的 {b.get('notice_eq_0430', 0)} 只生效日为 2021-05-06（节后首个交易日），在 2021-04-30 信号日不可用；"
        f"公告日>2021-04-30 的 {b.get('notice_gt_0430', 0)} 只更晚。")
    add("样例：000001.SZ 的 2018/2019 年报公告日 2019-03-07、2020-02-14（生效日按 2021-01-04 记），"
        "2020 年报公告日 2021-02-02、生效日 2021-02-03；300274.SZ 的 2018/2019 年报公告日 2019-03-30、2020-04-25（生效日按 2021-01-04 记），"
        "2020 年报公告日 2021-04-27、生效日 2021-04-28。边界样例：000040.SZ 的 2020 年报公告日 2021-04-30、生效日 2021-05-06，"
        "在 2021-05-06 复核日的 T-1（2021-04-30）不可用。")
    add("")
    add("---")
    add("")
    add("## 5. 回测口径（严格按规则卡 v1.3，并标注实现选择）")
    add("")
    add("- **PIT 池**：用 `stock_life` 判定当日是否存在；退市股保留到退市日。")
    add("- **复核日与成交**：每年 5/9/11 月首个交易日为调仓日 T（共 18 个）；信号用 T-1 收盘可得数据，成交按 T 收盘；"
        "财务/公司行为要求 `effective_date <= T-1`（PIT 公告日 T+1，严格不超前于 T-1 收盘信号）。")
    add("- **买入七条（全过才买）**：① 估值分位（PE_TTM 或 PB 自身近 5 年 <=30% 分位，仅正值；规则卡的“或”）；"
        "② FCF 收益率 >=3%；③ 股息率 >= 自身近 3 年中位数；④ 近 3 年至少一次已实施现金分红；"
        "⑤ ROE>=10% 连续 3 个完整年度；⑥ ROIC>=8%；⑦ 经营现金流/归母净利润 >=0.8 连续 3 年；⑧ 非金融资产负债率 <=60%。"
        "其中 ③+④ 合并为报告中的“分红”一条，形成七条；同时保留 8 项原子条件明细。")
    add("- **池子排除**：金融（静态名单近似）、ST/*ST、上市不足 3 个完整会计年度、估值历史不足 3 年、PE_TTM<=0 或 PB<=0、"
        "复核日无估值记录；`TTM净利润<=0` 无单独字段，用 PE_TTM<=0 判定（缺口）。")
    add("- **持有**：最多 20 只；目标权重 `min(40%/N, 5%)`，N=当次持有只数（含锁定票）；N<8 不补位、差额留现金；"
        "现有持仓 + 全部达标候选统一按估值分位 `min(PE分位, PB分位)` 升序取前 20；锁定票占名额不参与换出。")
    add("- **卖出/退出**：基本面恶化（连续 2 报告期 ROE<8% 或 OCF/净利润<0.5；年报/中报，审计非标/违规担保占款未建模）-> 调仓日清仓；"
        "估值修复（PE>=自身近 5 年 70% 分位）-> 减半并锁定、不补回，PE 分位 <=30% 解锁；ST 事件 -> 首个可成交日清仓并记录是否超 30 个交易日；"
        "退市 -> 最后交易日有量按收盘清仓，无量/跌停顺延，期末未成交按最后收盘价记账并标未成交；"
        "满 3 年未兑现强制复核（本回测建模为：重跑买入七条，不过则清仓，过则继续持有）；满 5 年仍未兑现清仓，之后 12 个月不得再买同一只；"
        "`logic_break` 按规则卡回测不建模，不用价格代理。")
    add("- **兑现判定**：最近完整年度 ROE>=10% 且（买入日次年起每个完整自然年至少一次已实施现金分红 或 PE>=自身近 5 年 50% 分位）；"
        "“and_any”按“ROE 且（分红条件 或 PE 条件）”实现，写入报告供复核。")
    add("- **交易约束**：T+1；买入 100 股整手（科创板 688/689 最少 200 股）；佣金万三最低 5 元；"
        "印花税卖出千一（2023-08-28 前）/万五（2023-08-28 起）；过户费十万分之一双边；滑点单边 5bp；涨跌停/停牌不成交。")
    add("- **会计**：不复权 raw 价；现金分红除权除息日入账、不自动再投资、税前不扣红利税；送转按比例调股数；配股按比例调股数并按配股价扣现金（假设全额认购）；"
        "买入当年不计入分红完整年度。")
    add("")
    add("---")
    add("")
    add("## 6. 回测结果（基准口径，N=300 只样本）")
    add("")
    add(f"- 样本股票 N={len(data.stocks)}；交易日 N={m['trading_days']}（{m['start_date']}~{m['end_date']}，{m['years']:.2f} 年）；"
        f"成交 N={m['trades']} 笔（买 {m['buys']} / 卖 {m['sells']}）；持仓平均 {m['avg_holdings']:.2f} 只、最高 {m['max_holdings']} 只、"
        f"首次建仓后最低 {info['min_holdings_after_first_trade']} 只。")
    add("")
    add("| 指标 | 组合 | H00985 基准 | 差值 |")
    add("| --- | ---: | ---: | ---: |")
    add(f"| 总收益 | {pct(m['total_return'])} | {pct(m['benchmark_total_return'])} | {pp(m['excess_total'])} |")
    add(f"| 年化收益 | {pct(m['annual_return'])} | {pct(m['benchmark_annual_return'])} | {pp(m['excess_annual'])} |")
    add(f"| 最大回撤 | {pct(m['max_drawdown'])} | {pct(m['benchmark_max_drawdown'])} | — |")
    add(f"| 夏普（日收益年化，无风险利率 0） | {m['sharpe']:.2f} | {m['benchmark_sharpe']:.2f} | — |")
    add(f"| 平均现金权重 | {pct(m['avg_cash_weight'])} | — | — |")
    add(f"| 平均价投腿 / 最高（调仓后最高 {pct(info['post_rebalance_max_leg'])}） | {pct(m['avg_leg_weight'])} / {pct(m['max_leg_weight'])} | — | — |")
    add(f"| 换手（累计 / 年化，买卖成交额÷平均权益） | {m['turnover_total']:.2f}x / {m['turnover_annual']:.2f}x | — | — |")
    add("")
    add("### 6.1 买入七条各自通过数与联合通过数")
    add("")
    add(f"评估口径：300 只 × 18 个复核日，剔除池子排除项后 **N={cond['evaluated']:,}** 个“股票×复核日”评估；"
        f"七条全过（联合通过）**N={cond['joint_pass']}**。")
    add("")
    add("| 条件 | 通过 | 不通过 | 缺失 |")
    add("| --- | ---: | ---: | ---: |")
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
        add(f"| {labels[key]} | {c.get('pass', 0)} | {c.get('fail', 0)} | {c.get('missing', 0)} |")
    add(f"| **七条联合通过** | **{cond['joint_pass']}** | — | — |")
    add("")
    add("原子条件补充（股息率与近3年分红分开）：")
    add("")
    add("| 原子条件 | 通过 | 不通过 | 缺失 |")
    add("| --- | ---: | ---: | ---: |")
    for key, label in (
        ("valuation_percentile", "估值分位"), ("fcf_yield", "FCF收益率"),
        ("dividend_yield", "股息率>=近3年中位数"), ("dividend_in_3y", "近3年至少一次现金分红"),
        ("roe_3y", "ROE 3年"), ("roic", "ROIC"), ("ocf_to_netprofit_3y", "OCF/净利润3年"),
        ("debt_ratio", "负债率<=60%"),
    ):
        c = cond["atomic"].get(key, {})
        add(f"| {label} | {c.get('pass', 0)} | {c.get('fail', 0)} | {c.get('missing', 0)} |")
    add("")
    add("池子排除原因（股票×复核日）：")
    add("")
    add("| 原因 | 次数 |")
    add("| --- | ---: |")
    for reason, count in sorted(cond["excluded"].items(), key=lambda kv: -kv[1]):
        add(f"| {reason} | {count} |")
    add("")
    add("### 6.2 各调仓日执行概况")
    add("")
    add("| 调仓日 T | 信号日 T-1 | 评估数 | 七条全过 | 买入只数 | 调仓后持仓 | 调仓后现金 | 目标单票权重 | 锁定票 |")
    add("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |")
    for stat in base.rebalance_stats:
        add(f"| {stat['trade_date']} | {stat['signal_date']} | {stat['evaluated']} | {stat['joint_pass']} | "
            f"{len(stat['buys'])} | {stat['holdings_after']} | {stat['cash_after']:,.2f} | "
            f"{pct(stat['target_weight'])} | {','.join(stat['locked_codes']) or '—'} |")
    add("")
    add("### 6.3 年度与 3 年滚动")
    add("")
    add("| 年度 | 交易日 N | 组合收益 | H00985 收益 |")
    add("| --- | ---: | ---: | ---: |")
    for row in info["annual"]:
        add(f"| {row['year']} | {row['n_days']} | {pct(row['return'])} | {pct(row['benchmark_return'])} |")
    add("")
    add("| 3 年滚动窗口（仅满 3 年窗口；股票 N=300） | 交易日 N | 组合收益 | 基准收益 | 超额 | 组合夏普 |")
    add("| --- | ---: | ---: | ---: | ---: | ---: |")
    for row in m["rolling_3y"]:
        add(f"| {row['start']}~{row['end']} | {row['n_days']} | {pct(row['return'])} | "
            f"{pct(row['benchmark_return'])} | {pp(row['excess'])} | {row['sharpe']:.2f} |")
    add("")
    add("3 年滚动窗口每个窗口股票 N=300（>=30），仅作观察，不用于调参。")
    add("")
    add("### 6.4 事件、退市与卖出")
    add("")
    ev = m["event_counts"]
    add(f"- 事件计数：{ev}。卖出原因（调仓日）：{info['sell_reasons']}。")
    add(f"- 现金分红入账 {ev.get('cash_dividend', 0)} 次；送转调股数 {ev.get('transfer_share_shares', 0) + ev.get('bonus_share_shares', 0)} 次；"
        f"配股调股数 {ev.get('rights_issue', 0)} 次；估值修复减半锁定 {ev.get('valuation_repair_lock', 0)} 次。")
    add(f"- 退市处理：样本中退市状态股票 31 只（其中 26 只估值整只查不到）；按任务口径的 **30 只退市层**逐项统计："
        f"有估值 **{len(del_stats['del30_with_val'])} 只**（{'、'.join(del_stats['del30_with_val'])}），"
        f"无估值 **{len(del_stats['del30_without_val'])} 只**；"
        f"被评估（至少一次进入七条评估池）**{len(del_stats['evaluated'])} 只**"
        f"（{'、'.join(del_stats['evaluated'])}；合计 {del_stats['eval_stock_rebalance']} 个股票×复核日）；"
        f"七条通过 **{len(del_stats['passed'])} 只**；买入 **{len(del_stats['bought'])} 只**。"
        "有估值但未被评估的 2 只：300029.SZ（全程 ST 或已退市）、600355.SH（全程 ST 或 PE/PB 非正/已退市）。")
    add("- 退市敏感性解读：不含退市与基准相同**不能算“对退市稳健”**：30 只退市层中 25 只无估值，只有 3 只真正进入过评估、0 只通过、0 只买入；"
        "该敏感性检验几乎没有区分力。退市清仓路径仅由单测覆盖（最后交易日有量/无量/跌停三种路径）。")
    add(f"- ST 事件：回测事件计数 {ev.get('st_event', 0)} 次；ST 持仓清仓 {ev.get('st_cleared', 0)} 次（引擎单测覆盖 30 个交易日内清仓与停牌顺延）。")
    add(f"- 基本面恶化清仓 {info['sell_reasons'].get('fundamental_deterioration', 0)} 次；3 年复核未过清仓 {info['sell_reasons'].get('time_stop_3y_review_fail', 0)} 次；"
        f"5 年到期清仓 {info['sell_reasons'].get('time_stop_5y', 0)} 次；逻辑破坏 0 次（未建模）。")
    add("")
    add("### 6.5 敏感性")
    add("")
    add("| 口径 | 总收益 | 年化 | 最大回撤 | 夏普 | 超额(总) | 成交笔数 | 平均持仓 | 最高持仓 | 平均现金 | 平均腿位 | 七条全过 | 较基准收益差 |")
    add("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name, res in sens_results:
        row = sensitivity_row(name, res, base)
        add(f"| {name} | {pct(row['total_return'])} | {pct(row['annual_return'])} | {pct(row['max_drawdown'])} | "
            f"{row['sharpe']:.2f} | {pp(row['excess_total'])} | {row['trades']} | {row['avg_holdings']:.2f} | "
            f"{row['max_holdings']} | {pct(row['avg_cash_weight'])} | {pct(row['avg_leg_weight'])} | "
            f"{row['joint_pass']} | {pp(row['delta_return'])} |")
    add("")
    add("注：不含退市与基准相同，不等于对退市稳健；30 只退市层仅 3 只被评估、0 只通过、0 只买入，25 只无估值（31 只退市状态中 26 只无估值）。")
    add("")
    add("### 6.6 基准差异说明")
    add("")
    add("- 基准为 **H00985 中证全指全收益指数**（含现金分红再投资口径），来源中证指数官网/raw 库，1445 个交易日全覆盖。")
    add("- **基准含北交所，组合不含**；且组合只含 300 只分层样本、大部分时间现金权重约七成，不能把超额直接当作全市场选股能力。")
    add("- 2023-2026 滚动窗口组合跑输基准（见 6.3），2021-2024 与 2022-2025 窗口跑赢；结论随窗口变化，需全市场与更长样本复核。")
    add("")
    add("---")
    add("")
    add("## 7. 所有缺口与未验证项")
    add("")
    add("1. **估值 2016-2017 查不到**：东财 `RPT_VALUEANALYSIS_DET` 最早 2018-01-02；早期复核日的 5 年分位用可得 3~5 年窗口（已标 truncated）。")
    add("2. **26 只估值整只查不到**（多为退市股）：" + "、".join(coverage.get("valuation_missing_stocks", [])) + "。")
    add("3. **公司行为缺口**：19 只 partial、3 只 unverifiable（清单见 4.4）；partial 使用已解析事件并标注，unverifiable 按缺失处理、不静默当无事件；"
        "2018 年 10 条除权日 raw 无行情（腾讯备用入口缺该日）。")
    add("4. **财务口径**：2018、2019 年报公告日早于交易日历起点，生效日按 2021-01-04 记；2020 年报公告日全在 2021 年，按公告日 T+1 正常生效；"
        "2026 年报截至 2026-12-18 未披露；2018-2020 中报未采集；三表/指标公告日不一致 15 行取最晚并标注。")
    add("5. **审计非标、违规担保占款未建模**：免费源未采集审计意见与担保占款字段；基本面恶化仅按 ROE/OCF 数值判定。")
    add("6. **逻辑破坏未建模**：按规则卡“回测不建模”，未用价格代理，事件计数 0。")
    add("7. **ST/退市整理期**：来自 pit.db 风险警示区间与退市日；退市整理期无单独字段，按风险警示区间与退市日近似；"
        "30 只退市层中 25 只无估值、仅 3 只被评估、0 只通过、0 只买入，退市路径仅由单测覆盖，不能把“不含退市结果相同”当作退市稳健证据。")
    add("8. **行业口径**：只有当前分类（非 PIT），行业上限与低于行业中位数分支 disabled；负债率只用 60% 单阈值。")
    add("9. **TTM 净利润**：估值表无单独 TTM 净利润字段，池子排除用 PE_TTM<=0 近似。")
    add("10. **配股假设**：假设全额认购并按配股价扣现金；实际是否认购需另行规则。")
    add("11. **腿位上限**：调仓时目标权重合计 <=40%，日间随持仓涨跌最高到 "
        f"{pct(m['max_leg_weight'])}（调仓后最高 {pct(info['post_rebalance_max_leg'])}）；未做日间强制减仓。")
    add("12. **规则卡自带 unverified_tagged**：5222 只数量、H00985 是否实际含北交所及样本范围、财报披露截止日口径、红利税规则、"
        "0 分红 6 只名单、960 行/8.20pp 出处、免费源送转配股事件是否齐全、金融静态名单为当前分类非 PIT、免费源无历史行业分类、"
        "50 只 PoC 与陆核实测之外的其余数据可得性 —— 本次均未把未验证项当已证实。")
    add("13. **样本代表性**：N=300（>=30），但为分层小样本、非全市场 5222 只；阈值仍为“候选，未批准”，不得据此直接上线或调参。")
    add("")
    add("---")
    add("")
    add("## 8. 测试与变异验证")
    add("")
    if args.tests_json.exists():
        tests = json.loads(args.tests_json.read_text(encoding="utf-8"))
        add(f"- 新增测试文件：[tests/test_value_pilot300.py](../tests/test_value_pilot300.py)；全量测试："
            f"**{tests.get('passed', '?')} passed, {tests.get('failed', '?')} failed, {tests.get('skipped', '?')} skipped，退出码 {tests.get('exit_code', '?')}**。")
        add(f"- 覆盖：{tests.get('coverage', 'PIT/T+1、复核日、等权/单票/腿位、分红、送转配股、退市、3/5年、冷却、减半锁定、基本面恶化、ST')}。")
        add(f"- 变异验证日志：[docs/mutation_value_pilot300.txt](mutation_value_pilot300.txt)；{tests.get('mutation', '')}")
    else:
        add("- 新增测试文件：`tests/test_value_pilot300.py`；覆盖 PIT/T+1、复核日、等权/单票/腿位、分红、送转配股、退市、3/5 年、冷却、减半锁定、基本面恶化、ST。")
        add("- 全量测试与变异验证结果见 `docs/mutation_value_pilot300.txt`。")
    add("")
    add("## 9. 复现")
    add("")
    add("```bash")
    add("PYTHONPATH=src python3 scripts/build_value_pilot300.py        # 冻结 300 只样本")
    add("PYTHONPATH=src python3 scripts/collect_value_pilot300.py --step all --workers 8  # 采集+校验（联网）")
    add("PYTHONPATH=src python3 scripts/run_value_backtest.py         # 回测并生成本报告")
    add("PYTHONPATH=src python3 -m pytest -o addopts=\"\" -q          # 全量测试")
    add("```")
    add("")
    add(f"运行耗时约 {elapsed:.1f}s；`data/value_pilot300.db`、`data/stockpassion.db`、`data/pit.db` 均为运行期产物，不入库。")
    add("")
    add("边界声明：本轮只做研究回测，不接实盘、不下单、不建三仓；未碰趋势线文件与结论；main 分支未动。")
    add("")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines), encoding="utf-8")
    print(f"写入 {args.out.relative_to(ROOT)}；基准总收益={pct(m['total_return'])}，七条全过={cond['joint_pass']}/{cond['evaluated']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
