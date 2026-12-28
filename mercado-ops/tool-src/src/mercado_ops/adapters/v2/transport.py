"""Adapter HTTP 传输层（纯执行面；注入式，便于 fake HTTP 测试）。

边界与纪律：

- **不做任何自动重试**（写请求绝不重发；读请求同样不重试——失败语义保持确定，
  由 Worker 统一映射 UNKNOWN 后做只读对账）。
- 传输层只关心字节与状态码；JSON 语义在 ``client.py`` 处理。
- 网络不确定失败以确定性的 ``TransportFailure`` 表达（reason 只取固定 token）：
  ``timeout``/``disconnect``/``response_lost``；2xx 但正文不可解码（连接中断在
  读正文时）也归入 ``timeout``/``disconnect``。HTTP 非 2xx 以 ``HttpFailure``
  表达（携带状态码与原始正文，由 client 决定是否读取标识符）。
- 真实实现用 urllib（标准库，无新依赖）；测试注入 ``FakeHttpTransport``。
"""

from __future__ import annotations

import socket
import ssl
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class TransportFailureReason(str, Enum):
    TIMEOUT = "timeout"
    DISCONNECT = "disconnect"
    RESPONSE_LOST = "response_lost"
    MALFORMED_RESPONSE = "malformed_response"


class TransportFailure(Exception):
    """不确定传输失败（Worker → Submission UNKNOWN；禁止自动重发）。"""

    def __init__(
        self,
        reason: object,
        message: str,
        *,
        method: str | None = None,
        endpoint: str | None = None,
    ) -> None:
        if isinstance(reason, TransportFailureReason):
            parsed = reason
        elif isinstance(reason, str):
            try:
                parsed = TransportFailureReason(reason)
            except ValueError as exc:
                raise ValueError(f"unknown transport failure reason: {reason!r}") from exc
        else:
            raise ValueError("reason must be a string")
        super().__init__(message)
        self.reason = parsed
        self.message = message
        self.method = method
        self.endpoint = endpoint


class HttpFailure(Exception):
    """渠道返回非 2xx（确定性状态码；正文原样保留供 client 安全提取标识符）。"""

    def __init__(
        self,
        status: int,
        body_bytes: bytes,
        *,
        method: str | None = None,
        endpoint: str | None = None,
    ) -> None:
        super().__init__(f"http {status}")
        self.status = status
        self.body_bytes = body_bytes
        self.method = method
        self.endpoint = endpoint


@dataclass(frozen=True, slots=True)
class HttpExchange:
    """一次成功（2xx）传输的结果：状态码 + 原始头部 + 原始正文字节。"""

    status: int
    headers: Mapping[str, str]
    body_bytes: bytes


class HttpTransport(Protocol):
    """注入式传输读面：``request`` 成功返回 2xx 交换；非 2xx 抛
    ``HttpFailure``；网络不确定失败抛 ``TransportFailure``；不自动重试。"""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body_bytes: bytes | None,
        timeout_seconds: float | None = None,
    ) -> HttpExchange: ...


class UrllibJsonTransport:
    """基于 urllib 的真实传输实现（标准库；超时可配；不自动重试）。"""

    def __init__(
        self,
        *,
        default_timeout_seconds: float = 30.0,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._default_timeout = default_timeout_seconds
        self._ssl_context = ssl_context

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body_bytes: bytes | None,
        timeout_seconds: float | None = None,
    ) -> HttpExchange:
        timeout = self._default_timeout if timeout_seconds is None else timeout_seconds
        request = Request(url, data=body_bytes, method=method)
        for key, value in headers.items():
            request.add_header(key, value)
        try:
            with urlopen(request, timeout=timeout, context=self._ssl_context) as response:
                status = int(response.status)
                body = response.read()
                response_headers = {
                    str(key).lower(): str(value)
                    for key, value in response.headers.items()
                }
                return HttpExchange(
                    status=status, headers=response_headers, body_bytes=body
                )
        except HTTPError as exc:
            status = int(exc.code)
            try:
                body = exc.read()
            except Exception:
                body = b""
            failure = HttpFailure(
                status, body, method=method, endpoint=_endpoint_token(url)
            )
            if status == 429 and exc.headers:
                failure.retry_after = exc.headers.get("Retry-After")
            raise failure from exc
        except (TimeoutError, socket.timeout) as exc:
            raise TransportFailure(
                TransportFailureReason.TIMEOUT,
                "channel request timed out",
                method=method,
                endpoint=_endpoint_token(url),
            ) from exc
        except (ssl.SSLError, URLError, OSError) as exc:
            raise TransportFailure(
                TransportFailureReason.DISCONNECT,
                "channel connection failed",
                method=method,
                endpoint=_endpoint_token(url),
            ) from exc


def _endpoint_token(url: str) -> str:
    """从完整 URL 提取稳定 endpoint 标识（只保留路径与 query 名，去除站点值）。"""
    path = url.split("?", 1)[0]
    return path.rsplit("/", 1)[-1] or "root"


class FakeHttpTransport:
    """测试用 fake 传输（由测试脚本注册确定性应答/异常序列）。

    - ``responses``：按顺序消费的 ``(status, headers, body_bytes)`` 应答；
      ``body`` 可为 bytes（原样）或 dict/list（JSON 编码）或 None（空正文）。
    - ``failures``：按顺序消费的 ``TransportFailure``/异常实例（模拟超时/断线等）。
    - 记录每次请求 ``(method, url, headers, body_bytes)`` 供断言；header 原样保留
      （含测试自造的 Authorization），脱敏由独立模块负责验证。
    """

    def __init__(
        self,
        *,
        responses: list[Any] | None = None,
        failures: list[BaseException] | None = None,
        default_status: int = 200,
        default_headers: Mapping[str, str] | None = None,
    ) -> None:
        self._responses = list(responses or [])
        self._failures = list(failures or [])
        self._default_status = default_status
        self._default_headers = dict(default_headers or {})
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        body_bytes: bytes | None,
        timeout_seconds: float | None = None,
    ) -> HttpExchange:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body_bytes,
            }
        )
        if self._failures:
            failure = self._failures.pop(0)
            raise failure
        if self._responses:
            response = self._responses.pop(0)
        else:
            response = None
        if response is None:
            status, response_headers, body = self._default_status, dict(self._default_headers), None
        elif isinstance(response, tuple) and len(response) == 3:
            status, response_headers, body = response
        else:
            raise AssertionError(f"invalid fake response entry: {response!r}")
        if body is None:
            body_bytes = b""
        elif isinstance(body, bytes):
            body_bytes = body
        elif isinstance(body, str):
            body_bytes = body.encode("utf-8")
        elif isinstance(body, (dict, list)):
            import json as _json

            body_bytes = _json.dumps(body, ensure_ascii=False).encode("utf-8")
        else:
            raise AssertionError(f"invalid fake body: {body!r}")
        if status < 200 or status >= 300:
            raise HttpFailure(
                status,
                body_bytes,
                method=method,
                endpoint=_endpoint_token(url),
            )
        return HttpExchange(
            status=status,
            headers={str(key).lower(): str(value) for key, value in response_headers.items()},
            body_bytes=body_bytes,
        )
