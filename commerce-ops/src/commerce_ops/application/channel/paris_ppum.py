"""Admin-only missing PPUM repair; never infer weight, volume or arbitrary attributes."""
from decimal import Decimal, InvalidOperation
from commerce_ops.application.contracts import InvalidStateError

CONTENT = '55f89760-6734-11f0-8258-12b398f7fa41'
UNIT = '56020dc2-6734-11f0-8258-12b398f7fa41'
COUNT = '56022f87-6734-11f0-8258-12b398f7fa41'
UNIT_EACH = 'd7b6fcd8-6803-11f0-b960-12b398f7fa41'


def missing_ppum(snapshot, units):
    if type(units) is not int or units != 1 or snapshot.get('public_contract') != 'v2':
        raise InvalidStateError('PPUM repair requires a proven single-unit public listing')
    schemas = snapshot['schema']['product']
    fields = {a['id']: a for a in schemas}
    if len(fields) != len(schemas):
        raise InvalidStateError('ambiguous PPUM schema')
    expected = {CONTENT: '1', COUNT: str(units), UNIT: UNIT_EACH}
    existing = {a['id']: a for a in snapshot['product']['attributes']}
    additions = []
    for aid, value in expected.items():
        field = fields.get(aid)
        if not field or field.get('read_only') is not False:
            raise InvalidStateError('PPUM attribute write permission is unproven')
        if aid == UNIT:
            if str(field.get('type')).casefold() != 'list' or not any(o.get('id') == value for o in field.get('options', [])):
                raise InvalidStateError('PPUM unit is not a current official option')
        elif str(field.get('type')).casefold() != 'number':
            raise InvalidStateError('PPUM numeric schema changed')
        if aid in existing:
            current = existing[aid].get('optionId') or existing[aid].get('value')
            try:
                matches = current == value if aid == UNIT else Decimal(current).is_finite() and Decimal(current) == Decimal(value)
            except (InvalidOperation, TypeError, ValueError):
                matches = False
            if not matches:
                raise InvalidStateError('existing PPUM value conflicts with the frozen single-unit package')
        else:
            additions.append({'id': aid, 'value': value})
    if not additions:
        raise InvalidStateError('PPUM fields are already complete; no repair needed')
    return additions
