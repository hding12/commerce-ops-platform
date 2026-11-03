"""Mercado V2 Adapter 的纯合同面（镜像 S6-01 冻结 ``channel/adapter.py`` DTO）。

背景与边界（本模块 docstring 即契约）：

- S6-01 在 ``commerce_ops`` 冻结了窄 ChannelAdapter Port 与其**结果 DTO**
  （``AccountCheckResult``/``CategoryCandidate``/``CategorySearchResult``/
  ``CategoryAttribute``/``AttributeSchemaResult``/``PreflightItemResult``/
  ``PreflightResult``/``ListingPublishResult``/``ListingUpdateResult``/
  ``ListingStatusResult``）。mercado-ops 是独立包（测试 venv 不安装
  ``commerce_ops``），故本包**镜像**这些结果 DTO（同名同字段同校验语义，
  只用 Python 标准库），供 Adapter 构造输出；commerce-ops 侧接入时按冻结
  合同的公开字段/``to_public()`` 结构映射，不改动 S6-01 合同本身。
- **输入**（``ChannelAccount``/``ChannelListing``/``ListingPlan``/
  ``FrozenPayload``）由 commerce-ops 构造后传入。本包以 **Protocol 读面**
  （``ChannelAccountView``/``ChannelListingView``/``ListingPlanView``/…
  及 ``FrozenPayloadView``）声明 Adapter 实际读取的字段（与 S6-01 字段名
  逐一对应）；Adapter 只按这些字段名做结构访问，不 instanceof、不修改输入。
- Adapter **不决定**组合方式、售价、库存或是否发布；输入输出均为纯 DTO。

数值/文本纪律（与 S6-01 一致）：身份 token 非空无空白无控制字符；自由文本允许
空格换行；时间必须 tz-aware；标量映射值只允许 str/int/bool。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
import re
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

from ._clean import (
    InvalidArgumentError,
    clean_identity_token,
    clean_optional_free_text,
    clean_required_free_text,
    ensure_aware_datetime,
    invalid,
    normalize_scalar_mapping,
    utc_now,
)


def _invalid(field: str, reason: str, message: str) -> InvalidArgumentError:
    return invalid(field, reason, message)


# ---------------------------------------------------------------------------
# 轻量账号检查结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AccountCheckResult:
    """渠道侧账号轻量检查结果（不可变；不回显凭证）。"""

    ok: bool
    authorized: bool = True
    credential_expires_at: datetime | None = None
    message: str | None = None
    publishing_model: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ok, bool) or not isinstance(self.authorized, bool):
            raise _invalid("ok", "not_a_bool", "ok and authorized must be bool")
        expires_at = (
            ensure_aware_datetime(self.credential_expires_at, field="credential_expires_at")
            if self.credential_expires_at is not None
            else None
        )
        message = clean_optional_free_text(self.message, field="message", max_length=500)
        if self.publishing_model not in (None, "legacy", "user_product"):
            raise _invalid("publishing_model", "invalid_value", "publishing_model is invalid")
        object.__setattr__(self, "ok", self.ok)
        object.__setattr__(self, "authorized", self.authorized)
        object.__setattr__(self, "credential_expires_at", expires_at)
        object.__setattr__(self, "message", message)
        object.__setattr__(self, "publishing_model", self.publishing_model)

    def to_public(self) -> dict[str, Any]:
        result = {
            "ok": self.ok,
            "authorized": self.authorized,
            "credential_expires_at": (
                self.credential_expires_at.isoformat()
                if self.credential_expires_at
                else None
            ),
            "message": self.message,
            "publishing_model": self.publishing_model,
        }
        return result


# ---------------------------------------------------------------------------
# 类目 / 属性实时查询结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class CategoryCandidate:
    """一个官方类目候选（正式 category ID 只来自官方 API 实时查询）。"""

    category_id: str
    name: str
    path_from_root: tuple[tuple[str, str], ...] | None = None
    path_status: str = "unavailable"

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "category_id",
            clean_identity_token(self.category_id, field="category_id"),
        )
        object.__setattr__(
            self, "name", clean_required_free_text(self.name, field="name", max_length=500)
        )
        if self.path_status not in {"verified", "unavailable"}:
            raise _invalid("path_status", "invalid_value", "path_status is invalid")
        path = self.path_from_root
        if path is not None:
            if isinstance(path, str) or not isinstance(path, Sequence) or len(path) > 32:
                raise _invalid("path_from_root", "invalid_type", "path_from_root must be a bounded sequence")
            frozen_path: list[tuple[str, str]] = []
            for entry in path:
                if (not isinstance(entry, tuple) or len(entry) != 2
                        or not all(isinstance(value, str) for value in entry)):
                    raise _invalid("path_from_root", "invalid_entry", "path entries must be id/name pairs")
                entry_id = clean_identity_token(entry[0], field="path_from_root.id")
                entry_name = clean_required_free_text(entry[1], field="path_from_root.name", max_length=500)
                frozen_path.append((entry_id, entry_name))
            path = tuple(frozen_path)
            if self.path_status != "verified" or not path:
                raise _invalid("path_from_root", "invalid_status", "a path requires verified status")
            if path[-1] != (self.category_id, self.name):
                raise _invalid("path_from_root", "leaf_mismatch", "verified path leaf must match the candidate")
            object.__setattr__(self, "path_from_root", path)
        elif self.path_status == "verified":
            raise _invalid("path_from_root", "missing", "verified paths require path_from_root")

    def to_public(self) -> dict[str, Any]:
        result: dict[str, Any] = {"category_id": self.category_id, "name": self.name,
                                  "path_status": self.path_status}
        if self.path_from_root is not None:
            result["path_from_root"] = [{"id": entry_id, "name": entry_name}
                                        for entry_id, entry_name in self.path_from_root]
        return result


@dataclass(frozen=True, slots=True)
class CategorySearchResult:
    """类目搜索结果（不可变；带查询时间，调用方不得标为缓存实时）。"""

    search_term: str
    candidates: tuple[CategoryCandidate, ...]
    searched_at: datetime | None = None

    def __post_init__(self) -> None:
        search_term = clean_optional_free_text(self.search_term, field="search_term", max_length=200)
        if search_term is None:
            search_term = ""
        if isinstance(self.candidates, str) or not isinstance(self.candidates, Sequence):
            raise _invalid("candidates", "invalid_type", "candidates must be a sequence")
        frozen = tuple(self.candidates)
        for item in frozen:
            if not isinstance(item, CategoryCandidate):
                raise _invalid("candidates", "invalid_candidate", "candidates must be CategoryCandidate")
        searched_at = (
            ensure_aware_datetime(self.searched_at, field="searched_at")
            if self.searched_at is not None
            else utc_now()
        )
        object.__setattr__(self, "search_term", search_term)
        object.__setattr__(self, "candidates", frozen)
        object.__setattr__(self, "searched_at", searched_at)

    def to_public(self) -> dict[str, Any]:
        result = {
            "search_term": self.search_term,
            "candidates": [candidate.to_public() for candidate in self.candidates],
            "searched_at": self.searched_at.isoformat(),
        }
        return result


@dataclass(frozen=True, slots=True)
class MercadoCategoryTreeResult:
    site_id: str
    current_category: Mapping[str, Any] | None
    children: tuple[tuple[str, str], ...]
    retrieved_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "site_id", clean_identity_token(self.site_id, field="site_id"))
        if not re.fullmatch(r"[A-Z]{3}", self.site_id):
            raise _invalid("site_id", "invalid_shape", "site id is invalid")
        site_re = re.compile(re.escape(self.site_id) + r"[0-9]+\Z")
        if self.current_category is not None and not isinstance(self.current_category, Mapping):
            raise _invalid("current_category", "invalid_type", "current_category must be an object")
        current = self.current_category
        if current is not None:
            cid = clean_identity_token(current.get("category_id"), field="current_category.category_id")
            name = clean_required_free_text(current.get("name"), field="current_category.name", max_length=500)
            path = current.get("path_from_root")
            selectable = current.get("is_selectable")
            if not site_re.fullmatch(cid) or not isinstance(path, (list, tuple)) or not path or len(path) > 32 or not isinstance(selectable, bool):
                raise _invalid("current_category", "invalid_shape", "current category is invalid")
            frozen_path: list[tuple[str, str]] = []
            seen_path: set[str] = set()
            for entry in path:
                if not isinstance(entry, Mapping):
                    raise _invalid("path_from_root", "invalid_entry", "category path entry is invalid")
                entry_id = clean_identity_token(entry.get("id"), field="path.id")
                entry_name = clean_required_free_text(entry.get("name"), field="path.name", max_length=500)
                if not site_re.fullmatch(entry_id) or entry_id in seen_path:
                    raise _invalid("path_from_root", "invalid_path", "category path is invalid")
                seen_path.add(entry_id)
                frozen_path.append((entry_id, entry_name))
            if frozen_path[-1] != (cid, name):
                raise _invalid("path_from_root", "leaf_mismatch", "category path does not end at current category")
            current = MappingProxyType({"category_id": cid, "name": name, "path_from_root": tuple(frozen_path), "is_selectable": selectable})
            object.__setattr__(self, "current_category", current)
        ancestor_ids = {path_id for path_id, _ in current["path_from_root"]} if current else set()
        if not isinstance(self.children, (list, tuple)):
            raise _invalid("children", "invalid_type", "children must be a sequence")
        normalized_children: list[tuple[str, str]] = []
        seen_children: set[str] = set()
        for row in self.children:
            if not isinstance(row, (list, tuple)) or len(row) != 2:
                raise _invalid("children", "invalid_entry", "children must contain id/name pairs")
            child_id = clean_identity_token(row[0], field="children.category_id")
            child_name = clean_required_free_text(row[1], field="children.name", max_length=500)
            if not site_re.fullmatch(child_id) or child_id in seen_children or child_id in ancestor_ids:
                raise _invalid("children", "invalid_identity", "category child is invalid")
            seen_children.add(child_id)
            normalized_children.append((child_id, child_name))
        object.__setattr__(self, "children", tuple(normalized_children))
        if current is not None and current["is_selectable"] and normalized_children:
            raise _invalid("current_category.is_selectable", "inconsistent", "selectable category cannot have children")
        if self.retrieved_at is None:
            object.__setattr__(self, "retrieved_at", utc_now())
        else:
            object.__setattr__(self, "retrieved_at", ensure_aware_datetime(self.retrieved_at, field="retrieved_at"))

    def to_public(self) -> dict[str, Any]:
        current = None if self.current_category is None else {
            "category_id": self.current_category["category_id"], "name": self.current_category["name"],
            "path_from_root": [{"id": cid, "name": name} for cid, name in self.current_category["path_from_root"]],
            "is_selectable": self.current_category["is_selectable"],
        }
        return {"site_id": self.site_id, "current_category": current,
                "children": [{"category_id": cid, "name": name} for cid, name in self.children],
                "retrieved_at": self.retrieved_at.isoformat()}


@dataclass(frozen=True, slots=True)
class CategoryAttributeValueLabel:
    """官方属性值 ID 与显示名称；不改变 ``domain`` 的历史语义。"""

    value_id: str
    label: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "value_id", clean_identity_token(self.value_id, field="value_id"))
        object.__setattr__(self, "label", clean_required_free_text(self.label, field="label", max_length=500))

    def to_public(self) -> dict[str, str]:
        return {"value_id": self.value_id, "label": self.label}


@dataclass(frozen=True, slots=True)
class CategoryAttribute:
    """官方类目属性（必填性 + 官方值域 + 官方变体维度事实；镜像 S6-01）。

    ``domain`` 为 None 表示自由值域；``allow_variations`` 表示官方是否允许把该
    属性作为**变体维度**（只反映官方响应 tags 的客观事实，不从属性名/值域猜测）。
    向后兼容默认：未传时保持 ``False``；构造严格拒绝非 bool。

    ``domain`` 只接受非空字符串元组：逐项原样保存（不 str() 强制转换、不 trim），
    拒绝 bool/int/None/空串/纯空白/控制字符/首尾空白/重复项（官方值域不允许重复
    枚举）。
    """

    attribute_id: str
    required: bool = False
    conditional_required: bool = False
    domain: tuple[str, ...] | None = None
    value_type: str | None = None
    allow_custom_value: bool = False
    allow_variations: bool = False
    read_only: bool = False
    hierarchy: str | None = None
    name: str | None = None
    value_labels: tuple[CategoryAttributeValueLabel, ...] | None = None
    allowed_units: tuple[str, ...] | None = None
    default_unit: str | None = None
    value_max_length: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "attribute_id",
            clean_identity_token(self.attribute_id, field="attribute_id"),
        )
        if not isinstance(self.required, bool):
            raise _invalid("required", "not_a_bool", "required must be a bool")
        if not isinstance(self.conditional_required, bool):
            raise _invalid(
                "conditional_required", "not_a_bool", "conditional_required must be a bool"
            )
        if self.value_type is not None:
            if not isinstance(self.value_type, str) or not self.value_type or self.value_type != self.value_type.strip():
                raise _invalid("value_type", "invalid_value", "value_type must be a non-empty token")
            object.__setattr__(self, "value_type", self.value_type)
        if not isinstance(self.allow_custom_value, bool):
            raise _invalid(
                "allow_custom_value", "not_a_bool", "allow_custom_value must be a bool"
            )
        if not isinstance(self.allow_variations, bool):
            raise _invalid(
                "allow_variations", "not_a_bool", "allow_variations must be a bool"
            )
        if not isinstance(self.read_only, bool):
            raise _invalid("read_only", "not_a_bool", "read_only must be a bool")
        if self.hierarchy is not None:
            if not isinstance(self.hierarchy, str) or not self.hierarchy or not self.hierarchy.isascii() or not all(c.isupper() or c == "_" for c in self.hierarchy):
                raise _invalid("hierarchy", "invalid_value", "hierarchy must be an official hierarchy token")
        object.__setattr__(self, "domain", _normalize_domain_items(self.domain))
        if self.name is not None:
            object.__setattr__(self, "name", clean_required_free_text(self.name, field="name", max_length=500))
        if self.value_labels is not None:
            if isinstance(self.value_labels, (str, bytes)) or not isinstance(self.value_labels, Sequence):
                raise _invalid("value_labels", "invalid_type", "value_labels must be a sequence or None")
            labels = tuple(self.value_labels)
            if any(not isinstance(item, CategoryAttributeValueLabel) for item in labels):
                raise _invalid("value_labels", "invalid_item", "value_labels must contain CategoryAttributeValueLabel")
            if len({item.value_id for item in labels}) != len(labels):
                raise _invalid("value_labels", "duplicate_id", "value label ids must be unique")
            object.__setattr__(self, "value_labels", labels)
        object.__setattr__(self, "allowed_units", _normalize_domain_items(self.allowed_units, field="allowed_units"))
        if self.default_unit is not None:
            object.__setattr__(self, "default_unit", clean_required_free_text(self.default_unit, field="default_unit", max_length=100))
        if self.value_max_length is not None and (isinstance(self.value_max_length, bool) or not isinstance(self.value_max_length, int) or self.value_max_length <= 0):
            raise _invalid("value_max_length", "invalid_value", "value_max_length must be a positive integer or None")

    def to_public(self) -> dict[str, Any]:
        result = {
            "attribute_id": self.attribute_id,
            "required": self.required,
            "conditional_required": self.conditional_required,
            "allow_variations": self.allow_variations,
            "read_only": self.read_only,
            "value_type": self.value_type,
            "allow_custom_value": self.allow_custom_value,
            "domain": list(self.domain) if self.domain is not None else None,
        }
        if self.hierarchy is not None:
            result["hierarchy"] = self.hierarchy
        if self.name is not None:
            result["name"] = self.name
        if self.value_labels is not None:
            result["value_labels"] = [item.to_public() for item in self.value_labels]
        if self.allowed_units is not None:
            result["allowed_units"] = list(self.allowed_units)
        if self.default_unit is not None:
            result["default_unit"] = self.default_unit
        if self.value_max_length is not None:
            result["value_max_length"] = self.value_max_length
        return result


def _normalize_domain_items(value: Any, *, field: str = "domain") -> tuple[str, ...] | None:
    """严格归一属性值域（镜像 S6-01）：None=自由值；序列必须非空且逐项为原样
    非空字符串；拒绝 bool/int/None/空串/纯空白/控制字符/首尾空白/重复项。"""
    if value is None:
        return None
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise _invalid(field, "not_a_sequence", f"{field} must be a sequence or None")
    items = tuple(value)
    if not items:
        raise _invalid(field, "empty", f"{field} must not be empty when provided")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, bool) or not isinstance(item, str):
            raise _invalid(field, "not_a_string", f"{field} values must be plain strings")
        if not item:
            raise _invalid(field, "empty_value", f"{field} values must not be empty")
        if item != item.strip() or not item.strip():
            raise _invalid(
                field, "invalid_value", f"{field} values must not carry leading/trailing whitespace"
            )
        if any(ord(c) < 0x20 or ord(c) == 0x7F for c in item):
            raise _invalid(field, "control_characters", f"{field} values must not contain control characters")
        if item in seen:
            raise _invalid(field, "duplicate_value", f"{field} values must not repeat")
        seen.add(item)
        normalized.append(item)
    return tuple(normalized)


@dataclass(frozen=True, slots=True)
class AttributeSchemaResult:
    """目标类目的属性 Schema 实时查询结果（官方必填属性/值域）。"""

    category_id: str
    attributes: tuple[CategoryAttribute, ...]
    retrieved_at: datetime | None = None

    def __post_init__(self) -> None:
        category_id = clean_identity_token(self.category_id, field="category_id")
        if isinstance(self.attributes, str) or not isinstance(self.attributes, Sequence):
            raise _invalid("attributes", "invalid_type", "attributes must be a sequence")
        frozen = tuple(self.attributes)
        for item in frozen:
            if not isinstance(item, CategoryAttribute):
                raise _invalid("attributes", "invalid_attribute", "attributes must be CategoryAttribute")
        retrieved_at = (
            ensure_aware_datetime(self.retrieved_at, field="retrieved_at")
            if self.retrieved_at is not None
            else utc_now()
        )
        object.__setattr__(self, "category_id", category_id)
        object.__setattr__(self, "attributes", frozen)
        object.__setattr__(self, "retrieved_at", retrieved_at)

    def to_public(self) -> dict[str, Any]:
        return {
            "category_id": self.category_id,
            "attributes": [attribute.to_public() for attribute in self.attributes],
            "retrieved_at": self.retrieved_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class SizeGridRow:
    row_id: str
    size: str
    filtrable_size: str | None = None
    measurements: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "row_id", clean_identity_token(self.row_id, field="row_id"))
        object.__setattr__(self, "size", clean_required_free_text(self.size, field="size", max_length=80))
        if self.filtrable_size is not None:
            object.__setattr__(self, "filtrable_size", clean_required_free_text(self.filtrable_size, field="filtrable_size", max_length=80))
        if not isinstance(self.measurements, Mapping):
            raise _invalid("measurements", "invalid_type", "measurements must be a mapping")
        normalized = {clean_identity_token(k, field="measurements"): clean_required_free_text(v, field="measurements", max_length=160) for k, v in self.measurements.items()}
        object.__setattr__(self, "measurements", normalized)

    def to_public(self) -> dict[str, Any]:
        return {"row_id": self.row_id, "size": self.size, "filtrable_size": self.filtrable_size, "measurements": dict(self.measurements)}


@dataclass(frozen=True, slots=True)
class SizeGrid:
    grid_id: str
    name: str
    domain_id: str
    site_id: str
    measure_type: str | None
    filters: Mapping[str, str]
    rows: tuple[SizeGridRow, ...]

    def __post_init__(self) -> None:
        for field_name in ("grid_id", "domain_id", "site_id"):
            object.__setattr__(self, field_name, clean_identity_token(getattr(self, field_name), field=field_name))
        object.__setattr__(self, "name", clean_required_free_text(self.name, field="name", max_length=500))
        if self.measure_type is not None:
            object.__setattr__(self, "measure_type", clean_identity_token(self.measure_type, field="measure_type"))
        if not isinstance(self.filters, Mapping):
            raise _invalid("filters", "invalid_type", "filters must be a mapping")
        object.__setattr__(self, "filters", {clean_identity_token(k, field="filters"): clean_required_free_text(v, field="filters", max_length=160) for k, v in self.filters.items()})
        if isinstance(self.rows, (str, bytes)) or not isinstance(self.rows, Sequence):
            raise _invalid("rows", "invalid_type", "rows must be a sequence")
        rows = tuple(self.rows)
        if any(not isinstance(row, SizeGridRow) for row in rows):
            raise _invalid("rows", "invalid_row", "rows must contain SizeGridRow")
        object.__setattr__(self, "rows", rows)

    def to_public(self) -> dict[str, Any]:
        return {"grid_id": self.grid_id, "name": self.name, "domain_id": self.domain_id, "site_id": self.site_id, "measure_type": self.measure_type, "filters": dict(self.filters), "rows": [row.to_public() for row in self.rows]}


@dataclass(frozen=True, slots=True)
class SizeGridResult:
    category_id: str
    domain_id: str | None
    enabled: bool
    required: bool
    static_required_attribute_ids: tuple[str, ...]
    grids: tuple[SizeGrid, ...]
    retrieved_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "category_id", clean_identity_token(self.category_id, field="category_id"))
        if self.domain_id is not None:
            object.__setattr__(self, "domain_id", clean_identity_token(self.domain_id, field="domain_id"))
        if not isinstance(self.enabled, bool) or not isinstance(self.required, bool):
            raise _invalid("enabled", "not_a_bool", "enabled and required must be bool")
        object.__setattr__(self, "static_required_attribute_ids", tuple(clean_identity_token(v, field="static_required_attribute_ids") for v in self.static_required_attribute_ids))
        if isinstance(self.grids, (str, bytes)) or not isinstance(self.grids, Sequence):
            raise _invalid("grids", "invalid_type", "grids must be a sequence")
        grids = tuple(self.grids)
        if any(not isinstance(grid, SizeGrid) for grid in grids):
            raise _invalid("grids", "invalid_grid", "grids must contain SizeGrid")
        object.__setattr__(self, "grids", grids)
        object.__setattr__(self, "retrieved_at", ensure_aware_datetime(self.retrieved_at, field="retrieved_at") if self.retrieved_at is not None else utc_now())

    def to_public(self) -> dict[str, Any]:
        return {"category_id": self.category_id, "domain_id": self.domain_id, "enabled": self.enabled, "required": self.required, "static_required_attribute_ids": list(self.static_required_attribute_ids), "grids": [grid.to_public() for grid in self.grids], "retrieved_at": self.retrieved_at.isoformat()}


# ---------------------------------------------------------------------------
# Preflight 结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PreflightItemResult:
    """Preflight 的单项检查结果（可定位到 SKU；V2 12.3/13.5）。"""

    ok: bool
    check: str
    internal_sku: str | None = None
    message: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ok, bool):
            raise _invalid("ok", "not_a_bool", "ok must be a bool")
        object.__setattr__(self, "check", clean_identity_token(self.check, field="check"))
        object.__setattr__(
            self,
            "internal_sku",
            clean_identity_token(self.internal_sku, field="internal_sku")
            if self.internal_sku is not None
            else None,
        )
        object.__setattr__(
            self,
            "message",
            clean_optional_free_text(self.message, field="message", max_length=2000),
        )

    def to_public(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "check": self.check,
            "internal_sku": self.internal_sku,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class PreflightResult:
    """最终 Preflight 结果（不可变；``ok`` 要求全部单项通过且已实时执行）。"""

    items: tuple[PreflightItemResult, ...]
    performed_at: datetime | None = None
    supported_packaging_attributes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.items, str) or not isinstance(self.items, Sequence):
            raise _invalid("items", "invalid_type", "items must be a sequence")
        frozen = tuple(self.items)
        for item in frozen:
            if not isinstance(item, PreflightItemResult):
                raise _invalid("items", "invalid_item", "items must be PreflightItemResult")
        if not frozen:
            raise _invalid("items", "empty", "preflight items must not be empty")
        performed_at = (
            ensure_aware_datetime(self.performed_at, field="performed_at")
            if self.performed_at is not None
            else utc_now()
        )
        object.__setattr__(self, "items", frozen)
        supported = tuple(self.supported_packaging_attributes)
        allowed = ("SALE_FORMAT", "UNITS_PER_PACK")
        if (any(value not in allowed for value in supported)
                or len(set(supported)) != len(supported)):
            raise _invalid("supported_packaging_attributes", "invalid_value",
                           "packaging schema capabilities are invalid")
        object.__setattr__(self, "supported_packaging_attributes",
                           tuple(value for value in allowed if value in supported))
        object.__setattr__(self, "performed_at", performed_at)

    @property
    def ok(self) -> bool:
        return all(item.ok for item in self.items)

    @property
    def failed_items(self) -> tuple[PreflightItemResult, ...]:
        return tuple(item for item in self.items if not item.ok)

    def to_public(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "items": [item.to_public() for item in self.items],
            "performed_at": self.performed_at.isoformat(),
            "supported_packaging_attributes": list(self.supported_packaging_attributes),
        }


# ---------------------------------------------------------------------------
# 写操作结果
# ---------------------------------------------------------------------------


def _normalize_member_external_map(value: Mapping[str, str]) -> Mapping[str, str]:
    if not isinstance(value, Mapping):
        raise _invalid("external_variant_ids", "not_a_mapping", "must be a mapping")
    result: dict[str, str] = {}
    for key, item in value.items():
        member_key = clean_identity_token(key, field="external_variant_ids")
        result[member_key] = clean_identity_token(item, field="external_variant_ids")
    return result


@dataclass(frozen=True, slots=True)
class ListingPublishResult:
    """渠道发布成功结果（不可变；外部 ID 回填源）。"""

    external_listing_id: str
    external_variant_ids: Mapping[str, str]
    platform_status: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "external_listing_id",
            clean_identity_token(self.external_listing_id, field="external_listing_id"),
        )
        object.__setattr__(
            self,
            "external_variant_ids",
            _normalize_member_external_map(self.external_variant_ids),
        )
        object.__setattr__(
            self,
            "platform_status",
            clean_identity_token(self.platform_status, field="platform_status")
            if self.platform_status is not None
            else None,
        )

    def to_public(self) -> dict[str, Any]:
        return {
            "external_listing_id": self.external_listing_id,
            "external_variant_ids": dict(self.external_variant_ids),
            "platform_status": self.platform_status,
        }


@dataclass(frozen=True, slots=True)
class ListingUpdateResult:
    """渠道更新成功结果（不可变）。"""

    external_listing_id: str
    platform_status: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "external_listing_id",
            clean_identity_token(self.external_listing_id, field="external_listing_id"),
        )
        object.__setattr__(
            self,
            "platform_status",
            clean_identity_token(self.platform_status, field="platform_status")
            if self.platform_status is not None
            else None,
        )

    def to_public(self) -> dict[str, Any]:
        return {
            "external_listing_id": self.external_listing_id,
            "platform_status": self.platform_status,
        }


# ---------------------------------------------------------------------------
# 状态 / Listing 只读查询结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ListingStatusResult:
    """渠道侧 Listing 状态只读查询结果（Observed Snapshot 数据来源）。

    - ``found``：渠道上是否仍存在该 Listing（外部删除 → False）。
    - ``values``：观测到的渠道状态展示字段（int/str 标量）。
    - ``observed_at``：查询时间。本结果不写回本地（V2 12.6）。
    """

    found: bool
    external_listing_id: str
    observed_at: datetime | None = None
    values: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.found, bool):
            raise _invalid("found", "not_a_bool", "found must be a bool")
        external_listing_id = clean_identity_token(
            self.external_listing_id, field="external_listing_id"
        )
        observed_at = (
            ensure_aware_datetime(self.observed_at, field="observed_at")
            if self.observed_at is not None
            else utc_now()
        )
        values = normalize_scalar_mapping(self.values or {}, field="values")
        for key, item in values.items():
            if isinstance(item, bool) or not isinstance(item, (int, str)):
                raise _invalid("values", "unsupported_value", "observed values must be int or str")
        object.__setattr__(self, "found", self.found)
        object.__setattr__(self, "external_listing_id", external_listing_id)
        object.__setattr__(self, "observed_at", observed_at)
        object.__setattr__(self, "values", values)

    def to_public(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "external_listing_id": self.external_listing_id,
            "observed_at": self.observed_at.isoformat(),
            "values": dict(self.values),
        }


# ---------------------------------------------------------------------------
# 描述资源（独立 /items/{id}/description；2026-09-14 紧急修复）
# ---------------------------------------------------------------------------

#: 官方描述资源 body 键（POST 创建 / PUT 更新，body 恒为纯文本）。
DESCRIPTION_PLAIN_TEXT_KEY = "plain_text"

#: 官方描述纯文本长度上限。
MAX_DESCRIPTION_LENGTH = 20000


@dataclass(frozen=True, slots=True)
class DescriptionStatusResult:
    """渠道描述**只读**查询结果（对账/读回；不修改渠道与本地）。

    ``found=False`` 只允许由渠道明确 404（无描述）产生；其他错误必须归类为失败或
    不确定传输，**不得**用 ``found=False`` 伪装不存在。
    """

    found: bool
    external_listing_id: str
    plain_text: str | None = None
    observed_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.found, bool):
            raise _invalid("found", "not_a_bool", "found must be a bool")
        external_listing_id = clean_identity_token(
            self.external_listing_id, field="external_listing_id"
        )
        if self.plain_text is not None and not isinstance(self.plain_text, str):
            raise _invalid("plain_text", "not_a_string", "plain_text must be a string or None")
        observed_at = (
            ensure_aware_datetime(self.observed_at, field="observed_at")
            if self.observed_at is not None
            else utc_now()
        )
        object.__setattr__(self, "found", self.found)
        object.__setattr__(self, "external_listing_id", external_listing_id)
        object.__setattr__(self, "plain_text", self.plain_text)
        object.__setattr__(self, "observed_at", observed_at)

    def to_public(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "external_listing_id": self.external_listing_id,
            "plain_text": self.plain_text,
            "observed_at": self.observed_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class DescriptionWriteResult:
    """渠道描述写步骤结果（不可变）。

    ``changed=False`` = 渠道已存在逐字符相同的描述，本次零写请求（核验完成）；
    ``changed=True`` = 本次新建成功且已读回校验一致。既有文本不同时 Adapter
    **绝不覆盖**（抛 ``ChannelError(code="description_conflict")``）。
    """

    external_listing_id: str
    plain_text: str
    changed: bool
    observed_at: datetime | None = None

    def __post_init__(self) -> None:
        external_listing_id = clean_identity_token(
            self.external_listing_id, field="external_listing_id"
        )
        if not isinstance(self.plain_text, str) or not self.plain_text:
            raise _invalid("plain_text", "empty", "plain_text must be a non-empty string")
        if not isinstance(self.changed, bool):
            raise _invalid("changed", "not_a_bool", "changed must be a bool")
        observed_at = (
            ensure_aware_datetime(self.observed_at, field="observed_at")
            if self.observed_at is not None
            else utc_now()
        )
        object.__setattr__(self, "external_listing_id", external_listing_id)
        object.__setattr__(self, "plain_text", self.plain_text)
        object.__setattr__(self, "changed", self.changed)
        object.__setattr__(self, "observed_at", observed_at)

    def to_public(self) -> dict[str, Any]:
        return {
            "external_listing_id": self.external_listing_id,
            "plain_text": self.plain_text,
            "changed": self.changed,
            "observed_at": self.observed_at.isoformat(),
        }


# ---------------------------------------------------------------------------
# 输入读面（Protocol；字段名与 S6-01 冻结合同逐一对应）
# ---------------------------------------------------------------------------

_MERCADO_LIBRE_TOKEN = "mercado_libre"
_LISTING_MODE_WITH_VARIATIONS = "one_listing_with_variations"
_LISTING_MODE_PER_SKU = "one_listing_per_sku"


def token_value(value: object) -> str:
    """把 StrEnum/Enum/str 归一为精确字符串 token（不 strip/不归一大小写）。"""
    if isinstance(value, str):
        return value
    if hasattr(value, "value") and isinstance(getattr(value, "value"), str):
        return getattr(value, "value")
    raise _invalid("token", "invalid_type", "token must be a string or enum")


def is_mercado_libre(value: object) -> bool:
    return token_value(value) == _MERCADO_LIBRE_TOKEN


@runtime_checkable
class ChannelAccountView(Protocol):
    """``commerce_ops`` ``ChannelAccount`` 读面（Adapter 只读这些字段）。"""

    channel: object
    channel_account_key: str
    display_name: str
    credential_ref: str
    status: object
    config_profile: Mapping[str, Any] | None
    created_at: datetime | None


@runtime_checkable
class ListingContentView(Protocol):
    """``commerce_ops`` ``ListingContent`` 读面。"""

    category_id: str
    title: str
    description: str
    attributes: Mapping[str, str] | None
    catalog_snapshot_hash: str | None


@runtime_checkable
class PlanMemberView(Protocol):
    """``commerce_ops`` ``PlanMember`` 读面；固定组合使用 sale_identity 和 components。"""

    internal_sku: str | None
    variant_key: str | None
    sale_identity: str | None
    packaging_kind: str
    components: Sequence[Any]
    sale_key: str
    price_clp: int
    publish_quantity: int
    units_per_sale: int
    seller_sku: str | None


@runtime_checkable
class ListingPlanView(Protocol):
    """``commerce_ops`` ``ListingPlan`` 读面（Adapter 只读这些字段）。"""

    plan_id: str
    channel: object
    channel_account_key: str
    product_key: str
    source_revision_id: str
    listing_mode: object
    members: Sequence[Any]
    content: Any
    account_config_snapshot: Mapping[str, Any] | None
    adapter_version: str
    rules_version: str
    schema_version: str
    hero_version_refs: Sequence[str]


@runtime_checkable
class ListingMemberView(Protocol):
    """``commerce_ops`` ``ListingMember`` 读面；固定组合没有虚拟 SKU/variant。"""

    member_key: str
    product_key: str
    variant_key: str | None
    internal_sku: str | None
    sale_identity: str | None
    packaging_kind: str
    components: Sequence[Any]
    sale_key: str
    seller_sku: str | None
    external_variant_id: str | None


@runtime_checkable
class ChannelListingView(Protocol):
    """``commerce_ops`` ``ChannelListing`` 读面。"""

    listing_key: str
    channel: object
    channel_account_key: str
    listing_mode: object
    members: Sequence[Any]
    product_key: str
    external_listing_id: str | None
    lifecycle_status: object


@runtime_checkable
class FrozenPayloadView(Protocol):
    """``commerce_ops`` ``FrozenPayload`` 读面（Adapter 只读字节与版本元数据）。"""

    payload_bytes: bytes
    payload_schema_version: str
