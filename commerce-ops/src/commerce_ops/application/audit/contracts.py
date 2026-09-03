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
  对象/非有限数值/元组）。构造时先深拷贝隔离调用方，再做递归校验并
  **递归冻结**（dict -> 只读映射视图、list -> tuple）存储：内部深度不可变，
  外部无法取得内部引用。``change_summary`` 属性与 ``to_public`` 每次返回
  **独立可变 JSON 副本**（thaw），对副本的任何修改都不影响事件内部值。
- 递归拒绝敏感键名：任何层级的 dict 键经归一化（小写、去除非字母数字，等价
  忽略大小写/连字符/下划线）命中黑名单即拒绝，黑名单至少含 token /
  access_token / refresh_token / authorization / authentication / cookie /
  set_cookie / secret / client_secret / api_key / password / credential。
  错误稳定且**不回显被拒的键或值**。审计数据不得保存异常 repr、路径、SQL、
  token、cookie、认证头或 secret（V2 18.3/18.4）。
- ``repr`` 只输出静态 ``类型名(<redacted>)`` 标记，**不输出任何动态调用方值**
  （event_id / actor / object_id / request_id / reason / change_summary /
  occurred_at 等一律不出现）。
- ``AuditResult`` 固定 ``success`` / ``failure`` / ``denied``。
- 身份类 token 一律清洗：strip、拒绝空/控制字符/内部空白。``source`` 为
  worker 时：``actor`` 必须符合 ``system:<job_type>`` 形态（``<job_type>``
  非空且不含冒号/空白/控制字符）且必须携带 ``triggered_by``。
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
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import ExecutionContext, Source
from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError

# 稳定机器 token：小写字母开头的点分形态，点后段允许字母/数字/下划线/连字符。
_MACHINE_TOKEN_RE = re.compile(r"^[a-z][a-z0-9]*(?:\.[a-z0-9_-]+)*$")
# 控制字符（含 \x7f DEL）；不包含普通空白（\s 单独处理，允许 reason 内部空格）。
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s")

# 敏感键黑名单（归一化形态：小写 + 去除非字母数字，等价忽略大小写/连字符/下划线）。
_SENSITIVE_KEY_NORMALIZED = frozenset(
    {
        "token",
        "accesstoken",
        "refreshtoken",
        "authorization",
        "authentication",
        "cookie",
        "setcookie",
        "secret",
        "clientsecret",
        "apikey",
        "password",
        "credential",
    }
)


def _is_sensitive_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    return normalized in _SENSITIVE_KEY_NORMALIZED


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
    """递归校验严格 JSON 安全结构；失败抛 InvalidArgumentError（不回显键/值）。"""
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
            if _is_sensitive_key(key):
                # 错误不回显键名/键值（V2 18.3/18.4）
                raise InvalidArgumentError(
                    "invalid change_summary",
                    details={"field": "change_summary", "reason": "sensitive_key"},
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


def _freeze_json(value: object) -> object:
    """把 JSON 结构递归冻结为不可变形态（dict -> 只读映射，list -> tuple）。"""
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze_json(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_json(item) for item in value)
    return value


def _thaw_json(value: object) -> object:
    """把冻结形态还原为独立可变 JSON 结构（每次调用产生全新容器）。"""
    if isinstance(value, MappingProxyType):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw_json(item) for item in value]
    return copy.deepcopy(value)


class AuditResult(StrEnum):
    """审计结果固定 token：success / failure / denied。"""

    SUCCESS = "success"
    FAILURE = "failure"
    DENIED = "denied"


@dataclass(frozen=True, slots=True, init=False, repr=False)
class AuditEvent:
    """追加式审计事件（frozen+slots 不可变 DTO）。

    身份字段由 ExecutionContext 派生；``change_summary`` 构造时深拷贝、递归
    校验（含敏感键拒绝）并递归冻结存储。``change_summary`` 属性与 ``to_public``
    返回独立可变 JSON 副本。详见模块 docstring。
    """

    event_id: str
    actor: str
    source: Source
    action: str
    object_type: str
    object_id: str
    result: AuditResult
    request_id: str | None
    triggered_by: str | None
    reason: str | None
    occurred_at: datetime
    _change_summary: object

    def __init__(
        self,
        event_id: str,
        actor: str,
        source: object,
        action: str,
        object_type: str,
        object_id: str,
        result: object,
        request_id: str | None = None,
        triggered_by: str | None = None,
        change_summary: object = None,
        reason: str | None = None,
        occurred_at: datetime | None = None,
    ) -> None:
        cleaned_event_id = _require_clean_token(event_id, field="event_id")
        cleaned_actor = _require_clean_token(actor, field="actor")
        normalized_source = _normalize_source(source)
        cleaned_action = _require_machine_token(action, field="action")
        cleaned_object_type = _require_machine_token(object_type, field="object_type")
        cleaned_object_id = _require_clean_token(object_id, field="object_id")
        normalized_result = _normalize_result(result)
        cleaned_request_id = _clean_optional_token(request_id, field="request_id")
        cleaned_triggered_by = _clean_optional_token(triggered_by, field="triggered_by")
        if normalized_source is Source.WORKER:
            # worker 事件：actor 必须符合 system:<job_type>（job 非空且不含冒号/
            # 空白/控制字符——空白与控制字符已被 token 清洗拒绝）。
            job_type = cleaned_actor[len("system:"):] if cleaned_actor.startswith("system:") else ""
            if not job_type or ":" in job_type:
                raise InvalidArgumentError(
                    "worker audit events must use a system:<job_type> actor",
                    details={"field": "actor", "reason": "invalid_worker_actor"},
                )
            if cleaned_triggered_by is None:
                raise InvalidArgumentError(
                    "worker audit events must record triggered_by",
                    details={"field": "triggered_by", "reason": "missing"},
                )
        cleaned_reason = _clean_reason(reason)
        normalized_occurred_at = _normalize_occurred_at(occurred_at)
        if change_summary is not None:
            isolated = copy.deepcopy(change_summary)
            _validate_json_safe(isolated)
            frozen_summary = _freeze_json(isolated)
        else:
            frozen_summary = None
        object.__setattr__(self, "event_id", cleaned_event_id)
        object.__setattr__(self, "actor", cleaned_actor)
        object.__setattr__(self, "source", normalized_source)
        object.__setattr__(self, "action", cleaned_action)
        object.__setattr__(self, "object_type", cleaned_object_type)
        object.__setattr__(self, "object_id", cleaned_object_id)
        object.__setattr__(self, "result", normalized_result)
        object.__setattr__(self, "request_id", cleaned_request_id)
        object.__setattr__(self, "triggered_by", cleaned_triggered_by)
        object.__setattr__(self, "reason", cleaned_reason)
        object.__setattr__(self, "occurred_at", normalized_occurred_at)
        object.__setattr__(self, "_change_summary", frozen_summary)

    @property
    def change_summary(self) -> object:
        """返回独立可变 JSON 副本；对副本的任何修改不影响事件内部值。"""
        return _thaw_json(self._change_summary)

    def __repr__(self) -> str:
        # repr 只输出类名 + 静态 redacted 标记，不输出任何动态调用方值
        # （event_id/actor/object_id/request_id/reason/change_summary/occurred_at
        # 等），防止经日志/PII 泄漏（V2 18.3/18.4）。
        return f"{type(self).__name__}(<redacted>)"

    @classmethod
    def from_context(
        cls,
        context: object,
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
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "from_context requires an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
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
        """确定性 JSON 安全公开结构（每次返回独立可变副本）。"""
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
            "change_summary": self.change_summary,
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
