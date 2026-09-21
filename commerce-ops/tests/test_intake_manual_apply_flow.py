"""S7 manual takeover -> real validation/submission/apply integration.

Only temporary Runtime roots and synthetic PNGs are used.  The test deliberately
does not provide an AI response: manual proposal creation must be sufficient to
reach the same durable Product/Revision path, while any prior AI failure remains
an audit fact rather than being rewritten as success.
"""

from __future__ import annotations

import json
from pathlib import Path

from commerce_ops.application.contracts import Capability, ExecutionContext, Role, Source
from commerce_ops.application.intake import IntakeSessionStatus
from commerce_ops.infrastructure.sqlite import SQLiteIntakeSessionRepository
from commerce_ops.cli import intake_settings
from commerce_ops.cli.intake_composition import build_default_intake_api_services
from commerce_ops.web import FixedUserAccessResolver, X_AUTHENTICATED_USER, create_app

from test_intake_production_composition import (
    HOST,
    SECRET,
    Stack,
    _client,
    _get_json,
    _png,
    _post_json,
    _session,
    _write_headers,
    assert_single_durable_apply,
)


def _manual_settings() -> object:
    """Resolve the controlled built-in + generic registry from synthetic env."""
    return intake_settings.resolve_intake_production_settings(
        {
            "INTAKE_AI_BASE_URL": "https://models.example.invalid/v1",
            "INTAKE_AI_MODEL": "manual-flow-unused-model",
            "INTAKE_AI_CREDENTIAL_REF": "manual-flow-unused-credential",
        }
    )


def _manual_app(stack: Stack):
    settings = _manual_settings()
    bundle = build_default_intake_api_services(
        stack.runtime,
        settings=settings,
        transport=stack.transport,
    )
    app = create_app(
        resolve_user_role=FixedUserAccessResolver({"bob": Role.EDITOR}),
        csrf_secret=SECRET,
        trusted_proxy_hosts={HOST, "testclient", "127.0.0.1"},
        allowed_hosts={HOST},
        intake_services=bundle,
        product_catalog=stack.runtime.product_catalog_query,
    )
    return app, bundle


def test_manual_proposal_real_validate_then_apply_persists_product(tmp_path) -> None:
    """人工建稿、字段编辑、主图修复最终走真实 Product Apply。"""
    stack = Stack(tmp_path, enable_writes=True)
    app, bundle = _manual_app(stack)
    client = _client(app)

    created = client.post(
        "/api/v1/intake/sessions",
        headers=_write_headers(app, idem="manual-create-0001"),
        data={"description": "Lamina decorativa de prueba"},
        files=[("files", ("hero.png", _png(), "image/png"))],
    )
    assert created.status_code == 200, created.text
    session_id = created.json()["data"]["session_id"]
    draft = _get_json(client, f"/api/v1/intake/sessions/{session_id}")
    media_id = draft["media"]["assets"][0]["media_id"]

    # 直接调用已装配的真实 ReviewService，避免把本集成测试重复成 Web 参数
    # 解析单测；其内部仍执行同一 SQLite CAS 与 registry resolver。
    context = ExecutionContext(
        actor="bob", source=Source.WEB,
        capabilities=[Capability.READ, Capability.PRODUCT_WRITE],
        request_id="manual-proposal-0001", idempotency_key="manual-proposal-0001",
    )
    review_module = __import__(bundle.review.__class__.__module__, fromlist=["ReviewCommand"])
    manual_session = bundle.review.execute(review_module.ReviewCommand(
        session_id=session_id,
        expected_version=draft["version"],
        action=review_module.ReviewAction.CREATE_MANUAL_PROPOSAL,
        params={
            "name_es": "Lamina decorativa",
            "product_key_candidate": "lamina-manual",
            "style_name": "Unico",
            "variant_name": "Unica",
            "product_type_key": "ai-unclassified",
        },
        context=context,
    ))
    assert manual_session.proposal_ai_run_audit.status.value == "manual"
    assert manual_session.proposal.styles[0].variants[0].variant_id == "manual-variant"
    version = manual_session.version

    edited = _post_json(
        client,
        f"/api/v1/intake/sessions/{session_id}/review/actions",
        {
            "expected_version": version,
            "action": "edit_field",
            "params": {
                "field_key": "categoria",
                "value_json": json.dumps({"manual_text": "decoracion"}),
                "scope": "product",
            },
        },
        _write_headers(app, idem="manual-edit-0001"),
    )
    field = next(item for item in edited["proposal"]["product_fields"] if item["field_key"] == "categoria")
    assert field["manually_edited"] is True
    assert json.loads(field["value_json"]) == {"manual_text": "decoracion"}

    # 没有 hero 时必须先被确定性校验阻断；随后分配合成媒体再继续。
    blocked = _post_json(
        client,
        f"/api/v1/intake/sessions/{session_id}/validate",
        {"expected_version": edited["version"]},
        _write_headers(app, idem="manual-validate-missing-hero"),
    )
    assert blocked["diagnostics"]["errors"]
    assert blocked["status"] == "review"

    assigned = _post_json(
        client,
        f"/api/v1/intake/sessions/{session_id}/review/actions",
        {
            "expected_version": blocked["version"],
            "action": "assign_media",
            "params": {"media_id": media_id, "variant_id": "manual-variant", "role": "hero"},
        },
        _write_headers(app, idem="manual-hero-0001"),
    )
    assert assigned["proposal"]["styles"][0]["variants"][0]["hero_media_ids"] == [media_id]

    validated = _post_json(
        client,
        f"/api/v1/intake/sessions/{session_id}/validate",
        {"expected_version": assigned["version"]},
        _write_headers(app, idem="manual-validate-fixed"),
    )
    assert validated["diagnostics"]["errors"] == []

    applied = _post_json(
        client,
        f"/api/v1/intake/sessions/{session_id}/apply",
        {"expected_version": validated["version"], "warnings_confirmed": True},
        _write_headers(app, idem="manual-apply-0001"),
    )
    assert applied["status"] == "applied"
    assert applied["product_key"] == "lamina-manual"
    assert stack.transport.calls == []

    db = stack.runtime.database
    assert_single_durable_apply(db)
    stored = _session(db, session_id)
    assert stored is not None and stored.status is IntakeSessionStatus.APPLIED
    assert stored.product_key == "lamina-manual"
    assert stored.revision_id and stored.hero_version_id
    revision_dir = Path(stack.runtime.data_paths.revisions_root) / stored.product_key / stored.revision_id
    assert (revision_dir / "product.json").is_file()
    assert (revision_dir / "media-manifest.json").is_file()
