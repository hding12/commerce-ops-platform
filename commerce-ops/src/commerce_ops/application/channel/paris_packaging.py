"""Narrow validation of same-SKU Paris multipacks against reviewed plan facts."""
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from commerce_ops.application.contracts import InvalidArgumentError
from .packaging_text import packaging_title, packaging_description

# Official Paris quantity-of-units-in-pack attribute, not per-unit content/weight.
PACK_COUNT = '56022f87-6734-11f0-8258-12b398f7fa41'


def _fail(reason):
    raise InvalidArgumentError('Paris packaging payload does not match the reviewed package',
                               details={'field': 'payloads', 'reason': reason})


def _attributes(rows):
    if not isinstance(rows, Sequence) or isinstance(rows, (str, bytes)):
        _fail('packaging_attributes_mismatch')
    result = {}
    for row in rows:
        if not isinstance(row, Mapping) or not isinstance(row.get('id'), str) or row['id'] in result:
            _fail('packaging_attributes_mismatch')
        result[row['id']] = row.get('value')
    return result


def validate_paris_packaging_payloads(plan, entries):
    if plan.schema_version != 'paris.publish.v2' or any(m.packaging_kind == 'fixed_bundle' for m in plan.members):
        _fail('packaging_channel_unsupported')
    if not plan.members or not entries:
        _fail("packaging_variant_mismatch")
    units = plan.members[0].units_per_sale
    if units < 2 or any(m.units_per_sale != units or not m.seller_sku or m.seller_sku == m.internal_sku for m in plan.members):
        _fail('packaging_identity_mismatch')
    check = next((x for x in reversed(plan.validation.checks) if x.check == 'category_schema'), None)
    if check is None or not check.ok:
        _fail('checks_failed')
    content = plan.content
    if packaging_title(content.title, units) != content.title or packaging_description(content.description, units, max_length=20000) != content.description:
        _fail('packaging_text_conflict')
    attrs = dict(content.attributes)
    if PACK_COUNT in attrs:
        try:
            valid = Decimal(str(attrs[PACK_COUNT])) == units
        except (InvalidOperation, ValueError):
            valid = False
        if not valid:
            _fail('packaging_units_mismatch')
    if content.description:
        if not content.paris_description_attribute_id:
            _fail('packaging_description_missing')
        attrs[content.paris_description_attribute_id] = content.description
    classification, pricing = content.paris_classification, content.paris_pricing
    if classification is None or pricing is None:
        _fail('packaging_classification_missing')
    for entry in entries:
        members = [m for m in plan.members if entry.internal_sku is None or m.internal_sku == entry.internal_sku]
        doc = entry.document
        if not isinstance(doc, Mapping):
            _fail('packaging_variant_mismatch')
        product = doc.get('product', {})
        if not isinstance(product, Mapping):
            _fail('packaging_text_conflict')
        if (not members or product.get('name') != content.title
                or product.get('familyId') != classification.family_id
                or product.get('category') != classification.category_id):
            _fail('packaging_text_conflict')
        if _attributes(product.get('attributes', ())) != attrs:
            _fail('packaging_attributes_mismatch')
        variants = doc.get('variants', ())
        if not isinstance(variants, (list, tuple)) or len(variants) != len(members):
            _fail('packaging_variant_mismatch')
        by_sku = {m.seller_sku: m for m in members}
        seen = set()
        for variant in variants:
            if not isinstance(variant, Mapping):
                _fail('packaging_variant_mismatch')
            sku = variant.get('skuSeller')
            member = by_sku.get(sku)
            if member is None or sku in seen or type(variant.get('quantity')) is not int or variant['quantity'] != member.publish_quantity:
                _fail('packaging_quantity_mismatch')
            seen.add(sku)
            expected = dict(content.variation_attributes.get(member.internal_sku, {}))
            if _attributes(variant.get('attributes', ())) != expected:
                _fail('packaging_attributes_mismatch')
        expected_prices = {}
        for store in (pricing.store_price_id, *pricing.additional_store_price_ids):
            overrides = pricing.price_overrides.get(store, {})
            values = {overrides.get(m.sale_key, m.price_clp) for m in members}
            if len(values) != 1:
                _fail('packaging_price_mismatch')
            expected_prices[store] = next(iter(values))
        prices = doc.get('prices', ())
        if not isinstance(prices, (list, tuple)) or len(prices) != len(expected_prices):
            _fail('packaging_price_mismatch')
        seen_prices = set()
        for price in prices:
            if not isinstance(price, Mapping):
                _fail('packaging_price_mismatch')
            store = price.get('storePrice')
            if (store not in expected_prices or store in seen_prices or price.get('type') != pricing.price_type_id
                    or type(price.get('value')) is not int or price['value'] != expected_prices[store]):
                _fail('packaging_price_mismatch')
            seen_prices.add(store)
