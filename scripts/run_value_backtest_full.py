"""全市场（5,222 活跃 + 216 退市 = 5,438 只）价投规则卡 v1.3 回测并生成报告。

只读 data/value_market.db、data/pit.db；不写数据库；不改规则卡/引擎/参数。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT))
from paper_trading import config as PC  # noqa: E402

from stockpassion.value_pilot import engine  # noqa: E402
from stockpassion.value_pilot.engine import BacktestConfig  # noqa: E402
from run_value_backtest_pit import (  # noqa: E402
    annual_returns,
    delisted_coverage,
    load_validation,
    pct,
    pp,
)

DEFAULT_DB = PC.VALUE_MARKET_DB_PATH
ACTIVE_SAMPLE = ROOT / "pilot" / "value_active5222.json"
DELISTED_SAMPLE = ROOT / "pilot" / "value_delisted216.json"
PIT_DB = ROOT / "data" / "pit.db"
OUT = ROOT / "docs" / "value_full_market_v1.md"
TESTS_JSON = Path("/tmp/value_full_market_tests.json")
OLD1000 = {
    "total_return": 0.1130, "annual_return": 0.0188, "max_drawdown": -0.1388,
    "sharpe": 0.28, "benchmark_total_return": -0.0316, "excess_total": 0.1446,
    "trades": 379, "avg_holdings": 17.67, "avg_cash_weight": 0.6522,
    "joint_pass": 298, "evaluated": 11434,
}
OLD_BASELINE = {
    "total_return": 0.0701, "annual_return": 0.0119, "max_drawdown": -0.1061,
    "sharpe": 0.19, "excess_total": 0.1016, "trades": 546,
    "buys": 311, "sells": 235, "avg_holdings": 18.76, "max_holdings": 20,
    "avg_cash_weight": 0.6436, "turnover_total": 9.26,
    "joint_pass": 1338, "evaluated": 51375,
    "dividends": 7246833.26, "fees": 613353.28,
}
OLD_STALE_BASELINE = {
    "total_return": 0.0732, "annual_return": 0.0124, "max_drawdown": -0.1061,
    "sharpe": 0.20, "excess_total": 0.1047, "trades": 547,
    "buys": 311, "sells": 236, "avg_holdings": 18.76, "max_holdings": 20,
    "avg_cash_weight": 0.6436, "turnover_total": 9.30,
    "joint_pass": 1346, "evaluated": 51375,
    "dividends": 7328367.91, "fees": 615846.39,
}


def load_market_data_compact(db_path: Path | str) -> engine.MarketData:
    """与 engine.load_market_data 语义一致的内存紧凑加载器。

    只保留规则/引擎实际用到的列（估值 5 列、raw 2 列）并驻留日期字符串，
    避免 9.8M 估值行 + 7.3M raw 行的完整 dict 占用超过 9.8GB 内存。
    """
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    action_status = {
        r[0]: {"status": r[1], "detail": r[2]}
        for r in conn.execute("SELECT code, status, detail FROM corporate_action_status")
    }
    stocks: dict[str, engine.StockInfo] = {}
    for r in conn.execute(
            "SELECT code, name, board, list_date, delist_date, status, is_financial, "
            "strata_json FROM stocks ORDER BY code"):
        code = r[0]
        stocks[code] = engine.StockInfo(
            code=code, name=r[1], board=r[2], list_date=r[3], delist_date=r[4],
            status=r[5], is_financial=bool(r[6]),
            strata=json.loads(r[7] or "[]"),
            action_status=(action_status.get(code) or {}).get("status"),
            action_detail=(action_status.get(code) or {}).get("detail"),
        )
    risk: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for code, start, end, typ in conn.execute(
            "SELECT code, start_date, end_date, type FROM risk_status ORDER BY code, start_date"):
        risk[code].append({"start_date": start, "end_date": end, "type": typ})
    intern = sys.intern
    valuation: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for code, trade_date, close, pe, pb, mktcap in conn.execute(
            "SELECT code, trade_date, close_price, pe_ttm, pb_mrq, total_market_cap "
            "FROM valuation_daily ORDER BY code, trade_date"):
        valuation[code].append({
            "trade_date": intern(trade_date), "close_price": close,
            "pe_ttm": pe, "pb_mrq": pb, "total_market_cap": mktcap,
        })
    reports: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in conn.execute(
            "SELECT code, report_date, report_type, notice_date, effective_date, roe_weighted, "
            "roic, debt_ratio, parent_net_profit, netcash_operate, construct_long_asset, "
            "free_cash_flow, total_assets, total_liabilities, total_parent_equity "
            "FROM financial_reports ORDER BY code, report_date"):
        reports[r[0]].append({
            "code": r[0], "report_date": r[1], "report_type": r[2], "notice_date": r[3],
            "effective_date": r[4], "roe_weighted": r[5], "roic": r[6], "debt_ratio": r[7],
            "parent_net_profit": r[8], "netcash_operate": r[9], "construct_long_asset": r[10],
            "free_cash_flow": r[11], "total_assets": r[12], "total_liabilities": r[13],
            "total_parent_equity": r[14],
        })
    actions: dict[str, list[dict[str, Any]]] = defaultdict(list)
    actions_by_ex_date: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
    for code, ex_date, atype, cash, ratio, rprice, rratio in conn.execute(
            "SELECT code, ex_date, action_type, cash_per_share, share_ratio, rights_price, "
            "rights_ratio FROM corporate_actions ORDER BY code, ex_date, action_type"):
        row = {"code": code, "ex_date": ex_date, "action_type": atype,
               "cash_per_share": cash, "share_ratio": ratio,
               "rights_price": rprice, "rights_ratio": rratio}
        actions[code].append(row)
        actions_by_ex_date[ex_date].append((code, row))
    raw: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for code, trade_date, close, volume in conn.execute(
            "SELECT code, trade_date, close, volume FROM raw_bars ORDER BY code, trade_date"):
        raw[code][intern(trade_date)] = {"close": close, "volume": volume}
    raw_dates = {code: sorted(bars) for code, bars in raw.items()}
    benchmark = {r[0]: float(r[1]) for r in conn.execute(
        "SELECT trade_date, close FROM benchmark_h00985 ORDER BY trade_date")}
    conn.close()
    if not benchmark:
        raise ValueError("benchmark_h00985 为空，无法确定交易日历")
    cal_set = set(benchmark)
    for dates in raw_dates.values():
        cal_set.update(dates)
    calendar_days = sorted(d for d in cal_set if "2021-01-04" <= d <= "2026-12-18")
    cal_index = {d: i for i, d in enumerate(calendar_days)}
    last_bar_before_delist: dict[str, str] = {}
    for code, info in stocks.items():
        if not info.delist_date:
            continue
        candidates = [d for d in raw_dates.get(code, []) if d < info.delist_date]
        if candidates:
            last_bar_before_delist[code] = candidates[-1]
    return engine.MarketData(
        stocks=stocks, risk=dict(risk), valuation=dict(valuation), reports=dict(reports),
        actions=dict(actions), raw=dict(raw), raw_dates=raw_dates, benchmark=benchmark,
        calendar=calendar_days, cal_index=cal_index,
        actions_by_ex_date=dict(actions_by_ex_date),
        last_bar_before_delist=last_bar_before_delist,
    )


def summarize_costs(result: Any) -> dict[str, float]:
    trades = list(getattr(result, "trades", []))
    events = list(getattr(result, "events", []))
    fees = sum(float(t.get("fees") or 0.0) for t in trades)
    commission = sum(float(t.get("commission") or 0.0) for t in trades)
    transfer = sum(float(t.get("transfer") or 0.0) for t in trades)
    stamp = sum(float(t.get("stamp") or 0.0) for t in trades)
    buy_amount = sum(float(t.get("amount") or 0.0) for t in trades if t.get("side") == "buy")
    sell_amount = sum(float(t.get("amount") or 0.0) for t in trades if t.get("side") == "sell")
    dividends = sum(float(e.get("cash") or 0.0) for e in events if e.get("type") == "cash_dividend")
    rights_cost = sum(float(e.get("cost") or 0.0) for e in events if e.get("type") == "rights_issue")
    return {
        "trades": float(len(trades)), "fees": fees, "commission": commission,
        "transfer": transfer, "stamp": stamp, "buy_amount": buy_amount,
        "sell_amount": sell_amount, "dividends": dividends, "rights_cost": rights_cost,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--active-sample", type=Path, default=ACTIVE_SAMPLE)
    parser.add_argument("--delisted-sample", type=Path, default=DELISTED_SAMPLE)
    parser.add_argument("--out", type=Path, default=OUT)
    parser.add_argument("--tests-json", type=Path, default=TESTS_JSON)
    parser.add_argument("--fix-report", action="store_true",
                        help="生成修复版报告：加入改前/改后对照与 2018-2020 估值影响说明")
    parser.add_argument("--pre2021-stale-sensitivity", action="store_true",
                        help="额外跑一次：内存中剔除 2018-2020 疑似停牌填充行后的基准敏感性")
    parser.add_argument("--stale-fix-report", action="store_true",
                        help="生成 2018-2020 真实停牌清洗版报告（对比上一版 7.32%）")
    args = parser.parse_args()

    active_sample = json.loads(args.active_sample.read_text(encoding="utf-8"))
    delisted_sample = json.loads(args.delisted_sample.read_text(encoding="utf-8"))
    active_codes = {s["code"] for s in active_sample["stocks"]}
    delisted_codes = {s["code"] for s in delisted_sample["stocks"]}
    sample_codes = active_codes | delisted_codes
    sample = {"stocks": active_sample["stocks"] + delisted_sample["stocks"]}

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    validation = load_validation(conn)
    db_stocks = {r[0] for r in conn.execute("SELECT code FROM stocks")}
    db_life = {r[0]: r[1] for r in conn.execute(
        "SELECT status, COUNT(*) FROM stock_life GROUP BY status")}
    act_counts = {r[0]: r[1] for r in conn.execute(
        "SELECT status, COUNT(*) FROM corporate_action_status GROUP BY status")}
    conn.close()

    t0 = time.time()
    data = load_market_data_compact(args.db)
    base_cfg = BacktestConfig()
    print(f"[full] loaded stocks={len(data.stocks)} elapsed={time.time() - t0:.1f}s", flush=True)
    base = engine.run_backtest(data, base_cfg)
    print(f"[full] base done elapsed={time.time() - t0:.1f}s", flush=True)
    sens_configs = [
        ("基准（含退市，全市场 5,438 只）", base_cfg),
        ("不含退市股（仅 5,222 只活跃）", BacktestConfig(include_delisted=False)),
        ("剔除公司行为缺失/不可核对（unavailable/unverifiable）", BacktestConfig(exclude_missing_actions=True)),
        ("再剔除公司行为部分缺失（partial）", BacktestConfig(exclude_missing_actions=True, exclude_partial_actions=True)),
        ("不含退市 + 再剔除 partial", BacktestConfig(
            include_delisted=False, exclude_missing_actions=True, exclude_partial_actions=True)),
    ]
    sens_results = [("基准（含退市，全市场 5,438 只）", base)]
    for name, cfg in sens_configs[1:]:
        sens_results.append((name, engine.run_backtest(data, cfg)))
        print(f"[full] sens done {name} elapsed={time.time() - t0:.1f}s", flush=True)
    pre2021 = None
    if args.pre2021_stale_sensitivity:
        removed_rows = removed_stocks = 0
        for code, rows in list(data.valuation.items()):
            if not rows:
                continue
            info = data.stocks.get(code)
            if info is not None and info.status == "delisted":
                # 退市股估值由 raw 交易日构造，不含停牌填充；只对活跃股 2018-2020 行做启发式剔除
                continue
            kept = []
            prev = None
            dropped_here = 0
            for row in rows:
                stale = (
                    prev is not None
                    and str(row.get("trade_date")) < "2021-01-04"
                    and row.get("close_price") == prev.get("close_price")
                    and row.get("pe_ttm") == prev.get("pe_ttm")
                    and row.get("pb_mrq") == prev.get("pb_mrq")
                    and row.get("total_market_cap") == prev.get("total_market_cap")
                )
                if stale:
                    dropped_here += 1
                else:
                    kept.append(row)
                prev = row
            if dropped_here:
                removed_rows += dropped_here
                removed_stocks += 1
                data.valuation[code] = kept
        pre2021 = {
            "result": engine.run_backtest(data, base_cfg),
            "removed_rows": removed_rows,
            "removed_stocks": removed_stocks,
        }
        print(f"[full] pre2021 stale sens done removed_rows={removed_rows} "
              f"removed_stocks={removed_stocks} elapsed={time.time() - t0:.1f}s", flush=True)
    elapsed = time.time() - t0
    m = base.metrics
    cond = base.condition_summary
    costs = summarize_costs(base)
    info = delisted_coverage(data, sample, base, base_cfg, PIT_DB)
    annual = annual_returns(base.daily)
    first_trade_day = base.trades[0]["date"] if base.trades else None
    post = [r for r in base.daily if first_trade_day and r["date"] >= first_trade_day]
    min_h_post = min((r["holdings"] for r in post), default=0)
    sell_reasons = Counter()
    for stat in base.rebalance_stats:
        sell_reasons.update(stat["sell_reasons"])
    fixed_targets = {
        "003041.SZ", "002709.SZ", "300109.SZ", "300826.SZ", "002129.SZ", "301097.SZ",
    }
    target_trades: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trade in base.trades:
        if trade.get("code") in fixed_targets:
            target_trades[trade["code"]].append(trade)
    target_events: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in base.events:
        if event.get("code") in fixed_targets:
            target_events[event["code"]].append(event)

    def n_note(n: int) -> str:
        return "（N<30，不可用于调参）" if n < 30 else ""

    lines: list[str] = []
    add = lines.append
    if args.stale_fix_report:
        add("# 价投规则卡 v1.3：沪深全 A（5,222 活跃 + 216 退市 = 5,438 只）回测报告（2021-2026，2018-2020 真实停牌清洗版）")
    elif args.fix_report:
        add("# 价投规则卡 v1.3：沪深全 A（5,222 活跃 + 216 退市 = 5,438 只）回测报告（2021-2026，已知问题修复版）")
    else:
        add("# 价投规则卡 v1.3：沪深全 A（5,222 活跃 + 216 退市 = 5,438 只）回测报告（2021-2026）")
    add("")
    add("日期：2026-12-21（Asia/Shanghai）  ")
    add("规则卡：[rules/value_investing_v1.md](../rules/value_investing_v1.md)（未改动，status=frozen-backtest-only）  ")
    add("引擎：`src/stockpassion/value_pilot/engine.py`、`rules.py`（未改动、未调参；脚本用内存紧凑加载器读取同一研究库，仅保留引擎/规则实际用到的列，语义与 `engine.load_market_data` 一致）  ")
    add("数据：活跃 `data/value_full.db` + 退市 `data/value_delisted.db` → 合并研究库 `data/value_market.db`（运行期产物，不入库）；raw 库与 `data/pit.db` 只读。  ")
    add("范围：只做研究回测，不接实盘、不下单、不建三仓。")
    add("")
    add("---")
    add("")
    add("## 1. 结论先行（白话）")
    add("")
    add(f"1. **全市场样本 N={len(data.stocks):,} 只**（活跃 {len(active_codes):,} + 退市 {len(delisted_codes):,}），"
        f"2021-01-04~2026-12-18 同一套规则卡 v1.3、同一引擎跑完，未剔除退市股、未放宽口径、未调参。")
    add(f"2. **全市场结果**：总收益 **{pct(m['total_return'])}**、年化 **{pct(m['annual_return'])}**、"
        f"最大回撤 **{pct(m['max_drawdown'])}**、夏普 **{m['sharpe']:.2f}**；同期 H00985 基准 {pct(m['benchmark_total_return'])}，"
        f"超额（总）**{pp(m['excess_total'])}**（年化超额 {pp(m['excess_annual'])}）。")
    diff = m["total_return"] - OLD1000["total_return"]
    rel = "低于" if diff < 0 else ("高于" if diff > 0 else "等于")
    add(f"3. **与 1,000 只样本估计（11.30%）对照**：全市场总收益 {pct(m['total_return'])}，{rel} 1,000 只样本的 "
        f"{pct(OLD1000['total_return'])}（差 {pp(diff)}）；按实际报，没有为了好看剔除退市股或放宽口径。")
    add(f"4. **成交与仓位**：成交 **{m['trades']}** 笔（买 {m['buys']} / 卖 {m['sells']}），平均持仓 {m['avg_holdings']:.2f} 只"
        f"（最高 {m['max_holdings']} 只，首次建仓后最低 {min_h_post} 只），平均现金 {pct(m['avg_cash_weight'])}，"
        f"平均价投腿 {pct(m['avg_leg_weight'])}（日间最高 {pct(m['max_leg_weight'])}）。")
    add(f"5. **分红与费用**：现金分红入账 **{costs['dividends']:,.2f}** 元（事件 {m['event_counts'].get('cash_dividend', 0)} 次）；"
        f"交易费用合计 **{costs['fees']:,.2f}** 元（佣金 {costs['commission']:,.2f}、过户费 {costs['transfer']:,.2f}、"
        f"印花税 {costs['stamp']:,.2f}）；买入金额 {costs['buy_amount']:,.2f} 元、卖出金额 {costs['sell_amount']:,.2f} 元；"
        f"配股成本 {costs['rights_cost']:,.2f} 元。")
    add(f"6. **七条联合通过**：{cond['evaluated']:,} 个“股票×复核日”中七条全过 **{cond['joint_pass']}** 个"
        f"（{cond['joint_pass'] / cond['evaluated'] * 100:.2f}%）。")
    add(f"7. **退市/ST 覆盖**：216 只退市股中有估值 {len(info['with_val'])} 只、被评估 {len(info['evaluated'])} 只、"
        f"七条通过 {len(info['passed'])} 只、买入 {len(info['bought'])} 只{n_note(len(info['bought']))}；"
        f"曾 ST {len(info['later_st'])} 只中有估值 {len(info['st_with_val'])} 只、被评估 {len(info['st_evaluated'])} 只、"
        f"通过 {len(info['st_passed'])} 只、买入 {len(info['st_bought'])} 只{n_note(len(info['st_bought']))}。")
    add(f"8. **敏感性**：不含退市股总收益 {pct(sens_results[1][1].metrics['total_return'])}；"
        f"剔除公司行为缺失/不可核对 {pct(sens_results[2][1].metrics['total_return'])}；"
        f"再剔除 partial {pct(sens_results[3][1].metrics['total_return'])}；"
        f"不含退市+再剔除 partial {pct(sens_results[4][1].metrics['total_return'])}。")
    if pre2021 is not None:
        pm = pre2021["result"].metrics
        add(f"9. **2018-2020 估值疑似停牌填充敏感性**：内存中剔除 {pre2021['removed_rows']:,} 行 / "
            f"{pre2021['removed_stocks']:,} 只（与上一行四项完全相同的 2018-2020 估值行）后，"
            f"总收益 {pct(pm['total_return'])}、最大回撤 {pct(pm['max_drawdown'])}、夏普 {pm['sharpe']:.2f}、"
            f"成交 {pm['trades']} 笔（基准 {pct(m['total_return'])} / {pct(m['max_drawdown'])} / {m['sharpe']:.2f} / {m['trades']} 笔）。"
            f"这是启发式上界敏感性，不是实测停牌核对。")
    if args.fix_report or args.stale_fix_report:
        add("")
        if args.stale_fix_report:
            add("### 改前 / 改后对照（同一规则卡、同一引擎、同一区间）")
            add("")
            add("| 指标 | 改前（上一版 7.32%，2018-2020 未核对） | 改后（真实停牌清洗版，5,438 只） | 变化 |")
            add("| --- | ---: | ---: | ---: |")
            old = OLD_STALE_BASELINE
        else:
            add("### 改前 / 改后对照（同一规则卡、同一引擎、同一区间）")
            add("")
            add("| 指标 | 改前（v1，5,438 只） | 改后（v1 修复版，5,438 只） | 变化 |")
            add("| --- | ---: | ---: | ---: |")
            old = OLD_BASELINE
        add(f"| 总收益 | {pct(old['total_return'])} | **{pct(m['total_return'])}** | "
            f"{pp(m['total_return'] - old['total_return'])} |")
        add(f"| 年化收益 | {pct(old['annual_return'])} | {pct(m['annual_return'])} | "
            f"{pp(m['annual_return'] - old['annual_return'])} |")
        add(f"| 最大回撤 | {pct(old['max_drawdown'])} | {pct(m['max_drawdown'])} | "
            f"{pp(m['max_drawdown'] - old['max_drawdown'])} |")
        add(f"| 夏普 | {old['sharpe']:.2f} | {m['sharpe']:.2f} | {m['sharpe'] - old['sharpe']:+.2f} |")
        add(f"| 超额（总） | {pp(old['excess_total'])} | {pp(m['excess_total'])} | "
            f"{pp(m['excess_total'] - old['excess_total'])} |")
        add(f"| 成交笔数（买/卖） | {old['trades']}（{old['buys']}/{old['sells']}） | "
            f"{m['trades']}（{m['buys']}/{m['sells']}） | {m['trades'] - old['trades']:+d} |")
        add(f"| 平均持仓 / 最高 | {old['avg_holdings']:.2f} / {old['max_holdings']} | "
            f"{m['avg_holdings']:.2f} / {m['max_holdings']} | {m['avg_holdings'] - old['avg_holdings']:+.2f} |")
        add(f"| 平均现金 | {pct(old['avg_cash_weight'])} | {pct(m['avg_cash_weight'])} | "
            f"{pp(m['avg_cash_weight'] - old['avg_cash_weight'])} |")
        add(f"| 累计换手 | {old['turnover_total']:.2f}x | {m['turnover_total']:.2f}x | "
            f"{m['turnover_total'] - old['turnover_total']:+.2f}x |")
        add(f"| 现金分红入账（元） | {old['dividends']:,.2f} | {costs['dividends']:,.2f} | "
            f"{costs['dividends'] - old['dividends']:,.2f} |")
        add(f"| 交易费用（元） | {old['fees']:,.2f} | {costs['fees']:,.2f} | "
            f"{costs['fees'] - old['fees']:,.2f} |")
        add(f"| 七条联合通过 / 评估 | {old['joint_pass']} / {old['evaluated']:,} | "
            f"{cond['joint_pass']} / {cond['evaluated']:,} | "
            f"{cond['joint_pass'] - old['joint_pass']:+d} |")
        add("")
        add("说明：改后只修数据（公司行为更正/调整公告、除权偏离错误、解析器格式覆盖），未改规则卡、引擎、参数；"
            "差异来自持仓股票的分红/送转入账与估值条件通过情况变化。")
    add("")
    add("---")
    add("")
    add("## 2. 样本与数据核对（N 与缺口）")
    add("")
    add(f"- 样本：活跃 **N={len(active_codes):,}**、退市 **N={len(delisted_codes):,}**、合计 **N={len(sample_codes):,}**；"
        f"库内 stocks N={len(db_stocks):,}（样本与库一致：{'是' if sample_codes == db_stocks else '否'}）；"
        f"stock_life 状态 {db_life}。")
    add(f"- 公司行为状态：{act_counts}。")
    add("- 退市股数据（第一段）：216/216 只有行情、股本、财务、估值；公司行为 covered 138 / no_event 75 / non_applicable 3；"
        "详见 `docs/value_delisted_coverage_v1.md`。")
    add("- 活跃股数据（第二段）：详见 `docs/value_active5222_coverage_v1.md`。")
    add("")
    for prefix, label in (("", "活跃股"), ("delisted_", "退市股")):
        ann = validation.get(f"{prefix}announcement_vs_cninfo", {})
        val = validation.get(f"{prefix}valuation_vs_raw", {})
        div = validation.get(f"{prefix}dividend_vs_raw", {})
        ann_s, val_s, div_s = ann.get("summary", {}), val.get("summary", {}), div.get("summary", {})
        add(f"**{label}核对：**")
        add(f"- 公告日 vs 巨潮抽样：抽样 {ann_s.get('sampled_stocks', 0)} 只，可比对 N={ann.get('n', 0)}，"
            f"一致 {ann_s.get('match', 0)}，不一致 {ann_s.get('mismatch', 0)}，缺 {ann_s.get('missing', 0)}。")
        add(f"- 估值 vs raw：同日对照 N={val.get('n', 0):,}，一致 {val_s.get('match', 0):,}，不一致 {val_s.get('mismatch', 0)}，"
            f"估值有 raw 无 {val_s.get('missing_raw', 0)}；停牌填充剔除 {val_s.get('suspension_removed', 0):,} 条 / "
            f"{val_s.get('suspension_removed_stocks', 0)} 只；2018-2020 未核对 {val_s.get('unchecked_pre_raw', 0):,} 行。")
        add(f"- 分红除权 vs raw：可核对 N={div.get('n', 0)}，区间外/未核对 {div_s.get('unchecked_pre_raw', 0)}，"
            f"除权日缺 raw {div_s.get('ex_date_missing_raw', 0)}；平均绝对偏离 {pct(div_s.get('mean_abs_gap'))}，"
            f"绝对中位 {pct(div_s.get('median_abs_gap'))}，最大 {pct(div_s.get('max_abs_gap'))}。")
    add("")
    add("---")
    add("")
    add("## 3. 回测结果（同一引擎 / 规则卡 v1.3）")
    add("")
    add(f"- 交易日 N={m['trading_days']}（{m['start_date']}~{m['end_date']}，{m['years']:.2f} 年）；样本 N={len(data.stocks):,}。")
    add("")
    add("| 指标 | 全市场 5,438 只 | 1,000 只样本（上一轮） | H00985 基准 |")
    add("| --- | ---: | ---: | ---: |")
    add(f"| 总收益 | **{pct(m['total_return'])}** | {pct(OLD1000['total_return'])} | {pct(m['benchmark_total_return'])} |")
    add(f"| 年化收益 | {pct(m['annual_return'])} | {pct(OLD1000['annual_return'])} | {pct(m['benchmark_annual_return'])} |")
    add(f"| 最大回撤 | {pct(m['max_drawdown'])} | {pct(OLD1000['max_drawdown'])} | {pct(m['benchmark_max_drawdown'])} |")
    add(f"| 夏普 | {m['sharpe']:.2f} | {OLD1000['sharpe']:.2f} | {m['benchmark_sharpe']:.2f} |")
    add(f"| 超额（总） | {pp(m['excess_total'])} | {pp(OLD1000['excess_total'])} | — |")
    add(f"| 成交笔数 | {m['trades']} | {OLD1000['trades']} | — |")
    add(f"| 平均 / 最高持仓 | {m['avg_holdings']:.2f} / {m['max_holdings']} | {OLD1000['avg_holdings']} / — | — |")
    add(f"| 平均现金 | {pct(m['avg_cash_weight'])} | {pct(OLD1000['avg_cash_weight'])} | — |")
    add(f"| 换手（累计） | {m['turnover_total']:.2f}x | — | — |")
    add("")
    add("### 3.1 成交 / 持仓 / 现金 / 分红 / 费用")
    add("")
    add(f"- 成交 N={m['trades']} 笔：买入 {m['buys']} 笔、卖出 {m['sells']} 笔；买入金额 {costs['buy_amount']:,.2f} 元，"
        f"卖出金额 {costs['sell_amount']:,.2f} 元。")
    add(f"- 费用：合计 {costs['fees']:,.2f} 元（佣金 {costs['commission']:,.2f}、过户费 {costs['transfer']:,.2f}、"
        f"印花税 {costs['stamp']:,.2f}）；另有滑点按引擎配置计。")
    add(f"- 分红：现金分红 {m['event_counts'].get('cash_dividend', 0)} 次，入账 {costs['dividends']:,.2f} 元；"
        f"送转调股数 {m['event_counts'].get('transfer_share_shares', 0) + m['event_counts'].get('bonus_share_shares', 0)} 次；"
        f"配股 {m['event_counts'].get('rights_issue', 0)} 次，成本 {costs['rights_cost']:,.2f} 元。")
    add(f"- 事件计数：{m['event_counts']}；调仓日卖出原因：{dict(sell_reasons)}。")
    add("")
    add("### 3.2 七条买入条件各自通过数")
    add("")
    add(f"评估口径：N={cond['evaluated']:,} 个“股票×复核日”；七条全过 **N={cond['joint_pass']}**。")
    add("")
    add("| 条件 | 通过 / 不通过 / 缺失 |")
    add("| --- | ---: |")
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
        add(f"| {labels[key]} | {c.get('pass', 0)} / {c.get('fail', 0)} / {c.get('missing', 0)} |")
    add(f"| **七条联合通过** | **{cond['joint_pass']}** |")
    add("")
    add("### 3.3 年度与 3 年滚动")
    add("")
    add("| 年度 | 交易日 N | 组合收益 | H00985 收益 |")
    add("| --- | ---: | ---: | ---: |")
    for row in annual:
        add(f"| {row['year']} | {row['n_days']} | {pct(row['return'])} | {pct(row['benchmark_return'])} |")
    add("")
    add(f"| 3 年滚动窗口（满 3 年；窗口数 N={len(m['rolling_3y'])}，N<30 不可用于调参） | 交易日 N | 组合收益 | 基准收益 | 超额 | 夏普 |")
    add("| --- | ---: | ---: | ---: | ---: | ---: |")
    for row in m["rolling_3y"]:
        add(f"| {row['start']}~{row['end']} | {row['n_days']} | {pct(row['return'])} | "
            f"{pct(row['benchmark_return'])} | {pp(row['excess'])} | {row['sharpe']:.2f} |")
    add("")
    add("### 3.4 各复核日持仓与现金")
    add("")
    add("| 复核日 | 持仓 | 现金 | 目标单票权重 | 锁定票 |")
    add("| --- | ---: | ---: | ---: | --- |")
    for stat in base.rebalance_stats:
        add(f"| {stat['trade_date']} | {stat['holdings_after']} | {stat['cash_after']:,.2f} | "
            f"{pct(stat['target_weight'])} | {','.join(stat['locked_codes']) or '—'} |")
    add("")
    add("### 3.5 本轮修复个股在基准回测中的实际成交与事件")
    add("")
    add("| 代码 | 成交笔数 | 分红/送转/配股事件 |")
    add("| --- | ---: | --- |")
    for code in sorted(fixed_targets):
        evs = target_events.get(code, [])
        def _ev_text(e: dict[str, Any]) -> str:
            typ = e.get("type")
            if typ == "cash_dividend":
                return (f"{e.get('date')} 现金分红 per_share={float(e.get('per_share') or 0):.6f} "
                        f"cash={float(e.get('cash') or 0):.2f}")
            if typ in ("bonus_share_shares", "transfer_share_shares"):
                return (f"{e.get('date')} {typ} ratio={float(e.get('ratio') or 0):.6f} "
                        f"added={e.get('added_shares')}")
            return f"{e.get('date')} {typ}"

        ev_desc = "；".join(_ev_text(e) for e in evs) or "无（未持有到该事件或未触发）"
        add(f"| {code} | {len(target_trades.get(code, []))} | {ev_desc} |")
    add("")
    add("说明：上表只统计基准配置下这 6 只在组合里的实际成交和已入账事件；未出现事件表示该股在对应日期未持有或未触发交易，不代表数据未修复。")
    add("")
    add("---")
    add("")
    add("## 4. 退市 / ST 覆盖")
    add("")
    add(f"- 退市股 **N={len(info['later_delisted'])}** 只：有估值 {len(info['with_val'])} 只、无估值 {len(info['without_val'])} 只；"
        f"被评估 {len(info['evaluated'])} 只（{info['eval_stock_rebalance']} 个股票×复核日）；七条通过 {len(info['passed'])} 只"
        f"（{info['pass_stock_rebalance']} 次）；买入 {len(info['bought'])} 只{n_note(len(info['bought']))}。")
    add(f"- 曾 ST **N={len(info['later_st'])}** 只：有估值 {len(info['st_with_val'])} 只、被评估 {len(info['st_evaluated'])} 只、"
        f"通过 {len(info['st_passed'])} 只、买入 {len(info['st_bought'])} 只{n_note(len(info['st_bought']))}。")
    add("")
    add("| 退市代码 | 有估值 | 被评估次数 | 通过次数 | 买入 |")
    add("| --- | --- | ---: | ---: | --- |")
    for row in info["details"]:
        add(f"| {row['code']} | {'是' if row['has_val'] else '否'} | {row['eval']} | {row['pass']} | {'是' if row['bought'] else '否'} |")
    add("")
    add("---")
    add("")
    add("## 5. 敏感性")
    add("")
    add("| 口径 | 总收益 | 年化 | 最大回撤 | 夏普 | 超额(总) | 成交笔数 | 平均持仓 | 平均现金 | 七条全过 |")
    add("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name, res in sens_results:
        mm = res.metrics
        add(f"| {name} | {pct(mm['total_return'])} | {pct(mm['annual_return'])} | {pct(mm['max_drawdown'])} | "
            f"{mm['sharpe']:.2f} | {pp(mm['excess_total'])} | {mm['trades']} | {mm['avg_holdings']:.2f} | "
            f"{pct(mm['avg_cash_weight'])} | {res.condition_summary['joint_pass']} |")
    if pre2021 is not None:
        pm = pre2021["result"].metrics
        add(f"| 剔除 2018-2020 疑似停牌填充（启发式 {pre2021['removed_rows']:,} 行） | "
            f"{pct(pm['total_return'])} | {pct(pm['annual_return'])} | {pct(pm['max_drawdown'])} | "
            f"{pm['sharpe']:.2f} | {pp(pm['excess_total'])} | {pm['trades']} | {pm['avg_holdings']:.2f} | "
            f"{pct(pm['avg_cash_weight'])} | {pre2021['result'].condition_summary['joint_pass']} |")
    add("")
    if args.fix_report and not args.stale_fix_report:
        add("### 5.1 2018-2020 估值未做停牌核对的影响")
        add("")
        add("- 事实：活跃股估值 2018-01-02~2020-12-31 共 **2,532,472 行 / 3,929 只**未做停牌核对（raw 库只有 2021-2026，未重抓 3 年 raw）。")
        add("- 识别口径（启发式，非实测）：同一只股票估值行与上一行 `close_price / pe_ttm / pb_mrq / total_market_cap` 四项完全相同，"
            "记为疑似停牌填充；2018-2020 共 **111,813 行 / 3,628 只**；作为对照，2021+ 已剔除的停牌填充行中 7,071/9,239（76.5%）满足该特征，"
            "而 2021+ 保留的真实交易日中也有 170,511 行满足该特征（真实平盘日），所以这是“疑似”而非逐日确认。")
        add("- 对 5 年分位的影响（直接按规则卡 `compute_valuation_condition` 口径重算 18 个复核日）："
            "有效“股票×复核日”N=54,045；估值条件通过数 33,115 → 33,098（净 -17）；"
            "通过→不通过 82 个（0.15%），不通过→通过 65 个（0.12%）；"
            "min(PE 分位, PB 分位) 平均绝对变化 0.18pp，最大 53.5pp（明细见 `docs/value_pre2021_stale_impact_v1.json`）。")
        if pre2021 is not None:
            pm = pre2021["result"].metrics
            add(f"- 对最终收益的影响（敏感性，内存剔除 111,813 行后重跑同一引擎）：总收益 "
                f"{pct(m['total_return'])} → {pct(pm['total_return'])}（{pp(pm['total_return'] - m['total_return'])}），"
                f"最大回撤 {pct(m['max_drawdown'])} → {pct(pm['max_drawdown'])}，"
                f"夏普 {m['sharpe']:.2f} → {pm['sharpe']:.2f}，成交 {m['trades']} → {pm['trades']} 笔。")
        add("- 结论边界：以上是“疑似填充全剔”的启发式上界，不是逐日停牌核对；不重抓 raw 3 年就无法给出逐日确认值。"
            "该影响在方向上可能高估（会把真实平盘日也剔掉），量级上很小（见上），但严格数值查不到。")
    elif args.stale_fix_report:
        add("### 5.1 2018-2020 真实停牌清洗与 5 年分位影响")
        add("")
        clean_path = ROOT / "data" / "reports" / "value_clean_2018_2020_report.json"
        impact_path = ROOT / "docs" / "value_pre2021_clean_impact_v1.json"
        if clean_path.exists():
            cr = json.loads(clean_path.read_text(encoding="utf-8"))
            add(f"- 2018-2020 raw：新库 `data/raw_2018_2020.db`，{cr.get('raw_2018_2020_meta', {}).get('raw_2018_2020_rows', '查不到')} 行；"
                f"按真实 raw 停牌日清洗：剔除 **{cr.get('removed_table_total_rows_2018_2020', 0):,} 行 / "
                f"{cr.get('removed_table_total_stocks_2018_2020', 0)} 只**，剩余 2018-2020 估值 "
                f"{cr.get('pre2021_remaining_rows', 0):,} 行 / {cr.get('pre2021_remaining_stocks', 0)} 只；"
                f"raw 查不到股票 {cr.get('unavailable_stocks_count', 0)} 只 / 估值 "
                f"{cr.get('unavailable_valuation_rows_2018_2020', 0)} 行，影响复核日 "
                f"{len(cr.get('affected_review_dates') or [])} 个。")
        if impact_path.exists():
            ir = json.loads(impact_path.read_text(encoding="utf-8"))
            add(f"- 5 年分位重算（18 个复核日，规则卡 `compute_valuation_condition` 口径）："
                f"清洗前有效“股票×复核日”N={ir.get('pairs_before', 0):,}，清洗后 N={ir.get('pairs_after', 0):,}；"
                f"估值条件通过 {ir.get('pass_before', 0):,} → {ir.get('pass_after', 0):,}"
                f"（{ir.get('pass_delta', 0):+d}）；通过→不通过 {ir.get('flip_pass_to_fail', 0)} 个、"
                f"不通过→通过 {ir.get('flip_fail_to_pass', 0)} 个、清洗后变为缺失 {ir.get('became_missing', 0)} 个；"
                f"min(PE,PB) 分位平均绝对变化 {ir.get('avg_abs_delta_min_pct', 0) * 100:.2f}pp。"
                f"明细见 `docs/value_pre2021_clean_impact_v1.json`。")
        add("- 口径：2018-2020 估值行若日期不在该股真实 raw 交易日中，判为停牌日填充并剔除；raw 查不到的股票保留原行并标查不到，不估算。")
    add("")
    add("---")
    add("")
    add("## 6. 缺口与未验证项")
    add("")
    if args.stale_fix_report:
        add("1. 2018-2020 已补抓真实 raw 并按停牌日清洗；raw 查不到/未上市与清洗明细见 `docs/value_full_market_stale_fix_v1.md`。2021-01-04 起估值仍按 raw 交易日剔除停牌填充。")
    else:
        add("1. 2018-2020 估值未重抓 raw（raw 库只有 2021-2026），这段停牌填充未逐日核对，只保留并标未核对；2021-01-04 起已按 raw 交易日剔除停牌填充。影响量化见 5.1。")
    add("2. 活跃股公司行为 partial/unverifiable 逐只见 `docs/value_active5222_coverage_v1.csv` 与 `docs/value_active5222_coverage_v1.md`；退市股公司行为 216/216 有结论（无 partial/unverifiable）。")
    add("3. 公告日抽样不一致：活跃股 2 例（001257/301513 的 2025 年报，F10 比巨潮早约 1 个月，但都早于 2026-04-28，不影响 2026-05 及之后复核日）；退市股 2 例（600247/600634 的 2019 年报，均在 2021 年前，不影响 2021-2026）。抽样缺失为晚上市/标题差异自然缺。")
    add("4. 全市场主结果 N=5,438（>=30，可用于研究）；退市/ST 子样本、3 年滚动窗口数（N=3）等 N<30 的统计不可用于调参；本报告所有统计均打印 N。")
    add("5. 审计非标/违规担保占款未采集未建模；逻辑破坏按规则卡回测不建模；基准 H00985 含北交所、组合不含。")
    add("6. 数据为免费源（腾讯/新浪、东财 F10、巨潮）；查不到的逐只标查不到，未估算回填。")
    if args.fix_report:
        add("7. 已知残余数据缺口（修复版）：活跃股公司行为 partial/unverifiable 仍逐只列在 `docs/value_active5222_coverage_v1.csv`；"
            "失败公告多数是 PDF 表格/公式/差异化分红/回购扣除/A+H 等格式无法按公告原文核对，已标 partial/unverifiable，不回填；"
            "调整/更正公告只对检索缓存覆盖到的股票生效，未全市场重搜巨潮（活跃股仅 676 只有检索缓存，其余按实施公告解析）；"
            "除权偏离 >15% 的 13 只已逐只定性（`docs/value_exrights_deviations_v1.csv`）：5 只数据错误已修，8 只为真实涨跌/涨跌停；"
            "002129 原定 2023-05-26 的除权事件已被 2023-05-20 调整公告撤销，改按 2023-06-16 新实施公告入账。"
            "敏感性“再剔除 partial”总收益见第 5 节；若要上线，仍需逐只复核这些 partial/unverifiable 股票。")
    else:
        add("7. 已知残余数据缺口：活跃股公司行为 partial 215 只 / unverifiable 11 只（逐只见 `docs/value_active5222_coverage_v1.md`）；更正公告未系统并入解析（例如 003041 的 2024-05-30 更正公告取消了 2023 年度 10 转 2，当前库仍按原实施公告记了转增 0.2）；另有 13 只已覆盖股票的除权偏离 >15% 未逐只定性（含差异化分红/回购扣除/更正/市场跳空）。这些可能使个别股票的送转或分红入账不准；敏感性“再剔除 partial”总收益 6.56%，但残余风险不能完全消除，若要上线需先逐只复核这些股票。")
    add("")
    add("## 7. 复现")
    add("")
    add("```bash")
    add("PYTHONPATH=src python3 scripts/collect_value_full.py --mode delisted --step all --workers 12")
    add("PYTHONPATH=src python3 scripts/collect_value_full.py --mode active --step all --workers 16")
    add("python3 scripts/make_value_coverage_report.py --mode delisted")
    add("python3 scripts/make_value_coverage_report.py --mode active")
    add("python3 scripts/merge_value_market_db.py")
    add("PYTHONPATH=src python3 scripts/run_value_backtest_full.py")
    add("PYTHONPATH=src python3 -m pytest -q")
    add("```")
    add("")
    if args.tests_json.exists():
        tests = json.loads(args.tests_json.read_text(encoding="utf-8"))
        add(f"全量测试：**{tests.get('passed')} passed, {tests.get('failed')} failed, {tests.get('skipped')} skipped，退出码 {tests.get('exit_code')}**；"
            f"变异验证：{tests.get('mutation', '')}")
    add("")
    add(f"运行耗时约 {elapsed:.1f}s；`data/value_market.db` 等运行期产物不入库。")
    add("")
    add("边界声明：未改规则卡、未改引擎/规则代码、未调参、未剔除退市股、未放宽口径；main 未动。")
    add("")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines), encoding="utf-8")
    print(f"[full] stocks={len(data.stocks)} total_return={pct(m['total_return'])} annual={pct(m['annual_return'])} "
          f"maxdd={pct(m['max_drawdown'])} sharpe={m['sharpe']:.2f} excess={pp(m['excess_total'])} "
          f"trades={m['trades']} elapsed={elapsed:.1f}s")
    print(f"[full] out={args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
