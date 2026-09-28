"""受限 T1b：失败 Product Apply 返审的 SQLite/Files 失败闭环。"""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
import commerce_ops.infrastructure.intake.upload as upload_module

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, ConfigurationError, InvalidStateError, PermissionDeniedError
from commerce_ops.application.intake import (
    AiRunAudit, AiRunAuditStatus, DraftStyle, DraftVariant, IntakeSession,
    IntakeSessionStatus, ProposalDraft, create_intake_session,
)
from commerce_ops.application.intake.recovery_review import (
    IntakeFailedApplyReviewService, derive_recovery_session_id,
)
from commerce_ops.application.intake.review import _rebuild
from commerce_ops.application.intake.workflow_upload import UploadFileInput
from commerce_ops.application.product import (
    HeroVersionBinding, InitialHeroVersionIntent, SkuAllocationRequest,
    SkuGenerationBasis, SkuVariantRequest, encode_initial_hero_version_intent,
    encode_sku_allocation_request,
)
from commerce_ops.config import RuntimeConfig
from commerce_ops.infrastructure.intake import IntakeUploadAdapter
from commerce_ops.infrastructure.paths import DataPaths
from commerce_ops.infrastructure.files import RevisionFileRepository
from commerce_ops.infrastructure.audit import SQLiteAuditEventRepository
from commerce_ops.infrastructure.locking import GlobalWriteLock
from commerce_ops.infrastructure.sqlite import (
    SQLiteDatabase, SQLiteIntakeSessionRepository, SQLiteMutationUnitOfWork,
    SQLiteProductApplyIntentRepository,
)
from commerce_ops.infrastructure.sqlite.repositories import (
    SQLiteMutationJournalRepository, SQLiteRevisionMetadataRepository,
)
from commerce_ops.infrastructure.sqlite.intake_recovery import SQLiteIntakeRecoveryRepository
from test_product_apply_recovery import (
    _Stack as ApplyStack, _AllowGate as ApplyAllowGate, _QueueClock,
    _apply_request, _at, _core_product, _hero_intent, _sku_request,
    _sku_variant, _snapshot,
)


UTC = timezone.utc
T0 = datetime(2026, 9, 28, 10, 0, tzinfo=UTC)
T1 = datetime(2026, 9, 28, 10, 1, tzinfo=UTC)
MUTATION = "mut-failed-1"
PLAN_SHA = "a" * 64


def _png(color: tuple[int, int, int] = (120, 20, 20)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (1000, 1200), color).save(buf, "PNG")
    return buf.getvalue()


def _proposal() -> ProposalDraft:
    return ProposalDraft(
        ai_run_id="run-1", product_type_key="apparel", adapter_version="v1",
        product_key_candidate="camiseta-roja", name_es="Camiseta roja",
        styles=(DraftStyle(style_id="style-1", name_es="Camiseta", variants=(
            DraftVariant(variant_id="variant-1", review_name="Rojo"),
        )),), generated_at=T0,
    )


def _audit() -> AiRunAudit:
    return AiRunAudit(
        run_id="run-1",
        profile_summary=json.dumps({
            "profile_key": "intake_classify", "task_type": "classify",
            "provider_kind": "lm_studio", "base_url": "http://127.0.0.1:1234/v1",
            "model": "intake-model", "prompt_version": "v1",
            "schema_version": "v1", "capabilities": ["text", "vision"],
        }, sort_keys=True, separators=(",", ":")),
        status=AiRunAuditStatus.SUCCESS, started_at=T0, finished_at=T1,
    )


def _source(manifest: bytes) -> IntakeSession:
    return IntakeSession(
        session_id="source-1", created_by="operator-1", input_manifest_json=manifest,
        status=IntakeSessionStatus.APPLYING, version=1, proposal=_proposal(),
        proposal_ai_run_audit=_audit(), product_key="camiseta-roja",
        revision_id="revision-new-1", hero_version_id="hero-new-1",
        apply_plan_sha256=PLAN_SHA, mutation_id=MUTATION,
        apply_idempotency_key="idem-failed-1", created_at=T0, updated_at=T1,
    )


def _context(*, request_id: str = "request-1", idempotency_key: str = "idem-failed-1", capabilities: tuple[Capability, ...] = (Capability.PRODUCT_WRITE,)) -> ExecutionContext:
    return ExecutionContext(
        actor="operator-2", source=Source.WEB, capabilities=capabilities,
        request_id=request_id, idempotency_key=idempotency_key,
    )


class _Gate:
    def __init__(self, *, deny: bool = False) -> None:
        self.calls = 0
        self.deny = deny

    def require_write_allowed(self, context: ExecutionContext, operation: str) -> None:
        self.calls += 1
        assert operation == "intake.recovery_review"
        if self.deny:
            raise PermissionDeniedError("maintenance read-only", details={"reason": "maintenance_read_only"})


class _Lock:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False


def _filesystem(tmp_path):
    paths = DataPaths(RuntimeConfig(data_root=str(tmp_path / "data"), secrets_root=str(tmp_path / "secrets")))
    paths.initialize()
    return paths, IntakeUploadAdapter(paths=paths)


def _sku_json() -> str:
    basis = SkuGenerationBasis(style_key="default", color="rojo", size=None, style_code=None, color_code="ROJ", size_code=None)
    request = SkuAllocationRequest(
        product_id="product-1", product_key="camiseta-roja", product_type_key="apparel",
        category_code="AP", variants=(SkuVariantRequest(
            variant_id="variant-1", variant_key="ROJO", basis=basis, variant_legacy_key=False,
        ),), product_legacy_key=False,
    )
    return encode_sku_allocation_request(request)


def _hero_json() -> str:
    intent = InitialHeroVersionIntent(
        hero_version_id="hero-new-1", product_key="camiseta-roja", version_name="首版主图",
        bindings=(HeroVersionBinding(variant_id="variant-1", sha256="b" * 64),),
    )
    return encode_initial_hero_version_intent(intent)


def _persist_source(database: SQLiteDatabase, source: IntakeSession, *, omit_intent: bool = False) -> SQLiteIntakeSessionRepository:
    repo = SQLiteIntakeSessionRepository(database)
    draft = create_intake_session(
        session_id=source.session_id, created_by=source.created_by,
        input_manifest_json=source.input_manifest_json, at=T0,
    )
    repo.create(draft)
    repo.save(source, expected_version=0)
    if omit_intent:
        conn = database.connect()
        try:
            with database.transaction(conn):
                conn.execute(
                    "INSERT INTO mutation_journal (mutation_id, operation, status, idempotency_key, payload_ref, created_at, updated_at, completed_at, needs_review_reason) "
                    "VALUES (?, 'product.apply', 'needs_review', ?, NULL, ?, ?, NULL, ?)",
                    (MUTATION, source.apply_idempotency_key, T0.isoformat(), T1.isoformat(), "apply_failed"),
                )
        finally:
            conn.close()
    else:
        root = Path(database.path).parent / "apply-data"
        paths = DataPaths(RuntimeConfig(data_root=str(root), secrets_root=str(root.parent / "apply-secrets")))
        paths.initialize()
        stack = ApplyStack(
            Path(database.path).parent, paths, database,
            SQLiteMutationJournalRepository(database),
            SQLiteRevisionMetadataRepository(database),
            SQLiteAuditEventRepository(database),
            SQLiteMutationUnitOfWork(database),
            SQLiteProductApplyIntentRepository(database),
            RevisionFileRepository(paths),
            GlobalWriteLock(Path(database.path + ".lock")),
        )
        product = _core_product(product_key=source.product_key)
        first = _sku_variant(variant_id="v-1", variant_key="NEGRO-42")
        second = _sku_variant(variant_id="v-2", variant_key="NEGRO-40")
        request = _apply_request(
            mutation_id=MUTATION,
            context=_context(idempotency_key=source.apply_idempotency_key),
            snapshot=_snapshot(product_key=source.product_key, revision_id=source.revision_id),
            product=product,
            sku_request=_sku_request(
                product_key=source.product_key,
                product_id=f"pid-{source.product_key}",
                variants=[first, second],
            ),
            hero_intent=_hero_intent(
                hero_version_id=source.hero_version_id,
                product_key=source.product_key,
            ),
        )
        with pytest.raises(ConflictError) as failure:
            stack.product_apply_executor(_QueueClock(_at(10), _at(20))).execute(request)
        assert failure.value.details == {"reason": "duplicate_internal_sku"}
        stack.recovery(_QueueClock(_at(30), _at(31))).recover_one(MUTATION)
    return repo


def _service(database, sessions, upload, gate=None):
    return IntakeFailedApplyReviewService(
        sessions=sessions, commit=SQLiteIntakeRecoveryRepository(database), media=upload,
        maintenance_gate=gate or _Gate(), write_lock=_Lock(),
    )


def _db(tmp_path):
    database = SQLiteDatabase(str(tmp_path / "intake.sqlite3"))
    database.migrate()
    return database


def test_real_files_clone_is_exact_and_manifest_bound(tmp_path) -> None:
    paths, upload = _filesystem(tmp_path)
    prepared = upload.upload("source-1", (UploadFileInput(
        file_ref="hero", client_filename="hero.png", declared_mime="image/png", content=_png(),
    ),))
    child_id = derive_recovery_session_id("source-1", MUTATION)
    upload.clone_session_media("source-1", child_id, expected_manifest=prepared.manifest_json)
    assert open(os.path.join(paths.intake_session_root(child_id), "canonical.manifest.json"), "rb").read() == prepared.manifest_json
    upload.clone_session_media("source-1", child_id, expected_manifest=prepared.manifest_json)
    wrong = json.loads(prepared.manifest_json.decode("utf-8"))
    wrong["media"][0]["media_id"] = "different-media"
    with pytest.raises(InvalidStateError):
        upload.clone_session_media(
            "source-1", child_id,
            expected_manifest=(json.dumps(wrong, separators=(",", ":"))).encode(),
        )


def test_clone_rejects_source_symlink_and_occupied_target(tmp_path) -> None:
    paths, upload = _filesystem(tmp_path)
    prepared = upload.upload("source-1", (UploadFileInput(
        file_ref="hero", client_filename="hero.png", declared_mime="image/png", content=_png(),
    ),))
    document = json.loads(prepared.manifest_json.decode("utf-8"))
    relative = document["media"][0]["staging_relative_path"]
    source_file = os.path.join(paths.intake_session_root("source-1"), relative)
    real_file = source_file + ".real"
    os.rename(source_file, real_file)
    os.symlink(real_file, source_file)
    with pytest.raises(InvalidStateError):
        upload.clone_session_media(
            "source-1", derive_recovery_session_id("source-1", MUTATION),
            expected_manifest=prepared.manifest_json,
        )
    os.unlink(source_file)
    os.rename(real_file, source_file)
    target = paths.intake_session_root(derive_recovery_session_id("source-1", MUTATION))
    os.symlink(paths.intake_session_root("source-1"), target)
    with pytest.raises(ConflictError):
        upload.clone_session_media(
            "source-1", derive_recovery_session_id("source-1", MUTATION),
            expected_manifest=prepared.manifest_json,
        )


def test_clone_rejects_frozen_manifest_hash_drift_without_target(tmp_path) -> None:
    paths, upload = _filesystem(tmp_path)
    prepared = upload.upload("source-1", (UploadFileInput(
        file_ref="hero", client_filename="hero.png", declared_mime="image/png", content=_png(),
    ),))
    document = json.loads(prepared.manifest_json.decode("utf-8"))
    source_file = os.path.join(paths.intake_session_root("source-1"), document["media"][0]["staging_relative_path"])
    Path(source_file).write_bytes(b"hash drift")
    child_id = derive_recovery_session_id("source-1", MUTATION)
    with pytest.raises(InvalidStateError) as exc:
        upload.clone_session_media("source-1", child_id, expected_manifest=prepared.manifest_json)
    assert exc.value.details == {"reason": "intake_media_hash_mismatch"}
    assert not os.path.exists(paths.intake_session_root(child_id))


@pytest.mark.parametrize("fail_at", (2, 3), ids=("second-media", "manifest"))
def test_clone_write_failure_leaves_no_target_and_retry_is_exact(tmp_path, monkeypatch, fail_at) -> None:
    paths, upload = _filesystem(tmp_path)
    prepared = upload.upload("source-1", (
        UploadFileInput(file_ref="hero", client_filename="hero.png", declared_mime="image/png", content=_png()),
        UploadFileInput(file_ref="detail", client_filename="detail.png", declared_mime="image/png", content=_png((20, 120, 20))),
    ))
    document = json.loads(prepared.manifest_json.decode("utf-8"))
    source_root = Path(paths.intake_session_root("source-1"))
    source_bytes = {
        entry["staging_relative_path"]: (source_root / entry["staging_relative_path"]).read_bytes()
        for entry in document["media"]
    }
    child_id = derive_recovery_session_id("source-1", MUTATION)
    real_write = upload_module._write_new_file
    calls = 0

    def fail_once(path: str, content: bytes) -> None:
        nonlocal calls
        calls += 1
        if calls == fail_at:
            raise upload_module.IntakeStagingError(
                "injected clone write failure", details={"reason": "storage_failure"}
            )
        real_write(path, content)

    monkeypatch.setattr(upload_module, "_write_new_file", fail_once)
    with pytest.raises(upload_module.IntakeStagingError):
        upload.clone_session_media("source-1", child_id, expected_manifest=prepared.manifest_json)
    assert not os.path.exists(paths.intake_session_root(child_id))
    assert not any(item.name.startswith(f".{child_id}.clone-") for item in source_root.parent.iterdir())
    assert {
        relative: (source_root / relative).read_bytes() for relative in source_bytes
    } == source_bytes
    monkeypatch.setattr(upload_module, "_write_new_file", real_write)
    upload.clone_session_media("source-1", child_id, expected_manifest=prepared.manifest_json)
    target_root = Path(paths.intake_session_root(child_id))
    assert {
        relative: (target_root / relative).read_bytes() for relative in source_bytes
    } == source_bytes


def test_clone_lock_symlink_is_rejected_without_modifying_target(tmp_path) -> None:
    paths, upload = _filesystem(tmp_path)
    prepared = upload.upload("source-1", (UploadFileInput(
        file_ref="hero", client_filename="hero.png", declared_mime="image/png", content=_png(),
    ),))
    child_id = derive_recovery_session_id("source-1", MUTATION)
    lock_path = Path(paths.intake_session_root("source-1")).parent / f".{child_id}.clone.lock"
    pointed_file = tmp_path / "lock-sentinel"
    pointed_file.write_bytes(b"must survive")
    lock_path.symlink_to(pointed_file)
    with pytest.raises(upload_module.IntakeStagingError) as exc:
        upload.clone_session_media("source-1", child_id, expected_manifest=prepared.manifest_json)
    assert exc.value.details == {"reason": "storage_failure"}
    assert lock_path.is_symlink()
    assert pointed_file.read_bytes() == b"must survive"
    assert not os.path.exists(paths.intake_session_root(child_id))


def test_service_is_atomic_and_replay_ignores_at_request_and_child_payload(tmp_path) -> None:
    database = _db(tmp_path)
    _paths, upload = _filesystem(tmp_path)
    source = _source(upload.upload("source-1", ()).manifest_json)
    sessions = _persist_source(database, source)
    gate = _Gate()
    service = _service(database, sessions, upload, gate)
    first = service.create_review(source_session_id="source-1", context=_context(), expected_source_version=1, at=T1)
    second = service.create_review(source_session_id="source-1", context=_context(request_id="request-2"), expected_source_version=1, at=T1.replace(minute=2))
    assert first.created is True and second.created is False
    assert first.child_session == second.child_session
    assert gate.calls == 4
    assert len(SQLiteIntakeSessionRepository(database).get(derive_recovery_session_id("source-1", MUTATION)).session_id) > 0
    assert database.connect().execute("SELECT count(*) FROM audit_events").fetchone()[0] == 1


def test_missing_intent_fails_before_media_clone(tmp_path) -> None:
    database = _db(tmp_path)
    paths, upload = _filesystem(tmp_path)
    prepared = upload.upload("source-1", (UploadFileInput(file_ref="hero", client_filename="hero.png", declared_mime="image/png", content=_png()),))
    source = _source(prepared.manifest_json)
    sessions = _persist_source(database, source, omit_intent=True)
    with pytest.raises(ConflictError) as exc:
        _service(database, sessions, upload).create_review(source_session_id="source-1", context=_context(), expected_source_version=1)
    assert exc.value.details == {"reason": "missing_mutation_intent"}
    assert not os.path.exists(paths.intake_session_root(derive_recovery_session_id("source-1", MUTATION)))


def test_formal_allocation_rejects_before_media_clone(tmp_path) -> None:
    database = _db(tmp_path)
    paths, upload = _filesystem(tmp_path)
    source = _source(upload.upload("source-1", ()).manifest_json)
    sessions = _persist_source(database, source)
    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute(
                "INSERT INTO sku_product_allocations (product_id, product_key, product_type_key, category_code, product_number, legacy_key, created_at) "
                "VALUES ('product-1', ?, 'apparel', 'AP', 1, 0, ?)",
                (source.product_key, T1.isoformat()),
            )
    finally:
        conn.close()
    with pytest.raises(ConflictError) as exc:
        _service(database, sessions, upload).create_review(
            source_session_id="source-1", context=_context(), expected_source_version=1,
        )
    assert exc.value.details == {"reason": "formal_apply_side_effect_detected"}
    assert not os.path.exists(paths.intake_session_root(derive_recovery_session_id("source-1", MUTATION)))


def test_existing_applied_child_is_idempotent_even_after_formal_apply(tmp_path) -> None:
    database = _db(tmp_path)
    _paths, upload = _filesystem(tmp_path)
    source = _source(upload.upload("source-1", ()).manifest_json)
    sessions = _persist_source(database, source)
    service = _service(database, sessions, upload)
    first = service.create_review(
        source_session_id="source-1", context=_context(), expected_source_version=1, at=T1,
    )
    child = first.child_session
    applied = IntakeSession(
        session_id=child.session_id, created_by=child.created_by,
        input_manifest_json=child.input_manifest_json, status=IntakeSessionStatus.APPLIED,
        version=1, proposal=child.proposal, proposal_ai_run_audit=child.proposal_ai_run_audit,
        ai_run_audit=child.proposal_ai_run_audit, source_revision_id=child.source_revision_id,
        product_key=source.product_key, revision_id=source.revision_id,
        hero_version_id=source.hero_version_id, apply_plan_sha256=PLAN_SHA,
        mutation_id="child-mutation", apply_idempotency_key="child-idem",
        recovery_of_session_id=source.session_id, recovery_of_mutation_id=source.mutation_id,
        recovery_of_apply_plan_sha256=source.apply_plan_sha256,
        created_at=child.created_at, updated_at=T1,
    )
    sessions.save(applied, expected_version=0)
    conn = database.connect()
    try:
        with database.transaction(conn):
            conn.execute(
                "INSERT INTO sku_product_allocations (product_id, product_key, product_type_key, category_code, product_number, legacy_key, created_at) "
                "VALUES ('child-product', ?, 'apparel', 'AP', 2, 0, ?)",
                (source.product_key, T1.isoformat()),
            )
    finally:
        conn.close()
    second = service.create_review(
        source_session_id="source-1", context=_context(request_id="request-2"), expected_source_version=1,
    )
    assert second.created is False
    assert second.child_session.status is IntakeSessionStatus.APPLIED
    assert second.child_session.version == 1


def test_missing_source_root_with_frozen_media_manifest_fails(tmp_path) -> None:
    database = _db(tmp_path)
    paths, upload = _filesystem(tmp_path)
    prepared = upload.upload("source-1", (UploadFileInput(
        file_ref="hero", client_filename="hero.png", declared_mime="image/png", content=_png(),
    ),))
    source = _source(prepared.manifest_json)
    sessions = _persist_source(database, source)
    upload.cleanup_session("source-1")
    with pytest.raises(InvalidStateError) as exc:
        _service(database, sessions, upload).create_review(
            source_session_id="source-1", context=_context(), expected_source_version=1,
        )
    assert exc.value.details == {"reason": "intake_media_missing"}
    assert not os.path.exists(paths.intake_session_root(derive_recovery_session_id("source-1", MUTATION)))


def test_viewer_and_maintenance_have_zero_session_io(tmp_path) -> None:
    database = _db(tmp_path)
    _paths, upload = _filesystem(tmp_path)
    class _Counting:
        calls = 0
        def get(self, session_id):
            self.calls += 1
            raise AssertionError("session IO must not happen")
    sessions = _Counting()
    with pytest.raises(PermissionDeniedError):
        _service(database, sessions, upload).create_review(source_session_id="source-1", context=_context(capabilities=()), expected_source_version=1)
    gate = _Gate(deny=True)
    with pytest.raises(PermissionDeniedError):
        _service(database, sessions, upload, gate).create_review(source_session_id="source-1", context=_context(), expected_source_version=1)
    assert sessions.calls == 0


def test_audit_insert_failure_rolls_back_child(tmp_path, monkeypatch) -> None:
    database = _db(tmp_path)
    _paths, upload = _filesystem(tmp_path)
    source = _source(upload.upload("source-1", ()).manifest_json)
    sessions = _persist_source(database, source)
    repo = SQLiteIntakeRecoveryRepository(database)
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("audit failure")
    monkeypatch.setattr(repo._audit, "append_locked", fail)
    service = IntakeFailedApplyReviewService(sessions=sessions, commit=repo, media=upload, maintenance_gate=_Gate(), write_lock=_Lock())
    with pytest.raises(ConfigurationError):
        service.create_review(source_session_id="source-1", context=_context(), expected_source_version=1)
    child_id = derive_recovery_session_id("source-1", MUTATION)
    assert sessions.get(child_id) is None
    conn = database.connect()
    try:
        assert conn.execute("SELECT count(*) FROM audit_events").fetchone()[0] == 0
    finally:
        conn.close()


def test_source_cas_drift_rejects_before_clone(tmp_path) -> None:
    database = _db(tmp_path)
    paths, upload = _filesystem(tmp_path)
    source = _source(upload.upload("source-1", ()).manifest_json)
    sessions = _persist_source(database, source)
    sessions.save(_rebuild(source, at=T1, input_text="drift"), expected_version=1)
    with pytest.raises((ConflictError, InvalidStateError)):
        _service(database, sessions, upload).create_review(source_session_id="source-1", context=_context(), expected_source_version=1)
    assert not os.path.exists(paths.intake_session_root(derive_recovery_session_id("source-1", MUTATION)))


def test_gate_turning_read_only_after_clone_leaves_only_exact_child_media(tmp_path) -> None:
    database = _db(tmp_path)
    paths, upload = _filesystem(tmp_path)
    prepared = upload.upload("source-1", (UploadFileInput(
        file_ref="hero", client_filename="hero.png", declared_mime="image/png", content=_png(),
    ),))
    source = _source(prepared.manifest_json)
    sessions = _persist_source(database, source)
    child_id = derive_recovery_session_id("source-1", MUTATION)

    class _GateAfterClone(_Gate):
        def require_write_allowed(self, context, operation):
            super().require_write_allowed(context, operation)
            if self.calls == 2:
                raise PermissionDeniedError("maintenance read-only", details={"reason": "maintenance_read_only"})

    gate = _GateAfterClone()
    with pytest.raises(PermissionDeniedError):
        _service(database, sessions, upload, gate).create_review(
            source_session_id="source-1", context=_context(), expected_source_version=1,
        )
    assert sessions.get(child_id) is None
    conn = database.connect()
    try:
        assert conn.execute(
            "SELECT count(*) FROM audit_events WHERE action = 'intake.recovery_review'"
        ).fetchone()[0] == 0
    finally:
        conn.close()
    target_root = Path(paths.intake_session_root(child_id))
    assert target_root.is_dir()
    assert (target_root / "canonical.manifest.json").read_bytes() == prepared.manifest_json
    assert not any(item.name.startswith(f".{child_id}.clone-") for item in target_root.parent.iterdir())
    retry = _service(database, sessions, upload)
    result = retry.create_review(
        source_session_id="source-1", context=_context(request_id="retry"), expected_source_version=1,
    )
    assert result.created is True


def test_source_cas_drift_after_clone_has_no_child_or_audit(tmp_path) -> None:
    database = _db(tmp_path)
    paths, upload = _filesystem(tmp_path)
    prepared = upload.upload("source-1", (UploadFileInput(
        file_ref="hero", client_filename="hero.png", declared_mime="image/png", content=_png(),
    ),))
    source = _source(prepared.manifest_json)
    sessions = _persist_source(database, source)
    child_id = derive_recovery_session_id("source-1", MUTATION)

    class _DriftAfterClone:
        def clone_session_media(self, source_session_id, target_session_id, *, expected_manifest):
            upload.clone_session_media(
                source_session_id, target_session_id, expected_manifest=expected_manifest,
            )
            sessions.save(_rebuild(source, at=T1, input_text="drift-after-clone"), expected_version=1)

    with pytest.raises(ConflictError) as exc:
        _service(database, sessions, _DriftAfterClone()).create_review(
            source_session_id="source-1", context=_context(), expected_source_version=1,
        )
    assert exc.value.details == {"reason": "source_session_changed"}
    assert sessions.get(child_id) is None
    conn = database.connect()
    try:
        assert conn.execute(
            "SELECT count(*) FROM audit_events WHERE action = 'intake.recovery_review'"
        ).fetchone()[0] == 0
    finally:
        conn.close()
    target_root = Path(paths.intake_session_root(child_id))
    assert target_root.is_dir()
    assert (target_root / "canonical.manifest.json").read_bytes() == prepared.manifest_json
    assert not any(item.name.startswith(f".{child_id}.clone-") for item in target_root.parent.iterdir())
