"""Store probe workflow for seller-side Ripley/Mirakl product-management reads."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable

from ripley_ops.clients.seller_api import ApiResponse


@dataclass(frozen=True)
class EndpointSpec:
    name: str
    path_template: str
    requires_shop_id: bool = False


ENDPOINTS: tuple[EndpointSpec, ...] = (
    EndpointSpec("version", "/api/version"),
    EndpointSpec("account", "/api/account"),
    EndpointSpec("platform_configuration", "/api/platform/configuration"),
    EndpointSpec("hierarchies", "/api/hierarchies?shop_id={shop_id}", requires_shop_id=True),
    EndpointSpec(
        "products_attributes",
        "/api/products/attributes?shop_id={shop_id}&with_roles=true",
        requires_shop_id=True,
    ),
    EndpointSpec("values_lists", "/api/values_lists?shop_id={shop_id}", requires_shop_id=True),
    EndpointSpec("products_imports", "/api/products/imports?shop_id={shop_id}", requires_shop_id=True),
    EndpointSpec("offers", "/api/offers?shop_id={shop_id}", requires_shop_id=True),
    EndpointSpec("offers_imports", "/api/offers/imports?shop_id={shop_id}", requires_shop_id=True),
    EndpointSpec("locales", "/api/locales?shop_id={shop_id}", requires_shop_id=True),
)


def run_store_probe(*, store_key: str, env: dict[str, str], client: Any) -> tuple[dict[str, Any], dict[str, ApiResponse]]:
    captures: dict[str, ApiResponse] = {}
    results: dict[str, dict[str, Any]] = {}

    for spec in ENDPOINTS[:3]:
        captures[spec.name] = client.get_json(spec.path_template)

    account_data = captures["account"].data if isinstance(captures["account"].data, dict) else {}
    effective_shop_id = _resolve_shop_id(env, account_data)
    effective_shop_label = _resolve_shop_label(env, account_data)

    if effective_shop_id:
        for spec in ENDPOINTS[3:]:
            captures[spec.name] = client.get_json(spec.path_template.format(shop_id=effective_shop_id))
    else:
        for spec in ENDPOINTS[3:]:
            captures[spec.name] = ApiResponse(
                status_code=0,
                headers={},
                raw_text="",
                data={"message": "shop_id unavailable"},
            )

    for spec in ENDPOINTS:
        results[spec.name] = _summarize(spec.name, captures[spec.name])

    summary = {
        "probed_at": str(date.today()),
        "base_url": env["RIPLEY_API_BASE_URL"],
        "shop_id": _coerce_shop_id(account_data.get("shop_id") if isinstance(account_data, dict) else None, effective_shop_id),
        "shop_label": effective_shop_label,
        "shop_state": account_data.get("shop_state"),
        "suspension_type": account_data.get("suspension_type"),
        "results": results,
        "conclusions": _build_conclusions(results, account_data),
    }
    return summary, captures


def _resolve_shop_id(env: dict[str, str], account_data: dict[str, Any]) -> str | None:
    configured = env.get("RIPLEY_SHOP_ID", "").strip()
    if configured and not _is_placeholder(configured):
        return configured
    candidate = account_data.get("shop_id")
    if candidate is None:
        return None
    return str(candidate)


def _resolve_shop_label(env: dict[str, str], account_data: dict[str, Any]) -> str | None:
    configured = env.get("RIPLEY_SHOP_LABEL", "").strip()
    if configured and not _is_placeholder(configured):
        return configured
    for key in ("shop_name", "name", "seller_name"):
        value = account_data.get(key)
        if value:
            return str(value)
    return None


def _is_placeholder(value: str) -> bool:
    return value.startswith("replace_with_") or value.startswith("pending_")


def _coerce_shop_id(account_shop_id: Any, effective_shop_id: str | None) -> int | str | None:
    if isinstance(account_shop_id, int):
        return account_shop_id
    if effective_shop_id is None:
        return None
    try:
        return int(effective_shop_id)
    except ValueError:
        return effective_shop_id


def _summarize(name: str, response: ApiResponse) -> dict[str, Any]:
    data = response.data if isinstance(response.data, dict) else {}

    if name == "version":
        return {"status_code": response.status_code, "version": data.get("version")}
    if name == "account":
        return {
            "status_code": response.status_code,
            "shop_id": data.get("shop_id"),
            "shop_name": data.get("shop_name"),
            "shop_state": data.get("shop_state"),
            "suspension_type": data.get("suspension_type"),
        }
    if name == "platform_configuration":
        catalog = data.get("features", {}).get("catalog", {})
        return {
            "status_code": response.status_code,
            "catalog": {
                "allow_shop_contribution_to_all_channels": catalog.get("allow_shop_contribution_to_all_channels"),
                "product_import_only_on_leaf": catalog.get("product_import_only_on_leaf"),
                "product_acceptance_by_channel": catalog.get("product_acceptance_by_channel"),
                "product_data_validation_by_channel": catalog.get("product_data_validation_by_channel"),
            },
            "multi_currency": data.get("features", {}).get("multi_currency"),
            "operator_csv_delimiter": data.get("features", {}).get("operator_csv_delimiter"),
            "offer_prices_decimals": data.get("features", {}).get("offer_prices_decimals"),
        }
    if name == "hierarchies":
        items = data.get("hierarchies", [])
        root = items[0] if items else {}
        return {
            "status_code": response.status_code,
            "hierarchies_count": len(items),
            "root_code": root.get("code"),
            "root_label": root.get("label"),
        }
    if name == "products_attributes":
        attrs = data.get("attributes", [])
        sku_attr = _find_by_code(attrs, "sku_seller")
        category_attr = _find_by_code(attrs, "categorias")
        return {
            "status_code": response.status_code,
            "attributes_count": len(attrs),
            "sku_seller_validation": sku_attr.get("validations"),
            "category_role_code": category_attr.get("code"),
        }
    if name == "values_lists":
        values_lists = data.get("values_lists", [])
        return {
            "status_code": response.status_code,
            "values_lists_count": len(values_lists),
            "first_codes": [entry.get("code") for entry in values_lists[:3]],
        }
    if name == "products_imports":
        return {
            "status_code": response.status_code,
            "total_count": data.get("total_count"),
        }
    if name == "offers":
        return {
            "status_code": response.status_code,
            "total_count": data.get("total_count"),
        }
    if name == "offers_imports":
        items = data.get("data", [])
        return {
            "status_code": response.status_code,
            "total_count": len(items),
        }
    if name == "locales":
        locales = response.data.get("locales", []) if isinstance(response.data, dict) else []
        default_code = next(
            (entry.get("code") for entry in locales if entry.get("platform_default")),
            None,
        )
        return {
            "status_code": response.status_code,
            "codes": [entry.get("code") for entry in locales],
            "platform_default": default_code,
        }
    return {"status_code": response.status_code}


def _find_by_code(items: Iterable[dict[str, Any]], code: str) -> dict[str, Any]:
    for item in items:
        if item.get("code") == code:
            return item
    return {}


def _build_conclusions(results: dict[str, dict[str, Any]], account_data: dict[str, Any]) -> list[str]:
    conclusions: list[str] = []
    product_management_keys = (
        "hierarchies",
        "products_attributes",
        "values_lists",
        "products_imports",
        "offers",
        "offers_imports",
    )
    if all(results[key]["status_code"] == 200 for key in product_management_keys):
        conclusions.append("Seller-side product management read APIs are open for the current API key.")
    if account_data.get("shop_state") and account_data.get("suspension_type"):
        conclusions.append(
            "The current store is suspended pending approval, but product-management metadata APIs remain readable."
        )
    if results["platform_configuration"].get("catalog", {}).get("product_import_only_on_leaf") is True:
        conclusions.append("Product import should target leaf categories only.")
    if (
        results["hierarchies"]["status_code"] == 200
        and results["products_attributes"]["status_code"] == 200
        and results["values_lists"]["status_code"] == 200
    ):
        conclusions.append(
            "The implementation can rely on live hierarchy, attribute, and values-list reads instead of hardcoding catalog metadata."
        )
    return conclusions
