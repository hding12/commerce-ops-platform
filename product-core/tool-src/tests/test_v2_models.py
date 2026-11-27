"""S2-01A core.v2 领域模型定向测试（验收修正版，先写后实现）。

覆盖：正式身份（product_type_key/adapter_version/legacy_key）、稳定标识/层级、
DEFAULT 规则（多 Style 最多一个 DEFAULT；legacy 单 Style 保留原 key）、
维度规范与唯一身份、SKU 只读引用、Product 生命周期显式转换、Style/Variant
活动与归档语义、supplementary_facts、媒体稳定引用、无物理删除 API。
测试不使用条件 skip/sleep/网络/文件 I/O，不使用 except Exception/pass。
"""

from __future__ import annotations

import pytest
from dataclasses import FrozenInstanceError, replace

from core.v2.enums import (
    Confidence,
    DimensionKey,
    FieldScope,
    FieldState,
    ItemStatus,
    Locale,
    ProductStatus,
)
from core.v2.errors import (
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    ValidationFailedError,
)
from core.v2.fields import FieldValue, FormalText
from core.v2.models import (
    DEFAULT_KEY,
    PRODUCT_STATUS_TRANSITIONS,
    MediaRef,
    Product,
    SkuBasis,
    SkuRef,
    Style,
    SupplementalFact,
    Variant,
    VariantDims,
)
from core.v2.size_measurements import SizeMeasurementRecord, SizeMeasurementValue


# --------------------------------------------------------------------------
# 构建助手（纯模型测试夹具）
# --------------------------------------------------------------------------


def fv(state: FieldState, value: object = None) -> FieldValue:
    return FieldValue(state, value=value)


def dims(color: str | None = None, size: str | None = None) -> VariantDims:
    return VariantDims(color=color, size=size)


def sku(internal: str = "CAL-0001-STD", style_key: str = DEFAULT_KEY,
        color: str | None = None, size: str | None = None) -> SkuRef:
    return SkuRef(internal_sku=internal,
                  basis=SkuBasis(style_key=style_key, color=color, size=size))


def variant(variant_id: str = "v-1", variant_key: str = "v1",
            status: ItemStatus = ItemStatus.ACTIVE,
            dimensions: VariantDims | None = None,
            fields: dict[str, FieldValue] | None = None,
            sku_ref: SkuRef | None = None,
            media: tuple[MediaRef, ...] = (),
            legacy: bool = False) -> Variant:
    return Variant(variant_id=variant_id, variant_key=variant_key,
                   legacy_key=legacy, status=status, dimensions=dimensions,
                   fields=fields, sku=sku_ref, detail_media_refs=media)


def style(style_id: str = "s-1", style_key: str = DEFAULT_KEY,
          name: str | FormalText = "Base",
          status: ItemStatus = ItemStatus.ACTIVE,
          variants: tuple[Variant, ...] = (),
          fields: dict[str, FieldValue] | None = None) -> Style:
    return Style(style_id=style_id, style_key=style_key, name=name,
                 status=status, variants=variants, fields=fields)


def product(product_id: str = "p-1", product_key: str = "pk-1",
            name: str | FormalText = "Leggings deportivos",
            product_type_key: str = "leggings",
            adapter_version: str = "1",
            legacy_key: bool = False,
            status: ProductStatus = ProductStatus.ACTIVE,
            fields: dict[str, FieldValue] | None = None,
            styles: tuple[Style, ...] | None = None,
            facts: tuple[SupplementalFact, ...] = ()) -> Product:
    if styles is None:
        # 便捷默认：单款式/无显式变体合法结构。
        styles = (style(variants=(variant(variant_key=DEFAULT_KEY),)),)
    return Product(product_id=product_id, product_key=product_key, name=name,
                   product_type_key=product_type_key,
                   adapter_version=adapter_version, legacy_key=legacy_key,
                   status=status, fields=fields, styles=styles,
                   supplementary_facts=facts)


def single_default_product(**overrides: object) -> Product:
    """单款式/无显式变体：style DEFAULT + variant DEFAULT（无 color/size）。"""
    base = {
        "styles": (style(variants=(variant(variant_key=DEFAULT_KEY),)),),
    }
    base.update(overrides)
    return product(**base)  # type: ignore[arg-type]


def fact(key: str = "material",
         name_es: str | FormalText = "Material",
         value_es: str | FormalText = "Poliéster",
         explanation_zh: str | None = "聚酯纤维",
         source: str = "user",
         confidence: Confidence = Confidence.HIGH) -> SupplementalFact:
    return SupplementalFact(key=key, name_es=name_es, value_es=value_es,
                            explanation_zh=explanation_zh, source=source,
                            confidence=confidence)


def issue_codes(err: ValidationFailedError) -> list[str]:
    return [issue.code for issue in err.issues]


def issue_fields(err: ValidationFailedError) -> list[str]:
    return [issue.field for issue in err.issues]


def media(sha: str = "a" * 64, filename: str | None = "foto.jpg") -> MediaRef:
    return MediaRef(sha256=sha, filename=filename)


# --------------------------------------------------------------------------
# 正式身份：product_type_key / adapter_version / legacy_key
# --------------------------------------------------------------------------


def test_product_identity_includes_type_and_adapter_version() -> None:
    p = single_default_product(product_type_key="toalla-y-toallon",
                               adapter_version="2026.1.0")
    assert p.product_type_key == "toalla-y-toallon"
    assert p.adapter_version == "2026.1.0"
    assert p.legacy_key is False
    # 身份字段不可变。
    with pytest.raises(FrozenInstanceError):
        p.product_type_key = "shawl"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        p.adapter_version = "2"  # type: ignore[misc]


def test_product_identity_requires_nonempty_stable_strings() -> None:
    # 直接构造 Product：product_type_key/adapter_version 为必填关键字。
    with pytest.raises(TypeError):
        Product(product_id="p-1", product_key="pk-1",
                name="Leggings deportivos", adapter_version="1")
    with pytest.raises(TypeError):
        Product(product_id="p-1", product_key="pk-1",
                name="Leggings deportivos", product_type_key="leggings")
    with pytest.raises(InvalidArgumentError):
        product(product_type_key="", adapter_version="1")
    with pytest.raises(InvalidArgumentError):
        product(product_type_key="Leggings!", adapter_version="1")
    with pytest.raises(InvalidArgumentError):
        product(product_type_key="con espacio", adapter_version="1")
    with pytest.raises(InvalidArgumentError):
        product(product_type_key="leggings", adapter_version="")
    with pytest.raises(InvalidArgumentError):
        product(product_type_key="leggings", adapter_version="v 1")
    with pytest.raises(InvalidArgumentError):
        product(product_type_key="leggings", adapter_version="1/2")
    # 合法形态。
    assert product(adapter_version="1.2.3").adapter_version == "1.2.3"
    assert product(adapter_version="2026.1").adapter_version == "2026.1"


def test_product_legacy_key_flag() -> None:
    assert product(legacy_key=True).legacy_key is True
    assert single_default_product(legacy_key=True).legacy_key is True
    with pytest.raises(InvalidArgumentError):
        product(legacy_key="yes")  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# 稳定标识与层级
# --------------------------------------------------------------------------


def test_minimal_default_product_is_valid() -> None:
    p = single_default_product()
    assert p.product_id == "p-1"
    assert p.product_key == "pk-1"
    assert p.product_type_key == "leggings"
    assert p.adapter_version == "1"
    assert p.name == FormalText("Leggings deportivos")
    assert p.status is ProductStatus.ACTIVE
    assert len(p.styles) == 1
    s = p.styles[0]
    assert s.style_key == DEFAULT_KEY
    assert s.name == FormalText("Base")  # 基款正式名称显式传入，非 key 回退
    assert s.status is ItemStatus.ACTIVE
    v = s.variants[0]
    assert v.variant_key == DEFAULT_KEY
    assert v.dimensions == VariantDims()
    assert v.status is ItemStatus.ACTIVE
    assert v.legacy_key is False


def test_identity_tokens_are_trimmed_and_reject_whitespace() -> None:
    p = product(product_id=" p-1 ", product_key="  pk-1  ")
    assert p.product_id == "p-1"
    assert p.product_key == "pk-1"
    with pytest.raises(InvalidArgumentError):
        product(product_id="has space", product_key="pk-1")
    with pytest.raises(InvalidArgumentError):
        product(product_id="p-1", product_key="key\x00")
    with pytest.raises(InvalidArgumentError):
        product(product_id="p/1", product_key="pk-1")
    with pytest.raises(InvalidArgumentError):
        product(product_id="p-1", product_key="pk-1", name="   ")
    with pytest.raises(InvalidArgumentError):
        Style(style_id="s/1", style_key=DEFAULT_KEY, name="Base",
              variants=(variant(variant_key=DEFAULT_KEY),))
    with pytest.raises(InvalidArgumentError):
        variant(variant_id="", variant_key="v1")


def test_product_name_must_be_es_cl() -> None:
    with pytest.raises(InvalidArgumentError):
        product(name="运动紧身裤")
    p = product(name=FormalText("Leggings deportivos", locale=Locale.ES_CL))
    assert p.name == FormalText("Leggings deportivos")


def test_hierarchy_requires_style_and_variant() -> None:
    # 空 styles / 无活动 Style / 活动 Style 无活动 Variant / Style 无 Variant。
    err = None
    try:
        product(styles=())
    except ValidationFailedError as exc:  # noqa: PERF203
        err = exc
    assert err is not None
    assert "style_required" in issue_codes(err)

    err = None
    try:
        product(styles=(style(status=ItemStatus.ARCHIVED,
                              variants=(variant(variant_key=DEFAULT_KEY,
                                                status=ItemStatus.ARCHIVED),),),))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "no_active_style" in issue_codes(err)

    err = None
    try:
        product(styles=(style(variants=(variant(variant_key="v1",
                                                 status=ItemStatus.ARCHIVED),)),))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "no_active_variant" in issue_codes(err)

    err = None
    try:
        product(styles=(style(variants=()),))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "variant_required" in issue_codes(err)


def test_style_variant_must_have_unique_ids_and_keys() -> None:
    v_a = variant("v-1", "v1", dimensions=dims(color="azul"))
    v_b = variant("v-2", "v1", dimensions=dims(color="negro"))
    err = None
    try:
        product(styles=(style(variants=(v_a, v_b)),))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "duplicate_variant_key" in issue_codes(err)

    v_c = variant("v-1", "v2", dimensions=dims(color="negro"))
    err = None
    try:
        product(styles=(style(variants=(v_a, v_c)),))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "duplicate_variant_id" in issue_codes(err)

    # style key/id 跨 styles 唯一。
    err = None
    try:
        product(styles=(
            style("s-1", "din", name="Dinosaurio", variants=(variant("v-1", "v1", dimensions=dims(color="azul")),)),
            style("s-2", "din", name="Dinosaurio", variants=(variant("v-2", "v2", dimensions=dims(color="negro")),)),
        ))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "duplicate_style_key" in issue_codes(err)


def test_variant_key_and_id_unique_across_styles() -> None:
    err = None
    try:
        product(styles=(
            style("s-1", "din", name="Dinosaurio", variants=(variant("v-1", "v1", dimensions=dims(color="azul")),)),
            style("s-2", "cir", name="Círculo", variants=(variant("v-2", "v1", dimensions=dims(color="negro")),)),
        ))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "duplicate_variant_key" in issue_codes(err)


# --------------------------------------------------------------------------
# legacy key：原样保留（不 trim/不转换大小写，允许空格/括号）
# --------------------------------------------------------------------------


def test_legacy_product_key_is_preserved_verbatim() -> None:
    p = product(product_key="  Leggings 2024 [promo]  ", legacy_key=True)
    assert p.product_key == "  Leggings 2024 [promo]  "
    assert p.legacy_key is True


def test_legacy_variant_key_is_preserved_verbatim() -> None:
    v = variant("v-1", "Azul [Talla 1]", legacy=True,
                dimensions=dims(color="azul", size="1"))
    assert v.variant_key == "Azul [Talla 1]"
    assert v.legacy_key is True
    # legacy 变体原样进入 Product 校验与唯一性比较（带括号/空格的精确串）。
    p = product(legacy_key=True, product_key="Chaqueta antigua", styles=(
        style(style_key="chaqueta", name="Chaqueta", variants=(
            variant("v-1", "Azul [Talla 1]", legacy=True,
                    dimensions=dims(color="azul", size="1")),
        ),),
    ))
    assert p.styles[0].variants[0].variant_key == "Azul [Talla 1]"


def test_legacy_keys_reject_empty_control_and_overlong() -> None:
    with pytest.raises(InvalidArgumentError):
        product(product_key="   ", legacy_key=True)
    with pytest.raises(InvalidArgumentError):
        product(product_key="", legacy_key=True)
    with pytest.raises(InvalidArgumentError):
        product(product_key="key\x00", legacy_key=True)
    with pytest.raises(InvalidArgumentError):
        product(product_key="x" * 201, legacy_key=True)
    with pytest.raises(InvalidArgumentError):
        variant("v-1", "Azul\n[1]", legacy=True,
                dimensions=dims(color="azul"))
    # 非 legacy 新 key 继续严格：拒绝空格/括号等。
    with pytest.raises(InvalidArgumentError):
        variant("v-1", "Azul [Talla 1]", dimensions=dims(color="azul"))
    with pytest.raises(InvalidArgumentError):
        product(product_key="Leggings 2024 [promo]")


def test_legacy_keys_are_logical_not_file_paths() -> None:
    # 旧 key 含路径形态字符不用于文件路径，允许保留。
    p = product(product_key="coleccion/2024-verano", legacy_key=True)
    assert p.product_key == "coleccion/2024-verano"
    v = variant("v-1", "Azul/Verde", legacy=True, dimensions=dims(color="azul"))
    assert v.variant_key == "Azul/Verde"


# --------------------------------------------------------------------------
# DEFAULT 语义
# --------------------------------------------------------------------------


def test_default_style_required_for_single_style_new_product() -> None:
    err = None
    try:
        product(styles=(style(style_key="din", name="Dinosaurio",
                              variants=(variant("v-1", "v1", dimensions=dims(color="azul")),)),))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "default_style_required" in issue_codes(err)
    assert issue_fields(err) == ["styles[0].style_key"]


def test_legacy_product_single_style_keeps_original_key() -> None:
    # legacy 商品单 Style 可保留原 Style key，不强求 DEFAULT。
    p = product(legacy_key=True, product_key="Chaqueta antigua", styles=(
        style(style_key="chaqueta", name="Chaqueta", variants=(
            variant("v-1", "v1", dimensions=dims(color="azul")),),),
    ))
    assert p.styles[0].style_key == "chaqueta"
    assert p.legacy_key is True


def test_multi_style_allows_single_default_style() -> None:
    # 首个基础 DEFAULT Style 在新增第二个 Style 后仍保持基础身份。
    p = product(styles=(
        style("s-1", DEFAULT_KEY, variants=(
            variant("v-1", "v1", dimensions=dims(color="azul")),)),
        style("s-2", "cir", name="Círculo", variants=(
            variant("v-2", "v2", dimensions=dims(color="negro")),)),
    ))
    assert [s.style_key for s in p.styles] == [DEFAULT_KEY, "cir"]


def test_duplicate_default_style_rejected() -> None:
    err = None
    try:
        product(styles=(
            style("s-1", DEFAULT_KEY, variants=(
                variant("v-1", "v1", dimensions=dims(color="azul")),)),
            style("s-2", DEFAULT_KEY, variants=(
                variant("v-2", "v2", dimensions=dims(color="negro")),)),
        ))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "duplicate_default_style" in issue_codes(err)
    assert issue_fields(err)[0] == "styles[1].style_key"


def test_default_variant_must_not_carry_dimensions() -> None:
    err = None
    try:
        product(styles=(style(
            variants=(variant("v-1", DEFAULT_KEY, dimensions=dims(color="azul")),),
        ),))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "default_variant_with_dimensions" in issue_codes(err)


def test_default_variant_requires_single_implicit_product() -> None:
    # DEFAULT variant 必须 dimensions 为空且位于 DEFAULT style；
    # 同一 DEFAULT style 可同时容纳显式（带 color）variant。
    p = product(styles=(style(
        variants=(
            variant("v-1", DEFAULT_KEY),
            variant("v-2", "v2", dimensions=dims(color="azul")),
        ),
    ),))
    assert p.styles[0].variants[0].variant_key == DEFAULT_KEY
    assert len(p.styles[0].variants) == 2


def test_default_variant_must_live_under_default_style() -> None:
    # variant_key=DEFAULT 只能位于 style_key=DEFAULT。
    err = None
    try:
        product(styles=(
            style("s-1", DEFAULT_KEY, variants=(
                variant("v-1", DEFAULT_KEY),)),
            style("s-2", "din", name="Dinosaurio", variants=(
                variant("v-2", DEFAULT_KEY),)),
        ))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "default_variant_wrong_style" in issue_codes(err)


def test_default_style_empty_variant_requires_default_key() -> None:
    # DEFAULT style 的无维度基础 Variant 应使用 variant_key=DEFAULT。
    err = None
    try:
        product(styles=(style(
            variants=(variant("v-1", "v1"),),
        ),))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "default_style_empty_variant_key" in issue_codes(err)


def test_default_style_allows_explicit_empty_variants_after_default() -> None:
    # 视觉图案等事实尚未能映射到 color/size 时，DEFAULT 作为默认选项，
    # 其余变体用显式唯一 key 保留，不强行伪造维度。
    p = product(styles=(style(
        variants=(
            variant("v-1", DEFAULT_KEY),
            variant("v-2", "variant-pattern-2"),
            variant("v-3", "variant-pattern-3"),
        ),
    ),))
    assert [item.variant_key for item in p.styles[0].variants] == [
        DEFAULT_KEY, "variant-pattern-2", "variant-pattern-3"
    ]
    assert all(item.dimensions.is_empty for item in p.styles[0].variants)


def test_non_default_style_allows_empty_dimension_base_variant() -> None:
    # 图案/型号/材质差异由 Style 表达：非 DEFAULT style 允许无维度基础 Variant。
    p = product(styles=(
        style("s-1", DEFAULT_KEY, variants=(
            variant("v-1", DEFAULT_KEY,
                    sku_ref=sku("CAL-0001-STD", style_key=DEFAULT_KEY)),
        ),),
        style("s-2", "din", name="Dinosaurio", variants=(
            variant("v-2", "v-din-base",
                    sku_ref=sku("CAL-0001-DIN-STD", style_key="din")),
        ),),
    ))
    assert p.styles[1].style_key == "din"
    base = p.styles[1].variants[0]
    assert base.variant_key == "v-din-base"
    assert base.dimensions.is_empty
    assert base.sku is not None
    assert base.sku.basis.style_key == "din"


def test_explicit_dimension_variants_still_allowed_under_any_style() -> None:
    # 任意 style 下仍允许 color/size 显式 Variant。
    p = product(styles=(
        style("s-1", DEFAULT_KEY, variants=(
            variant("v-1", DEFAULT_KEY),)),
        style("s-2", "din", name="Dinosaurio", variants=(
            variant("v-2", "v-din-azo", dimensions=dims(color="azul",
                                                           size="m")),),),
    ))
    assert p.styles[1].variants[0].dimensions == dims(color="azul", size="m")


def test_single_style_with_explicit_variants_is_valid() -> None:
    # 单款式但多颜色：style DEFAULT + 显式 variant（带 color）。
    p = product(styles=(style(
        variants=(
            variant("v-1", "v1", dimensions=dims(color="azul")),
            variant("v-2", "v2", dimensions=dims(color="negro")),
        ),
    ),))
    assert p.styles[0].style_key == DEFAULT_KEY
    assert len(p.styles[0].variants) == 2


# --------------------------------------------------------------------------
# 维度规范、顺序与唯一身份
# --------------------------------------------------------------------------


def test_dimension_values_are_normalized_and_ordered() -> None:
    d = dims(color="  Azul  ", size="M")
    assert d.color == "azul"
    assert d.size == "m"
    d2 = dims(color="GRIS   OSCURO")
    assert d2.color == "gris oscuro"
    assert dims(size="one_size").size == "one_size"
    assert dims(size="6").size == "6"
    assert [k.value for k, _ in VariantDims(color="negro", size="m").items()] == ["color", "size"]
    assert list(VariantDims().items()) == []
    assert VariantDims(color=None, size=None).is_empty


def test_dimension_values_reject_bad_input() -> None:
    for kw in ({"color": "rojo!"}, {"color": "  "}, {"color": "黑色"},
               {"size": "S/M"}, {"color": "rojo,claro"}, {"size": "uno\n" * 20},
               {"color": "azul" * 40}):
        with pytest.raises(InvalidArgumentError):
            dims(**kw)  # type: ignore[arg-type]


def test_active_identity_combination_is_unique() -> None:
    err = None
    try:
        product(styles=(style(
            variants=(
                variant("v-1", "v1", dimensions=dims(color="azul", size="m")),
                variant("v-2", "v2", dimensions=dims(color="azul", size="m")),
            ),
        ),))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "duplicate_active_identity" in issue_codes(err)
    assert issue_fields(err)[0] == "styles[0].variants[1]"


def test_two_active_empty_variants_in_same_style_are_blocked() -> None:
    # 同一 style 不能有两个活动空维度 Variant（身份组合唯一）。
    err = None
    try:
        product(styles=(
            style("s-1", DEFAULT_KEY, variants=(
                variant("v-1", DEFAULT_KEY),)),
            style("s-2", "din", name="Dinosaurio", variants=(
                variant("v-2", "v-din-a"),
                variant("v-3", "v-din-b"),
            ),),
        ))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "duplicate_active_identity" in issue_codes(err)
    assert issue_fields(err)[0] == "styles[1].variants[1]"


def test_empty_dimension_variants_allowed_across_distinct_styles() -> None:
    # 不同 style 各自可有一个空维度基础 Variant（身份含 style key）。
    p = product(styles=(
        style("s-1", DEFAULT_KEY, variants=(
            variant("v-1", DEFAULT_KEY),)),
        style("s-2", "din", name="Dinosaurio", variants=(
            variant("v-2", "v-din-base"),)),
        style("s-3", "cir", name="Círculo", variants=(
            variant("v-3", "v-cir-base"),)),
    ))
    assert len(p.styles) == 3


def test_identity_is_per_style_combination() -> None:
    # 不同 style 允许相同的 color/size（款式代码参与身份）。
    p = product(styles=(
        style("s-1", "din", name="Dinosaurio", variants=(variant("v-1", "v1", dimensions=dims(color="azul", size="m")),)),
        style("s-2", "cir", name="Círculo", variants=(variant("v-2", "v2", dimensions=dims(color="azul", size="m")),)),
    ))
    assert len(p.styles) == 2


def test_archived_and_active_same_identity_build_allowed_restore_conflicts() -> None:
    # 归档 Variant 不允许与另一个活动 Variant 同时恢复成重复身份（模型层面留到恢复时拦截）。
    p = product(styles=(style(
        variants=(
            variant("v-1", "v1", dimensions=dims(color="azul", size="m"),
                    status=ItemStatus.ARCHIVED),
            variant("v-2", "v2", dimensions=dims(color="azul", size="m")),
        ),
    ),))
    assert len(p.styles[0].variants) == 2
    with pytest.raises(ConflictError) as exc:
        p.restore_variant("v1")
    assert exc.value.code is ErrorCode.CONFLICT
    assert exc.value.details["reason"] == "duplicate_active_identity"


# --------------------------------------------------------------------------
# SKU 只读引用与 sku_basis
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "valid_sku",
    [
        "CAL-0001-AZO-UNI",
        "BUF-0001-NEG-UNI",
        "BOX-0007-DIN-AZU-6",
        "CAL-0001-STD",
        "CAL-10000-AZO-UNI",  # 品类内序号自然扩为 5 位
    ],
)
def test_sku_reference_accepts_valid_formats(valid_sku: str) -> None:
    ref = SkuRef(internal_sku=valid_sku, basis=SkuBasis(style_key=DEFAULT_KEY))
    assert ref.internal_sku == valid_sku


@pytest.mark.parametrize(
    "bad_sku",
    [
        "cal-0001-AZO-UNI",
        "CAL-0001",
        "CAL-0001-",
        "CAL-000-AZO-UNI",
        "C-0001-AZO-UNI",
        "CAL-0001-AZO-UNI ",
        "CAL-0001-AZO_UNI",
        "CAL-0001-AZOBUS6",
        "CALABCD-0001-AZO",
        "12-0001-AZO",
        "",
    ],
)
def test_sku_reference_rejects_bad_formats(bad_sku: str) -> None:
    with pytest.raises(InvalidArgumentError):
        SkuRef(internal_sku=bad_sku, basis=SkuBasis(style_key=DEFAULT_KEY))


def test_sku_reference_is_frozen_and_readonly() -> None:
    ref = sku()
    with pytest.raises(FrozenInstanceError):
        ref.internal_sku = "BUF-0001-NEG-UNI"  # type: ignore[misc]
    # 只读引用：SKU 与 basis 同为不可变对象，无任何“生成/复用/拆解”API。
    assert not hasattr(SkuRef, "generate")
    assert not hasattr(SkuRef, "parse")
    assert isinstance(ref.basis, SkuBasis)


def test_sku_basis_is_historical_snapshot_and_style_key_still_matches() -> None:
    p = product(styles=(style(
        variants=(variant(
            "v-1", "v1", dimensions=dims(color="azul", size="m"),
            sku_ref=sku("CAL-0001-AZO-UNI", style_key=DEFAULT_KEY,
                        color="azul", size="m"),
        ),),
    ),))
    assert p.styles[0].variants[0].sku is not None

    # A dimensions correction does not rewrite the SKU identity or its basis.
    corrected = product(styles=(style(
        variants=(variant(
            "v-1", "v1", dimensions=dims(color="negro", size="m"),
            sku_ref=sku("CAL-0001-AZO-UNI", style_key=DEFAULT_KEY,
                        color="azul", size="m"),
        ),),
    ),))
    assert corrected.styles[0].variants[0].sku.basis.color == "azul"
    err = None
    try:
        product(styles=(style(variants=(variant(
            "v-1", "v1", dimensions=dims(color="azul", size="m"),
            sku_ref=sku("CAL-0001-AZO-UNI", style_key="not-default",
                        color="azul", size="m"),
        ),)),))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "sku_basis_mismatch" in issue_codes(err)
    assert issue_fields(err)[0] == "styles[0].variants[0].sku.basis.style_key"


def test_sku_reference_does_not_participate_in_identity_generation() -> None:
    # SKU 只作为可选引用存在；无 SKU 的商品同样有效（S2-02 才分配）。
    p = single_default_product()
    assert p.styles[0].variants[0].sku is None


# --------------------------------------------------------------------------
# Product 生命周期
# --------------------------------------------------------------------------


def test_lifecycle_transition_set_is_explicit() -> None:
    assert frozenset(PRODUCT_STATUS_TRANSITIONS) == frozenset({
        (ProductStatus.ACTIVE, ProductStatus.STOPPING),
        (ProductStatus.STOPPING, ProductStatus.STOPPED),
        (ProductStatus.STOPPED, ProductStatus.ARCHIVED),
        (ProductStatus.STOPPING, ProductStatus.ACTIVE),
        (ProductStatus.STOPPED, ProductStatus.ACTIVE),
        (ProductStatus.ARCHIVED, ProductStatus.STOPPED),
    })


@pytest.mark.parametrize(
    ("start", "target"),
    [
        (ProductStatus.ACTIVE, ProductStatus.STOPPING),
        (ProductStatus.STOPPING, ProductStatus.STOPPED),
        (ProductStatus.STOPPED, ProductStatus.ARCHIVED),
        (ProductStatus.STOPPING, ProductStatus.ACTIVE),
        (ProductStatus.STOPPED, ProductStatus.ACTIVE),
        (ProductStatus.ARCHIVED, ProductStatus.STOPPED),
    ],
)
def test_lifecycle_allowed_transitions(start: ProductStatus, target: ProductStatus) -> None:
    p = single_default_product(status=start)
    moved = p.transition_status(target)
    assert moved.status is target
    assert p.status is start  # 纯函数：原对象不变


@pytest.mark.parametrize(
    ("start", "target"),
    [
        (ProductStatus.ACTIVE, ProductStatus.ACTIVE),
        (ProductStatus.ACTIVE, ProductStatus.STOPPED),
        (ProductStatus.ACTIVE, ProductStatus.ARCHIVED),
        (ProductStatus.STOPPING, ProductStatus.STOPPING),
        (ProductStatus.STOPPING, ProductStatus.ARCHIVED),
        (ProductStatus.STOPPED, ProductStatus.STOPPED),
        (ProductStatus.STOPPED, ProductStatus.STOPPING),
        (ProductStatus.ARCHIVED, ProductStatus.ARCHIVED),
        (ProductStatus.ARCHIVED, ProductStatus.ACTIVE),
        (ProductStatus.ARCHIVED, ProductStatus.STOPPING),
    ],
)
def test_lifecycle_denied_transitions(start: ProductStatus, target: ProductStatus) -> None:
    p = single_default_product(status=start)
    with pytest.raises(InvalidStateError) as exc:
        p.transition_status(target)
    assert exc.value.code is ErrorCode.INVALID_STATE


def test_product_transition_keeps_structure_and_item_status() -> None:
    p = product(styles=(
        style(variants=(
            variant("v-1", "v1", dimensions=dims(color="azul")),
            variant("v-2", "v2", dimensions=dims(color="negro"),
                    status=ItemStatus.ARCHIVED),
        ),),
    ),)
    stopped = (p.transition_status(ProductStatus.STOPPING)
               .transition_status(ProductStatus.STOPPED))
    assert stopped.status is ProductStatus.STOPPED
    assert stopped.styles[0].variants[0].status is ItemStatus.ACTIVE
    assert stopped.styles[0].variants[1].status is ItemStatus.ARCHIVED


def test_product_lifecycle_retains_size_measurements() -> None:
    facts = (SizeMeasurementRecord(
        "record-s", ("CAL-0001-AZO-UNI",), "S", "garment",
        (SizeMeasurementValue("bust", "Pecho", "cm", "84", "88"),),
    ),)
    p = replace(single_default_product(), size_measurements=facts)
    stopped = p.transition_status(ProductStatus.STOPPING)
    assert p.size_measurements == facts
    assert stopped.size_measurements == facts


def test_product_transition_preserves_identity_and_legacy() -> None:
    p = product(product_type_key="toalla-y-toallon", adapter_version="2",
                legacy_key=True, product_key="Toalla [2024]",
                styles=(style(style_key="algodon", name="Algodón", variants=(
                    variant("v-1", "Azul [T1]", legacy=True,
                            dimensions=dims(color="azul", size="1")),),),))
    stopped = (p.transition_status(ProductStatus.STOPPING)
               .transition_status(ProductStatus.STOPPED))
    assert stopped.product_type_key == "toalla-y-toallon"
    assert stopped.adapter_version == "2"
    assert stopped.legacy_key is True
    assert stopped.product_key == "Toalla [2024]"
    assert stopped.styles[0].variants[0].variant_key == "Azul [T1]"
    assert stopped.styles[0].variants[0].legacy_key is True


# --------------------------------------------------------------------------
# Style/Variant 活动与归档语义（无物理删除）
# --------------------------------------------------------------------------


def test_archive_variant_is_not_delete_and_keeps_data() -> None:
    p = product(styles=(style(
        variants=(
            variant("v-1", "v1", dimensions=dims(color="azul"),
                    sku_ref=sku("CAL-0001-AZO-UNI", style_key=DEFAULT_KEY, color="azul")),
            variant("v-2", "v2", dimensions=dims(color="negro")),
        ),
    ),))
    moved = p.archive_variant("v1")
    assert moved.styles[0].variants[0].status is ItemStatus.ARCHIVED
    assert moved.styles[0].variants[0].sku is not None  # 归档保留追溯
    assert len(moved.styles[0].variants) == 2  # 归档不是删除
    assert p.styles[0].variants[0].status is ItemStatus.ACTIVE
    restored = moved.restore_variant("v1")
    assert restored.styles[0].variants[0].status is ItemStatus.ACTIVE


def test_archive_legacy_variant_keeps_legacy_flag() -> None:
    p = product(legacy_key=True, product_key="Toalla [2024]", styles=(style(
        style_key="algodon", variants=(
            variant("v-1", "Azul [T1]", legacy=True,
                    dimensions=dims(color="azul", size="1")),
            variant("v-2", "Negro", legacy=True,
                    dimensions=dims(color="negro")),
        ),),))
    moved = p.archive_variant("Azul [T1]")
    assert moved.styles[0].variants[0].legacy_key is True
    assert moved.styles[0].variants[0].variant_key == "Azul [T1]"
    restored = moved.restore_variant("Azul [T1]")
    assert restored.styles[0].variants[0].status is ItemStatus.ACTIVE


def test_archive_last_active_variant_of_active_style_is_forbidden() -> None:
    p = product(styles=(style(
        variants=(variant("v-1", "v1", dimensions=dims(color="azul")),),
    ),))
    with pytest.raises(InvalidStateError) as exc:
        p.archive_variant("v1")
    assert exc.value.code is ErrorCode.INVALID_STATE


def test_variant_archive_restore_reject_unknown_and_noop() -> None:
    p = product(styles=(style(
        variants=(
            variant("v-1", "v1", dimensions=dims(color="azul")),
            variant("v-2", "v2", dimensions=dims(color="negro")),
        ),
    ),))
    with pytest.raises(InvalidArgumentError):
        p.archive_variant("unknown")
    with pytest.raises(InvalidArgumentError):
        p.restore_variant("unknown")
    moved = p.archive_variant("v2")
    with pytest.raises(InvalidStateError):
        moved.archive_variant("v2")  # 已归档，禁止重复无操作
    with pytest.raises(InvalidStateError):
        p.restore_variant("v1")  # 仍是活动，禁止无操作恢复


def test_archive_style_keeps_child_variant_states() -> None:
    # Style 归档只改变 Style.status；子 Variant 的独立归档状态保留。
    p = product(styles=(
        style("s-1", "din", name="Dinosaurio", variants=(
            variant("v-1", "v1", dimensions=dims(color="azul")),
            variant("v-2", "v2", dimensions=dims(color="negro"),
                    status=ItemStatus.ARCHIVED),
        ),),
        style("s-2", "cir", name="Círculo", variants=(
            variant("v-3", "v3", dimensions=dims(color="blanco")),
        ),),
    ))
    moved = p.archive_style("din")
    s = moved.styles[0]
    assert s.status is ItemStatus.ARCHIVED
    # 归档期“有效活动”由父级遮蔽：子状态原样保留（不再强制全部 ARCHIVED）。
    assert s.variants[0].status is ItemStatus.ACTIVE
    assert s.variants[1].status is ItemStatus.ARCHIVED
    # 归档 style 含 ACTIVE child 在模型层面合法。
    _ = product(styles=(
        style("s-1", "din", name="Dinosaurio", status=ItemStatus.ARCHIVED, variants=(
            variant("v-1", "v1", dimensions=dims(color="azul")),
        ),),
        style("s-2", "cir", name="Círculo", variants=(
            variant("v-2", "v2", dimensions=dims(color="negro")),
        ),),
    ))


def test_archive_restore_style_preserves_individual_variant_archival() -> None:
    # ACTIVE + ARCHIVED 混合子项归档/恢复不丢状态（不复活用户已归档 Variant）。
    p = product(styles=(
        style("s-1", "din", name="Dinosaurio", variants=(
            variant("v-1", "v1", dimensions=dims(color="azul")),
            variant("v-2", "v2", dimensions=dims(color="negro"),
                    status=ItemStatus.ARCHIVED),
        ),),
        style("s-2", "cir", name="Círculo", variants=(
            variant("v-3", "v3", dimensions=dims(color="blanco")),
        ),),
    ))
    archived_style = p.archive_style("din")
    assert archived_style.styles[0].variants[0].status is ItemStatus.ACTIVE
    assert archived_style.styles[0].variants[1].status is ItemStatus.ARCHIVED
    restored = archived_style.restore_style("din")
    assert restored.styles[0].status is ItemStatus.ACTIVE
    assert restored.styles[0].variants[0].status is ItemStatus.ACTIVE
    assert restored.styles[0].variants[1].status is ItemStatus.ARCHIVED  # 不复活


def test_archive_last_active_style_is_forbidden() -> None:
    p = product(styles=(style(
        variants=(variant("v-1", "v1", dimensions=dims(color="azul")),),
    ),))
    with pytest.raises(InvalidStateError):
        p.archive_style(DEFAULT_KEY)


def test_archive_style_keeps_legacy_variant_keys() -> None:
    p = product(legacy_key=True, product_key="Toalla [2024]", styles=(
        style("s-1", "algodon", name="Algodón", variants=(
            variant("v-1", "Azul [T1]", legacy=True,
                    dimensions=dims(color="azul", size="1")),),),
        style("s-2", "cir", name="Círculo", variants=(
            variant("v-2", "v2", dimensions=dims(color="negro")),),),
    ))
    moved = p.archive_style("algodon")
    assert moved.styles[0].variants[0].variant_key == "Azul [T1]"
    assert moved.styles[0].variants[0].legacy_key is True
    assert moved.styles[0].variants[0].status is ItemStatus.ACTIVE
    restored = moved.restore_style("algodon")
    assert restored.styles[0].status is ItemStatus.ACTIVE
    assert restored.styles[0].variants[0].variant_key == "Azul [T1]"
    assert restored.styles[0].variants[0].status is ItemStatus.ACTIVE


def test_restore_style_requires_at_least_one_active_child() -> None:
    # 全部子 Variant 均已单独归档的 style 不能整体恢复。
    p = product(styles=(
        style("s-1", "din", name="Dinosaurio", status=ItemStatus.ARCHIVED, variants=(
            variant("v-1", "v1", status=ItemStatus.ARCHIVED,
                    dimensions=dims(color="azul")),
        ),),
        style("s-2", "cir", name="Círculo", variants=(
            variant("v-2", "v2", dimensions=dims(color="negro")),
        ),),
    ))
    with pytest.raises(InvalidStateError) as exc:
        p.restore_style("din")
    assert exc.value.details["reason"] == "no_active_child"


def test_restore_style_checks_duplicates_only_among_active_children() -> None:
    # 归档 style 可含两个 ACTIVE 子项（父级遮蔽），恢复时对将恢复有效活动的
    # 子项做重复身份检查并整体拒绝。
    p = product(styles=(
        style("s-1", "din", name="Dinosaurio", status=ItemStatus.ARCHIVED, variants=(
            variant("v-1", "v1", dimensions=dims(color="azul")),
            variant("v-2", "v2", dimensions=dims(color="azul")),
        ),),
        style("s-2", "cir", name="Círculo", variants=(
            variant("v-3", "v3", dimensions=dims(color="negro")),
        ),),
    ))
    with pytest.raises(ConflictError) as exc:
        p.restore_style("din")
    assert exc.value.details["reason"] == "duplicate_active_identity"

    # ARCHIVED 子项不参与重复检查，也不被复活。
    ok = product(styles=(
        style("s-1", "din", name="Dinosaurio", status=ItemStatus.ARCHIVED, variants=(
            variant("v-1", "v1", dimensions=dims(color="azul")),
            variant("v-2", "v2", status=ItemStatus.ARCHIVED,
                    dimensions=dims(color="azul")),
        ),),
        style("s-2", "cir", name="Círculo", variants=(
            variant("v-3", "v3", dimensions=dims(color="negro")),
        ),),
    ))
    moved = ok.restore_style("din")
    assert moved.styles[0].status is ItemStatus.ACTIVE
    assert moved.styles[0].variants[0].status is ItemStatus.ACTIVE
    assert moved.styles[0].variants[1].status is ItemStatus.ARCHIVED


def test_restore_variant_requires_active_style() -> None:
    p = product(styles=(
        style("s-1", "din", name="Dinosaurio", status=ItemStatus.ARCHIVED, variants=(
            variant("v-1", "v1", status=ItemStatus.ARCHIVED,
                    dimensions=dims(color="azul")),
        ),),
        style("s-2", "cir", name="Círculo", variants=(
            variant("v-2", "v2", dimensions=dims(color="negro")),
        ),),
    ))
    with pytest.raises(InvalidStateError):
        p.restore_variant("v1")  # 需先恢复 style


def test_no_physical_delete_api() -> None:
    # 归档不是删除；模型不提供正式对象物理删除入口。
    for obj in (Product, Style, Variant):
        for method in ("delete", "remove", "delete_variant", "remove_style"):
            assert not hasattr(obj, method)


# --------------------------------------------------------------------------
# Product 字段声明（scope owner 与原始状态保留）
# --------------------------------------------------------------------------


def test_product_scope_fields_reject_inherit() -> None:
    err = None
    try:
        product(fields={"temporada": fv(FieldState.INHERIT)})
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "product_scope_inherit" in issue_codes(err)


def test_style_and_variant_scope_fields_keep_declared_states() -> None:
    p = product(fields={
        "marca": fv(FieldState.VALUE, FormalText("Nike")),
        "temporada": fv(FieldState.NOT_APPLICABLE),
        "comentario": fv(FieldState.UNSET),
    }, styles=(style(
        fields={"marca": fv(FieldState.INHERIT)},
        variants=(variant(
            DEFAULT_KEY, DEFAULT_KEY,
            fields={"color_estilo": fv(FieldState.VALUE, FormalText("Rojo"))},
        ),),
    ),))
    assert p.fields["marca"].state is FieldState.VALUE
    assert p.styles[0].fields["marca"].state is FieldState.INHERIT
    assert p.styles[0].variants[0].fields["color_estilo"].state is FieldState.VALUE


def test_declared_field_keys_are_normalized_and_sorted() -> None:
    p = product(fields={"zeta": fv(FieldState.UNSET), "alfa": fv(FieldState.UNSET)})
    assert list(p.fields.keys()) == ["alfa", "zeta"]
    with pytest.raises(InvalidArgumentError):
        product(fields={"Bad Key": fv(FieldState.UNSET)})
    with pytest.raises(InvalidArgumentError):
        product(fields={"ok": "value"})  # 类型漂移：必须是 FieldValue
    with pytest.raises(InvalidArgumentError):
        product(fields=[("a", fv(FieldState.UNSET))])  # type: ignore[arg-type]
    # fields=None 等价于空声明。
    p2 = product()
    assert p2.fields == {}


# --------------------------------------------------------------------------
# supplementary_facts（Schema 外补充事实，不进身份/SKU）
# --------------------------------------------------------------------------


def test_supplementary_fact_carries_es_value_and_zh_explanation() -> None:
    f = fact(key="material", name_es="Material", value_es="Poliéster",
             explanation_zh="聚酯纤维", source="user", confidence=Confidence.HIGH)
    assert f.name_es == FormalText("Material")
    assert f.value_es == FormalText("Poliéster")
    assert f.explanation_zh == "聚酯纤维"
    assert f.source == "user"
    assert f.confidence is Confidence.HIGH


def test_supplementary_fact_rejects_bad_content() -> None:
    with pytest.raises(InvalidArgumentError):
        fact(name_es="材质")  # 西语名称不得含中文
    with pytest.raises(InvalidArgumentError):
        fact(value_es="100% 聚酯纤维")
    with pytest.raises(InvalidArgumentError):
        fact(explanation_zh="  ")
    with pytest.raises(InvalidArgumentError):
        fact(source="User Input!")
    with pytest.raises(InvalidArgumentError):
        fact(confidence="very-high")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        fact(key="mater ial")


def test_duplicate_fact_keys_rejected_and_sorted() -> None:
    err = None
    try:
        product(facts=(fact(key="material"), fact(key="material",
                                                  value_es="Algodón")))
    except ValidationFailedError as exc:
        err = exc
    assert err is not None
    assert "duplicate_fact_key" in issue_codes(err)

    p = product(facts=(fact(key="b", value_es="B"), fact(key="a", value_es="A")))
    assert [f.key for f in p.supplementary_facts] == ["a", "b"]


def test_supplementary_facts_do_not_touch_identity_or_sku() -> None:
    base_kwargs = dict(
        styles=(style(variants=(
            variant("v-1", "v1", dimensions=dims(color="azul"),
                    sku_ref=sku("CAL-0001-AZO-UNI", style_key=DEFAULT_KEY, color="azul")),
        ),),),
    )
    p1 = product(facts=(), **base_kwargs)  # type: ignore[arg-type]
    p2 = product(facts=(fact(key="etiqueta_extra", value_es="Tejido suave"),),
                 **base_kwargs)  # type: ignore[arg-type]
    v1 = p1.styles[0].variants[0]
    v2 = p2.styles[0].variants[0]
    assert v1.sku == v2.sku
    assert v1.dimensions == v2.dimensions
    assert v1.variant_key == v2.variant_key


# --------------------------------------------------------------------------
# 媒体稳定引用
# --------------------------------------------------------------------------


def test_media_ref_is_content_addressed_and_stable() -> None:
    ref = media()
    assert ref.sha256 == "a" * 64
    assert ref.filename == "foto.jpg"
    with pytest.raises(InvalidArgumentError):
        MediaRef(sha256="A" * 64)  # 必须小写 hex
    with pytest.raises(InvalidArgumentError):
        MediaRef(sha256="xyz")  # 长度错误
    with pytest.raises(InvalidArgumentError):
        MediaRef(sha256="a" * 64, filename="a/b.jpg")  # 拒绝路径分隔符
    with pytest.raises(InvalidArgumentError):
        MediaRef(sha256="a" * 64, filename="a\\b.jpg")
    with pytest.raises(InvalidArgumentError):
        media(filename="  ")


def test_variant_detail_media_refs_preserve_order() -> None:
    m1 = media("b" * 64, "detalle-1.jpg")
    m2 = media("c" * 64, "detalle-2.jpg")
    v = variant("v-1", "v1", dimensions=dims(color="azul"),
                media=(m1, m2))
    assert v.detail_media_refs == (m1, m2)


# --------------------------------------------------------------------------
# 类型漂移与稳定性
# --------------------------------------------------------------------------


def test_model_constructors_reject_type_drift() -> None:
    with pytest.raises(InvalidArgumentError):
        product(status="active")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        product(styles="x")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        style(variants=("x",))  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        variant(dimensions="azul")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        SkuRef(internal_sku="CAL-0001-STD", basis="x")  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# S2-01A2：Style 可编辑 es-CL 正式名称（显式必填，与稳定 key 分离）
# --------------------------------------------------------------------------


def test_style_name_is_required_explicitly() -> None:
    # name 为必填显式参数：缺省即签名错误；模型层不得按 style_key/DEFAULT/
    # “Base”隐式回退（Style 构造不存在默认名称）。
    with pytest.raises(TypeError):
        Style(style_id="s-1", style_key=DEFAULT_KEY,
              variants=(variant(variant_key=DEFAULT_KEY),))
    with pytest.raises(TypeError):
        Style(style_id="s-1", style_key="din",
              variants=(variant("v-1", "v1"),))
    # 夹具默认“Base”是调用方显式传入的业务值，不是模型回退。
    s = style()
    assert s.style_key == DEFAULT_KEY and s.name == FormalText("Base")


def test_style_name_is_coerced_to_formal_text_and_normalized() -> None:
    s = style(style_key="din", name="  Dinosaurio  ")
    assert isinstance(s.name, FormalText)
    assert s.name.locale is Locale.ES_CL
    assert s.name.value == "Dinosaurio"  # str → es-CL FormalText；trim/NFC
    same = style(style_key="din", name=FormalText("Dinosaurio"))
    assert same.name == s.name


def test_style_name_rejects_invalid_content_and_types() -> None:
    # None/错误类型/容器一律拒绝（无隐式转换）。
    for bad in (None, 123, ["Dinosaurio"], {"locale": "es-CL",
                                              "value": "Dino"}):
        with pytest.raises(InvalidArgumentError):
            style(style_key="din", name=bad)  # type: ignore[arg-type]
    # 空值/纯空白/中文/控制字符拒绝。
    for bad in ("", "   ", "恐龙", "Din\x00saurio"):
        with pytest.raises(InvalidArgumentError):
            style(style_key="din", name=bad)
    # 错误 locale：受控成员但非 es-CL（zh-CN）或非受控类型。
    with pytest.raises(InvalidArgumentError):
        style(style_key="din", name=FormalText("Dino", locale=Locale.ZH))
    with pytest.raises(InvalidArgumentError):
        style(style_key="din", name=FormalText("Dino",
                                                locale="es-CL"))  # type: ignore[arg-type]


def test_style_name_is_immutable_and_distinct_from_key() -> None:
    s = style(style_key="din", name="Dinosaurio")
    assert s.style_key == "din"
    assert s.name == FormalText("Dinosaurio")
    assert s.name.value != s.style_key  # 业务名称与稳定 key 分离
    with pytest.raises(FrozenInstanceError):
        s.name = FormalText("Dinosaurio Rex")  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        s.style_key = "rex"  # type: ignore[misc]


def test_rename_style_returns_new_product_and_keeps_original() -> None:
    p = product(styles=(
        style("s-1", DEFAULT_KEY, variants=(
            variant("v-1", DEFAULT_KEY,
                    sku_ref=sku("CAL-0001-STD", style_key=DEFAULT_KEY)),),),
        style("s-2", "din", name="Dinosaurio", variants=(
            variant("v-2", "v-din-base",
                    sku_ref=sku("CAL-0001-DIN-STD", style_key="din")),),),
    ))
    renamed = p.rename_style("din", "Dinosaurio Rex")
    assert renamed is not p  # 纯函数：返回新不可变对象
    assert p.styles[1].name == FormalText("Dinosaurio")  # 原对象不变
    assert renamed.styles[1].name == FormalText("Dinosaurio Rex")


def test_rename_style_preserves_key_children_fields_status_and_sku_basis() -> None:
    p = product(
        product_type_key="leggings", adapter_version="2",
        status=ProductStatus.STOPPING,
        fields={"marca": fv(FieldState.VALUE, FormalText("Nike"))},
        styles=(
            style("s-1", DEFAULT_KEY, name="Base",
                  fields={"temporada": fv(FieldState.UNSET)},
                  variants=(variant("v-1", DEFAULT_KEY),),),
            style("s-2", "din", name="Dinosaurio",
                  fields={"descripcion": fv(FieldState.VALUE,
                                             FormalText("Dinosaurio"))},
                  variants=(variant(
                      "v-2", "v-din-azo", dimensions=dims(color="azul"),
                      sku_ref=sku("CAL-0001-AZO-UNI", style_key="din",
                                  color="azul")),),),
        ),
    )
    old_style = p.styles[1]
    old_variant = old_style.variants[0]
    renamed = p.rename_style("din", "Dinosaurio de fuego")
    s = renamed.styles[1]
    v = s.variants[0]
    # 稳定身份与层级：改名不改 style_id/style_key/状态/字段/子对象。
    assert s.style_id == old_style.style_id
    assert s.style_key == old_style.style_key == "din"
    assert s.status is old_style.status
    assert s.fields == old_style.fields
    assert s.variants == old_style.variants
    assert renamed.product_id == p.product_id
    assert renamed.product_key == p.product_key
    assert renamed.status is p.status
    assert renamed.name == p.name
    assert renamed.styles[0] == p.styles[0]  # 其它 Style 不受影响
    # SKU 引用与 sku_basis（含 style_key 快照）逐字不变。
    assert v.sku is not None
    assert v.sku == old_variant.sku
    assert v.sku.basis == SkuBasis(style_key="din", color="azul")
    assert v.dimensions == old_variant.dimensions
    assert v.variant_key == old_variant.variant_key


def test_rename_style_rejects_unknown_key_and_invalid_name() -> None:
    p = single_default_product()
    with pytest.raises(InvalidArgumentError) as exc:
        p.rename_style("ghost", "Fantasma")
    assert exc.value.details["reason"] == "unknown_style"
    for bad in ("   ", "新款式", None, 123):
        with pytest.raises(InvalidArgumentError):
            p.rename_style(DEFAULT_KEY, bad)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        p.rename_style(None, "X")  # type: ignore[arg-type]


def test_rename_style_works_on_archived_style_keeping_archived_state() -> None:
    p = product(styles=(
        style("s-1", DEFAULT_KEY, variants=(variant("v-1", DEFAULT_KEY),),),
        style("s-2", "din", name="Dinosaurio",
              status=ItemStatus.ARCHIVED, variants=(
                  variant("v-2", "v-din-base",
                          status=ItemStatus.ARCHIVED),),),
    ))
    renamed = p.rename_style("din", "Dinosaurio")
    s = renamed.styles[1]
    assert s.name == FormalText("Dinosaurio")
    assert s.status is ItemStatus.ARCHIVED
    assert s.variants[0].status is ItemStatus.ARCHIVED


def test_style_name_survives_archive_restore_and_product_rebuild() -> None:
    p = product(styles=(
        style("s-1", DEFAULT_KEY, variants=(
            variant("v-1", DEFAULT_KEY),),),
        style("s-2", "din", name="Dinosaurio", variants=(
            variant("v-2", "v-din-azo", dimensions=dims(color="azul")),
            variant("v-3", "v-din-negro", dimensions=dims(color="negro")),
        ),),
    ))
    assert p.styles[1].name.value == "Dinosaurio"  # 非 key 文本（防回退断言）
    # Variant 归档/恢复不改 Style.name。
    step1 = p.archive_variant("v-din-negro")
    assert step1.styles[1].name == FormalText("Dinosaurio")
    step2 = step1.restore_variant("v-din-negro")
    assert step2.styles[1].name == FormalText("Dinosaurio")
    # Style 归档/恢复不改 Style.name。
    archived = step2.archive_style("din")
    assert archived.styles[1].name == FormalText("Dinosaurio")
    restored = archived.restore_style("din")
    assert restored.styles[1].name == FormalText("Dinosaurio")
    # Product 生命周期 rebuild 逐字保留全部 Style 名称（含基款“Base”）。
    moved = (restored.transition_status(ProductStatus.STOPPING)
             .transition_status(ProductStatus.STOPPED)
             .transition_status(ProductStatus.ARCHIVED)
             .transition_status(ProductStatus.STOPPED))
    assert [s.name.value for s in moved.styles] == ["Base", "Dinosaurio"]
    assert [s.style_key for s in moved.styles] == [DEFAULT_KEY, "din"]
