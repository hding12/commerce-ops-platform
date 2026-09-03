from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from core.normalize import FIELD_TO_DICTIONARY
from runtime.config_loader import load_product_type
from runtime.draft_store import draft_dir, inference_path, read_intake, review_path
from runtime.normalizer import normalize_value


class ReviewError(Exception):
    """Raised when review generation fails."""


def _read_inference(draft_id: str) -> dict[str, Any]:
    path = inference_path(draft_id)
    if not path.exists():
        raise ReviewError(f"Inference file not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))
def build_review(draft_id: str) -> tuple[dict[str, Any], Path]:
    intake = read_intake(draft_id)
    inference = _read_inference(draft_id)

    # Re-normalize fields with dictionary mappings to reflect dictionary updates
    for field_name, payload in inference["field_suggestions"].items():
        dictionary_name = FIELD_TO_DICTIONARY.get(field_name)
        if dictionary_name:
            raw_value = payload.get("raw_value") or payload.get("value")
            if raw_value is not None:
                result = normalize_value(dictionary_name, raw_value)
                payload["normalized_code"] = result.normalized_code
                payload["normalization_status"] = result.normalization_status

    config = load_product_type(intake["product_type"])

    accepted_from_user: dict[str, Any] = {}
    normalized_passed: dict[str, Any] = {}
    needs_review: dict[str, Any] = {}
    unmapped_fields: dict[str, Any] = {}
    localized_texts_pending_review: dict[str, Any] = {}

    for field_name, payload in inference["field_suggestions"].items():
        source = payload.get("source")
        status = payload.get("normalization_status")
        if source == "user":
            accepted_from_user[field_name] = payload
        if status == "mapped" or status == "passthrough":
            normalized_passed[field_name] = payload
        if status == "unmapped":
            unmapped_fields[field_name] = payload
        if (
            field_name in config.get("review_required_fields", [])
            or status == "unmapped"
        ):
            needs_review[field_name] = payload

    # Reference fields that are unmapped → auto-passthrough, don't block review
    field_policies = config.get("field_policies", {})
    for field_name in list(unmapped_fields.keys()):
        policy = field_policies.get(field_name, {}).get("mode", "reference")
        if policy != "strict":
            payload = unmapped_fields.pop(field_name)
            raw_value = payload.get("raw_value") or payload.get("value", "")
            passed = {
                "value": raw_value,
                "source": payload.get("source"),
                "confidence": payload.get("confidence"),
                "field_name": field_name,
                "raw_value": raw_value,
                "normalized_code": str(raw_value),
                "normalization_status": "passthrough",
            }
            normalized_passed[field_name] = passed

    blocking_missing_fields = sorted(unmapped_fields.keys())

    for text_group, localized in inference.get("localized_text_suggestions", {}).items():
        if not isinstance(localized, dict):
            continue
        for locale, value in localized.items():
            field_key = f"localized_texts.{text_group}.{locale}"
            localized_texts_pending_review[field_key] = {
                "value": value,
                "source": "llm-copy",
                "review_status": "pending",
            }
            if field_key in config.get("review_required_fields", []):
                needs_review[field_key] = localized_texts_pending_review[field_key]

    # ── Detail content pending review (Batch 4) ──
    detail_content_pending_review: dict[str, Any] = {}
    detail_blocked_claims: list[str] = []
    detail_missing_facts: list[str] = []
    detail_content_infer = inference.get("detail_content", {})
    detail_debug_infer = inference.get("detail_debug", {})

    if detail_content_infer:
        es_content = detail_content_infer.get("es-CL", {})
        locale = "es-CL"

        # pdp_summary
        if es_content.get("pdp_summary"):
            key = f"detail_content.pdp_summary.{locale}"
            detail_content_pending_review[key] = {
                "value": es_content["pdp_summary"],
                "source": "llm-detail-copy",
                "review_status": "pending",
                "section_id": "pdp_summary",
            }

        # feature_bullets (joined for review)
        if es_content.get("feature_bullets"):
            key = f"detail_content.feature_bullets.{locale}"
            detail_content_pending_review[key] = {
                "value": "\n".join(es_content["feature_bullets"]),
                "source": "llm-detail-copy",
                "review_status": "pending",
                "section_id": "feature_bullets",
            }

        # sections[].body
        for section in es_content.get("sections", []):
            sec_id = section.get("id", "unknown")
            key = f"detail_content.section.{sec_id}.body.{locale}"
            detail_content_pending_review[key] = {
                "value": section.get("body", ""),
                "source": "llm-detail-copy",
                "review_status": "pending",
                "section_id": sec_id,
                "heading": section.get("heading", ""),
                "source_facts": section.get("source_facts", []),
            }

        # faq[].q and faq[].a
        for idx, faq_item in enumerate(es_content.get("faq", [])):
            q_key = f"detail_content.faq.{idx}.q.{locale}"
            a_key = f"detail_content.faq.{idx}.a.{locale}"
            detail_content_pending_review[q_key] = {
                "value": faq_item.get("q", ""),
                "source": "llm-detail-copy",
                "review_status": "pending",
                "faq_idx": idx,
                "intent": faq_item.get("intent", ""),
                "source_facts": faq_item.get("source_facts", []),
            }
            detail_content_pending_review[a_key] = {
                "value": faq_item.get("a", ""),
                "source": "llm-detail-copy",
                "review_status": "pending",
                "faq_idx": idx,
                "intent": faq_item.get("intent", ""),
                "source_facts": faq_item.get("source_facts", []),
            }

        # seo.meta_description
        seo = es_content.get("seo", {})
        if seo.get("meta_description"):
            key = f"detail_content.seo.meta_description.{locale}"
            detail_content_pending_review[key] = {
                "value": seo["meta_description"],
                "source": "llm-detail-copy",
                "review_status": "pending",
                "section_id": "seo_meta",
            }

        # geo.answer_summary
        geo = es_content.get("geo", {})
        if geo.get("answer_summary"):
            key = f"detail_content.geo.answer_summary.{locale}"
            detail_content_pending_review[key] = {
                "value": geo["answer_summary"],
                "source": "llm-detail-copy",
                "review_status": "pending",
                "section_id": "geo_answer",
            }

        # geo.citation_facts[].statement
        for idx, citation in enumerate(geo.get("citation_facts", [])):
            key = f"detail_content.geo.citation_facts.{idx}.statement.{locale}"
            detail_content_pending_review[key] = {
                "value": citation.get("statement", ""),
                "source": "llm-detail-copy",
                "review_status": "pending",
                "section_id": f"geo_citation_{idx}",
                "source_facts": citation.get("source_facts", []),
            }

    # Extract diagnostic info from detail_debug
    if detail_debug_infer:
        es_debug = detail_debug_infer.get("es-CL", {})
        detail_blocked_claims = sorted(es_debug.get("blocked_claims", []))
        detail_missing_facts = sorted(es_debug.get("missing_facts", []))

    non_blocking_missing_fields = sorted(
        slot
        for slot in config.get("optional_slots", [])
        if slot not in intake.get("hard_facts", {})
    )

    # Carry title_debug diagnostics through review (not a reviewable field)
    title_debug_override: dict[str, Any] = inference.get("title_debug", {})

    review = {
        "draft_id": draft_id,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "review_summary": {
            "product_type": intake["product_type"],
            "is_ready_for_approval": not blocking_missing_fields,
        },
        "accepted_from_user": accepted_from_user,
        "normalized_passed": normalized_passed,
        "localized_texts_pending_review": localized_texts_pending_review,
        "detail_content_pending_review": detail_content_pending_review,
        "detail_blocked_claims": detail_blocked_claims,
        "detail_missing_facts": detail_missing_facts,
        "detail_debug": inference.get("detail_debug", {}),
        "needs_review": needs_review,
        "unmapped_fields": unmapped_fields,
        "blocking_missing_fields": blocking_missing_fields,
        "non_blocking_missing_fields": non_blocking_missing_fields,
        "title_debug": title_debug_override,
    }
    path = review_path(draft_id)
    path.write_text(
        json.dumps(review, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return review, path
