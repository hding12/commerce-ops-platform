"""指定 Family 的新刊登归组：复用正常发布、内容计划存储和 UNKNOWN 锁。"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import uuid
from commerce_ops.application.contracts import Capability, ExecutionContext, Source, PermissionDeniedError
from commerce_ops.application.contracts.errors import InvalidArgumentError, InvalidStateError, ConflictError, NotFoundError

SCHEMA = 'channel.family_append.v1'

def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()).hexdigest()

def fingerprint(s):
    return digest({k:v for k,v in s.items() if k not in {'source_ups','target_ups'}})

class FamilyAppendService:
    def __init__(self, *, query, products, gateway, store, write_gate, clock=None):
        self.query,self.products,self.gateway,self.store,self.gate=query,products,gateway,store,write_gate
        self.clock=clock or (lambda:datetime.now(timezone.utc))

    def _authorize(self,ctx,write=False):
        required={Capability.ADMIN,Capability.READ}
        if write:required.add(Capability.CHANNEL_PUBLISH)
        if not isinstance(ctx,ExecutionContext) or ctx.source not in {Source.WEB,Source.CLI} or not required.issubset(ctx.capabilities):
            raise PermissionDeniedError('Family 追加仅限 Admin')
        if write:
            if not ctx.idempotency_key:raise InvalidArgumentError('需要幂等键')
            self.gate.require_write_allowed(ctx,'channel.write')

    def _account(self,ctx,key):
        a=self.query.get_account(ctx,key)
        if str(a.channel)!='mercado_libre' or str(a.status)!='enabled':raise InvalidStateError('需要启用的 Mercado Libre 账号')
        return a

    def _local(self,ctx,account_key,request):
        pk=request['product_key']
        if self.products.get_product(pk,ctx).revision_id!=request['expected_revision_id']:
            raise ConflictError('商品 Revision 已变化')
        plan=self.query.get_plan(ctx,request['source_plan_id'])
        if plan.channel_account_key!=account_key or str(plan.status)!='confirmed':
            raise InvalidStateError('需要该账号、商品的已确认原发布计划')
        listings=self.query.list_listings_for_product(ctx,pk)
        source=[x for x in listings if x.channel_account_key==account_key and x.external_listing_id==request['source_item_id'] and x.created_from_plan_id==request['source_plan_id']]
        target=[x for x in listings if x.channel_account_key==account_key and x.external_listing_id==request['target_item_id']]
        if len(source)!=1 or len(target)!=1 or len(source[0].members)!=1:
            raise InvalidStateError('来源或目标刊登没有唯一的本地关联')
        member=source[0].members[0]
        if 'fabric_design' in request and (ctx.source!=Source.CLI or plan.product_key==pk):
            raise InvalidStateError('仅支持 CLI 已合并来源')
        binding_version = None
        if plan.product_key!=pk:
            if 'fabric_design' not in request or source[0].product_key!=plan.product_key or target[0].product_key!=pk:
                raise InvalidStateError('原计划商品不匹配')
            keys=dict(channel_account_key=account_key,listing_key=source[0].listing_key,
                      member_key=member.member_key,origin_product_key=plan.product_key,
                      source_internal_sku=member.internal_sku,source_plan_id=request['source_plan_id'],
                      target_product_key=pk,target_kind='single',source_units_per_sale=1,target_units_per_sale=1)
            bindings=[b for b in self.query.effective_listing_bindings(ctx,pk)
                      if all(b.get(k)==v for k,v in keys.items())]
            if len(bindings)!=1 or not bindings[0].get('target_internal_sku') or bindings[0].get('components'):
                raise InvalidStateError('缺少唯一单件合并关联')
            binding_version = bindings[0].get('binding_version_id')
            if not binding_version or bindings[0].get('target_packaging_id'):
                raise InvalidStateError('合并关联版本或包装不符合要求')
        if member.internal_sku is None or member.components or getattr(member,'units_per_sale',1)!=1:
            raise InvalidStateError('首版仅支持单件实物 SKU')
        if not any(m.internal_sku==member.internal_sku and m.units_per_sale==1 for m in plan.members):
            raise InvalidStateError('发布计划的单件 SKU 不匹配')
        return member.effective_seller_sku, binding_version

    def _inspect(self,account,request):
        from commerce_ops.infrastructure.published_content_gateway import ContentGatewayError
        for attempt in range(2):
            try:return self.gateway.inspect(account,item_id=request['source_item_id'],target_item_id=request['target_item_id'])
            except ContentGatewayError as exc:
                if attempt or exc.reason not in {'request_failed','response_unknown'}:raise

    @staticmethod
    def _changes(s,target_family,sku,design=None):
        if s['target_family']!=target_family or s['sku']!=sku or s['source_members']!=[s['item_id']]:
            raise InvalidStateError('Family、SKU 或 UP 关联刊登不匹配')
        if s['source_family']==target_family:return []
        if type(s['sold']) is not int or s['sold']!=0 or s['status']!='active' or s['catalog_listing']:
            raise InvalidStateError('只允许零销量的活动非目录新刊登')
        if not s['source_name'] or not s['source_domain'] or s['source_name']!=s['target_name'] or s['source_domain']!=s['target_domain']:
            raise InvalidStateError('家族名称或 domain 不一致')
        source,target=s['source_parents'],s['target_all_parents']
        if any(k not in target or target[k]!=v for k,v in source.items()):
            raise InvalidStateError('已有父属性冲突，不自动改写')
        if design is not None:
            spec=s.get('design_schema') or {}
            tags=spec.get('tags') or {}
            if not (design=='Granulado' and s['source_domain']=='MLC-BELTS' and source==target and source
                    and s['source_ups']==[s['user_product_id']] and s.get('design') is None
                    and s.get('target_design') and spec.get('hierarchy')=='CHILD_PK'
                    and spec.get('value_type')=='string' and tags.get('allow_variations')
                    and not any(tags.get(k) for k in ('fixed','read_only','hidden'))):
                raise InvalidStateError('腰带花纹或家族不符合追加条件')
            return [dict(id='FABRIC_DESIGN',value_name=design)]
        changes=[]
        for key,values in target.items():
            if key in source:continue
            schema=s['parent_schema'].get(key,{})
            tags=schema.get('tags',{})
            if schema.get('hierarchy')!='PARENT_PK' or tags.get('read_only') or tags.get('fixed') or len(values)!=1:
                raise InvalidStateError('缺失的父属性不可写或不是单值属性')
            value=values[0]
            if value.get('id') is not None:change={'id':key,'value_id':str(value['id'])}
            elif isinstance(value.get('name'),str) and value['name'].strip():change={'id':key,'value_name':value['name']}
            else:raise InvalidStateError('目标属性值不完整')
            changes.append(change)
        if not changes:raise InvalidStateError('父属性一致但 Family 不同，需人工核查')
        return sorted(changes,key=lambda x:x['id'])

    def preview(self,ctx,account_key,request):
        self._authorize(ctx,True)
        required={'product_key','expected_revision_id','source_plan_id','source_item_id','target_item_id','target_family_id'}
        if ctx.source==Source.CLI and isinstance(request,dict) and 'fabric_design' in request:
            required.add('fabric_design')
        if not isinstance(request,dict) or set(request)!=required or any(not isinstance(v,str) or not v.strip() for v in request.values()):
            raise InvalidArgumentError('无效的 Family 追加请求')
        sku,binding_version=self._local(ctx,account_key,request)
        snap=self._inspect(self._account(ctx,account_key),request)
        changes=self._changes(snap,request['target_family_id'],sku,request.get('fabric_design'))
        now=self.clock()
        row={'row_id':uuid.uuid4().hex,'item_id':request['source_item_id'],'field':'family_append','api_field':'attributes',
             'content_identity':'title:family:'+snap['source_family'],'status':'READY' if changes else 'UNCHANGED',
             'before':snap['source_parents'],'after':changes,'snapshot':snap,'fingerprint':fingerprint(snap),
             'affected_item_ids':[request['source_item_id']],'sku':sku}
        if binding_version:
            row['binding_version'] = binding_version
        plan={'schema':SCHEMA,'channel':'mercado_libre','plan_id':'family-append-'+uuid.uuid4().hex,'account_key':account_key,
              'product_key':request['product_key'],'request':dict(request),'status':'PREVIEW' if changes else 'SUCCEEDED',
              'version':1,'created_at':now.isoformat(),'expires_at':(now+timedelta(minutes=15)).isoformat(),'rows':[row]}
        return self.store.save_preview(ctx,plan,fingerprint=digest({'account':account_key,'request':request}),write_gate=self.gate)

    def get(self,ctx,account_key,plan_id):
        self._authorize(ctx)
        self._account(ctx,account_key)
        p=self.store.get_plan(plan_id)
        if not p or p.get('schema')!=SCHEMA or p['account_key']!=account_key:raise NotFoundError('Family 追加计划不存在')
        return p

    @staticmethod
    def _matches(row,observed,target):
        preserved=('item_id','user_product_id','seller_id','site_id','sku','price','quantity','status','pictures','sold','category_id','source_members','source_name','source_domain','target_name','target_domain','target_all_parents')
        if any(x['id']=='FABRIC_DESIGN' for x in row.get('after',[])):
            if observed.get('design')!='Granulado' or observed['user_product_id'] not in observed.get('target_ups',[]):
                return False
        return (observed['source_family']==target and observed['source_parents']==row['snapshot']['target_all_parents']
                and all(observed.get(k)==row['snapshot'].get(k) for k in preserved))

    def confirm(self,ctx,account_key,plan_id,expected_version):
        self._authorize(ctx,True)
        self.get(ctx,account_key,plan_id)
        with self.store.execution_guard(plan_id):
            p=self.store.confirm_plan(ctx,plan_id,expected_version=expected_version,
                fingerprint=digest({'plan_id':plan_id,'version':expected_version}),now=self.clock().isoformat(),write_gate=self.gate)
            if p.pop('_confirm_replay',False):return p
            claim=self.store.claim_next(ctx,plan_id,write_gate=self.gate)
            if claim is None:return self.get(ctx,account_key,plan_id)
            row=claim['row'];request=p['request'];account=self._account(ctx,account_key)
            try:
                sku,binding_version=self._local(ctx,account_key,request)
                if binding_version != row.get('binding_version'):
                    raise ConflictError('合并关联已变化，请重新预览')
                fresh=self._inspect(account,request)
                if self._changes(fresh,request['target_family_id'],sku,request.get('fabric_design'))!=row['after'] or fingerprint(fresh)!=row['fingerprint']:
                    raise ConflictError('预览快照已变化')
            except Exception:
                return self.store.finish_row(ctx,plan_id,row['row_id'],status='STALE',reason='预检未通过，未发送',observed=None,
                    now=self.clock().isoformat(),release_lock=True,write_gate=self.gate)
            try:self.gateway.write(account,row['item_id'],row['after'])
            except Exception:pass  # Claim remains held; only readback can resolve this request.
            observed=None;ok=False
            try:
                observed=self._inspect(account,request);ok=self._matches(row,observed,request['target_family_id'])
            except Exception:pass
            return self.store.finish_row(ctx,plan_id,row['row_id'],status='SUCCEEDED' if ok else 'UNKNOWN',reason=None if ok else '结果待只读核对',
                observed=observed,now=self.clock().isoformat(),release_lock=ok,write_gate=self.gate)

    def reconcile(self,ctx,account_key,plan_id):
        self._authorize(ctx,True)
        with self.store.execution_guard(plan_id):
            p=self.get(ctx,account_key,plan_id);row=p['rows'][0]
            if row['status'] not in {'SENDING','UNKNOWN'}:return p
            observed=self._inspect(self._account(ctx,account_key),p['request'])
            ok=self._matches(row,observed,p['request']['target_family_id'])
            return self.store.finish_row(ctx,plan_id,row['row_id'],status='SUCCEEDED' if ok else 'UNKNOWN',reason=None if ok else '尚未确认归组',
                observed=observed,now=self.clock().isoformat(),release_lock=ok,reconcile=True,write_gate=self.gate)
