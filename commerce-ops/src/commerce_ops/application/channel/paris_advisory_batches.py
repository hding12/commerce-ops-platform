"""Bounded, evidence-scoped Paris attribute advisory request contexts."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any


def partition_paris_advisory_context(
    context: Mapping[str, Any], *, target_limit: int = 16,
) -> tuple[dict[str, Any], ...]:
    """Split product and variant targets into bounded contexts without widening evidence.

    Each result contains targets from only one scope. Evidence rows are kept only
    for exact target tuples; contextual evidence keeps its stable reference and
    value while its eligible-target list is reduced to this batch.
    """
    if isinstance(target_limit, bool) or not isinstance(target_limit, int) or target_limit < 1:
        raise ValueError("target_limit must be a positive integer")
    request = context.get("request")
    if not isinstance(request, Mapping):
        raise ValueError("context.request must be a mapping")
    product_rows = _rows(request.get("product_attributes", ()), "product_attributes")
    variant_rows = _rows(request.get("variant_attributes", ()), "variant_attributes")

    product_targets = tuple(_product_target(row) for row in product_rows)
    variant_targets = tuple(_variant_target(row) for row in variant_rows)
    all_targets = product_targets + variant_targets
    if len(set(all_targets)) != len(all_targets):
        raise ValueError("request contains duplicate advisory targets")
    if not all_targets:
        return ()

    batches: list[dict[str, Any]] = []
    for rows in _chunks(product_rows, target_limit):
        batches.append(_build_batch(context, rows, ()))
    for rows in _chunks(variant_rows, target_limit):
        batches.append(_build_batch(context, (), rows))
    return tuple(batches)


def _rows(value: object, field: str) -> tuple[Mapping[str, Any], ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ValueError(f"context.request.{field} must be a sequence")
    rows: list[Mapping[str, Any]] = []
    for row in value:
        if not isinstance(row, Mapping):
            raise ValueError(f"context.request.{field} rows must be mappings")
        rows.append(row)
    return tuple(rows)


def _product_target(row: Mapping[str, Any]) -> tuple[str, str, None]:
    attribute_id = row.get("attribute_id")
    if not isinstance(attribute_id, str) or not attribute_id:
        raise ValueError("product target requires an attribute_id")
    return attribute_id, "product", None


def _variant_target(row: Mapping[str, Any]) -> tuple[str, str, str]:
    attribute_id = row.get("attribute_id")
    variant_key = row.get("variant_key")
    if not isinstance(attribute_id, str) or not attribute_id:
        raise ValueError("variant target requires an attribute_id")
    if not isinstance(variant_key, str) or not variant_key:
        raise ValueError("variant target requires a variant_key")
    return attribute_id, "variant", variant_key


def _chunks(
    rows: Sequence[Mapping[str, Any]], limit: int,
) -> tuple[tuple[Mapping[str, Any], ...], ...]:
    return tuple(tuple(rows[offset:offset + limit]) for offset in range(0, len(rows), limit))


def _evidence_target(row: Mapping[str, Any]) -> tuple[str, str, str | None] | None:
    attribute_id = row.get("attribute_id")
    scope = row.get("scope")
    variant_key = row.get("variant_key")
    if not isinstance(attribute_id, str) or not isinstance(scope, str):
        return None
    if scope == "product" and variant_key in (None, ""):
        variant_key = None
    if variant_key is not None and not isinstance(variant_key, str):
        return None
    return attribute_id, scope, variant_key


def _build_batch(
    context: Mapping[str, Any],
    product_rows: Sequence[Mapping[str, Any]],
    variant_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    batch = deepcopy(dict(context))
    request = batch["request"]
    request["product_attributes"] = deepcopy(list(product_rows))
    request["variant_attributes"] = deepcopy(list(variant_rows))
    targets = {
        *(_product_target(row) for row in product_rows),
        *(_variant_target(row) for row in variant_rows),
    }
    _filter_exact_evidence(batch, "evidence_ledger", targets)
    _filter_exact_evidence(batch, "visual_evidence", targets)
    _filter_context_evidence(batch, targets)
    if variant_rows and isinstance(batch.get("variants"), Sequence) \
            and not isinstance(batch["variants"], (str, bytes)):
        variant_keys = {key for _, _, key in (_variant_target(row) for row in variant_rows)}
        batch["variants"] = [
            row for row in batch["variants"]
            if isinstance(row, Mapping) and row.get("variant_key") in variant_keys
        ]
    return batch


def _filter_exact_evidence(
    context: dict[str, Any], field: str, targets: set[tuple[str, str, str | None]],
) -> None:
    evidence = context.get(field)
    if not isinstance(evidence, Sequence) or isinstance(evidence, (str, bytes)):
        return
    context[field] = [
        row for row in evidence
        if isinstance(row, Mapping) and _evidence_target(row) in targets
    ]


def _filter_context_evidence(
    context: dict[str, Any], targets: set[tuple[str, str, str | None]],
) -> None:
    evidence = context.get("context_evidence")
    if not isinstance(evidence, Sequence) or isinstance(evidence, (str, bytes)):
        return
    filtered_rows: list[dict[str, Any]] = []
    for row in evidence:
        if not isinstance(row, Mapping):
            continue
        eligible = row.get("eligible_targets")
        if not isinstance(eligible, Sequence) or isinstance(eligible, (str, bytes)):
            continue
        applicable = [
            target for target in eligible
            if isinstance(target, Mapping) and _evidence_target(target) in targets
        ]
        if applicable:
            filtered = dict(row)
            filtered["eligible_targets"] = applicable
            filtered_rows.append(filtered)
    context["context_evidence"] = filtered_rows
