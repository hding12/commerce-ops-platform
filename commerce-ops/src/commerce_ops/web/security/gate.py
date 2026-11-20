"""Web 请求安全门禁（S3-04A）。

把「可信回环代理身份 + 角色解析 + Host/Origin + 短期 HMAC CSRF + Idempotency-Key」
统一为对 ASGI ``scope`` 的确定性检查，返回可通过的 ``GateState`` 或稳定的
``ErrorResult``；中间件据此放行或返回统一 JSON 错误。

执行顺序（fail-closed，先到先拒）：

1. Host：缺失/重复/不在 ``allowed_hosts`` → 400 ``invalid_argument``。
2. 来源 peer：不在 ``trusted_proxy_hosts`` → 401 ``unauthorized``（不可信来源，
   伪造 ``X-Authenticated-User`` 一律拒绝）。
3. 身份 Header：缺失/重复/非法 actor token → 401。
4. 角色解析：缺失/禁用/未知用户（resolver 返回 None 或非 Role）→ 401。
5. 非安全方法（写请求）额外校验：
   - Origin（如携带）：非法/跨站/端口不符 → 403 ``forbidden``；
   - CSRF token：缺失/畸形/过期/篡改/服务失效 → 403 ``forbidden``；
   - ``Idempotency-Key``：缺失/非法 → 400 ``invalid_argument``。

安全写集为方法门禁（非 ``GET/HEAD/OPTIONS``）；安全 secret 不进入响应。
健康检查（``/healthz`` GET/HEAD）豁免全部检查，供探针使用。
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from commerce_ops.application.contracts import ErrorCode, Role
from commerce_ops.application.contracts.errors import ConfigurationError

from .csrf import CsrfError, CsrfProtection
from .roles import UserAccessResolver

# Header 名（小写，供常量时间/大小写无关比较）。
X_AUTHENTICATED_USER = "x-authenticated-user"
X_CSRF_TOKEN = "x-csrf-token"
X_IDEMPOTENCY_KEY = "idempotency-key"
ORIGIN_HEADER = "origin"
HOST_HEADER = "host"

# 生产默认只含回环来源（FastAPI 仅监听 127.0.0.1；测试显式补充 TestClient peer）。
DEFAULT_TRUSTED_PROXY_HOSTS = frozenset({"127.0.0.1", "::1"})

_ACTOR_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}$")
_IDEMPOTENCY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

# 稳定 reason token。
REASON_UNTRUSTED_SOURCE = "untrusted_source"
REASON_MISSING_HEADER = "missing_header"
REASON_INVALID_HEADER = "invalid_header"
REASON_UNKNOWN_USER = "unknown_user"
REASON_MISSING_HOST = "missing_host"
REASON_INVALID_HOST = "invalid_host"
REASON_INVALID_ORIGIN = "invalid_origin"
REASON_ORIGIN_MISMATCH = "origin_mismatch"
REASON_MISSING_IDEMPOTENCY = "missing_idempotency_key"
REASON_INVALID_IDEMPOTENCY = "invalid_idempotency_key"

# reason → 公开安全 message。
_REASON_MESSAGE: dict[str, str] = {
    REASON_UNTRUSTED_SOURCE: "request source is not a trusted reverse proxy",
    REASON_MISSING_HEADER: "authenticated-user header is missing",
    REASON_INVALID_HEADER: "authenticated-user header is invalid",
    REASON_UNKNOWN_USER: "user is not authorized for this service",
    REASON_MISSING_HOST: "host header is missing",
    REASON_INVALID_HOST: "request host is not allowed",
    REASON_INVALID_ORIGIN: "request origin is invalid",
    REASON_ORIGIN_MISMATCH: "request origin is not allowed",
    "csrf_missing": "CSRF token is missing",
    "csrf_malformed": "CSRF token is malformed",
    "csrf_expired": "CSRF token has expired",
    "csrf_invalid": "CSRF token is invalid",
    "csrf_unavailable": "CSRF protection is not configured",
    REASON_MISSING_IDEMPOTENCY: "idempotency-key header is required on write requests",
    REASON_INVALID_IDEMPOTENCY: "idempotency-key header is invalid",
}

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(frozen=True, slots=True)
class ErrorResult:
    """门禁拒绝结果：HTTP 状态 + 稳定机器错误码 + 安全文本 + JSON 安全 details。"""

    status: int
    code: ErrorCode
    reason: str
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def message(self) -> str:
        return _REASON_MESSAGE.get(self.reason, "request rejected")

    def to_envelope(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code.value,
                "message": self.message,
                "details": {**self.details, "reason": self.reason},
            }
        }


@dataclass(frozen=True, slots=True)
class GateState:
    """通过门禁后写入 scope 状态的已解析请求上下文。"""

    actor: str
    role: Role
    host: str
    request_id: str
    idempotency_key: str | None


class SecurityGate:
    """ASGI scope 级安全门禁（无 I/O、无运行态依赖；可独立单测）。"""

    __slots__ = ("_trusted_proxy_hosts", "_allowed_hosts", "_csrf", "_resolver")

    def __init__(
        self,
        *,
        trusted_proxy_hosts: Iterable[str] = DEFAULT_TRUSTED_PROXY_HOSTS,
        allowed_hosts: Iterable[str] = (),
        csrf: CsrfProtection | None = None,
        resolver: UserAccessResolver | None = None,
    ) -> None:
        self._trusted_proxy_hosts = frozenset(_normalize_host_set(trusted_proxy_hosts, "trusted_proxy_hosts"))
        self._allowed_hosts = frozenset(_normalize_host_set(allowed_hosts, "allowed_hosts"))
        self._csrf = csrf if csrf is not None else CsrfProtection(None)
        self._resolver = resolver

    @property
    def allowed_hosts(self) -> frozenset[str]:
        return self._allowed_hosts

    @property
    def trusted_proxy_hosts(self) -> frozenset[str]:
        return self._trusted_proxy_hosts

    def should_apply(self, scope: dict[str, Any]) -> bool:
        """是否需要对本次请求执行门禁；健康检查（GET/HEAD）豁免。"""
        if scope.get("type") != "http":
            return False
        path = scope.get("path", "/")
        method = scope.get("method", "GET")
        if method in ("GET", "HEAD") and (path == "/healthz" or path.rstrip("/") == "/healthz"):
            return False
        return True

    def inspect_public_media(self, scope: dict[str, Any]) -> ErrorResult | None:
        """Validate the intentionally identity-free derived-media GET/HEAD surface."""
        path = scope.get("path", "")
        from commerce_ops.application.channel.public_media_reference import PUBLIC_PUBLISH_PATH
        if not isinstance(path, str) or re.fullmatch(
            r"/public/channel-media/dmr-[0-9a-f]{24}/[0-9a-f]{64}\.png|" + PUBLIC_PUBLISH_PATH, path
        ) is None:
            return _error(404, ErrorCode.NOT_FOUND, "not_found")
        if scope.get("method") not in {"GET", "HEAD"}:
            return _error(404, ErrorCode.NOT_FOUND, "not_found")
        if scope.get("query_string", b"") not in (b"", None):
            return _error(404, ErrorCode.NOT_FOUND, "not_found")
        headers = scope.get("headers") or []
        host = _single_header(headers, HOST_HEADER)
        if not host or host not in self._allowed_hosts:
            return _error(404, ErrorCode.NOT_FOUND, "not_found")
        client = scope.get("client")
        if (client is None or not isinstance(client, (tuple, list)) or not client
                or str(client[0]).lower() not in self._trusted_proxy_hosts):
            return _error(404, ErrorCode.NOT_FOUND, "not_found")
        return None

    def inspect(self, scope: dict[str, Any]) -> tuple[GateState | None, ErrorResult | None]:
        """检查请求 scope；返回 (state, None) 或 (None, err)。"""
        headers = scope.get("headers") or []
        method = scope.get("method", "GET")
        safe = method in _SAFE_METHODS

        # 1) Host
        host = _single_header(headers, HOST_HEADER)
        if host is None:
            return None, _error(400, ErrorCode.INVALID_ARGUMENT, REASON_MISSING_HOST)
        if not host:
            return None, _error(400, ErrorCode.INVALID_ARGUMENT, REASON_INVALID_HOST)
        if host not in self._allowed_hosts:
            return None, _error(400, ErrorCode.INVALID_ARGUMENT, REASON_INVALID_HOST)

        # 2) 来源 peer（可信回环代理）
        client = scope.get("client")
        if client is None or not isinstance(client, (tuple, list)) or len(client) < 1:
            return None, _error(401, ErrorCode.UNAUTHORIZED, REASON_UNTRUSTED_SOURCE)
        if str(client[0]).lower() not in self._trusted_proxy_hosts:
            return None, _error(401, ErrorCode.UNAUTHORIZED, REASON_UNTRUSTED_SOURCE)

        # 3) 身份 Header
        actor_raw = _single_header(headers, X_AUTHENTICATED_USER)
        if actor_raw is None:
            return None, _error(401, ErrorCode.UNAUTHORIZED, REASON_MISSING_HEADER)
        actor = actor_raw.strip()
        if _ACTOR_TOKEN_RE.fullmatch(actor) is None:
            return None, _error(401, ErrorCode.UNAUTHORIZED, REASON_INVALID_HEADER)

        # 4) 角色解析（缺失/禁用/未知 → fail-closed）
        if self._resolver is None:
            return None, _error(401, ErrorCode.UNAUTHORIZED, REASON_UNKNOWN_USER)
        role = self._resolver.resolve(actor)
        if not isinstance(role, Role):
            return None, _error(401, ErrorCode.UNAUTHORIZED, REASON_UNKNOWN_USER)

        idempotency_key: str | None = None

        # 5) 写请求额外门禁
        if not safe:
            origin_result = _check_origin(headers, host, self._allowed_hosts)
            if origin_result is not None:
                return None, origin_result
            csrf_result = self._check_csrf(headers, actor=actor, host=host)
            if csrf_result is not None:
                return None, csrf_result
            idem = _single_header(headers, X_IDEMPOTENCY_KEY)
            if idem is None:
                return None, _error(400, ErrorCode.INVALID_ARGUMENT, REASON_MISSING_IDEMPOTENCY)
            idempotency_key = idem.strip()
            if _IDEMPOTENCY_RE.fullmatch(idempotency_key) is None:
                return None, _error(400, ErrorCode.INVALID_ARGUMENT, REASON_INVALID_IDEMPOTENCY)

        state = GateState(
            actor=actor,
            role=role,
            host=host,
            request_id=uuid.uuid4().hex,
            idempotency_key=idempotency_key,
        )
        return state, None

    def _check_csrf(
        self, headers: list[tuple[bytes, bytes]], *, actor: str, host: str
    ) -> ErrorResult | None:
        token = _single_header(headers, X_CSRF_TOKEN)
        if token is None:
            return _error(403, ErrorCode.FORBIDDEN, "csrf_missing")
        try:
            self._csrf.verify(token, actor=actor, host=host)
        except CsrfError as exc:
            return _error(403, ErrorCode.FORBIDDEN, exc.reason)
        except Exception:  # 防御：校验过程异常一律拒绝，不回显任何细节
            return _error(403, ErrorCode.FORBIDDEN, "csrf_invalid")
        return None


def _check_origin(
    headers: list[tuple[bytes, bytes]], host: str, allowed_hosts: frozenset[str]
) -> ErrorResult | None:
    origin_raw = _single_header(headers, ORIGIN_HEADER)
    if origin_raw is None:
        return None  # 非浏览器客户端可不带 Origin；由 CSRF/幂等键兜底
    try:
        parsed = urlsplit(origin_raw.strip())
    except ValueError:
        return _error(403, ErrorCode.FORBIDDEN, REASON_INVALID_ORIGIN)
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not hostname:
        return _error(403, ErrorCode.FORBIDDEN, REASON_INVALID_ORIGIN)
    if hostname not in allowed_hosts:
        return _error(403, ErrorCode.FORBIDDEN, REASON_ORIGIN_MISMATCH)
    origin_port = _explicit_port(parsed)
    host_port = _host_port(host)
    if origin_port != host_port:
        return _error(403, ErrorCode.FORBIDDEN, REASON_ORIGIN_MISMATCH)
    return None


def _explicit_port(parsed: Any) -> str:
    try:
        port = parsed.port
    except ValueError:
        return ""
    return "" if port is None else str(port)


def _host_port(host: str) -> str:
    if host.startswith("["):  # IPv6 literal Host
        end = host.find("]")
        rest = host[end + 1 :] if end != -1 else ""
    else:
        rest = host
    if ":" in rest:
        candidate = rest.rsplit(":", 1)[1]
        if candidate.isdigit():
            return candidate
    return ""


def _single_header(headers: list[tuple[bytes, bytes]], name: str) -> str | None:
    """读取单一头：缺失返回 None，重复返回空串（调用方按失败处理）。"""
    values: list[str] = []
    target = name.encode("latin-1")
    for key, value in headers:
        if key.lower() == target:
            values.append(value.decode("latin-1"))
    if not values:
        return None
    if len(values) != 1:
        return ""
    return values[0].strip()


def _normalize_host_set(values: Iterable[str], label: str) -> set[str]:
    result: set[str] = set()
    for raw in values:
        if not isinstance(raw, str) or not raw.strip():
            raise ConfigurationError(
                f"{label} entries must be non-empty strings",
                details={"field": label, "reason": "invalid"},
            )
        item = raw.strip().lower()
        if item in ("",) or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in item):
            raise ConfigurationError(
                f"{label} entries must not contain control characters",
                details={"field": label, "reason": "invalid"},
            )
        result.add(item)
    return result


def _error(status: int, code: ErrorCode, reason: str) -> ErrorResult:
    return ErrorResult(status=status, code=code, reason=reason)
