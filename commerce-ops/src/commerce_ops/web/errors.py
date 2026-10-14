"""Web 稳定错误 JSON（S3-04A）。

统一 ``{error: {code, message, details}}`` 输出：

- 机器错误码来自 ``application.contracts.ErrorCode`` 冻结集合；
- message/details 只含安全内容，**永不**自动携带异常 repr、路径、凭据或请求输入；
- 未处理异常只返回固定 ``internal_error`` 文案（细节进入受控服务端日志，不进响应）。

HTTP 状态映射表为稳定常量，供中间件与异常处理器复用。
"""

from __future__ import annotations

import logging
import re
from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from commerce_ops.application.contracts import CommerceOpsError, ErrorCode

logger = logging.getLogger("commerce_ops.web")
_PLAN_CREATE_PATH = "/api/v1/channel/plans"
_LOG_TOKEN = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,79}$")


def _log_token(value: object) -> str:
    """Return only stable identifier-like error metadata for restricted logs."""
    if isinstance(value, str) and _LOG_TOKEN.fullmatch(value):
        return value
    return "unknown"


def _log_channel_plan_create_error(request: Request, exc: CommerceOpsError) -> None:
    """Log safe diagnostic tokens for plan creation without request/error bodies."""
    if request.method != "POST" or request.url.path != _PLAN_CREATE_PATH:
        return
    details = exc.details
    field = _log_token(details.get("field"))
    reason = _log_token(details.get("reason"))
    raw_request_id = getattr(request.state, "request_id", None)
    request_id = raw_request_id if isinstance(raw_request_id, str) and re.fullmatch(
        r"[a-f0-9]{32}", raw_request_id
    ) else "unknown"
    logger.warning(
        "channel plan create business error code=%s field=%s reason=%s request_id=%s",
        exc.public_code,
        field,
        reason,
        request_id,
    )

# ErrorCode → HTTP 状态（稳定；新增码须由 Codex 审核后在此补映射）。
HTTP_STATUS_BY_ERROR_CODE: dict[ErrorCode, int] = {
    ErrorCode.INTERNAL_ERROR: 500,
    ErrorCode.INVALID_ARGUMENT: 400,
    ErrorCode.UNAUTHORIZED: 401,
    ErrorCode.FORBIDDEN: 403,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.CONFLICT: 409,
    ErrorCode.INVALID_STATE: 409,
    ErrorCode.VALIDATION_FAILED: 422,
    ErrorCode.IDEMPOTENCY_CONFLICT: 409,
    ErrorCode.CONFIGURATION: 500,
}

# Starlette HTTPException status → 稳定机器错误码（不信任其动态 detail 文本）。
_HTTP_EXCEPTION_CODE: dict[int, ErrorCode] = {
    400: ErrorCode.INVALID_ARGUMENT,
    401: ErrorCode.UNAUTHORIZED,
    403: ErrorCode.FORBIDDEN,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.INVALID_ARGUMENT,
    409: ErrorCode.CONFLICT,
    422: ErrorCode.VALIDATION_FAILED,
}


def http_status_for(code: ErrorCode) -> int:
    return HTTP_STATUS_BY_ERROR_CODE.get(code, 500)


def error_response(
    *, status: int, code: ErrorCode, message: str, details: dict[str, Any] | None = None
) -> JSONResponse:
    """构造统一错误 JSON 响应。"""
    payload = {
        "error": {
            "code": code.value,
            "message": message,
            "details": dict(details) if details is not None else {},
        }
    }
    return JSONResponse(status_code=status, content=payload)


def register_error_handlers(app: Any) -> None:
    """把业务/HTTP/校验/兜底异常统一映射为稳定错误 JSON。"""

    @app.exception_handler(CommerceOpsError)
    async def on_commerce_ops_error(request: Request, exc: CommerceOpsError) -> JSONResponse:
        _log_channel_plan_create_error(request, exc)
        return error_response(
            status=http_status_for(exc.code),
            code=exc.code,
            message=exc.message,
            details=dict(exc.details),
        )

    @app.exception_handler(RequestValidationError)
    async def on_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        issues: list[dict[str, Any]] = []
        for err in exc.errors():
            loc = err.get("loc", ())
            field = ".".join(
                str(part) for part in loc if not (isinstance(part, str) and part in ("body", "query", "path", "header", "cookie"))
            )
            issues.append(
                {
                    "field": field,
                    "code": str(err.get("type", "invalid")),
                    "message": str(err.get("msg", "invalid input")),
                }
            )
        return error_response(
            status=400,
            code=ErrorCode.INVALID_ARGUMENT,
            message="input failed validation",
            details={"fields": issues},
        )

    @app.exception_handler(StarletteHTTPException)
    async def on_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _HTTP_EXCEPTION_CODE.get(exc.status_code, ErrorCode.INTERNAL_ERROR)
        message = {
            ErrorCode.NOT_FOUND: "resource not found",
            ErrorCode.UNAUTHORIZED: "not authenticated",
            ErrorCode.FORBIDDEN: "not permitted",
            ErrorCode.INVALID_ARGUMENT: "invalid request",
        }.get(code, "request failed")
        return error_response(status=exc.status_code, code=code, message=message)

    @app.exception_handler(Exception)
    async def on_unhandled_error(request: Request, exc: Exception) -> JSONResponse:
        # 细节只进受控服务端日志，不进入响应，避免泄漏 repr/路径/凭据。
        logger.exception("unhandled web error on %s %s", request.method, request.url.path)
        return error_response(
            status=500,
            code=ErrorCode.INTERNAL_ERROR,
            message="internal server error",
        )
