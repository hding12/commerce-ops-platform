"""
local_model_policy.py — Batch 4: Local Model Preflight & Policy Resolution

Three-layer model control:
  1. Discovery: list_loaded_models() → raw model list from LM Studio
  2. Normalization: LoadedModel with canonical state
  3. Selection: resolve_task_models() with hierarchical matching

Discovery failures are fail-fast (network/JSON errors).
Missing capabilities is NOT an error — canonical + family fallback.
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Task model identifiers
# ---------------------------------------------------------------------------
TASK_KEYS = ("text_facts", "image_facts", "copy", "detail", "polish")

TASK_MODEL_FIELD_MAP: dict[str, str] = {
    "text_model": "text_facts",
    "image_model": "image_facts",
    "copy_model": "copy",
    "detail_model": "detail",
    "polish_model": "polish",
}

_VISION_TASKS = {"image_facts"}
_TEXT_TASKS = {"text_facts", "copy", "detail", "polish"}


class ModelPreflightError(Exception):
    """Raised when model preflight fails (unrecoverable)."""


# ---------------------------------------------------------------------------
# Layer 2: Model normalization — canonical model state
# ---------------------------------------------------------------------------
class LoadedModel:
    """Represents a loaded model with canonical state.

    Fields:
        raw_id: Original model id from LM Studio.
        canonical_id: Normalized form (no provider prefix, lowercase).
        provider_prefix: e.g. 'google/' or None.
        family: Inferred model family (e.g. 'gemma-4', 'qwen3-vl').
        supports_vision: Whether model supports image input.
        detection_source: 'capabilities', 'canonical-prefix', or 'none'.
    """

    def __init__(self, model_id: str, capabilities: dict[str, Any] | None = None):
        from runtime.model_capabilities import build_model_descriptor

        desc = build_model_descriptor(model_id, capabilities or {})
        self.raw_id = desc["raw_id"]
        self.canonical_id = desc["canonical_id"]
        self.provider_prefix = desc["provider_prefix"]
        self.family = desc["family"]
        self.supports_vision = desc["supports_vision"]
        self.detection_source = desc["detection_source"]

    @property
    def model_id(self) -> str:
        """Backward-compat: return raw_id for code that still uses .model_id."""
        return self.raw_id


# ---------------------------------------------------------------------------
# Layer 1: Discovery — query LM Studio
# ---------------------------------------------------------------------------
def list_loaded_models(base_url: str, timeout: int = 10) -> list[LoadedModel]:
    """Query LM Studio /v1/models for currently loaded models.

    Raises ModelPreflightError on network/JSON errors or empty model list.
    Missing 'capabilities' field in individual model objects is NOT an error
    — the normalization layer (LoadedModel) handles it gracefully.
    """
    import urllib.error
    import urllib.request

    url = f"{base_url.rstrip('/')}/v1/models"
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise ModelPreflightError(
            f"Cannot reach LM Studio at {base_url}: {exc}"
        ) from exc
    except (json.JSONDecodeError, OSError) as exc:
        raise ModelPreflightError(
            f"Invalid response from LM Studio at {base_url}: {exc}"
        ) from exc

    models: list[LoadedModel] = []
    for item in body.get("data", []):
        model_id = item.get("id", "")
        if model_id:
            capabilities = item.get("capabilities", {})
            models.append(LoadedModel(model_id, capabilities))

    if not models:
        raise ModelPreflightError(
            f"LM Studio at {base_url} reports no loaded models. "
            "Load a model in LM Studio first."
        )

    return models


# ---------------------------------------------------------------------------
# Profile loading
# ---------------------------------------------------------------------------
_PROFILES_DIR: str | None = None


def _get_profiles_dir() -> str:
    global _PROFILES_DIR
    if _PROFILES_DIR is None:
        _PROFILES_DIR = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "runtime",
            "model_profiles",
        )
    return _PROFILES_DIR


def load_profile(profile_name: str) -> dict[str, Any]:
    profile_path = os.path.join(_get_profiles_dir(), f"{profile_name}.json")
    if not os.path.exists(profile_path):
        available = [
            f.replace(".json", "")
            for f in os.listdir(_get_profiles_dir())
            if f.endswith(".json") and f != "__init__.py"
        ]
        raise ModelPreflightError(
            f"Model profile '{profile_name}' not found. "
            f"Available profiles: {sorted(available)}"
        )
    with open(profile_path, encoding="utf-8") as f:
        return json.load(f)


def list_profiles() -> list[dict[str, Any]]:
    profiles: list[dict[str, Any]] = []
    profiles_dir = _get_profiles_dir()
    for fname in sorted(os.listdir(profiles_dir)):
        if fname.endswith(".json") and fname != "__init__.py":
            with open(os.path.join(profiles_dir, fname), encoding="utf-8") as f:
                data = json.load(f)
            profiles.append({
                "profile": data.get("profile", fname.replace(".json", "")),
                "label": data.get("label", ""),
            })
    return profiles


# ---------------------------------------------------------------------------
# Layer 3: Selection — hierarchical task model resolution
# ---------------------------------------------------------------------------
def _match_model(
    candidate: str,
    loaded: LoadedModel,
    *,
    vision_required: bool = False,
) -> tuple[bool, str]:
    """Check if candidate matches a loaded model at any matching level.

    Returns (matched, match_mode) where match_mode is one of:
        'raw-exact', 'canonical-exact', 'family', 'prefix', or empty string.
    """
    if vision_required and not loaded.supports_vision:
        return False, ""

    cl = candidate.lower().strip()

    # 1. Raw exact match
    if cl == loaded.raw_id.lower():
        return True, "raw-exact"

    # 2. Canonical exact match
    if cl == loaded.canonical_id:
        return True, "canonical-exact"

    # 3. Family match: candidate and loaded model share the same inferred family
    from runtime.model_capabilities import infer_model_family
    candidate_family = infer_model_family(cl)
    if candidate_family and candidate_family == loaded.family.lower():
        return True, "family"

    # 4. Prefix match: candidate is a prefix of canonical id
    if loaded.canonical_id.startswith(f"{cl}-") or loaded.canonical_id == cl:
        return True, "prefix"

    return False, ""


def _find_first_loaded(
    candidates: list[str],
    loaded_models: list[LoadedModel],
    *,
    vision_required: bool = False,
) -> tuple[str | None, str]:
    """Find the first candidate that matches any loaded model.

    Returns (matched_raw_id, match_mode) or (None, '').

    Matching priority within each candidate:
      raw-exact → canonical-exact → family → prefix
    Only considers vision-capable models when vision_required=True.
    """
    for candidate in candidates:
        for lm in loaded_models:
            matched, mode = _match_model(candidate, lm, vision_required=vision_required)
            if matched:
                return lm.raw_id, mode
    return None, ""


def resolve_task_models(
    explicit_overrides: dict[str, str | None],
    loaded_models: list[LoadedModel],
    profile: dict[str, Any] | None = None,
) -> tuple[dict[str, str], dict[str, Any]]:
    """Resolve models for each task stage using hierarchical matching.

    Selection priority:
      1. CLI explicit override (raw-exact, then canonical-exact match)
      2. Profile candidates (raw-exact → canonical-exact → family → prefix)
      3. Auto-detect: any loaded model matching vision/text requirement
      4. Fail-fast with ModelPreflightError

    Returns:
        Tuple of (task_models dict, selection_trace dict).
    """
    loaded_ids_raw: set[str] = {m.raw_id for m in loaded_models}
    vision_ids_raw: set[str] = {m.raw_id for m in loaded_models if m.supports_vision}

    task_models: dict[str, str] = {}
    trace: dict[str, Any] = {
        "source": "auto-detect",
        "profile": profile.get("profile") if profile else None,
        "loaded_models_snapshot": sorted(loaded_ids_raw),
        "loaded_models_snapshot_raw": sorted(loaded_ids_raw),
        "loaded_models_snapshot_canonical": sorted(m.canonical_id for m in loaded_models),
        "vision_capable_models_raw": sorted(vision_ids_raw),
        "vision_capable_models_canonical": sorted(
            m.canonical_id for m in loaded_models if m.supports_vision
        ),
        "stage_selections": {},
    }

    for task_key in TASK_KEYS:
        vision_required = task_key in _VISION_TASKS
        selected_raw_id: str | None = None
        match_mode: str = ""

        # Cache rejected candidates per task for trace
        rejected: list[dict[str, Any]] = []

        # 1. Explicit override (CLI)
        explicit = explicit_overrides.get(task_key)
        if explicit:
            exp_lower = explicit.lower().strip()
            for lm in loaded_models:
                if vision_required and not lm.supports_vision:
                    continue
                if exp_lower == lm.raw_id.lower():
                    selected_raw_id = lm.raw_id
                    match_mode = "explicit-raw"
                    break
                if exp_lower == lm.canonical_id:
                    selected_raw_id = lm.raw_id
                    match_mode = "explicit-canonical"
                    break
            if not selected_raw_id:
                raise ModelPreflightError(
                    f"Explicit {task_key} model '{explicit}' is not loaded. "
                    f"Loaded models: {sorted(loaded_ids_raw)}"
                )
            task_models[task_key] = selected_raw_id
            trace["stage_selections"][task_key] = {
                "selected_raw_id": selected_raw_id,
                "selected_canonical_id": next(
                    m.canonical_id for m in loaded_models if m.raw_id == selected_raw_id
                ),
                "selected_family": next(
                    m.family for m in loaded_models if m.raw_id == selected_raw_id
                ),
                "match_mode": match_mode,
                "vision_required": vision_required,
            }
            continue

        # 2. Profile candidate match (hierarchical)
        profile_key = f"{task_key.replace('_facts', '')}_model_candidates"
        if task_key == "text_facts":
            profile_key = "text_facts_model_candidates"
        elif task_key == "image_facts":
            profile_key = "image_facts_model_candidates"

        profile_candidates: list[str] = []
        if profile:
            profile_candidates = profile.get(profile_key, [])

        selected_raw_id, match_mode = _find_first_loaded(
            profile_candidates, loaded_models, vision_required=vision_required,
        )
        if selected_raw_id:
            _log_rejected(rejected, profile_candidates, selected_raw_id)

        # 3. Auto-detect: any loaded model
        if not selected_raw_id:
            for lm in sorted(loaded_models, key=lambda m: m.raw_id):
                if vision_required and not lm.supports_vision:
                    rejected.append({
                        "raw_id": lm.raw_id,
                        "canonical_id": lm.canonical_id,
                        "reason": "no-vision" if vision_required else "skipped",
                    })
                    continue
                selected_raw_id = lm.raw_id
                match_mode = "auto-detect"
                break

        if not selected_raw_id:
            raise ModelPreflightError(
                f"No model available for task '{task_key}'. "
                f"Loaded models: {sorted(loaded_ids_raw)}. "
                f"Profile candidates: {profile_candidates}. "
                f"Vision required: {vision_required}."
            )

        task_models[task_key] = selected_raw_id
        sel_item = {
            "selected_raw_id": selected_raw_id,
            "selected_canonical_id": next(
                m.canonical_id for m in loaded_models if m.raw_id == selected_raw_id
            ),
            "selected_family": next(
                m.family for m in loaded_models if m.raw_id == selected_raw_id
            ),
            "match_mode": match_mode,
            "vision_required": vision_required,
        }
        if rejected:
            sel_item["rejected_candidates"] = rejected[:10]
        trace["stage_selections"][task_key] = sel_item

        if match_mode and match_mode != "auto-detect":
            trace["source"] = "model-profile"

    # Update source to explicit-override if any override was used
    if any(explicit_overrides.get(k) for k in TASK_KEYS):
        trace["source"] = "explicit-override"

    return task_models, trace


def _log_rejected(
    rejected_list: list[dict[str, Any]],
    candidates: list[str],
    matched_id: str,
) -> None:
    """Record candidates that were tried before a match was found."""
    for c in candidates:
        if c == matched_id:
            break
        rejected_list.append({"candidate": c, "reason": "not-matched"})


# ---------------------------------------------------------------------------
# Preflight orchestrator
# ---------------------------------------------------------------------------
def preflight_check(
    base_url: str,
    model_overrides: dict[str, str | None],
    profile_name: str | None = None,
    skip_preflight: bool = False,
) -> dict[str, Any]:
    """Run model preflight: check LM Studio, resolve task models.

    Args:
        base_url: LM Studio base URL.
        model_overrides: Explicit model overrides per task.
        profile_name: Optional profile name.
        skip_preflight: If True, skip the loaded-models check (debug only).

    Returns:
        Dict with preflight result.

    Raises:
        ModelPreflightError: On preflight failure.
    """
    start = time.perf_counter()

    profile = None
    if profile_name:
        profile = load_profile(profile_name)

    loaded_models: list[LoadedModel] = []
    if not skip_preflight:
        loaded_models = list_loaded_models(base_url)
    else:
        # In skip mode, use a minimal stub that is vision-capable.
        # This creates a synthetic "local" entry — NOT a replacement
        # for real discovery.
        loaded_models = [LoadedModel("local", {"vision": True})]

    task_models, selection_trace = resolve_task_models(
        model_overrides, loaded_models, profile,
    )

    latency_ms = round((time.perf_counter() - start) * 1000, 2)

    return {
        "ok": True,
        "latency_ms": latency_ms,
        "task_models": task_models,
        "selection_trace": selection_trace,
        "profile": profile,
    }
