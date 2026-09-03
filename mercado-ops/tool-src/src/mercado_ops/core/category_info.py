from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mercado_ops.meli.category_api import fetch_category, fetch_category_attributes
from mercado_ops.runtime.publish_draft_store import read_draft, write_draft


class CategoryInfoError(Exception):
    """Raised when category info query fails."""


@dataclass
class CategoryInfoRequest:
    store_key: str
    workspace_dir: str | None = None
    category_id: str | None = None
    search: str | None = None
    save: str | None = None


def _categorize_attributes(
    attrs: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """Split attributes into required, variation, optional, non_modifiable."""
    result: dict[str, list[dict[str, Any]]] = {"required": [], "variation": [], "optional": [], "non_modifiable": []}
    for attr in attrs:
        tags = attr.get("tags", {})
        item = {"id": attr["id"], "name": attr.get("name", "")}
        if tags.get("allow_variations") or tags.get("variation_attribute"):
            result["variation"].append(item)
        if tags.get("required"):
            result["required"].append(item)
        elif not tags.get("read_only") and not tags.get("non_modifiable"):
            result["optional"].append(item)
        if tags.get("read_only") or tags.get("non_modifiable"):
            result["non_modifiable"].append(item)
    return result


DOMAIN_SIZE_CHART_MAP = {
    "MLC-PONCHOS": {"required": ["CHEST_CIRCUMFERENCE"]},
    "MLC-LEGGINGS": {"required": ["WAIST_CIRCUMFERENCE", "HIP_CIRCUMFERENCE"]},
    "MLC-PANTIES": {"required": ["WAIST_CIRCUMFERENCE"]},
    "MLC-PAJAMAS": {"required": []},
}


def _search_category_tree(
    search: str, ws_dir: Path, store_key: str, max_depth: int = 5,
) -> str | None:
    """Recursively search category tree for a matching category. Returns category_id or None."""
    from mercado_ops.meli.api_client import meli_get

    def _walk(cats: list[dict[str, Any]], depth: int) -> str | None:
        if depth > max_depth:
            return None
        for cat in cats:
            name = cat.get("name", "")
            if search.lower() in name.lower():
                return cat["id"]
        # No match at this level — recurse into children
        for cat in cats:
            try:
                data = meli_get(f"/categories/{cat['id']}", ws_dir, store_key)
                children = data.get("children_categories", [])
                if children:
                    result = _walk(children, depth + 1)
                    if result:
                        return result
            except Exception:
                continue
        return None

    top_cats = meli_get("/sites/MLC/categories", ws_dir, store_key)
    if not isinstance(top_cats, list):
        return None
    return _walk(top_cats, depth=0)


def run_category_info(request: CategoryInfoRequest) -> dict[str, Any]:
    cat_id = request.category_id

    # If search by name, recursively walk category tree
    if not cat_id and request.search:
        ws_dir = Path(request.workspace_dir) if request.workspace_dir else Path.cwd()
        cat_id = _search_category_tree(request.search, ws_dir, request.store_key)
        if not cat_id:
            raise CategoryInfoError(
                f"No category matches '{request.search}'. "
                "Try using --category-id instead."
            )

    if not cat_id:
        raise CategoryInfoError("Either --category-id or --search is required")

    ws_dir = Path(request.workspace_dir) if request.workspace_dir else Path.cwd()
    cat_data = fetch_category(cat_id, ws_dir, request.store_key)
    attrs = fetch_category_attributes(cat_id, ws_dir, request.store_key)

    domain_id = cat_data.get("settings", {}).get("domain_id", "")
    settings = cat_data.get("settings", {})

    # Extract COLOR values
    color_values: list[dict[str, str]] = []
    for attr in attrs:
        if attr["id"] == "COLOR":
            color_values = [
                {"value_id": v.get("id", ""), "name": v.get("name", "")}
                for v in attr.get("values", [])
            ]

    result = {
        "category_id": cat_id,
        "name": cat_data.get("name"),
        "domain_id": domain_id,
        "path_from_root": [c["name"] for c in cat_data.get("path_from_root", [])],
        "settings": {
            "max_pictures_per_item": settings.get("max_pictures_per_item"),
            "max_variations_allowed": settings.get("max_variations_allowed"),
            "min_price": settings.get("minimum_price"),
        },
        "attributes": _categorize_attributes(attrs),
        "attributes_full": attrs,  # complete raw attribute metadata for dimension attribute building
        "color_values": color_values,
        "requires_size_chart": domain_id in DOMAIN_SIZE_CHART_MAP,
    }

    # Optional save to file
    if request.save:
        import json
        save_path = Path(request.save)
        save_path.parent.mkdir(parents=True, exist_ok=True)
        save_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    # Auto-save to publish draft if category_id matches a draft
    draft_dir = ws_dir / "state" / request.store_key / "publish-drafts"
    if draft_dir.exists():
        for draft_file in draft_dir.iterdir():
            if draft_file.suffix == ".json":
                try:
                    import json
                    draft = json.loads(draft_file.read_text(encoding="utf-8"))
                except Exception as e:
                    logger.warning("category-info: skip unreadable draft %s: %s", draft_file.name, e)
                    continue
                draft_cat = draft.get("category_id")
                if draft_cat == cat_id or (draft_cat is None and cat_id):
                    # Auto-update the draft's attribute_cache
                    draft["attribute_cache"] = result
                    if draft.get("category_id") is None:
                        draft["category_id"] = cat_id
                    draft_file.write_text(
                        json.dumps(draft, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                    break

    return result
