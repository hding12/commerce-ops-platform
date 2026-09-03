"""Tests for feed error summary API and CLI."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.walmart.feeds import (
    FeedsApiError,
    get_feed_error_summary,
)
from walmart_ops.core.feed_monitor import (
    _fetch_feed_error_summary,
)


def _write_feed_state(
    temp_dir: Path,
    store_key: str = "test-store",
    environment: str = "sandbox",
    product_key: str = "prod-1",
    feed_id: str = "feed@123",
) -> None:
    state_dir = temp_dir / "state" / store_key / "feeds" / environment
    state_dir.mkdir(parents=True)
    (state_dir / f"{product_key}.json").write_text(
        json.dumps({
            "product_key": product_key,
            "feed_id": feed_id,
            "status": "ERROR",
        }),
        encoding="utf-8",
    )


def _make_secrets(temp_dir: Path, store_key: str = "test-store") -> Path:
    secrets_dir = temp_dir / "secrets" / store_key
    secrets_dir.mkdir(parents=True)
    (secrets_dir / "walmart-app.sandbox.json").write_text(
        json.dumps({
            "client_id": "cid", "client_secret": "csecret",
            "market": "cl", "environment": "sandbox",
        }),
        encoding="utf-8",
    )
    return secrets_dir


class GetFeedErrorSummaryTest(unittest.TestCase):
    """Low-level API: get_feed_error_summary()."""

    @patch("walmart_ops.walmart.api_client.http_get")
    @patch("walmart_ops.walmart.api_client.build_marketplace_api_headers")
    def test_url_encodes_feed_id_with_at_sign(self, mock_headers, mock_get) -> None:
        """feedId containing @ is URL-encoded."""
        mock_headers.return_value = {"Authorization": "Basic x"}
        mock_get.return_value.status_code = 200
        mock_get.return_value.content = b'{}'
        mock_get.return_value.json.return_value = {}

        with tempfile.TemporaryDirectory() as tmp:
            _make_secrets(Path(tmp))
            get_feed_error_summary("feed@123", "test-store", "sandbox", tmp)

        call_args = mock_get.call_args
        url_used = call_args[0][0]
        self.assertNotIn("@", url_used)
        self.assertIn("feed%40123", url_used)
        self.assertIn("/v3/feeds/error/", url_used)
        self.assertIn("/items", url_used)

    @patch("walmart_ops.walmart.api_client.http_get")
    @patch("walmart_ops.walmart.api_client.build_marketplace_api_headers")
    def test_success_returns_json(self, mock_headers, mock_get) -> None:
        """Successful call returns parsed JSON."""
        mock_headers.return_value = {"Authorization": "Basic x"}
        mock_get.return_value.status_code = 200
        mock_get.return_value.content = b'{"errors": []}'
        mock_get.return_value.json.return_value = {"errors": []}

        with tempfile.TemporaryDirectory() as tmp:
            _make_secrets(Path(tmp))
            result = get_feed_error_summary("f1", "test-store", "sandbox", tmp)
        self.assertEqual(result, {"errors": []})

    @patch("walmart_ops.walmart.api_client.http_get")
    @patch("walmart_ops.walmart.api_client.build_marketplace_api_headers")
    def test_http_error_raises_feeds_api_error(self, mock_headers, mock_get) -> None:
        """HTTP 4xx/5xx raises FeedsApiError."""
        mock_headers.return_value = {"Authorization": "Basic x"}
        mock_get.return_value.status_code = 404
        mock_get.return_value.text = "Not Found"

        with tempfile.TemporaryDirectory() as tmp:
            _make_secrets(Path(tmp))
            with self.assertRaises(FeedsApiError):
                get_feed_error_summary("f1", "test-store", "sandbox", tmp)


class FeedMonitorErrorSummaryTest(unittest.TestCase):
    """Monitor auto-fetch: _fetch_feed_error_summary()."""

    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "test-store"
        _make_secrets(self.temp_dir, self.store_key)

    @patch("walmart_ops.core.feed_monitor.get_feed_error_summary")
    def test_error_status_auto_fetches_summary(self, mock_summary) -> None:
        """ERROR feed status triggers error summary fetch."""
        mock_summary.return_value = {"errors": [{"sku": "s1", "error": "bad"}]}

        state = {"feed_id": "f1", "status": "ERROR"}
        _fetch_feed_error_summary(state, "f1", self.store_key, "sandbox", str(self.temp_dir))

        self.assertEqual(state["feed_error_summary_status"], "ok")
        self.assertIn("feed_error_summary_response", state)
        self.assertIn("feed_error_summary_checked_at", state)

    @patch("walmart_ops.core.feed_monitor.get_feed_error_summary")
    def test_processed_also_fetches_summary(self, mock_summary) -> None:
        """PROCESSED feed status also triggers error summary fetch."""
        mock_summary.return_value = {"errors": []}

        state = {"feed_id": "f1", "status": "PROCESSED"}
        _fetch_feed_error_summary(state, "f1", self.store_key, "sandbox", str(self.temp_dir))

        self.assertEqual(state["feed_error_summary_status"], "ok")

    @patch("walmart_ops.core.feed_monitor.get_feed_error_summary")
    def test_api_failure_does_not_raise(self, mock_summary) -> None:
        """Error summary API failure does NOT raise — recorded as error."""
        mock_summary.side_effect = FeedsApiError("API timeout")

        state = {"feed_id": "f1", "status": "ERROR"}
        # Should not raise
        _fetch_feed_error_summary(state, "f1", self.store_key, "sandbox", str(self.temp_dir))

        self.assertEqual(state["feed_error_summary_status"], "error")
        self.assertIn("feed_error_summary_error", state)
        self.assertIn("feed_error_summary_checked_at", state)

    @patch("walmart_ops.core.feed_monitor.get_feed_error_summary")
    def test_empty_response_records_empty(self, mock_summary) -> None:
        """Empty error summary response records 'empty' status."""
        mock_summary.return_value = {}

        state = {"feed_id": "f1", "status": "PROCESSED"}
        _fetch_feed_error_summary(state, "f1", self.store_key, "sandbox", str(self.temp_dir))

        self.assertEqual(state["feed_error_summary_status"], "empty")

    @patch("walmart_ops.core.feed_monitor.get_feed_error_summary")
    def test_payload_total_results_zero_records_empty(self, mock_summary) -> None:
        """payload.totalResults=0 is an empty result, not meaningful content."""
        mock_summary.return_value = {
            "status": "OK",
            "errors": [],
            "payload": {"totalResults": 0, "offset": 0, "limit": 25, "results": []},
        }

        state = {"feed_id": "f1", "status": "ERROR"}
        _fetch_feed_error_summary(state, "f1", self.store_key, "sandbox", str(self.temp_dir))

        self.assertEqual(state["feed_error_summary_status"], "empty")


class CliFeedErrorsTest(unittest.TestCase):
    """CLI: publish feed-errors."""

    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "test-store"
        _make_secrets(self.temp_dir, self.store_key)

    def test_missing_both_product_key_and_feed_id_exits_2(self) -> None:
        """Neither --product-key nor --feed-id → exit 2."""
        from click.testing import CliRunner
        from walmart_ops.cli.main import cli

        runner = CliRunner()
        result = runner.invoke(cli, [
            "publish", "feed-errors",
            "--store-key", self.store_key,
        ])
        self.assertEqual(result.exit_code, 2)
        self.assertIn("exactly one", result.output)

    def test_both_product_key_and_feed_id_exits_2(self) -> None:
        """Both --product-key and --feed-id → exit 2."""
        from click.testing import CliRunner
        from walmart_ops.cli.main import cli

        runner = CliRunner()
        result = runner.invoke(cli, [
            "publish", "feed-errors",
            "--store-key", self.store_key,
            "--product-key", "p1",
            "--feed-id", "f1",
        ])
        self.assertEqual(result.exit_code, 2)
        self.assertIn("exactly one", result.output)

    @patch("walmart_ops.cli.main.get_feed_error_summary")
    def test_feed_id_direct_query(self, mock_summary) -> None:
        """--feed-id queries directly and prints raw JSON."""
        mock_summary.return_value = {"errors": [{"sku": "s1"}]}

        from click.testing import CliRunner
        from walmart_ops.cli.main import cli

        runner = CliRunner()
        result = runner.invoke(cli, [
            "publish", "feed-errors",
            "--store-key", self.store_key,
            "--feed-id", "f1@test",
        ])
        self.assertEqual(result.exit_code, 0)
        # Output is the raw JSON dump of the mock response
        self.assertIn("errors", result.output)

    @patch("walmart_ops.cli.main.get_feed_error_summary")
    def test_product_key_queries_state_and_writes_back(self, mock_summary) -> None:
        """--product-key reads feed_id from state and writes back result."""
        _write_feed_state(self.temp_dir, self.store_key, "sandbox", "prod-1", "feed-abc")
        mock_summary.return_value = {"errors": [{"sku": "s1"}]}

        from click.testing import CliRunner
        from walmart_ops.cli.main import cli

        runner = CliRunner()
        result = runner.invoke(cli, [
            "--workspace-dir", str(self.temp_dir),
            "publish", "feed-errors",
            "--store-key", self.store_key,
            "--environment", "sandbox",
            "--product-key", "prod-1",
        ])
        self.assertEqual(result.exit_code, 0)

        # Verify state was updated
        state_path = (
            self.temp_dir / "state" / self.store_key / "feeds" / "sandbox" / "prod-1.json"
        )
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertIn("feed_error_summary_response", state)
        self.assertEqual(state["feed_error_summary_status"], "ok")
