"""测试公共夹具。

fixtures/ 下的行情、日历与股票池样本都是真实抓取样本
（2026-12-18 / 2026-12-19 抓取），测试只读这些样本，不联网、不 mock 解析层。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures"

THS_RAW_2024 = FIXTURE_DIR / "ths_hs_600000_00_2024.js"
THS_FORWARD_2024 = FIXTURE_DIR / "ths_hs_600000_01_2024.js"
TENCENT_FORWARD_2024 = FIXTURE_DIR / "tencent_sh600000_qfq_2024.json"
TENCENT_PROXY_600000 = FIXTURE_DIR / "tencent_proxy_sh600000_qfq_2024.json"
TENCENT_PROXY_688213 = FIXTURE_DIR / "tencent_proxy_sh688213_qfq_2024.json"
TENCENT_PROXY_003011 = FIXTURE_DIR / "tencent_proxy_sz003011_qfq_2024.json"
SINA_PAGE1 = FIXTURE_DIR / "sina_hs_a_page1.json"
CALENDAR_2023_2026 = FIXTURE_DIR / "calendar_ths_1A0001_2023_2026.json"

PILOT_DIR = REPO_ROOT / "pilot"
UNIVERSE_SNAPSHOT = PILOT_DIR / "universe_snapshot_20261219.csv"
UNIVERSE_META = PILOT_DIR / "universe_snapshot_20261219.meta.json"
PILOT_50 = PILOT_DIR / "pilot_50.json"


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
def tencent_proxy_600000_text() -> str:
    return read_text(TENCENT_PROXY_600000)


@pytest.fixture(scope="session")
def tencent_proxy_688213_text() -> str:
    return read_text(TENCENT_PROXY_688213)


@pytest.fixture(scope="session")
def tencent_proxy_003011_text() -> str:
    return read_text(TENCENT_PROXY_003011)


@pytest.fixture(scope="session")
def sina_page1_payload() -> list:
    return json.loads(read_text(SINA_PAGE1))


@pytest.fixture(scope="session")
def calendar_payload() -> dict:
    return json.loads(read_text(CALENDAR_2023_2026))


@pytest.fixture(scope="session")
def calendar_path() -> Path:
    return CALENDAR_2023_2026


@pytest.fixture(scope="session")
def universe_snapshot_path() -> Path:
    return UNIVERSE_SNAPSHOT


@pytest.fixture(scope="session")
def universe_meta() -> dict:
    return json.loads(read_text(UNIVERSE_META))


@pytest.fixture(scope="session")
def pilot_payload() -> dict:
    return json.loads(read_text(PILOT_50))
