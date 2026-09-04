"""core.product_types 声明式 Product Type Definition（S2-01B2）。

冻结内容（依据任务合同、V2 设计 8.1/8.2/8.3/8.5、10.3 与 Stage 2
实施计划 S2-01B）：渠道无关声明式定义对象族。本模块只依赖 ``core.v2``
（单向：product_types -> core.v2），只用 Python 标准库。

设计要点（B2 决策，B3/Composition 以此为消费面）：

- ``ProductTypeDefinition`` 保存稳定 ``product_type_key``、2-5 位大写
  ``sku_category_code``、es-CL 正式名称 ``name_es``、中文界面名称
  ``name_zh``、``definition_schema_version``（首版固定 ``1.0``）、
  ``adapter_version``（Registry 精确查找键，不做 semver 解释）、字段定义、
  color/size 维度策略、Style/Variant 唯一性策略、基础文案规则与媒体最低
  要求。全部为 frozen+slots；传入集合固化为 tuple/frozenset，构造后不可变；
  边界一律**精确类型检查**（``type(x) is Cls``），拒绝可携带可变状态或覆写
  ``self_check`` 的子类注入（DomainError 拒绝）；CopyRules 引用必须已是
  canonical lowercase snake_case，禁止 trim/静默归一。
- 每个逻辑字段（``field_key`` 在定义内唯一）带字段类型、类型专属约束、
  中西文说明与 ``scope_policies``（每作用域一个策略：``required`` +
  ``allowed_states``）。``VALUE`` 恒隐含允许、不进入 ``allowed_states``；
  ``UNSET``/``NOT_APPLICABLE``/``INHERIT`` 须显式列出。规则：
  PRODUCT 作用域不得允许 INHERIT；非 PRODUCT 作用域 INHERIT 仅在显式
  列出且父作用域也存在该字段策略时合法；required 字段不得以 UNSET/
  NOT_APPLICABLE 绕过。同 key 可声明于多个连续作用域以实现 Product →
  Style → Variant 继承与局部覆盖（解析链语义见 core.v2 resolver）。
- 类型专属约束互斥且完整：TEXT 长度；INTEGER/DECIMAL 数值边界（DECIMAL
  只接受 S2-01B1 ``DecimalValue``，拒绝 binary float/裸字符串/裸 Decimal）；
  ENUM/MULTI_ENUM 非空且 code 唯一的受控选项；MEASUREMENT/RANGE/DURATION
  非空标准单位与允许单位（标准单位必须包含于允许单位；单位只作稳定代码，
  B2 不做换算）；IDENTIFIER 可选 scheme 白名单。
- 维度策略只声明首版固定 ``color``/``size`` 的 required/optional/not_used
  使用方式；Variant 唯一性引用 ``identity_dimensions`` 必须与“使用维度”
  完全一致（不扩展新维度、不允许与维度策略冲突的空引用/缺失引用）。
- 媒体门槛不得降低 V2 基础规则：每活动 Variant 恰有 1 张主图、至少 1 张
  详情图、输入图片最小边至少 800px、只允许方图或竖图；定义只能提高可提高
  的最低门槛（详情图数量/最小边长/方向收紧为 square_only）。
- 定义自身一致性校验在本模块完成（构造即拒绝，语义问题聚合为
  ``ValidationFailedError``，单值问题为 ``InvalidArgumentError``），错误不
  回显任意键/值正文。

本模块**不**实现 Product Validator、有效值解析、Product 修改、单位换算、
SKU 分配、持久化、文件扫描、正式配置或旧 Runtime Adapter；不导入
runtime/Application/FastAPI/SQLite/网络模块。

示例：

    from core.product_types import ProductTypeDefinition, FieldDefinition, ...

    definition = ProductTypeDefinition(product_type_key=..., ...)
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from core.v2.enums import (
    DIMENSION_ORDER,
    DimensionKey,
    FieldScope,
    FieldState,
)
from core.v2.errors import (
    FieldIssue,
    InvalidArgumentError,
    ValidationFailedError,
)
from core.v2.fields import SCOPE_CHAIN, FormalText
from core.v2.values import DecimalValue

# ---------------------------------------------------------------------------
# 固定受控枚举与基础门槛常量
# ---------------------------------------------------------------------------


class FieldType(StrEnum):
    """受控字段类型（V2 设计 8.3 首版十类）。"""

    TEXT = "text"
    INTEGER = "integer"
    DECIMAL = "decimal"
    BOOLEAN = "boolean"
    ENUM = "enum"
    MULTI_ENUM = "multi_enum"
    MEASUREMENT = "measurement"
    RANGE = "range"
    DURATION = "duration"
    IDENTIFIER = "identifier"


class DimensionUsage(StrEnum):
    """维度使用方式（首版固定 color/size 的 required/optional/not_used）。"""

    REQUIRED = "required"
    OPTIONAL = "optional"
    NOT_USED = "not_used"


class ImageOrientationPolicy(StrEnum):
    """图片方向门槛：基础为方图或竖图；定义可收紧为仅方图。"""

    SQUARE_OR_PORTRAIT = "square_or_portrait"
    SQUARE_ONLY = "square_only"


#: 定义 schema 版本（首版固定；Registry/loader 对其它版本 fail-closed）。
DEFINITION_SCHEMA_VERSION: Final[str] = "1.0"
#: V2 基础媒体门槛（V2 设计 10.3/10.4）：只可提高、不可降低。
BASE_HERO_IMAGES_PER_VARIANT: Final[int] = 1
BASE_MIN_DETAIL_IMAGES: Final[int] = 1
BASE_MIN_IMAGE_SIDE_PX: Final[int] = 800
BASE_IMAGE_ORIENTATION: Final[ImageOrientationPolicy] = \
    ImageOrientationPolicy.SQUARE_OR_PORTRAIT
#: 输入格式门槛（输入阶段确定性门禁，V2 设计 9.3）；定义不可更改格式集合。
BASE_IMAGE_FORMATS: Final[frozenset[str]] = frozenset(("jpeg", "png", "webp"))

# ---------------------------------------------------------------------------
# 稳定格式正则（与 core.v2 保持一致合同；canonical 不做 trim/归一）
# ---------------------------------------------------------------------------

#: lowercase snake_case：field_key / enum option code / unit code / scheme。
_LOWER_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
#: product_type_key：稳定小写 ASCII（字母/数字/下划线/连字符）。
_TYPE_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
#: SKU 品类代码：2-5 位大写字母（V2 设计 7.2）。
_SKU_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{2,5}$")
#: 版本键：数字段（无前导零）+ 可选预发布/构建后缀；只作精确键、不解释语义。
_VERSION_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){0,3}"
    r"(?:[-+][0-9A-Za-z][0-9A-Za-z._-]*)?$")
#: canonical 十进制文本（与 S2-01B1 values 同合同）。
_DECIMAL_TEXT_RE: Final[re.Pattern[str]] = re.compile(
    r"^-?(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?$")
#: 文本/说明长度上限。
_MAX_TEXT_LENGTH: Final[int] = 20000
_MAX_LABEL_LENGTH: Final[int] = 80
_MAX_EXPLANATION_LENGTH: Final[int] = 2000
#: 合法字段 key 的父作用域（继承链）映射。
_SCOPE_PARENT: Final[dict[FieldScope, FieldScope | None]] = {
    FieldScope.PRODUCT: None,
    FieldScope.STYLE: FieldScope.PRODUCT,
    FieldScope.VARIANT: FieldScope.STYLE,
}


def _raise_invalid(field: str, reason: str, message: str) -> None:
    raise InvalidArgumentError(message, field=field,
                               details={"reason": reason})


def _clean_text(value: object, *, field: str, what: str,
                max_length: int) -> str:
    """通用非空单行文本清洗（中文/西语界面与说明元数据共用）。"""
    if not isinstance(value, str):
        _raise_invalid(field, "invalid_type", f"{what} must be a string")
    trimmed = value.strip()
    if not trimmed:
        _raise_invalid(field, "empty", f"{what} must not be empty")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in trimmed):
        _raise_invalid(field, "control_chars",
                       f"{what} must not contain control characters")
    if len(trimmed) > max_length:
        _raise_invalid(field, "too_long", f"{what} is too long")
    return trimmed


def _clean_lower_code(value: object, *, field: str, what: str) -> str:
    if not isinstance(value, str):
        _raise_invalid(field, "invalid_type", f"{what} must be a string")
    if not _LOWER_CODE_RE.fullmatch(value):
        _raise_invalid(field, "invalid_format",
                       f"{what} must be a canonical lowercase code")
    return value


def _valid_version(text: str) -> bool:
    return _VERSION_RE.fullmatch(text) is not None


# ---------------------------------------------------------------------------
# 类型专属约束（互斥：每种字段类型恰有对应的约束对象）
# ---------------------------------------------------------------------------


class FieldConstraint:
    """字段类型专属约束基类（判别用，不携带数据）。"""

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class TextConstraint(FieldConstraint):
    """TEXT 约束：最大长度（1..20000，与 FormalText 防滥用上限一致）。"""

    max_length: int

    def __post_init__(self) -> None:
        value = self.max_length
        if type(value) is not int or isinstance(value, bool):
            _raise_invalid("max_length", "invalid_type",
                           "text max_length must be an integer")
        if not 1 <= value <= _MAX_TEXT_LENGTH:
            _raise_invalid("max_length", "out_of_range",
                           "text max_length is out of range")


@dataclass(frozen=True, slots=True)
class IntegerConstraint(FieldConstraint):
    """INTEGER 约束：可选最小/最大值（None 表示无边界）。"""

    minimum: int | None
    maximum: int | None

    def __init__(self, minimum: object = None,
                 maximum: object = None) -> None:
        cleaned_min = _clean_int_bound(minimum, field="minimum")
        cleaned_max = _clean_int_bound(maximum, field="maximum")
        if cleaned_min is not None and cleaned_max is not None \
                and cleaned_min > cleaned_max:
            _raise_invalid("", "minimum_exceeds_maximum",
                           "integer minimum must not exceed its maximum")
        object.__setattr__(self, "minimum", cleaned_min)
        object.__setattr__(self, "maximum", cleaned_max)


def _clean_int_bound(value: object, *, field: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or isinstance(value, bool):
        _raise_invalid(field, "invalid_type",
                       f"{field} must be an integer or null")
    return value


@dataclass(frozen=True, slots=True, init=False)
class DecimalConstraint(FieldConstraint):
    """DECIMAL 约束：可选边界；只接受 S2-01B1 ``DecimalValue``。

    拒绝 binary float、裸 Decimal、字符串隐式小数与 bool/int。
    """

    minimum: DecimalValue | None
    maximum: DecimalValue | None

    def __init__(self, minimum: object = None,
                 maximum: object = None) -> None:
        cleaned_min = _clean_decimal_bound(minimum, field="minimum")
        cleaned_max = _clean_decimal_bound(maximum, field="maximum")
        if cleaned_min is not None and cleaned_max is not None \
                and cleaned_min.value > cleaned_max.value:
            _raise_invalid("", "minimum_exceeds_maximum",
                           "decimal minimum must not exceed its maximum")
        object.__setattr__(self, "minimum", cleaned_min)
        object.__setattr__(self, "maximum", cleaned_max)


def _clean_decimal_bound(value: object, *, field: str) -> DecimalValue | None:
    # 精确类型检查：DecimalValue 子类可携带额外可变状态并被长期保存，
    # 与 frozen+slots 精确类型边界一致，一律拒绝。
    if value is None:
        return None
    if type(value) is not DecimalValue:
        _raise_invalid(
            field, "invalid_type",
            f"{field} must be a DecimalValue or null (no implicit decimals)")
    return value


@dataclass(frozen=True, slots=True)
class BooleanConstraint(FieldConstraint):
    """BOOLEAN 约束：无附加约束。"""


@dataclass(frozen=True, slots=True, init=False)
class EnumOptionDefinition:
    """受控选项：稳定小写 code + es-CL 正式显示值。"""

    code: str
    label_es: FormalText

    def __init__(self, code: object, label_es: object) -> None:
        cleaned_code = _clean_lower_code(code, field="code",
                                         what="enum option code")
        if type(label_es) is FormalText:
            label = label_es
        elif isinstance(label_es, str):
            label = FormalText(label_es)
        else:
            _raise_invalid("label_es", "invalid_type",
                           "enum option label must be es-CL text")
        object.__setattr__(self, "code", cleaned_code)
        object.__setattr__(self, "label_es", label)


# ---------------------------------------------------------------------------
# 受控选项/单位约束共享助手（在具体 frozen+slots dataclass 上固化）
# ---------------------------------------------------------------------------


def _init_enum_options(target: object, options: object, *, field: str,
                       what: str) -> None:
    """ENUM/MULTI_ENUM 选项容器：非空、code 唯一、按 code 排序。"""
    if isinstance(options, (str, bytes)) or not isinstance(options,
                                                          Sequence):
        _raise_invalid(field, "invalid_type",
                       f"{what} must be a sequence of options")
    cleaned: list[EnumOptionDefinition] = []
    for index, item in enumerate(options):
        # 精确类型检查：拒绝可携带额外可变状态的子类实例注入。
        if type(item) is not EnumOptionDefinition:
            _raise_invalid(f"{field}[{index}]", "invalid_type",
                           f"{what} must contain option definitions")
        cleaned.append(item)
    if not cleaned:
        _raise_invalid(field, "empty",
                       f"{what} must contain at least one option")
    cleaned.sort(key=lambda option: option.code)
    for index in range(1, len(cleaned)):
        if cleaned[index].code == cleaned[index - 1].code:
            _raise_invalid(f"{field}[{index}].code", "duplicate_code",
                           "option codes must be unique")
    object.__setattr__(target, "options", tuple(cleaned))


def _init_units(target: object, unit_code: object, allowed_units: object, *,
                field_prefix: str) -> None:
    """MEASUREMENT/RANGE/DURATION 单位：非空、唯一、标准单位须被允许。"""
    cleaned_standard = _clean_lower_code(unit_code,
                                         field=f"{field_prefix}.unit_code",
                                         what="unit code")
    if isinstance(allowed_units, (str, bytes)) or not isinstance(
            allowed_units, Sequence):
        _raise_invalid(f"{field_prefix}.allowed_units", "invalid_type",
                       "allowed units must be a sequence")
    cleaned: list[str] = []
    for index, item in enumerate(allowed_units):
        if not isinstance(item, str):
            _raise_invalid(f"{field_prefix}.allowed_units[{index}]",
                           "invalid_type",
                           "allowed unit codes must be strings")
        code = _clean_lower_code(item,
                                 field=f"{field_prefix}.allowed_units"
                                       f"[{index}]",
                                 what="unit code")
        cleaned.append(code)
    if not cleaned:
        _raise_invalid(f"{field_prefix}.allowed_units", "empty",
                       "allowed units must not be empty")
    cleaned.sort()
    for index in range(1, len(cleaned)):
        if cleaned[index] == cleaned[index - 1]:
            _raise_invalid(f"{field_prefix}.allowed_units[{index}]",
                           "duplicate_code",
                           "allowed unit codes must be unique")
    if cleaned_standard not in cleaned:
        _raise_invalid(f"{field_prefix}.allowed_units",
                       "standard_unit_not_allowed",
                       "the standard unit must be among allowed units")
    object.__setattr__(target, "unit_code", cleaned_standard)
    object.__setattr__(target, "allowed_units", tuple(cleaned))


@dataclass(frozen=True, slots=True, init=False)
class EnumConstraint(FieldConstraint):
    """ENUM 约束：非空、code 唯一的受控选项。"""

    options: tuple[EnumOptionDefinition, ...]

    def __init__(self, options: object) -> None:
        _init_enum_options(self, options, field="options",
                           what="enum options")


@dataclass(frozen=True, slots=True, init=False)
class MultiEnumConstraint(FieldConstraint):
    """MULTI_ENUM 约束：结构同 ENUM（互斥类，防错误字段类型混用）。"""

    options: tuple[EnumOptionDefinition, ...]

    def __init__(self, options: object) -> None:
        _init_enum_options(self, options, field="options",
                           what="multi-enum options")


@dataclass(frozen=True, slots=True, init=False)
class MeasurementConstraint(FieldConstraint):
    """MEASUREMENT 约束：标准单位 + 允许单位集合（无换算语义）。"""

    unit_code: str
    allowed_units: tuple[str, ...]

    def __init__(self, unit_code: object, allowed_units: object) -> None:
        _init_units(self, unit_code, allowed_units, field_prefix="units")


@dataclass(frozen=True, slots=True, init=False)
class RangeConstraint(FieldConstraint):
    """RANGE 约束：结构同 MEASUREMENT（互斥类）。"""

    unit_code: str
    allowed_units: tuple[str, ...]

    def __init__(self, unit_code: object, allowed_units: object) -> None:
        _init_units(self, unit_code, allowed_units, field_prefix="units")


@dataclass(frozen=True, slots=True, init=False)
class DurationConstraint(FieldConstraint):
    """DURATION 约束：结构同 MEASUREMENT（互斥类）。"""

    unit_code: str
    allowed_units: tuple[str, ...]

    def __init__(self, unit_code: object, allowed_units: object) -> None:
        _init_units(self, unit_code, allowed_units, field_prefix="units")


@dataclass(frozen=True, slots=True, init=False)
class IdentifierConstraint(FieldConstraint):
    """IDENTIFIER 约束：可选 scheme 白名单（空 = 不限制 scheme）。"""

    allowed_schemes: tuple[str, ...]

    def __init__(self, allowed_schemes: object = ()) -> None:
        if isinstance(allowed_schemes, (str, bytes)) or not isinstance(
                allowed_schemes, Sequence):
            _raise_invalid("allowed_schemes", "invalid_type",
                           "allowed schemes must be a sequence")
        cleaned: list[str] = []
        for index, item in enumerate(allowed_schemes):
            if not isinstance(item, str):
                _raise_invalid(f"allowed_schemes[{index}]", "invalid_type",
                               "scheme codes must be strings")
            code = _clean_lower_code(item,
                                     field=f"allowed_schemes[{index}]",
                                     what="scheme code")
            cleaned.append(code)
        cleaned.sort()
        for index in range(1, len(cleaned)):
            if cleaned[index] == cleaned[index - 1]:
                _raise_invalid(f"allowed_schemes[{index}]", "duplicate_code",
                               "scheme codes must be unique")
        object.__setattr__(self, "allowed_schemes", tuple(cleaned))


#: 字段类型 → 期望约束类（互斥判别；不适用约束不得出现于错误类型）。
CONSTRAINTS_BY_FIELD_TYPE: Final[dict[FieldType, type[FieldConstraint]]] = {
    FieldType.TEXT: TextConstraint,
    FieldType.INTEGER: IntegerConstraint,
    FieldType.DECIMAL: DecimalConstraint,
    FieldType.BOOLEAN: BooleanConstraint,
    FieldType.ENUM: EnumConstraint,
    FieldType.MULTI_ENUM: MultiEnumConstraint,
    FieldType.MEASUREMENT: MeasurementConstraint,
    FieldType.RANGE: RangeConstraint,
    FieldType.DURATION: DurationConstraint,
    FieldType.IDENTIFIER: IdentifierConstraint,
}

#: 文案模板允许引用的字段类型（es-CL 文本承载）。
_NAME_TEMPLATE_FIELD_TYPES: Final[frozenset[FieldType]] = frozenset(
    (FieldType.TEXT, FieldType.ENUM))
_DESCRIPTION_FIELD_TYPES: Final[frozenset[FieldType]] = frozenset(
    (FieldType.TEXT,))


# ---------------------------------------------------------------------------
# 作用域策略与逻辑字段
# ---------------------------------------------------------------------------


def _scope_chain_index(scope: FieldScope) -> int:
    return SCOPE_CHAIN.index(scope)


@dataclass(frozen=True, slots=True, init=False)
class ScopeFieldPolicy:
    """某逻辑字段在单一作用域的声明策略。

    ``allowed_states`` 只列显式非 VALUE 状态；VALUE 恒隐含允许，禁止写入。
    ``INHERIT`` 仅可在 STYLE/VARIANT 作用域显式列出；required 字段不得以
    UNSET/NOT_APPLICABLE 绕过（父作用域存在性由 FieldDefinition 校验）。
    """

    scope: FieldScope
    required: bool
    allowed_states: frozenset[FieldState]

    def __init__(self, scope: object, required: object,
                 allowed_states: object) -> None:
        if not isinstance(scope, FieldScope):
            _raise_invalid("scope", "invalid_type",
                           "policy scope must be a FieldScope member")
        if type(required) is not bool:
            _raise_invalid("required", "invalid_type",
                           "policy required must be a boolean")
        if not isinstance(allowed_states, frozenset):
            _raise_invalid("allowed_states", "invalid_type",
                           "policy allowed_states must be a frozenset")
        cleaned_states: list[FieldState] = []
        for member in allowed_states:
            if not isinstance(member, FieldState):
                _raise_invalid("allowed_states", "invalid_type",
                               "allowed states must be FieldState members")
            cleaned_states.append(member)
        if FieldState.VALUE in cleaned_states:
            _raise_invalid("allowed_states", "value_state_implicit",
                           "VALUE is always implicitly allowed and must not "
                           "be listed")
        state_set = frozenset(cleaned_states)
        if scope is FieldScope.PRODUCT and FieldState.INHERIT in state_set:
            _raise_invalid("allowed_states", "inherit_at_product_scope",
                           "INHERIT is not allowed at the PRODUCT scope")
        if required:
            if FieldState.UNSET in state_set:
                _raise_invalid("allowed_states", "unset_bypass_when_required",
                               "a required field must not allow UNSET")
            if FieldState.NOT_APPLICABLE in state_set:
                _raise_invalid("allowed_states",
                               "not_applicable_bypass_when_required",
                               "a required field must not allow "
                               "NOT_APPLICABLE")
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "required", required)
        object.__setattr__(self, "allowed_states", state_set)


@dataclass(frozen=True, slots=True, init=False)
class FieldDefinition:
    """逻辑字段（field_key 在定义内唯一；同 key 可声明于多个作用域）。

    ``constraints`` 必须为 ``CONSTRAINTS_BY_FIELD_TYPE[field_type]`` 实例
    （互斥）。``scope_policies`` 非空、作用域唯一、按 Product→Style→Variant
    排序；允许 INHERIT 的策略必须存在父作用域策略（否则继承必然截断）。
    """

    field_key: str
    field_type: FieldType
    constraints: FieldConstraint
    label_es: FormalText
    label_zh: str
    explanation_zh: str
    scope_policies: tuple[ScopeFieldPolicy, ...]

    def __init__(self, field_key: object, field_type: object,
                 constraints: object, *, label_es: object,
                 label_zh: object, explanation_zh: object,
                 scope_policies: object) -> None:
        if not isinstance(field_key, str) or not _LOWER_CODE_RE.fullmatch(
                field_key):
            _raise_invalid("field_key", "invalid_format",
                           "field key must be a canonical lowercase "
                           "snake_case key")
        if not isinstance(field_type, FieldType):
            _raise_invalid("field_type", "invalid_type",
                           "field type must be a FieldType member")
        expected = CONSTRAINTS_BY_FIELD_TYPE[field_type]
        # 精确类型检查：约束子类可能携带额外状态或覆写行为。
        if type(constraints) is not expected:
            _raise_invalid("constraints", "constraint_type_mismatch",
                           "constraints do not match the declared field "
                           "type")
        if type(label_es) is FormalText:
            formal_label = label_es
        elif isinstance(label_es, str):
            formal_label = FormalText(label_es)
        else:
            _raise_invalid("label_es", "invalid_type",
                           "field label_es must be es-CL text")
        cleaned_label_zh = _clean_text(label_zh, field="label_zh",
                                       what="Chinese field label",
                                       max_length=_MAX_LABEL_LENGTH)
        cleaned_explanation = _clean_text(
            explanation_zh, field="explanation_zh",
            what="Chinese explanation",
            max_length=_MAX_EXPLANATION_LENGTH)
        if isinstance(scope_policies, (str, bytes)) or not isinstance(
                scope_policies, Sequence):
            _raise_invalid("scope_policies", "invalid_type",
                           "scope policies must be a sequence")
        cleaned_policies: list[ScopeFieldPolicy] = []
        for index, item in enumerate(scope_policies):
            # 精确类型检查：策略子类可能携带额外状态或覆写行为。
            if type(item) is not ScopeFieldPolicy:
                _raise_invalid(f"scope_policies[{index}]", "invalid_type",
                               "scope policies must be ScopeFieldPolicy")
            cleaned_policies.append(item)
        if not cleaned_policies:
            _raise_invalid("scope_policies", "empty",
                           "a field must declare at least one scope policy")
        cleaned_policies.sort(key=lambda p: _scope_chain_index(p.scope))
        seen_scopes: set[FieldScope] = set()
        for policy in cleaned_policies:
            if policy.scope in seen_scopes:
                _raise_invalid("scope_policies", "duplicate_scope",
                               "scope policies must not repeat a scope")
            seen_scopes.add(policy.scope)
        for policy in cleaned_policies:
            if FieldState.INHERIT not in policy.allowed_states:
                continue
            parent = _SCOPE_PARENT[policy.scope]
            if parent is None or parent not in seen_scopes:
                _raise_invalid(
                    "scope_policies", "inherit_without_parent",
                    "INHERIT requires the field to also be declared at its "
                    "parent scope")
        object.__setattr__(self, "field_key", field_key)
        object.__setattr__(self, "field_type", field_type)
        object.__setattr__(self, "constraints", constraints)
        object.__setattr__(self, "label_es", formal_label)
        object.__setattr__(self, "label_zh", cleaned_label_zh)
        object.__setattr__(self, "explanation_zh", cleaned_explanation)
        object.__setattr__(self, "scope_policies", tuple(cleaned_policies))


# ---------------------------------------------------------------------------
# 维度策略 / 唯一性策略 / 文案规则 / 媒体要求
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False)
class DimensionPolicy:
    """color/size 维度使用策略（固定两维度，不扩展新维度）。"""

    color: DimensionUsage
    size: DimensionUsage

    def __init__(self, color: object, size: object) -> None:
        if not isinstance(color, DimensionUsage):
            _raise_invalid("color", "invalid_type",
                           "dimension usage must be a DimensionUsage member")
        if not isinstance(size, DimensionUsage):
            _raise_invalid("size", "invalid_type",
                           "dimension usage must be a DimensionUsage member")
        object.__setattr__(self, "color", color)
        object.__setattr__(self, "size", size)

    @classmethod
    def from_usage_mapping(
            cls, mapping: Mapping[DimensionKey, DimensionUsage]
    ) -> "DimensionPolicy":
        """从 {维度 → 用法} 映射构造；键必须恰为 color 与 size。"""
        if not isinstance(mapping, Mapping):
            _raise_invalid("", "invalid_type",
                           "dimension usage mapping required")
        cleaned: dict[DimensionKey, DimensionUsage] = {}
        for key, usage in mapping.items():
            if not isinstance(key, DimensionKey):
                _raise_invalid("", "invalid_dimension",
                               "unknown dimension in dimension policy")
            if not isinstance(usage, DimensionUsage):
                _raise_invalid("", "invalid_type",
                               "dimension usage must be a DimensionUsage "
                               "member")
            if key in cleaned:
                _raise_invalid("", "duplicate_dimension",
                               "duplicate dimension in dimension policy")
            cleaned[key] = usage
        for dimension in (DimensionKey.COLOR, DimensionKey.SIZE):
            if dimension not in cleaned:
                _raise_invalid("", "missing_dimension",
                               "dimension policy must cover both color and "
                               "size")
        return cls(color=cleaned[DimensionKey.COLOR],
                   size=cleaned[DimensionKey.SIZE])

    @property
    def used_dimensions(self) -> tuple[DimensionKey, ...]:
        """使用维度（usage != not_used），按 color→size 固定顺序。"""
        return tuple(dimension for dimension in DIMENSION_ORDER
                     if self._usage_of(dimension) is not DimensionUsage.NOT_USED)

    def _usage_of(self, dimension: DimensionKey) -> DimensionUsage:
        if dimension is DimensionKey.COLOR:
            return self.color
        return self.size


@dataclass(frozen=True, slots=True, init=False)
class UniquenessPolicy:
    """Style/Variant 唯一性策略。

    ``identity_dimensions``：组成活动 Variant 身份组合的维度引用，必须与
    DimensionPolicy 的“使用维度”完全一致（空 = 固定单一 Variant）。
    ``multiple_styles_allowed``：该类型是否允许一个 Product 存在多个活动
    Style（款式）；Style 身份仍以 product 内唯一 style_key 为准（B1 模型）。
    """

    identity_dimensions: frozenset[DimensionKey]
    multiple_styles_allowed: bool

    def __init__(self, identity_dimensions: object,
                 multiple_styles_allowed: object) -> None:
        if isinstance(identity_dimensions, (str, bytes)) or not isinstance(
                identity_dimensions, Sequence):
            _raise_invalid("identity_dimensions", "invalid_type",
                           "identity dimensions must be a sequence")
        cleaned: set[DimensionKey] = set()
        for index, item in enumerate(identity_dimensions):
            if not isinstance(item, DimensionKey):
                _raise_invalid(f"identity_dimensions[{index}]",
                               "invalid_dimension",
                               "identity dimensions must be DimensionKey "
                               "members")
            cleaned.add(item)
        if type(multiple_styles_allowed) is not bool:
            _raise_invalid("multiple_styles_allowed", "invalid_type",
                           "multiple_styles_allowed must be a boolean")
        object.__setattr__(self, "identity_dimensions", frozenset(cleaned))
        object.__setattr__(self, "multiple_styles_allowed",
                           multiple_styles_allowed)


@dataclass(frozen=True, slots=True, init=False)
class CopyRules:
    """基础西语文案（es-CL）规则（B2 只作受控声明与引用校验）。

    ``name_template_fields``：按顺序组成正式名称的字段引用（TEXT/ENUM）；
    ``description_fields``：按顺序组成正式描述的字段引用（TEXT）。顺序在
    B2 保持语义原样；引用存在性与类型适配由 ProductTypeDefinition 校验。
    空规则（无组成要求）合法。
    """

    name_template_fields: tuple[str, ...]
    description_fields: tuple[str, ...]

    def __init__(self, name_template_fields: object = (),
                 description_fields: object = ()) -> None:
        name_refs = _clean_field_refs(name_template_fields,
                                      field="name_template_fields")
        description_refs = _clean_field_refs(description_fields,
                                             field="description_fields")
        object.__setattr__(self, "name_template_fields", name_refs)
        object.__setattr__(self, "description_fields", description_refs)


def _clean_field_refs(refs: object, *, field: str) -> tuple[str, ...]:
    """文案引用：必须是 canonical lowercase snake_case，禁止 strip/归一。

    引用必须原样匹配字段 key 合同（``^[a-z][a-z0-9_]{0,63}$``）；
    ``" marca "``、大写、连字符、空串等直接拒绝，绝不做 trim 后接受。
    """
    if isinstance(refs, (str, bytes)) or not isinstance(refs, Sequence):
        _raise_invalid(field, "invalid_type",
                       "copy rule field references must be a sequence")
    cleaned: list[str] = []
    for index, item in enumerate(refs):
        if not isinstance(item, str) or not _LOWER_CODE_RE.fullmatch(item):
            _raise_invalid(
                f"{field}[{index}]", "invalid_format",
                "copy rule references must be canonical lowercase "
                "snake_case field keys")
        cleaned.append(item)
    seen: set[str] = set()
    for index, item in enumerate(cleaned):
        if item in seen:
            _raise_invalid(f"{field}[{index}]", "duplicate_reference",
                           "a copy rule must not repeat a field reference")
        seen.add(item)
    return tuple(cleaned)


@dataclass(frozen=True, slots=True, init=False)
class MediaRequirements:
    """媒体最低要求（V2 基础门槛之上只可提高）。

    主图数量固定恰为 1（不可放宽也不可改为 2）；详情图数量 ≥1、图片最小
    边 ≥800px、方向在方图/竖图基础门槛之上可收紧为仅方图。格式集合为固定
    基础门槛（JPEG/PNG/WebP），不在此处声明。
    """

    hero_images_per_variant: int
    min_detail_images: int
    min_image_side_px: int
    orientation: ImageOrientationPolicy

    def __init__(self, hero_images_per_variant: object =
                 BASE_HERO_IMAGES_PER_VARIANT,
                 min_detail_images: object = BASE_MIN_DETAIL_IMAGES,
                 min_image_side_px: object = BASE_MIN_IMAGE_SIDE_PX,
                 orientation: object = BASE_IMAGE_ORIENTATION) -> None:
        if type(hero_images_per_variant) is not int or isinstance(
                hero_images_per_variant, bool):
            _raise_invalid("hero_images_per_variant", "invalid_type",
                           "hero images per variant must be an integer")
        if hero_images_per_variant != BASE_HERO_IMAGES_PER_VARIANT:
            _raise_invalid(
                "hero_images_per_variant", "hero_not_exact_one",
                "every active variant must have exactly one hero image")
        if type(min_detail_images) is not int or isinstance(
                min_detail_images, bool):
            _raise_invalid("min_detail_images", "invalid_type",
                           "min detail images must be an integer")
        if min_detail_images < BASE_MIN_DETAIL_IMAGES:
            _raise_invalid(
                "min_detail_images", "below_base_minimum",
                "media requirements must not lower the V2 base detail "
                "image minimum")
        if type(min_image_side_px) is not int or isinstance(
                min_image_side_px, bool):
            _raise_invalid("min_image_side_px", "invalid_type",
                           "min image side must be an integer")
        if min_image_side_px < BASE_MIN_IMAGE_SIDE_PX:
            _raise_invalid(
                "min_image_side_px", "below_base_minimum",
                "media requirements must not lower the V2 base 800px "
                "image minimum")
        if not isinstance(orientation, ImageOrientationPolicy):
            _raise_invalid("orientation", "invalid_type",
                           "orientation must be an ImageOrientationPolicy "
                           "member")
        object.__setattr__(self, "hero_images_per_variant",
                           hero_images_per_variant)
        object.__setattr__(self, "min_detail_images", min_detail_images)
        object.__setattr__(self, "min_image_side_px", min_image_side_px)
        object.__setattr__(self, "orientation", orientation)


# ---------------------------------------------------------------------------
# ProductTypeDefinition：聚合 + 定义自身一致性
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False)
class ProductTypeDefinition:
    """声明式 Product Type 定义（不可变；构造即完成自身一致性校验）。"""

    product_type_key: str
    sku_category_code: str
    name_es: FormalText
    name_zh: str
    definition_schema_version: str
    adapter_version: str
    fields: tuple[FieldDefinition, ...]
    dimension_policy: DimensionPolicy
    uniqueness: UniquenessPolicy
    copy_rules: CopyRules
    media_requirements: MediaRequirements

    def __init__(
        self, *, product_type_key: object, sku_category_code: object,
        name_es: object, name_zh: object, adapter_version: object,
        fields: object, dimension_policy: object, uniqueness: object,
        copy_rules: object, media_requirements: object,
        definition_schema_version: object = DEFINITION_SCHEMA_VERSION,
    ) -> None:
        issues: list[FieldIssue] = []

        def issue(field: str, code: str, message: str) -> None:
            issues.append(FieldIssue(field=field, code=code,
                                     message=message))

        # -- 标量格式/内容校验：单值错误为 InvalidArgumentError（不回显正文）。
        if not isinstance(product_type_key, str) \
                or not _TYPE_KEY_RE.fullmatch(product_type_key):
            _raise_invalid("product_type_key", "invalid_format",
                           "product type key must be a stable lowercase key")
        if not isinstance(sku_category_code, str) \
                or not _SKU_CODE_RE.fullmatch(sku_category_code):
            _raise_invalid(
                "sku_category_code", "invalid_format",
                "sku category code must be 2-5 uppercase ASCII letters")
        if not isinstance(adapter_version, str) \
                or not _valid_version(adapter_version):
            _raise_invalid("adapter_version", "invalid_format",
                           "adapter version must be a stable numeric "
                           "version key")
        if definition_schema_version != DEFINITION_SCHEMA_VERSION:
            _raise_invalid("definition_schema_version",
                           "unsupported_schema_version",
                           "unsupported definition schema version")

        # -- 结构类型校验（精确类型：拒绝可携带可变状态/覆写行为的子类）。
        if not (isinstance(name_es, str) or type(name_es) is FormalText):
            raise InvalidArgumentError(
                "definition name_es must be es-CL text", field="name_es",
                details={"reason": "invalid_type"})
        if isinstance(name_es, str):
            name_es_clean = FormalText(name_es)
        else:
            name_es_clean = name_es
        name_zh_clean = _clean_text(name_zh, field="name_zh",
                                    what="Chinese type name",
                                    max_length=_MAX_LABEL_LENGTH)
        if isinstance(fields, (str, bytes)) or not isinstance(fields,
                                                              Sequence):
            raise InvalidArgumentError(
                "definition fields must be a sequence of FieldDefinition",
                field="fields", details={"reason": "invalid_type"})
        if type(dimension_policy) is not DimensionPolicy:
            raise InvalidArgumentError(
                "dimension_policy must be a DimensionPolicy",
                field="dimension_policy", details={"reason": "invalid_type"})
        if type(uniqueness) is not UniquenessPolicy:
            raise InvalidArgumentError(
                "uniqueness must be a UniquenessPolicy",
                field="uniqueness", details={"reason": "invalid_type"})
        if type(copy_rules) is not CopyRules:
            raise InvalidArgumentError(
                "copy_rules must be a CopyRules",
                field="copy_rules", details={"reason": "invalid_type"})
        if type(media_requirements) is not MediaRequirements:
            raise InvalidArgumentError(
                "media_requirements must be a MediaRequirements",
                field="media_requirements",
                details={"reason": "invalid_type"})
        cleaned_fields: list[FieldDefinition] = []
        for index, item in enumerate(fields):
            if type(item) is not FieldDefinition:
                raise InvalidArgumentError(
                    "definition fields must contain FieldDefinition objects",
                    field=f"fields[{index}]",
                    details={"reason": "invalid_type"})
            cleaned_fields.append(item)

        # -- 规范化：字段按 key 稳定排序。
        cleaned_fields.sort(key=lambda f: f.field_key)
        fields_tuple = tuple(cleaned_fields)

        # -- 字段 key 唯一性。
        for index in range(1, len(fields_tuple)):
            if fields_tuple[index].field_key \
                    == fields_tuple[index - 1].field_key:
                issue("fields", "duplicate_field_key",
                      "field key must be unique within a definition")

        # -- Variant 唯一性引用与维度策略一致性（identity == 使用维度）。
        used_dimensions = frozenset(dimension_policy.used_dimensions)
        if uniqueness.identity_dimensions != used_dimensions:
            issue("uniqueness.identity_dimensions",
                  "identity_dimension_mismatch",
                  "variant identity dimensions must match the dimensions "
                  "used by the dimension policy")

        # -- 文案规则引用校验。
        by_key = {item.field_key: item for item in fields_tuple}
        for rule_name, rule_fields, allowed_types in (
                ("name_template_fields",
                 copy_rules.name_template_fields,
                 _NAME_TEMPLATE_FIELD_TYPES),
                ("description_fields",
                 copy_rules.description_fields,
                 _DESCRIPTION_FIELD_TYPES)):
            for ref in rule_fields:
                target = by_key.get(ref)
                if target is None:
                    issue(f"copy_rules.{rule_name}", "unknown_copy_reference",
                          "copy rules reference an undefined field")
                    continue
                if target.field_type not in allowed_types:
                    issue(f"copy_rules.{rule_name}",
                          "invalid_copy_field_type",
                          "copy rules reference a field whose type is not "
                          "allowed for this rule")

        if issues:
            raise ValidationFailedError(issues=issues)

        # -- 全部通过后固化（不可变）。
        object.__setattr__(self, "product_type_key", product_type_key)
        object.__setattr__(self, "sku_category_code", sku_category_code)
        object.__setattr__(self, "name_es", name_es_clean)
        object.__setattr__(self, "name_zh", name_zh_clean)
        object.__setattr__(self, "definition_schema_version",
                           DEFINITION_SCHEMA_VERSION)
        object.__setattr__(self, "adapter_version", adapter_version)
        object.__setattr__(self, "fields", fields_tuple)
        object.__setattr__(self, "dimension_policy", dimension_policy)
        object.__setattr__(self, "uniqueness", uniqueness)
        object.__setattr__(self, "copy_rules", copy_rules)
        object.__setattr__(self, "media_requirements", media_requirements)

    # -- 供 Registry 重复校验的确定性入口（构造已保证合法；此处幂等）。 --
    def self_check(self) -> None:
        """重复执行定义自身一致性校验（Registry 防御性 fail-closed）。"""
        # 重新走一遍构造校验：构造合法则必然通过；重复 key/引用问题在
        # 构造期已不可达，这里仅防御子类/未来变更。
        ProductTypeDefinition(
            product_type_key=self.product_type_key,
            sku_category_code=self.sku_category_code, name_es=self.name_es,
            name_zh=self.name_zh,
            definition_schema_version=self.definition_schema_version,
            adapter_version=self.adapter_version, fields=self.fields,
            dimension_policy=self.dimension_policy,
            uniqueness=self.uniqueness, copy_rules=self.copy_rules,
            media_requirements=self.media_requirements)


__all__ = [
    "BASE_HERO_IMAGES_PER_VARIANT", "BASE_IMAGE_FORMATS",
    "BASE_IMAGE_ORIENTATION", "BASE_MIN_DETAIL_IMAGES",
    "BASE_MIN_IMAGE_SIDE_PX", "CONSTRAINTS_BY_FIELD_TYPE",
    "DEFINITION_SCHEMA_VERSION",
    "BooleanConstraint", "CopyRules", "DecimalConstraint",
    "DimensionPolicy", "DimensionUsage", "DurationConstraint",
    "EnumConstraint", "EnumOptionDefinition", "FieldConstraint",
    "FieldDefinition", "FieldType", "IdentifierConstraint",
    "ImageOrientationPolicy", "IntegerConstraint", "MeasurementConstraint",
    "MediaRequirements", "MultiEnumConstraint", "ProductTypeDefinition",
    "RangeConstraint", "ScopeFieldPolicy", "TextConstraint",
    "UniquenessPolicy",
]
