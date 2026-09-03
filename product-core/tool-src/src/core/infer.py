from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from core.normalize import canonical_field_name, normalize_field_suggestions
from core.title_engine import fill_title_slots, fill_title_slots_full, polish_title
from core.detail_plan import build_detail_plan
from core.detail_completeness import check_category_readiness
from core.detail_copy import (
    assemble_detail_debug,
    build_detail_copy_prompt,
    validate_detail_copy_result,
)
from core.detail_audit import run_detail_audit
from runtime.config_loader import load_product_type


def _MIN_DETAIL_CONTENT() -> dict[str, Any]:
    """Return minimum legal detail content skeleton.

    Used as default when packs fail — ensures downstream consumers
    always get a parseable structure.
    """
    return {
        "pdp_summary": "",
        "feature_bullets": [],
        "sections": [],
        "faq": [],
        "seo": {
            "focus_term_pairs": [],
            "long_tail_terms": [],
            "meta_description_blocks": [],
            "section_snippets": [],
        },
        "geo": {
            "quote_fact_pairs": [],
            "answer_source_blocks": [],
            "citation_statements": [],
        },
    }
from runtime.draft_store import read_intake, write_inference
from runtime.llm_client import ChatMessage, LLMError, LMStudioClient
from runtime.local_model_policy import (
    ModelPreflightError,
    TASK_MODEL_FIELD_MAP,
    preflight_check,
)


class InferError(Exception):
    """Raised when draft inference fails."""


@dataclass
class InferRequest:
    draft_id: str
    model: str
    temperature: float = 0.1
    base_url: str = "http://127.0.0.1:1234"
    text_model: str | None = None
    image_model: str | None = None
    copy_model: str | None = None
    detail_model: str | None = None
    polish_model: str | None = None
    model_profile: str | None = None
    skip_model_preflight: bool = False


def _image_to_data_url(path: str) -> str:
    payload = Path(path).read_bytes()
    encoded = base64.b64encode(payload).decode("ascii")
    suffix = Path(path).suffix.lower()
    mime = "image/png" if suffix == ".png" else "image/jpeg"
    return f"data:{mime};base64,{encoded}"


def _task_models(request: InferRequest, preflight_result: dict[str, Any] | None = None) -> dict[str, str]:
    """Resolve per-task model assignments.

    Priority: preflight_result (full policy resolution) > legacy fallback.
    """
    if preflight_result and preflight_result.get("task_models"):
        return preflight_result["task_models"]

    # Legacy fallback (no preflight / backwards compat)
    return {
        "text_facts": request.text_model or request.model,
        "image_facts": request.image_model or request.model,
        "copy": request.copy_model or request.model,
        "detail": request.detail_model or request.copy_model or request.model,
        "polish": request.polish_model or request.copy_model or request.model,
    }


def _build_text_prompt(intake: dict[str, Any], product_type_config: dict[str, Any]) -> str:
    facts_focus = ", ".join(product_type_config["llm_inference_focus"]["text"])
    allowed_fields = product_type_config.get("allowed_text_fields", [])
    fields_clause = f"输出字段只保留 {', '.join(allowed_fields)}。\n"
    return (
        "你是一个通用商品事实推断助手。只输出严格JSON，不要解释。\n"
        f"product_type: {intake['product_type']}\n"
        f"关注字段: {facts_focus}\n"
        f"商品名称: {intake['input_text']['name']}\n"
        f"用户描述: {intake['input_text']['user_description']}\n"
        f"已知硬事实: {intake['hard_facts']}\n"
        f"{fields_clause}"
        f"{_build_value_constraints(product_type_config)}"
    )


def _build_value_constraints(product_type_config: dict[str, Any]) -> str:
    """根据字段策略和字典内容，生成值约束文本注入 prompt。

    strict 字段：LLM 必须只从字典中选择，超出则阻塞 review。
    reference 字段：字典值为参考，LLM 可自定义，不阻塞。
    """

    from core.normalize import FIELD_TO_DICTIONARY
    from runtime.config_loader import load_dictionary

    field_policies = product_type_config.get("field_policies", {})
    allowed_text_fields = product_type_config.get("allowed_text_fields", [])
    if allowed_text_fields:
        output_fields = [f for f in allowed_text_fields if f in FIELD_TO_DICTIONARY]
    else:
        # Fallback for legacy configs without allowed_text_fields:
        # derive from field_policies keys that have dictionary mappings
        output_fields = [f for f in field_policies if f in FIELD_TO_DICTIONARY]

    lines = []
    for field in output_fields:
        dict_name = FIELD_TO_DICTIONARY.get(field)
        if not dict_name:
            continue
        try:
            entries = load_dictionary(dict_name)
            codes = [e["code"] for e in entries]
        except Exception:
            continue

        policy = field_policies.get(field, {}).get("mode", "reference")
        if policy == "strict":
            lines.append(f"{field} → 只从以下值中选择: {', '.join(codes)}")
        else:
            lines.append(
                f"{field} → 优先从以下值中选择: {', '.join(codes)}。"
                "以上都不匹配时可自定义。"
            )

    if lines:
        return "\n字段值约束:\n" + "\n".join(lines) + "\n"
    return ""


def _build_image_prompt(intake: dict[str, Any], product_type_config: dict[str, Any]) -> str:
    image_focus = ", ".join(product_type_config["llm_inference_focus"]["image"])
    allowed_fields = product_type_config.get("allowed_image_fields", [])
    image_rules = product_type_config.get("image_prompt_rules", [])
    fields_clause = f"输出字段只保留 {', '.join(allowed_fields)}。\n"
    rules_clause = "\n".join(image_rules)
    if rules_clause:
        rules_clause += "\n"
    return (
        "你是一个商品图片事实推断助手。只输出严格JSON，不要解释。\n"
        f"product_type: {intake['product_type']}\n"
        f"关注字段: {image_focus}\n"
        f"{fields_clause}"
        f"{rules_clause}"
    )


def _build_copy_prompt(
    intake: dict[str, Any],
    product_type_config: dict[str, Any],
    normalized_fields: dict[str, dict[str, Any]],
    skip_es_cl_title: bool = False,
) -> str:
    normalized_facts = {
        key: value["normalized_code"]
        for key, value in normalized_fields.items()
        if value.get("normalization_status") in {"mapped", "passthrough"}
    }
    copy_focus = ", ".join(product_type_config["copy_profile"]["description_focus"])
    title_must_include = ", ".join(product_type_config["copy_profile"]["title_must_include"])
    es_title_preferred_label = product_type_config["copy_profile"].get("es_title_preferred_label", "")
    es_title_should_include_if_present = ", ".join(
        product_type_config["copy_profile"].get("es_title_should_include_if_present", [])
    )
    es_title_avoid_terms = ", ".join(
        product_type_config["copy_profile"].get("es_title_avoid_terms", [])
    )
    extra_rules: list[str] = []
    if es_title_preferred_label:
        extra_rules.append(f"es-CL 标题优先商品词: {es_title_preferred_label}")
    if es_title_should_include_if_present:
        extra_rules.append(
            f"如果标准化事实中存在，下列信息应尽量进入 es-CL 标题: {es_title_should_include_if_present}"
        )
    if es_title_avoid_terms:
        extra_rules.append(f"es-CL 标题避免这些词: {es_title_avoid_terms}")
    copy_rules = product_type_config.get("copy_prompt_rules", [])
    extra_rules.extend(copy_rules)
    extra_rules_text = "\n".join(extra_rules)
    return (
        "你是一个商品文案生成助手。只输出严格JSON，不要解释。\n"
        f"product_type: {intake['product_type']}\n"
        f"商品名称: {intake['input_text']['name']}\n"
        f"原始中文描述: {intake['input_text']['user_description']}\n"
        f"标准化事实: {normalized_facts}\n"
        f"title 必须尽量包含: {title_must_include}\n"
        f"description 重点: {copy_focus}\n"
        "输出字段只保留 title 和 short_description。\n"
        + ("" if skip_es_cl_title else
           "title 和 short_description 必须都包含 zh-CN 和 es-CL 两种语言版本。\n")
        + ("title 的 es-CL 版本由标题工程化系统负责，无需您生成。\n" if skip_es_cl_title else "")
        + "所有输出尽量简短：title 每种语言不超过 12 个词，short_description 每种语言只写 1 句。\n"
        "zh-CN 文案只能使用中文；es-CL 文案只能使用西班牙语，不要混入中文、英文、全角标点或中西混写。\n"
        f"{extra_rules_text}\n"
        + "你必须严格按照以下 JSON 结构输出，不得更改字段名或层级：\n"
        + ("{\
"
           '  "title": {"zh-CN": "中文标题"},\n'
           if skip_es_cl_title else
           "{\n"
           '  "title": {"zh-CN": "中文标题", "es-CL": "Spanish title"},\n')+
        '  "short_description": {"zh-CN": "中文描述", "es-CL": "Spanish description"}\n'
        "}\n"
        "禁止输出平铺字符串格式。错误示例——以下格式不允许：\n"
        '{"title": "中文标题 | Spanish title"}         ← 错误：平铺字符串\n'
        '{"title": "中文标题 / Spanish title"}         ← 错误：平铺字符串\n'
        "每个字段必须是 {\"locale\": \"text\"} 字典，每个语言单独一个条目。\n"
        "es-CL 必须用西班牙语，zh-CN 必须用中文，不要混写。"
    )


logger = logging.getLogger(__name__)


def _validate_copy_format(copy_result: dict) -> dict:
    """校验并修复 localized_text_suggestions 的格式。

    期望格式：每个字段（title, short_description）的值必须是
    {"zh-CN": "...", "es-CL": "..."} 字典。
    如果 LLM 返回平铺字符串，记录警告并尝试恢复。
    无法修复的格式（非字符串非字典、修复后 es-CL 仍为空）抛出 InferError。
    """
    for field in ["title", "short_description"]:
        value = copy_result.get(field)
        if value is None:
            continue
        if isinstance(value, dict):
            continue

        if isinstance(value, str):
            logger.warning(
                "copy_format_fix field=%s raw=%s",
                field, value[:200],
            )
            parts = re.split(r"\s*[|｜—–/-]\s*", value, maxsplit=1)
            if len(parts) == 2 and parts[0].strip() and parts[1].strip():
                copy_result[field] = {
                    "zh-CN": parts[0].strip(),
                    "es-CL": parts[1].strip(),
                }
            else:
                # Unfixable: flat string without separable locales
                raise InferError(
                    f"copy_format_unfixable field={field} "
                    f"raw={value[:200]}"
                )
        else:
            # Unfixable: neither dict nor string (e.g. list, number)
            raise InferError(
                f"copy_format_unfixable field={field} "
                f"type={type(value).__name__} value={str(value)[:200]}"
            )
    return copy_result


def _extract_field_suggestions(
    source_name: str,
    payload: dict[str, Any],
    allowed_fields: set[str],
) -> dict[str, dict[str, Any]]:
    suggestions: dict[str, dict[str, Any]] = {}
    for field_name, value in payload.items():
        if value in (None, "", [], {}):
            continue
        canonical_name = canonical_field_name(field_name)
        if canonical_name not in allowed_fields:
            continue
        suggestions[canonical_name] = {
            "value": value,
            "source": source_name,
            "confidence": None,
        }
    return suggestions


def _merge_suggestions(
    user_facts: dict[str, Any],
    text_suggestions: dict[str, dict[str, Any]],
    image_suggestions: dict[str, dict[str, Any]],
    intake_fields: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Merge user facts, text suggestions, and image suggestions.

    Priority: user facts (--fact) > CLI-provided fields (--sale-format, etc.)
              > LLM text suggestions > LLM image suggestions.
    """
    merged: dict[str, dict[str, Any]] = {}
    for field_name, value in user_facts.items():
        canonical_name = canonical_field_name(field_name)
        merged[canonical_name] = {
            "value": value,
            "source": "user",
            "confidence": 1.0,
        }
    # CLI-provided fields (e.g. --sale-format, --units-per-pack) are also
    # user-provided and must not be overridden by LLM suggestions
    _CLI_PROVIDED_FIELDS = {"sale_format", "units_per_pack"}
    if intake_fields:
        for field in _CLI_PROVIDED_FIELDS:
            if field in intake_fields and field not in merged:
                merged[field] = {
                    "value": intake_fields[field],
                    "source": "user",
                    "confidence": 1.0,
                }
    for source in (text_suggestions, image_suggestions):
        for field_name, payload in source.items():
            if field_name not in merged:
                merged[field_name] = payload
    return merged


def run_infer(request: InferRequest) -> tuple[dict[str, Any], Path]:
    intake = read_intake(request.draft_id)
    product_type_config = load_product_type(intake["product_type"])

    # --- Model preflight (Batch 4) ---
    model_overrides: dict[str, str | None] = {
        "text_facts": request.text_model,
        "image_facts": request.image_model,
        "copy": request.copy_model,
        "detail": request.detail_model,
        "polish": request.polish_model,
    }
    preflight_result: dict[str, Any] | None = None
    try:
        preflight_result = preflight_check(
            base_url=request.base_url,
            model_overrides=model_overrides,
            profile_name=request.model_profile,
            skip_preflight=request.skip_model_preflight,
        )
    except ModelPreflightError as exc:
        raise InferError(str(exc)) from exc

    client = LMStudioClient(base_url=request.base_url)
    task_models = _task_models(request, preflight_result)

    # Extract per-task timeouts from profile (if available)
    _TASK_TIMEOUT_KEY: dict[str, str] = {
        "text_facts": "text",
        "image_facts": "image",
        "copy": "copy",
        "detail": "detail",
        "polish": "polish",
    }
    profile_timeouts: dict[str, int] = {}
    if preflight_result and preflight_result.get("profile"):
        pts = preflight_result["profile"].get("task_timeouts_seconds", {})
        if pts:
            profile_timeouts = {k: int(v) for k, v in pts.items()}

    def _task_timeout(task_key: str) -> int | None:
        timeout_key = _TASK_TIMEOUT_KEY.get(task_key)
        if timeout_key and timeout_key in profile_timeouts:
            return profile_timeouts[timeout_key]
        return None

    text_prompt = _build_text_prompt(intake, product_type_config)
    image_prompt = _build_image_prompt(intake, product_type_config)
    allowed_text_fields = set(product_type_config.get("allowed_text_fields", []))
    allowed_image_fields = set(product_type_config.get("allowed_image_fields", []))

    try:
        text_result = client.chat_json(
            model=task_models["text_facts"],
            temperature=request.temperature,
            timeout_seconds=_task_timeout("text_facts"),
            messages=[
                ChatMessage(
                    role="system",
                    content="你是一个商品文本事实推断助手，只输出JSON。",
                ),
                ChatMessage(role="user", content=text_prompt),
            ],
        )
        image_result = client.chat_json(
            model=task_models["image_facts"],
            temperature=request.temperature,
            timeout_seconds=_task_timeout("image_facts"),
            messages=[
                ChatMessage(
                    role="system",
                    content="你是一个商品图片事实推断助手，只输出JSON。",
                ),
                ChatMessage(
                    role="user",
                    content=[
                        {"type": "text", "text": image_prompt},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": _image_to_data_url(intake["media_inputs"][0]["source_path"])
                            },
                        },
                    ],
                ),
            ],
        )
    except LLMError as exc:
        raise InferError(str(exc)) from exc

    text_suggestions = _extract_field_suggestions("llm-text", text_result, allowed_text_fields)
    image_suggestions = _extract_field_suggestions("llm-image", image_result, allowed_image_fields)
    merged = _merge_suggestions(
        intake["hard_facts"], text_suggestions, image_suggestions,
        intake_fields=intake,
    )
    normalized = normalize_field_suggestions(merged)

    # --- Title template engine: deterministic es-CL title generation ---
    copy_profile = product_type_config.get("copy_profile", {})
    title_template = copy_profile.get("title_template")
    title_slot_mapping = copy_profile.get("title_slot_mapping")
    has_title_template = bool(title_template)
    template_title: str | None = None
    filled_slots_debug: dict[str, str] | None = None
    full_template_title: str | None = None

    if title_template and title_slot_mapping:
        # Pass intake-level fields (units_per_pack, etc.) into hard_facts
        # so derived rules can access them
        enriched_hard_facts = dict(intake.get("hard_facts", {}))
        for top_field in ("units_per_pack", "sale_format"):
            if top_field in intake and top_field not in enriched_hard_facts:
                enriched_hard_facts[top_field] = intake[top_field]

        # Stage A: generate full title without length limit
        full_template_title, filled_slots_debug = fill_title_slots_full(
            template=title_template,
            slot_mapping=title_slot_mapping,
            normalized_facts=normalized,
            intake_hard_facts=enriched_hard_facts,
            product_type_config=product_type_config,
            locale="es-CL",
        )

        # Stage B: trim for backward-compatible output
        template_title, _ = fill_title_slots(
            template=title_template,
            slot_mapping=title_slot_mapping,
            normalized_facts=normalized,
            intake_hard_facts=enriched_hard_facts,
            product_type_config=product_type_config,
            locale="es-CL",
        )

    copy_prompt = _build_copy_prompt(
        intake, product_type_config, normalized,
        skip_es_cl_title=has_title_template,
    )

    # --- Dedup: detect template-backed es-CL title (Batch 4) ---
    dedup_trace: dict[str, Any] = {
        "title_copy_escl_skipped": False,
        "title_copy_escl_reason": None,
        "short_description_and_pdp_summary_coexist": True,
    }

    try:
        copy_result = client.chat_json(
            model=task_models["copy"],
            temperature=request.temperature,
            timeout_seconds=_task_timeout("copy"),
            max_tokens=4096,
            messages=[
                ChatMessage(
                    role="system",
                    content="你是一个商品多语言文案生成助手，只输出JSON。",
                ),
                ChatMessage(role="user", content=copy_prompt),
            ],
        )
        copy_result = _validate_copy_format(copy_result)
    except LLMError as exc:
        raise InferError(str(exc)) from exc

    # --- Dedup: for template-backed products, es-CL title comes from title engine ---
    if has_title_template and full_template_title is not None:
        # Override the LLM-generated es-CL title with title engine output
        if isinstance(copy_result.get("title"), dict):
            copy_result["title"]["es-CL"] = template_title or full_template_title
        else:
            copy_result["title"] = {"zh-CN": copy_result.get("title", ""), "es-CL": template_title or full_template_title}
        dedup_trace["title_copy_escl_skipped"] = True
        dedup_trace["title_copy_escl_reason"] = "template_backed_title_owned_by_title_engine"

    # --- Two-stage title output ---
    # title_full: information-complete title (Stage A), no platform length limit
    # title: backward-compat trimmed title (kept short-term)
    title_debug: dict[str, Any] = {}
    product_type_label = product_type_config.get("labels", {}).get("es-CL", "")
    polish_applied = False
    polish_fallback_reason: str | None = None

    if full_template_title:
        # Polish the FULL title (no length check — max_length=None)
        try:
            polished_full = polish_title(
                template_title=full_template_title,
                normalized_facts=normalized,
                product_type_label=product_type_label,
                client=client,
                model=task_models["polish"],
                temperature=request.temperature,
                max_length=None,
                timeout_seconds=_task_timeout("polish"),
            )
            if polished_full != full_template_title:
                polish_applied = True
            full_template_title = polished_full
        except Exception:
            polish_fallback_reason = "polish_exception"

        # Set title_full (new primary: complete information)
        if isinstance(copy_result.get("title"), dict):
            copy_result["title_full"] = {
                "zh-CN": copy_result["title"].get("zh-CN", ""),
                "es-CL": full_template_title,
            }
        else:
            copy_result["title_full"] = {
                "zh-CN": copy_result.get("title", ""),
                "es-CL": full_template_title,
            }

    if template_title:
        # Polish the trimmed title with default length check
        try:
            polished = polish_title(
                template_title=template_title,
                normalized_facts=normalized,
                product_type_label=product_type_label,
                client=client,
                model=task_models["polish"],
                temperature=request.temperature,
                timeout_seconds=_task_timeout("polish"),
            )
            template_title = polished
        except Exception:
            # Polish failed — keep the unpolished template title
            pass

        if isinstance(copy_result.get("title"), dict):
            copy_result["title"]["es-CL"] = template_title
        else:
            # Fallback: restructure if LLM output is flat
            copy_result["title"] = {
                "zh-CN": copy_result.get("title", ""),
                "es-CL": template_title,
            }

    # Build title_debug diagnostics
    if filled_slots_debug is not None:
        title_debug = {
            "es-CL": {
                "template": title_template,
                "filled_slots": filled_slots_debug,
                "polish_applied": polish_applied,
                "polish_fallback_reason": polish_fallback_reason,
            }
        }

    # --- Detail page copy stage (Phase 3: pack-based) ---
    detail_content: dict[str, Any] = _MIN_DETAIL_CONTENT()
    detail_debug: dict[str, Any] = {}
    detail_page_result: dict[str, Any] = {}
    detail_error: dict[str, Any] | None = None
    profile_config = (preflight_result or {}).get("profile", {})
    detail_non_blocking = profile_config.get("detail_non_blocking", True) if profile_config else True

    try:
        detail_plan = build_detail_plan(
            intake["product_type"],
            normalized,
            product_type_config,
        )
        # ── Run readiness gate check ──
        readiness_report = check_category_readiness(
            intake["product_type"],
            product_type_config,
        )
        detail_plan["readiness_report"] = readiness_report

        # ── Readiness gate: L0/L1 categories are blocked from full detail ──
        effective_level = readiness_report.get("effective_readiness_level", "L0")
        _BLOCKED_LEVELS = {"L0", "L1"}
        if effective_level in _BLOCKED_LEVELS:
            # Category not ready for full detail engineering.
            # Skip pack generation, keep minimal skeleton.
            ready_for_full_detail = False
            logger.info(
                "Category '%s' readiness=%s — blocked from full detail packs",
                intake["product_type"], effective_level,
            )
        else:
            ready_for_full_detail = True

        if detail_plan.get("profile") is not None and ready_for_full_detail:
            # ── Phase 3: Run 4 independent packs ──
            from core.detail_copy import (
                build_summary_pack_prompt,
                build_sections_pack_prompt,
                build_faq_pack_prompt,
                build_search_pack_prompt,
                validate_summary_pack_result,
                validate_sections_pack_result,
                validate_faq_pack_result,
                validate_search_pack_result,
                assemble_detail_content_from_packs,
            )

            _PACK_DEFS = [
                ("summary",  build_summary_pack_prompt,   validate_summary_pack_result),
                ("sections", build_sections_pack_prompt,  validate_sections_pack_result),
                ("faq",      build_faq_pack_prompt,       validate_faq_pack_result),
                ("search",   build_search_pack_prompt,    validate_search_pack_result),
            ]

            pack_results: dict[str, Any] = {}
            pack_errors: dict[str, dict[str, Any]] = {}
            pack_diagnostics: dict[str, dict[str, Any]] = {}

            for pack_name, prompt_builder, validator in _PACK_DEFS:
                try:
                    pack_prompt = prompt_builder(
                        intake["product_type"], product_type_config,
                        normalized, detail_plan,
                    )
                    pack_result, pack_diag = client.chat_json_with_diagnostics(
                        model=task_models["detail"],
                        temperature=request.temperature,
                        timeout_seconds=_task_timeout("detail"),
                        max_tokens=4096,
                        messages=[
                            ChatMessage(
                                role="system",
                                content="Eres un asistente de redacción de páginas de detalle de productos, solo JSON.",
                            ),
                            ChatMessage(role="user", content=pack_prompt),
                        ],
                    )
                    pack_diagnostics[pack_name] = {
                        "model": task_models["detail"],
                        "timeout_seconds": pack_diag.get("timeout_seconds"),
                        "prompt_chars": pack_diag.get("prompt_chars"),
                        "prompt_estimated_tokens": pack_diag.get("prompt_estimated_tokens"),
                        "latency_ms": pack_diag.get("latency_ms"),
                        "response_chars": pack_diag.get("response_chars"),
                        "finish_reason": pack_diag.get("finish_reason"),
                        "error_key": pack_diag.get("error_key"),
                    }

                    if pack_diag.get("error_key"):
                        pack_errors[pack_name] = {
                            "stage": "llm_call",
                            "error_key": pack_diag["error_key"],
                            "message": pack_diag.get("error_message"),
                            "model": task_models["detail"],
                            "latency_ms": pack_diag.get("latency_ms"),
                            "prompt_chars": pack_diag.get("prompt_chars"),
                            "timeout_seconds": pack_diag.get("timeout_seconds"),
                        }
                        continue

                    validated = validator(pack_result, detail_plan)
                    pack_results[pack_name] = validated

                except Exception as exc:
                    pack_errors[pack_name] = {
                        "stage": "validate",
                        "error_key": type(exc).__name__,
                        "message": str(exc),
                    }
                    pack_diagnostics.setdefault(pack_name, {})["error_key"] = type(exc).__name__

            # ── Assemble from pack results ──
            detail_page_result = pack_results
            summary_data = pack_results.get("summary")
            sections_data = pack_results.get("sections")
            faq_data = pack_results.get("faq")
            search_data = pack_results.get("search")

            detail_content = assemble_detail_content_from_packs(
                summary_data, sections_data, faq_data, search_data,
            )

            # ── Determine status ──
            failed_count = len(pack_errors)
            total_packs = len(_PACK_DEFS)
            success_count = total_packs - failed_count

            if failed_count == 0:
                detail_status = "full_success"
            elif success_count > 0:
                detail_status = "partial_success"
            else:
                detail_status = "full_failure"

            # ── Build detail_error ──
            if failed_count > 0:
                detail_error = {
                    "type": "pack_generation",
                    "status": detail_status,
                    "non_blocking": detail_non_blocking,
                    "message": (
                        "Detail page generation partially failed"
                        if detail_status == "partial_success"
                        else "Detail page generation fully failed"
                    ),
                    "failed_packs": sorted(pack_errors.keys()),
                    "pack_errors": pack_errors,
                    "pack_diagnostics": pack_diagnostics,
                }
                # Preserve legacy fields for backward compat
                first_err = next(iter(pack_errors.values()))
                detail_error["error_key"] = first_err.get("error_key", "pack_failure")
                detail_error["_legacy"] = True

            # ── Assemble detail_debug (on full assembled content) ──
            try:
                detail_debug = assemble_detail_debug(
                    product_type_config, detail_plan, detail_content, normalized,
                )
            except Exception:
                pass

            # ── Post-generation audit on full assembled content ──
            try:
                audit_report = run_detail_audit(
                    detail_content, detail_plan, normalized,
                )
                detail_debug = assemble_detail_debug(
                    product_type_config, detail_plan, detail_content,
                    normalized, audit_report=audit_report,
                )
            except Exception:
                pass

            # ── non_blocking policy ──
            if detail_status == "full_failure" and not detail_non_blocking:
                raise InferError(
                    f"Detail page generation failed (non_blocking=false): "
                    f"{detail_error}"
                )

        else:
            # ── Readiness gate blocked full detail ──
            # Assemble minimal debug with gate decision so downstream can consume
            if detail_plan.get("profile") is not None:
                try:
                    detail_debug = assemble_detail_debug(
                        product_type_config, detail_plan, detail_content, normalized,
                    )
                except Exception:
                    pass

        # When no profile or all packs failed with non_blocking, keep minimal content
    except Exception:
        if not detail_error:
            detail_error = {
                "type": "plan",
                "error_key": "unknown",
                "message": "Detail plan/build failed before LLM call",
            }
        if detail_non_blocking:
            logger.warning("Detail page generation failed (non-blocking): %s", detail_error)
            detail_content = _MIN_DETAIL_CONTENT()
            detail_debug = {}
            detail_page_result = {}
        else:
            raise

    inference = {
        "draft_id": request.draft_id,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "model_info": {
            "provider": "lmstudio",
            "model": request.model,
            "task_models": task_models,
            "temperature": request.temperature,
            "selection_trace": (preflight_result or {}).get("selection_trace", {}),
            "model_profile": request.model_profile,
        },
        "dedup_trace": dedup_trace,
        "task_outputs": {
            "infer-facts-from-text": text_result,
            "infer-facts-from-image": image_result,
            "infer-copy-from-normalized-facts": copy_result,
            "infer-detail-page-from-normalized-facts": detail_page_result,
        },
        "detail_error": detail_error,
        "field_suggestions": normalized,
        "localized_text_suggestions": copy_result,
        "title_debug": title_debug,
        "detail_content": detail_content,
        "detail_debug": detail_debug,
        "variant_suggestions": [],
        "missing_fields": [],
    }
    path = write_inference(request.draft_id, inference)
    return inference, path
