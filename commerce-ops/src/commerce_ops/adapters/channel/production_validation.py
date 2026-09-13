"""确认前 Mercado item validate 只读桥接。"""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from commerce_ops.application.contracts.errors import InvalidArgumentError

from commerce_ops.application.channel.accounts import ChannelAccount
from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.payload import canonical_json_bytes


class MercadoProductionPayloadValidator:
    def __init__(self, adapters: Mapping[Channel, object]) -> None:
        self._adapters = adapters

    def validate(self, account: ChannelAccount, document: Mapping[str, Any]) -> Mapping[str, Any]:
        adapter = self._adapters.get(account.channel)
        method = getattr(adapter, "validate_item", None)
        if not callable(method):
            raise RuntimeError("channel validation adapter is unavailable")
        # ListingPayload recursively freezes mappings; the HTTP adapter needs plain JSON.
        # Reuse canonical validation and leave the original frozen snapshot intact.
        return method(account, json.loads(canonical_json_bytes(document)))

    def validate_family(self, account: ChannelAccount, documents: list[Mapping[str, Any]]) -> None:
        """Use official attribute hierarchy, never treat PARENT_PK as an attribute id."""
        def reject(code: str) -> None:
            raise InvalidArgumentError("family attributes are inconsistent", details={
                "reason": "official_validation_failed", "cause_codes": [code],
            })
        if not documents:
            reject("family.empty")
        shared = [(d.get("family_name"), d.get("category_id"), d.get("condition")) for d in documents]
        if not shared[0][0] or any(row != shared[0] for row in shared):
            reject("family.shared_fields_mismatch")
        adapter = self._adapters.get(account.channel)
        schema = adapter.get_attribute_schema(account, shared[0][1])
        if schema.category_id != shared[0][1]:
            reject("family.schema_unavailable")
        attributes = {a.attribute_id: a for a in schema.attributes}
        parent_ids = {key for key, a in attributes.items() if a.hierarchy == "PARENT_PK" and not a.read_only}
        child_ids = {key for key, a in attributes.items() if a.hierarchy == "CHILD_PK" and not a.read_only}
        rows = []
        for document in documents:
            values = {}
            for item in document.get("attributes", []):
                key = item.get("id")
                if not isinstance(key, str) or key in values:
                    reject("family.attribute_invalid")
                value = item.get("value_id") or item.get("value_name")
                if value is not None and (not isinstance(value, str) or not value.strip()):
                    reject("family.attribute_invalid")
                values[key] = value
            rows.append(values)
        # Absent optional parent fields may remain absent; provided values must agree.
        for key in parent_ids:
            if any(row.get(key) != rows[0].get(key) for row in rows):
                reject("family.parent_values_mismatch")
        # The same child attributes must be populated across every variant.
        used_children = set().union(*(set(row) & child_ids for row in rows))
        for row in rows:
            if any(not row.get(key) for key in used_children):
                reject("family.child_values_missing")
        # Unknown/custom attribute sets contribute to the grouping key as well.
        custom_sets = [set(row) - set(attributes) - {"SELLER_SKU"} for row in rows]
        if any(keys != custom_sets[0] for keys in custom_sets):
            reject("family.custom_attributes_mismatch")
        dimensions = sorted(used_children | custom_sets[0])
        if len(rows) > 1:
            signatures = [tuple(row.get(key) for key in dimensions) for row in rows]
            if len(set(signatures)) != len(signatures):
                reject("family.duplicate_variants")
