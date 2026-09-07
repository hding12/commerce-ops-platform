"""渠道请求/响应的脱敏快照合同（S6-01，V2 12.5/9.2）。

Submission 审计只保存**脱敏快照 + 白名单 header**，原始响应（含渠道返回的业务字段
与可能内嵌的敏感值）受 Admin 限制，不进入常规审计结构。本模块用**白名单**方式
（而非黑名单）保证不泄漏：

- header 只允许 ``HTTP_HEADER_ALLOWLIST`` 内的键（``content-type``/``accept``/
  ``x-request-id``）；``authorization``/``cookie``/任意自定义敏感 header 一律丢弃。
- body 按字节上限截断（``BODY_SNAPSHOT_LIMIT``），并验证为 UTF-8 文本后保存为
  ``bytes`` 快照；快照属于 Application ↔ Infrastructure 内部合同值，**不经
  Web/CLI 入口公开**（``as_public`` 拒绝 bytes）；``to_public()``/``__repr__``
  只暴露 header 白名单键、长度与哈希，不暴露 body 内容。
- 时间只接受 tz-aware datetime。

``SubmissionAttempt``（见 ``attempts.py``）用 ``SanitizedExchange`` 保存每次执行的
请求/响应；``RECONCILE`` 只读对账同样带请求快照与（可能为空的）响应快照。

本模块只用 Python 标准库与既有 ``application.contracts``。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any

from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError

from ._common import _invalid, clean_optional_identity_token

# 允许进入审计快照的 header 白名单（小写）；其余 header（含 authorization/
# cookie/自定义凭证 header）一律**不允许**进入快照。
HTTP_HEADER_ALLOWLIST: frozenset[str] = frozenset(
    {"content-type", "accept", "x-request-id"}
)

# 请求/响应 body 快照的字节上限（截断保存，防止审计膨胀）。
BODY_SNAPSHOT_LIMIT = 65536

_MAX_HEADERS = 64


def _clean_header_name(value: object) -> str:
    if not isinstance(value, str):
        raise _invalid("headers", "invalid_key", "header names must be strings")
    lowered = value.strip().lower()
    if not lowered or any(
        (ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace()) for ch in lowered
    ):
        raise _invalid("headers", "invalid_header", "invalid header name")
    return lowered


def sanitize_headers(headers: Mapping[str, object]) -> Mapping[str, str]:
    """按白名单过滤 header（小写键、字符串值）；返回不可变只读映射。

    - 键先小写归一；不在 ``HTTP_HEADER_ALLOWLIST`` 的键**直接丢弃**（白名单）。
    - 值必须为普通字符串（拒绝 bytes/嵌套），控制字符剔除；非法值抛
      ``InvalidArgumentError``。
    - header 总数超上限拒绝（防审计膨胀）。
    """
    if not isinstance(headers, Mapping):
        raise _invalid("headers", "not_a_mapping", "headers must be a mapping")
    if len(headers) > _MAX_HEADERS:
        raise _invalid("headers", "too_many", "too many headers")
    result: dict[str, str] = {}
    for raw_key, raw_value in headers.items():
        key = _clean_header_name(raw_key)
        if key not in HTTP_HEADER_ALLOWLIST:
            continue  # 白名单：非允许 header 一律不进入快照
        if not isinstance(raw_value, str):
            raise _invalid(
                "headers",
                "unsupported_value",
                "allowlisted header values must be strings",
            )
        cleaned_value = "".join(
            ch for ch in raw_value if not ((ord(ch) < 0x20 or ord(ch) == 0x7F))
        )
        result[key] = cleaned_value
    return MappingProxyType(result)


def sanitize_body(body: object) -> bytes | None:
    """把响应/请求 body 截断为 UTF-8 bytes 快照（超限截断；None 表示无 body）。

    校验 body 为 str/bytes 且可解码为 UTF-8（失败抛 ``InvalidArgumentError``，
    不回显内容）；截断按字节执行（可能切断多字节字符边界，属审计快照可接受）。
    """
    if body is None:
        return None
    if isinstance(body, str):
        raw = body.encode("utf-8")
    elif isinstance(body, bytes):
        try:
            raw = bytes(body)
        except Exception as exc:  # pragma: no cover - 防御非纯 bytes 子类
            raise _invalid("body", "invalid_bytes", "body must be bytes") from exc
    else:
        raise _invalid("body", "unsupported_value", "body must be str or bytes")
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _invalid("body", "not_utf8", "body must be utf-8 text") from exc
    return raw[:BODY_SNAPSHOT_LIMIT]


def _body_sha256(body: bytes | None) -> str | None:
    if body is None:
        return None
    return hashlib.sha256(body).hexdigest()


@dataclass(frozen=True, slots=True, repr=False)
class SanitizedExchange:
    """一次渠道请求/响应的**脱敏审计快照**（不可变）。

    - ``request_headers``/``response_headers``：白名单 header（不可变只读映射）。
    - ``request_body``/``response_body``：截断 UTF-8 bytes 快照（可 None）。
    - ``occurred_at``：交互发生时间（tz-aware）；``request_id`` 可选 token。
    - 只有白名单 header 与截断 body；``authorization``/cookie 等一律缺席。
    - ``to_public()``/``__repr__`` 不暴露 body 内容（只暴露长度/哈希）。
    """

    request_headers: Mapping[str, str]
    request_body: bytes | None = None
    response_headers: Mapping[str, str] | None = None
    response_body: bytes | None = None
    occurred_at: datetime | None = None
    request_id: str | None = None

    def __post_init__(self) -> None:
        request_headers = sanitize_headers(self.request_headers)
        response_headers = sanitize_headers(self.response_headers or {})
        request_body = sanitize_body(self.request_body)
        response_body = sanitize_body(self.response_body)
        occurred_at = (
            ensure_aware_datetime(self.occurred_at, field="occurred_at")
            if self.occurred_at is not None
            else utc_now()
        )
        request_id = clean_optional_identity_token(self.request_id, field="request_id")
        object.__setattr__(self, "request_headers", request_headers)
        object.__setattr__(self, "request_body", request_body)
        object.__setattr__(self, "response_headers", response_headers)
        object.__setattr__(self, "response_body", response_body)
        object.__setattr__(self, "occurred_at", occurred_at)
        object.__setattr__(self, "request_id", request_id)

    @property
    def request_body_sha256(self) -> str | None:
        return _body_sha256(self.request_body)

    @property
    def response_body_sha256(self) -> str | None:
        return _body_sha256(self.response_body)

    def to_public(self) -> dict[str, Any]:
        """公开结构只含白名单 header 键、body 长度与哈希（不含 body 内容）。"""
        return {
            "request_headers": dict(self.request_headers),
            "request_body_length": len(self.request_body) if self.request_body is not None else None,
            "request_body_sha256": self.request_body_sha256,
            "response_headers": dict(self.response_headers),
            "response_body_length": len(self.response_body) if self.response_body is not None else None,
            "response_body_sha256": self.response_body_sha256,
            "occurred_at": to_iso8601(self.occurred_at),
            "request_id": self.request_id,
        }

    def __repr__(self) -> str:
        return (
            "SanitizedExchange("
            f"request_headers={sorted(self.request_headers)}, "
            f"request_body={len(self.request_body) if self.request_body is not None else None}, "
            f"response_headers={sorted(self.response_headers)}, "
            f"response_body={len(self.response_body) if self.response_body is not None else None})"
        )
