"""中性股票池（point-in-time 指数成分）可行性设计用到的纯规则函数。

本模块只做日期边界与资格判定，不下载数据、不跑回测：
* 成分调整公告以“收市后生效”披露时，生效后的第一个交易日才是新名单；
  ``effective_date`` 约定为“新名单生效的第一个交易日”；
* 上市日之前不出现；退市日（终止上市首日）及之后不出现；
* ST/风险警示按带生效日期的状态表切换，不用当前股票简称倒推。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True, slots=True)
class IndexAdjustment:
    index_code: str
    effective_date: date
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    source: str | None = None
    note: str | None = None


def apply_adjustments(
    base_members: set[str] | frozenset[str] | tuple[str, ...],
    adjustments: list[IndexAdjustment] | tuple[IndexAdjustment, ...],
    index_code: str,
    day: date,
) -> frozenset[str]:
    """返回 day 当天该指数的成分集合（只应用 effective_date <= day 的调整）。"""
    members = set(base_members)
    for item in sorted(
        (adj for adj in adjustments if adj.index_code == index_code),
        key=lambda adj: (adj.effective_date, adj.added, adj.removed),
    ):
        if item.effective_date > day:
            break
        members.difference_update(item.removed)
        members.update(item.added)
    return frozenset(members)


def is_listed_on(
    day: date,
    listing_date: date,
    delisting_date: date | None = None,
) -> bool:
    """上市日当天起算已上市；终止上市首日（delisting_date）起不再上市。"""
    if day < listing_date:
        return False
    if delisting_date is not None and day >= delisting_date:
        return False
    return True


def risk_warning_on(
    entries: list[tuple[date, bool]] | tuple[tuple[date, bool], ...],
    day: date,
) -> bool:
    """按带生效日期的状态表返回 day 当天是否 ST/风险警示；无记录按否（不倒推）。"""
    active = False
    for effective_date, is_st in sorted(entries):
        if effective_date <= day:
            active = is_st
        else:
            break
    return active


def eligible_codes_on(
    members: frozenset[str],
    day: date,
    listing_dates: dict[str, date],
    delisting_dates: dict[str, date] | None = None,
) -> frozenset[str]:
    """成分 ∩ 上市且未退市；上市前/退市后不出现。"""
    delisting_dates = delisting_dates or {}
    return frozenset(
        code for code in members
        if code in listing_dates
        and is_listed_on(day, listing_dates[code], delisting_dates.get(code))
    )
