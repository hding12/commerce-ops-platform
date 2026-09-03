"""Smoke test for app bootstrap."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from product_core_app.config import AppConfig
from product_core_app.main import create_app
from product_core_app.repositories.product_repository import ProductRepository
from runtime.product_store import CatalogRepository


def test_create_app_exposes_healthz() -> None:
    client = TestClient(create_app())
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_app_config_products_dir() -> None:
    config = AppConfig(workspace_dir="/tmp/test-workspace")
    assert str(config.products_dir) == "/tmp/test-workspace/state/products"


def test_app_instances_use_isolated_catalog_repositories(tmp_path: Path) -> None:
    left_workspace = tmp_path / "left"
    right_workspace = tmp_path / "right"
    for workspace, title in (
        (left_workspace, "Left title"),
        (right_workspace, "Right title"),
    ):
        product_dir = workspace / "state" / "products" / "shared-key"
        product_dir.mkdir(parents=True)
        (product_dir / "product.json").write_text(
            json.dumps({"product_key": "shared-key", "title": title}),
            encoding="utf-8",
        )

    left_app = create_app(AppConfig(workspace_dir=left_workspace, debug=True))
    right_app = create_app(AppConfig(workspace_dir=right_workspace, debug=True))

    assert isinstance(left_app.state.product_store, CatalogRepository)
    assert isinstance(right_app.state.product_store, CatalogRepository)
    assert left_app.state.product_store is not right_app.state.product_store
    assert isinstance(left_app.state.product_repository, ProductRepository)
    assert isinstance(right_app.state.product_repository, ProductRepository)
    assert left_app.state.product_repository.catalog_repository is left_app.state.product_store
    assert right_app.state.product_repository.catalog_repository is right_app.state.product_store

    left_response = TestClient(left_app).get("/api/products/shared-key/raw")
    right_response = TestClient(right_app).get("/api/products/shared-key/raw")

    assert left_response.status_code == 200
    assert right_response.status_code == 200
    assert left_response.json()["title"] == "Left title"
    assert right_response.json()["title"] == "Right title"
