from __future__ import annotations

import pytest

from commerce_ops.application.contracts import Capability, Role
from commerce_ops.application.system.machine_identity import MACHINE_SCOPES, validate_scopes
from commerce_ops.application.system.machine_operations import MACHINE_OPERATIONS, get_machine_operation


def test_new_product_operation_scopes_are_admin_only_and_old_grants_stay_narrow():
    new_scopes = {
        "intake.read", "intake.write", "product.structure.write", "product.media.write",
        "product.source.read", "product.archive", "inventory.cost.write",
    }
    assert new_scopes <= MACHINE_SCOPES
    assert validate_scopes(new_scopes, Role.ADMIN) == new_scopes
    for role in (Role.VIEWER, Role.EDITOR, Role.PUBLISHER):
        with pytest.raises(Exception):
            validate_scopes({"intake.write"}, role)
    assert validate_scopes({"inventory.write"}, Role.EDITOR) == {"inventory.write"}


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
        ("GET", "/machine/v1/products/{product_key}/source-description"): ("products.source_description", "product.source.read"),
        ("GET", "/machine/v1/products/{product_key}/management"): ("products.management_get", "product.archive"),
        ("POST", "/machine/v1/products/{product_key}/management"): ("products.management_archive", "product.archive"),
    }
    for key, (name, scope) in expected.items():
        operation = aliases[key]
        assert operation.name == name
        assert operation.required_scopes == {scope}
    assert get_machine_operation("POST", "/machine/v1/intake/sessions/{session_id}/ai-runs") is None
    assert get_machine_operation("POST", "/machine/v1/products/{product_key}/source-description") is None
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
