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
    for rows in _partition_variant_rows(variant_rows, target_limit):
        batches.append(_build_batch(context, (), rows))
    return tuple(batches)


def scope_paris_advisory_media(
    context: Mapping[str, Any], media: Sequence[Any],
) -> tuple[dict[str, Any], tuple[Any, ...]]:
    """Keep only media referenced by this batch's visual evidence.

    Positions are the 1-based positions used by the advisory projection and
    map to the same offset in ``media``. Inconsistent mappings fail closed so
    that a batch can never silently receive a different image.
    """
    batch = deepcopy(dict(context))
    images = batch.get("images", ())
    visual = batch.get("visual_evidence", ())
    variants = batch.get("variants", ())
    if not isinstance(images, Sequence) or isinstance(images, (str, bytes)):
        raise ValueError("context.images must be a sequence")
    if not isinstance(visual, Sequence) or isinstance(visual, (str, bytes)):
        raise ValueError("context.visual_evidence must be a sequence")
    if not isinstance(variants, Sequence) or isinstance(variants, (str, bytes)):
        raise ValueError("context.variants must be a sequence")
    if len(images) != len(media):
        raise ValueError("context image/media mapping is inconsistent")

    image_by_position: dict[int, Mapping[str, Any]] = {}
    position_by_image_id: dict[str, int] = {}
    keys_by_image_id: dict[str, set[str]] = {}
    for expected_position, image in enumerate(images, 1):
        if not isinstance(image, Mapping) or image.get("position") != expected_position:
            raise ValueError("context image positions are inconsistent")
        image_id = image.get("image_id")
        if not isinstance(image_id, str) or not image_id or image_id in position_by_image_id:
            raise ValueError("context image identities are inconsistent")
        variant_keys = image.get("variant_keys", ())
        if not isinstance(variant_keys, Sequence) or isinstance(variant_keys, (str, bytes)) \
                or any(not isinstance(key, str) or not key for key in variant_keys) \
                or len(set(variant_keys)) != len(variant_keys):
            raise ValueError("context image variant bindings are inconsistent")
        image_by_position[expected_position] = image
        position_by_image_id[image_id] = expected_position
        keys_by_image_id[image_id] = set(variant_keys)

    selected_positions: list[int] = []
    for row in visual:
        if not isinstance(row, Mapping):
            raise ValueError("visual evidence rows must be mappings")
        position = row.get("image_position")
        if isinstance(position, bool) or not isinstance(position, int) or position not in image_by_position:
            raise ValueError("visual evidence image position is inconsistent")
        if row.get("scope") == "variant":
            variant_key = row.get("variant_key")
            image_id = image_by_position[position].get("image_id")
            if not isinstance(variant_key, str) or variant_key not in keys_by_image_id[image_id]:
                raise ValueError("visual evidence variant binding is inconsistent")
        if position not in selected_positions:
            selected_positions.append(position)

    position_map = {old: new for new, old in enumerate(selected_positions, 1)}
    selected_images: list[dict[str, Any]] = []
    request = batch.get("request")
    request_variants = request.get("variant_attributes", ()) if isinstance(request, Mapping) else ()
    target_variant_keys = {
        row.get("variant_key") for row in request_variants
        if isinstance(row, Mapping) and isinstance(row.get("variant_key"), str)
    } if isinstance(request_variants, Sequence) and not isinstance(request_variants, (str, bytes)) else set()
    for old_position in selected_positions:
        image = dict(image_by_position[old_position])
        image["position"] = position_map[old_position]
        if target_variant_keys:
            image["variant_keys"] = [key for key in image["variant_keys"] if key in target_variant_keys]
        selected_images.append(image)
    batch["images"] = selected_images
    scoped_visual: list[dict[str, Any]] = []
    for row in visual:
        copied = dict(row)
        copied["image_position"] = position_map[row["image_position"]]
        scoped_visual.append(copied)
    batch["visual_evidence"] = scoped_visual
    scoped_variants: list[dict[str, Any]] = []
    selected_ids = {image["image_id"] for image in selected_images}
    seen_variant_keys: set[str] = set()
    for row in variants:
        if not isinstance(row, Mapping):
            raise ValueError("variant rows must be mappings")
        copied = dict(row)
        variant_key = copied.get("variant_key")
        if not isinstance(variant_key, str) or not variant_key or variant_key in seen_variant_keys:
            raise ValueError("variant identities are inconsistent")
        seen_variant_keys.add(variant_key)
        image_id = copied.get("image_id")
        if image_id is not None and image_id not in position_by_image_id:
            raise ValueError("variant image identity is inconsistent")
        if image_id is not None and variant_key not in keys_by_image_id[image_id]:
            raise ValueError("variant image binding is inconsistent")
        if image_id is not None and image_id not in selected_ids:
            copied.pop("image_id", None)
        scoped_variants.append(copied)
    batch["variants"] = scoped_variants
    return batch, tuple(media[position - 1] for position in selected_positions)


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


def _partition_variant_rows(
    rows: Sequence[Mapping[str, Any]], limit: int,
) -> tuple[tuple[Mapping[str, Any], ...], ...]:
    """Partition variants into bounded complete rectangles of attribute/key pairs.

    The output schema can express an attribute enum and a key enum, but not a
    cross-field condition. Grouping keys with identical requested attributes
    makes their Cartesian product exactly equal the allowed target set.
    """
    rows_by_key: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        rows_by_key.setdefault(_variant_target(row)[2], []).append(row)
    keys_by_attributes: dict[tuple[str, ...], list[str]] = {}
    for key, key_rows in rows_by_key.items():
        signature = tuple(row["attribute_id"] for row in key_rows)
        keys_by_attributes.setdefault(signature, []).append(key)

    batches: list[tuple[Mapping[str, Any], ...]] = []
    for attribute_ids, keys in keys_by_attributes.items():
        for attribute_chunk in _chunks(attribute_ids, limit):
            keys_per_batch = max(1, limit // len(attribute_chunk))
            for key_chunk in _chunks(keys, keys_per_batch):
                selected_attributes = set(attribute_chunk)
                selected_keys = set(key_chunk)
                batch = tuple(
                    row for row in rows
                    if row["attribute_id"] in selected_attributes
                    and row["variant_key"] in selected_keys
                )
                batches.append(batch)
    return tuple(batches)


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
    target_variant_keys = {key for _, _, key in (_variant_target(row) for row in variant_rows)}
    product_context_keys = batch.pop("_paris_product_context_variant_keys", None)
    product_context = batch.get("product_context")
    if variant_rows and isinstance(product_context, dict) and isinstance(product_context.get("variants"), list):
        variants = product_context["variants"]
        if isinstance(product_context_keys, Sequence) and not isinstance(product_context_keys, (str, bytes)) \
                and len(product_context_keys) == len(variants):
            product_context["variants"] = [
                row for key, row in zip(product_context_keys, variants)
                if key in target_variant_keys
            ]
        else:
            # Without a trustworthy positional key map, do not send unrelated
            # SKU context. Product-level facts remain available in this object.
            product_context["variants"] = []
    targets = {
        *(_product_target(row) for row in product_rows),
        *(_variant_target(row) for row in variant_rows),
    }
    _filter_exact_evidence(batch, "evidence_ledger", targets)
    _filter_exact_evidence(batch, "visual_evidence", targets)
    _filter_context_evidence(batch, targets)
    _filter_operator_policies(batch, targets)
    _filter_completion_feedback(batch, targets)
    if variant_rows and isinstance(batch.get("variants"), Sequence) \
            and not isinstance(batch["variants"], (str, bytes)):
        batch["variants"] = [
            row for row in batch["variants"]
            if isinstance(row, Mapping) and row.get("variant_key") in target_variant_keys
        ]
    if product_rows and not variant_rows:
        batch["variant_context_scope"] = "background_only"
    elif variant_rows and not product_rows:
        batch["variant_context_scope"] = "requested_targets_only"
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


def _filter_operator_policies(
    context: dict[str, Any], targets: set[tuple[str, str, str | None]],
) -> None:
    policies = context.get("operator_policy")
    if not isinstance(policies, Sequence) or isinstance(policies, (str, bytes)):
        return
    context["operator_policy"] = [
        row for row in policies
        if isinstance(row, Mapping)
        and _evidence_target(row) in targets
        and row.get("source_type") == "operator_policy"
    ]


def _filter_completion_feedback(
    context: dict[str, Any], targets: set[tuple[str, str, str | None]],
) -> None:
    feedback = context.get("completion_feedback")
    if not isinstance(feedback, Sequence) or isinstance(feedback, (str, bytes)):
        return
    context["completion_feedback"] = [
        row for row in feedback
        if isinstance(row, Mapping) and _evidence_target(row) in targets
    ]
