"""Paris/Cencosud ChannelAdapter Bridge 接线（S6-03D）。

只做**最小装配**：把 ``paris_ops.adapters.v2`` 的已分类失败异常
（``ParisChannelFailure``，携带平台 ``ChannelError`` 数据抛出）与不确定传输异常
（``ParisTransportError``，reason 为平台 ``UncertainReason`` 精确 token）注册进
通用 ``ChannelAdapterBridge``，并固定渠道 token = ``paris``。无任何业务规则；
成功结果重建、错误/传输归一与 fail-closed 规则全部在 ``bridge.py`` 基础中共享
（Mercado 与 Paris 同一 Bridge 基础规则）。

``paris_ops.adapters.v2`` 使用独立镜像合同，并经由本模块被组合根
接线，依赖方向保持「组合根 → 渠道包」；本模块是 pyproject 本地路径依赖的接线点。
"""

from __future__ import annotations

from paris_ops.adapters.v2.errors import (
    ParisChannelFailure as _ParisChannelFailure,
    ParisTransportError as _ParisTransportError,
)

from commerce_ops.application.channel.accounts import Channel
from commerce_ops.application.channel.inventory_adapter import InventoryChannelRead

from .bridge import ChannelAdapterBridge

_PARIS_FAILURE_TYPES: tuple[type[BaseException], ...] = (_ParisChannelFailure,)
_PARIS_TRANSPORT_TYPES: tuple[type[BaseException], ...] = (_ParisTransportError,)


class ParisV2AdapterBridge(ChannelAdapterBridge):
    """包装一个 Paris v2 Adapter 实例的平台 Bridge。

    构造只要求注入已构建的渠道 Adapter（session/public 等真实依赖由组合根
    Infrastructure 注入；本类不构造渠道客户端、不读取凭证）。渠道 Adapter 抛出的
    ``ParisChannelFailure``（已分类）→ 平台 ``ChannelError`` 数据 →
    ``ChannelBridgeError``；``ParisTransportError`` → ``ChannelBridgeTransportError``。
    """

    def __init__(self, *, adapter: object) -> None:
        super().__init__(
            adapter=adapter,
            channel=Channel.PARIS,
            failure_types=_PARIS_FAILURE_TYPES,
            transport_types=_PARIS_TRANSPORT_TYPES,
        )

    def read_inventory_quantity(self, account, listing, internal_sku):
        # Source converts safe adapter failures to a read error; no write path exists.
        result = self._adapter.read_inventory_quantity(account, listing, internal_sku)
        return InventoryChannelRead(
            status=result.status, quantity=result.quantity,
            external_listing_id=result.external_listing_id,
            external_member_id=result.external_member_id,
            observed_at=result.observed_at, reason=result.reason,
        )

    def public_review_repair_snapshot(self, account, listing, source_payload):
        return self._adapter.public_review_repair_snapshot(account, listing, source_payload)

    def public_review_repair_reconcile(self, account, listing, repair_payload):
        return self._adapter.public_review_repair_reconcile(account, listing, repair_payload)

    def review_repair_snapshot(self, account, listing, source_payload):
        return self._adapter.review_repair_snapshot(account, listing, source_payload)

    def review_repair_reconcile(self, account, listing, repair_payload):
        return self._adapter.review_repair_reconcile(account, listing, repair_payload)

    def description_update_read(self, account, listing):
        return self._adapter.description_update_read(account, listing)

    def paris_content_update_read(self, account, listing):
        return self._adapter.paris_content_update_read(account, listing)

    def paris_content_update_read_public(self, account, listing):
        return self._adapter.paris_content_update_read_public(account, listing)

    def paris_content_update_verify(self, account, listing, expected_document, expected_snapshot):
        return self._adapter.paris_content_update_verify(account, listing, expected_document, expected_snapshot)

    def paris_content_update_write(self, account, listing, document, expected_bff_fingerprint):
        return self._adapter.paris_content_update_write(account, listing, document, expected_bff_fingerprint)

    def description_update_write(self, account, listing, document, expected_fingerprint):
        return self._adapter.description_update_write(account, listing, document, expected_fingerprint)

    def description_update_verify(self, account, listing, expected_description, expected_document):
        return self._adapter.description_update_verify(account, listing, expected_description, expected_document)

    def paris_content_update_verify(self, account, listing, expected_document, expected_snapshot):
        return self._adapter.paris_content_update_verify(account, listing, expected_document, expected_snapshot)
