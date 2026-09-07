"""``commerce_ops.web`` 包（S3-04A Web 基础；S3-04D3 显式 Intake 组合面；
S4-02G1 显式 Media 整组组合面）。

提供：应用工厂 ``create_app``（显式依赖/配置注入，导入与构造零环境依赖、零目录
副作用、不启动网络；可选注入 ``IntakeApiServices`` + ``IntakeAiScheduler`` 以
同时注册 Intake 页面与 API、可选注入 ``MediaApiServices`` 以整组注册四组媒体
Router，两者均缺省关闭）、``require_capability`` 能力依赖，以及可信回环代理
身份、短期 HMAC CSRF、Origin/Host/Idempotency-Key 门禁与稳定错误 JSON。

边界：Intake 与 Media 业务路由**只**经 ``create_app`` 的显式注入注册（无注入则
不注册），Web 入口一律经由安全中间件与 ExecutionContext 依赖后调用 Application
Service，不直接操作 Repository、文件或运行态。本包根公开最小组合面
（``IntakeApiServices`` 注入包 + ``IntakeAiScheduler`` 调度 Port +
``MediaApiServices`` 注入包）；服务装配细节留在调用方（组合根 / 测试 fixture），
安全 secret 只注入，不进入响应/``repr``。不导出任何 Repository / SQLite /
Files / 具体 Application 实现。
"""

from __future__ import annotations

from .app import SecurityMiddleware, create_app
from .api import IntakeAiScheduler, IntakeApiServices, MediaApiServices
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
    # Intake 显式组合注入面（S3-04D3；页面/API 是否注册由 create_app 决定）
    "IntakeApiServices",
    "IntakeAiScheduler",
    # Media 显式组合注入面（S4-02G1；四组 Router 是否注册由 create_app 决定）
    "MediaApiServices",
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
