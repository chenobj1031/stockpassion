"""测试公共夹具。

fixtures/ 下的行情与日历文件都是真实抓取样本（2026-12-18 抓取），
测试只读这些样本，不联网、不 mock 解析层。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"

THS_RAW_2024 = FIXTURE_DIR / "ths_hs_600000_00_2024.js"
THS_FORWARD_2024 = FIXTURE_DIR / "ths_hs_600000_01_2024.js"
TENCENT_FORWARD_2024 = FIXTURE_DIR / "tencent_sh600000_qfq_2024.json"
CALENDAR_2023_2026 = FIXTURE_DIR / "calendar_ths_1A0001_2023_2026.json"


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def ths_raw_text() -> str:
    return read_text(THS_RAW_2024)


@pytest.fixture(scope="session")
def ths_forward_text() -> str:
    return read_text(THS_FORWARD_2024)


@pytest.fixture(scope="session")
def tencent_forward_text() -> str:
    return read_text(TENCENT_FORWARD_2024)


@pytest.fixture(scope="session")
def calendar_payload() -> dict:
    return json.loads(read_text(CALENDAR_2023_2026))


@pytest.fixture(scope="session")
def calendar_path() -> Path:
    return CALENDAR_2023_2026
