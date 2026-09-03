# Product Attribute Operations Guide (2026-07-09)

## Overview

This guide covers operational procedures for managing product attributes
(`brand`, `model`, `secondary_material`, etc.) during intake, patch, and
historical repair workflows.

## 1. New Product Intake SOP

### Before intake, confirm these minimum facts

| Slot                  | Required? | Notes |
|-----------------------|-----------|-------|
| `sale_format`         | Always    | From CLI argument |
| `units_per_pack`      | Always    | From CLI argument |
| `images` / `--media-json` | Always | At least one image |
| `target_gender`       | Per type  | Check product_type config |
| `main_material`       | Per type  | Check product_type config |
| `color_or_colors`     | Per type  | Check product_type config |
| `raw_user_description`| Always    | From CLI argument |
| `brand`               | Per type  | Brand rule below |
| `model`               | Per type  | Model rule below |
| `secondary_material`  | Optional  | Fill only with evidence |

### Brand rule

- If the supplier provides a clear brand name, use it as-is.
- If no clear brand exists and `"generic"` is allowed by policy, use
  **"Genérica"** (Spanish) or the corresponding generic label.
- If unsure whether a brand name is valid, **block intake** — do not
  fabricate a brand.
- Brand must enter the product type contract (`required_slots` + `allowed_text_fields`).
  It must NOT float as an ad-hoc `--fact` entry.

### Model rule

- Use the stable product name that identifies the model (e.g. `"Classic Fit"`,
  `"Deportivo 3000"`).
- Do NOT use promotional copy, seasonal marketing terms, or flash sale names.
- If the product has no distinct model identifier, use the color_label or a
  stable descriptive value that identifies the variant (e.g. `"Negro"`).
  Empty strings are NOT accepted by intake validation — model is a required slot.
- Model must be declared in the product type config, same as brand.

### Secondary material rule

- Fill `secondary_material` only when there is explicit evidence (packaging,
  supplier spec sheet, or reliable product description).
- Never fabricate a secondary material.
- This field remains **optional** — it must NOT be promoted to `required_slots`
  unless business policy changes.

## 2. Historical Product Repair SOP

### When to patch

Patches are for **approved** products only. Never patch a draft.

Common scenarios:
1. Brand missing or incorrect
2. Model missing or incorrect
3. Secondary material correction
4. Field-level corrections after review

### Patch path format

```
attributes.<field_name>.value
```

Both `value` and `raw_value` are auto-created when the field is declared in
the product type's `allowed_text_fields` or `allowed_image_fields`.

### Example: leggings-spandex-black-001

Product key: `leggings-spandex-black-001`
Product type: `leggings` (calza / 打底裤)

#### Check current attributes

```bash
# View current product attributes (read product.json directly)
cat ../workspace/state/products/leggings-spandex-black-001/product.json | python3 -m json.tool | grep -A6 '"attributes"'
```

Note: Product JSON is at `workspace/state/products/<product-key>/product.json`. You can
also run `product-core product model validate --product-key <key>` to check the model
structure.

#### Dry-run: add brand

```bash
python3 -m src.cli.main product patch --product-key leggings-spandex-black-001 \
  --set attributes.brand.value="Genérica" \
  --patched-by ops-review \
  --dry-run
```

Expected diff:
```
attributes.brand.value: (missing) → "Genérica"
```

#### Apply: add brand

```bash
python3 -m src.cli.main product patch --product-key leggings-spandex-black-001 \
  --set attributes.brand.value="Genérica" \
  --patched-by ops-review
```

This creates both `attributes.brand.value` and `attributes.brand.raw_value`
(automatically synced).

#### Dry-run: add model

```bash
python3 -m src.cli.main product patch --product-key leggings-spandex-black-001 \
  --set attributes.model.value="Spandex Black" \
  --patched-by ops-review \
  --dry-run
```

#### Apply: add model

```bash
python3 -m src.cli.main product patch --product-key leggings-spandex-black-001 \
  --set attributes.model.value="Spandex Black" \
  --patched-by ops-review
```

#### Correct secondary material (only with evidence)

```bash
python3 -m src.cli.main product patch --product-key leggings-spandex-black-001 \
  --set attributes.secondary_material.value="elastane" \
  --patched-by ops-review
```

#### Correct brand (if wrong)

```bash
python3 -m src.cli.main product patch --product-key leggings-spandex-black-001 \
  --set attributes.brand.value="Nike" \
  --patched-by ops-review
```

Note: `raw_value` is auto-synced to match `value` when a new attribute is created.
Separate `raw_value` patching is not supported — patch `value` only, and
`raw_value` is kept in sync automatically.

### Important: secondary_material is NOT forced

`secondary_material` is an **optional slot** for `leggings`. Do NOT add it to
`required_slots`. The requirement for `brand` and `model` does NOT imply that
`secondary_material` becomes required.

### What to do when a field is not in the product type schema

If the field is NOT listed in `allowed_text_fields` or `allowed_image_fields`
for the product type, the patch will be rejected with:

```
Cannot patch 'attributes.foo.value': attribute 'foo' is not declared
in the 'leggings' schema.
```

To add a new field, first update the product type JSON config to include it
in `allowed_text_fields` (for text) or `allowed_image_fields` (for image-derived
attributes), then retry the patch.

## 3. Design Rule

**Business-critical fields must not float as ad-hoc `--fact` entries.**
They must enter the product type contract:

1. Declare in `required_slots`
2. Declare in `allowed_text_fields` or `allowed_image_fields`
3. The generic intake validation in `intake.py` automatically enforces
   the requirement — no code changes needed per new field.

## 4. Batch repair pattern

For multi-product attribute corrections, script the patch commands:

```bash
for key in leggings-spandex-black-001 leggings-sport-red-002; do
  python3 -m src.cli.main product patch --product-key "$key" \
    --set attributes.brand.value="Genérica" \
    --set attributes.model.value="Basic" \
    --patched-by ops-batch
done
```
