# Paris Channel Input Contract

> 定义 product-core → paris-ops 的渠道输入契约。
> 当 `product-core export channel-input --channel paris` 执行时，输出 payload 的字段合约。

## Overview

Paris 渠道输入 payload 是 `paris-ops catalog build-create` 的输入。  
包含商品核心数据、本地化文本、媒体资产、类目结构和 Paris 颜色映射。

## Payload Structure

```json
{
  "channel": "paris",
  "product_key": "string",
  "product_type": "string",
  "catalog_model": { ... },
  "catalog_structure": { ... },
  "source_product_path": "/path/to/product.json",
  "exported_at": "2026-07-12T10:00:00+08:00",
  "localized_texts": { ... },
  "title_debug": { ... },
  "detail_content": { ... },
  "detail_debug": { ... },
  "facts": { ... },
  "media_assets": [ ... ],
  "variant_candidates": [ ... ],
  "channel_hints": { ... },
  "channel_mappings": {
    "paris": { ... }
  }
}
```

## Required Fields

| Field | Type | Description |
|-------|------|-------------|
| `channel` | string | Always `"paris"` |
| `product_key` | string | Unique product identifier |
| `product_type` | string | Product type key (e.g. `"shawl"`) |
| `catalog_model` | dict | Canonical model with styles/colors/sizes hierarchy |
| `catalog_structure` | dict | Compiled structure projection |
| `localized_texts` | dict | Multilingual title, short_description, title_full |
| `detail_content` | dict | PDP copy — pdp_summary, feature_bullets, etc. |
| `media_assets` | list | Registered media with asset_key, source_path, roles |
| `channel_mappings` | dict | **Must contain `paris` key** |
| `channel_mappings.paris.classification` | dict | Must contain `family_id` and `category_id` — missing or empty → export fail-fast |
| `channel_mappings.paris.classification.family_id` | string | Non-empty Paris family UUID; build-create reads directly, no registry lookup |
| `channel_mappings.paris.classification.category_id` | string | Non-empty Paris category UUID; build-create reads directly, no registry lookup |
| `facts` | dict | Sale_format, units_per_pack, and attribute values |
| `source_product_path` | string | Absolute path to original `product.json` |
| `exported_at` | string | ISO-8601 timestamp with timezone |

## `channel_mappings.paris` Structure

```json
{
  "color_mapping_version": "1",
  "color_options_snapshot": { ... },
  "classification": {
    "family_id": "uuid-of-paris-family",
    "category_id": "uuid-of-paris-category",
    "family_name": "Accesorios vestuario",
    "category_name": "Shawls",
    "source": "operator"
  },
  "styles": [
    {
      "style_key": "style-1",
      "colors": [
        {
          "color_key": "azul",
          "color_label": "azul",
          "paris_color_mapping": {
            "status": "mapped|needs_review|unmapped|stale",
            "selected": {
              "option_id": "paris_option_uuid",
              "label": "Azul Marino"
            },
            "confidence": 0.89,
            "reason": "palette_blue_dominant + color_label_azul",
            "candidates": [...],
            "analysis": {...},
            "inference": {
              "engine": "local-llm",
              "model": "local-model-id",
              "inferred_at": "2026-07-08T10:05:00+08:00"
            }
          }
        }
      ]
    }
  ]
}
```

### Validation Rules

### classification

- `channel_mappings.paris.classification` must exist as a dict
- `classification.family_id` must be a non-empty string (Paris family UUID)
- `classification.category_id` must be a non-empty string (Paris category UUID)
- Missing or empty → `export` raises `ExportChannelInputError`, `build-create` raises `ValueError`

1. `channel_mappings` **must** exist in the exported payload
2. `channel_mappings.paris` **must** exist
3. `channel_mappings.paris.styles` **must** be a non-empty list
4. Each style entry **must** have a non-empty `style_key`
5. Each style entry **must** have a non-empty `colors` list
6. Each color entry **should** have `paris_color_mapping` with `selected.option_id`

## Color Representation

Paris 平台要求颜色通过固定 option ID 表达，不能自定义颜色值。  
颜色映射数据存储在 `channel_mappings.paris.styles[].colors[].paris_color_mapping`。

### `catalog_model` Alignment

`channel_mappings.paris.styles[].colors[]` 与 `catalog_model.styles[].colors[]`  
按 `(style_key, color_key)` 对齐：

| catalog_model | channel_mappings.paris |
|---------------|----------------------|
| `styles[].style_key` | `styles[].style_key` |
| `styles[].colors[].color_key` | `styles[].colors[].color_key` |
| `styles[].colors[].color_label` | `styles[].colors[].color_label` |
| (color semantics) | `colors[].paris_color_mapping.selected.option_id` |

### 使用示例

当 `catalog_model` 中有颜色 `"azul"` 时，必须在 `channel_mappings.paris` 中有对应的：

```json
{
  "color_key": "azul",
  "paris_color_mapping": {
    "selected": {
      "option_id": "d290f1ee-6c54-4b01-90e6-d701748f0851",
      "label": "Azul Marino"
    }
  }
}
```

如果缺少对应项，`export channel-input` 会抛出 `ExportChannelInputError`。

## `catalog_model` Structure

```json
{
  "schema_version": "2",
  "styles": [
    {
      "style_key": "style-1",
      "style_label": "Style 1",
      "colors": [
        {
          "color_key": "azul",
          "color_label": "Azul",
          "sort_order": 1,
          "hero_asset_keys": ["asset_abc"],
          "detail_asset_keys": ["asset_def"],
          "sizes": [
            {
              "size_key": "m",
              "variant_key": "azul-m",
              "axes": {
                "color": "Azul",
                "size": "M"
              },
              "ean": "1234567890123",
              "hero_asset_keys": [],
              "detail_asset_keys": []
            }
          ]
        }
      ]
    }
  ]
}
```

## `facts` Fields

```json
{
  "sale_format": "unit",
  "units_per_pack": 1,
  "main_material": "acrylic",
  "color": "black",
  ...
}
```

- `sale_format` and `units_per_pack` are always present
- Attribute values are included by key name
- `raw_user_description` is excluded

## Media Assets Contract

```json
[
  {
    "asset_key": "asset_abc123",
    "source_path": "/absolute/path/to/product/media/hero.png",
    "roles": ["hero"],
    "variant_key": "azul",
    "sub_role": "hero"
  }
]
```

Each asset has:
- `asset_key` — stable hash-derived or explicit
- `source_path` — absolute filesystem path
- `roles` — role tags (e.g. `["hero"]`)
- `variant_key` — optional, which variant this belongs to
- `sub_role` — `"hero"`, `"detail"`, or `"size_chart"`

## Excluded Fields

The following product fields are **not** included in the Paris export:
- `raw_user_description` (filtered from `facts`)
- Internal processing metadata
- LLM inference raw outputs (only `title_debug`/`detail_debug` summaries)

## `paris_compiled_attributes` — Pre-compiled Attribute Block

The `paris_compiled_attributes` block is injected into `channel_mappings.paris` during export.
It separates resolved attributes (with real Paris UUIDs) from unresolved attributes
(which need registry resolution via `catalog resolve-uuids`).

### Resolved Attributes

```json
{
  "product_attributes": [
    {"id": "705bb298-6558-425c-9a4c-3e1b65c73060", "value": "white", "type": "option"}
  ],
  "variant_attribute_schemas": [
    {"axis": "color", "attribute_id": "705bb298-6558-425c-9a4c-3e1b65c73060"}
  ]
}
```

Only attributes with a known real Paris UUID (currently: **color**) appear here.
Each entry has an `id` (real UUID) and the corresponding value.

### Unresolved Attributes

```json
{
  "unresolved_product_attributes": [
    {"source_key": "brand", "value": "Genérica", "type": "text"},
    {"source_key": "model", "value": "80pcs", "type": "text"},
    {"source_key": "main_material", "value": "nonwoven", "type": "text"}
  ],
  "unresolved_variant_attribute_schemas": [
    {"axis": "size", "source_key": "size"}
  ]
}
```

Unresolved attributes carry a `source_key` (the fact key name from product-core) instead of an `id`.
These must be resolved via `catalog resolve-uuids` before `catalog build-create` will accept the input.

### Full Block Shape

```json
{
  "product_attributes": [...],
  "variant_attribute_schemas": [...],
  "unresolved_product_attributes": [...],
  "unresolved_variant_attribute_schemas": [...],
  "compiled_at": "2026-07-12T10:00:00+08:00",
  "compiler": "product-core export channel-input --channel paris"
}
```

## Error States

| Condition | Error |
|-----------|-------|
| Channel not `"paris"` | N/A — but non-paris won't validate paris fields |
| Missing `channel_mappings` | `ExportChannelInputError: channel_mappings missing from product` |
| Missing `channel_mappings.paris` | `ExportChannelInputError: channel_mappings.paris missing` |
| Empty `styles` list | `ExportChannelInputError: channel_mappings.paris.styles is empty` |
| Style missing `style_key` | `ExportChannelInputError: ... missing 'style_key'` |
| Style has no colors | `ExportChannelInputError: ... has no colors` |
| Missing `catalog_structure` | `CatalogStructureError` (for all channels) |
