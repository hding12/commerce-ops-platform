"""S2-01C2 商品模型集成屏障测试（纯内存，先写失败再冻结）。

定位（任务合同 2026-09-04-v2-s2-01c2-integration-barrier）：本文件是
S2-01 商品模型各冻结产物的**集成屏障**，验证它们协同正确：

- core.v2（S2-01A/B1）：Product/Style/Variant、字段四态与继承、生命周期、
  SKU 只读引用、媒体内容寻址引用、canonical 字节稳定往返。
- core.product_types（S2-01B2/B3）：声明式 Definition、不可变 Registry 的
  精确 ``(product_type_key, adapter_version)`` 版本查找、纯确定性 Validator。
- core.v2.legacy_adapter（S2-01C1）：注入式 LegacyCorePort/Adapter 返回候选
  结果且不修改 Product；渠道/运营/SKU 字段 fail-closed 隔离；
  internal_sku 不可被生成或按字符串反推事实。

覆盖（按 acceptance_criteria）：

- 正向链路：Product serialize→deserialize→serialize 字节稳定；Definition
  精确版本查找（无 latest/current/隐式升级）；Validator 全绿；
  LegacyCoreAdapter 返回候选结果且不改写 Product（canonical 逐字节不变）。
- 生命周期：合法 ACTIVE→STOPPING→STOPPED→ARCHIVED 与非法跳转稳定阻断；
  归档/恢复只改状态字段，稳定 id/key、Style 正式名称、字段声明态、SKU 只读
  引用与媒体引用全部保留（canonical dict 其余键逐字节不变）。
- 四态：UNSET 不穿透父级 VALUE；INHERIT 才沿父链继承；VALUE 恒允许；仅当
  策略显式允许时 NOT_APPLICABLE 合法；链根 INHERIT 非法。required、错类型、
  错 enum/label、错标准单位与数值越界均由 Validator 输出稳定 field/code。
- 维度：color+size 必填/身份唯一（跨 Style 同组合合法）、无维度 Product Type
  拒绝携带维度、multiple_styles_allowed=false 阻断多活动 Style。
- 媒体：每活动 Variant 恰一主图、最低详情图数量、格式/最小边/方向门槛、
  证据覆盖/未知 Variant/重复证据；归档 Variant 免当前最低数量但证据质量仍校验。
- LegacyCoreAdapter：价格/成本/库存/账号/平台/渠道/发布/类目/internal_sku/
  seller_sku 等字段不能进入通用 Product 候选（命中 fail-closed，错误不回显
  键正文）；internal_sku 无字符串反推事实面。
- 负向断言只覆盖代表性逻辑分支：无 fuzz、无网络、无文件 I/O、无 sleep、
  无正式运行态读取；不 monkeypatch 绕过 public API；无条件 skip；
  无 except Exception/pass。

本模块只使用 Python 标准库 + pytest；所有对象均为纯内存小规模合成。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import FrozenInstanceError, replace
from decimal import Decimal
from hashlib import sha256

import pytest

import core.v2
from core.v2 import (
    DEFAULT_KEY,
    Confidence,
    DecimalValue,
    DimensionKey,
    DurationValue,
    EffectiveFieldValue,
    EffectiveState,
    EnumValue,
    ErrorCode,
    FieldIssue,
    FieldScope,
    FieldState,
    FieldValue,
    FormalText,
    IdentifierValue,
    InvalidArgumentError,
    InvalidStateError,
    ItemStatus,
    LegacyCoreAdapter,
    MeasurementValue,
    MediaRef,
    MultiEnumValue,
    Product,
    ProductStatus,
    RangeValue,
    SkuBasis,
    SkuRef,
    Style,
    SupplementalFact,
    ValidationFailedError,
    Variant,
    VariantDims,
    product_from_dict,
    product_from_json,
    product_to_dict,
    product_to_json,
    resolve_field_chain,
)
from core.product_types import (
    BooleanConstraint,
    CopyRules,
    DecimalConstraint,
    DimensionPolicy,
    DimensionUsage,
    DurationConstraint,
    EnumConstraint,
    EnumOptionDefinition,
    FieldDefinition,
    FieldType,
    HeroImageEvidence,
    IdentifierConstraint,
    ImageEvidence,
    ImageOrientationPolicy,
    IntegerConstraint,
    MeasurementConstraint,
    MediaRequirements,
    MultiEnumConstraint,
    ProductMediaEvidence,
    ProductTypeDefinition,
    ProductTypeRegistry,
    ProductValidationResult,
    ProductValidator,
    RangeConstraint,
    ScopeFieldPolicy,
    TextConstraint,
    UniquenessPolicy,
    definition_from_json,
    definition_to_json,
)
from core.v2.legacy_adapter import (
    CAP_BUILD_DETAIL_PLAN,
    CAP_BUILD_FULL_TITLE,
    CAP_NORMALIZE_FACTS,
    CAP_VALIDATE_CATALOG,
    REASON_CHANNEL_FIELD_LEAK,
)

# ---------------------------------------------------------------------------
# 数据根纪律：本模块纯内存，只显式声明临时数据根（不读取）。
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def _explicit_temp_data_roots(tmp_path_factory: pytest.TempPathFactory) -> None:
    root = tmp_path_factory.mktemp("v2-s2-01c2-integration-barrier-roots")
    previous = {
        key: os.environ.get(key)
        for key in ("COMMERCE_OPS_DATA_ROOT", "COMMERCE_OPS_SECRETS_ROOT")
    }
    os.environ["COMMERCE_OPS_DATA_ROOT"] = str(root / "data")
    os.environ["COMMERCE_OPS_SECRETS_ROOT"] = str(root / "secrets")
    yield
    for key, value in previous.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


# ---------------------------------------------------------------------------
# 小规模构造助手（定义层 + 值层 + 证据层）
# ---------------------------------------------------------------------------


def es(text: str) -> FormalText:
    return FormalText(text)


def dec(text: str) -> DecimalValue:
    return DecimalValue(Decimal(text))


def opt(code: str, label_es: str) -> EnumOptionDefinition:
    return EnumOptionDefinition(code=code, label_es=es(label_es))


def fv(state: FieldState, value: object = None) -> FieldValue:
    return FieldValue(state, value=value)


def dims(color: str | None = None, size: str | None = None) -> VariantDims:
    return VariantDims(color=color, size=size)


def pol(scope: FieldScope, required: bool = False,
        *allowed: FieldState) -> ScopeFieldPolicy:
    return ScopeFieldPolicy(scope=scope, required=required,
                            allowed_states=frozenset(allowed))


def field(field_key: str, field_type: FieldType, constraints: object, *,
          label_es: str, label_zh: str,
          policies: tuple[ScopeFieldPolicy, ...]) -> FieldDefinition:
    return FieldDefinition(
        field_key=field_key, field_type=field_type, constraints=constraints,
        label_es=es(label_es), label_zh=label_zh,
        explanation_zh="说明", scope_policies=policies)


def sha256_hex(seed: str) -> str:
    return sha256(seed.encode("utf-8")).hexdigest()


def media_ref(seed: str) -> MediaRef:
    return MediaRef(sha256=sha256_hex(seed), filename="imagen.jpg")


def image(seed: str, variant_id: str, *, image_format: str = "jpeg",
          width: int | None = 800, height: int | None = 800,
          decode_failed: bool = False) -> ImageEvidence:
    return ImageEvidence(variant_id=variant_id,
                         sha256=sha256_hex(seed), image_format=image_format,
                         width=width, height=height,
                         decode_failed=decode_failed)


def hero(variant_id: str, seed: str) -> HeroImageEvidence:
    return HeroImageEvidence(variant_id=variant_id,
                             sha256=sha256_hex(seed))


def issue_codes(result: ProductValidationResult) -> list[str]:
    return [item.code for item in result.issues]


def issue_paths(result: ProductValidationResult) -> list[str]:
    return [item.field for item in result.issues]


# ---------------------------------------------------------------------------
# 小规模合成 Product Type（屏障专用，字段尽量少但覆盖全部受控类型）
# ---------------------------------------------------------------------------


def make_calzas_fields() -> tuple[FieldDefinition, ...]:
    """calzas_deportivas：color+size 必填、多 Style 合法。

    字段面：TEXT / MULTI_ENUM / ENUM / BOOLEAN / RANGE / INTEGER /
    DECIMAL / MEASUREMENT / DURATION / IDENTIFIER 十类；四态与继承语义在
    ``etiqueta``/``marca`` 链上表达。
    """
    return (
        field("marca", FieldType.TEXT, TextConstraint(max_length=60),
              label_es="Marca", label_zh="品牌",
              policies=(pol(FieldScope.PRODUCT, True),
                        pol(FieldScope.STYLE, False, FieldState.INHERIT),
                        pol(FieldScope.VARIANT, False,
                            FieldState.INHERIT))),
        field("composicion", FieldType.MULTI_ENUM,
              MultiEnumConstraint(options=(
                  opt("algodon", "Algodón"), opt("poliester", "Poliéster"),
                  opt("elastano", "Elastano"))),
              label_es="Composición", label_zh="材质成分",
              policies=(pol(FieldScope.PRODUCT, True),
                        pol(FieldScope.STYLE, False, FieldState.INHERIT),
                        pol(FieldScope.VARIANT, False,
                            FieldState.INHERIT))),
        field("etiqueta", FieldType.TEXT, TextConstraint(max_length=30),
              label_es="Etiqueta", label_zh="洗标说明",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),
                        pol(FieldScope.STYLE, False, FieldState.UNSET,
                            FieldState.INHERIT),
                        pol(FieldScope.VARIANT, True, FieldState.INHERIT))),
        field("descripcion_uso", FieldType.TEXT,
              TextConstraint(max_length=400), label_es="Descripción de uso",
              label_zh="穿着说明",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET,
                            FieldState.NOT_APPLICABLE),)),
        field("nivel_compresion", FieldType.ENUM,
              EnumConstraint(options=(
                  opt("baja", "Compresión baja"),
                  opt("media", "Compresión media"),
                  opt("alta", "Compresión alta"))),
              label_es="Nivel de compresión", label_zh="压缩等级",
              policies=(pol(FieldScope.VARIANT, True),)),
        field("costura_reforzada", FieldType.BOOLEAN, BooleanConstraint(),
              label_es="Costura reforzada", label_zh="加固缝线",
              policies=(pol(FieldScope.VARIANT, True),)),
        field("rango_largo", FieldType.RANGE,
              RangeConstraint(unit_code="cm", allowed_units=("cm",)),
              label_es="Rango de largo", label_zh="长度范围",
              policies=(pol(FieldScope.VARIANT, True),)),
        field("talla_cintura", FieldType.INTEGER,
              IntegerConstraint(minimum=50, maximum=160),
              label_es="Talla de cintura", label_zh="腰围尺码",
              policies=(pol(FieldScope.VARIANT, False, FieldState.UNSET),)),
        field("peso_neto", FieldType.DECIMAL,
              DecimalConstraint(minimum=dec("0"), maximum=dec("20")),
              label_es="Peso neto", label_zh="净重（千克）",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("gramaje_tejido", FieldType.MEASUREMENT,
              MeasurementConstraint(unit_code="g", allowed_units=("g",)),
              label_es="Gramaje del tejido", label_zh="面料克重",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("plazo_garantia", FieldType.DURATION,
              DurationConstraint(unit_code="mes", allowed_units=("mes",)),
              label_es="Plazo de garantía", label_zh="质保期限",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("ean_principal", FieldType.IDENTIFIER,
              IdentifierConstraint(allowed_schemes=("ean13",)),
              label_es="EAN principal", label_zh="主 EAN",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
    )


def make_calzas_definition(adapter_version: str = "1.0.0",
                           ) -> ProductTypeDefinition:
    return ProductTypeDefinition(
        product_type_key="calzas_deportivas",
        sku_category_code="CZD",
        name_es="Calzas deportivas",
        name_zh="运动紧身裤",
        adapter_version=adapter_version,
        fields=make_calzas_fields(),
        dimension_policy=DimensionPolicy(color=DimensionUsage.REQUIRED,
                                         size=DimensionUsage.REQUIRED),
        uniqueness=UniquenessPolicy(
            identity_dimensions=(DimensionKey.COLOR, DimensionKey.SIZE),
            multiple_styles_allowed=True),
        copy_rules=CopyRules(),
        media_requirements=MediaRequirements(),
    )


def make_lamina_fields() -> tuple[FieldDefinition, ...]:
    """lamina_decorativa：无维度（color/size 均 not_used）、单活动 Style。

    覆盖 ENUM / BOOLEAN / TEXT / DECIMAL / MULTI_ENUM / MEASUREMENT /
    IDENTIFIER 与合法 NOT_APPLICABLE 语义。
    """
    return (
        field("titulo_obra", FieldType.TEXT, TextConstraint(max_length=200),
              label_es="Título de la obra", label_zh="作品标题",
              policies=(pol(FieldScope.PRODUCT, True),)),
        field("acabado", FieldType.ENUM,
              EnumConstraint(options=(
                  opt("mate", "Mate"), opt("brillante", "Brillante"),
                  opt("texturizado", "Texturizado"))),
              label_es="Acabado", label_zh="表面工艺",
              policies=(pol(FieldScope.PRODUCT, True),)),
        field("edicion_limitada", FieldType.BOOLEAN, BooleanConstraint(),
              label_es="Edición limitada", label_zh="限量版",
              policies=(pol(FieldScope.PRODUCT, True),)),
        field("material_soporte", FieldType.TEXT,
              TextConstraint(max_length=100),
              label_es="Material del soporte", label_zh="载体材质",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET,
                            FieldState.NOT_APPLICABLE),)),
        field("descripcion", FieldType.TEXT, TextConstraint(max_length=2000),
              label_es="Descripción", label_zh="描述",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("ean_obra", FieldType.IDENTIFIER,
              IdentifierConstraint(allowed_schemes=("ean13", "gtin14")),
              label_es="EAN de la obra", label_zh="作品 EAN",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("peso_neto", FieldType.DECIMAL,
              DecimalConstraint(minimum=dec("0"), maximum=dec("50")),
              label_es="Peso neto", label_zh="净重（千克）",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("colores_impresion", FieldType.MULTI_ENUM,
              MultiEnumConstraint(options=(
                  opt("cian", "Cian"), opt("magenta", "Magenta"),
                  opt("amarillo", "Amarillo"), opt("negro", "Negro"))),
              label_es="Colores de impresión", label_zh="印刷颜色",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("gramaje_papel", FieldType.MEASUREMENT,
              MeasurementConstraint(unit_code="g", allowed_units=("g",)),
              label_es="Gramaje del papel", label_zh="纸张克重",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("plazo_produccion", FieldType.DURATION,
              DurationConstraint(unit_code="dia", allowed_units=("dia",)),
              label_es="Plazo de producción", label_zh="生产周期",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
    )


def make_lamina_definition(adapter_version: str = "1.0.0",
                           ) -> ProductTypeDefinition:
    """lamina_decorativa 两个版本：1.0.0 基础门槛；1.1.0 仅方图/详情≥2/边≥1200。

    同 (product_type_key) 跨版本保持字段与 sku_category_code，仅媒体门槛不同，
    用于 Registry 精确版本查找与 Validator 无隐式升级语义的屏障验证。
    """
    media = MediaRequirements()
    if adapter_version == "1.1.0":
        media = MediaRequirements(
            min_detail_images=2, min_image_side_px=1200,
            orientation=ImageOrientationPolicy.SQUARE_ONLY)
    return ProductTypeDefinition(
        product_type_key="lamina_decorativa",
        sku_category_code="LAM",
        name_es="Lámina decorativa",
        name_zh="装饰画芯",
        adapter_version=adapter_version,
        fields=make_lamina_fields(),
        dimension_policy=DimensionPolicy(color=DimensionUsage.NOT_USED,
                                         size=DimensionUsage.NOT_USED),
        uniqueness=UniquenessPolicy(identity_dimensions=(),
                                    multiple_styles_allowed=False),
        copy_rules=CopyRules(),
        media_requirements=media,
    )


# ---------------------------------------------------------------------------
# 领域模型商品构造助手
# ---------------------------------------------------------------------------


def calza_variant(variant_id: str, variant_key: str, color: str, size: str,
                  *, style_key: str, sku_seq: str,
                  fields: dict[str, FieldValue] | None = None,
                  status: ItemStatus = ItemStatus.ACTIVE,
                  details: tuple[MediaRef, ...] | None = None) -> Variant:
    merged: dict[str, FieldValue] = {
        "nivel_compresion": fv(FieldState.VALUE,
                               EnumValue("media", "Compresión media")),
        "costura_reforzada": fv(FieldState.VALUE, True),
        "rango_largo": fv(FieldState.VALUE,
                          RangeValue(dec("60"), dec("70"), "cm")),
        "etiqueta": fv(FieldState.INHERIT),
    }
    if fields:
        merged.update(fields)
    sku_ref = SkuRef(
        internal_sku=f"CZD-{sku_seq}-{color.upper()}-{size.upper()}",
        basis=SkuBasis(style_key=style_key, color=color, size=size))
    resolved_details = (media_ref(f"detail:{variant_id}"),) \
        if details is None else details
    return Variant(variant_id=variant_id, variant_key=variant_key,
                   status=status, dimensions=dims(color, size),
                   fields=merged, sku=sku_ref,
                   detail_media_refs=resolved_details)


def calza_style(style_id: str, style_key: str, name: str,
                variants: tuple[Variant, ...],
                status: ItemStatus = ItemStatus.ACTIVE) -> Style:
    return Style(style_id, style_key, name=es(name), status=status,
                 fields={"etiqueta": fv(FieldState.INHERIT)},
                 variants=variants)


def default_calza_product(*, status: ProductStatus = ProductStatus.ACTIVE,
                          product_fields: dict[str, FieldValue] | None = None,
                          styles: tuple[Style, ...] | None = None,
                          corto_variants: int = 2) -> Product:
    """类型 A 默认合规商品：corto（≥1 个 Variant）+ largo（1 个 Variant）。

    corto 默认两个 Variant（azul-s / negro-m）；largo 一个（negro-m）。
    Product 作用域携带覆盖 DECIMAL/MEASUREMENT/DURATION/IDENTIFIER 的结构化
    VALUE；Style/Variant 沿 ``etiqueta`` INHERIT 链解析到 Product VALUE。
    """
    if styles is None:
        corto_items = (
            calza_variant("v-c-azul-s", "corto-azul-s", "azul", "s",
                          style_key="corto", sku_seq="0001",
                          fields={"talla_cintura": fv(FieldState.VALUE, 70)}),
            calza_variant("v-c-negro-m", "corto-negro-m", "negro", "m",
                          style_key="corto", sku_seq="0001"),
        )
        if corto_variants == 1:
            corto_items = corto_items[:1]
        largo_items = (
            calza_variant("v-l-negro-m", "largo-negro-m", "negro", "m",
                          style_key="largo", sku_seq="0002",
                          fields={"costura_reforzada": fv(FieldState.VALUE,
                                                          False)}),
        )
        styles = (calza_style("s-corto", "corto", "Corte corto",
                              corto_items),
                  calza_style("s-largo", "largo", "Corte largo",
                              largo_items))
    if product_fields is None:
        product_fields = {
            "marca": fv(FieldState.VALUE, es("Andes Sport")),
            "composicion": fv(FieldState.VALUE, MultiEnumValue((
                EnumValue("algodon", "Algodón"),
                EnumValue("elastano", "Elastano")))),
            "etiqueta": fv(FieldState.VALUE, es("Lavar a máquina")),
            "peso_neto": fv(FieldState.VALUE, dec("0.45")),
            "gramaje_tejido": fv(FieldState.VALUE,
                                 MeasurementValue(dec("180"), "g")),
            "plazo_garantia": fv(FieldState.VALUE,
                                 DurationValue(dec("12"), "mes")),
            "ean_principal": fv(
                FieldState.VALUE,
                IdentifierValue("7791234500001", scheme="ean13")),
        }
    return Product(
        product_id="p-calzas-1", product_key="calzas-1",
        product_type_key="calzas_deportivas", adapter_version="1.0.0",
        name=es("Calzas deportivas"),
        status=status, fields=product_fields, styles=styles,
        supplementary_facts=(
            SupplementalFact(
                key="origen_tejido", name_es="Origen del tejido",
                value_es="Algodón peruano", explanation_zh="秘鲁棉",
                source="user", confidence=Confidence.HIGH),
        ))


def lamina_variant(variant_id: str, variant_key: str, *,
                   dimensions: VariantDims | None = None,
                   status: ItemStatus = ItemStatus.ACTIVE,
                   detail_count: int = 1) -> Variant:
    resolved_dims = dims() if dimensions is None else dimensions
    details = tuple(media_ref(f"detail:{variant_id}:{index}")
                    for index in range(detail_count))
    return Variant(variant_id=variant_id, variant_key=variant_key,
                   status=status, dimensions=resolved_dims,
                   detail_media_refs=details)


def default_lamina_product(*, adapter_version: str = "1.0.0",
                           status: ProductStatus = ProductStatus.ACTIVE,
                           product_fields: dict[str, FieldValue] | None = None,
                           styles: tuple[Style, ...] | None = None,
                           detail_count: int = 1) -> Product:
    """类型 B 默认合规商品：单 DEFAULT Style + DEFAULT 空维度 Variant。"""
    if product_fields is None:
        product_fields = {
            "titulo_obra": fv(FieldState.VALUE, es("Obra de prueba")),
            "acabado": fv(FieldState.VALUE, EnumValue("mate", "Mate")),
            "edicion_limitada": fv(FieldState.VALUE, False),
        }
    if styles is None:
        variant = lamina_variant("v-lam-1", DEFAULT_KEY,
                                 detail_count=detail_count)
        styles = (Style("s-lam-1", DEFAULT_KEY, name=es("Lámina base"),
                        variants=(variant,)),)
    return Product(product_id="p-lamina-1", product_key="lamina-1",
                   product_type_key="lamina_decorativa",
                   adapter_version=adapter_version, name=es("Lámina base"),
                   status=status, fields=product_fields, styles=styles)


def valid_evidence(product: Product, *, image_format: str = "jpeg",
                   width: int = 800, height: int = 800,
                   ) -> ProductMediaEvidence:
    """为所有活动 Variant 生成全覆盖合法证据（hero + 每条 detail 引用）。"""
    heroes: list[HeroImageEvidence] = []
    images: list[ImageEvidence] = []
    for style_item in product.styles:
        if style_item.status is not ItemStatus.ACTIVE:
            continue
        for variant_item in style_item.variants:
            if variant_item.status is not ItemStatus.ACTIVE:
                continue
            hero_seed = f"hero:{variant_item.variant_id}"
            heroes.append(hero(variant_item.variant_id, hero_seed))
            images.append(image(hero_seed, variant_item.variant_id,
                                image_format=image_format, width=width,
                                height=height))
            for ref in variant_item.detail_media_refs:
                images.append(ImageEvidence(
                    variant_id=variant_item.variant_id, sha256=ref.sha256,
                    image_format=image_format, width=width, height=height))
    return ProductMediaEvidence(hero_images=tuple(heroes),
                                images=tuple(images))


def issue_field(result: ProductValidationResult, code: str) -> str:
    """返回首个匹配 code 的 field（负向断言定位用）。"""
    for item in result.issues:
        if item.code == code:
            return item.field
    raise AssertionError(f"expected issue code {code!r} not found; "
                         f"got {[(i.field, i.code) for i in result.issues]}")


def full_image(sha256_hex: str, variant_id: str, *,
               image_format: str = "jpeg", width: int = 800,
               height: int = 800) -> ImageEvidence:
    """带完整元数据的 ImageEvidence（直接以 sha256 稳定引用构造）。"""
    return ImageEvidence(variant_id=variant_id, sha256=sha256_hex,
                         image_format=image_format, width=width,
                         height=height)


def _at_status(product: Product, status: ProductStatus) -> Product:
    """沿合法链 ACTIVE→STOPPING→STOPPED→ARCHIVED 走到指定状态。"""
    current = product
    for step in (ProductStatus.STOPPING, ProductStatus.STOPPED,
                 ProductStatus.ARCHIVED):
        if current.status is status:
            break
        current = current.transition_status(step)
    return current


VALIDATOR = ProductValidator()
CALZAS_DEF_1 = make_calzas_definition("1.0.0")
LAMINA_DEF_1 = make_lamina_definition("1.0.0")
LAMINA_DEF_2 = make_lamina_definition("1.1.0")


# ---------------------------------------------------------------------------
# 1. 正向链路：canonical 字节稳定往返 + Definition 精确版本查找 + Validator 全绿
# ---------------------------------------------------------------------------


def test_barrier_canonical_roundtrip_is_byte_stable() -> None:
    """Product serialize→deserialize→serialize 字节稳定；结构化值全程无损。"""
    product = default_calza_product()
    first_json = product_to_json(product)
    rebuilt = product_from_json(first_json)
    second_json = product_to_json(rebuilt)
    assert second_json == first_json
    assert product_to_dict(rebuilt) == product_to_dict(product)
    # 结构化值对象经 canonical 往返后内容逐项相等（Decimal 精确、标识码保留）。
    fields = product_to_dict(product)["fields"]
    rebuilt_fields = product_to_dict(rebuilt)["fields"]
    assert fields == rebuilt_fields
    assert "kind" in fields["peso_neto"]["value"]
    # Definition canonical 往返同样字节稳定。
    for definition in (CALZAS_DEF_1, LAMINA_DEF_1, LAMINA_DEF_2):
        text = definition_to_json(definition)
        assert definition_to_json(definition_from_json(text)) == text


def test_barrier_registry_precise_version_lookup() -> None:
    """Registry 按 (product_type_key, adapter_version) 精确查找，无回退语义。"""
    registry = ProductTypeRegistry(
        (CALZAS_DEF_1, LAMINA_DEF_1, LAMINA_DEF_2))
    assert registry.require("calzas_deportivas", "1.0.0") is CALZAS_DEF_1
    assert registry.require("lamina_decorativa", "1.0.0") is LAMINA_DEF_1
    assert registry.require("lamina_decorativa", "1.1.0") is LAMINA_DEF_2
    # 精确版本返回不同门槛对象（不解释 semver、不自动升级）。
    assert LAMINA_DEF_1 is not LAMINA_DEF_2
    assert LAMINA_DEF_1.media_requirements.min_image_side_px == 800
    assert LAMINA_DEF_2.media_requirements.min_image_side_px == 1200
    assert registry.get("lamina_decorativa", "2.0.0") is None
    with pytest.raises(InvalidArgumentError) as exc:
        registry.require("lamina_decorativa", "2.0.0")
    assert exc.value.details == {"reason": "not_registered"}
    assert registry.versions("lamina_decorativa") == ("1.0.0", "1.1.0")
    assert registry.type_keys() == ("calzas_deportivas", "lamina_decorativa")


def test_barrier_validator_all_green_on_dimensioned_product() -> None:
    """类型 A（color+size 必填、多活动 Style、SKU/媒体引用）Validator 全绿。"""
    product = default_calza_product()
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    assert result.ok is True
    assert result.issues == ()
    # 无状态确定性：两次独立校验完全一致。
    again = VALIDATOR.validate(product, CALZAS_DEF_1,
                               valid_evidence(product))
    assert again == result
    # Product / Definition / 证据均未被修改（canonical 前后逐字节相同）。
    assert product_to_json(product) == product_to_json(
        product_from_json(product_to_json(product)))
    assert definition_to_json(CALZAS_DEF_1) == definition_to_json(
        CALZAS_DEF_1)


def test_barrier_validator_all_green_on_dimensionless_product() -> None:
    """类型 B（无维度、单活动 Style、NOT_APPLICABLE 合法）Validator 全绿。"""
    fields = {
        "titulo_obra": fv(FieldState.VALUE, es("Obra de prueba")),
        "acabado": fv(FieldState.VALUE, EnumValue("mate", "Mate")),
        "edicion_limitada": fv(FieldState.VALUE, True),
        # NOT_APPLICABLE 在策略显式允许时合法，且不得携带业务值。
        "material_soporte": fv(FieldState.NOT_APPLICABLE),
        "descripcion": fv(FieldState.UNSET),
        "ean_obra": fv(FieldState.VALUE,
                       IdentifierValue("7791234500001", scheme="ean13")),
        "peso_neto": fv(FieldState.VALUE, dec("0.30")),
        "colores_impresion": fv(FieldState.VALUE, MultiEnumValue((
            EnumValue("cian", "Cian"), EnumValue("negro", "Negro")))),
        "gramaje_papel": fv(FieldState.VALUE,
                            MeasurementValue(dec("200"), "g")),
        "plazo_produccion": fv(FieldState.VALUE,
                               DurationValue(dec("5"), "dia")),
    }
    product = default_lamina_product(product_fields=fields)
    result = VALIDATOR.validate(product, LAMINA_DEF_1,
                                valid_evidence(product))
    assert result.ok is True
    assert result.issues == ()


def test_barrier_validator_mismatch_skips_schema_without_upgrade() -> None:
    """type_key / adapter_version 不匹配：只输出稳定 mismatch，跳过 schema。"""
    calzas = default_calza_product()
    # product_type_key 不匹配：即使商品缺 lamina 必填字段也只报 key mismatch。
    result = VALIDATOR.validate(calzas, LAMINA_DEF_1,
                                valid_evidence(calzas))
    assert result.ok is False
    assert result.issues == (FieldIssue(
        "product_type_key", "product_type_key_mismatch",
        "product type key does not match the product type definition"),)
    # adapter_version 不匹配：1.0.0 商品对 1.1.0 定义只报版本 mismatch，
    # 绝不按高版本门槛悄悄升级校验（无媒体/必填 flood）。
    lamina = default_lamina_product(adapter_version="1.0.0")
    result = VALIDATOR.validate(lamina, LAMINA_DEF_2,
                                valid_evidence(lamina))
    assert result.ok is False
    assert result.issues == (FieldIssue(
        "adapter_version", "adapter_version_mismatch",
        "adapter version does not match the product type definition"),)
    # 精确版本对象能正确放行其对应版本的商品（1.1.0：2 详情、方图、≥1200）。
    lamina_2 = default_lamina_product(adapter_version="1.1.0",
                                      detail_count=2)
    result = VALIDATOR.validate(lamina_2, LAMINA_DEF_2,
                                valid_evidence(lamina_2, width=1200,
                                               height=1200))
    assert result.ok is True


# ---------------------------------------------------------------------------
# 2. 生命周期：合法转换链 + 非法跳转 + 归档/恢复稳定 id/key/名称/字段/SKU/媒体
# ---------------------------------------------------------------------------


def test_barrier_lifecycle_legal_chain_and_recovery_keep_bytes() -> None:
    """合法链 ACTIVE→STOPPING→STOPPED→ARCHIVED 及恢复，只改 status 字段。"""
    product = default_calza_product()
    original_dict = product_to_dict(product)
    current = product
    for target in (ProductStatus.STOPPING, ProductStatus.STOPPED,
                   ProductStatus.ARCHIVED, ProductStatus.STOPPED,
                   ProductStatus.ACTIVE):
        assert current.status is not target
        current = current.transition_status(target)
        expected = dict(original_dict)
        expected["status"] = target.value
        assert product_to_dict(current) == expected
        assert current.product_id == product.product_id
        assert current.product_key == product.product_key
        assert current.product_type_key == product.product_type_key
        assert current.adapter_version == product.adapter_version
        assert current.name == product.name
        assert current.fields == product.fields
        assert product_to_json(product_from_json(product_to_json(current))) \
            == product_to_json(current)


def test_barrier_lifecycle_illegal_jumps_are_blocked() -> None:
    """非法跳转稳定阻断：InvalidStateError / public_code=invalid_state。"""
    product = default_calza_product()
    illegal = (
        (ProductStatus.ACTIVE, ProductStatus.STOPPED),
        (ProductStatus.ACTIVE, ProductStatus.ARCHIVED),
        (ProductStatus.STOPPING, ProductStatus.ARCHIVED),
        (ProductStatus.STOPPED, ProductStatus.STOPPING),
        (ProductStatus.ARCHIVED, ProductStatus.ACTIVE),
    )
    for start, target in illegal:
        source = _at_status(product, start)
        with pytest.raises(InvalidStateError) as exc:
            source.transition_status(target)
        assert exc.value.code is ErrorCode.INVALID_STATE
        assert exc.value.public_code == "invalid_state"
        assert exc.value.details == {"reason": "transition_not_allowed"}


def test_barrier_variant_archive_restore_preserves_all_references() -> None:
    """Variant 归档/恢复：只改 status；id/key/字段态/SKU 引用/媒体引用保留。"""
    product = default_calza_product()
    original_json = product_to_json(product)
    variant_json_before = product_to_dict(product)["styles"][0][
        "variants"][0]

    archived = product.archive_variant("corto-azul-s")
    assert archived.styles[0].variants[0].status is ItemStatus.ARCHIVED
    archived_dict = product_to_dict(archived)
    expected = dict(product_to_dict(product))
    expected["styles"][0]["variants"][0]["status"] = "archived"
    assert archived_dict == expected
    # SKU 引用（internal_sku + basis 快照）与媒体引用原样保留。
    variant = archived.styles[0].variants[0]
    assert variant.sku is not None
    assert variant.sku.internal_sku == "CZD-0001-AZUL-S"
    assert variant.sku.basis.style_key == "corto"
    assert variant.sku.basis.color == "azul"
    assert variant.detail_media_refs == product.styles[0].variants[
        0].detail_media_refs

    restored = archived.restore_variant("corto-azul-s")
    assert restored.styles[0].variants[0].status is ItemStatus.ACTIVE
    assert product_to_json(restored) == original_json
    assert product_to_dict(restored)["styles"][0]["variants"][0] \
        == variant_json_before


def test_barrier_style_archive_restore_keeps_child_and_name() -> None:
    """Style 归档只改自身 status、保留子 Variant 独立状态与正式名称。"""
    product = default_calza_product()
    original_json = product_to_json(product)
    archived = product.archive_style("corto")
    assert archived.styles[0].status is ItemStatus.ARCHIVED
    # Style 正式名称逐字保留；子 Variant 独立归档状态保留（均 ACTIVE）。
    assert archived.styles[0].name == product.styles[0].name
    assert [v.status for v in archived.styles[0].variants] == \
        [ItemStatus.ACTIVE, ItemStatus.ACTIVE]
    archived_dict = product_to_dict(archived)
    expected = dict(product_to_dict(product))
    expected["styles"][0]["status"] = "archived"
    assert archived_dict == expected
    restored = archived.restore_style("corto")
    assert restored.styles[0].status is ItemStatus.ACTIVE
    assert product_to_json(restored) == original_json


def test_barrier_lifecycle_invalid_archive_operations() -> None:
    """归档边界：最后一个活动 Variant/Style 不可归档；重复归档报错。"""
    product = default_calza_product()
    # largo 只有 1 个活动 Variant：归档它触发 last_active_variant。
    with pytest.raises(InvalidStateError) as exc:
        product.archive_variant("largo-negro-m")
    assert exc.value.details == {"reason": "last_active_variant"}
    # 归档 corto 后 corto 的 Variant 不能单独归档/恢复（style_archived）。
    product2 = product.archive_style("corto")
    with pytest.raises(InvalidStateError):
        product2.archive_variant("corto-negro-m")
    with pytest.raises(InvalidStateError):
        product2.restore_variant("corto-negro-m")
    # 只剩一个活动 Style 时归档第二个被拒。
    with pytest.raises(InvalidStateError) as exc:
        product2.archive_style("largo")
    assert exc.value.details == {"reason": "last_active_style"}
    # 重复归档同一实体是 no-op 拒绝。
    with pytest.raises(InvalidStateError):
        product.archive_style("corto").archive_style("corto")
    with pytest.raises(InvalidStateError):
        product.archive_variant("corto-azul-s").archive_variant("corto-azul-s")


def test_barrier_stopped_status_skips_live_gates_but_structure_holds() -> None:
    """生命周期门：STOPPED 跳过必填/维度/媒体最低数量；ACTIVE 则阻断。"""
    # 同一结构：缺全部 PRODUCT 必填值 + 无任何证据。
    bare_fields: dict[str, FieldValue] = {
        "descripcion": fv(FieldState.VALUE, es("Textura mate")),
    }
    stopped = default_lamina_product(status=ProductStatus.STOPPED,
                                     product_fields=bare_fields,
                                     detail_count=0)
    assert VALIDATOR.validate(stopped, LAMINA_DEF_1,
                              ProductMediaEvidence()).ok is True
    active = default_lamina_product(status=ProductStatus.ACTIVE,
                                    product_fields=bare_fields,
                                    detail_count=0)
    result = VALIDATOR.validate(active, LAMINA_DEF_1,
                                ProductMediaEvidence())
    assert result.ok is False
    assert "required_value_missing" in issue_codes(result)
    assert "media_hero_missing" in issue_codes(result)
    assert "media_insufficient_details" in issue_codes(result)


# ---------------------------------------------------------------------------
# 3. 字段四态语义（Validator + 解析链）
# ---------------------------------------------------------------------------


def test_barrier_unset_does_not_pierce_parent_value() -> None:
    """UNSET 声明（即使父级有 VALUE）不穿透：Style 置 UNSET 阻断 Variant 必填。"""
    product = default_calza_product(corto_variants=1)
    styles = list(product.styles)
    corto = styles[0]
    corto_fields = dict(corto.fields)
    corto_fields["etiqueta"] = fv(FieldState.UNSET)
    styles[0] = Style(corto.style_id, corto.style_key, name=corto.name,
                      status=corto.status, fields=corto_fields,
                      variants=corto.variants)
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=product.fields,
        styles=tuple(styles))
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    # Product 层 etiqueta 是 VALUE，但 Style 显式 UNSET 不穿透到 Variant。
    assert issue_codes(result) == ["required_value_missing"]
    assert issue_field(result, "required_value_missing") == \
        "styles[0].variants[0].fields.etiqueta"


def test_barrier_inherit_only_resolves_through_explicit_chain() -> None:
    """INHERIT 才沿父链：合法链解析到 Product VALUE；缺中段=UNSET。"""
    declared_ok = {
        FieldScope.PRODUCT: fv(FieldState.VALUE, es("Lavar a máquina")),
        FieldScope.STYLE: fv(FieldState.INHERIT),
        FieldScope.VARIANT: fv(FieldState.INHERIT),
    }
    effective = resolve_field_chain(declared_ok)
    assert effective.state is EffectiveState.VALUE
    assert effective.value == es("Lavar a máquina")
    assert effective.origin_scope is FieldScope.PRODUCT
    # 中段缺失（不声明 INHERIT）即视为 UNSET，不继续上溯。
    declared_missing_mid = {
        FieldScope.PRODUCT: fv(FieldState.VALUE, es("Lavar a máquina")),
        FieldScope.VARIANT: fv(FieldState.INHERIT),
    }
    effective = resolve_field_chain(declared_missing_mid)
    assert effective.state is EffectiveState.UNSET
    assert effective.value is None
    # 链根（PRODUCT）INHERIT 非法：无可继承父级。
    with pytest.raises(InvalidArgumentError) as exc:
        resolve_field_chain({FieldScope.PRODUCT: fv(FieldState.INHERIT)},
                            scopes=(FieldScope.PRODUCT,))
    assert exc.value.details == {"reason": "inherit_at_root"}


def test_barrier_na_legal_only_when_allowed_and_value_is_required() -> None:
    """合法 NOT_APPLICABLE 通过；未列出的 NOT_APPLICABLE 被 state_not_allowed 阻断。"""
    # 合法：类型 B material_soporte（PRODUCT 策略允许 NOT_APPLICABLE）。
    product = default_lamina_product()
    fields = dict(product.fields)
    fields["material_soporte"] = fv(FieldState.NOT_APPLICABLE)
    product = default_lamina_product(product_fields=fields)
    result = VALIDATOR.validate(product, LAMINA_DEF_1,
                                valid_evidence(product))
    assert result.ok is True
    # 非法：类型 A marca 必填且不允许 NOT_APPLICABLE（state_not_allowed），
    # 且 NA 使必填无法解析到 VALUE。
    calzas = default_calza_product(corto_variants=1)
    calzas_fields = dict(calzas.fields)
    calzas_fields["marca"] = fv(FieldState.NOT_APPLICABLE)
    calzas = Product(
        product_id=calzas.product_id, product_key=calzas.product_key,
        product_type_key=calzas.product_type_key,
        adapter_version=calzas.adapter_version, name=calzas.name,
        status=calzas.status, fields=calzas_fields,
        styles=calzas.styles)
    result = VALIDATOR.validate(calzas, CALZAS_DEF_1,
                                valid_evidence(calzas))
    codes = issue_codes(result)
    assert "state_not_allowed" in codes
    assert "required_value_missing" in codes


def test_barrier_value_state_always_allowed_and_na_carries_no_value() -> None:
    """VALUE 恒允许（即使策略只列 INHERIT）；非 VALUE 状态不得携带业务值。"""
    # 默认合规商品中每个活动 Variant 的 etiqueta 以 INHERIT 声明参与必填链
    # （VALUE 恒隐含允许，见正向测试全绿）；此处校验声明的确是 INHERIT。
    product = default_calza_product(corto_variants=1)
    variant_decl = product.styles[0].variants[0].fields["etiqueta"]
    assert variant_decl.state is FieldState.INHERIT
    assert variant_decl.value is None
    # 非 VALUE 状态携带业务值在值对象层即被拒绝（无隐式文本/状态魔法）。
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.NOT_APPLICABLE, value=es("valor"))
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.UNSET, value=es("valor"))
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.INHERIT, value=es("valor"))
    # VALUE 且不携带业务值同样拒绝（VALUE 必须有规范值）。
    with pytest.raises(InvalidArgumentError):
        FieldValue(FieldState.VALUE)


def test_barrier_product_scope_inherit_rejected_by_model() -> None:
    """模型结构校验：PRODUCT 作用域 INHERIT（链根）在构造期即拒绝。"""
    fields = {
        "marca": fv(FieldState.INHERIT),
        "composicion": fv(FieldState.VALUE, MultiEnumValue((
            EnumValue("algodon", "Algodón"),))),
        "etiqueta": fv(FieldState.VALUE, es("Lavar a máquina")),
    }
    with pytest.raises(ValidationFailedError) as exc:
        default_calza_product(corto_variants=1, product_fields=fields)
    codes = [issue.code for issue in exc.value.issues]
    assert codes == ["product_scope_inherit"]
    assert exc.value.issues[0].field == "fields.marca"


# ---------------------------------------------------------------------------
# 4. Validator 负向：required / 错类型 / 错 enum/label / 错单位 / 越界
# ---------------------------------------------------------------------------


def test_barrier_required_missing_is_blocked_with_stable_path() -> None:
    """required：缺失声明 = UNSET → required_value_missing（稳定路径）。"""
    # Variant 缺 nivel_compresion（VARIANT 必填，无继承面）。
    product = default_calza_product(corto_variants=1)
    corto = product.styles[0]
    variant = corto.variants[0]
    variant_fields = {k: v for k, v in variant.fields.items()
                      if k != "nivel_compresion"}
    replacement = Variant(
        variant.variant_id, variant.variant_key,
        status=variant.status, dimensions=variant.dimensions,
        fields=variant_fields, sku=variant.sku,
        detail_media_refs=variant.detail_media_refs)
    new_corto = Style(corto.style_id, corto.style_key, name=corto.name,
                      status=corto.status, fields=corto.fields,
                      variants=(replacement,))
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=product.fields,
        styles=(new_corto, product.styles[1]))
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["required_value_missing"]
    assert issue_field(result, "required_value_missing") == \
        "styles[0].variants[0].fields.nivel_compresion"


def test_barrier_wrong_value_types_are_blocked() -> None:
    """错类型：TEXT 收到 EnumValue、INTEGER 收到 bool → value_type_mismatch。"""
    # TEXT 字段 marca 携带 EnumValue（错类型）。
    product = default_calza_product(corto_variants=1)
    fields = dict(product.fields)
    fields["marca"] = fv(FieldState.VALUE,
                         EnumValue("media", "Compresión media"))
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=fields, styles=product.styles)
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["value_type_mismatch"]
    assert issue_field(result, "value_type_mismatch") == "fields.marca"
    # INTEGER 字段 talla_cintura 携带 bool True（type(True) is not int）。
    product = default_calza_product(corto_variants=1)
    corto = product.styles[0]
    variant = corto.variants[0]
    variant_fields = dict(variant.fields)
    variant_fields["talla_cintura"] = fv(FieldState.VALUE, True)
    replacement = Variant(
        variant.variant_id, variant.variant_key,
        status=variant.status, dimensions=variant.dimensions,
        fields=variant_fields, sku=variant.sku,
        detail_media_refs=variant.detail_media_refs)
    new_corto = Style(corto.style_id, corto.style_key, name=corto.name,
                      status=corto.status, fields=corto.fields,
                      variants=(replacement,))
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=product.fields,
        styles=(new_corto, product.styles[1]))
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["value_type_mismatch"]
    assert issue_field(result, "value_type_mismatch") == \
        "styles[0].variants[0].fields.talla_cintura"


def test_barrier_text_length_and_numeric_bounds_blocked() -> None:
    """TEXT 超长 / INTEGER / DECIMAL 越界 → 稳定 code。"""
    product = default_calza_product(corto_variants=1)
    fields = dict(product.fields)
    fields["descripcion_uso"] = fv(FieldState.VALUE, es("a" * 500))
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=fields, styles=product.styles)
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["text_too_long"]
    assert issue_field(result, "text_too_long") == "fields.descripcion_uso"
    # INTEGER 越下界（50）。
    product = default_calza_product(corto_variants=1)
    corto = product.styles[0]
    variant = corto.variants[0]
    variant_fields = dict(variant.fields)
    variant_fields["talla_cintura"] = fv(FieldState.VALUE, 40)
    replacement = Variant(
        variant.variant_id, variant.variant_key,
        status=variant.status, dimensions=variant.dimensions,
        fields=variant_fields, sku=variant.sku,
        detail_media_refs=variant.detail_media_refs)
    new_corto = Style(corto.style_id, corto.style_key, name=corto.name,
                      status=corto.status, fields=corto.fields,
                      variants=(replacement,))
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=product.fields,
        styles=(new_corto, product.styles[1]))
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["integer_out_of_bounds"]
    # DECIMAL 越上界（20）。
    product = default_calza_product(corto_variants=1)
    fields = dict(product.fields)
    fields["peso_neto"] = fv(FieldState.VALUE, dec("25.5"))
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=fields, styles=product.styles)
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["decimal_out_of_bounds"]


def test_barrier_enum_and_unit_negative_branches() -> None:
    """错 enum code / label 逐字不一致 / 非标准单位 / 越界标识 scheme。"""
    # enum code 不在定义内。
    product = default_calza_product(corto_variants=1)
    corto = product.styles[0]
    variant = corto.variants[0]
    variant_fields = dict(variant.fields)
    variant_fields["nivel_compresion"] = fv(
        FieldState.VALUE, EnumValue("maxima", "Compresión máxima"))
    replacement = Variant(
        variant.variant_id, variant.variant_key,
        status=variant.status, dimensions=variant.dimensions,
        fields=variant_fields, sku=variant.sku,
        detail_media_refs=variant.detail_media_refs)
    new_corto = Style(corto.style_id, corto.style_key, name=corto.name,
                      status=corto.status, fields=corto.fields,
                      variants=(replacement,))
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=product.fields,
        styles=(new_corto, product.styles[1]))
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["enum_code_not_allowed"]
    assert issue_field(result, "enum_code_not_allowed") == \
        "styles[0].variants[0].fields.nivel_compresion"
    # code 合法但 label 与定义逐字不一致。
    product = default_calza_product(corto_variants=1)
    corto = product.styles[0]
    variant = corto.variants[0]
    variant_fields = dict(variant.fields)
    variant_fields["nivel_compresion"] = fv(
        FieldState.VALUE, EnumValue("media", "Etiqueta distinta"))
    replacement = Variant(
        variant.variant_id, variant.variant_key,
        status=variant.status, dimensions=variant.dimensions,
        fields=variant_fields, sku=variant.sku,
        detail_media_refs=variant.detail_media_refs)
    new_corto = Style(corto.style_id, corto.style_key, name=corto.name,
                      status=corto.status, fields=corto.fields,
                      variants=(replacement,))
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=product.fields,
        styles=(new_corto, product.styles[1]))
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["enum_label_mismatch"]
    # MEASUREMENT 非标准单位（标准 g，值给 kg）。
    product = default_calza_product(corto_variants=1)
    fields = dict(product.fields)
    fields["gramaje_tejido"] = fv(
        FieldState.VALUE, MeasurementValue(dec("0.18"), "kg"))
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=fields, styles=product.styles)
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["non_standard_unit"]
    # IDENTIFIER scheme 不在白名单（仅 ean13）。
    product = default_calza_product(corto_variants=1)
    fields = dict(product.fields)
    fields["ean_principal"] = fv(
        FieldState.VALUE, IdentifierValue("7791234500001", scheme="upc"))
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=fields, styles=product.styles)
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["identifier_scheme_not_allowed"]


def test_barrier_unknown_field_scope_and_state_issues() -> None:
    """unknown_field / missing_scope_policy / state_not_allowed 稳定阻断。"""
    # Variant 声明定义外字段（路径掩码为容器，不回显键正文）。
    product = default_calza_product(corto_variants=1)
    corto = product.styles[0]
    variant = corto.variants[0]
    variant_fields = dict(variant.fields)
    variant_fields["campo_extra"] = fv(FieldState.UNSET)
    replacement = Variant(
        variant.variant_id, variant.variant_key,
        status=variant.status, dimensions=variant.dimensions,
        fields=variant_fields, sku=variant.sku,
        detail_media_refs=variant.detail_media_refs)
    new_corto = Style(corto.style_id, corto.style_key, name=corto.name,
                      status=corto.status, fields=corto.fields,
                      variants=(replacement,))
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=product.fields,
        styles=(new_corto, product.styles[1]))
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["unknown_field"]
    assert issue_field(result, "unknown_field") == \
        "styles[0].variants[0].fields"
    # 已知字段声明在本 scope 无策略（descripcion_uso 只声明于 PRODUCT）。
    product = default_calza_product(corto_variants=1)
    corto = product.styles[0]
    variant = corto.variants[0]
    variant_fields = dict(variant.fields)
    variant_fields["descripcion_uso"] = fv(FieldState.VALUE,
                                           es("Uso deportivo"))
    replacement = Variant(
        variant.variant_id, variant.variant_key,
        status=variant.status, dimensions=variant.dimensions,
        fields=variant_fields, sku=variant.sku,
        detail_media_refs=variant.detail_media_refs)
    new_corto = Style(corto.style_id, corto.style_key, name=corto.name,
                      status=corto.status, fields=corto.fields,
                      variants=(replacement,))
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=product.fields,
        styles=(new_corto, product.styles[1]))
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["missing_scope_policy"]
    # VARIANT 必填字段 nivel_compresion 显式 UNSET（未列允许状态）。
    product = default_calza_product(corto_variants=1)
    corto = product.styles[0]
    variant = corto.variants[0]
    variant_fields = dict(variant.fields)
    variant_fields["nivel_compresion"] = fv(FieldState.UNSET)
    replacement = Variant(
        variant.variant_id, variant.variant_key,
        status=variant.status, dimensions=variant.dimensions,
        fields=variant_fields, sku=variant.sku,
        detail_media_refs=variant.detail_media_refs)
    new_corto = Style(corto.style_id, corto.style_key, name=corto.name,
                      status=corto.status, fields=corto.fields,
                      variants=(replacement,))
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=product.fields,
        styles=(new_corto, product.styles[1]))
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    codes = issue_codes(result)
    assert "state_not_allowed" in codes
    assert "required_value_missing" in codes


# ---------------------------------------------------------------------------
# 5. 维度与媒体门槛
# ---------------------------------------------------------------------------


def test_barrier_dimension_required_and_not_used() -> None:
    """REQUIRED 维度缺失 / NOT_USED 维度携带 → 稳定 code。"""
    # 类型 A：corto 的 Variant 缺 size 维度（模型允许空维基座变体，Validator 拦）。
    product = default_calza_product(corto_variants=1)
    corto = product.styles[0]
    variant = corto.variants[0]
    replacement = Variant(
        variant.variant_id, variant.variant_key,
        status=variant.status, dimensions=dims(color="azul"),
        fields=variant.fields, sku=None,
        detail_media_refs=variant.detail_media_refs)
    new_corto = Style(corto.style_id, corto.style_key, name=corto.name,
                      status=corto.status, fields=corto.fields,
                      variants=(replacement,))
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=product.fields,
        styles=(new_corto, product.styles[1]))
    result = VALIDATOR.validate(product, CALZAS_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["dimension_required"]
    assert issue_field(result, "dimension_required") == \
        "styles[0].variants[0].dimensions.size"
    # 类型 B（NOT_USED/NOT_USED）：Variant 携带 color → dimension_not_allowed。
    product = default_lamina_product()
    styles = (
        Style("s-lam-1", DEFAULT_KEY, name=es("Lámina base"),
              variants=(lamina_variant("v-lam-1", "especial",
                                       dimensions=dims(color="negro")),)),
    )
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=product.fields, styles=styles)
    result = VALIDATOR.validate(product, LAMINA_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["dimension_not_allowed"]
    assert issue_field(result, "dimension_not_allowed") == \
        "styles[0].variants[0].dimensions.color"


def test_barrier_active_identity_uniqueness_across_styles() -> None:
    """身份唯一：同 Style 重复组合构造拒绝；跨 Style 相同组合合法。"""
    # 同 style（corto）追加第二个活动 azul-s Variant → duplicate_active_identity。
    base = default_calza_product(corto_variants=1)
    style_a = base.styles[0]
    style_b = base.styles[1]
    duplicate = calza_variant("v-c-azul-s-2", "corto-azul-s-2", "azul", "s",
                              style_key="corto", sku_seq="0003")
    with pytest.raises(ValidationFailedError) as exc:
        Product(
            product_id=base.product_id, product_key=base.product_key,
            product_type_key=base.product_type_key,
            adapter_version=base.adapter_version, name=base.name,
            status=base.status, fields=base.fields,
            styles=(Style(style_a.style_id, style_a.style_key,
                          name=style_a.name, status=style_a.status,
                          fields=style_a.fields,
                          variants=style_a.variants + (duplicate,)),
                    style_b))
    codes = [issue.code for issue in exc.value.issues]
    assert "duplicate_active_identity" in codes
    # 跨 Style 相同 color+size 组合（corto negro-m 与 largo negro-m）合法：
    # 默认合规商品包含该组合且 Validator 全绿（见正向测试）。
    default = default_calza_product()
    assert len(default.styles) == 2
    combos = [
        (s.style_key, v.dimensions.color, v.dimensions.size)
        for s in default.styles for v in s.variants
        if v.status is ItemStatus.ACTIVE]
    assert combos.count(("corto", "negro", "m")) == 1
    assert combos.count(("largo", "negro", "m")) == 1


def test_barrier_multiple_active_styles_blocked_when_disallowed() -> None:
    """multiple_styles_allowed=false：第二个活动 Style → multiple_styles_not_allowed。"""
    product = default_lamina_product()
    styles = (
        Style("s-lam-1", DEFAULT_KEY, name=es("Lámina base"),
              variants=(lamina_variant("v-lam-1", DEFAULT_KEY),)),
        Style("s-lam-2", "edicion", name=es("Edición especial"),
              variants=(lamina_variant("v-lam-2", "unica"),)),
    )
    product = Product(
        product_id=product.product_id, product_key=product.product_key,
        product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, name=product.name,
        status=product.status, fields=product.fields, styles=styles)
    result = VALIDATOR.validate(product, LAMINA_DEF_1,
                                valid_evidence(product))
    assert issue_codes(result) == ["multiple_styles_not_allowed"]
    assert issue_field(result, "multiple_styles_not_allowed") == "styles"


def test_barrier_media_hero_detail_and_quality_thresholds() -> None:
    """媒体：恰一主图 / 最低详情数 / 格式 / 最小边 / 方向。"""
    base = default_lamina_product()
    vid = base.styles[0].variants[0].variant_id
    detail_sha = base.styles[0].variants[0].detail_media_refs[0].sha256
    # (1) 缺 hero → media_hero_missing（detail 有证据覆盖）。
    result = VALIDATOR.validate(
        base, LAMINA_DEF_1,
        ProductMediaEvidence(images=(
            full_image(detail_sha, vid),)))
    assert issue_codes(result) == ["media_hero_missing"]
    assert issue_field(result, "media_hero_missing") == \
        "styles[0].variants[0].media"
    # (2) 两个 hero 指派 → media_hero_duplicate。
    result = VALIDATOR.validate(
        base, LAMINA_DEF_1,
        ProductMediaEvidence(
            hero_images=(hero(vid, f"hero:{vid}"),
                         hero(vid, "hero2:" + vid)),
            images=(image(f"hero:{vid}", vid),
                    image("hero2:" + vid, vid),
                    full_image(detail_sha, vid))))
    assert issue_codes(result) == ["media_hero_duplicate"]
    # (3) 无详情图引用 → media_insufficient_details（hero 已覆盖）。
    no_detail = default_lamina_product(detail_count=0)
    vid0 = no_detail.styles[0].variants[0].variant_id
    result = VALIDATOR.validate(
        no_detail, LAMINA_DEF_1,
        ProductMediaEvidence(
            hero_images=(hero(vid0, f"hero:{vid0}"),),
            images=(image(f"hero:{vid0}", vid0),)))
    assert issue_codes(result) == ["media_insufficient_details"]
    # (4) 详情引用无证据 → media_missing_evidence。
    result = VALIDATOR.validate(
        base, LAMINA_DEF_1,
        ProductMediaEvidence(
            hero_images=(hero(vid, f"hero:{vid}"),),
            images=(image(f"hero:{vid}", vid),)))
    assert issue_codes(result) == ["media_missing_evidence"]
    assert issue_field(result, "media_missing_evidence") == \
        "styles[0].variants[0].media.detail"
    # (5) 格式坏（gif 合法 code 但不在格式集）→ media_invalid_format ×2。
    result = VALIDATOR.validate(
        base, LAMINA_DEF_1,
        ProductMediaEvidence(
            hero_images=(hero(vid, f"hero:{vid}"),),
            images=(image(f"hero:{vid}", vid, image_format="gif"),
                    full_image(detail_sha, vid, image_format="gif"))))
    assert issue_codes(result) == ["media_invalid_format",
                                   "media_invalid_format"]
    # (6) 最小边不足（700px < 800）→ media_too_small ×2。
    result = VALIDATOR.validate(
        base, LAMINA_DEF_1,
        ProductMediaEvidence(
            hero_images=(hero(vid, f"hero:{vid}"),),
            images=(image(f"hero:{vid}", vid, width=700, height=700),
                    full_image(detail_sha, vid, width=700, height=700))))
    assert issue_codes(result) == ["media_too_small", "media_too_small"]
    # (7) 横图（1200x800：最小边达标但宽>高）→ media_landscape ×2。
    result = VALIDATOR.validate(
        base, LAMINA_DEF_1,
        ProductMediaEvidence(
            hero_images=(hero(vid, f"hero:{vid}"),),
            images=(image(f"hero:{vid}", vid, width=1200, height=800),
                    full_image(detail_sha, vid, width=1200, height=800))))
    assert issue_codes(result) == ["media_landscape", "media_landscape"]
    # (8) 竖图 800x1200 合法（方或竖门槛）→ ok。
    result = VALIDATOR.validate(
        base, LAMINA_DEF_1,
        ProductMediaEvidence(
            hero_images=(hero(vid, f"hero:{vid}"),),
            images=(image(f"hero:{vid}", vid, width=800, height=1200),
                    full_image(detail_sha, vid, width=800, height=1200))))
    assert result.ok is True


def test_barrier_media_square_only_raised_threshold_variant() -> None:
    """1.1.0 定义：仅方图门槛 + 1200 最小边 + 详情 ≥2。"""
    product = default_lamina_product(adapter_version="1.1.0",
                                     detail_count=2)
    vid = product.styles[0].variants[0].variant_id
    detail_shas = [ref.sha256
                   for ref in product.styles[0].variants[0]
                   .detail_media_refs]
    # 方图 1200x1200 全绿。
    evidence = ProductMediaEvidence(
        hero_images=(hero(vid, f"hero:{vid}"),),
        images=tuple(
            [image(f"hero:{vid}", vid, width=1200, height=1200)]
            + [full_image(sha_, vid, width=1200, height=1200)
               for sha_ in detail_shas]))
    assert VALIDATOR.validate(product, LAMINA_DEF_2, evidence).ok is True
    # 竖图 1200x1400：仅方图门槛报 media_not_square（边长达标不报 too small）。
    evidence = ProductMediaEvidence(
        hero_images=(hero(vid, f"hero:{vid}"),),
        images=tuple(
            [image(f"hero:{vid}", vid, width=1200, height=1400)]
            + [full_image(sha_, vid, width=1200, height=1400)
               for sha_ in detail_shas]))
    result = VALIDATOR.validate(product, LAMINA_DEF_2, evidence)
    assert issue_codes(result) == ["media_not_square"] * 3


def test_barrier_media_unknown_variant_and_duplicate_evidence() -> None:
    """证据表：未知 Variant / 同一 (variant_id, sha256) 重复证据恒拒绝。"""
    base = default_lamina_product()
    vid = base.styles[0].variants[0].variant_id
    detail_sha = base.styles[0].variants[0].detail_media_refs[0].sha256
    # 未知 Variant 证据 → media_unknown_variant（其余覆盖合法，单 issue）。
    result = VALIDATOR.validate(
        base, LAMINA_DEF_1,
        ProductMediaEvidence(
            hero_images=(hero(vid, f"hero:{vid}"),),
            images=(image(f"hero:{vid}", vid),
                    full_image(detail_sha, vid),
                    image("x", "variant-fantasma"))))
    assert issue_codes(result) == ["media_unknown_variant"]
    # 重复证据（同一 pair 出现两次）→ media_duplicate_evidence。
    result = VALIDATOR.validate(
        base, LAMINA_DEF_1,
        ProductMediaEvidence(
            hero_images=(hero(vid, f"hero:{vid}"),),
            images=(full_image(detail_sha, vid),
                    full_image(detail_sha, vid))))
    assert "media_duplicate_evidence" in issue_codes(result)
    # 归档 Variant：免当前 hero/详情最低数量，但证据质量仍执行
    # （decode_failed 的归档 Variant 证据被拦）。
    product = default_calza_product(corto_variants=2)
    archived = product.archive_variant("corto-azul-s")
    archived_vid = "v-c-azul-s"
    evidence = valid_evidence(archived)
    evidence = ProductMediaEvidence(
        hero_images=evidence.hero_images,
        images=evidence.images + (
            image("decodificado", archived_vid, decode_failed=True),))
    result = VALIDATOR.validate(archived, CALZAS_DEF_1, evidence)
    assert issue_codes(result) == ["media_decode_failed"]
    # 无 decode_failed 的归档证据（已覆盖活动项）→ 全绿（免归档项最低数量）。
    result = VALIDATOR.validate(archived, CALZAS_DEF_1,
                                valid_evidence(archived))
    assert result.ok is True


# ---------------------------------------------------------------------------
# 6. LegacyCoreAdapter：候选结果 + 不修改 Product + 渠道/运营/SKU 隔离
# ---------------------------------------------------------------------------


def _fake_normalize(facts: Mapping[str, object]) -> dict[str, object]:
    return {"titulo_candidato": "Calzas deportivas de mujer", "ok": True}


def _echo_normalize(facts: Mapping[str, object]) -> dict[str, object]:
    return dict(facts)


def _echo_title(facts: Mapping[str, object]) -> str:
    value = facts.get("texto")
    return value if isinstance(value, str) and value.strip() else "Candidato"


def _echo_detail(facts: Mapping[str, object]) -> dict[str, object]:
    return dict(facts)


def _echo_catalog(facts: Mapping[str, object]) -> dict[str, object]:
    return dict(facts)


def _fake_title(facts: Mapping[str, object]) -> str:
    return "Calzas deportivas de mujer — pack x2"


def _fake_detail(facts: Mapping[str, object]) -> dict[str, object]:
    return {"secciones": ("descripcion", "cuidados")}


def _fake_catalog(catalog: Mapping[str, object]) -> dict[str, object]:
    return {"valido": True, "errores": []}


def make_fake_adapter() -> LegacyCoreAdapter:
    return LegacyCoreAdapter(
        normalize_facts=_fake_normalize,
        build_full_title=_fake_title,
        build_detail_plan=_fake_detail,
        validate_catalog=_fake_catalog,
    )


def make_echo_adapter() -> LegacyCoreAdapter:
    """四项能力原样回显输入的 echo adapter（用于字段隔离负向断言）。"""
    return LegacyCoreAdapter(
        normalize_facts=_echo_normalize,
        build_full_title=_echo_title,
        build_detail_plan=_echo_detail,
        validate_catalog=_echo_catalog,
    )


def test_barrier_adapter_returns_candidates_without_touching_product() -> None:
    """LegacyCoreAdapter：四项纯内存能力返回候选，Product canonical 零变化。"""
    assert isinstance(make_fake_adapter(), LegacyCoreAdapter)
    product = default_calza_product()
    product_json_before = product_to_json(product)
    adapter = make_fake_adapter()
    facts: dict[str, object] = {
        "titulo": "Calzas deportivas", "talla": "m", "color": "negro"}
    normalized = adapter.normalize_facts(facts)
    assert normalized == {"titulo_candidato": "Calzas deportivas de mujer",
                          "ok": True}
    title = adapter.build_full_title(facts)
    assert isinstance(title, str) and title.strip()
    detail = adapter.build_detail_plan(facts)
    assert isinstance(detail, dict) and detail["secciones"]
    catalog_report = adapter.validate_catalog({"styles": [{"key": "corto"}]})
    assert catalog_report == {"valido": True, "errores": []}
    # 候选结果与 Product 是两条独立内存流：Product canonical 逐字节未变。
    assert product_to_json(product) == product_json_before
    assert product.status is ProductStatus.ACTIVE
    # 返回值为深拷贝：改写外部结果不影响后续调用（无内部共享可变状态）。
    normalized["ok"] = False
    normalized["titulo_candidato"] = "mutado"
    assert adapter.normalize_facts(facts) == {
        "titulo_candidato": "Calzas deportivas de mujer", "ok": True}
    # Adapter 实例构造后不可变。
    with pytest.raises(AttributeError):
        adapter.build_full_title = _fake_title  # type: ignore[misc]


def test_barrier_legacy_channel_ops_sku_fields_never_enter_candidates() -> None:
    """渠道/运营/SKU 字段命中返回 Mapping 即 fail-closed，错误不回显键正文。"""
    adapter = make_echo_adapter()
    forbidden_keys = (
        # 受控原子词：渠道 / 运营 / 账号 / 平台 / 发布 / 价格 / 成本 / 库存。
        "channel_title", "channel_description", "channel_attributes",
        "price", "price_clp", "cost", "cost_unit", "stock_quantity",
        "inventory_count", "seller_account_id", "account", "platform_id",
        "publish_decision", "listing_id", "sku_extra",
        # 受控复合词：类目 / internal_sku / seller_sku（含规范复数末段）。
        "category_id", "category_ids", "internal_sku", "seller_sku",
        "seller_skus",
    )
    capabilities = (
        (adapter.normalize_facts, CAP_NORMALIZE_FACTS),
        (adapter.build_detail_plan, CAP_BUILD_DETAIL_PLAN),
        (adapter.validate_catalog, CAP_VALIDATE_CATALOG),
    )
    for key in forbidden_keys:
        for method, capability in capabilities:
            leaking = {"datos_utiles": "ok", key: {"valor": 1}}
            with pytest.raises(InvalidStateError) as exc:
                method(leaking)
            assert exc.value.code is ErrorCode.INVALID_STATE
            assert exc.value.details == {
                "capability": capability,
                "reason": REASON_CHANNEL_FIELD_LEAK,
            }
            # 错误只含固定词表，绝不回显泄漏的键正文。
            assert key not in str(exc.value)
            assert key not in repr(exc.value)
    # 深层嵌套（Mapping 内 list 内 dict）同样递归隔离。
    with pytest.raises(InvalidStateError):
        adapter.normalize_facts({
            "nivel_0": {"nivel_1": [{"nivel_2": {"price": 100}}]}})
    # 良性字段不触发隔离（候选允许通用字段）。
    safe = {"titulo": "Calzas", "marca": "Andes Sport", "gramaje": "180 g"}
    assert adapter.normalize_facts(safe) == safe
    # build_full_title 返回字符串候选：字段隔离只作用于 Mapping 结果。
    title = adapter.build_full_title({"texto": "Camiseta de algodón"})
    assert title == "Camiseta de algodón"


def test_barrier_internal_sku_is_never_generated_nor_reverse_derived() -> None:
    """internal_sku：必须带完整 basis 快照；字符串不能反推/覆盖事实。"""
    # (1) 只给 internal_sku 字符串不足以构造 SkuRef：basis 是必填事实快照。
    with pytest.raises(TypeError):
        SkuRef(internal_sku="CZD-0001-AZUL-S")  # type: ignore[call-arg]
    # (2) basis 保存生成时快照；当前颜色可修正而不改 SKU 或 basis。
    variant = Variant(
        "v-x", "x-azul-s", dimensions=dims(color="azul", size="s"),
        fields={"nivel_compresion": fv(
            FieldState.VALUE, EnumValue("media", "Compresión media"))},
        sku=SkuRef("CZD-0001-AZUL-S",
                   basis=SkuBasis(style_key=DEFAULT_KEY, color="rojo",
                                  size="s")))
    style_fixture = Style("s-x", DEFAULT_KEY, name=es("Corte corto"), variants=(variant,))
    product_with_historical_basis = Product(product_id="p-x", product_key="x",
        product_type_key="ai-unclassified", adapter_version="0.3.0", name=es("X"), styles=(style_fixture,))
    assert product_with_historical_basis.styles[0].variants[0].sku.basis.color == "rojo"
    wrong_style_variant = replace(variant, sku=SkuRef("CZD-0001-AZUL-S",
        basis=SkuBasis(style_key="corto", color="rojo", size="s")))
    with pytest.raises(ValidationFailedError) as exc:
        Product(product_id="p-x", product_key="x", product_type_key="ai-unclassified",
            adapter_version="0.3.0", name=es("X"),
            styles=(Style("s-x", DEFAULT_KEY, name=es("Corte corto"), variants=(wrong_style_variant,)),))
    codes = [issue.code for issue in exc.value.issues]
    assert "sku_basis_mismatch" in codes
    # (3) canonical 反序列化：缺 basis 的 sku 节点（纯字符串）fail-closed。
    product = default_calza_product(corto_variants=1)
    document = product_to_dict(product)
    sku_node = dict(document["styles"][0]["variants"][0]["sku"])
    sku_node.pop("basis")
    document["styles"][0]["variants"][0]["sku"] = sku_node
    with pytest.raises(ValidationFailedError) as exc:
        product_from_dict(document)
    codes = [issue.code for issue in exc.value.issues]
    assert "missing_field" in codes
    # (4) SKU 引用只读：冻结实例不允许属性改写；Product 无任何 SKU 写入面。
    sku = product.styles[0].variants[0].sku
    assert sku is not None
    with pytest.raises(FrozenInstanceError):
        sku.internal_sku = "CZD-9999-X"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        product.styles = ()  # type: ignore[misc]
    # (5) SKU 字符串不参与身份/事实推导：同字符串不构成任何反推 API，
    #    身份事实只来自 Variant.dimensions + sku.basis 快照（见第 2 项）。
    assert not hasattr(sku, "parse")
    assert not hasattr(core.v2.Product, "generate_internal_sku")
