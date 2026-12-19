"""同花顺（d.10jqka.com.cn）日线适配器。

实测记录（2026-12-18，本环境）：

* 端点：``https://d.10jqka.com.cn/v6/line/hs_<6位代码>/<复权标志>/<年份>.js``
* 复权标志：``00`` 不复权、``01`` 前复权、``02`` 后复权（同一天三套价格实测一致于
  腾讯对应口径，见 scripts/stage0_ingest.py 的交叉校验输出）
* 返回体形如 ``quotebridge_v6_line_hs_600000_01_2024({...})``，取括号内 JSON
* ``data`` 字段是分号分隔的行，每行逗号分隔：
  ``date,open,high,low,close,volume(股),amount(元),turnover_rate(%),?,?,flag``
  末尾 3 个字段的语义在公开文档里查不到，本适配器忽略且不入库。
* 价格精度为 0.01 元；来源不提供复权因子，故 ``adj_factor`` 恒为 None（查不到）。
"""

from __future__ import annotations

import json
import re
from datetime import date

from stockpassion.http import FetchError, NotFoundError, fetch_text
from stockpassion.models import (
    ADJUST_BACKWARD,
    ADJUST_FORWARD,
    ADJUST_RAW,
    BarValidationError,
    DailyBar,
)
from stockpassion.sources.base import SourceError
from stockpassion.symbols import normalize_code, to_ths_symbol

SOURCE_NAME = "ths"

_URL_TEMPLATE = "https://d.10jqka.com.cn/v6/line/{symbol}/{flag}/{year}.js"
_FULL_URL_TEMPLATE = "https://d.10jqka.com.cn/v6/line/{symbol}/00/0.js"

_ADJUST_FLAGS = {
    ADJUST_RAW: "00",
    ADJUST_FORWARD: "01",
    ADJUST_BACKWARD: "02",
}

_HEADERS = {"Referer": "https://stockpage.10jqka.com.cn/"}

_WRAPPER_RE = re.compile(r"^[\w.]*\(.*\)\s*;?\s*$", re.S)


def url_for(code: str, adjust: str, year: int) -> str:
    """拼出某代码某复权口径某年的请求地址。"""
    return _URL_TEMPLATE.format(symbol=to_ths_symbol(code), flag=_flag(adjust), year=year)


def full_history_url(code: str) -> str:
    """不复权全历史报文地址（``0.js``）：一只票一次请求，含 2023-2026。

    实测（2026-12-19）与分年 ``00/<year>.js`` 报文格式相同；600000 的 2024 年
    242 根逐根相等。单只报文较大（约 0.2~0.4MB），全量抓取用它把请求数从
    4 次/只降到 1 次/只。
    """
    return _FULL_URL_TEMPLATE.format(symbol=to_ths_symbol(code))


def index_url_for(index_symbol: str, adjust: str, year: int) -> str:
    """拼出指数（如 hs_1A0001 上证指数）的年份日线地址。

    指数的路径段形如 ``hs_1A0001``，与个股 ``hs_600000`` 同构，
    但不能走 normalize_code（不是 6 位数字），因此单独一个入口。
    """
    if not re.fullmatch(r"[A-Za-z0-9_]{1,16}", index_symbol):
        raise SourceError(f"指数代码格式异常: {index_symbol!r}")
    return _URL_TEMPLATE.format(symbol=index_symbol, flag=_flag(adjust), year=year)


def dates_from_payload(text: str) -> list[date]:
    """只从返回体里取日期列表，用于构建交易日历。"""
    body = _unwrap(text)
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise SourceError(f"JSON 解析失败: {exc}") from None
    if not isinstance(payload, dict):
        raise SourceError("JSON 顶层不是对象")
    raw_rows = payload.get("data")
    if raw_rows is None or not isinstance(raw_rows, str):
        raise SourceError("返回体缺少 data 字段或类型异常")
    dates: list[date] = []
    for chunk in raw_rows.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        fields = chunk.split(",")
        dates.append(_parse_date(fields[0], chunk))
    return dates


def _flag(adjust: str) -> str:
    try:
        return _ADJUST_FLAGS[adjust]
    except KeyError:
        raise SourceError(f"同花顺适配器不支持复权口径: {adjust!r}") from None


def _unwrap(text: str) -> str:
    """从 ``callback({...})`` 里取出 JSON 主体。"""
    if not _WRAPPER_RE.match(text.strip()):
        raise SourceError(f"返回体不是预期的回调包裹格式: {text[:80]!r}")
    start = text.find("(")
    end = text.rfind(")")
    if start < 0 or end <= start:
        raise SourceError(f"返回体缺少括号包裹: {text[:80]!r}")
    return text[start + 1 : end]


def parse_payload(
    text: str,
    *,
    code: str,
    adjust: str,
    source: str = SOURCE_NAME,
    date_from: date | None = None,
    date_to: date | None = None,
    include_turnover_rate: bool = True,
) -> list[DailyBar]:
    """把一次年份接口返回体解析成日线列表（保持来源顺序，不排序）。

    ``date_from`` / ``date_to`` 可选：先按日期过滤再校验，用于全历史报文
    （0.js）只取目标区间，避免区间外的远古历史脏行阻断目标区间。
    ``include_turnover_rate=False`` 时把换手率统一置 None：实测 0.js 的
    换手率列在不同请求间随机有值/空值（同一只票 000070 三次请求两次有值
    一次为空，其余 OHLCV/成交额一致），全量 raw 为保证可复现不落该列。
    """
    canonical = normalize_code(code)
    body = _unwrap(text)
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise SourceError(f"JSON 解析失败: {exc}") from None
    if not isinstance(payload, dict):
        raise SourceError("JSON 顶层不是对象")

    raw_rows = payload.get("data")
    if raw_rows is None:
        raise SourceError("返回体缺少 data 字段")
    if not isinstance(raw_rows, str):
        raise SourceError(f"data 字段类型异常: {type(raw_rows).__name__}")
    if not raw_rows.strip():
        return []  # 该年份无数据（例如未上市或未来年份），如实返回空

    bars: list[DailyBar] = []
    for chunk in raw_rows.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        fields = chunk.split(",")
        if len(fields) < 8:
            raise SourceError(f"行字段不足 8 个: {chunk!r}")
        trade_date = _parse_date(fields[0], chunk)
        if date_from is not None and trade_date < date_from:
            continue
        if date_to is not None and trade_date > date_to:
            continue
        bar = DailyBar(
            code=canonical,
            trade_date=trade_date,
            open=_parse_price(fields[1], chunk),
            high=_parse_price(fields[2], chunk),
            low=_parse_price(fields[3], chunk),
            close=_parse_price(fields[4], chunk),
            volume=_parse_optional_int(fields[5]),
            amount=_parse_optional_float(fields[6]),
            turnover_rate=(
                _parse_optional_float(fields[7]) if include_turnover_rate else None),
            adjust=adjust,
            source=source,
            adj_factor=None,  # 来源不提供，查不到
        )
        try:
            bar.validate()
        except BarValidationError as exc:
            raise SourceError(f"来源数据不满足不变量: {exc} | 原始行: {chunk!r}") from None
        bars.append(bar)
    return bars


def _parse_date(text: str, row: str) -> date:
    text = text.strip()
    if len(text) != 8 or not text.isdigit():
        raise SourceError(f"日期格式异常: {row!r}")
    return date(int(text[:4]), int(text[4:6]), int(text[6:8]))


def _parse_price(text: str, row: str) -> float:
    value = _parse_optional_float(text)
    if value is None:
        raise SourceError(f"价格为空: {row!r}")
    return value


def _parse_optional_float(text: str | None) -> float | None:
    if text is None:
        return None
    text = text.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        raise SourceError(f"数值无法解析: {text!r}") from None


def _parse_optional_int(text: str | None) -> int | None:
    value = _parse_optional_float(text)
    if value is None:
        return None
    if value != int(value):
        raise SourceError(f"成交量不是整数: {text!r}")
    return int(value)


class ThsDailyBarSource:
    """同花顺日线数据源。

    ``fetcher`` 默认真实抓取；测试可注入内存 fetcher（只替换传输层，不替换解析层）。
    """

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
        _flag(adjust)  # 提前校验口径
        canonical = normalize_code(code)

        collected: dict[date, DailyBar] = {}
        for year in range(start.year, end.year + 1):
            try:
                text = self._fetch(url_for(canonical, adjust, year))
            except NotFoundError:
                # 该年份接口 404：实测为尚未上市年份（如 2026 年上市的新股查 2024 年），
                # 按"该年无数据"处理，继续其他年份。
                continue
            for bar in parse_payload(text, code=canonical, adjust=adjust):
                if not (start <= bar.trade_date <= end):
                    continue
                if bar.trade_date in collected:
                    raise SourceError(
                        f"{canonical} {bar.trade_date} 在多次抓取中重复出现，拒绝覆盖")
                collected[bar.trade_date] = bar

        return [collected[day] for day in sorted(collected)]


__all__ = [
    "SOURCE_NAME",
    "ThsDailyBarSource",
    "parse_payload",
    "url_for",
    "FetchError",
]
