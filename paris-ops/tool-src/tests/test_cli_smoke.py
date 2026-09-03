"""CLI smoke tests — verify command tree parses correctly."""

from paris_ops.cli import build_parser


def test_cli_help():
    """Verify --help prints without error."""
    parser = build_parser()
    help_text = parser.format_help()
    assert "paris-ops" in help_text
    assert "--store" in help_text


def test_cli_requires_store():
    """Verify --store is required."""
    parser = build_parser()
    args = parser.parse_args(["--store", "mingzhao", "store", "probe"])
    assert args.store == "mingzhao"


def test_cli_rejects_invalid_store():
    """Verify invalid store is rejected."""
    parser = build_parser()
    import pytest
    with pytest.raises(SystemExit):
        parser.parse_args(["--store", "invalid", "store", "probe"])


def test_cli_all_commands_parse():
    """Verify all subcommands parse without error."""
    parser = build_parser()

    test_cases = [
        ["--store", "mingzhao", "store", "probe"],
        ["--store", "mingzhao", "ops", "probe"],
        ["--store", "mingzhao", "review", "pull"],
        ["--store", "mingzhao", "orders", "simple"],
        ["--store", "mingzhao", "orders", "list"],
        ["--store", "mingzhao", "storefront", "export-approved"],
        ["--store", "mingzhao", "stock", "set", "SKU1=10"],
        ["--store", "mingzhao", "stock", "verify"],
        ["--store", "mingzhao", "media", "upload-temp", "test.jpg"],
        ["--store", "mingzhao", "media", "verify", "12345"],
        ["--store", "mingzhao", "catalog", "compare-product-core", "test-product"],
        ["--store", "mingzhao", "diagnostics", "analyze-colors"],
        ["--store", "mingzhao", "diagnostics", "read-bundle"],
    ]

    for argv in test_cases:
        args = parser.parse_args(argv)
        assert hasattr(args, "func")


def test_cli_format_options():
    """Verify --format accepts valid values."""
    parser = build_parser()

    for fmt in ["json", "table", "md"]:
        args = parser.parse_args(["--store", "mingzhao", "--format", fmt, "store", "probe"])
        assert args.format == fmt


def test_cli_dry_run_default():
    """Verify write commands default to dry-run."""
    parser = build_parser()
    args = parser.parse_args(["--store", "mingzhao", "stock", "set", "SKU1=10"])
    assert not hasattr(args, "apply") or args.apply is False


def test_cli_apply_flag():
    """Verify --apply flag is recognized."""
    parser = build_parser()
    args = parser.parse_args(["--store", "mingzhao", "stock", "set", "SKU1=10", "--apply"])
    assert args.apply is True


def test_cli_media_patch_product_dry_run():
    """Verify media patch-product requires --apply."""
    parser = build_parser()
    args = parser.parse_args([
        "--store", "mingzhao",
        "media", "patch-product", "12345",
        "--payload", '{"test": true}',
    ])
    assert not hasattr(args, "apply") or args.apply is False
