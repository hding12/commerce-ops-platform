from __future__ import annotations

import hashlib
from datetime import datetime, timezone

import pytest

from commerce_ops.adapters.product.name_suggestion_input import build_name_suggestion_media
from commerce_ops.application.ai import AiCapability, AiRunResult, AiRunStatus, ProfileSnapshot, ProviderKind
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.product.name_suggestions import NameSuggestionRequest, NameSuggestionService, normalize_name


def _profile() -> ProfileSnapshot:
    return ProfileSnapshot(
        profile_key="test-profile", task_type="name-suggestion", provider_kind=ProviderKind.OPENAI_COMPATIBLE,
        base_url="https://example.invalid", model="test-model", prompt_version="v1", schema_version="v1",
        capabilities=frozenset({AiCapability.TEXT, AiCapability.VISION}),
    )


class _Ai:
    def __init__(self, proposal):
        self.proposal = proposal
        self.calls = []

    def run(self, request, *, timeout_seconds):
        self.calls.append(request)
        now = datetime.now(timezone.utc)
        return AiRunResult(run_id=request.run_id, profile=request.profile, status=AiRunStatus.SUCCESS,
                           proposal=self.proposal, started_at=now, finished_at=now)


def _media():
    content = b"fake-thumbnail"
    return build_name_suggestion_media(({"content": content, "mime_type": "image/png", "sha256": hashlib.sha256(content).hexdigest()},))


def _ctx():
    return ExecutionContext(actor="editor", source=Source.WEB,
                            capabilities=frozenset({Capability.READ, Capability.AI_INVOKE}))


def test_suggestion_is_structured_and_flags_normalized_sibling_conflict():
    ai = _Ai({"name_es": "  Rojo  brillante ", "explanation_zh": "依据图案"})
    service = NameSuggestionService(ai=ai, profile=_profile(), run_id_factory=lambda now: "run-1", clock=lambda: datetime.now(timezone.utc))
    result = service.suggest(_ctx(), NameSuggestionRequest(kind="variant", media=_media(),
        existing_names=("Rojo brillante",), context={"product_type": "shirt", "style_name": "Clásico"}))
    assert result.name_es == "Rojo brillante"
    assert result.conflict is True
    assert len(ai.calls) == 1
    assert ai.calls[0].context["product_type"] == "shirt"


def test_style_suggestion_can_carry_optional_first_variant_name():
    ai = _Ai({"name_es": "Estampado floral", "variant_name_es": "Rojo floral", "explanation_zh": "依据图案"})
    service = NameSuggestionService(ai=ai, profile=_profile(), run_id_factory=lambda now: "run-2", clock=lambda: datetime.now(timezone.utc))
    result = service.suggest(_ctx(), NameSuggestionRequest(kind="style", media=_media(), existing_names=(), context={}))
    assert result.variant_name_es == "Rojo floral"


def test_normalize_name_preserves_accents_but_collapses_spacing():
    assert normalize_name("  Álgodón   Suave ") == "álgodón suave"


def test_media_adapter_rejects_hash_mismatch():
    with pytest.raises(Exception):
        build_name_suggestion_media(({"content": b"x", "mime_type": "image/png", "sha256": "0" * 64},))
