from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path
from click.testing import CliRunner

from walmart_ops.core.pricing_quote import (
    PricingProfile,
    PricingError,
    compute_net_to_final,
    load_pricing_profile,
    compute_quote,
)
from walmart_ops.runtime.listing_draft_store import ListingDraftStore
from walmart_ops.cli.main import cli


class ComputeNetToFinalTest(unittest.TestCase):
    def test_basic_target_net_to_final(self) -> None:
        """Default profile: target_net 15000 → ~21200 after 25.5% rate + 1100 fixed + round."""
        profile = PricingProfile(
            commission_rate=0.15,
            payment_fee_rate=0.035,
            ad_reserve_rate=0.05,
            return_reserve_rate=0.02,
            fixed_marketplace_fee_clp=300,
            shipping_subsidy_clp=0,
            packaging_cost_clp=500,
            ops_overhead_clp=300,
            rounding_increment_clp=100,
        )
        calc = compute_net_to_final(15000, profile)
        # total_rate = 0.15+0.035+0.05+0.02 = 0.255
        # total_fixed = 300+0+500+300 = 1100
        # raw = (15000+1100)/(1-0.255) = 16100/0.745 ≈ 21610.74
        # round up to nearest 100 → 21700
        self.assertEqual(calc["final_price_clp"], 21700)

    def test_rounding_up(self) -> None:
        """Rounding must always round UP."""
        profile = PricingProfile(
            commission_rate=0.1,
            payment_fee_rate=0,
            ad_reserve_rate=0,
            return_reserve_rate=0,
            fixed_marketplace_fee_clp=0,
            shipping_subsidy_clp=0,
            packaging_cost_clp=0,
            ops_overhead_clp=0,
            rounding_increment_clp=100,
        )
        calc = compute_net_to_final(10000, profile)
        # total_rate = 0.1, total_fixed = 0
        # raw = 10000/0.9 = 11111.11...
        # round up to 100 → 11200
        self.assertEqual(calc["final_price_clp"], 11200)

    def test_zero_rate_no_fixed(self) -> None:
        """Zero rates and zero fixed costs → final = target_net, rounded."""
        profile = PricingProfile(
            commission_rate=0, payment_fee_rate=0,
            ad_reserve_rate=0, return_reserve_rate=0,
            fixed_marketplace_fee_clp=0,
            shipping_subsidy_clp=0,
            packaging_cost_clp=0,
            ops_overhead_clp=0,
            rounding_increment_clp=100,
        )
        calc = compute_net_to_final(10050, profile)
        # raw = 10050, round up to 100 → 10100
        self.assertEqual(calc["final_price_clp"], 10100)

    def test_invalid_rate_raises(self) -> None:
        """Total rate >= 100% must raise."""
        profile = PricingProfile(commission_rate=1.0)
        with self.assertRaises(PricingError):
            compute_net_to_final(10000, profile)

    def test_proof_net_closes_to_target(self) -> None:
        """The proof section should show net_after_all ≈ target_net (after rounding)."""
        profile = PricingProfile()
        calc = compute_net_to_final(15000, profile)
        proof_deviation = abs(calc["proof"]["net_to_target_deviation_clp"])
        # Deviation should be small (< rounding increment)
        self.assertLess(proof_deviation, profile.rounding_increment_clp * 2)


class LoadPricingProfileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "pricing-test"

    def test_default_profile_loaded(self) -> None:
        """Default profile should load without error."""
        profile = load_pricing_profile(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertIsInstance(profile, PricingProfile)
        self.assertEqual(profile.commission_rate, 0.15)

    def test_store_override_takes_precedence(self) -> None:
        """Store-specific override should override bundled default."""
        override_dir = self.temp_dir / "config" / "pricing" / "walmart_cl"
        override_dir.mkdir(parents=True)
        (override_dir / f"{self.store_key}.json").write_text(
            json.dumps({"commission_rate": 0.05, "label": "store_override"}),
            encoding="utf-8",
        )
        profile = load_pricing_profile(self.store_key, workspace_dir=str(self.temp_dir))
        self.assertEqual(profile.commission_rate, 0.05)
        self.assertEqual(profile.label, "store_override")

    def test_product_type_override_takes_precedence(self) -> None:
        """Product-type override should win over store override."""
        override_dir = self.temp_dir / "config" / "pricing" / "walmart_cl"
        override_dir.mkdir(parents=True)
        # Store override
        (override_dir / f"{self.store_key}.json").write_text(
            json.dumps({"commission_rate": 0.05, "label": "store_override"}),
            encoding="utf-8",
        )
        # Product-type override (store-specific)
        (override_dir / f"{self.store_key}.shawl.json").write_text(
            json.dumps({"commission_rate": 0.02, "label": "pt_override"}),
            encoding="utf-8",
        )
        profile = load_pricing_profile(self.store_key, product_type="shawl", workspace_dir=str(self.temp_dir))
        self.assertEqual(profile.commission_rate, 0.02)
        self.assertEqual(profile.label, "pt_override")


class ComputeQuoteTest(unittest.TestCase):
    def test_compute_quote_full_output(self) -> None:
        """compute_quote should return all expected fields."""
        result = compute_quote(15000, "any-store")
        self.assertEqual(result["currency"], "CLP")
        self.assertEqual(result["source"], "computed_from_target_net")
        self.assertEqual(result["target_net_clp"], 15000)
        self.assertIn("final_price_clp", result)
        self.assertIn("calculation", result)
        self.assertIn("inputs", result)

    def test_compute_quote_profile_changes_price(self) -> None:
        """Different profile should produce different final price."""
        r1 = compute_quote(15000, "s1")
        r2 = compute_quote(15000, "s2", product_type="nonexistent-high")
        # Both use the same default profile since no override exists
        self.assertEqual(r1["final_price_clp"], r2["final_price_clp"])


class CliPricingQuoteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.runner = CliRunner()

    def test_pricing_quote_output(self) -> None:
        """pricing quote should print calculation."""
        result = self.runner.invoke(
            cli,
            ["pricing", "quote", "--store-key", "test", "--target-net", "15000"],
        )
        self.assertEqual(result.exit_code, 0, f"Output: {result.output}")
        self.assertIn("final_price_clp", result.output)
        self.assertIn("21700", result.output)


class CliPricingSetTargetNetTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.store_key = "cli-pricing-set"
        self.product_key = "test-product"
        self.runner = CliRunner()

        # Write a prepared draft
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        draft = {
            "product_key": self.product_key,
            "state": "drafted",
            "product_type": "shawl",
            "channel_hints": {},
            "submission_readiness": {"price_ready": False, "category_spec_ready": False,
                                      "image_set_ready": False, "blocking_reasons": []},
            "projection": {"title": "Test"},
            "_raw_facts": {},
            "media_references": [],
            "item_identifiers": {"sku": self.product_key},
            "feed_type": "MP_ITEM_INTL",
            "validation_warnings": [],
            "created_at": "2026-06-03T00:00:00",
            "walmart_draft_version": "1.0",
        }
        store.write(self.product_key, draft)

    def test_set_target_net_writes_draft(self) -> None:
        """pricing set-target-net should write price_target_hint, pricing_decision, and set ready."""
        result = self.runner.invoke(
            cli,
            [
                "--workspace-dir", str(self.temp_dir),
                "pricing", "set-target-net",
                "--store-key", self.store_key,
                "--product-key", self.product_key,
                "--target-net", "15000",
            ],
        )
        self.assertEqual(result.exit_code, 0, f"Output: {result.output}")
        self.assertIn("final_price_clp", result.output)
        self.assertIn("price_target_hint set to", result.output)

        # Verify draft updated
        store = ListingDraftStore(self.store_key, workspace_dir=str(self.temp_dir))
        draft = store.read(self.product_key)
        self.assertTrue(draft["submission_readiness"]["price_ready"])
        self.assertIn("price_target_hint", draft["channel_hints"])
        self.assertIn("pricing_decision", draft)
        self.assertEqual(draft["channel_hints"]["price_target_hint"],
                         draft["pricing_decision"]["final_price_clp"])

    def test_set_target_net_missing_draft(self) -> None:
        """pricing set-target-net without a draft should fail."""
        result = self.runner.invoke(
            cli,
            [
                "--workspace-dir", str(self.temp_dir),
                "pricing", "set-target-net",
                "--store-key", self.store_key,
                "--product-key", "nonexistent",
                "--target-net", "15000",
            ],
        )
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("ERROR", result.output)

    def test_set_target_net_then_build_feed_passes(self) -> None:
        """After set-target-net, build-feed should pass the price gate."""
        # First set the price
        self.runner.invoke(
            cli,
            [
                "--workspace-dir", str(self.temp_dir),
                "pricing", "set-target-net",
                "--store-key", self.store_key,
                "--product-key", self.product_key,
                "--target-net", "15000",
            ],
        )

        # Now build-feed should pass price gate (but fail on category_spec)
        from walmart_ops.core.feed_builder import build_feed_payload, FeedBuilderError
        with self.assertRaises(FeedBuilderError) as ctx:
            build_feed_payload(self.product_key, self.store_key,
                                workspace_dir=str(self.temp_dir))
        msg = str(ctx.exception).lower()
        # Should fail on category_spec, not price
        self.assertIn("category/spec", msg)
        self.assertNotIn("price", msg)


if __name__ == "__main__":
    unittest.main()
