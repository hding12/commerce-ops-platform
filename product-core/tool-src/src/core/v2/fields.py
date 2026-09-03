"""core.v2 字段系统纯值对象与确定性继承链（S2-01A，验收修正版）。

冻结内容（依据任务合同、V2 设计 8.2/8.3、9.4 与 Codex 首轮验收修正）：

- ``FormalText``：locale 固定为 es-CL 的正式文本；中文只允许作为 explanation_zh
  等说明元数据，绝不进入正式值（Han/CJK 字符被确定性拒绝）。
- ``FieldValue``：四态（UNSET/INHERIT/VALUE/NOT_APPLICABLE）声明值。只有
  ``VALUE`` 携带最终 es-CL 规范值；其余状态拒绝业务值；禁止以 None、空字符串
  或魔法文本替代状态。**不保存 raw_input**：用户自然语言/AI 原始建议属于
  Proposal/AI Run，Apply 后 Product Revision 只保存最终规范值与声明状态。
- ``EffectiveFieldValue`` 与 ``resolve_field_chain``：解析后的有效值对象与纯
  确定性继承解析。语义：UNSET=未填写、INHERIT=显式继承，二者**不等价**——
  目标作用域 VALUE/NOT_APPLICABLE 直接返回；INHERIT 才向父级查找；目标缺失或
  UNSET 得到 Effective UNSET，不穿透到父 VALUE；父级再次 INHERIT 才继续；
  链根（默认 PRODUCT）INHERIT 非法。本任务**不嵌入 Product Type 规则**
  （字段类型/必填/允许状态等由 S2-01B Registry 提供），只提供其依赖的纯值对象。
- 本模块只使用 Python 标准库。
"""

from __future__ import annotations

import math
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from .enums import EffectiveState, FieldScope, FieldState, Locale
from .errors import InvalidArgumentError

# 从根作用域到叶子作用域的声明顺序（PRODUCT → STYLE → VARIANT）。
SCOPE_CHAIN: Final[tuple[FieldScope, ...]] = (
    FieldScope.PRODUCT,
    FieldScope.STYLE,
    FieldScope.VARIANT,
)

# FormalText 通用 TEXT 正式值：仅设防滥用上限；具体字段长度由 S2-01B
# Product Type Validator 约束。列表 token 走短单行清洗。
_FORMAL_TEXT_MAX: Final[int] = 20000
_LIST_TOKEN_MAX: Final[int] = 64

# CJK 判定范围：Han（含扩展）与常见中文标点/全角形式。es-CL 正式值不得含之。
_CJK_RANGES: Final[tuple[tuple[int, int], ...]] = (
    (0x2E80, 0x2EFF),   # CJK 部首补充
    (0x3000, 0x303F),   # CJK 符号与标点
    (0x3400, 0x4DBF),   # 扩展 A
    (0x4E00, 0x9FFF),   # 统一表意文字
    (0xF900, 0xFAFF),   # 兼容表意文字
    (0xFF00, 0xFFEF),   # 全角形式
    (0x20000, 0x2FA1F), # 扩展 B 及以后
)


def contains_cjk(text: str) -> bool:
    """判定文本是否含 CJK 字符（用于拒绝中文进入 es-CL 正式值）。"""
    return any(lo <= ord(ch) <= hi for ch in text for lo, hi in _CJK_RANGES)


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def clean_es_cl_text(value: object, *, field: str, max_length: int) -> str:
    """es-CL 正式文本清洗（通用 TEXT 值，含段落详情描述）。

    规则：Unicode NFC；CRLF/CR 规范为 LF；trim 整体首尾；保留 LF（段落）与
    普通空格；拒绝 NUL 与其他控制字符（\t 等）；继续拒绝 CJK；仅设防滥用上限
    ``max_length``（具体字段长度留给 S2-01B Product Type Validator）。
    失败统一抛 ``InvalidArgumentError``（不回显大文本）。
    """
    if not isinstance(value, str):
        raise InvalidArgumentError("formal text must be a string",
                                   field=field, details={"reason": "invalid_type"})
    normalized = unicodedata.normalize("NFC", value)
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
    if any((ord(ch) < 0x20 or ord(ch) == 0x7F) and ch != "\n"
           for ch in normalized):
        raise InvalidArgumentError(
            "formal text must not contain control characters other than LF",
            field=field, details={"reason": "control_chars"})
    trimmed = normalized.strip()
    if not trimmed:
        raise InvalidArgumentError("formal text must not be empty",
                                   field=field, details={"reason": "empty"})
    if contains_cjk(trimmed):
        raise InvalidArgumentError(
            "formal value must be Spanish (es-CL); Chinese is only allowed as "
            "explanation metadata",
            field=field, details={"reason": "non_es_cl_text"})
    if len(trimmed) > max_length:
        raise InvalidArgumentError("formal text is too long",
                                   field=field, details={"reason": "too_long"})
    return trimmed


def _clean_single_line_token(value: object, *, field: str, max_length: int) -> str:
    """列表 token / enum 候选项清洗：短单行（拒绝任意控制字符含 LF/TAB），
    压缩内部空白为单空格。不套用多段 FormalText 规则。"""
    if not isinstance(value, str):
        raise InvalidArgumentError("list token must be a string",
                                   field=field, details={"reason": "invalid_type"})
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise InvalidArgumentError("list token must be a single line",
                                   field=field, details={"reason": "control_chars"})
    normalized = unicodedata.normalize("NFC", value)
    collapsed = " ".join(normalized.split())
    if not collapsed:
        raise InvalidArgumentError("list token must not be empty",
                                   field=field, details={"reason": "empty"})
    if contains_cjk(collapsed):
        raise InvalidArgumentError(
            "list token must be Spanish (es-CL) content",
            field=field, details={"reason": "non_es_cl_text"})
    if len(collapsed) > max_length:
        raise InvalidArgumentError("list token is too long",
                                   field=field, details={"reason": "too_long"})
    return collapsed


@dataclass(frozen=True, slots=True)
class FormalText:
    """正式文本值：locale 固定标记为 es-CL（当前唯一允许的语言）。

    用于正式商品名称与 ``FieldValue`` 的文本 VALUE（通用 TEXT 值，含多段
    详情描述）；``value`` 为规范 es-CL 文本：Unicode NFC、CRLF/CR→LF、保留
    LF 段落与内部空格，仅设防滥用上限（20000）；字段级长度约束留给 S2-01B
    Product Type Validator。中文只能作为 explanation_zh 等说明元数据。
    """

    value: str
    locale: Locale = Locale.ES_CL

    def __post_init__(self) -> None:
        if not isinstance(self.locale, Locale):
            raise InvalidArgumentError("locale must be a Locale member",
                                       field="locale",
                                       details={"reason": "invalid_type"})
        if self.locale is not Locale.ES_CL:
            raise InvalidArgumentError(
                "formal text currently only supports es-CL; Chinese is only "
                "allowed as explanation metadata",
                field="locale", details={"reason": "unsupported_locale"})
        cleaned = clean_es_cl_text(self.value, field="value",
                                   max_length=_FORMAL_TEXT_MAX)
        object.__setattr__(self, "value", cleaned)


# ---------------------------------------------------------------------------
# 声明值 FieldValue
# ---------------------------------------------------------------------------


def _normalize_declared_value(value: object, *, field: str) -> object:
    """规范化 ``VALUE`` 声明值并做严格类型/内容校验。

    允许域（S2-01A 冻结；字段类型/单位系统属 S2-01B 串行扩展）：
    ``FormalText``（正式文本，自带 es-CL 标记）、JSON 安全标量
    （bool/int/finite-float）、以及由标量组成的非空列表。
    dict/嵌套容器/None/任意对象一律 fail-closed。
    """
    if isinstance(value, FormalText):
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidArgumentError("field value must be finite",
                                       field=field, details={"reason": "non_finite"})
        return value
    if isinstance(value, str):
        raise InvalidArgumentError(
            "top-level text VALUE must use FormalText (locale=es-CL)",
            field=field, details={"reason": "untagged_text"})
    if isinstance(value, (list, tuple)):
        if not value:
            raise InvalidArgumentError(
                "empty collection cannot be a VALUE; use UNSET instead",
                field=field, details={"reason": "empty_collection"})
        result: list[object] = []
        for item in value:
            if isinstance(item, bool):
                result.append(item)
            elif isinstance(item, int):
                result.append(item)
            elif isinstance(item, float):
                if not math.isfinite(item):
                    raise InvalidArgumentError("field value must be finite",
                                               field=field,
                                               details={"reason": "non_finite"})
                result.append(item)
            elif isinstance(item, str):
                token = _clean_single_line_token(item, field=field,
                                                 max_length=_LIST_TOKEN_MAX)
                result.append(token)
            else:
                raise InvalidArgumentError(
                    "collection VALUE may only contain scalar items",
                    field=field, details={"reason": "invalid_type"})
        return tuple(result)
    raise InvalidArgumentError(
        "field value has an unsupported type",
        field=field, details={"reason": "invalid_type"})


@dataclass(frozen=True, slots=True, init=False)
class FieldValue:
    """字段声明值（四态）。

    - ``VALUE``：本层填写。``value`` 为最终规范值（文本必须经 ``FormalText``，
      标记 locale=es-CL）。正式 Product **不保存** raw_input：用户自然语言输入
      与 AI 原始建议属于 Proposal/AI Run，不进 Revision。
    - ``UNSET`` / ``INHERIT`` / ``NOT_APPLICABLE``：**不得携带业务值**。
      INHERIT = 本层显式继承上层；链根（PRODUCT 作用域）INHERIT 非法。
    """

    state: FieldState
    value: object | None

    def __init__(self, state: FieldState, *,
                 value: object | None = None) -> None:
        if not isinstance(state, FieldState):
            raise InvalidArgumentError("state must be a FieldState member",
                                       field="state",
                                       details={"reason": "invalid_type"})
        if state is FieldState.VALUE:
            if value is None:
                raise InvalidArgumentError(
                    "VALUE state requires a business value",
                    field="value", details={"reason": "required"})
            normalized = _normalize_declared_value(value, field="value")
        else:
            if value is not None:
                raise InvalidArgumentError(
                    f"{state.value} state must not carry a business value",
                    field="value", details={"reason": "not_allowed_for_state"})
            normalized = None
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "value", normalized)


# ---------------------------------------------------------------------------
# 解析后的有效值对象与确定性继承
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, init=False)
class EffectiveFieldValue:
    """确定性继承解析后的有效值对象（与声明分离，结果无 INHERIT）。

    ``origin_scope`` 是实际提供该有效值的声明作用域（可经多层 INHERIT 指向
    祖先）；``VALUE``/``NOT_APPLICABLE`` 必须带来源作用域，``UNSET`` 不得
    携带任何值/来源。
    """

    state: EffectiveState
    value: object | None
    origin_scope: FieldScope | None

    def __init__(self, state: EffectiveState, *,
                 value: object | None = None,
                 origin_scope: FieldScope | None = None) -> None:
        if not isinstance(state, EffectiveState):
            raise InvalidArgumentError(
                "effective state must be an EffectiveState member "
                "(resolved values never carry INHERIT)",
                field="state", details={"reason": "invalid_type"})
        if state is EffectiveState.VALUE:
            if value is None:
                raise InvalidArgumentError(
                    "VALUE state requires an effective value",
                    field="value", details={"reason": "required"})
            normalized = _normalize_declared_value(value, field="value")
        elif state is EffectiveState.NOT_APPLICABLE:
            if value is not None:
                raise InvalidArgumentError(
                    "NOT_APPLICABLE must not carry a value",
                    field="value", details={"reason": "not_allowed_for_state"})
            normalized = None
        else:  # UNSET
            if value is not None:
                raise InvalidArgumentError(
                    "UNSET must not carry a value",
                    field="value", details={"reason": "not_allowed_for_state"})
            normalized = None
        if state is EffectiveState.UNSET:
            if origin_scope is not None:
                raise InvalidArgumentError(
                    "UNSET effective value must not declare an origin scope",
                    field="origin_scope", details={"reason": "not_allowed_for_state"})
            resolved_origin: FieldScope | None = None
        else:
            if not isinstance(origin_scope, FieldScope):
                raise InvalidArgumentError(
                    "non-UNSET effective value requires an origin scope",
                    field="origin_scope", details={"reason": "required"})
            resolved_origin = origin_scope
        object.__setattr__(self, "state", state)
        object.__setattr__(self, "value", normalized)
        object.__setattr__(self, "origin_scope", resolved_origin)


def resolve_field_chain(
    declared: Mapping[FieldScope, FieldValue],
    scopes: Sequence[FieldScope] = SCOPE_CHAIN,
) -> EffectiveFieldValue:
    """确定性继承解析（不嵌入 Product Type 规则）。

    语义（UNSET 与 INHERIT 不等价）：

    - 从目标/叶作用域（``scopes[-1]``）开始：
      * 声明为 VALUE / NOT_APPLICABLE → 直接返回该值（origin=该作用域）；
      * 声明为 INHERIT → 向父级继续查找；父级再次 INHERIT 才继续向上；
      * 声明缺失或 UNSET → Effective UNSET，**不穿透**到父 VALUE；
    - 链根（默认 PRODUCT）出现 INHERIT → 非法（没有可继承的父级）。

    ``declared`` 中出现链外作用域键视为 fail-closed 错误。
    """
    if not isinstance(declared, Mapping):
        raise InvalidArgumentError("declared must be a mapping of scope to FieldValue",
                                   field="", details={"reason": "invalid_type"})
    for key, item in declared.items():
        if not isinstance(key, FieldScope):
            raise InvalidArgumentError("declaration keys must be FieldScope members",
                                       field="", details={"reason": "invalid_type"})
        if not isinstance(item, FieldValue):
            raise InvalidArgumentError("declaration values must be FieldValue",
                                       field=key.value,
                                       details={"reason": "invalid_type"})
    for scope in scopes:
        if not isinstance(scope, FieldScope):
            raise InvalidArgumentError("scopes must contain FieldScope members",
                                       field="", details={"reason": "invalid_type"})
    chain = tuple(scopes)
    # 只允许 SCOPE_CHAIN 的非空前缀：拒绝空链、重复、乱序、跳级、起点非
    # PRODUCT 与超长；避免空链 IndexError 与乱序歧义。
    if not chain or chain != SCOPE_CHAIN[:len(chain)]:
        raise InvalidArgumentError(
            "inheritance scopes must be a non-empty prefix of SCOPE_CHAIN "
            "starting at PRODUCT",
            field="", details={"reason": "invalid_chain"})
    chain_set = frozenset(chain)
    outside = [scope.value for scope in declared if scope not in chain_set]
    if outside:
        raise InvalidArgumentError(
            "declaration contains a scope outside the inheritance chain",
            field="", details={"reason": "scope_out_of_chain"})
    index = len(chain) - 1
    while True:
        scope = chain[index]
        declaration = declared.get(scope)
        if declaration is None or declaration.state is FieldState.UNSET:
            # 缺失/UNSET 均表示“本层未填写”：不再向父级穿透。
            return EffectiveFieldValue(EffectiveState.UNSET)
        if declaration.state is FieldState.VALUE:
            return EffectiveFieldValue(EffectiveState.VALUE,
                                       value=declaration.value,
                                       origin_scope=scope)
        if declaration.state is FieldState.NOT_APPLICABLE:
            return EffectiveFieldValue(EffectiveState.NOT_APPLICABLE,
                                       origin_scope=scope)
        # INHERIT：显式继承父级；父级再次 INHERIT 才继续。
        if index == 0:
            raise InvalidArgumentError(
                "INHERIT is not allowed at the root of an inheritance chain "
                "(nothing to inherit from)",
                field=scope.value, details={"reason": "inherit_at_root"})
        index -= 1


__all__ = [
    "SCOPE_CHAIN",
    "EffectiveFieldValue",
    "FieldValue",
    "FormalText",
    "clean_es_cl_text",
    "contains_cjk",
    "resolve_field_chain",
]
