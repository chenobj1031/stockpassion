"""A 股交易日历。

日历的唯一事实来源是真实指数日线的日期集合（默认取上证指数 1A0001 的日线），
不从"周一到周五 - 手工节假日表"推算，也不内置任何硬编码假期。

覆盖区间之外一律抛 ``CalendarCoverageError``，即"查不到"，不猜。
"""

from __future__ import annotations

import bisect
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from stockpassion.models import DailyBar

CALENDAR_JSON_VERSION = 1


class CalendarCoverageError(LookupError):
    """查询日超出日历覆盖区间。"""


@dataclass(frozen=True, slots=True)
class TradingCalendar:
    """由真实日线日期集合构建的交易日历。"""

    _ordered: tuple[date, ...]
    _days: frozenset[date]
    source: str
    fetched_on: str | None = None

    @classmethod
    def from_dates(
        cls,
        days: Iterable[date],
        *,
        source: str,
        fetched_on: str | None = None,
    ) -> TradingCalendar:
        ordered = tuple(sorted(set(days)))
        if not ordered:
            raise ValueError("日历为空，拒绝构建")
        return cls(
            _ordered=ordered,
            _days=frozenset(ordered),
            source=source,
            fetched_on=fetched_on,
        )

    @classmethod
    def from_bars(cls, bars: Iterable[DailyBar], *, source: str) -> TradingCalendar:
        return cls.from_dates((bar.trade_date for bar in bars), source=source)

    @property
    def coverage(self) -> tuple[date, date]:
        return self._ordered[0], self._ordered[-1]

    def __len__(self) -> int:
        return len(self._ordered)

    def days(self) -> tuple[date, ...]:
        """按升序返回全部交易日（只读副本）。"""
        return self._ordered

    def _check_coverage(self, day: date) -> None:
        first, last = self.coverage
        if not (first <= day <= last):
            raise CalendarCoverageError(
                f"{day} 超出日历覆盖区间 [{first}, {last}]，查不到，不推测")

    def is_trading_day(self, day: date) -> bool:
        """是否交易日；区间外抛 CalendarCoverageError。"""
        self._check_coverage(day)
        return day in self._days

    def next_trading_day(self, day: date, *, inclusive: bool = False) -> date:
        """下一个交易日；inclusive=True 时若当日为交易日则返回当日。"""
        self._check_coverage(day)
        index = (
            bisect.bisect_left(self._ordered, day)
            if inclusive
            else bisect.bisect_right(self._ordered, day)
        )
        if index >= len(self._ordered):
            first, last = self.coverage
            raise CalendarCoverageError(
                f"{day} 之后没有已知交易日（覆盖区间 [{first}, {last}] 末尾），查不到")
        return self._ordered[index]

    def prev_trading_day(self, day: date, *, inclusive: bool = False) -> date:
        """上一个交易日；inclusive=True 时若当日为交易日则返回当日。"""
        self._check_coverage(day)
        index = (
            bisect.bisect_right(self._ordered, day)
            if inclusive
            else bisect.bisect_left(self._ordered, day)
        ) - 1
        if index < 0:
            first, last = self.coverage
            raise CalendarCoverageError(
                f"{day} 之前没有已知交易日（覆盖区间 [{first}, {last}] 开头），查不到")
        return self._ordered[index]

    def trading_days(self, start: date, end: date) -> tuple[date, ...]:
        """返回 [start, end] 内的交易日；任一端点越界都报错。"""
        if start > end:
            raise ValueError(f"start({start}) 晚于 end({end})")
        self._check_coverage(start)
        self._check_coverage(end)
        left = bisect.bisect_left(self._ordered, start)
        right = bisect.bisect_right(self._ordered, end)
        return self._ordered[left:right]

    def to_dict(self) -> dict:
        return {
            "version": CALENDAR_JSON_VERSION,
            "source": self.source,
            "fetched_on": self.fetched_on,
            "count": len(self._ordered),
            "coverage": [self._ordered[0].isoformat(), self._ordered[-1].isoformat()],
            "days": [day.isoformat() for day in self._ordered],
        }

    def save(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8",
        )
        return target

    @classmethod
    def from_json(cls, path: str | Path) -> TradingCalendar:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
        if payload.get("version") != CALENDAR_JSON_VERSION:
            raise ValueError(f"日历文件版本不支持: {payload.get('version')!r}")
        return cls.from_dates(
            (date.fromisoformat(item) for item in payload["days"]),
            source=payload["source"],
            fetched_on=payload.get("fetched_on"),
        )
