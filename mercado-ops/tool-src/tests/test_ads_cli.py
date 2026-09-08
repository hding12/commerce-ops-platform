from __future__ import annotations

import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

from mercado_ops.cli.main import build_parser

# schema-v2 status contract (mirrors mercado_ops.core.ads_snapshot).
SCHEMA_VERSION = 2
STATUS_SUCCESS = "SUCCESS"
STATUS_PARTIAL_SUCCESS = "PARTIAL_SUCCESS"
STATUS_FAILED = "FAILED"


def _doc(status: str, **extra) -> dict:
    doc = {
        "schema_version": SCHEMA_VERSION,
        "collector_version": "2.0.0",
        "status": status,
        "snapshot_metadata": {},
        "collector_errors": [],
    }
    doc.update(extra)
    return doc


class AdsCliTests(unittest.TestCase):
    def invoke(self, result):
        parser = build_parser()
        args = parser.parse_args(["ads", "snapshot", "--store-key", "shop-mlc", "--workspace-dir", "/tmp/ws"])
        output = StringIO()
        with patch("mercado_ops.cli.main.build_ads_snapshot", return_value=result), redirect_stdout(output):
            code = args.func(args)
        return code, output.getvalue()

    def test_success_prints_one_schema_v2_json_document(self):
        code, output = self.invoke(_doc(STATUS_SUCCESS))
        self.assertEqual(code, 0)
        # json.loads over the whole stdout proves exactly one JSON document
        # (trailing or extra non-whitespace content would raise).
        doc = json.loads(output)
        self.assertEqual(doc["schema_version"], 2)
        self.assertEqual(doc["status"], STATUS_SUCCESS)

    def test_partial_and_failed_exit_codes(self):
        self.assertEqual(self.invoke(_doc(STATUS_PARTIAL_SUCCESS))[0], 2)
        self.assertEqual(self.invoke(_doc(STATUS_FAILED))[0], 1)

    def test_exception_is_json_schema_v2_failed_output(self):
        parser = build_parser()
        args = parser.parse_args(["ads", "snapshot", "--store-key", "shop-mlc"])
        output = StringIO()
        with patch("mercado_ops.cli.main.build_ads_snapshot", side_effect=RuntimeError("boom")), redirect_stdout(output):
            code = args.func(args)
        self.assertEqual(code, 1)
        doc = json.loads(output.getvalue())
        self.assertEqual(doc["schema_version"], 2)
        self.assertEqual(doc["status"], STATUS_FAILED)
        self.assertNotIn("product_ads", doc)
        self.assertNotIn("products", doc)
        self.assertNotIn("metrics_summary", doc)

    def test_exception_message_is_redacted(self):
        parser = build_parser()
        args = parser.parse_args(["ads", "snapshot", "--store-key", "shop-mlc"])
        output = StringIO()
        with patch("mercado_ops.cli.main.build_ads_snapshot", side_effect=RuntimeError("Bearer secret-token")), redirect_stdout(output):
            args.func(args)
        self.assertNotIn("secret-token", output.getvalue())
        self.assertIn("[redacted]", output.getvalue())

    def test_invalid_date_format_is_argparse_error_without_stdout(self):
        parser = build_parser()
        output, error = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            with self.assertRaises(SystemExit) as raised:
                parser.parse_args(["ads", "snapshot", "--store-key", "shop-mlc", "--date-from", "2026/08/26", "--date-to", "2026-08-26"])
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("YYYY-MM-DD", error.getvalue())

    def test_date_range_errors_are_subparser_errors_without_stdout(self):
        for extra in (("--date-from", "2026-08-26"), ("--date-from", "2026-08-27", "--date-to", "2026-08-26")):
            parser = build_parser()
            args = parser.parse_args(["ads", "snapshot", "--store-key", "shop-mlc", *extra])
            output, error = StringIO(), StringIO()
            with redirect_stdout(output), redirect_stderr(error):
                with self.assertRaises(SystemExit) as raised:
                    args.func(args)
            self.assertEqual(raised.exception.code, 2)
            self.assertEqual(output.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
