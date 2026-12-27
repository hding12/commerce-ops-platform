import {useState} from "react";
import {partition,type Data} from "./model";

type Rows=Data["rows"];
const reasons:Record<string,string>={PDD9963:"颜色、尺码或型号不符",PDD9944:"实物与商品展示不符"};
const states:Record<string,string>={label_generated:"已生成面单",shipped:"已寄出",requested:"已申请",cancelled:"退货已取消",canceled:"退货已取消",pending:"待处理",in_process:"处理中",arrived:"已到仓",delivered:"已签收"};
const labels={buyer:"买家取消",seller:"卖家取消",platform:"平台取消",logistics:"物流异常",product:"商品售后",unknown:"待核对"};
const unique=(values:string[])=>[...new Set(values)].join("、");
export function afterDetails(rows:Rows){
  return partition(rows.filter(r=>r.incident_order||(r.after_order&&!r.after_unavailable&&(r.after||r.claim||r.refund||r.returned))),r=>r.incident_order??r.after_order!)
    .map(([id,lines])=>{
      const first=lines[0]!;
      const events=lines.flatMap(r=>r.after_events??[]);
      const claim=lines.some(r=>r.claim), refund=lines.some(r=>r.refund);
      const bucket=first.incident??"product";
      const detail=first.cancel_detail;
      const cancelled=refund&&!claim&&lines.some(r=>r.cancelled);
      const returned=lines.some(r=>r.returned);
      const partial=events.some(e=>e.partial)||(!returned&&events.some(e=>e.logistics.includes("delivered")||e.logistics.includes("arrived")));
      const logistics=unique(events.flatMap(e=>e.logistics).map(s=>states[s]??"状态待核对"));
      const progress=returned?(first.platform==="ml"?"已签收":"已到仓"):
        logistics||(partial?"退货待核对":"未见退货记录");
      const category=returned?"已退回":partial?"待核对":logistics?progress:cancelled?"取消退款":claim?"投诉":"其他退款";
      const reason=unique(events.flatMap(e=>e.reason?[first.platform==="ml"?(Object.hasOwn(reasons,e.reason)?reasons[e.reason]!:"原因码 "+e.reason):e.reason]:[]));
      const kind=first.platform==="paris"?"退货申请":cancelled?"取消后退款":claim?(refund?"投诉及退款":"投诉"):"退款";
      const status=unique(events.map(e=>e.status==="closed"?"已结案":e.status==="opened"?"处理中":e.status??""));
      const incidentReason=detail?.code==="buyer_cancel_express"?"买家主动取消":detail?.code;
      const separate=bucket!=="product";
      return {id,bucket,detail,day:first.day,shop:first.account,sku:unique(lines.map(l=>l.sku)),kind:separate?labels[bucket]:kind,status:separate?(refund?"已退款":"未见退款记录"):status,category,
        progress:separate?(first.shipment_status==="cancelled"?"运单已取消":first.shipment_status||"—"):partial&&!returned?"退货待核对":progress,
        reason:reason||incidentReason||"未提供原因",partial};
    }).sort((a,b)=>b.day.localeCompare(a.day));
}

export function AfterDetails({rows}:{rows:Rows}){
  const [filter,setFilter]=useState("");
  const [bucket,setBucket]=useState("");
  const items=afterDetails(rows);
  if(!items.length)return null;
  const showReason=rows.some(row=>row.platform==="ml");
  const selected=items.some(x=>x.bucket===bucket)?bucket:"";
  const subset=selected?items.filter(x=>x.bucket===selected):items;
  const counts=partition(subset,x=>x.category);
  const active=counts.some(([key])=>key===filter)?filter:"";
  const shown=subset.filter(x=>!active||x.category===active);
  const grouped=partition(shown,x=>x.reason).sort((a,b)=>b[1].length-a[1].length);
  return <div className="af-detail">
    <h2>订单问题分类</h2>
    <div className="af-filters">{["",...Object.keys(labels)].map(key=>{
      const count=key?items.filter(x=>x.bucket===key).length:items.length;
      if(key==="unknown"&&!count)return null;
      return <button key={key} disabled={!count} aria-pressed={selected===key} onClick={()=>{setBucket(key);setFilter("")}}>
        {key?labels[key as keyof typeof labels]:"全部"} {count||"—"}</button>;
    })}</div>
    {selected==="product"&&<div className="af-filters">{[["",subset] as const,...counts].map(([key,list])=>
      <button key={key} aria-pressed={key===active} onClick={()=>setFilter(key)}>{key||"全部进度"} {list.length}</button>)}</div>}
    <div className="af-reasons">{grouped.map(([key,list])=><span key={key}>{key} <b>{list.length} 单</b></span>)}</div>
    <div className="pp-scroll"><table><thead><tr><th>下单日 / 店铺</th><th>商品 SKU</th><th>类型 / 结果</th>{showReason&&<th>原因</th>}<th>物流 / 退货</th></tr></thead>
    <tbody>{shown.map(x=><tr key={x.id}><td>{x.day}<small>{x.shop}</small></td><td>{x.sku}</td>
      <td>{x.kind}<small>{x.status}</small></td>{showReason&&<td>{x.reason}{x.detail&&Object.keys(x.detail).length>0&&<details><summary>取消记录</summary>
        {(["group","code","requested_by"] as const).map(k=><small key={k}>{k} = {x.detail?.[k]??"—"}</small>)}</details>}</td>}<td>{x.progress}{x.partial&&<small>明细不完整</small>}</td></tr>)}</tbody></table></div>
    <p>按订单去重，取消与物流异常单独统计。— 表示暂无可核实记录。投诉和退款不一定伴随实物退回。未见退货记录表示当前未查到对应物流。</p>
  </div>;
}
