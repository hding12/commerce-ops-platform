"""S7-01 生产用户权威存储合同（Application 侧，migration 14 ``create-user-accounts``）。

本模块冻结平台**用户权威事实**的 Application 侧合同：不可变 ``UserAccount``
DTO 与 ``UserRepository`` 存储 Port。设计约束：

- **只保存非敏感身份事实**：``username``、固定四角色之一、``enabled`` 与创建/更新
  元数据（``created_at``/``created_by``、``updated_at``/``updated_by``，时间统一
  timezone-aware UTC）。**不保存密码、hash、token、密钥或任何凭证**；不提供
  delete 路径（存储实现以 trigger 拒绝 DELETE，username 不可改写）。
- **username 冻结规则（S7-01 权威合同）**：只允许 1–64 个 ASCII 字符
  ``[A-Za-z0-9._-]``（字母/数字/点/下划线/连字符），**首字符允许点/下划线/
  连字符**，**不允许 ``@``/``+``** 及空白/控制字符；模式
  ``^[A-Za-z0-9._-]{1,64}$``。该模式为冻结规则，修改须 Codex 审核。Web 门禁
  （``web.security``）自身的 actor 规则独立冻结；``resolve`` 对不匹配本规则的
  actor 一律按未知处理（返回 None，不抛错）。
- **``resolve(actor)``**：Web ``UserAccessResolver``（只读解析）的存储实现契约——
  只有**存在且 enabled** 的合法用户返回 ``Role``；未知/禁用/非法 actor 一律返回
  ``None``（fail-closed，Web 门禁据此不构造任何能力）；存储行损坏时抛稳定
  ``ConfigurationError``（``corrupt_stored_record``），绝不静默授权、也绝不把
  损坏行静默当作未知用户。
- **写操作（add/update/disable）**：每次调用在**单个存储事务**内原子完成；重复
  add / 不存在用户 / 并发冲突使用既有稳定错误（``ConflictError`` /
  ``NotFoundError``），公开错误不泄漏 SQL、路径或输入值。发生实际字段变化的
  update/disable 若携带的 ``updated_at`` 早于当前存储行的 ``updated_at``，以
  稳定 ``ConflictError``（``stale_updated_at``）拒绝——审计时间不得倒退；
  相等时间按确定性语义处理（实际变化照常写入并保留相同 ``updated_at``，
  无实际变化的幂等 no-op 不写入、不推进元数据）。
- 本模块只用 Python 标准库与已冻结 ``application.contracts``；不导入 SQLite /
  Web / CLI / Worker。存储实现位于 ``infrastructure.sqlite``（S7-01）。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import Role, parse_role
from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601
from commerce_ops.application.contracts.errors import InvalidArgumentError

# username 冻结规则（S7-01 权威合同）：只含 [A-Za-z0-9._-]，首字符允许
# 点/下划线/连字符，不允许 @/+，最长 64（无空白/控制字符）。
_USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
# 身份字段（created_by/updated_by）：拒绝全部控制字符与空白（含 \x20）。
_ACTOR_INVALID_RE = re.compile(r"[\x00-\x20\x7f]")


def is_valid_username(value: object) -> bool:
    """判断给定值是否为合法用户名（冻结规则；只判型，不抛错）。

    非字符串或模式不符一律返回 False（resolve 用：无法构成存储账号的 actor
    直接按未知处理，不抛错、不查询）。
    """
    return isinstance(value, str) and _USERNAME_RE.fullmatch(value) is not None


def clean_username(value: object, *, field: str = "username") -> str:
    """清洗并校验用户名：去除首尾空白后必须匹配冻结规则，返回规范值。

    失败抛 ``InvalidArgumentError``（details 只含字段名与稳定 reason，
    不回显输入值）。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError(
            f"{field} must be a string",
            details={"field": field, "reason": "invalid_type"},
        )
    cleaned = value.strip()
    if _USERNAME_RE.fullmatch(cleaned) is None:
        raise InvalidArgumentError(
            f"{field} does not match the frozen username rule",
            details={"field": field, "reason": "invalid_username"},
        )
    return cleaned


def clean_actor(value: object, *, field: str) -> str:
    """清洗身份字段（created_by/updated_by）：非空、无首尾空白、拒绝控制字符与
    内部空白（与数据库 CHECK 一致，允许 ``system:...`` 形式的自动化身份）。"""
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
    if _ACTOR_INVALID_RE.search(cleaned) is not None:
        raise InvalidArgumentError(
            f"{field} must not contain whitespace or control characters",
            details={"field": field, "reason": "invalid_characters"},
        )
    return cleaned


def require_aware_datetime(value: object, *, field: str) -> datetime:
    """必填 timezone-aware datetime：非 datetime → InvalidArgumentError；naive
    时间（``ensure_aware_datetime`` 抛错）转换为同一稳定错误。"""
    if value is None or not isinstance(value, datetime):
        raise InvalidArgumentError(
            f"{field} must be a datetime",
            details={"field": field, "reason": "not_a_datetime"},
        )
    try:
        return ensure_aware_datetime(value, field=field)
    except (TypeError, ValueError) as exc:
        raise InvalidArgumentError(
            f"{field} must be timezone-aware",
            details={"field": field, "reason": "naive_datetime"},
        ) from exc


@dataclass(frozen=True, slots=True)
class UserAccount:
    """一个平台用户账号的权威事实快照（不可变；构造即校验）。

    只含非敏感身份事实；**不含密码/hash/token/密钥**。``role`` 接受 ``Role``
    成员或角色 token 字符串，构造后规范为 ``Role`` 成员；``username`` 按冻结
    规则清洗；时间为 timezone-aware datetime。``updated_at`` 不得早于
    ``created_at``（新建账号两者通常相同）。
    """

    username: str
    role: object
    enabled: bool
    created_at: datetime
    created_by: str
    updated_at: datetime
    updated_by: str

    def __post_init__(self) -> None:
        username = clean_username(self.username)
        role = parse_role(self.role)
        if not isinstance(self.enabled, bool):
            raise InvalidArgumentError(
                "enabled must be a boolean",
                details={"field": "enabled", "reason": "invalid_type"},
            )
        created_at = require_aware_datetime(self.created_at, field="created_at")
        created_by = clean_actor(self.created_by, field="created_by")
        updated_at = require_aware_datetime(self.updated_at, field="updated_at")
        updated_by = clean_actor(self.updated_by, field="updated_by")
        if updated_at < created_at:
            raise InvalidArgumentError(
                "updated_at must not precede created_at",
                details={"field": "updated_at", "reason": "invalid_chronology"},
            )
        object.__setattr__(self, "username", username)
        object.__setattr__(self, "role", role)
        object.__setattr__(self, "enabled", self.enabled)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "created_by", created_by)
        object.__setattr__(self, "updated_at", updated_at)
        object.__setattr__(self, "updated_by", updated_by)

    def to_public(self) -> dict[str, object]:
        """确定性 JSON 安全公开结构（供后续 Web/CLI 入口序列化）。"""
        return {
            "username": self.username,
            "role": self.role.value,
            "enabled": self.enabled,
            "created_at": to_iso8601(self.created_at),
            "created_by": self.created_by,
            "updated_at": to_iso8601(self.updated_at),
            "updated_by": self.updated_by,
        }


@runtime_checkable
class UserRepository(Protocol):
    """平台用户权威存储 Port（S7-01）。

    - 写操作（``add``/``update``/``disable``）各自在**单个存储事务**内原子完成；
      重复 add → ``ConflictError``（``user_already_exists``）；更新/禁用不存在的
      用户 → ``NotFoundError``（``user_not_found``）；字段无实际变化时幂等 no-op
      （不写入、不推进更新元数据）。存储层错误为稳定 ``CommerceOpsError``，
      不泄漏 SQL/路径。
    - ``get``/``list`` 为确定性只读查询；``resolve`` 满足 Web
      ``UserAccessResolver`` 语义（存在且 enabled → ``Role``；未知/禁用/非法 →
      ``None``；损坏行 fail-closed 抛 ``ConfigurationError``）。
    """

    def add(self, user: UserAccount) -> UserAccount:
        """新增用户（重复 username → ConflictError）。"""

    def update(
        self,
        username: object,
        *,
        role: object | None = None,
        enabled: object | None = None,
        updated_at: object,
        updated_by: object,
    ) -> UserAccount:
        """更新角色与/或启用状态（至少一项；无实际变化时幂等 no-op）。

        发生实际字段变化时，``updated_at`` 不得早于存储行当前 ``updated_at``
        （否则 ``ConflictError`` ``stale_updated_at``，审计时间不可倒退）；
        相等时间按确定性语义处理。
        """

    def disable(
        self,
        username: object,
        *,
        updated_at: object,
        updated_by: object,
    ) -> UserAccount:
        """禁用用户（已禁用时幂等 no-op；重新启用走 update(enabled=True)）。

        发生实际变化时同样受 ``updated_at`` 单调约束（早于存储行时间 →
        ``ConflictError`` ``stale_updated_at``）。
        """

    def get(self, username: object) -> UserAccount | None:
        """按 username 确定性读取；不存在返回 None（不抛错）。"""

    def list(self) -> Sequence[UserAccount]:
        """返回全部用户（确定性排序；含已禁用账号）。"""

    def resolve(self, actor: object) -> Role | None:
        """把受信身份解析为 Role；存在且 enabled → Role，否则 None。

        损坏存储行抛 ``ConfigurationError``（fail-closed，不静默授权）。
        """
