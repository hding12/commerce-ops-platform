import { useEffect, useRef, useState } from 'react';
import { ApiError, apiRequest } from '../../shared/api/client';
import { secureMutationKey } from '../../shared/api/secureMutationKey';
import { heroUpdatePath, shopsEnvelope, updateEnvelope, type HeroShop, type HeroUpdatePlan, type HeroUpdateRecord } from './heroShopUpdates';
const previewMessages:Record<string,string>={
  hero_shop_access_denied:'Paris 拒绝读取店铺商品，请检查渠道连接权限。尚未提交图片更新。',
  hero_shop_rate_limited:'渠道查询受到限流，请稍后重新预览。尚未提交图片更新。',
  hero_shop_read_unavailable:'渠道暂时无法读取，请稍后重新预览。尚未提交图片更新。',
  hero_shop_images_incomplete:'店铺图片缺少主图或位置重复，请先核对店铺图片。',
  hero_shop_preview_unavailable:'没有可更新的刊登，请检查渠道连接和商品图片后重新预览。',
  no_ready_rows:'没有可更新的刊登，请检查渠道连接和商品图片后重新预览。',
};
const message=(error:unknown)=>error instanceof ApiError?(previewMessages[error.reason??'']??error.message):'请求未完成，请核对结果后再操作。';
const networkFailure=(error:unknown)=>error instanceof ApiError&&(error.code==='network_error'||(error.status??0)>=500);
const progressNotice='确认连接中断，原任务仍在执行，正在读取进度；不会重复提交。';
function resultLabel(plan:HeroUpdatePlan) {
  const ready=plan.rows.filter(r=>r.status==='READY').flatMap(r=>r.listing_keys).length;
  const blocked=plan.rows.filter(r=>['BLOCKED','STALE','FAILED'].includes(r.status)).flatMap(r=>r.listing_keys).length;
  const suffix=blocked?` · ${blocked} 条需核对`:'';
  if(plan.status==='PREVIEW')return `${ready} 条可更新${suffix}`;
  const success=plan.rows.filter(r=>r.status==='SUCCEEDED').flatMap(r=>r.listing_keys).length;
  if(plan.status==='RUNNING')return `正在更新 · ${success} 条已生效`;
  return plan.status==='UNKNOWN'||plan.rows.some(r=>['UNKNOWN','SENDING'].includes(r.status))?`${success} 条已生效，其余待核验${suffix}`:`${success} 条已生效${suffix}`;
}
export function HeroShopUpdateControl({productKey,heroId,versionName,records=[],onUpdated}:{
  productKey:string;heroId:string;versionName:string;records?:HeroUpdateRecord[];onUpdated:()=>void;
}) {
  const [open,setOpen]=useState(false),[shops,setShops]=useState<HeroShop[]|null>(null),[selected,setSelected]=useState<string[]>([]);
  const [plans,setPlans]=useState<HeroUpdatePlan[]>([]),[busy,setBusy]=useState(false),[error,setError]=useState('');
  const firstInput=useRef<HTMLInputElement>(null),base=heroUpdatePath(productKey);
  const [previewing,setPreviewing]=useState('');
  const confirmationKeys=useRef(new Map<string,string>());
  const updatedRef=useRef(onUpdated);
  useEffect(()=>{updatedRef.current=onUpdated;},[onUpdated]);
  const runningIds=plans.filter(p=>p.status==='RUNNING').map(p=>p.plan_id).join(',');
  const pending=[...new Set(records.filter(r=>r.hero_version_id===heroId&&['UNKNOWN','SENDING','READY'].includes(r.status)).map(r=>r.plan_id))];
  const pendingShops=[...new Set(records.filter(r=>pending.includes(r.plan_id)).map(r=>r.account_key))].map(account=>{
    const rows=records.filter(r=>r.account_key===account&&pending.includes(r.plan_id)&&['UNKNOWN','SENDING','READY'].includes(r.status));
    return {account,ids:[...new Set(rows.map(r=>r.plan_id))],count:new Set(rows.map(r=>r.listing_key)).size};
  });
  useEffect(()=>{
    if(!open)return;
    const abort=new AbortController();
    void apiRequest(`${base}/shops?hero_version_id=${encodeURIComponent(heroId)}`,{signal:abort.signal,schema:shopsEnvelope})
      .then(p=>setShops(p.data.shops)).catch(e=>{if(!abort.signal.aborted)setError(message(e));});
    return ()=>abort.abort();
  },[open,base,heroId]);
  useEffect(()=>{if(open&&shops)firstInput.current?.focus();},[open,shops]);
  useEffect(()=>{
    if(!open||!runningIds)return;
    const abort=new AbortController();let timer:ReturnType<typeof setTimeout>|undefined;
    async function poll(){
      for(const id of runningIds.split(',')){
        try{
          const result=await apiRequest(`${base}/plans/${encodeURIComponent(id)}`,{schema:updateEnvelope,signal:abort.signal});
          if(abort.signal.aborted)return;
          if(result.data.status==='PREVIEW')continue;
          setPlans(previous=>previous.map(p=>p.plan_id===id&&p.status==='RUNNING'&&result.data.version>=p.version?result.data:p));
          if(result.data.status!=='RUNNING'){
            setError(previous=>previous.endsWith(progressNotice)?'':previous);
            updatedRef.current();
          }
        }catch{if(abort.signal.aborted)return;}
      }
      if(!abort.signal.aborted)timer=setTimeout(()=>void poll(),2000);
    }
    timer=setTimeout(()=>void poll(),2000);
    return()=>{abort.abort();if(timer)clearTimeout(timer);};
  },[open,base,runningIds]);
  async function preview() {
    setBusy(true);setError('');setPlans([]);const created:HeroUpdatePlan[]=[],failures:string[]=[];
    try{
      for(const key of selected){
        const name=shops?.find(s=>s.account_key===key)?.name??key;setPreviewing(name);
        try{const r=await apiRequest(`${base}/preview`,{method:'POST',schema:updateEnvelope,idempotencyKey:secureMutationKey(),body:{hero_version_id:heroId,account_key:key}});created.push(r.data);setPlans([...created]);}
        catch(e){failures.push(`${name}：${networkFailure(e)?'预览连接中断，未提交店铺更新。该店铺未加入本次确认，请重新预览。':message(e)}`);}
      }
      setError(failures.join(' '));
    }finally{setPreviewing('');setBusy(false);}
  }
  async function confirm() {
    setBusy(true);setError('');
    try{
      for(const plan of plans){
        if(plan.status!=='PREVIEW')continue;
        const id=plan.plan_id,name=shops?.find(s=>s.account_key===plan.account_key)?.name??plan.account_key;
        setPlans(previous=>previous.map(p=>p.plan_id===id?{...p,status:'RUNNING'}:p));
        let key=confirmationKeys.current.get(id);if(!key){key=secureMutationKey();confirmationKeys.current.set(id,key);}
        try{
          const r=await apiRequest(`${base}/plans/${encodeURIComponent(id)}/confirm`,{method:'POST',schema:updateEnvelope,idempotencyKey:key,body:{expected_version:plan.version}});
          setPlans(previous=>previous.map(p=>p.plan_id===id?r.data:p));
        }catch(e){
          try{
            const current=(await apiRequest(`${base}/plans/${encodeURIComponent(id)}`,{schema:updateEnvelope})).data;
            setPlans(previous=>previous.map(p=>p.plan_id===id?current:p));
            if(current.status==='PREVIEW')setError(`${name}：原计划尚未确认，未提交店铺更新。请核对后再次确认。`);
            else if(current.status==='RUNNING')setError(`${name}：${progressNotice}`);
            else if(current.status!=='SUCCEEDED')setError(`${name}：已读取原任务结果，请核对未完成项；不会重复提交。`);
          }catch{
            setPlans(previous=>previous.map(p=>p.plan_id===id?{...p,status:'UNKNOWN'}:p));
            setError(`${name}：${networkFailure(e)?'确认响应未收到，结果待核验。请先核对原任务，不要重新提交。':message(e)}`);
          }
          break;
        }
      }
    }catch(e){setError(message(e));}
    finally{setBusy(false);onUpdated();}
  }
  async function reconcile(ids:string|string[]) {
    setBusy(true);setError('');
    try{for(const id of typeof ids==='string'?[ids]:ids){const r=await apiRequest(`${base}/plans/${encodeURIComponent(id)}/reconcile`,{method:'POST',body:{},schema:updateEnvelope,idempotencyKey:secureMutationKey()});setPlans(previous=>[...previous.filter(p=>p.plan_id!==id),r.data]);}}
    catch(e){setError(message(e));}finally{setBusy(false);onUpdated();}
  }
  return <div className="pm-shop-update"><button type="button" disabled={busy} aria-expanded={open} onClick={()=>setOpen(v=>!v)}>更新到店铺</button>
    {open&&<section aria-label="更新店铺主图"><p>使用「{versionName}」替换主图，保留店铺其他图片。按所选店铺预览整版，款式筛选不限制更新范围。</p>
      {!shops&&!error&&<p role="status">正在读取可更新店铺…</p>}
      {shops&&plans.length===0&&<>
        {shops.length===0&&<p>暂无可更新的店铺刊登。</p>}
        {shops.map((shop,index)=><label key={shop.account_key} className="pm-shop-choice"><input ref={index===0?firstInput:undefined} type="checkbox" checked={selected.includes(shop.account_key)} disabled={busy||shop.listing_count===0} onChange={e=>setSelected(keys=>e.target.checked?[...keys,shop.account_key]:keys.filter(k=>k!==shop.account_key))}/><strong>{shop.name}</strong><span>{shop.channel==='paris'?'Paris':'Mercado Libre'} · {shop.listing_count} 条刊登</span>{shop.skipped.length>0&&<small>{shop.skipped.length} 条不适用</small>}</label>)}
        <button type="button" className="pm-primary" disabled={busy||selected.length===0} onClick={()=>void preview()}>预览更新</button>
      </>}
      {plans.map(plan=><div key={plan.plan_id} className="pm-shop-result"><strong>{shops?.find(s=>s.account_key===plan.account_key)?.name??plan.account_key}</strong><span role="status">{resultLabel(plan)}</span>{plan.rows.filter(r=>r.reason||r.scope_note).map(row=><p key={row.row_id}>{row.item_id}：{row.reason??row.scope_note}</p>)}{!pending.includes(plan.plan_id)&&plan.status==='UNKNOWN'&&<button disabled={busy} onClick={()=>void reconcile(plan.plan_id)}>核对结果</button>}</div>)}
      {plans.some(p=>p.status==='PREVIEW')&&<div className="pm-actions"><button disabled={busy||Boolean(runningIds)} onClick={()=>setPlans([])}>重新选择</button><button type="button" className="pm-primary" disabled={busy||Boolean(runningIds)} onClick={()=>void confirm()}>确认更新</button></div>}
      {plans.length>0&&!plans.some(p=>['PREVIEW','RUNNING'].includes(p.status))&&<button type="button" disabled={busy} onClick={()=>{setPlans([]);setSelected([]);setError('');}}>选择其他店铺</button>}
      {pendingShops.map(group=><button type="button" key={group.account} disabled={busy} onClick={()=>void reconcile(group.ids)}>核对 {shops?.find(s=>s.account_key===group.account)?.name??group.account} 待确认结果（{group.count} 条）</button>)}
      {busy&&<p role="status">{previewing?`正在预览 ${previewing}…`:'正在处理，请稍候…'}</p>}{error&&<p role="alert">{error}</p>}
    </section>}
  </div>;
}
