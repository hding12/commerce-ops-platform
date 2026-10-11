"""Admin-only full account census of Mercado Libre promotion eligibility."""
from __future__ import annotations

from typing import Any, Callable, Protocol

from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import NotFoundError, PermissionDeniedError


class Accounts(Protocol):
    def get_account(self, key: str) -> Any: ...


class Gateway(Protocol):
    def census(self, account: Any, emit: Callable[[dict[str, Any]], None]) -> None: ...


class PromotionsCensusService:
    """Narrow CLI-only service; callers cannot choose URLs or HTTP methods."""

    def __init__(self, *, accounts: Accounts, gateway: Gateway) -> None:
        self._accounts, self._gateway = accounts, gateway

    def run(self, context: ExecutionContext, account_key: str,
            emit: Callable[[dict[str, Any]], None]) -> None:
        if (not isinstance(context, ExecutionContext) or context.source is not Source.CLI
                or context.actor.startswith("machine:")
                or not context.has_capability(Capability.ADMIN)):
            raise PermissionDeniedError("Promotions census requires an Admin CLI context.")
        if not isinstance(account_key, str) or not account_key or len(account_key) > 128:
            raise NotFoundError("enabled Mercado Libre account was not found", details={"reason": "account_not_found"})
        if not callable(emit):
            raise TypeError("emit must be callable")
        account = self._accounts.get_account(account_key)
        if (account is None or account.channel is not Channel.MERCADO_LIBRE
                or account.status is not ChannelAccountStatus.ENABLED):
            raise NotFoundError("enabled Mercado Libre account was not found", details={"reason": "account_not_found"})
        self._gateway.census(account, emit)


__all__ = ["PromotionsCensusService"]
