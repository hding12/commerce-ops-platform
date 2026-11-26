"""Explicit CLI Admin, one child attempt per original ML hero UNKNOWN row."""
from copy import deepcopy
from datetime import timedelta
import re
import uuid
from commerce_ops.application.contracts import Capability, ExecutionContext, Source
from commerce_ops.application.contracts.errors import ConflictError, InvalidArgumentError, PermissionDeniedError
from .hero_shop_update import SCHEMA, blocked, digest


class HeroShopRecoveryService:
    def __init__(self, hero_service):
        self.hero = hero_service

    @staticmethod
    def _admin(ctx):
        if (not isinstance(ctx, ExecutionContext) or ctx.source != Source.CLI
                or not all(ctx.has_capability(c) for c in (Capability.ADMIN, Capability.READ, Capability.CHANNEL_PUBLISH))):
            raise PermissionDeniedError('主图人工恢复仅允许 CLI Admin')
        if not ctx.idempotency_key:
            raise InvalidArgumentError('需要幂等键')

    def _plan(self, ctx, product_key, account_key, plan_id, item_id):
        plan = self.hero._plan(ctx, product_key, plan_id)
        if plan['account_key'] != account_key or plan['channel'] != 'mercado_libre':
            blocked('recovery_account_mismatch')
        if not isinstance(item_id, str) or not re.fullmatch(r'MLC[0-9]+',item_id):
            raise InvalidArgumentError('刊登标识无效')
        return plan

    def preview(self, ctx, product_key, account_key, plan_id, row_id, *, item_id, expected_version, reason):
        self._admin(ctx)
        if type(expected_version) is not int or expected_version < 1:
            raise InvalidArgumentError('计划版本无效')
        if not isinstance(reason, str) or not 5 <= len(reason.strip()) <= 300:
            raise InvalidArgumentError('需要明确的人工恢复原因')
        h = self.hero; h.gate.require_write_allowed(ctx, 'channel.write')
        fingerprint = digest(['hero-recovery-preview-v1',product_key,account_key,plan_id,row_id,item_id,expected_version,reason.strip()])
        with h.store.execution_guard(plan_id):
            original = self._plan(ctx,product_key,account_key,plan_id,item_id)
            # Existing idempotency table may point to the saved child, never the parent.
            replay = h.store.hero_recovery_preview_replay(ctx, fingerprint=fingerprint)
            if replay is not None: return h.public(replay)
            if original['version'] != expected_version: raise ConflictError('原计划版本已变化')
            old = next((r for r in original['rows'] if r['row_id']==row_id),None)
            if (not old or old['item_id']!=item_id or old['status']!='UNKNOWN'
                    or old.get('hero_recovery_plan_id') or original.get('hero_recovery_source')):
                blocked('recovery_source_invalid')
            account = h._account(ctx,account_key)
            targets,_ = h.catalog.targets(ctx,product_key,original['hero_version_id'],account_key)
            targets = [t for t in targets if t['listing'].listing_key in old['listing_keys']]
            if {t['listing'].listing_key:t['listing'].external_listing_id for t in targets} != old['external_ids']:
                blocked('recovery_binding_changed')
            child_id = 'hmu-' + uuid.uuid4().hex
            fresh = h.gateway.preview(ctx,account,targets,child_id,product_key)
            if len(fresh)!=1 or fresh[0]['status']!='READY': blocked('recovery_preview_blocked')
            row = fresh[0]
            if any(row.get(k)!=old.get(k) for k in ('item_id','external_ids','listing_keys','content_identity','sha256','user_product_id','affected_item_ids')):
                blocked('recovery_scope_changed')
            def identity(snapshot):
                return {**{k:snapshot.get(k) for k in ('id','seller_id','site_id','user_product_id','seller_custom_field')},
                    'seller_sku':[a for a in snapshot.get('attributes',[]) if a.get('id')=='SELLER_SKU']}
            if any(identity(row['before'][key]) != identity(old['before'][key]) for key in row['affected_item_ids']):
                blocked('recovery_sku_identity_changed')
            receipt = old.get('prepared')
            if receipt is not None:
                picture = receipt.get('picture_id')
                if (not isinstance(picture,str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,160}',picture)
                        or receipt.get('pictures') != [picture,*old['before'][item_id]['pictures'][1:]]):
                    blocked('recovery_receipt_invalid')
                tails = row['before'][item_id]['pictures'][1:]
                if picture in tails: blocked('hero_already_in_details')
                row['recovery_prepared']={'picture_id':picture,'pictures':[picture,*tails]}
                verified = h.gateway.verify(account,{**row,'prepared':row['recovery_prepared']},targets)
                if verified.get('matches') is True:
                    return {'status':'ALREADY_APPLIED','plan_id':plan_id,'item_id':item_id,'sent':False}
            # Old releases only confirm READY rows; recovery previews must remain inert after rollback.
            row['status'] = 'RECOVERY_READY'
            now = h.clock()
            child = {'schema':SCHEMA,'plan_id':child_id,'product_key':product_key,'hero_version_id':original['hero_version_id'],
                'account_key':account_key,'channel':'mercado_libre','status':'PREVIEW','version':1,
                'created_at':now.isoformat(),'expires_at':(now+timedelta(minutes=15)).isoformat(),
                'rows':[row],'skipped':[], 'recovery_reason':reason.strip(),
                'hero_recovery_source':{'plan_id':plan_id,'row_id':row_id,'version':expected_version,'row_fingerprint':digest(old)}}
            return h.public(h.store.save_preview(ctx,child,fingerprint=fingerprint,write_gate=h.gate))

    def confirm(self, ctx, product_key, account_key, plan_id, *, item_id, expected_version, accept_unknown_risk):
        self._admin(ctx)
        if accept_unknown_risk is not True or type(expected_version) is not int or expected_version < 1:
            raise InvalidArgumentError('需要明确接受原 UNKNOWN 延迟生效风险及有效版本')
        h=self.hero; h.gate.require_write_allowed(ctx,'channel.write')
        plan=self._plan(ctx,product_key,account_key,plan_id,item_id)
        source=plan.get('hero_recovery_source')
        if not source or len(plan['rows'])!=1 or plan['rows'][0]['item_id']!=item_id:
            blocked('recovery_source_invalid')
        fingerprint=digest(['hero-recovery-confirm-v1',product_key,account_key,plan_id,item_id,expected_version,True])
        with h.store.execution_guard(source['plan_id']), h.store.execution_guard(plan_id):
            plan=h.store.claim_hero_recovery(ctx,plan_id,expected_version=expected_version,fingerprint=fingerprint,
                now=h.clock().isoformat(),write_gate=h.gate)
            if not plan.pop('_confirm_replay',False):
                h._execute_claimed(ctx,plan,h._account(ctx,account_key),deepcopy(plan['rows'][0]),recovery=True)
            return h.public(h._plan(ctx,product_key,plan_id))
