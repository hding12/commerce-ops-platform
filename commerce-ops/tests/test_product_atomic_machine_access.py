from __future__ import annotations

import pytest
import re
from types import SimpleNamespace
from fastapi.testclient import TestClient

from commerce_ops.application.contracts import Capability, Role
from commerce_ops.application.system.machine_identity import MACHINE_SCOPES, validate_scopes
from commerce_ops.application.system.machine_operations import (
    MACHINE_OPERATIONS, get_machine_operation, with_route_contract,
)
from commerce_ops.web.api.machine_operations import _input_schema


def _resolve_ref(root, reference):
    assert isinstance(reference, str) and reference.startswith("#/")
    value = root
    for segment in reference[2:].split("/"):
        segment = segment.replace("~1", "/").replace("~0", "~")
        value = value[segment]
    return value


def _check_schema_definition(schema, root, refs=frozenset()):
    if isinstance(schema, list):
        for item in schema:
            _check_schema_definition(item, root, refs)
        return
    if not isinstance(schema, dict):
        return
    reference = schema.get("$ref")
    if reference is not None:
        assert reference not in refs, f"cyclic ref without recursive instance guard: {reference}"
        _check_schema_definition(_resolve_ref(root, reference), root, refs | {reference})
    discriminator = schema.get("discriminator", {})
    mapping = discriminator.get("mapping", {}) if isinstance(discriminator, dict) else {}
    if isinstance(mapping, dict):
        for reference in mapping.values():
            _resolve_ref(root, reference)
    assert schema.get("type") in (None, "object", "array", "string", "integer", "number", "boolean", "null")
    properties = schema.get("properties", {})
    if "required" in schema:
        assert isinstance(schema["required"], list)
        assert set(schema["required"]) <= set(properties)
    for key in ("properties", "$defs", "definitions"):
        values = schema.get(key, {})
        if isinstance(values, dict):
            for value in values.values():
                _check_schema_definition(value, root, refs)
    for key in ("oneOf", "anyOf", "allOf", "items", "additionalProperties", "not"):
        if key in schema:
            _check_schema_definition(schema[key], root, refs)


def _matches_schema(schema, instance, root=None):
    root = schema if root is None else root
    if not isinstance(schema, dict):
        return True
    if "$ref" in schema:
        return _matches_schema(_resolve_ref(root, schema["$ref"]), instance, root)
    if "const" in schema and instance != schema["const"]:
        return False
    if "enum" in schema and instance not in schema["enum"]:
        return False
    if "oneOf" in schema and sum(_matches_schema(item, instance, root) for item in schema["oneOf"]) != 1:
        return False
    if "anyOf" in schema and not any(_matches_schema(item, instance, root) for item in schema["anyOf"]):
        return False
    if "allOf" in schema and not all(_matches_schema(item, instance, root) for item in schema["allOf"]):
        return False
    kind = schema.get("type")
    if kind == "null" and instance is not None:
        return False
    if kind == "object":
        if not isinstance(instance, dict) or not set(schema.get("required", ())) <= set(instance):
            return False
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False and set(instance) - set(props):
            return False
        if any(not _matches_schema(props[key], value, root)
               for key, value in instance.items() if key in props):
            return False
    elif kind == "array":
        if not isinstance(instance, list) or len(instance) < schema.get("minItems", 0):
            return False
        if "items" in schema and not all(_matches_schema(schema["items"], item, root) for item in instance):
            return False
    elif kind == "string":
        if not isinstance(instance, str):
            return False
        if len(instance) < schema.get("minLength", 0):
            return False
        if "pattern" in schema and re.fullmatch(schema["pattern"], instance) is None:
            return False
    elif kind == "integer" and (isinstance(instance, bool) or not isinstance(instance, int)):
        return False
    elif kind == "number" and (isinstance(instance, bool) or not isinstance(instance, (int, float))):
        return False
    elif kind == "boolean" and not isinstance(instance, bool):
        return False
    return True


def _route_schema(operation_name, source_module):
    operation = next(item for item in MACHINE_OPERATIONS if item.name == operation_name)
    route = SimpleNamespace(
        endpoint=SimpleNamespace(__globals__=vars(source_module)),
        body_field=object(),
    )
    return _input_schema(operation, route)


def test_new_product_operation_scopes_are_admin_only_and_old_grants_stay_narrow():
    new_scopes = {
        "intake.read", "intake.write", "product.structure.write", "product.media.write",
        "product.source.read", "product.archive", "inventory.cost.write", "product.facts.read",
        "product.text.write", "product.source.write",
    }
    assert new_scopes <= MACHINE_SCOPES
    assert validate_scopes(new_scopes, Role.ADMIN) == new_scopes
    for role in (Role.VIEWER, Role.EDITOR, Role.PUBLISHER):
        with pytest.raises(Exception):
            validate_scopes({"intake.write"}, role)
        assert validate_scopes({"product.facts.read"}, role) == {"product.facts.read"}
        with pytest.raises(Exception):
            validate_scopes({"product.source.read"}, role)
    assert validate_scopes({"inventory.write"}, Role.EDITOR) == {"inventory.write"}
    assert "product.facts.read" not in validate_scopes({"product.structure.read"}, Role.VIEWER)


def test_alias_registry_is_limited_to_manual_workflow_and_existing_product_handlers():
    aliases = {
        (operation.method, operation.path): operation
        for operation in MACHINE_OPERATIONS
    }
    expected = {
        ("POST", "/machine/v1/intake/sessions"): ("intake.create", "intake.write"),
        ("GET", "/machine/v1/intake/sessions/{session_id}"): ("intake.get", "intake.read"),
        ("GET", "/machine/v1/intake/sessions/{session_id}/media/{media_id}"): ("intake.media_read", "intake.read"),
        ("POST", "/machine/v1/intake/sessions/{session_id}/review/actions"): ("intake.review", "intake.write"),
        ("POST", "/machine/v1/intake/sessions/{session_id}/validate"): ("intake.validate", "intake.write"),
        ("POST", "/machine/v1/intake/sessions/{session_id}/apply"): ("intake.apply", "intake.write"),
        ("POST", "/machine/v1/products/{product_key}/structure"): ("products.structure_create", "product.structure.write"),
        ("POST", "/machine/v1/products/{product_key}/gallery"): ("media.gallery_upload", "product.media.write"),
        ("POST", "/machine/v1/products/{product_key}/hero-versions/actions"): ("media.hero_actions", "product.media.write"),
        ("GET", "/machine/v1/products/{product_key}/structure/facts"): ("products.facts", "product.facts.read"),
        ("GET", "/machine/v1/products/{product_key}/source-description"): ("products.source_description", "product.source.read"),
        ("POST", "/machine/v1/products/{product_key}/source-description"): ("products.source_description_update", "product.source.write"),
        ("POST", "/machine/v1/products/{product_key}/text-fields"): ("products.text_fields_update", "product.text.write"),
        ("GET", "/machine/v1/products/{product_key}/management"): ("products.management_get", "product.archive"),
        ("POST", "/machine/v1/products/{product_key}/management"): ("products.management_archive", "product.archive"),
    }
    for key, (name, scope) in expected.items():
        operation = aliases[key]
        assert operation.name == name
        assert operation.required_scopes == {scope}
        if scope in {"product.text.write", "product.source.write"}:
            from commerce_ops.application.contracts import Capability
            assert operation.required_capability is Capability.ADMIN
    assert get_machine_operation("POST", "/machine/v1/intake/sessions/{session_id}/ai-runs") is None
    assert get_machine_operation("POST", "/machine/v1/products/{product_key}/source-description").name == "products.source_description_update"
    assert get_machine_operation("POST", "/machine/v1/products/{product_key}/structure/archive-variant") is None


def test_manual_actions_cost_and_public_action_schemas_are_narrow():
    review = get_machine_operation("POST", "/machine/v1/intake/sessions/{session_id}/review/actions")
    assert review.body_actions[0].allowed_values == (
        "create_manual_proposal", "edit_field", "edit_variant_color", "edit_variant_size",
        "assign_media", "assign_detail_media_batch",
    )
    assert review.scope_for_body({"action": "start_ai_run"}) is None

    inventory = get_machine_operation("POST", "/machine/v1/products/{product_key}/inventory/actions")
    assert inventory.scope_for_body({"action": "receive"}) == (
        {"inventory.write"}, {Capability.PRODUCT_WRITE},
    )
    assert inventory.scope_for_body({"action": "record_cost"}) == (
        {"inventory.write", "inventory.cost.write"},
        {Capability.PRODUCT_WRITE, Capability.PRICING_WRITE},
    )
    assert inventory.scope_for_body({"action": "other"}) is None
    legacy = inventory.to_public(
        available_scopes=frozenset({"inventory.write"}),
        capabilities=frozenset({Capability.PRODUCT_WRITE}),
    )
    assert legacy["body_actions"][1]["available"] is False
    assert "RecordCostBody" not in str(legacy["input_schema"])

    hero = get_machine_operation("POST", "/machine/v1/products/{product_key}/hero-versions/actions")
    assert hero.scope_for_body({"action": "delete_draft"}) is None
    assert hero.to_public(available_scopes=frozenset({"product.media.write"}))["body_actions"][0]["values"] == [
        "create_draft", "set_binding", "promote",
    ]


def test_action_schemas_resolve_refs_and_accept_only_representative_allowed_instances():
    from commerce_ops.web.api import channel, inventory as inventory_api, media_hero_actions

    hero = get_machine_operation("POST", "/machine/v1/products/{product_key}/hero-versions/actions")
    hero_schema = _route_schema("media.hero_actions", media_hero_actions)
    hero = with_route_contract(hero, allowed_query_fields=(), input_schema=hero_schema)
    hero_public = hero.to_public(
        available_scopes=frozenset({"product.media.write"}),
        capabilities=frozenset({Capability.PRODUCT_WRITE}),
    )["input_schema"]
    review = get_machine_operation("POST", "/machine/v1/intake/sessions/{session_id}/review/actions")
    # Intake review has a handwritten per-action schema, independent of route globals.
    review_schema = _route_schema("intake.review", channel)
    review = with_route_contract(review, allowed_query_fields=(), input_schema=review_schema)
    review_schema = review.to_public(available_scopes=frozenset({"intake.write"}))["input_schema"]
    inventory = get_machine_operation("POST", "/machine/v1/products/{product_key}/inventory/actions")
    inventory_schema = _route_schema("inventory.actions", inventory_api)
    inventory = with_route_contract(inventory, allowed_query_fields=(), input_schema=inventory_schema)
    old_inventory_schema = inventory.to_public(
        available_scopes=frozenset({"inventory.write"}),
        capabilities=frozenset({Capability.PRODUCT_WRITE}),
    )["input_schema"]
    new_inventory_schema = inventory.to_public(
        available_scopes=frozenset({"inventory.write", "inventory.cost.write"}),
        capabilities=frozenset({Capability.PRODUCT_WRITE, Capability.PRICING_WRITE}),
    )["input_schema"]
    submissions = get_machine_operation("POST", "/machine/v1/channel/submissions/{submission_id}/actions")
    submission_schema = _route_schema("channel.submission_actions", channel)
    submissions = with_route_contract(submissions, allowed_query_fields=(), input_schema=submission_schema)
    viewer_submission_schema = submissions.to_public(
        available_scopes=frozenset({"channel.sync"}),
        capabilities=frozenset({Capability.CHANNEL_SYNC}),
    )["input_schema"]

    for schema in (hero_schema, hero_public, review_schema, inventory_schema,
                   old_inventory_schema, new_inventory_schema, submission_schema,
                   viewer_submission_schema):
        _check_schema_definition(schema, schema)

    assert "discriminator" in hero_schema
    assert "delete_draft" in hero_schema["discriminator"]["mapping"]
    assert "delete_draft" not in hero_public["discriminator"]["mapping"]
    # Nested Hero schema references remain reachable after action variants are filtered.
    assert set(hero_public["$defs"]) >= {"_CreateDraftBody", "_SetBindingBody", "_PromoteBody"}
    assert _matches_schema(hero_public, {"action": "create_draft", "version_name": "合并整理"})
    assert not _matches_schema(hero_public, {"action": "delete_draft", "hero_version_id": "h1"})

    manual_example = {
        "expected_version": 0, "action": "create_manual_proposal",
        "params": {"name_es": "Lamina", "product_key_candidate": "lamina",
                    "style_name": "Unico", "variant_name": "Unica", "product_type_key": "ai-unclassified"},
    }
    assert _matches_schema(review_schema, manual_example)
    assert not _matches_schema(review_schema, {**manual_example, "action": "start_ai_run"})
    color_variant = next(item for item in review_schema["oneOf"]
                         if item["properties"]["action"]["const"] == "edit_variant_color")
    current_schema = color_variant["properties"]["params"]["properties"]["current"]
    assert _matches_schema(current_schema, {"code": "red", "label_es": "Rojo"})
    assert not _matches_schema(current_schema, {"code": "red"})
    assert not _matches_schema(current_schema, {"code": "red", "label_es": "Rojo", "not_applicable": True})

    receive = {"action": "receive", "internal_sku": "sku-1", "quantity": 2,
               "expected_balance_revision": 0, "reason": "merge audit"}
    cost = {"action": "record_cost", "internal_sku": "sku-1", "amount": 800,
            "currency": "CLP", "reason": "copy current cost", "set_as_current": True}
    assert _matches_schema(old_inventory_schema, receive)
    assert not _matches_schema(old_inventory_schema, cost)
    assert _matches_schema(new_inventory_schema, cost)
    assert viewer_submission_schema["properties"]["action"]["enum"] == ["reconcile"]
    assert "oneOf" not in viewer_submission_schema
    assert "discriminator" not in viewer_submission_schema
    assert _matches_schema(viewer_submission_schema, {"action": "reconcile"})
    assert not _matches_schema(viewer_submission_schema, {"action": "resubmit"})


def test_machine_intake_multipart_manual_validate_apply_and_cas(tmp_path):
    from types import SimpleNamespace

    from commerce_ops.cli import intake_settings
    from commerce_ops.cli.intake_composition import build_default_intake_api_services
    from commerce_ops.web import FixedUserAccessResolver, create_app
    from commerce_ops.web.security.machine import MACHINE_HOST, TRANSPORT_HEADER, TRANSPORT_VALUE
    from test_intake_production_composition import HOST, SECRET, Stack, _png, assert_single_durable_apply

    stack = Stack(tmp_path, enable_writes=True)
    settings = intake_settings.resolve_intake_production_settings({
        "INTAKE_AI_BASE_URL": "https://models.example.invalid/v1",
        "INTAKE_AI_MODEL": "machine-manual-test-model",
        "INTAKE_AI_CREDENTIAL_REF": "machine-manual-test-credential",
    })
    class Identity:
        role = Role.ADMIN
        scopes = frozenset({"catalog.read"})

        def authenticate(self, token):
            if "product.read.v2" in self.scopes:
                return SimpleNamespace(actor="machine:grant:mg_test", role=self.role, scopes=self.scopes, owner="operator")
            return SimpleNamespace(actor="machine:manual-intake", role=self.role, scopes=self.scopes)

    identity = Identity()

    from commerce_ops.cli.source_description_composition import build_source_description_service
    from commerce_ops.cli.media_composition import build_media_api_services
    from commerce_ops.cli.structure_composition import build_product_structure_service

    def build_machine_app(runtime, transport):
        from commerce_ops.cli.product_fact_mutations_composition import build_product_fact_mutation_services
        from commerce_ops.cli.product_management_composition import build_product_management_service
        facts, dimensions = build_product_fact_mutation_services(runtime, settings.product_types)
        from commerce_ops.cli.size_measurements_composition import build_size_measurements_service
        services = build_default_intake_api_services(runtime, settings=settings, transport=transport)
        return create_app(
            resolve_user_role=FixedUserAccessResolver({"bob": Role.EDITOR}),
            csrf_secret=SECRET,
            trusted_proxy_hosts={HOST, "testclient", "127.0.0.1"},
            allowed_hosts={HOST, MACHINE_HOST},
            intake_services=services,
            product_facts_write=facts, product_variant_dimensions=dimensions,
            product_management=build_product_management_service(runtime, settings.product_types),
            product_catalog=runtime.product_catalog_query,
            catalog_classification=runtime.catalog_classification,
            product_structure=build_product_structure_service(runtime, settings.product_types),
            media_services=build_media_api_services(runtime),
            sales_packaging=runtime.sales_packaging,
            size_measurements=build_size_measurements_service(runtime),
            source_description=build_source_description_service(runtime),
            machine_identity=identity,
        )

    app = build_machine_app(stack.runtime, stack.transport)
    machine_headers = {
        "Host": MACHINE_HOST,
        TRANSPORT_HEADER: TRANSPORT_VALUE,
        "Authorization": "Bearer synthetic-machine-token-0123456789abcdef",
    }
    url = "/machine/v1/intake/sessions"

    with TestClient(app) as client:
        denied = client.post(
            url, headers={**machine_headers, "Idempotency-Key": "intake-scope-denied-01"},
            data={"description": "Synthetic producto"},
            files=[("files", ("hero.png", _png(), "image/png"))],
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["details"]["reason"] == "machine_scope_denied"

        identity.scopes = frozenset({"intake.read", "intake.write"})
        created = client.post(
            url, headers={**machine_headers, "Idempotency-Key": "intake-manual-create-01"},
            data={"description": "Lamina decorativa de prueba"},
            files=[("files", ("hero.png", _png(), "image/png"))],
        )
        assert created.status_code == 200, created.text
        session_id = created.json()["data"]["session_id"]
        session_url = f"/machine/v1/intake/sessions/{session_id}"
        draft_response = client.get(session_url, headers=machine_headers)
        assert draft_response.status_code == 200, draft_response.text
        draft = draft_response.json()["data"]
        media_id = draft["media"]["assets"][0]["media_id"]
        review_url = f"{session_url}/review/actions"
        manual_body = {
            "expected_version": draft["version"],
            "action": "create_manual_proposal",
            "params": {
                "name_es": "Lamina decorativa", "product_key_candidate": "lamina-machine-manual",
                "style_name": "Unico", "variant_name": "Unica", "product_type_key": "ai-unclassified",
            },
        }
        stale = client.post(
            review_url, headers={**machine_headers, "Idempotency-Key": "intake-stale-review-01"},
            json={**manual_body, "expected_version": draft["version"] + 9},
        )
        assert stale.status_code == 409
        assert stale.json()["error"]["details"]["reason"] == "version_mismatch"
        manual_response = client.post(
            review_url, headers={**machine_headers, "Idempotency-Key": "intake-manual-proposal-01"},
            json=manual_body,
        )
        assert manual_response.status_code == 200, manual_response.text
        manual = manual_response.json()["data"]
        assert manual["proposal_source"] == "manual"
        assert manual["ai"]["status"] == "manual"

        version = manual["version"]
        for role, idem in (("hero", "intake-assign-hero-01"), ("detail", "intake-assign-detail-01")):
            assigned = client.post(
                review_url, headers={**machine_headers, "Idempotency-Key": idem},
                json={"expected_version": version, "action": "assign_media",
                      "params": {"media_id": media_id, "variant_id": "manual-variant", "role": role}},
            )
            assert assigned.status_code == 200, assigned.text
            version = assigned.json()["data"]["version"]

        validated = client.post(
            f"{session_url}/validate",
            headers={**machine_headers, "Idempotency-Key": "intake-validate-01"},
            json={"expected_version": version},
        )
        assert validated.status_code == 200, validated.text
        validation = validated.json()["data"]
        assert validation["diagnostics"]["errors"] == []
        applied = client.post(
            f"{session_url}/apply",
            headers={**machine_headers, "Idempotency-Key": "intake-apply-01"},
            json={"expected_version": validation["version"], "warnings_confirmed": True},
        )
        assert applied.status_code == 200, applied.text
        assert applied.json()["data"]["status"] == "applied"
        assert applied.json()["data"]["product_key"] == "lamina-machine-manual"

        assert_single_durable_apply(stack.runtime.database)
        _check_product_query(client, identity, machine_headers)

    assert stack.transport.calls == []

    maintenance_root = tmp_path / "maintenance"
    maintenance_root.mkdir()
    maintenance_stack = Stack(maintenance_root, enable_writes=False)
    identity.scopes = frozenset({"intake.read", "intake.write"})
    maintenance_app = build_machine_app(maintenance_stack.runtime, maintenance_stack.transport)
    with TestClient(maintenance_app) as client:
        created = client.post(
            url, headers={**machine_headers, "Idempotency-Key": "intake-maintenance-01"},
            data={"description": "Synthetic producto"},
            files=[("files", ("hero.png", _png(), "image/png"))],
        )
        assert created.status_code == 200, created.text
        blocked_session = created.json()["data"]["session_id"]
        blocked_url = f"/machine/v1/intake/sessions/{blocked_session}"
        blocked_draft = client.get(blocked_url, headers=machine_headers).json()["data"]
        blocked_media_id = blocked_draft["media"]["assets"][0]["media_id"]
        blocked_review_url = f"{blocked_url}/review/actions"
        blocked_manual = client.post(
            blocked_review_url,
            headers={**machine_headers, "Idempotency-Key": "maintenance-manual-01"},
            json={"expected_version": blocked_draft["version"], "action": "create_manual_proposal",
                  "params": {"name_es": "Lamina", "product_key_candidate": "maintenance-lamina",
                             "style_name": "Unico", "variant_name": "Unica",
                             "product_type_key": "ai-unclassified"}},
        )
        assert blocked_manual.status_code == 200, blocked_manual.text
        blocked_version = blocked_manual.json()["data"]["version"]
        for role, idem in (("hero", "maintenance-hero-01"), ("detail", "maintenance-detail-01")):
            assigned = client.post(
                blocked_review_url, headers={**machine_headers, "Idempotency-Key": idem},
                json={"expected_version": blocked_version, "action": "assign_media",
                      "params": {"media_id": blocked_media_id, "variant_id": "manual-variant", "role": role}},
            )
            assert assigned.status_code == 200, assigned.text
            blocked_version = assigned.json()["data"]["version"]
        blocked_validation = client.post(
            f"{blocked_url}/validate", headers={**machine_headers, "Idempotency-Key": "maintenance-validate-01"},
            json={"expected_version": blocked_version},
        )
        assert blocked_validation.status_code == 200, blocked_validation.text
        denied = client.post(
            f"{blocked_url}/apply", headers={**machine_headers, "Idempotency-Key": "maintenance-apply-01"},
            json={"expected_version": blocked_validation.json()["data"]["version"],
                  "warnings_confirmed": True},
        )
        assert denied.status_code == 403
        assert denied.json()["error"]["details"]["reason"] == "maintenance_read_only"


def _check_product_query(client, identity, headers):
    root = "/machine/v1/product-query/"
    key = "lamina-machine-manual"

    def get(path, **params):
        return client.get(root + path, params=params, headers=headers)

    for old in ("catalog.read", "channel.read", "product.facts.read", "product.packaging.read"):
        identity.scopes = frozenset({old})
        assert get("details", keys=key).status_code == 403
        assert "product_query" not in client.get("/machine/v1/capabilities", headers=headers).json()["data"]["schemas"]
    identity.scopes = frozenset({"product.read"})
    baseline = None
    for role in Role:
        identity.role = role
        assert validate_scopes(identity.scopes, role) == identity.scopes
        discovery = client.get("/machine/v1/capabilities", headers=headers).json()["data"]
        assert set(discovery["schemas"]["product_query"]) == {"search", "details", "preview"}
        response = get("details", keys=key)
        assert response.status_code == 200, response.text
        detail = response.json()["data"]["items"][0]
        assert baseline is None or baseline == detail
        baseline = detail
        for forbidden in ("source_description", "Lamina decorativa de prueba", "created_by",
                          "account_key", "cost", "filename", "publish_readiness"):
            assert forbidden not in response.text
        for path in ("source-description", "gallery", "management"):
            assert client.get(f"/machine/v1/products/{key}/{path}", headers=headers).status_code == 403
        assert client.post(f"/machine/v1/products/{key}/management", headers=headers,
                           json={"action": "archive"}).status_code == 403
        identity.scopes = frozenset({"product.facts.read"})
        facts = client.get(f"/machine/v1/products/{key}/structure/facts", headers=headers)
        assert facts.status_code == 200 and "source_description" not in facts.text
        identity.scopes = frozenset({"product.read"})
    variant = detail["styles"][0]["variants"][0]
    sku = variant["internal_sku"]
    assert sku and detail["hero_versions"] and variant["detail_sha256s"]
    found = get("search", sku=sku, status="active", q="LAMINA", limit=1)
    assert found.status_code == 200, found.text
    assert found.json()["data"]["items"][0]["matched_variant_id"] == variant["variant_id"]
    assert get("search", status="archived").json()["data"]["total"] == 0
    assert get("search", sku="missing-sku").json()["data"]["items"] == []
    digest = detail["gallery"][0]["sha256"]
    preview = get("preview", product_key=key, sha256=digest)
    assert preview.status_code == 200, preview.content[:150]
    assert preview.headers["content-type"] == "image/webp" and preview.content[8:12] == b"WEBP"
    assert get("preview", product_key="missing", sha256=digest).status_code == 404
    assert get("preview", product_key=key, sha256=digest, rendition="original").status_code == 400
    for keys in ("", key + "," + key, ",".join(map(str, range(21)))):
        assert get("details", keys=keys).status_code == 400
    assert get("details", keys=key + ",missing").status_code == 404
    for invalid in (dict(limit=101), dict(offset=-1), dict(status="any"), dict(q=["a", "b"])):
        assert get("search", **invalid).status_code == 400
    identity.scopes = frozenset({"product.read", "product.read.v2"})
    identity.role = Role.VIEWER
    response = get("details", keys=key)
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    item = response.json()["data"]["items"][0]
    assert item["product"]["source_description"] == "Lamina decorativa de prueba"
    assert "business" not in item
    assert get("details", keys=key, period="2099-12").status_code == 400
    _check_mcp(client, identity, headers, key, digest)
    identity.role = Role.ADMIN


def _check_mcp(client, identity, headers, key, digest):
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    path = "/machine/v1/mcp"
    assert client.post(path, json={}).status_code == 401
    assert client.get(path, headers=headers).status_code == 405
    assert client.post(path, headers={**headers, "Origin":"https://invalid.example"}, json={}).status_code == 403
    assert client.post(path, headers=headers, content=b"x"*32769).status_code == 413
    identity.scopes = frozenset({"channel.read"})
    assert client.post(path, headers=headers, json={}).status_code == 403
    identity.scopes = frozenset({"product.read"})

    async def exercise():
        transport = httpx.ASGITransport(app=client.app, client=("testclient", 1))
        async with httpx.AsyncClient(transport=transport, headers=headers) as http:
            async with streamable_http_client("http://machine.internal"+path, http_client=http,
                                              terminate_on_close=False) as (rx, tx, _):
                async with ClientSession(rx, tx) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    assert {t.name for t in tools} == {"product_search","product_get","product_batch_get","product_image","product_help"}
                    assert all(t.annotations.readOnlyHint for t in tools)
                    guide = await session.call_tool("product_help", {})
                    assert not guide.isError and not any(guide.structuredContent["permissions"].values())
                    assert next(t for t in tools if t.name == "product_get").outputSchema["required"] == ["product_key","revision_id"]
                    result = await session.call_tool("product_search", {"query":"lamina"})
                    assert not result.isError and result.structuredContent["items"][0]["product_key"] == key
                    result = await session.call_tool("product_get", {"product_key":key, "include":["cost"]})
                    assert result.structuredContent == {"product_key":key,"revision_id":result.structuredContent["revision_id"],
                                                        "cost":{"status":"forbidden"}}
                    result = await session.call_tool("product_batch_get", {"product_keys":[key]})
                    assert "source_description" not in result.structuredContent["items"][0]["product"]
                    result = await session.call_tool("product_image", {"product_key":key, "sha256":digest})
                    assert result.content[0].type=="image" and result.content[0].mimeType=="image/webp"
                    assert (await session.call_tool("product_get", {"product_key":"absent"})).isError
                    assert (await session.call_tool("product_batch_get", {"product_keys":[key,key]})).isError
                    assert (await session.call_tool("product_search", {"limit":101})).isError

                    identity.role = Role.ADMIN
                    identity.scopes |= {"product.read.v2", "product.mcp.copy"}
                    assert len((await session.list_tools()).tools) == 8
                    capabilities = await session.call_tool("product_edit_capabilities", {"product_key":key})
                    assert not capabilities.isError, capabilities
                    assert capabilities.structuredContent["permissions"]["product.mcp.copy"]
                    assert all(f["required_scope"] == "product.mcp.copy" for f in capabilities.structuredContent["fields"])
                    detail = (await session.call_tool("product_get", {"product_key":key})).structuredContent
                    proposal = dict(product_key=key, expected_revision_id=detail["revision_id"],
                                    change_reason="Corrección", changes=[dict(kind="name",value="Lámina nueva")])
                    preview = await session.call_tool("product_edit_preview", {"proposal":proposal})
                    assert not preview.isError, preview
                    code = preview.structuredContent["confirmation_id"]
                    async def apply(body):
                        return await session.call_tool("product_edit_apply", {"proposal": body, "confirmation_id":code})
                    assert (await apply(dict(proposal,change_reason="Otra"))).isError
                    identity.scopes -= {"product.mcp.copy"}
                    assert (await apply(proposal)).isError
                    identity.scopes |= {"product.mcp.copy"}
                    saved = await apply(proposal)
                    assert not saved.isError, saved
                    assert (await apply(proposal)).structuredContent["replayed"]
                    new = (await session.call_tool("product_get", {"product_key":key})).structuredContent
                    assert new["revision_id"] == saved.structuredContent["revision_id"] != detail["revision_id"]
                    assert (await session.call_tool("product_edit_preview", {"proposal":proposal})).isError
                    identity.scopes |= {"product.mcp.status"}
                    for action in ("archive", "restore", "resume"):
                        body = dict(proposal, expected_revision_id=new["revision_id"],
                                    changes=[dict(kind="status", action=action)])
                        preview = await session.call_tool("product_edit_preview", {"proposal":body})
                        assert not preview.isError, (action, preview)
                        code = preview.structuredContent["confirmation_id"]
                        response = await apply(body)
                        assert not response.isError, (action, response)
                        new = response.structuredContent

                    identity.scopes |= {"product.structure.read", "product.structure.write", "product.sizes.write"}
                    async def structure(tool, **params):
                        result = await session.call_tool("structure_" + tool, params)
                        assert not result.isError, result
                        return result.structuredContent
                    opts = await structure("options", product_key=key)
                    assert all(opts["permissions"].values())
                    source = opts["styles"][0]["variants"][0]
                    size_body = dict(product_key=key, expected_revision_id=opts["revision_id"], kind="sizes",
                                     sizes=["M"], source_variant_ids=[source["variant_id"]], hero_version_id="sample")
                    check = await structure("preview", proposal=size_body)
                    assert check["retiring"] == ([source] if source["size"] is None else [])
                    body = dict(product_key=key, expected_revision_id=opts["revision_id"], kind="style",
                                name_es="Nuevo", variant_name_es="Nueva", change_reason="Prueba",
                                dimensions={"color":"Azul"},media_sha256=[digest])
                    preview = await structure("preview", proposal=body)
                    args = dict(proposal=body, confirmation_id=preview["confirmation_id"])
                    identity.scopes -= {"product.structure.write"}
                    assert (await session.call_tool("structure_apply", args)).isError
                    identity.scopes |= {"product.structure.write"}
                    created = await structure("apply", **args)
                    assert created["internal_sku"]
                    assert (await structure("apply", **args))["replayed"]
                    addition = dict(product_key=key, expected_revision_id=created["revision_id"], kind="variant",
                                    style_id=created["style_id"], name_es="Verde", dimensions={"color":"Verde"},
                                    media_sha256=[digest], change_reason="Prueba")
                    check = await structure("preview", proposal=addition)
                    added = await structure("apply", proposal=addition, confirmation_id=check["confirmation_id"])
                    assert added["internal_sku"] != created["internal_sku"]
                    await _check_operations(session, identity, key, digest)

    client.portal.call(exercise)


async def _check_operations(session, identity, key, digest):
    import base64
    from hashlib import sha256
    from test_intake_production_composition import _png

    async def tool(name, **args):
        result = await session.call_tool(name, args)
        assert not result.isError, (name, result)
        return result.structuredContent

    async def change(name, **args):
        preview = await tool(name, **args)
        return await tool(name, **args, confirmation_id=preview["confirmation_id"])

    assert (await session.call_tool("image_original", dict(product_key=key, digest=digest))).isError
    identity.scopes |= {"product.mcp.media.read", "product.media.write", "product.mcp.measurements",
                        "product.packaging.read", "product.packaging.write", "intake.read", "intake.write"}
    for topic in ("media", "measurements", "packaging", "intake"):
        assert all((await tool("product_help", topic=topic))["operation_permissions"].values())
    raw = await tool("image_original", product_key=key, digest=digest)
    assert sha256(base64.b64decode(raw["data"])).hexdigest() == digest
    picture = _png(color=(70, 20, 101))
    img = dict(sha256=sha256(picture).hexdigest(), mime="image/png")
    for start in range(0, len(picture), 3000):
        staged = await tool("image_stage", digest=img["sha256"], total=len(picture), offset=start,
                            data=base64.b64encode(picture[start:start+3000]).decode())
    assert staged["complete"]
    upload = await change("gallery_upload", product_key=key, images=[img])
    assert upload["completed"] == 1, upload
    workspace = await tool("media_workspace", product_key=key)
    version = workspace["heroes"][0]["hero_version_id"]
    await tool("media_workspace", product_key=key, hero_version_id=version)
    await change("hero_change", product_key=key, proposal=dict(action="create_draft", version_name="Nueva"))
    w = workspace["workspace"]
    await change("detail_change", product_key=key, proposal=dict(action="set_ordered",
                 source_revision_id=w["revision_id"], source_revision_number=w["revision_number"],
                 variant_id=w["styles"][0]["variants"][0]["variant_id"], sha256s=[digest]))
    options = await tool("measurement_options", product_key=key)
    sku = options["sku_options"][0]["internal_sku"]
    record = dict(record_key="sample", sku_refs=[sku], size_label="M", measurement_type="flat",
                  values=[dict(dimension="width", label_es="Ancho", unit="cm", minimum="30", maximum="31")])
    await change("measurement_change", product_key=key, expected_revision_id=options["revision_id"],
                 change_reason="Medición", records=[record])
    packs = await tool("packaging_list", product_key=key)
    await change("packaging_change", product_key=key, proposal=dict(kind="uniform", units_per_sale=2,
                 internal_skus=[sku], hero_version_id=version, expected_version=0,
                 expected_product_revision_id=packs["current_product_revision_id"], base_unit_confirmed=True))
    created = await tool("intake_create", request_id="manual1", description="Lámina de prueba", images=[img])
    sid = created["session_id"]
    draft = await tool("intake_get", session_id=sid)
    mid = draft["media"]["assets"][0]["media_id"]
    assert (await tool("intake_image", session_id=sid, media_id=mid))["sha256"] == img["sha256"]
    assert (await session.call_tool("intake_review", dict(session_id=sid, expected_version=draft["version"],
            request_id="denied", action="switch_product_type", params={}))).isError
    draft = await tool("intake_review", session_id=sid, expected_version=draft["version"], request_id="manual2",
                       action="create_manual_proposal", params=dict(name_es="Lámina de prueba",
                       product_key_candidate="lamina-mcp-test", style_name="Unico", variant_name="Unica",
                       product_type_key="ai-unclassified"))
    for role in ("hero", "detail"):
        draft = await tool("intake_review", session_id=sid, expected_version=draft["version"], request_id=role,
                           action="assign_media", params=dict(media_id=mid, variant_id="manual-variant", role=role))
    validated = await tool("intake_validate", session_id=sid, expected_version=draft["version"], request_id="manual3")
    applied = await change("intake_apply", session_id=sid, expected_version=validated["version"], warnings_confirmed=True)
    assert applied["product_key"] == "lamina-mcp-test"
