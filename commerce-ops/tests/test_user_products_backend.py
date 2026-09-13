from __future__ import annotations

import pytest

from commerce_ops.application.channel.adapter import AccountCheckResult, CategoryAttribute


@pytest.mark.parametrize("model", [None, "legacy", "user_product"])
def test_account_check_publishing_model_contract(model: str | None) -> None:
    result = AccountCheckResult(ok=True, publishing_model=model)
    assert result.to_public()["publishing_model"] == model


def test_account_check_rejects_unknown_publishing_model() -> None:
    with pytest.raises(Exception):
        AccountCheckResult(ok=True, publishing_model="guess")  # type: ignore[arg-type]


def test_category_hierarchy_is_optional_and_preserved() -> None:
    attribute = CategoryAttribute(attribute_id="COLOR", hierarchy="CHILD_PK")
    assert attribute.to_public()["hierarchy"] == "CHILD_PK"
    assert "hierarchy" not in CategoryAttribute(attribute_id="BRAND").to_public()


def test_family_checks_use_official_hierarchy_and_allow_flattened_variants():
    from types import SimpleNamespace
    from copy import deepcopy
    from commerce_ops.adapters.channel.production_validation import MercadoProductionPayloadValidator
    from commerce_ops.application.channel.accounts import Channel
    from commerce_ops.application.channel.adapter import AttributeSchemaResult
    from commerce_ops.application.contracts.errors import InvalidArgumentError
    schema = AttributeSchemaResult(category_id='MLC1', attributes=(
        CategoryAttribute(attribute_id='BRAND', hierarchy='PARENT_PK'),
        CategoryAttribute(attribute_id='MODEL', hierarchy='PARENT_PK'),
        CategoryAttribute(attribute_id='COLOR', hierarchy='CHILD_PK'),
        CategoryAttribute(attribute_id='SIZE', hierarchy='CHILD_PK'),
    ))
    adapter = SimpleNamespace(get_attribute_schema=lambda *args: schema)
    validator = MercadoProductionPayloadValidator({Channel.MERCADO_LIBRE: adapter})
    account = SimpleNamespace(channel=Channel.MERCADO_LIBRE)
    docs = [{'family_name':'Family','category_id':'MLC1','condition':'new', 'attributes':[
        {'id':'BRAND','value_name':'Generic'}, {'id':'MODEL','value_name':'Shared'},
        {'id':'COLOR','value_name':color}, {'id':'SIZE','value_name':'M'},
        {'id':'SELLER_SKU','value_name':f'SKU-{i}'}]} for i,color in enumerate(('Rojo','Azul'))]
    validator.validate_family(account, docs)
    changed = deepcopy(docs)
    changed[1]['attributes'][1]['value_name'] = 'Different'
    with pytest.raises(InvalidArgumentError) as exc:
        validator.validate_family(account, changed)
    assert exc.value.details['cause_codes'] == ['family.parent_values_mismatch']
    changed = deepcopy(docs)
    del changed[1]['attributes'][2]
    with pytest.raises(InvalidArgumentError) as exc:
        validator.validate_family(account, changed)
    assert exc.value.details['cause_codes'] == ['family.child_values_missing']
    changed = deepcopy(docs)
    changed[1]['family_name'] = 'Other'
    with pytest.raises(InvalidArgumentError):
        validator.validate_family(account, changed)


def test_official_prevalidation_rejects_without_jobs_and_replay_does_not_revalidate():
    from test_channel_services import (FakeChannelStore, AllowWriteGate, make_account,
        create_validated_draft, ctx_for, t)
    from commerce_ops.application.channel.services import ChannelCommandService
    from commerce_ops.application.contracts import Role
    from commerce_ops.application.contracts.errors import InvalidArgumentError
    class Validator:
        ok = False
        calls = 0
        def validate(self, account, document):
            self.calls += 1
            return {'ok':self.ok, 'cause_codes':['body.required_fields']}
    store = FakeChannelStore()
    store.save_account(make_account())
    validator = Validator()
    svc = ChannelCommandService(store=store, write_gate=AllowWriteGate(), payload_validator=validator)
    ctx = ctx_for(Role.ADMIN)
    plan = create_validated_draft(svc, ctx, plan_id='prevalidate')
    with pytest.raises(InvalidArgumentError):
        svc.confirm_plan(ctx, plan_id=plan.plan_id, payload_document={'title':'Synthetic'}, at=t(6))
    assert not store._jobs and not store._submissions
    validator.ok = True
    first = svc.confirm_plan(ctx, plan_id=plan.plan_id, payload_document={'title':'Synthetic'}, at=t(6))
    calls = validator.calls
    second = svc.confirm_plan(ctx, plan_id=plan.plan_id, payload_document={'title':'Synthetic'}, at=t(7))
    assert validator.calls == calls
    assert first.jobs == second.jobs


@pytest.mark.parametrize("category", ["MLC1", "MLC2"])
def test_user_product_composer_preserves_shared_and_per_variant_fields(category):
    from test_mercado_payload_composer import make_plan, make_content, mapping
    from commerce_ops.application.channel.plans import ListingMode
    from commerce_ops.adapters.channel.mercado_payload import compose_mercado_publish_document
    plan = make_plan("sku-a", "sku-b", listing_mode=ListingMode.ONE_LISTING_PER_SKU,
        account_config_snapshot={"listing_type_id":"gold_pro", "publishing_model":"user_product"},
        content=make_content(category_id=category, attributes={"BRAND":"Generic", "MODEL":"Shared"},
            variation_attributes={"sku-a":{"COLOR":"Rojo"}, "sku-b":{"COLOR":"Azul"}}))
    docs = [compose_mercado_publish_document(plan=plan, picture_mapping=mapping(plan), internal_sku=sku)
            for sku in ("sku-a", "sku-b")]
    assert docs[0]['family_name'] == docs[1]['family_name'] == plan.content.title
    assert all('title' not in d and 'variations' not in d for d in docs)
    attrs = [{a['id']:a['value_name'] for a in d['attributes']} for d in docs]
    assert [a['COLOR'] for a in attrs] == ['Rojo', 'Azul']
    assert [a['MODEL'] for a in attrs] == ['Shared', 'Shared']
    assert docs[0]['pictures'] != docs[1]['pictures']


def test_production_validation_serializes_frozen_listing_without_mutation():
    import json
    from types import SimpleNamespace
    from commerce_ops.adapters.channel.production_validation import MercadoProductionPayloadValidator
    from commerce_ops.application.channel.accounts import Channel
    from commerce_ops.application.channel.payload import ListingPayload, canonical_json_bytes
    from mercado_ops.adapters.v2.client import MeliClient
    from mercado_ops.adapters.v2.transport import HttpExchange

    sent = []
    class Transport:
        def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
            assert method == "POST" and url.endswith("/items/validate")
            sent.append(json.loads(body_bytes))
            return HttpExchange(200, {}, b'{}')
    client = MeliClient(transport=Transport(),
        token_provider=SimpleNamespace(token_for=lambda ref: "test-token"),
        api_base_url="https://example.invalid")
    adapter = SimpleNamespace(validate_item=lambda account, document:
        client.validate_item(credential_ref="test", payload=document))
    validator = MercadoProductionPayloadValidator({Channel.MERCADO_LIBRE: adapter})
    document = {"family_name": "Familia", "attributes": [
        {"id": "COLOR", "value_name": "Rojo"}], "pictures": [{"id": "picture-1"}]}
    entry = ListingPayload(internal_sku="sku-a", document=document)
    before = canonical_json_bytes(entry.document)
    assert validator.validate(SimpleNamespace(channel=Channel.MERCADO_LIBRE), entry.document)["ok"]
    assert sent == [document]
    assert canonical_json_bytes(entry.document) == before
    with pytest.raises(TypeError):
        entry.document["attributes"][0]["value_name"] = "Azul"
