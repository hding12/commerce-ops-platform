"""Text-only listing copy Application and HTTP contract tests (synthetic data only)."""

from __future__ import annotations

import datetime as dt
from dataclasses import replace
from typing import Any

import pytest

from commerce_ops.application.ai import AiCapability, AiRunResult, AiRunStatus, ProfileSnapshot, ProviderKind
from commerce_ops.application.channel.accounts import Channel, ChannelAccount, ChannelAccountStatus
from commerce_ops.application.channel.adapter import AttributeSchemaResult, CategoryAttribute
from commerce_ops.application.channel.listing_copy import ChannelListingCopyService, ListingCopySuggestion
from commerce_ops.application.channel.optional_attributes import OptionalAttributeInputSnapshot
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 10, 15, tzinfo=UTC)
SECRET_SOURCE = "INTERNAL_SOURCE_DESCRIPTION_SHOULD_NEVER_LEAVE"


def _profile() -> ProfileSnapshot:
    return ProfileSnapshot(
        profile_key="listing-copy", task_type="listing-copy", provider_kind=ProviderKind.OPENAI_COMPATIBLE,
        base_url="https://example.invalid/v1", model="test-model", prompt_version="listing-copy.es-cl.v1",
        schema_version="listing-copy.v1", capabilities=(AiCapability.TEXT,), parameters={}, credential_ref="test.invalid",
    )


def _account(channel: Channel = Channel.MERCADO_LIBRE) -> ChannelAccount:
    return ChannelAccount(channel=channel, channel_account_key="acct-test", display_name="Test",
                          credential_ref="credential.never-send", status=ChannelAccountStatus.ENABLED,
                          config_profile={}, created_at=NOW)


def _context(*caps: Capability) -> ExecutionContext:
    return ExecutionContext(actor="tester", source=Source.WEB, capabilities=frozenset(caps))


class Inputs:
    def __init__(self, *, facts: list[dict[str, Any]] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.context = {"product": {"product_name": "Pack 12 diseños (stale)", "facts": facts or [
            {"field": "material", "value": "Microfibra"},
            {"field": "dimensions.length", "value": "35 cm"},
            {"field": "dimensions.width", "value": "55 cm"},
            {"field": "internal_sku", "value": "SKU-SECRET"},
            {"field": "source_description", "value": SECRET_SOURCE},
        ]}, "variants": [
            {"variant_key": "v1", "style_name": "Árboles navideños", "dimensions": {"color": "Rojo", "size": "M"}},
            {"variant_key": "v2", "style_name": "Regalos", "dimensions": {"color": "Azul", "size": "L"}},
        ]}

    def load_text(self, context: object, *, product_key: str, source_revision_id: str,
                  hero_version_id: str | None = None) -> OptionalAttributeInputSnapshot:
        self.calls.append({"product_key": product_key, "source_revision_id": source_revision_id})
        return OptionalAttributeInputSnapshot(source_revision_id, "unused", self.context, (), SECRET_SOURCE)


class Catalog:
    def attribute_schema(self, account: object, category_id: str) -> AttributeSchemaResult:
        return AttributeSchemaResult(category_id=category_id, attributes=(
            CategoryAttribute(attribute_id="MATERIAL", name="Material", domain=("Algodón", "Poliéster")),
        ))


class AI:
    def __init__(self, proposal: dict[str, Any] | None = None) -> None:
        self.calls = []
        self.proposal = proposal or {"title": "Set de organizadores de microfibra", "description": "Organizadores textiles de microfibra.", "warnings": []}

    def run(self, request: Any, *, timeout_seconds: float) -> AiRunResult:
        self.calls.append((request, timeout_seconds))
        return AiRunResult(run_id=request.run_id, profile=request.profile, status=AiRunStatus.SUCCESS,
                           proposal=self.proposal, started_at=NOW, finished_at=NOW)


class Packaging:
    def __init__(self, item: dict[str, Any]) -> None:
        self.item = item

    def list(self, product_key: str, context: object) -> dict[str, Any]:
        return {"product_key": product_key, "current_product_revision_id": "rev-1", "items": [self.item]}


class Assignment:
    def __init__(self, product_key: str, variant_key: str) -> None:
        self.product_key, self.variant_key = product_key, variant_key


class Assignments:
    def get_by_internal_sku(self, sku: str) -> Assignment:
        return Assignment("p1", {"sku1": "v1", "sku2": "v2"}[sku])


def _service(ai: AI | None = None, *, inputs: Inputs | None = None, packaging: object | None = None) -> tuple[ChannelListingCopyService, AI, Inputs]:
    model = ai or AI()
    source = inputs or Inputs()
    service = ChannelListingCopyService(
        ai=model, profile=_profile(), catalog=Catalog(), inputs=source,
        packaging=packaging, sku_assignments=Assignments() if packaging else None,
        run_id_factory=lambda now: "run-test", clock=lambda: NOW,
    )
    return service, model, source


def test_official_facts_are_projected_without_raw_description_or_internal_identity() -> None:
    service, ai, _ = _service()
    result = service.suggest(_account(), _context(Capability.READ, Capability.AI_INVOKE),
                             product_key="p1", source_revision_id="rev-1", category_id="cat-1")
    assert result.title == "Set de organizadores de microfibra"
    request, _ = ai.calls[0]
    assert request.media == ()
    assert "标题最多60个字符" in request.prompt
    assert "50-55个字符" in request.prompt
    assert "不得包含 Markdown" in request.prompt
    assert request.context["title_constraints"] == {
        "maximum_characters": 60, "preferred_characters": [50, 55],
        "plain_text_only": True, "no_markdown_or_line_breaks": True,
    }
    assert request.context["category"] == {
        "category_id": "cat-1", "attribute_definitions": [{"attribute_id": "MATERIAL", "name": "Material"}],
    }
    assert SECRET_SOURCE not in repr(request.context)
    assert "SKU-SECRET" not in repr(request.context)
    assert "credential.never-send" not in repr(request.context)
    assert request.context["product"]["facts"][:3] == [
        {"field": "material", "value": "Microfibra"},
        {"field": "dimensions.length", "value": "35 cm"},
        {"field": "dimensions.width", "value": "55 cm"},
    ]


def test_listing_copy_prompt_varies_phrasing_without_adding_unverified_facts() -> None:
    service, ai, _ = _service()
    service.suggest(_account(), _context(Capability.READ, Capability.AI_INVOKE),
                    product_key="p1", source_revision_id="rev-1", category_id="cat-1")
    request, _ = ai.calls[0]
    assert "句式" in request.prompt
    assert "关键词顺序" in request.prompt
    assert "搜索意图" in request.prompt
    assert "不得改变或补充事实" in request.prompt
    assert request.context["product"]["facts"] == [
        {"field": "material", "value": "Microfibra"},
        {"field": "dimensions.length", "value": "35 cm"},
        {"field": "dimensions.width", "value": "55 cm"},
    ]


def test_listing_copy_is_requested_again_for_each_store_without_store_identity_in_model_context() -> None:
    service, ai, _ = _service()
    context = _context(Capability.READ, Capability.AI_INVOKE)
    service.suggest(_account(), context, product_key="p1", source_revision_id="rev-1", category_id="cat-1")
    second = replace(_account(), channel_account_key="acct-other", display_name="Different Store")
    service.suggest(second, context, product_key="p1", source_revision_id="rev-1", category_id="cat-1")
    assert len(ai.calls) == 2
    for request, _ in ai.calls:
        assert "acct-test" not in repr(request.context)
        assert "acct-other" not in repr(request.context)
        assert "Different Store" not in repr(request.context)


def test_long_formal_description_empty_values_and_boolean_facts_are_safe() -> None:
    long_description = "Descripción formal" * 500
    inputs = Inputs(facts=[
        {"field": "description", "value": long_description},
        {"field": "empty_note", "value": "   "},
        {"field": "has_cover", "value": False},
        {"field": "native_bundle_contents", "value": "6 fundas, 8 piezas"},
    ])
    service, ai, _ = _service(inputs=inputs)
    service.suggest(_account(), _context(Capability.READ, Capability.AI_INVOKE),
                    product_key="p1", source_revision_id="rev-1", category_id="cat-1")
    request, _ = ai.calls[0]
    facts = request.context["product"]["facts"]
    assert {"field": "description", "value": long_description} in facts
    assert {"field": "has_cover", "value": False} in facts
    assert not any(fact["field"] == "empty_note" for fact in facts)


def test_no_formal_facts_are_invented_by_application_and_output_is_bounded() -> None:
    ai = AI({"title": "x" * 61, "description": "Descripción", "warnings": []})
    service, _, _ = _service(ai)
    with pytest.raises(InvalidArgumentError) as error:
        service.suggest(_account(), _context(Capability.READ, Capability.AI_INVOKE),
                        product_key="p1", source_revision_id="rev-1", category_id="cat-1")
    assert error.value.details == {
        "field": "title", "reason": "too_long", "title_length": 61, "max_length": 60,
    }


@pytest.mark.parametrize("title", ["**bold title**", "Título\ncon salto"])
def test_title_markdown_and_line_breaks_are_rejected_without_echoing_content(title: str) -> None:
    ai = AI({"title": title, "description": "Descripción", "warnings": []})
    service, _, _ = _service(ai)
    with pytest.raises(InvalidArgumentError) as error:
        service.suggest(_account(), _context(Capability.READ, Capability.AI_INVOKE),
                        product_key="p1", source_revision_id="rev-1", category_id="cat-1")
    assert error.value.details["reason"] == "model_output_invalid"
    assert title not in str(error.value)


def test_spanish_warning_does_not_block_valid_listing_copy() -> None:
    ai = AI({"title": "Organizador de microfibra", "description": "Organizador textil.",
             "warnings": ["Confirme las medidas antes de publicar."]})
    service, _, _ = _service(ai)
    result = service.suggest(_account(), _context(Capability.READ, Capability.AI_INVOKE),
                             product_key="p1", source_revision_id="rev-1", category_id="cat-1")
    assert result.warnings == ("Confirme las medidas antes de publicar.",)


def test_uniform_pack_uses_selected_package_variant_scope_and_not_variant_count_as_units() -> None:
    item = {"kind": "uniform", "packaging_id": "pack-current", "product_key": "p1",
            "units_per_sale": 3, "internal_skus": ["sku1"], "active": True, "version": 4,
            "unit_basis_revision_id": "rev-1"}
    service, ai, _ = _service(packaging=Packaging(item))
    result = service.suggest(_account(), _context(Capability.READ, Capability.AI_INVOKE),
                             product_key="p1", source_revision_id="rev-1", category_id="cat-1",
                             packaging_id="pack-current", packaging_version=4)
    assert result.packaging_version == 4
    request, _ = ai.calls[0]
    assert len(request.context["selected_variants"]) == 1
    assert request.context["current_packaging"]["units_per_sale"] == 3
    assert "internal_skus" not in repr(request.context)


def test_fixed_bundle_projects_verified_components_and_rejects_partial_variant_selection() -> None:
    item = {"kind": "fixed_bundle", "packaging_id": "bundle-current", "product_key": "p1",
            "name": "Combo azul y rojo", "units_per_sale": 5,
            "internal_skus": ["sku1", "sku2"], "components": [
                {"internal_sku": "sku1", "quantity": 2},
                {"internal_sku": "sku2", "quantity": 3},
            ], "active": True, "version": 2, "unit_basis_revision_id": "rev-1"}
    service, ai, _ = _service(packaging=Packaging(item))
    result = service.suggest(_account(), _context(Capability.READ, Capability.AI_INVOKE),
                             product_key="p1", source_revision_id="rev-1", category_id="cat-1",
                             packaging_id="bundle-current", packaging_version=2)
    assert result.packaging_id == "bundle-current"
    request, _ = ai.calls[0]
    assert request.context["current_packaging"]["components"] == [
        {"item": {"style_name": "Árboles navideños", "dimensions": {"color": "Rojo", "size": "M"}}, "quantity": 2},
        {"item": {"style_name": "Regalos", "dimensions": {"color": "Azul", "size": "L"}}, "quantity": 3},
    ]
    assert "sku1" not in repr(request.context) and "sku2" not in repr(request.context)

    rejected_ai = AI()
    rejected, _, _ = _service(rejected_ai, packaging=Packaging(item))
    with pytest.raises(InvalidArgumentError):
        rejected.suggest(_account(), _context(Capability.READ, Capability.AI_INVOKE),
                         product_key="p1", source_revision_id="rev-1", category_id="cat-1",
                         packaging_id="bundle-current", packaging_version=2, variant_keys=["v1"])
    assert rejected_ai.calls == []


def test_default_single_item_does_not_promote_formal_bundle_conflict_to_multi_pack() -> None:
    inputs = Inputs(facts=[{"field": "native_bundle_contents", "value": "6 fundas, 8 piezas"}])
    service, ai, _ = _service(inputs=inputs)
    service.suggest(_account(), _context(Capability.READ, Capability.AI_INVOKE),
                    product_key="p1", source_revision_id="rev-1", category_id="cat-1")
    request, _ = ai.calls[0]
    assert request.context["current_packaging"] == {"kind": "single_item", "units_per_sale": 1}
    assert request.context["product"]["facts"] == [{"field": "native_bundle_contents", "value": "6 fundas, 8 piezas"}]
    assert "默认每单一件实物" in request.prompt
    assert "只在 warnings 提醒核实" in request.prompt


@pytest.mark.parametrize("caps", [(), (Capability.READ,)])
def test_authorization_precedes_catalog_and_input_reads(caps: tuple[Capability, ...]) -> None:
    service, ai, inputs = _service()
    with pytest.raises(Exception):
        service.suggest(_account(), _context(*caps), product_key="p1", source_revision_id="rev-1", category_id="cat-1")
    assert not ai.calls and not inputs.calls


def test_stale_packaging_is_rejected_before_ai() -> None:
    item = {"kind": "uniform", "packaging_id": "pack-current", "product_key": "p1",
            "units_per_sale": 3, "internal_skus": ["sku1"], "active": True, "version": 4,
            "unit_basis_revision_id": "rev-1"}
    service, ai, _ = _service(packaging=Packaging(item))
    with pytest.raises(InvalidArgumentError):
        service.suggest(_account(), _context(Capability.READ, Capability.AI_INVOKE),
                        product_key="p1", source_revision_id="rev-1", category_id="cat-1",
                        packaging_id="pack-current", packaging_version=3)
    assert not ai.calls


def test_legacy_variant_identity_with_spaces_is_selected_without_rewriting():
    inputs = Inputs()
    inputs.context["variants"][0]["variant_key"] = "legacy black M"
    service, ai, _ = _service(inputs=inputs)
    service.suggest(_account(), _context(Capability.READ, Capability.AI_INVOKE),
                    product_key="p1", source_revision_id="rev-1", category_id="cat-1",
                    variant_keys=["legacy black M"])
    assert len(ai.calls[0][0].context["selected_variants"]) == 1
    with pytest.raises(InvalidArgumentError):
        service.suggest(_account(), _context(Capability.READ, Capability.AI_INVOKE),
                        product_key="p1", source_revision_id="rev-1", category_id="cat-1",
                        variant_keys=["legacy-black-M"])


@pytest.mark.parametrize("key", [" legacy M", "legacy M ", "legacy\nM", "legacy\tM", ""])
def test_listing_copy_rejects_noncanonical_variant_identity(key):
    from commerce_ops.application.channel.listing_copy import _variant_identity
    with pytest.raises(InvalidArgumentError):
        _variant_identity(key)
