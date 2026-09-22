"""AI Intake 输出的确定性、无副作用归一化。

该模块只处理已经完成禁止/敏感字段过滤的 JSON object。它严格以调用方给出的
输出 Schema 为边界：已声明的可选字段遇到 ``null`` 或空白字符串时删除；数组和
嵌套 object 按 ``properties`` / ``items`` 递归处理。没有 properties 的 object 是
业务 value object，不能进入其内部猜测或改写。

Intake 领域默认值包括首版主图名称、品牌 ``Genérica``，以及由合法西语商品名
直接生成的商品 key 候选。品牌默认只在 product_fields 中缺失或明确为空时注入；
其它缺失事实一律留给 Schema / 严格映射拒绝。
"""

from __future__ import annotations

import copy
import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from commerce_ops.application.contracts.errors import FieldIssue

from .contracts import DEFAULT_HERO_VERSION_NAME

_OPTIONAL_EMPTY = "normalized_optional_empty"
_DEFAULTED = "normalized_default"
_CANDIDATE = "normalized_candidate"
_DEFAULT_BRAND = "default_brand"

_OPTIONAL_EMPTY_MESSAGE = "optional empty value removed during normalization"
_DEFAULT_MESSAGE = "default value supplied during normalization"
_CANDIDATE_MESSAGE = "candidate generated deterministically from name_es"
_DEFAULT_BRAND_MESSAGE = (
    "default_brand supplied as a system default; it is not model evidence"
)

_DEFAULT_BRAND_VALUE: dict[str, Any] = {
    "state": "value",
    "value": {"locale": "es-CL", "value": "Genérica"},
}


def normalize_intake_output(
    *,
    value: object,
    schema: object,
) -> tuple[dict[str, Any], tuple[FieldIssue, ...]]:
    """按 Intake 输出 Schema 归一化并返回 ``(新对象, warnings)``。

    输入和 Schema 都由 ``AiService`` 在调用前校验；这里仍对形状作窄防御，任何
    违约直接抛出 ``ValueError``，由服务层转换为稳定的 fail-closed 结果。输入
    始终深拷贝，保证调用方持有的解析结果不被修改。
    """
    if not isinstance(value, Mapping) or not isinstance(schema, Mapping):
        raise ValueError("normalization requires an object and schema")
    copied = copy.deepcopy(dict(value))
    root_schema = copy.deepcopy(dict(schema))
    warnings: list[FieldIssue] = []

    # 领域默认值必须先于通用 optional-empty 清洗，否则会被当成可选字段删除。
    _normalize_intake_defaults(copied, root_schema, warnings)
    normalized = _normalize_node(copied, root_schema, path="", warnings=warnings)
    if not isinstance(normalized, dict):  # pragma: no cover - defensive
        raise ValueError("normalized intake output must remain an object")
    return normalized, tuple(warnings)


def _normalize_intake_defaults(
    value: dict[str, Any],
    schema: Mapping[str, Any],
    warnings: list[FieldIssue],
) -> None:
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return

    hero_key = "initial_hero_version_name"
    if hero_key in properties and _is_empty(value.get(hero_key)):
        value[hero_key] = DEFAULT_HERO_VERSION_NAME
        warnings.append(FieldIssue(
            field=hero_key,
            code=_DEFAULTED,
            message=_DEFAULT_MESSAGE,
        ))

    candidate_key = "product_key_candidate"
    if candidate_key in properties and _is_empty(value.get(candidate_key)):
        slug = _slug_from_name(value.get("name_es"))
        if slug is not None:
            value[candidate_key] = slug
            warnings.append(FieldIssue(
                field=candidate_key,
                code=_CANDIDATE,
                message=_CANDIDATE_MESSAGE,
            ))

    _normalize_default_brand(value, properties, warnings)


def _normalize_default_brand(
    value: dict[str, Any],
    properties: Mapping[str, Any],
    warnings: list[FieldIssue],
) -> None:
    """在 Proposal 的 product_fields 边界补齐类型化品牌默认值。

    归一化只处理明确的缺失语义：没有字段、``null``、空白字符串和
    ``{"state":"unset"}``。非法容器/重复字段保持原样，交给 Schema 或严格映射
    fail-closed；已有非空品牌对象也完全保留，避免把模型事实替换成默认值。
    """
    product_fields_schema = properties.get("product_fields")
    if not isinstance(product_fields_schema, Mapping):
        return
    item_schema = product_fields_schema.get("items")
    item_properties = item_schema.get("properties") if isinstance(item_schema, Mapping) else None
    if not isinstance(item_properties, Mapping):
        return
    brand_key = _brand_field_key(item_properties, value.get("product_fields"))
    if brand_key is None:
        # 首轮通用 Schema 可能已按历史兼容键注入默认 brand；目标 Definition
        # 若明确声明没有品牌键，只移除这个由本模块生成的默认，保留模型未知
        # 字段供严格校验报告，避免 generic Apply 被系统默认阻断。
        field_schema = item_properties.get("field_key")
        enum = field_schema.get("enum") if isinstance(field_schema, Mapping) else None
        if isinstance(enum, (list, tuple)):
            fields = value.get("product_fields")
            if isinstance(fields, list):
                value["product_fields"] = [
                    item for item in fields
                    if not _is_system_default_brand_field(item)
                ]
        return
    if "product_fields" not in value or _is_empty(value.get("product_fields")):
        value["product_fields"] = [_default_brand_field(brand_key)]
        warnings.append(FieldIssue(
            field=f"product_fields.{brand_key}",
            code=_DEFAULTED,
            message=_DEFAULT_BRAND_MESSAGE,
        ))
        return
    fields = value["product_fields"]
    if not isinstance(fields, list):
        return
    alternate_brand_fields = [
        item for item in fields
        if isinstance(item, Mapping)
        and item.get("field_key") in {"brand", "marca"}
        and item.get("field_key") != brand_key
    ]
    if alternate_brand_fields:
        generated_alternates = [
            item for item in alternate_brand_fields
            if _is_system_default_brand_field(item)
        ]
        if len(alternate_brand_fields) == 1 and len(generated_alternates) == 1:
            replacement = dict(generated_alternates[0])
            replacement["field_key"] = brand_key
            fields[fields.index(generated_alternates[0])] = replacement
            return
        # 保留另一种品牌键，让正式类型校验报告 unknown_field；追加当前
        # Schema 的键会制造两个品牌事实并掩盖原始模型输出。
        return
    brand_fields = [
        item for item in fields
        if isinstance(item, Mapping) and item.get("field_key") == brand_key
    ]
    if len(brand_fields) > 1:
        # 重复品牌是严格映射错误；不要去重或默默选择一个。
        return
    if not brand_fields:
        fields.append(_default_brand_field(brand_key))
        warnings.append(FieldIssue(
            field=f"product_fields.{brand_key}",
            code=_DEFAULTED,
            message=_DEFAULT_BRAND_MESSAGE,
        ))
        return
    field = brand_fields[0]
    if _brand_value_is_empty(field.get("value")):
        replacement = _default_existing_brand_field(field)
        fields[fields.index(field)] = replacement
        warnings.append(FieldIssue(
            field=f"product_fields.{brand_key}",
            code=_DEFAULTED,
            message=_DEFAULT_BRAND_MESSAGE,
        ))


def _brand_field_key(properties: Mapping[str, Any], fields: object) -> str | None:
    """选择当前 Proposal Schema 允许的品牌字段名。

    生产正式类型通过 ``field_key.enum`` 声明 ``marca``；通用兼容 schema 没有
    enum，使用历史 AI 语义键 ``brand``。声明了其它字段集合且不含品牌时不追加，
    避免把默认值变成该类型的 ``unknown_field``。
    """
    field_schema = properties.get("field_key")
    enum = field_schema.get("enum") if isinstance(field_schema, Mapping) else None
    if enum is None:
        if isinstance(fields, list):
            existing = {
                item.get("field_key")
                for item in fields
                if isinstance(item, Mapping)
                and item.get("field_key") in {"brand", "marca"}
            }
            if len(existing) == 1:
                return next(iter(existing))
            # 通用初始 Schema 对字段 key 保持开放，但一个已有的事实列表
            # 仍由严格的目标 Definition 决定允许字段。此时追加 brand 会把
            # 通用事实稿变成 unknown_field；只有真正空容器才可使用历史 brand
            # 兼容键，目标类型 Schema 则通过 enum 明确选择 brand/marca。
            if fields:
                return None
        return "brand"
    if not isinstance(enum, (list, tuple)):
        return None
    keys = {item for item in enum if isinstance(item, str)}
    if "marca" in keys:
        return "marca"
    if "brand" in keys:
        return "brand"
    return None


def _default_brand_field(field_key: str) -> dict[str, Any]:
    return {
        "field_key": field_key,
        "value": copy.deepcopy(_DEFAULT_BRAND_VALUE),
        "label_zh": "品牌",
        "explanation_zh": "未提供品牌信息，已使用系统默认品牌；这不是模型证据。",
        "confidence": "low",
        "evidence": [],
        "warning_codes": [_DEFAULT_BRAND],
    }


def _default_existing_brand_field(
    field: Mapping[str, Any],
) -> dict[str, Any]:
    """替换合法空值，同时保留任何未知/非法元数据供严格映射拒绝。"""
    replacement = dict(field)
    replacement["value"] = copy.deepcopy(_DEFAULT_BRAND_VALUE)

    confidence = field.get("confidence")
    if isinstance(confidence, str) and confidence in {"high", "medium", "low"}:
        replacement["confidence"] = "low"

    evidence = field.get("evidence")
    if isinstance(evidence, list) and all(_is_valid_evidence_item(item) for item in evidence):
        replacement["evidence"] = []

    warning_codes = field.get("warning_codes")
    if isinstance(warning_codes, list) and all(isinstance(item, str) for item in warning_codes):
        replacement["warning_codes"] = [*warning_codes, _DEFAULT_BRAND]
    elif "warning_codes" not in field:
        replacement["warning_codes"] = [_DEFAULT_BRAND]

    if isinstance(field.get("label_zh"), str):
        replacement["label_zh"] = "品牌"
    if isinstance(field.get("explanation_zh"), str):
        replacement["explanation_zh"] = "未提供品牌信息，已使用系统默认品牌；这不是模型证据。"
    return replacement


def _is_valid_evidence_item(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    if set(value) != {"evidence_type", "source_id", "summary_zh"}:
        return False
    return all(isinstance(value[key], str) for key in value)


def _is_system_default_brand_field(value: object) -> bool:
    if not isinstance(value, Mapping):
        return False
    if value.get("field_key") not in {"brand", "marca"}:
        return False
    return dict(value) == _default_brand_field(value["field_key"])


def _brand_value_is_empty(value: object) -> bool:
    if value is None or (isinstance(value, str) and not value.strip()):
        return True
    if not isinstance(value, Mapping):
        return False
    if (
        value.get("state") == "unset"
        and set(value) <= {"state", "value"}
        and ("value" not in value or value.get("value") is None)
    ):
        return True
    # Canonical FieldValue(TEXT) with an empty FormalText is another explicit
    # empty semantic; malformed nested shapes are intentionally left untouched.
    if value.get("state") != "value":
        return False
    inner = value.get("value")
    return (
        isinstance(inner, Mapping)
        and set(value) == {"state", "value"}
        and set(inner) == {"locale", "value"}
        and inner.get("locale") == "es-CL"
        and isinstance(inner.get("value"), str)
        and not inner["value"].strip()
    )


def _normalize_node(
    value: Any,
    schema: Mapping[str, Any],
    *,
    path: str,
    warnings: list[FieldIssue],
) -> Any:
    type_name = schema.get("type")
    if type_name == "object" and isinstance(value, dict):
        properties = schema.get("properties")
        if not isinstance(properties, Mapping):
            # An object without declared properties is a business value object. Keep
            # it opaque, including its nested nulls and whitespace strings.
            return value
        required_raw = schema.get("required")
        required = {
            item for item in required_raw
            if isinstance(item, str)
        } if isinstance(required_raw, (list, tuple)) else set()
        result: dict[str, Any] = {}
        for key, item in value.items():
            prop_schema = properties.get(key)
            child_path = _path_join(path, key)
            if (
                isinstance(key, str)
                and key in properties
                and key not in required
                and _is_empty(item)
            ):
                warnings.append(FieldIssue(
                    field=child_path,
                    code=_OPTIONAL_EMPTY,
                    message=_OPTIONAL_EMPTY_MESSAGE,
                ))
                continue
            if isinstance(prop_schema, Mapping):
                result[key] = _normalize_node(
                    item,
                    prop_schema,
                    path=child_path,
                    warnings=warnings,
                )
            else:
                result[key] = item
        return result
    if type_name == "array" and isinstance(value, list):
        item_schema = schema.get("items")
        if not isinstance(item_schema, Mapping):
            return value
        return [
            _normalize_node(
                item,
                item_schema,
                path=_path_join(path, str(index)),
                warnings=warnings,
            )
            for index, item in enumerate(value)
        ]
    return value


def _is_empty(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _path_join(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _slug_from_name(value: object) -> str | None:
    """从西语商品名生成 ASCII kebab slug；不翻译、不补充语义。

    NFKD 只消除重音，随后仅保留 ASCII 字母/数字序列。名称为空、含控制字符、
    归一后无可用 ASCII 词或结果超出领域 key 长度时返回 ``None``，让严格 Schema
    与映射门禁拒绝，而不是伪造候选。
    """
    if not isinstance(value, str):
        return None
    name = value.strip()
    if not name or any(ord(char) < 0x20 or ord(char) == 0x7F for char in name):
        return None
    decomposed = unicodedata.normalize("NFKD", name)
    ascii_text = "".join(
        char for char in decomposed
        if ord(char) < 128 and not unicodedata.combining(char)
    ).lower()
    words = re.findall(r"[a-z0-9]+", ascii_text)
    if not words:
        return None
    slug = "-".join(words)
    if len(slug) > 200:
        return None
    return slug


__all__ = ["normalize_intake_output"]
