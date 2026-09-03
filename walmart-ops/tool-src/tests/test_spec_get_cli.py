from __future__ import annotations

import subprocess
import sys
import unittest


class SpecGetCliTest(unittest.TestCase):
    """CLI-level tests for ``walmart-ops spec get``.

    These invoke the real ``walmart-ops`` binary via subprocess,
    so they verify the full CLI wiring (args parsing → error handling).
    """

    WALMART_OPS = ["/Library/Frameworks/Python.framework/Versions/3.10/bin/python3", "-m", "walmart_ops.cli.main"]

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            self.WALMART_OPS + ["spec", "get"] + list(args),
            capture_output=True, text=True, timeout=15,
        )

    def test_invalid_feed_type_exits_2_no_traceback(self) -> None:
        """``--feed-type INVALID`` must exit 2 without Python traceback."""
        r = self._run("--feed-type", "INVALID")
        self.assertEqual(r.returncode, 2, f"expected exit 2, got {r.returncode}")
        self.assertNotIn("Traceback", r.stderr + r.stdout,
                         "Must not leak Python traceback to user")
        self.assertIn("Unknown feed type", r.stderr + r.stdout,
                       "Must show human-readable error message")

    def test_live_probe_without_args_exits_2_no_traceback(self) -> None:
        """``--live-probe`` without args must exit 2 without traceback."""
        r = self._run("--live-probe")
        self.assertEqual(r.returncode, 2, f"expected exit 2, got {r.returncode}")
        self.assertNotIn("Traceback", r.stderr + r.stdout,
                         "Must not leak Python traceback")
        self.assertIn("--live-probe requires", r.stderr + r.stdout,
                       "Must show usage error message")


if __name__ == "__main__":
    unittest.main()
