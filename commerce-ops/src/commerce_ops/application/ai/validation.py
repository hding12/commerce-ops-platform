"""AI 输出确定性校验（V2 S3-02，plans/2026-09-05-v2-stage3-intake-ai-interface-contract.md §3）。

本模块只做纯函数与纯校验器（只用 Python 标准库 + 已冻结
``application.contracts``），不含任何 IO / 网络 / 存储 / Provider 实现：

- ``parse_single_json_object``：模型响应**只接受单个严格 JSON object**。拒绝
  markdown fence、空响应、非法 JSON、任意层级重复键、NaN/Infinity/-Infinity
  非有限常量、object 之后的尾随内容、顶层非 object。失败抛
  ``AiResponseFormatError``（携带稳定 ``reason``，不携带响应内容）。
- ``filter_forbidden_decision_fields``：Schema 验证前**递归移除**禁止决策字段
  （price/cost/stock/inventory/publish/publish_decision；按归一化键名比较，
  大小写与嵌套不可绕过），每条移除记录稳定 warning（``forbidden_field_removed``
  + 点分路径），**不含被移除的值**；禁止字段不得进入 Proposal。
- ``PureSchemaValidator``：默认纯输出 Schema 校验器（注入式
  ``OutputValidator`` Port 的一个实现）。支持 object/array/string/integer/
  number/boolean/null、required、properties、items 与 enum；返回稳定字段问题。
- ``validate_schema_structure``：请求构造时对输出 Schema 文档做结构性预检
  （fail-closed，不合法即拒绝请求构造）。
- ``json_stable_dumps``：确定性 JSON 序列化（sort_keys + 紧凑分隔符 +
  UTF-8 原样），供请求体 / 上下文 / Schema 冻结表达使用。
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import Any

from commerce_ops.application.contracts.errors import FieldIssue, InvalidArgumentError

# --------------------------------------------------------------------------
# 禁止决策字段（AI 永不直接修改成本/售价/库存/发布决定；V2 设计 18.2）。
# 归一化键名 = 小写 + 去除非字母数字；比较忽略大小写 / 连字符 / 下划线，
# 但**不是**前缀或子串匹配（subtotal / inventory_status / publish_note 保留）。
# --------------------------------------------------------------------------
_FORBIDDEN_FIELD_NORMALIZED = frozenset(
    {"price", "cost", "stock", "inventory", "publish", "publishdecision"}
)

_REMOVE_FIELD_MESSAGE = "forbidden decision field removed from AI output"


def _normalized_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _is_forbidden_field_key(key: str) -> bool:
    if not isinstance(key, str):
        return False
    return _normalized_key(key) in _FORBIDDEN_FIELD_NORMALIZED


def filter_forbidden_decision_fields(
    value: Mapping[str, Any],
) -> tuple[dict[str, Any], list[FieldIssue]]:
    """递归移除禁止决策字段并返回 ``(filtered, warnings)``。

    输入必须是顶层 Mapping（来自严格 JSON object 解析）；对嵌套 dict/list
    递归处理，禁止键连同其子树一并移除；不修改输入（返回全新容器）。
    warning 的 ``field`` 为点分/下标路径（如 ``variants[0].inventory``），
    code 恒为 ``forbidden_field_removed``，message 稳定且不含被移除的值。
    """
    warnings: list[FieldIssue] = []
    filtered = _strip_forbidden(value, path="", warnings=warnings)
    return filtered, warnings


def _strip_forbidden(value: Any, *, path: str, warnings: list[FieldIssue]) -> Any:
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            child_path = f"{path}.{key}" if path else key
            if isinstance(key, str) and _is_forbidden_field_key(key):
                warnings.append(FieldIssue(field=child_path, code="forbidden_field_removed", message=_REMOVE_FIELD_MESSAGE))
                continue
            result[key] = _strip_forbidden(item, path=child_path, warnings=warnings)
        return result
    if isinstance(value, list):
        return [_strip_forbidden(item, path=f"{path}[{index}]", warnings=warnings) for index, item in enumerate(value)]
    return value


# --------------------------------------------------------------------------
# 敏感键名（参数 / context / proposal / 模型输出通用规则）
# --------------------------------------------------------------------------
# 语义（稳定且不过度误伤统计字段）：
# - 归一化（小写 + 去非字母数字）后**精确等于**凭证黑名单 → 敏感
#   （token / access_token / refresh_token / authorization / cookie / …）。
# - 词级判定：对键做分隔符 + camelCase 词切分后，任一词命中凭证词
#   （token/password/secret/credential/authorization/authentication/cookie）
#   即敏感，**但 token 后紧跟统计词（count/total/usage/remaining/limit 等）时
#   视为统计字段放行**（token_count / tokenCount 不误伤）。
# - api_key 形态：key 前一词为 api 时敏感（openai_api_key / openaiApiKey）。
# - 由此 openai_api_key / bearer_token / database_password / client_secret_value
#   一律拒绝；product_key / skuKey / token_count / total_tokens 等业务标识与
#   统计字段正常放行。
# --------------------------------------------------------------------------

_SENSITIVE_EXACT_NORMALIZED = frozenset(
    {
        "token",
        "accesstoken",
        "refreshtoken",
        "authorization",
        "authentication",
        "cookie",
        "setcookie",
        "secret",
        "clientsecret",
        "apikey",
        "password",
        "credential",
    }
)

_SENSITIVE_WORDS = frozenset(
    {"token", "password", "secret", "credential", "authorization", "authentication", "cookie", "setcookie"}
)

# token 后紧跟这些词时是统计量（token 计数/用量），不是凭证载体。
_TOKEN_STAT_WORDS = frozenset(
    {"count", "counts", "total", "usage", "remaining", "limit", "max", "min", "length", "size", "available", "used"}
)


def _split_key_words(key: str) -> list[str]:
    """把键名切分为词：先拆 camelCase，再按非字母数字分隔，全小写。"""
    step = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    step = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", step)
    return [word for word in re.split(r"[^A-Za-z0-9]+", step.lower()) if word]


def is_sensitive_key_name(key: str) -> bool:
    """判定键名是否承载凭证；统计/业务标识字段不误伤。"""
    if not isinstance(key, str):
        return False
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    if normalized in _SENSITIVE_EXACT_NORMALIZED:
        return True
    words = _split_key_words(key)
    for index, word in enumerate(words):
        if word in _SENSITIVE_WORDS:
            if word == "token" and index + 1 < len(words) and words[index + 1] in _TOKEN_STAT_WORDS:
                continue
            return True
        if word == "key" and index > 0 and words[index - 1] == "api":
            return True
    return False


_REMOVE_SENSITIVE_MESSAGE = "sensitive field removed from AI output"


def strip_sensitive_fields(value: Mapping[str, Any]) -> tuple[dict[str, Any], list[FieldIssue]]:
    """递归移除敏感键并返回 ``(cleaned, warnings)``（与禁止字段同路径语义）。

    供 service 在 Schema 校验前对模型输出执行，确保模型输出不能把 token/
    secret/credential 等键（含大小写/分隔符/camelCase 变体与嵌套）带入
    Proposal。warning code 恒为 ``sensitive_field_removed``，不含被移除值。
    """
    warnings: list[FieldIssue] = []
    cleaned = _strip_sensitive(value, path="", warnings=warnings)
    return cleaned, warnings


def _strip_sensitive(value: Any, *, path: str, warnings: list[FieldIssue]) -> Any:
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            child_path = f"{path}.{key}" if path else key
            if isinstance(key, str) and is_sensitive_key_name(key):
                warnings.append(FieldIssue(field=child_path, code="sensitive_field_removed", message=_REMOVE_SENSITIVE_MESSAGE))
                continue
            result[key] = _strip_sensitive(item, path=child_path, warnings=warnings)
        return result
    if isinstance(value, list):
        return [_strip_sensitive(item, path=f"{path}[{index}]", warnings=warnings) for index, item in enumerate(value)]
    return value


# --------------------------------------------------------------------------
# 严格单一 JSON object 解析
# --------------------------------------------------------------------------

_PARSE_REASON_MESSAGE: dict[str, str] = {
    "empty": "model response is empty",
    "markdown_fence": "model response must not be wrapped in a markdown code fence",
    "invalid_json": "model response is not valid JSON",
    "duplicate_key": "model response must not contain duplicate keys",
    "non_finite_number": "model response must not contain non-finite numbers",
    "trailing_content": "model response must be a single JSON value without trailing content",
    "non_object": "model response must be a single JSON object",
}


class AiResponseFormatError(ValueError):
    """模型响应不是单个严格 JSON object。只携带稳定 ``reason``，不含响应内容。"""

    def __init__(self, reason: str) -> None:
        if reason not in _PARSE_REASON_MESSAGE:
            raise ValueError("unknown response format reason")
        super().__init__(_PARSE_REASON_MESSAGE[reason])
        self.reason = reason

    def __str__(self) -> str:
        return _PARSE_REASON_MESSAGE[self.reason]


class _RejectedValue(ValueError):
    """内部：JSON hook 拒绝（重复键 / 非有限常量），只携带稳定 reason。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: set[str] = set()
    for key, _value in pairs:
        if key in seen:
            raise _RejectedValue("duplicate_key")
        seen.add(key)
    return dict(pairs)


def _reject_non_finite_constant(_constant: str) -> Any:
    raise _RejectedValue("non_finite_number")


def parse_single_json_object(text: object) -> dict[str, Any]:
    """把模型原始文本解析为单个严格 JSON object。

    允许模型常见的外围空白和单层 Markdown JSON fence 包裹；除此之外不
    猜测、不修复、不接受额外自然语言。失败抛 ``AiResponseFormatError``（reason ∈
    稳定集合）；响应保留决策由调用方（AiService）负责。
    """
    if not isinstance(text, str):
        raise AiResponseFormatError("invalid_json")
    stripped = text.strip()
    if not stripped:
        raise AiResponseFormatError("empty")
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        opening = lines[0].strip().lower() if lines else ""
        if opening not in {"```", "```json"} or len(lines) < 3:
            raise AiResponseFormatError("markdown_fence")
        if lines[-1].strip() != "```":
            raise AiResponseFormatError("markdown_fence")
        stripped = "\n".join(lines[1:-1]).strip()
        if not stripped or "```" in stripped:
            raise AiResponseFormatError("markdown_fence")
    decoder = json.JSONDecoder(
        object_pairs_hook=_reject_duplicate_keys,
        parse_constant=_reject_non_finite_constant,
    )
    try:
        parsed, end = decoder.raw_decode(stripped)
    except _RejectedValue as exc:
        raise AiResponseFormatError(exc.reason) from None
    except ValueError:
        raise AiResponseFormatError("invalid_json") from None
    remainder = stripped[end:].strip()
    if remainder:
        raise AiResponseFormatError("trailing_content")
    if not isinstance(parsed, dict):
        raise AiResponseFormatError("non_object")
    return parsed


# --------------------------------------------------------------------------
# 输出 Schema 结构性预检（请求构造时执行，fail-closed）
# --------------------------------------------------------------------------

_ALLOWED_SCHEMA_TYPES = frozenset(
    {"string", "integer", "number", "boolean", "object", "array", "null"}
)


def validate_schema_structure(schema: object, *, field: str = "schema") -> None:
    """校验输出 Schema 文档结构；不合法抛 InvalidArgumentError（不回显内容）。"""
    if not isinstance(schema, Mapping):
        raise InvalidArgumentError(
            "invalid output schema",
            details={"field": field, "reason": "invalid_schema"},
        )
    try:
        _check_schema_node(schema, root=True)
    except InvalidArgumentError:
        raise
    except Exception:
        raise InvalidArgumentError(
            "invalid output schema",
            details={"field": field, "reason": "invalid_schema"},
        ) from None
    if schema.get("type") != "object":
        raise InvalidArgumentError(
            "invalid output schema",
            details={"field": field, "reason": "invalid_schema"},
        )


def _check_schema_node(node: Mapping[str, Any], *, root: bool) -> None:
    if not isinstance(node, Mapping):
        raise InvalidArgumentError(
            "invalid output schema",
            details={"field": "schema", "reason": "invalid_schema"},
        )
    type_name = node.get("type")
    if not isinstance(type_name, str) or type_name not in _ALLOWED_SCHEMA_TYPES:
        raise InvalidArgumentError(
            "invalid output schema",
            details={"field": "schema", "reason": "invalid_schema"},
        )
    if type_name == "object":
        properties = node.get("properties")
        if properties is not None:
            if not isinstance(properties, Mapping):
                raise InvalidArgumentError(
                    "invalid output schema",
                    details={"field": "schema", "reason": "invalid_schema"},
                )
            for prop_schema in properties.values():
                _check_schema_node(prop_schema, root=False)  # type: ignore[arg-type]
            required = node.get("required")
            if required is not None:
                if (
                    not isinstance(required, (list, tuple))
                    or not all(isinstance(name, str) for name in required)
                    or any(name not in properties for name in required)
                ):
                    raise InvalidArgumentError(
                        "invalid output schema",
                        details={"field": "schema", "reason": "invalid_schema"},
                    )
    elif type_name == "array":
        items = node.get("items")
        if not isinstance(items, Mapping):
            raise InvalidArgumentError(
                "invalid output schema",
                details={"field": "schema", "reason": "invalid_schema"},
            )
        _check_schema_node(items, root=False)


# --------------------------------------------------------------------------
# 默认纯输出 Schema 校验器（OutputValidator Port 的注入实现）
# --------------------------------------------------------------------------

_MISSING_MESSAGE = "required field is missing"
_TYPE_MESSAGE = "field value has an invalid type"
_ENUM_MESSAGE = "field value is not one of the allowed values"


class PureSchemaValidator:
    """确定性的最小 JSON-Schema 子集校验器（纯函数，无副作用）。

    支持根 object 的 ``properties`` / ``required``、每属性的 ``type`` 与
    ``enum``、array 的 ``items``、object 属性的递归嵌套。未声明的多余键
    允许（宽松收尾，避免 AI 输出过多字段即失败）；其余语义失败返回稳定
    ``FieldIssue``。结构性问题（schema 不是合法文档）在请求构造时已被
    ``validate_schema_structure`` 拒绝，此处只做值校验。
    """

    def validate(self, *, value: object, schema: object) -> list[FieldIssue]:
        if not isinstance(value, dict) or not isinstance(schema, dict):
            return [FieldIssue(field="value", code="invalid_type", message=_TYPE_MESSAGE)]
        issues: list[FieldIssue] = []
        self._validate_object(value, schema, issues=issues, path="")
        return issues

    def _validate_object(
        self,
        value: dict[str, Any],
        schema: dict[str, Any],
        *,
        issues: list[FieldIssue],
        path: str,
    ) -> None:
        properties = schema.get("properties")
        if properties is not None and not isinstance(properties, dict):
            return
        properties = properties if isinstance(properties, dict) else {}
        required = schema.get("required")
        if isinstance(required, list):
            for name in required:
                if isinstance(name, str) and name not in value:
                    issues.append(
                        FieldIssue(field=_join(path, name), code="missing_required_field", message=_MISSING_MESSAGE)
                    )
        for name, prop_schema in properties.items():
            if name in value:
                self._check_value(value[name], prop_schema, field=_join(path, name), issues=issues)  # type: ignore[arg-type]

    def _check_value(
        self,
        value: Any,
        schema: object,
        *,
        field: str,
        issues: list[FieldIssue],
    ) -> None:
        if not isinstance(schema, dict):
            return
        type_name = schema.get("type")
        allowed = schema.get("enum")
        type_ok = _type_matches(type_name, value)
        if not type_ok:
            issues.append(FieldIssue(field=field, code="invalid_type", message=_TYPE_MESSAGE))
            return
        if isinstance(allowed, list) and value not in allowed:
            issues.append(FieldIssue(field=field, code="value_not_allowed", message=_ENUM_MESSAGE))
            return
        if type_name == "object" and isinstance(value, dict):
            self._validate_object(value, schema, issues=issues, path=field)
        elif type_name == "array" and isinstance(value, list):
            items = schema.get("items")
            if isinstance(items, dict):
                for index, item in enumerate(value):
                    self._check_value(item, items, field=f"{field}[{index}]", issues=issues)


def _type_matches(type_name: object, value: Any) -> bool:
    if type_name == "null":
        return value is None
    if type_name == "boolean":
        return isinstance(value, bool)
    if type_name == "string":
        return isinstance(value, str)
    if type_name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and (not isinstance(value, float) or math.isfinite(value))
    if type_name == "object":
        return isinstance(value, dict)
    if type_name == "array":
        return isinstance(value, list)
    return False


def _join(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


# --------------------------------------------------------------------------
# 确定性 JSON 序列化
# --------------------------------------------------------------------------

def json_stable_dumps(value: object) -> str:
    """确定性 JSON 序列化：键排序 + 紧凑分隔符 + UTF-8 原样输出。

    同输入必得同输出（含嵌套），用于请求体、上下文与 Schema 的冻结表达。
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
