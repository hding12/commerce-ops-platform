from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

import pytest

from ripley_ops.clients.seller_api import ApiResponse
from ripley_ops.core.catalog_cache import CatalogCacheError, fetch_catalog_metadata


@dataclass
class FakeClient:
    responses: dict[str, ApiResponse]
    requested: list[str] = field(default_factory=list)

    def get_json(self, path: str) -> ApiResponse:
        self.requested.append(path)
        return self.responses[path]


def _response(data: dict, status_code: int = 200) -> ApiResponse:
    return ApiResponse(status_code=status_code, headers={}, raw_text="{}", data=data)


def _env() -> dict[str, str]:
    return {
        "RIPLEY_API_BASE_URL": "https://ripley-prod.mirakl.net",
        "RIPLEY_API_KEY": "test-key",
        "RIPLEY_SHOP_ID": "pending_support_confirmation",
        "RIPLEY_SHOP_LABEL": "replace_with_shop_label",
    }


def test_fetch_catalog_metadata_builds_complete_snapshot_manifest() -> None:
    client = FakeClient(
        responses={
            "/api/account": _response({"shop_id": 16683, "shop_name": "Longsee"}),
            "/api/platform/configuration": _response({"features": {"catalog": {}}}),
            "/api/hierarchies?shop_id=16683": _response({"hierarchies": [{"code": "ROOT"}]}),
            "/api/products/attributes?shop_id=16683&with_roles=true": _response(
                {"attributes": [{"code": "sku_seller"}]}
            ),
            "/api/values_lists?shop_id=16683": _response({"values_lists": [{"code": "brand"}]}),
            "/api/locales?shop_id=16683": _response({"locales": [{"code": "es_CL"}]}),
        }
    )

    fetch = fetch_catalog_metadata(
        store_key="ripley-cl",
        env=_env(),
        client=client,
        now=datetime(2026, 7, 19, 10, 30, tzinfo=timezone.utc),
    )

    assert fetch.manifest["snapshot_id"] == "20260719T103000000000Z"
    assert fetch.manifest["shop_id"] == 16683
    assert fetch.manifest["shop_label"] == "Longsee"
    assert fetch.manifest["resources"]["hierarchies"]["count"] == 1
    assert fetch.resources["values-lists.json"]["values_lists"][0]["code"] == "brand"
    assert client.requested[-1] == "/api/locales?shop_id=16683"


def test_fetch_catalog_metadata_rejects_partial_remote_results() -> None:
    client = FakeClient(
        responses={
            "/api/account": _response({"shop_id": 16683}),
            "/api/platform/configuration": _response({"message": "denied"}, status_code=403),
        }
    )

    with pytest.raises(CatalogCacheError, match="platform_configuration"):
        fetch_catalog_metadata(store_key="ripley-cl", env=_env(), client=client)
