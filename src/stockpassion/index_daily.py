# -*- coding: utf-8 -*-
"""指数日线日更（中证官网 index-perf 管线 + 新浪 399673 + 东财 10 年国债收益率）。

用途：让 `tests/fixtures/paper_trading/raw/raw_levels.csv` 里的指数日线在每个交易日
按同一口径补齐，避免它们停在某一天后永久空着（例如场地温度方向用的 H00300）。

口径与历史 raw_levels.csv 完全一致（2026-12-25 已用 12-22 反推逐列验证，误差 0）：
- 中证指数官网 `index-perf`：H00300/H00852/H00922 全收益，000300/000852/000922、
  000688、000820/000819/000813/930606 价格指数；
- 新浪 `sz399673` 收盘价；
- 成长组合 `growth_composite_price` = 399673 与 000688 等权日再平衡（承接前值）；
- 周期组合 `period_composite_price` = 000820/000819/000813/930606 等权日再平衡；
- 国债 `bond_synthetic_tr` 用东财 10 年期国债收益率递推（公式见历史 archive 管线）；
- 中证官网在本环境 urllib 常 SSL EOF，沿用 `curl --http1.1` + 重试。
任何来源抓取失败/缺值/与前一日对不上，都返回 failures，不写任何文件，由 daily_update 进失败清单。
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import time
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any, Callable, Mapping

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
CSINDEX_PERF_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
SINA_KLINE_URL = (
    "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "CN_MarketData.getKLineData?symbol=sz399673&scale=240&datalen={datalen}"
)
EASTMONEY_YIELD_URL = (
    "https://datacenter-web.eastmoney.com/api/data/v1/get?"
    "reportName=RPTA_WEB_TREASURYYIELD&columns=ALL&pageNumber=1&pageSize={page_size}"
    "&sortColumns=SOLAR_DATE&sortTypes=-1"
)

# 中证官网代码 -> raw_levels.csv 列名
CSINDEX_COLUMNS: tuple[tuple[str, str], ...] = (
    ("H00300", "H00300_total_return"),
    ("000300", "000300_price"),
    ("H00852", "H00852_total_return"),
    ("000852", "000852_price"),
    ("H00922", "H00922_total_return"),
    ("000922", "000922_price"),
    ("000688", "000688_price"),
    ("000820", "000820_price"),
    ("000819", "000819_price"),
    ("000813", "000813_price"),
    ("930606", "930606_price"),
)
PERIOD_COMPOSITE_COLS = ("000820_price", "000819_price", "000813_price", "930606_price")
RAW_LEVELS_HEADER = [
    "date", "H00300_total_return", "000300_price", "H00852_total_return", "000852_price",
    "H00922_total_return", "000922_price", "399673_price", "000688_price",
    "growth_composite_price", "000820_price", "000819_price", "000813_price", "930606_price",
    "period_composite_price", "bond_synthetic_tr",
]
RAW_YIELD_HEADER = ["date", "china_10y_yield_pct"]


class IndexDailyError(RuntimeError):
    """指数日线抓取/校验失败；调用方须记失败，不得静默跳过或用旧值顶替。"""


def default_raw_levels_path() -> Path:
    return Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "paper_trading" / "raw" / "raw_levels.csv"


def default_raw_yield_path() -> Path:
    return Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "paper_trading" / "raw" / "raw_yield_10y.csv"


def _date8(iso_day: str) -> str:
    return iso_day.replace("-", "")


def _iso_from_compact(text: str) -> str | None:
    s = str(text or "").strip()
    if len(s) != 8 or not s.isdigit():
        return None
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}"


def _curl_json(url: str, *, attempts: int = 40, sleep: float = 1.0, timeout: int = 30) -> Any:
    last = ""
    for attempt in range(attempts):
        try:
            proc = subprocess.run(
                ["curl", "-s", "--http1.1", "-m", str(timeout), "-A", UA, url],
                capture_output=True, text=True, timeout=timeout + 10,
            )
            body = proc.stdout or ""
            if proc.returncode == 0 and body.strip().startswith("{") and len(body) > 30:
                return json.loads(body)
            last = f"curl rc={proc.returncode} bytes={len(body)} stderr={proc.stderr[:100]!r}"
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)
        if attempt + 1 < attempts:
            time.sleep(sleep)
    raise IndexDailyError(f"中证官网抓取失败（{attempts} 次）: {url} 最后错误: {last}")


def _urllib_json(url: str, *, attempts: int = 4, sleep: float = 1.0, timeout: int = 20) -> Any:
    last: Exception | None = None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt + 1 < attempts:
                time.sleep(sleep)
    raise IndexDailyError(f"抓取失败（{attempts} 次）: {url} 最后错误: {last!r}")


def parse_csindex_perf(payload: Mapping[str, Any], code: str) -> dict[str, float]:
    """解析中证官网 index-perf 返回，返回 {YYYY-MM-DD: close}。"""
    if str(payload.get("code")) != "200":
        raise IndexDailyError(f"csindex {code} 返回 code={payload.get('code')} msg={payload.get('msg')}")
    out: dict[str, float] = {}
    for row in payload.get("data") or []:
        if not isinstance(row, Mapping):
            continue
        day = _iso_from_compact(row.get("tradeDate"))
        if day is None:
            continue
        close = row.get("close")
        if close is None or str(close).strip() == "":
            continue
        try:
            out[day] = float(close)
        except (TypeError, ValueError):
            continue
    return out


def parse_sina_kline(payload: Any) -> dict[str, float]:
    if not isinstance(payload, list):
        raise IndexDailyError(f"新浪 399673 返回非列表: {str(payload)[:120]!r}")
    out: dict[str, float] = {}
    for row in payload:
        if not isinstance(row, Mapping):
            continue
        day = str(row.get("day") or "").strip()[:10]
        close = row.get("close")
        if len(day) != 10 or close is None or str(close).strip() == "":
            continue
        try:
            out[day] = float(close)
        except (TypeError, ValueError):
            continue
    return out


def parse_eastmoney_yield(payload: Mapping[str, Any]) -> dict[str, float]:
    rows = ((payload.get("result") or {}).get("data") or []) if isinstance(payload, Mapping) else []
    out: dict[str, float] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        day = str(row.get("SOLAR_DATE") or "").strip()[:10]
        raw = row.get("EMM00166466")
        if len(day) != 10 or raw is None or str(raw).strip() == "":
            continue
        try:
            out[day] = float(raw)
        except (TypeError, ValueError):
            continue
    return out


def fetch_csindex_closes(code: str, start_day: str, end_day: str) -> dict[str, float]:
    url = (
        f"{CSINDEX_PERF_URL}?indexCode={code}&startDate={_date8(start_day)}"
        f"&endDate={_date8(end_day)}"
    )
    return parse_csindex_perf(_curl_json(url), code)


def fetch_sina_399673() -> dict[str, float]:
    return parse_sina_kline(_urllib_json(SINA_KLINE_URL.format(datalen=30)))


def fetch_yield_10y_pct() -> dict[str, float]:
    return parse_eastmoney_yield(_urllib_json(EASTMONEY_YIELD_URL.format(page_size=60)))


def fetch_index_bundle(prev_day: str, day: str) -> dict[str, Any]:
    """抓取 prev_day..day 的指数/收益率数据；失败逐项记录，不抛异常。"""
    csindex: dict[str, dict[str, float]] = {}
    errors: list[dict[str, str]] = []
    for code, _col in CSINDEX_COLUMNS:
        try:
            csindex[code] = fetch_csindex_closes(code, prev_day, day)
        except Exception as exc:  # noqa: BLE001
            errors.append({"series": f"csindex:{code}", "reason": str(exc)})
    sina: dict[str, float] = {}
    try:
        sina = fetch_sina_399673()
    except Exception as exc:  # noqa: BLE001
        errors.append({"series": "sina:399673", "reason": str(exc)})
    yld: dict[str, float] = {}
    try:
        yld = fetch_yield_10y_pct()
    except Exception as exc:  # noqa: BLE001
        errors.append({"series": "eastmoney:china_10y_yield_pct", "reason": str(exc)})
    return {
        "ok": not errors,
        "errors": errors,
        "csindex": csindex,
        "sina_399673": sina,
        "yield_10y_pct": yld,
    }


def _read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        header = list(reader.fieldnames or [])
        rows = [dict(r) for r in reader]
    return header, rows


def _write_csv_atomic(path: Path, header: list[str], rows: list[Mapping[str, Any]]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=header, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in header})
    os.replace(tmp, path)


def _num_text(value: float) -> str:
    return str(float(value))


def _float_or_none(text: Any) -> float | None:
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _close_enough(a: float, b: float) -> bool:
    return abs(a - b) <= max(1e-6, abs(b) * 1e-9)


def build_index_row(
    prev_day: str,
    prev_row: Mapping[str, str] | None,
    prev_yield_pct: float | None,
    day: str,
    bundle: Mapping[str, Any],
) -> tuple[dict[str, str] | None, list[dict[str, str]]]:
    failures: list[dict[str, str]] = []
    if not bundle.get("ok", False):
        errs = bundle.get("errors") or []
        detail = "; ".join(f"{e.get('series')}: {e.get('reason')}" for e in errs if isinstance(e, Mapping))
        return None, [{"code": "index_daily_fetch_failed",
                       "reason": f"指数日线抓取失败：{detail or '未知原因'}"}]
    if not prev_row:
        return None, [{"code": "index_daily_update_failed",
                       "reason": f"raw_levels 找不到 {day} 之前的上一交易日行"}]
    csindex = bundle.get("csindex") or {}
    sina = bundle.get("sina_399673") or {}
    yld = bundle.get("yield_10y_pct") or {}

    values: dict[str, float] = {}
    for code, col in CSINDEX_COLUMNS:
        series = csindex.get(code) or {}
        prev_v = series.get(prev_day)
        cur_v = series.get(day)
        if prev_v is None or cur_v is None:
            failures.append({
                "code": "index_daily_fetch_failed",
                "reason": f"中证官网 {code} 缺少 {prev_day} 或 {day} 收盘价",
            })
            continue
        base_v = _float_or_none(prev_row.get(col))
        if base_v is None:
            failures.append({
                "code": "index_daily_prev_mismatch",
                "reason": f"raw_levels 上一交易日 {prev_day} 的 {col} 为空，无法核对连续性",
            })
            continue
        if not _close_enough(float(prev_v), base_v):
            failures.append({
                "code": "index_daily_prev_mismatch",
                "reason": f"中证官网 {code} 在 {prev_day} 收盘 {prev_v} 与 raw_levels {col}={base_v} 不一致",
            })
            continue
        between = sorted(d for d in series if prev_day < d < day)
        if between:
            failures.append({
                "code": "index_daily_prev_mismatch",
                "reason": (f"中证官网 {code} 在 {prev_day} 与 {day} 之间还有交易日 {between}，"
                           f"raw_levels 缺中间日，必须按日期顺序逐日补，不能跳日递推"),
            })
            continue
        values[col] = float(cur_v)

    prev_399673 = sina.get(prev_day)
    cur_399673 = sina.get(day)
    base_399673 = _float_or_none(prev_row.get("399673_price"))
    if prev_399673 is None or cur_399673 is None:
        failures.append({"code": "index_daily_fetch_failed",
                         "reason": f"新浪 399673 缺少 {prev_day} 或 {day} 收盘价"})
    elif base_399673 is None or not _close_enough(float(prev_399673), base_399673):
        failures.append({
            "code": "index_daily_prev_mismatch",
            "reason": f"新浪 399673 在 {prev_day} 收盘 {prev_399673} 与 raw_levels 399673_price={base_399673} 不一致",
        })
    else:
        values["399673_price"] = float(cur_399673)

    y_prev = yld.get(prev_day)
    y_cur = yld.get(day)
    if y_prev is None or y_cur is None:
        failures.append({"code": "index_daily_fetch_failed",
                         "reason": f"东财 10 年期国债收益率缺少 {prev_day} 或 {day}"})
    elif prev_yield_pct is None or abs(float(y_prev) - float(prev_yield_pct)) > 1e-6:
        failures.append({
            "code": "index_daily_prev_mismatch",
            "reason": f"东财 10 年期国债收益率在 {prev_day} 为 {y_prev}，与 raw_yield_10y.csv={prev_yield_pct} 不一致",
        })

    if failures:
        return None, failures

    # 组合/国债递推（与历史 raw_levels 同公式，已用 2026-12-22 反推逐列验证误差 0）
    prev_growth = _float_or_none(prev_row.get("growth_composite_price"))
    prev_period = _float_or_none(prev_row.get("period_composite_price"))
    prev_bond = _float_or_none(prev_row.get("bond_synthetic_tr"))
    prev_000688 = _float_or_none(prev_row.get("000688_price"))
    if prev_growth is None or prev_000688 is None or prev_000688 == 0:
        return None, [{"code": "index_daily_update_failed",
                       "reason": "raw_levels 上一交易日 growth_composite_price/000688_price 缺失，无法递推成长组合"}]
    r_sina = values["399673_price"] / float(prev_399673) - 1.0
    r_kc50 = values["000688_price"] / float(prev_000688) - 1.0
    values["growth_composite_price"] = prev_growth * (1.0 + (r_sina + r_kc50) / 2.0)

    if prev_period is None:
        return None, [{"code": "index_daily_update_failed",
                       "reason": "raw_levels 上一交易日 period_composite_price 缺失，无法递推周期组合"}]
    period_rets = []
    for col in PERIOD_COMPOSITE_COLS:
        base = _float_or_none(prev_row.get(col))
        if base is None or base == 0:
            return None, [{"code": "index_daily_update_failed",
                           "reason": f"raw_levels 上一交易日 {col} 缺失，无法递推周期组合"}]
        period_rets.append(values[col] / float(base) - 1.0)
    values["period_composite_price"] = prev_period * (1.0 + sum(period_rets) / len(period_rets))

    if prev_bond is None:
        return None, [{"code": "index_daily_update_failed",
                       "reason": "raw_levels 上一交易日 bond_synthetic_tr 缺失，无法递推国债合成总回报"}]
    y0 = float(y_prev) / 100.0
    y1 = float(y_cur) / 100.0
    duration = (1.0 - (1.0 + y0) ** -10) / y0 if y0 > 1e-9 else 10.0
    bond_ret = y0 / 252.0 - duration * (y1 - y0)
    values["bond_synthetic_tr"] = prev_bond * (1.0 + bond_ret)

    row = {"date": day}
    for col in RAW_LEVELS_HEADER[1:]:
        if col not in values:
            return None, [{"code": "index_daily_update_failed", "reason": f"缺少列 {col} 的计算结果"}]
        row[col] = _num_text(values[col])
    return row, []


def _merge_csv_row(
    path: Path, header: list[str], rows: list[dict[str, str]], new_row: Mapping[str, str],
    key: str = "date",
) -> tuple[list[dict[str, str]], bool, list[dict[str, str]]]:
    """把 new_row 合入 rows；已有同日行必须值一致（允许补空值），否则冲突不覆盖。"""
    day = new_row[key]
    existing_idx = next((i for i, r in enumerate(rows) if r.get(key) == day), None)
    if existing_idx is not None:
        existing = rows[existing_idx]
        conflicts: list[str] = []
        changed = False
        updated = dict(existing)
        for col in header:
            if col == key:
                continue
            new_val = _float_or_none(new_row.get(col))
            old_val = _float_or_none(existing.get(col))
            if new_val is None:
                continue
            if old_val is None:
                if str(existing.get(col) or "") == "":
                    updated[col] = new_row.get(col)
                    changed = True
                continue
            if not _close_enough(new_val, old_val):
                conflicts.append(f"{col}: 已有 {old_val} vs 新算 {new_val}")
        if conflicts:
            return rows, False, [{
                "code": "index_daily_row_conflict",
                "reason": f"{path.name} 已有 {day} 行但与本次计算不一致：{'; '.join(conflicts)}",
            }]
        if changed:
            rows = list(rows)
            rows[existing_idx] = updated
        return rows, changed, []
    new_clean = {col: (new_row.get(col) or "") for col in header}
    # 保持日期升序
    insert_at = len(rows)
    for i, r in enumerate(rows):
        if str(r.get(key) or "") > day:
            insert_at = i
            break
    rows = list(rows)
    rows.insert(insert_at, new_clean)
    return rows, True, []


def update_raw_levels(
    day: str,
    *,
    raw_levels_path: Path | str | None = None,
    raw_yield_path: Path | str | None = None,
    bundle: Mapping[str, Any] | None = None,
    fetcher: Callable[[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """把指定交易日的指数日线补齐到 raw_levels.csv（以及 raw_yield_10y.csv）。幂等、原子写。"""
    try:
        date.fromisoformat(day)
    except ValueError:
        return {"ok": False, "status": "failed", "day": day,
                "failures": [{"code": "index_daily_update_failed", "reason": f"日期格式非法: {day!r}"}]}
    levels_path = Path(raw_levels_path) if raw_levels_path is not None else default_raw_levels_path()
    yield_path = Path(raw_yield_path) if raw_yield_path is not None else default_raw_yield_path()
    base: dict[str, Any] = {
        "ok": False, "status": "failed", "day": day, "previous_day": None,
        "raw_levels_path": str(levels_path), "raw_yield_path": str(yield_path),
        "updated": False, "raw_levels_changed": False, "raw_yield_changed": False,
        "values": None, "previous_values": None, "failures": [],
        "sources": {
            "csindex_index_perf": [c for c, _ in CSINDEX_COLUMNS],
            "sina_kline_399673": "https://money.finance.sina.com.cn/...sz399673",
            "eastmoney_treasury_yield": "RPTA_WEB_TREASURYYIELD/EMM00166466",
        },
    }
    if not levels_path.exists():
        base["failures"] = [{"code": "index_daily_update_failed",
                             "reason": f"raw_levels 文件不存在: {levels_path}"}]
        return base
    header, rows = _read_csv(levels_path)
    if header != RAW_LEVELS_HEADER:
        base["failures"] = [{"code": "index_daily_update_failed",
                             "reason": f"raw_levels 表头与预期不一致: {header}"}]
        return base
    prior = sorted((r for r in rows if str(r.get("date") or "") < day), key=lambda r: r["date"])
    if not prior:
        base["failures"] = [{"code": "index_daily_update_failed",
                             "reason": f"raw_levels 找不到 {day} 之前的上一交易日"}]
        return base
    prev_row = prior[-1]
    prev_day = prev_row["date"]
    base["previous_day"] = prev_day
    base["previous_values"] = {k: prev_row.get(k) for k in RAW_LEVELS_HEADER if k != "date"}

    yield_header: list[str] = []
    yield_rows: list[dict[str, str]] = []
    prev_yield_pct: float | None = None
    if yield_path.exists():
        yield_header, yield_rows = _read_csv(yield_path)
        if yield_header != RAW_YIELD_HEADER:
            base["failures"] = [{"code": "index_daily_update_failed",
                                 "reason": f"raw_yield_10y 表头与预期不一致: {yield_header}"}]
            return base
        for r in yield_rows:
            if r.get("date") == prev_day:
                prev_yield_pct = _float_or_none(r.get("china_10y_yield_pct"))
                break
    else:
        base["failures"] = [{"code": "index_daily_update_failed",
                             "reason": f"raw_yield_10y 文件不存在: {yield_path}"}]
        return base

    if bundle is None:
        try:
            bundle = (fetcher or fetch_index_bundle)(prev_day, day)
        except Exception as exc:  # noqa: BLE001
            base["failures"] = [{"code": "index_daily_fetch_failed",
                                 "reason": f"指数日线抓取异常: {type(exc).__name__}: {exc}"}]
            return base
    row, failures = build_index_row(prev_day, prev_row, prev_yield_pct, day, bundle)
    if failures or row is None:
        base["failures"] = failures or [{"code": "index_daily_update_failed", "reason": "指数行构建失败"}]
        return base
    base["values"] = {k: v for k, v in row.items() if k != "date"}

    new_rows, levels_changed, merge_failures = _merge_csv_row(levels_path, header, rows, row)
    if merge_failures:
        base["failures"] = merge_failures
        return base
    yield_row = {"date": day, "china_10y_yield_pct": _num_text(float((bundle.get("yield_10y_pct") or {})[day]))}
    new_yield_rows, yield_changed, yield_failures = _merge_csv_row(
        yield_path, yield_header, yield_rows, yield_row)
    if yield_failures:
        base["failures"] = yield_failures
        return base

    if levels_changed:
        _write_csv_atomic(levels_path, header, new_rows)
    if yield_changed:
        _write_csv_atomic(yield_path, yield_header, new_yield_rows)
    base.update({
        "ok": True,
        "status": "ok" if (levels_changed or yield_changed) else "already_up_to_date",
        "updated": bool(levels_changed or yield_changed),
        "raw_levels_changed": bool(levels_changed),
        "raw_yield_changed": bool(yield_changed),
        "raw_yield_value_pct": float((bundle.get("yield_10y_pct") or {})[day]),
    })
    return base
