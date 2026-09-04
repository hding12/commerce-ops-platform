"""S2-04B product_v1 → V2 纯确定性转换计划测试（先写后实现）。

覆盖（依据任务合同验收清单；只用内存 SourceProductSnapshot + 合成媒体清单，
绝不读取正式 workspace/state/secrets/媒体/日志，不设置数据根环境变量）：

- 只接受显式旧 product_type→ProductTypeDefinition 映射；未映射/坏类型/缺省 blocked；
  Product 的 product_type_key/adapter_version 来自定义（不选 latest、不猜品类）。
- product_id/style_id/variant_id 为带固定域前缀的完整 SHA-256 确定性派生；旧
  product_key/variant_key 原样保留且 legacy_key=true；显式 Style key 必须已满足
  V2 稳定 key 规则，否则 blocked 不静默改名。
- 正式名称必须为合法 es-CL 文本且来源显式；缺名称/中文正式值 blocked；product 状态
  只允许显式枚举映射，未知状态 blocked。
- 结构优先级不静默决定：只有 catalog_model / 只有 catalog_structure / 双结构必须
  规范化一致 / 双缺且明确无显式变体→隐藏 DEFAULT Style+DEFAULT Variant。
- V2 首版只接受 color/size 维度；其他维度、歧义映射、身份冲突 blocked；无维度不伪造
  color/size。
- 字段迁移只经显式旧字段→V2 field_key/scope/精确类型转换规则并由定义约束；未知旧
  属性、目标字段不存在、作用域不匹配、值类型/枚举/单位不精确、重复映射 blocked；
  不静默丢弃；supplementary 只经显式映射且正式名称/值 es-CL。
- 媒体与 SourceMediaEntry 唯一安全相对路径+sha 对应；缺失/额外/重复/歧义/hash 冲突/
  结构引用未知/listing 级/单 variant 多 hero/重复绑定 blocked；detail_media_refs 只放
  详情图。
- 转换器不生成 internal_sku；生成供后续批量 SkuAllocationRequest 的确定性 basis 计划
  （每可售 Variant basis 事实+代码成对、缺映射 blocked、同 Product 一批）。
- Product 通过 core.v2 结构不变量并调用 ProductValidator；validator issue 转稳定
  blocked issue，不回显输入正文；源数据错误返回 blocked 而不是抛异常；blocked 不携带
  Product，ready 无 issue 且携带完整计划。
- 确定性：同一语义输入两次转换的计划与 issue 顺序完全一致（含输入顺序变化）。

只导入公开包符号 + conversion 模块；不改动任何既有模块/合同。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import FrozenInstanceError, replace

import pytest

from commerce_ops.application.contracts import ErrorCode, InvalidArgumentError
from commerce_ops.application.migration.product_v1 import (
    ConversionIssue,
    ConversionIssuePhase,
    ConversionRequest,
    ConversionStatus,
    LegacyAssetMedia,
    LegacyDimensionMapping,
    LegacyFieldRule,
    LegacyProductTypeMapping,
    LegacyStatusMapping,
    LegacyStyleCodeMapping,
    LegacySupplementaryRule,
    MediaConversionPlan,
    MediaMetadataFact,
    ProductConversionReport,
    SourceMediaEntry,
    SourceProductSnapshot,
    VariantMediaBinding,
    convert_product,
)
import commerce_ops.application.migration.product_v1.conversion as conversion_module

from commerce_ops.application.product.sku import DEFAULT_STYLE_KEY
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
from core.v2 import (
    DimensionKey,
    DurationValue,
    EnumValue,
    FieldScope,
    FieldState,
    FormalText,
    IdentifierValue,
    ItemStatus,
    MeasurementValue,
    MultiEnumValue,
    ProductStatus,
    RangeValue,
    VariantDims,
)

_SHA = hashlib.sha256


def _sha256(data: bytes) -> str:
    return _SHA(data).hexdigest()


# ── 合成旧文档构建助手（只做内存；不触任何正式数据） ───────────────────


def _variant_asset(
    key: str, rel: str, sub_role: str, variant_key: str, *, role: str | None = None,
) -> dict[str, object]:
    entry: dict[str, object] = {
        "asset_key": key,
        "source_path": f"/data/products/{_DOC_KEY}/media/{rel}",
        "sub_role": sub_role,
        "variant_key": variant_key,
    }
    if role is not None:
        entry["role"] = role
    return entry


_DOC_KEY = "chal-azul-001"


def _size(
    size_key: str, size_label: str, variant_key: str, color_label: str,
    hero: list[str], detail: list[str],
) -> dict[str, object]:
    return {
        "size_key": size_key,
        "size_label": size_label,
        "variant_key": variant_key,
        "axes": {"color": color_label, "size": size_label},
        "hero_asset_keys": list(hero),
        "detail_asset_keys": list(detail),
        "size_chart_asset_keys": [],
    }


def _model_doc(
    *,
    product_key: str = _DOC_KEY,
    product_type: str = "chal",
    status: str = "active",
    name_es: str = "Chal de lana azul",
    media: dict[str, bytes] | None = None,
    media_assets: list[dict[str, object]] | None = None,
    styles: list[dict[str, object]] | None = None,
    with_structure: bool = True,
    attributes: dict[str, object] | None = None,
    listing_assets: list[str] | None = None,
) -> dict[str, object]:
    styles_list: list[dict[str, object]]
    if styles is not None:
        styles_list = styles
    else:
        styles_list = [{
            "style_key": "style-1",
            "style_code": "8137",
            "style_label": "Estilo clasico",
            "sort_order": 1,
            "colors": [{
                "color_key": "azul",
                "color_label": "Azul",
                "sort_order": 1,
                "hero_asset_keys": [],
                "detail_asset_keys": [],
                "sizes": [
                    _size("m", "M", "azul-m", "Azul", ["a1"], ["a2", "a3"]),
                    _size("l", "L", "azul-l", "Azul", ["a1"], ["a2", "a3"]),
                ],
            }],
        }]
    model = {
        "schema_version": "2",
        "catalog_version": "1",
        "category_key": product_type,
        "product_key": product_key,
        "axes_order": ["color", "size"],
        "listing_assets": {
            "hero_asset_keys": list(listing_assets or []),
            "detail_asset_keys": [],
        },
        "styles": styles_list,
    }
    doc: dict[str, object] = {
        "product_key": product_key,
        "version": 1,
        "status": status,
        "product_type": product_type,
        "sale_format": "unit",
        "units_per_pack": 1,
        "source_language": "zh-CN",
        "localized_texts": {
            "title": {"es-CL": name_es, "zh-CN": "蓝色羊毛披肩"},
        },
        "attributes": {
            "main_material": {"value": "lana", "raw_value": "lana"},
            "color_name": {"value": "Azul", "raw_value": "Azul"},
        } if attributes is None else attributes,
        "variants": [],
        "catalog_model": model,
        "media_assets": media_assets if media_assets is not None else [
            _variant_asset("a1", "raw/a1.png", "hero", "azul-m"),
            _variant_asset("a2", "raw/a2.png", "detail", "azul-m"),
            _variant_asset("a3", "raw/a3.png", "detail", "azul-m"),
        ],
    }
    if with_structure:
        doc["catalog_structure"] = {
            "schema_version": "1",
            "category_key": product_type,
            "product_key": product_key,
            "mapping_status": "ready",
            "mapping_source": "compiled_from_catalog_model_v2",
            "generated_at": "2026-08-01T00:00:00+00:00",
            "styles": [
                {
                    "style_key": "style-1",
                    "style_label": "Estilo clasico",
                    "sort_order": 1,
                    "variants": [
                        {
                            "variant_key": "azul-m",
                            "variant_label": "M",
                            "variant_dimensions": {"color": "Azul", "size": "M"},
                            "hero_asset_keys": ["a1"],
                            "detail_asset_keys": ["a2", "a3"],
                        },
                        {
                            "variant_key": "azul-l",
                            "variant_label": "L",
                            "variant_dimensions": {"color": "Azul", "size": "L"},
                            "hero_asset_keys": ["a1"],
                            "detail_asset_keys": ["a2", "a3"],
                        },
                    ],
                }
            ],
            "listing_level_asset_keys": [],
        }
    return doc


def _default_media_files() -> dict[str, bytes]:
    return {
        "media/raw/a1.png": b"png-a1",
        "media/raw/a2.png": b"png-a2",
        "media/raw/a3.png": b"png-a3",
    }


def _two_style_doc() -> tuple[dict[str, object], dict[str, bytes]]:
    """两个命名 Style 的合成商品（双结构一致；资产 a1/a2/a4/a5）。"""
    styles: list[dict[str, object]] = [
        {
            "style_key": "style-1", "style_label": "Estilo A",
            "colors": [{
                "color_key": "azul", "color_label": "Azul",
                "hero_asset_keys": [], "detail_asset_keys": [],
                "sizes": [_size("m", "M", "azul-m", "Azul", ["a1"], ["a2"])],
            }],
        },
        {
            "style_key": "style-2", "style_label": "Estilo B",
            "colors": [{
                "color_key": "rojo", "color_label": "Rojo",
                "hero_asset_keys": [], "detail_asset_keys": [],
                "sizes": [_size("m", "M", "rojo-m", "Rojo", ["a4"], ["a5"])],
            }],
        },
    ]
    files = {
        "media/raw/a1.png": b"p-a1", "media/raw/a2.png": b"p-a2",
        "media/raw/a4.png": b"p-a4", "media/raw/a5.png": b"p-a5",
    }
    assets = [
        _variant_asset("a1", "raw/a1.png", "hero", "azul-m"),
        _variant_asset("a2", "raw/a2.png", "detail", "azul-m"),
        _variant_asset("a4", "raw/a4.png", "hero", "rojo-m"),
        _variant_asset("a5", "raw/a5.png", "detail", "rojo-m"),
    ]
    doc = _model_doc()
    doc["catalog_model"] = {
        "schema_version": "2", "category_key": "chal", "product_key": _DOC_KEY,
        "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
        "styles": styles,
    }
    doc["catalog_structure"] = {
        "schema_version": "1", "category_key": "chal", "product_key": _DOC_KEY,
        "styles": [
            {"style_key": "style-1", "style_label": "Estilo A",
             "variants": [
                 {"variant_key": "azul-m", "variant_dimensions": {"color": "Azul", "size": "M"},
                  "hero_asset_keys": ["a1"], "detail_asset_keys": ["a2"]},
             ]},
            {"style_key": "style-2", "style_label": "Estilo B",
             "variants": [
                 {"variant_key": "rojo-m", "variant_dimensions": {"color": "Rojo", "size": "M"},
                  "hero_asset_keys": ["a4"], "detail_asset_keys": ["a5"]},
             ]},
        ],
        "listing_level_asset_keys": [],
    }
    doc["media_assets"] = assets
    return doc, files


def _two_style_request(*, style_codes: tuple[LegacyStyleCodeMapping, ...] | None = None,
                       multiple_styles: bool = True) -> ConversionRequest:
    doc, files = _two_style_doc()
    return _request(
        doc, media_files=files,
        definition=_definition(multiple_styles=multiple_styles),
        dims=_dim(
            ("Azul", DimensionKey.COLOR, "azul", "AZU"),
            ("Rojo", DimensionKey.COLOR, "rojo", "ROJ"),
            ("M", DimensionKey.SIZE, "m", "M"),
        ),
        style_codes=(_style_codes(("style-1", "EST"), ("style-2", "EST2"))
                     if style_codes is None else style_codes),
        metadata=_media_metadata_for_files(files),
    )


def _snapshot(
    doc: dict[str, object],
    media_files: dict[str, bytes] | None = None,
    *,
    product_key_override: str | None = None,
) -> SourceProductSnapshot:
    files = _default_media_files() if media_files is None else media_files
    payload = json.dumps(doc, ensure_ascii=False, sort_keys=True).encode("utf-8")
    entries = tuple(
        SourceMediaEntry(
            relative_path=rel,
            sha256=_sha256(data),
            size=len(data),
        )
        for rel, data in sorted(files.items())
    )
    key = str(doc["product_key"]) if product_key_override is None \
        else product_key_override
    return SourceProductSnapshot(product_key=key, product_json=payload, media_entries=entries)


# ── ProductTypeDefinition 助手（合成；含全部十类字段的类型定义） ─────────


def _policy(scope: FieldScope, *, required: bool = False,
            allowed: frozenset[FieldState] = frozenset()) -> ScopeFieldPolicy:
    return ScopeFieldPolicy(scope=scope, required=required, allowed_states=allowed)


def _field(field_key: str, field_type: FieldType, constraints: object,
           policies: tuple[ScopeFieldPolicy, ...]) -> FieldDefinition:
    return FieldDefinition(
        field_key=field_key,
        field_type=field_type,
        constraints=constraints,
        label_es=FormalText("Etiqueta " + field_key),
        label_zh="中文标签",
        explanation_zh="中文说明",
        scope_policies=policies,
    )


def _product_scope(*, required: bool = False) -> tuple[ScopeFieldPolicy, ...]:
    return (_policy(FieldScope.PRODUCT, required=required),)


def _definition(
    *,
    product_type_key: str = "chal",
    adapter_version: str = "1.0",
    fields: tuple[FieldDefinition, ...] | None = None,
    color_usage: DimensionUsage = DimensionUsage.OPTIONAL,
    size_usage: DimensionUsage = DimensionUsage.OPTIONAL,
    multiple_styles: bool = True,
) -> ProductTypeDefinition:
    resolved_fields = fields if fields is not None else _base_fields()
    used: list[DimensionKey] = []
    if color_usage is not DimensionUsage.NOT_USED:
        used.append(DimensionKey.COLOR)
    if size_usage is not DimensionUsage.NOT_USED:
        used.append(DimensionKey.SIZE)
    return ProductTypeDefinition(
        product_type_key=product_type_key,
        sku_category_code="CHA",
        name_es=FormalText("Chal"),
        name_zh="披肩",
        adapter_version=adapter_version,
        fields=resolved_fields,
        dimension_policy=DimensionPolicy(color=color_usage, size=size_usage),
        uniqueness=UniquenessPolicy(
            identity_dimensions=list(used),
            multiple_styles_allowed=multiple_styles,
        ),
        copy_rules=CopyRules(),
        media_requirements=MediaRequirements(),
    )


def _base_fields() -> tuple[FieldDefinition, ...]:
    return (
        _field("main_material", FieldType.TEXT,
               TextConstraint(max_length=200), _product_scope(required=True)),
        _field("color_name", FieldType.TEXT,
               TextConstraint(max_length=80), _product_scope()),
    )


def _all_types_definition() -> ProductTypeDefinition:
    """覆盖受控字段十类（TEXT 之外的九类结构化/标量值）。"""
    fields: tuple[FieldDefinition, ...] = (
        _field("cantidad", FieldType.INTEGER, IntegerConstraint(minimum=1, maximum=100),
               _product_scope()),
        _field("es_nuevo", FieldType.BOOLEAN, BooleanConstraint(), _product_scope()),
        _field("tela", FieldType.ENUM,
               EnumConstraint((
                   EnumOptionDefinition("lana", "Lana"),
                   EnumOptionDefinition("algodon", "Algodon"),
               )), _product_scope()),
        _field("colores", FieldType.MULTI_ENUM,
               MultiEnumConstraint((
                   EnumOptionDefinition("azul", "Azul"),
                   EnumOptionDefinition("negro", "Negro"),
               )), _product_scope()),
        _field("peso_kg", FieldType.DECIMAL, DecimalConstraint(), _product_scope()),
        _field("largo_cm", FieldType.MEASUREMENT,
               MeasurementConstraint("cm", ["cm"]), _product_scope()),
        _field("rango_cm", FieldType.RANGE,
               RangeConstraint("cm", ["cm"]), _product_scope()),
        _field("duracion", FieldType.DURATION,
               DurationConstraint("dias", ["dias"]), _product_scope()),
        _field("ean", FieldType.IDENTIFIER,
               IdentifierConstraint(allowed_schemes=("ean13",)), _product_scope()),
    ) + _base_fields()
    return _definition(fields=fields)


# ── 显式映射助手（调用方视角） ──────────────────────────────────────────


def _type_mapping(definition: ProductTypeDefinition, token: str = "chal") -> LegacyProductTypeMapping:
    return LegacyProductTypeMapping(legacy_product_type=token, definition=definition)


def _status_mapping(*pairs: tuple[str, ProductStatus]) -> tuple[LegacyStatusMapping, ...]:
    return tuple(LegacyStatusMapping(legacy_status=legacy, product_status=status)
                 for legacy, status in pairs)


def _dim(*entries: tuple[str, DimensionKey, str, str]) -> tuple[LegacyDimensionMapping, ...]:
    """每个条目 (legacy_label, dimension, fact, code)。"""
    return tuple(
        LegacyDimensionMapping(
            legacy_label=legacy_label,
            dimension=dimension,
            fact=fact,
            code=code,
        )
        for legacy_label, dimension, fact, code in entries
    )


def _style_codes(*pairs: tuple[str, str]) -> tuple[LegacyStyleCodeMapping, ...]:
    return tuple(LegacyStyleCodeMapping(style_key=key, code=code) for key, code in pairs)


def _rule(legacy_key: str, field_key: str, *,
          scope: FieldScope = FieldScope.PRODUCT,
          owner: str | None = None,
          unwrap_value: bool = True,
          unit_code: str | None = None,
          identifier_scheme: str | None = None) -> LegacyFieldRule:
    return LegacyFieldRule(
        legacy_key=legacy_key,
        field_key=field_key,
        scope=scope,
        owner=owner,
        unwrap_value=unwrap_value,
        unit_code=unit_code,
        identifier_scheme=identifier_scheme,
    )


def _request(
    doc: dict[str, object],
    definition: ProductTypeDefinition | None = None,
    *,
    media_files: dict[str, bytes] | None = None,
    type_token: str = "chal",
    statuses: tuple[LegacyStatusMapping, ...] | None = None,
    dims: tuple[LegacyDimensionMapping, ...] | None = None,
    style_codes: tuple[LegacyStyleCodeMapping, ...] | None = None,
    rules: tuple[LegacyFieldRule, ...] | None = None,
    supplementary: tuple[LegacySupplementaryRule, ...] = (),
    metadata: tuple[MediaMetadataFact, ...] | None = None,
    name_localized_key: str = "title",
    snapshot_product_key: str | None = None,
) -> ConversionRequest:
    resolved_def = definition if definition is not None else _definition()
    attributes = doc.get("attributes")
    attribute_keys = set(attributes) if isinstance(attributes, dict) else set()
    if rules is None:
        resolved_rules: tuple[LegacyFieldRule, ...] = ()
        if "main_material" in attribute_keys:
            resolved_rules += (_rule("main_material", "main_material"),)
        if "color_name" in attribute_keys:
            resolved_rules += (_rule("color_name", "color_name"),)
    else:
        resolved_rules = rules
    return ConversionRequest(
        snapshot=_snapshot(doc, media_files,
                           product_key_override=snapshot_product_key),
        product_type_mappings=(_type_mapping(resolved_def, token=type_token),),
        status_mappings=(
            _status_mapping(
                ("active", ProductStatus.ACTIVE),
                ("stopped", ProductStatus.STOPPED),
                ("archived", ProductStatus.ARCHIVED),
            ) if statuses is None else statuses
        ),
        name_localized_key=name_localized_key,
        field_rules=resolved_rules,
        supplementary_rules=supplementary,
        dimension_mappings=(
            _dim(
                ("Azul", DimensionKey.COLOR, "azul", "AZU"),
                ("M", DimensionKey.SIZE, "m", "M"),
                ("L", DimensionKey.SIZE, "l", "L"),
            ) if dims is None else dims
        ),
        style_code_mappings=(
            _style_codes(("style-1", "EST")) if style_codes is None else style_codes
        ),
        media_metadata=(
            tuple(
                MediaMetadataFact(sha256=_sha256(data), image_format="png",
                                  width=1200, height=1600)
                for data in (_default_media_files() if media_files is None
                             else media_files).values()
            ) if metadata is None else metadata
        ),
    )


def _media_metadata_for_files(
    files: dict[str, bytes], *,
    fmt: str = "png", width: int = 1200, height: int = 1600,
) -> tuple[MediaMetadataFact, ...]:
    return tuple(
        MediaMetadataFact(sha256=_sha256(data), image_format=fmt,
                          width=width, height=height)
        for data in sorted(files.values())
    )


def _issues_of(report: ProductConversionReport) -> list[ConversionIssue]:
    return list(report.issues)


def _codes(report: ProductConversionReport) -> list[str]:
    return [issue.code for issue in report.issues]


# ── 公开枚举与问题结构（不变量） ────────────────────────────────────────


class TestPublicContract:
    def test_status_enum_values(self) -> None:
        assert ConversionStatus.READY.value == "ready"
        assert ConversionStatus.BLOCKED.value == "blocked"

    def test_issue_phases_are_frozen_tokens(self) -> None:
        values = {p.value for p in ConversionIssuePhase}
        assert values == {
            "product", "structure", "attributes", "media", "sku", "validation",
        }

    def test_own_code_spec_phase_field_consistent(self) -> None:
        # 自有 code → (phase, field)；field 只来自受控词表或 None。
        allowed_fields = {
            None, "product_key", "product_type", "status", "name", "variants",
            "structure", "style_key", "style_name", "variant_key",
            "attributes", "media", "sku",
        }
        for code, (phase, field) in conversion_module.CONVERSION_CODE_SPEC.items():
            assert isinstance(phase, ConversionIssuePhase)
            assert field in allowed_fields
            assert phase is not ConversionIssuePhase.VALIDATION  # 自有码不占用 validation

    def test_issue_is_immutable_and_never_echoes_values(self) -> None:
        issue = ConversionIssue(code="product_name_missing",
                                phase=ConversionIssuePhase.PRODUCT, field="name")
        with pytest.raises(FrozenInstanceError):
            issue.field = "other"  # type: ignore[misc]
        assert issue.to_jsonable() == {"code": "product_name_missing",
                                       "phase": "product", "field": "name"}

    def test_ready_and_blocked_shape_invariants(self) -> None:
        good = convert_product(_request(_model_doc()))
        assert good.status is ConversionStatus.READY
        assert good.issues == ()
        assert good.product is not None
        assert good.media_plan is not None
        assert good.sku_request is not None
        bad = convert_product(_request(_model_doc(status="on_hold")))
        assert bad.status is ConversionStatus.BLOCKED
        assert bad.issues
        assert bad.product is None
        assert bad.media_plan is None
        assert bad.sku_request is None


# ── READY 主链路（model+structure 一致 / 双缺 DEFAULT / 归档项） ────────


class TestReadyConversions:
    def test_model_and_structure_consistent_converts(self) -> None:
        request = _request(_model_doc())
        report = convert_product(request)
        assert report.status is ConversionStatus.READY, report.issues
        assert report.issues == ()
        product = report.product
        assert product is not None
        assert product.product_key == _DOC_KEY
        assert product.legacy_key is True
        # 类型/版本来自显式定义且精确匹配
        assert product.product_type_key == "chal"
        assert product.adapter_version == "1.0"
        assert product.status is ProductStatus.ACTIVE
        assert product.name.value == "Chal de lana azul"
        assert len(product.styles) == 1
        style = product.styles[0]
        assert style.style_key == "style-1"
        assert style.name.value == "Estilo clasico"
        assert all(v.status is ItemStatus.ACTIVE for v in style.variants)
        # 顺序与 legacy variant_key 原样保留
        assert [v.variant_key for v in style.variants] == ["azul-m", "azul-l"]
        assert all(v.legacy_key is True for v in style.variants)
        # 维度事实来自显式映射（identity=fact 规范形式）
        first, second = style.variants
        assert first.dimensions == VariantDims(color="azul", size="m")
        assert second.dimensions == VariantDims(color="azul", size="l")
        # 详情图只放 detail 绑定（hero 不偷换）
        assert [ref.sha256 for ref in first.detail_media_refs] == [
            _sha256(b"png-a2"), _sha256(b"png-a3")]
        # 媒体计划：asset_key → 内容 sha 完整保留 + 有序 hero/detail 绑定
        media = report.media_plan
        assert media is not None
        by_key = {a.asset_key: a for a in media.assets}
        assert by_key["a1"].sha256 == _sha256(b"png-a1")
        binds = {b.variant_key: b for b in media.variant_bindings}
        assert binds["azul-m"].hero_asset_keys == ("a1",)
        assert binds["azul-m"].detail_asset_keys == ("a2", "a3")
        # SKU 一批 basis 计划（无 internal_sku 字符串）
        sku = report.sku_request
        assert sku is not None
        assert sku.product_key == _DOC_KEY
        assert sku.product_type_key == "chal"
        assert sku.category_code == "CHA"
        assert sku.product_legacy_key is True
        assert [v.variant_key for v in sku.variants] == ["azul-m", "azul-l"]
        assert all(v.variant_legacy_key is True for v in sku.variants)
        basis = sku.variants[0].basis
        assert basis.style_key == "style-1" and basis.style_code == "EST"
        assert basis.color == "azul" and basis.color_code == "AZU"
        assert basis.size == "m" and basis.size_code == "M"

    def test_catalog_structure_only_converts(self) -> None:
        doc = _model_doc(with_structure=True)
        del doc["catalog_model"]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.READY, report.issues
        product = report.product
        assert product is not None
        assert [v.variant_key for v in product.styles[0].variants] == ["azul-m", "azul-l"]
        assert product.styles[0].variants[0].dimensions == VariantDims(color="azul", size="m")

    def test_catalog_model_only_converts(self) -> None:
        doc = _model_doc(with_structure=False)
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.READY, report.issues
        product = report.product
        assert product is not None
        assert [v.variant_key for v in product.styles[0].variants] == ["azul-m", "azul-l"]

    def test_both_absent_plain_doc_maps_to_hidden_default(self) -> None:
        # 明确无显式变体（variants/media 均空、无两个结构块）；状态映射到 ARCHIVED，
        # 转换只生成 DEFAULT Style + DEFAULT Variant，不伪造维度。
        doc: dict[str, object] = {
            "product_key": _DOC_KEY,
            "version": 1,
            "status": "archived",
            "product_type": "chal",
            "localized_texts": {
                "title": {"es-CL": "Chal de lana azul", "zh-CN": "蓝色羊毛披肩"},
            },
            "attributes": {},
            "variants": [],
            "media_assets": [],
        }
        report = convert_product(_request(doc, media_files={}))
        assert report.status is ConversionStatus.READY, report.issues
        product = report.product
        assert product is not None
        assert product.status is ProductStatus.ARCHIVED
        assert len(product.styles) == 1
        style = product.styles[0]
        assert style.style_key == "DEFAULT"
        assert style.name.value == "Chal de lana azul"
        variant = style.variants[0]
        assert variant.variant_key == "DEFAULT"
        assert variant.dimensions.is_empty
        sku = report.sku_request
        assert sku is not None
        # 兼容键翻译：Product style_key 恒为 DEFAULT（原样保留、不被改写），
        # SKU basis 使用 S2-02A 默认 Style 事实键 "default"（无 style_code）。
        assert product.styles[0].style_key == "DEFAULT"
        assert product.styles[0].style_key != sku.variants[0].basis.style_key
        basis = sku.variants[0].basis
        assert basis.style_key == DEFAULT_STYLE_KEY and basis.style_code is None
        assert basis.color is None and basis.size is None
        assert sku.variants[0].variant_key == "DEFAULT"

    def test_legacy_variant_key_with_internal_space_is_preserved(self) -> None:
        # legacy variant_key 原样规则：内部空格保留进 Product 与 sku_request。
        doc = _model_doc()
        model_sizes = doc["catalog_model"]["styles"][0]["colors"][0]["sizes"]
        model_sizes[0]["variant_key"] = "azul m"
        structure_variants = doc["catalog_structure"]["styles"][0]["variants"]
        structure_variants[0]["variant_key"] = "azul m"
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.READY, report.issues
        product = report.product
        assert product is not None
        keys = [v.variant_key for v in product.styles[0].variants]
        assert keys == ["azul m", "azul-l"]
        assert all(v.legacy_key is True for v in product.styles[0].variants)
        sku = report.sku_request
        assert sku is not None
        assert [v.variant_key for v in sku.variants] == ["azul m", "azul-l"]
        assert [v.basis.color_code for v in sku.variants] == ["AZU", "AZU"]

    def test_legacy_archived_product_with_structure_converts(self) -> None:
        doc = _model_doc(status="archived")
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.READY, report.issues
        assert report.product is not None
        assert report.product.status is ProductStatus.ARCHIVED
        assert report.product.styles[0].variants[0].sku is None  # 不生成 internal_sku

    def test_multi_style_product_keeps_order_and_names(self) -> None:
        request = _two_style_request()
        report = convert_product(request)
        assert report.status is ConversionStatus.READY, report.issues
        product = report.product
        assert product is not None
        assert [s.style_key for s in product.styles] == ["style-1", "style-2"]
        assert [s.name.value for s in product.styles] == ["Estilo A", "Estilo B"]
        assert [s.variants[0].variant_key for s in product.styles] == ["azul-m", "rojo-m"]
        assert product.styles[1].variants[0].dimensions == VariantDims(color="rojo", size="m")
        sku = report.sku_request
        assert sku is not None
        assert [v.basis.style_code for v in sku.variants] == ["EST", "EST2"]

    def test_repeat_conversion_is_deterministic(self) -> None:
        request = _request(_model_doc())
        first = convert_product(request)
        second = convert_product(request)
        assert first == second
        assert _codes(first) == _codes(second)
        assert first.product is not None and second.product is not None
        # frozen 结构整体相等 → canonical 结果一致
        assert first.media_plan == second.media_plan
        assert first.sku_request == second.sku_request
        assert first.product.product_id == second.product.product_id

    def test_input_key_order_and_asset_order_changes_are_stable(self) -> None:
        doc = _model_doc()
        media_assets = list(doc["media_assets"])  # type: ignore[arg-type]
        media_assets.reverse()
        doc["media_assets"] = media_assets
        # 重新以不同 JSON 键序编码（语义相同）
        shuffled = {k: doc[k] for k in sorted(doc.keys(), reverse=True)}
        request_a = _request(doc)
        request_b = _request(shuffled)
        assert convert_product(request_a) == convert_product(request_b)

    def test_identity_ids_are_deterministic_sha256_with_domain_prefix(self) -> None:
        request = _request(_model_doc())
        product = convert_product(request).product
        assert product is not None
        assert product.product_id == conversion_module.derive_product_id(_DOC_KEY)
        style = product.styles[0]
        assert style.style_id == conversion_module.derive_style_id(_DOC_KEY, "style-1")
        variant = style.variants[0]
        assert variant.variant_id == conversion_module.derive_variant_id(
            _DOC_KEY, "style-1", "azul-m")
        assert all(len(x) == 64 for x in
                   (product.product_id, style.style_id, variant.variant_id))


# ── 字段迁移：十类受控类型 + supplementary（READY） ─────────────────────


class TestFieldConversion:
    def _typed_doc(self) -> dict[str, object]:
        doc = _model_doc(attributes={
            "main_material": {"value": "lana de alpaca", "raw_value": "alpaca"},
            "color_name": {"value": "Azul profundo", "raw_value": "azul"},
            "cantidad": {"value": 3},
            "es_nuevo": {"value": True},
            "tela": {"value": "lana"},
            "colores": {"value": ["azul", "negro"]},
            "peso_kg": {"value": "1.250"},
            "largo_cm": {"value": "180"},
            "rango_cm": {"value": {"minimum": "150", "maximum": "200"}},
            "duracion": {"value": "30"},
            "ean": {"value": "7801234567890"},
        })
        return doc

    def test_all_field_types_convert_exactly(self) -> None:
        doc = self._typed_doc()
        request = _request(
            doc,
            definition=_all_types_definition(),
            rules=(
                _rule("main_material", "main_material"),
                _rule("color_name", "color_name"),
                _rule("cantidad", "cantidad"),
                _rule("es_nuevo", "es_nuevo"),
                _rule("tela", "tela"),
                _rule("colores", "colores"),
                _rule("peso_kg", "peso_kg"),
                _rule("largo_cm", "largo_cm", unit_code="cm"),
                _rule("rango_cm", "rango_cm", unit_code="cm"),
                _rule("duracion", "duracion", unit_code="dias"),
                _rule("ean", "ean", identifier_scheme="ean13"),
            ),
        )
        report = convert_product(request)
        assert report.status is ConversionStatus.READY, report.issues
        product = report.product
        assert product is not None
        fields = dict(product.fields)
        assert fields["main_material"].state is FieldState.VALUE
        assert fields["main_material"].value == FormalText("lana de alpaca")
        assert fields["cantidad"].value == 3
        assert fields["es_nuevo"].value is True
        assert fields["tela"].value == EnumValue("lana", "Lana")
        multi = fields["colores"].value
        assert isinstance(multi, MultiEnumValue)
        assert [item.code for item in multi.items] == ["azul", "negro"]
        from core.v2 import DecimalValue
        assert isinstance(fields["peso_kg"].value, DecimalValue)
        assert fields["peso_kg"].value.text == "1.25"
        measurement = fields["largo_cm"].value
        assert isinstance(measurement, MeasurementValue)
        assert measurement.amount.text == "180" and measurement.unit_code == "cm"
        rango = fields["rango_cm"].value
        assert isinstance(rango, RangeValue)
        assert rango.minimum.text == "150" and rango.maximum.text == "200"
        duracion = fields["duracion"].value
        assert isinstance(duracion, DurationValue)
        assert duracion.amount.text == "30" and duracion.unit_code == "dias"
        identifier = fields["ean"].value
        assert isinstance(identifier, IdentifierValue)
        assert identifier.value == "7801234567890" and identifier.scheme == "ean13"
        # 全部旧属性都经显式规则覆盖（无 ignored 逃生口）
        assert set(dict(product.fields)) == {
            "main_material", "color_name", "cantidad", "es_nuevo", "tela",
            "colores", "peso_kg", "largo_cm", "rango_cm", "duracion", "ean"
        }

    def test_style_scope_rule_with_owner_applies(self) -> None:
        # STYLE 作用域规则显式指定 owner（旧 style_key）；声明 V2 STYLE 字段。
        definition = _definition(
            fields=(
                _field("main_material", FieldType.TEXT, TextConstraint(max_length=200),
                       _product_scope()),
                _field("color_name", FieldType.TEXT, TextConstraint(max_length=80),
                       _product_scope()),
                _field("estilo_nombre", FieldType.TEXT, TextConstraint(max_length=80),
                       (_policy(FieldScope.STYLE),)),
            ),
        )
        doc = _model_doc(attributes={
            "main_material": {"value": "lana"},
            "color_name": {"value": "Azul"},
            "estilo_nombre": {"value": "Estilo clasico"},
        })
        request = _request(
            doc, definition=definition,
            rules=(
                _rule("main_material", "main_material"),
                _rule("color_name", "color_name"),
                _rule("estilo_nombre", "estilo_nombre", scope=FieldScope.STYLE,
                      owner="style-1"),
            ),
        )
        report = convert_product(request)
        assert report.status is ConversionStatus.READY, report.issues
        product = report.product
        assert product is not None
        style_fields = dict(product.styles[0].fields)
        assert style_fields["estilo_nombre"].value == FormalText("Estilo clasico")

    def test_supplementary_facts_only_via_explicit_mapping(self) -> None:
        doc = _model_doc(attributes={
            "main_material": {"value": "lana"},
            "color_name": {"value": "Azul"},
            "nota_cuidado": {"value": "Lavar a mano"},
        })
        request = _request(
            doc,
            rules=(_rule("main_material", "main_material"),
                   _rule("color_name", "color_name")),
            supplementary=(
                LegacySupplementaryRule(
                    legacy_key="nota_cuidado",
                    key="cuidado",
                    name_es="Cuidado",
                    value_unwrap=True,
                ),
            ),
        )
        report = convert_product(request)
        assert report.status is ConversionStatus.READY, report.issues
        product = report.product
        assert product is not None
        facts = product.supplementary_facts
        assert len(facts) == 1
        assert facts[0].key == "cuidado"
        assert facts[0].name_es.value == "Cuidado"
        assert facts[0].value_es.value == "Lavar a mano"


# ── BLOCKED：身份/类型/状态/结构 ────────────────────────────────────────


class TestBlockedIdentityAndStatus:
    def test_unmapped_product_type_is_blocked(self) -> None:
        report = convert_product(_request(_model_doc(product_type="bufanda"),
                                          type_token="chal"))
        assert report.status is ConversionStatus.BLOCKED
        assert "product_type_unmapped" in _codes(report)
        assert report.product is None

    def test_missing_product_type_is_blocked(self) -> None:
        doc = _model_doc()
        del doc["product_type"]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "product_type_missing" in _codes(report)

    def test_non_string_product_type_is_blocked(self) -> None:
        report = convert_product(_request(_model_doc(product_type="chal")))
        # 构造层 product_type 必须是 str——用坏类型文档直接 blocked
        doc = _model_doc()
        doc["product_type"] = 7
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "product_type_invalid_type" in _codes(report)

    def test_unknown_status_token_blocked(self) -> None:
        report = convert_product(_request(_model_doc(status="on_hold")))
        assert report.status is ConversionStatus.BLOCKED
        assert "product_status_unmapped" in _codes(report)

    def test_missing_and_non_string_status_blocked(self) -> None:
        doc = _model_doc()
        del doc["status"]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "product_status_missing" in _codes(report)
        doc = _model_doc()
        doc["status"] = 1
        report = convert_product(_request(doc))
        assert "product_status_invalid_type" in _codes(report)

    def test_missing_name_blocked(self) -> None:
        doc = _model_doc()
        doc["localized_texts"] = {"title": {"zh-CN": "披肩"}}  # 无 es-CL
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "product_name_missing" in _codes(report)

    def test_chinese_formal_name_blocked(self) -> None:
        doc = _model_doc(name_es="蓝色羊毛披肩")
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "product_name_invalid_text" in _codes(report)
        # blocked issue 绝不回显正文
        assert all("披肩" not in json.dumps(issue.to_jsonable()) for issue in report.issues)

    def test_product_key_mismatch_blocked(self) -> None:
        # snapshot key（源目录名）与文档内 product_key 不一致 → blocked。
        doc = _model_doc()
        request = _request(doc, snapshot_product_key="chal-otro-002")
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "product_key_mismatch" in _codes(report)

    def test_legacy_top_level_variants_blocked(self) -> None:
        doc = _model_doc()
        doc["variants"] = [{"variant_key": "azul-m", "variant_dimensions": {"color": "azul"}}]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "legacy_variants_present" in _codes(report)

    def test_unknown_top_level_key_blocked(self) -> None:
        doc = _model_doc()
        doc["nueva_campo"] = {"x": 1}
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "unknown_top_level_key" in _codes(report)

    def test_duplicate_variant_identity_without_axis_facts_blocked(self) -> None:
        # 两个 size 无 axes 事实 → 相同空维度身份 → blocked（不伪造维度）。
        size_no_axes = {
            "size_key": "m", "size_label": "M", "variant_key": "azul-m",
            "hero_asset_keys": ["a1"], "detail_asset_keys": ["a2", "a3"],
        }
        doc = _model_doc()
        doc["catalog_model"]["styles"][0]["colors"][0]["sizes"] = [
            size_no_axes,
            dict(size_no_axes, size_key="l", size_label="L", variant_key="azul-l"),
        ]
        doc["catalog_structure"]["styles"][0]["variants"] = [
            {"variant_key": "azul-m", "variant_dimensions": {},
             "hero_asset_keys": ["a1"], "detail_asset_keys": ["a2", "a3"]},
            {"variant_key": "azul-l", "variant_dimensions": {},
             "hero_asset_keys": ["a1"], "detail_asset_keys": ["a2", "a3"]},
        ]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_duplicate_identity" in _codes(report)

    def test_unknown_dimension_axis_blocked(self) -> None:
        doc = _model_doc()
        doc["catalog_model"]["styles"][0]["colors"][0]["sizes"][0]["axes"] = {
            "color": "Azul", "size": "M", "patron": "rayas",
        }
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_dimension_unknown" in _codes(report)

    def test_color_without_size_blocked(self) -> None:
        doc = _model_doc()
        color = doc["catalog_model"]["styles"][0]["colors"][0]
        color["sizes"] = []  # type: ignore[attr-defined]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_color_without_size" in _codes(report)

    def test_bad_style_key_blocked_not_renamed(self) -> None:
        doc = _model_doc()
        # 两个结构块必须一致：同步改 key，之后由稳定 key 规则拒绝（不静默改名）。
        doc["catalog_model"]["styles"][0]["style_key"] = "estilo uno"
        doc["catalog_structure"]["styles"][0]["style_key"] = "estilo uno"
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "style_key_invalid" in _codes(report)

    def test_bad_variant_key_blocked(self) -> None:
        # legacy 原样规则只拒绝空/纯空白/控制/超长；控制字符 key → blocked。
        doc = _model_doc()
        bad_key = "azul\u0001m"
        model_size = doc["catalog_model"]["styles"][0]["colors"][0]["sizes"][0]
        model_size["variant_key"] = bad_key
        doc["catalog_structure"]["styles"][0]["variants"][0][  # type: ignore[attr-defined]
            "variant_key"] = bad_key
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "variant_key_invalid" in _codes(report)

    def test_duplicate_style_and_variant_keys_blocked(self) -> None:
        doc = _model_doc()
        styles = doc["catalog_model"]["styles"]  # type: ignore[attr-defined]
        styles.append(dict(styles[0]))
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_duplicate_identity" in _codes(report)

    def test_style_name_missing_blocked(self) -> None:
        doc = _model_doc()
        del doc["catalog_model"]["styles"][0]["style_label"]  # type: ignore[attr-defined]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "style_name_missing" in _codes(report)

    def test_unsupported_schema_version_blocked(self) -> None:
        doc = _model_doc()
        doc["catalog_model"]["schema_version"] = "3"  # type: ignore[attr-defined]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_schema_unsupported" in _codes(report)

    def test_unsupported_structure_schema_version_blocked(self) -> None:
        doc = _model_doc()
        doc["catalog_structure"]["schema_version"] = "9"  # type: ignore[attr-defined]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_schema_unsupported" in _codes(report)

    def test_size_chart_assets_blocked(self) -> None:
        doc = _model_doc()
        doc["catalog_structure"]["styles"][0]["variants"][0]["size_chart_asset_keys"] = ["a9"]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "size_chart_assets_unsupported" in _codes(report)


# ── BLOCKED：双结构冲突 / 结构缺失歧义 ──────────────────────────────────


class TestBlockedStructureConflicts:
    def test_conflicting_dimension_facts_blocked(self) -> None:
        doc = _model_doc()
        doc["catalog_structure"]["styles"][0]["variants"][0][  # type: ignore[attr-defined]
            "variant_dimensions"] = {"color": "Negro", "size": "M"}
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_conflict" in _codes(report)

    def test_conflicting_media_binding_order_blocked(self) -> None:
        doc = _model_doc()
        doc["catalog_structure"]["styles"][0]["variants"][0][  # type: ignore[attr-defined]
            "detail_asset_keys"] = ["a3", "a2"]  # 顺序与 model 不同
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_conflict" in _codes(report)

    def test_conflicting_style_label_blocked(self) -> None:
        doc = _model_doc()
        doc["catalog_structure"]["styles"][0]["style_label"] = "Otro nombre"
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_conflict" in _codes(report)

    def test_both_absent_but_variant_evidence_blocked(self) -> None:
        doc = _model_doc()
        del doc["catalog_model"]
        del doc["catalog_structure"]
        # 仍带变体引用媒体 → 不是“明确无显式变体” → blocked
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_both_missing" in _codes(report)

    def test_both_absent_with_media_present_blocked(self) -> None:
        # 无两个结构块但带（含变体引用语义的）media_assets → 非“明确无显式变体”。
        doc = _model_doc()
        del doc["catalog_model"]
        del doc["catalog_structure"]
        doc["variants"] = []
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_both_missing" in _codes(report)


# ── BLOCKED：维度/代码映射与 SKU basis ──────────────────────────────────


class TestBlockedDimensionAndSkuMappings:
    def test_missing_dimension_mapping_blocked(self) -> None:
        request = _request(_model_doc(), dims=_dim(
            ("Azul", DimensionKey.COLOR, "azul", "AZU")))  # 缺 size 映射
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "dimension_mapping_missing" in _codes(report)

    def test_missing_style_code_mapping_blocked(self) -> None:
        request = _request(_model_doc(), style_codes=())
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "style_code_mapping_missing" in _codes(report)

    def test_duplicate_dimension_label_mapping_blocked(self) -> None:
        request = _request(_model_doc(), dims=_dim(
            ("Azul", DimensionKey.COLOR, "azul", "AZU"),
            ("Azul", DimensionKey.COLOR, "azul", "AZU"),
            ("M", DimensionKey.SIZE, "m", "M"),
            ("L", DimensionKey.SIZE, "l", "L"),
        ))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "sku_mapping_conflict" in _codes(report)

    def test_dimension_collision_across_labels_blocked(self) -> None:
        # 两个不同旧 label 映射到同一 fact（同一规范维度组合）→ 身份冲突。
        doc = _model_doc()
        # 第二个变体仍为 size m（variant_key azul-l 保留旧键但维度与 azul-m 冲突）
        colors = doc["catalog_model"]["styles"][0]["colors"]
        colors[0]["sizes"][1]["axes"] = {"color": "Azul Claro", "size": "M"}
        doc["catalog_structure"]["styles"][0]["variants"][1][  # type: ignore[attr-defined]
            "variant_dimensions"] = {"color": "Azul Claro", "size": "M"}
        request = _request(doc, dims=_dim(
            ("Azul", DimensionKey.COLOR, "azul", "AZU"),
            ("Azul Claro", DimensionKey.COLOR, "azul", "AZU"),
            ("M", DimensionKey.SIZE, "m", "M"),
        ))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_duplicate_identity" in _codes(report)

    def test_invalid_dimension_mapping_dto_rejected(self) -> None:
        with pytest.raises(InvalidArgumentError):
            LegacyDimensionMapping(legacy_label="Azul", dimension=DimensionKey.COLOR,
                                   fact="", code="AZU")
        with pytest.raises(InvalidArgumentError):
            LegacyDimensionMapping(legacy_label="Azul", dimension=DimensionKey.COLOR,
                                   fact="azul", code="az")

    def test_request_is_immutable(self) -> None:
        request = _request(_model_doc())
        with pytest.raises(FrozenInstanceError):
            request.field_rules = ()  # type: ignore[misc]


# ── BLOCKED：属性/字段规则 ──────────────────────────────────────────────


class TestBlockedAttributeRules:
    def test_unmapped_attribute_blocked(self) -> None:
        doc = _model_doc(attributes={
            "main_material": {"value": "lana"},
            "color_name": {"value": "Azul"},
            "extra_attr": {"value": "x"},
        })
        request = _request(
            doc,
            rules=(_rule("main_material", "main_material"),
                   _rule("color_name", "color_name")),
        )
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "unmapped_attribute" in _codes(report)

    def test_unmapped_attribute_has_no_escape_hatch(self) -> None:
        # 不存在 ignored/丢弃逃生口：ConversionRequest 不接受该参数。
        request = _request(_model_doc())
        with pytest.raises(TypeError):
            ConversionRequest(  # type: ignore[call-arg]
                snapshot=request.snapshot,
                product_type_mappings=request.product_type_mappings,
                status_mappings=request.status_mappings,
                dimension_mappings=request.dimension_mappings,
                style_code_mappings=request.style_code_mappings,
                field_rules=request.field_rules,
                supplementary_rules=request.supplementary_rules,
                media_metadata=request.media_metadata,
                ignored_attribute_keys=("extra_attr",),
            )

    def test_extra_attribute_must_be_mapped_not_dropped(self) -> None:
        # 未被 field/supplementary 显式映射的旧属性一律 blocked（不能靠任何
        # ignore/丢弃豁免达到 ready）。
        doc = _model_doc(attributes={
            "main_material": {"value": "lana"},
            "color_name": {"value": "Azul"},
            "extra_attr": {"value": "x"},
        })
        request = _request(
            doc,
            rules=(_rule("main_material", "main_material"),
                   _rule("color_name", "color_name")),
        )
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "unmapped_attribute" in _codes(report)
        assert report.product is None

    def test_duplicate_legacy_key_rules_blocked(self) -> None:
        request = _request(
            _model_doc(),
            rules=(_rule("main_material", "main_material"),
                   _rule("main_material", "color_name")),
        )
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "mapping_conflict" in _codes(report)

    def test_rule_targeting_unknown_field_blocked(self) -> None:
        request = _request(
            _model_doc(),
            rules=(_rule("main_material", "no_such_field"),
                   _rule("color_name", "color_name")),
        )
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "attribute_target_invalid" in _codes(report)

    def test_rule_scope_without_policy_blocked(self) -> None:
        request = _request(
            _model_doc(),
            rules=(_rule("main_material", "main_material", scope=FieldScope.STYLE,
                         owner="style-1"),
                   _rule("color_name", "color_name")),
        )
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "attribute_target_invalid" in _codes(report)

    def test_rule_scope_owner_missing_blocked(self) -> None:
        definition = _definition(fields=_base_fields() + (
            _field("estilo_nombre", FieldType.TEXT, TextConstraint(max_length=80),
                   (_policy(FieldScope.STYLE),)),
        ))
        request = _request(
            _model_doc(), definition=definition,
            rules=(_rule("main_material", "main_material"),
                   _rule("color_name", "color_name"),
                   _rule("estilo_nombre", "estilo_nombre", scope=FieldScope.STYLE,
                         owner="no-such-style")),
        )
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "attribute_target_invalid" in _codes(report)

    def test_value_type_mismatch_blocked(self) -> None:
        doc = _model_doc(attributes={
            "main_material": {"value": 5},  # TEXT 要求 str
            "color_name": {"value": "Azul"},
        })
        request = _request(doc, rules=(_rule("main_material", "main_material"),
                                       _rule("color_name", "color_name")))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "attribute_value_type_mismatch" in _codes(report)

    def test_chinese_attribute_value_blocked(self) -> None:
        doc = _model_doc(attributes={
            "main_material": {"value": "羊毛"},
            "color_name": {"value": "Azul"},
        })
        request = _request(doc, rules=(_rule("main_material", "main_material"),
                                       _rule("color_name", "color_name")))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "attribute_value_invalid" in _codes(report)

    def test_unknown_enum_code_blocked(self) -> None:
        definition = _definition(fields=_base_fields() + (
            _field("tela", FieldType.ENUM,
                   EnumConstraint((EnumOptionDefinition("lana", "Lana"),)),
                   _product_scope()),
        ))
        doc = _model_doc(attributes={
            "main_material": {"value": "lana"},
            "color_name": {"value": "Azul"},
            "tela": {"value": "seda"},
        })
        request = _request(doc, definition=definition,
                           rules=(_rule("main_material", "main_material"),
                                  _rule("color_name", "color_name"),
                                  _rule("tela", "tela")))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "enum_code_unmapped" in _codes(report)

    def test_unit_not_matching_definition_blocked(self) -> None:
        definition = _definition(fields=_base_fields() + (
            _field("largo_cm", FieldType.MEASUREMENT,
                   MeasurementConstraint("cm", ["cm"]), _product_scope()),
        ))
        doc = _model_doc(attributes={
            "main_material": {"value": "lana"},
            "color_name": {"value": "Azul"},
            "largo_cm": {"value": "180"},
        })
        request = _request(doc, definition=definition,
                           rules=(_rule("main_material", "main_material"),
                                  _rule("color_name", "color_name"),
                                  _rule("largo_cm", "largo_cm", unit_code="inch")))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "field_unit_mismatch" in _codes(report)

    def test_bad_decimal_and_range_source_blocked(self) -> None:
        definition = _definition(fields=_base_fields() + (
            _field("peso_kg", FieldType.DECIMAL, DecimalConstraint(), _product_scope()),
            _field("rango_cm", FieldType.RANGE, RangeConstraint("cm", ["cm"]),
                   _product_scope()),
        ))
        doc = _model_doc(attributes={
            "main_material": {"value": "lana"},
            "color_name": {"value": "Azul"},
            "peso_kg": {"value": "abc"},
            "rango_cm": {"value": {"minimum": "150", "maximum": "100"}},
        })
        request = _request(doc, definition=definition,
                           rules=(_rule("main_material", "main_material"),
                                  _rule("color_name", "color_name"),
                                  _rule("peso_kg", "peso_kg"),
                                  _rule("rango_cm", "rango_cm", unit_code="cm")))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "attribute_value_invalid" in _codes(report)

    def test_supplementary_non_es_text_blocked(self) -> None:
        doc = _model_doc(attributes={
            "main_material": {"value": "lana"},
            "color_name": {"value": "Azul"},
            "nota": {"value": "中文说明"},
        })
        request = _request(
            doc,
            rules=(_rule("main_material", "main_material"),
                   _rule("color_name", "color_name")),
            supplementary=(LegacySupplementaryRule(legacy_key="nota", key="nota",
                                                   name_es="Nota"),),
        )
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "supplementary_value_invalid_text" in _codes(report)

    def test_attribute_rule_missing_in_doc_blocked(self) -> None:
        doc = _model_doc(attributes={
            "main_material": {"value": "lana"},
            "color_name": {"value": "Azul"},
        })
        request = _request(
            doc,
            rules=(_rule("main_material", "main_material"),
                   _rule("color_name", "color_name"),
                   _rule("no_existente", "color_name")),
        )
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "attribute_value_missing" in _codes(report)


# ── BLOCKED：媒体证据 / 绑定 ────────────────────────────────────────────


class TestBlockedMedia:
    def test_asset_path_unmapped_blocked(self) -> None:
        doc = _model_doc()
        doc["media_assets"][0]["source_path"] = "otra/carpeta/a1.png"  # type: ignore[index]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "media_path_unmapped" in _codes(report)

    def test_declared_hash_mismatch_blocked(self) -> None:
        doc = _model_doc()
        doc["media_assets"][0]["sha256"] = _sha256(b"other-content")  # type: ignore[index]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "media_hash_mismatch" in _codes(report)

    def test_declared_hash_bad_format_blocked(self) -> None:
        doc = _model_doc()
        doc["media_assets"][0]["sha256"] = 42  # type: ignore[index]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "media_asset_malformed" in _codes(report)

    def test_duplicate_asset_key_blocked(self) -> None:
        doc = _model_doc()
        assets = doc["media_assets"]  # type: ignore[attr-defined]
        assets.append(dict(assets[0]))
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "media_asset_duplicate_key" in _codes(report)

    def test_unbound_media_asset_blocked(self) -> None:
        doc = _model_doc()
        assets = doc["media_assets"]  # type: ignore[attr-defined]
        assets.append(_variant_asset("a9", "raw/a9.png", "detail", "azul-m"))
        files = dict(_default_media_files())
        files["media/raw/a9.png"] = b"png-a9"
        report = convert_product(_request(doc, media_files=files,
                                           metadata=_media_metadata_for_files(files)))
        assert report.status is ConversionStatus.BLOCKED
        assert "media_unbound_asset" in _codes(report)

    def test_structure_references_unknown_asset_blocked(self) -> None:
        doc = _model_doc()
        # 两个结构块一致地引用未知资产键（doc media_assets 不存在该键）。
        doc["catalog_structure"]["styles"][0]["variants"][0][  # type: ignore[attr-defined]
            "detail_asset_keys"] = ["a2", "a-unknown"]
        doc["catalog_model"]["styles"][0]["colors"][0]["sizes"][0][  # type: ignore[index]
            "detail_asset_keys"] = ["a2", "a-unknown"]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "media_unknown_asset_ref" in _codes(report)

    def test_listing_level_assets_blocked(self) -> None:
        # model 与 compiled 同时声明 listing 级资产（双方一致）→ media 阶段拒绝。
        doc = _model_doc(listing_assets=["a1"])
        doc["catalog_structure"]["listing_level_asset_keys"] = ["a1"]  # type: ignore[attr-defined]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "media_listing_level_asset" in _codes(report)

    def test_multiple_heroes_per_variant_blocked(self) -> None:
        doc = _model_doc()
        # size m 绑定两个**不同** hero 资产 → 单 variant 多主图 blocked。
        doc["catalog_model"]["styles"][0]["colors"][0]["sizes"][0][  # type: ignore[index]
            "hero_asset_keys"] = ["a1", "a2"]
        doc["catalog_structure"]["styles"][0]["variants"][0][  # type: ignore[attr-defined]
            "hero_asset_keys"] = ["a1", "a2"]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "media_hero_multiple" in _codes(report)

    def test_same_role_duplicate_asset_key_blocked(self) -> None:
        # 同一角色（hero）有序列表内重复 asset_key → media_duplicate_binding
        # （不因跨角色/跨 Variant 复用误伤：该复用不受影响）。
        doc = _model_doc()
        doc["catalog_model"]["styles"][0]["colors"][0]["sizes"][0][  # type: ignore[index]
            "hero_asset_keys"] = ["a1", "a1"]
        doc["catalog_structure"]["styles"][0]["variants"][0][  # type: ignore[attr-defined]
            "hero_asset_keys"] = ["a1", "a1"]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "media_duplicate_binding" in _codes(report)
        assert "media_hero_multiple" not in _codes(report)

    def test_duplicate_detail_binding_blocked(self) -> None:
        doc = _model_doc()
        doc["catalog_model"]["styles"][0]["colors"][0]["sizes"][0][  # type: ignore[index]
            "detail_asset_keys"] = ["a2", "a2", "a3"]
        doc["catalog_structure"]["styles"][0]["variants"][0][  # type: ignore[attr-defined]
            "detail_asset_keys"] = ["a2", "a2", "a3"]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "media_duplicate_binding" in _codes(report)

    def test_missing_media_file_for_asset_blocked(self) -> None:
        doc = _model_doc()
        doc["media_assets"][0]["source_path"] = (  # type: ignore[index]
            f"/data/products/{_DOC_KEY}/media/raw/not-there.png")
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "media_path_unmapped" in _codes(report)

    def test_missing_media_metadata_blocked_by_validator(self) -> None:
        request = _request(_model_doc(), metadata=())
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        codes = _codes(report)
        assert any(code.startswith("media_") for code in codes)  # validator 媒体码
        assert all(issue.phase is ConversionIssuePhase.VALIDATION
                   for issue in report.issues)

    def test_unknown_media_evidence_file_blocked(self) -> None:
        files = _default_media_files()
        metadata = _media_metadata_for_files(files)
        fake = MediaMetadataFact(sha256=_sha256(b"not-a-file"), image_format="png",
                                 width=10, height=10)
        request = _request(_model_doc(), metadata=metadata + (fake,))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "media_evidence_unknown_file" in _codes(report)

    def test_hero_missing_blocked_by_validator(self) -> None:
        doc = _model_doc()
        doc["catalog_structure"]["styles"][0]["variants"][0][  # type: ignore[attr-defined]
            "hero_asset_keys"] = []
        doc["catalog_model"]["styles"][0]["colors"][0]["sizes"][0][  # type: ignore[index]
            "hero_asset_keys"] = []
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert any("media_hero" in code for code in _codes(report))


# ── BLOCKED：validator 的字段/维度问题转为受控 issue ────────────────────


class TestBlockedByValidator:
    def test_required_field_missing_becomes_blocked(self) -> None:
        definition = _definition(fields=(
            _field("main_material", FieldType.TEXT, TextConstraint(max_length=200),
                   _product_scope(required=True)),
            _field("color_name", FieldType.TEXT, TextConstraint(max_length=80),
                   _product_scope()),
        ))
        # doc 完全不含 main_material 属性（无规则可覆盖）→ 无声明 → validator issue
        doc = _model_doc(attributes={"color_name": {"value": "Azul"}})
        request = _request(doc, definition=definition,
                           rules=(_rule("color_name", "color_name"),))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "required_value_missing" in _codes(report)

    def test_dimension_not_allowed_by_definition_blocked(self) -> None:
        definition = _definition(
            color_usage=DimensionUsage.NOT_USED,
            size_usage=DimensionUsage.NOT_USED,
        )
        request = _request(_model_doc(), definition=definition)
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "dimension_not_allowed" in _codes(report)

    def test_multiple_styles_not_allowed_blocked(self) -> None:
        definition = _definition(multiple_styles=False)
        styles: list[dict[str, object]] = [
            {
                "style_key": "style-1", "style_label": "Estilo A",
                "colors": [{
                    "color_key": "azul", "color_label": "Azul",
                    "hero_asset_keys": [], "detail_asset_keys": [],
                    "sizes": [_size("m", "M", "azul-m", "Azul", ["a1"], ["a2"])],
                }],
            },
            {
                "style_key": "style-2", "style_label": "Estilo B",
                "colors": [{
                    "color_key": "rojo", "color_label": "Rojo",
                    "hero_asset_keys": [], "detail_asset_keys": [],
                    "sizes": [_size("m", "M", "rojo-m", "Rojo", ["a4"], ["a5"])],
                }],
            },
        ]
        files = {
            "media/raw/a1.png": b"p-a1", "media/raw/a2.png": b"p-a2",
            "media/raw/a4.png": b"p-a4", "media/raw/a5.png": b"p-a5",
        }
        assets = [
            _variant_asset("a1", "raw/a1.png", "hero", "azul-m"),
            _variant_asset("a2", "raw/a2.png", "detail", "azul-m"),
            _variant_asset("a4", "raw/a4.png", "hero", "rojo-m"),
            _variant_asset("a5", "raw/a5.png", "detail", "rojo-m"),
        ]
        doc = _model_doc()
        doc["media_assets"] = assets
        doc["catalog_model"] = {
            "schema_version": "2", "category_key": "chal", "product_key": _DOC_KEY,
            "listing_assets": {"hero_asset_keys": [], "detail_asset_keys": []},
            "styles": styles,
        }
        doc["catalog_structure"] = {
            "schema_version": "1", "category_key": "chal", "product_key": _DOC_KEY,
            "styles": [
                {"style_key": "style-1", "style_label": "Estilo A",
                 "variants": [
                     {"variant_key": "azul-m", "variant_dimensions": {"color": "Azul", "size": "M"},
                      "hero_asset_keys": ["a1"], "detail_asset_keys": ["a2"]},
                 ]},
                {"style_key": "style-2", "style_label": "Estilo B",
                 "variants": [
                     {"variant_key": "rojo-m", "variant_dimensions": {"color": "Rojo", "size": "M"},
                      "hero_asset_keys": ["a4"], "detail_asset_keys": ["a5"]},
                 ]},
            ],
            "listing_level_asset_keys": [],
        }
        request = _request(
            doc, definition=definition, media_files=files,
            dims=_dim(
                ("Azul", DimensionKey.COLOR, "azul", "AZU"),
                ("Rojo", DimensionKey.COLOR, "rojo", "ROJ"),
                ("M", DimensionKey.SIZE, "m", "M"),
            ),
            style_codes=_style_codes(("style-1", "EST"), ("style-2", "EST2")),
            metadata=_media_metadata_for_files(files),
        )
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "multiple_styles_not_allowed" in _codes(report)


# ── 确定性 / 安全（issue 绝不携带输入正文） ─────────────────────────────


class TestDeterminismAndNoLeak:
    def test_repeated_calls_identical_issue_sequence(self) -> None:
        doc = _model_doc(status="on_hold")
        request = _request(doc)
        first = convert_product(request)
        second = convert_product(request)
        assert first == second
        assert [i.code for i in first.issues] == [i.code for i in second.issues]

    def test_issues_never_echo_source_values_or_paths(self) -> None:
        # 让多个错误同时出现，并在正文中放入“秘密”标记与路径标记
        doc = _model_doc(name_es="秘密名称TOP")
        doc["status"] = "on_hold"
        doc["media_assets"][0]["source_path"] = "sneaky/path/secret.png"
        doc["attributes"]["secret_attr"] = {"value": "SECRET-TOKEN-123"}
        request = _request(doc)
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert report.issues
        public = json.dumps([issue.to_jsonable() for issue in report.issues])
        for marker in ("秘密名称TOP", "on_hold", "sneaky", "secret.png",
                       "SECRET-TOKEN-123", "secret_attr", "azul", "lana"):
            assert marker not in public
        # blocked 报告不携带 product/media/sku
        assert report.product is None and report.media_plan is None
        assert report.sku_request is None


# ── 验收修复回归（repair round） ────────────────────────────────────────


class TestReportInvariantsAndOutputDtoImmutability:
    """验收 2/3：READY 必须 product/media_plan/sku_request 全非 None 且 exact type；
    BLOCKED 三者全 None；公开输出 DTO 构造即校验、深度不可变。"""

    @staticmethod
    def _good_report() -> ProductConversionReport:
        return convert_product(_request(_model_doc()))

    def test_partial_ready_rejected(self) -> None:
        good = self._good_report()
        kwargs = {"product_key": _DOC_KEY, "status": ConversionStatus.READY,
                  "issues": ()}
        with pytest.raises(InvalidArgumentError):
            ProductConversionReport(**kwargs, product=good.product)
        with pytest.raises(InvalidArgumentError):
            ProductConversionReport(**kwargs, media_plan=good.media_plan)
        with pytest.raises(InvalidArgumentError):
            ProductConversionReport(**kwargs, sku_request=good.sku_request)

    def test_ready_rejects_wrong_plan_types(self) -> None:
        good = self._good_report()
        kwargs = {"product_key": _DOC_KEY, "status": ConversionStatus.READY,
                  "issues": ()}
        with pytest.raises(InvalidArgumentError):
            ProductConversionReport(**kwargs, product=object())  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            ProductConversionReport(**kwargs, media_plan=object())  # type: ignore[arg-type]
        with pytest.raises(InvalidArgumentError):
            ProductConversionReport(**kwargs, sku_request=object())  # type: ignore[arg-type]

    def test_blocked_rejects_any_plan(self) -> None:
        good = self._good_report()
        issue = ConversionIssue(code="product_name_missing",
                                phase=ConversionIssuePhase.PRODUCT, field="name")
        kwargs = {"product_key": _DOC_KEY, "status": ConversionStatus.BLOCKED,
                  "issues": (issue,)}
        with pytest.raises(InvalidArgumentError):
            ProductConversionReport(**kwargs, product=good.product)
        with pytest.raises(InvalidArgumentError):
            ProductConversionReport(**kwargs, media_plan=good.media_plan)
        with pytest.raises(InvalidArgumentError):
            ProductConversionReport(**kwargs, sku_request=good.sku_request)

    def test_variant_binding_coerces_lists_and_is_deep_immutable(self) -> None:
        hero = ["a1"]
        detail = ["a2", "a3"]
        binding = VariantMediaBinding(variant_key="azul m", hero_asset_keys=hero,
                                      detail_asset_keys=detail)
        hero.append("a4")
        detail.append("a5")
        assert binding.hero_asset_keys == ("a1",)
        assert binding.detail_asset_keys == ("a2", "a3")
        assert type(binding.hero_asset_keys) is tuple
        with pytest.raises(FrozenInstanceError):
            binding.variant_key = "other"  # type: ignore[misc]
        with pytest.raises(InvalidArgumentError):
            VariantMediaBinding("azul-m", "a1", ())  # str 不是 key 序列
        with pytest.raises(InvalidArgumentError):
            VariantMediaBinding("azul-m", ["a/1"], ())  # 路径分隔符
        with pytest.raises(InvalidArgumentError):
            VariantMediaBinding("", ["a1"], ())  # 空 key
        with pytest.raises(InvalidArgumentError):
            VariantMediaBinding("azul-m", ["a1"], ["a2", 3])  # 类型错

    def test_media_plan_coerces_sorts_and_rejects_duplicates(self) -> None:
        plan = MediaConversionPlan(
            assets=[LegacyAssetMedia("b", "media/raw/b.png", _sha256(b"b")),
                    LegacyAssetMedia("a", "media/raw/a.png", _sha256(b"a"))],
            variant_bindings=[VariantMediaBinding("azul-m", ["a"], ["b"])],
        )
        assert [asset.asset_key for asset in plan.assets] == ["a", "b"]
        duplicate_assets = [
            LegacyAssetMedia("a", "media/raw/a.png", _sha256(b"a")),
            LegacyAssetMedia("a", "media/raw/a2.png", _sha256(b"a2")),
        ]
        with pytest.raises(InvalidArgumentError):
            MediaConversionPlan(assets=duplicate_assets, variant_bindings=[])
        duplicate_bindings = [
            VariantMediaBinding("azul-m", [], []),
            VariantMediaBinding("azul-m", [], []),
        ]
        with pytest.raises(InvalidArgumentError):
            MediaConversionPlan(assets=[], variant_bindings=duplicate_bindings)
        with pytest.raises(InvalidArgumentError):
            MediaConversionPlan(assets=["not-an-asset"], variant_bindings=[])  # type: ignore[list-item]
        # 传入 list 不被保留（防御复制）
        assets = [LegacyAssetMedia("a", "media/raw/a.png", _sha256(b"a"))]
        plan = MediaConversionPlan(
            assets=assets,
            variant_bindings=[VariantMediaBinding("azul-m", ["a"], [])])
        assets.append(LegacyAssetMedia("b", "media/raw/b.png", _sha256(b"b")))
        assert [asset.asset_key for asset in plan.assets] == ["a"]

    def test_media_plan_rejects_internal_inconsistency(self) -> None:
        asset_a = LegacyAssetMedia("a", "media/raw/a.png", _sha256(b"a"))
        asset_b = LegacyAssetMedia("b", "media/raw/b.png", _sha256(b"b"))
        # 绑定引用了计划外的 asset_key → 拒绝
        with pytest.raises(InvalidArgumentError):
            MediaConversionPlan(
                assets=[asset_a],
                variant_bindings=[VariantMediaBinding("azul-m", ["a"], ["zzz"])])
        # 计划内的 asset 未被任何 binding 引用（复用合法但必须 ≥1 次）→ 拒绝
        with pytest.raises(InvalidArgumentError):
            MediaConversionPlan(
                assets=[asset_a, asset_b],
                variant_bindings=[VariantMediaBinding("azul-m", ["a"], [])])
        # 同一角色列表重复 asset_key → 拒绝（跨 Variant/角色复用仍合法）
        with pytest.raises(InvalidArgumentError):
            VariantMediaBinding("azul-m", ["a", "a"], [])
        with pytest.raises(InvalidArgumentError):
            VariantMediaBinding("azul-m", [], ["b", "b"])
        # 跨角色（hero + detail）与跨 Variant（两个 binding）同 key 合法
        plan = MediaConversionPlan(
            assets=[asset_a, asset_b],
            variant_bindings=[
                VariantMediaBinding("azul-m", ["a"], ["b"]),
                VariantMediaBinding("azul-l", ["a"], ["b"]),
            ],
        )
        assert len(plan.assets) == 2

    def test_ready_report_rejects_cross_inconsistency(self) -> None:
        good = convert_product(_request(_model_doc()))
        assert good.product is not None and good.media_plan is not None
        assert good.sku_request is not None
        base = {"issues": (), "status": ConversionStatus.READY}
        # report.product_key 与 product/sku 不一致 → 拒绝
        with pytest.raises(InvalidArgumentError):
            ProductConversionReport(
                product_key="other-key", product=good.product,
                media_plan=good.media_plan, sku_request=good.sku_request, **base)
        # media bindings 覆盖不完整（缺 azul-l；a1/a2/a3 仍被 azul-m 引用）→ 拒绝
        partial_plan = MediaConversionPlan(
            assets=good.media_plan.assets,
            variant_bindings=[
                binding for binding in good.media_plan.variant_bindings
                if binding.variant_key == "azul-m"
            ])
        with pytest.raises(InvalidArgumentError):
            ProductConversionReport(
                product_key=good.product_key, product=good.product,
                media_plan=partial_plan, sku_request=good.sku_request, **base)
        # detail 绑定 sha 顺序与 product.detail_media_refs 不一致 → 拒绝
        mismatch_bindings = []
        for binding in good.media_plan.variant_bindings:
            if binding.variant_key == "azul-m":
                mismatch_bindings.append(VariantMediaBinding(
                    "azul-m", list(binding.hero_asset_keys),
                    list(reversed(binding.detail_asset_keys))))
            else:
                mismatch_bindings.append(binding)
        reordered_plan = MediaConversionPlan(
            assets=good.media_plan.assets,
            variant_bindings=mismatch_bindings)
        with pytest.raises(InvalidArgumentError):
            ProductConversionReport(
                product_key=good.product_key, product=good.product,
                media_plan=reordered_plan, sku_request=good.sku_request, **base)

    def test_legacy_asset_media_scalars_validated(self) -> None:
        with pytest.raises(InvalidArgumentError):
            LegacyAssetMedia("a/x", "media/raw/a.png", _sha256(b"a"))
        with pytest.raises(InvalidArgumentError):
            LegacyAssetMedia("a", "raw/a.png", _sha256(b"a"))  # 不在 media/ 内
        with pytest.raises(InvalidArgumentError):
            LegacyAssetMedia("a", "media/../x.png", _sha256(b"a"))
        with pytest.raises(InvalidArgumentError):
            LegacyAssetMedia("a", "media/raw/a.png", "not-a-sha")
        with pytest.raises(InvalidArgumentError):
            LegacyAssetMedia("", "media/raw/a.png", _sha256(b"a"))

    def test_conversion_request_media_metadata_duplicate_sha_rejected(self) -> None:
        base = _request(_model_doc())
        facts = _media_metadata_for_files(_default_media_files())
        duplicated = (facts[0], facts[1], facts[1])
        reversed_dup = tuple(reversed(duplicated))
        for metadata in (duplicated, reversed_dup):
            with pytest.raises(InvalidArgumentError):
                _request(_model_doc(), metadata=metadata)


class TestSkuCodeConflictBlocked:
    """验收 9：命名 Style 的 style_code 冲突、同维度 code 映射不同 fact → blocked。"""

    def test_style_code_conflict_between_named_styles_blocked(self) -> None:
        request = _two_style_request(
            style_codes=_style_codes(("style-1", "EST"), ("style-2", "EST")))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "style_code_conflict" in _codes(report)

    def test_dimension_code_mapping_different_facts_blocked(self) -> None:
        doc = _model_doc()
        # 第二个尺寸改挂不同颜色 label，映射与 azul 同 code AZU 但 fact 不同。
        model_size = doc["catalog_model"]["styles"][0]["colors"][0]["sizes"][1]
        model_size["axes"] = {"color": "Azul Claro", "size": "L"}
        doc["catalog_structure"]["styles"][0]["variants"][1][  # type: ignore[attr-defined]
            "variant_dimensions"] = {"color": "Azul Claro", "size": "L"}
        request = _request(doc, dims=_dim(
            ("Azul", DimensionKey.COLOR, "azul", "AZU"),
            ("Azul Claro", DimensionKey.COLOR, "azul claro", "AZU"),
            ("M", DimensionKey.SIZE, "m", "M"),
            ("L", DimensionKey.SIZE, "l", "L"),
        ))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "dimension_code_conflict" in _codes(report)

    def test_unused_synonym_mapping_with_same_code_fact_is_not_conflict(self) -> None:
        # 冲突检查只看本商品实际使用的维度映射：未使用 label 的映射（同 fact 同
        # code 的同义条目）不触发 dimension_code_conflict。
        doc = _model_doc()
        request = _request(doc, dims=_dim(
            ("Azul", DimensionKey.COLOR, "azul", "AZU"),
            ("Azul Oscuro", DimensionKey.COLOR, "azul", "AZU"),  # 未在 doc 使用
            ("M", DimensionKey.SIZE, "m", "M"),
            ("L", DimensionKey.SIZE, "l", "L"),
        ))
        report = convert_product(request)
        assert report.status is ConversionStatus.READY, report.issues
        assert "dimension_code_conflict" not in _codes(report)


class TestSnapshotMediaFileCoverage:
    """验收 5：snapshot 每个媒体相对路径必须被且仅被 media_assets 映射。"""

    def test_extra_snapshot_file_without_asset_blocked(self) -> None:
        files = dict(_default_media_files())
        files["media/raw/extra.png"] = b"png-extra"
        request = _request(_model_doc(), media_files=files,
                           metadata=_media_metadata_for_files(files))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "media_snapshot_file_unbound" in _codes(report)

    def test_same_path_mapped_by_two_assets_blocked(self) -> None:
        doc = _model_doc()
        assets = doc["media_assets"]  # type: ignore[attr-defined]
        # 第二个不同 key 指向同一文件路径 → 同路径被多条目映射 → blocked。
        twin = dict(assets[2])
        twin["asset_key"] = "a3b"
        assets.append(twin)
        files = dict(_default_media_files())
        request = _request(doc, media_files=files,
                           metadata=_media_metadata_for_files(files))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "media_snapshot_file_duplicate" in _codes(report)

    def test_same_sha_different_relative_files_both_bound_ready(self) -> None:
        # b1.png 与 a2.png 内容相同（同 sha），但路径不同；各自被独立资产绑定。
        doc = _model_doc()
        model_sizes = doc["catalog_model"]["styles"][0]["colors"][0]["sizes"]
        model_sizes[0]["detail_asset_keys"] = ["a2"]
        model_sizes[1]["detail_asset_keys"] = ["b1"]
        model_sizes[1]["hero_asset_keys"] = ["a1"]
        structure_variants = doc["catalog_structure"]["styles"][0]["variants"]
        structure_variants[0]["detail_asset_keys"] = ["a2"]
        structure_variants[1]["detail_asset_keys"] = ["b1"]
        structure_variants[1]["hero_asset_keys"] = ["a1"]
        assets = doc["media_assets"]  # type: ignore[attr-defined]
        assets[2]["asset_key"] = "b1"
        assets[2]["source_path"] = f"/data/products/{_DOC_KEY}/media/raw/b1.png"
        files = {
            "media/raw/a1.png": b"png-a1",
            "media/raw/a2.png": b"png-X",
            "media/raw/b1.png": b"png-X",
        }
        # 内容寻址元数据按 sha 唯一：两个真实文件同 sha 共享同一条元数据事实。
        unique_shas = sorted({_sha256(data) for data in files.values()})
        metadata = tuple(
            MediaMetadataFact(sha256=sha, image_format="png",
                              width=1200, height=1600)
            for sha in unique_shas
        )
        request = _request(doc, media_files=files, metadata=metadata)
        report = convert_product(request)
        assert report.status is ConversionStatus.READY, report.issues
        media = report.media_plan
        assert media is not None
        by_path = {asset.relative_path: asset for asset in media.assets}
        assert by_path["media/raw/a2.png"].sha256 == _sha256(b"png-X")
        assert by_path["media/raw/b1.png"].sha256 == _sha256(b"png-X")
        assert len(media.assets) == 3


class TestHeroDetailSameContentReuse:
    """验收 6：同 Variant 同 sha 同时为 hero/detail 是合法复用；计划原样保留两
    个角色，ProductMediaEvidence.images 按 (variant_id, sha) 去重。"""

    def test_hero_also_detail_same_sha_is_ready_and_deduplicated(self) -> None:
        doc = _model_doc()
        # azul-m 的 hero 与详情第一张都用 a1（内容复用）。
        model_size = doc["catalog_model"]["styles"][0]["colors"][0]["sizes"][0]
        model_size["detail_asset_keys"] = ["a1", "a2", "a3"]
        structure_variant = doc["catalog_structure"]["styles"][0]["variants"][0]
        structure_variant["detail_asset_keys"] = ["a1", "a2", "a3"]
        request = _request(doc)
        report = convert_product(request)
        assert report.status is ConversionStatus.READY, report.issues
        product = report.product
        assert product is not None
        variant_m = product.styles[0].variants[0]
        hero_sha = _sha256(b"png-a1")
        assert [ref.sha256 for ref in variant_m.detail_media_refs] == [
            hero_sha, _sha256(b"png-a2"), _sha256(b"png-a3")]
        media = report.media_plan
        assert media is not None
        binding = {b.variant_key: b for b in media.variant_bindings}["azul-m"]
        assert binding.hero_asset_keys == ("a1",)
        assert binding.detail_asset_keys == ("a1", "a2", "a3")
        # READY 即证明 Validator 未误报 duplicate evidence（(variant_id, sha) 去重后
        # 每对只出现一次）。


class TestDefaultStyleKeyTranslationExplicit:
    """验收 7：V2 style_key DEFAULT 与 SKU basis style_key default 是显式键翻译，
    两者不是同一标识；Product 的 style_key 不被改写。"""

    def test_explicit_translation_constants_are_distinct(self) -> None:
        from core.v2 import DEFAULT_KEY as core_default_style_key
        assert core_default_style_key == "DEFAULT"
        assert DEFAULT_STYLE_KEY == "default"
        assert core_default_style_key != DEFAULT_STYLE_KEY
        # 转换模块把 V2 隐藏默认 Style key DEFAULT 显式译为 SKU basis 键 default。
        assert conversion_module.derive_product_id  # import 面存在（防 lint 误删）
        assert conversion_module.CONVERSION_SCHEMA_VERSION == 1

    def test_product_key_never_rewritten_by_translation(self) -> None:
        doc = _model_doc(status="archived")
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.READY, report.issues
        product = report.product
        assert product is not None
        sku = report.sku_request
        assert sku is not None
        # 命名 Style 走命名分支：Product style_key == basis style_key（同标识）。
        assert product.styles[0].style_key == "style-1"
        assert sku.variants[0].basis.style_key == "style-1"
        # DEFAULT 仅出现在无显式结构的隐藏默认商品（Product 保留 DEFAULT）。
        plain: dict[str, object] = {
            "product_key": _DOC_KEY,
            "version": 1,
            "status": "archived",
            "product_type": "chal",
            "localized_texts": {"title": {"es-CL": "Chal", "zh-CN": "x"}},
            "attributes": {},
            "variants": [],
            "media_assets": [],
        }
        report = convert_product(_request(plain, media_files={}))
        assert report.status is ConversionStatus.READY, report.issues
        product = report.product
        assert product is not None
        assert product.styles[0].style_key == "DEFAULT"
        basis = report.sku_request.variants[0].basis
        assert basis.style_key == DEFAULT_STYLE_KEY
        assert product.styles[0].style_key != basis.style_key


class TestCatalogModelColorLabelCompatRule:
    """Codex 补充：color_label 仅在缺失时才允许回退到合法 color_key；字段存在但
    非 str/空值 → structure_malformed（不做静默修复）。"""

    def test_missing_color_label_falls_back_to_valid_color_key(self) -> None:
        doc = _model_doc()
        color = doc["catalog_model"]["styles"][0]["colors"][0]
        del color["color_label"]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.READY, report.issues

    def test_missing_color_label_with_bad_color_key_blocked(self) -> None:
        doc = _model_doc()
        color = doc["catalog_model"]["styles"][0]["colors"][0]
        del color["color_label"]
        color["color_key"] = ""
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_malformed" in _codes(report)

    def test_color_label_wrong_type_blocked_no_silent_fallback(self) -> None:
        doc = _model_doc()
        doc["catalog_model"]["styles"][0]["colors"][0]["color_label"] = 7
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_malformed" in _codes(report)

    def test_color_label_empty_string_blocked_no_silent_fallback(self) -> None:
        doc = _model_doc()
        doc["catalog_model"]["styles"][0]["colors"][0]["color_label"] = ""
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_malformed" in _codes(report)

    def test_color_label_null_value_blocked_no_silent_fallback(self) -> None:
        doc = _model_doc()
        doc["catalog_model"]["styles"][0]["colors"][0]["color_label"] = None
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "structure_malformed" in _codes(report)


class TestCrossVariantCrossRoleMediaReuse:
    """Codex 补充：同一内容跨 Variant 复用与同 Variant hero/detail 角色复用是已
    确认需求——整体不 blocked；只拒绝同角色列表内重复 asset_key。"""

    def test_same_asset_reused_as_hero_and_detail_across_variants_ready(self) -> None:
        doc = _model_doc()
        model_sizes = doc["catalog_model"]["styles"][0]["colors"][0]["sizes"]
        model_sizes[0]["hero_asset_keys"] = ["a1"]
        model_sizes[0]["detail_asset_keys"] = ["a1", "a2"]
        model_sizes[1]["hero_asset_keys"] = ["a1"]
        model_sizes[1]["detail_asset_keys"] = ["a1", "a3"]
        structure_variants = doc["catalog_structure"]["styles"][0]["variants"]
        structure_variants[0]["hero_asset_keys"] = ["a1"]
        structure_variants[0]["detail_asset_keys"] = ["a1", "a2"]
        structure_variants[1]["hero_asset_keys"] = ["a1"]
        structure_variants[1]["detail_asset_keys"] = ["a1", "a3"]
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.READY, report.issues
        product = report.product
        assert product is not None
        # a1 同时是两 Variant 的 hero 与两 Variant 的 detail（跨角色+跨 Variant）。
        style = product.styles[0]
        assert [v.detail_media_refs[0].sha256 for v in style.variants] == [
            _sha256(b"png-a1"), _sha256(b"png-a1")]
        media = report.media_plan
        assert media is not None
        bindings = {b.variant_key: b for b in media.variant_bindings}
        assert bindings["azul-m"].hero_asset_keys == ("a1",)
        assert bindings["azul-m"].detail_asset_keys == ("a1", "a2")
        assert bindings["azul-l"].detail_asset_keys == ("a1", "a3")
        # 资产→文件映射仍一一对应（复用发生在绑定层，不在文件映射层）。
        assert [a.asset_key for a in media.assets] == ["a1", "a2", "a3"]


class TestInvalidDimensionFactBlockedDeterministic:
    """Codex 三审：坏 fact 无法通过 core.v2 维度规范化时，convert_product 必须
    确定性返回 blocked（dimension_fact_invalid），绝不抛未处理 core 领域异常，
    也不泄露 fact 值。DTO 构造期保持宽松事实文本。"""

    @staticmethod
    def _blocked_with_fact(fact: str) -> ProductConversionReport:
        doc = _model_doc()
        request = _request(doc, dims=_dim(
            ("Azul", DimensionKey.COLOR, fact, "AZU"),
            ("M", DimensionKey.SIZE, "m", "M"),
            ("L", DimensionKey.SIZE, "l", "L"),
        ))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert report.product is None
        return report

    def test_fact_with_path_separator_blocked(self) -> None:
        report = self._blocked_with_fact("azul/claro")
        assert "dimension_fact_invalid" in _codes(report)
        assert "azul/claro" not in json.dumps(
            [issue.to_jsonable() for issue in report.issues])

    def test_fact_with_backslash_blocked(self) -> None:
        report = self._blocked_with_fact("rojo\\claro")
        assert "dimension_fact_invalid" in _codes(report)

    def test_fact_with_illegal_non_control_chars_blocked(self) -> None:
        report = self._blocked_with_fact("rojo@claro")
        assert "dimension_fact_invalid" in _codes(report)
        assert "rojo@claro" not in json.dumps(
            [issue.to_jsonable() for issue in report.issues])

    def test_fact_with_chinese_blocked_without_leak(self) -> None:
        report = self._blocked_with_fact("红色")
        assert "dimension_fact_invalid" in _codes(report)
        public = json.dumps([issue.to_jsonable() for issue in report.issues])
        assert "红色" not in public
        # ensure_ascii 转义形态也不得出现（值从未进入公开结构）
        assert "\\u7ea2" not in public

    def test_fact_too_long_blocked(self) -> None:
        # >64 字符的规范化维度 token 超出 core.v2 边界 → blocked。
        report = self._blocked_with_fact("a" * 80)
        assert "dimension_fact_invalid" in _codes(report)

    def test_reversed_mapping_order_and_repeat_are_deterministic(self) -> None:
        doc = _model_doc()
        forward = (
            ("Azul", DimensionKey.COLOR, "azul/bad", "AZU"),
            ("M", DimensionKey.SIZE, "m", "M"),
            ("L", DimensionKey.SIZE, "l", "L"),
        )
        request_a = _request(doc, dims=_dim(*forward))
        request_b = _request(doc, dims=_dim(*reversed(forward)))
        first = convert_product(request_a)
        second = convert_product(request_a)
        reversed_report = convert_product(request_b)
        assert first == second  # 重复调用一致
        assert first == reversed_report  # 反转输入 → 同一 blocked 与 issue 顺序
        assert _codes(first) == ["dimension_fact_invalid"]


class TestVariantKeyWhitespacePrecision:
    """Codex 四审：legacy variant_key 允许内部空格与逻辑分隔符并原样进入 Product 与
    SkuVariantRequest；首尾空白因下游 strip 会静默改键 → 本转换器 fail-closed 拒绝
    （variant_key_invalid，不 trim 后接受）。"""

    @staticmethod
    def _set_variant_key(doc: dict[str, object], key: str) -> None:
        model_size = doc["catalog_model"]["styles"][0]["colors"][0]["sizes"][0]
        model_size["variant_key"] = key
        doc["catalog_structure"]["styles"][0]["variants"][0][  # type: ignore[attr-defined]
            "variant_key"] = key

    def test_internal_space_and_logical_separators_ready_preserved(self) -> None:
        doc = _model_doc()
        self._set_variant_key(doc, "Verde [ 300 ]")
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.READY, report.issues
        product = report.product
        assert product is not None
        keys = [v.variant_key for v in product.styles[0].variants]
        assert keys == ["Verde [ 300 ]", "azul-l"]
        assert all(v.legacy_key is True for v in product.styles[0].variants)
        sku = report.sku_request
        assert sku is not None
        sku_keys = [v.variant_key for v in sku.variants]
        assert sku_keys == keys  # 原样进入请求，无 trim/改写

    def test_leading_whitespace_blocked_not_trimmed(self) -> None:
        doc = _model_doc()
        self._set_variant_key(doc, " azul-m")
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "variant_key_invalid" in _codes(report)
        assert report.product is None and report.sku_request is None

    def test_trailing_whitespace_blocked_not_trimmed(self) -> None:
        doc = _model_doc()
        self._set_variant_key(doc, "azul-m ")
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED
        assert "variant_key_invalid" in _codes(report)

    def test_control_whitespace_only_and_overlong_still_blocked(self) -> None:
        for bad in ("azul\x01m", "   ", "x" * 201):
            doc = _model_doc()
            self._set_variant_key(doc, bad)
            report = convert_product(_request(doc))
            assert report.status is ConversionStatus.BLOCKED
            assert "variant_key_invalid" in _codes(report)
        doc = _model_doc()
        self._set_variant_key(doc, "")
        report = convert_product(_request(doc))
        assert report.status is ConversionStatus.BLOCKED

    def test_output_binding_dto_rejects_edge_whitespace(self) -> None:
        with pytest.raises(InvalidArgumentError):
            VariantMediaBinding(variant_key=" azul-m", hero_asset_keys=[], detail_asset_keys=[])
        with pytest.raises(InvalidArgumentError):
            VariantMediaBinding(variant_key="azul-m ", hero_asset_keys=[], detail_asset_keys=[])
        # 内部空格在输出 DTO 中原样允许。
        binding = VariantMediaBinding(variant_key="Verde [ 300 ]", hero_asset_keys=[], detail_asset_keys=[])
        assert binding.variant_key == "Verde [ 300 ]"


class TestFinalReviewGates:
    """Codex 终审：1) READY 交叉一致性；3) 超长 product_key（201-255）与带首尾
    空白 basename 在转换 gate 稳定 blocked，绝不抛未处理 core 异常、不回显。"""

    def test_overlong_product_key_blocked_without_crash(self) -> None:
        long_key = "k" * 201  # S2-04A safe（≤255）但超出 core.v2 上限 200
        doc = _model_doc(product_key=long_key)
        report = convert_product(_request(doc, snapshot_product_key=long_key))
        assert report.status is ConversionStatus.BLOCKED
        assert "product_key_invalid" in _codes(report)
        assert report.product is None and report.sku_request is None
        public = json.dumps([issue.to_jsonable() for issue in report.issues])
        assert long_key not in public

    @staticmethod
    def _basename_blocked_doc(filename: str) -> tuple[dict[str, object],
                                                       dict[str, bytes]]:
        doc = _model_doc()
        doc["media_assets"][2]["source_path"] = (  # type: ignore[index]
            f"media/raw/{filename}")
        files = dict(_default_media_files())
        del files["media/raw/a3.png"]
        files[f"media/raw/{filename}"] = b"png-a3"
        return doc, files

    def test_leading_whitespace_basename_blocked_without_crash(self) -> None:
        filename = " a3.png"
        doc, files = self._basename_blocked_doc(filename)
        request = _request(doc, media_files=files,
                           metadata=_media_metadata_for_files(files))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "media_filename_invalid" in _codes(report)
        assert report.product is None
        public = json.dumps([issue.to_jsonable() for issue in report.issues])
        assert filename not in public

    def test_trailing_whitespace_basename_blocked_without_crash(self) -> None:
        filename = "a3.png "
        doc, files = self._basename_blocked_doc(filename)
        request = _request(doc, media_files=files,
                           metadata=_media_metadata_for_files(files))
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "media_filename_invalid" in _codes(report)


class TestCanonicalDimensionCodeConflicts:
    """Codex 终审 2：dimension_code_conflict 基于 canonical fact（VariantDims 归一
    后的 dims.color/dims.size）；原文不同但归一相同同 code 允许。"""

    @staticmethod
    def _style2_label_doc(label: str) -> tuple[dict[str, object], dict[str, bytes]]:
        doc, files = _two_style_doc()
        # model 与 structure 双结构必须一致地改用新 color label。
        doc["catalog_model"]["styles"][1]["colors"][0]["color_label"] = label
        doc["catalog_model"]["styles"][1]["colors"][0]["sizes"][0][
            "axes"] = {"color": label, "size": "M"}
        doc["catalog_structure"]["styles"][1]["variants"][0][  # type: ignore[attr-defined]
            "variant_dimensions"] = {"color": label, "size": "M"}
        return doc, files

    def test_same_canonical_fact_different_raw_text_same_code_allowed(self) -> None:
        # “Azul”（fact azul）与 “AZUL”（fact Azul）归一后同为 canonical “azul”，
        # 同 code AZU → 允许（不同 style，身份不冲突）。
        doc, files = self._style2_label_doc("AZUL")
        request = _request(
            doc, media_files=files,
            dims=_dim(
                ("Azul", DimensionKey.COLOR, "azul", "AZU"),
                ("AZUL", DimensionKey.COLOR, "Azul", "AZU"),
                ("M", DimensionKey.SIZE, "m", "M"),
            ),
            style_codes=_style_codes(("style-1", "EST"), ("style-2", "EST2")),
            metadata=_media_metadata_for_files(files),
        )
        report = convert_product(request)
        assert report.status is ConversionStatus.READY, report.issues
        assert "dimension_code_conflict" not in _codes(report)
        product = report.product
        assert product is not None
        assert [v.dimensions.color for style_item in product.styles
                for v in style_item.variants] == ["azul", "azul"]

    def test_different_canonical_fact_same_code_blocked(self) -> None:
        # “AZUL” 映射到 fact “rojo”（canonical rojo）与 style-1 的 canonical azul
        # 共用 code AZU → dimension_code_conflict blocked（基于 canonical 比较）。
        doc, files = self._style2_label_doc("AZUL")
        request = _request(
            doc, media_files=files,
            dims=_dim(
                ("Azul", DimensionKey.COLOR, "azul", "AZU"),
                ("AZUL", DimensionKey.COLOR, "rojo", "AZU"),
                ("M", DimensionKey.SIZE, "m", "M"),
            ),
            style_codes=_style_codes(("style-1", "EST"), ("style-2", "EST2")),
            metadata=_media_metadata_for_files(files),
        )
        report = convert_product(request)
        assert report.status is ConversionStatus.BLOCKED
        assert "dimension_code_conflict" in _codes(report)


class TestReadyVariantLegacyCrossCheck:
    """Codex 终审补：READY 报告除 (variant_id, variant_key) 集合一致外，逐 Variant
    校验 Product Variant.legacy_key 与 SkuVariantRequest.variant_legacy_key 相同；
    篡改单个 variant legacy flag 的直接构造被稳定拒绝（稳定 reason）。"""

    def test_tampered_variant_legacy_flag_rejected(self) -> None:
        good = convert_product(_request(_model_doc()))
        assert good.status is ConversionStatus.READY
        assert good.product is not None and good.sku_request is not None
        sku = good.sku_request
        # 篡改第一个 variant 的 legacy 标记（其余保持不变）
        tampered_variants = tuple(
            replace(item, variant_legacy_key=not item.variant_legacy_key)
            if index == 0 else item
            for index, item in enumerate(sku.variants)
        )
        tampered_sku = replace(sku, variants=tampered_variants)
        with pytest.raises(InvalidArgumentError) as excinfo:
            ProductConversionReport(
                product_key=good.product_key,
                status=ConversionStatus.READY,
                issues=(),
                product=good.product,
                media_plan=good.media_plan,
                sku_request=tampered_sku,
            )
        public = excinfo.value.to_public()
        assert public["code"] == ErrorCode.INVALID_ARGUMENT.value
        assert public["details"]["reason"] == "variant_legacy_mismatch"
        assert public["details"]["field"] == "sku_request"

    def test_all_product_variants_match_request_legacy_flags(self) -> None:
        # 转换产物本身恒一致：Product 全 Variant legacy_key == 请求 variant_legacy_key。
        good = convert_product(_request(_model_doc()))
        assert good.product is not None and good.sku_request is not None
        product_flags = {
            variant.variant_id: variant.legacy_key
            for style_item in good.product.styles
            for variant in style_item.variants
        }
        request_flags = {
            item.variant_id: item.variant_legacy_key
            for item in good.sku_request.variants
        }
        assert product_flags == request_flags
        assert all(flag is True for flag in product_flags.values())
