"""S7-01n 正式内置 Product Type 目录与严格加载器测试（先写后实现）。

覆盖（按任务验收标准）：

- 成功加载：``load_builtin_catalog()`` 只从固定 definitions 包目录读取
  ``*.json``（importlib.resources），构造不可变 ProductTypeRegistry；
  类型/版本/品类代码/名称/媒体门槛与字段集合符合正式首版合同。
- 精确版本查找：``(product_type_key, adapter_version)`` get/require；
  未知版本不回退 latest/current；require 未知组合 fail-closed。
- 自检：注册表内每份定义 self_check 通过；两次加载 canonical 等价。
- canonical roundtrip：包内 JSON 文件内容与既有 canonical schema 严格
  一致（parse→to_dict 全等；parse→to_json→parse 逐字稳定）。
- wheel 资源包含：pyproject package-data 静态声明 + importlib.resources
  包资源枚举（与 wheel 安装同一解析路径，脱离 cwd/源码相对路径）。
- 目录内容损坏与重复冲突（内部目录视图装载器用临时目录驱动负向用例）：
  空目录/仅未知文件类型/缺失目录/非 UTF-8/非 JSON/canonical 违反/
  跨文件重复注册一律 fail-closed；错误不回显文件路径、文件名或正文。
- 字段合同：leggings/shawl 覆盖中西文正式字段；颜色+尺码身份维度；
  无渠道类目、售价、库存或发布决定字段（以精确字段集合冻结）。

本测试只使用 pytest tmp_path 与包内 importlib.resources 读取；无网络、
无条件 skip、不读取任何运行态/敏感路径。模块级 fixture 只为数据根纪律
显式声明临时数据根（纯内存，不读取）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tomllib
from dataclasses import FrozenInstanceError
from importlib.resources import files
from pathlib import Path

import pytest

from core.v2.enums import FieldScope, FieldState, ItemStatus, ProductStatus
from core.v2.errors import (
    ConflictError,
    InvalidArgumentError,
    ValidationFailedError,
)
from core.v2.fields import FieldValue, FormalText
from core.v2.models import MediaRef, Product, Style, Variant, VariantDims
from core.v2.values import EnumValue
from core.product_types import (
    BASE_HERO_IMAGES_PER_VARIANT,
    BASE_IMAGE_ORIENTATION,
    BASE_MIN_DETAIL_IMAGES,
    BASE_MIN_IMAGE_SIDE_PX,
    HeroImageEvidence,
    ImageEvidence,
    MediaRequirements,
    ProductMediaEvidence,
    ProductTypeRegistry,
    ProductValidator,
    catalog_fingerprint,
    definition_from_json,
    definition_to_dict,
    definition_to_json,
    load_builtin_catalog,
)
from core.product_types import catalog as catalog_module

#: 正式首版字段合同（精确集合：同时保证无渠道/价格/库存/发布决定字段）。
LEGGINGS_FIELD_KEYS = frozenset((
    "marca", "modelo", "genero", "material_principal", "tipo_calza",
    "rango_ajuste", "plazo_garantia"))
SHAWL_FIELD_KEYS = frozenset((
    "marca", "modelo", "genero", "material_principal", "largo", "ancho",
    "gramaje", "plazo_garantia"))


@pytest.fixture(scope="module", autouse=True)
def _explicit_temp_data_roots(tmp_path_factory: pytest.TempPathFactory) -> None:
    root = tmp_path_factory.mktemp("v2-builtin-catalog-data-roots")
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
# 助手：读取打包定义与构造临时目录
# ---------------------------------------------------------------------------


def packaged_names() -> list[str]:
    """固定 definitions 目录下的顶层 *.json 文件名（升序）。"""
    root = files("core.product_types").joinpath("definitions")
    return sorted(entry.name for entry in root.iterdir()
                  if entry.is_file() and entry.name.endswith(".json"))


def packaged_text(name: str) -> str:
    root = files("core.product_types").joinpath("definitions")
    return root.joinpath(name).read_text(encoding="utf-8")


def write_file(directory: Path, name: str, content: str | bytes) -> None:
    if isinstance(content, str):
        content = content.encode("utf-8")
    target = directory / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)


def public_text(exc: BaseException) -> str:
    """错误公开面文本（含 issues 的 to_public），用于无回显断言。"""
    parts = [str(exc), repr(exc)]
    for attr in ("issues",):
        value = getattr(exc, attr, None)
        if value is not None:
            for issue in value:
                parts.append(repr(issue.to_public()))
    return "\n".join(parts)


def issue_codes(exc: ValidationFailedError) -> set[str]:
    return {issue.code for issue in exc.issues}


def definition_by_key(registry: ProductTypeRegistry,
                      key: str) -> object:
    definition = registry.get(key, "1.0.0")
    assert definition is not None
    return definition


# ---------------------------------------------------------------------------
# 成功加载与精确版本查找
# ---------------------------------------------------------------------------


def test_builtin_catalog_loads_exactly_leggings_and_shawl() -> None:
    registry = load_builtin_catalog()
    assert type(registry) is ProductTypeRegistry
    assert registry.type_keys() == ("leggings", "shawl")
    assert registry.versions("leggings") == ("1.0.0",)
    assert registry.versions("shawl") == ("1.0.0",)
    assert registry.get("leggings", "1.0.0").product_type_key == "leggings"
    assert registry.get("shawl", "1.0.0").product_type_key == "shawl"
    # 两次加载独立但 canonical 完全等价（无共享可变状态）。
    again = load_builtin_catalog()
    assert again is not registry
    assert definition_to_dict(again.get("leggings", "1.0.0")) == \
        definition_to_dict(registry.get("leggings", "1.0.0"))


def test_exact_version_lookup_fails_closed_without_fallback() -> None:
    registry = load_builtin_catalog()
    assert registry.get("leggings", "2.0.0") is None
    assert registry.get("leggings", "9.9.9") is None
    assert registry.get("leggings", "1.0.0") is not None
    with pytest.raises(InvalidArgumentError) as exc:
        registry.require("leggings", "2.0.0")
    assert exc.value.details.get("reason") == "not_registered"
    with pytest.raises(InvalidArgumentError):
        registry.require("shawl", "9.9.9")
    with pytest.raises(InvalidArgumentError):
        registry.require("cinturon", "1.0.0")


def test_registry_is_immutable() -> None:
    registry = load_builtin_catalog()
    definition = definition_by_key(registry, "leggings")
    with pytest.raises(FrozenInstanceError):
        definition.product_type_key = "other"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        registry._index = {}  # type: ignore[misc,attr-defined]


def test_loaded_definitions_pass_self_check() -> None:
    registry = load_builtin_catalog()
    for key in registry.type_keys():
        definition = definition_by_key(registry, key)
        definition.self_check()  # 幂等重复校验
        assert definition.definition_schema_version == "1.0"
        assert definition.adapter_version == "1.0.0"


# ---------------------------------------------------------------------------
# canonical roundtrip 与包内文件合同
# ---------------------------------------------------------------------------


def test_packaged_files_are_canonical_and_roundtrip_stable() -> None:
    names = packaged_names()
    assert names == ["leggings.v1.json", "shawl.v1.json"]
    registry = load_builtin_catalog()
    for name in names:
        text = packaged_text(name)
        parsed = definition_from_json(text)
        # 文件正文 = canonical 结构（parse→dict 与文件 JSON 全等）。
        assert json.loads(text) == definition_to_dict(parsed)
        # serialize→parse→serialize 逐字稳定。
        once = definition_to_json(parsed)
        assert definition_to_json(definition_from_json(once)) == once
        # 包内定义与注册表定义一致（同一 content）。
        assert definition_to_dict(
            parsed) == definition_to_dict(registry.get(
                parsed.product_type_key, parsed.adapter_version))


def test_builtin_fingerprint_is_deterministic() -> None:
    first = catalog_fingerprint(load_builtin_catalog())
    second = catalog_fingerprint(load_builtin_catalog())
    assert first == second
    assert len(first) == 64
    assert all(char in "0123456789abcdef" for char in first)
    # 指纹对解析次序不敏感：乱序逐份解析后构造的注册表指纹相同。
    parsed = [definition_from_json(packaged_text(name))
              for name in packaged_names()]
    shuffled = [parsed[1], parsed[0]]
    assert catalog_fingerprint(ProductTypeRegistry(shuffled)) == first


def test_catalog_fingerprint_rejects_non_registry_exactly() -> None:
    with pytest.raises(InvalidArgumentError):
        catalog_fingerprint(object())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 正式首版字段/媒体/身份合同（leggings & shawl）
# ---------------------------------------------------------------------------


def _es_label_values(definition: object) -> list[str]:
    values = [definition.name_es.value]
    for field in definition.fields:
        values.append(field.label_es.value)
        constraint = field.constraints
        for option in getattr(constraint, "options", ()):
            values.append(option.label_es.value)
    return values


def _zh_label_values(definition: object) -> list[str]:
    values = [definition.name_zh]
    for field in definition.fields:
        values.extend((field.label_zh, field.explanation_zh))
    return values


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text)


def test_leggings_definition_contract() -> None:
    registry = load_builtin_catalog()
    definition = definition_by_key(registry, "leggings")
    assert definition.sku_category_code == "CLZ"
    assert definition.name_es.value == "Calza"
    assert definition.name_zh == "打底裤"
    keys = {field.field_key for field in definition.fields}
    assert keys == LEGGINGS_FIELD_KEYS  # 精确集合：无渠道/价格/库存/发布字段
    # 身份维度：颜色与尺码同为 required，且与 Variant 唯一性引用一致。
    assert (definition.dimension_policy.color.value,
            definition.dimension_policy.size.value) == ("required",
                                                        "required")
    assert {dimension.value for dimension
            in definition.uniqueness.identity_dimensions} == {"color",
                                                              "size"}
    assert definition.uniqueness.multiple_styles_allowed is False
    # 媒体保持 V2 基础硬门槛（1 主图 / ≥1 详情图 / 800px / 方图或竖版）。
    media = definition.media_requirements
    assert media == MediaRequirements()
    assert (media.hero_images_per_variant, media.min_detail_images,
            media.min_image_side_px) == (
                BASE_HERO_IMAGES_PER_VARIANT, BASE_MIN_DETAIL_IMAGES,
                BASE_MIN_IMAGE_SIDE_PX)
    assert media.orientation is BASE_IMAGE_ORIENTATION
    # 必填合同：型号/性别/主材质/打底裤类型为产品级必填；品牌保持字段
    # 存在但非必填（无品牌实测商品允许 UNSET，不阻塞 Apply/验证）。
    required = {field.field_key for field in definition.fields
                if any(policy.scope is FieldScope.PRODUCT
                       and policy.required
                       for policy in field.scope_policies)}
    assert required == {"modelo", "genero", "material_principal",
                        "tipo_calza"}
    marca = next(field for field in definition.fields
                 if field.field_key == "marca")
    marca_by_scope = {policy.scope: policy for policy
                      in marca.scope_policies}
    marca_product = marca_by_scope[FieldScope.PRODUCT]
    assert marca_product.required is False
    assert FieldState.UNSET in marca_product.allowed_states
    assert marca_by_scope[FieldScope.STYLE].allowed_states == frozenset(
        (FieldState.INHERIT,))
    assert marca_by_scope[FieldScope.VARIANT].allowed_states == frozenset(
        (FieldState.INHERIT,))


# ---------------------------------------------------------------------------
# 领域模型构造助手：无品牌（marca UNSET）不阻塞 ProductValidator 验证
# ---------------------------------------------------------------------------


def _es(text: str) -> FormalText:
    return FormalText(text)


def _fv(state: FieldState, value: object = None) -> FieldValue:
    return FieldValue(state, value=value)


def _dims(color: str, size: str) -> VariantDims:
    return VariantDims(color=color, size=size)


def _media_ref(seed: str) -> MediaRef:
    return MediaRef(sha256=hashlib.sha256(seed.encode("utf-8")).hexdigest(),
                    filename="imagen.jpg")


def _leggings_fields(marca_state: FieldState) -> dict[str, FieldValue]:
    """leggings 商品字段：marca 按传入状态，其余必填产品字段给 VALUE。"""
    return {
        "marca": _fv(marca_state),
        "modelo": _fv(FieldState.VALUE, _es("Modelo térmico")),
        "genero": _fv(FieldState.VALUE, EnumValue("mujer", "Mujer")),
        "material_principal": _fv(FieldState.VALUE,
                                   EnumValue("poliester", "Poliéster")),
        "tipo_calza": _fv(FieldState.VALUE,
                           EnumValue("termica", "Térmica")),
        "rango_ajuste": _fv(FieldState.UNSET),
        "plazo_garantia": _fv(FieldState.UNSET),
    }


def _leggings_product(
        fields: dict[str, FieldValue]) -> Product:
    """最小合规结构：单活动 Style + 单活动 Variant（color+size 维度）。"""
    variant = Variant(
        "v-1", "negro-unica", status=ItemStatus.ACTIVE,
        dimensions=_dims("negro", "unica"), fields={},
        detail_media_refs=(_media_ref("detail:v-1"),))
    style = Style("s-1", "DEFAULT", name="Calza única",
                  variants=(variant,))
    return Product(
        product_id="p-leg-1", product_key="leg-1",
        name="Calza térmica mujer", product_type_key="leggings",
        adapter_version="1.0.0", status=ProductStatus.ACTIVE,
        fields=fields, styles=(style,))


def _leggings_evidence(variant_id: str) -> ProductMediaEvidence:
    hero_seed = f"hero:{variant_id}"
    hero_sha = hashlib.sha256(hero_seed.encode("utf-8")).hexdigest()
    detail_sha = hashlib.sha256(
        "detail:v-1".encode("utf-8")).hexdigest()
    return ProductMediaEvidence(
        hero_images=(HeroImageEvidence(variant_id=variant_id,
                                       sha256=hero_sha),),
        images=(
            ImageEvidence(variant_id=variant_id, sha256=hero_sha,
                          image_format="jpeg", width=800, height=800),
            ImageEvidence(variant_id=variant_id, sha256=detail_sha,
                          image_format="jpeg", width=800, height=800),
        ))


def test_unbranded_leggings_value_does_not_block_validation() -> None:
    # 无品牌商品（marca=UNSET，实测场景）：必填齐备时验证全绿。
    definition = definition_by_key(load_builtin_catalog(), "leggings")
    product = _leggings_product(_leggings_fields(FieldState.UNSET))
    result = ProductValidator().validate(product, definition,
                                         _leggings_evidence("v-1"))
    assert result.ok is True, repr(result.issues)
    assert not any("marca" in issue.field for issue in result.issues)


def test_missing_required_fields_still_block_but_brand_never_does() -> None:
    # 控制组：必填字段缺失仍阻断（required_value_missing），品牌不在其列。
    definition = definition_by_key(load_builtin_catalog(), "leggings")
    fields = _leggings_fields(FieldState.UNSET)
    for key in ("modelo", "genero", "material_principal", "tipo_calza"):
        fields[key] = _fv(FieldState.UNSET)
    product = _leggings_product(fields)
    result = ProductValidator().validate(product, definition,
                                         _leggings_evidence("v-1"))
    assert result.ok is False
    missing = {issue.field for issue in result.issues
               if issue.code == "required_value_missing"}
    assert "fields.marca" not in missing
    assert {"fields.modelo", "fields.genero",
            "fields.material_principal", "fields.tipo_calza"} <= missing


def test_shawl_definition_contract() -> None:
    registry = load_builtin_catalog()
    definition = definition_by_key(registry, "shawl")
    assert definition.sku_category_code == "CHL"
    assert definition.name_es.value == "Chal"
    assert definition.name_zh == "披肩"
    keys = {field.field_key for field in definition.fields}
    assert keys == SHAWL_FIELD_KEYS  # 精确集合：长宽/克重/保修 + 身份字段
    assert (definition.dimension_policy.color.value,
            definition.dimension_policy.size.value) == ("required",
                                                        "required")
    assert {dimension.value for dimension
            in definition.uniqueness.identity_dimensions} == {"color",
                                                              "size"}
    assert definition.uniqueness.multiple_styles_allowed is False
    assert definition.media_requirements == MediaRequirements()
    # 主材质产品级必填；品牌/型号/性别可选；长/宽为变体级可选。
    required = {field.field_key for field in definition.fields
                if any(policy.scope is FieldScope.PRODUCT
                       and policy.required
                       for policy in field.scope_policies)}
    assert required == {"material_principal"}
    variant_optional = {field.field_key for field in definition.fields
                        if any(policy.scope is FieldScope.VARIANT
                               and not policy.required
                               and "unset" in {
                                   state.value for state in
                                   policy.allowed_states}
                               for policy in field.scope_policies)}
    assert {"largo", "ancho"} <= variant_optional


def test_sku_codes_are_stable_short_uppercase_and_unique() -> None:
    registry = load_builtin_catalog()
    codes = [definition_by_key(registry, key).sku_category_code
             for key in registry.type_keys()]
    assert len(set(codes)) == len(codes)  # 跨类型品类代码全局唯一
    for code in codes:
        assert re.fullmatch(r"[A-Z]{2,5}", code), code


def test_official_values_spanish_zh_only_in_labels_and_explanations() -> None:
    registry = load_builtin_catalog()
    for key in registry.type_keys():
        definition = definition_by_key(registry, key)
        for value in _es_label_values(definition):
            assert not _has_cjk(value), (key, value)
        for value in _zh_label_values(definition):
            assert _has_cjk(value) or value.strip(), (key, value)
        for field in definition.fields:
            for policy in field.scope_policies:
                assert policy.scope in (FieldScope.PRODUCT,
                                        FieldScope.STYLE,
                                        FieldScope.VARIANT)


def test_builtin_media_gate_never_lowered() -> None:
    # 硬门槛以常量冻结：Variant 恰 1 主图、≥1 详情图、方/竖、最小边 800。
    for definition in (definition_by_key(load_builtin_catalog(), key)
                       for key in ("leggings", "shawl")):
        media = definition.media_requirements
        assert media.hero_images_per_variant == \
            BASE_HERO_IMAGES_PER_VARIANT == 1
        assert media.min_detail_images >= BASE_MIN_DETAIL_IMAGES >= 1
        assert media.min_image_side_px >= BASE_MIN_IMAGE_SIDE_PX >= 800
        assert media.orientation.value in ("square_or_portrait",
                                           "square_only")


# ---------------------------------------------------------------------------
# wheel 资源包含（静态声明 + importlib.resources 包资源解析）
# ---------------------------------------------------------------------------


def test_pyproject_declares_definitions_as_package_data() -> None:
    pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml")
    config = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    package_data = config["tool"]["setuptools"]["package-data"]
    assert package_data == {"core.product_types": ["definitions/*.json"]}


def test_definitions_are_resolvable_as_package_resources() -> None:
    # 与 wheel 安装相同的解析路径：importlib.resources 包资源（不依赖 cwd
    # 或源码相对路径）；wheel 构建产物验证见阶段门禁命令。
    root = files("core.product_types").joinpath("definitions")
    names = [entry.name for entry in root.iterdir()
             if entry.is_file() and entry.name.endswith(".json")]
    assert sorted(names) == ["leggings.v1.json", "shawl.v1.json"]
    assert catalog_fingerprint(load_builtin_catalog()) == \
        catalog_fingerprint(ProductTypeRegistry(
            [definition_from_json(packaged_text(name)) for name in names]))


# ---------------------------------------------------------------------------
# 目录内容损坏 / 空目录 / 重复冲突（fail-closed，临时目录驱动）
# ---------------------------------------------------------------------------


def _valid_leggings_text() -> str:
    return packaged_text("leggings.v1.json")


def _valid_shawl_text() -> str:
    return packaged_text("shawl.v1.json")


def test_empty_directory_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(ValidationFailedError) as exc:
        catalog_module._load_catalog_from_directory(tmp_path)
    assert "catalog_empty" in issue_codes(exc.value)
    public = public_text(exc.value)
    assert str(tmp_path) not in public
    assert "leggings" not in public


def test_directory_without_json_files_fails_closed(tmp_path: Path) -> None:
    write_file(tmp_path, "README.md", "# 说明（非定义文件）")
    write_file(tmp_path, "leggings.v1.json.bak", "{}")
    with pytest.raises(ValidationFailedError) as exc:
        catalog_module._load_catalog_from_directory(tmp_path)
    assert "catalog_empty" in issue_codes(exc.value)


def test_missing_directory_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    with pytest.raises(ValidationFailedError) as exc:
        catalog_module._load_catalog_from_directory(missing)
    assert "catalog_unreadable" in issue_codes(exc.value)
    assert str(missing) not in public_text(exc.value)


def test_non_utf8_content_fails_closed_without_echo(tmp_path: Path) -> None:
    write_file(tmp_path, "leggings.v1.json", b"\xff\xfe\x00{garbage")
    with pytest.raises(ValidationFailedError) as exc:
        catalog_module._load_catalog_from_directory(tmp_path)
    assert "invalid_builtin_definition" in issue_codes(exc.value)
    public = public_text(exc.value)
    assert "leggings.v1.json" not in public
    assert str(tmp_path) not in public


def test_malformed_json_fails_closed_without_echo(tmp_path: Path) -> None:
    secret = "payload-token-no-echo-7f3a"
    write_file(tmp_path, "leggings.v1.json", f"not-json << {secret}")
    with pytest.raises(ValidationFailedError) as exc:
        catalog_module._load_catalog_from_directory(tmp_path)
    assert "malformed_json" in issue_codes(exc.value)
    public = public_text(exc.value)
    assert secret not in public
    assert "leggings.v1.json" not in public


def test_schema_violation_fails_closed_without_echo(tmp_path: Path) -> None:
    document = json.loads(_valid_leggings_text())
    document["fields"][0]["campo_extra_secreto"] = True  # type: ignore[index]
    text = json.dumps(document, ensure_ascii=False)
    write_file(tmp_path, "leggings.v1.json", text)
    with pytest.raises(ValidationFailedError) as exc:
        catalog_module._load_catalog_from_directory(tmp_path)
    assert "unknown_field" in issue_codes(exc.value)
    public = public_text(exc.value)
    assert "campo_extra_secreto" not in public
    assert "leggings.v1.json" not in public


def test_duplicate_registration_conflict_fails_closed(tmp_path: Path) -> None:
    write_file(tmp_path, "leggings.v1.json", _valid_leggings_text())
    write_file(tmp_path, "leggings-copia.v1.json", _valid_leggings_text())
    with pytest.raises(ConflictError) as exc:
        catalog_module._load_catalog_from_directory(tmp_path)
    assert exc.value.details.get("reason") == "duplicate_registration"
    public = public_text(exc.value)
    assert "leggings-copia.v1.json" not in public
    assert "leggings.v1.json" not in public


def test_unknown_file_types_are_ignored(tmp_path: Path) -> None:
    write_file(tmp_path, "README.md", "# 说明")
    write_file(tmp_path, "leggings.v1.json", _valid_leggings_text())
    write_file(tmp_path, "shawl.v1.json", _valid_shawl_text())
    # 子目录与其它后缀一律忽略（即使其内容损坏也不读取）。
    write_file(tmp_path / "extra", "shawl.v1.json", "{broken")
    write_file(tmp_path, "notas.txt", "texto")
    registry = catalog_module._load_catalog_from_directory(tmp_path)
    assert registry.type_keys() == ("leggings", "shawl")
    assert catalog_fingerprint(registry) == \
        catalog_fingerprint(load_builtin_catalog())


def test_multiple_versions_of_one_type_are_supported(tmp_path: Path) -> None:
    document = json.loads(_valid_leggings_text())
    document["adapter_version"] = "2.0.0"
    write_file(tmp_path, "leggings.v1.json", _valid_leggings_text())
    write_file(tmp_path, "leggings.v2.json",
               json.dumps(document, ensure_ascii=False))
    registry = catalog_module._load_catalog_from_directory(tmp_path)
    assert registry.versions("leggings") == ("1.0.0", "2.0.0")
    assert registry.get("leggings", "2.0.0") is not None
