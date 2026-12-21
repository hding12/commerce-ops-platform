"""``commerce_ops.application.product.catalog``：商品目录（Product Catalog）只读查询服务。

修复 V2 商品库体验退化：Web 层**不再**直接扫描 ``revisions/`` 目录、不读
``COMMERCE_OPS_DATA_ROOT``、不按 revision 目录名（或哈希）推断“最新”。本模块是
商品列表与商品落地页的**唯一权威只读来源**：

- 活动 Revision 由注入的 Repository 决定（``RevisionMetadataRepository.latest``
  与 ``ProductCatalogRepository.list_active_revisions``，语义 = 同 ``product_key``
  下 ``revision_number`` 最大的一行；SQLite 实现按 ``revision_number`` 排序，
  与 ``revision_id`` 字典序/内容哈希无关）。服务自身**不排序、不比较哈希、不猜测**。
- 内容经注入的 ``ProductRevisionReader``（production 侧 = product-core 严格
  Revision 解码适配器）解码为 core.v2 ``Product``；名称取正式 es-CL
  ``FormalText``（真实 V2 形状，而不是旧内核的裸字符串），类型取
  ``product_type_key``，款式/变体计数按 Product 权威结构确定性派生。
- 缩略图只是**引用**：取最近完成、未归档且覆盖活动 Variant 的 READY Hero
  版本；按 Product 原顺序取首个活动 Variant 的首张绑定。``updated_at`` 表示
  完成顺序，绑定元组顺序表示同一 Variant 的媒体顺序。详情图与 Gallery 不作
  回退，引用不到时为 None，由入口渲染中性占位。
- 每次查询先要求 Capability.READ。列表可复用经当前依赖核验的摘要，未命中时
  经严格 Product 解码和身份核验构建。详情仍读取完整 Revision。

读取侧纪律（与 ``application.media.workspace_query_service`` 同一方向）：

- 活动元数据缺失 = Product 不存在 → 稳定 ``NotFoundError``（``product_missing``）；
- 元数据身份漂移 / 解码结果身份漂移 / Revision 内容缺失 / 结构非法一律 fail-closed
  （稳定 ``InvalidStateError``），**不**伪装成“商品不存在”、不静默跳过、不去重、
  不排序、不修复。列表逐项失败即整批失败（避免把损坏静默成“少了一个商品”）；
  错误 details 只含固定 ``field`` / ``reason`` 与产品身份 ``product_key``，不含
  名称正文、路径或底层异常文本。

依赖纪律：本模块只导入 Python 标准库 + ``application.contracts`` +
``application.product`` 既有符号 + core.v2 纯领域；**不导入** infrastructure /
adapters / web / cli / worker / sqlite / files / 路径 / 环境变量 / 网络库。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Protocol, runtime_checkable

from core.v2 import (
    ItemStatus,
    MediaRef,
    Product,
    ProductStatus,
    SizeMeasurementRecord,
    records_to_public,
)

from ..contracts import (
    Capability,
    CommerceOpsError,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    RevisionMetadata,
    RevisionMetadataRepository,
)
from ..contracts.dto import ensure_aware_datetime, to_iso8601
from ..product.hero import HeroVersionBinding
from ..contracts._tokens import clean_required_token

__all__ = [
    "CatalogListing",
    "CatalogProductDetail",
    "CatalogProductSummary",
    "CatalogStyleView",
    "CatalogVariantView",
    "ProductCatalogQueryService",
    "ProductCatalogRepository",
    "ProductCatalogIntakeTimeRepository",
    "ProductRevisionReader",
    "CatalogHeroVersionRepository",
]


# ---------------------------------------------------------------------------
# 稳定 reason / 静态 message（追加须 Codex 审核；错误不回显输入正文）
# ---------------------------------------------------------------------------

#: 命令/context/依赖/返回在构造期或调用期形状违约。
_REASON_REQUEST_INVALID: Final[str] = "request_invalid"
#: 缺少 read 能力（查询唯一授权基础）。
_REASON_READ_REQUIRED: Final[str] = "read_required"
#: 注入依赖在构造期不满足合同。
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
#: Product 不存在（无活动 Revision）。
_REASON_PRODUCT_MISSING: Final[str] = "product_missing"
#: 活动 Revision 元数据返回类型违约 / product_key 漂移。
_REASON_METADATA_INVALID: Final[str] = "metadata_invalid"
_REASON_METADATA_MISMATCH: Final[str] = "metadata_product_key_mismatch"
#: 权威 Revision 内容缺失 / 版本列表返回类型违约。
_REASON_REVISION_MISSING: Final[str] = "revision_missing"
_REASON_REVISION_LIST_INVALID: Final[str] = "revision_list_invalid"
#: 解码结果非 core.v2 Product / product_key 漂移。
_REASON_PRODUCT_INVALID: Final[str] = "product_invalid"
_REASON_PRODUCT_KEY_MISMATCH: Final[str] = "product_key_mismatch"
#: 投影形状非法（计数不自洽、状态未知、重复身份等）。
_REASON_VIEW_INVALID: Final[str] = "view_invalid"
#: 依赖调用抛出非稳定异常（底层实现违约）；原异常保留为 ``__cause__``。
_REASON_DEPENDENCY_FAILURE: Final[str] = "dependency_failure"

_MSG_CONTEXT_TYPE: Final[str] = "context must be an ExecutionContext"
_MSG_READ_CAPABILITY: Final[str] = "actor lacks the read capability"
_MSG_PRODUCT_MISSING: Final[str] = "the requested product does not exist"
_MSG_METADATA_TYPE: Final[str] = "the revision metadata repository returned an invalid value"
_MSG_METADATA_MISMATCH: Final[str] = (
    "the revision metadata repository returned metadata for a different product"
)
_MSG_REVISION_LIST_TYPE: Final[str] = (
    "the product catalog repository returned an invalid revision listing"
)
_MSG_REVISION_MISSING: Final[str] = (
    "the authoritative revision content is missing for the active revision"
)
_MSG_PRODUCT_TYPE: Final[str] = "the product revision reader returned an invalid value"
_MSG_PRODUCT_DRIFT: Final[str] = (
    "the decoded product revision belongs to a different product"
)
_MSG_VIEW_INVALID: Final[str] = "the catalog projection is inconsistent"
_MSG_DEPENDENCY_FAILURE: Final[str] = "a product catalog dependency failed"

#: sha256：64 位小写十六进制（与统一内容寻址 MediaBlob 引用一致）。
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")

#: 正式文本（商品/款式名）上限：与 core.v2 ``FormalText`` 的防护上限一致。
_TEXT_MAX: Final[int] = 20000

_PRODUCT_STATUS_VALUES: Final[frozenset[str]] = frozenset(
    member.value for member in ProductStatus
)
_ITEM_STATUS_VALUES: Final[frozenset[str]] = frozenset(
    member.value for member in ItemStatus
)


def _redacted_repr(value: object) -> str:
    """静态、无实例内容的 repr：只含类名，杜绝任何动态输入/内容进入日志。"""
    return f"{type(value).__name__}(<redacted>)"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _state(
    field: str, reason: str, message: str, *, product_key: str | None = None
) -> InvalidStateError:
    """稳定 InvalidStateError（依赖违约/身份漂移；不回显正文或底层异常）。"""
    details: dict[str, Any] = {"field": field, "reason": reason}
    if product_key is not None:
        details["product_key"] = product_key
    return InvalidStateError(message, details=details)


def _require_dependency(value: object, protocol: type[Any], field: str) -> None:
    """构造期注入类型校验（runtime_checkable Protocol；稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(
            field,
            _REASON_DEPENDENCY_INVALID,
            f"the product catalog query service requires a {field} dependency",
        )


# ---------------------------------------------------------------------------
# 最小注入 Port（runtime_checkable；组合根注入结构 conform 的真实对象）
# ---------------------------------------------------------------------------


@runtime_checkable
class ProductRevisionReader(Protocol):
    """最小 Product Revision 只读 reader Port（与 ``ProductCoreRevisionAdapter.get`` 对齐）。

    ``get``：按 ``(product_key, revision_id)`` 返回严格解码的 core.v2 ``Product``；
    不存在返回 None；损坏/身份违约由实现 fail-closed（本服务仍复核返回类型与
    ``product_key`` 身份）。只读、无写入；本服务不导入具体实现。
    """

    def get(self, product_key: str, revision_id: str) -> Product | None:
        """读取指定 Revision 的严格 Product；不存在返回 None。"""
        ...


@runtime_checkable
class ProductCatalogRepository(Protocol):
    """商品目录**活动 Revision 列表**只读 Port（S7 商品库修复新增）。

    冻结语义（实现必须遵守；本服务只消费，不排序、不比较哈希）：

    - ``list_active_revisions()``：每个 ``product_key`` **恰好一条**元数据，即该
      商品 ``revision_number`` 最大的活动 Revision；返回顺序稳定（按
      ``product_key`` 升序）；空库返回空序列。
    - 实现**不得**按 ``revision_id`` 字典序、内容哈希或文件 mtime 推断“最新”；
      唯一权威依据是同商品内递增的 ``revision_number``（V2 6.3）。
    - 无活动 Revision 的商品不出现；不返回 PENDING/未提交内容。

    本 Port 是既有冻结 ``RevisionMetadataRepository``（只读 ``latest`` /
    ``list_for_product``）的**加法式**只读扩展，不改动任何既有合同。
    """

    def list_active_revisions(self) -> Sequence[RevisionMetadata]:
        """返回每个商品的活动 Revision 元数据（``product_key`` 升序）。"""
        ...


@runtime_checkable
class ProductCatalogIntakeTimeRepository(Protocol):
    """可选的首版入库时间批量只读 Port（兼容旧 ProductCatalogRepository）。"""

    def list_initial_revision_created_at(self) -> Mapping[str, datetime | None]:
        """返回每个商品最小 revision_number 对应的创建时间；不按最新 Revision 推断。"""
        ...


@runtime_checkable
class CatalogHeroVersionRepository(Protocol):
    """目录缩略图的可选 Hero 只读 Port；只返回版本快照和绑定引用。"""

    def list(self, product_key: str) -> Sequence[object]:
        ...


class CatalogHeroVersionBatchRepository(Protocol):
    """可选批量 Hero Port；不扩展旧的必需读取合同。"""

    def list_for_products(self, product_keys: Sequence[str]) -> Mapping[str, Sequence[object]]:
        ...


@dataclass(frozen=True, slots=True, repr=False)
class CatalogClassificationProduct:
    product_key: str
    name: str
    product_type_key: str | None

    def __repr__(self) -> str:
        return "<redacted>"


# ---------------------------------------------------------------------------
# 不可变公开投影 DTO（模板/入口安全消费；构造即校验；repr 恒为 <redacted>）
# ---------------------------------------------------------------------------


def _require_sha256(value: object, *, field: str = "sha256") -> str:
    """sha256：小写 64 位十六进制（稳定拒绝，不回显输入值）。"""
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise _invalid(field, _REASON_VIEW_INVALID, "media sha256 must be 64 lowercase hex characters")
    return value


def _require_optional_sha256(value: object, *, field: str) -> str | None:
    """可空 sha256：None 或小写 64 位十六进制。"""
    if value is None:
        return None
    return _require_sha256(value, field=field)


def _require_text(value: object, *, field: str) -> str:
    """必填正式文本（商品/款式名）：非空、无控制字符（允许换行/Tab）。"""
    if not isinstance(value, str):
        raise _invalid(field, _REASON_VIEW_INVALID, f"{field} must be a string")
    if not value.strip():
        raise _invalid(field, _REASON_VIEW_INVALID, f"{field} must not be empty")
    for ch in value:
        if (ord(ch) < 0x20 or ord(ch) == 0x7F) and ch not in "\t\n\r":
            raise _invalid(field, _REASON_VIEW_INVALID, f"{field} must not contain control characters")
    if len(value) > _TEXT_MAX:
        raise _invalid(field, _REASON_VIEW_INVALID, f"{field} is too long")
    return value


def _require_optional_dimension(value: object, *, field: str) -> str | None:
    """可空维度 token（color/size）：None 原样，否则非空无控制字符字符串。"""
    if value is None:
        return None
    return clean_required_token(value, field=field)


def _require_optional_status(value: object, *, field: str, allowed: frozenset[str]) -> str:
    """状态公开值：必须是冻结集合内的稳定字面量（未知状态 fail-closed）。"""
    if not isinstance(value, str) or value not in allowed:
        raise _invalid(field, _REASON_VIEW_INVALID, f"{field} is not a known status value")
    return value


def _require_non_negative_int(value: object, *, field: str) -> int:
    """非负 int（拒绝 bool/非 int/负数）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(field, _REASON_VIEW_INVALID, f"{field} must be an integer")
    if value < 0:
        raise _invalid(field, _REASON_VIEW_INVALID, f"{field} must not be negative")
    return value


def _require_positive_int(value: object, *, field: str) -> int:
    """正整数（revision_number >= 1）。"""
    result = _require_non_negative_int(value, field=field)
    if result < 1:
        raise _invalid(field, _REASON_VIEW_INVALID, f"{field} must be >= 1")
    return result


@dataclass(frozen=True, slots=True)
class CatalogVariantView:
    """Variant 的最小目录投影（variant_key/状态/维度/图片计数）。"""

    variant_id: str
    variant_key: str
    status: str
    color: str | None
    size: str | None
    media_count: int
    thumbnail_sha256: str | None
    name: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "variant_id", clean_required_token(self.variant_id, field="variant_id"))
        object.__setattr__(self, "variant_key", clean_required_token(self.variant_key, field="variant_key"))
        if self.name is not None:
            if not isinstance(self.name, str) or not self.name.strip():
                raise _invalid("name", _REASON_VIEW_INVALID, "name must be a non-empty string or None")
            object.__setattr__(self, "name", self.name.strip())
        object.__setattr__(
            self,
            "status",
            _require_optional_status(self.status, field="status", allowed=_ITEM_STATUS_VALUES),
        )
        object.__setattr__(self, "color", _require_optional_dimension(self.color, field="color"))
        object.__setattr__(self, "size", _require_optional_dimension(self.size, field="size"))
        object.__setattr__(
            self, "media_count", _require_non_negative_int(self.media_count, field="media_count")
        )
        object.__setattr__(
            self, "thumbnail_sha256", _require_optional_sha256(self.thumbnail_sha256, field="thumbnail_sha256")
        )

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "variant_key": self.variant_key,
            "name": self.name,
            "status": self.status,
            "color": self.color,
            "size": self.size,
            "media_count": self.media_count,
            "thumbnail_sha256": self.thumbnail_sha256,
        }


@dataclass(frozen=True, slots=True)
class CatalogStyleView:
    """Style 的目录投影（名称/状态/变体计数/变体列表）。"""

    style_id: str
    style_key: str
    name: str
    status: str
    variant_count: int
    active_variant_count: int
    variants: tuple[CatalogVariantView, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "style_id", clean_required_token(self.style_id, field="style_id"))
        object.__setattr__(self, "style_key", clean_required_token(self.style_key, field="style_key"))
        object.__setattr__(self, "name", _require_text(self.name, field="name"))
        object.__setattr__(
            self,
            "status",
            _require_optional_status(self.status, field="status", allowed=_ITEM_STATUS_VALUES),
        )
        if not isinstance(self.variants, Sequence) or isinstance(self.variants, (str, bytes)):
            raise _invalid("variants", _REASON_VIEW_INVALID, "variants must be a sequence")
        items = tuple(self.variants)
        for index, item in enumerate(items):
            if not isinstance(item, CatalogVariantView):
                raise _invalid(
                    f"variants[{index}]", _REASON_VIEW_INVALID, "variants must contain only variant views"
                )
        variant_count = _require_non_negative_int(self.variant_count, field="variant_count")
        active_variant_count = _require_non_negative_int(
            self.active_variant_count, field="active_variant_count"
        )
        if variant_count != len(items):
            raise _invalid("variant_count", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        active = (
            sum(1 for item in items if item.status == "active") if self.status == "active" else 0
        )
        if active_variant_count != active:
            raise _invalid("active_variant_count", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        object.__setattr__(self, "variants", items)
        object.__setattr__(self, "variant_count", variant_count)
        object.__setattr__(self, "active_variant_count", active_variant_count)

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        return {
            "style_id": self.style_id,
            "style_key": self.style_key,
            "name": self.name,
            "status": self.status,
            "variant_count": self.variant_count,
            "active_variant_count": self.active_variant_count,
            "variants": [item.to_public() for item in self.variants],
        }


@dataclass(frozen=True, slots=True)
class CatalogProductSummary:
    """商品列表项投影：身份 + 名称 + 类型 + 款式/变体计数 + 缩略图引用。"""

    product_key: str
    name: str
    product_type_key: str
    status: str
    revision_id: str
    revision_number: int
    style_count: int
    variant_count: int
    active_variant_count: int
    thumbnail_sha256: str | None
    thumbnail_hero_version_name: str | None = None
    intake_created_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "product_key", clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(self, "name", _require_text(self.name, field="name"))
        object.__setattr__(
            self, "product_type_key", clean_required_token(self.product_type_key, field="product_type_key")
        )
        object.__setattr__(
            self,
            "status",
            _require_optional_status(self.status, field="status", allowed=_PRODUCT_STATUS_VALUES),
        )
        object.__setattr__(self, "revision_id", clean_required_token(self.revision_id, field="revision_id"))
        object.__setattr__(
            self, "revision_number", _require_positive_int(self.revision_number, field="revision_number")
        )
        for field in ("style_count", "variant_count", "active_variant_count"):
            object.__setattr__(self, field, _require_non_negative_int(getattr(self, field), field=field))
        if self.active_variant_count > self.variant_count:
            raise _invalid("active_variant_count", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        object.__setattr__(
            self, "thumbnail_sha256", _require_optional_sha256(self.thumbnail_sha256, field="thumbnail_sha256")
        )
        if self.thumbnail_hero_version_name is not None:
            object.__setattr__(
                self,
                "thumbnail_hero_version_name",
                _require_text(self.thumbnail_hero_version_name, field="thumbnail_hero_version_name"),
            )
        if self.intake_created_at is not None:
            if not isinstance(self.intake_created_at, datetime):
                raise _invalid("intake_created_at", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
            try:
                created_at = ensure_aware_datetime(self.intake_created_at, field="intake_created_at")
            except (TypeError, ValueError) as exc:
                raise _invalid("intake_created_at", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID) from exc
            object.__setattr__(self, "intake_created_at", created_at)

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        return {
            "product_key": self.product_key,
            "name": self.name,
            "product_type_key": self.product_type_key,
            "status": self.status,
            "revision_id": self.revision_id,
            "revision_number": self.revision_number,
            "style_count": self.style_count,
            "variant_count": self.variant_count,
            "active_variant_count": self.active_variant_count,
            "thumbnail_sha256": self.thumbnail_sha256,
            "thumbnail_hero_version_name": self.thumbnail_hero_version_name,
            "intake_created_at": to_iso8601(self.intake_created_at) if self.intake_created_at else None,
        }


@dataclass(frozen=True, slots=True)
class CatalogProductDetail:
    """商品落地页投影：summary 全部字段 + 按款式展开的变体结构。"""

    product_key: str
    name: str
    product_type_key: str
    status: str
    revision_id: str
    revision_number: int
    style_count: int
    variant_count: int
    active_variant_count: int
    thumbnail_sha256: str | None
    styles: tuple[CatalogStyleView, ...]
    source_description: str | None = None
    thumbnail_hero_version_name: str | None = None
    size_measurements: tuple[SizeMeasurementRecord, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "product_key", clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(self, "name", _require_text(self.name, field="name"))
        object.__setattr__(
            self, "product_type_key", clean_required_token(self.product_type_key, field="product_type_key")
        )
        object.__setattr__(
            self,
            "status",
            _require_optional_status(self.status, field="status", allowed=_PRODUCT_STATUS_VALUES),
        )
        object.__setattr__(self, "revision_id", clean_required_token(self.revision_id, field="revision_id"))
        object.__setattr__(
            self, "revision_number", _require_positive_int(self.revision_number, field="revision_number")
        )
        if not isinstance(self.styles, Sequence) or isinstance(self.styles, (str, bytes)):
            raise _invalid("styles", _REASON_VIEW_INVALID, "styles must be a sequence")
        styles = tuple(self.styles)
        for index, item in enumerate(styles):
            if not isinstance(item, CatalogStyleView):
                raise _invalid(
                    f"styles[{index}]", _REASON_VIEW_INVALID, "styles must contain only style views"
                )
        style_count = _require_non_negative_int(self.style_count, field="style_count")
        variant_count = _require_non_negative_int(self.variant_count, field="variant_count")
        active_variant_count = _require_non_negative_int(
            self.active_variant_count, field="active_variant_count"
        )
        if style_count != len(styles):
            raise _invalid("style_count", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        if variant_count != sum(item.variant_count for item in styles):
            raise _invalid("variant_count", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        if active_variant_count != sum(item.active_variant_count for item in styles):
            raise _invalid("active_variant_count", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        object.__setattr__(self, "styles", styles)
        object.__setattr__(self, "style_count", style_count)
        object.__setattr__(self, "variant_count", variant_count)
        object.__setattr__(self, "active_variant_count", active_variant_count)
        object.__setattr__(
            self, "thumbnail_sha256", _require_optional_sha256(self.thumbnail_sha256, field="thumbnail_sha256")
        )
        if self.thumbnail_hero_version_name is not None:
            object.__setattr__(
                self,
                "thumbnail_hero_version_name",
                _require_text(self.thumbnail_hero_version_name, field="thumbnail_hero_version_name"),
            )
        if self.source_description is not None and not isinstance(self.source_description, str):
            raise _invalid("source_description", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        object.__setattr__(self, "source_description", self.source_description)
        if not isinstance(self.size_measurements, Sequence) or isinstance(
            self.size_measurements, (str, bytes)
        ):
            raise _invalid("size_measurements", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        measurements = tuple(self.size_measurements)
        if any(not isinstance(item, SizeMeasurementRecord) for item in measurements):
            raise _invalid("size_measurements", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        object.__setattr__(self, "size_measurements", measurements)

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        return {
            "product_key": self.product_key,
            "name": self.name,
            "product_type_key": self.product_type_key,
            "status": self.status,
            "revision_id": self.revision_id,
            "revision_number": self.revision_number,
            "style_count": self.style_count,
            "variant_count": self.variant_count,
            "active_variant_count": self.active_variant_count,
            "thumbnail_sha256": self.thumbnail_sha256,
            "thumbnail_hero_version_name": self.thumbnail_hero_version_name,
            "source_description": self.source_description,
            "size_measurements": records_to_public(self.size_measurements),
            "styles": [style.to_public() for style in self.styles],
        }


@dataclass(frozen=True, slots=True)
class CatalogListing:
    """商品列表投影（有序；空库为空元组，入口渲染明确空态）。"""

    items: tuple[CatalogProductSummary, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.items, Sequence) or isinstance(self.items, (str, bytes)):
            raise _invalid("items", _REASON_VIEW_INVALID, "items must be a sequence")
        items = tuple(self.items)
        seen: set[str] = set()
        for index, item in enumerate(items):
            if not isinstance(item, CatalogProductSummary):
                raise _invalid(
                    f"items[{index}]", _REASON_VIEW_INVALID, "items must contain only catalog summaries"
                )
            if item.product_key in seen:
                raise _invalid("items", _REASON_VIEW_INVALID, "items must not repeat a product key")
            seen.add(item.product_key)
        keys = [item.product_key for item in items]
        if keys != sorted(keys):
            raise _invalid("items", _REASON_VIEW_INVALID, "items must be ordered by product key")
        object.__setattr__(self, "items", items)

    def __repr__(self) -> str:
        return _redacted_repr(self)

    def to_public(self) -> dict[str, Any]:
        return {"items": [item.to_public() for item in self.items]}


# ---------------------------------------------------------------------------
# ProductCatalogQueryService（只读 query；授权先于 IO；fail-closed）
# ---------------------------------------------------------------------------


class CatalogSummaryCache(Protocol):
    def read(self, build: Callable[[set[str] | None], CatalogListing]) -> CatalogListing: ...


class ProductCatalogQueryService:
    """商品目录只读查询。可选的列表缓存不参与业务写入和商品详情查询。"""

    __slots__ = ("_metadata", "_catalog", "_products", "_hero_versions", "_summary_cache")

    def __init__(self, *, metadata: object, catalog: object, products: object,
                 hero_versions: object | None = None,
                 summary_cache: CatalogSummaryCache | None = None) -> None:
        _require_dependency(metadata, RevisionMetadataRepository, "metadata")
        _require_dependency(catalog, ProductCatalogRepository, "catalog")
        _require_dependency(products, ProductRevisionReader, "products")
        if hero_versions is not None:
            _require_dependency(hero_versions, CatalogHeroVersionRepository, "hero_versions")
        self._metadata = metadata
        self._catalog = catalog
        self._products = products
        self._hero_versions = hero_versions
        self._summary_cache = summary_cache

    # ------------------------------------------------------------ 查询入口

    def list_products(self, context: object) -> CatalogListing:
        """全部商品的活动 Revision 投影（``product_key`` 升序；空库空列表）。"""
        self._require_read(context)
        if self._summary_cache is not None:
            return self._summary_cache.read(self._list_uncached)
        return self._list_uncached(None)

    def _list_uncached(self, keys: set[str] | None) -> CatalogListing:
        revisions = self._call(self._catalog.list_active_revisions, field="catalog")
        if not isinstance(revisions, Sequence) or isinstance(revisions, (str, bytes)):
            raise _state("catalog", _REASON_REVISION_LIST_INVALID, _MSG_REVISION_LIST_TYPE)
        if keys is not None:
            if not all(isinstance(row, RevisionMetadata) for row in revisions):
                raise _state("catalog", _REASON_REVISION_LIST_INVALID, _MSG_REVISION_LIST_TYPE)
            revisions = tuple(row for row in revisions if row.product_key in keys)
        initial_created_at = self._list_initial_revision_created_at()
        items: list[CatalogProductSummary] = []
        hero_rows: Mapping[str, Sequence[object]] | None = None
        if self._hero_versions is not None:
            batch = getattr(self._hero_versions, "list_for_products", None)
            if callable(batch):
                keys = tuple(raw.product_key for raw in revisions if isinstance(raw, RevisionMetadata))
                hero_rows = self._call(batch, keys, field="hero_versions")
                if not isinstance(hero_rows, Mapping):
                    raise _state("hero_versions", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
                if set(hero_rows) != set(keys) or any(
                    not isinstance(value, Sequence) or isinstance(value, (str, bytes))
                    for value in hero_rows.values()
                ):
                    raise _state("hero_versions", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        for raw in revisions:
            if not isinstance(raw, RevisionMetadata):
                raise _state("catalog", _REASON_REVISION_LIST_INVALID, _MSG_REVISION_LIST_TYPE)
            product = self._decode_product(raw)
            if hero_rows is not None:
                items.append(self._build_summary(raw, product, intake_created_at=initial_created_at.get(raw.product_key), hero_versions=hero_rows.get(raw.product_key, ())))
            else:
                items.append(self._build_summary(raw, product, intake_created_at=initial_created_at.get(raw.product_key)))
        return CatalogListing(items=tuple(items))

    def list_classification_products(self, context: object) -> tuple[CatalogClassificationProduct, ...]:
        """分类列表需要的最小投影；仍严格读取并核验每个活动 Revision。"""
        revisions = self.list_classification_identities(context)
        return tuple(self.get_classification_product(raw, context) for raw in revisions)

    def list_classification_identities(self, context: object) -> tuple[RevisionMetadata, ...]:
        """只返回已校验的活动 Revision 身份，供分类先查人工分类。"""
        self._require_read(context)
        revisions = self._call(self._catalog.list_active_revisions, field="catalog")
        if not isinstance(revisions, Sequence) or isinstance(revisions, (str, bytes)):
            raise _state("catalog", _REASON_REVISION_LIST_INVALID, _MSG_REVISION_LIST_TYPE)
        result: list[RevisionMetadata] = []
        seen: set[str] = set()
        for raw in revisions:
            if not isinstance(raw, RevisionMetadata):
                raise _state("catalog", _REASON_REVISION_LIST_INVALID, _MSG_REVISION_LIST_TYPE)
            if not isinstance(raw.product_key, str) or not raw.product_key or not isinstance(raw.revision_id, str) or not raw.revision_id:
                raise _state("catalog", _REASON_REVISION_LIST_INVALID, _MSG_REVISION_LIST_TYPE)
            if raw.product_key in seen:
                raise _state("catalog", _REASON_REVISION_LIST_INVALID, _MSG_REVISION_LIST_TYPE)
            seen.add(raw.product_key)
            result.append(raw)
        return tuple(result)

    def get_classification_product(self, metadata: object, context: object) -> CatalogClassificationProduct:
        """严格读取指定活动身份的建议字段，不缓存也不重新选 Revision。"""
        self._require_read(context)
        if not isinstance(metadata, RevisionMetadata):
            raise _state("metadata", _REASON_METADATA_INVALID, _MSG_METADATA_TYPE)
        product = self._decode_product(metadata)
        return CatalogClassificationProduct(metadata.product_key, product.name.value, product.product_type_key)

    def get_product(self, product_key: object, context: object) -> CatalogProductDetail:
        """单个商品活动 Revision 的落地页投影。

        顺序：清洗 ``product_key`` → 授权 → ``latest`` 恰好一次 → 按
        ``metadata.revision_id`` 严格读取 core.v2 Product → 身份核验 → 结构投影。
        无活动 Revision → 稳定 ``NotFoundError``（``product_missing``）。
        """
        key = clean_required_token(product_key, field="product_key")
        self._require_read(context)
        latest = self._load_latest(key)
        product = self._decode_product(latest)
        return self._build_detail(latest, product)

    # ------------------------------------------------------------ 读取链路

    def _load_latest(self, product_key: str) -> RevisionMetadata:
        """只读一次该商品活动 Revision 元数据（None = 商品不存在）。"""
        value = self._call(self._metadata.latest, product_key, field="metadata")
        if value is None:
            raise NotFoundError(
                _MSG_PRODUCT_MISSING,
                details={"field": "product_key", "reason": _REASON_PRODUCT_MISSING},
            )
        if not isinstance(value, RevisionMetadata):
            raise _state("metadata", _REASON_METADATA_INVALID, _MSG_METADATA_TYPE)
        if value.product_key != product_key:
            raise _state(
                "metadata",
                _REASON_METADATA_MISMATCH,
                _MSG_METADATA_MISMATCH,
                product_key=product_key,
            )
        return value

    def _decode_product(self, metadata: RevisionMetadata) -> Product:
        """用 ``metadata`` 权威身份严格读取 Product（缺失/漂移 fail-closed）。"""
        value = self._call(
            self._products.get,
            metadata.product_key,
            metadata.revision_id,
            field="products",
        )
        if value is None:
            raise _state(
                "products",
                _REASON_REVISION_MISSING,
                _MSG_REVISION_MISSING,
                product_key=metadata.product_key,
            )
        if not isinstance(value, Product):
            raise _state(
                "products",
                _REASON_PRODUCT_INVALID,
                _MSG_PRODUCT_TYPE,
                product_key=metadata.product_key,
            )
        if value.product_key != metadata.product_key:
            raise _state(
                "product",
                _REASON_PRODUCT_KEY_MISMATCH,
                _MSG_PRODUCT_DRIFT,
                product_key=metadata.product_key,
            )
        return value

    @staticmethod
    def _call(fn: Any, *args: object, field: str) -> Any:
        """依赖调用包装：既有稳定 CommerceOpsError 原样透传。

        其余任何异常（含 product-core DomainError 与原始运行时错误）一律转为固定
        稳定 ``InvalidStateError``（details 只含 field + reason，不回显底层异常
        文本），原异常保留为 ``__cause__`` 供受控日志。
        """
        try:
            return fn(*args)
        except CommerceOpsError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 统一转稳定错误，不回显底层文本
            raise _state(field, _REASON_DEPENDENCY_FAILURE, _MSG_DEPENDENCY_FAILURE) from exc

    @staticmethod
    def _require_read(context: object) -> None:
        """固定要求 Capability.READ（查询的唯一授权基础；先于任何 IO）。"""
        if not isinstance(context, ExecutionContext):
            raise _invalid("context", _REASON_REQUEST_INVALID, _MSG_CONTEXT_TYPE)
        if not context.has_capability(Capability.READ):
            raise PermissionDeniedError(
                _MSG_READ_CAPABILITY,
                details={"reason": _REASON_READ_REQUIRED},
            )

    # ------------------------------------------------------------ 结构投影

    def _build_summary(
        self, metadata: RevisionMetadata, product: Product, *, intake_created_at: datetime | None = None,
        hero_versions: Sequence[object] | None = None,
    ) -> CatalogProductSummary:
        """严格投影为列表项（结构违约 fail-closed）。"""
        try:
            styles = tuple(self._build_style(style) for style in product.styles)
            _require_unique(styles, product_key=metadata.product_key)
            thumbnail_sha256, thumbnail_name = self._select_thumbnail_info(
                product, metadata.product_key, versions_override=hero_versions
            )
            return CatalogProductSummary(
                product_key=metadata.product_key,
                name=product.name.value,
                product_type_key=product.product_type_key,
                status=product.status.value,
                revision_id=metadata.revision_id,
                revision_number=metadata.revision_number,
                style_count=len(styles),
                variant_count=sum(style.variant_count for style in styles),
                active_variant_count=sum(style.active_variant_count for style in styles),
                thumbnail_sha256=thumbnail_sha256,
                thumbnail_hero_version_name=thumbnail_name,
                intake_created_at=intake_created_at,
            )
        except InvalidArgumentError as exc:
            raise _state(
                "view",
                _REASON_VIEW_INVALID,
                _MSG_VIEW_INVALID,
                product_key=metadata.product_key,
            ) from exc

    def _list_initial_revision_created_at(self) -> Mapping[str, datetime | None]:
        """调用可选批量 Port；旧目录 Repository 保留 None 回退，不逐商品查询。"""
        if not isinstance(self._catalog, ProductCatalogIntakeTimeRepository):
            return {}
        rows = self._call(
            self._catalog.list_initial_revision_created_at,
            field="catalog",
        )
        if not isinstance(rows, Mapping):
            raise _state("catalog", _REASON_REVISION_LIST_INVALID, _MSG_REVISION_LIST_TYPE)
        result: dict[str, datetime | None] = {}
        for product_key, value in rows.items():
            if not isinstance(product_key, str):
                raise _state("catalog", _REASON_REVISION_LIST_INVALID, _MSG_REVISION_LIST_TYPE)
            if value is not None:
                if not isinstance(value, datetime):
                    raise _state("catalog", _REASON_REVISION_LIST_INVALID, _MSG_REVISION_LIST_TYPE)
                try:
                    value = ensure_aware_datetime(value, field="intake_created_at")
                except (TypeError, ValueError) as exc:
                    raise _state("catalog", _REASON_REVISION_LIST_INVALID, _MSG_REVISION_LIST_TYPE) from exc
            result[product_key] = value
        return result

    def _build_detail(
        self, metadata: RevisionMetadata, product: Product
    ) -> CatalogProductDetail:
        """严格投影为落地页结构（结构违约 fail-closed）。"""
        try:
            styles = tuple(self._build_style(style) for style in product.styles)
            _require_unique(styles, product_key=metadata.product_key)
            thumbnail_sha256, thumbnail_name = self._select_thumbnail_info(
                product, metadata.product_key
            )
            return CatalogProductDetail(
                product_key=metadata.product_key,
                name=product.name.value,
                product_type_key=product.product_type_key,
                status=product.status.value,
                revision_id=metadata.revision_id,
                revision_number=metadata.revision_number,
                style_count=len(styles),
                variant_count=sum(style.variant_count for style in styles),
                active_variant_count=sum(style.active_variant_count for style in styles),
                thumbnail_sha256=thumbnail_sha256,
                thumbnail_hero_version_name=thumbnail_name,
                source_description=product.source_description,
                size_measurements=product.size_measurements,
                styles=styles,
            )
        except InvalidArgumentError as exc:
            raise _state(
                "view",
                _REASON_VIEW_INVALID,
                _MSG_VIEW_INVALID,
                product_key=metadata.product_key,
            ) from exc

    def _select_thumbnail(self, product: Product, product_key: str) -> str | None:
        """返回商品库缩略图 SHA；无有效 READY Hero 时返回 ``None``。"""
        return self._select_thumbnail_info(product, product_key)[0]

    def _select_thumbnail_info(
        self, product: Product, product_key: str, *, versions_override: Sequence[object] | None = None
    ) -> tuple[str | None, str | None]:
        """按 V2 10.4 选择最近完成 READY 主图版本的首张有效绑定。

        ``updated_at`` 表示版本完成/最后一次状态更新时间；排序稳定，时间相同
        保留 Repository 输入顺序。Product 的活动 Variant 顺序决定绑定选择，绑定
        元组顺序决定同一 Variant 的首张媒体。详情图与 Gallery 不参与回退，避免
        把不同语义的媒体混作商品库封面。
        """
        if self._hero_versions is None:
            return None, None
        # 惰性导入避免 media.hero → product 包导出 → catalog 的初始化环。
        from ..media.hero import HeroVersion, HeroVersionStatus

        versions = versions_override if versions_override is not None else self._call(self._hero_versions.list, product_key, field="hero_versions")
        if not isinstance(versions, Sequence) or isinstance(versions, (str, bytes)):
            raise _state("hero_versions", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        active_ids = tuple(
            variant.variant_id
            for style in product.styles if style.status is ItemStatus.ACTIVE
            for variant in style.variants if variant.status is ItemStatus.ACTIVE
        )
        for version in versions:
            if not isinstance(version, HeroVersion):
                raise _state("hero_versions", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
            if version.product_key != product_key:
                raise _state("hero_versions", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
            if any(not isinstance(binding, HeroVersionBinding) for binding in version.bindings):
                raise _state("hero_versions", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        ready = [version for version in versions if version.status is HeroVersionStatus.READY]
        # Python sort is stable: equal updated_at values retain repository order,
        # matching product_detail.js ``readyVersionsNewestFirst``.
        ready.sort(key=lambda item: getattr(item, "updated_at", getattr(item, "created_at", None)), reverse=True)
        for version in ready:
            from core.v2.media_identity import product_media_groups
            bindings = version.resolved_bindings(product_media_groups(product))
            for variant_id in active_ids:
                for binding in bindings:
                    if getattr(binding, "variant_id", None) != variant_id:
                        continue
                    sha256 = getattr(binding, "sha256", None)
                    if isinstance(sha256, str) and _SHA256_RE.fullmatch(sha256):
                        return sha256, version.version_name
        return None, None

    @staticmethod
    def _build_style(style: object) -> CatalogStyleView:
        """core.v2 Style → ``CatalogStyleView``（保持 Product 原顺序）。"""
        variants = tuple(_build_variant(variant) for variant in style.variants)
        return CatalogStyleView(
            style_id=style.style_id,
            style_key=style.style_key,
            name=style.name.value,
            status=style.status.value,
            variant_count=len(variants),
            active_variant_count=(
                sum(1 for item in variants if item.status == "active")
                if style.status is ItemStatus.ACTIVE
                else 0
            ),
            variants=variants,
        )


def _build_variant(variant: object) -> CatalogVariantView:
    """core.v2 Variant → ``CatalogVariantView``（维度只含已填写项）。"""
    dims = variant.dimensions
    media_refs = variant.detail_media_refs
    return CatalogVariantView(
        variant_id=variant.variant_id,
        variant_key=variant.variant_key,
        name=(variant.name.value if variant.name is not None else None),
        status=variant.status.value,
        color=dims.color,
        size=dims.size,
        media_count=len(media_refs),
        thumbnail_sha256=(media_refs[0].sha256 if media_refs else None),
    )


def _require_unique(styles: tuple[CatalogStyleView, ...], *, product_key: str) -> None:
    """重复 style_id / style_key / variant_id 一律 fail-closed（不静默去重）。"""
    style_ids: set[str] = set()
    style_keys: set[str] = set()
    variant_ids: set[str] = set()
    for style in styles:
        if style.style_id in style_ids or style.style_key in style_keys:
            raise _invalid("styles", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
        style_ids.add(style.style_id)
        style_keys.add(style.style_key)
        for variant in style.variants:
            if variant.variant_id in variant_ids:
                raise _invalid("variants", _REASON_VIEW_INVALID, _MSG_VIEW_INVALID)
            variant_ids.add(variant.variant_id)


def _select_thumbnail(product: Product) -> str | None:
    """确定性缩略图引用：活动 Variant 中首个有详情图的项，其次归档 Variant。

    只读取活动 Revision 已解码的 ``detail_media_refs``；本函数**不**判断“主图 /
    默认图”，也不访问任何 Repository 或媒体存储。全部 Variant 无详情图 → None。
    """
    fallback: str | None = None
    for style in product.styles:
        active_style = style.status is ItemStatus.ACTIVE
        for variant in style.variants:
            refs: tuple[MediaRef, ...] = tuple(variant.detail_media_refs)
            if not refs:
                continue
            sha = refs[0].sha256
            if active_style and variant.status is ItemStatus.ACTIVE:
                return sha
            if fallback is None:
                fallback = sha
    return fallback
