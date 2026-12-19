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

# 公司行为类型
ACTION_CASH_DIVIDEND = "cash_dividend"
ACTION_BONUS_SHARE = "bonus_share"
ACTION_TRANSFER_SHARE = "transfer_share"
ACTION_RIGHTS_ISSUE = "rights_issue"
ACTION_TYPES = (
    ACTION_CASH_DIVIDEND,
    ACTION_BONUS_SHARE,
    ACTION_TRANSFER_SHARE,
    ACTION_RIGHTS_ISSUE,
)
ACTION_TYPE_LABELS = {
    ACTION_CASH_DIVIDEND: "现金分红",
    ACTION_BONUS_SHARE: "送股",
    ACTION_TRANSFER_SHARE: "转增",
    ACTION_RIGHTS_ISSUE: "配股",
}

# 公司行为覆盖台账状态
COVERAGE_COVERED = "covered"  # 已核对公告原文，存在公司行为事件
COVERAGE_NO_EVENT = "no_event"  # 已检索并核对，2023-2026 无公司行为事件
COVERAGE_UNCOLLECTED = "uncollected"  # 尚未采集（未覆盖）
COVERAGE_UNVERIFIABLE = "unverifiable"  # 公告取不到或无法核对
COVERAGE_STATUSES = (
    COVERAGE_COVERED,
    COVERAGE_NO_EVENT,
    COVERAGE_UNCOLLECTED,
    COVERAGE_UNVERIFIABLE,
)
# 只有 covered / no_event 才允许计算 qfq；uncollected/unverifiable 绝不写 qfq
QFQ_ELIGIBLE_STATUSES = frozenset({COVERAGE_COVERED, COVERAGE_NO_EVENT})

COVERAGE_BATCHES = ("pilot_50", "csi300", "csi500", "full_market", "none")


class BarValidationError(ValueError):
    """单根日线不满足不变量。"""


class CorporateActionValidationError(ValueError):
    """公司行为记录不满足不变量。"""


class CoverageValidationError(ValueError):
    """覆盖台账记录不满足不变量。"""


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


@dataclass(frozen=True, slots=True)
class CorporateAction:
    """一次除权除息事件（按 (code, ex_date, action_type) 唯一）。

    双口径字段（第二轮复查修复）：
    * ``cash_dividend_per_share_ex_rights`` / ``share_ratio_ex_rights``：
      按总股本（含回购股份）折算的口径，**只用于**除权参考价与 qfq；
    * ``cash_dividend_per_share_entitlement`` / ``share_ratio_entitlement``：
      实际参与分配股东实际拿到的含税每股现金/送转比例，**只用于**回测入账。
    公告无法核对时不得写入（由调用方标 unverifiable）。
    """

    code: str
    ex_date: date
    action_type: str
    record_date: date | None = None
    cash_dividend_per_share_ex_rights: float | None = None
    cash_dividend_per_share_entitlement: float | None = None
    share_ratio_ex_rights: float | None = None
    share_ratio_entitlement: float | None = None
    rights_price: float | None = None
    rights_ratio: float | None = None
    announcement_date: date | None = None
    announcement_id: str = ""
    announcement_source: str = "cninfo"
    announcement_url: str | None = None
    total_shares: int | None = None
    repurchase_shares: int | None = None
    dividend_base_shares: int | None = None
    total_cash_dividend: float | None = None
    total_transfer_shares: int | None = None
    note: str | None = None

    def validate(self) -> None:
        if not self.code or not isinstance(self.code, str):
            raise CorporateActionValidationError(f"代码非法: {self.code!r}")
        if not isinstance(self.ex_date, date):
            raise CorporateActionValidationError(f"除权除息日非法: {self.ex_date!r}")
        if self.action_type not in ACTION_TYPES:
            raise CorporateActionValidationError(f"未知方案类型: {self.action_type!r}")
        if not self.announcement_id or not self.announcement_source:
            raise CorporateActionValidationError(
                f"{self.code} {self.ex_date} 缺少公告来源/ID")

        cash_fields = (
            self.cash_dividend_per_share_ex_rights,
            self.cash_dividend_per_share_entitlement,
        )
        share_fields = (self.share_ratio_ex_rights, self.share_ratio_entitlement)
        if self.action_type == ACTION_CASH_DIVIDEND:
            if any(value is None for value in cash_fields):
                raise CorporateActionValidationError(
                    "现金分红必须同时有 ex_rights 与 entitlement 两个每股现金红利")
            if any(value < 0 for value in cash_fields):
                raise CorporateActionValidationError("每股现金红利为负")
            if any(value is not None for value in share_fields) or self.rights_price is not None or self.rights_ratio is not None:
                raise CorporateActionValidationError("现金分红行不应携带送转/配股字段")
        elif self.action_type in (ACTION_BONUS_SHARE, ACTION_TRANSFER_SHARE):
            if any(value is None for value in share_fields):
                raise CorporateActionValidationError(
                    "送转必须同时有 ex_rights 与 entitlement 两个比例")
            if any(value <= 0 for value in share_fields):
                raise CorporateActionValidationError("送转比例必须为正")
            if (
                self.cash_dividend_per_share_ex_rights is not None
                or self.cash_dividend_per_share_entitlement is not None
                or self.rights_price is not None
                or self.rights_ratio is not None
            ):
                raise CorporateActionValidationError("送转行不应携带现金/配股字段")
        else:  # rights_issue
            if self.rights_price is None or self.rights_ratio is None:
                raise CorporateActionValidationError("配股缺少配股价格或配股比例")
            if self.rights_price < 0 or self.rights_ratio <= 0:
                raise CorporateActionValidationError("配股价格/比例非法")
            if (
                any(value is not None for value in cash_fields)
                or any(value is not None for value in share_fields)
            ):
                raise CorporateActionValidationError("配股行不应携带现金/送转字段")

        if self.total_shares is not None and self.total_shares <= 0:
            raise CorporateActionValidationError("总股本必须为正")
        if self.repurchase_shares is not None:
            if self.repurchase_shares < 0:
                raise CorporateActionValidationError("回购专户股数为负")
            if self.total_shares is not None and self.repurchase_shares > self.total_shares:
                raise CorporateActionValidationError("回购专户股数大于总股本")
        if self.dividend_base_shares is not None:
            if self.dividend_base_shares <= 0:
                raise CorporateActionValidationError("参与分配股本必须为正")
            if self.total_shares is not None and self.dividend_base_shares > self.total_shares:
                raise CorporateActionValidationError("参与分配股本大于总股本")
        if self.total_cash_dividend is not None and self.total_cash_dividend < 0:
            raise CorporateActionValidationError("分红总额为负")
        if self.total_transfer_shares is not None and self.total_transfer_shares < 0:
            raise CorporateActionValidationError("转增总数为负")


@dataclass(frozen=True, slots=True)
class RiskStatusEntry:
    """带生效日期的风险警示状态（ST/*ST 等）；只按公告生效日切换，不用当前名称倒推。"""

    code: str
    effective_date: date
    is_st: bool
    label: str | None = None
    reason: str | None = None
    announcement_id: str | None = None
    announcement_url: str | None = None
    note: str | None = None

    def validate(self) -> None:
        if not self.code or not isinstance(self.code, str):
            raise CorporateActionValidationError(f"风险警示代码非法: {self.code!r}")
        if not isinstance(self.effective_date, date):
            raise CorporateActionValidationError(
                f"风险警示生效日非法: {self.effective_date!r}")


@dataclass(frozen=True, slots=True)
class CoverageEntry:
    """公司行为覆盖台账的一条记录（每股一行）。"""

    code: str
    status: str
    batch: str = "none"
    checked_on: date | None = None
    note: str | None = None
    backtest_eligible: bool = True
    backtest_exclusion_code: str | None = None
    backtest_exclusion_reason: str | None = None

    def validate(self) -> None:
        if not self.code or not isinstance(self.code, str):
            raise CoverageValidationError(f"代码非法: {self.code!r}")
        if self.status not in COVERAGE_STATUSES:
            raise CoverageValidationError(f"未知覆盖状态: {self.status!r}")
        if self.batch not in COVERAGE_BATCHES:
            raise CoverageValidationError(f"未知批次: {self.batch!r}")
        if self.status in QFQ_ELIGIBLE_STATUSES and self.batch == "none":
            raise CoverageValidationError(
                f"{self.code} 状态为 {self.status} 时必须标明批次")

    @property
    def qfq_eligible(self) -> bool:
        return self.status in QFQ_ELIGIBLE_STATUSES


@dataclass(frozen=True, slots=True)
class AdjustedBar:
    """派生复权日线（前复权/后复权）。只存价格，不存成交量。"""

    code: str
    trade_date: date
    basis_date: date
    adjust: str  # forward / backward
    open: float
    high: float
    low: float
    close: float
    formula_version: str

    def validate(self) -> None:
        if self.adjust not in (ADJUST_FORWARD, ADJUST_BACKWARD):
            raise BarValidationError(f"派生复权口径非法: {self.adjust!r}")
        if not self.formula_version:
            raise BarValidationError("缺少公式版本")
        for name in ("open", "high", "low", "close"):
            value = getattr(self, name)
            if value is None or value <= 0:
                raise BarValidationError(
                    f"{self.code} {self.trade_date} {name} 非正: {value!r}")
        if self.high < max(self.open, self.close):
            raise BarValidationError(
                f"{self.code} {self.trade_date} high 小于 open/close")
        if self.low > min(self.open, self.close):
            raise BarValidationError(
                f"{self.code} {self.trade_date} low 大于 open/close")
        if self.high < self.low:
            raise BarValidationError(f"{self.code} {self.trade_date} high < low")
