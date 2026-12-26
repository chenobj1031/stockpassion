#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日自动更新：查交易日历 → 抓当日日线+估值 → 写前备份 → 写库 → 失败判定 → 输出 JSON。

- --date 默认今天（YYYY-MM-DD）；非交易日退出码 0，报告/日志写明“非交易日”。
- 交易日历来源：paper_trading/trading_calendar_{year}.json（官方休市安排）；缺年份回退
  到库里 raw_bars 已存在的日期（历史证据）；仍查不到则非 0 退出，不猜。
- 复用 scripts/backfill_v2_20261222.py 的同花顺/腾讯/新浪日线适配器与东财估值适配器。
- 失败判定：日线抓取行数 < 活跃股 95%、原始缺失率 > 5%、估值缺失率 > 5%、
  库校验不一致（integrity/行数/重复），任一命中即非 0 退出并把原因写入日志与报告。
- 写库使用 INSERT OR REPLACE，重复执行幂等、不产生重复行。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import sqlite3
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
from paper_trading import config as PC  # noqa: E402
from stockpassion import judgment_gate as JG  # noqa: E402

import backfill_v2_20261222 as bf  # noqa: E402
from stockpassion import http as http_client  # noqa: E402
from stockpassion import index_daily  # noqa: E402
from stockpassion.models import ADJUST_RAW  # noqa: E402
from stockpassion.sources import tencent  # noqa: E402
from stockpassion.throttle import FetchFailedError, RateLimitAbort, RateLimitError  # noqa: E402
from stockpassion.value_poc import sources as em_sources  # noqa: E402

RAW_COVERAGE_MIN = 0.95
RAW_MISSING_RATE_MAX = 0.05
VALUATION_MISSING_RATE_MAX = 0.05
CROSS_CHECK_SINGLE_MAX = 0.005   # 同花顺 vs 东财估值 单只偏差阈值 0.5%
CROSS_CHECK_BATCH_MAX = 0.01     # 整批偏差率阈值 1%
# 批偏差率只在“同花顺确实是主力来源”时才有统计意义：同花顺行数占当日日线总行数 >= 50%
CROSS_CHECK_BATCH_MIN_THS_SHARE = 0.50
# 同花顺 403/429：每只最多有限退避重试 2 次（间隔 0.5s、1.0s 递增），仍失败才走回退源
THS_RETRY_MAX = 2
THS_RETRY_BACKOFF_BASE = 0.5
# 整轮同花顺限流响应累计预算：达到后本轮其余直接回退，避免被 403 拖住整晚
THS_RATE_LIMIT_BUDGET = 360
DISCLAIMER = PC.DISCLAIMER


def _calendar_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "paper_trading"


def resolve_trading_day(day: str, db_path: Path) -> dict[str, Any]:
    """返回 {is_trading_day: True/False/None, source: ...}；None 表示查不到。"""
    year = int(day[:4])
    cal_file = _calendar_dir() / f"trading_calendar_{year}.json"
    if cal_file.exists():
        doc = json.loads(cal_file.read_text(encoding="utf-8"))
        if any(x.get("date") == day for x in doc.get("trading_days", [])):
            return {"is_trading_day": True, "source": f"{cal_file.name}（官方交易日历）"}
        if any(x.get("date") == day for x in doc.get("non_trading_days", [])):
            return {"is_trading_day": False, "source": f"{cal_file.name}（官方交易日历）"}
    if db_path.exists():
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            n = conn.execute("SELECT COUNT(*) FROM raw_bars WHERE trade_date=?", (day,)).fetchone()[0]
            max_d = conn.execute("SELECT MAX(trade_date) FROM raw_bars").fetchone()[0]
            conn.close()
            if n > 0:
                return {"is_trading_day": True, "source": "库内 raw_bars 该日已有数据（历史交易日历证据）"}
            if max_d and day <= max_d:
                return {"is_trading_day": False, "source": "库内 raw_bars 该日无数据且不晚于库内最新日（历史交易日历证据）"}
        except sqlite3.Error:
            pass
    return {"is_trading_day": None, "source": f"查不到：无 {year} 年交易日历且库内无该日证据"}


class RunLogger:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lines: list[str] = []

    def log(self, msg: str) -> None:
        line = f"[{dt.datetime.now().isoformat(timespec='seconds')}] {msg}"
        self.lines.append(line)
        print(line, flush=True)

    def flush(self) -> None:
        self.path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")


def backup_db(db_path: Path, day: str, *, now: dt.datetime | None = None) -> Path:
    """写库前备份：文件名带时分秒，同一秒多次写入再用序号区分，绝不覆盖旧快照。"""
    day_key = day.replace("-", "")
    stamp = (now or dt.datetime.now()).strftime("%H%M%S")
    base_name = f"value_market_before_daily_{day_key}_{stamp}"
    backup = db_path.with_name(f"{base_name}.db")
    seq = 2
    while backup.exists():
        backup = db_path.with_name(f"{base_name}_{seq}.db")
        seq += 1
    tmp = backup.with_name(backup.name + ".tmp")
    shutil.copy2(db_path, tmp)
    tmp.replace(backup)
    return backup


def fetch_raw_for_day(code: str, day: str, fetcher: Any) -> dict[str, Any]:
    d = dt.date.fromisoformat(day)
    return bf.fetch_raw_one(code, d, d, fetcher)


class _ThsRateLimitBudget:
    """整轮共享的同花顺限流预算与计数（线程安全）。"""

    def __init__(self, max_hits: int):
        if max_hits < 1:
            raise ValueError("max_hits 至少为 1")
        self.max_hits = int(max_hits)
        self.hits = 0
        self.retries = 0
        self.skipped = 0
        self._lock = threading.Lock()

    def is_exhausted(self) -> bool:
        with self._lock:
            return self.hits >= self.max_hits

    def record_rate_limit(self) -> None:
        with self._lock:
            self.hits += 1

    def record_retry(self) -> None:
        with self._lock:
            self.retries += 1

    def record_skip(self) -> None:
        with self._lock:
            self.skipped += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            hits, retries, skipped = self.hits, self.retries, self.skipped
        return {
            "retries": THS_RETRY_MAX,
            "backoff_base_seconds": THS_RETRY_BACKOFF_BASE,
            "backoff_schedule_seconds": [
                round(THS_RETRY_BACKOFF_BASE * (i + 1), 3) for i in range(THS_RETRY_MAX)],
            "rate_limit_budget": self.max_hits,
            "rate_limit_hits": hits,
            "retries_performed": retries,
            "budget_exhausted": hits >= self.max_hits,
            "skipped_after_budget": skipped,
            "note": (
                "同花顺 403/429 有限退避重试（间隔递增）；重试仍失败才走腾讯/新浪回退；"
                "累计限流达到预算后本轮其余直接回退，不再空转；不使用旧数据顶替当日。"
            ),
        }


def _is_ths_rate_limit_error(exc: Exception) -> bool:
    if isinstance(exc, (RateLimitError, RateLimitAbort)):
        return True
    msg = str(exc)
    return "HTTP 403" in msg or "HTTP 429" in msg or "限流" in msg


def _is_ths_retryable_error(exc: Exception) -> bool:
    return _is_ths_rate_limit_error(exc) or isinstance(exc, FetchFailedError)


class ThsRetryFetcher:
    """同花顺抓取包装：403/429 有限退避重试（间隔递增），仍失败才抛给上层走回退源。"""

    def __init__(self, inner: Any, budget: _ThsRateLimitBudget, *,
                 retries: int = THS_RETRY_MAX,
                 backoff_base: float = THS_RETRY_BACKOFF_BASE,
                 sleeper: Any = time.sleep) -> None:
        if retries < 0:
            raise ValueError("retries 不能为负")
        self._inner = inner
        self._budget = budget
        self._retries = int(retries)
        self._backoff_base = float(backoff_base)
        self._sleeper = sleeper

    def __call__(self, url: str) -> str:
        last_exc: Exception | None = None
        for attempt in range(self._retries + 1):
            if self._budget.is_exhausted():
                self._budget.record_skip()
                if last_exc is not None:
                    raise last_exc
                raise RateLimitError(
                    f"同花顺累计限流已达本轮预算 {self._budget.max_hits} 次，"
                    f"本轮其余直接走回退源: {url}")
            try:
                return self._inner(url)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if not _is_ths_retryable_error(exc):
                    raise
                if _is_ths_rate_limit_error(exc):
                    self._budget.record_rate_limit()
                if attempt >= self._retries or self._budget.is_exhausted():
                    raise
                delay = self._backoff_base * (attempt + 1)
                self._budget.record_retry()
                self._sleeper(delay)
        assert last_exc is not None
        raise last_exc


def make_ths_fetcher(min_interval: float, budget: _ThsRateLimitBudget):
    """构造同花顺抓取器：内层只发单次请求，重试与退避由 ThsRetryFetcher 统一控制。"""
    inner = bf.ThrottledFetcher(
        min_interval=min_interval, max_retries=0, backoff_base=THS_RETRY_BACKOFF_BASE,
        max_rate_limit_hits=10 ** 9, timeout=20, headers=bf.THS_HEADERS,
    )
    return ThsRetryFetcher(inner, budget)


def fetch_valuation(day: str, active_codes: list[str]) -> tuple[list[dict[str, Any]], str | None]:
    try:
        raw_val = em_sources.fetch_datacenter_report(
            "RPT_VALUEANALYSIS_DET", f"(TRADE_DATE='{day}')",
            page_size=500, sort_columns="SECURITY_CODE", sort_types=1,
        )
        active_set = set(active_codes)
        by_code: dict[str, dict[str, Any]] = {}
        for row in raw_val:
            code = str(row.get("SECUCODE") or "").upper()
            if not code or code not in active_set:
                continue
            parsed = em_sources.parse_valuation_row(row, code)
            if parsed.get("trade_date") == day:
                by_code[code] = parsed
        return [by_code[c] for c in sorted(by_code)], None
    except Exception as exc:  # noqa: BLE001
        return [], f"{type(exc).__name__}: {exc}"


def fetch_tencent_raw_one(code: str, day: str) -> dict[str, Any]:
    """单只腾讯日线重抓（日线交叉校验换源用）；失败返回 ok=False，不抛异常。"""
    d = dt.date.fromisoformat(day)
    headers = {"Referer": "https://gu.qq.com/"}
    try:
        txt = http_client.fetch_text(
            tencent.url_for(code, ADJUST_RAW, d, d),
            headers=headers, timeout=20, retries=2, backoff=0.5,
        )
        parsed = tencent.parse_payload(txt, code=code, adjust=ADJUST_RAW)
        bars = [b for b in parsed if b.trade_date == d]
        if not bars:
            return {"ok": False, "error": "腾讯返回无当日数据", "bar": None}
        b = bars[0]
        if b.close is None or b.close <= 0:
            return {"ok": False, "error": "腾讯收盘价无效", "bar": None}
        return {"ok": True, "error": None, "bar": {
            "trade_date": day,
            "open": float(b.open) if b.open is not None else None,
            "high": float(b.high) if b.high is not None else None,
            "low": float(b.low) if b.low is not None else None,
            "close": float(b.close),
            "volume": int(b.volume) if b.volume is not None else None,
            "amount": float(b.amount) if b.amount is not None else None,
        }}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "bar": None}


def db_integrity(conn: sqlite3.Connection) -> str:
    """轻量库校验：可打开/可读 schema；配合当日行数与重复行校验，避免每日全库 integrity_check 过慢。"""
    try:
        row = conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        return "ok" if row is not None else "查不到"
    except sqlite3.Error as exc:
        return f"error:{exc}"


def evaluate_judgment_gates(
    day: str,
    *,
    active_n: int,
    raw_rows: int,
    valuation_rows: int,
    active_codes: list[str] | None = None,
    boards: dict[str, str] | None = None,
) -> dict[str, Any]:
    """日报统一不能判闸门：只在报告里如实透传原因码，不产出任何档位/数量。"""
    gates: list[dict[str, Any]] = []
    for field in ("valuation", "stock_amount"):
        g = JG.check_field_start(field, day, scope=f"daily_update:{field}")
        if g.cannot_judge:
            gates.append(g.to_dict())
    missing_bits: list[str] = []
    if active_n == 0:
        missing_bits.append("活跃股 N=0")
    if raw_rows == 0:
        missing_bits.append(f"{day} 日线 0 行")
    if valuation_rows == 0:
        missing_bits.append(f"{day} 估值 0 行")
    if missing_bits and day >= JG.FIELD_START_DATES["valuation"]:
        g = JG.gate_primary_missing(
            "主指标缺失：" + "；".join(missing_bits),
            scope="daily_update:primary_indicator", date=day)
        gates.append(g.to_dict())
    gates.append(JG.pit_industry_history_gate().to_dict())
    bse_codes = [
        c for c in (active_codes or [])
        if JG.is_bse_stock(c, (boards or {}).get(c))
    ]
    if bse_codes:
        g = JG.bse_coverage_gate(",".join(bse_codes[:20]))
        gates.append({**g.to_dict(), "codes": bse_codes})
    sample_gate = JG.check_sample_size(
        active_n, min_n=JG.MIN_SAMPLE_N, scope="daily_update:active_universe")
    if sample_gate.cannot_judge:
        gates.append(sample_gate.to_dict())
    codes = sorted({
        g.get("reason_code") for g in gates
        if g.get("status") == JG.STATUS_CANNOT_JUDGE and g.get("reason_code")
    })
    blocking_codes = sorted(set(codes) - {JG.REASON_NOT_APPLICABLE})
    return {
        "status": JG.STATUS_CANNOT_JUDGE if codes else JG.STATUS_OK,
        "cannot_judge_codes": codes,
        "blocking_codes": blocking_codes,
        "gates": gates,
        "no_output_note": "不能判项不得产出档位/数量；本段只如实透传原因码与原因。",
    }


def day_table_stats(conn: sqlite3.Connection, table: str, day: str,
                    codes: list[str]) -> dict[str, Any]:
    """按主键 (code, trade_date) 点查当日行数，避免全表扫描；返回 rows/duplicate_codes。"""
    total = 0
    duplicate_codes = 0
    present = 0
    for code in codes:
        n = int(conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE code=? AND trade_date=?", (code, day)).fetchone()[0])
        total += n
        present += 1 if n > 0 else 0
        duplicate_codes += 1 if n > 1 else 0
    return {"rows": total, "present_codes": present, "duplicate_codes": duplicate_codes}


def run_update(
    day: str,
    *,
    db_path: Path,
    report_dir: Path,
    log_dir: Path,
    workers: int = 12,
    interval: float = 0.02,
) -> tuple[int, dict[str, Any]]:
    started = time.perf_counter()
    report_path = report_dir / f"daily_update_{day}.json"
    log_path = log_dir / f"daily_update_{day}.log"
    report_dir.mkdir(parents=True, exist_ok=True)
    logger = RunLogger(log_path)
    report: dict[str, Any] = {
        "date": day,
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "is_trading_day": None,
        "calendar_source": None,
        "status": "running",
        "fetched": {
            "active_n": None, "raw_rows": 0, "raw_rows_by_source": {},
            "raw_coverage": None, "raw_missing_rate": None,
            "raw_failed_n": 0, "raw_partial_n": 0, "raw_no_data_n": 0,
            "valuation_rows": 0, "valuation_missing_n": 0, "valuation_missing_rate": None,
            "valuation_removed_n": 0, "valuation_close_mismatch_n": 0,
        },
        "failure_list": [],
        "backup_path": None,
        "cross_check": None,
        "ths_fetch_policy": None,
        "index_daily": None,
        "db_post": {},
        "judgment_gate": None,
        "elapsed_sec": None,
        "exit_code": None,
        "report_path": str(report_path),
        "log_path": str(log_path),
        "disclaimer": DISCLAIMER,
    }

    cal = resolve_trading_day(day, db_path)
    report["is_trading_day"] = cal["is_trading_day"]
    report["calendar_source"] = cal["source"]
    logger.log(f"date={day} calendar={cal}")
    if cal["is_trading_day"] is False:
        report["status"] = "non_trading_day"
        report["message"] = "非交易日，直接退出，不抓取、不写库"
        report["elapsed_sec"] = round(time.perf_counter() - started, 3)
        report["exit_code"] = 0
        logger.log("非交易日，退出码 0")
        logger.flush()
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 0, report
    if cal["is_trading_day"] is None:
        report["status"] = "failed"
        report["failure_list"].append({"code": "calendar_unavailable", "reason": cal["source"]})
        report["exit_code"] = 1
        report["elapsed_sec"] = round(time.perf_counter() - started, 3)
        logger.log(f"失败：交易日历查不到 — {cal['source']}")
        logger.flush()
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 1, report

    if not db_path.exists():
        report["status"] = "failed"
        report["failure_list"].append({"code": "db_missing", "reason": f"数据库不存在：{db_path}"})
        report["exit_code"] = 1
        report["elapsed_sec"] = round(time.perf_counter() - started, 3)
        logger.log(f"失败：数据库不存在 {db_path}")
        logger.flush()
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 1, report

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    active_codes = [r["code"] for r in conn.execute(
        "SELECT code FROM stocks WHERE status='listed' ORDER BY code")]
    active_n = len(active_codes)
    boards: dict[str, str] = {}
    try:
        if "board" in {r[1] for r in conn.execute("PRAGMA table_info(stocks)")}:
            boards = {r["code"]: (r["board"] or "") for r in conn.execute(
                "SELECT code, board FROM stocks WHERE status='listed'")}
    except sqlite3.Error:
        boards = {}
    report["fetched"]["active_n"] = active_n
    logger.log(f"活跃股 N={active_n} db={db_path}")

    pre_raw = day_table_stats(conn, "raw_bars", day, active_codes)
    pre_val = day_table_stats(conn, "valuation_daily", day, active_codes)
    pre_counts = {
        "raw_bars_date": pre_raw["rows"],
        "valuation_daily_date": pre_val["rows"],
        "stocks_total": int(conn.execute("SELECT COUNT(*) FROM stocks").fetchone()[0]),
    }
    report["db_pre_counts"] = pre_counts

    # ---------- 1) 抓日线 ----------
    thread_local = threading.local()
    ths_budget = _ThsRateLimitBudget(THS_RATE_LIMIT_BUDGET)
    t0 = time.perf_counter()

    def get_fetcher():
        f = getattr(thread_local, "fetcher", None)
        if f is None:
            f = make_ths_fetcher(interval, ths_budget)
            thread_local.fetcher = f
        return f

    raw_results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_raw_for_day, code, day, get_fetcher()): code
                   for code in active_codes}
        done = 0
        for fut in as_completed(futures):
            code = futures[fut]
            try:
                res = fut.result()
            except Exception as exc:  # noqa: BLE001
                res = {"code": code, "bars": [], "source": None,
                       "errors": [f"worker:{type(exc).__name__}:{exc}"], "fetched_any": False}
            raw_results.append(res)
            done += 1
            if done % 500 == 0 or done == active_n:
                logger.log(f"[raw] {done}/{active_n} elapsed={time.perf_counter()-t0:.1f}s")
    report["ths_fetch_policy"] = ths_budget.snapshot()
    logger.log(f"[raw] 同花顺限流策略：{report['ths_fetch_policy']}")

    raw_rows_to_write: list[tuple] = []
    raw_by_code: dict[str, dict[str, Any]] = {}
    raw_source_by_code: dict[str, str] = {}
    source_counts: Counter = Counter()
    raw_no_data: list[dict[str, Any]] = []
    raw_failed: list[dict[str, Any]] = []
    raw_partial: list[dict[str, Any]] = []
    for res in sorted(raw_results, key=lambda x: x["code"]):
        code = res["code"]
        bars = res["bars"]
        if not bars:
            if res.get("errors"):
                raw_failed.append({"code": code, "errors": res["errors"]})
            else:
                raw_no_data.append({"code": code, "detail": "来源成功但当日无数据（停牌/无交易，查不到）"})
            continue
        if len(bars) > 1:
            raw_partial.append({"code": code, "detail": f"返回 {len(bars)} 行，按日期过滤异常", "date": day})
            continue
        b = bars[0]
        if b["trade_date"] != day:
            raw_partial.append({"code": code, "detail": f"返回日期 {b['trade_date']} 与请求 {day} 不一致"})
            continue
        raw_by_code[code] = b
        raw_source_by_code[code] = res.get("source") or "unknown"
        source_counts[res.get("source") or "unknown"] += 1
        raw_rows_to_write.append((
            code, day, b["open"], b["high"], b["low"], b["close"],
            b["volume"], b["amount"], res.get("source") or "unknown",
        ))
    raw_rows = len(raw_rows_to_write)
    raw_coverage = raw_rows / active_n if active_n else 0.0
    raw_missing_rate = (active_n - raw_rows) / active_n if active_n else 0.0
    logger.log(f"[raw] rows={raw_rows}/{active_n} coverage={raw_coverage:.4f} "
               f"sources={dict(source_counts)} failed={len(raw_failed)} "
               f"partial={len(raw_partial)} no_data={len(raw_no_data)}")

    # ---------- 2) 抓估值 ----------
    val_rows_all, val_err = fetch_valuation(day, active_codes)
    if val_err:
        logger.log(f"[valuation] 抓取失败：{val_err}")
    else:
        logger.log(f"[valuation] 匹配活跃股 {len(val_rows_all)} 只")

    # ---------- 2.5) 交叉校验：同花顺来源行 vs 东财估值表收盘价 ----------
    raw_total_before_cross_check = len(raw_by_code)
    ths_source_rows_before_check = sum(
        1 for code in raw_by_code
        if str(raw_source_by_code.get(code, "unknown")).startswith("ths")
    )
    ths_source_share = (
        ths_source_rows_before_check / raw_total_before_cross_check
        if raw_total_before_cross_check else 0.0
    )
    checked_ths_n = 0
    initial_deviation: list[str] = []
    switched: list[dict[str, Any]] = []
    unresolved_cross: list[dict[str, Any]] = []
    unresolved_codes: set[str] = set()
    if not val_err:
        val_by_code_check = {r["code"]: r for r in val_rows_all}
        for code in sorted(list(raw_by_code)):
            src = raw_source_by_code.get(code, "unknown")
            if not str(src).startswith("ths"):
                continue
            bar = raw_by_code[code]
            vrow = val_by_code_check.get(code)
            vclose = None
            try:
                if vrow is not None and vrow.get("close_price") is not None:
                    vclose = float(vrow["close_price"])
            except (TypeError, ValueError):
                vclose = None
            if vclose is None or vclose <= 0:
                unresolved_codes.add(code)
                unresolved_cross.append({
                    "code": code, "status": "查不到", "raw_source": src,
                    "ths_close": bar.get("close"), "valuation_close": None,
                    "tencent_close": None, "reason": "东财估值收盘价查不到，无法交叉校验",
                })
                raw_by_code.pop(code, None)
                continue
            checked_ths_n += 1
            raw_close = bar.get("close")
            rel = (abs(float(raw_close) - vclose) / abs(vclose)
                   if raw_close is not None else 1.0)
            if rel <= CROSS_CHECK_SINGLE_MAX:
                continue
            initial_deviation.append(code)
            tx = fetch_tencent_raw_one(code, day)
            tx_bar = tx.get("bar") if tx.get("ok") else None
            if tx_bar is not None and tx_bar.get("close") is not None:
                tclose = float(tx_bar["close"])
                trel = abs(tclose - vclose) / abs(vclose)
                if trel <= CROSS_CHECK_SINGLE_MAX:
                    raw_by_code[code] = {
                        "trade_date": day, "open": tx_bar.get("open"), "high": tx_bar.get("high"),
                        "low": tx_bar.get("low"), "close": tclose,
                        "volume": tx_bar.get("volume"), "amount": tx_bar.get("amount"),
                    }
                    raw_source_by_code[code] = "tencent_proxy"
                    switched.append({
                        "code": code, "status": "switched_to_tencent", "raw_source": "tencent_proxy",
                        "ths_close": raw_close, "valuation_close": vclose,
                        "tencent_close": tclose,
                    })
                    continue
                reason = f"腾讯重抓后仍与东财估值偏差 {trel:.4%} > 0.5%"
            else:
                reason = f"腾讯重抓失败：{tx.get('error')}"
            unresolved_codes.add(code)
            unresolved_cross.append({
                "code": code, "status": "查不到", "raw_source": src,
                "ths_close": raw_close, "valuation_close": vclose,
                "tencent_close": (float(tx_bar["close"]) if tx_bar and tx_bar.get("close") is not None else None),
                "reason": reason,
            })
            raw_by_code.pop(code, None)
        # 用交叉校验后的存活行重建写库列表与来源分布
        raw_rows_to_write = []
        source_counts = Counter()
        for code in sorted(raw_by_code):
            b = raw_by_code[code]
            src = raw_source_by_code.get(code, "unknown")
            source_counts[src] += 1
            raw_rows_to_write.append((code, day, b["open"], b["high"], b["low"], b["close"],
                                      b["volume"], b["amount"], src))
        raw_rows = len(raw_rows_to_write)
        raw_coverage = raw_rows / active_n if active_n else 0.0
        raw_missing_rate = (active_n - raw_rows) / active_n if active_n else 0.0
    observed_batch_dev_rate = len(initial_deviation) / checked_ths_n if checked_ths_n else 0.0
    batch_gate_applicable = (
        raw_total_before_cross_check > 0
        and ths_source_rows_before_check > 0
        and ths_source_share >= CROSS_CHECK_BATCH_MIN_THS_SHARE
    )
    batch_dev_rate = observed_batch_dev_rate if batch_gate_applicable else None
    cross_check = {
        "single_threshold": CROSS_CHECK_SINGLE_MAX,
        "batch_threshold": CROSS_CHECK_BATCH_MAX,
        "batch_gate_min_ths_share": CROSS_CHECK_BATCH_MIN_THS_SHARE,
        "raw_rows_before_cross_check": raw_total_before_cross_check,
        "ths_source_rows_before_check": ths_source_rows_before_check,
        "ths_source_share": round(ths_source_share, 6),
        "batch_gate_applicable": batch_gate_applicable,
        "checked_ths_rows": checked_ths_n,
        "initial_deviation_n": len(initial_deviation),
        "observed_ths_deviation_rate": round(observed_batch_dev_rate, 6),
        "batch_deviation_rate": round(batch_dev_rate, 6) if batch_gate_applicable else None,
        "switched_to_tencent_n": len(switched),
        "unresolved_n": len(unresolved_cross),
        "switched": switched,
        "unresolved": unresolved_cross,
        "final_source_distribution": dict(source_counts) if not val_err else None,
        "note": (
            "同花顺来源行逐只比对东财估值收盘价；单只>0.5%自动腾讯重抓一次，仍对不上记查不到、"
            "不进写库。批偏差率只在同花顺行数占当日日线总行数≥50%时才计算并触发退出；"
            "占比不足时只走逐只校验（对齐/换源/进查不到清单），单只 0.5% 阈值不变。"
        ),
    }
    report["cross_check"] = cross_check
    gate_text = (f"{batch_dev_rate:.4%}" if batch_gate_applicable else
                 f"不适用（同花顺占比 {ths_source_share:.4%} < {CROSS_CHECK_BATCH_MIN_THS_SHARE:.0%}）")
    logger.log(f"[cross-check] checked_ths={checked_ths_n} initial_deviation={len(initial_deviation)} "
               f"rate={gate_text} switched={len(switched)} unresolved={len(unresolved_cross)} "
               f"ths_share={ths_source_rows_before_check}/{raw_total_before_cross_check} "
               f"sources={dict(source_counts)}")

    val_rows_to_write: list[tuple] = []
    val_removed_to_write: list[tuple] = []
    val_missing_codes: list[dict[str, Any]] = []
    val_close_mismatch: list[dict[str, Any]] = []
    if not val_err:
        val_by_code = {r["code"]: r for r in val_rows_all}
        for code in active_codes:
            if code in unresolved_codes:
                continue
            row = val_by_code.get(code)
            if row is None:
                val_missing_codes.append({"code": code, "detail": f"{day} 估值查不到"})
                continue
            raw_bar = raw_by_code.get(code)
            if raw_bar is None:
                val_removed_to_write.append((
                    code, day, row.get("close_price"), row.get("pe_ttm"), row.get("pb_mrq"),
                    row.get("total_market_cap"), row.get("source") or bf.SOURCE_VALUATION,
                    "停牌日填充行（每日更新：估值有、raw无）",
                ))
                continue
            close = row.get("close_price")
            if close is None or close <= 0:
                val_missing_codes.append({"code": code, "detail": "估值收盘价无效，查不到"})
                continue
            if raw_bar.get("close") is not None and abs(
                    float(close) - float(raw_bar["close"])) > max(0.02, abs(float(raw_bar["close"])) * 0.002):
                val_close_mismatch.append({
                    "code": code, "valuation_close": close, "raw_close": raw_bar["close"],
                })
            val_rows_to_write.append((
                code, day, row.get("close_price"), row.get("pe_ttm"), row.get("pb_mrq"),
                row.get("total_market_cap"), row.get("float_market_cap"),
                row.get("total_shares"), row.get("free_shares_a"), row.get("change_rate"),
                row.get("board_name"), row.get("source") or bf.SOURCE_VALUATION,
            ))
        logger.log(f"[valuation] write={len(val_rows_to_write)} removed={len(val_removed_to_write)} "
                   f"missing={len(val_missing_codes)} close_mismatch={len(val_close_mismatch)}")

    # 估值缺失率：活跃股中查不到估值的比例（停牌进 removed 不计缺失）
    val_missing_rate = len(val_missing_codes) / active_n if active_n else 1.0

    # 统一不能判闸门（只透传原因码，不改抓取/写库/退出码逻辑）
    report["judgment_gate"] = evaluate_judgment_gates(
        day, active_n=active_n, raw_rows=raw_rows,
        valuation_rows=len(val_rows_to_write),
        active_codes=active_codes, boards=boards,
    )
    logger.log(f"[judgment-gate] codes={report['judgment_gate']['cannot_judge_codes']} "
               f"gates={len(report['judgment_gate']['gates'])}")

    # ---------- 3) 写前备份 ----------
    backup_path = backup_db(db_path, day)
    report["backup_path"] = str(backup_path)
    logger.log(f"写前备份：{backup_path}")

    # ---------- 4) 事务写库（INSERT OR REPLACE，幂等） ----------
    with conn:
        if raw_rows_to_write:
            conn.executemany(
                "INSERT OR REPLACE INTO raw_bars "
                "(code, trade_date, open, high, low, close, volume, amount, source) "
                "VALUES (?,?,?,?,?,?,?,?,?)", raw_rows_to_write)
        if val_rows_to_write:
            conn.executemany(
                "INSERT OR REPLACE INTO valuation_daily "
                "(code, trade_date, close_price, pe_ttm, pb_mrq, total_market_cap, "
                " float_market_cap, total_shares, free_shares_a, change_rate, board_name, source) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", val_rows_to_write)
        if val_removed_to_write:
            conn.executemany(
                "INSERT OR REPLACE INTO valuation_suspension_removed "
                "(code, trade_date, close_price, pe_ttm, pb_mrq, total_market_cap, source, reason) "
                "VALUES (?,?,?,?,?,?,?,?)", val_removed_to_write)

    # ---------- 5) 库校验与失败判定 ----------
    integrity = db_integrity(conn)
    post_raw = day_table_stats(conn, "raw_bars", day, active_codes)
    post_val = day_table_stats(conn, "valuation_daily", day, active_codes)
    post_removed = day_table_stats(conn, "valuation_suspension_removed", day, active_codes)
    post_raw_n = post_raw["rows"]
    post_val_n = post_val["rows"]
    post_removed_n = post_removed["rows"]
    dup_raw = post_raw["duplicate_codes"]
    dup_val = post_val["duplicate_codes"]
    stocks_total = int(conn.execute("SELECT COUNT(*) FROM stocks").fetchone()[0])
    db_post = {
        "integrity_check": integrity,
        "raw_bars_date": post_raw_n,
        "valuation_daily_date": post_val_n,
        "valuation_removed_date": post_removed_n,
        "raw_duplicate_rows": dup_raw,
        "valuation_duplicate_rows": dup_val,
        "stocks_total": stocks_total,
    }
    report["db_post"] = db_post
    conn.close()

    # ---------- 4.5) 指数日线（中证官网管线）：每个交易日一起更新；失败进失败清单 ----------
    try:
        index_result = update_index_daily(day)
    except Exception as exc:  # noqa: BLE001
        index_result = {
            "ok": False, "status": "failed", "day": day,
            "failures": [{"code": "index_daily_fetch_failed",
                          "reason": f"指数日线更新异常: {type(exc).__name__}: {exc}"}],
        }
    report["index_daily"] = index_result
    logger.log(
        f"[index] ok={index_result.get('ok')} status={index_result.get('status')} "
        f"updated={index_result.get('updated')} prev={index_result.get('previous_day')} "
        f"failures={index_result.get('failures')}"
    )

    failures: list[dict[str, Any]] = []
    if not index_result.get("ok"):
        idx_failures = index_result.get("failures") or []
        if idx_failures:
            for item in idx_failures:
                failures.append({
                    "code": item.get("code") or "index_daily_update_failed",
                    "reason": item.get("reason") or "指数日线更新失败",
                })
        else:
            failures.append({"code": "index_daily_update_failed",
                             "reason": "指数日线更新失败（无明细）"})
    if raw_rows < RAW_COVERAGE_MIN * active_n:
        failures.append({
            "code": "raw_rows_below_95pct",
            "reason": f"日线抓取 {raw_rows}/{active_n}={raw_coverage:.4%} < 95%",
        })
    if raw_missing_rate > RAW_MISSING_RATE_MAX:
        failures.append({
            "code": "raw_missing_rate_exceeded",
            "reason": f"日线缺失率 {raw_missing_rate:.4%} > {RAW_MISSING_RATE_MAX:.0%}",
        })
    if val_err:
        failures.append({"code": "valuation_fetch_failed", "reason": val_err})
    if val_missing_rate > VALUATION_MISSING_RATE_MAX:
        failures.append({
            "code": "valuation_missing_rate_exceeded",
            "reason": f"估值缺失率 {val_missing_rate:.4%} > {VALUATION_MISSING_RATE_MAX:.0%}"
                      f"（缺失 {len(val_missing_codes)} 只）",
        })
    if unresolved_cross:
        failures.append({
            "code": "cross_check_unresolved",
            "reason": f"{len(unresolved_cross)} 只同花顺行换源后仍与东财估值对不上/查不到，"
                      f"已记查不到且未写入错价：{'、'.join(x['code'] for x in unresolved_cross[:20])}"
                      + ("…" if len(unresolved_cross) > 20 else ""),
        })
    if batch_gate_applicable and observed_batch_dev_rate > CROSS_CHECK_BATCH_MAX:
        failures.append({
            "code": "ths_batch_deviation_rate_exceeded",
            "reason": (f"同花顺为主力来源（{ths_source_rows_before_check}/{raw_total_before_cross_check}"
                       f"={ths_source_share:.4%} ≥ {CROSS_CHECK_BATCH_MIN_THS_SHARE:.0%}），"
                       f"同花顺来源行与东财估值偏差>0.5% 的整批比率为 {observed_batch_dev_rate:.4%}"
                       f"（{len(initial_deviation)}/{checked_ths_n}）> 1%"),
        })
    db_checks: list[str] = []
    if integrity != "ok":
        db_checks.append(f"integrity_check={integrity}")
    if post_raw_n != raw_rows:
        db_checks.append(f"raw_bars 当日行数 {post_raw_n} != 抓取行数 {raw_rows}")
    if post_val_n != len(val_rows_to_write):
        db_checks.append(f"valuation_daily 当日行数 {post_val_n} != 写入行数 {len(val_rows_to_write)}")
    if dup_raw or dup_val:
        db_checks.append(f"重复行 raw={dup_raw} valuation={dup_val}")
    if db_checks:
        failures.append({"code": "db_validation_mismatch", "reason": "；".join(db_checks)})

    report["fetched"].update({
        "raw_rows": raw_rows,
        "raw_rows_by_source": dict(source_counts),
        "raw_coverage": round(raw_coverage, 6),
        "raw_missing_rate": round(raw_missing_rate, 6),
        "raw_failed_n": len(raw_failed),
        "raw_partial_n": len(raw_partial),
        "raw_no_data_n": len(raw_no_data),
        "valuation_rows": len(val_rows_to_write),
        "valuation_missing_n": len(val_missing_codes),
        "valuation_missing_rate": round(val_missing_rate, 6),
        "valuation_removed_n": len(val_removed_to_write),
        "valuation_close_mismatch_n": len(val_close_mismatch),
        "raw_failed": raw_failed,
        "raw_partial": raw_partial,
        "raw_no_data": raw_no_data,
        "valuation_missing": val_missing_codes,
        "valuation_close_mismatch": val_close_mismatch,
    })
    report["failure_list"] = failures
    report["status"] = "failed" if failures else "ok"
    report["exit_code"] = 1 if failures else 0
    report["elapsed_sec"] = round(time.perf_counter() - started, 3)
    if failures:
        for f in failures:
            logger.log(f"FAIL {f['code']}: {f['reason']}")
    else:
        logger.log(f"OK raw={raw_rows}/{active_n} valuation={len(val_rows_to_write)} "
                   f"elapsed={report['elapsed_sec']}s exit=0")
    logger.log(f"report={report_path}")
    logger.flush()
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report["exit_code"], report


def update_index_daily(day: str, *, raw_levels_path: Path | None = None,
                       raw_yield_path: Path | None = None) -> dict[str, Any]:
    """每日指数日线更新（中证官网管线）；失败返回 failures，由调用方进失败清单。"""
    return index_daily.update_raw_levels(
        day, raw_levels_path=raw_levels_path, raw_yield_path=raw_yield_path,
    )


def revalue_paper_ledger(
    day: str,
    *,
    state_path: Path | str | None = None,
    db_path: Path | str | None = None,
    a_raw_dir: Path | str | None = None,
    apply: bool = True,
) -> dict[str, Any]:
    """数据更新成功后，用最近交易日收盘价给两条腿持仓做市值重估（只改市值/净值口径）。"""
    from paper_trading import valuation as PV

    return PV.revalue_ledger(
        requested_date=day, state_path=state_path, db_path=db_path,
        raw_dir=a_raw_dir, apply=apply,
    )


def generate_site() -> tuple[int, str]:
    """在仓库根目录执行页面生成器；只用接线，不改生成器口径。"""
    import subprocess

    cmd = [sys.executable, "-m", "paper_trading.site_generator"]
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    output = (proc.stdout or "") + (proc.stderr or "")
    return proc.returncode, output


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="每日自动更新（模拟盘数据）")
    ap.add_argument("--date", default=dt.date.today().isoformat(), help="YYYY-MM-DD，默认今天")
    ap.add_argument("--db", default=str(PC.VALUE_MARKET_DB_PATH))
    ap.add_argument("--report-dir", default=str(PC.DATA_DIR / "reports"))
    ap.add_argument("--log-dir", default=str(PC.DATA_DIR / "logs"))
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--interval", type=float, default=0.02)
    ap.add_argument("--state", default=str(PC.PAPER_STATE_PATH),
                    help="模拟盘账本 state.json 路径（市值重估写入；写前自动备份）")
    ap.add_argument("--skip-site", action="store_true", help="只更新数据，不生成页面（默认成功后自动生成）")
    ap.add_argument("--skip-valuation", action="store_true", help="只更新数据，不做模拟盘持仓市值重估")
    args = ap.parse_args(argv)
    exit_code, report = run_update(
        args.date, db_path=Path(args.db), report_dir=Path(args.report_dir),
        log_dir=Path(args.log_dir), workers=args.workers, interval=args.interval,
    )
    report_path = Path(report["report_path"]) if report.get("report_path") else None
    log_path = Path(report["log_path"]) if report.get("log_path") else None

    def log(msg: str) -> None:
        line = f"[{dt.datetime.now().isoformat(timespec='seconds')}] {msg}"
        print(line, flush=True)
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    valuation: dict[str, Any] = {"attempted": False, "result": None}
    if exit_code == 0 and not args.skip_valuation:
        valuation["attempted"] = True
        try:
            vres = revalue_paper_ledger(
                args.date, state_path=Path(args.state), db_path=Path(args.db),
            )
        except Exception as exc:  # noqa: BLE001
            vres = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
        valuation["result"] = vres
        report["valuation"] = valuation
        if vres.get("status") == "failed":
            log(f"FAIL valuation: {vres.get('error')}")
            exit_code = 1
        else:
            log(f"[valuation] status={vres.get('status')} valuation_date={vres.get('valuation_date')} "
                f"last_trade_date={vres.get('last_trade_date')} missing={vres.get('missing_count')} "
                f"applied={vres.get('applied')} backup={vres.get('backup_path')}")
    elif exit_code != 0:
        report["valuation"] = {"attempted": False, "result": None,
                               "note": "数据更新失败，不做市值重估"}
    else:
        report["valuation"] = {"attempted": False, "result": None, "note": "--skip-valuation"}

    site: dict[str, Any] = {
        "attempted": False,
        "exit_code": None,
        "command": "python3 -m paper_trading.site_generator",
        "output_tail": "",
    }
    if exit_code == 0 and not args.skip_site:
        site["attempted"] = True
        site_exit, site_out = generate_site()
        site["exit_code"] = site_exit
        site["output_tail"] = site_out[-2000:]
        if site_exit != 0:
            log(f"FAIL site_generator 退出码 {site_exit}（daily_update 数据已成功，但页面生成失败）")
            exit_code = site_exit if site_exit != 0 else 1
        else:
            log("site_generator OK（在 daily_update 成功之后生成 data/site/index.html、research.html）")
    elif exit_code != 0:
        log(f"跳过站点生成：daily_update 失败（exit_code={exit_code}），不生成看起来正常的页面")
    else:
        log("跳过站点生成：--skip-site")
    report["site_generation"] = site
    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
