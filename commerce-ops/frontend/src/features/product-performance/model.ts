import { z } from "zod";

const listing = z.object({
  platform:z.enum(["ml","paris"]), account:z.string(), family:z.string().nullish(), item:z.string(),
  sku:z.string(), style:z.string().nullish(), color:z.string().nullish(), size:z.string().nullish(), image:z.string().nullish(),
});
const number = z.number().nullable();
const daily = z.object({day:z.string(),account:z.string(),item:z.string()});
export const schema = z.object({data:z.object({
  listings:z.array(listing), warnings:z.array(z.string()),
  rows:z.array(listing.extend({day:z.string(),orders:z.array(z.string()),units:z.number(),revenue:number,cancelled:z.number()})),
  traffic:z.array(daily.extend({visits:number,orders:z.array(z.string())})).default([]),
  ads:z.array(daily.extend({impressions:number,clicks:number,spend:number,direct:number,indirect:number,organic:number})).default([]),
})});
export type Data = z.infer<typeof schema>["data"];
export type Listing = z.infer<typeof listing>;
export const itemKey = (l:{account:string;item:string})=>JSON.stringify([l.account,l.item]);
export const skuKey = (l:Listing)=>JSON.stringify([l.account,l.item,l.sku]);
export const colorName = (l:Listing)=>[...new Set([l.style,l.color].filter(Boolean))].join(" · ").replaceAll("_"," ") || l.sku;
export const styleKey = (l:Listing)=>JSON.stringify([l.style,l.color,l.style||l.color?"":l.sku]);
export const shop = (l:Listing)=>l.platform==="ml"?"Mercado Libre":"Paris";
export function partition<T>(rows:T[], fn:(row:T)=>string) {
  const groups=new Map<string,T[]>();
  for(const r of rows){const k=fn(r);if(!groups.has(k))groups.set(k,[]);groups.get(k)!.push(r);}
  return [...groups.entries()];
}
export function days(from:string,to:string){
  const dates:string[]=[];
  for(let i=Date.parse(from);i<=Date.parse(to);i+=86400000)dates.push(new Date(i).toISOString().slice(0,10));
  return dates;
}
export function shift(day:string,offset:number){return new Date(Date.parse(day)+offset*86400000).toISOString().slice(0,10);}
export function ratio(n:number|null,d:number|null){return n===null||!d?null:100*n/d;}
function total<T>(rows:T[],get:(v:T)=>number|null){
  let sum=0;
  for(const row of rows){const v=get(row);if(v===null)return null;sum+=v;}
  return sum;
}
// Traffic belongs to a listing, never distribute it over SKU rows.
export function summarize(data:Data, scope:Listing[], dates:string[]) {
  const keys=new Set(scope.map(skuKey)), items=new Set(scope.filter(l=>l.platform==="ml").map(itemKey));
  const period=new Set(dates);
  const sales=data.rows.filter(r=>period.has(r.day)&&keys.has(skuKey(r)));
  const orders=(rows:Data["rows"])=>new Set(rows.flatMap(r=>r.orders.map(o=>JSON.stringify([r.account,o])))).size;

  const include=(r:{day:string;item:string;account:string})=>period.has(r.day)&&items.has(itemKey(r));
  const traffic=data.traffic.filter(include), ads=data.ads.filter(include);
  const fullItems=!data.listings.some(l=>items.has(itemKey(l))&&!keys.has(skuKey(l)));
  const coverage=new Set(traffic.filter(t=>t.visits!==null).map(t=>JSON.stringify([itemKey(t),t.day]))).size;
  const complete=coverage>0&&coverage===items.size*dates.length&&traffic.length===coverage&&fullItems;
  const mlOrders=new Set(traffic.flatMap(t=>t.orders.map(o=>JSON.stringify([t.account,o])))).size;
  const visits=complete?total(traffic,t=>t.visits):null;
  const ad=(key:Exclude<keyof Data["ads"][number],"day"|"item"|"account">)=>ads.length&&fullItems?total(ads,r=>r[key]):null;
  const clicks=ad("clicks"), impressions=ad("impressions"), spend=ad("spend");
  const revenue=total(sales,r=>r.revenue);
  return {revenue,units:total(sales,r=>r.units)!,orders:orders(sales),cancelled:total(sales,r=>r.cancelled),
    visits,mlOrders,conversion:ratio(mlOrders,visits),impressions,clicks,ctr:ratio(clicks,impressions),
    spend,direct:ad("direct"),indirect:ad("indirect"),organic:ad("organic"),coverage,expected:items.size*dates.length,
    cpc:clicks&&spend!==null?spend/clicks:null};
}
export type Stats=ReturnType<typeof summarize>;
export const titles={revenue:"销售额",units:"销量",orders:"成交订单",conversion:"销售转化率",visits:"访问次数",
  impressions:"广告曝光",clicks:"广告点击",ctr:"广告点击率",spend:"广告费",direct:"直接成交",indirect:"间接成交",organic:"非广告成交",cpc:"单次点击成本",cancelled:"取消"};
export type Metric=keyof typeof titles;
const integer=new Intl.NumberFormat("es-CL",{maximumFractionDigits:0});
export function fmt(metric:Metric,value:number|null){
  if(value===null)return "—";
  if(metric==="ctr"||metric==="conversion")return value.toFixed(metric==="ctr"?3:2)+"%";
  return (["revenue","spend","cpc"].includes(metric)?"$":"")+integer.format(value);
}
