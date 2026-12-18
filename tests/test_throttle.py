"""节流/退避抓取器测试：注入假时钟与假 opener，不真的等待、不联网。"""

from __future__ import annotations

import urllib.error

import pytest

from stockpassion.http import NotFoundError
from stockpassion.throttle import (
    FetchFailedError,
    RateLimitAbort,
    RateLimitError,
    ThrottledFetcher,
)

URL = "https://example.test/data"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 6))
        self.now += seconds


class FakeResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def make_opener(script):
    """script 元素：str/bytes=成功响应；int=该状态码错误；(int, headers)=带响应头错误；异常=抛出。"""
    calls: list[dict] = []

    def opener(request, timeout=None):
        calls.append(
            {
                "url": request.full_url,
                "headers": {k.lower(): v for k, v in request.header_items()},
                "timeout": timeout,
            }
        )
        if not script:
            raise AssertionError("假 opener 脚本已耗尽")
        item = script.pop(0)
        if isinstance(item, Exception):
            raise item
        if isinstance(item, tuple):
            status, headers = item
            raise urllib.error.HTTPError(
                request.full_url, status, "err", headers, None)
        if isinstance(item, int):
            raise urllib.error.HTTPError(request.full_url, item, "err", {}, None)
        body = item if isinstance(item, bytes) else item.encode("utf-8")
        return FakeResponse(body)

    return opener, calls


def build(script, *, min_interval=0.0, max_retries=2, backoff_base=2.0,
          max_rate_limit_hits=3, headers=None):
    clock = FakeClock()
    opener, calls = make_opener(script)
    fetcher = ThrottledFetcher(
        min_interval=min_interval,
        max_retries=max_retries,
        backoff_base=backoff_base,
        max_rate_limit_hits=max_rate_limit_hits,
        headers=headers,
        opener=opener,
        sleeper=clock.sleep,
        clock=clock,
    )
    return fetcher, clock, calls


def test_success_records_request_and_headers():
    fetcher, clock, calls = build(["hello"], headers={"Referer": "https://ref.test/"})
    assert fetcher(URL) == "hello"
    assert fetcher.stats.requests == 1
    assert fetcher.stats.retries == 0
    assert fetcher.stats.rate_limit_hits == 0
    assert clock.sleeps == []
    assert calls[0]["headers"]["referer"] == "https://ref.test/"
    assert "user-agent" in calls[0]["headers"]


def test_min_interval_sleeps_between_requests():
    fetcher, clock, _ = build(["a", "b"], min_interval=0.3)
    assert fetcher(URL) == "a"
    assert fetcher(URL) == "b"
    assert clock.sleeps == [0.3]
    assert fetcher.stats.sleep_seconds == pytest.approx(0.3)
    assert fetcher.stats.requests == 2


def test_429_retries_with_exponential_backoff():
    fetcher, clock, calls = build([429, 429, "ok"], max_retries=2)
    assert fetcher(URL) == "ok"
    assert clock.sleeps == [2.0, 4.0]
    assert fetcher.stats.requests == 3
    assert fetcher.stats.retries == 2
    assert fetcher.stats.rate_limit_hits == 2
    assert len(calls) == 3


def test_persistent_429_hits_rate_limit_abort():
    fetcher, clock, _ = build([429, 429, 429], max_retries=2, max_rate_limit_hits=3)
    with pytest.raises(RateLimitAbort) as excinfo:
        fetcher(URL)
    assert "累计限流 3 次" in str(excinfo.value)
    assert clock.sleeps == [2.0, 4.0]
    assert fetcher.stats.requests == 3
    assert fetcher.stats.rate_limit_hits == 3


def test_rate_limit_abort_threshold_is_configurable():
    fetcher, clock, _ = build([429, 429], max_retries=5, max_rate_limit_hits=2)
    with pytest.raises(RateLimitAbort):
        fetcher(URL)
    assert clock.sleeps == [2.0]
    assert fetcher.stats.requests == 2
    assert fetcher.stats.rate_limit_hits == 2


def test_429_exhausted_retries_raises_rate_limit_error():
    fetcher, clock, _ = build([429, 429], max_retries=1, max_rate_limit_hits=10)
    with pytest.raises(RateLimitError) as excinfo:
        fetcher(URL)
    assert not isinstance(excinfo.value, RateLimitAbort)
    assert clock.sleeps == [2.0]
    assert fetcher.stats.retries == 1
    assert fetcher.stats.rate_limit_hits == 2


def test_403_counts_as_rate_limit():
    fetcher, clock, _ = build([403, "ok"])
    assert fetcher(URL) == "ok"
    assert fetcher.stats.rate_limit_hits == 1
    assert fetcher.stats.retries == 1
    assert clock.sleeps == [2.0]


def test_retry_after_header_is_respected():
    fetcher, clock, _ = build([(429, {"Retry-After": "5"}), "ok"])
    assert fetcher(URL) == "ok"
    assert clock.sleeps == [5.0]  # max(退避 2s, Retry-After 5s)


def test_5xx_is_retried_as_transient():
    fetcher, clock, _ = build([502, "ok"])
    assert fetcher(URL) == "ok"
    assert fetcher.stats.transient_errors == 1
    assert fetcher.stats.retries == 1
    assert fetcher.stats.rate_limit_hits == 0
    assert clock.sleeps == [2.0]


def test_404_is_not_retried():
    fetcher, clock, calls = build([404])
    with pytest.raises(NotFoundError):
        fetcher(URL)
    assert fetcher.stats.requests == 1
    assert fetcher.stats.retries == 0
    assert clock.sleeps == []
    assert len(calls) == 1


def test_network_error_retries_then_fails():
    fetcher, clock, _ = build(
        [urllib.error.URLError("dns"), urllib.error.URLError("dns")], max_retries=1)
    with pytest.raises(FetchFailedError):
        fetcher(URL)
    assert fetcher.stats.requests == 2
    assert fetcher.stats.retries == 1
    assert fetcher.stats.transient_errors == 2
    assert clock.sleeps == [2.0]


def test_other_4xx_not_retried():
    fetcher, clock, _ = build([400])
    with pytest.raises(FetchFailedError):
        fetcher(URL)
    assert fetcher.stats.requests == 1
    assert fetcher.stats.retries == 0
    assert clock.sleeps == []


def test_bad_parameters_rejected():
    with pytest.raises(ValueError):
        ThrottledFetcher(min_interval=-1)
    with pytest.raises(ValueError):
        ThrottledFetcher(max_retries=-1)
    with pytest.raises(ValueError):
        ThrottledFetcher(max_rate_limit_hits=0)
    with pytest.raises(ValueError):
        ThrottledFetcher(backoff_base=0)
