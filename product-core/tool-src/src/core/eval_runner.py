from __future__ import annotations

import base64
import json
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from core.infer import _build_copy_prompt, _build_image_prompt, _build_text_prompt, _validate_copy_format
from core.detail_copy import (
    build_detail_copy_prompt,
    validate_detail_copy_result,
)
from core.detail_plan import build_detail_plan
from runtime.config_loader import load_dictionary, load_product_type
from runtime.llm_client import ChatMessage, LLMError, LMStudioClient
from runtime.paths import eval_fixtures_root, evals_state_root


class EvalError(Exception):
    """Raised when eval execution fails."""


@dataclass
class EvalRunTaskRequest:
    product_type: str
    task_id: str
    model: str
    base_url: str = "http://127.0.0.1:1234"
    temperature: float = 0.1


_EVAL_IMAGE_ROOTS = {
    "leggings": Path(
        "/Users/huangweiding/Library/Mobile Documents/com~apple~CloudDocs/电商运营/业务面/货源/预上架商品/女士类/女士打底裤"
    ),
    "shawl": Path(
        "/Users/huangweiding/Library/Mobile Documents/com~apple~CloudDocs/电商运营/业务面/货源/预上架商品/女士类/女士羊绒披肩"
    ),
}

_COPY_TERM_ALIASES = {
    "calza": {"calza", "calzas", "legging", "leggings"},
    "leggings": {"calza", "calzas", "legging", "leggings"},
    "termica": {"termica", "termicas", "termico", "termicos"},
    "termicas": {"termica", "termicas", "termico", "termicos"},
    "termico": {"termica", "termicas", "termico", "termicos"},
    "termicos": {"termica", "termicas", "termico", "termicos"},
    "negra": {"negra", "negro", "negras", "negros"},
    "negro": {"negra", "negro", "negras", "negros"},
    "negras": {"negra", "negro", "negras", "negros"},
    "negros": {"negra", "negro", "negras", "negros"},
    "mujer": {"mujer", "mujeres", "femenina", "femeninas"},
    "mujeres": {"mujer", "mujeres", "femenina", "femeninas"},
    "femenina": {"mujer", "mujeres", "femenina", "femeninas"},
    "femeninas": {"mujer", "mujeres", "femenina", "femeninas"},
    "otonio": {"otono", "otonio", "invierno", "otono/invierno"},
    "otono": {"otono", "otonio", "invierno", "otono/invierno"},
    "azul": {"azul", "azules", "azul oscuro"},
    "geometrico": {"geometrico", "geometrica", "patron geometrico"},
    "geometrica": {"geometrico", "geometrica", "patron geometrico"},
    "chal": {"chal", "chales"},
    "chales": {"chal", "chales"},
}


def _image_to_data_url(path: Path) -> str:
    payload = path.read_bytes()
    encoded = base64.b64encode(payload).decode("ascii")
    suffix = path.suffix.lower()
    mime = "image/png" if suffix == ".png" else "image/jpeg"
    return f"data:{mime};base64,{encoded}"


def _normalize_eval_text(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    text = re.sub(r"[^a-z0-9\s/]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _title_contains_required_terms(title_value: str, required_terms: list[str]) -> bool:
    normalized_title = _normalize_eval_text(title_value)
    for term in required_terms:
        normalized_term = _normalize_eval_text(term)
        candidates = _COPY_TERM_ALIASES.get(normalized_term, {normalized_term})
        if not any(candidate in normalized_title for candidate in candidates):
            return False
    return True


def dataset_summary() -> dict[str, dict[str, int]]:
    root = eval_fixtures_root()
    summary: dict[str, dict[str, int]] = {}
    for product_dir in sorted(path for path in root.iterdir() if path.is_dir()):
        summary[product_dir.name] = {}
        for task_dir in sorted(path for path in product_dir.iterdir() if path.is_dir()):
            summary[product_dir.name][task_dir.name] = len(list(task_dir.glob("case-*.json")))
    return summary


def _load_cases(product_type: str, task_id: str) -> list[dict[str, Any]]:
    task_root = eval_fixtures_root() / product_type / task_id
    if not task_root.exists():
        raise EvalError(f"Fixture directory not found: {task_root}")
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(task_root.glob("case-*.json"))
    ]


def _resolve_workspace_eval_uri(uri: str) -> Path:
    prefix = "workspace-eval://"
    if not uri.startswith(prefix):
        raise EvalError(f"Unsupported eval image URI: {uri}")
    product_type, rel = uri[len(prefix):].split("/", 1)
    root = _EVAL_IMAGE_ROOTS.get(product_type)
    if root is None:
        raise EvalError(f"No eval image root configured for: {product_type}")
    path = root / rel
    if not path.exists():
        raise EvalError(f"Eval image not found: {path}")
    return path


def _build_fixture_intake(case: dict[str, Any], product_type: str) -> dict[str, Any]:
    config = load_product_type(product_type)
    if case["task_id"] == "infer-facts-from-text":
        return {
            "product_type": product_type,
            "input_text": {
                "name": config["labels"]["zh-CN"],
                "user_description": case["input"]["user_description"],
            },
            "hard_facts": {},
            "media_inputs": [],
        }
    if case["task_id"] == "infer-facts-from-image":
        return {
            "product_type": product_type,
            "input_text": {"name": config["labels"]["zh-CN"], "user_description": ""},
            "hard_facts": {},
            "media_inputs": [
                {"source_path": str(_resolve_workspace_eval_uri(uri))}
                for uri in case["input"]["images"]
            ],
        }
    if case["task_id"] == "infer-copy-from-normalized-facts":
        return {
            "product_type": product_type,
            "input_text": {"name": config["labels"]["zh-CN"], "user_description": ""},
            "hard_facts": {},
            "media_inputs": [],
        }
    if case["task_id"] == "infer-copy-format-stress":
        return {
            "product_type": product_type,
            "input_text": {"name": config["labels"]["zh-CN"], "user_description": ""},
            "hard_facts": {},
            "media_inputs": [],
        }
    if case["task_id"] == "infer-detail-page-from-normalized-facts":
        return {
            "product_type": product_type,
            "input_text": {"name": config["labels"]["zh-CN"], "user_description": ""},
            "hard_facts": {},
            "media_inputs": [],
        }
    raise EvalError(f"Unsupported task_id: {case['task_id']}")


def _run_case(client: LMStudioClient, request: EvalRunTaskRequest, case: dict[str, Any]) -> dict[str, Any]:
    product_type_config = load_product_type(request.product_type)
    intake = _build_fixture_intake(case, request.product_type)
    start = time.perf_counter()
    try:
        if request.task_id == "infer-facts-from-text":
            prompt = _build_text_prompt(intake, product_type_config)
            output = client.chat_json(
                model=request.model,
                temperature=request.temperature,
                messages=[
                    ChatMessage(role="system", content="你是一个商品文本事实推断助手，只输出JSON。"),
                    ChatMessage(role="user", content=prompt),
                ],
            )
        elif request.task_id == "infer-facts-from-image":
            prompt = _build_image_prompt(intake, product_type_config)
            content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
            for media in intake["media_inputs"]:
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": _image_to_data_url(Path(media["source_path"]))},
                    }
                )
            output = client.chat_json(
                model=request.model,
                temperature=request.temperature,
                messages=[
                    ChatMessage(role="system", content="你是一个商品图片事实推断助手，只输出JSON。"),
                    ChatMessage(role="user", content=content),
                ],
            )
        elif request.task_id == "infer-copy-from-normalized-facts":
            normalized = {
                key: {
                    "normalized_code": value,
                    "normalization_status": "mapped",
                }
                for key, value in case["input"]["normalized_facts"].items()
            }
            prompt = _build_copy_prompt(intake, product_type_config, normalized)
            output = client.chat_json(
                model=request.model,
                temperature=request.temperature,
                max_tokens=2048,
                messages=[
                    ChatMessage(role="system", content="你是一个商品多语言文案生成助手，只输出JSON。"),
                    ChatMessage(role="user", content=prompt),
                ],
            )
        elif request.task_id == "infer-copy-format-stress":
            normalized = {
                key: {
                    "normalized_code": value,
                    "normalization_status": "mapped",
                }
                for key, value in case["input"]["normalized_facts"].items()
            }
            prompt = _build_copy_prompt(intake, product_type_config, normalized)
            output = client.chat_json(
                model=request.model,
                temperature=request.temperature,
                max_tokens=2048,
                messages=[
                    ChatMessage(role="system", content="你是一个商品多语言文案生成助手，只输出JSON。"),
                    ChatMessage(role="user", content=prompt),
                ],
            )
            output = _validate_copy_format(output)
        elif request.task_id == "infer-detail-page-from-normalized-facts":
            normalized = {
                key: {
                    "normalized_code": value,
                    "normalization_status": "mapped",
                }
                for key, value in case["input"]["normalized_facts"].items()
            }
            detail_plan = build_detail_plan(
                request.product_type,
                normalized,
                product_type_config,
            )
            if detail_plan.get("profile") is not None:
                prompt = build_detail_copy_prompt(
                    request.product_type,
                    product_type_config,
                    normalized,
                    detail_plan,
                )
                output = client.chat_json(
                    model=request.model,
                    temperature=request.temperature,
                    max_tokens=4096,
                    messages=[
                        ChatMessage(
                            role="system",
                            content="Eres un asistente de redacción de páginas de detalle de productos, solo JSON.",
                        ),
                        ChatMessage(role="user", content=prompt),
                    ],
                )
                output = validate_detail_copy_result(output, detail_plan)
            else:
                output = {"locale": "es-CL", "error": "no_detail_page_profile"}

        else:
            raise EvalError(f"Unsupported task_id: {request.task_id}")

        latency_ms = round((time.perf_counter() - start) * 1000, 2)

        # Compute base assessment
        assessment = _assess_case(case, output)

        # Add Phase 3 assessment metrics for detail page tasks
        if request.task_id == "infer-detail-page-from-normalized-facts":
            assessment = _assess_detail_phase3(assessment, output, detail_plan)

        return {
            "case_id": case["case_id"],
            "status": "success",
            "latency_ms": latency_ms,
            "output": output,
            "assessment": assessment,
        }
    except LLMError as exc:
        latency_ms = round((time.perf_counter() - start) * 1000, 2)
        return {
            "case_id": case["case_id"],
            "status": "error",
            "latency_ms": latency_ms,
            "error": str(exc),
            "assessment": {"contract_success": False, "pass": False},
        }


def _assess_case(case: dict[str, Any], output: dict[str, Any]) -> dict[str, Any]:
    # ── Detail page assessment (Batch 6) ──
    if case["task_id"] == "infer-detail-page-from-normalized-facts":
        if not isinstance(output, dict) or "es-CL" not in output:
            return {
                "contract_success": False,
                "pass": False,
                "fact_grounding_ok": False,
                "missing_required_sections": ["output_structure_invalid"],
                "faq_quality_ok": False,
                "geo_answer_summary_ok": False,
                "unsupported_claims_found": [],
            }

        es = output.get("es-CL", {})

        # fact_grounding_ok: all blocks have source_facts
        fact_grounding_ok = True
        for section in es.get("sections", []):
            if not section.get("source_facts"):
                fact_grounding_ok = False
        for faq_item in es.get("faq", []):
            if not faq_item.get("source_facts"):
                fact_grounding_ok = False

        # missing_required_sections: check from profile
        profile = case.get("expected", {}).get("required_sections", [])
        present_section_ids = {s.get("id") for s in es.get("sections", [])}
        missing_required = [sid for sid in profile if sid not in present_section_ids]

        # faq_quality_ok: at least one FAQ with non-empty q and a
        faq_items = es.get("faq", [])
        faq_quality_ok = bool(faq_items) and all(
            bool(f.get("q") and f.get("a")) for f in faq_items
        )

        # geo_answer_summary_ok: present and non-empty
        geo = es.get("geo", {})
        geo_answer_summary_ok = bool(geo.get("answer_summary"))

        # unsupported_claims_found: check against forbidden_claims from case
        forbidden = case.get("expected", {}).get("forbidden_claims", [])
        unsupported_found: list[str] = []
        full_text = str(es)
        for claim in forbidden:
            if claim.lower() in full_text.lower():
                unsupported_found.append(claim)

        contract_success = fact_grounding_ok and not missing_required
        pass_result = (
            contract_success
            and faq_quality_ok
            and geo_answer_summary_ok
            and not unsupported_found
        )
        return {
            "contract_success": contract_success,
            "pass": pass_result,
            "fact_grounding_ok": fact_grounding_ok,
            "missing_required_sections": missing_required,
            "faq_quality_ok": faq_quality_ok,
            "geo_answer_summary_ok": geo_answer_summary_ok,
            "unsupported_claims_found": unsupported_found,
        }


    # --- Copy task assessment (infer-copy-from-normalized-facts / infer-copy-format-stress) ---
    expected_rules = case["expected_rules"]
    title = output.get("title", {})
    short_description = output.get("short_description", {})
    locale = expected_rules["language"]
    title_value = title.get(locale, "") if isinstance(title, dict) else ""
    short_value = short_description.get(locale, "") if isinstance(short_description, dict) else ""
    language_contract = isinstance(title, dict) and isinstance(short_description, dict)

    # ---- Legacy metric: title_must_include (still recorded for compat) ----
    required_terms = expected_rules.get("title_must_include", [])
    title_match = _title_contains_required_terms(title_value, required_terms)

    # ---- title_full assessment: reads output["title_full"] first, fallback title ----
    # In the eval runner, output is the raw LLM result (no template engine).
    # When infer.py processes the result, it adds title_full. The eval runner
    # may or may not have it — we prefer it when present.
    title_full_output = output.get("title_full", {})
    title_full_value = ""
    if isinstance(title_full_output, dict):
        title_full_value = title_full_output.get(locale, "")
    if not title_full_value:
        # Fallback to backward-compat title
        title_full_value = title_value
    required_terms_matched: int = 0
    required_terms_total: int = 0
    if required_terms and title_full_value:
        for term in required_terms:
            normalized_term = _normalize_eval_text(term)
            candidates = _COPY_TERM_ALIASES.get(normalized_term, {normalized_term})
            if any(candidate in _normalize_eval_text(title_full_value) for candidate in candidates):
                required_terms_matched += 1
        required_terms_total = len(required_terms)
    title_full_coverage = round(
        required_terms_matched / required_terms_total, 4
    ) if required_terms_total > 0 else 0.0
    title_full_assessment = {
        "required_terms_matched": required_terms_matched,
        "required_terms_total": required_terms_total,
        "required_term_coverage": title_full_coverage,
        "has_title_full": bool(title_full_value),
        "source": "title_full" if isinstance(title_full_output, dict) and title_full_output.get(locale) else "title_fallback",
    }

    # ---- title_compat assessment: backward-compat title (≤60 chars, from output["title"]) ----
    # This is NOT a real title_platform — that lives in mercado-ops. Here we
    # simply record the compat title's length as a side observation.
    title_compat_len = len(title_value) if title_value else 0
    title_compat_assessment = {
        "length": title_compat_len,
        "length_ok": title_compat_len <= 60,
        "required_terms_match": title_match,
    }

    # ---- Pass/fail: two-layer aware ----
    # For product types with title_template: pass = contract + title_full coverage
    #   (NOT dominated by Meli 60-char limit — title_full is the primary state)
    # For product types without title_template: keep old logic
    has_title_template = False
    try:
        pt_config = load_product_type(case.get("product_type", ""))
        if pt_config:
            has_title_template = bool(pt_config.get("copy_profile", {}).get("title_template"))
    except Exception:
        pass

    if has_title_template:
        title_full_pass = title_full_coverage >= 0.5 or title_match
        pass_result = language_contract and title_full_pass and bool(short_value)
    else:
        pass_result = language_contract and title_match and bool(short_value)

    return {
        "contract_success": language_contract,
        "title_contains_required_terms": title_match,
        "has_short_description": bool(short_value),
        "title_full_assessment": title_full_assessment,
        "title_compat_assessment": title_compat_assessment,
        "has_title_template": has_title_template,
        "pass": pass_result,
    }

def _assess_detail_phase3(
    assessment: dict[str, Any],
    output: dict[str, Any],
    detail_plan: dict[str, Any],
) -> dict[str, Any]:
    """Add Phase 3 assessment metrics to the detail page eval assessment.

    Metrics:
    - localized_phrase_ok: all available facts have phrase mappings
    - claim_strength_respected: no forbidden phrases found
    - english_leakage_absent: no English words in es-CL text
    - care_hallucination_absent: no care instructions when care facts missing
    - cross_block_repetition_ok: no excessive repetition across blocks
    - buyer_question_coverage_ok: FAQ covers expected question intents
    - post_generation_audit_complete: audit report is present in debug
    """
    from core.detail_audit import run_detail_audit

    es = output.get("es-CL", {})
    if not es:
        assessment.update({
            "localized_phrase_ok": False,
            "claim_strength_respected": True,
            "english_leakage_absent": True,
            "care_hallucination_absent": True,
            "cross_block_repetition_ok": True,
            "buyer_question_coverage_ok": False,
            "post_generation_audit_complete": False,
        })
        return assessment


    # Run audit to check English leakage, unsupported claims, repetition
    audit_report = run_detail_audit(
        output, detail_plan,
    )

    # localized_phrase_ok: check if plan has phrase mappings
    localized_phrases = detail_plan.get("localized_phrases", {})
    localized_phrase_ok = bool(localized_phrases)

    # claim_strength_respected: no forbidden phrases
    claim_strength_respected = len(audit_report.get("unsupported_claims", [])) == 0

    # english_leakage_absent: no English words
    english_leakage_absent = len(audit_report.get("english_leakage", [])) == 0

    # care_hallucination_absent: no care-specific instructions when care missing
    _care_missing = localized_phrases.get("_care_missing", {})
    if _care_missing.get("missing_facts"):
        # Check for care hallucinations in the full text
        full_text = str(es).lower()
        care_hallucination_absent = not any(
            phrase.lower() in full_text
            for phrase in [
                "agua tibia", "detergente suave", "secar a la sombra",
                "lavar a mano", "lavar a máquina", "planchar",
                "no usar blanqueador",
            ]
        )
    else:
        care_hallucination_absent = True

    # cross_block_repetition_ok: no excessive repetition
    repeated_phrases = audit_report.get("repetition_findings", [])
    cross_block_repetition_ok = len(repeated_phrases) == 0

    # buyer_question_coverage_ok: check FAQ coverage
    question_patterns = (
        detail_plan.get("profile_fields", {}).get("buyer_question_patterns", {})
    )
    faq_items = es.get("faq", [])
    generated_intents = {f.get("intent", "") for f in faq_items}
    if question_patterns:
        expected_intents = set(question_patterns.keys())
        covered = expected_intents & generated_intents
        # At least half of expected intents should be covered
        buyer_question_coverage_ok = len(covered) >= len(expected_intents) * 0.5
    else:
        buyer_question_coverage_ok = bool(faq_items)

    # post_generation_audit_complete: audit was run
    post_generation_audit_complete = bool(audit_report)

    # --- Four-layer evaluation groups (Batch 4/25-26) ---
    # Layer 1: Runtime availability (requires live bench run for full metrics)
    # Metrics that need live LM Studio: stage_success_rate, timeout_rate,
    # p50/p95_latency_ms, cold_start_penalty_ms — populated by bench runner.
    # Here we report what the eval/preflight context provides:
    model_loaded_ok = bool(detail_plan.get("profile"))
    task_resolved = bool(detail_plan.get("localized_phrases"))
    runtime_availability = {
        "model_loaded_ok": model_loaded_ok,
        "task_model_resolution_ok": task_resolved,
        "note": "Latency/success rate metrics require `product-core bench run`",
    }

    # Layer 2: Structural contract
    seo_projection = detail_plan.get("seo_projection", {})
    geo_projection = detail_plan.get("geo_projection", {})
    projection_fields_complete = bool(
        seo_projection.get("focus_term_pairs")
        and seo_projection.get("long_tail_terms")
        and seo_projection.get("meta_description_blocks")
        and seo_projection.get("section_snippets")
        and geo_projection.get("quote_fact_pairs")
        and geo_projection.get("answer_source_blocks")
        and geo_projection.get("citation_statements")
    )
    structural_contract = {
        "detail_structure_ok": assessment.get("contract_success", False),
        "required_sections_present": len(assessment.get("missing_required_sections", [])) == 0,
        "unknown_section_id_absent": assessment.get("contract_success", False),
        "projection_fields_complete": projection_fields_complete,
    }

    # Layer 3: Fact & safety
    fact_safety = {
        "fact_grounding_ok": assessment.get("fact_grounding_ok", False),
        "unsupported_claims_found": len(audit_report.get("unsupported_claims", [])) > 0,
        "faq_grounding_ok": assessment.get("faq_quality_ok", False),
        "forbidden_claims_blocked": claim_strength_respected,
    }

    # Layer 4: Effectiveness
    effectiveness = {
        "focus_term_coverage_ok": bool(seo_projection),
        "long_tail_term_coverage_ok": bool(seo_projection.get("long_tail_terms")),
        "answer_summary_directness_ok": assessment.get("geo_answer_summary_ok", False),
        "faq_query_shape_ok": buyer_question_coverage_ok,
        "es_cl_fluency_ok": english_leakage_absent,
        "repetition_rate_ok": cross_block_repetition_ok,
        "quote_fact_pair_quality_ok": bool(geo_projection.get("quote_fact_pairs")),
    }

    assessment.update({
        "localized_phrase_ok": localized_phrase_ok,
        "claim_strength_respected": claim_strength_respected,
        "english_leakage_absent": english_leakage_absent,
        "care_hallucination_absent": care_hallucination_absent,
        "cross_block_repetition_ok": cross_block_repetition_ok,
        "buyer_question_coverage_ok": buyer_question_coverage_ok,
        "post_generation_audit_complete": post_generation_audit_complete,
        "runtime_availability": runtime_availability,
        "structural_contract": structural_contract,
        "fact_safety": fact_safety,
        "effectiveness": effectiveness,
    })

    # Update overall pass: Phase 3 metrics also contribute
    all_phase3_ok = (
        localized_phrase_ok
        and claim_strength_respected
        and english_leakage_absent
        and care_hallucination_absent
        and cross_block_repetition_ok
        and buyer_question_coverage_ok
        and post_generation_audit_complete
    )
    assessment["pass"] = assessment.get("pass", False) and all_phase3_ok

    return assessment


def run_eval_task(request: EvalRunTaskRequest) -> tuple[dict[str, Any], str]:
    cases = _load_cases(request.product_type, request.task_id)
    client = LMStudioClient(base_url=request.base_url)
    case_results = [_run_case(client, request, case) for case in cases]
    success_cases = [item for item in case_results if item["status"] == "success"]
    pass_cases = [item for item in case_results if item["assessment"].get("pass")]
    contract_cases = [item for item in case_results if item["assessment"].get("contract_success")]
    avg_latency = round(
        sum(item["latency_ms"] for item in case_results) / len(case_results), 2
    ) if case_results else 0.0
    payload = {
        "run_id": datetime.now().astimezone().strftime("%Y%m%d-%H%M%S"),
        "product_type": request.product_type,
        "task_id": request.task_id,
        "model_id": request.model,
        "cases_total": len(case_results),
        "success_count": len(success_cases),
        "pass_count": len(pass_cases),
        "contract_success_rate": round(len(contract_cases) / len(case_results), 4) if case_results else 0.0,
        "pass_rate": round(len(pass_cases) / len(case_results), 4) if case_results else 0.0,
        "avg_latency_ms": avg_latency,
        "case_results": case_results,
    }
    out_dir = evals_state_root() / "runs"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{payload['run_id']}-{request.product_type}-{request.task_id}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload, str(path)
