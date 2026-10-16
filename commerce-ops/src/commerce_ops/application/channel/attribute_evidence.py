"""本地确定性渠道属性证据预览构建器。

只接受少量明确语法与固定商品事实字段；不保留或回传整段 source_description。
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Final, Mapping, Sequence

__all__ = ["EvidenceClaim", "EvidencePreview", "build_evidence_preview",
           "canonical_paris_color_domain_value"]

_BAD: Final[re.Pattern[str]] = re.compile(
    r"(?i)(?:https?://|www\.|@|\b(?:precio|price|cost|costo|stock|inventario|"
    r"contacto|contact|email|correo|order|pedido|buyer|comprador|token|secret|"
    r"password|credential|api[_ -]?key|cuenta|account)\b|[$€£]|价格|库存|账号|链接|凭证|订单|买家|成本|联系人|促销|折扣)"
)
_INTEGER_RE: Final[re.Pattern[str]] = re.compile(r"^[+-]?(?:0|[1-9][0-9]*)$")
_DECIMAL_RE: Final[re.Pattern[str]] = re.compile(r"^[+-]?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")
_MATERIALS: Final[dict[str, str]] = {
    "algodon": "Algodón", "algodón": "Algodón", "cotton": "Algodón", "棉": "Algodón",
    "poliester": "Poliéster", "poliéster": "Poliéster", "polyester": "Poliéster",
    "聚酯": "Poliéster", "羊毛": "Lana", "皮革": "Cuero",
    "lana": "Lana", "wool": "Lana", "cuero": "Cuero", "leather": "Cuero",
    "lino": "Lino", "linen": "Lino", "plastico": "Plástico", "plástico": "Plástico",
}
_COLORS: Final[dict[str, str]] = {
    x.casefold(): x for x in (
        "Rojo", "Azul", "Verde", "Negro", "Blanco", "Gris", "Rosa", "Amarillo",
        "Morado", "Naranja", "Beige", "Café", "Marrón", "Multicolor",
    )
}
_GENDERS: Final[dict[str, str]] = {
    "mujer": "Mujer", "femenino": "Mujer", "women": "Mujer", "woman": "Mujer", "女款": "Mujer",
    "hombre": "Hombre", "masculino": "Hombre", "men": "Hombre", "man": "Hombre", "男款": "Hombre",
    "unisex": "Unisex", "unisex adulto": "Unisex", "中性": "Unisex",
}
_CLAIM_PATTERNS: Final[tuple[tuple[str, re.Pattern[str], Mapping[str, str]], ...]] = (
    ("GENDER", re.compile(r"^(?:género|genero|gender|sexo)\s*[:：]\s*(.{1,24})$", re.I), _GENDERS),
    ("GENDER", re.compile(r"^(mujer|femenino|women|woman|女款|hombre|masculino|men|man|男款|unisex|中性)$", re.I), _GENDERS),
    ("MATERIAL", re.compile(r"^(?:material|材质)\s*[:：]\s*(.{1,32})$", re.I), _MATERIALS),
    ("COMPOSITION", re.compile(r"^(?:composición|composicion|composition|成分)\s*[:：]\s*(.{1,32})$", re.I), _MATERIALS),
    ("COLOR", re.compile(r"^(?:color|colour|颜色)\s*[:：]?\s*(.{1,24})$", re.I), _COLORS),
    ("SIZE", re.compile(r"^(?:talla|size)\s*[:：]\s*([A-Z0-9][A-Z0-9 /-]{0,12})$", re.I), {}),
)


@dataclass(frozen=True, slots=True)
class EvidenceClaim:
    evidence_id: str
    attribute_id: str
    value: str
    label: str
    scope: str = "product"
    variant_key: str | None = None
    source_type: str = "user_original"
    author_kind: str = "unknown"
    confirmed: bool = False
    manually_edited: bool = False
    revision_id: str | None = None
    revision_ref: str | None = None
    source_span: tuple[int, int] | None = None
    source_ref: str = ""
    supersedes: tuple[str, ...] = ()
    confidence: str = "unknown"


@dataclass(frozen=True, slots=True)
class EvidencePreview:
    preview_id: str
    claims: tuple[EvidenceClaim, ...]
    excluded_count: int


def _opaque(prefix: str, payload: object) -> str:
    packed = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return prefix + hashlib.sha256(packed.encode("utf-8")).hexdigest()[:32]


def _claim(attribute_id: str, value: str, *, product_key: str, revision: str,
           category_id: str, source_type: str, span: tuple[int, int] | None = None,
           scope: str = "product", variant_key: str | None = None) -> EvidenceClaim:
    payload = [product_key, revision, category_id, attribute_id, value, span, source_type, scope, variant_key]
    evidence_id = _opaque("ev_", payload)
    label = f"{attribute_id}: {value} · {'nota original' if source_type == 'user_original' else 'dato existente'}"
    return EvidenceClaim(
        evidence_id=evidence_id, attribute_id=attribute_id, value=value, label=label,
        scope=scope, variant_key=variant_key,
        source_type=source_type, confirmed=False,
        revision_id=revision, revision_ref=_opaque("rv_", [product_key, revision, category_id]),
        source_span=span, source_ref=_opaque("src_", [product_key, revision, span]),
        confidence="unknown",
    )


def _safe_fact_value(attribute_id: str, value: object, *, review_size_placeholders: bool = False) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 32 or _BAD.search(value):
        return None
    candidate = value.strip()
    if attribute_id in {"MATERIAL", "MAIN_MATERIAL", "COMPOSITION"}:
        return _MATERIALS.get(candidate.casefold())
    if attribute_id == "GENDER":
        return _GENDERS.get(candidate.casefold())
    if attribute_id == "COLOR":
        return _COLORS.get(candidate.casefold())
    if attribute_id == "SIZE":
        folded = unicodedata.normalize("NFKD", candidate.casefold())
        without_marks = "".join(char for char in folded if not unicodedata.combining(char))
        normalized = re.sub(r"[\s_-]+", " ", without_marks).strip()
        if review_size_placeholders and normalized in {"one size", "onesize", "talla unica", "unica"}:
            return None
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 /-]{0,12}", candidate):
            return candidate
    if attribute_id == "UNITS_PER_PACK" and re.fullmatch(r"[1-9][0-9]?", candidate):
        return candidate
    return None


def _safe_numeric_value(value: object, value_type: str) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 32 or _BAD.search(value):
        return None
    candidate = value.strip()
    pattern = _INTEGER_RE if value_type == "integer" else _DECIMAL_RE
    return candidate if pattern.fullmatch(candidate) else None


def _normalized_field(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.casefold()).strip("_")


def _schema_value(attribute: object, value: object) -> str | None:
    """Keep only explicit, safe values that match an official attribute contract."""
    if not isinstance(value, str) or not value or len(value) > 240 or _BAD.search(value):
        return None
    candidate = value.strip()
    value_type = getattr(attribute, "value_type", None)
    domain = getattr(attribute, "domain", None)
    if value_type in {"number", "numeric", "integer", "decimal"}:
        numeric = _safe_numeric_value(candidate, value_type)
        return numeric if numeric is not None and (domain is None or numeric in domain) else None
    if value_type == "number_unit":
        match = re.fullmatch(r"([+-]?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?)\s+([^\s]+)", candidate)
        if not match:
            return None
        allowed = getattr(attribute, "allowed_units", None)
        if allowed and match.group(2) not in allowed:
            return None
        return candidate
    if domain is not None and not getattr(attribute, "allow_custom_value", False):
        if candidate in domain:
            return candidate
        for label in getattr(attribute, "value_labels", None) or ():
            if label.label.casefold() == candidate.casefold() and label.value_id in domain:
                return label.value_id
        return None
    if value_type in {None, "string", "list", "enum", "boolean", "bool"} or getattr(
            attribute, "allow_custom_value", False):
        return candidate
    return None


def canonical_paris_color_domain_value(attribute: object, value: str) -> str | None:
    """Resolve a Paris color fact to one exact official ID without losing shade."""
    domain = getattr(attribute, "domain", None)
    if domain is None:
        return None
    id_matches = [item for item in domain if isinstance(item, str)
                  and item.casefold() == value.strip().casefold()]
    if len(id_matches) == 1:
        return id_matches[0]
    if id_matches:
        return None

    def label_key(text: str) -> str:
        folded = unicodedata.normalize("NFKD", text.casefold())
        folded = "".join(char for char in folded if not unicodedata.combining(char))
        normalized = " ".join(folded.replace("_", " ").replace("-", " ").split())
        return re.sub(r"\brosa\b", "rosado", normalized)

    target = label_key(value)
    labels = getattr(attribute, "value_labels", None)
    if not target or not labels:
        return None
    matches = [item for item in labels if isinstance(getattr(item, "label", None), str)
               and label_key(item.label) == target]
    if len(matches) != 1:
        if matches:
            return None
        color_groups = (
            frozenset({"rojo", "red"}), frozenset({"azul", "blue"}),
            frozenset({"verde", "green"}), frozenset({"negro", "black"}),
            frozenset({"blanco", "white"}), frozenset({"gris", "gray", "grey"}),
            frozenset({"rosa", "rosado", "pink"}),
            frozenset({"amarillo", "yellow"}), frozenset({"morado", "purple"}),
            frozenset({"naranja", "orange"}), frozenset({"marron", "brown"}),
            frozenset({"beige"}),
        )
        group = next((items for items in color_groups if target in items), None)
        if group is None:
            return None
        matches = [item for item in labels if isinstance(getattr(item, "label", None), str)
                   and label_key(item.label) in group]
        if len(matches) != 1:
            return None
    value_id = getattr(matches[0], "value_id", None)
    if not isinstance(value_id, str):
        return None
    domain_matches = [item for item in domain if isinstance(item, str)
                      and item.casefold() == value_id.casefold()]
    return domain_matches[0] if len(domain_matches) == 1 else None


def _facts(context: Mapping[str, Any], *, product_key: str, revision: str,
           category_id: str, material_attribute_id: str = "MATERIAL",
           numeric_attribute_types: Mapping[str, str] | None = None,
           review_size_placeholders: bool = False,
           attribute_specs: Sequence[object] = (),
           paris_color_attribute_ids: frozenset[str] = frozenset()) -> list[EvidenceClaim]:
    product = context.get("product")
    raw_facts = product.get("facts") if isinstance(product, Mapping) else None
    if isinstance(raw_facts, (str, bytes)) or not isinstance(raw_facts, Sequence):
        return []
    field_map = {
        "material": material_attribute_id, "composition": "COMPOSITION", "gender": "GENDER",
        "target_gender": "GENDER",
        "color": "COLOR", "colour": "COLOR", "units_per_pack": "UNITS_PER_PACK",
    }
    specs_by_field: dict[str, object] = {}
    specs_by_id: dict[str, object] = {}
    for attribute in attribute_specs:
        aid = getattr(attribute, "attribute_id", None)
        if not isinstance(aid, str):
            continue
        specs_by_id[aid.casefold()] = attribute
        specs_by_field[_normalized_field(aid)] = attribute
        name = getattr(attribute, "name", None)
        if isinstance(name, str):
            specs_by_field.setdefault(_normalized_field(name), attribute)
    result = []
    for fact in raw_facts:
        if not isinstance(fact, Mapping):
            continue
        field = fact.get("field")
        attribute_id = field_map.get(field.casefold()) if isinstance(field, str) else None
        numeric_type = None
        if attribute_id is None and isinstance(field, str):
            normalized_field = _normalized_field(field)
            spec = specs_by_field.get(normalized_field)
            if spec is not None:
                attribute_id = getattr(spec, "attribute_id")
            else:
                normalized_id = field.upper()
                numeric_type = (numeric_attribute_types or {}).get(normalized_id)
                if numeric_type is not None:
                    attribute_id = normalized_id
        if attribute_id is None:
            continue
        spec = specs_by_id.get(attribute_id.casefold())
        if spec is not None:
            raw_value = fact.get("value")
            mapped_value = _safe_fact_value(attribute_id, raw_value)
            if mapped_value is None:
                if attribute_id != material_attribute_id or getattr(spec, "allow_custom_value", False):
                    mapped_value = raw_value
            value = _schema_value(spec, mapped_value)
        else:
            value = (_safe_numeric_value(fact.get("value"), numeric_type)
                     if numeric_type is not None else _safe_fact_value(attribute_id, fact.get("value")))
        if value is not None:
            result.append(_claim(attribute_id, value, product_key=product_key, revision=revision,
                                 category_id=category_id, source_type="current_attribute"))
    variants = context.get("variants")
    if isinstance(variants, Sequence) and not isinstance(variants, (str, bytes)):
        for variant in variants:
            if not isinstance(variant, Mapping):
                continue
            variant_key = variant.get("variant_key")
            if not isinstance(variant_key, str) or not variant_key or len(variant_key) > 160:
                continue
            dimensions = variant.get("dimensions")
            if not isinstance(dimensions, Mapping):
                continue
            for field, raw in dimensions.items():
                field_map = {"color": "COLOR", "colour": "COLOR", "size": "SIZE"}
                aid = field_map.get(field.casefold()) if isinstance(field, str) else None
                spec = specs_by_field.get(_normalized_field(field)) if isinstance(field, str) else None
                if aid == "SIZE" and review_size_placeholders:
                    folded = unicodedata.normalize("NFKD", raw.strip().casefold()) \
                        if isinstance(raw, str) else ""
                    folded = "".join(char for char in folded if not unicodedata.combining(char))
                    if re.sub(r"[\s_-]+", " ", folded).strip() in {
                            "one size", "onesize", "talla unica", "unica"}:
                        continue
                if spec is not None:
                    aid = getattr(spec, "attribute_id")
                    value = (canonical_paris_color_domain_value(spec, raw)
                             if aid in paris_color_attribute_ids and isinstance(raw, str)
                             else _schema_value(spec, raw))
                else:
                    value = _safe_fact_value(aid, raw, review_size_placeholders=review_size_placeholders) if aid else None
                if value is not None:
                    result.append(_claim(aid, value, product_key=product_key, revision=revision,
                                         category_id=category_id, source_type="current_attribute",
                                         scope="variant", variant_key=variant_key))
    return result


def build_evidence_preview(*, source_description: str | None, product_key: str,
                           source_revision_id: str, category_id: str,
                           context: Mapping[str, Any] | None = None,
                           binding: object = None, issued_at: int = 0,
                           material_attribute_id: str = "MATERIAL",
                           numeric_attribute_types: Mapping[str, str] | None = None,
                           review_size_placeholders: bool = False,
                           attribute_specs: Sequence[object] = (),
                           paris_color_attribute_ids: frozenset[str] = frozenset()) -> EvidencePreview:
    """固定字段映射 + 有限语法解析；不把来源正文放入 EvidencePreview。"""
    claims = _facts(context or {}, product_key=product_key,
                    revision=source_revision_id, category_id=category_id,
                    material_attribute_id=material_attribute_id,
                    numeric_attribute_types=numeric_attribute_types,
                    review_size_placeholders=review_size_placeholders,
                    attribute_specs=attribute_specs,
                    paris_color_attribute_ids=paris_color_attribute_ids)
    excluded = 0
    if source_description is not None:
        if not isinstance(source_description, str):
            raise ValueError("source_description must be text or None")
        if len(source_description) > 12000:
            excluded += 1
            source_description = ""
        offset = 0
        # 分割仅用于有限短句识别；一条高风险语句整体丢弃。
        for raw in re.split(r"[;；\n，,]+", source_description):
            start = source_description.find(raw, offset)
            offset = max(offset, start + len(raw))
            text = raw.strip()
            if not text:
                continue
            if _BAD.search(text):
                excluded += 1
                continue
            if re.search(r"(?i)(?:\bno\b|\bnot\b|\bwithout\b|\bexcept\b|\bpero\b|\band\b|\by\b|/|不含|没有|非|但是|和|或)", text):
                excluded += 1
                continue
            match_found = False
            for attribute_id, pattern, values in _CLAIM_PATTERNS:
                match = pattern.fullmatch(text)
                if not match:
                    continue
                raw_value = match.group(1) if pattern.groups else text
                normalized = values.get(raw_value.strip().casefold()) if values else raw_value.strip()
                spec_id = material_attribute_id if attribute_id == "MATERIAL" else attribute_id
                spec = next((item for item in attribute_specs
                             if getattr(item, "attribute_id", None) == spec_id), None)
                # An official custom-value schema may use a material unknown to the
                # former built-in vocabulary. Preserve the explicitly approved short span.
                if spec is not None and getattr(spec, "allow_custom_value", False) \
                        and attribute_id == "MATERIAL":
                    normalized = raw_value.strip()
                if attribute_id == "SIZE" and normalized and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 /-]{0,12}", normalized):
                    normalized = normalized.upper()
                # This allowlist accepts a sale-pack count only in the explicit phrase.
                if spec is not None:
                    normalized = _schema_value(spec, normalized)
                if normalized:
                    claim_attribute_id = (material_attribute_id
                                          if attribute_id == "MATERIAL" else attribute_id)
                    claims.append(_claim(claim_attribute_id, normalized, product_key=product_key,
                                         revision=source_revision_id, category_id=category_id,
                                         source_type="user_original", span=(start, start + len(raw))))
                    match_found = True
                    break
            # Short, explicit natural-language phrases are accepted only when the value itself
            # belongs to a small normalization table. Store only the matched span.
            if not match_found:
                natural_patterns: tuple[tuple[str, re.Pattern[str], Mapping[str, str]], ...] = (
                    ("GENDER", re.compile(r"^(女士|女款|女性)(?:内裤|短裤|上衣|裤子|T恤|服装|鞋|裙子)?$"), _GENDERS),
                    ("GENDER", re.compile(r"^(男士|男款|男性)(?:内裤|短裤|上衣|裤子|T恤|服装|鞋|裙子)?$"), _GENDERS),
                    ("GENDER", re.compile(r"(?i)^(mujer|women|woman|hombre|men|man|unisex)$"), _GENDERS),
                    ("MATERIAL", re.compile(r"(?i)^(棉|聚酯|羊毛|皮革|algodón|algodon|cotton|poliéster|poliester|polyester|lana|wool|cuero|leather)$"), _MATERIALS),
                    ("COLOR", re.compile(r"(?i)^(红色|蓝色|黑色|白色|绿色|灰色|粉色|rojo|azul|negro|blanco|verde|gris|rosa)$"), _COLORS),
                )
                normalized_claims: list[tuple[str, str]] = []
                for attribute_id, pattern, table in natural_patterns:
                    found = pattern.fullmatch(text)
                    if found:
                        raw_value = found.group(1) if found.groups() else text
                        aliases = {"女士": "mujer", "女款": "女款", "女性": "mujer",
                                   "男士": "hombre", "男款": "男款", "男性": "hombre",
                                   "棉": "棉", "聚酯": "聚酯", "羊毛": "羊毛", "皮革": "皮革",
                                   "红色": "rojo", "蓝色": "azul", "黑色": "negro", "白色": "blanco",
                                   "绿色": "verde", "灰色": "gris", "粉色": "rosa"}
                        value = table.get(aliases.get(raw_value.casefold(), raw_value.casefold()))
                        if value:
                            normalized_claims.append((attribute_id, value))
                for attribute_id, value in normalized_claims:
                    claim_attribute_id = (material_attribute_id
                                          if attribute_id == "MATERIAL" else attribute_id)
                    claims.append(_claim(claim_attribute_id, value, product_key=product_key,
                                         revision=source_revision_id, category_id=category_id,
                                         source_type="user_original", span=(start, start + len(raw))))
                match_found = bool(normalized_claims)
            if not match_found:
                pack = re.fullmatch(r"\s*([1-9][0-9]?)\s+(?:unidades?|piezas?)\s+por\s+paquete\s*", text, re.I)
                pack_zh = re.fullmatch(r"\s*每包\s*([1-9][0-9]?)\s*(?:件|个)\s*", text)
                if pack is None and pack_zh is not None:
                    pack = pack_zh
                if pack:
                    claims.append(_claim("UNITS_PER_PACK", pack.group(1), product_key=product_key,
                                         revision=source_revision_id, category_id=category_id,
                                         source_type="user_original", span=(start, start + len(raw))))
                else:
                    excluded += 1
    # Claims with same subject/scope/value collapse to one evidence to prevent duplicate voting.
    dedup: dict[tuple[str, str, str, str | None, str], EvidenceClaim] = {}
    for claim in claims:
        dedup.setdefault((claim.attribute_id, claim.scope, claim.value.casefold(), claim.variant_key,
                          claim.source_type), claim)
    frozen = tuple(dedup.values())
    if len(frozen) > 200:
        excluded += len(frozen) - 200
        frozen = frozen[:200]
    claims_binding = [(c.evidence_id, c.attribute_id, c.value, c.scope, c.variant_key,
                       c.source_type, c.confirmed, c.source_span) for c in frozen]
    token_time = max(0, int(issued_at))
    preview_binding = [product_key, source_revision_id, category_id, binding, token_time,
                       claims_binding, excluded]
    return EvidencePreview(f"ep_{token_time}_{_opaque('', preview_binding)}", frozen, excluded)
