"""带节流、退避与计数的最小 HTTP 抓取器。

给全市场抓取用：单只之间保持最小间隔，遇到 429/403 按指数退避重试，
累计限流次数达到阈值就中止（Stage A 停止条件之一），并把请求数、重试数、
限流数、睡眠时长全部记账，供试跑报告使用。
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from stockpassion.http import FetchError, NotFoundError

DEFAULT_TIMEOUT = 20.0
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

RATE_LIMIT_STATUS = frozenset({429, 403})
TRANSIENT_STATUS = frozenset({500, 502, 503, 504})


class ThrottleError(FetchError):
    """抓取失败（已按策略重试）。"""


class RateLimitError(ThrottleError):
    """遇到限流且重试耗尽。"""


class RateLimitAbort(RateLimitError):
    """累计限流响应达到阈值，按停止条件中止。"""


class FetchFailedError(ThrottleError):
    """非限流类的抓取失败（404、网络错误、5xx 重试耗尽等）。"""


@dataclass
class FetchStats:
    """抓取计数，全部为累计值。"""

    requests: int = 0  # 实际发出的 HTTP 请求数（含重试）
    retries: int = 0  # 重试次数
    rate_limit_hits: int = 0  # 收到 429/403 的次数
    transient_errors: int = 0  # 5xx / 网络异常次数
    sleep_seconds: float = 0.0  # 节流 + 退避累计睡眠秒数


class ThrottledFetcher:
    """可调用对象：``fetcher(url) -> text``。

    参数可注入 opener / sleeper / clock，便于测试退避逻辑而不用真的等待。
    """

    def __init__(
        self,
        *,
        min_interval: float = 0.3,
        max_retries: int = 2,
        backoff_base: float = 2.0,
        max_rate_limit_hits: int = 3,
        timeout: float = DEFAULT_TIMEOUT,
        headers: dict[str, str] | None = None,
        opener=None,
        sleeper=None,
        clock=None,
    ) -> None:
        if min_interval < 0:
            raise ValueError("min_interval 不能为负")
        if max_retries < 0:
            raise ValueError("max_retries 不能为负")
        if max_rate_limit_hits < 1:
            raise ValueError("max_rate_limit_hits 至少为 1")
        if backoff_base <= 0:
            raise ValueError("backoff_base 必须为正")

        self._min_interval = float(min_interval)
        self._max_retries = int(max_retries)
        self._backoff_base = float(backoff_base)
        self._max_rate_limit_hits = int(max_rate_limit_hits)
        self._timeout = float(timeout)
        self._headers = {"User-Agent": DEFAULT_UA, "Accept": "*/*"}
        if headers:
            self._headers.update(headers)
        self._opener = opener or urllib.request.urlopen
        self._sleeper = sleeper or time.sleep
        self._clock = clock or time.monotonic
        self._last_request_at: float | None = None
        self.stats = FetchStats()

    def _sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        self.stats.sleep_seconds += seconds
        self._sleeper(seconds)

    def _wait_min_interval(self) -> None:
        if self._last_request_at is None or self._min_interval <= 0:
            return
        elapsed = self._clock() - self._last_request_at
        if elapsed < self._min_interval:
            self._sleep(self._min_interval - elapsed)

    def _backoff_delay(self, attempt: int, retry_after: float | None = None) -> float:
        delay = self._backoff_base * (2 ** attempt)
        if retry_after is not None and retry_after > delay:
            delay = retry_after
        return delay

    @staticmethod
    def _retry_after_seconds(headers) -> float | None:
        if headers is None:
            return None
        raw = headers.get("Retry-After")
        if raw is None:
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        return value if value >= 0 else None

    def __call__(self, url: str) -> str:
        self._wait_min_interval()
        attempt = 0
        while True:
            self.stats.requests += 1
            self._last_request_at = self._clock()
            try:
                request = urllib.request.Request(url, headers=self._headers)
                with self._opener(request, timeout=self._timeout) as response:
                    payload = response.read()
                return payload.decode("utf-8", errors="replace")
            except urllib.error.HTTPError as exc:
                status = exc.code
                if status in RATE_LIMIT_STATUS:
                    self.stats.rate_limit_hits += 1
                    if self.stats.rate_limit_hits >= self._max_rate_limit_hits:
                        raise RateLimitAbort(
                            f"累计限流 {self.stats.rate_limit_hits} 次（HTTP {status}），"
                            f"达到中止阈值 {self._max_rate_limit_hits}，停止抓取: {url}"
                        ) from None
                    if attempt < self._max_retries:
                        self._sleep(
                            self._backoff_delay(
                                attempt, self._retry_after_seconds(exc.headers)))
                        self.stats.retries += 1
                        attempt += 1
                        continue
                    raise RateLimitError(
                        f"限流重试耗尽（HTTP {status}，{attempt + 1} 次尝试）: {url}"
                    ) from None
                if status == 404:
                    raise NotFoundError(f"HTTP 404: {url}") from None
                if status in TRANSIENT_STATUS:
                    self.stats.transient_errors += 1
                    if attempt < self._max_retries:
                        self._sleep(
                            self._backoff_delay(
                                attempt, self._retry_after_seconds(exc.headers)))
                        self.stats.retries += 1
                        attempt += 1
                        continue
                    raise FetchFailedError(
                        f"服务端错误重试耗尽（HTTP {status}，{attempt + 1} 次尝试）: {url}"
                    ) from None
                raise FetchFailedError(f"HTTP {status}: {url}") from None
            except Exception as exc:  # 网络错误类型多，统一收口
                self.stats.transient_errors += 1
                if attempt < self._max_retries:
                    self._sleep(self._backoff_delay(attempt))
                    self.stats.retries += 1
                    attempt += 1
                    continue
                raise FetchFailedError(
                    f"网络抓取失败（{attempt + 1} 次尝试）: {url} 最后错误: {exc!r}"
                ) from None
