"""Channel Account 合同（S6-01，V2 12.1）。

单一内部经营主体、**无多租户**：禁止 ``tenant_id``/Tenant/Organization 隔离字段。
``channel_account_key`` 表示**外部卖家身份**；同一内部经营主体可维护多个外部卖家
账号。Listing 唯一范围：``channel + channel_account_key + listing_key``。

- ``Channel`` 首版**只支持** ``mercado_libre`` 与 ``paris`` 两个渠道；其余 token
  一律拒绝（新增须 Codex 审核）。
- ``credential_ref`` 是**不透明引用**：只标识凭证存储位置（真实 secret 在仓库/
  SQLite/本模块之外，经 CLI 维护），合同、``repr`` 与 ``to_public()`` 永不承载
  secret 值；任何形如 secret/token/… 的键不允许进入 ``config_profile``。
- ``config_profile`` 是账号**默认发布配置（非敏感）**（如 Mercado ``listing_type_id``、
  保修类型、配送策略）：Admin 在 Browser 编辑；新建 Listing Plan 时确定性复制为
  显式字段（见 ``plans.py``），确认后冻结实际值、无隐式继承。
- ``status`` 是本地启用/停用状态（``ENABLED``/``DISABLED``）；凭证授权状态、到期
  时间等**实时**事实由 Adapter 的 ``check_account`` 轻量检查提供，不落在账号静态
  快照上。

本模块只用 Python 标准库与既有 ``application.contracts``；无任何存储/IO 实现。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from commerce_ops.application.contracts.dto import as_public, ensure_aware_datetime, utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError

from ._common import (
    _invalid,
    clean_identity_token,
    clean_optional_identity_token,
    clean_required_free_text,
    ensure_no_sensitive_keys,
    normalize_scalar_mapping,
)


class Channel(StrEnum):
    """渠道固定 token（首版**只支持**两个渠道；V2 14）。"""

    MERCADO_LIBRE = "mercado_libre"
    PARIS = "paris"


def parse_channel(token: Any) -> Channel:
    """解析渠道 token；**精确匹配**（不 strip/不归一），只接受
    ``mercado_libre``/``paris`` 两个成员值；带首尾空白或大小写变体一律拒绝。"""
    if isinstance(token, Channel):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "channel must be a string",
            details={"field": "channel", "reason": "invalid_type"},
        )
    try:
        return Channel(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unsupported channel",
            details={"field": "channel", "reason": "unsupported_channel"},
        ) from exc


class ChannelAccountStatus(StrEnum):
    """账号本地启用状态（静态快照；与实时凭证授权状态分离）。"""

    ENABLED = "enabled"
    DISABLED = "disabled"


def parse_channel_account_status(token: Any) -> ChannelAccountStatus:
    """解析账号状态 token；**精确匹配**，只接受 ``enabled``/``disabled``。"""
    if isinstance(token, ChannelAccountStatus):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "account status must be a string",
            details={"field": "status", "reason": "invalid_type"},
        )
    try:
        return ChannelAccountStatus(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "invalid account status",
            details={"field": "status", "reason": "invalid_status"},
        ) from exc


@dataclass(frozen=True, slots=True)
class ChannelAccount:
    """一个外部卖家账号（不可变；构造即校验；V2 12.1）。

    字段：

    - ``channel``：渠道（首版只支持 ``mercado_libre``/``paris``）。
    - ``channel_account_key``：外部卖家身份（跨渠道唯一；含渠道内部唯一）。
    - ``display_name``：界面显示名（非敏感）。
    - ``status``：本地启用/停用状态。
    - ``credential_ref``：凭证的**不透明引用**（真实 secret 在本模块/仓库之外，
      只经 CLI 维护；本字段不含、也无法承载 secret 值）。
    - ``config_profile``：账号默认发布配置快照（**非敏感**；键值 JSON 安全标量；
      敏感命名键被结构拒绝）。
    - ``created_at``：账号创建时间（tz-aware）。

    **禁止** ``tenant_id``/``tenant``/``organization`` 字段（无多租户，V2 12.1）。
    公开输出只含安全内容，绝不携带真实凭证值。
    """

    channel: Channel
    channel_account_key: str
    display_name: str
    credential_ref: str
    status: ChannelAccountStatus = ChannelAccountStatus.ENABLED
    config_profile: Mapping[str, Any] | None = None
    created_at: datetime | None = None

    def __post_init__(self) -> None:
        channel = parse_channel(self.channel)
        account_key = clean_identity_token(self.channel_account_key, field="channel_account_key")
        display_name = clean_required_free_text(self.display_name, field="display_name")
        status = parse_channel_account_status(self.status)
        # credential_ref 为不透明引用 token：只允许普通身份字符；带空白的任意长
        # 字符串（如真实 secret 原文）无法通过，从结构上杜绝把凭证值当引用保存。
        credential_ref = clean_identity_token(self.credential_ref, field="credential_ref")
        config = normalize_scalar_mapping(self.config_profile or {}, field="config_profile")
        ensure_no_sensitive_keys(config, field="config_profile")
        created_at = (
            ensure_aware_datetime(self.created_at, field="created_at")
            if self.created_at is not None
            else utc_now()
        )
        object.__setattr__(self, "channel", channel)
        object.__setattr__(self, "channel_account_key", account_key)
        object.__setattr__(self, "display_name", display_name)
        object.__setattr__(self, "status", status)
        object.__setattr__(self, "credential_ref", credential_ref)
        object.__setattr__(self, "config_profile", config)
        object.__setattr__(self, "created_at", created_at)

    @property
    def enabled(self) -> bool:
        """账号是否启用（发布前安全门禁的静态前提之一）。"""
        return self.status is ChannelAccountStatus.ENABLED

    def to_public(self) -> dict[str, Any]:
        """确定性 JSON 安全公开结构（不含真实凭证；credential_ref 只是引用）。"""
        return as_public(self)


def require_supported_channel(channel: object) -> Channel:
    """契约断言：只允许两个首版渠道（供服务/Worker 使用）。"""
    return parse_channel(channel)
