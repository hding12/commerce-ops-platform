import { useEffect, useRef, useState } from 'react';
import { ApiError, apiRequest } from '../../shared/api/client';
import { secureMutationKey } from '../../shared/api/secureMutationKey';
import { heroUpdatePath, shopsEnvelope, updateEnvelope, type HeroShop, type HeroUpdatePlan, type HeroUpdateRecord } from './heroShopUpdates';
const message=(error:unknown)=>error instanceof ApiError?error.message:'请求未完成，请核对结果后再操作。';
function resultLabel(plan:HeroUpdatePlan) {
  const ready=plan.rows.filter(r=>r.status==='READY').flatMap(r=>r.listing_keys).length;
  if(plan.status==='PREVIEW')return `${ready} 条可更新`;
  const success=plan.rows.filter(r=>r.status==='SUCCEEDED').flatMap(r=>r.listing_keys).length;
  return plan.status==='UNKNOWN'||plan.rows.some(r=>['UNKNOWN','SENDING'].includes(r.status))?`${success} 条已生效，其余待核验`:`${success} 条已生效`;
}
export function HeroShopUpdateControl({productKey,heroId,versionName,records=[],onUpdated}:{
  productKey:string;heroId:string;versionName:string;records?:HeroUpdateRecord[];onUpdated:()=>void;
}) {
  const [open,setOpen]=useState(false),[shops,setShops]=useState<HeroShop[]|null>(null),[selected,setSelected]=useState<string[]>([]);
  const [plans,setPlans]=useState<HeroUpdatePlan[]>([]),[busy,setBusy]=useState(false),[error,setError]=useState('');
  const firstInput=useRef<HTMLInputElement>(null),base=heroUpdatePath(productKey);
  const pending=[...new Set(records.filter(r=>r.hero_version_id===heroId&&['UNKNOWN','SENDING','READY'].includes(r.status)).map(r=>r.plan_id))];
  useEffect(()=>{
    if(!open)return;
    const abort=new AbortController();
    void apiRequest(`${base}/shops?hero_version_id=${encodeURIComponent(heroId)}`,{signal:abort.signal,schema:shopsEnvelope})
      .then(p=>{setShops(p.data.shops);setError('');}).catch(e=>{if(!abort.signal.aborted)setError(message(e));});
    return ()=>abort.abort();
  },[open,base,heroId]);
  useEffect(()=>{if(open&&shops)firstInput.current?.focus();},[open,shops]);
  async function preview() {
    setBusy(true);setError('');const created:HeroUpdatePlan[]=[];
    try{
      for(const key of selected){const r=await apiRequest(`${base}/preview`,{method:'POST',schema:updateEnvelope,idempotencyKey:secureMutationKey(),body:{hero_version_id:heroId,account_key:key}});created.push(r.data);}
      setPlans(created);
    }catch(e){setError(message(e));setPlans(created);}finally{setBusy(false);}
  }
  async function confirm() {
    setBusy(true);setError('');
    try{
      for(const plan of plans){
        if(plan.status!=='PREVIEW')continue;
        const r=await apiRequest(`${base}/plans/${encodeURIComponent(plan.plan_id)}/confirm`,{method:'POST',schema:updateEnvelope,idempotencyKey:secureMutationKey(),body:{expected_version:plan.version}});
        setPlans(previous=>previous.map(p=>p.plan_id===plan.plan_id?r.data:p));
      }
    }catch(e){setError(message(e));setPlans(previous=>previous.map(p=>p.status==='PREVIEW'?{...p,status:'UNKNOWN'}:p));}
    finally{setBusy(false);onUpdated();}
  }
  async function reconcile(id:string) {
    setBusy(true);setError('');
    try{const r=await apiRequest(`${base}/plans/${encodeURIComponent(id)}/reconcile`,{method:'POST',body:{},schema:updateEnvelope,idempotencyKey:secureMutationKey()});setPlans(previous=>[...previous.filter(p=>p.plan_id!==id),r.data]);}
    catch(e){setError(message(e));}finally{setBusy(false);onUpdated();}
  }
  return <div className="pm-shop-update"><button type="button" disabled={busy} aria-expanded={open} onClick={()=>setOpen(v=>!v)}>更新到店铺</button>
    {open&&<section aria-label="更新店铺主图"><p>使用「{versionName}」替换主图，保留店铺其他图片。</p>
      {!shops&&!error&&<p role="status">正在读取可更新店铺…</p>}
      {shops&&plans.length===0&&<>
        {shops.length===0&&<p>暂无可更新的店铺刊登。</p>}
        {shops.map((shop,index)=><label key={shop.account_key} className="pm-shop-choice"><input ref={index===0?firstInput:undefined} type="checkbox" checked={selected.includes(shop.account_key)} disabled={busy||shop.listing_count===0} onChange={e=>setSelected(keys=>e.target.checked?[...keys,shop.account_key]:keys.filter(k=>k!==shop.account_key))}/><strong>{shop.name}</strong><span>{shop.channel==='paris'?'Paris':'Mercado Libre'} · {shop.listing_count} 条刊登</span>{shop.skipped.length>0&&<small>{shop.skipped.length} 条不适用</small>}</label>)}
        <button type="button" className="pm-primary" disabled={busy||selected.length===0} onClick={()=>void preview()}>预览更新</button>
      </>}
      {plans.map(plan=><div key={plan.plan_id} className="pm-shop-result"><strong>{shops?.find(s=>s.account_key===plan.account_key)?.name??plan.account_key}</strong><span>{resultLabel(plan)}</span>{plan.rows.filter(r=>r.reason).map(row=><p key={row.row_id}>{row.reason}</p>)}{!pending.includes(plan.plan_id)&&plan.status==='UNKNOWN'&&<button disabled={busy} onClick={()=>void reconcile(plan.plan_id)}>核对结果</button>}</div>)}
      {plans.some(p=>p.status==='PREVIEW')&&<div className="pm-actions"><button disabled={busy} onClick={()=>setPlans([])}>重新选择</button><button type="button" className="pm-primary" disabled={busy} onClick={()=>void confirm()}>确认更新</button></div>}
      {plans.length>0&&!plans.some(p=>p.status==='PREVIEW')&&<button type="button" disabled={busy} onClick={()=>{setPlans([]);setSelected([]);}}>选择其他店铺</button>}
      {pending.map(id=><button type="button" key={id} disabled={busy} onClick={()=>void reconcile(id)}>核对待确认结果</button>)}
      {busy&&<p role="status">正在处理，请稍候…</p>}{error&&<p role="alert">{error}</p>}
    </section>}
  </div>;
}
