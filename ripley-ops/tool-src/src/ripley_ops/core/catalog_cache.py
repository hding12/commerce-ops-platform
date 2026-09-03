"""Fetch catalog metadata and build immutable cache manifests."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from ripley_ops.clients.seller_api import ApiResponse


CATALOG_CACHE_SCHEMA = "ripley-catalog-cache/v1"


class CatalogCacheError(ValueError):
    """Raised when a complete, trustworthy catalog cache cannot be built."""


@dataclass(frozen=True)
class CatalogFetch:
    manifest: dict[str, Any]
    resources: dict[str, dict[str, Any]]
    captures: dict[str, ApiResponse]


_RESOURCE_SPECS: tuple[tuple[str, str, str], ...] = (
    ("platform_configuration", "/api/platform/configuration", "platform-configuration.json"),
    ("hierarchies", "/api/hierarchies?shop_id={shop_id}", "hierarchies.json"),
    (
        "attributes",
        "/api/products/attributes?shop_id={shop_id}&with_roles=true",
        "attributes.json",
    ),
    ("values_lists", "/api/values_lists?shop_id={shop_id}", "values-lists.json"),
    ("locales", "/api/locales?shop_id={shop_id}", "locales.json"),
)


def fetch_catalog_metadata(
    *,
    store_key: str,
    env: dict[str, str],
    client: Any,
    now: datetime | None = None,
) -> CatalogFetch:
    """Read all metadata needed by a local product-import validator.

    A cache is valid only when every resource is a successful JSON object. Partial
    metadata would make a later preflight report look more authoritative than it is.
    """

    captures: dict[str, ApiResponse] = {}
    account = client.get_json("/api/account")
    captures["account"] = account
    _require_json_success("account", account)
    account_data = account.data

    shop_id = _resolve_shop_id(env, account_data)
    if not shop_id:
        raise CatalogCacheError("Unable to determine shop_id from RIPLEY_SHOP_ID or /api/account.")
    shop_label = _resolve_shop_label(env, account_data)

    resources: dict[str, dict[str, Any]] = {"account.json": account_data}
    resource_files: dict[str, dict[str, Any]] = {
        "account": {"file": "account.json"},
    }
    for name, path_template, file_name in _RESOURCE_SPECS:
        response = client.get_json(path_template.format(shop_id=shop_id))
        captures[name] = response
        _require_json_success(name, response)
        resources[file_name] = response.data
        resource_files[name] = {
            "file": file_name,
            "count": _resource_count(name, response.data),
        }

    cached_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    snapshot_id = cached_at.strftime("%Y%m%dT%H%M%S%fZ")
    manifest = {
        "schema_version": CATALOG_CACHE_SCHEMA,
        "snapshot_id": snapshot_id,
        "cached_at": cached_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "store_key": store_key,
        "shop_id": _coerce_shop_id(shop_id),
        "shop_label": shop_label,
        "base_url": env["RIPLEY_API_BASE_URL"].rstrip("/"),
        "resources": resource_files,
    }
    return CatalogFetch(manifest=manifest, resources=resources, captures=captures)


def cache_summary(fetch: CatalogFetch, *, manifest_path: str) -> dict[str, Any]:
    resources = fetch.manifest["resources"]
    return {
        "schema_version": "ripley-catalog-cache-summary/v1",
        "snapshot_id": fetch.manifest["snapshot_id"],
        "cached_at": fetch.manifest["cached_at"],
        "store_key": fetch.manifest["store_key"],
        "shop_id": fetch.manifest["shop_id"],
        "shop_label": fetch.manifest["shop_label"],
        "manifest_path": manifest_path,
        "counts": {
            "hierarchies": resources["hierarchies"].get("count"),
            "attributes": resources["attributes"].get("count"),
            "values_lists": resources["values_lists"].get("count"),
            "locales": resources["locales"].get("count"),
        },
    }


def _require_json_success(name: str, response: ApiResponse) -> None:
    if response.status_code != 200:
        raise CatalogCacheError(f"Catalog resource '{name}' returned HTTP {response.status_code}.")
    if not isinstance(response.data, dict):
        raise CatalogCacheError(f"Catalog resource '{name}' did not return a JSON object.")


def _resolve_shop_id(env: dict[str, str], account: dict[str, Any]) -> str | None:
    configured = env.get("RIPLEY_SHOP_ID", "").strip()
    if configured and not _is_placeholder(configured):
        return configured
    value = account.get("shop_id")
    return str(value) if value is not None else None


def _resolve_shop_label(env: dict[str, str], account: dict[str, Any]) -> str | None:
    configured = env.get("RIPLEY_SHOP_LABEL", "").strip()
    if configured and not _is_placeholder(configured):
        return configured
    value = account.get("shop_name") or account.get("name")
    return str(value) if value else None


def _is_placeholder(value: str) -> bool:
    return value.startswith("replace_with_") or value.startswith("pending_")


def _coerce_shop_id(value: str) -> int | str:
    try:
        return int(value)
    except ValueError:
        return value


def _resource_count(name: str, payload: dict[str, Any]) -> int | None:
    key_by_resource = {
        "hierarchies": "hierarchies",
        "attributes": "attributes",
        "values_lists": "values_lists",
        "locales": "locales",
    }
    key = key_by_resource.get(name)
    if not key:
        return None
    values = payload.get(key)
    return len(values) if isinstance(values, list) else None
