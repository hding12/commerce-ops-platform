"""渠道账户配置 Application 服务（S7 渠道账户配置；V2 12.1 / 16.4）。

定位与边界（本模块 docstring 即契约）：

- 在已冻结 S6-01 账号合同（``channel.accounts.ChannelAccount``）之上，为 CLI /
  Web 提供**创建/更新渠道账号配置**的唯一 Application 写入口。此前只有
  ``ChannelQueryService`` 的 ``list_accounts``/``get_account`` 只读面，账号
  配置没有 Application 写方法，渠道无法接入。
- 统一写纪律（与 ``ChannelCommandService`` 一致，不复制任何领域规则）：

  1. 请求/上下文类型 fail-closed（非 ``ExecutionContext`` → 稳定
     ``InvalidArgumentError``）；
  2. Capability：账号配置是 Admin 面（``Capability.ADMIN``；V2 12.1「Admin 在
     Browser 编辑账号默认发布配置」），缺失 → 稳定 ``PermissionDeniedError``；
  3. **注入维护只读门禁**：在**任何 Repository IO 之前**实时调用
     ``require_write_allowed(context, channel.account.write)``——维护只读期间
     一律拒绝（本 operation token 不在维护 allowlist 内）；
  4. 字段校验：渠道 token / 账号键 / 展示名 / ``credential_ref``（只接受不透明
     引用，绝不接受/回显 secret）/ 状态 / 按渠道 ``config_profile`` 明确校验；
  5. **恰一次**原子提交：账号行写入（创建或受控更新同身份账号）。

- **审计与账号同事务（注入审计时）**：注入 ``AuditEventRepository`` 时，账号行与
  成功审计经 ``store.upsert_account_with_audit`` 在**同一数据库事务**内提交或
  整体回滚——审计追加失败绝不会留下「配置已改但调用失败」的半状态。审计 event
  id 由 ``event_id_factory`` **每次真实变化**独立生成（缺省 ``chacc-<uuid4>``），
  因此 ``A→B→A`` 的每次真实变化都各自留痕；**重复无变化不追加**（服务在任何存储
  IO 前判定 no-change 并直接返回）。注入审计时要求 store 满足原子复合写 Port
  （``ChannelAccountAuditStore``），否则构造期 fail-closed。
- **幂等**：同一账号键 + 同内容重放返回既有账号（``created=False``、
  ``changed=False``），不产生重复账号、不重复写库；内容漂移 → 受控更新；
  **渠道身份不可改写**（channel mismatch → 稳定 ``ConflictError``），
  ``channel_account_key`` 是账号主键，改名即新建账号（不覆盖历史身份）。
- **状态语义**：``status=None`` 表示**不改变现有状态**（已停用账号不会被静默
  重新启用）；仅新建账号缺省 ``enabled``；显式 ``enabled``/``disabled`` 才切换。
- **凭证纪律**：``credential_ref`` 只经 ``validate_credential_ref`` 校验为单路径
  组件 token（与 ``CredentialStore`` 同规则）；真实 secret 只经既有 ``credential``
  CLI 写入 ``CredentialStore``，本服务与公开输出**永不**承载密码/token 值。
- 只依赖既有 ``application.contracts`` / ``application.audit`` / 本包纯合同与
  ``services`` 的窄 Protocol；**不导入** SQLite / Files / Web / CLI / Worker / AI /
  渠道 Adapter / 锁 / 路径 / 环境变量，构造零 IO。

本模块导出：维护门禁 operation token ``CHANNEL_ACCOUNT_WRITE_OPERATION``；窄存储
Port ``ChannelAccountStore`` / ``ChannelAccountAuditStore``；event id 工厂
``default_account_event_id``；结果 DTO ``ChannelAccountUpsertResult``；
``ChannelAccountManagementService``。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Protocol, runtime_checkable
from uuid import uuid4

from commerce_ops.application.audit import AuditEvent, AuditEventRepository, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ConflictError,
    ExecutionContext,
    InvalidStateError,
    PermissionDeniedError,
)
from commerce_ops.application.contracts.dto import utc_now

from ._common import _invalid, clean_identity_token, clean_required_free_text
from .accounts import (
    ChannelAccount,
    ChannelAccountStatus,
    parse_channel,
    parse_channel_account_status,
    validate_account_config_profile,
    validate_credential_ref,
)
from .services import ChannelWriteGate

__all__ = [
    "CHANNEL_ACCOUNT_WRITE_OPERATION",
    "ChannelAccountStore",
    "ChannelAccountAuditStore",
    "ChannelAccountUpsertResult",
    "ChannelAccountManagementService",
    "default_account_event_id",
]


#: 渠道账号配置全部写命令共用的维护门禁 operation token（**不在**维护只读
#: allowlist 内；维护期间一律被门禁拒绝）。
CHANNEL_ACCOUNT_WRITE_OPERATION: Final[str] = "channel.account.write"

#: 成功审计的固定 action / object_type（machine token；新增须 Codex 审核）。
_ACTION_ACCOUNT_UPSERT: Final[str] = "channel.account.upsert"
_OBJECT_TYPE_ACCOUNT: Final[str] = "channel.account"

_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
_REASON_ADMIN_REQUIRED: Final[str] = "admin_required"
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
_REASON_STORE_INVALID: Final[str] = "store_invalid"
_REASON_ACCOUNT_CHANNEL_IMMUTABLE: Final[str] = "account_channel_immutable"

_MSG_CONTEXT_TYPE: Final[str] = "context must be an ExecutionContext"
_MSG_ADMIN_REQUIRED: Final[str] = "actor lacks the admin capability"
_MSG_DEPENDENCY_INVALID: Final[str] = "a channel account service requires a conforming dependency"


def default_account_event_id() -> str:
    """缺省审计 event id 工厂：``chacc-<uuid4 hex>``（每次真实变化独立生成）。

    审计事件 id **不**由账号内容派生：内容哈希会让 ``A→B→A`` 的第二次变化复用
    首次事件 id 而漏记操作。这里每次真实变化都取新的独立 id；「重复无变化不追加」
    由服务在判定 no-change 后直接返回保证（不依赖 id 去重）。
    """
    return f"chacc-{uuid4().hex}"


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 ``InvalidStateError``（依赖返回类型/归属违约；只含固定 field+reason）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _require_dependency(value: object, protocol: type[Protocol], field: str) -> None:
    """构造期注入类型校验（runtime_checkable Protocol；稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(field, _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)


# ---------------------------------------------------------------------------
# 窄存储 Port（只含账号面；真实 ``ChannelStore`` 天然满足）
# ---------------------------------------------------------------------------


@runtime_checkable
class ChannelAccountStore(Protocol):
    """渠道账号的窄 Repository Port（只读列表/单读 + 幂等 upsert）。

    真实实现 = ``infrastructure.sqlite.SQLiteChannelStore``（其 ``list_accounts``
    / ``get_account`` / ``save_account`` 语义见 ``services.ChannelStore``）：
    ``save_account`` 同账号键同内容幂等、内容漂移为受控更新、身份/渠道/创建时间
    不可改写、行不可删除。本 Port 只声明账号面，便于 Web/CLI 组合注入与测试替身，
    不改变已冻结的 ``ChannelStore`` 合同。
    """

    def list_accounts(self) -> Sequence[ChannelAccount]:
        """全部渠道账号（确定性排序）。"""

    def get_account(self, channel_account_key: str) -> ChannelAccount | None:
        """按 channel_account_key 精确返回账号；不存在返回 None。"""

    def save_account(self, account: ChannelAccount) -> None:
        """创建/更新账号（同身份同内容幂等；身份漂移稳定冲突）。"""


@runtime_checkable
class ChannelAccountAuditStore(Protocol):
    """账号行 + 审计**同一事务**原子复合写 Port（注入审计时必需）。

    真实实现 = ``infrastructure.sqlite.SQLiteChannelStore.upsert_account_with_audit``：
    在单个 ``BEGIN IMMEDIATE`` 事务内完成账号行 upsert 与审计追加，任一失败整体
    回滚；``previous`` 为调用方读取到的当前行（None = 期望不存在）作乐观 CAS
    锚点；无内容变化时不写库、不追加审计。返回 ``(持久化账号, created)``。
    """

    def upsert_account_with_audit(
        self,
        previous: ChannelAccount | None,
        current: ChannelAccount,
        event: AuditEvent,
    ) -> tuple[ChannelAccount, bool]: ...


# ---------------------------------------------------------------------------
# 结果 DTO
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, repr=False)
class ChannelAccountUpsertResult:
    """账号 upsert 结果（不可变）：持久化后的账号 + 本次是否为创建/有变化。

    ``created=True`` 表示本次调用前账号不存在；``changed=True`` 表示本次调用
    实际写入（创建或有内容变化）。同配置重放（``created=False, changed=False``）
    不写库、不产生重复账号。公开输出 = ``account.to_public()`` + 两个布尔标记；
    ``credential_ref`` 只是不透明引用，绝不承载 secret。
    """

    account: ChannelAccount
    created: bool
    changed: bool

    def __post_init__(self) -> None:
        if not isinstance(self.account, ChannelAccount):
            raise _invalid("account", _REASON_STORE_INVALID, "result requires a ChannelAccount")
        if not isinstance(self.created, bool) or not isinstance(self.changed, bool):
            raise _invalid("created", _REASON_STORE_INVALID, "result flags must be bool")

    def to_public(self) -> dict[str, Any]:
        payload = self.account.to_public()
        payload["created"] = self.created
        payload["changed"] = self.changed
        return payload

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<redacted>)"


# ---------------------------------------------------------------------------
# Application 服务
# ---------------------------------------------------------------------------


class ChannelAccountManagementService:
    """渠道账号配置写服务（``Capability.ADMIN``；维护只读门禁；幂等 upsert）。

    依赖（全部构造期窄校验）：``store``（``ChannelAccountStore``；注入审计时还必须
    满足 ``ChannelAccountAuditStore`` 原子复合写）、``write_gate``
    （``services.ChannelWriteGate``；每次写在任何 IO 前实时判定）、可选
    ``audit_repository``（``AuditEventRepository``）、可选 ``clock``（tz-aware 时钟；
    缺省既有 ``utc_now``）与可选 ``event_id_factory``（缺省
    ``default_account_event_id``，每次真实变化独立 id）。构造零 IO、零环境/文件/
    网络副作用。
    """

    __slots__ = ("_store", "_write_gate", "_audit", "_clock", "_event_id_factory")

    def __init__(
        self,
        *,
        store: ChannelAccountStore,
        write_gate: ChannelWriteGate,
        audit_repository: AuditEventRepository | None = None,
        clock: Callable[[], datetime] | None = None,
        event_id_factory: Callable[[], str] | None = None,
    ) -> None:
        _require_dependency(store, ChannelAccountStore, "store")
        _require_dependency(write_gate, ChannelWriteGate, "write_gate")
        if audit_repository is not None:
            if not isinstance(audit_repository, AuditEventRepository):
                raise _invalid(
                    "audit_repository", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID
                )
            if not isinstance(store, ChannelAccountAuditStore):
                raise _invalid(
                    "store", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID
                )
        if clock is not None and not callable(clock):
            raise _invalid("clock", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
        if event_id_factory is not None and not callable(event_id_factory):
            raise _invalid(
                "event_id_factory", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID
            )
        self._store = store
        self._write_gate = write_gate
        self._audit = audit_repository
        self._clock = clock
        self._event_id_factory = (
            event_id_factory if event_id_factory is not None else default_account_event_id
        )

    # ------------------------------------------------------------ 前置校验

    def _require_admin(self, context: object) -> ExecutionContext:
        """固定前置：类型 → Admin Capability → 维护只读门禁（任何 IO 前）。"""
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        if not context.has_capability(Capability.ADMIN):
            raise PermissionDeniedError(
                _MSG_ADMIN_REQUIRED,
                details={
                    "reason": _REASON_ADMIN_REQUIRED,
                    "capability": Capability.ADMIN.value,
                },
            )
        self._write_gate.require_write_allowed(context, CHANNEL_ACCOUNT_WRITE_OPERATION)
        return context

    def _now(self) -> datetime:
        value = self._clock() if self._clock is not None else utc_now()
        if not isinstance(value, datetime):
            raise _invalid("clock", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID)
        return value

    # ------------------------------------------------------------ upsert

    def upsert_account(
        self,
        context: object,
        *,
        channel: object,
        channel_account_key: object,
        display_name: object,
        credential_ref: object,
        status: object | None = None,
        config_profile: object | None = None,
    ) -> ChannelAccountUpsertResult:
        """创建/更新一个渠道账号配置（Admin；维护只读期间拒绝）。

        - ``channel`` 必须是 ``mercado_libre``/``paris``；``channel_account_key``
          是账号主键（改名即新建账号，不覆盖历史身份）；已存在账号的 ``channel``
          **不可改写**（漂移 → 稳定 ``ConflictError``）。
        - ``credential_ref`` 只接受与 ``CredentialStore`` 同规则的不透明引用；
          真实的密码/token 只经既有 ``credential`` CLI 维护，本方法不接收。
        - ``status=None`` **保留**既有账号状态（新建缺省 ``enabled``），不会把已
          停用账号静默重新启用；显式传入才切换。
        - ``config_profile`` 缺省时：已存在账号保留既有配置；新账号按渠道必填键
          校验（Mercado 需 ``listing_type_id``；Paris 需 ``public_base_url``）。
          显式提供时**整体替换**并按渠道严格校验。
        - 返回值区分创建/更新/幂等重放（``created``/``changed``）；同配置重放不
          重复写库、不追加审计。注入审计时账号行与成功审计**同一事务**提交。
        """
        self._require_admin(context)
        parsed_channel = parse_channel(channel)
        key = clean_identity_token(channel_account_key, field="channel_account_key")
        name = clean_required_free_text(display_name, field="display_name")
        ref = validate_credential_ref(credential_ref)
        existing = self._load_existing(key)
        if existing is not None and existing.channel is not parsed_channel:
            raise ConflictError(
                "the channel account identity cannot be changed",
                details={
                    "field": "channel",
                    "reason": _REASON_ACCOUNT_CHANNEL_IMMUTABLE,
                },
            )
        # status=None：保留现状（新建缺省 enabled）——绝不静默重新启用已停用账号。
        resolved_status = (
            parse_channel_account_status(status)
            if status is not None
            else (
                existing.status
                if existing is not None
                else ChannelAccountStatus.ENABLED
            )
        )
        resolved_config = (
            config_profile
            if config_profile is not None
            else (dict(existing.config_profile or {}) if existing is not None else None)
        )
        normalized_config = validate_account_config_profile(parsed_channel, resolved_config)
        created_at = existing.created_at if existing is not None else self._now()
        candidate = ChannelAccount(
            channel=parsed_channel,
            channel_account_key=key,
            display_name=name,
            credential_ref=ref,
            status=resolved_status,
            config_profile=normalized_config,
            created_at=created_at,
        )
        if existing is not None and existing == candidate:
            # 幂等重放：重复无变化不写库、不追加审计。
            return ChannelAccountUpsertResult(account=existing, created=False, changed=False)
        created = existing is None
        if self._audit is not None:
            event = self._build_event(context, candidate, created=created)
            persisted, created = self._store.upsert_account_with_audit(
                existing, candidate, event
            )
            if not isinstance(persisted, ChannelAccount) or persisted != candidate:
                raise _state(
                    "store", _REASON_STORE_INVALID,
                    "the store did not persist the channel account",
                )
        else:
            self._store.save_account(candidate)
            persisted = self._load_existing(key)
            if persisted is None or persisted != candidate:
                raise _state(
                    "store", _REASON_STORE_INVALID,
                    "the store did not persist the channel account",
                )
        return ChannelAccountUpsertResult(account=persisted, created=created, changed=True)

    # ------------------------------------------------------------ 内部读取/审计

    def _load_existing(self, channel_account_key: str) -> ChannelAccount | None:
        account = self._store.get_account(channel_account_key)
        if account is None:
            return None
        if not isinstance(account, ChannelAccount):
            raise _state(
                "store", _REASON_STORE_INVALID, "the store returned an invalid account row"
            )
        return account

    def _build_event(
        self, context: ExecutionContext, account: ChannelAccount, *, created: bool
    ) -> AuditEvent:
        """构造成功审计事件（event id 每次真实变化独立生成，不回显 secret）。"""
        event_id = self._event_id_factory()
        if not isinstance(event_id, str) or not event_id.strip():
            raise _invalid(
                "event_id_factory", _REASON_DEPENDENCY_INVALID, _MSG_DEPENDENCY_INVALID
            )
        return AuditEvent.from_context(
            context,
            event_id=event_id,
            action=_ACTION_ACCOUNT_UPSERT,
            object_type=_OBJECT_TYPE_ACCOUNT,
            object_id=account.channel_account_key,
            result=AuditResult.SUCCESS,
            change_summary={
                "channel": account.channel.value,
                "channel_account_key": account.channel_account_key,
                "status": account.status.value,
                "created": created,
            },
            reason="channel account created" if created else "channel account updated",
            occurred_at=self._now(),
        )
