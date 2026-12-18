"""数据源适配层的公共约定。

适配器职责单一：给定代码与区间，返回 DailyBar 列表；
不负责入库、不做复权推导、不补来源没有的字段。
"""

from __future__ import annotations

from datetime import date
from typing import Protocol

from stockpassion.models import DailyBar


class SourceError(RuntimeError):
    """数据源返回内容不可解析或与约定不符。"""


class DailyBarSource(Protocol):
    """日线数据源协议。"""

    name: str

    def fetch_bars(
        self,
        code: str,
        start: date,
        end: date,
        *,
        adjust: str = "forward",
    ) -> list[DailyBar]:
        """返回 [start, end] 区间内按日期升序的日线；来源缺数据就是空列表。"""
        ...
