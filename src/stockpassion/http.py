"""最小 HTTP 客户端：只用标准库，统一 UA / 超时 / 重试。

不引入第三方依赖，避免 Stage 0 被环境差异拖住。
"""

from __future__ import annotations

import time
import urllib.error
import urllib.request

DEFAULT_TIMEOUT = 20.0
DEFAULT_RETRIES = 3
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


class FetchError(RuntimeError):
    """抓取失败（已按重试次数尝试过）。"""


class NotFoundError(FetchError):
    """HTTP 404：该地址没有数据（例如尚未上市年份），不重试。"""


def fetch_text(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    backoff: float = 1.0,
) -> str:
    """GET 一个 URL 并返回文本；失败重试后抛 FetchError。"""
    if retries < 1:
        raise ValueError("retries 至少为 1")

    request_headers = {"User-Agent": DEFAULT_UA, "Accept": "*/*"}
    if headers:
        request_headers.update(headers)

    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            request = urllib.request.Request(url, headers=request_headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = response.read()
            return payload.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise NotFoundError(f"HTTP 404: {url}") from None
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(backoff * (attempt + 1))
        except Exception as exc:  # 网络错误类型多，统一收口
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(backoff * (attempt + 1))

    raise FetchError(f"抓取失败({retries} 次): {url} 最后一次错误: {last_error!r}")
