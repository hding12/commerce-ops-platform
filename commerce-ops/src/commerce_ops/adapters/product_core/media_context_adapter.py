"""commerce-ops ↔ product-core 媒体只读上下文适配器（S4-02C3）。

把 product-core 的 V2 Product Revision（``core.v2`` 模型，经注入最小 reader
**严格解码**）与 commerce-ops ``RevisionMetadataRepository`` 组合为媒体服务
（Product Gallery / Hero 主图版本）只读消费的统一上下文：

- ``exists(product_key)``（结构 conform ``gallery_service.ProductExistenceQuery``）
  与 ``get_context(product_key)``（结构 conform
  ``hero_service.HeroProductContextQuery``）：每次调用**只**读取一次该 Product 的
  ``latest`` RevisionMetadata；latest 缺失分别返回 False / None。
- latest 存在时先核验 ``metadata.product_key`` 与请求一致，再**只用**
  ``metadata.revision_id`` 经注入最小 Product Revision reader 严格读取 Product；
  Product 缺失（reader 返回 None）、坏类型或 ``product_key`` 身份漂移一律
  fail-closed 抛稳定错误，**绝不**伪装成「Product 不存在」。
- ``exists`` 只有在严格 Product 解码与身份核验全部通过后才返回 True——不能仅凭
  数据库存在 RevisionMetadata 行判定存在。
- ``get_context`` 返回 ``HeroProductContext``：``variant_ids`` = Product 全部
  Style 下全部已知 Variant（含 inactive/archived），``active_variant_ids`` =
  Style 与 Variant 均为 ``ItemStatus.ACTIVE`` 的 Variant 子集；重复 variant_id、
  坏状态、结构违约或上下文构造失败一律 fail-closed，不静默去重或修复。
- 不读取 current/default Hero、渠道平台、文件路径或媒体字节；**零写入、零自有
  IO**：本模块不读取环境/路径/SQLite/Files/媒体，不调用 Repository 写方法，可
  安全导入；运行时数据根与写门禁由上层编排。

构造与错误模型：

- 依赖全部构造期注入并按 runtime_checkable Protocol 验证（``metadata`` =
  ``RevisionMetadataRepository``；``products`` = 最小 ``ProductRevisionReader``，
  ``get`` 签名与 ``ProductCoreRevisionAdapter.get`` 对齐，组合根可直接注入该
  适配器）；**不导入**具体 SQLite/Files 实现或 codec 模块。
- 错误使用 ``application.contracts`` 稳定 ``CommerceOpsError``：message 为静态
  文本，details 只含固定 ``field``/``reason``；公开输出（str/to_public/repr）
  不回显非法 product_key、revision_id、variant_id 或底层异常文本。依赖抛出的
  既有稳定 CommerceOpsError 原样透传；其余异常（含 product-core DomainError）
  统一转为固定稳定错误（原异常经 ``__cause__`` 保留给受控日志，不进公开输出）。
"""

from __future__ import annotations

from core.v2.media_identity import media_group_id

import re
from typing import Any, Final, Protocol, runtime_checkable

from core.v2 import ItemStatus, Product, Style, Variant

from commerce_ops.application.contracts import (
    CommerceOpsError,
    InvalidArgumentError,
    InvalidStateError,
    RevisionMetadata,
    RevisionMetadataRepository,
)
from commerce_ops.application.media.hero_service import HeroProductContext

# ---------------------------------------------------------------------------
# 冻结常量 / 稳定 reason（新增须 Codex 审核；错误不回显任何输入正文）
# ---------------------------------------------------------------------------

#: 构造期依赖不满足注入合同。
_REASON_DEPENDENCY_INVALID: Final[str] = "dependency_invalid"
#: 请求 product_key 参数类型/形状非法。
_REASON_PRODUCT_KEY_INVALID: Final[str] = "product_key_invalid"
#: latest 返回类型违约（非 RevisionMetadata）。
_REASON_METADATA_INVALID: Final[str] = "metadata_invalid"
#: metadata.product_key / 解码 Product.product_key 与预期身份不一致（漂移）。
_REASON_PRODUCT_KEY_MISMATCH: Final[str] = "product_key_mismatch"
#: latest 存在但权威 Product Revision 缺失（reader 返回 None）。
_REASON_REVISION_MISSING: Final[str] = "revision_missing"
#: reader 返回类型违约（非 core.v2 Product 或缺失 product_key）。
_REASON_PRODUCT_INVALID: Final[str] = "product_invalid"
#: 解码 Product 内部结构违约（子对象类型/集合违约）。
_REASON_INVALID_STRUCTURE: Final[str] = "invalid_structure"
#: 解码 Product 出现重复 variant_id。
_REASON_DUPLICATE_VARIANT_ID: Final[str] = "duplicate_variant_id"
#: 解码 Product 的 Style/Variant 状态不是 ItemStatus 成员。
_REASON_INVALID_STATUS: Final[str] = "invalid_status"
#: 依赖调用抛出的非稳定异常（原异常经 __cause__ 保留给受控日志）。
_REASON_DEPENDENCY_FAILURE: Final[str] = "dependency_failure"

#: 固定公开 message（静态文本；不回显 product_key/revision_id/variant_id）。
_MSG_METADATA_TYPE: Final[str] = \
    "the revision metadata repository returned an invalid value"
_MSG_METADATA_MISMATCH: Final[str] = \
    "the latest revision metadata does not match the requested product"
_MSG_REVISION_MISSING: Final[str] = \
    "the authoritative product revision is missing for the latest metadata"
_MSG_PRODUCT_TYPE: Final[str] = \
    "the product revision reader returned an invalid value"
_MSG_PRODUCT_DRIFT: Final[str] = \
    "the decoded product identity does not match its revision metadata"
_MSG_STRUCTURE: Final[str] = \
    "the decoded product structure is invalid"
_MSG_DUPLICATE: Final[str] = \
    "the decoded product contains duplicate variant identities"
_MSG_STATUS: Final[str] = \
    "the decoded product contains an invalid item status"
_MSG_DEPENDENCY_FAILURE: Final[str] = \
    "the product context dependency failed"

_CONTROL_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")


@runtime_checkable
class ProductRevisionReader(Protocol):
    """最小 Product Revision 只读 reader Port（组合根注入）。

    ``get`` 签名与 ``ProductCoreRevisionAdapter.get`` 对齐：按
    ``(product_key, revision_id)`` 返回严格解码的 ``core.v2 Product``；不存在
    返回 None，损坏/身份违约由实现 fail-closed（本适配器仍复核返回值类型与
    ``product_key`` 身份）。只读、无写入；本模块不导入具体实现。
    """

    def get(self, product_key: str, revision_id: str) -> Product | None:
        """读取指定 Revision 的严格 Product；不存在返回 None。"""


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    """稳定 InvalidArgumentError（details 只含 field + reason，不回显输入值）。"""
    return InvalidArgumentError(message, details={"field": field,
                                                   "reason": reason})


def _state(field: str, reason: str, message: str) -> InvalidStateError:
    """稳定 InvalidStateError（依赖违约/身份漂移；details 只含固定 field+reason）。"""
    return InvalidStateError(message, details={"field": field, "reason": reason})


def _require_dependency(value: object, protocol: type[Any], field: str) -> None:
    """构造期注入类型校验（稳定错误，不回显输入值）。"""
    if not isinstance(value, protocol):
        raise _invalid(
            field, _REASON_DEPENDENCY_INVALID,
            f"the media product context adapter requires a {field} dependency")


def _clean_product_key(value: object) -> str:
    """请求 product_key：非空、无控制字符（语义与合同层 token 清洗一致）。

    失败抛稳定 ``InvalidArgumentError``（details 只含 field/reason，不回显输入
    正文）；任何后续错误（漂移/缺失/违约）都不再回显该值。
    """
    if not isinstance(value, str):
        raise _invalid("product_key", _REASON_PRODUCT_KEY_INVALID,
                       "product_key must be a string")
    stripped = value.strip()
    if not stripped:
        raise _invalid("product_key", _REASON_PRODUCT_KEY_INVALID,
                       "product_key must not be empty")
    if _CONTROL_RE.search(stripped) is not None:
        raise _invalid("product_key", _REASON_PRODUCT_KEY_INVALID,
                       "product_key must not contain control characters")
    return stripped


class MediaProductContextAdapter:
    """媒体服务使用的 product-core 只读上下文适配器（无自有 IO）。

    构造注入两个最小只读 Port：

    - ``metadata``：``RevisionMetadataRepository``（只读 ``latest``）。
    - ``products``：``ProductRevisionReader``（严格 Product Revision 解码）。

    同一实例同时实现 ``ProductExistenceQuery.exists`` 与
    ``HeroProductContextQuery.get_context`` 两个媒体只读查询形状；每次调用独立
    完成「latest 元数据 → 严格 Product 解码 → 身份核验」链路，不缓存、不共享
    状态。所有失败走稳定 ``CommerceOpsError``；本对象自身不执行任何写入。
    """

    __slots__ = ("_metadata", "_products")

    def __init__(
        self,
        *,
        metadata: RevisionMetadataRepository,
        products: ProductRevisionReader,
    ) -> None:
        _require_dependency(metadata, RevisionMetadataRepository, "metadata")
        _require_dependency(products, ProductRevisionReader, "products")
        self._metadata = metadata
        self._products = products

    # ------------------------------------------------------------ 查询入口

    def exists(self, product_key: object) -> bool:
        """该 Product 是否存在（latest 缺失 → False；其余违约 fail-closed）。

        只读取一次该 Product 的 latest RevisionMetadata；latest 存在时必须完成
        严格 Product 解码与 ``product_key`` 身份核验后才返回 True，不能仅凭
        元数据行判定存在。不读取 current/default Hero、平台、路径或媒体字节。
        """
        key = _clean_product_key(product_key)
        latest = self._load_latest(key)
        if latest is None:
            return False
        self._read_product(latest)
        return True

    def get_context(self, product_key: object) -> HeroProductContext | None:
        """该 Product 的 Hero 活动上下文（latest 缺失 → None；违约 fail-closed）。

        返回 ``HeroProductContext``：``variant_ids`` 含全部 Style 下全部已知
        Variant（含 inactive/archived），``active_variant_ids`` 只含 Style 与
        Variant 均为 ``ItemStatus.ACTIVE`` 的 Variant；重复 variant_id、坏状态、
        结构违约或上下文构造失败一律 fail-closed，不静默去重或修复。
        """
        key = _clean_product_key(product_key)
        latest = self._load_latest(key)
        if latest is None:
            return None
        product = self._read_product(latest)
        return _build_context(product)

    # ------------------------------------------------------------ 读取链路

    def _load_latest(self, product_key: str) -> RevisionMetadata | None:
        """只读取一次该 Product 的 latest RevisionMetadata。

        返回 None = 无修订（Product 不存在）；latest 返回类型违约或
        ``product_key`` 与请求不一致（身份漂移）一律 fail-closed —— 漂移绝不
        伪装成「无修订」，也**不**继续用漂移行读取 Product。
        """
        value = self._call(self._metadata.latest, product_key, field="metadata")
        if value is None:
            return None
        if not isinstance(value, RevisionMetadata):
            raise _state("metadata", _REASON_METADATA_INVALID,
                         _MSG_METADATA_TYPE)
        if value.product_key != product_key:
            raise _state("metadata", _REASON_PRODUCT_KEY_MISMATCH,
                         _MSG_METADATA_MISMATCH)
        return value

    def _read_product(self, metadata: RevisionMetadata) -> Product:
        """用 ``metadata.revision_id`` 严格读取 Product（缺失/坏类型/漂移 fail-closed）。

        只信任 ``metadata.product_key`` / ``metadata.revision_id``（不使用调用方
        提供的修订身份）；reader 返回 None（权威 Revision 缺失）、非 core.v2
        Product 或解码 Product 的 ``product_key`` 与元数据不一致，都抛稳定
        ``InvalidStateError``，**不**伪装成 Product 不存在。
        """
        value = self._call(
            self._products.get,
            metadata.product_key,
            metadata.revision_id,
            field="products",
        )
        if value is None:
            raise _state("products", _REASON_REVISION_MISSING,
                         _MSG_REVISION_MISSING)
        if not isinstance(value, Product):
            raise _state("products", _REASON_PRODUCT_INVALID,
                         _MSG_PRODUCT_TYPE)
        decoded_key = getattr(value, "product_key", None)
        if not isinstance(decoded_key, str) \
                or decoded_key != metadata.product_key:
            raise _state("product", _REASON_PRODUCT_KEY_MISMATCH,
                         _MSG_PRODUCT_DRIFT)
        return value

    @staticmethod
    def _call(fn: Any, *args: object, field: str) -> Any:
        """依赖调用包装：既有稳定 CommerceOpsError 原样透传。

        其余任何异常（含 product-core DomainError 与原始运行时错误）一律转为
        固定稳定 ``InvalidStateError``（details 只含 field + reason，不回显底层
        异常文本），原异常保留为 ``__cause__`` 供受控日志；绝不把非稳定异常或
        其正文泄漏给调用方。
        """
        try:
            return fn(*args)
        except CommerceOpsError:
            raise
        except Exception as exc:
            raise InvalidStateError(
                _MSG_DEPENDENCY_FAILURE,
                details={"field": field, "reason": _REASON_DEPENDENCY_FAILURE},
            ) from exc


def _build_context(product: Product) -> HeroProductContext:
    """严格解码 Product → ``HeroProductContext``（结构违约 fail-closed）。

    遍历全部 Style/Variant：``known`` 收集全部已知 variant_id（含 archived），
    ``active`` 只收集 Style 与 Variant 均为 ``ItemStatus.ACTIVE`` 的 variant_id。
    任何重复 variant_id、非 ItemStatus 状态或结构违约（子对象类型/集合违约）
    立即抛稳定错误，**不**静默去重、跳过或修复；最终经 ``HeroProductContext``
    构造（构造失败同样 fail-closed，错误稳定且不回显值）。
    """
    styles = getattr(product, "styles", None)
    if not isinstance(styles, tuple):
        raise _state("product", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
    known: list[str] = []
    active: list[str] = []
    seen: set[str] = set()
    for style in styles:
        if not isinstance(style, Style):
            raise _state("product", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
        if not isinstance(style.status, ItemStatus):
            raise _state("styles", _REASON_INVALID_STATUS, _MSG_STATUS)
        variants = getattr(style, "variants", None)
        if not isinstance(variants, tuple):
            raise _state("product", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
        for variant in variants:
            if not isinstance(variant, Variant):
                raise _state("product", _REASON_INVALID_STRUCTURE,
                             _MSG_STRUCTURE)
            variant_id = getattr(variant, "variant_id", None)
            if not isinstance(variant_id, str):
                raise _state("product", _REASON_INVALID_STRUCTURE,
                             _MSG_STRUCTURE)
            if variant_id in seen:
                raise _state("variant_ids", _REASON_DUPLICATE_VARIANT_ID,
                             _MSG_DUPLICATE)
            if not isinstance(variant.status, ItemStatus):
                raise _state("variants", _REASON_INVALID_STATUS, _MSG_STATUS)
            seen.add(variant_id)
            known.append(variant_id)
            if style.status is ItemStatus.ACTIVE \
                    and variant.status is ItemStatus.ACTIVE:
                active.append(variant_id)
    if any(not isinstance(getattr(style, "style_id", None), str) or any(not hasattr(v, "dimensions") for v in style.variants) for style in product.styles):
        raise _state("product", _REASON_INVALID_STRUCTURE, _MSG_STRUCTURE)
    return HeroProductContext(
        product_key=product.product_key,
        variant_ids=frozenset(known),
        active_variant_ids=frozenset(active),
        variant_groups={v.variant_id: media_group_id(style.style_id, v) for style in product.styles if style.status is ItemStatus.ACTIVE for v in style.variants if v.status is ItemStatus.ACTIVE},
    )


__all__ = ["MediaProductContextAdapter", "ProductRevisionReader"]
