"""core.v2 确定性 canonical 序列化与严格反序列化（S2-01A，S2-01B1 扩展）。

合同要点：

- ``product_to_dict`` 输出 canonical dict；映射/集合输出稳定排序
  （字段声明按 key 排序、facts 按 key 排序、维度按固定 color→size 顺序）。
  Product 正式身份含 product_id/product_key/legacy_key/product_type_key/
  adapter_version；Variant 含 legacy_key。
- ``product_to_json`` 输出紧凑、键排序、无多余空白的确定性 JSON 文本。
- ``product_from_dict`` / ``product_from_json`` 严格反序列化：未知字段、
  缺失必填键、坏 enum、重复键（JSON 层用 object_pairs_hook 检测）、类型漂移
  与内容非法一律 fail-closed，抛出带稳定 code/字段路径的安全 ``DomainError``。
  duplicate_key 错误使用**固定安全 message**，绝不回显任意输入键文本。
- S2-01B1：FieldValue 的 VALUE 若携带结构化值对象，canonical JSON 使用固定
  ``kind`` 判别 + 精确字段集合（见 values.py）；严格反序列化拒绝未知 kind、
  非 canonical 十进制文本、重复枚举与 float 数字，不产生精度损失。
- FieldValue 不保存 raw_input：Revision 只含最终 es-CL 规范值与声明状态。
- 不读取文件/网络/SQLite；SKU 字符串只透传校验，不拆解推导事实。
"""

from __future__ import annotations

from .media_identity import media_group_id

import json
import re
from collections.abc import Mapping
from typing import Final

from .enums import (
    Confidence,
    FieldState,
    ItemStatus,
    Locale,
    ProductStatus,
)
from .errors import (
    FieldIssue,
    InvalidArgumentError,
    ValidationFailedError,
)
from .fields import FieldValue, FormalText
from .models import (
    MediaRef,
    Product,
    SkuBasis,
    SkuRef,
    Style,
    SupplementalFact,
    Variant,
    VariantDims,
)
from .size_measurements import records_from_public, records_to_public
from .values import (
    STRUCTURED_VALUE_TYPES,
    structured_value_from_dict,
    structured_value_to_dict,
)

_PRODUCT_KEYS: Final[tuple[str, ...]] = (
    "product_id", "product_key", "legacy_key", "product_type_key",
    "adapter_version", "name", "status", "fields", "styles",
    "supplementary_facts", "source_description", "size_measurements")
_PRODUCT_REQUIRED_KEYS: Final[tuple[str, ...]] = tuple(
    key for key in _PRODUCT_KEYS if key not in {"source_description", "size_measurements"})

#: 字段声明 key 合同（与 models 层一致）：lowercase snake_case、长度 ≤ 64。
#: canonical 反序列化不做 trim/归一，raw_key 必须本身完整匹配；用于在拼
#: 路径/解析 value 前安全校验，杜绝任意 key 进公开错误路径或静默覆盖。
_FIELD_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_STYLE_KEYS: Final[tuple[str, ...]] = ("style_id", "style_key", "name",
                                       "status", "fields", "variants")
_VARIANT_KEYS: Final[tuple[str, ...]] = (
    "variant_id", "variant_key", "legacy_key", "name", "status", "dimensions", "sku",
    "fields", "detail_media_refs")
_DIMS_KEYS: Final[tuple[str, ...]] = ("color", "size")
_SKU_KEYS: Final[tuple[str, ...]] = ("internal_sku", "basis")
_BASIS_KEYS: Final[tuple[str, ...]] = ("style_key", "color", "size")
_MEDIA_KEYS: Final[tuple[str, ...]] = ("sha256", "filename")
_FORMAL_TEXT_KEYS: Final[tuple[str, ...]] = ("locale", "value")
_FIELD_VALUE_KEYS: Final[tuple[str, ...]] = ("state", "value")
_FACT_KEYS: Final[tuple[str, ...]] = (
    "key", "name_es", "value_es", "explanation_zh", "source", "confidence")

#: enum 值（JSON 字符串）→ 成员 的只读映射；坏值统一按 invalid_enum 拒绝。
_FIELD_STATES: Final[dict[str, FieldState]] = {s.value: s for s in FieldState}
_PRODUCT_STATUSES: Final[dict[str, ProductStatus]] = {
    s.value: s for s in ProductStatus}
_ITEM_STATUSES: Final[dict[str, ItemStatus]] = {s.value: s for s in ItemStatus}
_LOCALES: Final[dict[str, Locale]] = {s.value: s for s in Locale}
_CONFIDENCES: Final[dict[str, Confidence]] = {s.value: s for s in Confidence}


# ---------------------------------------------------------------------------
# canonical 输出
# ---------------------------------------------------------------------------


def formal_text_to_dict(value: FormalText) -> dict[str, str]:
    return {"locale": value.locale.value, "value": value.value}


def field_value_to_dict(value: FieldValue) -> dict[str, object]:
    if isinstance(value.value, FormalText):
        encoded: object = formal_text_to_dict(value.value)
    elif isinstance(value.value, STRUCTURED_VALUE_TYPES):
        encoded = structured_value_to_dict(value.value)
    else:
        encoded = value.value
    return {"state": value.state.value, "value": encoded}


def sku_ref_to_dict(value: SkuRef | None) -> dict[str, object] | None:
    if value is None:
        return None
    basis = value.basis
    return {
        "internal_sku": value.internal_sku,
        "basis": {"style_key": basis.style_key, "color": basis.color,
                  "size": basis.size},
    }


def media_ref_to_dict(value: MediaRef) -> dict[str, str | None]:
    return {"sha256": value.sha256, "filename": value.filename}


def dims_to_dict(value: VariantDims) -> dict[str, str | None]:
    return {"color": value.color, "size": value.size}


def fact_to_dict(value: SupplementalFact) -> dict[str, object]:
    return {
        "key": value.key,
        "name_es": formal_text_to_dict(value.name_es),
        "value_es": formal_text_to_dict(value.value_es),
        "explanation_zh": value.explanation_zh,
        "source": value.source,
        "confidence": value.confidence.value,
    }


def variant_to_dict(value: Variant) -> dict[str, object]:
    result: dict[str, object] = {
        "variant_id": value.variant_id,
        "variant_key": value.variant_key,
        "legacy_key": value.legacy_key,
        "status": value.status.value,
        "dimensions": dims_to_dict(value.dimensions),
        "sku": sku_ref_to_dict(value.sku),
        "fields": {key: field_value_to_dict(fv)
                   for key, fv in value.fields.items()},
        "detail_media_refs": [media_ref_to_dict(ref)
                              for ref in value.detail_media_refs],
    }
    if value.name is not None:
        result["name"] = formal_text_to_dict(value.name)
    else:
        result.pop("name", None)
    return result


def style_to_dict(value: Style) -> dict[str, object]:
    variants = []
    for variant in value.variants:
        row = variant_to_dict(variant)
        if variant.status is ItemStatus.ACTIVE and media_group_id(value.style_id, variant) in value.shared_detail_media:
            row["detail_media_refs"] = []
        variants.append(row)
    result = {
        "style_id": value.style_id, "style_key": value.style_key,
        "name": formal_text_to_dict(value.name), "status": value.status.value,
        "fields": {key: field_value_to_dict(fv) for key, fv in value.fields.items()},
        "variants": variants,
    }
    if value.shared_detail_media:
        result["shared_detail_media"] = {key: [media_ref_to_dict(ref) for ref in refs]
                                         for key, refs in value.shared_detail_media.items()}
    return result


def product_to_dict(value: Product) -> dict[str, object]:
    """Product → canonical dict（确定性；facts 已按 key 排序存储）。"""
    result: dict[str, object] = {
        "product_id": value.product_id,
        "product_key": value.product_key,
        "legacy_key": value.legacy_key,
        "product_type_key": value.product_type_key,
        "adapter_version": value.adapter_version,
        "name": formal_text_to_dict(value.name),
        "status": value.status.value,
        "fields": {key: field_value_to_dict(fv)
                   for key, fv in value.fields.items()},
        "styles": [style_to_dict(s) for s in value.styles],
        "supplementary_facts": [fact_to_dict(f)
                                for f in value.supplementary_facts],
    }
    # None is intentionally omitted so products created before this optional
    # field retain byte-for-byte canonical compatibility.
    if value.source_description is not None:
        result["source_description"] = value.source_description
    if value.size_measurements:
        result["size_measurements"] = records_to_public(value.size_measurements)
    return result


def product_to_json(value: Product) -> str:
    """Product → 确定性紧凑 JSON（键排序、紧凑分隔符、保留非 ASCII 正式值）。"""
    return json.dumps(product_to_dict(value), ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"))


# ---------------------------------------------------------------------------
# 严格反序列化：错误助手与结构解析
# ---------------------------------------------------------------------------


def _fail(path: str, code: str, message: str) -> None:
    raise ValidationFailedError(issues=[FieldIssue(field=path, code=code,
                                                   message=message)])


def _unknown_field_path(path: str) -> str:
    """未知 key 的固定安全节点路径：绝不回显任意输入 key 文本。"""
    return f"{path}.*" if path else ""


def _require_exact_keys(node: object, allowed: tuple[str, ...], path: str) -> dict:
    if not isinstance(node, dict):
        _fail(path, "invalid_type", "expected a JSON object")
    extra = [k for k in node if k not in allowed]
    if extra:
        _fail(_unknown_field_path(path), "unknown_field", "unknown field")
    missing = [k for k in allowed if k not in node]
    if missing:
        _fail(f"{path}.{missing[0]}", "missing_field", "missing required field")
    return node


def _parse_enum(node: object, path: str, lookup: Mapping[str, object]) -> object:
    if not isinstance(node, str):
        _fail(path, "invalid_type", "expected a string value")
    member = lookup.get(node)
    if member is None:
        _fail(path, "invalid_enum", "unknown enum value")
    return member


def _parse_bool(node: object, path: str) -> bool:
    if not isinstance(node, bool):
        _fail(path, "invalid_type", "expected a boolean value")
    return node


def _parse_str(node: object, path: str) -> str:
    if not isinstance(node, str):
        _fail(path, "invalid_type", "expected a string value")
    return node


def _parse_formal_text(node: object, path: str) -> FormalText:
    obj = _require_exact_keys(node, _FORMAL_TEXT_KEYS, path)
    locale = _parse_enum(obj["locale"], f"{path}.locale", _LOCALES)
    if not isinstance(obj["value"], str):
        _fail(f"{path}.value", "invalid_type", "expected a string")
    try:
        return FormalText(obj["value"], locale=locale)  # type: ignore[arg-type]
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid formal es-CL text")


def _parse_declared_value(node: object, path: str) -> object:
    """VALUE 值解析：FormalText dict（{locale, value}）→ FormalText；
    带 ``kind`` 判别 → 结构化值对象；其余原样交给 FieldValue 域校验。"""
    if isinstance(node, dict):
        if set(node) == set(_FORMAL_TEXT_KEYS):
            return _parse_formal_text(node, path)
        if "kind" in node:
            return structured_value_from_dict(node, path)
    return node


def _parse_field_value(node: object, path: str) -> FieldValue:
    obj = _require_exact_keys(node, _FIELD_VALUE_KEYS, path)
    state = _parse_enum(obj["state"], f"{path}.state", _FIELD_STATES)
    if state is FieldState.VALUE:
        value = _parse_declared_value(obj["value"], f"{path}.value")
    else:
        value = obj["value"]
    try:
        return FieldValue(state, value=value)  # type: ignore[arg-type]
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid field value declaration")


def _parse_fields(node: object, path: str) -> dict[str, FieldValue]:
    """fields mapping 严格解析。

    V2 canonical 反序列化**不做 trim/归一**：raw_key 必须本身完整匹配既有
    字段 key 合同（lowercase snake_case，``^[a-z][a-z0-9_]{0,63}$``），否则
    （含任意空白/控制/路径形态/超长/非字符串）一律以固定掩码路径 ``<path>.*``
    与 ``invalid_field_key`` 拒绝，绝不回显输入 key。校验发生在拼路径/解析
    value 之前；因此 ``"marca"`` 与 ``" marca "`` 并存时必失败，绝不静默
    覆盖（strict canonical + 禁止无提示数据损失）。

    本函数不导入/调用 models 私有助手；key 校验正则在此模块内维护。
    """
    if not isinstance(node, dict):
        _fail(path, "invalid_type", "expected a JSON object of field values")
    result: dict[str, FieldValue] = {}
    for raw_key, raw in node.items():
        if not isinstance(raw_key, str):
            _fail(_unknown_field_path(path), "invalid_field_key",
                  "invalid field key")
        if not _FIELD_KEY_RE.fullmatch(raw_key):
            _fail(_unknown_field_path(path), "invalid_field_key",
                  "invalid field key")
        result[raw_key] = _parse_field_value(raw, f"{path}.{raw_key}")
    return result


def _parse_dims(node: object, path: str) -> VariantDims:
    obj = _require_exact_keys(node, _DIMS_KEYS, path)
    try:
        color = None if obj["color"] is None else obj["color"]
        size = None if obj["size"] is None else obj["size"]
        return VariantDims(color=color, size=size)
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid dimension value")


def _parse_basis(node: object, path: str) -> SkuBasis:
    obj = _require_exact_keys(node, _BASIS_KEYS, path)
    try:
        color = None if obj["color"] is None else obj["color"]
        size = None if obj["size"] is None else obj["size"]
        return SkuBasis(style_key=obj["style_key"], color=color, size=size)
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid sku basis snapshot")


def _parse_sku(node: object, path: str) -> SkuRef | None:
    if node is None:
        return None
    obj = _require_exact_keys(node, _SKU_KEYS, path)
    try:
        return SkuRef(internal_sku=obj["internal_sku"],
                      basis=_parse_basis(obj["basis"], f"{path}.basis"))
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid sku reference")


def _parse_media_ref(node: object, path: str) -> MediaRef:
    obj = _require_exact_keys(node, _MEDIA_KEYS, path)
    try:
        return MediaRef(sha256=obj["sha256"], filename=obj["filename"])
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid media reference")


def _parse_media_refs(node: object, path: str) -> tuple[MediaRef, ...]:
    if not isinstance(node, list):
        _fail(path, "invalid_type", "expected a JSON array")
    return tuple(_parse_media_ref(item, f"{path}[{index}]")
                 for index, item in enumerate(node))


def _parse_variant(node: object, path: str) -> Variant:
    if not isinstance(node, dict):
        _fail(path, "invalid_type", "expected a JSON object")
    allowed = tuple(key for key in _VARIANT_KEYS if key != "name")
    if "name" in node:
        obj = _require_exact_keys(node, _VARIANT_KEYS, path)
        name = _parse_formal_text(obj["name"], f"{path}.name")
    else:
        obj = _require_exact_keys(node, allowed, path)
        name = None
    legacy_key = _parse_bool(obj["legacy_key"], f"{path}.legacy_key")
    status = _parse_enum(obj["status"], f"{path}.status", _ITEM_STATUSES)
    dims = _parse_dims(obj["dimensions"], f"{path}.dimensions")
    sku_ref = _parse_sku(obj["sku"], f"{path}.sku")
    fields = _parse_fields(obj["fields"], f"{path}.fields")
    media_refs = _parse_media_refs(obj["detail_media_refs"],
                                   f"{path}.detail_media_refs")
    try:
        return Variant(
            variant_id=obj["variant_id"],
            variant_key=obj["variant_key"],
            legacy_key=legacy_key,
            name=name,
            status=status,
            dimensions=dims,
            fields=fields,
            sku=sku_ref,
            detail_media_refs=media_refs,
        )
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid variant")


def _parse_style(node: object, path: str) -> Style:
    keys = _STYLE_KEYS + (("shared_detail_media",) if isinstance(node, dict) and "shared_detail_media" in node else ())
    obj = _require_exact_keys(node, keys, path)
    name = _parse_formal_text(obj["name"], f"{path}.name")
    status = _parse_enum(obj["status"], f"{path}.status", _ITEM_STATUSES)
    fields = _parse_fields(obj["fields"], f"{path}.fields")
    if not isinstance(obj["variants"], list):
        _fail(f"{path}.variants", "invalid_type", "expected a JSON array")
    variants = tuple(_parse_variant(item, f"{path}.variants[{index}]")
                     for index, item in enumerate(obj["variants"]))
    raw_shared = obj.get("shared_detail_media", {})
    if not isinstance(raw_shared, dict):
        _fail(path, "invalid_type", "invalid shared media map")
    shared = {key: _parse_media_refs(refs, f"{path}.shared_detail_media") for key, refs in raw_shared.items()}
    for variant in variants:
        if variant.status is ItemStatus.ACTIVE and media_group_id(obj["style_id"], variant) in shared and variant.detail_media_refs:
            _fail(path, "invalid_value", "shared media must have one authoritative list")
    try:
        return Style(style_id=obj["style_id"], style_key=obj["style_key"],
                     name=name, status=status, fields=fields,
                     variants=variants, shared_detail_media=shared)
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid style")


def _parse_fact(node: object, path: str) -> SupplementalFact:
    obj = _require_exact_keys(node, _FACT_KEYS, path)
    name_es = _parse_formal_text(obj["name_es"], f"{path}.name_es")
    value_es = _parse_formal_text(obj["value_es"], f"{path}.value_es")
    confidence = _parse_enum(obj["confidence"], f"{path}.confidence",
                             _CONFIDENCES)
    explanation = obj["explanation_zh"]
    if explanation is not None and not isinstance(explanation, str):
        _fail(f"{path}.explanation_zh", "invalid_type", "expected a string or null")
    try:
        return SupplementalFact(
            key=obj["key"], name_es=name_es, value_es=value_es,
            explanation_zh=explanation, source=obj["source"],
            confidence=confidence)
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid supplementary fact")


def product_from_dict(mapping: Mapping[str, object]) -> Product:
    """strict canonical dict → Product；任何形状/内容/语义问题 fail-closed。"""
    if not isinstance(mapping, Mapping):
        raise InvalidArgumentError("product document must be a JSON object",
                                   field="", details={"reason": "invalid_type"})
    # The field was added after the first canonical contract.  Accept old
    # snapshots that omit it, while continuing to reject every other unknown
    # field and every missing required field.
    extra = [key for key in mapping if key not in _PRODUCT_KEYS]
    if extra:
        _fail(_unknown_field_path(""), "unknown_field", "unknown field")
    missing = [key for key in _PRODUCT_REQUIRED_KEYS if key not in mapping]
    if missing:
        _fail(f".{missing[0]}", "missing_field", "missing required field")
    obj = mapping
    name = _parse_formal_text(obj["name"], "name")
    status = _parse_enum(obj["status"], "status", _PRODUCT_STATUSES)
    legacy_key = _parse_bool(obj["legacy_key"], "legacy_key")
    product_type_key = _parse_str(obj["product_type_key"], "product_type_key")
    adapter_version = _parse_str(obj["adapter_version"], "adapter_version")
    fields = _parse_fields(obj["fields"], "fields")
    if not isinstance(obj["styles"], list):
        _fail("styles", "invalid_type", "expected a JSON array")
    styles = tuple(_parse_style(item, f"styles[{index}]")
                   for index, item in enumerate(obj["styles"]))
    if not isinstance(obj["supplementary_facts"], list):
        _fail("supplementary_facts", "invalid_type", "expected a JSON array")
    facts = tuple(_parse_fact(item, f"supplementary_facts[{index}]")
                  for index, item in enumerate(obj["supplementary_facts"]))
    try:
        size_measurements = records_from_public(obj.get("size_measurements", []))
    except InvalidArgumentError as exc:
        _fail(exc.field or "size_measurements", "invalid_value",
              "invalid size measurement data")
    try:
        return Product(
            product_id=obj["product_id"],
            product_key=obj["product_key"],
            product_type_key=product_type_key,
            adapter_version=adapter_version,
            legacy_key=legacy_key,
            name=name,
            status=status,
            fields=fields,
            styles=styles,
            supplementary_facts=facts,
            source_description=obj.get("source_description"),
            size_measurements=size_measurements,
        )
    except ValidationFailedError:
        raise  # 语义不变量（重复身份等）保持其聚合 issue 原样上抛
    except InvalidArgumentError as exc:
        _fail(exc.field or "", "invalid_value",
              "invalid product document value")


# ---------------------------------------------------------------------------
# JSON 文本入口（重复键检测 + 语法错误安全包装）
# ---------------------------------------------------------------------------


class _DuplicateKeyError(ValueError):
    pass


def _reject_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError
        result[key] = value
    return result


def product_from_json(text: str) -> Product:
    """strict canonical JSON → Product。

    对 JSON 文本使用 object_pairs_hook 拒绝**任意层级**重复键；duplicate_key
    与 malformed_json 错误只暴露固定安全 message（不回显键名、输入正文或
    位置附带的正文片段），杜绝泄露超长/敏感输入。
    """
    if not isinstance(text, str):
        raise InvalidArgumentError("JSON document must be a string",
                                   field="", details={"reason": "invalid_type"})
    try:
        document = json.loads(text, object_pairs_hook=_reject_duplicate_pairs)
    except _DuplicateKeyError:
        _fail("", "duplicate_key",
              "JSON object contains a duplicate key")
    except json.JSONDecodeError as exc:
        _fail("", "malformed_json",
              f"invalid JSON document at character {exc.pos}")
    return product_from_dict(document)


__all__ = [
    "product_from_dict",
    "product_from_json",
    "product_to_dict",
    "product_to_json",
]
