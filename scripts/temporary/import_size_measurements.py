#!/usr/bin/env python3
"""Preview or import Mercado Libre size-grid facts for locally linked products.

This one-time Admin utility reads through the existing Channel and Product
Application services, then writes Product revisions through SizeMeasurementsService.
It covers known active local Listing associations; it does not enumerate every
size grid available in a Mercado Libre marketplace account.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Sequence

from core.v2.size_measurements import SizeMeasurementRecord, SizeMeasurementValue
from commerce_ops.application.contracts import (
    ConflictError, ExecutionContext, Role, Source, capabilities_for_role,
)
from commerce_ops.application.product.size_measurements import (
    MAX_SIZE_MEASUREMENT_RECORDS,
    SizeMeasurementsCommand,
)

OPERATION = "product.size-measurements.mercado-import"
CHANNEL = "mercado_libre"
_KNOWN_DIMENSIONS: dict[str, tuple[str, str, str]] = {
    "BODY_MEASURE:CHEST_CIRCUMFERENCE": ("bust", "Pecho", "chest_or_bust"),
    "BODY_MEASURE:BUST_CIRCUMFERENCE": ("bust", "Pecho", "chest_or_bust"),
    "BODY_MEASURE:WAIST_CIRCUMFERENCE": ("waist", "Cintura", "waist"),
    "BODY_MEASURE:HIP_CIRCUMFERENCE": ("hip", "Cadera", "hip"),
    "BODY_MEASURE:HEIGHT": ("height", "Estatura", "height"),
    "BODY_MEASURE:PERSON_HEIGHT": ("height", "Estatura", "height"),
    "CLOTHING_MEASURE:GARMENT_CHEST_WIDTH": ("chest_width", "Ancho de pecho", "chest_width"),
}
_UNIT_ALIASES = {"cm": "cm", "mm": "mm", "in": "in"}
_IDENTITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _sha(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _aware_timestamp(value: str) -> str:
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError("invalid_timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("invalid_timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp_timezone_required")
    return value


def _decimal_text(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise ValueError("invalid_measurement_number")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("invalid_measurement_number") from None
    if not number.is_finite() or number <= 0:
        raise ValueError("invalid_measurement_number")
    return format(number.normalize(), "f")


def _measure_pair(row: Mapping[str, Any], measure_type: str) -> tuple[dict[str, Any], ...]:
    measurements = row.get("measurements")
    if not isinstance(measurements, Mapping) or not measurements:
        raise ValueError("measurements_missing")
    grouped: dict[str, dict[str, tuple[str, str]]] = defaultdict(dict)
    labels: dict[str, tuple[str, str]] = {}
    for attribute_id, raw_values in measurements.items():
        if not isinstance(attribute_id, str) or attribute_id.endswith(("_FROM", "_TO")) is False:
            raise ValueError("unknown_measurement_dimension")
        suffix = "_FROM" if attribute_id.endswith("_FROM") else "_TO"
        base = attribute_id[:-len(suffix)]
        known = _KNOWN_DIMENSIONS.get(f"{measure_type}:{base}")
        if known is None:
            raise ValueError("unknown_measurement_dimension")
        dimension, label_es, alias = known
        if dimension in grouped[base]:
            raise ValueError("duplicate_measurement_bound")
        if not isinstance(raw_values, list) or len(raw_values) != 1 or not isinstance(raw_values[0], Mapping):
            raise ValueError("invalid_measurement_value")
        struct = raw_values[0].get("struct")
        if not isinstance(struct, Mapping):
            raise ValueError("invalid_measurement_value")
        unit = struct.get("unit")
        if not isinstance(unit, str) or unit not in _UNIT_ALIASES:
            raise ValueError("unsupported_measurement_unit")
        grouped[base][suffix] = (_decimal_text(struct.get("number")), _UNIT_ALIASES[unit])
        labels[base] = (dimension, label_es, alias)
    if not grouped:
        raise ValueError("measurements_missing")
    result: list[dict[str, Any]] = []
    for base, bounds in sorted(grouped.items()):
        if set(bounds) != {"_FROM", "_TO"}:
            raise ValueError("measurement_bounds_unpaired")
        lower, upper = bounds["_FROM"], bounds["_TO"]
        if lower[1] != upper[1] or Decimal(lower[0]) > Decimal(upper[0]):
            raise ValueError("measurement_bounds_invalid")
        dimension, label_es, alias = labels[base]
        result.append({
            "dimension": dimension, "label_es": label_es, "unit": lower[1],
            "minimum": lower[0], "maximum": upper[0], "_alias": alias,
        })
    # A row with multiple fields that normalize to the same dimension is invalid;
    # do not silently discard or combine source facts.
    if len({item["dimension"] for item in result}) != len(result):
        raise ValueError("duplicate_normalized_dimension")
    return tuple(result)


def _measurement_type(remote_type: object) -> str:
    if remote_type == "BODY_MEASURE":
        return "body"
    if remote_type == "CLOTHING_MEASURE":
        return "garment"
    raise ValueError("unsupported_measure_type")


def _record_key(grid_id: str, row_id: str, size_label: str) -> str:
    return "meli-" + _sha([grid_id, row_id, size_label])[:48]


def _record_fact(*, record_key: str, sku_refs: Sequence[str], size_label: str,
                 measurement_type: str, values: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "record_key": record_key,
        "sku_refs": sorted(set(sku_refs)),
        "size_label": size_label,
        "measurement_type": measurement_type,
        "values": [{key: value[key] for key in ("dimension", "label_es", "unit", "minimum", "maximum")}
                   for value in sorted(values, key=lambda item: str(item["dimension"]))],
    }


def _fact_signature(record: object) -> bytes:
    public = record.to_public() if callable(getattr(record, "to_public", None)) else record
    if not isinstance(public, Mapping):
        raise ValueError("existing_measurement_invalid")
    return _canonical({
        "sku_refs": sorted(public.get("sku_refs", ())),
        "size_label": public.get("size_label"),
        "measurement_type": public.get("measurement_type"),
        "values": sorted(public.get("values", ()), key=lambda item: str(item.get("dimension"))),
    })


def _value_aliases(record: object) -> dict[str, list[dict[str, Any]]]:
    public = record.to_public() if callable(getattr(record, "to_public", None)) else record
    if not isinstance(public, Mapping):
        raise ValueError("existing_measurement_invalid")
    aliases: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in public.get("values", ()):
        if not isinstance(item, Mapping):
            continue
        dim = item.get("dimension")
        if dim in {"chest", "bust"}:
            alias = "chest_or_bust"
        elif isinstance(dim, str):
            alias = dim
        else:
            continue
        aliases[alias].append(dict(item))
    return dict(aliases)


def _aliases_conflict(left: Mapping[str, Sequence[Mapping[str, Any]]],
                      right: Mapping[str, Sequence[Mapping[str, Any]]]) -> bool:
    for alias in left.keys() & right.keys():
        left_by_dimension = {item.get("dimension"): item for item in left[alias]}
        right_by_dimension = {item.get("dimension"): item for item in right[alias]}
        common = left_by_dimension.keys() & right_by_dimension.keys()
        if not common or any(_canonical(left_by_dimension[dimension]) != _canonical(right_by_dimension[dimension])
                              for dimension in common):
            return True
    return False


def _merge_candidates(existing: Sequence[object], candidates: Sequence[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    """Keep all history; exact facts dedupe and any overlapping semantic conflict blocks the product."""
    accepted: list[dict[str, Any]] = []
    existing_signatures = {_fact_signature(item) for item in existing}
    for candidate in candidates:
        signature = _fact_signature(candidate)
        candidate_skus = set(candidate["sku_refs"])
        candidate_aliases = _value_aliases(candidate)
        for old in tuple(existing) + tuple(accepted):
            old_public = old.to_public() if callable(getattr(old, "to_public", None)) else old
            if not isinstance(old_public, Mapping) or not candidate_skus.intersection(old_public.get("sku_refs", ())):
                continue
            if old_public.get("measurement_type") != candidate["measurement_type"]:
                raise ValueError("overlapping_measurement_type_conflict")
            old_aliases = _value_aliases(old)
            if _aliases_conflict(candidate_aliases, old_aliases):
                raise ValueError("overlapping_measurement_dimension_conflict")
        if signature in existing_signatures:
            continue
        accepted.append(candidate)
        existing_signatures.add(signature)
    return tuple(accepted)


@dataclass(frozen=True)
class ImportProduct:
    product_key: str
    expected_revision_id: str
    existing_records: tuple[object, ...]
    additions: tuple[dict[str, Any], ...]


@dataclass(frozen=True)
class ImportPlan:
    fingerprint: str
    products: tuple[ImportProduct, ...]
    counts: Mapping[str, int]
    account_key: str


class MercadoMeasurementImporter:
    """Deterministic import planner and mutation runner; dependencies are Application faces."""

    def __init__(self, *, query: Any, grids: Any, catalog: Any, measurements: Any,
                 context: ExecutionContext) -> None:
        self.query, self.grids, self.catalog, self.measurements = query, grids, catalog, measurements
        self.context = context

    def plan(self, account_key: str) -> ImportPlan:
        from commerce_ops.application.channel.accounts import Channel, ChannelAccountStatus
        from commerce_ops.application.channel.listings import ListingLifecycleStatus
        from commerce_ops.application.channel.plans import ListingPlanStatus

        counts: Counter[str] = Counter()
        account = self.query.get_account(self.context, account_key)
        if account.channel is not Channel.MERCADO_LIBRE:
            raise ValueError("account_not_mercado_libre")
        if account.status is not ChannelAccountStatus.ENABLED:
            raise ValueError("account_disabled")
        plans = self.query.list_plans_for_account(self.context, account_key)
        listings = self.query.list_listings_for_account(self.context, account_key)
        active_listings = [listing for listing in listings
            if listing.channel is Channel.MERCADO_LIBRE
            and listing.channel_account_key == account_key
            and listing.lifecycle_status is ListingLifecycleStatus.ACTIVE
            and listing.external_listing_id]
        listing_plan_ids = {listing.created_from_plan_id for listing in active_listings}
        eligible = [plan for plan in plans if plan.channel is Channel.MERCADO_LIBRE
            and plan.channel_account_key == account_key
            and plan.status is ListingPlanStatus.CONFIRMED
            and plan.plan_id in listing_plan_ids]
        chart_cache: dict[tuple[str, str], Mapping[str, Any]] = {}
        product_views: dict[str, Any] = {}
        product_details: dict[str, Any] = {}
        grouped: dict[str, dict[tuple[str, str, str], dict[str, Any]]] = defaultdict(dict)
        blocked_products: set[str] = set()
        sku_mappings: dict[str, dict[str, tuple[str, str]]] = defaultdict(dict)
        for plan in eligible:
            linked = [listing for listing in active_listings if listing.created_from_plan_id == plan.plan_id]
            listing_skus = {member.internal_sku for listing in linked for member in listing.members
                if member.internal_sku is not None and member.packaging_kind != "fixed_bundle"
                and member.product_key == plan.product_key}
            plan_members = {member.sale_key: member for member in plan.members
                if member.internal_sku is not None and member.packaging_kind != "fixed_bundle"}
            attrs = plan.content.attributes
            grid_id = attrs.get("SIZE_GRID_ID") if isinstance(attrs, Mapping) else None
            if not isinstance(grid_id, str) or not grid_id:
                counts["plan_without_grid"] += 1
                continue
            if plan.product_key not in product_details:
                product_details[plan.product_key] = self.catalog.get_product(plan.product_key, self.context)
                product_views[plan.product_key] = self.measurements.get(plan.product_key, self.context)
            current_detail = product_details[plan.product_key]
            view = product_views[plan.product_key]
            if current_detail.status != "active":
                counts["inactive_product"] += 1
                continue
            if current_detail.revision_id != view.revision_id:
                counts["product_revision_changed_during_preview"] += 1
                blocked_products.add(plan.product_key)
                continue
            active_sku_variant = {item.get("internal_sku"): item.get("variant_key")
                for item in view.sku_options if item.get("active") is True}
            variant_sizes = {variant.variant_key: variant.size
                for style in current_detail.styles for variant in style.variants
                if style.status == "active" and variant.status == "active"}
            variation_attrs = plan.content.variation_attributes
            for sale_key, member in plan_members.items():
                sku = member.internal_sku
                if sku not in listing_skus:
                    counts["no_active_listing_member"] += 1
                    continue
                variant_key = active_sku_variant.get(sku)
                local_size = variant_sizes.get(variant_key)
                if (member.variant_key != variant_key or not isinstance(local_size, str) or not local_size):
                    counts["inactive_or_unlabeled_sku"] += 1
                    continue
                per_sku = variation_attrs.get(sale_key, {}) if isinstance(variation_attrs, Mapping) else {}
                remote_grid_id = per_sku.get("SIZE_GRID_ID", grid_id) if isinstance(per_sku, Mapping) else None
                row_id = per_sku.get("SIZE_GRID_ROW_ID") if isinstance(per_sku, Mapping) else None
                if (not isinstance(remote_grid_id, str) or not isinstance(row_id, str)
                        or not re.fullmatch(rf"{re.escape(remote_grid_id)}:[0-9]+", row_id)):
                    counts["missing_exact_row_mapping"] += 1
                    continue
                mapping = (grid_id, row_id)
                if remote_grid_id != grid_id:
                    mapping = (remote_grid_id, row_id)
                previous_mapping = sku_mappings[plan.product_key].get(sku)
                if previous_mapping is not None and previous_mapping != mapping:
                    counts["sku_row_mapping_conflict"] += 1
                    blocked_products.add(plan.product_key)
                    continue
                sku_mappings[plan.product_key][sku] = mapping
                if remote_grid_id != grid_id:
                    counts["missing_exact_row_mapping"] += 1
                    continue
                chart_key = (plan.content.category_id, grid_id)
                if chart_key not in chart_cache:
                    chart_cache[chart_key] = self.grids.get_grid(
                        self.context, account_key, plan.content.category_id, grid_id,
                    )
                chart = chart_cache[chart_key]
                rows = chart.get("rows", ()) if isinstance(chart, Mapping) else ()
                matches = [row for row in rows if isinstance(row, Mapping) and row.get("row_id") == row_id]
                if len(matches) != 1 or chart.get("grid_id") != grid_id:
                    counts["remote_row_not_unique"] += 1
                    continue
                row = matches[0]
                remote_size = row.get("size")
                if not isinstance(remote_size, str) or not remote_size:
                    counts["remote_size_missing"] += 1
                    continue
                try:
                    measurement_type = _measurement_type(chart.get("measure_type"))
                    values = _measure_pair(row, chart.get("measure_type"))
                except ValueError as exc:
                    counts[str(exc)] += 1
                    continue
                size_label = "Talla única" if local_size.casefold() == "one_size" else local_size
                group_key = (grid_id, row_id, size_label)
                group = grouped[plan.product_key].get(group_key)
                row_signature = _canonical({"measure_type": measurement_type, "values": values,
                    "remote_size": remote_size})
                if group is None:
                    grouped[plan.product_key][group_key] = {
                        "grid_id": grid_id, "row_id": row_id, "size_label": size_label,
                        "remote_size": remote_size, "measurement_type": measurement_type,
                        "values": values, "row_signature": row_signature, "skus": {sku},
                    }
                elif group["row_signature"] == row_signature:
                    group["skus"].add(sku)
                else:
                    counts["contradictory_grid_row_facts"] += 1
                    blocked_products.add(plan.product_key)
        products: list[ImportProduct] = []
        for product_key, groups in sorted(grouped.items()):
            if product_key in blocked_products:
                continue
            view = product_views[product_key]
            candidates = []
            for group_key, group in sorted(groups.items()):
                fact_values = [{key: value[key] for key in ("dimension", "label_es", "unit", "minimum", "maximum")}
                               for value in group["values"]]
                candidates.append(_record_fact(
                    record_key=_record_key(*group_key), sku_refs=tuple(group["skus"]),
                    size_label=group["size_label"], measurement_type=group["measurement_type"],
                    values=fact_values,
                ))
                candidates[-1]["_source"] = {
                    "channel": CHANNEL,
                    "grid_id": group["grid_id"], "row_id": group["row_id"],
                    "original_size_label": group["remote_size"],
                }
            try:
                additions = _merge_candidates(view.records, candidates)
            except ValueError as exc:
                counts[str(exc)] += 1
                continue
            if len(view.records) + len(additions) > MAX_SIZE_MEASUREMENT_RECORDS:
                counts["record_limit_exceeded"] += 1
                continue
            if not additions:
                counts["already_present"] += 1
                continue
            products.append(ImportProduct(product_key, view.revision_id, tuple(view.records), additions))
        manifest = {
            "operation": OPERATION, "account_key": account_key,
            "products": [{"product_key": item.product_key,
                "expected_revision_id": item.expected_revision_id,
                "existing": [_record_public(record) for record in item.existing_records],
                "additions": list(item.additions)} for item in products],
            "source_facts": sorted((
                {"product_key": product_key, "grid_id": group["grid_id"], "row_id": group["row_id"],
                 "remote_size": group["remote_size"], "row_signature": group["row_signature"].decode("utf-8")}
                for product_key, rows in grouped.items() for group in rows.values()
            ), key=lambda item: (item["product_key"], item["grid_id"], item["row_id"])),
        }
        counts["products_ready"] = len(products)
        counts["records_to_add"] = sum(len(item.additions) for item in products)
        counts["products_examined"] = len(grouped)
        return ImportPlan(_sha(manifest), tuple(products), dict(sorted(counts.items())), account_key)

    def apply(self, plan: ImportPlan, *, batch_id: str, imported_at: str) -> dict[str, int]:
        timestamp = _aware_timestamp(imported_at)
        if not _IDENTITY_RE.fullmatch(batch_id):
            raise ValueError("invalid_batch_id")
        completed = 0
        added = 0
        for item in plan.products:
            current = self.measurements.get(item.product_key, self.context)
            if current.revision_id != item.expected_revision_id:
                raise ConflictError("product revision changed after the import preview",
                    details={"field": "expected_revision_id", "reason": "revision_conflict"})
            records = list(item.existing_records)
            for raw in item.additions:
                records.append(_materialize_record(raw, plan, timestamp))
            idem = "meli-size-import-" + _sha([batch_id, item.product_key])[:40]
            context = ExecutionContext(actor=self.context.actor, source=Source.CLI,
                capabilities=capabilities_for_role(Role.ADMIN), request_id=idem,
                idempotency_key=idem)
            expected_records = tuple(records)
            self.measurements.update(SizeMeasurementsCommand(
                product_key=item.product_key, expected_revision_id=item.expected_revision_id,
                records=tuple(records),
                change_reason=f"Import confirmed Mercado Libre size-grid measurements; batch {batch_id}",
            ), context)
            readback = self.measurements.get(item.product_key, self.context)
            expected_public = [_record_public(record) for record in expected_records]
            actual_public = [_record_public(record) for record in readback.records]
            if actual_public != expected_public:
                raise ValueError("post_write_readback_failed")
            completed += 1
            added += len(item.additions)
        return {"products_written": completed, "records_added": added}


def _record_public(record: object) -> dict[str, Any]:
    public = record.to_public() if callable(getattr(record, "to_public", None)) else record
    if not isinstance(public, Mapping):
        raise ValueError("existing_measurement_invalid")
    return dict(public)


def _materialize_record(raw: Mapping[str, Any], _plan: ImportPlan, timestamp: str) -> SizeMeasurementRecord:
    from core.v2.size_measurements import SizeMeasurementSource

    source_public = raw.get("_source")
    if not isinstance(source_public, Mapping):
        # Provenance must be present before the Application mutation is called.
        source_public = raw.get("source")
    if not isinstance(source_public, Mapping):
        source_public = None
    if not isinstance(source_public, Mapping):
        raise ValueError("measurement_source_unavailable")
    source = SizeMeasurementSource(channel=CHANNEL, grid_id=source_public["grid_id"],
        row_id=source_public["row_id"], original_size_label=source_public["original_size_label"],
        imported_at=timestamp)
    values = tuple(SizeMeasurementValue(**value) for value in raw["values"])
    return SizeMeasurementRecord(record_key=raw["record_key"], sku_refs=raw["sku_refs"],
        size_label=raw["size_label"], measurement_type=raw["measurement_type"],
        values=values, source=source)


def _require_revision_storage_owner(revisions_root: str | Path) -> None:
    try:
        owner_uid = Path(revisions_root).stat().st_uid
    except OSError:
        raise ValueError("revision_storage_owner_unavailable") from None
    if os.geteuid() != owner_uid:
        raise ValueError("revision_storage_owner_required")


def _build_application(*, require_write: bool) -> tuple[MercadoMeasurementImporter, Any]:
    from commerce_ops.cli.bootstrap import open_runtime, resolve_config
    from commerce_ops.cli.channel_composition import build_channel_api_services
    from commerce_ops.cli.intake_settings import resolve_intake_production_settings
    from commerce_ops.cli.web import derive_channel_ai_profile
    from commerce_ops.cli.size_measurements_composition import build_size_measurements_service
    from commerce_ops.infrastructure.caddy import SystemOperatorAuthorization
    from commerce_ops.infrastructure.paths import DataPaths
    from commerce_ops.application.contracts import ExecutionContext

    authorization = SystemOperatorAuthorization()
    authorization.require_system_operator()
    config = resolve_config()
    if require_write:
        _require_revision_storage_owner(DataPaths(config).revisions_root)
    runtime = open_runtime(config)
    settings = resolve_intake_production_settings()
    channel_services = build_channel_api_services(
        runtime, ai_profile=derive_channel_ai_profile(settings),
    )
    from commerce_ops.application.contracts import Role, Source, capabilities_for_role
    context = ExecutionContext(actor=authorization.principal_username(), source=Source.CLI,
        capabilities=capabilities_for_role(Role.ADMIN), request_id="mercado-size-measurement-import")
    measurements = build_size_measurements_service(runtime)
    if channel_services.size_grid_management is None:
        raise ValueError("size_grid_service_unavailable")
    return MercadoMeasurementImporter(query=channel_services.query, grids=channel_services.size_grid_management,
        catalog=runtime.product_catalog_query, measurements=measurements, context=context), authorization


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("preview", "apply"):
        item = sub.add_parser(command)
        item.add_argument("--account-key", required=True)
        if command == "apply":
            item.add_argument("--confirm-fingerprint", required=True)
            item.add_argument("--batch-id", required=True)
            item.add_argument("--imported-at", required=True, help="timezone-aware ISO-8601 timestamp")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        importer, authorization = _build_application(require_write=args.command == "apply")
        authorization.require_system_operator()
        plan = importer.plan(args.account_key)
        if args.command == "preview":
            output = {"mode": "preview", "source_scope": "known_active_associated_grids_only",
                "fingerprint": plan.fingerprint, "counts": dict(plan.counts)}
        else:
            if args.confirm_fingerprint != plan.fingerprint:
                raise ConflictError("the import source changed after preview",
                    details={"reason": "confirmation_mismatch"})
            output = {"mode": "apply", "source_scope": "known_active_associated_grids_only",
                "fingerprint": plan.fingerprint,
                **importer.apply(plan, batch_id=args.batch_id, imported_at=args.imported_at)}
        print(json.dumps(output, ensure_ascii=False, sort_keys=True))
        return 0
    except Exception as exc:  # Keep raw source facts, paths, and channel details out of output.
        details = getattr(exc, "details", {})
        reason = details.get("reason") if isinstance(details, Mapping) else None
        safe_reason = reason if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_]{1,64}", reason) else "operation_failed"
        print(json.dumps({"error": safe_reason}, sort_keys=True), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
