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
