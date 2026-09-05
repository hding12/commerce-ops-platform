"""S2-01B3 纯确定性 Product Validator 定向测试（先写后实现）。

覆盖（任务合同 S2-01B3）：

- 只读结果合同：``ProductValidationResult``（frozen+slots、按
  (field, code, message) 稳定排序、``ok`` 布尔语义）；``ImageEvidence`` /
  ``HeroImageEvidence`` / ``ProductMediaEvidence`` 不可变媒体证据；
  无状态 ``ProductValidator``。
- 精确版本匹配：product_type_key / adapter_version 任一不匹配即输出稳定
  issue（不回退 latest/current、不做近似选择），并跳过全部 schema 校验。
- 字段作用域：Definition 未声明的 field_key（unknown_field）或该 scope 无
  策略（missing_scope_policy）产生稳定 issue；非法声明状态
  （state_not_allowed）与 VALUE 恒允许。
- 必填与继承：按 Product→Style→Variant 用 core.v2 ``resolve_field_chain``
  解析；缺失声明=UNSET 不穿透父级；INHERIT 才沿父链；required 最终有效值
  必须是 VALUE（UNSET/NOT_APPLICABLE 均阻断）。
- 每类字段类型的精确类型与内容校验（TEXT 长度、INTEGER/DECIMAL 边界并拒绝
  bool/float、ENUM/MULTI_ENUM code 与 label_es 逐字一致、MEASUREMENT/RANGE/
  DURATION 标准 unit_code、IDENTIFIER scheme 白名单）。
- 维度三态：required 必须存在、not_used 必须不存在、optional 可有可无；
  multiple_styles_allowed=false 时活动 Style 不得超过一个。
- 媒体主分支：hero 每活动 Variant 恰 1 张、detail 最低数量、证据覆盖/重复/
  未知 Variant/缺元数据/解码失败/坏格式/横图/过小/仅方图门槛；归档 Variant
  不要求当前最低数量但其证据仍不得指向未知 Variant。
- 生命周期门：STOPPED/ARCHIVED 商品跳过 required/维度/单款式/媒体最低要求
  （结构声明校验仍执行）；不修改 Product/Definition/证据；稳定 issue 顺序。
- 全部纯内存、无网络/文件/sleep/skip/except-pass；测试用 B2 两个纯内存合成
  Product Type（calzas_deportivas / lamina_decorativa）+ 一个最小辅助定义
  （polera_basica）覆盖 style 作用域必填与 optional 维度语义。

本测试不读取正式商品、媒体、运行态或 secrets。
"""

from __future__ import annotations

import os
from dataclasses import FrozenInstanceError
from decimal import Decimal
from hashlib import sha256

import pytest

from core.v2.enums import (
    DimensionKey,
    FieldScope,
    FieldState,
    ItemStatus,
    ProductStatus,
)
from core.v2.errors import FieldIssue, InvalidArgumentError
from core.v2.fields import FieldValue, FormalText
from core.v2.models import MediaRef, Product, Style, Variant, VariantDims
from core.v2.values import (
    DecimalValue,
    DurationValue,
    EnumValue,
    IdentifierValue,
    MeasurementValue,
    MultiEnumValue,
    RangeValue,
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
    IdentifierConstraint,
    ImageOrientationPolicy,
    IntegerConstraint,
    MeasurementConstraint,
    MediaRequirements,
    MultiEnumConstraint,
    ProductTypeDefinition,
    ProductValidator,
    ProductValidationResult,
    HeroImageEvidence,
    ImageEvidence,
    ProductMediaEvidence,
    RangeConstraint,
    ScopeFieldPolicy,
    TextConstraint,
    UniquenessPolicy,
)


@pytest.fixture(scope="module", autouse=True)
def _explicit_temp_data_roots(tmp_path_factory: pytest.TempPathFactory) -> None:
    """显式临时数据根纪律：本模块纯内存，不读取这两个环境变量。"""
    root = tmp_path_factory.mktemp("v2-b3-validator-data-roots")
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
# 通用构造助手（B2 定义 API 层 + 领域模型层）
# ---------------------------------------------------------------------------


def es(text: str) -> FormalText:
    return FormalText(text)


def dec(text: str) -> DecimalValue:
    return DecimalValue(Decimal(text))


def opt(code: str, label_es: str) -> EnumOptionDefinition:
    return EnumOptionDefinition(code=code, label_es=label_es)


def states(*members: FieldState) -> frozenset[FieldState]:
    return frozenset(members)


def pol(scope: FieldScope, required: bool,
        *allowed: FieldState) -> ScopeFieldPolicy:
    return ScopeFieldPolicy(scope=scope, required=required,
                            allowed_states=states(*allowed))


def field(field_key: str, field_type: FieldType, constraints: object, *,
          label_es: str, label_zh: str, explanation_zh: str = "说明",
          policies: tuple[ScopeFieldPolicy, ...]) -> FieldDefinition:
    return FieldDefinition(
        field_key=field_key, field_type=field_type, constraints=constraints,
        label_es=es(label_es), label_zh=label_zh,
        explanation_zh=explanation_zh, scope_policies=policies)


def fv(state: FieldState, value: object = None) -> FieldValue:
    return FieldValue(state, value=value)


def dims(color: str | None = None, size: str | None = None) -> VariantDims:
    return VariantDims(color=color, size=size)


def media_ref(seed: str) -> MediaRef:
    """从 seed 生成稳定 64-hex sha 的 MediaRef（文件名不携带路径）。"""
    return MediaRef(sha256=sha256(seed.encode("utf-8")).hexdigest(),
                    filename="imagen.jpg")


def image(seed: str, variant_id: str, image_format: str = "jpeg",
          width: int | None = 800, height: int | None = 800,
          decode_failed: bool = False) -> ImageEvidence:
    """ImageEvidence：variant_id 显式传入，sha 由 seed 派生。"""
    return ImageEvidence(
        variant_id=variant_id,
        sha256=sha256(seed.encode("utf-8")).hexdigest(),
        image_format=image_format, width=width, height=height,
        decode_failed=decode_failed)


def hero(variant_id: str, seed: str) -> HeroImageEvidence:
    return HeroImageEvidence(variant_id=variant_id,
                             sha256=sha256(seed.encode("utf-8")).hexdigest())


def codes(result: ProductValidationResult) -> list[str]:
    return [issue.code for issue in result.issues]


def messages(result: ProductValidationResult) -> str:
    return "|".join(
        f"{issue.field}:{issue.code}:{issue.message}"
        for issue in result.issues)


def _issue_payload(result: ProductValidationResult) -> str:
    """把所有公开 issue 文本拼成单个字符串（用于“不回显正文”断言）。"""
    return messages(result)


def clean_evidence(variant_ids: tuple[str, ...],
                   detail_seeds: dict[str, tuple[str, ...]]) \
        -> ProductMediaEvidence:
    """为指定活动 Variant 构造全覆盖的合法媒体证据。

    ``variant_ids`` 中每个 Variant 恰一张 hero（seed ``f"hero:{vid}"``）；
    ``detail_seeds`` 为 {variant_id: (detail_seed, ...)}。图片默认
    jpeg 800x800（满足基础门槛）。
    """
    heroes: list[HeroImageEvidence] = []
    images: list[ImageEvidence] = []
    for vid in variant_ids:
        hero_seed = f"hero:{vid}"
        heroes.append(hero(vid, hero_seed))
        images.append(image(hero_seed, vid))
        for detail_seed in detail_seeds.get(vid, ()):
            images.append(image(detail_seed, vid))
    return ProductMediaEvidence(hero_images=tuple(heroes),
                                images=tuple(images))


# ---------------------------------------------------------------------------
# B2 两个纯内存合成定义（与 test_v2_product_type_definition 同源）
# ---------------------------------------------------------------------------


def make_type_a_fields() -> list[FieldDefinition]:
    return [
        field("marca", FieldType.TEXT,
              TextConstraint(max_length=120), label_es="Marca",
              label_zh="品牌",
              policies=(pol(FieldScope.PRODUCT, True),
                        pol(FieldScope.STYLE, False, FieldState.INHERIT),
                        pol(FieldScope.VARIANT, False, FieldState.INHERIT))),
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
        field("composicion", FieldType.MULTI_ENUM,
              MultiEnumConstraint(options=(
                  opt("algodon", "Algodón"), opt("poliester", "Poliéster"),
                  opt("elastano", "Elastano"))),
              label_es="Composición", label_zh="材质成分",
              policies=(pol(FieldScope.PRODUCT, True),
                        pol(FieldScope.STYLE, False, FieldState.INHERIT),
                        pol(FieldScope.VARIANT, False, FieldState.INHERIT))),
        field("peso_neto", FieldType.DECIMAL,
              DecimalConstraint(minimum=dec("0"), maximum=dec("20")),
              label_es="Peso neto", label_zh="净重（千克）",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("talla_cintura", FieldType.INTEGER,
              IntegerConstraint(minimum=50, maximum=160),
              label_es="Talla de cintura", label_zh="腰围尺码",
              policies=(pol(FieldScope.VARIANT, False, FieldState.UNSET),)),
        field("costura_reforzada", FieldType.BOOLEAN, BooleanConstraint(),
              label_es="Costura reforzada", label_zh="加固缝线",
              policies=(pol(FieldScope.VARIANT, True),)),
        field("gramaje_tejido", FieldType.MEASUREMENT,
              MeasurementConstraint(unit_code="g", allowed_units=("g",)),
              label_es="Gramaje del tejido", label_zh="面料克重",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("rango_largo", FieldType.RANGE,
              RangeConstraint(unit_code="cm", allowed_units=("cm",)),
              label_es="Rango de largo", label_zh="长度范围",
              policies=(pol(FieldScope.VARIANT, True),)),
        field("plazo_garantia", FieldType.DURATION,
              DurationConstraint(unit_code="mes", allowed_units=("mes",)),
              label_es="Plazo de garantía", label_zh="质保期限",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
    ]


def make_type_a() -> ProductTypeDefinition:
    return ProductTypeDefinition(
        product_type_key="calzas_deportivas",
        sku_category_code="CZD",
        name_es="Calzas deportivas",
        name_zh="运动紧身裤",
        adapter_version="1.0.0",
        fields=make_type_a_fields(),
        dimension_policy=DimensionPolicy(color=DimensionUsage.REQUIRED,
                                         size=DimensionUsage.REQUIRED),
        uniqueness=UniquenessPolicy(
            identity_dimensions=(DimensionKey.COLOR, DimensionKey.SIZE),
            multiple_styles_allowed=True),
        copy_rules=CopyRules(name_template_fields=("marca",),
                             description_fields=("descripcion_uso",)),
        media_requirements=MediaRequirements(),
    )


def make_type_b_fields() -> list[FieldDefinition]:
    return [
        field("titulo_obra", FieldType.TEXT,
              TextConstraint(max_length=200), label_es="Título de la obra",
              label_zh="作品标题",
              policies=(pol(FieldScope.PRODUCT, True),)),
        field("descripcion", FieldType.TEXT,
              TextConstraint(max_length=2000), label_es="Descripción",
              label_zh="描述",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("ean_obra", FieldType.IDENTIFIER,
              IdentifierConstraint(allowed_schemes=("ean13", "gtin14")),
              label_es="EAN de la obra", label_zh="作品 EAN",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("acabado", FieldType.ENUM,
              EnumConstraint(options=(
                  opt("mate", "Mate"), opt("brillante", "Brillante"),
                  opt("texturizado", "Texturizado"))),
              label_es="Acabado", label_zh="表面工艺",
              policies=(pol(FieldScope.PRODUCT, True),)),
        field("colores_impresion", FieldType.MULTI_ENUM,
              MultiEnumConstraint(options=(
                  opt("cian", "Cian"), opt("magenta", "Magenta"),
                  opt("amarillo", "Amarillo"), opt("negro", "Negro"))),
              label_es="Colores de impresión", label_zh="印刷颜色",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("peso_neto", FieldType.DECIMAL,
              DecimalConstraint(minimum=dec("0"), maximum=dec("50")),
              label_es="Peso neto", label_zh="净重（千克）",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("stock_objetivo", FieldType.INTEGER,
              IntegerConstraint(minimum=0, maximum=10000),
              label_es="Stock objetivo", label_zh="目标库存",
              policies=(pol(FieldScope.VARIANT, False, FieldState.UNSET),)),
        field("edicion_limitada", FieldType.BOOLEAN, BooleanConstraint(),
              label_es="Edición limitada", label_zh="限量版",
              policies=(pol(FieldScope.PRODUCT, True),)),
        field("gramaje_papel", FieldType.MEASUREMENT,
              MeasurementConstraint(unit_code="g",
                                    allowed_units=("g", "kg")),
              label_es="Gramaje del papel", label_zh="纸张克重",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),)),
        field("ancho_marco", FieldType.RANGE,
              RangeConstraint(unit_code="mm", allowed_units=("mm", "cm")),
              label_es="Ancho del marco", label_zh="画框宽度范围",
              policies=(pol(FieldScope.VARIANT, False, FieldState.UNSET),)),
        field("plazo_produccion", FieldType.DURATION,
              DurationConstraint(unit_code="dia",
                                 allowed_units=("dia", "semana")),
              label_es="Plazo de producción", label_zh="生产周期",
              policies=(pol(FieldScope.VARIANT, False, FieldState.UNSET),)),
        field("color_marco", FieldType.ENUM,
              EnumConstraint(options=(
                  opt("blanco", "Blanco"), opt("negro", "Negro"),
                  opt("natural", "Natural"))),
              label_es="Color del marco", label_zh="画框颜色",
              policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET,
                            FieldState.NOT_APPLICABLE),)),
    ]


def make_type_b() -> ProductTypeDefinition:
    return ProductTypeDefinition(
        product_type_key="lamina_decorativa",
        sku_category_code="LAM",
        name_es="Lámina decorativa",
        name_zh="装饰画芯",
        adapter_version="1.0.0",
        fields=make_type_b_fields(),
        dimension_policy=DimensionPolicy(color=DimensionUsage.NOT_USED,
                                         size=DimensionUsage.NOT_USED),
        uniqueness=UniquenessPolicy(identity_dimensions=(),
                                    multiple_styles_allowed=False),
        copy_rules=CopyRules(name_template_fields=("titulo_obra",),
                             description_fields=("descripcion",)),
        media_requirements=MediaRequirements(),
    )


def make_type_b_square() -> ProductTypeDefinition:
    """lamina_decorativa 的更高门槛版本（仅方图、详情 ≥2、最小边 1200）。"""
    base = make_type_b()
    return ProductTypeDefinition(
        product_type_key="lamina_decorativa",
        sku_category_code="LAM",
        name_es="Lámina decorativa",
        name_zh="装饰画芯",
        adapter_version="1.1.0",
        fields=base.fields,
        dimension_policy=base.dimension_policy,
        uniqueness=base.uniqueness,
        copy_rules=base.copy_rules,
        media_requirements=MediaRequirements(
            min_detail_images=2, min_image_side_px=1200,
            orientation=ImageOrientationPolicy.SQUARE_ONLY),
    )


def make_polera_definition() -> ProductTypeDefinition:
    """最小辅助定义：覆盖 style 作用域必填与 optional 维度语义。

    - ``material``：STYLE 作用域 required（允许 INHERIT）；PRODUCT 可选且
      允许 NOT_APPLICABLE/UNSET —— 父级 N/A/UNSET 阻断 style 必填。
    - ``etiqueta``：VARIANT 作用域 required（允许 INHERIT）；STYLE 可选
      INHERIT；PRODUCT 可选 UNSET —— 三层继承解析必填。
    - 维度：color OPTIONAL、size NOT_USED（维度三态中的 optional 语义）。
    """
    return ProductTypeDefinition(
        product_type_key="polera_basica",
        sku_category_code="PLB",
        name_es="Polera básica",
        name_zh="基础POLO衫",
        adapter_version="1.0.0",
        fields=(
            field("material", FieldType.TEXT,
                  TextConstraint(max_length=40), label_es="Material",
                  label_zh="材质",
                  policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET,
                                FieldState.NOT_APPLICABLE),
                            pol(FieldScope.STYLE, True, FieldState.INHERIT),
                            pol(FieldScope.VARIANT, False,
                                FieldState.INHERIT))),
            field("etiqueta", FieldType.TEXT,
                  TextConstraint(max_length=30), label_es="Etiqueta",
                  label_zh="洗标说明",
                  policies=(pol(FieldScope.PRODUCT, False, FieldState.UNSET),
                            pol(FieldScope.STYLE, False,
                                FieldState.INHERIT),
                            pol(FieldScope.VARIANT, True,
                                FieldState.INHERIT))),
        ),
        dimension_policy=DimensionPolicy(color=DimensionUsage.OPTIONAL,
                                         size=DimensionUsage.NOT_USED),
        uniqueness=UniquenessPolicy(
            identity_dimensions=(DimensionKey.COLOR,),
            multiple_styles_allowed=True),
        copy_rules=CopyRules(),
        media_requirements=MediaRequirements(),
    )


# ---------------------------------------------------------------------------
# 领域模型构造助手（A/B/Polera 商品）
# ---------------------------------------------------------------------------

def make_a_variant(variant_id: str, variant_key: str, color: str, size: str,
                   *,
                   fields: dict[str, FieldValue] | None = None,
                   status: ItemStatus = ItemStatus.ACTIVE,
                   details: tuple[MediaRef, ...] = ()) -> Variant:
    """类型 A 默认合规 Variant：必填 VARIANT 字段齐全 + color/size。"""
    merged = {
        "nivel_compresion": fv(FieldState.VALUE,
                               EnumValue("media", "Compresión media")),
        "costura_reforzada": fv(FieldState.VALUE, True),
        "rango_largo": fv(FieldState.VALUE,
                          RangeValue(dec("60"), dec("70"), "cm")),
    }
    if fields:
        merged.update(fields)
    return Variant(variant_id=variant_id, variant_key=variant_key,
                   status=status, dimensions=dims(color, size),
                   fields=merged, detail_media_refs=details)


def make_a_product(*, product_key: str = "calzas-1",
                   product_id: str = "p-calzas-1",
                   fields: dict[str, FieldValue] | None = None,
                   styles: tuple[Style, ...] | None = None,
                   status: ProductStatus = ProductStatus.ACTIVE) -> Product:
    """类型 A 默认合规商品：两个活动 Style（corto/largo），各一个 Variant。"""
    if fields is None:
        fields = {
            "marca": fv(FieldState.VALUE, es("Marca deportiva")),
            "composicion": fv(FieldState.VALUE, MultiEnumValue((
                EnumValue("algodon", "Algodón"),
                EnumValue("elastano", "Elastano")))),
        }
    if styles is None:
        styles = (
            Style("s-corto", "corto", name="Corte corto",
                  variants=(make_a_variant("v-c-1", "corto-azul-s",
                                           "azul", "s",
                                           details=(media_ref(
                                               "detail:corto"),)),)),
            Style("s-largo", "largo", name="Corte largo",
                  variants=(make_a_variant("v-l-1", "largo-negro-m",
                                           "negro", "m",
                                           details=(media_ref(
                                               "detail:largo"),)),)),
        )
    return Product(product_id=product_id, product_key=product_key,
                   name="Calzas deportivas", product_type_key="calzas_deportivas",
                   adapter_version="1.0.0", status=status, fields=fields,
                   styles=styles)


def make_b_variant(variant_id: str = "v-lam-1",
                   variant_key: str = "DEFAULT",
                   fields: dict[str, FieldValue] | None = None,
                   status: ItemStatus = ItemStatus.ACTIVE,
                   details: tuple[MediaRef, ...] = ()) -> Variant:
    return Variant(variant_id=variant_id, variant_key=variant_key,
                   status=status, dimensions=dims(),
                   fields=fields, detail_media_refs=details)


def make_b_product(*, product_key: str = "lamina-1",
                   product_id: str = "p-lamina-1",
                   fields: dict[str, FieldValue] | None = None,
                   variant: Variant | None = None,
                   styles: tuple[Style, ...] | None = None,
                   status: ProductStatus = ProductStatus.ACTIVE,
                   adapter_version: str = "1.0.0") -> Product:
    """类型 B 默认合规商品：单 DEFAULT Style + DEFAULT 空维度 Variant。"""
    if fields is None:
        fields = {
            "titulo_obra": fv(FieldState.VALUE, es("Obra de prueba")),
            "acabado": fv(FieldState.VALUE, EnumValue("mate", "Mate")),
            "edicion_limitada": fv(FieldState.VALUE, False),
        }
    if styles is None:
        if variant is None:
            variant = make_b_variant(details=(media_ref("detail:lam"),))
        styles = (Style("s-lam-1", "DEFAULT", name="Lámina base",
                        variants=(variant,)),)
    return Product(product_id=product_id, product_key=product_key,
                   name="Lámina decorativa", product_type_key="lamina_decorativa",
                   adapter_version=adapter_version, status=status,
                   fields=fields, styles=styles)


def evidence_for(product: Product) -> ProductMediaEvidence:
    """为商品的活动 Variant 自动生成覆盖证据（hero + detail 全覆盖）。"""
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
            images.append(image(hero_seed, variant_item.variant_id))
            for ref in variant_item.detail_media_refs:
                images.append(ImageEvidence(
                    variant_id=variant_item.variant_id,
                    sha256=ref.sha256, image_format="jpeg",
                    width=800, height=800))
    return ProductMediaEvidence(hero_images=tuple(heroes),
                                images=tuple(images))


VALIDATOR = ProductValidator()


# ---------------------------------------------------------------------------
# 结果合同：稳定排序 / ok / 不可变
# ---------------------------------------------------------------------------


def test_validation_result_sorts_issues_and_reports_ok() -> None:
    issues = (
        FieldIssue("z.field", "alpha_code", "message z"),
        FieldIssue("a.field", "beta_code", "message a"),
        FieldIssue("a.field", "alpha_code", "message b"),
    )
    result = ProductValidationResult(issues=issues)
    assert result.issues == (
        FieldIssue("a.field", "alpha_code", "message b"),
        FieldIssue("a.field", "beta_code", "message a"),
        FieldIssue("z.field", "alpha_code", "message z"),
    )
    assert result.ok is False
    assert ProductValidationResult(issues=()).ok is True
    with pytest.raises(FrozenInstanceError):
        result.issues = ()  # type: ignore[misc]


def test_validator_is_stateless_and_deterministic() -> None:
    definition = make_type_b()
    product = make_b_product()
    evidence = evidence_for(product)
    first = VALIDATOR.validate(product, definition, evidence)
    second = VALIDATOR.validate(product, definition, evidence)
    assert first == second
    assert first.issues == tuple(
        sorted(first.issues,
               key=lambda issue: (issue.field, issue.code, issue.message)))
    assert first.ok is True
    # 同一商品两次独立校验逐项相同（含顺序）。
    assert [i.to_public() for i in first.issues] == \
        [i.to_public() for i in second.issues]
    # ProductValidationResult 作为整体可哈希（frozen）。
    assert hash(first) == hash(second)


def test_validate_does_not_modify_products_definitions_or_evidence() -> None:
    definition = make_type_a()
    product = make_a_product()
    evidence = evidence_for(product)
    product_before = product
    definition_before = definition
    issues = VALIDATOR.validate(product, definition, evidence)
    assert product == product_before
    assert definition == definition_before
    assert isinstance(issues, ProductValidationResult)
    assert issues.ok is True


def test_validate_rejects_wrong_argument_types() -> None:
    definition = make_type_b()
    product = make_b_product()
    evidence = evidence_for(product)
    with pytest.raises(InvalidArgumentError):
        VALIDATOR.validate(None, definition, evidence)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        VALIDATOR.validate(product, None, evidence)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        VALIDATOR.validate(product, definition, None)  # type: ignore[arg-type]


def test_validate_rejects_subclassed_inputs_by_exact_type() -> None:
    """validate 只接受精确类型：可覆写属性/行为的子类一律拒绝。"""

    class EvilProduct(Product):
        __slots__ = ("noise",)

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            object.__setattr__(self, "noise", ["mutable"])

    class EvilDefinition(ProductTypeDefinition):
        __slots__ = ("noise",)

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            object.__setattr__(self, "noise", {})

        def self_check(self) -> None:  # 覆写行为：若被调用即失败
            raise AssertionError("self_check must never run on a subclass")

    class EvilEvidence(ProductMediaEvidence):
        __slots__ = ("noise",)

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            object.__setattr__(self, "noise", [])

    definition = make_type_b()
    product = make_b_product()
    evidence = evidence_for(product)
    base_kwargs = dict(
        product_type_key=definition.product_type_key,
        sku_category_code=definition.sku_category_code,
        name_es=definition.name_es, name_zh=definition.name_zh,
        adapter_version=definition.adapter_version,
        fields=definition.fields,
        dimension_policy=definition.dimension_policy,
        uniqueness=definition.uniqueness,
        copy_rules=definition.copy_rules,
        media_requirements=definition.media_requirements)

    evil_product = EvilProduct(
        product.product_id, product.product_key,
        name=product.name, product_type_key=product.product_type_key,
        adapter_version=product.adapter_version, fields=product.fields,
        styles=product.styles)
    evil_definition = EvilDefinition(**base_kwargs)
    evil_evidence = EvilEvidence(hero_images=evidence.hero_images,
                                 images=evidence.images)

    assert isinstance(evil_product, Product)  # isinstance 会放行
    assert isinstance(evil_definition, ProductTypeDefinition)
    assert isinstance(evil_evidence, ProductMediaEvidence)
    with pytest.raises(InvalidArgumentError):
        VALIDATOR.validate(evil_product, definition, evidence)
    with pytest.raises(InvalidArgumentError):
        VALIDATOR.validate(product, evil_definition, evidence)
    with pytest.raises(InvalidArgumentError):
        VALIDATOR.validate(product, definition, evil_evidence)
    # 覆写的 self_check 绝不执行（精确类型边界发生在任何方法调用之前）。
    with pytest.raises(InvalidArgumentError):
        VALIDATOR.validate(product, evil_definition, evidence)

    # 公开错误不回显子类名或正文。
    for call in (lambda: VALIDATOR.validate(evil_product, definition,
                                            evidence),
                 lambda: VALIDATOR.validate(product, evil_definition,
                                            evidence),
                 lambda: VALIDATOR.validate(product, definition,
                                            evil_evidence)):
        try:
            call()
        except InvalidArgumentError as exc:
            public = repr(exc.to_public())
            assert "Evil" not in public
            assert "noise" not in public
        else:  # pragma: no cover - 测试必须命中
            pytest.fail("subclassed input was accepted")


def test_validation_result_rejects_fieldissue_subclasses() -> None:
    """ProductValidationResult 只保存精确 FieldIssue，不长期保存子类。"""

    class EvilIssue(FieldIssue):
        __slots__ = ("noise",)

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            object.__setattr__(self, "noise", {"mutable": True})

    assert isinstance(EvilIssue("f", "c", "m"), FieldIssue)  # isinstance 放行
    with pytest.raises(InvalidArgumentError):
        ProductValidationResult(issues=(EvilIssue("f", "c", "m"),))  # type: ignore[arg-type]
    # 合法精确 FieldIssue 仍可构造。
    assert ProductValidationResult(
        issues=(FieldIssue("f", "c", "m"),)).issues == (
            FieldIssue("f", "c", "m"),)


# ---------------------------------------------------------------------------
# 精确版本匹配（无 latest/current 回退）
# ---------------------------------------------------------------------------


def test_validate_requires_exact_product_type_key() -> None:
    definition_b = make_type_b()
    product_a = make_a_product()
    result = VALIDATOR.validate(product_a, definition_b,
                                ProductMediaEvidence())
    assert result.ok is False
    assert [issue.code for issue in result.issues] == \
        ["product_type_key_mismatch"]
    # 匹配时（同一类型、同一版本）不再有匹配问题。
    ok_result = VALIDATOR.validate(
        product_a, make_type_a(),
        evidence_for(product_a))
    assert ok_result.ok is True
    assert all(issue.code not in ("product_type_key_mismatch",
                                  "adapter_version_mismatch")
               for issue in ok_result.issues)


def test_validate_requires_exact_adapter_version() -> None:
    definition_b11 = make_type_b_square()
    product_b = make_b_product()  # adapter_version=1.0.0
    result = VALIDATOR.validate(product_b, definition_b11,
                                evidence_for(product_b))
    assert result.ok is False
    assert [issue.code for issue in result.issues] == \
        ["adapter_version_mismatch"]


def test_validate_reports_all_mismatch_axes_and_skips_schema_checks() -> None:
    definition_b = make_type_b()
    product = make_b_product(adapter_version="9.9.9",
                             fields={"titulo_obra": fv(FieldState.VALUE,
                                                       es("X")),
                                     "acabado": fv(FieldState.VALUE,
                                                   EnumValue("mate",
                                                             "Mate")),
                                     "edicion_limitada":
                                         fv(FieldState.VALUE, False)})
    # product_type_key=lamina_decorativa（匹配），adapter=9.9.9（不匹配）；
    # 即便字段声明合法，也只输出 adapter_version_mismatch，不做任何 schema 校验。
    result = VALIDATOR.validate(product, definition_b, ProductMediaEvidence())
    assert codes(result) == ["adapter_version_mismatch"]
    # 两个轴都错 → 两个 mismatch issue。
    product_a = make_a_product()
    mismatched = Product(
        product_id="p-x", product_key="pk-x", name="Calzas deportivas",
        product_type_key="otro_tipo", adapter_version="9.9.9",
        fields=product_a.fields, styles=product_a.styles)
    result = VALIDATOR.validate(mismatched, make_type_a(),
                                ProductMediaEvidence())
    assert sorted(issue.code for issue in result.issues) == \
        sorted(["product_type_key_mismatch", "adapter_version_mismatch"])
    assert result.ok is False


# ---------------------------------------------------------------------------
# 声明作用域：未知字段 / scope 无策略 / 非法声明状态
# ---------------------------------------------------------------------------


def test_unknown_product_field_issues_without_echoing_key() -> None:
    secret_key = "".join(("campo_", "inventado_", "secreto_xyz"))
    product = make_b_product(fields={
        "titulo_obra": fv(FieldState.VALUE, es("Obra de prueba")),
        "acabado": fv(FieldState.VALUE, EnumValue("mate", "Mate")),
        "edicion_limitada": fv(FieldState.VALUE, False),
        secret_key: fv(FieldState.VALUE, es("Valor secreto")),
    })
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_for(product))
    assert not result.ok
    assert "unknown_field" in codes(result)
    public = _issue_payload(result)
    assert secret_key not in public
    assert "Valor secreto" not in public


def test_unknown_field_on_style_and_variant_is_reported() -> None:
    style_with_unknown = Style(
        "s-x", "extra", name="Estilo extra",
        fields={"campo_extra": fv(FieldState.VALUE, es("X"))},
        variants=(make_b_variant(variant_id="v-x", variant_key="extra",
                                 fields={"otro_campo":
                                         fv(FieldState.VALUE, es("Y"))}),))
    product = make_b_product(styles=(
        Style("s-lam-1", "DEFAULT", name="Lámina base",
              variants=(make_b_variant(),)),
        style_with_unknown,
    ))
    # 两个活动 Style：multiple_styles_allowed=false 会额外产生 issue；
    # unknown 字段无论层级都出现。
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_for(product))
    result_codes = codes(result)
    assert "unknown_field" in result_codes
    assert "multiple_styles_not_allowed" in result_codes
    # 未知字段 issue 不带任何 key 正文。
    public = _issue_payload(result)
    assert "campo_extra" not in public
    assert "otro_campo" not in public


def test_known_field_declared_without_scope_policy_issues() -> None:
    # nivel_compresion 只声明于 VARIANT scope（类型 A）；在 PRODUCT 上声明
    # → 该 scope 无策略（missing_scope_policy）。
    product = make_a_product(fields={
        "marca": fv(FieldState.VALUE, es("Marca deportiva")),
        "composicion": fv(FieldState.VALUE, MultiEnumValue((
            EnumValue("algodon", "Algodón"),))),
        "nivel_compresion": fv(FieldState.VALUE,
                               EnumValue("media", "Compresión media")),
    })
    result = VALIDATOR.validate(product, make_type_a(),
                                evidence_for(product))
    assert not result.ok
    assert "missing_scope_policy" in codes(result)
    # scope 无策略的字段 key 属 schema 已知字段，可安全出现在 field 路径。
    fields_with_issue = {i.field for i in result.issues}
    assert "fields.nivel_compresion" in fields_with_issue


def test_state_not_allowed_for_optional_identifier_field() -> None:
    # ean_obra 只允许 UNSET，不允许 NOT_APPLICABLE。
    product = make_b_product(fields={
        "titulo_obra": fv(FieldState.VALUE, es("Obra de prueba")),
        "acabado": fv(FieldState.VALUE, EnumValue("mate", "Mate")),
        "edicion_limitada": fv(FieldState.VALUE, False),
        "ean_obra": fv(FieldState.NOT_APPLICABLE),
    })
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_for(product))
    assert not result.ok
    assert "state_not_allowed" in codes(result)


def test_not_applicable_is_legal_when_policy_allows_it() -> None:
    # color_marco 允许 NOT_APPLICABLE/UNSET。
    product = make_b_product(fields={
        "titulo_obra": fv(FieldState.VALUE, es("Obra de prueba")),
        "acabado": fv(FieldState.VALUE, EnumValue("mate", "Mate")),
        "edicion_limitada": fv(FieldState.VALUE, False),
        "color_marco": fv(FieldState.NOT_APPLICABLE),
    })
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_for(product))
    assert result.ok is True, messages(result)


def test_unset_state_is_legal_on_policy_that_allows_it() -> None:
    # ean_obra 允许 UNSET（显式声明）→ 合法。
    product = make_b_product(fields={
        "titulo_obra": fv(FieldState.VALUE, es("Obra de prueba")),
        "acabado": fv(FieldState.VALUE, EnumValue("mate", "Mate")),
        "edicion_limitada": fv(FieldState.VALUE, False),
        "ean_obra": fv(FieldState.UNSET),
    })
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_for(product))
    assert result.ok is True, messages(result)


def test_value_state_always_allowed_even_when_policy_only_lists_inherit() -> None:
    # STYLE 策略仅允许 INHERIT，但 VALUE 恒允许。
    styles = (
        Style("s-p-1", "corta", name="Manga corta",
              fields={"material": fv(FieldState.VALUE, es("Algodón"))},
              variants=(Variant(
                  "v-p-1", "corta-base", dimensions=dims(),
                  fields={"etiqueta": fv(FieldState.VALUE, es("30 grados"))},
                  detail_media_refs=(media_ref("d1"),)),)),
        Style("s-p-2", "larga", name="Manga larga",
              fields={"material": fv(FieldState.VALUE, es("Poliéster"))},
              variants=(Variant(
                  "v-p-2", "larga-base", dimensions=dims(),
                  fields={"etiqueta": fv(FieldState.VALUE, es("40 grados"))},
                  detail_media_refs=(media_ref("d2"),)),)),
    )
    product = Product(
        product_id="p-polera-2", product_key="polera-2",
        name="Polera básica", product_type_key="polera_basica",
        adapter_version="1.0.0", fields={}, styles=styles)
    result = VALIDATOR.validate(product, make_polera_definition(),
                                evidence_for(product))
    assert result.ok is True, messages(result)


# ---------------------------------------------------------------------------
# 必填与继承
# ---------------------------------------------------------------------------


def test_required_product_field_missing() -> None:
    # 去掉必填的 titulo_obra。
    product = make_b_product(fields={
        "acabado": fv(FieldState.VALUE, EnumValue("mate", "Mate")),
        "edicion_limitada": fv(FieldState.VALUE, False),
    })
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_for(product))
    assert not result.ok
    assert "required_value_missing" in codes(result)
    assert any(i.field == "fields.titulo_obra" and
               i.code == "required_value_missing"
               for i in result.issues)


def test_required_variant_field_missing_blocks() -> None:
    # 类型 A 某活动 Variant 缺 costura_reforzada。
    styles = (
        Style("s-corto", "corto", name="Corte corto",
              variants=(Variant(
                  "v-c-1", "corto-azul-s", dimensions=dims("azul", "s"),
                  fields={
                      "nivel_compresion": fv(
                          FieldState.VALUE,
                          EnumValue("media", "Compresión media")),
                      "rango_largo": fv(FieldState.VALUE,
                                        RangeValue(dec("60"), dec("70"),
                                                   "cm")),
                  },
                  detail_media_refs=(media_ref("detail:corto"),)),)),
        Style("s-largo", "largo", name="Corte largo",
              variants=(make_a_variant("v-l-1", "largo-negro-m",
                                       "negro", "m",
                                       details=(media_ref(
                                           "detail:largo"),)),)),
    )
    product = make_a_product(styles=styles)
    result = VALIDATOR.validate(product, make_type_a(),
                                evidence_for(product))
    assert not result.ok
    assert "required_value_missing" in codes(result)
    assert any(i.field == "styles[0].variants[0].fields.costura_reforzada"
               for i in result.issues)


def test_inherit_resolves_three_levels_and_satisfies_variant_required() -> None:
    # polera：product VALUE → style INHERIT → variant INHERIT。
    styles = (
        Style("s-p-1", "corta", name="Manga corta",
              fields={"material": fv(FieldState.INHERIT),
                      "etiqueta": fv(FieldState.INHERIT)},
              variants=(Variant(
                  "v-p-1", "corta-base", dimensions=dims(),
                  fields={"etiqueta": fv(FieldState.INHERIT)},
                  detail_media_refs=(media_ref("d1"),)),)),
        Style("s-p-2", "larga", name="Manga larga",
              fields={"material": fv(FieldState.INHERIT),
                      "etiqueta": fv(FieldState.INHERIT)},
              variants=(Variant(
                  "v-p-2", "larga-base", dimensions=dims(),
                  fields={"etiqueta": fv(FieldState.INHERIT)},
                  detail_media_refs=(media_ref("d2"),)),)),
    )
    product = Product(
        product_id="p-polera-3", product_key="polera-3",
        name="Polera básica", product_type_key="polera_basica",
        adapter_version="1.0.0",
        fields={"material": fv(FieldState.VALUE, es("Algodón")),
                "etiqueta": fv(FieldState.VALUE, es("30 grados"))},
        styles=styles)
    result = VALIDATOR.validate(product, make_polera_definition(),
                                evidence_for(product))
    assert result.ok is True, messages(result)


def test_missing_declaration_is_unset_and_does_not_pierce_parent() -> None:
    # variant INHERIT → style 未声明（=UNSET 阻断）→ required 缺失。
    styles = (
        Style("s-p-1", "corta", name="Manga corta",
              fields={"material": fv(FieldState.INHERIT)},
              variants=(Variant(
                  "v-p-1", "corta-base", dimensions=dims(),
                  fields={"etiqueta": fv(FieldState.VALUE, es("30 grados"))},
                  detail_media_refs=(media_ref("d1"),)),)),
        Style("s-p-2", "larga", name="Manga larga",
              fields={"material": fv(FieldState.INHERIT)},
              variants=(Variant(
                  "v-p-2", "larga-base", dimensions=dims(),
                  fields={"etiqueta": fv(FieldState.INHERIT)},
                  detail_media_refs=(media_ref("d2"),)),)),
    )
    product = Product(
        product_id="p-polera-4", product_key="polera-4",
        name="Polera básica", product_type_key="polera_basica",
        adapter_version="1.0.0",
        fields={"material": fv(FieldState.VALUE, es("Algodón")),
                "etiqueta": fv(FieldState.VALUE, es("30 grados"))},
        styles=styles)
    result = VALIDATOR.validate(product, make_polera_definition(),
                                evidence_for(product))
    assert not result.ok
    assert "required_value_missing" in codes(result)
    assert any(i.field == "styles[1].variants[0].fields.etiqueta"
               for i in result.issues)


def test_style_required_blocked_by_not_applicable_parent() -> None:
    # material：product 声明 NOT_APPLICABLE（允许），style larga INHERIT
    # → 有效 N/A，required 阻断；style corta 自声明 VALUE 满足。
    styles = (
        Style("s-p-1", "corta", name="Manga corta",
              fields={"material": fv(FieldState.VALUE, es("Algodón"))},
              variants=(Variant(
                  "v-p-1", "corta-base", dimensions=dims(),
                  fields={"etiqueta": fv(FieldState.VALUE, es("30 grados"))},
                  detail_media_refs=(media_ref("d1"),)),)),
        Style("s-p-2", "larga", name="Manga larga",
              fields={"material": fv(FieldState.INHERIT)},
              variants=(Variant(
                  "v-p-2", "larga-base", dimensions=dims(),
                  fields={"etiqueta": fv(FieldState.VALUE, es("40 grados"))},
                  detail_media_refs=(media_ref("d2"),)),)),
    )
    product = Product(
        product_id="p-polera-5", product_key="polera-5",
        name="Polera básica", product_type_key="polera_basica",
        adapter_version="1.0.0",
        fields={"material": fv(FieldState.NOT_APPLICABLE)},
        styles=styles)
    result = VALIDATOR.validate(product, make_polera_definition(),
                                evidence_for(product))
    assert not result.ok
    assert "required_value_missing" in codes(result)
    assert any(i.field == "styles[1].fields.material"
               for i in result.issues)
    # style corta 的 VALUE 不受影响。
    assert not any(i.field == "styles[0].fields.material"
                   for i in result.issues)


def test_style_required_blocked_by_unset_parent() -> None:
    # material：product 未声明（=UNSET），style INHERIT → 阻断。
    styles = (
        Style("s-p-1", "corta", name="Manga corta",
              fields={"material": fv(FieldState.VALUE, es("Algodón"))},
              variants=(Variant(
                  "v-p-1", "corta-base", dimensions=dims(),
                  fields={"etiqueta": fv(FieldState.VALUE, es("30 grados"))},
                  detail_media_refs=(media_ref("d1"),)),)),
        Style("s-p-2", "larga", name="Manga larga",
              fields={"material": fv(FieldState.INHERIT)},
              variants=(Variant(
                  "v-p-2", "larga-base", dimensions=dims(),
                  fields={"etiqueta": fv(FieldState.VALUE, es("40 grados"))},
                  detail_media_refs=(media_ref("d2"),)),)),
    )
    product = Product(
        product_id="p-polera-6", product_key="polera-6",
        name="Polera básica", product_type_key="polera_basica",
        adapter_version="1.0.0", fields={}, styles=styles)
    result = VALIDATOR.validate(product, make_polera_definition(),
                                evidence_for(product))
    assert not result.ok
    assert any(i.field == "styles[1].fields.material" and
               i.code == "required_value_missing"
               for i in result.issues)


def test_required_field_does_not_leak_through_archived_style() -> None:
    # 归档 Style 不承担必填；活动 Style 仍必须满足。
    archived_style = Style(
        "s-arch", "archivada", name="Estilo archivado",
        status=ItemStatus.ARCHIVED,
        variants=(Variant(
            "v-arch-1", "arch-base", dimensions=dims(),
            fields={"etiqueta": fv(FieldState.VALUE, es("30 grados"))},
            detail_media_refs=(media_ref("d-arch"),)),))
    active_style = Style(
        "s-live", "activa", name="Estilo activo",
        fields={"material": fv(FieldState.INHERIT)},
        variants=(Variant(
            "v-live-1", "live-base", dimensions=dims(),
            fields={"etiqueta": fv(FieldState.VALUE, es("40 grados"))},
            detail_media_refs=(media_ref("d-live"),)),))
    product = Product(
        product_id="p-polera-7", product_key="polera-7",
        name="Polera básica", product_type_key="polera_basica",
        adapter_version="1.0.0",
        fields={"material": fv(FieldState.VALUE, es("Algodón"))},
        styles=(archived_style, active_style))
    result = VALIDATOR.validate(product, make_polera_definition(),
                                evidence_for(product))
    assert result.ok is True, messages(result)


# ---------------------------------------------------------------------------
# 字段类型与内容校验（每类字段类型）
# ---------------------------------------------------------------------------


def _base_b_fields() -> dict[str, FieldValue]:
    return {
        "titulo_obra": fv(FieldState.VALUE, es("Obra de prueba")),
        "acabado": fv(FieldState.VALUE, EnumValue("mate", "Mate")),
        "edicion_limitada": fv(FieldState.VALUE, False),
    }


def test_text_type_and_length_checks() -> None:
    # marca 应为 FormalText；int 值 → 类型不匹配。
    product_a = make_a_product(fields={
        "marca": fv(FieldState.VALUE, 7),
        "composicion": fv(FieldState.VALUE, MultiEnumValue((
            EnumValue("algodon", "Algodón"),))),
    })
    result = VALIDATOR.validate(product_a, make_type_a(),
                                evidence_for(product_a))
    assert "value_type_mismatch" in codes(result)

    # descripcion_uso（TEXT max 400）超长 → text_too_long。
    product_b = make_b_product(fields={
        **_base_b_fields(),
        "descripcion": fv(FieldState.VALUE, es("x" * 3000)),
    })
    result = VALIDATOR.validate(product_b, make_type_b(),
                                evidence_for(product_b))
    assert "text_too_long" in codes(result)
    long_field = es("x" * 2100)  # descripcion 上限 2000
    product_b2 = make_b_product(fields={
        **_base_b_fields(),
        "descripcion": fv(FieldState.VALUE, long_field),
    })
    result = VALIDATOR.validate(product_b2, make_type_b(),
                                evidence_for(product_b2))
    assert any(i.code == "text_too_long" and
               i.field == "fields.descripcion" for i in result.issues)


def test_integer_checks_reject_bool_and_bounds() -> None:
    # talla_cintura（INTEGER 50..160）：bool → 类型不匹配。
    styles = _a_styles_with_variant_fields({
        "talla_cintura": fv(FieldState.VALUE, True),
    })
    product = make_a_product(styles=styles)
    result = VALIDATOR.validate(product, make_type_a(),
                                evidence_for(product))
    assert "value_type_mismatch" in codes(result)
    # 200 超出上限 → integer_out_of_bounds。
    styles = _a_styles_with_variant_fields({
        "talla_cintura": fv(FieldState.VALUE, 200),
    })
    product = make_a_product(styles=styles)
    result = VALIDATOR.validate(product, make_type_a(),
                                evidence_for(product))
    assert "integer_out_of_bounds" in codes(result)


def _a_styles_with_variant_fields(
        extra_fields: dict[str, FieldValue]) -> tuple[Style, ...]:
    def var(style_key: str, vid: str, vkey: str, color: str, size: str,
            sid: str, name: str) -> Variant:
        merged = dict(extra_fields)
        merged.setdefault("nivel_compresion", fv(
            FieldState.VALUE, EnumValue("media", "Compresión media")))
        merged.setdefault("costura_reforzada", fv(FieldState.VALUE, True))
        merged.setdefault("rango_largo", fv(
            FieldState.VALUE, RangeValue(dec("60"), dec("70"), "cm")))
        return Variant(variant_id=vid, variant_key=vkey, dimensions=dims(
            color, size), fields=merged,
            detail_media_refs=(media_ref(f"detail:{vid}"),))

    return (
        Style("s-corto", "corto", name="Corte corto",
              variants=(var("corto", "v-c-1", "corto-azul-s", "azul", "s",
                            "s-corto", "Corte corto"),)),
        Style("s-largo", "largo", name="Corte largo",
              variants=(var("largo", "v-l-1", "largo-negro-m", "negro",
                            "m", "s-largo", "Corte largo"),)),
    )


def test_decimal_checks_reject_bool_float_and_bounds() -> None:
    # peso_neto（类型 A：DECIMAL 0..20）：bool → value_type_mismatch。
    product = make_a_product(fields={
        "marca": fv(FieldState.VALUE, es("Marca deportiva")),
        "composicion": fv(FieldState.VALUE, MultiEnumValue((
            EnumValue("algodon", "Algodón"),))),
        "peso_neto": fv(FieldState.VALUE, True),
    })
    result = VALIDATOR.validate(product, make_type_a(),
                                evidence_for(product))
    assert "value_type_mismatch" in codes(result)
    # 50 > 20 → decimal_out_of_bounds。
    product = make_a_product(fields={
        "marca": fv(FieldState.VALUE, es("Marca deportiva")),
        "composicion": fv(FieldState.VALUE, MultiEnumValue((
            EnumValue("algodon", "Algodón"),))),
        "peso_neto": fv(FieldState.VALUE, dec("50")),
    })
    result = VALIDATOR.validate(product, make_type_a(),
                                evidence_for(product))
    assert "decimal_out_of_bounds" in codes(result)


def test_boolean_checks_reject_integer_payload() -> None:
    # costura_reforzada（BOOLEAN required）用 int 1 → 类型不匹配。
    styles = _a_styles_with_variant_fields({
        "costura_reforzada": fv(FieldState.VALUE, 1),
    })
    product = make_a_product(styles=styles)
    result = VALIDATOR.validate(product, make_type_a(),
                                evidence_for(product))
    assert "value_type_mismatch" in codes(result)
    # 正确 bool 值通过。
    clean_product = make_a_product()
    result = VALIDATOR.validate(clean_product, make_type_a(),
                                evidence_for(clean_product))
    assert result.ok is True, messages(result)


def test_enum_code_and_label_must_match_definition() -> None:
    # code 不存在于定义 → enum_code_not_allowed。
    styles = _a_styles_with_variant_fields({
        "nivel_compresion": fv(FieldState.VALUE,
                               EnumValue("extrema", "Compresión extrema")),
    })
    product = make_a_product(styles=styles)
    result = VALIDATOR.validate(product, make_type_a(),
                                evidence_for(product))
    assert "enum_code_not_allowed" in codes(result)

    # code 存在但 label 与定义逐字不一致 → enum_label_mismatch。
    secret_label = "ETIQUETA-OCULTA-777"
    styles = _a_styles_with_variant_fields({
        "nivel_compresion": fv(FieldState.VALUE,
                               EnumValue("media", secret_label)),
    })
    product = make_a_product(styles=styles)
    result = VALIDATOR.validate(product, make_type_a(),
                                evidence_for(product))
    assert "enum_label_mismatch" in codes(result)
    assert secret_label not in _issue_payload(result)


def test_multi_enum_items_are_validated_individually() -> None:
    # composicion 含非法 code → enum_code_not_allowed。
    product = make_a_product(fields={
        "marca": fv(FieldState.VALUE, es("Marca deportiva")),
        "composicion": fv(FieldState.VALUE, MultiEnumValue((
            EnumValue("algodon", "Algodón"),
            EnumValue("lana", "Lana"),
            EnumValue("elastano", "Elastano")))),
    })
    result = VALIDATOR.validate(product, make_type_a(),
                                evidence_for(product))
    assert "enum_code_not_allowed" in codes(result)
    # label 不一致同样被逐项校验。
    product = make_a_product(fields={
        "marca": fv(FieldState.VALUE, es("Marca deportiva")),
        "composicion": fv(FieldState.VALUE, MultiEnumValue((
            EnumValue("algodon", "Algodón"),
            EnumValue("poliester", "TEXTO-INVALIDO-999")))),
    })
    result = VALIDATOR.validate(product, make_type_a(),
                                evidence_for(product))
    assert "enum_label_mismatch" in codes(result)


def test_measurement_range_duration_require_standard_unit() -> None:
    # gramaje_tejido 标准单位 g，kg 不是标准单位（即使允许单位含 kg）。
    product = make_b_product(fields={
        **_base_b_fields(),
        "gramaje_papel": fv(FieldState.VALUE,
                            MeasurementValue(dec("180"), "kg")),
    })
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_for(product))
    assert "non_standard_unit" in codes(result)

    # rango_largo 标准 cm；声明 m → non_standard_unit；unit None → 同 issue。
    styles = _a_styles_with_variant_fields({
        "rango_largo": fv(FieldState.VALUE,
                          RangeValue(dec("60"), dec("70"), "m")),
    })
    product = make_a_product(styles=styles)
    result = VALIDATOR.validate(product, make_type_a(),
                                evidence_for(product))
    assert "non_standard_unit" in codes(result)

    # plazo_produccion（VARIANT scope，标准单位 dia）在活动 Variant 上声明。
    variant = make_b_variant(fields={
        "plazo_produccion": fv(FieldState.VALUE,
                                DurationValue(dec("5"), "semana")),
    })
    product = make_b_product(variant=variant)
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_for(product))
    assert "non_standard_unit" in codes(result)


def test_identifier_scheme_whitelist_enforced_when_scheme_present() -> None:
    # 非空 scheme 必须位于白名单。
    product = make_b_product(fields={
        **_base_b_fields(),
        "ean_obra": fv(FieldState.VALUE,
                       IdentifierValue("0123456789012", scheme="upca")),
    })
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_for(product))
    assert "identifier_scheme_not_allowed" in codes(result)
    # scheme 在白名单（ean13）或为空均合法。
    product = make_b_product(fields={
        **_base_b_fields(),
        "ean_obra": fv(FieldState.VALUE,
                       IdentifierValue("0123456789012", scheme="ean13")),
    })
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_for(product))
    assert result.ok is True, messages(result)


def test_wrong_structured_value_class_is_a_type_mismatch() -> None:
    # ENUM 字段给 MultiEnumValue → 类型不匹配（即使内容是合法枚举）。
    styles = _a_styles_with_variant_fields({
        "nivel_compresion": fv(FieldState.VALUE, MultiEnumValue((
            EnumValue("media", "Compresión media"),))),
    })
    product = make_a_product(styles=styles)
    result = VALIDATOR.validate(product, make_type_a(),
                                evidence_for(product))
    assert "value_type_mismatch" in codes(result)


def test_public_issues_never_echo_declared_values() -> None:
    secret = "".join(("SECRETO-ABC", "-1234567890"))
    # 合法结构但内容超长（触发 text_too_long）：正文不得进入任何公开 issue。
    product = make_b_product(fields={
        "titulo_obra": fv(FieldState.VALUE, es("Obra")),
        "acabado": fv(FieldState.VALUE, EnumValue("mate", "Mate")),
        "edicion_limitada": fv(FieldState.VALUE, False),
        "descripcion": fv(FieldState.VALUE, es(secret * 100)),
    })
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_for(product))
    assert not result.ok  # descripcion 超长产生 text_too_long
    assert secret not in _issue_payload(result)


# ---------------------------------------------------------------------------
# 维度三态 / 单款式唯一性
# ---------------------------------------------------------------------------


def test_dimension_required_when_missing() -> None:
    # 类型 A：活动 Variant 缺 color → dimension_required。
    styles = (
        Style("s-corto", "corto", name="Corte corto",
              variants=(Variant(
                  "v-c-1", "corto-azul-s", dimensions=dims(size="s"),
                  fields={
                      "nivel_compresion": fv(
                          FieldState.VALUE,
                          EnumValue("media", "Compresión media")),
                      "costura_reforzada": fv(FieldState.VALUE, True),
                      "rango_largo": fv(FieldState.VALUE,
                                        RangeValue(dec("60"), dec("70"),
                                                   "cm")),
                  },
                  detail_media_refs=(media_ref("d1"),)),)),
        Style("s-largo", "largo", name="Corte largo",
              variants=(make_a_variant("v-l-1", "largo-negro-m",
                                       "negro", "m",
                                       details=(media_ref("d2"),)),)),
    )
    product = make_a_product(styles=styles)
    result = VALIDATOR.validate(product, make_type_a(),
                                evidence_for(product))
    assert "dimension_required" in codes(result)
    assert any(i.field == "styles[0].variants[0].dimensions.color"
               for i in result.issues)


def test_dimension_not_allowed_when_not_used() -> None:
    # 类型 B：color/size 均 not_used；携带 color → dimension_not_allowed。
    variant = Variant(
        "v-lam-x", "lamina-roja", dimensions=dims(color="rojo"),
        detail_media_refs=(media_ref("d-x"),))
    product = make_b_product(variant=variant)
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_for(product))
    assert "dimension_not_allowed" in codes(result)


def test_optional_dimension_accepts_presence_and_absence() -> None:
    # polera：color optional —— 有 color 与无 color 的 Variant 都合法。
    def style_pair(color_first: str | None) -> tuple[Style, Style]:
        first_variant = Variant(
            "v-p-1", "corta-base", dimensions=dims(color=color_first),
            fields={"etiqueta": fv(FieldState.VALUE, es("30 grados"))},
            detail_media_refs=(media_ref("d1"),))
        second_variant = Variant(
            "v-p-2", "larga-base", dimensions=dims(),
            fields={"etiqueta": fv(FieldState.VALUE, es("40 grados"))},
            detail_media_refs=(media_ref("d2"),))
        return (
            Style("s-p-1", "corta", name="Manga corta",
                  fields={"material": fv(FieldState.VALUE, es("Algodón"))},
                  variants=(first_variant,)),
            Style("s-p-2", "larga", name="Manga larga",
                  fields={"material": fv(FieldState.VALUE, es("Algodón"))},
                  variants=(second_variant,)),
        )

    # color 出现（rojo）与不出现均合法。
    product = Product(
        product_id="p-polera-8", product_key="polera-8",
        name="Polera básica", product_type_key="polera_basica",
        adapter_version="1.0.0",
        fields={"material": fv(FieldState.VALUE, es("Algodón"))},
        styles=style_pair("rojo"))
    result = VALIDATOR.validate(product, make_polera_definition(),
                                evidence_for(product))
    assert result.ok is True, messages(result)

    # not_used 的 size 出现 → dimension_not_allowed。
    first_variant = Variant(
        "v-p-1", "corta-base", dimensions=dims(size="m"),
        fields={"etiqueta": fv(FieldState.VALUE, es("30 grados"))},
        detail_media_refs=(media_ref("d1"),))
    product_bad = Product(
        product_id="p-polera-9", product_key="polera-9",
        name="Polera básica", product_type_key="polera_basica",
        adapter_version="1.0.0",
        fields={"material": fv(FieldState.VALUE, es("Algodón"))},
        styles=(
            Style("s-p-1", "corta", name="Manga corta",
                  fields={"material": fv(FieldState.VALUE, es("Algodón"))},
                  variants=(first_variant,)),
            Style("s-p-2", "larga", name="Manga larga",
                  fields={"material": fv(FieldState.VALUE, es("Algodón"))},
                  variants=(Variant(
                      "v-p-2", "larga-base", dimensions=dims(),
                      fields={"etiqueta": fv(FieldState.VALUE,
                                              es("40 grados"))},
                      detail_media_refs=(media_ref("d2"),)),)),
        ))
    result = VALIDATOR.validate(product_bad, make_polera_definition(),
                                evidence_for(product_bad))
    assert "dimension_not_allowed" in codes(result)


def test_multiple_styles_forbidden_when_policy_disallows() -> None:
    # 类型 B（multiple_styles_allowed=False）出现两个活动 Style → issue。
    def style_variant(sid: str, skey: str, vid: str, vkey: str,
                      detail_seed: str) -> Style:
        return Style(sid, skey, name=skey,
                     variants=(make_b_variant(variant_id=vid,
                                              variant_key=vkey,
                                              details=(media_ref(
                                                  detail_seed),)),))

    style_a = style_variant("s-a", "obra-a", "v-a", "v-a", "d-a")
    style_b = style_variant("s-b", "obra-b", "v-b", "v-b", "d-b")
    product = make_b_product(styles=(style_a, style_b))
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_for(product))
    assert "multiple_styles_not_allowed" in codes(result)
    # 归档 Style 不计入活动 Style 数。
    archived = Style("s-b-arch", "obra-b", name="Obra B",
                     status=ItemStatus.ARCHIVED,
                     variants=(make_b_variant(variant_id="v-b",
                                              variant_key="v-b",
                                              details=(media_ref("d-b"),)),))
    product = make_b_product(styles=(style_a, archived))
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_for(product))
    assert "multiple_styles_not_allowed" not in codes(result)
    assert result.ok is True, messages(result)


# ---------------------------------------------------------------------------
# 媒体证据
# ---------------------------------------------------------------------------


def test_evidence_requires_verbatim_identity_token_and_format() -> None:
    """证据 variant_id/image_format 必须原样满足稳定合同，不做 strip/归一。"""
    sha_hex = "a" * 64
    # variant_id 稳定 identity token：首尾空白不得被 strip 后静默接受。
    with pytest.raises(InvalidArgumentError):
        ImageEvidence(variant_id=" v1 ", sha256=sha_hex,
                      image_format="jpeg", width=800, height=800)
    with pytest.raises(InvalidArgumentError):
        HeroImageEvidence(variant_id=" v1 ", sha256=sha_hex)
    # image_format：不做 trim/大小写归一；" jpeg "/"JPEG" 直接拒绝。
    with pytest.raises(InvalidArgumentError):
        ImageEvidence(variant_id="v1", sha256=sha_hex,
                      image_format=" jpeg ", width=800, height=800)
    with pytest.raises(InvalidArgumentError):
        ImageEvidence(variant_id="v1", sha256=sha_hex,
                      image_format="JPEG", width=800, height=800)
    # 原样 canonical 输入仍合法（合法格式集合仍由 Validator 判断）。
    valid = ImageEvidence(variant_id="v1", sha256=sha_hex,
                          image_format="jpeg", width=800, height=800)
    assert valid.variant_id == "v1"
    assert valid.image_format == "jpeg"
    # 公开错误不回显输入正文。
    for build in (
            lambda: ImageEvidence(variant_id=" v1 ", sha256=sha_hex,
                                  image_format="jpeg", width=800,
                                  height=800),
            lambda: ImageEvidence(variant_id="v1", sha256=sha_hex,
                                  image_format="JPEG", width=800,
                                  height=800)):
        try:
            build()
        except InvalidArgumentError as exc:
            public = repr(exc.to_public())
            assert " v1 " not in public
            assert "JPEG" not in public
        else:  # pragma: no cover - 测试必须命中
            pytest.fail("non-canonical evidence input was accepted")


def test_media_positive_case_with_hero_and_details() -> None:
    product = make_b_product()
    evidence = evidence_for(product)
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert result.ok is True, messages(result)


def test_media_handwritten_positive_case_without_helpers() -> None:
    """手写正向用例（不依赖 evidence_for helper）：
    1 hero + 1 detail + 两份元数据通过。"""
    hero_sha = "ab" * 32
    detail_sha = "cd" * 32
    variant_item = Variant(
        "v-manual", "DEFAULT", dimensions=dims(),
        detail_media_refs=(MediaRef(sha256=detail_sha),))
    product = Product(
        product_id="p-manual", product_key="lamina-manual",
        name="Lámina decorativa", product_type_key="lamina_decorativa",
        adapter_version="1.0.0",
        fields={
            "titulo_obra": fv(FieldState.VALUE, es("Obra manual")),
            "acabado": fv(FieldState.VALUE, EnumValue("mate", "Mate")),
            "edicion_limitada": fv(FieldState.VALUE, False),
        },
        styles=(Style("s-manual", "DEFAULT", name="Lámina base",
                      variants=(variant_item,)),))
    evidence = ProductMediaEvidence(
        hero_images=(HeroImageEvidence(variant_id="v-manual",
                                       sha256=hero_sha),),
        images=(
            ImageEvidence(variant_id="v-manual", sha256=hero_sha,
                          image_format="jpeg", width=800, height=800),
            ImageEvidence(variant_id="v-manual", sha256=detail_sha,
                          image_format="png", width=1200, height=1200),
        ))
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert result.ok is True, messages(result)


def test_media_hero_missing_for_active_variant() -> None:
    product = make_b_product()
    evidence = ProductMediaEvidence(
        hero_images=(),
        images=(image("detail:lam", "v-lam-1"),))
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert "media_hero_missing" in codes(result)


def test_media_duplicate_hero_assignments() -> None:
    product = make_b_product()
    evidence = ProductMediaEvidence(
        hero_images=(hero("v-lam-1", "hero-a"),
                     hero("v-lam-1", "hero-b")),
        images=(image("hero-a", "v-lam-1"),
                image("hero-b", "v-lam-1"),
                image("detail:lam", "v-lam-1")))
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert "media_hero_duplicate" in codes(result)


def test_media_unknown_variant_referenced_by_hero_or_image() -> None:
    product = make_b_product()
    evidence = ProductMediaEvidence(
        hero_images=(hero("fantasma-v", "hero-a"),),
        images=(image("hero-a", "fantasma-v"),))
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert "media_unknown_variant" in codes(result)
    # 同一 evidence 指向的非法 Variant 不会产生“重复证据”误报。
    assert "media_duplicate_evidence" not in codes(result)


def test_media_missing_evidence_for_referenced_image() -> None:
    # hero 有绑定但缺 ImageEvidence。
    product = make_b_product()
    evidence = ProductMediaEvidence(
        hero_images=(hero("v-lam-1", "hero-a"),),
        images=(image("detail:lam", "v-lam-1"),))
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert "media_missing_evidence" in codes(result)


def test_media_duplicate_evidence_for_same_pair() -> None:
    product = make_b_product()
    evidence = ProductMediaEvidence(
        hero_images=(hero("v-lam-1", "hero-a"),),
        images=(image("hero-a", "v-lam-1"),
                image("hero-a", "v-lam-1"),
                image("detail:lam", "v-lam-1")))
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert "media_duplicate_evidence" in codes(result)


def test_stopped_or_archived_product_still_rejects_duplicate_evidence() -> None:
    """回归：STOPPED/ARCHIVED 商品虽跳过当前媒体最低数量，但同一
    (variant_id, sha256) 的重复证据仍产生稳定 issue。"""
    duplicate_images = (
        image("hero-a", "v-lam-1"),
        image("hero-a", "v-lam-1"),
        image("detail:lam", "v-lam-1"),
    )
    for status in (ProductStatus.STOPPED, ProductStatus.ARCHIVED):
        product = make_b_product(status=status)
        evidence = ProductMediaEvidence(
            hero_images=(hero("v-lam-1", "hero-a"),),
            images=duplicate_images)
        result = VALIDATOR.validate(product, make_type_b(), evidence)
        assert not result.ok
        assert "media_duplicate_evidence" in codes(result)
        # 重复证据之外的“最低数量/覆盖”噪音不因 STOPPED/ARCHIVED 出现。
        assert "media_hero_missing" not in codes(result)
        assert "media_insufficient_details" not in codes(result)


def test_media_missing_metadata_and_decode_failed() -> None:
    product = make_b_product()
    # 缺元数据：有 decode 成功但缺 format/width/height。
    evidence = ProductMediaEvidence(
        hero_images=(hero("v-lam-1", "hero-a"),),
        images=(ImageEvidence(variant_id="v-lam-1",
                              sha256=sha256(b"hero-a").hexdigest(),
                              image_format=None, width=800, height=800),
                image("detail:lam", "v-lam-1")))
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert "media_missing_metadata" in codes(result)

    # 解码失败：decode_failed=True。
    evidence = ProductMediaEvidence(
        hero_images=(hero("v-lam-1", "hero-a"),),
        images=(ImageEvidence(variant_id="v-lam-1",
                              sha256=sha256(b"hero-a").hexdigest(),
                              decode_failed=True),
                image("detail:lam", "v-lam-1")))
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert "media_decode_failed" in codes(result)
    assert "media_missing_metadata" not in codes(result)


def test_media_invalid_format_and_too_small_and_landscape() -> None:
    product = make_b_product()
    # 坏格式 gif。
    evidence = ProductMediaEvidence(
        hero_images=(hero("v-lam-1", "hero-a"),),
        images=(image("hero-a", "v-lam-1", image_format="gif"),
                image("detail:lam", "v-lam-1")))
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert "media_invalid_format" in codes(result)

    # 过小：600 边 < 800。
    evidence = ProductMediaEvidence(
        hero_images=(hero("v-lam-1", "hero-a"),),
        images=(image("hero-a", "v-lam-1", width=600, height=900),
                image("detail:lam", "v-lam-1")))
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert "media_too_small" in codes(result)

    # 横图：1200x900（宽>高）违反 square_or_portrait。
    evidence = ProductMediaEvidence(
        hero_images=(hero("v-lam-1", "hero-a"),),
        images=(image("hero-a", "v-lam-1", width=1200, height=900),
                image("detail:lam", "v-lam-1")))
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert "media_landscape" in codes(result)


def test_media_square_only_and_raised_thresholds() -> None:
    definition = make_type_b_square()
    # portrait 1200x1500 → 非方图（square_only）；详情只有 1 张 → 不足。
    variant = make_b_variant(details=(media_ref("detail:lam"),))
    product = make_b_product(variant=variant, adapter_version="1.1.0")
    hero_sha = sha256(b"hero-a").hexdigest()
    evidence = ProductMediaEvidence(
        hero_images=(hero("v-lam-1", "hero-a"),),
        images=(ImageEvidence(variant_id="v-lam-1", sha256=hero_sha,
                              image_format="png", width=1200, height=1500),
                image("detail:lam", "v-lam-1", width=1200, height=1200)))
    result = VALIDATOR.validate(product, definition, evidence)
    result_codes = codes(result)
    assert "media_not_square" in result_codes
    assert "media_insufficient_details" in result_codes
    # 1.1.0 的最小边 1200：1200 方图合法，不产生 too_small。
    assert "media_too_small" not in result_codes


def test_media_archived_variant_exempt_from_minima_but_evidence_validated() \
        -> None:
    # 归档 Variant：不要求 hero/详情最低数量，但其证据不得指向未知 Variant。
    active_style = Style(
        "s-live", "DEFAULT", name="Lámina base",
        variants=(make_b_variant(variant_id="v-live",
                                 variant_key="DEFAULT",
                                 details=(media_ref("d-live"),)),))
    archived_style = Style(
        "s-arch", "arch", name="Estilo archivado",
        status=ItemStatus.ARCHIVED,
        variants=(make_b_variant(variant_id="v-arch",
                                 variant_key="base-arch",
                                 status=ItemStatus.ARCHIVED,
                                 details=(media_ref("d-arch"),)),))
    product = make_b_product(styles=(active_style, archived_style))
    evidence = ProductMediaEvidence(
        hero_images=(hero("v-live", "hero-live"),),
        images=(image("hero-live", "v-live"),
                image("d-live", "v-live"),
                image("d-arch", "v-arch")))
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert result.ok is True, messages(result)
    # 归档 Variant 不要求最低数量；但它携带的 detail 证据有 metadata 问题
    # 仍会被校验（归档证据“出现”即受校验）。
    evidence_with_bad_archived = ProductMediaEvidence(
        hero_images=(hero("v-live", "hero-live"),),
        images=(image("hero-live", "v-live"),
                image("d-live", "v-live"),
                image("d-arch", "v-arch", width=300, height=300)))
    result = VALIDATOR.validate(product, make_type_b(),
                                evidence_with_bad_archived)
    assert "media_too_small" in codes(result)
    assert "media_insufficient_details" not in codes(result)


def test_archived_style_masks_active_variants_from_media_minima() -> None:
    # ARCHIVED style 下 ACTIVE 状态的 Variant 被父级遮蔽，不承担当前媒体最低。
    archived_style = Style(
        "s-arch", "arch", name="Estilo archivado",
        status=ItemStatus.ARCHIVED,
        variants=(make_b_variant(variant_id="v-a1", variant_key="v-a1"),))
    live_style = Style(
        "s-live", "DEFAULT", name="Estilo vivo",
        variants=(make_b_variant(variant_id="v-l1", variant_key="DEFAULT",
                                 details=(media_ref("d-live"),)),))
    product = make_b_product(styles=(archived_style, live_style))
    evidence = clean_evidence(("v-l1",), {"v-l1": ("d-live",)})
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert result.ok is True, messages(result)


def test_media_insufficient_details_for_active_variant() -> None:
    # min_detail_images=1；活动 Variant 0 张详情 → 不足。
    variant = make_b_variant(details=())
    product = make_b_product(variant=variant)
    evidence = ProductMediaEvidence(
        hero_images=(hero("v-lam-1", "hero-a"),),
        images=(image("hero-a", "v-lam-1"),))
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert "media_insufficient_details" in codes(result)


# ---------------------------------------------------------------------------
# 生命周期门与稳定顺序
# ---------------------------------------------------------------------------


def test_stopped_or_archived_product_skips_requirement_checks() -> None:
    # STOPPED 商品：缺必填、缺 hero 等不再阻断（但非法声明仍报）。
    product = make_b_product(status=ProductStatus.STOPPED, fields={
        # 只提供可选字段，缺必填 titulo_obra。
        "descripcion": fv(FieldState.VALUE, es("Descripción")),
    })
    evidence = ProductMediaEvidence()
    result = VALIDATOR.validate(product, make_type_b(), evidence)
    assert result.ok is True, messages(result)

    # ARCHIVED 商品同样跳过最低要求。
    product = make_b_product(status=ProductStatus.ARCHIVED)
    result = VALIDATOR.validate(product, make_type_b(),
                                ProductMediaEvidence())
    assert result.ok is True, messages(result)

    # 非法声明（如未知字段）在 STOPPED 下仍会被捕获。
    product = make_b_product(status=ProductStatus.STOPPED, fields={
        "descripcion": fv(FieldState.VALUE, es("Descripción")),
        "campo_fantasma": fv(FieldState.VALUE, es("X")),
    })
    result = VALIDATOR.validate(product, make_type_b(),
                                ProductMediaEvidence())
    assert "unknown_field" in codes(result)


def test_issue_order_is_stable_for_mixed_problems() -> None:
    # 混合问题（未知字段 + 必填缺失 + 维度缺失 + hero 缺失）顺序稳定。
    styles = (
        Style("s-corto", "corto", name="Corte corto",
              variants=(Variant(
                  "v-c-1", "corto-azul-s", dimensions=dims(size="s"),
                  fields={}, detail_media_refs=()),)),
        Style("s-largo", "largo", name="Corte largo",
              variants=(make_a_variant("v-l-1", "largo-negro-m",
                                       "negro", "m"),)),
    )
    product = make_a_product(fields={
        "marca": fv(FieldState.VALUE, es("Marca deportiva")),
        # composicion 必填缺失；另有未知字段。
        "composicion": fv(FieldState.VALUE, MultiEnumValue((
            EnumValue("algodon", "Algodón"),))),
        "fantasma": fv(FieldState.VALUE, es("X")),
    }, styles=styles)
    result = VALIDATOR.validate(product, make_type_a(),
                                ProductMediaEvidence())
    assert not result.ok
    issues = result.issues
    assert issues == tuple(
        sorted(issues, key=lambda i: (i.field, i.code, i.message)))
    expected_codes = {"unknown_field", "required_value_missing",
                      "dimension_required", "media_hero_missing",
                      "media_insufficient_details"}
    assert expected_codes.issubset(set(codes(result)))
    # 同一输入再次校验：逐项相同。
    again = VALIDATOR.validate(product, make_type_a(),
                               ProductMediaEvidence())
    assert again.issues == issues
