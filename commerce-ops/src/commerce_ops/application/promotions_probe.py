"""Restricted, read-only Promotions inspection for one configured MLC account."""
from __future__ import annotations

import re
from typing import Any, Protocol

from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, NotFoundError, PermissionDeniedError

_IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
_ITEM = re.compile(r"MLC[0-9]{1,24}\Z")


class Accounts(Protocol):
    def get_account(self, key: str) -> Any: ...


class Gateway(Protocol):
    def fetch(self, account: Any, kind: str, resource_id: str | None, *, limit: int,
              cursor: str | None, promotion_type: str | None) -> dict[str, Any]: ...


class PromotionsProbeService:
    """Admin CLI-only read facade; account and resource identifiers are scoped."""

    def __init__(self, *, accounts: Accounts, gateway: Gateway) -> None:
        self._accounts, self._gateway = accounts, gateway

    def query(self, context: ExecutionContext, account_key: str, kind: str, *,
              resource_id: str | None = None, limit: int = 50, cursor: str | None = None,
              promotion_type: str | None = None) -> dict[str, Any]:
        if (not isinstance(context, ExecutionContext) or context.source is not Source.CLI
                or context.actor.startswith("machine:") or not context.has_capability(Capability.ADMIN)):
            raise PermissionDeniedError("Promotions probe requires an Admin CLI context.")
        if kind not in {"seller", "campaign-items", "campaign-detail", "item"}:
            raise InvalidArgumentError("unsupported Promotions query", details={"field": "kind", "reason": "invalid_value"})
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise InvalidArgumentError("limit must be between 1 and 100", details={"field": "limit", "reason": "invalid_value"})
        if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 512
                                   or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in cursor)):
            raise InvalidArgumentError("cursor is invalid", details={"field": "cursor", "reason": "invalid_value"})
        if kind == "seller":
            if resource_id is not None:
                raise InvalidArgumentError("seller query does not accept a resource id", details={"field": "resource_id", "reason": "unexpected"})
        elif not isinstance(resource_id, str) or not (_ITEM.fullmatch(resource_id) if kind == "item" else _IDENTITY.fullmatch(resource_id)):
            raise InvalidArgumentError("resource id is invalid", details={"field": "resource_id", "reason": "invalid_value"})
        if kind in {"campaign-items", "campaign-detail"}:
            supported_types = {"DEAL", "MARKETPLACE_CAMPAIGN", "PRICE_DISCOUNT", "SELLER_CAMPAIGN",
                               "SMART", "LIGHTNING", "DOD", "VOLUME", "PRICE_MATCHING"}
            if kind == "campaign-items":
                supported_types = {"DEAL", "MARKETPLACE_CAMPAIGN", "PRICE_DISCOUNT", "SELLER_CAMPAIGN", "VOLUME"}
            if promotion_type not in supported_types:
                raise InvalidArgumentError("promotion_type is required and must be supported", details={"field": "promotion_type", "reason": "invalid_value"})
        elif promotion_type is not None:
            raise InvalidArgumentError("promotion_type is only valid for campaign queries", details={"field": "promotion_type", "reason": "unexpected"})
        account = self._accounts.get_account(account_key)
        if account is None or account.channel is not Channel.MERCADO_LIBRE or account.status is not ChannelAccountStatus.ENABLED:
            raise NotFoundError("enabled Mercado Libre account was not found", details={"reason": "account_not_found"})
        return self._gateway.fetch(account, kind, resource_id, limit=limit, cursor=cursor, promotion_type=promotion_type)
