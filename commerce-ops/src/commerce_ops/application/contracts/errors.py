"""稳定错误模型（S1-01）。

设计要点：

- ``ErrorCode`` 为稳定字符串机器码；后续阶段只能**追加**新码（须 Codex 审核），
  不得修改既有码值或删除。
- 所有应用异常继承 ``CommerceOpsError``：携带 ``code``、公开 ``message`` 与
  中文无关的结构化 ``details``（JSON 安全标量，构造时深拷贝）。
- 公开输出（``to_public()`` / ``str()`` / ``repr()``）只含安全内容：
  **不自动包含 repr、路径或秘密值**；``__cause__`` 链不进入公开输出，
  由调用方决定是否把内部细节写入受控日志。
- 本模块只用 Python 标准库。
"""

from __future__ import annotations

import copy
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    """稳定机器错误码（冻结集合；新增须 Codex 审核）。"""

    INTERNAL_ERROR = "internal_error"
    INVALID_ARGUMENT = "invalid_argument"
    UNAUTHORIZED = "unauthorized"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    INVALID_STATE = "invalid_state"
    VALIDATION_FAILED = "validation_failed"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    CONFIGURATION = "configuration_error"


@dataclass(frozen=True, slots=True)
class FieldIssue:
    """字段级校验问题（``field``/``code``/``message`` 均为稳定或语言中性的值）。"""

    field: str
    code: str
    message: str

    def __post_init__(self) -> None:
        for attr in ("field", "code", "message"):
            value = getattr(self, attr)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{attr} must be a non-empty string")
        object.__setattr__(self, "field", self.field.strip())
        object.__setattr__(self, "code", self.code.strip())
        object.__setattr__(self, "message", self.message.strip())

    def to_public(self) -> dict[str, str]:
        return {"field": self.field, "code": self.code, "message": self.message}


class CommerceOpsError(Exception):
    """应用异常基类。message 必须为公开安全文本，不得内嵌 repr/路径/秘密值。"""

    default_code = ErrorCode.INTERNAL_ERROR

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if not isinstance(message, str) or not message.strip():
            raise ValueError("error message must be a non-empty string")
        resolved_code = self.default_code if code is None else code
        if not isinstance(resolved_code, ErrorCode):
            raise TypeError("code must be an ErrorCode member")
        safe_details = _deep_validate_copy(details) if details is not None else {}
        super().__init__(message.strip())
        self._code = resolved_code
        self._message = message.strip()
        self._details = safe_details

    @property
    def code(self) -> ErrorCode:
        return self._code

    @property
    def public_code(self) -> str:
        return self._code.value

    @property
    def message(self) -> str:
        return self._message

    @property
    def details(self) -> Mapping[str, Any]:
        """调用方安全视图：每次访问返回完整深拷贝。

        调用方对返回结构（含任意嵌套）的任何修改都只作用于副本，
        不影响异常内部状态；公开结构仍为普通 JSON-safe dict/list。
        """
        return copy.deepcopy(self._details)

    def to_public(self) -> dict[str, Any]:
        """返回可安全交给入口的公开结构（深拷贝，JSON 安全）。"""
        return {
            "code": self.public_code,
            "message": self._message,
            "details": copy.deepcopy(self._details),
        }

    def __str__(self) -> str:
        # 只输出公开 message；绝不拼接内部对象 repr。
        return self._message

    def __repr__(self) -> str:
        return f"{type(self).__name__}(message={self._message!r})"


class InvalidArgumentError(CommerceOpsError):
    default_code = ErrorCode.INVALID_ARGUMENT


class UnauthenticatedError(CommerceOpsError):
    default_code = ErrorCode.UNAUTHORIZED


class PermissionDeniedError(CommerceOpsError):
    default_code = ErrorCode.FORBIDDEN


class NotFoundError(CommerceOpsError):
    default_code = ErrorCode.NOT_FOUND


class ConflictError(CommerceOpsError):
    default_code = ErrorCode.CONFLICT


class InvalidStateError(CommerceOpsError):
    default_code = ErrorCode.INVALID_STATE


class ValidationFailedError(CommerceOpsError):
    default_code = ErrorCode.VALIDATION_FAILED

    def __init__(
        self,
        message: str = "input failed validation",
        *,
        issues: Iterable[FieldIssue] = (),
        details: Mapping[str, Any] | None = None,
    ) -> None:
        field_list = [issue.to_public() for issue in issues]
        extra: dict[str, Any] = dict(details) if details is not None else {}
        extra["fields"] = field_list
        super().__init__(message, code=ErrorCode.VALIDATION_FAILED, details=extra)


class IdempotencyConflictError(CommerceOpsError):
    default_code = ErrorCode.IDEMPOTENCY_CONFLICT


class ConfigurationError(CommerceOpsError):
    default_code = ErrorCode.CONFIGURATION


def _deep_validate_copy(value: Any, *, depth: int = 0) -> Any:
    """校验 details 只含 JSON 安全标量并返回深拷贝；拒绝 datetime/bytes/对象等。"""
    if depth > 32:
        raise ValueError("details nesting is too deep")
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("details must not contain non-finite floats")
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("details mapping keys must be strings")
            result[key] = _deep_validate_copy(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [_deep_validate_copy(item, depth=depth + 1) for item in value]
    raise ValueError("details must only contain JSON-safe scalar values")
