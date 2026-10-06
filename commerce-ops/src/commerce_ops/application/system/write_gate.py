"""持久 MAINTENANCE_READ_ONLY 门禁（S1-05B，V2 16.2 / 17.3）。

S1-05A 冻结了系统运行时状态的存储 Port；本模块在其上实现**持久维护只读门禁**
（纯 Application 能力：只用标准库 + 既有 application 合同，无 IO、无入口实现）。

- ``MAINTENANCE_READ_ONLY_ALLOWLIST``：maintenance_read_only 下精确允许的只读
  维护操作（``system.status`` / ``system.doctor`` / ``system.backup``）。只接受
  **完整 token 的精确字符串匹配**——未知 token 与任意前缀/后缀伪装
  （``system.status.evil``、``notsystem.status`` 等）一律 fail-closed；不接受
  字符串前缀、通配或子串判断。
- ``WriteEnablePreconditions``：enable_writes 的**注入式确定性前置条件**命名 DTO
  （frozen+slots）。显式声明 migration_complete、合法 migration_report_sha256、
  schema_current、data_root_verified、write_lock_verified 五个事实；任一 false
  （或缺少迁移报告哈希）都阻止开放写入，公开错误不含路径或报告内容。
- ``SystemStateAuditRepository``：状态+审计**同一事务原子写**的 Port
  （``replace_with_audit``）；实现位于 ``infrastructure.system``。
- ``MaintenanceWriteGate``：所有写 Use Case 的 fail-closed 入口。详细语义见下。

门禁语义（确定性、幂等、可审计）：

- ``require_write_allowed(context, operation)`` **每次调用都实时读取**注入的持久
  ``SystemStateRepository``（不缓存、不读环境变量、不因重启改变判定）。maintenance
  下仅精确放行 allowlist 内操作；``write_enabled`` **只解除维护门禁**——Capability
  授权仍由 Use Case 负责，本方法不做角色判定。
- ``enable_writes`` / ``enter_maintenance`` 只接受 ``Source.CLI`` 且含
  ``Capability.ADMIN`` 的 ``ExecutionContext`` 显式切换，并要求调用方显式给出
  非空 ``reason``、唯一 ``event_id`` 与 timezone-aware ``occurred_at``（本模块
  不读时钟；事件与状态时间戳都由输入决定）。
- 成功切换通过注入的 ``SystemStateAuditRepository.replace_with_audit`` 在**同一
  SQLiteDatabase 事务**内原子写 system_state 与 audit_events；任一步失败整体
  回滚：旧状态保持、无成功审计、绝不开放写入。
- 未授权、来源错误与 precondition 失败**保持原状态**，并通过注入的
  ``AuditEventRepository`` 追加 denied/failure 审计事件；审计存储失败时仍不得
  开放写入（异常向上传播，状态从未变更）。
- 目标模式已等于当前持久模式时是**幂等 no-op**：返回当前状态，不写状态、不追加
  审计（不存在状态/审计半写，也不会因重复请求产生重复审计）。
- 每次尝试（无论结果）恰好对应**一条**审计事件，``event_id`` 由调用方在每次尝试
  显式给定（审计为追加式、event_id 唯一）。失败/被拒尝试已被记录；**重试必须使用
  新的 event_id**——复用同一 event_id 会得到 ``ConflictError`` 且不会开放写入。

真实 precondition 的**实际核验**（迁移报告哈希一致性、schema 版本、data root、
全局写锁；V2 17.3「命令再次核验」）由后续 S7-01 CLI 命令完成，本阶段只冻结
Application 侧门禁与审计合同，把已核验事实以 ``WriteEnablePreconditions`` 注入。

错误边界：所有公开错误只携带稳定 message 与结构化 details，不包含路径、迁移报告
内容、秘密值或任意调用方输入的回显。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from commerce_ops.application.audit import AuditEvent, AuditEventRepository, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    Source,
    ensure_aware_datetime,
)
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    InvalidArgumentError,
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.application.system.contracts import (
    SystemRuntimeMode,
    SystemRuntimeState,
    SystemStateRepository,
)

# ---------------------------------------------------------------- 固定常量

# maintenance_read_only 下精确允许的只读维护操作（V2 16.2：Doctor/备份等只读维护
# 命令可用）。只接受完整 token 精确匹配。
MAINTENANCE_READ_ONLY_ALLOWLIST: frozenset[str] = frozenset(
    {"system.status", "system.doctor", "system.backup"}
)

# 切换动作/对象的固定审计 token（machine token，见 application.audit 合同）。
_ACTION_ENABLE = "system.enable_writes"
_ACTION_MAINTENANCE = "system.enter_maintenance"
_OBJECT_TYPE = "system.state"
_OBJECT_ID = "runtime"

# 稳定拒绝原因短语（进入审计 reason 字段；不含路径/报告内容/调用方自由文本）。
_REASON_SOURCE_REQUIRED = "system mode switches require the cli source"
_REASON_ADMIN_REQUIRED = "actor lacks the admin capability"
_PRECONDITION_REASON_PREFIX = "write enablement precondition failed: "

# ---------------------------------------------------------------- 校验助手

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_RE = re.compile(r"\s")
_OPERATION_TOKEN_RE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _clean_reason(value: object, *, field: str = "reason") -> str:
    """必填 reason：非空、无首尾空白、拒绝控制字符（允许内部普通空格）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            f"{field} must not be empty",
            details={"field": field, "reason": "empty"},
        )
    if _CONTROL_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            f"{field} must not contain control characters",
            details={"field": field, "reason": "control_characters"},
        )
    return cleaned


def _clean_event_id(value: object) -> str:
    """必填 event_id：非空、无首尾空白、无控制字符/内部空白。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "event_id must be a string",
            details={"field": "event_id", "reason": "invalid_type"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            "event_id must not be empty",
            details={"field": "event_id", "reason": "empty"},
        )
    if _CONTROL_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            "event_id must not contain control characters",
            details={"field": "event_id", "reason": "control_characters"},
        )
    if _WHITESPACE_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            "event_id must not contain whitespace",
            details={"field": "event_id", "reason": "whitespace"},
        )
    return cleaned


def _validate_operation(value: object) -> str:
    """操作 token：稳定机器码，不允许空格；空/非法一律拒绝（不回显输入）。"""
    if not isinstance(value, str):
        raise InvalidArgumentError(
            "operation must be a string",
            details={"field": "operation", "reason": "invalid_type"},
        )
    cleaned = value.strip()
    if not cleaned:
        raise InvalidArgumentError(
            "operation must not be empty",
            details={"field": "operation", "reason": "empty"},
        )
    if _CONTROL_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            "operation must not contain control characters",
            details={"field": "operation", "reason": "control_characters"},
        )
    if _OPERATION_TOKEN_RE.fullmatch(cleaned) is None:
        raise InvalidArgumentError(
            "invalid operation token",
            details={"field": "operation", "reason": "invalid_operation_token"},
        )
    return cleaned


def _require_explicit_aware(value: object, *, field: str) -> datetime:
    """必填显式时间：datetime 且 timezone-aware（naive 与既有 DTO 约定一致抛 ValueError）。"""
    if value is None or not isinstance(value, datetime):
        raise InvalidArgumentError(
            f"{field} must be a datetime",
            details={"field": field, "reason": "not_a_datetime"},
        )
    return ensure_aware_datetime(value, field=field)


# ---------------------------------------------------------------- DTO


@dataclass(frozen=True, slots=True, repr=False)
class WriteEnablePreconditions:
    """enable_writes 的注入式确定性前置条件（frozen+slots 命名 DTO）。

    - ``migration_complete``：V2 17.3「上线前要求绝对迁移完成」。
    - ``migration_report_sha256``：迁移报告内容哈希（统一小写 64 位十六进制；
      ``None`` 表示尚无迁移报告，同样阻止 enable）。形状在构造时校验，**不回显
      输入值**。
    - ``schema_current``：数据库 schema 与当前软件一致。
    - ``data_root_verified``：data root 路径/一致性已核验。
    - ``write_lock_verified``：全局写锁已核验（切换前的确定性前置检查）。

    本 DTO 只表达**已核验事实**；任一 false/缺哈希都由 ``MaintenanceWriteGate``
    阻止开放写入并审计失败。真实核验在 S7-01 CLI（V2 17.3）。
    """

    migration_complete: bool
    migration_report_sha256: str | None
    schema_current: bool
    data_root_verified: bool
    write_lock_verified: bool

    def __post_init__(self) -> None:
        for field in (
            "migration_complete",
            "schema_current",
            "data_root_verified",
            "write_lock_verified",
        ):
            value = getattr(self, field)
            if not isinstance(value, bool):
                raise InvalidArgumentError(
                    f"{field} must be a boolean",
                    details={"field": field, "reason": "invalid_type"},
                )
        report_hash = self.migration_report_sha256
        if report_hash is None:
            return
        if not isinstance(report_hash, str):
            raise InvalidArgumentError(
                "migration_report_sha256 must be a string or None",
                details={"field": "migration_report_sha256", "reason": "invalid_type"},
            )
        cleaned = report_hash.strip()
        lowered = cleaned.lower()
        if _SHA256_RE.fullmatch(lowered) is None:
            raise InvalidArgumentError(
                "migration_report_sha256 must be a 64-character lowercase hex sha256",
                details={"field": "migration_report_sha256", "reason": "invalid_sha256"},
            )
        object.__setattr__(self, "migration_report_sha256", lowered)

    def __repr__(self) -> str:
        # repr 不输出动态值（含报告哈希），与审计/mutation 的 redacted 约定一致。
        return f"{type(self).__name__}(<redacted>)"


# ---------------------------------------------------------------- Port


@runtime_checkable
class SystemStateAuditRepository(Protocol):
    """系统状态+审计**同一事务原子写** Port（S1-05B）。

    - ``replace_with_audit(state, event)``：把 ``state`` 与 ``event`` 在**同一
      SQLiteDatabase.transaction** 内原子写入 system_state（单行 upsert）与
      audit_events（append）。任一步失败整体回滚：旧状态保持、无成功审计、绝不
      留下状态/审计半写。
    - 存储层错误为稳定 ``CommerceOpsError``；重复 ``event_id`` 抛
      ``ConflictError``（审计为追加式）。实现位于 ``infrastructure.system``。
    """

    def replace_with_audit(self, state: SystemRuntimeState, event: AuditEvent) -> None:
        """原子写入给定状态快照与审计事件。"""


# ---------------------------------------------------------------- 门禁


class MaintenanceWriteGate:
    """持久维护只读门禁（Application 能力；无 IO、无入口实现）。

    依赖注入（全部为 Port，便于测试用内存 fake / 临时 SQLite）：

    - ``system_state_repository``：``require_write_allowed`` 与模式切换时**实时**
      读取的持久状态源（``SystemStateRepository``）。
    - ``state_audit_repository``：成功切换的原子状态+审计写入
      （``SystemStateAuditRepository``，实现保证同一事务）。
    - ``audit_repository``：denied/failure 事件的追加日志
      （``AuditEventRepository``）。

    模式切换只接受 CLI Admin；denied/failure/precondition 语义见模块 docstring。
    """

    def __init__(
        self,
        *,
        system_state_repository: SystemStateRepository,
        state_audit_repository: SystemStateAuditRepository,
        audit_repository: AuditEventRepository,
    ) -> None:
        if not isinstance(system_state_repository, SystemStateRepository):
            raise InvalidArgumentError(
                "write gate requires a SystemStateRepository",
                details={"field": "system_state_repository", "reason": "invalid_type"},
            )
        if not isinstance(state_audit_repository, SystemStateAuditRepository):
            raise InvalidArgumentError(
                "write gate requires a SystemStateAuditRepository",
                details={"field": "state_audit_repository", "reason": "invalid_type"},
            )
        if not isinstance(audit_repository, AuditEventRepository):
            raise InvalidArgumentError(
                "write gate requires an AuditEventRepository",
                details={"field": "audit_repository", "reason": "invalid_type"},
            )
        self._system_state_repository = system_state_repository
        self._state_audit_repository = state_audit_repository
        self._audit_repository = audit_repository

    # -------------------------------------------------------- 写入口（fail-closed）

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        """所有写 Use Case 的 fail-closed 入口。

        **每次调用都实时读取**持久 ``SystemStateRepository``：

        - ``maintenance_read_only``：仅精确允许
          ``MAINTENANCE_READ_ONLY_ALLOWLIST`` 内操作；未知 token 与任意前缀/后缀
          伪装一律 ``PermissionDeniedError``。
        - ``write_enabled``：只解除维护门禁，放行本调用——Capability 授权仍由
          Use Case 负责（本方法不做角色判定，也不审计普通浏览/写入尝试）。

        本方法是纯检查：不写状态、不追加审计；存储不可用时按存储错误 fail-closed。
        """
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        cleaned_operation = _validate_operation(operation)
        state = self._system_state_repository.get()
        if state.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY:
            if cleaned_operation not in MAINTENANCE_READ_ONLY_ALLOWLIST:
                raise PermissionDeniedError(
                    "operation is not allowed while the system is in maintenance read-only mode",
                    details={"reason": "maintenance_read_only"},
                )

    def require_write_allowed_in_transaction(
        self, context: ExecutionContext, operation: str, connection: object,
    ) -> None:
        """Apply the same maintenance policy using the caller's locked SQLite transaction.

        This narrow seam is for an operation claim whose persisted intent must be
        ordered atomically with the system's maintenance state. Capability checks
        remain the Application use case's responsibility, as in the existing gate.
        """
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        cleaned_operation = _validate_operation(operation)
        read_locked = getattr(self._system_state_repository, "get_from_connection", None)
        if not callable(read_locked):
            raise ConfigurationError(
                "system state repository cannot read within a transaction",
                details={"reason": "transactional_state_read_unavailable"},
            )
        state = read_locked(connection)
        if state.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY:
            if cleaned_operation not in MAINTENANCE_READ_ONLY_ALLOWLIST:
                raise PermissionDeniedError(
                    "operation is not allowed while the system is in maintenance read-only mode",
                    details={"reason": "maintenance_read_only"},
                )

    # -------------------------------------------------------- enable_writes

    def enable_writes(
        self,
        context: ExecutionContext,
        *,
        reason: str,
        event_id: str,
        occurred_at: datetime,
        preconditions: WriteEnablePreconditions,
    ) -> SystemRuntimeState:
        """CLI Admin 显式开放写入（V2 17.3）。

        只接受 ``Source.CLI`` 且含 ``Capability.ADMIN`` 的上下文、非空 reason、
        显式 event_id 与 timezone-aware occurred_at；preconditions 全部满足才允许
        切换。成功时经 ``replace_with_audit`` 在同一事务原子写状态+成功审计并返回
        新状态；目标模式已为 write_enabled 时幂等 no-op 返回当前状态。denied /
        precondition failure 保持原状态并追加审计。详见模块 docstring。
        """
        if not isinstance(preconditions, WriteEnablePreconditions):
            raise InvalidArgumentError(
                "preconditions must be a WriteEnablePreconditions",
                details={"field": "preconditions", "reason": "invalid_type"},
            )
        cleaned_reason, cleaned_event_id, aware_at = self._prepare_switch_arguments(
            context, reason=reason, event_id=event_id, occurred_at=occurred_at
        )
        self._require_switch_authorization(
            context, action=_ACTION_ENABLE, event_id=cleaned_event_id, occurred_at=aware_at
        )
        current = self._system_state_repository.get()
        if current.mode is SystemRuntimeMode.WRITE_ENABLED:
            return current  # 幂等 no-op：不写状态、不追加审计
        self._require_preconditions(
            preconditions, context=context, action=_ACTION_ENABLE, event_id=cleaned_event_id, occurred_at=aware_at
        )
        target = SystemRuntimeState(
            mode=SystemRuntimeMode.WRITE_ENABLED,
            updated_at=aware_at,
            updated_by=context.actor,
            reason=cleaned_reason,
        )
        self._commit_switch(
            context,
            target=target,
            previous_mode=current.mode,
            action=_ACTION_ENABLE,
            event_id=cleaned_event_id,
            occurred_at=aware_at,
            reason=cleaned_reason,
        )
        return target

    # -------------------------------------------------------- enter_maintenance

    def enter_maintenance(
        self,
        context: ExecutionContext,
        *,
        reason: str,
        event_id: str,
        occurred_at: datetime,
    ) -> SystemRuntimeState:
        """CLI Admin 显式进入只读维护（紧急只读 kill switch）。

        同样只接受 CLI Admin；**不依赖 enable preconditions**，且不被当前只读/可写
        状态阻塞（已为 maintenance 时幂等 no-op）。成功切换经 ``replace_with_audit``
        原子写状态（含完整更新元数据）+ 成功审计并返回新状态。
        """
        cleaned_reason, cleaned_event_id, aware_at = self._prepare_switch_arguments(
            context, reason=reason, event_id=event_id, occurred_at=occurred_at
        )
        self._require_switch_authorization(
            context, action=_ACTION_MAINTENANCE, event_id=cleaned_event_id, occurred_at=aware_at
        )
        current = self._system_state_repository.get()
        if current.mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY:
            return current  # 幂等 no-op：不写状态、不追加审计
        target = SystemRuntimeState(
            mode=SystemRuntimeMode.MAINTENANCE_READ_ONLY,
            updated_at=aware_at,
            updated_by=context.actor,
            reason=cleaned_reason,
        )
        self._commit_switch(
            context,
            target=target,
            previous_mode=current.mode,
            action=_ACTION_MAINTENANCE,
            event_id=cleaned_event_id,
            occurred_at=aware_at,
            reason=cleaned_reason,
        )
        return target

    # -------------------------------------------------------- 内部

    def _prepare_switch_arguments(
        self,
        context: object,
        *,
        reason: object,
        event_id: object,
        occurred_at: object,
    ) -> tuple[str, str, datetime]:
        """结构校验（先于授权与审计）：失败即 InvalidArgumentError，不产生审计。

        返回清洗后的 (reason, event_id) 与 timezone-aware occurred_at。
        """
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError(
                "context must be an ExecutionContext",
                details={"field": "context", "reason": "invalid_type"},
            )
        cleaned_reason = _clean_reason(reason)
        cleaned_event_id = _clean_event_id(event_id)
        aware_at = _require_explicit_aware(occurred_at, field="occurred_at")
        return cleaned_reason, cleaned_event_id, aware_at

    def _require_switch_authorization(
        self,
        context: ExecutionContext,
        *,
        action: str,
        event_id: str,
        occurred_at: datetime,
    ) -> None:
        """CLI Admin 判定；未通过则追加 denied 审计后抛 PermissionDeniedError。"""
        if context.source is not Source.CLI:
            self._append_denied(
                context, action=action, event_id=event_id, occurred_at=occurred_at, reason=_REASON_SOURCE_REQUIRED
            )
            raise PermissionDeniedError(
                _REASON_SOURCE_REQUIRED,
                details={"reason": "cli_source_required"},
            )
        if not context.has_capability(Capability.ADMIN):
            self._append_denied(
                context, action=action, event_id=event_id, occurred_at=occurred_at, reason=_REASON_ADMIN_REQUIRED
            )
            raise PermissionDeniedError(
                _REASON_ADMIN_REQUIRED,
                details={"reason": "admin_capability_required"},
            )

    def _require_preconditions(
        self,
        preconditions: WriteEnablePreconditions,
        *,
        context: ExecutionContext,
        action: str,
        event_id: str,
        occurred_at: datetime,
    ) -> None:
        """固定顺序核验五个前置事实；任一失败 → failure 审计 + InvalidStateError。"""
        failing = self._first_failing_precondition(preconditions)
        if failing is not None:
            reason = f"{_PRECONDITION_REASON_PREFIX}{failing}"
            self._append_failure(
                context, action=action, event_id=event_id, occurred_at=occurred_at, reason=reason
            )
            raise InvalidStateError(
                "write enablement preconditions are not satisfied",
                details={"reason": "precondition_failed", "precondition": failing},
            )

    def _first_failing_precondition(self, preconditions: WriteEnablePreconditions) -> str | None:
        if not preconditions.migration_complete:
            return "migration_complete"
        if preconditions.migration_report_sha256 is None:
            return "migration_report_sha256"
        if not preconditions.schema_current:
            return "schema_current"
        if not preconditions.data_root_verified:
            return "data_root_verified"
        if not preconditions.write_lock_verified:
            return "write_lock_verified"
        return None

    def _commit_switch(
        self,
        context: ExecutionContext,
        *,
        target: SystemRuntimeState,
        previous_mode: SystemRuntimeMode,
        action: str,
        event_id: str,
        occurred_at: datetime,
        reason: str,
    ) -> None:
        """成功切换：经 replace_with_audit 原子写状态+成功审计；失败整体回滚。"""
        event = AuditEvent.from_context(
            context,
            event_id=event_id,
            action=action,
            object_type=_OBJECT_TYPE,
            object_id=_OBJECT_ID,
            result=AuditResult.SUCCESS,
            change_summary={"previous_mode": previous_mode.value, "new_mode": target.mode.value},
            reason=reason,
            occurred_at=occurred_at,
        )
        self._state_audit_repository.replace_with_audit(target, event)

    def _append_denied(
        self,
        context: ExecutionContext,
        *,
        action: str,
        event_id: str,
        occurred_at: datetime,
        reason: str,
    ) -> None:
        event = AuditEvent.from_context(
            context,
            event_id=event_id,
            action=action,
            object_type=_OBJECT_TYPE,
            object_id=_OBJECT_ID,
            result=AuditResult.DENIED,
            reason=reason,
            occurred_at=occurred_at,
        )
        self._audit_repository.append(event)

    def _append_failure(
        self,
        context: ExecutionContext,
        *,
        action: str,
        event_id: str,
        occurred_at: datetime,
        reason: str,
    ) -> None:
        event = AuditEvent.from_context(
            context,
            event_id=event_id,
            action=action,
            object_type=_OBJECT_TYPE,
            object_id=_OBJECT_ID,
            result=AuditResult.FAILURE,
            reason=reason,
            occurred_at=occurred_at,
        )
        self._audit_repository.append(event)
