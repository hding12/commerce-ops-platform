"""Attach saved estimates without pretending they are historical ad spend."""
from collections import defaultdict


def cost_evidence(costing, context, account_key, item_ids):
    ids = sorted({str(i) for i in item_ids if isinstance(i, str) and i.startswith('MLC')})
    grouped = defaultdict(list)
    for offset in range(0, len(ids), 200):
        for row in costing.listing_estimates(context, account_key, ids[offset:offset + 200]):
            grouped[row['subject']['item_id']].append({
                'variation_id': row['subject'].get('variation_id'),
                'scenario': row['scenario'], 'calculation_id': row['calculation_id'],
                'price_clp': row['price_clp'], 'calculated_at': row['calculated_at'],
                'rule_revision': row['rule_revision'], 'fees': row['fees'],
                'custom_fees': row['custom_fees'], 'cost': row['cost'],
                'totals': row['totals'], 'staleness': row['staleness'],
            })
    return grouped


def flat_cost_fields(estimates):
    # Multiple variants remain individually identifiable; no misleading single cost.
    import json
    regular = [r for r in estimates if r['scenario'] == 'regular']
    one = regular[0] if len(regular) == 1 else None
    return {
        'estimated_cost_basis': 'latest_saved_estimate_not_historical_actual_cost',
        'estimated_cost_status': ('missing' if not estimates else 'multiple_variants' if len(regular) > 1 else (one or estimates[0])['staleness']['status']),
        'estimated_total_cost_clp': one['totals']['total_clp'] if one else None,
        'estimated_cost_price_clp': one['price_clp'] if one else None,
        'estimated_cost_calculated_at': one['calculated_at'] if one else None,
        'estimated_cost_details': json.dumps(estimates, ensure_ascii=False, separators=(',', ':')),
    }
