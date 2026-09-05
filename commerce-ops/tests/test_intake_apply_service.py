"""IntakeApplyService（S3-03D）定向单元测试（commerce-ops/tests；全部内存 fake）。

覆盖（细化合同 §7.2/§7.3 + 任务合同验收点，服务层行为；compile/review 的
深层面已在既有测试覆盖）：

- 公开面：``IntakeApplyCommand`` / ``IntakeApplyResult`` /
  ``IntakeApplyResultStatus`` / ``IntakeTemporaryStorage`` /
  ``IntakeApplyService`` / ``compute_intake_apply_plan_sha256``；结果只含
  session_id/status/product_key/revision_id/hero_version_id/mutation_id/
  cleanup_warning，repr 不泄漏内容。
- 前置门禁：Viewer（无 PRODUCT_WRITE）、缺失幂等键、明显非法输入与维护只读
  拒绝都在**任何 Session IO 前**发生（repo.get 不被调用）。
- REVIEW 首次路径：expected_version 检查 → 纯 compile → 采用媒体按 Proposal
  顺序去重、从临时区各读取一次、实际 bytes SHA-256 与 MediaFact 严格核对 →
  计划哈希 → begin_apply + 原版本一次 CAS → 幂等 put → executor；任一媒体
  预检失败 Session/Blob/Product 零写入（缺媒体 / 哈希不符 / 类型违约）。
- 计划哈希：schema 标识 + snapshot 两项内容哈希 + 完整 SKU/Hero canonical
  intent + Mutation intent/ExecutionContext 全字段（复用既有 codec）；代表性
  字段变动（product 内容、mutation/context、hero 身份、SKU 代码、change_reason、
  idempotency）改变哈希。
- APPLYING 重试：固定 allocator 重建同一计划并逐字节核对检查点哈希；错误
  mutation/idempotency/身份或计划漂移拒绝且**不调用原 allocator**；pending
  recovery 只经 recover_one 后由同一 executor 严格重放；恢复失败/NEEDS_REVIEW
  保留 APPLYING 与全部临时资料。
- Product COMPLETED 后 CAS APPLIED；并发 CAS 只接受同 mutation/计划的 APPLIED
  （不覆盖并发状态）。先单独 CAS 清空 input_text 再 cleanup_session；文本 CAS
  失败不清理临时资料；清理失败只置 cleanup_warning 且 APPLIED 重放可完成清理；
  重放路径不 compile、不读/写 Blob、不执行 Product Apply、不分配 ID。

只使用内存 fake（固定时间、内容派生 sha256）；不触碰正式 state / secrets /
媒体 / 网络 / 数据库。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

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
from core.v2.fields import FormalText

from commerce_ops.adapters.product_core.revision_adapter import (
    ProductCoreRevisionAdapter,
)
from commerce_ops.application.contracts import (
    ExecutionContext,
    MutationStatus,
    Source,
)
from commerce_ops.application.contracts.errors import (
    ConfigurationError,
    ConflictError,
    ErrorCode,
    IdempotencyConflictError,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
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
    ProposalDimension,
    ProposalDraft,
    ProposalField,
    begin_apply,
    compute_intake_apply_plan_sha256,
    mark_applied,
)
from commerce_ops.application.intake.apply import (
    IntakeApplyCommand,
    IntakeApplyResult,
    IntakeApplyResultStatus,
    IntakeApplyService,
    IntakeTemporaryStorage,
)
from commerce_ops.application.intake.compile import (
    IntakeCompileRequest,
    IntakeIdentityPlan,
    MediaFact,
    PreparedIntakeApply,
    StyleIdentity,
    VariantIdentity,
    compile_intake_apply,
)
from commerce_ops.application.product.apply import (
    PRODUCT_APPLY_OPERATION,
    ProductApplyRequest,
    ProductApplyResult,
)

UTC = timezone.utc
T0 = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
T1 = datetime(2026, 9, 5, 8, 1, 0, tzinfo=UTC)
T2 = datetime(2026, 9, 5, 8, 2, 0, tzinfo=UTC)
T3 = datetime(2026, 9, 5, 8, 3, 0, tzinfo=UTC)
T4 = datetime(2026, 9, 5, 8, 4, 0, tzinfo=UTC)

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

_SECRET_MARKER = "texto-original-secreto"


def _canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _es(text: str) -> FormalText:
    return FormalText(text)


def _pol(scope: FieldScope, required: bool, *allowed: FieldState) -> ScopeFieldPolicy:
    return ScopeFieldPolicy(scope=scope, required=required,
                            allowed_states=frozenset(allowed))


def _field(
    key: str, field_type: FieldType, constraints: object, *,
    label_es: str, label_zh: str,
    policies: tuple[ScopeFieldPolicy, ...],
) -> FieldDefinition:
    return FieldDefinition(
        field_key=key, field_type=field_type, constraints=constraints,
        label_es=_es(label_es), label_zh=label_zh, explanation_zh="说明",
        scope_policies=policies)


def calzas_definition() -> ProductTypeDefinition:
    fields = (
        _field("marca", FieldType.TEXT, TextConstraint(max_length=120),
               label_es="Marca", label_zh="品牌",
               policies=(_pol(FieldScope.PRODUCT, True),)),
        _field(
            "nivel_compresion", FieldType.ENUM,
            EnumConstraint(options=(
                EnumOptionDefinition(code="baja", label_es=_es("Baja")),
                EnumOptionDefinition(code="media", label_es=_es("Media")),
                EnumOptionDefinition(code="alta", label_es=_es("Alta")),
            )),
            label_es="Nivel de compresión", label_zh="压缩等级",
            policies=(_pol(FieldScope.VARIANT, True),),
        ),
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


# ---------------------------------------------------------------------------
# 审核稿 / 会话 / 计划 / 事实助手
# ---------------------------------------------------------------------------


def _evidence() -> EvidenceItem:
    return EvidenceItem(evidence_type="image",
                        source_id="sha_" + "a" * 62, summary_zh="主图颜色")


def _pfield(key: str, doc: object) -> ProposalField:
    text = _canon(doc)
    return ProposalField(
        field_key=key, value_json=text, original_ai_value_json=text,
        label_zh="字段", explanation_zh="说明", confidence=Confidence.HIGH,
        evidence=(_evidence(),), manually_edited=False)


def _pdim(code: str, label: str) -> ProposalDimension:
    return ProposalDimension(
        current=ControlledValue(code=code, label_es=label),
        original_ai_value=ControlledValue(code=code, label_es=label),
        confidence=Confidence.HIGH)


def _variant(
    variant_id: str = "va_1",
    review_name: str = "Rojo / M",
    color: str = "rojo",
    size: str = "m",
    hero: tuple[str, ...] = ("h_0001",),
    detail: tuple[str, ...] = ("d_0001",),
) -> DraftVariant:
    return DraftVariant(
        variant_id=variant_id,
        review_name=review_name,
        color_dimension=_pdim(color, color.capitalize()),
        size_dimension=_pdim(size, size.upper()),
        fields=(_pfield(
            "nivel_compresion",
            {"state": "value", "value": {"kind": "enum", "code": "media",
                                         "label_es": {"locale": "es-CL",
                                                      "value": "Media"}}}),),
        hero_media_ids=hero,
        detail_media_ids=detail,
    )


def _proposal(
    *,
    ai_run_id: str = "run_1",
    variants: tuple[DraftVariant, ...] | None = None,
    unused: tuple[str, ...] = ("u_0001",),
    warnings: tuple[str, ...] = (),
    errors: tuple[str, ...] = (),
    name_es: str = "Calzas rojas",
) -> ProposalDraft:
    if variants is None:
        variants = (
            _variant(),
            _variant("va_2", "Rojo / L", "rojo", "l", ("h_0002",),
                     ("d_0002",)),
        )
    return ProposalDraft(
        ai_run_id=ai_run_id,
        product_type_key="calzas_deportivas",
        adapter_version="1.0.0",
        product_key_candidate="calzas-rojas",
        name_es=name_es,
        initial_hero_version_name="首版主图",
        product_fields=(_pfield(
            "marca", {"state": "value",
                      "value": {"locale": "es-CL", "value": "Nike"}}),),
        styles=(DraftStyle(style_id="st_1", name_es="Único",
                           variants=variants),),
        unused_media_ids=unused,
        warnings=warnings,
        errors=errors,
        generated_at=T1,
    )


def _success_audit(run_id: str = "run_1") -> AiRunAudit:
    return AiRunAudit(
        run_id=run_id, profile_summary=SUMMARY,
        status=AiRunAuditStatus.SUCCESS, started_at=T0, finished_at=T1)


def review_session(
    *,
    proposal: ProposalDraft | None = None,
    version: int = 3,
    input_text: str | None = f"input {_SECRET_MARKER}",
    session_id: str = "isn-0001",
) -> IntakeSession:
    resolved = proposal if proposal is not None else _proposal()
    return IntakeSession(
        session_id=session_id,
        created_by="user-42",
        input_manifest_json=_canon({"lang": "es-CL"}).encode("utf-8"),
        status=IntakeSessionStatus.REVIEW,
        version=version,
        proposal=resolved,
        proposal_ai_run_audit=_success_audit(resolved.ai_run_id),
        input_text=input_text,
        created_at=T0,
        updated_at=T1,
    )


def _identity_plan(
    *,
    revision_id: str = "rev-9001",
    hero_version_id: str = "hero-9001",
    product_id: str = "p-9001",
    variants: tuple[VariantIdentity, ...] | None = None,
) -> IntakeIdentityPlan:
    return IntakeIdentityPlan(
        product_id=product_id, revision_id=revision_id,
        hero_version_id=hero_version_id,
        styles=(StyleIdentity("st_1", "s-9001", "DEFAULT"),),
        variants=variants if variants is not None else (
            VariantIdentity("va_1", "v-9001", "rojo-m",
                            color_code="ROJ", size_code="M"),
            VariantIdentity("va_2", "v-9002", "rojo-l",
                            color_code="ROJ", size_code="L"),
        ),
    )


def _editor_context(*, actor: str = "alice",
                    idempotency_key: str = "ik-0001") -> ExecutionContext:
    return ExecutionContext(
        actor=actor, source=Source.WEB,
        capabilities=["read", "product.write", "ai.invoke", "pricing.write",
                      "channel.sync"],
        request_id="req-0001", idempotency_key=idempotency_key)


def media_bytes() -> dict[str, bytes]:
    return {
        "h_0001": b"hero-1-bytes",
        "d_0001": b"detail-1-bytes",
        "h_0002": b"hero-2-bytes",
        "d_0002": b"detail-2-bytes",
        "u_0001": b"unused-bytes",
    }


def _fact(media_id: str, content: bytes, *,
          fmt: str = "jpeg", width: int = 1200, height: int = 1600) -> MediaFact:
    return MediaFact(media_id=media_id, sha256=_sha(content),
                     filename=f"{media_id}.jpg", image_format=fmt,
                     width=width, height=height)


def standard_facts(contents: dict[str, bytes]) -> tuple[MediaFact, ...]:
    return tuple(_fact(media_id, contents[media_id])
                 for media_id in ("h_0001", "d_0001", "h_0002", "d_0002"))


def make_command(
    *,
    session: IntakeSession,
    identity: IntakeIdentityPlan | None = None,
    facts: tuple[MediaFact, ...] | None = None,
    contents: dict[str, bytes] | None = None,
    context: ExecutionContext | None = None,
    mutation_id: str = "mut-9001",
    warnings_confirmed: bool = False,
    change_reason: str = "入库首次商品",
    expected_version: int | None = None,
) -> IntakeApplyCommand:
    return IntakeApplyCommand(
        session_id=session.session_id,
        expected_version=(expected_version
                          if expected_version is not None
                          else session.version),
        mutation_id=mutation_id,
        context=context if context is not None else _editor_context(),
        identity_plan=identity if identity is not None else _identity_plan(),
        media_facts=facts if facts is not None else standard_facts(
            contents if contents is not None else media_bytes()),
        warnings_confirmed=warnings_confirmed,
        change_reason=change_reason,
    )


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class _NoopRevisionRepository:
    """RevisionSnapshotRepository 守卫：make_snapshot 纯内存，持久化拒绝。"""

    def plan(self, snapshot):  # pragma: no cover - 防御
        raise AssertionError("unit apply tests must not plan revisions")

    def stage(self, snapshot):  # pragma: no cover - 防御
        raise AssertionError("unit apply tests must not stage revisions")

    def get_staged(self, payload_ref):
        return None

    def promote(self, artifact):  # pragma: no cover - 防御
        raise AssertionError("unit apply tests must not promote revisions")

    def discard_staged(self, payload_ref):  # pragma: no cover - 防御
        raise AssertionError("unit apply tests must not discard revisions")

    def get(self, product_key, revision_id):
        return None


class _StepClock:
    """单调递增显式时钟（自 ``start`` 起每次读取 +1 秒），记录读取次数。"""

    def __init__(self, start: datetime = T2, step_seconds: int = 1) -> None:
        self._current = start
        self._step = step_seconds
        self.reads = 0

    def now(self) -> datetime:
        self.reads += 1
        value = self._current
        from datetime import timedelta
        self._current = self._current + timedelta(seconds=self._step)
        return value


class _AllowGate:
    def require_write_allowed(self, context: ExecutionContext,
                              operation: str) -> None:
        return None


class _DenyGate:
    def require_write_allowed(self, context: ExecutionContext,
                              operation: str) -> None:
        raise PermissionDeniedError(
            "operation is not allowed while the system is in maintenance "
            "read-only mode",
            details={"reason": "maintenance_read_only"})


class _FakeSessions:
    """内存 IntakeSessionRepository（线性 CAS + mutation_id 唯一命中）。"""

    def __init__(self) -> None:
        self._store: dict[str, IntakeSession] = {}
        self._by_mutation: dict[str, str] = {}
        self.get_count = 0
        self.save_expected_conflicts: set[int] = set()

    def create(self, session: IntakeSession) -> None:
        if session.session_id in self._store:
            raise ConflictError("duplicate session id",
                                details={"reason": "duplicate_session_id"})
        self._store[session.session_id] = session
        if session.mutation_id is not None:
            self._by_mutation[session.mutation_id] = session.session_id

    def get(self, session_id: str) -> IntakeSession | None:
        self.get_count += 1
        return self._store.get(session_id)

    def save(self, session: IntakeSession, expected_version: int) -> None:
        if expected_version in self.save_expected_conflicts:
            self.save_expected_conflicts.discard(expected_version)
            raise ConflictError("version mismatch",
                                details={"reason": "version_mismatch"})
        stored = self._store.get(session.session_id)
        if stored is None:
            raise NotFoundError("session missing",
                                details={"reason": "missing_session"})
        if stored.version != expected_version \
                or session.version != expected_version + 1:
            raise ConflictError("version mismatch",
                                details={"reason": "version_mismatch"})
        if session.mutation_id is not None \
                and session.mutation_id in self._by_mutation \
                and self._by_mutation[session.mutation_id] != session.session_id:
            raise ConflictError("duplicate mutation id",
                                details={"reason": "duplicate_mutation_id"})
        self._store[session.session_id] = session
        if session.mutation_id is not None:
            self._by_mutation[session.mutation_id] = session.session_id

    def get_by_mutation_id(self, mutation_id: str) -> IntakeSession | None:
        session_id = self._by_mutation.get(mutation_id)
        if session_id is None:
            return None
        return self._store.get(session_id)

    def store_applied(self, session: IntakeSession) -> None:
        """测试用：直接写入/替换存储中的会话（并发写者视角）。"""
        self._store[session.session_id] = session
        if session.mutation_id is not None:
            self._by_mutation[session.mutation_id] = session.session_id

    def drop(self, session_id: str) -> None:
        self._store.pop(session_id, None)


class _FakeExecutor:
    """ProductApplyExecutor 消费面 fake：记录请求并按配置返回/抛错。"""

    def __init__(self) -> None:
        self.requests: list[ProductApplyRequest] = []
        self.result: ProductApplyResult | None = None
        self.error: Exception | None = None
        self.pending_then_result: ProductApplyResult | None = None

    def execute(self, request: ProductApplyRequest) -> ProductApplyResult:
        self.requests.append(request)
        if self.error is not None:
            error = self.error
            self.error = None
            raise error
        if self.pending_then_result is not None:
            if len(self.requests) == 1:
                raise InvalidStateError(
                    "mutation is pending and will be completed by the "
                    "recovery service",
                    details={"reason": "pending_recovery_required"})
            result = self.pending_then_result
            self.pending_then_result = None
            return result
        assert self.result is not None, "fake executor result not configured"
        return self.result


class _PendingTwiceExecutor:
    """executor 一直报告 pending（恢复失败场景）。"""

    def __init__(self) -> None:
        self.requests: list[object] = []

    def execute(self, request):  # type: ignore[no-untyped-def]
        self.requests.append(request)
        raise InvalidStateError(
            "mutation is pending and will be completed by the recovery service",
            details={"reason": "pending_recovery_required"})


class _FakeRecovery:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.result = None

    def recover_one(self, mutation_id: str):
        self.calls.append(mutation_id)
        assert self.result is not None, "fake recovery result not configured"
        return self.result


class _RecoveryItem:
    """最小 MutationRecoveryItemResult 同构替身（服务只消费 status）。"""

    def __init__(self, *, mutation_id: str, status: str,
                 reason_code: str) -> None:
        self.mutation_id = mutation_id
        self.status = status
        self.reason_code = reason_code


class _FakeBlobs:
    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        self.puts: list[bytes] = []
        self.put_hash: str | None = None

    def put(self, blob: bytes) -> str:
        self.puts.append(blob)
        digest = self.put_hash if self.put_hash is not None else _sha(blob)
        self.store[digest] = blob
        return digest

    def get(self, sha256: str) -> bytes | None:
        return self.store.get(sha256)

    def contains(self, sha256: str) -> bool:
        return sha256 in self.store


class _FakeTempStorage:
    """IntakeTemporaryStorage fake：内容 + 读取计数 + 缺失/坏类型/清理故障注入。"""

    def __init__(self, contents: dict[str, bytes]) -> None:
        self.contents = dict(contents)
        self.reads: list[tuple[str, str]] = []
        self.missing: set[str] = set()
        self.bad_type: set[str] = set()
        self.cleanup_calls: list[str] = []
        self.cleanup_fail_once = False

    def read_media(self, session_id: str, media_id: str) -> bytes | None:
        self.reads.append((session_id, media_id))
        if media_id in self.missing:
            return None
        if media_id in self.bad_type:
            return "not-bytes"  # type: ignore[return-value]
        return self.contents.get(media_id)

    def cleanup_session(self, session_id: str) -> None:
        self.cleanup_calls.append(session_id)
        if self.cleanup_fail_once:
            self.cleanup_fail_once = False
            raise RuntimeError("cleanup failure (injected once)")


class _SpyAllocator:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def resolve(self, candidate: str) -> str:
        self.calls.append(candidate)
        return candidate


class _FixedKey:
    def __init__(self, product_key: str) -> None:
        self.product_key = product_key

    def resolve(self, candidate: str) -> str:
        return self.product_key


def _completed_result(request: ProductApplyRequest, *,
                      replayed: bool = False) -> ProductApplyResult:
    return ProductApplyResult(
        mutation_id=request.mutation_id,
        operation=PRODUCT_APPLY_OPERATION,
        product_key=request.product.product_key,
        revision_id=request.snapshot.revision_id,
        status=MutationStatus.COMPLETED,
        replayed=replayed,
        lock_wait_seconds=0.0,
        completed_at=T4,
    )


def _needs_review_result(request: ProductApplyRequest) -> ProductApplyResult:
    return ProductApplyResult(
        mutation_id=request.mutation_id,
        operation=PRODUCT_APPLY_OPERATION,
        product_key=request.product.product_key,
        revision_id=request.snapshot.revision_id,
        status=MutationStatus.NEEDS_REVIEW,
        replayed=True,
        lock_wait_seconds=0.0,
    )


class _Harness:
    """组装 service 依赖 + 编译计划的共享夹具。"""

    def __init__(self) -> None:
        self.sessions = _FakeSessions()
        self.executor = _FakeExecutor()
        self.recovery = _FakeRecovery()
        self.contents = media_bytes()
        self.blobs = _FakeBlobs()
        self.temp = _FakeTempStorage(self.contents)
        self.allocator = _SpyAllocator()
        self.snapshot_factory = ProductCoreRevisionAdapter(
            _NoopRevisionRepository()).make_snapshot
        self.registry = ProductTypeRegistry((calzas_definition(),))
        self.gate = _AllowGate()
        self.clock = _StepClock()

    def service(self) -> IntakeApplyService:
        return IntakeApplyService(
            sessions=self.sessions,
            executor=self.executor,
            recovery=self.recovery,
            media_blobs=self.blobs,
            temporary_storage=self.temp,
            product_types=self.registry,
            product_keys=self.allocator,
            snapshot_factory=self.snapshot_factory,
            maintenance_gate=self.gate,
            clock=self.clock,
        )

    def compile_prepared(
        self,
        session: IntakeSession,
        command: IntakeApplyCommand,
        *,
        fixed_key: str | None = None,
    ) -> PreparedIntakeApply:
        request = IntakeCompileRequest(
            session=session,
            mutation_id=command.mutation_id,
            context=command.context,
            identity_plan=command.identity_plan,
            media_facts=command.media_facts,
            warnings_confirmed=command.warnings_confirmed,
            change_reason=command.change_reason,
        )
        return compile_intake_apply(
            request=request,
            product_types=self.registry,
            product_keys=_FixedKey(fixed_key) if fixed_key is not None
            else self.allocator,
            snapshot_factory=self.snapshot_factory,
        )

    def prepared_and_hash(
        self,
        session: IntakeSession,
        command: IntakeApplyCommand,
        *,
        fixed_key: str | None = None,
    ) -> tuple[PreparedIntakeApply, str]:
        prepared = self.compile_prepared(session, command, fixed_key=fixed_key)
        return prepared, compute_intake_apply_plan_sha256(prepared)

    def applying_session(
        self,
        review: IntakeSession,
        command: IntakeApplyCommand,
        *,
        mutation_id: str = "mut-9001",
        idempotency_key: str = "ik-0001",
        at: datetime = T2,
    ) -> IntakeSession:
        prepared, plan_sha = self.prepared_and_hash(review, command)
        return begin_apply(
            review,
            mutation_id=mutation_id,
            idempotency_key=idempotency_key,
            product_key=prepared.product_key,
            revision_id=prepared.revision_id,
            hero_version_id=prepared.hero_version_id,
            apply_plan_sha256=plan_sha,
            at=at,
        )


# ---------------------------------------------------------------------------
# 公开面 / 前置门禁
# ---------------------------------------------------------------------------


def test_public_surface_symbols_are_exported() -> None:
    from commerce_ops.application import intake as pkg  # noqa: PLC0415
    for name in ("IntakeApplyCommand", "IntakeApplyResult",
                 "IntakeApplyResultStatus", "IntakeTemporaryStorage",
                 "IntakeApplyService", "compute_intake_apply_plan_sha256",
                 "apply"):
        assert name in pkg.__all__, name
        assert hasattr(pkg, name)


def test_result_dto_is_redacted_and_status_restricted() -> None:
    result = IntakeApplyResult(
        session_id="isn-0001",
        status=IntakeApplyResultStatus.APPLIED,
        product_key="calzas-rojas",
        revision_id="rev-9001",
        hero_version_id="hero-9001",
        mutation_id="mut-9001",
        cleanup_warning=True,
    )
    assert repr(result) == "IntakeApplyResult(<redacted>)"
    assert result.product_key == "calzas-rojas"
    assert result.cleanup_warning is True
    with pytest.raises(InvalidArgumentError):
        IntakeApplyResult(
            session_id="isn-0001",
            status=IntakeApplyResultStatus.NEEDS_REVIEW,
            product_key="calzas-rojas",
            revision_id="rev-9001",
            hero_version_id="hero-9001",
            mutation_id="mut-9001",
            cleanup_warning=True,
        )
    with pytest.raises(InvalidArgumentError):
        IntakeApplyResult(  # type: ignore[arg-type]
            session_id="isn-0001", status="warp",
            product_key="calzas-rojas", revision_id="rev-9001",
            hero_version_id="hero-9001", mutation_id="mut-9001")
    with pytest.raises(InvalidArgumentError):
        IntakeApplyResult(
            session_id="isn/../../x", status=IntakeApplyResultStatus.APPLIED,
            product_key="calzas-rojas", revision_id="rev-9001",
            hero_version_id="hero-9001", mutation_id="mut-9001")


def test_command_construction_is_strict() -> None:
    session = review_session()
    base = make_command(session=session)
    assert base.expected_version == 3
    facts = standard_facts(media_bytes())
    with pytest.raises(InvalidArgumentError):
        IntakeApplyCommand(
            session_id=session.session_id,
            expected_version=3,
            mutation_id="mut-9001",
            context=_editor_context(),
            identity_plan=_identity_plan(),
            media_facts=facts + facts[:1],
            warnings_confirmed=False,
        )
    with pytest.raises(InvalidArgumentError):
        IntakeApplyCommand(  # type: ignore[arg-type]
            session_id="isn-0001", expected_version=-1,
            mutation_id="mut-9001", context=_editor_context(),
            identity_plan=_identity_plan(),
            media_facts=facts,
            warnings_confirmed=False)
    assert repr(base) == "IntakeApplyCommand(<redacted>)"


def test_viewer_is_rejected_before_any_session_io() -> None:
    harness = _Harness()
    harness.sessions.create(review_session())
    service = harness.service()
    viewer = ExecutionContext(actor="bob", source=Source.WEB,
                              idempotency_key="ik-0001")
    command = make_command(session=review_session(), context=viewer)
    with pytest.raises(PermissionDeniedError) as exc:
        service.execute(command)
    assert exc.value.details["reason"] == "product_write_required"
    assert harness.sessions.get_count == 0
    assert harness.executor.requests == []
    assert harness.temp.reads == []


def test_missing_idempotency_key_rejected_before_io() -> None:
    harness = _Harness()
    harness.sessions.create(review_session())
    service = harness.service()
    # 具备 product.write 但缺少幂等键（能力检查之后、Session IO 之前拒绝）。
    no_key = ExecutionContext(
        actor="alice", source=Source.WEB,
        capabilities=["read", "product.write", "ai.invoke",
                      "pricing.write", "channel.sync"])
    command = make_command(session=review_session(), context=no_key)
    with pytest.raises(InvalidArgumentError) as exc:
        service.execute(command)
    assert exc.value.details["reason"] == "idempotency_key_missing"
    assert harness.sessions.get_count == 0


def test_invalid_command_type_rejected_before_io() -> None:
    harness = _Harness()
    harness.sessions.create(review_session())
    service = harness.service()
    with pytest.raises(InvalidArgumentError) as exc:
        service.execute(object())  # type: ignore[arg-type]
    assert exc.value.details["reason"] == "request_invalid"
    assert harness.sessions.get_count == 0


def test_maintenance_read_only_rejected_before_io() -> None:
    harness = _Harness()
    harness.gate = _DenyGate()
    harness.sessions.create(review_session())
    service = harness.service()
    with pytest.raises(PermissionDeniedError) as exc:
        service.execute(make_command(session=review_session()))
    assert exc.value.details["reason"] == "maintenance_read_only"
    assert harness.sessions.get_count == 0


def test_missing_session_not_found() -> None:
    harness = _Harness()
    service = harness.service()
    with pytest.raises(NotFoundError) as exc:
        service.execute(make_command(session=review_session()))
    assert exc.value.details["reason"] == "session_not_found"


def test_version_conflict_rejected_zero_write() -> None:
    harness = _Harness()
    session = review_session()
    harness.sessions.create(session)
    service = harness.service()
    stale = IntakeApplyCommand(
        session_id=session.session_id,
        expected_version=2,  # 存储为 3
        mutation_id="mut-9001",
        context=_editor_context(),
        identity_plan=_identity_plan(),
        media_facts=standard_facts(harness.contents),
        warnings_confirmed=False,
    )
    with pytest.raises(ConflictError) as exc:
        service.execute(stale)
    assert exc.value.details["reason"] == "version_mismatch"
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.REVIEW
    assert harness.executor.requests == []
    assert harness.blobs.puts == []
    assert harness.temp.reads == []
    assert harness.allocator.calls == []
    assert harness.clock.reads == 0


def test_non_applyable_status_rejected() -> None:
    harness = _Harness()
    for status, with_proposal in (
        (IntakeSessionStatus.DRAFT, False),
        (IntakeSessionStatus.NEEDS_REGENERATION, True),
        (IntakeSessionStatus.ABANDONED, False),
    ):
        session = review_session()
        session = IntakeSession(
            session_id=session.session_id, created_by=session.created_by,
            input_manifest_json=session.input_manifest_json, status=status,
            version=session.version,
            proposal=session.proposal if with_proposal else None,
            proposal_ai_run_audit=session.proposal_ai_run_audit
            if with_proposal else None,
            input_text=session.input_text,
            created_at=T0, updated_at=T1)
        harness.sessions.create(session)
        service = harness.service()
        with pytest.raises(InvalidStateError) as exc:
            service.execute(make_command(session=session))
        assert exc.value.details["reason"] == "apply_not_allowed"
        harness.sessions.drop(session.session_id)


# ---------------------------------------------------------------------------
# REVIEW 首次 Apply 成功与媒体预检
# ---------------------------------------------------------------------------


def test_first_apply_success_full_flow() -> None:
    harness = _Harness()
    session = review_session()
    harness.sessions.create(session)
    prepared, plan_sha = harness.prepared_and_hash(
        session, make_command(session=session, contents=harness.contents))
    harness.executor.result = _completed_result(prepared.apply_request)
    service = harness.service()

    result = service.execute(make_command(session=session,
                                          contents=harness.contents))
    assert result.status is IntakeApplyResultStatus.APPLIED
    assert result.session_id == "isn-0001"
    assert result.product_key == "calzas-rojas"
    assert result.revision_id == "rev-9001"
    assert result.hero_version_id == "hero-9001"
    assert result.mutation_id == "mut-9001"
    assert result.cleanup_warning is False
    stored = harness.sessions.get("isn-0001")
    assert stored is not None
    assert stored.status is IntakeSessionStatus.APPLIED
    assert stored.version == 6
    assert stored.input_text is None
    assert stored.apply_plan_sha256 == plan_sha
    assert (stored.product_key, stored.revision_id, stored.hero_version_id) \
        == ("calzas-rojas", "rev-9001", "hero-9001")
    assert stored.mutation_id == "mut-9001"
    assert len(harness.executor.requests) == 1
    request = harness.executor.requests[0]
    assert request.mutation_id == "mut-9001"
    assert request.product.product_key == "calzas-rojas"
    assert request.initial_hero_version_intent is not None
    assert request.initial_hero_version_intent.hero_version_id == "hero-9001"
    expected_digests = {_sha(harness.contents[m]) for m in
                        ("h_0001", "d_0001", "h_0002", "d_0002")}
    assert set(harness.blobs.store) == expected_digests
    assert harness.temp.reads == [("isn-0001", m) for m in
                                  ("h_0001", "d_0001", "h_0002", "d_0002")]
    assert harness.temp.cleanup_calls == ["isn-0001"]
    # 时钟读取：begin / mark_applied / clear_input_text 各一次。
    assert harness.clock.reads == 3


def test_media_precheck_failures_keep_review_zero_write() -> None:
    """缺媒体 / 哈希不符：Session/Blob/Product 零写入（仍在 REVIEW v3）。"""
    for missing in (True, False):
        harness = _Harness()
        session = review_session()
        harness.sessions.create(session)
        service = harness.service()
        if missing:
            harness.temp.contents.pop("d_0002")
        else:
            harness.temp.contents["d_0002"] = b"tampered-detail-bytes"
        with pytest.raises(InvalidStateError) as exc:
            service.execute(make_command(session=session,
                                         contents=harness.contents))
        expected = "media_missing" if missing else "media_hash_mismatch"
        assert exc.value.details["reason"] == expected
        stored = harness.sessions.get("isn-0001")
        assert stored is not None
        assert stored.status is IntakeSessionStatus.REVIEW
        assert stored.version == 3
        assert stored.mutation_id is None  # 未进入 APPLYING
        assert harness.executor.requests == []
        assert harness.blobs.puts == []
        assert harness.temp.cleanup_calls == []
        assert harness.clock.reads == 0


def test_media_wrong_type_fails_closed() -> None:
    harness = _Harness()
    session = review_session()
    harness.sessions.create(session)
    harness.temp.bad_type = {"h_0001"}
    service = harness.service()
    with pytest.raises(ConfigurationError) as exc:
        service.execute(make_command(session=session,
                                     contents=harness.contents))
    assert exc.value.details["reason"] == "media_invalid_type"
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.REVIEW
    assert stored.mutation_id is None
    assert harness.executor.requests == []
    assert harness.blobs.puts == []
    assert harness.clock.reads == 0


def test_media_bound_once_across_variants_reads_once() -> None:
    """同一已采用媒体跨 Variant 复用时按 Proposal 顺序去重、只读取一次。"""
    harness = _Harness()
    proposal = _proposal(variants=(
        _variant("va_1", "Rojo / M", "rojo", "m", ("h_0001",), ("d_0001",)),
        _variant("va_2", "Rojo / L", "rojo", "l", ("h_0002",), ("d_0001",)),
    ))
    session = review_session(proposal=proposal)
    harness.sessions.create(session)
    prepared, _ = harness.prepared_and_hash(
        session, make_command(session=session, contents=harness.contents))
    harness.executor.result = _completed_result(prepared.apply_request)
    service = harness.service()
    result = service.execute(make_command(session=session,
                                          contents=harness.contents))
    assert result.status is IntakeApplyResultStatus.APPLIED
    assert harness.temp.reads == [("isn-0001", m) for m in
                                  ("h_0001", "d_0001", "h_0002")]
    assert set(harness.blobs.store) == {
        _sha(harness.contents["h_0001"]), _sha(harness.contents["d_0001"]),
        _sha(harness.contents["h_0002"])}
    assert harness.temp.cleanup_calls == ["isn-0001"]


def test_unbound_unused_media_not_read_and_no_cleanup_on_failure() -> None:
    """未采用（unused）媒体不参与读取/校验；失败路径不清理。"""
    harness = _Harness()
    session = review_session()
    harness.sessions.create(session)
    harness.temp.contents.pop("u_0001")  # unused 缺失不影响 Apply
    prepared, _ = harness.prepared_and_hash(
        session, make_command(session=session, contents=harness.contents))
    harness.executor.result = _completed_result(prepared.apply_request)
    service = harness.service()
    result = service.execute(make_command(session=session,
                                          contents=harness.contents))
    assert result.status is IntakeApplyResultStatus.APPLIED
    assert harness.temp.reads == [("isn-0001", m) for m in
                                  ("h_0001", "d_0001", "h_0002", "d_0002")]


# ---------------------------------------------------------------------------
# plan hash
# ---------------------------------------------------------------------------


def _hash_for(harness: _Harness, session: IntakeSession,
              **overrides) -> str:
    command = make_command(session=session, contents=harness.contents,
                           **overrides)
    _, plan_sha = harness.prepared_and_hash(session, command)
    return plan_sha


def test_plan_hash_covers_representative_fields() -> None:
    harness = _Harness()
    session = review_session()
    base = _hash_for(harness, session)
    assert len(base) == 64 and base == base.lower()
    # Mutation intent：change_reason
    assert _hash_for(harness, session, change_reason="另一个原因") != base
    # ExecutionContext：actor
    assert _hash_for(harness, session,
                     context=_editor_context(actor="mallory")) != base
    # ExecutionContext：idempotency_key
    assert _hash_for(harness, session,
                     context=_editor_context(idempotency_key="ik-9999")) != base
    # Mutation intent：mutation_id
    assert _hash_for(harness, session, mutation_id="mut-8888") != base
    # Hero canonical intent：hero 身份变动
    other_plan = _identity_plan(hero_version_id="hero-9999")
    assert _hash_for(harness, session, identity=other_plan) != base
    # SKU canonical intent：size_code 变动
    sku_plan = IntakeIdentityPlan(
        product_id="p-9001", revision_id="rev-9001",
        hero_version_id="hero-9001",
        styles=_identity_plan().styles,
        variants=(VariantIdentity("va_1", "v-9001", "rojo-m",
                                  color_code="ROJ", size_code="M"),
                  VariantIdentity("va_2", "v-9002", "rojo-l",
                                  color_code="ROJ", size_code="L2"),))
    assert _hash_for(harness, session, identity=sku_plan) != base
    # snapshot 内容：product 字段值变动 → product 内容哈希改变
    changed = review_session(proposal=_proposal(name_es="Calzas azules"))
    assert _hash_for(harness, changed) != base
    # 确定性
    assert _hash_for(harness, session) == base
    # 不包含时钟/临时路径/原文/清理引用：同一 compile 输出重复计算相同
    command = make_command(session=session, contents=harness.contents)
    prepared, h1 = harness.prepared_and_hash(session, command)
    assert compute_intake_apply_plan_sha256(prepared) == h1
    assert h1 == base


# ---------------------------------------------------------------------------
# APPLYING 重试：身份 / 漂移 / 恢复 / 终态
# ---------------------------------------------------------------------------


def _applying_setup(harness: _Harness, session: IntakeSession | None = None):
    review = session if session is not None else review_session()
    harness.sessions.create(review)
    command = make_command(session=review, contents=harness.contents)
    applying = harness.applying_session(review, command, at=T2)
    harness.sessions.store_applied(applying)
    # fixture 编译已消耗一次原 allocator；服务重试不得再调用 → 归零后断言。
    harness.allocator.calls.clear()
    return review, command, applying


def test_applying_retry_reuses_frozen_identity_and_completes() -> None:
    harness = _Harness()
    review, command, applying = _applying_setup(harness)
    assert applying.apply_plan_sha256 is not None
    prepared, plan_sha = harness.prepared_and_hash(
        review, command, fixed_key=applying.product_key)
    assert plan_sha == applying.apply_plan_sha256
    harness.executor.result = _completed_result(prepared.apply_request)
    service = harness.service()
    result = service.execute(make_command(session=review,
                                          contents=harness.contents,
                                          expected_version=applying.version))
    assert result.status is IntakeApplyResultStatus.APPLIED
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.input_text is None
    assert harness.allocator.calls == []  # 重试不调用原 allocator
    assert len(harness.executor.requests) == 1


def test_applying_retry_wrong_mutation_identity_rejected_without_allocator() -> None:
    harness = _Harness()
    review, command, applying = _applying_setup(harness)
    service = harness.service()
    wrong = IntakeApplyCommand(
        session_id=command.session_id,
        expected_version=applying.version,
        mutation_id="mut-OTHER",
        context=command.context,
        identity_plan=command.identity_plan,
        media_facts=command.media_facts,
        warnings_confirmed=command.warnings_confirmed,
        change_reason=command.change_reason,
    )
    with pytest.raises(ConflictError) as exc:
        service.execute(wrong)
    assert exc.value.details["reason"] == "apply_identity_mismatch"
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLYING
    assert harness.allocator.calls == []
    assert harness.executor.requests == []
    assert harness.temp.reads == []
    assert harness.blobs.puts == []


def test_applying_retry_wrong_idempotency_rejected() -> None:
    harness = _Harness()
    review, command, applying = _applying_setup(harness)
    service = harness.service()
    wrong = IntakeApplyCommand(
        session_id=command.session_id,
        expected_version=applying.version,
        mutation_id=command.mutation_id,
        context=_editor_context(idempotency_key="ik-OTHER"),
        identity_plan=command.identity_plan,
        media_facts=command.media_facts,
        warnings_confirmed=command.warnings_confirmed,
        change_reason=command.change_reason,
    )
    with pytest.raises(ConflictError) as exc:
        service.execute(wrong)
    assert exc.value.details["reason"] == "apply_identity_mismatch"
    assert harness.allocator.calls == []
    assert harness.executor.requests == []


def test_applying_retry_wrong_plan_identity_rejected() -> None:
    harness = _Harness()
    review, command, applying = _applying_setup(harness)
    service = harness.service()
    drifted = IntakeIdentityPlan(
        product_id="p-9001", revision_id="rev-9001",
        hero_version_id="hero-OTHER",
        styles=_identity_plan().styles, variants=_identity_plan().variants)
    wrong = IntakeApplyCommand(
        session_id=command.session_id,
        expected_version=applying.version,
        mutation_id=command.mutation_id,
        context=command.context,
        identity_plan=drifted,
        media_facts=command.media_facts,
        warnings_confirmed=command.warnings_confirmed,
        change_reason=command.change_reason,
    )
    with pytest.raises(ConflictError) as exc:
        service.execute(wrong)
    assert exc.value.details["reason"] == "apply_identity_mismatch"
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLYING
    assert harness.allocator.calls == []
    assert harness.executor.requests == []
    assert harness.temp.reads == []
    assert harness.blobs.puts == []


def test_applying_retry_plan_drift_conflicts_before_blob_or_product() -> None:
    harness = _Harness()
    review, command, applying = _applying_setup(harness)
    service = harness.service()
    # 同一 mutation/恢复身份、同一 revision/hero 计划身份，但 SKU 特征代码漂移
    # （size_code L2）→ 重建完整 SKU intent 后计划哈希 ≠ 检查点。
    drifted = IntakeIdentityPlan(
        product_id="p-9001", revision_id="rev-9001",
        hero_version_id="hero-9001",
        styles=_identity_plan().styles,
        variants=(VariantIdentity("va_1", "v-9001", "rojo-m",
                                  color_code="ROJ", size_code="M"),
                  VariantIdentity("va_2", "v-9002", "rojo-l",
                                  color_code="ROJ", size_code="L2"),))
    wrong = IntakeApplyCommand(
        session_id=command.session_id,
        expected_version=applying.version,
        mutation_id=command.mutation_id,
        context=command.context,
        identity_plan=drifted,
        media_facts=command.media_facts,
        warnings_confirmed=command.warnings_confirmed,
        change_reason=command.change_reason,
    )
    with pytest.raises(ConflictError) as exc:
        service.execute(wrong)
    assert exc.value.details["reason"] == "apply_plan_drift"
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLYING
    assert harness.allocator.calls == []
    assert harness.executor.requests == []
    assert harness.temp.reads == []
    assert harness.blobs.puts == []
    assert harness.clock.reads == 0


def test_applying_retry_checkpoint_hash_drift_conflicts() -> None:
    """APPLYING 会话带伪造检查点哈希 → 重建哈希严格不等 → 漂移冲突。"""
    harness = _Harness()
    review = review_session()
    harness.sessions.create(review)
    command = make_command(session=review, contents=harness.contents)
    applying = harness.applying_session(review, command, at=T2)
    forged = IntakeSession(
        session_id=applying.session_id, created_by=applying.created_by,
        input_manifest_json=applying.input_manifest_json,
        status=IntakeSessionStatus.APPLYING, version=applying.version,
        proposal=applying.proposal,
        proposal_ai_run_audit=applying.proposal_ai_run_audit,
        input_text=applying.input_text,
        product_key=applying.product_key, revision_id=applying.revision_id,
        hero_version_id=applying.hero_version_id,
        apply_plan_sha256="b" * 64,
        mutation_id=applying.mutation_id,
        apply_idempotency_key=applying.apply_idempotency_key,
        created_at=applying.created_at, updated_at=applying.updated_at)
    harness.sessions.store_applied(forged)
    service = harness.service()
    with pytest.raises(ConflictError) as exc:
        service.execute(make_command(session=review, contents=harness.contents,
                                     expected_version=forged.version))
    assert exc.value.details["reason"] == "apply_plan_drift"
    assert harness.executor.requests == []
    assert harness.blobs.puts == []

def test_applying_pending_recovery_completes_via_recover_one_then_replay() -> None:
    harness = _Harness()
    review, command, applying = _applying_setup(harness)
    prepared, plan_sha = harness.prepared_and_hash(
        review, command, fixed_key=applying.product_key)
    assert plan_sha == applying.apply_plan_sha256
    harness.executor.pending_then_result = _completed_result(
        prepared.apply_request, replayed=True)
    harness.recovery.result = _RecoveryItem(
        mutation_id="mut-9001", status="completed", reason_code="durable_complete")
    service = harness.service()
    result = service.execute(make_command(session=review,
                                          contents=harness.contents,
                                          expected_version=applying.version))
    assert result.status is IntakeApplyResultStatus.APPLIED
    assert harness.recovery.calls == ["mut-9001"]
    assert len(harness.executor.requests) == 2
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.input_text is None


def test_applying_recovery_needs_review_keeps_applying_and_temp() -> None:
    harness = _Harness()
    review, command, applying = _applying_setup(harness)
    prepared, plan_sha = harness.prepared_and_hash(
        review, command, fixed_key=applying.product_key)
    assert plan_sha == applying.apply_plan_sha256
    harness.executor.pending_then_result = _needs_review_result(
        prepared.apply_request)
    harness.recovery.result = _RecoveryItem(
        mutation_id="mut-9001", status="needs_review",
        reason_code="recovery_processing_error")
    service = harness.service()
    result = service.execute(make_command(session=review,
                                          contents=harness.contents,
                                          expected_version=applying.version))
    assert result.status is IntakeApplyResultStatus.NEEDS_REVIEW
    assert result.cleanup_warning is False
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLYING
    assert stored.input_text is not None
    assert harness.temp.cleanup_calls == []
    assert len(harness.executor.requests) == 2
    assert harness.recovery.calls == ["mut-9001"]


def test_recovery_failed_then_pending_again_propagates() -> None:
    """恢复失败（journal 仍 pending）→ executor 再次 pending_recovery_required
    → 稳定错误传播，保留 APPLYING 与全部临时资料。"""
    harness = _Harness()
    review, command, applying = _applying_setup(harness)
    harness.recovery.result = _RecoveryItem(
        mutation_id="mut-9001", status="failed", reason_code="recovery_failed")
    pending_twice = _PendingTwiceExecutor()
    service = IntakeApplyService(
        sessions=harness.sessions,
        executor=pending_twice,  # type: ignore[arg-type]
        recovery=harness.recovery,
        media_blobs=harness.blobs,
        temporary_storage=harness.temp,
        product_types=harness.registry,
        product_keys=harness.allocator,
        snapshot_factory=harness.snapshot_factory,
        maintenance_gate=harness.gate,
        clock=harness.clock,
    )
    with pytest.raises(InvalidStateError) as exc:
        service.execute(make_command(session=review, contents=harness.contents,
                                     expected_version=applying.version))
    assert exc.value.details["reason"] == "pending_recovery_required"
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLYING
    assert stored.input_text is not None
    assert harness.recovery.calls == ["mut-9001"]
    assert len(pending_twice.requests) == 2
    assert harness.temp.cleanup_calls == []


def test_blob_wrong_hash_keeps_applying_and_retry_completes() -> None:
    harness = _Harness()
    review = review_session()
    harness.sessions.create(review)
    service = harness.service()
    command = make_command(session=review, contents=harness.contents)
    harness.blobs.put_hash = "f" * 64
    with pytest.raises(ConfigurationError) as exc:
        service.execute(command)
    assert exc.value.details["reason"] == "media_blob_hash_mismatch"
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLYING
    assert stored.apply_plan_sha256 is not None
    assert stored.mutation_id == "mut-9001"
    assert stored.input_text is not None
    assert harness.executor.requests == []
    assert harness.temp.cleanup_calls == []
    # 修复后以同一 mutation/idempotency 重试 → 完成（executor 首次提交）。
    harness.blobs.put_hash = None
    prepared, plan_sha = harness.prepared_and_hash(review, command)
    harness.executor.result = _completed_result(prepared.apply_request)
    result = service.execute(make_command(session=review,
                                          contents=harness.contents,
                                          expected_version=stored.version))
    assert result.status is IntakeApplyResultStatus.APPLIED
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.input_text is None

def test_duplicate_invocation_is_idempotent_replay() -> None:
    harness = _Harness()
    review = review_session()
    harness.sessions.create(review)
    service = harness.service()
    command = make_command(session=review, contents=harness.contents)
    prepared, plan_sha = harness.prepared_and_hash(review, command)
    harness.executor.result = _completed_result(prepared.apply_request)
    first = service.execute(command)
    assert first.status is IntakeApplyResultStatus.APPLIED
    reads_after_first = len(harness.temp.reads)
    second = service.execute(command)
    assert second.status is IntakeApplyResultStatus.APPLIED
    assert (second.product_key, second.revision_id, second.hero_version_id,
            second.mutation_id) == (first.product_key, first.revision_id,
                                    first.hero_version_id, first.mutation_id)
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.version == 6  # 重放不追加版本
    # 第二次为 APPLIED 重放：不 compile / executor / 媒体读 / blob / allocator。
    assert len(harness.executor.requests) == 1
    assert len(harness.temp.reads) == reads_after_first
    assert len(harness.blobs.puts) == 4
    assert harness.allocator.calls == ["calzas-rojas", "calzas-rojas"]
    assert harness.temp.cleanup_calls == ["isn-0001", "isn-0001"]


def test_applied_replay_clears_remaining_text_and_retries_cleanup() -> None:
    """APPLIED 但 input_text 未清空/命名空间未清理 → 重放补做；清理失败只置
    cleanup_warning，再次调用可完成。"""
    harness = _Harness()
    review, command, applying = _applying_setup(harness)
    prepared, plan_sha = harness.prepared_and_hash(
        review, command, fixed_key=applying.product_key)
    assert plan_sha == applying.apply_plan_sha256
    harness.executor.result = _completed_result(prepared.apply_request)
    service = harness.service()
    # 第一次 APPLYING 重试会完成终态；随后模拟清理失败与成功重试。
    first = service.execute(make_command(session=review,
                                         contents=harness.contents,
                                         expected_version=applying.version))
    assert first.status is IntakeApplyResultStatus.APPLIED
    assert first.cleanup_warning is False
    assert harness.temp.cleanup_calls == ["isn-0001"]
    # 下一次 APPLIED 重放时 cleanup_session 抛错（只影响结果 warning）。
    harness.temp.cleanup_fail_once = True
    replay_command = IntakeApplyCommand(
        session_id=review.session_id,
        expected_version=applying.version,
        mutation_id="mut-9001",
        context=_editor_context(),
        identity_plan=command.identity_plan,
        media_facts=command.media_facts,
        warnings_confirmed=command.warnings_confirmed,
        change_reason=command.change_reason,
    )
    second = service.execute(replay_command)
    assert second.status is IntakeApplyResultStatus.APPLIED
    assert second.cleanup_warning is True
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.input_text is None  # 正式结果不回滚
    third = service.execute(replay_command)
    assert third.status is IntakeApplyResultStatus.APPLIED
    assert third.cleanup_warning is False
    assert harness.temp.cleanup_calls == ["isn-0001"] * 3
    # APPLIED 重放路径不执行 executor / blob / allocator / 媒体读取。
    assert len(harness.executor.requests) == 1
    assert len(harness.temp.reads) == 4


def test_input_text_clear_cas_failure_returns_warning_and_keeps_temp() -> None:
    """文本清空 CAS 失败（并发冲突且存储仍带文本）→ **不抛错**：返回原已确认
    APPLIED 身份 + cleanup_warning=True，且不删除临时资料；再次调用可完成清理。"""
    harness = _Harness()
    review = review_session()
    harness.sessions.create(review)
    service = harness.service()
    command = make_command(session=review, contents=harness.contents)
    prepared, plan_sha = harness.prepared_and_hash(review, command)
    harness.executor.result = _completed_result(prepared.apply_request)
    # APPLIED 标记 CAS（expected=4）成功后，清空文本 CAS（expected=5）制造冲突。
    harness.sessions.save_expected_conflicts.add(review.version + 2)
    result = service.execute(command)
    assert result.status is IntakeApplyResultStatus.APPLIED
    assert result.cleanup_warning is True
    assert (result.product_key, result.revision_id, result.hero_version_id,
            result.mutation_id) == ("calzas-rojas", "rev-9001",
                                    "hero-9001", "mut-9001")
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.input_text is not None  # 文本未被清除
    assert harness.temp.cleanup_calls == []  # 临时资料未删除
    # 再次调用（APPLIED 重放）完成文本清空与命名空间清理。
    result = service.execute(make_command(session=review,
                                          contents=harness.contents,
                                          expected_version=stored.version))
    assert result.status is IntakeApplyResultStatus.APPLIED
    assert result.cleanup_warning is False
    final = harness.sessions.get("isn-0001")
    assert final is not None and final.input_text is None
    assert harness.temp.cleanup_calls == ["isn-0001"]


class _ConcurrentAppliedSessions(_FakeSessions):
    """在 APPLIED 标记 CAS 时模拟并发写者已提交同身份 APPLIED 的仓库。"""

    def __init__(self, trigger_expected: int) -> None:
        super().__init__()
        self.trigger_expected = trigger_expected
        self.conflict_raised = False

    def save(self, session: IntakeSession, expected_version: int) -> None:
        if (not self.conflict_raised
                and session.status is IntakeSessionStatus.APPLIED
                and expected_version == self.trigger_expected):
            self.conflict_raised = True
            # 并发写者用同一 applied 对象先落库（同 mutation/计划身份）。
            self.store_applied(session)
            raise ConflictError("version mismatch",
                                details={"reason": "version_mismatch"})
        super().save(session, expected_version)


def test_product_success_but_applied_cas_conflict_accepts_same_identity() -> None:
    """Product 成功但 Session APPLIED CAS 竞争失败：重读只接受同计划身份的持久
    APPLIED（不覆盖并发状态），随后补做清理并返回 APPLIED 结果。"""
    harness = _Harness()
    review = review_session()
    harness.sessions.create(review)
    command = make_command(session=review, contents=harness.contents)
    prepared, plan_sha = harness.prepared_and_hash(review, command)
    harness.executor.result = _completed_result(prepared.apply_request)
    # APPLYING 的 CAS（expected=3）正常；APPLIED 标记 CAS（expected=4）冲突。
    harness.sessions = _ConcurrentAppliedSessions(trigger_expected=review.version + 1)
    harness.sessions.create(review)
    service = harness.service()
    result = service.execute(command)
    assert result.status is IntakeApplyResultStatus.APPLIED
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    # 并发写者的 applied 版本被保留；本调用只在 APPLIED 上补做文本清空（+1）。
    assert stored.version == review.version + 3
    assert stored.mutation_id == "mut-9001"
    assert stored.input_text is None
    assert harness.temp.cleanup_calls == ["isn-0001"]
    assert len(harness.executor.requests) == 1


class _BeginConflictAppliedSessions(_FakeSessions):
    """在 REVIEW→APPLYING 的 begin CAS 时模拟并发写者已提交同计划 APPLIED。"""

    def __init__(self, trigger_expected: int, applied: IntakeSession) -> None:
        super().__init__()
        self.trigger_expected = trigger_expected
        self.applied = applied
        self.conflict_raised = False

    def save(self, session: IntakeSession, expected_version: int) -> None:
        if (not self.conflict_raised
                and session.status is IntakeSessionStatus.APPLYING
                and expected_version == self.trigger_expected):
            self.conflict_raised = True
            self.store_applied(self.applied)
            raise ConflictError("version mismatch",
                                details={"reason": "version_mismatch"})
        super().save(session, expected_version)


def _applied_like(harness: _Harness, review: IntakeSession) -> IntakeSession:
    """构造与 review 同计划的完整 APPLIED 会话（文本未清空；同检查点哈希）。"""
    from commerce_ops.application.intake import mark_applied as _mark  # noqa: PLC0415
    command = make_command(session=review, contents=harness.contents)
    prepared, plan_sha = harness.prepared_and_hash(review, command)
    applying = harness.applying_session(review, command, at=T2)
    applied = _mark(applying, product_key=prepared.product_key,
                    revision_id=prepared.revision_id, at=T3)
    assert applied.apply_plan_sha256 == plan_sha
    return applied


def test_review_begin_conflict_with_applied_adopts_cleanup_only() -> None:
    """REVIEW 首次路径的 begin CAS 竞争失败且并发写者已把**同计划** Session 落为
    APPLIED：只接受持久身份（含 plan hash）后**直接进入清理**，不再执行
    Blob put / executor / mark_applied（零新调用）。"""
    harness = _Harness()
    review = review_session()
    winner = _applied_like(harness, review)
    harness.sessions = _BeginConflictAppliedSessions(
        trigger_expected=review.version, applied=winner)
    harness.sessions.create(review)
    # 清理阶段时钟须不早于 winner.updated_at（T3）。
    harness.clock = _StepClock(T3)
    service = harness.service()
    command = make_command(session=review, contents=harness.contents)
    # executor 未配置结果：若被误调用将直接失败。
    result = service.execute(command)
    assert result.status is IntakeApplyResultStatus.APPLIED
    assert (result.product_key, result.revision_id, result.hero_version_id,
            result.mutation_id) == ("calzas-rojas", "rev-9001",
                                    "hero-9001", "mut-9001")
    # 竞争分支零新调用：Blob/executor 均未执行。
    assert harness.executor.requests == []
    assert harness.blobs.puts == []
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.input_text is None  # 清理收尾只清文本/命名空间
    assert harness.temp.cleanup_calls == ["isn-0001"]
    assert stored.version == winner.version + 1


def test_applied_replay_rejects_wrong_formal_plan_identity_before_cleanup() -> None:
    """APPLIED 重放除 mutation/idempotency 外，还必须核对 identity_plan 的正式
    revision/hero 身份；错误正式身份在任何清理（含文本清空/命名空间删除）前拒绝。"""
    harness = _Harness()
    review = review_session()
    command = make_command(session=review, contents=harness.contents)
    prepared, plan_sha = harness.prepared_and_hash(review, command)
    applying = harness.applying_session(review, command, at=T2)
    applied = mark_applied(applying, product_key=prepared.product_key,
                           revision_id=prepared.revision_id, at=T3)
    harness.sessions.create(applied)
    service = harness.service()
    # 同一 mutation/idempotency，但正式 hero 身份与检查点不一致。
    foreign_plan = IntakeIdentityPlan(
        product_id="p-9001", revision_id="rev-9001",
        hero_version_id="hero-OTHER",
        styles=_identity_plan().styles, variants=_identity_plan().variants)
    wrong = IntakeApplyCommand(
        session_id=applied.session_id,
        expected_version=applied.version,
        mutation_id="mut-9001",
        context=_editor_context(),
        identity_plan=foreign_plan,
        media_facts=standard_facts(harness.contents),
        warnings_confirmed=False,
        change_reason="x",
    )
    with pytest.raises(ConflictError) as exc:
        service.execute(wrong)
    assert exc.value.details["reason"] == "apply_identity_mismatch"
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.input_text is not None  # 未做任何清理
    assert harness.temp.cleanup_calls == []
    assert harness.executor.requests == []
    assert harness.blobs.puts == []


def test_applied_replay_rejects_wrong_revision_identity_before_cleanup() -> None:
    """正式 revision 身份不一致同样在清理前拒绝（identity_plan 双字段核对）。"""
    harness = _Harness()
    review = review_session()
    command = make_command(session=review, contents=harness.contents)
    prepared, plan_sha = harness.prepared_and_hash(review, command)
    applying = harness.applying_session(review, command, at=T2)
    applied = mark_applied(applying, product_key=prepared.product_key,
                           revision_id=prepared.revision_id, at=T3)
    harness.sessions.create(applied)
    service = harness.service()
    foreign_plan = IntakeIdentityPlan(
        product_id="p-9001", revision_id="rev-OTHER",
        hero_version_id="hero-9001",
        styles=_identity_plan().styles, variants=_identity_plan().variants)
    wrong = IntakeApplyCommand(
        session_id=applied.session_id,
        expected_version=applied.version,
        mutation_id="mut-9001",
        context=_editor_context(),
        identity_plan=foreign_plan,
        media_facts=standard_facts(harness.contents),
        warnings_confirmed=False,
        change_reason="x",
    )
    with pytest.raises(ConflictError) as exc:
        service.execute(wrong)
    assert exc.value.details["reason"] == "apply_identity_mismatch"
    assert harness.temp.cleanup_calls == []


class _ForeignAppliedSessions(_FakeSessions):
    """APPLIED 标记 CAS 时模拟并发写者落库了**不同计划哈希**的 APPLIED。"""

    def __init__(self, trigger_expected: int, foreign: IntakeSession) -> None:
        super().__init__()
        self.trigger_expected = trigger_expected
        self.foreign = foreign
        self.conflict_raised = False

    def save(self, session: IntakeSession, expected_version: int) -> None:
        if (not self.conflict_raised
                and session.status is IntakeSessionStatus.APPLIED
                and expected_version == self.trigger_expected):
            self.conflict_raised = True
            self.store_applied(self.foreign)
            raise ConflictError("version mismatch",
                                details={"reason": "version_mismatch"})
        super().save(session, expected_version)


def test_mark_applied_conflict_rejects_foreign_plan_hash_without_cleanup() -> None:
    """APPLIED 标记 CAS 竞争时，重读接受 APPLIED 必须核对**完整持久身份含 plan
    hash**；不同计划哈希的 APPLIED 不得被接受/清理/覆盖（fail-closed 冲突）。"""
    harness = _Harness()
    review = review_session()
    harness.sessions.create(review)
    command = make_command(session=review, contents=harness.contents)
    prepared, plan_sha = harness.prepared_and_hash(review, command)
    harness.executor.result = _completed_result(prepared.apply_request)
    # 构造“并发写者”的 APPLIED：身份一致但 apply_plan_sha256 被改写（漂移）。
    winner = _applied_like(harness, review)
    forged = IntakeSession(
        session_id=winner.session_id, created_by=winner.created_by,
        input_manifest_json=winner.input_manifest_json,
        status=IntakeSessionStatus.APPLIED, version=winner.version,
        proposal=winner.proposal,
        proposal_ai_run_audit=winner.proposal_ai_run_audit,
        ai_run_audit=winner.ai_run_audit,
        input_text=winner.input_text,
        product_key=winner.product_key, revision_id=winner.revision_id,
        hero_version_id=winner.hero_version_id,
        apply_plan_sha256="b" * 64,
        mutation_id=winner.mutation_id,
        apply_idempotency_key=winner.apply_idempotency_key,
        created_at=winner.created_at, updated_at=winner.updated_at)
    harness.sessions = _ForeignAppliedSessions(
        trigger_expected=review.version + 1, foreign=forged)
    harness.sessions.create(review)
    service = harness.service()
    with pytest.raises(ConflictError) as exc:
        service.execute(command)
    assert exc.value.details["reason"] == "applied_conflict"
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.apply_plan_sha256 == "b" * 64  # 不覆盖并发（漂移）状态
    # 不接受即不清理：文本保留、命名空间未删除。
    assert stored.input_text is not None
    assert harness.temp.cleanup_calls == []
    assert len(harness.executor.requests) == 1  # product apply 已完成一次


def test_cleanup_phase_clock_failure_returns_applied_with_warning() -> None:
    """纯清理阶段（durable APPLIED 后）时钟故障不得把结果变成失败：返回原已确认
    APPLIED 身份 + cleanup_warning=True，不删除临时资料。"""
    harness = _Harness()
    review = review_session()
    harness.sessions.create(review)
    command = make_command(session=review, contents=harness.contents)
    prepared, plan_sha = harness.prepared_and_hash(review, command)
    harness.executor.result = _completed_result(prepared.apply_request)
    service = harness.service()
    # 第三次时钟读取（clear_input_text）起抛错。
    original_now = service._clock.now
    state = {"reads": 0}

    def failing_now():
        state["reads"] += 1
        if state["reads"] >= 3:
            raise RuntimeError("clock outage (injected)")
        return original_now()

    harness.clock.now = failing_now  # type: ignore[method-assign]
    result = service.execute(command)
    assert result.status is IntakeApplyResultStatus.APPLIED
    assert result.cleanup_warning is True
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.input_text is not None  # 文本未清空 → 临时资料未删除
    assert harness.temp.cleanup_calls == []


def test_needs_review_result_on_replayed_journal_keeps_applying() -> None:
    """executor 重放返回 NEEDS_REVIEW（journal needs_review）：保留 APPLYING 与
    全部临时资料；结果状态 needs_review。"""
    harness = _Harness()
    review, command, applying = _applying_setup(harness)
    prepared, plan_sha = harness.prepared_and_hash(
        review, command, fixed_key=applying.product_key)
    assert plan_sha == applying.apply_plan_sha256
    harness.executor.result = _needs_review_result(prepared.apply_request)
    service = harness.service()
    result = service.execute(make_command(session=review,
                                          contents=harness.contents,
                                          expected_version=applying.version))
    assert result.status is IntakeApplyResultStatus.NEEDS_REVIEW
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLYING
    assert stored.input_text is not None
    assert harness.temp.cleanup_calls == []
    assert len(harness.executor.requests) == 1


def test_applied_replay_wrong_identity_rejected() -> None:
    harness = _Harness()
    review = review_session()
    command = make_command(session=review, contents=harness.contents)
    prepared, plan_sha = harness.prepared_and_hash(review, command)
    applying = harness.applying_session(review, command, at=T2)
    applied = mark_applied(applying, product_key=prepared.product_key,
                           revision_id=prepared.revision_id, at=T3)
    harness.sessions.create(applied)
    service = harness.service()
    wrong = IntakeApplyCommand(
        session_id=applied.session_id,
        expected_version=applied.version,
        mutation_id="mut-OTHER",
        context=_editor_context(),
        identity_plan=_identity_plan(),
        media_facts=standard_facts(harness.contents),
        warnings_confirmed=False,
        change_reason="x",
    )
    harness.allocator.calls.clear()
    with pytest.raises(ConflictError) as exc:
        service.execute(wrong)
    assert exc.value.details["reason"] == "apply_identity_mismatch"
    assert harness.executor.requests == []
    assert harness.temp.cleanup_calls == []
    assert harness.allocator.calls == []


def test_executor_conflict_propagates_and_keeps_applying() -> None:
    """executor 在 CAS APPLYING 之后抛稳定冲突（幂等键已被其它 mutation 占用）
    → 冲突传播、APPLYING 与临时资料保留。"""
    harness = _Harness()
    review = review_session()
    harness.sessions.create(review)
    harness.executor.error = IdempotencyConflictError(
        "the idempotency key is already used by another mutation",
        details={"reason": "duplicate_idempotency_key"})
    service = harness.service()
    with pytest.raises(IdempotencyConflictError) as exc:
        service.execute(make_command(session=review,
                                     contents=harness.contents))
    assert exc.value.details["reason"] == "duplicate_idempotency_key"
    stored = harness.sessions.get("isn-0001")
    assert stored is not None and stored.status is IntakeSessionStatus.APPLYING
    assert stored.input_text is not None
    assert harness.temp.cleanup_calls == []


def test_result_and_errors_never_echo_secret_or_content() -> None:
    """结果/异常公开面不回显 input_text、media bytes 或临时路径。"""
    harness = _Harness()
    review = review_session(input_text=_SECRET_MARKER * 10)
    harness.sessions.create(review)
    service = harness.service()
    harness.temp.contents.pop("h_0001")
    with pytest.raises(InvalidStateError) as exc:
        service.execute(make_command(session=review,
                                     contents=harness.contents))
    public = " ".join([str(exc.value), repr(exc.value),
                       json.dumps(dict(exc.value.details))])
    assert _SECRET_MARKER not in public
    assert "hero-1-bytes" not in public
    # 成功结果 repr 不含媒体/正文。
    harness2 = _Harness()
    session2 = review_session()
    harness2.sessions.create(session2)
    prepared2, _ = harness2.prepared_and_hash(
        session2, make_command(session=session2, contents=harness2.contents))
    harness2.executor.result = _completed_result(prepared2.apply_request)
    result = harness2.service().execute(make_command(
        session=session2, contents=harness2.contents))
    assert _SECRET_MARKER not in repr(result)
    assert "bytes" not in repr(result)
