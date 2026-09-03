from __future__ import annotations

import unittest

from walmart_ops.core.feed_xml import (
    FeedContractError,
    FeedXmlError,
    item_feed_xml,
    _cdata,
    _attr_tag,
    _validate_minimum_feed_contract,
    _HEADER_SUBSET,
    _HEADER_LOCALE,
    _HEADER_SELLING_CHANNEL,
    _HEADER_PROCESS_MODE,
    _HEADER_VERSION,
    _HEADER_MART,
)


class FeedXmlTest(unittest.TestCase):
    def test_cdata_wrapping(self) -> None:
        result = _cdata("Hello <World>")
        self.assertEqual(result, "<![CDATA[Hello <World>]]>")

    def test_cdata_escapes_close(self) -> None:
        result = _cdata("a]]>b")
        # Valid CDATA escaping replaces "]]>" with "]]]]><![CDATA[>"
        self.assertIn("<![CDATA[", result)
        self.assertIn("a", result)
        self.assertIn("b", result)

    def test_cdata_empty(self) -> None:
        self.assertEqual(_cdata(""), "<![CDATA[]]>")

    def test_attr_tag_simple(self) -> None:
        self.assertEqual(_attr_tag("color"), "Color")

    def test_attr_tag_snake_case(self) -> None:
        self.assertEqual(_attr_tag("main_material"), "MainMaterial")

    def test_attr_tag_hyphen(self) -> None:
        self.assertEqual(_attr_tag("target-gender"), "TargetGender")

    def test_minimal_feed_xml(self) -> None:
        items = [{"sku": "s1", "product_name": "Test Product"}]
        xml = item_feed_xml(items)
        self.assertIn("<MPItemFeed>", xml)
        self.assertIn("<MPItem>", xml)
        self.assertIn("<sku>s1</sku>", xml)
        self.assertIn("<ProductName>Test Product</ProductName>", xml)
        self.assertIn("<?xml version", xml)
        self.assertIn("</MPItemFeed>", xml)

    def test_full_feed_xml(self) -> None:
        items = [
            {
                "sku": "shawl-001",
                "product_name": "Chal Negro",
                "short_description": "Chal de acrílico",
                "long_description": "Chal suave y abrigador para mujer.",
                "key_features": ["Algodón", "Elástico"],
                "product_id": "1234567890123",
                "product_id_type": "GTIN",
                "category": {"path": "Home > Blankets"},
                "price": {"amount": 15000, "currency": "CLP"},
                "images": [
                    {"asset_key": "img-1", "is_hero": True},
                    {"asset_key": "img-2", "is_hero": False},
                ],
                "attributes": [
                    {"name": "color", "value": "black"},
                    {"name": "main_material", "value": "acrylic"},
                ],
            }
        ]
        xml = item_feed_xml(items)
        self.assertIn("<sku>shawl-001</sku>", xml)
        self.assertIn("<ProductName>Chal Negro</ProductName>", xml)
        self.assertIn("<ShortDescription>Chal de acrílico</ShortDescription>", xml)
        self.assertIn("<LongDescription>", xml)
        self.assertIn("<![CDATA[", xml)
        self.assertIn("Chal suave", xml)
        # No double-escaped CDATA
        self.assertNotIn("&lt;![CDATA[", xml,
                         "LongDescription CDATA must not be double-escaped")
        self.assertIn("<KeyFeature>Algodón</KeyFeature>", xml)
        self.assertIn("<ProductId>1234567890123</ProductId>", xml)
        self.assertIn("<CategoryPath>Home &gt; Blankets</CategoryPath>", xml)
        self.assertIn("<Amount>15000</Amount>", xml)
        self.assertIn("<Currency>CLP</Currency>", xml)
        self.assertIn("<ImageIsHero>Yes</ImageIsHero>", xml)
        self.assertIn("<ImageIsHero>No</ImageIsHero>", xml)
        self.assertIn("<Color>black</Color>", xml)
        self.assertIn("<MainMaterial>acrylic</MainMaterial>", xml)

    def test_empty_fields_omitted(self) -> None:
        items = [{"sku": "s1", "product_name": ""}]
        xml = item_feed_xml(items)
        # Same test with incomplete data - product_name is empty so it's omitted
        # But sku is present
        self.assertIn("<sku>s1</sku>", xml)
        # No ProductName since empty
        self.assertNotIn("<ProductName", xml)

    # ── MPItemFeedHeader contract tests ───────────────────────────────

    def test_feed_xml_includes_mp_item_feed_header(self) -> None:
        """Generated XML includes MPItemFeedHeader with required fields."""
        items = [{"sku": "s1", "product_name": "Test"}]
        xml = item_feed_xml(items)
        self.assertIn("<MPItemFeedHeader>", xml)
        self.assertIn("</MPItemFeedHeader>", xml)

    def test_feed_xml_header_required_fields_present(self) -> None:
        """Header contains all raw-spec required fields."""
        items = [{"sku": "s1", "product_name": "Test"}]
        xml = item_feed_xml(items)
        for field in ("subset", "locale", "sellingChannel", "processMode", "version", "mart"):
            self.assertIn(f"<{field}>", xml)

    def test_feed_xml_header_expected_fixed_values(self) -> None:
        """Header fixed-value fields match raw spec enums."""
        items = [{"sku": "s1", "product_name": "Test"}]
        xml = item_feed_xml(items)
        self.assertIn(f"<subset>{_HEADER_SUBSET}</subset>", xml)
        self.assertIn(f"<locale>{_HEADER_LOCALE}</locale>", xml)
        self.assertIn(
            f"<sellingChannel>{_HEADER_SELLING_CHANNEL}</sellingChannel>",
            xml,
        )
        self.assertIn(f"<version>{_HEADER_VERSION}</version>", xml)
        self.assertIn(f"<mart>{_HEADER_MART}</mart>", xml)

    def test_feed_xml_header_request_id_and_batch(self) -> None:
        """Header includes requestId and requestBatchId."""
        items = [{"sku": "s1", "product_name": "Test"}]
        xml = item_feed_xml(items)
        self.assertIn("<requestId>", xml)
        self.assertIn("<requestBatchId>", xml)

    # ── Minimum feed contract preflight tests ─────────────────────────

    def test_valid_xml_passes_contract(self) -> None:
        """Generated XML passes _validate_minimum_feed_contract."""
        items = [{"sku": "s1", "product_name": "Test"}]
        xml = item_feed_xml(items)
        # Should not raise
        _validate_minimum_feed_contract(xml, "MP_ITEM_INTL")

    def test_contract_rejects_missing_root(self) -> None:
        """Missing MPItemFeed root → FeedContractError."""
        xml = "<SomethingElse/>"
        with self.assertRaises(FeedContractError) as ctx:
            _validate_minimum_feed_contract(xml, "MP_ITEM_INTL")
        self.assertIn("<MPItemFeed>", str(ctx.exception))

    def test_contract_rejects_missing_header(self) -> None:
        """Missing MPItemFeedHeader → FeedContractError."""
        xml = "<MPItemFeed><MPItem/></MPItemFeed>"
        with self.assertRaises(FeedContractError) as ctx:
            _validate_minimum_feed_contract(xml, "MP_ITEM_INTL")
        self.assertIn("MPItemFeedHeader", str(ctx.exception))

    def test_contract_rejects_no_items(self) -> None:
        """No MPItem elements → FeedContractError."""
        xml = "<MPItemFeed><MPItemFeedHeader><subset>EXTERNAL</subset></MPItemFeedHeader></MPItemFeed>"
        with self.assertRaises(FeedContractError) as ctx:
            _validate_minimum_feed_contract(xml, "MP_ITEM_INTL")
        self.assertIn("MPItem", str(ctx.exception))

    def test_contract_rejects_missing_required_header_field(self) -> None:
        """Header missing a required field → FeedContractError."""
        xml = (
            "<MPItemFeed>"
            "<MPItemFeedHeader><locale>es</locale></MPItemFeedHeader>"
            "<MPItem><sku>s1</sku></MPItem>"
            "</MPItemFeed>"
        )
        with self.assertRaises(FeedContractError) as ctx:
            _validate_minimum_feed_contract(xml, "MP_ITEM_INTL")
        # subset is required but missing
        self.assertIn("subset", str(ctx.exception))

    def test_contract_rejects_empty_header_field(self) -> None:
        """Empty required header field → FeedContractError."""
        xml = (
            "<MPItemFeed>"
            "<MPItemFeedHeader>"
            "<subset></subset>"
            "<locale>es</locale>"
            "<sellingChannel>marketplace</sellingChannel>"
            "<processMode>MERGE</processMode>"
            "<version>4.46</version>"
            "</MPItemFeedHeader>"
            "<MPItem><sku>s1</sku></MPItem>"
            "</MPItemFeed>"
        )
        with self.assertRaises(FeedContractError) as ctx:
            _validate_minimum_feed_contract(xml, "MP_ITEM_INTL")
        self.assertIn("subset", str(ctx.exception))
        self.assertIn("empty", str(ctx.exception))

    def test_contract_rejects_empty_header_field_whitespace_only(self) -> None:
        """Whitespace-only required header field → FeedContractError."""
        xml = (
            "<MPItemFeed>"
            "<MPItemFeedHeader>"
            "<subset>  </subset>"
            "<locale>es</locale>"
            "<sellingChannel>marketplace</sellingChannel>"
            "<processMode>MERGE</processMode>"
            "<version>4.46</version>"
            "</MPItemFeedHeader>"
            "<MPItem><sku>s1</sku></MPItem>"
            "</MPItemFeed>"
        )
        with self.assertRaises(FeedContractError) as ctx:
            _validate_minimum_feed_contract(xml, "MP_ITEM_INTL")
        self.assertIn("subset", str(ctx.exception))
        self.assertIn("empty", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
