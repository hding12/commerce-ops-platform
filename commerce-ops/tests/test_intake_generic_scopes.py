"""通用适配器版本作用域与消费路径定向测试。"""

from __future__ import annotations

from core.product_types import FieldType, load_builtin_catalog
from core.v2.enums import FieldScope, FieldState
from core.v2.serialization import product_to_dict
from runtime.v2_product_store import decode_product_revision_documents

from commerce_ops.application.intake.codec import decode_session, encode_session
from commerce_ops.application.intake.generic_adapter import (
    GENERIC_ADAPTER_VERSION,
    GENERIC_ADAPTER_VERSION_V2,
    GENERIC_LEGACY_ADAPTER_VERSION,
    build_generic_definition,
    build_generic_definition_v1,
    build_generic_definition_v2,
    build_intake_product_types,
    is_generic_product_type,
)
from test_intake_compile import (
    DraftStyle,
    compile_ok,
    pfield,
    pproposal,
    pvariant,
    session,
)


def _generic_kwargs() -> dict[str, str]:
    return {
        "product_type_key": "scoped-generic",
        "name_es": "Genérico",
        "name_zh": "通用",
        "sku_category_code": "SGN",
    }


def test_generic_registry_loads_both_versions_without_formal_expansion() -> None:
    registry = build_intake_product_types(load_builtin_catalog())
    assert registry.versions("alfombras") == ("0.1.0", "0.2.0", "0.3.0")
    assert registry.versions("ai-unclassified") == ("0.1.0", "0.2.0", "0.3.0")
    for version in (GENERIC_LEGACY_ADAPTER_VERSION, GENERIC_ADAPTER_VERSION_V2,
                    GENERIC_ADAPTER_VERSION):
        assert is_generic_product_type(registry.require("alfombras", version))
    for key in load_builtin_catalog().type_keys():
        assert registry.versions(key) == load_builtin_catalog().versions(key)
        assert registry.get(key, GENERIC_ADAPTER_VERSION) is None


def test_generic_scope_whitelist_keeps_legacy_product_only() -> None:
    legacy = build_generic_definition_v1(**_generic_kwargs())
    historical = build_generic_definition_v2(**_generic_kwargs())
    current = build_generic_definition(**_generic_kwargs())
    assert current.adapter_version == "0.3.0"
    assert historical.adapter_version == "0.2.0"

    for definition, expected_by_key in (
        (legacy, {"categoria": (FieldScope.PRODUCT,)}),
        (historical, None),
        (current, None),
    ):
        for field in definition.fields:
            assert field.field_type is FieldType.TEXT
            scopes = tuple(policy.scope for policy in field.scope_policies)
            expected = (
                expected_by_key.get(field.field_key, (FieldScope.PRODUCT,))
                if expected_by_key else (
                    (FieldScope.PRODUCT,)
                    if field.field_key == "categoria"
                    else (FieldScope.PRODUCT, FieldScope.STYLE, FieldScope.VARIANT)
                )
            )
            assert scopes == expected
            assert all(
                not policy.required and FieldState.UNSET in policy.allowed_states
                for policy in field.scope_policies
            )


def _scoped_proposal():
    return pproposal(
        product_type_key="alfombras",
        adapter_version=GENERIC_ADAPTER_VERSION,
        product_fields=(
            pfield("categoria", {"state": "value", "value": {
                "locale": "es-CL", "value": "Alfombra"}}),
        ),
        styles=(DraftStyle(
            style_id="st_1",
            name_es="Único",
            fields=(pfield("estructura", {"state": "value", "value": {
                "locale": "es-CL", "value": "tejida"}}),),
            variants=(
                pvariant(
                    fields=(
                        pfield("material", {"state": "value", "value": {
                            "locale": "es-CL", "value": "algodón"}}),
                        pfield("color", {"state": "value", "value": {
                            "locale": "es-CL", "value": "azul marino"}}),
                    ),
                ),
                pvariant(
                    variant_id="va_2",
                    review_name="Rojo / L",
                    size="l",
                    hero=("h_0002",),
                    detail=("d_0002",),
                    fields=(pfield("material", {"state": "value", "value": {
                        "locale": "es-CL", "value": "algodón"}}),),
                ),
            ),
        ),),
    )


def test_compile_and_codecs_preserve_style_variant_generic_facts() -> None:
    proposal = _scoped_proposal()
    review = session(proposal=proposal)
    prepared = compile_ok(
        proposal=proposal,
        review=review,
        product_types=build_intake_product_types(load_builtin_catalog()),
    )

    document = product_to_dict(prepared.apply_request.product)
    assert document["fields"]["categoria"]["value"]["value"] == "Alfombra"
    assert document["styles"][0]["fields"]["estructura"]["value"]["value"] == "tejida"
    assert document["styles"][0]["variants"][0]["fields"]["material"]["value"]["value"] == "algodón"
    assert document["styles"][0]["variants"][0]["fields"]["color"]["value"]["value"] == "azul marino"
    # Plain colour text is explanatory fact only; SKU identity remains the
    # controlled dimension supplied by the review/identity plan.
    assert prepared.apply_request.sku_request.variants[0].basis.color == "rojo"

    decoded_product = decode_product_revision_documents(
        prepared.apply_request.snapshot.product_json,
        prepared.apply_request.snapshot.media_manifest_json,
    )
    assert product_to_dict(decoded_product) == document

    encoded_session = encode_session(review)
    decoded_session = decode_session(encoded_session)
    assert decoded_session.proposal is not None
    assert decoded_session.proposal.styles[0].fields[0].field_key == "estructura"
    assert decoded_session.proposal.styles[0].variants[0].fields[0].field_key == "material"
    assert decoded_session.proposal.styles[0].fields == proposal.styles[0].fields
    assert decoded_session.proposal.styles[0].variants[0].fields == proposal.styles[0].variants[0].fields
