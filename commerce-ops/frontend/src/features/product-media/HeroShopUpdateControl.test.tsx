import {fireEvent,render,screen,waitFor} from '@testing-library/react';
import {afterEach,expect,it,vi} from 'vitest';
import {HeroShopUpdateControl} from './HeroShopUpdateControl';
import {currentHeroListings} from './heroShopUpdates';
import type {ProductChannelIndex} from '../product-channels/productChannelsDomain';

afterEach(()=>vi.unstubAllGlobals());
const shop={account_key:'a',name:'测试店铺',channel:'mercado_libre',listing_count:2,skipped:[]};
const plan={plan_id:'hmu-test',hero_version_id:'new',product_key:'p',account_key:'a',status:'PREVIEW',version:1,
 rows:[{row_id:'r',item_id:'MLC1',listing_keys:['l1','l2'],affected_item_ids:['MLC1','MLC2'],status:'READY',reason:null}]};
it.each([
 ['hero_shop_access_denied','Paris 拒绝读取店铺商品，请检查渠道连接权限。尚未提交图片更新。'],
 ['hero_shop_rate_limited','渠道查询受到限流，请稍后重新预览。尚未提交图片更新。'],
 ['hero_shop_read_unavailable','渠道暂时无法读取，请稍后重新预览。尚未提交图片更新。'],
 ['hero_shop_images_incomplete','店铺图片缺少主图或位置重复，请先核对店铺图片。'],
 ['no_ready_rows','没有可更新的刊登，请检查渠道连接和商品图片后重新预览。'],
])('explains blocked preview %s without losing selection or confirming',async(reason,expected)=>{
 const calls:string[]=[];
 vi.stubGlobal('fetch',vi.fn(async(input:unknown)=>{
  const url=String(input);calls.push(url);
  return url.includes('/shops')?new Response(JSON.stringify({data:{shops:[{...shop,channel:'paris'}]}})):
   new Response(JSON.stringify({error:{code:'invalid_state',details:{reason},message:'secret upstream text'}}),{status:409});
 }));
 render(<HeroShopUpdateControl productKey="p" heroId="new" versionName="v2" onUpdated={()=>{}}/>);
 fireEvent.click(screen.getByRole('button',{name:'更新到店铺'}));fireEvent.click(await screen.findByRole('checkbox'));
 fireEvent.click(screen.getByRole('button',{name:'预览更新'}));
 expect(await screen.findByRole('alert')).toHaveTextContent(expected);
 expect(screen.getByRole('checkbox')).toBeChecked();
 expect(screen.queryByRole('button',{name:'确认更新'})).not.toBeInTheDocument();
 expect(calls.filter(c=>c.endsWith('/preview'))).toHaveLength(1);
 expect(calls.some(c=>c.endsWith('/confirm'))).toBe(false);
 expect(screen.queryByText(/secret upstream text/)).not.toBeInTheDocument();
});

it('groups pending checks by shop and reconciles every original plan without confirming',async()=>{
 const calls:string[]=[];const updated=vi.fn();
 const records=['one','two'].map(id=>({listing_key:`listing-${id}`,account_key:'a',hero_version_id:'new',
  plan_id:id,status:'UNKNOWN' as const,verified_at:null,confirmed_at:'2026-11-26T00:00:00Z'}));
 vi.stubGlobal('fetch',vi.fn(async(input:unknown)=>{
  const url=String(input);calls.push(url);
  if(url.includes('/shops'))return new Response(JSON.stringify({data:{shops:[shop]}}));
  const id=url.includes('/one/')?'one':'two';
  return new Response(JSON.stringify({data:{...plan,plan_id:id,status:'UNKNOWN',rows:plan.rows.map(r=>({...r,status:'UNKNOWN'}))}}));
 }));
 render(<HeroShopUpdateControl productKey="p" heroId="new" versionName="v2" records={records} onUpdated={updated}/>);
 fireEvent.click(screen.getByRole('button',{name:'更新到店铺'}));
 const button=await screen.findByRole('button',{name:'核对 测试店铺 待确认结果（2 条）'});
 expect(screen.getAllByRole('button',{name:/待确认结果/})).toHaveLength(1);
 fireEvent.click(button);
 await waitFor(()=>expect(updated).toHaveBeenCalledOnce());
 expect(calls.filter(c=>c.endsWith('/reconcile')).map(c=>c.split('/plans/')[1])).toEqual(['one/reconcile','two/reconcile']);
 expect(calls.some(c=>c.endsWith('/confirm'))).toBe(false);
});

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
   if(url.endsWith('/plans/hmu-test'))throw new TypeError('still offline');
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
it('names the blocked listing separately from eligible rows',async()=>{
 const mixed={...plan,rows:[...plan.rows,{...plan.rows[0]!,row_id:'blocked',item_id:'MLC9',listing_keys:['l9'],affected_item_ids:['MLC9'],status:'BLOCKED',reason:'同一 User Product 还有未匹配的刊登。'}]};
 vi.stubGlobal('fetch',vi.fn(async(input:unknown)=>new Response(JSON.stringify({data:String(input).includes('/shops')?{shops:[shop]}:mixed}))));
 render(<HeroShopUpdateControl productKey="p" heroId="new" versionName="新主图" onUpdated={()=>{}}/>);
 fireEvent.click(screen.getByRole('button',{name:'更新到店铺'}));fireEvent.click(await screen.findByRole('checkbox'));
 fireEvent.click(screen.getByRole('button',{name:'预览更新'}));
 await screen.findByText('2 条可更新 · 1 条需核对');
 expect(screen.getByText(/MLC9/)).toHaveTextContent('同一 User Product 还有未匹配的刊登');
});
it('reads the original plan after a lost confirmation response without resending',async()=>{
 let confirms=0,reads=0;
 vi.stubGlobal('fetch',vi.fn(async(input:unknown)=>{
  const url=String(input);
  if(url.endsWith('/confirm')){confirms++;throw new TypeError('lost response');}
  if(url.endsWith('/plans/hmu-test')){reads++;return new Response(JSON.stringify({data:{...plan,status:'SUCCEEDED',version:5,rows:plan.rows.map(r=>({...r,status:'SUCCEEDED'}))}}));}
  return new Response(JSON.stringify({data:url.includes('/shops')?{shops:[shop]}:plan}));
 }));
 render(<HeroShopUpdateControl productKey="p" heroId="new" versionName="新主图" onUpdated={()=>{}}/>);
 fireEvent.click(screen.getByRole('button',{name:'更新到店铺'}));fireEvent.click(await screen.findByRole('checkbox'));
 fireEvent.click(screen.getByRole('button',{name:'预览更新'}));fireEvent.click(await screen.findByRole('button',{name:'确认更新'}));
 await screen.findByText('2 条已生效');expect(confirms).toBe(1);expect(reads).toBeGreaterThan(0);
 expect(screen.queryByText('无法连接服务，请检查网络后重试。')).not.toBeInTheDocument();
});
it('a failed preview says no shop update was submitted and keeps selection',async()=>{
 vi.stubGlobal('fetch',vi.fn(async(input:unknown)=>{
  if(String(input).endsWith('/preview'))throw new TypeError('offline');
  return new Response(JSON.stringify({data:{shops:[shop]}}));
 }));
 render(<HeroShopUpdateControl productKey="p" heroId="new" versionName="新主图" onUpdated={()=>{}}/>);
 fireEvent.click(screen.getByRole('button',{name:'更新到店铺'}));fireEvent.click(await screen.findByRole('checkbox'));
 fireEvent.click(screen.getByRole('button',{name:'预览更新'}));
 expect(await screen.findByRole('alert')).toHaveTextContent('预览连接中断，未提交店铺更新');
 expect(screen.getByRole('checkbox')).toBeChecked();expect(screen.queryByRole('button',{name:'确认更新'})).not.toBeInTheDocument();
});
it('keeps successful shop previews and continues past a failed shop',async()=>{
 const previewed:string[]=[],confirmed:string[]=[];
 vi.stubGlobal('fetch',vi.fn(async(input:unknown,init?:RequestInit)=>{
  const url=String(input);let data:unknown;
  if(url.includes('/shops'))data={shops:[shop,{...shop,account_key:'b',name:'第二店'},{...shop,account_key:'c',name:'第三店'}]};
  else if(url.endsWith('/preview')){
   const key=JSON.parse(String(init?.body)).account_key;previewed.push(key);
   if(key==='b')throw new TypeError('offline');
   data={...plan,plan_id:`hmu-${key}`,account_key:key};
  }else{confirmed.push(url);data={...plan,plan_id:url.includes('hmu-a')?'hmu-a':'hmu-c',status:'SUCCEEDED',rows:plan.rows.map(r=>({...r,status:'SUCCEEDED'}))};}
  return new Response(JSON.stringify({data}));
 }));
 render(<HeroShopUpdateControl productKey="p" heroId="new" versionName="新主图" onUpdated={()=>{}}/>);
 fireEvent.click(screen.getByRole('button',{name:'更新到店铺'}));await screen.findByText('第二店');
 for(const box of screen.getAllByRole('checkbox'))fireEvent.click(box);
 fireEvent.click(screen.getByRole('button',{name:'预览更新'}));
 expect(await screen.findByRole('alert')).toHaveTextContent('第二店：预览连接中断，未提交店铺更新');
 expect(previewed).toEqual(['a','b','c']);expect(screen.getAllByText('2 条可更新')).toHaveLength(2);
 expect(confirmed).toHaveLength(0);
 fireEvent.click(screen.getByRole('button',{name:'确认更新'}));
 await waitFor(()=>expect(confirmed).toHaveLength(2));
 expect(confirmed.every(url=>!url.includes('hmu-b'))).toBe(true);
});
it('polls a running original plan after a lost response and refreshes usage without resending',async()=>{
 let reads=0,confirms=0;const updated=vi.fn();
 vi.stubGlobal('fetch',vi.fn(async(input:unknown)=>{
  const url=String(input);let data:unknown;
  if(url.includes('/shops'))data={shops:[shop]};
  else if(url.endsWith('/preview'))data=plan;
  else if(url.endsWith('/confirm')){confirms++;throw new TypeError('lost response');}
  else{reads++;data={...plan,status:reads===1?'RUNNING':'SUCCEEDED',version:reads+1,rows:plan.rows.map(r=>({...r,status:reads===1?'SENDING':'SUCCEEDED'}))};}
  return new Response(JSON.stringify({data}));
 }));
 render(<HeroShopUpdateControl productKey="p" heroId="new" versionName="新主图" onUpdated={updated}/>);
 fireEvent.click(screen.getByRole('button',{name:'更新到店铺'}));fireEvent.click(await screen.findByRole('checkbox'));
 fireEvent.click(screen.getByRole('button',{name:'预览更新'}));fireEvent.click(await screen.findByRole('button',{name:'确认更新'}));
 await screen.findByText('正在更新 · 0 条已生效');
 expect(await screen.findByRole('alert')).toHaveTextContent('原任务仍在执行');
 await screen.findByText('2 条已生效',{}, {timeout:3500});
 expect(reads).toBeGreaterThanOrEqual(2);expect(confirms).toBe(1);expect(updated).toHaveBeenCalledTimes(2);
 expect(screen.queryByRole('alert')).not.toBeInTheDocument();
});
