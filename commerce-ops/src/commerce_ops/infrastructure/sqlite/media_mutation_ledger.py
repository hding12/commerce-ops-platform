"""``media_mutations`` 终态幂等台账原语（S4-02F2，migration 10）。

供后续 Hero/Gallery 提交器共用的**严格事务内 ledger 原语**，只在本模块定义
不可变请求身份/终态记录 DTO 与最小 ledger 对象；本模块不实现 Hero/Gallery
业务 submitter、Audit 或 API composition，也不修改 schema、Application 合同或
既有 Repository。

设计要点（与 migration 10 ``media_mutations`` DDL 逐项一致）：

- **不可变请求身份**（``MediaMutationIdentity``，frozen slots）：完整携带
  mutation_id / operation / action / idempotency_key / request_fingerprint /
  actor / source / request_id / triggered_by / product_key / object_id。
  从显式字段或 ``ExecutionContext``（``from_context``）构造即严格校验：
  operation/action 映射与 migration 10 完全一致（hero mutate = 冻结八动作、
  gallery register = register）；request_fingerprint 必须是小写 64 位十六进制；
  worker 来源必须携带 triggered_by 且 actor 为 ``system:<job_type>``（与
  ExecutionContext 合同一致）；所有身份 token 均为可存储 canonical token
  （非空、无控制字符与 ASCII 空白，与 DDL 文本列 CHECK 一致），因此任何
  构造成功的 identity 都保证可落库，INSERT 不会因 CHECK 意外失败。
  ``request_id`` 是**观测关联**而非幂等语义字段：Web 边缘（SecurityGate）对
  每次 HTTP 请求新生成随机 request_id，同一幂等请求的 Web 重试会携带新值；
  重放判定经 ``same_request_semantics`` 显式忽略 request_id 差异（ledger 保存
  并返回首次请求的 request_id，不覆盖、不追加新行）。
- **终态记录**（``MediaMutationRecord``，frozen slots）：完整 identity +
  终态 ``MutationStatus``（仅 COMPLETED/NEEDS_REVIEW）+ needs_review_reason +
  **显式必填**的 aware UTC occurred_at；原因与状态严格配对（与
  MutationJournalRecord 同语义）。ledger **不读取时钟**：occurred_at 不接受
  None、没有隐式默认，构造时不调用任何时钟/now 函数；缺失/None/naive 一律
  稳定拒绝。记录不含 bytes、路径、basename、Product/Revision 正文、凭证、
  异常或任意结果正文（DDL 不存这些内容）。
- **repr 一律脱敏**：DTO 的 ``repr()`` 恒为 ``<redacted>``（沿用既有
  web/内部 DTO 约定），任何公开输出不回显身份 token / 存储值。
- **transaction-only 写入原语**（``resolve_locked`` / ``insert_locked``）：
  只接受调用方连接（必须已处于**显式事务**，``conn.in_transaction`` 为真），
  方法自身**不得** begin/commit/rollback/close；调用方以
  ``SQLiteDatabase.transaction``（``BEGIN IMMEDIATE``）持有写锁。正常路径为
  「resolve → 业务写入 → insert」同一事务：``BEGIN IMMEDIATE`` 使并发写者
  在 BEGIN 处排队，resolve 之后到 insert 之间不存在其它 ledger 写者插队的
  并发窗口，因此约束冲突在正常路径下**不会**发生；``IntegrityError`` 后同一
  事务状态不可继续可靠查询，insert 把一切约束冲突统一映射为稳定
  ``IdempotencyConflictError``（不解析 SQLite 错误正文、不做错误后查询、不回显
  SQL/路径/动态值）。相同记录的**重放只能由 ``resolve_locked`` 返回**，把相同
  记录再次 insert 不是重放而是防御性稳定冲突。
- **双索引幂等判定**（``resolve_locked``，判定顺序固定）：先按
  ``(operation, idempotency_key)``（表级 UNIQUE 索引）查找——找到且解码后
  与候选 identity 满足同一幂等请求语义（``same_request_semantics``：除
  request_id 外逐字段一致）即返回既有终态（重放；保留首次存储的 request_id，
  不覆盖、不追加新行）；找到但任一其余身份/fingerprint 字段不同即抛
  ``IdempotencyConflictError``（键被别的请求占用）。其次按 ``mutation_id``
  （主键）查找——被其它 operation/key/请求占用即抛
  ``IdempotencyConflictError``。两者都不存在返回 None。判定全程只做确定性
  存在性探测与严格解码，不解析 SQLite 错误正文。
- **读回严格核验**：所有读路径逐列核验类型 / canonical token / operation-action
  映射 / 状态-原因配对 / worker 规则 / 定宽 UTC 时间与 DDL 语义；损坏/篡改行
  一律 fail-closed 为固定 ``ConfigurationError``（reason
  ``corrupt_stored_record``），公开 message/details/repr 不回显存储值或底层
  异常。只读 ``get_by_mutation_id`` / ``get_by_idempotency`` 不创建事务、不写入。
- 存储时间一律经 ``_time`` 定宽 UTC 文本编解码；本模块不读时钟、不读环境变量、
  不自判授权或运行模式；只消费注入的 ``SQLiteDatabase``（与既有 Repository 一致）。

本模块只使用标准库 ``sqlite3`` 与既有 Application 合同（``contracts.context`` /
``contracts.dto`` / ``contracts.errors`` / ``contracts.mutations``）及
``_time`` / ``database``；不修改 migration、SQLiteDatabase 或任何 Application
合同。
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from commerce_ops.application.contracts.context import ExecutionContext, Source
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
)
from commerce_ops.application.contracts.mutations import MutationStatus

from ._time import decode_datetime, encode_datetime
from .database import SQLiteDatabase

__all__ = [
    "HERO_MUTATE_OPERATION",
    "GALLERY_REGISTER_OPERATION",
    "MediaMutationIdentity",
    "MediaMutationRecord",
    "SQLiteMediaMutationLedger",
]

#: 媒体写操作 token（与 migration 10 CHECK 严格一致）。
HERO_MUTATE_OPERATION = "media.hero.mutate"
GALLERY_REGISTER_OPERATION = "media.gallery.register"

#: operation -> 允许的 action 冻结映射（migration 10 的 operation/action CHECK）。
_ACTIONS_BY_OPERATION: dict[str, frozenset[str]] = {
    HERO_MUTATE_OPERATION: frozenset(
        {
            "create_draft",
            "clone_draft",
            "rename_draft",
            "set_binding",
            "set_group_binding",
            "remove_group_binding",
            "remove_binding",
            "promote",
            "archive",
            "delete_draft",
        }
    ),
    GALLERY_REGISTER_OPERATION: frozenset({"register"}),
}

#: 请求规范指纹：小写 64 位十六进制（DDL request_fingerprint CHECK）。
_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")

#: worker actor 形如 ``system:<job_type>``（与 ExecutionContext 合同一致）。
_JOB_TYPE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

#: 终态状态文本 -> 枚举（ledger 只存终态；DDL status CHECK 已限两值）。
_STATUS_BY_TEXT = {
    MutationStatus.COMPLETED.value: MutationStatus.COMPLETED,
    MutationStatus.NEEDS_REVIEW.value: MutationStatus.NEEDS_REVIEW,
}

_MAX_REASON_LENGTH = 2000
_FREE_TEXT_ALLOWED_CONTROL = frozenset("\t\n\r")

#: 读取列（显式列清单，严格解码；不含 SELECT *）。
_LEDGER_SELECT = (
    "SELECT mutation_id, operation, action, idempotency_key,"
    " request_fingerprint, actor, source, request_id, triggered_by,"
    " product_key, object_id, status, needs_review_reason, occurred_at"
    " FROM media_mutations"
)

_LEDGER_INSERT = (
    "INSERT INTO media_mutations (mutation_id, operation, action,"
    " idempotency_key, request_fingerprint, actor, source, request_id,"
    " triggered_by, product_key, object_id, status, needs_review_reason,"
    " occurred_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


# ---------------------------------------------------------------- 稳定错误


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _invalid_state(field: str, reason: str, message: str) -> InvalidStateError:
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _schema_not_initialized() -> ConfigurationError:
    """数据库未迁移（media_mutations 缺失）：固定 ConfigurationError。"""
    return ConfigurationError(
        "database schema is not initialized; run migrate() first",
        details={"reason": "schema_not_initialized"},
    )


def _storage_error() -> ConfigurationError:
    """存储层故障（sqlite3 非冲突错误）：固定 ConfigurationError。"""
    return ConfigurationError(
        "media mutation ledger storage is not available",
        details={"reason": "storage_failure"},
    )


def _corrupt_record() -> ConfigurationError:
    """存储行损坏/篡改：固定 ConfigurationError，不回显行值。"""
    return ConfigurationError(
        "a stored media mutation ledger record is corrupt",
        details={"reason": "corrupt_stored_record"},
    )


def _idempotency_key_conflict() -> IdempotencyConflictError:
    """同 (operation, idempotency_key) 被不同请求占用：稳定幂等冲突。"""
    return IdempotencyConflictError(
        "this idempotency key was already recorded by a different"
        " media mutation request",
        details={"reason": "idempotency_key_conflict"},
    )


def _mutation_id_conflict() -> IdempotencyConflictError:
    """mutation_id 被其它 operation/key/请求占用：稳定幂等冲突。"""
    return IdempotencyConflictError(
        "this mutation id was already recorded by a different"
        " media mutation request",
        details={"reason": "mutation_id_conflict"},
    )


def _insert_conflict() -> IdempotencyConflictError:
    """INSERT 约束冲突（防御路径）：稳定幂等冲突，不做错误后查询。

    正常路径依赖 BEGIN IMMEDIATE + resolve_locked 关闭并发窗口，不应走到这里；
    一旦走到（重复 insert 或绕过 resolve 直插），在 IntegrityError 后同一事务
    状态不可继续可靠查询，因此统一映射为稳定冲突而不分类探测。
    """
    return IdempotencyConflictError(
        "a conflicting terminal media mutation row is already recorded;"
        " replay must be detected with resolve_locked",
        details={"reason": "ledger_insert_conflict"},
    )


def _require_transaction(conn: sqlite3.Connection) -> None:
    """transaction-only 方法门禁：调用方连接必须处于显式事务。"""
    if not conn.in_transaction:
        raise InvalidStateError(
            "media mutation ledger operations require an active explicit"
            " transaction on the connection",
            details={"reason": "requires_transaction"},
        )


def _require_schema(conn: sqlite3.Connection) -> None:
    """读写前确认数据库已完成迁移（避免向未迁移库泄漏 'no such table' 细节）。"""
    row = conn.execute(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        " AND name IN ('media_mutations', 'schema_migrations')"
    ).fetchone()
    if int(row[0]) != 2:
        raise _schema_not_initialized()


# ---------------------------------------------------------------- token 清洗


def _has_forbidden_token_char(value: str) -> bool:
    """DDL 文本列 CHECK 语义：拒绝 ASCII 空白（含空格 char 32）与控制字符。"""
    return any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in value)


def _clean_required_token(value: object, *, field: str) -> str:
    """必填身份 token：非空、无首尾空白、无 ASCII 空白/控制字符（可存储
    canonical token；与 DDL 文本列 CHECK 一致，不静默 strip 归一）。"""
    if not isinstance(value, str):
        raise _invalid(field, "invalid_type", f"{field} must be a string")
    if not value.strip():
        raise _invalid(field, "empty", f"{field} must not be empty")
    if value != value.strip():
        raise _invalid(
            field,
            "invalid_token",
            f"{field} must not have leading or trailing whitespace",
        )
    if _has_forbidden_token_char(value):
        raise _invalid(
            field,
            "invalid_token",
            f"{field} must not contain control characters or ASCII whitespace",
        )
    return value


def _clean_optional_token(value: object, *, field: str) -> str | None:
    """可选身份 token：None 原样返回；否则按必填规则清洗。"""
    if value is None:
        return None
    return _clean_required_token(value, field=field)


def _clean_reason(value: object) -> str | None:
    """可选原因自由文本：允许换行；空值归一为 None；限制长度。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid(
            "needs_review_reason", "invalid_type",
            "needs_review_reason must be a string",
        )
    cleaned = value.strip()
    if not cleaned:
        return None
    if any(
        (ord(ch) < 0x20 or ord(ch) == 0x7F)
        and ch not in _FREE_TEXT_ALLOWED_CONTROL
        for ch in cleaned
    ):
        raise _invalid(
            "needs_review_reason", "invalid_reason",
            "needs_review_reason must not contain control characters",
        )
    if len(cleaned) > _MAX_REASON_LENGTH:
        raise _invalid(
            "needs_review_reason", "too_long",
            "needs_review_reason is too long",
        )
    return cleaned


def _clean_query_token(value: object, *, field: str) -> str:
    """查询/引用 token：非空、拒绝控制字符（strip 后返回，与既有 Repository
    读取键约定一致）；错误不回显输入值。"""
    if not isinstance(value, str):
        raise _invalid(field, "invalid_type", f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        raise _invalid(field, "empty", f"{field} must not be empty")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in stripped):
        raise _invalid(
            field, "control_characters",
            f"{field} must not contain control characters",
        )
    return stripped


def _clean_query_operation(value: object) -> str:
    """查询用 operation：必须是冻结的媒体写 operation token。"""
    operation = _clean_query_token(value, field="operation")
    if operation not in _ACTIONS_BY_OPERATION:
        raise _invalid(
            "operation", "unsupported_operation",
            "operation is not a supported media mutation operation",
        )
    return operation


def _normalize_source(value: object) -> str:
    """source：接受 Source 成员或 canonical token，归一为稳定文本值。

    文本必须是可存储 canonical token（无首尾空白/ASCII 空白/控制字符），否则
    按非法 source fail-closed（不静默 strip 归一）。"""
    if isinstance(value, Source):
        return value.value
    if not isinstance(value, str):
        raise _invalid("source", "invalid_type", "source must be a source token")
    if not value.strip() or value != value.strip() or _has_forbidden_token_char(value):
        raise _invalid(
            "source", "invalid_source",
            "source must be one of the supported execution sources",
        )
    if value not in {member.value for member in Source}:
        raise _invalid(
            "source", "invalid_source",
            "source must be one of the supported execution sources",
        )
    return value


def _is_valid_worker_actor(actor: str) -> bool:
    """worker actor 形如 ``system:<job_type>``，job_type 为合法 token。"""
    prefix = "system:"
    if not actor.startswith(prefix):
        return False
    return _JOB_TYPE_RE.fullmatch(actor[len(prefix):]) is not None


# ---------------------------------------------------------------- DTO


def _redacted_repr(value: object) -> str:
    """统一脱敏 repr：不回显任何字段值（沿用既有内部 DTO 约定）。"""
    return f"{type(value).__name__}(<redacted>)"


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class MediaMutationIdentity:
    """一条媒体写 mutation 的**不可变请求身份**（构造即严格校验）。

    字段与 migration 10 ``media_mutations`` 身份列一一对应；任何字段都保证为
    可存储 canonical token（不依赖后续 INSERT 的 DB CHECK 兜底）。可从显式字段
    或 ``ExecutionContext``（``from_context``，审计字段取自 context）构造。
    ``==`` 为 dataclass 逐字段全等（含 request_id，用于不可变值比较）；幂等
    重放判定不依赖全等，使用 ``same_request_semantics``（显式忽略 request_id
    差异；见该方法）。
    """

    mutation_id: str
    operation: str
    action: str
    idempotency_key: str
    request_fingerprint: str
    actor: str
    source: str
    request_id: str | None = None
    triggered_by: str | None = None
    product_key: str
    object_id: str

    def __post_init__(self) -> None:
        # kw_only 使字段顺序与 DDL 身份列顺序一致（request_id/triggered_by 可空
        # 默认位不影响其后必填字段）。
        mutation_id = _clean_required_token(self.mutation_id, field="mutation_id")
        operation = _clean_required_token(self.operation, field="operation")
        action = _clean_required_token(self.action, field="action")
        idempotency_key = _clean_required_token(
            self.idempotency_key, field="idempotency_key"
        )
        request_fingerprint = _clean_required_token(
            self.request_fingerprint, field="request_fingerprint"
        )
        actor = _clean_required_token(self.actor, field="actor")
        source = _normalize_source(self.source)
        request_id = _clean_optional_token(self.request_id, field="request_id")
        triggered_by = _clean_optional_token(self.triggered_by, field="triggered_by")
        product_key = _clean_required_token(self.product_key, field="product_key")
        object_id = _clean_required_token(self.object_id, field="object_id")
        if operation not in _ACTIONS_BY_OPERATION:
            raise _invalid(
                "operation", "unsupported_operation",
                "operation is not a supported media mutation operation",
            )
        if action not in _ACTIONS_BY_OPERATION[operation]:
            raise _invalid(
                "action", "action_operation_mismatch",
                "action is not valid for this media mutation operation",
            )
        if _FINGERPRINT_RE.fullmatch(request_fingerprint) is None:
            raise _invalid(
                "request_fingerprint", "invalid_fingerprint",
                "request fingerprint must be 64 lowercase hex characters",
            )
        if source == Source.WORKER.value:
            if not _is_valid_worker_actor(actor):
                raise _invalid(
                    "actor", "invalid_worker_actor",
                    "a worker media mutation actor must be 'system:<job_type>'",
                )
            if triggered_by is None:
                raise _invalid(
                    "triggered_by", "missing",
                    "worker media mutations require triggered_by",
                )
        object.__setattr__(self, "mutation_id", mutation_id)
        object.__setattr__(self, "operation", operation)
        object.__setattr__(self, "action", action)
        object.__setattr__(self, "idempotency_key", idempotency_key)
        object.__setattr__(self, "request_fingerprint", request_fingerprint)
        object.__setattr__(self, "actor", actor)
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "request_id", request_id)
        object.__setattr__(self, "triggered_by", triggered_by)
        object.__setattr__(self, "product_key", product_key)
        object.__setattr__(self, "object_id", object_id)

    @classmethod
    def from_context(
        cls,
        context: ExecutionContext,
        *,
        mutation_id: object,
        operation: object,
        action: object,
        request_fingerprint: object,
        product_key: object,
        object_id: object,
    ) -> "MediaMutationIdentity":
        """从 ``ExecutionContext`` 构造：审计字段（actor/source/request_id/
        idempotency_key/triggered_by）取自 context，其余身份字段显式给出。

        媒体写栈的幂等键为必填：context 未携带 idempotency_key 时 fail-closed。
        """
        if not isinstance(context, ExecutionContext):
            raise _invalid(
                "context", "invalid_type",
                "context must be an ExecutionContext",
            )
        if context.idempotency_key is None:
            raise _invalid(
                "idempotency_key", "missing",
                "media mutation ledger identities require an idempotency key"
                " on the execution context",
            )
        return cls(
            mutation_id=mutation_id,
            operation=operation,
            action=action,
            idempotency_key=context.idempotency_key,
            request_fingerprint=request_fingerprint,
            actor=context.actor,
            source=context.source,
            request_id=context.request_id,
            triggered_by=context.triggered_by,
            product_key=product_key,
            object_id=object_id,
        )

    def same_request_semantics(self, other: object) -> bool:
        """与另一身份是否代表**同一幂等请求**（重放判定语义，非 dataclass 全等）。

        ``request_id`` 是 Web 边缘（SecurityGate）为每次 HTTP 请求新生成的随机
        **观测关联**值，不属于请求的幂等语义内容：同一
        ``(operation, idempotency_key)`` 的 Web 重试携带新的 request_id，因此
        判定忽略双方 request_id 差异。其余身份/fingerprint 字段（mutation_id /
        operation / action / idempotency_key / request_fingerprint / actor /
        source / triggered_by / product_key / object_id）任一不同即代表不同请求
        ——不同 actor/source/triggered_by 不会因 request_id 放宽而重放。本方法
        只服务幂等重放语义；含 request_id 的严格值比较仍由 dataclass 全等
        （``==``）承担。
        """
        if not isinstance(other, MediaMutationIdentity):
            return False
        return (
            self.mutation_id == other.mutation_id
            and self.operation == other.operation
            and self.action == other.action
            and self.idempotency_key == other.idempotency_key
            and self.request_fingerprint == other.request_fingerprint
            and self.actor == other.actor
            and self.source == other.source
            and self.triggered_by == other.triggered_by
            and self.product_key == other.product_key
            and self.object_id == other.object_id
        )

    def __repr__(self) -> str:
        return _redacted_repr(self)


@dataclass(frozen=True, slots=True, repr=False, kw_only=True)
class MediaMutationRecord:
    """一条媒体写 mutation 的**终态台账记录**（不可变；构造即校验配对）。

    含完整 ``MediaMutationIdentity``、终态 ``MutationStatus``（仅 COMPLETED /
    NEEDS_REVIEW）、与状态配对的 needs_review_reason，以及**显式必填**的 aware
    UTC occurred_at。ledger 不读取时钟：occurred_at 不接受 None、无隐式默认，
    缺失/None/naive 一律稳定拒绝。不含 bytes、路径、basename、Product/Revision
    正文、凭证、异常或任意结果正文。
    """

    identity: MediaMutationIdentity
    status: MutationStatus
    needs_review_reason: str | None = None
    occurred_at: datetime

    def __post_init__(self) -> None:
        # kw_only 使字段顺序与 DDL 身份列顺序一致（needs_review_reason 可空默认位
        # 不影响其后必填 occurred_at）；occurred_at 显式必填、归一化为 aware UTC，
        # needs_review_reason 清洗后与状态配对；不读取时钟、无隐式时间默认。
        if not isinstance(self.identity, MediaMutationIdentity):
            raise _invalid(
                "identity", "invalid_type",
                "identity must be a MediaMutationIdentity",
            )
        if not isinstance(self.status, MutationStatus):
            raise _invalid(
                "status", "invalid_type", "status must be a MutationStatus member"
            )
        if self.status is MutationStatus.PENDING:
            raise _invalid_state(
                "status", "invalid_status",
                "media mutation ledger records only store terminal statuses",
            )
        if self.occurred_at is None:
            raise _invalid(
                "occurred_at", "missing",
                "media mutation records require an explicit occurred_at",
            )
        occurred_at = _normalize_occurred_at(self.occurred_at)
        reason = _clean_reason(self.needs_review_reason)
        if self.status is MutationStatus.NEEDS_REVIEW and reason is None:
            raise _invalid(
                "needs_review_reason", "missing",
                "a needs_review media mutation record requires a reason",
            )
        if self.status is not MutationStatus.NEEDS_REVIEW and reason is not None:
            raise _invalid_state(
                "needs_review_reason", "invalid_status",
                "needs_review_reason is only allowed for needs_review records",
            )
        object.__setattr__(self, "identity", self.identity)
        object.__setattr__(self, "status", self.status)
        object.__setattr__(self, "needs_review_reason", reason)
        object.__setattr__(self, "occurred_at", occurred_at)

    def __repr__(self) -> str:
        return _redacted_repr(self)


def _normalize_occurred_at(value: object) -> datetime:
    """occurred_at：必须为 timezone-aware datetime，归一化为 UTC。

    naive/非法输入以稳定 ``InvalidArgumentError`` fail-closed（不回显输入值）。"""
    if not isinstance(value, datetime):
        raise _invalid(
            "occurred_at", "invalid_type", "occurred_at must be a datetime"
        )
    if value.tzinfo is None or value.utcoffset() is None:
        raise _invalid(
            "occurred_at", "naive", "occurred_at must be timezone-aware"
        )
    return value.astimezone(timezone.utc)


# ---------------------------------------------------------------- 行解码


def _require_stored_token(value: object) -> str:
    """存储文本 token 列：非空字符串、无首尾空白、无 ASCII 空白/控制字符
    （规范存储值，DDL 语义）；损坏抛 ValueError，由解码方统一转稳定错误。"""
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or _has_forbidden_token_char(value)
    ):
        raise ValueError("non-canonical stored ledger token")
    return value


def _require_stored_optional_token(value: object) -> str | None:
    """可空存储 token 列：NULL 原样返回；非 NULL 必须为规范 token。"""
    if value is None:
        return None
    return _require_stored_token(value)


def _require_stored_reason(value: object) -> str | None:
    """可空存储原因列：NULL 原样返回；非 NULL 必须为规范自由文本。"""
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(
            (ord(ch) < 0x20 or ord(ch) == 0x7F)
            and ch not in _FREE_TEXT_ALLOWED_CONTROL
            for ch in value
        )
    ):
        raise ValueError("non-canonical stored ledger reason")
    return value


def _decode_row(row: sqlite3.Row) -> MediaMutationRecord:
    """把 ``media_mutations`` 行严格解码为 ``MediaMutationRecord``。

    任何损坏/篡改（非规范 token/自由文本、非法 operation/action 映射、非小写
    64 位十六进制指纹、非终态状态文本、状态-原因配对破坏、worker 缺
    triggered_by 或非法 actor、非法 source、非定宽 UTC 时间或语义非法日期）一律
    fail-closed 抛稳定 ``ConfigurationError``（``corrupt_stored_record``），不猜测、
    不静默归一化，公开输出不回显行值或底层异常。
    """
    try:
        mutation_id = _require_stored_token(row["mutation_id"])
        operation = _require_stored_token(row["operation"])
        action = _require_stored_token(row["action"])
        idempotency_key = _require_stored_token(row["idempotency_key"])
        request_fingerprint = _require_stored_token(row["request_fingerprint"])
        actor = _require_stored_token(row["actor"])
        source = _require_stored_token(row["source"])
        request_id = _require_stored_optional_token(row["request_id"])
        triggered_by = _require_stored_optional_token(row["triggered_by"])
        product_key = _require_stored_token(row["product_key"])
        object_id = _require_stored_token(row["object_id"])
        status_text = _require_stored_token(row["status"])
        reason = _require_stored_reason(row["needs_review_reason"])
        occurred_at = decode_datetime(_require_stored_token(row["occurred_at"]))
        if status_text not in _STATUS_BY_TEXT:
            # 只存终态；pending 或未知状态文本一律视为损坏。
            raise ValueError("stored ledger status is not terminal")
        identity = MediaMutationIdentity(
            mutation_id=mutation_id,
            operation=operation,
            action=action,
            idempotency_key=idempotency_key,
            request_fingerprint=request_fingerprint,
            actor=actor,
            source=source,
            request_id=request_id,
            triggered_by=triggered_by,
            product_key=product_key,
            object_id=object_id,
        )
        return MediaMutationRecord(
            identity=identity,
            status=_STATUS_BY_TEXT[status_text],
            needs_review_reason=reason,
            occurred_at=occurred_at,
        )
    except ConfigurationError:
        raise
    except (TypeError, ValueError, InvalidArgumentError, InvalidStateError) as exc:
        raise _corrupt_record() from exc


# ---------------------------------------------------------------- ledger


class SQLiteMediaMutationLedger:
    """``media_mutations`` 终态幂等台账原语（S4-02F2，migration 10）。

    依赖注入：只接收 ``SQLiteDatabase``（调用方显式提供；本类不读取环境变量、
    不解析数据根、不自判授权/运行模式）。事务内写入原语
    ``resolve_locked`` / ``insert_locked`` 要求调用方连接**当前处于显式事务**
    （``SQLiteDatabase.transaction`` 的 ``BEGIN IMMEDIATE``），方法自身不
    begin/commit/rollback/close；只读 ``get_by_mutation_id`` /
    ``get_by_idempotency`` 为无写事务只读查询（各自短连接）。冲突分类一律经
    确定性存在性探测与严格解码（不解析 SQLite 异常正文）；损坏行 fail-closed
    （reason ``corrupt_stored_record``）；公开错误不回显动态值。
    """

    def __init__(self, database: SQLiteDatabase) -> None:
        if not isinstance(database, SQLiteDatabase):
            raise TypeError("database must be a SQLiteDatabase instance")
        self._database = database

    # ------------------------------------------------------------ resolve

    def resolve_locked(
        self, conn: sqlite3.Connection, identity: MediaMutationIdentity
    ) -> MediaMutationRecord | None:
        """显式事务内幂等判定（判定顺序固定，见模块 docstring）。

        - 同 (operation, idempotency_key) 无记录 且 mutation_id 无记录 → None；
        - 同 (operation, idempotency_key) 找到且与候选 identity 满足同一幂等
          请求语义（``same_request_semantics``：仅 request_id 允许不同）→ 返回
          严格解码的既有终态记录（重放；保留首次存储 request_id，不覆盖、不
          追加新行）；
        - 键被占用但身份/fingerprint 不一致 → ``IdempotencyConflictError``；
        - mutation_id 被其它 operation/key/请求占用 → ``IdempotencyConflictError``。
        """
        if not isinstance(identity, MediaMutationIdentity):
            raise _invalid(
                "identity", "invalid_type",
                "identity must be a MediaMutationIdentity",
            )
        _require_transaction(conn)
        try:
            _require_schema(conn)
            row = conn.execute(
                _LEDGER_SELECT + " WHERE operation = ? AND idempotency_key = ?",
                (identity.operation, identity.idempotency_key),
            ).fetchone()
            if row is not None:
                existing = _decode_row(row)
                if existing.identity.same_request_semantics(identity):
                    return existing
                raise _idempotency_key_conflict()
            row = conn.execute(
                _LEDGER_SELECT + " WHERE mutation_id = ?",
                (identity.mutation_id,),
            ).fetchone()
            if row is not None:
                # 占用行先严格解码：损坏/篡改行 fail-closed，不伪装成普通冲突。
                _decode_row(row)
                raise _mutation_id_conflict()
            return None
        except sqlite3.Error as exc:
            raise _storage_error() from exc

    # ------------------------------------------------------------ insert

    def insert_locked(
        self, conn: sqlite3.Connection, record: MediaMutationRecord
    ) -> None:
        """显式事务内插入**一条**已校验终态记录（只增不改的 append-only 行）。

        正常路径依赖调用方在 ``BEGIN IMMEDIATE`` 下先 ``resolve_locked`` 判重，
        本方法后无并发窗口；任何 ``IntegrityError`` 统一映射为稳定
        ``IdempotencyConflictError``（``ledger_insert_conflict``），其余
        sqlite3 故障映射为固定 ``storage_failure`` —— 均不做错误后查询、
        不解析 SQLite 错误正文、不回显 SQL/路径/动态值。相同记录的 insert
        不是重放（重放只能由 ``resolve_locked`` 返回既有记录）。
        """
        if not isinstance(record, MediaMutationRecord):
            raise _invalid(
                "record", "invalid_type",
                "record must be a MediaMutationRecord",
            )
        _require_transaction(conn)
        identity = record.identity
        try:
            _require_schema(conn)
            conn.execute(
                _LEDGER_INSERT,
                (
                    identity.mutation_id,
                    identity.operation,
                    identity.action,
                    identity.idempotency_key,
                    identity.request_fingerprint,
                    identity.actor,
                    identity.source,
                    identity.request_id,
                    identity.triggered_by,
                    identity.product_key,
                    identity.object_id,
                    record.status.value,
                    record.needs_review_reason,
                    encode_datetime(record.occurred_at),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise _insert_conflict() from exc
        except sqlite3.Error as exc:
            raise _storage_error() from exc

    # ------------------------------------------------------------ 只读查询

    def get_by_mutation_id(
        self, mutation_id: object
    ) -> MediaMutationRecord | None:
        """按 ``mutation_id`` 只读查询既有终态记录；不存在返回 None。"""
        cleaned = _clean_query_token(mutation_id, field="mutation_id")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute(
                _LEDGER_SELECT + " WHERE mutation_id = ?", (cleaned,)
            ).fetchone()
            if row is None:
                return None
            return _decode_row(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()

    def get_by_idempotency(
        self, operation: object, idempotency_key: object
    ) -> MediaMutationRecord | None:
        """按 ``(operation, idempotency_key)`` 只读查询；不存在返回 None。"""
        op = _clean_query_operation(operation)
        key = _clean_query_token(idempotency_key, field="idempotency_key")
        conn = self._database.connect()
        try:
            _require_schema(conn)
            row = conn.execute(
                _LEDGER_SELECT + " WHERE operation = ? AND idempotency_key = ?",
                (op, key),
            ).fetchone()
            if row is None:
                return None
            return _decode_row(row)
        except sqlite3.Error as exc:
            raise _storage_error() from exc
        finally:
            conn.close()
