"""core.v2 稳定错误模型（S2-01A）。

设计要点（与 S1 平台合同一致的纯领域版本）：

- ``ErrorCode`` 为稳定机器码（``ERROR_CODES`` 冻结集合）；后续阶段只能追加，
  不得修改既有码值或删除。
- 所有领域异常继承 ``DomainError``：携带 ``code``、字段路径 ``field`` 与
  公开安全 ``message``；可选 ``details`` 只接受 JSON 安全标量（构造时深拷贝）。
- 公开输出（``to_public()`` / ``str()`` / ``repr()``）只含安全内容：**不自动
  包含任意异常 repr、文件路径、SQL、token 或输入大文本**；``__cause__`` 链不
  进入公开输出。
- 本模块只使用 Python 标准库。
"""

from __future__ import annotations

import copy
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final


#: 稳定错误码冻结集合（机器码）。新增须 Codex 审核。
ERROR_CODES: Final[frozenset[str]] = frozenset(
    {"invalid_argument", "invalid_state", "conflict", "validation_failed"}
)


class ErrorCode(StrEnum):
    """稳定机器错误码（冻结集合；新增须 Codex 审核）。"""

    INVALID_ARGUMENT = "invalid_argument"
    INVALID_STATE = "invalid_state"
    CONFLICT = "conflict"
    VALIDATION_FAILED = "validation_failed"


@dataclass(frozen=True, slots=True)
class FieldIssue:
    """字段级校验问题；field/code/message 均为稳定或语言中性值。

    ``field`` 允许空字符串表示整份输入/根级问题；其余情形为点分字段路径
    （如 ``styles[0].variants[1].sku.basis.color``）。
    """

    field: str
    code: str
    message: str

    def __post_init__(self) -> None:
        for attr in ("field", "code", "message"):
            value = getattr(self, attr)
            if not isinstance(value, str):
                raise ValueError(f"{attr} must be a string")
            if attr != "field" and not value.strip():
                raise ValueError(f"{attr} must be a non-empty string")
            if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
                raise ValueError(f"{attr} must not contain control characters")
        object.__setattr__(self, "field", self.field.strip())
        object.__setattr__(self, "code", self.code.strip())
        object.__setattr__(self, "message", self.message.strip())

    def to_public(self) -> dict[str, str]:
        return {"field": self.field, "code": self.code, "message": self.message}


class DomainError(Exception):
    """领域异常基类。

    message 必须为公开安全文本，不得内嵌 repr/路径/秘密值/大文本。
    """

    default_code = ErrorCode.INVALID_ARGUMENT

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode | None = None,
        field: str = "",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if not isinstance(message, str) or not message.strip():
            raise ValueError("error message must be a non-empty string")
        resolved_code = self.default_code if code is None else code
        if not isinstance(resolved_code, ErrorCode):
            raise TypeError("code must be an ErrorCode member")
        if not isinstance(field, str):
            raise TypeError("field must be a string")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in field):
            raise ValueError("field must not contain control characters")
        if len(field) > 512:
            raise ValueError("field path is too long")
        safe_details = _deep_validate_copy(details) if details is not None else {}
        super().__init__(message.strip())
        self._code = resolved_code
        self._message = message.strip()
        self._field = field.strip()
        self._details = safe_details

    @property
    def code(self) -> ErrorCode:
        return self._code

    @property
    def public_code(self) -> str:
        return self._code.value

    @property
    def field(self) -> str:
        return self._field

    @property
    def message(self) -> str:
        return self._message

    @property
    def details(self) -> Mapping[str, Any]:
        """调用方安全视图：每次访问返回完整深拷贝。"""
        return copy.deepcopy(self._details)

    def to_public(self) -> dict[str, Any]:
        """返回可安全交给入口的公开结构（深拷贝，JSON 安全）。"""
        return {
            "code": self.public_code,
            "field": self._field,
            "message": self._message,
            "details": copy.deepcopy(self._details),
        }

    def __str__(self) -> str:
        # 只输出公开 message；绝不拼接内部对象 repr。
        return self._message

    def __repr__(self) -> str:
        return f"{type(self).__name__}(message={self._message!r})"


class InvalidArgumentError(DomainError):
    default_code = ErrorCode.INVALID_ARGUMENT


class InvalidStateError(DomainError):
    default_code = ErrorCode.INVALID_STATE


class ConflictError(DomainError):
    default_code = ErrorCode.CONFLICT


class ValidationFailedError(DomainError):
    default_code = ErrorCode.VALIDATION_FAILED

    def __init__(
        self,
        message: str = "input validation failed",
        *,
        issues: Iterable[FieldIssue] = (),
        details: Mapping[str, Any] | None = None,
    ) -> None:
        issue_list = tuple(FieldIssue(issue.field, issue.code, issue.message)
                           for issue in issues)
        extra: dict[str, Any] = dict(details) if details is not None else {}
        extra["fields"] = [issue.to_public() for issue in issue_list]
        super().__init__(message, code=ErrorCode.VALIDATION_FAILED, details=extra)
        self._issues = issue_list

    @property
    def issues(self) -> tuple[FieldIssue, ...]:
        return self._issues


def _deep_validate_copy(value: Any, *, depth: int = 0) -> Any:
    """校验 details 只含 JSON 安全标量并返回深拷贝。"""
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
