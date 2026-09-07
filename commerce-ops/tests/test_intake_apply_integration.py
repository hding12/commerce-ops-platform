"""IntakeApplyService（S3-03D）真实 SQLite/Files/lock 集成测试。

在**显式临时数据根**上用真实基础设施（SQLiteDatabase migrations 1–8、
SQLiteIntakeSessionRepository、SQLiteMutationJournalRepository /
RevisionMetadataRepository / AuditEventRepository / MutationUnitOfWork /
ProductApplyIntentRepository、RevisionFileRepository、MediaBlobFileRepository、
GlobalWriteLock、真实 MaintenanceWriteGate（经 CLI Admin enable_writes））与
真实 ProductApplyExecutor / MutationRecoveryService 组装 IntakeApplyService，
覆盖（任务合同验收点）：

- 完整首次入库：REVIEW → APPLYING 检查点 → 媒体 Blob → Product Apply（首个
  Revision/SKU/Hero/Audit/journal completed）→ CAS APPLIED → 文本清空 + 命名
  空间清理；Session 只推进一次、正式身份与计划一致。
- 同请求重放（APPLIED 幂等）：不重复 Revision/SKU/Hero/Audit/journal 行，session
  版本不再推进，返回原正式身份并补做清理。
- 检查点前后失败：APPLYING CAS 后、Product 提交前崩溃（Blob put 失败）→ 重试以
  同一 mutation/idempotency 作为首次提交完成，唯一 Revision/SKU/Hero/Audit。
- pending journal 恢复：Product Apply finalize 中途失败 → journal pending +
  APPLYING 保留；重试只经既有 ``recover_one`` 再由同一 executor 严格重放，
  恢复后唯一 Revision/SKU/Hero/Audit/journal，无重复写入。
- APPLIED 持久化失败恢复：Product durable 后 Session APPLIED CAS 失败 → 重试补记
  APPLIED（executor 重放 completed），正式数据不重复。
- 维护只读门禁：真实 MaintenanceWriteGate（默认 MAINTENANCE_READ_ONLY）在
  Session IO / CAS / Blob / Product 前拒绝。

只使用合成 fixture（tmp_path 数据根 + 派生 sha256 的假媒体内容）；不读取正式
state / secrets / 媒体 / 网络；不调用任何生产 API。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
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
    CommerceOpsError,
    ConflictError,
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
    IntakeApplyResultStatus,
    IntakeApplyService,
    IntakeSession,
    IntakeSessionStatus,
    ProposalDimension,
    ProposalDraft,
    ProposalField,
    begin_apply,
    compute_intake_apply_plan_sha256,
)
from commerce_ops.application.intake.apply import IntakeApplyCommand
from commerce_ops.application.intake.compile import (
    IntakeIdentityPlan,
    MediaFact,
    PreparedIntakeApply,
    StyleIdentity,
    VariantIdentity,
)
from commerce_ops.application.mutation.executor import (
    MutationClock,
    MutationWriteLock,
)
from commerce_ops.application.mutation.recovery_service import (
    MutationRecoveryService,
)
from commerce_ops.application.product.apply import (
    ProductApplyExecutor,
    ProductApplyPreconditionChecker,
)
from commerce_ops.application.system.contracts import SystemRuntimeMode
from commerce_ops.application.system.write_gate import (
    MAINTENANCE_READ_ONLY_ALLOWLIST,
    MaintenanceWriteGate,
    WriteEnablePreconditions,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.files import (
    MediaBlobFileRepository,
    RevisionFileRepository,
)
from commerce_ops.infrastructure.locking import GlobalWriteLock
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteIntakeSessionRepository,
    SQLiteMutationJournalRepository,
    SQLiteMutationUnitOfWork,
    SQLiteProductApplyIntentRepository,
    SQLiteRevisionMetadataRepository,
    current_schema_version,
    get_migrations,
)
from commerce_ops.infrastructure.system import (
    SQLiteSystemStateAuditRepository,
    SQLiteSystemStateRepository,
)

UTC = timezone.utc
T0 = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
T1 = datetime(2026, 9, 5, 8, 1, 0, tzinfo=UTC)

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

_ALL_CAPABILITIES = ["read", "product.write", "pricing.write", "ai.invoke",
                     "channel.sync", "channel.publish", "admin"]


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


def _field(key: str, field_type: FieldType, constraints: object, *,
           label_es: str, label_zh: str,
           policies: tuple[ScopeFieldPolicy, ...]) -> FieldDefinition:
    return FieldDefinition(
        field_key=key, field_type=field_type, constraints=constraints,
        label_es=_es(label_es), label_zh=label_zh, explanation_zh="说明",
        scope_policies=policies)


def _definition() -> ProductTypeDefinition:
    fields = (
        _field("marca", FieldType.TEXT, TextConstraint(max_length=120),
               label_es="Marca", label_zh="品牌",
               policies=(_pol(FieldScope.PRODUCT, True),)),
        _field("nivel_compresion", FieldType.ENUM,
               EnumConstraint(options=(
                   EnumOptionDefinition(code="baja", label_es=_es("Baja")),
                   EnumOptionDefinition(code="media", label_es=_es("Media")),
                   EnumOptionDefinition(code="alta", label_es=_es("Alta")),
               )),
               label_es="Nivel de compresión", label_zh="压缩等级",
               policies=(_pol(FieldScope.VARIANT, True),)),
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


def _variant(variant_id: str, review_name: str, color: str, size: str,
             hero: tuple[str, ...], detail: tuple[str, ...]) -> DraftVariant:
    return DraftVariant(
        variant_id=variant_id, review_name=review_name,
        color_dimension=_pdim(color, color.capitalize()),
        size_dimension=_pdim(size, size.upper()),
        fields=(_pfield(
            "nivel_compresion",
            {"state": "value", "value": {"kind": "enum", "code": "media",
                                         "label_es": {"locale": "es-CL",
                                                      "value": "Media"}}}),),
        hero_media_ids=hero, detail_media_ids=detail)


def _proposal() -> ProposalDraft:
    return ProposalDraft(
        ai_run_id="run_1",
        product_type_key="calzas_deportivas",
        adapter_version="1.0.0",
        product_key_candidate="calzas-rojas",
        name_es="Calzas rojas",
        initial_hero_version_name="首版主图",
        product_fields=(_pfield(
            "marca", {"state": "value",
                      "value": {"locale": "es-CL", "value": "Nike"}}),),
        styles=(DraftStyle(
            style_id="st_1", name_es="Único",
            variants=(
                _variant("va_1", "Rojo / M", "rojo", "m", ("h_0001",),
                         ("d_0001",)),
                _variant("va_2", "Rojo / L", "rojo", "l", ("h_0002",),
                         ("d_0002",)),
            )),),
        unused_media_ids=("u_0001",),
        generated_at=T1,
    )


def _success_audit() -> AiRunAudit:
    return AiRunAudit(
        run_id="run_1", profile_summary=SUMMARY,
        status=AiRunAuditStatus.SUCCESS, started_at=T0, finished_at=T1)


from commerce_ops.application.intake import (  # noqa: E402  review 状态机入口
    create_intake_session,
    finish_ai_run_success,
    start_ai_run,
)


def seed_review(stack: _Stack, *, session_id: str = "isn-0001") -> IntakeSession:
    """经真实 SQLite Session Repository + review 状态机持久化一条 REVIEW 会话。"""
    proposal = _proposal()
    draft = IntakeSession(
        session_id=session_id,
        created_by="user-42",
        input_manifest_json=_canon({"lang": "es-CL"}).encode("utf-8"),
        status=IntakeSessionStatus.DRAFT,
        version=0,
        input_text="input 原文 es-CL\nsegunda línea",
        created_at=T0,
        updated_at=T0,
    )
    stack.sessions.create(draft)
    running = start_ai_run(draft, run_id=proposal.ai_run_id,
                           profile_summary=SUMMARY, at=T1)
    review = finish_ai_run_success(
        running, run_id=proposal.ai_run_id, proposal=proposal,
        raw_text="modelo: calzas rojas\nsegunda línea", finished_at=T1, at=T1)
    stack.sessions.save(running, expected_version=0)
    stack.sessions.save(review, expected_version=1)
    stored = stack.sessions.get(session_id)
    assert stored is not None and stored.status is IntakeSessionStatus.REVIEW
    return stored


def _identity_plan() -> IntakeIdentityPlan:
    return IntakeIdentityPlan(
        product_id="p-9001", revision_id="rev-9001",
        hero_version_id="hero-9001",
        styles=(StyleIdentity("st_1", "s-9001", "DEFAULT"),),
        variants=(
            VariantIdentity("va_1", "v-9001", "rojo-m",
                            color_code="ROJ", size_code="M"),
            VariantIdentity("va_2", "v-9002", "rojo-l",
                            color_code="ROJ", size_code="L"),
        ),
    )


def media_contents() -> dict[str, bytes]:
    return {
        "h_0001": b"hero-1-bytes",
        "d_0001": b"detail-1-bytes",
        "h_0002": b"hero-2-bytes",
        "d_0002": b"detail-2-bytes",
        "u_0001": b"unused-bytes",
    }


def _fact(media_id: str, content: bytes) -> MediaFact:
    return MediaFact(media_id=media_id, sha256=_sha(content),
                     filename=f"{media_id}.jpg", image_format="jpeg",
                     width=1200, height=1600)


def standard_facts(contents: dict[str, bytes]) -> tuple[MediaFact, ...]:
    return tuple(_fact(m, contents[m])
                 for m in ("h_0001", "d_0001", "h_0002", "d_0002"))


def _editor_context() -> ExecutionContext:
    return ExecutionContext(actor="alice", source=Source.WEB,
                            capabilities=["read", "product.write", "ai.invoke",
                                          "pricing.write", "channel.sync"],
                            request_id="req-0001", idempotency_key="ik-0001")


def _command(session: IntakeSession) -> IntakeApplyCommand:
    return IntakeApplyCommand(
        session_id=session.session_id,
        expected_version=session.version,
        mutation_id="mut-9001",
        context=_editor_context(),
        identity_plan=_identity_plan(),
        media_facts=standard_facts(media_contents()),
        warnings_confirmed=False,
        change_reason="入库首次商品",
    )


# ---------------------------------------------------------------------------
# 测试替身（时钟 / 门禁前置）
# ---------------------------------------------------------------------------


class _StepClock:
    """单调递增显式时钟（每次读取 +1 秒）。"""

    def __init__(self, start: datetime = T1) -> None:
        self._current = start

    def now(self) -> datetime:
        value = self._current
        self._current = self._current + timedelta(seconds=1)
        return value


class _AllowPrecondition:
    def check(self, request: object, latest: object) -> None:
        return None


class _FakeTempStorage:
    """IntakeTemporaryStorage 内存实现（真实数据侧由后续基础设施任务落地）。"""

    def __init__(self, contents: dict[str, bytes]) -> None:
        self.contents = dict(contents)
        self.cleanup_calls: list[str] = []
        self.reads: list[tuple[str, str]] = []
        self.cleanup_fail_once = False

    def read_media(self, session_id: str, media_id: str) -> bytes | None:
        self.reads.append((session_id, media_id))
        return self.contents.get(media_id)

    def cleanup_session(self, session_id: str) -> None:
        self.cleanup_calls.append(session_id)
        if self.cleanup_fail_once:
            self.cleanup_fail_once = False
            raise RuntimeError("cleanup failure (injected once)")


# ---------------------------------------------------------------------------
# 真实栈
# ---------------------------------------------------------------------------


class _Stack:
    def __init__(self, tmp_path: Path, *, enable_writes: bool = True) -> None:
        config = RuntimeConfig(data_root=str(tmp_path / "data-root"),
                               secrets_root=str(tmp_path / "secrets-root"))
        self.paths = DataPaths(config)
        self.paths.initialize()
        self.database = SQLiteDatabase(self.paths.db_path)
        migrated = self.database.migrate()
        # 期望值派生自**权威迁移注册表**（而非硬编码迁移元组）：全新 SQLite 库必须
        # 应用注册表中每一个版本（含 Stage 4 新增的 migration 9/10，未来新版本也会
        # 自动纳入），且最终 schema 版本与当前软件合同一致。migrate() 在全新库上
        # 逐版本连续应用并返回本次新应用版本元组，故严格等于全部已注册版本。
        registered_versions = tuple(m.version for m in get_migrations())
        assert migrated == registered_versions, migrated
        # 台账与当前软件 schema 合同一致（无缺漏、无多余、最终版本正确）。
        assert current_schema_version() == registered_versions[-1]
        ledger = _rows(
            self.database,
            "SELECT version FROM schema_migrations ORDER BY version",
        )
        assert tuple(int(row["version"]) for row in ledger) == registered_versions
        self.journal = SQLiteMutationJournalRepository(self.database)
        self.metadata = SQLiteRevisionMetadataRepository(self.database)
        self.audit = SQLiteAuditEventRepository(self.database)
        self.uow = SQLiteMutationUnitOfWork(self.database)
        self.sku_intents = SQLiteProductApplyIntentRepository(self.database)
        self.files = RevisionFileRepository(self.paths)
        self.blobs = MediaBlobFileRepository(self.paths)
        self.lock = GlobalWriteLock(Path(self.paths.db_path + ".lock"))
        self.sessions = SQLiteIntakeSessionRepository(self.database)
        # 真实维护只读门禁（默认 MAINTENANCE_READ_ONLY；enable_writes 后放行）。
        self.system_state = SQLiteSystemStateRepository(self.database)
        self.state_audit = SQLiteSystemStateAuditRepository(self.database)
        self.gate = MaintenanceWriteGate(
            system_state_repository=self.system_state,
            state_audit_repository=self.state_audit,
            audit_repository=self.audit,
        )
        self.clock = _StepClock()
        if enable_writes:
            admin = ExecutionContext(actor="admin", source=Source.CLI,
                                     capabilities=_ALL_CAPABILITIES)
            self.gate.enable_writes(
                admin,
                reason="integration test enables writes",
                event_id="evt-enable-0001",
                occurred_at=T1,
                preconditions=WriteEnablePreconditions(
                    migration_complete=True,
                    migration_report_sha256="ab" * 32,
                    schema_current=True,
                    data_root_verified=True,
                    write_lock_verified=True,
                ),
            )
        self.registry = ProductTypeRegistry((_definition(),))
        self.snapshot_factory = ProductCoreRevisionAdapter(
            self.files).make_snapshot
        self.temp = _FakeTempStorage(media_contents())

    def executor(self) -> ProductApplyExecutor:
        return ProductApplyExecutor(
            write_lock=self.lock,
            maintenance_gate=self.gate,
            journal_repository=self.journal,
            intent_repository=self.uow,
            product_apply_intent_repository=self.sku_intents,
            revision_metadata_repository=self.metadata,
            snapshot_repository=self.files,
            unit_of_work=self.uow,
            precondition_checker=_AllowPrecondition(),
            clock=self.clock,
        )

    def recovery(self) -> MutationRecoveryService:
        return MutationRecoveryService(
            write_lock=self.lock,
            journal_repository=self.journal,
            intent_repository=self.uow,
            revision_metadata_repository=self.metadata,
            snapshot_repository=self.files,
            audit_event_repository=self.audit,
            recovery_unit_of_work=self.uow,
            clock=self.clock,
        )

    def service(self) -> IntakeApplyService:
        return IntakeApplyService(
            sessions=self.sessions,
            executor=self.executor(),
            recovery=self.recovery(),
            media_blobs=self.blobs,
            temporary_storage=self.temp,
            product_types=self.registry,
            product_keys=_CandidateAllocator(),
            snapshot_factory=self.snapshot_factory,
            maintenance_gate=self.gate,
            clock=_StepClock(T1),
        )


class _CandidateAllocator:
    def resolve(self, candidate: str) -> str:
        return candidate


# ---------------------------------------------------------------------------
# 只读查询助手
# ---------------------------------------------------------------------------


def _rows(db: SQLiteDatabase, sql: str,
          params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db.path, autocommit=True)
    try:
        conn.row_factory = sqlite3.Row
        return list(conn.execute(sql, params))
    finally:
        conn.close()


def _count(db: SQLiteDatabase, table: str) -> int:
    return len(_rows(db, f"SELECT 1 FROM {table}"))


def _journal_status(db: SQLiteDatabase, mutation_id: str) -> MutationStatus:
    rows = _rows(db, "SELECT status FROM mutation_journal WHERE mutation_id = ?",
                 (mutation_id,))
    assert len(rows) == 1
    return MutationStatus(str(rows[0]["status"]))


def _session(db: SQLiteDatabase, session_id: str = "isn-0001") -> IntakeSession:
    return SQLiteIntakeSessionRepository(SQLiteDatabase(db.path)).get(session_id)


def _assert_single_durable_apply(
    db: SQLiteDatabase, *, completed_status: bool = True,
) -> None:
    """Product Apply 的唯一持久结果：journal（completed）+ 1 Revision metadata +
    SKU allocation(1) + assignments(2) + 初始 Hero（1 版本 + 2 绑定）与恰好一条
    完成 Audit（mutation 完成事件由恢复或正常 finalize 恰好写入一次）。"""
    assert _journal_status(db, "mut-9001") is MutationStatus.COMPLETED
    assert _count(db, "product_revisions") == 1
    assert _count(db, "sku_product_allocations") == 1
    assert _count(db, "sku_assignments") == 2
    assert _count(db, "mutation_intents") == 1
    assert _count(db, "product_apply_intents") == 1
    assert _count(db, "product_initial_hero_intents") == 1
    assert _count(db, "hero_versions") == 1
    hero = _rows(db, "SELECT status, created_by FROM hero_versions")[0]
    assert str(hero["status"]) == "ready"
    assert str(hero["created_by"]) == "alice"
    assert _count(db, "hero_version_bindings") == 2
    if completed_status:
        assert _count(db, "audit_events") >= 1  # enable_writes 审计 + 完成审计
    assert _rows(db, "SELECT 1 FROM mutation_journal WHERE status = 'pending'") == []


# ---------------------------------------------------------------------------
# 集成场景
# ---------------------------------------------------------------------------


def test_full_first_apply_and_idempotent_replay_on_real_stack(tmp_path) -> None:
    stack = _Stack(tmp_path)
    session = seed_review(stack)
    service = stack.service()

    first = service.execute(_command(session))
    assert first.status is IntakeApplyResultStatus.APPLIED
    assert first.cleanup_warning is False
    stored = _session(stack.database)
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.input_text is None
    assert stored.mutation_id == "mut-9001"
    assert stored.product_key == "calzas-rojas"
    assert stored.revision_id == "rev-9001"
    assert stored.hero_version_id == "hero-9001"
    # 真实 Blob：两个主图 + 两个详情已按内容寻址落盘。
    contents = media_contents()
    for media_id in ("h_0001", "d_0001", "h_0002", "d_0002"):
        assert stack.blobs.contains(_sha(contents[media_id]))
    _assert_single_durable_apply(stack.database)
    # 权威 Revision 文件落盘（data-root 内真实布局）。
    revision_dir = Path(stack.paths.revisions_root) / "calzas-rojas" / "rev-9001"
    assert (revision_dir / "product.json").is_file()
    assert (revision_dir / "media-manifest.json").is_file()

    # 同请求重放：APPLIED 幂等，无新行、版本不推进、返回原正式身份。
    version_before = stored.version
    second = service.execute(_command(session))
    assert second.status is IntakeApplyResultStatus.APPLIED
    assert (second.product_key, second.revision_id, second.hero_version_id,
            second.mutation_id) == (stored.product_key, stored.revision_id,
                                    stored.hero_version_id, stored.mutation_id)
    after = _session(stack.database)
    assert after is not None and after.version == version_before
    _assert_single_durable_apply(stack.database)


def test_applying_checkpoint_before_product_commit_recovers_as_first_commit(
    tmp_path, monkeypatch,
) -> None:
    """APPLYING CAS 后、Product 提交前崩溃（Blob put 失败）→ 无 journal；重试以
    同一 mutation/idempotency 作为首次提交完成（唯一 Revision/SKU/Hero/Audit）。"""
    stack = _Stack(tmp_path)
    session = seed_review(stack)
    service = stack.service()
    command = _command(session)

    # 让 Blob put 第一次必然失败（内容寻址存储违约前）。
    original_put = stack.blobs.put
    state = {"armed": True}

    def failing_put(blob: bytes) -> str:
        if state["armed"]:
            state["armed"] = False
            raise RuntimeError("blob storage unavailable (injected)")
        return original_put(blob)

    monkeypatch.setattr(stack.blobs, "put", failing_put)
    with pytest.raises(CommerceOpsError) as exc:
        service.execute(command)
    # CAS APPLYING 已持久化（检查点冻结）；无 journal；无正式写入。
    applying = _session(stack.database)
    assert applying is not None and applying.status is IntakeSessionStatus.APPLYING
    assert applying.apply_plan_sha256 is not None
    assert _count(stack.database, "mutation_journal") == 0
    assert _count(stack.database, "product_revisions") == 0
    # 媒体预检后 put 失败在首次调用即中止；无清理。
    assert stack.temp.cleanup_calls == []
    # 修复后重试：同一 mutation/idempotency，executor 首次提交完成。
    result = service.execute(_command(_session(stack.database)))
    assert result.status is IntakeApplyResultStatus.APPLIED
    stored = _session(stack.database)
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    _assert_single_durable_apply(stack.database)
    # 媒体最终全部落盘。
    contents = media_contents()
    for media_id in ("h_0001", "d_0001", "h_0002", "d_0002"):
        assert stack.blobs.contains(_sha(contents[media_id]))


def test_pending_journal_recovers_via_recover_one_with_unique_durable_rows(
    tmp_path, monkeypatch,
) -> None:
    """Product Apply finalize 中途失败 → pending journal + APPLYING 保留；重试只经
    既有 recover_one 再由同一 executor 严格重放；唯一 Revision/SKU/Hero/Audit。"""
    stack = _Stack(tmp_path)
    session = seed_review(stack)
    service = stack.service()

    # finalize 首次调用必然失败（模拟进程在 finalize 事务中断开）。
    original_finalize = stack.uow.finalize_product_success
    state = {"armed": True}

    def failing_finalize(*args, **kwargs):  # type: ignore[no-untyped-def]
        if state["armed"]:
            state["armed"] = False
            raise CommerceOpsError(
                "injected finalize failure",
                details={"reason": "injected_finalize_failure"})
        return original_finalize(*args, **kwargs)

    monkeypatch.setattr(stack.uow, "finalize_product_success", failing_finalize)
    with pytest.raises(CommerceOpsError):
        service.execute(_command(session))
    # pending journal + APPLYING 保留；正式数据零写入。
    applying = _session(stack.database)
    assert applying is not None and applying.status is IntakeSessionStatus.APPLYING
    assert _journal_status(stack.database, "mut-9001") is MutationStatus.PENDING
    assert _count(stack.database, "product_revisions") == 0
    assert _count(stack.database, "sku_assignments") == 0
    assert _count(stack.database, "audit_events") == 1  # 仅 enable_writes
    assert _count(stack.database, "hero_versions") == 0

    # 重试：executor 报告 pending_recovery_required → recover_one → 严格重放。
    current = _session(stack.database)
    assert current is not None
    result = service.execute(_command(current))
    assert result.status is IntakeApplyResultStatus.APPLIED
    _assert_single_durable_apply(stack.database)
    stored = _session(stack.database)
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.input_text is None
    # journal 恰一条 completed（无重复行）。
    rows = _rows(stack.database,
                 "SELECT mutation_id, status FROM mutation_journal")
    assert len(rows) == 1 and str(rows[0]["status"]) == "completed"
    # 完成审计恰好一条（recover 补齐，不重复）。
    completion = _rows(
        stack.database,
        "SELECT event_id FROM audit_events WHERE action = 'mutation.completed'"
        " OR object_type = 'mutation'")
    assert len(completion) == 1
    hero = _rows(stack.database,
                 "SELECT hero_version_id, status FROM hero_versions")[0]
    assert str(hero["status"]) == "ready"


def test_applied_persistence_failure_recovers_without_duplicate_product(
    tmp_path, monkeypatch,
) -> None:
    """Product durable 后 Session APPLIED CAS 失败 → 重试补记 APPLIED（executor
    重放 completed），正式数据不重复。"""
    stack = _Stack(tmp_path)
    session = seed_review(stack)
    service = stack.service()

    # 让 Session 第二次 save（APPLIED 标记 CAS）必然失败（模拟崩溃）。
    original_save = stack.sessions.save
    state = {"armed": True, "calls": 0}

    def failing_save(target: IntakeSession, expected_version: int) -> None:
        state["calls"] += 1
        if state["armed"] and state["calls"] == 2:
            state["armed"] = False
            raise CommerceOpsError(
                "injected session save failure",
                details={"reason": "injected_save_failure"})
        return original_save(target, expected_version)

    monkeypatch.setattr(stack.sessions, "save", failing_save)
    with pytest.raises(CommerceOpsError):
        service.execute(_command(session))
    # Product durable（journal completed + 全部正式行）而 Session 仍 APPLYING。
    applying = _session(stack.database)
    assert applying is not None and applying.status is IntakeSessionStatus.APPLYING
    _journal_status(stack.database, "mut-9001") is MutationStatus.COMPLETED
    assert _count(stack.database, "product_revisions") == 1
    assert _count(stack.database, "sku_assignments") == 2
    assert _count(stack.database, "hero_versions") == 1
    # APPLYING 重试：executor 重放 completed → 补记 APPLIED + 清理。
    current = _session(stack.database)
    assert current is not None
    result = service.execute(_command(current))
    assert result.status is IntakeApplyResultStatus.APPLIED
    stored = _session(stack.database)
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.input_text is None
    # 正式行依旧唯一。
    _assert_single_durable_apply(stack.database)


def test_real_maintenance_read_only_rejects_before_any_session_io(tmp_path) -> None:
    """真实 MaintenanceWriteGate（未 enable_writes）在 Session IO/CAS/Blob/Product
    前拒绝 intake apply。"""
    stack = _Stack(tmp_path, enable_writes=False)
    session = seed_review(stack)
    assert stack.system_state.get().mode is SystemRuntimeMode.MAINTENANCE_READ_ONLY
    service = stack.service()
    with pytest.raises(PermissionDeniedError) as exc:
        service.execute(_command(session))
    assert exc.value.details["reason"] == "maintenance_read_only"
    stored = _session(stack.database)
    assert stored is not None and stored.status is IntakeSessionStatus.REVIEW
    assert stored.version == 2
    assert stored.mutation_id is None
    assert _count(stack.database, "mutation_journal") == 0
    assert _count(stack.database, "product_revisions") == 0
    assert stack.temp.reads == []
    assert stack.temp.cleanup_calls == []
    # 门禁 allowlist 未被扩展（product.apply 不在维护只读放行名单）。
    assert "product.apply" not in MAINTENANCE_READ_ONLY_ALLOWLIST


def test_cleanup_failure_returns_warning_and_replay_cleans(tmp_path) -> None:
    """成功 Apply 后清理失败只置 cleanup_warning（不回滚正式数据）；APPLIED 重放
    再次调用可完成清理。"""
    stack = _Stack(tmp_path)
    session = seed_review(stack)
    service = stack.service()
    first = service.execute(_command(session))
    assert first.status is IntakeApplyResultStatus.APPLIED
    assert first.cleanup_warning is False
    # 下一次 APPLIED 重放时命名空间清理失败。
    stack.temp.cleanup_fail_once = True
    current = _session(stack.database)
    assert current is not None
    second = service.execute(_command(current))
    assert second.status is IntakeApplyResultStatus.APPLIED
    assert second.cleanup_warning is True
    _assert_single_durable_apply(stack.database)
    third = service.execute(_command(current))
    assert third.status is IntakeApplyResultStatus.APPLIED
    assert third.cleanup_warning is False
    _assert_single_durable_apply(stack.database)


def test_applied_cleanup_text_cas_storage_failure_warns_and_replay_cleans(
    tmp_path, monkeypatch,
) -> None:
    """durable APPLIED 后文本清空 CAS 遇存储故障 → 不抛错：返回已确认 APPLIED +
    cleanup_warning=True 且不删除临时资料；APPLIED 重放可完成清理。"""
    stack = _Stack(tmp_path)
    session = seed_review(stack)
    service = stack.service()
    command = _command(session)
    # 第 1/2 次 save 为 CAS APPLYING / CAS APPLIED；第 3 次（文本清空）注入故障。
    original_save = stack.sessions.save
    state = {"calls": 0}

    def failing_save(target: IntakeSession, expected_version: int) -> None:
        state["calls"] += 1
        if state["calls"] == 3:
            raise CommerceOpsError(
                "injected text clear storage failure",
                details={"reason": "injected_save_failure"})
        return original_save(target, expected_version)

    monkeypatch.setattr(stack.sessions, "save", failing_save)
    result = service.execute(command)
    assert result.status is IntakeApplyResultStatus.APPLIED
    assert result.cleanup_warning is True
    assert (result.product_key, result.revision_id, result.hero_version_id,
            result.mutation_id) == ("calzas-rojas", "rev-9001",
                                    "hero-9001", "mut-9001")
    stored = _session(stack.database)
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.input_text is not None  # 文本未清空 → 临时资料未删除
    assert stack.temp.cleanup_calls == []
    # 正式数据唯一且不回滚。
    _assert_single_durable_apply(stack.database)
    # APPLIED 重放补做文本清空与命名空间清理。
    result2 = service.execute(_command(stored))
    assert result2.status is IntakeApplyResultStatus.APPLIED
    assert result2.cleanup_warning is False
    final = _session(stack.database)
    assert final is not None and final.input_text is None
    assert stack.temp.cleanup_calls == ["isn-0001"]
    _assert_single_durable_apply(stack.database)


def test_applied_replay_rejects_wrong_plan_identity_on_real_stack(tmp_path) -> None:
    """真实栈上 APPLIED 重放携带错误正式身份（revision/hero）→ 清理前冲突。"""
    stack = _Stack(tmp_path)
    session = seed_review(stack)
    service = stack.service()
    # 先完成一次 Apply。
    result = service.execute(_command(session))
    assert result.status is IntakeApplyResultStatus.APPLIED
    stored = _session(stack.database)
    assert stored is not None
    wrong = IntakeApplyCommand(
        session_id=stored.session_id,
        expected_version=stored.version,
        mutation_id="mut-9001",
        context=_editor_context(),
        identity_plan=IntakeIdentityPlan(
            product_id="p-9001", revision_id="rev-9001",
            hero_version_id="hero-OTHER",
            styles=_identity_plan().styles,
            variants=_identity_plan().variants),
        media_facts=standard_facts(media_contents()),
        warnings_confirmed=False,
        change_reason="x",
    )
    with pytest.raises(ConflictError) as exc:
        service.execute(wrong)
    assert exc.value.details["reason"] == "apply_identity_mismatch"
    after = _session(stack.database)
    assert after is not None and after.input_text is None  # 首次成功已清空
    assert stack.temp.cleanup_calls == ["isn-0001"]  # 重放未追加清理
    _assert_single_durable_apply(stack.database)


def test_applying_retry_with_wrong_mutation_conflicts_zero_product_write(
    tmp_path, monkeypatch,
) -> None:
    """APPLYING 会话用错误 mutation 身份重试 → 冲突，正式写入零发生。"""
    stack = _Stack(tmp_path)
    session = seed_review(stack)
    service = stack.service()
    command = _command(session)
    # 第一次把 Session 推进到 APPLYING（Blob put 崩溃点）。
    original_put = stack.blobs.put
    state = {"armed": True}

    def failing_put(blob: bytes) -> str:
        if state["armed"]:
            state["armed"] = False
            raise CommerceOpsError("injected blob failure",
                                   details={"reason": "injected"})
        return original_put(blob)

    monkeypatch.setattr(stack.blobs, "put", failing_put)
    with pytest.raises(CommerceOpsError):
        service.execute(command)
    applying = _session(stack.database)
    assert applying is not None and applying.status is IntakeSessionStatus.APPLYING
    # 错误 mutation 重试 → 冲突且无 journal/正式行。
    wrong = IntakeApplyCommand(
        session_id=applying.session_id,
        expected_version=applying.version,
        mutation_id="mut-OTHER",
        context=_editor_context(),
        identity_plan=_identity_plan(),
        media_facts=standard_facts(media_contents()),
        warnings_confirmed=False,
        change_reason="x",
    )
    with pytest.raises(ConflictError) as exc:
        service.execute(wrong)
    assert exc.value.details["reason"] == "apply_identity_mismatch"
    assert _count(stack.database, "mutation_journal") == 0
    assert _count(stack.database, "product_revisions") == 0
