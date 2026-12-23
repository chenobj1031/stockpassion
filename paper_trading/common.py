"""模拟盘公共工具：日期/Decimal、交易日历辅助、v2 成本与涨跌停口径。"""

from __future__ import annotations

import calendar as _calendar
import hashlib
import json
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable, Sequence

from stockpassion.value_v2 import config as V2C
from . import config as C

D = Decimal
Q2 = D("0.01")
Q4 = D("0.0001")
Q8 = D("0.00000001")
ZERO = D("0")


def dec(value: Any) -> Decimal:
    if value is None:
        return ZERO
    if isinstance(value, Decimal):
        return value
    return D(str(value))


def money(value: Decimal | float | str) -> Decimal:
    return dec(value).quantize(Q2, rounding=ROUND_HALF_UP)


def price(value: Decimal | float | str) -> Decimal:
    return dec(value).quantize(Q4, rounding=ROUND_HALF_UP)


def units(value: Decimal | float | str) -> Decimal:
    return dec(value).quantize(Q8, rounding=ROUND_HALF_UP)


def parse_day(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    text = str(value).strip()[:10]
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def add_months(day: date, months: int) -> date:
    total = day.year * 12 + (day.month - 1) + months
    year, month = divmod(total, 12)
    month += 1
    last = _calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


def shift_years(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year + years)
    except ValueError:
        return day.replace(year=day.year + years, day=28)


def next_month(yyyymm: str) -> str:
    y, m = int(yyyymm[:4]), int(yyyymm[5:7])
    if m == 12:
        return f"{y + 1:04d}-01"
    return f"{y:04d}-{m + 1:02d}"


def month_first_dates(calendar_days: Sequence[str], start: str, end: str | None = None) -> list[str]:
    months: dict[str, str] = {}
    for d in calendar_days:
        if d < start or (end is not None and d > end):
            continue
        months.setdefault(d[:7], d)
    return [months[m] for m in sorted(months)]


def month_end_dates(calendar_days: Sequence[str], start: str, end: str | None = None) -> list[str]:
    months: dict[str, str] = {}
    for d in calendar_days:
        if d < start or (end is not None and d > end):
            continue
        months[d[:7]] = d
    return [months[m] for m in sorted(months)]


def quarter_end_dates(calendar_days: Sequence[str], start: str, end: str | None = None) -> list[str]:
    """v2 R2-47：每年 3/6/9/12 月最后一个交易日。"""
    last_by_month: dict[tuple[int, int], str] = {}
    for d in calendar_days:
        if d < start or (end is not None and d > end):
            continue
        dt = parse_day(d)
        if dt is None or dt.month not in (3, 6, 9, 12):
            continue
        last_by_month[(dt.year, dt.month)] = d
    return [last_by_month[k] for k in sorted(last_by_month)]


def prev_trading_day(calendar_days: Sequence[str], day: str) -> str | None:
    out = None
    for d in calendar_days:
        if d >= day:
            break
        out = d
    return out


def trading_day_index(calendar_days: Sequence[str]) -> dict[str, int]:
    return {d: i for i, d in enumerate(calendar_days)}


def sha256_file(path: Path | str) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def to_jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_jsonable(v) for v in value]
    return value


def dump_json(path: Path | str, payload: Any) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(to_jsonable(payload), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---------- v2 成本/涨跌停（严格引用冻结规则参数） ----------

def v2_fees(amount: Decimal, side: str, day: str) -> tuple[Decimal, Decimal, Decimal]:
    """R2-49：佣金双边、过户费双边、印花税卖出单边。"""
    if amount <= 0:
        return ZERO, ZERO, ZERO
    commission = max(money(amount * dec(V2C.COMMISSION_RATE)), dec(V2C.COMMISSION_MIN))
    transfer_rate = (V2C.TRANSFER_FEE_RATE_AFTER if day >= V2C.TRANSFER_FEE_CHANGE_DATE
                     else V2C.TRANSFER_FEE_RATE_BEFORE)
    transfer = money(amount * dec(transfer_rate))
    stamp = ZERO
    if side == "sell":
        stamp_rate = (V2C.STAMP_DUTY_RATE_AFTER if day >= V2C.STAMP_DUTY_CHANGE_DATE
                      else V2C.STAMP_DUTY_RATE_BEFORE)
        stamp = money(amount * dec(stamp_rate))
    return commission, transfer, stamp


def v2_exec_price(close: float, side: str) -> Decimal:
    base = dec(close)
    if side == "buy":
        return price(base * (D("1") + dec(V2C.SLIPPAGE)))
    return price(base * (D("1") - dec(V2C.SLIPPAGE)))


def a_fees(amount: Decimal, side: str) -> tuple[Decimal, Decimal, Decimal]:
    """A 腿 ETF 费用：佣金万三最低 5 元双边；印花税 0；过户费 0；不计滑点。"""
    if amount <= 0:
        return ZERO, ZERO, ZERO
    commission = max(money(amount * dec(C.A_COMMISSION_RATE)), money(C.A_COMMISSION_MIN))
    transfer = money(amount * dec(C.A_TRANSFER_FEE_RATE))
    stamp = money(amount * dec(C.A_STAMP_DUTY_RATE)) if side == "sell" else ZERO
    return commission, transfer, stamp


def dividend_tax_rate(buy_date: str, sell_date: str) -> float:
    """R2-49：红利税按先进先出批次在卖出时补扣（≤1 月 20%，1 月~1 年 10%，>1 年 0）。"""
    b = parse_day(buy_date)
    s = parse_day(sell_date)
    if b is None or s is None:
        return 0.0
    if s <= add_months(b, 1):
        return 0.20
    if s <= add_months(b, 12):
        return 0.10
    return 0.0


def min_lot(code: str) -> int:
    body = code.split(".")[0]
    return 200 if body.startswith(("688", "689")) else 100


def round_buy_shares(code: str, shares: int) -> int:
    if shares <= 0:
        return 0
    rounded = (int(shares) // 100) * 100
    return rounded if rounded >= min_lot(code) else 0


def limit_prices(prev_close: float | None, rate: Decimal) -> tuple[Decimal | None, Decimal | None]:
    if prev_close is None or prev_close <= 0:
        return None, None
    base = dec(prev_close)
    up = (base * (D("1") + rate)).quantize(Q2, rounding=ROUND_HALF_UP)
    down = (base * (D("1") - rate)).quantize(Q2, rounding=ROUND_HALF_UP)
    return up, down
