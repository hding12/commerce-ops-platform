"""Read and owner-check a single Mercado Libre listing for association preview."""
from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

from mercado_ops.adapters.v2.rules import observed_item_values

_ROOT = "https://api.mercadolibre.com"
_LISTING_ID = re.compile(r"^MLC[0-9]+$")
_MAX_JSON_BYTES = 8 * 1024 * 1024
_ITEM_FIELDS = (
    "id", "seller_id", "site_id", "title", "status", "sub_status", "price",
    "currency_id", "available_quantity", "sold_quantity", "permalink",
    "pictures", "attributes", "variations", "seller_custom_field", "user_product_id", "family_id",
    "category_id", "thumbnail", "condition", "listing_type_id",
)


class MercadoExternalListingReaderError(Exception):
    """Static safe error; never contains response bodies, tokens, or URLs."""

    def __init__(self, code: str, *, http_status: int | None = None) -> None:
        self.code = code
        self.http_status = http_status
        super().__init__(code.replace("_", " "))


class MercadoExternalListingReader:
    """GET-only reader returning an allowlisted listing projection and verified owner."""

    def __init__(self, token_provider: object, transport: object) -> None:
        if not callable(getattr(token_provider, "token_for", None)):
            raise TypeError("token_provider must provide token_for(ref)")
        if not callable(getattr(transport, "request", None)):
            raise TypeError("transport must provide request(method, url, ...)")
        self._tokens = token_provider
        self._transport = transport

    def fetch(self, account: object, external_listing_id: object) -> dict[str, Any]:
        """Fetch only an MLC listing; owner_id comes from /users/me, never account config."""
        if not isinstance(external_listing_id, str) or not _LISTING_ID.fullmatch(external_listing_id):
            raise MercadoExternalListingReaderError("invalid_listing_id")
        ref = getattr(account, "credential_ref", None)
        if not isinstance(ref, str) or not ref:
            raise MercadoExternalListingReaderError("credential_unavailable")
        try:
            token = self._tokens.token_for(ref)
        except Exception:
            raise MercadoExternalListingReaderError("credential_unavailable") from None
        if not isinstance(token, str) or not token or any(ch.isspace() for ch in token):
            raise MercadoExternalListingReaderError("credential_unavailable")

        owner_doc = self._get_json("/users/me", token)
        if not isinstance(owner_doc, dict) or not _scalar_id(owner_doc.get("id")):
            raise MercadoExternalListingReaderError("seller_identity_unavailable")
        owner_id = _scalar_id(owner_doc["id"])
        item = self._get_json(f"/items/{quote(external_listing_id, safe='')}?include_attributes=all", token)
        if not isinstance(item, dict):
            raise MercadoExternalListingReaderError("invalid_listing_response")
        seller_id = _scalar_id(item.get("seller_id"))
        item_id = item.get("id")
        if seller_id is None or item_id != external_listing_id or item.get("site_id") != "MLC":
            raise MercadoExternalListingReaderError("invalid_listing_response")
        if seller_id != owner_id:
            raise MercadoExternalListingReaderError("listing_owner_mismatch")
        result = {key: item[key] for key in _ITEM_FIELDS if key in item}
        result["id"] = external_listing_id
        result["seller_id"] = seller_id
        result["owner_id"] = owner_id
        # Use the channel adapter's established scalar observer over this allowlisted
        # item projection. The verified owner identity stays outside the observation map.
        result["observed_values"] = observed_item_values(result)
        return result

    def _get_json(self, path: str, token: str) -> Any:
        url = _ROOT + path
        try:
            response = self._transport.request(
                "GET", url,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                body_bytes=None, timeout_seconds=10.0,
            )
        except Exception:
            raise MercadoExternalListingReaderError("upstream_unavailable") from None
        status = getattr(response, "status", None)
        if status != 200:
            raise MercadoExternalListingReaderError("upstream_error", http_status=status if isinstance(status, int) else None)
        body = getattr(response, "body_bytes", None)
        if not isinstance(body, bytes) or len(body) > _MAX_JSON_BYTES:
            raise MercadoExternalListingReaderError("invalid_listing_response")
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise MercadoExternalListingReaderError("invalid_listing_response") from None


def _scalar_id(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value)
    return text if text.isdigit() and text != "0" else None


__all__ = ["MercadoExternalListingReader", "MercadoExternalListingReaderError"]
