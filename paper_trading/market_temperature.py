# -*- coding: utf-8 -*-
"""市场体温（只读仪表盘数据，描述性，不参与任何买卖判断）。

数据口径与验证结论来源：
- 四项温度、方向、量能五分位窗口：docs/market_temperature_measure_v2.md（2026-12-24 只读测量）
- 量能五项：/home/trae/stockpassion/research/finance_data_probe/scripts/volume_reading.py（report_v2/v3）
- 1250 交易日滚动分位、<= 当日值占比 ×100：与 report_v2/v3 一致

硬约束（本模块只做描述层，判定层零改动）：
- 只读 value_market.db（mode=ro），不写库、不重跑历史任务。
- 成交额只用 raw_bars.amount；该字段自 2021-01-04 起有值，历史不足（四项未各自凑满
  1250 个有效交易日）时明确返回“查不到”，不用成交量顶替、不估算、不回填。
- 温度 T = (成交额分位 + 涨停结构分位 + 涨停溢价分位 + 上涨家数占比分位) / 4，
  仅四项都为有效观测时才合成；方向（沪深300全收益 20 日涨跌幅符号）只标注，不进温度。
- 本模块输出不得被 v2 或 A 腿任何买卖分支引用（红线）。
"""

from __future__ import annotations

import csv
import json
import sqlite3
from bisect import bisect_left, bisect_right
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable, Mapping

from stockpassion import judgment_gate as JG

from . import config as C

HISTORY_START = "2021-01-04"      # raw_bars.amount 首个有值交易日（report_v3 §五.3）
PERCENTILE_WINDOW = 1250          # 过去 1250 个有效交易日滚动分位
COVERAGE_MIN = 0.95               # 成交额覆盖率门槛（与 report_v2/v3 一致）
BUCKET_COLD_MAX = 100.0 / 3.0     # 偏冷/中性分界（仅用于呈现标注；判定口径仍在 _temperature_block 内，数值不变）
BUCKET_HOT_MIN = 200.0 / 3.0      # 中性/偏热分界
HISTORY_TABLE_DAYS = 20           # 页面「过去 20 个交易日」序列长度
BENCHMARK_DEFAULT = C.repo_root() / "tests" / "fixtures" / "paper_trading" / "raw" / "raw_levels.csv"

DISCLAIMER = "这套指标没有通过验证，只能说明现在有多热闹，不能当作买卖依据。"
VALIDATION_NOTE = (
    "已做过的复核：六格样本全部不足 30（冷涨 0 / 冷跌 5 / 中涨 8 / 中跌 13 / 热涨 16 / 热跌 3），"
    "核心假设（热+跌之后 60 日最大回撤中位数比热+涨大至少 5 个百分点且两格各自满 30）未成立；"
    "龙虎榜机构指标分段后也跌破门槛。只能描述，不可用于调参或影响仓位。"
)
INSTITUTION_LHB_NOTE = "机构/龙虎榜指标需要每日抓外部数据，本版不接入页面，只在验证报告里保留。"

SAMPLE_DEFINITION = (
    "四项变量：成交额（20 日均值，分位）、涨停结构 (涨停家数-跌停家数)/分母、"
    "涨停溢价（昨日涨停股今日平均涨跌幅）、上涨家数占比（20 日均值）；"
    "每项各自取过去 1250 个有效交易日（含当日，<= 当日值占比 ×100）分位，四项都有才合成温度 T。"
)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _is_st(intervals: Iterable[tuple[str, str | None]], day: str) -> bool:
    # 与 market_temperature_measure_v2 口径一致：start_date <= day <= end_date（end 为空表示持续）
    for start, end in intervals:
        if start <= day and (end is None or day <= end):
            return True
    return False


def _load_stock_meta(conn: sqlite3.Connection) -> tuple[dict[str, str], dict[str, str], dict[str, list[tuple[str, str | None]]]]:
    boards: dict[str, str] = {}
    list_dates: dict[str, str] = {}
    risks: dict[str, list[tuple[str, str | None]]] = defaultdict(list)
    if _table_exists(conn, "stocks"):
        for code, board in conn.execute("SELECT code, board FROM stocks"):
            boards[code] = board or ""
    if _table_exists(conn, "stock_life"):
        for code, list_date in conn.execute("SELECT code, list_date FROM stock_life"):
            if list_date:
                list_dates[code] = list_date
    if _table_exists(conn, "risk_status"):
        for code, start, end, typ in conn.execute(
                "SELECT code, start_date, end_date, type FROM risk_status"):
            if typ in ("ST", "*ST") and start:
                risks[code].append((start, end))
    return boards, list_dates, risks


def _load_ex_rights(conn: sqlite3.Connection, start: str, end: str) -> dict[tuple[str, str], tuple[float, float, float, float, float]]:
    """按 (code, ex_date) 聚合除权参数，返回 (cash, share_ratio, rights_ratio, rights_cost, denom)。

    优先取 verification_json.ex_rights，缺失时回退旧列（与 measure_v2 一致）。
    """
    if not _table_exists(conn, "corporate_actions"):
        return {}
    grouped: dict[tuple[str, str], list[tuple[Any, ...]]] = defaultdict(list)
    for row in conn.execute(
            "SELECT code, ex_date, action_type, cash_per_share, share_ratio, rights_price, "
            "rights_ratio, verification_json FROM corporate_actions "
            "WHERE ex_date >= ? AND ex_date <= ? ORDER BY code, ex_date",
            (start, end)):
        grouped[(row[0], row[1])].append(row)
    out: dict[tuple[str, str], tuple[float, float, float, float, float]] = {}
    for (code, ex_date), acts in grouped.items():
        cash = share_ratio = rights_ratio = rights_cost = 0.0
        non_applicable = False
        for a in acts:
            atype, cps, sr, rp, rr, vj = a[2], a[3], a[4], a[5], a[6], a[7]
            try:
                ver = json.loads(vj or "{}")
            except (TypeError, ValueError):
                ver = {}
            if ver.get("non_applicable"):
                non_applicable = True
            exr = ver.get("ex_rights") or {}
            if atype == "cash_dividend":
                v = exr.get("cash_per_share")
                cash += float(v if v is not None else (cps or 0.0))
            elif atype in ("bonus_share", "transfer_share"):
                key = "bonus_ratio" if atype == "bonus_share" else "transfer_ratio"
                v = exr.get(key)
                if v is None and not non_applicable:
                    v = sr
                share_ratio += float(v or 0.0)
            elif atype == "rights_issue":
                r2 = float(rr or 0.0)
                rights_ratio += r2
                rights_cost += r2 * float(rp or 0.0)
        denom = 1.0 + share_ratio + rights_ratio
        if denom > 0:
            out[(code, ex_date)] = (cash, share_ratio, rights_ratio, rights_cost, denom)
    return out


def _seed_prev_close(conn: sqlite3.Connection, start: str) -> tuple[dict[str, float], dict[str, str]]:
    """用 raw_bars_2018_2020 的最后收盘价给 2021 年初接上前收盘（不用其成交额）。"""
    prev_close: dict[str, float] = {}
    prev_date: dict[str, str] = {}
    if not _table_exists(conn, "raw_bars_2018_2020"):
        return prev_close, prev_date
    rows = conn.execute(
        "SELECT r.code, r.trade_date, r.close FROM raw_bars_2018_2020 r "
        "WHERE r.trade_date = (SELECT MAX(trade_date) FROM raw_bars_2018_2020 "
        "WHERE code = r.code AND trade_date < ?)", (start,))
    for code, trade_date, close in rows:
        if close is not None and close > 0:
            prev_close[code] = float(close)
            prev_date[code] = trade_date
    return prev_close, prev_date


def _ex_reference_cents(prev_close: float, event: tuple[float, float, float, float, float]) -> int | None:
    cash, share_ratio, rights_ratio, rights_cost, denom = event
    raw = (float(prev_close) - cash + rights_cost) / denom
    if raw <= 0:
        return None
    dec = Decimal(str(raw)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    cents = int(dec * 100)
    return cents if cents > 0 else None


def _rolling_percentile(series: Mapping[str, float], window: int = PERCENTILE_WINDOW) -> dict[str, float]:
    """过去 window 个有效观测(含当日) <= 当日值占比 ×100；不足 window 个不输出。"""
    dates = sorted(series)
    vals = [series[d] for d in dates]
    out: dict[str, float] = {}
    for i in range(window - 1, len(vals)):
        window_vals = sorted(vals[i - window + 1:i + 1])
        rank = bisect_right(window_vals, vals[i])
        out[dates[i]] = rank / window * 100.0
    return out


def _load_benchmark(path: Path) -> dict[str, float]:
    out: dict[str, float] = {}
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            day = (row.get("date") or "").strip()
            raw = (row.get("H00300_total_return") or "").strip()
            if not day or not raw:
                continue
            try:
                out[day] = float(raw)
            except ValueError:
                continue
    return out


def _compute_daily(conn: sqlite3.Connection, up_to: str) -> dict[str, Any]:
    boards, list_dates, risks = _load_stock_meta(conn)
    ex_events = _load_ex_rights(conn, HISTORY_START, up_to)
    prev_close, prev_date = _seed_prev_close(conn, HISTORY_START)

    cal_pre: list[str] = []
    if _table_exists(conn, "raw_bars_2018_2020"):
        cal_pre = [r[0] for r in conn.execute(
            "SELECT DISTINCT trade_date FROM raw_bars_2018_2020 WHERE trade_date < ? "
            "ORDER BY trade_date", (HISTORY_START,))]
    cal_raw = [r[0] for r in conn.execute(
        "SELECT DISTINCT trade_date FROM raw_bars WHERE trade_date >= ? AND trade_date <= ? "
        "ORDER BY trade_date", (HISTORY_START, up_to))]
    cal = sorted(set(cal_pre) | set(cal_raw))
    cal_idx = {d: i for i, d in enumerate(cal)}
    cal_raw_idx = {d: i for i, d in enumerate(cal_raw)}

    elig_date: dict[str, str] = {}
    for code, ld in list_dates.items():
        i0 = bisect_left(cal, ld)
        j = i0 + 59  # 上市满 60 个交易日（含上市首日）
        if j < len(cal):
            elig_date[code] = cal[j]

    d_sum: dict[str, float] = defaultdict(float)
    d_nrows: dict[str, int] = defaultdict(int)
    d_namt: dict[str, int] = defaultdict(int)
    s2_up: dict[str, int] = defaultdict(int)
    s2_down: dict[str, int] = defaultdict(int)
    s2_den: dict[str, int] = defaultdict(int)
    s3_sum: dict[str, float] = defaultdict(float)
    s3_used: dict[str, int] = defaultdict(int)
    s4_adv: dict[str, int] = defaultdict(int)
    s4_den: dict[str, int] = defaultdict(int)

    prev_limit_up: dict[str, bool] = {}
    cur = conn.cursor()
    # 按主键 (code, trade_date) 顺序扫描，避免全表排序与巨额内存占用
    q = cur.execute(
        "SELECT code, trade_date, close, amount FROM raw_bars "
        "WHERE trade_date >= ? AND trade_date <= ? ORDER BY code, trade_date",
        (HISTORY_START, up_to))
    for code, day, close, amount in q:
        if day not in cal_raw_idx:
            continue
        d_nrows[day] += 1
        if amount is not None:
            d_sum[day] += float(amount)
            d_namt[day] += 1
        pc = prev_close.get(code)
        ref_cents: int | None = None
        if pc is not None and pc > 0:
            ev = ex_events.get((code, day))
            if ev is not None:
                ref_cents = _ex_reference_cents(pc, ev)
            else:
                ref_cents = int(round(pc * 100))
        close_cents = int(round(float(close) * 100)) if close is not None else None
        pi = cal_idx.get(day)
        yday = cal[pi - 1] if pi is not None and pi > 0 else None
        if ref_cents is not None and close_cents is not None:
            s4_den[day] += 1
            if close_cents > ref_cents:
                s4_adv[day] += 1
            if prev_date.get(code) == yday and prev_limit_up.get(code):
                s3_used[day] += 1
                s3_sum[day] += (float(close) / (ref_cents / 100.0) - 1.0) * 100.0
        is_limit_up_today = False
        ed = elig_date.get(code)
        listed_ok = ed is not None and day >= ed
        st_today = False
        rv = risks.get(code)
        if rv:
            st_today = _is_st(rv, day)
        if ref_cents is not None and close_cents is not None and listed_ok and not st_today:
            s2_den[day] += 1
            board = boards.get(code, "")
            # 涨跌停幅度沿用 repo value_v2 engine._limit_rate（ST 已剔除，20%/10%）
            rate_pct = 20 if board in ("创业板", "科创板") else 10
            up_cents = (ref_cents * (100 + rate_pct) + 50) // 100
            down_cents = (ref_cents * (100 - rate_pct) + 50) // 100
            if close_cents >= up_cents:
                s2_up[day] += 1
                is_limit_up_today = True
            elif close_cents <= down_cents:
                s2_down[day] += 1
        if close is not None:
            prev_close[code] = float(close)
            prev_date[code] = day
            prev_limit_up[code] = is_limit_up_today
        else:
            prev_limit_up[code] = False

    # ---------- 日度序列与分位 ----------
    s1_raw: dict[str, float] = {}
    for d in cal_raw:
        if d_nrows.get(d) and d_namt.get(d, 0) / d_nrows[d] >= COVERAGE_MIN:
            s1_raw[d] = d_sum[d]
    s1_dates = [d for d in cal_raw if d in s1_raw]
    s1_vals = [s1_raw[d] for d in s1_dates]
    s1_ma: dict[str, float] = {}
    for i in range(19, len(s1_dates)):
        s1_ma[s1_dates[i]] = sum(s1_vals[i - 19:i + 1]) / 20.0

    s4_raw: dict[str, float] = {}
    for d in cal_raw:
        if s4_den.get(d, 0) > 0:
            s4_raw[d] = s4_adv[d] / s4_den[d]
    s4_dates = [d for d in cal_raw if d in s4_raw]
    s4_vals = [s4_raw[d] for d in s4_dates]
    s4_ma: dict[str, float] = {}
    for i in range(19, len(s4_dates)):
        s4_ma[s4_dates[i]] = sum(s4_vals[i - 19:i + 1]) / 20.0

    s2_struct: dict[str, float] = {}
    for d in cal_raw:
        if s2_den.get(d, 0) > 0:
            s2_struct[d] = (s2_up[d] - s2_down[d]) / s2_den[d]
    s3_avg: dict[str, float] = {}
    for d in cal_raw:
        if s3_used.get(d, 0) > 0:
            s3_avg[d] = s3_sum[d] / s3_used[d]

    p1 = _rolling_percentile(s1_ma)
    p2 = _rolling_percentile(s2_struct)
    p3 = _rolling_percentile(s3_avg)
    p4 = _rolling_percentile(s4_ma)

    return {
        "boards": boards,
        "cal": cal,
        "cal_idx": cal_idx,
        "cal_raw": cal_raw,
        "cal_raw_idx": cal_raw_idx,
        "ex_events": ex_events,
        "d_sum": d_sum, "d_nrows": d_nrows, "d_namt": d_namt,
        "s1_raw": s1_raw, "s1_dates": s1_dates, "s1_vals": s1_vals, "s1_ma": s1_ma,
        "s2_up": s2_up, "s2_down": s2_down, "s2_den": s2_den, "s2_struct": s2_struct,
        "s3_sum": s3_sum, "s3_used": s3_used, "s3_avg": s3_avg,
        "s4_adv": s4_adv, "s4_den": s4_den, "s4_raw": s4_raw, "s4_ma": s4_ma,
        "p1": p1, "p2": p2, "p3": p3, "p4": p4,
    }


def _direction_block(day: str, cal: list[str], cal_idx: Mapping[str, int],
                     bench: Mapping[str, float]) -> dict[str, Any]:
    if day not in cal_idx:
        return {"available": False, "sign": None, "ret20_pct": None,
                "date": day, "base_date": None, "status": "查不到",
                "reason": f"查不到：{day} 不在交易日历中"}
    i = cal_idx[day]
    if i < 20:
        return {"available": False, "sign": None, "ret20_pct": None,
                "date": day, "base_date": None, "status": "查不到",
                "reason": "查不到：20 个交易日前没有可比的沪深300全收益数据"}
    base_date = cal[i - 20]
    if day not in bench or base_date not in bench or bench[base_date] == 0:
        return {"available": False, "sign": None, "ret20_pct": None,
                "date": day, "base_date": base_date, "status": "查不到",
                "reason": f"查不到：沪深300全收益在 {day} 或 {base_date} 没有数值"}
    ret = (bench[day] / bench[base_date] - 1.0) * 100.0
    sign = "up" if ret > 0 else ("down" if ret < 0 else "flat")
    return {"available": True, "sign": sign, "ret20_pct": round(ret, 6),
            "date": day, "base_date": base_date, "status": "ok", "reason": None}


def _temperature_block(day: str, series: Mapping[str, Any], bench: Mapping[str, float]) -> tuple[dict[str, Any], dict[str, Any]]:
    p1, p2, p3, p4 = series["p1"], series["p2"], series["p3"], series["p4"]
    cal = series["cal"]
    cal_idx = series["cal_idx"]
    direction = _direction_block(day, cal, cal_idx, bench)
    has_all = all(day in p for p in (p1, p2, p3, p4))
    if not has_all:
        missing = []
        if day not in p1:
            missing.append("成交额")
        if day not in p2:
            missing.append("涨停结构")
        if day not in p3:
            missing.append("涨停溢价")
        if day not in p4:
            missing.append("上涨家数占比")
        reasons = []
        if day < HISTORY_START:
            reasons.append(f"成交额字段自 {HISTORY_START} 起才有值")
        elif day not in series["cal_raw_idx"]:
            reasons.append(f"{day} 不在库内行情日期中（非交易日或数据尚未更新）")
        else:
            # 分别说明各项缺的是历史还是当日数据
            if day not in series["s1_raw"]:
                cov = (series["d_namt"].get(day, 0) / series["d_nrows"][day]) if series["d_nrows"].get(day) else 0.0
                if cov < COVERAGE_MIN:
                    reasons.append(f"当日成交额覆盖不足（{cov * 100:.2f}% < {COVERAGE_MIN * 100:.0f}%）")
            if day in series["s1_raw"] and day not in series["s1_ma"]:
                reasons.append("成交额 20 日均值历史不足 20 日")
            if day not in p1 and day in series["s1_ma"]:
                obs = sum(1 for d in series["s1_ma"] if d <= day)
                reasons.append(f"成交额分位需要 {PERCENTILE_WINDOW} 个有效交易日，当前只有 {obs} 个（历史不足）")
            if day not in p2:
                reasons.append("涨停结构分位历史不足或当日无可算样本")
            if day not in p3:
                reasons.append("涨停溢价分位历史不足或当日无可算样本")
            if day not in p4:
                reasons.append("上涨家数占比分位历史不足或当日无可算样本")
        reason = "查不到：" + ("；".join(dict.fromkeys(reasons)) if reasons else "四项分位未同时齐备")
        if day < HISTORY_START:
            gate = JG.check_field_start("stock_amount", day, scope="market_temperature")
        elif day not in series["cal_raw_idx"]:
            gate = JG.gate_primary_missing(
                "主指标缺失：" + reason, scope="market_temperature",
                missing_components=missing)
        else:
            obs = sum(1 for d in series["s1_ma"] if d <= day)
            if (day not in p1 and day in series["s1_ma"]) or (
                    all(day in series[k] for k in ("s1_raw",)) and obs < PERCENTILE_WINDOW):
                gate = JG.check_sample_size(obs, min_n=PERCENTILE_WINDOW,
                                            scope="market_temperature_percentile")
            elif any(day not in p for p in (p1, p2, p3, p4)) and obs < PERCENTILE_WINDOW:
                gate = JG.check_sample_size(obs, min_n=PERCENTILE_WINDOW,
                                            scope="market_temperature_percentile")
            else:
                gate = JG.gate_primary_missing(
                    "主指标缺失：" + reason, scope="market_temperature",
                    missing_components=missing)
        block = {
            "available": False,
            "status": "查不到",
            "enough_history": False,
            "value": None,
            "bucket": None,
            "reason": reason,
            "reason_code": gate.reason_code,
            "reason_label": gate.reason_label,
            "judgment_gate": gate.to_dict(),
            "missing_components": missing,
            "components": {
                "turnover": {"percentile": None, "raw_value_yuan": series["s1_ma"].get(day)},
                "limit_structure": {"percentile": None, "raw_value": series["s2_struct"].get(day),
                                    "limit_up_n": series["s2_up"].get(day) if day in series["s2_den"] else None,
                                    "limit_down_n": series["s2_down"].get(day) if day in series["s2_den"] else None,
                                    "den": series["s2_den"].get(day) if day in series["s2_den"] else None},
                "limit_premium": {"percentile": None, "raw_value_pct": series["s3_avg"].get(day),
                                  "used_n": series["s3_used"].get(day) if day in series["s3_used"] else None,
                                  "prev_limit_up_n": _prev_limit_up(day, series)},
                "breadth": {"percentile": None, "raw_value": series["s4_ma"].get(day),
                            "adv_n": series["s4_adv"].get(day) if day in series["s4_den"] else None,
                            "den": series["s4_den"].get(day) if day in series["s4_den"] else None,
                            "adv_share": series["s4_raw"].get(day)},
            },
        }
        return block, direction

    c1 = round(p1[day], 2)
    c2 = round(p2[day], 2)
    c3 = round(p3[day], 2)
    c4 = round(p4[day], 2)
    t_val = round((p1[day] + p2[day] + p3[day] + p4[day]) / 4.0, 2)
    if t_val < BUCKET_COLD_MAX:
        bucket = "cold"
    elif t_val <= BUCKET_HOT_MIN:
        bucket = "mid"
    else:
        bucket = "hot"
    prev_idx = series["cal_raw_idx"].get(day)
    prev_day = series["cal_raw"][prev_idx - 1] if prev_idx is not None and prev_idx > 0 else None
    block = {
        "available": True,
        "status": "ok",
        "enough_history": True,
        "value": t_val,
        "bucket": bucket,
        "reason": None,
        "reason_code": None,
        "reason_label": None,
        "judgment_gate": JG.ok(scope="market_temperature").to_dict(),
        "missing_components": [],
        "components": {
            "turnover": {"percentile": c1, "raw_value_yuan": round(series["s1_ma"][day], 2)},
            "limit_structure": {
                "percentile": c2,
                "raw_value": round(series["s2_struct"][day], 6),
                "limit_up_n": series["s2_up"][day],
                "limit_down_n": series["s2_down"][day],
                "den": series["s2_den"][day],
            },
            "limit_premium": {
                "percentile": c3,
                "raw_value_pct": round(series["s3_avg"][day], 4),
                "used_n": series["s3_used"][day],
                "prev_limit_up_n": series["s2_up"].get(prev_day) if prev_day else None,
            },
            "breadth": {
                "percentile": c4,
                "raw_value": round(series["s4_ma"][day], 7),
                "adv_n": series["s4_adv"][day],
                "den": series["s4_den"][day],
                "adv_share": round(series["s4_raw"][day], 6),
            },
        },
    }
    return block, direction


def _prev_limit_up(day: str, series: Mapping[str, Any]) -> int | None:
    idx = series["cal_raw_idx"].get(day)
    if idx is None or idx <= 0:
        return None
    prev_day = series["cal_raw"][idx - 1]
    if prev_day not in series["s2_den"]:
        return None
    return int(series["s2_up"].get(prev_day, 0))


def _volume_readings_for(dates: list[str], values: list[float], target: str) -> dict[str, Any]:
    """在质量合格的日度成交额序列上计算 target 当天五项读数（与 report_v2/v3 一致）。"""
    if target not in dates:
        return {"available": False, "status": "查不到", "reason": f"查不到：{target} 不在质量合格的成交额序列中"}
    i = dates.index(target)
    out: dict[str, Any] = {"available": True, "status": "完整覆盖", "reason": None}
    out["turnover_yuan"] = round(values[i], 2)
    if i >= 19:
        ma20 = sum(values[i - 19:i + 1]) / 20.0
        out["ma20_yuan"] = round(ma20, 2)
    else:
        ma20 = None
        out["ma20_yuan"] = None
    if i >= 249:
        ma250 = sum(values[i - 249:i + 1]) / 250.0
        out["ma250_yuan"] = round(ma250, 2)
    else:
        ma250 = None
        out["ma250_yuan"] = None
    out["rel_volume_20_over_250"] = round(ma20 / ma250, 6) if (ma20 and ma250) else None

    year = target[:4]
    ytd: list[tuple[str, float]] = []
    for j, d in enumerate(dates):
        if d[:4] == year and d <= target and j >= 19:
            ytd.append((d, sum(values[j - 19:j + 1]) / 20.0))
    if ma20 is not None and ytd:
        cnt = sum(1 for _d, v in ytd if v <= ma20)
        out["ytd_percentile_ma20"] = round(cnt / len(ytd) * 100.0, 4)
        out["ytd_percentile_N"] = len(ytd)
        out["ytd_percentile_range"] = [ytd[0][0], ytd[-1][0]]
        out["ytd_percentile_count_le"] = cnt
    else:
        out["ytd_percentile_ma20"] = None
        out["ytd_percentile_N"] = len(ytd)
        out["ytd_percentile_range"] = [ytd[0][0], ytd[-1][0]] if ytd else None
        out["ytd_percentile_count_le"] = None

    for k in (5, 20, 60):
        if i - k >= 0:
            out[f"chg_{k}d_pct"] = round((values[i] / values[i - k] - 1.0) * 100.0, 4)
            out[f"chg_{k}d_base_date"] = dates[i - k]
        else:
            out[f"chg_{k}d_pct"] = None
            out[f"chg_{k}d_base_date"] = None
    out["missing_fields"] = [
        k for k in ("ma20_yuan", "ma250_yuan", "ytd_percentile_ma20", "rel_volume_20_over_250",
                    "chg_5d_pct", "chg_20d_pct", "chg_60d_pct") if out.get(k) is None]
    if out["missing_fields"]:
        out["status"] = "历史不足"
        out["reason"] = "历史不足（需要至少 250 个交易日或对应窗口）"
    return out


def _volume_block(day: str, series: Mapping[str, Any]) -> dict[str, Any]:
    dates = series["s1_dates"]
    vals = series["s1_vals"]
    base: dict[str, Any] = {
        "date": day,
        "available": False,
        "status": "查不到",
        "source": "raw_bars.amount（只读 value_market.db；2021-01-04 起有值）",
        "coverage_threshold": COVERAGE_MIN,
        "coverage": None,
        "n_amt": None,
        "n_rows": None,
        "reason": None,
        "turnover_yuan": None,
        "ma20_yuan": None,
        "ma250_yuan": None,
        "rel_volume_20_over_250": None,
        "ytd_percentile_ma20": None,
        "ytd_percentile_N": None,
        "ytd_percentile_range": None,
        "ytd_percentile_count_le": None,
        "chg_5d_pct": None,
        "chg_5d_base_date": None,
        "chg_20d_pct": None,
        "chg_20d_base_date": None,
        "chg_60d_pct": None,
        "chg_60d_base_date": None,
        "missing_fields": [],
        "reason_code": None,
        "reason_label": None,
        "judgment_gate": None,
    }
    all_raw_dates = series["cal_raw"]
    if day < HISTORY_START:
        field_gate = JG.check_field_start("stock_amount", day, scope="market_temperature_volume")
        base["reason_code"] = field_gate.reason_code
        base["reason_label"] = field_gate.reason_label
        base["judgment_gate"] = field_gate.to_dict()
    if not all_raw_dates or day < all_raw_dates[0] or day > all_raw_dates[-1]:
        rng = f"{all_raw_dates[0]}..{all_raw_dates[-1]}" if all_raw_dates else "无数据"
        base["reason"] = f"查不到：{day} 不在 raw_bars 数据范围内（可用范围 {rng}）"
        if base["judgment_gate"] is None:
            gate = JG.gate_primary_missing(
                "主指标缺失：" + base["reason"], scope="market_temperature_volume")
            base["reason_code"] = gate.reason_code
            base["reason_label"] = gate.reason_label
            base["judgment_gate"] = gate.to_dict()
        return base
    n_rows = series["d_nrows"].get(day, 0)
    n_amt = series["d_namt"].get(day, 0)
    cov = (n_amt / n_rows) if n_rows else 0.0
    base["coverage"] = round(cov, 4)
    base["n_amt"] = n_amt
    base["n_rows"] = n_rows
    if n_rows == 0:
        base["reason"] = f"查不到：{day} 库内无行情行"
        gate = JG.gate_primary_missing(
            "主指标缺失：" + base["reason"], scope="market_temperature_volume")
        base["reason_code"] = gate.reason_code
        base["reason_label"] = gate.reason_label
        base["judgment_gate"] = gate.to_dict()
        return base
    if cov < COVERAGE_MIN:
        last_complete = None
        for d in dates:
            if d <= day:
                last_complete = d
        base.update({
            "status": "不完整覆盖",
            "available": False,
            "last_complete_coverage_date": last_complete,
            "reason": (f"{day} 成交额覆盖率 {cov * 100:.2f}%（{n_amt}/{n_rows}）"
                       f" < {COVERAGE_MIN * 100:.0f}%，判为不完整覆盖；不输出五项读数，"
                       f"上一完整覆盖交易日为 {last_complete}。"),
        })
        gate = JG.gate_primary_missing(
            "主指标缺失：" + base["reason"], scope="market_temperature_volume",
            coverage=round(cov, 4))
        base["reason_code"] = gate.reason_code
        base["reason_label"] = gate.reason_label
        base["judgment_gate"] = gate.to_dict()
        return base
    r = _volume_readings_for(dates, vals, day)
    if not r.get("available"):
        base.update(r)
        if r.get("status") == "历史不足":
            idx = dates.index(day) if day in dates else 0
            gate = JG.check_sample_size(
                idx + 1 if day in dates else 0, min_n=250,
                scope="market_temperature_volume_history")
        else:
            gate = JG.gate_primary_missing(
                "主指标缺失：" + str(r.get("reason") or "成交额读数查不到"),
                scope="market_temperature_volume")
        base["reason_code"] = gate.reason_code
        base["reason_label"] = gate.reason_label
        base["judgment_gate"] = gate.to_dict()
        return base
    base.update(r)
    base["available"] = bool(r.get("status") != "历史不足")
    if base["available"]:
        gate = JG.ok(scope="market_temperature_volume")
    else:
        idx = dates.index(day) if day in dates else 0
        gate = JG.check_sample_size(
            idx + 1 if day in dates else 0, min_n=250,
            scope="market_temperature_volume_history")
    base["reason_code"] = gate.reason_code
    base["reason_label"] = gate.reason_label
    base["judgment_gate"] = gate.to_dict()
    return base


def compute_market_temperature(
    day: str | None = None,
    *,
    db_path: Path | str | None = None,
    benchmark_path: Path | str | None = None,
) -> dict[str, Any]:
    """输入一个交易日，输出市场体温、四项分位、方向与量能五项（全部只读、描述性）。

    - day=None 时取库内最新交易日；若该日数据不全，target 结果标“查不到”，同时给出
      latest 中最新可算的温度/量能日期（不挪日、不估算）。
    - db_path 默认 config.VALUE_MARKET_DB_PATH；benchmark_path 默认仓库内 raw_levels.csv。
    """
    db = Path(db_path) if db_path is not None else C.VALUE_MARKET_DB_PATH
    bench_path = Path(benchmark_path) if benchmark_path is not None else BENCHMARK_DEFAULT
    if not db.exists():
        raise FileNotFoundError(f"数据库不存在：{db}")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        max_row = conn.execute("SELECT MAX(trade_date) FROM raw_bars").fetchone()
        max_db_date = max_row[0] if max_row and max_row[0] else None
        if day is None:
            if not max_db_date:
                raise ValueError("raw_bars 无数据，无法确定交易日")
            target = max_db_date
        else:
            target = day
        up_to = target if (not max_db_date or target <= max_db_date) else max_db_date
        series = _compute_daily(conn, up_to)
    finally:
        conn.close()
    bench = _load_benchmark(bench_path)

    # ---- 目标日 ----
    temp_block, direction_block = _temperature_block(target, series, bench)
    volume_block = _volume_block(target, series)

    # ---- 最新可算日（≤ target）----
    p1, p2, p3, p4 = series["p1"], series["p2"], series["p3"], series["p4"]
    t_dates = [d for d in series["cal_raw"]
               if d <= target and d in p1 and d in p2 and d in p3 and d in p4]
    latest_t_date = t_dates[-1] if t_dates else None
    if latest_t_date:
        latest_temp, latest_dir = _temperature_block(latest_t_date, series, bench)
    else:
        no_latest_gate = JG.gate_insufficient_sample(
            0, min_n=PERCENTILE_WINDOW, scope="market_temperature",
            reason="样本不足：截至目标日，四项分位从未同时凑满 1250 个有效交易日")
        latest_temp, latest_dir = {
            "available": False, "status": "查不到", "enough_history": False, "value": None,
            "bucket": None, "reason": "查不到：截至目标日，四项分位从未同时凑满 1250 个有效交易日",
            "reason_code": no_latest_gate.reason_code,
            "reason_label": no_latest_gate.reason_label,
            "judgment_gate": no_latest_gate.to_dict(),
            "missing_components": [], "components": {},
        }, {"available": False, "sign": None, "ret20_pct": None, "date": target,
             "base_date": None, "status": "查不到", "reason": "查不到：暂无可用温度日期"}

    v_dates = [d for d in series["s1_dates"] if d <= target]
    latest_v_date = v_dates[-1] if v_dates else None
    if latest_v_date:
        latest_volume = _volume_block(latest_v_date, series)
    else:
        no_vol_gate = JG.gate_insufficient_sample(
            0, min_n=250, scope="market_temperature_volume",
            reason="样本不足：截至目标日没有可用的成交额序列")
        latest_volume = {
            "date": None, "available": False, "status": "查不到",
            "reason": "查不到：截至目标日没有可用的成交额序列",
            "reason_code": no_vol_gate.reason_code,
            "reason_label": no_vol_gate.reason_label,
            "judgment_gate": no_vol_gate.to_dict(),
        }

    first_t_date = t_dates[0] if t_dates else None

    # ---- 过去 20 个完整温度日：逐日序列（页面仪表盘/表格/迷你图共用；只做呈现加法）----
    hist_dates = t_dates[-HISTORY_TABLE_DAYS:]
    history_rows: list[dict[str, Any]] = []
    for hd in hist_dates:
        h_temp, h_dir = _temperature_block(hd, series, bench)
        if hd in series["s1_dates"]:
            h_vol = _volume_readings_for(series["s1_dates"], series["s1_vals"], hd)
        else:
            h_vol = {"available": False, "ytd_percentile_ma20": None,
                     "turnover_yuan": None, "ma20_yuan": None}
        history_rows.append({
            "date": hd,
            "temperature": h_temp.get("value"),
            "bucket": h_temp.get("bucket"),
            "direction": h_dir.get("sign") if h_dir.get("available") else None,
            "direction_ret20_pct": h_dir.get("ret20_pct") if h_dir.get("available") else None,
            "volume_ytd_percentile": h_vol.get("ytd_percentile_ma20"),
            "turnover_yuan": h_vol.get("turnover_yuan"),
            "volume_ma20_yuan": h_vol.get("ma20_yuan"),
        })
    volume_pairs = [(d, v) for d, v in zip(series["s1_dates"], series["s1_vals"]) if d <= target]
    volume_pairs = volume_pairs[-HISTORY_TABLE_DAYS:]
    volume_bars = {
        "dates": [d for d, _ in volume_pairs],
        "turnover_yuan": [round(v, 2) for _, v in volume_pairs],
        "mean20_yuan": (round(sum(v for _, v in volume_pairs) / len(volume_pairs), 2)
                        if volume_pairs else None),
    }

    validation_cells = {"cold_up": 0, "cold_down": 5, "mid_up": 8,
                        "mid_down": 13, "hot_up": 16, "hot_down": 3}
    validation_gate = JG.check_sample_size(
        max(validation_cells.values()), min_n=JG.MIN_SAMPLE_N,
        scope="market_temperature_validation_cells")
    return {
        "date": target,
        "db_path": str(db),
        "benchmark_path": str(bench_path),
        "descriptive_only": True,
        "validated": False,
        "disclaimer": DISCLAIMER,
        "validation_note": VALIDATION_NOTE,
        "validation_gate": validation_gate.to_dict(),
        "temperature": temp_block,
        "direction": direction_block,
        "volume": volume_block,
        "latest": {
            "date": latest_t_date,
            "temperature": latest_temp,
            "direction": latest_dir,
            "volume_date": latest_v_date,
            "volume": latest_volume,
        },
        "history20": {
            "window": HISTORY_TABLE_DAYS,
            "anchor_date": hist_dates[-1] if hist_dates else None,
            "rows": history_rows,
            "volume_bars": volume_bars,
        },
        "sample": {
            "history_start": HISTORY_START,
            "percentile_window_days": PERCENTILE_WINDOW,
            "temperature_first_date": first_t_date,
            "temperature_last_date": t_dates[-1] if t_dates else None,
            "temperature_days": len(t_dates),
            "note": (
                "成交额字段只有 raw_bars.amount 自 2021-01-04 起有值；四项都要各自凑满 1250 个"
                "有效交易日才合成温度，更早日期返回查不到，不用成交量顶替、不估算、不回填。"
            ),
            "validation": {
                "sample_months": 45,
                "cells": validation_cells,
                "all_cells_n_lt_30": True,
                "reason_code": validation_gate.reason_code,
                "judgment_gate": validation_gate.to_dict(),
                "hypothesis_holds": False,
                "verdict": "未成立，不能作为风险信号",
                "source": "docs/market_temperature_measure_v2.md（2026-12-24 只读测量）",
            },
        },
        "methodology": {
            "definition": SAMPLE_DEFINITION,
            "st_rule": "risk_status 的 ST/*ST 区间按 start_date <= 交易日 <= end_date 判定（与 measure_v2 一致）",
            "limit_rule": "涨跌停幅度：创业板/科创板 20%，其余非 ST 10%；除权日以前收除权参考价（四舍五入到 0.01 元）",
            "direction": "沪深300全收益 H00300 20 日涨跌幅 = H00300[t]/H00300[t-20]-1；只标注、不进温度",
            "volume": "成交额覆盖率 <95% 判不完整覆盖、不出五项读数；年内分位按当年 1 月 1 日至当日 ma20 计算",
            "read_only": "open sqlite file:?mode=ro；不写库、不改判定层；v2 与 A 腿零引用",
        },
        "institution_lhb": {
            "included_on_page": False,
            "status": "本版未接入",
            "note": INSTITUTION_LHB_NOTE,
        },
    }


def latest_available_date(db_path: Path | str | None = None) -> str | None:
    """只读返回 raw_bars 最新交易日（供 CLI/页面查日期用）。"""
    db = Path(db_path) if db_path is not None else C.VALUE_MARKET_DB_PATH
    if not db.exists():
        return None
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT MAX(trade_date) FROM raw_bars").fetchone()
        return row[0] if row and row[0] else None
    finally:
        conn.close()
