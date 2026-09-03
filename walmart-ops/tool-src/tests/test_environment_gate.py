from __future__ import annotations

import unittest

from walmart_ops.core.environment_gate import (
    EnvironmentGateError,
    require_confirm_live_write,
    sandbox_warning,
)


class EnvironmentGateTest(unittest.TestCase):
    """7 combinations covering the environment gate decision matrix.

    environment x confirm_live_write → expect gate pass or reject.
    """

    # ── require_confirm_live_write ──────────────────────────────────────

    def test_none_no_confirm_ok(self) -> None:
        """None environment, no confirm → pass (implicit sandbox)."""
        require_confirm_live_write(None, False)  # should not raise

    def test_sandbox_no_confirm_ok(self) -> None:
        """sandbox environment, no confirm → pass."""
        require_confirm_live_write("sandbox", False)  # should not raise

    def test_sandbox_with_confirm_ok(self) -> None:
        """sandbox environment, with confirm → pass."""
        require_confirm_live_write("sandbox", True)  # should not raise

    def test_production_with_confirm_ok(self) -> None:
        """production environment, with confirm → pass."""
        require_confirm_live_write("production", True)  # should not raise

    def test_production_without_confirm_raises(self) -> None:
        """production environment, no confirm → EnvironmentGateError."""
        with self.assertRaises(EnvironmentGateError) as cm:
            require_confirm_live_write("production", False)
        self.assertIn("--confirm-live-write", str(cm.exception))

    def test_invalid_environment_raises(self) -> None:
        """invalid environment string → EnvironmentGateError."""
        with self.assertRaises(EnvironmentGateError) as cm:
            require_confirm_live_write("staging", False)
        self.assertIn("Invalid environment", str(cm.exception))

    def test_invalid_environment_with_confirm_raises(self) -> None:
        """invalid environment even with confirm → EnvironmentGateError."""
        with self.assertRaises(EnvironmentGateError) as cm:
            require_confirm_live_write("staging", True)
        self.assertIn("Invalid environment", str(cm.exception))

    # ── sandbox_warning ─────────────────────────────────────────────────

    def test_warning_none(self) -> None:
        self.assertEqual(
            sandbox_warning(None),
            "⚠ business persistence not guaranteed — sandbox only",
        )

    def test_warning_sandbox(self) -> None:
        self.assertEqual(
            sandbox_warning("sandbox"),
            "⚠ business persistence not guaranteed — sandbox only",
        )

    def test_warning_production(self) -> None:
        self.assertIsNone(sandbox_warning("production"))


if __name__ == "__main__":
    unittest.main()
