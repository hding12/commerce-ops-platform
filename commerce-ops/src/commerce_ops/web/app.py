"""Web 应用工厂与安全中间件（S3-04A；S3-04D3 显式 Intake 组合装配）。

``create_app`` 接受显式依赖/配置注入：角色解析器、CSRF secret、可信回环代理
Host 集、允许 Host 集、CSRF 有效期与时钟。导入/构造**不读取生产数据、不写目录、
不启动网络**；生产默认只信任回环 peer，允许 Host 为空（fail-closed，须显式注入
真实 Host）。

安全以纯 ASGI 中间件（``SecurityMiddleware`` + ``SecurityGate``）施加于整棵路由
（含 Intake 路由与静态资源），单一放行点、无路径遗漏风险；健康检查豁免。

S3-04D3 显式组合装配（本模块是唯一装配点，不复制 Application 逻辑）：

- ``intake_services``（``IntakeApiServices``）缺省为 None → Intake **整组关闭**：
  页面 router 与 ``create_intake_router`` 都不注册，既有 Web 行为不变。
- ``intake_services`` 注入时**同时**注册 Intake 页面 router 与 API router
  （避免只挂页面或只挂 API 的半启用状态）；组合校验（纯函数
  ``_validate_intake_composition``）在 **FastAPI 构造与任何 include_router /
  mount 之前**完成，非法组合抛 ``ConfigurationError`` fail-closed。
- ``intake_ai_scheduler`` 只能随 ``intake_services`` 使用；缺省用
  ``create_intake_router`` 的进程内线程调度器，其线程**只在实际 AI start 成功
  后**（``schedule``）创建，构造与 create_app 均无线程/网络副作用。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.staticfiles import StaticFiles

from commerce_ops.application.contracts.errors import ConfigurationError

from . import pages
from .api import IntakeAiScheduler, IntakeApiServices, create_intake_router
from .errors import register_error_handlers
from .pages import STATIC_DIR
from .pages.intake import router as intake_pages_router
from .security import CsrfProtection, UserAccessResolver
from .security.csrf import DEFAULT_CSRF_MAX_AGE_SECONDS
from .security.gate import (
    DEFAULT_TRUSTED_PROXY_HOSTS,
    ErrorResult,
    GateState,
    SecurityGate,
)

_APP_NAME = "Commerce Ops Platform"
_APP_VERSION = "0.1.0"


def _as_host_set(values: Iterable[str], label: str) -> frozenset[str]:
    result = frozenset(v.strip().lower() for v in values if isinstance(v, str) and v.strip())
    return result


def _validate_collection(values: Any, label: str) -> None:
    if values is None:
        raise ConfigurationError(
            f"{label} must not be None",
            details={"field": label, "reason": "invalid"},
        )
    for raw in values:
        if not isinstance(raw, str) or not raw.strip():
            raise ConfigurationError(
                f"{label} entries must be non-empty strings",
                details={"field": label, "reason": "invalid"},
            )


def _validate_intake_composition(
    intake_services: IntakeApiServices | None,
    intake_ai_scheduler: IntakeAiScheduler | None,
) -> None:
    """S3-04D3：Intake 组合校验（纯函数，零副作用）。

    必须在 FastAPI 构造与任何 ``include_router`` / ``mount`` **之前**调用：任何
    非法组合在此抛稳定 ``ConfigurationError``，保证非法 build 不会进入 app 构造
    与路由注册路径（fail-closed，不产生半启用 app，也不触发构造副作用）。
    """
    if intake_services is None and intake_ai_scheduler is not None:
        raise ConfigurationError(
            "intake_ai_scheduler requires intake_services; refusing a scheduler-only build",
            details={"field": "intake_ai_scheduler", "reason": "intake_services_required"},
        )
    if intake_services is not None:
        if not isinstance(intake_services, IntakeApiServices):
            raise ConfigurationError(
                "intake_services must be an IntakeApiServices bundle",
                details={"field": "intake_services", "reason": "dependency_invalid"},
            )
        if intake_ai_scheduler is not None and not callable(
            getattr(intake_ai_scheduler, "schedule", None)
        ):
            raise ConfigurationError(
                "intake_ai_scheduler must expose a schedule(*, job, context) method",
                details={"field": "intake_ai_scheduler", "reason": "dependency_invalid"},
            )


class SecurityMiddleware:
    """把 SecurityGate 的检查结果用于放行/拒绝，并把 GateState 写入 scope state。"""

    __slots__ = ("app", "_gate")

    def __init__(self, app: Any, gate: SecurityGate) -> None:
        self.app = app
        self._gate = gate

    async def __call__(self, scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        if not self._gate.should_apply(scope):
            await self.app(scope, receive, send)
            return
        state: GateState | None
        err: ErrorResult | None
        state, err = self._gate.inspect(scope)
        if err is not None:
            response = JSONResponse(status_code=err.status, content=err.to_envelope())
            await response(scope, receive, send)
            return
        assert state is not None
        # 展开到 scope state：FastAPI ``request.state`` 据此提供 actor/role/host 等。
        flattened = {
            "gate": state,
            "actor": state.actor,
            "role": state.role,
            "host": state.host,
            "request_id": state.request_id,
            "idempotency_key": state.idempotency_key,
        }
        scope.setdefault("state", {}).update(flattened)
        await self.app(scope, receive, send)


def create_app(
    *,
    resolve_user_role: UserAccessResolver | None = None,
    csrf_secret: str | bytes | None = None,
    trusted_proxy_hosts: Iterable[str] = DEFAULT_TRUSTED_PROXY_HOSTS,
    allowed_hosts: Iterable[str] = (),
    csrf_max_age_seconds: int = DEFAULT_CSRF_MAX_AGE_SECONDS,
    clock: Callable[[], float] | None = None,
    intake_services: IntakeApiServices | None = None,
    intake_ai_scheduler: IntakeAiScheduler | None = None,
) -> FastAPI:
    """构造 Web FastAPI 应用。

    所有参数显式注入；不读取环境变量、不触碰数据根/运行态。可信 peer 默认只含
    回环（``127.0.0.1``/``::1``）；允许 Host 默认空集（fail-closed）。测试须显式
    信任 TestClient peer 与 Host。

    ``intake_services`` / ``intake_ai_scheduler``（S3-04D3 可选注入）：

    - 两者都缺省 → Intake 页面与 API 整组不注册（既有 Web 行为不变）。
    - 只注入 ``intake_services`` → Intake 页面与 API 同时注册，AI 后台用默认
      进程内线程调度器（线程只在 AI start 成功后创建）。
    - 只注入 ``intake_ai_scheduler``（services 缺省）→ ``ConfigurationError``
      fail-closed；``intake_ai_scheduler`` 无 ``schedule`` 方法或
      ``intake_services`` 非 ``IntakeApiServices`` 同理拒绝。

    全部 Intake 组合校验由 ``_validate_intake_composition`` 在 **FastAPI 构造与
    任何 include_router/mount 之前**完成（非法 build 不进入路由注册路径）。
    """
    _validate_intake_composition(intake_services, intake_ai_scheduler)
    _validate_collection(trusted_proxy_hosts, "trusted_proxy_hosts")
    _validate_collection(allowed_hosts, "allowed_hosts")

    csrf = CsrfProtection(
        secret=csrf_secret,
        max_age_seconds=csrf_max_age_seconds,
        clock=clock,
    )
    gate = SecurityGate(
        trusted_proxy_hosts=_as_host_set(trusted_proxy_hosts, "trusted_proxy_hosts"),
        allowed_hosts=_as_host_set(allowed_hosts, "allowed_hosts"),
        csrf=csrf,
        resolver=resolve_user_role,
    )

    app = FastAPI(
        title=_APP_NAME,
        version=_APP_VERSION,
        docs_url=None,
        redoc_url=None,
    )
    app.state.gate = gate
    app.state.csrf = csrf
    app.state.resolve_user_role = resolve_user_role
    app.state.trusted_proxy_hosts = gate.trusted_proxy_hosts
    app.state.allowed_hosts = gate.allowed_hosts

    register_error_handlers(app)
    app.add_middleware(SecurityMiddleware, gate=gate)
    app.include_router(pages.router)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR), check_dir=False), name="static")

    # -- S3-04D3：Intake 显式组合装配（校验已在 FastAPI 构造前完成） --------
    # 进入本段即代表组合合法：Intake 页面与 API 同时挂载（不半启用）。
    if intake_services is not None:
        app.include_router(intake_pages_router)
        app.include_router(create_intake_router(intake_services, ai_scheduler=intake_ai_scheduler))
    return app
