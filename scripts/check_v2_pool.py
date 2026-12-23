"""价投 v2 候选池只数体检（R2-22）：只看每个季末截面只数，不算任何收益/净值、不调门槛。

窗口：2018-01-01~2026-12-18 每个季末最后交易日 T，信号日 T-1。
输出：docs/v2_data/v2_pool_check.json（同时打印摘要）。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
from paper_trading import config as PC  # noqa: E402

from stockpassion.value_v2 import config as C  # noqa: E402
from stockpassion.value_v2 import rules  # noqa: E402
from stockpassion.value_v2.data import load_exclusions, next_trading_day  # noqa: E402

DEFAULT_DB = PC.VALUE_MARKET_DB_PATH
DEFAULT_INPUTS = PC.V2_INPUTS_DB_PATH
DEFAULT_EXCLUSIONS = ROOT / "v2_exclusions.csv"
DEFAULT_OUT = ROOT / "docs" / "v2_data" / "v2_pool_check.json"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--inputs-db", type=Path, default=DEFAULT_INPUTS)
    parser.add_argument("--exclusions", type=Path, default=DEFAULT_EXCLUSIONS)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    action_status = {
        r["code"]: r["status"]
        for r in conn.execute("SELECT code, status FROM corporate_action_status")
    }
    stocks = {
        r["code"]: {
            "code": r["code"], "list_date": r["list_date"], "delist_date": r["delist_date"],
            "status": r["status"], "is_financial": bool(r["is_financial"]),
            "industry": (r["industry"] or "").strip() or None,
            "action_status": action_status.get(r["code"]),
        }
        for r in conn.execute(
            "SELECT code, list_date, delist_date, status, is_financial, industry FROM stocks")
    }
    risk: dict[str, list[dict]] = {}
    for r in conn.execute("SELECT code, start_date, end_date, type FROM risk_status"):
        risk.setdefault(r["code"], []).append(
            {"start_date": r["start_date"], "end_date": r["end_date"], "type": r["type"]})
    reports: dict[str, list[dict]] = {}
    for r in conn.execute(
            "SELECT code, report_date, report_type, notice_date, effective_date, "
            "parent_net_profit, netcash_operate, total_assets, total_liabilities, "
            "total_parent_equity FROM financial_reports"):
        reports.setdefault(r["code"], []).append(dict(r))
    actions: dict[str, list[dict]] = {}
    for r in conn.execute(
            "SELECT code, ex_date, action_type, cash_per_share FROM corporate_actions"):
        actions.setdefault(r["code"], []).append(dict(r))

    calendar = [r[0] for r in conn.execute(
        "SELECT DISTINCT trade_date FROM valuation_daily "
        "WHERE trade_date BETWEEN '2018-01-01' AND ? ORDER BY trade_date", (C.WINDOW_END,))]
    # 季末最后交易日
    last_by_month: dict[tuple[int, int], str] = {}
    for d in calendar:
        if d < "2018-01-01":
            continue
        y, m = int(d[:4]), int(d[5:7])
        if m in (3, 6, 9, 12):
            last_by_month[(y, m)] = d
    quarter_ends = [last_by_month[k] for k in sorted(last_by_month)]
    signal_dates = []
    cal_idx = {d: i for i, d in enumerate(calendar)}
    for t in quarter_ends:
        i = cal_idx[t]
        if i > 0:
            signal_dates.append(calendar[i - 1])
    signal_dates = sorted(set(signal_dates))
    valuation: dict[str, dict[str, dict]] = {d: {} for d in signal_dates}
    if signal_dates:
        ph = ",".join("?" * len(signal_dates))
        for r in conn.execute(
                "SELECT code, trade_date, close_price, total_shares FROM valuation_daily "
                f"WHERE trade_date IN ({ph})", signal_dates):
            valuation[r["trade_date"]][r["code"]] = {
                "close_price": r["close_price"], "total_shares": r["total_shares"]}
    conn.close()

    iconn = sqlite3.connect(f"file:{args.inputs_db}?mode=ro", uri=True)
    iconn.row_factory = sqlite3.Row
    consolidation: dict[str, dict] = {}
    for r in iconn.execute("SELECT * FROM delist_consolidation"):
        eff = next_trading_day(calendar, r["announcement_date"]) if r["status"] == "entered" else None
        consolidation[r["code"]] = {
            "effective_date": eff, "delist_date": stocks.get(r["code"], {}).get("delist_date")}
    iconn.close()
    exclusions, _ = load_exclusions(args.exclusions)

    rows = []
    for t in quarter_ends:
        i = cal_idx[t]
        if i == 0:
            continue
        signal = calendar[i - 1]
        val_rows = valuation.get(signal, {})
        pool_items = []
        excluded: Counter = Counter()
        threshold_fail = Counter()
        for code, info in stocks.items():
            fund = rules.build_fundamentals(
                reports.get(code, []), actions.get(code, []), signal,
                action_status=info["action_status"])
            val = val_rows.get(code)
            close = rules.num(val.get("close_price")) if val else None
            shares = rules.num(val.get("total_shares")) if val else None
            fund = rules.attach_dividend_yield(fund, close, shares)
            elig = rules.check_eligibility(
                code=code, stock=info, signal_day=signal, valuation_row=val,
                fund=fund, risk_intervals=risk.get(code, []),
                consolidation_event=consolidation.get(code), exclusions=exclusions)
            if not elig["eligible"]:
                excluded[elig.get("reason") or "其他"] += 1
                continue
            hard = rules.hard_thresholds(fund, elig)
            for g in ("G1", "G2", "G3", "G4"):
                if not hard[g]:
                    threshold_fail[g] += 1
            pool_items.append({
                "code": code, "ep": elig["ep"], "bp": elig["bp"],
                "roe_ttm": fund.get("roe_ttm"),
                "cash_conversion": fund.get("cash_conversion"),
                "cum_profit": fund.get("cum_profit"),
                "debt_ratio": fund.get("debt_ratio"),
                "div_yield": fund.get("div_yield"),
                "div_years": fund.get("div_years"),
                "sustainability_score": fund.get("sustainability_score"),
                "list_date": info["list_date"], "hard": hard,
            })
        scored = rules.score_pool(pool_items)
        hard_pass = [it for it in scored if it["hard"]["hard_pass"]]
        ranked = rules.rank_candidates(hard_pass)
        entry = [it for it in ranked[:C.BUY_TOP_N] if it["score"] >= C.ENTRY_SCORE_MIN]
        rows.append({
            "trade_date": t, "signal_date": signal,
            "universe_n": len(stocks),
            "eligible_n": len(pool_items),
            "hard_pass_n": len(hard_pass),
            "score_ge_60_n": sum(1 for it in ranked if it["score"] >= C.ENTRY_SCORE_MIN),
            "buy_top30_n": len(entry),
            "threshold_fail": dict(threshold_fail),
            "excluded_top": excluded.most_common(6),
        })
    doc = {
        "scope": "R2-22 候选池只数体检（2018-01-01~2026-12-18 季末截面；只看只数，不算收益/净值，不调门槛）",
        "universe_total": len(stocks),
        "exclusions_n": len(exclusions),
        "signal_note": "2018-2020 财务表最早报告期为 2018-06-30，3 年完整年度要求可能使早期截面为 0；如实打印",
        "rows": rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{'T':<12}{'signal':<12}{'eligible':>9}{'hard':>6}{'S>=60':>7}{'top30':>7}  G1/G2/G3/G4 fail")
    for r in rows:
        tf = r["threshold_fail"]
        print(f"{r['trade_date']:<12}{r['signal_date']:<12}{r['eligible_n']:>9}{r['hard_pass_n']:>6}"
              f"{r['score_ge_60_n']:>7}{r['buy_top30_n']:>7}  "
              f"{tf.get('G1',0)}/{tf.get('G2',0)}/{tf.get('G3',0)}/{tf.get('G4',0)}")
    print(f"[pool] N_rows={len(rows)} out={args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
