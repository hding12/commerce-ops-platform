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
