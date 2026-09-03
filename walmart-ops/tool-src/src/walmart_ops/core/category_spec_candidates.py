from __future__ import annotations

from typing import Any

from walmart_ops.core.category_search import _flatten_taxonomy
from walmart_ops.runtime.spec_cache import SpecCache


# ── Built-in fallback mapping: internal product_type → Walmart category/spec ──
# Used when no taxonomy cache is available.  These are manually curated
# mappings for common product types.  Each entry:
#   (product_type_keyword, title_keywords, category_path, product_type, spec_version)
_FALLBACK_MAPPING: list[tuple[list[str], list[str], str, str, str]] = [
    # Bath
    (["shower-curtain", "shower_curtain", "bathroom-accessory"],
     ["shower", "curtain", "cortina", "baño", "ducha", "bath"],
     "Home > Bath > Shower Curtains", "SHOWER_CURTAIN", "1.0"),
    (["towel", "bath-towel"],
     ["towel", "toalla", "bath"],
     "Home > Bath > Towels", "TOWEL", "1.0"),
    # Home Decor
    (["blanket", "throw"],
     ["blanket", "throw", "manta", "frazada", "cobija"],
     "Home > Home Decor > Blankets & Throws", "BLANKET", "3.0"),
    (["pillow", "cushion"],
     ["pillow", "cushion", "almohada", "cojín"],
     "Home > Home Decor > Pillows & Cushions", "PILLOW", "1.0"),
    (["rug", "mat"],
     ["rug", "mat", "alfombra", "tapete"],
     "Home > Home Decor > Rugs & Mats", "RUG", "1.0"),
    (["curtain", "drape"],
     ["curtain", "drape", "cortina", "cortinaje"],
     "Home > Home Decor > Curtains & Drapes", "CURTAIN", "1.0"),
    # Apparel
    (["shawl", "scarf", "wrap"],
     ["shawl", "scarf", "wrap", "chal", "bufanda", "chalina"],
     "Clothing > Scarves & Wraps", "SHAWL", "4.2"),
    (["sweatshirt", "hoodie", "sweater"],
     ["sweatshirt", "hoodie", "sweater", "polerón", "buzo", "sudader"],
     "Clothing > Sweatshirts & Hoodies", "SWEATSHIRT", "4.1"),
    (["shirt", "blouse"],
     ["shirt", "blouse", "camisa", "blusa", "polera"],
     "Clothing > Shirts & Blouses", "SHIRT", "4.1"),
    (["jacket", "coat"],
     ["jacket", "coat", "chaqueta", "abrigo", "cazadora"],
     "Clothing > Jackets & Coats", "JACKET", "1.0"),
    (["pant", "trouser", "jean"],
     ["pant", "trouser", "jean", "pantalón", "vaquer"],
     "Clothing > Pants & Jeans", "PANT", "1.0"),
    # Accessories
    (["hat", "cap"],
     ["hat", "cap", "gorro", "sombrero", "gorra"],
     "Accessories > Hats & Caps", "HAT", "1.0"),
    (["belt"],
     ["belt", "cinturón", "correa"],
     "Accessories > Belts", "BELT", "1.0"),
    (["bag", "backpack"],
     ["bag", "backpack", "mochila", "bolso", "cartera"],
     "Accessories > Bags & Backpacks", "BAG", "1.0"),
    # Kitchen
    (["kitchen-tool", "kitchen-gadget", "cooking"],
     ["kitchen", "cook", "cocina", "kitchen"],
     "Home > Kitchen > Kitchen Tools & Gadgets", "KITCHEN_TOOL", "1.0"),
    (["container", "storage"],
     ["container", "storage", "almacenamiento", "contenedor", "tupper"],
     "Home > Kitchen > Food Storage", "FOOD_STORAGE", "1.0"),
    # Bath Mats / Toilet Cover
    (["cubre_wc", "cubre-wc", "toilet-cover", "toilet-mat", "bath-mat"],
     ["cubre", "wc", "baño", "alfombra", "toilet", "bath", "mat"],
     "Home > Home Decor > Rugs & Mats", "RUG", "1.0"),
    # Cleaning Wipes
    (["cleaning-wipes", "cleaning_wipes", "kitchen-wipes", "kitchen_towel"],
     ["toallitas", "limpiadora", "cocina", "cleaning", "wipe", "kitchen"],
     "Home > Kitchen > Kitchen Tools & Gadgets", "KITCHEN_TOOL", "1.0"),
    # Leggings
    (["leggings", "legging"],
     ["leggings", "legging", "calza", "pantalón", "pant", "tight"],
     "Clothing > Pants & Jeans", "PANT", "1.0"),
    # Sleepwear / Pajamas
    (["pijamas-mujer-polar", "pajama", "sleepwear", "pijama"],
     ["pijama", "polar", "pajama", "sleep", "conjunto", "pyjama"],
     "Clothing > Sleepwear & Loungewear", "SLEEPWEAR", "1.0"),
    # Poncho / Cape
    (["poncho", "cape"],
     ["poncho", "cape", "wrap", "chal"],
     "Clothing > Scarves & Wraps", "SHAWL", "1.0"),
    # Girls Briefs / Underwear
    (["girls_briefs", "girls-underwear", "children-underwear"],
     ["calzón", "niña", "niño", "underwear", "brief", "algodón", "cotton"],
     "Clothing > Underwear & Hosiery", "UNDERWEAR", "1.0"),
]


def _match_fallback_mapping(
    product_type: str, title: str, facts: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Match product_type and title against the built-in fallback mapping table.

    Returns a scored list of candidates with real Walmart category/spec values.
    """
    facts = facts or {}
    product_type_lower = product_type.lower().strip() if product_type else ""
    title_lower = title.lower().strip() if title else ""
    title_words = set(title_lower.split()) if title_lower else set()
    fact_values: list[str] = []
    for key in ("likely_product_form", "main_material", "size_scheme_hint"):
        val = facts.get(key)
        if val and isinstance(val, str):
            fact_values.append(val.lower())

    scored: list[dict[str, Any]] = []
    for pt_keywords, title_keywords, cat_path, wmt_pt, spec_ver in _FALLBACK_MAPPING:
        score = 0
        explanations: list[str] = []

        # Exact product_type match
        if product_type_lower and product_type_lower in pt_keywords:
            score += 100
            explanations.append(f"exact product_type '{product_type_lower}' match")

        # Title keyword match
        if title_words:
            for kw in title_keywords:
                if kw in title_words or any(kw in tw for tw in title_words):
                    score += 40
                    explanations.append(f"title keyword '{kw}' matched")
                    break

        # Fact hint match
        for fv in fact_values:
            for kw in title_keywords:
                if kw in fv or fv in kw:
                    score += 20
                    explanations.append(f"fact hint matched '{kw}'")
                    break
            else:
                continue
            break

        if score > 0:
            scored.append({
                "category_id": f"(mapped:{wmt_pt.lower()})",
                "category_path": cat_path,
                "product_type": wmt_pt,
                "spec_version": spec_ver,
                "score": score,
                "score_explanation": "; ".join(explanations),
            })

    scored.sort(key=lambda c: c["score"], reverse=True)
    return scored[:10]


def build_category_spec_candidates(
    store_key: str,
    environment: str | None = None,
    workspace_dir: str | None = None,
    product_type: str = "",
    title: str = "",
    facts: dict[str, Any] | None = None,
    channel_hints: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a list of candidate category+spec entries from cached taxonomy.

    Uses **only** cached taxonomy/spec data — never calls live taxonomy
    endpoints. If no taxonomy cache exists, falls back to
    ``channel_hints.category_path_hint`` to produce a single fallback
    candidate so the flow is not dead-ended for upstream operators.

    Args:
        store_key: Walmart store key.
        environment: Optional environment (sandbox/production).
        workspace_dir: Override workspace root.
        product_type: Internal product type from channel input.
        title: Projected title (used for keyword matching).
        facts: Raw facts dict (used for fact-based hint scoring).
        channel_hints: Channel hints dict (used for fallback when no cache).

    Returns:
        A dict matching the ``category_spec_candidates`` contract:
        - ``status``: "pending_confirmation" or "unresolved"
        - ``query_basis``: the input data used for searching
        - ``candidates``: ranked list of candidates
        - ``confirmed``: None (always — confirmation is a separate step)
    """
    facts = facts or {}
    channel_hints = channel_hints or {}

    query_basis: dict[str, Any] = {
        "product_type": product_type,
        "title": title,
        "facts_keys": list(facts.keys()),
        "category_path_hint": channel_hints.get("category_path_hint"),
    }

    # Load cached taxonomy — no live calls
    cache = SpecCache(store_key, environment, workspace_dir)
    if not cache.taxonomy_exists():
        # Fallback: use built-in product_type→Walmart category/spec mapping.
        # This produces real Walmart category_path, product_type, and
        # spec_version values when no taxonomy cache is available.
        candidates = _match_fallback_mapping(product_type, title, facts)

        # If the mapping produced no matches but category_path_hint exists,
        # generate a hint-based candidate with real spec from mapping.
        cat_hint = channel_hints.get("category_path_hint", "")
        if not candidates:
            if cat_hint:
                candidates.append({
                    "category_id": "(from hint)",
                    "category_path": cat_hint,
                    "product_type": "",
                    "spec_version": "",
                    "score": 50,
                    "score_explanation": (
                        "fallback — no cached taxonomy or mapping match; "
                        "hint used, but spec needs manual binding"
                    ),
                })
            else:
                candidates.append({
                    "category_id": "(no match)",
                    "category_path": "",
                    "product_type": "",
                    "spec_version": "",
                    "score": 0,
                    "score_explanation": (
                        "no cached taxonomy, no mapping match, "
                        "no category_path_hint — manual entry required"
                    ),
                })

        return {
            "status": "pending_confirmation",
            "query_basis": query_basis,
            "candidates": candidates,
            "confirmed": None,
        }

    taxonomy = cache.read_taxonomy()
    flat = _flatten_taxonomy(taxonomy)

    # Filter to nodes that have product_type + spec_version (actionable)
    actionable = [
        entry for entry in flat
        if entry.get("product_type") and entry.get("spec_version")
        and entry.get("category_id")
    ]

    if not actionable:
        return {
            "status": "unresolved",
            "query_basis": query_basis,
            "candidates": [],
            "confirmed": None,
        }

    # ── Score each candidate ───────────────────────────────────────────
    product_type_lower = product_type.lower().strip() if product_type else ""
    title_lower = title.lower().strip() if title else ""
    title_words = set(title_lower.split()) if title_lower else set()

    # Extract fact hints for scoring
    fact_values: list[str] = []
    for key in ("likely_product_form", "main_material", "size_scheme_hint"):
        val = facts.get(key)
        if val and isinstance(val, str):
            fact_values.append(val.lower())

    scored: list[dict[str, Any]] = []
    for entry in actionable:
        score = 0
        explanations: list[str] = []
        pt = (entry.get("product_type") or "").lower()
        name = (entry.get("name") or "").lower()
        path = (entry.get("path") or "").lower()

        # 1. Exact product_type match (highest)
        if product_type_lower and pt == product_type_lower:
            score += 100
            explanations.append(f"exact product_type '{pt}' match")

        # 2. Substring product_type match
        elif product_type_lower and product_type_lower in pt:
            score += 80
            explanations.append(f"product_type contains '{product_type_lower}'")

        # 3. Title word overlap with category name (with substring matching)
        if title_words:
            name_lower = (entry.get("name") or "").lower()
            for tw in title_words:
                if tw in name_lower:
                    bonus = 25
                    score += bonus
                    explanations.append(f"title term '{tw}' in name")
                    break  # one bonus per term group

        # 4. Title word overlap with category path
        if title_words:
            path_lower = (entry.get("path") or "").lower()
            for tw in title_words:
                if tw in path_lower:
                    bonus = 10
                    score += bonus
                    explanations.append(f"title term '{tw}' in path")
                    break

        # 5. Fact hint overlap with category name
        for fv in fact_values:
            name_lower = (entry.get("name") or "").lower()
            for fw in fv.split():
                if len(fw) > 2 and fw in name_lower:
                    score += 15
                    explanations.append(f"fact hint '{fw}' in name")
                    break

        if score > 0:
            scored.append({
                "category_id": entry["category_id"],
                "category_path": entry["path"],
                "product_type": entry["product_type"],
                "spec_version": entry["spec_version"],
                "score": score,
                "score_explanation": "; ".join(explanations),
            })

    # Sort by score descending
    scored.sort(key=lambda c: c["score"], reverse=True)

    # Cap at top 10
    candidates = scored[:10]

    status = "pending_confirmation" if candidates else "unresolved"

    return {
        "status": status,
        "query_basis": query_basis,
        "candidates": candidates,
        "confirmed": None,
    }
