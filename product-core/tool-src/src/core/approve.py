from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from core.catalog_model import require_valid_catalog_model
from core.catalog_model_builder import build_catalog_model_from_media_inputs
from core.catalog_structure import rebuild_catalog_structure
from core.media_paths import MediaPathError, canonicalize_media_source_path
from core.product_media_storage import (
    ProductMediaStorageError,
    materialize_product_media,
)
from core.product_patch import ProductPatchError
from runtime.draft_store import read_intake, read_review, write_approval
from runtime.product_store import ensure_product_dir, write_product


class ApproveError(Exception):
    """Raised when draft approval fails."""


@dataclass
class ApproveRequest:
    draft_id: str
    product_key: str
    approved_by: str
    accept_fields: list[str]
    set_fields: dict[str, str]


def _apply_overrides(review: dict[str, Any], set_fields: dict[str, str]) -> dict[str, Any]:
    localized = review.get("localized_texts_pending_review", {})
    detail_pending = review.get("detail_content_pending_review", {})
    for key, value in set_fields.items():
        if key in localized:
            localized[key]["value"] = value
            localized[key]["review_status"] = "edited"
        elif key in detail_pending:
            detail_pending[key]["value"] = value
            detail_pending[key]["review_status"] = "edited"
        elif key in review.get("needs_review", {}):
            review["needs_review"][key]["value"] = value
        else:
            raise ApproveError(f"Unknown field for --set: {key}")
    return review


def _build_localized_texts(localized_pending: dict[str, Any]) -> dict[str, dict[str, str]]:
    texts: dict[str, dict[str, str]] = {}
    for field_key, payload in localized_pending.items():
        # localized_texts.title.es-CL
        _, group, locale = field_key.split(".", 2)
        texts.setdefault(group, {})[locale] = payload["value"]
    return texts


def _canonicalize_media_inputs(intake: dict[str, Any]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in intake.get("media_inputs", []):
        try:
            source_path = str(canonicalize_media_source_path(item["source_path"]))
        except MediaPathError as exc:
            raise ApproveError(str(exc)) from exc
        normalized.append({**item, "source_path": source_path})
    return normalized


def _rebuild_detail_content(review: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the structured detail_content dict from pending review + set overrides."""
    detail_pending = review.get("detail_content_pending_review", {})
    if not detail_pending:
        return {}

    locale = "es-CL"
    sections: list[dict[str, Any]] = []
    faq_items: list[dict[str, Any]] = {}
    feature_bullets: list[str] = []
    pdp_summary = ""
    seo: dict[str, Any] = {}
    geo: dict[str, Any] = {}
    geo_citations: dict[int, dict[str, Any]] = {}

    for field_key, payload in detail_pending.items():
        # detail_content.pdp_summary.es-CL
        parts = field_key.split(".")
        if len(parts) < 3:
            continue
        block_type = parts[1]  # pdp_summary, feature_bullets, section, faq, seo, geo

        if block_type == "pdp_summary":
            pdp_summary = payload["value"]

        elif block_type == "feature_bullets":
            feature_bullets = [line.strip() for line in payload["value"].split("\n") if line.strip()]

        elif block_type == "section":
            # detail_content.section.{id}.body.es-CL
            sec_id = parts[2]
            if parts[3] == "body":
                existing = next((s for s in sections if s["id"] == sec_id), None)
                if existing:
                    existing["body"] = payload["value"]
                    if "heading" in payload:
                        existing["heading"] = payload["heading"]
                    if "source_facts" in payload:
                        existing["source_facts"] = payload["source_facts"]
                else:
                    sections.append({
                        "id": sec_id,
                        "heading": payload.get("heading", ""),
                        "body": payload["value"],
                        "source_facts": payload.get("source_facts", []),
                    })

        elif block_type == "faq":
            # detail_content.faq.{idx}.q.es-CL or .a.es-CL
            idx = int(parts[2])
            sub = parts[3]  # q or a
            if idx not in faq_items:
                faq_items[idx] = {"intent": payload.get("intent", "")}
            if sub == "q":
                faq_items[idx]["q"] = payload["value"]
            elif sub == "a":
                faq_items[idx]["a"] = payload["value"]
            # Preserve source_facts from either q or a payload
            if "source_facts" in payload and payload["source_facts"]:
                faq_items[idx]["source_facts"] = payload["source_facts"]

        elif block_type == "seo" and parts[2] == "meta_description":
            seo["meta_description"] = payload["value"]

        elif block_type == "geo":
            if parts[2] == "answer_summary":
                geo["answer_summary"] = payload["value"]
            elif parts[2] == "citation_facts":
                # detail_content.geo.citation_facts.{idx}.statement.es-CL
                cid = int(parts[3])
                if cid not in geo_citations:
                    geo_citations[cid] = {}
                geo_citations[cid]["statement"] = payload["value"]
                if "source_facts" in payload:
                    geo_citations[cid]["source_facts"] = payload["source_facts"]

    content: dict[str, Any] = {}
    content["pdp_summary"] = pdp_summary
    content["feature_bullets"] = feature_bullets
    content["sections"] = sections
    content["faq"] = [
        faq_items[idx]
        for idx in sorted(faq_items.keys())
    ]
    if seo:
        content["seo"] = seo
    if geo:
        geo["citation_facts"] = [
            geo_citations[cid]
            for cid in sorted(geo_citations.keys())
        ]
        content["geo"] = geo

    return {locale: content}


def approve_draft(request: ApproveRequest) -> tuple[dict[str, Any], str, str]:
    intake = read_intake(request.draft_id)
    review = read_review(request.draft_id)

    review = _apply_overrides(review, request.set_fields)

    # Blocking check after override processing.
    # --set only covers localized_text fields, not blocking attribute fields.
    blocking = [
        f for f in review.get("blocking_missing_fields", [])
        if f not in request.set_fields
    ]
    if blocking:
        raise ApproveError(
            "Draft still has blocking fields: " + ", ".join(blocking)
            + ". Update the dictionary and re-run review, or fix the infer prompt."
        )

    required_review_fields = set(review.get("needs_review", {}).keys())
    accepted = set(request.accept_fields) | set(request.set_fields.keys())
    missing_acceptance = required_review_fields - accepted
    if missing_acceptance:
        raise ApproveError(
            "Missing approval decisions for: " + ", ".join(sorted(missing_acceptance))
        )

    ensure_product_dir(request.product_key)

    approval = {
        "draft_id": request.draft_id,
        "approved_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "approved_by": request.approved_by,
        "approval_result": "approved",
        "field_decisions": {
            field: {
                "decision": "edited" if field in request.set_fields else "accepted"
            }
            for field in sorted(accepted)
        },
    }

    localized_texts = _build_localized_texts(review.get("localized_texts_pending_review", {}))

    # Carry title_debug diagnostics from inference through approval
    title_debug = review.get("title_debug", {})

    # Rebuild detail_content from pending review (with any set overrides applied)
    detail_content = _rebuild_detail_content(review)
    # detail_debug carries the diagnostic info from the inference
    # (read from review if present, falls back to empty)
    detail_debug: dict[str, Any] = review.get("detail_debug", {})
    if not detail_debug:
        # Fallback: pull from review's extracted diagnostics
        es_debug: dict[str, Any] = {}
        blocked = review.get("detail_blocked_claims", [])
        missing = review.get("detail_missing_facts", [])
        if blocked or missing:
            es_debug["blocked_claims"] = blocked
            es_debug["missing_facts"] = missing
        if es_debug:
            detail_debug = {"es-CL": es_debug}

    try:
        media_inputs = materialize_product_media(
            request.product_key,
            _canonicalize_media_inputs(intake),
        )
    except ProductMediaStorageError as exc:
        raise ApproveError(str(exc)) from exc

    product = {
        "product_key": request.product_key,
        "version": 1,
        "status": "active",
        "product_type": review["review_summary"]["product_type"],
        "sale_format": review["normalized_passed"].get("sale_format", {}).get("normalized_code")
        or intake["sale_format"],
        "units_per_pack": review["normalized_passed"].get("units_per_pack", {}).get("normalized_code")
        or intake["units_per_pack"],
        "source_language": intake["source_language"],
        "origin": {
            "draft_id": request.draft_id,
            "approved_by": request.approved_by,
            "approved_at": approval["approved_at"],
        },
        "localized_texts": localized_texts,
        "title_debug": title_debug,
        "detail_content": detail_content,
        "detail_debug": detail_debug,
        "attributes": {
            key: {
                "value": payload.get("normalized_code"),
                "raw_value": payload.get("raw_value"),
            }
            for key, payload in review["normalized_passed"].items()
            if key not in {"sale_format", "units_per_pack"}
        },
        "variants": [],
        "media_assets": [
            {
                "asset_key": item["asset_key"],
                "source_path": item["source_path"],
                "roles": [item["role_hint"]],
                "variant_key": item.get("variant_key"),
                "sub_role": item.get("sub_role", item["role_hint"]),
                "origin_source_path": item.get("origin_source_path"),
                "style_key": item.get("style_key"),
                **{k: item.get(k) for k in ("asset_scope", "style_code", "style_label",
                   "color_key", "color_label", "size_key", "size_label",
                   "pattern_key", "pattern_label", "role", "sort_order")
                   if item.get(k) is not None},
            }
            for item in media_inputs
        ],
    }

    # Build canonical catalog model
    media_assets = product.get("media_assets", [])
    if media_assets:
        catalog_model = build_catalog_model_from_media_inputs(
            request.product_key,
            review["review_summary"]["product_type"],
            media_assets,
        )
        require_valid_catalog_model(catalog_model)
    else:
        from core.catalog_model import empty_catalog_model
        catalog_model = empty_catalog_model(
            request.product_key,
            review["review_summary"]["product_type"],
        )
    product["catalog_model"] = catalog_model

    approval_path = write_approval(request.draft_id, approval)

    # Build canonical catalog structure (compiles from catalog_model when valid)
    product = rebuild_catalog_structure(product)

    # Copy Paris color mapping suggestions from review into product if available
    paris_review = review.get("channel_mapping_suggestions", {}).get("paris")
    if paris_review:
        if "channel_mappings" not in product:
            product["channel_mappings"] = {}
        product["channel_mappings"]["paris"] = paris_review
    else:
        # Compute Paris color mapping from built catalog_model
        try:
            _infer_paris_mapping_for_product(product, request)
        except Exception as exc:
            __import__("sys").stderr.write(f"Warning: Paris mapping fallback failed: {exc}\n")

    product_path = write_product(request.product_key, product)
    return product, str(product_path), str(approval_path)


def _infer_paris_mapping_for_product(product: dict[str, Any], request: ApproveRequest) -> None:
    """Compute Paris color mapping for each style->color node and write to channel_mappings."""
    import json as _json
    from pathlib import Path
    from runtime.paths import paris_snapshot_path
    from core.paris_color_registry import load_raw_paris_color_snapshot, normalize_paris_color_options

    snapshot = paris_snapshot_path()
    if not snapshot or not snapshot.is_file():
        return

    # Load alias rules
    alias_path = Path(__file__).resolve().parent.parent / "runtime" / "dictionaries" / "paris_color_aliases.json"
    try:
        alias_rules = _json.loads(alias_path.read_text(encoding="utf-8"))
    except Exception:
        alias_rules = {}

    try:
        raw = load_raw_paris_color_snapshot(snapshot)
        registry = normalize_paris_color_options(raw, alias_rules)
    except Exception as exc:
        print(f"Warning: Paris registry load failed: {exc}", file=__import__("sys").stderr)
        return

    from core.paris_color_node_reader import validate_paris_color_nodes
    from core.paris_color_mapping_store import get_paris_color_mapping, upsert_paris_color_mapping
    from core.paris_color_mapper import coarse_filter_candidates, choose_paris_color_with_llm, _deterministic_decision
    from core.color_analysis_engine import analyze_color_node_assets
    from datetime import datetime
    import sys

    report = validate_paris_color_nodes(product)
    if not report["ok"]:
        for issue in report["issues"]:
            code = issue.get("code", "?")
            sk = issue.get("style_key", "")
            ck = issue.get("color_key", "")
            msg = issue.get("message", "")
            print(f"  [{code}] {sk}/{ck}: {msg}", file=sys.stderr)
        print("  Warning: Paris color mapping skipped — validation issues exist", file=sys.stderr)
        return

    for node in report["nodes"]:
        sk = node["style_key"]
        ck = node["color_key"]
        cl = node["color_label"]
        existing = get_paris_color_mapping(product, sk, ck)
        if existing and existing.get("status") != "stale":
            continue
        try:
            analysis = analyze_color_node_assets(node["hero_paths"], node["detail_paths"])
            candidates = coarse_filter_candidates(cl, analysis, registry)
            if not candidates:
                result = {
                    "status": "unmapped", "selected": None, "confidence": 0.0,
                    "reason": "no_candidates_found", "candidates": [],
                    "analysis": analysis,
                    "inference": {"engine": "deterministic", "model": "rule-based", "inferred_at": "now"},
                }
            else:
                try:
                    from runtime.llm_client import LMStudioClient
                    client = LMStudioClient()
                    decision = choose_paris_color_with_llm(
                        product.get("product_type", ""), node.get("style_label", ""),
                        cl, analysis, candidates, client=client,
                    )
                except Exception:
                    decision = _deterministic_decision(cl, analysis, candidates)

                selected_id = decision.get("selected", {}).get("option_id")
                selected = next((c for c in candidates if c.get("option_id") == selected_id), None)
                if not selected and candidates:
                    selected = candidates[0]
                confidence = decision.get("confidence", 0.5)
                is_close = (len(candidates) > 1 and
                            abs(candidates[0].get("score", 0) - candidates[1].get("score", 0)) < 0.1)
                from core.paris_color_mapper import _determine_status
                result = {
                    "status": _determine_status(confidence, is_close),
                    "selected": {"option_id": selected["option_id"], "label": selected["label"]} if selected else None,
                    "confidence": confidence,
                    "reason": decision.get("reason", "rule_based_match"),
                    "candidates": [{"option_id": c["option_id"], "label": c["label"], "score": c.get("score", 0)}
                                   for c in candidates[:5]],
                    "analysis": analysis,
                    "inference": {
                        "engine": "deterministic", "model": "rule-based",
                        "inferred_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    },
                }
            if result:
                store_payload = {"color_key": ck, "color_label": cl, "paris_color_mapping": result}
                upsert_paris_color_mapping(product, sk, ck, store_payload)
        except Exception as exc:
            print(f"  Warning: Paris mapping failed for {sk}/{ck}: {exc}", file=sys.stderr)
            continue
