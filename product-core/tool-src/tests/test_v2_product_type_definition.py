"""S2-01B2 声明式 Product Type Definition 领域对象测试（先写后实现）。

覆盖：受控枚举与 frozen+slots 不可变定义对象（FieldDefinition /
ScopeFieldPolicy / DimensionPolicy / UniquenessPolicy / CopyRules /
MediaRequirements / 类型专属约束对象 / ProductTypeDefinition）；两个纯内存
合成类型（一个 color+size 且使用继承、一个无维度且合法允许 NOT_APPLICABLE）；
每类字段类型约束互斥；作用域/状态/必填规则 fail-closed；数值边界只接受
S2-01B1 DecimalValue；媒体门槛不可降低；定义自身一致性校验；公开错误不
回显任意输入正文。

本测试不使用条件 skip/sleep/网络/文件 I/O，不使用 except Exception/pass。
模块级 fixture 只为遵守数据根纪律显式声明临时 COMMERCE_OPS_DATA_ROOT /
COMMERCE_OPS_SECRETS_ROOT（纯内存测试不读取它们；目录由 pytest 管理）。
"""

from __future__ import annotations

import os
from dataclasses import FrozenInstanceError
from decimal import Decimal

import pytest

from core.v2.enums import DimensionKey, FieldScope, FieldState
from core.v2.errors import (
    DomainError,
    ErrorCode,
    InvalidArgumentError,
    ValidationFailedError,
)
from core.v2.fields import FormalText
from core.v2.values import DecimalValue
from core.product_types import (
    DEFINITION_SCHEMA_VERSION,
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
    RangeConstraint,
    ScopeFieldPolicy,
    TextConstraint,
    UniquenessPolicy,
)


@pytest.fixture(scope="module", autouse=True)
def _explicit_temp_data_roots(tmp_path_factory: pytest.TempPathFactory) -> None:
    """显式临时数据根纪律：本模块纯内存，不读取这两个环境变量。

    目录由 pytest tmp_path_factory 创建与清理，测试自身不做文件 I/O。
    """
    root = tmp_path_factory.mktemp("v2-b2-definition-data-roots")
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
# 构造助手（两个合成类型；本文件 API 层构造为主）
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


def dimension_policy(color: DimensionUsage,
                     size: DimensionUsage) -> DimensionPolicy:
    return DimensionPolicy(color=color, size=size)


def make_type_a_fields() -> list[FieldDefinition]:
    """合成类型 A：calzas_deportivas（color+size，继承）。

    覆盖 TEXT/ENUM/MULTI_ENUM/MEASUREMENT/RANGE/DURATION/DECIMAL/INTEGER/
    BOOLEAN；继承链字段在 PRODUCT/STYLE/VARIANT 声明并显式允许 INHERIT。
    """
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
        dimension_policy=dimension_policy(DimensionUsage.REQUIRED,
                                          DimensionUsage.REQUIRED),
        uniqueness=UniquenessPolicy(
            identity_dimensions=(DimensionKey.COLOR, DimensionKey.SIZE),
            multiple_styles_allowed=True),
        copy_rules=CopyRules(name_template_fields=("marca",),
                             description_fields=("descripcion_uso",)),
        media_requirements=MediaRequirements(),
    )


def make_type_b_fields() -> list[FieldDefinition]:
    """合成类型 B：lamina_decorativa（无维度，单款式；合法 NOT_APPLICABLE）。

    补充 IDENTIFIER 与 RANGE/MEASUREMENT/DURATION 的多单位与空值语义。
    """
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
        dimension_policy=dimension_policy(DimensionUsage.NOT_USED,
                                          DimensionUsage.NOT_USED),
        uniqueness=UniquenessPolicy(identity_dimensions=(),
                                    multiple_styles_allowed=False),
        copy_rules=CopyRules(name_template_fields=("titulo_obra",),
                             description_fields=("descripcion",)),
        media_requirements=MediaRequirements(),
    )


# ---------------------------------------------------------------------------
# 合成定义基本形状
# ---------------------------------------------------------------------------


def test_type_a_shape_and_inheritance() -> None:
    definition = make_type_a()
    assert definition.product_type_key == "calzas_deportivas"
    assert definition.sku_category_code == "CZD"
    assert definition.name_es.value == "Calzas deportivas"
    assert definition.name_zh == "运动紧身裤"
    assert definition.definition_schema_version == DEFINITION_SCHEMA_VERSION
    assert definition.adapter_version == "1.0.0"
    assert definition.dimension_policy.color is DimensionUsage.REQUIRED
    assert definition.dimension_policy.size is DimensionUsage.REQUIRED
    assert definition.uniqueness.identity_dimensions == frozenset(
        (DimensionKey.COLOR, DimensionKey.SIZE))
    assert definition.uniqueness.multiple_styles_allowed is True
    by_key = {f.field_key: f for f in definition.fields}
    assert set(by_key) == {
        "marca", "descripcion_uso", "nivel_compresion", "composicion",
        "peso_neto", "talla_cintura", "costura_reforzada", "gramaje_tejido",
        "rango_largo", "plazo_garantia"}
    # 继承字段：composicion 在 product 必填，style/variant 显式允许 INHERIT。
    policies = by_key["composicion"].scope_policies
    assert [(p.scope, p.required) for p in policies] == [
        (FieldScope.PRODUCT, True),
        (FieldScope.STYLE, False),
        (FieldScope.VARIANT, False)]
    assert any(FieldState.INHERIT in p.allowed_states for p in policies)


def test_type_b_no_dimensions_and_not_applicable() -> None:
    definition = make_type_b()
    assert definition.dimension_policy.color is DimensionUsage.NOT_USED
    assert definition.dimension_policy.size is DimensionUsage.NOT_USED
    assert definition.uniqueness.identity_dimensions == frozenset()
    assert definition.uniqueness.multiple_styles_allowed is False
    by_key = {f.field_key: f for f in definition.fields}
    marco = by_key["color_marco"]
    product_policy = marco.scope_policies[0]
    assert product_policy.required is False
    assert FieldState.NOT_APPLICABLE in product_policy.allowed_states
    # EAN 标识码：可选、允许 UNSET、不允许以 NOT_APPLICABLE 表达“无码”。
    ean_policy = by_key["ean_obra"].scope_policies[0]
    assert FieldState.UNSET in ean_policy.allowed_states
    assert FieldState.NOT_APPLICABLE not in ean_policy.allowed_states


def test_all_field_types_are_covered_by_the_two_synthetic_types() -> None:
    covered = {f.field_type
               for definition in (make_type_a(), make_type_b())
               for f in definition.fields}
    assert covered == set(FieldType)


def test_definition_immutability() -> None:
    definition = make_type_a()
    with pytest.raises(FrozenInstanceError):
        definition.fields = ()  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        definition.dimension_policy = dimension_policy(  # type: ignore[misc]
            DimensionUsage.NOT_USED, DimensionUsage.NOT_USED)
    # 传入集合固化为 tuple/frozenset，无法原地修改。
    assert isinstance(definition.fields, tuple)
    assert isinstance(definition.uniqueness.identity_dimensions, frozenset)
    for item in definition.fields:
        assert isinstance(item.scope_policies, tuple)
        for policy in item.scope_policies:
            assert isinstance(policy.allowed_states, frozenset)
    assert hash(definition) == hash(make_type_a())


def test_definition_equality_is_input_order_independent() -> None:
    fields_a = make_type_a_fields()
    fields_b = list(reversed(fields_a))
    first = make_type_a()
    second = ProductTypeDefinition(
        product_type_key="calzas_deportivas", sku_category_code="CZD",
        name_es="Calzas deportivas", name_zh="运动紧身裤",
        adapter_version="1.0.0", fields=fields_b,
        dimension_policy=first.dimension_policy,
        uniqueness=first.uniqueness, copy_rules=first.copy_rules,
        media_requirements=first.media_requirements)
    assert second == first
    assert hash(second) == hash(first)
    # 字段列表与策略列表已规范化排序（按 field_key / 作用域链顺序）。
    keys = [f.field_key for f in first.fields]
    assert keys == sorted(keys)


# ---------------------------------------------------------------------------
# 字段作用域 / 状态 / 必填规则（fail-closed）
# ---------------------------------------------------------------------------


def test_product_scope_must_not_allow_inherit() -> None:
    with pytest.raises(InvalidArgumentError):
        ScopeFieldPolicy(scope=FieldScope.PRODUCT, required=False,
                         allowed_states=states(FieldState.INHERIT))


def test_inherit_requires_explicit_allowance_at_non_product_scope() -> None:
    # 显式列出 INHERIT 时允许（STYLE/VARIANT 作用域）。
    policy = ScopeFieldPolicy(scope=FieldScope.VARIANT, required=False,
                              allowed_states=states(FieldState.INHERIT,
                                                    FieldState.UNSET))
    assert FieldState.INHERIT in policy.allowed_states


def test_inherit_without_parent_policy_is_rejected() -> None:
    # VARIANT 允许 INHERIT，但字段没有任何更浅层策略 → 拒绝。
    with pytest.raises(InvalidArgumentError):
        FieldDefinition(
            field_key="solo_variante", field_type=FieldType.TEXT,
            constraints=TextConstraint(max_length=10),
            label_es=es("Solo variante"), label_zh="仅变体",
            explanation_zh="说明",
            scope_policies=(pol(FieldScope.VARIANT, False,
                                FieldState.INHERIT),))
    # STYLE 允许 INHERIT 但无 PRODUCT 策略 → 拒绝。
    with pytest.raises(InvalidArgumentError):
        FieldDefinition(
            field_key="solo_estilo", field_type=FieldType.TEXT,
            constraints=TextConstraint(max_length=10),
            label_es=es("Solo estilo"), label_zh="仅款式",
            explanation_zh="说明",
            scope_policies=(pol(FieldScope.STYLE, False,
                                FieldState.INHERIT),))
    # 更浅层策略存在（product 策略 + variant INHERIT，但 style 缺失）→ 拒绝。
    with pytest.raises(InvalidArgumentError):
        FieldDefinition(
            field_key="cadena_rota", field_type=FieldType.TEXT,
            constraints=TextConstraint(max_length=10),
            label_es=es("Cadena rota"), label_zh="断链字段",
            explanation_zh="说明",
            scope_policies=(pol(FieldScope.PRODUCT, True),
                            pol(FieldScope.VARIANT, False,
                                FieldState.INHERIT)))


def test_required_must_not_be_bypassable_via_unset_or_not_applicable() -> None:
    for bypass in (FieldState.UNSET, FieldState.NOT_APPLICABLE):
        with pytest.raises(InvalidArgumentError):
            ScopeFieldPolicy(scope=FieldScope.VARIANT, required=True,
                             allowed_states=states(bypass))
    # required 且显式允许 INHERIT 是合法的（值可经继承链满足必填）。
    policy = ScopeFieldPolicy(scope=FieldScope.VARIANT, required=True,
                              allowed_states=states(FieldState.INHERIT))
    assert policy.required is True


def test_duplicate_policy_scopes_are_rejected() -> None:
    with pytest.raises(InvalidArgumentError):
        FieldDefinition(
            field_key="repetida", field_type=FieldType.TEXT,
            constraints=TextConstraint(max_length=10),
            label_es=es("Repetida"), label_zh="重复作用域",
            explanation_zh="说明",
            scope_policies=(pol(FieldScope.PRODUCT, True),
                            pol(FieldScope.PRODUCT, False)))


def test_allowed_states_reject_value_and_unknown_members() -> None:
    with pytest.raises(InvalidArgumentError):
        ScopeFieldPolicy(scope=FieldScope.PRODUCT, required=False,
                         allowed_states=states(FieldState.VALUE))
    with pytest.raises(InvalidArgumentError):
        ScopeFieldPolicy(scope=FieldScope.PRODUCT, required=False,
                         allowed_states=frozenset(("inherit",)))  # type: ignore[arg-type]


def test_empty_scope_policies_are_rejected() -> None:
    with pytest.raises(InvalidArgumentError):
        FieldDefinition(
            field_key="sin_politica", field_type=FieldType.TEXT,
            constraints=TextConstraint(max_length=10),
            label_es=es("Sin política"), label_zh="无策略",
            explanation_zh="说明",
            scope_policies=())


def test_field_key_and_label_validation() -> None:
    for bad_key in ("Marca", "marca ", "marca!", "1marca", ""):
        with pytest.raises(InvalidArgumentError):
            FieldDefinition(
                field_key=bad_key, field_type=FieldType.TEXT,
                constraints=TextConstraint(max_length=10),
                label_es=es("Marca"), label_zh="品牌",
                explanation_zh="说明",
                scope_policies=(pol(FieldScope.PRODUCT, True),))
    with pytest.raises(InvalidArgumentError):
        FieldDefinition(
            field_key="marca", field_type=FieldType.TEXT,
            constraints=TextConstraint(max_length=10),
            label_es=es("Marca"), label_zh=" ",
            explanation_zh="说明",
            scope_policies=(pol(FieldScope.PRODUCT, True),))


# ---------------------------------------------------------------------------
# 类型专属约束：互斥且完整
# ---------------------------------------------------------------------------


def test_constraint_type_must_match_field_type() -> None:
    with pytest.raises(InvalidArgumentError):
        FieldDefinition(
            field_key="mal_tipado", field_type=FieldType.INTEGER,
            constraints=TextConstraint(max_length=10),
            label_es=es("Mal tipado"), label_zh="类型不匹配",
            explanation_zh="说明",
            scope_policies=(pol(FieldScope.PRODUCT, True),))
    with pytest.raises(InvalidArgumentError):
        FieldDefinition(
            field_key="mal_tipado2", field_type=FieldType.TEXT,
            constraints=IntegerConstraint(minimum=0, maximum=10),
            label_es=es("Mal tipado"), label_zh="类型不匹配",
            explanation_zh="说明",
            scope_policies=(pol(FieldScope.PRODUCT, True),))
    with pytest.raises(InvalidArgumentError):
        FieldDefinition(
            field_key="mal_tipado3", field_type=FieldType.ENUM,
            constraints=MultiEnumConstraint(options=(
                opt("a", "A"), opt("b", "B"))),
            label_es=es("Mal tipado"), label_zh="类型不匹配",
            explanation_zh="说明",
            scope_policies=(pol(FieldScope.PRODUCT, True),))


def test_text_constraint_bounds() -> None:
    assert TextConstraint(max_length=80).max_length == 80
    for bad in (0, -1, 20001, 12.5, True):
        with pytest.raises(InvalidArgumentError):
            TextConstraint(max_length=bad)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        TextConstraint(max_length="80")  # type: ignore[arg-type]


def test_integer_constraint_bounds_reject_float_bool_and_reversed() -> None:
    constraint = IntegerConstraint(minimum=0, maximum=100)
    assert (constraint.minimum, constraint.maximum) == (0, 100)
    assert IntegerConstraint(minimum=None, maximum=None) == \
        IntegerConstraint()
    assert IntegerConstraint(minimum=5, maximum=5) is not None
    with pytest.raises(InvalidArgumentError):
        IntegerConstraint(minimum=10, maximum=1)
    for bad in (1.5, "5", True, []):
        with pytest.raises(InvalidArgumentError):
            IntegerConstraint(minimum=bad)  # type: ignore[arg-type]


def test_decimal_constraint_only_accepts_decimal_value() -> None:
    constraint = DecimalConstraint(minimum=dec("0"), maximum=dec("12.5"))
    assert constraint.minimum == dec("0")
    assert constraint.maximum == dec("12.5")
    assert DecimalConstraint() == DecimalConstraint(None, None)
    # 不接受 binary float / 裸 Decimal / 字符串隐式小数。
    for bad in (1.5, Decimal("1.5"), "1.5", 1):
        with pytest.raises(InvalidArgumentError):
            DecimalConstraint(minimum=bad)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        DecimalConstraint(minimum=dec("10"), maximum=dec("1"))
    # 等值边界合法。
    assert DecimalConstraint(minimum=dec("5"), maximum=dec("5")) is not None


def test_decimal_constraint_rejects_decimalvalue_subclasses() -> None:
    """DecimalConstraint 边界精确类型：DecimalValue 子类不得作边界。"""
    class EvilDecimal(DecimalValue):
        __slots__ = ("noise",)

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            object.__setattr__(self, "noise", ["mutable"])

    evil = EvilDecimal(Decimal("1.5"))
    assert isinstance(evil, DecimalValue)  # isinstance 会放行
    with pytest.raises(InvalidArgumentError):
        DecimalConstraint(minimum=evil)  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        DecimalConstraint(maximum=evil)  # type: ignore[arg-type]
    # 公开错误不回显子类名/状态正文。
    try:
        DecimalConstraint(minimum=evil)  # type: ignore[arg-type]
    except InvalidArgumentError as exc:
        public = repr(exc.to_public())
        assert "EvilDecimal" not in public
        assert "noise" not in public
    else:  # pragma: no cover - 测试必须命中
        pytest.fail("DecimalValue subclass was accepted as a bound")


def test_enum_and_multi_enum_options() -> None:
    options = (opt("b", "B"), opt("a", "A"))
    constraint = EnumConstraint(options=options)
    assert [item.code for item in constraint.options] == ["a", "b"]
    with pytest.raises(InvalidArgumentError):
        EnumConstraint(options=())
    with pytest.raises(InvalidArgumentError):
        EnumConstraint(options=(opt("a", "A"), opt("a", "A")))
    with pytest.raises(InvalidArgumentError):
        EnumConstraint(options=(opt("A!", "A"),))
    with pytest.raises(InvalidArgumentError):
        EnumOptionDefinition(code="", label_es=es("Vacío"))
    multi = MultiEnumConstraint(options=options)
    assert [item.code for item in multi.options] == ["a", "b"]
    # 中文不能作为 es 显示值。
    with pytest.raises(InvalidArgumentError):
        opt("rojo", "红色")


def test_unit_constraints_require_non_empty_units_and_standard_member() -> None:
    constraint = MeasurementConstraint(unit_code="g", allowed_units=("kg", "g"))
    assert constraint.allowed_units == ("g", "kg")
    assert constraint.unit_code == "g"
    with pytest.raises(InvalidArgumentError):
        MeasurementConstraint(unit_code="g", allowed_units=())
    with pytest.raises(InvalidArgumentError):
        MeasurementConstraint(unit_code="kg", allowed_units=("g",))
    with pytest.raises(InvalidArgumentError):
        MeasurementConstraint(unit_code="g", allowed_units=("g", "g"))
    for bad in ("G", "1g", "g!", "g m"):
        with pytest.raises(InvalidArgumentError):
            MeasurementConstraint(unit_code=bad, allowed_units=("g",))
    # 同类结构但不同约束类型互斥（RANGE 用 RangeConstraint 等）。
    duration = DurationConstraint(unit_code="mes", allowed_units=("mes",))
    assert duration.unit_code == "mes"
    rango = RangeConstraint(unit_code="cm", allowed_units=("cm",))
    assert rango.allowed_units == ("cm",)
    assert not isinstance(duration, MeasurementConstraint)


def test_identifier_scheme_whitelist() -> None:
    assert IdentifierConstraint(allowed_schemes=()).allowed_schemes == ()
    constraint = IdentifierConstraint(allowed_schemes=("ean13", "gtin14"))
    assert constraint.allowed_schemes == ("ean13", "gtin14")
    with pytest.raises(InvalidArgumentError):
        IdentifierConstraint(allowed_schemes=("ean13", "ean13"))
    with pytest.raises(InvalidArgumentError):
        IdentifierConstraint(allowed_schemes=("EAN13",))


# ---------------------------------------------------------------------------
# 维度策略与 Variant 唯一性引用
# ---------------------------------------------------------------------------


def test_dimension_policy_is_fixed_to_color_and_size() -> None:
    policy = dimension_policy(DimensionUsage.REQUIRED, DimensionUsage.NOT_USED)
    assert policy.color is DimensionUsage.REQUIRED
    assert policy.size is DimensionUsage.NOT_USED
    assert policy.used_dimensions == (DimensionKey.COLOR,)
    with pytest.raises(InvalidArgumentError):
        DimensionPolicy(color="required",  # type: ignore[arg-type]
                        size=DimensionUsage.NOT_USED)
    with pytest.raises(InvalidArgumentError):
        # 缺 size 键 → 拒绝（固定两维度，不允许遗漏）。
        DimensionPolicy.from_usage_mapping(
            {DimensionKey.COLOR: DimensionUsage.REQUIRED})
    with pytest.raises(InvalidArgumentError):
        # 非法维度 → 拒绝（不扩展新维度）。
        DimensionPolicy.from_usage_mapping(
            {DimensionKey.COLOR: DimensionUsage.REQUIRED,
             DimensionKey.SIZE: DimensionUsage.NOT_USED,
             "material": DimensionUsage.NOT_USED})  # type: ignore[dict-item]


def test_identity_dimensions_must_match_used_dimensions() -> None:
    # 合法：identity == 使用维度。
    ProductTypeDefinition(
        product_type_key="solo_color", sku_category_code="SCO",
        name_es="Solo color", name_zh="仅颜色",
        adapter_version="1.0.0",
        fields=(field("nombre", FieldType.TEXT,
                      TextConstraint(max_length=30), label_es="Nombre",
                      label_zh="名称",
                      policies=(pol(FieldScope.PRODUCT, True),)),),
        dimension_policy=dimension_policy(DimensionUsage.REQUIRED,
                                          DimensionUsage.NOT_USED),
        uniqueness=UniquenessPolicy(
            identity_dimensions=(DimensionKey.COLOR,),
            multiple_styles_allowed=False),
        copy_rules=CopyRules(), media_requirements=MediaRequirements())
    # identity 引用了 not_used 维度 → 拒绝。
    with pytest.raises(ValidationFailedError):
        ProductTypeDefinition(
            product_type_key="mal1", sku_category_code="MAA",
            name_es="Mal", name_zh="错误引用",
            adapter_version="1.0.0",
            fields=(field("nombre", FieldType.TEXT,
                          TextConstraint(max_length=30), label_es="Nombre",
                          label_zh="名称",
                          policies=(pol(FieldScope.PRODUCT, True),)),),
            dimension_policy=dimension_policy(DimensionUsage.NOT_USED,
                                              DimensionUsage.NOT_USED),
            uniqueness=UniquenessPolicy(
                identity_dimensions=(DimensionKey.COLOR,),
                multiple_styles_allowed=False),
            copy_rules=CopyRules(), media_requirements=MediaRequirements())
    # required 维度未出现在 identity 引用 → 拒绝。
    with pytest.raises(ValidationFailedError):
        ProductTypeDefinition(
            product_type_key="mal2", sku_category_code="MAB",
            name_es="Mal", name_zh="缺失引用",
            adapter_version="1.0.0",
            fields=(field("nombre", FieldType.TEXT,
                          TextConstraint(max_length=30), label_es="Nombre",
                          label_zh="名称",
                          policies=(pol(FieldScope.PRODUCT, True),)),),
            dimension_policy=dimension_policy(DimensionUsage.REQUIRED,
                                              DimensionUsage.REQUIRED),
            uniqueness=UniquenessPolicy(
                identity_dimensions=(DimensionKey.COLOR,),
                multiple_styles_allowed=True),
            copy_rules=CopyRules(), media_requirements=MediaRequirements())


# ---------------------------------------------------------------------------
# 媒体门槛与文案规则
# ---------------------------------------------------------------------------


def test_media_requirements_base_and_raising_only() -> None:
    base = MediaRequirements()
    assert base.hero_images_per_variant == 1
    assert base.min_detail_images == 1
    assert base.min_image_side_px == 800
    assert base.orientation is ImageOrientationPolicy.SQUARE_OR_PORTRAIT
    # 可提高可提高的最低门槛。
    raised = MediaRequirements(min_detail_images=3, min_image_side_px=1200,
                               orientation=ImageOrientationPolicy.SQUARE_ONLY)
    assert raised.min_detail_images == 3
    assert raised.min_image_side_px == 1200
    assert raised.orientation is ImageOrientationPolicy.SQUARE_ONLY
    # 不能放宽或改动精确合同。
    for bad_hero in (0, 2):
        with pytest.raises(InvalidArgumentError):
            MediaRequirements(hero_images_per_variant=bad_hero)
    for bad_detail in (0, -1):
        with pytest.raises(InvalidArgumentError):
            MediaRequirements(min_detail_images=bad_detail)
    for bad_side in (799, 0):
        with pytest.raises(InvalidArgumentError):
            MediaRequirements(min_image_side_px=bad_side)
    with pytest.raises(InvalidArgumentError):
        MediaRequirements(orientation="square")  # type: ignore[arg-type]


def test_copy_rules_references_are_validated() -> None:
    base = make_type_a()
    assert base.copy_rules.name_template_fields == ("marca",)
    assert base.copy_rules.description_fields == ("descripcion_uso",)
    # 未知字段引用 → 拒绝。
    with pytest.raises(ValidationFailedError):
        ProductTypeDefinition(
            product_type_key="calzas_deportivas", sku_category_code="CZD",
            name_es="Calzas deportivas", name_zh="运动紧身裤",
            adapter_version="1.0.0", fields=make_type_a_fields(),
            dimension_policy=base.dimension_policy,
            uniqueness=base.uniqueness,
            copy_rules=CopyRules(name_template_fields=("marca", "fantasma"),
                                 description_fields=("descripcion_uso",)),
            media_requirements=base.media_requirements)
    # 类型不适合的引用（名称模板引用 DECIMAL 字段）→ 拒绝。
    with pytest.raises(ValidationFailedError):
        ProductTypeDefinition(
            product_type_key="calzas_deportivas", sku_category_code="CZD",
            name_es="Calzas deportivas", name_zh="运动紧身裤",
            adapter_version="1.0.0", fields=make_type_a_fields(),
            dimension_policy=base.dimension_policy,
            uniqueness=base.uniqueness,
            copy_rules=CopyRules(name_template_fields=("peso_neto",),
                                 description_fields=("descripcion_uso",)),
            media_requirements=base.media_requirements)
    # 描述引用 ENUM 字段 → 拒绝；同一规则重复引用同一字段 → 拒绝。
    with pytest.raises(ValidationFailedError):
        ProductTypeDefinition(
            product_type_key="calzas_deportivas", sku_category_code="CZD",
            name_es="Calzas deportivas", name_zh="运动紧身裤",
            adapter_version="1.0.0", fields=make_type_a_fields(),
            dimension_policy=base.dimension_policy,
            uniqueness=base.uniqueness,
            copy_rules=CopyRules(name_template_fields=("marca",),
                                 description_fields=("nivel_compresion",)),
            media_requirements=base.media_requirements)
    with pytest.raises(InvalidArgumentError):
        CopyRules(name_template_fields=("marca", "marca"))


def test_duplicate_field_keys_are_rejected() -> None:
    fields_a = make_type_a_fields()
    duplicated = list(fields_a) + [fields_a[0]]
    with pytest.raises(ValidationFailedError) as exc:
        ProductTypeDefinition(
            product_type_key="calzas_deportivas", sku_category_code="CZD",
            name_es="Calzas deportivas", name_zh="运动紧身裤",
            adapter_version="1.0.0", fields=duplicated,
            dimension_policy=make_type_a().dimension_policy,
            uniqueness=make_type_a().uniqueness,
            copy_rules=CopyRules(), media_requirements=MediaRequirements())
    codes = {issue.code for issue in exc.value.issues}
    assert "duplicate_field_key" in codes


def test_stable_identifier_validation() -> None:
    for bad_key in ("CalzasDeportivas", "calzas deportivas", "calzas!"):
        with pytest.raises(InvalidArgumentError):
            ProductTypeDefinition(
                product_type_key=bad_key, sku_category_code="CZD",
                name_es="Calzas deportivas", name_zh="运动紧身裤",
                adapter_version="1.0.0", fields=(),
                dimension_policy=dimension_policy(
                    DimensionUsage.NOT_USED, DimensionUsage.NOT_USED),
                uniqueness=UniquenessPolicy(
                    identity_dimensions=(),
                    multiple_styles_allowed=False),
                copy_rules=CopyRules(), media_requirements=MediaRequirements())
    for bad_code in ("C", "CD123", "cd", "CZDX9Z"):
        with pytest.raises(InvalidArgumentError):
            ProductTypeDefinition(
                product_type_key="ok", sku_category_code=bad_code,
                name_es="Ok", name_zh="正常",
                adapter_version="1.0.0", fields=(),
                dimension_policy=dimension_policy(
                    DimensionUsage.NOT_USED, DimensionUsage.NOT_USED),
                uniqueness=UniquenessPolicy(
                    identity_dimensions=(),
                    multiple_styles_allowed=False),
                copy_rules=CopyRules(), media_requirements=MediaRequirements())
    for bad_version in ("v1.0", "banana", "1.0.0.0.0", "", "1..0"):
        with pytest.raises(InvalidArgumentError):
            ProductTypeDefinition(
                product_type_key="ok", sku_category_code="CDX",
                name_es="Ok", name_zh="正常",
                adapter_version=bad_version, fields=(),
                dimension_policy=dimension_policy(
                    DimensionUsage.NOT_USED, DimensionUsage.NOT_USED),
                uniqueness=UniquenessPolicy(
                    identity_dimensions=(),
                    multiple_styles_allowed=False),
                copy_rules=CopyRules(), media_requirements=MediaRequirements())
    for bad_schema in ("0.9", "2.0", "banana"):
        with pytest.raises(InvalidArgumentError):
            ProductTypeDefinition(
                product_type_key="ok", sku_category_code="CDX",
                name_es="Ok", name_zh="正常",
                adapter_version="1.0.0",
                definition_schema_version=bad_schema, fields=(),
                dimension_policy=dimension_policy(
                    DimensionUsage.NOT_USED, DimensionUsage.NOT_USED),
                uniqueness=UniquenessPolicy(
                    identity_dimensions=(),
                    multiple_styles_allowed=False),
                copy_rules=CopyRules(), media_requirements=MediaRequirements())


def test_subclass_injection_is_rejected_by_exact_type_checks() -> None:
    """frozen+slots 领域对象边界采用精确类型检查（拒绝子类注入）。

    子类（即使可携带额外可变状态或覆写 self_check）一律被 DomainError 拒绝。
    """
    class EvilText(TextConstraint):
        __slots__ = ("noise",)

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            object.__setattr__(self, "noise", ["mutable"])

    class EvilPolicy(ScopeFieldPolicy):
        __slots__ = ("noise",)

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            object.__setattr__(self, "noise", {})

    class EvilOption(EnumOptionDefinition):
        __slots__ = ("noise",)

    class EvilFormal(FormalText):
        __slots__ = ("noise",)

    class EvilField(FieldDefinition):
        __slots__ = ("noise",)

        def __eq__(self, other: object) -> bool:  # 覆写比较语义
            return True

    class EvilDims(DimensionPolicy):
        __slots__ = ("noise",)

    class EvilUniqueness(UniquenessPolicy):
        __slots__ = ("noise",)

        def __hash__(self) -> int:  # 覆写哈希语义
            return 0

    class EvilCopyRules(CopyRules):
        __slots__ = ("noise",)

    class EvilMedia(MediaRequirements):
        __slots__ = ("noise",)

    good_field = field("marca", FieldType.TEXT,
                       TextConstraint(max_length=10), label_es="Marca",
                       label_zh="品牌",
                       policies=(pol(FieldScope.PRODUCT, True),))
    evil_field = EvilField(
        field_key="evil", field_type=FieldType.TEXT,
        constraints=TextConstraint(max_length=10), label_es=es("Evil"),
        label_zh="恶意", explanation_zh="e",
        scope_policies=(pol(FieldScope.PRODUCT, True),))
    assert isinstance(evil_field, FieldDefinition)  # isinstance 会放行

    # FieldDefinition 边界：constraints / scope_policies / label_es 精确类型。
    with pytest.raises(DomainError):
        FieldDefinition(
            field_key="x", field_type=FieldType.TEXT,
            constraints=EvilText(max_length=10), label_es=es("X"),
            label_zh="x", explanation_zh="e",
            scope_policies=(pol(FieldScope.PRODUCT, True),))
    with pytest.raises(DomainError):
        FieldDefinition(
            field_key="x", field_type=FieldType.TEXT,
            constraints=TextConstraint(max_length=10),
            label_es=EvilFormal("X"), label_zh="x", explanation_zh="e",
            scope_policies=(pol(FieldScope.PRODUCT, True),))
    with pytest.raises(DomainError):
        FieldDefinition(
            field_key="x", field_type=FieldType.TEXT,
            constraints=TextConstraint(max_length=10), label_es=es("X"),
            label_zh="x", explanation_zh="e",
            scope_policies=(EvilPolicy(scope=FieldScope.PRODUCT,
                                       required=True,
                                       allowed_states=frozenset()),))

    # 约束内部选项边界：EnumOptionDefinition 子类拒绝。
    with pytest.raises(DomainError):
        EnumConstraint(options=(EvilOption("a", "A"),))

    # ProductTypeDefinition 边界：fields/name_es/策略对象全部精确类型。
    base_dims = dimension_policy(DimensionUsage.NOT_USED,
                                 DimensionUsage.NOT_USED)
    base_uniq = UniquenessPolicy(identity_dimensions=(),
                                 multiple_styles_allowed=False)
    kwargs = dict(
        product_type_key="calzas_deportivas", sku_category_code="CZD",
        name_zh="运动紧身裤", adapter_version="1.0.0",
        dimension_policy=base_dims, uniqueness=base_uniq,
        copy_rules=CopyRules(), media_requirements=MediaRequirements())
    with pytest.raises(DomainError):
        ProductTypeDefinition(fields=(evil_field,),
                              name_es="Calzas deportivas", **kwargs)
    with pytest.raises(DomainError):
        ProductTypeDefinition(fields=(good_field,),
                              name_es=EvilFormal("Calzas"), **kwargs)
    with pytest.raises(DomainError):
        # 只覆盖维度策略为子类实例，其余用 kwargs 中的合法对象。
        kwargs_evil_dims = dict(
            kwargs,
            dimension_policy=EvilDims(color=DimensionUsage.NOT_USED,
                                      size=DimensionUsage.NOT_USED))
        ProductTypeDefinition(fields=(good_field,),
                              name_es="Calzas deportivas",
                              **kwargs_evil_dims)
    with pytest.raises(DomainError):
        kwargs_evil_uniq = dict(
            kwargs, uniqueness=EvilUniqueness(identity_dimensions=(),
                                              multiple_styles_allowed=False))
        ProductTypeDefinition(fields=(good_field,),
                              name_es="Calzas deportivas",
                              **kwargs_evil_uniq)
    with pytest.raises(DomainError):
        kwargs_evil_copy = dict(kwargs, copy_rules=EvilCopyRules())
        ProductTypeDefinition(fields=(good_field,),
                              name_es="Calzas deportivas",
                              **kwargs_evil_copy)
    with pytest.raises(DomainError):
        kwargs_evil_media = dict(kwargs, media_requirements=EvilMedia())
        ProductTypeDefinition(fields=(good_field,),
                              name_es="Calzas deportivas",
                              **kwargs_evil_media)

    # 公开错误不回显子类名或其它输入正文。
    for build in (lambda: FieldDefinition(
            field_key="x", field_type=FieldType.TEXT,
            constraints=EvilText(max_length=10), label_es=es("X"),
            label_zh="x", explanation_zh="e",
            scope_policies=(pol(FieldScope.PRODUCT, True),)),
            lambda: ProductTypeDefinition(fields=(evil_field,),
                                          name_es="Calzas deportivas",
                                          **kwargs)):
        try:
            build()
        except DomainError as exc:
            public = repr(exc.to_public())
            assert "Evil" not in public
            assert "noise" not in public
        else:  # pragma: no cover - 测试必须命中
            pytest.fail("subclass injection was accepted")


def test_copy_rules_references_must_be_canonical_keys() -> None:
    """CopyRules 引用必须 canonical lowercase snake_case；不做 strip/归一。"""
    for bad in (" marca ", "Marca", "marca!", "marca-1", "marca_1 ",
                "1marca", "", "marca\t", "marca\n"):
        with pytest.raises(InvalidArgumentError):
            CopyRules(name_template_fields=(bad,))
        with pytest.raises(InvalidArgumentError):
            CopyRules(description_fields=(bad,))
    with pytest.raises(InvalidArgumentError):
        # 列表内混入非 canonical 引用 → 整体拒绝（不做静默修正）。
        CopyRules(name_template_fields=("marca", " marca "))
    assert CopyRules(name_template_fields=("marca",)).name_template_fields \
        == ("marca",)
    assert CopyRules(description_fields=("descripcion",)).description_fields \
        == ("descripcion",)


def test_public_errors_never_echo_payload() -> None:
    """公开错误只含稳定文本；构造失败不回显字段键或输入正文。"""
    secret = "".join(("TOKEN-ABC", "-1234567890"))
    try:
        FieldDefinition(
            field_key=secret, field_type=FieldType.TEXT,
            constraints=TextConstraint(max_length=10),
            label_es=es("Marca"), label_zh="品牌",
            explanation_zh="说明",
            scope_policies=(pol(FieldScope.PRODUCT, True),))
    except InvalidArgumentError as exc:
        assert secret not in str(exc)
        assert secret not in repr(exc)
        assert secret not in str(exc.to_public())
        assert exc.code is ErrorCode.INVALID_ARGUMENT
    else:  # pragma: no cover - 防御性，测试必须命中
        pytest.fail("invalid field key was accepted")

    payload = "x" * 300
    try:
        TextConstraint(max_length=payload)  # type: ignore[arg-type]
    except InvalidArgumentError as exc:
        assert payload not in str(exc)
        assert "300" not in str(exc)
    else:  # pragma: no cover
        pytest.fail("invalid max_length was accepted")
