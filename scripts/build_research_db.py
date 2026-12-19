"""搭建 50 只研究/回测输入库（独立库，不碰生产库）。

输入：
* ``pilot/actions_pilot50_20261219.json``：50 只试点名单、覆盖状态（covered/no_event）、
  巨潮公告整理出的公司行为；
* 同花顺 ``00/0.js`` 不复权全历史 raw（联网，一只票一次请求）；
* ``tests/fixtures/calendar_ths_1A0001_2023_2026.json`` 交易日历。

输出：``data/research_v1.db``（运行期产物，不入库）：
* ``bars``：50 只 2023-01-03 ~ 2026-12-18 的 raw 日线（不落不稳定换手率列）；
* ``corporate_actions``：155 条公司行为；
* ``corporate_action_coverage``：50 只（41 covered + 9 no_event，batch=pilot_50）；
* ``trading_days``：960 个交易日。

用法：
    python scripts/build_research_db.py --db data/research_v1.db
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stockpassion import db  # noqa: E402
from stockpassion.adjust import actions_from_records  # noqa: E402
from stockpassion.calendar import TradingCalendar  # noqa: E402
from stockpassion.models import ADJUST_RAW, CoverageEntry, RiskStatusEntry  # noqa: E402
from stockpassion.sources import ths  # noqa: E402
from stockpassion.throttle import ThrottledFetcher  # noqa: E402

DEFAULT_ACTIONS = ROOT / "pilot" / "actions_pilot50_20261219_v2.json"
DEFAULT_RISK = ROOT / "pilot" / "risk_status_20261219.json"
DEFAULT_CALENDAR = ROOT / "tests" / "fixtures" / "calendar_ths_1A0001_2023_2026.json"
DEFAULT_DB = ROOT / "data" / "research_v1.db"
START = date(2023, 1, 3)
END = date(2026, 12, 18)
THS_HEADERS = {"Referer": "https://stockpage.10jqka.com.cn/"}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--actions", type=Path, default=DEFAULT_ACTIONS)
    parser.add_argument("--risk", type=Path, default=DEFAULT_RISK)
    parser.add_argument("--calendar", type=Path, default=DEFAULT_CALENDAR)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--interval", type=float, default=0.05)
    parser.add_argument("--fresh", action="store_true")
    args = parser.parse_args()

    if args.fresh and args.db.exists():
        args.db.unlink()

    payload = json.loads(args.actions.read_text(encoding="utf-8"))
    stocks = payload["stocks"]
    codes = [item["code"] for item in stocks]
    if len(codes) != 50 or len(set(codes)) != 50:
        raise SystemExit(f"试点名单异常：N={len(codes)}，去重后 {len(set(codes))}")
    statuses = {item["status"] for item in stocks}
    if not statuses <= {"covered", "no_event"}:
        raise SystemExit(f"存在未覆盖状态，拒绝建研究库：{sorted(statuses)}")

    calendar = TradingCalendar.from_json(args.calendar)
    conn = db.connect(args.db)
    db.init_db(conn)
    db.save_trading_days(conn, calendar)
    db.ensure_uncollected(conn, codes, note="研究库 50 只试点")
    checked_on = date.fromisoformat(payload["collected_on"])
    db.upsert_coverage(conn, [
        CoverageEntry(
            code=item["code"], status=item["status"], batch="pilot_50",
            checked_on=checked_on, note=item.get("name"),
        )
        for item in stocks
    ])

    actions = []
    for item in stocks:
        actions.extend(actions_from_records(item.get("events", [])))
    db.upsert_corporate_actions(conn, actions)
    risk_payload = json.loads(args.risk.read_text(encoding="utf-8"))
    risk_entries = [
        RiskStatusEntry(
            code=item["code"],
            effective_date=date.fromisoformat(item["effective_date"]),
            is_st=bool(item["is_st"]),
            label=item.get("label"),
            reason=item.get("reason"),
            announcement_id=item.get("announcement_id"),
            announcement_url=item.get("announcement_url"),
            note=item.get("note"),
        )
        for item in risk_payload["entries"]
    ]
    db.upsert_risk_status(conn, risk_entries)

    thread_local = threading.local()
    fetchers: list[ThrottledFetcher] = []
    lock = threading.Lock()

    def get_fetcher() -> ThrottledFetcher:
        fetcher = getattr(thread_local, "fetcher", None)
        if fetcher is None:
            fetcher = ThrottledFetcher(
                min_interval=args.interval, max_retries=4, backoff_base=0.5,
                max_rate_limit_hits=5, headers=THS_HEADERS,
            )
            thread_local.fetcher = fetcher
            with lock:
                fetchers.append(fetcher)
        return fetcher

    def fetch_one(code: str):
        try:
            text = get_fetcher()(ths.full_history_url(code))
            bars = ths.parse_payload(
                text, code=code, adjust=ADJUST_RAW, date_from=START, date_to=END,
                include_turnover_rate=False)
            return code, bars, None
        except Exception as exc:  # 单只失败记录后继续
            return code, None, f"{type(exc).__name__}: {exc}"

    started = time.perf_counter()
    failed = []
    rows_written = 0
    per_code_rows: dict[str, int] = {}
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = {executor.submit(fetch_one, code): code for code in codes}
        for future in as_completed(futures):
            code, bars, error = future.result()
            if error is not None:
                failed.append((code, error))
                continue
            db.upsert_bars(conn, bars)
            rows_written += len(bars)
            per_code_rows[code] = len(bars)
    elapsed = time.perf_counter() - started

    raw_rows = db.count_bars(conn, adjust=ADJUST_RAW)
    raw_digest = db.bars_digest(conn, adjust=ADJUST_RAW)
    actions_digest = db.corporate_actions_digest(conn)
    risk_digest = db.risk_status_digest(conn)
    coverage_counts = {
        status: db.count_coverage(conn, status=status)
        for status in ("covered", "no_event", "uncollected", "unverifiable")
    }
    missing = [code for code in codes if per_code_rows.get(code, 0) == 0]
    print(f"[研究库] {args.db}")
    print(f"  股票 N={len(codes)}（covered={coverage_counts['covered']}，"
          f"no_event={coverage_counts['no_event']}）")
    print(f"  raw 行数={raw_rows}（本次写入 {rows_written}），"
          f"每只 min={min(per_code_rows.values()) if per_code_rows else 0} "
          f"max={max(per_code_rows.values()) if per_code_rows else 0}")
    print(f"  公司行为={len(actions)} 条，覆盖台账={coverage_counts}")
    print(f"  风险警示状态={len(risk_entries)} 条，指纹={risk_digest}")
    print(f"  失败={len(failed)}，空数据={len(missing)}，耗时={elapsed:.1f}s")
    print(f"  raw 指纹={raw_digest}")
    print(f"  actions 指纹={actions_digest}")
    if failed:
        for code, error in failed[:10]:
            print(f"  [失败] {code}: {error}")
    conn.close()
    return 0 if not failed and not missing and raw_rows > 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
