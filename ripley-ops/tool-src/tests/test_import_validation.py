from __future__ import annotations

from datetime import datetime, timezone

from ripley_ops.core.import_validation import IMPORT_DRAFT_SCHEMA, validate_import_draft


def _manifest() -> dict:
    return {
        "snapshot_id": "20260719T103000000000Z",
        "cached_at": "2026-07-19T10:30:00Z",
        "shop_id": 16683,
    }


def _resources() -> dict:
    return {
        "platform_configuration": {
            "features": {"catalog": {"product_import_only_on_leaf": True}}
        },
        "hierarchies": {
            "hierarchies": [
                {"code": "ROOT", "parent_code": ""},
                {"code": "MIDDLE", "parent_code": "ROOT"},
                {"code": "LEAF", "parent_code": "MIDDLE"},
            ]
        },
        "attributes": {
            "attributes": [
                {
                    "code": "sku_seller",
                    "required": True,
                    "hierarchy_code": "",
                    "validations": "MAX_LENGTH|30,MIN_LENGTH|3,REGEXP|^[a-zA-Z0-9_./#-]*$",
                },
                {
                    "code": "categorias",
                    "required": True,
                    "hierarchy_code": "",
                    "validations": "MAX_LENGTH|254",
                },
                {
                    "code": "brand",
                    "required": True,
                    "hierarchy_code": "ROOT",
                    "values_list": "brands",
                },
                {
                    "code": "title",
                    "required": True,
                    "hierarchy_code": "LEAF",
                    "validations": "MIN_LENGTH|3,MAX_LENGTH|10",
                },
            ]
        },
        "values_lists": {
            "values_lists": [
                {"code": "brands", "values": [{"code": "LONGSEE"}, {"code": "OTHER"}]}
            ]
        },
    }


def test_validate_import_draft_accepts_valid_leaf_product() -> None:
    draft = {
        "schema_version": IMPORT_DRAFT_SCHEMA,
        "products": [
            {
                "sku_seller": "LONGSEE-001",
                "category_code": "LEAF",
                "attributes": {"brand": "LONGSEE", "title": "Producto"},
            }
        ],
    }

    report = validate_import_draft(
        draft=draft,
        catalog_manifest=_manifest(),
        catalog_resources=_resources(),
        now=datetime(2026, 7, 19, 10, 30, tzinfo=timezone.utc),
    )

    assert report["summary"] == {
        "product_count": 1,
        "error_count": 0,
        "warning_count": 0,
        "valid": True,
    }
    assert report["catalog_snapshot"]["snapshot_id"] == "20260719T103000000000Z"


def test_validate_import_draft_reports_platform_rule_failures() -> None:
    draft = {
        "schema_version": IMPORT_DRAFT_SCHEMA,
        "products": [
            {
                "sku_seller": "bad sku",
                "category_code": "ROOT",
                "attributes": {"brand": "MISSING", "title": "x", "unexpected": "value"},
            },
            {
                "sku_seller": "LONGSEE-002",
                "category_code": "LEAF",
                "attributes": {"brand": "MISSING", "title": "x", "unexpected": "value"},
            },
        ],
    }

    report = validate_import_draft(
        draft=draft,
        catalog_manifest=_manifest(),
        catalog_resources=_resources(),
    )

    error_codes = {error["code"] for error in report["errors"]}
    assert report["summary"]["valid"] is False
    assert {"REGEXP", "CATEGORY_NOT_LEAF", "VALUE_NOT_ALLOWED", "MIN_LENGTH", "ATTRIBUTE_NOT_ALLOWED"} <= error_codes


def test_validate_import_draft_applies_forbidden_words_from_platform_rules() -> None:
    resources = _resources()
    resources["attributes"]["attributes"][-1]["validations"] = 'MIN_LENGTH|3,FORBIDDEN_WORDS|"blocked,forbidden"'
    draft = {
        "schema_version": IMPORT_DRAFT_SCHEMA,
        "products": [
            {
                "sku_seller": "LONGSEE-003",
                "category_code": "LEAF",
                "attributes": {"brand": "LONGSEE", "title": "Blocked title"},
            }
        ],
    }

    report = validate_import_draft(
        draft=draft,
        catalog_manifest=_manifest(),
        catalog_resources=resources,
    )

    assert any(error["code"] == "FORBIDDEN_WORD" for error in report["errors"])
