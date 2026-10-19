from copy import deepcopy

import pytest

from commerce_ops.application.channel.paris_advisory_batches import (
    partition_paris_advisory_context,
    scope_paris_advisory_media,
)


def _context():
    variants = [f"sku-{index:02d}" for index in range(12)]
    return {
        "request": {
            "product_attributes": [
                {"attribute_id": "SAME", "name": "product"},
                {"attribute_id": "P2", "name": "other product field"},
            ],
            "variant_attributes": [
                {"attribute_id": attribute_id, "variant_key": variant_key}
                for variant_key in variants
                for attribute_id in ("SAME", "COLOR")
            ],
        },
        "evidence_ledger": [
            {"evidence_id": "product-same", "attribute_id": "SAME",
             "scope": "product", "variant_key": None},
            {"evidence_id": "variant-same-00", "attribute_id": "SAME",
             "scope": "variant", "variant_key": "sku-00"},
            {"evidence_id": "variant-same-01", "attribute_id": "SAME",
             "scope": "variant", "variant_key": "sku-01"},
            {"evidence_id": "unrequested", "attribute_id": "NOT_REQUESTED",
             "scope": "product", "variant_key": None},
        ],
        "visual_evidence": [
            {"evidence_id": "visual-00", "attribute_id": "COLOR",
             "scope": "variant", "variant_key": "sku-00", "image_position": 1},
            {"evidence_id": "visual-other", "attribute_id": "COLOR",
             "scope": "variant", "variant_key": "sku-other"},
        ],
        "context_evidence": [
            {"evidence_id": "shared-fact", "value": "official fact",
             "eligible_targets": [
                 {"attribute_id": "SAME", "scope": "product", "variant_key": ""},
                 {"attribute_id": "SAME", "scope": "variant", "variant_key": "sku-00"},
                 {"attribute_id": "SAME", "scope": "variant", "variant_key": "sku-01"},
                 {"attribute_id": "P2", "scope": "product", "variant_key": ""},
             ]},
            {"evidence_id": "irrelevant-fact", "value": "irrelevant",
             "eligible_targets": [
                 {"attribute_id": "NOT_REQUESTED", "scope": "product", "variant_key": ""}
             ]},
        ],
        "product": {"facts": [{"field": "material", "value": "cotton"}]},
        "variants": [
            {"variant_key": key, "dimensions": {"size": str(index)}}
            for index, key in enumerate(variants)
        ],
        "images": [{"position": 1, "image_id": "img-1", "variant_keys": variants}],
        "product_context": {"product": {"product_name": "synthetic item"}},
    }


def _target(row, scope):
    return row["attribute_id"], scope, row.get("variant_key")


def test_partitions_product_and_twelve_sku_variant_targets_once_within_limit():
    context = _context()
    batches = partition_paris_advisory_context(context)

    assert [len(batch["request"]["product_attributes"]) +
            len(batch["request"]["variant_attributes"]) for batch in batches] == [2, 16, 8]
    assert all(batch["request"]["product_attributes"] for batch in batches[:1])
    assert all(not batch["request"]["product_attributes"] for batch in batches[1:])
    assert all(not batch["request"]["variant_attributes"] for batch in batches[:1])

    actual = []
    for batch in batches:
        actual.extend(_target(row, "product") for row in batch["request"]["product_attributes"])
        actual.extend(_target(row, "variant") for row in batch["request"]["variant_attributes"])
    expected = [
        (row["attribute_id"], "product", None)
        for row in context["request"]["product_attributes"]
    ] + [
        (row["attribute_id"], "variant", row["variant_key"])
        for row in context["request"]["variant_attributes"]
    ]
    assert actual == expected
    assert len(actual) == len(set(actual))


def test_evidence_is_filtered_by_exact_scope_and_context_targets_are_intersected():
    batches = partition_paris_advisory_context(_context())
    product_batch, first_variant_batch, second_variant_batch = batches

    assert [row["evidence_id"] for row in product_batch["evidence_ledger"]] == ["product-same"]
    assert [row["evidence_id"] for row in first_variant_batch["evidence_ledger"]] == [
        "variant-same-00", "variant-same-01",
    ]
    assert first_variant_batch["evidence_ledger"][0]["scope"] == "variant"
    assert [row["evidence_id"] for row in first_variant_batch["visual_evidence"]] == ["visual-00"]
    assert second_variant_batch["evidence_ledger"] == []

    product_context = product_batch["context_evidence"][0]
    assert product_context["evidence_id"] == "shared-fact"
    assert product_context["value"] == "official fact"
    assert product_context["eligible_targets"] == [
        {"attribute_id": "SAME", "scope": "product", "variant_key": ""},
        {"attribute_id": "P2", "scope": "product", "variant_key": ""},
    ]
    variant_context = first_variant_batch["context_evidence"][0]
    assert variant_context["evidence_id"] == "shared-fact"
    assert variant_context["value"] == "official fact"
    assert variant_context["eligible_targets"] == [
        {"attribute_id": "SAME", "scope": "variant", "variant_key": "sku-00"},
        {"attribute_id": "SAME", "scope": "variant", "variant_key": "sku-01"},
    ]
    assert all(row["evidence_id"] != "irrelevant-fact"
               for batch in batches for row in batch["context_evidence"])


def test_operator_policy_and_completion_feedback_are_clipped_to_exact_batch_target():
    context = _context()
    context["operator_policy"] = [
        {"policy_id": "op-product", "source_type": "operator_policy",
         "attribute_id": "SAME", "scope": "product", "variant_key": ""},
        {"policy_id": "op-sku-00", "source_type": "operator_policy",
         "attribute_id": "SAME", "scope": "variant", "variant_key": "sku-00"},
    ]
    context["completion_feedback"] = [
        {"attribute_id": "SAME", "scope": "product", "variant_key": "",
         "previous_reason": "input_missing", "evidence_ids": ["direct-product"]},
        {"attribute_id": "SAME", "scope": "variant", "variant_key": "sku-00",
         "previous_reason": "no_evidence", "evidence_ids": ["direct-sku-00"]},
    ]

    product_batch, first_variant_batch, _ = partition_paris_advisory_context(context)

    assert [row["policy_id"] for row in product_batch["operator_policy"]] == ["op-product"]
    assert [row["policy_id"] for row in first_variant_batch["operator_policy"]] == ["op-sku-00"]
    assert product_batch["completion_feedback"][0]["evidence_ids"] == ["direct-product"]
    assert first_variant_batch["completion_feedback"][0]["evidence_ids"] == ["direct-sku-00"]


def test_variant_batches_keep_only_related_skus_and_preserve_other_context():
    context = _context()
    batches = partition_paris_advisory_context(context)

    assert batches[0]["variants"] == context["variants"]  # product batch keeps SKU facts as background
    assert batches[0]["variant_context_scope"] == "background_only"
    for batch in batches[1:]:
        expected_keys = {row["variant_key"] for row in batch["request"]["variant_attributes"]}
        assert {row["variant_key"] for row in batch["variants"]} == expected_keys
    assert all(batch["images"] == context["images"] for batch in batches)
    assert all(batch["product"] == context["product"] for batch in batches)
    assert all(batch["product_context"] == context["product_context"] for batch in batches)


def test_safe_product_context_keeps_shared_facts_and_scopes_only_batch_skus():
    context = {
        "request": {
            "product_attributes": [{"attribute_id": "MATERIAL"}],
            "variant_attributes": [
                {"attribute_id": "COLOR", "variant_key": "sku-a"},
                {"attribute_id": "SIZE", "variant_key": "sku-a"},
                {"attribute_id": "COLOR", "variant_key": "sku-b"},
            ],
        },
        "product_context": {
            "product": {"facts": [{"field": "Medidas", "value": "140 x 200 cm"}]},
            "variants": [{"dimensions": {"color": "azul", "size": "S"}},
                         {"dimensions": {"color": "rojo", "size": "M"}}],
        },
        "_paris_product_context_variant_keys": ["sku-a", "sku-b"],
        "variants": [
            {"variant_key": "sku-a", "dimensions": {"size": "S"}},
            {"variant_key": "sku-b", "dimensions": {"size": "M"}},
        ],
        "images": [],
    }

    product_batch, first_variant_batch, _second_variant_batch = partition_paris_advisory_context(
        context, target_limit=2)

    assert product_batch["product_context"]["product"] == context["product_context"]["product"]
    assert product_batch["product_context"]["variants"] == context["product_context"]["variants"]
    assert product_batch["variants"] == context["variants"]
    assert product_batch["variant_context_scope"] == "background_only"
    assert "_paris_product_context_variant_keys" not in product_batch
    assert first_variant_batch["product_context"]["product"] == context["product_context"]["product"]
    assert first_variant_batch["product_context"]["variants"] == [context["product_context"]["variants"][0]]
    assert [row["variant_key"] for row in first_variant_batch["variants"]] == ["sku-a"]


def test_variant_batches_are_complete_attribute_key_rectangles():
    context = {
        "request": {
            "product_attributes": [],
            "variant_attributes": [
                {"attribute_id": "COLOR", "variant_key": "sku-a"},
                {"attribute_id": "SIZE", "variant_key": "sku-a"},
                {"attribute_id": "COLOR", "variant_key": "sku-b"},
                {"attribute_id": "SIZE", "variant_key": "sku-b"},
                {"attribute_id": "COLOR", "variant_key": "sku-c"},
                {"attribute_id": "SIZE", "variant_key": "sku-d"},
            ],
        },
    }

    batches = partition_paris_advisory_context(context, target_limit=2)
    expected = {
        (row["attribute_id"], row["variant_key"])
        for row in context["request"]["variant_attributes"]
    }

    actual = set()
    for batch in batches:
        rows = batch["request"]["variant_attributes"]
        assert len(rows) <= 2
        ids = {row["attribute_id"] for row in rows}
        keys = {row["variant_key"] for row in rows}
        assert {(attribute_id, key) for attribute_id in ids for key in keys} == {
            (row["attribute_id"], row["variant_key"]) for row in rows
        }
        actual.update((row["attribute_id"], row["variant_key"]) for row in rows)
    assert actual == expected


def test_paris_category_context_survives_every_target_batch():
    context = _context()
    context["paris_secondary_color_review"] = True
    context["paris_category_context"] = {
        "family_id": "family-1",
        "selected_leaf": {"category_id": "leaf-1", "name": "Textil",
                          "official_path": "Hogar > Textil"},
    }

    batches = partition_paris_advisory_context(context)

    assert len(batches) > 1
    assert all(batch["paris_category_context"] == context["paris_category_context"]
               for batch in batches)
    assert all(batch["paris_secondary_color_review"] is True for batch in batches)


def test_partition_does_not_mutate_input_and_preserves_original_context():
    context = _context()
    before = deepcopy(context)

    partition_paris_advisory_context(context, target_limit=3)

    assert context == before


def test_media_scope_selects_only_batch_images_deduplicates_shared_references_and_reindexes():
    context = {
        "request": {"product_attributes": [], "variant_attributes": [
            {"attribute_id": "COLOR", "variant_key": "sku-a"},
            {"attribute_id": "SIZE", "variant_key": "sku-a"},
            {"attribute_id": "COLOR", "variant_key": "sku-b"},
        ]},
        "visual_evidence": [
            {"evidence_id": "e-a-color", "attribute_id": "COLOR", "scope": "variant",
             "variant_key": "sku-a", "image_position": 2},
            {"evidence_id": "e-a-size", "attribute_id": "SIZE", "scope": "variant",
             "variant_key": "sku-a", "image_position": 2},
            {"evidence_id": "e-b-color", "attribute_id": "COLOR", "scope": "variant",
             "variant_key": "sku-b", "image_position": 1},
        ],
        "images": [
            {"position": 1, "image_id": "img-b", "variant_keys": ["sku-b"]},
            {"position": 2, "image_id": "img-a", "variant_keys": ["sku-a"]},
        ],
        "variants": [
            {"variant_key": "sku-a", "image_id": "img-a", "dimensions": {"size": "S"}},
            {"variant_key": "sku-b", "image_id": "img-b", "dimensions": {"size": "M"}},
        ],
    }
    original = deepcopy(context)
    media = ("media-b", "media-a")
    batches = partition_paris_advisory_context(context, target_limit=2)
    first_source = deepcopy(context)
    first_source["visual_evidence"] = first_source["visual_evidence"][:2]
    first, first_media = scope_paris_advisory_media(first_source, media)
    second, second_media = scope_paris_advisory_media(batches[1], media)

    assert first_media == ("media-a",)
    assert first["images"] == [{"position": 1, "image_id": "img-a", "variant_keys": ["sku-a"]}]
    assert {row["evidence_id"] for row in first["visual_evidence"]} == {"e-a-color", "e-a-size"}
    assert {row["image_position"] for row in first["visual_evidence"]} == {1}
    assert first["variants"][0]["image_id"] == "img-a"
    assert "image_id" not in first["variants"][1]
    assert second_media == ("media-b",)
    assert second["images"][0]["image_id"] == "img-b"
    assert context == original


def test_media_scope_without_visual_refs_passes_no_images_or_media_but_keeps_text_facts():
    context = {
        "request": {"product_attributes": [{"attribute_id": "MATERIAL"}], "variant_attributes": []},
        "visual_evidence": [],
        "images": [{"position": 1, "image_id": "img-1", "variant_keys": ["sku-a"]}],
        "variants": [{"variant_key": "sku-a", "image_id": "img-1", "dimensions": {"size": "S"}}],
        "product": {"facts": [{"field": "material", "value": "cotton"}]},
        "evidence_ledger": [{"evidence_id": "text-1", "value": "cotton"}],
    }
    batch, media = scope_paris_advisory_media(context, ("media-1",))
    assert media == ()
    assert batch["images"] == []
    assert batch["visual_evidence"] == []
    assert "image_id" not in batch["variants"][0]
    assert batch["product"] == context["product"]
    assert batch["evidence_ledger"] == context["evidence_ledger"]


@pytest.mark.parametrize("bad_position", [0, -1, 2, True, "1", None])
def test_media_scope_rejects_invalid_visual_positions(bad_position):
    context = {
        "request": {"product_attributes": [{"attribute_id": "MATERIAL"}], "variant_attributes": []},
        "visual_evidence": [{"evidence_id": "e", "image_position": bad_position}],
        "images": [{"position": 1, "image_id": "img-1", "variant_keys": []}],
        "variants": [],
    }
    with pytest.raises(ValueError, match="image position"):
        scope_paris_advisory_media(context, ("media-1",))


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_target_limit_must_be_a_positive_integer(limit):
    with pytest.raises(ValueError):
        partition_paris_advisory_context(_context(), target_limit=limit)


def test_empty_targets_return_no_batches():
    assert partition_paris_advisory_context({
        "request": {"product_attributes": [], "variant_attributes": []}
    }) == ()


def test_repair_merge_replaces_only_failed_targets_and_keeps_valid_first_rows():
    from commerce_ops.application.channel.optional_attributes import _merge_paris_advisory_repair

    first_good = {"attribute_id": "COLOR", "variant_key": "sku-a", "value": "Rojo"}
    first_duplicate = {"attribute_id": "COLOR", "variant_key": "sku-b", "value": "invalid-1"}
    first_duplicate_again = {"attribute_id": "COLOR", "variant_key": "sku-b", "value": "invalid-2"}
    repair_good = {"attribute_id": "COLOR", "variant_key": "sku-b", "value": "Azul"}
    unauthorized_rewrite = {"attribute_id": "COLOR", "variant_key": "sku-a", "value": "Negro"}

    merged = _merge_paris_advisory_repair(
        {"schema_version": "attribute-advisory.v1", "product_attributes": [],
         "variant_attributes": [first_good, first_duplicate, first_duplicate_again], "conflicts": []},
        {"schema_version": "attribute-advisory.v1", "product_attributes": [],
         "variant_attributes": [repair_good, unauthorized_rewrite], "conflicts": []},
        product_targets=set(), variant_targets={("sku-b", "COLOR")},
    )

    assert merged["variant_attributes"] == [first_good, repair_good]



def test_service_batches_aggregate_only_requested_targets(monkeypatch):
    from commerce_ops.application.channel.optional_attributes import ChannelOptionalAttributeService
    from commerce_ops.application.channel.adapter import CategoryAttribute
    service = object.__new__(ChannelOptionalAttributeService)
    products = tuple(CategoryAttribute(attribute_id=f'P{i}', required=False) for i in range(17))
    variants = (CategoryAttribute(attribute_id='COLOR', required=True, allow_variations=True),)
    context = {'request': {'product_attributes': [{'attribute_id': a.attribute_id} for a in products],
                          'variant_attributes': [{'attribute_id': 'COLOR', 'variant_key': f'V{i}'} for i in range(12)]}}
    calls = []
    def run(self, batch, media, pc, vc, keys, **kwargs):
        calls.append((len(pc), len(keys)))
        return {'schema_version': 'attribute-advisory.v1',
                'product_attributes': list(batch['request']['product_attributes']),
                'variant_attributes': list(batch['request']['variant_attributes']), 'conflicts': []}
    monkeypatch.setattr(ChannelOptionalAttributeService, '_run_ai', run)
    result = service._run_paris_advisory(context, (), products, variants)
    assert calls == [(16, 0), (1, 0), (0, 12)]
    assert len(result['product_attributes']) == 17
    assert len(result['variant_attributes']) == 12


def test_service_passes_only_each_batch_visual_media_to_ai(monkeypatch):
    from commerce_ops.application.channel.optional_attributes import ChannelOptionalAttributeService
    from commerce_ops.application.channel.adapter import CategoryAttribute
    service = object.__new__(ChannelOptionalAttributeService)
    products = tuple(CategoryAttribute(attribute_id=f'P{i}', required=False) for i in range(17))
    context = {
        'request': {'product_attributes': [{'attribute_id': a.attribute_id} for a in products],
                    'variant_attributes': []},
        'visual_evidence': [
            {'evidence_id': 'e-first', 'attribute_id': 'P0', 'scope': 'product',
             'variant_key': '', 'image_position': 2},
            {'evidence_id': 'e-last', 'attribute_id': 'P16', 'scope': 'product',
             'variant_key': '', 'image_position': 1},
        ],
        'images': [
            {'position': 1, 'image_id': 'img-first', 'variant_keys': []},
            {'position': 2, 'image_id': 'img-last', 'variant_keys': []},
        ],
        'variants': [],
    }
    calls = []

    def run(self, batch, media, pc, vc, keys, **kwargs):
        calls.append((batch, media))
        return {'schema_version': 'attribute-advisory.v1',
                'product_attributes': list(batch['request']['product_attributes']),
                'variant_attributes': [], 'conflicts': []}

    monkeypatch.setattr(ChannelOptionalAttributeService, '_run_ai', run)
    service._run_paris_advisory(context, ('media-first', 'media-last'), products, ())

    assert len(calls) == 2
    first_batch, first_media = calls[0]
    last_batch, last_media = calls[1]
    assert first_media == ('media-last',)
    assert first_batch['images'] == [{'position': 1, 'image_id': 'img-last', 'variant_keys': []}]
    assert first_batch['visual_evidence'][0]['evidence_id'] == 'e-first'
    assert first_batch['visual_evidence'][0]['image_position'] == 1
    assert last_media == ('media-first',)
    assert last_batch['images'] == [{'position': 1, 'image_id': 'img-first', 'variant_keys': []}]
    assert last_batch['visual_evidence'][0]['evidence_id'] == 'e-last'
    assert last_batch['visual_evidence'][0]['image_position'] == 1


def test_service_discards_cross_batch_output_and_keeps_later_valid_batch(monkeypatch):
    import pytest
    from commerce_ops.application.channel.optional_attributes import ChannelOptionalAttributeService
    from commerce_ops.application.channel.adapter import CategoryAttribute
    from commerce_ops.application.contracts import InvalidArgumentError
    service = object.__new__(ChannelOptionalAttributeService)
    products = tuple(CategoryAttribute(attribute_id=f'P{i}', required=False) for i in range(17))
    context = {'request': {'product_attributes': [{'attribute_id': a.attribute_id} for a in products],
                          'variant_attributes': []}}
    calls = []

    def run(self, batch, media, pc, vc, keys, **kwargs):
        calls.append(tuple(item.attribute_id for item in pc))
        if len(calls) == 1:
            return {'schema_version': 'attribute-advisory.v1',
                    'product_attributes': [{'attribute_id': 'P16'}],
                    'variant_attributes': [], 'conflicts': []}
        return {'schema_version': 'attribute-advisory.v1',
                'product_attributes': list(batch['request']['product_attributes']),
                'variant_attributes': [], 'conflicts': []}

    monkeypatch.setattr(ChannelOptionalAttributeService, '_run_ai', run)
    failed_targets = set()
    result = service._run_paris_advisory(context, (), products, (), failed_targets=failed_targets)

    assert calls == [tuple(f'P{i}' for i in range(16)), ('P16',)]
    assert [row['attribute_id'] for row in result['product_attributes']] == ['P16']
    assert failed_targets == {('product', f'P{i}', '') for i in range(16)}


def test_service_still_rejects_cross_scope_row_from_product_batch(monkeypatch):
    from commerce_ops.application.channel.optional_attributes import ChannelOptionalAttributeService
    from commerce_ops.application.channel.adapter import CategoryAttribute

    service = object.__new__(ChannelOptionalAttributeService)
    products = (CategoryAttribute(attribute_id="MATERIAL"),)
    variants = (CategoryAttribute(attribute_id="COLOR", allow_variations=True),)
    context = {
        "request": {
            "product_attributes": [{"attribute_id": "MATERIAL"}],
            "variant_attributes": [{"attribute_id": "COLOR", "variant_key": "sku-a"}],
        },
        "product_context": {"product": {"facts": [{"field": "Medidas", "value": "140 x 200 cm"}]},
                            "variants": [{"dimensions": {"size": "S", "color": "rosa_claro"}}]},
        "_paris_product_context_variant_keys": ["sku-a"],
    }
    proposals = [
        {"schema_version": "attribute-advisory.v1",
         "product_attributes": [{"attribute_id": "MATERIAL"}],
         "variant_attributes": [{"attribute_id": "COLOR", "variant_key": "sku-a"}],
         "conflicts": []},
        {"schema_version": "attribute-advisory.v1", "product_attributes": [],
         "variant_attributes": [{"attribute_id": "COLOR", "variant_key": "sku-a"}],
         "conflicts": []},
    ]
    calls = []

    def run(self, *args, **kwargs):
        calls.append((args[0], kwargs["schema"]))
        return proposals.pop(0)

    monkeypatch.setattr(ChannelOptionalAttributeService, "_run_ai", run)
    failed = set()
    result = service._run_paris_advisory(context, (), products, variants, failed_targets=failed)

    assert result["product_attributes"] == []
    assert result["variant_attributes"] == [{"attribute_id": "COLOR", "variant_key": "sku-a"}]
    assert failed == {("product", "MATERIAL", "")}
    product_context, product_schema = calls[0]
    variant_context, variant_schema = calls[1]
    assert product_context["product_context"]["variants"] == context["product_context"]["variants"]
    assert product_context["variant_context_scope"] == "background_only"
    assert product_schema["properties"]["variant_attributes"]["maxItems"] == 0
    assert variant_context["product_context"]["variants"] == context["product_context"]["variants"]
    assert variant_context["variant_context_scope"] == "requested_targets_only"
    assert variant_schema["properties"]["product_attributes"]["maxItems"] == 0


def test_service_keeps_failed_batches_explicit_and_propagates_configuration_errors(monkeypatch):
    from commerce_ops.application.channel.optional_attributes import ChannelOptionalAttributeService
    from commerce_ops.application.channel.adapter import CategoryAttribute
    from commerce_ops.application.contracts import ConfigurationError, InvalidArgumentError

    service = object.__new__(ChannelOptionalAttributeService)
    products = (CategoryAttribute(attribute_id='P0', required=False),)
    context = {'request': {'product_attributes': [{'attribute_id': 'P0'}],
                          'variant_attributes': []}}
    failed_targets = set()

    def invalid(*args, **kwargs):
        raise InvalidArgumentError('synthetic model output failure',
                                   details={'field': 'ai', 'reason': 'model_output_invalid'})

    monkeypatch.setattr(ChannelOptionalAttributeService, '_run_ai', invalid)
    result = service._run_paris_advisory(context, (), products, (), failed_targets=failed_targets)
    assert result['product_attributes'] == []
    assert failed_targets == {('product', 'P0', '')}

    def unavailable(*args, **kwargs):
        raise ConfigurationError('synthetic dependency failure')

    monkeypatch.setattr(ChannelOptionalAttributeService, '_run_ai', unavailable)
    with pytest.raises(ConfigurationError):
        service._run_paris_advisory(context, (), products, ())


def test_provider_failure_retains_success_and_does_not_send_remaining_batches(monkeypatch):
    from commerce_ops.application.channel.optional_attributes import ChannelOptionalAttributeService
    from commerce_ops.application.channel.adapter import CategoryAttribute
    from commerce_ops.application.contracts import InvalidArgumentError
    service = object.__new__(ChannelOptionalAttributeService)
    products = tuple(CategoryAttribute(attribute_id=f'P{i}', required=False) for i in range(33))
    context = {'request': {'product_attributes': [{'attribute_id': a.attribute_id} for a in products],
                           'variant_attributes': []}}
    calls = []
    def run(self, batch, *args, **kwargs):
        calls.append(batch)
        if len(calls) == 2:
            raise InvalidArgumentError('synthetic outage', details={'field': 'ai', 'reason': 'provider_unavailable'})
        return {'schema_version': 'attribute-advisory.v1',
                'product_attributes': list(batch['request']['product_attributes']),
                'variant_attributes': [], 'conflicts': []}
    monkeypatch.setattr(ChannelOptionalAttributeService, '_run_ai', run)
    missing = set()
    result = service._run_paris_advisory(context, (), products, (), unavailable_targets=missing)
    assert len(calls) == 2
    assert len(result['product_attributes']) == 16
    assert missing == {('product', f'P{i}', '') for i in range(16, 33)}
