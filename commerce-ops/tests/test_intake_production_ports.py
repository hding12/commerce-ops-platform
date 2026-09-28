"""S7-01e Intake 生产 Port 收敛模块测试（commerce-ops/tests）。

先写后实现；只使用内存 fixture（合成 Product Type Definition / 合成 Proposal /
fake 只读 Repository），不读取、不修改正式 workspace / secrets / state / 媒体 /
网络 / 数据库。覆盖：

- **缺口证明与直接复用**：``ProductTypeRegistry`` 实例直接满足
  ``ProductTypeResolver``（exact ``(product_type_key, adapter_version)`` 解析，
  未知版本抛 product-core ``InvalidArgumentError``，无 latest 回退）；
  ``ProductCoreRevisionAdapter.make_snapshot`` 绑定方法直接满足
  ``SnapshotFactory``（``build_snapshot_factory`` 只做最小装配并返回该方法，
  不复制 codec）；Apply/Recovery 消费面 —— ``ProductApplyExecutor.execute`` 与
  ``MutationRecoveryService.recover_one`` 与 ``IntakeApplyService`` 消费的最小
  Protocol 方法面逐参数一致（无 wrapper 可加），真实实例 conform 由既有
  ``test_intake_apply_integration`` 的运行时 isinstance 门禁承担。
- **IntakeProductKeyAllocator**：只读权威 ``RevisionMetadataRepository``
  ``latest()`` 存在性判定；candidate 未占用原样返回、重复 candidate 返回稳定
  最小可用后缀（含历史 ``-N`` 条目继续探测）；非法 candidate / 只读面未知异常 /
  长度合同耗尽全部 fail-closed 稳定错误（不回显 key）；确定性（重复调用相等）；
  构造依赖 Protocol 窄校验。
- **IntakeProposalValidationAdapter**（``IntakeProposalValidationPort`` 生产
  实现）：REVIEW 期 Product Type 感知确定性校验 —— 成功、未知类型/版本、未知
  字段、越作用域字段、非法 state、非法字段文档、ENUM code/label 违约、TEXT
  超长、维度 REQUIRED/NOT_USED 违约；低置信度绝不自动成为 error；Proposal 缺失
  空 findings；错误/依赖违约只含稳定 field+reason，消息不回显业务正文；重复
  校验结果确定且相等。
- 只提交 allowlist 三个文件；不触碰任何运行态/敏感路径。
"""

from __future__ import annotations

import inspect
import json
from datetime import datetime, timezone
from typing import Any

import pytest

from core.product_types import (
    CopyRules,
    DimensionPolicy,
    DimensionUsage,
    EnumConstraint,
    EnumOptionDefinition,
    FieldDefinition,
    FieldType,
    MediaRequirements,
    ProductTypeDefinition,
    ProductTypeRegistry,
    ScopeFieldPolicy,
    TextConstraint,
    UniquenessPolicy,
)
from core.v2.enums import DimensionKey, FieldScope, FieldState
from core.v2.errors import InvalidArgumentError as CoreInvalidArgumentError
from core.v2.fields import FormalText

from commerce_ops.adapters.product_core import ProductCoreRevisionAdapter
from commerce_ops.application.contracts import (
    NotFoundError,
    RevisionMetadataRepository,
    RevisionSnapshotRepository,
)
from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
)
from commerce_ops.application.intake import (
    AiRunAudit,
    AiRunAuditStatus,
    Confidence,
    ControlledValue,
    DraftStyle,
    DraftVariant,
    EvidenceItem,
    IntakeSession,
    IntakeSessionStatus,
    ProposalDraft,
    ProposalDimension,
    ProposalField,
)
from commerce_ops.application.intake.apply import (
    IntakeProductApplyExecutor,
    IntakeRecoveryService,
)
from commerce_ops.application.intake.compile import (
    ProductKeyAllocator,
    ProductTypeResolver,
    SnapshotFactory,
)
from commerce_ops.application.intake.workflow_validation import (
    IntakeProposalValidationPort,
    ValidationFindings,
)
from commerce_ops.application.mutation.recovery_service import (
    MutationRecoveryService,
)
from commerce_ops.application.product.apply import ProductApplyExecutor
from commerce_ops.infrastructure.intake import (
    IntakeProductKeyAllocator,
    IntakeProposalValidationAdapter,
    build_snapshot_factory,
)
from commerce_ops.infrastructure.intake import production_ports as ports

UTC = timezone.utc
T0 = datetime(2026, 9, 7, 8, 0, 0, tzinfo=UTC)
T1 = datetime(2026, 9, 7, 8, 1, 0, tzinfo=UTC)

SUMMARY = json.dumps(
    {
        "profile_key": "intake_classify",
        "task_type": "classify",
        "provider_kind": "lm_studio",
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "intake-model",
        "prompt_version": "v1",
        "schema_version": "v1",
        "capabilities": ["text", "vision"],
    },
    sort_keys=True, separators=(",", ":"), ensure_ascii=False,
)


# ---------------------------------------------------------------------------
# 合成 DTO 助手（与 test_intake_compile 同构的本地最小副本）
# ---------------------------------------------------------------------------


def canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def es(text: str) -> FormalText:
    return FormalText(text)


def opt(code: str, label_es: str) -> EnumOptionDefinition:
    return EnumOptionDefinition(code=code, label_es=es(label_es))


def pol(scope: FieldScope, required: bool,
        *allowed: FieldState) -> ScopeFieldPolicy:
    return ScopeFieldPolicy(scope=scope, required=required,
                            allowed_states=frozenset(allowed))


def field_def(key: str, field_type: FieldType, constraints: object, *,
              policies: tuple[ScopeFieldPolicy, ...]) -> FieldDefinition:
    return FieldDefinition(
        field_key=key, field_type=field_type, constraints=constraints,
        label_es=es(key), label_zh="字段", explanation_zh="说明",
        scope_policies=policies)


def calzas_definition(adapter_version: str = "1.0.0") -> ProductTypeDefinition:
    """color+size REQUIRED；PRODUCT TEXT 字段 + VARIANT ENUM 字段。"""
    fields = (
        field_def("marca", FieldType.TEXT, TextConstraint(max_length=120),
                  policies=(pol(FieldScope.PRODUCT, True),)),
        field_def("nivel_compresion", FieldType.ENUM,
                  EnumConstraint(options=(
                      opt("baja", "Compresión baja"),
                      opt("media", "Compresión media"),
                      opt("alta", "Compresión alta"))),
                  policies=(pol(FieldScope.VARIANT, True),)),
    )
    return ProductTypeDefinition(
        product_type_key="calzas_deportivas", sku_category_code="CZD",
        name_es="Calzas deportivas", name_zh="运动紧身裤",
        adapter_version=adapter_version, fields=fields,
        dimension_policy=DimensionPolicy(color=DimensionUsage.REQUIRED,
                                         size=DimensionUsage.REQUIRED),
        uniqueness=UniquenessPolicy(
            identity_dimensions=(DimensionKey.COLOR, DimensionKey.SIZE),
            multiple_styles_allowed=True),
        copy_rules=CopyRules(name_template_fields=("marca",)),
        media_requirements=MediaRequirements(),
    )


def lamina_definition() -> ProductTypeDefinition:
    """无维度（NOT_USED）；PRODUCT ENUM 字段。"""
    fields = (
        field_def("titulo_obra", FieldType.TEXT,
                  TextConstraint(max_length=200),
                  policies=(pol(FieldScope.PRODUCT, True),)),
        field_def("acabado", FieldType.ENUM,
                  EnumConstraint(options=(opt("mate", "Mate"),
                                          opt("brillante", "Brillante"))),
                  policies=(pol(FieldScope.PRODUCT, True),)),
    )
    return ProductTypeDefinition(
        product_type_key="lamina_decorativa", sku_category_code="LAM",
        name_es="Lámina decorativa", name_zh="装饰画芯",
        adapter_version="1.0.0", fields=fields,
        dimension_policy=DimensionPolicy(color=DimensionUsage.NOT_USED,
                                         size=DimensionUsage.NOT_USED),
        uniqueness=UniquenessPolicy(identity_dimensions=(),
                                    multiple_styles_allowed=False),
        copy_rules=CopyRules(name_template_fields=("titulo_obra",)),
        media_requirements=MediaRequirements(),
    )


def evidence_item() -> EvidenceItem:
    return EvidenceItem(evidence_type="image", source_id="sha_" + "a" * 62,
                        summary_zh="主图颜色")


def pfield(key: str, doc: object, *,
           confidence: Confidence = Confidence.HIGH) -> ProposalField:
    text = canon(doc)
    return ProposalField(
        field_key=key, value_json=text, original_ai_value_json=text,
        label_zh="字段", explanation_zh="说明", confidence=confidence,
        evidence=(evidence_item(),))


def pdim(code: str, label: str,
         confidence: Confidence = Confidence.HIGH) -> ProposalDimension:
    return ProposalDimension(
        current=ControlledValue(code=code, label_es=label),
        original_ai_value=ControlledValue(code=code, label_es=label),
        confidence=confidence)


def pvariant(
    variant_id: str = "va_1",
    review_name: str = "Rojo / M",
    color: str | None = "rojo",
    size: str | None = "m",
    fields: tuple[ProposalField, ...] = (),
    color_dimension: ProposalDimension | None = None,
    size_dimension: ProposalDimension | None = None,
) -> DraftVariant:
    resolved_color = color_dimension
    if resolved_color is None and color is not None:
        resolved_color = pdim(color, color.capitalize())
    resolved_size = size_dimension
    if resolved_size is None and size is not None:
        resolved_size = pdim(size, size.upper())
    return DraftVariant(
        variant_id=variant_id, review_name=review_name,
        color_dimension=resolved_color, size_dimension=resolved_size,
        fields=fields)


def pstyle(*, style_id: str = "st_1", name_es: str = "Único",
           fields: tuple[ProposalField, ...] = (),
           variants: tuple[DraftVariant, ...] | None = None) -> DraftStyle:
    return DraftStyle(style_id=style_id, name_es=name_es, fields=fields,
                      variants=variants if variants is not None else
                      (pvariant(),))


def pproposal(
    *,
    product_type_key: str = "calzas_deportivas",
    adapter_version: str = "1.0.0",
    product_fields: tuple[ProposalField, ...] | None = None,
    styles: tuple[DraftStyle, ...] | None = None,
) -> ProposalDraft:
    if product_fields is None:
        product_fields = (pfield(
            "marca", {"state": "value",
                      "value": {"locale": "es-CL", "value": "Nike"}}),)
    if styles is None:
        compresion = {"state": "value", "value": {
            "kind": "enum", "code": "media",
            "label_es": {"locale": "es-CL",
                         "value": "Compresión media"}}}
        styles = (pstyle(variants=(
            pvariant("va_1", "Rojo / M", "rojo", "m",
                     fields=(pfield("nivel_compresion", compresion),)),
            pvariant("va_2", "Rojo / L", "rojo", "l",
                     fields=(pfield("nivel_compresion", compresion),)),
        )),)
    return ProposalDraft(
        ai_run_id="run_1", product_type_key=product_type_key,
        adapter_version=adapter_version,
        product_key_candidate="calzas-rojas", name_es="Calzas rojas",
        product_fields=product_fields, styles=styles,
        unused_media_ids=("u_0001",), warnings=(), errors=(),
        generated_at=T1,
    )


def success_audit(run_id: str = "run_1") -> AiRunAudit:
    return AiRunAudit(
        run_id=run_id, profile_summary=SUMMARY,
        status=AiRunAuditStatus.SUCCESS, started_at=T0, finished_at=T1)


def session(proposal: ProposalDraft | None) -> IntakeSession:
    effective = proposal
    audit = None
    if proposal is not None:
        audit = success_audit(proposal.ai_run_id)
    return IntakeSession(
        session_id="isn_1", created_by="user-42",
        input_manifest_json=json.dumps({"lang": "es-CL"}).encode("utf-8"),
        status=IntakeSessionStatus.REVIEW, version=3,
        proposal=effective, proposal_ai_run_audit=audit,
        created_at=T0, updated_at=T1,
    )


# ---------------------------------------------------------------------------
# fake 只读 Repository
# ---------------------------------------------------------------------------


class FakeMetadataRepository:
    """``RevisionMetadataRepository`` 只读 fake：existing 集合 = 已存在商品。

    ``latest`` 只做存在性回答；写方法违反「allocator 只读」即失败。
    """

    def __init__(self, existing: set[str] | None = None,
                 explode: bool = False,
                 raise_error: Exception | None = None) -> None:
        self._existing = set(existing or ())
        self._explode = explode
        self._raise_error = raise_error
        self.probed: list[str] = []

    def create(self, metadata):  # pragma: no cover - 防御：allocator 不得写
        raise AssertionError("allocator must not write metadata")

    def get(self, revision_id):
        return None

    def latest(self, product_key):
        self.probed.append(product_key)
        if self._explode:
            raise RuntimeError("metadata storage exploded")
        if self._raise_error is not None:
            raise self._raise_error
        return object() if product_key in self._existing else None

    def list_for_product(self, product_key, *, limit=None):
        return ()

    def __repr__(self) -> str:
        return "FakeMetadataRepository(<redacted>)"


class FakeRevisionRepository:
    """``RevisionSnapshotRepository`` fake（make_snapshot 不触碰；防御断言）。"""

    def plan(self, snapshot):
        raise AssertionError("snapshot factory must not plan")

    def stage(self, snapshot):
        raise AssertionError("snapshot factory must not stage")

    def get_staged(self, payload_ref):
        return None

    def promote(self, artifact):
        raise AssertionError("snapshot factory must not promote")

    def discard_staged(self, payload_ref):
        raise AssertionError("snapshot factory must not discard")

    def get(self, product_key, revision_id):
        return None

    def __repr__(self) -> str:
        return "FakeRevisionRepository(<redacted>)"


def registry(*definitions: ProductTypeDefinition) -> ProductTypeRegistry:
    return ProductTypeRegistry(tuple(definitions))


def validator(product_types: ProductTypeRegistry) -> IntakeProposalValidationAdapter:
    return IntakeProposalValidationAdapter(product_types=product_types)


# ---------------------------------------------------------------------------
# 1. 缺口证明与直接复用
# ---------------------------------------------------------------------------


def test_registry_reused_as_product_type_resolver() -> None:
    """ProductTypeResolver 缺口由既有 ProductTypeRegistry 直接复用（无 wrapper）。"""
    reg = registry(calzas_definition("1.0.0"), calzas_definition("2.0.0"))
    assert isinstance(reg, ProductTypeResolver)
    first = reg.require("calzas_deportivas", "1.0.0")
    second = reg.require("calzas_deportivas", "2.0.0")
    # 精确命中：请求 1.0.0 不得被升级为 2.0.0（无 latest 回退）。
    assert first.adapter_version == "1.0.0"
    assert second.adapter_version == "2.0.0"
    with pytest.raises(CoreInvalidArgumentError):
        reg.require("calzas_deportivas", "9.9.9")
    with pytest.raises(CoreInvalidArgumentError):
        reg.require("no_such_type", "1.0.0")


def test_make_snapshot_reused_as_snapshot_factory() -> None:
    """SnapshotFactory 缺口由 ProductCoreRevisionAdapter.make_snapshot 复用。"""
    repo = FakeRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repo)
    assert isinstance(adapter.make_snapshot, SnapshotFactory)
    factory = build_snapshot_factory(repo)
    assert isinstance(factory, SnapshotFactory)
    # 返回值就是 adapter 的绑定方法本身（最小装配，无复制实现）。
    assert factory.__func__ is ProductCoreRevisionAdapter.make_snapshot
    assert isinstance(factory.__self__, ProductCoreRevisionAdapter)


def test_build_snapshot_factory_rejects_non_repository() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        build_snapshot_factory(object())
    assert exc.value.details == {"field": "repository",
                                 "reason": "invalid_repository"}


def test_apply_recovery_consumption_is_direct_reuse() -> None:
    """Apply/Recovery 消费面无 wrapper 可加：真实类方法面 == 最小 Protocol。"""
    protocol_params = {
        "execute": tuple(inspect.signature(
            IntakeProductApplyExecutor.execute).parameters),
        "recover_one": tuple(inspect.signature(
            IntakeRecoveryService.recover_one).parameters),
    }
    assert protocol_params["execute"] == tuple(
        inspect.signature(ProductApplyExecutor.execute).parameters)
    assert protocol_params["recover_one"] == tuple(
        inspect.signature(MutationRecoveryService.recover_one).parameters)
    # 真实实例 conform 由既有 IntakeApplyService 构造期 isinstance 门禁与
    # test_intake_apply_integration（真实 SQLite/Files 全链路）承担。


def test_new_adapters_satisfy_their_ports() -> None:
    reg = registry(calzas_definition())
    assert isinstance(IntakeProductKeyAllocator(FakeMetadataRepository()),
                      ProductKeyAllocator)
    assert isinstance(validator(reg), IntakeProposalValidationPort)


# ---------------------------------------------------------------------------
# 2. IntakeProductKeyAllocator
# ---------------------------------------------------------------------------


def test_allocator_fresh_candidate_returns_candidate() -> None:
    metadata = FakeMetadataRepository()
    allocator = IntakeProductKeyAllocator(metadata)
    assert allocator.resolve("calzas-rojas") == "calzas-rojas"
    assert metadata.probed == ["calzas-rojas"]
    # 确定性：重复调用结果与探测序列一致。
    assert allocator.resolve("calzas-rojas") == "calzas-rojas"
    assert metadata.probed == ["calzas-rojas", "calzas-rojas"]


def test_allocator_duplicate_candidate_gets_minimal_suffix() -> None:
    allocator = IntakeProductKeyAllocator(FakeMetadataRepository({"x"}))
    assert allocator.resolve("x") == "x-2"

    allocator = IntakeProductKeyAllocator(
        FakeMetadataRepository({"x", "x-2"}))
    assert allocator.resolve("x") == "x-3"

    allocator = IntakeProductKeyAllocator(
        FakeMetadataRepository({"x", "x-2", "x-3", "x-4"}))
    assert allocator.resolve("x") == "x-5"


def test_allocator_probes_existing_numeric_tail() -> None:
    # candidate 本身带数字尾：x-2 已存在 → x-2-2（kebab 仍合法）。
    allocator = IntakeProductKeyAllocator(
        FakeMetadataRepository({"zapatillas-2"}))
    assert allocator.resolve("zapatillas-2") == "zapatillas-2-2"
    # x 空闲时不因 x-2 被占而跳过最小可用 key。
    allocator = IntakeProductKeyAllocator(
        FakeMetadataRepository({"x-2", "x-3"}))
    assert allocator.resolve("x") == "x"


def test_allocator_rejects_invalid_candidate() -> None:
    allocator = IntakeProductKeyAllocator(FakeMetadataRepository())
    for bad in ("", "Camisa Roja", "Upper", "with_underscore",
                "trailing-", "--double", "a" * 201):
        with pytest.raises(InvalidArgumentError) as exc:
            allocator.resolve(bad)
        assert exc.value.details == {"field": "candidate",
                                     "reason": "invalid_candidate"}
        assert "Camisa" not in str(exc.value)  # 不回显输入正文


def test_allocator_fails_closed_on_read_failure() -> None:
    allocator = IntakeProductKeyAllocator(FakeMetadataRepository(explode=True))
    with pytest.raises(CommerceOpsError) as exc:
        allocator.resolve("x")
    assert exc.value.code is ErrorCode.INTERNAL_ERROR
    assert exc.value.details == {"reason": "metadata_read_failure"}
    assert "exploded" not in str(exc.value)


def test_allocator_passes_through_frozen_errors() -> None:
    error = NotFoundError("not found", details={"reason": "gone"})
    allocator = IntakeProductKeyAllocator(
        FakeMetadataRepository(raise_error=error))
    with pytest.raises(NotFoundError) as exc:
        allocator.resolve("x")
    assert exc.value is error


def test_allocator_length_contract_exhaustion() -> None:
    base = "a" * 199  # base 本身合法（≤200）
    allocator = IntakeProductKeyAllocator(FakeMetadataRepository({base}))
    with pytest.raises(ConflictError) as exc:
        allocator.resolve(base)
    assert exc.value.details == {"reason": "product_key_exhausted"}


def test_allocator_boundary_suffix_still_representable() -> None:
    base = "a" * 198  # 198 + "-2" == 200：合同内仍可表达
    allocator = IntakeProductKeyAllocator(FakeMetadataRepository({base}))
    resolved = allocator.resolve(base)
    assert resolved == base + "-2"
    assert len(resolved) == 200


def test_allocator_requires_metadata_repository() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        IntakeProductKeyAllocator(object())
    assert exc.value.details == {"field": "metadata",
                                 "reason": "dependency_invalid"}


# ---------------------------------------------------------------------------
# 3. IntakeProposalValidationAdapter：成功与声明面
# ---------------------------------------------------------------------------


def test_validator_valid_proposal_no_findings() -> None:
    adapter = validator(registry(calzas_definition()))
    findings = adapter.validate(session(pproposal()))
    assert isinstance(findings, ValidationFindings)
    assert findings.errors == ()
    assert findings.warnings == ()


def test_validator_no_proposal_empty_findings() -> None:
    adapter = validator(registry(calzas_definition()))
    draft = IntakeSession(
        session_id="isn_0", created_by="user-42",
        input_manifest_json=json.dumps({"lang": "es-CL"}).encode("utf-8"),
        status=IntakeSessionStatus.DRAFT, version=0,
        proposal=None, created_at=T0, updated_at=T0,
    )
    assert adapter.validate(draft).errors == ()


def test_validator_low_confidence_never_escalates() -> None:
    """低置信度只是元数据：内容合法时不产生任何 error/warning。"""
    marca = pfield("marca",
                   {"state": "value",
                    "value": {"locale": "es-CL", "value": "Nike"}},
                   confidence=Confidence.LOW)
    compresion = {"state": "value", "value": {
        "kind": "enum", "code": "media",
        "label_es": {"locale": "es-CL",
                     "value": "Compresión media"}}}
    variant = pvariant("va_1", "Rojo / M", "rojo", "m",
                       color_dimension=pdim("rojo", "Rojo",
                                            Confidence.LOW),
                       size_dimension=pdim("m", "M", Confidence.LOW),
                       fields=(pfield("nivel_compresion", compresion,
                                      confidence=Confidence.LOW),))
    proposal = pproposal(product_fields=(marca,),
                         styles=(pstyle(variants=(variant,)),))
    findings = validator(registry(calzas_definition())).validate(
        session(proposal))
    assert findings.errors == ()
    assert findings.warnings == ()


def test_validator_unknown_product_type() -> None:
    adapter = validator(registry(calzas_definition()))
    proposal = pproposal(product_type_key="no_such_type")
    assert adapter.validate(session(proposal)).errors == (
        "product_type_not_registered",)


def test_validator_unknown_adapter_version_no_fallback() -> None:
    adapter = validator(registry(calzas_definition("1.0.0"),
                                 calzas_definition("2.0.0")))
    proposal = pproposal(adapter_version="9.9.9")
    assert adapter.validate(session(proposal)).errors == (
        "product_type_not_registered",)


def test_validator_unknown_field_key() -> None:
    proposal = pproposal(product_fields=(
        pfield("marca_desconocida",
               {"state": "value",
                "value": {"locale": "es-CL", "value": "x"}}),))
    findings = validator(registry(calzas_definition())).validate(
        session(proposal))
    assert findings.errors == ("unknown_field",)


def test_validator_field_outside_its_scope() -> None:
    # nivel_compresion 只声明于 VARIANT：出现在 PRODUCT 容器 → missing_scope_policy。
    compresion = {"state": "value", "value": {
        "kind": "enum", "code": "media",
        "label_es": {"locale": "es-CL",
                     "value": "Compresión media"}}}
    proposal = pproposal(product_fields=(pfield("nivel_compresion",
                                                compresion),))
    findings = validator(registry(calzas_definition())).validate(
        session(proposal))
    assert findings.errors == ("missing_scope_policy",)


def test_validator_state_not_allowed() -> None:
    # REQUIRED 字段（allowed_states 不含 unset）→ state_not_allowed。
    variant = pvariant("va_1", "Rojo / M", "rojo", "m",
                       fields=(pfield("nivel_compresion",
                                      {"state": "unset"}),))
    proposal = pproposal(styles=(pstyle(variants=(variant,)),))
    findings = validator(registry(calzas_definition())).validate(
        session(proposal))
    assert findings.errors == ("state_not_allowed",)


def test_validator_field_document_invalid() -> None:
    variant = pvariant("va_1", "Rojo / M", "rojo", "m",
                       fields=(pfield("nivel_compresion",
                                      {"banana": 1}),))
    proposal = pproposal(styles=(pstyle(variants=(variant,)),))
    findings = validator(registry(calzas_definition())).validate(
        session(proposal))
    assert findings.errors == ("field_document_invalid",)

    variant = pvariant("va_1", "Rojo / M", "rojo", "m",
                       fields=(pfield("nivel_compresion",
                                      {"state": "bogus"}),))
    proposal = pproposal(styles=(pstyle(variants=(variant,)),))
    findings = validator(registry(calzas_definition())).validate(
        session(proposal))
    assert findings.errors == ("field_document_invalid",)


# ---------------------------------------------------------------------------
# 4. IntakeProposalValidationAdapter：取值与维度面
# ---------------------------------------------------------------------------


def test_validator_enum_code_not_allowed() -> None:
    variant = pvariant("va_1", "Rojo / M", "rojo", "m",
                       fields=(pfield("nivel_compresion", {
                           "state": "value", "value": {
                               "kind": "enum", "code": "extremo",
                               "label_es": {"locale": "es-CL",
                                            "value": "Extremo"}}}),))
    proposal = pproposal(styles=(pstyle(variants=(variant,)),))
    findings = validator(registry(calzas_definition())).validate(
        session(proposal))
    assert findings.errors == ("enum_code_not_allowed",)


def test_validator_enum_label_mismatch() -> None:
    variant = pvariant("va_1", "Rojo / M", "rojo", "m",
                       fields=(pfield("nivel_compresion", {
                           "state": "value", "value": {
                               "kind": "enum", "code": "media",
                               "label_es": {"locale": "es-CL",
                                            "value": "Compresion media"}}}),))
    proposal = pproposal(styles=(pstyle(variants=(variant,)),))
    findings = validator(registry(calzas_definition())).validate(
        session(proposal))
    assert findings.errors == ("enum_label_mismatch",)


def test_validator_text_too_long() -> None:
    marca = pfield("marca", {"state": "value", "value": {
        "locale": "es-CL", "value": "x" * 121}})
    proposal = pproposal(product_fields=(marca,))
    findings = validator(registry(calzas_definition())).validate(
        session(proposal))
    assert findings.errors == ("text_too_long",)


def test_validator_dimension_required() -> None:
    # calzas 要求 color+size；variant 无维度 → dimension_required。
    variant = pvariant("va_1", "Sin talla", color=None, size=None,
                       fields=())
    proposal = pproposal(styles=(pstyle(variants=(variant,)),))
    findings = validator(registry(calzas_definition())).validate(
        session(proposal))
    assert findings.errors == ("dimension_required",)


def test_validator_dimension_not_allowed() -> None:
    # lamina 不用维度；variant 带维度 → dimension_not_allowed。
    variant = pvariant("va_1", "Rojo", color="rojo", size=None, fields=())
    proposal = pproposal(product_type_key="lamina_decorativa",
                         product_fields=(),
                         styles=(pstyle(variants=(variant,)),))
    findings = validator(registry(lamina_definition())).validate(
        session(proposal))
    assert findings.errors == ("dimension_not_allowed",)


def test_validator_dimension_not_allowed_both_dimensions_dedup() -> None:
    variant = pvariant("va_1", "Rojo / M", color="rojo", size="m",
                       fields=())
    proposal = pproposal(product_type_key="lamina_decorativa",
                         product_fields=(),
                         styles=(pstyle(variants=(variant,)),))
    findings = validator(registry(lamina_definition())).validate(
        session(proposal))
    # 两条命中同码：ValidationFindings 有序唯一去重保留首现。
    assert findings.errors == ("dimension_not_allowed",)


def test_validator_lamina_valid_no_findings() -> None:
    acabado = {"state": "value", "value": {
        "kind": "enum", "code": "mate",
        "label_es": {"locale": "es-CL", "value": "Mate"}}}
    proposal = pproposal(
        product_type_key="lamina_decorativa",
        product_fields=(pfield("titulo_obra", {
            "state": "value",
            "value": {"locale": "es-CL", "value": "Paisaje"}}),
            pfield("acabado", acabado)),
        styles=(pstyle(name_es="Única",
                       variants=(pvariant(color=None, size=None,
                                          fields=()),)),))
    findings = validator(registry(lamina_definition())).validate(
        session(proposal))
    assert findings.errors == ()
    assert findings.warnings == ()


def test_validator_deterministic_repeat_calls() -> None:
    adapter = validator(registry(calzas_definition()))
    proposal = pproposal(styles=(pstyle(variants=(
        pvariant(color=None, size=None, fields=()),)),))
    review = session(proposal)
    first = adapter.validate(review)
    second = adapter.validate(review)
    assert first == second
    assert first.errors == ("dimension_required",)


def test_validator_preflights_final_sku_traits_and_keeps_variant_ids() -> None:
    proposal = pproposal(styles=(pstyle(variants=(
        pvariant(
            "va_1", "Rojo / M", color_dimension=pdim("red", "Rojo"),
            size_dimension=pdim("m", "M"),
        ),
        pvariant(
            "va_2", "Rojo / M", color_dimension=pdim("RED", "Rojo"),
            size_dimension=pdim("m", "M"),
        ),
    )),))
    adapter = validator(registry(calzas_definition()))

    findings = adapter.validate(session(proposal))
    assert findings.errors == ("sku_preflight_duplicate",)
    first = adapter.preflight_proposal_sku(proposal)
    second = adapter.preflight_proposal_sku(proposal)
    assert first == second
    assert first is not None and len(first.collisions) == 1
    assert first.collisions[0].variant_ids == ("va_1", "va_2")


# ---------------------------------------------------------------------------
# 5. 错误卫生与依赖门禁
# ---------------------------------------------------------------------------


def test_validator_rejects_non_session_input() -> None:
    adapter = validator(registry(calzas_definition()))
    with pytest.raises(InvalidArgumentError) as exc:
        adapter.validate(object())  # type: ignore[arg-type]
    assert exc.value.details == {"field": "session",
                                 "reason": "session_invalid"}
    assert "<redacted>" not in str(exc.value)


def test_validator_rejects_non_resolver_dependency() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        IntakeProposalValidationAdapter(product_types=object())
    assert exc.value.details == {"field": "product_types",
                                 "reason": "dependency_invalid"}


def test_findings_and_errors_never_leak_content() -> None:
    adapter = validator(registry(calzas_definition()))
    compresion = {"state": "value", "value": {
        "kind": "enum", "code": "secret_code",
        "label_es": {"locale": "es-CL", "value": "Secreto"}}}
    variant = pvariant(fields=(pfield("nivel_compresion", compresion),))
    proposal = pproposal(styles=(pstyle(variants=(variant,)),))
    findings = adapter.validate(session(proposal))
    assert findings.errors == ("enum_code_not_allowed",)
    for token in findings.errors:
        assert "secret" not in token
    assert "secret_code" not in repr(findings)
    assert "secret_code" not in repr(adapter)
    assert "secret_code" not in str(ports.IntakeProductKeyAllocator(
        FakeMetadataRepository()))


def test_module_tokens_are_stable_machine_tokens() -> None:
    """issue code / reason 全部为小写机器 token（可进入 ValidationFindings）。"""
    for token in ports.__all__:
        if token.startswith(("REASON_", "ISSUE_")):
            value: Any = getattr(ports, token)
            assert isinstance(value, str) and value
            assert value == value.lower()
            assert not any(ch.isspace() for ch in value)
    # issue codes 必须可通过 ValidationFindings 清洗（重复/含码序稳定）。
    findings = ValidationFindings(
        errors=("product_type_not_registered", "unknown_field"),
        warnings=())
    assert findings.errors == ("product_type_not_registered",
                               "unknown_field")
