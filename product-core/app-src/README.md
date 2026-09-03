# Product Browser v1

Local product browser and media operations app for `product-core` approved products.

## What It Does

The App has both read and write capabilities.

Read capabilities:

- Browse catalog summaries and facets, search by `product_key`, primary title, or attribute values, and filter by exact `product_type`.
- Inspect product read models, grouped `catalog_structure` media, localized texts, attributes, diagnostics, and source refs.
- Render the catalog and product detail pages, expose a debug-only raw `product.json` view, and serve local image files for the UI.

Write capabilities:

- Add uploaded media assets and replace or remove existing assets.
- Set a media role and reorder assets within a variant role or as an individual asset.
- Manage named, complete-variant hero image versions with create/list/rename/activate/archive; creation is inactive and activation atomically switches the complete set.
- Route media mutations through `core.media_control.service`; supported mutation calls can use dry-run mode where exposed by the API.

The write surface is media-focused. The App does not provide arbitrary editing of product fields or a draft view.

## Runtime Repository And Root Isolation

Each App instance is created with an `AppConfig`. `create_app()` uses its `products_dir` to create one shared `runtime.product_store.CatalogRepository` for that instance. The repository is exposed as `app.state.product_store` and `app.state.catalog_repository`.

`ProductRepository` is a compatibility adapter over that shared catalog repository and is exposed as `app.state.product_repository`. Read routes use the existing app-scoped repository instance, while media mutations use the app-scoped catalog repository. Media delivery builds a registration allowlist from `media_assets.source_path` in products under that same repository root. Paths are normalized with `resolve()` and must remain under that product's `media/` directory; external paths, escaping symlinks, and unregistered paths return a generic 404.

## Quick Start

```bash
cd product-core
uv sync --all-packages
uv run --package product-core-app uvicorn product_core_app.main:create_app --factory --reload
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000).

## Workspace Convention

The default product root is:

- `workspace/state/products/<product_key>/product.json`

`AppConfig.products_dir` is derived from `workspace_dir` as `workspace_dir/state/products`. Product JSON and media mutations stay within the configured product root through the repository and media-control service.

Other runtime files stay outside source code:

- `workspace/apps/product-browser/cache/`
- `workspace/logs/product-browser/`

The workspace root is auto-detected from the repo layout. Override it with:

```bash
export PRODUCT_CORE_WORKSPACE_DIR=/absolute/path/to/product-core/workspace
```

## Package Dependency

`app-src` normally depends on the workspace `product-core` package (`product-core==0.1.0`). The workspace dependency supplies `runtime.product_store` and `core.media_control` through the package installation described in `app-src/pyproject.toml`. Normal App startup does not use `sys.path` or `sys.modules` monkey patching.

## Web Routes

- `/` - catalog page with search and `product_type` filter
- `/products/{product_key}` - product detail page with media controls
- `/healthz` - health check
- `/static` - packaged browser assets

## API Capabilities

- Catalog reads: `/api/catalog` and `/api/catalog/facets` return summaries and available facets.
- Product reads: `/api/products/{product_key}` returns the read model; `/api/products/{product_key}/media` returns grouped media; `/api/products/{product_key}/raw` is available only when the App is created with `AppConfig(debug=True)`.
- Media operations: `/api/products/{product_key}/media/*` supports adding, replacing, removing, role changes, and ordering media assets through multipart or JSON calls as applicable.
- Hero image versions: `/products/{product_key}/media/hero-versions*` supports create/list/rename/activate/archive for named, complete-variant sets; creation is inactive and activation atomically switches the complete set.
- Media delivery: `/api/media-file?path=...` serves an allowed image suffix only when its resolved path exactly matches a `media_assets.source_path` registered by a product in the current App's products root.

`/api/catalog` returns the public summary contract only:

- `product_key`
- `product_type`
- `status`
- `primary_title`
- `hero_asset_path`
- `style_count`
- `variant_count`
- `media_count`
- `updated_at`

Internal search fields are not exposed in the API response.

## Search And Filter Behavior

Catalog search matches:

- `product_key`
- primary title
- `attributes.*.value`

Catalog filter currently supports:

- exact `product_type`

## Cache Behavior

Catalog cache is stored in:

- `workspace/apps/product-browser/cache/catalog-index.json`

It is invalidated when either of these changes:

- max `product.json` mtime across the catalog
- sorted `product_key` set

Per-product read model cache is stored in:

- `workspace/apps/product-browser/cache/read-models/<product_key>.json`

It is invalidated on `product.json` mtime change.

## Known Boundaries And TODOs

- `style` is derived from path segments (`style-<N>`); it is not a canonical product field.
- Browser reads `catalog_structure` from `product.json` as the single authoritative hierarchy.
- Missing or invalid `catalog_structure` returns a structure error page or API error, not a broken product view.
- Run `product structure rebuild --all` in tool-src to backfill historical products.
- `/api/products/{product_key}/raw` is not available in the default production-like boot path.
- Media delivery now uses a registration path allowlist and returns a generic 404 for unregistered paths, including existing files, so the endpoint does not disclose file existence.
- TODO: the allowlist currently scans every product JSON on each media request; add an invalidated per-root registration cache if catalog size or request volume makes this scan expensive.
- TODO: keep the allowlist cache synchronized with media mutations and external edits to product JSON when that cache is introduced.

## Testing Boundary

App and repository tests use pytest temporary roots such as `tmp_path`, create their product and media fixtures there, and pass those roots through `AppConfig(workspace_dir=...)`. Tests must never use formal or production product data as a write target. Keep official data outside test setup and mutation paths.

## Related Docs

- [Usage Manual](./USAGE.md)
- [Hero Image Version Sets](../docs/guides/hero-image-version-sets.md)
- [Design Spec](../docs/superpowers/specs/2026-07-03-product-browser-design.md)

The workspace test command is:

```bash
uv run --package product-core-app pytest app-src/tests
```
