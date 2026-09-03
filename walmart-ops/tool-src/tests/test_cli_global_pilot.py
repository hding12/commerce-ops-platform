from __future__ import annotations

import unittest
from unittest.mock import patch

from click.testing import CliRunner

from walmart_ops.cli.main import cli


class CliGlobalPilotTest(unittest.TestCase):
    def setUp(self) -> None:
        self.runner = CliRunner()

    def test_submit_feed_global_pilot_help_contains_confirm_option(self) -> None:
        result = self.runner.invoke(cli, ["publish", "submit-feed-global-pilot", "--help"])
        self.assertEqual(result.exit_code, 0)
        self.assertIn("--confirm-live-write", result.output)

    def test_submit_feed_global_pilot_requires_production(self) -> None:
        result = self.runner.invoke(
            cli,
            [
                "publish",
                "submit-feed-global-pilot",
                "--store-key",
                "longsee",
                "--product-key",
                "shawl-acrylic-black-001",
                "--environment",
                "sandbox",
                "--confirm-live-write",
            ],
        )
        self.assertEqual(result.exit_code, 2)
        self.assertIn("production only", result.output)

    def test_submit_feed_global_pilot_requires_confirm(self) -> None:
        result = self.runner.invoke(
            cli,
            [
                "publish",
                "submit-feed-global-pilot",
                "--store-key",
                "longsee",
                "--product-key",
                "shawl-acrylic-black-001",
                "--environment",
                "production",
            ],
        )
        self.assertEqual(result.exit_code, 2)
        self.assertIn("--confirm-live-write", result.output)

    @patch("walmart_ops.cli.main.submit_item_feed_global_pilot")
    def test_submit_feed_global_pilot_success_calls_submitter(self, mock_submit) -> None:
        mock_submit.return_value = {
            "submission_mode": "global_pilot",
            "feed_id": "feed-global-123",
        }

        result = self.runner.invoke(
            cli,
            [
                "publish",
                "submit-feed-global-pilot",
                "--store-key",
                "longsee",
                "--product-key",
                "shawl-acrylic-black-001",
                "--environment",
                "production",
                "--confirm-live-write",
            ],
        )
        self.assertEqual(result.exit_code, 0)
        mock_submit.assert_called_once()
        self.assertIn("feed-global-123", result.output)

    @patch("walmart_ops.cli.main.monitor_feed_global_pilot")
    def test_monitor_feed_global_pilot_calls_monitor(self, mock_monitor) -> None:
        mock_monitor.return_value = {
            "submission_mode": "global_pilot",
            "status": "INPROGRESS",
        }

        result = self.runner.invoke(
            cli,
            [
                "publish",
                "monitor-feed-global-pilot",
                "--store-key",
                "longsee",
                "--product-key",
                "shawl-acrylic-black-001",
                "--environment",
                "production",
            ],
        )
        self.assertEqual(result.exit_code, 0)
        mock_monitor.assert_called_once()
        self.assertIn("INPROGRESS", result.output)


if __name__ == "__main__":
    unittest.main()
