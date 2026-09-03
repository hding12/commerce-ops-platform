"""Tests for catalog create command."""

import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import pytest

from paris_ops.cli import build_parser


# ── Fixtures ────────────────────────────────────────────────────────────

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
}

MISSING_VARIANTS = {
    "product": {"name": "No Var", "sellerSku": "NO-VAR"},
    "variants": [],
    "prices": [{"sellerSku": "NO-VAR", "price": 1000}],
}

MISSING_PRICES = {
    "product": {"name": "No Price", "sellerSku": "NO-PRICE"},
    "variants": [{"sellerSku": "NO-PRICE-V1", "name": "V1"}],
    "prices": [],
}

MISSING_SECTIONS = {
    "product": {"name": "Bare"},
    # no variants, no prices
}

NOT_A_DICT = ["just", "a", "list"]


@pytest.fixture
def valid_payload_file():
    """Create a temporary file with a valid payload."""
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "payload.json"
        path.write_text(json.dumps(VALID_PAYLOAD, ensure_ascii=False), encoding="utf-8")
        yield str(path)


@pytest.fixture
def missing_variants_file():
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "payload.json"
        path.write_text(json.dumps(MISSING_VARIANTS, ensure_ascii=False), encoding="utf-8")
        yield str(path)


@pytest.fixture
def missing_prices_file():
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "payload.json"
        path.write_text(json.dumps(MISSING_PRICES, ensure_ascii=False), encoding="utf-8")
        yield str(path)


@pytest.fixture
def missing_sections_file():
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "payload.json"
        path.write_text(json.dumps(MISSING_SECTIONS, ensure_ascii=False), encoding="utf-8")
        yield str(path)


@pytest.fixture
def not_a_dict_file():
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "payload.json"
        path.write_text(json.dumps(NOT_A_DICT), encoding="utf-8")
        yield str(path)


# ── Parser tests ────────────────────────────────────────────────────────


def test_catalog_create_parser():
    """--help output mentions create."""
    parser = build_parser()

    # Check that "catalog" is in top-level help
    help_text = parser.format_help()
    assert "catalog" in help_text

    # Parse a minimal create command to verify args
    args = parser.parse_args([
        "--store", "mingzhao",
        "catalog", "create",
        "--payload", "dummy.json",
    ])
    assert args.catalog_command == "create"
    assert args.payload == "dummy.json"
    assert args.apply is False
    assert args.save is False
    assert hasattr(args, "func")
    assert callable(args.func)


def test_catalog_create_parser_apply_flag():
    """--apply flag is parsed correctly."""
    parser = build_parser()
    args = parser.parse_args([
        "--store", "mingzhao",
        "catalog", "create",
        "--payload", "dummy.json",
        "--apply",
    ])
    assert args.apply is True


def test_catalog_create_parser_save_flag():
    """--save flag is parsed correctly."""
    parser = build_parser()
    args = parser.parse_args([
        "--store", "mingzhao",
        "catalog", "create",
        "--payload", "dummy.json",
        "--save",
    ])
    assert args.save is True


def test_catalog_create_requires_payload():
    """--payload is required."""
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["--store", "mingzhao", "catalog", "create"])


# ── Dry-run tests ───────────────────────────────────────────────────────


@patch("paris_ops.commands.catalog.PublicApiClient")
def test_catalog_create_valid_dry_run(MockApi, valid_payload_file):
    """Valid payload in dry-run mode: no HTTP calls, exits 0."""
    from paris_ops.commands.catalog import run_catalog_create

    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.payload = valid_payload_file
    args.apply = False
    args.save = False
    args.save_raw_dir = None

    ret = run_catalog_create(args)

    # Should exit 0 (dry-run success)
    assert ret == 0

    # PublicApiClient should NOT be instantiated (no network calls)
    MockApi.assert_not_called()


@patch("paris_ops.commands.catalog.PublicApiClient")
def test_catalog_create_dry_run_save(MockApi, valid_payload_file):
    """--save in dry-run mode saves state but makes no HTTP calls."""
    from paris_ops.commands.catalog import run_catalog_create

    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.payload = valid_payload_file
    args.apply = False
    args.save = True
    args.save_raw_dir = None

    with patch("paris_ops.commands.catalog.write_state_json") as mock_write:
        ret = run_catalog_create(args)

    assert ret == 0
    MockApi.assert_not_called()
    mock_write.assert_called_once()
    call_args = mock_write.call_args
    assert call_args[0][0] == "mingzhao"  # store
    assert "catalog-create" in call_args[0]  # subdir
    assert call_args[1]["filename"].startswith("create.dry-run.")


# ── Validation tests ────────────────────────────────────────────────────


@patch("paris_ops.commands.catalog.PublicApiClient")
def test_catalog_create_missing_variants(MockApi, missing_variants_file):
    """Empty variants list -> exit non-zero."""
    from paris_ops.commands.catalog import run_catalog_create

    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.payload = missing_variants_file
    args.apply = False
    args.save = False
    args.save_raw_dir = None

    ret = run_catalog_create(args)
    assert ret != 0
    MockApi.assert_not_called()


@patch("paris_ops.commands.catalog.PublicApiClient")
def test_catalog_create_missing_prices(MockApi, missing_prices_file):
    """Empty prices list -> exit non-zero."""
    from paris_ops.commands.catalog import run_catalog_create

    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.payload = missing_prices_file
    args.apply = False
    args.save = False
    args.save_raw_dir = None

    ret = run_catalog_create(args)
    assert ret != 0
    MockApi.assert_not_called()


@patch("paris_ops.commands.catalog.PublicApiClient")
def test_catalog_create_missing_sections(MockApi, missing_sections_file):
    """Payload missing variants and prices entirely -> exit non-zero."""
    from paris_ops.commands.catalog import run_catalog_create

    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.payload = missing_sections_file
    args.apply = False
    args.save = False
    args.save_raw_dir = None

    ret = run_catalog_create(args)
    assert ret != 0
    MockApi.assert_not_called()


@patch("paris_ops.commands.catalog.PublicApiClient")
def test_catalog_create_not_a_dict(MockApi, not_a_dict_file):
    """Payload that is not a dict -> exit non-zero."""
    from paris_ops.commands.catalog import run_catalog_create

    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.payload = not_a_dict_file
    args.apply = False
    args.save = False
    args.save_raw_dir = None

    ret = run_catalog_create(args)
    assert ret != 0
    MockApi.assert_not_called()


@patch("paris_ops.commands.catalog.PublicApiClient")
def test_catalog_create_bad_json(MockApi):
    """Invalid JSON file -> exit non-zero."""
    from paris_ops.commands.catalog import run_catalog_create

    with TemporaryDirectory() as tmpdir:
        bad_file = Path(tmpdir) / "bad.json"
        bad_file.write_text("not valid json", encoding="utf-8")

        args = MagicMock()
        args.store = "mingzhao"
        args.format = "json"
        args.payload = str(bad_file)
        args.apply = False
        args.save = False
        args.save_raw_dir = None

        ret = run_catalog_create(args)
    assert ret != 0
    MockApi.assert_not_called()


@patch("paris_ops.commands.catalog.PublicApiClient")
def test_catalog_create_file_not_found(MockApi):
    """Non-existent payload file -> exit non-zero."""
    from paris_ops.commands.catalog import run_catalog_create

    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.payload = "/tmp/nonexistent_file_xyz.json"
    args.apply = False
    args.save = False
    args.save_raw_dir = None

    ret = run_catalog_create(args)
    assert ret != 0
    MockApi.assert_not_called()


# ── Apply / API call tests ──────────────────────────────────────────────


def _make_mock_api_result(
    status_code: int = 201,
    success: bool = True,
    data: dict | None = None,
    error: str | None = None,
):
    """Build a MagicMock that looks like an ApiResult."""
    result = MagicMock()
    result.status_code = status_code
    result.success = success
    result.ok = success and not error
    result.error = error
    result.errors = {}
    result.data = data or {}
    result.raw_body = json.dumps(data or {})
    result.request_info = {}
    return result


@patch("paris_ops.commands.catalog.PublicApiClient")
def test_catalog_create_apply_calls_api(MockApi, valid_payload_file):
    """--apply authenticates and calls create_product."""
    from paris_ops.commands.catalog import run_catalog_create

    # Mock the API client chain
    mock_instance = MockApi.return_value
    mock_instance.authenticate.return_value = _make_mock_api_result(
        200, True, {"accessToken": "tok123", "jwtPayload": {"seller_id": "99"}}
    )
    mock_instance.create_product.return_value = _make_mock_api_result(
        201, True, {"id": "prod-001", "productId": "prod-001"}
    )

    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.payload = valid_payload_file
    args.apply = True
    args.save = False
    args.save_raw_dir = None

    ret = run_catalog_create(args)

    assert ret == 0
    # Should have called authenticate + create_product
    mock_instance.authenticate.assert_called_once()

    # Verify create_product was called with the right payload
    mock_instance.create_product.assert_called_once()
    called_payload = mock_instance.create_product.call_args[0][0]
    assert called_payload["product"]["sellerSku"] == "TEST-SKU-001"
    assert called_payload["product"]["name"] == "Test Product"
    assert len(called_payload["variants"]) == 1


@patch("paris_ops.commands.catalog.PublicApiClient")
def test_catalog_create_apply_api_error(MockApi, valid_payload_file):
    """API returns error -> exit non-zero, no save."""
    from paris_ops.commands.catalog import run_catalog_create

    mock_instance = MockApi.return_value
    mock_instance.authenticate.return_value = _make_mock_api_result(
        200, True, {"accessToken": "tok123"}
    )
    mock_instance.create_product.return_value = _make_mock_api_result(
        400, False, {}, error="Validation error: missing field"
    )

    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.payload = valid_payload_file
    args.apply = True
    args.save = False
    args.save_raw_dir = None

    ret = run_catalog_create(args)
    assert ret != 0
    mock_instance.authenticate.assert_called_once()
    mock_instance.create_product.assert_called_once()


@patch("paris_ops.commands.catalog.PublicApiClient")
def test_catalog_create_apply_auth_failure(MockApi, valid_payload_file):
    """Auth fails -> exit non-zero, no create call."""
    from paris_ops.commands.catalog import run_catalog_create

    mock_instance = MockApi.return_value
    mock_instance.authenticate.return_value = _make_mock_api_result(
        401, False, {}, error="Invalid API key"
    )

    args = MagicMock()
    args.store = "mingzhao"
    args.format = "json"
    args.payload = valid_payload_file
    args.apply = True
    args.save = False
    args.save_raw_dir = None

    ret = run_catalog_create(args)
    assert ret != 0
    mock_instance.authenticate.assert_called_once()
    mock_instance.create_product.assert_not_called()


def test_catalog_create_apply_with_save(valid_payload_file):
    """--apply --save saves state with full api_result."""
    from paris_ops.commands.catalog import run_catalog_create

    with (
        patch("paris_ops.commands.catalog.PublicApiClient") as MockApi,
        patch("paris_ops.commands.catalog.write_state_json") as mock_write,
    ):
        mock_instance = MockApi.return_value
        mock_instance.authenticate.return_value = _make_mock_api_result(
            200, True, {"accessToken": "tok123"}
        )
        mock_instance.create_product.return_value = _make_mock_api_result(
            201, True, {"id": "prod-001"}
        )

        args = MagicMock()
        args.store = "mingzhao"
        args.format = "json"
        args.payload = valid_payload_file
        args.apply = True
        args.save = True
        args.save_raw_dir = None

        ret = run_catalog_create(args)

    assert ret == 0
    mock_write.assert_called_once()
    call_args = mock_write.call_args
    assert call_args[0][0] == "mingzhao"
    assert "catalog-create" in call_args[0]
    assert call_args[1]["filename"].startswith("create.apply.")


# ── --save-raw test ────────────────────────────────────────────────────


def test_catalog_create_save_raw(valid_payload_file):
    """--save-raw passes save_raw_dir to PublicApiClient."""
    from paris_ops.commands.catalog import run_catalog_create

    with patch("paris_ops.commands.catalog.PublicApiClient") as MockApi:
        mock_instance = MockApi.return_value
        mock_instance.authenticate.return_value = _make_mock_api_result(
            200, True, {"accessToken": "tok123"}
        )
        mock_instance.create_product.return_value = _make_mock_api_result(
            201, True, {"id": "prod-001"}
        )

        args = MagicMock()
        args.store = "mingzhao"
        args.format = "json"
        args.payload = valid_payload_file
        args.apply = True
        args.save = False
        args.save_raw_dir = "/tmp/save-raw-test"

        ret = run_catalog_create(args)

    assert ret == 0
    # Verify PublicApiClient was created with save_raw_dir
    MockApi.assert_called_once_with("mingzhao", save_raw_dir="/tmp/save-raw-test")
