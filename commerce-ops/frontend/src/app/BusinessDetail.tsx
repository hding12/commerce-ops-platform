import {Link} from "react-router-dom";
import {type Data,partition,fmt,days,summarize,styleKey,colorName} from "../features/product-performance/model";
import {returnStats} from "../features/product-performance/returnStats";

import type {View} from "./businessViews";
type Cell=[string,string?];
function Panel({title,rows}:{title:string;rows:Cell[]}){
 return <section><h2>{title}</h2>{rows.map(([label,value])=><div className="bo-line" key={label}>{label}<b>{value??<span className="bo-star" aria-label="待接入">*</span>}</b></div>)}</section>
}
export function BusinessDetail({view,data,first,last,base}:{view:View;data:Data|null|undefined;first:string;last:string;base:string}){
 const dates=days(first,last);
 const stats=data?.listings.length?summarize(data,data.listings,dates):null;
 const none=data===undefined?"…":"—";
 const shops=data?partition(data.listings,l=>l.account):[];
 const rows=data?.rows??[];
 const sold=rows.filter(r=>r.units>0);
 const returns=returnStats(rows);
 const revenue=stats?fmt("revenue",stats.revenue):none;
 const actual=stats?String(stats.units):none;
 const cards:Record<View,Cell[]>={
  returns:[["售出件数",actual],["退回件数",stats?returns.quantity:none],["退货率",stats?returns.rate:none],["投诉订单"]],
  profit:[["销售额",revenue],["已核算 ML 订单贡献",stats?fmt("contribution",stats.contribution):none],["单件利润"],["利润率"]],
  life:[["首次上架"],["累计销量"],["本期销量",actual],["本期最后成交",sold.map(r=>r.day).sort().pop()??none]],
  pricing:[["本期成交均价",stats?.units&&stats.revenue!=null?fmt("price",stats.revenue/stats.units):none],["刊登均价",stats?fmt("price",stats.price):none],["市场中位价"],["价格差"]]
 };
 const notes={returns:"按下单日归集，ML 计卖家签收，Paris 计到仓。仅退款不计入退回。",profit:"订单贡献仅含已释放且成本和流水完整的 ML 单商品订单，未分摊公共费用。",life:"时间轴仅覆盖所选周期。无成交记录的日期需结合订单覆盖范围核对。",pricing:"成交均价按销售额除以售出件数计算。单件和套装按各自销售单位计。"};
 const detail={returns:"退货率",profit:"销售额",life:"本期销量",pricing:"成交均价"};
 return <>
 <section className="bo-kpi">{cards[view].map(([label,value])=><div key={label}>{label}<strong>{value??<span className="bo-star" aria-label="待接入">*</span>}</strong></div>)}</section>
 <p className="bo-note">{notes[view]}</p>
 <section><h2>各店铺 · {detail[view]}<Link to={base+(view==="profit"?"/cost":"/performance")}>{view==="profit"?"采购成本":"商品表现"} →</Link></h2>
 {shops.length?shops.map(([key,list])=>{
 const s=summarize(data!,list,dates),r=returnStats(rows.filter(row=>row.account===key));
 const v={returns:r.rate,profit:fmt("revenue",s.revenue),life:s.units+" 件",pricing:s.units&&s.revenue!=null?fmt("price",s.revenue/s.units):"—"};
 return <div className="bo-line" key={key}>{key}<b>{v[view]}</b></div>
 }):none}</section>
 {view==="returns"&&<><div className="bo-pair"><Panel title="售后类型" rows={[["仅退款"],["退货退款"],["投诉订单"]]}/><Panel title="原因分布" rows={[["商品质量"],["描述不符"],["物流问题"]]}/></div>
 <section><h2>款式退货</h2>{sold.length?partition(sold,styleKey).map(([key,lines])=><div key={key} className="bo-line">{colorName(lines[0]!)}<b>{returnStats(lines).quantity} / {returnStats(lines).sold} 件</b><small>{returnStats(lines).rate}</small></div>):none}</section></>}
 {view==="profit"&&<div className="bo-pair"><Panel title="结算与成本" rows={[["净到账"],["已售商品成本"],["平台扣费"],["售后损失"]]}/><Panel title="经营盈余" rows={[["ML 已核算订单",stats?String(stats.settled):none],["Paris 结算"],["广告费用分摊"],["最终利润"]]}/></div>}
 {view==="life"&&<div className="bo-pair"><Panel title="经营时间轴" rows={[["本期首次成交",sold.map(r=>r.day).sort()[0]??none],["本期有成交日",stats?new Set(sold.map(r=>r.day)).size+" 天":none],["距最近成交"]]}/><Panel title="增长与集中度" rows={[["同期增长"],["销量最高款占比",stats?.units?(100*Math.max(...partition(sold,styleKey).map(([,items])=>items.reduce((sum,r)=>sum+r.units,0)))/stats.units).toFixed(1)+"%":none],["生命周期阶段"]]}/></div>}
 {view==="pricing"&&<div className="bo-pair"><Panel title="刊登价格记录" rows={[["最近调价"],["调价前后销量"]]}/><Panel title="同类商品" rows={[["可比商品数"],["市场价格区间"],["价格分位"]]}/></div>}
 </>
}
