"""系统运行时状态合同（S1-05A，V2 16.2 / 17.3）。

本模块冻结 System 侧存储基础合同：``SystemRuntimeMode`` 固定模式 token、
``SystemRuntimeState`` 不可变 DTO 与 ``SystemStateRepository`` Port
（确定读取 + 原子替换）。只用 Python 标准库 + 已冻结 ``application.contracts``，
不导入 SQLite/Files/Web/CLI/Worker。

设计约束：

- 新系统首次启动固定 ``MAINTENANCE_READ_ONLY``（V2 16.2）；``write_enabled``
  只能由 S1-05B 的 Admin 显式门禁经 ``replace`` 进入，**不因环境变量或重启
  自动启用写入**。``SystemRuntimeMode`` 只允许 ``maintenance_read_only`` 与
  ``write_enabled`` 两个 token。
- ``SystemRuntimeState.default()`` 表示「从未显式写入」：maintenance_read_only
  且无更新元数据。存储层在状态缺失（无行）时返回该默认状态。
- 更新元数据（``updated_at`` / ``updated_by``）必须全有或全无；
  ``write_enabled`` 必须携带更新元数据**及非空 reason**（谁在何时为何开启写入）。
- 本任务只提供存储 Port；Admin 授权、Capability 校验、迁移报告哈希等
  precondition 门禁由 S1-05B ``application.system.write_gate`` 实现。
- 本模块无任何存储实现；实现位于 ``infrastructure.system``（S1-05A）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s")


class SystemRuntimeMode(StrEnum):
    """系统运行时模式固定 token（只读门禁的持久事实）。"""

    MAINTENANCE_READ_ONLY = "maintenance_read_only"
    WRITE_ENABLED = "write_enabled"


def _normalize_mode(value: object) -> SystemRuntimeMode:
    if isinstance(value, SystemRuntimeMode):
        return value
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "invalid mode",
            details={"field": "mode", "reason": "invalid_mode"},
        )
    try:
        return SystemRuntimeMode(value)
    except ValueError as exc:
        raise InvalidArgumentError(
            "invalid mode",
            details={"field": "mode", "reason": "invalid_mode"},
        ) from exc


def _clean_updated_by(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "invalid updated_by",
            details={"field": "updated_by", "reason": "not_a_string"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            "invalid updated_by",
            details={"field": "updated_by", "reason": "empty"},
        )
    if _CONTROL_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            "invalid updated_by",
            details={"field": "updated_by", "reason": "control_characters"},
        )
    if _WHITESPACE_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            "invalid updated_by",
            details={"field": "updated_by", "reason": "whitespace"},
        )
    return cleaned


def _clean_reason(value: object) -> str | None:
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


@dataclass(frozen=True, slots=True)
class SystemRuntimeState:
    """系统运行时状态快照（frozen+slots）。

    ``updated_at`` / ``updated_by`` 必须全有或全无；``write_enabled``
    必须有更新元数据。详见模块 docstring。
    """

    mode: object = SystemRuntimeMode.MAINTENANCE_READ_ONLY
    updated_at: datetime | None = None
    updated_by: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        mode = _normalize_mode(self.mode)
        updated_by = _clean_updated_by(self.updated_by)
        reason = _clean_reason(self.reason)
        updated_at = self.updated_at
        if updated_at is not None:
            if not isinstance(updated_at, datetime):
                raise InvalidArgumentError(
                    "invalid updated_at",
                    details={"field": "updated_at", "reason": "not_a_datetime"},
                )
            # naive datetime -> ValueError（与 S1-01 DTO 时间约定一致）
            updated_at = ensure_aware_datetime(updated_at, field="updated_at")
        if updated_at is None and updated_by is not None:
            raise InvalidArgumentError(
                "updated_by requires updated_at",
                details={"field": "updated_at", "reason": "missing"},
            )
        if updated_by is None and updated_at is not None:
            raise InvalidArgumentError(
                "updated_at requires updated_by",
                details={"field": "updated_by", "reason": "missing"},
            )
        if mode is SystemRuntimeMode.WRITE_ENABLED and updated_at is None:
            raise InvalidArgumentError(
                "write_enabled requires update metadata",
                details={"field": "updated_at", "reason": "missing"},
            )
        if mode is SystemRuntimeMode.WRITE_ENABLED and reason is None:
            raise InvalidArgumentError(
                "write_enabled requires a non-empty reason",
                details={"field": "reason", "reason": "missing"},
            )
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "updated_at", updated_at)
        object.__setattr__(self, "updated_by", updated_by)
        object.__setattr__(self, "reason", reason)

    @classmethod
    def default(cls) -> SystemRuntimeState:
        """从未显式写入的初始状态：maintenance_read_only，无更新元数据。"""
        return cls(mode=SystemRuntimeMode.MAINTENANCE_READ_ONLY)

    @property
    def is_read_only(self) -> bool:
        return self.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY

    def to_public(self) -> dict[str, object]:
        """确定性 JSON 安全公开结构。"""
        return {
            "mode": self.mode.value,
            "updated_at": to_iso8601(self.updated_at) if self.updated_at is not None else None,
            "updated_by": self.updated_by,
            "reason": self.reason,
        }


@runtime_checkable
class SystemStateRepository(Protocol):
    """系统运行时状态存储 Port（S1-05A 只做确定读取与原子替换）。

    - ``get``：确定性读取当前持久状态；状态缺失（无行）时返回
      ``SystemRuntimeState.default()``（maintenance_read_only），
      不因环境变量或重启自动启用写入。
    - ``replace``：原子整体替换持久状态（单行 upsert，last-write-wins）；
      本任务不实现 Admin/Capability/迁移报告校验（S1-05B）。
    - 存储层错误为稳定 ``CommerceOpsError``；损坏/篡改行 fail-closed。
    """

    def get(self) -> SystemRuntimeState:
        """返回当前持久状态；缺失时返回 maintenance_read_only 默认值。"""

    def replace(self, state: SystemRuntimeState) -> None:
        """原子替换持久状态为给定快照。"""
