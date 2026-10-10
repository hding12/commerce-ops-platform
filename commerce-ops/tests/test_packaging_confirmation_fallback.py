from dataclasses import replace

import pytest

from commerce_ops.application import channel as ch
from commerce_ops.application.channel.services import _validate_packaging_payloads
from commerce_ops.application.contracts import InvalidArgumentError
from test_channel_services import make_content, make_member, validated_plan, t


def plan_with_support(supported=()):
    plan = validated_plan(
        packaging_id='synthetic-pack-3', packaging_version=1,
        members=(make_member(units_per_sale=3),),
        content=make_content(title='Polerón | Pack de 3 unidades',
                             description='Polerón. Presentación: Pack de 3 unidades.'),
    )
    return replace(plan, validation=ch.PlanValidation().append(ch.PlanCheck(
        check='category_schema', ok=True, checked_at=t(3),
        supported_packaging_attributes=supported,
    )))


@pytest.mark.parametrize('supported', [(), ('SALE_FORMAT',), ('UNITS_PER_PACK',), ('SALE_FORMAT', 'UNITS_PER_PACK')])
@pytest.mark.parametrize('title_field', ['title', 'family_name'])
def test_confirmation_accepts_text_fallback_with_only_supported_attributes(supported, title_field):
    plan = plan_with_support(supported)
    values = {'SALE_FORMAT': 'Pack', 'UNITS_PER_PACK': '3'}
    document = {title_field: plan.content.title}
    if supported:
        document['attributes'] = [{'id': key, 'value_name': values[key]} for key in supported]
    _validate_packaging_payloads(plan, (ch.ListingPayload(document=document),))


@pytest.mark.parametrize('document', [
    {'title': 'Polerón'},
    {'title': 'Polerón | Pack de 5 unidades'},
    {'title': 'Polerón | Pack de 3 unidades', 'attributes': [{'id': 'UNITS_PER_PACK', 'value_name': '5'}]},
    {'title': 'Polerón | Pack de 3 unidades', 'attributes': [{'id': 'UNITS_PER_PACK', 'value_name': '3'}]},
])
def test_confirmation_rejects_text_drift_and_unsupported_packaging_attributes(document):
    with pytest.raises(InvalidArgumentError):
        _validate_packaging_payloads(plan_with_support(), (ch.ListingPayload(document=document),))


def test_confirmation_still_requires_a_supported_packaging_attribute():
    plan = plan_with_support(('UNITS_PER_PACK',))
    with pytest.raises(InvalidArgumentError):
        _validate_packaging_payloads(plan, (ch.ListingPayload(document={'title': plan.content.title}),))


@pytest.mark.parametrize('validation', [
    ch.PlanValidation(),
    ch.PlanValidation().append(ch.PlanCheck(check='category_schema', ok=False, checked_at=t(3))),
])
def test_confirmation_does_not_treat_missing_category_evidence_as_unsupported(validation):
    plan = replace(plan_with_support(), validation=validation)
    with pytest.raises(InvalidArgumentError):
        _validate_packaging_payloads(plan, (ch.ListingPayload(document={'title': plan.content.title}),))
