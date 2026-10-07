"""V2 Intake 通用兼容 Product Type Adapter 定向测试（``application.intake.generic_adapter``）。

范围与边界（对应任务验收标准）：

- ``load_intake_product_types`` 返回 exact ``ProductTypeRegistry``：正式内置定义
  原样保留，历史运行时类目（除已有正式 leggings/shawl）与保留通用入口
  ``ai-unclassified`` 都有可**精确**解析的通用 Definition；每个 key/version/SKU
  品类代码唯一；``derive_intake_adapter_rows`` 对每行都能精确 ``get``。
- 通用 Definition 的字段全部为可选 PRODUCT TEXT 并显式允许 ``UNSET``；维度
  ``optional``；无必填业务字段。
- ``is_generic_product_type`` 只认本模块构造的通用定义（正式定义不误判）。
- ``IntakeProposalValidationAdapter`` 对通用类目缺失事实只产出
  ``generic_missing_facts`` **warning**（不阻断 Apply），全量补齐则无 warning；
  真正未登记类型仍以 ``product_type_not_registered`` 阻断；通用定义未知字段仍
  是 ``unknown_field`` error。
- ``ConfiguredIntakeGenerationResolver`` 对通用 key 精确解析到通用 adapter 版本
  （无 pending 回退）；未配置类型 fail-closed。
- 未来为同一 key 发布正式 Definition 时，通用定义不再追加、正式版本由
  ``derive_intake_adapter_rows`` 自然接管。

测试例外声明：只使用内存 fixture 与合成 Definition；不读取、不修改任何正式
workspace / secrets / state / 媒体 / 网络 / 数据库路径。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from core.product_types import (
    CopyRules,
    DimensionPolicy,
    DimensionUsage,
    FieldType,
    MediaRequirements,
    ProductTypeDefinition,
    ProductTypeRegistry,
    UniquenessPolicy,
    load_builtin_catalog,
)
from core.v2.enums import FieldScope, FieldState

from commerce_ops.application.contracts.errors import ConfigurationError
from commerce_ops.application.intake import (
    AiRunAudit,
    AiRunAuditStatus,
    Confidence,
    DraftStyle,
    DraftVariant,
    IntakeSession,
    IntakeSessionStatus,
    ProposalDraft,
    ProposalField,
)
from commerce_ops.application.intake.category_catalog import (
    INTAKE_CATEGORY_CATALOG,
    IntakeCategoryHint,
)
from commerce_ops.application.intake.contracts import PENDING_PRODUCT_TYPE_KEY
from commerce_ops.application.intake.generic_adapter import (
    GENERIC_ADAPTER_VERSION,
    GENERIC_ADAPTER_VERSION_V1,
    GENERIC_ADAPTER_VERSION_V2,
    GENERIC_ADAPTER_VERSIONS,
    GENERIC_FACT_ALIASES,
    GENERIC_FACT_FIELDS,
    GENERIC_FACT_FIELD_KEYS,
    GENERIC_FACT_GROUPS,
    GENERIC_FACT_PRIMARY_FIELDS,
    GENERIC_MISSING_FACTS_WARNING,
    REASON_GENERIC_CATALOG_INVALID,
    build_generic_definition,
    build_generic_definition_v1,
    build_generic_definition_v2,
    build_intake_product_types,
    generic_product_type_keys,
    is_generic_product_type,
)
from commerce_ops.cli.intake_settings import (
    INTAKE_PRODUCTION_PROMPT,
    derive_intake_adapter_rows,
    load_intake_product_types,
)
from commerce_ops.infrastructure.intake import (
    ConfiguredIntakeGenerationResolver,
    IntakeGenerationSettings,
    IntakeProposalValidationAdapter,
)

UTC = timezone.utc
T0 = datetime(2026, 9, 11, 8, 0, 0, tzinfo=UTC)
T1 = datetime(2026, 9, 11, 8, 1, 0, tzinfo=UTC)

_ENV = {
    "INTAKE_AI_BASE_URL": "https://intake-models.example.invalid/v1",
    "INTAKE_AI_MODEL": "intake-generic-model-01",
    "INTAKE_AI_CREDENTIAL_REF": "ai-intake-generic",
}

_SUMMARY = json.dumps(
    {
        "profile_key": "intake_generic",
        "task_type": "intake_proposal",
        "provider_kind": "openai_compatible",
        "base_url": _ENV["INTAKE_AI_BASE_URL"],
        "model": _ENV["INTAKE_AI_MODEL"],
        "prompt_version": "v1",
        "schema_version": "v1",
        "capabilities": ["text", "vision"],
    },
    sort_keys=True, separators=(",", ":"), ensure_ascii=False,
)


def _canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def _text_doc(value: str) -> dict[str, object]:
    return {"state": "value",
            "value": {"locale": "es-CL", "value": value}}


def _pfield(key: str, doc: object) -> ProposalField:
    text = _canon(doc)
    return ProposalField(
        field_key=key, value_json=text, original_ai_value_json=text,
        label_zh="字段", explanation_zh="说明", confidence=Confidence.HIGH,
        evidence=(), manually_edited=False)


def _proposal(
    *,
    product_type_key: str = "alfombras",
    adapter_version: str = GENERIC_ADAPTER_VERSION,
    product_fields: tuple[ProposalField, ...] = (),
) -> ProposalDraft:
    variant = DraftVariant(
        variant_id="va_1", review_name="Único", fields=(),
        hero_media_ids=("m_aaa",), detail_media_ids=("m_bbb",))
    return ProposalDraft(
        ai_run_id="run_1", product_type_key=product_type_key,
        adapter_version=adapter_version,
        product_key_candidate="alfombra-entrada", name_es="Alfombra de entrada",
        product_fields=product_fields,
        styles=(DraftStyle(style_id="st_1", name_es="Único",
                           variants=(variant,)),),
        unused_media_ids=(), warnings=(), errors=(), generated_at=T1)


def _session(proposal: ProposalDraft) -> IntakeSession:
    audit = AiRunAudit(
        run_id=proposal.ai_run_id, profile_summary=_SUMMARY,
        status=AiRunAuditStatus.SUCCESS, started_at=T0, finished_at=T1)
    return IntakeSession(
        session_id="isn-generic-0001", created_by="bob",
        input_manifest_json=b"{}", status=IntakeSessionStatus.REVIEW, version=1,
        proposal=proposal, proposal_ai_run_audit=audit,
        created_at=T0, updated_at=T1)


# ---------------------------------------------------------------------------
# 1. 运行时目录：正式 + 通用，精确解析且唯一
# ---------------------------------------------------------------------------


def test_generic_product_type_keys_cover_catalog_and_reserved_entry() -> None:
    keys = generic_product_type_keys()
    for hint in INTAKE_CATEGORY_CATALOG:
        assert hint.key in keys
    assert PENDING_PRODUCT_TYPE_KEY in keys


def test_runtime_registry_is_exact_and_covers_generic() -> None:
    builtin = load_builtin_catalog()
    registry = load_intake_product_types()
    assert type(registry) is ProductTypeRegistry
    # 正式内置定义原样保留（内容一致）。
    for key in builtin.type_keys():
        for version in builtin.versions(key):
            assert registry.get(key, version) == builtin.get(key, version)
    # 历史类目（无正式定义者）与通用入口都有精确通用定义。
    generic_keys = tuple(
        hint.key for hint in INTAKE_CATEGORY_CATALOG
        if hint.key not in builtin.type_keys()
    )
    assert generic_keys
    for key in (*generic_keys, PENDING_PRODUCT_TYPE_KEY):
        assert registry.get(key, GENERIC_ADAPTER_VERSION) is not None, key
    for key in builtin.type_keys():
        assert registry.get(key, GENERIC_ADAPTER_VERSION) is None, key
    # 每个 key 恰好一行，可精确解析；SKU 品类代码全局唯一。
    rows = derive_intake_adapter_rows(registry)
    assert tuple(key for key, _ in rows) == tuple(registry.type_keys())
    assert len(rows) == len(set(rows))
    codes = [registry.require(key, version).sku_category_code
             for key, version in rows]
    assert len(codes) == len(set(codes))
    for key, version in rows:
        assert registry.get(key, version) is not None
        assert version == registry.versions(key)[-1]


def test_generic_definitions_are_optional_product_text_allowing_unset() -> None:
    registry = load_intake_product_types()
    # 13 个 canonical 事实（成分与视觉纹理分开）+ 兼容别名。
    assert len(GENERIC_FACT_PRIMARY_FIELDS) == 13
    assert len(GENERIC_FACT_ALIASES) >= 3
    assert len(GENERIC_FACT_FIELDS) == 13 + len(GENERIC_FACT_ALIASES)
    assert len(GENERIC_FACT_FIELD_KEYS) == len(GENERIC_FACT_FIELDS)
    assert len(set(GENERIC_FACT_FIELD_KEYS)) == len(GENERIC_FACT_FIELD_KEYS)
    # canonical key 全部在前，别名不在 canonical 集合内。
    primary = {key for key, *_ in GENERIC_FACT_PRIMARY_FIELDS}
    aliases = {alias for alias, _ in GENERIC_FACT_ALIASES}
    assert primary.isdisjoint(aliases)
    assert all(canonical in primary
               for _alias, canonical in GENERIC_FACT_ALIASES)
    sample = registry.require("alfombras", GENERIC_ADAPTER_VERSION)
    assert is_generic_product_type(sample)
    assert tuple(sorted(f.field_key for f in sample.fields)) \
        == tuple(sorted(GENERIC_FACT_FIELD_KEYS))
    for field in sample.fields:
        assert field.field_type is FieldType.TEXT
        expected_scopes = (
            (FieldScope.PRODUCT,)
            if field.field_key == "categoria"
            else (FieldScope.PRODUCT, FieldScope.STYLE, FieldScope.VARIANT)
        )
        assert tuple(policy.scope for policy in field.scope_policies) == expected_scopes
        for policy in field.scope_policies:
            assert policy.scope in expected_scopes
            assert policy.required is False
            assert FieldState.UNSET in policy.allowed_states
    assert sample.dimension_policy.color is DimensionUsage.OPTIONAL
    assert sample.dimension_policy.size is DimensionUsage.OPTIONAL
    assert sample.uniqueness.multiple_styles_allowed is True
    # 通用保留入口展示名明确为通用适配器，不得再出现“待补适配器”暗示。
    entry = registry.require(PENDING_PRODUCT_TYPE_KEY, GENERIC_ADAPTER_VERSION)
    assert is_generic_product_type(entry)
    assert "genérico" in entry.name_es.value
    assert "adaptador" in entry.name_es.value
    assert "待补" not in entry.name_es.value
    assert "通用" in entry.name_zh
    assert entry.name_zh


def test_generic_versioned_definition_interfaces_preserve_legacy_scopes() -> None:
    kwargs = {
        "product_type_key": "versioned-generic",
        "name_es": "Genérico",
        "name_zh": "通用",
        "sku_category_code": "VGN",
    }
    legacy = build_generic_definition_v1(**kwargs)
    historical = build_generic_definition_v2(**kwargs)
    default = build_generic_definition(**kwargs)
    assert GENERIC_ADAPTER_VERSION_V1 == "0.1.0"
    assert GENERIC_ADAPTER_VERSION_V2 == "0.2.0"
    assert GENERIC_ADAPTER_VERSIONS == frozenset({"0.1.0", "0.2.0", "0.3.0"})
    assert legacy.adapter_version == "0.1.0"
    assert historical.adapter_version == "0.2.0"
    assert default.adapter_version == "0.3.0"
    assert default != historical
    for field in legacy.fields:
        assert tuple(p.scope for p in field.scope_policies) == (FieldScope.PRODUCT,)
    for field in historical.fields:
        expected = (FieldScope.PRODUCT,) if field.field_key == "categoria" else (
            FieldScope.PRODUCT, FieldScope.STYLE, FieldScope.VARIANT)
        assert tuple(p.scope for p in field.scope_policies) == expected


def test_is_generic_product_type_rejects_formal_definitions() -> None:
    registry = load_intake_product_types()
    leggings = registry.require("leggings", "1.0.0")
    assert not is_generic_product_type(leggings)
    assert not is_generic_product_type(object())
    assert not is_generic_product_type(None)
    # 不在通用 key 集合内的 Definition 不是通用定义。
    other = build_generic_definition(
        product_type_key="no-en-catalogo", name_es="Otro", name_zh="其它",
        sku_category_code="OTR")
    assert not is_generic_product_type(other)


def test_build_intake_product_types_rejects_invalid_builtin() -> None:
    with pytest.raises(ConfigurationError) as err:
        build_intake_product_types(object())
    assert err.value.details["reason"] == REASON_GENERIC_CATALOG_INVALID


def test_formal_definition_wins_over_generic_for_same_key() -> None:
    """未来为 poncho 发布正式 Definition 时，通用定义不再追加。"""
    formal = ProductTypeDefinition(
        product_type_key="poncho",
        sku_category_code="PON",
        name_es="Poncho formal",
        name_zh="正式披风",
        adapter_version="1.0.0",
        fields=(),
        dimension_policy=DimensionPolicy(color=DimensionUsage.NOT_USED,
                                         size=DimensionUsage.NOT_USED),
        uniqueness=UniquenessPolicy(identity_dimensions=(),
                                    multiple_styles_allowed=False),
        copy_rules=CopyRules(),
        media_requirements=MediaRequirements(),
    )
    combined = build_intake_product_types(ProductTypeRegistry((formal,)))
    assert combined.get("poncho", "1.0.0") is formal
    assert combined.get("poncho", GENERIC_ADAPTER_VERSION) is None
    assert dict(derive_intake_adapter_rows(combined))["poncho"] == "1.0.0"


def test_unknown_catalog_key_gets_deterministic_generic_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录新增 key（未在冻结表内）也能确定性构造，不破启动。"""
    import commerce_ops.application.intake.generic_adapter as ga

    extra = IntakeCategoryHint("nueva-categoria-x", "Nueva categoría", "新类目")
    monkeypatch.setattr(
        ga, "INTAKE_CATEGORY_CATALOG", (*INTAKE_CATEGORY_CATALOG, extra))
    registry = ga.build_intake_product_types(load_builtin_catalog())
    definition = registry.require("nueva-categoria-x", GENERIC_ADAPTER_VERSION)
    assert is_generic_product_type(definition)
    assert definition.sku_category_code
    # 确定性：重复构造得到同一 SKU 品类代码。
    again = ga.build_intake_product_types(load_builtin_catalog())
    assert again.require("nueva-categoria-x", GENERIC_ADAPTER_VERSION) \
        .sku_category_code == definition.sku_category_code


# ---------------------------------------------------------------------------
# 2. 校验：缺失事实只是 warning，不阻断 Apply
# ---------------------------------------------------------------------------


def test_validator_generic_missing_facts_is_warning_only() -> None:
    registry = load_intake_product_types()
    adapter = IntakeProposalValidationAdapter(product_types=registry)
    findings = adapter.validate(_session(_proposal(
        product_fields=(_pfield("categoria", _text_doc("Alfombra")),))))
    assert findings.errors == ()
    assert findings.warnings == (GENERIC_MISSING_FACTS_WARNING,)
    assert GENERIC_MISSING_FACTS_WARNING == "generic_missing_facts"


def test_validator_generic_complete_facts_has_no_warning() -> None:
    registry = load_intake_product_types()
    adapter = IntakeProposalValidationAdapter(product_types=registry)
    fields = tuple(_pfield(key, _text_doc("Hecho " + key))
                   for key in GENERIC_FACT_FIELD_KEYS)
    findings = adapter.validate(_session(_proposal(product_fields=fields)))
    assert findings.errors == ()
    assert findings.warnings == ()


def test_validator_generic_unset_state_is_allowed_without_error() -> None:
    registry = load_intake_product_types()
    adapter = IntakeProposalValidationAdapter(product_types=registry)
    unset = _pfield("categoria", {"state": "unset"})
    findings = adapter.validate(_session(_proposal(product_fields=(unset,))))
    # UNSET 允许（缺失只体现为 warning），不产生 state_not_allowed error。
    assert "state_not_allowed" not in findings.errors
    assert findings.warnings == (GENERIC_MISSING_FACTS_WARNING,)


def test_validator_generic_unknown_field_still_blocks() -> None:
    registry = load_intake_product_types()
    adapter = IntakeProposalValidationAdapter(product_types=registry)
    findings = adapter.validate(_session(_proposal(product_fields=(
        _pfield("marca", _text_doc("Nike")),
        _pfield("categoria", _text_doc("Alfombra")),))))
    assert "unknown_field" in findings.errors


def test_validator_generic_alias_keys_do_not_trigger_unknown_field() -> None:
    """兼容别名（material/descripcion/dimensiones 等）不得命中 unknown_field。"""
    registry = load_intake_product_types()
    adapter = IntakeProposalValidationAdapter(product_types=registry)
    alias_pairs = dict(GENERIC_FACT_ALIASES)
    for alias in ("descripcion", "dimensiones", "logo",
                  "embalaje", "accesorios", "parametros",
                  "informacion_faltante", "faltantes", "hechos"):
        assert alias in alias_pairs, alias
    fields = tuple(
        _pfield(alias, _text_doc("Hecho " + alias))
        for alias, _canonical in GENERIC_FACT_ALIASES
    )
    findings = adapter.validate(_session(_proposal(product_fields=fields)))
    assert "unknown_field" not in findings.errors
    assert findings.errors == ()
    # canonical 分组仍缺失 → 仅单一 warning（不阻断）。
    assert findings.warnings == (GENERIC_MISSING_FACTS_WARNING,)
    assert GENERIC_FACT_GROUPS


def test_validator_generic_alias_satisfies_canonical_missing_group() -> None:
    """material 是 0.3 canonical；descripcion 仍是受控兼容别名。"""
    registry = load_intake_product_types()
    adapter = IntakeProposalValidationAdapter(product_types=registry)
    findings = adapter.validate(_session(_proposal(product_fields=(
        _pfield("material", _text_doc("Microfibra")),
        _pfield("descripcion", _text_doc("Alfombra de entrada")),
    ))))
    assert findings.errors == ()
    # 仍有其它 canonical 分组缺失 → 单一 warning（不阻断）。
    assert findings.warnings == (GENERIC_MISSING_FACTS_WARNING,)


def test_validator_unregistered_type_still_product_type_not_registered() -> None:
    registry = load_intake_product_types()
    adapter = IntakeProposalValidationAdapter(product_types=registry)
    findings = adapter.validate(_session(_proposal(
        product_type_key="no_such_type",
        product_fields=(_pfield("categoria", _text_doc("x")),))))
    assert findings.errors == ("product_type_not_registered",)


# ---------------------------------------------------------------------------
# 3. 生成解析：通用 key 精确解析（无 pending 回退）
# ---------------------------------------------------------------------------


def _production_settings() -> IntakeGenerationSettings:
    registry = load_intake_product_types()
    return IntakeGenerationSettings(
        profile_key="intake_proposal_generic",
        provider_kind="openai_compatible",
        base_url=_ENV["INTAKE_AI_BASE_URL"],
        model=_ENV["INTAKE_AI_MODEL"],
        capabilities=("text", "vision"),
        credential_ref=_ENV["INTAKE_AI_CREDENTIAL_REF"],
        prompt=INTAKE_PRODUCTION_PROMPT,
        adapter_versions=dict(derive_intake_adapter_rows(registry)),
    )


def test_configured_resolver_exact_resolves_generic_keys() -> None:
    settings = _production_settings()
    resolver = ConfiguredIntakeGenerationResolver(settings)
    for key in (PENDING_PRODUCT_TYPE_KEY, "alfombras", "poncho",
                "boys_briefs", "leggings", "shawl"):
        resolved = resolver.resolve(product_type_key=key, has_media=False)
        assert resolved.adapter_version == settings.adapter_version_for(key)
        assert resolved.profile == settings.profile
        assert resolved.prompt == settings.prompt
    with pytest.raises(ConfigurationError):
        resolver.resolve(product_type_key="no_such_type", has_media=False)


def test_prompt_covers_generic_fact_field_mapping() -> None:
    prompt = INTAKE_PRODUCTION_PROMPT
    for key in GENERIC_FACT_FIELD_KEYS:
        assert key in prompt, key
    assert "product_fields" in prompt
    assert "faltante" in prompt
    # 只做事实提取，显式禁止营销 / 详情页设计。
    assert "HECHOS DEL PRODUCTO" in prompt
    assert "No redactes marketing ni diseñes la ficha de producto" in prompt
