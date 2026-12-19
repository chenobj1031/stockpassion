"""按交易所官方除权除息参考价公式推导前复权 / 后复权。

官方公式来源
------------
《深圳证券交易所交易规则（2026 年修订）》4.4.2（2026-07-06 施行）：

    除权（息）参考价＝〔（前收盘价－现金红利）＋配股价格×股份变动比例〕
                    ÷（1＋股份变动比例）

原文 PDF：http://docs.static.szse.cn/www/lawrules/rule/trade/W020260424690713155663.pdf
（同一公式见 2023 年修订版 4.4.2）

变量口径（均按公告披露口径）：
* 前收盘价：除权除息日前一交易日的**不复权**收盘价（从 raw 日线取）。
* 现金红利：**按总股本折算的每股现金红利**（元/股）。回购专户不参与分红时，
  公告给出的就是 分红总额 ÷ 总股本（例如 003011）。
* 股份变动比例：每股送股比例 + 每股转增比例 + 每股配股比例。
  深交所规则原文未展开定义；送转按公告"按总股本折算的每股转增/送股比例"
  （例：维峰电子 2026-05-19 权益分派实施公告），配股按每股配股比例。
* 配股价格：配股价格（元/股）。

复权推导（比例法 / 等比）
------------------------
记某次除权除息事件 D 的因子：

    k_D = 除权（息）参考价_D ÷ 前收盘价_D

* 前复权（基准日 B）：qfq(t) = raw(t) × Π_{D: t < D ≤ B} k_D，只输出 t ≤ B；
  基准日当天（若为交易日）qfq = raw。
* 后复权（基准日 B）：hfq(t) = raw(t) ÷ Π_{D: B < D ≤ t} k_D，只输出 t ≥ B；
  基准日当天（若为交易日）hfq = raw。
* 多事件累计采用**连乘**（每个事件的 k_D 依次相乘），不使用"raw − Σ现金红利"
  的减法口径。两者在多次分红时会不同，差异如实报告，不为对齐第三方改公式。

价格统一四舍五入（ROUND_HALF_UP）到 0.01 元；因子计算全程用 Decimal。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from stockpassion.calendar import CalendarCoverageError, TradingCalendar
from stockpassion.models import (
    ACTION_BONUS_SHARE,
    ACTION_CASH_DIVIDEND,
    ACTION_RIGHTS_ISSUE,
    ACTION_TRANSFER_SHARE,
    ADJUST_BACKWARD,
    ADJUST_FORWARD,
    ADJUST_RAW,
    AdjustedBar,
    CorporateAction,
    DailyBar,
)

FORMULA_VERSION = "szse_2026_4.4.2_ratio_v1"

_CENT = Decimal("0.01")
_ONE = Decimal("1")


class FormulaError(ValueError):
    """复权公式输入不足或不合法；不猜、不补。"""


def _to_decimal(value) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise FormulaError(f"无法转换为数值: {value!r}") from None


def round_price(value: Decimal) -> Decimal:
    """四舍五入到 0.01 元（ROUND_HALF_UP，不用银行家舍入）。"""
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class AggregatedEvent:
    """同一除权除息日合并后的单一事件。"""

    ex_date: date
    cash_dividend_per_share: Decimal
    share_ratio: Decimal
    rights_price: Decimal
    rights_ratio: Decimal


@dataclass(frozen=True, slots=True)
class EventFactor:
    ex_date: date
    prev_trade_date: date
    prev_close: Decimal
    cash_dividend_per_share: Decimal
    share_ratio: Decimal
    rights_price: Decimal
    rights_ratio: Decimal
    ex_rights_reference: Decimal
    factor: Decimal


def actions_from_records(records: list[dict]) -> list[CorporateAction]:
    """把 JSON 记录（如巨潮公告整理出的 fixture）转成 CorporateAction 并校验。"""
    actions: list[CorporateAction] = []
    for record in records:
        try:
            action = CorporateAction(
                code=record["code"],
                ex_date=date.fromisoformat(record["ex_date"]),
                action_type=record["action_type"],
                cash_dividend_per_share_ex_rights=record.get("cash_dividend_per_share_ex_rights"),
                cash_dividend_per_share_entitlement=record.get("cash_dividend_per_share_entitlement"),
                share_ratio_ex_rights=record.get("share_ratio_ex_rights"),
                share_ratio_entitlement=record.get("share_ratio_entitlement"),
                rights_price=record.get("rights_price"),
                rights_ratio=record.get("rights_ratio"),
                record_date=(
                    date.fromisoformat(record["record_date"])
                    if record.get("record_date") else None
                ),
                announcement_date=(
                    date.fromisoformat(record["announcement_date"])
                    if record.get("announcement_date") else None
                ),
                announcement_id=record["announcement_id"],
                announcement_source=record.get("announcement_source", "cninfo"),
                announcement_url=record.get("announcement_url"),
                total_shares=record.get("total_shares"),
                repurchase_shares=record.get("repurchase_shares"),
                dividend_base_shares=record.get("dividend_base_shares"),
                total_cash_dividend=record.get("total_cash_dividend"),
                total_transfer_shares=record.get("total_transfer_shares"),
                note=record.get("note"),
            )
        except KeyError as exc:
            raise FormulaError(f"公司行为记录缺字段: {exc}") from None
        action.validate()
        actions.append(action)
    return actions


def ex_rights_reference_price(
    prev_close: Decimal,
    *,
    cash_dividend_per_share: Decimal = Decimal("0"),
    share_ratio: Decimal = Decimal("0"),
    rights_price: Decimal = Decimal("0"),
    rights_ratio: Decimal = Decimal("0"),
) -> Decimal:
    """深交所 4.4.2 除权（息）参考价公式。"""
    if prev_close <= 0:
        raise FormulaError(f"前收盘价必须为正: {prev_close}")
    if cash_dividend_per_share < 0 or share_ratio < 0 or rights_ratio < 0 or rights_price < 0:
        raise FormulaError("公式输入不能为负")
    share_change = share_ratio + rights_ratio
    numerator = prev_close - cash_dividend_per_share + rights_price * rights_ratio
    reference = numerator / (_ONE + share_change)
    if reference <= 0:
        raise FormulaError(
            f"除权参考价非正: prev_close={prev_close} cash={cash_dividend_per_share} "
            f"share_ratio={share_ratio} rights={rights_price}/{rights_ratio}")
    return reference


def aggregate_actions(actions: list[CorporateAction]) -> list[AggregatedEvent]:
    """按 ex_date 合并同一代码的公司行为；不同代码混入直接报错。"""
    if not actions:
        return []
    codes = {action.code for action in actions}
    if len(codes) != 1:
        raise FormulaError(f"同一次计算只能处理同一代码的公司行为: {sorted(codes)}")

    grouped: dict[date, dict] = {}
    for action in actions:
        action.validate()
        bucket = grouped.setdefault(
            action.ex_date,
            {"cash": Decimal("0"), "share": Decimal("0"), "rights_ratio": Decimal("0"),
             "rights_cost": Decimal("0")},
        )
        if action.action_type == ACTION_CASH_DIVIDEND:
            # qfq 只用 ex-rights（按总股本折算）口径，绝不用 entitlement
            bucket["cash"] += _to_decimal(action.cash_dividend_per_share_ex_rights)
        elif action.action_type in (ACTION_BONUS_SHARE, ACTION_TRANSFER_SHARE):
            bucket["share"] += _to_decimal(action.share_ratio_ex_rights)
        elif action.action_type == ACTION_RIGHTS_ISSUE:
            ratio = _to_decimal(action.rights_ratio)
            bucket["rights_ratio"] += ratio
            bucket["rights_cost"] += _to_decimal(action.rights_price) * ratio

    events: list[AggregatedEvent] = []
    for ex_date in sorted(grouped):
        bucket = grouped[ex_date]
        rights_ratio = bucket["rights_ratio"]
        rights_price = (
            bucket["rights_cost"] / rights_ratio if rights_ratio > 0 else Decimal("0"))
        events.append(
            AggregatedEvent(
                ex_date=ex_date,
                cash_dividend_per_share=bucket["cash"],
                share_ratio=bucket["share"],
                rights_price=rights_price,
                rights_ratio=rights_ratio,
            )
        )
    return events


def _validate_raw_bars(raw_bars: list[DailyBar]) -> tuple[str, dict[date, DailyBar]]:
    if not raw_bars:
        raise FormulaError("raw 日线为空")
    codes = {bar.code for bar in raw_bars}
    if len(codes) != 1:
        raise FormulaError(f"同一次计算只能处理同一代码的日线: {sorted(codes)}")
    by_date: dict[date, DailyBar] = {}
    for bar in raw_bars:
        if bar.adjust != ADJUST_RAW:
            raise FormulaError(f"复权计算只接受 raw 日线，收到 adjust={bar.adjust!r}")
        bar.validate()
        if bar.trade_date in by_date:
            raise FormulaError(f"raw 日线日期重复: {bar.trade_date}")
        by_date[bar.trade_date] = bar
    return next(iter(codes)), by_date


def compute_event_factors(
    raw_bars: list[DailyBar],
    actions: list[CorporateAction],
    *,
    basis_date: date,
    direction: str,
    calendar: TradingCalendar,
) -> list[EventFactor]:
    """计算落在复权区间内的事件因子。

    * direction='forward'：取 min(raw_date) < ex_date ≤ basis_date 的事件；
    * direction='backward'：取 basis_date < ex_date ≤ max(raw_date) 的事件。
    事件的前收盘价必须取**交易日历上的前一交易日**的 raw 收盘价；该日缺失
    直接抛 FormulaError，禁止回退到更早日期（P0-4 严格校验）。
    """
    if direction not in (ADJUST_FORWARD, ADJUST_BACKWARD):
        raise FormulaError(f"未知复权方向: {direction!r}")
    code, by_date = _validate_raw_bars(raw_bars)
    if actions and actions[0].code != code:
        raise FormulaError(f"公司行为代码 {actions[0].code} 与日线代码 {code} 不一致")

    dates = sorted(by_date)
    first_date, last_date = dates[0], dates[-1]
    if direction == ADJUST_FORWARD and basis_date < first_date:
        raise FormulaError(f"基准日 {basis_date} 早于最早 raw 日线 {first_date}")
    if direction == ADJUST_BACKWARD and basis_date > last_date:
        raise FormulaError(f"基准日 {basis_date} 晚于最后 raw 日线 {last_date}")

    factors: list[EventFactor] = []
    for event in aggregate_actions(actions):
        if direction == ADJUST_FORWARD:
            if not (first_date < event.ex_date <= basis_date):
                continue
        else:
            if not (basis_date < event.ex_date <= last_date):
                continue
        try:
            if not calendar.is_trading_day(event.ex_date):
                raise FormulaError(
                    f"事件除权日 {event.ex_date} 不是交易日，无法确定前一交易日")
            prev_date = calendar.prev_trading_day(event.ex_date, inclusive=False)
        except CalendarCoverageError as exc:
            raise FormulaError(
                f"事件 {event.ex_date} 超出交易日历覆盖，无法确定前一交易日: {exc}") from None
        if prev_date not in by_date:
            raise FormulaError(
                f"事件 {event.ex_date} 的前一交易日 {prev_date} 缺少 raw 日线，"
                f"禁止回退到更早日期（查不到）")
        prev_close = _to_decimal(by_date[prev_date].close)
        reference = ex_rights_reference_price(
            prev_close,
            cash_dividend_per_share=event.cash_dividend_per_share,
            share_ratio=event.share_ratio,
            rights_price=event.rights_price,
            rights_ratio=event.rights_ratio,
        )
        factor = reference / prev_close
        factors.append(
            EventFactor(
                ex_date=event.ex_date,
                prev_trade_date=prev_date,
                prev_close=prev_close,
                cash_dividend_per_share=event.cash_dividend_per_share,
                share_ratio=event.share_ratio,
                rights_price=event.rights_price,
                rights_ratio=event.rights_ratio,
                ex_rights_reference=reference,
                factor=factor,
            )
        )
    return factors


def _scaled_prices(bar: DailyBar, multiplier: Decimal) -> tuple[float, float, float, float]:
    prices = [
        round_price(_to_decimal(getattr(bar, field)) * multiplier)
        for field in ("open", "high", "low", "close")
    ]
    return float(prices[0]), float(prices[1]), float(prices[2]), float(prices[3])


def compute_qfq(
    raw_bars: list[DailyBar],
    actions: list[CorporateAction],
    *,
    basis_date: date,
    calendar: TradingCalendar,
    formula_version: str = FORMULA_VERSION,
) -> list[AdjustedBar]:
    """前复权：基准日 B 上 qfq=raw；B 之前价格乘以 (t, B] 内事件因子连乘。"""
    code, by_date = _validate_raw_bars(raw_bars)
    factors = compute_event_factors(
        raw_bars, actions, basis_date=basis_date, direction=ADJUST_FORWARD,
        calendar=calendar)
    factors_sorted = sorted(factors, key=lambda item: item.ex_date)

    idx = len(factors_sorted) - 1
    cumulative = _ONE
    output: list[AdjustedBar] = []
    for day in sorted(by_date, reverse=True):
        if day > basis_date:
            continue
        while idx >= 0 and factors_sorted[idx].ex_date > day:
            cumulative *= factors_sorted[idx].factor
            idx -= 1
        open_, high, low, close = _scaled_prices(by_date[day], cumulative)
        bar = AdjustedBar(
            code=code,
            trade_date=day,
            basis_date=basis_date,
            adjust=ADJUST_FORWARD,
            open=open_,
            high=high,
            low=low,
            close=close,
            formula_version=formula_version,
        )
        bar.validate()
        output.append(bar)
    output.sort(key=lambda item: item.trade_date)
    return output


def compute_hfq(
    raw_bars: list[DailyBar],
    actions: list[CorporateAction],
    *,
    basis_date: date,
    calendar: TradingCalendar,
    formula_version: str = FORMULA_VERSION,
) -> list[AdjustedBar]:
    """后复权：基准日 B 上 hfq=raw；B 之后价格除以 (B, t] 内事件因子连乘。"""
    code, by_date = _validate_raw_bars(raw_bars)
    factors = compute_event_factors(
        raw_bars, actions, basis_date=basis_date, direction=ADJUST_BACKWARD,
        calendar=calendar)
    factors_sorted = sorted(factors, key=lambda item: item.ex_date)

    idx = 0
    cumulative_inverse = _ONE
    output: list[AdjustedBar] = []
    for day in sorted(by_date):
        if day < basis_date:
            continue
        while idx < len(factors_sorted) and factors_sorted[idx].ex_date <= day:
            cumulative_inverse /= factors_sorted[idx].factor
            idx += 1
        open_, high, low, close = _scaled_prices(by_date[day], cumulative_inverse)
        bar = AdjustedBar(
            code=code,
            trade_date=day,
            basis_date=basis_date,
            adjust=ADJUST_BACKWARD,
            open=open_,
            high=high,
            low=low,
            close=close,
            formula_version=formula_version,
        )
        bar.validate()
        output.append(bar)
    return output
