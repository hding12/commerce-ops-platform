"""
bench_runner.py — Local model benchmark infrastructure.

Records task latency, success rate, and model availability metrics
for each task stage. Results are written to workspace/model-evals/
as runtime diagnostics — never part of product.json.

Part of Batch 4 (25/26 local LLM optimization).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Any


@dataclass
class BenchResult:
    """Result of a single benchmark run for one task stage."""

    task: str                          # text_facts, image_facts, copy, detail, polish
    model: str
    success: bool
    latency_ms: float
    error: str | None = None
    cold_start: bool = False
    timestamp: str = ""


@dataclass
class BenchRun:
    """Aggregated benchmark results for one model across all task stages."""

    model_id: str
    profile: str = ""
    runs: list[BenchResult] = field(default_factory=list)
    started_at: str = ""
    completed_at: str = ""

    @property
    def task_results(self) -> dict[str, list[BenchResult]]:
        grouped: dict[str, list[BenchResult]] = {}
        for r in self.runs:
            grouped.setdefault(r.task, []).append(r)
        return grouped

    def summary(self) -> dict[str, Any]:
        """Compute aggregate metrics per task."""
        summary: dict[str, Any] = {}
        for task, results in self.task_results.items():
            latencies = [r.latency_ms for r in results if r.success]
            successes = sum(1 for r in results if r.success)
            total = len(results)
            cold_starts = sum(1 for r in results if r.cold_start)
            summary[task] = {
                "n_runs": total,
                "success_count": successes,
                "success_rate": round(successes / total, 4) if total > 0 else 0.0,
                "p50_latency_ms": _percentile(latencies, 50) if latencies else None,
                "p95_latency_ms": _percentile(latencies, 95) if latencies else None,
                "cold_start_count": cold_starts,
                "cold_start_penalty_ms": _cold_start_penalty(results) if cold_starts > 0 else None,
            }
        return summary


def _percentile(values: list[float], p: int) -> float:
    sorted_vals = sorted(values)
    idx = max(0, min(len(sorted_vals) - 1, int(len(sorted_vals) * p / 100)))
    return sorted_vals[idx]


def _cold_start_penalty(results: list[BenchResult]) -> float | None:
    """Estimate cold-start penalty as the difference between first and median latency."""
    warm = [r for r in results if not r.cold_start]
    if not warm:
        return None
    cold = [r for r in results if r.cold_start]
    cold_median = _percentile([r.latency_ms for r in cold], 50)
    warm_median = _percentile([r.latency_ms for r in warm], 50)
    return round(cold_median - warm_median, 2)


def resolve_bench_dir(workspace_dir: str | None = None) -> str:
    """Resolve the workspace/model-evals/ output directory."""
    if workspace_dir:
        evals_dir = os.path.join(workspace_dir, "model-evals")
    else:
        # Default: relative to project root
        base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        evals_dir = os.path.join(base, "workspace", "model-evals")
    os.makedirs(evals_dir, exist_ok=True)
    return evals_dir


def save_bench_run(run: BenchRun, workspace_dir: str | None = None,
                   task_models: dict[str, str] | None = None,
                   selection_trace: dict[str, Any] | None = None,
                   supports_vision_ok: dict[str, bool] | None = None) -> str:
    """Save a BenchRun to workspace/model-evals/ as JSON.

    Args:
        run: The BenchRun with aggregated results.
        workspace_dir: Optional workspace directory override.
        task_models: Optional dict of task→model assignments.
        selection_trace: Optional model selection trace.

    Returns the output file path.
    """
    evals_dir = resolve_bench_dir(workspace_dir)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    # Use profile or "multi-model" as filename prefix (not a single model_id)
    safe_prefix = run.profile.replace("/", "_") if run.profile else "multi-model"
    filename = f"bench-{safe_prefix}-{timestamp}.json"
    filepath = os.path.join(evals_dir, filename)

    output = {
        "profile": run.profile,
        "model_id": run.model_id,  # kept for backward compat; use task_models for real assignment
        "task_models": task_models or {},
        "selection_trace": selection_trace or {},
        "supports_vision_ok": supports_vision_ok or {},
        "started_at": run.started_at,
        "completed_at": run.completed_at,
        "summary": run.summary(),
        "runs": [asdict(r) for r in run.runs],
    }

    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, ensure_ascii=False)
    return filepath


# ---------------------------------------------------------------------------
# Bench execution — runs actual LLM calls per task stage
# ---------------------------------------------------------------------------
_TASK_BENCH_PROMPTS: dict[str, str] = {
    "text_facts": "Generate product facts from: name=Chal, description=Soft warm shawl.",
    "image_facts": "Describe the product you see in the image.",
    "copy": "Generate title and short_description for: product=Chal acrílico mujer.",
    "detail": "Generate a detail page section about material texture for a shawl.",
    "polish": "Fix Spanish grammar: Chal acrílico para mujer calido.",
}

_TASK_MAX_TOKENS: dict[str, int] = {
    "text_facts": 200,
    "image_facts": 300,
    "copy": 400,
    "detail": 800,
    "polish": 100,
}


def _get_test_png_b64() -> str:
    """Return a minimal 1x1 white PNG as base64 for vision bench tests."""
    import base64, struct, zlib
    raw_data = zlib.compress(b'\x00\xff\xff\xff\xff')
    ihdr_data = struct.pack('>IIBBBBB', 1, 1, 8, 6, 0, 0, 0)
    ihdr_crc = zlib.crc32(b'IHDR' + ihdr_data)
    idat_crc = zlib.crc32(b'IDAT' + raw_data)
    iend_crc = zlib.crc32(b'IEND')
    png = (
        b'\x89PNG\r\n\x1a\n'
        + struct.pack('>I', 13) + b'IHDR' + ihdr_data + struct.pack('>I', ihdr_crc)
        + struct.pack('>I', len(raw_data)) + b'IDAT' + raw_data + struct.pack('>I', idat_crc)
        + struct.pack('>I', 0) + b'IEND' + struct.pack('>I', iend_crc)
    )
    return base64.b64encode(png).decode('ascii')


def _run_single_bench(
    task: str,
    model: str,
    client: Any,
    base_url: str,
    is_cold_start: bool,
) -> BenchResult:
    """Run a single benchmark call for one task stage."""
    from runtime.llm_client import ChatMessage

    prompt = _TASK_BENCH_PROMPTS.get(task, "Describe the product.")
    max_tokens = _TASK_MAX_TOKENS.get(task, 200)
    timestamp = datetime.now().isoformat(timespec="seconds")
    start = time.perf_counter()

    try:
        if task == "image_facts":
            # Send a real image via data URL to exercise the VL input path
            _TEST_PNG_B64 = _get_test_png_b64()
            image_url = f"data:image/png;base64,{_TEST_PNG_B64}"
            result = client.chat_json(
                model=model,
                temperature=0.1,
                max_tokens=max_tokens,
                timeout_seconds=120,
                messages=[
                    ChatMessage(role="system", content="Describe the product in the image in Spanish."),
                    ChatMessage(role="user", content=[
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": image_url}},
                    ]),
                ],
            )
        else:
            result = client.chat_json(
                model=model,
                temperature=0.1,
                max_tokens=max_tokens,
                timeout_seconds=120,
                messages=[
                    ChatMessage(role="system", content="Eres un asistente. Responde en español."),
                    ChatMessage(role="user", content=prompt),
                ],
            )
        latency_ms = round((time.perf_counter() - start) * 1000, 2)
        return BenchResult(
            task=task, model=model, success=True,
            latency_ms=latency_ms, cold_start=is_cold_start,
            timestamp=timestamp,
        )
    except Exception as exc:
        latency_ms = round((time.perf_counter() - start) * 1000, 2)
        return BenchResult(
            task=task, model=model, success=False,
            latency_ms=latency_ms, error=str(exc)[:200],
            cold_start=is_cold_start, timestamp=timestamp,
        )


def run_bench(
    base_url: str,
    model_profile: str | None = None,
    n_warmup: int = 0,
    n_measure: int = 3,
    workspace_dir: str | None = None,
) -> dict[str, Any]:
    """Run a full benchmark across all task stages.

    Args:
        base_url: LM Studio base URL.
        model_profile: Optional profile name for model selection.
        n_warmup: Number of warmup runs (discarded from latency stats).
        n_measure: Number of measurement runs per task.
        workspace_dir: Optional workspace directory for output.

    Returns:
        Dict with bench results and summary.
    """
    from runtime.local_model_policy import preflight_check, TASK_KEYS
    from runtime.llm_client import LMStudioClient

    # Resolve models via preflight
    preflight = preflight_check(
        base_url=base_url,
        model_overrides={},
        profile_name=model_profile,
    )
    task_models = preflight["task_models"]
    profile_name = preflight.get("selection_trace", {}).get("profile") or model_profile or "none"

    client = LMStudioClient(base_url=base_url)
    bench_run = BenchRun(
        model_id=list(task_models.values())[0] if task_models else "unknown",
        profile=profile_name,
        started_at=datetime.now().isoformat(timespec="seconds"),
    )

    total_runs = n_warmup + n_measure
    for task_key in TASK_KEYS:
        model = task_models.get(task_key, "")
        run_count = 0
        while run_count < total_runs:
            is_cold = run_count < n_warmup
            result = _run_single_bench(
                task=task_key, model=model, client=client,
                base_url=base_url, is_cold_start=is_cold,
            )
            if not is_cold:
                bench_run.runs.append(result)
                run_count += 1
            else:
                run_count += 1
            if not result.success:
                break  # Stop early on failure

    bench_run.completed_at = datetime.now().isoformat(timespec="seconds")

    # Build supports_vision_ok per model
    supports_vision_ok: dict[str, bool] = {}
    for task_key, model in task_models.items():
        if task_key == "image_facts":
            from runtime.local_model_policy import LoadedModel
            supports_vision_ok[model] = LoadedModel(model).supports_vision

    # Save results with task_models and selection_trace
    filepath = save_bench_run(
        bench_run, workspace_dir=workspace_dir,
        task_models=task_models,
        selection_trace=preflight.get("selection_trace", {}),
        supports_vision_ok=supports_vision_ok,
    )

    return {
        "task_models": task_models,
        "selection_trace": preflight.get("selection_trace", {}),
        "supports_vision_ok": supports_vision_ok,
        "summary": bench_run.summary(),
        "output_path": filepath,
    }
