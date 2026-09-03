from __future__ import annotations

import json

from ripley_ops.core.catalog_cache import CatalogFetch
from ripley_ops.runtime.catalog_cache import load_catalog_snapshot, save_catalog_snapshot


def test_catalog_snapshot_persists_resources_and_latest_pointer(tmp_path) -> None:
    fetch = CatalogFetch(
        manifest={
            "schema_version": "ripley-catalog-cache/v1",
            "snapshot_id": "20260719T103000000000Z",
            "cached_at": "2026-07-19T10:30:00Z",
            "store_key": "ripley-cl",
            "shop_id": 16683,
            "shop_label": "Longsee",
            "base_url": "https://ripley-prod.mirakl.net",
            "resources": {
                "account": {"file": "account.json"},
                "platform_configuration": {"file": "platform-configuration.json"},
                "hierarchies": {"file": "hierarchies.json", "count": 1},
                "attributes": {"file": "attributes.json", "count": 1},
                "values_lists": {"file": "values-lists.json", "count": 0},
                "locales": {"file": "locales.json", "count": 1},
            },
        },
        resources={
            "account.json": {"shop_id": 16683},
            "platform-configuration.json": {"features": {"catalog": {}}},
            "hierarchies.json": {"hierarchies": [{"code": "ROOT"}]},
            "attributes.json": {"attributes": [{"code": "sku_seller"}]},
            "values-lists.json": {"values_lists": []},
            "locales.json": {"locales": [{"code": "es_CL"}]},
        },
        captures={},
    )

    manifest_path = save_catalog_snapshot("ripley-cl", fetch, workspace_dir=str(tmp_path / "workspace"))
    snapshot = load_catalog_snapshot("ripley-cl", workspace_dir=str(tmp_path / "workspace"))

    assert manifest_path == snapshot.manifest_path
    assert snapshot.resources["hierarchies"]["hierarchies"][0]["code"] == "ROOT"
    pointer_path = tmp_path / "workspace/state/ripley-cl/catalog/latest.json"
    assert json.loads(pointer_path.read_text(encoding="utf-8"))["snapshot_id"] == "20260719T103000000000Z"
