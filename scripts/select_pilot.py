"""按写死的分层规则从快照里选出 50 只试跑名单（含探测跳过记录）。

用法：
    python scripts/select_pilot.py

输入：pilot/universe_snapshot_<YYYYMMDD>.csv（默认取最新一份）
输出：pilot/pilot_50.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from stockpassion.sources import ths  # noqa: E402
from stockpassion.throttle import (  # noqa: E402
    FetchFailedError,
    RateLimitAbort,
    RateLimitError,
    ThrottledFetcher,
)
from stockpassion.universe import (  # noqa: E402
    DEFAULT_QUOTAS,
    DEFAULT_SEED,
    SelectionAborted,
    SelectionError,
    UniverseError,
    load_snapshot,
    select_pilot,
    summarize_selection,
)

ROOT = Path(__file__).resolve().parents[1]
PILOT_DIR = ROOT / "pilot"


def _latest_snapshot() -> Path:
    candidates = sorted(PILOT_DIR.glob("universe_snapshot_*.csv"))
    if not candidates:
        raise SystemExit(f"找不到股票池快照，请先运行 scripts/fetch_universe_snapshot.py（目录 {PILOT_DIR}）")
    return candidates[-1]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=PILOT_DIR / "pilot_50.json")
    parser.add_argument("--seed", default=DEFAULT_SEED)
    parser.add_argument("--start", type=date.fromisoformat, default=date(2024, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2024, 12, 31))
    parser.add_argument("--adjust", default="forward")
    parser.add_argument("--interval", type=float, default=0.3)
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--max-rate-limit-hits", type=int, default=3)
    parser.add_argument("--max-skips", type=int, default=30)
    parser.add_argument("--max-consecutive-skips", type=int, default=20)
    args = parser.parse_args()

    snapshot_path = args.snapshot or _latest_snapshot()
    try:
        universe = load_snapshot(snapshot_path)
    except (OSError, UniverseError) as exc:
        print(f"读取快照失败：{exc}")
        return 2

    meta_path = snapshot_path.with_suffix(".meta.json")
    snapshot_meta = (
        json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    )

    fetcher = ThrottledFetcher(
        min_interval=args.interval,
        max_retries=args.max_retries,
        backoff_base=2.0,
        max_rate_limit_hits=args.max_rate_limit_hits,
        headers={"Referer": "https://stockpage.10jqka.com.cn/"},
    )
    source = ths.ThsDailyBarSource(fetcher=fetcher)

    def probe(entry):
        return source.fetch_bars(entry.code, args.start, args.end, adjust=args.adjust)

    started = time.perf_counter()
    try:
        result = select_pilot(
            universe,
            probe,
            seed=args.seed,
            quotas=DEFAULT_QUOTAS,
            max_skips=args.max_skips,
            max_consecutive_skips=args.max_consecutive_skips,
        )
    except RateLimitAbort as exc:
        print(f"选样被限流中止：{exc}")
        print(f"请求统计：{fetcher.stats}")
        return 2
    except (RateLimitError, FetchFailedError) as exc:
        print(f"选样抓取失败：{exc}")
        print(f"请求统计：{fetcher.stats}")
        return 2
    except (SelectionError, SelectionAborted, UniverseError) as exc:
        print(f"选样失败：{exc}")
        print(f"请求统计：{fetcher.stats}")
        return 2
    elapsed = time.perf_counter() - started

    summary = summarize_selection(result.stocks)
    payload = {
        "version": 1,
        "stage": "A",
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "seed": args.seed,
        "rules": {
            "universe": "新浪行情列表快照内全部 A 股，剔除北交所（Stage 0 未支持）",
            "strata": "板块（沪主板/深主板/创业板/科创板）× 板块内市值三等分档（低/中/高）",
            "tier_split": "板块内按 (mktcap_wan, symbol) 升序后按索引 [0,n//3) / [n//3,2n//3) / [2n//3,n) 切三档",
            "order": '层内按 sha256("<seed>|<symbol>") 十六进制升序',
            "prefix_diversity": "层内取候选时优先取该板块尚未出现过的 3 位前缀中哈希最小者，否则取哈希最小者",
            "eligibility": "按顺序逐只探测 2024 年日线，非空且可解析才合格；空数据或来源数据异常记入 skips 并写明原因",
            "quotas": DEFAULT_QUOTAS,
            "total": 50,
        },
        "snapshot": {
            "file": str(snapshot_path.relative_to(ROOT)) if snapshot_path.is_relative_to(ROOT) else str(snapshot_path),
            "meta": snapshot_meta,
        },
        "window": {
            "start": args.start.isoformat(),
            "end": args.end.isoformat(),
            "adjust": args.adjust,
        },
        "summary": summary,
        "selection_stats": {
            "probed": result.probed,
            "skipped": len(result.skips),
            "excluded_not_in_scope": result.excluded_not_in_scope,
            "elapsed_s": round(elapsed, 3),
            "fetch_stats": {
                "requests": fetcher.stats.requests,
                "retries": fetcher.stats.retries,
                "rate_limit_hits": fetcher.stats.rate_limit_hits,
                "transient_errors": fetcher.stats.transient_errors,
                "sleep_seconds": round(fetcher.stats.sleep_seconds, 3),
            },
        },
        "stocks": [stock.to_dict() for stock in result.stocks],
        "skips": result.skips,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"已选出 N={len(result.stocks)} 只（探测 {result.probed} 只，跳过 {len(result.skips)} 只）")
    print(f"板块分布：{summary['by_board']}")
    print(f"板块×市值档：{json.dumps(summary['by_board_tier'], ensure_ascii=False)}")
    print(f"板块×代码前缀：{json.dumps(summary['by_board_prefix'], ensure_ascii=False)}")
    if result.skips:
        print("跳过清单：")
        for skip in result.skips:
            print(f"  - {skip['code']} {skip['name']} ({skip['board']}/{skip['tier']}): {skip['reason']}")
    print(
        f"耗时 {elapsed:.1f}s 请求 {fetcher.stats.requests} 次 "
        f"重试 {fetcher.stats.retries} 次 限流 {fetcher.stats.rate_limit_hits} 次")
    print(f"已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
