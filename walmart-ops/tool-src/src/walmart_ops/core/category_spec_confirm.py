from __future__ import annotations

from typing import Any

from walmart_ops.runtime.listing_draft_store import ListingDraftStore


class ConfirmError(Exception):
    """Raised when category/spec confirmation fails."""


def confirm_candidate(
    store_key: str,
    product_key: str,
    candidate_index: int,
    environment: str | None = None,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Confirm a category/spec candidate for a listing draft.

    Reads the prepared draft, validates the candidate index, writes the
    selected category_path, spec.product_type, and spec.spec_version to
    the draft, and marks ``submission_readiness.category_spec_ready = True``.

    Args:
        store_key: Walmart store key.
        product_key: Product key identifying the listing draft.
        candidate_index: Index into ``category_spec_candidates.candidates``.
        environment: Optional environment (sandbox/production).
        workspace_dir: Override workspace root.

    Returns:
        A dict with status, category_path, spec_product_type, spec_version.

    Raises:
        ConfirmError: If the draft is missing, or the index is invalid.
    """
    store = ListingDraftStore(store_key, environment, workspace_dir)
    if not store.exists(product_key):
        raise ConfirmError(
            f"No listing draft for {product_key}. Run `walmart-ops publish prepare` first."
        )

    draft = store.read(product_key)
    csc = draft.get("category_spec_candidates")
    if csc is None:
        raise ConfirmError(
            "Listing draft has no 'category_spec_candidates' block. "
            "Run `walmart-ops publish prepare` first."
        )

    candidates = csc.get("candidates", [])
    if not candidates:
        raise ConfirmError(
            "No category/spec candidates available. "
            "Run `walmart-ops publish prepare` with a valid product."
        )

    if candidate_index < 0 or candidate_index >= len(candidates):
        raise ConfirmError(
            f"Invalid candidate_index {candidate_index}. "
            f"Must be in range [0, {len(candidates) - 1}]."
        )

    selected = candidates[candidate_index]

    # Write official fields (even if spec is empty — category path is
    # the primary confirmation; spec binding is a separate concern)
    draft["category_path"] = selected["category_path"]
    draft["spec"] = {
        "product_type": selected["product_type"],
        "spec_version": selected["spec_version"],
    }

    # Mark confirmed
    draft["category_spec_candidates"]["confirmed"] = candidate_index

    # Only set ready if the candidate carries a valid Walmart spec.
    # Fallback candidates (from taxonomy cache miss) have empty spec
    # fields — they confirm the category path but do NOT open the
    # build-feed gate.  Real spec binding is a separate step.
    has_spec = bool(selected.get("product_type"))
    draft["submission_readiness"]["category_spec_ready"] = has_spec
    if not has_spec:
        reason = (
            f"Candidate index {candidate_index} confirmed category_path, "
            "but spec.product_type is empty. "
            "Taxonomy cache not available — real Walmart spec binding needed."
        )
        if reason not in draft["submission_readiness"].get("blocking_reasons", []):
            draft["submission_readiness"].setdefault("blocking_reasons", []).append(reason)

    # Persist
    store.write(product_key, draft)

    return {
        "status": "confirmed",
        "category_path": selected["category_path"],
        "spec_product_type": selected["product_type"],
        "spec_version": selected["spec_version"],
        "candidate_index": candidate_index,
    }
