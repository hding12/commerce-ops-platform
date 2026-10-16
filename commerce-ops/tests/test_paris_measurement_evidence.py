"""Synthetic parser regressions for Paris free-text dimension evidence."""
from __future__ import annotations

from commerce_ops.application.channel.adapter import CategoryAttribute
from commerce_ops.application.channel.attribute_advisory import parse_advisory_output
from commerce_ops.application.channel.attribute_context_evidence import AttributeContextEvidence


def _ref(
    evidence_id: str, field: str, value: str, attribute_id: str | tuple[str, ...],
) -> AttributeContextEvidence:
    attribute_ids = (attribute_id,) if isinstance(attribute_id, str) else attribute_id
    return AttributeContextEvidence(
        evidence_id=evidence_id, source_type="product_fact", source_field=field,
        source_scope="product", source_variant_key=None, value=value,
        eligible_targets=tuple((item, "product", None) for item in attribute_ids),
    )


def _parse(attribute: CategoryAttribute, value: str, refs: tuple[AttributeContextEvidence, ...]):
    result = parse_advisory_output({
        "schema_version": "attribute-advisory.v1",
        "product_attributes": [{
            "attribute_id": attribute.attribute_id, "value": value,
            "evidence_ids": [ref.evidence_id for ref in refs], "confidence": "medium",
            "state": "suggested", "blank_reason": "",
        }],
        "variant_attributes": [], "conflicts": [],
    }, product_attributes=(attribute,), variant_attributes=(), variant_keys=(), claims=(),
       context_evidence={ref.evidence_id: ref for ref in refs},
       lenient_value_validation=True, paris_text_attribute_types=True)
    return result[0], result[1]


def test_paris_largo_and_ancho_strings_require_explicit_axis_evidence():
    largo = CategoryAttribute("LARGO", name="Largo", value_type="string", allow_custom_value=True)
    ancho = CategoryAttribute("ANCHO", name="Ancho", value_type="string", allow_custom_value=True)
    unlabelled = _ref("cx_pair", "medidas", "40 x 60 cm", ("LARGO", "ANCHO"))
    descriptive = _ref("cx_no_order", "largo y ancho", "40 x 60 cm", ("LARGO", "ANCHO"))
    labelled_length = _ref("cx_length", "Largo", "40 cm", "LARGO")
    labelled_width = _ref("cx_width", "Ancho", "60 cm", "ANCHO")

    assert _parse(largo, "40cm; 40cm", (unlabelled,))[1] == {
        "LARGO": "schema_mismatch",
    }
    assert _parse(ancho, "40cm; 40cm", (unlabelled,))[1] == {
        "ANCHO": "schema_mismatch",
    }
    assert _parse(largo, "40 cm", (descriptive,))[1] == {
        "LARGO": "schema_mismatch",
    }
    assert _parse(largo, "40 cm", (labelled_length,))[0] == {"LARGO": "40 cm"}
    assert _parse(ancho, "60cm", (labelled_width,))[0] == {"ANCHO": "60cm"}


def test_paris_dimension_text_preserves_every_composite_measurement():
    dimensions = CategoryAttribute(
        "DIMENSIONS", name="Dimensiones", value_type="string", allow_custom_value=True,
    )
    refs = (
        _ref("cx_dim_1", "medidas", "40 x 60 cm", "DIMENSIONS"),
        _ref("cx_dim_2", "medidas", "40 x 120 cm", "DIMENSIONS"),
    )

    complete = "40 x 60 cm; 40 x 120 cm"
    assert _parse(dimensions, complete, refs)[0] == {"DIMENSIONS": complete}
    assert _parse(dimensions, "40 x 60 cm", refs)[1] == {
        "DIMENSIONS": "schema_mismatch",
    }


def test_paris_axis_order_is_used_only_when_the_source_label_states_it():
    largo = CategoryAttribute("LARGO", name="Largo", value_type="string", allow_custom_value=True)
    ancho = CategoryAttribute("ANCHO", name="Ancho", value_type="string", allow_custom_value=True)
    ordered = _ref("cx_ordered", "medidas largo x ancho", "40 x 60 cm", ("LARGO", "ANCHO"))

    assert _parse(largo, "40 cm", (ordered,))[0] == {"LARGO": "40 cm"}
    assert _parse(ancho, "60 cm", (ordered,))[0] == {"ANCHO": "60 cm"}


def test_paris_measurement_guard_does_not_restrict_an_unrelated_string_attribute():
    pattern = CategoryAttribute("PATTERN", name="Diseño", value_type="string",
                                allow_custom_value=True)
    ref = _ref("cx_pattern", "pattern", "Navideño", "PATTERN")

    assert _parse(pattern, "Navideño", (ref,))[0] == {"PATTERN": "Navideño"}
