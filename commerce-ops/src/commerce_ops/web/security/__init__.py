"""``commerce_ops.web.security`` 子包（S3-04A Web 基础安全）。

覆盖：可信回环代理身份解析、角色解析 Port、短期 HMAC CSRF、以及 Host/Origin/
Idempotency-Key 门禁。全部只读请求头，不触碰运行态；secret 只注入内部对象，
绝不进入响应或 ``repr``。
"""

from __future__ import annotations

from .csrf import (
    DEFAULT_CSRF_MAX_AGE_SECONDS,
    CSRF_REASON_EXPIRED,
    CSRF_REASON_INVALID,
    CSRF_REASON_MALFORMED,
    CSRF_REASON_MISSING,
    CSRF_REASON_UNAVAILABLE,
    CsrfProtection,
)
from .roles import FixedUserAccessResolver, UserAccessResolver

__all__ = [
    "DEFAULT_CSRF_MAX_AGE_SECONDS",
    "CSRF_REASON_EXPIRED",
    "CSRF_REASON_INVALID",
    "CSRF_REASON_MALFORMED",
    "CSRF_REASON_MISSING",
    "CSRF_REASON_UNAVAILABLE",
    "CsrfProtection",
    "FixedUserAccessResolver",
    "UserAccessResolver",
]
