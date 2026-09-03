from __future__ import annotations

import pytest

from ripley_ops.cli import build_parser


def test_cli_help() -> None:
    parser = build_parser()
    help_text = parser.format_help()
    assert "ripley-ops" in help_text
    assert "--store" in help_text


def test_cli_store_probe_parses() -> None:
    parser = build_parser()
    args = parser.parse_args(["--store", "ripley-cl", "store", "probe"])
    assert args.store == "ripley-cl"
    assert callable(args.func)


def test_cli_probe_flags_parse() -> None:
    parser = build_parser()
    args = parser.parse_args(
        ["--store", "ripley-cl", "--format", "json", "store", "probe", "--save", "--save-raw"]
    )
    assert args.format == "json"
    assert args.save is True
    assert args.save_raw is True


def test_cli_catalog_cache_parses() -> None:
    parser = build_parser()
    args = parser.parse_args(["--store", "ripley-cl", "catalog", "cache"])
    assert args.catalog_command == "cache"
    assert callable(args.func)


def test_cli_validate_import_parses() -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "--store",
            "ripley-cl",
            "publish",
            "validate-import",
            "--input",
            "draft.json",
            "--save-report",
        ]
    )
    assert args.input == "draft.json"
    assert args.save_report is True
    assert callable(args.func)


def test_cli_publish_prepare_parses() -> None:
    parser = build_parser()
    args = parser.parse_args(
        [
            "--store",
            "ripley-cl",
            "publish",
            "prepare",
            "--input",
            "channel-input.json",
            "--category-code",
            "R060205020000",
            "--attribute",
            "Marca=LONGSEE",
        ]
    )
    assert args.category_code == "R060205020000"
    assert args.attribute == ["Marca=LONGSEE"]
    assert callable(args.func)


def test_cli_requires_command() -> None:
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["--store", "ripley-cl"])
