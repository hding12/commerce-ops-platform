"""Mercado Libre ChannelAdapter Bridge 接线（S6-03D）。

只做**最小装配**：把 ``mercado_ops.adapters.v2`` 的已分类失败异常
（``ChannelError``）与不确定传输异常（``UncertainTransportError``）注册进通用
``ChannelAdapterBridge``，并固定渠道 token = ``mercado_libre``。无任何业务规则
（不复制类目/图片/价格/库存/发布规则）；成功结果重建、错误/传输归一与 fail-closed
规则全部在 ``bridge.py`` 基础中共享（Mercado 与 Paris 同一 Bridge 基础规则）。

``mercado_ops.adapters.v2`` 是独立镜像包（只用标准库，不导入 commerce-ops）；
本模块直接导入它，是 pyproject 本地路径依赖「组合根 → 渠道包」的接线点。
"""

from __future__ import annotations
from commerce_ops.application.api_usage import metered

import re
from collections.abc import Mapping
from dataclasses import replace

from commerce_ops.application.channel.adapter import ListingUpdateResult, PreflightResult
from commerce_ops.application.channel.inventory_adapter import InventoryChannelRead, InventoryChannelWrite
from commerce_ops.application.contracts.dto import utc_now
from commerce_ops.application.contracts.errors import InvalidArgumentError

from mercado_ops.adapters.v2 import (
    ChannelError as _MercadoChannelError,
    UncertainTransportError as _MercadoUncertainTransportError,
)

from commerce_ops.application.channel.accounts import Channel

from .bridge import (
    ChannelAdapterBridge,
    ChannelBridgeError,
    ChannelBridgeTransportError,
    _channel_error_from_doc,
    _doc,
    _iso_to_aware,
    _uncertain_reason_from_doc,
)

_MERCADO_FAILURE_TYPES: tuple[type[BaseException], ...] = (_MercadoChannelError,)
_MERCADO_TRANSPORT_TYPES: tuple[type[BaseException], ...] = (_MercadoUncertainTransportError,)

_SAFE_CATEGORY_MESSAGES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("required_attribute_missing", re.compile(
        r"^required attribute ([A-Z0-9_]{1,64}) has no value in the plan$"),
        "required_attribute_missing"),
    ("fixed_attribute_conflict", re.compile(
        r"^attribute ([A-Z0-9_]{1,64}) is fixed by the category and must not be set$"),
        "fixed_attribute_conflict"),
    ("attribute_value_not_in_domain", re.compile(
        r"^attribute ([A-Z0-9_]{1,64}) value is not in the official value list$"),
        "attribute_value_not_in_domain"),
)


def _safe_category_message(check: object, message: object) -> str | None:
    """把已冻结的 Mercado 规则正文压缩为不含原文的安全标记。"""
    if not isinstance(check, str) or not isinstance(message, str):
        return None
    for name, pattern, token in _SAFE_CATEGORY_MESSAGES:
        if check != name:
            continue
        match = pattern.fullmatch(message)
        if match is not None:
            return f"{token}:{match.group(1)}"
    return None


class MercadoChannelAdapterBridge(ChannelAdapterBridge):
    """包装一个 Mercado Libre v2 Adapter 实例的平台 Bridge。

    构造只要求注入已构建的渠道 Adapter（transport/token provider 等真实依赖由
    组合根 Infrastructure 注入；本类不构造渠道客户端、不读取凭证）。渠道 Adapter
    抛出的 ``mercado_ops...ChannelError``（已分类）→ 平台 ``ChannelError`` 数据 →
    ``ChannelBridgeError``；``UncertainTransportError`` → ``ChannelBridgeTransportError``。
    """

    def __init__(self, *, adapter: object) -> None:
        super().__init__(
            adapter=adapter,
            channel=Channel.MERCADO_LIBRE,
            failure_types=_MERCADO_FAILURE_TYPES,
            transport_types=_MERCADO_TRANSPORT_TYPES,
        )

    def preflight(self, account, plan) -> PreflightResult:
        """把 Mercado 官方类目/属性检查名映射到平台合同并清洗已知字段原因。"""
        result = super().preflight(account, plan)
        category_checks = {
            "category", "category_missing", "category_off_site", "category_not_found",
            "category_mismatch", "category_incomplete", "category_official",
            "attribute_schema", "required_attributes", "required_attribute_missing",
            "fixed_attribute_conflict", "attribute_value_not_in_domain",
            "attribute_free_text",
        }
        items = []
        for item in result.items:
            normalized = _safe_category_message(item.check, item.message)
            if normalized is not None:
                item = replace(item, message=normalized)
            if item.check in category_checks:
                item = replace(item, check="category_schema")
            items.append(item)
        return replace(result, items=tuple(items))

    @metered("渠道库存", "组合库存")
    def read_fixed_bundle_inventory_quantity(self, account, listing, member, frozen_mapping):
        from mercado_ops.adapters.v2.inventory import read_fixed_bundle_quantity
        try:
            doc = read_fixed_bundle_quantity(self._adapter, account, listing, member, frozen_mapping)
        except _MERCADO_FAILURE_TYPES as exc:
            raise ChannelBridgeError(_channel_error_from_doc(_doc(exc))) from exc
        except _MERCADO_TRANSPORT_TYPES as exc:
            raise ChannelBridgeTransportError(_uncertain_reason_from_doc(_doc(exc))) from exc
        if not isinstance(doc, Mapping):
            raise InvalidArgumentError("channel bundle inventory read returned an invalid result", details={"field": "inventory", "reason": "invalid_result"})
        return InventoryChannelRead(
            status=doc.get("status", "error"), quantity=doc.get("quantity"),
            external_listing_id=doc.get("external_listing_id"),
            external_member_id=doc.get("external_member_id"),
            observed_at=_iso_to_aware(doc.get("observed_at")) or utc_now(), reason=doc.get("reason"),
        )

    @metered("渠道库存", "写入组合库存")
    def write_fixed_bundle_inventory_quantity(self, account, listing, member, frozen_mapping,
                                              quantity: int, *, expected_quantity: int):
        from mercado_ops.adapters.v2.inventory import write_fixed_bundle_quantity
        try:
            doc = write_fixed_bundle_quantity(self._adapter, account, listing, member, frozen_mapping,
                                              quantity, expected_quantity=expected_quantity)
        except _MERCADO_FAILURE_TYPES as exc:
            raise ChannelBridgeError(_channel_error_from_doc(_doc(exc))) from exc
        except _MERCADO_TRANSPORT_TYPES as exc:
            raise ChannelBridgeTransportError(_uncertain_reason_from_doc(_doc(exc))) from exc
        if not isinstance(doc, Mapping):
            raise InvalidArgumentError("channel bundle inventory write returned an invalid result", details={"field": "inventory", "reason": "invalid_result"})
        token = {"accepted": "accepted", "definitely_rejected": "rejected", "rejected": "rejected",
                 "unknown": "unknown", "unsupported": "unsupported"}.get(doc.get("status"), "unknown")
        return InventoryChannelWrite(token, doc.get("external_listing_id"),
                                     doc.get("external_member_id"), doc.get("reason"))

    @metered("商品刊登", "删除被禁刊登")
    def delete_forbidden_listing(self, account, listing, payload) -> ListingUpdateResult:
        """执行受限 forbidden 删除，并重新构造平台冻结结果 DTO。"""
        return self._run_delete_operation("delete_forbidden_listing", account, listing, payload)

    @metered("渠道库存", "查询删除状态")
    def read_listing_deletion(self, account, listing) -> ListingUpdateResult:
        """只读核验受限 listing 的删除状态。"""
        return self._run_delete_operation("read_listing_deletion", account, listing)

    @metered("渠道库存", "读取库存")
    def read_inventory_quantity(self, account, listing, internal_sku):
        """专用库存只读适配；通用 listing.update 仍不承担库存写。"""
        method = getattr(self._adapter, "read_inventory_quantity", None)
        if not callable(method):
            return InventoryChannelRead("unsupported", None, listing.external_listing_id, None,
                                        utc_now(), "inventory_sync_unsupported")
        try:
            doc = method(account, listing, internal_sku)
        except self._failure_types as exc:
            raise ChannelBridgeError(_channel_error_from_doc(_doc(exc))) from exc
        except self._transport_types as exc:
            raise ChannelBridgeTransportError(_uncertain_reason_from_doc(_doc(exc))) from exc
        if not isinstance(doc, Mapping):
            raise InvalidArgumentError("channel inventory read returned an invalid result", details={"field": "inventory", "reason": "invalid_result"})
        return InventoryChannelRead(
            status=doc.get("status", "error"), quantity=doc.get("quantity"),
            external_listing_id=doc.get("external_listing_id"),
            external_member_id=doc.get("external_member_id"),
            observed_at=_iso_to_aware(doc.get("observed_at")) or utc_now(),
            reason=doc.get("reason"),
        )

    @metered("渠道库存", "写入库存")
    def write_inventory_quantity(self, account, listing, internal_sku, quantity, *, expected_quantity):
        """专用绝对库存写入 DTO；返回值只表示 accepted/rejected/unknown，随后必须 GET 核实。"""
        method = getattr(self._adapter, "write_inventory_quantity", None)
        if not callable(method):
            return InventoryChannelWrite("unsupported", listing.external_listing_id, None,
                                         "inventory_sync_unsupported")
        try:
            doc = method(account, listing, internal_sku, quantity, expected_quantity=expected_quantity)
        except self._failure_types as exc:
            raise ChannelBridgeError(_channel_error_from_doc(_doc(exc))) from exc
        except self._transport_types as exc:
            raise ChannelBridgeTransportError(_uncertain_reason_from_doc(_doc(exc))) from exc
        if not isinstance(doc, Mapping):
            raise InvalidArgumentError("channel inventory write returned an invalid result", details={"field": "inventory", "reason": "invalid_result"})
        token = {"accepted": "accepted", "definitely_rejected": "rejected", "rejected": "rejected", "unknown": "unknown", "unsupported": "unsupported"}.get(doc.get("status"), "unknown")
        return InventoryChannelWrite(token, doc.get("external_listing_id"), doc.get("external_member_id"), doc.get("reason"))

    def _run_delete_operation(self, method_name: str, *args) -> ListingUpdateResult:
        method = getattr(self._adapter, method_name, None)
        if not callable(method):
            raise InvalidArgumentError(
                "channel adapter lacks the forbidden deletion operation",
                details={"field": "adapter", "reason": "missing_method"},
            )
        try:
            result = method(*args)
        except self._failure_types as exc:
            raise ChannelBridgeError(_channel_error_from_doc(_doc(exc))) from exc
        except self._transport_types as exc:
            raise ChannelBridgeTransportError(_uncertain_reason_from_doc(_doc(exc))) from exc
        doc = _doc(result)
        if not isinstance(doc, dict):
            raise InvalidArgumentError(
                "channel deletion operation returned an invalid result",
                details={"field": "result", "reason": "invalid_result"},
            )
        return ListingUpdateResult(
            external_listing_id=doc["external_listing_id"],
            platform_status=doc.get("platform_status"),
        )
