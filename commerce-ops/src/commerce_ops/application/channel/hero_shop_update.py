"""主图版本更新已有刊登；冻结发布记录不变，只有回读证据产生使用记录。"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import InvalidStateError, InvalidArgumentError, NotFoundError, PermissionDeniedError
from .public_media_reference import publish_media_url

SCHEMA = 'channel.hero_update.v1'


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def blocked(reason):
    raise InvalidStateError('主图更新暂不可执行', details={'reason': reason})


class HeroShopCatalog:
    def __init__(self, *, query, media, packaging):
        self.query, self.media, self.packaging = query, media, packaging

    def targets(self, ctx, product_key, hero_id, account_key):
        hero = self.media.hero_query.get(product_key, hero_id, ctx).to_public()
        if hero['status'] != 'ready':
            blocked('hero_not_ready')
        workspace = self.media.workspace_query.query(product_key, ctx).to_public()
        if workspace['product_status'] != 'active':
            blocked('product_not_active')
        variants = {v['variant_key']: v for s in workspace['styles'] if s['status'] == 'active'
                    for v in s['variants'] if v['status'] == 'active'}
        hashes = {b['variant_id']: b['sha256'] for b in hero['bindings']}
        packages = self.packaging.list(product_key, ctx)['items']
        bound_packages = [p for p in packages if p.get('hero_version_id') == hero_id]
        if len(bound_packages) > 1:
            blocked('hero_packaging_ambiguous')
        packaging_id = bound_packages[0]['packaging_id'] if bound_packages else None
        if bound_packages and not bound_packages[0].get('active'):
            blocked('packaging_inactive')
        result, skipped = [], []
        for listing in self.query.list_listings_for_product(ctx, product_key):
            if listing.channel_account_key != account_key:
                continue
            try:
                if listing.product_key != product_key:
                    blocked('rebound_listing_requires_review')
                if not listing.external_listing_id or listing.lifecycle_status.value != 'active':
                    blocked('listing_not_active')
                unresolved = getattr(self.query, 'list_submissions_for_listing', None)
                if callable(unresolved) and any(s.status.value in {'queued', 'sending', 'unknown', 'reconciling', 'needs_review'}
                        for s in unresolved(ctx, account_key, listing.listing_key)):
                    blocked('channel_work_unresolved')
                plan = self.query.get_plan(ctx, listing.created_from_plan_id)
                if plan.product_key != product_key or plan.channel_account_key != account_key:
                    blocked('listing_mapping_invalid')
                if listing.channel.value == 'mercado_libre' and plan.listing_mode.value != 'one_listing_per_sku':
                    blocked('traditional_listing_excluded')
                if plan.packaging_id != packaging_id:
                    blocked('packaging_mismatch')
                images = {}
                for member in listing.members:
                    source = next((m for m in plan.members if m.sale_key == member.sale_key), None)
                    variant = variants.get(member.variant_key)
                    if (source is None or source.packaging_kind == 'fixed_bundle' or not variant
                            or source.internal_sku != member.internal_sku
                            or source.variant_key != member.variant_key
                            or source.effective_seller_sku != member.effective_seller_sku
                            or variant['internal_sku'] != member.internal_sku):
                        blocked('sku_mapping_incomplete')
                    expected_units = bound_packages[0]['units_per_sale'] if bound_packages else 1
                    if source.units_per_sale != expected_units:
                        blocked('packaging_mismatch')
                    sha = hashes.get(variant['variant_id'])
                    if not sha:
                        blocked('hero_binding_missing')
                    images[member.effective_seller_sku] = sha
                if len(images) != len(listing.members) or not images:
                    blocked('sku_mapping_incomplete')
                result.append({'listing': listing, 'images': images,
                    'local_fingerprint': digest({'listing': listing.to_public(), 'images': images,
                        'revision': workspace['revision_id'], 'hero': hero, 'packaging': bound_packages})})
            except (InvalidStateError, NotFoundError) as exc:
                skipped.append({'listing_key': listing.listing_key, 'item_id': listing.external_listing_id,
                                'reason': exc.details.get('reason', 'listing_mapping_incomplete')})
        return result, skipped


class HeroShopUpdateService:
    def __init__(self, *, query, catalog, gateway, store, write_gate, clock=None):
        self.query, self.catalog, self.gateway, self.store, self.gate = query, catalog, gateway, store, write_gate
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def authorize(ctx, write=False):
        # Browser and registered machine aliases share capabilities; old scopes do not broaden.
        if (not isinstance(ctx, ExecutionContext) or ctx.source != Source.WEB
                or not ctx.has_capability(Capability.CHANNEL_PUBLISH if write else Capability.READ)):
            raise PermissionDeniedError('没有更新店铺主图的权限')
        if write and not ctx.idempotency_key:
            raise InvalidArgumentError('需要幂等键')

    def _account(self, ctx, key):
        account = self.query.get_account(ctx, key)
        if not account.enabled or account.channel.value not in {'mercado_libre', 'paris'}:
            blocked('account_unavailable')
        return account

    def choices(self, ctx, product_key, hero_id):
        self.authorize(ctx)
        result = []
        for account in self.query.list_accounts(ctx):
            if not account.enabled or account.channel.value not in {'mercado_libre', 'paris'}:
                continue
            targets, skipped = self.catalog.targets(ctx, product_key, hero_id, account.channel_account_key)
            if targets or skipped:
                result.append({'account_key': account.channel_account_key, 'name': account.display_name,
                               'channel': account.channel.value, 'listing_count': len(targets), 'skipped': skipped})
        return {'shops': result}

    def preview(self, ctx, product_key, hero_id, account_key):
        self.authorize(ctx, True)
        self.gate.require_write_allowed(ctx, 'channel.write')
        account = self._account(ctx, account_key)
        targets, skipped = self.catalog.targets(ctx, product_key, hero_id, account_key)
        if not targets:
            blocked('no_eligible_listings')
        now = self.clock()
        plan_id = 'hmu-' + uuid.uuid4().hex
        rows = self.gateway.preview(ctx, account, targets, plan_id, product_key)
        if not any(r['status'] == 'READY' for r in rows):
            raise InvalidStateError(rows[0].get('reason') or '没有可更新的刊登', details={'reason': 'no_ready_rows'})
        plan = {'schema': SCHEMA, 'plan_id': plan_id, 'product_key': product_key, 'hero_version_id': hero_id,
                'account_key': account_key, 'channel': account.channel.value, 'status': 'PREVIEW', 'version': 1,
                'created_at': now.isoformat(), 'expires_at': (now + timedelta(minutes=15)).isoformat(),
                'rows': rows, 'skipped': skipped}
        saved = self.store.save_preview(ctx, plan, fingerprint=digest({
            'schema': SCHEMA, 'product_key': product_key, 'hero_id': hero_id, 'account_key': account_key}), write_gate=self.gate)
        return self.public(saved)

    def _plan(self, ctx, product_key, plan_id):
        plan = self.store.get_plan(plan_id)
        if not plan or plan.get('schema') != SCHEMA or plan.get('product_key') != product_key:
            raise NotFoundError('主图更新记录不存在')
        self._account(ctx, plan['account_key'])
        return plan

    def get(self, ctx, product_key, plan_id):
        self.authorize(ctx)
        return self.public(self._plan(ctx, product_key, plan_id))

    def confirm(self, ctx, product_key, plan_id, expected_version):
        self.authorize(ctx, True)
        if type(expected_version) is not int or expected_version < 1:
            raise InvalidArgumentError('计划版本无效')
        self._plan(ctx, product_key, plan_id)
        self.gate.require_write_allowed(ctx, 'channel.write')
        with self.store.execution_guard(plan_id):
            plan = self.store.confirm_plan(ctx, plan_id, expected_version=expected_version,
                fingerprint=digest([SCHEMA, product_key, plan_id, expected_version]), now=self.clock().isoformat(), write_gate=self.gate)
            if plan.pop('_confirm_replay', False):
                return self.public(plan)
            account = self._account(ctx, plan['account_key'])
            for _ in range(len(plan['rows'])):
                claim = self.store.claim_next(ctx, plan_id, write_gate=self.gate)
                if claim is None:
                    break
                row = claim['row']
                try:
                    targets, _ = self.catalog.targets(ctx, product_key, plan['hero_version_id'], plan['account_key'])
                    mapping = {t['listing'].listing_key: t for t in targets}
                    chosen = [mapping[k] for k in row['listing_keys']]
                    if {t['listing'].listing_key: t['local_fingerprint'] for t in chosen} != row['local_fingerprints']:
                        blocked('local_mapping_changed')
                    self.gateway.preflight(account, row, chosen)
                    self.gate.require_write_allowed(ctx, 'channel.write')
                except Exception:
                    self._finish(ctx, plan_id, row, 'STALE', '商品、包装或店铺图片已变化，请重新预览。', None, True)
                    continue
                try:
                    prepared = self.gateway.prepare(ctx, account, row, product_key)
                    # Persist upload receipt before listing PUT; crash never causes an automatic resend.
                    row = self.store.prepare_hero_row(ctx, plan_id, row['row_id'], prepared=prepared, write_gate=self.gate)
                    self.gate.require_write_allowed(ctx, 'channel.write')
                    self.gateway.write(account, row, chosen)
                    verified = self.gateway.verify(account, row, chosen)
                except Exception as exc:
                    rejected = isinstance(exc, InvalidStateError) and exc.details.get('reason') == 'hero_request_rejected'
                    self._finish(ctx, plan_id, row, 'FAILED' if rejected else 'UNKNOWN',
                        '渠道拒绝此次图片更新，请核对图片或店铺权限后重新预览。' if rejected else '结果待核验，请使用核对结果。', None, rejected)
                    continue
                ok = verified.get('matches') is True
                self._finish(ctx, plan_id, row, 'SUCCEEDED' if ok else 'UNKNOWN', None if ok else '渠道图片尚未全部生效。', verified, ok)
            return self.public(self._plan(ctx, product_key, plan_id))

    def reconcile(self, ctx, product_key, plan_id):
        self.authorize(ctx, True)
        self.gate.require_write_allowed(ctx, 'channel.write')
        with self.store.execution_guard(plan_id):
            plan = self._plan(ctx, product_key, plan_id)
            if plan['status'] == 'PREVIEW':
                return self.public(plan)
            account = self._account(ctx, plan['account_key'])
            for row in plan['rows']:
                if row['status'] not in {'SENDING', 'UNKNOWN', 'READY'}:
                    continue
                if row['status'] == 'READY':
                    self._finish(ctx, plan_id, row, 'STALE', '执行中断，未发送此项。', None, True, True)
                    continue
                try:
                    # Read original bound listing identities, independent of later local media edits.
                    chosen = [{'listing': self.query.get_listing(ctx, plan['account_key'], key)} for key in row['listing_keys']]
                    if any(t['listing'].external_listing_id != row['external_ids'][t['listing'].listing_key] for t in chosen):
                        blocked('listing_identity_changed')
                    verified = self.gateway.verify(account, row, chosen)
                except Exception:
                    verified = {'matches': False}
                ok = verified.get('matches') is True
                self._finish(ctx, plan_id, row, 'SUCCEEDED' if ok else 'UNKNOWN', None if ok else '回读尚未确认，不会重新发送。', verified, ok, True)
            return self.public(self._plan(ctx, product_key, plan_id))

    def _finish(self, ctx, plan_id, row, status, reason, observed, release, reconcile=False):
        return self.store.finish_row(ctx, plan_id, row['row_id'], status=status, reason=reason, observed=observed,
            now=self.clock().isoformat(), release_lock=release, reconcile=reconcile, write_gate=self.gate)

    def usage(self, ctx, product_key):
        self.authorize(ctx)
        valid = {(x.channel_account_key, x.listing_key): x.external_listing_id
                 for x in self.query.list_listings_for_product(ctx, product_key) if x.product_key == product_key}
        rows = []
        for plan in self.store.hero_plans(product_key):
            self.query.get_account(ctx, plan['account_key'])
            if plan['status'] == 'PREVIEW':
                continue
            for row in plan['rows']:
                for listing_key in row['listing_keys']:
                    if valid.get((plan['account_key'], listing_key)) != row['external_ids'].get(listing_key):
                        continue
                    rows.append({'listing_key': listing_key, 'account_key': plan['account_key'],
                        'hero_version_id': plan['hero_version_id'], 'plan_id': plan['plan_id'],
                        'status': row['status'], 'verified_at': row.get('updated_at') if row['status'] == 'SUCCEEDED' else None,
                        'confirmed_at': plan['confirmed_at']})
        return {'records': rows}

    @staticmethod
    def public(plan):
        result = {k: v for k, v in plan.items() if k != 'rows'}
        result['rows'] = [{k: row[k] for k in ('row_id', 'item_id', 'listing_keys', 'affected_item_ids', 'status', 'reason', 'reason_code', 'scope_note') if k in row}
                          for row in plan['rows']]
        return result

    def public_media(self, plan_id, sha256, extension):
        try:
            plan = self.store.get_plan(plan_id)
            if not plan or plan.get('schema') != SCHEMA or plan.get('channel') != 'paris' or plan.get('status') == 'PREVIEW':
                raise ValueError()
            age = (self.clock() - datetime.fromisoformat(plan['confirmed_at'])).total_seconds()
            if not 0 <= age <= 30 * 86400:
                raise ValueError()
            ctx = ExecutionContext(actor='public-hero-media', source=Source.WEB, capabilities=frozenset({Capability.READ}))
            account = self._account(ctx, plan['account_key'])
            url = publish_media_url(account.config_profile.get('public_media_origin'), plan_id, sha256, extension)
            if not any(row['status'] in {'READY', 'SENDING', 'UNKNOWN', 'SUCCEEDED'}
                       and url in row.get('public_images', {}).values() for row in plan['rows']):
                raise ValueError()
            media = self.catalog.media.gallery_query.read(plan['product_key'], sha256, ctx)
            if media.sha256 != sha256 or hashlib.sha256(media.content).hexdigest() != sha256:
                raise ValueError()
            if publish_media_url(account.config_profile.get('public_media_origin'), plan_id, sha256, media.image_format) != url:
                raise ValueError()
            return media
        except Exception:
            raise NotFoundError('主图不存在') from None
