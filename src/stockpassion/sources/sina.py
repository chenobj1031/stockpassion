"""新浪日线适配器（补缺源，仅 raw）。

实测（2026-12-20，本环境）：
* 端点 ``https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData``
* 参数 ``symbol=sh600000&scale=240&ma=no&datalen=2000``，返回 JSON 数组，按日期升序；
  单次 ``datalen=2000`` 可覆盖 2018 至今（足够 2021-2026 全区间）。
* 每行字段：``day/open/high/low/close/volume``；volume 实测为股（与同花顺一致口径），
  不提供成交额、换手率、复权因子，统一置 None。
"""

from __future__ import annotations

import json
from datetime import date

from stockpassion.http import fetch_text
from stockpassion.models import ADJUST_RAW, BarValidationError, DailyBar
from stockpassion.sources.base import SourceError
from stockpassion.symbols import normalize_code, to_tencent_symbol

SOURCE_NAME = "sina"

_URL_TEMPLATE = (
    "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "CN_MarketData.getKLineData?symbol={symbol}&scale=240&ma=no&datalen={datalen}"
)
_HEADERS = {"Referer": "https://finance.sina.com.cn/"}


def url_for(code: str, datalen: int = 2000) -> str:
    return _URL_TEMPLATE.format(symbol=to_tencent_symbol(code), datalen=int(datalen))


def parse_payload(text: str, *, code: str, source: str = SOURCE_NAME) -> list[DailyBar]:
    canonical = normalize_code(code)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SourceError(f"新浪日线 JSON 解析失败: {exc}") from None
    if not isinstance(payload, list):
        raise SourceError(f"新浪日线返回不是数组: {str(payload)[:120]!r}")
    bars: list[DailyBar] = []
    for row in payload:
        if not isinstance(row, dict):
            raise SourceError(f"新浪日线行结构异常: {row!r}")
        try:
            trade_date = date.fromisoformat(str(row["day"])[:10])
            bar = DailyBar(
                code=canonical,
                trade_date=trade_date,
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=int(float(row["volume"])),
                amount=None,
                turnover_rate=None,
                adjust=ADJUST_RAW,
                source=source,
                adj_factor=None,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise SourceError(f"新浪日线行字段异常: {row!r} ({exc})") from None
        # 实测新浪个别行是停牌/占位行：
        # * 688089 等 2024-11-06 返回 open/high/low/close 全 0；
        # * 600095 2025-03-17/18 返回沿用前收的 OHLC 但 volume=0。
        # 两者都不是可成交日线，跳过并让调用方按缺口处理，不把占位行补进库。
        if min(bar.open, bar.high, bar.low, bar.close) <= 0 or (bar.volume or 0) <= 0:
            continue
        try:
            bar.validate()
        except BarValidationError as exc:
            raise SourceError(f"新浪日线不满足不变量: {exc} | 原始行: {row!r}") from None
        bars.append(bar)
    return bars


class SinaDailyBarSource:
    name = SOURCE_NAME

    def __init__(self, fetcher=None) -> None:
        self._fetch = fetcher or (lambda url: fetch_text(url, headers=_HEADERS))

    def fetch_bars(
        self, code: str, start: date, end: date, *, datalen: int = 2000
    ) -> list[DailyBar]:
        if start > end:
            raise ValueError(f"start({start}) 晚于 end({end})")
        canonical = normalize_code(code)
        bars = parse_payload(self._fetch(url_for(canonical, datalen)), code=canonical)
        return [bar for bar in bars if start <= bar.trade_date <= end]


__all__ = ["SOURCE_NAME", "SinaDailyBarSource", "parse_payload", "url_for"]
