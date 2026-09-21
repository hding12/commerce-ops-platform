"""S2-02A 语义 SKU 纯 Application 合同（不可变生成依据 / 批量首次分配请求与结果 /
只读 Registry Port / 不解析 SKU 的确定性生成规则）。

角色与边界（本文件只冻结纯合同，**不含任何实现 / IO**）：

- 无 SQLite、无锁、无 Mutation 逻辑、无文件/网络访问、无渠道调用；只用 Python
  标准库。``allocate_batch`` 的原子性与唯一性约束由后续 SQLite 基础设施实现承担，
  本模块只冻结请求/结果形状与 Port 语义。
- 不提供 parse：内部 SKU 是**生成即冻结**的字符串，读取侧把 internal_sku 当不透明
  键使用，**禁止**任何实现从完整 SKU 字符串反推事实或结构（事实值也不得从 SKU 反推）。

确定性生成规则（``build_internal_sku``）：带连字符的 ``category-number-feature``
格式，所有段用 ``-`` 分隔：

::

    internal_sku = <category_code>-<product_number:04d>[-<特征段...>]

- ``category_code``：2–5 位大写 ASCII 字母（``[A-Z]{2,5}``），如 ``CAL``。
- ``product_number``：该 Product 在分类内的正整数，最少 4 位（``0001`` 起），
  自然扩位匹配 ``[0-9]{4,}``（``10000``、``123456``），不截断、不回绕。
- 特征段固定按 **Style→Color→Size** 顺序，各自以 ``-`` 分隔：``style_code`` /
  ``color_code`` / ``size_code`` 为 ``[A-Z0-9]{1,5}``（非 None 时）。默认 Style 以
  ``style_key == "default"`` 表示且 ``style_code`` 必须为 ``None``，Style 段整体省略。
- 无任何特征代码（默认 Style 且 color/size 均为 None）时只追加一个固定哨兵段
  ``STD``（standard / 默认单品配置）。
- 结果无空格；格式完整且与自然扩位一致。示例：``CAL-0001-STD``、
  ``CAL-0007-DEP-ROJ-42``、``CAL-0007-ROJ-42``、``CAL-10000-DEP-ROJ-42``。

``SkuGenerationBasis`` 保存**事实**（``style_key``/``color``/``size``，自然语言事实，
如 ``"default"``/``"Rojo claro"``/``"Talla 42"``）与**已确认代码**（``style_code``/
``color_code``/``size_code``），事实与对应代码**必须成对出现/缺失**：

- ``style_key`` 恒必填。``style_key == "default"`` → ``style_code`` 必须为 ``None``；
  非 default 的命名 Style → 必须有合法 ``style_code``。
- ``color`` 与 ``color_code``：两者同为非 None（成对出现）或同为 None（成对缺失），
  不允许只给其一；``size`` 与 ``size_code`` 同理。
- 事实只随 basis/assignment 存储，**永不进入 SKU 字符串**——事实值不可能从完整 SKU
  反推；SKU 只由已确认代码 + 分类 + product_number 决定。

代码字符集（所有代码**严格校验、拒绝静默修正**——不自动转大写、不去空格、不补位）：

- ``category_code``：仅 2–5 位大写 ASCII 字母。
- 特征代码（``style_code``/``color_code``/``size_code``）：仅 1–5 位大写 ASCII
  字母或数字。

统一拒绝：非字符串、空串、任意空白、任意控制字符、小写、分隔符/其他符号、bool 伪装
整数（``True``/``False`` 冒充代码）与非预期长度；成对规则破坏（事实有码缺、码有事实
缺、default Style 带 style_code）同样拒绝。失败抛 ``InvalidArgumentError``，details
只含 ``{"field": ..., "reason": ...}`` 固定键，公开消息与 repr **永不回显输入值**。

批量首次分配（V2 语义：一次 Product Apply = 一个 batch）：

- 同一 ``SkuAllocationRequest`` 表示**一个 Product 首次 Apply 的全部活动 Variant**：
  ``product_id``/``product_key``/``product_type_key``/``category_code`` 非空，
  ``variants`` 非空且各 Variant 的 ``variant_id``、``variant_key`` 各自唯一
  （``variant_key`` 只在 Product 内唯一）。``product_legacy_key`` 为 bool 标记
  （该 Product 是否来自旧系统迁移/持有旧渠道键），缺省 ``False``；不保存旧键字符串。
- 请求不含 ``product_number``（首次 Apply 尚无编号）；分配后同一 Product 的**全部
  结果共享同一 ``product_number``**。``SkuVariantRequest`` 以
  ``variant_legacy_key: bool = False`` 标记该 Variant 是否对应旧键。
- ``SkuAssignment`` 只读且自洽：保存 ``internal_sku``、稳定 Product/Variant 身份
  （``product_id``/``product_key``/``product_type_key``/``variant_id``/
  ``variant_key``）、``category_code``/``product_number``（同一 Product 全部
  assignment 共享同一编号）、完整 basis、``product_legacy_key`` 与
  ``variant_legacy_key``（bool 标记），以及**显式必填**的 ``assigned_at``
  （timezone-aware；构造器**不**调用 ``utc_now()`` 补默认值）。构造时强制校验
  ``internal_sku`` 必须等于 ``build_internal_sku(category_code, product_number,
  basis)`` 的确定性结果，不匹配抛 ``InvalidArgumentError``
  （``reason=sku_mismatch``），从结构上杜绝“SKU 与生成依据不一致”进入权威侧。
- ``SkuAllocationResult`` 保存 Product 级事实并**交叉校验**：``product_id``/
  ``product_key``/``product_type_key``/``category_code``/``product_number``/
  ``product_legacy_key`` 与每个 assignment 完全一致，且同批 assignment 的
  ``assigned_at`` **必须完全相同**；variant 身份仍唯一（构造即防调用方传入互相矛盾
  的结果）。

``SkuRegistryPort``（runtime_checkable，只读 + allocate_batch）：

- 方法面**只**包含：``allocate_batch``、``get_by_internal_sku``、
  ``get_by_variant``、``get_product_allocation``；**不暴露** update/delete/reuse/parse。
  ``get_by_variant(product_key, variant_key)``：``variant_key`` 只在 Product 内唯一，
  因此读取须同时给出 Product 与 Variant 身份。
- 命名注记：产品级只读即“取回某 Product 的整批分配”；个别并行/后续设计文字中把该
  读取写作 ``list_for_product``，本合同冻结为 ``get_product_allocation`` 一个方法名。
- 错误语义（由实现抛出，见各方法 docstring）：非法请求/参数 →
  ``InvalidArgumentError``；与既有分配冲突（重复 variant_key、重复 internal_sku、
  产品已分配）→ ``ConflictError``；维护只读/生命周期状态不允许写入 → ``InvalidStateError``。
  错误码不新增全局 ``ErrorCode``，统一沿用 ``contracts.errors`` 既有错误类型与
  ``details.reason`` 约定。

身份/事实文本清洗语义与 ``contracts._tokens`` 保持一致（复制规则，避免跨包私有耦合）：
必填 token 非空、去首尾空白、拒绝任意控制字符；事实文本允许内部空白与 Unicode。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable

from commerce_ops.application.contracts import InvalidArgumentError, ensure_aware_datetime

# 默认 Style 的事实键哨兵；其 style_code 必须为 None（Style 段从 SKU 省略）。
DEFAULT_STYLE_KEY = "default"
# 无任何特征代码时的特征段哨兵（standard 默认单品配置）。
_NO_FEATURE_TOKEN = "STD"

_CATEGORY_CODE_RE = re.compile(r"^[A-Z]{2,5}$")
_FEATURE_CODE_RE = re.compile(r"^[A-Z0-9]{1,5}$")
_UPPER_ASCII = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_UPPER_ALNUM = _UPPER_ASCII + "0123456789"
_LOWERCASE_ASCII = "abcdefghijklmnopqrstuvwxyz"


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return InvalidArgumentError(message, details={"field": field, "reason": reason})


def _has_control(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _clean_required_token(value: object, *, field: str) -> str:
    """必填身份 token：非空、去首尾空白、拒绝任意控制字符。

    语义与 ``contracts._tokens.clean_required_token`` 一致（本模块有意复制，
    避免跨包依赖私有清洗模块）；错误不回显输入值。
    """
    if not isinstance(value, str):
        raise _invalid(field, "invalid_type", f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        raise _invalid(field, "empty", f"{field} must not be empty")
    if _has_control(stripped):
        raise _invalid(field, "control_characters", f"{field} must not contain control characters")
    return stripped


def _reject_illegal_code(value: str, *, field: str, min_len: int, max_len: int, alphabet: str) -> None:
    """对代码字符串做字符类拒绝（固定 reason，不回显输入值）。"""
    if _has_control(value):
        raise _invalid(field, "control_characters", f"{field} must not contain control characters")
    if any(ch.isspace() for ch in value):
        raise _invalid(field, "whitespace", f"{field} must not contain whitespace")
    if any(ch in _LOWERCASE_ASCII for ch in value):
        raise _invalid(field, "lowercase", f"{field} must use uppercase ASCII characters")
    if not (min_len <= len(value) <= max_len):
        raise _invalid(field, "invalid_length", f"{field} has an invalid length")
    if any(ch not in alphabet for ch in value):
        raise _invalid(field, "invalid_character", f"{field} contains invalid characters")


def _normalize_category_code(value: object, *, field: str = "category_code") -> str:
    """category_code：2–5 位大写 ASCII 字母，严格校验、不静默修正。"""
    if not isinstance(value, str):
        raise _invalid(field, "invalid_type", f"{field} must be a string")
    if value == "":
        raise _invalid(field, "empty", f"{field} must not be empty")
    if _CATEGORY_CODE_RE.fullmatch(value) is None:
        _reject_illegal_code(value, field=field, min_len=2, max_len=5, alphabet=_UPPER_ASCII)
    return value


def _normalize_feature_code(value: object, *, field: str) -> str | None:
    """特征代码（style_code/color_code/size_code）：``None`` 合法（无此维/默认）。

    非 ``None`` 时须为 1–5 位大写 ASCII 字母或数字；拒绝空白、控制字符、小写、
    分隔符、bool 伪装整数与静默修正。
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid(field, "invalid_type", f"{field} must be a string or None")
    if value == "":
        raise _invalid(field, "empty", f"{field} must not be empty")
    if _FEATURE_CODE_RE.fullmatch(value) is None:
        _reject_illegal_code(value, field=field, min_len=1, max_len=5, alphabet=_UPPER_ALNUM)
    return value


def _normalize_optional_fact(value: object, *, field: str) -> str | None:
    """可选事实文本（color/size）：``None`` 合法；否则非空、去首尾空白、无控制字符。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid(field, "invalid_type", f"{field} must be a string or None")
    stripped = value.strip()
    if not stripped:
        raise _invalid(field, "empty", f"{field} must not be empty")
    if _has_control(stripped):
        raise _invalid(field, "control_characters", f"{field} must not contain control characters")
    return stripped


def _normalize_product_number(value: object, *, field: str = "product_number") -> int:
    """product_number：正整数（bool 视为非法类型）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(field, "invalid_type", f"{field} must be a positive integer")
    if value < 1:
        raise _invalid(field, "out_of_range", f"{field} must be >= 1")
    return value


def _normalize_bool(value: object, *, field: str) -> bool:
    """bool 标记：只接受真正的 bool（``True``/``False``），拒绝 1/0/字符串/None 等。"""
    if not isinstance(value, bool):
        raise _invalid(field, "invalid_type", f"{field} must be a bool")
    return value


def _normalize_assigned_at(value: object, *, field: str = "assigned_at") -> datetime:
    """assigned_at：显式必填的 timezone-aware datetime（构造器不调用 ``utc_now()``）。

    非 datetime 抛 ``TypeError``、naive datetime 抛 ``ValueError``（与
    ``contracts.dto.ensure_aware_datetime`` 语义一致，属编程错误）。
    """
    if not isinstance(value, datetime):
        raise TypeError(f"{field} must be a datetime")
    ensure_aware_datetime(value, field=field)
    return value


def _require_basis(value: object) -> "SkuGenerationBasis":
    if not isinstance(value, SkuGenerationBasis):
        raise _invalid("basis", "invalid_type", "basis must be a SkuGenerationBasis instance")
    return value


def _compose_feature_codes(basis: "SkuGenerationBasis") -> str:
    """按 Style→Color→Size 顺序拼接非 None 特征码；全 None 时取 ``STD``。

    拼接只用于内部 SKU 的特征段集合判断（``STD`` 或非空集合），实际连字符由调用方完成。
    """
    parts = [part for part in (basis.style_code, basis.color_code, basis.size_code) if part is not None]
    if not parts:
        return _NO_FEATURE_TOKEN
    return "-".join(parts)


def build_internal_sku(category_code: object, product_number: object, basis: object) -> str:
    """确定性生成内部 SKU：``<category_code>-<product_number:04d>[-<特征段...>]``。

    所有段用 ``-`` 分隔；特征段固定按 Style→Color→Size 顺序：默认 Style
    （``style_key == "default"``，``style_code=None``）整体省略；其余 ``None``
    特征码省略；无任何特征代码时只追加 ``STD`` 段。``product_number`` 为正整数、
    最少 4 位、自然扩位匹配 ``[0-9]{4,}``（示例 ``CAL-0001-STD``、
    ``CAL-0007-DEP-ROJ-42``、``CAL-10000-ROJ-42``）。结果无空格。

    ``category_code``/``product_number``/``basis`` 均在此校验（不接受已损坏的输入）；
    本函数是**纯函数**：不解析 SKU、不读状态、无副作用。失败抛 ``InvalidArgumentError``，
    details 只含 ``{"field": ..., "reason": ...}``，不回显输入值。
    """
    category = _normalize_category_code(category_code, field="category_code")
    number = _normalize_product_number(product_number, field="product_number")
    required_basis = _require_basis(basis)
    feature = _compose_feature_codes(required_basis)
    return f"{category}-{number:04d}-{feature}"


@dataclass(frozen=True, slots=True)
class SkuGenerationBasis:
    """一次 SKU 生成的不可变依据：事实 + 已确认代码（构造即校验）。

    事实与对应代码**必须成对出现/缺失**：

    - ``style_key``：必填。``style_key == "default"`` 表示默认 Style，其
      ``style_code`` 必须为 ``None``（Style 段从 SKU 省略）；非 default 的命名
      Style 必须有合法 ``style_code``。
    - ``color``/``color_code`` 与 ``size``/``size_code``：两者同为非 None 或同为
      None；只给其一 → ``InvalidArgumentError``。

    事实只随 basis/assignment 存储，**永不进入 SKU 字符串**——事实值不可能从完整
    SKU 字符串反推。代码一律严格校验、拒绝静默修正。本 DTO 只持不可变标量，构造
    后不保留任何调用方可变容器。
    """

    style_key: str
    color: str | None = None
    size: str | None = None
    style_code: str | None = None
    color_code: str | None = None
    size_code: str | None = None

    def __post_init__(self) -> None:
        style_key = _clean_required_token(self.style_key, field="style_key")
        object.__setattr__(self, "style_key", style_key)
        color = _normalize_optional_fact(self.color, field="color")
        object.__setattr__(self, "color", color)
        size = _normalize_optional_fact(self.size, field="size")
        object.__setattr__(self, "size", size)
        if style_key == DEFAULT_STYLE_KEY:
            if self.style_code is not None:
                raise _invalid(
                    "style_code",
                    "default_style_code",
                    "the default style must not carry a style_code",
                )
            object.__setattr__(self, "style_code", None)
        else:
            style_code = _normalize_feature_code(self.style_code, field="style_code")
            if style_code is None:
                raise _invalid(
                    "style_code",
                    "missing_code",
                    "a named style requires a confirmed style_code",
                )
            object.__setattr__(self, "style_code", style_code)
        color_code = _normalize_feature_code(self.color_code, field="color_code")
        object.__setattr__(self, "color_code", color_code)
        size_code = _normalize_feature_code(self.size_code, field="size_code")
        object.__setattr__(self, "size_code", size_code)
        if color is None and color_code is not None:
            raise _invalid(
                "color_code",
                "missing_fact",
                "a color_code requires the color fact to be present",
            )
        if color is not None and color_code is None:
            raise _invalid(
                "color_code",
                "missing_code",
                "the color fact requires a confirmed color_code",
            )
        if size is None and size_code is not None:
            raise _invalid(
                "size_code",
                "missing_fact",
                "a size_code requires the size fact to be present",
            )
        if size is not None and size_code is None:
            raise _invalid(
                "size_code",
                "missing_code",
                "the size fact requires a confirmed size_code",
            )


@dataclass(frozen=True, slots=True)
class SkuVariantRequest:
    """批量请求中一个活动 Variant 的分配输入（不可变；构造即校验）。

    ``variant_id``/``variant_key`` 为稳定身份 token（``variant_key`` 只在 Product
    内唯一）；``basis`` 必须为 ``SkuGenerationBasis``；``variant_legacy_key`` 为 bool
    标记（该 Variant 是否对应旧渠道/迁移键），缺省 ``False``，不保存旧键字符串。
    Variant 级唯一性由 ``SkuAllocationRequest`` 在批次层面校验。
    """

    variant_id: str
    variant_key: str
    basis: SkuGenerationBasis
    variant_legacy_key: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "variant_id", _clean_required_token(self.variant_id, field="variant_id"))
        object.__setattr__(self, "variant_key", _clean_required_token(self.variant_key, field="variant_key"))
        object.__setattr__(self, "basis", _require_basis(self.basis))
        object.__setattr__(
            self, "variant_legacy_key", _normalize_bool(self.variant_legacy_key, field="variant_legacy_key")
        )


def _normalize_variants(value: object, *, field: str) -> tuple[SkuVariantRequest, ...]:
    """接收任意 ``collections.abc.Sequence`` 并防御复制为 tuple。

    ``str``/``bytes``/``bytearray`` 虽也是 Sequence，但作为文本/字节序列不是
    variant 容器，显式拒绝（``reason=invalid_type``）。
    """
    if isinstance(value, (str, bytes, bytearray)):
        raise _invalid(field, "invalid_type", f"{field} must be a sequence of variant requests")
    if not isinstance(value, Sequence):
        raise _invalid(field, "invalid_type", f"{field} must be a sequence of variant requests")
    items = tuple(value)
    if not items:
        raise _invalid(field, "empty", f"{field} must not be empty")
    for item in items:
        if not isinstance(item, SkuVariantRequest):
            raise _invalid(field, "invalid_type", f"{field} must only contain SkuVariantRequest values")
    return items


@dataclass(frozen=True, slots=True)
class SkuAllocationRequest:
    """一次 Product 首次 Apply 的**全量活动 Variant** 批量分配请求（不可变）。

    请求即一个 batch：``product_id``/``product_key``/``product_type_key``/
    ``category_code`` 全部非空；``variants`` 非空且各 Variant 的 ``variant_id`` 与
    ``variant_key`` 各自唯一（``variant_key`` 只在 Product 内唯一，构造即校验）。
    ``product_legacy_key`` 为 bool 标记（缺省 ``False``），表示该 Product 是否来自
    旧系统迁移/持有旧渠道键。请求**不含** ``product_number``（首次 Apply 尚无编号）；
    分配后同一 Product 的全部结果共享同一 ``product_number``。

    ``variants`` 输入接受任意 ``collections.abc.Sequence``（拒绝 ``str``/``bytes``/
    ``bytearray`` 等文本/字节序列），构造时被**防御复制**为内部 tuple：调用方传入
    的可变序列在构造之后的变化不影响本请求。
    """

    product_id: str
    product_key: str
    product_type_key: str
    category_code: str
    variants: tuple[SkuVariantRequest, ...]
    product_legacy_key: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "product_id", _clean_required_token(self.product_id, field="product_id"))
        object.__setattr__(self, "product_key", _clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(
            self, "product_type_key", _clean_required_token(self.product_type_key, field="product_type_key")
        )
        object.__setattr__(
            self, "category_code", _normalize_category_code(self.category_code, field="category_code")
        )
        object.__setattr__(
            self, "product_legacy_key", _normalize_bool(self.product_legacy_key, field="product_legacy_key")
        )
        variants = _normalize_variants(self.variants, field="variants")
        seen_ids: set[str] = set()
        seen_keys: set[str] = set()
        for variant in variants:
            if variant.variant_id in seen_ids:
                raise _invalid("variants", "duplicate_variant_id", "variant_id values must be unique within a batch")
            seen_ids.add(variant.variant_id)
            if variant.variant_key in seen_keys:
                raise _invalid("variants", "duplicate_variant_key", "variant_key values must be unique within a batch")
            seen_keys.add(variant.variant_key)
        object.__setattr__(self, "variants", variants)


@dataclass(frozen=True, slots=True)
class SkuAssignment:
    """一条已分配的 Variant 内部 SKU 记录（不可变、只读；构造即校验）。

    保存 ``internal_sku``、稳定 Product/Variant 身份（``product_id``/``product_key``/
    ``product_type_key``/``variant_id``/``variant_key``）、``category_code`` 与
    ``product_number``（同一 Product 的全部 assignment 共享同一编号）、完整
    ``basis``、``product_legacy_key`` 与 ``variant_legacy_key``（bool 标记）以及
    **显式必填**的 ``assigned_at``（timezone-aware；构造器不调用 ``utc_now()``，
    不补默认值）。

    构造时强制校验：``internal_sku`` 必须等于
    ``build_internal_sku(category_code, product_number, basis)`` 的确定性结果，
    不匹配抛 ``InvalidArgumentError``（``reason=sku_mismatch``）——从结构上杜绝
    “SKU 与生成依据不一致”进入权威侧。
    """

    internal_sku: str
    product_id: str
    product_key: str
    product_type_key: str
    variant_id: str
    variant_key: str
    category_code: str
    product_number: int
    basis: SkuGenerationBasis
    product_legacy_key: bool
    variant_legacy_key: bool
    assigned_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "internal_sku", _clean_required_token(self.internal_sku, field="internal_sku"))
        object.__setattr__(self, "product_id", _clean_required_token(self.product_id, field="product_id"))
        object.__setattr__(self, "product_key", _clean_required_token(self.product_key, field="product_key"))
        object.__setattr__(
            self, "product_type_key", _clean_required_token(self.product_type_key, field="product_type_key")
        )
        object.__setattr__(self, "variant_id", _clean_required_token(self.variant_id, field="variant_id"))
        object.__setattr__(self, "variant_key", _clean_required_token(self.variant_key, field="variant_key"))
        category = _normalize_category_code(self.category_code, field="category_code")
        object.__setattr__(self, "category_code", category)
        number = _normalize_product_number(self.product_number, field="product_number")
        object.__setattr__(self, "product_number", number)
        object.__setattr__(self, "basis", _require_basis(self.basis))
        object.__setattr__(
            self, "product_legacy_key", _normalize_bool(self.product_legacy_key, field="product_legacy_key")
        )
        object.__setattr__(
            self, "variant_legacy_key", _normalize_bool(self.variant_legacy_key, field="variant_legacy_key")
        )
        assigned_at = _normalize_assigned_at(self.assigned_at, field="assigned_at")
        object.__setattr__(self, "assigned_at", assigned_at)
        expected = build_internal_sku(category, number, self.basis)
        if self.internal_sku != expected:
            raise _invalid(
                "internal_sku",
                "sku_mismatch",
                "internal_sku does not match the deterministic result of category_code/product_number/basis",
            )


def _normalize_assignments(value: object) -> tuple[SkuAssignment, ...]:
    """接收任意 ``collections.abc.Sequence`` 并防御复制为 tuple。

    ``str``/``bytes``/``bytearray`` 虽也是 Sequence，但作为文本/字节序列不是
    assignment 容器，显式拒绝（``reason=invalid_type``）。
    """
    if isinstance(value, (str, bytes, bytearray)):
        raise _invalid("assignments", "invalid_type", "assignments must be a sequence of assignments")
    if not isinstance(value, Sequence):
        raise _invalid("assignments", "invalid_type", "assignments must be a sequence of assignments")
    items = tuple(value)
    if not items:
        raise _invalid("assignments", "empty", "assignments must not be empty")
    for item in items:
        if not isinstance(item, SkuAssignment):
            raise _invalid("assignments", "invalid_type", "assignments must only contain SkuAssignment values")
    return items


@dataclass(frozen=True, slots=True)
class SkuAllocationResult:
    """一次批量首次分配的结果（不可变；构造即校验不变量）。

    保存 Product 级事实（``product_id``/``product_key``/``product_type_key``/
    ``category_code``/``product_number``/``product_legacy_key``）并**交叉校验**：
    每个 assignment 的这些字段必须与结果完全一致（否则分别抛
    ``product_mismatch``/``product_type_mismatch``/``category_mismatch``/
    ``product_number_mismatch``/``legacy_mismatch``）；同一 Product 的**全部
    assignment 共享同一 ``product_number``** 且 ``assigned_at`` **必须完全相同**
    （否则抛 ``assigned_at_mismatch``）；各 assignment 的 ``variant_id``/
    ``variant_key`` 仍须唯一。``assignments`` 输入接受任意
    ``collections.abc.Sequence``（拒绝 ``str``/``bytes``/``bytearray`` 等文本/字节
    序列），构造时被**防御复制**为内部 tuple。
    """

    product_id: str
    product_key: str
    product_type_key: str
    category_code: str
    product_number: int
    product_legacy_key: bool
    assignments: tuple[SkuAssignment, ...]
    # 只读累计分配投影允许历史批次拥有不同 assigned_at；首次 allocate_batch
    # 保持默认 False，继续强制一个 batch 的 assignment 共享时间。
    _allow_mixed_assigned_at: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if type(self._allow_mixed_assigned_at) is not bool:
            raise _invalid("assignments", "invalid_type", "cumulative allocation marker must be boolean")
        product_id = _clean_required_token(self.product_id, field="product_id")
        object.__setattr__(self, "product_id", product_id)
        product_key = _clean_required_token(self.product_key, field="product_key")
        object.__setattr__(self, "product_key", product_key)
        product_type_key = _clean_required_token(self.product_type_key, field="product_type_key")
        object.__setattr__(self, "product_type_key", product_type_key)
        category_code = _normalize_category_code(self.category_code, field="category_code")
        object.__setattr__(self, "category_code", category_code)
        number = _normalize_product_number(self.product_number, field="product_number")
        object.__setattr__(self, "product_number", number)
        product_legacy_key = _normalize_bool(self.product_legacy_key, field="product_legacy_key")
        object.__setattr__(self, "product_legacy_key", product_legacy_key)
        assignments = _normalize_assignments(self.assignments)
        batch_assigned_at = assignments[0].assigned_at
        seen_ids: set[str] = set()
        seen_keys: set[str] = set()
        for assignment in assignments:
            if assignment.product_id != product_id or assignment.product_key != product_key:
                raise _invalid(
                    "assignments",
                    "product_mismatch",
                    "every assignment must belong to the allocation's product identity",
                )
            if assignment.product_type_key != product_type_key:
                raise _invalid(
                    "assignments",
                    "product_type_mismatch",
                    "every assignment must share the allocation's product_type_key",
                )
            if assignment.category_code != category_code:
                raise _invalid(
                    "assignments",
                    "category_mismatch",
                    "every assignment must share the allocation's category_code",
                )
            if assignment.product_number != number:
                raise _invalid(
                    "assignments",
                    "product_number_mismatch",
                    "all assignments of one product must share the same product_number",
                )
            if assignment.product_legacy_key != product_legacy_key:
                raise _invalid(
                    "assignments",
                    "legacy_mismatch",
                    "every assignment must share the allocation's product_legacy_key",
                )
            if not self._allow_mixed_assigned_at and assignment.assigned_at != batch_assigned_at:
                raise _invalid(
                    "assignments",
                    "assigned_at_mismatch",
                    "all assignments of one batch must share the exact same assigned_at",
                )
            if assignment.variant_id in seen_ids:
                raise _invalid("assignments", "duplicate_variant_id", "variant_id values must be unique in a result")
            seen_ids.add(assignment.variant_id)
            if assignment.variant_key in seen_keys:
                raise _invalid("assignments", "duplicate_variant_key", "variant_key values must be unique in a result")
            seen_keys.add(assignment.variant_key)
        object.__setattr__(self, "assignments", assignments)


@runtime_checkable
class SkuRegistryPort(Protocol):
    """语义 SKU Registry 的只读 + 分配 Port（无 update/delete/reuse/parse）。

    方法面**只**包含：``allocate_batch``、``get_by_internal_sku``、
    ``get_by_variant(product_key, variant_key)``、``get_product_allocation``。
    **不暴露** update/delete/reuse/parse；对 SKU 的读取一律按**不透明
    internal_sku** 精确查找，不做任何解析。``variant_key`` 只在 Product 内唯一，
    因此按 Variant 读取必须同时给出 ``product_key`` 与 ``variant_key``。

    错误约定（实现抛出；码见 ``contracts.errors``，不新增全局 ErrorCode）：

    - 请求/参数非法 → ``InvalidArgumentError``（details 只含固定 ``field``/``reason``）。
    - 与既有分配冲突：产品已分配、variant_key 或 internal_sku 已存在 → ``ConflictError``。
    - 维护只读门禁 / 生命周期状态不允许写入 → ``InvalidStateError``。

    ``allocate_batch`` 的**原子性**（要么整批分配成功、要么无任何变化）与唯一性约束
    由后续 SQLite 基础设施实现承担；本 Port 只冻结语义。实现必须同时遵守
    MAINTENANCE_READ_ONLY 门禁（写被禁用时抛 ``InvalidStateError``），且对同一
    Product 只允许一次“首次 Apply”全量分配。
    """

    def allocate_batch(self, request: SkuAllocationRequest) -> SkuAllocationResult:
        """为一个 Product 的首次 Apply 批量分配全部活动 Variant（一个 batch）。

        校验由请求 DTO 构造完成：``product_id``/``product_key``/``product_type_key``/
        ``category_code`` 非空，``variants`` 非空且 variant_id/variant_key 唯一。
        实现分配同一 ``product_number``（正整数、最少 4 位、自然扩位匹配
        ``[0-9]{4,}``）给该 Product 的全部 Variant，逐 Variant 构造
        ``SkuAssignment``（internal_sku 为 ``category_code``/``product_number``/basis
        的确定性结果，带连字符 ``category-number-feature`` 格式）并返回共享该编号
        与同一 ``assigned_at`` 的 ``SkuAllocationResult``。

        首次 Apply 语义：产品已存在任意 assignment（重复分配）、或 variant_key /
        internal_sku 与既有分配冲突 → ``ConflictError``；写入处于维护只读/禁止写入
        状态 → ``InvalidStateError``。原子性（整批成功或零变化）由后续 SQLite 实现
        承担并保证幂等冲突拒绝，本纯合同层不提供任何存储实现。
        """
        ...

    def get_by_internal_sku(self, internal_sku: str) -> SkuAssignment | None:
        """按不透明 internal_sku 精确取回已分配记录；不存在返回 None。

        读取侧把 internal_sku 当**不透明键**使用：本 Port 不解析 SKU、不从 SKU
        字符串反推结构或事实。实现应拒绝明显非法的键形态（如含空白/控制字符，抛
        ``InvalidArgumentError``）。
        """
        ...

    def get_by_variant(self, product_key: str, variant_key: str) -> SkuAssignment | None:
        """按 ``product_key`` + ``variant_key`` 取回已分配记录；不存在返回 None。

        ``variant_key`` 只在 Product 内唯一，因此读取必须同时给出 Product 身份；
        非法键形态抛 ``InvalidArgumentError``。
        """
        ...

    def get_product_allocation(self, product_key: str) -> SkuAllocationResult | None:
        """取回某 Product 的整批分配（全部 assignment 共享同一 product_number）。

        该 Product 尚未分配（从未发生首次 Apply）时返回 None。命名注记：本方法即
        产品级“列出该 Product 的分配”读取，个别并行/后续文档中亦称
        ``list_for_product``；本合同只冻结 ``get_product_allocation`` 一个方法名，
        语义为返回与 ``allocate_batch`` 相同的整批结果形状。非法键形态抛
        ``InvalidArgumentError``。
        """
        ...
