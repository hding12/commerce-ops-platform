"""core.v2 Variant 详情图纯领域操作（S4-01A）。

角色与冻结边界（本模块不改动 S2-01A/B1/C1 与 S2-01B3 既有冻结合同）：

- 只提供**纯内存、无 IO** 的不可变操作，消费 S2-01A 冻结的
  ``Product``/``Style``/``Variant``/``MediaRef`` 只读模型：按 ``variant_id``
  整体有序设置、按索引替换、``from_index``/``to_index`` 重排，以及把同一
  有序媒体列表**显式应用到全部活动 Variant** 的批量写入。每次调用返回**新
  Product**；输入 Product 与媒体引用序列保持深度等价（不原地修改、不复制
  媒体文件、不写 Blob/Revision/持久化）。
- “活动 Variant”（唯一可写目标）＝ ACTIVE Style 内的 ACTIVE Variant，即 V2
  “有效活动”（与 S2-04C2 apply 的 ``_active_variant_items`` 口径一致）。归档
  Style 遮蔽其子 Variant，归档 Style/Variant 一律不是可写目标：单变体操作对
  它们 fail-closed，批量操作**永不触碰**它们。
- 详情图列表语义（V2 设计 10.1/10.2）：每个 Variant 持有一份**显式、有序**的
  ``detail_media_refs``（无隐藏继承、无 Product 级唯一公共列表）。“应用到
  全部活动 Variant”只是对每个目标 Variant 物化同一份显式绑定（批量写入），
  不是隐式继承。同一 ``MediaRef`` 可复用于多个 Variant（同一 Variant 内重复
  出现也允许）；调用方给定顺序与重复项**逐字保留**：不隐式去重、不排序、
  不改名、不派生任何媒体事实。空列表是合法的“尚无详情图”编辑态——媒体
  最低数量/证据门槛属 Product Type Validator 与 Apply 阶段（S2-01B3/V2
  10.4），不在本模块。
- 详情图独立于主图版本，不随 Hero Version 切换；本模块不引入 media_control
  的 listing/color/size bucket、active hero 或“当前主图”语义。Product 级
  生命周期（ACTIVE/STOPPING/STOPPED/ARCHIVED）不改变“有效活动”口径，与
  既有 archive/restore/rename 操作一致，本模块不新增商品级状态门。

错误边界（全部为 core.v2 稳定 ``DomainError`` 家族）：

- 公开错误一律使用**固定** ``field``/``reason``/``message``；``message``、
  ``details``、``str()``/``repr()`` 均**不回显** product_key、variant_id、
  style_key、文件名、SHA 正文或任何输入值。
- 参数类型错误 → ``InvalidArgumentError``，reason ``invalid_type``。
- 未知 ``variant_id`` → ``InvalidArgumentError``（reason ``unknown_variant``）。
- 目标为归档 Variant（自身状态 ARCHIVED）→ ``InvalidStateError``（reason
  ``variant_archived``）；目标位于归档 Style（子状态位即使 ACTIVE 也被遮蔽）
  → ``InvalidStateError``（reason ``style_archived``）。
- 非法索引（非 int、bool、负数、越界，或列表为空时任意索引）→
  ``InvalidArgumentError``，reason ``invalid_index``。
- 批量显式目标为空序列 → ``InvalidArgumentError``（reason ``empty_target``）；
  含重复 ``variant_id`` → ``InvalidArgumentError``（reason
  ``duplicate_variant``，重复属集合形状错误，先于逐目标未知/归档检查）；
  默认“全部活动”目标解析为空集（构造性合法 Product 恒含 ≥1 个有效活动
  Variant，属防御分支）→ ``InvalidStateError``（reason
  ``no_active_variants``）。

本模块只使用 Python 标准库与 core.v2 内部冻结模块（enums/errors/models），
不导入 media_control / product_types / runtime / 存储 / 网络模块。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Final

from .enums import ItemStatus
from .errors import InvalidArgumentError, InvalidStateError
from .models import MediaRef, Product, Style, Variant
from .media_identity import media_group_id

# ---------------------------------------------------------------------------
# 固定 reason 受控词表（details["reason"]；新增须 Codex 审核）
# ---------------------------------------------------------------------------

REASON_INVALID_TYPE: Final[str] = "invalid_type"
REASON_UNKNOWN_VARIANT: Final[str] = "unknown_variant"
REASON_VARIANT_ARCHIVED: Final[str] = "variant_archived"
REASON_STYLE_ARCHIVED: Final[str] = "style_archived"
REASON_INVALID_INDEX: Final[str] = "invalid_index"
REASON_EMPTY_TARGET: Final[str] = "empty_target"
REASON_DUPLICATE_VARIANT: Final[str] = "duplicate_variant"
REASON_NO_ACTIVE_VARIANTS: Final[str] = "no_active_variants"

#: 固定公开 message（不含任何用户输入/内容；保持稳定便于消费方匹配）。
_MSG_PRODUCT_TYPE: Final[str] = "product must be a Product object"
_MSG_ID_TYPE: Final[str] = "variant id must be a string"
_MSG_UNKNOWN_VARIANT: Final[str] = "unknown variant id"
_MSG_VARIANT_ARCHIVED: Final[str] = \
    "cannot edit detail media of an archived variant"
_MSG_STYLE_ARCHIVED: Final[str] = \
    "cannot edit detail media of a variant under an archived style"
_MSG_MEDIA_SEQ_TYPE: Final[str] = \
    "media refs must be an iterable of MediaRef objects"
_MSG_MEDIA_ITEM_TYPE: Final[str] = \
    "media refs must contain only MediaRef objects"
_MSG_MEDIA_REF_TYPE: Final[str] = "media ref must be a MediaRef object"
_MSG_INDEX_TYPE: Final[str] = "detail media index must be an integer"
_MSG_INDEX_RANGE: Final[str] = "detail media index is out of range"
_MSG_IDS_TYPE: Final[str] = \
    "variant ids must be an iterable of variant id strings"
_MSG_EMPTY_TARGET: Final[str] = \
    "apply detail media requires at least one target variant"
_MSG_DUPLICATE_VARIANT: Final[str] = \
    "variant ids must not contain duplicate variant ids"
_MSG_NO_ACTIVE_VARIANTS: Final[str] = \
    "product has no active variant to apply detail media to"


# ---------------------------------------------------------------------------
# 参数校验助手（fail-closed：类型错误先于语义错误，固定 field/reason）
# ---------------------------------------------------------------------------


def _require_product(product: object) -> None:
    if not isinstance(product, Product):
        raise InvalidArgumentError(_MSG_PRODUCT_TYPE, field="product",
                                   details={"reason": REASON_INVALID_TYPE})


def _require_variant_id(variant_id: object) -> None:
    if not isinstance(variant_id, str):
        raise InvalidArgumentError(_MSG_ID_TYPE, field="variant_id",
                                   details={"reason": REASON_INVALID_TYPE})


def _clean_media_refs(media_refs: object) -> tuple[MediaRef, ...]:
    if isinstance(media_refs, (str, bytes, bytearray)) \
            or not isinstance(media_refs, Iterable):
        raise InvalidArgumentError(_MSG_MEDIA_SEQ_TYPE,
                                   field="detail_media_refs",
                                   details={"reason": REASON_INVALID_TYPE})
    items: list[MediaRef] = []
    for item in media_refs:
        if not isinstance(item, MediaRef):
            raise InvalidArgumentError(_MSG_MEDIA_ITEM_TYPE,
                                       field="detail_media_refs",
                                       details={"reason": REASON_INVALID_TYPE})
        items.append(item)
    return tuple(items)


def _require_media_ref(media_ref: object) -> None:
    if not isinstance(media_ref, MediaRef):
        raise InvalidArgumentError(_MSG_MEDIA_REF_TYPE, field="media_ref",
                                   details={"reason": REASON_INVALID_TYPE})


def _clean_index(index: object, *, field: str, size: int) -> int:
    if type(index) is not int or isinstance(index, bool):
        raise InvalidArgumentError(_MSG_INDEX_TYPE, field=field,
                                   details={"reason": REASON_INVALID_TYPE})
    if index < 0 or index >= size:
        raise InvalidArgumentError(_MSG_INDEX_RANGE, field=field,
                                   details={"reason": REASON_INVALID_INDEX})
    return index


def _clean_variant_ids(variant_ids: object) -> tuple[object, ...]:
    if isinstance(variant_ids, (str, bytes, bytearray)) \
            or not isinstance(variant_ids, Iterable):
        raise InvalidArgumentError(_MSG_IDS_TYPE, field="variant_ids",
                                   details={"reason": REASON_INVALID_TYPE})
    return tuple(variant_ids)


# ---------------------------------------------------------------------------
# 定位与活动检查
# ---------------------------------------------------------------------------


def _locate(product: Product, variant_id: str) -> tuple[Style, Variant]:
    """按 ``variant_id`` 精确查找（Product 内 variant_id 唯一，模型已保证）。"""
    for style in product.styles:
        for variant in style.variants:
            if variant.variant_id == variant_id:
                return style, variant
    raise InvalidArgumentError(_MSG_UNKNOWN_VARIANT, field="variant_id",
                               details={"reason": REASON_UNKNOWN_VARIANT})


def _require_editable(style: Style, variant: Variant) -> None:
    """可写目标＝有效活动（ACTIVE Style 内 ACTIVE Variant）；否则 fail-closed。"""
    if variant.status is not ItemStatus.ACTIVE:
        raise InvalidStateError(_MSG_VARIANT_ARCHIVED, field="variant_id",
                                details={"reason": REASON_VARIANT_ARCHIVED})
    if style.status is not ItemStatus.ACTIVE:
        raise InvalidStateError(_MSG_STYLE_ARCHIVED, field="variant_id",
                                details={"reason": REASON_STYLE_ARCHIVED})


# ---------------------------------------------------------------------------
# 不可变重建助手（只替换目标详情图列表，其余对象逐字复用）
# ---------------------------------------------------------------------------


def _variant_with_media(variant: Variant,
                        media_refs: tuple[MediaRef, ...]) -> Variant:
    return Variant(
        variant.variant_id, variant.variant_key,
        legacy_key=variant.legacy_key,
        name=variant.name,
        status=variant.status,
        dimensions=variant.dimensions,
        fields=variant.fields,
        sku=variant.sku,
        detail_media_refs=media_refs,
    )


def _style_with_variants(style: Style,
                         variants: tuple[Variant, ...]) -> Style:
    return Style(
        style.style_id, style.style_key, name=style.name,
        status=style.status, fields=style.fields, variants=variants, shared_detail_media=style.shared_detail_media,
    )


def _rebuilt_product(product: Product,
                     styles: tuple[Style, ...]) -> Product:
    return Product(
        product.product_id, product.product_key,
        name=product.name,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version,
        legacy_key=product.legacy_key,
        status=product.status,
        fields=product.fields,
        styles=styles,
        supplementary_facts=product.supplementary_facts,
        source_description=product.source_description,
        size_measurements=product.size_measurements,
    )


def _product_with_variant_media(
        product: Product, variant_id: str,
        media_refs: tuple[MediaRef, ...]) -> Product:
    """重建只含目标 Variant 新详情图列表的 Product（目标须有效活动）。"""
    style_item, variant_item = _locate(product, variant_id)
    _require_editable(style_item, variant_item)
    if media_group_id(style_item.style_id, variant_item) in style_item.shared_detail_media:
        raise InvalidStateError("edit the shared colour image set", field="variant_id", details={"reason": "shared_media_required"})
    replacement = _variant_with_media(variant_item, media_refs)
    new_styles: list[Style] = []
    for style in product.styles:
        if style.style_key == style_item.style_key:
            variants = tuple(
                replacement if v.variant_id == variant_id else v
                for v in style.variants)
            new_styles.append(_style_with_variants(style, variants))
        else:
            new_styles.append(style)
    return _rebuilt_product(product, tuple(new_styles))


# ---------------------------------------------------------------------------
# 公开操作
# ---------------------------------------------------------------------------


def set_variant_detail_media(product: Product, variant_id: str,
                             media_refs: Iterable[MediaRef]) -> Product:
    """按 ``variant_id`` 整体有序设置该 Variant 的详情图列表（返回新 Product）。

    传入序列按给定顺序、含重复项逐字成为新的 ``detail_media_refs``；目标
    必须是有效活动 Variant；其余嵌套对象（含其它 Variant 的媒体列表）逐字
    不变。允许空序列（编辑态清空；最低数量门槛在 Apply 阶段）。
    """
    _require_product(product)
    _require_variant_id(variant_id)
    media = _clean_media_refs(media_refs)
    return _product_with_variant_media(product, variant_id, media)


def replace_detail_media_at(product: Product, variant_id: str,
                            index: int, media_ref: MediaRef) -> Product:
    """按索引替换目标 Variant 详情图列表中单个 ``media_ref``（返回新 Product）。

    ``index`` 必须是 ``0 <= index < len(current)`` 的 int；目标必须是有效活动
    Variant。替换项可为列表中已存在的同一 MediaRef（显式重复保留）。
    """
    _require_product(product)
    _require_variant_id(variant_id)
    _require_media_ref(media_ref)
    style_item, variant_item = _locate(product, variant_id)
    _require_editable(style_item, variant_item)
    idx = _clean_index(index, field="index",
                       size=len(variant_item.detail_media_refs))
    items = list(variant_item.detail_media_refs)
    items[idx] = media_ref
    return _product_with_variant_media(product, variant_id, tuple(items))


def move_variant_detail_media(product: Product, variant_id: str,
                              from_index: int, to_index: int) -> Product:
    """把目标 Variant 详情图列表中 ``from_index`` 项移动到 ``to_index``。

    语义为移除后插入：``list.insert(to_index, list.pop(from_index))``；
    ``from_index``/``to_index`` 均须满足 ``0 <= x < len(current)``（对移动
    后的结果计数）。``from_index == to_index`` 是合法 no-op（仍返回新
    Product，内容逐项等价）。目标必须是有效活动 Variant。
    """
    _require_product(product)
    _require_variant_id(variant_id)
    style_item, variant_item = _locate(product, variant_id)
    _require_editable(style_item, variant_item)
    size = len(variant_item.detail_media_refs)
    source = _clean_index(from_index, field="from_index", size=size)
    target = _clean_index(to_index, field="to_index", size=size)
    items = list(variant_item.detail_media_refs)
    item = items.pop(source)
    items.insert(target, item)
    return _product_with_variant_media(product, variant_id, tuple(items))


def apply_detail_media_to_active_variants(
        product: Product, media_refs: Iterable[MediaRef],
        *, variant_ids: Iterable[str] | None = None) -> Product:
    """把同一有序 ``media_refs`` 显式应用到活动 Variant（批量写入，返回新 Product）。

    - 默认（``variant_ids=None``）＝“应用到全部活动 Variant”：目标为 Product
      内全部**有效活动** Variant（ACTIVE Style 内 ACTIVE Variant）；归档
      Style 遮蔽的子项与归档 Variant **永不触碰**。目标为空集（结构不变量
      下不可达的防御分支）抛 ``InvalidStateError``
      （reason ``no_active_variants``）。
    - ``variant_ids`` 提供显式目标序列：必须非空且**不得含重复 variant_id**
      （重复 → ``InvalidArgumentError``，reason ``duplicate_variant``，不静默
      去重；重复检测先于逐目标未知/归档检查）；每个 id 都必须解析为有效
      活动 Variant（未知/归档按单目标同款固定错误 fail-closed）；显式空序列
      抛 ``InvalidArgumentError``（reason ``empty_target``）。调用方用显式
      集合表达“把列表应用到这些活动 Variant”（S4-02 Application 以商品快照
      解析活动集合后传入）。
    - 每个目标 Variant 都获得**相同**的有序绑定（逐字含重复项）；任一目标
      校验失败则整体不产生新 Product（纯函数，原子性天然成立）。
    """
    _require_product(product)
    media = _clean_media_refs(media_refs)
    if variant_ids is None:
        targets: list[tuple[Style, Variant]] = [
            (style, variant)
            for style in product.styles
            if style.status is ItemStatus.ACTIVE
            for variant in style.variants
            if variant.status is ItemStatus.ACTIVE
        ]
        if not targets:
            raise InvalidStateError(_MSG_NO_ACTIVE_VARIANTS, field="product",
                                    details={
                                        "reason": REASON_NO_ACTIVE_VARIANTS})
    else:
        ids = _clean_variant_ids(variant_ids)
        if not ids:
            raise InvalidArgumentError(_MSG_EMPTY_TARGET, field="variant_ids",
                                       details={"reason": REASON_EMPTY_TARGET})
        # 集合形状检查（类型 + 重复）先于逐目标语义检查，fail-closed：
        # 重复 variant_id 拒绝（不静默去重），错误不回显任何 id 正文。
        seen: set[str] = set()
        for raw_id in ids:
            if not isinstance(raw_id, str):
                raise InvalidArgumentError(_MSG_ID_TYPE, field="variant_id",
                                           details={
                                               "reason": REASON_INVALID_TYPE})
            if raw_id in seen:
                raise InvalidArgumentError(_MSG_DUPLICATE_VARIANT,
                                           field="variant_ids",
                                           details={
                                               "reason":
                                                   REASON_DUPLICATE_VARIANT})
            seen.add(raw_id)
        targets = []
        for raw_id in ids:
            style_item, variant_item = _locate(product, raw_id)
            _require_editable(style_item, variant_item)
            targets.append((style_item, variant_item))
    # 重复已在上方拒绝：variant_id 在 Product 内唯一，映射不再依赖去重。
    if any(media_group_id(style.style_id, variant) in style.shared_detail_media for style, variant in targets):
        raise InvalidStateError("edit the shared colour image set", field="variant_ids", details={"reason": "shared_media_required"})
    replacement_by_id = {
        variant.variant_id: _variant_with_media(variant, media)
        for _style, variant in targets
    }
    new_styles: list[Style] = []
    for style in product.styles:
        touched = any(
            v.variant_id in replacement_by_id for v in style.variants)
        if not touched:
            new_styles.append(style)
            continue
        variants = tuple(
            replacement_by_id.get(v.variant_id, v)
            for v in style.variants)
        new_styles.append(_style_with_variants(style, variants))
    return _rebuilt_product(product, tuple(new_styles))


__all__ = [
    "REASON_DUPLICATE_VARIANT",
    "REASON_EMPTY_TARGET",
    "REASON_INVALID_INDEX",
    "REASON_INVALID_TYPE",
    "REASON_NO_ACTIVE_VARIANTS",
    "REASON_STYLE_ARCHIVED",
    "REASON_UNKNOWN_VARIANT",
    "REASON_VARIANT_ARCHIVED",
    "apply_detail_media_to_active_variants",
    "move_variant_detail_media",
    "replace_detail_media_at",
    "set_variant_detail_media",
]


def set_shared_detail_media(product: Product, group_id: str, media_refs: Iterable[MediaRef]) -> Product:
    """Save one authoritative colour image set in one Product revision."""
    _require_product(product)
    refs = _clean_media_refs(media_refs)
    owners = [style for style in product.styles if style.status is ItemStatus.ACTIVE
              and any(v.status is ItemStatus.ACTIVE and media_group_id(style.style_id, v) == group_id for v in style.variants)]
    if len(owners) != 1:
        raise InvalidArgumentError("unknown active media group", field="media_group_id", details={"reason": "unknown_media_group"})
    owner = owners[0]
    shared = dict(owner.shared_detail_media)
    shared[group_id] = refs
    replacement = Style(owner.style_id, owner.style_key, name=owner.name, status=owner.status,
                        fields=owner.fields, variants=owner.variants, shared_detail_media=shared)
    return _rebuilt_product(product, tuple(replacement if style.style_id == owner.style_id else style for style in product.styles))
