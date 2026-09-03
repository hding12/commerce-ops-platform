"""S1-04C0 完成态 Audit 审计证据桥测试（build_completion_audit_event）。

覆盖：纯函数确定性（同一 intent+journal 恒得同一事件、不读时钟、无 IO）；event_id
由 mutation_id 与固定 purpose 经 SHA-256 稳定派生且不直接拼接动态标识；身份/来源/
action/object/result/时间/摘要逐字段由持久 intent+journal 派生（actor/source/
request_id/triggered_by 来自 intent.context，action 等于 intent.operation，
object_type 固定 mutation，object_id 等于 mutation_id，occurred_at 固定等于
journal.created_at，result 固定 success）；worker 上下文身份形状；调用前提
（intent/journal 类型、journal 必须 pending、mutation/operation/idempotency 一致）
与稳定错误细节；事件 repr 不泄漏动态值；以及恢复决策集成 —— metadata 已存在但
完成 Audit 缺失绝不能 mark_completed，只能 resume_commit/audit_pending。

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
    RecoveryFacts,
    build_completion_audit_event,
    decide_recovery,
)

_EVENT_ID_RE = re.compile(r"^evt-[0-9a-f]{64}$")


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


def _context(
    idempotency_key: str = "idem-0001",
    actor: str = "alice",
    source: Source = Source.WEB,
    request_id: str | None = "req-0001",
    triggered_by: str | None = None,
) -> ExecutionContext:
    return ExecutionContext(
        actor=actor,
        source=source,
        capabilities=[Capability.READ, Capability.PRODUCT_WRITE],
        request_id=request_id,
        idempotency_key=idempotency_key,
        triggered_by=triggered_by,
    )


def _journal(**overrides: object) -> MutationJournalRecord:
    created_at = overrides.get("created_at", _fixed_time())
    defaults: dict[str, object] = {
        "mutation_id": "mut-0001",
        "operation": "product.apply",
        "status": MutationStatus.PENDING,
        "idempotency_key": "idem-0001",
        "payload_ref": "stage-0001",
        "created_at": created_at,
        "updated_at": overrides.get("updated_at", created_at),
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


def _artifact() -> StagedRevisionArtifact:
    source = _snapshot()
    return StagedRevisionArtifact(
        payload_ref="stage-0001",
        product_key="cal-0001",
        revision_id="rev-0002",
        product_sha256=source.product_sha256,
        media_manifest_sha256=source.media_manifest_sha256,
    )


def _metadata(staged: StagedRevisionArtifact, journal: MutationJournalRecord) -> RevisionMetadata:
    return RevisionMetadata(
        revision_id=staged.revision_id,
        product_key=staged.product_key,
        revision_number=2,
        parent_revision_id="rev-0001",
        product_sha256=staged.product_sha256,
        media_manifest_sha256=staged.media_manifest_sha256,
        mutation_id=journal.mutation_id,
        changed_by="alice",
        change_reason="actualizar precio",
        restored_from_revision_id=None,
        created_at=journal.created_at,
    )


def _durable_facts(*, audit: AuditEvent | None, mutation_id: str = "mut-0001") -> RecoveryFacts:
    """authority/metadata 已一致、mutation 关联成立的 durable 形态事实。"""
    journal, intent = _journal(mutation_id=mutation_id), _intent(mutation_id=mutation_id)
    staged = _artifact()
    return RecoveryFacts(
        journal=journal,
        intent=intent,
        staged=staged,
        authority=_snapshot(),
        metadata=_metadata(staged, journal),
        audit=audit,
    )


# ---------------------------------------------------------------------------
# 纯函数确定性 / 不读时钟 / 无 IO
# ---------------------------------------------------------------------------


def test_build_is_pure_deterministic_and_clock_free() -> None:
    journal = _journal(created_at=_fixed_time(seconds=77))
    intent = _intent()
    first = build_completion_audit_event(intent, journal)
    second = build_completion_audit_event(intent, journal)
    assert first == second
    assert first.occurred_at == _fixed_time(seconds=77)
    # 时间锚是 journal.created_at，而不是“当前时间”：构造与时间流逝无关。
    assert first.occurred_at < dt.datetime.now(dt.timezone.utc)
    # 相同内容的独立实例（同一 intent/journal 重建）也得到相同事件。
    rebuilt = build_completion_audit_event(_intent(), _journal(created_at=_fixed_time(seconds=77)))
    assert rebuilt == first


def test_build_never_touches_clock_even_for_past_journals() -> None:
    journal = _journal(created_at=_fixed_time(seconds=-3600 * 24 * 30))
    event = build_completion_audit_event(_intent(), journal)
    assert event.occurred_at == journal.created_at


def test_build_returns_fresh_immutable_event() -> None:
    event = build_completion_audit_event(_intent(), _journal())
    assert not hasattr(event, "__dict__")
    with pytest.raises(FrozenInstanceError):
        event.object_id = "mut-9999"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# event_id 确定性派生（不直接拼接动态标识）
# ---------------------------------------------------------------------------


def test_event_id_is_stable_sha256_derivation_from_mutation_and_purpose() -> None:
    event = build_completion_audit_event(_intent(), _journal())
    assert _EVENT_ID_RE.fullmatch(event.event_id) is not None
    # 同一 mutation 恒得同一 event_id
    assert build_completion_audit_event(_intent(), _journal()).event_id == event.event_id
    # 不同 mutation_id → 不同 event_id（SHA-256 摘要随输入雪崩）
    other = build_completion_audit_event(_intent(mutation_id="mut-0002"), _journal(mutation_id="mut-0002"))
    assert other.event_id != event.event_id


def test_event_id_does_not_concatenate_dynamic_identifier() -> None:
    event = build_completion_audit_event(_intent(), _journal())
    # 事件 ID 是摘要，不把 mutation_id 作为明文字符串拼进 ID。
    assert event.event_id != "evt-mut-0001"
    assert "mut-0001" not in event.event_id


def test_event_id_varies_only_with_mutation_identity_material() -> None:
    base = build_completion_audit_event(_intent(), _journal())
    # 相同 mutation_id（与 purpose 一起派生 event_id），其它字段变化不影响 event_id
    changed_reason = build_completion_audit_event(_intent(change_reason="otro"), _journal())
    assert changed_reason.event_id == base.event_id


def test_event_id_ascii_result_is_unchanged_by_utf8_derivation() -> None:
    """回归锁：UTF-8 派生对纯 ASCII mutation_id 与旧 ASCII 派生逐字节同构。

    旧实现对同一 ASCII mutation_id 派生的事件 ID 记录于 S1-04C0 首轮验收；UTF-8
    是 ASCII 的超集编码，纯 ASCII 输入下两者字节完全相同，因此既有 ASCII 事件
    ID 必须保持不变。
    """
    legacy = "evt-cf3e693daf83c1eda4a7bdcbeae1d9bdd1c9ac07cd9234d012275085cfa43b05"
    event = build_completion_audit_event(_intent(), _journal())
    assert event.event_id == legacy


def test_unicode_mutation_id_builds_without_bare_encoding_error() -> None:
    """非 ASCII（中文）mutation_id 合法；构造不得抛裸 UnicodeEncodeError。"""
    journal = _journal(mutation_id="突变-0001")
    intent = _intent(mutation_id="突变-0001")
    event = build_completion_audit_event(intent, journal)
    assert _EVENT_ID_RE.fullmatch(event.event_id) is not None
    assert event.object_id == "突变-0001"
    assert event.occurred_at == journal.created_at


def test_unicode_mutation_id_is_deterministic_across_rebuilds() -> None:
    journal = _journal(mutation_id="突变-0001")
    intent = _intent(mutation_id="突变-0001")
    first = build_completion_audit_event(intent, journal)
    rebuilt = build_completion_audit_event(_intent(mutation_id="突变-0001"), _journal(mutation_id="突变-0001"))
    assert rebuilt == first
    assert rebuilt.event_id == first.event_id


def test_unicode_mutation_ids_distinguish_different_identifiers() -> None:
    ids = ["突变-0001", "突变-0002", "Ümlaut-0001", "mutation-变动"]
    event_ids = [
        build_completion_audit_event(
            _intent(mutation_id=mid), _journal(mutation_id=mid)
        ).event_id
        for mid in ids
    ]
    assert len(set(event_ids)) == len(ids)
    # 与 ASCII 同形 ID 也互不相同（不同 ID 恒得不同摘要）
    ascii_id = build_completion_audit_event(_intent(), _journal()).event_id
    assert ascii_id not in event_ids


# ---------------------------------------------------------------------------
# 字段派生：身份 / 来源 / action / object / result / 时间 / 摘要
# ---------------------------------------------------------------------------


def test_fields_derive_from_intent_and_journal() -> None:
    journal = _journal()
    intent = _intent()
    event = build_completion_audit_event(intent, journal)
    assert event.actor == intent.context.actor == "alice"
    assert event.source is intent.context.source is Source.WEB
    assert event.request_id == intent.context.request_id == "req-0001"
    assert event.triggered_by == intent.context.triggered_by is None
    assert event.action == intent.operation == journal.operation == "product.apply"
    assert event.object_type == "mutation"
    assert event.object_id == intent.mutation_id == journal.mutation_id == "mut-0001"
    assert event.result is AuditResult.SUCCESS
    assert event.reason is None
    assert event.occurred_at == journal.created_at == _fixed_time()


def test_worker_context_identity_shape_is_preserved() -> None:
    intent = _intent(
        context=_context(
            actor="system:product.apply",
            source=Source.WORKER,
            request_id="req-worker-9",
            idempotency_key="idem-0001",
            triggered_by="bob",
        )
    )
    journal = _journal(idempotency_key="idem-0001")
    event = build_completion_audit_event(intent, journal)
    assert event.actor == "system:product.apply"
    assert event.source is Source.WORKER
    assert event.request_id == "req-worker-9"
    assert event.triggered_by == "bob"


def test_change_summary_is_deterministic_non_sensitive_identity() -> None:
    intent = _intent()
    journal = _journal()
    event = build_completion_audit_event(intent, journal)
    assert event.change_summary == {
        "product_key": "cal-0001",
        "revision_id": "rev-0002",
        "revision_number": 2,
        "parent_revision_id": "rev-0001",
        "product_sha256": intent.product_sha256,
        "media_manifest_sha256": intent.media_manifest_sha256,
        "restored_from_revision_id": None,
    }
    # 摘要只含身份/哈希标量，不含内容字节、路径、token 或自由文本
    for forbidden in ("Calcetines", "stage-", "req-", "alice", "idem-", "actualizar"):
        assert forbidden not in repr(event.change_summary)


def test_event_repr_does_not_leak_dynamic_values() -> None:
    event = build_completion_audit_event(_intent(), _journal(created_at=_fixed_time(seconds=5)))
    text = repr(event)
    assert text == "AuditEvent(<redacted>)"
    for dynamic in (
        "mut-0001",
        "cal-0001",
        "rev-0002",
        "alice",
        "req-0001",
        "product.apply",
        "2026-01-01",
        "evt-",
        "success",
    ):
        assert dynamic not in text


# ---------------------------------------------------------------------------
# 调用前提与稳定错误细节
# ---------------------------------------------------------------------------


def test_build_rejects_non_intent_and_non_journal() -> None:
    journal = _journal()
    with pytest.raises(InvalidArgumentError) as exc_info:
        build_completion_audit_event("mut-0001", journal)  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "intent", "reason": "invalid_type"}
    with pytest.raises(InvalidArgumentError) as exc_info:
        build_completion_audit_event(_intent(), {"mutation_id": "mut-0001"})  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "journal", "reason": "invalid_type"}


@pytest.mark.parametrize("status", [MutationStatus.COMPLETED, MutationStatus.NEEDS_REVIEW])
def test_build_rejects_non_pending_journal(status: MutationStatus) -> None:
    journal = _journal()
    if status is MutationStatus.COMPLETED:
        journal = journal.mark_completed(completed_at=_fixed_time(seconds=9))
    else:
        journal = journal.mark_needs_review(reason="review", at=_fixed_time(seconds=9))
    with pytest.raises(InvalidStateError) as exc_info:
        build_completion_audit_event(_intent(), journal)
    assert exc_info.value.details == {"field": "journal.status", "reason": "not_pending"}


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"mutation_id": "mut-9999"}, "mutation_id"),
        ({"operation": "product.delete"}, "operation"),
        ({"idempotency_key": "idem-9999"}, "idempotency_key"),
    ],
)
def test_build_rejects_intent_journal_mismatch(overrides: dict[str, object], field: str) -> None:
    journal = _journal(**overrides)
    intent = _intent()
    with pytest.raises(InvalidArgumentError) as exc_info:
        build_completion_audit_event(intent, journal)
    assert exc_info.value.details == {"field": field, "reason": "mismatch"}


# ---------------------------------------------------------------------------
# RecoveryFacts 集成：audit 证据 + metadata 已存在但 audit 缺失
# ---------------------------------------------------------------------------


def test_recovery_facts_accepts_audit_event_and_repr_shows_existence_only() -> None:
    audit = build_completion_audit_event(_intent(), _journal())
    facts = _durable_facts(audit=audit)
    assert facts.audit is audit
    text = repr(facts)
    assert "audit=<AuditEvent>" in text
    # repr 不泄漏事件内容/身份
    for forbidden in ("mut-0001", "alice", "cal-0001", "req-0001", "success", "evt-"):
        assert forbidden not in text


def test_recovery_facts_rejects_arbitrary_audit_objects() -> None:
    with pytest.raises(InvalidArgumentError) as exc_info:
        RecoveryFacts(audit={"event_id": "evt-1"})  # type: ignore[arg-type]
    assert exc_info.value.details == {"field": "audit", "reason": "invalid_type"}


def test_metadata_present_without_audit_cannot_mark_completed() -> None:
    """S1-04C0 核心不变量：metadata 已存在但完成 Audit 缺失只能 resume，绝不 complete。"""
    decision = decide_recovery(_durable_facts(audit=None))
    assert decision.action is RecoveryAction.RESUME_COMMIT
    assert decision.reason_code == "audit_pending"


def test_metadata_and_audit_consistent_marks_completed() -> None:
    decision = decide_recovery(
        _durable_facts(audit=build_completion_audit_event(_intent(), _journal()))
    )
    assert decision.action is RecoveryAction.MARK_COMPLETED
    assert decision.reason_code == "durable_complete"


def test_unicode_mutation_id_recovery_matches_with_audit() -> None:
    """非 ASCII mutation_id 的恢复真值：一致审计 → durable_complete。"""
    journal = _journal(mutation_id="突变-0001")
    intent = _intent(mutation_id="突变-0001")
    audit = build_completion_audit_event(intent, journal)
    facts = _durable_facts(audit=audit, mutation_id="突变-0001")
    decision = decide_recovery(facts)
    assert decision.action is RecoveryAction.MARK_COMPLETED
    assert decision.reason_code == "durable_complete"


def test_unicode_mutation_id_metadata_without_audit_cannot_complete() -> None:
    facts = _durable_facts(audit=None, mutation_id="突变-0001")
    decision = decide_recovery(facts)
    assert decision.action is RecoveryAction.RESUME_COMMIT
    assert decision.reason_code == "audit_pending"


def test_unicode_mutation_id_foreign_audit_is_reviewed() -> None:
    """用其它 mutation 的审计冒充非 ASCII mutation 的完成证据 → needs_review。"""
    journal = _journal(mutation_id="突变-0001")
    foreign = build_completion_audit_event(
        _intent(mutation_id="突变-0002"), _journal(mutation_id="突变-0002")
    )
    facts = _durable_facts(audit=foreign, mutation_id="突变-0001")
    decision = decide_recovery(facts)
    assert decision.action is RecoveryAction.MARK_NEEDS_REVIEW
    assert decision.reason_code == "audit_event_id_mismatch"
