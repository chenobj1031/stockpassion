"""Stage A 试跑：读取固定名单，抓取 2024 全年日线落库并输出校验报告。

用法：
    python scripts/run_pilot.py --fresh

产物：
    data/pilot_a.db
    data/reports/stage_a_pilot_report.json
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from stockpassion.calendar import TradingCalendar  # noqa: E402
from stockpassion.pilot import (  # noqa: E402
    DEFAULT_CROSSCHECK_N,
    DEFAULT_MAX_FAILURES,
    DEFAULT_MAX_TOTAL_SECONDS,
    PilotListError,
    load_pilot_list,
    parse_pilot_stocks,
    run_pilot,
)
from stockpassion.sources import tencent, ths  # noqa: E402
from stockpassion.throttle import ThrottledFetcher  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pilot", type=Path, default=ROOT / "pilot" / "pilot_50.json")
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "pilot_a.db")
    parser.add_argument(
        "--report",
        type=Path,
        default=ROOT / "data" / "reports" / "stage_a_pilot_report.json",
    )
    parser.add_argument(
        "--calendar",
        type=Path,
        default=ROOT / "tests" / "fixtures" / "calendar_ths_1A0001_2023_2026.json",
    )
    parser.add_argument("--start", type=date.fromisoformat, default=date(2024, 1, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2024, 12, 31))
    parser.add_argument("--adjust", default="forward")
    parser.add_argument("--interval", type=float, default=0.3)
    parser.add_argument("--max-retries", type=int, default=2)
    parser.add_argument("--max-rate-limit-hits", type=int, default=3)
    parser.add_argument("--max-failures", type=int, default=DEFAULT_MAX_FAILURES)
    parser.add_argument("--max-total-seconds", type=float, default=DEFAULT_MAX_TOTAL_SECONDS)
    parser.add_argument("--crosscheck-n", type=int, default=DEFAULT_CROSSCHECK_N)
    parser.add_argument("--fresh", action="store_true", help="运行前删除已有试跑库")
    args = parser.parse_args()

    try:
        payload = load_pilot_list(args.pilot)
        stocks = parse_pilot_stocks(payload)
        calendar = TradingCalendar.from_json(args.calendar)
    except (PilotListError, OSError, ValueError) as exc:
        print(f"初始化失败：{exc}")
        return 2

    if args.fresh and args.db.exists():
        args.db.unlink()
        print(f"已删除旧库 {args.db}")

    ths_fetcher = ThrottledFetcher(
        min_interval=args.interval,
        max_retries=args.max_retries,
        backoff_base=2.0,
        max_rate_limit_hits=args.max_rate_limit_hits,
        headers={"Referer": "https://stockpage.10jqka.com.cn/"},
    )
    tencent_fetcher = ThrottledFetcher(
        min_interval=args.interval,
        max_retries=args.max_retries,
        backoff_base=2.0,
        max_rate_limit_hits=args.max_rate_limit_hits,
        headers={"Referer": "https://gu.qq.com/"},
    )
    source = ths.ThsDailyBarSource(fetcher=ths_fetcher)
    tencent_source = tencent.TencentDailyBarSource(fetcher=tencent_fetcher)

    print(
        f"Stage A 试跑：名单 {len(stocks)} 只，区间 {args.start} ~ {args.end}，"
        f"复权 {args.adjust}，库 {args.db}")
    print(
        f"阈值：失败>{args.max_failures}只 或 总耗时>{args.max_total_seconds:.0f}s "
        f"或 累计限流>={args.max_rate_limit_hits}次 即中止")

    def progress(record: dict) -> None:
        status = "OK " if record["status"] == "ok" else "FAIL"
        if record["status"] == "ok":
            print(
                f"  [{status}] {record['code']} {record['name']} "
                f"N={record['n']} 耗时={record['elapsed_s']:.2f}s",
                flush=True,
            )
        else:
            print(
                f"  [{status}] {record['code']} {record['name']} "
                f"错误={record['error']}",
                flush=True,
            )

    started = time.perf_counter()
    report = run_pilot(
        stocks,
        source=source,
        tencent_source=tencent_source,
        calendar=calendar,
        db_path=args.db,
        start=args.start,
        end=args.end,
        adjust=args.adjust,
        stats=ths_fetcher.stats,
        crosscheck_stats=tencent_fetcher.stats,
        report_path=args.report,
        crosscheck_n=args.crosscheck_n,
        max_failures=args.max_failures,
        max_total_seconds=args.max_total_seconds,
        metadata={
            "pilot_list": str(args.pilot.relative_to(ROOT)) if args.pilot.is_relative_to(ROOT) else str(args.pilot),
            "pilot_created_at": payload.get("created_at"),
            "seed": payload.get("seed"),
            "snapshot": payload.get("snapshot", {}).get("file"),
            "selection_skips": payload.get("skips", []),
            "calendar_file": str(args.calendar.relative_to(ROOT)) if args.calendar.is_relative_to(ROOT) else str(args.calendar),
        },
        on_progress=progress,
    )
    wall = time.perf_counter() - started

    summary = report["summary"]
    print("\n=== 汇总 ===")
    print(
        f"计划 {summary['planned']} 只 / 尝试 {summary['attempted']} 只 / "
        f"成功 {summary['ok']} 只 / 失败 {summary['failed']} 只 / "
        f"未尝试 {summary['not_attempted']} 只")
    print(f"落库行数 {summary['rows_fetched']}（库内总行数 {summary['db_rows_total']}）")
    print(
        f"总耗时 {summary['total_elapsed_s']:.2f}s 单只平均 {summary['avg_per_stock_s']:.3f}s "
        f"纯抓取平均 {summary['avg_fetch_s']:.3f}s")
    print(
        f"请求 {summary['requests']} 次 重试 {summary['retries']} 次 "
        f"限流 {summary['rate_limit_hits']} 次")
    print(
        f"交易日覆盖：完整 {summary['full_coverage_stocks']} 只 / "
        f"不完整 {summary['partial_coverage_stocks']} 只（应到 {summary['expected_trading_days']} 天）")
    print(
        f"OHLC 异常 {summary['ohlc_anomalies']} 天 / 非交易日 {summary['out_of_calendar_days']} 天 / "
        f"零成交量 {summary['zero_volume_bars']} 天")
    idem = report["idempotency"]
    print(
        f"幂等重写：{'通过' if idem['passed'] else '未通过'} "
        f"(行数 {idem['count_before']}->{idem['count_after']}, "
        f"指纹 {idem['digest_before'][:12]}->{idem['digest_after'][:12]})")
    print(f"交叉核对：{'全部通过' if report['crosscheck']['all_passed'] else '存在未通过'}（腾讯源）")
    for item in report["crosscheck"]["items"]:
        if item.get("error"):
            print(f"  - {item['code']} {item['name']}: 核对失败 {item['error']}")
        else:
            print(
                f"  - {item['code']} {item['name']} ({item['board']}): "
                f"日期一致={item['dates_equal']} N={item['n_primary']}/{item['n_other']} "
                f"价格最大相对差={item['max_price_rel_diff']:.6%} "
                f"成交量最大差={item['max_volume_diff']} 股 通过={item['passed']}")
    if report["coverage_below_full"]:
        print("覆盖不足清单：")
        for item in report["coverage_below_full"]:
            print(
                f"  - {item['code']} {item['name']}: N={item['n']}/{item['expected_days']} "
                f"缺 {item['missing_days']} 天（原因查不到）")
    if report["failures"]:
        print("失败清单：")
        for item in report["failures"]:
            print(f"  - {item['code']} {item['name']}: {item['error']}")
    if summary["aborted"]:
        print(f"已触发停止条件：{summary['aborted']}")
    print(f"\n报告已写入 {args.report}（脚本总耗时 {wall:.1f}s）")

    all_ok = (
        summary["aborted"] is None
        and summary["failed"] == 0
        and summary["not_attempted"] == 0
        and idem["passed"]
        and report["crosscheck"]["all_passed"]
    )
    return 0 if all_ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
