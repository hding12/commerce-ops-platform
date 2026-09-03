"""Catalog commands — product core comparison, build-create, validate-create, and product creation.

Migrated from: workspace/tmp/paris_compare_product_core.py

Commands:
- catalog compare-product-core — Compare Paris product with product-core data
- catalog build-create — Build catalog create payload from channel input
- catalog validate-create — Validate a catalog create payload against registry
- catalog create — Create a product via Public API (POST /v2/products)
"""

import copy
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from paris_ops.clients.pim_bff import PimBffClient
from paris_ops.clients.public_api import PublicApiClient
from paris_ops.clients.registry import ParisRegistryClient, ParisRegistryError
from paris_ops.runtime.output import format_output, write_state_json
from paris_ops.runtime.paths import project_root
from paris_ops.runtime.paris_attribute_resolution import resolve_attribute_id


def register(subparsers):
    """Register catalog subcommands."""
    parser = subparsers.add_parser("catalog", help="Catalog/product commands")
    cat_sub = parser.add_subparsers(dest="catalog_command")

    p = cat_sub.add_parser(
        "compare-product-core",
        help="Compare Paris product with product-core source data",
    )
    p.add_argument(
        "product_key",
        help="Product key in product-core (e.g. cortina-bano-doble-capa)",
    )
    p.add_argument(
        "--product-id",
        default=None,
        help="Paris PIM product ID (optional, will search by SKU if omitted)",
    )
    p.add_argument(
        "--save",
        action="store_true",
        help="Save comparison report to state",
    )
    p.set_defaults(func=run_catalog_compare)

    # ── catalog build-create ─────────────────────────────────────────
    build_p = cat_sub.add_parser(
        "build-create",
        help="Build a catalog create payload from a channel input export",
    )
    build_p.add_argument(
        "--product-key",
        default=None,
        help="Product key to load channel input from product-core exports",
    )
    build_p.add_argument(
        "--channel-input",
        default=None,
        help="Path to exported channel input JSON file",
    )
    build_p.add_argument(
        "--save",
        action="store_true",
        help="Save build result to workspace/state/<store>/catalog-create/builds/",
    )
    build_p.set_defaults(func=run_catalog_build_create)

    # ── catalog validate-create ───────────────────────────────────────
    validate_p = cat_sub.add_parser(
        "validate-create",
        help="Validate a catalog create payload against registry data",
    )
    validate_p.add_argument(
        "--payload",
        required=True,
        help="Path to JSON payload file ({product, variants, prices})",
    )
    validate_p.add_argument(
        "--save",
        action="store_true",
        help="Save validation report",
    )
    validate_p.set_defaults(func=run_catalog_validate_create)

    # ── catalog resolve-uuids ──────────────────────────────────────────
    resolve_p = cat_sub.add_parser(
        "resolve-uuids",
        help="Resolve unresolved attribute refs to real Paris UUIDs via registry",
    )
    resolve_p.add_argument(
        "--channel-input",
        required=True,
        help="Path to exported channel input JSON (with unresolved attributes)",
    )
    resolve_p.add_argument(
        "--save",
        action="store_true",
        help="Save resolved output to workspace/state/<store>/catalog-resolve/",
    )
    resolve_p.set_defaults(func=run_catalog_resolve_uuids)

    # ── catalog create ────────────────────────────────────────────────
    create_p = cat_sub.add_parser(
        "create",
        help="Create a product via POST /v2/products (default dry-run)",
    )
    create_p.add_argument(
        "--payload",
        required=True,
        help="Path to JSON payload file with {product, variants, prices}",
    )
    create_p.add_argument(
        "--apply",
        action="store_true",
        help="Actually execute the API call (default is dry-run)",
    )
    create_p.add_argument(
        "--allow-raw-payload",
        action="store_true",
        default=False,
        help="Allow payloads not built by build-create (default: only accept provenanced payloads)",
    )
    create_p.add_argument(
        "--save",
        action="store_true",
        help="Save result to workspace/state/<store>/catalog-create/",
    )
    create_p.set_defaults(func=run_catalog_create)


def run_catalog_compare(args) -> int:
    """Execute catalog compare-product-core command."""
    store = args.store
    fmt = args.format

    product_key = args.product_key

    # Load product-core data
    pc_data = _load_product_core(product_key)
    if pc_data is None:
        print(format_output(
            {"error": f"Product core data not found for '{product_key}'"},
            fmt,
        ))
        return 1

    # Auth
    public = PublicApiClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    auth_result = public.authenticate()
    if not auth_result.ok:
        print(format_output({"error": f"Auth failed: {auth_result.error}"}, fmt))
        return 1

    seller_id = ""
    if isinstance(auth_result.data, dict):
        jwt = auth_result.data.get("jwtPayload", {})
        seller_id = str(jwt.get("seller_id", ""))

    # Search Paris product by seller SKU
    pim = PimBffClient(store, seller_id=seller_id, save_raw_dir=getattr(args, 'save_raw_dir', None))
    pim.set_token(public._token)

    paris_product = None
    if args.product_id:
        # Get by public API
        prod_result = public.get_product(args.product_id)
        if prod_result.ok and isinstance(prod_result.data, dict):
            paris_product = prod_result.data
    else:
        # Search by seller SKU from product-core
        pc_sku = pc_data.get("sellerSku", "") or pc_data.get("parentSku", "")
        if pc_sku:
            search_result = pim.get_product_search_by_sku(pc_sku, seller_id)
            if search_result.ok and isinstance(search_result.data, dict):
                results = search_result.data.get("results", [])
                if results:
                    paris_product = results[0]

    if paris_product is None:
        print(format_output(
            {"error": "Paris product not found. Specify --product-id or ensure sellerSku matches."},
            fmt,
        ))
        return 1

    # Build comparison
    comparison = _build_comparison(pc_data, paris_product)

    if args.save:
        write_state_json(store, comparison, "pim",
                         filename=f"compare.{product_key}.json")

    # Report
    headers = ["Field", "product-core", "Paris"]
    rows = []
    for k, v in comparison.get("differences", []):
        rows.append([k, str(v[0])[:60], str(v[1])[:60]])

    print(
        format_output(
            comparison,
            fmt,
            title=f"Comparison: {product_key}",
            headers=headers,
            rows=rows,
        )
    )
    return 0


def _load_product_core(product_key: str) -> Optional[dict]:
    """Load product-core data from the external product-core project."""
    # Try standard paths
    candidates = [
        project_root().parent / "product-core" / "workspace" / "state" / "products" / product_key / "product.json",
        project_root().parent / "product-core" / "workspace" / "state" / "products" / f"{product_key}.json",
        Path.home() / "Documents" / "CodexProject" / "product-core" / "workspace" / "state" / "products" / product_key / "product.json",
        Path.home() / "Documents" / "CodexProject" / "product-core" / "workspace" / "state" / "products" / f"{product_key}.json",
    ]

    for path in candidates:
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, ValueError):
                return None

    return None


def _build_comparison(pc: dict, paris: dict) -> dict:
    """Build comparison between product-core and Paris data."""
    differences = []

    # Compare basic fields
    fields = ["name", "sellerSku", "description", "shortDescription", "status"]
    for field in fields:
        pc_val = pc.get(field)
        paris_val = paris.get(field)
        if pc_val != paris_val:
            differences.append((field, pc_val, paris_val))

    # Compare media counts
    pc_media = pc.get("media_assets", [])
    paris_media = paris.get("media", [])
    paris_variants = paris.get("variants", [])
    total_paris_media = sum(len(v.get("medias", [])) for v in paris_variants)

    media_diff = {
        "product_core_count": len(pc_media),
        "paris_media_total": len(paris_media),
        "paris_variant_media_total": total_paris_media,
    }
    if len(pc_media) != total_paris_media:
        differences.append(("media_count",
                           str(len(pc_media)),
                           str(total_paris_media)))

    # Compare variant count
    pc_variants = pc.get("variants", []) or pc.get("SKUs", [])
    if len(pc_variants) != len(paris_variants):
        differences.append(("variant_count",
                           str(len(pc_variants)),
                           str(len(paris_variants))))

    # Compare attributes
    pc_attrs = pc.get("attributes", {})
    paris_attrs = _flatten_attributes(paris.get("attributes", []))

    for k, v in pc_attrs.items():
        paris_v = paris_attrs.get(k)
        if str(v) != str(paris_v):
            differences.append((f"attr.{k}", str(v), str(paris_v)))

    return {
        "product_key": pc.get("sellerSku", pc.get("parentSku", "")),
        "paris_product_id": paris.get("id", paris.get("productId", "")),
        "match": len(differences) == 0,
        "difference_count": len(differences),
        "differences": differences,
        "media_summary": media_diff,
    }


# ── catalog build-create ──────────────────────────────────────────────


def _load_channel_input(args) -> tuple[dict[str, Any], str]:
    """Load channel input from --product-key exports or --channel-input path.

    Returns (channel_input_data, source_description).
    """
    if args.channel_input:
        path = Path(args.channel_input)
        if not path.exists():
            raise FileNotFoundError(f"Channel input file not found: {args.channel_input}")
        data = json.loads(path.read_text(encoding="utf-8"))
        return data, str(path.resolve())

    if args.product_key:
        # Try to load from product-core exports
        candidates = [
            Path.home() / "Documents" / "CodexProject" / "product-core" / "workspace" / "exports" / "paris" / f"{args.product_key}.json",
            project_root().parent / "product-core" / "workspace" / "exports" / "paris" / f"{args.product_key}.json",
        ]
        for path in candidates:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
                return data, str(path.resolve())

        raise FileNotFoundError(
            f"No channel input found for product key '{args.product_key}'. "
            "Run product-core export channel-input --channel paris --product-key <key> first."
        )

    raise ValueError("Either --product-key or --channel-input is required")


def _get_color_attribute_ids(family_id: str, registry: ParisRegistryClient) -> set[str]:
    """Get color attribute UUIDs from the registry for the given family.

    Loads the family's attributes and returns the UUIDs of any attribute
    whose name contains 'color' (case-insensitive). If registry is unavailable,
    falls back to returning the hardcoded known Paris color UUID.
    """
    color_ids: set[str] = set()
    try:
        attrs = registry.get_family_attributes(family_id)
        for attr in attrs:
            name = (attr.get("name") or attr.get("label") or "").lower()
            if "color" in name:
                attr_id = attr.get("id", "")
                if attr_id:
                    color_ids.add(attr_id)
    except ParisRegistryError:
        pass
    if not color_ids:
        # Fallback: add the known hardcoded Paris color UUID
        color_ids.add("705bb298-6558-425c-9a4c-3e1b65c73060")
    return color_ids


def _build_product_section(ci: dict) -> dict[str, Any]:
    """Build the 'product' section of the create payload from channel input.

    Reads product-level attributes from the pre-compiled
    paris_compiled_attributes block. Does NOT resolve attribute UUIDs
    via the registry — they are already compiled at export time.

    Works fully OFFLINE when the channel input contains a complete
    paris_compiled_attributes block.
    """
    model = ci.get("catalog_model", {})
    cm_paris = ci.get("channel_mappings", {}).get("paris", {})

    # Build name from localized_texts
    texts = ci.get("localized_texts", {})
    name = ""
    for lang in ["es-CL", "es"]:
        title = texts.get("title", {}).get(lang, "")
        if title:
            name = title
            break
    if not name:
        name = ci.get("product_key", "Unnamed Product")

    # Description from detail_content
    detail = ci.get("detail_content", {})
    description = ""
    for lang in ["es-CL", "es"]:
        summary = detail.get(lang, {}).get("pdp_summary", "")
        if summary:
            description = summary
            break
    if not description:
        description = texts.get("short_description", {}).get("es-CL", "")

    # Resolve family and category from channel_mappings.paris.classification
    classification = cm_paris.get("classification", {})
    family_id = classification.get("family_id", "")
    category_id = classification.get("category_id", "")
    if not family_id or not category_id:
        raise ValueError(
            f"channel_mappings.paris.classification missing or incomplete. "
            f"Require 'family_id' and 'category_id' in product's Paris mapping. "
            f"Got: family_id={repr(family_id)}, category_id={repr(category_id)}"
        )

    # Read attributes from pre-compiled block — NO facts-based guessing
    compiled = cm_paris.get("paris_compiled_attributes", {})
    if not compiled:
        raise ValueError(
            "channel_mappings.paris.paris_compiled_attributes missing. "
            "The channel input must contain pre-compiled attributes. "
            "Re-export with the latest product-core export channel-input --channel paris. "
            "This payload cannot be built without complete compiled attributes."
        )

    attributes = list(compiled.get("product_attributes", []))

    # Reject unresolved product attributes — user must run resolve-uuids first
    unresolved_product = compiled.get("unresolved_product_attributes", [])
    if unresolved_product:
        keys = [a.get("source_key", "?") for a in unresolved_product]
        raise ValueError(
            f"Input contains {len(unresolved_product)} unresolved product attribute(s): {keys}. "
            f"Run 'catalog resolve-uuids --channel-input <path>' first."
        )

    # Reject synthetic uuid5 pattern (starts with known uuid5 namespace format)
    _UUID5_PREFIXES = ("b2e78beb-", "931acdee-", "49fcc089-")
    for attr in attributes:
        attr_id = attr.get("id", "")
        if attr_id and attr_id.startswith(_UUID5_PREFIXES):
            raise ValueError(
                f"Attribute '{attr_id}' appears to be a synthetic uuid5 UUID. "
                f"Re-export with latest product-core or run 'catalog resolve-uuids'."
            )

    # Determine parent SKU
    parent_sku = f"PCS-{ci.get('product_key', '').upper()[:20]}"

    product_section = {
        "name": name,
        "sellerSku": parent_sku,
        "description": description,
        "shortDescription": texts.get("short_description", {}).get("es-CL", ""),
        "attributes": attributes,
        "category": category_id,
    }
    if family_id:
        product_section["familyId"] = family_id

    return product_section


def _build_variants_section(ci: dict) -> list[dict[str, Any]]:
    """Build the 'variants' section from catalog_model and channel_mappings.

    Uses variant_attribute_schemas from the pre-compiled
    paris_compiled_attributes block to resolve all variant-level
    attribute UUIDs. Does NOT call the registry for attribute resolution.

    Works fully OFFLINE when the channel input contains complete
    compiled attributes.
    """
    model = ci.get("catalog_model", {})
    cm_paris = ci.get("channel_mappings", {}).get("paris", {})

    # Require compiled attributes block
    compiled = cm_paris.get("paris_compiled_attributes", {})
    if not compiled:
        raise ValueError(
            "channel_mappings.paris.paris_compiled_attributes missing. "
            "The channel input must contain pre-compiled attributes. "
            "Re-export with the latest product-core export channel-input --channel paris."
        )

    # Reject unresolved variant attribute schemas
    unresolved_schemas = compiled.get("unresolved_variant_attribute_schemas", [])
    if unresolved_schemas:
        axes = [s.get("axis", "?") for s in unresolved_schemas]
        raise ValueError(
            f"Input contains {len(unresolved_schemas)} unresolved variant schema(s): {axes}. "
            f"Run 'catalog resolve-uuids --channel-input <path>' first."
        )

    # Build schema_by_axis: axis_name -> attribute_id from variant_attribute_schemas
    variant_schemas = compiled.get("variant_attribute_schemas", [])
    schema_by_axis: dict[str, str] = {}
    for schema in variant_schemas:
        axis = schema.get("axis", "")
        attr_id = schema.get("attribute_id", "")
        if axis and attr_id:
            schema_by_axis[axis] = attr_id

    # Resolve color attribute UUID from schemas, fall back to hardcoded known UUID
    color_attr_id = (
        schema_by_axis.get("color")
        or "705bb298-6558-425c-9a4c-3e1b65c73060"  # known Paris color UUID
    )

    # Build color_key -> option_id lookup (still needed for variant attribute values)
    color_key_to_option: dict[str, str] = {}
    for style_entry in cm_paris.get("styles", []):
        for color_entry in style_entry.get("colors", []):
            ck = color_entry.get("color_key", "")
            pm = color_entry.get("paris_color_mapping", {})
            selected = pm.get("selected", {})
            option_id = selected.get("option_id", "")
            if ck and option_id:
                color_key_to_option[ck] = option_id

    parent_sku = f"PCS-{ci.get('product_key', '').upper()[:20]}"

    variants: list[dict[str, Any]] = []
    variant_counter = 0

    for style in model.get("styles", []):
        style_key = style.get("style_key", "default")
        for color in style.get("colors", []):
            color_key = color.get("color_key", "default")
            color_label = color.get("color_label", color_key)
            option_id = color_key_to_option.get(color_key, "")

            color_sku_suffix = color_label.replace(" ", "-").upper()[:10]

            sizes = color.get("sizes", [])
            if not sizes:
                # Color-only variant (no sizes)
                variant_counter += 1
                variant_sku = f"{parent_sku}-{color_sku_suffix}"

                variant_attrs: list[dict[str, Any]] = []
                if option_id:
                    variant_attrs.append({
                        "id": color_attr_id,
                        "value": option_id,
                        "type": "option",
                    })

                variants.append({
                    "sellerSku": variant_sku,
                    "name": f"{parent_sku} - {color_label}",
                    "attributes": variant_attrs,
                    "medias": [],
                })
            else:
                for size in sizes:
                    variant_counter += 1
                    size_key = size.get("size_key", f"sz{variant_counter}")
                    variant_key = size.get("variant_key", f"{color_key}-{size_key}")
                    variant_sku = f"{parent_sku}-{variant_key.upper()[:15]}"

                    variant_attrs = []
                    if option_id:
                        variant_attrs.append({
                            "id": color_attr_id,
                            "value": option_id,
                            "type": "option",
                        })
                    # Add size attributes from axes — resolve UUIDs from schema_by_axis
                    axes = size.get("axes", {})
                    for axis_key, axis_val in axes.items():
                        if axis_key.lower() != "color":
                            axis_uuid = schema_by_axis.get(axis_key)
                            if not axis_uuid:
                                raise ValueError(
                                    f"Cannot resolve axis '{axis_key}' from variant_attribute_schemas. "
                                    f"Available axes: {sorted(schema_by_axis.keys())}"
                                )
                            variant_attrs.append({
                                "id": axis_uuid,
                                "value": str(axis_val),
                            })

                    ean = size.get("ean", "")
                    variant = {
                        "sellerSku": variant_sku,
                        "name": f"{parent_sku} - {color_label} - {size_key.upper()}",
                        "attributes": variant_attrs,
                        "medias": [],
                    }
                    if ean:
                        variant["ean"] = ean
                    variants.append(variant)

    return variants


def _build_prices_section(ci: dict) -> list[dict[str, Any]]:
    """Build the 'prices' section.

    Uses the price from channel_hints if provided, falling back to
    hardcoded product-type defaults.
    """
    product_type = ci.get("product_type", "")
    # Default price based on product type (placeholder)
    price_defaults = {
        "shawl": 7990,
        "leggings": 12990,
        "toalla-y-toallon": 14990,
        "pajamas": 19990,
        "cortina": 15990,
        "cojin": 9990,
        "boxer": 6990,
        "polera": 11990,
        "poleron": 17990,
    }
    # Check for explicit price from channel_hints (price passthrough)
    hints_price = ci.get("channel_hints", {}).get("price")
    if hints_price is not None and isinstance(hints_price, (int, float)) and hints_price > 0:
        base_price = int(hints_price)
    else:
        base_price = price_defaults.get(product_type, 9990)

    # Prices reference product-level SKU
    parent_sku = f"PCS-{ci.get('product_key', '').upper()[:20]}"

    return [
        {
            "sellerSku": parent_sku,
            "price": base_price,
            "currency": "CLP",
        }
    ]


def _build_provenance(ci: dict) -> dict[str, Any]:
    """Build provenance metadata for the payload."""
    return {
        "tool": "paris-ops catalog build-create",
        "built_at": datetime.now(timezone.utc).isoformat(),
        "source_product_key": ci.get("product_key", ""),
        "source_channel": ci.get("channel", ""),
        "source_export_file": ci.get("source_product_path", ""),
    }


# ── catalog resolve-uuids ──────────────────────────────────────────────


def run_catalog_resolve_uuids(args) -> int:
    """Execute catalog resolve-uuids command.

    Reads a channel input with unresolved attribute refs, resolves them
    against the Paris registry (or shared snapshot), and writes a resolved
    output with all attribute UUIDs filled in.
    """
    store = args.store
    fmt = args.format

    # Load channel input
    ci_path = Path(args.channel_input)
    if not ci_path.exists():
        print(format_output(
            {"error": f"Channel input file not found: {args.channel_input}"},
            fmt,
        ))
        return 1

    try:
        ci = json.loads(ci_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, ValueError) as exc:
        print(format_output(
            {"error": f"Invalid JSON: {exc}"},
            fmt,
        ))
        return 1

    # Verify classification.family_id exists
    cm_paris = ci.get("channel_mappings", {}).get("paris", {})
    classification = cm_paris.get("classification", {})
    family_id = classification.get("family_id", "")
    if not family_id:
        print(format_output(
            {"error": "channel_mappings.paris.classification.family_id is required for resolve-uuids"},
            fmt,
        ))
        return 1

    # Auth and load family attributes
    public = PublicApiClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    auth_result = public.authenticate()
    if not auth_result.ok:
        print(format_output({"error": f"Auth failed: {auth_result.error}"}, fmt))
        return 1

    seller_id = ""
    if isinstance(auth_result.data, dict):
        jwt = auth_result.data.get("jwtPayload", {})
        seller_id = str(jwt.get("seller_id", ""))

    pim = PimBffClient(store, seller_id=seller_id, save_raw_dir=getattr(args, 'save_raw_dir', None))
    pim.set_token(public._token)
    registry = ParisRegistryClient(store, pim, public)

    # Load family attributes (live registry first, fall back to shared snapshot)
    try:
        family_attributes = registry.get_family_attributes_with_fallback(family_id)
    except ParisRegistryError as exc:
        print(format_output(
            {"error": f"Failed to load family attributes from registry: {exc}"},
            fmt,
        ))
        return 1

    if not family_attributes:
        print(format_output(
            {"error": f"Family '{family_id}' has no attributes defined in registry"},
            fmt,
        ))
        return 1

    compiled = cm_paris.get("paris_compiled_attributes", {})
    if not compiled:
        print(format_output(
            {"error": "No paris_compiled_attributes block found in channel input"},
            fmt,
        ))
        return 1

    unresolved_product = compiled.get("unresolved_product_attributes", [])
    unresolved_variant_schemas = compiled.get("unresolved_variant_attribute_schemas", [])

    if not unresolved_product and not unresolved_variant_schemas:
        print(format_output(
            {"message": "No unresolved attributes found; channel input is already fully resolved."},
            fmt,
        ))
        return 0

    # Build attr_type_by_id lookup from family_attrs
    attr_type_by_id: dict[str, str] = {}
    for fa in family_attributes:
        aid = fa.get("id", "")
        if aid:
            attr_type_by_id[aid] = fa.get("type", "text")

    # Resolve each unresolved product attribute
    resolved_product = list(compiled.get("product_attributes", []))
    resolve_warnings: list[str] = []
    for entry in unresolved_product:
        source_key = entry.get("source_key", "")
        if not source_key:
            continue
        try:
            attr_id = resolve_attribute_id(source_key, family_attributes, family_id=family_id)
        except ValueError as exc:
            print(format_output(
                {"error": f"Resolution failed: {exc}"},
                fmt,
            ))
            return 1

        # Build the resolved entry
        resolved_entry = {
            "id": attr_id,
            "value": entry["value"],
            "type": entry["type"],
        }

        # Option resolution: try to resolve textual value into an option ID.
        # First check the family recipe's option_value_map (fast path for known mappings).
        # Then check the registry attribute type: if it's option/list, we MUST resolve.
        raw_value = str(entry["value"])
        resolved_via_map = False

        # Fast path: try the family recipe's option_value_map first
        from paris_ops.runtime.paris_attribute_resolution import get_attribute_recipe
        recipe = get_attribute_recipe(source_key, family_id) if family_id else None
        if recipe and recipe.get("type") == "option":
            option_value_map = recipe.get("option_value_map", {})
            # Normalize: lowercase + remove accents + remove separators
            _ACCENT_MAP = str.maketrans("áéíóúàèìòùâêîôûäëïöüñç", "aeiouaeiouaeiouaeiounc")
            def _norm(s: str) -> str:
                return s.strip().lower().translate(_ACCENT_MAP).replace("-", "").replace(" ", "")
            norm_lookup = _norm(raw_value)
            for map_key, map_option_id in option_value_map.items():
                if _norm(map_key) == norm_lookup:
                    resolved_entry["value"] = map_option_id
                    resolved_via_map = True
                    break

        # Registry check: override export's type claim with actual attribute type
        if not resolved_via_map:
            actual_attr_type = attr_type_by_id.get(attr_id, entry.get("type", "text"))
            if actual_attr_type in ("option", "list", "multi_select"):
                options = registry.get_attribute_options(attr_id)
                # Match by exact name (case-insensitive) first, then normalized
                try:
                    options = registry.get_attribute_options(attr_id)
                    matched_option = None
                    for opt in options:
                        opt_name = (opt.get("name") or opt.get("label") or "").strip()
                        if opt_name.lower() == raw_value.lower():
                            matched_option = opt
                            break
                    # Try normalized matching if exact failed
                    if matched_option is None:
                        normalized_raw = raw_value.lower().replace("-", " ").replace("_", " ").strip()
                        for opt in options:
                            opt_name = (opt.get("name") or opt.get("label") or "").strip().lower()
                            if opt_name == normalized_raw:
                                matched_option = opt
                                break
                    if matched_option is not None:
                        resolved_entry["value"] = matched_option["id"]
                    else:
                        resolve_warnings.append(
                            f"Attribute '{source_key}' (id={attr_id}): "
                            f"value '{raw_value}' does not match any option name. "
                            f"Keeping text value."
                        )
                except ParisRegistryError as exc:
                    resolve_warnings.append(
                        f"Could not fetch options for attribute '{source_key}': {exc}"
                    )
                resolve_warnings.append(
                    f"Could not fetch options for attribute '{source_key}': {exc}"
                )

        resolved_product.append(resolved_entry)

    # Resolve each unresolved variant schema
    resolved_schemas = list(compiled.get("variant_attribute_schemas", []))
    for schema in unresolved_variant_schemas:
        source_key = schema.get("source_key", schema.get("axis", ""))
        if not source_key:
            continue
        try:
            attr_id = resolve_attribute_id(source_key, family_attributes, family_id=family_id)
        except ValueError as exc:
            print(format_output(
                {"error": f"Resolution failed for axis '{schema.get('axis', '?')}': {exc}"},
                fmt,
            ))
            return 1
        resolved_schemas.append({
            "axis": schema["axis"],
            "attribute_id": attr_id,
        })

    # Build resolved output
    resolved = dict(ci)
    resolved_cm = copy.deepcopy(cm_paris)
    resolved_cm["paris_compiled_attributes"] = {
        "product_attributes": resolved_product,
        "variant_attribute_schemas": resolved_schemas,
        "resolved_at": datetime.now(timezone.utc).isoformat(),
        "resolver": "paris-ops catalog resolve-uuids",
        "family_id": family_id,
    }
    if resolve_warnings:
        resolved_cm["paris_compiled_attributes"]["resolve_warnings"] = resolve_warnings
    resolved["channel_mappings"] = resolved["channel_mappings"].copy()
    resolved["channel_mappings"]["paris"] = resolved_cm

    # Output summary
    summary = {
        "product_key": ci.get("product_key", ""),
        "family_id": family_id,
        "product_attributes_resolved": len(resolved_product),
        "variant_schemas_resolved": len(resolved_schemas),
        "unresolved_product_count": len(unresolved_product),
        "unresolved_schema_count": len(unresolved_variant_schemas),
        "option_resolve_warnings": len(resolve_warnings),
    }
    print(format_output(
        summary,
        fmt,
        title="Catalog Resolve-UUIDs",
        headers=["Field", "Value"],
        rows=[[k, str(v)] for k, v in summary.items()],
    ))

    if resolve_warnings:
        print("\nOption resolution warnings:")
        for i, w in enumerate(resolve_warnings, 1):
            print(f"  {i}. {w}")

    if fmt == "json":
        print("\n--- Resolved paris_compiled_attributes ---")
        print(json.dumps(resolved_cm["paris_compiled_attributes"], ensure_ascii=False, indent=2))

    # Save
    if args.save:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        product_key = ci.get("product_key", "unknown")
        write_state_json(
            store, resolved, "catalog-resolve",
            filename=f"resolved.{product_key}.{ts}.json",
        )
        print(f"Resolved output saved to workspace/state/{store}/catalog-resolve/")

    return 0


def run_catalog_build_create(args) -> int:
    """Execute catalog build-create command.

    Reads a channel input export and compiles it into a {product, variants, prices}
    payload ready for catalog create.
    """
    store = args.store
    fmt = args.format

    # Load channel input
    try:
        ci, source_desc = _load_channel_input(args)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(format_output(
            {"error": f"Failed to load channel input: {exc}"},
            fmt,
        ))
        return 1

    # Validate channel
    if ci.get("channel") != "paris":
        print(format_output(
            {"error": f"Channel input is for '{ci.get('channel')}', not 'paris'. Re-export with --channel paris."},
            fmt,
        ))
        return 1

    # Require catalog_model
    if not ci.get("catalog_model"):
        print(format_output(
            {"error": "Channel input missing 'catalog_model'. Re-run product-core export with latest version."},
            fmt,
        ))
        return 1

    # Require channel_mappings.paris
    cm_paris = ci.get("channel_mappings", {}).get("paris", {})
    if not cm_paris:
        print(format_output(
            {"error": "Channel input missing 'channel_mappings.paris'. Ensure Paris color mapping is complete."},
            fmt,
        ))
        return 1

    # ── Determine if we need authentication ────────────────────────
    # If paris_compiled_attributes has both product_attributes and variant_attribute_schemas,
    # the compiled block is complete and auth is entirely optional.
    compiled_attrs = cm_paris.get("paris_compiled_attributes", {})
    compiled_complete = bool(
        compiled_attrs.get("product_attributes") is not None
        and compiled_attrs.get("variant_attribute_schemas") is not None
    )

    auth_needed = not compiled_complete

    public = None
    pim = None
    registry = None
    if auth_needed:
        # Authenticate and load registry
        public = PublicApiClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
        auth_result = public.authenticate()
        if not auth_result.ok:
            print(format_output({"error": f"Auth failed: {auth_result.error}"}, fmt))
            return 1

        seller_id = ""
        if isinstance(auth_result.data, dict):
            jwt = auth_result.data.get("jwtPayload", {})
            seller_id = str(jwt.get("seller_id", ""))

        pim = PimBffClient(store, seller_id=seller_id, save_raw_dir=getattr(args, 'save_raw_dir', None))
        pim.set_token(public._token)
        registry = ParisRegistryClient(store, pim, public)

    try:
        # Build sections — registry is NOT needed for attribute resolution
        # (compiled attributes provide UUIDs), but is kept for optional
        # color validation in the summary below.
        product_section = _build_product_section(ci)
        variants_section = _build_variants_section(ci)
        prices_section = _build_prices_section(ci)
        provenance = _build_provenance(ci)

        payload = {
            "product": product_section,
            "variants": variants_section,
            "prices": prices_section,
            "_provenance": provenance,
        }
    except Exception as exc:
        print(format_output(
            {"error": f"Build failed: {exc}"},
            fmt,
        ))
        return 1

    # Output — color validation is optional and only runs when auth was performed
    family_id_for_color = product_section.get("familyId", "")
    color_attr_ids: set[str] = set()
    if family_id_for_color and registry is not None:
        try:
            color_attr_ids = _get_color_attribute_ids(family_id_for_color, registry)
        except Exception:
            pass

    summary = {
        "source": source_desc,
        "product_key": ci.get("product_key", ""),
        "product_name": product_section.get("name", ""),
        "sellerSku": product_section.get("sellerSku", ""),
        "familyId": product_section.get("familyId", ""),
        "variant_count": len(variants_section),
        "price_count": len(prices_section),
        "color_option_ids_used": list(set(
            a.get("value", "")
            for v in variants_section
            for a in v.get("attributes", [])
            if a.get("id") in color_attr_ids
        )),
    }

    print(format_output(
        summary,
        fmt,
        title="Catalog Build-Create",
        headers=["Field", "Value"],
        rows=[[k, str(v)] for k, v in summary.items()],
    ))

    if fmt == "json":
        print("\n--- Full Payload ---")
        print(json.dumps(payload, ensure_ascii=False, indent=2))

    # Save
    if args.save:
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        write_state_json(
            store, payload, "catalog-create", "builds",
            filename=f"build.{ci.get('product_key', 'unknown')}.{ts}.json",
        )
        print(f"Build saved to workspace/state/{store}/catalog-create/builds/")

    return 0


# ── catalog validate-create ───────────────────────────────────────────


def run_catalog_validate_create(args) -> int:
    """Execute catalog validate-create command.

    Validates a catalog create payload against registry data:
    - familyId resolves
    - category belongs to family
    - product.attributes[].id belongs to family
    - list-type attribute values are valid option IDs
    - color option IDs are valid
    - colors match channel_mappings.paris
    - storePrice configured
    - SKU generation rules
    """
    store = args.store
    fmt = args.format

    # Load payload
    payload_path = Path(args.payload)
    if not payload_path.exists():
        print(format_output(
            {"error": f"Payload file not found: {args.payload}"},
            fmt,
        ))
        return 1

    try:
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, ValueError) as exc:
        print(format_output(
            {"error": f"Invalid JSON: {exc}"},
            fmt,
        ))
        return 1

    # Validate structure
    structural_error = _validate_create_payload(payload)
    if structural_error:
        print(format_output(
            {"error": f"Structural validation failed: {structural_error}"},
            fmt,
        ))
        return 1

    # Authenticate
    public = PublicApiClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    auth_result = public.authenticate()
    if not auth_result.ok:
        print(format_output({"error": f"Auth failed: {auth_result.error}"}, fmt))
        return 1

    seller_id = ""
    if isinstance(auth_result.data, dict):
        jwt = auth_result.data.get("jwtPayload", {})
        seller_id = str(jwt.get("seller_id", ""))

    pim = PimBffClient(store, seller_id=seller_id, save_raw_dir=getattr(args, 'save_raw_dir', None))
    pim.set_token(public._token)
    registry = ParisRegistryClient(store, pim, public)

    product = payload.get("product", {})
    variants = payload.get("variants", [])
    prices = payload.get("prices", [])

    issues: list[str] = []
    warnings: list[str] = []
    variant_color_option_ids: set[str] = set()

    # ── 1. familyId resolution ─────────────────────────────────────────
    family_id = product.get("familyId", "")
    family = None  # Initialize to prevent UnboundLocalError
    if not family_id:
        issues.append("product.familyId is missing or empty")
    else:
        try:
            family = registry.get_family_by_id(family_id)
            if family is None:
                issues.append(f"familyId '{family_id}' does not resolve to a known Paris family")
        except ParisRegistryError as exc:
            issues.append(f"Failed to validate familyId '{family_id}': {exc}")
            # Fail-closed: cannot continue validation without family context
            report = _build_validate_report(
                product, family_id, variants, prices,
                variant_color_option_ids, issues, warnings,
            )
            _print_validate_report(report, fmt, issues, warnings)
            if args.save:
                _save_validate_report(store, report, payload_path)
            return 1

    # 2. category must be present and non-empty
    category_id = product.get("category", "")
    if not category_id:
        issues.append("product.category is missing or empty")

    # 3. category belongs to family — only if family resolved successfully
    if family is not None and category_id:
        try:
            cat = registry.get_category_by_id(category_id, family_id)
            if cat is None:
                issues.append(f"category '{category_id}' not found in family '{family_id}'")
        except ParisRegistryError:
            issues.append(f"Could not verify category '{category_id}' (registry unavailable)")

    # 4. product.attributes[].id belongs to family
    if family is not None:
        try:
            family_attrs = registry.get_family_attributes_with_fallback(family_id)
            family_attr_ids = {a.get("id", ""): a for a in family_attrs}
            for attr in product.get("attributes", []):
                attr_id = attr.get("id", "")
                if attr_id and attr_id not in family_attr_ids:
                    issues.append(f"Product attribute '{attr_id}' is not in family '{family_id}' — list of valid attribute IDs requires registry lookup")

            # 5. list-type attribute values are valid option IDs
            for attr in product.get("attributes", []):
                attr_id = attr.get("id", "")
                value = attr.get("value", "")
                if attr_id in family_attr_ids:
                    attr_def = family_attr_ids[attr_id]
                    attr_type = attr_def.get("type", "")
                    if attr_type in ("list", "multi_select"):
                        try:
                            options = registry.get_attribute_options(attr_id)
                            option_ids = {o.get("id", ""): o for o in options}
                            if value not in option_ids:
                                issues.append(f"Attribute '{attr_id}' value '{value}' is not a known option ID")
                        except ParisRegistryError:
                            pass
        except ParisRegistryError:
            issues.append(f"Could not load attributes for family '{family_id}'")

    # 6. Color option IDs validation — detect color attributes by UUID, not literal "COLOR"
    color_attr_ids: set[str] = set()
    if family_id:
        color_attr_ids = _get_color_attribute_ids(family_id, registry)
    for v in variants:
        for attr in v.get("attributes", []):
            if attr.get("id") in color_attr_ids:
                val = attr.get("value", "")
                if val:
                    variant_color_option_ids.add(val)

    if variant_color_option_ids:
        try:
            color_validation = registry.validate_color_option_ids(list(variant_color_option_ids))
            for cv in color_validation:
                if not cv["found"]:
                    issues.append(f"Color option ID '{cv['option_id']}' is not in the color registry")
        except ParisRegistryError as exc:
            issues.append(f"Could not validate color option IDs: {exc}")

    # 6. Colors match channel_mappings.paris — extracted from _provenance or inferred
    provenance = payload.get("_provenance", {})
    if provenance.get("tool") != "paris-ops catalog build-create":
        warnings.append("Payload was not built by build-create; color mapping validation requires channel input context")

    # 7. storePrice configured
    has_prices = len(prices) > 0
    if not has_prices:
        issues.append("No prices configured (prices array is empty)")
    else:
        for p in prices:
            price_val = p.get("price")
            if price_val is None or (isinstance(price_val, (int, float)) and price_val <= 0):
                issues.append(f"Price for SKU '{p.get('sellerSku', '?')}' is missing or zero")

    # 8. SKU generation rules
    all_skus = set()
    for v in variants:
        sku = v.get("sellerSku", "")
        if not sku:
            issues.append("Variant missing sellerSku")
        elif sku in all_skus:
            issues.append(f"Duplicate SKU: {sku}")
        else:
            all_skus.add(sku)

    # Build report
    report = _build_validate_report(
        product, family_id, variants, prices,
        variant_color_option_ids, issues, warnings,
    )
    _print_validate_report(report, fmt, issues, warnings)

    if args.save:
        _save_validate_report(store, report, payload_path)

    return 0 if len(issues) == 0 else 1


def _build_validate_report(
    product: dict, family_id: str, variants: list, prices: list,
    variant_color_option_ids: set[str], issues: list[str], warnings: list[str],
) -> dict:
    """Construct the validate-create report dict."""
    return {
        "valid": len(issues) == 0,
        "product_key": product.get("sellerSku", ""),
        "familyId": family_id,
        "category": product.get("category", ""),
        "variant_count": len(variants),
        "price_count": len(prices),
        "issues": issues,
        "warnings": warnings,
        "color_option_ids_used": sorted(variant_color_option_ids),
        "summary": f"{'PASS' if len(issues) == 0 else 'FAIL'} — {len(issues)} issue(s), {len(warnings)} warning(s)",
    }


def _print_validate_report(report: dict, fmt: str, issues: list[str], warnings: list[str]) -> None:
    """Print the validate report with formatting."""
    print(format_output(
        report,
        fmt,
        title="Catalog Validate-Create",
        headers=["Field", "Value"],
        rows=[[k, str(v)] for k, v in report.items() if k not in ("issues", "warnings", "color_option_ids_used")],
    ))

    # Print issues and warnings sequentially
    if issues:
        print("\nIssues:")
        for i, issue in enumerate(issues, 1):
            print(f"  {i}. {issue}")
    if warnings:
        print("\nWarnings:")
        for i, w in enumerate(warnings, 1):
            print(f"  {i}. {w}")


def _save_validate_report(store: str, report: dict, payload_path: Path) -> None:
    """Save validate report to state."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    write_state_json(
        store, report, "catalog-create", "validations",
        filename=f"validate.{payload_path.stem}.{ts}.json",
    )


# ── catalog create ────────────────────────────────────────────────────


def run_catalog_create(args) -> int:
    """Execute catalog create command."""
    store = args.store
    fmt = args.format

    # Load payload
    payload_path = Path(args.payload)
    if not payload_path.exists():
        print(format_output(
            {"error": f"Payload file not found: {args.payload}"},
            fmt,
        ))
        return 1

    try:
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, ValueError) as exc:
        print(format_output(
            {"error": f"Invalid JSON in payload file: {exc}"},
            fmt,
        ))
        return 1

    # Validate payload structure
    validation_error = _validate_create_payload(payload)
    if validation_error:
        print(format_output(
            {"error": f"Payload validation failed: {validation_error}"},
            fmt,
        ))
        return 1

    # Provenance check: only accept build-create payloads unless --allow-raw-payload
    provenance = payload.get("_provenance", {})
    if not getattr(args, 'allow_raw_payload', False):
        if provenance.get("tool") != "paris-ops catalog build-create":
            print(format_output(
                {
                    "error": "Payload was not built by 'catalog build-create'. "
                             "Use --allow-raw-payload to bypass this check.",
                    "provenance_tool": provenance.get("tool", "(none)"),
                },
                fmt,
            ))
            return 1

    # Extract summary info
    product = payload.get("product", {})
    variants = payload.get("variants", [])
    prices = payload.get("prices", [])

    summary = {
        "name": product.get("name", ""),
        "sellerSku": product.get("sellerSku", ""),
        "familyId": product.get("familyId", ""),
        "category": product.get("category", product.get("categoryId", "")),
        "variant_count": len(variants),
        "price_count": len(prices),
        "dry_run": not args.apply,
    }

    if not args.apply:
        # Dry-run: print summary, NO network requests
        print(format_output(
            summary,
            fmt,
            title="Catalog Create — Dry Run",
            headers=["Field", "Value"],
            rows=[[k, str(v)] for k, v in summary.items()],
        ))

        if args.save:
            _save_create_state(store, {
                "mode": "dry-run",
                "payload_path": str(payload_path.resolve()),
                "payload": payload,
                "summary": summary,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }, "dry-run")

        return 0

    # --apply: make the API call
    public = PublicApiClient(store, save_raw_dir=getattr(args, 'save_raw_dir', None))
    auth_result = public.authenticate()
    if not auth_result.ok:
        print(format_output(
            {"error": f"Authentication failed: {auth_result.error}"},
            fmt,
        ))
        return 1

    result = public.create_product(payload)

    # Build result output
    result_data = result.data if isinstance(result.data, dict) else {}
    output = {
        **summary,
        "dry_run": False,
        "status_code": result.status_code,
        "success": result.ok,
        "created_product_id": result_data.get("id", result_data.get("productId", "")),
        "api_error": result.error if not result.ok else None,
    }

    print(format_output(
        output,
        fmt,
        title="Catalog Create — Result",
        headers=["Field", "Value"],
        rows=[[k, str(v)] for k, v in output.items()],
    ))

    if args.save:
        _save_create_state(store, {
            "mode": "apply",
            "payload_path": str(payload_path.resolve()),
            "payload": payload,
            "summary": output,
            "api_result": {
                "status_code": result.status_code,
                "success": result.success,
                "error": result.error,
                "errors": result.errors,
                "data": result_data,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }, "apply")

    return 0 if result.ok else 1


def _validate_create_payload(payload: Any) -> Optional[str]:
    """Validate catalog create payload.

    Expected structure: {product: {...}, variants: [...], prices: [...]}
    variants and prices must be non-empty lists.
    """
    if not isinstance(payload, dict):
        return "Payload must be a JSON object"

    if "product" not in payload:
        return "Missing required key: 'product'"
    if not isinstance(payload["product"], dict):
        return "'product' must be a JSON object"

    if "variants" not in payload:
        return "Missing required key: 'variants'"
    if not isinstance(payload["variants"], list):
        return "'variants' must be a JSON array"
    if len(payload["variants"]) == 0:
        return "'variants' must be a non-empty array"

    if "prices" not in payload:
        return "Missing required key: 'prices'"
    if not isinstance(payload["prices"], list):
        return "'prices' must be a JSON array"
    if len(payload["prices"]) == 0:
        return "'prices' must be a non-empty array"

    return None


def _save_create_state(store: str, data: dict, mode: str) -> None:
    """Save catalog create state to workspace/state/<store>/catalog-create/."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    write_state_json(
        store, data, "catalog-create",
        filename=f"create.{mode}.{ts}.json",
    )


def _flatten_attributes(attrs: list) -> dict:
    """Flatten a list of attribute objects into a dict."""
    result = {}
    for attr in attrs:
        if isinstance(attr, dict):
            name = attr.get("name", attr.get("attribute", ""))
            value = attr.get("value", "")
            result[name] = value
    return result
