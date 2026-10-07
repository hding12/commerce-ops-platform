"""Composition for internal review notes on deferred Intake facts."""

from __future__ import annotations

from typing import Any

from commerce_ops.application.product.intake_notes import IntakeNotesService
from commerce_ops.infrastructure.sqlite.intake_notes import SQLiteIntakeNotesStore
from commerce_ops.infrastructure.sqlite.intake_repository import SQLiteIntakeSessionRepository


def build_intake_notes_service(runtime: Any) -> IntakeNotesService:
    """Bind note review to Runtime's shared database, lock and write gate."""
    return IntakeNotesService(
        sessions=SQLiteIntakeSessionRepository(runtime.database),
        metadata=runtime.revision_metadata_repository,
        store=SQLiteIntakeNotesStore(runtime.database, runtime.audit_repository),
        write_lock=runtime.lock,
        write_gate=runtime.maintenance_gate,
    )


__all__ = ["build_intake_notes_service"]
