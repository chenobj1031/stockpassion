"""代码标准化测试。"""

from __future__ import annotations

import pytest

from stockpassion.symbols import (
    UnsupportedSymbolError,
    normalize_code,
    split_code,
    to_tencent_symbol,
    to_ths_symbol,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("600000", "600000.SH"),
        ("600000.SH", "600000.SH"),
        ("sh600000", "600000.SH"),
        ("SH600000", "600000.SH"),
        ("000001", "000001.SZ"),
        ("300750", "300750.SZ"),
        (" 600519 ", "600519.SH"),
        ("688981", "688981.SH"),
    ],
)
def test_normalize_code_accepts_common_forms(raw, expected):
    assert normalize_code(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "60000", "6000000", "ABCDEF", "830799.BJ", "000001.SH", "600000.SZ", None],
)
def test_normalize_code_rejects_bad_input(raw):
    with pytest.raises(UnsupportedSymbolError):
        normalize_code(raw)


def test_beijing_exchange_is_explicitly_unsupported():
    """北交所在 Stage 0 数据源未验证，必须明确报错而不是悄悄当成深市。"""
    with pytest.raises(UnsupportedSymbolError) as excinfo:
        normalize_code("830799")
    assert "未验证" in str(excinfo.value)


def test_split_and_source_symbols():
    assert split_code("600000.SH") == ("600000", "SH")
    assert to_ths_symbol("000001.SZ") == "hs_000001"
    assert to_tencent_symbol("600519.SH") == "sh600519"
