"""Resolve cost evidence from existing channel identities and physical SKU costs."""
from __future__ import annotations

import hashlib
import json
from commerce_ops.application.contracts.errors import InvalidArgumentError, NotFoundError


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


class ChannelCostSourceResolver:
    def __init__(self, *, channels, purchase_costs, gateway):
        self.channels, self.purchase_costs, self.gateway = channels, purchase_costs, gateway

    def _cost(self, sku, units):
        record = self.purchase_costs.current(sku)
        cost = None if record is None else {
            'amount': str(record.amount), 'currency': str(record.currency),
            'source_record_id': record.cost_record_id, 'effective_at': record.effective_at.isoformat(),
        }
        return {'internal_sku': sku, 'units': units, 'purchase_cost': cost}

    def _components(self, member, units=1):
        if member.components:
            return [self._cost(c.internal_sku, c.quantity) for c in member.components]
        return [self._cost(member.internal_sku, units)]

    def _local(self, account, subject):
        key = account.channel_account_key
        if subject['kind'] == 'plan':
            plan = self.channels.get_plan(subject['plan_id'])
            if plan is None or plan.channel_account_key != key:
                raise NotFoundError('发布计划不存在或不属于该账号。')
            sale_key = subject.get('sale_key') or subject.get('internal_sku')
            if subject.get('sale_key') and subject.get('internal_sku') and subject['sale_key'] != subject['internal_sku']:
                raise InvalidArgumentError('销售身份不一致。')
            members = [m for m in plan.members if not sale_key or m.sale_key == sale_key]
            if len(members) != 1:
                raise InvalidArgumentError('请选择需要核算的具体 SKU 或组合。', details={'reason': 'member_required'})
            if subject.get('packaging_id') not in (None, plan.packaging_id) or subject.get('packaging_version') not in (None, plan.packaging_version):
                raise InvalidArgumentError('销售包装版本已变化，请刷新后重试。')
            member = members[0]
            components = self._components(member, member.units_per_sale)
            source = {'plan_id': plan.plan_id, 'revision': plan.source_revision_id,
                      'updated_at': str(plan.updated_at), 'packaging_id': plan.packaging_id,
                      'packaging_version': plan.packaging_version, 'sale_key': member.sale_key}
            config = dict(plan.account_config_snapshot or {})
            values = {'price_clp': member.price_clp, 'category_id': plan.content.category_id,
                      'listing_type_id': config.get('listing_type_id'), 'shipping': dict(config.get('shipping') or {})}
            return source, components, values
        matches = [x for x in self.channels.list_listings_for_account(key) if x.external_listing_id == subject['item_id']]
        if len(matches) > 1:
            raise InvalidArgumentError('渠道链接存在重复映射，暂不能核算采购成本。')
        source = {'item_id': subject['item_id'], 'variation_id': subject.get('variation_id')}
        if matches:
            listing = matches[0]
            members = [m for m in listing.members if (str(m.external_variant_id) if m.external_variant_id is not None else None) == subject.get('variation_id')]
            if len(members) != 1:
                # Never substitute the first colour/size for the entire listing.
                return {**source, 'mapping_status': 'specific_variant_required'}, [], {}
            member = members[0]
            plan = self.channels.get_plan(listing.created_from_plan_id)
            planned = [m for m in (plan.members if plan else ()) if m.sale_key == member.sale_key]
            if len(planned) != 1:
                return {**source, 'mapping_status': 'plan_member_unavailable'}, [], {}
            components = self._components(planned[0], planned[0].units_per_sale)
            return {**source, 'listing_key': listing.listing_key, 'plan_id': plan.plan_id,
                    'packaging_id': plan.packaging_id, 'packaging_version': plan.packaging_version,
                    'sale_key': member.sale_key}, components, {}
        if subject.get('association_id'):
            association = self.channels.get_external_listing_association(key, subject['association_id'])
            if not association or association['external_listing_id'] != subject['item_id']:
                raise NotFoundError('渠道关联不存在或与商品不符。')
            members = [m for m in association['members'] if m.get('external_variant_id') == subject.get('variation_id')]
            if len(members) == 1:
                return {**source, 'association_id': subject['association_id'], 'mapping_status': 'confirmed'}, [self._cost(members[0]['internal_sku'], 1)], {}
        return {**source, 'mapping_status': 'unlinked'}, [], {}

    @staticmethod
    def _fingerprint(source, components, values):
        # Publishing changes lifecycle timestamps, not the saved pricing evidence.
        return digest({'source': {k: v for k, v in source.items() if k != 'updated_at'},
                       'components': components, 'pricing_context': values})

    def resolve(self, context, account, subject, inputs):
        source, components, values = self._local(account, subject)
        fingerprint = self._fingerprint(source, components, values)
        if subject['kind'] == 'listing':
            item = self.gateway.read_item(account, subject['item_id'])
            if item.get('currency_id') != 'CLP':
                raise InvalidArgumentError('当前仅支持 CLP 成本核算。')
            price = item.get('price')
            if subject.get('variation_id'):
                variations = [v for v in item.get('variations', []) if str(v.get('id')) == subject['variation_id']]
                if len(variations) != 1:
                    raise InvalidArgumentError('远端变体不存在，请刷新链接。')
                price = variations[0].get('price') or price
            values = {'price_clp': price, 'category_id': item.get('category_id'),
                      'listing_type_id': item.get('listing_type_id'), 'condition': item.get('condition'),
                      'item_id': item['id'], 'shipping': dict(item.get('shipping') or {})}
        # Price is an explicit what-if input; category/type must stay tied to the source.
        for field in ('category_id', 'listing_type_id'):
            if field in inputs and inputs[field] != values.get(field):
                raise InvalidArgumentError('核算类目和刊登类型必须与发布来源一致。', details={'field': field})
        if 'price_clp' in inputs:
            values['price_clp'] = inputs['price_clp']
        values['shipping'].update(inputs.get('shipping') or {})
        values['scenario'] = inputs.get('scenario', subject.get('scenario', 'regular'))
        if not values.get('price_clp'):
            raise InvalidArgumentError('请先填写售价。', details={'field': 'price_clp'})
        return {'inputs': values, 'purchase_cost': components[0]['purchase_cost'] if len(components) == 1 else None,
                'components': components, 'source': source,
                'source_fingerprint': fingerprint}

    def listing_subjects(self, context, account, item_ids):
        """Trace successful listings back to their saved plan estimates; never fabricate history."""
        wanted = set(item_ids)
        results = []
        for listing in self.channels.list_listings_for_account(account.channel_account_key):
            if listing.external_listing_id not in wanted:
                continue
            plan = self.channels.get_plan(listing.created_from_plan_id)
            if plan is None or plan.channel_account_key != account.channel_account_key:
                continue
            for member in listing.members:
                candidates = [m for m in plan.members if m.sale_key == member.sale_key]
                if len(candidates) != 1:
                    continue
                base = {'item_id': listing.external_listing_id, 'variation_id': member.external_variant_id}
                results.append({**base, 'subject': {'kind': 'plan', 'plan_id': plan.plan_id, 'internal_sku': member.sale_key}})
                if len(plan.members) == 1:
                    results.append({**base, 'subject': {'kind': 'plan', 'plan_id': plan.plan_id}})
        return results

    def validate_current(self, context, account, snapshot):
        try:
            source, components, values = self._local(account, snapshot.get('source_subject') or snapshot['subject'])
        except (InvalidArgumentError, NotFoundError):
            return False
        return self._fingerprint(source, components, values) == snapshot['source_fingerprint']
