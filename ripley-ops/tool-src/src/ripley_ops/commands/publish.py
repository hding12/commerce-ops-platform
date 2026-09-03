"""Local preflight commands for future Ripley publishing."""

from __future__ import annotations

from argparse import Namespace, _SubParsersAction
from pathlib import Path

from ripley_ops.core.import_validation import ImportDraftError, load_import_draft, validate_import_draft
from ripley_ops.core.publish_prepare import (
    PrepareOverrides,
    PublishPrepareError,
    compile_import_draft,
    load_product_core_channel_input,
    parse_attribute_overrides,
)
from ripley_ops.runtime.catalog_cache import CatalogSnapshotError, load_catalog_snapshot
from ripley_ops.runtime.output import (
    format_import_validation_output,
    format_publish_prepare_output,
    save_import_validation_report,
)
from ripley_ops.runtime.prepared_draft import save_prepared_draft


def register(subparsers: _SubParsersAction) -> None:
    parser = subparsers.add_parser("publish", help="Ripley product publication preparation")
    publish_subparsers = parser.add_subparsers(dest="publish_command", help="Publish commands")
    publish_subparsers.required = True

    prepare = publish_subparsers.add_parser(
        "prepare",
        help="Compile product-core ripley-cl input into a validated local import draft",
    )
    prepare.add_argument("--input", required=True, help="Path to a product-core ripley-cl channel-input JSON file")
    prepare.add_argument("--category-code", default=None, help="Explicit Ripley leaf category code override")
    prepare.add_argument("--sku-seller", default=None, help="Explicit seller SKU override")
    prepare.add_argument("--brand-code", default=None, help="Explicit Ripley Marca value code override")
    prepare.add_argument("--image-url", default=None, help="Explicit public image URL for required imagen1")
    prepare.add_argument(
        "--attribute",
        action="append",
        default=[],
        help="Exact Ripley attribute override in CODE=VALUE format; repeat as needed.",
    )
    prepare.add_argument(
        "--snapshot",
        default=None,
        help="Optional catalog manifest path. Defaults to workspace/state/<store>/catalog/latest.json.",
    )
    prepare.set_defaults(func=run_prepare_cmd)

    validate = publish_subparsers.add_parser(
        "validate-import",
        help="Validate an import draft locally against a catalog cache snapshot",
    )
    validate.add_argument("--input", required=True, help="Path to a ripley-import-draft/v1 JSON file")
    validate.add_argument(
        "--snapshot",
        default=None,
        help="Optional catalog manifest path. Defaults to workspace/state/<store>/catalog/latest.json.",
    )
    validate.add_argument(
        "--save-report",
        action="store_true",
        help="Persist the local validation evidence under workspace/state/<store>/publish-drafts/.",
    )
    validate.set_defaults(func=run_validate_import_cmd)


def run_validate_import_cmd(args: Namespace) -> int:
    try:
        draft = load_import_draft(args.input)
        snapshot = load_catalog_snapshot(
            args.store,
            workspace_dir=args.workspace_dir,
            snapshot=args.snapshot,
        )
    except (ImportDraftError, CatalogSnapshotError) as exc:
        print(f"publish validate-import failed: {exc}")
        return 1

    report = validate_import_draft(
        draft=draft,
        catalog_manifest=snapshot.manifest,
        catalog_resources=snapshot.resources,
    )
    report["input_path"] = str(Path(args.input).expanduser().resolve())
    report["catalog_snapshot"]["manifest_path"] = str(snapshot.manifest_path)
    if args.save_report:
        report_path = save_import_validation_report(
            args.store,
            report,
            workspace_dir=args.workspace_dir,
        )
        report["report_path"] = str(report_path)

    print(format_import_validation_output(report, args.format))
    return 0 if report["summary"]["valid"] else 2


def run_prepare_cmd(args: Namespace) -> int:
    try:
        channel_input = load_product_core_channel_input(args.input)
        snapshot = load_catalog_snapshot(
            args.store,
            workspace_dir=args.workspace_dir,
            snapshot=args.snapshot,
        )
        draft = compile_import_draft(
            channel_input,
            overrides=PrepareOverrides(
                category_code=args.category_code,
                sku_seller=args.sku_seller,
                brand_code=args.brand_code,
                image_url=args.image_url,
                attributes=parse_attribute_overrides(args.attribute),
            ),
        )
    except (PublishPrepareError, CatalogSnapshotError) as exc:
        print(f"publish prepare failed: {exc}")
        return 1

    draft["source"]["channel_input_path"] = str(Path(args.input).expanduser().resolve())
    draft["source"]["catalog_snapshot_id"] = snapshot.manifest["snapshot_id"]
    report = validate_import_draft(
        draft=draft,
        catalog_manifest=snapshot.manifest,
        catalog_resources=snapshot.resources,
    )
    report["prepared_draft"] = {
        "product_key": channel_input["product_key"],
        "source_channel_input_path": draft["source"]["channel_input_path"],
    }
    paths = save_prepared_draft(
        args.store,
        channel_input["product_key"],
        draft,
        report,
        workspace_dir=args.workspace_dir,
    )
    summary = {
        "schema_version": "ripley-publish-prepare-summary/v1",
        "product_key": channel_input["product_key"],
        "draft_path": str(paths.draft_path),
        "validation_report_path": str(paths.report_path),
        "latest_path": str(paths.latest_path),
        "validation": report["summary"],
        "errors": report["errors"],
    }
    print(format_publish_prepare_output(summary, args.format))
    return 0 if report["summary"]["valid"] else 2
