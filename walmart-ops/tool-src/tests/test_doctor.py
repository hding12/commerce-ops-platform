from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.core.doctor import doctor


class DoctorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-doctor-test"
        self.environment = "sandbox"

        # Set up secrets dir with new contract
        self.secrets_dir = self.temp_dir / "secrets" / self.store_key
        self.secrets_dir.mkdir(parents=True)
        self.app_secret = {
            "client_id": "test-cid",
            "client_secret": "test-csecret",
            "market": "cl",
            "environment": "sandbox",
        }
        (self.secrets_dir / "walmart-app.json").write_text(
            json.dumps(self.app_secret, ensure_ascii=False),
            encoding="utf-8",
        )

        # Set up state dir with valid token cache
        self.state_dir = self.temp_dir / "state" / self.store_key
        self.state_dir.mkdir(parents=True)
        self.token_cache = {
            "access_token": "test-token",
            "token_type": "Bearer",
            "expires_at": int(time.time()) + 3600,
            "store_key": self.store_key,
            "environment": "sandbox",
        }
        (self.state_dir / "walmart-token.sandbox.json").write_text(
            json.dumps(self.token_cache, ensure_ascii=False),
            encoding="utf-8",
        )

    def test_doctor_all_green(self) -> None:
        result = doctor(self.store_key, self.environment, str(self.temp_dir))

        self.assertEqual(result["store_key"], self.store_key)
        self.assertEqual(result["environment"], self.environment)
        self.assertIn("checks", result)

        # Secrets check — new contract
        sec = result["checks"]["secrets"]
        self.assertTrue(sec["valid"])
        self.assertEqual(sec["market"], "cl")
        self.assertEqual(sec["environment"], "sandbox")
        self.assertEqual(sec["base_url"], "https://sandbox.walmartapis.com")
        # store_key and channel_type must NOT leak into doctor output
        self.assertNotIn("store_key", sec)
        self.assertNotIn("channel_type", sec)

        # Workspace check
        ws = result["checks"]["workspace"]
        self.assertIn("state_root", ws)
        self.assertIn("present_dirs", ws)

        # Token check
        tok = result["checks"]["token"]
        self.assertEqual(tok["status"], "ok")
        self.assertEqual(tok["environment"], self.environment)

        # Overall
        self.assertEqual(result["overall_status"], "ok")

    def test_doctor_missing_secrets(self) -> None:
        (self.secrets_dir / "walmart-app.json").unlink()

        result = doctor(self.store_key, self.environment, str(self.temp_dir))
        sec = result["checks"]["secrets"]
        self.assertFalse(sec["valid"])
        self.assertIn("File not found", sec["error"])
        self.assertEqual(result["overall_status"], "degraded")
        self.assertEqual(result["checks"]["api_connectivity"]["status"], "skipped")

    def test_doctor_missing_token_reports_needs_setup(self) -> None:
        (self.state_dir / "walmart-token.sandbox.json").unlink()

        result = doctor(self.store_key, self.environment, str(self.temp_dir))
        tok = result["checks"]["token"]
        self.assertEqual(tok["status"], "missing")

    def test_doctor_expired_token_triggers_refresh_attempt(self) -> None:
        expired = dict(self.token_cache)
        expired["expires_at"] = int(time.time()) - 100
        (self.state_dir / "walmart-token.sandbox.json").write_text(
            json.dumps(expired, ensure_ascii=False),
            encoding="utf-8",
        )

        result = doctor(self.store_key, self.environment, str(self.temp_dir))
        tok = result["checks"]["token"]
        self.assertEqual(tok["status"], "expired")


if __name__ == "__main__":
    unittest.main()
