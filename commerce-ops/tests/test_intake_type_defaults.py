"""VLM 品类默认值与目标类型二次生成回归。"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from commerce_ops.application.ai.contracts import (
    AiCapability,
    AiRunRequest,
    ProfileSnapshot,
    ProviderKind,
    ProviderTextResponse,
)
from commerce_ops.application.ai.service import AiService
from commerce_ops.application.contracts.capabilities import Capability
from commerce_ops.application.contracts.context import ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError
from commerce_ops.application.intake import review
from commerce_ops.application.intake.contracts import (
    IntakeSession,
    IntakeSessionRepository,
    IntakeSessionStatus,
    PENDING_PRODUCT_TYPE_KEY,
)
from commerce_ops.application.intake.normalization import normalize_intake_output
from commerce_ops.application.intake.schema_contract import IntakeReviewableSchemaValidator
from commerce_ops.application.intake.workflow_ai import (
    INTAKE_PROPOSAL_SCHEMA,
    IntakeAiWorkflowService,
)
from commerce_ops.cli.intake_settings import derive_intake_adapter_rows, load_intake_product_types
from commerce_ops.infrastructure.intake.production_ports import (
    ConfiguredIntakeGenerationResolver,
    IntakeGenerationSettings,
)

UTC = timezone.utc
T0 = datetime(2026, 9, 14, 2, 0, tzinfo=UTC)


def _profile() -> ProfileSnapshot:
    return ProfileSnapshot(
        profile_key="intake_test",
        task_type="intake_proposal",
        provider_kind=ProviderKind.OPENAI_COMPATIBLE,
        base_url="https://api.example.com/v1",
        model="test-model",
        prompt_version="v1",
        schema_version="v1",
        capabilities=(AiCapability.TEXT, AiCapability.VISION),
    )


def _context() -> ExecutionContext:
    return ExecutionContext(
        actor="editor-test",
        source=Source.WEB,
        capabilities=(Capability.READ, Capability.AI_INVOKE),
        request_id="request-test",
    )


def _proposal(*, candidate: str | None = None, target: bool = False) -> dict[str, object]:
    variant: dict[str, object] = {
        "variant_id": "variant-1",
        "review_name": "Único",
        "color": {"code": "negro", "label_es": "Negro"} if target else None,
        "size": {"code": "unico", "label_es": "Talla única"} if target else None,
        "fields": [],
        "hero_media_ids": [],
        "detail_media_ids": [],
    }
    result: dict[str, object] = {
        "name_es": "Producto de prueba",
        "product_key_candidate": "producto-prueba",
        "styles": [{"style_id": "style-1", "name_es": "Único", "fields": [], "variants": [variant]}],
        "product_fields": [],
        "unused_media_ids": [],
    }
    if candidate is not None:
        result["product_type_candidate"] = candidate
        result["product_type_confidence"] = "high"
        result["product_type_reason"] = "evidencia visual"
    return result


class _Repo(IntakeSessionRepository):
    def __init__(self) -> None:
        self.value: IntakeSession | None = None

    def create(self, session: IntakeSession) -> None:
        self.value = session

    def get(self, session_id: str) -> IntakeSession | None:
        return self.value if self.value and self.value.session_id == session_id else None

    def save(self, session: IntakeSession, expected_version: int) -> None:
        if self.value is None or self.value.version != expected_version:
            raise ConflictError("version mismatch", details={"reason": "version_mismatch"})
        self.value = session

    def get_by_mutation_id(self, mutation_id: str) -> IntakeSession | None:
        return None


class _Provider:
    def __init__(self, responses: list[dict[str, object] | str]) -> None:
        self.responses = responses
        self.calls: list[AiRunRequest] = []

    def complete(self, request: AiRunRequest, *, timeout_seconds: float) -> ProviderTextResponse:
        self.calls.append(request)
        response = self.responses.pop(0)
        raw = response if isinstance(response, str) else json.dumps(response)
        return ProviderTextResponse(raw_text=raw)


def _resolver() -> tuple[ConfiguredIntakeGenerationResolver, IntakeGenerationSettings]:
    registry = load_intake_product_types()
    settings = IntakeGenerationSettings(
        profile_key="intake_test",
        provider_kind="openai_compatible",
        base_url="https://api.example.com/v1",
        model="test-model",
        prompt="Extrae hechos.",
        credential_ref="test-ref",
        capabilities=("text", "vision"),
        adapter_versions=dict(derive_intake_adapter_rows(registry)),
    )
    return ConfiguredIntakeGenerationResolver(settings, product_types=registry), settings


def _request(profile: ProfileSnapshot, run_id: str = "run-1") -> AiRunRequest:
    return AiRunRequest(
        run_id=run_id,
        profile=profile,
        prompt="Extrae hechos.",
        schema=INTAKE_PROPOSAL_SCHEMA,
    )


def _started(provider: _Provider, resolver: ConfiguredIntakeGenerationResolver):
    repo = _Repo()
    repo.create(review.create_intake_session(
        session_id="session-1", created_by="editor-test",
        input_manifest_json=b'{"lang":"es-CL"}', at=T0))
    workflow = IntakeAiWorkflowService(
        sessions=repo,
        ai_service=AiService(provider=provider, output_normalizer=normalize_intake_output,
                            validator=IntakeReviewableSchemaValidator()),
        product_type_defaults=resolver,
    )
    profile = _profile()
    running = workflow.start(
        session_id="session-1", expected_version=0, context=_context(),
        profile=profile, run_id="run-1", at=T0)
    return repo, workflow, running, profile


def test_generic_alias_uses_one_provider_call_and_persists_registry_key() -> None:
    provider = _Provider([_proposal(candidate="alfombra")])
    resolver, settings = _resolver()
    repo, workflow, running, profile = _started(provider, resolver)
    done = workflow.complete(
        session_id=running.session_id, expected_version=running.version,
        context=_context(), request=_request(profile),
        product_type_key=PENDING_PRODUCT_TYPE_KEY,
        adapter_version=settings.adapter_version_for(PENDING_PRODUCT_TYPE_KEY),
        at=T0,
    )
    assert len(provider.calls) == 1
    assert done.proposal is not None
    assert done.proposal.product_type_key == "alfombras"
    assert done.proposal.adapter_version == settings.adapter_version_for("alfombras")


def test_incompatible_candidate_runs_once_against_target_definition() -> None:
    provider = _Provider([_proposal(candidate="leggings"), _proposal(target=True)])
    resolver, settings = _resolver()
    repo, workflow, running, profile = _started(provider, resolver)
    done = workflow.complete(
        session_id=running.session_id, expected_version=running.version,
        context=_context(), request=_request(profile),
        product_type_key=PENDING_PRODUCT_TYPE_KEY,
        adapter_version=settings.adapter_version_for(PENDING_PRODUCT_TYPE_KEY),
        at=T0,
    )
    assert len(provider.calls) == 2
    assert done.status is IntakeSessionStatus.REVIEW
    assert done.proposal is not None and done.proposal.product_type_key == "leggings"
    assert "target_product_type_key" in provider.calls[1].context
    assert provider.calls[1].schema["properties"]["product_fields"]["items"]["properties"]["field_key"]["enum"]


def test_cancelled_run_rejects_late_complete_before_provider() -> None:
    provider = _Provider([_proposal(candidate="alfombra")])
    resolver, settings = _resolver()
    repo, workflow, running, profile = _started(provider, resolver)
    cancelled = workflow.cancel(
        session_id=running.session_id, expected_version=running.version,
        context=_context(), run_id=running.ai_run_id, at=T0)
    with pytest.raises(ConflictError):
        workflow.complete(
            session_id=cancelled.session_id, expected_version=running.version,
            context=_context(), request=_request(profile),
            product_type_key=PENDING_PRODUCT_TYPE_KEY,
            adapter_version=settings.adapter_version_for(PENDING_PRODUCT_TYPE_KEY),
        )
    assert not provider.calls


def test_manual_product_type_wins_over_vlm_candidate() -> None:
    provider = _Provider([_proposal(candidate="leggings")])
    resolver, settings = _resolver()
    repo, workflow, running, profile = _started(provider, resolver)
    done = workflow.complete(
        session_id=running.session_id, expected_version=running.version,
        context=_context(), request=_request(profile),
        product_type_key="alfombras",
        adapter_version=settings.adapter_version_for("alfombras"),
        at=T0,
    )
    assert len(provider.calls) == 1
    assert done.proposal is not None
    assert done.proposal.product_type_key == "alfombras"
    assert done.proposal.product_type_match_status.value == "manual"


def test_second_generation_failure_keeps_previous_review_draft() -> None:
    resolver, settings = _resolver()
    first_provider = _Provider([_proposal(candidate="alfombras")])
    repo, workflow, running, profile = _started(first_provider, resolver)
    prior = workflow.complete(
        session_id=running.session_id, expected_version=running.version,
        context=_context(), request=_request(profile),
        product_type_key="alfombras", adapter_version=settings.adapter_version_for("alfombras"),
        at=T0)
    assert prior.status is IntakeSessionStatus.REVIEW
    second_provider = _Provider([_proposal(candidate="leggings"), "not-json"])
    workflow = IntakeAiWorkflowService(
        sessions=repo, ai_service=AiService(provider=second_provider, output_normalizer=normalize_intake_output,
                                            validator=IntakeReviewableSchemaValidator()),
        product_type_defaults=resolver)
    running = workflow.start(
        session_id=prior.session_id, expected_version=prior.version,
        context=_context(), profile=profile, run_id="run-2", at=T0)
    done = workflow.complete(
        session_id=running.session_id, expected_version=running.version,
        context=_context(), request=_request(profile, "run-2"),
        product_type_key=PENDING_PRODUCT_TYPE_KEY,
        adapter_version=settings.adapter_version_for(PENDING_PRODUCT_TYPE_KEY),
        at=T0)
    assert done.status is IntakeSessionStatus.REVIEW
    assert done.proposal is not None and done.proposal.product_type_key == "alfombras"
    assert len(second_provider.calls) == 2


def test_second_generation_refreshes_completion_time() -> None:
    from datetime import timedelta
    provider = _Provider([_proposal(candidate="leggings"), _proposal(target=True)])
    resolver, settings = _resolver()
    repo, workflow, running, profile = _started(provider, resolver)
    times = iter((T0 + timedelta(seconds=1), T0 + timedelta(seconds=2)))
    workflow._clock = lambda: next(times)
    done = workflow.complete(
        session_id=running.session_id, expected_version=running.version,
        context=_context(), request=_request(profile),
        product_type_key=PENDING_PRODUCT_TYPE_KEY,
        adapter_version=settings.adapter_version_for(PENDING_PRODUCT_TYPE_KEY))
    assert done.updated_at == T0 + timedelta(seconds=2)


def test_cancel_during_second_call_cannot_overwrite_cancelled_session() -> None:
    provider = _Provider([_proposal(candidate="leggings"), _proposal(target=True)])
    resolver, settings = _resolver()
    repo, workflow, running, profile = _started(provider, resolver)
    original_complete = provider.complete
    def complete(request, *, timeout_seconds):
        result = original_complete(request, timeout_seconds=timeout_seconds)
        if len(provider.calls) == 2:
            workflow.cancel(session_id=running.session_id, expected_version=running.version,
                            context=_context(), run_id=running.ai_run_id, at=T0)
        return result
    provider.complete = complete
    with pytest.raises(ConflictError):
        workflow.complete(session_id=running.session_id, expected_version=running.version,
            context=_context(), request=_request(profile), product_type_key=PENDING_PRODUCT_TYPE_KEY,
            adapter_version=settings.adapter_version_for(PENDING_PRODUCT_TYPE_KEY), at=T0)
    assert repo.value.status is not IntakeSessionStatus.AI_RUNNING
    assert repo.value.proposal is None
