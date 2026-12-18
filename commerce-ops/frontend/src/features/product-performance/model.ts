import { z } from "zod";

const listing = z.object({
  platform:z.enum(["ml","paris"]), account:z.string(), family:z.string().nullish(), item:z.string(),
  visit_success:z.string().nullish(),visit_failure:z.string().nullish(),visit_queued:z.boolean().optional(),
  visit_retry:z.string().nullish(),visit_until:z.string().nullish(),
  linked:z.string().nullish(),started:z.string().nullish(),since:z.string().nullish(),
  sku:z.string(), style:z.string().nullish(), color:z.string().nullish(), size:z.string().nullish(), variant_id:z.string().nullish(),image:z.string().nullish(),
});
const number = z.number().nullable();
const daily = z.object({day:z.string(),account:z.string(),item:z.string()});
export const schema = z.object({data:z.object({
  listings:z.array(listing), warnings:z.array(z.string()),
  rows:z.array(listing.extend({day:z.string(),state:z.string().optional(),
    incident_order:z.string().optional(),incident:z.enum(["buyer","seller","platform","logistics","product","unknown"]).optional(),
    cancel_detail:z.object({group:z.string().optional(),code:z.string().optional(),requested_by:z.string().optional()}).optional(),
    shipment_status:z.string().nullish(),
    after_order:z.string().optional(),after:z.boolean().optional(),claim:z.boolean().optional(),refund:z.boolean().optional(),
    coverage_issue:z.string().optional(),
    after_events:z.array(z.object({reason:z.string().nullish(),status:z.string().nullish(),partial:z.boolean(),logistics:z.array(z.string())})).optional(),
    after_partial:z.boolean().optional(),after_unavailable:z.boolean().optional(),returned:number.optional(),return_partial:z.boolean().optional(),contribution:number.optional(),orders:z.array(z.string()),units:z.number(),revenue:number,cancelled:z.number()})),
  traffic:z.array(daily.extend({visits:number,orders:z.array(z.string())})).default([]),
  samples:z.array(daily.extend({price:number,stock:number})).optional(),
  updates:z.array(daily.extend({version:z.string()})).optional(),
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
export function windowStart(scope: Listing[], common: boolean) {
  const starts=scope.map(l=>l.started || l.linked);
  if(!starts.length || starts.some(s=>!s))return null;
  return (starts as string[]).sort().at(common?-1:0)!;
}

// Keep the same sampled listings across all points, including rolling windows.
function trafficCohort(data:Data,scope:Listing[],dates:string[]){
  const keys=new Set(scope.map(skuKey));
  const items=new Map(scope.filter(l=>l.platform==="ml").map(l=>[itemKey(l),l.started||""]));
  for(const l of data.listings)if(!keys.has(skuKey(l)))items.delete(itemKey(l));
  const counts=new Map<string,Set<string>>();
  const period=new Set(dates);
  for(const t of data.traffic){
    const id=itemKey(t);
    if(!period.has(t.day)||t.day<(items.get(id)??"~"))continue;
    const seen=counts.get(id)??new Set<string>();
    if(seen.has(t.day)||t.visits===null){items.delete(id);continue;}
    seen.add(t.day);
    counts.set(id,seen);
  }
  return new Set([...items].filter(([id,start])=>counts.get(id)?.size===dates.filter(d=>d>=start).length).map(([id])=>id));
}

// Never distribute an item’s traffic across its sizes or add it twice.
export function summarize(data:Data, scope:Listing[], dates:string[], cohort?:Set<string>) {
  const keys=new Set(scope.map(skuKey)), ml=scope.filter(l=>l.platform==="ml");
  const active=new Map(ml.map(l=>[itemKey(l),l.started||""]));
  const period=new Set(dates);
  const sales=data.rows.filter(r=>period.has(r.day)&&keys.has(skuKey(r)));
  const distinct=(rows:{account:string;orders:string[]}[])=>new Set(rows.flatMap(r=>r.orders.map(o=>JSON.stringify([r.account,o])))).size;
  const include=(r:{day:string;item:string;account:string})=>period.has(r.day)&&r.day>=(active.get(itemKey(r))??"~");
  const traffic=data.traffic.filter(include), ads=data.ads.filter(include);
  const fullItems=!data.listings.some(l=>active.has(itemKey(l))&&!keys.has(skuKey(l)));
  const covered=(rows:Data["ads"]|Data["traffic"])=>new Set(rows.map(t=>JSON.stringify([itemKey(t),t.day]))).size;
  const coverage=covered(traffic), adCoverage=covered(ads);
  const expected=[...active.values()].reduce((sum,start)=>sum+dates.filter(d=>d>=start).length,0);
  const eligible=cohort??trafficCohort(data,scope,dates);
  const matched=traffic.filter(t=>eligible.has(itemKey(t)));
  const missingSales=ml.some(l=>eligible.has(itemKey(l))&&l.since&&dates.some(d=>d>=(l.started||"")&&d<l.since!));
  const mlOrders=matched.length&&!missingSales?distinct(matched):null;
  const visits=matched.length?total(matched,t=>t.visits):null;
  const parisSales=sales.filter(r=>r.platform==="paris");
  const ad=(key:Exclude<keyof Data["ads"][number],"day"|"item"|"account">)=>ads.length&&fullItems?total(ads,r=>r[key]):null;
  const clicks=ad("clicks"), impressions=ad("impressions"), spend=ad("spend"), direct=ad("direct");
  const revenue=total(sales,r=>r.revenue),units=total(sales,r=>r.units)!;
  const settled=sales.filter(r=>r.contribution!=null);
  const samples=(data.samples??[]).filter(include);
  const priced=samples.filter(s=>s.price!==null), stocked=samples.filter(s=>s.stock!==null);
  const missingDay=dates.length===1&&scope.every(l=>(l.started&&l.started>dates[0]!)||(l.since&&l.since>dates[0]!));
  const paris=(state:string)=>total(sales.filter(r=>r.platform==="paris"&&r.state===state),r=>r.units);
  return {trafficCount:eligible.size,mlCount:active.size,

    returned:total(sales.filter(r=>r.units>0||r.returned||r.return_partial),r=>r.return_partial?null:r.returned??null),
    parisUnits:total(parisSales,r=>r.units),parisOrders:distinct(parisSales),parisRevenue:total(parisSales,r=>r.revenue),
    pending:paris("needs_action"),transit:paris("in_transit"),delivered:paris("completed"),revenue,units,orders:distinct(sales),cancelled:total(sales,r=>r.cancelled),
    visits,mlOrders,conversion:ratio(mlOrders,visits),impressions,clicks,ctr:ratio(clicks,impressions),
    spend,direct,adConversion:ratio(direct,clicks),indirect:ad("indirect"),organic:ad("organic"),coverage,expected,adCoverage,
    cpc:clicks&&spend!==null?spend/clicks:null, ticket:units&&revenue!==null?revenue/units:null,
    contribution:settled.length?total(settled,r=>r.contribution??null):null,settled:settled.length,
    price:priced.length&&fullItems?total(priced,s=>s.price)!/priced.length:null,
    empty:stocked.length&&fullItems?stocked.filter(s=>s.stock===0).length:null,stocked:stocked.length,
    missingDay};
}
export type Stats=ReturnType<typeof summarize>;
export const titles={parisUnits:"销量",parisOrders:"成交订单",parisRevenue:"销售额",pending:"待处理件数",transit:"运输中件数",delivered:"已完成件数",revenue:"销售额",units:"销量",orders:"成交订单",conversion:"销售转化率",visits:"访问次数",mlOrders:"成交订单",
  impressions:"广告曝光",clicks:"广告点击",ctr:"点击率",spend:"广告费",direct:"直接成交",adConversion:"直接成交率",indirect:"间接成交",organic:"非广告成交",cpc:"单次点击成本",cancelled:"取消行数",
  price:"刊登均价",empty:"零库存刊登日",ticket:"成交均价",contribution:"已核算订单贡献"};
export type Metric=keyof typeof titles;
export const rate=(k:Metric)=>k==="ctr"||k==="conversion"||k==="adConversion";
const integer=new Intl.NumberFormat("es-CL",{maximumFractionDigits:0});
export function fmt(metric:Metric,value:number|null){
  if(value===null)return "—";
  if(rate(metric))return value.toFixed(2)+"%";
  return (["revenue","parisRevenue","spend","cpc","ticket","price","contribution"].includes(metric)?"$":"")+integer.format(value);
}
export function change(k:Metric,current:number|null,previous:number|null){
  if(current===null||previous===null)return {direction:0,label:"—"};
  const diff=current-previous;
  if(!diff||rate(k)&&Math.abs(diff)<.005)return {direction:0,label:"持平"};
  const pct=100*Math.abs(diff/previous);
  const magnitude=rate(k)?Math.abs(diff).toFixed(2)+" 个百分点":previous<=0?fmt(k,Math.abs(diff)):pct<.05?"<0.1%":pct.toFixed(1)+"%";
  return {direction:Math.sign(diff),label:(diff>0?"↑ ":"↓ ")+magnitude};
}

// Window totals use raw numerators and denominators, never an average of percentages.
export function dailySeries(data:Data,scope:Listing[],dates:string[],width=1){
  const cohort=trafficCohort(data,scope,dates);
  const buckets = new Map(dates.map(day=>[day,{...data,ads:[],traffic:[],rows:[],samples:[]} as Data]));
  for(const r of data.ads)buckets.get(r.day)?.ads.push(r);
  for(const r of data.traffic)buckets.get(r.day)?.traffic.push(r);
  for(const r of data.rows)buckets.get(r.day)?.rows.push(r);
  for(const r of data.samples??[])buckets.get(r.day)?.samples?.push(r);
  return dates.map((day,i)=>{
    if(i+1<width)return null;
    const span=dates.slice(i+1-width,i+1);
    const parts=span.map(d=>buckets.get(d)!);
    return summarize(width===1?buckets.get(day)!:{...data,rows:parts.flatMap(p=>p.rows),
      ads:parts.flatMap(p=>p.ads),traffic:parts.flatMap(p=>p.traffic),samples:parts.flatMap(p=>p.samples??[])},scope,span,cohort);
  });
}
