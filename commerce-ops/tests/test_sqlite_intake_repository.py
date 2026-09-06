"""SQLiteIntakeSessionRepository（S3-03B，migration 7）行为测试。

覆盖（细化合同 §5 + 任务合同第 4–6 点）：
- migration 7 ``intake_sessions`` 之上的 create/get/save/get_by_mutation_id；
- create 只接受 version 0 DRAFT；重复 session_id 稳定 ConflictError；
- save 线性 CAS：BEGIN IMMEDIATE 内存储版本 == expected_version 且
  session.version == expected_version + 1 才原子推进 +1；冲突/跳版本/回退/
  session_id 不存在全部零写入；
- mutation_id 与 canonical 文档解码结果严格一致；APPLYING 即命中
  get_by_mutation_id；跨 Session 重复 mutation_id 写冲突 fail-closed；
  唯一索引被破坏（读侧重复行）fail-closed；
- 坏 JSON / 非 canonical / 未知字段或 enum / 不变量破坏 / 列与文档身份·版本·
  mutation 不一致 → ConfigurationError（corrupt_stored_record），禁止自动修复；
- SQLite 故障映射安全稳定错误，公开 message/details 不回显文档、input_text、
  模型 raw_text 或数据库路径；
- 真实并发线性 CAS：两个进程/线程以相同 expected_version 竞争，恰好一个成功。

只使用 tmp_path SQLite 与显式临时数据根/secrets 根环境；不读取正式 state、
secrets、媒体、日志或调用渠道。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone

import pytest

from commerce_ops.application.contracts.errors import (
    CommerceOpsError,
    ConfigurationError,
    ConflictError,
    ErrorCode,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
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
    IntakeSessionRepository,
    IntakeSessionStatus,
    ProposalDraft,
    ProposalField,
    begin_apply,
    create_intake_session,
    encode_session,
    finish_ai_run_success,
    mark_applied,
    start_ai_run,
)
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase,
    SQLiteIntakeSessionRepository,
    get_migrations,
)

# 当前注册表的完整版本序列：空库 migrate 应用完整连续注册表。由注册表派生而非
# 硬编码尾版本号，migration 追加（如未来 10）时本文件无需改动。
MIGRATION_VERSIONS = tuple(m.version for m in get_migrations())

UTC = timezone.utc

_T0 = datetime(2026, 9, 5, 8, 0, 0, tzinfo=UTC)
_T1 = datetime(2026, 9, 5, 8, 1, 0, tzinfo=UTC)
_T2 = datetime(2026, 9, 5, 8, 2, 0, tzinfo=UTC)
_T3 = datetime(2026, 9, 5, 8, 3, 0, tzinfo=UTC)
_T4 = datetime(2026, 9, 5, 8, 4, 0, tzinfo=UTC)

_SECRET_MARKER = "top-s3cret-input-text"

# 合法的 64 位小写十六进制 apply plan sha（崩溃重试必须严格复用的计划哈希）。
_PLAN_SHA = "a" * 64


# ---------------------------------------------------------------------------
# 领域值构建助手（复用 S3-03A 冻结 DTO 的公开构造器）
# ---------------------------------------------------------------------------


def _canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _manifest(*, extra: dict[str, object] | None = None) -> bytes:
    doc: dict[str, object] = {"lang": "es-CL", "media": []}
    if extra:
        doc.update(extra)
    return json.dumps(doc).encode("utf-8")


def _controlled(code: str = "rojo", label: str = "Rojo") -> ControlledValue:
    return ControlledValue(code=code, label_es=label)


def _evidence(source_id: str = "sha_" + "a" * 62) -> EvidenceItem:
    return EvidenceItem(evidence_type="product_image", source_id=source_id, summary_zh="主图显示颜色")


def _field(field_key: str = "color") -> ProposalField:
    value = _canon({"code": "rojo", "label_es": "Rojo"})
    return ProposalField(
        field_key=field_key,
        value_json=value,
        original_ai_value_json=value,
        label_zh="颜色",
        explanation_zh="商品主色。",
        confidence=Confidence.HIGH,
        evidence=(_evidence(),),
        manually_edited=False,
    )


def _variant(variant_id: str = "va-1") -> DraftVariant:
    return DraftVariant(
        variant_id=variant_id,
        review_name="Rojo / M",
        color_dimension=None,
        size_dimension=None,
        fields=(_field(),),
        hero_media_ids=("m-1",),
        detail_media_ids=("m-2",),
    )


def _style(style_id: str = "st-1") -> DraftStyle:
    return DraftStyle(style_id=style_id, name_es="Camiseta", variants=(_variant(),))


def _proposal(*, ai_run_id: str = "run-1") -> ProposalDraft:
    return ProposalDraft(
        ai_run_id=ai_run_id,
        product_type_key="apparel",
        adapter_version="v1",
        product_key_candidate="camiseta-roja",
        name_es="Camiseta roja",
        product_fields=(),
        styles=(_style(),),
        unused_media_ids=("m-3",),
        generated_at=_T2,
    )


FULL_SUMMARY = _canon(
    {
        "profile_key": "intake_classify",
        "task_type": "classify",
        "provider_kind": "lm_studio",
        "base_url": "http://127.0.0.1:1234/v1",
        "model": "intake-model",
        "prompt_version": "v1",
        "schema_version": "v1",
        "capabilities": ["text", "vision"],
    }
)


def _draft(
    *,
    session_id: str = "isn-0001",
    version: int = 0,
    input_text: str | None = None,
    created_by: str = "user-42",
    status: object = IntakeSessionStatus.DRAFT,
) -> IntakeSession:
    return IntakeSession(
        session_id=session_id,
        created_by=created_by,
        input_manifest_json=_manifest(),
        status=status,
        version=version,
        input_text=input_text,
        created_at=_T0,
        updated_at=_T0,
    )


def _clone(session: IntakeSession, **overrides: object) -> IntakeSession:
    """以既有 Session 全字段重建新 Session（版本/内容变更由调用方显式给出）。"""
    values: dict[str, object] = {
        "session_id": session.session_id,
        "created_by": session.created_by,
        "input_manifest_json": session.input_manifest_json,
        "status": session.status,
        "version": session.version,
        "proposal": session.proposal,
        "source_revision_id": session.source_revision_id,
        "ai_run_id": session.ai_run_id,
        "resume_status": session.resume_status,
        "ai_run_audit": session.ai_run_audit,
        "proposal_ai_run_audit": session.proposal_ai_run_audit,
        "input_text": session.input_text,
        "product_key": session.product_key,
        "revision_id": session.revision_id,
        "hero_version_id": session.hero_version_id,
        "apply_plan_sha256": session.apply_plan_sha256,
        "mutation_id": session.mutation_id,
        "apply_idempotency_key": session.apply_idempotency_key,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
    }
    values.update(overrides)
    return IntakeSession(**values)


def _raw(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.row_factory = sqlite3.Row
    return conn


def _count(db_path: str) -> int:
    conn = _raw(db_path)
    try:
        row = conn.execute("SELECT count(*) FROM intake_sessions").fetchone()
    finally:
        conn.close()
    assert row is not None
    return int(row[0])


def _stored_bytes(db_path: str, session_id: str) -> bytes:
    conn = _raw(db_path)
    try:
        row = conn.execute(
            "SELECT canonical_document FROM intake_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    return bytes(row[0])


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(tmp_path / "data-root"))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(tmp_path / "secrets-root"))
    return str(tmp_path / "intake.db")


@pytest.fixture
def repo(db_path) -> SQLiteIntakeSessionRepository:
    database = SQLiteDatabase(db_path)
    assert database.migrate() == MIGRATION_VERSIONS
    return SQLiteIntakeSessionRepository(database)


# ---------------------------------------------------------------------------
# Protocol / create / get
# ---------------------------------------------------------------------------


def test_repository_conforms_to_intake_session_repository_protocol(repo) -> None:
    assert isinstance(repo, IntakeSessionRepository)


def test_create_and_get_roundtrip_preserves_full_draft(repo, db_path) -> None:
    session = _draft(input_text=f"texto original es-CL / 中文说明\n{_SECRET_MARKER}")
    repo.create(session)
    stored = repo.get(session.session_id)
    assert stored is not None
    assert stored == session
    assert stored.input_text == session.input_text
    assert stored.created_at == _T0
    assert stored.updated_at == _T0
    assert stored.status is IntakeSessionStatus.DRAFT
    # canonical 文档按 encode_session 原样入库（单行 canonical JSON）。
    assert _stored_bytes(db_path, session.session_id) == encode_session(session)
    assert _count(db_path) == 1


def test_get_missing_returns_none(repo) -> None:
    assert repo.get("isn-absent") is None


def test_create_rejects_non_draft_status(repo, db_path) -> None:
    audit = AiRunAudit(
        run_id="run-1",
        profile_summary=FULL_SUMMARY,
        status=AiRunAuditStatus.SUCCESS,
        started_at=_T1,
        finished_at=_T2,
    )
    review = _clone(
        _draft(),
        status=IntakeSessionStatus.REVIEW,
        proposal=_proposal(),
        proposal_ai_run_audit=audit,
    )
    with pytest.raises(InvalidStateError) as exc:
        repo.create(review)
    assert exc.value.details == {"field": "status", "reason": "must_be_draft"}
    assert _count(db_path) == 0


def test_create_rejects_nonzero_version(repo, db_path) -> None:
    session = _draft(version=3)
    with pytest.raises(InvalidStateError) as exc:
        repo.create(session)
    assert exc.value.details == {"field": "version", "reason": "must_be_version_zero"}
    assert _count(db_path) == 0


def test_create_duplicate_session_id_conflict_and_zero_extra_writes(repo, db_path) -> None:
    repo.create(_draft())
    duplicate = _draft(input_text="different content")
    with pytest.raises(ConflictError) as exc:
        repo.create(duplicate)
    assert exc.value.code is ErrorCode.CONFLICT
    assert exc.value.details == {"reason": "duplicate_session_id"}
    assert _count(db_path) == 1
    # 原行未被第二次 create 改写（内容保持首次写入的 canonical 文档）。
    assert _stored_bytes(db_path, "isn-0001") == encode_session(_draft())


def test_create_rejects_non_session_argument(repo, db_path) -> None:
    with pytest.raises(TypeError):
        repo.create(object())  # type: ignore[arg-type]
    assert _count(db_path) == 0


def test_get_rejects_invalid_session_id_key(repo) -> None:
    for bad in (None, "", "  ", "isn\n0001", 42):
        with pytest.raises(InvalidArgumentError):
            repo.get(bad)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# save 线性 CAS
# ---------------------------------------------------------------------------


def test_save_linear_cas_advances_version_exactly_once(repo, db_path) -> None:
    v0 = _draft()
    repo.create(v0)
    v1 = _clone(v0, version=1, input_text="primera edición")
    repo.save(v1, expected_version=0)
    stored = repo.get(v0.session_id)
    assert stored is not None
    assert stored == v1
    assert stored.version == 1
    # 再推进一次。
    v2 = _clone(v1, version=2, input_text="segunda edición")
    repo.save(v2, expected_version=1)
    assert repo.get(v0.session_id) == v2
    assert _count(db_path) == 1
    assert _stored_bytes(db_path, v0.session_id) == encode_session(v2)


def test_save_with_stale_expected_version_conflicts_zero_write(repo, db_path) -> None:
    v0 = _draft()
    repo.create(v0)
    v1 = _clone(v0, version=1, input_text="new")
    repo.save(v1, expected_version=0)
    before = _stored_bytes(db_path, v0.session_id)
    # 调用方仍持旧 expected_version=0，数据库已是 1 → 稳定冲突。
    late = _clone(v0, version=1, input_text="late writer")
    with pytest.raises(ConflictError) as exc:
        repo.save(late, expected_version=0)
    assert exc.value.details == {"reason": "version_mismatch"}
    stored = repo.get(v0.session_id)
    assert stored is not None and stored == v1
    assert _stored_bytes(db_path, v0.session_id) == before
    assert _count(db_path) == 1


def test_save_version_jump_conflicts_zero_write(repo, db_path) -> None:
    repo.create(_draft())
    jumped = _clone(_draft(), version=5, input_text="skipped")
    with pytest.raises(ConflictError) as exc:
        repo.save(jumped, expected_version=0)
    assert exc.value.details == {"reason": "version_jump"}
    assert repo.get("isn-0001") == _draft()
    assert _count(db_path) == 1


def test_save_version_rollback_conflicts_zero_write(repo, db_path) -> None:
    v0 = _draft()
    repo.create(v0)
    repo.save(_clone(v0, version=1, input_text="v1"), expected_version=0)
    before = _stored_bytes(db_path, "isn-0001")
    # 版本未前进（session.version == expected_version）→ 回退类冲突。
    stale_copy = _clone(v0, version=1, input_text="resubmitted stale")
    with pytest.raises(ConflictError) as exc:
        repo.save(stale_copy, expected_version=1)
    assert exc.value.details == {"reason": "version_rollback"}
    assert _stored_bytes(db_path, "isn-0001") == before
    # 明显落后也拒绝。
    with pytest.raises(ConflictError) as exc:
        repo.save(_clone(v0, version=0), expected_version=1)
    assert exc.value.details == {"reason": "version_rollback"}
    assert _count(db_path) == 1


def test_save_missing_session_not_found_zero_write(repo, db_path) -> None:
    session = _draft(session_id="isn-ghost", version=1)
    with pytest.raises(NotFoundError) as exc:
        repo.save(session, expected_version=0)
    assert exc.value.details == {"reason": "missing_session"}
    assert _count(db_path) == 0


def test_save_rejects_invalid_expected_version_argument(repo, db_path) -> None:
    repo.create(_draft())
    v1 = _clone(_draft(), version=1)
    for bad in (None, True, "0", 1.5, -1):
        with pytest.raises(InvalidArgumentError):
            repo.save(v1, bad)  # type: ignore[arg-type]
    # 未迁移到任何新版本。
    assert repo.get("isn-0001") == _draft()
    assert _count(db_path) == 1


# ---------------------------------------------------------------------------
# 全 Apply 生命周期 + get_by_mutation_id
# ---------------------------------------------------------------------------


def test_full_apply_lifecycle_roundtrip_and_mutation_lookup(repo, db_path) -> None:
    """真实 review 状态机产物逐版本持久化；APPLYING 起 get_by_mutation_id 即命中。"""
    s0 = create_intake_session(
        session_id="isn-flow-1",
        created_by="user-42",
        input_manifest_json=_manifest(),
        input_text=f"原始输入 {_SECRET_MARKER}",
        at=_T0,
    )
    assert s0.version == 0
    repo.create(s0)
    assert repo.get("isn-flow-1") == s0

    s1 = start_ai_run(s0, run_id="run-1", profile_summary=FULL_SUMMARY, at=_T1)
    assert s1.status is IntakeSessionStatus.AI_RUNNING
    assert s1.version == 1
    repo.save(s1, expected_version=0)
    assert repo.get("isn-flow-1") == s1

    s2 = finish_ai_run_success(
        s1,
        run_id="run-1",
        proposal=_proposal(ai_run_id="run-1"),
        raw_text="modelo: camiseta roja algodón\nsegunda línea",
        finished_at=_T2,
        at=_T2,
    )
    assert s2.status is IntakeSessionStatus.REVIEW
    assert s2.version == 2
    repo.save(s2, expected_version=1)
    assert repo.get("isn-flow-1") == s2

    s3 = begin_apply(
        s2,
        mutation_id="mut-1",
        idempotency_key="ik-1",
        product_key="camiseta-roja",
        revision_id="rev-1",
        hero_version_id="hero-1",
        apply_plan_sha256=_PLAN_SHA,
        at=_T3,
    )
    assert s3.status is IntakeSessionStatus.APPLYING
    assert s3.version == 3
    assert s3.product_key == "camiseta-roja"
    assert s3.revision_id == "rev-1"
    assert s3.hero_version_id == "hero-1"
    assert s3.apply_plan_sha256 == _PLAN_SHA
    repo.save(s3, expected_version=2)
    assert repo.get("isn-flow-1") == s3
    # APPLYING 即可按 mutation_id 命中（同幂等重放检查）。
    by_mutation = repo.get_by_mutation_id("mut-1")
    assert by_mutation is not None
    assert by_mutation == s3
    assert by_mutation.status is IntakeSessionStatus.APPLYING

    s4 = mark_applied(
        s3, product_key="camiseta-roja", revision_id="rev-1", at=_T4
    )
    assert s4.status is IntakeSessionStatus.APPLIED
    assert s4.version == 4
    # APPLIED 保留完整计划检查点（与 begin_apply 固定值一致，不允许替换）。
    assert s4.product_key == "camiseta-roja"
    assert s4.revision_id == "rev-1"
    assert s4.hero_version_id == "hero-1"
    assert s4.apply_plan_sha256 == _PLAN_SHA
    assert s4.mutation_id == "mut-1"
    assert s4.apply_idempotency_key == "ik-1"
    repo.save(s4, expected_version=3)
    assert repo.get("isn-flow-1") == s4
    # APPLIED 后仍可按 mutation_id 重放检查。
    assert repo.get_by_mutation_id("mut-1") == s4
    assert _count(db_path) == 1
    # canonical 文档按 encode_session 原样保存（含 input_text/raw_text 内部值）。
    assert _stored_bytes(db_path, "isn-flow-1") == encode_session(s4)


def test_applying_crash_checkpoint_survives_save_reload_and_replay(repo, db_path) -> None:
    """APPLYING 崩溃检查点（计划身份 + 恢复身份）随 CAS 持久化，读回完整保留。"""
    s0 = _draft(session_id="isn-crash-1")
    repo.create(s0)
    # REVIEW（人工审核完成，尚未受理 Apply）。
    audit = AiRunAudit(
        run_id="run-1",
        profile_summary=FULL_SUMMARY,
        status=AiRunAuditStatus.SUCCESS,
        started_at=_T1,
        finished_at=_T2,
    )
    review = _clone(
        s0,
        version=1,
        status=IntakeSessionStatus.REVIEW,
        proposal=_proposal(),
        proposal_ai_run_audit=audit,
    )
    repo.save(review, expected_version=0)
    # 同一次 CAS：REVIEW -> APPLYING 固定 product/revision/hero 身份与计划哈希。
    applying = _clone(
        review,
        version=2,
        status=IntakeSessionStatus.APPLYING,
        mutation_id="mut-crash-1",
        apply_idempotency_key="ik-crash-1",
        product_key="camiseta-roja",
        revision_id="rev-1",
        hero_version_id="hero-1",
        apply_plan_sha256=_PLAN_SHA,
    )
    repo.save(applying, expected_version=1)
    # “崩溃”后重新打开仓库（同一 DB 文件），读取仍得到完整检查点。
    fresh = SQLiteIntakeSessionRepository(SQLiteDatabase(db_path))
    stored = fresh.get("isn-crash-1")
    assert stored is not None
    assert stored == applying
    assert stored.status is IntakeSessionStatus.APPLYING
    assert (
        stored.product_key,
        stored.revision_id,
        stored.hero_version_id,
        stored.apply_plan_sha256,
    ) == ("camiseta-roja", "rev-1", "hero-1", _PLAN_SHA)
    assert stored.mutation_id == "mut-crash-1"
    assert stored.apply_idempotency_key == "ik-crash-1"
    # 重放编排以同一 mutation_id 命中该 APPLYING 会话（不重新 begin）。
    assert fresh.get_by_mutation_id("mut-crash-1") == stored
    # 崩溃恢复后补记 APPLIED：结果身份必须与固定计划身份一致，检查点完整保留。
    applied = mark_applied(
        stored, product_key="camiseta-roja", revision_id="rev-1", at=_T3
    )
    assert applied.status is IntakeSessionStatus.APPLIED
    fresh.save(applied, expected_version=2)
    again = fresh.get("isn-crash-1")
    assert again is not None
    assert again == applied
    assert again.apply_plan_sha256 == _PLAN_SHA
    assert again.hero_version_id == "hero-1"
    assert again.product_key == "camiseta-roja"
    assert again.revision_id == "rev-1"
    assert again.mutation_id == "mut-crash-1"


def test_stored_applying_doc_with_hash_or_identity_drift_fails_closed(
    repo, db_path
) -> None:
    """存储的 APPLYING 文档若计划检查点出现哈希/身份漂移，读侧 fail-closed。

    合法但不同的计划身份无法在存储层判真伪（由编排方重建计划后核对）；任何
    结构上非法的漂移（非 64 位小写十六进制哈希、非法身份 token、半套检查点）
    一律按损坏记录拒绝，不猜测补值。"""
    s0 = _draft(session_id="isn-drift-1")
    repo.create(s0)
    applying = _applying(s0, mutation_id="mut-drift-1", idempotency_key="ik-drift-1")
    repo.save(applying, expected_version=0)

    def overwrite_doc(session_id: str, payload: bytes) -> None:
        conn = _raw(db_path)
        try:
            conn.execute(
                "UPDATE intake_sessions SET canonical_document = ? WHERE session_id = ?",
                (payload, session_id),
            )
        finally:
            conn.close()

    # 哈希大写漂移（仍保持 canonical JSON 书写）→ 拒绝。
    upper_doc = encode_session(applying).decode("utf-8").replace(_PLAN_SHA, "A" * 64)
    overwrite_doc("isn-drift-1", upper_doc.encode("utf-8"))
    with pytest.raises(ConfigurationError) as exc:
        repo.get("isn-drift-1")
    assert exc.value.details == {"reason": "corrupt_stored_record"}

    # 恢复原文档后：hero_version_id 被改写为路径穿越 token → 拒绝。
    overwrite_doc("isn-drift-1", encode_session(applying))
    tampered = encode_session(applying).decode("utf-8").replace('"hero_version_id":"hero-1"', '"hero_version_id":"../hero-1"')
    overwrite_doc("isn-drift-1", tampered.encode("utf-8"))
    with pytest.raises(ConfigurationError):
        repo.get("isn-drift-1")

    # 恢复原文档后：缺一个计划检查点键（半套）→ 拒绝。
    overwrite_doc("isn-drift-1", encode_session(applying))
    doc = json.loads(encode_session(applying))
    doc.pop("hero_version_id")
    partial = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    overwrite_doc("isn-drift-1", partial.encode("utf-8"))
    with pytest.raises(ConfigurationError):
        repo.get("isn-drift-1")

    # 原文档恢复后仓库可正常读取（零永久破坏）。
    overwrite_doc("isn-drift-1", encode_session(applying))
    assert repo.get("isn-drift-1") == applying


def _legacy_doc(session: IntakeSession) -> bytes:
    """模拟旧版无 Apply 计划检查点键（hero_version_id / apply_plan_sha256）的
    会话 canonical 文档（从当前 encode 产物去掉两个新键，仍为旧版 canonical）。"""
    doc = json.loads(encode_session(session))
    doc.pop("hero_version_id")
    doc.pop("apply_plan_sha256")
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def test_legacy_doc_without_apply_identity_remains_readable(repo, db_path) -> None:
    """旧版 REVIEW/DRAFT 文档（无计划检查点键）继续可解码；检查点字段读为空。"""
    s0 = _draft(session_id="isn-legacy-1")
    repo.create(s0)
    review = _clone(
        s0,
        version=1,
        status=IntakeSessionStatus.REVIEW,
        proposal=_proposal(),
        proposal_ai_run_audit=AiRunAudit(
            run_id="run-1",
            profile_summary=FULL_SUMMARY,
            status=AiRunAuditStatus.SUCCESS,
            started_at=_T1,
            finished_at=_T2,
        ),
    )
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE intake_sessions SET version = ?, mutation_id = ?, canonical_document = ?"
            " WHERE session_id = ?",
            (review.version, review.mutation_id, _legacy_doc(review), "isn-legacy-1"),
        )
    finally:
        conn.close()
    stored = repo.get("isn-legacy-1")
    assert stored is not None
    assert stored.status is IntakeSessionStatus.REVIEW
    assert stored.hero_version_id is None
    assert stored.apply_plan_sha256 is None
    assert stored.product_key is None
    assert stored.revision_id is None


def test_legacy_applying_or_applied_doc_missing_checkpoint_fails_closed(
    repo, db_path
) -> None:
    """旧版 APPLYING/APPLIED 文档缺计划检查点 → 按损坏记录 fail-closed。"""
    s0 = _draft(session_id="isn-legacy-2")
    repo.create(s0)
    applying = _applying(s0, mutation_id="mut-legacy-1", idempotency_key="ik-legacy-1")
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE intake_sessions SET canonical_document = ? WHERE session_id = ?",
            (_legacy_doc(applying), "isn-legacy-2"),
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.get("isn-legacy-2")
    assert exc.value.details == {"reason": "corrupt_stored_record"}


def test_get_by_mutation_id_missing_returns_none(repo) -> None:
    assert repo.get_by_mutation_id("mut-absent") is None


def test_get_by_mutation_id_rejects_invalid_key(repo) -> None:
    for bad in (None, "", " ", "mut\n1", 7):
        with pytest.raises(InvalidArgumentError):
            repo.get_by_mutation_id(bad)  # type: ignore[arg-type]


def test_duplicate_mutation_id_across_sessions_conflicts_zero_write(
    repo, db_path
) -> None:
    """两个不同 Session 不得记录同一 Apply mutation_id（fail-closed）。"""
    s0 = _draft(session_id="isn-0001")
    repo.create(s0)
    s1 = _draft(session_id="isn-0002")
    repo.create(s1)
    # APPLYING 需要 mutation/幂等身份与匹配的 proposal/来源审计。
    applying = _applying(s0, mutation_id="mut-1", idempotency_key="ik-1")
    repo.save(applying, expected_version=0)
    other = _applying(s1, mutation_id="mut-1", idempotency_key="ik-1")
    with pytest.raises(ConflictError) as exc:
        repo.save(other, expected_version=0)
    assert exc.value.details == {"reason": "duplicate_mutation_id"}
    # 第二 Session 零写入（仍为 DRAFT v0）。
    assert repo.get("isn-0002") == s1
    assert _count(db_path) == 2
    # 唯一冲突不破坏既有命中。
    assert repo.get_by_mutation_id("mut-1") == applying


def _applying(
    base: IntakeSession,
    *,
    mutation_id: str,
    idempotency_key: str,
    product_key: str = "camiseta-roja",
    revision_id: str = "rev-1",
    hero_version_id: str = "hero-1",
    apply_plan_sha256: str = _PLAN_SHA,
) -> IntakeSession:
    """把任意基础 Session 克隆为携带 Apply 计划检查点 + 恢复身份的 APPLYING 会话
    （version+1）。默认计划身份与 ``test_full_apply_lifecycle_roundtrip`` 的
    ``begin_apply`` 固定值保持一致。"""
    proposal = _proposal()
    audit = AiRunAudit(
        run_id=proposal.ai_run_id,
        profile_summary=FULL_SUMMARY,
        status=AiRunAuditStatus.SUCCESS,
        started_at=_T1,
        finished_at=_T2,
        raw_text="model raw text",
    )
    return _clone(
        base,
        version=base.version + 1,
        status=IntakeSessionStatus.APPLYING,
        proposal=proposal,
        proposal_ai_run_audit=audit,
        mutation_id=mutation_id,
        apply_idempotency_key=idempotency_key,
        product_key=product_key,
        revision_id=revision_id,
        hero_version_id=hero_version_id,
        apply_plan_sha256=apply_plan_sha256,
    )


def test_mutation_id_uniqueness_tamper_fails_closed(repo, db_path) -> None:
    """唯一索引被破坏后读侧出现重复 mutation_id 行 → fail-closed（不静默选一行）。"""
    s0 = _draft(session_id="isn-0001")
    repo.create(s0)
    applying = _applying(s0, mutation_id="mut-1", idempotency_key="ik-1")
    repo.save(applying, expected_version=0)
    # 破坏部分唯一索引后手工插入第二行（同 mutation_id、不同 session）。
    conn = _raw(db_path)
    try:
        conn.execute("DROP INDEX uq_intake_sessions_mutation_id")
        other = _applying(_draft(session_id="isn-0002"), mutation_id="mut-1", idempotency_key="ik-1")
        conn.execute(
            "INSERT INTO intake_sessions (session_id, version, mutation_id,"
            " canonical_document) VALUES (?, ?, ?, ?)",
            (other.session_id, other.version, other.mutation_id, encode_session(other)),
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.get_by_mutation_id("mut-1")
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "corrupt_stored_record"}


# ---------------------------------------------------------------------------
# 损坏 / 篡改行 fail-closed
# ---------------------------------------------------------------------------


def _tampered_payloads() -> list[tuple[str, bytes]]:
    """返回 (case_id, tampered canonical_document) —— 全部基于合法文档的确定改写。"""
    base_doc = encode_session(_draft(input_text=_SECRET_MARKER))
    text = base_doc.decode("utf-8")
    applying_doc = encode_session(
        _applying(_draft(), mutation_id="mut-1", idempotency_key="ik-1")
    )
    applying_text = applying_doc.decode("utf-8")

    def replace(needle: str, replacement: str) -> bytes:
        assert needle in text, needle
        out = text.replace(needle, replacement)
        assert out != text
        return out.encode("utf-8")

    cases: list[tuple[str, bytes]] = [
        ("invalid_utf8", b"\xff\xfe" + base_doc),
        ("invalid_json", b'{"session_id": }'),
        ("not_object_top_level", b"[1,2,3]"),
        ("unknown_doc_type", replace('"doc_type":"intake_session"', '"doc_type":"other"')),
        ("duplicate_key", replace('"doc_type":"intake_session"', '"doc_type":"intake_session","doc_type":"intake_session"')),
        ("unknown_field", replace('"created_by":"user-42"', '"created_by":"user-42","zzz":1')),
        ("unknown_enum_status", replace('"status":"draft"', '"status":"warp"')),
        ("status_invariant_break", replace('"status":"draft"', '"status":"review"')),
        ("binary_float_version", replace('"version":0', '"version":0.5')),
        # canonical 文档以 ai_run_audit 开头（键排序）；只在文档首字符后插空白 → 非 canonical。
        ("non_canonical_whitespace", text.replace('{"', '{ "', 1).encode("utf-8")),
    ]
    # mutation 身份与列不一致（文档改写为另一 mutation，列保持 mut-1）。
    assert '"mutation_id":"mut-1"' in applying_text
    cases.append(
        (
            "document_mutation_mismatch",
            applying_text.replace('"mutation_id":"mut-1"', '"mutation_id":"mut-zzz"').encode("utf-8"),
        )
    )
    return cases


@pytest.mark.parametrize(
    ("case_id", "payload"),
    _tampered_payloads(),
    ids=[case_id for case_id, _ in _tampered_payloads()],
)
def test_corrupt_canonical_document_fails_closed(
    repo, db_path, case_id: str, payload: bytes
) -> None:
    del case_id  # 参数化可读 id
    session = _draft(input_text=_SECRET_MARKER)
    repo.create(session)
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE intake_sessions SET canonical_document = ? WHERE session_id = ?",
            (payload, session.session_id),
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.get(session.session_id)
    assert exc.value.code is ErrorCode.CONFIGURATION
    assert exc.value.details == {"reason": "corrupt_stored_record"}
    assert _SECRET_MARKER not in str(exc.value)
    assert _SECRET_MARKER not in repr(exc.value)
    assert _SECRET_MARKER not in json.dumps(dict(exc.value.details))


def test_column_document_identity_mismatch_fails_closed(repo, db_path) -> None:
    repo.create(_draft())
    # 篡改 canonical 文档内的 session_id（保持 canonical、与列不一致）。
    doc = _stored_bytes(db_path, "isn-0001")
    tampered = doc.replace(b'"session_id":"isn-0001"', b'"session_id":"isn-other"')
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE intake_sessions SET canonical_document = ? WHERE session_id = ?",
            (tampered, "isn-0001"),
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.get("isn-0001")
    assert exc.value.details == {"reason": "corrupt_stored_record"}


def test_column_document_version_mismatch_fails_closed(repo, db_path) -> None:
    repo.create(_draft())
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE intake_sessions SET version = 9 WHERE session_id = 'isn-0001'"
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.get("isn-0001")
    assert exc.value.details == {"reason": "corrupt_stored_record"}
    # 版本列被篡改为文本同样 fail-closed。
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE intake_sessions SET version = 0 WHERE session_id = 'isn-0001'"
        )
    finally:
        conn.close()
    repo.get("isn-0001")  # 恢复后正常读取


def test_column_document_mutation_mismatch_fails_closed(repo, db_path) -> None:
    s0 = _draft(session_id="isn-0001")
    repo.create(s0)
    applying = _applying(s0, mutation_id="mut-1", idempotency_key="ik-1")
    repo.save(applying, expected_version=0)
    # 列被改写为另一 mutation（文档仍为 mut-1）。
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE intake_sessions SET mutation_id = 'mut-other'"
            " WHERE session_id = 'isn-0001'"
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.get("isn-0001")
    assert exc.value.details == {"reason": "corrupt_stored_record"}
    # 列 mut-other 命中该行，但文档解码后 mutation 仍为 mut-1 → corrupt。
    with pytest.raises(ConfigurationError):
        repo.get_by_mutation_id("mut-other")


def test_corrupt_row_error_never_echoes_path_or_content(repo, db_path) -> None:
    session = _draft(input_text="texto-no-debe-filtrarse")
    repo.create(session)
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE intake_sessions SET canonical_document = 'not-json'"
            " WHERE session_id = 'isn-0001'"
        )
    finally:
        conn.close()
    with pytest.raises(ConfigurationError) as exc:
        repo.get("isn-0001")
    public = exc.value.to_public()
    blob = " ".join(
        [str(public), repr(public), json.dumps(dict(exc.value.details))]
    )
    assert db_path not in blob
    assert "texto-no-debe-filtrarse" not in blob
    assert "not-json" not in blob


# ---------------------------------------------------------------------------
# 环境 / 存储故障 fail-closed
# ---------------------------------------------------------------------------


def test_unmigrated_database_fails_closed_for_all_operations(db_path) -> None:
    database = SQLiteDatabase(db_path)  # 未 migrate()
    repo = SQLiteIntakeSessionRepository(database)
    with pytest.raises(ConfigurationError) as exc:
        repo.get("isn-0001")
    assert exc.value.details == {"reason": "schema_not_initialized"}
    with pytest.raises(ConfigurationError):
        repo.create(_draft())
    with pytest.raises(ConfigurationError):
        repo.save(_clone(_draft(), version=1), expected_version=0)
    with pytest.raises(ConfigurationError):
        repo.get_by_mutation_id("mut-1")
    # 公开错误不回显 'no such table' 等底层细节。
    assert "no such table" not in str(exc.value)
    assert db_path not in str(exc.value)


def test_storage_failure_is_safe_and_hides_path(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("COMMERCE_OPS_DATA_ROOT", str(tmp_path / "data-root"))
    monkeypatch.setenv("COMMERCE_OPS_SECRETS_ROOT", str(tmp_path / "secrets-root"))
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file", encoding="utf-8")
    bad_path = str(blocker / "nested" / "intake.db")  # 父路径是普通文件 → 无法打开
    database = SQLiteDatabase(bad_path)
    repo = SQLiteIntakeSessionRepository(database)
    with pytest.raises(CommerceOpsError) as exc:
        repo.get("isn-0001")
    public = exc.value.to_public()
    blob = " ".join([str(public), repr(public), json.dumps(dict(exc.value.details))])
    assert bad_path not in blob
    assert tmp_path.name not in blob


def test_concurrent_linear_cas_exactly_one_writer_wins(db_path) -> None:
    """两个线程以相同 expected_version 竞争 save → 恰好一个成功、另一个稳定冲突。"""
    database = SQLiteDatabase(db_path)
    assert database.migrate() == MIGRATION_VERSIONS
    repo_a = SQLiteIntakeSessionRepository(SQLiteDatabase(db_path))
    repo_b = SQLiteIntakeSessionRepository(SQLiteDatabase(db_path))
    v0 = _draft()
    repo_a.create(v0)
    candidate_a = _clone(v0, version=1, input_text="writer-a")
    candidate_b = _clone(v0, version=1, input_text="writer-b")
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def run(repo: SQLiteIntakeSessionRepository, candidate: IntakeSession) -> None:
        try:
            barrier.wait(timeout=10)
            repo.save(candidate, expected_version=0)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        threading.Thread(target=run, args=(repo_a, candidate_a)),
        threading.Thread(target=run, args=(repo_b, candidate_b)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert len(errors) == 1
    loser = errors[0]
    assert isinstance(loser, ConflictError)
    assert loser.details["reason"] == "version_mismatch"
    stored = repo_a.get("isn-0001")
    assert stored is not None
    assert stored.version == 1
    assert stored.input_text in {"writer-a", "writer-b"}
    assert _count(db_path) == 1
