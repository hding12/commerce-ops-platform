"""确认前 Mercado item validate 只读桥接。"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from commerce_ops.application.channel.accounts import ChannelAccount
from commerce_ops.application.channel.accounts import Channel


class MercadoProductionPayloadValidator:
    def __init__(self, adapters: Mapping[Channel, object]) -> None:
        self._adapters = adapters

    def validate(self, account: ChannelAccount, document: Mapping[str, Any]) -> Mapping[str, Any]:
        adapter = self._adapters.get(account.channel)
        method = getattr(adapter, "validate_item", None)
        if not callable(method):
            raise RuntimeError("channel validation adapter is unavailable")
        return method(account, document)
