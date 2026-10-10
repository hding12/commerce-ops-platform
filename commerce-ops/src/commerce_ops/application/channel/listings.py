"""Channel Listing 与 Member 合同（S6-01，V2 12.4）。

Channel Listing 是平台上**一个独立发布、审核、上下架和同步的实体**，是不可复用的
内部业务身份：唯一范围 = ``channel + channel_account_key + listing_key``；
``listing_key`` 一经创建不可复用、不可覆盖。

- ``ListingMember`` 以普通 ``internal_sku`` 或固定组合 ``sale_identity`` 为销售身份，
  并保存 ``product_key``、渠道身份和外部变体 ID；固定组合同时冻结真实 SKU 组件清单，
  不创建虚拟库存 SKU。``member_key`` 是 Listing 内唯一稳定身份。一个 Listing 只
  属于一个 Product，固定组合 Listing 恰有一个 sale member。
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
    clean_required_free_text,
    validate_nonnegative_int,
    validate_positive_int,
)
from .fixed_bundle import (
    BundleComponent,
    PACKAGING_KIND_FIXED_BUNDLE,
    PACKAGING_KIND_UNIFORM,
    bundle_required_inventory,
    bundle_units_per_sale,
    components_from_public,
    components_to_public,
    normalize_bundle_components,
    normalize_packaging_kind,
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
    - 普通成员以 ``internal_sku``/``variant_key`` 为身份；固定组合用独立
      ``sale_identity`` 与不可变 components，避免制造虚拟库存 SKU。
    - ``seller_sku``：渠道 seller SKU（未覆盖时 None；有效值默认等于
      ``internal_sku``，见 ``effective_seller_sku``）。
    - ``external_variant_id``：渠道侧变体 ID（发布成功后回填）。
    """

    member_key: str
    product_key: str
    variant_key: str | None
    internal_sku: str | None
    seller_sku: str | None = None
    external_variant_id: str | None = None
    sale_identity: str | None = None
    components: tuple[BundleComponent, ...] = ()
    packaging_kind: str = PACKAGING_KIND_UNIFORM
    packaging_name: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "member_key", clean_identity_token(self.member_key, field="member_key"))
        object.__setattr__(self, "product_key", clean_identity_token(self.product_key, field="product_key"))
        kind = normalize_packaging_kind(self.packaging_kind)
        components = normalize_bundle_components(self.components)
        if components and kind == PACKAGING_KIND_UNIFORM:
            raise _invalid("packaging_kind", "kind_components_mismatch", "components require packaging_kind=fixed_bundle")
        if kind == PACKAGING_KIND_FIXED_BUNDLE:
            if self.internal_sku is not None or self.variant_key is not None:
                raise _invalid("internal_sku", "bundle_has_no_single_sku", "fixed bundles must not carry a scalar SKU or variant")
            sale_identity = clean_identity_token(self.sale_identity, field="sale_identity")
            if not components or bundle_units_per_sale(components) < 2:
                raise _invalid("components", "bundle_requires_multiple_units", "fixed bundles require components totaling at least two units")
            packaging_name = clean_required_free_text(self.packaging_name, field="packaging_name")
        else:
            if components or self.sale_identity is not None or self.packaging_name is not None:
                raise _invalid("components", "uniform_bundle_fields", "uniform members must not carry fixed bundle identity or components")
            if self.variant_key is None or self.internal_sku is None:
                raise _invalid("internal_sku", "missing", "uniform members require an SKU and variant")
            sale_identity = None
            packaging_name = None
            object.__setattr__(self, "variant_key", clean_identity_token(self.variant_key, field="variant_key"))
            object.__setattr__(self, "internal_sku", clean_identity_token(self.internal_sku, field="internal_sku"))
        object.__setattr__(
            self, "seller_sku", clean_optional_identity_token(self.seller_sku, field="seller_sku")
        )
        object.__setattr__(
            self,
            "external_variant_id",
            clean_optional_identity_token(self.external_variant_id, field="external_variant_id"),
        )
        object.__setattr__(self, "sale_identity", sale_identity)
        object.__setattr__(self, "components", components)
        object.__setattr__(self, "packaging_kind", kind)
        object.__setattr__(self, "packaging_name", packaging_name)

    @property
    def sale_key(self) -> str:
        value = self.sale_identity if self.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE else self.internal_sku
        if value is None:  # guarded by __post_init__
            raise _invalid("sale_identity", "missing", "sale identity is required")
        return value

    def required_inventory(self, sale_quantity: int = 1) -> dict[str, int]:
        """Return physical-SKU requirements; a Listing member represents one sale."""
        if self.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE:
            return bundle_required_inventory(self.components, sale_quantity)
        quantity = validate_nonnegative_int(sale_quantity, field="sale_quantity")
        if self.internal_sku is None:  # guarded by __post_init__
            raise _invalid("internal_sku", "missing", "uniform members require an SKU")
        return {self.internal_sku: quantity}

    @property
    def effective_seller_sku(self) -> str:
        """实际使用的 seller SKU：未覆盖时等于 ``internal_sku``（V2 7.5）。"""
        value = self.seller_sku or self.sale_identity or self.internal_sku
        if value is None:  # guarded by __post_init__
            raise _invalid("seller_sku", "missing", "a channel seller identity is required")
        return value

    def to_public(self) -> dict[str, Any]:
        document = {
            "member_key": self.member_key,
            "product_key": self.product_key,
            "variant_key": self.variant_key,
            "internal_sku": self.internal_sku,
            "seller_sku": self.effective_seller_sku,
            "external_variant_id": self.external_variant_id,
        }
        if self.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE:
            document.update({
                "sale_identity": self.sale_identity,
                "components": components_to_public(self.components),
                "packaging_kind": self.packaging_kind,
                "packaging_name": self.packaging_name,
            })
        return document

    @classmethod
    def from_public(cls, value: Mapping[str, Any]) -> ListingMember:
        """Load both legacy Listing member documents and bundle documents."""
        if not isinstance(value, Mapping):
            raise _invalid("member", "invalid_type", "member must be an object")
        components = components_from_public(value.get("components"))
        if components and value.get("packaging_kind") != PACKAGING_KIND_FIXED_BUNDLE:
            raise _invalid("packaging_kind", "kind_components_mismatch", "bundle documents must explicitly declare packaging_kind=fixed_bundle")
        sale_identity = value.get("sale_identity")
        internal_sku = value.get("internal_sku")
        seller_sku = value.get("seller_sku")
        if seller_sku == (sale_identity or internal_sku):
            seller_sku = None
        return cls(
            member_key=value.get("member_key"),
            product_key=value.get("product_key"),
            variant_key=value.get("variant_key"),
            internal_sku=internal_sku,
            seller_sku=seller_sku,
            external_variant_id=value.get("external_variant_id"),
            sale_identity=sale_identity,
            components=components,
            packaging_kind=value.get("packaging_kind", PACKAGING_KIND_UNIFORM),
            packaging_name=value.get("packaging_name"),
        )


def _normalize_members(value: Any) -> tuple[ListingMember, ...]:
    """校验 members：非空、不可变 tuple、product 单一、sale_key 唯一。"""
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise _invalid("members", "invalid_type", "members must be a non-empty sequence")
    frozen = tuple(value)
    if not frozen:
        raise _invalid("members", "empty", "members must not be empty")
    members: list[ListingMember] = []
    product_keys: set[str] = set()
    sale_keys: set[str] = set()
    member_keys: set[str] = set()
    for item in frozen:
        if not isinstance(item, ListingMember):
            raise _invalid("members", "invalid_member", "members must be ListingMember")
        if item.member_key in member_keys:
            raise _invalid("members", "duplicate_member", "member_key must be unique per listing")
        if item.sale_key in sale_keys:
            if item.packaging_kind == PACKAGING_KIND_UNIFORM:
                raise _invalid("members", "duplicate_sku", "internal_sku must be unique per listing")
            raise _invalid("members", "duplicate_sale_identity", "sale identity must be unique per listing")
        if not product_keys or item.product_key in product_keys:
            product_keys.add(item.product_key)
        else:
            raise _invalid(
                "members", "multiple_products", "a listing must belong to a single product"
            )
        member_keys.add(item.member_key)
        sale_keys.add(item.sale_key)
        members.append(item)
    bundles = [member for member in members if member.packaging_kind == PACKAGING_KIND_FIXED_BUNDLE]
    if bundles and (len(bundles) != 1 or len(members) != 1):
        raise _invalid("members", "bundle_mixed_members", "a fixed bundle listing must contain exactly one member")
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
        """Listing 实际占用的物理 SKU（固定组合按组件展开并去重排序）。"""
        skus = {
            member.internal_sku for member in self.members if member.internal_sku is not None
        }
        skus.update(
            component.internal_sku
            for member in self.members
            for component in member.components
        )
        return tuple(sorted(skus))

    @property
    def sale_keys(self) -> tuple[str, ...]:
        """Listing 销售身份，与物理库存 SKU 集合分开。"""
        return tuple(member.sale_key for member in self.members)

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
                member.to_public() for member in self.members
            ],
            "created_by": self.created_by,
            "created_at": to_iso8601(self.created_at),
        }
