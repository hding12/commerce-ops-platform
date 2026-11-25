"""Stable colour-media identity; size never participates."""
from __future__ import annotations
import hashlib
import json


def media_group_id(style_id: str, variant: object) -> str:
    dims = variant.dimensions
    # Distinct explicitly dimensionless variants must not be silently merged.
    identity = [style_id, dims.color, variant.variant_id if dims.is_empty else None]
    return 'mg-' + hashlib.sha256(json.dumps(identity, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def product_media_groups(product: object) -> dict[str, str]:
    """Resolve against the supplied revision, never a newer product snapshot."""
    return {variant.variant_id: media_group_id(style.style_id, variant)
            for style in product.styles if style.status.value == "active"
            for variant in style.variants if variant.status.value == "active"}
