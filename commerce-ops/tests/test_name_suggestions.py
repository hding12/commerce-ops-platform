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


def test_real_product_context_and_api_boundaries(tmp_path, monkeypatch):
    monkeypatch.delenv("COMMERCE_OPS_DATA_ROOT", raising=False)
    monkeypatch.delenv("COMMERCE_OPS_SECRETS_ROOT", raising=False)
    from types import SimpleNamespace
    from fastapi.testclient import TestClient
    from support.product_catalog_browser_fixture import build_fixture_runtime
    from commerce_ops.cli.name_suggestion_composition import build_default_name_suggestion_services
    from commerce_ops.web.api.name_suggestions import create_name_suggestions_router
    runtime, app = build_fixture_runtime(data_root=str(tmp_path), demo_identity=False)
    service, context = build_default_name_suggestion_services(runtime, SimpleNamespace(generation_settings=SimpleNamespace(profile=_profile())))
    ai = _Ai({"name_es":"Azul nuevo","explanation_zh":"合成图片的颜色"}); service._ai = ai
    app.include_router(create_name_suggestions_router(service=service,context=context))
    key = "calzas-rojas"
    before = runtime.revision_metadata_repository.latest(key)
    owned = runtime.product_gallery.list(key)[0].sha256
    body = {"kind":"style","media_sha256":[owned],"expected_revision_id":before.revision_id}
    def headers(actor):
        return {"X-Authenticated-User":actor,"Origin":"http://testserver","X-CSRF-Token":app.state.csrf.issue(actor=actor,host="testserver"),"Idempotency-Key":"name-test-1"}
    with TestClient(app) as client:
        url=f"/api/v1/products/{key}/name-suggestions"
        response=client.post(url,json=body,headers=headers("bob"))
        assert response.status_code == 200, response.text
        assert response.json()["data"]["name_es"] == "Azul nuevo"
        assert len(ai.calls) == 1
        assert ai.calls[0].media[0].mime_type == "image/jpeg"
        assert "FormalText" not in str(ai.calls[0].context)
        assert ai.calls[0].profile.parameters["max_tokens"] == 1024
        response=client.post(url,json={**body,"media_sha256":["0"*64]},headers=headers("bob"))
        assert response.status_code == 400
        assert response.json()["error"]["details"]["reason"] == "not_owned"
        response=client.post(url,json={**body,"expected_revision_id":"old-revision"},headers=headers("bob"))
        assert response.status_code == 409
        response=client.post(url,json=body,headers=headers("alice"))
        assert response.status_code == 403
        assert len(ai.calls) == 1
    assert runtime.revision_metadata_repository.latest(key) == before


def test_authorization_precedes_context_and_provider_failure_is_sanitized():
    from commerce_ops.application.contracts import FieldIssue
    from commerce_ops.application.contracts.errors import InvalidArgumentError, PermissionDeniedError
    ai = _Ai({})
    service = NameSuggestionService(ai=ai,profile=_profile(),run_id_factory=lambda now:"run-failure",clock=lambda:datetime.now(timezone.utc))
    with pytest.raises(PermissionDeniedError):
        service.authorize(ExecutionContext(actor="viewer",source=Source.WEB,capabilities=frozenset({Capability.READ})))
    class Failed:
        def run(self, request, **kwargs):
            now=datetime.now(timezone.utc)
            return AiRunResult(run_id=request.run_id,profile=request.profile,status=AiRunStatus.FAILED,errors=(FieldIssue(field="provider",code="provider_http_429",message="sanitized"),),started_at=now,finished_at=now)
    service._ai=Failed()
    with pytest.raises(InvalidArgumentError) as caught:
        service.suggest(_ctx(),NameSuggestionRequest(kind="style",media=_media(),existing_names=(),context={}))
    assert caught.value.details["reason"] == "provider_http_429"


def test_intake_context_checks_version_and_manifest_before_reading_images():
    from io import BytesIO
    from types import SimpleNamespace
    from PIL import Image
    from test_intake_api import _review_session
    from commerce_ops.adapters.product.name_suggestion_context import NameSuggestionContextAdapter
    from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError
    session = _review_session()
    output = BytesIO()
    Image.new("RGB", (900, 1200), "blue").save(output, "PNG")
    reads = []
    class Media:
        def list_assets(self, *, session_id):
            return (SimpleNamespace(media_id="owned-image"),)
        def read(self, *, session_id, media_id):
            reads.append((session_id, media_id))
            return SimpleNamespace(content=output.getvalue())
    adapter = NameSuggestionContextAdapter(sessions=SimpleNamespace(get=lambda key:session),
        session_media=Media(),products=None,metadata=None,gallery=None,blobs=None)
    args = dict(kind="variant",style_id=session.proposal.styles[0].style_id,
        media_ids=("owned-image",),media_sha256=(),expected_version=session.version)
    request = adapter.load_intake(session.session_id, **args)
    assert request.context["style_name"] == session.proposal.styles[0].name_es
    assert request.existing_names == tuple(v.review_name for v in session.proposal.styles[0].variants)
    assert request.media[0].mime_type == "image/jpeg"
    with pytest.raises(ConflictError):
        adapter.load_intake(session.session_id, **{**args,"expected_version":session.version-1})
    with pytest.raises(InvalidArgumentError):
        adapter.load_intake(session.session_id, **{**args,"media_ids":("foreign-image",)})
    with pytest.raises(InvalidArgumentError):
        adapter.load_intake(session.session_id, **{**args,"style_id":"foreign-style"})
    assert len(reads) == 1
