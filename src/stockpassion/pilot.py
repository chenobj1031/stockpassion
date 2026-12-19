"""Stage A 试跑：固定名单抓取、校验、幂等核对与交叉核对。

停止条件（事先写死）：
* 失败只数 > ``max_failures``（默认 2，即 >5% 的 50 只）→ 中止剩余抓取；
* 总耗时 > ``max_total_seconds``（默认 300 秒）→ 中止；
* 抓取器抛出 ``RateLimitAbort``（累计限流达阈值）→ 立即中止。

交叉核对口径（事先写死）：
* 日期序列必须完全一致；
* 成交量差 ≤ 100 股（腾讯按整手取整，1 手 = 100 股）；
* 价格相对差 ≤ 0.05%（Stage 0 实测两源最大差异约 0.005%，留 10 倍余量）。
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from stockpassion import db
from stockpassion.calendar import CalendarCoverageError, TradingCalendar
from stockpassion.models import ADJUST_RAW, BarValidationError, DailyBar
from stockpassion.symbols import normalize_code
from stockpassion.throttle import FetchStats, RateLimitAbort
from stockpassion.universe import BOARDS

PRICE_REL_TOL = 0.0005  # 0.05%
VOLUME_ABS_TOL = 100  # 股（1 手）
DEFAULT_MAX_FAILURES = 2
DEFAULT_MAX_TOTAL_SECONDS = 300.0
DEFAULT_CROSSCHECK_N = 5


class PilotListError(ValueError):
    """试跑名单文件格式异常。"""


@dataclass(frozen=True, slots=True)
class PilotStock:
    code: str
    symbol: str
    name: str
    board: str
    tier: str
    tier_label: str
    prefix: str
    mktcap_wan: float
    selection_hash: str
    probe_n: int


def load_pilot_list(path: str | Path) -> dict:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PilotListError(f"试跑名单读取失败: {exc}") from None
    if not isinstance(payload, dict):
        raise PilotListError("试跑名单顶层不是对象")
    return payload


def parse_pilot_stocks(payload: dict) -> list[PilotStock]:
    raw = payload.get("stocks")
    if not isinstance(raw, list) or not raw:
        raise PilotListError("试跑名单缺少非空的 stocks 数组")
    stocks: list[PilotStock] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise PilotListError(f"名单条目不是对象: {item!r}")
        try:
            code = normalize_code(item["code"])
            symbol = item["symbol"]
            name = item["name"]
            board = item["board"]
            tier = item["tier"]
            tier_label = item["tier_label"]
            prefix = item["prefix"]
            mktcap_wan = float(item["mktcap_wan"])
            selection_hash = item["selection_hash"]
            probe_n = int(item["probe_n"])
        except (KeyError, TypeError, ValueError) as exc:
            raise PilotListError(f"名单条目字段缺失或类型异常: {item!r} ({exc})") from None
        if code != item["code"]:
            raise PilotListError(f"代码未标准化: {item['code']!r} -> {code!r}")
        if board not in BOARDS:
            raise PilotListError(f"不支持的板块: {board!r}")
        if code in seen:
            raise PilotListError(f"名单出现重复代码: {code}")
        seen.add(code)
        stocks.append(
            PilotStock(
                code=code,
                symbol=symbol,
                name=name,
                board=board,
                tier=tier,
                tier_label=tier_label,
                prefix=prefix,
                mktcap_wan=mktcap_wan,
                selection_hash=selection_hash,
                probe_n=probe_n,
            )
        )
    return stocks


def pick_crosscheck(stocks: list[PilotStock], n: int = DEFAULT_CROSSCHECK_N) -> list[PilotStock]:
    """确定性地挑交叉核对样本：先每个板块各取哈希最小者，再按全局哈希补足。"""
    if n <= 0 or not stocks:
        return []
    ordered = sorted(
        stocks,
        key=lambda s: (hashlib.sha256(f"crosscheck|{s.code}".encode()).hexdigest(), s.code),
    )
    picked: list[PilotStock] = []
    for board in BOARDS:
        for stock in ordered:
            if stock.board == board and stock not in picked:
                picked.append(stock)
                break
    for stock in ordered:
        if len(picked) >= n:
            break
        if stock not in picked:
            picked.append(stock)
    return picked[: min(n, len(stocks))]


def compare_bars(primary: list[DailyBar], other: list[DailyBar]) -> dict:
    """比较主源与校验源的日线序列。"""
    primary_dates = [bar.trade_date for bar in primary]
    other_dates = [bar.trade_date for bar in other]
    dates_equal = primary_dates == other_dates
    primary_map = {bar.trade_date: bar for bar in primary}
    other_map = {bar.trade_date: bar for bar in other}
    common = sorted(set(primary_map) & set(other_map))

    max_price_rel = 0.0
    max_volume_diff = 0
    for day in common:
        left = primary_map[day]
        right = other_map[day]
        for field in ("open", "high", "low", "close"):
            base = abs(getattr(right, field))
            diff = abs(getattr(left, field) - getattr(right, field))
            rel = diff / base if base > 0 else float("inf")
            if rel > max_price_rel:
                max_price_rel = rel
        if left.volume is not None and right.volume is not None:
            max_volume_diff = max(max_volume_diff, abs(left.volume - right.volume))

    price_ok = max_price_rel <= PRICE_REL_TOL
    volume_ok = max_volume_diff <= VOLUME_ABS_TOL
    return {
        "dates_equal": dates_equal,
        "n_primary": len(primary),
        "n_other": len(other),
        "common_dates": len(common),
        "only_primary_dates": sorted(
            d.isoformat() for d in set(primary_map) - set(other_map))[:10],
        "only_other_dates": sorted(
            d.isoformat() for d in set(other_map) - set(primary_map))[:10],
        "max_price_rel_diff": max_price_rel,
        "max_volume_diff": max_volume_diff,
        "price_within_tolerance": price_ok,
        "volume_within_tolerance": volume_ok,
        "passed": bool(dates_equal and price_ok and volume_ok and common),
    }


def _stats_snapshot(stats: FetchStats | None) -> tuple[int, int, int]:
    if stats is None:
        return 0, 0, 0
    return stats.requests, stats.retries, stats.rate_limit_hits


def _delta(after: tuple[int, int, int], before: tuple[int, int, int]) -> tuple[int, int, int]:
    return after[0] - before[0], after[1] - before[1], after[2] - before[2]


def _stats_dict(stats: FetchStats | None) -> dict:
    if stats is None:
        return {
            "requests": 0,
            "retries": 0,
            "rate_limit_hits": 0,
            "transient_errors": 0,
            "sleep_seconds": 0.0,
        }
    return {
        "requests": stats.requests,
        "retries": stats.retries,
        "rate_limit_hits": stats.rate_limit_hits,
        "transient_errors": stats.transient_errors,
        "sleep_seconds": round(stats.sleep_seconds, 3),
    }


def _analyze_bars(
    bars: list[DailyBar],
    calendar: TradingCalendar,
    expected_dates: tuple[date, ...],
) -> dict:
    dates = [bar.trade_date for bar in bars]
    expected_set = set(expected_dates)
    actual_set = set(dates)
    out_of_calendar = 0
    for day in dates:
        try:
            if not calendar.is_trading_day(day):
                out_of_calendar += 1
        except CalendarCoverageError:
            out_of_calendar += 1
    ohlc_anomalies = 0
    for bar in bars:
        try:
            bar.validate()
        except BarValidationError:
            ohlc_anomalies += 1
    zero_volume = sum(1 for bar in bars if bar.volume == 0)
    expected_days = len(expected_dates)
    covered = len(actual_set & expected_set)
    return {
        "n": len(bars),
        "first_date": dates[0].isoformat() if dates else None,
        "last_date": dates[-1].isoformat() if dates else None,
        "expected_days": expected_days,
        "missing_days": len(expected_set - actual_set),
        "coverage": round(covered / expected_days, 6) if expected_days else 0.0,
        "out_of_calendar_days": out_of_calendar,
        "ohlc_anomalies": ohlc_anomalies,
        "zero_volume_bars": zero_volume,
    }


def fetch_and_store(
    conn,
    source,
    code: str,
    start: date,
    end: date,
    *,
    adjust: str = ADJUST_RAW,
) -> list[DailyBar]:
    """抓取并落库（P0-1：默认且只允许 raw 真值）。"""
    if adjust != ADJUST_RAW:
        raise ValueError(
            f"新链路只写 raw，禁止 adjust={adjust!r}（{code}）")
    bars = source.fetch_bars(code, start, end, adjust=ADJUST_RAW)
    for bar in bars:
        if bar.adjust != ADJUST_RAW:
            raise ValueError(
                f"源返回非 raw 日线: {bar.code} {bar.trade_date} adjust={bar.adjust!r}")
    db.upsert_bars(conn, bars)
    return bars


def run_pilot(
    stocks: list[PilotStock],
    *,
    source,
    tencent_source,
    calendar: TradingCalendar,
    db_path: str | Path,
    start: date,
    end: date,
    adjust: str = ADJUST_RAW,
    stats: FetchStats | None = None,
    crosscheck_stats: FetchStats | None = None,
    report_path: str | Path | None = None,
    crosscheck_n: int = DEFAULT_CROSSCHECK_N,
    max_failures: int = DEFAULT_MAX_FAILURES,
    max_total_seconds: float = DEFAULT_MAX_TOTAL_SECONDS,
    metadata: dict | None = None,
    on_progress=None,
) -> dict:
    """跑完固定名单并返回报告字典（同时可写入 JSON）。默认且只允许 raw。"""
    if not stocks:
        raise ValueError("试跑名单为空")
    if start > end:
        raise ValueError(f"start({start}) 晚于 end({end})")
    if adjust != ADJUST_RAW:
        raise ValueError(f"新链路只写 raw，禁止 adjust={adjust!r}")

    expected_dates = calendar.trading_days(start, end)
    expected_days = len(expected_dates)
    conn = db.connect(db_path)
    db.init_db(conn)
    db.save_trading_days(conn, calendar)

    results: list[dict] = []
    failures: list[dict] = []
    collected: list[DailyBar] = []
    bars_by_code: dict[str, list[DailyBar]] = {}
    attempted = 0
    ok_count = 0
    aborted: str | None = None
    run_start = time.perf_counter()

    for stock in stocks:
        elapsed_total = time.perf_counter() - run_start
        if elapsed_total > max_total_seconds:
            aborted = f"耗时 {elapsed_total:.1f}s 超过阈值 {max_total_seconds:.0f}s"
            break

        attempted += 1
        before = _stats_snapshot(stats)
        t0 = time.perf_counter()
        try:
            bars = fetch_and_store(conn, source, stock.code, start, end)
        except RateLimitAbort as exc:
            elapsed = time.perf_counter() - t0
            after = _stats_snapshot(stats)
            requests, retries, rate_limits = _delta(after, before)
            record = {
                "code": stock.code,
                "name": stock.name,
                "board": stock.board,
                "tier": stock.tier_label,
                "prefix": stock.prefix,
                "mktcap_wan": stock.mktcap_wan,
                "status": "failed",
                "n": 0,
                "first_date": None,
                "last_date": None,
                "expected_days": expected_days,
                "missing_days": expected_days,
                "coverage": 0.0,
                "out_of_calendar_days": 0,
                "ohlc_anomalies": 0,
                "zero_volume_bars": 0,
                "elapsed_s": round(elapsed, 4),
                "requests": requests,
                "retries": retries,
                "rate_limit_hits": rate_limits,
                "error": str(exc),
            }
            results.append(record)
            failures.append(record)
            aborted = f"限流中止: {exc}"
            if on_progress:
                on_progress(record)
            break
        except Exception as exc:  # 单只失败先记录，再判断是否触发停止条件
            elapsed = time.perf_counter() - t0
            after = _stats_snapshot(stats)
            requests, retries, rate_limits = _delta(after, before)
            record = {
                "code": stock.code,
                "name": stock.name,
                "board": stock.board,
                "tier": stock.tier_label,
                "prefix": stock.prefix,
                "mktcap_wan": stock.mktcap_wan,
                "status": "failed",
                "n": 0,
                "first_date": None,
                "last_date": None,
                "expected_days": expected_days,
                "missing_days": expected_days,
                "coverage": 0.0,
                "out_of_calendar_days": 0,
                "ohlc_anomalies": 0,
                "zero_volume_bars": 0,
                "elapsed_s": round(elapsed, 4),
                "requests": requests,
                "retries": retries,
                "rate_limit_hits": rate_limits,
                "error": f"{type(exc).__name__}: {exc}",
            }
            results.append(record)
            failures.append(record)
            if on_progress:
                on_progress(record)
            if len(failures) > max_failures:
                aborted = (
                    f"失败 {len(failures)} 只，超过阈值 {max_failures} 只")
                break
            continue

        elapsed = time.perf_counter() - t0
        after = _stats_snapshot(stats)
        requests, retries, rate_limits = _delta(after, before)

        if not bars:
            record = {
                "code": stock.code,
                "name": stock.name,
                "board": stock.board,
                "tier": stock.tier_label,
                "prefix": stock.prefix,
                "mktcap_wan": stock.mktcap_wan,
                "status": "failed",
                "n": 0,
                "first_date": None,
                "last_date": None,
                "expected_days": expected_days,
                "missing_days": expected_days,
                "coverage": 0.0,
                "out_of_calendar_days": 0,
                "ohlc_anomalies": 0,
                "zero_volume_bars": 0,
                "elapsed_s": round(elapsed, 4),
                "requests": requests,
                "retries": retries,
                "rate_limit_hits": rate_limits,
                "error": "源返回空日线",
            }
            results.append(record)
            failures.append(record)
            if on_progress:
                on_progress(record)
            if len(failures) > max_failures:
                aborted = f"失败 {len(failures)} 只，超过阈值 {max_failures} 只"
                break
            continue

        analysis = _analyze_bars(bars, calendar, expected_dates)
        collected.extend(bars)
        bars_by_code[stock.code] = bars
        record = {
            "code": stock.code,
            "name": stock.name,
            "board": stock.board,
            "tier": stock.tier_label,
            "prefix": stock.prefix,
            "mktcap_wan": stock.mktcap_wan,
            "status": "ok",
            "n": analysis["n"],
            "first_date": analysis["first_date"],
            "last_date": analysis["last_date"],
            "expected_days": analysis["expected_days"],
            "missing_days": analysis["missing_days"],
            "coverage": analysis["coverage"],
            "out_of_calendar_days": analysis["out_of_calendar_days"],
            "ohlc_anomalies": analysis["ohlc_anomalies"],
            "zero_volume_bars": analysis["zero_volume_bars"],
            "elapsed_s": round(elapsed, 4),
            "requests": requests,
            "retries": retries,
            "rate_limit_hits": rate_limits,
            "error": None,
        }
        results.append(record)
        ok_count += 1
        if on_progress:
            on_progress(record)

    not_attempted = len(stocks) - attempted

    # 幂等核对：把本次抓到的行原样再写一遍，行数与内容指纹都不应变化
    before_count = db.count_bars(conn, adjust=adjust)
    before_digest = db.bars_digest(conn, adjust=adjust)
    if collected:
        db.upsert_bars(conn, collected)
    after_count = db.count_bars(conn, adjust=adjust)
    after_digest = db.bars_digest(conn, adjust=adjust)
    idempotency = {
        "rows_replayed": len(collected),
        "count_before": before_count,
        "count_after": after_count,
        "digest_before": before_digest,
        "digest_after": after_digest,
        "passed": before_count == after_count and before_digest == after_digest,
    }

    # 交叉核对：只对成功抓到的票，按确定性规则挑 5 只
    stock_map = {stock.code: stock for stock in stocks}
    ok_codes = [r["code"] for r in results if r["status"] == "ok"]
    crosscheck_stocks = pick_crosscheck(
        [stock_map[code] for code in ok_codes], crosscheck_n)
    crosscheck_records: list[dict] = []
    crosscheck_abort: str | None = None
    for stock in crosscheck_stocks:
        if crosscheck_abort:
            break
        before_x = _stats_snapshot(crosscheck_stats)
        try:
            other = tencent_source.fetch_bars(stock.code, start, end, adjust=adjust)
        except RateLimitAbort as exc:
            crosscheck_abort = str(exc)
            crosscheck_records.append(
                {"code": stock.code, "name": stock.name, "board": stock.board,
                 "passed": False, "error": str(exc)}
            )
            break
        except Exception as exc:
            crosscheck_records.append(
                {"code": stock.code, "name": stock.name, "board": stock.board,
                 "passed": False, "error": f"{type(exc).__name__}: {exc}"}
            )
            continue
        after_x = _stats_snapshot(crosscheck_stats)
        x_requests, x_retries, x_rate_limits = _delta(after_x, before_x)
        comparison = compare_bars(bars_by_code[stock.code], other)
        crosscheck_records.append(
            {
                "code": stock.code,
                "name": stock.name,
                "board": stock.board,
                "passed": comparison["passed"],
                "dates_equal": comparison["dates_equal"],
                "n_primary": comparison["n_primary"],
                "n_other": comparison["n_other"],
                "common_dates": comparison["common_dates"],
                "max_price_rel_diff": comparison["max_price_rel_diff"],
                "max_volume_diff": comparison["max_volume_diff"],
                "price_within_tolerance": comparison["price_within_tolerance"],
                "volume_within_tolerance": comparison["volume_within_tolerance"],
                "only_primary_dates": comparison["only_primary_dates"],
                "only_other_dates": comparison["only_other_dates"],
                "requests": x_requests,
                "retries": x_retries,
                "rate_limit_hits": x_rate_limits,
                "error": None,
            }
        )

    total_elapsed = time.perf_counter() - run_start
    if aborted is None and total_elapsed > max_total_seconds:
        aborted = f"总耗时 {total_elapsed:.1f}s 超过阈值 {max_total_seconds:.0f}s"

    ok_results = [r for r in results if r["status"] == "ok"]
    partial = [
        r for r in ok_results
        if r["missing_days"] > 0 or r["out_of_calendar_days"] > 0
    ]
    summary = {
        "planned": len(stocks),
        "attempted": attempted,
        "ok": ok_count,
        "failed": len(failures),
        "not_attempted": not_attempted,
        "expected_trading_days": expected_days,
        "rows_fetched": len(collected),
        "rows_written_initial": len(collected),
        "db_rows_total": db.count_bars(conn),
        "db_rows_adjust": db.count_bars(conn, adjust=adjust),
        "full_coverage_stocks": len(ok_results) - len(partial),
        "partial_coverage_stocks": len(partial),
        "ohlc_anomalies": sum(r["ohlc_anomalies"] for r in ok_results),
        "out_of_calendar_days": sum(r["out_of_calendar_days"] for r in ok_results),
        "zero_volume_bars": sum(r["zero_volume_bars"] for r in ok_results),
        "total_elapsed_s": round(total_elapsed, 3),
        "avg_per_stock_s": round(total_elapsed / attempted, 4) if attempted else 0.0,
        "avg_fetch_s": round(
            sum(r["elapsed_s"] for r in results) / attempted, 4) if attempted else 0.0,
        "requests": sum(r["requests"] for r in results),
        "retries": sum(r["retries"] for r in results),
        "rate_limit_hits": sum(r["rate_limit_hits"] for r in results),
        "aborted": aborted,
    }

    crosscheck_all_passed = bool(crosscheck_records) and all(
        record["passed"] for record in crosscheck_records)
    report = {
        "version": 1,
        "stage": "A",
        "run_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "window": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "adjust": adjust,
        },
        "thresholds": {
            "max_failures": max_failures,
            "max_total_seconds": max_total_seconds,
            "crosscheck_n": crosscheck_n,
            "price_rel_tol": PRICE_REL_TOL,
            "volume_abs_tol": VOLUME_ABS_TOL,
        },
        "meta": metadata or {},
        "summary": summary,
        "results": results,
        "failures": failures,
        "coverage_below_full": [
            {
                "code": r["code"],
                "name": r["name"],
                "n": r["n"],
                "expected_days": r["expected_days"],
                "missing_days": r["missing_days"],
                "coverage": r["coverage"],
            }
            for r in partial
        ],
        "idempotency": idempotency,
        "crosscheck": {
            "all_passed": crosscheck_all_passed,
            "aborted": crosscheck_abort,
            "stats": _stats_dict(crosscheck_stats),
            "items": crosscheck_records,
        },
        "fetch_stats": _stats_dict(stats),
        "board_counts": dict(Counter(r["board"] for r in ok_results)),
    }

    if report_path is not None:
        target = Path(report_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    conn.close()
    return report
