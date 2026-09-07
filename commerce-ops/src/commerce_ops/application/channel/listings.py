"""Channel Listing 与 Member 合同（S6-01，V2 12.4）。

Channel Listing 是平台上**一个独立发布、审核、上下架和同步的实体**，是不可复用的
内部业务身份：唯一范围 = ``channel + channel_account_key + listing_key``；
``listing_key`` 一经创建不可复用、不可覆盖。

- ``ListingMember`` 统一指向 ``internal_sku``，并保存 ``product_key``、
  ``variant_key``、``seller_sku``、``external_variant_id``；``member_key`` 是该
  Listing 内成员的唯一稳定身份。一个 Listing 只属于一个 Product（全部 member 的
  ``product_key`` 一致），member 的 ``internal_sku`` 不允许重复。
- **外部商品删除后重新发布必须创建新 ``listing_key``**：旧记录进入终态保留（不被
  覆盖、不删除）；新 Listing 经 ``supersedes_listing_key`` 建立替代关系，旧外部 ID
  保留在旧记录上，不写入新记录。
- ``external_listing_id``/member 的 ``external_variant_id`` 在渠道发布成功后回填
  （``record_external_ids`` 返回新 DTO）；回填前为 None。``seller_sku`` 首次成功
  发布后锁定，后续修改走渠道更新计划与审计（见 V2 7.5；本模块只冻结快照形状，
  锁定的持久语义由后续 Repository/服务阶段执行）。
- 追溯链：Product → Variant → SKU → Product Revision → Channel Listing →
  Submission → 平台 ``external_listing_id / external_variant_id / seller_sku``。

本模块只用 Python 标准库与既有 ``application.contracts``；无存储/IO。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from commerce_ops.application.contracts.dto import ensure_aware_datetime, to_iso8601, utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError

from ._common import (
    _invalid,
    clean_identity_token,
    clean_optional_identity_token,
    clean_optional_free_text,
)
from .accounts import Channel, parse_channel


class ListingLifecycleStatus(StrEnum):
    """Listing 生命周期状态 token（只增不改；迁移语义由后续服务阶段冻结）。

    - ``active``：平台上可售/本地认为在线。
    - ``stopping``：下架处理中（任一失败或 UNKNOWN 时保持并明确展示仍可能在线）。
    - ``stopped``：已确认下架。
    - ``archived``：仅允许已停售商品；从默认列表移入历史区（不调用渠道 API）。
    - ``external_deleted``：外部 Listing 已被删除/平台侧消失（终态保留，重新发布
      必须新建 ``listing_key`` 并经 ``supersedes_listing_key`` 替代）。
    """

    ACTIVE = "active"
    STOPPING = "stopping"
    STOPPED = "stopped"
    ARCHIVED = "archived"
    EXTERNAL_DELETED = "external_deleted"


def parse_listing_lifecycle_status(token: Any) -> ListingLifecycleStatus:
    """解析 Listing 生命周期状态 token；**精确匹配**；未知值拒绝。"""
    if isinstance(token, ListingLifecycleStatus):
        return token
    if not isinstance(token, str):
        raise InvalidArgumentError(
            "listing status must be a string",
            details={"field": "lifecycle_status", "reason": "invalid_type"},
        )
    try:
        return ListingLifecycleStatus(token)
    except ValueError as exc:
        raise InvalidArgumentError(
            "unknown listing lifecycle status",
            details={"field": "lifecycle_status", "reason": "unknown_status"},
        ) from exc


@dataclass(frozen=True, slots=True)
class ListingMember:
    """Channel Listing 的一个成员（不可变；V2 12.4）。

    - ``member_key``：本 Listing 内成员的稳定内部身份（不可复用）。
    - ``product_key``/``variant_key``/``internal_sku``：本地权威身份（Product 追溯
      链）。``product_key`` 必须是成员所属 Listing 的 Product。
    - ``seller_sku``：渠道 seller SKU（未覆盖时 None；有效值默认等于
      ``internal_sku``，见 ``effective_seller_sku``）。
    - ``external_variant_id``：渠道侧变体 ID（发布成功后回填）。
    """

    member_key: str
    product_key: str
    variant_key: str
    internal_sku: str
    seller_sku: str | None = None
    external_variant_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "member_key", clean_identity_token(self.member_key, field="member_key"))
        object.__setattr__(self, "product_key", clean_identity_token(self.product_key, field="product_key"))
        object.__setattr__(self, "variant_key", clean_identity_token(self.variant_key, field="variant_key"))
        object.__setattr__(
            self, "internal_sku", clean_identity_token(self.internal_sku, field="internal_sku")
        )
        object.__setattr__(
            self, "seller_sku", clean_optional_identity_token(self.seller_sku, field="seller_sku")
        )
        object.__setattr__(
            self,
            "external_variant_id",
            clean_optional_identity_token(self.external_variant_id, field="external_variant_id"),
        )

    @property
    def effective_seller_sku(self) -> str:
        """实际使用的 seller SKU：未覆盖时等于 ``internal_sku``（V2 7.5）。"""
        return self.seller_sku or self.internal_sku


def _normalize_members(value: Any) -> tuple[ListingMember, ...]:
    """校验 members：非空、不可变 tuple、product 单一、internal_sku 唯一。"""
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise _invalid("members", "invalid_type", "members must be a non-empty sequence")
    frozen = tuple(value)
    if not frozen:
        raise _invalid("members", "empty", "members must not be empty")
    members: list[ListingMember] = []
    product_keys: set[str] = set()
    skus: set[str] = set()
    member_keys: set[str] = set()
    for item in frozen:
        if not isinstance(item, ListingMember):
            raise _invalid("members", "invalid_member", "members must be ListingMember")
        if item.member_key in member_keys:
            raise _invalid("members", "duplicate_member", "member_key must be unique per listing")
        if item.internal_sku in skus:
            raise _invalid("members", "duplicate_sku", "internal_sku must be unique per listing")
        if not product_keys or item.product_key in product_keys:
            product_keys.add(item.product_key)
        else:
            raise _invalid(
                "members", "multiple_products", "a listing must belong to a single product"
            )
        member_keys.add(item.member_key)
        skus.add(item.internal_sku)
        members.append(item)
    return tuple(members)


@dataclass(frozen=True, slots=True)
class ChannelListing:
    """一个不可复用的渠道 Listing 业务身份（不可变；V2 12.4）。

    字段：``listing_key``（唯一且不可复用）、``channel``/``channel_account_key``、
    ``listing_mode``、``members``（内部 SKU/变体组合）、``source_revision_id``、
    ``external_listing_id``（成功后回填）、``lifecycle_status``、
    ``created_from_plan_id``、``supersedes_listing_key``（外部删除后替代关系，
    **不覆盖**旧记录外部 ID）。``created_at``/``created_by`` 供审计。
    """

    listing_key: str
    channel: Channel
    channel_account_key: str
    listing_mode: str
    members: tuple[ListingMember, ...]
    product_key: str
    source_revision_id: str
    created_from_plan_id: str
    created_by: str
    created_at: datetime
    lifecycle_status: ListingLifecycleStatus = ListingLifecycleStatus.ACTIVE
    external_listing_id: str | None = None
    supersedes_listing_key: str | None = None

    def __post_init__(self) -> None:
        listing_key = clean_identity_token(self.listing_key, field="listing_key")
        channel = parse_channel(self.channel)
        account_key = clean_identity_token(self.channel_account_key, field="channel_account_key")
        # listing_mode 为冻结 ListingMode token（one_listing_with_variations /
        # one_listing_per_sku）；**精确匹配**（不 strip/不归一），StrEnum 成员或
        # 精确字符串均可，带空白/大小写变体一律拒绝。
        mode = self.listing_mode
        if isinstance(mode, bool) or not isinstance(mode, str) or mode not in (
            "one_listing_with_variations",
            "one_listing_per_sku",
        ):
            raise InvalidArgumentError(
                "unsupported listing_mode",
                details={"field": "listing_mode", "reason": "unsupported_mode"},
            )
        listing_mode = mode
        members = _normalize_members(self.members)
        product_key = clean_identity_token(self.product_key, field="product_key")
        for member in members:
            if member.product_key != product_key:
                raise _invalid(
                    "members", "product_mismatch", "member product_key must match listing product"
                )
        source_revision_id = clean_identity_token(self.source_revision_id, field="source_revision_id")
        created_from_plan_id = clean_identity_token(self.created_from_plan_id, field="created_from_plan_id")
        created_by = clean_identity_token(self.created_by, field="created_by")
        created_at = ensure_aware_datetime(self.created_at, field="created_at")
        lifecycle_status = parse_listing_lifecycle_status(self.lifecycle_status)
        external_listing_id = clean_optional_identity_token(
            self.external_listing_id, field="external_listing_id"
        )
        supersedes = clean_optional_identity_token(
            self.supersedes_listing_key, field="supersedes_listing_key"
        )
        if supersedes == listing_key:
            raise _invalid(
                "supersedes_listing_key",
                "self_supersede",
                "a listing must not supersede itself",
            )
        object.__setattr__(self, "listing_key", listing_key)
        object.__setattr__(self, "channel", channel)
        object.__setattr__(self, "channel_account_key", account_key)
        object.__setattr__(self, "listing_mode", listing_mode)
        object.__setattr__(self, "members", members)
        object.__setattr__(self, "product_key", product_key)
        object.__setattr__(self, "source_revision_id", source_revision_id)
        object.__setattr__(self, "created_from_plan_id", created_from_plan_id)
        object.__setattr__(self, "created_by", created_by)
        object.__setattr__(self, "created_at", created_at)
        object.__setattr__(self, "lifecycle_status", lifecycle_status)
        object.__setattr__(self, "external_listing_id", external_listing_id)
        object.__setattr__(self, "supersedes_listing_key", supersedes)

    @property
    def member_skus(self) -> tuple[str, ...]:
        """本 Listing 的 member 内部 SKU 列表（成员顺序稳定）。"""
        return tuple(member.internal_sku for member in self.members)

    def record_external_ids(
        self,
        *,
        external_listing_id: str,
        external_variant_ids: Mapping[str, str],
        recorded_at: datetime | None = None,
    ) -> ChannelListing:
        """发布成功后回填外部 ID，返回**新** ``ChannelListing``（原对象不变）。

        只允许在 ``external_listing_id`` 尚为 None 时回填（不可覆盖）；成员外部
        变体 ID 按 ``member_key`` 映射并逐个校验属于本 Listing；回填不改动
        ``listing_key``/members 身份，只附加渠道侧 ID。
        """
        if self.external_listing_id is not None:
            raise InvalidArgumentError(
                "external ids already recorded",
                details={"field": "external_listing_id", "reason": "already_recorded"},
            )
        if not isinstance(external_variant_ids, Mapping):
            raise _invalid(
                "external_variant_ids", "not_a_mapping", "external_variant_ids must be a mapping"
            )
        by_key = {member.member_key: member for member in self.members}
        for member_key, external_id in external_variant_ids.items():
            member_key_text = clean_identity_token(member_key, field="external_variant_ids")
            if member_key_text not in by_key:
                raise _invalid(
                    "external_variant_ids",
                    "unknown_member",
                    "external variant ids must reference listing members",
                )
            clean_identity_token(external_id, field="external_variant_ids")
        new_members = tuple(
            ListingMember(
                member_key=member.member_key,
                product_key=member.product_key,
                variant_key=member.variant_key,
                internal_sku=member.internal_sku,
                seller_sku=member.seller_sku,
                external_variant_id=external_variant_ids.get(member.member_key),
            )
            for member in self.members
        )
        _ = recorded_at  # 时间戳由 Repository 层记录；本 DTO 不可变身份不受影响
        return ChannelListing(
            listing_key=self.listing_key,
            channel=self.channel,
            channel_account_key=self.channel_account_key,
            listing_mode=self.listing_mode,
            members=new_members,
            product_key=self.product_key,
            source_revision_id=self.source_revision_id,
            created_from_plan_id=self.created_from_plan_id,
            created_by=self.created_by,
            created_at=self.created_at,
            lifecycle_status=self.lifecycle_status,
            external_listing_id=clean_identity_token(external_listing_id, field="external_listing_id"),
            supersedes_listing_key=self.supersedes_listing_key,
        )

    def supersede(
        self,
        *,
        new_listing_key: str,
        by: str,
        at: datetime | None = None,
    ) -> ChannelListing:
        """外部删除后重新发布：创建**新** ``listing_key`` 并经替代关系引用本记录。

        本方法只构造**新** ``ChannelListing``（``supersedes_listing_key = 本记录
        ``listing_key``、``external_listing_id = None``），**不改写**旧记录：旧记录
        进入终态（``external_deleted`` 等）由 Repository/服务在持久层完成，旧外部
        ID 保留在旧记录上，绝不覆盖。新记录的创建者/时间来自本次重新发布动作。
        """
        at_aware = ensure_aware_datetime(at, field="at") if at is not None else utc_now()
        created_by = clean_identity_token(by, field="created_by")
        return ChannelListing(
            listing_key=clean_identity_token(new_listing_key, field="new_listing_key"),
            channel=self.channel,
            channel_account_key=self.channel_account_key,
            listing_mode=self.listing_mode,
            members=self.members,
            product_key=self.product_key,
            source_revision_id=self.source_revision_id,
            created_from_plan_id=self.created_from_plan_id,
            created_by=created_by,
            created_at=at_aware,
            lifecycle_status=ListingLifecycleStatus.ACTIVE,
            external_listing_id=None,
            supersedes_listing_key=self.listing_key,
        )

    def with_lifecycle_status(
        self, lifecycle_status: ListingLifecycleStatus, *, by: str | None = None
    ) -> ChannelListing:
        """生命周期状态变更返回**新** DTO（原对象不变；迁移规则属后续服务阶段）。

        本方法只做快照替换与 token 校验，不冻结迁移图（下架/停售/归档迁移的完整
        语义由对应服务合同冻结，见 V2 停售/归档规则）。
        """
        by_token = clean_optional_identity_token(by, field="by")
        _ = by_token
        return ChannelListing(
            listing_key=self.listing_key,
            channel=self.channel,
            channel_account_key=self.channel_account_key,
            listing_mode=self.listing_mode,
            members=self.members,
            product_key=self.product_key,
            source_revision_id=self.source_revision_id,
            created_from_plan_id=self.created_from_plan_id,
            created_by=self.created_by,
            created_at=self.created_at,
            lifecycle_status=parse_listing_lifecycle_status(lifecycle_status),
            external_listing_id=self.external_listing_id,
            supersedes_listing_key=self.supersedes_listing_key,
        )

    def to_public(self) -> dict[str, Any]:
        """确定性 JSON 安全公开结构（外部 ID 属平台公开字段）。"""
        return {
            "listing_key": self.listing_key,
            "channel": self.channel.value,
            "channel_account_key": self.channel_account_key,
            "listing_mode": self.listing_mode,
            "product_key": self.product_key,
            "source_revision_id": self.source_revision_id,
            "created_from_plan_id": self.created_from_plan_id,
            "lifecycle_status": self.lifecycle_status.value,
            "external_listing_id": self.external_listing_id,
            "supersedes_listing_key": self.supersedes_listing_key,
            "members": [
                {
                    "member_key": member.member_key,
                    "product_key": member.product_key,
                    "variant_key": member.variant_key,
                    "internal_sku": member.internal_sku,
                    "seller_sku": member.effective_seller_sku,
                    "external_variant_id": member.external_variant_id,
                }
                for member in self.members
            ],
            "created_by": self.created_by,
            "created_at": to_iso8601(self.created_at),
        }
