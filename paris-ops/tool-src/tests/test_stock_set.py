"""Tests for stock set: error rendering, retry strategy, output format."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from paris_ops.clients.http import ApiResult


class TestStockSetErrorRendering(unittest.TestCase):
    """Stock set error rendering: per-SKU errors even when HTTP 400."""

    @patch("paris_ops.commands.stock.PublicApiClient")
    def test_per_sku_errors_on_http_400(self, mock_client_cls):
        """HTTP 400 with per-SKU message shows SKU errors, not generic HTTP error."""
        from paris_ops.commands.stock import run_stock_set
        from io import StringIO

        mock_client = mock_client_cls.return_value
        mock_client.authenticate.return_value = ApiResult(
            success=True, status_code=200, data={"jwtPayload": {"seller_id": "123"}}
        )
        mock_client.set_stock.return_value = ApiResult(
            success=False, status_code=400,
            data={"message": {"MKSO15VEFW-1": ["Sku not found"]}},
            error="HTTP 400",
        )

        class FakeArgs:
            store = "mingzhao"
            format = "json"
            skus = ["MKSO15VEFW-1=10"]
            apply = True
            save = False
            save_raw_dir = None

        with patch("sys.stdout", new_callable=StringIO) as mock_out, \
             patch("sys.stderr", new_callable=StringIO):
            code = run_stock_set(FakeArgs())

        self.assertEqual(code, 1)
        output = mock_out.getvalue()
        # Must show per-SKU error clearly
        self.assertIn("Sku not found", output)

    @patch("paris_ops.commands.stock.PublicApiClient")
    @patch("time.sleep")
    def test_sku_not_found_retries_and_succeeds(self, mock_sleep, mock_client_cls):
        """First attempt Sku not found, second succeeds."""
        from paris_ops.commands.stock import run_stock_set
        from io import StringIO

        mock_client = mock_client_cls.return_value
        mock_client.authenticate.return_value = ApiResult(
            success=True, status_code=200, data={"jwtPayload": {"seller_id": "123"}}
        )

        # First call fails with Sku not found, second succeeds
        mock_client.set_stock.side_effect = [
            ApiResult(
                success=False, status_code=400,
                data={"message": {"SKU-1": ["Sku not found"]}},
                error="HTTP 400",
            ),
            ApiResult(
                success=True, status_code=200,
                data={"skusUpdated": [{"sku": "SKU-1", "quantity": 10}]},
            ),
        ]

        class FakeArgs:
            store = "mingzhao"
            format = "json"
            skus = ["SKU-1=10"]
            apply = True
            save = False
            save_raw_dir = None

        with patch("sys.stdout", new_callable=StringIO) as mock_out, \
             patch("sys.stderr", new_callable=StringIO):
            code = run_stock_set(FakeArgs())

        self.assertEqual(code, 0)
        import json as _json
        parsed = _json.loads(mock_out.getvalue())
        self.assertEqual(parsed["attempt_count"], 2)
        self.assertTrue(parsed["success"])
        self.assertEqual(len(parsed["skus"]), 1)
        self.assertEqual(parsed["skus"][0]["sku"], "SKU-1")
        self.assertEqual(mock_client.set_stock.call_count, 2)

    @patch("paris_ops.commands.stock.PublicApiClient")
    def test_non_retryable_400_not_retried(self, mock_client_cls):
        """Non-Sku-not-found 400 error does NOT trigger retry."""
        from paris_ops.commands.stock import run_stock_set
        from io import StringIO

        mock_client = mock_client_cls.return_value
        mock_client.authenticate.return_value = ApiResult(
            success=True, status_code=200, data={"jwtPayload": {"seller_id": "123"}}
        )
        mock_client.set_stock.return_value = ApiResult(
            success=False, status_code=400,
            data={"message": {"SKU-1": ["Invalid quantity"]}},
            error="Invalid quantity",
        )

        class FakeArgs:
            store = "mingzhao"
            format = "json"
            skus = ["SKU-1=10"]
            apply = True
            save = False
            save_raw_dir = None

        with patch("sys.stdout", new_callable=StringIO), \
             patch("sys.stderr", new_callable=StringIO):
            code = run_stock_set(FakeArgs())

        self.assertEqual(code, 1)
        # Should only be 1 attempt (no retry for non-Sku-not-found)
        self.assertEqual(mock_client.set_stock.call_count, 1)


class TestStockSetRetryBehavior(unittest.TestCase):
    """Strict retry and output tests."""

    @patch("paris_ops.commands.stock.PublicApiClient")
    @patch("time.sleep")
    def test_max_3_external_retries_no_internal(self, mock_sleep, mock_client_cls):
        """Stock set calls set_stock exactly 3 times when all fail (no internal retry)."""
        from paris_ops.commands.stock import run_stock_set
        from io import StringIO

        mock_client = mock_client_cls.return_value
        mock_client.authenticate.return_value = ApiResult(
            success=True, status_code=200, data={"jwtPayload": {"seller_id": "123"}}
        )
        mock_client.set_stock.return_value = ApiResult(
            success=False, status_code=400,
            data={"message": {"SKU-1": ["Sku not found"]}},
            error="Sku not found",
        )

        class FakeArgs:
            store = "mingzhao"
            format = "json"
            skus = ["SKU-1=10"]
            apply = True
            save = False
            save_raw_dir = None

        with patch("sys.stdout", new_callable=StringIO), \
             patch("sys.stderr", new_callable=StringIO):
            run_stock_set(FakeArgs())

        # Exactly 3 calls (stock.py retry loop) — no internal retries
        self.assertEqual(mock_client.set_stock.call_count, 3)

    @patch("paris_ops.commands.stock.PublicApiClient")
    @patch("time.sleep")
    def test_json_output_is_valid_json(self, mock_sleep, mock_client_cls):
        """--format json produces parseable JSON, not a stringified object."""
        import json as _json
        from paris_ops.commands.stock import run_stock_set
        from io import StringIO

        mock_client = mock_client_cls.return_value
        mock_client.authenticate.return_value = ApiResult(
            success=True, status_code=200, data={"jwtPayload": {"seller_id": "123"}}
        )
        mock_client.set_stock.return_value = ApiResult(
            success=True, status_code=200,
            data={"skusUpdated": [{"sku": "SKU-1", "quantity": 10}]},
        )

        class FakeArgs:
            store = "mingzhao"
            format = "json"
            skus = ["SKU-1=10"]
            apply = True
            save = False
            save_raw_dir = None

        with patch("sys.stdout", new_callable=StringIO) as mock_out, \
             patch("sys.stderr", new_callable=StringIO):
            code = run_stock_set(FakeArgs())

        self.assertEqual(code, 0)
        raw = mock_out.getvalue().strip()
        parsed = _json.loads(raw)  # must not raise
        self.assertIsInstance(parsed, dict)
        self.assertIn("success", parsed)
        self.assertIn("skus", parsed)
        self.assertIn("attempt_count", parsed)
        self.assertEqual(parsed["dry_run"], False)

    @patch("paris_ops.commands.stock.PublicApiClient")
    @patch("time.sleep")
    def test_json_error_output_is_valid_json(self, mock_sleep, mock_client_cls):
        """Failed stock set with JSON format produces parseable JSON dict."""
        import json as _json
        from paris_ops.commands.stock import run_stock_set
        from io import StringIO

        mock_client = mock_client_cls.return_value
        mock_client.authenticate.return_value = ApiResult(
            success=True, status_code=200, data={"jwtPayload": {"seller_id": "123"}}
        )
        mock_client.set_stock.return_value = ApiResult(
            success=False, status_code=400,
            data={"message": {"SKU-1": ["Invalid quantity"]}},
            error="Invalid quantity",
        )

        class FakeArgs:
            store = "mingzhao"
            format = "json"
            skus = ["SKU-1=10"]
            apply = True
            save = False
            save_raw_dir = None

        with patch("sys.stdout", new_callable=StringIO) as mock_out, \
             patch("sys.stderr", new_callable=StringIO):
            code = run_stock_set(FakeArgs())

        self.assertEqual(code, 1)
        raw = mock_out.getvalue().strip()
        # Must be parseable JSON
        parsed = _json.loads(raw)
        self.assertIsInstance(parsed, dict)
        self.assertIn("errors", parsed)
        self.assertIn("skus", parsed)

    @patch("paris_ops.commands.stock.PublicApiClient")
    @patch("time.sleep")
    def test_save_records_multiple_attempts(self, mock_sleep, mock_client_cls):
        """--save with retries captures all attempts."""
        from paris_ops.commands.stock import run_stock_set
        from io import StringIO
        from paris_ops.commands.stock import write_state_json

        mock_client = mock_client_cls.return_value
        mock_client.authenticate.return_value = ApiResult(
            success=True, status_code=200, data={"jwtPayload": {"seller_id": "123"}}
        )
        mock_client.set_stock.side_effect = [
            ApiResult(success=False, status_code=400,
                      data={"message": {"SKU-1": ["Sku not found"]}},
                      error="HTTP 400"),
            ApiResult(success=True, status_code=200,
                      data={"skusUpdated": [{"sku": "SKU-1", "quantity": 10}]}),
        ]

        class FakeArgs:
            store = "mingzhao"
            format = "json"
            skus = ["SKU-1=10"]
            apply = True
            save = True
            save_raw_dir = None

        with patch("paris_ops.commands.stock.write_state_json") as mock_write, \
             patch("sys.stdout", new_callable=StringIO), \
             patch("sys.stderr", new_callable=StringIO):
            code = run_stock_set(FakeArgs())

        self.assertEqual(code, 0)
        # write_state_json called once
        mock_write.assert_called_once()
        call_args = mock_write.call_args
        payload = call_args[0][1]  # second positional arg = data
        # write_state_json is called with (store, data_dict, "stock", "updates", filename=...)
        # data_dict is call_args[0][1]
        data_dict = call_args[0][1]
        self.assertIn("attempts", data_dict)
        self.assertEqual(len(data_dict["attempts"]), 2)
        self.assertEqual(data_dict["attempts"][0]["attempt"], 1)
        self.assertEqual(data_dict["attempts"][1]["attempt"], 2)


if __name__ == "__main__":
    unittest.main()
