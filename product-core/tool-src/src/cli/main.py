from __future__ import annotations

import argparse
import json
import sys

from core.approve import ApproveError, ApproveRequest, approve_draft
from core.eval_runner import EvalError, EvalRunTaskRequest, dataset_summary, run_eval_task
from core.export_channel_input import (
    ExportChannelInputError,
    ExportChannelInputRequest,
    export_channel_input,
)
from core.infer import InferError, InferRequest, run_infer
from core.intake import IntakeError, IntakeRequest, create_intake
from core.bench_runner import run_bench
from core.catalog_diagnostics import diagnose_product_catalog
from core.catalog_model_reconcile import CatalogModelReconcileError
from core.catalog_structure import CatalogStructureError
from core.media_control.models import MediaControlError
from core.product_patch import (
    ProductPatchError,
    ProductPatchRequest,
    ProductPatchResult,
    patch_product,
)
from core.product_media_storage import ProductMediaStorageError
from core.inventory.models import InventoryError, RECONCILE_ACTION_KINDS
from core.review import ReviewError, build_review
from runtime.config_loader import list_dictionaries, list_product_types
from runtime.product_store import CatalogRepository, ProductStoreError


_PRODUCTS_ROOT_SUPPORTED_COMMANDS = {
    ("product", "structure", "validate"),
    ("product", "structure", "doctor"),
    ("product", "structure", "rebuild"),
    ("product", "model", "validate"),
    ("product", "model", "doctor"),
    ("product", "model", "reconcile"),
    ("product", "media", "inspect"),
    ("product", "media", "tree"),
    ("product", "media", "doctor"),
    ("product", "media", "orphans"),
}


def _command_path(args: argparse.Namespace) -> tuple[str, ...]:
    parts: list[str] = []
    for attribute in (
        "command",
        "draft_command",
        "runtime_command",
        "export_command",
        "eval_command",
        "bench_command",
        "dictionary_command",
        "product_command",
        "product_structure_command",
        "product_model_command",
        "product_media_command",
        "product_paris_color_command",
        "paris_command",
        "color_options_command",
        "inventory_command",
    ):
        value = getattr(args, attribute, None)
        if value:
            parts.append(value)
    return tuple(parts)


def _catalog_repository_from_args(args: argparse.Namespace) -> CatalogRepository | None:
    """Build an explicit product repository while preserving default behavior."""
    products_root = getattr(args, "products_root", None)
    if products_root is None:
        return None

    repository = CatalogRepository(products_root)
    if not repository.products_root.is_dir():
        raise ProductStoreError(
            f"Products root directory not found: {repository.products_root}"
        )
    return repository


def _read_product(product_key: str, repository: CatalogRepository | None) -> dict:
    if repository is not None:
        return repository.read(product_key)
    from runtime.product_store import read_product

    return read_product(product_key)


def _list_products(repository: CatalogRepository | None) -> list[str]:
    if repository is not None:
        return repository.list()
    from runtime.product_store import list_products

    return list_products()


def _product_dir(product_key: str, repository: CatalogRepository | None):
    if repository is not None:
        return repository.product_dir(product_key)
    from runtime.paths import product_dir

    return product_dir(product_key)


def _reject_unsupported_products_root(args: argparse.Namespace) -> bool:
    if getattr(args, "products_root", None) is None:
        return False

    command_path = _command_path(args)
    if command_path in _PRODUCTS_ROOT_SUPPORTED_COMMANDS:
        return False

    command = " ".join(command_path) or "<no command>"
    print(
        "ERROR: --products-root is not supported for command "
        f"'{command}'; refusing to access the default product store (exit 2).",
        file=sys.stderr,
    )
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="product-core")
    parser.add_argument(
        "--products-root",
        metavar="DIR",
        default=None,
        help="Use DIR as the explicit state/products directory for supported commands.",
    )
    subparsers = parser.add_subparsers(dest="command")

    draft_parser = subparsers.add_parser("draft")
    draft_subparsers = draft_parser.add_subparsers(dest="draft_command")

    intake_parser = draft_subparsers.add_parser("intake")
    intake_parser.add_argument("--product-type", required=True)
    intake_parser.add_argument("--sale-format", required=True)
    intake_parser.add_argument("--units-per-pack", type=int, required=True)
    intake_parser.add_argument("--lang", required=True)
    intake_parser.add_argument("--name", required=True)
    intake_parser.add_argument("--description", required=True)
    intake_parser.add_argument("--fact", action="append", default=[])
    intake_parser.add_argument("--image", action="append", default=[])
    intake_parser.add_argument("--media", action="append", default=[],
        help='Structured media: "path|variant_key|sub_role". '
             'variant_key=which color variant (empty=item-level), '
             'sub_role=hero|detail|size_chart.')
    intake_parser.add_argument("--media-json", default=None,
        help='Path to JSON file containing structured media manifest array. '
             'Each entry: {"source_path", "asset_scope", "style_key", ...}')

    infer_parser = draft_subparsers.add_parser("infer")
    infer_parser.add_argument("--draft-id", required=True)
    infer_parser.add_argument("--model", required=True)
    infer_parser.add_argument("--text-model")
    infer_parser.add_argument("--image-model")
    infer_parser.add_argument("--copy-model")
    infer_parser.add_argument("--detail-model")
    infer_parser.add_argument("--polish-model")
    infer_parser.add_argument("--model-profile")
    infer_parser.add_argument("--skip-model-preflight", action="store_true", default=False)
    infer_parser.add_argument("--temperature", type=float, default=0.1)
    infer_parser.add_argument("--base-url", default="http://127.0.0.1:1234")

    review_parser = draft_subparsers.add_parser("review")
    review_parser.add_argument("--draft-id", required=True)

    approve_parser = draft_subparsers.add_parser("approve")
    approve_parser.add_argument("--draft-id", required=True)
    approve_parser.add_argument("--product-key", required=True)
    approve_parser.add_argument("--approved-by", required=True)
    approve_parser.add_argument("--accept", action="append", default=[])
    approve_parser.add_argument("--set", action="append", default=[])

    runtime_parser = subparsers.add_parser("runtime")
    runtime_subparsers = runtime_parser.add_subparsers(dest="runtime_command")
    runtime_subparsers.add_parser("list-product-types")
    runtime_subparsers.add_parser("list-dictionaries")

    export_parser = subparsers.add_parser("export")
    export_subparsers = export_parser.add_subparsers(dest="export_command")
    channel_input_parser = export_subparsers.add_parser("channel-input")
    channel_input_parser.add_argument("--channel", required=True)
    channel_input_parser.add_argument("--product-key", required=True)
    channel_input_parser.add_argument("--price", type=float, default=None,
        help="Target price for price_target_hint in channel_hints (e.g. 4400 for CLP)")

    eval_parser = subparsers.add_parser("eval")
    eval_subparsers = eval_parser.add_subparsers(dest="eval_command")

    eval_subparsers.add_parser("dataset-summary")

    eval_run_task = eval_subparsers.add_parser("run-task")
    eval_run_task.add_argument("--product-type", required=True)
    eval_run_task.add_argument("--task-id", required=True)
    eval_run_task.add_argument("--model", required=True)
    eval_run_task.add_argument("--base-url", default="http://127.0.0.1:1234")
    eval_run_task.add_argument("--temperature", type=float, default=0.1)

    # ── bench ──
    bench_parser = subparsers.add_parser("bench", help="Run local model benchmarks.")
    bench_subparsers = bench_parser.add_subparsers(dest="bench_command")
    bench_run_parser = bench_subparsers.add_parser("run", help="Run benchmark across all task stages.")
    bench_run_parser.add_argument("--model-profile",
        help="Model profile name (e.g. local-default, local-fast). Use 'bench list-profiles' to see all.")
    bench_run_parser.add_argument("--base-url", default="http://127.0.0.1:1234")
    bench_run_parser.add_argument("--n-warmup", type=int, default=1,
        help="Number of warmup runs (discarded from stats)")
    bench_run_parser.add_argument("--n-measure", type=int, default=3,
        help="Number of measurement runs per task")
    bench_run_parser.add_argument("--workspace-dir", default=None,
        help="Override workspace directory")
    bench_list_profiles = bench_subparsers.add_parser("list-profiles",
        help="List available model profiles.")

    # ── dictionary ──
    dict_parser = subparsers.add_parser("dictionary", help="Manage normalized value dictionaries.")
    dict_subparsers = dict_parser.add_subparsers(dest="dictionary_command")

    dict_list = dict_subparsers.add_parser("list", help="List all dictionaries with entry counts.")
    dict_list.set_defaults(dictionary_func="list")

    dict_show = dict_subparsers.add_parser("show", help="Show entries in a dictionary.")
    dict_show.add_argument("name", help="Dictionary name (e.g. sale_formats)")
    dict_show.set_defaults(dictionary_func="show")

    dict_add = dict_subparsers.add_parser("add", help="Add an entry to a dictionary.")
    dict_add.add_argument("name", help="Dictionary name")
    dict_add.add_argument("--code", required=True, help="Internal code value")
    dict_add.add_argument("--label", action="append", default=[],
                          help='Language label: zh-CN=值 or es-CL=valor (can repeat)')
    dict_add.add_argument("--alias", action="append", default=[],
                          help='Search alias (can repeat)')
    dict_add.set_defaults(dictionary_func="add")

    dict_remove = dict_subparsers.add_parser("remove", help="Remove an entry from a dictionary.")
    dict_remove.add_argument("name", help="Dictionary name")
    dict_remove.add_argument("--code", required=True, help="Code to remove")
    dict_remove.set_defaults(dictionary_func="remove")

    # ── product ──
    product_parser = subparsers.add_parser("product", help="Manage approved products.")
    product_subparsers = product_parser.add_subparsers(dest="product_command")

    structure_parser = product_subparsers.add_parser(
        "structure", help="Manage product catalog structure."
    )
    structure_subparsers = structure_parser.add_subparsers(dest="product_structure_command")

    struct_rebuild_parser = structure_subparsers.add_parser(
        "rebuild", help="Rebuild catalog structure for product(s)."
    )
    struct_rebuild_parser.add_argument(
        "--product-key", help="Rebuild structure for a single product key"
    )
    struct_rebuild_parser.add_argument(
        "--all", action="store_true", help="Rebuild structure for all products"
    )

    struct_validate_parser = structure_subparsers.add_parser(
        "validate", help="Validate catalog structure for a product."
    )
    struct_validate_parser.add_argument("--product-key", default=None)
    struct_validate_parser.add_argument("--all", action="store_true")

    struct_doctor_parser = structure_subparsers.add_parser(
        "doctor", help="Diagnose catalog structure issues."
    )
    struct_doctor_parser.add_argument("--product-key", default=None)
    struct_doctor_parser.add_argument("--all", action="store_true")

    model_parser = product_subparsers.add_parser(
        "model", help="Validate canonical catalog_model persistence."
    )
    model_subparsers = model_parser.add_subparsers(dest="product_model_command")

    model_validate_parser = model_subparsers.add_parser(
        "validate", help="Validate catalog_model and its compiled structure."
    )
    model_validate_parser.add_argument("--product-key", default=None)
    model_validate_parser.add_argument("--all", action="store_true")

    model_doctor_parser = model_subparsers.add_parser(
        "doctor", help="Diagnose catalog_model plus media-control consistency."
    )
    model_doctor_parser.add_argument("--product-key", default=None)
    model_doctor_parser.add_argument("--all", action="store_true")

    model_reconcile_parser = model_subparsers.add_parser(
        "reconcile",
        help="Safely sync accepted variant labels into the canonical catalog_model.",
    )
    reconcile_scope = model_reconcile_parser.add_mutually_exclusive_group(
        required=True
    )
    reconcile_scope.add_argument(
        "--product-key",
        action="append",
        help="Product key to reconcile; repeat to process an explicit batch.",
    )
    reconcile_scope.add_argument(
        "--all", action="store_true", help="Check all products."
    )
    model_reconcile_parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply safe changes; without this flag the command is a dry-run.",
    )
    model_reconcile_parser.add_argument(
        "--backup-root",
        help="Backup/audit directory; required with --apply.",
    )
    model_reconcile_parser.add_argument(
        "--reconciled-by",
        help="Operator or agent identity; required with --apply.",
    )

    media_parser = product_subparsers.add_parser(
        "media", help="Manage product-owned media storage."
    )
    media_subparsers = media_parser.add_subparsers(dest="product_media_command")

    media_normalize_parser = media_subparsers.add_parser(
        "normalize", help="Normalize product media into product-local canonical layout."
    )
    media_normalize_parser.add_argument("--product-key")
    media_normalize_parser.add_argument("--all", action="store_true")

    # ── media control plane commands ──
    media_inspect_parser = media_subparsers.add_parser("inspect", help="Inspect registered media assets.")
    media_inspect_parser.add_argument("--product-key", required=True)
    media_inspect_parser.add_argument("--json", action="store_true", default=False)

    media_tree_parser = media_subparsers.add_parser("tree", help="Show media tree grouped by catalog model.")
    media_tree_parser.add_argument("--product-key", required=True)
    media_tree_parser.add_argument("--json", action="store_true", default=False)

    media_doctor_parser = media_subparsers.add_parser("doctor", help="Diagnose media control state.")
    media_doctor_parser.add_argument("--product-key", required=True)
    media_doctor_parser.add_argument("--json", action="store_true", default=False)

    media_orphans_parser = media_subparsers.add_parser("orphans", help="List orphan media files.")
    media_orphans_parser.add_argument("--product-key", required=True)
    media_orphans_parser.add_argument("--json", action="store_true", default=False)

    media_replace_parser = media_subparsers.add_parser("replace", help="Replace a registered media file.")
    media_replace_parser.add_argument("--product-key", required=True)
    media_replace_parser.add_argument("--asset-key", required=True)
    media_replace_parser.add_argument("--file", required=True)
    media_replace_parser.add_argument("--patched-by", required=True)
    media_replace_parser.add_argument("--dry-run", action="store_true", default=False)

    media_set_role_parser = media_subparsers.add_parser("set-role", help="Change an asset's sub-role.")
    media_set_role_parser.add_argument("--product-key", required=True)
    media_set_role_parser.add_argument("--asset-key", required=True)
    media_set_role_parser.add_argument("--role", required=True)
    media_set_role_parser.add_argument("--patched-by", required=True)
    media_set_role_parser.add_argument("--dry-run", action="store_true", default=False)

    media_reorder_parser = media_subparsers.add_parser("reorder", help="Reorder a media asset.")
    media_reorder_parser.add_argument("--product-key", required=True)
    media_reorder_parser.add_argument("--asset-key", required=True)
    media_reorder_parser.add_argument("--sort-order", type=int, required=True)
    media_reorder_parser.add_argument("--patched-by", required=True)
    media_reorder_parser.add_argument("--dry-run", action="store_true", default=False)

    media_remove_parser = media_subparsers.add_parser("remove", help="Remove a registered media asset.")
    media_remove_parser.add_argument("--product-key", required=True)
    media_remove_parser.add_argument("--asset-key", required=True)
    media_remove_parser.add_argument("--patched-by", required=True)
    media_remove_parser.add_argument("--dry-run", action="store_true", default=False)

    media_gc_parser = media_subparsers.add_parser("gc", help="Garbage-collect orphan media files.")
    media_gc_parser.add_argument("--product-key", required=True)
    media_gc_parser.add_argument("--patched-by", required=True)
    media_gc_parser.add_argument("--apply", action="store_true", default=False)

    patch_parser = product_subparsers.add_parser("patch", help="Patch an approved product's fields.")
    patch_parser.add_argument("--product-key", required=True)
    patch_parser.add_argument("--patched-by", required=True)
    patch_parser.add_argument("--set", action="append", default=[],
        help='Field path=value, e.g. localized_texts.title.es-CL="Nuevo título"')
    patch_parser.add_argument("--dry-run", action="store_true", default=False,
        help="Validate and show diff without writing.")

    # ── product paris-color ──
    paris_color_parser = product_subparsers.add_parser(
        "paris-color", help="Manage Paris color mappings for a product."
    )
    paris_color_subparsers = paris_color_parser.add_subparsers(dest="product_paris_color_command")

    pcis_show_parser = paris_color_subparsers.add_parser("show", help="Show Paris color mapping.")
    pcis_show_parser.add_argument("--product-key", required=True)

    pcis_infer_parser = paris_color_subparsers.add_parser("infer", help="Re-infer Paris color mapping.")
    pcis_infer_parser.add_argument("--product-key", required=True)
    pcis_infer_parser.add_argument("--style-key", default=None, help="Style key (optional)")
    pcis_infer_parser.add_argument("--color-key", default=None, help="Color key (optional)")

    # ── paris ──
    paris_parser = subparsers.add_parser("paris", help="Paris platform operations.")
    paris_subparsers = paris_parser.add_subparsers(dest="paris_command")

    color_options_parser = paris_subparsers.add_parser("color-options", help="Paris color options.")
    color_options_subparsers = color_options_parser.add_subparsers(dest="color_options_command")

    color_export_parser = color_options_subparsers.add_parser("export", help="Export Paris color options registry.")
    color_export_parser.add_argument("--format", choices=["json", "csv"], default="json",
                                     help="Export format (default: json)")

    # ── paris mapping-readiness ───────────────────────────────────────
    mapping_readiness_parser = paris_subparsers.add_parser(
        "mapping-readiness",
        help="Check Paris mapping readiness: every style/color in catalog_model has a corresponding entry in channel_mappings.paris",
    )
    mapping_readiness_parser.add_argument("--product-key", required=True,
                                          help="Product key to check")

    # ── inventory ──────────────────────────────────────────────────────
    inventory_parser = subparsers.add_parser(
        "inventory", help="Manage inventory balances, movements, and backups."
    )
    inventory_subparsers = inventory_parser.add_subparsers(dest="inventory_command")

    inv_reconcile = inventory_subparsers.add_parser(
        "reconcile",
        help="Reconcile canonical variants with inventory balances (dry-run by default).",
    )
    inv_reconcile.add_argument("--product-key", required=True)
    inv_reconcile.add_argument("--apply", action="store_true", default=False,
                               help="Apply safe lifecycle changes; without this the command is a dry-run.")
    inv_reconcile.add_argument("--json", action="store_true", default=False)

    inv_show = inventory_subparsers.add_parser(
        "show", help="Show inventory balances for a product."
    )
    inv_show.add_argument("--product-key", required=True)
    inv_show.add_argument("--json", action="store_true", default=False)

    inv_adjust = inventory_subparsers.add_parser(
        "adjust", help="Atomically adjust one variant's on-hand quantity."
    )
    inv_adjust.add_argument("--product-key", required=True)
    inv_adjust.add_argument("--style-key", required=True)
    inv_adjust.add_argument("--variant-key", required=True)
    inv_adjust.add_argument("--delta", type=_positive_int_arg, required=True)
    inv_adjust.add_argument("--direction", choices=["increase", "decrease"], required=True)
    inv_adjust.add_argument(
        "--reason",
        choices=[
            "opening_balance", "purchase_receipt", "customer_return",
            "stock_count", "manual_correction", "damage", "loss", "other",
        ],
        required=True,
    )
    inv_adjust.add_argument("--actor", required=True)
    inv_adjust.add_argument("--idempotency-key", required=True)
    inv_adjust.add_argument("--expected-revision", type=_positive_int_arg, required=True)
    inv_adjust.add_argument("--note", default=None)
    inv_adjust.add_argument("--json", action="store_true", default=False)

    inv_movements = inventory_subparsers.add_parser(
        "movements", help="List inventory movements with stable sorting and pagination."
    )
    inv_movements.add_argument("--product-key", required=True)
    inv_movements.add_argument("--style-key", default=None)
    inv_movements.add_argument("--variant-key", default=None)
    inv_movements.add_argument("--limit", type=_limit_arg, default=50)
    inv_movements.add_argument("--offset", type=_offset_arg, default=0)
    inv_movements.add_argument("--from", dest="occurred_from", default=None,
                               help="UTC ISO-8601 lower bound (inclusive).")
    inv_movements.add_argument("--to", dest="occurred_to", default=None,
                               help="UTC ISO-8601 upper bound (inclusive).")
    inv_movements.add_argument("--json", action="store_true", default=False)

    inv_doctor = inventory_subparsers.add_parser(
        "doctor", help="Diagnose inventory integrity for a product."
    )
    inv_doctor.add_argument("--product-key", required=True)
    inv_doctor.add_argument("--json", action="store_true", default=False)

    inv_backup = inventory_subparsers.add_parser(
        "backup", help="Publish one validated inventory snapshot (full database)."
    )
    inv_backup.add_argument("--json", action="store_true", default=False)

    inv_restore = inventory_subparsers.add_parser(
        "restore", help="Validate and restore a backup manifest (dry-run by default)."
    )
    inv_restore.add_argument("--manifest", required=True,
                             help="Path to the backup manifest.json.")
    inv_restore.add_argument("--apply", action="store_true", default=False,
                             help="Apply the restore by replacing the live database.")
    inv_restore.add_argument("--json", action="store_true", default=False)

    return parser


def _parse_fact_args(raw_facts: list[str]) -> dict[str, object]:
    parsed: dict[str, object] = {}
    for item in raw_facts:
        if "=" not in item:
            raise IntakeError(f"Invalid --fact format: {item}")
        key, value = item.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            raise IntakeError(f"Invalid --fact key: {item}")
        if "," in value:
            parsed[key] = [part.strip() for part in value.split(",") if part.strip()]
        else:
            parsed[key] = value
    return parsed


def _run_draft_intake(args: argparse.Namespace) -> int:
    # Parse --media arguments: path|variant_key|sub_role
    media = []
    if args.media:
        for item in args.media:
            parts = item.split("|", 2)
            path = parts[0]
            variant_key = parts[1] if len(parts) > 1 and parts[1] else None
            sub_role = parts[2] if len(parts) > 2 and parts[2] else None
            media.append({
                "source_path": path,
                "variant_key": variant_key,
                "sub_role": sub_role or "detail",
            })

    # Parse --media-json: structured media manifest from file
    if args.media_json:
        import json
        try:
            with open(args.media_json, encoding="utf-8") as f:
                media_from_json = json.load(f)
            if not isinstance(media_from_json, list):
                raise IntakeError("--media-json must be a JSON array")
            media = media_from_json
        except IntakeError:
            raise
        except Exception as exc:
            raise IntakeError(f"Failed to read --media-json: {exc}") from exc

    request = IntakeRequest(
        product_type=args.product_type,
        sale_format=args.sale_format,
        units_per_pack=args.units_per_pack,
        source_language=args.lang,
        name=args.name,
        description=args.description,
        facts=_parse_fact_args(args.fact),
        images=args.image,
        media=media if media else None,
    )
    draft_id, path = create_intake(request)
    print("草稿已创建")
    print(f"draft_id: {draft_id}")
    print(f"path: {path}")
    return 0


def _run_draft_infer(args: argparse.Namespace) -> int:
    request = InferRequest(
        draft_id=args.draft_id,
        model=args.model,
        text_model=args.text_model,
        image_model=args.image_model,
        copy_model=args.copy_model,
        detail_model=args.detail_model,
        polish_model=args.polish_model,
        model_profile=args.model_profile,
        skip_model_preflight=args.skip_model_preflight,
        temperature=args.temperature,
        base_url=args.base_url,
    )
    inference, path = run_infer(request)
    print("推断完成")
    print(f"draft_id: {args.draft_id}")
    print(f"path: {path}")
    print(
        json.dumps(
            {
                "fields": sorted(inference["field_suggestions"].keys()),
                "model": inference["model_info"]["model"],
                "task_models": inference["model_info"]["task_models"],
                "selection_trace": inference["model_info"].get("selection_trace", {}),
                "model_profile": inference["model_info"].get("model_profile"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _run_draft_review(args: argparse.Namespace) -> int:
    review, path = build_review(args.draft_id)
    print("审核稿已生成")
    print(f"draft_id: {args.draft_id}")
    print(f"path: {path}")
    print(
        json.dumps(
            {
                "is_ready_for_approval": review["review_summary"]["is_ready_for_approval"],
                "blocking_missing_fields": review["blocking_missing_fields"],
                "needs_review": sorted(review["needs_review"].keys()),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _parse_set_args(raw_set_fields: list[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in raw_set_fields:
        if "=" not in item:
            raise ApproveError(f"Invalid --set format: {item}")
        key, value = item.split("=", 1)
        parsed[key.strip()] = value.strip()
    return parsed


def _run_draft_approve(args: argparse.Namespace) -> int:
    request = ApproveRequest(
        draft_id=args.draft_id,
        product_key=args.product_key,
        approved_by=args.approved_by,
        accept_fields=args.accept,
        set_fields=_parse_set_args(args.set),
    )
    product, product_path, approval_path = approve_draft(request)
    print("审核通过并已入库")
    print(f"product_key: {product['product_key']}")
    print(f"product_path: {product_path}")
    print(f"approval_path: {approval_path}")
    return 0


def _run_runtime_list_product_types() -> int:
    print(json.dumps(list_product_types(), ensure_ascii=False, indent=2))
    return 0


def _run_runtime_list_dictionaries() -> int:
    print(json.dumps(list_dictionaries(), ensure_ascii=False, indent=2))
    return 0


def _run_export_channel_input(args: argparse.Namespace) -> int:
    request = ExportChannelInputRequest(
        channel=args.channel,
        product_key=args.product_key,
        price=args.price,
    )
    payload, path = export_channel_input(request)
    print("渠道输入已导出")
    print(f"channel: {payload['channel']}")
    print(f"product_key: {payload['product_key']}")
    print(f"path: {path}")
    return 0


def _run_eval_dataset_summary() -> int:
    print(json.dumps(dataset_summary(), ensure_ascii=False, indent=2))
    return 0


def _run_eval_run_task(args: argparse.Namespace) -> int:
    payload, path = run_eval_task(
        EvalRunTaskRequest(
            product_type=args.product_type,
            task_id=args.task_id,
            model=args.model,
            base_url=args.base_url,
            temperature=args.temperature,
        )
    )
    print("评估运行完成")
    print(f"path: {path}")
    print(
        json.dumps(
            {
                "product_type": payload["product_type"],
                "task_id": payload["task_id"],
                "model_id": payload["model_id"],
                "cases_total": payload["cases_total"],
                "contract_success_rate": payload["contract_success_rate"],
                "pass_rate": payload["pass_rate"],
                "avg_latency_ms": payload["avg_latency_ms"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _run_bench_run(args: argparse.Namespace) -> int:
    result = run_bench(
        base_url=args.base_url,
        model_profile=args.model_profile,
        n_warmup=args.n_warmup,
        n_measure=args.n_measure,
        workspace_dir=args.workspace_dir,
    )
    print("基准测试完成")
    print(f"输出路径: {result['output_path']}")
    print(
        json.dumps(
            {
                "task_models": result["task_models"],
                "summary": result["summary"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _run_bench_list_profiles() -> int:
    from runtime.local_model_policy import list_profiles
    profiles = list_profiles()
    print("可用模型 profile:")
    for p in profiles:
        label = p.get("label", "")
        print(f"  {p['profile']}: {label}")
    return 0


def _run_product_patch(args: argparse.Namespace) -> int:
    """Execute: product-core product patch --product-key ... --patched-by ... --set ..."""
    set_fields = {}
    for item in args.set:
        if "=" not in item:
            raise ProductPatchError(f"Invalid --set format: {item}")
        key, value = item.split("=", 1)
        set_fields[key.strip()] = value.strip()

    if not set_fields:
        raise ProductPatchError("At least one --set is required")

    request = ProductPatchRequest(
        product_key=args.product_key,
        patched_by=args.patched_by,
        set_fields=set_fields,
        dry_run=args.dry_run,
    )
    result = patch_product(request)

    if result.dry_run:
        print("[dry-run] 以下变更会被应用:\n")
    else:
        print("补丁已应用\n")

    for change in result.patched_fields:
        old_display = json.dumps(change["old_value"], ensure_ascii=False)
        new_display = json.dumps(change["new_value"], ensure_ascii=False)
        print(f"  {change['path']}:")
        print(f"    old: {old_display}")
        print(f"    new: {new_display}")

    print()
    print(f"  product_key: {result.product_key}")
    print(f"  product_path: {result.product_path}")
    if not result.dry_run:
        print(f"  patch_log_path: {result.patch_log_path}")
    print(f"  version: {result.version_before} → {result.version_after}")
    if result.dry_run:
        print("\n  (dry-run: 未写入)")
    print()
    return 0


def _run_paris_color_options_export(args: argparse.Namespace) -> int:
    """Execute: product-core paris color-options export --format json|csv"""
    from datetime import datetime
    from pathlib import Path
    from core.paris_color_registry import (
        load_raw_paris_color_snapshot,
        normalize_paris_color_options,
        export_registry_json,
        export_registry_csv,
        compute_snapshot_hash,
    )
    from runtime.paths import paris_color_registry_path, paris_snapshot_path, paris_csv_export_path

    # Try to load from snapshot
    snapshot_path = paris_snapshot_path()
    if not snapshot_path.exists():
        print("ERROR: Paris color snapshot not found", file=sys.stderr)
        return 2

    raw = load_raw_paris_color_snapshot(snapshot_path)

    import json as _json
    from datetime import datetime
    from pathlib import Path
    alias_path = Path(__file__).resolve().parents[2] / "src" / "runtime" / "dictionaries" / "paris_color_aliases.json"
    alias_rules = _json.loads(alias_path.read_text(encoding="utf-8"))

    registry = normalize_paris_color_options(raw, alias_rules)

    # Add snapshot metadata
    registry["color_options_snapshot"] = {
        "attribute_id": "705bb298-6558-425c-9a4c-3e1b65c73060",
        "source_path": str(snapshot_path),
        "snapshot_hash": compute_snapshot_hash(snapshot_path),
        "loaded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }

    fmt = getattr(args, "format", "json")
    if fmt == "csv":
        csv_text = export_registry_csv(registry)
        print(csv_text)
        # Also write to export path
        csv_path = paris_csv_export_path()
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        csv_path.write_text(csv_text, encoding="utf-8")
        print(f"\nCSV written to: {csv_path}")
        return 0

    # JSON format
    exported = export_registry_json(registry)
    print(json.dumps(exported, ensure_ascii=False, indent=2))

    # Write to registry path
    reg_path = paris_color_registry_path()
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    reg_path.write_text(
        json.dumps(registry, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"\nRegistry written to: {reg_path}")
    return 0


def _run_paris_mapping_readiness(args: argparse.Namespace) -> int:
    """Execute: product-core paris mapping-readiness --product-key <key>

    Checks that every style/color in catalog_model has a corresponding
    entry in channel_mappings.paris. Reports any missing nodes.
    """
    from runtime.product_store import read_product

    try:
        product = read_product(args.product_key)
    except Exception as exc:
        print(f"ERROR: Cannot read product '{args.product_key}': {exc}", file=sys.stderr)
        return 2

    model = product.get("catalog_model", {})
    cm = product.get("channel_mappings", {})
    paris_cm = cm.get("paris", {})

    # Check catalog_model exists
    if not model:
        print(json.dumps({
            "product_key": args.product_key,
            "ready": False,
            "issues": ["catalog_model missing from product"],
        }, ensure_ascii=False, indent=2))
        return 1

    # Check channel_mappings.paris exists
    if not paris_cm:
        print(json.dumps({
            "product_key": args.product_key,
            "ready": False,
            "issues": ["channel_mappings.paris missing from product"],
            "model_styles": [
                s.get("style_key", "?")
                for s in model.get("styles", [])
            ],
        }, ensure_ascii=False, indent=2))
        return 1

    model_styles = model.get("styles", [])
    cm_styles = paris_cm.get("styles", [])
    cm_style_map: dict[str, dict] = {}
    for s in cm_styles:
        sk = s.get("style_key", "")
        if sk:
            cm_colors = {c.get("color_key", ""): c for c in s.get("colors", []) if c.get("color_key")}
            cm_style_map[sk] = {
                "style_key": sk,
                "color_keys": set(cm_colors.keys()),
                "colors": cm_colors,
            }

    issues: list[str] = []
    missing_entries: list[dict] = []
    covered: int = 0
    total: int = 0

    for ms in model_styles:
        sk = ms.get("style_key", "")
        if not sk:
            continue
        for color in ms.get("colors", []):
            ck = color.get("color_key", "")
            if not ck:
                continue
            total += 1
            cm_style = cm_style_map.get(sk)
            if cm_style is None:
                missing_entries.append({
                    "style_key": sk,
                    "color_key": ck,
                    "reason": f"Style '{sk}' not found in channel_mappings.paris.styles",
                })
                issues.append(f"style '{sk}' not in channel_mappings.paris")
                continue
            if ck not in cm_style["color_keys"]:
                missing_entries.append({
                    "style_key": sk,
                    "color_key": ck,
                    "reason": f"Color '{ck}' in style '{sk}' not found in channel_mappings.paris",
                })
                issues.append(f"color '{ck}' under style '{sk}' not mapped in channel_mappings.paris")
                continue
            covered += 1

    ready = len(issues) == 0 and total > 0

    report = {
        "product_key": args.product_key,
        "ready": ready,
        "total_model_colors": total,
        "mapped_colors": covered,
        "unmapped_colors": total - covered,
        "issues": issues,
        "missing_entries": missing_entries,
        "model_has_styles": len(model_styles) > 0,
        "paris_has_styles": len(cm_styles) > 0,
    }

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if ready else 1


def _run_product_paris_color_show(args: argparse.Namespace) -> int:
    """Execute: product-core product paris-color show --product-key <key>"""
    from runtime.product_store import read_product

    try:
        product = read_product(args.product_key)
    except Exception as exc:
        print(f"ERROR: Cannot read product '{args.product_key}': {exc}", file=sys.stderr)
        return 2

    paris = product.get("channel_mappings", {}).get("paris")
    if not paris:
        print(f"No Paris color mapping found for product '{args.product_key}'")
        return 0

    print(f"Product: {args.product_key}")
    print(f"Color mapping version: {paris.get('color_mapping_version', 'N/A')}")
    print()

    for style in paris.get("styles", []):
        print(f"  Style: {style.get('style_key', '?')}")
        for color in style.get("colors", []):
            mapping = color.get("paris_color_mapping", {})
            status = mapping.get("status", "N/A")
            selected = mapping.get("selected", {})
            label = selected.get("label", "N/A") if selected else "N/A"
            confidence = mapping.get("confidence", "N/A")
            reason = mapping.get("reason", "")
            print(f"    Color: {color.get('color_label', '?')} ({color.get('color_key', '?')})")
            print(f"      Status: {status}")
            print(f"      Selected: {label}")
            print(f"      Confidence: {confidence}")
            print(f"      Reason: {reason}")

    return 0


def _run_product_paris_color_infer(args: argparse.Namespace) -> int:
    """Execute: product-core product paris-color infer --product-key <key>"""
    from core.paris_color_mapping_store import upsert_paris_color_mapping, get_paris_color_mapping, mark_stale_if_revision_changed
    from core.paris_color_registry import load_raw_paris_color_snapshot, normalize_paris_color_options
    from core.color_analysis_engine import analyze_color_node_assets
    from core.paris_color_mapper import coarse_filter_candidates, choose_paris_color_with_llm
    from core.paris_color_node_reader import validate_paris_color_nodes
    from runtime.product_store import read_product, write_product
    from pathlib import Path
    from datetime import datetime

    import json as _json
    from runtime.paths import paris_snapshot_path
    alias_path = Path(__file__).resolve().parents[2] / "src" / "runtime" / "dictionaries" / "paris_color_aliases.json"
    alias_rules = _json.loads(alias_path.read_text(encoding="utf-8"))
    snapshot_path = paris_snapshot_path()

    if not snapshot_path.exists():
        print("ERROR: Paris color snapshot not found", file=sys.stderr)
        return 2

    raw = load_raw_paris_color_snapshot(snapshot_path)
    registry = normalize_paris_color_options(raw, alias_rules)

    product = read_product(args.product_key)

    # Phase 1: Validate all nodes using shared reader
    report = validate_paris_color_nodes(product)
    if not report["ok"]:
        print(f"ERROR: Paris color inference blocked by {len(report['issues'])} issue(s):\n")
        for issue in report["issues"]:
            code = issue.get("code", "?")
            msg = issue.get("message", "")
            sk = issue.get("style_key", "")
            ck = issue.get("color_key", "")
            if sk and ck:
                print(f"  [{code}] {sk}/{ck}: {msg}")
            else:
                print(f"  [{code}] {msg}")
        print(f"\nProduct '{args.product_key}' NOT updated due to validation failures.")
        return 2

    # Phase 2: Run inference on validated nodes
    for node in report["nodes"]:
        style_key = node["style_key"]
        color_key = node["color_key"]
        color_label = node["color_label"]
        style_label = node["style_label"]

        if args.style_key and style_key != args.style_key:
            continue
        if args.color_key and color_key != args.color_key:
            continue

        # Run analysis
        analysis = analyze_color_node_assets(node["hero_paths"], node["detail_paths"])

        # Check for stale mapping
        existing = get_paris_color_mapping(product, style_key, color_key)
        if existing:
            mapping = existing.get("paris_color_mapping", {})
            mapping = mark_stale_if_revision_changed(mapping, analysis.get("media_revision", ""))
            if mapping.get("status") == "stale":
                print(f"  {style_key}/{color_key}: media changed, marking stale")

        # Run mapper
        candidates = coarse_filter_candidates(color_label, analysis, registry)
        result = choose_paris_color_with_llm(
            product_type=product.get("product_type", ""),
            style_label=style_label,
            color_label=color_label,
            analysis=analysis,
            candidates=candidates,
            client=None,
        )

        # Add analysis + inference metadata
        result["analysis"] = analysis
        result["inference"] = {
            "engine": "local-llm" if candidates else "fallback",
            "model": "deterministic",
            "inferred_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        }

        payload = {
            "color_key": color_key,
            "color_label": color_label,
            "paris_color_mapping": result,
        }

        product = upsert_paris_color_mapping(product, style_key, color_key, payload)
        selected_label = result.get('selected', {}).get('label', 'N/A') if result.get('selected') else 'N/A'
        print(f"  {style_key}/{color_key}: {result['status']} ({selected_label})")

    # Write updated product
    write_product(args.product_key, product)
    print(f"\nProduct '{args.product_key}' updated with Paris color mappings.")
    return 0


def _run_product_structure_rebuild(args: argparse.Namespace) -> int:
    """Execute: product-core product structure rebuild --product-key X or --all"""
    from core.catalog_structure import rebuild_product_catalog_structure

    if not args.product_key and not args.all:
        print("ERROR: specify --product-key or --all", file=sys.stderr)
        return 2

    repository = _catalog_repository_from_args(args)
    if args.product_key:
        cs = rebuild_product_catalog_structure(
            args.product_key,
            repository=repository,
        )
        print(f"Catalog structure rebuilt for {args.product_key}")
        print(f"  status: {cs['mapping_status']}")
        print(f"  styles: {len(cs['styles'])}")
        return 0

    if args.all:
        keys = _list_products(repository)
        if not keys:
            print("No products found")
            return 0
        for key in keys:
            cs = rebuild_product_catalog_structure(key, repository=repository)
            print(f"  {key}: {cs['mapping_status']} ({len(cs['styles'])} styles)")
        print(f"Rebuilt structure for {len(keys)} products")
        return 0

    return 2


def _run_product_structure_validate(args: argparse.Namespace) -> int:
    """Execute: product-core product structure validate --product-key X or --all"""
    from core.catalog_structure import validate_product_catalog_structure

    if not args.product_key and not args.all:
        print("ERROR: specify --product-key or --all", file=sys.stderr)
        return 2

    repository = _catalog_repository_from_args(args)
    if args.all:
        reports = [
            validate_product_catalog_structure(product_key, repository=repository)
            for product_key in _list_products(repository)
        ]
        print(json.dumps(reports, ensure_ascii=False, indent=2))
        return 0 if all(report["ok"] for report in reports) else 2

    report = validate_product_catalog_structure(
        args.product_key,
        repository=repository,
    )
    if report["ok"] and report["mapping_status"] != "invalid":
        print(f"Catalog structure for {args.product_key}: {report['mapping_status']}")
        if report["warnings"]:
            for w in report["warnings"]:
                print(f"  warning: {w}")
        return 0
    else:
        print(f"Catalog structure for {args.product_key}: {report['mapping_status']}", file=sys.stderr)
        for e in report.get("errors", []):
            print(f"  error: {e}", file=sys.stderr)
        for w in report.get("warnings", []):
            print(f"  warning: {w}", file=sys.stderr)
        return 2


def _run_product_media_normalize(args: argparse.Namespace) -> int:
    from core.product_media_storage import normalize_product_media_storage

    if args.product_key:
        product = normalize_product_media_storage(args.product_key)
        print(f"Product media normalized for {args.product_key}")
        print(f"  status: {product['catalog_structure']['mapping_status']}")
        print(f"  media_assets: {len(product.get('media_assets', []))}")
        return 0

    if args.all:
        from runtime.product_store import list_products

        keys = list_products()
        if not keys:
            print("No products found")
            return 0
        for key in keys:
            product = normalize_product_media_storage(key)
            print(
                f"  {key}: {product['catalog_structure']['mapping_status']} "
                f"({len(product.get('media_assets', []))} assets)"
            )
        print(f"Normalized media for {len(keys)} products")
        return 0

    print("ERROR: specify --product-key or --all", file=sys.stderr)
    return 2


def _run_media_inspect(args: argparse.Namespace) -> int:
    from core.media_control.reader import inspect_product_media

    repository = _catalog_repository_from_args(args)
    product = _read_product(args.product_key, repository)
    report = inspect_product_media(product)
    _print_json_or_summary(report, getattr(args, "json", False))
    return 0


def _run_media_tree(args: argparse.Namespace) -> int:
    from core.media_control.reader import product_media_tree

    repository = _catalog_repository_from_args(args)
    product = _read_product(args.product_key, repository)
    tree = product_media_tree(product)
    _print_json_or_summary(tree, getattr(args, "json", False))
    return 0


def _run_media_doctor(args: argparse.Namespace) -> int:
    from core.media_control.doctor import diagnose_media_control_state

    repository = _catalog_repository_from_args(args)
    product = _read_product(args.product_key, repository)
    report = diagnose_media_control_state(
        product,
        _product_dir(args.product_key, repository),
        repository=repository,
    )
    _print_json_or_summary(report, getattr(args, "json", False))
    return 0 if report["ok"] else 2


def _run_media_orphans(args: argparse.Namespace) -> int:
    from core.media_control.reader import find_orphan_media_files

    repository = _catalog_repository_from_args(args)
    product = _read_product(args.product_key, repository)
    orphans = find_orphan_media_files(
        product,
        _product_dir(args.product_key, repository),
    )
    payload = {
        "product_key": args.product_key,
        "orphan_count": len(orphans),
        "orphans": [str(p) for p in orphans],
    }
    _print_json_or_summary(payload, getattr(args, "json", False))
    return 0


def _run_media_replace(args: argparse.Namespace) -> int:
    from pathlib import Path
    from core.media_control.service import replace_media_asset

    result = replace_media_asset(
        args.product_key,
        args.asset_key,
        Path(args.file),
        patched_by=args.patched_by,
        dry_run=args.dry_run,
    )
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0


def _run_media_set_role(args: argparse.Namespace) -> int:
    from core.media_control.service import set_media_role

    result = set_media_role(
        args.product_key,
        args.asset_key,
        args.role,
        patched_by=args.patched_by,
        dry_run=args.dry_run,
    )
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0


def _run_media_reorder(args: argparse.Namespace) -> int:
    from core.media_control.service import reorder_media_asset

    result = reorder_media_asset(
        args.product_key,
        args.asset_key,
        args.sort_order,
        patched_by=args.patched_by,
        dry_run=args.dry_run,
    )
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0


def _run_media_remove(args: argparse.Namespace) -> int:
    from core.media_control.service import remove_media_asset

    result = remove_media_asset(
        args.product_key,
        args.asset_key,
        patched_by=args.patched_by,
        dry_run=args.dry_run,
    )
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0


def _run_media_gc(args: argparse.Namespace) -> int:
    from core.media_control.service import gc_orphan_media

    result = gc_orphan_media(
        args.product_key,
        patched_by=args.patched_by,
        dry_run=not args.apply,
    )
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return 0


def _print_json_or_summary(payload: dict, as_json: bool) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _run_product_structure_doctor(args: argparse.Namespace) -> int:
    """Execute: product-core product structure doctor --product-key X or --all"""
    repository = _catalog_repository_from_args(args)

    if args.product_key:
        product = _read_product(args.product_key, repository)
        report = diagnose_product_catalog(product, repository=repository)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 2

    if args.all:
        keys = _list_products(repository)
        reports = []
        for pk in keys:
            try:
                product = _read_product(pk, repository)
                reports.append(diagnose_product_catalog(product, repository=repository))
            except Exception as exc:
                reports.append({"product_key": pk, "ok": False, "issues": [f"read error: {exc}"],
                                "warnings": [], "orphan_file_count": 0, "style_counts": {}})
        print(json.dumps(reports, ensure_ascii=False, indent=2))
        return 0 if all(r["ok"] for r in reports) else 2

    print("ERROR: --product-key or --all is required", file=sys.stderr)
    return 2


def _run_product_model_validate(args: argparse.Namespace) -> int:
    """Execute: product-core product model validate --product-key X or --all"""
    from core.catalog_model_health import validate_product_catalog_model

    if not args.product_key and not args.all:
        print("ERROR: --product-key or --all is required", file=sys.stderr)
        return 2

    repository = _catalog_repository_from_args(args)

    if args.product_key:
        report = validate_product_catalog_model(
            _read_product(args.product_key, repository),
            repository=repository,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 2

    if args.all:
        reports = [
            validate_product_catalog_model(
                _read_product(product_key, repository),
                repository=repository,
            )
            for product_key in _list_products(repository)
        ]
        print(json.dumps(reports, ensure_ascii=False, indent=2))
        return 0 if all(report["ok"] for report in reports) else 2

    print("ERROR: --product-key or --all is required", file=sys.stderr)
    return 2


def _run_product_model_doctor(args: argparse.Namespace) -> int:
    """Execute: product-core product model doctor --product-key X or --all"""
    from core.catalog_model_health import doctor_product_catalog_model

    if not args.product_key and not args.all:
        print("ERROR: --product-key or --all is required", file=sys.stderr)
        return 2

    repository = _catalog_repository_from_args(args)

    if args.product_key:
        report = doctor_product_catalog_model(
            _read_product(args.product_key, repository),
            _product_dir(args.product_key, repository),
            repository=repository,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 2

    if args.all:
        reports = []
        for product_key in _list_products(repository):
            product = _read_product(product_key, repository)
            reports.append(
                doctor_product_catalog_model(
                    product,
                    _product_dir(product_key, repository),
                    repository=repository,
                )
            )
        print(json.dumps(reports, ensure_ascii=False, indent=2))
        return 0 if all(report["ok"] for report in reports) else 2

    print("ERROR: --product-key or --all is required", file=sys.stderr)
    return 2


def _run_product_model_reconcile(args: argparse.Namespace) -> int:
    """Execute a strict label-only legacy model reconciliation."""
    from core.catalog_model_reconcile import reconcile_product_catalog_model

    repository = _catalog_repository_from_args(args)
    if repository is None:
        from runtime.paths import products_root

        repository = CatalogRepository(products_root())

    product_keys = sorted(args.product_key or _list_products(repository))
    results = [
        reconcile_product_catalog_model(
            product_key,
            repository=repository,
            apply=args.apply,
            backup_root=args.backup_root,
            reconciled_by=args.reconciled_by,
        )
        for product_key in product_keys
    ]
    accepted_statuses = {
        "safe_dry_run",
        "applied",
        "already_consistent",
    }
    payload = {
        "operation": "catalog_model_reconcile",
        "apply": args.apply,
        "summary": {
            "total": len(results),
            "safe_dry_run": sum(
                result["status"] == "safe_dry_run" for result in results
            ),
            "applied": sum(result["status"] == "applied" for result in results),
            "already_consistent": sum(
                result["status"] == "already_consistent" for result in results
            ),
            "blocked": sum(result["status"] == "blocked" for result in results),
            "rolled_back": sum(
                result["status"] == "rolled_back" for result in results
            ),
        },
        "results": results,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if all(result["status"] in accepted_statuses for result in results) else 2


# ── inventory CLI ────────────────────────────────────────────────────────


def _positive_int_arg(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("必须为整数") from exc
    if number <= 0:
        raise argparse.ArgumentTypeError("必须为正整数")
    return number


def _limit_arg(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("limit 必须为整数") from exc
    if not 1 <= number <= 200:
        raise argparse.ArgumentTypeError("limit 必须在 1 到 200 之间")
    return number


def _offset_arg(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("offset 必须为整数") from exc
    if number < 0:
        raise argparse.ArgumentTypeError("offset 必须为非负整数")
    return number


def _inventory_context() -> tuple[CatalogRepository, object]:
    """Build inventory dependencies all derived from PRODUCT_CORE_WORKSPACE_DIR.

    products live under ``<workspace>/state/products``, the SQLite database
    under ``<workspace>/state/inventory/inventory.sqlite3``, and backup/log/tmp
    under ``<workspace>/backups|logs|tmp/inventory``.  ``--products-root`` is
    rejected earlier for inventory commands, so it is never accepted here.
    """
    from runtime.paths import workspace_root
    from runtime.inventory_repository import InventoryRepository

    workspace = workspace_root()
    catalog_repository = CatalogRepository(workspace / "state" / "products")
    inventory_repository = InventoryRepository(workspace_dir=workspace)
    return catalog_repository, inventory_repository


def _normalize_utc_filter(value: str) -> str:
    from datetime import datetime, timezone

    text = value.strip()
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise InventoryError(
            "invalid_request", "时间参数必须为有效的 ISO-8601 时间"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InventoryError("invalid_request", "时间参数必须包含时区信息")
    return parsed.astimezone(timezone.utc).isoformat(
        timespec="microseconds"
    ).replace("+00:00", "Z")


def _balance_to_dict(balance) -> dict[str, object]:
    return {
        "product_key": balance.product_key,
        "style_key": balance.style_key,
        "variant_key": balance.variant_key,
        "on_hand": balance.on_hand,
        "status": balance.status,
        "archived_at": balance.archived_at,
        "revision": balance.revision,
        "updated_at": balance.updated_at,
    }


def _movement_to_dict(movement) -> dict[str, object]:
    return {
        "movement_id": movement.movement_id,
        "product_key": movement.product_key,
        "style_key": movement.style_key,
        "variant_key": movement.variant_key,
        "delta": movement.delta,
        "direction": movement.direction.value,
        "reason": movement.reason.value,
        "quantity_before": movement.quantity_before,
        "quantity_after": movement.quantity_after,
        "note": movement.note,
        "actor": movement.actor,
        "idempotency_key": movement.idempotency_key,
        "occurred_at": movement.occurred_at,
        "revision_after": movement.revision_after,
    }


def _run_inventory_reconcile(args: argparse.Namespace) -> int:
    from core.inventory.service import InventoryService

    catalog, inventory = _inventory_context()
    report = InventoryService(catalog, inventory).reconcile(
        args.product_key,
        apply=args.apply,
    )
    payload = {
        "command": "inventory reconcile",
        "product_key": args.product_key,
        "apply": args.apply,
        "blocking": report.blocking,
        "actions": [
            {
                "kind": action.kind,
                "product_key": action.product_key,
                "style_key": action.style_key,
                "variant_key": action.variant_key,
                "on_hand": action.on_hand,
            }
            for action in report.actions
        ],
        "summary": {
            kind: sum(1 for action in report.actions if action.kind == kind)
            for kind in sorted(RECONCILE_ACTION_KINDS)
        },
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif report.blocking:
        print(
            f"库存对账：商品 {args.product_key} 存在阻断"
            "（非零孤儿库存），未应用。"
        )
    else:
        print(f"库存对账：商品 {args.product_key}，动作 {len(report.actions)} 项")
        for action in report.actions:
            print(
                f"  {action.kind}: {action.style_key}/{action.variant_key} "
                f"(on_hand={action.on_hand})"
            )
        if args.apply:
            print("已应用。")
        else:
            print("dry-run（未写入）；使用 --apply 应用。")
    return 0 if not report.blocking else 2


def _run_inventory_show(args: argparse.Namespace) -> int:
    from core.inventory.service import InventoryService

    catalog, inventory = _inventory_context()
    # Validate the product through the same workspace CatalogRepository before
    # any inventory query. An unknown product raises ProductStoreError (exit 2)
    # and must never create inventory storage.
    catalog.read(args.product_key)
    service = InventoryService(catalog, inventory)
    balances = inventory.list_balances(args.product_key)
    initialized = bool(inventory.is_initialized())
    # Only current canonical active variants contribute to the on-hand total;
    # non-canonical orphan active balances are excluded.
    total = service.get_canonical_total(args.product_key)
    payload = {
        "command": "inventory show",
        "product_key": args.product_key,
        "initialized": initialized,
        "balances": [_balance_to_dict(b) for b in balances],
        "active_count": sum(1 for b in balances if b.status == "active"),
        "total_on_hand": total,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"库存余额：{args.product_key}")
        if not initialized:
            print("  库存尚未初始化")
        for b in balances:
            print(
                f"  {b.style_key}/{b.variant_key}: {b.on_hand} "
                f"(revision={b.revision}, {b.status})"
            )
        print(f"  在售合计: {total}")
    return 0


def _run_inventory_adjust(args: argparse.Namespace) -> int:
    from core.inventory.service import InventoryService

    catalog, inventory = _inventory_context()
    result = InventoryService(catalog, inventory).adjust(
        args.product_key,
        args.style_key,
        args.variant_key,
        args.delta,
        args.direction,
        args.reason,
        note=args.note,
        actor=args.actor,
        idempotency_key=args.idempotency_key,
        expected_revision=args.expected_revision,
    )
    movement = result.movement
    payload = {
        "command": "inventory adjust",
        "product_key": args.product_key,
        "style_key": args.style_key,
        "variant_key": args.variant_key,
        "direction": movement.direction.value,
        "delta": movement.delta,
        "reason": movement.reason.value,
        "note": movement.note,
        "actor": movement.actor,
        "idempotency_key": movement.idempotency_key,
        "expected_revision": args.expected_revision,
        "replayed": result.replayed,
        "movement_id": movement.movement_id,
        "quantity_before": movement.quantity_before,
        "quantity_after": movement.quantity_after,
        "revision": movement.revision_after,
        "occurred_at": movement.occurred_at,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        verb = "回放" if result.replayed else "调整"
        print(f"库存{verb}：{movement.movement_id}")
        print(f"  {args.product_key} {args.style_key}/{args.variant_key}")
        print(
            f"  {movement.direction.value} {movement.delta} → on_hand "
            f"{movement.quantity_before} → {movement.quantity_after}"
        )
        print(f"  revision: {movement.revision_after}")
        print(f"  replayed: {result.replayed}")
    return 0


def _run_inventory_movements(args: argparse.Namespace) -> int:
    catalog, inventory = _inventory_context()
    # Validate the product through the same workspace CatalogRepository before
    # any inventory query. An unknown product raises ProductStoreError (exit 2)
    # and must never create inventory storage.
    catalog.read(args.product_key)
    occurred_from = (
        _normalize_utc_filter(args.occurred_from) if args.occurred_from else None
    )
    occurred_to = (
        _normalize_utc_filter(args.occurred_to) if args.occurred_to else None
    )
    movements = inventory.list_movements(
        args.product_key,
        style_key=args.style_key,
        variant_key=args.variant_key,
        limit=args.limit,
        offset=args.offset,
        occurred_from=occurred_from,
        occurred_to=occurred_to,
    )
    total = inventory.count_movements(
        args.product_key,
        style_key=args.style_key,
        variant_key=args.variant_key,
        occurred_from=occurred_from,
        occurred_to=occurred_to,
    )
    payload = {
        "command": "inventory movements",
        "product_key": args.product_key,
        "style_key": args.style_key,
        "variant_key": args.variant_key,
        "limit": args.limit,
        "offset": args.offset,
        "from": occurred_from,
        "to": occurred_to,
        "total": total,
        "returned": len(movements),
        "movements": [_movement_to_dict(m) for m in movements],
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"库存流水：{args.product_key}（共 {total} 条）")
        for m in movements:
            print(
                f"  {m.movement_id} {m.occurred_at} "
                f"{m.style_key}/{m.variant_key} "
                f"{m.direction.value} {m.delta} "
                f"({m.quantity_before}→{m.quantity_after}) "
                f"rev={m.revision_after}"
            )
    return 0


def _run_inventory_doctor(args: argparse.Namespace) -> int:
    from core.inventory.doctor import InventoryDoctor

    catalog, inventory = _inventory_context()
    report = InventoryDoctor(catalog, inventory).check(args.product_key)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.to_text())
    return 0 if not report.has_blocking_issues else 2


def _run_inventory_backup(args: argparse.Namespace) -> int:
    from core.inventory.backup import InventoryBackupService

    catalog, inventory = _inventory_context()
    result = InventoryBackupService(inventory, catalog_repository=catalog).backup()
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"库存备份已发布：{result.backup_id}")
        print(f"  schema_version: {result.manifest.schema_version}")
        print(f"  backup_dir: {result.backup_dir}")
        print(f"  file_size: {result.manifest.file_size}")
        print(f"  sha256: {result.manifest.sha256}")
    return 0


def _run_inventory_restore(args: argparse.Namespace) -> int:
    from core.inventory.backup import InventoryBackupService

    catalog, inventory = _inventory_context()
    service = InventoryBackupService(inventory, catalog_repository=catalog)
    result = service.restore(args.manifest, apply=args.apply)
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        if result.applied:
            print(
                f"库存还原已应用：{result.operation_id} "
                f"(pre_restore_backup_id={result.pre_restore_backup_id})"
            )
        else:
            print(
                f"库存还原预演：{result.operation_id} "
                f"(apply_requested={result.apply_requested})；使用 --apply 替换。"
            )
        print(f"  manifest: {result.manifest.backup_at}")
        print(f"  doctor_count: {result.doctor_count}")
        print(f"  has_blocking_issues: {result.has_blocking_issues}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if _reject_unsupported_products_root(args):
        return 2

    try:
        if args.command == "draft" and args.draft_command == "intake":
            return _run_draft_intake(args)
        if args.command == "draft" and args.draft_command == "infer":
            return _run_draft_infer(args)
        if args.command == "draft" and args.draft_command == "review":
            return _run_draft_review(args)
        if args.command == "draft" and args.draft_command == "approve":
            return _run_draft_approve(args)
        if args.command == "runtime" and args.runtime_command == "list-product-types":
            return _run_runtime_list_product_types()
        if args.command == "runtime" and args.runtime_command == "list-dictionaries":
            return _run_runtime_list_dictionaries()
        if args.command == "export" and args.export_command == "channel-input":
            return _run_export_channel_input(args)
        if args.command == "eval" and args.eval_command == "dataset-summary":
            return _run_eval_dataset_summary()
        if args.command == "eval" and args.eval_command == "run-task":
            return _run_eval_run_task(args)
        if args.command == "bench" and args.bench_command == "run":
            return _run_bench_run(args)
        if args.command == "bench" and args.bench_command == "list-profiles":
            return _run_bench_list_profiles()
        if args.command == "dictionary":
            from core.dictionary_cli import cmd_list, cmd_show, cmd_add, cmd_remove
            func_map = {"list": cmd_list, "show": cmd_show, "add": cmd_add, "remove": cmd_remove}
            func = getattr(args, "dictionary_func", None)
            if func in func_map:
                if func == "list":
                    func_map[func]()
                elif func == "show":
                    func_map[func](args.name)
                elif func == "add":
                    labels: dict[str, list[str]] = {}
                    for label_arg in args.label:
                        if "=" in label_arg:
                            k, v = label_arg.split("=", 1)
                            labels.setdefault(k, []).append(v)
                    func_map[func](args.name, args.code, labels, args.alias)
                elif func == "remove":
                    func_map[func](args.name, args.code)
                return 0
        if args.command == "product" and args.product_command == "structure":
            if args.product_structure_command == "rebuild":
                return _run_product_structure_rebuild(args)
            elif args.product_structure_command == "validate":
                return _run_product_structure_validate(args)
            elif args.product_structure_command == "doctor":
                return _run_product_structure_doctor(args)
        if args.command == "product" and args.product_command == "model":
            if args.product_model_command == "validate":
                return _run_product_model_validate(args)
            elif args.product_model_command == "doctor":
                return _run_product_model_doctor(args)
            elif args.product_model_command == "reconcile":
                return _run_product_model_reconcile(args)
        if args.command == "product" and args.product_command == "media":
            if args.product_media_command == "normalize":
                return _run_product_media_normalize(args)
            cmd_map = {
                "inspect": _run_media_inspect,
                "tree": _run_media_tree,
                "doctor": _run_media_doctor,
                "orphans": _run_media_orphans,
                "replace": _run_media_replace,
                "set-role": _run_media_set_role,
                "reorder": _run_media_reorder,
                "remove": _run_media_remove,
                "gc": _run_media_gc,
            }
            handler = cmd_map.get(args.product_media_command)
            if handler:
                return handler(args)
        if args.command == "product" and args.product_command == "patch":
            return _run_product_patch(args)
        if args.command == "paris":
            if args.paris_command == "color-options" and args.color_options_command == "export":
                return _run_paris_color_options_export(args)
            if args.paris_command == "mapping-readiness":
                return _run_paris_mapping_readiness(args)
        if args.command == "product" and args.product_command == "paris-color":
            if args.product_paris_color_command == "show":
                return _run_product_paris_color_show(args)
            elif args.product_paris_color_command == "infer":
                return _run_product_paris_color_infer(args)
        if args.command == "inventory":
            if args.inventory_command == "reconcile":
                return _run_inventory_reconcile(args)
            if args.inventory_command == "show":
                return _run_inventory_show(args)
            if args.inventory_command == "adjust":
                return _run_inventory_adjust(args)
            if args.inventory_command == "movements":
                return _run_inventory_movements(args)
            if args.inventory_command == "doctor":
                return _run_inventory_doctor(args)
            if args.inventory_command == "backup":
                return _run_inventory_backup(args)
            if args.inventory_command == "restore":
                return _run_inventory_restore(args)
    except (IntakeError, InferError, ReviewError, ApproveError,
            ExportChannelInputError, EvalError, ProductPatchError,
            ProductStoreError, CatalogStructureError,
            ProductMediaStorageError, MediaControlError,
            CatalogModelReconcileError, InventoryError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
