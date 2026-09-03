"""Walmart MP_ITEM feed XML serialization.

Generates feed XML conforming to the vendored official raw spec
(``resources/specs/cl/raw/CL_MP_ITEM_INTL_SPEC.json``) with the
required ``MPItemFeedHeader`` at the top of ``MPItemFeed``.

Header field constants are centralized here for single-point tuning.
"""

from __future__ import annotations

import re
import uuid
import xml.etree.ElementTree as ET
from typing import Any


class FeedXmlError(Exception):
    """Raised when XML serialization fails."""


class FeedContractError(Exception):
    """Raised when generated XML fails minimum feed contract validation."""


# ── MPItemFeedHeader constants (single source of truth) ────────────────────
# Values from vendored raw spec: resources/specs/cl/raw/CL_MP_ITEM_INTL_SPEC.json
# All required fields are documented with their raw spec enum constraints.

# Required by raw spec
_HEADER_SUBSET = "EXTERNAL"          # enum: ["EXTERNAL"]
_HEADER_LOCALE = "es"                # enum: ["es"]
_HEADER_SELLING_CHANNEL = "marketplace"   # enum: ["marketplace"]
_HEADER_PROCESS_MODE = "MERGE"       # enum: ["MERGE", "REPLACE"]
_HEADER_VERSION = "4.46"             # enum: ["4.46"]

# Recommended / supporting fields (not required by spec but semantically useful)
_HEADER_MART = "WALMART_CHILE"       # enum: ["WALMART_CHILE"]


def _cdata(text: str) -> str:
    """Wrap text in a CDATA section, escaping any existing CDATA close."""
    escaped = text.replace("]]>", "]]]]><![CDATA[>")
    return f"<![CDATA[{escaped}]]>"


def _build_feed_header(feed_type: str) -> ET.Element:
    """Build an ``MPItemFeedHeader`` element with all required fields.

    ``requestId`` and ``requestBatchId`` are generated per-submission
    for traceability.
    """
    header = ET.Element("MPItemFeedHeader")
    for key, value in build_feed_header_values().items():
        _add_elem(header, key, value)
    return header


def build_feed_header_values() -> dict[str, str]:
    """Return feed header values for JSON or XML submission paths."""
    return {
        "subset": _HEADER_SUBSET,
        "locale": _HEADER_LOCALE,
        "sellingChannel": _HEADER_SELLING_CHANNEL,
        "processMode": _HEADER_PROCESS_MODE,
        "version": _HEADER_VERSION,
        "mart": _HEADER_MART,
        "requestId": str(uuid.uuid4()),
        "requestBatchId": str(uuid.uuid4()),
    }


def _validate_minimum_feed_contract(xml_str: str, feed_type: str) -> None:
    """Validate generated XML against the minimum feed contract.

    Uses proper XML parsing (ElementTree) so empty/missing required
    fields are caught, not just tag presence.

    Checks:
    - XML is well-formed (parsable)
    - Root element is ``MPItemFeed``
    - ``MPItemFeedHeader`` exists as a direct child of root
    - At least one ``MPItem`` exists as a direct child of root
    - Header required fields have non-empty text: subset, locale,
      sellingChannel, processMode, version

    Raises ``FeedContractError`` on any violation.
    """
    try:
        root = ET.fromstring(xml_str)
    except ET.ParseError as exc:
        raise FeedContractError(
            f"Feed XML for {feed_type} is not well-formed XML: {exc}"
        ) from exc

    if root.tag != "MPItemFeed":
        raise FeedContractError(
            f"Feed XML for {feed_type} has unexpected root element "
            f"<{root.tag}>. Expected <MPItemFeed> as per the vendored "
            "official raw spec (MPItemFeed.root → "
            "MPItemFeedHeader + MPItem[])."
        )

    # ── Check MPItemFeedHeader ─────────────────────────────────────────
    header = root.find("MPItemFeedHeader")
    if header is None:
        raise FeedContractError(
            f"Feed XML for {feed_type} is missing required "
            "<MPItemFeedHeader>. The vendored raw spec requires "
            "MPItemFeedHeader with fields: subset, locale, sellingChannel, "
            "processMode, version."
        )

    # ── Check MPs ──────────────────────────────────────────────────────
    items = root.findall("MPItem")
    if not items:
        raise FeedContractError(
            f"Feed XML for {feed_type} has no <MPItem> elements. "
            "At least one MPItem is required by the raw spec."
        )

    # ── Check header required fields are non-empty ─────────────────────
    required_header_fields = ["subset", "locale", "sellingChannel",
                              "processMode", "version"]
    for field in required_header_fields:
        elem = header.find(field)
        if elem is None or not (elem.text or "").strip():
            raise FeedContractError(
                f"Feed XML for {feed_type} has empty or missing required "
                f"MPItemFeedHeader field: <{field}>. "
                "This violates the vendored official raw spec."
            )


def item_feed_xml(
    items: list[dict[str, Any]],
    feed_type: str = "MP_ITEM_INTL",
) -> str:
    """Serialize one or more items into a Walmart MP_ITEM feed XML string.

    Output structure (per raw spec):
    ``<MPItemFeed>``
      ``<MPItemFeedHeader>`` — required fields per schema
      ``<MPItem>`` — one per item
    ``</MPItemFeed>``

    CDATA for ``LongDescription`` is handled post-serialisation via
    regex replacement, avoiding ElementTree's lack of native CDATA support.
    """
    root = ET.Element("MPItemFeed")

    # ── MPItemFeedHeader ───────────────────────────────────────────────
    header = _build_feed_header(feed_type)
    root.append(header)

    # ── MPItem(s) ──────────────────────────────────────────────────────
    for item in items:
        mp = ET.SubElement(root, "MPItem")

        # ── Required fields ────────────────────────────────────────────
        _add_elem(mp, "sku", item.get("sku"))
        _add_elem(mp, "ProductName", item.get("product_name"))

        # ── Product identifiers ────────────────────────────────────────
        pid = item.get("product_id")
        pit = item.get("product_id_type")
        if pid and pit:
            _add_elem(mp, "ProductId", pid)
            _add_elem(mp, "ProductIdType", pit)

        # ── Description fields ─────────────────────────────────────────
        _add_elem(mp, "ShortDescription", item.get("short_description"))
        _add_elem_long(mp, "LongDescription", item.get("long_description"))

        # KeyFeatures as individual <KeyFeatures> element
        features = item.get("key_features", [])
        if features:
            kf_elem = ET.SubElement(mp, "KeyFeatures")
            for feat in features:
                _add_elem(kf_elem, "KeyFeature", feat)

        # ── Category ───────────────────────────────────────────────────
        cat = item.get("category")
        if cat and cat.get("path"):
            cat_elem = ET.SubElement(mp, "Category")
            _add_elem(cat_elem, "CategoryPath", cat["path"])

        # ── Images ─────────────────────────────────────────────────────
        images = item.get("images", [])
        if images:
            img_elem = ET.SubElement(mp, "ProductImages")
            for img in images:
                pe = ET.SubElement(img_elem, "ProductImage")
                _add_elem(pe, "ImageName", img.get("asset_key", "image"))
                is_hero = img.get("is_hero", False)
                _add_elem(pe, "ImageIsHero", "Yes" if is_hero else "No")

        # ── Price ──────────────────────────────────────────────────────
        price = item.get("price", {})
        amount = price.get("amount")
        if amount is not None:
            pr_elem = ET.SubElement(mp, "Price")
            _add_elem(pr_elem, "Amount", str(amount))
            _add_elem(pr_elem, "Currency", price.get("currency", "CLP"))

        # ── Attributes (mapped from facts) ─────────────────────────────
        attrs = item.get("attributes", [])
        for attr in attrs:
            name = attr.get("name", "")
            value = attr.get("value", "")
            if name and value:
                _add_elem(mp, _attr_tag(name), value)

    return _serialize(root)


def _add_elem(parent: ET.Element, tag: str, text: str | None) -> None:
    """Add a simple text element (omitted if text is None/empty)."""
    safe = _safe_text(text)
    if not safe:
        return
    elem = ET.SubElement(parent, tag)
    elem.text = safe


def _add_elem_long(parent: ET.Element, tag: str, text: str | None) -> None:
    """Add a long text element using CDATA."""
    safe = _safe_text(text)
    if not safe:
        return
    elem = ET.SubElement(parent, tag)
    # ElementTree escapes < > & — CDATA wrapping is applied in _serialize
    elem.text = safe


def _attr_tag(name: str) -> str:
    """Convert a fact key to a Walmart attribute tag name."""
    return "".join(word.capitalize() for word in name.replace("-", "_").split("_"))


def _safe_text(text: str | None) -> str:
    """Return empty string for None, strip otherwise."""
    return text.strip() if text else ""


def _serialize(root: ET.Element) -> str:
    """Serialize to UTF-8 XML with single-layer CDATA for LongDescription."""
    raw = ET.tostring(root, encoding="unicode", xml_declaration=True)

    def _wrap_long_desc(match: re.Match) -> str:
        inner = match.group(1)
        return f"<LongDescription><![CDATA[{inner}]]></LongDescription>"

    result = re.sub(
        r"<LongDescription>(.*?)</LongDescription>",
        _wrap_long_desc,
        raw,
        flags=re.DOTALL,
    )

    return result
