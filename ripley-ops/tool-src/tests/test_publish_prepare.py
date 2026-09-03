from __future__ import annotations

import json
from argparse import Namespace
from datetime import datetime, timezone

from ripley_ops.commands.publish import run_prepare_cmd
from ripley_ops.core.catalog_cache import CatalogFetch
from ripley_ops.core.import_validation import validate_import_draft
from ripley_ops.core.publish_prepare import PrepareOverrides, compile_import_draft, parse_attribute_overrides
from ripley_ops.runtime.catalog_cache import save_catalog_snapshot
from ripley_ops.runtime.prepared_draft import save_prepared_draft


def _channel_input() -> dict:
    return {
        "channel": "ripley-cl",
        "product_key": "towel-set-001",
        "source_product_path": "/product-core/products/towel-set-001/product.json",
        "exported_at": "2026-07-19T12:00:00-04:00",
        "localized_texts": {
            "title": {"es-CL": "Toalla de Algodón"},
            "title_full": {"es-CL": "Juego de Toallas de Algodón"},
            "short_description": {"es-CL": "Set de toallas suaves."},
        },
        "detail_content": {
            "es-CL": {
                "pdp_summary": "Juego de toallas absorbentes.",
                "feature_bullets": ["Algodón", "Dos piezas"],
                "sections": [{"body": "Adecuadas para el uso diario."}],
            }
        },
        "channel_mappings": {
            "ripley": {
                "category_code": "LEAF",
                "sku_seller": "LONGSEE-001",
                "attributes": {
                    "Marca": "LONGSEE",
                    "imagen1": "https://cdn.example/longsee-001.jpg",
                },
            }
        },
    }


def _catalog_resources() -> dict:
    return {
        "platform_configuration": {
            "features": {"catalog": {"product_import_only_on_leaf": True}}
        },
        "hierarchies": {
            "hierarchies": [
                {"code": "ROOT", "parent_code": ""},
                {"code": "LEAF", "parent_code": "ROOT"},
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
                {"code": "categorias", "required": True, "hierarchy_code": ""},
                {"code": "Titulo", "required": True, "hierarchy_code": "", "validations": "MAX_LENGTH|100"},
                {"code": "Descripcion", "required": True, "hierarchy_code": "", "validations": "MAX_LENGTH|7000"},
                {"code": "imagen1", "required": True, "hierarchy_code": ""},
                {"code": "Marca", "required": True, "hierarchy_code": "ROOT", "values_list": "brands"},
            ]
        },
        "values_lists": {"values_lists": [{"code": "brands", "values": [{"code": "LONGSEE"}]}]},
    }


def _catalog_manifest() -> dict:
    return {"snapshot_id": "snapshot-1", "cached_at": "2026-07-19T12:00:00Z", "shop_id": 16683}


def test_compile_import_draft_uses_explicit_mapping_and_localized_content() -> None:
    draft = compile_import_draft(_channel_input())
    product = draft["products"][0]

    assert product["sku_seller"] == "LONGSEE-001"
    assert product["category_code"] == "LEAF"
    assert product["attributes"]["Titulo"] == "Juego de Toallas de Algodón"
    assert product["attributes"]["Descripcion"] == (
        "Juego de toallas absorbentes.\n- Algodón\n- Dos piezas\nAdecuadas para el uso diario."
    )
    assert product["attributes"]["Marca"] == "LONGSEE"
    assert product["attributes"]["imagen1"] == "https://cdn.example/longsee-001.jpg"


def test_compile_import_draft_cli_overrides_take_precedence() -> None:
    draft = compile_import_draft(
        _channel_input(),
        overrides=PrepareOverrides(
            category_code="LEAF-OVERRIDE",
            sku_seller="LONGSEE-OVERRIDE",
            brand_code="LONGSEE",
            image_url="https://cdn.example/override.jpg",
            attributes=parse_attribute_overrides(["Descripcion=Descripción ajustada"]),
        ),
    )
    product = draft["products"][0]

    assert product["category_code"] == "LEAF-OVERRIDE"
    assert product["sku_seller"] == "LONGSEE-OVERRIDE"
    assert product["attributes"]["Descripcion"] == "Descripción ajustada"
    assert product["attributes"]["imagen1"] == "https://cdn.example/override.jpg"


def test_prepared_draft_round_trip_is_valid_and_evidence_is_saved(tmp_path) -> None:
    draft = compile_import_draft(_channel_input())
    report = validate_import_draft(
        draft=draft,
        catalog_manifest=_catalog_manifest(),
        catalog_resources=_catalog_resources(),
    )

    paths = save_prepared_draft(
        "ripley-cl",
        "towel-set-001",
        draft,
        report,
        workspace_dir=str(tmp_path / "workspace"),
        now=datetime(2026, 7, 19, 12, 0, tzinfo=timezone.utc),
    )

    assert report["summary"]["valid"] is True
    assert paths.draft_path.exists()
    assert paths.report_path.exists()
    assert paths.latest_path.exists()


def test_publish_prepare_command_saves_validated_run(tmp_path, capsys) -> None:
    workspace = tmp_path / "workspace"
    fetch = CatalogFetch(
        manifest={
            "schema_version": "ripley-catalog-cache/v1",
            "snapshot_id": "snapshot-1",
            "cached_at": "2026-07-19T12:00:00Z",
            "store_key": "ripley-cl",
            "shop_id": 16683,
            "shop_label": "Longsee",
            "base_url": "https://ripley-prod.mirakl.net",
            "resources": {
                "account": {"file": "account.json"},
                "platform_configuration": {"file": "platform-configuration.json"},
                "hierarchies": {"file": "hierarchies.json", "count": 2},
                "attributes": {"file": "attributes.json", "count": 6},
                "values_lists": {"file": "values-lists.json", "count": 1},
                "locales": {"file": "locales.json", "count": 1},
            },
        },
        resources={
            "account.json": {"shop_id": 16683},
            "platform-configuration.json": _catalog_resources()["platform_configuration"],
            "hierarchies.json": _catalog_resources()["hierarchies"],
            "attributes.json": _catalog_resources()["attributes"],
            "values-lists.json": _catalog_resources()["values_lists"],
            "locales.json": {"locales": [{"code": "es_CL"}]},
        },
        captures={},
    )
    save_catalog_snapshot("ripley-cl", fetch, workspace_dir=str(workspace))
    input_path = tmp_path / "ripley-channel-input.json"
    input_path.write_text(json.dumps(_channel_input(), ensure_ascii=False), encoding="utf-8")

    exit_code = run_prepare_cmd(
        Namespace(
            store="ripley-cl",
            workspace_dir=str(workspace),
            input=str(input_path),
            category_code=None,
            sku_seller=None,
            brand_code=None,
            image_url=None,
            attribute=[],
            snapshot=None,
            format="json",
        )
    )

    output = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert output["validation"]["valid"] is True
    assert output["draft_path"].endswith("import-draft.json")
    assert output["validation_report_path"].endswith("validation-report.json")
