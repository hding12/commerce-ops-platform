"""Independent, non-channel review notes for optional deferred Intake facts."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from commerce_ops.application.audit import AuditEvent, AuditResult
from commerce_ops.application.contracts import (
    Capability,
    ExecutionContext,
    InvalidArgumentError,
    InvalidStateError,
    NotFoundError,
    PermissionDeniedError,
    RevisionMetadataRepository,
    ensure_aware_datetime,
    utc_now,
)
from commerce_ops.application.intake.contracts import (
    EvidenceItem,
    IntakeSessionRepository,
    IntakeSessionStatus,
    ProposalField,
)
from commerce_ops.application.system.write_gate import MaintenanceWriteGate

__all__ = ["IntakeNotesService", "IntakeNotesStore"]

_OPERATION = "product.intake_note.edit"
_OBJECT_TYPE = "product.intake_deferred_note"
_REASON_PRODUCT_NOT_FOUND = "product_not_found"
_REASON_NOTE_NOT_FOUND = "deferred_note_not_found"
_REASON_INVALID = "invalid_request"
_REASON_CORRUPT_HISTORY = "deferred_history_invalid"
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_OPAQUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,255}$")
_FIELD_KEYS = frozenset({
    "field_key", "value_json", "original_ai_value_json", "label_zh",
    "explanation_zh", "confidence", "evidence", "warning_codes", "manually_edited",
})


@runtime_checkable
class IntakeNotesStore(Protocol):
    def list_reviews(self, product_key: str) -> dict[str, dict[str, Any]]: ...
    def update_review(self, **kwargs: Any) -> tuple[dict[str, object], bool]: ...


class IntakeNotesService:
    """Read immutable original defer history and manage separate internal notes."""

    __slots__ = ("_sessions", "_metadata", "_store", "_gate", "_lock", "_clock")

    def __init__(
        self,
        *,
        sessions: IntakeSessionRepository,
        metadata: RevisionMetadataRepository,
        store: IntakeNotesStore,
        write_lock: Any,
        write_gate: MaintenanceWriteGate,
        clock: Any = utc_now,
    ) -> None:
        if not isinstance(sessions, IntakeSessionRepository):
            raise InvalidArgumentError("sessions dependency is invalid", details={"field": "sessions", "reason": "dependency_invalid"})
        if not isinstance(metadata, RevisionMetadataRepository):
            raise InvalidArgumentError("metadata dependency is invalid", details={"field": "metadata", "reason": "dependency_invalid"})
        if not isinstance(store, IntakeNotesStore):
            raise InvalidArgumentError("store dependency is invalid", details={"field": "store", "reason": "dependency_invalid"})
        if write_lock is None or write_gate is None:
            raise InvalidArgumentError("write dependencies are invalid", details={"reason": "dependency_invalid"})
        if not callable(clock):
            raise InvalidArgumentError("clock dependency is invalid", details={"field": "clock", "reason": "dependency_invalid"})
        self._sessions = sessions
        self._metadata = metadata
        self._store = store
        self._gate = write_gate
        self._lock = write_lock
        self._clock = clock

    def list_notes(self, product_key: object, context: object) -> dict[str, object]:
        ctx = self._require_context(context, Capability.READ)
        key = _clean_opaque(product_key, field="product_key")
        sources = self._deferred_sources(key)
        stored = self._store.list_reviews(key)
        items: list[dict[str, object]] = []
        for source in sources:
            state = stored.get(source["note_id"])
            if state is None:
                state = {"version": 0, "review_note": None, "reviewer": None, "updated_at": None}
            version = state.get("version")
            if isinstance(version, bool) or not isinstance(version, int) or version < 0:
                raise _invalid_state(_REASON_CORRUPT_HISTORY)
            items.append({
                **source,
                "reviewed": version > 0,
                "review_note": state.get("review_note"),
                "version": version,
                "reviewer": state.get("reviewer"),
                "updated_at": state.get("updated_at"),
            })
        return {"product_key": key, "items": items}

    def update_note(
        self,
        *,
        product_key: object,
        note_id: object,
        expected_version: object,
        review_note: object,
        context: object,
    ) -> dict[str, object]:
        ctx = self._require_context(context, Capability.PRODUCT_WRITE)
        key = _clean_opaque(product_key, field="product_key")
        cleaned_note_id = _clean_note_id(note_id)
        expected = _clean_version(expected_version)
        note = _clean_review_note(review_note)
        idem_key = ctx.idempotency_key
        if not idem_key:
            raise InvalidArgumentError("an idempotency key is required", details={"field": "idempotency_key", "reason": "missing"})
        self._gate.require_write_allowed(ctx, _OPERATION)
        sources = self._deferred_sources(key)
        source = next((item for item in sources if item["note_id"] == cleaned_note_id), None)
        if source is None:
            raise NotFoundError("no deferred note found for the requested product", details={"field": "note_id", "reason": _REASON_NOTE_NOT_FOUND})
        fingerprint = _request_fingerprint({
            "actor": ctx.actor,
            "product_key": key,
            "note_id": cleaned_note_id,
            "expected_version": expected,
            "review_note": note,
        })
        now = ensure_aware_datetime(self._clock(), field="occurred_at")
        event = AuditEvent.from_context(
            ctx,
            event_id=_event_id(ctx.actor, idem_key),
            action=_OPERATION,
            object_type=_OBJECT_TYPE,
            object_id=cleaned_note_id,
            result=AuditResult.SUCCESS,
            change_summary={"note_id": cleaned_note_id, "version": expected + 1},
            reason="deferred_fact_reviewed",
            occurred_at=now,
        )
        with self._lock:
            self._gate.require_write_allowed(ctx, _OPERATION)
            response, replayed = self._store.update_review(
                product_key=key,
                note_id=cleaned_note_id,
                expected_version=expected,
                review_note=note,
                actor=ctx.actor,
                operation=_OPERATION,
                idempotency_key=idem_key,
                fingerprint=fingerprint,
                event=event,
                occurred_at=now,
            )
        return {**response, "replayed": replayed}

    # Keep the composition-facing interface aligned with other product services.
    get = list_notes
    update = update_note

    def _deferred_sources(self, product_key: str) -> list[dict[str, Any]]:
        revisions = self._metadata.list_for_product(product_key)
        if not revisions:
            raise NotFoundError("product was not found", details={"field": "product_key", "reason": _REASON_PRODUCT_NOT_FOUND})
        if any(getattr(item, "product_key", None) != product_key for item in revisions):
            raise _invalid_state("revision_product_mismatch")
        first = min(revisions, key=lambda item: getattr(item, "revision_number", 0))
        mutation_id = getattr(first, "mutation_id", None)
        revision_id = getattr(first, "revision_id", None)
        if not isinstance(mutation_id, str) or not mutation_id or not isinstance(revision_id, str) or not revision_id:
            raise _invalid_state("initial_revision_identity_invalid")
        session = self._sessions.get_by_mutation_id(mutation_id)
        if session is None:
            return []
        if (
            session.status is not IntakeSessionStatus.APPLIED
            or session.product_key != product_key
            or session.revision_id != revision_id
            or session.mutation_id != mutation_id
            or session.proposal is None
        ):
            raise _invalid_state("initial_intake_session_mismatch")
        history_text = session.proposal.field_repair_history_json
        if history_text is None:
            return []
        try:
            history = json.loads(history_text)
        except (TypeError, ValueError) as exc:
            raise _invalid_state(_REASON_CORRUPT_HISTORY) from exc
        if not isinstance(history, dict) or set(history) != {"entries"} or not isinstance(history["entries"], list):
            raise _invalid_state(_REASON_CORRUPT_HISTORY)
        sources: list[dict[str, Any]] = []
        for index, entry in enumerate(history["entries"]):
            if not isinstance(entry, dict):
                raise _invalid_state(_REASON_CORRUPT_HISTORY)
            if entry.get("action") != "defer":
                continue
            sources.append(_source_item(index, entry))
        if len({source["note_id"] for source in sources}) != len(sources):
            raise _invalid_state(_REASON_CORRUPT_HISTORY)
        return sources

    @staticmethod
    def _require_context(context: object, capability: Capability) -> ExecutionContext:
        if not isinstance(context, ExecutionContext):
            raise InvalidArgumentError("context must be an ExecutionContext", details={"field": "context", "reason": _REASON_INVALID})
        if not context.has_capability(capability):
            raise PermissionDeniedError(
                "actor lacks the required capability",
                details={"capability": capability.value, "reason": "insufficient_capability"},
            )
        return context


def _source_item(index: int, entry: dict[str, Any]) -> dict[str, Any]:
    original = entry.get("original_field")
    scope = entry.get("source_scope")
    if not isinstance(original, dict) or scope not in {"product", "style", "variant"}:
        raise _invalid_state(_REASON_CORRUPT_HISTORY)
    if set(original) != _FIELD_KEYS:
        raise _invalid_state(_REASON_CORRUPT_HISTORY)
    style_id = entry.get("source_style_id")
    variant_id = entry.get("source_variant_id")
    if style_id is not None and not _valid_optional_opaque(style_id):
        raise _invalid_state(_REASON_CORRUPT_HISTORY)
    if variant_id is not None and not _valid_optional_opaque(variant_id):
        raise _invalid_state(_REASON_CORRUPT_HISTORY)
    if scope == "style" and style_id is None:
        raise _invalid_state(_REASON_CORRUPT_HISTORY)
    if scope == "variant" and variant_id is None:
        raise _invalid_state(_REASON_CORRUPT_HISTORY)
    if scope == "product" and (style_id is not None or variant_id is not None):
        raise _invalid_state(_REASON_CORRUPT_HISTORY)
    evidence = original.get("evidence", [])
    if not isinstance(evidence, list) or any(not isinstance(item, dict) for item in evidence):
        raise _invalid_state(_REASON_CORRUPT_HISTORY)
    if any(set(item) != {"evidence_type", "source_id", "summary_zh"} for item in evidence):
        raise _invalid_state(_REASON_CORRUPT_HISTORY)
    try:
        field = ProposalField(
            field_key=original["field_key"],
            value_json=original["value_json"],
            original_ai_value_json=original["original_ai_value_json"],
            label_zh=original["label_zh"],
            explanation_zh=original["explanation_zh"],
            confidence=original["confidence"],
            evidence=tuple(EvidenceItem(**item) for item in evidence),
            warning_codes=original["warning_codes"],
            manually_edited=original["manually_edited"],
        )
    except Exception as exc:
        raise _invalid_state(_REASON_CORRUPT_HISTORY) from exc
    safe_evidence = [
        {"evidence_type": item.evidence_type, "source_id": item.source_id, "summary_zh": item.summary_zh}
        for item in field.evidence
    ]
    safe_field = {
        "field_key": field.field_key,
        "value_json": field.value_json,
        "original_ai_value_json": field.original_ai_value_json,
        "label_zh": field.label_zh,
        "explanation_zh": field.explanation_zh,
        "confidence": field.confidence.value,
        "evidence": safe_evidence,
        "warning_codes": list(field.warning_codes),
        "manually_edited": field.manually_edited,
    }
    canonical_entry = json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(canonical_entry.encode("utf-8")).hexdigest()
    return {
        "note_id": f"defer-{index}-{digest}",
        "label": field.label_zh or field.field_key,
        "original_field": safe_field,
        "scope": scope,
        "style_id": style_id,
        "variant_id": variant_id,
        "evidence": safe_evidence,
    }


def _clean_opaque(value: object, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or _OPAQUE_RE.fullmatch(value.strip()) is None:
        raise InvalidArgumentError("invalid request identifier", details={"field": field, "reason": _REASON_INVALID})
    return value.strip()


def _clean_note_id(value: object) -> str:
    cleaned = _clean_opaque(value, field="note_id")
    if not cleaned.startswith("defer-"):
        raise InvalidArgumentError("invalid deferred note identifier", details={"field": "note_id", "reason": _REASON_INVALID})
    return cleaned


def _clean_version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise InvalidArgumentError("expected_version must be a non-negative integer", details={"field": "expected_version", "reason": "invalid_version"})
    return value


def _clean_review_note(value: object) -> str:
    if not isinstance(value, str):
        raise InvalidArgumentError("review_note must be a string", details={"field": "review_note", "reason": "invalid_type"})
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 4000 or _CONTROL_RE.search(cleaned) is not None:
        raise InvalidArgumentError("review_note is invalid", details={"field": "review_note", "reason": "invalid_text"})
    return cleaned


def _valid_optional_opaque(value: object) -> bool:
    return isinstance(value, str) and _OPAQUE_RE.fullmatch(value) is not None


def _request_fingerprint(value: object) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _event_id(actor: str, key: str) -> str:
    return "evt-" + hashlib.sha256(f"intake-note:{actor}\0{key}".encode("utf-8")).hexdigest()


def _invalid_state(reason: str) -> InvalidStateError:
    return InvalidStateError("deferred Intake history is unavailable", details={"reason": reason})
