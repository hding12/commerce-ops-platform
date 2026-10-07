"""人工接管审核边界：来源审计、权限、CAS 与不可恢复 raw。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidStateError, PermissionDeniedError
from commerce_ops.application.intake import (
    AiRunAuditStatus,
    IntakeSessionStatus,
    review,
)
from commerce_ops.application.intake.workflow_review import IntakeReviewService, ReviewAction, ReviewCommand
from commerce_ops.application.intake.generic_adapter import build_generic_definition, GENERIC_ADAPTER_VERSION
from commerce_ops.application.intake.contracts import PENDING_PRODUCT_TYPE_KEY
from core.product_types import ProductTypeRegistry


UTC = timezone.utc
T0 = datetime(2026, 9, 1, 10, 0, tzinfo=UTC)
PROFILE = json.dumps(
    {
        "profile_key": "intake_classify", "task_type": "classify",
        "provider_kind": "lm_studio", "base_url": "http://127.0.0.1:1234/v1",
        "model": "test", "prompt_version": "v1", "schema_version": "v1",
        "capabilities": ["text", "vision"],
    }, sort_keys=True, separators=(",", ":"),
)


class Repo:
    def __init__(self, session):
        self.session = session
        self.saves = 0

    def get(self, session_id):
        return self.session if self.session.session_id == session_id else None

    def create(self, session):
        self.session = session

    def get_by_mutation_id(self, mutation_id):
        return None

    def save(self, session, expected_version):
        if expected_version != self.session.version:
            raise ConflictError("version drift")
        self.saves += 1
        self.session = session


def _registry() -> ProductTypeRegistry:
    return ProductTypeRegistry((build_generic_definition(
        product_type_key=PENDING_PRODUCT_TYPE_KEY,
        name_es="Sin clasificar", name_zh="未分类", sku_category_code="GNR",
    ),))


def _ctx(*, actor="editor", key="k1", viewer=False):
    caps = [Capability.READ] if viewer else [Capability.READ, Capability.PRODUCT_WRITE]
    return ExecutionContext(
        actor=actor, source=Source.WEB, capabilities=caps,
        request_id="req-1", idempotency_key=key,
    )


def _failed_session(*, raw_text=None):
    manifest = json.dumps({"media": [
        {"index": 0, "media_id": "m_hero", "original_path": "hero.png",
         "staging_relative_path": "media/hero.png", "detected_mime": "image/png",
         "width": 10, "height": 10, "raw_sha256": "a" * 64,
         "normalized_sha256": "b" * 64},
        {"index": 1, "media_id": "m_detail", "original_path": "detail.png",
         "staging_relative_path": "media/detail.png", "detected_mime": "image/png",
         "width": 10, "height": 10, "raw_sha256": "c" * 64,
         "normalized_sha256": "d" * 64},
    ], "schema_version": 1, "manifest_kind": "product_ingest.intake.v1",
        "exact_duplicates": [], "near_duplicates": []}).encode()
    draft = review.create_intake_session(
        session_id="sess-manual", created_by="editor", input_manifest_json=manifest, at=T0,
    )
    running = review.start_ai_run(draft, run_id="run-failed", profile_summary=PROFILE, at=T0 + timedelta(minutes=1))
    return review.finish_ai_run_failed(
        running, run_id="run-failed", errors=("provider_failed",), raw_text=raw_text,
        at=T0 + timedelta(minutes=2),
    )


def _manual_command(session, *, context, expected_version=None):
    return ReviewCommand(
        session_id=session.session_id,
        expected_version=session.version if expected_version is None else expected_version,
        action=ReviewAction.CREATE_MANUAL_PROPOSAL,
        params={
            "name_es": "Lamina manual", "product_key_candidate": "lamina-manual",
            "style_name": "Unico", "variant_name": "Unica",
            "product_type_key": PENDING_PRODUCT_TYPE_KEY,
            "adapter_version": GENERIC_ADAPTER_VERSION,
        },
        context=context,
    )


def test_manual_create_preserves_failed_ai_audit_and_all_media() -> None:
    failed = _failed_session(raw_text="{bad-json")
    repo = Repo(failed)
    service = IntakeReviewService(sessions=repo, product_types=_registry())

    created = service.execute(_manual_command(failed, context=_ctx()))

    assert created.status is IntakeSessionStatus.REVIEW
    assert created.proposal_ai_run_audit is not None
    assert created.proposal_ai_run_audit.status is AiRunAuditStatus.MANUAL
    assert created.ai_run_audit is not None
    assert created.ai_run_audit.status is AiRunAuditStatus.FAILED
    assert created.ai_run_audit.raw_text == "{bad-json"
    assert created.proposal is not None
    assert created.proposal.unused_media_ids == ("m_hero", "m_detail")
    assert created.proposal.styles[0].variants[0].variant_id == "manual-variant"
    assert repo.saves == 1


def test_manual_create_viewer_rejected_before_repository_read() -> None:
    failed = _failed_session()
    repo = Repo(failed)
    service = IntakeReviewService(sessions=repo, product_types=_registry())

    with pytest.raises(PermissionDeniedError):
        service.execute(_manual_command(failed, context=_ctx(viewer=True)))
    assert repo.saves == 0


def test_manual_create_cas_drift_rejected_without_save() -> None:
    failed = _failed_session()
    repo = Repo(failed)
    service = IntakeReviewService(sessions=repo, product_types=_registry())

    with pytest.raises(ConflictError):
        service.execute(_manual_command(failed, context=_ctx(), expected_version=99))
    assert repo.saves == 0


def test_recover_without_usable_raw_keeps_session_and_media_unchanged() -> None:
    failed = _failed_session(raw_text=None)
    repo = Repo(failed)
    service = IntakeReviewService(sessions=repo, product_types=_registry())
    command = ReviewCommand(
        session_id=failed.session_id, expected_version=failed.version,
        action=ReviewAction.RECOVER_PROPOSAL, params={}, context=_ctx(key="recover-1"),
    )

    with pytest.raises(InvalidStateError):
        service.execute(command)
    assert repo.saves == 0
    assert repo.session is failed
    assert repo.session.proposal is None
    assert repo.session.ai_run_audit is not None
    assert repo.session.ai_run_audit.status is AiRunAuditStatus.FAILED
    assert b"m_hero" in repo.session.input_manifest_json
    assert b"m_detail" in repo.session.input_manifest_json


def test_manual_create_does_not_replace_existing_review_draft() -> None:
    repo = Repo(_failed_session())
    service = IntakeReviewService(sessions=repo, product_types=_registry())
    created = service.execute(_manual_command(repo.session, context=_ctx()))
    with pytest.raises(InvalidStateError):
        service.execute(_manual_command(created, context=_ctx(key="second-manual")))
    assert repo.saves == 1
    keys = {field.field_key for field in created.proposal.product_fields}
    assert {"material", "material_visual"} <= keys
    fields_by_key = {field.field_key: field for field in created.proposal.product_fields}
    assert fields_by_key["material"].label_zh == "成分材质"
    assert fields_by_key["material_visual"].label_zh == "视觉纹理"
