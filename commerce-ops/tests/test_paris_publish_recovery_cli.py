from dataclasses import dataclass, field, replace
from types import SimpleNamespace

import pytest

from commerce_ops.application.channel.plans import ListingContent
from commerce_ops.application.contracts import ExecutionContext, Role, Source, capabilities_for_role
from commerce_ops.application.contracts.errors import InvalidArgumentError
from commerce_ops.cli.paris_publish_recovery import LOGISTICS_ATTRIBUTES, _logistics, run_action


@dataclass
class Member:
    sale_key: str


@dataclass
class Plan:
    plan_id: str = "synthetic-recovery"
    status: SimpleNamespace = field(default_factory=lambda: SimpleNamespace(value="draft"))
    content: ListingContent = field(default_factory=lambda: ListingContent(category_id="cat", title="title", description="desc",
        attributes={"existing": "keep"}))
    members: tuple = (Member("synthetic-sku"),)
    hero_version_refs: tuple = ("synthetic-hero",)


def test_patch_logistics_only_updates_four_attributes_and_preserves_listing_facts(tmp_path):
    path = tmp_path / "logistics.json"
    path.write_text('{"length_cm":10,"width_cm":11,"height_cm":12,"weight_g":500}', encoding="utf-8")
    source = Plan()
    saved = {}
    class Commands:
        def update_plan_draft(self, context, **kwargs):
            saved.update(kwargs)
            return replace(source, content=kwargs["content"])
    ctx = ExecutionContext(actor="synthetic-admin", source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN), idempotency_key="patch-key")
    result = run_action(SimpleNamespace(action="patch-logistics", logistics_file=str(path), plan_id=source.plan_id),
        recovery=SimpleNamespace(preview=lambda *_: {"source_fingerprint": "synthetic"}),
        commands=Commands(), payload_composer=None,
        query=SimpleNamespace(get_plan=lambda *_: source), plan_checks=None, context=ctx)
    attrs = saved["content"].attributes
    assert attrs["existing"] == "keep"
    assert {key: attrs[uuid] for key, uuid in LOGISTICS_ATTRIBUTES.items()} == {
        "length_cm": "10", "width_cm": "11", "height_cm": "12", "weight_g": "500"}
    assert saved["members"] == source.members
    assert saved["hero_version_refs"] == source.hero_version_refs
    assert result["plan_id"] == source.plan_id


@pytest.mark.parametrize("text", [
    '{"length_cm":1,"width_cm":2,"height_cm":3}',
    '{"length_cm":1,"width_cm":2,"height_cm":3,"weight_g":4,"price":99}',
    '{"length_cm":0,"width_cm":2,"height_cm":3,"weight_g":4}',
    '{"length_cm":true,"width_cm":2,"height_cm":3,"weight_g":4}',
])
def test_logistics_rejects_missing_extra_nonpositive_and_boolean_values(tmp_path, text):
    path = tmp_path / "bad.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(InvalidArgumentError):
        _logistics(str(path))


def test_cli_builds_real_channel_services_from_synthetic_runtime(tmp_path):
    from test_channel_composition import _open_root
    from commerce_ops.cli.paris_publish_recovery import build_services
    from commerce_ops.web.api import ChannelApiServices
    runtime = _open_root(tmp_path)
    services = build_services(runtime)
    assert isinstance(services, ChannelApiServices)
    assert callable(services.commands.confirm_plan)
    assert callable(services.commands.update_plan_draft)
    assert callable(services.payload_composer.compose)
    assert callable(services.plan_checks.run)


def test_application_dtos_serialize_as_structured_json_not_strings():
    import json
    from commerce_ops.application.channel.payload import ComposedPlanPayloads
    from commerce_ops.cli.paris_publish_recovery import _json_value
    assert "items" in ComposedPlanPayloads.__dataclass_fields__
    rendered = json.loads(json.dumps(_json_value({"dto": SimpleNamespace(to_public=lambda: {"sku": "synthetic"})})))
    assert rendered == {"dto": {"sku": "synthetic"}}


def test_recovery_metadata_timestamps_serialize_without_losing_structure():
    import json
    from datetime import datetime, timezone
    from commerce_ops.cli.paris_publish_recovery import _json_value
    value = {"recovery": {"created_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}}
    assert json.loads(json.dumps(_json_value(value))) == {"recovery": {"created_at": "2026-01-01T00:00:00+00:00"}}
