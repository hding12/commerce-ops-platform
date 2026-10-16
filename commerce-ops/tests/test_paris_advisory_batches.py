from copy import deepcopy

import pytest

from commerce_ops.application.channel.paris_advisory_batches import (
    partition_paris_advisory_context,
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
             "scope": "variant", "variant_key": "sku-00"},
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
        "images": [{"position": 1, "variant_keys": variants}],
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


def test_variant_batches_keep_only_related_skus_and_preserve_other_context():
    context = _context()
    batches = partition_paris_advisory_context(context)

    assert len(batches[0]["variants"]) == 12  # product batch retains all source facts
    for batch in batches[1:]:
        expected_keys = {row["variant_key"] for row in batch["request"]["variant_attributes"]}
        assert {row["variant_key"] for row in batch["variants"]} == expected_keys
    assert all(batch["images"] == context["images"] for batch in batches)
    assert all(batch["product"] == context["product"] for batch in batches)
    assert all(batch["product_context"] == context["product_context"] for batch in batches)


def test_partition_does_not_mutate_input_and_preserves_original_context():
    context = _context()
    before = deepcopy(context)

    partition_paris_advisory_context(context, target_limit=3)

    assert context == before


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


def test_service_rejects_cross_batch_output(monkeypatch):
    import pytest
    from commerce_ops.application.channel.optional_attributes import ChannelOptionalAttributeService
    from commerce_ops.application.channel.adapter import CategoryAttribute
    from commerce_ops.application.contracts import InvalidArgumentError
    service = object.__new__(ChannelOptionalAttributeService)
    products = tuple(CategoryAttribute(attribute_id=f'P{i}', required=False) for i in range(17))
    context = {'request': {'product_attributes': [{'attribute_id': a.attribute_id} for a in products],
                          'variant_attributes': []}}
    monkeypatch.setattr(ChannelOptionalAttributeService, '_run_ai', lambda *args, **kwargs: {
        'schema_version': 'attribute-advisory.v1', 'product_attributes': [{'attribute_id': 'P16'}],
        'variant_attributes': [], 'conflicts': []})
    with pytest.raises(InvalidArgumentError):
        service._run_paris_advisory(context, (), products, ())
