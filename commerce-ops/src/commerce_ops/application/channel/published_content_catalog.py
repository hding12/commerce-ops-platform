"""通过本地已授权 Listing 身份读取远端已发布商品目录。"""
from __future__ import annotations

import re
from typing import Any

from commerce_ops.application.contracts import Capability, ExecutionContext, PermissionDeniedError
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError

_ITEM_ID = re.compile(r"MLC[0-9]{1,24}\Z")


class PublishedContentCatalogService:
    """把账号和商品范围约束放在 Application 层，再调用只读远端 Gateway。"""

    __slots__ = ("_query", "_gateway")

    def __init__(self, *, query: Any, gateway: Any) -> None:
        if not callable(getattr(query, "get_account", None)) or not callable(
            getattr(query, "list_listings_for_product", None)
        ):
            raise TypeError("query must provide authorized channel listing lookups")
        if not callable(getattr(gateway, "catalog", None)) or not callable(
            getattr(gateway, "catalog_items", None)
        ):
            raise TypeError("gateway must provide published content catalog reads")
        self._query, self._gateway = query, gateway

    def catalog(
        self,
        ctx: ExecutionContext,
        account_key: str,
        *,
        product_key: str | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(ctx, ExecutionContext) or not ctx.has_capability(Capability.READ):
            raise PermissionDeniedError("READ capability is required", details={"reason": "read_required"})
        account = self._query.get_account(ctx, account_key)
        if not account.enabled:
            raise PermissionDeniedError("channel account is disabled", details={"reason": "account_disabled"})
        if account.channel.value != "mercado_libre":
            raise InvalidArgumentError("published content is not supported for this channel", details={"reason": "unsupported_channel"})
        if product_key is None:
            try:
                return self._gateway.catalog(account, cursor=cursor)
            except Exception:
                raise InvalidStateError(
                    "Unable to query published channel content",
                    details={"reason": "channel_read_failed"},
                ) from None

        # Scope the remote read to item identities returned by the authorized local
        # Product lookup. Never trust a caller-provided remote ID as a product filter.
        listings = self._query.list_listings_for_product(ctx, product_key)
        item_ids = sorted({
            row.external_listing_id
            for row in listings
            if row.channel_account_key == account_key
            and row.external_listing_id is not None
            and _ITEM_ID.fullmatch(row.external_listing_id)
        })
        if not item_ids:
            return {"rows": [], "next_cursor": None, "observed_at": None}
        try:
            return self._gateway.catalog_items(account, item_ids)
        except Exception:
            raise InvalidStateError(
                "Unable to query published channel content",
                details={"reason": "channel_read_failed"},
            ) from None


__all__ = ["PublishedContentCatalogService"]
