"""审计合同（S1-05A，V2 18.4）。

本模块冻结 Audit 侧的纯 Application 合同：``AuditEvent`` 不可变 DTO、
``AuditResult`` 固定结果 token，以及 ``AuditEventRepository`` Port
（只 append/get/list）。只用 Python 标准库 + 已冻结 ``application.contracts``，
不导入 SQLite/Files/Web/CLI/Worker。

设计约束：

- ``AuditEvent`` 为 frozen+slots 不可变 DTO。身份字段（``actor`` /
  ``source`` / ``request_id`` / ``triggered_by``）由 ``ExecutionContext``
  派生（V2 2.2），可用 ``from_context`` 显式派生，也可直接构造
  （存储层读回重建使用）。
- 事件必须含：``event_id``、``action``、``object_type``/``object_id``、
  ``change_summary``、``result``、``reason`` 与 ``occurred_at``。
- ``change_summary`` 只接受严格 JSON 安全结构（dict/list/str/int/bool/None/
  有限 float；dict 键必须为 str；任意嵌套不得含 bytes/datetime/set/自定义
  对象/非有限数值/元组），构造时**深拷贝**。审计数据不得保存异常 repr、
  路径、SQL、token、cookie、认证头或 secret（V2 18.3/18.4）。
- ``AuditResult`` 固定 ``success`` / ``failure`` / ``denied``。
- 身份类 token 一律清洗：strip、拒绝空/控制字符/内部空白；``source`` 为
  worker 时必须有 ``triggered_by``（与 ExecutionContext 规则一致）。
- ``reason`` 可选但显式给出时不得为空；``occurred_at`` 缺省为 ``utc_now()``，
  只接受 timezone-aware datetime。
- ``AuditEventRepository`` 排序契约：``list`` 返回最新在前
  （``occurred_at`` DESC，同刻按 ``event_id`` DESC 确定性打破平局），
  ``limit`` 必须为正整数；重复 ``event_id`` 抛 ``ConflictError``。
"""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import ExecutionContext, Source
from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError

# 稳定机器 token：小写字母开头的点分形态，点后段允许字母/数字/下划线/连字符。
_MACHINE_TOKEN_RE = re.compile(r"^[a-z][a-z0-9]*(?:\.[a-z0-9_-]+)*$")
# 控制字符（含 \x7f DEL）；不包含普通空白（\s 单独处理，允许 reason 内部空格）。
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s")


def _require_machine_token(value: object, *, field: str) -> str:
    """要求小写点分机器 token（action / object_type 用）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "not_a_string"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "empty"},
        )
    if _MACHINE_TOKEN_RE.fullmatch(cleaned) is None:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "invalid_token"},
        )
    return cleaned


def _require_clean_token(value: object, *, field: str) -> str:
    """要求非空、无控制字符/内部空白的普通 token（标识类字段用）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "not_a_string"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "empty"},
        )
    if _CONTROL_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "control_characters"},
        )
    if _WHITESPACE_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "whitespace"},
        )
    return cleaned


def _clean_optional_token(value: object, *, field: str) -> str | None:
    """可选 token：None 或空白 -> None；非 None 时按普通 token 清洗。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "not_a_string"},
        )
    cleaned = value.strip()
    if not cleaned:
        return None
    if _CONTROL_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "control_characters"},
        )
    if _WHITESPACE_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            f"invalid {field}",
            details={"field": field, "reason": "whitespace"},
        )
    return cleaned


def _clean_reason(value: object) -> str | None:
    """可选原因文本：None 允许；显式给出时清洗并拒绝空/控制字符。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "invalid reason",
            details={"field": "reason", "reason": "not_a_string"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            "invalid reason",
            details={"field": "reason", "reason": "empty"},
        )
    if _CONTROL_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            "invalid reason",
            details={"field": "reason", "reason": "control_characters"},
        )
    return cleaned


def _normalize_source(value: object) -> Source:
    if isinstance(value, Source):
        return value
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "invalid source",
            details={"field": "source", "reason": "invalid_source"},
        )
    try:
        return Source.parse(value)
    except InvalidArgumentError as exc:
        raise InvalidArgumentError(
            "invalid source",
            details={"field": "source", "reason": "invalid_source"},
        ) from exc


def _normalize_result(value: object) -> AuditResult:
    if isinstance(value, AuditResult):
        return value
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "invalid result",
            details={"field": "result", "reason": "invalid_result"},
        )
    try:
        return AuditResult(value)
    except ValueError as exc:
        raise InvalidArgumentError(
            "invalid result",
            details={"field": "result", "reason": "invalid_result"},
        ) from exc


def _normalize_occurred_at(value: object) -> datetime:
    if value is None:
        return utc_now()
    if not isinstance(value, datetime):
        raise InvalidArgumentError(
            "invalid occurred_at",
            details={"field": "occurred_at", "reason": "not_a_datetime"},
        )
    # naive datetime -> ValueError（与 S1-01 DTO 时间约定一致）
    return ensure_aware_datetime(value, field="occurred_at")


def _validate_json_safe(value: object) -> None:
    """递归校验严格 JSON 安全结构；失败抛 InvalidArgumentError（not_json_safe）。"""
    if value is None or isinstance(value, (str, bool)):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidArgumentError(
                "invalid change_summary",
                details={"field": "change_summary", "reason": "not_json_safe"},
            )
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise InvalidArgumentError(
                    "invalid change_summary",
                    details={"field": "change_summary", "reason": "not_json_safe"},
                )
            _validate_json_safe(item)
        return
    if isinstance(value, list):
        for item in value:
            _validate_json_safe(item)
        return
    raise InvalidArgumentError(
        "invalid change_summary",
        details={"field": "change_summary", "reason": "not_json_safe"},
    )


class AuditResult(StrEnum):
    """审计结果固定 token：success / failure / denied。"""

    SUCCESS = "success"
    FAILURE = "failure"
    DENIED = "denied"


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """追加式审计事件（frozen+slots 不可变 DTO）。

    身份字段由 ExecutionContext 派生；``change_summary`` 构造时深拷贝。
    详见模块 docstring。
    """

    event_id: str
    actor: str
    source: Source
    action: str
    object_type: str
    object_id: str
    result: AuditResult
    request_id: str | None = None
    triggered_by: str | None = None
    change_summary: object = None
    reason: str | None = None
    occurred_at: datetime | None = None

    def __post_init__(self) -> None:
        event_id = _require_clean_token(self.event_id, field="event_id")
        actor = _require_clean_token(self.actor, field="actor")
        source = _normalize_source(self.source)
        action = _require_machine_token(self.action, field="action")
        object_type = _require_machine_token(self.object_type, field="object_type")
        object_id = _require_clean_token(self.object_id, field="object_id")
        result = _normalize_result(self.result)
        request_id = _clean_optional_token(self.request_id, field="request_id")
        triggered_by = _clean_optional_token(self.triggered_by, field="triggered_by")
        if source is Source.WORKER and triggered_by is None:
            raise InvalidArgumentError(
                "worker audit events must record triggered_by",
                details={"field": "triggered_by", "reason": "missing"},
            )
        reason = _clean_reason(self.reason)
        occurred_at = _normalize_occurred_at(self.occurred_at)
        summary = self.change_summary
        if summary is not None:
            _validate_json_safe(summary)
            summary = copy.deepcopy(summary)
        object.__setattr__(self, "event_id", event_id)
        object.__setattr__(self, "actor", actor)
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "action", action)
        object.__setattr__(self, "object_type", object_type)
        object.__setattr__(self, "object_id", object_id)
        object.__setattr__(self, "result", result)
        object.__setattr__(self, "request_id", request_id)
        object.__setattr__(self, "triggered_by", triggered_by)
        object.__setattr__(self, "change_summary", summary)
        object.__setattr__(self, "reason", reason)
        object.__setattr__(self, "occurred_at", occurred_at)

    @classmethod
    def from_context(
        cls,
        context: ExecutionContext,
        *,
        event_id: str,
        action: str,
        object_type: str,
        object_id: str,
        result: AuditResult,
        change_summary: object = None,
        reason: str | None = None,
        occurred_at: datetime | None = None,
    ) -> AuditEvent:
        """由 ExecutionContext 派生身份字段构造审计事件（V2 2.2/18.4）。"""
        return cls(
            event_id=event_id,
            actor=context.actor,
            source=context.source,
            request_id=context.request_id,
            triggered_by=context.triggered_by,
            action=action,
            object_type=object_type,
            object_id=object_id,
            change_summary=change_summary,
            result=result,
            reason=reason,
            occurred_at=occurred_at,
        )

    def to_public(self) -> dict[str, object]:
        """确定性 JSON 安全公开结构（深拷贝，不含内部引用）。"""
        return {
            "event_id": self.event_id,
            "actor": self.actor,
            "source": self.source.value,
            "action": self.action,
            "object_type": self.object_type,
            "object_id": self.object_id,
            "result": self.result.value,
            "request_id": self.request_id,
            "triggered_by": self.triggered_by,
            "change_summary": copy.deepcopy(self.change_summary),
            "reason": self.reason,
            "occurred_at": to_iso8601(self.occurred_at),
        }


@runtime_checkable
class AuditEventRepository(Protocol):
    """审计存储 Port（V2 18.4 追加式日志；本阶段只有 append/get/list）。

    - ``append``：追加事件；``event_id`` 为唯一键，重复即抛 ``ConflictError``
      （追加式日志不做幂等重放）。
    - ``get``：按 ``event_id`` 精确读取；不存在返回 None。
    - ``list``：返回最近 ``limit`` 条，确定性排序（``occurred_at`` DESC、
      同刻按 ``event_id`` DESC 打破平局）；``limit`` 必须为正整数。
    - 损坏/篡改行 fail-closed（抛 ``ConfigurationError``），不静默跳过或猜测；
      存储层错误为稳定 ``CommerceOpsError``，不泄漏路径/SQL/事件内容。
    """

    def append(self, event: AuditEvent) -> None:
        """append：把事件追加到审计日志；重复 event_id 抛 ConflictError。"""

    def get(self, event_id: str) -> AuditEvent | None:
        """get：按 event_id 精确读取；不存在返回 None。"""

    def list(self, *, limit: int) -> Sequence[AuditEvent]:
        """list：返回最近 limit 条（occurred_at DESC, event_id DESC）。"""
