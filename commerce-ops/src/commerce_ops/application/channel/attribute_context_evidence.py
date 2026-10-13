"""受限渠道属性推断上下文证据。

商品名、少量正式文本 facts 与严格规范化的变体尺码占位符仅作为推断上下文；它们不代表
目标属性值，不参加同字段冲突裁决。所有目标均由本模块的静态 allowlist 与当前官方可写
schema 共同确定，并按产品或精确变体范围绑定。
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

CONTEXT_EVIDENCE_POLICY_REVISION = "attribute-context-eligibility-v2"

_MAX_CONTEXT_VALUE = 240
_BAD_CONTEXT = re.compile(
    r"(?i)(?:https?://|www\.|@|[$€£]|\b(?:price|precio|cost|costo|stock|inventory|"
    r"token|secret|password|credential|api[_ -]?key|email|correo|phone|teléfono)\b|"
    r"价格|库存|成本|凭证|账号|买家|联系人|订单)"
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

# Only qualitative, product-level semantics. Unknown IDs are never inferable.
_TITLE_TARGETS = frozenset({
    "GENDER", "TARGET_GENDER", "TYPE", "PRODUCT_TYPE", "GARMENT_TYPE",
    "CLOTHING_TYPE", "STYLE", "STYLE_NAME", "DESIGN",
    "OCCASION", "PURPOSE", "INTENDED_USE", "USAGE", "ACTIVITY",
    "PIECES_INCLUDED", "IS_A_NEWBORN_SET",
})
_FACT_TARGETS: dict[str, frozenset[str]] = {
    "product_type": frozenset({"TYPE", "PRODUCT_TYPE", "GARMENT_TYPE", "CLOTHING_TYPE"}),
    "garment_type": frozenset({"TYPE", "PRODUCT_TYPE", "GARMENT_TYPE", "CLOTHING_TYPE"}),
    "tipo": frozenset({"TYPE", "PRODUCT_TYPE", "GARMENT_TYPE", "CLOTHING_TYPE"}),
    "tipo_prenda": frozenset({"TYPE", "PRODUCT_TYPE", "GARMENT_TYPE", "CLOTHING_TYPE"}),
    "prenda": frozenset({"TYPE", "PRODUCT_TYPE", "GARMENT_TYPE", "CLOTHING_TYPE"}),
    "style": frozenset({"STYLE", "STYLE_NAME"}),
    "estilo": frozenset({"STYLE", "STYLE_NAME"}),
    "fit": frozenset({"FIT", "FIT_TYPE"}),
    "ajuste": frozenset({"FIT", "FIT_TYPE"}),
    "design": frozenset({"DESIGN"}),
    "diseño": frozenset({"DESIGN"}),
    "diseno": frozenset({"DESIGN"}),
    "occasion": frozenset({"OCCASION", "PURPOSE", "INTENDED_USE", "USAGE", "ACTIVITY"}),
    "ocasión": frozenset({"OCCASION", "PURPOSE", "INTENDED_USE", "USAGE", "ACTIVITY"}),
    "ocasion": frozenset({"OCCASION", "PURPOSE", "INTENDED_USE", "USAGE", "ACTIVITY"}),
    "purpose": frozenset({"PURPOSE", "INTENDED_USE", "USAGE", "ACTIVITY"}),
    "función": frozenset({"PURPOSE", "INTENDED_USE", "USAGE", "ACTIVITY"}),
    "funcion": frozenset({"PURPOSE", "INTENDED_USE", "USAGE", "ACTIVITY"}),
    "usage": frozenset({"PURPOSE", "INTENDED_USE", "USAGE", "ACTIVITY"}),
    "uso": frozenset({"PURPOSE", "INTENDED_USE", "USAGE", "ACTIVITY"}),
    "activity": frozenset({"PURPOSE", "INTENDED_USE", "USAGE", "ACTIVITY"}),
}
_FACT_TARGETS.update({
    "categoria": frozenset({"PIECES_INCLUDED", "IS_A_NEWBORN_SET"}),
    "category": frozenset({"PIECES_INCLUDED", "IS_A_NEWBORN_SET"}),
    "estructura": frozenset({"PIECES_INCLUDED", "IS_A_NEWBORN_SET"}),
    "structure": frozenset({"PIECES_INCLUDED", "IS_A_NEWBORN_SET"}),
})
_SIZE_PLACEHOLDERS = frozenset({"one size", "onesize", "talla unica", "unica"})
_BOOLEAN_DOMAIN_VALUES = frozenset({"sí", "si", "no", "true", "false"})
_NEVER_INFER = re.compile(
    r"(?i)(?:^|_)(?:BARCODE|GTIN|EAN|UPC|ISBN|CERT(?:IFICATE|IFICATION)?|"
    r"HEIGHT|WIDTH|DEPTH|LENGTH|WEIGHT|CAPACITY|VOLUME|DIMENSION|MEASURE)(?:_|$)"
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
    """Create opaque, revision-scoped references from strict product/variant allowlists."""
    product = context.get("product")
    if not isinstance(product, Mapping):
        return ()
    eligible = {
        getattr(item, "attribute_id", ""): item for item in product_attributes
        if _is_eligible_target(item)
    }
    targets: list[tuple[str, str, str | None]] = []
    name_targets = _TITLE_TARGETS.intersection(eligible)
    if _safe_context_value(product.get("product_name")) and name_targets:
        targets.extend((aid, "product", None) for aid in sorted(name_targets))
    sources: list[tuple[str, str, str, str, str,
                        tuple[tuple[str, str, str | None], ...]]] = []
    if targets:
        name = _safe_context_value(product.get("product_name"))
        if name is not None:
            sources.append(("product_name", "product_name", "product", "", name, tuple(targets)))
    facts = product.get("facts")
    if isinstance(facts, Sequence) and not isinstance(facts, (str, bytes)):
        for fact in facts:
            if not isinstance(fact, Mapping):
                continue
            field = fact.get("field")
            targets_for_field = _FACT_TARGETS.get(field.casefold()) if isinstance(field, str) else None
            value = _safe_context_value(fact.get("value"))
            if not targets_for_field or value is None:
                continue
            fact_targets = tuple((aid, "product", None)
                                 for aid in sorted(targets_for_field.intersection(eligible)))
            if fact_targets:
                sources.append(("product_fact", field.casefold(), "product", "", value, fact_targets))
    # `one_size` and its display aliases describe a size placeholder, not an age/letter size.
    # Keep the normalization variant-scoped and reviewable; finite schemas must contain Única.
    has_size_target = any(
        getattr(item, "attribute_id", None) == "SIZE"
        and getattr(item, "allow_variations", False)
        and not getattr(item, "read_only", False)
        and _size_placeholder_target_allowed(item)
        for item in variant_attributes
    )
    variants = context.get("variants")
    if has_size_target and isinstance(variants, Sequence) and not isinstance(variants, (str, bytes)):
        for variant in variants:
            if not isinstance(variant, Mapping):
                continue
            variant_key = variant.get("variant_key")
            dimensions = variant.get("dimensions")
            if not isinstance(variant_key, str) or not variant_key or len(variant_key) > 160 \
                    or not isinstance(dimensions, Mapping):
                continue
            raw_size = next((value for field, value in dimensions.items()
                             if isinstance(field, str) and field.casefold() == "size"), None)
            if _normalized_size_placeholder(raw_size) not in _SIZE_PLACEHOLDERS:
                continue
            sources.append(("variant_size_placeholder", "dimensions.size", "variant",
                            variant_key, "Única", (("SIZE", "variant", variant_key),)))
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
    value_type = getattr(attribute, "value_type", None)
    domain = getattr(attribute, "domain", None)
    if not isinstance(aid, str) or aid not in _TITLE_TARGETS | frozenset(
            target for targets in _FACT_TARGETS.values() for target in targets):
        return False
    if aid == "BRAND" or _NEVER_INFER.search(aid):
        return False
    if getattr(attribute, "read_only", False) or getattr(attribute, "allow_variations", False):
        return False
    if aid == "IS_A_NEWBORN_SET":
        return _valid_boolean_domain(domain, value_type)
    if aid == "PIECES_INCLUDED" and value_type == "string" and domain is None:
        return bool(getattr(attribute, "allow_custom_value", False))
    if value_type not in {None, "string", "list", "enum"}:
        return False
    if value_type in {"list", "enum"} and domain is None:
        return False
    return domain is not None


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
    return any(isinstance(value, str) and value == "Única" for value in domain)


def _safe_context_value(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or len(candidate) > _MAX_CONTEXT_VALUE \
            or _CONTROL.search(candidate) or _BAD_CONTEXT.search(candidate):
        return None
    return candidate
