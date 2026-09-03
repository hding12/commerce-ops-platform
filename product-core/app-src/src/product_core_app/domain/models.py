"""Domain models for the product browser."""
from __future__ import annotations

from typing import Any


# Typed structures (used as dicts for simplicity in v1)
# CatalogItem: {product_key, product_type, status, primary_title,
#               hero_asset_path, style_count, variant_count, media_count, updated_at}
# ProductReadModel: {product_key, product_type, status, summary, texts,
#                    attributes, styles[], diagnostics, source_refs}
# StyleGroup: {style_key, variants[]}
# VariantGroup: {variant_key, hero_assets[], detail_assets[]}
# MediaAssetView: {source_path, sub_role, variant_key}
