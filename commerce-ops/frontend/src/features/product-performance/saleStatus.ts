import {useEffect,useRef,useState} from "react";
import {fetchChannelCatalog,readChannelInventory} from "../channel-inventory/channelInventoryApi";
import {makeReadTargets,targetKey,type CatalogRow,type JsonRecord} from "../channel-inventory/channelInventoryModel";
import {skuKey,type Listing} from "./model";

export function saleStatus(r:JsonRecord,paris:boolean){
  if(r.read_reason==="read_failed"||Number(r.http_status)>=400)return "读取失败";
  if(r.listing_status==="closed"||r.listing_status==="deleted")return "已关闭";
  if(paris){
    if(r.approval_status==="rejected")return "审核未通过";
    if(r.approval_status==="pending")return "待审核";
    if(r.variant_status==="DISABLED"||r.listing_status==="paused")return "已停用";
    if(r.variant_status==="LOCKED")return "已锁定";
  }
  if(r.listing_status==="paused"){
    if(r.pause_reason==="paused_by_seller")return "手动暂停";
    if(r.pause_reason==="out_of_stock")return "已售罄";
    return "已暂停";
  }
  if(["disabled","inactive"].includes(String(r.listing_status)))return "已停用";
  if(r.listing_status==="active"&&typeof r.quantity==="number"){
    if(r.quantity===0)return "已售罄";
    if(r.quantity>0)return "在售";
  }
  return "待核实";
}

type States=Record<string,string>;
const records=(v:unknown):JsonRecord[]=>Array.isArray(v)?v.filter(x=>x&&typeof x==="object"):[];
export function useLiveStatus(product:string,source:Listing[],reload:number){
  const [snapshot,publish]=useState<{source:Listing[];reload:number;states:States}>();
  const states=snapshot?.source===source&&snapshot.reload===reload?snapshot.states:{};
  const enqueue=useRef<(ls:Listing[])=>void>(()=>{});
  useEffect(()=>{
    const ctl=new AbortController(),signal=ctl.signal;
    const pending=new Map<string,Listing[]>(),seen=new Set<string>(),busy=new Set<string>();
    const catalogs=new Map<string,Promise<JsonRecord>>();
    const set=(patch:States)=>publish(prev=>({source,reload,states:{
      ...(prev?.source===source&&prev.reload===reload?prev.states:{}),...patch
    }}));
    async function drain(account:string){
      if(busy.has(account)||signal.aborted)return;
      busy.add(account);
      const queue=pending.get(account)!;
      try{
        if(!catalogs.has(account))catalogs.set(account,fetchChannelCatalog(account,signal,product));
        const catalog=await catalogs.get(account)!;
        if((catalog.account as JsonRecord)?.channel_account_key!==account)throw Error();
        const rows=records(catalog.rows).filter(r=>r.product_key===product) as CatalogRow[];
        while(queue.length&&!signal.aborted){
          const first=queue[0]!,paris=first.platform==="paris";
          const chunk:Listing[]=[];
          while(queue.length&&chunk.length<8&&(!paris||queue[0]!.item===first.item))chunk.push(queue.shift()!);
          const bindings=chunk.map(l=>rows.filter(r=>r.external_listing_id===l.item&&r.internal_sku===l.sku));
          const targets=makeReadTargets(bindings.filter(b=>b.length===1).flat());
          const patch:States={};
          let live:JsonRecord[]=[];
          try{
            if(targets.length)live=records((await readChannelInventory(account,targets,undefined,signal)).rows);
          }catch{if(signal.aborted)return;}
          chunk.forEach((l,i)=>{
            const matched=bindings[i]!;
            const found=matched.length===1?live.filter(r=>targetKey(r.item_id,r.variation_id)===targetKey(l.item,matched[0]!.external_member_id)):[];
            patch[skuKey(l)]=matched.length!==1?"待核实":found.length===1?saleStatus(found[0]!,paris):"读取失败";
          });
          if(!signal.aborted)set(patch);
        }
      }catch{
        const failed=Object.fromEntries(queue.splice(0).map(l=>[skuKey(l),"读取失败"]));
        if(!signal.aborted)set(failed);
      }finally{busy.delete(account);}
    }
    enqueue.current=ls=>{
      for(const l of ls){
        const key=skuKey(l);
        if(seen.has(key))continue;
        seen.add(key);
        if(!pending.has(l.account))pending.set(l.account,[]);
        pending.get(l.account)!.push(l);
        queueMicrotask(()=>void drain(l.account));
      }
    };
    return ()=>ctl.abort();
  },[product,source,reload]);
  return {states,enqueue,source,reload};
}
