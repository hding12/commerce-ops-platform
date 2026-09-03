from __future__ import annotations

import json
import os
import tempfile
import unittest

from core.bench_runner import BenchResult, BenchRun, save_bench_run, resolve_bench_dir


class TestBenchResult(unittest.TestCase):
    """BenchResult data class."""

    def test_success_result(self) -> None:
        r = BenchResult(task="text_facts", model="gemma-4-4b", success=True, latency_ms=1234.5)
        self.assertEqual(r.task, "text_facts")
        self.assertTrue(r.success)

    def test_failure_result(self) -> None:
        r = BenchResult(task="detail", model="gemma-4-4b", success=False, latency_ms=0, error="timeout")
        self.assertFalse(r.success)
        self.assertEqual(r.error, "timeout")


class TestBenchRun(unittest.TestCase):
    """BenchRun aggregation and summary."""

    def setUp(self) -> None:
        self.run = BenchRun(
            model_id="gemma-4-4b",
            profile="local-default",
            started_at="2026-05-25T10:00:00",
        )
        # 3 text_facts runs: 2 success, 1 fail
        self.run.runs = [
            BenchResult(task="text_facts", model="gemma-4-4b", success=True, latency_ms=1000),
            BenchResult(task="text_facts", model="gemma-4-4b", success=True, latency_ms=1500),
            BenchResult(task="text_facts", model="gemma-4-4b", success=False, latency_ms=120000, error="timeout"),
            BenchResult(task="image_facts", model="qwen3-vl-4b-instruct", success=True, latency_ms=5000, cold_start=True),
            BenchResult(task="image_facts", model="qwen3-vl-4b-instruct", success=True, latency_ms=3000),
        ]
        self.run.completed_at = "2026-05-25T10:05:00"

    def test_summary_has_all_tasks(self) -> None:
        s = self.run.summary()
        self.assertIn("text_facts", s)
        self.assertIn("image_facts", s)

    def test_success_rate_computed(self) -> None:
        s = self.run.summary()
        tf = s["text_facts"]
        self.assertEqual(tf["n_runs"], 3)
        self.assertEqual(tf["success_count"], 2)
        self.assertEqual(tf["success_rate"], round(2/3, 4))

    def test_percentiles_computed(self) -> None:
        s = self.run.summary()
        tf = s["text_facts"]
        self.assertEqual(tf["p50_latency_ms"], 1500)
        self.assertEqual(tf["p95_latency_ms"], 1500)

    def test_cold_start_identified(self) -> None:
        s = self.run.summary()
        img = s["image_facts"]
        self.assertEqual(img["cold_start_count"], 1)
        self.assertIsNotNone(img["cold_start_penalty_ms"])


class TestSaveBenchRun(unittest.TestCase):
    """save_bench_run writes to workspace/model-evals/."""

    def test_bench_file_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            evals_dir = os.path.join(tmpdir, "model-evals")
            os.makedirs(evals_dir, exist_ok=True)

            run = BenchRun(model_id="test-model", profile="local-default")
            run.runs = [
                BenchResult(task="copy", model="test-model", success=True, latency_ms=500),
            ]

            # Override the workspace dir
            filepath = save_bench_run(
                run, workspace_dir=tmpdir,
                task_models={"copy": "test-model"},
                selection_trace={"source": "explicit-override"},
                supports_vision_ok={"test-model": False},
            )
            self.assertTrue(os.path.exists(filepath))

            with open(filepath) as f:
                data = json.load(f)
            self.assertEqual(data["profile"], "local-default")
            self.assertEqual(data["task_models"], {"copy": "test-model"})
            self.assertEqual(data["selection_trace"], {"source": "explicit-override"})
            self.assertEqual(data["supports_vision_ok"], {"test-model": False})
            self.assertIn("summary", data)
            self.assertIn("runs", data)


class TestResolveBenchDir(unittest.TestCase):
    """resolve_bench_dir directory resolution."""

    def test_default_path(self) -> None:
        path = resolve_bench_dir()
        self.assertTrue(path.endswith("model-evals"))
        self.assertTrue(os.path.exists(path))

    def test_custom_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = resolve_bench_dir(workspace_dir=tmpdir)
            self.assertTrue(path.startswith(tmpdir))
            self.assertTrue(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
