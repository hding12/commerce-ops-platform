"""core.product_types 严格 JSON 映射/loader 与 canonical serializer（S2-01B2）。

合同要点（与 core.v2 序列化同纪律）：

- ``definition_to_dict`` 输出 canonical dict：固定 key 顺序语义；字段按
  field_key 排序、作用域策略按 Product→Style→Variant 排序、允许状态按状态
  值排序、枚举选项按 code 排序、允许单位排序、身份维度按固定 color→size
  顺序；输入顺序变化不改变 canonical JSON。文案模板/描述字段保持语义顺序。
- ``definition_to_json`` 输出紧凑、键排序、无多余空白的确定性 JSON。
- ``definition_from_dict`` / ``definition_from_json`` 严格反序列化：固定
  schema 与精确字段集合；未知/缺失字段、重复 JSON key（object_pairs_hook
  全层级检测）、坏 enum、坏版本、坏引用、错误类型、约束形状与字段类型不
  符、非 canonical B1 十进制文本、float 数字与媒体门槛降低一律 fail-closed。
  ``definition_from_dict`` 接受 collections.abc.Mapping（含 MappingProxyType/
  UserDict），每个对象节点先安全复制为普通 dict；Mapping 读取/迭代异常与
  JSON 极端嵌套（RecursionError）均包装为安全 DomainError，不回显原异常。
- 错误统一为既有 ``DomainError`` 家族（``ValidationFailedError``）；loader
  结构错误单点失败（稳定 code/掩码路径），定义构造语义错误（重复字段、
  identity 与维度不一致、文案引用）以聚合 issue 原样上抛。公开错误**不回显**
  任意 object key、路径或输入正文；重复键错误使用固定安全 message。
- 本模块不读取文件/目录/环境/SQLite/网络；不实现单位换算或 Product 校验。

示例：

    from core.product_types import definition_from_json, definition_to_json
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Final

from core.v2.enums import (
    DIMENSION_ORDER,
    DimensionKey,
    FieldScope,
    FieldState,
    Locale,
)
from core.v2.errors import (
    DomainError,
    FieldIssue,
    InvalidArgumentError,
    ValidationFailedError,
)
from core.v2.fields import FormalText
from core.v2.values import DecimalValue

from .definition import (
    CONSTRAINTS_BY_FIELD_TYPE,
    DEFINITION_SCHEMA_VERSION,
    BooleanConstraint,
    CopyRules,
    DecimalConstraint,
    DimensionPolicy,
    DimensionUsage,
    DurationConstraint,
    EnumConstraint,
    EnumOptionDefinition,
    FieldConstraint,
    FieldDefinition,
    FieldType,
    IdentifierConstraint,
    ImageOrientationPolicy,
    IntegerConstraint,
    MeasurementConstraint,
    MediaRequirements,
    MultiEnumConstraint,
    ProductTypeDefinition,
    RangeConstraint,
    ScopeFieldPolicy,
    TextConstraint,
    UniquenessPolicy,
)

# ---------------------------------------------------------------------------
# 固定 schema key 集合与枚举文本映射
# ---------------------------------------------------------------------------

_TOP_KEYS: Final[tuple[str, ...]] = (
    "definition_schema_version", "product_type_key", "sku_category_code",
    "name_es", "name_zh", "adapter_version", "fields", "dimension_policy",
    "uniqueness", "copy_rules", "media_requirements")
_FIELD_KEYS: Final[tuple[str, ...]] = (
    "field_key", "field_type", "constraints", "label_es", "label_zh",
    "explanation_zh", "scope_policies")
_POLICY_KEYS: Final[tuple[str, ...]] = (
    "scope", "required", "allowed_states")
_FORMAL_TEXT_KEYS: Final[tuple[str, ...]] = ("locale", "value")
_OPTION_KEYS: Final[tuple[str, ...]] = ("code", "label_es")
_DIMS_KEYS: Final[tuple[str, ...]] = ("color", "size")
_UNIQUENESS_KEYS: Final[tuple[str, ...]] = (
    "identity_dimensions", "multiple_styles_allowed")
_COPY_KEYS: Final[tuple[str, ...]] = (
    "name_template_fields", "description_fields")
_MEDIA_KEYS: Final[tuple[str, ...]] = (
    "hero_images_per_variant", "min_detail_images", "min_image_side_px",
    "orientation")

#: 各字段类型的约束节点精确 key 集合。
_CONSTRAINT_KEYS: Final[dict[FieldType, tuple[str, ...]]] = {
    FieldType.TEXT: ("max_length",),
    FieldType.INTEGER: ("minimum", "maximum"),
    FieldType.DECIMAL: ("minimum", "maximum"),
    FieldType.BOOLEAN: (),
    FieldType.ENUM: ("options",),
    FieldType.MULTI_ENUM: ("options",),
    FieldType.MEASUREMENT: ("unit_code", "allowed_units"),
    FieldType.RANGE: ("unit_code", "allowed_units"),
    FieldType.DURATION: ("unit_code", "allowed_units"),
    FieldType.IDENTIFIER: ("allowed_schemes",),
}

_FIELD_TYPES: Final[dict[str, FieldType]] = {s.value: s for s in FieldType}
_DIMENSION_USAGES: Final[dict[str, DimensionUsage]] = {
    s.value: s for s in DimensionUsage}
_ORIENTATIONS: Final[dict[str, ImageOrientationPolicy]] = {
    s.value: s for s in ImageOrientationPolicy}
_SCOPES: Final[dict[str, FieldScope]] = {s.value: s for s in FieldScope}
_STATES: Final[dict[str, FieldState]] = {s.value: s for s in FieldState}
_DIMENSIONS: Final[dict[str, DimensionKey]] = {
    s.value: s for s in DimensionKey}
#: 定义文档只允许 es-CL 正式文本（中文仅作说明元数据）。
_LOCALES: Final[dict[str, Locale]] = {Locale.ES_CL.value: Locale.ES_CL}

#: canonical 十进制文本形态（与 S2-01B1 values 相同合同，禁止 float/指数）。
_DECIMAL_TEXT_MAX: Final[int] = 2000
_DECIMAL_TEXT_RE: Final[re.Pattern[str]] = re.compile(
    r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?$")
_LOWER_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_TYPE_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_SKU_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{2,5}$")
_VERSION_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){0,3}"
    r"(?:[-+][0-9A-Za-z][0-9A-Za-z._-]*)?$")


def _fail(field: str, code: str, message: str) -> None:
    raise ValidationFailedError(issues=[FieldIssue(field=field, code=code,
                                                   message=message)])


def _child(path: str, name: str) -> str:
    return name if not path else f"{path}.{name}"


def _unknown_path(path: str) -> str:
    """未知字段的固定掩码节点路径（绝不回显任意输入 key）。"""
    return f"{path}.*" if path else "*"


def _coerce_mapping(node: object, path: str) -> dict:
    """把任意 collections.abc.Mapping 安全复制为普通 dict。

    合同：definition_from_dict 及嵌套对象接受 Mapping（含
    MappingProxyType/UserDict）；读取/迭代异常包装为安全
    ValidationFailedError（固定 code/message，不回显原异常正文）。
    复制为浅拷贝——嵌套对象在各自的解析节点再次安全复制。
    """
    if not isinstance(node, Mapping):
        _fail(path, "invalid_type", "expected a JSON object")
    try:
        return dict(node)
    except DomainError:
        raise  # 领域异常原样上抛，不做二次包装
    except Exception:
        _fail(path, "invalid_mapping", "JSON object could not be read")
    return {}  # pragma: no cover - _fail 恒抛


def _require_exact_keys(node: object, allowed: tuple[str, ...],
                        path: str) -> dict:
    obj = _coerce_mapping(node, path)
    extra = [key for key in obj if key not in allowed]
    if extra:
        _fail(_unknown_path(path), "unknown_field", "unknown field")
    missing = [key for key in allowed if key not in obj]
    if missing:
        _fail(_child(path, missing[0]), "missing_field",
              "missing required field")
    return obj


# ---------------------------------------------------------------------------
# canonical 输出
# ---------------------------------------------------------------------------


def _formal_text_to_dict(value: FormalText) -> dict[str, str]:
    return {"locale": value.locale.value, "value": value.value}


def _allowed_states_to_list(states: frozenset[FieldState]) -> list[str]:
    return [member.value for member in sorted(states, key=lambda s: s.value)]


def _constraint_to_dict(constraint: FieldConstraint) -> dict:
    if isinstance(constraint, TextConstraint):
        return {"max_length": constraint.max_length}
    if isinstance(constraint, IntegerConstraint):
        return {"minimum": constraint.minimum,
                "maximum": constraint.maximum}
    if isinstance(constraint, DecimalConstraint):
        return {"minimum": None if constraint.minimum is None
                else constraint.minimum.text,
                "maximum": None if constraint.maximum is None
                else constraint.maximum.text}
    if isinstance(constraint, BooleanConstraint):
        return {}
    if isinstance(constraint, (EnumConstraint, MultiEnumConstraint)):
        return {"options": [_option_to_dict(option)
                            for option in constraint.options]}
    if isinstance(constraint, (MeasurementConstraint, RangeConstraint,
                               DurationConstraint)):
        return {"unit_code": constraint.unit_code,
                "allowed_units": list(constraint.allowed_units)}
    if isinstance(constraint, IdentifierConstraint):
        return {"allowed_schemes": list(constraint.allowed_schemes)}
    raise InvalidArgumentError("unsupported constraint type", field="",
                               details={"reason": "invalid_type"})


def _option_to_dict(option: EnumOptionDefinition) -> dict:
    return {"code": option.code, "label_es": _formal_text_to_dict(
        option.label_es)}


def _policy_to_dict(policy: ScopeFieldPolicy) -> dict:
    return {
        "scope": policy.scope.value,
        "required": policy.required,
        "allowed_states": _allowed_states_to_list(policy.allowed_states),
    }


def _field_to_dict(item: FieldDefinition) -> dict:
    return {
        "field_key": item.field_key,
        "field_type": item.field_type.value,
        "constraints": _constraint_to_dict(item.constraints),
        "label_es": _formal_text_to_dict(item.label_es),
        "label_zh": item.label_zh,
        "explanation_zh": item.explanation_zh,
        "scope_policies": [_policy_to_dict(policy)
                           for policy in item.scope_policies],
    }


def _identity_dimensions_to_list(
        dimensions: frozenset[DimensionKey]) -> list[str]:
    return [dimension.value for dimension in DIMENSION_ORDER
            if dimension in dimensions]


def definition_to_dict(value: ProductTypeDefinition) -> dict:
    """定义 → canonical dict（固定 key 集合与稳定顺序语义）。"""
    if type(value) is not ProductTypeDefinition:
        raise InvalidArgumentError(
            "definition_to_dict expects a ProductTypeDefinition",
            field="", details={"reason": "invalid_type"})
    return {
        "definition_schema_version": value.definition_schema_version,
        "product_type_key": value.product_type_key,
        "sku_category_code": value.sku_category_code,
        "name_es": _formal_text_to_dict(value.name_es),
        "name_zh": value.name_zh,
        "adapter_version": value.adapter_version,
        "fields": [_field_to_dict(item) for item in value.fields],
        "dimension_policy": {
            "color": value.dimension_policy.color.value,
            "size": value.dimension_policy.size.value,
        },
        "uniqueness": {
            "identity_dimensions": _identity_dimensions_to_list(
                value.uniqueness.identity_dimensions),
            "multiple_styles_allowed": value.uniqueness.multiple_styles_allowed,
        },
        "copy_rules": {
            "name_template_fields": list(value.copy_rules.name_template_fields),
            "description_fields": list(value.copy_rules.description_fields),
        },
        "media_requirements": {
            "hero_images_per_variant":
                value.media_requirements.hero_images_per_variant,
            "min_detail_images": value.media_requirements.min_detail_images,
            "min_image_side_px": value.media_requirements.min_image_side_px,
            "orientation": value.media_requirements.orientation.value,
        },
    }


def definition_to_json(value: ProductTypeDefinition) -> str:
    """定义 → 确定性紧凑 JSON（键排序、紧凑分隔符、保留非 ASCII 文本）。"""
    return json.dumps(definition_to_dict(value), ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"))


# ---------------------------------------------------------------------------
# 严格反序列化：标量与容器助手
# ---------------------------------------------------------------------------


def _parse_str(node: object, path: str) -> str:
    if not isinstance(node, str):
        _fail(path, "invalid_type", "expected a string value")
    return node


def _parse_bool(node: object, path: str) -> bool:
    if not isinstance(node, bool):
        _fail(path, "invalid_type", "expected a boolean value")
    return node


def _parse_int(node: object, path: str) -> int:
    if type(node) is not int or isinstance(node, bool):
        _fail(path, "invalid_type", "expected an integer value")
    return node


def _parse_enum(node: object, path: str, lookup: Mapping[str, object]
                ) -> object:
    if not isinstance(node, str):
        _fail(path, "invalid_type", "expected a string value")
    member = lookup.get(node)
    if member is None:
        _fail(path, "invalid_enum", "unknown enum value")
    return member


def _parse_string_list(node: object, path: str) -> list[str]:
    if not isinstance(node, list):
        _fail(path, "invalid_type", "expected a JSON array")
    result: list[str] = []
    for index, item in enumerate(node):
        if not isinstance(item, str):
            _fail(f"{path}[{index}]", "invalid_type",
                  "expected a string value")
        result.append(item)
    return result


def _parse_unique_codes(node: object, path: str, *, what: str,
                        duplicate_code: str) -> list[str]:
    """code 列表：每个都是 canonical lowercase code，且不允许重复。"""
    raw = _parse_string_list(node, path)
    seen: set[str] = set()
    for index, code in enumerate(raw):
        if not _LOWER_CODE_RE.fullmatch(code):
            _fail(f"{path}[{index}]", "invalid_value",
                  f"{what} must be a canonical lowercase code")
        if code in seen:
            _fail(f"{path}[{index}]", duplicate_code,
                  f"{what} must not repeat codes")
        seen.add(code)
    return raw


def _parse_formal_text(node: object, path: str) -> FormalText:
    obj = _require_exact_keys(node, _FORMAL_TEXT_KEYS, path)
    raw_locale = _parse_str(obj["locale"], _child(path, "locale"))
    if raw_locale not in _LOCALES:
        _fail(_child(path, "locale"), "invalid_enum",
              "definition text must be es-CL")
    raw_value = _parse_str(obj["value"], _child(path, "value"))
    try:
        return FormalText(raw_value)
    except InvalidArgumentError:
        _fail(path, "invalid_value", "invalid formal es-CL text")


def _parse_decimal_bound(node: object, path: str) -> DecimalValue | None:
    """DECIMAL 边界：只接受 canonical 十进制文本或 null；拒绝 float/数字。"""
    if node is None:
        return None
    if not isinstance(node, str):
        _fail(path, "invalid_type",
              "decimal bounds must be canonical text or null")
    if len(node) > _DECIMAL_TEXT_MAX:
        _fail(path, "invalid_value", "decimal text is too long")
    if not _DECIMAL_TEXT_RE.fullmatch(node):
        _fail(path, "invalid_value",
              "decimal text is not in canonical form")
    try:
        parsed = Decimal(node)
    except InvalidOperation:
        _fail(path, "invalid_value",
              "decimal text is not in canonical form")
    # 二次回环：规范文本必须逐字等于原输入（无指数/尾零/前导零/负零）。
    canonical = format(parsed, "f")
    if canonical != node:
        _fail(path, "invalid_value",
              "decimal text is not in canonical form")
    return DecimalValue(parsed)


def _parse_constraints(node: object, field_type: FieldType,
                       path: str) -> FieldConstraint:
    obj = _require_exact_keys(node, _CONSTRAINT_KEYS[field_type], path)
    try:
        if field_type is FieldType.TEXT:
            return TextConstraint(max_length=_parse_int(
                obj["max_length"], _child(path, "max_length")))
        if field_type is FieldType.INTEGER:
            return IntegerConstraint(
                minimum=None if obj["minimum"] is None else _parse_int(
                    obj["minimum"], _child(path, "minimum")),
                maximum=None if obj["maximum"] is None else _parse_int(
                    obj["maximum"], _child(path, "maximum")))
        if field_type is FieldType.DECIMAL:
            return DecimalConstraint(
                minimum=_parse_decimal_bound(obj["minimum"],
                                             _child(path, "minimum")),
                maximum=_parse_decimal_bound(obj["maximum"],
                                             _child(path, "maximum")))
        if field_type is FieldType.BOOLEAN:
            return BooleanConstraint()
        if field_type in (FieldType.ENUM, FieldType.MULTI_ENUM):
            options = _parse_options(obj["options"],
                                     _child(path, "options"))
            if field_type is FieldType.ENUM:
                return EnumConstraint(options=options)
            return MultiEnumConstraint(options=options)
        if field_type in (FieldType.MEASUREMENT, FieldType.RANGE,
                          FieldType.DURATION):
            allowed = _parse_unique_codes(
                obj["allowed_units"], _child(path, "allowed_units"),
                what="allowed unit codes",
                duplicate_code="duplicate_unit_code")
            unit_code = _parse_code(obj["unit_code"],
                                    _child(path, "unit_code"),
                                    what="unit code")
            if field_type is FieldType.MEASUREMENT:
                constraint: FieldConstraint = MeasurementConstraint(
                    unit_code=unit_code, allowed_units=allowed)
            elif field_type is FieldType.RANGE:
                constraint = RangeConstraint(unit_code=unit_code,
                                             allowed_units=allowed)
            else:
                constraint = DurationConstraint(unit_code=unit_code,
                                                allowed_units=allowed)
            return constraint
        schemes = _parse_unique_codes(
            obj["allowed_schemes"], _child(path, "allowed_schemes"),
            what="scheme codes", duplicate_code="duplicate_scheme")
        return IdentifierConstraint(allowed_schemes=schemes)
    except InvalidArgumentError as exc:
        _fail(exc.field or path, "invalid_value",
              "invalid constraints for the declared field type")


def _parse_code(node: object, path: str, *, what: str) -> str:
    raw = _parse_str(node, path)
    if not _LOWER_CODE_RE.fullmatch(raw):
        _fail(path, "invalid_value",
              f"{what} must be a canonical lowercase code")
    return raw


def _parse_options(node: object, path: str) -> list[EnumOptionDefinition]:
    if not isinstance(node, list):
        _fail(path, "invalid_type", "expected a JSON array")
    if not node:
        _fail(path, "invalid_value",
              "an enum field must declare at least one option")
    result: list[EnumOptionDefinition] = []
    seen: set[str] = set()
    for index, item in enumerate(node):
        item_path = f"{path}[{index}]"
        obj = _require_exact_keys(item, _OPTION_KEYS, item_path)
        code = _parse_code(obj["code"], _child(item_path, "code"),
                           what="enum option code")
        if code in seen:
            _fail(_child(item_path, "code"), "duplicate_enum_code",
                  "enum option codes must be unique")
        seen.add(code)
        label = _parse_formal_text(obj["label_es"],
                                   _child(item_path, "label_es"))
        try:
            result.append(EnumOptionDefinition(code=code, label_es=label))
        except InvalidArgumentError:
            _fail(item_path, "invalid_value", "invalid enum option")
    return result


def _parse_policy(node: object, path: str) -> ScopeFieldPolicy:
    obj = _require_exact_keys(node, _POLICY_KEYS, path)
    scope = _parse_enum(obj["scope"], _child(path, "scope"), _SCOPES)
    required = _parse_bool(obj["required"], _child(path, "required"))
    raw_states = _parse_string_list(obj["allowed_states"],
                                    _child(path, "allowed_states"))
    seen: set[str] = set()
    members: list[FieldState] = []
    for index, raw in enumerate(raw_states):
        member = _parse_enum(raw, f"{path}.allowed_states[{index}]",
                             _STATES)
        assert isinstance(member, FieldState)
        if member.value in seen:
            _fail(f"{path}.allowed_states[{index}]",
                  "duplicate_allowed_state",
                  "allowed states must not repeat a state")
        seen.add(member.value)
        members.append(member)
    try:
        return ScopeFieldPolicy(scope=scope, required=required,
                                allowed_states=frozenset(members))
    except InvalidArgumentError as exc:
        _fail(exc.field or path, "invalid_value",
              "invalid scope policy for the declared scope")


def _parse_field(node: object, path: str) -> FieldDefinition:
    obj = _require_exact_keys(node, _FIELD_KEYS, path)
    field_key = _parse_str(obj["field_key"], _child(path, "field_key"))
    if not _LOWER_CODE_RE.fullmatch(field_key):
        _fail(_child(path, "field_key"), "invalid_value",
              "field key must be a canonical lowercase snake_case key")
    field_type = _parse_enum(obj["field_type"], _child(path, "field_type"),
                             _FIELD_TYPES)
    assert isinstance(field_type, FieldType)
    constraints = _parse_constraints(obj["constraints"],
                                     field_type,
                                     _child(path, "constraints"))
    label_es = _parse_formal_text(obj["label_es"], _child(path, "label_es"))
    label_zh = _parse_str(obj["label_zh"], _child(path, "label_zh"))
    explanation_zh = _parse_str(obj["explanation_zh"],
                                _child(path, "explanation_zh"))
    if not isinstance(obj["scope_policies"], list):
        _fail(_child(path, "scope_policies"), "invalid_type",
              "expected a JSON array")
    policies: list[ScopeFieldPolicy] = []
    seen_scopes: set[str] = set()
    for index, item in enumerate(obj["scope_policies"]):
        policy = _parse_policy(item, f"{path}.scope_policies[{index}]")
        if policy.scope.value in seen_scopes:
            _fail(f"{path}.scope_policies[{index}]", "duplicate_policy_scope",
                  "scope policies must not repeat a scope")
        seen_scopes.add(policy.scope.value)
        policies.append(policy)
    try:
        return FieldDefinition(
            field_key=field_key, field_type=field_type,
            constraints=constraints, label_es=label_es,
            label_zh=label_zh, explanation_zh=explanation_zh,
            scope_policies=policies)
    except InvalidArgumentError as exc:
        _fail(exc.field or path, "invalid_value",
              "invalid field definition")


# ---------------------------------------------------------------------------
# 定义反序列化入口
# ---------------------------------------------------------------------------


def _parse_definition(obj: Mapping[str, object]) -> ProductTypeDefinition:
    if not isinstance(obj, Mapping):
        raise InvalidArgumentError(
            "product type definition must be a JSON object", field="",
            details={"reason": "invalid_type"})
    top = _require_exact_keys(obj, _TOP_KEYS, "")
    schema_version = _parse_str(top["definition_schema_version"],
                                "definition_schema_version")
    if schema_version != DEFINITION_SCHEMA_VERSION:
        _fail("definition_schema_version", "invalid_value",
              "unsupported definition schema version")
    product_type_key = _parse_str(top["product_type_key"],
                                  "product_type_key")
    sku_category_code = _parse_str(top["sku_category_code"],
                                   "sku_category_code")
    adapter_version = _parse_str(top["adapter_version"], "adapter_version")
    if not _TYPE_KEY_RE.fullmatch(product_type_key):
        _fail("product_type_key", "invalid_value",
              "product type key must be a stable lowercase key")
    if not _SKU_CODE_RE.fullmatch(sku_category_code):
        _fail("sku_category_code", "invalid_value",
              "sku category code must be 2-5 uppercase ASCII letters")
    if not _VERSION_RE.fullmatch(adapter_version):
        _fail("adapter_version", "invalid_value",
              "adapter version must be a stable numeric version key")
    name_es = _parse_formal_text(top["name_es"], "name_es")
    name_zh = _parse_str(top["name_zh"], "name_zh")

    fields_raw = top["fields"]
    if not isinstance(fields_raw, list):
        _fail("fields", "invalid_type", "expected a JSON array")
    fields: list[FieldDefinition] = []
    seen_keys: set[str] = set()
    for index, item in enumerate(fields_raw):
        parsed = _parse_field(item, f"fields[{index}]")
        if parsed.field_key in seen_keys:
            _fail(f"fields[{index}].field_key", "duplicate_field_key",
                  "field key must be unique within a definition")
        seen_keys.add(parsed.field_key)
        fields.append(parsed)

    dims = _require_exact_keys(top["dimension_policy"], _DIMS_KEYS,
                               "dimension_policy")
    color_usage = _parse_enum(dims["color"], "dimension_policy.color",
                              _DIMENSION_USAGES)
    size_usage = _parse_enum(dims["size"], "dimension_policy.size",
                             _DIMENSION_USAGES)
    dimension_policy = DimensionPolicy(color=color_usage, size=size_usage)

    unique_node = _require_exact_keys(top["uniqueness"], _UNIQUENESS_KEYS,
                                      "uniqueness")
    raw_dimensions = _parse_string_list(
        unique_node["identity_dimensions"],
        "uniqueness.identity_dimensions")
    seen_dims: set[str] = set()
    identity_members: list[DimensionKey] = []
    for index, raw in enumerate(raw_dimensions):
        member = _parse_enum(raw,
                             f"uniqueness.identity_dimensions[{index}]",
                             _DIMENSIONS)
        assert isinstance(member, DimensionKey)
        if member.value in seen_dims:
            _fail(f"uniqueness.identity_dimensions[{index}]",
                  "duplicate_dimension",
                  "identity dimensions must not repeat a dimension")
        seen_dims.add(member.value)
        identity_members.append(member)
    multiple_styles = _parse_bool(unique_node["multiple_styles_allowed"],
                                  "uniqueness.multiple_styles_allowed")
    uniqueness = UniquenessPolicy(
        identity_dimensions=identity_members,
        multiple_styles_allowed=multiple_styles)

    copy_node = _require_exact_keys(top["copy_rules"], _COPY_KEYS,
                                    "copy_rules")
    name_template = _parse_copy_refs(
        copy_node["name_template_fields"],
        "copy_rules.name_template_fields")
    description_fields = _parse_copy_refs(
        copy_node["description_fields"],
        "copy_rules.description_fields")
    try:
        copy_rules = CopyRules(name_template_fields=name_template,
                               description_fields=description_fields)
    except InvalidArgumentError:
        _fail("copy_rules", "invalid_value",
              "invalid copy rules")

    media_node = _require_exact_keys(top["media_requirements"], _MEDIA_KEYS,
                                     "media_requirements")
    hero = _parse_int(media_node["hero_images_per_variant"],
                      "media_requirements.hero_images_per_variant")
    detail = _parse_int(media_node["min_detail_images"],
                        "media_requirements.min_detail_images")
    side = _parse_int(media_node["min_image_side_px"],
                      "media_requirements.min_image_side_px")
    orientation = _parse_enum(media_node["orientation"],
                              "media_requirements.orientation",
                              _ORIENTATIONS)
    try:
        media = MediaRequirements(hero_images_per_variant=hero,
                                  min_detail_images=detail,
                                  min_image_side_px=side,
                                  orientation=orientation)
    except InvalidArgumentError as exc:
        if exc.details.get("reason") == "hero_not_exact_one":
            _fail("media_requirements.hero_images_per_variant",
                  "media_hero_not_exact",
                  "every active variant must have exactly one hero image")
        if exc.details.get("reason") == "below_base_minimum":
            _fail(exc.field or "media_requirements", "media_lowered",
                  "media requirements must not lower the V2 base minimum")
        _fail(exc.field or "media_requirements", "invalid_value",
              "invalid media requirements")

    try:
        return ProductTypeDefinition(
            product_type_key=product_type_key,
            sku_category_code=sku_category_code, name_es=name_es,
            name_zh=name_zh,
            definition_schema_version=DEFINITION_SCHEMA_VERSION,
            adapter_version=adapter_version, fields=fields,
            dimension_policy=dimension_policy, uniqueness=uniqueness,
            copy_rules=copy_rules, media_requirements=media)
    except ValidationFailedError:
        raise  # 语义一致性（重复字段/引用/身份维度）聚合 issue 原样上抛
    except InvalidArgumentError as exc:
        _fail(exc.field or "", "invalid_value",
              "invalid product type definition value")


def _parse_copy_refs(node: object, path: str) -> list[str]:
    """文案引用列表：必须是 canonical lowercase snake_case，禁止 trim 归一。

    与 CopyRules 构造合同一致：" marca "、大写、连字符、重复引用直接拒绝
    （精确路径 + 固定错误，不回显引用正文）。
    """
    if not isinstance(node, list):
        _fail(path, "invalid_type", "expected a JSON array")
    result: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(node):
        item_path = f"{path}[{index}]"
        if not isinstance(item, str) or not _LOWER_CODE_RE.fullmatch(item):
            _fail(item_path, "invalid_value",
                  "copy rule references must be canonical lowercase "
                  "snake_case field keys")
        if item in seen:
            _fail(item_path, "duplicate_copy_reference",
                  "copy rules must not repeat a field reference")
        seen.add(item)
        result.append(item)
    return result


def definition_from_dict(mapping: Mapping[str, object]
                         ) -> ProductTypeDefinition:
    """strict canonical Mapping → 定义；任何形状/内容问题 fail-closed。

    接受 collections.abc.Mapping（含 MappingProxyType/UserDict）；内部把
    每个对象节点安全复制为普通 dict；读取/迭代异常包装为安全 DomainError。
    极端深层嵌套触发 RecursionError 时同样包装为安全错误。
    """
    try:
        return _parse_definition(mapping)
    except RecursionError:
        _fail("", "nesting_too_deep", "JSON document nesting is too deep")


class _DuplicateKeyError(ValueError):
    pass


def _reject_duplicate_pairs(pairs: list[tuple[str, object]]
                            ) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError
        result[key] = value
    return result


def definition_from_json(text: str) -> ProductTypeDefinition:
    """strict canonical JSON → 定义。

    使用 object_pairs_hook 拒绝任意层级重复 key；duplicate_key 与
    malformed_json 错误只暴露固定安全 message（不回显键名、输入正文）。
    """
    if not isinstance(text, str):
        raise InvalidArgumentError(
            "JSON document must be a string", field="",
            details={"reason": "invalid_type"})
    try:
        document = json.loads(text, object_pairs_hook=_reject_duplicate_pairs)
    except _DuplicateKeyError:
        _fail("", "duplicate_key", "JSON object contains a duplicate key")
    except json.JSONDecodeError as exc:
        _fail("", "malformed_json",
              f"invalid JSON document at character {exc.pos}")
    except RecursionError:
        _fail("", "nesting_too_deep", "JSON document nesting is too deep")
    return definition_from_dict(document)


__all__ = [
    "definition_from_dict", "definition_from_json", "definition_to_dict",
    "definition_to_json",
]
