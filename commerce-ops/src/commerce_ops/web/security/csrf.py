"""短期 HMAC CSRF（S3-04A）。

CSRF token 由服务端签名、绑定 ``actor + host + 到期时间``，使用常量时间比较：

- token 形如 ``<unix_epoch>.<base64url_hmac_sha256>``。
- 签名数据 = ``actor + "\\n" + host + "\\n" + epoch``；host 一律小写规范化。
- 校验失败抛出 ``CsrfError``，携带稳定 reason token；拒绝不泄漏 secret。
- secret 只在构造时注入；对象 ``repr`` 不含 secret。未配置 secret（``None``）
  时服务进入 fail-closed 状态：``issue`` 返回 None，``verify`` 一律拒绝
  （``csrf_unavailable``），保证不因漏配 secret 而静默放行写请求。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
from collections.abc import Callable

from commerce_ops.application.contracts.errors import ConfigurationError

DEFAULT_CSRF_MAX_AGE_SECONDS = 1800  # 短期：默认 30 分钟

# CSRF 拒绝 reason token（稳定机器值）。
CSRF_REASON_MISSING = "csrf_missing"
CSRF_REASON_MALFORMED = "csrf_malformed"
CSRF_REASON_EXPIRED = "csrf_expired"
CSRF_REASON_INVALID = "csrf_invalid"
CSRF_REASON_UNAVAILABLE = "csrf_unavailable"

_MIN_SECRET_LENGTH = 16


class CsrfError(Exception):
    """CSRF 校验失败（内部信号；reason 为稳定 token，message 为安全文本）。"""

    __slots__ = ("reason",)

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class CsrfProtection:
    """短期 HMAC CSRF 签发/校验服务（单 secret，常量时间比较）。"""

    __slots__ = ("_secret", "_max_age", "_clock", "_disabled")

    def __init__(
        self,
        secret: str | bytes | None,
        *,
        max_age_seconds: int = DEFAULT_CSRF_MAX_AGE_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._disabled = secret is None
        self._max_age = int(max_age_seconds)
        if self._max_age <= 0:
            raise ConfigurationError(
                "csrf_max_age_seconds must be positive",
                details={"field": "csrf_max_age_seconds", "reason": "invalid"},
            )
        if self._disabled:
            self._secret = None
        else:
            raw = secret
            if isinstance(raw, str):
                raw = raw.encode("utf-8")
            if not isinstance(raw, bytes) or len(raw) < _MIN_SECRET_LENGTH:
                raise ConfigurationError(
                    "csrf secret must be bytes of at least 16 bytes",
                    details={"field": "csrf_secret", "reason": "invalid"},
                )
            self._secret = bytes(raw)
        self._clock = clock if clock is not None else time.time

    @property
    def disabled(self) -> bool:
        """未配置 secret → 服务失效，写请求 fail-closed。"""
        return self._disabled

    def _now(self) -> float:
        now = float(self._clock())
        if now <= 0:
            raise ConfigurationError(
                "clock must return a positive epoch",
                details={"field": "clock", "reason": "invalid"},
            )
        return now

    @staticmethod
    def _normalize_host(host: object) -> str:
        if not isinstance(host, str) or not host.strip():
            raise CsrfError(CSRF_REASON_INVALID, "CSRF host is missing")
        return host.strip().lower()

    def issue(self, *, actor: str, host: str) -> str | None:
        """为指定 actor+host 签发 token；服务失效时返回 None（fail-closed）。"""
        if self._disabled:
            return None
        now = int(self._now())
        expiry = now + self._max_age
        digest = self._digest(actor=actor, host=self._normalize_host(host), expiry=expiry)
        sig = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        return f"{expiry}.{sig}"

    def verify(self, token: str | None, *, actor: str, host: str) -> None:
        """校验 token；失败抛 CsrfError（reason 稳定）。"""
        if self._disabled:
            raise CsrfError(CSRF_REASON_UNAVAILABLE, "CSRF protection is unavailable")
        if not isinstance(token, str) or not token:
            raise CsrfError(CSRF_REASON_MISSING, "CSRF token is missing")
        normalized_host = self._normalize_host(host)
        parts = token.split(".")
        if len(parts) != 2 or not parts[0].isdigit() or not parts[0]:
            raise CsrfError(CSRF_REASON_MALFORMED, "CSRF token is malformed")
        expiry = int(parts[0])
        if str(expiry) != parts[0]:
            raise CsrfError(CSRF_REASON_MALFORMED, "CSRF token is malformed")
        try:
            provided = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        except Exception as exc:  # noqa: BLE001 - 解码失败统一视为畸形
            raise CsrfError(CSRF_REASON_MALFORMED, "CSRF token is malformed") from exc
        now = int(self._now())
        if expiry <= now:
            raise CsrfError(CSRF_REASON_EXPIRED, "CSRF token has expired")
        if expiry > now + self._max_age:
            raise CsrfError(CSRF_REASON_INVALID, "CSRF token is invalid")
        expected = self._digest(actor=actor, host=normalized_host, expiry=expiry)
        if not hmac.compare_digest(expected, provided):
            raise CsrfError(CSRF_REASON_INVALID, "CSRF token is invalid")

    def _digest(self, *, actor: str, host: str, expiry: int) -> bytes:
        assert self._secret is not None
        payload = f"{actor}\n{host}\n{expiry}".encode("utf-8")
        return hmac.new(self._secret, payload, hashlib.sha256).digest()

    def __repr__(self) -> str:
        state = "disabled" if self._disabled else "enabled"
        return f"CsrfProtection(state={state}, max_age_seconds={self._max_age})"
