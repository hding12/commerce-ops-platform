"""
model_capabilities.py — Canonical model state and capability inference.

Three-layer model control:
  1. Discovery layer: raw model ids from LM Studio /v1/models
  2. Normalization layer: raw ids → canonical model state
  3. Selection layer: canonical state → task routing

This file implements Layer 2: normalization + capability inference.
"""
from __future__ import annotations

from typing import Any

# Provider prefixes known to appear in LM Studio model ids
_PROVIDER_PREFIXES: list[str] = [
    "google/",
    "zai-org/",
    "qwen/",
    "meta-llama/",
    "microsoft/",
    "deepseek-ai/",
    "mistralai/",
    "cohere/",
    "nvidia/",
    "openai/",
]

# Vision prefixes (after canonicalization)
_VISION_CANONICAL_PREFIXES: list[str] = [
    "qwen3-vl-",
    "qwen2-vl-",
    "qwen-vl-",
    "llava-",
    "cogvlm-",
    "internvl-",
    "deepseek-vl-",
    "minicpm-v-",
    "phi-3-vision",
    "phi-3.5-vision",
    "glm-4.6v-",
    "glm-4v-",
]

# Family inference: canonical prefix → family name
_FAMILY_PREFIX_MAP: list[tuple[str, str]] = [
    ("gemma-4-",          "gemma-4"),
    ("gemma-3-",          "gemma-3"),
    ("gemma-2-",          "gemma-2"),
    ("qwen3.5-",          "qwen3.5"),
    ("qwen3-vl-",         "qwen3-vl"),
    ("qwen3-",            "qwen3"),
    ("qwen2-vl-",         "qwen2-vl"),
    ("qwen2.5-",          "qwen2.5"),
    ("qwen2-",            "qwen2"),
    ("qwen-vl-",          "qwen-vl"),
    ("glm-4.6v-",         "glm-4.6v"),
    ("glm-4v-",           "glm-4v"),
    ("llava-",            "llava"),
    ("cogvlm-",           "cogvlm"),
    ("internvl-",         "internvl"),
    ("deepseek-vl-",      "deepseek-vl"),
    ("deepseek-llm-",     "deepseek-llm"),
    ("mistral-",          "mistral"),
    ("mixtral-",          "mixtral"),
    ("llama-4",           "llama-4"),
    ("llama-3",           "llama-3"),
    ("phi-4-",            "phi-4"),
    ("phi-3.5-",          "phi-3.5"),
    ("phi-3-",            "phi-3"),
    ("minicpm-v-",        "minicpm-v"),
]


def _find_first_prefix(text: str, prefixes: list[str]) -> str | None:
    """Return the first prefix that matches text, or None."""
    lower = text.lower()
    for p in prefixes:
        if p in lower or lower.startswith(p.lower()):
            return p
    return None


def extract_provider_prefix(model_id: str) -> str | None:
    """Extract provider/org prefix from a model id.

    'google/gemma-4-e2b' → 'google/'
    'qwen3-vl-4b-instruct' → None
    """
    for prefix in _PROVIDER_PREFIXES:
        if model_id.lower().startswith(prefix.lower()):
            return prefix
    return None


def canonicalize_model_id(model_id: str) -> str:
    """Normalize a model id to canonical form.

    Rules:
      1. Strip provider prefix (google/, zai-org/, etc.)
      2. Lowercase
      3. Strip whitespace

    'google/gemma-4-e2b' → 'gemma-4-e2b'
    'zai-org/glm-4.6v-flash' → 'glm-4.6v-flash'
    'qwen3-vl-4b-instruct' → 'qwen3-vl-4b-instruct'
    """
    raw = model_id.strip()
    provider = extract_provider_prefix(raw)
    if provider:
        raw = raw[len(provider):]
    return raw.lower().strip()


def infer_model_family(model_id: str) -> str:
    """Infer model family from a raw or canonical model id.

    'google/gemma-4-e2b' → 'gemma-4'
    'gemma-4-e2b' → 'gemma-4'
    'glm-4.6v-flash' → 'glm-4.6v'
    'qwen3-vl-4b-instruct' → 'qwen3-vl'
    'unknown-model-xyz' → 'unknown-model'

    Uses canonical form internally for matching.
    Returns the raw model_id's major prefix segment as fallback.
    """
    canonical = canonicalize_model_id(model_id)
    for prefix, family in _FAMILY_PREFIX_MAP:
        if canonical.startswith(prefix.lower()):
            return family
    # Fallback: return the first segment before -
    first_seg = canonical.split("-")[0] if "-" in canonical else canonical
    return first_seg if first_seg else canonical


def infer_supports_vision(
    model_id: str,
    capabilities: dict[str, Any] | None = None,
) -> bool:
    """Determine if a model supports vision input.

    Priority:
      1. Explicit capabilities['vision'] === True
      2. Canonical id prefix match against known vision prefixes

    Missing capabilities is NOT an error — it's a normal degradation path.
    """
    # Priority 1: explicit capabilities
    if capabilities:
        if capabilities.get("vision") is True:
            return True

    # Priority 2: canonical prefix match
    canonical = canonicalize_model_id(model_id)
    for prefix in _VISION_CANONICAL_PREFIXES:
        if canonical.startswith(prefix.lower()):
            return True
    return False


# Backward compat alias
supports_vision = infer_supports_vision


def build_model_descriptor(
    model_id: str,
    capabilities: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a complete canonical model descriptor from a raw model id.

    Returns dict with:
        raw_id: Original model id
        canonical_id: Normalized form
        provider_prefix: Extracted provider prefix or None
        family: Inferred model family
        supports_vision: Vision capability determination
        detection_source: How vision was determined:
            'capabilities', 'canonical-prefix', or False
    """
    canonical = canonicalize_model_id(model_id)
    provider = extract_provider_prefix(model_id)
    family = infer_model_family(model_id)

    vision = infer_supports_vision(model_id, capabilities)
    if capabilities and capabilities.get("vision") is True:
        detection_source = "capabilities"
    elif vision:
        detection_source = "canonical-prefix"
    else:
        detection_source = "none"

    return {
        "raw_id": model_id,
        "canonical_id": canonical,
        "provider_prefix": provider,
        "family": family,
        "supports_vision": vision,
        "detection_source": detection_source,
    }
