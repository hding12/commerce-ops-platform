"""Size-grid management tests use only synthetic schemas and fake HTTP."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pytest

from mercado_ops.adapters.v2 import ChannelError, MercadoChannelAdapter, UncertainTransportError
from mercado_ops.adapters.v2.transport import FakeHttpTransport, TransportFailure, TransportFailureReason


@dataclass(frozen=True)
class Account:
    channel: str = "mercado_libre"
    credential_ref: str = "fake-ref"


class TokenProvider:
    def __init__(self):
        self.refs = []

    def token_for(self, credential_ref: str) -> str:
        self.refs.append(credential_ref)
        assert credential_ref == "fake-ref"
        return "synthetic-token"


def adapter(responses=None, failures=None):
    transport = FakeHttpTransport(responses=responses or [], failures=failures or [])
    return MercadoChannelAdapter(transport=transport, token_provider=TokenProvider(), api_base_url="https://api.mercadolibre.test"), transport


def base_schema():
    return {"input": {"groups": [{"attributes": [
        {"id": "GENDER", "name": "Género", "value_type": "list", "tags": {"grid_template_required": True}, "values": [{"id": "female", "name": "Mujer"}]},
    ]}]}}


def grid_schema(kind="BODY_MEASURE"):
    return {"input": {"attributes": [
        {"id": "SIZE", "name": "Talla", "value_type": "string", "tags": {"required": True, "main_attribute_candidate": True}},
        {"id": "FILTRABLE_SIZE", "name": "Talla filtrable", "value_type": "list", "tags": {"required": True, "multivalued": True, "grid_filter": True}, "values": [{"id": "size-s", "name": "S"}, {"id": "size-m", "name": "M"}]},
        {"id": "BRAND", "name": "Marca", "value_type": "list", "tags": {"grid_filter": True, "allow_custom_value": True}, "values": [{"id": "brand-1", "name": "Marca oficial"}]},
        {"id": "CHEST_FROM", "name": "Medida inicial", "value_type": "number_unit", "tags": {"required": True, kind: True}, "units": ["cm"]},
        {"id": "CHEST_TO", "name": "Medida final", "value_type": "number_unit", "tags": {kind: True}, "units": ["cm", "in"]},
        {"id": "GARMENT_WIDTH_FROM", "name": "Ancho prenda", "value_type": "number_unit", "tags": {"required": True, "CLOTHING_MEASURE": True}, "units": ["cm"]},
    ]}}


def category_responses(schema=None, chart_search=None):
    return [
        (200, {}, {"id": "MLC158467", "settings": {"catalog_domain": "MLC-T_SHIRTS"}}),
        (200, {}, [{"id": "SIZE_GRID_ID", "tags": {"required": False}}]),
        (200, {}, {"domains": [{"domain_id": "MLC-T_SHIRTS"}]}),
        (200, {}, schema or base_schema()),
        (200, {}, grid_schema()),
        (200, {}, {"id": 77}),
        (200, {}, chart_search or {"charts": [], "paging": {"total": 0, "offset": 0, "limit": 100}}),
    ]


def test_schema_and_preview_use_official_template_ids_units_and_body_measure_only():
    client, transport = adapter(category_responses())
    schema = client.size_grid_schema(Account(), "MLC158467", template_attributes={"GENDER": "female"})
    assert schema["supported"] is True
    assert schema["template_attributes"][0]["values"] == [{"id": "female", "name": "Mujer"}]
    row_by_id = {field["id"]: field for field in schema["row_fields"]}
    assert row_by_id["GARMENT_WIDTH_FROM"]["supported_measure_types"] == ["CLOTHING_MEASURE"]

    # Use a second transport for preview, whose last two reads check the seller's existing grids.
    client, _ = adapter(category_responses() + [(200, {}, {"charts": []})])
    result = client.preview_size_grid(Account(), "MLC158467", name="Tallas tienda", template_attributes={"GENDER": "female"}, rows=[{
        "SIZE": "S", "FILTRABLE_SIZE": ["size-s"], "CHEST_FROM": {"value": 82, "unit": "cm"},
    }], measure_type="BODY_MEASURE")
    assert result["valid"] is True, result["errors"]
    assert result["seller_id"] == "77"
    row_attrs = {item["id"]: item for item in result["payload"]["rows"][0]["attributes"]}
    assert row_attrs["FILTRABLE_SIZE"]["values"][0]["id"] == "size-s"
    assert row_attrs["CHEST_FROM"]["values"][0]["struct"] == {"number": 82, "unit": "cm"}
    client, _ = adapter(category_responses() + [(200, {}, {"charts": []})])
    mixed = client.preview_size_grid(Account(), "MLC158467", name="Tallas tienda", template_attributes={"GENDER": "female"}, rows=[{
        "SIZE": "S", "FILTRABLE_SIZE": ["size-s"], "CHEST_FROM": {"value": 82, "unit": "cm"},
        "GARMENT_WIDTH_FROM": {"value": 21, "unit": "cm"},
    }], measure_type="BODY_MEASURE")
    assert any(error["code"] == "measure_field_mismatch" for error in mixed["errors"])


def test_domain_technical_specs_uses_account_credential():
    transport = FakeHttpTransport(responses=category_responses())
    provider = TokenProvider()
    client = MercadoChannelAdapter(
        transport=transport, token_provider=provider,
        api_base_url="https://api.mercadolibre.test",
    )

    client.size_grid_schema(Account(), "MLC158467", template_attributes={"GENDER": "female"})

    spec_calls = [call for call in transport.calls if call["url"].endswith("/domains/MLC-T_SHIRTS/technical_specs")]
    assert len(spec_calls) == 1
    assert spec_calls[0]["headers"].get("authorization") == "Bearer synthetic-token"
    assert provider.refs == ["fake-ref", "fake-ref", "fake-ref"]
    assert "synthetic-token" not in repr(client)


def test_missing_template_is_guided_and_does_not_invent_chest_defaults():
    client, _ = adapter(category_responses())
    schema = client.size_grid_schema(Account(), "MLC158467")
    assert schema["missing_template_attribute_ids"] == ["GENDER"]
    assert schema["row_fields"] == []
    assert schema["unsupported_reason"] == "template_selection_required"
    chart = {"id": "31", "names": {"MLC": "General"}, "domain_id": "T_SHIRTS", "site_id": "MLC", "attributes": [], "rows": []}
    client, _ = adapter(category_responses()[:4] + [(200, {}, {"id": 77}), (200, {}, {"charts": [chart], "paging": {"total": 1, "offset": 0, "limit": 100}})])
    discovered = client.discover_size_grids(Account(), "MLC158467")
    assert discovered["missing_template_attribute_ids"] == ["GENDER"]
    assert discovered["grids"][0]["grid_id"] == "31"
    assert discovered["grids"][0]["seller_id"] == "77"


def test_missing_domain_is_explicit_and_does_not_assume_chest():
    client, _ = adapter(responses=[
        (200, {}, {"id": "MLC99999", "settings": {}}),
        (200, {}, [{"id": "SIZE", "tags": {"required": True}}]),
        (200, {}, {"domains": []}),
    ])
    schema = client.size_grid_schema(Account(), "MLC99999")
    assert schema["supported"] is False
    assert schema["unsupported_reason"] == "size_grid_domain_missing"
    assert schema["row_fields"] == []


def test_official_main_attribute_schema_must_include_writable_size():
    spec = grid_schema()
    size = next(item for item in spec["input"]["attributes"] if item["id"] == "SIZE")
    size["tags"].pop("main_attribute_candidate")
    spec["input"]["attributes"].append({"id": "US_SIZE", "name": "US size", "value_type": "list", "tags": {"main_attribute_candidate": True}})
    client, _ = adapter(category_responses()[:4] + [(200, {}, spec)])
    schema = client.size_grid_schema(Account(), "MLC158467", template_attributes={"GENDER": "female"})
    assert schema["supported"] is False
    assert schema["unsupported_reason"] == "main_attribute_schema_unsupported"


def test_custom_brand_filter_is_preserved_as_explicit_text():
    client, _ = adapter(category_responses() + [(200, {}, {"charts": [], "paging": {"total": 0, "offset": 0, "limit": 100}})])
    result = client.preview_size_grid(Account(), "MLC158467", name="Guía niña", template_attributes={"GENDER": "female", "BRAND": "Genérica"}, rows=[{"SIZE": "S", "FILTRABLE_SIZE": ["size-s"], "CHEST_FROM": {"value": 80, "unit": "cm"}}], measure_type="BODY_MEASURE")
    assert result["valid"] is True
    brand = next(item for item in result["payload"]["attributes"] if item["id"] == "BRAND")
    assert brand["values"] == [{"name": "Genérica"}]


def test_grid_filter_template_attribute_is_not_duplicated_in_preview_or_duplicate_search():
    grid = grid_schema()
    grid["input"]["attributes"].insert(0, {
        "id": "GENDER", "name": "Género", "value_type": "list",
        "tags": {"grid_filter": True}, "values": [{"id": "female", "name": "Mujer"}],
    })
    responses = category_responses()[:4] + [
        (200, {}, grid), (200, {}, {"id": 77}),
        (200, {}, {"charts": [], "paging": {"total": 0, "offset": 0, "limit": 100}}),
    ]
    client, transport = adapter(responses)

    result = client.preview_size_grid(
        Account(), "MLC158467", name="Tallas tienda",
        template_attributes={"GENDER": "female"},
        rows=[{"SIZE": "S", "FILTRABLE_SIZE": ["size-s"],
               "CHEST_FROM": {"value": 82, "unit": "cm"}}],
        measure_type="BODY_MEASURE",
    )

    assert result["valid"] is True, result["errors"]
    assert [attribute["id"] for attribute in result["payload"]["attributes"]].count("GENDER") == 1
    search_body = json.loads(transport.calls[-1]["body"])
    assert [attribute["id"] for attribute in search_body["attributes"]].count("GENDER") == 1


def _tops_grid_schema(*, filtrable_type="list", filtrable_values=None):
    spec = grid_schema()
    filtrable = next(item for item in spec["input"]["attributes"] if item["id"] == "FILTRABLE_SIZE")
    filtrable["tags"] = {"required": True, "read_only": True}
    filtrable["value_type"] = filtrable_type
    filtrable["values"] = ([{"id": "4147746", "name": "26"}, {"id": "3259523", "name": "27"}]
                           if filtrable_values is None else filtrable_values)
    spec["input"]["attributes"].append({
        "id": "OTHER_READ_ONLY", "name": "Reserved list", "value_type": "list",
        "tags": {"required": True, "read_only": True},
        "values": [{"id": "reserved-1", "name": "Reserved"}],
    })
    return spec


def _tops_schema_responses():
    return category_responses()[:4] + [
        (200, {}, _tops_grid_schema()), (200, {}, {"id": 77}),
        (200, {}, {"charts": [], "paging": {"total": 0, "offset": 0, "limit": 100}}),
    ]


def test_required_readonly_filtrable_size_list_is_open_for_official_ids():
    schema_client, _ = adapter(_tops_schema_responses()[:5])

    schema = schema_client.size_grid_schema(Account(), "MLC158467", template_attributes={"GENDER": "female"})
    field = next(item for item in schema["row_fields"] if item["id"] == "FILTRABLE_SIZE")
    assert field["read_only"] is False
    assert field["values"] == [{"id": "4147746", "name": "26"}, {"id": "3259523", "name": "27"}]
    client, _ = adapter(_tops_schema_responses())
    result = client.preview_size_grid(
        Account(), "MLC158467", name="Tallas tienda",
        template_attributes={"GENDER": "female"},
        rows=[{"SIZE": "26", "FILTRABLE_SIZE": ["4147746"],
               "CHEST_FROM": {"value": 82, "unit": "cm"}}],
        measure_type="BODY_MEASURE",
    )
    assert result["valid"] is True, result["errors"]
    filtrable = next(item for item in result["payload"]["rows"][0]["attributes"]
                     if item["id"] == "FILTRABLE_SIZE")
    assert filtrable["values"] == [{"id": "4147746", "name": "26", "struct": None}]


def test_filtrable_size_requires_selection_and_other_readonly_fields_stay_blocked():
    missing_client, _ = adapter(_tops_schema_responses())
    missing = missing_client.preview_size_grid(
        Account(), "MLC158467", name="Tallas tienda",
        template_attributes={"GENDER": "female"},
        rows=[{"SIZE": "26", "CHEST_FROM": {"value": 82, "unit": "cm"}}],
        measure_type="BODY_MEASURE",
    )
    assert not missing["valid"]
    assert any(item["code"] == "row_field_required" and item["field"] == "rows[0].FILTRABLE_SIZE"
               for item in missing["errors"])

    readonly_client, _ = adapter(_tops_schema_responses())
    rejected = readonly_client.preview_size_grid(
        Account(), "MLC158467", name="Tallas tienda",
        template_attributes={"GENDER": "female"},
        rows=[{"SIZE": "26", "FILTRABLE_SIZE": ["4147746"],
               "OTHER_READ_ONLY": ["reserved-1"],
               "CHEST_FROM": {"value": 82, "unit": "cm"}}],
        measure_type="BODY_MEASURE",
    )
    assert not rejected["valid"]
    assert any(item["code"] == "row_field_unknown" and item["field"] == "rows[0].OTHER_READ_ONLY"
               for item in rejected["errors"])


@pytest.mark.parametrize(
    ("value_type", "values", "submitted"),
    [("string", [{"id": "4147746", "name": "26"}], "26"), ("list", [], ["4147746"])],
)
def test_filtrable_size_exception_requires_list_type_and_official_values(value_type, values, submitted):
    spec = _tops_grid_schema(filtrable_type=value_type, filtrable_values=values)
    responses = category_responses()[:4] + [(200, {}, spec)]
    client, _ = adapter(responses)

    schema = client.size_grid_schema(Account(), "MLC158467", template_attributes={"GENDER": "female"})
    field = next(item for item in schema["row_fields"] if item["id"] == "FILTRABLE_SIZE")
    assert field["read_only"] is True

    client, _ = adapter(category_responses()[:4] + [(200, {}, spec)])
    result = client.preview_size_grid(
        Account(), "MLC158467", name="Tallas tienda",
        template_attributes={"GENDER": "female"},
        rows=[{"SIZE": "26", "FILTRABLE_SIZE": submitted,
               "CHEST_FROM": {"value": 82, "unit": "cm"}}],
        measure_type="BODY_MEASURE",
    )
    assert not result["valid"]
    assert any(item["code"] == "row_field_read_only" and item["field"] == "rows[0].FILTRABLE_SIZE"
               for item in result["errors"])


def test_filtrable_size_rejects_value_name_without_official_id():
    client, _ = adapter(_tops_schema_responses())
    result = client.preview_size_grid(
        Account(), "MLC158467", name="Tallas tienda",
        template_attributes={"GENDER": "female"},
        rows=[{"SIZE": "26", "FILTRABLE_SIZE": ["26"],
               "CHEST_FROM": {"value": 82, "unit": "cm"}}],
        measure_type="BODY_MEASURE",
    )
    assert not result["valid"]
    assert any(item["code"] == "enum_invalid" and item["field"] == "rows[0].FILTRABLE_SIZE"
               for item in result["errors"])


def test_invalid_template_array_and_unknown_units_fail_closed():
    client, _ = adapter(category_responses())
    schema = client.size_grid_schema(Account(), "MLC158467", template_attributes={"GENDER": ["female"]})
    assert schema["validation_errors"][0]["code"] == "template_value_invalid"

    no_unit_schema = grid_schema()
    next(item for item in no_unit_schema["input"]["attributes"] if item["id"] == "CHEST_FROM").pop("units")
    client, _ = adapter([
        (200, {}, {"id": "MLC158467", "settings": {"catalog_domain": "MLC-T_SHIRTS"}}),
        (200, {}, []), (200, {}, {"domains": [{"domain_id": "MLC-T_SHIRTS"}]}),
        (200, {}, base_schema()), (200, {}, no_unit_schema),
    ])
    result = client.preview_size_grid(Account(), "MLC158467", name="Tallas", template_attributes={"GENDER": "female"}, rows=[{"SIZE": "S", "FILTRABLE_SIZE": ["size-s"], "CHEST_FROM": {"value": 82, "unit": "cm"}}], measure_type="BODY_MEASURE")
    assert any(item["code"] == "unit_schema_missing" for item in result["errors"])


def test_size_chart_search_pages_and_rejects_missing_paging():
    client, transport = adapter(responses=[
        (200, {}, {"charts": [{"id": str(index)} for index in range(1, 101)], "paging": {"total": 101, "offset": 0, "limit": 100}}),
        (200, {}, {"charts": [{"id": "101"}], "paging": {"total": 101, "offset": 100, "limit": 100}}),
    ])
    result = client._client.search_size_charts_all(domain_id="T_SHIRTS", seller_id=77, attributes=[], credential_ref="fake-ref")
    assert len(result["charts"]) == 101
    assert result["charts"][-1]["id"] == "101"
    assert [call["url"].split("offset=")[1].split("&")[0] for call in transport.calls] == ["0", "100"]

    client, _ = adapter(responses=[(200, {}, {"charts": []})])
    with pytest.raises(TransportFailure) as exc:
        client._client.search_size_charts_all(domain_id="T_SHIRTS", seller_id=77, attributes=[], credential_ref="fake-ref")
    assert exc.value.reason is TransportFailureReason.MALFORMED_RESPONSE

    client, transport = adapter(responses=[
        (200, {}, {"charts": [{"id": str(index)} for index in range(1, 101)], "paging": {"total": 101, "offset": 0, "limit": 100}}),
        (200, {}, {"charts": [{"id": "101"}], "paging": {"total": "101", "offset": 0, "limit": 100}}),
    ])
    with pytest.raises(TransportFailure):
        client._client.search_size_charts_all(domain_id="T_SHIRTS", seller_id=77, attributes=[], credential_ref="fake-ref")
    assert len(transport.calls) == 2


def test_duplicate_name_on_second_search_page_blocks_preview():
    first = {"charts": [{"id": str(index), "names": {"MLC": f"Existing {index}"}} for index in range(1, 101)], "paging": {"total": 101, "offset": 0, "limit": 100}}
    second = {"charts": [{"id": "101", "names": {"MLC": "Taken"}}], "paging": {"total": 101, "offset": 100, "limit": 100}}
    responses = category_responses(chart_search=first) + [(200, {}, second)]
    client, transport = adapter(responses)
    result = client.preview_size_grid(Account(), "MLC158467", name="taken", template_attributes={"GENDER": "female"}, rows=[{"SIZE": "S", "FILTRABLE_SIZE": ["size-s"], "CHEST_FROM": {"value": 80, "unit": "cm"}}], measure_type="BODY_MEASURE")
    assert any(item["code"] == "duplicate_name" for item in result["errors"])
    assert len(transport.calls) == 8


def test_discovery_preserves_multiple_filter_and_row_values():
    chart = {"id": "41", "names": {"MLC": "Tallas"}, "domain_id": "T_SHIRTS", "site_id": "MLC", "type": "SPECIFIC", "measure_type": "BODY_MEASURE", "attributes": [{"id": "GENDER", "values": [{"id": "female", "name": "Mujer"}, {"id": "unisex", "name": "Unisex"}]}], "rows": [{"id": "41:1", "attributes": [
        {"id": "SIZE", "values": [{"name": "S"}]},
        {"id": "FILTRABLE_SIZE", "values": [{"id": "s", "name": "S"}, {"id": "m", "name": "M"}]},
        {"id": "CHEST_FROM", "values": [{"name": "80 cm", "struct": {"number": 80, "unit": "cm"}}]},
    ]}]}
    responses = category_responses(chart_search={"charts": [chart], "paging": {"total": 1, "offset": 0, "limit": 100}})
    client, _ = adapter(responses)
    result = client.discover_size_grids(Account(), "MLC158467", template_attributes={"GENDER": "female"})
    grid = result["grids"][0]
    assert grid["seller_id"] == "77"  # seller-scoped, complete search proves ownership
    assert grid["type"] == "SPECIFIC"
    assert [item["id"] for item in grid["filters"]["GENDER"]] == ["female", "unisex"]
    assert [item["id"] for item in grid["rows"][0]["filtrable_size"]] == ["s", "m"]
    assert grid["rows"][0]["measurements"]["CHEST_FROM"][0]["struct"]["unit"] == "cm"


def test_direct_discovery_reads_public_standard_without_owner_and_never_renames_it():
    chart = {"id": "52", "names": {"MLC": "Official standard"}, "domain_id": "T_SHIRTS", "site_id": "MLC", "type": "STANDARD", "attributes": [], "rows": []}
    responses = [
        (200, {}, {"id": "MLC158467", "settings": {"catalog_domain": "MLC-T_SHIRTS"}}),
        (200, {}, []),
        (200, {}, {"id": 77}),
        (200, {}, chart),
        (200, {}, {"domains": [{"domain_id": "MLC-T_SHIRTS"}]}),
    ]
    client, transport = adapter(responses=responses)
    result = client.discover_size_grids(Account(), "MLC158467", grid_id="52")
    assert result["grids"][0]["seller_id"] is None
    assert result["grids"][0]["type"] == "STANDARD"

    client, transport = adapter(responses=[(200, {}, {"id": 77}), (200, {}, chart)])
    with pytest.raises(ChannelError):
        client.rename_size_grid(Account(), "52", name="Renamed")
    assert [call["method"] for call in transport.calls] == ["GET", "GET"]


def test_direct_specific_ownerless_grid_gets_seller_id_only_after_complete_owned_search():
    chart = {"id": "54", "names": {"MLC": "Owned specific"}, "domain_id": "T_SHIRTS", "site_id": "MLC", "type": "SPECIFIC", "attributes": [], "rows": []}
    responses = [
        (200, {}, {"id": "MLC158467", "settings": {"catalog_domain": "MLC-T_SHIRTS"}}),
        (200, {}, []),
        (200, {}, {"id": 77}),
        (200, {}, chart),
        (200, {}, {"charts": [{"id": "54"}], "paging": {"total": 1, "offset": 0, "limit": 100}}),
        (200, {}, {"domains": [{"domain_id": "MLC-T_SHIRTS"}]}),
    ]
    client, _ = adapter(responses=responses)
    result = client.discover_size_grids(Account(), "MLC158467", grid_id="54")
    assert result["grids"][0]["seller_id"] == "77"
    assert result["grids"][0]["type"] == "SPECIFIC"


@pytest.mark.parametrize("chart,search_charts,expected_code", [
    ({"seller_id": 88}, [], "size_grid_owner_mismatch"),
    ({}, [], "size_grid_owner_unverified"),
    ({}, [{"id": "53", "seller_id": 88}], "size_grid_owner_unverified"),
])
def test_direct_discovery_rejects_wrong_or_unverified_owner(chart, search_charts, expected_code):
    doc = {"id": "53", "names": {"MLC": "Synthetic"}, "domain_id": "T_SHIRTS", "site_id": "MLC", "type": "SPECIFIC", "attributes": [], "rows": [], **chart}
    responses = [
        (200, {}, {"id": "MLC158467", "settings": {"catalog_domain": "MLC-T_SHIRTS"}}),
        (200, {}, []),
        (200, {}, {"id": 77}),
        (200, {}, doc),
    ]
    if chart.get("seller_id") is None:
        responses.append((200, {}, {"charts": search_charts, "paging": {"total": len(search_charts), "offset": 0, "limit": 100}}))
    client, _ = adapter(responses=responses)
    with pytest.raises(ChannelError) as exc:
        client.discover_size_grids(Account(), "MLC158467", grid_id="53")
    assert exc.value.code == expected_code


def test_range_checks_reject_reversed_and_incompatible_units():
    def preview(rows):
        client, _ = adapter(category_responses() + [(200, {}, {"charts": [], "paging": {"total": 0, "offset": 0, "limit": 100}})])
        return client.preview_size_grid(Account(), "MLC158467", name="Tallas", template_attributes={"GENDER": "female"}, rows=rows, measure_type="BODY_MEASURE")
    base = {"SIZE": "S", "FILTRABLE_SIZE": ["size-s"], "CHEST_FROM": {"value": 82, "unit": "cm"}}
    reversed_range = preview([{**base, "CHEST_TO": {"value": 81, "unit": "cm"}}])
    assert any(item["code"] == "range_invalid" for item in reversed_range["errors"])
    mixed_units = preview([{**base, "CHEST_TO": {"value": 83, "unit": "in"}}])
    assert any(item["code"] == "range_unit_mismatch" for item in mixed_units["errors"])


def test_create_transport_unknown_is_not_retried_and_http_rejection_is_classified():
    preview = {"valid": True, "seller_id": "77", "payload": {"site_id": "MLC", "rows": [{"attributes": []}], "names": {"MLC": "Synthetic"}}}
    client, transport = adapter(failures=[TransportFailure(TransportFailureReason.TIMEOUT, "timeout", method="POST", endpoint="catalog/charts")])
    with pytest.raises(UncertainTransportError):
        client.create_size_grid(Account(), preview)
    assert len(transport.calls) == 1
    assert transport.calls[0]["method"] == "POST"

    client, transport = adapter(responses=[(422, {}, {"error": "validation_error", "message": "synthetic"})])
    with pytest.raises(ChannelError):
        client.create_size_grid(Account(), preview)
    assert len(transport.calls) == 1
    client, _ = adapter(responses=[(500, {}, {"error": "server_error"})])
    with pytest.raises(UncertainTransportError):
        client.create_size_grid(Account(), preview)


def test_create_success_reads_back_full_chart():
    created = {"id": "23"}
    full = {"id": "23", "site_id": "MLC", "domain_id": "T_SHIRTS", "names": {"MLC": "Synthetic"}, "type": "SPECIFIC", "measure_type": "BODY_MEASURE", "attributes": [{"id": "GENDER", "values": [{"id": "female", "name": "Mujer"}]}], "rows": [{"id": "23:1", "attributes": [
        {"id": "SIZE", "values": [{"name": "S"}]},
        {"id": "FILTRABLE_SIZE", "values": [{"id": "size-s", "name": "S"}, {"id": "size-m", "name": "M"}]},
        {"id": "CHEST_FROM", "values": [{"name": "80 cm", "struct": {"number": 80, "unit": "cm"}}]},
    ]}]}
    expected_row = {"attributes": [
        {"id": "SIZE", "values": [{"name": "S"}]},
        {"id": "FILTRABLE_SIZE", "values": [{"id": "size-s", "name": "S", "struct": None}, {"id": "size-m", "name": "M", "struct": None}]},
        {"id": "CHEST_FROM", "values": [{"name": "80 cm", "struct": {"number": 80, "unit": "cm"}}]},
    ]}
    owner_search = {"charts": [{"id": "23"}], "paging": {"total": 1, "offset": 0, "limit": 100}}
    client, transport = adapter(responses=[(200, {}, created), (200, {}, full), (200, {}, owner_search)])
    result = client.create_size_grid(Account(), {"valid": True, "seller_id": "77", "domain_id": "MLC-T_SHIRTS", "payload": {"site_id": "MLC", "attributes": [{"id": "GENDER", "values": [{"id": "female", "name": "Mujer"}]}], "rows": [expected_row], "names": {"MLC": "Synthetic"}, "measure_type": "BODY_MEASURE"}})
    assert result["seller_id"] == "77"
    assert result["type"] == "SPECIFIC"
    assert result["filters"]["GENDER"][0]["id"] == "female"
    assert result["rows"][0]["filtrable_size"][1]["id"] == "size-m"
    assert result["rows"][0]["measurements"]["CHEST_FROM"][0]["struct"]["number"] == 80
    assert [call["method"] for call in transport.calls] == ["POST", "GET", "POST"]

    client, transport = adapter(responses=[(200, {}, created), (404, {}, {"error": "not_found"})])
    with pytest.raises(UncertainTransportError):
        client.create_size_grid(Account(), {"valid": True, "seller_id": "77", "domain_id": "MLC-T_SHIRTS", "payload": {"site_id": "MLC", "rows": [expected_row], "names": {"MLC": "Synthetic"}}})
    assert [call["method"] for call in transport.calls] == ["POST", "GET"]


@pytest.mark.parametrize("changed_field,changed_value", [
    ("names", {"MLC": "Wrong name"}),
    ("measure_type", "CLOTHING_MEASURE"),
    ("seller_id", 88),
])
def test_create_readback_metadata_mismatch_is_uncertain(changed_field, changed_value):
    chart = {"id": "23", "site_id": "MLC", "domain_id": "T_SHIRTS", "names": {"MLC": "Synthetic"}, "measure_type": "BODY_MEASURE", "seller_id": 77, "attributes": [], "rows": [{"id": "23:1", "attributes": [{"id": "SIZE", "values": [{"name": "S"}]}]}]}
    chart[changed_field] = changed_value
    row = {"attributes": [{"id": "SIZE", "values": [{"name": "S"}]}]}
    client, transport = adapter(responses=[(200, {}, {"id": "23"}), (200, {}, chart)])
    preview = {"valid": True, "seller_id": 77, "domain_id": "MLC-T_SHIRTS", "payload": {"site_id": "MLC", "names": {"MLC": "Synthetic"}, "measure_type": "BODY_MEASURE", "attributes": [], "rows": [row]}}
    with pytest.raises(UncertainTransportError):
        client.create_size_grid(Account(), preview)
    assert [call["method"] for call in transport.calls] == ["POST", "GET"]


@pytest.mark.parametrize("failure,expected_reason", [
    (TransportFailure(TransportFailureReason.DISCONNECT, "lost", method="GET", endpoint="catalog/charts/{id}"), "disconnect"),
    (TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "bad body", method="GET", endpoint="catalog/charts/{id}"), "malformed_response"),
])
def test_create_readback_transport_failures_remain_unknown(failure, expected_reason):
    class FailReadback:
        def __init__(self): self.calls = []
        def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
            self.calls.append(method)
            if method == "GET": raise failure
            return FakeHttpTransport(responses=[(200, {}, {"id": "23"})]).request(method, url, headers=headers, body_bytes=body_bytes, timeout_seconds=timeout_seconds)
    transport = FailReadback()
    client = MercadoChannelAdapter(transport=transport, token_provider=TokenProvider(), api_base_url="https://api.mercadolibre.test")
    preview = {"valid": True, "seller_id": "77", "payload": {"site_id": "MLC", "names": {"MLC": "Synthetic"}, "rows": [{"attributes": [{"id": "SIZE", "values": [{"name": "S"}]}]}]}}
    with pytest.raises(UncertainTransportError) as exc:
        client.create_size_grid(Account(), preview)
    assert exc.value.reason.value == expected_reason
    assert transport.calls == ["POST", "GET"]


def test_rename_sends_names_only_and_unknown_result_is_not_retried():
    existing = {"id": "22", "seller_id": 77, "site_id": "MLC", "domain_id": "T_SHIRTS", "type": "SPECIFIC", "names": {"MLC": "Old"}, "rows": []}
    owner_search = {"charts": [{"id": "22", "names": {"MLC": "Old"}}], "paging": {"total": 1, "offset": 0, "limit": 100}}
    renamed_doc = {**existing, "names": {"MLC": "New"}}
    client, transport = adapter(responses=[(200, {}, {"id": 77}), (200, {}, existing), (200, {}, owner_search), (200, {}, renamed_doc), (200, {}, renamed_doc)])
    renamed = client.rename_size_grid(Account(), "22", name="New")
    assert renamed["name"] == "New"
    assert len(transport.calls) == 5
    put_body = json.loads(transport.calls[3]["body"])
    assert put_body == {"names": {"MLC": "New"}}

    class FailOnPut:
        def __init__(self):
            self.inner = FakeHttpTransport(responses=[(200, {}, {"id": 77}), (200, {}, existing), (200, {}, owner_search)])
            self.calls = []
        def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
            self.calls.append(method)
            if method == "PUT":
                raise TransportFailure(TransportFailureReason.DISCONNECT, "lost", method="PUT", endpoint="catalog/charts/{id}")
            return self.inner.request(method, url, headers=headers, body_bytes=body_bytes, timeout_seconds=timeout_seconds)
    transport = FailOnPut()
    client = MercadoChannelAdapter(transport=transport, token_provider=TokenProvider(), api_base_url="https://api.mercadolibre.test")
    with pytest.raises(UncertainTransportError):
        client.rename_size_grid(Account(), "22", name="New")
    assert transport.calls == ["GET", "GET", "POST", "PUT"]


@pytest.mark.parametrize("readback_failure,expected_reason", [
    (TransportFailure(TransportFailureReason.DISCONNECT, "lost", method="GET", endpoint="catalog/charts/{id}"), "disconnect"),
    (TransportFailure(TransportFailureReason.MALFORMED_RESPONSE, "bad body", method="GET", endpoint="catalog/charts/{id}"), "malformed_response"),
])
def test_rename_readback_transport_failures_remain_unknown_without_retry(readback_failure, expected_reason):
    existing = {"id": "22", "seller_id": 77, "site_id": "MLC", "domain_id": "T_SHIRTS", "type": "SPECIFIC", "names": {"MLC": "Old"}, "rows": []}
    owner_search = {"charts": [{"id": "22", "names": {"MLC": "Old"}}], "paging": {"total": 1, "offset": 0, "limit": 100}}
    class FailReadback:
        def __init__(self):
            self.inner = FakeHttpTransport(responses=[(200, {}, {"id": 77}), (200, {}, existing), (200, {}, owner_search), (200, {}, {"id": "22"})])
            self.calls = []
        def request(self, method, url, *, headers, body_bytes, timeout_seconds=None):
            self.calls.append(method)
            if method == "GET" and url.endswith("/catalog/charts/22") and self.calls.count("GET") == 3:
                raise readback_failure
            return self.inner.request(method, url, headers=headers, body_bytes=body_bytes, timeout_seconds=timeout_seconds)
    transport = FailReadback()
    client = MercadoChannelAdapter(transport=transport, token_provider=TokenProvider(), api_base_url="https://api.mercadolibre.test")
    with pytest.raises(UncertainTransportError) as exc:
        client.rename_size_grid(Account(), "22", name="New")
    assert exc.value.reason.value == expected_reason
    assert transport.calls == ["GET", "GET", "POST", "PUT", "GET"]


def test_rename_rejects_grid_owned_by_another_seller_before_write():
    existing = {"id": "22", "seller_id": 88, "site_id": "MLC", "domain_id": "T_SHIRTS", "type": "SPECIFIC", "names": {"MLC": "Old"}, "rows": []}
    client, transport = adapter(responses=[(200, {}, {"id": 77}), (200, {}, existing)])
    with pytest.raises(ChannelError) as exc:
        client.rename_size_grid(Account(), "22", name="New")
    assert exc.value.code == "size_grid_owner_mismatch"
    assert [call["method"] for call in transport.calls] == ["GET", "GET"]
