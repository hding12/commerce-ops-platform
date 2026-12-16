import {Link} from "react-router-dom";
import {type Data,partition,fmt,days,summarize,styleKey} from "../features/product-performance/model";
import {AfterSales} from "../features/product-performance/AfterSales";

import type {View} from "./businessViews";
type Cell=[string,string?];
function Panel({title,rows}:{title:string;rows:Cell[]}){
 return <section><h2>{title}</h2>{rows.map(([label,value])=><div className="bo-line" key={label}>{label}<b>{value??<span className="bo-star" aria-label="待接入">*</span>}</b></div>)}</section>
}
export function BusinessDetail({view,data,first,last,base,store}:{store?:string;view:View;data:Data|null|undefined;first:string;last:string;base:string}){
 const dates=days(first,last);
 if(view==="returns"){
   if(!data)return data===undefined?<p role="status">正在读取售后…</p>:null;
   const scope=data.listings.filter(l=>!store||l.account===store);
   return <div className="pp">
     {store&&<p>{store} · <Link to={base+"?view=returns&days="+dates.length}>查看全部店铺</Link></p>}
     {scope.length?<AfterSales data={data} scope={scope} days={dates} expanded/>:store?<p>所选店铺暂无可统计的刊登</p>:null}
   </div>;
 }
 const stats=data?.listings.length?summarize(data,data.listings,dates):null;
 const none=data===undefined?"…":"—";
 const shops=data?partition(data.listings,l=>l.account):[];
 const rows=data?.rows??[];
 const sold=rows.filter(r=>r.units>0);

 const revenue=stats?fmt("revenue",stats.revenue):none;
 const actual=stats?String(stats.units):none;
 const cards:Record<Exclude<View,"returns">,Cell[]>={
  profit:[["销售额",revenue],["已核算 ML 订单贡献",stats?fmt("contribution",stats.contribution):none],["单件利润"],["利润率"]],
  life:[["首次上架"],["累计销量"],["本期销量",actual],["本期最后成交",sold.map(r=>r.day).sort().pop()??none]],
  pricing:[["本期成交均价",stats?.units&&stats.revenue!=null?fmt("price",stats.revenue/stats.units):none],["刊登均价",stats?fmt("price",stats.price):none],["市场中位价"],["价格差"]]
 };
 const notes={profit:"订单贡献仅含已释放且成本和流水完整的 ML 单商品订单，未分摊公共费用。",life:"时间轴仅覆盖所选周期。无成交记录的日期需结合订单覆盖范围核对。",pricing:"成交均价按销售额除以售出件数计算。单件和套装按各自销售单位计。"};
 const detail={profit:"销售额",life:"本期销量",pricing:"成交均价"};
 return <>
 <section className="bo-kpi">{cards[view].map(([label,value])=><div key={label}>{label}<strong>{value??<span className="bo-star" aria-label="待接入">*</span>}</strong></div>)}</section>
 <p className="bo-note">{notes[view]}</p>
 <section><h2>各店铺 · {detail[view]}<Link to={base+(view==="profit"?"/cost":"/performance")}>{view==="profit"?"采购成本":"商品表现"} →</Link></h2>
 {shops.length?shops.map(([key,list])=>{
 const s=summarize(data!,list,dates);
 const v={profit:fmt("revenue",s.revenue),life:s.units+" 件",pricing:s.units&&s.revenue!=null?fmt("price",s.revenue/s.units):"—"};
 return <div className="bo-line" key={key}>{key}<b>{v[view]}</b></div>
 }):none}</section>
 {view==="profit"&&<div className="bo-pair"><Panel title="结算与成本" rows={[["净到账"],["已售商品成本"],["平台扣费"],["售后损失"]]}/><Panel title="经营盈余" rows={[["ML 已核算订单",stats?String(stats.settled):none],["Paris 结算"],["广告费用分摊"],["最终利润"]]}/></div>}
 {view==="life"&&<div className="bo-pair"><Panel title="经营时间轴" rows={[["本期首次成交",sold.map(r=>r.day).sort()[0]??none],["本期有成交日",stats?new Set(sold.map(r=>r.day)).size+" 天":none],["距最近成交"]]}/><Panel title="增长与集中度" rows={[["同期增长"],["销量最高款占比",stats?.units?(100*Math.max(...partition(sold,styleKey).map(([,items])=>items.reduce((sum,r)=>sum+r.units,0)))/stats.units).toFixed(1)+"%":none],["生命周期阶段"]]}/></div>}
 {view==="pricing"&&<div className="bo-pair"><Panel title="刊登价格记录" rows={[["最近调价"],["调价前后销量"]]}/><Panel title="同类商品" rows={[["可比商品数"],["市场价格区间"],["价格分位"]]}/></div>}
 </>
}
