"""core.v2 旧内核兼容 Adapter（S2-01C1）。

以 Protocol + 显式依赖注入 Adapter 承接旧 normalize/title/detail/catalog
四项**纯内存**能力，作为 V2 领域与旧实现之间的安全信封；V2 Product Domain
不直接 import 旧模块（core.normalize/title_engine/detail_plan/
catalog_model/catalog_structure/runtime 等），本模块只依赖标准库与
``core.v2.errors``。

合同要点（S2-01C1）：

- ``LegacyCorePort`` 为 runtime-checkable Protocol，声明四个能力；
  ``LegacyCoreAdapter`` 由 Composition **显式注入四个 callable**（构造必须
  提供，无默认实例/自动发现/路径配置；import 时**不读取**字典/文件/环境）。
- 输入只接受 JSON 安全的脱敏内存数据：根必须是 Mapping（string keys），值
  可以是 JSON 安全标量/Mapping/Sequence。调用旧能力前先做**有限边界**的
  校验式深拷贝：深度不超过 ``MAX_JSON_DEPTH``、节点数不超过
  ``MAX_JSON_NODES``（根节点计入），不做无界 deepcopy；旧 callable 原地
  修改输入不得污染调用者数据。
- 旧能力返回值先做同样的有界 JSON 安全拷贝与**最小固定形状**校验
  （normalize/detail/catalog 必须为 Mapping，title 必须为非空字符串），
  再深拷贝返回，与旧实现内部可变对象完全脱钩。
- 返回 Mapping 会递归执行渠道/运营/SKU 字段隔离：字段 key 按 ``_``/``-``/``.``
  切词后命中受控原子词（price/cost/stock/inventory/publish/account/platform/
  channel/listing/sku 及其复数）或受控复合词（category_id/internal_sku/
  seller_sku；复合词末段允许规范单复数，如 category_ids）即 fail-closed 抛错，
  **不静默丢弃**；只匹配字段 key，不检查正文文本内容。
- 旧 callable 抛出的任何 Exception 统一包装为安全 ``InvalidStateError``：
  ``details`` 只含固定受控 ``capability``/``reason``，不回显异常 repr、输入
  正文、路径或任意用户 key；``raise ... from None`` 不保留 cause 链。每次
  公开方法调用**恰好一次**调用对应注入 callable，失败不自动重试。
- 输入/输出的有界拷贝期间，自定义 Mapping/Sequence 遍历可能抛出任意异常
  （含 ``RecursionError``），同样按对应固定 reason 包装为安全错误，不回显
  异常正文。
- Adapter 不生成/拆解/推断/修改 ``internal_sku``，不写 Product/Revision/
  store，不调用渠道 API；title 只表示未按渠道裁剪的完整标题，不暴露
  ``trim_title_for_channel``；normalize 输出只作建议/兼容结果，不直接构造
  正式 FieldValue。
- 本模块不实现 Product Type Validator、Repository、SKU、迁移、AI、
  Web/API、文件读取或旧 Runtime 默认绑定；并发调用无共享可变状态。

错误码与固定 reason（受控词表，非用户数据）：

- 输入根不是 Mapping / 输入违反 JSON 安全或有界限制 →
  ``InvalidArgumentError``，reason ``input_root_not_mapping`` /
  ``input_not_json_safe_or_unbounded``。
- 旧 callable 抛异常 → ``InvalidStateError``，reason ``legacy_callable_failed``。
- 返回值不是 JSON 安全/超界 → reason ``result_not_json_safe_or_unbounded``。
- 返回值形状不合规 → reason ``malformed_result``。
- 返回 Mapping 命中渠道/运营/SKU 字段 → reason ``channel_field_leak``。
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from typing import Any, Final, Protocol, runtime_checkable

from .errors import InvalidArgumentError, InvalidStateError

#: JSON 安全输入/输出的确定性边界（深度与节点规模；根节点计入节点数）。
MAX_JSON_DEPTH: Final[int] = 32
MAX_JSON_NODES: Final[int] = 5_000

#: 四个能力的固定名称（受控词表；同时用于 details["capability"]）。
CAP_NORMALIZE_FACTS: Final[str] = "normalize_facts"
CAP_BUILD_FULL_TITLE: Final[str] = "build_full_title"
CAP_BUILD_DETAIL_PLAN: Final[str] = "build_detail_plan"
CAP_VALIDATE_CATALOG: Final[str] = "validate_catalog"

#: 固定 reason 受控词表（details["reason"]）。
REASON_INPUT_NOT_MAPPING: Final[str] = "input_root_not_mapping"
REASON_INPUT_UNSAFE: Final[str] = "input_not_json_safe_or_unbounded"
REASON_CALLABLE_FAILED: Final[str] = "legacy_callable_failed"
REASON_RESULT_UNSAFE: Final[str] = "result_not_json_safe_or_unbounded"
REASON_RESULT_MALFORMED: Final[str] = "malformed_result"
REASON_CHANNEL_FIELD_LEAK: Final[str] = "channel_field_leak"

#: 固定公开 message（不含任何用户输入/输出内容）。
_MSG_INPUT_ROOT: Final[str] = \
    "adapter input must be a mapping with string keys"
_MSG_INPUT_UNSAFE: Final[str] = \
    "adapter input is not JSON-safe or exceeds bounded limits"
_MSG_CALLABLE_FAILED: Final[str] = "legacy capability callable failed"
_MSG_RESULT_UNSAFE: Final[str] = \
    "legacy capability returned a result that is not JSON-safe or exceeds " \
    "bounded limits"
_MSG_RESULT_MALFORMED: Final[str] = \
    "legacy capability returned a malformed result"
_MSG_CHANNEL_FIELD_LEAK: Final[str] = \
    "legacy capability returned a result containing channel/operations/SKU " \
    "fields; result rejected (fail-closed)"

#: 渠道/运营/SKU 字段隔离词族：key 词段命中受控原子词或连续命中受控复合词即拒绝。
_FORBIDDEN_ATOMS: Final[frozenset[str]] = frozenset({
    "account",
    "channel",
    "cost",
    "inventory",
    "listing",
    "platform",
    "price",
    "publish",
    "sku",
    "stock",
})
#: 受控复合词：词段序列须连续命中（如 category_id / internal_sku / seller_sku；
#: 末段允许规范单复数，如 category_ids 命中 ("category", "id")）。
_FORBIDDEN_COMPOSITES: Final[tuple[tuple[str, ...], ...]] = (
    ("category", "id"),
    ("internal", "sku"),
    ("seller", "sku"),
)

_CapabilityCallable = Callable[[Mapping[str, object]], object]


@runtime_checkable
class LegacyCorePort(Protocol):
    """旧内核四项纯内存能力的端口合同。

    组合方把旧实现（normalize/title/detail/catalog）以**无副作用、无渠道
    依赖**的脱敏内存能力接入本端口；实现方不得在此处直接依赖旧模块。
    """

    def normalize_facts(
        self, facts: Mapping[str, object]
    ) -> Mapping[str, object]:
        """把脱敏原始事实规整为规范化建议结果（Mapping）。"""
        ...

    def build_full_title(self, facts: Mapping[str, object]) -> str:
        """基于事实生成未按渠道裁剪的完整标题（str）。"""
        ...

    def build_detail_plan(
        self, facts: Mapping[str, object]
    ) -> Mapping[str, object]:
        """基于事实生成详情页文本方案报告（Mapping）。"""
        ...

    def validate_catalog(
        self, catalog: Mapping[str, object]
    ) -> Mapping[str, object]:
        """对内存中的目录结构做校验并返回报告（Mapping）。"""
        ...


class _UnsafePayload(Exception):
    """内部哨兵：JSON 安全/有界校验失败。"""


def _bounded_json_copy(root: Any) -> Any:
    """校验式深拷贝：只接受 JSON 安全且有界的数据，否则抛 ``_UnsafePayload``。

    Mapping → dict（key 必须是 str）；Sequence（list/tuple）→ list；标量只
    允许 None/bool/int/有限 float/str。深度与节点数分别受
    ``MAX_JSON_DEPTH``/``MAX_JSON_NODES`` 限制，先于任意无界复制生效。
    """
    budget = MAX_JSON_NODES

    def copy_value(value: Any, *, depth: int) -> Any:
        nonlocal budget
        if budget <= 0:
            raise _UnsafePayload()
        budget -= 1
        if depth > MAX_JSON_DEPTH:
            raise _UnsafePayload()
        if value is None or isinstance(value, (bool, int, str)):
            return value
        if isinstance(value, float):
            if not math.isfinite(value):
                raise _UnsafePayload()
            return value
        if isinstance(value, Mapping):
            result: dict[str, Any] = {}
            for key, item in value.items():
                if not isinstance(key, str):
                    raise _UnsafePayload()
                result[key] = copy_value(item, depth=depth + 1)
            return result
        if isinstance(value, (list, tuple)):
            return [copy_value(item, depth=depth + 1) for item in value]
        raise _UnsafePayload()

    return copy_value(root, depth=0)


def _segment_matches(segment: str, token: str) -> bool:
    """词段是否命中受控 token（含规范复数：id → ids）。"""
    return segment == token or (
        segment.endswith("s") and segment[:-1] == token
    )


def _key_is_forbidden(key: str) -> bool:
    """判断字段 key 是否命中渠道/运营/SKU 受控词（大小写不敏感）。

    规则：key 按 ``_``/``-``/``.`` 切分为词段后，任一词段命中受控原子词
    （或其复数形式），或词段序列连续命中受控复合词，即视为命中；复合词
    末段允许规范单复数（如 ``category_ids`` 命中 ("category", "id")）。
    这同时覆盖精确词（``price``）、受控前缀（``price_clp``）与词内受控段
    （``seller_account_id``）。
    """
    segments = key.casefold().replace("-", "_").replace(".", "_").split("_")
    segments = [segment for segment in segments if segment]
    for segment in segments:
        if segment in _FORBIDDEN_ATOMS:
            return True
        if segment.endswith("s") and segment[:-1] in _FORBIDDEN_ATOMS:
            return True
    for composite in _FORBIDDEN_COMPOSITES:
        length = len(composite)
        for index in range(len(segments) - length + 1):
            window = segments[index:index + length]
            if window[: length - 1] != list(composite[: length - 1]):
                continue
            if _segment_matches(window[length - 1], composite[length - 1]):
                return True
    return False


def _reject_forbidden_fields(value: Any, capability: str) -> None:
    """递归检查已知结构中的渠道/运营/SKU 字段；命中即 fail-closed。"""
    if isinstance(value, dict):
        for key in value:
            if _key_is_forbidden(key):
                raise InvalidStateError(
                    _MSG_CHANNEL_FIELD_LEAK,
                    details={
                        "capability": capability,
                        "reason": REASON_CHANNEL_FIELD_LEAK,
                    },
                ) from None
        for item in value.values():
            _reject_forbidden_fields(item, capability)
    elif isinstance(value, list):
        for item in value:
            _reject_forbidden_fields(item, capability)


def _prepare_input(capability: str, value: Any) -> Any:
    """校验输入根必须是 Mapping 并做有界 JSON 安全拷贝。

    拷贝期间自定义 Mapping/Sequence 的遍历可能抛出任意异常（含
    RecursionError），统一包装为固定安全 InvalidArgumentError。
    """
    if not isinstance(value, Mapping):
        raise InvalidArgumentError(
            _MSG_INPUT_ROOT,
            details={
                "capability": capability,
                "reason": REASON_INPUT_NOT_MAPPING,
            },
        ) from None
    try:
        return _bounded_json_copy(value)
    except Exception:
        # 含内部 _UnsafePayload 哨兵与任意容器遍历异常/RecursionError。
        raise InvalidArgumentError(
            _MSG_INPUT_UNSAFE,
            details={
                "capability": capability,
                "reason": REASON_INPUT_UNSAFE,
            },
        ) from None


def _invoke_legacy(
    capability: str, impl: _CapabilityCallable, payload: Any
) -> Any:
    """调用旧能力并把任意 Exception 包装为安全 DomainError（无 cause 链）。"""
    try:
        return impl(payload)
    except Exception:
        raise InvalidStateError(
            _MSG_CALLABLE_FAILED,
            details={
                "capability": capability,
                "reason": REASON_CALLABLE_FAILED,
            },
        ) from None


def _finalize_result(
    capability: str, raw: Any, *, expect_mapping: bool
) -> Any:
    """校验旧返回值：有界 JSON 安全拷贝 + 最小固定形状 + 字段隔离。

    拷贝期间自定义 Mapping/Sequence 的遍历可能抛出任意异常（含
    RecursionError），统一包装为固定安全 InvalidStateError。
    """
    try:
        copied = _bounded_json_copy(raw)
    except Exception:
        # 含内部 _UnsafePayload 哨兵与任意容器遍历异常/RecursionError。
        raise InvalidStateError(
            _MSG_RESULT_UNSAFE,
            details={
                "capability": capability,
                "reason": REASON_RESULT_UNSAFE,
            },
        ) from None
    if expect_mapping:
        if not isinstance(copied, dict):
            raise InvalidStateError(
                _MSG_RESULT_MALFORMED,
                details={
                    "capability": capability,
                    "reason": REASON_RESULT_MALFORMED,
                },
            ) from None
        _reject_forbidden_fields(copied, capability)
        return copied
    if not isinstance(copied, str) or not copied.strip():
        raise InvalidStateError(
            _MSG_RESULT_MALFORMED,
            details={
                "capability": capability,
                "reason": REASON_RESULT_MALFORMED,
            },
        ) from None
    return copied


def _require_callable(parameter: str, value: Any) -> _CapabilityCallable:
    if not callable(value):
        raise InvalidArgumentError(
            f"adapter requires callable '{parameter}'",
            details={"parameter": parameter, "reason": "not_callable"},
        ) from None
    return value  # type: ignore[return-value]


class LegacyCoreAdapter:
    """旧内核能力的安全信封 Adapter。

    由 Composition 显式注入四个纯内存 callable（见 ``__init__``）；本类不
    提供默认实现、不自动发现、不读取任何字典/文件/环境。所有方法只接受
    JSON 安全的有界内存 Mapping，并执行输入/输出拷贝、形状校验、异常包装
    与渠道/运营/SKU 字段隔离。实例只含注入 callable，构造后不可变
    （``__setattr__`` 拒绝后续赋值与新增属性），方法调用不共享可变状态，
    可安全并发使用。
    """

    __slots__ = (
        "_frozen",
        "_normalize_impl",
        "_title_impl",
        "_detail_impl",
        "_catalog_impl",
    )

    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(self, "_frozen", False):
            raise AttributeError(
                "LegacyCoreAdapter is immutable after construction"
            )
        object.__setattr__(self, name, value)

    def __init__(
        self,
        *,
        normalize_facts: _CapabilityCallable,
        build_full_title: _CapabilityCallable,
        build_detail_plan: _CapabilityCallable,
        validate_catalog: _CapabilityCallable,
    ) -> None:
        object.__setattr__(
            self,
            "_normalize_impl",
            _require_callable("normalize_facts", normalize_facts),
        )
        object.__setattr__(
            self,
            "_title_impl",
            _require_callable("build_full_title", build_full_title),
        )
        object.__setattr__(
            self,
            "_detail_impl",
            _require_callable("build_detail_plan", build_detail_plan),
        )
        object.__setattr__(
            self,
            "_catalog_impl",
            _require_callable("validate_catalog", validate_catalog),
        )
        object.__setattr__(self, "_frozen", True)

    def normalize_facts(
        self, facts: Mapping[str, object]
    ) -> Mapping[str, object]:
        """把脱敏事实规整为规范化建议结果（仅建议，不构造正式 FieldValue）。"""
        payload = _prepare_input(CAP_NORMALIZE_FACTS, facts)
        raw = _invoke_legacy(CAP_NORMALIZE_FACTS, self._normalize_impl, payload)
        result = _finalize_result(
            CAP_NORMALIZE_FACTS, raw, expect_mapping=True
        )
        return result  # type: ignore[return-value]

    def build_full_title(self, facts: Mapping[str, object]) -> str:
        """生成未按渠道裁剪的完整标题候选（不提供 trim 入口）。"""
        payload = _prepare_input(CAP_BUILD_FULL_TITLE, facts)
        raw = _invoke_legacy(CAP_BUILD_FULL_TITLE, self._title_impl, payload)
        result = _finalize_result(
            CAP_BUILD_FULL_TITLE, raw, expect_mapping=False
        )
        return result  # type: ignore[return-value]

    def build_detail_plan(
        self, facts: Mapping[str, object]
    ) -> Mapping[str, object]:
        """生成详情页文本方案报告（只作临时候选/报告，不写 Product）。"""
        payload = _prepare_input(CAP_BUILD_DETAIL_PLAN, facts)
        raw = _invoke_legacy(CAP_BUILD_DETAIL_PLAN, self._detail_impl, payload)
        result = _finalize_result(
            CAP_BUILD_DETAIL_PLAN, raw, expect_mapping=True
        )
        return result  # type: ignore[return-value]

    def validate_catalog(
        self, catalog: Mapping[str, object]
    ) -> Mapping[str, object]:
        """校验内存目录结构并返回报告（只读，不修改目录）。"""
        payload = _prepare_input(CAP_VALIDATE_CATALOG, catalog)
        raw = _invoke_legacy(CAP_VALIDATE_CATALOG, self._catalog_impl, payload)
        result = _finalize_result(
            CAP_VALIDATE_CATALOG, raw, expect_mapping=True
        )
        return result  # type: ignore[return-value]
