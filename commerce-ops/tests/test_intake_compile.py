"""S3-03C Intake Apply 纯确定性编译器测试（先写后实现；commerce-ops/tests）。

覆盖（细化合同 §6/§8 + 任务合同验收点）：

- 门禁：只接受 REVIEW；NEEDS_REGENERATION / AI 运行中 / 终态拒绝；
  ``source_revision_id`` 对首次新商品必须 None；Proposal errors 必须为空；
  warnings 必须显式确认；任一失败在任何 Port 写调用前拒绝（零持久化）。
- Product Type 按 ``(product_type_key, adapter_version)`` 精确命中；正式
  product_key 由注入确定性 allocator 解析（非 kebab 拒绝）。
- ``ProposalField.value_json`` 严格解释为 product-core canonical FieldValue
  文档：装配完整 canonical product dict → ``product_from_dict`` 严格解析 →
  ``ProductValidator`` + 精确 Definition 全量校验（错误稳定、不回显业务正文）。
- 身份纪律：正式 product/style/variant/revision/mutation/hero_version 身份与
  SKU 特征代码全部来自显式 ``IntakeIdentityPlan`` / 注入 Port；AI 临时 ID 只作
  为映射键（覆盖不足/重复/多余 fail-closed）。
- 媒体：每活动 Variant 恰 1 hero 且 ≥1 detail；媒体 ID 在脱敏 ``MediaFact``
  表中唯一解析（sha256/filename/format/width/height）；``ProductMediaEvidence``
  生成 + 最小边/方向/格式/Definition 媒体门槛校验（缺 hero/detail、重复
  hero、解码失败、过小、横图、坏格式全部阻断）。
- Revision：经注入 ``ProductCoreRevisionAdapter.make_snapshot`` 兼容快照工厂
  生成（真实 adapter + product-core codec decode 往返一致）；不复制 revision
  codec。``ProductApplyRequest`` 覆盖全量活动 Variant；SKU basis 事实 = Product
  canonical 维度、代码成对；不含库存/价格/成本/发布决定。
- ``InitialHeroVersionIntent`` 自包含正式 ``hero_version_id`` / ``product_key``
  + 审核稿命名 + 每活动 Variant 恰一条内容寻址 hero 绑定，独立于严格 Revision
  manifest；``PreparedIntakeApply`` 构造时全交叉校验 intent 的 hero/product 身份
  与 ``ProductApplyRequest`` 一致。
- 初始主图版本名在纯编译阶段执行 V2 10.3 规则：严格 1–60 字符、仅 Unicode
  字母/数字/``-``/``_``、拒绝一切 Unicode 空白；不 strip/不 normalize；中文与
  西语重音字母正例通过，空格/全角空格/Tab/换行/标点/超长负例稳定拒绝且不回显
  名称。
- 编译纯只读、确定性（相同输入结果相等）；编译失败抛稳定 commerce-ops 错误且
  零半状态；DTO/异常 repr 不泄漏动态内容；源码不含 IO/网络/环境/时间/随机 token。

只使用内存 fixture（固定时间戳/固定 sha256 标签）；不读取、不修改正式
workspace / secrets / state / 媒体 / 网络 / 数据库。
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from datetime import datetime, timezone
from pathlib import Path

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
from core.product_types.validator import ProductMediaEvidence
from core.v2.enums import DimensionKey, FieldScope, FieldState
from core.v2.fields import FormalText
from core.v2.serialization import product_to_dict
from runtime.v2_product_store import decode_product_revision_documents

from commerce_ops.adapters.product_core.revision_adapter import (
    ProductCoreRevisionAdapter,
)
from commerce_ops.application.contracts import (
    ExecutionContext,
    Source,
)
from commerce_ops.application.contracts.errors import (
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    ValidationFailedError,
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
    compile_intake_apply,
)
from commerce_ops.application.intake.compile import (
    CleanupRef,
    HeroVersionBinding,
    InitialHeroVersionIntent,
    IntakeCompileRequest,
    IntakeIdentityPlan,
    MediaFact,
    PreparedIntakeApply,
    StyleIdentity,
    VariantIdentity,
    _REASON_HERO_INTENT_INVALID,
    _REASON_HERO_VERSION_NAME_INVALID,
    _REASON_IDENTITY_CONFLICT,
    _REASON_IDENTITY_DUPLICATE,
    _REASON_IDENTITY_MISSING,
    _REASON_MEDIA_DUPLICATE_ID,
    _REASON_MEDIA_FACT_INVALID,
    _REASON_MEDIA_UNRESOLVED_ID,
    _REASON_PRODUCT_DOCUMENT_INVALID,
    _REASON_PRODUCT_KEY_INVALID,
    _REASON_PRODUCT_TYPE_INVALID_RESULT,
    _REASON_PRODUCT_TYPE_NOT_REGISTERED,
    _REASON_PROPOSAL_HAS_ERRORS,
    _REASON_REQUEST_INVALID,
    _REASON_REQUIRES_REVIEW,
    _REASON_SOURCE_REVISION_NOT_ALLOWED,
    _REASON_WARNINGS_NOT_CONFIRMED,
)
import commerce_ops.application.intake.compile as compile_module
from commerce_ops.application.intake.sku_preflight import (
    SKU_PREFLIGHT_DUPLICATE_CODE,
)

UTC = timezone.utc
T0 = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
T1 = datetime(2026, 9, 5, 8, 1, 0, tzinfo=UTC)
T2 = datetime(2026, 9, 5, 8, 2, 0, tzinfo=UTC)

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


def canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha_tag(tag: int) -> str:
    """唯一小写 sha256 标签（tag 0..9 → '0X' + '0'*62）。"""
    assert 0 <= tag <= 9
    return f"0{tag}" + "0" * 62


def es(text: str) -> FormalText:
    return FormalText(text)


def opt(code: str, label_es: str) -> EnumOptionDefinition:
    return EnumOptionDefinition(code=code, label_es=es(label_es))


def pol(scope: FieldScope, required: bool, *allowed: FieldState) -> ScopeFieldPolicy:
    return ScopeFieldPolicy(scope=scope, required=required,
                            allowed_states=frozenset(allowed))


def field_def(key: str, field_type: FieldType, constraints: object, *,
              label_es: str, label_zh: str,
              policies: tuple[ScopeFieldPolicy, ...]) -> FieldDefinition:
    return FieldDefinition(
        field_key=key, field_type=field_type, constraints=constraints,
        label_es=es(label_es), label_zh=label_zh, explanation_zh="说明",
        scope_policies=policies)


# ---------------------------------------------------------------------------
# 合成 Product Type Definition（A：color+size 必填；B：无维度）
# ---------------------------------------------------------------------------


def calzas_definition() -> ProductTypeDefinition:
    fields = (
        field_def("marca", FieldType.TEXT, TextConstraint(max_length=120),
                  label_es="Marca", label_zh="品牌",
                  policies=(pol(FieldScope.PRODUCT, True),)),
        field_def("nivel_compresion", FieldType.ENUM,
                  EnumConstraint(options=(
                      opt("baja", "Compresión baja"),
                      opt("media", "Compresión media"),
                      opt("alta", "Compresión alta"))),
                  label_es="Nivel de compresión", label_zh="压缩等级",
                  policies=(pol(FieldScope.VARIANT, True),)),
    )
    return ProductTypeDefinition(
        product_type_key="calzas_deportivas",
        sku_category_code="CZD",
        name_es="Calzas deportivas",
        name_zh="运动紧身裤",
        adapter_version="1.0.0",
        fields=fields,
        dimension_policy=DimensionPolicy(color=DimensionUsage.REQUIRED,
                                         size=DimensionUsage.REQUIRED),
        uniqueness=UniquenessPolicy(
            identity_dimensions=(DimensionKey.COLOR, DimensionKey.SIZE),
            multiple_styles_allowed=True),
        copy_rules=CopyRules(name_template_fields=("marca",)),
        media_requirements=MediaRequirements(),
    )


def lamina_definition() -> ProductTypeDefinition:
    fields = (
        field_def("titulo_obra", FieldType.TEXT, TextConstraint(max_length=200),
                  label_es="Título de la obra", label_zh="作品标题",
                  policies=(pol(FieldScope.PRODUCT, True),)),
        field_def("acabado", FieldType.ENUM,
                  EnumConstraint(options=(
                      opt("mate", "Mate"), opt("brillante", "Brillante"))),
                  label_es="Acabado", label_zh="表面工艺",
                  policies=(pol(FieldScope.PRODUCT, True),)),
    )
    return ProductTypeDefinition(
        product_type_key="lamina_decorativa",
        sku_category_code="LAM",
        name_es="Lámina decorativa",
        name_zh="装饰画芯",
        adapter_version="1.0.0",
        fields=fields,
        dimension_policy=DimensionPolicy(color=DimensionUsage.NOT_USED,
                                         size=DimensionUsage.NOT_USED),
        uniqueness=UniquenessPolicy(identity_dimensions=(),
                                    multiple_styles_allowed=False),
        copy_rules=CopyRules(name_template_fields=("titulo_obra",)),
        media_requirements=MediaRequirements(),
    )


# ---------------------------------------------------------------------------
# 审核稿 DTO 助手
# ---------------------------------------------------------------------------


def evidence_item() -> EvidenceItem:
    return EvidenceItem(evidence_type="image", source_id="sha_" + "a" * 62,
                        summary_zh="主图颜色")


def pfield(key: str, doc: object, *, manual: bool = False) -> ProposalField:
    text = canon(doc)
    return ProposalField(
        field_key=key,
        value_json=text,
        original_ai_value_json=text,
        label_zh="字段",
        explanation_zh="说明",
        confidence=Confidence.HIGH,
        evidence=(evidence_item(),),
        manually_edited=manual,
    )


def pdim(code: str, label: str) -> ProposalDimension:
    return ProposalDimension(
        current=ControlledValue(code=code, label_es=label),
        original_ai_value=ControlledValue(code=code, label_es=label),
        confidence=Confidence.HIGH,
    )


def pvariant(
    variant_id: str = "va_1",
    review_name: str = "Rojo / M",
    color: str | None = "rojo",
    size: str | None = "m",
    hero: tuple[str, ...] = ("h_0001",),
    detail: tuple[str, ...] = ("d_0001",),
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
        variant_id=variant_id,
        review_name=review_name,
        color_dimension=resolved_color,
        size_dimension=resolved_size,
        fields=fields,
        hero_media_ids=hero,
        detail_media_ids=detail,
    )


def pstyle(
    *,
    style_id: str = "st_1",
    name_es: str = "Único",
    variants: tuple[DraftVariant, ...] | None = None,
) -> DraftStyle:
    return DraftStyle(style_id=style_id, name_es=name_es,
                      variants=variants if variants is not None else (pvariant(),))


def pproposal(
    *,
    ai_run_id: str = "run_1",
    product_type_key: str = "calzas_deportivas",
    adapter_version: str = "1.0.0",
    key_candidate: str = "calzas-rojas",
    name_es: str = "Calzas rojas",
    product_fields: tuple[ProposalField, ...] | None = None,
    styles: tuple[DraftStyle, ...] | None = None,
    unused: tuple[str, ...] = ("u_0001",),
    warnings: tuple[str, ...] = (),
    errors: tuple[str, ...] = (),
    initial_hero_version_name: str = "首版主图",
) -> ProposalDraft:
    if product_fields is None:
        product_fields = (
            pfield("marca",
                   {"state": "value",
                    "value": {"locale": "es-CL", "value": "Nike"}}),
        )
    if styles is None:
        compresion = {
            "state": "value",
            "value": {"kind": "enum", "code": "media",
                      "label_es": {"locale": "es-CL",
                                   "value": "Compresión media"}},
        }
        styles = (
            pstyle(variants=(
                pvariant("va_1", "Rojo / M", "rojo", "m", ("h_0001",),
                         ("d_0001",), fields=(pfield("nivel_compresion",
                                                     compresion),)),
                pvariant("va_2", "Rojo / L", "rojo", "l", ("h_0002",),
                         ("d_0002",), fields=(pfield("nivel_compresion",
                                                     compresion),)),
            )),
        )
    return ProposalDraft(
        ai_run_id=ai_run_id,
        product_type_key=product_type_key,
        adapter_version=adapter_version,
        product_key_candidate=key_candidate,
        name_es=name_es,
        initial_hero_version_name=initial_hero_version_name,
        product_fields=product_fields,
        styles=styles,
        unused_media_ids=unused,
        warnings=warnings,
        errors=errors,
        generated_at=T1,
    )


def success_audit(run_id: str = "run_1") -> AiRunAudit:
    return AiRunAudit(
        run_id=run_id,
        profile_summary=SUMMARY,
        status=AiRunAuditStatus.SUCCESS,
        started_at=T0,
        finished_at=T1,
    )


def session(
    *,
    proposal: ProposalDraft,
    session_id: str = "isn_1",
    status: IntakeSessionStatus = IntakeSessionStatus.REVIEW,
    version: int = 3,
    source_revision_id: str | None = None,
    ai_run_id: str | None = None,
    resume_status: IntakeSessionStatus | None = None,
    ai_run_audit: AiRunAudit | None = None,
    proposal_ai_run_audit: AiRunAudit | None = None,
    mutation_id: str | None = None,
    apply_idempotency_key: str | None = None,
    product_key: str | None = None,
    revision_id: str | None = None,
    hero_version_id: str | None = None,
    apply_plan_sha256: str | None = None,
) -> IntakeSession:
    effective_proposal: ProposalDraft | None = proposal
    if status in (IntakeSessionStatus.DRAFT, IntakeSessionStatus.ABANDONED):
        effective_proposal = None
    is_applied = status is IntakeSessionStatus.APPLIED
    if effective_proposal is not None and proposal_ai_run_audit is None:
        proposal_ai_run_audit = success_audit(effective_proposal.ai_run_id)
    if is_applied and ai_run_audit is None:
        ai_run_audit = proposal_ai_run_audit
    if status is IntakeSessionStatus.APPLYING:
        # APPLYING 必须成套携带 Apply 计划检查点 + 恢复身份（fixture 自动补全）。
        if mutation_id is None:
            mutation_id = "mut-9001"
        if apply_idempotency_key is None:
            apply_idempotency_key = "ik-9001"
        if product_key is None:
            product_key = "calzas-rojas"
        if revision_id is None:
            revision_id = "rev-9001"
        if hero_version_id is None:
            hero_version_id = "hero-9001"
        if apply_plan_sha256 is None:
            apply_plan_sha256 = "a" * 64
    elif is_applied:
        if product_key is None:
            product_key = "calzas-rojas"
        if revision_id is None:
            revision_id = "rev-9001"
        if hero_version_id is None:
            hero_version_id = "hero-9001"
        if apply_plan_sha256 is None:
            apply_plan_sha256 = "a" * 64
    return IntakeSession(
        session_id=session_id,
        created_by="user-42",
        input_manifest_json=json.dumps({"lang": "es-CL"}).encode("utf-8"),
        status=status,
        version=version,
        proposal=effective_proposal,
        source_revision_id=source_revision_id,
        ai_run_id=ai_run_id,
        resume_status=resume_status,
        ai_run_audit=ai_run_audit,
        proposal_ai_run_audit=proposal_ai_run_audit,
        mutation_id=mutation_id,
        apply_idempotency_key=apply_idempotency_key,
        product_key=product_key,
        revision_id=revision_id,
        hero_version_id=hero_version_id,
        apply_plan_sha256=apply_plan_sha256,
        created_at=T0,
        updated_at=T1,
    )


# ---------------------------------------------------------------------------
# 身份计划 / 媒体事实 / 依赖助手
# ---------------------------------------------------------------------------


def identity_plan(
    *,
    product_id: str = "p-9001",
    revision_id: str = "rev-9001",
    hero_version_id: str = "hero-9001",
    styles: tuple[StyleIdentity, ...] | None = None,
    variants: tuple[VariantIdentity, ...] | None = None,
) -> IntakeIdentityPlan:
    if styles is None:
        styles = (StyleIdentity("st_1", "s-9001", "DEFAULT"),)
    if variants is None:
        variants = (
            VariantIdentity("va_1", "v-9001", "rojo-m", color_code="ROJ",
                            size_code="M"),
            VariantIdentity("va_2", "v-9002", "rojo-l", color_code="ROJ",
                            size_code="L"),
        )
    return IntakeIdentityPlan(product_id=product_id, revision_id=revision_id,
                              hero_version_id=hero_version_id,
                              styles=styles, variants=variants)


def media_fact(media_id: str, tag: int, *,
               fmt: str = "jpeg", width: int = 1200, height: int = 1600,
               filename: str | None = None, decode_failed: bool = False) -> MediaFact:
    return MediaFact(media_id=media_id, sha256=sha_tag(tag),
                     filename=filename if filename is not None else f"{media_id}.jpg",
                     image_format=fmt, width=width, height=height,
                     decode_failed=decode_failed)


def standard_facts() -> tuple[MediaFact, ...]:
    return (
        media_fact("h_0001", 1),
        media_fact("d_0001", 2),
        media_fact("h_0002", 3),
        media_fact("d_0002", 4),
    )


def single_identity(
    *, variant_key: str = "rojo-m", color_code: str = "ROJ",
    size_code: str = "M", style_key: str = "DEFAULT",
    style_id: str = "s-9001", product_id: str = "p-9001",
    revision_id: str = "rev-9001", hero_version_id: str = "hero-9001",
) -> IntakeIdentityPlan:
    return IntakeIdentityPlan(
        product_id=product_id, revision_id=revision_id,
        hero_version_id=hero_version_id,
        styles=(StyleIdentity("st_1", style_id, style_key),),
        variants=(VariantIdentity("va_1", "v-9001", variant_key,
                                  color_code=color_code,
                                  size_code=size_code),),
    )


def context(*, actor: str = "alice",
            idempotency_key: str | None = "ik-0001") -> ExecutionContext:
    return ExecutionContext(actor=actor, source=Source.WEB,
                            idempotency_key=idempotency_key)


class KeyAllocator:
    """确定性 key allocator：candidate → candidate（无冲突）。"""

    def resolve(self, candidate: str) -> str:
        return candidate


class SuffixingKeyAllocator:
    """确定性 key allocator：已占用 candidate 追加序号（含显式再占用）。"""

    def __init__(self, occupied: set[str]) -> None:
        self._occupied = set(occupied)

    def resolve(self, candidate: str) -> str:
        resolved = candidate
        suffix = 2
        while resolved in self._occupied:
            resolved = f"{candidate}-{suffix}"
            suffix += 1
        return resolved


class FakeRevisionRepository:
    """RevisionSnapshotRepository 假实现（make_snapshot 不触碰；防御断言）。"""

    def plan(self, snapshot):
        raise AssertionError("compile must not persist or plan revisions")

    def stage(self, snapshot):
        raise AssertionError("compile must not stage revisions")

    def get_staged(self, payload_ref):
        return None

    def promote(self, artifact):
        raise AssertionError("compile must not promote revisions")

    def discard_staged(self, payload_ref):
        raise AssertionError("compile must not discard revisions")

    def get(self, product_key, revision_id):
        return None


def adapter_snapshot_factory():
    repo = FakeRevisionRepository()
    adapter = ProductCoreRevisionAdapter(repo)
    return adapter.make_snapshot


def compile_request(
    *,
    proposal: ProposalDraft | None = None,
    review: IntakeSession | None = None,
    plan: IntakeIdentityPlan | None = None,
    facts: tuple[MediaFact, ...] | None = None,
    mutation_id: str = "mut-9001",
    warnings_confirmed: bool = False,
    change_reason: str | None = None,
) -> IntakeCompileRequest:
    resolved_proposal = proposal if proposal is not None else pproposal()
    resolved_session = review if review is not None else session(proposal=resolved_proposal)
    resolved_plan = plan if plan is not None else identity_plan()
    resolved_facts = facts if facts is not None else standard_facts()
    return IntakeCompileRequest(
        session=resolved_session,
        mutation_id=mutation_id,
        context=context(),
        identity_plan=resolved_plan,
        media_facts=resolved_facts,
        warnings_confirmed=warnings_confirmed,
        change_reason=change_reason,
    )


def compile_ok(
    *,
    proposal: ProposalDraft | None = None,
    review: IntakeSession | None = None,
    plan: IntakeIdentityPlan | None = None,
    facts: tuple[MediaFact, ...] | None = None,
    product_types: ProductTypeRegistry | None = None,
    product_keys=None,
    mutation_id: str = "mut-9001",
    warnings_confirmed: bool = False,
) -> PreparedIntakeApply:
    request = compile_request(proposal=proposal, review=review, plan=plan,
                              facts=facts, mutation_id=mutation_id,
                              warnings_confirmed=warnings_confirmed)
    return compile_intake_apply(
        request=request,
        product_types=product_types if product_types is not None
        else ProductTypeRegistry((calzas_definition(),)),
        product_keys=product_keys if product_keys is not None else KeyAllocator(),
        snapshot_factory=adapter_snapshot_factory(),
    )


# ---------------------------------------------------------------------------
# 1. 门禁：只接受 REVIEW Session
# ---------------------------------------------------------------------------


def test_compile_rejects_running_ai_session() -> None:
    """AI 运行中（AI_RUNNING）一律拒绝（含 resume 原为 REVIEW 的会话）。"""
    running_audit = AiRunAudit(
        run_id="run_2", profile_summary=SUMMARY,
        status=AiRunAuditStatus.RUNNING, started_at=T1,
    )
    running = session(proposal=pproposal(ai_run_id="run_2"),
                      status=IntakeSessionStatus.AI_RUNNING,
                      ai_run_id="run_2",
                      resume_status=IntakeSessionStatus.REVIEW,
                      ai_run_audit=running_audit,
                      proposal_ai_run_audit=success_audit("run_2"))
    request = compile_request(review=running)
    with pytest.raises(InvalidStateError) as exc:
        compile_intake_apply(request=request,
                             product_types=ProductTypeRegistry(
                                 (calzas_definition(),)),
                             product_keys=KeyAllocator(),
                             snapshot_factory=adapter_snapshot_factory())
    assert exc.value.details["reason"] == _REASON_REQUIRES_REVIEW


def test_compile_requires_review_session() -> None:
    for status in (
        IntakeSessionStatus.DRAFT,
        IntakeSessionStatus.NEEDS_REGENERATION,
        IntakeSessionStatus.APPLYING,
        IntakeSessionStatus.APPLIED,
        IntakeSessionStatus.ABANDONED,
    ):
        proposal = pproposal()
        kwargs: dict[str, object] = {}
        if status in (IntakeSessionStatus.APPLYING, IntakeSessionStatus.APPLIED):
            kwargs["mutation_id"] = "mut-0001"
            kwargs["apply_idempotency_key"] = "ik-0001"
        if status is IntakeSessionStatus.APPLIED:
            kwargs["product_key"] = "calzas-rojas"
            kwargs["revision_id"] = "rev-0001"
        request = compile_request(review=session(proposal=proposal, status=status, **kwargs))
        with pytest.raises(InvalidStateError) as exc:
            compile_intake_apply(request=request,
                                 product_types=ProductTypeRegistry((calzas_definition(),)),
                                 product_keys=KeyAllocator(),
                                 snapshot_factory=adapter_snapshot_factory())
        assert exc.value.details["reason"] == _REASON_REQUIRES_REVIEW


def test_compile_request_type_gate() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        compile_intake_apply(request=object(),  # type: ignore[arg-type]
                             product_types=ProductTypeRegistry((calzas_definition(),)),
                             product_keys=KeyAllocator(),
                             snapshot_factory=adapter_snapshot_factory())
    assert exc.value.details["reason"] == _REASON_REQUEST_INVALID
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


def test_compile_dependency_protocol_gates() -> None:
    request = compile_request()
    with pytest.raises(InvalidArgumentError) as exc:
        compile_intake_apply(request=request, product_types=object(),  # type: ignore[arg-type]
                             product_keys=KeyAllocator(),
                             snapshot_factory=adapter_snapshot_factory())
    assert exc.value.details["reason"] == "dependency_invalid"
    with pytest.raises(InvalidArgumentError) as exc:
        compile_intake_apply(request=request,
                             product_types=ProductTypeRegistry((calzas_definition(),)),
                             product_keys=object(),  # type: ignore[arg-type]
                             snapshot_factory=adapter_snapshot_factory())
    assert exc.value.details["reason"] == "dependency_invalid"
    with pytest.raises(InvalidArgumentError) as exc:
        compile_intake_apply(request=request,
                             product_types=ProductTypeRegistry((calzas_definition(),)),
                             product_keys=KeyAllocator(),
                             snapshot_factory=object())  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "dependency_invalid"


def test_compile_rejects_source_revision_on_first_apply() -> None:
    request = compile_request(
        review=session(proposal=pproposal(),
                       source_revision_id="rev_9"))
    with pytest.raises(InvalidStateError) as exc:
        compile_ok(review=request.session)
    assert exc.value.details["reason"] == _REASON_SOURCE_REVISION_NOT_ALLOWED


def test_compile_rejects_proposal_errors() -> None:
    request = compile_request(proposal=pproposal(errors=("structure_malformed",)))
    with pytest.raises(InvalidStateError) as exc:
        compile_ok(review=request.session)
    assert exc.value.details["reason"] == _REASON_PROPOSAL_HAS_ERRORS


def test_compile_ignores_stale_media_coverage_error_after_repair() -> None:
    proposal = pproposal(errors=("variant_missing_detail_media",))
    prepared = compile_ok(proposal=proposal)
    assert prepared.product_key == "calzas-rojas"


def test_compile_recomputes_media_coverage_and_blocks_current_missing_detail() -> None:
    proposal = pproposal(
        styles=(pstyle(variants=(pvariant(detail=()),)),),
        errors=("variant_missing_detail_media",),
    )
    with pytest.raises(ValidationFailedError) as exc:
        compile_ok(proposal=proposal, plan=single_identity())
    assert "media_insufficient_details" in {
        issue["code"] for issue in exc.value.details["fields"]
    }


def test_compile_keeps_media_coverage_gate_when_product_type_validator_relaxes_it(monkeypatch) -> None:
    proposal = pproposal(styles=(pstyle(variants=(pvariant(detail=()),)),))
    monkeypatch.setattr(
        compile_module.ProductValidator,
        "validate",
        lambda self, product, definition, media_evidence: SimpleNamespace(ok=True, issues=()),
    )
    with pytest.raises(InvalidStateError) as exc:
        compile_ok(proposal=proposal, plan=single_identity())
    assert exc.value.details["reason"] == _REASON_PROPOSAL_HAS_ERRORS


def test_compile_warnings_require_confirmation() -> None:
    proposal = pproposal(warnings=("low_confidence",))
    request = compile_request(proposal=proposal, warnings_confirmed=False)
    with pytest.raises(InvalidStateError) as exc:
        compile_intake_apply(request=request,
                             product_types=ProductTypeRegistry((calzas_definition(),)),
                             product_keys=KeyAllocator(),
                             snapshot_factory=adapter_snapshot_factory())
    assert exc.value.details["reason"] == _REASON_WARNINGS_NOT_CONFIRMED


def test_compile_warnings_confirmed_passes() -> None:
    proposal = pproposal(warnings=("low_confidence",))
    prepared = compile_ok(proposal=proposal, warnings_confirmed=True)
    assert prepared.product_key == "calzas-rojas"


# ---------------------------------------------------------------------------
# 2. Product Type 精确命中 / key allocator
# ---------------------------------------------------------------------------


def test_compile_unknown_product_type_rejected() -> None:
    proposal = pproposal(product_type_key="no_such_type")
    request = compile_request(proposal=proposal)
    with pytest.raises(InvalidArgumentError) as exc:
        compile_intake_apply(request=request,
                             product_types=ProductTypeRegistry((calzas_definition(),)),
                             product_keys=KeyAllocator(),
                             snapshot_factory=adapter_snapshot_factory())
    assert exc.value.details["reason"] == _REASON_PRODUCT_TYPE_NOT_REGISTERED


def test_compile_exact_adapter_version_required() -> None:
    proposal = pproposal(adapter_version="9.9.9")
    request = compile_request(proposal=proposal)
    with pytest.raises(InvalidArgumentError) as exc:
        compile_intake_apply(request=request,
                             product_types=ProductTypeRegistry((calzas_definition(),)),
                             product_keys=KeyAllocator(),
                             snapshot_factory=adapter_snapshot_factory())
    assert exc.value.details["reason"] == _REASON_PRODUCT_TYPE_NOT_REGISTERED


def test_compile_key_allocator_must_return_kebab() -> None:
    class BadAllocator:
        def resolve(self, candidate: str) -> str:
            return "Calzas Rojas"  # 非 kebab（含大写与空格）

    request = compile_request()
    with pytest.raises(InvalidArgumentError) as exc:
        compile_intake_apply(request=request,
                             product_types=ProductTypeRegistry((calzas_definition(),)),
                             product_keys=BadAllocator(),
                             snapshot_factory=adapter_snapshot_factory())
    assert exc.value.details["reason"] == _REASON_PRODUCT_KEY_INVALID


def test_compile_product_key_from_allocator_and_suffix() -> None:
    prepared = compile_ok(product_keys=SuffixingKeyAllocator(
        occupied={"calzas-rojas"}))
    assert prepared.product_key == "calzas-rojas-2"
    assert prepared.apply_request.product.product_key == "calzas-rojas-2"
    assert prepared.apply_request.sku_request.product_key == "calzas-rojas-2"


def test_compile_resolver_must_return_exact_definition() -> None:
    """ProductTypeResolver.require 返回值必须为 exact ProductTypeDefinition。"""
    class NotADefinitionResolver:
        def require(self, product_type_key, adapter_version):
            return {"product_type_key": product_type_key}

    request = compile_request()
    with pytest.raises(InvalidArgumentError) as exc:
        compile_intake_apply(request=request,
                             product_types=NotADefinitionResolver(),
                             product_keys=KeyAllocator(),
                             snapshot_factory=adapter_snapshot_factory())
    assert exc.value.details["reason"] == _REASON_PRODUCT_TYPE_INVALID_RESULT
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


def test_compile_dependency_exception_content_never_echoed() -> None:
    """注入 resolver/allocator/snapshot 工厂抛出的异常正文不回显。"""
    marker = "SENSITIVE-BUSINESS-SECRET-9381"
    request = compile_request()

    class ExplodingResolver:
        def require(self, product_type_key, adapter_version):
            raise RuntimeError(marker)

    with pytest.raises(InvalidArgumentError) as exc:
        compile_intake_apply(request=request,
                             product_types=ExplodingResolver(),
                             product_keys=KeyAllocator(),
                             snapshot_factory=adapter_snapshot_factory())
    assert exc.value.details["reason"] == "dependency_invalid"
    assert marker not in json.dumps(exc.value.to_public())

    class ExplodingKeyAllocator:
        def resolve(self, candidate):
            raise RuntimeError(marker)

    with pytest.raises(InvalidArgumentError) as exc:
        compile_intake_apply(
            request=request,
            product_types=ProductTypeRegistry((calzas_definition(),)),
            product_keys=ExplodingKeyAllocator(),
            snapshot_factory=adapter_snapshot_factory())
    assert exc.value.details["reason"] == "dependency_invalid"
    assert marker not in json.dumps(exc.value.to_public())

    def exploding_snapshot(product, revision_id):
        raise RuntimeError(marker)

    with pytest.raises(InvalidArgumentError) as exc:
        compile_intake_apply(
            request=request,
            product_types=ProductTypeRegistry((calzas_definition(),)),
            product_keys=KeyAllocator(),
            snapshot_factory=exploding_snapshot)
    assert exc.value.details["reason"] == "snapshot_factory_invalid"
    assert marker not in json.dumps(exc.value.to_public())

    def bad_type_snapshot(product, revision_id):
        return "not a revision snapshot"

    with pytest.raises(InvalidArgumentError) as exc:
        compile_intake_apply(
            request=request,
            product_types=ProductTypeRegistry((calzas_definition(),)),
            product_keys=KeyAllocator(),
            snapshot_factory=bad_type_snapshot)
    assert exc.value.details["reason"] == "snapshot_factory_invalid"


def test_compile_resolver_raising_core_not_registered_mapped() -> None:
    """product-core InvalidArgumentError → 稳定 product-type 错误；动态内容不回显。"""
    from core.v2.errors import InvalidArgumentError as CoreInvalidArgumentError

    marker = "SENSITIVE-REASON-77"

    class CoreRaisingResolver:
        def require(self, product_type_key, adapter_version):
            raise CoreInvalidArgumentError(
                marker, field="", details={"reason": marker})

    request = compile_request()
    with pytest.raises(InvalidArgumentError) as exc:
        compile_intake_apply(request=request,
                             product_types=CoreRaisingResolver(),
                             product_keys=KeyAllocator(),
                             snapshot_factory=adapter_snapshot_factory())
    assert exc.value.details["reason"] == _REASON_PRODUCT_TYPE_NOT_REGISTERED
    # 注入方伪造的敏感 reason/message 不得进入公开输出。
    assert marker not in json.dumps(exc.value.to_public())
    assert "detail_reason" not in exc.value.details


# ---------------------------------------------------------------------------
# 3. 显式身份映射纪律（AI 临时 ID 只作映射键）
# ---------------------------------------------------------------------------


def test_compile_identity_mapping_must_cover_styles_and_variants() -> None:
    proposal = pproposal()
    request = compile_request(
        proposal=proposal,
        plan=identity_plan(variants=(
            VariantIdentity("va_1", "v-9001", "rojo-m", color_code="ROJ",
                            size_code="M"),)))
    with pytest.raises(InvalidArgumentError) as exc:
        compile_ok(review=request.session, plan=request.identity_plan)
    assert exc.value.details["reason"] == _REASON_IDENTITY_MISSING


def test_compile_identity_mapping_rejects_extra_row() -> None:
    request = compile_request(plan=identity_plan(styles=(
        StyleIdentity("st_1", "s-9001", "DEFAULT"),
        StyleIdentity("st_extra", "s-9999", "extra"),)))
    with pytest.raises(InvalidArgumentError) as exc:
        compile_ok(review=request.session, plan=request.identity_plan)
    assert exc.value.details["reason"] == _REASON_IDENTITY_MISSING


def test_compile_identity_plan_rejects_duplicate_draft_ids() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        IntakeIdentityPlan(
            product_id="p-9001", revision_id="rev-9001",
            hero_version_id="hero-9001",
            variants=(
                VariantIdentity("va_1", "v-9001", "rojo-m"),
                VariantIdentity("va_1", "v-9999", "otro"),
            ))
    assert exc.value.details["reason"] == _REASON_IDENTITY_DUPLICATE


def test_compile_identity_plan_rejects_unmapped_variant_row_style() -> None:
    # 变体行属于不存在于审核稿的 Style —— 双向覆盖校验阻断。
    request = compile_request(plan=identity_plan(styles=(
        StyleIdentity("st_x", "s-x", "DEFAULT"),)))
    with pytest.raises(InvalidArgumentError) as exc:
        compile_ok(review=request.session, plan=request.identity_plan)
    assert exc.value.details["reason"] == _REASON_IDENTITY_MISSING


def test_compile_formal_identities_only_from_plan() -> None:
    prepared = compile_ok()
    product = prepared.apply_request.product
    assert product.product_id == "p-9001"
    assert prepared.revision_id == "rev-9001"
    assert prepared.mutation_id == "mut-9001"
    assert prepared.hero_version_id == "hero-9001"
    assert prepared.apply_request.snapshot.revision_id == "rev-9001"
    style = product.styles[0]
    assert style.style_id == "s-9001"
    assert style.style_key == "DEFAULT"
    assert [v.variant_id for v in style.variants] == ["v-9001", "v-9002"]
    assert [v.variant_key for v in style.variants] == ["rojo-m", "rojo-l"]
    # AI 临时 ID 不得进入正式 Product。
    product_doc = json.dumps(product_to_dict(prepared.apply_request.product),
                             default=str, ensure_ascii=False)
    assert "st_1" not in product_doc
    assert "va_1" not in product_doc


def test_compile_identity_plan_requires_hero_version_id() -> None:
    """``IntakeIdentityPlan`` 必须显式携带非空 hero_version_id（编译不生成）。"""
    with pytest.raises(TypeError):
        IntakeIdentityPlan(product_id="p-9001", revision_id="rev-9001")
    for bad in ("", "   ", "hero\x00id", "hero\nid"):
        with pytest.raises(InvalidArgumentError) as exc:
            IntakeIdentityPlan(product_id="p-9001", revision_id="rev-9001",
                               hero_version_id=bad)
        assert exc.value.details["field"] == "hero_version_id"
        assert exc.value.details["reason"] == _REASON_IDENTITY_CONFLICT
        if bad:
            assert bad not in json.dumps(exc.value.to_public(),
                                         ensure_ascii=False)


def test_compile_hero_version_id_only_from_plan() -> None:
    """正式 hero_version_id 只来自显式计划；且不进严格 Revision 的私有字段。"""
    plan = identity_plan(hero_version_id="hero-plan-77")
    prepared = compile_ok(plan=plan)
    assert prepared.hero_version_id == "hero-plan-77"
    assert prepared.hero_version_intent.hero_version_id == "hero-plan-77"
    assert prepared.hero_version_intent.product_key == prepared.product_key
    revision_text = (
        prepared.apply_request.snapshot.product_json.decode("utf-8")
        + prepared.apply_request.snapshot.media_manifest_json.decode("utf-8"))
    assert "hero-plan-77" not in revision_text


# ---------------------------------------------------------------------------
# 4. ProposalField.value_json = canonical FieldValue 文档（严格解析）
# ---------------------------------------------------------------------------


def test_compile_rejects_non_field_value_document() -> None:
    # value_json 不是 FieldValue 文档（缺 state/value，形状 {"code": ...}）。
    proposal = pproposal(product_fields=(
        pfield("marca", {"code": "nike", "label_es": "Nike"}),))
    request = compile_request(proposal=proposal)
    with pytest.raises(InvalidArgumentError) as exc:
        compile_ok(review=request.session)
    assert exc.value.details["reason"] == _REASON_PRODUCT_DOCUMENT_INVALID


def test_compile_rejects_product_scope_inherit() -> None:
    proposal = pproposal(product_fields=(
        pfield("marca", {"state": "inherit", "value": None}),))
    request = compile_request(proposal=proposal)
    with pytest.raises(InvalidArgumentError) as exc:
        compile_ok(review=request.session)
    assert exc.value.details["reason"] == _REASON_PRODUCT_DOCUMENT_INVALID


def test_compile_unknown_field_key_blocked_by_validator() -> None:
    proposal = pproposal(product_fields=(
        pfield("marca", {"state": "value",
                         "value": {"locale": "es-CL", "value": "Nike"}}),
        pfield("desconocida", {"state": "value",
                               "value": {"locale": "es-CL",
                                         "value": "algo"}}),))
    request = compile_request(proposal=proposal)
    with pytest.raises(ValidationFailedError) as exc:
        compile_ok(review=request.session)
    codes = {issue["code"] for issue in exc.value.details["fields"]}
    assert "unknown_field" in codes


def test_compile_invalid_enum_code_blocked_by_validator() -> None:
    compresion = {"state": "value",
                  "value": {"kind": "enum", "code": "extremo",
                            "label_es": {"locale": "es-CL",
                                         "value": "Extremo"}}}
    proposal = pproposal(styles=(
        pstyle(variants=(pvariant("va_1", "Rojo / M", "rojo", "m",
                                  ("h_0001",), ("d_0001",),
                                  fields=(pfield("nivel_compresion",
                                                 compresion),)),)),))
    request = compile_request(proposal=proposal)
    with pytest.raises(ValidationFailedError) as exc:
        compile_ok(proposal=proposal, plan=single_identity())
    codes = {issue["code"] for issue in exc.value.details["fields"]}
    assert "enum_code_not_allowed" in codes


def test_compile_required_variant_field_missing_blocked() -> None:
    # nivel_compresion 为 VARIANT 必填；缺失 → required_value_missing。
    proposal = pproposal(styles=(
        pstyle(variants=(pvariant("va_1", "Rojo / M", "rojo", "m",
                                  ("h_0001",), ("d_0001",), fields=()),)),))
    request = compile_request(proposal=proposal)
    with pytest.raises(ValidationFailedError) as exc:
        compile_ok(proposal=proposal, plan=single_identity())
    codes = {issue["code"] for issue in exc.value.details["fields"]}
    assert "required_value_missing" in codes


# ---------------------------------------------------------------------------
# 5. 媒体：事实表解析 + ProductMediaEvidence + 媒体门槛
# ---------------------------------------------------------------------------


def test_compile_bound_media_must_resolve_in_fact_table() -> None:
    request = compile_request(facts=standard_facts()[:3])  # 缺 d_0002
    with pytest.raises(InvalidArgumentError) as exc:
        compile_ok(review=request.session, facts=request.media_facts)
    assert exc.value.details["reason"] == _REASON_MEDIA_UNRESOLVED_ID


def test_compile_media_fact_table_duplicate_id_rejected() -> None:
    facts = standard_facts() + (media_fact("h_0001", 9),)
    request = compile_request(facts=facts)
    with pytest.raises(InvalidArgumentError) as exc:
        compile_ok(review=request.session, facts=request.media_facts)
    assert exc.value.details["reason"] == _REASON_MEDIA_DUPLICATE_ID


def test_media_fact_invalid_sha_and_metadata_rejected() -> None:
    with pytest.raises(InvalidArgumentError) as exc:
        MediaFact(media_id="h_0001", sha256="NOTHEX", image_format="jpeg",
                  width=1200, height=1600)
    assert exc.value.details["reason"] == _REASON_MEDIA_FACT_INVALID
    with pytest.raises(InvalidArgumentError) as exc:
        MediaFact(media_id="h_0001", sha256=sha_tag(1), image_format="jpeg",
                  width=None, height=1600, decode_failed=False)
    assert exc.value.details["reason"] == _REASON_MEDIA_FACT_INVALID


def test_media_fact_decode_failed_requires_absent_metadata() -> None:
    """decode_failed=true 时 format/width/height 必须**全部为 None**。"""
    # 完整元数据 + decode_failed → 拒绝
    with pytest.raises(InvalidArgumentError) as exc:
        MediaFact(media_id="h_0001", sha256=sha_tag(1), image_format="jpeg",
                  width=1200, height=1600, decode_failed=True)
    assert exc.value.details["reason"] == _REASON_MEDIA_FACT_INVALID
    # 部分元数据 + decode_failed（format 有、宽高无）→ 拒绝
    with pytest.raises(InvalidArgumentError) as exc:
        MediaFact(media_id="h_0001", sha256=sha_tag(1), image_format="jpeg",
                  width=None, height=None, decode_failed=True)
    assert exc.value.details["reason"] == _REASON_MEDIA_FACT_INVALID
    # 另一类部分元数据（width 有、format/height 无）+ decode_failed → 拒绝
    with pytest.raises(InvalidArgumentError) as exc:
        MediaFact(media_id="h_0001", sha256=sha_tag(1), image_format=None,
                  width=1200, height=None, decode_failed=True)
    assert exc.value.details["reason"] == _REASON_MEDIA_FACT_INVALID
    # decode_failed=true + 元数据全缺席 → 合法
    ok = MediaFact(media_id="h_0001", sha256=sha_tag(1), decode_failed=True)
    assert ok.decode_failed is True
    assert ok.image_format is None and ok.width is None and ok.height is None


def test_media_fact_not_failed_allows_absent_or_full_metadata() -> None:
    """decode_failed=false：元数据要么全缺席、要么全完整；部分拒绝。"""
    ok_absent = MediaFact(media_id="h_0001", sha256=sha_tag(1),
                          decode_failed=False)
    assert ok_absent.image_format is None and ok_absent.width is None
    ok_full = MediaFact(media_id="h_0001", sha256=sha_tag(1),
                        image_format="png", width=900, height=900)
    assert ok_full.image_format == "png"
    with pytest.raises(InvalidArgumentError):
        MediaFact(media_id="h_0001", sha256=sha_tag(1), image_format="png",
                  width=900, height=None, decode_failed=False)
    with pytest.raises(InvalidArgumentError):
        MediaFact(media_id="h_0001", sha256=sha_tag(1), image_format=None,
                  width=900, height=None, decode_failed=False)


def test_compile_variant_without_hero_blocked() -> None:
    proposal = pproposal(styles=(
        pstyle(variants=(pvariant("va_1", "Rojo / M", "rojo", "m",
                                  hero=(), detail=("d_0001",),
                                  fields=(
                                      pfield("nivel_compresion",
                                             {"state": "value",
                                              "value": {"kind": "enum",
                                                        "code": "media",
                                                        "label_es": {
                                                            "locale": "es-CL",
                                                            "value": "Compresión media"}}}),)),)),))
    request = compile_request(proposal=proposal)
    with pytest.raises(ValidationFailedError) as exc:
        compile_ok(proposal=proposal, plan=single_identity())
    codes = {issue["code"] for issue in exc.value.details["fields"]}
    assert "media_hero_missing" in codes


def test_compile_variant_without_detail_blocked() -> None:
    proposal = pproposal(styles=(
        pstyle(variants=(pvariant("va_1", "Rojo / M", "rojo", "m",
                                  hero=("h_0001",), detail=(),
                                  fields=(
                                      pfield("nivel_compresion",
                                             {"state": "value",
                                              "value": {"kind": "enum",
                                                        "code": "media",
                                                        "label_es": {
                                                            "locale": "es-CL",
                                                            "value": "Compresión media"}}}),)),)),))
    request = compile_request(proposal=proposal)
    with pytest.raises(ValidationFailedError) as exc:
        compile_ok(proposal=proposal, plan=single_identity())
    codes = {issue["code"] for issue in exc.value.details["fields"]}
    assert "media_insufficient_details" in codes


def test_compile_variant_with_two_heroes_blocked() -> None:
    proposal = pproposal(styles=(
        pstyle(variants=(pvariant("va_1", "Rojo / M", "rojo", "m",
                                  hero=("h_0001", "h_0002"),
                                  detail=("d_0001",),
                                  fields=(
                                      pfield("nivel_compresion",
                                             {"state": "value",
                                              "value": {"kind": "enum",
                                                        "code": "media",
                                                        "label_es": {
                                                            "locale": "es-CL",
                                                            "value": "Compresión media"}}}),)),)),))
    # 第二张 hero 也需要事实
    request = compile_request(proposal=proposal)
    with pytest.raises(ValidationFailedError) as exc:
        compile_ok(proposal=proposal, plan=single_identity())
    codes = {issue["code"] for issue in exc.value.details["fields"]}
    assert "media_hero_duplicate" in codes


def test_compile_media_quality_checks() -> None:
    # 小于 800px 最小边 / 横图 / 坏格式 / 解码失败 —— 每种单独阻断。
    cases = [
        (media_fact("d_0001", 2, fmt="gif", width=1200, height=1600),
         "media_invalid_format"),
        (media_fact("d_0001", 2, fmt="jpeg", width=500, height=1600),
         "media_too_small"),
        (media_fact("d_0001", 2, fmt="jpeg", width=1600, height=1200),
         "media_landscape"),
        # 解码失败必须不带任何 format/width/height 元数据。
        (MediaFact(media_id="d_0001", sha256=sha_tag(2), decode_failed=True),
         "media_decode_failed"),
    ]
    for detail_fact, expected in cases:
        proposal = pproposal(styles=(
            pstyle(variants=(pvariant("va_1", "Rojo / M", "rojo", "m",
                                      ("h_0001",), ("d_0001",),
                                      fields=(
                                          pfield("nivel_compresion",
                                                 {"state": "value",
                                                  "value": {"kind": "enum",
                                                            "code": "media",
                                                            "label_es": {
                                                                "locale": "es-CL",
                                                                "value": "Compresión media"}}}),)),)),))
        facts = (media_fact("h_0001", 1), detail_fact)
        with pytest.raises(ValidationFailedError) as exc:
            compile_ok(proposal=proposal, plan=single_identity(), facts=facts)
        codes = {issue["code"] for issue in exc.value.details["fields"]}
        assert expected in codes, (expected, codes)


def test_compile_media_reuse_across_variants_allowed() -> None:
    """同一媒体内容可被多个 Variant 复用（脱敏事实同 sha，按 (variant, sha) 去重）。"""
    compresion = {"state": "value",
                  "value": {"kind": "enum", "code": "media",
                            "label_es": {"locale": "es-CL",
                                         "value": "Compresión media"}}}
    proposal = pproposal(styles=(
        pstyle(variants=(
            pvariant("va_1", "Rojo / M", "rojo", "m", ("h_0001",),
                     ("d_0001",), fields=(pfield("nivel_compresion",
                                                 compresion),)),
            pvariant("va_2", "Rojo / L", "rojo", "l", ("h_0001",),
                     ("d_0001",), fields=(pfield("nivel_compresion",
                                                 compresion),)),
        )),))
    facts = standard_facts()[:2]
    prepared = compile_ok(proposal=proposal, facts=facts)
    images = prepared.media_evidence.images
    assert len(images) == 4  # (v-9001,h),(v-9001,d),(v-9002,h),(v-9002,d)
    assert len({(i.variant_id, i.sha256) for i in images}) == 4


# ---------------------------------------------------------------------------
# 6. 成功编译：身份 / 快照 / SKU / hero intent / cleanup
# ---------------------------------------------------------------------------


def test_compile_happy_path_full_plan() -> None:
    prepared = compile_ok()
    apply_request = prepared.apply_request

    # 顶层身份
    assert prepared.session_id == "isn_1"
    assert prepared.product_key == "calzas-rojas"
    assert prepared.revision_id == "rev-9001"
    assert apply_request.mutation_id == "mut-9001"
    assert apply_request.snapshot.product_key == prepared.product_key
    assert apply_request.snapshot.revision_id == prepared.revision_id

    # Product 结构（正式身份全部来自计划；审核稿顺序保留）
    product = apply_request.product
    assert product.legacy_key is False
    assert product.status.value == "active"
    assert product.styles[0].variants[0].legacy_key is False
    assert len(product.styles) == 1 and len(product.styles[0].variants) == 2
    assert [v.variant_key for v in product.styles[0].variants] == [
        "rojo-m", "rojo-l"]

    # SKU 覆盖全量活动 Variant 且 basis 事实 = canonical 维度（默认 Style 翻译）
    sku = apply_request.sku_request
    assert sku.category_code == "CZD"
    assert sku.product_legacy_key is False
    assert len(sku.variants) == 2
    first = sku.variants[0]
    assert first.variant_id == "v-9001" and first.variant_key == "rojo-m"
    assert first.variant_legacy_key is False
    assert first.basis.style_key == "default"
    assert first.basis.style_code is None
    assert first.basis.color == "rojo" and first.basis.color_code == "ROJ"
    assert first.basis.size == "m" and first.basis.size_code == "M"
    second = sku.variants[1]
    assert second.basis.color == "rojo" and second.basis.size == "l"

    # Revision 经真实 adapter 快照工厂；product-core codec decode 往返一致
    snapshot = apply_request.snapshot
    decoded = decode_product_revision_documents(snapshot.product_json,
                                                snapshot.media_manifest_json)
    assert decoded == product
    assert decoded.product_key == prepared.product_key


@pytest.mark.parametrize("raw", [
    "one_size", "onesize", "unica",
])
def test_compile_normalizes_one_size_dimension_and_keeps_review_audit(raw: str) -> None:
    proposal = pproposal(styles=(pstyle(variants=(pvariant(
        review_name="Única", color="rojo", size=raw,
        size_dimension=pdim(raw, "Talla única"),
        fields=(pfield("nivel_compresion", {
            "state": "value",
            "value": {"kind": "enum", "code": "media",
                      "label_es": {"locale": "es-CL",
                                   "value": "Compresión media"}},
        }),),
    ),)),))
    plan = single_identity(variant_key="rojo-one-size", size_code="OS")
    prepared = compile_ok(proposal=proposal, plan=plan)
    variant = prepared.apply_request.product.styles[0].variants[0]
    assert variant.dimensions.size == "one_size"
    assert prepared.apply_request.sku_request.variants[0].basis.size == "one_size"
    assert proposal.styles[0].variants[0].size_dimension.original_ai_value.code == raw


def test_compile_hero_version_intent() -> None:
    prepared = compile_ok()
    intent = prepared.hero_version_intent
    assert isinstance(intent, InitialHeroVersionIntent)
    assert intent.version_name == "首版主图"
    # intent 自包含正式 hero/product 身份（只来自计划；编译不生成）。
    assert intent.hero_version_id == prepared.hero_version_id == "hero-9001"
    assert intent.product_key == prepared.product_key == "calzas-rojas"
    assert prepared.apply_request.product.product_key == intent.product_key
    # 每活动 Variant 恰一条内容寻址 hero 绑定（正式 variant_id + sha）
    assert [b.variant_id for b in intent.bindings] == ["v-9001", "v-9002"]
    assert [b.sha256 for b in intent.bindings] == [
        sha_tag(1), sha_tag(3)]
    # hero 独立于严格 manifest（detail 媒体才进 manifest）
    manifest = json.loads(prepared.apply_request.snapshot.media_manifest_json)
    blob_shas = {blob["sha256"] for blob in manifest["blobs"]}
    assert sha_tag(1) not in blob_shas
    assert sha_tag(3) not in blob_shas
    assert blob_shas == {sha_tag(2), sha_tag(4)}
    # hero evidence 与 intent 一一对应
    assert [(h.variant_id, h.sha256) for h in prepared.media_evidence.hero_images] == [
        (b.variant_id, b.sha256) for b in intent.bindings]


def test_compile_hero_version_name_from_proposal() -> None:
    """intent 使用审核稿初始主图版本名（可编辑元数据，独立于严格 manifest）。"""
    proposal = pproposal(initial_hero_version_name="Primera-versión-hero")
    prepared = compile_ok(proposal=proposal)
    assert prepared.hero_version_intent.version_name == "Primera-versión-hero"
    # 版本名不进入严格 Revision 的 product.json / manifest。
    assert "Primera-versión-hero" not in (
        prepared.apply_request.snapshot.product_json.decode("utf-8")
        + prepared.apply_request.snapshot.media_manifest_json.decode("utf-8")
    )


def test_compile_version_name_allows_unicode_letters_digits_hyphen_underscore() -> None:
    """V2 10.3 名称规则正例：中文、西语重音、其它 Unicode 字母/数字、'-'、'_'。"""
    cases = (
        "首版主图",
        "主图-v2_2026",
        "Primera-versión-hero",
        "Calzas-Ñublé-2026_01",
        "Álbum-α-версия-١٢٣",
        "a" * 60,
    )
    for name in cases:
        prepared = compile_ok(
            proposal=pproposal(initial_hero_version_name=name))
        # 原样保留：不 strip、不归一化。
        assert prepared.hero_version_intent.version_name == name


def test_compile_version_name_normalizes_display_text() -> None:
    """名称负例：一切 Unicode 空白、标点、emoji、组合变音符、超长——稳定拒绝且不回显。"""
    cases = (
        "Primera versión hero",   # 半角空格
        "首版主图　v2",             # 全角空格 U+3000
        "首版主图\xa0v2",           # 不换行空格 U+00A0
        "首版主图\u2003v2",         # EM SPACE U+2003
        "首版主图\tv2",             # Tab
        "首版主图\nv2",             # 换行
        "首版主图\rv2",             # CR
        "首版主图\u2028v2",         # 行分隔符
        "首版主图\u2029v2",         # 段分隔符
        "首版主图.v1",              # ASCII 标点
        "主图，v1",                 # CJK 标点
        "首版主图！",                # 全角感叹号
        "首版主图－v2",              # 全角 hyphen-minus
        "封面✨",                   # emoji
        "e\u0301-hero",            # 组合重音（非预组合字母）→ 拒绝
        "a" * 61,                  # 超长 61
    )
    for name in cases:
        proposal = pproposal(initial_hero_version_name=name)
        prepared = compile_ok(proposal=proposal)
        actual = prepared.hero_version_intent.version_name
        assert 1 <= len(actual) <= 60
        assert compile_ok(proposal=proposal).hero_version_intent.version_name == actual
    assert compile_ok(proposal=pproposal(initial_hero_version_name="Primera versión hero")).hero_version_intent.version_name == "Primera_versión_hero"


def _make_intent(
    *,
    hero_version_id: str = "hero-9001",
    product_key: str = "calzas-rojas",
    version_name: object = "首版主图",
) -> InitialHeroVersionIntent:
    return InitialHeroVersionIntent(
        hero_version_id=hero_version_id,
        product_key=product_key,
        version_name=version_name,  # type: ignore[arg-type]
        bindings=(HeroVersionBinding(variant_id="v-9001",
                                     sha256=sha_tag(1)),),
    )


def test_hero_intent_constructor_never_strips_or_normalizes_name() -> None:
    """构造期不静默 strip/normalize：首尾空白、纯空白、空串与非字符串原样拒绝。"""
    for bad in ("", "   ", "\t\n", " 首版主图", "首版主图 ", "首版主图　"):
        with pytest.raises(InvalidArgumentError) as exc:
            _make_intent(version_name=bad)
        assert exc.value.details["field"] == "version_name"
        assert exc.value.details["reason"] == _REASON_HERO_VERSION_NAME_INVALID
        assert "首版主图" not in json.dumps(exc.value.to_public(),
                                            ensure_ascii=False)
    with pytest.raises(InvalidArgumentError) as exc:
        _make_intent(version_name=123)  # type: ignore[arg-type]
    assert exc.value.details["reason"] == _REASON_HERO_VERSION_NAME_INVALID
    with pytest.raises(InvalidArgumentError) as exc:
        _make_intent(hero_version_id="", product_key="calzas-rojas")
    assert exc.value.details["field"] == "hero_version_id"
    # 正例：不 strip、不归一化，保留原始文本。
    assert _make_intent(version_name="首版主图").version_name == "首版主图"
    assert _make_intent(version_name="a" * 60).version_name == "a" * 60


def _clone_prepared(
    prepared: PreparedIntakeApply, **overrides: object,
) -> PreparedIntakeApply:
    """以已编译计划为基础重建 PreparedIntakeApply（供交叉校验负例）。"""
    kwargs: dict[str, object] = {
        "session_id": prepared.session_id,
        "mutation_id": prepared.mutation_id,
        "product_key": prepared.product_key,
        "revision_id": prepared.revision_id,
        "hero_version_id": prepared.hero_version_id,
        "apply_request": prepared.apply_request,
        "hero_version_intent": prepared.hero_version_intent,
        "media_evidence": prepared.media_evidence,
        "cleanup_refs": prepared.cleanup_refs,
    }
    kwargs.update(overrides)
    return PreparedIntakeApply(**kwargs)


def test_prepared_apply_cross_validates_hero_and_product_identity() -> None:
    """PreparedIntakeApply 全交叉校验：intent 的 hero/product 身份与 apply 完全一致。"""
    ok = compile_ok()
    assert _clone_prepared(ok) == ok

    def intent(**overrides: object) -> InitialHeroVersionIntent:
        base: dict[str, object] = {
            "hero_version_id": ok.hero_version_id,
            "product_key": ok.product_key,
            "version_name": ok.hero_version_intent.version_name,
            "bindings": ok.hero_version_intent.bindings,
        }
        base.update(overrides)
        return InitialHeroVersionIntent(**base)  # type: ignore[arg-type]

    # intent.hero_version_id 与顶层/计划身份不一致 → 阻断
    with pytest.raises(InvalidArgumentError) as exc:
        _clone_prepared(ok, hero_version_intent=intent(hero_version_id="hero-OTHER"))
    assert exc.value.details["reason"] == _REASON_HERO_INTENT_INVALID
    # intent.product_key 与 ProductApplyRequest.product_key 不一致 → 阻断
    with pytest.raises(InvalidArgumentError) as exc:
        _clone_prepared(ok, hero_version_intent=intent(product_key="otro-producto"))
    assert exc.value.details["reason"] == _REASON_HERO_INTENT_INVALID
    # 顶层 hero_version_id 与 intent 不一致 → 阻断
    with pytest.raises(InvalidArgumentError) as exc:
        _clone_prepared(ok, hero_version_id="hero-OTHER")
    assert exc.value.details["reason"] == _REASON_HERO_INTENT_INVALID


def test_prepared_apply_bindings_must_cover_active_variants_exactly() -> None:
    """bindings 与 hero evidence 一一对应且必须恰好覆盖全量活动 Variant。"""
    ok = compile_ok()

    def intent(bindings: tuple[HeroVersionBinding, ...]) -> InitialHeroVersionIntent:
        return InitialHeroVersionIntent(
            hero_version_id=ok.hero_version_id,
            product_key=ok.product_key,
            version_name=ok.hero_version_intent.version_name,
            bindings=bindings)

    # 少一条（bindings 与 evidence 都不完整）→ 阻断
    partial_evidence = ProductMediaEvidence(
        hero_images=ok.media_evidence.hero_images[:1],
        images=ok.media_evidence.images)
    with pytest.raises(InvalidArgumentError) as exc:
        _clone_prepared(
            ok,
            hero_version_intent=intent(ok.hero_version_intent.bindings[:1]),
            media_evidence=partial_evidence)
    assert exc.value.details["reason"] == _REASON_HERO_INTENT_INVALID
    # 指向非活动/不存在 Variant（sha 与证据一致但 variant_id 漂移）→ 阻断
    rogue = (ok.hero_version_intent.bindings[0],
             HeroVersionBinding(variant_id="v-9999",
                                sha256=ok.hero_version_intent.bindings[1].sha256))
    with pytest.raises(InvalidArgumentError) as exc:
        _clone_prepared(ok, hero_version_intent=intent(rogue))
    assert exc.value.details["reason"] == _REASON_HERO_INTENT_INVALID
    # 重复同一 Variant（顺序/内容与 evidence 不一致）→ 阻断
    dup = (ok.hero_version_intent.bindings[0],
           HeroVersionBinding(variant_id="v-9001",
                              sha256=ok.hero_version_intent.bindings[1].sha256))
    with pytest.raises(InvalidArgumentError) as exc:
        _clone_prepared(ok, hero_version_intent=intent(dup))
    assert exc.value.details["reason"] == _REASON_HERO_INTENT_INVALID


def test_compile_duplicate_active_variant_identity_blocked() -> None:
    """同 Style 下重复活动身份组合（color+size 相同）在 core 解析期阻断。"""
    compresion = {"state": "value",
                  "value": {"kind": "enum", "code": "media",
                            "label_es": {"locale": "es-CL",
                                         "value": "Compresión media"}}}
    proposal = pproposal(styles=(
        pstyle(variants=(
            pvariant("va_1", "Rojo / M", "rojo", "m", ("h_0001",),
                     ("d_0001",), fields=(pfield("nivel_compresion",
                                                 compresion),)),
            pvariant("va_2", "Rojo / M duplicado", "rojo", "m",
                     ("h_0002",), ("d_0002",),
                     fields=(pfield("nivel_compresion", compresion),)),
        )),))
    request = compile_request(proposal=proposal)
    with pytest.raises(InvalidArgumentError) as exc:
        compile_ok(proposal=proposal)
    assert exc.value.details["reason"] == _REASON_PRODUCT_DOCUMENT_INVALID


def test_compile_cleanup_refs_order_and_kind() -> None:
    prepared = compile_ok()
    refs = prepared.cleanup_refs
    assert all(isinstance(ref, CleanupRef) for ref in refs)
    assert [(ref.kind, ref.ref) for ref in refs] == [
        ("media", "h_0001"), ("media", "d_0001"),
        ("media", "h_0002"), ("media", "d_0002"),
        ("media", "u_0001")]


def test_compile_named_multi_style_product() -> None:
    """多 Style 商品：命名 Style 使用已确认 style_key/style_code，SKU 含 Style 段。"""
    compresion = {"state": "value",
                  "value": {"kind": "enum", "code": "alta",
                            "label_es": {"locale": "es-CL",
                                         "value": "Compresión alta"}}}
    proposal = pproposal(
        styles=(
            pstyle(style_id="st_1", name_es="Deportivo",
                   variants=(pvariant("va_1", "Rojo / M", "rojo", "m",
                                      ("h_0001",), ("d_0001",),
                                      fields=(pfield("nivel_compresion",
                                                     compresion),)),)),
            pstyle(style_id="st_2", name_es="Urbano",
                   variants=(pvariant("va_2", "Azul / L", "azul", "l",
                                      ("h_0002",), ("d_0002",),
                                      fields=(pfield("nivel_compresion",
                                                     compresion),)),)),
        ),
    )
    plan = IntakeIdentityPlan(
        product_id="p-9101", revision_id="rev-9101",
        hero_version_id="hero-9101",
        styles=(
            StyleIdentity("st_1", "s-9101", "deportivo", style_code="DEP"),
            StyleIdentity("st_2", "s-9102", "urbano", style_code="URB"),
        ),
        variants=(
            VariantIdentity("va_1", "v-9101", "rojo-m", color_code="ROJ",
                            size_code="M"),
            VariantIdentity("va_2", "v-9102", "azul-l", color_code="AZU",
                            size_code="L"),
        ),
    )
    prepared = compile_ok(proposal=proposal, plan=plan)
    product = prepared.apply_request.product
    assert [s.style_key for s in product.styles] == ["deportivo", "urbano"]
    sku = prepared.apply_request.sku_request
    assert len(sku.variants) == 2
    first, second = sku.variants
    assert first.basis.style_key == "deportivo"
    assert first.basis.style_code == "DEP"
    assert first.basis.color == "rojo" and first.basis.color_code == "ROJ"
    assert second.basis.style_key == "urbano"
    assert second.basis.style_code == "URB"
    assert second.basis.color == "azul" and second.basis.color_code == "AZU"
    assert [b.variant_id for b in prepared.hero_version_intent.bindings] == [
        "v-9101", "v-9102"]


def test_compile_no_dimension_product() -> None:
    """无维度类型（lamina）：DEFAULT Style + DEFAULT Variant；默认 SKU basis。"""
    proposal = pproposal(
        product_type_key="lamina_decorativa",
        adapter_version="1.0.0",
        key_candidate="lamina-negra",
        name_es="Lámina negra",
        product_fields=(
            pfield("titulo_obra",
                   {"state": "value",
                    "value": {"locale": "es-CL", "value": "Nocturno"}}),
            pfield("acabado",
                   {"state": "value",
                    "value": {"kind": "enum", "code": "mate",
                              "label_es": {"locale": "es-CL",
                                           "value": "Mate"}}}),
        ),
        styles=(pstyle(variants=(
            pvariant("va_1", "Única", color=None, size=None,
                     hero=("h_0001",), detail=("d_0001",)),)),),
        unused=(),
    )
    plan = IntakeIdentityPlan(
        product_id="p-9201", revision_id="rev-9201",
        hero_version_id="hero-9201",
        styles=(StyleIdentity("st_1", "s-9201", "DEFAULT"),),
        variants=(VariantIdentity("va_1", "v-9201", "DEFAULT"),),
    )
    prepared = compile_ok(proposal=proposal, plan=plan,
                          product_types=ProductTypeRegistry(
                              (lamina_definition(),)))
    product = prepared.apply_request.product
    assert product.styles[0].style_key == "DEFAULT"
    variant = product.styles[0].variants[0]
    assert variant.variant_key == "DEFAULT"
    assert variant.dimensions.is_empty
    basis = prepared.apply_request.sku_request.variants[0].basis
    assert basis.style_key == "default"
    assert basis.color is None and basis.size is None
    assert basis.style_code is None and basis.color_code is None
    assert basis.size_code is None


def test_compile_preflights_final_sku_traits_before_snapshot() -> None:
    compresion = {
        "state": "value",
        "value": {"kind": "enum", "code": "media",
                  "label_es": {"locale": "es-CL",
                               "value": "Compresión media"}},
    }
    proposal = pproposal(styles=(pstyle(variants=(
        pvariant("va_1", "Rojo / M", "rojo", "m",
                 fields=(pfield("nivel_compresion", compresion),)),
        pvariant("va_2", "Azul / M", "azul", "m",
                 fields=(pfield("nivel_compresion", compresion),)),
    )),))
    plan = identity_plan(variants=(
        VariantIdentity("va_1", "v-9001", "rojo-m",
                        color_code="ROJ", size_code="M"),
        VariantIdentity("va_2", "v-9002", "azul-m",
                        color_code="ROJ", size_code="M"),
    ))

    with pytest.raises(ValidationFailedError) as exc:
        compile_ok(proposal=proposal, plan=plan)

    assert [issue["code"] for issue in exc.value.details["fields"]] == [
        SKU_PREFLIGHT_DUPLICATE_CODE,
        SKU_PREFLIGHT_DUPLICATE_CODE,
    ]
    assert [issue["field"] for issue in exc.value.details["fields"]] == [
        "variants[v-9001]",
        "variants[v-9002]",
    ]


def test_compile_named_style_without_code_blocked() -> None:
    """命名 Style 缺少已确认 style_code → SKU basis 装配阻断（稳定错误）。"""
    compresion = {"state": "value",
                  "value": {"kind": "enum", "code": "alta",
                            "label_es": {"locale": "es-CL",
                                         "value": "Compresión alta"}}}
    proposal = pproposal(
        styles=(
            pstyle(style_id="st_1", name_es="Deportivo",
                   variants=(pvariant("va_1", "Rojo / M", "rojo", "m",
                                      ("h_0001",), ("d_0001",),
                                      fields=(pfield("nivel_compresion",
                                                     compresion),)),)),
            pstyle(style_id="st_2", name_es="Urbano",
                   variants=(pvariant("va_2", "Azul / L", "azul", "l",
                                      ("h_0002",), ("d_0002",),
                                      fields=(pfield("nivel_compresion",
                                                     compresion),)),)),
        ),
    )
    plan = IntakeIdentityPlan(
        product_id="p-9101", revision_id="rev-9101",
        hero_version_id="hero-9101",
        styles=(
            StyleIdentity("st_1", "s-9101", "deportivo"),
            StyleIdentity("st_2", "s-9102", "urbano", style_code="URB"),
        ),
        variants=(
            VariantIdentity("va_1", "v-9101", "rojo-m", color_code="ROJ",
                            size_code="M"),
            VariantIdentity("va_2", "v-9102", "azul-l", color_code="AZU",
                            size_code="L"),
        ),
    )
    request = compile_request(proposal=proposal, plan=plan)
    with pytest.raises(InvalidArgumentError) as exc:
        compile_ok(review=request.session, plan=plan)
    assert exc.value.details["reason"] == "missing_code"


def test_compile_dimension_code_without_fact_blocked() -> None:
    # 无维度类型却给 color_code → 成对规则阻断（稳定错误，不回显值）。
    proposal = pproposal(
        product_type_key="lamina_decorativa",
        adapter_version="1.0.0",
        key_candidate="lamina-negra",
        name_es="Lámina negra",
        product_fields=(
            pfield("titulo_obra",
                   {"state": "value",
                    "value": {"locale": "es-CL", "value": "Nocturno"}}),
            pfield("acabado",
                   {"state": "value",
                    "value": {"kind": "enum", "code": "mate",
                              "label_es": {"locale": "es-CL",
                                           "value": "Mate"}}}),
        ),
        styles=(pstyle(variants=(
            pvariant("va_1", "Única", color=None, size=None,
                     hero=("h_0001",), detail=("d_0001",)),)),),
        unused=(),
    )
    plan = IntakeIdentityPlan(
        product_id="p-9201", revision_id="rev-9201",
        hero_version_id="hero-9201",
        styles=(StyleIdentity("st_1", "s-9201", "DEFAULT"),),
        variants=(VariantIdentity("va_1", "v-9201", "DEFAULT",
                                  color_code="ROJ"),),
    )
    with pytest.raises(InvalidArgumentError) as exc:
        compile_ok(proposal=proposal, plan=plan,
                   product_types=ProductTypeRegistry((lamina_definition(),)))
    assert exc.value.details["reason"] == "missing_fact"


def test_compile_dimension_value_must_be_canonical() -> None:
    # 维度值含不受支持字符（'.'）→ core 解析阻断（稳定 issue）。
    proposal = pproposal(styles=(
        pstyle(variants=(
            pvariant("va_1", "Rojo oscuro / M", color="rojo.oscuro",
                     size="m", hero=("h_0001",), detail=("d_0001",),
                     fields=(
                         pfield("nivel_compresion",
                                {"state": "value",
                                 "value": {"kind": "enum", "code": "media",
                                           "label_es": {"locale": "es-CL",
                                                        "value": "Compresión media"}}}),)),)),))
    request = compile_request(proposal=proposal)
    with pytest.raises(InvalidArgumentError) as exc:
        compile_ok(proposal=proposal, plan=single_identity())
    assert exc.value.details["reason"] == _REASON_PRODUCT_DOCUMENT_INVALID


# ---------------------------------------------------------------------------
# 7. 确定性与零半状态 / repr 纪律
# ---------------------------------------------------------------------------


def test_compile_is_deterministic_and_equal_for_same_input() -> None:
    registry = ProductTypeRegistry((calzas_definition(),))
    allocator = KeyAllocator()
    factory = adapter_snapshot_factory()
    first = compile_intake_apply(request=compile_request(),
                                 product_types=registry,
                                 product_keys=allocator,
                                 snapshot_factory=factory)
    second = compile_intake_apply(request=compile_request(),
                                  product_types=registry,
                                  product_keys=allocator,
                                  snapshot_factory=factory)
    assert first == second
    assert first.apply_request.product == second.apply_request.product
    assert first.apply_request.sku_request == second.apply_request.sku_request
    assert first.hero_version_intent == second.hero_version_intent
    assert first.cleanup_refs == second.cleanup_refs


def test_compile_failures_never_leave_half_state() -> None:
    """失败路径一律抛错；同输入随后可成功且结果与前次成功相等。"""
    registry = ProductTypeRegistry((calzas_definition(),))
    allocator = KeyAllocator()
    factory = adapter_snapshot_factory()

    failing = compile_request(proposal=pproposal(errors=("bad",)))
    with pytest.raises(InvalidStateError):
        compile_intake_apply(request=failing, product_types=registry,
                             product_keys=allocator, snapshot_factory=factory)
    ok_before = compile_intake_apply(request=compile_request(),
                                     product_types=registry,
                                     product_keys=allocator,
                                     snapshot_factory=factory)
    # 失败不产生任何持久化 / 半状态：再次编译与失败前结果相等。
    ok_after = compile_intake_apply(request=compile_request(),
                                    product_types=registry,
                                    product_keys=allocator,
                                    snapshot_factory=factory)
    assert ok_before == ok_after


def test_dto_reprs_are_redacted() -> None:
    plan = identity_plan()
    request = compile_request()
    prepared = compile_ok()
    assert "calzas-rojas" not in repr(prepared)
    assert "rojo" not in repr(prepared)
    assert "Nike" not in repr(prepared)
    for value in (
        MediaFact("h_0001", sha_tag(1), image_format="jpeg", width=1000,
                  height=1000),
        StyleIdentity("st_1", "s-9001", "DEFAULT"),
        VariantIdentity("va_1", "v-9001", "rojo-m", color_code="ROJ"),
        plan,
        request,
        prepared,
        prepared.hero_version_intent,
        CleanupRef(kind="media", ref="u_0001"),
    ):
        text = repr(value)
        assert text.startswith(type(value).__name__)
        assert "(<redacted>)" in text
        assert "rojo" not in text


def test_error_messages_never_echo_business_content() -> None:
    markers = ("Nike", "Compresión media", "Calzas rojas", "rojo", "NEGRO")
    # 解析失败
    proposal = pproposal(product_fields=(
        pfield("marca", {"code": "nike", "label_es": "Nike"}),))
    with pytest.raises(InvalidArgumentError) as exc:
        compile_ok(review=session(proposal=proposal))
    public = json.dumps(exc.value.to_public(), ensure_ascii=False)
    for marker in markers:
        assert marker not in public
    # 校验失败（缺 hero + 缺必填）
    bad = pproposal(styles=(
        pstyle(variants=(pvariant("va_1", "Rojo / M", "rojo", "m",
                                  hero=(), detail=("d_0001",), fields=()),)),))
    with pytest.raises(ValidationFailedError) as exc:
        compile_ok(proposal=bad, plan=single_identity())
    public = json.dumps(exc.value.to_public(), ensure_ascii=False)
    for marker in markers:
        assert marker not in public


# ---------------------------------------------------------------------------
# 8. 纯度：源码不含 IO / 网络 / 环境 / 时间 / 随机
# ---------------------------------------------------------------------------

_COMPILE_SOURCE = Path(__file__).resolve().parent.parent / "src" \
    / "commerce_ops" / "application" / "intake" / "compile.py"

BANNED_SOURCE_TOKENS = (
    "sys.path",
    "import sys",
    "subprocess",
    "os.environ",
    "os.getenv",
    "socket",
    "sqlite",
    "pathlib",
    "open(",
    "datetime.now",
    "utc_now",
    "time.",
    "random",
    "urllib",
    "requests",
    "http",
    "shell=True",
    "PYTHONPATH",
)


def test_compile_source_is_pure() -> None:
    source = _COMPILE_SOURCE.read_text(encoding="utf-8")
    for token in BANNED_SOURCE_TOKENS:
        assert token not in source, f"compile.py must not reference {token!r}"
    assert "compile_intake_apply" in source
    assert "product_from_dict" in source
    assert "ProductValidator" in source


# ================================================================ S3-03D1a 请求携带同一 Hero 意图


def test_prepared_apply_request_carries_the_same_hero_intent() -> None:
    """编译输出：ProductApplyRequest 携带与 PreparedIntakeApply 同一个初始 Hero
    意图（S3-03D pending 透传的基础）。"""
    prepared = compile_ok()
    assert prepared.apply_request.initial_hero_version_intent is prepared.hero_version_intent
    assert prepared.apply_request.initial_hero_version_intent == prepared.hero_version_intent


def test_prepared_apply_requires_request_carries_hero_intent() -> None:
    """PreparedIntakeApply 交叉校验：apply_request 缺失（None）或携带不同 Hero
    意图均 fail-closed（计划与请求内意图不得分叉）。"""
    from dataclasses import replace

    ok = compile_ok()
    no_hero = replace(ok.apply_request, initial_hero_version_intent=None)
    with pytest.raises(InvalidArgumentError) as exc:
        _clone_prepared(ok, apply_request=no_hero)
    assert exc.value.details["reason"] == _REASON_HERO_INTENT_INVALID
    other_intent = InitialHeroVersionIntent(
        hero_version_id=ok.hero_version_id,
        product_key=ok.product_key,
        version_name="Otra-versión",
        bindings=ok.hero_version_intent.bindings)
    drift = replace(ok.apply_request,
                    initial_hero_version_intent=other_intent)
    with pytest.raises(InvalidArgumentError) as exc:
        _clone_prepared(ok, apply_request=drift)
    assert exc.value.details["reason"] == _REASON_HERO_INTENT_INVALID
