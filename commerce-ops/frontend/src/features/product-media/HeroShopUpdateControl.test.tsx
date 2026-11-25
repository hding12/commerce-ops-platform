import {fireEvent,render,screen,waitFor} from '@testing-library/react';
import {afterEach,expect,it,vi} from 'vitest';
import {HeroShopUpdateControl} from './HeroShopUpdateControl';
import {currentHeroListings} from './heroShopUpdates';
import type {ProductChannelIndex} from '../product-channels/productChannelsDomain';

afterEach(()=>vi.unstubAllGlobals());
const shop={account_key:'a',name:'测试店铺',channel:'mercado_libre',listing_count:2,skipped:[]};
const plan={plan_id:'hmu-test',hero_version_id:'new',product_key:'p',account_key:'a',status:'PREVIEW',version:1,
 rows:[{row_id:'r',item_id:'MLC1',listing_keys:['l1','l2'],affected_item_ids:['MLC1','MLC2'],status:'READY',reason:null}]};
it('selects shop, previews, requires explicit confirmation, then refreshes usage',async()=>{
 const calls:string[]=[];const updated=vi.fn();
 vi.stubGlobal('fetch',vi.fn(async(input:unknown,init?:RequestInit)=>{
   const url=String(input);
   calls.push(url);let data:unknown;
   if(url.includes('/shops'))data={shops:[shop]};
   else if(url.endsWith('/preview')){expect(JSON.parse(String(init?.body))).toEqual({hero_version_id:'new',account_key:'a'});data=plan;}
   else{expect(url).toMatch(/\/confirm$/);expect(new Headers(init?.headers).get('Idempotency-Key')).toBeTruthy();data={...plan,status:'SUCCEEDED',rows:plan.rows.map(r=>({...r,status:'SUCCEEDED'}))};}
   return new Response(JSON.stringify({data}));
 }));
 render(<HeroShopUpdateControl productKey="p" heroId="new" versionName="新主图" onUpdated={updated}/>);
 fireEvent.click(screen.getByRole('button',{name:'更新到店铺'}));
 fireEvent.click(await screen.findByRole('checkbox'));
 fireEvent.click(screen.getByRole('button',{name:'预览更新'}));
 await screen.findByText('2 条可更新');expect(calls.some(c=>c.endsWith('/confirm'))).toBe(false);
 fireEvent.click(screen.getByRole('button',{name:'确认更新'}));
 await screen.findByText('2 条已生效');expect(updated).toHaveBeenCalledTimes(1);
 fireEvent.click(screen.getByRole('button',{name:'选择其他店铺'}));
 expect(screen.getByRole('checkbox')).not.toBeChecked();
 expect(screen.getByRole('button',{name:'预览更新'})).toBeDisabled();
 expect(calls.filter(c=>c.endsWith('/confirm'))).toHaveLength(1);
});
it('a lost response exposes reconciliation and never automatically resends',async()=>{
 let confirms=0,reconciles=0;
 vi.stubGlobal('fetch',vi.fn(async(input:unknown)=>{
   const url=String(input);
   if(url.endsWith('/confirm')){confirms++;throw new TypeError('offline');}
   if(url.endsWith('/reconcile'))reconciles++;
   return new Response(JSON.stringify({data:url.includes('/shops')?{shops:[shop]}:url.endsWith('/reconcile')?{...plan,status:'UNKNOWN',rows:plan.rows.map(r=>({...r,status:'UNKNOWN'}))}:plan}));
 }));
 render(<HeroShopUpdateControl productKey="p" heroId="new" versionName="新主图" onUpdated={()=>{}}/>);
 fireEvent.click(screen.getByRole('button',{name:'更新到店铺'}));fireEvent.click(await screen.findByRole('checkbox'));
 fireEvent.click(screen.getByRole('button',{name:'预览更新'}));fireEvent.click(await screen.findByRole('button',{name:'确认更新'}));
 await screen.findByRole('alert');expect(confirms).toBe(1);expect(screen.queryByRole('button',{name:'确认更新'})).not.toBeInTheDocument();
 fireEvent.click(screen.getByRole('button',{name:'核对结果'}));await waitFor(()=>expect(reconciles).toBe(1));expect(confirms).toBe(1);
});
it('verified usage supersedes frozen history per listing and deduplicates at shop level',()=>{
 const accounts=[{channel_account_key:'a',channel:'paris',display_name:'测试店铺',status:'enabled'}];
 const index:ProductChannelIndex={product_key:'p',accounts,visible_accounts:accounts,listings:['l1','l2'].map(listing_key=>({listing_key,product_key:'p',channel:'paris',channel_account_key:'a',external_listing_id:listing_key,lifecycle_status:'active',members:[],frozen_hero_version_refs:['old']})),hero_updates:[]};
 const record={listing_key:'l1',account_key:'a',hero_version_id:'new',plan_id:'plan1',status:'UNKNOWN' as const,confirmed_at:'2026-11-25T00:00:00Z',verified_at:null};
 index.hero_updates=[record];expect(currentHeroListings(index,'new')).toHaveLength(0);
 index.hero_updates=[{...record,status:'SUCCEEDED',verified_at:'2026-11-25T01:00:00Z'}];
 expect(currentHeroListings(index,'new').map(x=>x.listing_key)).toEqual(['l1']);
 expect(currentHeroListings(index,'old').map(x=>x.listing_key)).toEqual(['l2']);
 index.hero_updates.push({...record,listing_key:'l2',status:'SUCCEEDED',verified_at:'2026-11-25T01:00:00Z'});
 expect(new Set(currentHeroListings(index,'new').map(x=>x.channel_account_key)).size).toBe(1);
 expect(currentHeroListings(index,'old')).toHaveLength(0);
 index.listings[0]!.frozen_hero_version_refs=[];
 expect(currentHeroListings(index,'new')).toHaveLength(2);
 index.hero_updates.unshift({...record,hero_version_id:'newest',status:'SUCCEEDED',verified_at:'2026-11-25T02:00:00Z'});
 expect(currentHeroListings(index,'newest').map(x=>x.listing_key)).toEqual(['l1']);
 expect(currentHeroListings(index,'new').map(x=>x.listing_key)).toEqual(['l2']);
});
