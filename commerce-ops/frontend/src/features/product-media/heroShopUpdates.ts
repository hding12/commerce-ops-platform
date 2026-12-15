import { z } from 'zod';
import type { ProductChannelIndex } from '../product-channels/productChannelsDomain';
const status = z.enum(['READY','BLOCKED','STALE','SENDING','UNKNOWN','SUCCEEDED','FAILED','UNCHANGED']);
export const usageEnvelope = z.object({data:z.object({records:z.array(z.object({
  listing_key:z.string().min(1),account_key:z.string().min(1),hero_version_id:z.string().min(1),
  plan_id:z.string().min(1),status,verified_at:z.string().nullable(),confirmed_at:z.string(),
}))})});
export type HeroUpdateRecord = z.infer<typeof usageEnvelope>['data']['records'][number];
export const shopsEnvelope = z.object({data:z.object({shops:z.array(z.object({
  account_key:z.string(),name:z.string(),channel:z.string(),listing_count:z.number().int().nonnegative(),
  skipped:z.array(z.object({listing_key:z.string(),item_id:z.string().nullable(),reason:z.string()})),
}))})});
export const updateEnvelope = z.object({data:z.object({
  plan_id:z.string(),hero_version_id:z.string(),product_key:z.string(),account_key:z.string(),status:z.string(),version:z.number().int(),
  rows:z.array(z.object({row_id:z.string(),item_id:z.string(),listing_keys:z.array(z.string()),affected_item_ids:z.array(z.string()),status,reason:z.string().nullable().optional(),scope_note:z.string().optional()})),
})});
export type HeroUpdatePlan = z.infer<typeof updateEnvelope>['data'];
export type HeroShop = z.infer<typeof shopsEnvelope>['data']['shops'][number];
export const heroUpdatePath = (key:string) => `/api/v1/channel/hero-updates/products/${encodeURIComponent(key)}`;
export function currentHeroListings(index:ProductChannelIndex,heroId:string) {
  const latest=new Map<string,HeroUpdateRecord>();
  for(const r of index.hero_updates??[]) {
    if(r.status!=='SUCCEEDED'||!r.verified_at)continue;
    const key=`${r.account_key}:${r.listing_key}`,previous=latest.get(key);
    if(!previous||Date.parse(r.verified_at)>=Date.parse(previous.verified_at!))latest.set(key,r);
  }
  return index.listings.filter(row=>{
    if(!row.external_listing_id||row.lifecycle_status!=='active')return false;
    const update=latest.get(`${row.channel_account_key}:${row.listing_key}`);
    return update?update.hero_version_id===heroId:Boolean(row.frozen_hero_version_refs?.includes(heroId));
  });
}

// Publication choices are historical evidence. Only a verified update identifies
// the last observed shop image. A subsequent unresolved write invalidates it.
export function versionEvidence(index:ProductChannelIndex, heroId:string) {
  type Rows = ProductChannelIndex["listings"];
  const verifiedAt=new Map<ProductChannelIndex["listings"][number],string>();
  const verified:Rows=[], published:Rows=[], uncertain:Rows=[], history:Rows=[], unknown:Rows=[];
  const updates=new Map<string,HeroUpdateRecord[]>();
  const id=(account:string,key:string)=>JSON.stringify([account,key]);
  for(const r of index.hero_updates??[]){
    const key=id(r.account_key,r.listing_key);
    const list=updates.get(key)??[];
    list.push(r);
    updates.set(key,list);
  }
  for(const row of index.listings){
    const records=updates.get(id(row.channel_account_key,row.listing_key))??[];
    const frozen=new Set(row.frozen_hero_version_refs);
    const successes=records.filter(r=>r.status==="SUCCEEDED" && Number.isFinite(Date.parse(r.verified_at??"")))
      .sort((a,b)=>Date.parse(b.verified_at!)-Date.parse(a.verified_at!));
    const latest=successes[0];
    const pending=records.filter(r=>["UNKNOWN","SENDING"].includes(r.status) &&
      (!latest || !(Date.parse(r.confirmed_at)<Date.parse(latest.verified_at!))));
    const related=frozen.has(heroId)||successes.some(r=>r.hero_version_id===heroId);
    const terminal=["stopped","archived","external_deleted"].includes(row.lifecycle_status);
    if(terminal){if(related)history.push(row);continue;}
    if(!related && !pending.some(r=>r.hero_version_id===heroId)){
      if(!latest&&!frozen.size)unknown.push(row);
      continue;
    }
    const tied=latest && successes.some(r=>r.hero_version_id!==latest.hero_version_id &&
      Date.parse(r.verified_at!)===Date.parse(latest.verified_at!));
    const replaced=row.media_replacements?.some(r=>["succeeded","sending","unknown","reconciling","needs_review"].includes(r.status));
    if(!row.external_listing_id||row.lifecycle_status!=="active"||pending.length||tied||replaced)
      uncertain.push(row);
    else if(latest){
      if(latest.hero_version_id===heroId){
        verified.push(row);
        verifiedAt.set(row,latest.verified_at!);
      }else history.push(row);
    }
    else (frozen.size===1?published:uncertain).push(row);
  }
  return {verified,verifiedAt,published,uncertain,history,unknown};
}
