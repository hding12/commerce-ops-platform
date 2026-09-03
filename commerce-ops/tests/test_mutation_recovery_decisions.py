"""S1-04A 确定性恢复决策测试（RecoveryFacts / RecoveryAction / decide_recovery）。

覆盖：RecoveryAction 冻结枚举；RecoveryFacts 只收已校验持久证据 DTO（journal /
intent / staged / authority / metadata；拒绝路径 / Repository / 任意对象）；
decide_recovery 无 IO 纯函数的前提（journal 缺失抛错、非 pending 抛错）；参数化
真值表覆盖 intent / staged / authority / metadata 的存在、缺失、mutation /
operation / idempotency / 身份 / 哈希冲突与重复恢复确定性。

本测试只用内存对象，不读取或写入任何正式 data root、workspace、state、secrets
或媒体文件；不执行任何 IO。
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import FrozenInstanceError

import pytest

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    MutationJournalRecord,
    MutationStatus,
    RevisionMetadata,
    RevisionSnapshot,
    Source,
    StagedRevisionArtifact,
)
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError
from commerce_ops.application.mutation import (
    MutationIntent,
    RecoveryAction,
    RecoveryDecision,
    RecoveryFacts,
    build_completion_audit_event,
    decide_recovery,
)

_REASON_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

# decide_recovery 唯一可能返回的稳定 reason code（追加须 Codex 审核）。
_STABLE_REASONS = frozenset(
    {
        # resume_commit / mark_completed
        "ready_to_commit",
        "metadata_pending",
        "audit_pending",
        "durable_complete",
        # mark_needs_review
        "intent_missing",
        "missing_payload_ref",
        "mutation_mismatch",
        "operation_mismatch",
        "idempotency_mismatch",
        "staged_missing",
        "payload_ref_mismatch",
        "staged_identity_mismatch",
        "staged_hash_conflict",
        "authority_identity_mismatch",
        "metadata_identity_mismatch",
        "authority_hash_conflict",
        "metadata_hash_conflict",
        "metadata_mutation_mismatch",
        "metadata_revision_mismatch",
        "metadata_parent_mismatch",
        "metadata_actor_mismatch",
        "metadata_reason_mismatch",
        "metadata_restore_mismatch",
        "metadata_created_at_mismatch",
        "authority_missing",
        "audit_without_authority",
        "audit_without_metadata",
        "audit_event_id_mismatch",
        "audit_identity_mismatch",
        "audit_source_mismatch",
        "audit_action_mismatch",
        "audit_object_mismatch",
        "audit_result_mismatch",
        "audit_time_mismatch",
        "audit_summary_mismatch",
    }
)


def _fixed_time(seconds: int = 0) -> dt.datetime:
    base = dt.datetime(2026, 1, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    return base + dt.timedelta(seconds=seconds)


def _product_doc(product_key: str = "cal-0001", title: str = "Calcetines algodón") -> bytes:
    return json.dumps(
        {"product_key": product_key, "title": title, "price": 5990},
        ensure_ascii=False,
    ).encode("utf-8")


_MANIFEST_DOC = json.dumps({"schema_version": 1, "media": []}).encode("utf-8")


def _snapshot(
    product_key: str = "cal-0001",
    revision_id: str = "rev-0002",
    title: str = "Calcetines algodón",
) -> RevisionSnapshot:
    return RevisionSnapshot(
        product_key=product_key,
        revision_id=revision_id,
        product_json=_product_doc(product_key, title),
        media_manifest_json=_MANIFEST_DOC,
    )


def _context(idempotency_key: str = "idem-0001") -> ExecutionContext:
    return ExecutionContext(
        actor="alice",
        source=Source.WEB,
        capabilities=[Capability.READ, Capability.PRODUCT_WRITE],
        request_id="req-0001",
        idempotency_key=idempotency_key,
    )


def _artifact(
    payload_ref: str = "stage-0001",
    product_key: str = "cal-0001",
    revision_id: str = "rev-0002",
    product_sha256: str | None = None,
    media_manifest_sha256: str | None = None,
) -> StagedRevisionArtifact:
    source = _snapshot(product_key=product_key, revision_id=revision_id)
    return StagedRevisionArtifact(
        payload_ref=payload_ref,
        product_key=product_key,
        revision_id=revision_id,
        product_sha256=product_sha256 if product_sha256 is not None else source.product_sha256,
        media_manifest_sha256=(
            media_manifest_sha256
            if media_manifest_sha256 is not None
            else source.media_manifest_sha256
        ),
    )


def _journal(**overrides: object) -> MutationJournalRecord:
    defaults: dict[str, object] = {
        "mutation_id": "mut-0001",
        "operation": "product.apply",
        "status": MutationStatus.PENDING,
        "idempotency_key": "idem-0001",
        "payload_ref": "stage-0001",
        "created_at": _fixed_time(),
        "updated_at": _fixed_time(),
    }
    defaults.update(overrides)
    return MutationJournalRecord(**defaults)  # type: ignore[arg-type]


def _intent(**overrides: object) -> MutationIntent:
    source = _snapshot()
    defaults: dict[str, object] = {
        "mutation_id": "mut-0001",
        "operation": "product.apply",
        "context": _context(),
        "product_key": "cal-0001",
        "revision_id": "rev-0002",
        "revision_number": 2,
        "parent_revision_id": "rev-0001",
        "product_sha256": source.product_sha256,
        "media_manifest_sha256": source.media_manifest_sha256,
        "change_reason": "actualizar precio",
        "restored_from_revision_id": None,
    }
    defaults.update(overrides)
    return MutationIntent(**defaults)  # type: ignore[arg-type]


def _metadata(staged: StagedRevisionArtifact, **overrides: object) -> RevisionMetadata:
    defaults: dict[str, object] = {
        "revision_id": staged.revision_id,
        "product_key": staged.product_key,
        "revision_number": 2,
        "parent_revision_id": "rev-0001",
        "product_sha256": staged.product_sha256,
        "media_manifest_sha256": staged.media_manifest_sha256,
        "mutation_id": "mut-0001",
        "changed_by": "alice",
        "change_reason": "actualizar precio",
        "restored_from_revision_id": None,
        "created_at": _fixed_time(),
    }
    defaults.update(overrides)
    return RevisionMetadata(**defaults)  # type: ignore[arg-type]


def _facts(
    journal: MutationJournalRecord | None = None,
    intent: MutationIntent | None = None,
    staged: StagedRevisionArtifact | None = None,
    authority: RevisionSnapshot | None = None,
    metadata: RevisionMetadata | None = None,
    audit: AuditEvent | None = None,
) -> RecoveryFacts:
    return RecoveryFacts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=authority,
        metadata=metadata,
        audit=audit,
    )


# 一致证据组合（journal ↔ intent ↔ staged ↔ authority/metadata 全一致）
def _journal_intent_staged() -> tuple[MutationJournalRecord, MutationIntent, StagedRevisionArtifact]:
    return _journal(), _intent(), _artifact()


def _decision(action: RecoveryAction, reason_code: str) -> RecoveryDecision:
    return RecoveryDecision(action=action, reason_code=reason_code)


# ---------------------------------------------------------------------------
# RecoveryAction / RecoveryDecision / RecoveryFacts 基础
# ---------------------------------------------------------------------------


def test_recovery_action_values_are_frozen() -> None:
    assert {action.value for action in RecoveryAction} == {
        "resume_commit",
        "mark_completed",
        "mark_needs_review",
    }


def test_recovery_decision_is_frozen_and_validates_fields() -> None:
    decision = RecoveryDecision(action=RecoveryAction.RESUME_COMMIT, reason_code="ready_to_commit")
    assert decision.action is RecoveryAction.RESUME_COMMIT
    assert decision.reason_code == "ready_to_commit"
    with pytest.raises(FrozenInstanceError):
        decision.action = RecoveryAction.MARK_COMPLETED  # type: ignore[misc]
    with pytest.raises(InvalidArgumentError):
        RecoveryDecision(action="resume_commit", reason_code="ready_to_commit")  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        RecoveryDecision(action=RecoveryAction.RESUME_COMMIT, reason_code="Bad Reason!")
    with pytest.raises(InvalidArgumentError):
        RecoveryDecision(action=RecoveryAction.RESUME_COMMIT, reason_code="")


def test_recovery_facts_accepts_validated_dtos_or_none() -> None:
    facts = _facts(
        journal=_journal(),
        intent=_intent(),
        staged=_artifact(),
        authority=_snapshot(),
        metadata=_metadata(_artifact()),
    )
    assert facts.journal is not None
    assert facts.intent is not None
    assert facts.staged is not None
    assert facts.authority is not None
    assert facts.metadata is not None


def test_recovery_facts_rejects_paths_and_arbitrary_objects() -> None:
    from pathlib import Path

    with pytest.raises(InvalidArgumentError) as exc_info:
        RecoveryFacts(journal=Path("/tmp/journal"))  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "journal", "reason": "invalid_type"}
    with pytest.raises(InvalidArgumentError):
        RecoveryFacts(intent=Path("/tmp/intent"))  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        RecoveryFacts(intent={"mutation_id": "m"})  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        RecoveryFacts(staged=object())  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        RecoveryFacts(authority={"product_key": "x"})  # type: ignore[arg-type]
    with pytest.raises(InvalidArgumentError):
        RecoveryFacts(metadata="meta")  # type: ignore[arg-type]


def test_recovery_facts_repr_does_not_leak_authority_content() -> None:
    marker = "LEAKMARK-9b1e77"
    facts = _facts(
        journal=_journal(),
        intent=_intent(),
        staged=_artifact(),
        authority=_snapshot(title=marker),
        metadata=_metadata(_artifact()),
    )
    text = repr(facts)
    assert marker not in text
    assert "RecoveryFacts(" in text
    assert "intent=<MutationIntent>" in text


# ---------------------------------------------------------------------------
# decide_recovery：前提（journal 缺失 / 非 pending）
# ---------------------------------------------------------------------------


def test_decide_requires_journal_evidence() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        decide_recovery(_facts(journal=None, intent=_intent(), staged=_artifact()))
    assert exc_info.value.details == {"field": "journal", "reason": "missing"}


@pytest.mark.parametrize("status", [MutationStatus.COMPLETED, MutationStatus.NEEDS_REVIEW])
def test_decide_rejects_non_pending_journal(status: MutationStatus) -> None:
    journal = _journal()
    if status is MutationStatus.COMPLETED:
        journal = journal.mark_completed(completed_at=_fixed_time(seconds=5))
    else:
        journal = journal.mark_needs_review(reason="previous review", at=_fixed_time(seconds=5))
    with pytest.raises(InvalidStateError) as exc_info:
        decide_recovery(_facts(journal=journal, intent=_intent(), staged=_artifact()))
    assert exc_info.value.details == {"field": "journal.status", "reason": "not_pending"}


# ---------------------------------------------------------------------------
# decide_recovery：参数化真值表
# ---------------------------------------------------------------------------


def _case_ready_to_commit() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(journal=journal, intent=intent, staged=staged)


def _case_metadata_pending() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(journal=journal, intent=intent, staged=staged, authority=_snapshot())


def _case_durable_complete() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged),
        audit=build_completion_audit_event(intent, journal),
    )


def _case_audit_pending() -> RecoveryFacts:
    """metadata 已一致但完成 Audit 缺失：只能 resume，不得 durable_complete。"""
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged),
    )


def _case_audit_without_authority() -> RecoveryFacts:
    """完成 Audit 出现在权威内容之前（早到）：冲突证据，需人工复核。"""
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        audit=build_completion_audit_event(intent, journal),
    )


def _case_audit_without_metadata() -> RecoveryFacts:
    """完成 Audit 出现在 Revision 元数据之前（早到）：冲突证据，需人工复核。"""
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        audit=build_completion_audit_event(intent, journal),
    )


def _case_audit_conflict(**audit_overrides: object) -> RecoveryFacts:
    """durable 形态 + 单个审计字段被篡改（其余证据全部一致）。"""
    journal, intent, staged = _journal_intent_staged()
    base = build_completion_audit_event(intent, journal)
    fields: dict[str, object] = {
        "event_id": base.event_id,
        "actor": base.actor,
        "source": base.source,
        "request_id": base.request_id,
        "triggered_by": base.triggered_by,
        "action": base.action,
        "object_type": base.object_type,
        "object_id": base.object_id,
        "result": base.result,
        "reason": base.reason,
        "change_summary": base.change_summary,
        "occurred_at": base.occurred_at,
    }
    fields.update(audit_overrides)
    tampered = AuditEvent(**fields)  # type: ignore[arg-type]
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged),
        audit=tampered,
    )


def _case_intent_missing() -> RecoveryFacts:
    journal, _intent_, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=None,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged),
    )


def _case_journal_without_payload_ref() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(journal=_journal(payload_ref=None), intent=intent, staged=staged)


def _case_staged_missing() -> RecoveryFacts:
    journal, intent, _staged = _journal_intent_staged()
    return _facts(journal=journal, intent=intent, staged=None)


def _case_staged_missing_but_durable() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=None,
        authority=_snapshot(),
        metadata=_metadata(staged),
    )


def _case_payload_ref_mismatch() -> RecoveryFacts:
    journal, intent, _staged = _journal_intent_staged()
    staged = _artifact(payload_ref="stage-9999")
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged),
    )


def _case_staged_identity_mismatch() -> RecoveryFacts:
    journal, intent, _staged = _journal_intent_staged()
    return _facts(journal=journal, intent=intent, staged=_artifact(revision_id="rev-9999"))


def _case_staged_hash_conflict() -> RecoveryFacts:
    journal, intent, _staged = _journal_intent_staged()
    return _facts(journal=journal, intent=intent, staged=_artifact(product_sha256="f" * 64))


def _case_mutation_mismatch() -> RecoveryFacts:
    journal, _intent_, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=_intent(mutation_id="mut-9999"),
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged),
    )


def _case_operation_mismatch() -> RecoveryFacts:
    journal, _intent_, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=_intent(operation="product.delete"),
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged),
    )


def _case_idempotency_mismatch() -> RecoveryFacts:
    journal, _intent_, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=_intent(context=_context(idempotency_key="idem-9999")),
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged),
    )


def _case_authority_identity_product_mismatch() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(product_key="cal-9999"),
        metadata=_metadata(staged),
    )


def _case_authority_identity_revision_mismatch() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(revision_id="rev-9999"),
        metadata=_metadata(staged),
    )


def _case_metadata_identity_mismatch() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged, revision_id="rev-8888"),
    )


def _case_authority_hash_conflict() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(title="Otra versión"),
        metadata=None,
    )


def _case_authority_hash_conflict_with_metadata() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(title="Otra versión"),
        metadata=_metadata(staged),
    )


def _case_metadata_hash_conflict() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged, product_sha256="f" * 64),
    )


def _case_metadata_mutation_mismatch() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged, mutation_id="mut-9999"),
    )


def _case_metadata_revision_mismatch() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged, revision_number=3),
    )


def _case_authority_missing_with_metadata() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=None,
        metadata=_metadata(staged),
    )


def _case_metadata_parent_mismatch() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged, parent_revision_id="rev-0000"),
    )


def _case_metadata_actor_mismatch() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged, changed_by="bob"),
    )


def _case_metadata_reason_mismatch() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged, change_reason="otro motivo"),
    )


def _case_metadata_restore_mismatch() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged, restored_from_revision_id="rev-0001"),
    )


def _case_metadata_created_at_mismatch() -> RecoveryFacts:
    journal, intent, staged = _journal_intent_staged()
    return _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged, created_at=_fixed_time(seconds=9)),
    )


_TRUTH_TABLE = [
    ("ready_to_commit", _case_ready_to_commit, RecoveryAction.RESUME_COMMIT, "ready_to_commit"),
    ("metadata_pending", _case_metadata_pending, RecoveryAction.RESUME_COMMIT, "metadata_pending"),
    ("durable_complete", _case_durable_complete, RecoveryAction.MARK_COMPLETED, "durable_complete"),
    (
        "intent_missing",
        _case_intent_missing,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "intent_missing",
    ),
    (
        "journal_without_payload_ref",
        _case_journal_without_payload_ref,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "missing_payload_ref",
    ),
    ("staged_missing", _case_staged_missing, RecoveryAction.MARK_NEEDS_REVIEW, "staged_missing"),
    (
        "staged_missing_but_durable_looking",
        _case_staged_missing_but_durable,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "staged_missing",
    ),
    (
        "payload_ref_mismatch",
        _case_payload_ref_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "payload_ref_mismatch",
    ),
    (
        "staged_identity_mismatch",
        _case_staged_identity_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "staged_identity_mismatch",
    ),
    (
        "staged_hash_conflict",
        _case_staged_hash_conflict,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "staged_hash_conflict",
    ),
    (
        "journal_intent_mutation_mismatch",
        _case_mutation_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "mutation_mismatch",
    ),
    (
        "journal_intent_operation_mismatch",
        _case_operation_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "operation_mismatch",
    ),
    (
        "journal_intent_idempotency_mismatch",
        _case_idempotency_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "idempotency_mismatch",
    ),
    (
        "authority_identity_product_mismatch",
        _case_authority_identity_product_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "authority_identity_mismatch",
    ),
    (
        "authority_identity_revision_mismatch",
        _case_authority_identity_revision_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "authority_identity_mismatch",
    ),
    (
        "metadata_identity_mismatch",
        _case_metadata_identity_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "metadata_identity_mismatch",
    ),
    (
        "authority_hash_conflict",
        _case_authority_hash_conflict,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "authority_hash_conflict",
    ),
    (
        "authority_hash_conflict_with_metadata",
        _case_authority_hash_conflict_with_metadata,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "authority_hash_conflict",
    ),
    (
        "metadata_hash_conflict",
        _case_metadata_hash_conflict,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "metadata_hash_conflict",
    ),
    (
        "metadata_mutation_mismatch",
        _case_metadata_mutation_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "metadata_mutation_mismatch",
    ),
    (
        "metadata_revision_mismatch",
        _case_metadata_revision_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "metadata_revision_mismatch",
    ),
    (
        "metadata_parent_mismatch",
        _case_metadata_parent_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "metadata_parent_mismatch",
    ),
    (
        "metadata_actor_mismatch",
        _case_metadata_actor_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "metadata_actor_mismatch",
    ),
    (
        "metadata_reason_mismatch",
        _case_metadata_reason_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "metadata_reason_mismatch",
    ),
    (
        "metadata_restore_mismatch",
        _case_metadata_restore_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "metadata_restore_mismatch",
    ),
    (
        "metadata_created_at_mismatch",
        _case_metadata_created_at_mismatch,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "metadata_created_at_mismatch",
    ),
    (
        "authority_missing_with_metadata",
        _case_authority_missing_with_metadata,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "authority_missing",
    ),
    (
        "audit_pending_metadata_durable",
        _case_audit_pending,
        RecoveryAction.RESUME_COMMIT,
        "audit_pending",
    ),
    (
        "audit_without_authority",
        _case_audit_without_authority,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "audit_without_authority",
    ),
    (
        "audit_without_metadata",
        _case_audit_without_metadata,
        RecoveryAction.MARK_NEEDS_REVIEW,
        "audit_without_metadata",
    ),
    (
        "audit_event_id_mismatch",
        lambda: _case_audit_conflict(event_id="evt-" + "a" * 64),
        RecoveryAction.MARK_NEEDS_REVIEW,
        "audit_event_id_mismatch",
    ),
    (
        "audit_actor_mismatch",
        lambda: _case_audit_conflict(actor="bob"),
        RecoveryAction.MARK_NEEDS_REVIEW,
        "audit_identity_mismatch",
    ),
    (
        "audit_request_id_mismatch",
        lambda: _case_audit_conflict(request_id="req-9999"),
        RecoveryAction.MARK_NEEDS_REVIEW,
        "audit_identity_mismatch",
    ),
    (
        "audit_source_mismatch",
        lambda: _case_audit_conflict(source=Source.CLI),
        RecoveryAction.MARK_NEEDS_REVIEW,
        "audit_source_mismatch",
    ),
    (
        "audit_action_mismatch",
        lambda: _case_audit_conflict(action="product.delete"),
        RecoveryAction.MARK_NEEDS_REVIEW,
        "audit_action_mismatch",
    ),
    (
        "audit_object_type_mismatch",
        lambda: _case_audit_conflict(object_type="variant"),
        RecoveryAction.MARK_NEEDS_REVIEW,
        "audit_object_mismatch",
    ),
    (
        "audit_object_id_mismatch",
        lambda: _case_audit_conflict(object_id="mut-9999"),
        RecoveryAction.MARK_NEEDS_REVIEW,
        "audit_object_mismatch",
    ),
    (
        "audit_result_mismatch",
        lambda: _case_audit_conflict(result=AuditResult.FAILURE, reason="fail"),
        RecoveryAction.MARK_NEEDS_REVIEW,
        "audit_result_mismatch",
    ),
    (
        "audit_time_mismatch",
        lambda: _case_audit_conflict(occurred_at=_fixed_time(seconds=99)),
        RecoveryAction.MARK_NEEDS_REVIEW,
        "audit_time_mismatch",
    ),
    (
        "audit_summary_mismatch",
        lambda: _case_audit_conflict(change_summary={"product_key": "cal-9999"}),
        RecoveryAction.MARK_NEEDS_REVIEW,
        "audit_summary_mismatch",
    ),
]


@pytest.mark.parametrize(
    ("label", "builder", "expected_action", "expected_reason"),
    _TRUTH_TABLE,
    ids=[row[0] for row in _TRUTH_TABLE],
)
def test_decide_recovery_truth_table(
    label: str,
    builder: object,
    expected_action: RecoveryAction,
    expected_reason: str,
) -> None:
    facts = builder()  # type: ignore[operator]
    decision = decide_recovery(facts)
    assert decision.action is expected_action
    assert decision.reason_code == expected_reason
    assert expected_reason in _STABLE_REASONS
    assert _REASON_RE.fullmatch(expected_reason) is not None


def test_recovery_reasons_are_stable_machine_tokens_across_table() -> None:
    for _label, builder, _action, _reason in _TRUTH_TABLE:
        decision = decide_recovery(builder())  # type: ignore[operator]
        assert _REASON_RE.fullmatch(decision.reason_code) is not None
        assert decision.reason_code in _STABLE_REASONS


# 任一 metadata 重建字段冲突都只能 mark_needs_review；完整一致才 durable_complete。
_METADATA_FIELD_CONFLICT_CASES = [
    ("parent", _case_metadata_parent_mismatch, "metadata_parent_mismatch"),
    ("actor", _case_metadata_actor_mismatch, "metadata_actor_mismatch"),
    ("reason", _case_metadata_reason_mismatch, "metadata_reason_mismatch"),
    ("restore", _case_metadata_restore_mismatch, "metadata_restore_mismatch"),
    ("created_at", _case_metadata_created_at_mismatch, "metadata_created_at_mismatch"),
    ("revision_number", _case_metadata_revision_mismatch, "metadata_revision_mismatch"),
    ("mutation", _case_metadata_mutation_mismatch, "metadata_mutation_mismatch"),
    ("hash", _case_metadata_hash_conflict, "metadata_hash_conflict"),
]


@pytest.mark.parametrize(
    ("field", "builder", "reason_code"),
    _METADATA_FIELD_CONFLICT_CASES,
    ids=[row[0] for row in _METADATA_FIELD_CONFLICT_CASES],
)
def test_any_single_metadata_field_conflict_only_mark_needs_review(
    field: str, builder: object, reason_code: str
) -> None:
    decision = decide_recovery(builder())  # type: ignore[operator]
    assert decision.action is RecoveryAction.MARK_NEEDS_REVIEW
    assert decision.reason_code == reason_code
    # 同形态下唯一区别是该字段值：翻转该字段后不再可能 durable_complete。
    assert decision != _decision(RecoveryAction.MARK_COMPLETED, "durable_complete")


def test_full_metadata_consistency_is_required_for_durable_complete() -> None:
    # 完全一致（含 parent/actor/reason/restore/created_at）→ durable_complete
    assert decide_recovery(_case_durable_complete()) == _decision(
        RecoveryAction.MARK_COMPLETED, "durable_complete"
    )


# ---------------------------------------------------------------------------
# decide_recovery：确定性 / 重复恢复
# ---------------------------------------------------------------------------


def test_decision_is_deterministic_and_pure() -> None:
    facts = _case_durable_complete()
    first = decide_recovery(facts)
    second = decide_recovery(facts)
    assert first == second
    assert first.action is RecoveryAction.MARK_COMPLETED
    assert first.reason_code == "durable_complete"
    # 相同证据的不同实例也得到相同决策
    journal, intent, staged = _journal_intent_staged()
    rebuilt = _facts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(_artifact()),
        audit=build_completion_audit_event(intent, journal),
    )
    assert decide_recovery(rebuilt) == first


def test_duplicate_recovery_on_pending_window_stays_deterministic() -> None:
    facts = _case_metadata_pending()
    first = decide_recovery(facts)
    second = decide_recovery(facts)
    assert first == second == _decision(RecoveryAction.RESUME_COMMIT, "metadata_pending")


def test_decide_returns_fresh_decision_objects_without_mutating_facts() -> None:
    facts = _case_durable_complete()
    before_journal = facts.journal
    decide_recovery(facts)
    assert facts.journal == before_journal
    assert facts.intent is not None
    assert facts.staged is not None and facts.authority is not None and facts.metadata is not None


def test_staged_or_metadata_only_evidence_never_resumes_without_intent() -> None:
    # staged-only（无 intent）
    staged_only = _facts(journal=_journal(), intent=None, staged=_artifact())
    assert decide_recovery(staged_only) == _decision(RecoveryAction.MARK_NEEDS_REVIEW, "intent_missing")
    # metadata-pending 形态（authority 已一致）但无 intent
    journal, _intent_, staged = _journal_intent_staged()
    no_intent = _facts(journal=journal, intent=None, staged=staged, authority=_snapshot())
    assert decide_recovery(no_intent) == _decision(RecoveryAction.MARK_NEEDS_REVIEW, "intent_missing")
