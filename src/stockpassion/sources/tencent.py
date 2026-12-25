"""腾讯行情日线适配器——用作独立交叉校验源。

实测记录：

* 2026-12-18：原端点 ``web.ifzq.gtimg.cn/appstock/app/fqkline/get`` 可用。
* 2026-12-19：原端点对本环境整体返回 HTTP 501（腾讯 WAF 拦截，连昨日可取的
  600000 也一样）；改用腾讯另一官方入口
  ``proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get``，实测 200 可用。
* 两套端点行格式前 6 位一致：``[日期, 开, 收, 高, 低, 成交量(手)]``——
  注意第 2、3 位是开、收，不是开、高。
* 成交量单位按板块不同：科创板（688/689）源直接给「股」；其他板块给「手」，
  ×100 得「股」（源按整手取整）。已用同花顺同一交易日成交量逐日对齐验证。
* 新端点单次最多 320 根，且按结束日期往前取（会带上 start 之前的历史），
  适配器按 [start, end] 过滤，调用方不必处理。
* 新端点行尾还有附加字段（实测含换手率、成交额等），本适配器取 ``row[8]``
  作为成交额（单位：万元，×10000 转成元）；``turnover_rate`` 仍不取、为 None。
  2026-12-25 实测 12-23/12-24 全部有行情股票均有 ``row[8]``，如 000001.SZ
  2026-12-22 的 ``169670.29`` 万元 = 1,696,702,900 元，与同花顺 amount 逐位一致。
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
    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get"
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
            volume=_volume_to_shares(canonical, row[5]),
            amount=_amount_to_yuan(row[8]) if len(row) > 8 else None,
            turnover_rate=None,  # 来源不提供（或未启用），查不到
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


def _amount_to_yuan(raw) -> float | None:
    """把腾讯 row[8] 成交额（万元，2 位小数）换算成元；缺失/非数字返回 None，不填 0。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text in ("-", "--"):
        return None
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return round(value * 10000.0, 2)


def _volume_to_shares(canonical_code: str, raw_text) -> int:
    """把腾讯成交量换算成「股」。

    2026-12-19 实测（腾讯备用接口）：
    * 科创板（688/689）：源直接给「股」。5 只 688 股票各 242 个交易日，
      源值 ÷ 同花顺股数 恒为 1.000（如 688213 于 2024-10-09 源值 18,821,658）。
    * 其他板块：源给「手」，×100 得「股」（源按整手取整）。
    """
    value = float(raw_text)
    body, exchange = canonical_code.split(".", 1)
    if exchange == "SH" and body[:3] in ("688", "689"):
        return int(round(value))
    return int(round(value * 100))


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
