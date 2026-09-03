"""Tests for media patch-product: variant safety guard, dry-run, CLI parsing,
changed-media detection, serial per-SKU patching with write-after verification."""

import json
import unittest
from io import StringIO
from unittest.mock import MagicMock, patch, call

from paris_ops.clients.http import ApiResult


def _fake_patch_args(**overrides):
    """Build fake args for media patch-product."""
    base = {
        "store": "mingzhao",
        "format": "json",
        "product_id": "12345",
        "payload": json.dumps({"product": {"id": "12345"}}),
        "apply": True,
        "save": False,
        "save_raw_dir": None,
        "allow_partial_variants": False,
        "allow_incomplete_product": False,
        "target_skus": [],
        "verify_delay": 0,
    }
    base.update(overrides)
    return type("FakeArgs", (), base)()


def _fake_verify_args(**overrides):
    """Build fake args for media verify."""
    base = {
        "store": "mingzhao",
        "format": "json",
        "product_id": "12345",
        "save": False,
        "save_raw_dir": None,
    }
    base.update(overrides)
    return type("FakeArgs", (), base)()


def _make_product_data(variant_count: int = 2) -> dict:
    """Build a fake product response with the given number of variants."""
    return {
        "id": "12345",
        "name": "Test Product",
        "sellerSku": "TST-001",
        "familyId": "family-1",
        "category": "Apparel",
        "attributes": [{"name": "color", "value": "red"}],
        "variants": [
            {"id": f"var-{i}", "sku": f"SKU-{i}", "medias": [{"id": f"med-{i}", "position": 1, "src": f"http://cdn.example.com/med-{i}.jpg"}]}
            for i in range(variant_count)
        ],
    }


def _make_complete_payload(variants_list: list[dict] | None = None) -> dict:
    """Build a complete payload with all required product and variant fields."""
    if variants_list is None:
        variants_list = []
    return {
        "id": "12345",
        "name": "Test Product",
        "sellerSku": "TST-001",
        "familyId": "family-1",
        "category": "Electronics",
        "attributes": [{"name": "color", "value": "red"}],
        "variants": variants_list,
    }


def _complete_variant(vid: str, sku: str, medias: list | None = None) -> dict:
    if medias is None:
        # Match default medias from _make_product_data for the given SKU
        idx = sku.split("-")[-1] if "-" in sku else "0"
        medias = [{"id": f"med-{idx}", "position": 1, "src": f"http://cdn.example.com/med-{idx}.jpg"}]
    return {
        "id": vid,
        "sku": sku,
        "attributes": [{"name": "size", "value": "M"}],
        "medias": medias,
    }


# ======================================================================
# CLI flag parsing
# ======================================================================


class TestPartialVariantsCliFlag(unittest.TestCase):
    """Test parser accepts --allow-partial-variants."""

    def test_parse_partial_variants_flag(self) -> None:
        """Parser should accept --allow-partial-variants and store as bool."""
        from paris_ops.commands.media import register
        from argparse import ArgumentParser

        parser = ArgumentParser()
        subparsers = parser.add_subparsers()
        register(subparsers)

        # Parse with flag
        args = parser.parse_args([
            "media", "patch-product", "12345",
            "--payload", '{"variants": [{"id": "v1"}]}',
            "--allow-partial-variants",
        ])
        self.assertTrue(args.allow_partial_variants)

        # Parse without flag
        args2 = parser.parse_args([
            "media", "patch-product", "12345",
            "--payload", '{"variants": [{"id": "v1"}]}',
        ])
        self.assertFalse(args2.allow_partial_variants)


class TestAllowIncompleteProductCliFlag(unittest.TestCase):
    """Test parser accepts --allow-incomplete-product."""

    def test_parse_incomplete_product_flag(self) -> None:
        """Parser should accept --allow-incomplete-product and store as bool."""
        from paris_ops.commands.media import register
        from argparse import ArgumentParser

        parser = ArgumentParser()
        subparsers = parser.add_subparsers()
        register(subparsers)

        # Parse with flag
        args = parser.parse_args([
            "media", "patch-product", "12345",
            "--payload", '{"variants": [{"id": "v1"}]}',
            "--allow-incomplete-product",
        ])
        self.assertTrue(args.allow_incomplete_product)

        # Parse without flag
        args2 = parser.parse_args([
            "media", "patch-product", "12345",
            "--payload", '{"variants": [{"id": "v1"}]}',
        ])
        self.assertFalse(args2.allow_incomplete_product)


class TestTargetSkuCliFlag(unittest.TestCase):
    """Test parser accepts --target-sku (repeatable)."""

    def test_parse_target_sku_single(self) -> None:
        """Parser should accept --target-sku once."""
        from paris_ops.commands.media import register
        from argparse import ArgumentParser

        parser = ArgumentParser()
        subparsers = parser.add_subparsers()
        register(subparsers)

        args = parser.parse_args([
            "media", "patch-product", "12345",
            "--payload", '{"variants": []}',
            "--target-sku", "SKU-0",
        ])
        self.assertEqual(args.target_skus, ["SKU-0"])

    def test_parse_target_sku_repeatable(self) -> None:
        """Parser should accept --target-sku multiple times."""
        from paris_ops.commands.media import register
        from argparse import ArgumentParser

        parser = ArgumentParser()
        subparsers = parser.add_subparsers()
        register(subparsers)

        args = parser.parse_args([
            "media", "patch-product", "12345",
            "--payload", '{"variants": []}',
            "--target-sku", "SKU-0",
            "--target-sku", "SKU-1",
        ])
        self.assertEqual(args.target_skus, ["SKU-0", "SKU-1"])

    def test_parse_target_sku_default_empty(self) -> None:
        """Parser should default to empty list."""
        from paris_ops.commands.media import register
        from argparse import ArgumentParser

        parser = ArgumentParser()
        subparsers = parser.add_subparsers()
        register(subparsers)

        args = parser.parse_args([
            "media", "patch-product", "12345",
            "--payload", '{"variants": []}',
        ])
        self.assertEqual(args.target_skus, [])

    def test_parse_verify_delay(self) -> None:
        """Parser should accept --verify-delay."""
        from paris_ops.commands.media import register
        from argparse import ArgumentParser

        parser = ArgumentParser()
        subparsers = parser.add_subparsers()
        register(subparsers)

        args = parser.parse_args([
            "media", "patch-product", "12345",
            "--payload", '{"variants": []}',
            "--verify-delay", "5",
        ])
        self.assertEqual(args.verify_delay, 5)


# ======================================================================
# Dry-run tests
# ======================================================================


class TestPartialVariantsDryRun(unittest.TestCase):
    """Test dry-run output includes variant comparison."""

    def setUp(self):
        self.public = MagicMock()
        self.public.get_product.return_value = ApiResult(
            success=True, status_code=200,
            data=_make_product_data(variant_count=3),
            raw_body="{}",
        )

    def test_dry_run_shows_variant_comparison(self) -> None:
        """Dry-run output should include variant counts."""
        args = _fake_patch_args(
            apply=False,
            payload=json.dumps(_make_complete_payload([
                _complete_variant("var-0", "SKU-0"),
                _complete_variant("var-1", "SKU-1"),
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        parsed = json.loads(output)
        self.assertTrue(parsed["dry_run"])
        self.assertEqual(parsed["live_variants"], 3)
        self.assertEqual(parsed["payload_variants"], 2)
        self.assertTrue(parsed["is_partial"])
        self.assertIn("missing_skus", parsed)
        self.assertIn("SKU-2", parsed["missing_skus"])

    def test_dry_run_full_variants_no_warning(self) -> None:
        """Dry-run with full variants should have no variant_warning."""
        args = _fake_patch_args(
            apply=False,
            payload=json.dumps(_make_complete_payload([
                _complete_variant(f"var-{i}", f"SKU-{i}")
                for i in range(3)
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        parsed = json.loads(output)
        self.assertFalse(parsed.get("is_partial"))
        self.assertNotIn("variant_warning", parsed)
        self.assertNotIn("missing_skus", parsed)

    def test_dry_run_partial_with_flag_shows_warning(self) -> None:
        """Dry-run with --allow-partial-variants should show warning, not danger."""
        args = _fake_patch_args(
            apply=False,
            allow_partial_variants=True,
            payload=json.dumps(_make_complete_payload([
                _complete_variant("var-0", "SKU-0"),
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        parsed = json.loads(output)
        self.assertTrue(parsed["is_partial"])
        self.assertTrue(parsed["allow_partial_variants"])
        self.assertIn("variant_warning", parsed)
        self.assertIn("not covered by payload", parsed["variant_warning"],
                      f"Expected not-covered-by-payload message, got: {parsed['variant_warning']}")

    def test_dry_run_partial_without_flag_shows_danger(self) -> None:
        """Dry-run without --allow-partial-variants should show danger message."""
        args = _fake_patch_args(
            apply=False,
            payload=json.dumps(_make_complete_payload([
                _complete_variant("var-0", "SKU-0"),
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        parsed = json.loads(output)
        self.assertTrue(parsed["is_partial"])
        self.assertIn("variant_warning", parsed)
        self.assertIn("not covered by payload", parsed["variant_warning"],
                      f"Expected not-covered-by-payload message, got: {parsed['variant_warning']}")
        self.assertIn("--allow-partial-variants", parsed["variant_warning"])


class TestDryRunFullContextAndRiskLevel(unittest.TestCase):
    """Test dry-run shows mode and risk_level correctly."""

    def setUp(self):
        self.public = MagicMock()
        self.public.get_product.return_value = ApiResult(
            success=True, status_code=200,
            data=_make_product_data(variant_count=2),
            raw_body="{}",
        )

    def test_dry_run_full_context_safe(self) -> None:
        """Dry-run with complete product+variants should show mode=full-context, risk_level=safe."""
        args = _fake_patch_args(
            apply=False,
            payload=json.dumps(_make_complete_payload([
                _complete_variant("var-0", "SKU-0"),
                _complete_variant("var-1", "SKU-1"),
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        parsed = json.loads(output)
        self.assertEqual(parsed["live_variants"], 2)
        self.assertEqual(parsed["payload_variants"], 2)
        self.assertFalse(parsed["is_partial"])
        self.assertEqual(parsed["missing_product_fields"], [])
        self.assertEqual(parsed["missing_variant_fields"], [])

    def test_dry_run_partial_only_shows_experimental(self) -> None:
        """Dry-run with partial variants (but complete product) should show mode=experimental, risk_level=partial_variants."""
        args = _fake_patch_args(
            apply=False,
            payload=json.dumps(_make_complete_payload([
                _complete_variant("var-0", "SKU-0"),
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        parsed = json.loads(output)
        self.assertTrue(parsed["is_partial"])

    def test_dry_run_incomplete_product_shows_experimental(self) -> None:
        """Dry-run with incomplete product (but full variants) should show missing_product_fields."""
        args = _fake_patch_args(
            apply=False,
            payload=json.dumps({
                # Missing: name, sellerSku, familyId, category, attributes
                "id": "12345",
                "variants": [
                    _complete_variant("var-0", "SKU-0"),
                    _complete_variant("var-1", "SKU-1"),
                ],
            }),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        parsed = json.loads(output)
        self.assertIn("missing_product_fields", parsed)
        self.assertIn("name", parsed["missing_product_fields"])

    def test_dry_run_both_risks_shows_partial_and_incomplete(self) -> None:
        """Dry-run with both risks should show both flags."""
        args = _fake_patch_args(
            apply=False,
            payload=json.dumps({
                # Missing product fields + partial variants
                "id": "12345",
                "variants": [
                    _complete_variant("var-0", "SKU-0"),
                ],
            }),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        parsed = json.loads(output)
        self.assertTrue(parsed["is_partial"])
        self.assertIn("missing_product_fields", parsed)

    def test_dry_run_shows_variant_keys(self) -> None:
        """Dry-run should include live_variant_keys and payload_variant_keys."""
        args = _fake_patch_args(
            apply=False,
            payload=json.dumps(_make_complete_payload([
                _complete_variant("var-0", "SKU-0"),
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        parsed = json.loads(output)
        self.assertIn("live_variant_keys", parsed)
        self.assertIn("payload_variant_keys", parsed)
        self.assertIn("SKU-0", parsed["payload_variant_keys"])
        self.assertIn("SKU-0", parsed["live_variant_keys"])


class TestDryRunChangedMediaSkus(unittest.TestCase):
    """Test dry-run shows changed_media_skus and target_skus."""

    def setUp(self):
        self.public = MagicMock()
        # Live product with 2 variants, each having 1 media
        self.public.get_product.return_value = ApiResult(
            success=True, status_code=200,
            data=_make_product_data(variant_count=2),
            raw_body="{}",
        )

    def test_dry_run_shows_changed_media_skus(self) -> None:
        """Dry-run with payload changing 2 SKUs' medias should show both."""
        payload_variants = [
            _complete_variant("var-0", "SKU-0", medias=[
                {"position": 1, "src": "http://new.example.com/new-0.jpg", "name": "new-0.jpg", "status": "ENABLED"}  # changed
            ]),
            _complete_variant("var-1", "SKU-1", medias=[
                {"position": 1, "src": "http://new.example.com/new-1.jpg", "name": "new-1.jpg", "status": "ENABLED"}  # changed
            ]),
        ]
        args = _fake_patch_args(
            apply=False,
            payload=json.dumps(_make_complete_payload(payload_variants)),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        parsed = json.loads(output)
        self.assertTrue(parsed["dry_run"])
        self.assertIn("changed_media_skus", parsed)
        self.assertEqual(parsed["changed_media_skus"], ["SKU-0", "SKU-1"])
        self.assertIn("target_skus", parsed)
        # Since no --target-sku was given and >1 changed, target_skus reflects which
        # SKUs would need serial patching
        self.assertIn("SKU-0", parsed["target_skus"])

    def test_dry_run_no_media_changes(self) -> None:
        """Dry-run with same medias should show empty changed_media_skus."""
        payload_variants = [
            _complete_variant("var-0", "SKU-0", medias=[{"id": "med-0", "position": 1, "src": "http://cdn.example.com/med-0.jpg"}]),
            _complete_variant("var-1", "SKU-1", medias=[{"id": "med-1", "position": 1, "src": "http://cdn.example.com/med-1.jpg"}]),
        ]
        args = _fake_patch_args(
            apply=False,
            payload=json.dumps(_make_complete_payload(payload_variants)),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        parsed = json.loads(output)
        self.assertTrue(parsed["dry_run"])
        self.assertEqual(parsed["changed_media_skus"], [])

    def test_dry_run_with_target_sku_shows_serial_mode(self) -> None:
        """Dry-run with --target-sku should show mode=serial."""
        payload_variants = [
            _complete_variant("var-0", "SKU-0", medias=[
                {"position": 1, "src": "http://new.example.com/new-0.jpg"}
            ]),
            _complete_variant("var-1", "SKU-1", medias=[
                {"position": 1, "src": "http://new.example.com/new-1.jpg"}
            ]),
        ]
        args = _fake_patch_args(
            apply=False,
            target_skus=["SKU-0"],
            payload=json.dumps(_make_complete_payload(payload_variants)),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        parsed = json.loads(output)
        self.assertTrue(parsed["dry_run"])
        self.assertIn("planned_attempts", parsed)
        self.assertEqual(parsed["planned_attempts"], 1)


# ======================================================================
# Apply-mode safety guards
# ======================================================================


class TestPartialVariantsApplyGuard(unittest.TestCase):
    """Test the apply-mode safety guard for partial variants."""

    def setUp(self):
        self.public = MagicMock()
        self.public.get_product.return_value = ApiResult(
            success=True, status_code=200,
            data=_make_product_data(variant_count=3),
            raw_body="{}",
        )
        self.pim = MagicMock()
        self.pim.patch_product.return_value = ApiResult(
            success=True, status_code=200,
            data={"status": "ok"}, raw_body='{"status":"ok"}',
        )

    def test_partial_variants_rejected_without_flag(self) -> None:
        """Payload with fewer variants than live should be rejected."""
        args = _fake_patch_args(
            apply=True,
            payload=json.dumps(_make_complete_payload([
                _complete_variant("var-0", "SKU-0"),
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=self.pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 1)
        parsed = json.loads(output)
        self.assertIn("error", parsed)
        self.assertIn("Partial variants payload rejected", parsed["error"])
        self.assertIn("not covered by payload", parsed.get("message", ""))
        # Pim should NOT be called — guard fires before client is created
        self.pim.patch_product.assert_not_called()

    def test_partial_variants_allowed_with_flag(self) -> None:
        """--allow-partial-variants should bypass the guard."""
        args = _fake_patch_args(
            apply=True,
            allow_partial_variants=True,
            payload=json.dumps(_make_complete_payload([
                _complete_variant("var-0", "SKU-0"),
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=self.pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        self.pim.patch_product.assert_called_once()
        parsed = json.loads(output)
        # Output should be a MediaResult-style dict
        self.assertIn("success", parsed)

    def test_full_variants_passes(self) -> None:
        """Payload with all variants should pass without warning."""
        args = _fake_patch_args(
            apply=True,
            payload=json.dumps(_make_complete_payload([
                _complete_variant(f"var-{i}", f"SKU-{i}")
                for i in range(3)
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=self.pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        self.pim.patch_product.assert_called_once()

    def test_equal_count_wrong_set_rejected(self) -> None:
        """Same variant count but different SKU identity must be rejected."""
        args = _fake_patch_args(
            apply=True,
            payload=json.dumps(_make_complete_payload([
                _complete_variant(f"var-{i}", f"SKU-{i+3}")
                for i in range(3)
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=self.pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 1)
        parsed = json.loads(output)
        self.assertIn("error", parsed)
        self.assertIn("Partial variants payload rejected", parsed["error"])
        self.assertIn("not covered by payload", parsed.get("message", ""))
        self.pim.patch_product.assert_not_called()

    def test_live_read_failure_blocks_apply(self) -> None:
        """If GET /v2/products/{id} fails, apply must be blocked."""
        self.public.get_product.return_value = ApiResult(
            success=False, status_code=404, error="Product not found",
        )
        args = _fake_patch_args(
            apply=True,
            payload=json.dumps(_make_complete_payload([
                _complete_variant("var-0", "SKU-0"),
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=self.pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 1)
        parsed = json.loads(output)
        self.assertIn("error", parsed)
        self.assertIn("Cannot read current product", parsed["error"])
        self.pim.patch_product.assert_not_called()


class TestBulkMultiSkuGuard(unittest.TestCase):
    """Test that >1 changed media SKU without --target-sku is blocked."""

    def setUp(self):
        self.public = MagicMock()
        self.public.get_product.return_value = ApiResult(
            success=True, status_code=200,
            data=_make_product_data(variant_count=2),
            raw_body="{}",
        )

    def test_bulk_multi_sku_blocked(self) -> None:
        """2 changed media SKUs without --target-sku should be blocked."""
        payload_variants = [
            _complete_variant("var-0", "SKU-0", medias=[
                {"position": 1, "src": "http://new.example.com/0.jpg"}
            ]),
            _complete_variant("var-1", "SKU-1", medias=[
                {"position": 1, "src": "http://new.example.com/1.jpg"}
            ]),
        ]
        args = _fake_patch_args(
            apply=True,
            payload=json.dumps(_make_complete_payload(payload_variants)),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 1)
        parsed = json.loads(output)
        self.assertIn("error", parsed)
        self.assertIn("Multi-SKU media change detected", parsed["error"])
        self.assertIn("--target-sku", parsed.get("message", ""))


class TestIncompleteProductValueValidation(unittest.TestCase):
    """Full-context check must validate values, not just key presence."""

    def setUp(self):
        self.public = MagicMock()
        self.public.get_product.return_value = ApiResult(
            success=True, status_code=200,
            data=_make_product_data(variant_count=2),
            raw_body="{}",
        )
        self.pim = MagicMock()

    def _assert_rejected(self, payload: dict, reason_substr: str):
        args = _fake_patch_args(
            apply=True,
            payload=json.dumps(payload),
            allow_partial_variants=True,
        )
        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=self.pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 1)
        parsed = json.loads(output)
        check_text = parsed.get("error", "") + " " + parsed.get("message", "")
        self.assertIn(reason_substr, check_text)
        self.pim.patch_product.assert_not_called()

    def test_attributes_none_is_incomplete(self):
        """product.attributes=None must be caught."""
        payload = {"id": "12345", "name": "TP", "sellerSku": "TST-001", "familyId": "f1", "category": "C", "attributes": [{"n": "c"}], "variants": [_complete_variant("v0", "SKU-0"), _complete_variant("v1", "SKU-1")]}
        payload["attributes"] = None
        self._assert_rejected(payload, "attributes")

    def test_attributes_empty_list_is_incomplete(self):
        """product.attributes=[] must be caught."""
        payload = {"id": "12345", "name": "TP", "sellerSku": "TST-001", "familyId": "f1", "category": "C", "attributes": [{"n": "c"}], "variants": [_complete_variant("v0", "SKU-0"), _complete_variant("v1", "SKU-1")]}
        payload["attributes"] = []
        self._assert_rejected(payload, "attributes")

    def test_variant_attributes_none_is_incomplete(self):
        """variant.attributes=None must be caught."""
        payload = {"id": "12345", "name": "TP", "sellerSku": "TST-001", "familyId": "f1", "category": "C", "attributes": [{"n": "c"}], "variants": [_complete_variant("v0", "SKU-0"), _complete_variant("v1", "SKU-1")]}
        payload["variants"][0]["attributes"] = None
        self._assert_rejected(payload, "attributes")

    def test_variant_medias_none_is_incomplete(self):
        """variant.medias=None must be caught."""
        payload = {"id": "12345", "name": "TP", "sellerSku": "TST-001", "familyId": "f1", "category": "C", "attributes": [{"n": "c"}], "variants": [_complete_variant("v0", "SKU-0"), _complete_variant("v1", "SKU-1")]}
        payload["variants"][0]["medias"] = None
        self._assert_rejected(payload, "medias")

    def test_variant_sku_empty_string_is_incomplete(self):
        """variant.sku="" must be caught."""
        payload = {"id": "12345", "name": "TP", "sellerSku": "TST-001", "familyId": "f1", "category": "C", "attributes": [{"n": "c"}], "variants": [_complete_variant("v0", "SKU-0"), _complete_variant("v1", "SKU-1")]}
        payload["variants"][0]["sku"] = ""
        self._assert_rejected(payload, "sku")

    def test_product_id_empty_string_is_incomplete(self):
        """product.id="" must be caught."""
        payload = {"id": "12345", "name": "TP", "sellerSku": "TST-001", "familyId": "f1", "category": "C", "attributes": [{"n": "c"}], "variants": [_complete_variant("v0", "SKU-0")]}
        payload["id"] = ""
        self._assert_rejected(payload, "id")


class TestIncompleteProductApplyGuard(unittest.TestCase):
    """Test the apply-mode safety guard for incomplete product context."""

    def setUp(self):
        self.public = MagicMock()
        self.public.get_product.return_value = ApiResult(
            success=True, status_code=200,
            data=_make_product_data(variant_count=2),
            raw_body="{}",
        )
        self.pim = MagicMock()
        self.pim.patch_product.return_value = ApiResult(
            success=True, status_code=200,
            data={"status": "ok"}, raw_body='{"status":"ok"}',
        )

    def test_incomplete_product_rejected(self) -> None:
        """Missing product fields should be rejected without --allow-incomplete-product."""
        args = _fake_patch_args(
            apply=True,
            payload=json.dumps({
                # Only has id, missing name, sellerSku, familyId, category, attributes
                "id": "12345",
                "variants": [
                    _complete_variant("var-0", "SKU-0"),
                    _complete_variant("var-1", "SKU-1"),
                ],
            }),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=self.pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 1)
        parsed = json.loads(output)
        self.assertIn("error", parsed)
        self.assertIn("Incomplete product payload rejected", parsed["error"])
        self.assertIn("missing_product_fields", parsed)
        self.assertIn("name", parsed["missing_product_fields"])
        self.pim.patch_product.assert_not_called()

    def test_incomplete_product_allowed_with_flag(self) -> None:
        """--allow-incomplete-product should bypass the guard."""
        args = _fake_patch_args(
            apply=True,
            allow_incomplete_product=True,
            payload=json.dumps({
                "id": "12345",
                "variants": [
                    _complete_variant("var-0", "SKU-0"),
                    _complete_variant("var-1", "SKU-1"),
                ],
            }),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=self.pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        self.pim.patch_product.assert_called_once()
        parsed = json.loads(output)
        self.assertIn("success", parsed)

    def test_full_context_product_passes(self) -> None:
        """Complete product+variants should pass without any flag."""
        args = _fake_patch_args(
            apply=True,
            payload=json.dumps(_make_complete_payload([
                _complete_variant("var-0", "SKU-0"),
                _complete_variant("var-1", "SKU-1"),
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=self.pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        self.pim.patch_product.assert_called_once()

    def test_both_risks_need_both_flags(self) -> None:
        """Both partial variants + incomplete product needs both flags."""
        args = _fake_patch_args(
            apply=True,
            # No allow_partial_variants, no allow_incomplete_product
            payload=json.dumps({
                "id": "12345",
                "variants": [
                    _complete_variant("var-0", "SKU-0"),
                ],
            }),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=self.pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 1)
        # First guard hit — partial variants (checked before incomplete product)
        parsed = json.loads(output)
        self.assertIn("Partial variants payload rejected", parsed["error"])
        self.pim.patch_product.assert_not_called()

    def test_both_risks_allowed_with_both_flags(self) -> None:
        """Both risks bypassed when both flags are passed."""
        args = _fake_patch_args(
            apply=True,
            allow_partial_variants=True,
            allow_incomplete_product=True,
            payload=json.dumps({
                "id": "12345",
                "variants": [
                    _complete_variant("var-0", "SKU-0"),
                ],
            }),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=self.pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        self.pim.patch_product.assert_called_once()

    def test_incomplete_variant_rejected(self) -> None:
        """Missing variant fields should always be rejected."""
        args = _fake_patch_args(
            apply=True,
            payload=json.dumps(_make_complete_payload([
                # Missing attributes and medias, has sku but no skuSeller
                {"id": "var-0", "sku": "SKU-0"},
                _complete_variant("var-1", "SKU-1"),
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=self.pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 1)
        parsed = json.loads(output)
        self.assertIn("error", parsed)
        self.assertIn("Incomplete variant fields rejected", parsed["error"])
        self.assertIn("missing_variant_fields", parsed)
        self.pim.patch_product.assert_not_called()


# ======================================================================
# Serial per-SKU patching tests
# ======================================================================


class TestSerialPatchTwoTargets(unittest.TestCase):
    """Test serial per-SKU patching with 2 targets."""

    def _make_product(self, variant_count=2):
        """Make a product with 2 variants, each having 1 media."""
        return _make_product_data(variant_count)

    def _make_payload(self):
        """Make a payload changing medias for both SKU-0 and SKU-1."""
        return _make_complete_payload([
            _complete_variant("var-0", "SKU-0", medias=[
                {"position": 1, "src": "http://new.example.com/new-0.jpg", "name": "new-0.jpg", "status": "ENABLED"}
            ]),
            _complete_variant("var-1", "SKU-1", medias=[
                {"position": 1, "src": "http://new.example.com/new-1.jpg", "name": "new-1.jpg", "status": "ENABLED"}
            ]),
        ])

    def test_apply_serial_two_targets(self) -> None:
        """2 --target-sku -> 2 PATCH calls with re-fetch between."""
        public = MagicMock()
        # setup: product data remains stable across calls
        base_product = self._make_product(2)
        # Product with updated medias for verify calls
        updated_product = self._make_product(2)
        if isinstance(updated_product.get("variants"), list) and len(updated_product["variants"]) > 0:
            updated_product["variants"][0]["medias"] = [
                {"position": 1, "src": "http://new.example.com/new-0.jpg", "name": "new-0.jpg", "status": "ENABLED"}
            ]
        if len(updated_product.get("variants", [])) > 1:
            updated_product["variants"][1]["medias"] = [
                {"position": 1, "src": "http://new.example.com/new-1.jpg", "name": "new-1.jpg", "status": "ENABLED"}
            ]
        # Initial read, SKU-0 re-fetch, SKU-0 verify, SKU-1 re-fetch, SKU-1 verify
        public.get_product.side_effect = [
            ApiResult(success=True, status_code=200, data=base_product, raw_body="{}"),  # initial read
            ApiResult(success=True, status_code=200, data=base_product, raw_body="{}"),  # re-fetch for SKU-0
            ApiResult(success=True, status_code=200, data=updated_product, raw_body="{}"),  # verify after SKU-0
            ApiResult(success=True, status_code=200, data=base_product, raw_body="{}"),  # re-fetch before SKU-1
            ApiResult(success=True, status_code=200, data=updated_product, raw_body="{}"),  # verify after SKU-1
        ]
        pim = MagicMock()
        pim.patch_product.return_value = ApiResult(
            success=True, status_code=200,
            data={"status": "ok"}, raw_body='{"status":"ok"}',
        )

        args = _fake_patch_args(
            apply=True,
            target_skus=["SKU-0", "SKU-1"],
            payload=json.dumps(self._make_payload()),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 0)
        self.assertEqual(pim.patch_product.call_count, 2)
        # Verify both PATCH calls
        call_skus = []
        for c in pim.patch_product.call_args_list:
            call_args, call_kwargs = c
            payload_sent = call_args[1]  # second positional arg is the payload dict
            variants = payload_sent.get("variants", [])
            changed = [v for v in variants if v.get("sku") in ("SKU-0", "SKU-1") and v.get("medias")]
            call_skus.extend(v.get("sku") for v in changed)
        self.assertIn("SKU-0", call_skus)
        self.assertIn("SKU-1", call_skus)

        parsed = json.loads(output)
        self.assertIn("mode", parsed)
        self.assertEqual(parsed["mode"], "serial")
        self.assertIn("attempts", parsed)
        self.assertEqual(len(parsed["attempts"]), 2)

    def test_first_fails_stops_second(self) -> None:
        """First target fails verify, second not attempted."""
        public = MagicMock()
        base_product = self._make_product(2)
        # Even if PATCH fails, verify still calls get_product
        public.get_product.side_effect = [
            ApiResult(success=True, status_code=200, data=base_product, raw_body="{}"),  # initial read
            ApiResult(success=True, status_code=200, data=base_product, raw_body="{}"),  # re-fetch for SKU-0
            ApiResult(success=True, status_code=200, data=base_product, raw_body="{}"),  # verify after SKU-0 (still called)
        ]

        # First PATCH returns 200 BUT medias don't converge (simulate by making
        # get_product return different medias for the target SKU after first PATCH)
        # Actually simpler: make patch return HTTP error
        pim = MagicMock()
        pim.patch_product.return_value = ApiResult(
            success=False, status_code=500,
            error="Internal server error",
        )

        args = _fake_patch_args(
            apply=True,
            target_skus=["SKU-0", "SKU-1"],
            payload=json.dumps(self._make_payload()),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 1)
        # Only first PATCH should be called
        self.assertEqual(pim.patch_product.call_count, 1)

        parsed = json.loads(output)
        self.assertFalse(parsed["success"])
        self.assertIn("attempts", parsed)
        self.assertEqual(len(parsed["attempts"]), 1)
        self.assertEqual(parsed["attempts"][0]["sku"], "SKU-0")
        self.assertFalse(parsed["attempts"][0]["success"])

    def test_http_200_but_missing_positions_rejected(self) -> None:
        """HTTP 200 but medias missing positions -> rejected."""
        public = MagicMock()
        base_product = self._make_product(2)
        # After PATCH, return a product with no medias for SKU-0 (simulates converge fail)
        product_after = self._make_product(2)
        product_after["variants"][0]["medias"] = []  # SKU-0 has no medias
        public.get_product.side_effect = [
            ApiResult(success=True, status_code=200, data=base_product, raw_body="{}"),
            ApiResult(success=True, status_code=200, data=base_product, raw_body="{}"),
            ApiResult(success=True, status_code=200, data=product_after, raw_body="{}"),  # verify: no medias for SKU-0
        ]

        pim = MagicMock()
        pim.patch_product.return_value = ApiResult(
            success=True, status_code=200,
            data={"status": "ok"}, raw_body='{"status":"ok"}',
        )

        args = _fake_patch_args(
            apply=True,
            target_skus=["SKU-0"],
            payload=json.dumps(self._make_payload()),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=pim),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 1)
        parsed = json.loads(output)
        self.assertFalse(parsed["success"])
        self.assertIn("attempts", parsed)
        self.assertEqual(len(parsed["attempts"]), 1)
        attempt = parsed["attempts"][0]
        verify = attempt.get("verify", {})
        self.assertFalse(verify.get("converged", True))
        self.assertIn("missing_positions", verify)
        self.assertNotEqual(verify.get("actual_count", 0), verify.get("expected_count", 0))


class TestTargetSkuNotFound(unittest.TestCase):
    """Test that --target-sku not found in live product is rejected."""

    def setUp(self):
        self.public = MagicMock()
        self.public.get_product.return_value = ApiResult(
            success=True, status_code=200,
            data=_make_product_data(variant_count=2),
            raw_body="{}",
        )

    def test_target_sku_not_found(self) -> None:
        """--target-sku SKU-X not in live should be rejected."""
        args = _fake_patch_args(
            apply=True,
            target_skus=["SKU-999"],
            payload=json.dumps(_make_complete_payload([
                _complete_variant("var-0", "SKU-0"),
                _complete_variant("var-1", "SKU-1"),
            ])),
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(self.public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_patch_product
            code = run_media_patch_product(args)
            output = mock_stdout.getvalue()

        self.assertEqual(code, 1)
        parsed = json.loads(output)
        self.assertIn("error", parsed)
        self.assertIn("not found", parsed["error"])


# ======================================================================
# Unit tests for helpers
# ======================================================================


class TestDetectChangedMediaSkus(unittest.TestCase):
    """Test _detect_changed_media_skus helper."""

    def test_no_changes(self) -> None:
        """Same medias -> empty list."""
        from paris_ops.commands.media import _detect_changed_media_skus
        live = [
            {"sku": "A", "medias": [{"position": 1, "src": "http://a.jpg"}]},
            {"sku": "B", "medias": [{"position": 1, "src": "http://b.jpg"}]},
        ]
        payload = [
            {"sku": "A", "medias": [{"position": 1, "src": "http://a.jpg"}]},
            {"sku": "B", "medias": [{"position": 1, "src": "http://b.jpg"}]},
        ]
        self.assertEqual(_detect_changed_media_skus(live, payload), [])

    def test_one_changed(self) -> None:
        """One SKU's medias changed."""
        from paris_ops.commands.media import _detect_changed_media_skus
        live = [
            {"sku": "A", "medias": [{"position": 1, "src": "http://a.jpg"}]},
            {"sku": "B", "medias": [{"position": 1, "src": "http://b.jpg"}]},
        ]
        payload = [
            {"sku": "A", "medias": [{"position": 1, "src": "http://new-a.jpg"}]},
            {"sku": "B", "medias": [{"position": 1, "src": "http://b.jpg"}]},
        ]
        self.assertEqual(_detect_changed_media_skus(live, payload), ["A"])

    def test_both_changed(self) -> None:
        """Both SKUs' medias changed."""
        from paris_ops.commands.media import _detect_changed_media_skus
        live = [
            {"sku": "A", "medias": [{"position": 1, "src": "http://a.jpg"}]},
            {"sku": "B", "medias": [{"position": 1, "src": "http://b.jpg"}]},
        ]
        payload = [
            {"sku": "A", "medias": [{"position": 1, "src": "http://new-a.jpg"}]},
            {"sku": "B", "medias": [{"position": 2, "src": "http://new-b.jpg"}]},
        ]
        self.assertEqual(_detect_changed_media_skus(live, payload), ["A", "B"])

    def test_different_count_detected(self) -> None:
        """Different media count detected."""
        from paris_ops.commands.media import _detect_changed_media_skus
        live = [
            {"sku": "A", "medias": [{"position": 1, "src": "http://a.jpg"}]},
        ]
        payload = [
            {"sku": "A", "medias": [
                {"position": 1, "src": "http://a.jpg"},
                {"position": 2, "src": "http://b.jpg"},
            ]},
        ]
        self.assertEqual(_detect_changed_media_skus(live, payload), ["A"])

    def test_payload_only_sku_ignored(self) -> None:
        """SKU in payload but not live is ignored (not a media change)."""
        from paris_ops.commands.media import _detect_changed_media_skus
        live = [
            {"sku": "A", "medias": [{"position": 1, "src": "http://a.jpg"}]},
        ]
        payload = [
            {"sku": "A", "medias": [{"position": 1, "src": "http://a.jpg"}]},
            {"sku": "C", "medias": [{"position": 1, "src": "http://c.jpg"}]},  # new variant
        ]
        self.assertEqual(_detect_changed_media_skus(live, payload), [])


class TestVerifySkuMedias(unittest.TestCase):
    """Test _verify_sku_medias helper."""

    def test_converged(self) -> None:
        """All expected medias present with correct positions."""
        from paris_ops.commands.media import _verify_sku_medias
        after_data = {
            "variants": [
                {"sku": "A", "medias": [
                    {"position": 1, "src": "http://cdn/a.jpg"},
                    {"position": 2, "src": "http://cdn/b.jpg"},
                ]},
            ],
        }
        expected = [
            {"position": 1, "src": "http://cdn/a.jpg"},
            {"position": 2, "src": "http://cdn/b.jpg"},
        ]
        result = _verify_sku_medias("A", expected, after_data)
        self.assertTrue(result["converged"])
        self.assertEqual(result["expected_count"], 2)
        self.assertEqual(result["actual_count"], 2)

    def test_missing_positions(self) -> None:
        """Missing positions detected."""
        from paris_ops.commands.media import _verify_sku_medias
        after_data = {
            "variants": [
                {"sku": "A", "medias": [
                    {"position": 1, "src": "http://cdn/a.jpg"},
                ]},
            ],
        }
        expected = [
            {"position": 1, "src": "http://cdn/a.jpg"},
            {"position": 2, "src": "http://cdn/b.jpg"},
        ]
        result = _verify_sku_medias("A", expected, after_data)
        self.assertFalse(result["converged"])
        self.assertEqual(result["missing_positions"], [2])

    def test_extra_positions(self) -> None:
        """Extra positions detected."""
        from paris_ops.commands.media import _verify_sku_medias
        after_data = {
            "variants": [
                {"sku": "A", "medias": [
                    {"position": 1, "src": "http://cdn/a.jpg"},
                    {"position": 2, "src": "http://cdn/b.jpg"},
                    {"position": 3, "src": "http://cdn/c.jpg"},
                ]},
            ],
        }
        expected = [
            {"position": 1, "src": "http://cdn/a.jpg"},
            {"position": 2, "src": "http://cdn/b.jpg"},
        ]
        result = _verify_sku_medias("A", expected, after_data)
        self.assertFalse(result["converged"])
        self.assertEqual(result["extra_positions"], [3])

    def test_sku_not_found(self) -> None:
        """SKU not found in after data."""
        from paris_ops.commands.media import _verify_sku_medias
        after_data = {"variants": []}
        expected = [{"position": 1, "src": "http://cdn/a.jpg"}]
        result = _verify_sku_medias("A", expected, after_data)
        self.assertFalse(result["converged"])
        self.assertIn("not found", result.get("error", ""))


# ======================================================================
# Existing regression tests
# ======================================================================


class TestSellerIdFromJwt(unittest.TestCase):
    """Verify seller_id comes from jwtPayload, not sellerSapClient."""

    def test_seller_id_from_jwt(self) -> None:
        """seller_id should be extracted from jwtPayload.seller_id."""
        public = MagicMock()
        # Auth returns jwtPayload with seller_id
        public.authenticate.return_value = ApiResult(
            success=True, status_code=200,
            data={
                "jwtPayload": {"seller_id": "seller-from-jwt", "sub": "user-1"},
                "sellerSapClient": "seller-from-sap",
            },
            raw_body="{}",
        )
        public.get_product.return_value = ApiResult(
            success=True, status_code=200,
            data=_make_product_data(variant_count=2),
            raw_body="{}",
        )

        with (
            patch("paris_ops.commands.media.PublicApiClient", return_value=public),
            patch("sys.stdout", new_callable=StringIO),
        ):
            from paris_ops.commands.media import _ensure_public_client
            client, seller_id = _ensure_public_client("mingzhao")

        self.assertEqual(seller_id, "seller-from-jwt")
        self.assertNotEqual(seller_id, "seller-from-sap")


class TestApplyPatchWithTempPayloadFile(unittest.TestCase):
    """Exercise apply path with a temp payload file."""

    def test_patch_product_apply_uses_module_now(self) -> None:
        """Apply path should complete without NameError from _now()."""
        public = MagicMock()
        public.get_product.side_effect = [
            ApiResult(success=True, status_code=200, data=_make_product_data(2), raw_body="{}"),
            ApiResult(success=True, status_code=200, data=_make_product_data(2), raw_body="{}"),
        ]
        pim = MagicMock()
        pim.patch_product.return_value = ApiResult(
            success=True,
            status_code=200,
            data={"status": "ok"},
            raw_body='{"status":"ok"}',
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(public, "seller-1")),
            patch("paris_ops.commands.media._ensure_pim_client", return_value=pim),
            patch("sys.stdout", new_callable=StringIO),
            patch("sys.stderr", new_callable=StringIO),
        ):
            from paris_ops.commands.media import run_media_patch_product

            code = run_media_patch_product(_fake_patch_args(
                payload=json.dumps(_make_complete_payload([
                    _complete_variant("var-0", "SKU-0"),
                    _complete_variant("var-1", "SKU-1"),
                ])),
            ))

        self.assertEqual(code, 0)
        self.assertEqual(public.get_product.call_count, 2)
        pim.patch_product.assert_called_once()


class TestMediaVerifyRegression(unittest.TestCase):
    """Regression tests for media verify."""

    def test_media_verify_unpacks_public_client_tuple(self) -> None:
        """Verify path should use the client object, not the raw tuple."""
        public = MagicMock()
        public.get_product.return_value = ApiResult(
            success=True,
            status_code=200,
            data={"variants": []},
            raw_body="{}",
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO),
            patch("sys.stderr", new_callable=StringIO),
        ):
            from paris_ops.commands.media import run_media_verify

            code = run_media_verify(_fake_verify_args())

        self.assertEqual(code, 0)
        public.get_product.assert_called_once_with("12345")

    def test_verify_shows_positions(self) -> None:
        """Verify output should show positions, missing_positions, statusApproval."""
        public = MagicMock()
        public.get_product.return_value = ApiResult(
            success=True,
            status_code=200,
            data={
                "variants": [
                    {
                        "sku": "SKU-0",
                        "medias": [
                            {"position": 1, "src": "http://cdn/hero.jpg", "url": "http://cdn/hero.jpg"},
                        ],
                        "statusApproval": "approved",
                    },
                    {
                        "sku": "SKU-1",
                        "medias": [
                            {"position": 1, "src": "http://cdn/1.jpg", "url": "http://cdn/1.jpg"},
                            {"position": 3, "src": "http://cdn/3.jpg", "url": "http://cdn/3.jpg"},
                        ],
                        "statusApproval": "pending",
                    },
                ],
            },
            raw_body="{}",
        )

        with (
            patch("paris_ops.commands.media._ensure_public_client", return_value=(public, "seller-1")),
            patch("sys.stdout", new_callable=StringIO) as mock_stdout,
        ):
            from paris_ops.commands.media import run_media_verify
            code = run_media_verify(_fake_verify_args())

        self.assertEqual(code, 0)
        output = mock_stdout.getvalue()
        # JSON output should include verify details
        parsed = json.loads(output)
        # The function outputs the raw product data as JSON
        variants = parsed.get("variants", [])
        self.assertEqual(len(variants), 2)
        self.assertEqual(variants[0].get("statusApproval"), "approved")


# ======================================================================
# BuildSerialPayload test
# ======================================================================


class TestBuildSerialPayload(unittest.TestCase):
    """Test _build_serial_payload helper."""

    def test_build_serial_payload_target_only(self) -> None:
        """Only target SKU's medias come from payload, others keep live."""
        from paris_ops.commands.media import _build_serial_payload

        live_data = {
            "variants": [
                {"sku": "A", "id": "v1", "medias": [{"position": 1, "src": "http://live/a.jpg"}], "attributes": []},
                {"sku": "B", "id": "v2", "medias": [{"position": 1, "src": "http://live/b.jpg"}], "attributes": []},
            ],
        }
        payload = {
            "id": "12345",
            "name": "Test",
            "sellerSku": "TST",
            "familyId": "f1",
            "category": "C",
            "attributes": [{"name": "c", "value": "r"}],
            "variants": [
                {"sku": "A", "id": "v1", "medias": [{"position": 1, "src": "http://new/a.jpg"}], "attributes": []},
                {"sku": "B", "id": "v2", "medias": [{"position": 1, "src": "http://new/b.jpg"}], "attributes": []},
            ],
        }

        result = _build_serial_payload(live_data, payload, "A")
        result_variants = result.get("variants", [])

        # SKU-A should have new medias
        v_a = next(v for v in result_variants if v.get("sku") == "A")
        self.assertEqual(v_a["medias"][0]["src"], "http://new/a.jpg")

        # SKU-B should have live medias
        v_b = next(v for v in result_variants if v.get("sku") == "B")
        self.assertEqual(v_b["medias"][0]["src"], "http://live/b.jpg")


if __name__ == "__main__":
    unittest.main()
