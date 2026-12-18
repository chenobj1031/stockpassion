"""数据模型与入库前校验。

这里只放跨模块共享的最小结构，不放任何来源特有逻辑。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

# 复权口径：raw=不复权，forward=前复权，backward=后复权
ADJUST_RAW = "raw"
ADJUST_FORWARD = "forward"
ADJUST_BACKWARD = "backward"
VALID_ADJUST = frozenset({ADJUST_RAW, ADJUST_FORWARD, ADJUST_BACKWARD})


class BarValidationError(ValueError):
    """单根日线不满足不变量。"""


@dataclass(frozen=True, slots=True)
class DailyBar:
    """一根日线。

    字段可得性由来源决定，来源没有的字段一律为 None，不做估算填充。
    """

    code: str  # 标准代码，如 600000.SH
    trade_date: date
    open: float
    high: float
    low: float
    close: float
    volume: int | None  # 成交量，单位：股
    amount: float | None  # 成交额，单位：元
    turnover_rate: float | None  # 换手率，单位：%
    adjust: str
    source: str
    adj_factor: float | None = None  # 复权因子；来源不提供时为 None

    def validate(self) -> None:
        """校验单根日线的不变量，不合法直接抛错，不做修正。"""
        if self.adjust not in VALID_ADJUST:
            raise BarValidationError(f"未知复权口径: {self.adjust!r}")
        for name in ("open", "high", "low", "close"):
            value = getattr(self, name)
            if value is None or value <= 0:
                raise BarValidationError(f"{self.code} {self.trade_date} {name} 非正: {value!r}")
        if self.high < max(self.open, self.close):
            raise BarValidationError(
                f"{self.code} {self.trade_date} high={self.high} 小于 open/close")
        if self.low > min(self.open, self.close):
            raise BarValidationError(
                f"{self.code} {self.trade_date} low={self.low} 大于 open/close")
        if self.high < self.low:
            raise BarValidationError(f"{self.code} {self.trade_date} high < low")
        if self.volume is not None and self.volume < 0:
            raise BarValidationError(f"{self.code} {self.trade_date} volume 为负: {self.volume}")
        if self.amount is not None and self.amount < 0:
            raise BarValidationError(f"{self.code} {self.trade_date} amount 为负: {self.amount}")
        if self.turnover_rate is not None and self.turnover_rate < 0:
            raise BarValidationError(
                f"{self.code} {self.trade_date} turnover_rate 为负: {self.turnover_rate}")
