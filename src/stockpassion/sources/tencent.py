"""腾讯行情（web.ifzq.gtimg.cn）日线适配器——用作独立交叉校验源。

实测记录（2026-12-18，本环境）：

* 端点：``https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=<sym>,day,<start>,<end>,<count>,<fq>``
* ``fq`` 取 ``qfq`` 为前复权（返回键 ``qfqday``），留空为不复权（返回键 ``day``）
* 行格式：``[日期, 开, 收, 高, 低, 成交量(手)]``——注意第 2、3 位是开、收，不是开、高
* 成交量单位是「手」，×100 得「股」；该换算已用同花顺同一交易日成交量对齐验证
* 单次最多约 320 根，来源不提供成交额/换手率/复权因子，对应字段为 None（查不到）
"""

from __future__ import annotations

import json
from datetime import date

from stockpassion.http import fetch_text
from stockpassion.models import ADJUST_FORWARD, ADJUST_RAW, BarValidationError, DailyBar
from stockpassion.sources.base import SourceError
from stockpassion.symbols import normalize_code, to_tencent_symbol

SOURCE_NAME = "tencent"

_URL_TEMPLATE = (
    "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
    "?param={symbol},day,{start},{end},{count},{fq}"
)

_ADJUST_ARGS = {ADJUST_RAW: ("", "day"), ADJUST_FORWARD: ("qfq", "qfqday")}

_HEADERS = {"Referer": "https://gu.qq.com/"}
_MAX_COUNT = 320


def url_for(code: str, adjust: str, start: date, end: date, count: int = _MAX_COUNT) -> str:
    try:
        fq_arg, _ = _ADJUST_ARGS[adjust]
    except KeyError:
        raise SourceError(f"腾讯适配器不支持复权口径: {adjust!r}") from None
    return _URL_TEMPLATE.format(
        symbol=to_tencent_symbol(code),
        start=start.isoformat(),
        end=end.isoformat(),
        count=count,
        fq=fq_arg,
    )


def parse_payload(text: str, *, code: str, adjust: str, source: str = SOURCE_NAME) -> list[DailyBar]:
    """解析腾讯日线返回体（保持来源顺序）。"""
    canonical = normalize_code(code)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SourceError(f"JSON 解析失败: {exc}") from None

    if not isinstance(payload, dict) or payload.get("code") != 0:
        raise SourceError(f"返回体 code 非 0: {str(payload)[:120]!r}")

    _, key = _ADJUST_ARGS[adjust]
    node = (payload.get("data") or {}).get(to_tencent_symbol(canonical)) or {}
    rows = node.get(key)
    if rows is None:
        raise SourceError(f"返回体缺少 {key} 字段")
    if not rows:
        return []

    bars: list[DailyBar] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            raise SourceError(f"行结构异常: {row!r}")
        bar = DailyBar(
            code=canonical,
            trade_date=_parse_date(row[0]),
            open=float(row[1]),
            close=float(row[2]),
            high=float(row[3]),
            low=float(row[4]),
            volume=int(round(float(row[5]) * 100)),  # 手 -> 股（源按整手取整）
            amount=None,  # 来源不提供，查不到
            turnover_rate=None,  # 来源不提供，查不到
            adjust=adjust,
            source=source,
            adj_factor=None,  # 来源不提供，查不到
        )
        try:
            bar.validate()
        except BarValidationError as exc:
            raise SourceError(f"来源数据不满足不变量: {exc} | 原始行: {row!r}") from None
        bars.append(bar)
    return bars


def _parse_date(text: str) -> date:
    parts = str(text).split("-")
    if len(parts) != 3:
        raise SourceError(f"日期格式异常: {text!r}")
    return date(int(parts[0]), int(parts[1]), int(parts[2]))


class TencentDailyBarSource:
    """腾讯日线数据源，仅用于交叉校验，不作为主源。"""

    name = SOURCE_NAME

    def __init__(self, fetcher=None) -> None:
        self._fetch = fetcher or (lambda url: fetch_text(url, headers=_HEADERS))

    def fetch_bars(
        self,
        code: str,
        start: date,
        end: date,
        *,
        adjust: str = ADJUST_FORWARD,
    ) -> list[DailyBar]:
        if start > end:
            raise ValueError(f"start({start}) 晚于 end({end})")
        if adjust not in _ADJUST_ARGS:
            raise SourceError(f"腾讯适配器不支持复权口径: {adjust!r}")
        canonical = normalize_code(code)

        bars = parse_payload(
            self._fetch(url_for(canonical, adjust, start, end)),
            code=canonical,
            adjust=adjust,
        )
        return [bar for bar in bars if start <= bar.trade_date <= end]


__all__ = ["SOURCE_NAME", "TencentDailyBarSource", "parse_payload", "url_for"]
