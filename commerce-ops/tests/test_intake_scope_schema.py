from copy import deepcopy

from core.product_types import load_builtin_catalog
from core.v2.enums import FieldScope
from commerce_ops.application.ai.validation import PureSchemaValidator, validate_schema_structure
from commerce_ops.application.intake.generic_adapter import build_generic_definition
from commerce_ops.application.intake.normalization import normalize_intake_output
from commerce_ops.application.intake.schema_contract import scoped_proposal_schema
from commerce_ops.application.intake.workflow_ai import INTAKE_PROPOSAL_SCHEMA


def test_scope_enums_come_from_exact_definition_without_mutating_base():
    before = deepcopy(INTAKE_PROPOSAL_SCHEMA)
    registry = load_builtin_catalog()
    for key in registry.type_keys():
        definition = registry.require(key, registry.versions(key)[-1])
        schema, contract = scoped_proposal_schema(INTAKE_PROPOSAL_SCHEMA, definition)
        validate_schema_structure(schema)
        root = schema['properties']
        style = root['styles']['items']['properties']
        variant = style['variants']['items']['properties']
        for scope, node, field in ((FieldScope.PRODUCT, root, 'product_fields'),
                                  (FieldScope.STYLE, style, 'fields'),
                                  (FieldScope.VARIANT, variant, 'fields')):
            expected = sorted(f.field_key for f in definition.fields
                              if any(p.scope == scope for p in f.scope_policies))
            assert node[field]['items']['properties']['field_key']['enum'] == expected
            assert [f['field_key'] for f in contract[scope.value]] == expected
    assert INTAKE_PROPOSAL_SCHEMA == before


def test_absent_dimension_is_omitted_but_malformed_present_dimension_rejected():
    data = {'name_es': 'Producto', 'product_key_candidate': 'producto',
            'styles': [{'style_id': 's1', 'name_es': 'Default',
                        'variants': [{'variant_id': 'v1', 'review_name': 'Rojo',
                                      'color': None, 'size': {'code': 'm'}}]}]}
    normalized, _ = normalize_intake_output(value=data, schema=INTAKE_PROPOSAL_SCHEMA)
    variant = normalized['styles'][0]['variants'][0]
    assert 'color' not in variant
    issues = PureSchemaValidator().validate(value=normalized, schema=INTAKE_PROPOSAL_SCHEMA)
    assert any(i.field.endswith('size.label_es') for i in issues)
    variant['size']['label_es'] = 'M'
    assert PureSchemaValidator().validate(value=normalized, schema=INTAKE_PROPOSAL_SCHEMA) == []


def test_production_resolver_scopes_each_container_and_keeps_input():
    from commerce_ops.application.ai.contracts import AiRunRequest
    from commerce_ops.cli.intake_settings import load_intake_product_types
    from commerce_ops.infrastructure.intake import ConfiguredIntakeGenerationResolver
    from test_intake_generic_adapter import _production_settings
    registry = load_intake_product_types()
    settings = _production_settings()
    resolver = ConfiguredIntakeGenerationResolver(settings, product_types=registry)
    request = AiRunRequest(run_id='scoped-run', profile=settings.profile, prompt=settings.prompt,
                           schema=INTAKE_PROPOSAL_SCHEMA, context={'marker': 'synthetic'}, media=())
    scoped = resolver.build_target_request(request, 'leggings', registry.versions('leggings')[-1])
    assert scoped.context['marker'] == 'synthetic'
    assert 'target_scope_contract' in scoped.context
    assert 'target_scope_contract' not in request.context
    root = scoped.schema['properties']
    assert root['product_fields']['items']['properties']['field_key']['enum'] == [
        field['field_key'] for field in scoped.context['target_scope_contract']['product']]
    assert root['styles']['items']['properties']['variants']['items']['properties']['fields']['items']['properties']['field_key']['enum'] == [
        field['field_key'] for field in scoped.context['target_scope_contract']['variant']]
    assert 'Contrato obligatorio por contenedor' in scoped.prompt
    assert 'target_scope_contract' in scoped.prompt
    assert '"allowed_empty_states"' not in scoped.prompt  # 合同仅在 context 传一次。


def test_reviewable_key_does_not_discard_unknown_fact_but_other_enums_stay_strict():
    from commerce_ops.application.intake.schema_contract import IntakeReviewableSchemaValidator
    definition = build_generic_definition(product_type_key='ai-unclassified', name_es='General',
                                          name_zh='通用', sku_category_code='GNR')
    schema, _ = scoped_proposal_schema(INTAKE_PROPOSAL_SCHEMA, definition)
    value = {'name_es': 'Producto', 'product_key_candidate': 'producto', 'styles': [],
             'product_fields': [{'field_key': 'unknown_fact', 'value': {'state': 'unset'},
                                 'label_zh': '待整理', 'explanation_zh': '原事实', 'confidence': 'high'}]}
    original = deepcopy(value)
    assert IntakeReviewableSchemaValidator().validate(value=value, schema=schema) == []
    assert value == original
    value['product_fields'][0]['confidence'] = 'invented'
    assert IntakeReviewableSchemaValidator().validate(value=value, schema=schema)


def test_unknown_model_fact_reaches_review_but_cannot_pass_definition_validation():
    from test_intake_type_defaults import _Provider, _proposal, _resolver, _started, _request, _context, T0
    from commerce_ops.application.intake.contracts import IntakeSessionStatus, PENDING_PRODUCT_TYPE_KEY
    from commerce_ops.cli.intake_settings import load_intake_product_types
    from commerce_ops.infrastructure.intake import IntakeProposalValidationAdapter
    data = _proposal(candidate='categoria-nueva')
    data['product_fields'] = [{'field_key': 'unknown_fact',
                              'value': {'state': 'value', 'value': {'locale': 'es-CL', 'value': 'Dato sintético'}},
                              'label_zh': '未知附加事实', 'explanation_zh': '保留供审核', 'confidence': 'high'}]
    resolver, settings = _resolver()
    _, workflow, running, profile = _started(_Provider([data]), resolver)
    done = workflow.complete(session_id=running.session_id, expected_version=running.version,
                             context=_context(), request=resolver.build_target_request(
                                 _request(profile), PENDING_PRODUCT_TYPE_KEY,
                                 settings.adapter_version_for(PENDING_PRODUCT_TYPE_KEY)),
                             product_type_key=PENDING_PRODUCT_TYPE_KEY,
                             adapter_version=settings.adapter_version_for(PENDING_PRODUCT_TYPE_KEY), at=T0)
    assert done.status is IntakeSessionStatus.REVIEW
    assert done.proposal.product_fields[0].field_key == 'unknown_fact'
    validator = IntakeProposalValidationAdapter(product_types=load_intake_product_types())
    assert 'unknown_field' in validator.validate_proposal(done.proposal).errors
