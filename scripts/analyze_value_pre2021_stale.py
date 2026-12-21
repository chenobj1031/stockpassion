"""量化 2018-2020 估值未做停牌核对的影响（只读 data/value_full.db）。

口径（启发式，不是逐日停牌实测）：
* 2018-01-02~2020-12-31 的估值行，若 close_price/pe_ttm/pb_mrq/total_market_cap
  与同一只股票上一行四项完全相同，记为“疑似停牌填充”；
* 按规则卡 compute_valuation_condition 的 5 年窗口/分位口径，对 18 个复核日
  分别用“全部估值行”和“剔除疑似填充行”重算 PE/PB 分位与通过状态；
* 不写数据库、不改规则卡/引擎。
"""

from __future__ import annotations

import argparse
import bisect
import json
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RAW_DB = ROOT / "data" / "stockpassion.db"
DEFAULT_DB = ROOT / "data" / "value_full.db"


def add_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:
        return day.replace(year=day.year + years, day=28)


def eval_condition(rows, dates, signal, drop_stale):
    sig = date.fromisoformat(signal)
    ws = add_years(sig, -5)
    ms = add_years(sig, -3)
    i = bisect.bisect_left(dates, signal)
    if i >= len(dates) or dates[i] != signal:
        return None
    cur = rows[i]
    lo = bisect.bisect_left(dates, ws.isoformat())
    win = rows[lo:i + 1]
    if not win:
        return None
    if date.fromisoformat(win[0][0]) > ms + timedelta(days=15):
        return None
    pe_now, pb_now = cur[2], cur[3]
    if pe_now is None or pb_now is None or pe_now <= 0 or pb_now <= 0:
        return None
    if drop_stale:
        pe_hist, pb_hist = [], []
        prev = None
        for r in win:
            stale = (
                prev is not None and r[0] < "2021-01-04"
                and r[1] == prev[1] and r[2] == prev[2]
                and r[3] == prev[3] and r[4] == prev[4]
            )
            if not stale:
                if r[2] is not None and r[2] > 0:
                    pe_hist.append(r[2])
                if r[3] is not None and r[3] > 0:
                    pb_hist.append(r[3])
            prev = r
    else:
        pe_hist = [r[2] for r in win if r[2] is not None and r[2] > 0]
        pb_hist = [r[3] for r in win if r[3] is not None and r[3] > 0]
    if not pe_hist or not pb_hist:
        return None
    pe_pct = sum(1 for v in pe_hist if v <= pe_now) / len(pe_hist)
    pb_pct = sum(1 for v in pb_hist if v <= pb_now) / len(pb_hist)
    return pe_pct <= 0.30 or pb_pct <= 0.30, pe_pct, pb_pct


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--raw-db", type=Path, default=RAW_DB)
    args = parser.parse_args()

    cal_conn = sqlite3.connect(f"file:{args.raw_db}?mode=ro", uri=True)
    cal = [r[0] for r in cal_conn.execute("SELECT day FROM trading_days ORDER BY day")]
    cal_conn.close()
    seen: set[tuple[int, int]] = set()
    signals: list[str] = []
    for d in cal:
        if d < "2021-01-04" or d > "2026-12-18":
            continue
        dt = date.fromisoformat(d)
        if dt.month in (5, 9, 11) and (dt.year, dt.month) not in seen:
            seen.add((dt.year, dt.month))
            idx = cal.index(d)
            if idx > 0:
                signals.append(cal[idx - 1])

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    codes = [r[0] for r in conn.execute("SELECT code FROM stocks ORDER BY code")]
    pairs = pass_all = pass_filtered = flip_pf = flip_fp = 0
    stale_rows = stale_stocks = 0
    delta_sum = 0.0
    max_delta = 0.0
    examples = []
    for code in codes:
        rows = [tuple(r) for r in conn.execute(
            "SELECT trade_date, close_price, pe_ttm, pb_mrq, total_market_cap "
            "FROM valuation_daily WHERE code=? ORDER BY trade_date", (code,))]
        if not rows:
            continue
        dates = [r[0] for r in rows]
        st = 0
        prev = None
        for r in rows:
            if r[0] >= "2021-01-04":
                break
            if prev is not None and r[1:5] == prev[1:5]:
                st += 1
            prev = r
        if st:
            stale_rows += st
            stale_stocks += 1
        for sig in signals:
            a = eval_condition(rows, dates, sig, False)
            b = eval_condition(rows, dates, sig, True)
            if a is None or b is None:
                continue
            pairs += 1
            if a[0]:
                pass_all += 1
            if b[0]:
                pass_filtered += 1
            if a[0] and not b[0]:
                flip_pf += 1
            if not a[0] and b[0]:
                flip_fp += 1
            delta = abs(min(a[1], a[2]) - min(b[1], b[2]))
            delta_sum += delta
            if delta > max_delta:
                max_delta = delta
            if delta > 0.1 and len(examples) < 5:
                examples.append({
                    "code": code, "signal": sig,
                    "pe_pct_all": round(a[1], 4), "pb_pct_all": round(a[2], 4),
                    "pe_pct_filtered": round(b[1], 4), "pb_pct_filtered": round(b[2], 4),
                })
    conn.close()
    out = {
        "signals": len(signals),
        "pairs": pairs,
        "stale_rows_pre2021": stale_rows,
        "stale_stocks_pre2021": stale_stocks,
        "pass_all": pass_all,
        "pass_filtered": pass_filtered,
        "flip_pass_to_fail": flip_pf,
        "flip_fail_to_pass": flip_fp,
        "avg_abs_delta_min_pct": round(delta_sum / max(1, pairs), 6),
        "max_abs_delta_min_pct": round(max_delta, 6),
        "large_delta_examples": examples,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
