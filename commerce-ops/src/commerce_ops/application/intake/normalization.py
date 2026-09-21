"""AI Intake 输出的确定性、无副作用归一化。

该模块只处理已经完成禁止/敏感字段过滤的 JSON object。它严格以调用方给出的
输出 Schema 为边界：已声明的可选字段遇到 ``null`` 或空白字符串时删除；数组和
嵌套 object 按 ``properties`` / ``items`` 递归处理。没有 properties 的 object 是
业务 value object，不能进入其内部猜测或改写。

仅有两项 Intake 领域默认值属于本模块的明确合同：首版主图名称，以及由合法
西语商品名直接生成的商品 key 候选。其它缺失事实一律留给 Schema / 严格映射拒绝。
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

_OPTIONAL_EMPTY_MESSAGE = "optional empty value removed during normalization"
_DEFAULT_MESSAGE = "default value supplied during normalization"
_CANDIDATE_MESSAGE = "candidate generated deterministically from name_es"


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
