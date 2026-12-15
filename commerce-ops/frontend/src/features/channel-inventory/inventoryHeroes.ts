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
    for(const listing of listings)for(const binding of v.bindings){
      const id=JSON.stringify([listing.channel_account_key,listing.external_listing_id,binding.variant_id]);
      if(!result.has(id))result.set(id,binding.sha256);
    }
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
    let versions:HeroVersion[]=[];
    let listings:ProductChannelIndex|null=null;
    let updates:ProductChannelIndex["hero_updates"];
    const publish=()=>{
      if(signal.aborted)return;
      const images=listings && updates ? activeImages({...listings,hero_updates:updates},versions) : new Map<string,string>();
      const latest=new Map<string,NonNullable<typeof updates>[number]>();
      for(const r of updates??[]){
        if(r.status!=="SUCCEEDED"||!r.verified_at)continue;
        const id=JSON.stringify([r.account_key,r.listing_key]);
        if(Date.parse(r.verified_at)>Date.parse(latest.get(id)?.verified_at??"1970-01-01"))latest.set(id,r);
      }
      const used=new Set([...latest.values()].map(r=>r.hero_version_id));
      const ready=versions.filter(v=>v.product_key===productKey&&v.status==="ready")
        .sort((a,b)=>Number(used.has(b.hero_version_id))-Number(used.has(a.hero_version_id))||Date.parse(b.updated_at)-Date.parse(a.updated_at));
      // Exact variant bindings only. Store-specific evidence supersedes the local preview.
      for(const v of ready)for(const binding of v.bindings){
        const id=JSON.stringify([null,binding.variant_id]);
        if(!images.has(id))images.set(id,binding.sha256);
      }
      set({key:productKey,images});
    };
    void apiRequest(`/api/v1/products/${key}/hero-versions`,{signal,schema:heroEnvelopeSchema})
      .then(r=>{versions=r.data;publish();}).catch(()=>publish());
    void apiRequest(`/api/v1/channel/products/${key}/listings`,{signal})
      .then(r=>{listings=parseProductChannelIndex(r,productKey);publish();}).catch(()=>publish());
    void apiRequest(`${heroUpdatePath(productKey)}/usage`,{signal,schema:usageEnvelope})
      .then(r=>{updates=r.data.records;publish();}).catch(()=>publish());
    return ()=>controller.abort();
  },[productKey,reload]);
  return state?.key===productKey ? state.images : undefined;
}
