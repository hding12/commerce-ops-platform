"""Tests for catalog build-create and validate-create commands."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import pytest

from paris_ops.cli import build_parser


# ── Fixtures ────────────────────────────────────────────────────────────

SAMPLE_CHANNEL_INPUT = {
    "channel": "paris",
    "product_key": "test-product-1",
    "product_type": "shawl",
    "catalog_model": {
        "schema_version": "2",
        "styles": [
            {
                "style_key": "style-1",
                "colors": [
                    {
                        "color_key": "azul",
                        "color_label": "Azul",
                        "sizes": [],
                    }
                ],
            }
        ],
    },
    "catalog_structure": {
        "schema_version": "1",
        "category_key": "shawl",
        "product_key": "test-product-1",
        "mapping_status": "ready",
        "mapping_source": "test",
        "generated_at": "2026-07-12T00:00:00+00:00",
        "styles": [],
        "listing_level_asset_keys": [],
    },
    "source_product_path": "/tmp/test/product.json",
    "exported_at": "2026-07-12T00:00:00+00:00",
    "localized_texts": {
        "title": {"es-CL": "Chal de Prueba"},
        "short_description": {"es-CL": "Un chal de prueba"},
    },
    "detail_content": {
        "es-CL": {
            "pdp_summary": "Chal de prueba para validar la cadena de compilación",
            "feature_bullets": ["Algodón", "Cómodo"],
        }
    },
    "detail_debug": {},
    "facts": {
        "sale_format": "unit",
        "units_per_pack": 1,
        "main_material": "acrylic",
    },
    "media_assets": [],
    "variant_candidates": [],
    "channel_hints": {},
    "channel_mappings": {
        "paris": {
            "classification": {
                "family_id": "fam-1",
                "category_id": "cat-uuid-001",
                "family_name": "Accesorios vestuario",
                "category_name": "Shawls",
                "source": "operator",
            },
            "color_mapping_version": "1",
            "styles": [
                {
                    "style_key": "style-1",
                    "colors": [
                        {
                            "color_key": "azul",
                            "color_label": "azul",
                            "paris_color_mapping": {
                                "status": "mapped",
                                "selected": {
                                    "option_id": "opt_blue_001",
                                    "label": "Azul Marino",
                                },
                                "confidence": 0.89,
                            },
                        }
                    ],
                }
            ],
            "paris_compiled_attributes": {
                "product_attributes": [
                    {"id": "705bb298-6558-425c-9a4c-3e1b65c73060", "value": "opt_blue_001", "type": "option"},
                ],
                "variant_attribute_schemas": [
                    {"axis": "color", "attribute_id": "705bb298-6558-425c-9a4c-3e1b65c73060"},
                ],
                "unresolved_product_attributes": [
                    {"source_key": "main_material", "value": "acrylic", "type": "text"},
                ],
                "unresolved_variant_attribute_schemas": [
                    {"axis": "size", "source_key": "size"},
                ],
                "compiled_at": "2026-07-12T00:00:00+00:00",
                "compiler": "product-core export channel-input --channel paris",
            },
        }
    },
}

FULLY_RESOLVED_CHANNEL_INPUT = {
    "channel": "paris",
    "product_key": "resolved-product-1",
    "product_type": "shawl",
    "catalog_model": {
        "schema_version": "2",
        "styles": [
            {
                "style_key": "style-1",
                "colors": [
                    {
                        "color_key": "azul",
                        "color_label": "Azul",
                        "sizes": [],
                    }
                ],
            }
        ],
    },
    "catalog_structure": {
        "schema_version": "1",
        "category_key": "shawl",
        "product_key": "resolved-product-1",
        "mapping_status": "ready",
        "mapping_source": "test",
        "generated_at": "2026-07-12T00:00:00+00:00",
        "styles": [],
        "listing_level_asset_keys": [],
    },
    "source_product_path": "/tmp/test/product.json",
    "exported_at": "2026-07-12T00:00:00+00:00",
    "localized_texts": {
        "title": {"es-CL": "Chal Resuelto"},
        "short_description": {"es-CL": "Chal con atributos resueltos"},
    },
    "detail_content": {
        "es-CL": {
            "pdp_summary": "Chal completamente resuelto para build-create offline",
            "feature_bullets": ["Algodón", "Cómodo"],
        }
    },
    "detail_debug": {},
    "facts": {
        "sale_format": "unit",
        "units_per_pack": 1,
        "main_material": "acrylic",
    },
    "media_assets": [],
    "variant_candidates": [],
    "channel_hints": {},
    "channel_mappings": {
        "paris": {
            "classification": {
                "family_id": "fam-1",
                "category_id": "cat-uuid-001",
                "family_name": "Accesorios vestuario",
                "category_name": "Shawls",
                "source": "operator",
            },
            "color_mapping_version": "1",
            "styles": [
                {
                    "style_key": "style-1",
                    "colors": [
                        {
                            "color_key": "azul",
                            "color_label": "azul",
                            "paris_color_mapping": {
                                "status": "mapped",
                                "selected": {
                                    "option_id": "opt_blue_001",
                                    "label": "Azul Marino",
                                },
                                "confidence": 0.89,
                            },
                        }
                    ],
                }
            ],
            "paris_compiled_attributes": {
                "product_attributes": [
                    {"id": "808ac5b5-46fa-5921-a74f-7cc9f45fe8dd", "value": "acrylic", "type": "text"},
                    {"id": "705bb298-6558-425c-9a4c-3e1b65c73060", "value": "opt_blue_001", "type": "option"},
                ],
                "variant_attribute_schemas": [
                    {"axis": "color", "attribute_id": "705bb298-6558-425c-9a4c-3e1b65c73060"},
                    {"axis": "size", "attribute_id": "64777fe3-049f-5c24-a820-e6e4760cf3e1"},
                ],
                "compiled_at": "2026-07-12T00:00:00+00:00",
                "compiler": "product-core export channel-input --channel paris",
            },
        }
    },
}

VALID_PAYLOAD = {
    "product": {
        "name": "Test Product",
        "sellerSku": "TEST-SKU-001",
        "familyId": "family123",
        "category": "Home",
        "description": "A test product",
    },
    "variants": [
        {
            "sellerSku": "TEST-SKU-001-V1",
            "name": "Variant Red",
            "ean": "1234567890123",
            "price": 19990,
        }
    ],
    "prices": [
        {
            "sellerSku": "TEST-SKU-001",
            "price": 19990,
            "currency": "CLP",
        }
    ],
    "_provenance": {
        "tool": "paris-ops catalog build-create",
        "built_at": "2026-07-12T00:00:00Z",
        "source_product_key": "test-product-1",
        "source_channel": "paris",
    },
}


@pytest.fixture
def channel_input_file():
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "channel-input.json"
        path.write_text(json.dumps(SAMPLE_CHANNEL_INPUT, ensure_ascii=False), encoding="utf-8")
        yield str(path)


@pytest.fixture
def fully_resolved_channel_input_file():
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "resolved-channel-input.json"
        path.write_text(json.dumps(FULLY_RESOLVED_CHANNEL_INPUT, ensure_ascii=False), encoding="utf-8")
        yield str(path)


@pytest.fixture
def valid_payload_file():
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "payload.json"
        path.write_text(json.dumps(VALID_PAYLOAD, ensure_ascii=False), encoding="utf-8")
        yield str(path)


@pytest.fixture
def payload_no_provenance_file():
    payload = dict(VALID_PAYLOAD)
    del payload["_provenance"]
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "payload-no-prov.json"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        yield str(path)


# ── Parser tests ────────────────────────────────────────────────────────


def test_catalog_build_create_parser():
    parser = build_parser()
    args = parser.parse_args([
        "--store", "mingzhao",
        "catalog", "build-create",
        "--channel-input", "input.json",
    ])
    assert args.catalog_command == "build-create"
    assert args.channel_input == "input.json"
    assert args.product_key is None
    assert callable(args.func)
    assert args.func.__name__ == "run_catalog_build_create"


def test_catalog_validate_create_parser():
    parser = build_parser()
    help_text = parser.format_help()
    assert "validate-create" in help_text


def test_catalog_build_create_channel_input_flag():
    parser = build_parser()
    args = parser.parse_args([
        "--store", "mingzhao",
        "catalog", "build-create",
        "--channel-input", "input.json",
    ])
    assert args.catalog_command == "build-create"
    assert args.channel_input == "input.json"
    assert args.product_key is None
    assert callable(args.func)
    assert args.func.__name__ == "run_catalog_build_create"


def test_catalog_build_create_product_key_flag():
    parser = build_parser()
    args = parser.parse_args([
        "--store", "mingzhao",
        "catalog", "build-create",
        "--product-key", "test-prod",
    ])
    assert args.catalog_command == "build-create"
    assert args.product_key == "test-prod"
    assert args.channel_input is None


def test_catalog_build_create_requires_input():
    from paris_ops.commands.catalog import run_catalog_build_create
    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.channel_input = None
    args.product_key = None
    args.save = False
    args.save_raw_dir = None
    ret = run_catalog_build_create(args)
    assert ret != 0


def test_catalog_validate_create_parser():
    parser = build_parser()
    args = parser.parse_args([
        "--store", "mingzhao",
        "catalog", "validate-create",
        "--payload", "payload.json",
    ])
    assert args.catalog_command == "validate-create"
    assert args.payload == "payload.json"


@patch("paris_ops.commands.catalog.PublicApiClient")
@patch("paris_ops.commands.catalog.PimBffClient")
def test_build_create_rejects_non_paris_channel(MockPim, MockApi, channel_input_file):
    from paris_ops.commands.catalog import run_catalog_build_create
    ci = dict(SAMPLE_CHANNEL_INPUT)
    ci["channel"] = "mercado-libre"
    with open(channel_input_file, "w", encoding="utf-8") as f:
        json.dump(ci, f, ensure_ascii=False)
    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.channel_input = channel_input_file
    args.product_key = None
    args.save = False
    args.save_raw_dir = None
    ret = run_catalog_build_create(args)
    assert ret != 0
    MockApi.assert_not_called()


@patch("paris_ops.commands.catalog.PublicApiClient")
@patch("paris_ops.commands.catalog.PimBffClient")
def test_build_create_rejects_missing_catalog_model(MockPim, MockApi, channel_input_file):
    from paris_ops.commands.catalog import run_catalog_build_create
    ci = dict(SAMPLE_CHANNEL_INPUT)
    del ci["catalog_model"]
    with open(channel_input_file, "w", encoding="utf-8") as f:
        json.dump(ci, f, ensure_ascii=False)
    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.channel_input = channel_input_file
    args.product_key = None
    args.save = False
    args.save_raw_dir = None
    ret = run_catalog_build_create(args)
    assert ret != 0


@patch("paris_ops.commands.catalog.PublicApiClient")
@patch("paris_ops.commands.catalog.PimBffClient")
def test_build_create_rejects_missing_channel_mappings_paris(MockPim, MockApi, channel_input_file):
    from paris_ops.commands.catalog import run_catalog_build_create
    ci = dict(SAMPLE_CHANNEL_INPUT)
    ci["channel_mappings"] = {}
    with open(channel_input_file, "w", encoding="utf-8") as f:
        json.dump(ci, f, ensure_ascii=False)
    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.channel_input = channel_input_file
    args.product_key = None
    args.save = False
    args.save_raw_dir = None
    ret = run_catalog_build_create(args)
    assert ret != 0


def test_build_create_missing_file():
    from paris_ops.commands.catalog import run_catalog_build_create
    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.channel_input = "/tmp/nonexistent_build_test.json"
    args.product_key = None
    args.save = False
    args.save_raw_dir = None
    ret = run_catalog_build_create(args)
    assert ret != 0


# ── _build functions tests ──────────────────────────────────────────────


def test_build_product_section():
    from paris_ops.commands.catalog import _build_product_section
    with pytest.raises(ValueError, match="unresolved"):
        _build_product_section(SAMPLE_CHANNEL_INPUT)


def test_build_product_section_category_resolves_to_uuid():
    from paris_ops.commands.catalog import _build_product_section
    product = _build_product_section(FULLY_RESOLVED_CHANNEL_INPUT)
    assert product["category"] == "cat-uuid-001"
    assert "cat-uuid" in product["category"]
    assert product["category"] != "shawl"


def test_build_product_section_classification_missing_raises():
    from paris_ops.commands.catalog import _build_product_section
    ci = copy.deepcopy(SAMPLE_CHANNEL_INPUT)
    ci["channel_mappings"] = {"paris": {"styles": []}}
    with pytest.raises(ValueError, match="classification missing or incomplete"):
        _build_product_section(ci)


def test_build_product_section_category_not_found_raises():
    from paris_ops.commands.catalog import _build_product_section
    ci = copy.deepcopy(SAMPLE_CHANNEL_INPUT)
    ci["channel_mappings"]["paris"]["classification"] = {
        "family_id": "fam-1", "category_id": "",
        "family_name": "Accesorios vestuario", "category_name": "",
        "source": "operator",
    }
    with pytest.raises(ValueError, match="missing or incomplete"):
        _build_product_section(ci)


def test_build_variants_section():
    from paris_ops.commands.catalog import _build_variants_section
    with pytest.raises(ValueError, match="unresolved"):
        _build_variants_section(SAMPLE_CHANNEL_INPUT)


def test_build_variants_section_accepts_fully_resolved():
    from paris_ops.commands.catalog import _build_variants_section
    variants = _build_variants_section(FULLY_RESOLVED_CHANNEL_INPUT)
    assert isinstance(variants, list)


def test_build_product_section_internal_semantics_not_in_output():
    from paris_ops.commands.catalog import _build_product_section as bps
    from paris_ops.commands.catalog import _build_variants_section as bvs
    ci = copy.deepcopy(FULLY_RESOLVED_CHANNEL_INPUT)
    section = bps(ci)
    section_str = json.dumps(section)
    assert "usage_hint" not in section_str
    assert "size_scheme_hint" not in section_str
    assert "likely_product_form" not in section_str


def test_build_product_section_anti_case_classification_overrides_heuristic():
    from paris_ops.commands.catalog import _build_product_section
    ci = copy.deepcopy(FULLY_RESOLVED_CHANNEL_INPUT)
    ci["product_type"] = "shawl"
    ci["channel_mappings"]["paris"]["classification"]["family_name"] = "Accesorios vestuario"
    product = _build_product_section(ci)
    assert product["category"] == "cat-uuid-001"
    assert product["familyId"] == "fam-1"
    assert product["category"] != "shawl"


# ── Resolve command tests ──────────────────────────────────────────────────


def test_catalog_resolve_uuids_parser():
    parser = build_parser()
    args = parser.parse_args([
        "--store", "mingzhao",
        "catalog", "resolve-uuids",
        "--channel-input", "exported.json",
    ])
    assert args.catalog_command == "resolve-uuids"
    assert args.channel_input == "exported.json"
    assert callable(args.func)


def test_catalog_resolve_uuids_requires_channel_input():
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args([
            "--store", "mingzhao",
            "catalog", "resolve-uuids",
        ])


@patch("paris_ops.commands.catalog.PublicApiClient")
@patch("paris_ops.commands.catalog.PimBffClient")
def test_resolve_uuids_resolves_unresolved_size(MockPim, MockApi):
    from paris_ops.commands.catalog import run_catalog_resolve_uuids
    from paris_ops.clients.http import ApiResult

    ci = copy.deepcopy(SAMPLE_CHANNEL_INPUT)
    ci["channel_mappings"]["paris"]["paris_compiled_attributes"] = {
        "product_attributes": [],
        "variant_attribute_schemas": [],
        "unresolved_product_attributes": [],
        "unresolved_variant_attribute_schemas": [
            {"axis": "size", "source_key": "size"}
        ],
        "compiled_at": "2026-07-13T00:00:00+08:00",
        "compiler": "test",
    }

    with TemporaryDirectory() as tmpdir:
        inpath = Path(tmpdir) / "input.json"
        inpath.write_text(json.dumps(ci, ensure_ascii=False), encoding="utf-8")

        mock_public = MagicMock()
        mock_public.authenticate.return_value = ApiResult(
            success=True, status_code=200,
            data={"jwtPayload": {"seller_id": "test-seller"}},
            raw_body="{}",
        )
        MockApi.return_value = mock_public
        mock_pim = MockPim.return_value

        args = MagicMock()
        args.store = "mingzhao"
        args.format = "json"
        args.channel_input = str(inpath)
        args.save = False
        args.save_raw_dir = None

        with patch("paris_ops.commands.catalog.ParisRegistryClient") as reg_cls:
            reg = reg_cls.return_value
            reg.get_family_attributes_with_fallback.return_value = [
                {"id": "talla-uuid-123", "name": "Talla", "code": "SIZE", "label": "Talla"},
            ]
            code = run_catalog_resolve_uuids(args)

        assert code == 0, f"Expected 0, got {code}"


@patch("paris_ops.commands.catalog.PublicApiClient")
@patch("paris_ops.commands.catalog.PimBffClient")
def test_resolve_uuids_fails_on_missing_family_id(MockPim, MockApi):
    from paris_ops.commands.catalog import run_catalog_resolve_uuids

    ci = copy.deepcopy(SAMPLE_CHANNEL_INPUT)
    ci["channel_mappings"]["paris"]["classification"] = {"family_name": "Test"}

    with TemporaryDirectory() as tmpdir:
        inpath = Path(tmpdir) / "input.json"
        inpath.write_text(json.dumps(ci, ensure_ascii=False), encoding="utf-8")

        args = MagicMock()
        args.store = "mingzhao"
        args.format = "json"
        args.channel_input = str(inpath)
        args.save = False
        args.save_raw_dir = None

        with patch("sys.stdout"), patch("sys.stderr"):
            code = run_catalog_resolve_uuids(args)

        assert code != 0


# ── Validate-create tests ──────────────────────────────────────────────────


def test_catalog_create_rejects_no_provenance(payload_no_provenance_file):
    from paris_ops.commands.catalog import run_catalog_create
    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.payload = payload_no_provenance_file
    args.allow_raw_payload = False
    args.save = False
    args.save_raw_dir = None
    ret = run_catalog_create(args)
    assert ret != 0


@patch("paris_ops.commands.catalog.PublicApiClient")
def test_catalog_create_allow_raw_payload_bypasses_provenance(MockApi, payload_no_provenance_file):
    """Raw payload + dry-run: provenance check is bypassed, so the create
    succeeds offline without constructing the Public API client, reading
    credentials, or issuing any network request."""
    from paris_ops.commands.catalog import run_catalog_create
    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.payload = payload_no_provenance_file
    args.allow_raw_payload = True
    args.apply = False  # dry-run: no auth, no credentials read, no network
    args.save = False
    args.save_raw_dir = None
    ret = run_catalog_create(args)
    assert ret == 0  # Provenance bypassed and dry-run succeeds offline
    MockApi.assert_not_called()  # PublicApiClient must never be constructed


# ── Resolve-uuids tests ─────────────────────────────────────────────────


def test_catalog_resolve_uuids_parser():
    parser = build_parser()
    args = parser.parse_args([
        "--store", "mingzhao",
        "catalog", "resolve-uuids",
        "--channel-input", "exported.json",
    ])
    assert args.catalog_command == "resolve-uuids"
    assert args.channel_input == "exported.json"
    assert callable(args.func)


def test_catalog_resolve_uuids_requires_channel_input():
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args([
            "--store", "mingzhao",
            "catalog", "resolve-uuids",
        ])


@patch("paris_ops.commands.catalog.PublicApiClient")
@patch("paris_ops.commands.catalog.PimBffClient")
def test_resolve_uuids_fails_on_missing_family_id(MockPim, MockApi):
    from paris_ops.commands.catalog import run_catalog_resolve_uuids

    ci = copy.deepcopy(SAMPLE_CHANNEL_INPUT)
    ci["channel_mappings"]["paris"]["classification"] = {"family_name": "Test"}

    with TemporaryDirectory() as tmpdir:
        inpath = Path(tmpdir) / "input.json"
        inpath.write_text(json.dumps(ci, ensure_ascii=False), encoding="utf-8")

        args = MagicMock()
        args.store = "mingzhao"
        args.format = "json"
        args.channel_input = str(inpath)
        args.save = False
        args.save_raw_dir = None

        with patch("sys.stdout"), patch("sys.stderr"):
            code = run_catalog_resolve_uuids(args)

        assert code != 0


# ── Build-create integration tests ────────────────────────────────────────


@patch("paris_ops.commands.catalog.PublicApiClient")
@patch("paris_ops.commands.catalog.PimBffClient")
def test_build_create_with_compiled_block_works_offline(MockPim, MockApi, fully_resolved_channel_input_file):
    from paris_ops.commands.catalog import run_catalog_build_create
    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.channel_input = fully_resolved_channel_input_file
    args.product_key = None
    args.save = False
    args.save_raw_dir = None
    ret = run_catalog_build_create(args)
    assert ret == 0


@patch("paris_ops.commands.catalog.PublicApiClient")
@patch("paris_ops.commands.catalog.PimBffClient")
def test_build_create_longsee_style_no_registry(MockPim, MockApi, fully_resolved_channel_input_file):
    from paris_ops.commands.catalog import run_catalog_build_create
    mock_public = MagicMock()
    mock_public.authenticate.return_value = None  # simulate auth failure
    MockApi.return_value = mock_public
    args = MagicMock()
    args.store = "longsee"
    args.format = "json"
    args.channel_input = fully_resolved_channel_input_file
    args.product_key = None
    args.save = False
    args.save_raw_dir = None
    ret = run_catalog_build_create(args)
    assert ret == 0  # Should succeed offline without auth


# ── Price passthrough tests ────────────────────────────────────────────────


def test_build_prices_section_uses_price_from_channel_hints():
    from paris_ops.commands.catalog import _build_prices_section
    ci = copy.deepcopy(SAMPLE_CHANNEL_INPUT)
    ci["channel_hints"] = {"price": 3200}
    prices = _build_prices_section(ci)
    assert len(prices) == 1
    assert prices[0]["price"] == 3200


def test_build_prices_section_falls_back_to_default():
    from paris_ops.commands.catalog import _build_prices_section
    ci = copy.deepcopy(SAMPLE_CHANNEL_INPUT)
    ci["channel_hints"] = {}
    prices = _build_prices_section(ci)
    assert len(prices) == 1
    assert prices[0]["price"] == 7990


# ── Optional auth tests ─────────────────────────────────────────────────


@patch("paris_ops.commands.catalog.PublicApiClient")
@patch("paris_ops.commands.catalog.PimBffClient")
def test_build_create_skips_auth_when_compiled_block_complete(MockPim, MockApi, fully_resolved_channel_input_file):
    from paris_ops.commands.catalog import run_catalog_build_create
    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.channel_input = fully_resolved_channel_input_file
    args.product_key = None
    args.save = False
    args.save_raw_dir = None
    ret = run_catalog_build_create(args)
    assert ret == 0


# ── Resolve-uuids execution tests ─────────────────────────────────────────


@patch("paris_ops.commands.catalog.PublicApiClient")
@patch("paris_ops.commands.catalog.PimBffClient")
def test_resolve_uuids_on_unresolved_size(MockPim, MockApi):
    """resolve-uuids must resolve size attribute when registry has Talla attribute."""
    from paris_ops.commands.catalog import run_catalog_resolve_uuids
    from paris_ops.clients.http import ApiResult

    ci = copy.deepcopy(SAMPLE_CHANNEL_INPUT)
    ci["channel_mappings"]["paris"]["paris_compiled_attributes"] = {
        "product_attributes": [],
        "variant_attribute_schemas": [],
        "unresolved_product_attributes": [],
        "unresolved_variant_attribute_schemas": [
            {"axis": "size", "source_key": "size"}
        ],
        "compiled_at": "2026-07-13T00:00:00+08:00",
        "compiler": "test",
    }

    with TemporaryDirectory() as tmpdir:
        inpath = Path(tmpdir) / "input.json"
        inpath.write_text(json.dumps(ci, ensure_ascii=False), encoding="utf-8")

        mock_public = MagicMock()
        mock_public.authenticate.return_value = ApiResult(
            success=True, status_code=200,
            data={"jwtPayload": {"seller_id": "test-seller"}},
            raw_body="{}",
        )
        MockApi.return_value = mock_public

        args = MagicMock()
        args.store = "mingzhao"
        args.format = "json"
        args.channel_input = str(inpath)
        args.save = False
        args.save_raw_dir = None

        with patch("paris_ops.commands.catalog.ParisRegistryClient") as reg_cls:
            reg = reg_cls.return_value
            reg.get_family_attributes_with_fallback.return_value = [
                {"id": "talla-uuid-123", "name": "Talla", "code": "SIZE", "label": "Talla"},
            ]
            code = run_catalog_resolve_uuids(args)

        assert code == 0, f"resolve-uuids should succeed for size, got code {code}"


@patch("paris_ops.commands.catalog.PublicApiClient")
@patch("paris_ops.commands.catalog.PimBffClient")
def test_resolve_uuids_on_unresolved_brand(MockPim, MockApi):
    """resolve-uuids must resolve brand attribute when registry has Marca attribute."""
    from paris_ops.commands.catalog import run_catalog_resolve_uuids
    from paris_ops.clients.http import ApiResult

    ci = copy.deepcopy(SAMPLE_CHANNEL_INPUT)
    ci["channel_mappings"]["paris"]["paris_compiled_attributes"] = {
        "product_attributes": [],
        "variant_attribute_schemas": [],
        "unresolved_product_attributes": [
            {"source_key": "brand", "value": "Genérica", "type": "text"},
        ],
        "unresolved_variant_attribute_schemas": [],
        "compiled_at": "2026-07-13T00:00:00+08:00",
        "compiler": "test",
    }

    with TemporaryDirectory() as tmpdir:
        inpath = Path(tmpdir) / "input.json"
        inpath.write_text(json.dumps(ci, ensure_ascii=False), encoding="utf-8")

        mock_public = MagicMock()
        mock_public.authenticate.return_value = ApiResult(
            success=True, status_code=200,
            data={"jwtPayload": {"seller_id": "test-seller"}},
            raw_body="{}",
        )
        MockApi.return_value = mock_public

        args = MagicMock()
        args.store = "mingzhao"
        args.format = "json"
        args.channel_input = str(inpath)
        args.save = False
        args.save_raw_dir = None

        with patch("paris_ops.commands.catalog.ParisRegistryClient") as reg_cls:
            reg = reg_cls.return_value
            reg.get_family_attributes_with_fallback.return_value = [
                {"id": "marca-uuid-456", "name": "Marca", "code": "BRAND", "label": "Marca"},
            ]
            code = run_catalog_resolve_uuids(args)

        assert code == 0, f"resolve-uuids should succeed for brand, got code {code}"


def test_resolve_attribute_id_deduplicates_name_code_label():
    """resolve_attribute_id must not double-count when name/code/label all match."""
    from paris_ops.runtime.paris_attribute_resolution import resolve_attribute_id

    family_attrs = [
        {"id": "marca-uuid", "name": "Marca", "code": "BRAND", "label": "Marca"},
    ]
    result = resolve_attribute_id("brand", family_attrs)
    assert result == "marca-uuid", f"Expected single UUID, got {result}"


def test_resolve_attribute_id_with_family_id():
    """resolve_attribute_id should use family-specific mapping when family_id is provided."""
    from paris_ops.runtime.paris_attribute_resolution import resolve_attribute_id

    family_attrs = [
        {"id": "material-super-uuid", "name": "Material Supermercado", "code": "MATERIAL_SUPERMERCADO", "label": "Material Supermercado"},
    ]
    result = resolve_attribute_id("main_material", family_attrs, family_id="68a1b85e-eb07-11eb-8b78-0eee6dcb5895")
    assert result == "material-super-uuid", f"Expected material-super-uuid, got {result}"


def test_resolve_attribute_id_falls_back_to_global():
    """resolve_attribute_id should fall back to global mapping when family_id has no specific entry."""
    from paris_ops.runtime.paris_attribute_resolution import resolve_attribute_id

    family_attrs = [
        {"id": "talla-uuid", "name": "Talla", "code": "SIZE", "label": "Talla"},
    ]
    # Unknown family ID -- should fall back to global
    result = resolve_attribute_id("size", family_attrs, family_id="unknown-family-id")
    assert result == "talla-uuid", f"Expected talla-uuid, got {result}"
