"""Admin CLI-only, bounded read access to public Mercado Libre references."""
from __future__ import annotations

import re
from typing import Any, Protocol

from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidArgumentError, NotFoundError, PermissionDeniedError

_RESOURCE_ID = re.compile(r"MLC[0-9]{1,24}\Z")
_USER_PRODUCT_ID = re.compile(r"MLCU[0-9]{1,24}\Z")
_KINDS = frozenset({"category", "highlights", "item", "product"})


class Accounts(Protocol):
    def get_account(self, key: str) -> Any: ...


class Gateway(Protocol):
    def fetch(self, account: Any, kind: str, resource_id: str, *, limit: int) -> dict[str, Any]: ...


class MarketReferenceProbeService:
    """Narrow public-reference query facade with CLI/Admin/account checks."""

    def __init__(self, *, accounts: Accounts, gateway: Gateway) -> None:
        self._accounts, self._gateway = accounts, gateway

    def query(self, context: ExecutionContext, account_key: str, kind: str, *,
              resource_id: str, limit: int = 10) -> dict[str, Any]:
        if (not isinstance(context, ExecutionContext) or context.source is not Source.CLI
                or context.actor.startswith("machine:") or not context.has_capability(Capability.ADMIN)):
            raise PermissionDeniedError("Market reference probe requires an Admin CLI context.")
        if kind not in _KINDS:
            raise InvalidArgumentError("unsupported market reference kind", details={"field": "kind", "reason": "invalid_value"})
        if not isinstance(resource_id, str) or not _RESOURCE_ID.fullmatch(resource_id):
            reason = "unsupported_user_product" if isinstance(resource_id, str) and (
                resource_id.startswith("UP") or _USER_PRODUCT_ID.fullmatch(resource_id)) else "invalid_value"
            raise InvalidArgumentError("resource id is unsupported", details={"field": "resource_id", "reason": reason})
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise InvalidArgumentError("limit must be between 1 and 20", details={"field": "limit", "reason": "invalid_value"})
        account = self._accounts.get_account(account_key)
        if account is None or account.channel is not Channel.MERCADO_LIBRE or account.status is not ChannelAccountStatus.ENABLED:
            raise NotFoundError("enabled Mercado Libre account was not found", details={"reason": "account_not_found"})
        return self._gateway.fetch(account, kind, resource_id, limit=limit)
