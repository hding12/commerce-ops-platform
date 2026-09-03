# Hero Image Version Sets

## User behavior

A hero version is one named, complete hero-image set for every current canonical
variant. Creation requires exactly one upload per variant, stores the version as
`inactive`, and does not switch the product. Operators can rename or archive an
inactive version, and can activate a compatible inactive version in one action.

On the first create, the service snapshots the current registered heroes as
`Initial current heroes` and activates that baseline before storing the uploaded
version. This preserves the visible heroes and protects the original assets from
single-file replacement or removal.

## Data and API

`product.json` stores `hero_version_sets` with `schema_version`,
`active_version_id`, and ordered `versions`. Each version has identity, name,
status, timestamps, and `variant_assets` entries containing
`style_key`, `variant_key`, and `asset_key`. The referenced files remain normal
registered `media_assets` under `media/hero-versions/<version_id>/`.

The App exposes list/create plus rename, activate, and archive under:

```text
/api/products/{product_key}/media/hero-versions
```

Activation validates exact current canonical coverage and registered assets,
updates every canonical hero bucket and compiled projection in memory, runs the
media doctor, then writes `product.json` once. A validation failure cannot cause
a partial variant switch.

## Catalog evolution and safety

The active version must always match the current canonical variants. Historical
inactive or archived versions may become stale after variants are added or
removed; they stay readable and keep their assets bound, but report
`compatible_with_current=false` and cannot be activated. The UI asks the operator
to create a new complete version instead.

Product mutations use an exclusive `fcntl.flock` on `.hero-version.lock` across
read, filesystem work, validation, and write. Failed creates remove only their
own version directory. Uploads stream in 1 MiB chunks, are limited to 20 MiB per
file, reject empty files, and remove temporary files on every failure path.

## Acceptance

From `product-core`:

```bash
cd app-src && ../.venv/bin/python -m pytest -q
cd ../tool-src && ../.venv/bin/python -m pytest -q
cd ../app-src && node --test tests/test_detail_drag_sort.mjs
```

Use `PRODUCT_CORE_WORKSPACE_DIR=/absolute/test/workspace` for manual acceptance;
never point mutation testing at the formal workspace.
