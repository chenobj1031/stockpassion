"""2027 年 A 股交易日历加载与判定（官方来源）。

数据文件：paper_trading/trading_calendar_2027.json
- 国务院办公厅 2027 年部分节假日安排通知（2026-11-05，已发布）；
- 上交所/深交所 2027 年休市安排公告：截至 2026-12-23 查不到（未发布），文件内逐条标注；
- 本模块不使用往年惯例或第三方日历推算；覆盖不到的日期/年份明确报“查不到”。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any, Iterable

DEFAULT_CALENDAR_PATH = Path(__file__).with_name("trading_calendar_2027.json")


class CalendarUnavailableError(RuntimeError):
    """官方日历未覆盖/未发布时抛出，调用方必须标“查不到”。"""


_DAY_CACHE: dict[str, dict[str, Any]] = {}


def load_official_calendar(path: Path | str = DEFAULT_CALENDAR_PATH) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _doc(path: Path | str = DEFAULT_CALENDAR_PATH) -> dict[str, Any]:
    key = str(path)
    if key not in _DAY_CACHE:
        _DAY_CACHE[key] = load_official_calendar(path)
    return _DAY_CACHE[key]


def calendar_year_coverage(path: Path | str = DEFAULT_CALENDAR_PATH) -> set[int]:
    doc = _doc(path)
    year = int(doc.get("calendar_year"))
    return {year}


def is_trading_day(day: str | date, path: Path | str = DEFAULT_CALENDAR_PATH) -> bool:
    """判断给定日期是否交易日；年份不在官方日历覆盖范围时抛 CalendarUnavailableError（查不到）。"""
    text = day.isoformat() if isinstance(day, date) else str(day)[:10]
    doc = _doc(path)
    year = int(text[:4])
    if year != int(doc.get("calendar_year")):
        raise CalendarUnavailableError(
            f"查不到：{year} 年官方交易日历未加载（当前覆盖 {doc.get('calendar_year')}）")
    trading = doc.get("trading_days") or []
    return any(item.get("date") == text for item in trading)


def trading_day_status(day: str | date, path: Path | str = DEFAULT_CALENDAR_PATH) -> dict[str, Any]:
    text = day.isoformat() if isinstance(day, date) else str(day)[:10]
    try:
        ok = is_trading_day(text, path)
        return {"date": text, "is_trading_day": ok, "status": "ok"}
    except CalendarUnavailableError as exc:
        return {"date": text, "is_trading_day": None, "status": "查不到", "detail": str(exc)}


def month_first_trading_dates(
    calendar_days: Iterable[str],
    start: str,
    end: str | None = None,
    path: Path | str = DEFAULT_CALENDAR_PATH,
) -> list[str]:
    """按官方交易日历取每月第一个交易日（仅使用数据中实际存在且官方判定为交易日的日期）。"""
    days = sorted(d for d in calendar_days if d >= start and (end is None or d <= end))
    months: dict[str, str] = {}
    for d in days:
        try:
            ok = is_trading_day(d, path)
        except CalendarUnavailableError:
            # 官方日历未覆盖的年份（如历史回测 2021-2026）：只用传入的数据日历，不用于 2027 判定
            ok = True
        if ok:
            months.setdefault(d[:7], d)
    return [months[m] for m in sorted(months)]
