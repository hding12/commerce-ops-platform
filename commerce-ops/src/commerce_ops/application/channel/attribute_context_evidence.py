"""受限渠道属性推断上下文证据。

商品名、正式文本 facts、款式名称、变体维度与严格规范化的变体尺码占位符仅作为推断上下文；
它们不参加同字段冲突裁决。目标由当前官方可写 schema 确定，并按产品或精确变体范围绑定。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

CONTEXT_EVIDENCE_POLICY_REVISION = "attribute-context-eligibility-v4"

_MAX_CONTEXT_VALUE = 240
_BAD_CONTEXT = re.compile(
    r"(?i)(?:https?://|www\.|@|[$€£]|\b(?:price|precio|cost|costo|stock|inventory|"
    r"token|secret|password|credential|api[_ -]?key|email|correo|phone|teléfono)\b|"
    r"价格|库存|成本|凭证|账号|买家|联系人|订单)"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_RAW_SOURCE_FIELDS = frozenset({"source_description", "raw_description", "source_text"})

_SIZE_PLACEHOLDERS = frozenset({"one size", "onesize", "talla unica", "unica"})
_BOOLEAN_DOMAIN_VALUES = frozenset({"sí", "si", "no", "true", "false"})
_EXPLICIT_MEASUREMENT = re.compile(
    r"(?i)^\s*([0-9]+(?:\.[0-9]+)?)\s*(?:x|×|by)\s*([0-9]+(?:\.[0-9]+)?)\s*([a-z]+)\s*$"
)


@dataclass(frozen=True, slots=True)
class AttributeContextEvidence:
    evidence_id: str
    source_type: str
    source_field: str
    source_scope: str
    source_variant_key: str | None
    value: str
    eligible_targets: tuple[tuple[str, str, str | None], ...]

    def to_public(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "source_type": self.source_type,
            "source_field": self.source_field,
            "source_scope": self.source_scope,
            "source_variant_key": self.source_variant_key,
            "value": self.value,
            "eligible_targets": [
                {"attribute_id": aid, "scope": scope, "variant_key": key or ""}
                for aid, scope, key in self.eligible_targets
            ],
        }


def build_attribute_context_evidence(
    context: Mapping[str, Any], *, product_key: str, revision: str,
    category_id: str, issued_at: int, secret: bytes,
    product_attributes: Sequence[object],
    variant_attributes: Sequence[object] = (),
) -> tuple[AttributeContextEvidence, ...]:
    """Create opaque, revision-scoped references for the current official writable schema."""
    product = context.get("product")
    if not isinstance(product, Mapping):
        return ()
    eligible = {
        getattr(item, "attribute_id", ""): item for item in product_attributes
        if _is_eligible_target(item)
    }
    numeric_eligible = {
        getattr(item, "attribute_id", ""): item for item in product_attributes
        if _is_measurement_target(item)
    }
    product_targets = tuple((aid, "product", None) for aid in sorted(eligible))
    variants = context.get("variants")
    variant_rows = tuple(
        row for row in variants
        if isinstance(row, Mapping)
        and isinstance(row.get("variant_key"), str)
        and 0 < len(row["variant_key"]) <= 160
    ) if isinstance(variants, Sequence) and not isinstance(variants, (str, bytes)) else ()
    variant_eligible = {
        getattr(item, "attribute_id", ""): item for item in variant_attributes
        if _is_variant_target(item)
    }
    variant_measurements = {
        getattr(item, "attribute_id", ""): item for item in variant_attributes
        if _is_measurement_target(item)
    }
    variant_targets_by_key = {
        row["variant_key"]: tuple((aid, "variant", row["variant_key"])
                                  for aid in sorted(variant_eligible))
        for row in variant_rows
    }
    # Product facts are shared product-level evidence. They may support each
    # requested variant candidate, but the target remains bound to an exact key.
    variant_targets = tuple(target for targets in variant_targets_by_key.values()
                            for target in targets)
    shared_targets = product_targets + variant_targets
    numeric_targets = tuple(
        (aid, "product", None) for aid in sorted(numeric_eligible)
    ) + tuple(
        (aid, "variant", row["variant_key"])
        for row in variant_rows for aid in sorted(variant_measurements)
    )
    sources: list[tuple[str, str, str, str, str,
                        tuple[tuple[str, str, str | None], ...]]] = []
    name = _safe_context_value(product.get("product_name"))
    if name is not None and shared_targets:
        sources.append(("product_name", "product_name", "product", "", name, shared_targets))
    facts = product.get("facts")
    if isinstance(facts, Sequence) and not isinstance(facts, (str, bytes)):
        for fact in facts:
            if not isinstance(fact, Mapping):
                continue
            field = fact.get("field")
            if not isinstance(field, str) or _BAD_CONTEXT.search(field) \
                    or _normalized_field(field) in _RAW_SOURCE_FIELDS:
                continue
            value = _safe_context_value(fact.get("value"))
            if value is None:
                continue
            if shared_targets:
                sources.append(("product_fact", field.casefold(), "product", "", value, shared_targets))
            # Preserve explicit composite measurements as reviewable evidence. The model
            # may select an exact number/unit pair for a current number_unit schema field.
            raw_measurement = fact.get("value")
            match = _EXPLICIT_MEASUREMENT.fullmatch(raw_measurement.strip()) \
                if isinstance(raw_measurement, str) else None
            if match:
                unit = match.group(3)
                measurement_targets = tuple(
                    target for target in numeric_targets
                    if not getattr((numeric_eligible if target[1] == "product"
                                    else variant_measurements).get(target[0]), "allowed_units", None)
                    or unit in getattr((numeric_eligible if target[1] == "product"
                                        else variant_measurements).get(target[0]), "allowed_units", ())
                )
                measurement_value = f"{match.group(1)} x {match.group(2)} {unit}"
                if measurement_targets:
                    sources.append(("product_measurement", field.casefold(), "product", "",
                                    measurement_value, measurement_targets))
    # `one_size` and its display aliases describe a size placeholder, not an age/letter size.
    # Keep the normalization variant-scoped and reviewable; finite schemas must contain Única.
    size_attribute_ids = tuple(sorted(
        attribute_id for attribute_id, item in variant_eligible.items()
        if _is_size_axis_attribute(item) and _size_placeholder_target_allowed(item)
    ))
    if variant_rows:
        for variant in variant_rows:
            variant_key = variant["variant_key"]
            scoped_targets = variant_targets_by_key[variant_key]
            style_name = _safe_context_value(variant.get("style_name"))
            if style_name is not None and scoped_targets:
                sources.append(("variant_style_name", "style_name", "variant", variant_key,
                                style_name, scoped_targets))
            dimensions = variant.get("dimensions")
            if isinstance(dimensions, Mapping) and scoped_targets:
                for field, raw_value in dimensions.items():
                    if not isinstance(field, str) or _BAD_CONTEXT.search(field):
                        continue
                    value = _safe_context_value(raw_value)
                    if value is not None:
                        sources.append(("variant_dimension", f"dimensions.{field.casefold()}",
                                        "variant", variant_key, value, scoped_targets))
            if not size_attribute_ids or not isinstance(dimensions, Mapping):
                continue
            raw_size = next((value for field, value in dimensions.items()
                             if isinstance(field, str) and field.casefold() == "size"), None)
            if _normalized_size_placeholder(raw_size) not in _SIZE_PLACEHOLDERS:
                continue
            sources.append(("variant_size_placeholder", "dimensions.size", "variant",
                            variant_key, "Única",
                            tuple((attribute_id, "variant", variant_key)
                                  for attribute_id in size_attribute_ids)))
    result = []
    for source_type, field, source_scope, variant_key, value, source_targets in sources:
        packed = json.dumps(
            [product_key, revision, category_id, issued_at, source_type, field,
             source_scope, variant_key, value, source_targets],
            ensure_ascii=False, separators=(",", ":"),
        ).encode()
        evidence_id = "cx_" + hmac.new(secret, packed, hashlib.sha256).hexdigest()[:24]
        result.append(AttributeContextEvidence(
            evidence_id=evidence_id, source_type=source_type, source_field=field,
            source_scope=source_scope, source_variant_key=variant_key or None, value=value,
            eligible_targets=source_targets,
        ))
    return tuple(result)


def _is_eligible_target(attribute: object) -> bool:
    aid = getattr(attribute, "attribute_id", None)
    return isinstance(aid, str) and bool(aid) \
        and not getattr(attribute, "read_only", False) \
        and not getattr(attribute, "allow_variations", False)


def _is_measurement_target(attribute: object) -> bool:
    aid = getattr(attribute, "attribute_id", None)
    if not isinstance(aid, str):
        return False
    value_type = getattr(attribute, "value_type", None)
    if value_type != "number_unit":
        return False
    allowed = getattr(attribute, "allowed_units", None)
    return allowed is None or isinstance(allowed, Sequence)


def _is_variant_target(attribute: object) -> bool:
    aid = getattr(attribute, "attribute_id", None)
    return isinstance(aid, str) and bool(aid) \
        and getattr(attribute, "allow_variations", False) \
        and not getattr(attribute, "read_only", False)


def _normalized_field(field: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", field.casefold()).strip("_")


def _valid_boolean_domain(domain: object, value_type: object) -> bool:
    if value_type not in {"boolean", "bool"} or not isinstance(domain, Sequence) \
            or isinstance(domain, (str, bytes)) or not domain:
        return False
    values = {value.casefold() for value in domain if isinstance(value, str)}
    if len(values) != len(domain) or not values.issubset(_BOOLEAN_DOMAIN_VALUES):
        return False
    return bool(values & {"sí", "si", "true"}) and bool(values & {"no", "false"})


def _normalized_size_placeholder(value: object) -> str:
    if not isinstance(value, str):
        return ""
    folded = unicodedata.normalize("NFKD", value.strip().casefold())
    without_marks = "".join(char for char in folded if not unicodedata.combining(char))
    return re.sub(r"[\s_-]+", " ", without_marks).strip()


def _size_placeholder_target_allowed(attribute: object) -> bool:
    value_type = getattr(attribute, "value_type", None)
    domain = getattr(attribute, "domain", None)
    if value_type not in {None, "string", "list", "enum"}:
        return False
    if domain is None:
        return value_type == "string" and bool(getattr(attribute, "allow_custom_value", False))
    if any(isinstance(value, str) and value == "Única" for value in domain):
        return True

    # Paris domains commonly contain UUIDs while the official display value lives
    # in value_labels. Permit the placeholder only when one exact normalized
    # "Única" label resolves uniquely to an ID in this attribute's domain.
    labels = getattr(attribute, "value_labels", None)
    if not labels:
        return False
    matches = [label for label in labels
               if _normalized_size_placeholder(getattr(label, "label", None)) in {"unica", "talla unica"}]
    if len(matches) != 1:
        return False
    label_id = getattr(matches[0], "value_id", None)
    if not isinstance(label_id, str):
        return False
    return sum(isinstance(value, str) and value.casefold() == label_id.casefold()
               for value in domain) == 1


def _is_size_axis_attribute(attribute: object) -> bool:
    """Recognize exact size-axis labels while retaining legacy ML ``SIZE`` schemas."""
    attribute_id = getattr(attribute, "attribute_id", None)
    name = getattr(attribute, "name", None)
    normalized_name = _normalized_size_placeholder(name)
    if normalized_name in {"size", "talla"}:
        return True
    # Older ML schemas/tests expose SIZE without a display name. A supplied label
    # takes precedence so unrelated names such as "Talla Maleta" never qualify.
    return attribute_id == "SIZE" and name is None


def _safe_context_value(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or len(candidate) > _MAX_CONTEXT_VALUE \
            or _CONTROL.search(candidate) or _BAD_CONTEXT.search(candidate):
        return None
    return candidate
