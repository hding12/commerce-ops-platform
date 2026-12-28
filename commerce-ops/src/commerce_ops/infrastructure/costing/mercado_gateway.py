"""Fixed-host, GET-only Mercado Libre pricing and shipping fee reader."""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from typing import Any
from urllib.parse import quote, urlencode

from commerce_ops.application.costing.contracts import CostingGatewayError

_ROOT = "https://api.mercadolibre.com"
_ITEM_ID = re.compile(r"MLC[0-9]{1,30}\Z")
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z")
_MAX_RESPONSE = 2_000_000


class MercadoCostingGatewayError(CostingGatewayError):
    """Static safe error; never includes token, query, URL or response body."""

    def __init__(self, code: str, status: int | None = None) -> None:
        self.code, self.status = code, status
        super().__init__(code)


class MercadoCostingGateway:
    """Use the configured credential resolver and injected HTTP transport only."""

    def __init__(self, token_provider: object, transport: object) -> None:
        if not callable(getattr(token_provider, "token_for", None)) or not callable(getattr(transport, "request", None)):
            raise TypeError("MercadoCostingGateway dependencies are invalid")
        self._tokens, self._transport = token_provider, transport

    def trends(self, account, category):
        if not isinstance(category, str) or not re.fullmatch(r"MLC[0-9]{1,12}", category):
            raise MercadoCostingGatewayError("invalid_category")
        token, _ = self._verified_token(account)
        return self._get_json("/trends/MLC/" + category, token)

    def market_sample(self, account, category):
        if not isinstance(category, str) or (category != "MLC" and not re.fullmatch(r"MLC[0-9]{1,12}", category)):
            raise MercadoCostingGatewayError("invalid_category")
        token, _ = self._verified_token(account)
        site = category == "MLC"
        rows = self._get_json("/trends/MLC" + ("" if site else "/" + category), token)
        try:
            meta = self._get_json("/sites/MLC/categories" if site else "/categories/" + category, token)
        except MercadoCostingGatewayError as exc:
            if exc.status in (401, 403, 429):
                raise
            meta = None
        return rows, meta

    def quote(self, account: object, inputs: dict[str, Any]) -> dict[str, Any]:
        token, seller = self._verified_token(account)
        price = self._price(inputs.get("price_clp"))
        category = self._identity(inputs.get("category_id"), "category_id")
        listing_type = self._identity(inputs.get("listing_type_id"), "listing_type_id")
        shipping_inputs = dict(inputs.get("shipping")) if isinstance(inputs.get("shipping"), dict) else {}
        for key in ("item_id", "condition"):
            if key in inputs:
                shipping_inputs[key] = inputs[key]
        fee_params = {"price": price, "category_id": category, "listing_type_id": listing_type,
                      "currency_id": "CLP"}
        for source_key, query_key in (("mode", "shipping_mode"), ("logistic_type", "logistic_type")):
            value = shipping_inputs.get(source_key)
            if isinstance(value, str) and value and len(value) <= 100:
                fee_params[query_key] = value
        try:
            fee_doc = self._get_json(
                f"/sites/MLC/listing_prices?{urlencode(fee_params)}",
                token,
            )
            listing = self._listing_fee(fee_doc, listing_type)
        except CostingGatewayError:
            listing = self._unknown("listing_fee_unavailable")
        if not shipping_inputs:
            shipping = self._unknown("shipping_context_missing")
        else:
            params: dict[str, str] = {"item_price": str(price), "listing_type_id": listing_type}
            required = ("mode", "logistic_type", "condition", "free_shipping")
            if any(key not in shipping_inputs for key in required):
                shipping = self._unknown("shipping_context_missing")
            elif shipping_inputs.get("free_shipping") is False:
                # The free-shipping endpoint does not establish the seller-borne cost
                # for listings where the buyer pays shipping.
                shipping = self._unknown("shipping_not_seller_paid")
            else:
                valid_context = True
                for key in required:
                    value = shipping_inputs[key]
                    if key == "free_shipping":
                        if not isinstance(value, bool):
                            valid_context = False
                            break
                        params[key] = "true" if value else "false"
                    elif isinstance(value, str) and value and len(value) <= 100:
                        params[key] = value
                    else:
                        valid_context = False
                        break
                if not valid_context:
                    shipping = self._unknown("shipping_context_invalid")
                else:
                    item_id = shipping_inputs.get("item_id")
                    if item_id is not None:
                        params["item_id"] = self._item(item_id)
                    dimensions = shipping_inputs.get("dimensions")
                    if item_id is None and dimensions is None:
                        valid_context = False
                    if dimensions is not None:
                        normalized_dimensions = self._dimensions(dimensions)
                        if normalized_dimensions is None:
                            valid_context = False
                        else:
                            params["dimensions"] = normalized_dimensions
                    if valid_context:
                        try:
                            doc = self._get_json(
                                f"/users/{quote(seller, safe='')}/shipping_options/free?{urlencode(params)}", token,
                            )
                            shipping = self._shipping_fee(doc)
                        except CostingGatewayError:
                            shipping = self._unknown("shipping_fee_unavailable")
                    else:
                        shipping = self._unknown("shipping_context_invalid")
        return {"listing": listing, "shipping": shipping}

    def read_item(self, account: object, item_id: object) -> dict[str, Any]:
        """Fetch a strict item projection after verifying the account's live seller identity."""
        token, owner_id = self._verified_token(account)
        ident = self._item(item_id)
        item = self._get_json(f"/items/{quote(ident, safe='')}", token)
        if not isinstance(item, dict) or item.get("id") != ident or item.get("site_id") != "MLC":
            raise MercadoCostingGatewayError("item_response_invalid")
        seller = self._scalar_id(item.get("seller_id"))
        if seller is None or seller != owner_id:
            raise MercadoCostingGatewayError("item_owner_mismatch")
        result: dict[str, Any] = {
            "id": ident, "seller_id": seller, "site_id": "MLC",
        }
        for key in ("price", "currency_id", "category_id", "listing_type_id", "condition"):
            value = item.get(key)
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                result[key] = value
        shipping = item.get("shipping")
        if isinstance(shipping, dict):
            projected = {key: shipping[key] for key in ("mode", "logistic_type", "free_shipping", "dimensions") if key in shipping}
            if projected:
                result["shipping"] = projected
        variations = item.get("variations")
        if isinstance(variations, list):
            result["variations"] = [
                {"id": str(row["id"]), "price": row.get("price")}
                for row in variations
                if isinstance(row, dict) and self._scalar_id(row.get("id")) is not None
            ][:500]
        return result

    def _verified_token(self, account: object) -> tuple[str, str]:
        credential_ref = getattr(account, "credential_ref", None)
        profile = getattr(account, "config_profile", None)
        expected_seller = profile.get("seller_id") if isinstance(profile, dict) or hasattr(profile, "get") else None
        expected_seller = self._scalar_id(expected_seller) if expected_seller is not None else None
        profile_site = profile.get("site_id") if isinstance(profile, dict) or hasattr(profile, "get") else None
        if not isinstance(credential_ref, str) or not credential_ref:
            raise MercadoCostingGatewayError("account_unavailable")
        try:
            token = self._tokens.token_for(credential_ref)
        except Exception:
            raise MercadoCostingGatewayError("credential_unavailable") from None
        if not isinstance(token, str) or not token or any(ch.isspace() for ch in token):
            raise MercadoCostingGatewayError("credential_unavailable")
        owner = self._get_json("/users/me", token)
        seller = self._scalar_id(owner.get("id")) if isinstance(owner, dict) else None
        if (seller is None or not isinstance(owner, dict) or owner.get("site_id") != "MLC"
                or (expected_seller is not None and seller != expected_seller)
                or (profile_site is not None and profile_site != "MLC")):
            raise MercadoCostingGatewayError("account_seller_mismatch")
        return token, seller

    def _get_json(self, path: str, token: str) -> Any:
        try:
            response = self._transport.request(
                "GET", _ROOT + path,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                body_bytes=None, timeout_seconds=10.0,
            )
        except Exception as exc:
            # Production transport raises on non-2xx. Normalize only Trends failures.
            if not path.startswith("/trends/") or not isinstance(getattr(exc, "status", None), int):
                raise MercadoCostingGatewayError("upstream_unavailable") from None
            response = exc
        status = getattr(response, "status", None)
        body = getattr(response, "body_bytes", None)
        if status != 200:
            if (path.startswith("/trends/") and status == 404
                    and isinstance(body, bytes) and len(body) <= 8192):
                try:
                    error = json.loads(body)
                except (ValueError, RecursionError):
                    error = None
                if isinstance(error, dict) and error.get("message") == "Not found public trends.":
                    raise MercadoCostingGatewayError("no_public_trends", 404)
            raise MercadoCostingGatewayError("upstream_error", status if isinstance(status, int) else None)
        if not isinstance(body, bytes) or len(body) > _MAX_RESPONSE:
            raise MercadoCostingGatewayError("response_invalid")
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise MercadoCostingGatewayError("response_invalid") from None

    @classmethod
    def _listing_fee(cls, payload: object, listing_type: str) -> dict[str, Any]:
        rows = payload if isinstance(payload, list) else payload.get("prices") if isinstance(payload, dict) else None
        if rows is None and isinstance(payload, dict):
            rows = [payload]
        if not isinstance(rows, list):
            return cls._unknown("listing_fee_response_invalid")
        for row in rows:
            if not isinstance(row, dict) or row.get("listing_type_id") != listing_type:
                continue
            amount = row.get("sale_fee_amount")
            currency = row.get("currency_id")
            if isinstance(amount, (str, int, float)) and not isinstance(amount, bool) and currency == "CLP":
                try:
                    number = Decimal(str(amount))
                    if number.is_finite() and number >= 0 and number < Decimal("1000000000000"):
                        components: dict[str, str] = {}
                        details = row.get("sale_fee_details")
                        if isinstance(details, dict):
                            for field in ("percentage_fee", "fixed_fee", "financing_add_on_fee"):
                                raw = details.get(field)
                                if isinstance(raw, (str, int, float)) and not isinstance(raw, bool):
                                    try:
                                        detail = Decimal(str(raw))
                                        if detail.is_finite() and 0 <= detail < Decimal("1000000000000"):
                                            components[field] = str(detail)
                                    except (TypeError, ValueError, InvalidOperation, OverflowError):
                                        continue
                        evidence = {"endpoint": "listing_prices", "field": "sale_fee_amount"}
                        if components:
                            evidence["sale_fee_details"] = components
                        return {"amount": str(number), "currency": "CLP", "status": "known",
                                "evidence": evidence}
                except (TypeError, ValueError, InvalidOperation, OverflowError):
                    pass
        return cls._unknown("listing_fee_missing")

    @classmethod
    def _shipping_fee(cls, payload: object) -> dict[str, Any]:
        # API returns coverage costs. list_cost is already the applicable offered cost;
        # do not subtract discount again.
        try:
            coverage = payload["coverage"] if isinstance(payload, dict) else None
            country = coverage["all_country"] if isinstance(coverage, dict) else None
            amount = country["list_cost"] if isinstance(country, dict) else None
            currency = country.get("currency_id", "CLP") if isinstance(country, dict) else None
            if isinstance(amount, (int, float, str)) and not isinstance(amount, bool) and currency == "CLP":
                number = Decimal(str(amount))
                if number.is_finite() and number >= 0 and number < Decimal("1000000000000"):
                    evidence: dict[str, Any] = {"endpoint": "shipping_options_free", "field": "coverage.all_country.list_cost"}
                    for field in ("discount", "discount_rate"):
                        raw = country.get(field)
                        if isinstance(raw, (str, int, float)) and not isinstance(raw, bool):
                            try:
                                discount = Decimal(str(raw))
                                if discount.is_finite() and 0 <= discount <= 100:
                                    evidence[field] = str(discount)
                            except (TypeError, ValueError, InvalidOperation, OverflowError):
                                continue
                    return {"amount": str(number), "currency": "CLP", "status": "known",
                            "evidence": evidence}
        except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError):
            pass
        return cls._unknown("shipping_fee_missing")

    @staticmethod
    def _unknown(reason: str) -> dict[str, Any]:
        return {"amount": None, "currency": None, "status": "unknown", "evidence": {"reason": reason}}

    @staticmethod
    def _scalar_id(value: object) -> str | None:
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            return None
        result = str(value)
        return result if result.isdigit() and result != "0" else None

    @staticmethod
    def _identity(value: object, field: str) -> str:
        if not isinstance(value, str) or _SAFE_ID.fullmatch(value) is None:
            raise MercadoCostingGatewayError(f"{field}_invalid")
        return value

    @classmethod
    def _item(cls, value: object) -> str:
        if not isinstance(value, str) or _ITEM_ID.fullmatch(value) is None:
            raise MercadoCostingGatewayError("item_id_invalid")
        return value

    @staticmethod
    def _price(value: object) -> int:
        if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).isdigit():
            raise MercadoCostingGatewayError("price_invalid")
        result = int(value)
        if not 1 <= result <= 1_000_000_000_000:
            raise MercadoCostingGatewayError("price_invalid")
        return result

    @staticmethod
    def _dimensions(value: object) -> str | None:
        """Normalize strict cm/kg dimensions to Mercado's cm,grams representation."""
        if isinstance(value, str):
            return value if len(value) <= 80 and re.fullmatch(
                r"[0-9]+(?:\.[0-9]+)?[xX][0-9]+(?:\.[0-9]+)?[xX][0-9]+(?:\.[0-9]+)?,[0-9]+", value
            ) else None
        if not isinstance(value, dict) or set(value) != {"length", "width", "height", "weight"}:
            return None
        normalized: dict[str, Decimal] = {}
        for field in ("length", "width", "height", "weight"):
            raw = value[field]
            if isinstance(raw, bool) or not isinstance(raw, (int, float, str, Decimal)):
                return None
            try:
                number = Decimal(str(raw))
            except (InvalidOperation, TypeError, ValueError):
                return None
            limit = Decimal("1000") if field == "weight" else Decimal("10000")
            if not number.is_finite() or not Decimal(0) < number <= limit:
                return None
            normalized[field] = number
        grams = int((normalized["weight"] * Decimal(1000)).to_integral_value(rounding=ROUND_CEILING))
        dimensions = "x".join(format(normalized[field].normalize(), "f") for field in ("length", "width", "height"))
        result = f"{dimensions},{grams}"
        return result if len(result) <= 80 else None


__all__ = ["MercadoCostingGateway", "MercadoCostingGatewayError"]
