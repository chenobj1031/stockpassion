"""股票代码标准化。

对外统一使用 <6 位数字>.<交易所> 形式（例：600000.SH）。
"""

from __future__ import annotations

import re

_CODE_RE = re.compile(r"^\d{6}$")

# 首位数字 -> 交易所
_EXCHANGE_BY_LEADING = {
    "6": "SH",
    "9": "SH",  # 沪市 B 股
    "0": "SZ",
    "2": "SZ",  # 深市 B 股
    "3": "SZ",
    "4": "BJ",
    "8": "BJ",
}

SUPPORTED_EXCHANGES = frozenset({"SH", "SZ"})


class UnsupportedSymbolError(ValueError):
    """代码格式不认，或该板块当前数据源未验证。"""


def normalize_code(raw: str) -> str:
    """把各种写法归一成 600000.SH 形式。

    接受 600000 / 600000.SH / sh600000 / SH600000。
    交易所缺省时按首位数字推断；推断为北交所的直接报错（Stage 0 未验证该板块数据源）。
    """
    if not isinstance(raw, str):
        raise UnsupportedSymbolError(f"代码必须是字符串: {raw!r}")
    text = raw.strip().upper().replace(" ", "")
    if not text:
        raise UnsupportedSymbolError("代码为空")

    exchange: str | None = None
    if "." in text:
        body, exchange = text.split(".", 1)
    elif len(text) == 8 and text[:2] in ("SH", "SZ", "BJ"):
        exchange, body = text[:2], text[2:]
    else:
        body = text

    if not _CODE_RE.match(body):
        raise UnsupportedSymbolError(f"代码不是 6 位数字: {raw!r}")

    inferred = _EXCHANGE_BY_LEADING.get(body[0])
    if inferred is None:
        raise UnsupportedSymbolError(f"无法判断交易所: {raw!r}")

    if exchange is None:
        exchange = inferred
    elif exchange != inferred:
        raise UnsupportedSymbolError(
            f"代码 {body} 与交易所 {exchange} 不匹配（按首位推断为 {inferred}）")

    if exchange not in SUPPORTED_EXCHANGES:
        raise UnsupportedSymbolError(
            f"{body}.{exchange} 属于 {exchange} 板块，Stage 0 数据源未验证，查不到")

    return f"{body}.{exchange}"


def split_code(code: str) -> tuple[str, str]:
    """拆分标准代码为 (6 位数字, 交易所)。"""
    canonical = normalize_code(code)
    body, exchange = canonical.split(".", 1)
    return body, exchange


def to_ths_symbol(code: str) -> str:
    """同花顺日线接口使用的代码，如 hs_600000。"""
    body, _ = split_code(code)
    return f"hs_{body}"


def to_tencent_symbol(code: str) -> str:
    """腾讯行情接口使用的代码，如 sh600000。"""
    body, exchange = split_code(code)
    return f"{exchange.lower()}{body}"
