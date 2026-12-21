"""对比 2018-2020 真实停牌清洗前后 5 年估值分位（只读）。

输入：清洗前备份库、清洗后库；按规则卡 compute_valuation_condition 的 5 年窗口/
分位口径，对 18 个复核日（2021-2026 的 5/9/11 月首个交易日的前一交易日）重算。
"""

from __future__ import annotations

import argparse
import bisect
import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BEFORE = ROOT / "data" / "value_full_backup_before_2018_2020_clean.db"
DEFAULT_AFTER = ROOT / "data" / "value_full.db"
DEFAULT_OUT = ROOT / "docs" / "value_pre2021_clean_impact_v1.json"
STOCKPASSION_DB = ROOT / "data" / "stockpassion.db"


def add_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:
        return day.replace(year=day.year + years, day=28)


def review_signals() -> list[str]:
    conn = sqlite3.connect(f"file:{STOCKPASSION_DB}?mode=ro", uri=True)
    cal = [r[0] for r in conn.execute("SELECT day FROM trading_days ORDER BY day")]
    conn.close()
    seen: set[tuple[int, int]] = set()
    out: list[str] = []
    for d in cal:
        if d < "2021-01-04" or d > "2026-12-18":
            continue
        dt = date.fromisoformat(d)
        if dt.month in (5, 9, 11) and (dt.year, dt.month) not in seen:
            seen.add((dt.year, dt.month))
            idx = cal.index(d)
            if idx > 0:
                out.append(cal[idx - 1])
    return out


def eval_one(rows: list[tuple], dates: list[str], signal: str) -> dict | None:
    sig = date.fromisoformat(signal)
    i = bisect.bisect_left(dates, signal)
    if i >= len(dates) or dates[i] != signal:
        return None
    cur = rows[i]
    ws = add_years(sig, -5)
    ms = add_years(sig, -3)
    lo = bisect.bisect_left(dates, ws.isoformat())
    win = rows[lo:i + 1]
    if not win:
        return None
    first = date.fromisoformat(win[0][0])
    if first > ms + timedelta(days=15):
        return None
    pe_now, pb_now = cur[2], cur[3]
    if pe_now is None or pb_now is None or pe_now <= 0 or pb_now <= 0:
        return None
    pe_hist = [r[2] for r in win if r[2] is not None and r[2] > 0]
    pb_hist = [r[3] for r in win if r[3] is not None and r[3] > 0]
    if not pe_hist or not pb_hist:
        return None
    pe_pct = sum(1 for v in pe_hist if v <= pe_now) / len(pe_hist)
    pb_pct = sum(1 for v in pb_hist if v <= pb_now) / len(pb_hist)
    return {
        "pass": pe_pct <= 0.30 or pb_pct <= 0.30,
        "pe_pct": pe_pct, "pb_pct": pb_pct,
    }


def load_rows(db_path: Path) -> dict[str, list[tuple]]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    out: dict[str, list[tuple]] = {}
    for code, td, close, pe, pb, mcap in conn.execute(
            "SELECT code, trade_date, close_price, pe_ttm, pb_mrq, total_market_cap "
            "FROM valuation_daily ORDER BY code, trade_date"):
        out.setdefault(code, []).append((td, close, pe, pb, mcap))
    conn.close()
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--before-db", type=Path, default=DEFAULT_BEFORE)
    parser.add_argument("--after-db", type=Path, default=DEFAULT_AFTER)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    signals = review_signals()
    before = load_rows(args.before_db)
    after = load_rows(args.after_db)
    codes = sorted(set(before) | set(after))
    stats = {
        "signals": len(signals), "stocks": len(codes),
        "pairs_before": 0, "pairs_after": 0,
        "pass_before": 0, "pass_after": 0,
        "flip_pass_to_fail": 0, "flip_fail_to_pass": 0,
        "became_missing": 0, "became_valid": 0,
        "avg_abs_delta_min_pct": 0.0, "max_abs_delta_min_pct": 0.0,
        "examples_pass_to_fail": [], "examples_fail_to_pass": [],
        "became_missing_items": [],
    }
    delta_sum = 0.0
    both_valid = 0
    for code in codes:
        b_rows = before.get(code) or []
        a_rows = after.get(code) or []
        b_dates = [r[0] for r in b_rows]
        a_dates = [r[0] for r in a_rows]
        for sig in signals:
            eb = eval_one(b_rows, b_dates, sig) if b_rows else None
            ea = eval_one(a_rows, a_dates, sig) if a_rows else None
            if eb is not None:
                stats["pairs_before"] += 1
                if eb["pass"]:
                    stats["pass_before"] += 1
            if ea is not None:
                stats["pairs_after"] += 1
                if ea["pass"]:
                    stats["pass_after"] += 1
            if eb is not None and ea is None:
                stats["became_missing"] += 1
                stats["became_missing_items"].append({"code": code, "signal": sig})
            elif eb is None and ea is not None:
                stats["became_valid"] += 1
            elif eb is not None and ea is not None:
                both_valid += 1
                if eb["pass"] and not ea["pass"]:
                    stats["flip_pass_to_fail"] += 1
                    if len(stats["examples_pass_to_fail"]) < 10:
                        stats["examples_pass_to_fail"].append({
                            "code": code, "signal": sig,
                            "before_pe": round(eb["pe_pct"], 4), "before_pb": round(eb["pb_pct"], 4),
                            "after_pe": round(ea["pe_pct"], 4), "after_pb": round(ea["pb_pct"], 4),
                        })
                elif not eb["pass"] and ea["pass"]:
                    stats["flip_fail_to_pass"] += 1
                    if len(stats["examples_fail_to_pass"]) < 10:
                        stats["examples_fail_to_pass"].append({
                            "code": code, "signal": sig,
                            "before_pe": round(eb["pe_pct"], 4), "before_pb": round(eb["pb_pct"], 4),
                            "after_pe": round(ea["pe_pct"], 4), "after_pb": round(ea["pb_pct"], 4),
                        })
                delta = abs(min(eb["pe_pct"], eb["pb_pct"]) - min(ea["pe_pct"], ea["pb_pct"]))
                delta_sum += delta
                stats["max_abs_delta_min_pct"] = max(stats["max_abs_delta_min_pct"], delta)
    stats["both_valid"] = both_valid
    stats["avg_abs_delta_min_pct"] = round(delta_sum / max(1, both_valid), 6)
    stats["max_abs_delta_min_pct"] = round(stats["max_abs_delta_min_pct"], 6)
    stats["pass_delta"] = stats["pass_after"] - stats["pass_before"]
    missing_items = stats.get("became_missing_items") or []
    stats["became_missing_stocks"] = sorted({x["code"] for x in missing_items})
    stats["became_missing_stock_count"] = len(stats["became_missing_stocks"])
    by_signal: dict[str, int] = {}
    for x in missing_items:
        by_signal[x["signal"]] = by_signal.get(x["signal"], 0) + 1
    stats["became_missing_by_signal"] = by_signal
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in stats.items() if not k.startswith("examples_")},
                     ensure_ascii=False))
    print(f"out={args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
