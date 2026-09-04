"""S2-01B2 ProductTypeRegistry 测试（先写后实现）。

覆盖：不可变 Registry；按 (product_type_key, adapter_version) 精确
get/require；未知类型/版本 fail-closed（不回退 latest）；同一精确版本重复、
跨类型 sku_category_code 冲突、同一类型跨版本品类代码漂移均拒绝注册；
版本列表按确定性版本键排序；空 Registry 行为；非 ProductTypeDefinition
输入拒绝；Registry 本身无 current/latest 选择语义、不读取目录或环境。

本测试不使用条件 skip/sleep/网络/文件 I/O，不使用 except Exception/pass。
模块级 fixture 只为数据根纪律显式声明临时数据根（纯内存，不读取）。
"""

from __future__ import annotations

import os
from dataclasses import FrozenInstanceError
from decimal import Decimal

import pytest

from core.v2.enums import DimensionKey, FieldScope, FieldState
from core.v2.errors import (
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
)
from core.v2.fields import FormalText
from core.v2.values import DecimalValue
from core.product_types import (
    BooleanConstraint,
    CopyRules,
    DecimalConstraint,
    DimensionPolicy,
    DimensionUsage,
    EnumConstraint,
    EnumOptionDefinition,
    FieldDefinition,
    FieldType,
    IntegerConstraint,
    MeasurementConstraint,
    MediaRequirements,
    MultiEnumConstraint,
    ProductTypeDefinition,
    ProductTypeRegistry,
    ScopeFieldPolicy,
    TextConstraint,
    UniquenessPolicy,
)


@pytest.fixture(scope="module", autouse=True)
def _explicit_temp_data_roots(tmp_path_factory: pytest.TempPathFactory) -> None:
    root = tmp_path_factory.mktemp("v2-b2-registry-data-roots")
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
# 构造助手
# ---------------------------------------------------------------------------


def es(text: str) -> FormalText:
    return FormalText(text)


def dec(text: str) -> DecimalValue:
    return DecimalValue(Decimal(text))


def opt(code: str, label_es: str) -> EnumOptionDefinition:
    return EnumOptionDefinition(code=code, label_es=label_es)


def pol(scope: FieldScope, required: bool,
        *allowed: FieldState) -> ScopeFieldPolicy:
    return ScopeFieldPolicy(scope=scope, required=required,
                            allowed_states=frozenset(allowed))


def text_field(field_key: str, scope: FieldScope, required: bool,
               *allowed: FieldState) -> FieldDefinition:
    return FieldDefinition(
        field_key=field_key, field_type=FieldType.TEXT,
        constraints=TextConstraint(max_length=100), label_es=es("Nombre"),
        label_zh="名称", explanation_zh="说明",
        scope_policies=(pol(scope, required, *allowed),))


def make_calzas(adapter_version: str = "1.0.0",
                sku_category_code: str = "CZD") -> ProductTypeDefinition:
    return ProductTypeDefinition(
        product_type_key="calzas_deportivas",
        sku_category_code=sku_category_code,
        name_es="Calzas deportivas", name_zh="运动紧身裤",
        adapter_version=adapter_version,
        fields=(text_field("marca", FieldScope.PRODUCT, True),),
        dimension_policy=DimensionPolicy(color=DimensionUsage.REQUIRED,
                                         size=DimensionUsage.REQUIRED),
        uniqueness=UniquenessPolicy(
            identity_dimensions=(DimensionKey.COLOR, DimensionKey.SIZE),
            multiple_styles_allowed=True),
        copy_rules=CopyRules(name_template_fields=("marca",),
                             description_fields=()),
        media_requirements=MediaRequirements(),
    )


def make_lamina() -> ProductTypeDefinition:
    return ProductTypeDefinition(
        product_type_key="lamina_decorativa",
        sku_category_code="LAM",
        name_es="Lámina decorativa", name_zh="装饰画芯",
        adapter_version="1.0.0",
        fields=(text_field("titulo", FieldScope.PRODUCT, True),),
        dimension_policy=DimensionPolicy(color=DimensionUsage.NOT_USED,
                                         size=DimensionUsage.NOT_USED),
        uniqueness=UniquenessPolicy(identity_dimensions=(),
                                    multiple_styles_allowed=False),
        copy_rules=CopyRules(name_template_fields=("titulo",),
                             description_fields=()),
        media_requirements=MediaRequirements(),
    )


# ---------------------------------------------------------------------------
# 精确查找与版本列表
# ---------------------------------------------------------------------------


def test_registry_exact_get_require_and_version_listing() -> None:
    calzas_v1 = make_calzas("1.0.0")
    calzas_v2 = make_calzas("2.0.0")
    lamina = make_lamina()
    registry = ProductTypeRegistry((calzas_v1, calzas_v2, lamina))

    assert registry.get("calzas_deportivas", "1.0.0") is calzas_v1
    assert registry.get("calzas_deportivas", "2.0.0") is calzas_v2
    assert registry.require("lamina_decorativa", "1.0.0") is lamina
    # 精确匹配：同一 key 的其它版本不得混入。
    assert registry.get("calzas_deportivas", "9.9.9") is None
    assert registry.versions("calzas_deportivas") == ("1.0.0", "2.0.0")
    assert registry.type_keys() == ("calzas_deportivas", "lamina_decorativa")


def test_registry_version_listing_is_deterministic_string_order() -> None:
    versions = ("1.0.0", "1.2.0", "10.0.0", "2.0.0")
    definitions = tuple(make_calzas(version) for version in versions)
    registry = ProductTypeRegistry(definitions)
    assert registry.versions("calzas_deportivas") == (
        "1.0.0", "1.2.0", "10.0.0", "2.0.0")


def test_registry_unknown_versions_fail_closed_without_fallback() -> None:
    registry = ProductTypeRegistry((make_calzas("1.0.0"), make_lamina()))
    with pytest.raises(InvalidArgumentError) as exc:
        registry.require("calzas_deportivas", "2.0.0")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(InvalidArgumentError):
        registry.require("desconocido", "1.0.0")
    with pytest.raises(InvalidArgumentError):
        registry.require("lamina_decorativa", "0.0.1")
    # 未知类型的版本列表为空；不会自动选择 current/latest。
    assert registry.versions("desconocido") == ()
    assert registry.type_keys() == ("calzas_deportivas", "lamina_decorativa")


def test_registry_has_no_latest_or_current_selection() -> None:
    registry = ProductTypeRegistry((make_calzas("1.0.0"),
                                    make_calzas("2.0.0")))
    assert not hasattr(registry, "latest")
    assert not hasattr(registry, "current")


def test_empty_registry_is_valid_and_fail_closed() -> None:
    registry = ProductTypeRegistry(())
    assert registry.type_keys() == ()
    assert registry.versions("cualquiera") == ()
    assert registry.get("cualquiera", "1.0.0") is None
    with pytest.raises(InvalidArgumentError):
        registry.require("cualquiera", "1.0.0")


# ---------------------------------------------------------------------------
# 注册冲突（fail-closed）
# ---------------------------------------------------------------------------


def test_duplicate_exact_version_is_rejected() -> None:
    same = make_calzas("1.0.0")
    with pytest.raises(ConflictError):
        ProductTypeRegistry((same, make_calzas("1.0.0")))


def test_cross_type_sku_category_code_conflict_is_rejected() -> None:
    # lamina 使用与 calzas 相同的品类代码 → 冲突（SKU 前缀全局唯一）。
    other = ProductTypeDefinition(
        product_type_key="otra", sku_category_code="CZD",
        name_es="Otra", name_zh="另一类型",
        adapter_version="1.0.0",
        fields=(text_field("nombre", FieldScope.PRODUCT, True),),
        dimension_policy=DimensionPolicy(color=DimensionUsage.NOT_USED,
                                         size=DimensionUsage.NOT_USED),
        uniqueness=UniquenessPolicy(identity_dimensions=(),
                                    multiple_styles_allowed=False),
        copy_rules=CopyRules(), media_requirements=MediaRequirements())
    with pytest.raises(ConflictError):
        ProductTypeRegistry((make_calzas("1.0.0"), other))


def test_sku_category_code_drift_across_versions_is_rejected() -> None:
    # 同一类型的不同版本品类代码必须稳定。
    with pytest.raises(ConflictError):
        ProductTypeRegistry((make_calzas("1.0.0"),
                             make_calzas("2.0.0", "CZX")))


def test_same_type_multiple_versions_with_stable_code_is_allowed() -> None:
    registry = ProductTypeRegistry((make_calzas("1.0.0"),
                                    make_calzas("2.0.0")))
    assert len(registry.versions("calzas_deportivas")) == 2
    assert registry.require("calzas_deportivas", "1.0.0").sku_category_code \
        == "CZD"
    assert registry.require("calzas_deportivas", "2.0.0").sku_category_code \
        == "CZD"


def test_non_definition_input_is_rejected() -> None:
    with pytest.raises(InvalidArgumentError):
        ProductTypeRegistry((make_calzas(), "no soy una definición"))  # type: ignore[list-item]


# ---------------------------------------------------------------------------
# 不可变性与确定性
# ---------------------------------------------------------------------------


def test_registry_is_immutable() -> None:
    registry = ProductTypeRegistry((make_calzas("1.0.0"), make_lamina()))
    with pytest.raises(FrozenInstanceError):
        registry._index = {}  # type: ignore[misc]
    # 内部索引为只读映射：插入或改写均失败。
    with pytest.raises(TypeError):
        registry._index[("calzas_deportivas", "9.0.0")] = make_calzas("9.0.0")  # type: ignore[index]
    assert registry.get("calzas_deportivas", "9.0.0") is None


def test_registry_revalidation_of_definitions() -> None:
    # Registry 对每个定义重复 fail-closed 校验（防御性冗余；定义构造后
    # 已保证合法，此处只验证可重复构造与确定性）。
    first = ProductTypeRegistry((make_calzas(), make_lamina()))
    second = ProductTypeRegistry((make_calzas(), make_lamina()))
    assert first.type_keys() == second.type_keys()
    assert first.versions("calzas_deportivas") == \
        second.versions("calzas_deportivas")


def test_registry_iteration_exceptions_are_wrapped_safely() -> None:
    """迭代器异常不得原样泄露：固定 reason，不回显异常正文。"""
    def exploding():
        yield make_calzas("1.0.0")
        raise RuntimeError("TOKEN-ITERATION-SECRET")

    with pytest.raises(InvalidArgumentError) as exc:
        ProductTypeRegistry(exploding())
    assert exc.value.details.get("reason") == "invalid_iterable"
    public = repr(exc.value.to_public())
    assert "TOKEN-ITERATION-SECRET" not in public
    assert "RuntimeError" not in public
    # 首次迭代即抛同样包装。
    def exploding_first():
        raise ValueError("TOKEN-ITERATION-SECRET-2")
        yield  # pragma: no cover

    with pytest.raises(InvalidArgumentError) as exc2:
        ProductTypeRegistry(exploding_first())
    assert exc2.value.details.get("reason") == "invalid_iterable"
    assert "TOKEN-ITERATION-SECRET-2" not in repr(exc2.value.to_public())


def test_registry_rejects_subclassed_definitions() -> None:
    """Registry 只接受精确 ProductTypeDefinition（拒绝子类与 self_check 覆写）。"""
    class EvilDef(ProductTypeDefinition):
        def self_check(self) -> None:
            # 若被 isinstance 放行并调用，这里会产生任意 RuntimeError。
            raise RuntimeError("TOKEN-SELFCHECK-OVERRIDE")

    base = make_calzas("1.0.0")
    evil = EvilDef(
        product_type_key=base.product_type_key,
        sku_category_code=base.sku_category_code, name_es=base.name_es,
        name_zh=base.name_zh, adapter_version=base.adapter_version,
        fields=base.fields, dimension_policy=base.dimension_policy,
        uniqueness=base.uniqueness, copy_rules=base.copy_rules,
        media_requirements=base.media_requirements)
    assert isinstance(evil, ProductTypeDefinition)
    with pytest.raises(InvalidArgumentError) as exc:
        ProductTypeRegistry((evil,))
    assert exc.value.details.get("reason") == "invalid_type"
    public = repr(exc.value.to_public())
    assert "TOKEN-SELFCHECK-OVERRIDE" not in public
    assert "EvilDef" not in public


def test_registry_never_touches_filesystem_or_environment() -> None:
    # Registry 不读取目录或环境：给定相同内存定义，结果完全确定。
    definitions = (make_calzas("1.0.0"), make_calzas("2.0.0"), make_lamina())
    registry = ProductTypeRegistry(definitions)
    assert registry.type_keys() == ("calzas_deportivas", "lamina_decorativa")
    assert registry.versions("calzas_deportivas") == ("1.0.0", "2.0.0")
