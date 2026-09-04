"""core.product_types 不可变 ProductTypeRegistry（S2-01B2）。

合同要点（依据任务合同与 V2 设计 8.1/8.4）：

- 构造后不可变：索引为只读映射；不提供任何修改/注册入口。构造时对每个
  定义重复执行 fail-closed 校验（``self_check``）并检查跨定义冲突。
- 按 ``(product_type_key, adapter_version)`` 精确 ``get``/``require``；
  未知类型/版本 fail-closed（``require`` 抛 ``InvalidArgumentError``），
  **不自动回退 latest、不选择 current、不静默升级历史 Revision**。
- 拒绝注册：同一精确版本重复；同一类型跨版本 ``sku_category_code`` 漂移；
  不同产品类型共用同一 ``sku_category_code``（SKU 前缀全局唯一）。
- 只接受精确 ``ProductTypeDefinition`` 对象（精确类型检查；拒绝可携带可变
  状态或覆写 ``self_check`` 的子类）；把 definitions 固化为 tuple 时，迭代
  异常包装为安全 ``InvalidArgumentError``（固定 ``invalid_iterable`` reason，
  不回显异常正文）。
- 可显式列出某 ``product_type_key`` 的版本并按**确定性版本键**排序；B2
  不解释 semver、不比较版本大小；文件发现、激活策略与兼容性迁移留给后续
  Composition/Application。
- 本模块不读取目录/环境/SQLite/网络；不使用文件发现。

示例：

    from core.product_types import ProductTypeRegistry

    registry = ProductTypeRegistry((calzas_v1, calzas_v2, lamina))
    calzas = registry.require("calzas_deportivas", "1.0.0")
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from core.v2.errors import (
    ConflictError,
    DomainError,
    InvalidArgumentError,
)

from .definition import ProductTypeDefinition

#: 语义原因常量（稳定；Registry 公开错误不回显任意键/值正文）。
_REASON_DUPLICATE_REGISTRATION: Final[str] = "duplicate_registration"
_REASON_CODE_DRIFT: Final[str] = "sku_code_drift_across_versions"
_REASON_CODE_CONFLICT: Final[str] = "sku_code_conflict_across_types"
_REASON_NOT_REGISTERED: Final[str] = "not_registered"
_REASON_INVALID_ITERABLE: Final[str] = "invalid_iterable"


@dataclass(frozen=True, slots=True, eq=False)
class ProductTypeRegistry:
    """不可变 Product Type Registry（(product_type_key, adapter_version) 索引）。"""

    _index: MappingProxyType[tuple[str, str], ProductTypeDefinition]
    _type_keys: tuple[str, ...]
    _versions: MappingProxyType[str, tuple[str, ...]]

    def __init__(self, definitions: object) -> None:
        if isinstance(definitions, (str, bytes)) or not hasattr(definitions,
                                                               "__iter__"):
            raise InvalidArgumentError(
                "registry definitions must be an iterable of "
                "ProductTypeDefinition",
                field="", details={"reason": "invalid_type"})
        try:
            items = tuple(definitions)
        except DomainError:
            raise  # 领域异常原样上抛，不做二次包装
        except Exception:
            # 迭代器异常不得原样泄露：固定 message/reason，不回显异常正文。
            raise InvalidArgumentError(
                "registry definitions could not be read", field="",
                details={"reason": _REASON_INVALID_ITERABLE}) from None
        for index, item in enumerate(items):
            # 精确类型检查：拒绝可携带可变状态或覆写 self_check 的子类。
            if type(item) is not ProductTypeDefinition:
                raise InvalidArgumentError(
                    "registry accepts only ProductTypeDefinition objects",
                    field=f"definitions[{index}]",
                    details={"reason": "invalid_type"})
        # 防御性重复校验：定义构造期已保证合法，此处幂等。
        for item in items:
            item.self_check()

        exact: dict[tuple[str, str], ProductTypeDefinition] = {}
        code_by_type: dict[str, str] = {}
        seen_keys: dict[str, int] = {}
        versions: dict[str, set[str]] = {}
        for definition in items:
            key = definition.product_type_key
            version = definition.adapter_version
            code = definition.sku_category_code
            exact_key = (key, version)
            if exact_key in exact:
                raise ConflictError(
                    "a product type version can only be registered once",
                    field="", details={"reason":
                                       _REASON_DUPLICATE_REGISTRATION})
            exact[exact_key] = definition
            if key in seen_keys:
                previous_code = code_by_type[key]
                if previous_code != code:
                    raise ConflictError(
                        "sku category code must stay stable across versions "
                        "of a product type",
                        field="", details={"reason": _REASON_CODE_DRIFT})
            else:
                seen_keys[key] = 1
                code_by_type[key] = code
            for other_key, other_code in code_by_type.items():
                if other_key != key and other_code == code:
                    raise ConflictError(
                        "sku category code must be unique across product "
                        "types",
                        field="", details={"reason":
                                           _REASON_CODE_CONFLICT})
            versions.setdefault(key, set()).add(version)

        index_proxy = MappingProxyType(exact)
        version_proxy = MappingProxyType({
            key: tuple(sorted(members))
            for key, members in versions.items()})
        object.__setattr__(self, "_index", index_proxy)
        object.__setattr__(self, "_type_keys", tuple(sorted(versions)))
        object.__setattr__(self, "_versions", version_proxy)

    # -- 精确查找（fail-closed） -----------------------------------------

    def get(self, product_type_key: str,
            adapter_version: str) -> ProductTypeDefinition | None:
        """精确查找；未知组合返回 None（不回退其它版本）。"""
        if not isinstance(product_type_key, str) or not isinstance(
                adapter_version, str):
            raise InvalidArgumentError(
                "product type key and adapter version must be strings",
                field="", details={"reason": "invalid_type"})
        return self._index.get((product_type_key, adapter_version))

    def require(self, product_type_key: str,
                adapter_version: str) -> ProductTypeDefinition:
        """精确查找；未知组合抛 InvalidArgumentError（fail-closed）。"""
        definition = self.get(product_type_key, adapter_version)
        if definition is None:
            raise InvalidArgumentError(
                "product type version is not registered",
                field="", details={"reason": _REASON_NOT_REGISTERED})
        return definition

    def versions(self, product_type_key: str) -> tuple[str, ...]:
        """某 product_type_key 的版本列表（按确定性版本键排序）。

        B2 不解释 semver：排序是确定性的字符串键序；未知 key 返回空元组。
        """
        if not isinstance(product_type_key, str):
            raise InvalidArgumentError(
                "product type key must be a string",
                field="", details={"reason": "invalid_type"})
        return self._versions.get(product_type_key, ())

    def type_keys(self) -> tuple[str, ...]:
        """已注册 product_type_key 列表（确定性排序）。"""
        return self._type_keys
