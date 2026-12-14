import { useEffect, useState } from "react";
import { apiRequest } from "../../shared/api/client";
import { currentHeroListings, heroUpdatePath, usageEnvelope } from "../product-media/heroShopUpdates";
import { parseProductChannelIndex, type ProductChannelIndex } from "../product-channels/productChannelsDomain";
import { heroEnvelopeSchema, type HeroVersion } from "../product-structure-manage/productStructureManageDomain";

export function activeImages(index: ProductChannelIndex, versions: HeroVersion[]) {
  const result = new Map<string,string>();
  const ranked = versions.filter(v=>v.product_key===index.product_key && v.status==="ready")
    .map(v=>({v, listings:currentHeroListings(index,v.hero_version_id)}))
    .sort((a,b)=>b.listings.length-a.listings.length || Date.parse(b.v.updated_at)-Date.parse(a.v.updated_at));
  for(const {v,listings} of ranked){
    const skus = new Set(listings.flatMap(l=>l.members.map(m=>m.internal_sku).filter(Boolean)));
    for(const binding of v.bindings) for(const sku of skus){
      const key=JSON.stringify([sku,binding.variant_id]);
      if(!result.has(key)) result.set(key,binding.sha256);
    }
  }
  return result;
}

export function useInventoryHeroes(productKey:string, reload:number){
  const [state,set]=useState<{key:string; images:Map<string,string>}>();
  useEffect(()=>{
    const controller=new AbortController();
    const signal=controller.signal, key=encodeURIComponent(productKey);
    void Promise.all([
      apiRequest(`/api/v1/products/${key}/hero-versions`,{signal,schema:heroEnvelopeSchema}),
      apiRequest(`/api/v1/channel/products/${key}/listings`,{signal}),
      apiRequest(`${heroUpdatePath(productKey)}/usage`,{signal,schema:usageEnvelope}),
    ]).then(([heroes,payload,usage])=>{
      const index=parseProductChannelIndex(payload,productKey);
      if(!index)throw Error("missing listings");
      if(!signal.aborted)set({key:productKey,images:activeImages({...index,hero_updates:usage.data.records},heroes.data)});
    }).catch(()=>{if(!signal.aborted)set({key:productKey,images:new Map()});});
    return ()=>controller.abort();
  },[productKey,reload]);
  return state?.key===productKey ? state.images : undefined;
}
