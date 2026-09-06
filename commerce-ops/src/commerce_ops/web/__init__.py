"""``commerce_ops.web`` 包（S3-04A Web 基础）。

提供：应用工厂 ``create_app``（显式依赖/配置注入，导入与构造零环境依赖、零目录
副作用、不启动网络）、``require_capability`` 能力依赖，以及可信回环代理身份、
短期 HMAC CSRF、Origin/Host/Idempotency-Key 门禁与稳定错误 JSON。

边界：本阶段只提供 Web 基础与中文页面壳，**不实现 Intake 业务路由**；Web 入口
一律经由安全中间件与 ExecutionContext 依赖后调用 Application Service，不直接
操作 Repository、文件或运行态。安全 secret 只注入，不进入响应/``repr``。
"""

from __future__ import annotations

from .app import SecurityMiddleware, create_app
from .deps import require_capability, web_execution_context
from .errors import error_response, http_status_for, register_error_handlers
from .pages import STATIC_DIR, TEMPLATES_DIR, home, healthz, router
from .security import (
    DEFAULT_CSRF_MAX_AGE_SECONDS,
    CSRF_REASON_EXPIRED,
    CSRF_REASON_INVALID,
    CSRF_REASON_MALFORMED,
    CSRF_REASON_MISSING,
    CSRF_REASON_UNAVAILABLE,
    CsrfProtection,
    FixedUserAccessResolver,
    UserAccessResolver,
)
from .security.gate import (
    DEFAULT_TRUSTED_PROXY_HOSTS,
    ORIGIN_HEADER,
    X_AUTHENTICATED_USER,
    X_CSRF_TOKEN,
    X_IDEMPOTENCY_KEY,
)

__all__ = [
    # 工厂/中间件
    "create_app",
    "SecurityMiddleware",
    # 依赖
    "require_capability",
    "web_execution_context",
    # 错误
    "error_response",
    "http_status_for",
    "register_error_handlers",
    # 身份/角色/CSRF
    "DEFAULT_TRUSTED_PROXY_HOSTS",
    "DEFAULT_CSRF_MAX_AGE_SECONDS",
    "UserAccessResolver",
    "FixedUserAccessResolver",
    "CsrfProtection",
    "CSRF_REASON_MISSING",
    "CSRF_REASON_MALFORMED",
    "CSRF_REASON_EXPIRED",
    "CSRF_REASON_INVALID",
    "CSRF_REASON_UNAVAILABLE",
    # 头名常量
    "X_AUTHENTICATED_USER",
    "X_CSRF_TOKEN",
    "X_IDEMPOTENCY_KEY",
    "ORIGIN_HEADER",
    # 页面/资源路径
    "STATIC_DIR",
    "TEMPLATES_DIR",
    "router",
    "home",
    "healthz",
]
