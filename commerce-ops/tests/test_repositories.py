"""Repository Port 合同测试（S1-01：只有 Protocol/DTO，无实现）。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from commerce_ops.application.contracts import (
    MutationJournalRecord,
    MutationJournalRepository,
    MutationStatus,
    RevisionMetadata,
    RevisionMetadataRepository,
)
from commerce_ops.application.contracts.mutations import MutationStatus as _MutationStatus
from commerce_ops.application.contracts.revisions import RevisionMetadata as _RevisionMetadata


class _FakeMutationJournalRepository:
    """仅用于 isinstance 结构性检查的最小桩；不含任何存储语义。"""

    def create(self, record: MutationJournalRecord) -> MutationJournalRecord: ...
    def get(self, mutation_id: str) -> MutationJournalRecord | None: ...
    def get_by_idempotency_key(self, idempotency_key: str) -> MutationJournalRecord | None: ...
    def list_pending(self) -> Sequence[MutationJournalRecord]: ...
    def mark_completed(self, mutation_id: str, *, completed_at: datetime) -> MutationJournalRecord: ...
    def mark_needs_review(self, mutation_id: str, *, reason: str, at: datetime) -> MutationJournalRecord: ...


class _FakeRevisionMetadataRepository:
    """仅用于 isinstance 结构性检查的最小桩；不含任何存储语义。"""

    def create(self, metadata: RevisionMetadata) -> None: ...
    def get(self, revision_id: str) -> RevisionMetadata | None: ...
    def latest(self, product_key: str) -> RevisionMetadata | None: ...
    def list_for_product(
        self, product_key: str, *, limit: int | None = None
    ) -> Sequence[RevisionMetadata]: ...


def test_journal_repository_protocol_method_surface_is_frozen() -> None:
    expected = {
        "create",
        "get",
        "get_by_idempotency_key",
        "list_pending",
        "mark_completed",
        "mark_needs_review",
    }
    assert set(MutationJournalRepository.__protocol_attrs__) >= expected


def test_revision_repository_protocol_method_surface_is_frozen() -> None:
    expected = {"create", "get", "latest", "list_for_product"}
    assert set(RevisionMetadataRepository.__protocol_attrs__) >= expected


def test_stub_is_recognized_as_protocol_implementation() -> None:
    assert isinstance(_FakeMutationJournalRepository(), MutationJournalRepository)
    assert isinstance(_FakeRevisionMetadataRepository(), RevisionMetadataRepository)


def test_protocols_reference_frozen_dto_types() -> None:
    from typing import get_type_hints

    hints = get_type_hints(MutationJournalRepository.create)
    assert hints["record"] is MutationJournalRecord
    assert hints["return"] is MutationJournalRecord
    status_hints = MutationStatus.__members__
    assert set(status_hints) == {"PENDING", "COMPLETED", "NEEDS_REVIEW", "ABORTED"}
    revision_hints = get_type_hints(RevisionMetadataRepository.create)
    assert revision_hints["metadata"] is RevisionMetadata
    assert _MutationStatus is MutationStatus
    assert _RevisionMetadata is RevisionMetadata


def test_revision_protocol_documentation_declares_ordering_and_errors() -> None:
    assert "revision_number" in (RevisionMetadataRepository.list_for_product.__doc__ or "")
    assert "ConflictError" in (RevisionMetadataRepository.create.__doc__ or "")
