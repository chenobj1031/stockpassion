"""抓取全 A 股票池快照（新浪列表接口），落盘为 CSV + 元数据 JSON。

用法：
    python scripts/fetch_universe_snapshot.py

产物：
    pilot/universe_snapshot_<YYYYMMDD>.csv
    pilot/universe_snapshot_<YYYYMMDD>.meta.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from stockpassion.http import NotFoundError  # noqa: E402
from stockpassion.throttle import (  # noqa: E402
    FetchFailedError,
    RateLimitAbort,
    RateLimitError,
    ThrottledFetcher,
)
from stockpassion.universe import (  # noqa: E402
    SINA_COUNT_URL,
    SINA_LIST_URL,
    UniverseError,
    board_counts,
    fetch_universe,
    save_snapshot,
)

DEFAULT_OUT_DIR = Path(__file__).resolve().parents[1] / "pilot"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--interval", type=float, default=0.2)
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--max-rate-limit-hits", type=int, default=3)
    args = parser.parse_args()

    fetcher = ThrottledFetcher(
        min_interval=args.interval,
        max_retries=args.max_retries,
        backoff_base=2.0,
        max_rate_limit_hits=args.max_rate_limit_hits,
        headers={"Referer": "https://finance.sina.com.cn/"},
    )
    started = time.perf_counter()
    try:
        entries = fetch_universe(fetcher)
    except (RateLimitAbort, RateLimitError, FetchFailedError, NotFoundError, UniverseError) as exc:
        print(f"抓取股票池失败，已停止：{exc}")
        print(f"请求统计：{fetcher.stats}")
        return 2
    elapsed = time.perf_counter() - started

    now = datetime.now().astimezone()
    stamp = now.strftime("%Y%m%d")
    out_dir = args.out_dir
    csv_path = out_dir / f"universe_snapshot_{stamp}.csv"
    meta_path = out_dir / f"universe_snapshot_{stamp}.meta.json"
    save_snapshot(entries, csv_path)

    meta = {
        "version": 1,
        "source": {
            "name": "sina_market_center",
            "list_url": SINA_LIST_URL,
            "count_url": SINA_COUNT_URL,
        },
        "fetched_at": now.isoformat(timespec="seconds"),
        "count": len(entries),
        "board_counts": board_counts(entries),
        "elapsed_s": round(elapsed, 3),
        "fetch_stats": {
            "requests": fetcher.stats.requests,
            "retries": fetcher.stats.retries,
            "rate_limit_hits": fetcher.stats.rate_limit_hits,
            "transient_errors": fetcher.stats.transient_errors,
            "sleep_seconds": round(fetcher.stats.sleep_seconds, 3),
        },
        "notes": [
            "mktcap_wan 为源字段 mktcap 原值，单位：万元，未做换算",
            "快照为抓取时刻的行情列表，市值随行情变动，复现选样请使用本快照文件",
        ],
    }
    meta_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"股票池快照 N={len(entries)} 板块分布={meta['board_counts']}")
    print(
        f"耗时 {elapsed:.1f}s 请求 {fetcher.stats.requests} 次 "
        f"重试 {fetcher.stats.retries} 次 限流 {fetcher.stats.rate_limit_hits} 次")
    print(f"已写入 {csv_path}")
    print(f"已写入 {meta_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
