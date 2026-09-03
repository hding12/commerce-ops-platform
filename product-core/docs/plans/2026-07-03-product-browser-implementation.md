# Product Browser Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Build a local read-only product browser for `product-core` that lets users browse products by category and inspect product images and attributes in the hierarchy `category -> product -> style -> variant -> hero/detail`.

**Architecture:** Keep the existing `tool-src` CLI write path unchanged and add a separate `app-src` local web application. The app reads `workspace/state/products/<product_key>/product.json`, derives a stable read model for catalog and detail pages, exposes read-only JSON endpoints, and renders server-side HTML pages for local browsing. Cache and logs live under `workspace/apps/product-browser/` and `workspace/logs/product-browser/` so runtime state stays outside source directories.

**Tech Stack:** Python 3.11+, FastAPI, Jinja2 templates, Uvicorn, pytest, httpx/TestClient

---

### Task 1: Scaffold `app-src` and application bootstrap

**Files:**
- Create: `product-core/app-src/pyproject.toml`
- Create: `product-core/app-src/README.md`
- Create: `product-core/app-src/src/product_core_app/__init__.py`
- Create: `product-core/app-src/src/product_core_app/main.py`
- Create: `product-core/app-src/src/product_core_app/config.py`
- Create: `product-core/app-src/src/product_core_app/api/__init__.py`
- Create: `product-core/app-src/src/product_core_app/web/__init__.py`
- Create: `product-core/app-src/tests/test_app_bootstrap.py`

**Step 1: Write the failing bootstrap test**

```python
from fastapi.testclient import TestClient

from product_core_app.main import create_app


def test_create_app_exposes_healthz() -> None:
    client = TestClient(create_app())
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
```

**Step 2: Run test to verify it fails**

Run:

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/app-src
python -m pytest tests/test_app_bootstrap.py -q
```

Expected: FAIL because `product_core_app` package does not exist yet.

**Step 3: Write the minimal bootstrap implementation**

- Add `pyproject.toml` with:
  - `fastapi`
  - `uvicorn`
  - `jinja2`
  - `pytest`
  - `httpx`
- In `config.py`, add an `AppConfig` dataclass with:
  - `workspace_dir`
  - `products_dir`
  - `browser_cache_dir`
  - `browser_logs_dir`
  - `debug`
- In `main.py`, implement:
  - `create_app(config: AppConfig | None = None) -> FastAPI`
  - `GET /healthz`
  - mount placeholders for `api` and `web` routers

**Step 4: Run test to verify it passes**

Run:

```bash
python -m pytest tests/test_app_bootstrap.py -q
```

Expected: PASS

**Step 5: Commit**

If git metadata is available in the execution worktree:

```bash
git add product-core/app-src
git commit -m "feat: scaffold product browser app"
```

If git metadata is unavailable, skip commit and continue.


### Task 2: Build product file repository and fixture-backed loading

**Files:**
- Create: `product-core/app-src/src/product_core_app/repositories/__init__.py`
- Create: `product-core/app-src/src/product_core_app/repositories/product_repository.py`
- Create: `product-core/app-src/tests/test_product_repository.py`

**Step 1: Write the failing repository tests**

```python
import json
from pathlib import Path

from product_core_app.config import AppConfig
from product_core_app.repositories.product_repository import ProductRepository


def test_list_product_keys_reads_workspace_products(tmp_path: Path) -> None:
    products = tmp_path / "state" / "products"
    (products / "shawl-acrylic-black-001").mkdir(parents=True)
    (products / "shawl-acrylic-black-001" / "product.json").write_text(
        json.dumps({"product_key": "shawl-acrylic-black-001"}),
        encoding="utf-8",
    )

    repo = ProductRepository(AppConfig(workspace_dir=tmp_path))
    assert repo.list_product_keys() == ["shawl-acrylic-black-001"]


def test_read_product_returns_json_dict(tmp_path: Path) -> None:
    products = tmp_path / "state" / "products"
    (products / "p1").mkdir(parents=True)
    (products / "p1" / "product.json").write_text(
        json.dumps({"product_key": "p1", "product_type": "shawl"}),
        encoding="utf-8",
    )

    repo = ProductRepository(AppConfig(workspace_dir=tmp_path))
    product = repo.read_product("p1")
    assert product["product_key"] == "p1"
    assert product["product_type"] == "shawl"
```

**Step 2: Run test to verify it fails**

Run:

```bash
python -m pytest tests/test_product_repository.py -q
```

Expected: FAIL because `ProductRepository` does not exist.

**Step 3: Write the minimal repository implementation**

In `product_repository.py` implement:

- `list_product_keys() -> list[str]`
- `list_product_paths() -> list[Path]`
- `read_product(product_key: str) -> dict[str, object]`
- `product_mtime(product_key: str) -> float`
- `exists(product_key: str) -> bool`

Rules:

- Only read from `workspace/state/products/*/product.json`
- Ignore `.DS_Store`
- Raise a clear `ProductNotFoundError` when product is missing

**Step 4: Run tests to verify they pass**

Run:

```bash
python -m pytest tests/test_product_repository.py -q
```

Expected: PASS

**Step 5: Commit**

```bash
git add product-core/app-src/src/product_core_app/repositories product-core/app-src/tests/test_product_repository.py
git commit -m "feat: add product browser repository layer"
```

If git metadata is unavailable, skip commit and continue.


### Task 3: Implement media grouping and derived read models

**Files:**
- Create: `product-core/app-src/src/product_core_app/domain/models.py`
- Create: `product-core/app-src/src/product_core_app/services/__init__.py`
- Create: `product-core/app-src/src/product_core_app/services/media_grouping_service.py`
- Create: `product-core/app-src/src/product_core_app/services/product_read_model_service.py`
- Create: `product-core/app-src/tests/test_media_grouping_service.py`
- Create: `product-core/app-src/tests/test_product_read_model_service.py`

**Step 1: Write the failing media grouping tests**

```python
from product_core_app.services.media_grouping_service import group_media_assets


def test_group_media_assets_splits_hero_and_detail() -> None:
    grouped = group_media_assets(
        [
            {"variant_key": "negro", "sub_role": "hero", "source_path": "/tmp/a.png"},
            {"variant_key": "negro", "sub_role": "detail", "source_path": "/tmp/b.png"},
        ]
    )
    assert grouped["styles"][0]["variants"][0]["hero_assets"][0]["source_path"] == "/tmp/a.png"
    assert grouped["styles"][0]["variants"][0]["detail_assets"][0]["source_path"] == "/tmp/b.png"


def test_group_media_assets_falls_back_to_default_style() -> None:
    grouped = group_media_assets(
        [{"variant_key": None, "roles": ["hero"], "source_path": "/tmp/hero.png"}]
    )
    assert grouped["styles"][0]["style_key"] == "default-style"
    assert grouped["styles"][0]["variants"][0]["variant_key"] == "default-variant"
```

**Step 2: Write the failing read model test**

```python
from product_core_app.services.product_read_model_service import build_product_read_model


def test_build_product_read_model_exposes_summary_texts_and_styles() -> None:
    model = build_product_read_model(
        {
            "product_key": "p1",
            "product_type": "shawl",
            "status": "active",
            "localized_texts": {"title": {"es-CL": "Chal negro"}},
            "attributes": {"main_material": {"value": "acrylic", "raw_value": "acrylic"}},
            "media_assets": [{"variant_key": "negro", "sub_role": "hero", "source_path": "/tmp/a.png"}],
        },
        product_path="/tmp/product.json",
    )
    assert model["product_key"] == "p1"
    assert model["summary"]["primary_title"] == "Chal negro"
    assert model["styles"][0]["variants"][0]["hero_assets"]
```

**Step 3: Run tests to verify they fail**

Run:

```bash
python -m pytest tests/test_media_grouping_service.py tests/test_product_read_model_service.py -q
```

Expected: FAIL because grouping and read-model services do not exist.

**Step 4: Implement the minimal grouping and read-model services**

In `domain/models.py`, define typed dicts or dataclasses for:

- `CatalogItem`
- `ProductReadModel`
- `StyleGroup`
- `VariantGroup`
- `MediaAssetView`

In `media_grouping_service.py` implement:

- `group_media_assets(media_assets: list[dict[str, object]]) -> dict[str, object]`

Rules:

- `sub_role` wins over `roles`
- hero/detail only
- missing `variant_key` -> `default-variant`
- style derived from `source_path` only when a stable segment like `style-1` is present
- otherwise `default-style`

In `product_read_model_service.py` implement:

- `build_product_read_model(product: dict[str, object], product_path: str) -> dict[str, object]`

Include:

- summary block
- texts block
- attributes block
- grouped styles
- diagnostics block for `title_debug` and `detail_debug`
- source refs with `product_path`

**Step 5: Run tests to verify they pass**

Run:

```bash
python -m pytest tests/test_media_grouping_service.py tests/test_product_read_model_service.py -q
```

Expected: PASS

**Step 6: Commit**

```bash
git add product-core/app-src/src/product_core_app/domain product-core/app-src/src/product_core_app/services product-core/app-src/tests/test_media_grouping_service.py product-core/app-src/tests/test_product_read_model_service.py
git commit -m "feat: derive media grouping and product read models"
```

If git metadata is unavailable, skip commit and continue.


### Task 4: Add catalog listing service and catalog API

**Files:**
- Create: `product-core/app-src/src/product_core_app/services/catalog_service.py`
- Create: `product-core/app-src/src/product_core_app/api/routes_catalog.py`
- Create: `product-core/app-src/tests/test_catalog_api.py`

**Step 1: Write the failing catalog API tests**

```python
import json
from pathlib import Path

from fastapi.testclient import TestClient

from product_core_app.config import AppConfig
from product_core_app.main import create_app


def test_catalog_returns_product_cards(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "shawl-acrylic-black-001"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(
            {
                "product_key": "shawl-acrylic-black-001",
                "product_type": "shawl",
                "status": "active",
                "localized_texts": {"title": {"es-CL": "Chal negro"}},
                "media_assets": [{"sub_role": "hero", "source_path": "/tmp/a.png"}],
            }
        ),
        encoding="utf-8",
    )

    app = create_app(AppConfig(workspace_dir=tmp_path))
    client = TestClient(app)

    resp = client.get("/api/catalog")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["items"][0]["product_key"] == "shawl-acrylic-black-001"
    assert payload["items"][0]["product_type"] == "shawl"
```

**Step 2: Run test to verify it fails**

Run:

```bash
python -m pytest tests/test_catalog_api.py -q
```

Expected: FAIL because `/api/catalog` is not implemented.

**Step 3: Implement the minimal catalog service and route**

In `catalog_service.py` implement:

- `build_catalog_items() -> list[dict[str, object]]`

Rules:

- Iterate all products from repository
- Build one summary item per product
- choose hero image from grouped media or first image fallback
- choose title with fallback order:
  - `localized_texts.title.es-CL`
  - `localized_texts.title.zh-CN`
  - `product_key`

In `routes_catalog.py` implement:

- `GET /api/catalog`
- `GET /api/catalog/facets`

`/api/catalog/facets` only needs `product_types` in v1.

Wire the router into `create_app()`.

**Step 4: Run test to verify it passes**

Run:

```bash
python -m pytest tests/test_catalog_api.py -q
```

Expected: PASS

**Step 5: Commit**

```bash
git add product-core/app-src/src/product_core_app/services/catalog_service.py product-core/app-src/src/product_core_app/api/routes_catalog.py product-core/app-src/tests/test_catalog_api.py
git commit -m "feat: add catalog API for product browser"
```

If git metadata is unavailable, skip commit and continue.


### Task 5: Add product detail API and media-only endpoint

**Files:**
- Create: `product-core/app-src/src/product_core_app/api/routes_products.py`
- Create: `product-core/app-src/src/product_core_app/api/routes_media.py`
- Create: `product-core/app-src/tests/test_product_detail_api.py`

**Step 1: Write the failing product detail API tests**

```python
import json
from pathlib import Path

from fastapi.testclient import TestClient

from product_core_app.config import AppConfig
from product_core_app.main import create_app


def test_product_detail_returns_read_model(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(
            {
                "product_key": "p1",
                "product_type": "shawl",
                "status": "active",
                "localized_texts": {"title": {"es-CL": "Chal negro"}},
                "attributes": {"main_material": {"value": "acrylic", "raw_value": "acrylic"}},
                "media_assets": [{"variant_key": "negro", "sub_role": "hero", "source_path": "/tmp/a.png"}],
            }
        ),
        encoding="utf-8",
    )
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/products/p1")
    assert resp.status_code == 200
    assert resp.json()["product_key"] == "p1"


def test_product_media_endpoint_returns_grouped_styles(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(
            {
                "product_key": "p1",
                "media_assets": [{"variant_key": "negro", "sub_role": "hero", "source_path": "/tmp/a.png"}],
            }
        ),
        encoding="utf-8",
    )
    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/api/products/p1/media")
    assert resp.status_code == 200
    assert resp.json()["styles"]
```

**Step 2: Run tests to verify they fail**

Run:

```bash
python -m pytest tests/test_product_detail_api.py -q
```

Expected: FAIL because product detail routes do not exist.

**Step 3: Implement the minimal product detail routes**

In `routes_products.py` implement:

- `GET /api/products/{product_key}`
- `GET /api/products/{product_key}/raw`

`/raw` rule:

- available only when `config.debug` is true
- otherwise return 404

In `routes_media.py` implement:

- `GET /api/products/{product_key}/media`

Use repository + read-model service; do not duplicate grouping logic in routes.

**Step 4: Run tests to verify they pass**

Run:

```bash
python -m pytest tests/test_product_detail_api.py -q
```

Expected: PASS

**Step 5: Commit**

```bash
git add product-core/app-src/src/product_core_app/api/routes_products.py product-core/app-src/src/product_core_app/api/routes_media.py product-core/app-src/tests/test_product_detail_api.py
git commit -m "feat: add product detail API"
```

If git metadata is unavailable, skip commit and continue.


### Task 6: Build local web pages and templates

**Files:**
- Create: `product-core/app-src/src/product_core_app/web/routes_pages.py`
- Create: `product-core/app-src/src/product_core_app/web/templates/base.html`
- Create: `product-core/app-src/src/product_core_app/web/templates/catalog.html`
- Create: `product-core/app-src/src/product_core_app/web/templates/product_detail.html`
- Create: `product-core/app-src/src/product_core_app/web/static/styles.css`
- Create: `product-core/app-src/tests/test_browser_pages.py`

**Step 1: Write the failing page tests**

```python
import json
from pathlib import Path

from fastapi.testclient import TestClient

from product_core_app.config import AppConfig
from product_core_app.main import create_app


def test_catalog_page_renders_product_key(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(
            {
                "product_key": "p1",
                "product_type": "shawl",
                "status": "active",
                "localized_texts": {"title": {"es-CL": "Chal negro"}},
                "media_assets": [{"sub_role": "hero", "source_path": "/tmp/a.png"}],
            }
        ),
        encoding="utf-8",
    )

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/")
    assert resp.status_code == 200
    assert "p1" in resp.text
    assert "Chal negro" in resp.text


def test_product_detail_page_renders_media_and_attributes(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "p1"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(
            {
                "product_key": "p1",
                "product_type": "shawl",
                "status": "active",
                "localized_texts": {"title": {"es-CL": "Chal negro"}},
                "attributes": {"main_material": {"value": "acrylic", "raw_value": "acrylic"}},
                "media_assets": [{"variant_key": "negro", "sub_role": "hero", "source_path": "/tmp/a.png"}],
            }
        ),
        encoding="utf-8",
    )

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    resp = client.get("/products/p1")
    assert resp.status_code == 200
    assert "main_material" in resp.text
    assert "negro" in resp.text
```

**Step 2: Run tests to verify they fail**

Run:

```bash
python -m pytest tests/test_browser_pages.py -q
```

Expected: FAIL because page routes and templates do not exist.

**Step 3: Implement page routes and templates**

In `routes_pages.py` implement:

- `GET /`
- `GET /products/{product_key}`

Page behavior:

- `/` renders catalog cards grouped by `product_type`
- `/products/{product_key}` renders:
  - summary
  - style tabs
  - variant tabs
  - hero image
  - detail image strip
  - localized texts
  - attributes
  - origin/source info
  - folded diagnostics section

In `styles.css` add minimal but clear styling:

- two-pane detail layout
- image gallery emphasis
- compact metadata panels

Do not add client-side framework logic. Use server-rendered HTML and light progressive enhancement only if needed.

**Step 4: Run tests to verify they pass**

Run:

```bash
python -m pytest tests/test_browser_pages.py -q
```

Expected: PASS

**Step 5: Commit**

```bash
git add product-core/app-src/src/product_core_app/web product-core/app-src/tests/test_browser_pages.py
git commit -m "feat: add product browser pages"
```

If git metadata is unavailable, skip commit and continue.


### Task 7: Add browser cache and runtime directories

**Files:**
- Modify: `product-core/app-src/src/product_core_app/config.py`
- Create: `product-core/app-src/src/product_core_app/services/cache_service.py`
- Modify: `product-core/app-src/src/product_core_app/services/catalog_service.py`
- Modify: `product-core/app-src/src/product_core_app/services/product_read_model_service.py`
- Create: `product-core/app-src/tests/test_cache_service.py`

**Step 1: Write the failing cache tests**

```python
import json
from pathlib import Path

from product_core_app.config import AppConfig
from product_core_app.services.cache_service import BrowserCacheService


def test_catalog_cache_round_trip(tmp_path: Path) -> None:
    cache = BrowserCacheService(AppConfig(workspace_dir=tmp_path))
    payload = {"items": [{"product_key": "p1"}]}
    cache.write_catalog_index(payload)
    assert cache.read_catalog_index() == payload


def test_read_model_cache_invalidates_on_mtime_change(tmp_path: Path) -> None:
    cache = BrowserCacheService(AppConfig(workspace_dir=tmp_path))
    cache.write_product_read_model("p1", {"product_key": "p1"}, source_mtime=10.0)
    assert cache.read_product_read_model("p1", source_mtime=10.0)["product_key"] == "p1"
    assert cache.read_product_read_model("p1", source_mtime=11.0) is None
```

**Step 2: Run tests to verify they fail**

Run:

```bash
python -m pytest tests/test_cache_service.py -q
```

Expected: FAIL because cache service does not exist.

**Step 3: Implement the minimal cache service**

In `cache_service.py` implement:

- `ensure_runtime_dirs()`
- `read_catalog_index()`
- `write_catalog_index(payload: dict[str, object])`
- `read_product_read_model(product_key: str, source_mtime: float)`
- `write_product_read_model(product_key: str, payload: dict[str, object], source_mtime: float)`

Rules:

- cache under `workspace/apps/product-browser/cache/`
- cached payload must include stored source mtime
- mtime mismatch -> treat as cache miss

Update services:

- catalog service may read/write `catalog-index.json`
- product read-model service may read/write per-product cache

Do not make cache mandatory. Cache miss must fall back to live recomputation.

**Step 4: Run tests to verify they pass**

Run:

```bash
python -m pytest tests/test_cache_service.py -q
```

Expected: PASS

**Step 5: Commit**

```bash
git add product-core/app-src/src/product_core_app/services/cache_service.py product-core/app-src/src/product_core_app/config.py product-core/app-src/src/product_core_app/services/catalog_service.py product-core/app-src/src/product_core_app/services/product_read_model_service.py product-core/app-src/tests/test_cache_service.py
git commit -m "feat: add product browser cache"
```

If git metadata is unavailable, skip commit and continue.


### Task 8: Final integration, runbook, and regression coverage

**Files:**
- Modify: `product-core/app-src/README.md`
- Create: `product-core/app-src/tests/test_integration_browser_flow.py`

**Step 1: Write the failing integration test**

```python
import json
from pathlib import Path

from fastapi.testclient import TestClient

from product_core_app.config import AppConfig
from product_core_app.main import create_app


def test_catalog_to_detail_flow(tmp_path: Path) -> None:
    product_dir = tmp_path / "state" / "products" / "shawl-acrylic-black-001"
    product_dir.mkdir(parents=True)
    (product_dir / "product.json").write_text(
        json.dumps(
            {
                "product_key": "shawl-acrylic-black-001",
                "product_type": "shawl",
                "status": "active",
                "localized_texts": {
                    "title": {"es-CL": "Chal negro"},
                    "short_description": {"es-CL": "Descripción"},
                },
                "attributes": {"main_material": {"value": "acrylic", "raw_value": "acrylic"}},
                "media_assets": [{"variant_key": "negro", "sub_role": "hero", "source_path": "/tmp/a.png"}],
            }
        ),
        encoding="utf-8",
    )

    client = TestClient(create_app(AppConfig(workspace_dir=tmp_path)))
    catalog = client.get("/")
    detail = client.get("/products/shawl-acrylic-black-001")

    assert catalog.status_code == 200
    assert detail.status_code == 200
    assert "Chal negro" in detail.text
```

**Step 2: Run the integration test to verify current gaps**

Run:

```bash
python -m pytest tests/test_integration_browser_flow.py -q
```

Expected: FAIL until all pages and routing pieces are correctly wired.

**Step 3: Fix wiring gaps and document usage**

Make any minimal integration fixes required.

Update `README.md` with:

- install instructions
- how to run:

```bash
cd product-core/app-src
uvicorn product_core_app.main:create_app --factory --reload
```

- workspace expectations
- known v1 limitations:
  - no draft view
  - no editing
  - `style` is derived, not canonical

**Step 4: Run the full app test suite**

Run:

```bash
python -m pytest tests -q
```

Expected: PASS

**Step 5: Optional cross-check against real workspace**

Run:

```bash
cd /Users/huangweiding/Documents/CodexProject/mercado-ops/product-core/app-src
uvicorn product_core_app.main:create_app --factory
```

Expected:

- server boots without import errors
- catalog page loads against real `product-core/workspace/state/products`
- detail page renders at least:
  - `shawl-acrylic-black-001`
  - `boxer-nino-8137-001`
  - `cortina-bano-regular`

**Step 6: Commit**

```bash
git add product-core/app-src/README.md product-core/app-src/tests/test_integration_browser_flow.py
git commit -m "feat: complete product browser v1"
```

If git metadata is unavailable, skip commit and continue.
