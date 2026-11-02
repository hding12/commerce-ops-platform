"""Deterministic acceptance cases for evidence scope and official values."""
import pytest
from commerce_ops.application.channel.adapter import CategoryAttribute
from commerce_ops.application.channel.attribute_evidence import EvidenceClaim
from commerce_ops.application.channel.attribute_context_evidence import AttributeContextEvidence
from commerce_ops.application.channel.attribute_advisory import parse_advisory_output
from commerce_ops.application.contracts import InvalidArgumentError


def claim(eid, value, key=None, attribute='COLOR'):
    return EvidenceClaim(eid, attribute, value, 'synthetic',
                         scope='variant' if key else 'product', variant_key=key)


def row(value, eid, key=None, attribute='COLOR'):
    result = dict(attribute_id=attribute, value=value, evidence_ids=[eid],
                  confidence='high', state='suggested', blank_reason='')
    if key: result['variant_key'] = key
    return result


def payload(products=(), variants=(), conflicts=()):
    return dict(schema_version='attribute-advisory.v1', product_attributes=list(products),
                variant_attributes=list(variants), conflicts=list(conflicts))


def test_variant_evidence_cannot_supply_another_sku_color():
    attrs = [CategoryAttribute('COLOR', allow_variations=True, domain=('Rojo','Azul'))]
    claims = [claim('e-red','Rojo','v-red'), claim('e-blue','Azul','v-blue')]
    data = payload(variants=[row('Azul','e-blue','v-red'), row('Azul','e-blue','v-blue')])
    with pytest.raises(InvalidArgumentError):
        parse_advisory_output(data, product_attributes=[], variant_attributes=attrs,
                              variant_keys=['v-red','v-blue'], claims=claims)


def test_same_color_sizes_and_reordered_output_are_valid():
    attrs = [CategoryAttribute('COLOR', allow_variations=True, domain=('rojo',))]
    claims = [claim('e-s','Rojo','v-s'), claim('e-m','Rojo','v-m')]
    data = payload(variants=[row('rojo','e-m','v-m'), row('rojo','e-s','v-s')])
    _, _, values, _ = parse_advisory_output(data, product_attributes=[], variant_attributes=attrs,
                                           variant_keys=['v-s','v-m'], claims=claims)
    assert values == {'v-s': {'COLOR':'rojo'}, 'v-m': {'COLOR':'rojo'}}


@pytest.mark.parametrize('value_type,custom,accepted', [
    ('list',True,True), ('string',True,True),
    ('string',False,False), ('list',False,False),
])
def test_custom_string_and_official_list_have_distinct_rules(value_type, custom, accepted):
    attr = CategoryAttribute('COLOR', domain=('Rojo',), value_type=value_type, allow_custom_value=custom)
    data = payload(products=[row('Beige','e-beige')])
    kwargs = dict(product_attributes=[attr], variant_attributes=[], variant_keys=[], claims=[claim('e-beige','Beige')])
    if accepted:
        assert parse_advisory_output(data, **kwargs)[0] == {'COLOR':'Beige'}
    else:
        with pytest.raises(InvalidArgumentError): parse_advisory_output(data, **kwargs)


def test_conflicting_claims_force_blank_even_if_model_chooses_a_side():
    attr = CategoryAttribute('COLOR', domain=('Rojo','Azul'))
    data = payload(products=[row('Rojo','e-red')])
    values, missing, _, _ = parse_advisory_output(data, product_attributes=[attr], variant_attributes=[],
        variant_keys=[], claims=[claim('e-red','Rojo'),claim('e-blue','Azul')])
    assert not values
    assert missing == {'COLOR':'conflicting_evidence'}


def test_fabricated_conflict_cannot_reference_another_field():
    attr = CategoryAttribute('GENDER', domain=('Mujer','Hombre'))
    data = payload(products=[row('Mujer','e-g',attribute='GENDER')], conflicts=[dict(
        attribute_id='GENDER', scope='product', variant_key='', evidence_ids=['e-red','e-blue'],
        state='unresolved', resolution_needed='user_confirmation')])
    with pytest.raises(InvalidArgumentError):
        parse_advisory_output(data, product_attributes=[attr], variant_attributes=[], variant_keys=[],
            claims=[claim('e-g','Mujer',attribute='GENDER'),claim('e-red','Rojo'),claim('e-blue','Azul')])

@pytest.mark.parametrize('refs,accepted', [(['e-red','e-blue'],True),(['e-red','e-forged'],False),(['e-red'],False)])
def test_blank_conflict_can_cite_verified_contradictory_evidence(refs, accepted):
    attr=CategoryAttribute('COLOR')
    data=payload(products=[dict(attribute_id='COLOR',value='',evidence_ids=refs,
        confidence='none',state='blank',blank_reason='conflicting_evidence')])
    kwargs=dict(product_attributes=[attr],variant_attributes=[],variant_keys=[],
                claims=[claim('e-red','Rojo'),claim('e-blue','Azul')])
    if accepted:
        assert parse_advisory_output(data,**kwargs)[:2]==({},{'COLOR':'conflicting_evidence'})
    else:
        with pytest.raises(InvalidArgumentError):parse_advisory_output(data,**kwargs)


def test_visual_ref_is_confined_to_its_allowlisted_variant_subject():
    attrs = [CategoryAttribute("PATTERN", allow_variations=True, value_type="string",
                               allow_custom_value=True)]
    data = payload(variants=[row("Rayas", "ve_pattern_v1", "v1", "PATTERN"),
                             dict(attribute_id="PATTERN", variant_key="v2", value="",
                                  evidence_ids=[], confidence="none", state="blank",
                                  blank_reason="no_evidence")])
    _, _, values, _ = parse_advisory_output(
        data, product_attributes=[], variant_attributes=attrs, variant_keys=["v1", "v2"],
        claims=[], variant_allowed_by_key={"v1": ["PATTERN"], "v2": ["PATTERN"]},
        visual_evidence={"ve_pattern_v1": ("PATTERN", "variant", "v1")},
    )
    assert values == {"v1": {"PATTERN": "Rayas"}}

    forged = payload(variants=[row("Rayas", "ve_pattern_v1", "v2", "PATTERN"),
                               dict(attribute_id="PATTERN", variant_key="v1", value="",
                                    evidence_ids=[], confidence="none", state="blank",
                                    blank_reason="no_evidence")])
    with pytest.raises(InvalidArgumentError):
        parse_advisory_output(
            forged, product_attributes=[], variant_attributes=attrs, variant_keys=["v1", "v2"],
            claims=[], variant_allowed_by_key={"v1": ["PATTERN"], "v2": ["PATTERN"]},
            visual_evidence={"ve_pattern_v1": ("PATTERN", "variant", "v1")},
        )


def test_visual_refs_cannot_support_gender_or_override_same_subject_text():
    attrs = [CategoryAttribute("PATTERN", allow_variations=True, value_type="string",
                               allow_custom_value=True)]
    with pytest.raises(InvalidArgumentError):
        parse_advisory_output(payload(), product_attributes=[], variant_attributes=attrs,
            variant_keys=["v1"], claims=[], visual_evidence={
                "ve_gender": ("GENDER", "variant", "v1")})

    data = payload(variants=[row("Rayas", "ve_pattern_v1", "v1", "PATTERN")])
    with pytest.raises(InvalidArgumentError):
        parse_advisory_output(data, product_attributes=[], variant_attributes=attrs,
            variant_keys=["v1"], claims=[claim("e-text", "Flores", "v1", "PATTERN")],
            visual_evidence={"ve_pattern_v1": ("PATTERN", "variant", "v1")})


def test_product_context_evidence_cannot_be_reused_for_variant_target():
    context_ref = AttributeContextEvidence(
        evidence_id="cx_product_title", source_type="product_name", source_field="product_name",
        source_scope="product", source_variant_key=None, value="Mujer polera",
        eligible_targets=(("GENDER", "product", None),),
    )
    proposal = payload(
        products=[dict(attribute_id="GENDER", value="", evidence_ids=[], confidence="none",
                       state="blank", blank_reason="no_evidence")],
        variants=[dict(attribute_id="GENDER", variant_key="v1", value="Mujer",
                        evidence_ids=[context_ref.evidence_id], confidence="medium",
                        state="suggested", blank_reason="")],
    )
    with pytest.raises(InvalidArgumentError) as exc:
        parse_advisory_output(
            proposal, product_attributes=(CategoryAttribute("GENDER", domain=("Mujer", "Hombre")),),
            variant_attributes=(CategoryAttribute("GENDER", allow_variations=True,
                                                  domain=("Mujer", "Hombre")),),
            variant_keys=("v1",), claims=(), variant_allowed_by_key={"v1": ("GENDER",)},
            context_evidence={context_ref.evidence_id: context_ref},
        )
    assert exc.value.details["reason"] == "evidence_scope_mismatch"


def test_unfamiliar_official_visual_attribute_is_schema_addressable():
    attr = CategoryAttribute("SURFACE_FINISH", value_type="string", allow_custom_value=True)
    data = payload(products=[row("Brillante", "ve_finish", attribute="SURFACE_FINISH")])
    values, _, _, _ = parse_advisory_output(
        data, product_attributes=[attr], variant_attributes=[], variant_keys=[], claims=[],
        visual_evidence={"ve_finish": ("SURFACE_FINISH", "product", None)},
    )
    assert values == {"SURFACE_FINISH": "Brillante"}


def test_number_unit_accepts_exact_measurement_from_general_fact_context():
    attr = CategoryAttribute("PACKAGE_WIDTH", value_type="number_unit", allowed_units=("cm",))
    evidence = AttributeContextEvidence(
        "cx_largo", "product_fact", "largo", "product", None, "Largo: 82 cm",
        (("PACKAGE_WIDTH", "product", None),),
    )
    data = payload(products=[dict(attribute_id="PACKAGE_WIDTH", value="82 cm",
        evidence_ids=["cx_largo"], confidence="medium", state="suggested", blank_reason="")])
    values, _, _, _ = parse_advisory_output(
        data, product_attributes=[attr], variant_attributes=[], variant_keys=[], claims=[],
        context_evidence={"cx_largo": evidence},
    )
    assert values == {"PACKAGE_WIDTH": "82 cm"}

    fabricated = payload(products=[dict(attribute_id="PACKAGE_WIDTH", value="83 cm",
        evidence_ids=["cx_largo"], confidence="medium", state="suggested", blank_reason="")])
    values, missing, _, _ = parse_advisory_output(
        fabricated, product_attributes=[attr], variant_attributes=[], variant_keys=[], claims=[],
        context_evidence={"cx_largo": evidence}, lenient_value_validation=True,
    )
    assert values == {} and missing == {"PACKAGE_WIDTH": "schema_mismatch"}


def test_lenient_mode_preserves_valid_rows_and_reports_missing_target():
    attrs = [CategoryAttribute("SURFACE_FINISH", value_type="string", allow_custom_value=True),
             CategoryAttribute("FASTENER_TYPE", value_type="string", allow_custom_value=True)]
    claims = [claim("e-finish", "Brillante", attribute="SURFACE_FINISH")]
    parsed = parse_advisory_output(payload(products=[row("Brillante", "e-finish",
                                                           attribute="SURFACE_FINISH")]),
        product_attributes=attrs, variant_attributes=[], variant_keys=[], claims=claims,
        lenient_value_validation=True)

    assert parsed[0] == {"SURFACE_FINISH": "Brillante"}
    assert parsed[1] == {"FASTENER_TYPE": "model_output_missing"}


def test_lenient_mode_blanks_repeated_ordinary_attribute_without_dropping_others():
    attrs = [CategoryAttribute("SURFACE_FINISH", value_type="string", allow_custom_value=True),
             CategoryAttribute("FASTENER_TYPE", value_type="string", allow_custom_value=True)]
    claims = [claim("e-finish", "Brillante", attribute="SURFACE_FINISH"),
              claim("e-fastener", "Botón", attribute="FASTENER_TYPE")]
    parsed = parse_advisory_output(payload(products=[
        row("Brillante", "e-finish", attribute="SURFACE_FINISH"),
        row("Botón", "e-fastener", attribute="FASTENER_TYPE"),
        row("Cierre", "e-fastener", attribute="FASTENER_TYPE"),
    ]), product_attributes=attrs, variant_attributes=[], variant_keys=[], claims=claims,
        lenient_value_validation=True)

    assert parsed[0] == {"SURFACE_FINISH": "Brillante"}
    assert parsed[1] == {"FASTENER_TYPE": "model_output_duplicate"}


def test_lenient_mode_blanks_illegal_or_wrong_scope_rows_without_losing_valid_rows():
    attr = CategoryAttribute("FASTENER_TYPE", domain=("Botón",), allow_custom_value=False)
    finish = CategoryAttribute("SURFACE_FINISH", value_type="string", allow_custom_value=True)
    parsed = parse_advisory_output(payload(products=[
            row("Cierre", "e-fastener", attribute="FASTENER_TYPE"),
            row("Brillante", "e-forged", attribute="SURFACE_FINISH"),
        ]), product_attributes=[attr, finish], variant_attributes=[], variant_keys=[],
        claims=[claim("e-fastener", "Cierre", attribute="FASTENER_TYPE"),
               claim("e-real-finish", "Brillante", attribute="SURFACE_FINISH")],
        lenient_value_validation=True)
    assert parsed[:2] == ({}, {"FASTENER_TYPE": "schema_mismatch",
                               "SURFACE_FINISH": "model_output_invalid"})

    wrong_scope = CategoryAttribute("COLOR", allow_variations=True,
                                    value_type="string", allow_custom_value=True)
    variant_proposal = payload(variants=[row("Rojo", "e-other", "v-a", "COLOR"),
        dict(attribute_id="COLOR", variant_key="v-b", value="Azul",
             evidence_ids=["e-b"], confidence="high", state="suggested", blank_reason="")])
    variant_parsed = parse_advisory_output(variant_proposal, product_attributes=[],
        variant_attributes=[wrong_scope], variant_keys=["v-a", "v-b"],
        claims=[claim("e-other", "Rojo", attribute="COLOR"),
                claim("e-b", "Azul", "v-b", "COLOR")], lenient_value_validation=True)
    assert variant_parsed[2] == {"v-b": {"COLOR": "Azul"}}
    assert variant_parsed[3] == {"v-a": {"COLOR": "model_output_invalid"}}


def test_legacy_strict_mode_still_rejects_missing_target_row():
    attrs = [CategoryAttribute("SURFACE_FINISH", value_type="string", allow_custom_value=True),
             CategoryAttribute("FASTENER_TYPE", value_type="string", allow_custom_value=True)]
    with pytest.raises(InvalidArgumentError) as error:
        parse_advisory_output(payload(products=[row("Brillante", "e-finish",
                                                       attribute="SURFACE_FINISH")]),
            product_attributes=attrs, variant_attributes=[], variant_keys=[],
            claims=[claim("e-finish", "Brillante", attribute="SURFACE_FINISH")])
    assert error.value.details["reason"] == "unknown_or_missing_attribute"


def test_partial_output_keeps_context_review_metadata_for_valid_rows_only():
    pattern = CategoryAttribute("PATTERN_NAME", value_type="string", allow_custom_value=True)
    gender = CategoryAttribute("GENDER", domain=("Mujer", "Hombre"))
    ref = AttributeContextEvidence(
        "cx_pattern", "product_fact", "tema", "product", None, "Flores",
        (("PATTERN_NAME", "product", None),),
    )
    review = {"product": set(), "variant": {}}
    parsed = parse_advisory_output(payload(products=[{
            "attribute_id": "PATTERN_NAME", "value": "Flores", "evidence_ids": ["cx_pattern"],
            "confidence": "medium", "state": "suggested", "blank_reason": "",
        }]), product_attributes=[pattern, gender], variant_attributes=[], variant_keys=[],
        claims=[], context_evidence={"cx_pattern": ref}, metadata_collector=review,
        lenient_value_validation=True)

    assert parsed[0] == {"PATTERN_NAME": "Flores"}
    assert parsed[1] == {"GENDER": "model_output_missing"}
    assert review == {"product": {"PATTERN_NAME"}, "variant": {}}


def test_invalid_recognizable_conflict_blanks_only_its_target():
    color = CategoryAttribute("COLOR", domain=("Rojo", "Azul"))
    pattern = CategoryAttribute("PATTERN", value_type="string", allow_custom_value=True)
    claims = [claim("e-red", "Rojo"), claim("e-blue", "Azul"),
              claim("e-pattern", "Rayas", attribute="PATTERN")]
    proposal = payload(products=[row("Rojo", "e-red"),
                                 row("Rayas", "e-pattern", attribute="PATTERN")], conflicts=[{
        "attribute_id": "COLOR", "scope": "product", "variant_key": "",
        "evidence_ids": ["e-red", "e-unavailable"], "state": "unresolved",
        "resolution_needed": "user_confirmation",
    }])

    parsed = parse_advisory_output(proposal, product_attributes=[color, pattern],
        variant_attributes=[], variant_keys=[], claims=claims, lenient_value_validation=True)

    assert parsed[:2] == ({"PATTERN": "Rayas"}, {"COLOR": "model_output_invalid"})

    proposal["conflicts"][0]["attribute_id"] = "UNKNOWN"
    with pytest.raises(InvalidArgumentError):
        parse_advisory_output(proposal, product_attributes=[color, pattern],
            variant_attributes=[], variant_keys=[], claims=claims, lenient_value_validation=True)


def test_prompts_request_full_targets_and_do_not_require_single_field_uniqueness():
    from commerce_ops.application.channel.attribute_advisory import CONTEXT_TEXT_PROMPT

    assert "逐一尝试 request 列出的每个目标" in CONTEXT_TEXT_PROMPT
    assert "不对任何单一字段强求唯一" in CONTEXT_TEXT_PROMPT
    assert "eligible_targets 内的多个目标重复引用同一 evidence_id" in CONTEXT_TEXT_PROMPT
    assert "每个目标的建议只选择一条证据路径" in CONTEXT_TEXT_PROMPT
    assert "context_evidence 或与目标完全匹配的 visual_evidence" in CONTEXT_TEXT_PROMPT


def test_lenient_domain_rejection_preserves_only_safe_variant_review_text():
    attr = CategoryAttribute("SIZE", value_type="string", allow_variations=True, domain=("S", "M", "L"))
    data = payload(variants=[dict(variant_key="variant-red", attribute_id="SIZE",
        value="XXXL", evidence_ids=["e-size"], confidence="medium", state="suggested", blank_reason="")])
    metadata = {}
    parsed = parse_advisory_output(data, product_attributes=[], variant_attributes=[attr],
        variant_keys=["variant-red"], claims=[claim("e-size", "XXXL", key="variant-red", attribute="SIZE")],
        lenient_value_validation=True, metadata_collector=metadata)
    assert parsed[2] == {}
    assert parsed[3] == {"variant-red": {"SIZE": "model_output_invalid"}}
    assert metadata["rejected_variant_suggestions"] == {"variant-red": {
        "SIZE": {"value": "XXXL", "reason": "model_output_invalid"}}}


@pytest.mark.parametrize("candidate,safe", [("XXXL", True), ("X" * 2001, False), ("XXX\nL", False), ("XXX\x00L", False)])
def test_no_evidence_domain_candidate_is_review_only(candidate, safe):
    attr = CategoryAttribute("SIZE", value_type="string", allow_variations=True, domain=("S", "M", "L"))
    data = payload(variants=[dict(variant_key="STD", attribute_id="SIZE", value=candidate,
        evidence_ids=[], confidence="medium", state="suggested", blank_reason="")])
    metadata = {}
    parsed = parse_advisory_output(data, product_attributes=[], variant_attributes=[attr],
        variant_keys=["STD"], claims=[], lenient_value_validation=True, metadata_collector=metadata)
    assert parsed[2] == {}
    assert parsed[3] == {"STD": {"SIZE": "model_output_invalid"}}
    assert metadata.get("rejected_variant_suggestions", {}) == ({"STD": {"SIZE": {
        "value": "XXXL", "reason": "model_output_invalid"}}} if safe else {})
