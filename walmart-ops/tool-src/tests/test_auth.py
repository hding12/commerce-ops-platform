from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from walmart_ops.runtime.store_state import write_json
from walmart_ops.walmart.auth import (
    AuthError,
    _cached_or_fresh_token,
    _now_epoch,
    _write_token_cache,
    _WALMART_BASE_URLS,
    build_global_marketplace_api_headers,
    build_marketplace_api_headers,
    build_token_request_headers,
    derive_base_url,
    get_token,
    load_app_secret,
    request_token,
    token_health,
)
from walmart_ops.walmart.http_transport import TransportError


class DeriveBaseUrlTest(unittest.TestCase):
    def test_production_url(self) -> None:
        self.assertEqual(derive_base_url("production"), "https://marketplace.walmartapis.com")

    def test_sandbox_url(self) -> None:
        self.assertEqual(derive_base_url("sandbox"), "https://sandbox.walmartapis.com")

    def test_unknown_environment(self) -> None:
        with self.assertRaises(AuthError):
            derive_base_url("staging")


class AuthTokenTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "walmart-test-auth"
        self.environment = "sandbox"

        # Set up secrets dir with new contract
        self.secrets_dir = self.temp_dir / "secrets" / self.store_key
        self.secrets_dir.mkdir(parents=True)
        self.app_secret = {
            "client_id": "test-client-id",
            "client_secret": "test-client-secret",
            "market": "cl",
            "environment": "sandbox",
        }
        (self.secrets_dir / "walmart-app.json").write_text(
            json.dumps(self.app_secret, ensure_ascii=False),
            encoding="utf-8",
        )

    # ── build_token_request_headers ────────────────────────────────────

    def test_basic_auth_header_encoding(self) -> None:
        headers = build_token_request_headers("user", "pass")
        auth = headers["Authorization"]
        self.assertTrue(auth.startswith("Basic "))
        import base64
        token = auth[6:]
        decoded = base64.b64decode(token).decode("utf-8")
        self.assertEqual(decoded, "user:pass")
        # Content-Type is owned by http_post_form(), not the header builder
        self.assertNotIn("Content-Type", headers)

    # ── load_app_secret ─────────────────────────────────────────────────

    def test_load_app_secret_success(self) -> None:
        data = load_app_secret(self.store_key, environment=None, workspace_dir=str(self.temp_dir))
        self.assertEqual(data["client_id"], "test-client-id")
        self.assertEqual(data["market"], "cl")
        self.assertEqual(data["environment"], "sandbox")

    def test_load_app_secret_with_environment_match(self) -> None:
        """CLI --environment must match secret file's environment."""
        data = load_app_secret(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertEqual(data["environment"], "sandbox")

    def test_load_app_secret_environment_mismatch(self) -> None:
        with self.assertRaises(AuthError) as ctx:
            load_app_secret(self.store_key, environment="production", workspace_dir=str(self.temp_dir))
        self.assertIn("does not match", str(ctx.exception))

    def test_load_app_secret_missing(self) -> None:
        with self.assertRaises(FileNotFoundError):
            load_app_secret("nonexistent", workspace_dir=str(self.temp_dir))

    def test_load_app_secret_missing_fields(self) -> None:
        bad_secret = {"client_id": "x"}
        (self.secrets_dir / "walmart-app.json").write_text(
            json.dumps(bad_secret), encoding="utf-8"
        )
        with self.assertRaises(AuthError) as ctx:
            load_app_secret(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertIn("missing required fields", str(ctx.exception))

    def test_load_app_secret_env_specific_file(self) -> None:
        """Loads env-specific secret file when it exists."""
        env_secret = dict(self.app_secret)
        env_secret["client_id"] = "env-specific-id"
        (self.secrets_dir / "walmart-app.sandbox.json").write_text(
            json.dumps(env_secret), encoding="utf-8"
        )
        data = load_app_secret(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertEqual(data["client_id"], "env-specific-id")

    # ── request_token (mocked) ──────────────────────────────────────────

    @patch("walmart_ops.walmart.auth.http_post_form")
    def test_request_token_success(self, mock_post) -> None:
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {
            "access_token": "test-access-token-12345",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
        mock_post.return_value.content = b'{"access_token":"test-access-token-12345"}'

        result = request_token(
            client_id="cid",
            client_secret="csecret",
            base_url="https://marketplace.walmartapis.com",
        )
        self.assertEqual(result["access_token"], "test-access-token-12345")
        self.assertEqual(result["token_type"], "Bearer")

        # Verify headers
        call_kwargs = mock_post.call_args[1]
        self.assertIn("Authorization", call_kwargs["headers"])
        self.assertIn("WM_SVC.NAME", call_kwargs["headers"])
        self.assertIn("WM_MARKET", call_kwargs["headers"])
        self.assertIn("WM_QOS.CORRELATION_ID", call_kwargs["headers"])
        self.assertEqual(call_kwargs["headers"]["WM_MARKET"], "cl")
        self.assertEqual(call_kwargs["data"]["grant_type"], "client_credentials")

    @patch("walmart_ops.walmart.auth.http_post_form")
    def test_request_token_http_error(self, mock_post) -> None:
        mock_post.return_value.status_code = 401
        mock_post.return_value.text = "Unauthorized"

        with self.assertRaises(AuthError) as ctx:
            request_token("cid", "csecret", "https://marketplace.walmartapis.com")
        self.assertIn("401", str(ctx.exception))

    @patch("walmart_ops.walmart.auth.http_post_form")
    def test_request_token_missing_access_token(self, mock_post) -> None:
        mock_post.return_value.status_code = 200
        mock_post.return_value.content = b'{"token_type": "Bearer"}'
        mock_post.return_value.json.return_value = {"token_type": "Bearer"}

        with self.assertRaises(AuthError) as ctx:
            request_token("cid", "csecret", "https://marketplace.walmartapis.com")
        self.assertIn("missing access_token", str(ctx.exception))

    @patch("walmart_ops.walmart.auth.http_post_form")
    def test_request_token_network_error(self, mock_post) -> None:
        mock_post.side_effect = TransportError("POST https://.../v3/token failed: DNS failure")

        with self.assertRaises(AuthError) as ctx:
            request_token("cid", "csecret", "https://marketplace.walmartapis.com")
        self.assertIn("DNS failure", str(ctx.exception))

    # ── _cached_or_fresh_token ──────────────────────────────────────────

    def test_cached_token_valid(self) -> None:
        state_dir = self.temp_dir / "state" / self.store_key
        state_dir.mkdir(parents=True)
        cache = {
            "access_token": "tok-valid",
            "token_type": "Bearer",
            "expires_at": _now_epoch() + 3600,
            "store_key": self.store_key,
        }
        write_json(state_dir / "walmart-token.sandbox.json", cache)

        result = _cached_or_fresh_token(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertIsNotNone(result)
        self.assertEqual(result["access_token"], "tok-valid")

    def test_cached_token_expired(self) -> None:
        state_dir = self.temp_dir / "state" / self.store_key
        state_dir.mkdir(parents=True)
        cache = {
            "access_token": "tok-expired",
            "token_type": "Bearer",
            "expires_at": _now_epoch() - 10,
            "store_key": self.store_key,
        }
        write_json(state_dir / "walmart-token.sandbox.json", cache)

        result = _cached_or_fresh_token(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertIsNone(result)

    def test_cached_token_missing(self) -> None:
        result = _cached_or_fresh_token(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertIsNone(result)

    def test_prod_sandbox_token_isolation(self) -> None:
        """Prod and sandbox tokens must not collide."""
        state_dir = self.temp_dir / "state" / self.store_key
        state_dir.mkdir(parents=True)
        write_json(
            state_dir / "walmart-token.production.json",
            {"access_token": "prod-tok", "token_type": "Bearer", "expires_at": _now_epoch() + 3600, "store_key": self.store_key},
        )
        write_json(
            state_dir / "walmart-token.sandbox.json",
            {"access_token": "sandbox-tok", "token_type": "Bearer", "expires_at": _now_epoch() + 3600, "store_key": self.store_key},
        )

        prod = _cached_or_fresh_token(self.store_key, environment="production", workspace_dir=str(self.temp_dir))
        sandbox = _cached_or_fresh_token(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertEqual(prod["access_token"], "prod-tok")
        self.assertEqual(sandbox["access_token"], "sandbox-tok")

    @patch("walmart_ops.walmart.auth.get_token")
    def test_build_global_marketplace_api_headers_includes_global_version(self, mock_token) -> None:
        """Global business headers add WM_GLOBAL_VERSION=3.1."""
        mock_token.return_value = {
            "access_token": "test-access-token-12345",
            "token_type": "Bearer",
            "expires_at": 9999999999,
            "store_key": self.store_key,
        }

        headers = build_global_marketplace_api_headers(
            self.store_key, "sandbox", str(self.temp_dir)
        )

        self.assertEqual(headers["WM_GLOBAL_VERSION"], "3.1")
        self.assertEqual(headers["WM_MARKET"], "cl")
        self.assertIn("WM_SEC.ACCESS_TOKEN", headers)
        self.assertIn("Authorization", headers)

    # ── _write_token_cache ──────────────────────────────────────────────

    def test_write_token_cache_enriches_metadata(self) -> None:
        raw = {"access_token": "tok-fresh", "token_type": "Bearer", "expires_in": 1800}
        env = "sandbox"
        enriched = _write_token_cache(self.store_key, raw, environment=env, workspace_dir=str(self.temp_dir))
        self.assertEqual(enriched["access_token"], "tok-fresh")
        self.assertEqual(enriched["store_key"], self.store_key)
        self.assertEqual(enriched["environment"], env)
        self.assertIn("expires_at", enriched)
        self.assertIn("refreshed_at", enriched)
        self.assertAlmostEqual(enriched["expires_at"], _now_epoch() + 1800, delta=2)

        cache_path = self.temp_dir / "state" / self.store_key / "walmart-token.sandbox.json"
        self.assertTrue(cache_path.exists())

    # ── get_token ───────────────────────────────────────────────────────

    @patch("walmart_ops.walmart.auth.http_post_form")
    def test_get_token_fetches_fresh(self, mock_post) -> None:
        mock_post.return_value.status_code = 200
        mock_post.return_value.json.return_value = {
            "access_token": "fresh-token-999",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
        mock_post.return_value.content = b'{"access_token":"fresh-token-999"}'

        token = get_token(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir), force_refresh=True)
        self.assertEqual(token["access_token"], "fresh-token-999")
        self.assertEqual(token["store_key"], self.store_key)
        self.assertEqual(token["environment"], "sandbox")

    @patch("walmart_ops.walmart.auth.http_post_form")
    def test_get_token_uses_cache_when_valid(self, mock_post) -> None:
        state_dir = self.temp_dir / "state" / self.store_key
        state_dir.mkdir(parents=True)
        cache = {
            "access_token": "cached-token",
            "token_type": "Bearer",
            "expires_at": _now_epoch() + 7200,
            "store_key": self.store_key,
        }
        write_json(state_dir / "walmart-token.sandbox.json", cache)

        token = get_token(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir), force_refresh=False)
        self.assertEqual(token["access_token"], "cached-token")
        mock_post.assert_not_called()

    # ── token_health ────────────────────────────────────────────────────

    def test_token_health_missing(self) -> None:
        health = token_health(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertEqual(health["status"], "missing")
        self.assertEqual(health["environment"], "sandbox")

    def test_token_health_ok(self) -> None:
        state_dir = self.temp_dir / "state" / self.store_key
        state_dir.mkdir(parents=True)
        cache = {
            "access_token": "tok",
            "token_type": "Bearer",
            "expires_at": _now_epoch() + 600,
            "store_key": self.store_key,
            "environment": "sandbox",
        }
        write_json(state_dir / "walmart-token.sandbox.json", cache)

        health = token_health(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertEqual(health["status"], "ok")
        self.assertIn("remaining_seconds", health["details"])

    def test_token_health_expired(self) -> None:
        state_dir = self.temp_dir / "state" / self.store_key
        state_dir.mkdir(parents=True)
        cache = {
            "access_token": "tok",
            "token_type": "Bearer",
            "expires_at": _now_epoch() - 100,
            "store_key": self.store_key,
        }
        write_json(state_dir / "walmart-token.sandbox.json", cache)

        health = token_health(self.store_key, environment="sandbox", workspace_dir=str(self.temp_dir))
        self.assertEqual(health["status"], "expired")

    # ── build_marketplace_api_headers ──────────────────────────────────

    @patch("walmart_ops.walmart.auth.get_token")
    def test_marketplace_headers_include_channel_type(self, mock_get_token) -> None:
        """build_marketplace_api_headers() includes WM_CONSUMER.CHANNEL.TYPE = 'SWA'."""
        mock_get_token.return_value = {
            "access_token": "test-token",
            "token_type": "Bearer",
            "expires_at": 9999999999,
        }

        headers = build_marketplace_api_headers(
            self.store_key, self.environment, str(self.temp_dir)
        )

        self.assertEqual(headers["WM_CONSUMER.CHANNEL.TYPE"], "SWA")
        self.assertIn("Authorization", headers)
        self.assertIn("WM_SEC.ACCESS_TOKEN", headers)
        self.assertIn("WM_MARKET", headers)
        self.assertIn("WM_QOS.CORRELATION_ID", headers)
        self.assertIn("WM_SVC.NAME", headers)
        self.assertEqual(headers["WM_MARKET"], "cl")


if __name__ == "__main__":
    unittest.main()
